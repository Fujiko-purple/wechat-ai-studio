"""check_scope_integrity · 作用域完整性巡检（母文档 §9.3）。

用法：
    python tools/check_scope_integrity.py [--data-dir data]

退出码：0 = 通过；1 = 有 error；2 = 数据库不可用。
只读：不修复。判定与在线路径共用 ontology.scope_policy 的同一套纯函数（铁律）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import integrity  # noqa: E402
from wxbot_studio.storage import db  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="作用域完整性巡检")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--json", action="store_true", help="以 JSON 输出完整报告")
    args = ap.parse_args(argv)

    world_path = Path(args.data_dir) / "world.db"
    if not world_path.is_file():
        print(f"world.db 不存在：{world_path}（先跑 tools/init_db.py）", file=sys.stderr)
        return 2

    conn = db.connect(world_path, readonly=True)
    try:
        report = integrity.check_scope_integrity(conn)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("scope integrity: " + ("OK" if report["ok"] else "FAIL"))
        for key, value in report.get("stats", {}).items():
            print(f"  {key}: {value}")
        for err in report.get("errors", ()):
            print(f"  ERROR {err}")
        for warn in report.get("warnings", ()):
            print(f"  WARN  {warn}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
