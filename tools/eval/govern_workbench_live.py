"""Bounded, synthetic-only DeepSeek validation through the real Manual task chain.

Opt in: python -X utf8 -B tools/eval/govern_workbench_live.py --live --configured-gateway
Only --configured-gateway reads the credential already assigned to the exact local gateway.
No real archives are opened; model outputs are not submitted or approved.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
from contextlib import closing

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools"), str(ROOT / "tests" / "curator"), str(Path(__file__).parent)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--configured-gateway", action="store_true")
    ap.add_argument("--full", action="store_true", help="Use consistent synthetic handover evidence and request all four work item kinds")
    args = ap.parse_args()
    if not args.live:
        print(json.dumps({"status": "not_requested", "model_calls": 0}))
        return 0
    if args.configured_gateway and not os.environ.get("STUDIO_EVAL_KEY"):
        from wxbot_studio.core.config import load_config
        from run_admin import _configured_gateway
        _configured_gateway(load_config())
    if not os.environ.get("STUDIO_EVAL_KEY"):
        print(json.dumps({"status": "credential_unavailable", "model_calls": 0}))
        return 2
    from test_govern_workbench_flow import fixture, REQ, SCOPE
    from wxbot_studio.curator.manual import Manual
    from wxbot_studio.curator.manifest import BUDGETS
    with fixture() as (cfg, world, *_):
        if args.full:
            world.execute("UPDATE messages SET content=? WHERE msg_uid='m1' AND group_scope_id=3",
                          ("发布交接由甲负责，发布前已经核对回滚步骤与交接清单。",))
            world.execute("UPDATE messages SET content=? WHERE msg_uid='m2' AND group_scope_id=3",
                          ("确认甲已核对交接清单。交接说明甲与交接说明乙是重复的概述，可合并保留原摘要。",))
            from wxbot_studio.storage import db
            from wxbot_studio.search.indexer import upsert_message_doc
            with closing(db.connect(cfg.path("paths.index_db"))) as index:
                for row in world.execute("SELECT msg_uid,group_scope_id,ts_ms,content FROM messages WHERE msg_uid IN ('m1','m2') AND group_scope_id=3"):
                    upsert_message_doc(index, **dict(row))
        service = Manual(cfg, spawn=lambda fn: fn())
        request = dict(REQ, depth="standard", task=(
            "这是一次合成资料治理验证。先读取正式分类、字段模板、结构化记录，并完整检查交接说明甲和交接说明乙。"
            "然后准备一份适用于交接知识的正式分类工作稿，以及一份名为交接风险核对的新字段模板工作稿。"
            "模板可以参照已读取的模板结构，只调整名称与说明。依据本批原话，保留待人工核对。"
            "不要送审、批准或访问外部网站；完成这两份建议后结束，不做其他变更。"))
        if args.full:
            request["task"] = ("合成资料治理验证：先读取正式分类、已有字段模板、记录；查找并完整核对交接说明甲和交接说明乙。"
                "根据本批原话，准备四类工作稿：一份交接主题正式分类、一份新模板（参考已有结构只修改名称说明）、"
                "一份使用现有已批准模板的交接记录（owner甲、verified为true、status为已核对），以及两条重复交接实体的合并候选。"
                "合并保留一条实体的现有名称和摘要，不编造综合正文。可以不填questions，需如实说明未试查。"
                "所有编号/版本必须来自实际读取，不使用尚未批准的新模板。只准备四种建议、不要送审或批准，完成后结束。")
        preview = service.request("preview", request)
        job = service.request("start", dict(request, token=preview["token"], consent=True))
        detail = service.request("detail", dict(SCOPE, **job))
        kinds = [i["kind"] for i in detail.get("work_items", [])]
        pending = world.execute("SELECT count(*) FROM proposals WHERE review_status='pending'").fetchone()[0]
        required = {"classification", "field_template", "record", "reorganization"} if args.full else {"classification", "field_template"}
        passed = detail["status"] == "completed" and required <= set(kinds) and pending == 0
        report = {"model": "cn:deepseek-v4.1-flash", "synthetic_only": True, "passed": passed,
            "status": detail["status"], "summary": detail.get("summary"), "usage": detail.get("usage"),
            "limits": BUDGETS["standard"], "work_items": [
                {k: i[k] for k in ("kind", "action", "title")} for i in detail.get("work_items", [])],
            "tools": [{k: e.get(k) for k in ("tool", "status", "summary")}
                      for e in detail.get("events", []) if e.get("kind") == "tool"], "pending": pending}
        print(json.dumps(report, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
