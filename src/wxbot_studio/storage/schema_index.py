"""storage.schema_index · index.db 建表与 index_meta 初始化。

状态：M0 实现（建表 + meta 默认键）。

职责：
- 按 docs/contracts/database-schema.md §3 建表（DDL 逐字取自母文档 §6.2）
- 写入 §6.5 要求的 index_meta 必备键；schema_version 是这里的版本权威

不做：
- 不在 index.db 建立指向 world.db 的外键（§6.1-2）
- 不保存权威业务状态（是否存在 / 是否归档）

契约：docs/contracts/database-schema.md §3；母文档 §6
"""
from __future__ import annotations

from dataclasses import dataclass

INDEX_SCHEMA_VERSION = 1

#: 母文档 §6.2 的 DDL，逐字保留。
DDL = r"""
-- §6.2 index.db 派生索引
CREATE TABLE index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE chunks (
    chunk_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_type       TEXT NOT NULL CHECK (parent_type IN ('object', 'message', 'episode')),
    parent_id         TEXT NOT NULL,
    scope_id          INTEGER NOT NULL,
    chunk_ord         INTEGER NOT NULL,
    header            TEXT NOT NULL DEFAULT '',
    body              TEXT NOT NULL,
    tokenized_text    TEXT NOT NULL,
    token_count       INTEGER NOT NULL CHECK (token_count > 0),
    source_version    INTEGER NOT NULL DEFAULT 1,
    content_hash      TEXT NOT NULL,
    chunker_version   TEXT NOT NULL,
    tokenizer_version TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (parent_type, parent_id, chunk_ord, chunker_version)
);

CREATE INDEX idx_chunks_parent
ON chunks(parent_type, parent_id, chunk_ord);
CREATE INDEX idx_chunks_scope
ON chunks(scope_id, parent_type);

CREATE VIRTUAL TABLE fts_chunks USING fts5(
    tokenized_text,
    content='chunks',
    content_rowid='chunk_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE message_docs (
    doc_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_uid          TEXT NOT NULL UNIQUE,
    group_scope_id   INTEGER NOT NULL,
    ts_ms            INTEGER NOT NULL,
    tokenized_content TEXT NOT NULL,
    source_version   INTEGER NOT NULL DEFAULT 1,
    content_hash     TEXT NOT NULL
);

CREATE INDEX idx_message_docs_group_time
ON message_docs(group_scope_id, ts_ms);

CREATE VIRTUAL TABLE fts_messages USING fts5(
    tokenized_content,
    content='message_docs',
    content_rowid='doc_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE episode_docs (
    doc_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_object_id TEXT NOT NULL UNIQUE,
    group_scope_id    INTEGER NOT NULL,
    start_ts_ms       INTEGER NOT NULL,
    tokenized_content TEXT NOT NULL,
    source_version    INTEGER NOT NULL DEFAULT 1,
    content_hash      TEXT NOT NULL
);

CREATE INDEX idx_episode_docs_group_time
ON episode_docs(group_scope_id, start_ts_ms);

CREATE VIRTUAL TABLE fts_episodes USING fts5(
    tokenized_content,
    content='episode_docs',
    content_rowid='doc_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE embeddings (
    chunk_id       INTEGER NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    model_id       TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    dimension      INTEGER NOT NULL CHECK (dimension > 0),
    dtype          TEXT NOT NULL DEFAULT 'float32' CHECK (dtype = 'float32'),
    vector_data    BLOB NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (chunk_id, model_id, model_revision),
    CHECK (length(vector_data) = dimension * 4)
);

CREATE INDEX idx_embeddings_model
ON embeddings(model_id, model_revision, dimension);
"""

#: 普通表（不含 FTS5 虚表）。
TABLES = ("index_meta", "chunks", "message_docs", "episode_docs", "embeddings")

#: FTS5 虚表（external content，正文在普通表里）。
FTS_TABLES = ("fts_chunks", "fts_messages", "fts_episodes")

#: §6.5 必备键。空字符串表示「尚未配置」，读取方必须按「需要重建」处理。
INDEX_META_DEFAULTS = {
    "schema_version": str(INDEX_SCHEMA_VERSION),
    "synced_seq": "0",
    "embedding_model_id": "",
    "embedding_model_revision": "",
    "vector_dimension": "",
    "chunker_version": "",
    "tokenizer_version": "",
    "message_index_policy_version": "",
    "last_full_rebuild_at": "",
}


@dataclass(frozen=True)
class InitResult:
    """一次 init() 的结果。"""

    created: bool
    version: int
    statements: int


def split_statements(script: str):
    from .schema_world import split_statements as _split

    return _split(script)


def applied_version(conn) -> int:
    """index.db 的 Schema 版本；未初始化返回 0。"""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
    if "index_meta" not in names:
        return 0
    row = conn.execute(
        "SELECT value FROM index_meta WHERE key = ?", ("schema_version",)
    ).fetchone()
    return int(row[0]) if row and str(row[0]).isdigit() else 0


def init(conn) -> InitResult:
    """幂等初始化 index.db。版本不匹配时由调用方决定重建（§4.3）。"""
    current = applied_version(conn)
    if current >= INDEX_SCHEMA_VERSION:
        return InitResult(created=False, version=current, statements=0)

    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
    leftovers = existing & (set(TABLES) | set(FTS_TABLES))
    if leftovers and current == 0:
        raise RuntimeError(
            "index.db 已存在表但没有 schema_version，拒绝静默接管："
            " " + ", ".join(sorted(leftovers))
        )

    stmts = split_statements(DDL)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in stmts:
            conn.execute(stmt)
        for k, v in INDEX_META_DEFAULTS.items():
            conn.execute(
                "INSERT INTO index_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                (k, v),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return InitResult(created=True, version=INDEX_SCHEMA_VERSION, statements=len(stmts))


def meta(conn) -> dict:
    """读出 index_meta 全部键值（运维页与重建判定用）。"""
    return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM index_meta").fetchall()}

