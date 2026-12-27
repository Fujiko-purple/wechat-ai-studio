"""tools.w10_clean_index · 清掉索引里「已归档对象」的残留切片。

背景：体检的 outbox-cursor 检查报 `archived_object_indexed` —— 索引里躺着 352 条切片，
它们属于已归档的对象。**检索不会返回它们**（引擎按 `check_readable(scope,status)` 过滤），
所以这不是「答错」，是**白占空间 + 体检永远一条 WARN**，久了会掩盖真正的问题。

为什么要单独一个工具而不是 `rebuild_index --fresh`：`--fresh` 要删库重建，
而 index.db 可能被管理台/巡检占着句柄（实测 WinError 32）。这个工具只删该删的行，
不重建、不重算向量，跑完就干净。

幂等：删完再跑一次是 0；dry-run 只读。

用法：
    python tools/w10_clean_index.py --dry-run
    python tools/w10_clean_index.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config  # noqa: E402
from wxbot_studio.search import indexer  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402


def _archived_with_chunks(world, index) -> list[dict]:
    """列出「已归档且索引里还有切片」的对象。"""
    rows = index.execute(
        "SELECT DISTINCT c.parent_type AS parent_type, c.parent_id AS parent_id"
        " FROM chunks c WHERE c.parent_type = 'object'"
    ).fetchall()
    if not rows:
        return []
    ids = []
    for row in rows:
        try:
            ids.append(int(row[1]))
        except (TypeError, ValueError):
            continue
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    live = {
        int(r[0]): str(r[1])
        for r in world.execute(
            "SELECT id, object_type FROM objects WHERE id IN (" + placeholders + ")"
            " AND status = 'archived'",
            tuple(ids),
        ).fetchall()
    }
    out = []
    for row in rows:
        try:
            object_id = int(row[1])
        except (TypeError, ValueError):
            continue
        if object_id in live:
            chunks = index.execute(
                "SELECT COUNT(*) FROM chunks WHERE parent_type='object' AND parent_id = ?",
                (str(row[1]),),
            ).fetchone()[0]
            out.append(
                {"object_id": object_id, "object_type": live[object_id], "chunks": int(chunks)}
            )
    return sorted(out, key=lambda item: item["object_id"])


def run(*, dry_run: bool, limit: int | None = None) -> dict:
    cfg = load_config()
    world_path = cfg.path("paths.world_db")
    index_path = cfg.path("paths.index_db")
    if world_path is None or index_path is None:
        raise SystemExit("配置里缺 paths.world_db / paths.index_db")
    if not Path(world_path).is_file() or not Path(index_path).is_file():
        raise SystemExit("先跑 tools/init_db.py 建库")

    world = dbmod.connect(world_path, readonly=True)
    index = dbmod.connect(index_path, readonly=dry_run)
    stats = {"objects": 0, "chunks_total": 0, "deleted_objects": 0, "deleted_chunks": 0,
             "errors": [], "dry_run": dry_run, "samples": []}
    try:
        items = _archived_with_chunks(world, index)
        stats["objects"] = len(items)
        stats["chunks_total"] = sum(item["chunks"] for item in items)
        for item in items[:5]:
            stats["samples"].append(
                "  #" + str(item["object_id"]) + " " + item["object_type"]
                + "（" + str(item["chunks"]) + " 条切片）"
            )
        if dry_run:
            stats["deleted_chunks"] = stats["chunks_total"]
            return stats

        for item in items:
            if limit is not None and stats["deleted_objects"] >= limit:
                break
            try:
                removed = indexer.delete_object_chunks(
                    index, object_type=item["object_type"], object_id=item["object_id"]
                )
                stats["deleted_objects"] += 1
                stats["deleted_chunks"] += int(removed)
            except Exception as exc:                  # 单条失败不拖垮整批
                stats["errors"].append(
                    "#" + str(item["object_id"]) + "：" + type(exc).__name__ + ": " + str(exc)[:120]
                )
        return stats
    finally:
        index.close()
        world.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W10：清掉索引里已归档对象的切片")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="最多处理多少个对象（调试用）")
    args = ap.parse_args(argv)
    stats = run(dry_run=args.dry_run, limit=args.limit)
    prefix = "[dry-run] " if stats["dry_run"] else ""
    print(prefix + "已归档但索引里还有切片的对象：" + str(stats["objects"]) + " 个，共 "
          + str(stats["chunks_total"]) + " 条切片")
    for line in stats["samples"]:
        print("[抽样] " + line)
    print(prefix + ("会删" if stats["dry_run"] else "已删") + " " + str(stats["deleted_chunks"])
          + " 条切片（涉及 " + str(stats["deleted_objects"] if not stats["dry_run"] else stats["objects"])
          + " 个对象）；失败 " + str(len(stats["errors"])))
    for err in stats["errors"][:5]:
        print("[失败] " + err)
    return 0 if not stats["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
