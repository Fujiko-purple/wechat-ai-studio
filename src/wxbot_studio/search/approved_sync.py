"""Synchronize one reviewed object. This is not an outbox consumer.

The caller supplies an independent read connection to world and an existing
index. A successful result describes just this object, never global progress.
"""

from __future__ import annotations

import math

from ..ontology import approved, draft_policy, repo
from ..storage import schema_index
from . import chunker, indexer, index_integrity, tokenizer
from .embedder import unpack_vector

Unverified = approved.Unverified


def _identity(index):
    meta = schema_index.meta(index)
    if (
        meta.get("schema_version") != str(schema_index.INDEX_SCHEMA_VERSION)
        or meta.get("chunker_version") != chunker.CHUNKER_VERSION
        or meta.get("tokenizer_version") != tokenizer.TOKENIZER_VERSION
        or not meta.get("embedding_model_id")
        or not meta.get("embedding_model_revision")
        or not meta.get("vector_dimension", "").isdigit()
        or int(meta["vector_dimension"]) <= 0
    ):
        raise Unverified("unavailable", "索引配置缺失或版本不符，请核对索引构建记录。")
    identity = (
        meta["embedding_model_id"],
        meta["embedding_model_revision"],
        int(meta["vector_dimension"]),
    )
    mode = meta.get("embedding_mode")
    vectors = index.execute(
        "SELECT DISTINCT model_id,model_revision,dimension FROM embeddings LIMIT 2"
    ).fetchall()
    if (
        mode not in (None, "enabled", "disabled")
        or (mode == "disabled" and vectors)
        or any(tuple(row) != identity for row in vectors)
    ):
        raise Unverified("unavailable", "索引中的向量与构建配置不一致，已停止。")
    # Older builds did not record --no-embeddings. Never infer it from an empty table.
    if not vectors and mode is None:
        raise Unverified(
            "unavailable", "旧索引没有向量模式记录，无法确认是否为纯全文索引。"
        )
    return identity if mode != "disabled" else None


def _chunks(index, obj):
    return index.execute(
        "SELECT * FROM chunks WHERE parent_type='object' AND parent_id=? ORDER BY chunk_ord",
        (str(obj["id"]),),
    ).fetchall()


def _expected(obj, size):
    if type(size) is not int or size <= 0:
        raise Unverified("unavailable", "切片大小配置无效。")
    header, body = indexer.compose_object_text(obj["object_type"], obj)
    return chunker.chunk_text(body.strip(), target_chars=size, context_header=header)


def _same(index, obj, chunks, size, identity):
    units = _expected(obj, size)
    if not chunks or len(chunks) != len(units):
        return False
    for row, unit in zip(chunks, units):
        text = tokenizer.tokenize(chunker.indexed_text(unit.header, unit.body))
        if (
            row["scope_id"] != obj["scope_id"]
            or row["chunk_ord"] != unit.ord
            or row["header"] != unit.header
            or row["body"] != unit.body
            or row["tokenized_text"] != text
            or row["token_count"] != (len(text.split()) or 1)
            or row["content_hash"] != chunker.content_hash(unit.header, unit.body)
            or row["chunker_version"] != chunker.CHUNKER_VERSION
            or row["tokenizer_version"] != tokenizer.TOKENIZER_VERSION
        ):
            return False
        # FTS5 external content reads can return a row even if its postings are gone.
        if (
            text
            and not index.execute(
                "SELECT rowid FROM fts_chunks WHERE rowid=? AND fts_chunks MATCH ?",
                (row["chunk_id"], '"' + text.replace('"', '""') + '"'),
            ).fetchone()
        ):
            raise Unverified(
                "unavailable", "目标的全文索引与切片不一致，请先修复全文索引。"
            )
        if identity:
            vector = index.execute(
                "SELECT model_id,model_revision,dimension,vector_data FROM embeddings WHERE chunk_id=?",
                (row["chunk_id"],),
            ).fetchone()
            if not vector or tuple(vector)[:3] != identity:
                return False
            try:
                numbers = unpack_vector(vector[3], identity[2])
                if not all(map(math.isfinite, numbers)):
                    raise ValueError("non-finite vector")
            except (ValueError, TypeError) as exc:
                raise Unverified("unavailable", "目标向量损坏，已停止。") from exc
    return True


def check_archival_index(world,index,change,target_chars=450):
    """Verify only the removed/restored object. No scoring or full-library cursor claims."""
    _cursor(world,index)
    obj=change.obj
    chunks=_chunks(index,obj)
    if obj["status"]=="archived":
        if chunks:
            raise Unverified("target_pending","知识已归档，索引中仍有旧片段，请同步本条。")
        return "已确认本条归档，检索索引中没有残留片段。"
    identity=_identity(index)
    if not _same(index,obj,chunks,target_chars,identity):
        if identity:
            raise Unverified("needs_model","知识已恢复，向量索引需按原模型版本更新。")
        raise Unverified("target_pending","知识已恢复，请同步本条的检索片段。")
    if any(r["source_version"]!=obj["version"] for r in chunks):
        raise Unverified("target_pending","知识已恢复，索引仍是旧版本，请同步本条。")
    return "本条已经恢复，检索片段与当前版本一致。"


def verified_index(world, index, change, target_chars=450):
    """Check the actual target and the consumer separately before scoring."""
    cursor = _cursor(world, index)
    obj = change.obj
    chunks = _chunks(index, obj)
    identity = _identity(index)
    matches = _same(index, obj, chunks, target_chars, identity)
    if not matches or any(row["source_version"] != obj["version"] for row in chunks):
        if identity and not matches:
            reason = (
                "原向量索引未记录模型修订号，需要独立核对模型后重建索引。"
                if identity[1] == indexer.EMBEDDING_REVISION_UNKNOWN
                else "正文已变化，需要使用原版本的本地向量模型补齐索引。"
            )
            raise Unverified("needs_model", reason + "本次未评分。")
        raise Unverified(
            "target_pending", "这条知识的切片尚未与批准版本一致，需先同步该条。"
        )
    # The legacy consumer can defer objects while advancing its cursor. Check
    # version coverage for the other visible objects even if the cursor caught up.
    if world.execute(
        "SELECT 1 FROM outbox_events WHERE seq>? AND aggregate_type<>'object' LIMIT 1",
        (cursor,),
    ).fetchone():
        raise Unverified(
            "pending_sync", "还有消息或其他变更等待同步，请在同步后重新打开。"
        )
    meta = change.proposal["diff"][draft_policy.MARKER]
    scopes = (repo.global_scope_id(world), meta["account"], meta["group"])
    if index_integrity.object_versions(world, index, scopes)["issues"]:
        raise Unverified(
            "pending_sync", "本群可见知识仍有缺片、旧版或归档残留，暂不能可靠比较。"
        )
    if world.execute(
        "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
    ).fetchone():
        raise Unverified("unavailable", "存在未解决的同步异常，不能可靠比较。")
    return cursor < world.execute("SELECT MAX(seq) FROM outbox_events").fetchone()[0]


def _cursor(world, index):
    row = index.execute(
        "SELECT value FROM index_meta WHERE key='synced_seq'"
    ).fetchone()
    latest = world.execute("SELECT COALESCE(MAX(seq),0) FROM outbox_events").fetchone()[
        0
    ]
    if (
        not row
        or not str(row[0]).isdigit()
        or len(str(row[0])) > 19
        or int(row[0]) > latest
    ):
        raise Unverified("unavailable", "无法确认索引与知识库的同步位置。")
    return int(row[0])


def _resolve_snapshot(world, pid):
    world.execute("BEGIN")
    try:
        return approved.resolve(world, pid)
    finally:
        world.rollback()


def _rebuild(index, obj, identity, size, embedder):
    options = {}
    if identity:
        if embedder is None or identity[1] == indexer.EMBEDDING_REVISION_UNKNOWN:
            raise Unverified(
                "needs_model",
                "正文变动需要与原索引版本一致的本地向量模型，未改动索引。",
            )
        info = embedder.info()
        if (
            not info.semantic
            or not info.model_revision_known
            or (info.model_id, info.model_revision, info.dimension) != identity
        ):
            raise Unverified("needs_model", "向量模型、修订号或维度不符，未改动索引。")
        options.update(
            embedder=embedder, model_id=identity[0], model_revision=identity[1]
        )
    header, body = indexer.compose_object_text(obj["object_type"], obj)
    truncated = getattr(embedder, "truncated_batches", 0)
    result = indexer.write_object_chunks(
        index,
        object_id=obj["id"],
        scope_id=obj["scope_id"],
        source_version=obj["version"],
        header=header,
        body=body,
        target_chars=size,
        **options,
    )
    if not result.chunks or (
        identity
        and (
            result.embeddings != result.chunks
            or getattr(embedder, "truncated_batches", 0) != truncated
        )
    ):
        raise Unverified("unavailable", "向量不完整、发生截断或没有可用切片，已回滚。")
    return result


def sync_approved(world, index, proposal_id, *, embedder=None, target_chars=450):
    """No world writes, no implicit model selection and no cursor manipulation."""
    if world is index or world.in_transaction or index.in_transaction:
        raise Unverified("unavailable", "请使用独立连接，在已有事务结束后再同步。")
    if not index.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise Unverified("unavailable", "索引外键保护未启用。")
    change = _resolve_snapshot(world, proposal_id)
    obj = change.obj
    with repo.transaction(index):
        _cursor(world, index)
        identity = _identity(index)
        rows = _chunks(index, obj)
        if any(
            r["source_version"] > obj["version"] or r["scope_id"] != obj["scope_id"]
            for r in rows
        ):
            raise Unverified("stale", "索引已有较新版本或范围不符，拒绝覆盖。")
        if obj["status"] == "archived":
            count = indexer.delete_object_chunks(
                index, object_type=obj["object_type"], object_id=obj["id"]
            )
            result = indexer.WriteResult(
                "object", str(obj["id"]), deleted=count, notes={"archived": True}
            )
        elif _same(index, obj, rows, target_chars, identity):
            changed = index.execute(
                "UPDATE chunks SET source_version=? WHERE parent_type='object' AND parent_id=? AND source_version<>?",
                (obj["version"], str(obj["id"]), obj["version"]),
            ).rowcount
            result = indexer.WriteResult(
                "object",
                str(obj["id"]),
                chunks=len(rows),
                notes={"versions_updated": changed, "reused": True},
            )
        else:
            result = _rebuild(index, obj, identity, target_chars, embedder)
            fresh = _chunks(index, obj)
            if not (
                _same(index, obj, fresh, target_chars, identity)
                and all(row["source_version"] == obj["version"] for row in fresh)
            ):
                raise Unverified(
                    "unavailable", "重建后的片段或向量未通过核验，已回滚。"
                )
        # A different connection may have committed while local embedding was in progress.
        if _resolve_snapshot(world, proposal_id) != change:
            raise Unverified("stale", "审批或来源已变化，已撤销本次索引更新。")
    return result
