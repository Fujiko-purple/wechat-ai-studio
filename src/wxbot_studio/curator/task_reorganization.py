"""Read-only reorganization candidates for persistent governance tasks.

Preparing/revalidating a candidate never creates a world draft or a proposal.
Only the explicit administrator handoff calls ``save_candidate``; the existing
workspace remains authoritative after that handoff.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import urlencode

from ..ontology import repo, reorganization as rz
from ..storage import db
from . import manifest, reorg_trial, reorganization_store as store

SCHEMA_VERSION = 1
MAX_REFERENCES = 128
_TRIAL_FIELDS = ("status", "executed", "passed", "reason", "reason_code", "method",
                 "questions", "target_object_ids", "summary", "cases", "before", "after")
_TRIAL_CASE_FIELDS = ("question", "change", "before_object_ids", "after_object_ids",
                      "target_before", "target_after", "gained_targets", "lost_targets")


def _trial_view(trial):
    """Persist semantic trial facts, never per-attempt timing or transient metadata."""
    result = {key: copy.deepcopy(trial.get(key)) for key in _TRIAL_FIELDS}
    result["summary"] = {key: (trial.get("summary") or {}).get(key)
                         for key in ("scored", "improved", "regressed", "mixed", "unchanged")}
    result["cases"] = [{key: copy.deepcopy(case.get(key)) for key in _TRIAL_CASE_FIELDS}
                       for case in trial.get("cases", [])]
    return result


def _trial_semantics(trial):
    result = _trial_view(trial)
    return {key: result[key] for key in ("status", "executed", "passed", "reason_code",
            "questions", "target_object_ids", "summary", "cases")}


def _current_trial(world, index, scope, plan, questions):
    """Re-run the real controlled query, including when a human write transaction owns world.

    SQLite backup cannot read its own uncommitted transaction. A serialized
    snapshot contains that exact connection's pages, including pending writes;
    reopen it in a disposable directory before using the existing trial runner.
    Never substitute a separate authority connection that could miss those writes.
    """
    # FTS can retain transaction-local pending terms outside serialized pages.
    # Refuse an open index transaction using the trial runner's existing guard.
    if not questions or world is None or index is None or index.in_transaction or not world.in_transaction:
        return _trial_view(reorg_trial.run_trial(world, index, scope, plan, questions=questions))
    try:
        with tempfile.TemporaryDirectory(prefix="task-reorg-recheck-") as td:
            path = Path(td) / "world.db"
            path.write_bytes(world.serialize())
            with closing(db.connect(path)) as snapshot:
                return _trial_view(reorg_trial.run_trial(snapshot, index, scope, plan, questions=questions))
    except (sqlite3.Error, OSError, ValueError, AttributeError, MemoryError):
        return _trial_view(reorg_trial.failed(reason_code="trial_snapshot_unavailable",
            reason="无法建立当前事务的完整试查快照，请重新准备工作稿。", questions=questions))


class CandidateError(ValueError):
    def __init__(self, message, *, code="candidate_invalid", status=409):
        self.code, self.status = code, status
        super().__init__(message)


def _guard(world, scope, recheck):
    if manifest.authorize(world, scope.account_scope_id, scope.group_scope_id) != scope:
        raise CandidateError("任务范围已变化，请重新核对。", code="scope_denied", status=403)
    if recheck is not None and recheck() is not True:
        raise CandidateError("任务授权已失效。", code="scope_denied", status=403)


def _versions(value):
    if not isinstance(value, Mapping) or len(value) > MAX_REFERENCES:
        raise CandidateError("缺少有界的已读对象版本。", code="object_unread")
    result = {}
    for raw, version in value.items():
        oid = int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() else raw
        if type(oid) is not int or oid <= 0 or type(version) is not int or version <= 0:
            raise CandidateError("已读对象版本无效。", code="object_unread")
        result[oid] = version
    return result


def _record_references(world, fields, account, group, templates):
    """Interpret reference fields by the actual template, never by guessed key names."""
    tid, version = fields.get("template_id"), fields.get("template_version")
    head = world.execute("SELECT * FROM field_templates WHERE template_id=?", (tid,)).fetchone()
    row = world.execute("SELECT * FROM field_template_versions WHERE template_id=? AND version=?",
                        (tid, version)).fetchone()
    if (head is None or row is None or head["account_scope_id"] != account
            or head["group_scope_id"] != group):
        raise CandidateError("记录模板不属于当前任务范围。", code="template_denied")
    templates[f"{tid}:{version}"] = rz.digest([dict(head), dict(row)])
    definition = json.loads(row["definition_json"])
    values = fields.get("values_json", "{}")
    values = json.loads(values) if isinstance(values, str) else values
    if not isinstance(values, Mapping):
        raise CandidateError("记录字段不完整。")
    refs = set()
    for spec in definition["fields"]:
        raw = values.get(spec["name"])
        if spec["type"] == "object_ref":
            items = [raw]
        elif spec["type"] == "list" and spec["constraints"].get("item_type") == "object_ref":
            items = raw or []
        else:
            continue
        for item in items:
            oid = item.get("object_id") if isinstance(item, Mapping) else item
            if oid is not None:
                if type(oid) is not int or oid <= 0:
                    raise CandidateError("记录引用无效。")
                refs.add(oid)
    return refs


def _bind(world, scope, plan, observed, allowed_source_uids):
    account, group = scope.account_scope_id, scope.group_scope_id
    required = rz._referenced_existing_ids(plan)
    targets = set()
    explicit_versions = {}
    templates = {}
    new_sources = set()
    for op in plan["operations"]:
        refs = [op["retain"], *op["absorb"]] if op["type"] == "merge" else [op["source"]]
        for ref in refs:
            if "object_id" in ref:
                targets.add(ref["object_id"])
                explicit_versions[ref["object_id"]] = ref["expected_version"]
        if op["type"] == "split":
            for part in op["parts"]:
                new_sources.update(r["msg_uid"] for r in part.get("source_refs", []))
                if part["object_type"] == "record":
                    required.update(_record_references(world, part["fields"], account, group, templates))
    existing_sources = set()
    snapshots = {}
    # Bind all explicit objects before reading attached references. The bounded
    # frontier prevents indirectly traversing a knowledge graph from one item.
    for oid in sorted(required):
        if oid not in observed:
            raise CandidateError("重组及去向对象须先在本任务完整读取。", code="object_unread")
        obj = repo.get_object(world, oid, allow_archived=True)
        if (not obj or obj["scope_id"] not in scope.readable_ids() or obj["status"] != "active"):
            raise CandidateError("重组对象已失效或超出范围。", code="object_denied")
        if obj["version"] != observed[oid] or explicit_versions.get(oid, observed[oid]) != observed[oid]:
            raise CandidateError("对象版本已变化，请重新读取。", code="version_conflict")
        if oid in targets and (obj["scope_id"] != group or obj["object_type"] == "member"):
            raise CandidateError("不能跨群重组或改变成员身份。", code="object_denied")
        snapshots[oid] = obj
        existing_sources.update(r[0] for r in world.execute(
            "SELECT msg_uid FROM object_sources WHERE object_id=?", (oid,)))
    # Existing record reference fields, including administrator-proposed new
    # scalar JSON values, still require exact task-observed target versions.
    extras = set()
    for oid, obj in snapshots.items():
        if obj["object_type"] == "record":
            extras.update(_record_references(world, obj, account, group, templates))
        for field in ("work_object_id", "author_object_id"):
            if obj.get(field):
                extras.add(obj[field])
        if oid in targets:
            # Relations and existing children are part of the operation's actual
            # write frontier, even if omitted from the model's JSON choices.
            for row in world.execute("SELECT src_object_id,dst_object_id FROM links WHERE src_object_id=? OR dst_object_id=?", (oid, oid)):
                extras.update(row)
            if obj["object_type"] == "work":
                extras.update(r[0] for r in world.execute("SELECT object_id FROM chapters WHERE work_object_id=?", (oid,)))
    for op in plan["operations"]:
        target = op["retain"] if op["type"] == "merge" else op["source"]
        obj = snapshots.get(target.get("object_id"))
        replacements = ({r["field"]: r["value"] for r in op.get("field_resolutions", []) if r["strategy"] == "value"}
                        if op["type"] == "merge" else (op.get("source_fields") or {}))
        for field in ("work_object_id", "author_object_id"):
            value = replacements.get(field)
            if isinstance(value, Mapping):
                value = value.get("object_id")
            if type(value) is int and value > 0:
                extras.add(value)
        if obj and obj["object_type"] == "record":
            fields = dict(obj)
            if op["type"] == "merge":
                for resolution in op["field_resolutions"]:
                    if resolution["strategy"] == "value":
                        fields[resolution["field"]] = resolution["value"]
            elif op.get("source_fields"):
                fields.update(op["source_fields"])
            extras.update(_record_references(world, fields, account, group, templates))
    for oid in sorted(extras - required):
        row = world.execute("SELECT scope_id,version,status FROM objects WHERE id=?", (oid,)).fetchone()
        if row is None or row["scope_id"] not in scope.readable_ids() or row["status"] != "active":
            raise CandidateError("引用、关系或父子项已失效或超出任务范围。", code="object_denied")
        if oid not in observed or row["version"] != observed[oid]:
            raise CandidateError("引用、关系和父子项须先在本任务核对当前版本。", code="object_unread")
    required.update(extras)
    if len(required) > MAX_REFERENCES:
        raise CandidateError("重组引用过多，请拆成较小任务。")
    allowed = set(allowed_source_uids or ()) | existing_sources
    if not new_sources <= allowed:
        raise CandidateError("新来源不在本任务已核原话中。", code="source_unread")
    sources = {}
    for uid in sorted(existing_sources | new_sources):
        row = world.execute("SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?", (uid, group)).fetchone()
        if row is None:
            raise CandidateError("重组来源缺失或不属于本群。", code="source_denied")
        sources[uid] = rz.digest(dict(row))
    return {"objects": {str(oid): observed[oid] for oid in sorted(required)},
            "sources": sources, "templates": templates,
            "identity": rz._binding(world, account, group)}


def prepare(world, index, scope, arguments, *, observed_versions, allowed_source_uids=None, recheck=None):
    _guard(world, scope, recheck)
    if (not isinstance(arguments, Mapping)
            or set(arguments) - {"title", "rationale", "operations", "questions"}):
        raise CandidateError("重组只接受标题、说明、固定操作和试查问题。")
    observed = _versions(observed_versions)
    raw = dict(arguments)
    questions = reorg_trial.normalize_questions(raw.pop("questions", []))
    raw.update(schema_version=1, action_type=rz.APPLY_ACTION,
               account_scope_id=scope.account_scope_id, group_scope_id=scope.group_scope_id)
    plan = rz._normalize_plan(world, raw)
    binding = _bind(world, scope, plan, observed, allowed_source_uids)
    preview = rz.preview(world, scope, plan)
    binding.update(plan_digest=preview["plan_digest"], state_digest=preview["state_digest"])
    trial = _current_trial(world, index, scope, plan, questions)
    _guard(world, scope, recheck)
    fresh = _bind(world, scope, plan, observed, allowed_source_uids)
    if any(fresh[key] != binding[key] for key in fresh):
        raise CandidateError("试查期间材料发生变化，请重新准备。", code="candidate_stale")
    if rz.preview(world, scope, plan)["state_digest"] != binding["state_digest"]:
        raise CandidateError("试查期间知识状态变化，请重新准备。", code="candidate_stale")
    binding.update(trial_digest=rz.digest(trial), questions_digest=rz.digest(questions))
    return {"schema_version": SCHEMA_VERSION, "kind": "reorganization",
            "payload": {"plan": plan, "questions": questions}, "binding": binding,
            "summary": preview["summary"], "preview": preview, "trial": trial}


def revalidate(world, index, scope, item, *, recheck=None):
    _guard(world, scope, recheck)
    if (not isinstance(item, Mapping) or item.get("schema_version") != SCHEMA_VERSION
            or item.get("kind") != "reorganization"):
        raise CandidateError("重组候选格式无效。")
    binding = item["binding"]
    plan = rz._normalize_plan(world, item["payload"]["plan"], scope.account_scope_id, scope.group_scope_id)
    questions = reorg_trial.normalize_questions(item["payload"]["questions"])
    observed = _versions(binding["objects"])
    fresh = _bind(world, scope, plan, observed, binding["sources"])
    preview = rz.preview(world, scope, plan)
    fresh.update(plan_digest=preview["plan_digest"], state_digest=preview["state_digest"])
    fresh.update(trial_digest=rz.digest(item["trial"]), questions_digest=rz.digest(questions))
    if fresh != binding or questions != item["payload"]["questions"]:
        raise CandidateError("重组候选依据已变化，请重新准备。", code="candidate_stale")
    trial = _current_trial(world, index, scope, plan, questions)
    if _trial_semantics(trial) != _trial_semantics(item["trial"]):
        raise CandidateError("同题试查结果已变化，请重新准备工作稿并核对当前结果。", code="candidate_stale")
    _guard(world, scope, recheck)
    after = _bind(world, scope, plan, observed, binding["sources"])
    if (any(after[key] != binding[key] for key in after)
            or rz.preview(world, scope, plan)["state_digest"] != binding["state_digest"]):
        raise CandidateError("重验试查期间材料已变化，请重新准备。", code="candidate_stale")
    return {**preview, "trial": trial}


def save_candidate(conn, index, scope, item, *, task_ref, actor_id="", recheck=None, task_id=None):
    """Explicit human handoff; retry returns the same workspace even after editing/submission."""
    if not isinstance(task_ref, str) or not 1 <= len(task_ref) <= 240:
        raise CandidateError("缺少稳定任务工作项引用。")
    prefix = "task-reorg:" + rz.digest({"task": task_ref, "account": scope.account_scope_id,
                                        "group": scope.group_scope_id}) + ":"
    creator = prefix + rz.digest({"payload": item["payload"], "binding": item["binding"]})
    def href(draft_id):
        query = {"account": scope.account_scope_id, "room": scope.group_scope_id, "draft": draft_id}
        if task_id:
            query["task"] = task_id
        return "/reorganize?" + urlencode(query)
    with repo.transaction(conn):
        _guard(conn, scope, recheck)
        existing = conn.execute(
            "SELECT id,revision,status,account_scope_id,group_scope_id,created_by FROM reorg_changesets "
            "WHERE substr(created_by,1,?)=? ORDER BY id LIMIT 2", (len(prefix), prefix)).fetchall()
        if len(existing) > 1:
            raise CandidateError("工作项存在重复关联，请人工核对。", code="duplicate_handoff")
        if existing:
            row = existing[0]
            if row["created_by"] != creator:
                raise CandidateError("同一工作项的原始候选不一致。", code="candidate_changed")
            if row["account_scope_id"] != scope.account_scope_id or row["group_scope_id"] != scope.group_scope_id:
                raise CandidateError("工作项范围不符。", code="scope_denied")
            return {"created": False, "draft_id": row["id"], "revision": row["revision"],
                    "status": row["status"], "href": href(row["id"])}
        verified = revalidate(conn, index, scope, item, recheck=recheck)
        trial = copy.deepcopy(verified["trial"])
        saved = store.save_draft(conn, scope, item["payload"]["plan"],
                                 actor_id=creator, actor_type="admin", trial=lambda *_: trial)
        _guard(conn, scope, recheck)
        return {"created": True, "draft_id": saved["draft_id"], "revision": saved["revision"],
                "status": "draft", "href": href(saved["draft_id"])}
