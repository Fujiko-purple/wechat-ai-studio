"""check_index_integrity · 派生索引完整性巡检（缺口 G7，母文档 §6/§7.3）。

用法：
    python tools/check_index_integrity.py [--data-dir data] [--dimension 512]

退出码：0 = 通过；1 = 有 error；2 = 文件缺失。
只读：不修复、不重建。索引坏了就用 tools/rebuild_index.py 重建，不要就地改。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.search import index_integrity  # noqa: E402
from wxbot_studio.storage import db  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="派生索引完整性巡检")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--dimension", type=int, default=None, help="期望向量维度（换模型必须核对）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出完整报告")
    ap.add_argument("--no-world", action="store_true", help="只查索引自身，跳过跨库孤儿检查")
    args = ap.parse_args(argv)

    index_path = Path(args.data_dir) / "index.db"
    world_path = Path(args.data_dir) / "world.db"
    if not index_path.is_file():
        print(f"index.db 不存在：{index_path}（先跑 tools/init_db.py）", file=sys.stderr)
        return 2

    # 注意：index.db 是**可丢弃派生索引**，FTS5 的 integrity-check 需要在可写连接上执行
    # （它本质是往虚表插一条校验指令，不落任何业务数据），所以这里不用只读模式。
    # world.db 仍然是只读打开：派生索引永远不得反写权威。
    index = db.connect(index_path, readonly=False)
    world = None
    if not args.no_world and world_path.is_file():
        world = db.connect(world_path, readonly=True)
    try:
        report = index_integrity.check_index_integrity(
            index, world, expected_dimension=args.dimension
        )
    finally:
        index.close()
        if world is not None:
            world.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(index_integrity.format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
