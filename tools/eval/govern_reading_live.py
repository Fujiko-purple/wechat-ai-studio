"""Opt-in live-model validation of Manual reading and source-page tools.

Only synthetic temporary stores. No publishing, real archives or group sends.
Endpoint, model and credential environment variable must be explicitly configured.
This script never loads the repository's or another instance's local configuration.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools"), str(ROOT / "tests/curator"), str(Path(__file__).parent)]


def live_settings(args):
    """Return a provider mapping or a safe status; never echo configuration values."""
    if not args.base_url or not args.model:
        return None, "model_configuration_required"
    try:
        endpoint = urlsplit(args.base_url)
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
                or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
            return None, "invalid_endpoint"
        endpoint.port  # Validate a supplied port without connecting.
    except ValueError:
        return None, "invalid_endpoint"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.key_env):
        return None, "invalid_credential_environment"
    if not os.environ.get(args.key_env):
        return None, "credential_unavailable"
    return dict(provider="reading-evaluation", base_url=args.base_url.rstrip("/"),
                model_id=args.model, api_key_env=args.key_env, context_window=1000000,
                max_output_tokens=4000, timeout_s=60,
                extra={"response_format": {"type": "json_object"}}), None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--base-url", default=os.environ.get("STUDIO_EVAL_BASE_URL", ""))
    parser.add_argument("--model", default=os.environ.get("STUDIO_EVAL_MODEL", ""))
    parser.add_argument("--key-env", default="STUDIO_EVAL_KEY",
                        help="Name of the credential environment variable, never the key itself")
    args = parser.parse_args(argv)
    if not args.live:
        print(json.dumps({"status": "not_requested", "model_calls": 0}))
        return 0
    provider, error = live_settings(args)
    if error:
        print(json.dumps({"status": error, "model_calls": 0}))
        return 2
    from test_govern_workbench_flow import fixture, SCOPE
    from wxbot_studio.curator.manual import Manual
    from wxbot_studio.curator.agent import make_llm_from_config
    from wxbot_studio.curator.manifest import MODEL, BUDGETS
    from wxbot_studio.ontology import repo
    from wxbot_studio.search.indexer import upsert_message_doc
    from wxbot_studio.storage import db
    with fixture(approved_template=False) as (cfg, world, *_):
        body = ("交接规程：本材料为合成验收文本。发布前应核对检查清单与回滚演练。\n" +
                "\n".join(f"核对记录{i:03d}：检查交接清单、回滚入口与值班记录；本项仅表示操作顺序，不证明实际执行。"
                          for i in range(1, 151)) +
                "\n最终修订：必须先演练再发布，旧稿中直接上线的表述已经撤销。")
        ident = repo.create_object(world, "entity", 3, {"canonical_name": "合成长文交接规程",
            "entity_type": "procedure", "domain": "研发交接", "summary": body})
        evidence = {"m1": "确认合成长文交接规程用于发布前核对清单及回滚演练；它不是已经执行完成的回执。",
                    "m2": "更正交接规程：必须先演练再发布，直接上线的旧表述已撤销。应把这类约束作为交接规范核对。"}
        for uid, content in evidence.items():
            world.execute("UPDATE messages SET content=? WHERE msg_uid=? AND group_scope_id=3", (content, uid))
            world.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence','2026-12-08T00:00:00Z')", (ident, uid))
        with closing(db.connect(cfg.path("paths.index_db"))) as index:
            for row in world.execute("SELECT msg_uid,group_scope_id,ts_ms,content FROM messages WHERE msg_uid IN ('m1','m2')"):
                upsert_message_doc(index, **dict(row))
        service = Manual(cfg, llm=make_llm_from_config({"llm": {"providers": [provider]}}),
                         spawn=lambda fn: fn())
        request = dict(SCOPE, model=MODEL, mode="catalog", depth="extended", object=ident,
            catalog_sources=True, catalog_source_paging=True,
            task=(f"合成工程验收：完整读取知识{ident}的全部字段与长正文，读到最后的更正。"
                  "请使用read_material按字段与next_offset续读，不用摘要代替正文。"
                  "再用read_sources每页limit=1读取本次固定范围内的两条关联原话，用返回next续页。"
                  "核对正式分类后，依据原话准备一份交接规范的正式分类工作稿，说明用途与适用边界。"
                  "不要把操作规范当执行回执，不送审不批准，不调用外网。完成后如实总结已读和未处理的范围。"))
        preview = service.request("preview", request)
        job = service.request("start", dict(request, token=preview["token"], consent=True))
        detail = service.request("detail", dict(SCOPE, **job))
        reading = detail.get("reading_progress", {})
        sources = detail.get("source_progress", {})
        pending = world.execute("SELECT count(*) FROM proposals WHERE review_status='pending'").fetchone()[0]
        complete = any(row["kind"] == "object" and row["id"] == ident and row["complete"]
                       for row in reading.get("objects", []))
        tools = [event for event in detail.get("events", []) if event["kind"] == "tool"]
        work = [{k: item[k] for k in ("kind", "action", "title")} for item in detail.get("work_items", [])]
        passed = (detail["status"] == "completed" and complete and sources.get("read") == 2
                  and any(item["kind"] == "classification" for item in work) and pending == 0)
        print(json.dumps({"model": provider["model_id"], "synthetic_only": True, "passed": passed,
            "status": detail["status"], "summary": detail.get("summary"), "usage": detail.get("usage"),
            "limits": BUDGETS["extended"], "text_chars": len(body), "complete_reading": complete,
            "reading_progress": reading, "source_progress": sources, "work_items": work,
            "tools": [{k: event.get(k) for k in ("tool", "status", "summary")} for event in tools],
            "pending_proposals": pending, "group_messages_sent": 0}, ensure_ascii=False))
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
