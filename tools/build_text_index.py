"""Create an independent Studio FTS index from one read-only world snapshot.

No configuration, existing index, provider or embedding model is opened. A
successfully verified path can be passed to tools/run_admin.py --index-db.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import repo
from wxbot_studio.search import index_integrity, indexer
from wxbot_studio.search.text_snapshot import _MESSAGES, verify_snapshot as verify_snapshot
from wxbot_studio.storage import db, schema_index

def _version(conn):
    return conn.execute("PRAGMA data_version").fetchone()[0]


def _populate(world, index, watermark):
    if not schema_index.init(index).created:
        raise ValueError("目标必须是新建的空索引。")
    with repo.transaction(index):
        # Only mark a complete waterline after scanning the whole snapshot.
        indexer.set_index_meta(
            index,
            policy_version="visible_messages_v2",
            vectors_enabled=False,
            full_rebuild=True,
        )
        rows = indexer.list_objects(world)
        count = world.execute(
            "SELECT COUNT(*) FROM objects WHERE status='active'"
        ).fetchone()[0]
        if len(rows) != count:
            raise ValueError("有效知识缺少对应的正文记录。")
        for row in rows:
            header, body = indexer.compose_object_text(row["object_type"], row)
            indexer.write_object_chunks(
                index,
                object_id=row["object_id"],
                scope_id=row["scope_id"],
                source_version=row["source_version"],
                header=header,
                body=body,
                target_chars=450,
            )
        inserted = skipped = 0
        for uid, group, ts, content, kind, version in world.execute(_MESSAGES):
            if kind in ("archive", "delete"):
                skipped += 1
                continue
            if (
                indexer.upsert_message_doc(
                    index, msg_uid=uid, group_scope_id=group, ts_ms=ts, content=content
                )
                != "inserted"
            ):
                raise ValueError("消息编号重复。")
            if version is not None and version != 1:
                if version < 1:
                    raise ValueError("消息版本不合法。")
                index.execute(
                    "UPDATE message_docs SET source_version=? WHERE msg_uid=?",
                    (version, uid),
                )
            inserted += 1
        indexer.rebuild_fts(index)
        index.execute(
            "UPDATE index_meta SET value=? WHERE key='synced_seq'", (str(watermark),)
        )
        index.execute(
            "INSERT INTO index_meta(key,value) VALUES('build_mode','studio_text_copy')"
        )
        report = index_integrity.check_index_integrity(index, world)
        stats = report["stats"]
        coverage = index_integrity.object_versions(world, index)
        if (
            coverage["issues"]
            or not report["ok"]
            or stats["embeddings"]
            or inserted != stats["message_docs"]
            or inserted + skipped
            != world.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            or schema_index.meta(index).get("embedding_mode") != "disabled"
            or schema_index.meta(index).get("synced_seq") != str(watermark)
            or db.foreign_key_violations(index)
            or db.integrity_check(index) != "ok"
        ):
            raise ValueError("全文索引不完整。")
        return dict(
            coverage=coverage,
            messages=inserted,
            excluded=skipped,
            cursor=watermark,
            chunks=stats["chunks"],
            vectors=False,
        )


def build(data_dir):
    folder = Path(data_dir).resolve()
    source = (folder / "world.db").resolve()
    if (
        source.parent != folder
        or not source.is_file()
        or "wechat-ai-bot-v3" in (part.casefold() for part in source.parts)
    ):
        raise ValueError("请提供独立 Studio 数据目录。")
    with closing(db.connect(source, readonly=True)) as world:
        version = _version(world)
        world.execute("BEGIN")
        high = world.execute(
            "SELECT COALESCE(MAX(seq),0) FROM outbox_events"
        ).fetchone()[0]
        if world.execute(
            "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
        ).fetchone():
            raise ValueError("请先处理未解决的同步异常。")
        candidate = Path(tempfile.mkdtemp(prefix="text-", dir=folder))
        index_path = candidate / "index.db"
        try:
            with closing(db.connect(index_path)) as index:
                report = _populate(world, index, high)
            world.rollback()
            if _version(world) != version:
                raise ValueError("构建期间知识库有变动，本次结果已丢弃。")
            return dict(report, candidate=str(index_path))
        except BaseException:
            for suffix in ("-wal", "-shm", "-journal", ""):
                index_path.with_name(index_path.name + suffix).unlink(missing_ok=True)
            candidate.rmdir()
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="仅从 Studio world.db 生成独立全文试用索引，不改原索引。"
    )
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(build(args.data_dir), ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error, repo.RepositoryError) as exc:
        print(
            "未能创建全文副本。请核对源库和同步状态。",
            type(exc).__name__,
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
