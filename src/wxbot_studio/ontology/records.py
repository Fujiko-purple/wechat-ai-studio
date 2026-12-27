"""ontology.records · 通用 record 的模板校验、受审提案与读取诊断。

record 使用既有 objects 身份/版本/作用域/outbox/audit，只在 records 子表保存
template_id、template_version、title、summary 与经字段模板严格校验的 values。
不执行模板表达式，不生成 DDL，不跨账号/群扩权，不物理删除。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
from datetime import datetime
from typing import Any, Mapping

from . import field_templates as ft
from . import scope_policy as sp
from . import proposals as proposals_mod
from . import repo

TITLE_MAX = 200
SUMMARY_MAX = 2000

#: 受审模板升级在 update_object payload.fields 内的绑定键（不新增 action_type/DDL）。
UPGRADE_BINDING_KEY = "record_upgrade"
_UPGRADE_BINDING_KEYS = ("record_id", "account_scope_id", "group_scope_id", "template_id",
                         "from_template_version", "to_template_version")


class RecordError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_record", status: int = 422, detail: Any = None):
        self.code = code
        self.status = int(status)
        self.detail = detail or {}
        super().__init__(message)


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RecordError("记录值无法序列化为 JSON：" + str(exc), code="values_not_serializable") from exc


def _loads(value: Any):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (TypeError, ValueError):
        return None


def tables_ready(conn) -> bool:
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:
        return False
    return {"objects", "records", "field_templates", "field_template_versions"} <= names


def _int(value: Any, where: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RecordError(where + " 必须是 >= " + str(minimum) + " 的整数", code="schema_invalid", detail={"field": where})
    return int(value)


def _clean_title(value: Any) -> str:
    if not isinstance(value, str):
        raise RecordError("title 必须是文本", code="invalid_title", detail={"field": "title"})
    text = value.strip()
    if not text:
        raise RecordError("title 不能为空", code="invalid_title", detail={"field": "title"})
    if len(text) > TITLE_MAX:
        raise RecordError("title 不能超过 " + str(TITLE_MAX) + " 字", code="invalid_title", detail={"field": "title"})
    if "\x00" in text:
        raise RecordError("title 含有无效字符", code="invalid_title", detail={"field": "title"})
    return text


def _clean_summary(value: Any) -> str:
    if not isinstance(value, str):
        raise RecordError("summary 必须是文本（可为空字符串）", code="invalid_summary", detail={"field": "summary"})
    text = value.strip()
    if len(text) > SUMMARY_MAX:
        raise RecordError("summary 不能超过 " + str(SUMMARY_MAX) + " 字", code="invalid_summary", detail={"field": "summary"})
    if "\x00" in text:
        raise RecordError("summary 含有无效字符", code="invalid_summary", detail={"field": "summary"})
    return text


def _ref_error(code: str, field: str, message: str, **extra) -> RecordError:
    detail = {"field": field, **extra}
    return RecordError(message, code=code, detail=detail)


def _clean_object_ref(conn, spec: dict[str, Any], value: Any, *, field: str, scope_id: int,
                      account_scope_id: int | None, check_refs: bool) -> int:
    version_hint = None
    if isinstance(value, Mapping):
        if set(value) - {"object_id", "version"} or "object_id" not in value:
            raise _ref_error("invalid_object_ref", field, field + " 必须是对象编号或 {object_id, version}")
        raw_id = value.get("object_id")
        if "version" in value:
            raw_v = value["version"]
            if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v < 1:
                raise _ref_error("invalid_object_ref", field, field + ".version 无效")
            version_hint = int(raw_v)
    else:
        raw_id = value
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
        raise _ref_error("invalid_object_ref", field, field + " 必须是正整数对象编号")
    oid = int(raw_id)
    if not check_refs:
        return oid
    row = conn.execute("SELECT o.object_type,o.scope_id,o.status,o.version FROM objects o WHERE o.id=?", (oid,)).fetchone()
    if row is None:
        raise _ref_error("object_ref_not_found", field, field + " 指向的对象不存在：" + str(oid), object_id=oid)
    if version_hint is not None and int(row[3]) != version_hint:
        raise _ref_error("object_ref_version_mismatch", field, field + " 指向的对象版本已变化", object_id=oid,
                         expected_version=version_hint, current_version=int(row[3]))
    if str(row[2]) != sp.ACTIVE:
        raise _ref_error("object_ref_archived", field, field + " 不能引用已归档对象：" + str(oid), object_id=oid)
    if str(row[0]) not in spec["constraints"]["kinds"]:
        raise _ref_error("object_ref_kind_denied", field, field + " 的对象类型不在允许范围", object_id=oid,
                         object_type=str(row[0]), allowed=list(spec["constraints"]["kinds"]))
    # 可见性：record 所在群的账号/群/Global 可读集合；绝不因模板得到跨群范围。
    try:
        gid = repo.global_scope_id(conn)
        account = int(account_scope_id) if account_scope_id is not None else int(scope_id)
        readable = sp.resolve_scope_set(gid if gid is not None else scope_id, account, int(scope_id))
        decision = sp.check_readable(readable, int(row[1]), str(row[2]))
    except Exception:
        decision = sp.Decision(False, "scope_unavailable", "无法核对对象可见性")
    if not decision:
        raise _ref_error("object_ref_scope_denied", field, field + " 引用了当前账号/群不可见的对象：" + str(oid), object_id=oid)
    return oid


def _clean_scalar(conn, spec: dict[str, Any], value: Any, *, field: str, scope_id: int | None,
                  account_scope_id: int | None, check_refs: bool) -> Any:
    kind = spec["type"]
    c = spec["constraints"]
    required = bool(spec.get("required"))
    if kind == "text":
        if not isinstance(value, str):
            raise _ref_error("invalid_text", field, field + " 必须是文本")
        text = value.strip()
        if required and not text:
            raise _ref_error("text_empty", field, field + " 是必填文本，不能为空")
        if "\x00" in text:
            raise _ref_error("invalid_text", field, field + " 含有无效字符")
        if len(text) < int(c.get("min_len", 0)):
            raise _ref_error("text_too_short", field, field + " 少于 " + str(c["min_len"]) + " 字")
        if len(text) > int(c.get("max_len", 2000)):
            raise _ref_error("text_too_long", field, field + " 超过 " + str(c["max_len"]) + " 字")
        return text
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise _ref_error("invalid_number", field, field + " 必须是有限数值")
        number = int(value) if isinstance(value, int) else float(value)
        if c.get("min") is not None and number < c["min"]:
            raise _ref_error("number_out_of_range", field, field + " 小于最小值 " + str(c["min"]))
        if c.get("max") is not None and number > c["max"]:
            raise _ref_error("number_out_of_range", field, field + " 大于最大值 " + str(c["max"]))
        return number
    if kind == "boolean":
        if not isinstance(value, bool):
            raise _ref_error("invalid_boolean", field, field + " 必须是布尔值")
        return value
    if kind == "datetime":
        if not isinstance(value, str):
            raise _ref_error("invalid_datetime", field, field + " 必须是 ISO8601 日期时间文本")
        text = value.strip()
        if not 4 <= len(text) <= 64:
            raise _ref_error("invalid_datetime", field, field + " 不是可解析的 ISO8601 日期时间")
        try:
            datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise _ref_error("invalid_datetime", field, field + " 不是可解析的 ISO8601 日期时间") from exc
        return text
    if kind == "enum":
        if not isinstance(value, str):
            raise _ref_error("invalid_enum", field, field + " 必须是枚举文本")
        text = value.strip()
        if text not in c["values"]:
            raise _ref_error("invalid_enum", field, field + " 不在允许的枚举值中", allowed=list(c["values"]))
        return text
    if kind == "object_ref":
        if scope_id is None:
            raise _ref_error("invalid_object_ref", field, field + " 需要记录作用域才能验证引用")
        return _clean_object_ref(conn, spec, value, field=field, scope_id=scope_id,
                                 account_scope_id=account_scope_id, check_refs=check_refs)
    raise _ref_error("invalid_value_type", field, "不支持的字段类型：" + str(kind))


def validate_values(conn, definition: Mapping[str, Any], values: Any, *, scope_id: int,
                    account_scope_id: int | None = None, check_refs: bool = True) -> dict[str, Any]:
    """按字段模板校验并归一 values；拒绝未知字段、缺失必填、错误类型和越权引用。"""
    normalized_def = ft.normalize_definition(definition)
    if not isinstance(values, Mapping):
        raise RecordError("values 必须是 JSON 对象", code="values_not_object", detail={"field": "values"})
    fields = normalized_def["fields"]
    by_name = {f["name"]: f for f in fields}
    unknown = sorted(set(values) - set(by_name))
    if unknown:
        raise RecordError("values 含有模板未定义字段：" + ", ".join(unknown), code="unknown_value_field",
                          detail={"unknown_fields": unknown})
    missing = [f["name"] for f in fields if f["required"] and f["name"] not in values]
    if missing:
        raise RecordError("缺少必填字段：" + ", ".join(missing), code="missing_required_value",
                          detail={"missing_fields": missing})
    out: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    for spec in fields:
        name = spec["name"]
        if name not in values:
            continue
        value = values[name]
        try:
            if spec["type"] == "list":
                if not isinstance(value, list):
                    raise _ref_error("invalid_list", name, name + " 必须是有界同类型数组")
                if len(value) > int(spec["constraints"]["max_items"]):
                    raise _ref_error("list_too_long", name, name + " 超过 " + str(spec["constraints"]["max_items"]) + " 项")
                item_spec = {"type": spec["constraints"]["item_type"], "required": False,
                             "constraints": {k: v for k, v in spec["constraints"].items()
                                             if k not in ("item_type", "max_items")}}
                cleaned = []
                for index, item in enumerate(value):
                    try:
                        cleaned.append(_clean_scalar(conn, item_spec, item, field=name + "[" + str(index) + "]",
                                                     scope_id=scope_id, account_scope_id=account_scope_id,
                                                     check_refs=check_refs))
                    except RecordError as exc:
                        detail = dict(exc.detail); detail["field"] = name; detail["index"] = index
                        raise RecordError(name + "[" + str(index) + "]：" + str(exc), code=exc.code, detail=detail) from exc
                out[name] = cleaned
            else:
                out[name] = _clean_scalar(conn, spec, value, field=name, scope_id=scope_id,
                                          account_scope_id=account_scope_id, check_refs=check_refs)
        except RecordError as exc:
            errors.append({"field": name, "code": exc.code, "message": str(exc), **({"index": exc.detail["index"]} if "index" in exc.detail else {})})
    if errors:
        first = errors[0]
        raise RecordError("记录字段校验失败：" + "；".join(e["message"] for e in errors[:4]),
                          code=first["code"], detail={"errors": errors})
    return out


# ── 绑定与字段归一 ─────────────────────────────────────────────────────────


def _scope_type(conn, scope_id: int) -> str | None:
    row = conn.execute("SELECT scope_type FROM scopes WHERE id=?", (int(scope_id),)).fetchone()
    return None if row is None else str(row[0])


def _require_group_scope(conn, scope_id: int) -> None:
    st = _scope_type(conn, scope_id)
    if st is None:
        raise RecordError("作用域不存在：scope_id=" + str(scope_id), code="scope_not_found", status=404)
    if st != sp.GROUP:
        raise RecordError("通用记录只能落在群作用域，不能写入账号或 Global。", code="record_scope_must_be_group", status=403)


def _template_rows(conn, template_id: int, template_version: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    head = conn.execute(
        "SELECT template_id,account_scope_id,group_scope_id,head_version,created_at,updated_at"
        " FROM field_templates WHERE template_id=?", (int(template_id),),
    ).fetchone()
    if head is None:
        return None, None, None
    version = conn.execute(
        "SELECT template_id,version,definition_json,status,action,previous_version,actor,created_at,reason,"
        "proposal_id,restore_from_version FROM field_template_versions WHERE template_id=? AND version=?",
        (int(template_id), int(template_version)),
    ).fetchone()
    return dict(head), (dict(version) if version is not None else None), None


def _parse_definition(version_row: dict[str, Any] | None):
    if version_row is None:
        return None, "template_version_unknown"
    try:
        return ft.normalize_definition(_loads(version_row.get("definition_json"))), None
    except (ft.TemplateError, ValueError, TypeError) as exc:
        return None, "template_definition_corrupt"


def _load_binding(conn, template_id: Any, template_version: Any, *, scope_id: int,
                  account_scope_id: int | None, for_create: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    tid = _int(template_id, "template_id")
    tver = _int(template_version, "template_version")
    head, version, _ = _template_rows(conn, tid, tver)
    if head is None:
        raise RecordError("字段模板不存在：template_id=" + str(tid), code="template_not_found", status=404,
                          detail={"template_id": tid})
    if int(head["group_scope_id"]) != int(scope_id):
        raise RecordError("字段模板不属于当前群的记录范围。", code="template_scope_denied", status=403,
                          detail={"template_id": tid})
    if account_scope_id is not None and int(head["account_scope_id"]) != int(account_scope_id):
        raise RecordError("字段模板不属于当前账号。", code="template_scope_denied", status=403,
                          detail={"template_id": tid})
    if for_create:
        try:
            ft._binding(conn, int(head["account_scope_id"]), int(scope_id), require_active=True)
        except ft.TemplateError as exc:
            raise RecordError(str(exc), code=exc.code, status=exc.status, detail=exc.detail) from exc
        head_version_row = conn.execute(
            "SELECT version,status FROM field_template_versions WHERE template_id=? AND version=?",
            (tid, int(head["head_version"])),
        ).fetchone()
        if head_version_row is not None and str(head_version_row["status"]) == "retired":
            raise RecordError("字段模板已停用，不能新建记录；历史记录仍可读取。", code="template_retired", status=409,
                              detail={"template_id": tid, "head_version": int(head["head_version"])})
        if int(head["head_version"]) != tver:
            if version is None:
                raise RecordError("未知的字段模板版本：template_id=" + str(tid) + " v" + str(tver),
                                  code="template_version_unknown", status=422, detail={"template_id": tid, "template_version": tver})
            raise RecordError("新记录必须绑定模板当前有效版本 v" + str(head["head_version"]) + "，不接受旧版本 v" + str(tver),
                              code="template_version_stale", status=409,
                              detail={"template_id": tid, "template_version": tver, "current_version": int(head["head_version"])})
    if version is None:
        raise RecordError("未知的字段模板版本：template_id=" + str(tid) + " v" + str(tver),
                          code="template_version_unknown", status=409, detail={"template_id": tid, "template_version": tver})
    definition, problem = _parse_definition(version)
    if problem:
        raise RecordError("绑定的字段模板版本损坏：" + problem, code=problem, status=503,
                          detail={"template_id": tid, "template_version": tver})
    return head, version, definition


def normalize_create_fields(conn, scope_id: Any, fields: Any) -> dict[str, Any]:
    """服务端校验 record 创建字段，返回可落库的规范字段。"""
    if not isinstance(fields, Mapping):
        raise RecordError("record 的 fields 必须是对象", code="invalid_record", detail={"field": "fields"})
    scope = _int(scope_id, "scope_id")
    _require_group_scope(conn, scope)
    allowed = {"template_id", "template_version", "title", "summary", "values"}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise RecordError("record 不接受这些字段：" + ", ".join(unknown), code="unknown_record_field",
                          detail={"unknown_fields": unknown})
    missing = [k for k in ("template_id", "template_version", "title", "summary", "values") if k not in fields]
    if missing:
        raise RecordError("record 缺少必填字段：" + ", ".join(missing), code="missing_record_field",
                          detail={"missing_fields": missing})
    head, version, definition = _load_binding(conn, fields["template_id"], fields["template_version"],
                                             scope_id=scope, account_scope_id=None, for_create=True)
    title = _clean_title(fields["title"])
    summary = _clean_summary(fields["summary"])
    values = validate_values(conn, definition, fields["values"], scope_id=scope,
                             account_scope_id=int(head["account_scope_id"]), check_refs=True)
    return {"template_id": int(head["template_id"]), "template_version": int(version["version"]),
            "title": title, "summary": summary, "values": values}


def _record_row(conn, record_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT object_id,object_type,scope_id,template_id,template_version,title,summary,values_json"
        " FROM records WHERE object_id=?", (int(record_id),),
    ).fetchone()
    if row is None:
        raise RecordError("通用记录不存在：object_id=" + str(record_id), code="record_not_found", status=404,
                          detail={"record_id": int(record_id)})
    return dict(row)


def normalize_update_fields(conn, record_id: Any, fields: Any, *, allow_upgrade: bool = False) -> dict[str, Any]:
    rid = _int(record_id, "record_id")
    if not isinstance(fields, Mapping) or not fields:
        raise RecordError("record 更新必须给出至少一个字段", code="invalid_record", detail={"field": "fields"})
    if UPGRADE_BINDING_KEY in fields:
        # 普通更新（preview_update / repo.update_object 普通路径）显式关闭升级分支。
        if not allow_upgrade:
            raise RecordError("record 不允许更新这些字段：" + UPGRADE_BINDING_KEY, code="unknown_record_field",
                              detail={"unknown_fields": [UPGRADE_BINDING_KEY]})
        return normalize_upgrade_fields(conn, rid, fields)
    allowed = {"title", "summary", "values"}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise RecordError("record 不允许更新这些字段：" + ", ".join(unknown), code="unknown_record_field",
                          detail={"unknown_fields": unknown})
    row = _record_row(conn, rid)
    _require_group_scope(conn, int(row["scope_id"]))
    head, version, definition = _load_binding(conn, row["template_id"], row["template_version"],
                                             scope_id=int(row["scope_id"]), account_scope_id=None, for_create=False)
    out: dict[str, Any] = {}
    if "title" in fields:
        out["title"] = _clean_title(fields["title"])
    if "summary" in fields:
        out["summary"] = _clean_summary(fields["summary"])
    if "values" in fields:
        out["values"] = validate_values(conn, definition, fields["values"], scope_id=int(row["scope_id"]),
                                        account_scope_id=int(head["account_scope_id"]), check_refs=True)
    return out


# ── 同一 record 受审升级同一模板的新有效版本 ───────────────────────────────


def validate_upgrade_binding(value: Any) -> dict[str, int]:
    """校验并归一 record_upgrade 绑定：只接受六个精确整数键，拒绝额外字段、布尔与越权改绑。"""
    if not isinstance(value, Mapping):
        raise RecordError("record_upgrade 必须是对象", code="schema_invalid", detail={"field": UPGRADE_BINDING_KEY})
    unknown = sorted(set(value) - set(_UPGRADE_BINDING_KEYS))
    missing = [k for k in _UPGRADE_BINDING_KEYS if k not in value]
    if unknown or missing:
        raise RecordError("record_upgrade 必须且只能包含 " + ", ".join(_UPGRADE_BINDING_KEYS),
                          code="schema_invalid", detail={"unknown_fields": unknown, "missing_fields": missing})
    return {k: _int(value[k], UPGRADE_BINDING_KEY + "." + k) for k in _UPGRADE_BINDING_KEYS}




def upgrade_ownership(conn, record_id: Any) -> dict[str, Any]:
    """按库内真实归属返回升级涉及的管理范围（不信任客户端提交的绑定）。"""
    rid = _int(record_id, "record_id")
    row = conn.execute(
        "SELECT o.id,o.object_type,o.scope_id,o.status,o.version,r.template_id,r.template_version,"
        " t.account_scope_id,t.group_scope_id FROM objects o JOIN records r ON r.object_id=o.id"
        " JOIN field_templates t ON t.template_id=r.template_id WHERE o.id=?", (rid,),
    ).fetchone()
    if row is None or str(row["object_type"]) != "record":
        raise RecordError("通用记录不存在：object_id=" + str(rid), code="record_not_found", status=404,
                          detail={"record_id": rid})
    return {"record_id": rid, "object_scope_id": int(row["scope_id"]), "object_status": str(row["status"]),
            "object_version": int(row["version"]), "account_scope_id": int(row["account_scope_id"]),
            "group_scope_id": int(row["group_scope_id"]), "template_id": int(row["template_id"]),
            "template_version": int(row["template_version"])}


def inspect_upgrade_state(conn, record_id: Any, binding: Any) -> dict[str, Any]:
    """只读重验升级绑定与库内现状（预览、提案规范化、审批复核共用，不改任何行）。

    返回 binding/object/record/head/target_version/definition/source_definition。
    - 身份或载荷改绑：payload_action_mismatch（422）
    - 目标模板版本已变：template_version_stale；绑定源版本已变：template_binding_conflict；
      目标有效版本已停用：template_retired；目标等于当前绑定：template_version_current（409）
    """
    b = validate_upgrade_binding(binding)
    rid = _int(record_id, "record_id")
    if b["record_id"] != rid:
        raise RecordError("升级绑定的记录与目标记录不一致。", code="payload_action_mismatch", status=422,
                          detail={"record_id": rid, "binding_record_id": b["record_id"]})
    obj_row = conn.execute("SELECT id,object_type,scope_id,status,version FROM objects WHERE id=?", (rid,)).fetchone()
    if obj_row is None or str(obj_row["object_type"]) != "record":
        raise RecordError("通用记录不存在：object_id=" + str(rid), code="record_not_found", status=404,
                          detail={"record_id": rid})
    obj = dict(obj_row)
    if int(obj["scope_id"]) != b["group_scope_id"]:
        raise RecordError("升级绑定的群与记录所在群不一致。", code="payload_action_mismatch", status=422,
                          detail={"record_id": rid, "group_scope_id": b["group_scope_id"]})
    row = _record_row(conn, rid)
    head_row = conn.execute(
        "SELECT template_id,account_scope_id,group_scope_id,head_version FROM field_templates WHERE template_id=?",
        (b["template_id"],),
    ).fetchone()
    if head_row is None:
        raise RecordError("字段模板不存在：template_id=" + str(b["template_id"]), code="template_not_found", status=404,
                          detail={"template_id": b["template_id"]})
    head = dict(head_row)
    if (int(head["account_scope_id"]) != b["account_scope_id"]
            or int(head["group_scope_id"]) != b["group_scope_id"]
            or int(head["group_scope_id"]) != int(obj["scope_id"])):
        raise RecordError("升级绑定的账号或群不属于该模板。", code="payload_action_mismatch", status=422,
                          detail={"template_id": b["template_id"], "template_account_scope_id": int(head["account_scope_id"])})
    if int(row["template_id"]) != b["template_id"]:
        raise RecordError("只能升级到同一字段模板的新版本。", code="payload_action_mismatch", status=422,
                          detail={"record_template_id": int(row["template_id"]), "binding_template_id": b["template_id"]})
    if str(obj["status"]) != sp.ACTIVE:
        raise RecordError("记录已归档，不能修改；历史仍可读取。", code="object_archived", status=409)
    from_v, to_v = int(b["from_template_version"]), int(b["to_template_version"])
    if int(row["template_version"]) != from_v:
        raise RecordError("记录的模板绑定已变化：提案基于 v" + str(from_v) + "，当前绑定 v" + str(row["template_version"]),
                          code="template_binding_conflict", status=409,
                          detail={"expected_from_template_version": from_v,
                                  "current_template_version": int(row["template_version"])})
    head_v = int(head["head_version"])
    if to_v == from_v:
        raise RecordError("记录已绑定模板 v" + str(from_v) + "；无需升级到同一版本。", code="template_version_current",
                          status=409, detail={"template_id": b["template_id"], "template_version": to_v, "current_head": head_v})
    if to_v < from_v or to_v != head_v:
        raise RecordError("目标模板版本不是当前有效 head：目标 v" + str(to_v) + "，当前 head v" + str(head_v),
                          code="template_version_stale", status=409,
                          detail={"template_id": b["template_id"], "target_template_version": to_v, "current_head": head_v})
    vrow = conn.execute(
        "SELECT template_id,version,definition_json,status,action,previous_version,actor,created_at,reason,"
        "proposal_id,restore_from_version FROM field_template_versions WHERE template_id=? AND version=?",
        (b["template_id"], to_v),
    ).fetchone()
    if vrow is None:
        raise RecordError("目标模板版本不存在：v" + str(to_v), code="template_version_stale", status=409,
                          detail={"template_id": b["template_id"], "target_template_version": to_v, "current_head": head_v})
    vrow = dict(vrow)
    if str(vrow["status"]) != "active":
        raise RecordError("目标模板版本不是有效版本（已停用），不能升级。", code="template_retired", status=409,
                          detail={"template_id": b["template_id"], "template_version": to_v, "status": str(vrow["status"])})
    definition, problem = _parse_definition(vrow)
    if problem:
        raise RecordError("目标字段模板版本损坏：" + problem, code=problem, status=503,
                          detail={"template_id": b["template_id"], "template_version": to_v})
    srow = conn.execute("SELECT definition_json,status FROM field_template_versions WHERE template_id=? AND version=?",
                        (b["template_id"], from_v)).fetchone()
    source_definition = None
    if srow is not None:
        try:
            source_definition = ft.normalize_definition(_loads(srow["definition_json"]))
        except (ft.TemplateError, ValueError, TypeError):
            source_definition = None
    return {"binding": b, "object": obj, "record": row, "head": head, "target_version": vrow,
            "definition": definition, "source_definition": source_definition}


def normalize_upgrade_fields(conn, record_id: Any, fields: Any) -> dict[str, Any]:
    """规范化受审升级 payload.fields：完整新状态（title/summary/values）+ 精确绑定。"""
    rid = _int(record_id, "record_id")
    if not isinstance(fields, Mapping):
        raise RecordError("record 升级 fields 必须是对象", code="invalid_record", detail={"field": "fields"})
    allowed = {"title", "summary", "values", UPGRADE_BINDING_KEY}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise RecordError("record 不允许更新这些字段：" + ", ".join(unknown), code="unknown_record_field",
                          detail={"unknown_fields": unknown})
    missing = [k for k in ("title", "summary", "values", UPGRADE_BINDING_KEY) if k not in fields]
    if missing:
        raise RecordError("模板升级必须给出完整的新状态和绑定，缺少：" + ", ".join(missing),
                          code="missing_record_field", status=422, detail={"missing_fields": missing})
    binding = validate_upgrade_binding(fields[UPGRADE_BINDING_KEY])
    state = inspect_upgrade_state(conn, rid, binding)
    values = validate_values(conn, state["definition"], fields["values"], scope_id=int(state["object"]["scope_id"]),
                             account_scope_id=int(binding["account_scope_id"]), check_refs=True)
    return {"title": _clean_title(fields["title"]), "summary": _clean_summary(fields["summary"]),
            "values": values, UPGRADE_BINDING_KEY: binding}


def _upgrade_evidence(conn, evidence_msg_uids: Any, group: int) -> list[dict[str, Any]]:
    """预览用来源校验：非空文本、去重、存在、必须属于记录所在群；不回显越权正文。"""
    if evidence_msg_uids is None:
        return []
    if not isinstance(evidence_msg_uids, (list, tuple)):
        raise RecordError("evidence_msg_uids 必须是数组", code="schema_invalid", status=422,
                          detail={"field": "evidence_msg_uids"})
    uids: list[str] = []
    for value in evidence_msg_uids:
        if not isinstance(value, str) or not value.strip():
            raise RecordError("evidence_msg_uids 的元素必须是非空字符串", code="schema_invalid", status=422,
                              detail={"field": "evidence_msg_uids"})
        uid = value.strip()
        if uid not in uids:
            uids.append(uid)
    uids = uids[:proposals_mod.MAX_EVIDENCE]
    if not uids:
        return []
    placeholders = ",".join("?" for _ in uids)
    rows = conn.execute("SELECT msg_uid,group_scope_id,content FROM messages WHERE msg_uid IN (" + placeholders + ")",
                        tuple(uids)).fetchall()
    by_uid = {str(row["msg_uid"]): row for row in rows}
    missing = [uid for uid in uids if uid not in by_uid]
    if missing:
        raise RecordError("证据消息不存在：" + ", ".join(missing), code="evidence_missing", status=422,
                          detail={"missing_msg_uids": missing})
    out: list[dict[str, Any]] = []
    for uid in uids:
        row = by_uid[uid]
        if row["group_scope_id"] is None or int(row["group_scope_id"]) != int(group):
            raise RecordError("证据消息不属于记录当前群范围：" + uid, code="evidence_scope_denied", status=403,
                              detail={"msg_uid": uid})
        out.append({"msg_uid": uid, "excerpt": str(row["content"] or "")[:proposals_mod.EXCERPT_MAX_CHARS]})
    return out


def _upgrade_sources(conn, record_id: int, group: int, evidence_msg_uids: Any) -> dict[str, Any]:
    """预览来源：本群已有 object_sources + 本次提供的证据；其他范围的既有来源只计数、不泄露正文。"""
    provided = _upgrade_evidence(conn, evidence_msg_uids, group)
    existing: list[dict[str, Any]] = []
    restricted = 0
    rows = conn.execute(
        "SELECT os.msg_uid,os.source_role,os.source_order,m.group_scope_id AS msg_group_scope_id,m.content AS content"
        " FROM object_sources os LEFT JOIN messages m ON m.msg_uid=os.msg_uid WHERE os.object_id=?"
        " ORDER BY os.source_order,os.msg_uid,os.source_role", (int(record_id),),
    ).fetchall()
    for row in rows:
        msg_group = row["msg_group_scope_id"]
        if msg_group is None or int(msg_group) != int(group):
            restricted += 1
            continue
        existing.append({"msg_uid": str(row["msg_uid"]), "source_role": str(row["source_role"]),
                         "excerpt": str(row["content"] or "")[:proposals_mod.EXCERPT_MAX_CHARS]})
    return {"existing": existing, "provided": provided, "restricted_existing": restricted}


def _upgrade_changes(before: Mapping[str, Any], after: Mapping[str, Any], target_definition: Mapping[str, Any],
                     source_definition: Mapping[str, Any] | None, from_version: int, to_version: int):
    old_values = before.get("values") if isinstance(before.get("values"), dict) else {}
    new_values = after["values"]
    target_fields = target_definition["fields"]
    target_names = {spec["name"] for spec in target_fields}
    source_by_name = {spec["name"]: spec for spec in (source_definition or {}).get("fields", [])}
    changes: list[dict[str, Any]] = []
    value_changes: list[dict[str, Any]] = []
    unchanged: list[str] = []

    def add(field: str, label: str, old: Any, new: Any, status: str) -> None:
        changes.append({"field": field, "label": label, "from": old, "to": new, "status": status})

    add("template_version", "模板版本", from_version, to_version, "changed")
    for name, label in (("title", "标题"), ("summary", "摘要")):
        old, new = before.get(name), after[name]
        if old != new:
            add(name, label, old, new, "changed")
    for spec in target_fields:
        name = spec["name"]; label = spec.get("label") or name
        old_present, new_present = name in old_values, name in new_values
        old, new = old_values.get(name), new_values.get(name)
        if old_present and not new_present:
            status = "removed"
        elif not old_present and new_present:
            status = "added"
        elif old_present and new_present and old != new:
            status = "changed"
        else:
            status = "unchanged"
        value_changes.append({"field": name, "label": label, "type": spec.get("type"), "status": status,
                              "from": old if old_present else None, "to": new if new_present else None})
        if status == "unchanged":
            unchanged.append(name)
        else:
            add("values." + name, label, old if old_present else None, new if new_present else None, status)
    for name in sorted(k for k in old_values if k not in target_names):
        spec = source_by_name.get(name) or {}
        label = spec.get("label") or name
        value_changes.append({"field": name, "label": label, "type": spec.get("type"), "status": "removed",
                              "from": old_values.get(name), "to": None})
        add("values." + name, label, old_values.get(name), None, "removed")
    return changes, value_changes, unchanged


def _upgrade_template_changes(source_definition: Mapping[str, Any] | None, target_definition: Mapping[str, Any],
                              from_version: int, to_version: int) -> dict[str, Any]:
    old_fields = {spec["name"]: spec for spec in (source_definition or {}).get("fields", [])}
    new_fields = {spec["name"]: spec for spec in target_definition["fields"]}
    added = [name for name in new_fields if name not in old_fields]
    removed = [name for name in old_fields if name not in new_fields]
    changed = [name for name in new_fields if name in old_fields and old_fields[name] != new_fields[name]]
    delta = ft.diff_definitions(source_definition, target_definition) if source_definition is not None else []
    return {"from_version": from_version, "to_version": to_version, "fields": delta,
            "added_fields": added, "removed_fields": removed, "changed_fields": changed}


def _upgrade_checksum(binding: Mapping[str, Any], fields: Mapping[str, Any], evidence_items: list[dict[str, Any]],
                      source_definition: Mapping[str, Any] | None, target_definition: Mapping[str, Any], *,
                      expected_version: int, before: Mapping[str, Any], impact: Mapping[str, Any]) -> str:
    """预览校验和：显式绑定对象基线版本、旧状态/影响差异、目标、证据（含摘录）与定义摘要。"""
    baseline = {"expected_version": int(expected_version),
                "title": before.get("title"), "summary": before.get("summary"),
                "values": before.get("values"),
                "template_id": before.get("template_id"), "template_version": before.get("template_version")}
    payload = {"v": "record-upgrade-preview-v2", "expected_version": int(expected_version),
               "baseline_digest": hashlib.sha256(_dumps(baseline).encode("utf-8")).hexdigest(),
               "impact_digest": hashlib.sha256(_dumps(dict(impact)).encode("utf-8")).hexdigest(),
               "binding": dict(binding), "fields": dict(fields),
               "evidence": [dict(item) for item in evidence_items],
               "source_definition_digest": ft.definition_digest(source_definition) if source_definition is not None else "",
               "target_definition_digest": ft.definition_digest(target_definition)}
    return hashlib.sha256(_dumps(payload).encode("utf-8")).hexdigest()


def preview_upgrade(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, record_id: int,
                    expected_version: int, target_template_version: int, values: Any,
                    title: Any = None, summary: Any = None, evidence_msg_uids: Any = None) -> dict[str, Any]:
    """预览同一 record 升级到同一模板的新有效版本：显式差异、校验、来源与校验和，不写库。"""
    account, group = _int(account_scope_id, "account_scope_id"), _int(group_scope_id, "group_scope_id")
    _require_management_binding(conn, account, group)
    rid = _int(record_id, "record_id")
    current = _record_in_scope(conn, rid, account, group)
    expected_var = _int(expected_version, "expected_version")
    if expected_var != int(current["object"]["version"]):
        raise RecordError("记录版本冲突：升级预览基于 v" + str(expected_var) + "，当前 v" + str(current["object"]["version"]),
                          code="version_conflict", status=409,
                          detail={"record_id": rid, "expected_version": expected_var,
                                  "current_version": int(current["object"]["version"])})
    rec = current["record"]; tid = int(rec["template_id"]); from_v = int(rec["template_version"])
    target = _int(target_template_version, "target_template_version")
    head_version = int(current["template"]["head_version"])
    if target == from_v:
        raise RecordError("记录已绑定模板 v" + str(from_v) + "；无需升级到同一版本。", code="template_version_current",
                          status=409, detail={"template_id": tid, "template_version": target, "current_head": head_version})
    if target != head_version:
        raise RecordError("目标模板版本不是当前有效 head：目标 v" + str(target) + "，当前 head v" + str(head_version),
                          code="template_version_stale", status=409,
                          detail={"template_id": tid, "target_template_version": target, "current_head": head_version})
    binding = {"record_id": rid, "account_scope_id": account, "group_scope_id": group, "template_id": tid,
               "from_template_version": from_v, "to_template_version": target}
    state = inspect_upgrade_state(conn, rid, binding)
    definition = state["definition"]; source_definition = state["source_definition"]
    new_title = _clean_title(rec["title"] if title is None else title)
    new_summary = _clean_summary(rec["summary"] if summary is None else summary)
    new_values = validate_values(conn, definition, values, scope_id=group, account_scope_id=account, check_refs=True)
    before = decode_record_row(rec)
    if not isinstance(before.get("values"), dict):
        raise RecordError("当前记录值损坏，不能直接升级；请先修复原记录。", code="values_corrupt", status=409,
                          detail={"record_id": rid})
    after = {"title": new_title, "summary": new_summary, "values": new_values}
    changes, value_changes, unchanged = _upgrade_changes(before, after, definition, source_definition, from_v, target)
    template_changes = _upgrade_template_changes(source_definition, definition, from_v, target)
    sources = _upgrade_sources(conn, rid, group, evidence_msg_uids)
    evidence_items = [{"msg_uid": item["msg_uid"], "excerpt": item.get("excerpt", "")}
                      for item in sources["provided"]]
    checksum = _upgrade_checksum(binding, after, evidence_items, source_definition, definition,
                                 expected_version=expected_var, before=before,
                                 impact={"changes": changes, "value_changes": value_changes,
                                         "template_changes": template_changes})
    warnings = ["升级后记录绑定模板 v" + str(target) + "；原绑定 v" + str(from_v) + "、旧值与历史审计保留可回查。"]
    if template_changes["removed_fields"]:
        warnings.append("新版本移除了旧字段：" + "、".join(template_changes["removed_fields"]) +
                        "；旧值不会被带入新版本，原值仍保留在升级前审计快照中。")
    if template_changes["added_fields"]:
        warnings.append("新版本新增字段：" + "、".join(template_changes["added_fields"]) + "；升级值已按新版本完整校验。")
    if template_changes["changed_fields"]:
        warnings.append("以下字段的标签、类型或约束有变化：" + "、".join(template_changes["changed_fields"]) + "；升级值已按新版本校验。")
    if sources["restricted_existing"]:
        warnings.append("有 " + str(sources["restricted_existing"]) + " 条既有来源属于其他范围，未在预览中展示其原文。")
    return {
        "ok": True, "action": "record_upgrade", "record_action": "upgrade",
        "record_id": rid, "scope_id": group, "account_scope_id": account, "group_scope_id": group,
        "expected_version": expected_var, "to_version": expected_var + 1,
        "binding": binding,
        "template": {"template_id": tid, "from_version": from_v, "to_version": target, "version": target,
                     "name": definition["name"], "description": definition.get("description", ""),
                     "definition": definition, "status": str(state["target_version"]["status"]),
                     "target_is_head": True, "account_scope_id": account, "group_scope_id": group},
        "fields": after, "changes": changes, "value_changes": value_changes, "unchanged_fields": unchanged,
        "template_changes": template_changes,
        "validation": {"ok": True, "target_fields": [spec["name"] for spec in definition["fields"]],
                       "value_count": len(new_values), "refs_checked": True},
        "sources": sources, "warnings": warnings,
        "preview_checksum": checksum, "preview_token": checksum, "checksum_algorithm": "sha256",
    }


def submit_upgrade(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, record_id: int,
                   expected_version: int, target_template_version: int, values: Any,
                   preview_checksum: Any = None, title: Any = None, summary: Any = None,
                   rationale: str = "", evidence_msg_uids: Any = None, run_id: str | None = None,
                   preview_token: Any = None, actor_id: str = "") -> dict[str, Any]:
    """核对预览校验和后创建受审 update_object 提案。actor_id 仅为旧签名兼容，绝不写入提案/审计。"""
    preview = preview_upgrade(conn, scope_set_unused, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                              record_id=record_id, expected_version=expected_version,
                              target_template_version=target_template_version, values=values,
                              title=title, summary=summary, evidence_msg_uids=evidence_msg_uids)
    token = preview_checksum if preview_checksum not in (None, "") else preview_token
    if token in (None, ""):
        raise RecordError("请先预览升级影响与字段差异，再携带预览校验和送审。", code="preview_required", status=409)
    token_ok = False
    if isinstance(token, str):
        try:
            # 按 UTF-8/ASCII 字节比较：任意非 ASCII 文本只返回 False，不让 compare_digest 抛 TypeError。
            token_ok = hmac.compare_digest(token.encode("utf-8"), preview["preview_checksum"].encode("ascii"))
        except (TypeError, UnicodeError):
            token_ok = False
    if not token_ok:
        raise RecordError("预览校验和已失效（内容、记录版本或模板版本已变化），请重新预览。", code="preview_stale", status=409)
    account, group, rid = int(account_scope_id), int(group_scope_id), int(record_id)
    expected_var = int(expected_version)
    fields = {"title": preview["fields"]["title"], "summary": preview["fields"]["summary"],
              "values": preview["fields"]["values"], UPGRADE_BINDING_KEY: preview["binding"]}
    normalized_uids = [item["msg_uid"] for item in preview["sources"]["provided"]]
    evidence_items = [{"msg_uid": item["msg_uid"], "excerpt": item.get("excerpt", "")}
                      for item in preview["sources"]["provided"]]
    # 幂等键同时包含完整目标字段/绑定与归一后的证据（UID+摘录）：换证据重预览后即使目标、
    # 基线版本相同，也必须是独立提案（不能命中旧证据提案 created=False 冒充已收新来源）。
    key = _record_key("upgrade_record_template", account, group, rid, expected_var,
                      {"fields": fields, "evidence": evidence_items}, run_id)
    try:
        # 只有本受控送审分支（已核对预览校验和）才允许 update_object 承载 record_upgrade 绑定；
        # 普通 proposals.create 默认拒绝完整绑定，不能绕过预览与来源校验。
        result = proposals_mod.create(conn, action_type="update_object", target_object_id=rid,
                                      base_version=expected_var, payload={"fields": fields}, rationale=rationale,
                                      evidence_msg_uids=normalized_uids, run_id=run_id, idempotency_key=key,
                                      allow_record_upgrade=True)
    except proposals_mod.ProposalError as exc:
        raise RecordError(exc.message, code=exc.code, status=422, detail=exc.detail) from exc
    return {"ok": True, "kind": "record", "proposal_id": int(result.id), "created": bool(result.created),
            "review_status": str(result.review_status), "record_action": "upgrade", "preview": preview}



def serialize_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """把归一后的 record 字段转成 records 子表列值（values → values_json）。"""
    out = dict(fields)
    if "values" in out:
        out["values_json"] = _dumps(out.pop("values"))
    return out


def decode_record_row(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("values_json", "{}")
    parsed = _loads(raw)
    item["values"] = parsed if isinstance(parsed, dict) else None
    if not isinstance(parsed, dict):
        item["values_error"] = "values_json_invalid"
    return item


# ── 供 indexer / 页面使用的纯文本 ─────────────────────────────────────────


def flatten_value_parts(value: Any) -> list[str]:
    parts: list[str] = []
    if value is None or isinstance(value, bool):
        return parts
    if isinstance(value, str):
        if value.strip():
            parts.append(value.strip())
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return parts
        parts.append(str(value))
    elif isinstance(value, list):
        for item in value:
            parts.extend(flatten_value_parts(item))
    elif isinstance(value, dict):
        # 只容忍旧/坏数据里的 {object_id,version} 或嵌套值；不把结构当作可执行数据。
        if "object_id" in value:
            return parts
        for item in value.values():
            parts.extend(flatten_value_parts(item))
    return parts


def compose_text(row: Mapping[str, Any]) -> tuple[str, str]:
    header = str(row.get("title") or "").strip()
    parts: list[str] = []
    summary = str(row.get("summary") or "").strip()
    if summary:
        parts.append(summary)
    raw = row.get("values_json", row.get("values"))
    parsed = raw if isinstance(raw, dict) else _loads(raw)
    if isinstance(parsed, dict):
        for key in sorted(parsed):
            parts.extend(flatten_value_parts(parsed[key]))
    return header, "\n\n".join(parts)


# ── 读取诊断（未知模板版本/损坏值只读并告警） ──────────────────────────────


def describe_record(conn, record_id: int) -> dict[str, Any]:
    obj = conn.execute(
        "SELECT id,object_type,scope_id,status,version,created_at,updated_at FROM objects WHERE id=?",
        (int(record_id),),
    ).fetchone()
    if obj is None or str(obj["object_type"]) != "record":
        raise RecordError("通用记录不存在：object_id=" + str(record_id), code="record_not_found", status=404)
    obj = dict(obj)
    try:
        row = dict(conn.execute("SELECT * FROM records WHERE object_id=?", (int(record_id),)).fetchone())
    except TypeError:
        row = None
    if row is None:
        return {"object": obj, "record": None, "template": None, "values": None, "fields": [],
                "read_only": True, "warnings": ["记录缺少 record 子表行，无法按模板解释。"], "template_error": "record_row_missing"}
    warnings: list[str] = []
    read_only = str(obj["status"]) != sp.ACTIVE
    parsed_values = _loads(row.get("values_json"))
    raw_values = parsed_values if isinstance(parsed_values, dict) else None
    head = None; version_row = None
    try:
        head = conn.execute(
            "SELECT template_id,account_scope_id,group_scope_id,head_version"
            " FROM field_templates WHERE template_id=?", (int(row["template_id"]),),
        ).fetchone()
    except Exception:
        head = None
    template_info: dict[str, Any] = {
        "template_id": int(row["template_id"]), "template_version": int(row["template_version"]),
        "name": "", "description": "", "definition": None, "warnings": [], "upgrade_available": False,
    }
    if head is None:
        warnings.append("绑定的字段模板不存在（template_id=" + str(row["template_id"]) + "），本记录只读。")
        template_info["error"] = "template_not_found"
        return {"object": obj, "record": decode_record_row(row), "template": template_info,
                "values": raw_values, "values_raw": parsed_values, "fields": [],
                "read_only": True, "warnings": warnings, "template_error": "template_not_found"}
    head = dict(head)
    template_info["head_version"] = int(head["head_version"])
    template_info["account_scope_id"] = int(head["account_scope_id"])
    template_info["group_scope_id"] = int(head["group_scope_id"])
    if int(head["group_scope_id"]) != int(obj["scope_id"]):
        warnings.append("字段模板不属于记录所在群，本记录只读。")
        template_info["error"] = "template_scope_mismatch"
        return {"object": obj, "record": decode_record_row(row), "template": template_info,
                "values": raw_values, "values_raw": parsed_values, "fields": [],
                "read_only": True, "warnings": warnings, "template_error": "template_scope_mismatch"}
    vrow = conn.execute(
        "SELECT template_id,version,definition_json,status,action,previous_version,actor,created_at,reason,"
        "proposal_id,restore_from_version FROM field_template_versions WHERE template_id=? AND version=?",
        (int(row["template_id"]), int(row["template_version"])),
    ).fetchone()
    if vrow is None:
        warnings.append("绑定的字段模板版本不存在（template_id=" + str(row["template_id"]) +
                        " v" + str(row["template_version"]) + "），本记录只读，不能按猜测解释字段。")
        template_info["error"] = "template_version_unknown"
        return {"object": obj, "record": decode_record_row(row), "template": template_info,
                "values": raw_values, "values_raw": parsed_values, "fields": [],
                "read_only": True, "warnings": warnings, "template_error": "template_version_unknown"}
    vrow = dict(vrow)
    hrow = conn.execute("SELECT status FROM field_template_versions WHERE template_id=? AND version=?",
                         (int(head["template_id"]), int(head["head_version"]))).fetchone()
    head_status = str(hrow[0]) if hrow is not None else "unknown"
    template_info.update({"version": int(vrow["version"]), "status": str(vrow["status"]),
                          "retired": str(vrow["status"]) == "retired",
                          "template_retired": head_status == "retired", "head_status": head_status,
                          "is_current": int(vrow["version"]) == int(head["head_version"])})
    # 仅提示：同一模板存在更新的 active head，且记录仍 active。真正升级必须再走预览/送审/审批。
    template_info["upgrade_available"] = bool(
        str(obj["status"]) == sp.ACTIVE
        and int(head["head_version"]) > int(row["template_version"])
        and head_status == "active"
    )
    definition, problem = _parse_definition(vrow)
    if problem:
        warnings.append("绑定的字段模板版本定义损坏，本记录只读。" )
        template_info["error"] = problem
        return {"object": obj, "record": decode_record_row(row), "template": template_info,
                "values": raw_values, "values_raw": parsed_values, "fields": [],
                "read_only": True, "warnings": warnings, "template_error": problem}
    template_info.update({"name": definition["name"], "description": definition["description"],
                          "definition": definition})
    if not template_info.get("is_current"):
        warnings.append("模板已有更新版本；本记录继续按绑定的 v" + str(vrow["version"]) + " 解释。")
    if template_info.get("template_retired"):
        warnings.append("模板已停用；历史记录保留可读，不能再新建该模板记录。")
    try:
        if raw_values is None:
            raise RecordError("values_json 不是有效 JSON 对象", code="values_corrupt")
        normalized = validate_values(conn, definition, raw_values, scope_id=int(obj["scope_id"]),
                                     account_scope_id=int(head["account_scope_id"]), check_refs=False)
    except RecordError as exc:
        warnings.append("记录值不符合所绑定的模板版本，已只读保护：" + str(exc))
        template_info["error"] = "values_invalid"
        return {"object": obj, "record": decode_record_row(row), "template": template_info,
                "values": raw_values, "values_raw": parsed_values, "fields": [],
                "read_only": True, "warnings": warnings, "template_error": "values_invalid",
                "validation": exc.detail}
    fields_view = []
    for spec in definition["fields"]:
        name = spec["name"]
        value = normalized.get(name)
        fields_view.append({"name": name, "label": spec["label"], "type": spec["type"],
                            "required": spec["required"], "constraints": spec["constraints"],
                            "value": value})
    return {"object": obj, "record": dict(decode_record_row(row), values=normalized), "template": template_info,
            "values": normalized, "fields": fields_view, "read_only": read_only,
            "warnings": warnings, "template_error": None}


# ── 受审提案：preview / submit（record create/update/archive） ─────────────


def _record_key(action: str, account: int, group: int, target: int | None, base: int | None,
                payload: Any, run_id: str | None) -> str:
    raw = json.dumps({"v": 1, "action": action, "account": account, "group": group, "target": target,
                      "base": base, "payload": payload, "run": run_id or ""},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "record:" + hashlib.sha256(raw.encode()).hexdigest()


def _require_management_binding(conn, account: int, group: int, *, template_id: int | None = None) -> None:
    try:
        row = conn.execute(
            "SELECT a.enabled,g.enabled,ag.state FROM accounts a JOIN groups g ON g.scope_id=?"
            " JOIN account_groups ag ON ag.account_scope_id=a.scope_id AND ag.group_scope_id=g.scope_id"
            " WHERE a.scope_id=?", (int(group), int(account)),
        ).fetchone()
    except Exception as exc:
        raise RecordError("无法核对账号群范围", code="scope_denied", status=403) from exc
    if row is None or not int(row[0]) or not int(row[1]) or str(row[2]) != "active":
        raise RecordError("账号或群当前不可用", code="scope_denied", status=403)


def _record_in_scope(conn, record_id: int, account: int, group: int) -> dict[str, Any]:
    obj = conn.execute("SELECT id,object_type,scope_id,status,version FROM objects WHERE id=?", (int(record_id),)).fetchone()
    if obj is None or str(obj["object_type"]) != "record":
        raise RecordError("通用记录不存在：object_id=" + str(record_id), code="record_not_found", status=404)
    obj = dict(obj)
    row = _record_row(conn, int(record_id))
    if int(obj["scope_id"]) != int(group):
        raise RecordError("记录不在当前群范围。", code="scope_denied", status=403)
    head, _v, _def = _load_binding(conn, row["template_id"], row["template_version"], scope_id=int(group),
                                   account_scope_id=int(account), for_create=False)
    if str(obj["status"]) != sp.ACTIVE:
        raise RecordError("记录已归档，不能修改；历史仍可读取。", code="object_archived", status=409)
    return {"object": obj, "record": row, "template": head}


def preview_create(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                   template_id: int, template_version: int, title: Any, summary: Any, values: Any) -> dict[str, Any]:
    account, group = _int(account_scope_id, "account_scope_id"), _int(group_scope_id, "group_scope_id")
    _require_management_binding(conn, account, group)
    _require_group_scope(conn, group)
    head, version, definition = _load_binding(conn, template_id, template_version, scope_id=group,
                                             account_scope_id=account, for_create=True)
    normalized = {"template_id": int(head["template_id"]), "template_version": int(version["version"]),
                  "title": _clean_title(title), "summary": _clean_summary(summary),
                  "values": validate_values(conn, definition, values, scope_id=group,
                                            account_scope_id=account, check_refs=True)}
    return {"ok": True, "action": "record_create", "scope_id": group, "account_scope_id": account,
            "template": {"template_id": int(head["template_id"]), "version": int(version["version"]),
                         "name": definition["name"], "description": definition["description"],
                         "definition": definition, "status": str(version["status"])},
            "fields": normalized, "warnings": []}


def submit_create(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                  template_id: int, template_version: int, title: Any, summary: Any, values: Any,
                  rationale: str, evidence_msg_uids: Any = None, run_id: str | None = None,
                  actor_id: str = "") -> dict[str, Any]:
    preview = preview_create(conn, scope_set_unused, account_scope_id=account_scope_id,
                             group_scope_id=group_scope_id, template_id=template_id,
                             template_version=template_version, title=title, summary=summary, values=values)
    fields = preview["fields"]
    payload = {"object_type": "record", "scope_id": int(group_scope_id), "fields": fields}
    key = _record_key("create_object", int(account_scope_id), int(group_scope_id), None, None, fields, run_id)
    try:
        result = proposals_mod.create(conn, action_type="create_object", target_object_id=None, base_version=None,
                                      payload=payload, rationale=rationale, evidence_msg_uids=evidence_msg_uids,
                                      run_id=run_id, idempotency_key=key)
    except proposals_mod.ProposalError as exc:
        raise RecordError(exc.message, code=exc.code, status=422, detail=exc.detail) from exc
    return {"ok": True, "kind": "record", "proposal_id": int(result.id), "created": bool(result.created),
            "review_status": str(result.review_status), "record_action": "create", "preview": preview}


def preview_update(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, record_id: int,
                   expected_version: int, fields: Mapping[str, Any]) -> dict[str, Any]:
    account, group = _int(account_scope_id, "account_scope_id"), _int(group_scope_id, "group_scope_id")
    _require_management_binding(conn, account, group)
    rid = _int(record_id, "record_id")
    current = _record_in_scope(conn, rid, account, group)
    expected_var = _int(expected_version, "expected_version")
    if expected_var != int(current["object"]["version"]):
        raise RecordError("记录版本冲突：提案基于 v" + str(expected_var) + "，当前 v" + str(current["object"]["version"]),
                          code="version_conflict", status=409,
                          detail={"record_id": rid, "expected_version": expected_var,
                                  "current_version": int(current["object"]["version"])})
    normalized = normalize_update_fields(conn, rid, fields, allow_upgrade=False)
    before_row = decode_record_row(current["record"])
    changes = []
    for name in ("title", "summary", "values"):
        if name in normalized:
            changes.append({"field": name, "from": before_row.get(name), "to": normalized[name]})
    return {"ok": True, "action": "record_update", "record_id": rid, "scope_id": group,
            "account_scope_id": account, "expected_version": expected_var,
            "to_version": expected_var + 1, "fields": normalized, "changes": changes,
            "template": {"template_id": int(current["record"]["template_id"]),
                         "version": int(current["record"]["template_version"])}}


def submit_update(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, record_id: int,
                  expected_version: int, fields: Mapping[str, Any], rationale: str,
                  evidence_msg_uids: Any = None, run_id: str | None = None, actor_id: str = "") -> dict[str, Any]:
    preview = preview_update(conn, scope_set_unused, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                             record_id=record_id, expected_version=expected_version, fields=fields)
    normalized = preview["fields"]
    payload = {"fields": normalized}
    key = _record_key("update_object", int(account_scope_id), int(group_scope_id), int(record_id),
                      int(expected_version), normalized, run_id)
    try:
        result = proposals_mod.create(conn, action_type="update_object", target_object_id=int(record_id),
                                      base_version=int(expected_version), payload=payload, rationale=rationale,
                                      evidence_msg_uids=evidence_msg_uids, run_id=run_id, idempotency_key=key)
    except proposals_mod.ProposalError as exc:
        raise RecordError(exc.message, code=exc.code, status=422, detail=exc.detail) from exc
    return {"ok": True, "kind": "record", "proposal_id": int(result.id), "created": bool(result.created),
            "review_status": str(result.review_status), "record_action": "update", "preview": preview}


def preview_archive(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                    record_id: int, expected_version: int) -> dict[str, Any]:
    account, group = _int(account_scope_id, "account_scope_id"), _int(group_scope_id, "group_scope_id")
    _require_management_binding(conn, account, group)
    rid = _int(record_id, "record_id")
    current = _record_in_scope(conn, rid, account, group)
    expected_var = _int(expected_version, "expected_version")
    if expected_var != int(current["object"]["version"]):
        raise RecordError("记录版本冲突：提案基于 v" + str(expected_var) + "，当前 v" + str(current["object"]["version"]),
                          code="version_conflict", status=409,
                          detail={"record_id": rid, "expected_version": expected_var,
                                  "current_version": int(current["object"]["version"])})
    return {"ok": True, "action": "record_archive", "record_id": rid, "scope_id": group,
            "account_scope_id": account, "expected_version": expected_var, "to_version": expected_var + 1,
            "title": current["record"]["title"], "warnings": ["归档只改对象状态并保留全部历史，不物理删除。"]}


def submit_archive(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, record_id: int,
                   expected_version: int, rationale: str, evidence_msg_uids: Any = None,
                   run_id: str | None = None, actor_id: str = "") -> dict[str, Any]:
    preview = preview_archive(conn, scope_set_unused, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                              record_id=record_id, expected_version=expected_version)
    payload: dict[str, Any] = {}
    key = _record_key("archive_object", int(account_scope_id), int(group_scope_id), int(record_id),
                      int(expected_version), payload, run_id)
    try:
        result = proposals_mod.create(conn, action_type="archive_object", target_object_id=int(record_id),
                                      base_version=int(expected_version), payload=payload, rationale=rationale,
                                      evidence_msg_uids=evidence_msg_uids, run_id=run_id, idempotency_key=key)
    except proposals_mod.ProposalError as exc:
        raise RecordError(exc.message, code=exc.code, status=422, detail=exc.detail) from exc
    return {"ok": True, "kind": "record", "proposal_id": int(result.id), "created": bool(result.created),
            "review_status": str(result.review_status), "record_action": "archive", "preview": preview}
