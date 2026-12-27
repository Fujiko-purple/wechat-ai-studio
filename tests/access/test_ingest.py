'''tests.access · 接入与入库：v3 行映射、只读源、消息入库、outbox 与 syncer 的接缝。

覆盖：map_v3_row（秒→毫秒 / bot uid 毫秒精度 / speaker 优先 / is_own / 媒体元数据）、
      V3MessageSource（路径不存在、只读拒写、游标分页与稳定排序）、
      ingest_messages（首次插入 / 二次全 duplicate / 跨群冲突不覆盖 / 校验失败）、
      以及最重要的一条：ingest 写出的 outbox 事件能被 search.syncer 的 message 分支直接消费。
对应母文档 §5.3.1–§5.3.2、§7.1、§7.2；docs/contracts/access-event.md。

全部用自建临时库，不读写真 v3；需要真 v3 的旧只读冒烟缺省明确跳过，仅单文件手工授权。
可直接运行：python tests/access/test_ingest.py
'''
from __future__ import annotations

import json
import sqlite3
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from wxbot_studio.access import ingest, wechat_io  # noqa: E402
from wxbot_studio.access.normalize import IDENTITY_VERSION_NUMBER, normalize_content  # noqa: E402
from wxbot_studio.search.syncer import IndexSyncer, default_message_tokenizer  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

TS = '2026-12-10T00:00:00Z'
NOW_MS = 1765000000000
GROUP_A = '90000001@chatroom'
GROUP_B = '90000002@chatroom'


# ---------------------------------------------------------------------------
# 临时 world.db
# ---------------------------------------------------------------------------
def _new_world():
    '''建一个临时 world.db（v1+v2 全量 DDL + 一条 Global Scope）。'''
    d = scratch_dir(prefix='wxbot-studio-access-')
    world = db.connect(d / 'world.db', synchronous='FULL')
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    return world


def _group(world, wx_group_id):
    '''建一个 group 作用域（scopes + groups 两行），返回 group_scope_id。'''
    gid = world.execute(
        'INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)',
        ('group', 'gk:' + wx_group_id, TS),
    ).lastrowid
    world.execute(
        'INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)'
        ' VALUES(?, ?, ?, ?, ?)',
        (int(gid), wx_group_id, '测试群', TS, TS),
    )
    return int(gid)


def _pair():
    '''建一对临时的 world.db / index.db（syncer 接缝用例要两个库）。'''
    d = scratch_dir(prefix='wxbot-studio-access-pair-')
    world = db.connect(d / 'world.db', synchronous='FULL')
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    index = db.connect(d / 'index.db', synchronous='NORMAL')
    schema_index.init(index)
    return world, index


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------------------
# v3 行夹具（列顺序 = wechat_io.V3_COLUMNS）
# ---------------------------------------------------------------------------
def _v3_row(
    *, group_id=GROUP_A, uid='rest:10', ts=1790271468, sender='wxid_abc',
    speaker='成员乙', content='你好 世界', is_own=0, created_at=1789835612, request_id='',
):
    '''造一行 v3 messages（真实列顺序的 tuple）。'''
    return (
        group_id, uid, ts, sender, speaker, content, is_own, created_at, request_id,
    )


def _mapped(scope_id, **kw):
    '''造一条已归一化的消息（直接给 ingest 吃）。'''
    return wechat_io.map_v3_row(_v3_row(**kw), group_scope_id=scope_id)


# ---------------------------------------------------------------------------
# map_v3_row
# ---------------------------------------------------------------------------
def test_map_v3_row_seconds_to_ms():
    '''v3 的 ts 是秒：必须 ×1000，且留下来源说明。'''
    row = wechat_io.map_v3_row(_v3_row(ts=1790271468), group_scope_id=3)
    assert row['ts_ms'] == 1790271468000
    assert row['identity_notes'] == ['ts_ms_from_seconds']
    assert row['group_scope_id'] == 3
    assert row['source_local_id'] == 'rest:10'
    assert row['uid_kind'] == 'local'
    assert row['msg_uid'].startswith('h1:')


def test_map_v3_row_bot_uid_ms_precision():
    '''bot row 的 ts 只有秒，但 uid 里带毫秒：必须补回毫秒而不是把秒当毫秒。'''
    row = wechat_io.map_v3_row(
        _v3_row(group_id=GROUP_B, uid='bot:90000002@chatroom:1789846867684',
                ts=1789846867, is_own=1),
        group_scope_id=5,
    )
    assert row['ts_ms'] == 1789846867684
    assert row['identity_notes'] == ['ts_ms_from_uid']
    assert 'v3_is_own' in json.loads(row['raw_payload'])
    assert json.loads(row['raw_payload'])['v3_is_own'] == 1
    # 同一行若群对不上（uid 里的群 ≠ group_id 列），必须留痕：身份按列算，问题不能悄悄消失。
    mismatched = wechat_io.map_v3_row(
        _v3_row(uid='bot:90000002@chatroom:1789846867684', ts=1789846867),
        group_scope_id=5,
    )
    assert 'uid_group_mismatch:90000002@chatroom' in mismatched['identity_notes']


def test_map_v3_row_ts_already_ms_defensive():
    '''防御：万一 ts 列里已经是毫秒，不能再乘 1000。'''
    ts_ms, note = wechat_io.derive_ts_ms(1790271468000, 'rest:10')
    assert ts_ms == 1790271468000
    assert note == 'ts_already_ms'


def test_map_v3_row_uid_ts_mismatch_note():
    '''uid 里的毫秒与 ts 列不吻合：以列为准并留痕（不猜）。'''
    ts_ms, note = wechat_io.derive_ts_ms(1790271468, 'bot:x@chatroom:1790000000000')
    assert ts_ms == 1790271468000
    assert note == 'uid_ms_vs_ts_mismatch'


def test_map_v3_row_speaker_priority():
    '''speaker（群昵称）优先；空则退回 sender（wxid）。'''
    assert _mapped(2, speaker='成员乙', sender='wxid_abc')['sender_name'] == '成员乙'
    assert _mapped(2, speaker='', sender='wxid_abc')['sender_name'] == 'wxid_abc'
    # v3 有 7 行 sender 与 speaker 都是空串：照实保留空串，不改写、不伪造。
    empty = _mapped(2, speaker='', sender='')
    assert empty['sender_name'] == ''
    assert empty['sender_wxid'] == ''
    assert empty['msg_uid'].startswith('h1:')


def test_map_v3_row_content_is_normalized():
    '''正文存规范化后的值：只凭权威库一行就能重算 msg_uid。'''
    row = wechat_io.map_v3_row(_v3_row(content='  你好\u200b  世界  '), group_scope_id=2)
    assert row['content'] == '你好 世界'
    assert row['content'] == normalize_content(row['content'])


def test_map_v3_row_media_metadata():
    '''媒体行只记元数据：msg_type=image、cache_path 为 None、quote_uid 为空。'''
    row = wechat_io.map_v3_row(_v3_row(content='[图片]'), group_scope_id=2)
    assert row['msg_type'] == 'image'
    meta = json.loads(row['media_meta_json'])
    assert meta['kind'] == 'image'
    assert meta['cache_path'] is None
    assert meta['bytes_stored'] is False
    assert meta['marker'] == '[图片]'
    assert row['quote_uid'] == ''
    # 文本消息的 media_meta 也要是完整结构（kind=None），便于统一写入。
    text_row = wechat_io.map_v3_row(_v3_row(content='普通文本'), group_scope_id=2)
    assert text_row['msg_type'] == 'text'
    assert json.loads(text_row['media_meta_json'])['kind'] is None


def test_map_v3_row_accepts_tuple_mapping_and_row():
    '''tuple / Mapping / sqlite3.Row 三种入参必须映射出同一个身份。'''
    plain = _v3_row()
    as_dict = dict(zip(wechat_io.V3_COLUMNS, plain))
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute(
        'CREATE TABLE m(group_id TEXT, uid TEXT, ts INTEGER, sender TEXT, speaker TEXT,'
        ' content TEXT, is_own INTEGER, created_at INTEGER, request_id TEXT)'
    )
    conn.execute('INSERT INTO m VALUES(?,?,?,?,?,?,?,?,?)', plain)
    as_row = conn.execute('SELECT * FROM m').fetchone()
    uids = {
        wechat_io.map_v3_row(plain, group_scope_id=2)['msg_uid'],
        wechat_io.map_v3_row(as_dict, group_scope_id=2)['msg_uid'],
        wechat_io.map_v3_row(as_row, group_scope_id=2)['msg_uid'],
    }
    conn.close()
    assert len(uids) == 1, uids


def test_map_v3_row_rejects_bad_rows():
    '''空 group / 空 uid / 非正 scope 必须抛错，不许默默造身份。'''
    for kw in (dict(group_id=''), dict(uid=''), dict(ts=0)):
        try:
            wechat_io.map_v3_row(_v3_row(**kw), group_scope_id=2)
        except ValueError:
            continue
        raise AssertionError('应当抛 ValueError: ' + repr(kw))
    try:
        wechat_io.map_v3_row(_v3_row(), group_scope_id=0)
    except ValueError:
        pass
    else:
        raise AssertionError('group_scope_id=0 应当抛 ValueError')


# ---------------------------------------------------------------------------
# ingest_messages
# ---------------------------------------------------------------------------
def test_ingest_first_run_inserts():
    '''首次入库：写 messages + 同事务写 outbox 事件（§7.1）。'''
    world = _new_world()
    try:
        gid = _group(world, GROUP_A)
        rows = [
            _mapped(gid, uid='rest:1', ts=1790271468, content='第一条'),
            _mapped(gid, uid='rest:2', ts=1790271470, content='第二条'),
            _mapped(gid, uid='rest:3', ts=1790271470, content='[图片]'),
        ]
        report = ingest.ingest_messages(world, rows, now_ms=NOW_MS)
        assert report.inserted == 3, report.as_dict()
        assert report.duplicate == 0 and report.conflict == 0 and report.failed == 0
        assert report.total == 3
        assert _count(world, 'SELECT COUNT(*) FROM messages') == 3
        events = world.execute(
            'SELECT aggregate_type, aggregate_id, event_type, aggregate_version,'
            ' created_at FROM outbox_events ORDER BY seq'
        ).fetchall()
        assert len(events) == 3
        for event, row in zip(events, rows):
            assert event['aggregate_type'] == 'message'
            assert event['aggregate_id'] == row['msg_uid']
            assert event['event_type'] == 'upsert'
            assert int(event['aggregate_version']) == 1
            assert event['created_at'] == '2025-12-06T05:46:40Z', event['created_at']
    finally:
        world.close()


def test_ingest_second_run_is_idempotent():
    '''同一批跑第二次：inserted=0、duplicate=N，且不产生重复 outbox 事件。'''
    world = _new_world()
    try:
        gid = _group(world, GROUP_A)
        rows = [
            _mapped(gid, uid='rest:1', ts=1790271468, content='第一条'),
            _mapped(gid, uid='rest:2', ts=1790271470, content='第二条'),
        ]
        first = ingest.ingest_messages(world, rows, now_ms=NOW_MS)
        assert first.inserted == 2
        second = ingest.ingest_messages(world, rows, now_ms=NOW_MS)
        assert second.inserted == 0
        assert second.duplicate == 2
        assert second.conflict == 0 and second.failed == 0
        assert _count(world, 'SELECT COUNT(*) FROM messages') == 2
        assert _count(world, 'SELECT COUNT(*) FROM outbox_events') == 2
    finally:
        world.close()


def test_ingest_cross_group_conflict_not_overwritten():
    '''同一身份落到不同群：报冲突、停止自动合并、绝不覆盖既有行（§5.3.1-2）。'''
    world = _new_world()
    try:
        gid_a = _group(world, GROUP_A)
        gid_b = _group(world, GROUP_B)
        src = _mapped(gid_a, uid='rest:1', ts=1790271468, content='只在 A 群')
        assert ingest.ingest_messages(world, [src], now_ms=NOW_MS).inserted == 1
        # 模拟 server_id 复用：同一个 svr 身份出现在另一个群（组内不改 uid，只换作用域）。
        stolen = dict(src)
        stolen['group_scope_id'] = gid_b
        stolen['content'] = 'B 群同名身份'
        stolen['sender_name'] = '别人'
        report = ingest.ingest_messages(world, [stolen], now_ms=NOW_MS)
        assert report.conflict == 1, report.as_dict()
        assert report.inserted == 0 and report.duplicate == 0 and report.failed == 0
        assert report.auto_merge_blocked is True
        detail = report.conflicts[0]
        assert detail['msg_uid'] == src['msg_uid']
        assert detail['existing_group_scope_id'] == gid_a
        assert detail['new_group_scope_id'] == gid_b
        assert detail['action'] == 'stopped_auto_merge'
        # 既有行一字未改，也没有多出 outbox 事件。
        kept = world.execute(
            'SELECT group_scope_id, content, sender_name FROM messages WHERE msg_uid = ?',
            (src['msg_uid'],),
        ).fetchone()
        assert int(kept['group_scope_id']) == gid_a
        assert kept['content'] == '只在 A 群'
        assert _count(world, 'SELECT COUNT(*) FROM messages') == 1
        assert _count(world, 'SELECT COUNT(*) FROM outbox_events') == 1
    finally:
        world.close()


def test_ingest_conflict_reports_audit_gap():
    '''audit_logs 结构放不下消息级冲突：只上报，并写清为什么没落审计行。'''
    world = _new_world()
    try:
        gid_a = _group(world, GROUP_A)
        gid_b = _group(world, GROUP_B)
        src = _mapped(gid_a, uid='rest:9', ts=1790271468, content='x')
        ingest.ingest_messages(world, [src], now_ms=NOW_MS)
        stolen = dict(src)
        stolen['group_scope_id'] = gid_b
        report = ingest.ingest_messages(world, [stolen], now_ms=NOW_MS)
        assert report.conflict == 1
        assert 'target_object_id' in report.audit_note
        assert 'audit_logs' in report.audit_note
        # 没为它新建表、也没塞半截审计行。
        assert _count(world, 'SELECT COUNT(*) FROM audit_logs') == 0
        names = {r[0] for r in world.execute('SELECT name FROM sqlite_master').fetchall()}
        assert 'message_conflicts' not in names
    finally:
        world.close()


def test_ingest_validation_failures():
    '''坏行计 failed 并给稳定原因码，不影响同批其它行。'''
    world = _new_world()
    try:
        gid = _group(world, GROUP_A)
        good = _mapped(gid, uid='rest:1', ts=1790271468, content='好的')
        bad_rows = [
            {'msg_uid': '', 'group_scope_id': gid, 'ts_ms': 1790271468000},
            {'msg_uid': 'h1:x', 'group_scope_id': 0, 'ts_ms': 1790271468000},
            {'msg_uid': 'h1:y', 'group_scope_id': gid, 'ts_ms': 0},
            {'msg_uid': 'h1:z', 'group_scope_id': gid, 'ts_ms': 1790271468000,
             'identity_version': 99},
        ]
        report = ingest.ingest_messages(world, [good] + bad_rows, now_ms=NOW_MS)
        assert report.inserted == 1, report.as_dict()
        assert report.failed == 4
        reasons = [f['reason'] for f in report.failures]
        assert reasons == [
            ingest.REASON_MISSING_UID, ingest.REASON_BAD_SCOPE,
            ingest.REASON_BAD_TS, ingest.REASON_BAD_IDENTITY_VERSION,
        ], reasons
        assert 'identity_version_mismatch' in reasons
        assert _count(world, 'SELECT COUNT(*) FROM messages') == 1
        assert _count(world, 'SELECT COUNT(*) FROM outbox_events') == 1
    finally:
        world.close()


def test_ingest_media_meta_written_without_bytes():
    '''库里的 media_meta_json：cache_path 为 null、没有字节字段（§5.3.2）。'''
    world = _new_world()
    try:
        gid = _group(world, GROUP_A)
        ingest.ingest_messages(world, [_mapped(gid, content='[表情包]')], now_ms=NOW_MS)
        row = world.execute('SELECT msg_type, media_meta_json FROM messages').fetchone()
        assert row['msg_type'] == 'sticker'
        meta = json.loads(row['media_meta_json'])
        assert meta['cache_path'] is None
        assert meta['bytes_stored'] is False
        assert 'data' not in meta and 'bytes' not in meta
    finally:
        world.close()


def test_ingest_uses_outer_transaction():
    '''调用方已开事务时用 savepoint 收口，不自作主张 COMMIT。'''
    world = _new_world()
    try:
        gid = _group(world, GROUP_A)
        world.execute('BEGIN IMMEDIATE')
        report = ingest.ingest_messages(
            world, [_mapped(gid, uid='rest:1')], now_ms=NOW_MS,
        )
        assert report.inserted == 1
        assert world.in_transaction, '不得替调用方提交事务'
        world.execute('ROLLBACK')
        assert _count(world, 'SELECT COUNT(*) FROM messages') == 0
        assert _count(world, 'SELECT COUNT(*) FROM outbox_events') == 0
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 最关键的一条：outbox 事件必须能被 IndexSyncer 的 message 分支消费
# ---------------------------------------------------------------------------
def test_outbox_event_feeds_syncer_message_branch():
    '''ingest 写出的 outbox 行形状必须与 syncer 的解析一致，并能真的落索引。'''
    world, index = _pair()
    try:
        gid = _group(world, GROUP_A)
        rows = [
            _mapped(gid, uid='rest:1', ts=1790271468, content='晚饭 hello world'),
            _mapped(gid, uid='rest:2', ts=1790271470, content='第二条 goodbye'),
        ]
        ingest.ingest_messages(world, rows, now_ms=NOW_MS)
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        # 用 syncer 自己的取数函数断言形状：5 列、(seq, type, aggregate_id, event_type, version)。
        events = syncer._fetch_events(0)
        assert len(events) == 2, [tuple(e) for e in events]
        for event, row in zip(events, rows):
            assert tuple(event)[1] == 'message'
            assert tuple(event)[2] == row['msg_uid']
            assert tuple(event)[3] == 'upsert'
            assert int(tuple(event)[4]) == 1
        result = syncer.run_once()
        assert result == {
            'consumed': 2, 'skipped': 0, 'dead_letters': 0, 'synced_seq': 2,
        }, result
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 2
        docs = {
            r['msg_uid']: r['tokenized_content']
            for r in index.execute('SELECT msg_uid, tokenized_content FROM message_docs')
        }
        for row in rows:
            assert docs[row['msg_uid']] == default_message_tokenizer(row['msg_uid'], row['content'])
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages WHERE fts_messages MATCH ?',
                      ('hello',)) == 1
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages WHERE fts_messages MATCH ?',
                      ('goodbye',)) == 1
        assert _count(world, 'SELECT COUNT(*) FROM sync_dead_letters') == 0
    finally:
        world.close()
        index.close()


def test_outbox_event_survives_syncer_replay():
    '''索引游标被重置后重放同一批：不会产生重复文档（ingest 的 outbox 可安全重放）。'''
    world, index = _pair()
    try:
        gid = _group(world, GROUP_A)
        ingest.ingest_messages(world, [_mapped(gid, uid='rest:1', content='hello')], now_ms=NOW_MS)
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once()['consumed'] == 1
        index.execute('UPDATE index_meta SET value = ? WHERE key = ?', ('0', 'synced_seq'))
        assert syncer.run_once()['consumed'] == 1
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 1
    finally:
        world.close()
        index.close()


# ---------------------------------------------------------------------------
# V3MessageSource（用假 v3 库，不碰真库）
# ---------------------------------------------------------------------------
FAKE_V3_DDL = """
CREATE TABLE messages (
    group_id   TEXT    NOT NULL,
    uid        TEXT    NOT NULL,
    ts         INTEGER NOT NULL DEFAULT 0,
    sender     TEXT    NOT NULL DEFAULT '',
    speaker    TEXT    NOT NULL DEFAULT '',
    content    TEXT    NOT NULL DEFAULT '',
    is_own     INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    request_id TEXT    NOT NULL DEFAULT '',
    UNIQUE (group_id, uid)
)
"""


def _fake_v3(rows):
    '''建一个结构同 v3 的临时库并插入给定行，返回库路径。'''
    d = scratch_dir(prefix='wxbot-studio-fakev3-')
    path = d / 'v3.db'
    conn = db.connect(path)
    try:
        conn.execute(FAKE_V3_DDL)
        conn.executemany(
            'INSERT INTO messages(group_id, uid, ts, sender, speaker, content, is_own,'
            ' created_at, request_id) VALUES(?,?,?,?,?,?,?,?,?)',
            rows,
        )
    finally:
        conn.close()
    return path


def test_v3_source_missing_path_error():
    '''路径不存在：抛带路径的 FileNotFoundError（不替你建库）。'''
    missing = scratch_dir(prefix='wxbot-studio-missing-') / 'nope.db'
    try:
        wechat_io.V3MessageSource(missing)
    except FileNotFoundError as exc:
        assert 'nope.db' in str(exc)
        assert '只读' in str(exc)
    else:
        raise AssertionError('应当抛 FileNotFoundError')


def test_v3_source_is_readonly():
    '''只读打开：query_only=1，写操作必须失败。'''
    path = _fake_v3([_v3_row(uid='rest:1', ts=1790271468)])
    src = wechat_io.V3MessageSource(path)
    try:
        report = src.readonly_report
        assert report['uri_mode'] == 'ro'
        assert report['query_only'] == 1
        # 显式探测：写操作必然被拒（不会留下任何东西）。
        assert src.assert_cannot_write() is not None
        try:
            src.conn.execute('INSERT INTO messages(group_id, uid, ts) VALUES(?,?,?)',
                             ('g', 'x', 1))
        except sqlite3.Error:
            pass
        else:
            raise AssertionError('只读连接居然写入成功')
        try:
            src.conn.execute('DELETE FROM messages')
        except sqlite3.Error:
            pass
        else:
            raise AssertionError('只读连接居然删除成功')
        assert _count(src.conn, 'SELECT COUNT(*) FROM messages') == 1
    finally:
        src.close()
        src.close()  # 幂等


def test_v3_source_iter_since_order_and_paging():
    '''按 (ts, uid) 升序、同秒按 uid 稳定排序；batch 分批但不改变顺序。'''
    rows = [
        _v3_row(uid='rest:3', ts=1790271470, content='c'),
        _v3_row(uid='rest:1', ts=1790271468, content='a'),
        _v3_row(uid='rest:2', ts=1790271470, content='b'),
        _v3_row(uid='rest:0', ts=1790271469, content='mid'),
    ]
    path = _fake_v3(rows)
    src = wechat_io.V3MessageSource(path)
    try:
        batches = list(src.iter_since(0, batch=2))
        assert [len(b) for b in batches] == [2, 2], [len(b) for b in batches]
        flat = [r for b in batches for r in b]
        assert [r['uid'] for r in flat] == ['rest:1', 'rest:0', 'rest:2', 'rest:3']
        assert [r['ts'] for r in flat] == [1790271468, 1790271469, 1790271470, 1790271470]
    finally:
        src.close()


def test_v3_source_watermark_reentrant():
    '''水位可重入：严格 >、以及同秒 after_uid 续读都不漏不重。'''
    rows = [
        _v3_row(uid='rest:1', ts=100),
        _v3_row(uid='rest:2', ts=100),
        _v3_row(uid='rest:3', ts=100),
        _v3_row(uid='rest:4', ts=101),
    ]
    path = _fake_v3(rows)
    src = wechat_io.V3MessageSource(path)
    try:
        # 秒级严格前进：ts=100 的三条全部跳过。
        strict = [r['uid'] for b in src.iter_since(100, batch=10) for r in b]
        assert strict == ['rest:4'], strict
        # 从该秒开头重放：三条都会被重放（ingest 幂等，宁可重放也不漏）。
        replay = [r['uid'] for b in src.iter_since(100, batch=10, after_uid='') for r in b]
        assert replay == ['rest:1', 'rest:2', 'rest:3', 'rest:4'], replay
        # 同秒续读：从 rest:2 之后继续。
        resumed = [
            r['uid'] for b in src.iter_since(100, batch=10, after_uid='rest:2') for r in b
        ]
        assert resumed == ['rest:3', 'rest:4'], resumed
    finally:
        src.close()


def test_v3_source_group_filter_and_limit():
    '''group_id 过滤与 limit 截断都按行生效。'''
    rows = [
        _v3_row(group_id=GROUP_A, uid='rest:1', ts=100),
        _v3_row(group_id=GROUP_B, uid='rest:1', ts=101),
        _v3_row(group_id=GROUP_A, uid='rest:2', ts=102),
    ]
    path = _fake_v3(rows)
    src = wechat_io.V3MessageSource(path)
    try:
        only_b = [r['uid'] for b in src.iter_since(0, group_id=GROUP_B, batch=10) for r in b]
        assert only_b == ['rest:1'], only_b
        limited = [r for b in src.iter_since(0, batch=10, limit=2) for r in b]
        assert len(limited) == 2
        assert [r['ts'] for r in limited] == [100, 101]
        # 每批行数不超过 batch，说明是游标流式而不是整表加载。
        for batch in src.iter_since(0, batch=1):
            assert len(batch) == 1
    finally:
        src.close()


def test_v3_source_bad_batch():
    '''batch / limit 非法时快速失败。'''
    path = _fake_v3([_v3_row()])
    src = wechat_io.V3MessageSource(path)
    try:
        for kwargs in (dict(batch=0), dict(batch=-1), dict(limit=-1)):
            try:
                list(src.iter_since(0, **kwargs))
            except ValueError:
                continue
            raise AssertionError('应当抛 ValueError: ' + repr(kwargs))
    finally:
        src.close()


def test_v3_source_to_ingest_end_to_end():
    '''端到端（假 v3）：读一批 → 映射 → 入库 → 二次全 duplicate。'''
    world = _new_world()
    rows = [
        _v3_row(uid='rest:1', ts=1790271468, content='你好 hello'),
        _v3_row(uid='rest:2', ts=1790271471, content='[图片]'),
        _v3_row(uid='bot:90000001@chatroom:1789846867684', ts=1789846867,
                content='机器人回复', is_own=1),
    ]
    path = _fake_v3(rows)
    src = wechat_io.V3MessageSource(path)
    try:
        gid = _group(world, GROUP_A)
        mapped = [
            wechat_io.map_v3_row(r, group_scope_id=gid)
            for batch in src.iter_since(0, batch=2)
            for r in batch
        ]
        assert len(mapped) == 3
        first = ingest.ingest_messages(world, mapped, now_ms=NOW_MS)
        assert first.inserted == 3, first.as_dict()
        second = ingest.ingest_messages(world, mapped, now_ms=NOW_MS)
        assert second.inserted == 0 and second.duplicate == 3
        ts_list = [
            int(r[0]) for r in world.execute('SELECT ts_ms FROM messages ORDER BY ts_ms')
        ]
        assert ts_list == [1789846867684, 1790271468000, 1790271471000], ts_list
        types = {r[0] for r in world.execute('SELECT msg_type FROM messages')}
        assert types == {'text', 'image'}, types
    finally:
        src.close()
        world.close()


# ---------------------------------------------------------------------------
# 真 v3 只读冒烟（历史用例，缺省隔离；仅显式手工授权）
# ---------------------------------------------------------------------------
@manual_real_data_smoke
def test_real_v3_readonly_smoke():
    '''对真 v3 只做只读冒烟：能读、时间戳合理、身份可生成、写不进去。'''
    real_v3 = wechat_io.default_v3_db_path()
    if not real_v3.is_file():
        raise unittest.SkipTest('真 v3 库不存在，跳过只读冒烟')
    world = _new_world()
    src = wechat_io.V3MessageSource(real_v3)
    try:
        assert src.readonly_report['query_only'] == 1
        assert src.assert_cannot_write() is not None
        first = src.conn.execute('SELECT MIN(ts), MAX(ts) FROM messages').fetchone()
        min_ts, max_ts = int(first[0]), int(first[1])
        assert max_ts > min_ts > 1_000_000_000, (min_ts, max_ts)
        batches = list(src.iter_since(min_ts, batch=2, limit=4))
        flat = [r for b in batches for r in b]
        assert len(flat) == 4, [len(b) for b in batches]
        ts_list = [int(r['ts']) for r in flat]
        assert ts_list == sorted(ts_list)
        gid = _group(world, flat[0]['group_id'])
        mapped = wechat_io.map_v3_row(flat[0], group_scope_id=gid)
        assert mapped['ts_ms'] >= 1_000_000_000_000, mapped['ts_ms']
        assert mapped['msg_uid'].startswith('h1:')
        assert mapped['source_local_id'] == flat[0]['uid']
        assert mapped['identity_version'] == IDENTITY_VERSION_NUMBER
    finally:
        src.close()
        world.close()


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith('test_') and callable(obj)
    ]
    failed = 0
    skipped = 0
    passed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print('PASS ' + name)
        except unittest.SkipTest as exc:
            skipped += 1
            print('SKIP ' + name + ' :: ' + str(exc))
        except Exception:
            failed += 1
            print('FAIL ' + name)
            traceback.print_exc()
    print('')
    print(str(passed) + ' passed, ' + str(failed) + ' failed, ' + str(skipped) + ' skipped')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
