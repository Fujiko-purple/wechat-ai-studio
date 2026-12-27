"""tools.approve_proposal · 审批一条提案（命令行，W8 收件箱页做出来之前用它）。

用法：
    python tools/approve_proposal.py --list
    python tools/approve_proposal.py --id 1 --approve
    python tools/approve_proposal.py --id 1 --reject --note "标题是猜的"
    python tools/approve_proposal.py --id 1 --show

为什么单独一个脚本：`ontology.approval` 的 API 要求调用方传入「操作者可管理的作用域」，
命令行得先把这件事说清楚（本机管理员 = 全作用域，但脚本仍然显式列出群作用域，
免得将来多用户时这里变成后门）。

写什么：审批通过 = 正式对象 + `audit_logs` + `outbox_events` + 提案状态，**同一事务**。
不做：不推进索引游标（审批完请跑 `tools/rebuild_index.py`）、不自动批量、不自动批准。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config  # noqa: E402
from wxbot_studio.ontology import approval  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402


def _rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def _show(conn, proposal_id) -> int:
    row = conn.execute(
        "SELECT id, action_type, target_object_id, base_version, review_status, rationale,"
        " payload_json, diff_json, created_at, reviewed_by, review_note FROM proposals WHERE id = ?",
        (int(proposal_id),),
    ).fetchone()
    if row is None:
        print("提案不存在：" + str(proposal_id), file=sys.stderr)
        return 2
    print("提案 #" + str(row["id"]))
    print("  动作      " + str(row["action_type"]))
    print("  目标对象  " + str(row["target_object_id"] if row["target_object_id"] else "（新建）"))
    print("  基线版本  " + str(row["base_version"] if row["base_version"] else "—"))
    print("  状态      " + str(row["review_status"]))
    print("  理由      " + str(row["rationale"]))
    print("  创建于    " + str(row["created_at"]))
    if row["reviewed_by"]:
        print("  由        " + str(row["reviewed_by"]) + " · " + str(row["review_note"]))
    try:
        payload = json.loads(row["payload_json"] or "{}")
        print("  payload   " + json.dumps(payload, ensure_ascii=False)[:600])
    except ValueError:
        print("  payload   （不是合法 JSON）")
    evidence = _rows(
        conn,
        "SELECT msg_uid, evidence_role, excerpt FROM proposal_evidence WHERE proposal_id = ?"
        " ORDER BY source_order",
        (int(proposal_id),),
    )
    print("  证据 " + str(len(evidence)) + " 条")
    for item in evidence:
        print("    - " + str(item["msg_uid"]) + "  " + (str(item["excerpt"]) or "")[:100])
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="审批提案（命令行）")
    ap.add_argument("--id", type=int, default=None, help="提案 id")
    ap.add_argument("--list", action="store_true", help="列出 pending 提案")
    ap.add_argument("--show", action="store_true", help="只看详情，不改状态")
    ap.add_argument("--approve", action="store_true", help="批准并落地")
    ap.add_argument("--reject", action="store_true", help="拒绝（只改状态，不动对象）")
    ap.add_argument("--note", default="", help="审批备注（拒绝时就是理由）")
    ap.add_argument("--actor", default="owner", help="操作者标识（写进 audit_logs.actor_id）")
    ap.add_argument("--config", default=None, help="额外配置文件")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    world_path = cfg.path("paths.world_db")
    if world_path is None or not Path(world_path).is_file():
        print("找不到 world.db", file=sys.stderr)
        return 2
    conn = dbmod.connect(world_path)
    try:
        if args.list or args.id is None:
            rows = _rows(
                conn,
                "SELECT id, action_type, review_status, substr(rationale, 1, 60) AS why"
                " FROM proposals WHERE review_status IN ('pending', 'conflict') ORDER BY id",
            )
            if not rows:
                print("没有待审提案（pending / conflict 都是空）")
                return 0
            for row in rows:
                print(
                    "#" + str(row["id"]) + "  " + str(row["action_type"])
                    + "  " + str(row["review_status"]) + "  " + str(row["why"])
                )
            return 0

        if args.show or not (args.approve or args.reject):
            return _show(conn, args.id)

        # 操作者可管理的作用域：本机管理员=全作用域。显式列出来，别在代码里留「None 就是全开」的暗门。
        allowed = [int(r[0]) for r in _rows(conn, "SELECT id FROM scopes ORDER BY id")]
        if args.approve:
            result = approval.approve(
                conn, args.id, allowed_scope_ids=allowed, actor_type="owner",
                actor_id=args.actor, note=args.note,
            )
        else:
            result = approval.reject(
                conn, args.id, actor_type="owner", actor_id=args.actor, note=args.note,
            )
        print("结果：" + result.outcome + ("（" + result.code + "）" if result.code else ""))
        print("  说明    " + str(result.message))
        if result.object_id is not None:
            print("  对象    #" + str(result.object_id) + "  版本 " + str(result.to_version))
        if result.audit_id is not None:
            print("  审计    #" + str(result.audit_id))
        if result.outcome == "success":
            print("")
            print("下一步：python tools/rebuild_index.py   （把新对象推进检索索引）")
        return 0 if result.outcome in ("success", "rejected") else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
