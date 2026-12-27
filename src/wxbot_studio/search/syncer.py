"""search.syncer · Outbox 消费者与游标一致性巡检。

状态：支持消息全文增量、游标、失败重试和死信。知识变更由 approved_sync 单独核对。

职责：
- 按 seq 批次读取事件，回读权威库当前状态
- 消息全文、FTS 与 synced_seq 同一事务提交
- 幂等 upsert / delete
- 游标一致性巡检（补齐母文档 §21 未定义的检查项）

不做：
- 不在事务外推进 synced_seq
- 不让多个消费者同时推进同一游标
- 不在没有死信记录的情况下捕获异常后静默 continue（ADR-005 §5）

契约：docs/contracts/outbox-sync.md；母文档 §7；docs/adr/ADR-005-outbox-dead-letter.md
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

DEFAULT_LAG_WARN = 1000


def _scalar(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row is not None else None


def _names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}


def _issue(code, message, level, detail=None):
    return {"code": code, "level": level, "message": message, "detail": detail or {}}


def check_outbox_cursor_integrity(world, index, *, lag_warn=DEFAULT_LAG_WARN):
    """校验 world.db 的 outbox 与 index.db 的 synced_seq 是否一致。

    六项检查见 docs/adr/ADR-005-outbox-dead-letter.md §8：
      C1 游标越界 / C2 同步积压 / C3 序号空洞
      C4 索引孤儿 / C5 归档残留 / C6 死信未跳过

    world 与 index 是两个独立连接（不跨库 JOIN）。
    返回 {ok, errors[], warnings[], stats{}}；ok 为真仅表示无 error。
    """
    index_names = _names(index)
    if "index_meta" not in index_names or "chunks" not in index_names:
        raise RuntimeError("index.db 未初始化：缺少 index_meta 或 chunks")

    errors = []
    warnings = []
    stats = {}

    max_seq = int(_scalar(world, "SELECT COALESCE(MAX(seq), 0) FROM outbox_events") or 0)
    min_seq = int(_scalar(world, "SELECT COALESCE(MIN(seq), 0) FROM outbox_events") or 0)
    events = int(_scalar(world, "SELECT COUNT(*) FROM outbox_events") or 0)
    raw = _scalar(index, "SELECT value FROM index_meta WHERE key = ?", ("synced_seq",))
    synced = int(raw) if raw is not None and str(raw).isdigit() else 0
    lag = max_seq - synced
    stats.update({
        "outbox_max_seq": max_seq,
        "outbox_min_seq": min_seq,
        "outbox_events": events,
        "synced_seq": synced,
        "lag": lag,
    })

    # C1 游标越界
    if synced > max_seq:
        errors.append(_issue(
            "cursor_ahead_of_outbox",
            "synced_seq 大于 outbox 最大 seq，索引领先于权威库",
            "error",
            {"synced_seq": synced, "max_seq": max_seq},
        ))

    # C2 同步积压
    if lag > lag_warn:
        warnings.append(_issue(
            "outbox_lag",
            "同步积压超过阈值",
            "warning",
            {"lag": lag, "lag_warn": lag_warn},
        ))

    # C3 序号空洞
    if events and (max_seq - min_seq + 1) != events:
        warnings.append(_issue(
            "outbox_seq_gap",
            "outbox 事件序号存在空洞（可能有人清理过 outbox）",
            "warning",
            {"min_seq": min_seq, "max_seq": max_seq, "count": events},
        ))

    # C4 / C5 索引孤儿与归档残留
    world_objects = {str(r[0]) for r in world.execute("SELECT id FROM objects").fetchall()}
    world_messages = {r[0] for r in world.execute("SELECT msg_uid FROM messages").fetchall()}
    archived = {
        str(r[0])
        for r in world.execute("SELECT id FROM objects WHERE status = ?", ("archived",)).fetchall()
    }

    object_parents = set()
    message_parents = set()
    episode_parents = set()
    for parent_type, parent_id in index.execute(
        "SELECT DISTINCT parent_type, parent_id FROM chunks"
    ).fetchall():
        if parent_type == "message":
            message_parents.add(parent_id)
        elif parent_type == "episode":
            episode_parents.add(parent_id)
        else:
            object_parents.add(parent_id)

    if "message_docs" in index_names:
        message_parents |= {r[0] for r in index.execute("SELECT msg_uid FROM message_docs").fetchall()}
    if "episode_docs" in index_names:
        episode_parents |= {
            r[0] for r in index.execute("SELECT episode_object_id FROM episode_docs").fetchall()
        }

    orphan_objects = sorted(p for p in object_parents if p not in world_objects)
    orphan_episodes = sorted(p for p in episode_parents if p not in world_objects)
    orphan_messages = sorted(p for p in message_parents if p not in world_messages)
    archived_indexed = sorted(p for p in (object_parents | episode_parents) if p in archived)

    stats.update({
        "index_object_parents": len(object_parents),
        "index_message_parents": len(message_parents),
        "index_episode_parents": len(episode_parents),
    })

    if orphan_objects:
        errors.append(_issue(
            "index_orphan_object",
            "索引中存在指向不存在对象的 chunk",
            "error",
            {"count": len(orphan_objects), "sample": orphan_objects[:10]},
        ))
    if orphan_episodes:
        errors.append(_issue(
            "index_orphan_episode",
            "索引中存在指向不存在 Episode 的记录",
            "error",
            {"count": len(orphan_episodes), "sample": orphan_episodes[:10]},
        ))
    if orphan_messages:
        errors.append(_issue(
            "index_orphan_message",
            "索引中存在指向不存在消息的文档",
            "error",
            {"count": len(orphan_messages), "sample": orphan_messages[:10]},
        ))
    if archived_indexed:
        errors.append(_issue(
            "archived_object_indexed",
            "已归档对象仍留在索引中",
            "error",
            {"count": len(archived_indexed), "sample": archived_indexed[:10]},
        ))

    # C6 死信（表存在才检查，ADR-005 尚未批准前不强制）
    if "sync_dead_letters" in _names(world):
        pending = int(
            _scalar(world, "SELECT COUNT(*) FROM sync_dead_letters WHERE resolved_at IS NULL") or 0
        )
        stuck = int(
            _scalar(
                world,
                "SELECT COUNT(*) FROM sync_dead_letters WHERE resolved_at IS NULL AND seq >= ?",
                (synced,),
            )
            or 0
        )
        stats.update({"dead_letters_pending": pending, "dead_letters_stuck": stuck})
        if stuck:
            errors.append(_issue(
                "dead_letter_not_skipped",
                "存在未被跳过的死信，游标仍被卡住",
                "error",
                {"count": stuck},
            ))
        elif pending:
            warnings.append(_issue(
                "dead_letter_pending",
                "存在未处理的死信",
                "warning",
                {"count": pending},
            ))

    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}

# ===========================================================================
# W1 分片 B · Outbox 消费循环（母文档 §7.2、ADR-005）
# ===========================================================================
# 说明：以下为追加实现，上方 check_outbox_cursor_integrity 未改动一行。
# import 放在文件末尾，是为遵守「只允许在文件末尾追加」的写域约定。

from . import tokenizer as tokmod
from .chunker import content_hash as message_hash
import time
from datetime import datetime, timezone

#: 死信重试上限默认值（ADR-005 §7）。
DEFAULT_DEAD_LETTER_MAX_ATTEMPTS = 5
#: 本波统一使用的死信原因码（ADR-005 §7 建议值之一）。
DEAD_LETTER_REASON_PAYLOAD_INVALID = 'event_payload_invalid'
#: 本波只实现 message 聚合；其余聚合类型只记账不落库，但游标照常前进。
DEFERRED_AGGREGATE_TYPES = ('object', 'alias', 'group_member', 'group', 'account_group')


class _BatchAborted(Exception):
    '''内部信号：本批整体回滚、游标不前进（ADR-005 §7「回滚本批，稍后重放」）。

    不向调用方抛出：run_once 会把它翻译成 consumed = 0 的结果字典。
    '''


def default_message_tokenizer(msg_uid, content):
    """Use the same token stream as a rebuild, including CJK bigrams."""
    return tokmod.tokenize(str(content))


def _iso_from_ms(ms):
    '''Unix 毫秒转 ISO-8601 UTC 字符串（sync_dead_letters 的时间列格式）。'''
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class IndexSyncer:
    '''Outbox 消费循环：把 world.db 的事件增量落到 index.db。

    状态：M0 部分实现（W1 分片 B）。本波只实现 message 聚合；object / alias /
    group / group_member / account_group 只记账不落库，留给后续波次。

    职责：
    - 按 synced_seq 取 seq > 游标的批次，逐条回读权威库当前状态（§7.2-2/3）
    - message：upsert message_docs，并向 fts_messages 显式 delete（旧 doc_id +
      旧 tokenized_content）再 insert（新的）（§3.3，不依赖触发器）
    - 索引写入与 synced_seq 更新在同一个 index 事务内提交（§7.2-5/6）
    - 单事件失败写 sync_dead_letters（world.db 独立事务）；未到上限则本批回滚、
      游标不前进；到上限才跳过该 seq 并继续（ADR-005 §5/§7）

    不做：
    - 不在事务外推进 synced_seq，也不先推进游标再写死信（ADR-005 §10-2）
    - 不在没有死信记录的情况下吞掉异常（ADR-005 §10-1）
    - 不写 chunks / embeddings（W2 的切片与向量）
    - 不反向写 world.db 的业务表（AGENTS 铁律 2）
    '''

    def __init__(self, world, index, *, batch_size=100,
                 dead_letter_max_attempts=DEFAULT_DEAD_LETTER_MAX_ATTEMPTS,
                 tokenizer=None, now_ms=None):
        '''world / index 是两个独立连接（由 storage.db.connect 建），不跨库、不 ATTACH。

        tokenizer(msg_uid, content) -> str，默认走 default_message_tokenizer。
        now_ms 可以是可调用对象或整数毫秒；只用于死信时间戳，便于测试固定时间。
        '''
        if int(batch_size) <= 0:
            raise ValueError('batch_size 必须为正整数')
        if int(dead_letter_max_attempts) <= 0:
            raise ValueError('dead_letter_max_attempts 必须为正整数')
        self.world = world
        self.index = index
        self.batch_size = int(batch_size)
        self.dead_letter_max_attempts = int(dead_letter_max_attempts)
        self.tokenizer = tokenizer if tokenizer is not None else default_message_tokenizer
        self._now_ms = now_ms
        #: 最近一次 run_once 中本波不落库（延后）的聚合类型计数，便于观测。
        self.last_deferred = {}

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------
    def run_once(self):
        '''消费一个批次，返回 {consumed, skipped, dead_letters, synced_seq}。

        consumed     本批真正提交的已处理事件数（含延后聚合类型，不含被跳过者）
        skipped      达到死信上限后被跳过的事件数
        dead_letters 本批写入或累加的 sync_dead_letters 行数
        synced_seq   本次结束后的游标；失败回滚时等于进入时的值
        '''
        start_seq = self._read_synced_seq()
        events = self._fetch_events(start_seq)
        self.last_deferred = {}
        if not events:
            return {'consumed': 0, 'skipped': 0, 'dead_letters': 0, 'synced_seq': start_seq}

        consumed = 0
        skipped = 0
        dead_letters = 0
        deferred = {}
        cursor = start_seq
        # 调用方已开事务时不能再 BEGIN（SQLite 不支持嵌套），改用 savepoint 收口。
        nested = bool(self.index.in_transaction)
        if nested:
            self.index.execute('SAVEPOINT wxbot_syncer_run')
        else:
            self.index.execute('BEGIN IMMEDIATE')
        try:
            for ev in events:
                seq = int(ev[0])
                aggregate_type = str(ev[1])
                # 单事件 savepoint：失败时只撤销这一条的部分写入，再决定整批去留。
                self.index.execute('SAVEPOINT wxbot_syncer_ev')
                try:
                    if aggregate_type == 'message':
                        self._sync_message(ev)
                    else:
                        # 本波不落库：只记账。游标必须前进，否则这些事件会永久堵住队列。
                        if aggregate_type not in DEFERRED_AGGREGATE_TYPES:
                            raise ValueError('未知 aggregate_type：' + aggregate_type)
                        deferred[aggregate_type] = deferred.get(aggregate_type, 0) + 1
                    consumed += 1
                    self.index.execute('RELEASE wxbot_syncer_ev')
                except Exception as exc:
                    self.index.execute('ROLLBACK TO wxbot_syncer_ev')
                    self.index.execute('RELEASE wxbot_syncer_ev')
                    attempts = self._record_dead_letter(ev, exc)
                    dead_letters += 1
                    if attempts < self.dead_letter_max_attempts:
                        # 还可重试：整批回滚、游标不前进；attempts 已持久化在 world.db。
                        raise _BatchAborted(seq) from exc
                    # 到上限：死信已先落库，再跳过该 seq 并继续处理后面的（顺序不可颠倒）。
                    skipped += 1
                cursor = seq
            self._write_synced_seq(cursor)
            if nested:
                self.index.execute('RELEASE wxbot_syncer_run')
            else:
                self.index.execute('COMMIT')
        except _BatchAborted:
            self._rollback_index(nested)
            self.last_deferred = deferred
            # 回滚后游标由库里的值说了算，绝不在内存里前进。
            return {'consumed': 0, 'skipped': 0, 'dead_letters': dead_letters,
                    'synced_seq': self._read_synced_seq()}
        except Exception:
            self._rollback_index(nested)
            raise
        self.last_deferred = deferred
        return {'consumed': consumed, 'skipped': skipped, 'dead_letters': dead_letters,
                'synced_seq': cursor}

    # ------------------------------------------------------------------
    # 读游标 / 取批次 / 事务收口
    # ------------------------------------------------------------------
    def _read_synced_seq(self):
        '''读 index_meta.synced_seq；键缺失报错，取值非数字按 0 处理（需要重建）。'''
        row = self.index.execute(
            'SELECT value FROM index_meta WHERE key = ?', ('synced_seq',)
        ).fetchone()
        if row is None:
            raise RuntimeError('index.db 未初始化：index_meta 缺少 synced_seq')
        raw = str(row[0])
        return int(raw) if raw.isdigit() else 0

    def _write_synced_seq(self, seq):
        '''在 index 事务内推进游标；本方法必须先于 COMMIT 调用。'''
        cur = self.index.execute(
            'UPDATE index_meta SET value = ? WHERE key = ?', (str(int(seq)), 'synced_seq')
        )
        if cur.rowcount == 0:
            raise RuntimeError('index_meta 缺少 synced_seq，无法推进游标')

    def _fetch_events(self, after_seq):
        '''取 seq > 游标的批次（§7.2-2）。world 侧只读，本方法不加写锁。'''
        return self.world.execute(
            'SELECT seq, aggregate_type, aggregate_id, event_type, aggregate_version'
            ' FROM outbox_events WHERE seq > ? ORDER BY seq LIMIT ?',
            (int(after_seq), self.batch_size),
        ).fetchall()

    def _rollback_index(self, nested):
        if nested:
            self.index.execute('ROLLBACK TO wxbot_syncer_run')
            self.index.execute('RELEASE wxbot_syncer_run')
        elif self.index.in_transaction:
            self.index.execute('ROLLBACK')

    # ------------------------------------------------------------------
    # 死信（world.db 独立事务）
    # ------------------------------------------------------------------
    def _record_dead_letter(self, ev, exc):
        '''同 seq 累加 attempts 并返回新值；reason_code 固定 event_payload_invalid。

        detail 只写异常类型名，不写正文（脱敏要求）。写死信与推进游标是两步，
        本方法只负责前者，且必须早于任何游标推进（ADR-005 §5-1）。
        '''
        seq = int(ev[0])
        aggregate_type = str(ev[1])
        aggregate_id = str(ev[2])
        stamp = _iso_from_ms(self._now_millis())
        row = self.world.execute(
            'SELECT attempts FROM sync_dead_letters WHERE seq = ?', (seq,)
        ).fetchone()
        attempts = (int(row[0]) if row is not None else 0) + 1
        detail = type(exc).__name__
        own_tx = not self.world.in_transaction
        if own_tx:
            self.world.execute('BEGIN IMMEDIATE')
        try:
            self.world.execute(
                'INSERT INTO sync_dead_letters(seq, aggregate_type, aggregate_id, attempts,'
                ' reason_code, detail, first_seen_at, last_try_at)'
                ' VALUES(?, ?, ?, ?, ?, ?, ?, ?)'
                ' ON CONFLICT(seq) DO UPDATE SET'
                '  aggregate_type = excluded.aggregate_type,'
                '  aggregate_id = excluded.aggregate_id,'
                '  attempts = excluded.attempts,'
                '  reason_code = excluded.reason_code,'
                '  detail = excluded.detail,'
                '  last_try_at = excluded.last_try_at',
                (seq, aggregate_type, aggregate_id, attempts,
                 DEAD_LETTER_REASON_PAYLOAD_INVALID, detail, stamp, stamp),
            )
            if own_tx:
                self.world.execute('COMMIT')
        except Exception:
            if own_tx and self.world.in_transaction:
                self.world.execute('ROLLBACK')
            raise
        return attempts

    def _now_millis(self):
        n = self._now_ms
        if n is None:
            return int(time.time() * 1000)
        if callable(n):
            return int(n())
        return int(n)

    # ------------------------------------------------------------------
    # message 聚合
    # ------------------------------------------------------------------
    def _sync_message(self, ev):
        '''回读 messages 当前状态，幂等 upsert 或删除派生文档（§7.2-3/4）。'''
        msg_uid = str(ev[2])
        event_type = str(ev[3])
        if event_type in ('delete', 'archive'):
            self._delete_message_doc(msg_uid)
            return
        row = self.world.execute(
            'SELECT msg_uid, group_scope_id, ts_ms, content FROM messages WHERE msg_uid = ?',
            (msg_uid,),
        ).fetchone()
        if row is None:
            # 权威库已没有这条消息：按 aggregate identity 清理派生数据。
            self._delete_message_doc(msg_uid)
            return
        view = message_view(row[3])
        tokenized = self.tokenizer(str(row[0]), view.text if view.spoken else "")
        if not isinstance(tokenized, str):
            raise TypeError('tokenizer 必须返回 str，实际为 ' + type(tokenized).__name__)
        content_hash = message_hash('', str(row[3] or ''))
        source_version = int(ev[4]) if ev[4] is not None else 1
        self._upsert_message_doc(
            str(row[0]), int(row[1]), int(row[2]), tokenized, source_version, content_hash
        )

    def _upsert_message_doc(self, msg_uid, group_scope_id, ts_ms,
                            tokenized_content, source_version, content_hash):
        '''先删旧 FTS 项 → upsert 内容表 → 用新 doc_id 插新 FTS 项（§3.3 顺序）。

        不因为「内容没变」提前返回：重复消费同样要能修掉 FTS 与内容表的漂移，
        而 delete + insert 的净效果本来就是幂等的。
        '''
        old = self.index.execute(
            'SELECT doc_id, tokenized_content FROM message_docs WHERE msg_uid = ?', (msg_uid,)
        ).fetchone()
        if old is not None:
            self._fts_delete(int(old[0]), str(old[1]))
        self.index.execute(
            'INSERT INTO message_docs(msg_uid, group_scope_id, ts_ms, tokenized_content,'
            ' source_version, content_hash) VALUES(?, ?, ?, ?, ?, ?)'
            ' ON CONFLICT(msg_uid) DO UPDATE SET'
            '  group_scope_id = excluded.group_scope_id,'
            '  ts_ms = excluded.ts_ms,'
            '  tokenized_content = excluded.tokenized_content,'
            '  source_version = excluded.source_version,'
            '  content_hash = excluded.content_hash',
            (msg_uid, int(group_scope_id), int(ts_ms), tokenized_content,
             int(source_version), content_hash),
        )
        doc = self.index.execute(
            'SELECT doc_id FROM message_docs WHERE msg_uid = ?', (msg_uid,)
        ).fetchone()
        if doc is None:
            raise RuntimeError('message_docs upsert 后读不到 doc_id：' + msg_uid)
        self.index.execute(
            'INSERT INTO fts_messages(rowid, tokenized_content) VALUES(?, ?)',
            (int(doc[0]), tokenized_content),
        )

    def _delete_message_doc(self, msg_uid):
        '''先取旧 doc_id/tokenized_content 发 FTS delete，再删内容表行（§3.3）。'''
        old = self.index.execute(
            'SELECT doc_id, tokenized_content FROM message_docs WHERE msg_uid = ?', (msg_uid,)
        ).fetchone()
        if old is None:
            return False
        self._fts_delete(int(old[0]), str(old[1]))
        self.index.execute('DELETE FROM message_docs WHERE msg_uid = ?', (msg_uid,))
        return True

    def _fts_delete(self, rowid, tokenized_content):
        '''向 external-content FTS5 虚表显式发 delete 命令（不使用触发器）。'''
        self.index.execute(
            'INSERT INTO fts_messages(fts_messages, rowid, tokenized_content) VALUES(?, ?, ?)',
            ('delete', int(rowid), str(tokenized_content)),
        )

