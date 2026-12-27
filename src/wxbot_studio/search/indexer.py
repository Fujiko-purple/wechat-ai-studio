"""search.indexer · 把权威数据写成派生索引（chunks + FTS5 + embeddings）。

状态：M0 实现（index.db 的唯一写路径；syncer 与全量重建共用同一套规则）。

职责：
- 对象 → 切片（chunker）→ chunks 行 + fts_chunks 索引 + embeddings 向量
- 消息 → message_docs 行 + fts_messages 索引
- 维护 index_meta 的模型/分词器/切片器身份，保证「换模型必须重建」可判定

不做：
- 不读 world.db 决定「该索引什么」（调用方给数据；全量重建在 tools/rebuild_index.py）
- 不反向写 world.db（铁律 2）
- 不估算 LLM token、不做预算

契约：docs/contracts/database-schema.md §3；母文档 §6.3（FTS5 外部内容表维护）、§6.4（向量格式）、§6.6（切片）
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..storage.schema_world import utc_now_iso
from . import tokenizer as tokmod
from .tokenizer import count_tokens
from .chunker import CHUNKER_VERSION, chunk_text, content_hash, indexed_text
from .embedder import EMBEDDING_DIMENSION, EMBEDDING_MODEL_ID, pack_vector

#: 读不到模型修版本时用的占位符。**必须与 index_meta 保持一致**：
#: 引擎按 index_meta 的 model_id/revision 过滤 embeddings 行，两边口径不一致就一条也匹配不上（实测踩过）。
EMBEDDING_REVISION_UNKNOWN = "unknown"

#: 各类对象的正文来源：(header 用的标题列, 正文列（按顺序拼接）)。
OBJECT_TEXT_FIELDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "work": ("title", ("overview", "worldview_summary")),
    "chapter": ("title", ("content", "chapter_summary")),
    "entity": ("canonical_name", ("summary", "detail")),
    "meme": ("term", ("meaning", "usage_context", "origin_summary")),
    "episode": ("topic_title", ("summary",)),      # transcript 与 messages 重复（缺口 G5），只索引摘要
    "member": ("display_name", ("profile_summary",)),
    # record 的标题/摘要/字段值由 ontology.records.compose_text 统一展开，不在这里猜 JSON。
    "record": ("title", ("summary",)),
}

#: 子表名。
SUBTYPE_TABLES: dict[str, str] = {
    "member": "members",
    "work": "works",
    "chapter": "chapters",
    "entity": "entities",
    "meme": "memes",
    "episode": "episodes",
    "record": "records",
}


@dataclass(frozen=True)
class WriteResult:
    """一次索引写入的结果。"""

    parent_type: str
    parent_id: str
    chunks: int = 0
    embeddings: int = 0
    deleted: int = 0
    skipped_reason: str = ""
    notes: dict[str, Any] = field(default_factory=dict)


def compose_object_text(object_type: str, row: Mapping[str, Any]) -> tuple[str, str]:
    """按对象类型拼出 (header, body)。缺失字段按空串处理，不抛异常。"""
    if object_type == "record":
        from ..ontology import records as records_mod
        return records_mod.compose_text(row)
    spec = OBJECT_TEXT_FIELDS.get(object_type)
    if spec is None:
        return str(row.get("object_id", "")), ""
    title_column, body_columns = spec
    header = str(row.get(title_column) or "").strip()
    parts: list[str] = []
    for column in body_columns:
        value = str(row.get(column) or "").strip()
        if value:
            parts.append(value)
    body = "\n\n".join(parts)
    if object_type == "chapter":
        order = row.get("order_no")
        if order not in (None, ""):
            header = f"{header}（第{order}章）" if header else f"第{order}章"
    return header, body


def _fts_delete(index, table: str, rowid: int, text: str, *, column: str) -> None:
    """外部内容表：删行前必须先让 FTS 忘掉它，否则立刻产生漂移。

    注意各虚表的列名不同（fts_chunks.tokenized_text vs fts_messages/episodes.tokenized_content），
    所以列名必须由调用方显式给出，不能在这里按表名猜。
    """
    index.execute(
        f"INSERT INTO {table}({table}, rowid, {column}) VALUES('delete', ?, ?)",
        (rowid, text),
    )


def delete_object_chunks(index, *, object_type: str, object_id: Any) -> int:
    """删掉某对象的全部切片（含 FTS 条目；embeddings 由外键 CASCADE 连带）。"""
    rows = index.execute(
        "SELECT chunk_id, tokenized_text FROM chunks WHERE parent_type = ? AND parent_id = ?",
        ("object", str(object_id)),
    ).fetchall()
    for chunk_id, tokenized in rows:
        _fts_delete(index, "fts_chunks", int(chunk_id), str(tokenized), column="tokenized_text")
    if rows:
        index.execute(
            "DELETE FROM chunks WHERE parent_type = ? AND parent_id = ?",
            ("object", str(object_id)),
        )
    return len(rows)


def write_object_chunks(
    index,
    *,
    object_id: Any,
    scope_id: int,
    header: str,
    body: str,
    source_version: int = 1,
    target_chars: int = 450,
    max_embedding_tokens: int = 480,
    embedder=None,
    model_id: str = EMBEDDING_MODEL_ID,
    model_revision: str = EMBEDDING_REVISION_UNKNOWN,
    now: str | None = None,
) -> WriteResult:
    """把一个对象的正文切成块、写 chunks+FTS，可选写向量。幂等：先删同对象的旧切片。"""
    parent_id = str(object_id)
    deleted = delete_object_chunks(index, object_type="object", object_id=object_id)
    text = (body or "").strip()
    if not text and not header.strip():
        return WriteResult("object", parent_id, deleted=deleted, skipped_reason="empty_text")

    # 仅有标题时由名称通道查找，不把标题伪装成正文。
    chunks = chunk_text(text, target_chars=target_chars, context_header=header)
    if not chunks:
        return WriteResult("object", parent_id, deleted=deleted, skipped_reason="no_chunkable_text")
    created = now or utc_now_iso()
    written = 0

    for chunk in chunks:
        whole = indexed_text(chunk.header, chunk.body)
        tokenized = tokmod.tokenize(whole)
        token_count = len(tokenized.split()) or 1
        index.execute(
            "INSERT INTO chunks(parent_type, parent_id, scope_id, chunk_ord, header, body,"
            " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at, source_version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "object",
                parent_id,
                int(scope_id),
                int(chunk.ord),
                chunk.header,
                chunk.body,
                tokenized,
                int(token_count),
                content_hash(chunk.header, chunk.body),
                CHUNKER_VERSION,
                tokmod.TOKENIZER_VERSION,
                created, int(source_version),
            ),
        )
        chunk_id = int(index.execute("SELECT last_insert_rowid()").fetchone()[0])
        index.execute(
            "INSERT INTO fts_chunks(rowid, tokenized_text) VALUES(?, ?)", (chunk_id, tokenized)
        )
        written += 1

    embedded = 0
    skipped_over_limit = 0
    if embedder is not None and written:
        ids = [
            int(row[0])
            for row in index.execute(
                "SELECT chunk_id FROM chunks WHERE parent_type = ? AND parent_id = ? ORDER BY chunk_ord",
                ("object", parent_id),
            ).fetchall()
        ]
        # 超过嵌入模型上限的块不送去算向量：宁可少一条向量，也不要让模型静默截断后写进一个「看起来正常」的向量
        eligible: list[tuple[int, str]] = []
        for chunk_id, chunk in zip(ids, chunks):
            whole = indexed_text(chunk.header, chunk.body)
            if count_tokens(whole) > max_embedding_tokens:
                skipped_over_limit += 1
                continue
            eligible.append((chunk_id, whole))
        vectors = embedder.embed_texts([text for _, text in eligible]) if eligible else []
        for (chunk_id, _text), vector in zip(eligible, vectors):
            index.execute(
                "INSERT INTO embeddings(chunk_id, model_id, model_revision, dimension, vector_data, created_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(chunk_id, model_id, model_revision) DO UPDATE SET"
                " vector_data = excluded.vector_data, created_at = excluded.created_at",
                (
                    chunk_id,
                    model_id,
                    model_revision,
                    int(len(vector)),
                    pack_vector(vector),
                    created,
                ),
            )
            embedded += 1

    notes = {"embeddings_skipped_over_limit": skipped_over_limit} if skipped_over_limit else {}
    return WriteResult(
        "object", parent_id, chunks=written, embeddings=embedded, deleted=deleted, notes=notes
    )


def upsert_message_doc(
    index,
    *,
    msg_uid: str,
    group_scope_id: int,
    ts_ms: int,
    content: str,
    now: str | None = None,
) -> str:
    """写/更新一条消息文档。返回 "inserted" | "updated" | "unchanged"。

    注意：syncer 内部有一份等价实现（消费 outbox 时用）。两处必须保持同一套 FTS 维护顺序，
    否则会出现「一边修好、一边搞坏」的漂移。已登记为已知重复，收口时合并。
    """
    view = message_view(content)
    tokenized = tokmod.tokenize(view.text if view.spoken else "")
    row = index.execute(
        "SELECT doc_id, tokenized_content, group_scope_id, ts_ms, content_hash FROM message_docs WHERE msg_uid = ?", (msg_uid,)
    ).fetchone()
    if row is None:
        index.execute(
            "INSERT INTO message_docs(msg_uid, group_scope_id, ts_ms, tokenized_content, content_hash)"
            " VALUES(?,?,?,?,?)",
            (msg_uid, int(group_scope_id), int(ts_ms), tokenized, content_hash("", content or "")),
        )
        doc_id = int(index.execute("SELECT last_insert_rowid()").fetchone()[0])
        index.execute(
            "INSERT INTO fts_messages(rowid, tokenized_content) VALUES(?, ?)", (doc_id, tokenized)
        )
        return "inserted"

    doc_id, old_tokenized = int(row[0]), str(row[1])
    if old_tokenized == tokenized:
        # Visible words may be identical after a time correction or an edit to packet metadata.
        fingerprint = content_hash("", content or "")
        if tuple(row[2:]) == (int(group_scope_id), int(ts_ms), fingerprint):
            return "unchanged"
        index.execute("UPDATE message_docs SET group_scope_id=?,ts_ms=?,content_hash=? WHERE doc_id=?",
                      (int(group_scope_id),int(ts_ms),fingerprint,doc_id))
        return "updated"
    _fts_delete(index, "fts_messages", doc_id, old_tokenized, column="tokenized_content")
    index.execute(
        "UPDATE message_docs SET group_scope_id = ?, ts_ms = ?, tokenized_content = ?, content_hash = ?"
        " WHERE doc_id = ?",
        (int(group_scope_id), int(ts_ms), tokenized, content_hash("", content or ""), doc_id),
    )
    index.execute(
        "INSERT INTO fts_messages(rowid, tokenized_content) VALUES(?, ?)", (doc_id, tokenized)
    )
    return "updated"


def delete_message_doc(index, msg_uid: str) -> bool:
    row = index.execute(
        "SELECT doc_id, tokenized_content FROM message_docs WHERE msg_uid = ?", (msg_uid,)
    ).fetchone()
    if row is None:
        return False
    _fts_delete(index, "fts_messages", int(row[0]), str(row[1]), column="tokenized_content")
    index.execute("DELETE FROM message_docs WHERE doc_id = ?", (int(row[0]),))
    return True


def set_index_meta(
    index,
    *,
    model_id: str = EMBEDDING_MODEL_ID,
    model_revision: str = EMBEDDING_REVISION_UNKNOWN,
    dimension: int = EMBEDDING_DIMENSION,
    policy_version: str = "",
    vectors_enabled: bool | None = None,
    full_rebuild: bool = False,
    now: str | None = None,
) -> dict[str, str]:
    """写入 index_meta 的身份键。model_revision 缺失时如实写 unknown，不编造哈希。"""
    values = {
        "embedding_model_id": model_id,
        "embedding_model_revision": model_revision or EMBEDDING_REVISION_UNKNOWN,
        "vector_dimension": str(int(dimension)),
        "chunker_version": CHUNKER_VERSION,
        "tokenizer_version": tokmod.TOKENIZER_VERSION,
    }
    if vectors_enabled is not None:
        values["embedding_mode"] = "enabled" if vectors_enabled else "disabled"
    if policy_version:
        values["message_index_policy_version"] = policy_version
    if full_rebuild:
        values["last_full_rebuild_at"] = now or utc_now_iso()
    for key, value in values.items():
        index.execute(
            "INSERT INTO index_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    return values


def rebuild_fts(index) -> None:
    """按内容表重建三张 FTS 表（批量写完后的收尾，幂等）。"""
    for table in ("fts_chunks", "fts_messages", "fts_episodes"):
        index.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")


def list_objects(world, *, object_types: Sequence[str] | None = None, only_active: bool = True):
    """遍历 world 里的对象及其子表行（供全量重建使用）。"""
    types = tuple(object_types or SUBTYPE_TABLES)
    rows: list[dict[str, Any]] = []
    for object_type in types:
        table = SUBTYPE_TABLES[object_type]
        sql = (
            f"SELECT o.id AS object_id, o.scope_id AS scope_id, o.version AS source_version, s.* FROM objects o"
            f" JOIN {table} s ON s.object_id = o.id"
            " WHERE o.object_type = ?"
        )
        if only_active:
            sql += " AND o.status = 'active'"
        sql += " ORDER BY o.id"
        cursor = world.execute(sql, (object_type,))
        keys = [description[0] for description in cursor.description or ()]
        for row in cursor.fetchall():
            data = dict(zip(keys, row))
            data["object_type"] = object_type
            rows.append(data)
    return rows
