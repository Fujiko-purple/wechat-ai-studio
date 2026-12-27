"""Read-only verification shared by isolated rehearsals and the text-index CLI."""

from contextlib import closing

from . import chunker, index_integrity, indexer, tokenizer
from ..core.message_text import visible
from ..storage import db, schema_index

_MESSAGES = """
WITH latest AS (
    SELECT aggregate_id, MAX(seq) AS seq FROM outbox_events
    WHERE aggregate_type='message' GROUP BY aggregate_id
)
SELECT m.msg_uid, m.group_scope_id, m.ts_ms, m.content, e.event_type, e.aggregate_version
FROM messages m LEFT JOIN latest l ON l.aggregate_id=m.msg_uid
LEFT JOIN outbox_events e ON e.seq=l.seq
ORDER BY m.ts_ms,m.msg_uid
"""


def verify_snapshot(world_path, candidate):
    """Check actual scope, message contents, object versions and chunk contents without a write."""
    with (
        closing(db.connect(world_path, readonly=True)) as world,
        closing(db.connect(candidate, readonly=True)) as index,
    ):
        world.execute("BEGIN")
        index.execute("BEGIN")
        info = schema_index.meta(index)
        if (
            info.get("build_mode") != "studio_text_copy"
            or info.get("embedding_mode") != "disabled"
            or info.get("chunker_version") != chunker.CHUNKER_VERSION
            or info.get("tokenizer_version") != tokenizer.TOKENIZER_VERSION
        ):
            raise ValueError("缺少全文副本标记或当前分词版本不匹配。")
        if index_integrity.object_versions(world, index)["issues"]:
            raise ValueError("知识版本尚未同步。")
        # A cursor alone cannot identify a restored world containing the same integer keys.
        docs = iter(
            index.execute(
                "SELECT msg_uid,group_scope_id,ts_ms,content_hash,source_version "
                "FROM message_docs ORDER BY ts_ms,msg_uid"
            )
        )
        projected = info.get("message_index_policy_version") == "visible_messages_v2"
        messages = chunks = 0
        for uid, room, ts, content, event, version in world.execute(_MESSAGES):
            if event in ("archive", "delete"):
                continue
            doc = next(docs, None)
            if doc is None or tuple(doc) != (
                uid,
                room,
                ts,
                chunker.content_hash("", content or ""),
                version or 1,
            ):
                raise ValueError("消息范围、版本或原文已变化。")
            if projected and (content or "").lstrip("\ufeff \t\r\n").startswith("<"):
                body = visible(content)
                if body.kind != "plain":
                    expected = tokenizer.tokenize(body.text if body.spoken else "")
                    if (
                        index.execute(
                            "SELECT tokenized_content FROM message_docs WHERE msg_uid=?",
                            (uid,),
                        ).fetchone()[0]
                        != expected
                    ):
                        raise ValueError("消息的可见正文与全文副本不一致。")
            messages += 1
        if next(docs, None) is not None:
            raise ValueError("全文副本含额外消息。")
        for obj in indexer.list_objects(world):
            header, body = indexer.compose_object_text(obj["object_type"], obj)
            if not body.strip():
                continue
            expected = chunker.chunk_text(
                body.strip(), target_chars=450, context_header=header
            )
            rows = iter(
                index.execute(
                    "SELECT chunk_ord,header,body,content_hash FROM chunks WHERE parent_type='object' "
                    "AND parent_id=? ORDER BY chunk_ord",
                    (str(obj["object_id"]),),
                )
            )
            for unit in expected:
                row = next(rows, None)
                if row is None or tuple(row) != (
                    unit.ord,
                    unit.header,
                    unit.body,
                    chunker.content_hash(unit.header, unit.body),
                ):
                    raise ValueError("正文与当前知识不一致。")
                chunks += 1
            if next(rows, None) is not None:
                raise ValueError("存在多余的知识切片。")
        if (
            index.execute("SELECT count(*) FROM chunks").fetchone()[0] != chunks
            or index.execute("SELECT 1 FROM episode_docs LIMIT 1").fetchone()
        ):
            raise ValueError("全文副本含未核对的内容。")
        return dict(messages=messages, chunks=chunks)
