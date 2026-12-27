"""tools.replay_dead_letter · 死信回补（ADR-005 §7）。

用法：
    python tools/replay_dead_letter.py --seq 12 --by owner
    python tools/replay_dead_letter.py --seq 12 --dry-run

做两件事：
  1. 为原聚合重新投递一条 upsert 事件（让 Syncer 重新派生）
  2. 把死信标记 resolved_by / resolved_at
两步在同一 world.db 事务内完成。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.storage import db, schema_world  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回补一条 Outbox 死信")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--seq", type=int, required=True)
    ap.add_argument("--by", default="owner")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    world = db.connect(Path(args.data_dir) / "world.db", synchronous="FULL")
    try:
        row = world.execute(
            "SELECT seq, aggregate_type, aggregate_id, attempts, reason_code, detail, resolved_at"
            " FROM sync_dead_letters WHERE seq = ?",
            (args.seq,),
        ).fetchone()
        if row is None:
            print("未找到死信 seq=" + str(args.seq))
            return 2
        if row["resolved_at"]:
            print("该死信已于 " + str(row["resolved_at"]) + " 处理过")
            return 3

        print("待回补死信：" + json.dumps(dict(row), ensure_ascii=False))
        if args.dry_run:
            print("dry-run：未做任何修改")
            return 0

        now = schema_world.utc_now_iso()
        world.execute("BEGIN IMMEDIATE")
        try:
            cur = world.execute(
                "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type, created_at)"
                " VALUES(?, ?, ?, ?)",
                (row["aggregate_type"], row["aggregate_id"], "upsert", now),
            )
            new_seq = cur.lastrowid
            world.execute(
                "UPDATE sync_dead_letters SET resolved_at = ?, resolved_by = ? WHERE seq = ?",
                (now, args.by, args.seq),
            )
            world.execute("COMMIT")
        except Exception:
            world.execute("ROLLBACK")
            raise

        print("已回补：新事件 seq=" + str(new_seq) + "；死信 seq=" + str(args.seq) + " 标记 resolved_by=" + args.by)
        return 0
    finally:
        world.close()


if __name__ == "__main__":
    raise SystemExit(main())

