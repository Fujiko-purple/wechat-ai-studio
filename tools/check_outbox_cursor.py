"""check_outbox_cursor · Outbox 游标巡检 CLI（M0 四件套的第四个）。

用法：
    python tools/check_outbox_cursor.py [--data-dir data] [--lag-warn 1000] [--json]

退出码：0 = 通过（warning 不算失败）；1 = 有 error；2 = 文件缺失。
只读：不修复、不推进游标。要修复就走 tools/replay_dead_letter.py 或 tools/rebuild_index.py。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.search import syncer  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Outbox 游标与死信巡检（C1–C6）")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--lag-warn", type=int, default=syncer.DEFAULT_LAG_WARN)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir)
    world_path, index_path = data_dir / "world.db", data_dir / "index.db"
    missing = [str(p) for p in (world_path, index_path) if not p.is_file()]
    if missing:
        print(f"缺少文件：{missing}（先跑 tools/init_db.py）", file=sys.stderr)
        return 2

    world = dbmod.connect(world_path, readonly=True)
    index = dbmod.connect(index_path, readonly=False)
    try:
        report = syncer.check_outbox_cursor_integrity(world, index, lag_warn=args.lag_warn)
    finally:
        index.close()
        world.close()

    # N-2 修正：游标「齐」不代表索引「有内容」。world 有消息但 index 一条文档都没有，
    # 说明消费循环或重建从未真正落地；这不是 warning，是失败。
    emptiness = ""
    try:
        world2 = dbmod.connect(world_path, readonly=True)
        try:
            world_messages = int(world2.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        finally:
            world2.close()
        parents = int((report.get("stats") or {}).get("index_message_parents", 0))
        if world_messages > 0 and parents == 0:
            emptiness = f"world 有 {world_messages} 条消息，但 index 里 0 条消息文档（跑 tools/rebuild_index.py）"
            report["ok"] = False
            report.setdefault("errors", []).append({"code": "index_empty", "message": emptiness})
    except Exception as exc:  # 只影响这一条附加判定，不影响主巡检结论
        report.setdefault("warnings", []).append("index_empty_check_failed: " + str(exc)[:80])

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("outbox cursor: " + ("OK" if report["ok"] else "FAIL"))
        for key, value in (report.get("stats") or {}).items():
            print(f"  {key}: {value}")
        for err in report.get("errors", ()):
            if isinstance(err, dict):
                print(f"  ERROR {err.get('code')}: {err.get('message')}")
            else:
                print(f"  ERROR {err}")
        for warn in report.get("warnings", ()):
            if isinstance(warn, dict):
                print(f"  WARN  {warn.get('code')}: {warn.get('message')}")
            else:
                print(f"  WARN  {warn}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
