"""curator.reorg_tools · 受限的重组草案工具适配器。

只接受服务端已核范围、手工运行中的 run_id、已读对象版本映射。
模型只能提出一个同群同类 entity 合并草案，字段/来源/别名/关系去向受限；
只保存 draft，不送审、不批准、不直接改正式对象，也不新建表。
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

from ..ontology import reorganization as rz
from ..ontology import repo
from . import manifest, reorg_trial, reorganization_store as store

TOOL_NAME = "propose_reorganization"
TOOL_NAMES = (TOOL_NAME,)
TOOL_SPECS = (
    {
        "name": TOOL_NAME,
        "description": (
            "提出一个同账号/群内的 entity 合并工作稿：只保存 draft 并做隔离同题试查，"
            "不送审、不批准、不改正式对象。合并对象版本由服务端读取映射校验；"
            "字段/来源/别名/关系去向只能用受限选项。"
        ),
        "parameters": (
            {"name": "title", "type": "string", "required": True},
            {"name": "rationale", "type": "string", "required": True},
            {"name": "merge", "type": "object", "required": True},
            {"name": "destinations", "type": "object", "required": True},
            {"name": "questions", "type": "array", "required": False},
        ),
    },
)

MAX_TITLE = rz.MAX_TITLE
MAX_RATIONALE = rz.MAX_RATIONALE
TOOL_QUESTIONS = reorg_trial.MAX_QUESTIONS
TOOL_QUESTION_CHARS = reorg_trial.MAX_QUESTION_CHARS
MAX_DESTINATION_ITEMS = 64


class _ToolError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _ok(data: Mapping[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": dict(data)}


def _err(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}

_FIELD_CHOICES = ("retain", "absorb")
_DEST_CHOICES = ("retain", "absorb", "dedupe")
_SOURCE_ENGINE = {"retain": "keep_target", "absorb": "keep_source", "dedupe": "dedupe"}
_ALIAS_ENGINE = {"retain": "move", "absorb": "keep", "dedupe": "dedupe"}
_LINK_ENGINE = {"retain": "redirect", "absorb": "keep", "dedupe": "dedupe"}


def _parse_destinations(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise _ToolError("invalid_arguments", "destinations 必须是受限去向对象。")
    _only_keys(raw, {"fields", "sources", "aliases", "links"}, "destinations")
    fields_raw = raw.get("fields")
    if fields_raw is None:
        fields_raw = {}
    if not isinstance(fields_raw, Mapping) or len(fields_raw) > MAX_DESTINATION_ITEMS:
        raise _ToolError("invalid_arguments", "destinations.fields 必须是有界字段去向映射。")
    fields: dict[str, str] = {}
    for name, choice in fields_raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise _ToolError("invalid_arguments", "destinations.fields 含非法字段名。")
        fields[name] = _choice(choice, _FIELD_CHOICES, "destinations.fields." + name)

    sources: list[dict[str, Any]] = []
    seen_sources: set[tuple[str, str]] = set()
    for item in _list_items(raw.get("sources"), "destinations.sources", MAX_DESTINATION_ITEMS):
        if not isinstance(item, Mapping):
            raise _ToolError("invalid_arguments", "destinations.sources 每一项必须是对象。")
        _only_keys(item, {"msg_uid", "source_role", "to"}, "destinations.sources[]")
        uid = item.get("msg_uid")
        if (not isinstance(uid, str) or not 1 <= len(uid.strip()) <= 200
                or any(ord(ch) < 32 for ch in uid)):
            raise _ToolError("invalid_arguments", "来源去向缺少有效来源引用。")
        uid = uid.strip()
        role = item.get("source_role", "evidence")
        if not isinstance(role, str) or role not in rz.SOURCE_ROLES:
            raise _ToolError("invalid_arguments", "来源去向的 source_role 无效。")
        to = _choice(item.get("to"), _DEST_CHOICES, "destinations.sources[].to")
        key = (uid, role)
        if key in seen_sources:
            raise _ToolError("invalid_arguments", "来源去向重复指定同一来源。")
        seen_sources.add(key)
        sources.append({"msg_uid": uid, "source_role": role, "to": to})

    aliases: list[dict[str, Any]] = []
    seen_aliases: set[int] = set()
    for item in _list_items(raw.get("aliases"), "destinations.aliases", MAX_DESTINATION_ITEMS):
        if not isinstance(item, Mapping):
            raise _ToolError("invalid_arguments", "destinations.aliases 每一项必须是对象。")
        _only_keys(item, {"alias_id", "to"}, "destinations.aliases[]")
        alias_id = _int_arg(item.get("alias_id"), "alias_id")
        to = _choice(item.get("to"), _DEST_CHOICES, "destinations.aliases[].to")
        if alias_id in seen_aliases:
            raise _ToolError("invalid_arguments", "别名去向重复指定同一别名。")
        seen_aliases.add(alias_id)
        aliases.append({"alias_id": alias_id, "to": to})

    links: list[dict[str, Any]] = []
    seen_links: set[int] = set()
    for item in _list_items(raw.get("links"), "destinations.links", MAX_DESTINATION_ITEMS):
        if not isinstance(item, Mapping):
            raise _ToolError("invalid_arguments", "destinations.links 每一项必须是对象。")
        _only_keys(item, {"link_id", "to"}, "destinations.links[]")
        link_id = _int_arg(item.get("link_id"), "link_id")
        to = _choice(item.get("to"), _DEST_CHOICES, "destinations.links[].to")
        if link_id in seen_links:
            raise _ToolError("invalid_arguments", "关系去向重复指定同一关系。")
        seen_links.add(link_id)
        links.append({"link_id": link_id, "to": to})

    return {"fields": fields, "sources": sources, "aliases": aliases, "links": links}


def _parse_arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise _ToolError("invalid_arguments", "arguments 必须是受限参数对象。")
    args = dict(arguments)
    _only_keys(args, {"title", "rationale", "merge", "destinations", "questions"}, "arguments")
    title = _clean_text(args.get("title"), "title", MAX_TITLE, required=True)
    rationale = _clean_text(args.get("rationale"), "rationale", MAX_RATIONALE, required=True)
    merge = args.get("merge")
    if not isinstance(merge, Mapping):
        raise _ToolError("invalid_arguments", "merge 必须只给保留与并入对象编号。")
    _only_keys(merge, {"retain", "absorb"}, "merge")
    retain = _int_arg(merge.get("retain"), "merge.retain")
    absorb = _int_arg(merge.get("absorb"), "merge.absorb")
    if retain == absorb:
        raise _ToolError("invalid_arguments", "保留和并入不能是同一对象。")
    if "destinations" not in args:
        raise _ToolError("invalid_arguments", "需要受限的 destinations 去向。")
    destinations = _parse_destinations(args.get("destinations"))
    raw_questions = args.get("questions")
    if raw_questions is None:
        raw_questions = []
    try:
        questions = reorg_trial.normalize_questions(raw_questions)
    except reorg_trial.TrialInputError:
        raise _ToolError("invalid_arguments", "questions 必须是受限的不重复问题数组。") from None
    return {"title": title, "rationale": rationale, "retain": retain, "absorb": absorb,
            "destinations": destinations, "questions": questions}

def _build_plan(parsed: Mapping[str, Any], acct: int, group: int,
                object_versions: Mapping[int, int]) -> dict[str, Any]:
    retain = int(parsed["retain"])
    absorb = int(parsed["absorb"])
    dest = parsed["destinations"]
    field_resolutions: list[dict[str, Any]] = []
    for name, to in dest["fields"].items():
        if to == "retain":
            field_resolutions.append({"field": name, "strategy": "retain"})
        else:
            field_resolutions.append({"field": name, "strategy": "choose",
                                      "source_object_id": absorb})
    source_resolutions = [
        {"msg_uid": item["msg_uid"], "source_role": item["source_role"],
         "strategy": _SOURCE_ENGINE[item["to"]]}
        for item in dest["sources"]
    ]
    alias_resolutions = [
        {"alias_id": item["alias_id"], "action": _ALIAS_ENGINE[item["to"]]}
        for item in dest["aliases"]
    ]
    link_resolutions = [
        {"link_id": item["link_id"], "action": _LINK_ENGINE[item["to"]]}
        for item in dest["links"]
    ]
    return {
        "schema_version": 1,
        "action_type": "apply_reorganization",
        "account_scope_id": int(acct),
        "group_scope_id": int(group),
        "title": parsed["title"],
        "rationale": parsed["rationale"],
        "operations": [{
            "op_id": "merge-1",
            "type": "merge",
            "retain": {"object_id": retain, "expected_version": int(object_versions[retain])},
            "absorb": [{"object_id": absorb, "expected_version": int(object_versions[absorb])}],
            "field_resolutions": field_resolutions,
            "source_resolutions": source_resolutions,
            "alias_resolutions": alias_resolutions,
            "link_resolutions": link_resolutions,
            "redirect": True,
        }],
    }


def _scope_values(scope_set: Any) -> tuple[int, int, int]:
    if scope_set is None:
        raise _ToolError("scope_denied", "调用方未绑定账号与群范围。")
    try:
        acct = scope_set.account_scope_id
        group = scope_set.group_scope_id
        gid = scope_set.global_scope_id
        readable = set(scope_set.readable_ids())
    except Exception:
        raise _ToolError("scope_denied", "调用方范围无法核对。") from None
    if (type(acct) is not int or type(group) is not int or type(gid) is not int
            or acct < 1 or group < 1 or gid < 1 or readable != {acct, group, gid}):
        raise _ToolError("scope_denied", "调用方范围无法核对。")
    return int(acct), int(group), int(gid)


def _authorize(conn, scope_set: Any) -> tuple[int, int, int]:
    acct, group, gid = _scope_values(scope_set)
    try:
        resolved = manifest.authorize(conn, acct, group)
    except manifest.Problem:
        raise _ToolError("scope_denied", "当前账号与群的授权已失效。") from None
    if resolved != scope_set:
        raise _ToolError("scope_denied", "当前账号与群的授权已变化，请重新核对。")
    return acct, group, gid


def _validate_run(conn, group: int, run_id: Any) -> str:
    if not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 500:
        raise _ToolError("run_denied", "仅允许本群手工运行中的治理任务提出重组工作稿。")
    row = conn.execute(
        "SELECT trigger,status,scope_id FROM curator_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if (row is None or row["trigger"] != "manual" or row["status"] != "running"
            or int(row["scope_id"]) != int(group)):
        raise _ToolError("run_denied", "仅允许本群手工运行中的治理任务提出重组工作稿。")
    return run_id


def _assert_recheck(recheck: Any) -> None:
    if not callable(recheck):
        raise _ToolError("recheck_denied", "缺少有效的服务端重验回调。")
    try:
        verdict = recheck()
    except Exception:
        raise _ToolError("recheck_denied", "当前任务或授权重验未通过。") from None
    if verdict is not True:
        raise _ToolError("recheck_denied", "当前任务或授权重验未通过。")


def _validate_version_map(object_versions: Any) -> Mapping[int, int]:
    if not isinstance(object_versions, Mapping):
        raise _ToolError("invalid_arguments", "object_versions 必须是服务端已读版本映射。")
    for oid, version in object_versions.items():
        if type(oid) is not int or oid < 1 or type(version) is not int or version < 1:
            raise _ToolError("invalid_arguments", "object_versions 必须是对象编号到正整数版本的映射。")
    return object_versions


def _validate_targets(conn, acct: int, group: int, object_versions: Mapping[int, int],
                      retain: int, absorb: int) -> None:
    for oid in (retain, absorb):
        if oid not in object_versions:
            raise _ToolError("object_unread", "合并对象必须先由服务端读取当前版本。")
        row = conn.execute(
            "SELECT object_type,scope_id,status,version FROM objects WHERE id=?", (oid,)
        ).fetchone()
        if row is None:
            raise _ToolError("object_denied", "仅允许合并本群有效 entity 对象。")
        if row["object_type"] != "entity" or int(row["scope_id"]) != int(group):
            raise _ToolError("object_denied", "仅允许合并本群有效 entity 对象。")
        if row["status"] != "active":
            raise _ToolError("object_denied", "仅允许合并本群有效 entity 对象。")
        if int(row["version"]) != int(object_versions[oid]):
            raise _ToolError("version_conflict", "合并对象版本已变化，请重新读取后再提出工作稿。")

_SAFE_SUMMARY_KEYS = (
    "operations", "objects", "objects_created", "objects_updated", "objects_archived",
    "objects_restored", "fields_resolved", "field_conflicts_unresolved", "sources_moved",
    "sources_deduped", "sources_conflict_unresolved", "aliases", "links", "hierarchy",
    "redirects", "provenance_ranges", "classification_refs_needing_review", "blocking_conflicts",
)
_SAFE_TRIAL_SUMMARY_KEYS = ("scored", "improved", "regressed", "mixed", "unchanged")
_KNOWN_TRIAL_STATUSES = frozenset({
    "benefited", "mixed", "regressed", "no_benefit", "not_scored", "failed"
})


def _safe_summary(preview: Mapping[str, Any]) -> dict[str, int]:
    raw = preview.get("summary") if isinstance(preview, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for key in _SAFE_SUMMARY_KEYS:
        value = raw.get(key)
        if type(value) is int and value >= 0:
            out[key] = int(value)
    return out


def _safe_trial_summary(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, int] = {}
    for key in _SAFE_TRIAL_SUMMARY_KEYS:
        value = raw.get(key)
        out[key] = int(value) if type(value) is int and value >= 0 else 0
    return out


def _safe_trial(preview: Mapping[str, Any]) -> dict[str, Any]:
    raw = preview.get("trial") if isinstance(preview, Mapping) else None
    item = raw if isinstance(raw, Mapping) else {}
    raw_status = item.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status in _KNOWN_TRIAL_STATUSES else "unknown"
    passed_raw = item.get("passed")
    passed = passed_raw if type(passed_raw) is bool else None
    questions = item.get("questions")
    question_count = len(questions) if isinstance(questions, list) and len(questions) <= TOOL_QUESTIONS else 0
    if status == "unknown":
        reason_code = "unknown_trial_status"
        summary = None
    else:
        raw_code = item.get("reason_code")
        reason_code = (raw_code if isinstance(raw_code, str)
                       and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", raw_code) else None)
        summary = _safe_trial_summary(item.get("summary"))
    return {
        "status": status,
        "executed": item.get("executed") is True,
        "passed": passed,
        "reason_code": reason_code,
        "summary": summary,
        "question_count": question_count,
    }


def _load_preview(row: Any) -> dict[str, Any]:
    try:
        value = json.loads(row["preview_json"])
    except (TypeError, ValueError, KeyError):
        return {}
    return value if isinstance(value, dict) else {}


def _safe_draft_output(row: Any, preview: Mapping[str, Any], *, created: bool) -> dict[str, Any]:
    notice = ("已保存为重组工作稿，尚未送审、未批准，也未改正式对象；请由管理员核对预览与试查。"
              if created else "已复用本运行中任务相同计划与问题的现有工作稿，未重复保存。")
    return _ok({
        "draft_id": int(row["id"]),
        "created": bool(created),
        "status": "draft",
        "revision": int(row["revision"]),
        "summary": _safe_summary(preview),
        "trial": _safe_trial(preview),
        "notice": notice,
    })


def _deny_destination(message: str):
    raise _ToolError("destination_denied", message)


def _validate_link_peer(conn, acct: int, group: int, object_versions: Mapping[int, int], oid: int) -> None:
    if oid not in object_versions:
        _deny_destination("关系去向对端不在本任务已核可见对象内。")
    row = conn.execute(
        "SELECT object_type,scope_id,status,version FROM objects WHERE id=?", (int(oid),)
    ).fetchone()
    if row is None or int(row["scope_id"]) != int(group) or row["status"] != "active":
        _deny_destination("关系去向对端必须是本任务明确可见的同群有效对象。")
    if int(row["version"]) != int(object_versions[oid]):
        raise _ToolError("version_conflict", "关系去向对端的版本已变化，请重新核对。")
    kind = str(row["object_type"])
    if kind == "record":
        found = conn.execute(
            "SELECT ft.account_scope_id,ft.group_scope_id,r.template_id,r.template_version "
            "FROM records r JOIN field_templates ft ON ft.template_id=r.template_id "
            "WHERE r.object_id=? AND r.scope_id=?", (int(oid), int(group)),
        ).fetchone()
        if (found is None or int(found["account_scope_id"]) != int(acct)
                or int(found["group_scope_id"]) != int(group)):
            _deny_destination("关联记录的字段模板不属于当前账号与群，不能带出该关系。")
        version = conn.execute(
            "SELECT 1 FROM field_template_versions WHERE template_id=? AND version=?",
            (int(found["template_id"]), int(found["template_version"])),
        ).fetchone()
        if version is None:
            _deny_destination("关联记录的字段模板版本未核实，不能带出该关系。")
    elif kind == "chapter":
        parent = conn.execute(
            "SELECT 1 FROM chapters c "
            "JOIN objects w ON w.id=c.work_object_id "
            "JOIN works wk ON wk.object_id=w.id AND wk.scope_id=w.scope_id "
            "WHERE c.object_id=? AND c.scope_id=? AND w.object_type='work' "
            "AND w.scope_id=? AND w.status='active'",
            (int(oid), int(group), int(group)),
        ).fetchone()
        if parent is None:
            _deny_destination("关联章节的父作品无效或不在本群，不能带出该关系。")
    elif kind == "work":
        if conn.execute("SELECT 1 FROM works WHERE object_id=? AND scope_id=?",
                        (int(oid), int(group))).fetchone() is None:
            _deny_destination("关联作品记录不完整，不能带出该关系。")


def _validate_destinations(conn, acct: int, group: int, object_versions: Mapping[int, int],
                           retain: int, absorb: int, destinations: Mapping[str, Any]) -> None:
    for item in destinations["sources"]:
        row = conn.execute(
            "SELECT 1 FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid "
            "WHERE os.object_id=? AND os.msg_uid=? AND os.source_role=? AND m.group_scope_id=?",
            (int(absorb), item["msg_uid"], item["source_role"], int(group)),
        ).fetchone()
        if row is None:
            _deny_destination("来源去向必须属于被并入对象，且来自本群已核原消息。")
    for item in destinations["aliases"]:
        row = conn.execute(
            "SELECT target_object_id,scope_id FROM aliases WHERE id=?", (item["alias_id"],)
        ).fetchone()
        if (row is None or int(row["target_object_id"]) != int(absorb)
                or int(row["scope_id"]) != int(group)):
            _deny_destination("别名去向必须属于被并入对象且位于本群范围。")
    for item in destinations["links"]:
        row = conn.execute(
            "SELECT src_object_id,dst_object_id FROM links WHERE id=?", (item["link_id"],)
        ).fetchone()
        if row is None:
            _deny_destination("关系去向不存在或未经核实。")
        src, dst = int(row["src_object_id"]), int(row["dst_object_id"])
        if int(absorb) not in (src, dst):
            _deny_destination("关系去向必须涉及被并入对象。")
        other = dst if src == int(absorb) else src
        if other == int(absorb):
            _deny_destination("关系去向未指向明确可核的对端。")
        _validate_link_peer(conn, acct, group, object_versions, other)


def _existing_rows(conn, acct: int, group: int, run_id: str, plan_digest: str):
    return conn.execute(
        "SELECT id,status,revision,plan_digest,base_state_digest,preview_json "
        "FROM reorg_changesets "
        "WHERE created_by=? AND account_scope_id=? AND group_scope_id=? "
        "AND action_type='apply_reorganization' AND plan_digest=? "
        "ORDER BY id DESC",
        (run_id, int(acct), int(group), plan_digest),
    ).fetchall()


def _existing_decision(rows, questions: list[str], current_state_digest: str):
    active = False
    for row in rows:
        if row["status"] != "draft":
            continue
        active = True
        preview = _load_preview(row)
        trial = preview.get("trial")
        stored = trial.get("questions") if isinstance(trial, Mapping) else None
        if not isinstance(stored, list):
            raise _ToolError("draft_state_invalid", "同一任务已有无法核对的同计划工作稿，请先核对现有记录。")
        if stored == questions:
            if (row["base_state_digest"] != current_state_digest
                    or preview.get("plan_digest") != row["plan_digest"]):
                raise _ToolError("draft_stale", "同一任务同计划的现有工作稿预览基线已变化，未重复保存，请核对现有草稿。")
            return "reuse", row, preview
    if active:
        raise _ToolError("questions_conflict", "同一运行中任务已为相同重组计划保存了不同问题的草稿；请先核对现有工作稿，不重复保存。")
    if rows:
        raise _ToolError("draft_consumed", "同一运行中任务相同重组计划的工作稿已经提交、放弃或不可再复用；请核对现有记录，不重复保存。")
    return "new", None, None


def call_tool(conn, arguments, *, scope_set, run_id, object_versions, index, recheck) -> dict[str, Any]:
    """受限 propose_reorganization 适配器入口；只返回 draft 标识，不送审/批准。"""
    try:
        parsed = _parse_arguments(arguments)
        acct, group, gid = _authorize(conn, scope_set)
        bound_run_id = _validate_run(conn, group, run_id)
        _assert_recheck(recheck)
        versions = _validate_version_map(object_versions)
        _validate_targets(conn, acct, group, versions, parsed["retain"], parsed["absorb"])
        _validate_destinations(conn, acct, group, versions, parsed["retain"], parsed["absorb"], parsed["destinations"])
        plan = _build_plan(parsed, acct, group, versions)
        if conn.in_transaction:
            raise _ToolError("transaction_open", "试查必须在写事务外执行。")

        def trial_hook(normalized, core):
            return reorg_trial.run_trial(
                conn, index, scope_set, normalized, questions=parsed["questions"]
            )

        preview = rz.preview(conn, scope_set, plan, trial=trial_hook)
        if preview.get("ready") is not True:
            raise _ToolError("preview_not_ready", "重组预览仍有未解决冲突，未保存工作稿。")
        plan_digest = preview["plan_digest"]
        cached_trial = copy.deepcopy(preview["trial"])

        def cached_trial_hook(normalized, core):
            return copy.deepcopy(cached_trial)

        def locked_checks():
            _assert_recheck(recheck)
            acct_now, group_now, _gid = _authorize(conn, scope_set)
            bound_now = _validate_run(conn, group_now, run_id)
            versions_now = _validate_version_map(object_versions)
            _validate_targets(conn, acct_now, group_now, versions_now, parsed["retain"], parsed["absorb"])
            _validate_destinations(conn, acct_now, group_now, versions_now,
                                   parsed["retain"], parsed["absorb"], parsed["destinations"])
            return acct_now, group_now, bound_now

        with repo.transaction(conn):
            acct_now, group_now, bound_now = locked_checks()
            core = rz.preview(conn, scope_set, preview["plan"])
            if (core.get("ready") is not True
                    or core.get("plan_digest") != preview["plan_digest"]
                    or core.get("state_digest") != preview["state_digest"]
                    or core.get("preview_digest") != preview["preview_digest"]):
                raise _ToolError("preview_stale", "预演后知识范围、版本或状态已变化，未保存工作稿。")
            rows = _existing_rows(conn, acct_now, group_now, bound_now, preview["plan_digest"])
            decision, row, old_preview = _existing_decision(rows, parsed["questions"], core["state_digest"])
            if decision == "reuse":
                locked_checks()
                return _safe_draft_output(row, old_preview, created=False)
            saved = store.save_draft(
                conn, scope_set, preview["plan"], actor_id=bound_now, trial=cached_trial_hook
            )
            saved_preview = saved.get("preview")
            if (not isinstance(saved_preview, Mapping)
                    or saved.get("plan_digest") != preview["plan_digest"]
                    or saved_preview.get("state_digest") != core["state_digest"]
                    or saved_preview.get("preview_digest") != preview["preview_digest"]):
                raise _ToolError("preview_stale", "保存前复核未通过，未保留工作稿。")
            saved_row = conn.execute(
                "SELECT id,revision,status,created_by,plan_digest,base_state_digest,preview_json "
                "FROM reorg_changesets WHERE id=?", (saved["draft_id"],),
            ).fetchone()
            if (saved_row is None or saved_row["status"] != "draft"
                    or saved_row["created_by"] != bound_run_id
                    or saved_row["plan_digest"] != preview["plan_digest"]):
                raise _ToolError("save_failed", "重组工作稿未能保存，请稍后重试。")
            locked_checks()
            return _safe_draft_output(saved_row, saved_preview, created=True)
    except _ToolError as exc:
        return _err(exc.code, exc.message)
    except rz.ReorgError as exc:
        code = str(getattr(exc, "code", "invalid_arguments"))
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            code = "invalid_arguments"
        safe_messages = {
            "invalid_plan": "重组工作稿参数或去向不符合受限格式。",
            "invalid_field": "字段去向不属于该对象的可合并字段。",
            "invalid_resolution": "来源、别名或关系去向与对象不匹配。",
            "merge_type_mismatch": "仅允许同群同类 entity 合并。",
            "member_identity_not_allowed": "不允许以重组工具推定或合并成员身份。",
            "scope_denied": "当前账号或群范围无权执行该重组。",
            "unsupported_object_type": "仅允许本群有效 entity 对象。",
        }
        return _err(code, safe_messages.get(code, "重组预览或保存未通过核对。"))
    except reorg_trial.TrialInputError:
        return _err("invalid_arguments", "试查问题不符合受限要求。")
    except (ValueError, TypeError, KeyError):
        return _err("invalid_arguments", "重组工作稿参数无效。")
    except sqlite3.Error:
        return _err("save_failed", "重组工作稿未能保存，请稍后重试。")
    except Exception:
        return _err("tool_failed", "重组工作稿未完成，请稍后重试。")


__all__ = ["TOOL_NAME", "TOOL_NAMES", "TOOL_SPECS", "call_tool"]

def _clean_text(value: Any, name: str, limit: int, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise _ToolError("invalid_arguments", name + " 必须是文本。")
    text = value.strip()
    if required and not text:
        raise _ToolError("invalid_arguments", name + " 不能为空。")
    if len(text) > limit:
        raise _ToolError("invalid_arguments", name + " 超过长度上限。")
    if "\x00" in text or any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise _ToolError("invalid_arguments", name + " 含不可打印控制字符。")
    return text


def _int_arg(value: Any, name: str) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise _ToolError("invalid_arguments", name + " 必须是正整数对象编号。")
    return int(value)


def _only_keys(value: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(str(key) for key in set(value) - allowed)
    if unknown:
        raise _ToolError("invalid_arguments", name + " 含不允许的参数。")


def _choice(value: Any, allowed: tuple[str, ...], name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _ToolError("invalid_arguments", name + " 的受限去向无效。")
    return value


def _list_items(value: Any, name: str, limit: int) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > limit:
        raise _ToolError("invalid_arguments", name + " 必须是有界数组。")
    return list(value)
