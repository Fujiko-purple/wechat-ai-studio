'''tests.search · Outbox 消费循环（IndexSyncer）测试。

覆盖：干净消费 / 重复消费幂等 / 消息不存在时删除 / 内容更新替换 FTS 项 /
延后聚合类型只记账 / 失败重试到死信跳过 / 游标不回退 / 整批回滚。
对应母文档 §7.2 与 docs/adr/ADR-005-outbox-dead-letter.md §7。

可直接运行：python tests/search/test_syncer_consume.py
'''
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.search.syncer import IndexSyncer, default_message_tokenizer  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

TS = '2026-12-10T00:00:00Z'
NOW_MS = 1765000000000


class Boom(Exception):
    '''测试用异常：模拟单条事件永久处理失败。'''


def _pair():
    '''建一对临时的 world.db / index.db 连接（都不共享数据）。'''
    d = scratch_dir(prefix='wxbot-studio-syncer-')
    world = db.connect(d / 'world.db', synchronous='FULL')
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    index = db.connect(d / 'index.db', synchronous='NORMAL')
    schema_index.init(index)
    return world, index


def _group(world, wx_group_id='wg-1'):
    gid = world.execute(
        'INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)',
        ('group', 'gk-' + wx_group_id, TS),
    ).lastrowid
    world.execute(
        'INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)'
        ' VALUES(?, ?, ?, ?, ?)',
        (gid, wx_group_id, '测试群', TS, TS),
    )
    return int(gid)


def _message(world, gid, msg_uid='msg-1', content='你好 hello', ts_ms=1700000000000):
    world.execute(
        'INSERT INTO messages(msg_uid, group_scope_id, content, ts_ms, created_at)'
        ' VALUES(?, ?, ?, ?, ?)',
        (msg_uid, int(gid), content, int(ts_ms), TS),
    )
    return msg_uid


def _event(world, aggregate_type, aggregate_id, event_type='upsert'):
    cur = world.execute(
        'INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type, created_at)'
        ' VALUES(?, ?, ?, ?)',
        (aggregate_type, str(aggregate_id), event_type, TS),
    )
    return int(cur.lastrowid)


def _seed_doc(index, msg_uid, tokenized_content, gid=1, ts_ms=1700000000000):
    '''手工造一条已索引文档，模拟上一个 generation 留下的行。'''
    index.execute(
        'INSERT INTO message_docs(msg_uid, group_scope_id, ts_ms, tokenized_content,'
        ' source_version, content_hash) VALUES(?, ?, ?, ?, 1, ?)',
        (msg_uid, int(gid), int(ts_ms), tokenized_content, 'seed'),
    )
    doc_id = index.execute(
        'SELECT doc_id FROM message_docs WHERE msg_uid = ?', (msg_uid,)
    ).fetchone()[0]
    index.execute(
        'INSERT INTO fts_messages(rowid, tokenized_content) VALUES(?, ?)',
        (int(doc_id), tokenized_content),
    )
    return int(doc_id)


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def _fts_hits(index, term):
    '''用 MATCH 验证 FTS 里真的有这一项（不是只看内容表）。'''
    return _count(index, 'SELECT COUNT(*) FROM fts_messages WHERE fts_messages MATCH ?', (term,))


def _ok(consumed, skipped, dead, seq):
    return {'consumed': consumed, 'skipped': skipped, 'dead_letters': dead, 'synced_seq': seq}


def test_consume_message_event():
    '''干净消费：1 条 message 事件 → 1 行 message_docs + FTS 可查 + 游标 1。'''
    world, index = _pair()
    try:
        gid = _group(world)
        uid = _message(world, gid, content='晚饭 hello world')
        _event(world, 'message', uid)
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        result = syncer.run_once()
        assert result == _ok(1, 0, 0, 1), result
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        row = index.execute(
            'SELECT msg_uid, group_scope_id, ts_ms, tokenized_content FROM message_docs'
        ).fetchone()
        assert row[0] == uid
        assert int(row[1]) == gid
        assert int(row[2]) == 1700000000000
        assert row[3] == default_message_tokenizer(uid, '晚饭 hello world')
        assert _fts_hits(index, 'hello') == 1, 'fts_messages 应能查到 hello'
    finally:
        world.close()
        index.close()


def test_repeat_consume_is_idempotent():
    '''重复消费：再跑一次 run_once 不产生第二行、fts 不重复、游标不动。'''
    world, index = _pair()
    try:
        gid = _group(world)
        uid = _message(world, gid, content='晚饭 hello world')
        _event(world, 'message', uid)
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once() == _ok(1, 0, 0, 1)
        assert syncer.run_once() == _ok(0, 0, 0, 1), '没有新事件时游标不得变化'
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 1
        assert _fts_hits(index, 'hello') == 1
        # 同一条事件被重放（模拟回滚后重放）：仍然只能有一行、一个 FTS 项。
        index.execute('UPDATE index_meta SET value = ? WHERE key = ?', ('0', 'synced_seq'))
        assert syncer.run_once() == _ok(1, 0, 0, 1)
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 1
        assert _fts_hits(index, 'hello') == 1
    finally:
        world.close()
        index.close()


def test_missing_message_deletes_doc():
    '''消息不存在：事件指向已消失的 msg_uid → message_docs 与 FTS 行都被删掉。'''
    world, index = _pair()
    try:
        _group(world)
        _seed_doc(index, 'msg-gone', '陈旧 legacy')
        assert _fts_hits(index, 'legacy') == 1
        _event(world, 'message', 'msg-gone')
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once() == _ok(1, 0, 0, 1)
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 0
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 0
        assert _fts_hits(index, 'legacy') == 0
    finally:
        world.close()
        index.close()


def test_content_update_replaces_fts_entry():
    '''内容更新：先 delete 旧 FTS 项再 insert 新项，旧词不再命中。'''
    world, index = _pair()
    try:
        gid = _group(world)
        uid = _message(world, gid, content='晚饭 hello')
        _event(world, 'message', uid)
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once() == _ok(1, 0, 0, 1)
        assert _fts_hits(index, 'hello') == 1
        world.execute('UPDATE messages SET content = ? WHERE msg_uid = ?', ('改成 goodbye', uid))
        _event(world, 'message', uid)
        assert syncer.run_once() == _ok(1, 0, 0, 2)
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 1
        assert _fts_hits(index, 'goodbye') == 1
        assert _fts_hits(index, 'hello') == 0, '旧 FTS 项必须被 delete 掉'
    finally:
        world.close()
        index.close()


def test_deferred_aggregate_types_advance_cursor():
    '''其他聚合类型本波不落库，但必须记账并让游标前进（否则永久堵队列）。'''
    world, index = _pair()
    try:
        _group(world)
        _event(world, 'object', '42')
        _event(world, 'alias', '7')
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once() == _ok(2, 0, 0, 2)
        assert syncer.last_deferred == {'object': 1, 'alias': 1}, syncer.last_deferred
        for table in ('message_docs', 'chunks', 'episode_docs', 'embeddings'):
            assert _count(index, 'SELECT COUNT(*) FROM ' + table) == 0, table
        assert _count( world, 'SELECT COUNT(*) FROM sync_dead_letters') == 0
    finally:
        world.close()
        index.close()


def test_failure_retries_then_skips():
    '''失败重试：注入抛异常的 tokenizer，attempts 累加到 5 后跳过并越过该 seq。'''
    world, index = _pair()
    try:
        gid = _group(world)
        uid = _message(world, gid, content='这条注定失败')
        _event(world, 'message', uid)

        def boom(msg_uid, content):
            raise Boom('故意失败')

        syncer = IndexSyncer(world, index, tokenizer=boom, now_ms=NOW_MS)
        for attempt in range(1, 5):
            result = syncer.run_once()
            assert result == _ok(0, 0, 1, 0), (attempt, result)
            assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 0
            row = world.execute(
                'SELECT attempts, reason_code, detail, resolved_at FROM sync_dead_letters WHERE seq = ?',
                (1,),
            ).fetchone()
            assert row is not None, '每次失败都必须写死信（不许静默 continue）'
            assert int(row[0]) == attempt, (attempt, row[0])
            assert row[1] == 'event_payload_invalid'
            assert row[2] == 'Boom', 'detail 只写异常类型名'
            assert row[3] is None

        # 第 5 次：attempts 到上限 → 先写死信，再跳过该 seq。
        result = syncer.run_once()
        assert result == _ok(0, 1, 1, 1), result
        row = world.execute(
            'SELECT attempts, resolved_at FROM sync_dead_letters WHERE seq = ?', (1,)
        ).fetchone()
        assert int(row[0]) == 5
        assert row[1] is None, '跳过不等于解决，死信仍需人工回补'
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 0

        # 跳过之后，后面的正常事件照常消费（队列不再停摆）。
        good_uid = _message(world, gid, msg_uid='msg-good', content='后面 hello')
        _event(world, 'message', good_uid)
        healthy = IndexSyncer(world, index, now_ms=NOW_MS)
        assert healthy.run_once() == _ok(1, 0, 0, 2)
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _fts_hits(index, 'hello') == 1
    finally:
        world.close()
        index.close()


def test_batch_failure_rolls_back_whole_batch():
    '''单条失败且未到上限：整批回滚，先前事件已写入索引也必须一起撤销。'''
    world, index = _pair()
    try:
        gid = _group(world)
        _message(world, gid, msg_uid='msg-a', content='正常 hello')
        _message(world, gid, msg_uid='msg-b', content='注定失败')
        _event(world, 'message', 'msg-a')
        _event(world, 'message', 'msg-b')

        def flaky(msg_uid, content):
            if msg_uid == 'msg-b':
                raise Boom('故意失败')
            return default_message_tokenizer(msg_uid, content)

        syncer = IndexSyncer(world, index, tokenizer=flaky, now_ms=NOW_MS)
        result = syncer.run_once()
        assert result == _ok(0, 0, 1, 0), result
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 0, '整批需回滚'
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 0
        assert syncer._read_synced_seq() == 0
        assert _count(world, 'SELECT COUNT(*) FROM sync_dead_letters WHERE seq = 2') == 1
    finally:
        world.close()
        index.close()


def test_consumed_cursor_not_rewound():
    '''已消费的游标不回退：后续批次失败时只能停在旧值，不能退回 0。'''
    world, index = _pair()
    try:
        gid = _group(world)
        _message(world, gid, msg_uid='msg-1', content='第一条 hello')
        _event(world, 'message', 'msg-1')
        syncer = IndexSyncer(world, index, now_ms=NOW_MS)
        assert syncer.run_once() == _ok(1, 0, 0, 1)

        _message(world, gid, msg_uid='msg-2', content='第二条 hello')
        _event(world, 'message', 'msg-2')

        def flaky(msg_uid, content):
            if msg_uid == 'msg-2':
                raise Boom('故意失败')
            return default_message_tokenizer(msg_uid, content)

        failing = IndexSyncer(world, index, tokenizer=flaky, now_ms=NOW_MS)
        assert failing.run_once() == _ok(0, 0, 1, 1), '失败批次不得把游标拉回 0'
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 1
        assert _fts_hits(index, 'hello') == 1

        # 修好数据后重放同一批：从 1 继续，不重复写第一条。
        healthy = IndexSyncer(world, index, now_ms=NOW_MS)
        assert healthy.run_once() == _ok(1, 0, 0, 2)
        assert _count(index, 'SELECT COUNT(*) FROM message_docs') == 2
        assert _count(index, 'SELECT COUNT(*) FROM fts_messages') == 2
    finally:
        world.close()
        index.close()


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith('test_') and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print('PASS ' + name)
        except Exception:
            failed += 1
            print('FAIL ' + name)
            traceback.print_exc()
    print('')
    print(str(len(tests) - failed) + ' passed, ' + str(failed) + ' failed')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
