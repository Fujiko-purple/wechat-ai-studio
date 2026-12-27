"""tools.rebuild_index · 全量重建派生索引（母文档 §7.3）。

用法：
    python tools/rebuild_index.py                 # 增量补齐：保留现有索引，按 world 全量对齐
    python tools/rebuild_index.py --fresh         # 丢弃旧索引文件，从零重建（换模型必须这样）
    python tools/rebuild_index.py --no-embeddings # 只建全文索引（CPU 上很快，向量很慢）
    python tools/rebuild_index.py --limit-objects 20 --limit-messages 2000   # 小样本试跑

原则：
- index.db 是可丢弃派生索引；重建就是**删掉重来**，不做「就地修补」。
- world.db 全程只读（铁律 2：派生索引永不反写权威）。
- 结束后自动跑 check_index_integrity，不通过则退出码 1。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config  # noqa: E402
from wxbot_studio.search import index_integrity, indexer  # noqa: E402
from wxbot_studio.search.indexer import EMBEDDING_REVISION_UNKNOWN  # noqa: E402
from wxbot_studio.search.embedder import EMBEDDING_DIMENSION, load_embedder  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402
from wxbot_studio.storage import schema_index  # noqa: E402


def _fresh(index_path: Path, *, attempts: int = 15, wait_s: float = 1.0) -> str:
    """把旧索引挪到 .bak-<ts>，然后重新建库。返回备份路径（空表示原本不存在）。

    Windows 上文件可能被别的进程（巡检/管理台）短暂持着，rename 会 WinError 32；
    这里退避重试而不是一撞就死——重建是本该能随时做的事（§7.3）。
    """
    backup = ""
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(index_path) + suffix)
        for _ in range(attempts):
            try:
                if leftover.exists():
                    leftover.unlink()
                break
            except PermissionError:
                time.sleep(wait_s)
    if index_path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = index_path.with_suffix(index_path.suffix + f".bak-{stamp}")
        for attempt in range(attempts):
            try:
                shutil.move(str(index_path), str(target))
                break
            except PermissionError as exc:
                if attempt == attempts - 1:
                    raise SystemExit(
                        f"index.db 被别的进程占用，无法重建：{exc}\n"
                        "先停掉正在跑的巡检/管理台/测试，再执行 --fresh（或去掉 --fresh 做增量对齐）"
                    )
                time.sleep(wait_s)
        backup = str(target)
    return backup


def _revision_text(embedder) -> str:
    """把 embedder 的 revision 取成字符串。

    真模型的修订号是 ModelRevision(revision=..., source=...)，读不到时 revision 为空；
    unknown 不是「空字符串」而是「没读到」，所以这里统一落成 "" 交给 set_index_meta 记 unknown。
    """
    raw = getattr(embedder, "revision", "")
    if isinstance(raw, str):
        return raw
    revision = getattr(raw, "revision", "")
    # 读不到就用占位符，而且 embeddings 行与 index_meta 必须写**同一个**值
    return str(revision or "") or EMBEDDING_REVISION_UNKNOWN


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="全量重建 index.db（可丢弃派生索引）")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--fresh", action="store_true", help="丢弃旧索引文件后从零重建")
    ap.add_argument("--no-embeddings", action="store_true", help="不写向量（只建全文索引）")
    ap.add_argument("--objects-only", action="store_true")
    ap.add_argument("--messages-only", action="store_true")
    ap.add_argument("--limit-objects", type=int, default=0)
    ap.add_argument("--limit-messages", type=int, default=0)
    ap.add_argument("--target-chars", type=int, default=None)
    ap.add_argument("--object-types", default="", help="逗号分隔，默认全部")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config()
    data_dir = Path(args.data_dir) if args.data_dir else (cfg.path("paths.world_db").parent)
    world_path = data_dir / "world.db"
    index_path = data_dir / "index.db"
    if not world_path.is_file():
        print(f"world.db 不存在：{world_path}", file=sys.stderr)
        return 2

    backup = _fresh(index_path) if args.fresh else ""
    world = dbmod.connect(world_path, readonly=True)
    index = dbmod.connect(index_path, readonly=False)
    report: dict[str, object] = {"data_dir": str(data_dir), "backup": backup}

    try:
        init = schema_index.init(index)
        report["index_created"] = init.created

        # §7.3：先取快照水位 H，再全量回填；回填完成后 synced_seq 直接标到 H。
        # 重建期间 world 继续产生的事件（seq > H）留给 syncer 正常消费，不能漏也不能重复。
        watermark = int(
            world.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox_events").fetchone()[0] or 0
        )
        report["watermark_seq"] = watermark

        embedder = None
        if not args.no_embeddings:
            model_dir = cfg.path("paths.model_dir")
            try:
                embedder = load_embedder(model_dir)
                report["embedder"] = embedder.info() if hasattr(embedder, "info") else {"model_id": "unknown"}
            except Exception as exc:
                print(f"嵌入模型不可用，退化为只建全文索引：{exc}", file=sys.stderr)
                embedder = None
        report["embeddings_enabled"] = embedder is not None

        meta = indexer.set_index_meta(
            index,
            model_revision=_revision_text(embedder),
            policy_version=str(cfg.get("index.message_index_policy", "")),
            vectors_enabled=(embedder is not None) if not (
                args.messages_only or args.limit_objects or args.object_types
            ) else None,
            full_rebuild=True,
        )
        report["meta"] = meta

        target_chars = args.target_chars or int(cfg.get("index.target_chunk_chars", 450))

        if not args.messages_only:
            types = [t for t in args.object_types.split(",") if t] or None
            rows = indexer.list_objects(world, object_types=types)
            if args.limit_objects:
                rows = rows[: args.limit_objects]
            written = 0
            started = time.time()
            for pos, row in enumerate(rows, 1):
                header, body = indexer.compose_object_text(row["object_type"], row)
                indexer.write_object_chunks(
                    index,
                    object_id=row["object_id"],
                    scope_id=int(row["scope_id"]),
                    source_version=int(row["source_version"]),
                    header=header,
                    body=body,
                    target_chars=target_chars,
                    embedder=embedder,
                    model_id=getattr(embedder, "model_id", "bge-small-zh-v1.5"),
                    model_revision=_revision_text(embedder),
                )
                written += 1
                if pos % 50 == 0:
                    print(f"  objects {pos}/{len(rows)}  {time.time() - started:.1f}s", flush=True)
            report["objects_indexed"] = written

        if not args.objects_only:
            sql = "SELECT msg_uid, group_scope_id, ts_ms, content FROM messages ORDER BY ts_ms, msg_uid"
            if args.limit_messages:
                sql += f" LIMIT {int(args.limit_messages)}"
            started = time.time()
            counts = {"inserted": 0, "updated": 0, "unchanged": 0}
            for pos, row in enumerate(world.execute(sql).fetchall(), 1):
                outcome = indexer.upsert_message_doc(
                    index,
                    msg_uid=str(row[0]),
                    group_scope_id=int(row[1] or 0),
                    ts_ms=int(row[2] or 0),
                    content=str(row[3] or ""),
                )
                counts[outcome] = counts.get(outcome, 0) + 1
                if pos % 5000 == 0:
                    print(f"  messages {pos}  {time.time() - started:.1f}s", flush=True)
            report["messages"] = counts

        indexer.rebuild_fts(index)

        # 标定水位：重建已覆盖到 seq=H，之后的事件由 syncer 继续消费
        index.execute(
            "INSERT INTO index_meta(key, value) VALUES('synced_seq', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(watermark),),
        )
        report["synced_seq"] = watermark
        verification = index_integrity.check_index_integrity(
            index, world, expected_dimension=EMBEDDING_DIMENSION if embedder else None
        )
        report["verification"] = {
            "ok": verification["ok"],
            "errors": verification["errors"][:5],
            "stats": verification["stats"],
        }
    finally:
        index.close()
        world.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report.get("verification", {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
