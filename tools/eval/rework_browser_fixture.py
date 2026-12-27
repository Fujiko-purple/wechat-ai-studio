"""Synthetic, throw-away Studio fixture for the R8 browser acceptance tool.

This module only writes below a caller-supplied, empty temporary directory. It never
reads config.local.yaml, environment credentials or any existing world/index/worklog.
The browser runner invokes :func:`seed_fixture` before starting its isolated server.

Run ``python -X utf8 -B tools/eval/rework_browser_fixture.py`` for a no-browser
self-check of the fixture and temporary cleanup.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
for _path in (str(SRC), str(TOOLS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from wxbot_studio.curator import reorganization_store as reorg_store  # noqa: E402
from wxbot_studio.ontology import (  # noqa: E402
    approval,
    classification_registry as classes,
    field_templates,
    records,
)
from wxbot_studio.ontology.scope_policy import resolve_scope_set  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world, worklog  # noqa: E402
import build_text_index as text_index_builder  # noqa: E402

TS = "2026-12-20T08:00:00Z"

# Deliberately long synthetic names: the browser scenarios assert wrapping, no
# accidental horizontal document overflow and keyboard focus visibility.
ACCOUNT_A_NAME = "示例助手研发发布与知识治理专用账号（超长名称合成）"
ACCOUNT_B_NAME = "社群运营值守与回访记录账号（合成）"
GROUP_A_NAME = "发布交接与回滚演练群（含很长群名的窄屏布局验收）"
GROUP_B_NAME = "周末读书与版本排期群（第二个范围）"
GROUP_C_NAME = "客服回访与合成验收群"

RECORD_A1_TITLE = (
    "12 月 20 日研发交接记录：超长标题用于检查桌面与 375 像素下的换行、"
    "截断、焦点可见性和无横向溢出（第一期）"
)
RECORD_A2_TITLE = "灰度发布观测记录（第二期合成基线）"
RECORD_B1_TITLE = "周末读书会值班记录（B 范围合成基线）"
RECORD_NEW_TITLE = (
    "浏览器新建：发布前核对记录（含长标题用于桌面与窄屏布局、焦点和宽度溢出验收）"
)
RECORD_UPDATED_TITLE = "浏览器修订：发布前核对记录（负责人已复核）"
CLASS_A1_NAME = "发布交接与回滚（合成）"
CLASS_A2_NAME = "版本排期与灰度观察（合成）"
CLASS_B1_NAME = "读书会排期（合成）"
CLASS_NEW_NAME = "发布前回滚演练（浏览器合成分类）"
REORG_DRAFT_TITLES = {
    "ready": "合并发布交接与回滚清单草稿（桌面冲突验收）",
    "f05": "草稿 A：保留原交接条目（待绑定当前编辑内容）",
    "conflict": "草稿：竞态版本保护（保存冲突验收）",
    "race": "范围 A：待延迟预览草稿（切群竞态验收）",
    "duplicate": "重复提交验收草稿（合并灰度观测与排期）",
    "scope_b": "B 群：书单与共读安排合并草稿（范围隔离基线）"
}
PENDING_TEMPLATE_NAME = "待审值班模板（仅合成收件箱基线）"
TEMPLATE_A_NAME = "研发交接记录（合成基线模板）"
TEMPLATE_B_NAME = "周末值班记录（合成基线模板）"
ENTITY_A1_NAME = "发布前交接核对清单"
ENTITY_A2_NAME = "回滚步骤与责任人表"
ENTITY_A3_NAME = "灰度发布观测记录"
ENTITY_A4_NAME = "版本排期变更说明"
SPLIT_SOURCE_NAME = "发布交接与回滚综合条目（拆分源合成）"
SPLIT_SOURCE_SUMMARY = "同时包含发布前交接清单与回滚步骤说明的综合合成条目，可按两部分拆分。"
SPLIT_SOURCE_DETAIL = "综合条目详情：交接清单与回滚步骤分别来自本群两条合成原话。"
SPLIT_PART1_NAME = "发布交接清单（拆分一·综合条目）"
SPLIT_PART2_NAME = "回滚步骤清单（拆分二·综合条目）"
SPLIT_PART1_SUMMARY = "交接清单部分：发布前交接事项与负责人，来源于第一条本群原话。"
SPLIT_PART2_SUMMARY = "回滚步骤部分：灰度观察与回滚演练步骤，来源于第二条本群原话。"
SPLIT_PART1_DETAIL = "交接清单部分详情：保留交接事项，回滚演练内容归入另一部分。"
SPLIT_PART2_DETAIL = "回滚步骤部分详情：保留回滚演练步骤，交接事项归入另一部分。"
SPLIT_QUERY = "综合条目"

TEXT_FIELD = {"name": "owner", "label": "负责人", "type": "text", "required": True,
              "constraints": {"min_len": 1, "max_len": 50}}

MODEL_PRIMARY_NAME = "synth-primary"
MODEL_BACKUP_NAME = "synth-backup"
MODEL_PRIMARY_ID = "synth-primary-chat"
MODEL_BACKUP_ID = "synth-backup-chat"


def _class_definition(name: str, *, definition: str, include: str, exclude: str,
                      aliases: list[str], terms: list[str], domains: list[str] | None = None,
                      any_terms: list[str] | None = None, none: list[str] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "name": name,
        "aliases": aliases,
        "definition": definition,
        "include_when": include,
        "exclude_when": exclude,
        "positive_examples": ["这个分类应当回答什么？"],
        "negative_examples": ["今晚吃什么？"],
        "retrieval_terms": terms,
        "match": {
            "kinds": ["entity"],
            "domains": domains or [],
            "categories": [],
            "any": any_terms or terms,
            "all": [],
            "none": none or [],
            "include_refs": [],
            "exclude_ids": [],
        },
    }


def _account(conn: sqlite3.Connection, key: str, account_id: str, wxid: str, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS)
    )
    scope = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO accounts(scope_id,scope_type,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
        "VALUES(?,?,?,?,?,1,?,?)",
        (scope, "account", account_id, wxid, name, TS, TS),
    )
    return scope


def _group(conn: sqlite3.Connection, account: int, key: str, wxid: str, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (key, TS)
    )
    scope = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id,scope_type,wx_group_id,name,enabled,created_at,updated_at) "
        "VALUES(?,?,?,?,1,?,?)",
        (scope, "group", wxid, name, TS, TS),
    )
    conn.execute(
        "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
        "VALUES(?,?,'active',1,?)",
        (account, scope, TS),
    )
    return scope


def _entity(conn: sqlite3.Connection, scope: int, name: str, summary: str, *, domain: str = "研发") -> int:
    cur = conn.execute(
        "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
        "VALUES('entity',?,'active',1,?,?)",
        (scope, TS, TS),
    )
    oid = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) "
        "VALUES(?,?,?,?,?,?)",
        (oid, scope, name, "procedure", domain, summary),
    )
    return oid


def _message(conn: sqlite3.Connection, msg_uid: str, scope: int, sender: str, name: str,
             content: str, ts_ms: int) -> None:
    conn.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
        "VALUES(?,?,?,?,'text',?,?,?)",
        (msg_uid, scope, sender, name, content, ts_ms, TS),
    )


def _approve(conn: sqlite3.Connection, gid: int, pid: int, account: int | None = None,
             group: int | None = None, *, actor: str = "fixture") -> Any:
    allowed = [gid] + ([account] if account is not None else []) + ([group] if group is not None else [])
    result = approval.approve(conn, pid, allowed_scope_ids=allowed, actor_id=actor)
    if getattr(result, "outcome", "") != "success":
        raise RuntimeError(
            "fixture approval failed: proposal=" + str(pid) + " outcome=" + repr(getattr(result, "outcome", None))
            + " message=" + repr(getattr(result, "message", None))
            + " detail=" + repr(getattr(result, "detail", None))
        )
    return result


def _publish_class(conn: sqlite3.Connection, gid: int, account: int, group: int,
                   definition: dict[str, Any], rationale: str) -> int:
    scope = resolve_scope_set(gid, account, group)
    preview = classes.publication_preview(
        conn, scope, account_scope_id=account, group_scope_id=group,
        definition=definition, target_class_id=None, expected_head=0,
    )
    submitted = classes.submit_publish(
        conn, scope, account_scope_id=account, group_scope_id=group,
        definition=definition, target_class_id=None, expected_head=0,
        preview_token=preview["preview_token"], rationale=rationale,
        review={"confirmed": True, "positive_example": "这个分类应当回答什么？",
                "negative_example": "今晚吃什么？"},
        actor_id="fixture",
    )
    result = _approve(conn, gid, int(submitted["proposal_id"]), account, group)
    detail = getattr(result, "detail", {}) or {}
    if isinstance(detail, dict) and detail.get("class_id") is not None:
        return int(detail["class_id"])
    # Fall back to the stable identity stored in the preview payload.
    row = conn.execute("SELECT class_id FROM semantic_classes WHERE account_scope_id=? AND group_scope_id=? ORDER BY class_id DESC LIMIT 1",
                       (account, group)).fetchone()
    if row is None:
        raise RuntimeError("published class id not found")
    return int(row[0])


def _publish_template(conn: sqlite3.Connection, gid: int, account: int, group: int,
                      definition: dict[str, Any], rationale: str) -> int:
    scope = resolve_scope_set(gid, account, group)
    preview = field_templates.publication_preview(
        conn, scope, account_scope_id=account, group_scope_id=group,
        definition=definition, template_id=None, expected_head=0,
    )
    submitted = field_templates.submit_publish(
        conn, scope, account_scope_id=account, group_scope_id=group,
        definition=definition, template_id=None, expected_head=0,
        preview_token=preview["preview_token"], rationale=rationale, actor_id="fixture",
    )
    result = _approve(conn, gid, int(submitted["proposal_id"]), account, group)
    detail = getattr(result, "detail", {}) or {}
    if isinstance(detail, dict) and detail.get("template_id") is not None:
        return int(detail["template_id"])
    row = conn.execute(
        "SELECT template_id FROM field_templates WHERE account_scope_id=? AND group_scope_id=? ORDER BY template_id DESC LIMIT 1",
        (account, group),
    ).fetchone()
    if row is None:
        raise RuntimeError("published template id not found")
    return int(row[0])


def _submit_record(conn: sqlite3.Connection, gid: int, account: int, group: int,
                   template_id: int, title: str, summary: str, values: dict[str, Any],
                   evidence: list[str], rationale: str) -> int:
    scope = resolve_scope_set(gid, account, group)
    created = records.submit_create(
        conn, scope, account_scope_id=account, group_scope_id=group,
        template_id=template_id, template_version=1, title=title, summary=summary,
        values=values, rationale=rationale, evidence_msg_uids=evidence, actor_id="fixture",
    )
    pid = int(created["proposal_id"])
    result = _approve(conn, gid, pid, account, group)
    oid = getattr(result, "object_id", None)
    if oid is None:
        detail = getattr(result, "detail", {}) or {}
        oid = detail.get("object_id") if isinstance(detail, dict) else None
    if oid is None:
        row = conn.execute(
            "SELECT r.object_id FROM records r JOIN field_templates t ON t.template_id=r.template_id "
            "WHERE r.title=? AND r.template_id=? AND t.account_scope_id=? AND t.group_scope_id=? ORDER BY r.object_id DESC LIMIT 1",
            (title, template_id, account, group),
        ).fetchone()
        if row is None:
            raise RuntimeError("approved record id not found")
        oid = row[0]
    return int(oid)


def _merge_plan(account: int, group: int, keep: int, absorb: int, title: str, rationale: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "account_scope_id": int(account),
        "group_scope_id": int(group),
        "title": title,
        "rationale": rationale,
        "operations": [{
            "op_id": "m1",
            "type": "merge",
            "retain": {"object_id": int(keep), "expected_version": 1},
            "absorb": [{"object_id": int(absorb), "expected_version": 1}],
            "field_resolutions": [
                {"field": "canonical_name", "strategy": "retain"},
                {"field": "summary", "strategy": "retain"},
            ],
        }],
    }


def _save_reorg(conn: sqlite3.Connection, gid: int, account: int, group: int,
                keep: int, absorb: int, title: str) -> dict[str, Any]:
    scope = resolve_scope_set(gid, account, group)
    plan = _merge_plan(account, group, keep, absorb, title, "浏览器合成验收草稿")
    saved = reorg_store.save_draft(conn, scope, plan, actor_id="fixture")
    if not saved.get("draft_id"):
        raise RuntimeError("reorg draft id missing")
    if not (saved.get("preview") or {}).get("ready"):
        raise RuntimeError("fixture reorg draft preview not ready: " + repr(saved.get("preview")))
    return {"id": int(saved["draft_id"]), "title": title, "revision": int(saved["revision"])}


def _copy_sqlite(source: Path, target: Path) -> None:
    """Use SQLite's backup API, not a byte copy of a WAL database."""
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def seed_fixture(root: Path, *, with_split_source: bool = False) -> dict[str, Any]:
    """Build world/index/worklog and return identifiers for browser scenarios.

    ``root`` must be a new, empty directory such as one returned by
    ``tempfile.mkdtemp(prefix='rework-browser-')``. No product default path or
    default configuration is read.
    """
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("rework_browser fixture root must be empty: " + str(root))
    if "wechat-ai-bot-v3" in (part.casefold() for part in root.parts):
        raise ValueError("refusing to use a path associated with v3")
    world_path = root / "world.db"
    index_path = root / "index.db"
    worklog_path = worklog.location(world_path)

    info: dict[str, Any] = {
        "root": str(root),
        "world_db": str(world_path),
        "index_db": str(index_path),
        "worklog_db": str(worklog_path),
    }

    conn = db.connect(world_path)
    try:
        initialised = schema_world.init(conn)
        gid = int(schema_world.ensure_global_scope(conn))
        info["global_scope_id"] = gid
        info["world_schema_version"] = int(schema_world.applied_version(conn))
        if info["world_schema_version"] < 9:
            raise RuntimeError("world v9+ is required for the browser fixture")

        account_a = _account(conn, "fixture-acct-a", "acct-fixture-a", "wxid_fixture_bot_a", ACCOUNT_A_NAME)
        account_b = _account(conn, "fixture-acct-b", "acct-fixture-b", "wxid_fixture_bot_b", ACCOUNT_B_NAME)
        group_a = _group(conn, account_a, "fixture-room-a", "room-a@chatroom", GROUP_A_NAME)
        group_b = _group(conn, account_a, "fixture-room-b", "room-b@chatroom", GROUP_B_NAME)
        group_c = _group(conn, account_b, "fixture-room-c", "room-c@chatroom", GROUP_C_NAME)
        info["accounts"] = {"a": account_a, "b": account_b}
        info["groups"] = {"a": group_a, "b": group_b, "c": group_c}
        info["scope_options"] = [
            {"key": "a", "account": account_a, "room": group_a, "owner": ACCOUNT_A_NAME, "name": GROUP_A_NAME},
            {"key": "b", "account": account_a, "room": group_b, "owner": ACCOUNT_A_NAME, "name": GROUP_B_NAME},
            {"key": "c", "account": account_b, "room": group_c, "owner": ACCOUNT_B_NAME, "name": GROUP_C_NAME},
        ]

        # Group A knowledge. Several independent pairs feed separate reorg drafts,
        # so a failed scenario cannot consume another scenario's input.
        ent: dict[str, int] = {}
        ent["a1"] = _entity(conn, group_a, ENTITY_A1_NAME, "发布前逐项核对交接清单，并明确回滚步骤和负责人。")
        ent["a2"] = _entity(conn, group_a, ENTITY_A2_NAME, "回滚演练步骤、责任人、通知顺序和确认方式。")
        ent["a3"] = _entity(conn, group_a, ENTITY_A3_NAME, "灰度发布后的排期、观测项与回滚阈值。")
        ent["a4"] = _entity(conn, group_a, ENTITY_A4_NAME, "版本排期、发布窗口以及灰度观测安排。")
        ent["f5_keep"] = _entity(conn, group_a, "草稿A保留条目：交接清单", "草稿A原始摘要，用于核对未保存编辑不会被误送审。")
        ent["f5_absorb"] = _entity(conn, group_a, "草稿A吸收条目：值班交接", "草稿A吸收摘要，只作合成验收。")
        ent["conflict_keep"] = _entity(conn, group_a, "冲突验收保留条目", "浏览器保存冲突场景的原始保留条目。")
        ent["conflict_absorb"] = _entity(conn, group_a, "冲突验收吸收条目", "浏览器保存冲突场景的原始吸收条目。")
        ent["race_keep"] = _entity(conn, group_a, "切群竞态保留条目", "延迟预览场景的保留条目。")
        ent["race_absorb"] = _entity(conn, group_a, "切群竞态吸收条目", "延迟预览场景的吸收条目。")
        ent["dup_keep"] = _entity(conn, group_a, "重复提交保留条目", "重复提交场景的保留条目。")
        ent["dup_absorb"] = _entity(conn, group_a, "重复提交吸收条目", "重复提交场景的吸收条目。")
        # Group B / C data must never appear after switching to or from A.
        ent["b1"] = _entity(conn, group_b, "十二月共读书单", "周末读书会的共读书单与领读安排。", domain="读书")
        ent["b2"] = _entity(conn, group_b, "共读进度与值班表", "共读进度、领读值班和书单补充。", domain="读书")
        ent["c1"] = _entity(conn, group_c, "客服回访常见问题", "客服回访时核对的常见问题和交接项。", domain="客服")
        info["entities"] = ent

        msg_uids = []
        _message(conn, "syn-a-msg-1", group_a, "wxid_fixture_a1", "甲同学",
                 "发布前先核对交接清单，确认回滚步骤和负责人。", 1766217600000)
        msg_uids.append("syn-a-msg-1")
        _message(conn, "syn-a-msg-2", group_a, "wxid_fixture_a2", "乙同学",
                 "灰度发布当晚按排期观察，发现异常就按回滚演练步骤处理。", 1766217660000)
        msg_uids.append("syn-a-msg-2")
        _message(conn, "syn-b-msg-1", group_b, "wxid_fixture_b1", "丙同学",
                 "这周共读书单已经排好，周六晚上由我领读。", 1766217720000)
        _message(conn, "syn-c-msg-1", group_c, "wxid_fixture_c1", "丁同学",
                 "客服回访先确认来访时间和交接人。", 1766217780000)
        info["messages"] = msg_uids
        if with_split_source:
            # Extra split source for --scenario reorg-split only: active group-A entity
            # with two本群 messages as its sources and two visible relations to other
            # active entities. Inserted before the text index is built below.
            split_source = _entity(conn, group_a, SPLIT_SOURCE_NAME, SPLIT_SOURCE_SUMMARY)
            conn.execute("UPDATE entities SET detail=? WHERE object_id=?", (SPLIT_SOURCE_DETAIL, split_source))
            for order, uid in enumerate(("syn-a-msg-1", "syn-a-msg-2"), start=1):
                conn.execute(
                    "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) "
                    "VALUES(?,?,?,?,?)", (split_source, uid, "evidence", order, TS),
                )
            cur = conn.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (split_source, "related_to", int(ent["a3"]), "综合条目关联灰度观测记录的合成关系", 1.0, TS),
            )
            link1 = int(cur.lastrowid)
            cur = conn.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (split_source, "mentions", int(ent["a4"]), "综合条目提及版本排期说明的合成关系", 1.0, TS),
            )
            link2 = int(cur.lastrowid)
            info["split_source"] = {
                "object_id": int(split_source),
                "name": SPLIT_SOURCE_NAME,
                "summary": SPLIT_SOURCE_SUMMARY,
                "detail": SPLIT_SOURCE_DETAIL,
                "messages": ["syn-a-msg-1", "syn-a-msg-2"],
                "links": [
                    {"link_id": link1, "relation": "related_to", "other_object_id": int(ent["a3"]),
                     "other_title": ENTITY_A3_NAME},
                    {"link_id": link2, "relation": "mentions", "other_object_id": int(ent["a4"]),
                     "other_title": ENTITY_A4_NAME},
                ],
                "part_names": [SPLIT_PART1_NAME, SPLIT_PART2_NAME],
                "part_summaries": [SPLIT_PART1_SUMMARY, SPLIT_PART2_SUMMARY],
                "part_details": [SPLIT_PART1_DETAIL, SPLIT_PART2_DETAIL],
                "recall_query": SPLIT_QUERY,
            }
        conn.commit()

        # Active classifications: two in A, one in B. Settings stay at schema defaults.
        cls_a1 = _publish_class(conn, gid, account_a, group_a, _class_definition(
            CLASS_A1_NAME,
            definition="回答发布前需要核对哪些交接事项、回滚步骤和负责人。",
            include="研发发布前的交接、回滚与演练记录", exclude="日常值班排班与读书计划",
            aliases=["上线交接", "回滚清单"], terms=["交接", "回滚"], domains=["研发"],
            any_terms=["交接", "回滚", "演练"], none=["排班"],
        ), "合成基线：发布交接分类")
        cls_a2 = _publish_class(conn, gid, account_a, group_a, _class_definition(
            CLASS_A2_NAME,
            definition="回答版本排期、发布窗口和灰度发布后的观察安排。",
            include="版本排期、发布窗口与灰度观测", exclude="读书会日程与客服回访",
            aliases=["发版窗口"], terms=["排期", "灰度"], domains=["研发"],
            any_terms=["排期", "灰度", "发布窗口"], none=["书单"],
        ), "合成基线：版本排期分类")
        cls_b1 = _publish_class(conn, gid, account_a, group_b, _class_definition(
            CLASS_B1_NAME,
            definition="回答周末读书会的书单、共读进度和领读排期。",
            include="读书会书单、共读与领读安排", exclude="研发发布和客服回访",
            aliases=["共读排期"], terms=["书单", "共读"], domains=["读书"],
            any_terms=["书单", "共读", "领读"], none=["发布"],
        ), "合成基线：读书会排期分类")
        info["classes"] = {"a1": cls_a1, "a2": cls_a2, "b1": cls_b1}

        # Two published field templates and their approved baseline records.
        template_a_def = {
            "schema_version": 1,
            "name": TEMPLATE_A_NAME,
            "description": "记录发布前交接、责任人、核对状态与回滚检查项。",
            "fields": [
                {"name": "owner", "label": "负责人", "type": "text", "required": True,
                 "constraints": {"min_len": 1, "max_len": 50}},
                {"name": "release_at", "label": "发布时间", "type": "datetime", "required": True,
                 "constraints": {}},
                {"name": "verified", "label": "已核对", "type": "boolean", "required": True,
                 "constraints": {}},
                {"name": "status", "label": "状态", "type": "enum", "required": True,
                 "constraints": {"values": ["草案", "已核对", "已发布"]}},
                {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False,
                 "constraints": {"kinds": ["entity"]}},
                {"name": "checklist", "label": "检查项", "type": "list", "required": False,
                 "constraints": {"item_type": "text", "max_items": 5, "max_len": 40}},
            ],
        }
        template_b_def = {
            "schema_version": 1,
            "name": TEMPLATE_B_NAME,
            "description": "记录读书会值班人和班次。",
            "fields": [
                {"name": "owner", "label": "值班人", "type": "text", "required": True,
                 "constraints": {"min_len": 1, "max_len": 40}},
                {"name": "shift", "label": "班次", "type": "enum", "required": True,
                 "constraints": {"values": ["早班", "晚班"]}},
            ],
        }
        template_a = _publish_template(conn, gid, account_a, group_a, template_a_def, "合成基线：研发交接模板")
        template_b = _publish_template(conn, gid, account_a, group_b, template_b_def, "合成基线：周末值班模板")
        info["templates"] = {"a": template_a, "b": template_b}

        values_a = {"owner": "张三（合成）", "release_at": "2026-12-21T10:00:00+08:00",
                    "verified": True, "status": "已核对", "handover": ent["a1"],
                    "checklist": ["核对备份", "通知值班"]}
        rec_a1 = _submit_record(conn, gid, account_a, group_a, template_a, RECORD_A1_TITLE,
                              "发布前交接、负责人和回滚清单的合成基线记录。", values_a,
                              ["syn-a-msg-1"], "合成基线：第一期交接记录")
        values_a2 = {"owner": "李四（合成）", "release_at": "2026-12-22T20:00:00+08:00",
                     "verified": False, "status": "草案", "handover": ent["a3"],
                     "checklist": ["观察灰度指标"]}
        rec_a2 = _submit_record(conn, gid, account_a, group_a, template_a, RECORD_A2_TITLE,
                              "灰度发布后的观测与排期记录。", values_a2,
                              ["syn-a-msg-2"], "合成基线：灰度观测记录")
        rec_b1 = _submit_record(conn, gid, account_a, group_b, template_b, RECORD_B1_TITLE,
                              "读书会值班合成记录。", {"owner": "王五（合成）", "shift": "晚班"},
                              ["syn-b-msg-1"], "合成基线：B范围值班记录")
        info["records"] = {"a1": rec_a1, "a2": rec_a2, "b1": rec_b1}

        # Ready draft changesets, all untouched until a browser scenario uses them.
        drafts: dict[str, Any] = {}
        drafts["ready"] = _save_reorg(conn, gid, account_a, group_a, ent["a1"], ent["a2"], REORG_DRAFT_TITLES["ready"])
        drafts["f05"] = _save_reorg(conn, gid, account_a, group_a, ent["f5_keep"], ent["f5_absorb"], REORG_DRAFT_TITLES["f05"])
        drafts["conflict"] = _save_reorg(conn, gid, account_a, group_a, ent["conflict_keep"], ent["conflict_absorb"], REORG_DRAFT_TITLES["conflict"])
        drafts["race"] = _save_reorg(conn, gid, account_a, group_a, ent["race_keep"], ent["race_absorb"], REORG_DRAFT_TITLES["race"])
        drafts["duplicate"] = _save_reorg(conn, gid, account_a, group_a, ent["dup_keep"], ent["dup_absorb"], REORG_DRAFT_TITLES["duplicate"])
        drafts["scope_b"] = _save_reorg(conn, gid, account_a, group_b, ent["b1"], ent["b2"], REORG_DRAFT_TITLES["scope_b"])
        info["reorg_drafts"] = drafts

        # A real pending template proposal for the inbox/mobile baseline. It is
        # intentionally not approved by the fixture.
        pending_definition = {
            "schema_version": 1,
            "name": PENDING_TEMPLATE_NAME,
            "description": "只作为待审核状态与收件箱页面的合成基线。",
            "fields": [{"name": "note", "label": "回访备注", "type": "text", "required": True,
                        "constraints": {"min_len": 1, "max_len": 120}}],
        }
        pending_preview = field_templates.publication_preview(
            conn, resolve_scope_set(gid, account_a, group_b),
            account_scope_id=account_a, group_scope_id=group_b,
            definition=pending_definition, template_id=None, expected_head=0,
        )
        pending_submit = field_templates.submit_publish(
            conn, resolve_scope_set(gid, account_a, group_b),
            account_scope_id=account_a, group_scope_id=group_b,
            definition=pending_definition, template_id=None, expected_head=0,
            preview_token=pending_preview["preview_token"],
            rationale="合成收件箱待审基线，等待浏览器人工决定。", actor_id="fixture",
        )
        info["pending_template"] = {"proposal_id": int(pending_submit["proposal_id"]), "name": PENDING_TEMPLATE_NAME}
        info["seed_initial_marker"] = getattr(initialised, "version", None)
        conn.commit()
    finally:
        conn.close()

    # world.db.govern.db is the product's fixed worklog location next to world.db.
    # Opening it here creates the persistent work tables inside the temp root.
    with worklog.open_work(world_path, write=True):
        pass

    # Build a genuine FTS index from the synthetic world only. The builder creates
    # a text-* child; move its verified result to the root-level index.db name.
    built = text_index_builder.build(root)
    candidate = Path(built.pop("candidate"))
    _copy_sqlite(candidate, index_path)
    candidate_dir = candidate.parent
    try:
        shutil.rmtree(candidate_dir)
    except OSError:
        pass
    info["index_build"] = {k: built.get(k) for k in ("messages", "excluded", "cursor", "chunks", "vectors")}
    info["index_build"]["messages"] = int(info["index_build"].get("messages") or 0)

    with closing(db.connect(index_path, readonly=True)) as ix:
        info["index_schema_version"] = int(schema_index.applied_version(ix))
        info["index_meta"] = schema_index.meta(ix)
    with closing(db.connect(world_path, readonly=True)) as world:
        info["world_outbox_high"] = int(world.execute("SELECT COALESCE(MAX(seq),0) FROM outbox_events").fetchone()[0])
        info["world_counts"] = {
            "accounts": int(world.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]),
            "groups": int(world.execute("SELECT COUNT(*) FROM groups").fetchone()[0]),
            "objects_active": int(world.execute("SELECT COUNT(*) FROM objects WHERE status='active'").fetchone()[0]),
            "records_active": int(world.execute("SELECT COUNT(*) FROM objects WHERE object_type='record' AND status='active'").fetchone()[0]),
            "messages": int(world.execute("SELECT COUNT(*) FROM messages").fetchone()[0]),
        }
    return info


def seed_split_fixture(root: Path) -> dict[str, Any]:
    """Independent per-viewport seed for --scenario reorg-split: baseline + split source."""
    return seed_fixture(root, with_split_source=True)


class _VirtualHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        pass


class VirtualModelService:
    """Counting loopback-only provider stub with no API key and no useful model output."""

    def __init__(self):
        self.hits: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop_report: dict[str, Any] | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _record(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.hits.append({"method": self.command, "path": self.path, "bytes": len(raw)})
                body = b'{"error":{"message":"synthetic provider must not be called"}}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True

            do_GET = _record
            do_POST = _record

        self._server = _VirtualHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self._server.server_port) + "/v1"
        self.thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def stop(self) -> dict[str, Any]:
        if self._stop_report is not None:
            return dict(self._stop_report)
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        self.thread.join(timeout=2)
        self._stop_report = {"ok": not self.thread.is_alive(), "hits": len(self.hits),
                             "thread_joined": not self.thread.is_alive()}
        return dict(self._stop_report)


def seed_models_fixture(root: Path) -> dict[str, Any]:
    """Per-viewport baseline plus two keyless virtual local model services (never called)."""
    info = seed_fixture(root)
    service = VirtualModelService()
    try:
        providers = [
            {"provider": MODEL_PRIMARY_NAME, "model_id": MODEL_PRIMARY_ID, "base_url": service.url,
             "context_window": 32000, "max_output_tokens": 2048, "supports_streaming": True,
             "timeout_s": 75, "declared_capabilities": {"streaming": True, "tools": False}},
            {"provider": MODEL_BACKUP_NAME, "model_id": MODEL_BACKUP_ID, "base_url": service.url,
             "context_window": 24000, "max_output_tokens": 1536, "supports_streaming": False,
             "timeout_s": 68, "declared_capabilities": {"streaming": False, "tools": True}},
        ]
        info["model_llm"] = {"providers": providers, "failover_order": [MODEL_PRIMARY_NAME, MODEL_BACKUP_NAME]}
        info["model_service"] = service
        info["models_scenario"] = {
            "primary": MODEL_PRIMARY_NAME, "backup": MODEL_BACKUP_NAME,
            "model_ids": {MODEL_PRIMARY_NAME: MODEL_PRIMARY_ID, MODEL_BACKUP_NAME: MODEL_BACKUP_ID},
            "virtual_url": service.url,
            "declared": {"streaming": {"primary": True, "backup": False},
                         "tools": {"primary": False, "backup": True}},
        }
    except Exception:
        service.stop()
        raise
    return info


def cleanup_fixture(fixture: dict[str, Any] | None) -> dict[str, Any] | None:
    """Stop optional fixture-owned services; no-op for other browser scenarios."""
    service = fixture.get("model_service") if isinstance(fixture, dict) else None
    if service is None:
        return None
    try:
        return service.stop()
    except Exception as exc:
        return {"ok": False, "hits": -1, "errors": [type(exc).__name__ + ": " + str(exc)[:160]]}


def seed_memory_fixture(root: Path) -> dict[str, Any]:
    """Per-viewport baseline plus one pending_review memory draft produced by the real worker.

    Reuses tests/admin/test_memory_review_api.py synthetic confirmed receipt + fake model.
    The worker consumes only the one queued event and is closed before this function returns;
    no default service or additional background task is started.
    """
    import time
    sys.path.insert(0, str(ROOT / "tests" / "admin"))
    from test_memory_review_api import DummyClient, M1, M2, M1_TEXT, M2_TEXT, NOW, QUOTE, TRIGGER  # noqa: E402
    from wxbot_studio.core import events  # noqa: E402
    from wxbot_studio.core.config import Config  # noqa: E402
    from wxbot_studio.runtime import memory_drafts, memory_worker  # noqa: E402
    from wxbot_studio.search import indexer  # noqa: E402

    info = seed_fixture(root)
    acct, room = int(info["accounts"]["a"]), int(info["groups"]["a"])
    world_path, index_path = info["world_db"], info["index_db"]
    world, index = db.connect(world_path), db.connect(index_path)
    worker = None
    calls: list[str] = []
    try:
        for uid, sender, name, text, ts in (
            (M1, "wxid_alpha", "小A", M1_TEXT, NOW - 1000),
            (M2, "wxid_beta", "小B", M2_TEXT, NOW - 800),
            (TRIGGER, "wxid_alpha", "小A", "@示例助手 记住：" + M1_TEXT, NOW),
        ):
            world.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)", (uid, room, sender, name, "text", text, ts, TS))
            indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=room, ts_ms=ts, content=text)
        index.commit()
        world.execute(
            "INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,baseline_seq,baseline_key,updated_ms)"
            " VALUES(?,?,?,?,0,'baseline',?)", (room, acct, "binding-memory-fixture", "stream-memory-fixture", NOW))
        chain = {"judge": [{"provider": "svc-api", "model": "api-model", "timeout_ms": 20000}],
                 "draft": [{"provider": "svc-api", "model": "api-model", "timeout_ms": 20000}]}
        configured = memory_drafts.configure(world, acct, room, enabled=True, chains=chain, now=NOW - 5000)
        if configured.get("configured") is not True:
            raise RuntimeError("memory fixture configure failed: " + repr(configured)[:300])
        cur = world.execute(
            "INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,reason,trace_id,part_count,created_ms,updated_ms)"
            " VALUES(?,?,?,1,'confirmed','',?,1,?,?)", (acct, room, TRIGGER, "trace-memory-fixture", NOW, NOW + 1))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + TRIGGER])
        world.execute(
            "INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)"
            " VALUES(?,1,'text',?,?,'confirmed',?)", (turn_id, digest, "dk-memory-fixture", NOW + 1))
        world.commit()
        queued = memory_drafts.on_delivery_confirmed(world, turn_id, now=NOW + 2)
        world.commit()
        if queued.get("status") != "queued":
            raise RuntimeError("memory fixture queue failed: " + repr(queued)[:300])
        cfg = Config(raw={
            "app": {"name": "wxbot-memory-fixture", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": world_path, "index_db": index_path},
            "admin": {"host": "127.0.0.1", "port": 18999, "access_token": "", "allowed_origins": ["http://127.0.0.1:18999"]},
            "llm": {"providers": [{"provider": "svc-api", "model_id": "api-model", "context_window": 8192,
                                    "max_output_tokens": 2048, "timeout_s": 60, "base_url": "http://127.0.0.1:18063/v1"}]},
        }, sources=(), base_dir=root)
        worker = memory_worker.MemoryWorker(
            cfg, events.RuntimeLog(cfg), client_factory=lambda: DummyClient(calls),
            now=lambda: NOW + 100, idle_s=0.02, error_backoff_s=0.05,
            lease_ms=5000, deadline_ms=3000, reconcile_limit=5,
        )
        worker.start()
        deadline = time.monotonic() + 8.0
        drafts: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            drafts = memory_drafts.list_drafts(world, acct, room)
            if drafts:
                break
            time.sleep(0.02)
        if not (len(drafts) == 1 and drafts[0].get("status") == "pending_review"
                and int(drafts[0].get("item_count") or 0) == 2 and calls == ["screen", "curator"]):
            raise RuntimeError("memory fixture draft not ready: " + repr(drafts)[:300] + " calls=" + repr(calls))
        draft_id = str(drafts[0]["id"])
    finally:
        if worker is not None:
            worker.close()
        world.close()
        index.close()
    with worklog.open_work(world_path) as log:
        stored = log.execute("SELECT content_json FROM memory_drafts WHERE id=?", (draft_id,)).fetchone()
    if stored is None:
        raise RuntimeError("memory fixture draft disappeared from worklog")
    draft_content = json.loads(stored["content_json"])
    items = draft_content.get("items") if isinstance(draft_content, dict) else []
    if not isinstance(items, list) or len(items) != 2:
        raise RuntimeError("memory fixture draft must contain two items")
    info["memory_llm"] = {"providers": [{"provider": "svc-api", "model_id": "api-model", "context_window": 8192,
                                          "max_output_tokens": 2048, "timeout_s": 60}], "failover_order": []}
    info["memory_scenario"] = {
        "draft_id": draft_id, "draft_ids": [draft_id], "draft_status": "pending_review",
        "item_count": 2, "titles": [str(i.get("fields", {}).get("term") or "") for i in items],
        "quotes": [QUOTE, QUOTE], "source_uids": [M1, M2], "trigger_uid": TRIGGER,
        "calls": list(calls), "worker_running_after_fixture": bool(worker and worker.status().get("running")),
        "account": acct, "room": room,
    }
    return info


def records_template_v2() -> dict[str, Any]:
    """Approved v2 of the group-A record template used by --scenario records.

    Same template_id as the v1 baseline; existing records stay bound to v1 and
    become explicitly upgradeable. v2 adds required review fields and removes
    the old optional checklist field so the upgrade form shows a removed-field
    warning while old values remain untouched in the v1 binding/history.
    """
    return {
        "schema_version": 1,
        "name": TEMPLATE_A_NAME,
        "description": "记录发布前交接、责任人、核对状态与回滚检查项。",
        "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True,
             "constraints": {"min_len": 1, "max_len": 50}},
            {"name": "release_at", "label": "发布时间", "type": "datetime", "required": True,
             "constraints": {}},
            {"name": "verified", "label": "已核对", "type": "boolean", "required": True,
             "constraints": {}},
            {"name": "status", "label": "状态", "type": "enum", "required": True,
             "constraints": {"values": ["草案", "已核对", "已发布"]}},
            {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False,
             "constraints": {"kinds": ["entity"]}},
            {"name": "review_owner", "label": "复核负责人", "type": "text", "required": True,
             "constraints": {"min_len": 1, "max_len": 50}},
            {"name": "handover_next", "label": "复核交接词条", "type": "object_ref", "required": True,
             "constraints": {"kinds": ["entity"]}},
        ],
    }


def seed_records_fixture(root: Path) -> dict[str, Any]:
    """Independent per-viewport seed for the real-browser records scenario.

    Runs seed_fixture (still the baseline for --preflight), then publishes and
    approves v2 of the group-A template through the same synthetic approval
    path. Every call requires a new empty root; callers must use one root per
    viewport so writes from one viewport can never be seen by the other.
    """
    info = seed_fixture(root)
    template_a = int(info["templates"]["a"])
    gid = int(info["global_scope_id"])
    account_a = int(info["accounts"]["a"])
    group_a = int(info["groups"]["a"])
    with closing(db.connect(info["world_db"])) as conn:
        scope = resolve_scope_set(gid, account_a, group_a)
        definition = records_template_v2()
        preview = field_templates.publication_preview(
            conn, scope, account_scope_id=account_a, group_scope_id=group_a,
            definition=definition, template_id=template_a, expected_head=1,
        )
        if not isinstance(preview, dict) or not preview.get("preview_token"):
            raise RuntimeError("records scenario fixture: template v2 preview failed")
        submitted = field_templates.submit_publish(
            conn, scope, account_scope_id=account_a, group_scope_id=group_a,
            definition=definition, template_id=template_a, expected_head=1,
            preview_token=preview["preview_token"],
            rationale="合成记录表单浏览器场景：发布模板 v2（新增复核字段、移除检查项列表）",
            actor_id="fixture",
        )
        result = _approve(conn, gid, int(submitted["proposal_id"]), account_a, group_a)
        if getattr(result, "outcome", "") != "success":
            raise RuntimeError("records scenario fixture: template v2 approval failed: "
                               + repr(getattr(result, "outcome", None)))
        head_row = conn.execute(
            "SELECT head_version FROM field_templates WHERE template_id=?", (template_a,)
        ).fetchone()
        if head_row is None or int(head_row[0]) != 2:
            raise RuntimeError("records scenario fixture: template v2 is not head: " + repr(head_row))
        conn.commit()
        info["records_scenario"] = {
            "template_a_id": template_a,
            "template_a_name": TEMPLATE_A_NAME,
            "from_template_version": 1,
            "to_template_version": 2,
            "removed_field": "checklist",
            "added_text_field": "review_owner",
            "added_ref_field": "handover_next",
            "record_ids": {"a1": int(info["records"]["a1"]), "a2": int(info["records"]["a2"]),
                           "b1": int(info["records"]["b1"])},
            "record_titles": {"a1": RECORD_A1_TITLE, "a2": RECORD_A2_TITLE, "b1": RECORD_B1_TITLE},
            "entity_names": {"a1": ENTITY_A1_NAME, "a2": ENTITY_A2_NAME,
                             "a3": ENTITY_A3_NAME, "a4": ENTITY_A4_NAME},
            "group_names": {"a": GROUP_A_NAME, "b": GROUP_B_NAME},
            "scope_ids": {"account_a": account_a, "account_b": int(info["accounts"]["b"]),
                          "group_a": group_a, "group_b": int(info["groups"]["b"]),
                          "group_c": int(info["groups"]["c"])},
        }
    return info


# ── Helpers used by the browser runner to create deliberate concurrent changes ──


def _fixture_scope(info: dict[str, Any], group_key: str = "a") -> tuple[int, int, int, Any]:
    gid = int(info["global_scope_id"])
    if group_key == "b":
        account = int(info["accounts"]["a"]); group = int(info["groups"]["b"])
    elif group_key == "c":
        account = int(info["accounts"]["b"]); group = int(info["groups"]["c"])
    else:
        account = int(info["accounts"]["a"]); group = int(info["groups"]["a"])
    return gid, account, group, resolve_scope_set(gid, account, group)


def advance_reorg_draft(info: dict[str, Any], draft_key: str, new_title: str) -> dict[str, Any]:
    """Simulate another administrator saving the same draft (increments revision)."""
    gid, account, group, scope = _fixture_scope(info, "a")
    draft_id = int(info["reorg_drafts"][draft_key]["id"])
    with closing(db.connect(info["world_db"])) as conn:
        current = reorg_store.get_changeset(conn, scope, draft_id)
        plan = dict(current["plan"])
        plan["title"] = new_title
        saved = reorg_store.save_draft(
            conn, scope, plan, draft_id=draft_id, expected_revision=int(current["revision"]),
            actor_id="fixture-concurrent-admin",
        )
    return {"draft_id": draft_id, "revision": int(saved["revision"]), "title": new_title}


def force_record_update(info: dict[str, Any], record_id: int, *, new_title: str, new_owner: str) -> dict[str, Any]:
    """Apply another administrator's approved record update without involving the page."""
    gid, account, group, scope = _fixture_scope(info, "a")
    with closing(db.connect(info["world_db"])) as conn:
        current = records.describe_record(conn, int(record_id))
        version = int(current["object"]["version"])
        values = dict(current.get("values") or {})
        values["owner"] = new_owner
        fields: dict[str, Any] = {"title": new_title, "values": values}
        submitted = records.submit_update(
            conn, scope, account_scope_id=account, group_scope_id=group,
            record_id=int(record_id), expected_version=version, fields=fields,
            rationale="外部并发管理员已批准修订（浏览器冲突夹具）", actor_id="fixture-concurrent-admin",
        )
        pid = int(submitted["proposal_id"])
        result = approval.approve(conn, pid, allowed_scope_ids=[gid, account, group], actor_id="fixture-concurrent-admin")
        if getattr(result, "outcome", "") != "success":
            raise RuntimeError("concurrent record update approval failed: " + repr(getattr(result, "outcome", None)))
        after = records.describe_record(conn, int(record_id))
    return {"proposal_id": pid, "version": int(after["object"]["version"]), "title": after["record"]["title"],
            "owner": (after.get("values") or {}).get("owner")}


def public_summary(info: dict[str, Any]) -> dict[str, Any]:
    """Small JSON-safe summary; deliberately omits absolute temp paths."""
    return {
        "world_schema_version": info.get("world_schema_version"),
        "index_schema_version": info.get("index_schema_version"),
        "world_counts": info.get("world_counts"),
        "index_build": info.get("index_build"),
        "accounts": info.get("accounts"),
        "groups": info.get("groups"),
        "classes": info.get("classes"),
        "templates": info.get("templates"),
        "records": info.get("records"),
        "reorg_drafts": {k: {"id": v["id"], "title": v["title"], "revision": v["revision"]} for k, v in (info.get("reorg_drafts") or {}).items()},
        "pending_template": info.get("pending_template"),
    }


def self_check() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="rework-browser-fixture-") as tmp:
        root = Path(tmp)
        info = seed_fixture(root)
        checks: dict[str, Any] = {}
        with closing(db.connect(info["world_db"], readonly=True)) as world:
            checks["world_integrity"] = db.integrity_check(world)
            checks["world_fk_violations"] = len(db.foreign_key_violations(world))
            checks["pending_count"] = int(world.execute("SELECT COUNT(*) FROM proposals WHERE review_status='pending'").fetchone()[0])
            checks["active_records"] = int(world.execute("SELECT COUNT(*) FROM objects WHERE object_type='record' AND status='active'").fetchone()[0])
            checks["ready_reorg_drafts"] = int(world.execute("SELECT COUNT(*) FROM reorg_changesets WHERE status='draft'").fetchone()[0])
        with closing(db.connect(info["index_db"], readonly=True)) as ix:
            checks["index_integrity"] = db.integrity_check(ix)
            checks["index_fk_violations"] = len(db.foreign_key_violations(ix))
            meta = schema_index.meta(ix)
            checks["index_synced_seq"] = meta.get("synced_seq")
            checks["index_schema_version"] = meta.get("schema_version")
        checks["files"] = {name: Path(info[key]).is_file() for name, key in (
            ("world.db", "world_db"), ("index.db", "index_db"), ("world.db.govern.db", "worklog_db"))}
        checks["root_children"] = sorted(p.name for p in root.iterdir())
        checks["world_schema_version"] = info["world_schema_version"]
        checks["world_outbox_high"] = info["world_outbox_high"]
        checks["ok"] = (
            checks["world_integrity"] == "ok" and checks["index_integrity"] == "ok"
            and checks["world_fk_violations"] == 0 and checks["index_fk_violations"] == 0
            and checks["active_records"] == 3 and checks["ready_reorg_drafts"] == 6
            and checks["pending_count"] == 1
            and checks["index_synced_seq"] == str(info["world_outbox_high"])
            and all(checks["files"].values())
        )
        return {"ok": checks["ok"], "checks": checks, "fixture": public_summary(info)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fixture-only self-check; never starts a browser or server.")
    parser.parse_args(argv)
    result = self_check()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
