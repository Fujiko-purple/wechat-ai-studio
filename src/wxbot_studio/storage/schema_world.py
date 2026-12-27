"""storage.schema_world · world.db 建表与逐步迁移。

状态：M0 实现（建表 + 幂等迁移 + 逐步升级 + 全局作用域种子）。

职责：
- v1 建表：按 docs/contracts/database-schema.md §2（DDL 逐字取自母文档 §5.1–§5.8）
- 逐步迁移：MIGRATIONS 按版本号顺序应用，每一步单独登记 schema_migrations
- v2 增量：sync_dead_letters（Outbox 死信账本，见 ADR-005，2026-12-10 批准）
- v3 增量：runtime_channels、runtime_turns、runtime_receipts（连续接收，见 ADR-018）
- v7 增量：正式分类与分类辅助设置（ADR-032）
- v8 增量：受审字段模板、通用 record、分类合并/拆分血缘（ADR-033 §2）
- ensure_global_scope：初始化时创建且仅创建一条 Global Scope

不做：
- 不静默重建权威库（§4.3）：已有表但没有迁移记录时直接报错
- 不改写 v1 DDL 文本（不把 CREATE TABLE 换成 IF NOT EXISTS）
- 不跳版本：v1 未应用时不会只应用 v2

契约：docs/contracts/database-schema.md §2；母文档 §5；docs/adr/ADR-005-outbox-dead-letter.md
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from .schema_media import DDL as DDL_V4
from .schema_channel import DDL as CHANNEL_DDL
from .schema_import import DDL as IMPORT_DDL
from .schema_classification import DDL as CLASSIFICATION_DDL
from .schema_records import DDL as RECORDS_DDL
from .schema_reorg_migration import DDL as REORG_MIGRATION_DDL, TABLES as REORG_TABLES

WORLD_SCHEMA_VERSION = 9

#: v1：母文档 §5.1–§5.8 的 DDL，逐字保留。
DDL_V1 = r"""
-- §5.1 Schema 基础表
CREATE TABLE schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL,
    checksum    TEXT NOT NULL
);

CREATE TABLE scopes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type  TEXT NOT NULL CHECK (scope_type IN ('global', 'account', 'group')),
    scope_key   TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    UNIQUE (id, scope_type)
);

CREATE UNIQUE INDEX uq_scopes_single_global
ON scopes(scope_type)
WHERE scope_type = 'global';

CREATE TABLE accounts (
    scope_id      INTEGER PRIMARY KEY,
    scope_type    TEXT NOT NULL DEFAULT 'account' CHECK (scope_type = 'account'),
    account_id    TEXT NOT NULL UNIQUE,
    subject_wxid  TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE CASCADE
);

CREATE TABLE groups (
    scope_id       INTEGER PRIMARY KEY,
    scope_type     TEXT NOT NULL DEFAULT 'group' CHECK (scope_type = 'group'),
    wx_group_id    TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL DEFAULT '',
    enabled        INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    settings_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE CASCADE
);

CREATE TABLE account_groups (
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE CASCADE,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE CASCADE,
    state             TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'inactive')),
    version           INTEGER NOT NULL DEFAULT 1,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (account_scope_id, group_scope_id)
);

-- §5.2 Objects 超类型与六大子表
CREATE TABLE objects (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    object_type  TEXT NOT NULL CHECK (
        object_type IN ('member', 'work', 'chapter', 'entity', 'meme', 'episode')
    ),
    scope_id     INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    version      INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (id, object_type),
    UNIQUE (id, object_type, scope_id)
);

CREATE INDEX idx_objects_scope_status
ON objects(scope_id, status, object_type);

CREATE TABLE members (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'member' CHECK (object_type = 'member'),
    scope_id        INTEGER NOT NULL,
    scope_type      TEXT NOT NULL DEFAULT 'global' CHECK (scope_type = 'global'),
    wxid            TEXT UNIQUE,
    display_name    TEXT NOT NULL,
    profile_summary TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE RESTRICT
);

CREATE TABLE group_members (
    group_scope_id        INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    member_object_id      INTEGER NOT NULL REFERENCES members(object_id) ON DELETE RESTRICT,
    group_nickname        TEXT NOT NULL DEFAULT '',
    group_profile_summary TEXT NOT NULL DEFAULT '',
    recent_status         TEXT NOT NULL DEFAULT '',
    active                INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version               INTEGER NOT NULL DEFAULT 1,
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (group_scope_id, member_object_id)
);

CREATE TABLE works (
    object_id          INTEGER PRIMARY KEY,
    object_type        TEXT NOT NULL DEFAULT 'work' CHECK (object_type = 'work'),
    scope_id           INTEGER NOT NULL,
    title              TEXT NOT NULL,
    work_type          TEXT NOT NULL DEFAULT 'novel',
    author_object_id   INTEGER REFERENCES members(object_id) ON DELETE RESTRICT,
    overview           TEXT NOT NULL DEFAULT '',
    worldview_summary  TEXT NOT NULL DEFAULT '',
    UNIQUE (object_id, scope_id),
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE chapters (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'chapter' CHECK (object_type = 'chapter'),
    scope_id        INTEGER NOT NULL,
    work_object_id  INTEGER NOT NULL,
    order_no        REAL NOT NULL DEFAULT 0,
    title           TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL,
    chapter_summary TEXT NOT NULL DEFAULT '',
    char_count      INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE,
    FOREIGN KEY (work_object_id, scope_id)
        REFERENCES works(object_id, scope_id) ON DELETE RESTRICT
);

CREATE INDEX idx_chapters_work_order
ON chapters(work_object_id, order_no, object_id);

CREATE TABLE entities (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'entity' CHECK (object_type = 'entity'),
    scope_id        INTEGER NOT NULL,
    canonical_name  TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    domain          TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    detail          TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE memes (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'meme' CHECK (object_type = 'meme'),
    scope_id        INTEGER NOT NULL,
    term            TEXT NOT NULL,
    domain          TEXT NOT NULL DEFAULT '',
    meaning         TEXT NOT NULL DEFAULT '',
    usage_context   TEXT NOT NULL DEFAULT '',
    origin_summary  TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE episodes (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'episode' CHECK (object_type = 'episode'),
    group_scope_id  INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    start_ts_ms     INTEGER NOT NULL,
    end_ts_ms       INTEGER NOT NULL,
    topic_title     TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    transcript      TEXT NOT NULL,
    CHECK (end_ts_ms >= start_ts_ms),
    FOREIGN KEY (object_id, object_type, group_scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE INDEX idx_episodes_group_time
ON episodes(group_scope_id, start_ts_ms, end_ts_ms);

-- §5.3 消息事实表、关系、别名和血缘
CREATE TABLE messages (
    msg_uid          TEXT PRIMARY KEY,
    server_id        TEXT UNIQUE,
    group_scope_id   INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    sender_wxid      TEXT NOT NULL DEFAULT '',
    sender_name      TEXT NOT NULL DEFAULT '',
    msg_type         TEXT NOT NULL DEFAULT 'text',
    content          TEXT NOT NULL DEFAULT '',
    raw_payload      TEXT NOT NULL DEFAULT '',
    media_meta_json  TEXT NOT NULL DEFAULT '{}',
    quote_uid        TEXT NOT NULL DEFAULT '',
    ts_ms            INTEGER NOT NULL,
    parse_version    INTEGER NOT NULL DEFAULT 1,
    identity_version INTEGER NOT NULL DEFAULT 1,
    source_local_id  TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_messages_group_time
ON messages(group_scope_id, ts_ms);
CREATE INDEX idx_messages_sender_time
ON messages(group_scope_id, sender_wxid, ts_ms);

CREATE TABLE links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    src_object_id   INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    relation        TEXT NOT NULL CHECK (
        relation IN ('appears_in', 'related_to', 'origin_of', 'belongs_to', 'mentions')
    ),
    dst_object_id   INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    note            TEXT NOT NULL DEFAULT '',
    confidence      REAL NOT NULL DEFAULT 1.0 CHECK (confidence >= 0 AND confidence <= 1),
    created_at      TEXT NOT NULL,
    CHECK (src_object_id <> dst_object_id),
    UNIQUE (src_object_id, relation, dst_object_id)
);

CREATE INDEX idx_links_source ON links(src_object_id, relation);
CREATE INDEX idx_links_target ON links(dst_object_id, relation);

CREATE TABLE aliases (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    alias            TEXT NOT NULL,
    target_object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    scope_id         INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    match_mode       TEXT NOT NULL DEFAULT 'substring'
        CHECK (match_mode IN ('substring', 'word_boundary', 'exact')),
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (scope_id, alias, target_object_id)
);

CREATE INDEX idx_aliases_scope_alias ON aliases(scope_id, alias);

CREATE TABLE object_sources (
    object_id       INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    msg_uid         TEXT NOT NULL REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    source_role     TEXT NOT NULL DEFAULT 'evidence'
        CHECK (source_role IN ('chapter_part', 'origin', 'evidence', 'episode_msg', 'member_evidence')),
    source_order    INTEGER NOT NULL DEFAULT 0,
    sharing_approved INTEGER NOT NULL DEFAULT 0 CHECK (sharing_approved IN (0, 1)),
    approved_by     TEXT NOT NULL DEFAULT '',
    approved_at     TEXT,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (object_id, msg_uid, source_role),
    CHECK (
        (sharing_approved = 0 AND approved_at IS NULL)
        OR (sharing_approved = 1 AND approved_at IS NOT NULL)
    )
);

CREATE INDEX idx_object_sources_message ON object_sources(msg_uid);

-- §5.4 Outbox 事件表
CREATE TABLE outbox_events (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    aggregate_type    TEXT NOT NULL CHECK (
        aggregate_type IN ('object', 'message', 'alias', 'group_member', 'group', 'account_group')
    ),
    aggregate_id      TEXT NOT NULL,
    event_type        TEXT NOT NULL CHECK (event_type IN ('upsert', 'archive', 'delete')),
    aggregate_version INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL
);

CREATE INDEX idx_outbox_created ON outbox_events(created_at);

-- §5.5 持久化后台任务表
CREATE TABLE background_jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type         TEXT NOT NULL CHECK (
        job_type IN ('episode_build', 'summary_roll', 'curator_daily', 'media_decode', 'wiki_export')
    ),
    payload_json     TEXT NOT NULL DEFAULT '{}',
    idempotency_key  TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    locked_by        TEXT NOT NULL DEFAULT '',
    lease_token      TEXT NOT NULL DEFAULT '',
    lease_until_ms   INTEGER NOT NULL DEFAULT 0,
    heartbeat_at_ms  INTEGER NOT NULL DEFAULT 0,
    run_after_ms     INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX idx_jobs_pending
ON background_jobs(status, run_after_ms, id);

CREATE INDEX idx_jobs_lease
ON background_jobs(status, lease_until_ms);

-- §5.6 Curator、提案、证据和审计表
CREATE TABLE curator_runs (
    run_id            TEXT PRIMARY KEY,
    trigger           TEXT NOT NULL CHECK (trigger IN ('daily', 'manual', 'scheduled')),
    scope_id          INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    time_range_json   TEXT NOT NULL DEFAULT '{}',
    charter_version   TEXT NOT NULL,
    model_info_json   TEXT NOT NULL DEFAULT '{}',
    task_description  TEXT NOT NULL DEFAULT '',
    steps_json        TEXT NOT NULL DEFAULT '[]',
    usage_json        TEXT NOT NULL DEFAULT '{}',
    summary           TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    created_at        TEXT NOT NULL,
    started_at        TEXT,
    finished_at       TEXT
);

CREATE INDEX idx_curator_runs_scope_time
ON curator_runs(scope_id, created_at);

CREATE TABLE proposals (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    action_type       TEXT NOT NULL CHECK (
        action_type IN (
            'create_object', 'update_object', 'archive_object',
            'add_alias', 'remove_alias', 'add_link', 'remove_link',
            'add_source', 'merge_chapters', 'reorder_chapters'
        )
    ),
    target_object_id  INTEGER REFERENCES objects(id) ON DELETE RESTRICT,
    base_version      INTEGER,
    idempotency_key   TEXT NOT NULL UNIQUE,
    payload_json      TEXT NOT NULL,
    diff_json         TEXT NOT NULL DEFAULT '{}',
    rationale         TEXT NOT NULL DEFAULT '',
    review_status     TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'approved', 'rejected', 'conflict', 'reverted')),
    reviewed_by       TEXT NOT NULL DEFAULT '',
    review_note       TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    reviewed_at       TEXT
);

CREATE INDEX idx_proposals_status_time
ON proposals(review_status, created_at);

CREATE TABLE proposal_evidence (
    proposal_id  INTEGER NOT NULL REFERENCES proposals(id) ON DELETE RESTRICT,
    msg_uid      TEXT NOT NULL REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    evidence_role TEXT NOT NULL DEFAULT 'support',
    excerpt      TEXT NOT NULL DEFAULT '',
    source_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (proposal_id, msg_uid, evidence_role)
);

CREATE TABLE audit_logs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id      INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    actor_type       TEXT NOT NULL CHECK (actor_type IN ('owner', 'admin', 'curator_system', 'migration')),
    actor_id         TEXT NOT NULL DEFAULT '',
    action           TEXT NOT NULL,
    target_object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    from_version     INTEGER,
    to_version       INTEGER NOT NULL,
    before_json      TEXT NOT NULL DEFAULT '{}',
    after_json       TEXT NOT NULL DEFAULT '{}',
    reverted_from    INTEGER REFERENCES audit_logs(id) ON DELETE RESTRICT,
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_audit_target_time
ON audit_logs(target_object_id, created_at);

-- §5.7 TurnTrace 与 Usage 表
CREATE TABLE turn_traces (
    trace_id          TEXT PRIMARY KEY,
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    trigger_msg_uid   TEXT REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    status            TEXT NOT NULL CHECK (status IN ('started', 'completed', 'failed', 'cancelled')),
    trace_json        TEXT NOT NULL DEFAULT '{}',
    started_at        TEXT NOT NULL,
    finished_at       TEXT
);

CREATE INDEX idx_turn_traces_group_time
ON turn_traces(group_scope_id, started_at);

CREATE TABLE usage_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id       TEXT REFERENCES turn_traces(trace_id) ON DELETE RESTRICT,
    curator_run_id TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    stage          TEXT NOT NULL,
    provider       TEXT NOT NULL DEFAULT '',
    model          TEXT NOT NULL DEFAULT '',
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    estimated_cost REAL,
    usage_json     TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL
);

CREATE INDEX idx_usage_trace ON usage_logs(trace_id, stage);
CREATE INDEX idx_usage_time ON usage_logs(created_at);

-- §5.8 v3 迁移映射表
CREATE TABLE migration_map (
    source_system  TEXT NOT NULL,
    source_table   TEXT NOT NULL,
    source_pk      TEXT NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      TEXT,
    source_hash    TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL CHECK (
        status IN ('mapped', 'needs_review', 'skipped', 'archived', 'failed')
    ),
    note           TEXT NOT NULL DEFAULT '',
    migrated_at    TEXT NOT NULL,
    PRIMARY KEY (source_system, source_table, source_pk)
);
"""

#: v2 增量（ADR-005 批准的 Outbox 死信账本）。只新增表，不改动 v1 任何表。
DDL_V2 = r"""
CREATE TABLE sync_dead_letters (
    seq            INTEGER PRIMARY KEY,
    aggregate_type TEXT NOT NULL CHECK (
        aggregate_type IN ('object', 'message', 'alias', 'group_member', 'group', 'account_group')
    ),
    aggregate_id   TEXT NOT NULL,
    attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    reason_code    TEXT NOT NULL,
    detail         TEXT NOT NULL DEFAULT '',
    first_seen_at  TEXT NOT NULL,
    last_try_at    TEXT NOT NULL,
    resolved_by    TEXT NOT NULL DEFAULT '',
    resolved_at    TEXT,
    CHECK ((resolved_at IS NULL) OR (resolved_at IS NOT NULL AND resolved_by <> ''))
);

CREATE INDEX idx_dead_letters_unresolved
ON sync_dead_letters(resolved_at, seq);
"""

# ADR-018. Never derive the intake cursor, a reply receipt or permission to reply from the index.
DDL_V3 = """
CREATE INDEX idx_messages_group_local ON messages(group_scope_id, source_local_id)
WHERE source_local_id <> '';

CREATE TABLE runtime_channels (
    group_scope_id     INTEGER PRIMARY KEY,
    account_scope_id   INTEGER NOT NULL,
    binding            TEXT NOT NULL,
    stream_id          TEXT NOT NULL,
    baseline_seq       INTEGER NOT NULL CHECK (baseline_seq >= 0),
    baseline_key       TEXT NOT NULL,
    cursor_seq         INTEGER NOT NULL DEFAULT 0 CHECK (cursor_seq >= 0),
    cursor_key         TEXT NOT NULL DEFAULT '',
    updated_ms         INTEGER NOT NULL,
    UNIQUE (account_scope_id, group_scope_id),
    FOREIGN KEY (account_scope_id, group_scope_id)
        REFERENCES account_groups(account_scope_id, group_scope_id) ON DELETE RESTRICT
);

CREATE TABLE runtime_turns (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    account_scope_id   INTEGER NOT NULL,
    group_scope_id     INTEGER NOT NULL,
    msg_uid            TEXT NOT NULL UNIQUE REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    source_seq         INTEGER NOT NULL CHECK (source_seq > 0),
    status             TEXT NOT NULL CHECK (status IN (
        'pending','running','delivering','simulated','held','skipped','failed','confirmed'
    )),
    reason             TEXT NOT NULL DEFAULT '',
    trace_id           TEXT NOT NULL DEFAULT '',
    attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_token        TEXT NOT NULL DEFAULT '',
    lease_until_ms     INTEGER NOT NULL DEFAULT 0,
    run_after_ms       INTEGER NOT NULL DEFAULT 0,
    part_count         INTEGER NOT NULL DEFAULT 0 CHECK (part_count >= 0),
    created_ms         INTEGER NOT NULL,
    updated_ms         INTEGER NOT NULL,
    UNIQUE (group_scope_id, source_seq),
    FOREIGN KEY (account_scope_id, group_scope_id)
        REFERENCES runtime_channels(account_scope_id, group_scope_id) ON DELETE RESTRICT
);
CREATE INDEX idx_runtime_turns_queue ON runtime_turns(group_scope_id,id)
WHERE status IN ('pending','running','delivering','held');

CREATE TABLE runtime_receipts (
    turn_id            INTEGER NOT NULL REFERENCES runtime_turns(id) ON DELETE RESTRICT,
    part_no            INTEGER NOT NULL CHECK (part_no >= 1),
    kind               TEXT NOT NULL CHECK (kind IN ('text','sticker')),
    content_digest     TEXT NOT NULL,
    delivery_key       TEXT NOT NULL UNIQUE,
    status             TEXT NOT NULL CHECK (status IN (
        'attempting','simulated','confirmed','declined','unknown'
    )),
    updated_ms         INTEGER NOT NULL,
    PRIMARY KEY (turn_id, part_no)
);
"""

#: 迁移序列：(版本号, 该版本增量 DDL)。必须按版本升序。
DDL_V5 = """
ALTER TABLE runtime_receipts RENAME TO runtime_receipts_v4;
CREATE TABLE runtime_receipts (
    turn_id INTEGER NOT NULL REFERENCES runtime_turns(id) ON DELETE RESTRICT,
    part_no INTEGER NOT NULL CHECK (part_no >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('text','sticker','image')),
    content_digest TEXT NOT NULL,
    delivery_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('attempting','simulated','confirmed','declined','unknown')),
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (turn_id,part_no)
);
INSERT INTO runtime_receipts SELECT * FROM runtime_receipts_v4;
DROP TABLE runtime_receipts_v4;
"""

MIGRATIONS = (
    (1, DDL_V1),
    (2, DDL_V2),
    (3, DDL_V3),
    (4, DDL_V4),
    (5, DDL_V5),
    (6, CHANNEL_DDL + IMPORT_DDL),
    (7, CLASSIFICATION_DDL),
    (8, RECORDS_DDL),
    (9, REORG_MIGRATION_DDL),
)

#: 建表后必须存在的普通表（顺序即建表顺序）。
TABLES = (
    "schema_migrations",
    "scopes", "accounts", "groups", "account_groups",
    "objects", "members", "group_members", "works", "chapters", "entities", "memes", "episodes",
    "messages", "links", "aliases", "object_sources",
    "outbox_events", "background_jobs",
    "curator_runs", "proposals", "proposal_evidence", "audit_logs",
    "turn_traces", "usage_logs", "migration_map",
    "sync_dead_letters",
    "runtime_channels", "runtime_turns", "runtime_receipts",
    "media_assets", "media_preferences", "media_message_refs", "media_simulations",
    "channel_sessions", "runtime_payloads", "simulated_peer_receipts",
    "real_import_runs", "legacy_knowledge_snapshots",
    "semantic_classes", "semantic_class_versions", "classification_settings",
    "field_templates", "field_template_versions", "records", "classification_lineage",
    *REORG_TABLES,
)

#: Global Scope 的 scope_key；母文档 §9.3 要求与 account_id / wx_group_id 同构，
#: 但未指定 global 的取值，暂定 "global"（M0 需 owner 确认）。
GLOBAL_SCOPE_KEY = "global"


@dataclass(frozen=True)
class InitResult:
    """一次 init() 的结果：是否执行了语句、当前版本、执行的语句数。"""

    created: bool
    version: int
    statements: int


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def split_statements(script: str):
    """用 sqlite3.complete_statement 切分多语句脚本，不按分号硬切。"""
    stmts = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt:
                stmts.append(stmt)
            buf = ""
    if buf.strip():
        stmts.append(buf.strip())
    return stmts


def applied_version(conn) -> int:
    """已应用的 world Schema 版本；未初始化返回 0。"""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
    if "schema_migrations" not in names:
        return 0
    row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    return int(row[0] or 0)


def pending_versions(conn):
    """尚未应用的迁移版本号列表（升序）。"""
    current = applied_version(conn)
    return [v for v, _ in MIGRATIONS if v > current]


def init(conn) -> InitResult:
    """幂等初始化 / 升级 world.db。

    SQLite 的 DDL 是事务性的：中途失败会整体回滚，因此「已建表但无迁移记录」
    只会出现在被别的程序写过的情况下 —— 那种情况必须报错，不替你猜。
    从 v1 升到 v2 时只执行增量 DDL，不会重跑 v1。
    """
    current = applied_version(conn)
    if current >= WORLD_SCHEMA_VERSION:
        return InitResult(created=False, version=current, statements=0)

    if current == 0:
        existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
        leftovers = existing & set(TABLES)
        if leftovers:
            raise RuntimeError(
                "world.db 已存在表但没有 schema_migrations 记录，拒绝静默重建："
                " " + ", ".join(sorted(leftovers))
            )

    steps = [(v, ddl) for v, ddl in MIGRATIONS if v > current]
    total = 0
    # 重建被外键引用的表（如 proposals）时 SQLite 要求先关外键；迁移事务提交前
    # 做完整 foreign_key_check，失败则连同全部 DDL 回滚，随后恢复连接原设置。
    fk_was_on = int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for version, ddl in steps:
                stmts = split_statements(ddl)
                for stmt in stmts:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at, checksum) VALUES(?, ?, ?)",
                    (version, utc_now_iso(), hashlib.sha256(ddl.encode("utf-8")).hexdigest()[:16]),
                )
                total += len(stmts)
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("world migration violates foreign keys: " + repr([tuple(v) for v in violations[:5]]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON")
    return InitResult(created=True, version=WORLD_SCHEMA_VERSION, statements=total)


def ensure_global_scope(conn) -> int:
    """取 Global Scope 的 id；不存在则创建。不假定它是自增 1。"""
    row = conn.execute(
        "SELECT id FROM scopes WHERE scope_type = ?", ("global",)
    ).fetchone()
    if row is not None:
        return int(row[0])
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("global", GLOBAL_SCOPE_KEY, utc_now_iso()),
    )
    return int(cur.lastrowid)
