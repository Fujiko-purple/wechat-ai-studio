"""Task-owned, read-only preparation of formal knowledge changes.

Investigation only builds JSON work items. Only the explicit human submission
entry uses the existing domain proposal writers, in the caller's transaction.
"""
from __future__ import annotations

import copy
import hashlib
import json

from ..ontology import classification_registry as classes
from ..ontology import field_templates as templates
from ..ontology import records
from . import classification_tools, record_tools, activity
from .manifest import Problem, authorize
from .workspace import binding

VERSION = 1
READ_TOOLS = frozenset({"read_classifications", "read_field_templates", "read_records"})
WRITE_TOOLS = frozenset({"propose_classification", "suggest_classification_change",
    "propose_field_template", "suggest_field_template_change", "propose_record",
    "propose_classification_merge", "propose_classification_split", "propose_reorganization"})
TOOLS = {"read_classifications": "查阅正式分类", "read_field_templates": "查阅字段模板",
    "read_records": "查阅结构化记录", "propose_classification": "准备正式分类工作稿",
    "suggest_classification_change": "准备分类状态变更", "propose_field_template": "准备模板工作稿",
    "suggest_field_template_change": "准备模板状态变更", "propose_record": "准备记录工作稿",
    "propose_classification_merge": "准备分类合并", "propose_classification_split": "准备分类拆分",
    "propose_reorganization": "准备知识重组"}
_SPECS = {s["name"]: copy.deepcopy(s) for s in (*classification_tools.TOOL_SPECS, *record_tools.TOOL_SPECS)}
for _name, _spec in _SPECS.items():
    if _name in WRITE_TOOLS and not any(p["name"] == "evidence_msg_uids" for p in _spec["parameters"]):
        _spec["parameters"] = (*_spec["parameters"], {"name": "evidence_msg_uids", "type": "array", "required": False})
_SPECS["propose_record"]["parameters"] = (*_SPECS["propose_record"]["parameters"],
    {"name": "observed_version", "type": "integer", "required": False})
for _name in READ_TOOLS:
    _params = list(_SPECS[_name]["parameters"])
    for _param in ("offset", "limit"):
        if not any(p["name"] == _param for p in _params):
            _params.append({"name": _param, "type": "integer", "required": False})
    _SPECS[_name]["parameters"] = tuple(_params)
PROMPT = """
正式知识工作稿：先用 read_classifications/read_field_templates/read_records 查准确版本，
再用 propose_classification/propose_field_template/propose_record 等准备工作稿。
read_records只读取类型为record的结构化记录；普通词条、作品和章节请用catalog定位后inspect，不要把它们的编号当record_id。
这些工具在当前任务里只准备建议，不会送审或批准。不能使用尚未批准的模板新建记录。
修改/归档记录必须提供已读 observed_version；引用原话只用本次已展示的 evidence_msg_uids。
重组先完整 inspect 所有目标和去向，再给 propose_reorganization 的 title/rationale/operations/questions。
分类与模板状态操作 mode=retire/restore，恢复给 restore_from_version。
模型不能设置 confirmed、preview_token、scope、account、group 或运行审批。
正式目录支持 limit/offset；按返回 next_offset 继续读取，未返回的条目不能当作已读。
记录列表最多查看近期50条；更早记录先用catalog定位，再用record_id精确读取。
正式分类 definition 的字段与 classify 视图不同，完整结构示例（示例不是预设分类主题）：
{"schema_version":1,"name":"资料组织示例","aliases":[],"definition":"说明分类用途","include_when":"应收内容","exclude_when":"应排除内容","positive_examples":["相关的询问"],"negative_examples":["不相关的询问"],"retrieval_terms":["关键词"],"match":{"kinds":["entity","work","chapter","record"],"domains":[],"categories":[],"any":["关键词"],"all":[],"none":[],"include_refs":[],"exclude_ids":[]}}
match.kinds只接受member/work/chapter/entity/meme/episode/record存储类型；语义主题放name/definition，不新造存储类型。成员与事件不由此改身份。
字段模板 definition 示例：{"schema_version":1,"name":"记录格式示例","description":"说明用途","fields":[{"name":"note","label":"说明","type":"text","required":true,"constraints":{"max_len":1000}}]}。
优先参照已读取模板的准确字段格式；模板工作稿最多8条原话依据，不能给definition塞scope或数据库字段。
propose_reorganization 的 operations 是固定操作数组，不能用source_id/target_id简写。合并实体的格式示例：
[{"op_id":"merge1","type":"merge","retain":{"object_id":999,"expected_version":1},"absorb":[{"object_id":1000,"expected_version":1}],"field_resolutions":[{"field":"canonical_name","strategy":"retain"},{"field":"summary","strategy":"retain"}]}]
999/1000只是格式占位，必须替换为本次完整inspect读到的实际编号和版本；field_resolutions字段名按对象实际字段，strategy=retain保留原值，strategy=value需另给value。未解决的差异应保留给人核对，不编造综合正文。
拆分格式：{"op_id":"split1","type":"split","source":{"object_id":999,"expected_version":1},"source_action":"archive","primary_part":"part1","parts":[{"temp_id":"part1","object_type":"entity","fields":{"canonical_name":"第一部分","entity_type":"concept","summary":"已核对内容"},"source_refs":[{"msg_uid":"实际已展示UID","range":[0,3]}]},{"temp_id":"part2","object_type":"meme","fields":{"term":"第二部分","meaning":"已核对含义"},"source_refs":[]}]}。
source_refs的range是原消息字符起止位置，必须有已核对原话，不能编造；不确定时保留候选供人工。questions可给最多12个字符串问法，空数组表示未试查，不代表检索有收益。
""" + "\n" + json.dumps([{k: s[k] for k in ("name", "parameters")} for s in _SPECS.values()], ensure_ascii=False)


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def _json_value(value):
    """Match the JSON tool boundary (tuple lists and string object keys)."""
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _id(value, label, *, zero=False):
    if type(value) is not int or value < (0 if zero else 1):
        raise Problem(label + "需要有效编号或版本。")
    return value


def _message(world, group, uid):
    row = world.execute("SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?", (uid, group)).fetchone()
    if not row:
        raise Problem("工作稿引用的原话已不可用。", 409)
    return {"uid": uid, "digest": _digest(dict(row))}


def _snapshot(world, scope, kind, ident):
    if kind in ("classification", "field_template"):
        mod, key = (classes, "class_id") if kind == "classification" else (templates, "template_id")
        fn = mod.get_class if kind == "classification" else mod.get_template
        row = fn(world, ident, scope.account_scope_id, scope.group_scope_id)
        return {"kind": kind, "id": ident, "version": row["head_version"],
                "digest": _digest({k: row.get(k) for k in (key, "head_version", "status", "definition")})}
    row = world.execute("SELECT * FROM objects WHERE id=? AND scope_id=?", (ident, scope.group_scope_id)).fetchone()
    if not row:
        raise Problem("只能修改当前群已核对的对象。", 403)
    obj = dict(row)
    tables = {"entity": "entities", "meme": "memes", "work": "works", "chapter": "chapters",
              "record": "records", "episode": "episodes"}
    table = tables.get(obj["object_type"])
    if not table:
        raise Problem("此对象不支持在治理工作稿中修改。")
    detail = world.execute("SELECT * FROM " + table + " WHERE object_id=?", (ident,)).fetchone()
    sources = [dict(r) for r in world.execute("SELECT * FROM object_sources WHERE object_id=? ORDER BY msg_uid", (ident,))]
    return {"kind": "object", "id": ident, "version": obj["version"],
            "digest": _digest([obj, dict(detail) if detail else None, sources])}


def _stable(value):
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if k not in ("preview_token", "expires_at", "expires_in")}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def _source(item):
    return {"type": "governance_task", "task_id": item["task_id"], "work_item_id": item["id"],
            "evidence_msg_uids": [e["uid"] for e in item["evidence"]]}


def _preview(world, index, scope, item, *, guard=None):
    try:
        return _domain_preview(world, index, scope, item, guard=guard)
    except (classes.ClassificationError, templates.TemplateError, records.RecordError) as exc:
        status = getattr(exc, "status", 400)
        if getattr(exc, "code", "") == "scope_denied":
            status = 403
        elif getattr(exc, "code", "") in ("version_conflict", "conflict"):
            status = 409
        raise Problem(activity.safe_text(str(exc)), status if status in (403, 409, 503) else 400) from None


def _domain_preview(world, index, scope, item, *, guard=None):
    p, kind, action = item["payload"], item["kind"], item["action"]
    common = {"account_scope_id": scope.account_scope_id, "group_scope_id": scope.group_scope_id}
    if kind == "reorganization":
        from . import task_reorganization
        return task_reorganization.revalidate(world, index, scope, p, recheck=guard)
    if kind in ("classification", "field_template"):
        mod = classes if kind == "classification" else templates
        if action == "publish":
            return mod.publication_preview(world, scope, **common, **p, source=_source(item))
        if action == "retire":
            return mod.retire_preview(world, scope, **common, **p, reason=item["rationale"])
        if action == "restore":
            return mod.restore_preview(world, scope, **common, **p)
        if action in ("merge", "split") and kind == "classification":
            return getattr(mod, action + "_preview")(world, scope, **common, **p, source=_source(item))
    if kind == "record":
        return getattr(records, "preview_" + action)(world, scope, **common, **p)
    raise Problem("未知工作稿操作。")


def _validate(world, scope, item, *, live=True):
    authorize(world, scope.account_scope_id, scope.group_scope_id)
    if not isinstance(item, dict) or item.get("schema_version") != VERSION:
        raise Problem("工作稿格式不兼容，请重新整理。", 409)
    if (item.get("account"), item.get("group"), item.get("binding")) != (
        scope.account_scope_id, scope.group_scope_id, binding(world, scope)):
        raise Problem("工作稿不属于当前账号与群。", 403)
    body = {k: v for k, v in item.items() if k != "state_digest"}
    if item.get("state_digest") != _digest(body):
        raise Problem("工作稿内容已变化，请重新整理。", 409)
    if live:
        for old in item["observed"]:
            if _snapshot(world, scope, old["kind"], old["id"]) != old:
                raise Problem("已读对象、分类或模板发生变化，请重新核对。", 409)
        for old in item["evidence"]:
            if _message(world, scope.group_scope_id, old["uid"]) != old:
                raise Problem("工作稿依据的原话发生变化，请重新核对。", 409)


class Workbench:
    def __init__(self, world, index, scope, *, allowed_uids, task_id, recheck=None):
        self.world, self.index, self.scope = world, index, scope
        self.allowed_uids = set(allowed_uids)
        self.task_id = str(task_id)
        self.guard = recheck
        self.reads = {}

    def _check(self):
        if self.guard:
            self.guard()
        authorize(self.world, self.scope.account_scope_id, self.scope.group_scope_id)

    def observe_object(self, object_id, version):
        self._check()
        snap = _snapshot(self.world, self.scope, "object", _id(object_id, "对象"))
        if snap["version"] != _id(version, "版本"):
            raise Problem("对象版本已变化，请重新读取。", 409)
        self.reads[("object", object_id)] = snap
        return snap

    def read(self, tool, args):
        self._check()
        if tool not in READ_TOOLS:
            raise Problem("未知只读工具。")
        if not isinstance(args, dict):
            raise Problem("读取参数必须是对象。")
        args = dict(args)
        offset = _id(args.pop("offset", 0), "目录偏移", zero=True)
        limit = _id(args.pop("limit", 10), "目录条数")
        if offset > 10000 or limit > 50:
            raise Problem("请按每页最多50条读取目录。")
        if tool == "read_records":
            if offset >= 50:
                raise Problem("更早记录请先用catalog定位，再按record_id读取。")
            args["limit"] = 50
        module = classification_tools if tool == "read_classifications" else record_tools
        original = _json_value(module.call_tool(self.world, tool, args, scope_set=self.scope))
        result = copy.deepcopy(original)
        if not result.get("ok"):
            recoverable = result.get("code") in ("not_found", "invalid_arguments", "unknown_tool")
            raise Problem(result.get("message", "正式目录不可读。"), 400 if recoverable else 409)
        kind, field, key = {"read_classifications": ("classification", "classes", "class_id"),
            "read_field_templates": ("field_template", "templates", "template_id"),
            "read_records": ("object", "records", "record_id")}[tool]
        all_rows = result["data"][field]
        result["data"][field] = all_rows[offset:offset + limit]
        def paging():
            following = offset + len(result["data"][field])
            result["data"]["pagination"] = {"offset": offset, "returned": len(result["data"][field]),
                "total": len(all_rows), "next_offset": following if following < len(all_rows) else None,
                "catalog_lookup": tool == "read_records" and len(all_rows) == 50}
        paging()
        while len(_dump(result)) > 7000 and len(result["data"][field]) > 1:
            result["data"][field].pop()
            paging()
        if len(_dump(result)) > 7000 or activity.public(result) != result:
            raise Problem("本条资料无法在当前工具中完整显示，请由管理员核对；目录可用offset翻页。", 409)
        pending_reads = {}
        for row in result["data"][field]:
            snap = _snapshot(self.world, self.scope, kind, row[key])
            pending_reads[(kind, row[key])] = snap
        if _json_value(module.call_tool(self.world, tool, args, scope_set=self.scope)) != original:
            raise Problem("目录在读取时发生变化，请重新读取。", 409)
        self._check()
        self.reads.update(pending_reads)
        return result

    def prepare(self, tool, args):
        self._check()
        if tool not in WRITE_TOOLS or not isinstance(args, dict) or len(_dump(args)) > 64000:
            raise Problem("工作稿工具或参数无效。")
        args = copy.deepcopy(args)
        allowed = {v["name"] for v in _SPECS[tool]["parameters"]} if tool in _SPECS else {
            "title", "rationale", "operations", "questions", "evidence_msg_uids"}
        if tool == "propose_record":
            allowed.add("observed_version")
        if set(args) - allowed:
            raise Problem("工作稿含有不支持的参数。")
        if args.get("definition") is not None and not isinstance(args["definition"], dict):
            raise Problem("定义必须是结构化对象。")
        reason = args.get("rationale")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 2000:
            raise Problem("请给出本次建议的理由（1–2000字）。")
        raw = args.get("evidence_msg_uids", [])
        if not isinstance(raw, list) or len(raw) > 32 or any(not isinstance(v, str) or v not in self.allowed_uids for v in raw):
            raise Problem("只能引用本任务已核对的原话，单稿最多32条。", 403)
        evidence = [_message(self.world, self.scope.group_scope_id, uid) for uid in dict.fromkeys(raw)]
        observed = []

        def seen(kind, ident, version=None):
            ident = _id(ident, "目标")
            old = self.reads.get((kind, ident))
            if old is None or (version is not None and old["version"] != _id(version, "已读版本")):
                raise Problem("请先完整读取目标及其准确版本。")
            if _snapshot(self.world, self.scope, kind, ident) != old:
                raise Problem("目标在读取后已变化，请重新读取。", 409)
            if old not in observed:
                observed.append(old)
            return old["version"]

        if tool in ("propose_classification", "propose_field_template"):
            is_class = tool == "propose_classification"
            kind, action = ("classification" if is_class else "field_template"), "publish"
            key = "target_class_id" if is_class else "template_id"
            target = args.get(key)
            version = seen(kind, target, args.get("observed_version")) if target is not None else 0
            if target is not None and args.get("observed_version") is None:
                raise Problem("修改必须给出已读版本。")
            if target is None and args.get("observed_version") not in (None, 0):
                raise Problem("新建不能引用旧版本。")
            p = {key: target, "expected_head": version, "definition": args.get("definition")}
        elif tool in ("suggest_classification_change", "suggest_field_template_change"):
            kind = "classification" if tool == "suggest_classification_change" else "field_template"
            key = "class_id" if kind == "classification" else "template_id"
            action = args.get("mode")
            if action not in ("retire", "restore"):
                raise Problem("请选择停用或恢复。")
            version = seen(kind, args.get(key), _id(args.get("observed_version"), "已读版本"))
            p = {key: args[key], "expected_head": version}
            if action == "restore":
                p["source_version"] = _id(args.get("restore_from_version"), "历史版本")
        elif tool == "propose_record":
            kind, action = "record", args.get("mode")
            if action not in ("create", "update", "archive"):
                raise Problem("记录仅支持新建、修改或归档。")
            if action == "create":
                seen("field_template", args.get("template_id"), _id(args.get("template_version"), "模板版本"))
                p = {k: args.get(k) for k in ("template_id", "template_version", "title", "summary", "values")}
            else:
                version = seen("object", args.get("record_id"), _id(args.get("observed_version"), "已读版本"))
                p = {"record_id": args["record_id"], "expected_version": version}
                if action == "update":
                    p["fields"] = {k: args[k] for k in ("title", "summary", "values") if k in args}
            if action != "archive" and not evidence:
                raise Problem("记录内容需附本任务已核对的原话依据。")
        elif tool == "propose_classification_merge":
            kind, action = "classification", "merge"
            heads = args.get("expected_heads")
            sources = args.get("source_class_ids")
            if not isinstance(heads, dict) or not isinstance(sources, list):
                raise Problem("合并需要准确的分类及版本列表。")
            for cid in [args.get("target_class_id"), *sources]:
                seen(kind, cid, _id(heads.get(str(cid), heads.get(cid)), "已读版本"))
            p = {k: args.get(k) for k in ("target_class_id", "source_class_ids", "expected_heads", "definition")}
            if p["definition"] is None:
                p["definition"] = copy.deepcopy(classes.get_class(self.world, p["target_class_id"],
                    self.scope.account_scope_id, self.scope.group_scope_id)["definition"])
        elif tool == "propose_classification_split":
            kind, action = "classification", "split"
            version = seen(kind, args.get("source_class_id"), _id(args.get("observed_version"), "已读版本"))
            p = {k: args.get(k) for k in ("source_class_id", "source_status", "source_definition", "new_definitions")}
            p["expected_head"] = version
            if p["source_definition"] is None:
                p["source_definition"] = copy.deepcopy(classes.get_class(self.world, p["source_class_id"],
                    self.scope.account_scope_id, self.scope.group_scope_id)["definition"])
        else:
            from . import task_reorganization
            kind, action = "reorganization", "prepare"
            versions = {ident: snap["version"] for (k, ident), snap in self.reads.items() if k == "object"}
            p = task_reorganization.prepare(self.world, self.index, self.scope,
                {k: v for k, v in args.items() if k != "evidence_msg_uids"},
                observed_versions=versions, allowed_source_uids=self.allowed_uids, recheck=self.guard)
            observed = [self.reads[("object", ident)] for ident in versions]
        item = {"schema_version": VERSION, "kind": kind, "action": action,
            "account": self.scope.account_scope_id, "group": self.scope.group_scope_id,
            "binding": binding(self.world, self.scope), "task_id": self.task_id,
            "payload": p, "rationale": reason.strip(), "evidence": evidence,
            "observed": observed, "title": str(args.get("title") or (args.get("definition") or {}).get("name") or TOOLS[tool])[:200]}
        item["id"] = _digest(item)[:32]
        if kind == "field_template" and len(evidence) > 8:
            raise Problem("模板工作稿最多8条不同的原话依据，请选择后重新准备。")
        preview = _preview(self.world, self.index, self.scope, item, guard=self.guard)
        item["summary"] = str(preview.get("summary") or "已准备建议，尚未送审或应用。")[:600]
        item["state_digest"] = _digest(item)
        _validate(self.world, self.scope, item)
        self._check()
        return item

    def restore(self, item):
        self._check()
        preview_item(self.world, self.index, self.scope, item)
        self._check()
        return copy.deepcopy(item)


def public_item(item):
    return {k: copy.deepcopy(item[k]) for k in ("id", "kind", "action", "title", "rationale", "summary")} | {
        "status": "draft", "evidence_count": len(item["evidence"]),
        "review_required": item["kind"] == "classification" and item["action"] != "retire"}


def preview_item(world, index, scope, item):
    _validate(world, scope, item)
    preview = _preview(world, index, scope, item)
    _validate(world, scope, item)
    return {"item": public_item(item), "preview": preview,
            "fingerprint": _digest([item["state_digest"], _stable(preview)]),
            "review_required": public_item(item)["review_required"]}


def find_submission(world, scope, item, *, run_id):
    _validate(world, scope, item, live=False)
    if run_id != item["task_id"]:
        raise Problem("工作稿须关联原始治理任务。", 409)
    row = world.execute("SELECT scope_id,steps_json FROM curator_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        return None
    if row["scope_id"] != scope.group_scope_id:
        raise Problem("提交记录不属于当前群。", 403)
    try:
        steps = json.loads(row["steps_json"] or "[]")
        if not isinstance(steps, list) or any(not isinstance(e, dict) for e in steps):
            raise ValueError()
    except (ValueError, TypeError):
        raise Problem("任务提交审计不可读，请人工核对。", 409) from None
    for entry in steps:
        if entry.get("phase") == "work_item_submission" and entry.get("item_id") == item["id"]:
            if entry.get("digest") != item["state_digest"]:
                raise Problem("已提交的工作稿与当前内容不一致。", 409)
            return copy.deepcopy(entry["result"])
    return None


def submit_item(world, index, scope, item, *, run_id, actor_id="", review=None):
    """Human only. Caller owns the transaction and curator_runs association."""
    if not world.in_transaction:
        raise Problem("工作稿提交需要人工操作事务。", 409)
    found = find_submission(world, scope, item, run_id=run_id)
    if found:
        return found
    preview = preview_item(world, index, scope, item)["preview"]
    kind, action, p = item["kind"], item["action"], item["payload"]
    common = {"account_scope_id": scope.account_scope_id, "group_scope_id": scope.group_scope_id}
    write = {"run_id": run_id, "actor_id": actor_id, "rationale": item["rationale"]}
    if kind == "reorganization":
        from . import task_reorganization
        result = task_reorganization.save_candidate(world, index, scope, p,
            task_ref=item["task_id"] + ":" + item["id"], task_id=item["task_id"], actor_id=actor_id)
    elif kind == "record":
        result = getattr(records, "submit_" + action)(world, scope, **common, **p, **write,
            evidence_msg_uids=[e["uid"] for e in item["evidence"]])
    else:
        mod = classes if kind == "classification" else templates
        more = {"preview_token": preview["preview_token"]}
        if action in ("publish", "merge", "split"):
            more["source"] = _source(item)
        if kind == "classification" and action != "retire":
            more["review"] = review
        if kind == "field_template":
            more["evidence_msg_uids"] = [e["uid"] for e in item["evidence"]]
        result = getattr(mod, "submit_" + action)(world, scope, **common, **p, **write, **more)
    if result.get("proposal_id"):
        row = world.execute("SELECT run_id FROM proposals WHERE id=?", (result["proposal_id"],)).fetchone()
        if row is None or row["run_id"] != run_id:
            raise Problem("已有其他任务的相同待审变更，请先核对该提案。", 409)
    result = {k: v for k, v in result.items() if k in (
        "ok", "proposal_id", "created", "review_status", "kind", "draft_id", "revision", "href", "status")}
    row = world.execute("SELECT steps_json FROM curator_runs WHERE run_id=? AND scope_id=?", (run_id, scope.group_scope_id)).fetchone()
    if row is None:
        raise Problem("缺少本任务的人工提交审计关联。", 409)
    steps = json.loads(row[0] or "[]")
    if any(e.get("phase") == "work_item_submission" and e.get("result", {}).get("proposal_id") == result.get("proposal_id")
           for e in steps if result.get("proposal_id")):
        raise Problem("另一份工作稿已提交相同变更，请先核对依据。", 409)
    steps.append({"phase": "work_item_submission", "item_id": item["id"],
                  "digest": item["state_digest"], "result": result})
    world.execute("UPDATE curator_runs SET steps_json=? WHERE run_id=?", (_dump(steps), run_id))
    return result
