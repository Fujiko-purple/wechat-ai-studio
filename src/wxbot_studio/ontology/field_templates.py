"""ontology.field_templates · 受审字段模板的纯规则、不可变版本与人工发布。

权威只存在 world：field_templates / field_template_versions。版本内容一经写入
不可修改；发布、停用、回退是人工审批落地的正式版本。这里不执行表达式、脚本或 DDL，
不调用模型，也不修改既有记录。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Iterable

from ..storage.schema_world import utc_now_iso
from . import proposals as proposals_mod
from . import repo

TEMPLATE_SCHEMA_VERSION = 1
PUBLISH_ACTION = "publish_field_template"
RETIRE_ACTION = "retire_field_template"
TEMPLATE_ACTIONS = (PUBLISH_ACTION, RETIRE_ACTION)

FIELD_TYPES = ("text", "number", "boolean", "datetime", "enum", "object_ref", "list")
SCALAR_TYPES = ("text", "number", "boolean", "datetime", "enum", "object_ref")
OBJECT_KINDS = ("member", "work", "chapter", "entity", "meme", "episode", "record")
MAX_FIELDS = 40
FIELD_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")

TOKEN_TTL_SECONDS = 900
_PREVIEW_SECRET = secrets.token_bytes(32)


class TemplateError(ValueError):
    def __init__(self, message: str, *, code: str = "schema_invalid", status: int = 422, detail: Any = None):
        self.code = code
        self.status = int(status)
        self.detail = detail or {}
        super().__init__(message)


class TemplateConflict(TemplateError):
    def __init__(self, message: str, *, code: str = "version_conflict", detail: Any = None):
        super().__init__(message, code=code, status=409, detail=detail)


@dataclass
class TemplateApproval:
    outcome: str
    code: str = ""
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


def _fail(message: str, *, code: str = "schema_invalid", detail: Any = None, status: int = 422):
    raise TemplateError(message, code=code, status=status, detail=detail)


def _clean_text(value: Any, where: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where + "必须是文本", detail={"field": where})
    text = value.strip()
    if required and not text:
        _fail(where + "不能为空", detail={"field": where})
    if len(text) > limit:
        _fail(where + "不能超过 " + str(limit) + " 字", detail={"field": where, "limit": limit})
    if any(ch == "\x00" for ch in text):
        _fail(where + "含有无效字符", detail={"field": where})
    return text


def _int_value(value: Any, where: str, low: int | None = None, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where + "必须是整数", detail={"field": where})
    if low is not None and value < low:
        _fail(where + "不能小于 " + str(low), detail={"field": where})
    if high is not None and value > high:
        _fail(where + "不能大于 " + str(high), detail={"field": where})
    return int(value)


def _finite(value: Any, where: str):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        _fail(where + "必须是有限数值", detail={"field": where})
    return int(value) if isinstance(value, int) else float(value)


def _normalize_constraints(kind: str, raw: Any, where: str) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        _fail(where + ".constraints 必须是对象", detail={"field": where + ".constraints"})
    keys = set(raw)
    if kind == "text":
        unknown = keys - {"min_len", "max_len"}
        if unknown:
            _fail(where + " 含不支持的文本约束：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
        min_len = _int_value(raw.get("min_len", 0), where + ".min_len", 0, 20000)
        max_len = _int_value(raw.get("max_len", 2000), where + ".max_len", 1, 20000)
        if min_len > max_len:
            _fail(where + " 的 min_len 不能大于 max_len", detail={"field": where})
        return {"min_len": min_len, "max_len": max_len}
    if kind == "number":
        unknown = keys - {"min", "max"}
        if unknown:
            _fail(where + " 含不支持的数值约束：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
        low = _finite(raw["min"], where + ".min") if raw.get("min") is not None else None
        high = _finite(raw["max"], where + ".max") if raw.get("max") is not None else None
        if low is not None and high is not None and low > high:
            _fail(where + " 的 min 不能大于 max", detail={"field": where})
        return {"min": low, "max": high}
    if kind in ("boolean", "datetime"):
        if keys:
            _fail(where + " 的 " + kind + " 字段不接受约束", detail={"field": where})
        return {}
    if kind == "enum":
        unknown = keys - {"values"}
        if unknown:
            _fail(where + " 含不支持的枚举约束：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
        values = raw.get("values")
        if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 50:
            _fail(where + ".values 必须是 1 到 50 项的文本数组", detail={"field": where + ".values"})
        out: list[str] = []
        for item in values:
            text = _clean_text(item, where + ".values 的枚举项", 80, required=True)
            if text in out:
                _fail(where + " 的枚举值不能重复：" + text, detail={"field": where + ".values"})
            out.append(text)
        return {"values": out}
    if kind == "object_ref":
        unknown = keys - {"kinds"}
        if unknown:
            _fail(where + " 含不支持的对象引用约束：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
        if "kinds" not in raw:
            return {"kinds": list(OBJECT_KINDS)}
        kinds = raw.get("kinds")
        if not isinstance(kinds, (list, tuple)) or not kinds or len(kinds) > len(OBJECT_KINDS):
            _fail(where + ".kinds 必须是非空的对象类型数组", detail={"field": where + ".kinds"})
        out = []
        for item in kinds:
            if item not in OBJECT_KINDS:
                _fail(where + ".kinds 不支持类型 " + repr(item), detail={"field": where + ".kinds"})
            if item not in out:
                out.append(item)
        return {"kinds": out}
    raise TemplateError("不支持的字段类型：" + repr(kind))


def _normalize_field(raw: Any, index: int) -> dict[str, Any]:
    where = "fields[" + str(index) + "]"
    if not isinstance(raw, Mapping):
        _fail(where + " 必须是对象", detail={"field": where})
    unknown = set(raw) - {"name", "label", "type", "required", "constraints"}
    if unknown:
        _fail(where + " 含不支持的键：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
    name = raw.get("name")
    if not isinstance(name, str) or not FIELD_NAME_RE.fullmatch(name):
        _fail(where + ".name 必须是 1 到 40 位小写字母、数字或下划线，且以字母开头", detail={"field": where + ".name"})
    label = _clean_text(raw.get("label"), where + ".label", 80, required=True)
    kind = raw.get("type")
    if kind not in FIELD_TYPES:
        _fail(where + ".type 只允许 " + " / ".join(FIELD_TYPES), detail={"field": where + ".type"})
    required = raw.get("required", False)
    if not isinstance(required, bool):
        _fail(where + ".required 必须是布尔值", detail={"field": where + ".required"})
    raw_constraints = raw.get("constraints", {})
    if not isinstance(raw_constraints, Mapping):
        _fail(where + ".constraints 必须是对象", detail={"field": where + ".constraints"})
    if kind == "list":
        # list 只允许有界同类型的标量列表，不允许嵌套 list / object。
        ckeys = set(raw_constraints)
        item_type = raw_constraints.get("item_type", "text")
        if item_type not in SCALAR_TYPES:
            _fail(where + ".constraints.item_type 只允许 " + " / ".join(SCALAR_TYPES), detail={"field": where + ".constraints.item_type"})
        max_items = _int_value(raw_constraints.get("max_items", 20), where + ".max_items", 1, 100)
        item_raw = {k: v for k, v in raw_constraints.items() if k not in ("item_type", "max_items")}
        item_constraints = _normalize_constraints(item_type, item_raw, where)
        normalized = {"item_type": item_type, "max_items": max_items, **item_constraints}
        allowed_item = set(item_constraints)
        unknown = ckeys - {"item_type", "max_items"} - allowed_item
        if unknown:
            _fail(where + " 含不支持的列表约束：" + ", ".join(sorted(map(str, unknown))), detail={"field": where})
    else:
        normalized = _normalize_constraints(kind, raw_constraints, where)
    return {"name": name, "label": label, "type": kind, "required": required, "constraints": normalized}


def normalize_definition(raw: Any) -> dict[str, Any]:
    """严格规范化字段模板 v1；拒绝任意表达式、脚本、SQL 或嵌套对象。"""
    if not isinstance(raw, Mapping):
        _fail("字段模板必须是 JSON 对象")
    unknown = set(raw) - {"schema_version", "name", "description", "fields"}
    if unknown:
        _fail("字段模板含不支持的字段：" + ", ".join(sorted(map(str, unknown))), detail={"unknown": sorted(map(str, unknown))})
    version = raw.get("schema_version", TEMPLATE_SCHEMA_VERSION)
    if isinstance(version, bool) or version != TEMPLATE_SCHEMA_VERSION:
        _fail("不支持的模板版本：" + repr(version), detail={"field": "schema_version"})
    name = _clean_text(raw.get("name"), "模板名称", 80, required=True)
    description = _clean_text(raw.get("description", ""), "模板说明", 1000)
    raw_fields = raw.get("fields")
    if not isinstance(raw_fields, (list, tuple)) or not 1 <= len(raw_fields) <= MAX_FIELDS:
        _fail("fields 必须是 1 到 " + str(MAX_FIELDS) + " 项的数组", detail={"field": "fields"})
    fields = []
    seen = set()
    for index, item in enumerate(raw_fields):
        field_item = _normalize_field(item, index)
        if field_item["name"] in seen:
            _fail("字段名不能重复：" + field_item["name"], detail={"field": field_item["name"]})
        seen.add(field_item["name"])
        fields.append(field_item)
    return {"schema_version": TEMPLATE_SCHEMA_VERSION, "name": name, "description": description, "fields": fields}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def definition_digest(definition: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()


def diff_definitions(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    old = {} if old is None else normalize_definition(old)
    new = normalize_definition(new)
    for key in ("name", "description"):
        if old.get(key) != new.get(key):
            changes.append({"field": key, "from": old.get(key), "to": new.get(key)})
    old_fields = {f["name"]: f for f in old.get("fields", [])}
    new_fields = {f["name"]: f for f in new.get("fields", [])}
    for name in new_fields:
        if name not in old_fields:
            changes.append({"field": "fields." + name, "from": None, "to": new_fields[name]})
    for name in old_fields:
        if name not in new_fields:
            changes.append({"field": "fields." + name, "from": old_fields[name], "to": None})
    for name in new_fields:
        if name in old_fields and old_fields[name] != new_fields[name]:
            changes.append({"field": "fields." + name, "from": old_fields[name], "to": new_fields[name]})
    return changes


def field_map(definition: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in normalize_definition(definition)["fields"]}


def usage_summary(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> dict[str, Any]:
    old_def = None if old is None else normalize_definition(old)
    new_def = normalize_definition(new)
    old_map = {} if old_def is None else {f["name"]: f for f in old_def["fields"]}
    new_map = {f["name"]: f for f in new_def["fields"]}
    warnings: list[str] = []
    removed = [n for n in old_map if n not in new_map]
    added = [n for n in new_map if n not in old_map]
    added_required = [n for n in added if new_map[n]["required"]]
    changed = [n for n in new_map if n in old_map and new_map[n] != old_map[n]]
    if removed:
        warnings.append("新版本移除了字段：" + "、".join(removed) + "；旧记录仍按旧版本保留这些值。")
    if added_required:
        warnings.append("新版本新增了必填字段：" + "、".join(added_required) + "；旧记录不会被自动判为缺失。")
    if changed:
        warnings.append("以下字段的标签、类型或约束有变化：" + "、".join(changed) + "；旧记录继续按原版本解释。")
    warnings.append("模板修改只新建版本，不静默更新或迁移旧记录；需要升级旧记录时应另提受审修改。")
    return {
        "auto_migrated_records": 0,
        "removed_fields": removed,
        "added_fields": added,
        "added_required_fields": added_required,
        "changed_fields": changed,
        "warnings": warnings,
    }


# ─────────────────────────────────────────────── 权威读取与发布 ──


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _loads(value: Any, fallback: Any = None):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


def _int(value: Any, where: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TemplateError(where + "必须是整数", detail={"field": where})
    if minimum is not None and value < minimum:
        raise TemplateError(where + "不能小于 " + str(minimum), detail={"field": where})
    return int(value)


def tables_ready(conn) -> bool:
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except (sqlite3.Error, AttributeError, TypeError):
        return False
    return {"field_templates", "field_template_versions", "records"} <= names


def _require_schema(conn) -> None:
    if not tables_ready(conn):
        raise TemplateError("字段模板功能尚未安装；普通检索不受影响。", code="template_unavailable", status=503)


def _binding(conn, account_scope_id: int, group_scope_id: int, *, require_active: bool = True) -> dict[str, Any]:
    account = _int(account_scope_id, "account_scope_id", minimum=1)
    group = _int(group_scope_id, "group_scope_id", minimum=1)
    row = conn.execute(
        """SELECT a.account_id,a.subject_wxid,a.display_name,a.enabled AS account_enabled,
                  g.wx_group_id,g.name AS group_name,g.enabled AS group_enabled,
                  ag.state AS relation_state
             FROM accounts a JOIN groups g ON g.scope_id=? JOIN account_groups ag
               ON ag.account_scope_id=a.scope_id AND ag.group_scope_id=g.scope_id
            WHERE a.scope_id=?""",
        (group, account),
    ).fetchone()
    if row is None:
        raise TemplateError("账号与群的授权关系不存在", code="scope_denied", status=403)
    item = dict(row)
    if require_active and (not int(item["account_enabled"]) or not int(item["group_enabled"]) or item["relation_state"] != "active"):
        raise TemplateError("账号或群当前不可用", code="scope_denied", status=403)
    return item


# ── 模板提案证据：服务端摘录、绑定与批准前重验 ─────────────────────────────

EVIDENCE_BINDING_KEY = "evidence_binding"


def _evidence_rows_for(conn, proposal_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT msg_uid,evidence_role,excerpt,source_order FROM proposal_evidence"
        " WHERE proposal_id=? ORDER BY source_order,msg_uid",
        (int(proposal_id),),
    ).fetchall()
    return [{"msg_uid": str(r["msg_uid"]), "evidence_role": str(r["evidence_role"]),
             "excerpt": str(r["excerpt"]), "source_order": int(r["source_order"])} for r in rows]


def _source_metadata(row) -> dict[str, Any]:
    content = str(row["content"] or "")
    return {
        "msg_uid": str(row["msg_uid"]),
        "group_scope_id": int(row["group_scope_id"]) if row["group_scope_id"] is not None else None,
        "sender_wxid": str(row["sender_wxid"] or ""),
        "sender_name": str(row["sender_name"] or ""),
        "msg_type": str(row["msg_type"] or ""),
        "ts_ms": int(row["ts_ms"] or 0),
        "created_at": str(row["created_at"] or ""),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


def _evidence_binding(conn, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """仅返回 uid 顺序与元数据摘要；不持久化完整原文。"""
    uids = [r["msg_uid"] for r in rows]
    sources: dict[str, dict[str, Any]] = {}
    if uids:
        placeholders = ",".join("?" for _ in uids)
        fetched = conn.execute(
            "SELECT msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at"
            " FROM messages WHERE msg_uid IN (" + placeholders + ")",
            tuple(uids),
        ).fetchall()
        sources = {str(r["msg_uid"]): _source_metadata(r) for r in fetched}
    projection = []
    for r in rows:
        projection.append({
            "msg_uid": r["msg_uid"],
            "evidence_role": r["evidence_role"],
            "excerpt": r["excerpt"],
            "source_order": int(r["source_order"]),
            "source": sources.get(r["msg_uid"]),
        })
    return {"uids": uids, "digest": hashlib.sha256(canonical_json(projection).encode("utf-8")).hexdigest()}


def _normalize_evidence(conn, group_scope_id: int, raw: Any) -> list[dict[str, Any]]:
    """规范模板提案证据：去重保序、最多 8 条、本群原消息、服务端规范摘录。"""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise TemplateError("evidence_msg_uids 必须是字符串数组", code="schema_invalid",
                            status=422, detail={"field": "evidence_msg_uids"})
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise TemplateError("evidence_msg_uids 的元素必须是非空字符串", code="schema_invalid",
                                status=422, detail={"field": "evidence_msg_uids"})
    uids: list[str] = []
    for value in raw:
        uid = value.strip()
        if uid in uids:
            continue
        if len(uids) >= proposals_mod.MAX_EVIDENCE:
            raise TemplateError("evidence_msg_uids 最多允许 8 条不同的证据消息", code="schema_invalid",
                                status=422, detail={"field": "evidence_msg_uids",
                                                   "max": proposals_mod.MAX_EVIDENCE})
        uids.append(uid)
    if not uids:
        return []
    placeholders = ",".join("?" for _ in uids)
    rows = conn.execute(
        "SELECT msg_uid,group_scope_id,content FROM messages WHERE msg_uid IN (" + placeholders + ")",
        tuple(uids),
    ).fetchall()
    by_uid = {str(r["msg_uid"]): r for r in rows}
    missing = [uid for uid in uids if uid not in by_uid]
    if missing:
        raise TemplateError("证据消息不存在或不属于本群。", code="evidence_missing",
                            status=422, detail={"missing_msg_uids": missing})
    out: list[dict[str, Any]] = []
    for order, uid in enumerate(uids):
        row = by_uid[uid]
        gid = row["group_scope_id"]
        if gid is None or int(gid) != int(group_scope_id):
            raise TemplateError("证据消息不存在或不属于本群。", code="evidence_missing",
                                status=422, detail={"msg_uid": uid})
        out.append({
            "msg_uid": uid,
            "evidence_role": proposals_mod.DEFAULT_EVIDENCE_ROLE,
            "excerpt": str(row["content"] or "")[:proposals_mod.EXCERPT_MAX_CHARS],
            "source_order": order,
        })
    return out


def _verify_proposal_evidence(conn, proposal_id: int, group_scope_id: int,
                              payload: Mapping[str, Any]) -> None:
    """批准事务内重验原证据、来源元数据摘要与绑定；兼容历史无证据提案。"""
    binding = payload.get(EVIDENCE_BINDING_KEY)
    rows = _evidence_rows_for(conn, proposal_id)
    if binding is not None:
        if not isinstance(binding, Mapping) or not isinstance(binding.get("uids"), list):
            raise TemplateConflict("提案证据绑定无效，不可发布。", code="evidence_changed")
        expected_uids = [str(uid) for uid in binding["uids"]]
        if ([r["msg_uid"] for r in rows] != expected_uids
                or len(rows) > proposals_mod.MAX_EVIDENCE):
            raise TemplateConflict("提案证据与原始绑定不一致，不可发布。", code="evidence_changed")
    if not rows:
        if binding is not None and _evidence_binding(conn, rows)["digest"] != str(binding.get("digest") or ""):
            raise TemplateConflict("提案证据与原始绑定不一致，不可发布。", code="evidence_changed")
        return
    if len(rows) > proposals_mod.MAX_EVIDENCE or any(
            r["evidence_role"] != proposals_mod.DEFAULT_EVIDENCE_ROLE for r in rows):
        raise TemplateConflict("提案证据角色或条数异常，不可发布。", code="evidence_changed")
    uids = [r["msg_uid"] for r in rows]
    placeholders = ",".join("?" for _ in uids)
    live_rows = conn.execute(
        "SELECT msg_uid,group_scope_id,content FROM messages WHERE msg_uid IN (" + placeholders + ")",
        tuple(uids),
    ).fetchall()
    live = {str(r["msg_uid"]): r for r in live_rows}
    for item in rows:
        uid = item["msg_uid"]
        current = live.get(uid)
        if current is None:
            raise TemplateConflict("提案原始证据消息已不存在，不可发布。",
                                   code="evidence_unavailable", detail={"msg_uid": uid})
        gid = current["group_scope_id"]
        if gid is None or int(gid) != int(group_scope_id):
            raise TemplateConflict("提案原始证据已不属于目标群，不可发布。",
                                   code="evidence_unavailable", detail={"msg_uid": uid})
        if str(current["content"] or "")[:proposals_mod.EXCERPT_MAX_CHARS] != item["excerpt"]:
            raise TemplateConflict("提案原始证据摘录已变化，不可发布。",
                                   code="evidence_changed", detail={"msg_uid": uid})
    if binding is not None and _evidence_binding(conn, rows)["digest"] != str(binding.get("digest") or ""):
        raise TemplateConflict("提案原始证据来源、发送人或时间已变化，不可发布。", code="evidence_changed")


def _template_head(conn, template_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT template_id,account_scope_id,group_scope_id,head_version,created_at,updated_at"
        " FROM field_templates WHERE template_id=?", (template_id,),
    ).fetchone()
    return None if row is None else dict(row)


def _scoped_template(conn, template_id: int, account: int, group: int) -> dict[str, Any] | None:
    row = _template_head(conn, template_id)
    if row is None or int(row["account_scope_id"]) != int(account) or int(row["group_scope_id"]) != int(group):
        return None
    return row


def _version_row(conn, template_id: int, version: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT template_id,version,definition_json,status,action,previous_version,actor,"
        " created_at,reason,proposal_id,restore_from_version FROM field_template_versions"
        " WHERE template_id=? AND version=?", (template_id, version),
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    try:
        item["definition"] = normalize_definition(_loads(item.pop("definition_json")))
    except (TemplateError, ValueError) as exc:
        item["definition"] = None
        item["definition_error"] = str(exc)
    return item


def _usage(conn, template_id: int) -> dict[int, int]:
    try:
        rows = conn.execute(
            "SELECT template_version, COUNT(*) FROM records WHERE template_id=? GROUP BY template_version ORDER BY template_version",
            (template_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {int(r[0]): int(r[1]) for r in rows}


def list_templates(conn, account_scope_id: int, group_scope_id: int, *, include_retired: bool = True) -> list[dict[str, Any]]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    rows = conn.execute(
        "SELECT template_id,head_version,created_at,updated_at FROM field_templates"
        " WHERE account_scope_id=? AND group_scope_id=? ORDER BY template_id",
        (account_scope_id, group_scope_id),
    ).fetchall()
    out = []
    for row in rows:
        head = dict(row)
        version = _version_row(conn, int(head["template_id"]), int(head["head_version"]))
        if version is None:
            continue
        if version["status"] == "retired" and not include_retired:
            continue
        out.append({**head, "version": version, "status": version["status"],
                    "definition": version["definition"], "usage": _usage(conn, int(head["template_id"]))})
    return out


def get_template(conn, template_id: int, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    row = _scoped_template(conn, int(template_id), account_scope_id, group_scope_id)
    if row is None:
        raise TemplateError("当前账号和群中没有这个字段模板。", code="not_found", status=404)
    version = _version_row(conn, int(template_id), int(row["head_version"]))
    return {**row, "version": version, "status": version["status"] if version else "unknown",
            "definition": version["definition"] if version else None, "usage": _usage(conn, int(template_id))}


def history(conn, template_id: int, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    head = get_template(conn, template_id, account_scope_id, group_scope_id)
    rows = conn.execute(
        "SELECT version FROM field_template_versions WHERE template_id=? ORDER BY version DESC", (int(template_id),),
    ).fetchall()
    return {"template": head, "history": [_version_row(conn, int(template_id), int(r[0])) for r in rows]}


# ── 预览令牌 ───────────────────────────────────────────────────────────────


def _sign(fingerprint: str) -> str:
    return hmac.digest(_PREVIEW_SECRET, fingerprint.encode("utf-8"), "sha256").hex()


def _verify_preview_token(preview: dict[str, Any], token: Any, now: int | None = None) -> None:
    if not isinstance(token, str) or len(token) > 120 or "." not in token:
        raise TemplateConflict("请先预览当前模板与影响。", code="preview_required")
    stamp, _, signature = token.partition(".")
    if not stamp.isdigit() or (now if now is not None else int(time.time())) > int(stamp):
        raise TemplateConflict("预审凭据已过期，请重新预览。", code="preview_expired")
    if not hmac.compare_digest(signature, _sign(preview["token_fingerprint"])):
        raise TemplateConflict("模板定义、版本或关联记录已变化，请重新预览。", code="preview_stale")


def _preview_core(conn, scope_set_unused, account: int, group: int, definition: dict[str, Any], *,
                  template_id: int | None, expected_head: int, action: str,
                  restore_from_version: int | None = None, source: Any = None) -> dict[str, Any]:
    _binding(conn, account, group, require_active=False)
    current = None
    current_head = 0
    if template_id is not None:
        template_id = _int(template_id, "template_id", minimum=1)
        current = _scoped_template(conn, template_id, account, group)
        if current is None:
            raise TemplateError("当前账号和群中没有这个字段模板。", code="not_found", status=404)
        current_head = int(current["head_version"])
    if expected_head != current_head:
        raise TemplateConflict("模板版本已变化：预览基于 v" + str(expected_head) + "，当前 v" + str(current_head),
                               detail={"expected_head": expected_head, "current_head": current_head})
    current_version = _version_row(conn, template_id, current_head) if template_id is not None else None
    old_def = current_version["definition"] if current_version else None
    if action == PUBLISH_ACTION and current_version is not None and current_version["status"] == "retired" and restore_from_version is None:
        raise TemplateConflict("模板已停用，不能直接发布新版本；请使用恢复/回退。", code="template_retired")
    if restore_from_version is not None:
        if template_id is None:
            raise TemplateError("新模板没有可恢复的历史版本。", code="schema_invalid")
        restore_from_version = _int(restore_from_version, "restore_from_version", minimum=1)
        old = _version_row(conn, template_id, restore_from_version)
        if old is None or old["definition"] is None:
            raise TemplateError("要恢复的历史版本不存在或定义损坏。", code="not_found", status=404)
        if canonical_json(old["definition"]) != canonical_json(definition):
            raise TemplateError("恢复必须使用所选的原始历史定义，不能偷偷改写。", code="restore_mismatch")
    usage = _usage(conn, template_id) if template_id is not None else {}
    total_records = sum(usage.values())
    impact: dict[str, Any] = {
        "records_total": total_records,
        "by_template_version": {str(k): v for k, v in sorted(usage.items())},
        "existing_records_kept_on_old_versions": total_records,
        "auto_migrated_records": 0,
        "new_records_use_version": current_head + 1 if action == PUBLISH_ACTION else current_head + 1,
        "runtime_kinds": list(repo.OBJECT_TYPES),
    }
    if action == RETIRE_ACTION:
        impact["new_records_blocked"] = True
    changes = diff_definitions(old_def, definition) if action == PUBLISH_ACTION else []
    if action == PUBLISH_ACTION:
        usage_view = usage_summary(old_def, definition)
        warnings = list(usage_view["warnings"])
    else:
        usage_view = {"removed_fields": [], "added_fields": [], "added_required_fields": [], "changed_fields": []}
        warnings = ["停用只阻止以后新建记录使用该模板；历史记录继续按其绑定的旧版本读取，可编辑归档，不删除。"]
    if current_version is not None and current_version["definition"] is None:
        warnings.append("当前版本定义损坏，需人工核对。")
    payload = {
        "v": "field-template-preview-v1", "action": action, "account": account, "group": group,
        "template": template_id, "head": expected_head, "restore": restore_from_version,
        "definition": definition_digest(definition), "usage": [[k, v] for k, v in sorted(usage.items())],
    }
    fingerprint = hashlib.sha256(_dumps(payload).encode()).hexdigest()
    now = int(time.time())
    expires = now + TOKEN_TTL_SECONDS
    preview = {
        "ok": True, "action": action, "account_scope_id": account, "group_scope_id": group,
        "template_id": template_id, "expected_head": expected_head, "current_head": current_head,
        "definition": definition, "definition_digest": payload["definition"], "changes": changes,
        "impact": impact, "field_change": usage_view, "warnings": warnings,
        "source": source, "restore_from_version": restore_from_version,
        "preview_token": str(expires) + "." + _sign(fingerprint), "expires_at": expires,
        "expires_in": TOKEN_TTL_SECONDS, "token_fingerprint": fingerprint,
    }
    return preview


def publication_preview(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, definition: Any,
                        template_id: int | None = None, expected_head: int = 0, source: Any = None) -> dict[str, Any]:
    _require_schema(conn)
    normalized = normalize_definition(definition)
    expected_head = _int(expected_head, "expected_head", minimum=0)
    result = _preview_core(conn, scope_set_unused, account_scope_id, group_scope_id, normalized,
                           template_id=template_id, expected_head=expected_head,
                           action=PUBLISH_ACTION, source=source)
    if template_id is None and expected_head != 0:
        raise TemplateError("新模板的基线版本必须为 v0。", code="invalid_base_version", status=409)
    return result


def retire_preview(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                   template_id: int, expected_head: int, reason: str = "") -> dict[str, Any]:
    _require_schema(conn)
    current = get_template(conn, template_id, account_scope_id, group_scope_id)
    if current["definition"] is None:
        raise TemplateError("模板定义损坏，不能停用。", code="definition_corrupt", status=503)
    if current["status"] == "retired":
        raise TemplateConflict("模板已经停用。", code="already_retired")
    preview = _preview_core(conn, scope_set_unused, account_scope_id, group_scope_id, current["definition"],
                            template_id=int(template_id), expected_head=int(expected_head),
                            action=RETIRE_ACTION)
    preview["status_change"] = {"from": current["status"], "to": "retired"}
    preview["reason"] = str(reason or "")[:2000]
    return preview


def restore_preview(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                    template_id: int, source_version: int, expected_head: int) -> dict[str, Any]:
    _require_schema(conn)
    current = get_template(conn, template_id, account_scope_id, group_scope_id)
    rows = history(conn, template_id, account_scope_id, group_scope_id)["history"]
    source_row = next((h for h in rows if int(h["version"]) == int(source_version)), None)
    if source_row is None or source_row["definition"] is None:
        raise TemplateError("要恢复的历史版本不存在或定义损坏。", code="not_found", status=404)
    if current["definition"] is not None and canonical_json(current["definition"]) == canonical_json(source_row["definition"])             and current["status"] == "active":
        raise TemplateConflict("当前定义已与该历史版本相同，无需回退。", code="no_change")
    preview = _preview_core(conn, scope_set_unused, account_scope_id, group_scope_id, source_row["definition"],
                            template_id=int(template_id), expected_head=int(expected_head),
                            action=PUBLISH_ACTION, restore_from_version=int(source_version),
                            source={"restore_from_version": int(source_version)})
    preview["status_change"] = {"from": current["status"], "to": "active"}
    preview["restore_from_version"] = int(source_version)
    return preview


# 对外使用 revert 作为「回退到历史版本」的别名。
revert_preview = restore_preview


def _existing_or_create(conn, *, key: str, compare: dict[str, Any], action: str, rationale: str,
                        payload: dict[str, Any], diff: dict[str, Any], run_id: str | None = None,
                        evidence_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    def reused(row) -> dict[str, Any]:
        old = _loads(row["payload_json"], {})
        comparable = {k: old.get(k) for k in compare}
        if str(row["action_type"]) != action or comparable != compare:
            raise TemplateConflict("同一幂等键对应了不同的模板内容，拒绝覆盖。", code="idempotency_conflict")
        if evidence_rows is not None and _evidence_rows_for(conn, int(row["id"])) != evidence_rows:
            raise TemplateConflict("同一幂等键对应了不同的提案证据，拒绝覆盖。", code="idempotency_conflict")
        return {"ok": True, "created": False, "proposal_id": int(row["id"]),
                "review_status": str(row["review_status"])}

    existing = conn.execute(
        "SELECT id,action_type,payload_json,review_status FROM proposals WHERE idempotency_key=?", (key,),
    ).fetchone()
    if existing is not None:
        return reused(existing)
    if run_id is not None:
        if conn.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (run_id,)).fetchone() is None:
            raise TemplateError("来源任务不存在。", code="not_found", status=404)
    now = utc_now_iso()
    try:
        with repo.transaction(conn):
            _binding(conn, int(payload["account_scope_id"]), int(payload["group_scope_id"]),
                     require_active=True)
            if evidence_rows is not None:
                fresh = _normalize_evidence(conn, int(payload["group_scope_id"]),
                                            [r["msg_uid"] for r in evidence_rows])
                if (fresh != evidence_rows
                        or _evidence_binding(conn, fresh) != payload.get(EVIDENCE_BINDING_KEY)):
                    raise TemplateConflict("提案证据在写入前已变化，请重新读取后再提议。",
                                           code="evidence_changed")
            again = conn.execute(
                "SELECT id,action_type,payload_json,review_status FROM proposals WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if again is not None:
                return reused(again)
            cur = conn.execute(
                "INSERT INTO proposals(run_id,action_type,target_object_id,base_version,idempotency_key,"
                "payload_json,diff_json,rationale,review_status,created_at) VALUES(?,?,NULL,?,?,?,?,?,?,?)",
                (run_id, action, int(payload["expected_head"]), key, _dumps(payload), _dumps(diff),
                 str(rationale or "")[:2000], "pending", now),
            )
            proposal_id = int(cur.lastrowid)
            if evidence_rows is not None:
                for item in evidence_rows:
                    conn.execute(
                        "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order)"
                        " VALUES(?,?,?,?,?)",
                        (proposal_id, item["msg_uid"], item["evidence_role"], item["excerpt"],
                         int(item["source_order"])),
                    )
            return {"ok": True, "created": True, "proposal_id": proposal_id, "review_status": "pending"}
    except sqlite3.Error as exc:
        raced = conn.execute(
            "SELECT id,action_type,payload_json,review_status FROM proposals WHERE idempotency_key=?", (key,),
        ).fetchone()
        if raced is not None:
            return reused(raced)
        raise TemplateError("写入模板提案或证据失败，请稍后重试。",
                            code="proposal_write_failed", status=500) from exc


def _key(action: str, account: int, group: int, template: int | None, expected: int,
         definition: Mapping[str, Any], restore_from: int | None,
         evidence_binding: Mapping[str, Any] | None = None) -> str:
    raw_obj: dict[str, Any] = {"v": 1, "action": action, "account": account, "group": group,
                               "template": template, "head": expected, "restore": restore_from,
                               "definition": definition_digest(definition)}
    if evidence_binding and evidence_binding.get("uids"):
        raw_obj["evidence"] = {"uids": list(evidence_binding["uids"]),
                               "digest": evidence_binding["digest"]}
    raw = _dumps(raw_obj)
    return "field-template:" + hashlib.sha256(raw.encode()).hexdigest()


def _create_from_preview(conn, *, preview: dict[str, Any], account: int, group: int, action: str,
                         rationale: str, run_id: str | None = None, source: Any = None,
                         evidence_msg_uids: Any = None) -> dict[str, Any]:
    definition = preview["definition"]
    template_id = preview["template_id"]
    expected_head = int(preview["expected_head"])
    restore_from = preview.get("restore_from_version")
    evidence_rows: list[dict[str, Any]] | None = None
    evidence_binding: dict[str, Any] | None = None
    if evidence_msg_uids is not None:
        evidence_rows = _normalize_evidence(conn, int(group), evidence_msg_uids)
        evidence_binding = _evidence_binding(conn, evidence_rows)
    key = _key(action, account, group, template_id, expected_head, definition, restore_from,
               evidence_binding=evidence_binding)
    payload = {
        "action": action, "account_scope_id": int(account), "group_scope_id": int(group),
        "template_id": template_id, "expected_head": expected_head,
        "definition": definition, "definition_digest": preview["definition_digest"],
        "restore_from_version": restore_from, "source": source,
        "impact": preview["impact"], "review_checks": None,
    }
    if evidence_binding is not None:
        payload[EVIDENCE_BINDING_KEY] = evidence_binding
    changes = preview.get("changes") or (
        [{"field": "status", "from": "active", "to": "retired"}] if action == RETIRE_ACTION else []
    )
    diff = {"action": action, "template_id": template_id, "base_version": expected_head,
            "changes": changes, "impact": preview["impact"]}
    compare = {"template_id": template_id, "expected_head": expected_head,
               "definition_digest": preview["definition_digest"], "restore_from_version": restore_from}
    if evidence_binding and evidence_binding.get("uids"):
        compare[EVIDENCE_BINDING_KEY] = evidence_binding
    result = _existing_or_create(conn, key=key, compare=compare, action=action, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id, evidence_rows=evidence_rows)
    result.update({"kind": "field_template", "account_scope_id": account, "group_scope_id": group,
                   "preview": preview})
    return result


def submit_publish(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int, definition: Any,
                   template_id: int | None, expected_head: int, preview_token: Any,
                   actor_id: str = "", rationale: str = "", source: Any = None,
                   restore_from_version: int | None = None, run_id: str | None = None,
                   evidence_msg_uids: Any = None, **_: Any) -> dict[str, Any]:
    _require_schema(conn)
    normalized = normalize_definition(definition)
    expected_head = _int(expected_head, "expected_head", minimum=0)
    if template_id is None and expected_head != 0:
        raise TemplateError("新模板的基线版本必须为 v0。", code="invalid_base_version", status=409)
    preview = _preview_core(conn, scope_set_unused, account_scope_id, group_scope_id, normalized,
                            template_id=template_id, expected_head=expected_head,
                            action=PUBLISH_ACTION, restore_from_version=restore_from_version,
                            source=source)
    _verify_preview_token(preview, preview_token)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=PUBLISH_ACTION, rationale=rationale, run_id=run_id,
                                source=source if source is not None else preview.get("source"),
                                evidence_msg_uids=evidence_msg_uids)


def submit_retire(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                  template_id: int, expected_head: int, preview_token: Any, actor_id: str = "",
                  rationale: str = "", run_id: str | None = None,
                  evidence_msg_uids: Any = None, **_: Any) -> dict[str, Any]:
    preview = retire_preview(conn, scope_set_unused, account_scope_id=account_scope_id,
                             group_scope_id=group_scope_id, template_id=template_id,
                             expected_head=expected_head, reason=rationale)
    _verify_preview_token(preview, preview_token)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=RETIRE_ACTION, rationale=rationale, run_id=run_id,
                                evidence_msg_uids=evidence_msg_uids)


def submit_restore(conn, scope_set_unused, *, account_scope_id: int, group_scope_id: int,
                   template_id: int, source_version: int, expected_head: int, preview_token: Any,
                   actor_id: str = "", rationale: str = "", run_id: str | None = None,
                   definition: Any = None, evidence_msg_uids: Any = None, **_: Any) -> dict[str, Any]:
    preview = restore_preview(conn, scope_set_unused, account_scope_id=account_scope_id,
                              group_scope_id=group_scope_id, template_id=template_id,
                              source_version=source_version, expected_head=expected_head)
    if definition is not None and canonical_json(normalize_definition(definition)) != canonical_json(preview["definition"]):
        raise TemplateError("恢复必须使用所选的原始历史定义，不能偷偷改写。", code="restore_mismatch")
    _verify_preview_token(preview, preview_token)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=PUBLISH_ACTION, rationale=rationale, run_id=run_id,
                                source={"restore_from_version": int(source_version)}, evidence_msg_uids=evidence_msg_uids)


submit_revert = submit_restore


# ── Agent 侧的受审提案入口（不经过人工预览令牌，仍只写 pending 提案） ──


def propose_publish(conn, *, account_scope_id: int, group_scope_id: int, definition: Any,
                    template_id: int | None, expected_head: int, rationale: str, run_id: str | None = None,
                    actor_id: str = "curator", evidence_msg_uids: Any = None) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=True)
    normalized = normalize_definition(definition)
    preview = _preview_core(conn, None, account_scope_id, group_scope_id, normalized,
                            template_id=template_id, expected_head=expected_head,
                            action=PUBLISH_ACTION, source={"actor": actor_id})
    if template_id is None and expected_head != 0:
        raise TemplateError("新模板的基线版本必须为 v0。", code="invalid_base_version", status=409)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=PUBLISH_ACTION, rationale=rationale, run_id=run_id,
                                source={"actor": actor_id}, evidence_msg_uids=evidence_msg_uids)


def propose_retire(conn, *, account_scope_id: int, group_scope_id: int, template_id: int,
                   expected_head: int, rationale: str, run_id: str | None = None,
                   actor_id: str = "curator") -> dict[str, Any]:
    _binding(conn, account_scope_id, group_scope_id, require_active=True)
    preview = retire_preview(conn, None, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                             template_id=template_id, expected_head=expected_head, reason=rationale)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=RETIRE_ACTION, rationale=rationale, run_id=run_id,
                                source={"actor": actor_id})


def propose_restore(conn, *, account_scope_id: int, group_scope_id: int, template_id: int,
                    source_version: int, expected_head: int, rationale: str, run_id: str | None = None,
                    actor_id: str = "curator") -> dict[str, Any]:
    _binding(conn, account_scope_id, group_scope_id, require_active=True)
    preview = restore_preview(conn, None, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                              template_id=template_id, source_version=source_version, expected_head=expected_head)
    return _create_from_preview(conn, preview=preview, account=account_scope_id, group=group_scope_id,
                                action=PUBLISH_ACTION, rationale=rationale, run_id=run_id,
                                source={"actor": actor_id, "restore_from_version": int(source_version)})


# ── 人工审批落地 ───────────────────────────────────────────────────────────


def _mark(conn, proposal_id: int, status: str, actor_type: str, actor_id: str, note: str) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET review_status=?,reviewed_by=?,reviewed_at=?,review_note=?"
        " WHERE id=? AND review_status='pending'",
        (status, str(actor_id or actor_type), utc_now_iso(), str(note or "")[:500], int(proposal_id)),
    )
    return cur.rowcount == 1


def approve_proposal(conn, proposal: Mapping[str, Any], *, allowed_scope_ids=None,
                     actor_type: str = "owner", actor_id: str = "", note: str = "") -> TemplateApproval:
    pid = int(proposal["id"])
    action = str(proposal.get("action_type") or "")
    payload = proposal.get("payload")
    if not isinstance(payload, dict):
        payload = _loads(proposal.get("payload_json"), {})
    acct = payload.get("account_scope_id"); group = payload.get("group_scope_id")
    if isinstance(acct, bool) or not isinstance(acct, int) or isinstance(group, bool) or not isinstance(group, int):
        return TemplateApproval("failed", "schema_invalid", "模板提案缺少有效的账号或群范围")
    allowed = None if allowed_scope_ids is None else {int(x) for x in allowed_scope_ids}
    if allowed is not None and (acct not in allowed or group not in allowed):
        return TemplateApproval("failed", "scope_denied", "目标账号或群不在当前管理范围内")
    if action not in TEMPLATE_ACTIONS:
        return TemplateApproval("failed", "payload_action_mismatch", "不是模板发布动作")
    try:
        _binding(conn, acct, group, require_active=True)
        with repo.transaction(conn):
            fresh = conn.execute("SELECT action_type,review_status FROM proposals WHERE id=?", (pid,)).fetchone()
            if fresh is None or str(fresh["review_status"]) != "pending" or str(fresh["action_type"]) != action:
                raise TemplateConflict("提案状态已经变化。", code="not_pending")
            _binding(conn, acct, group, require_active=True)
            _verify_proposal_evidence(conn, pid, group, payload)
            expected = payload.get("expected_head")
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                raise TemplateConflict("模板提案基线无效。", code="schema_invalid")
            target = payload.get("template_id")
            if target is not None:
                target = _int(target, "template_id", minimum=1)
            now = utc_now_iso()
            worker = str(actor_id or actor_type)
            reason = str(proposal.get("rationale") or note or "")[:2000]
            if action == PUBLISH_ACTION:
                definition = normalize_definition(payload.get("definition"))
                restore_from = payload.get("restore_from_version")
                if target is not None:
                    head = _scoped_template(conn, target, acct, group)
                    if head is None:
                        raise TemplateConflict("目标模板不存在或不在本范围。", code="not_found")
                    if int(head["head_version"]) != expected:
                        raise TemplateConflict("模板版本已变化，请重新预览。", code="version_conflict",
                                               detail={"expected_head": expected, "current_head": int(head["head_version"])})
                    current = _version_row(conn, target, expected)
                    if current is not None and current["status"] == "retired" and restore_from is None:
                        raise TemplateConflict("模板已停用，请使用恢复/回退。", code="template_retired")
                    if restore_from is not None:
                        restore_from = _int(restore_from, "restore_from_version", minimum=1)
                        old = _version_row(conn, target, restore_from)
                        if old is None or old["definition"] is None:
                            raise TemplateConflict("历史版本不存在或定义损坏。", code="not_found")
                        if canonical_json(old["definition"]) != canonical_json(definition):
                            raise TemplateConflict("恢复定义与历史版本不一致。", code="restore_mismatch")
                    version = expected + 1
                    version_action = "restore" if restore_from is not None else "publish"
                    conn.execute("UPDATE field_templates SET head_version=?,updated_at=? WHERE template_id=?",
                                 (version, now, target))
                else:
                    if expected != 0:
                        raise TemplateConflict("新模板的基线版本必须为 v0。", code="invalid_base_version")
                    if restore_from is not None:
                        raise TemplateConflict("新模板不能恢复历史版本。", code="schema_invalid")
                    cur = conn.execute(
                        "INSERT INTO field_templates(account_scope_id,group_scope_id,head_version,created_at,updated_at)"
                        " VALUES(?,?,?,?,?)", (acct, group, 1, now, now))
                    target = int(cur.lastrowid); version = 1; version_action = "publish"; restore_from = None; expected = 0
                conn.execute(
                    "INSERT INTO field_template_versions(template_id,version,definition_json,status,action,"
                    "previous_version,actor,created_at,reason,proposal_id,restore_from_version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (target, version, _dumps(definition), "active", version_action,
                     None if expected == 0 else expected, worker, now, reason, pid, restore_from),
                )
                if not _mark(conn, pid, "approved", actor_type, actor_id, note):
                    raise TemplateConflict("提案在审批过程中被其他事务改动。", code="not_pending")
                return TemplateApproval("success", "", "字段模板已发布", {
                    "resource_type": "field_template", "template_id": target, "version": version,
                    "status": "active", "account_scope_id": acct, "group_scope_id": group,
                })
            if action == RETIRE_ACTION:
                if target is None:
                    return TemplateApproval("failed", "schema_invalid", "停用需要目标模板")
                head = _scoped_template(conn, target, acct, group)
                if head is None:
                    raise TemplateConflict("目标模板不存在或不在本范围。", code="not_found")
                if int(head["head_version"]) != expected:
                    raise TemplateConflict("模板版本已变化，请重新预览。", code="version_conflict",
                                           detail={"expected_head": expected, "current_head": int(head["head_version"])})
                current = _version_row(conn, target, expected)
                if current is None or current["definition"] is None:
                    raise TemplateConflict("当前模板定义损坏，不能停用。", code="definition_corrupt")
                if current["status"] == "retired":
                    raise TemplateConflict("模板已经停用。", code="already_retired")
                version = expected + 1
                conn.execute("UPDATE field_templates SET head_version=?,updated_at=? WHERE template_id=?",
                             (version, now, target))
                conn.execute(
                    "INSERT INTO field_template_versions(template_id,version,definition_json,status,action,"
                    "previous_version,actor,created_at,reason,proposal_id,restore_from_version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                    (target, version, _dumps(current["definition"]), "retired", "retire", expected,
                     worker, now, reason, pid),
                )
                if not _mark(conn, pid, "approved", actor_type, actor_id, note):
                    raise TemplateConflict("提案在审批过程中被其他事务改动。", code="not_pending")
                return TemplateApproval("success", "", "字段模板已停用", {
                    "resource_type": "field_template", "template_id": target, "version": version,
                    "status": "retired", "account_scope_id": acct, "group_scope_id": group,
                })
            return TemplateApproval("failed", "payload_action_mismatch", "未知模板动作")
    except TemplateConflict as exc:
        try:
            _mark(conn, pid, "conflict", actor_type, actor_id, str(exc))
        except sqlite3.Error:
            pass
        return TemplateApproval("conflict", exc.code, str(exc), dict(exc.detail))
    except TemplateError as exc:
        return TemplateApproval("failed", exc.code, str(exc), dict(exc.detail))
    except (repo.RepositoryError, ValueError, sqlite3.Error) as exc:
        return TemplateApproval("failed", getattr(exc, "code", "apply_failed"), str(exc))


def pending_for_scope(conn, account_scope_id: int, group_scope_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,action_type,payload_json,review_status,created_at,review_note,base_version"
        " FROM proposals WHERE action_type IN (?,?) AND review_status IN ('pending','conflict') ORDER BY id DESC",
        TEMPLATE_ACTIONS,
    ).fetchall()
    out = []
    for row in rows:
        payload = _loads(row["payload_json"], {})
        if payload.get("account_scope_id") == account_scope_id and payload.get("group_scope_id") == group_scope_id:
            item = dict(row); item["payload"] = payload; out.append(item)
    return out
