"""Task-owned, read-only preparation of formal knowledge changes.

Investigation only builds JSON work items. Only the explicit human submission
entry uses the existing domain proposal writers, in the caller's transaction.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re

from ..core.logging import public_text, redact_contacts
from ..ontology import classification_registry as classes
from ..ontology import field_templates as templates
from ..ontology import records, relation_changes, repo
from . import classification_tools, record_tools, activity, reading_coverage, semantic_tools, views
from .manifest import Problem, authorize
from .workspace import binding

VERSION = 1
_BOUNDARY = "read_classification_boundary"
MATERIAL_TOOLS = frozenset({"read_classifications", "read_field_templates", "read_records", "read_material", _BOUNDARY})
READ_TOOLS = MATERIAL_TOOLS | {"compare_classifications", *semantic_tools.READ}
WRITE_TOOLS = frozenset({"propose_classification", "suggest_classification_change",
    "propose_field_template", "suggest_field_template_change", "propose_record",
    "propose_classification_merge", "propose_classification_split", "propose_reorganization", *semantic_tools.WRITE})
TOOLS = {"read_classifications": "查阅正式分类", "read_field_templates": "查阅字段模板",
    "compare_classifications": "对比正式分类",
    "read_records": "查阅结构化记录", "read_material": "完整阅读知识材料", "propose_classification": "准备正式分类工作稿",
    "suggest_classification_change": "准备分类状态变更", "propose_field_template": "准备模板工作稿",
    "suggest_field_template_change": "准备模板状态变更", "propose_record": "准备记录工作稿",
    "propose_classification_merge": "准备分类合并", "propose_classification_split": "准备分类拆分",
    "propose_reorganization": "准备知识重组", **semantic_tools.READ, **semantic_tools.WRITE}
_SPECS = {s["name"]: copy.deepcopy(s) for s in (*classification_tools.TOOL_SPECS, *record_tools.TOOL_SPECS)}
_SPECS["compare_classifications"] = {"name": "compare_classifications", "parameters": (
    {"name": "left_id", "type": "integer", "required": True},
    {"name": "right_id", "type": "integer", "required": True})}
_SPECS["read_material"] = {"name": "read_material", "parameters": (
    {"name": "kind", "type": "string", "required": True},
    {"name": "id", "type": "integer", "required": True},
    {"name": "field", "type": "string", "required": False},
    {"name": "version", "type": "integer", "required": False},
    {"name": "offset", "type": "integer", "required": False},
    {"name": "limit", "type": "integer", "required": False})}
for _name, _spec in _SPECS.items():
    if _name in WRITE_TOOLS and not any(p["name"] == "evidence_msg_uids" for p in _spec["parameters"]):
        _spec["parameters"] = (*_spec["parameters"], {"name": "evidence_msg_uids", "type": "array", "required": False})
_SPECS["propose_record"]["parameters"] = (*_SPECS["propose_record"]["parameters"],
    {"name": "observed_version", "type": "integer", "required": False})
for _name in MATERIAL_TOOLS - {_BOUNDARY}:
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
对比本群两项生效中的正式分类，先用 read_classifications 完整读取两项（过长时用 read_material 补齐），
再调用 compare_classifications {"left_id":第一个class_id,"right_id":第二个class_id}。只用本次已读的正式分类编号。
shared、left_only、right_only 各含数量及至多3个样本。共同归类不代表存在直接关系，样本不算读过正文，
不能作为合并、修改或发布依据。不得使用试分、视图编号或停用分类。
长材料用 read_material {"kind":"object","id":实际编号}；正式分类kind=classification，字段模板kind=field_template。
按返回的fields清单选择field，并以version、next_offset接续；不填field会选下一个未完整读取字段。
文本字段按原字符分段，结构化值以固定JSON分段。context_fields是本次同时完整返回的短字段；摘要不代替正文。
reading_progress由服务器累计实际交付的片段，只有全部字段complete才可修改或重组；末页不等于前面已读完。
跨版本、撤权、脱敏或结果裁剪会失效，按提示重新核对。不要自己填写阅读回执或声称已经读完。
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
"""


def tool_guide(allowed):
    """List the actual argument types once, with no other mode's write tools in a read-only session."""
    lines = ["操作参数（? 表示可选，[] 表示数组）"]
    for name, spec in _SPECS.items():
        if name not in allowed:
            continue
        fields = [p["name"] + ("" if p.get("required") else "?") + ":" +
                  ("[]" if p["type"] == "array" else p["type"]) for p in spec["parameters"]]
        lines.append(name + " {" + ", ".join(fields) + "}")
    return "\n".join(lines)


CATALOG_GUIDE = """
read_classifications、read_field_templates、read_records 查正式分类、模板和记录。目录支持 offset、limit 和按编号读取。
对比两个本群有效正式分类先完整读定义，再用 compare_classifications。交集只说明共同归类，不能证明直接关系；样本不计已读。
read_material {kind,id,field?,version?,offset?,limit?} 补齐过长材料。kind 用 object、classification 或 field_template。按 next_offset 与 version 接续，省略 field 自动选择下一未读字段。以服务器实际送达的 reading_progress 完整回执为准。
"""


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


def _snapshot(world, scope, kind, ident, *, readable=False):
    if kind in ("classification", "field_template"):
        mod, key = (classes, "class_id") if kind == "classification" else (templates, "template_id")
        fn = mod.get_class if kind == "classification" else mod.get_template
        row = fn(world, ident, scope.account_scope_id, scope.group_scope_id)
        return {"kind": kind, "id": ident, "version": row["head_version"],
                "digest": _digest({k: row.get(k) for k in (key, "head_version", "status", "definition")})}
    row = world.execute("SELECT * FROM objects WHERE id=?", (ident,)).fetchone()
    if not row or row["scope_id"] not in (scope.readable_ids() if readable else {scope.group_scope_id}):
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
    except (classes.ClassificationError, templates.TemplateError, records.RecordError, relation_changes.RelationError) as exc:
        status = getattr(exc, "status", 400)
        if getattr(exc, "code", "") == "scope_denied":
            status = 403
        elif getattr(exc, "code", "") in ("version_conflict", "conflict"):
            status = 409
        raise Problem(activity.safe_text(str(exc)), status if status in (403, 409, 503) else 400) from None


def _domain_preview(world, index, scope, item, *, guard=None):
    p, kind, action = item["payload"], item["kind"], item["action"]
    common = {"account_scope_id": scope.account_scope_id, "group_scope_id": scope.group_scope_id}
    if kind == "relation":
        return relation_changes.preview(world, scope, p)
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
    def __init__(self, world, index, scope, *, allowed_uids, task_id, recheck=None, defer_observation=False):
        self.world, self.index, self.scope = world, index, scope
        self.allowed_uids = set(allowed_uids)
        self.task_id = str(task_id)
        self.guard = recheck
        self.reads = {}
        # Deliberately separate from the full reading ledger. No boundary grants object access.
        self.boundary_reads = {}
        self.defer_observation = bool(defer_observation)
        self.reading_identity = binding(world, scope)
        self.coverage = reading_coverage.CoverageLedger()
        self.pending_readings = {}
        self.compared_heads = {}

    def _check(self):
        try:
            if self.guard:
                self.guard()
            authorize(self.world, self.scope.account_scope_id, self.scope.group_scope_id)
            identity = binding(self.world, self.scope)
        except Problem:
            self.boundary_reads.clear()
            self.pending_readings.clear()
            raise
        if identity != self.reading_identity:
            self.reads.clear()
            self.boundary_reads.clear()
            self.pending_readings.clear()
            for key in self.coverage.entries:
                self.coverage.invalidate(key)
            raise Problem("阅读任务的账号或群绑定已变化，请重新选择范围。", 403)

    def observe_object(self, object_id, version):
        self._check()
        if self.defer_observation:
            raise Problem("须先交付完整阅读结果，再确认已读版本。")
        snap = _snapshot(self.world, self.scope, "object", _id(object_id, "对象"))
        if snap["version"] != _id(version, "版本"):
            raise Problem("对象版本已变化，请重新读取。", 409)
        self.reads[("object", object_id)] = snap
        return snap

    def _material(self, kind, ident):
        try:
            return self._load_material(kind, ident)
        except (classes.ClassificationError, templates.TemplateError, repo.ScopeDenied) as exc:
            code = getattr(exc, "code", "")
            status = 403 if isinstance(exc, repo.ScopeDenied) or code == "scope_denied" else 409 if code in ("version_conflict", "conflict") else 400
            raise Problem(activity.safe_text(str(exc)), status) from None

    def _load_material(self, kind, ident):
        self._check()
        ident = _id(ident, "材料")
        if kind not in ("object", "classification", "field_template"):
            raise Problem("材料类型只能是object、classification或field_template。")
        snap = _snapshot(self.world, self.scope, kind, ident, readable=True)
        read_only = False
        if kind == "object":
            obj = repo.get_object(self.world, ident, scope_set=self.scope)
            if obj is None or obj["object_type"] not in ("entity", "meme", "work", "chapter", "record"):
                raise Problem("本次完整阅读不开放成员身份或事件改写。")
            spec = repo.FIELD_SPECS[obj["object_type"]]
            values = {key: obj.get(key) if obj.get(key) is not None else ""
                      for key in (*spec["required"], *spec["optional"])}
            name = obj.get("title") or obj.get("canonical_name") or obj.get("term") or str(ident)
            read_only = obj["scope_id"] != self.scope.group_scope_id
        else:
            fn = classes.get_class if kind == "classification" else templates.get_template
            row = fn(self.world, ident, self.scope.account_scope_id, self.scope.group_scope_id)
            values = {"status": row["status"], "definition": row["definition"]}
            name = row["definition"].get("name", str(ident))
        values = _json_value(values)
        text = {field: value if isinstance(value, str) else _dump(value) for field, value in values.items()}
        fields = {field: {"length": len(body), "digest": _digest(body),
                         "format": "text" if isinstance(values[field], str) else "json"}
                  for field, body in text.items()}
        blocked = {field for field, value in values.items() if activity.public({field: value}) != {field: value}}
        if _snapshot(self.world, self.scope, kind, ident, readable=True) != snap:
            raise Problem("材料在读取期间变化，请重新读取。", 409)
        return {"snapshot": snap, "fields": fields, "values": values, "text": text,
                "name": activity.safe_text(name)[:120], "blocked": blocked, "read_only": read_only}

    def _bind_material(self, material):
        snap = material["snapshot"]
        key = snap["kind"] + ":" + str(snap["id"])
        old = self.coverage.entries.get(key)
        if old and (old["snapshot"] != snap or old["fields"] != material["fields"]):
            self.reads.pop((snap["kind"], snap["id"]), None)
        entry = self.coverage.bind(key, snap, material["fields"], material["name"])
        entry["read_only"] = material["read_only"]
        return key

    def _stage(self, outcome, materials):
        """Attach a receipt for exact returned fields; never acknowledge here."""
        result = _json_value(outcome)
        candidates = []
        for material, segments in materials:
            key = self._bind_material(material)
            candidates.append({"key": key, "snapshot": copy.deepcopy(material["snapshot"]),
                               "fields": copy.deepcopy(material["fields"]), "segments": copy.deepcopy(segments)})
        receipt = _digest([self.task_id, self.reading_identity, result, candidates])
        result["reading_receipt"] = receipt
        self.pending_readings[receipt] = {"outcome": copy.deepcopy(result), "materials": candidates}
        return result

    def _full_inspection(self, ident):
        from .inventory import Inventory
        row = Inventory(self.world, self.scope).inspect(ident)
        obj = repo.get_object(self.world, ident, scope_set=self.scope)
        spec = repo.FIELD_SPECS[obj["object_type"]]
        row["fields"] = {key: str(obj[key]) if obj.get(key) is not None else ""
                         for key in (*spec["required"], *spec["optional"])}
        row["truncated"] = False
        return row

    def stage_object_inspection(self, row):
        if row.get("kind") not in ("entity", "meme", "work", "chapter", "record"):
            return row
        material = self._material("object", row.get("id"))
        if row.get("version") != material["snapshot"]["version"]:
            raise Problem("对象版本变化，请重新核对。", 409)
        full = self._full_inspection(row["id"])
        if material["blocked"] or activity.public(full) != full or len(_dump(full)) > 5000:
            result = copy.deepcopy(row)
            result["truncated"] = True
            result["continue_reading"] = {"tool": "read_material", "kind": "object", "id": row["id"],
                                          "version": row["version"]}
            return result
        segments = [{"field": field, "start": 0, "end": spec["length"]} for field, spec in material["fields"].items()]
        return self._stage(full, [(material, segments)])

    def read_material(self, args):
        if not isinstance(args, dict) or set(args) - {"kind", "id", "field", "version", "offset", "limit"}:
            raise Problem("完整阅读仅接受kind、id、field、version、offset、limit。")
        material = self._material(args.get("kind"), args.get("id"))
        snap = material["snapshot"]
        if "version" in args and _id(args["version"], "阅读版本") != snap["version"]:
            key = snap["kind"] + ":" + str(snap["id"])
            self.coverage.invalidate(key)
            self.reads.pop((snap["kind"], snap["id"]), None)
            raise Problem("材料版本已变化，旧片段不能拼入新版本。", 409)
        key = self._bind_material(material)
        status = self.coverage.status(key)
        preferred = next((f["field"] for f in status["fields"] if not f["complete"]), next(iter(material["fields"])))
        field = args.get("field", preferred)
        if not isinstance(field, str) or field not in material["fields"]:
            raise Problem("请选择返回fields清单中的字段。")
        if field in material["blocked"]:
            raise Problem("该字段需要隐藏部分内容，不能作为完整阅读；请用observe记录待人工核对，并处理其他材料。")
        length = material["fields"][field]["length"]
        first_missing = next(f["next_offset"] for f in status["fields"] if f["field"] == field)
        offset = args.get("offset", first_missing or 0)
        limit = args.get("limit", 1600)
        if type(offset) is not int or not 0 <= offset <= length or type(limit) is not int or not 100 <= limit <= 1800:
            raise Problem("请核对原字段起点和每段长度（100–1800字符）。")
        context, used = {}, 0
        for other, spec in material["fields"].items():
            if other != field and other not in material["blocked"] and spec["length"] <= 200 and used + spec["length"] <= 1000:
                context[other] = material["values"][other]
                used += spec["length"]
        end = min(length, offset + limit)
        result = {"material": {"kind": snap["kind"], "id": snap["id"], "version": snap["version"], "name": material["name"],
                               "read_only": material["read_only"]},
                  "field": field, "format": material["fields"][field]["format"], "offset": offset,
                  "end": end, "length": length, "text": material["text"][field][offset:end],
                  "next_offset": end if end < length else None, "context_fields": context,
                  "fields": [{"field": f, "length": v["length"], "format": v["format"], "blocked": f in material["blocked"]}
                             for f, v in material["fields"].items()], "truncated": False,
                  "summary": "按原字段位置续读；全部字段实际交付后才计为完整阅读。"}
        if len(_dump(result)) > 6500 or activity.public(result) != result:
            raise Problem("本段输出无法完整交付，请降低limit后继续。")
        segments = [{"field": field, "start": offset, "end": end}] + [
            {"field": f, "start": 0, "end": material["fields"][f]["length"]} for f in context]
        return self._stage(result, [(material, segments)])

    def _boundary_view(self, args):
        if not self.defer_observation:
            raise Problem("本任务未启用按交付核验的分类阅读。", 403)
        cid = semantic_tools._id(args.get("class_id"), "分类编号")
        try:
            snap = _snapshot(self.world, self.scope, "classification", cid)
            result = semantic_tools.classification_boundary(self.world, self.scope, args)
            if (_snapshot(self.world, self.scope, "classification", cid) != snap
                    or result["version"] != snap["version"]):
                raise Problem("分类正在变化，请刷新后核对边界。", 409)
        except classes.ClassificationError as exc:
            raise Problem("请使用本群生效中的语义分类编号。") from exc
        # The stable snapshot participates in replay even when an omitted decision changes.
        result["snapshot"] = snap["digest"]
        if len(_dump(result)) > 8500 or activity.public(result) != result:
            raise Problem("本次无法完整显示边界和判断，请减少 ids 数量或请管理员核对。")
        return result, snap

    def _accept_boundary(self, pending):
        current, snap = self._boundary_view(pending["boundary_args"])
        if snap != pending["boundary"] or current != {
                k: v for k, v in pending["outcome"].items() if k != "reading_receipt"}:
            raise Problem("分类或旧判断依据已变化，请重新核对。", 409)
        old, delivered = self.boundary_reads.get(snap["id"], (None, set()))
        selected = {row["object_id"] for row in current["items"]}
        self.boundary_reads[snap["id"]] = (snap, selected | delivered if old == snap else selected)

    def accept_observation(self, observation):
        """Only exact server-staged observations can confer reading authority."""
        self._check()
        accepted, completed = 0, []
        def visit(value):
            nonlocal accepted
            if isinstance(value, list):
                for item in value:
                    visit(item)
                return
            if not isinstance(value, dict):
                return
            receipt = value.get("reading_receipt")
            pending = self.pending_readings.get(receipt) if isinstance(receipt, str) else None
            if pending is not None and _json_value(value) == pending["outcome"] and activity.public(value) == value:
                if "boundary" in pending:
                    if _dump(value) != _dump(pending["outcome"]):
                        raise Problem("边界回执与实际发送内容不一致，请重新核对。", 409)
                    self._accept_boundary(pending)
                checked = []
                for old in pending["materials"]:
                    snap = old["snapshot"]
                    material = self._material(snap["kind"], snap["id"])
                    if material["snapshot"] != snap or material["fields"] != old["fields"]:
                        self.coverage.invalidate(old["key"])
                        self.reads.pop((snap["kind"], snap["id"]), None)
                        raise Problem("交付时材料已变化，不能确认旧片段。", 409)
                    if any(s["field"] in material["blocked"] for s in old["segments"]):
                        raise Problem("脱敏片段不能确认完整阅读。", 409)
                    checked.append((old, material))
                for old, material in checked:
                    key = self._bind_material(material)
                    was_complete = self.coverage.status(key)["complete"]
                    for segment in old["segments"]:
                        self.coverage.acknowledge(key, segment["field"], segment["start"], segment["end"])
                    if self.coverage.status(key)["complete"]:
                        snap = old["snapshot"]
                        if not material["read_only"]:
                            self.reads[(snap["kind"], snap["id"])] = copy.deepcopy(snap)
                        if snap["kind"] == "object" and not was_complete:
                            completed.append(self._full_inspection(snap["id"]))
                self.pending_readings.pop(receipt, None)
                accepted += 1
                return
            for item in value.values():
                if isinstance(item, (dict, list)):
                    visit(item)
        visit(observation)
        return {"accepted_receipts": accepted, "completed_objects": completed, "reading_progress": self.reading_progress()}

    def preview_completed_objects(self, outcome):
        """Project one pending observation without granting live read authority.

        The projection is only for announcing candidate handles in the same
        observation. A successful delivery must still acknowledge the original
        instance before a real analysis context may use those handles.
        """
        receipt = outcome.get("reading_receipt") if isinstance(outcome, dict) else None
        pending = self.pending_readings.get(receipt) if isinstance(receipt, str) else None
        if pending is None or _json_value(outcome) != pending["outcome"]:
            raise Problem("只能投影本次等待交付的准确阅读观察。")
        if "boundary" in pending:
            return []
        projected = Workbench(self.world, self.index, self.scope, allowed_uids=self.allowed_uids,
                              task_id=self.task_id, defer_observation=True)
        projected.reads = copy.deepcopy(self.reads)
        projected.coverage.entries = copy.deepcopy(self.coverage.entries)
        projected.pending_readings = {receipt: copy.deepcopy(pending)}
        result = projected.accept_observation(copy.deepcopy(outcome))
        if result["accepted_receipts"] != 1:
            raise Problem("该观察不能形成完整的交付投影。")
        return [projected._full_inspection(item["snapshot"]["id"])
                for item in pending["materials"]
                if item["snapshot"]["kind"] == "object" and projected.coverage.status(item["key"])["complete"]]

    def attach_reading_metadata(self, outcome, metadata):
        """Resign one pending node with bounded candidate program references only."""
        self._check()
        receipt = outcome.get("reading_receipt") if isinstance(outcome, dict) else None
        pending = self.pending_readings.get(receipt) if isinstance(receipt, str) else None
        if pending is None or _json_value(outcome) != pending["outcome"]:
            raise Problem("只能为本次准确的待交付观察补充候选引用。")
        if (not isinstance(metadata, dict) or set(metadata) != {"program_inputs"}
                or not isinstance(metadata["program_inputs"], list) or len(metadata["program_inputs"]) > 16
                or activity.public(metadata) != metadata):
            raise Problem("阅读元信息只能包含安全的候选程序引用。")
        allowed_programs = {"provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare"}
        keys = {"ref", "program", "summary", "label_source", "limitations"}
        for entry in metadata["program_inputs"]:
            if (not isinstance(entry, dict) or set(entry) != keys
                    or any(not isinstance(value, str) for value in entry.values())
                    or not re.fullmatch(r"a:[0-9a-f]{64}", entry["ref"])
                    or entry["program"] not in allowed_programs
                    or entry["label_source"] not in {"server_baseline", "model_proposed", "operator", "mixed"}
                    or len(entry["summary"]) > 600 or len(entry["limitations"]) > 1200):
                raise Problem("候选程序引用格式不完整或超出显示范围。")
        result = copy.deepcopy(outcome)
        result.pop("reading_receipt")
        result.update(copy.deepcopy(metadata))
        if len(_dump(result)) > 7000:
            raise Problem("候选引用超过单次完整观察范围，请减少本次读取对象。")
        replacement = _digest([self.task_id, self.reading_identity, result, pending["materials"]])
        result["reading_receipt"] = replacement
        self.pending_readings.pop(receipt)
        self.pending_readings[replacement] = {"outcome": copy.deepcopy(result), "materials": copy.deepcopy(pending["materials"])}
        return result

    def reading_progress(self):
        self._check()
        for key, entry in self.coverage.entries.items():
            snap = entry["snapshot"]
            try:
                current = _snapshot(self.world, self.scope, snap["kind"], snap["id"], readable=True)
            except (Problem, classes.ClassificationError, templates.TemplateError):
                current = None
            if current != snap:
                self.coverage.invalidate(key)
                self.reads.pop((snap["kind"], snap["id"]), None)
        objects = [self.coverage.status(key) for key in sorted(self.coverage.entries)]
        return {"objects": objects, "complete_objects": sum(o["complete"] for o in objects), "total_objects": len(objects)}

    def export_reading_state(self):
        self.reading_progress()
        state = {"schema_version": 1, "task_id": self.task_id, "account": self.scope.account_scope_id,
                 "group": self.scope.group_scope_id, "binding": self.reading_identity,
                 "entries": copy.deepcopy(self.coverage.entries)}
        return {**state, "state_digest": _digest(state)}

    def restore_reading_state(self, state, *, allowed_task_ids=()):
        """Only trusted private checkpoints; never accept state supplied by a model."""
        self._check()
        if (not isinstance(state, dict) or state.get("schema_version") != 1
                or state.get("task_id") not in {self.task_id, *map(str, allowed_task_ids)}
                or (state.get("account"), state.get("group"), state.get("binding")) != (
                    self.scope.account_scope_id, self.scope.group_scope_id, self.reading_identity)
                or state.get("state_digest") != _digest({k: v for k, v in state.items() if k != "state_digest"})
                or not isinstance(state.get("entries"), dict)):
            raise Problem("阅读记录不属于已确认的任务和范围。", 403)
        for key, saved in state["entries"].items():
            snap = saved.get("snapshot", {}) if isinstance(saved, dict) else {}
            if key != str(snap.get("kind")) + ":" + str(snap.get("id")):
                raise Problem("阅读记录格式不可用。", 409)
            try:
                material = self._material(snap.get("kind"), snap.get("id"))
                restored = self.coverage.restore_entry(key, saved, material["snapshot"], material["fields"], material["name"])
                self.coverage.entries[key]["read_only"] = material["read_only"]
            except (Problem, classes.ClassificationError, templates.TemplateError):
                restored = False
            if restored and self.coverage.status(key)["complete"] and not material["read_only"]:
                self.reads[(snap["kind"], snap["id"])] = material["snapshot"]
            else:
                self.reads.pop((snap.get("kind"), snap.get("id")), None)
        return self.reading_progress()

    def verify_comparisons(self):
        """Recheck the observed heads even if a model returns a conclusion after a concurrent edit."""
        if not self.compared_heads:
            return
        self._check()
        for key, observed in self.compared_heads.items():
            try:
                current = _snapshot(self.world, self.scope, "classification", key)
            except classes.ClassificationError:
                current = None
            if current != observed:
                raise Problem("对比中的正式分类已变化，请重新核对。", 409)

    def _compare_classifications(self, args):
        if set(args) != {"left_id", "right_id"}:
            raise Problem("请只提供 left_id 和 right_id 两个正式分类编号。")
        pair = args["left_id"], args["right_id"]
        if any(type(cid) is not int or not 0 < cid < 2**53 for cid in pair) or pair[0] == pair[1]:
            raise Problem("需要两个不同的正式分类正整数编号。")
        observed = {cid: self.reads.get(("classification", cid)) for cid in pair}
        if not all(observed.values()):
            raise Problem("请先用 read_classifications 完整读取本群两项正式分类，过长时用 read_material 补齐。")
        groups, enabled, incomplete = views.published_members(self.world, self.scope, pair=pair)
        if incomplete or any(cid not in groups or groups[cid]["version"] != observed[cid]["version"] for cid in pair):
            raise Problem("分类已变化、已停用或命中资料不完整，无法对比，请重新核对。", 409)
        self.compared_heads.update(observed)
        self.verify_comparisons()

        def head(cid):
            group = groups[cid]
            return dict(class_id=cid, name=redact_contacts(activity.safe_text(group["name"])), version=group["version"],
                        count=len(group["members"]))

        def section(ids, cid):
            samples = []
            for oid in sorted(ids)[:3]:
                row = groups[cid]["matches"][oid]
                title = redact_contacts(public_text(activity.safe_text(row["title"])))
                samples.append(dict(object_id=oid, kind=row["kind"], title=" ".join(title.split())[:64]))
            return dict(count=len(ids), samples=samples)

        left, right = (groups[cid]["members"] for cid in pair)
        return dict(left=head(pair[0]), right=head(pair[1]), shared=section(left & right, pair[0]),
                    left_only=section(left - right, pair[0]), right_only=section(right - left, pair[1]),
                    classification_search_enabled=enabled,
                    note="仅对比当前可见的词条、群梗、作品、章节和记录。交集不代表直接关系，样本不计已读，不能作为发布依据。")

    def read(self, tool, args):
        self._check()
        if tool not in READ_TOOLS:
            raise Problem("未知只读工具。")
        if tool == "read_material":
            return self.read_material(args)
        if not isinstance(args, dict):
            raise Problem("读取参数必须是对象。")
        if tool == "compare_classifications":
            return self._compare_classifications(args)
        if tool == _BOUNDARY:
            view, snap = self._boundary_view(args)
            self._check()
            result = self._stage(view, [])
            self.pending_readings[result["reading_receipt"]].update(boundary=snap, boundary_args=copy.deepcopy(args))
            return result
        if tool == "read_neighborhood":
            return semantic_tools.neighborhood(self.world, self.scope, args)
        if tool == "read_classification_queue":
            return semantic_tools.review_queue(self.world, self.scope, args)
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
        if self.defer_observation:
            for position, row in enumerate(result["data"][field]):
                if len(_dump(row)) <= 5000 and activity.public(row) == row:
                    continue
                version = row.get("version", row.get("head_version"))
                name = (row.get("definition") or {}).get("name") or row.get("title") or str(row[key])
                result["data"][field][position] = {
                    key: row[key], "version": version, "name": activity.safe_text(name)[:120],
                    "status": row.get("status"), "incomplete": True,
                    "continue_reading": {"tool": "read_material", "kind": kind, "id": row[key], "version": version}}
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
        pending_reads, pending_materials = {}, []
        for row in result["data"][field]:
            if row.get("incomplete"):
                continue
            snap = _snapshot(self.world, self.scope, kind, row[key])
            pending_reads[(kind, row[key])] = snap
            if self.defer_observation:
                material = self._material(kind, row[key])
                pending_materials.append((material, [{"field": f, "start": 0, "end": v["length"]}
                                                    for f, v in material["fields"].items()]))
        if _json_value(module.call_tool(self.world, tool, args, scope_set=self.scope)) != original:
            raise Problem("目录在读取时发生变化，请重新读取。", 409)
        self._check()
        if self.defer_observation:
            return self._stage(result, pending_materials)
        self.reads.update(pending_reads)
        return result

    def prepare(self, tool, args):
        self._check()
        if tool not in WRITE_TOOLS or not isinstance(args, dict) or len(_dump(args)) > 64000:
            raise Problem("工作稿工具或参数无效。")
        args = copy.deepcopy(args)
        allowed = {v["name"] for v in _SPECS[tool]["parameters"]} if tool in _SPECS else {
            "title", "rationale", "operations", "questions", "evidence_msg_uids"}
        if tool in semantic_tools.FIELDS:
            allowed = semantic_tools.FIELDS[tool] | {"rationale", "evidence_msg_uids"}
        if tool == "propose_record":
            allowed.add("observed_version")
        if set(args) - allowed:
            raise Problem("工作稿含有不支持的参数。")
        if args.get("definition") is not None and not isinstance(args["definition"], dict):
            raise Problem("定义必须是结构化对象。")
        reason = args.get("rationale")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 2000:
            if tool in semantic_tools.WRITE:
                raise semantic_tools.FormatIssue("缺少有效的顶层 rationale 文本，请与其他字段一并提交完整建议。")
            raise Problem("请给出本次建议的理由（1–2000字）。")
        raw = args.get("evidence_msg_uids", [])
        if not isinstance(raw, list) or len(raw) > 32 or any(not isinstance(v, str) or v not in self.allowed_uids for v in raw):
            raise Problem("只能引用本任务已核对的原话，单稿最多32条。", 403)
        evidence = [_message(self.world, self.scope.group_scope_id, uid) for uid in dict.fromkeys(raw)]
        observed = []
        boundary, selected = None, None
        if tool == "propose_semantic_classification" and args.get("target_class_id") is not None:
            cid = _id(args["target_class_id"], "分类编号")
            entry = self.boundary_reads.get(cid)
            if entry and entry[0] != self.reads.get(("classification", cid)):
                boundary, selected = entry

        def seen(kind, ident, version=None):
            ident = _id(ident, "目标")
            old = self.reads.get((kind, ident))
            if kind == "classification" and boundary and ident == boundary["id"]:
                old = boundary
            if old is None or (version is not None and old["version"] != _id(version, "已读版本")):
                if tool == "propose_semantic_classification" and kind == "classification":
                    raise Problem("请用 read_classification_boundary 核对分类边界和要修订的旧判断，再按返回的版本提交。")
                raise Problem("请先完整读取目标及其准确版本。")
            if _snapshot(self.world, self.scope, kind, ident) != old:
                raise Problem("目标在读取后已变化，请重新读取。", 409)
            if old not in observed:
                observed.append(old)
            return old["version"]

        changed = None
        if tool == "propose_semantic_classification":
            kind, action = "classification", "publish"
            p, changed = semantic_tools.semantic_class(self.world, self.scope, args, seen, boundary_ids=selected)
        elif tool == "propose_class_connection":
            kind, action = "classification", "publish"
            p = semantic_tools.class_connection(self.world, self.scope, args, seen)
        elif tool == "propose_relation":
            kind = "relation"
            p = semantic_tools.relation(self.world, self.scope, args, seen, evidence)
            action = {"add":"create_relation", "edit":"revise_relation", "remove":"remove_relation"}[p["mode"]]
        elif tool in ("propose_classification", "propose_field_template"):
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
        if kind == "classification" and tool not in semantic_tools.WRITE and action in ("publish", "merge", "split"):
            semantic_tools.protect_metadata(self.world, self.scope, p)
        item = {"schema_version": VERSION, "kind": kind, "action": action,
            "account": self.scope.account_scope_id, "group": self.scope.group_scope_id,
            "binding": binding(self.world, self.scope), "task_id": self.task_id,
            "payload": p, "rationale": reason.strip(), "evidence": evidence,
            "observed": observed, "title": str(args.get("title") or (args.get("definition") or {}).get("name") or TOOLS[tool])[:200]}
        if changed:
            decisions = p["definition"]["semantic"]["decisions"]
            item["semantic"] = dict(changed=changed, decisions=[
                {k: d[k] for k in ("object_id", "version", "verdict")} for d in decisions if d["object_id"] in changed])
            item["title"] = p["definition"]["name"]
        elif tool == "propose_class_connection":
            item["class_connection"] = {"class_id":args["class_id"], "target_class_id":args["target_class_id"],
                                        "mode":args["mode"]}
            item["title"] = p["definition"]["name"] + (" · 关联分类" if args["mode"] == "set" else " · 解除分类联系")
        elif kind == "relation":
            item["title"] = semantic_tools.describe_relation(
                _preview(self.world, self.index, self.scope, item, guard=self.guard))
        item["id"] = _digest(item)[:32]
        if kind == "field_template" and len(evidence) > 8:
            raise Problem("模板工作稿最多8条不同的原话依据，请选择后重新准备。")
        # prepare() already computed a full reorganization preview and checked the
        # binding again after trial. Human preview, restore and save still rerun it.
        if kind == "reorganization":
            preview = p["preview"]
        elif kind == "relation":
            preview = {"summary": item["title"]}
        else:
            preview = _preview(self.world, self.index, self.scope, item, guard=self.guard)
        item["summary"] = str(preview.get("summary") or "已准备建议，尚未送审或应用。")[:600]
        if changed:
            counts = [sum(d["verdict"] == key for d in item["semantic"]["decisions"])
                      for key in ("include", "exclude", "defer")]
            item["summary"] = "本次纳入 {} 条，排除 {} 条，待核对 {} 条。尚未送审。".format(*counts)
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
    keys = ("id", "kind", "action", "title", "rationale", "summary", "semantic", "class_connection")
    return {k: copy.deepcopy(item[k]) for k in keys if k in item} | {
        "status": "draft", "evidence_count": len(item["evidence"]),
        "review_required": item["kind"] == "classification" and item["action"] != "retire"}


def _fingerprint(item, preview):
    if item["kind"] == "relation":
        # Other drafts are advisory. The domain fingerprint covers both endpoints and evidence.
        preview = {k: v for k, v in preview.items() if k != "impact"}
    return _digest([item["state_digest"], _stable(preview)])


def preview_item(world, index, scope, item):
    _validate(world, scope, item)
    preview = _preview(world, index, scope, item)
    _validate(world, scope, item)
    return {"item": public_item(item), "preview": preview,
            "fingerprint": _fingerprint(item, preview),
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


def submit_item(world, index, scope, item, *, run_id, actor_id="", review=None, confirm=None):
    """Human only. A caller confirming a preview uses the same live result as the writer."""
    if not world.in_transaction:
        raise Problem("工作稿提交需要人工操作事务。", 409)
    found = find_submission(world, scope, item, run_id=run_id)
    if found:
        return found
    kind, action, p = item["kind"], item["action"], item["payload"]
    common = {"account_scope_id": scope.account_scope_id, "group_scope_id": scope.group_scope_id}
    write = {"run_id": run_id, "actor_id": actor_id, "rationale": item["rationale"]}
    if kind != "reorganization":
        checked = preview_item(world, index, scope, item)
        preview = checked["preview"]
        if confirm is not None:
            confirm(checked["fingerprint"], checked["review_required"])
    if kind == "reorganization":
        from . import task_reorganization
        _validate(world, scope, item)

        def confirm_handoff(verified):
            # Recheck all observed objects and direct evidence after trial, including
            # items outside the merge itself. Never trust a client-supplied preview.
            _validate(world, scope, item)
            if confirm is not None:
                confirm(_fingerprint(item, verified), False)

        result = task_reorganization.save_candidate(world, index, scope, p,
            task_ref=item["task_id"] + ":" + item["id"], task_id=item["task_id"], actor_id=actor_id,
            confirm_preview=confirm_handoff)
    elif kind == "relation":
        try:
            result = relation_changes.submit(world, scope, p, fingerprint=preview["fingerprint"], run_id=run_id)
        except relation_changes.RelationError as exc:
            raise Problem(activity.safe_text(str(exc)), exc.status) from None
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
