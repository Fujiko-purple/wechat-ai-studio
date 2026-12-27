"""W3 通用知识重组工作区的 world 增量表。

`REORG_DDL` 只新增独立的重组表，不重建 `objects`/`proposals`，也不自动改
`schema_world.WORLD_SCHEMA_VERSION`。由主迁移接入时，在 vN DDL 中执行本 DDL，
并同步扩展 `proposals.action_type` 的 CHECK，允许：

    'apply_reorganization', 'revert_reorganization'

这两个动作由 `ontology.reorganization` 的审批适配器落地；普通的 12 个动作不受影响。
`install_schema(conn)` 仅用于测试夹具和需要显式安装派生工作区的调用方，幂等可重入。
"""
from __future__ import annotations

import sqlite3


SCHEMA_VERSION = 1
PROPOSAL_ACTIONS = ("apply_reorganization", "revert_reorganization")

REORG_DDL = r"""
CREATE TABLE IF NOT EXISTS reorg_schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 一个工作稿/待审/已应用/已补偿撤销的重组单元。工作稿可以无提案，送审后绑定唯一提案。
CREATE TABLE IF NOT EXISTS reorg_changesets (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    account_scope_id      INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id        INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    action_type           TEXT NOT NULL CHECK (
        action_type IN ('apply_reorganization', 'revert_reorganization')
    ),
    status                TEXT NOT NULL DEFAULT 'draft' CHECK (
        status IN ('draft', 'pending', 'applied', 'conflict', 'rejected', 'reverted', 'abandoned')
    ),
    revision              INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    title                 TEXT NOT NULL DEFAULT '',
    rationale             TEXT NOT NULL DEFAULT '',
    plan_json             TEXT NOT NULL,
    plan_digest           TEXT NOT NULL,
    preview_json          TEXT NOT NULL DEFAULT '{}',
    preview_digest        TEXT,
    base_state_json       TEXT NOT NULL DEFAULT '{}',
    base_state_digest     TEXT,
    source_changeset_id   INTEGER REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    proposal_id           INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    conflict_json         TEXT NOT NULL DEFAULT '{}',
    result_json           TEXT NOT NULL DEFAULT '{}',
    created_by            TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    submitted_at          TEXT,
    applied_at            TEXT,
    reverted_at           TEXT,
    CHECK (
        (action_type = 'apply_reorganization' AND source_changeset_id IS NULL)
        OR (action_type = 'revert_reorganization' AND source_changeset_id IS NOT NULL)
    ),
    CHECK (source_changeset_id IS NULL OR source_changeset_id <> id)
);
CREATE INDEX IF NOT EXISTS idx_reorg_changesets_scope_status
ON reorg_changesets(group_scope_id, status, id);
CREATE INDEX IF NOT EXISTS idx_reorg_changesets_proposal
ON reorg_changesets(proposal_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_reorg_changesets_proposal
ON reorg_changesets(proposal_id) WHERE proposal_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_reorg_changesets_source
ON reorg_changesets(source_changeset_id)
WHERE action_type = 'revert_reorganization' AND status IN ('pending', 'applied', 'reverted');

-- 拆分新对象的稳定临时键 -> 真实对象 id，同一 changeset 内只映射一次。
CREATE TABLE IF NOT EXISTS reorg_created_objects (
    changeset_id INTEGER NOT NULL REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    temp_id      TEXT NOT NULL,
    object_id    INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    object_type  TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (changeset_id, temp_id),
    UNIQUE (changeset_id, object_id)
);
CREATE INDEX IF NOT EXISTS idx_reorg_created_objects_object
ON reorg_created_objects(object_id);

-- 当前生效的一跳重定向；原始关系去向另存于 reorg_changeset_relations 供补偿核对。
CREATE TABLE IF NOT EXISTS reorg_redirects (
    source_object_id INTEGER PRIMARY KEY REFERENCES objects(id) ON DELETE RESTRICT,
    target_object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    changeset_id     INTEGER NOT NULL REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    created_at       TEXT NOT NULL,
    CHECK (source_object_id <> target_object_id)
);
CREATE INDEX IF NOT EXISTS idx_reorg_redirects_target
ON reorg_redirects(target_object_id);

-- 每个 changeset 聚合前后的对象快照。created 对象 before_json 为 NULL；existed=0。
CREATE TABLE IF NOT EXISTS reorg_changeset_objects (
    changeset_id  INTEGER NOT NULL REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    object_id     INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    temp_id       TEXT,
    existed       INTEGER NOT NULL CHECK (existed IN (0, 1)),
    before_json   TEXT,
    after_json    TEXT NOT NULL,
    before_version INTEGER,
    after_version  INTEGER NOT NULL CHECK (after_version >= 1),
    PRIMARY KEY (changeset_id, object_id)
);
CREATE INDEX IF NOT EXISTS idx_reorg_changeset_objects_object
ON reorg_changeset_objects(object_id);

-- 关键关系的精确前后状态：alias / link / source / redirect / chapter_parent。
CREATE TABLE IF NOT EXISTS reorg_changeset_relations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    changeset_id  INTEGER NOT NULL REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    kind          TEXT NOT NULL CHECK (
        kind IN ('alias', 'link', 'source', 'redirect', 'chapter_parent')
    ),
    relation_key  TEXT NOT NULL,
    before_json   TEXT,
    after_json    TEXT,
    UNIQUE (changeset_id, kind, relation_key)
);
CREATE INDEX IF NOT EXISTS idx_reorg_changeset_relations_kind
ON reorg_changeset_relations(changeset_id, kind);

-- 拆分各新对象对应的原消息逐字片段；从不改写 messages。
CREATE TABLE IF NOT EXISTS reorg_source_ranges (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    changeset_id  INTEGER NOT NULL REFERENCES reorg_changesets(id) ON DELETE RESTRICT,
    object_id     INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    part_key      TEXT NOT NULL,
    msg_uid       TEXT NOT NULL REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    source_role   TEXT NOT NULL,
    range_start   INTEGER NOT NULL CHECK (range_start >= 0),
    range_end     INTEGER NOT NULL,
    excerpt       TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    CHECK (range_end > range_start)
);
CREATE INDEX IF NOT EXISTS idx_reorg_source_ranges_object
ON reorg_source_ranges(object_id, id);
CREATE INDEX IF NOT EXISTS idx_reorg_source_ranges_changeset
ON reorg_source_ranges(changeset_id, id);
"""


class ReorgSchemaError(RuntimeError):
    """重组表无法安装或 world 缺少前置表。"""


def tables_ready(conn) -> bool:
    """所有重组表是否已存在（不修改任何东西）。"""
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except (sqlite3.Error, AttributeError, TypeError):
        return False
    required = {
        "reorg_schema_meta", "reorg_changesets", "reorg_created_objects",
        "reorg_redirects", "reorg_changeset_objects", "reorg_changeset_relations",
        "reorg_source_ranges",
    }
    return required <= names


def install_schema(conn) -> dict:
    """幂等安装重组增量表；不注册迁移版本，也不改 `proposals` 的 CHECK。

    失败时抛出 `ReorgSchemaError`，SQLite 事务回滚全部 DDL。调用方应先运行
    `schema_world.init()`（或由正式 vN 迁移提供 accounts/groups/proposals 等基础表）。
    """
    try:
        if conn.in_transaction:
            conn.execute("SAVEPOINT reorg_schema_install")
            try:
                _install_statements(conn)
            except BaseException:
                conn.execute("ROLLBACK TO reorg_schema_install")
                conn.execute("RELEASE reorg_schema_install")
                raise
            conn.execute("RELEASE reorg_schema_install")
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _install_statements(conn)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
    except sqlite3.Error as exc:
        raise ReorgSchemaError("无法安装重组表：" + str(exc)) from exc
    row = conn.execute("SELECT value FROM reorg_schema_meta WHERE key='schema_version'").fetchone()
    return {"ok": True, "schema_version": int(row[0]) if row else SCHEMA_VERSION, "created": False}


def _install_statements(conn) -> None:
    # 延迟导入，允许 schema_world 在顶层导入本模块的 REORG_DDL 而不会形成循环。
    from .schema_world import split_statements, utc_now_iso
    for statement in split_statements(REORG_DDL):
        conn.execute(statement)
    conn.execute(
        "INSERT INTO reorg_schema_meta(key,value) VALUES('schema_version',?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT INTO reorg_schema_meta(key,value) VALUES('installed_at',?)"
        " ON CONFLICT(key) DO NOTHING",
        (utc_now_iso(),),
    )
    conn.execute("INSERT OR IGNORE INTO reorg_schema_meta(key,value) VALUES('schema_source','w3_reorg_v1')")


__all__ = ["REORG_DDL", "SCHEMA_VERSION", "PROPOSAL_ACTIONS", "ReorgSchemaError",
           "install_schema", "tables_ready"]
