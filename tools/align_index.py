"""Validate version drift and, on request, prepare a separate Studio index.

No inference, no external requests, no edits to the two source databases.
Only an object with byte-for-byte equivalent text and a checked index can
receive its current source_version. The consumer cursor never moves.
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

from wxbot_studio.ontology import approved, repo
from wxbot_studio.search import approved_sync as sync, index_integrity, indexer
from wxbot_studio.storage import db, schema_index


def plan(world, index, size):
    """Return aggregates and a private, ephemeral list of changes. No raw text."""
    cursor = sync._cursor(world, index)
    last = world.execute("SELECT COALESCE(MAX(seq),0) FROM outbox_events").fetchone()[0]
    if (
        cursor != last
        or world.execute(
            "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("请先处理积压和死信。")
    identity = sync._identity(index)
    coverage = index_integrity.object_versions(world, index)
    if coverage["missing"] or coverage["extra"]:
        raise ValueError("存在缺少正文切片或已失效的索引，需要重新构建。")
    updates = []
    for row in world.execute(
        "SELECT id FROM objects WHERE status='active' ORDER BY id"
    ):
        obj = repo.get_object(world, row[0])
        rows = sync._chunks(index, obj)
        if not rows and not indexer.compose_object_text(obj["object_type"], obj)[1]:
            continue
        if not sync._same(index, obj, rows, size, identity):
            raise ValueError("切片内容、分词、作用域或向量不完整，拒绝修改版本。")
        versions = {chunk["source_version"] for chunk in rows}
        if versions == {obj["version"]}:
            continue
        if len(versions) != 1 or not 0 < min(versions) < obj["version"]:
            raise ValueError("索引版本混杂或超前，拒绝覆盖。")
        notice = world.execute(
            "SELECT event_type,aggregate_version FROM outbox_events WHERE aggregate_type='object' "
            "AND aggregate_id=? ORDER BY seq DESC LIMIT 1",
            (str(obj["id"]),),
        ).fetchone()
        if not notice or tuple(notice) != ("upsert", obj["version"]):
            raise ValueError("缺少目标版本的对应变更事件。")
        updates.append((obj["version"], str(obj["id"]), min(versions), len(rows)))
    if len(updates) != coverage["outdated"]:
        raise ValueError("核对期间目标集合不稳定。")
    return dict(
        **coverage,
        cursor=cursor,
        verified=len(updates),
        chunks=sum(r[-1] for r in updates),
    ), updates


def _version(conn):
    return conn.execute("PRAGMA data_version").fetchone()[0]


def check(data_dir, *, copy=False, target_chars=450):
    folder = Path(data_dir).resolve()
    source, original = folder / "world.db", folder / "index.db"
    for path in (source, original):
        if not path.is_file() or "wechat-ai-bot-v3" in (
            part.casefold() for part in path.resolve().parts
        ):
            raise ValueError("请指定已有的独立 Studio 数据目录。")
    if source.samefile(original):
        raise ValueError("两个数据库必须独立。")
    with (
        closing(db.connect(source, readonly=True)) as world,
        closing(db.connect(original, readonly=True)) as index,
    ):
        start = (_version(world), _version(index))
        world.execute("BEGIN")
        index.execute("BEGIN")
        report, changes = plan(world, index, target_chars)
        if not copy or not changes:
            return report
        # Only publish after the integrity check succeeds. The directory is
        # unique per attempt, so another invocation cannot overwrite a copy.
        candidate = Path(tempfile.mkdtemp(prefix="checked-", dir=folder))
        path = candidate / "index.db"
        try:
            with closing(db.connect(path)) as dest:
                index.backup(dest)
                before = schema_index.meta(dest)
                with repo.transaction(dest):
                    for new, oid, old, count in changes:
                        n = dest.execute(
                            "UPDATE chunks SET source_version=? "
                            "WHERE parent_type='object' AND parent_id=? AND source_version=?",
                            (new, oid, old),
                        ).rowcount
                        if n != count:
                            raise ValueError("写入数量与核对结果不一致。")
                    post = index_integrity.object_versions(world, dest)
                    verification = index_integrity.check_index_integrity(dest, world)
                    if (
                        post["issues"]
                        or not verification["ok"]
                        or before != schema_index.meta(dest)
                        or db.foreign_key_violations(dest)
                        or db.integrity_check(dest) != "ok"
                    ):
                        raise ValueError("副本完整性检查未通过。")
            index.rollback()
            world.rollback()
            if start != (_version(world), _version(index)):
                raise ValueError("核对过程中库有变化，请重新执行。")
            return dict(report, after=post, candidate=str(path))
        except BaseException:
            # Only a failed, private candidate can be removed, never a user-supplied path.
            for suffix in ("-wal", "-shm", ""):
                path.with_name(path.name + suffix).unlink(missing_ok=True)
            candidate.rmdir()
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="只读核对对象版本，按需生成一份独立的检索索引"
    )
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--target-chars", type=int, default=450)
    parser.add_argument(
        "--copy", action="store_true", help="在数据目录中新建独立副本，原索引不变"
    )
    args = parser.parse_args(argv)
    try:
        result = check(args.data_dir, copy=args.copy, target_chars=args.target_chars)
    except approved.Unverified as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ValueError, sqlite3.Error, OSError, TypeError, repo.RepositoryError):
        print(
            "无法证明当前切片与权威版本一致。请核对索引配置、完整性、版本、积压和来源。",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
