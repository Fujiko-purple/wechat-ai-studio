"""Check or reindex a single reviewed Studio object. No implicit data or model paths."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from wxbot_studio.ontology import approved
from wxbot_studio.search import approved_sync
from wxbot_studio.search.embedder import load_embedder
from wxbot_studio.storage import db


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="核对已批准的单项变更。只有 --apply 会更新派生索引。"
    )
    parser.add_argument(
        "--data-dir", required=True, type=Path, help="已有的 Studio 数据目录"
    )
    parser.add_argument("--proposal", required=True, type=int, help="已批准的提案编号")
    parser.add_argument(
        "--apply", action="store_true", help="仅更新这一条的派生索引，不移动全库游标"
    )
    parser.add_argument(
        "--model-dir", type=Path, help="可选，独立本地向量模型。必须与原索引修订一致"
    )
    parser.add_argument(
        "--target-chars", type=int, default=450, help="与索引建立时一致的切片大小"
    )
    args = parser.parse_args(argv)
    source, target = (args.data_dir / name for name in ("world.db", "index.db"))
    if not source.is_file() or not target.is_file() or source.samefile(target):
        print("需要已有且独立的 Studio 世界库与索引。", file=sys.stderr)
        return 2
    if any(
        "wechat-ai-bot-v3" in (p.casefold() for p in path.resolve().parts)
        for path in (source, target, args.model_dir)
        if path
    ):
        print("请使用独立的 Studio 数据与模型目录。", file=sys.stderr)
        return 2
    try:
        with closing(db.connect(source, readonly=True)) as w:
            if not args.apply:
                w.execute("BEGIN")
                change = approved.resolve(w, args.proposal)
                print(
                    f"审批记录对应知识 #{change.obj['id']} v{change.obj['version']}。仅核对审批，未写索引。"
                )
                return 0
            embedder = load_embedder(args.model_dir) if args.model_dir else None
            with closing(db.connect(target)) as idx:
                result = approved_sync.sync_approved(
                    w,
                    idx,
                    args.proposal,
                    embedder=embedder,
                    target_chars=args.target_chars,
                )
            print(
                f"已核对知识 #{result.parent_id}。当前 {result.chunks} 个切片，"
                f"本次写入 {result.embeddings} 条向量，替换或清除 {result.deleted} 个旧切片。全库游标未动。"
            )
            return 0
    except approved.Unverified as exc:
        print(str(exc), file=sys.stderr)
    except (RuntimeError, sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        print("同步失败，请检查模型、向量维度和存储状态。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
