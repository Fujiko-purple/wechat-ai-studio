"""ontology.reorganization · W3 通用知识重组变更集的核心业务层。

固定类型化操作（不接收 SQL/脚本）：
- merge：同类对象合并，保留指定对象；字段冲突逐项解决，来源/别名/关系/章节父子
  按显式去向处理；吸收对象归档（不物理删除），临时键/重定向登记在案。
- split：把源对象的原文/来源范围分配给多个新对象（记录各自逐字来源片段、
  保留内容、别名/关系/父子去向）；不修改 messages、不推定作者或成员身份。
- 一个 changeset 可混合多条上述操作，通过 `$ref` 依赖临时键稳定映射。

边界：preview 纯只读；apply/revert 在同一 world 事务内由 repo 完成每个对象变更，
任何错误整体回滚；提案状态和变更集状态同事务提交；补偿撤销基于应用快照，
后续改动造成冲突时零覆盖并保留双方证据。分类手选引用只检查、不改分类成员。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..storage import schema_reorg
from ..storage.schema_world import utc_now_iso
from . import audit as audit_mod
from . import classification_registry, classification_rules
from . import proposals, repo, scope_policy as sp

APPLY_ACTION = "apply_reorganization"
REVERT_ACTION = "revert_reorganization"
ACTIONS = (APPLY_ACTION, REVERT_ACTION)
MARKER = "reorg_changeset_v1"
PLAN_SCHEMA_VERSION = 1
PREVIEW_VERSION = "reorg-preview-v1"
SOURCE_ROLES = ("chapter_part", "origin", "evidence", "episode_msg", "member_evidence")
LINK_RELATIONS = ("appears_in", "related_to", "origin_of", "belongs_to", "mentions")
MATCH_MODES = ("substring", "word_boundary", "exact")
STATUSES = ("draft", "pending", "applied", "conflict", "rejected", "reverted", "abandoned")
MAX_OPERATIONS = 64
MAX_PARTS_PER_SPLIT = 32
MAX_SOURCE_REFS_PER_PART = 64
MAX_TEXT = 200_000
MAX_TITLE = 200
MAX_RATIONALE = 2000
MAX_TEMP_ID = 48
_TEMP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")


class ReorgError(ValueError):
    """重组请求的可预期拒绝。code 稳定；status 供 HTTP 层使用。"""

    def __init__(self, message: str, *, code: str = "invalid_plan", detail: Any = None, status: int = 422):
        self.code = str(code)
        self.detail = dict(detail or {}) if isinstance(detail, Mapping) else {"detail": detail}
        self.status = int(status)
        super().__init__(message)


@dataclass
class ReorgApproval:
    outcome: str
    code: str = ""
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _loads(text: Any, fallback: Any = None):
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(str(text or ""))
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


def _dumps(value: Any) -> str:
    return canonical_json(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _pos_int(value: Any, what: str, *, minimum: int = 1) -> int:
    if not _is_int(value) or value < minimum or value >= 2**63:
        raise ReorgError(what + " 必须是 >= " + str(minimum) + " 的整数", code="invalid_plan", detail={"field": what})
    return int(value)


def _clean_text(value: Any, what: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ReorgError(what + " 必须是文本", code="invalid_plan", detail={"field": what})
    text = value.strip()
    if required and not text:
        raise ReorgError(what + " 不能为空", code="invalid_plan", detail={"field": what})
    if len(text) > limit:
        raise ReorgError(what + " 超过长度上限 " + str(limit), code="invalid_plan", detail={"field": what, "limit": limit})
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise ReorgError(what + " 含不可打印控制字符", code="invalid_plan", detail={"field": what})
    return text


def _require_mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ReorgError(what + " 必须是对象", code="invalid_plan", detail={"field": what})
    return value


def _check_keys(value: Mapping[str, Any], allowed: set[str], what: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ReorgError(
            what + " 含有不支持的操作或字段：" + ", ".join(unknown),
            code="invalid_plan",
            detail={"field": what, "unknown": unknown, "allowed": sorted(allowed)},
        )


def _tables_ready(conn) -> bool:
    return schema_reorg.tables_ready(conn)


def _require_installed(conn) -> None:
    if not _tables_ready(conn):
        raise ReorgError("重组工作区表尚未安装；请先升级 world schema 或显式 install_schema。", code="reorg_schema_missing", status=503)


def _binding(conn, account: int, group: int) -> dict[str, Any]:
    account = _pos_int(account, "account_scope_id")
    group = _pos_int(group, "group_scope_id")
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
        raise ReorgError("账号与群的授权关系不存在", code="scope_denied", status=403)
    item = dict(row)
    decision = sp.check_account_group(bool(item["account_enabled"]), bool(item["group_enabled"]), item["relation_state"])
    if not decision:
        raise ReorgError("账号或群当前不可用：" + decision.message, code="scope_denied", status=403)
    return item


def _scope_checked(conn, scope_set, account: int, group: int) -> tuple[int, int]:
    """验证账号/群在当前人类授权集合内，且有效绑定；返回整数。"""
    if scope_set is None:
        raise ReorgError("缺少服务端解析的 scope_set", code="scope_denied", status=403)
    try:
        readable = {int(x) for x in scope_set.readable_ids()}
    except Exception as exc:
        raise ReorgError("scope_set 无法解析", code="scope_denied", status=403) from exc
    account = _pos_int(account, "account_scope_id")
    group = _pos_int(group, "group_scope_id")
    gid = repo.global_scope_id(conn)
    if account not in readable or group not in readable:
        raise ReorgError("账号或群不在当前授权范围", code="scope_denied", status=403)
    if gid is None or gid == account:
        raise ReorgError("缺少 Global 作用域", code="scope_denied", status=403)
    _binding(conn, account, group)
    return account, group


def _temp_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _TEMP_RE.match(value):
        raise ReorgError(
            what + " 必须是以字母开头的 1-48 位临时键（字母/数字/_/-）",
            code="invalid_plan", detail={"field": what},
        )
    return value


def _norm_existing_ref(value: Any, what: str, *, expected_required: bool = True) -> dict[str, Any]:
    """现有对象引用规范化为 {object_id, expected_version} 或 {ref}。"""
    if _is_int(value):
        raise ReorgError(what + " 必须给出对象 id 与 expected_version（乐观锁基线）", code="invalid_plan", detail={"field": what})
    data = _require_mapping(value, what)
    if "ref" in data or "$ref" in data:
        _check_keys(data, {"ref", "$ref", "expected_version"}, what)
        raw = data.get("ref", data.get("$ref"))
        if "expected_version" in data:
            raise ReorgError(what + " 的临时键引用不接受 expected_version", code="invalid_plan", detail={"field": what})
        return {"ref": _temp_id(raw, what + ".ref")}
    _check_keys(data, {"object_id", "expected_version"}, what)
    if "object_id" not in data:
        raise ReorgError(what + " 缺少 object_id", code="invalid_plan", detail={"field": what})
    oid = _pos_int(data["object_id"], what + ".object_id")
    if expected_required and "expected_version" not in data:
        raise ReorgError(what + " 缺少 expected_version", code="invalid_plan", detail={"field": what})
    out: dict[str, Any] = {"object_id": oid}
    if "expected_version" in data and data["expected_version"] is not None:
        out["expected_version"] = _pos_int(data["expected_version"], what + ".expected_version")
    return out


def _norm_target_ref(value: Any, what: str) -> dict[str, Any]:
    """允许 int / {object_id} / {ref} / '$temp' 的轻量引用。"""
    if _is_int(value):
        return {"object_id": _pos_int(value, what)}
    if isinstance(value, str):
        if value.startswith("$"):
            return {"ref": _temp_id(value[1:], what)}
        raise ReorgError(what + " 的字符串引用必须写成 '$临时键'", code="invalid_plan", detail={"field": what})
    data = _require_mapping(value, what)
    _check_keys(data, {"object_id", "ref", "$ref"}, what)
    if "object_id" in data:
        return {"object_id": _pos_int(data["object_id"], what + ".object_id")}
    raw = data.get("ref", data.get("$ref"))
    if raw is None:
        raise ReorgError(what + " 缺少对象引用", code="invalid_plan", detail={"field": what})
    return {"ref": _temp_id(raw, what + ".ref")}


def _ref_key(ref: Mapping[str, Any]) -> Any:
    if "ref" in ref:
        return ("t", ref["ref"])
    return int(ref["object_id"])


# ---------------------------------------------------------------- plan normalization


PLAN_KEYS = {"schema_version", "action_type", "account_scope_id", "group_scope_id", "title",
             "rationale", "summary", "operations", "target_changeset_id"}


def _normalize_field_resolution(raw: Any, what: str) -> dict[str, Any]:
    data = _require_mapping(raw, what)
    _check_keys(data, {"field", "strategy", "source_object_id", "source_ref", "value", "order", "separator"}, what)
    field_name = data.get("field")
    if not isinstance(field_name, str) or not re.match(r"^[a-z][a-z0-9_]{0,63}$", field_name):
        raise ReorgError(what + ".field 非法", code="invalid_plan", detail={"field": what})
    strategy = data.get("strategy")
    if strategy not in ("retain", "choose", "value", "append"):
        raise ReorgError(what + ".strategy 只允许 retain/choose/value/append", code="invalid_plan", detail={"field": what})
    out: dict[str, Any] = {"field": field_name, "strategy": strategy}
    if strategy == "choose":
        if "value" in data or "order" in data or "separator" in data:
            raise ReorgError(what + " choose 不接受 value/order/separator", code="invalid_plan")
        src = data.get("source_object_id", data.get("source_ref"))
        if src is None:
            raise ReorgError(what + " choose 必须给出 source_object_id 或 source_ref", code="invalid_plan")
        ref = _norm_target_ref(src, what + ".source_object_id")
        out["source_ref"] = ref
    elif strategy == "value":
        if set(data) - {"field", "strategy", "value"}:
            raise ReorgError(what + " value 只接受 field/strategy/value", code="invalid_plan")
        if "value" not in data:
            raise ReorgError(what + " 缺少 value", code="invalid_plan")
        out["value"] = data["value"]
    elif strategy == "append":
        if set(data) - {"field", "strategy", "order", "separator"}:
            raise ReorgError(what + " append 只接受 field/strategy/order/separator", code="invalid_plan")
        sep = data.get("separator", "\n\n")
        if not isinstance(sep, str) or len(sep) > 20:
            raise ReorgError(what + ".separator 不合法", code="invalid_plan")
        out["separator"] = sep
        if "order" in data:
            if not isinstance(data["order"], (list, tuple)) or not data["order"]:
                raise ReorgError(what + ".order 必须是非空引用数组", code="invalid_plan")
            out["order"] = [_norm_target_ref(x, what + ".order") for x in data["order"]]
    else:
        if set(data) - {"field", "strategy"}:
            raise ReorgError(what + " retain 不接受额外参数", code="invalid_plan")
    return out


def _normalize_source_resolutions(raw: Any, what: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ReorgError(what + " 必须是数组", code="invalid_plan")
    out = []
    seen = set()
    for i, item in enumerate(raw):
        data = _require_mapping(item, what + "[" + str(i) + "]")
        _check_keys(data, {"msg_uid", "source_role", "strategy", "new_role"}, what + "[" + str(i) + "]")
        uid = data.get("msg_uid")
        if not isinstance(uid, str) or not uid.strip() or len(uid) > 200:
            raise ReorgError(what + " 的 msg_uid 非法", code="invalid_plan")
        role = data.get("source_role", "evidence")
        if role not in SOURCE_ROLES:
            raise ReorgError(what + " 的 source_role 非法", code="invalid_plan")
        strategy = data.get("strategy")
        if strategy not in ("keep_target", "keep_source", "dedupe", "move_role"):
            raise ReorgError(what + " 的 strategy 必须为 keep_target/keep_source/dedupe/move_role", code="invalid_plan")
        row = {"msg_uid": uid.strip(), "source_role": role, "strategy": strategy}
        if strategy == "move_role":
            new_role = data.get("new_role")
            if new_role not in SOURCE_ROLES or new_role == role:
                raise ReorgError(what + " move_role 必须给出不同且合法的 new_role", code="invalid_plan")
            row["new_role"] = new_role
        elif "new_role" in data:
            raise ReorgError(what + " 仅 move_role 接受 new_role", code="invalid_plan")
        key = (row["msg_uid"], row["source_role"])
        if key in seen:
            raise ReorgError(what + " 对同一来源存在重复处理", code="invalid_plan", detail={"key": list(key)})
        seen.add(key)
        out.append(row)
    return out


def _normalize_resolution_list(raw: Any, allowed_actions: set[str], extra_keys: set[str], what: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ReorgError(what + " 必须是数组", code="invalid_plan")
    out = []
    seen = set()
    for i, item in enumerate(raw):
        data = _require_mapping(item, what + "[" + str(i) + "]")
        _check_keys(data, {"action"} | extra_keys, what + "[" + str(i) + "]")
        action = data.get("action")
        if action not in allowed_actions:
            raise ReorgError(what + ".action 非法：" + repr(action), code="invalid_plan")
        row = {"action": action}
        id_key = next((k for k in ("alias_id", "link_id", "child_object_id") if k in extra_keys), None)
        if id_key is not None:
            if id_key not in data:
                raise ReorgError(what + " 缺少 " + id_key, code="invalid_plan")
            row[id_key] = _pos_int(data[id_key], what + "." + id_key)
        else:
            for k in sorted(extra_keys - {"to"}):
                if k not in data:
                    raise ReorgError(what + " 缺少 " + k, code="invalid_plan")
                row[k] = _pos_int(data[k], what + "." + k)
        if "to" in data:
            row["to"] = _norm_target_ref(data["to"], what + ".to")
        ident = tuple(row[k] for k in sorted(row) if k != "action" and k != "to")
        if ident in seen:
            raise ReorgError(what + " 重复指定同一目标", code="invalid_plan", detail={"key": list(ident)})
        seen.add(ident)
        out.append(row)
    return out


def _norm_alias_res(raw: Any, what: str) -> list[dict[str, Any]]:
    items = _normalize_resolution_list(raw, {"move", "dedupe", "drop", "keep"}, {"alias_id", "to"}, what)
    for row in items:
        if row["action"] == "move" and "to" not in row and what.startswith("merge"):
            continue  # merge 的目标固定为保留对象
        if row["action"] == "move" and "to" not in row and what.startswith("split"):
            raise ReorgError(what + " move 必须给出 to 目标", code="invalid_plan")
        if row["action"] != "move" and "to" in row:
            raise ReorgError(what + " 仅 move 接受 to", code="invalid_plan")
    return items

# ---------------------------------------------------------------- object fields & refs

def _spec(kind: str) -> Mapping[str, Any]:
    spec = repo.FIELD_SPECS.get(kind)
    if spec is None:
        raise ReorgError(
            "不支持的对象类型：" + repr(kind) + "；当前可用类型：" + ", ".join(sorted(repo.FIELD_SPECS)),
            code="unsupported_object_type",
            detail={"object_type": str(kind)},
        )
    return spec


def _create_names(kind: str) -> set[str]:
    spec = _spec(kind)
    names = set(spec["required"]) | set(spec["optional"])
    names -= {"object_id", "object_type", "scope_id", "scope_type", "group_scope_id"}
    return names


def _updatable_names(kind: str) -> set[str]:
    spec = _spec(kind)
    return (set(spec["required"]) | set(spec["optional"])) - set(repo.IMMUTABLE_COLUMNS)


_TEXT_FIELDS = {
    "display_name", "wxid", "profile_summary", "title", "work_type", "overview",
    "worldview_summary", "content", "chapter_summary", "canonical_name", "entity_type",
    "domain", "summary", "detail", "term", "meaning", "usage_context", "origin_summary",
    "topic_title", "transcript",
}
_INT_FIELDS = {"char_count", "start_ts_ms", "end_ts_ms"}
_FLOAT_FIELDS = {"order_no"}
_REF_FIELDS = {"work_object_id", "author_object_id"}


def _check_scalar(kind: str, name: str, value: Any, what: str, *, required_field: bool = False) -> Any:
    if name == "work_object_id":
        return _norm_target_ref(value, what)
    if name == "author_object_id":
        if value is None:
            return None
        if not _is_int(value) or value < 1:
            raise ReorgError(what + " 必须是正整数成员对象 id 或 null", code="invalid_plan", detail={"field": what})
        return int(value)
    if name in _TEXT_FIELDS or name == "wxid":
        if value is None:
            if required_field:
                raise ReorgError(what + " 不能为空", code="invalid_plan", detail={"field": what})
            return None
        if not isinstance(value, str):
            raise ReorgError(what + " 必须是文本", code="invalid_plan", detail={"field": what})
        if len(value) > MAX_TEXT:
            raise ReorgError(what + " 超过长度上限", code="invalid_plan", detail={"field": what, "limit": MAX_TEXT})
        if "\x00" in value:
            raise ReorgError(what + " 不能含 NUL", code="invalid_plan", detail={"field": what})
        if name in ("title", "canonical_name", "term", "display_name", "content", "transcript") and required_field and not value.strip():
            raise ReorgError(what + " 不能为空白", code="invalid_plan", detail={"field": what})
        return value.strip() if name not in ("content", "transcript", "profile_summary", "overview", "worldview_summary", "summary", "detail", "meaning") else value
    if name in _INT_FIELDS:
        if not _is_int(value) or value < (0 if name == "char_count" else -(2**63)) or value >= 2**63:
            raise ReorgError(what + " 必须是整数", code="invalid_plan", detail={"field": what})
        return int(value)
    if name in _FLOAT_FIELDS:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0:
            raise ReorgError(what + " 必须是非负有限数字", code="invalid_plan", detail={"field": what})
        return float(value)
    # W2 record 等扩展类型的字段由 repo/模板校验；这里只允许有界 JSON 标量。
    if value is None or isinstance(value, (str, bool)) or _is_int(value):
        if isinstance(value, str) and (len(value) > MAX_TEXT or "\x00" in value):
            raise ReorgError(what + " 文本超限或含 NUL", code="invalid_plan", detail={"field": what})
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ReorgError(what + " 只接受文本/数字/布尔/null 标量或对象引用", code="invalid_plan", detail={"field": what})


def _normalize_fields(raw: Any, kind: str, *, create: bool, what: str, allow_empty: bool = False) -> dict[str, Any]:
    data = _require_mapping(raw, what)
    allowed = _create_names(kind) if create else _updatable_names(kind)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ReorgError(
            what + " 对这些 " + kind + " 字段不允许写入或不可变：" + ", ".join(unknown),
            code="invalid_field", detail={"field": what, "unknown": unknown, "allowed": sorted(allowed)},
        )
    if create:
        missing = [name for name in _spec(kind)["required"] if name not in data]
        if missing:
            raise ReorgError(what + " 缺少必填字段：" + ", ".join(missing), code="invalid_plan", detail={"missing": missing})
    elif not data and not allow_empty:
        raise ReorgError(what + " 不能是空字段映射", code="invalid_plan")
    required = set(_spec(kind)["required"])
    out: dict[str, Any] = {}
    for name, value in data.items():
        out[name] = _check_scalar(kind, name, value, what + "." + name, required_field=name in required and create)
    if kind == "chapter" and "content" in out:
        text = out["content"]
        if not isinstance(text, str):
            raise ReorgError(what + ".content 必须是文本", code="invalid_plan")
        out["char_count"] = len(text)
    return out


def _normalize_source_refs(conn, group: int, raw: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ReorgError(what + " 必须至少给出一个原消息/来源范围", code="source_range_required", detail={"field": what})
    if len(raw) > MAX_SOURCE_REFS_PER_PART:
        raise ReorgError(what + " 最多 " + str(MAX_SOURCE_REFS_PER_PART) + " 项", code="invalid_plan")
    out = []
    seen = set()
    for i, item in enumerate(raw):
        where = what + "[" + str(i) + "]"
        data = _require_mapping(item, where)
        # excerpt 仅允许由服务端规范化结果回读；即便传入也忽略并重新从 messages 截取。
        _check_keys(data, {"msg_uid", "source_role", "range", "attach", "excerpt"}, where)
        uid = data.get("msg_uid")
        if not isinstance(uid, str) or not uid.strip() or len(uid) > 200:
            raise ReorgError(where + ".msg_uid 非法", code="invalid_plan")
        uid = uid.strip()
        row = conn.execute("SELECT content,group_scope_id FROM messages WHERE msg_uid=?", (uid,)).fetchone()
        if row is None or int(row[1]) != int(group):
            raise ReorgError(where + " 引用的消息不存在或不属于当前群：" + uid, code="scope_denied", detail={"msg_uid": uid})
        content = str(row[0] or "")
        if not content:
            raise ReorgError(where + " 引用的消息没有可定位原文", code="source_range_required", detail={"msg_uid": uid})
        role = data.get("source_role", "evidence")
        if role not in SOURCE_ROLES:
            raise ReorgError(where + ".source_role 非法", code="invalid_plan")
        rng = data.get("range")
        if rng is None:
            start, end = 0, len(content)
        elif isinstance(rng, Mapping):
            _check_keys(rng, {"start", "end"}, where + ".range")
            start, end = rng.get("start"), rng.get("end")
        elif isinstance(rng, (list, tuple)) and len(rng) == 2:
            start, end = rng
        else:
            raise ReorgError(where + ".range 必须是 {start,end} 或 [start,end]", code="invalid_plan")
        if not _is_int(start) or not _is_int(end):
            raise ReorgError(where + ".range 的 start/end 必须是整数", code="invalid_plan")
        if not (0 <= start < end <= len(content)):
            raise ReorgError(where + ".range 超出原消息正文边界", code="invalid_range", detail={"msg_uid": uid, "length": len(content)})
        attach = data.get("attach", True)
        if not isinstance(attach, bool):
            raise ReorgError(where + ".attach 必须是布尔值", code="invalid_plan")
        excerpt = content[int(start):int(end)]
        key = (uid, role, int(start), int(end), attach)
        if key in seen:
            continue
        seen.add(key)
        out.append({"msg_uid": uid, "source_role": role, "range": [int(start), int(end)],
                    "attach": attach, "excerpt": excerpt})
    return out


def _normalize_new_alias(raw: Any, what: str) -> dict[str, Any]:
    data = _require_mapping(raw, what)
    _check_keys(data, {"alias", "match_mode"}, what)
    alias = data.get("alias")
    if not isinstance(alias, str) or not 1 <= len(alias.strip()) <= 200 or any(not ch.isprintable() for ch in alias.strip()):
        raise ReorgError(what + ".alias 必须是 1-200 字可打印文本", code="invalid_plan")
    mode = data.get("match_mode", "exact")
    if mode not in MATCH_MODES:
        raise ReorgError(what + ".match_mode 非法", code="invalid_plan")
    return {"alias": alias.strip(), "match_mode": mode}


def _normalize_new_link(raw: Any, what: str, known_temps: set[str]) -> dict[str, Any]:
    data = _require_mapping(raw, what)
    _check_keys(data, {"to", "relation", "direction", "note"}, what)
    if "to" not in data:
        raise ReorgError(what + " 缺少 to", code="invalid_plan")
    ref = _norm_target_ref(data["to"], what + ".to")
    if "ref" in ref and ref["ref"] not in known_temps:
        raise ReorgError(what + ".to 引用了未声明的临时键：" + ref["ref"], code="invalid_ref")
    relation = data.get("relation")
    if relation not in LINK_RELATIONS:
        raise ReorgError(what + ".relation 非法", code="invalid_plan")
    direction = data.get("direction", "out")
    if direction not in ("out", "in"):
        raise ReorgError(what + ".direction 只允许 out/in", code="invalid_plan")
    note = data.get("note", "")
    if not isinstance(note, str) or len(note) > 500 or "\x00" in note:
        raise ReorgError(what + ".note 必须是不超过 500 字的文本", code="invalid_plan")
    return {"to": ref, "relation": relation, "direction": direction, "note": note}


def _normalize_part(conn, group: int, scope_id: int, raw: Any, what: str, known_temps: set[str]) -> dict[str, Any]:
    data = _require_mapping(raw, what)
    _check_keys(data, {"temp_id", "object_type", "fields", "source_refs", "aliases", "links", "reason"}, what)
    temp_id = _temp_id(data.get("temp_id"), what + ".temp_id")
    kind = data.get("object_type")
    if not isinstance(kind, str):
        raise ReorgError(what + ".object_type 必须是文本", code="invalid_plan")
    _spec(kind)
    if kind == "member":
        raise ReorgError("重组拆分不创建或推定成员身份；成员合并/拆分不在本任务范围", code="member_identity_not_allowed")
    fields = _normalize_fields(data.get("fields"), kind, create=True, what=what + ".fields")
    if "work_object_id" in fields and "ref" in fields["work_object_id"] and fields["work_object_id"]["ref"] not in known_temps:
        raise ReorgError(what + ".fields.work_object_id 引用了未声明的临时键", code="invalid_ref")
    source_refs = _normalize_source_refs(conn, group, data.get("source_refs"), what + ".source_refs")
    aliases_raw = data.get("aliases", [])
    if not isinstance(aliases_raw, (list, tuple)) or len(aliases_raw) > 32:
        raise ReorgError(what + ".aliases 最多 32 项", code="invalid_plan")
    aliases = [_normalize_new_alias(item, what + ".aliases[" + str(i) + "]") for i, item in enumerate(aliases_raw)]
    links_raw = data.get("links", [])
    if not isinstance(links_raw, (list, tuple)) or len(links_raw) > 64:
        raise ReorgError(what + ".links 最多 64 项", code="invalid_plan")
    links = [_normalize_new_link(item, what + ".links[" + str(i) + "]", known_temps) for i, item in enumerate(links_raw)]
    reason = _clean_text(data.get("reason", ""), what + ".reason", 500)
    return {"temp_id": temp_id, "object_type": kind, "fields": fields, "source_refs": source_refs,
            "aliases": aliases, "links": links, "reason": reason}


def _normalize_merge(conn, raw: Any, op_id: str, earlier_temps: set[str]) -> dict[str, Any]:
    what = "operations[" + op_id + "]"
    _check_keys(raw, {"op_id", "type", "retain", "absorb", "field_resolutions", "source_resolutions",
                     "alias_resolutions", "link_resolutions", "child_resolutions", "redirect", "reason"}, what)
    retain_raw = _norm_existing_ref(raw.get("retain"), what + ".retain")
    if "ref" in retain_raw:
        raise ReorgError(what + ".retain 必须是现有对象（临时新对象由 split 创建，不作为合并保留对象）", code="invalid_ref")
    absorb_raw = raw.get("absorb")
    if not isinstance(absorb_raw, (list, tuple)) or not absorb_raw:
        raise ReorgError(what + ".absorb 必须是非空数组", code="invalid_plan")
    absorb = []
    seen_absorb = set()
    for i, item in enumerate(absorb_raw):
        ref = _norm_existing_ref(item, what + ".absorb[" + str(i) + "]")
        if "ref" in ref and ref["ref"] not in earlier_temps:
            raise ReorgError(what + ".absorb 引用的临时键必须来自本变更集更早的 split：" + ref["ref"], code="invalid_ref")
        key = _ref_key(ref)
        if key == _ref_key(retain_raw):
            raise ReorgError(what + " 不能把保留对象列为吸收对象", code="invalid_plan")
        if key in seen_absorb:
            raise ReorgError(what + " 重复列出吸收对象", code="invalid_plan")
        seen_absorb.add(key)
        absorb.append(ref)
    fraw = raw.get("field_resolutions", [])
    if not isinstance(fraw, (list, tuple)):
        raise ReorgError(what + ".field_resolutions 必须是数组", code="invalid_plan")
    field_res = [_normalize_field_resolution(item, what + ".field_resolutions[" + str(i) + "]") for i, item in enumerate(fraw)]
    fnames = [r["field"] for r in field_res]
    if len(set(fnames)) != len(fnames):
        raise ReorgError(what + " 对同一字段重复指定解决方式", code="invalid_plan")
    redirect = raw.get("redirect", True)
    if not isinstance(redirect, bool):
        raise ReorgError(what + ".redirect 必须是布尔值", code="invalid_plan")
    return {
        "op_id": op_id, "type": "merge", "retain": retain_raw, "absorb": absorb,
        "field_resolutions": field_res, "source_resolutions": _normalize_source_resolutions(raw.get("source_resolutions"), what + ".source_resolutions"),
        "alias_resolutions": _norm_alias_res(raw.get("alias_resolutions"), "merge.alias_resolutions"),
        "link_resolutions": _norm_link_res(raw.get("link_resolutions"), "merge.link_resolutions"),
        "child_resolutions": _norm_child_res(raw.get("child_resolutions"), "merge.child_resolutions"),
        "redirect": redirect, "reason": _clean_text(raw.get("reason", ""), what + ".reason", 500),
    }


def _normalize_split(conn, group: int, scope_id: int, raw: Any, op_id: str, known_temps: set[str]) -> dict[str, Any]:
    what = "operations[" + op_id + "]"
    _check_keys(raw, {"op_id", "type", "source", "primary_part", "source_action", "source_fields",
                     "parts", "alias_resolutions", "link_resolutions", "child_resolutions",
                     "redirect_source", "reason"}, what)
    source = _norm_existing_ref(raw.get("source"), what + ".source")
    if "ref" in source:
        raise ReorgError(what + ".source 必须是现有对象", code="invalid_ref")
    action = raw.get("source_action")
    if action not in ("archive", "retain"):
        raise ReorgError(what + ".source_action 必须显式指定 archive 或 retain", code="invalid_plan")
    parts_raw = raw.get("parts")
    if not isinstance(parts_raw, (list, tuple)) or not parts_raw:
        raise ReorgError(what + ".parts 必须是非空数组", code="invalid_plan")
    if len(parts_raw) > MAX_PARTS_PER_SPLIT:
        raise ReorgError(what + ".parts 最多 " + str(MAX_PARTS_PER_SPLIT) + " 项", code="invalid_plan")
    parts = []
    local_temps = set()
    for i, item in enumerate(parts_raw):
        part = _normalize_part(conn, group, scope_id, item, what + ".parts[" + str(i) + "]", known_temps)
        if part["temp_id"] in local_temps:
            raise ReorgError(what + " 内临时键重复：" + part["temp_id"], code="invalid_plan")
        local_temps.add(part["temp_id"])
        parts.append(part)
    primary = raw.get("primary_part")
    redirect_source = raw.get("redirect_source")
    if redirect_source is None:
        redirect_source = action == "archive"
    if not isinstance(redirect_source, bool):
        raise ReorgError(what + ".redirect_source 必须是布尔值", code="invalid_plan")
    if action == "retain" and redirect_source:
        raise ReorgError(what + " 保留源对象时不能把它们重定向到新对象", code="invalid_plan")
    if action == "archive" and redirect_source:
        if not isinstance(primary, str) or primary not in local_temps:
            raise ReorgError(what + " 归档源对象并建立重定向时必须指定本操作的 primary_part", code="invalid_plan")
    elif primary is not None:
        if not isinstance(primary, str) or primary not in local_temps:
            raise ReorgError(what + ".primary_part 必须是本操作某 part 的 temp_id", code="invalid_plan")
    source_fields = raw.get("source_fields")
    if source_fields is not None:
        if action != "retain":
            raise ReorgError(what + ".source_fields 只在 source_action=retain 时允许", code="invalid_plan")
        if not isinstance(source_fields, Mapping):
            raise ReorgError(what + ".source_fields 必须是对象", code="invalid_plan")
        source_fields = dict(source_fields)
    return {
        "op_id": op_id, "type": "split", "source": source, "source_action": action,
        "primary_part": primary if action == "archive" or primary is not None else None,
        "redirect_source": bool(redirect_source), "parts": parts,
        "source_fields": source_fields,
        "alias_resolutions": _norm_alias_res(raw.get("alias_resolutions"), "split.alias_resolutions"),
        "link_resolutions": _norm_link_res(raw.get("link_resolutions"), "split.link_resolutions"),
        "child_resolutions": _norm_child_res(raw.get("child_resolutions"), "split.child_resolutions"),
        "reason": _clean_text(raw.get("reason", ""), what + ".reason", 500),
    }

def _normalize_plan(conn, plan: Any, account_scope_id: int | None = None, group_scope_id: int | None = None) -> dict[str, Any]:
    data = _require_mapping(plan, "plan")
    _check_keys(data, PLAN_KEYS, "plan")
    version = data.get("schema_version", PLAN_SCHEMA_VERSION)
    if version != PLAN_SCHEMA_VERSION or isinstance(version, bool):
        raise ReorgError("只支持重组计划 schema_version=1", code="invalid_plan")
    action = data.get("action_type", APPLY_ACTION)
    if action not in ACTIONS:
        raise ReorgError("未知重组动作：" + repr(action), code="invalid_plan")
    a = data.get("account_scope_id", account_scope_id)
    g = data.get("group_scope_id", group_scope_id)
    if a is None or g is None:
        raise ReorgError("计划必须包含 account_scope_id 与 group_scope_id", code="invalid_plan")
    a, g = _pos_int(a, "account_scope_id"), _pos_int(g, "group_scope_id")
    if account_scope_id is not None and _pos_int(account_scope_id, "account_scope_id") != a:
        raise ReorgError("计划账号范围与请求不一致", code="scope_denied")
    if group_scope_id is not None and _pos_int(group_scope_id, "group_scope_id") != g:
        raise ReorgError("计划群范围与请求不一致", code="scope_denied")
    title = _clean_text(data.get("title", ""), "title", MAX_TITLE)
    if not title:
        title = "知识重组变更集"
    rationale = _clean_text(data.get("rationale", ""), "rationale", MAX_RATIONALE)
    summary = _clean_text(data.get("summary", ""), "summary", MAX_RATIONALE)
    ops_raw = data.get("operations")
    if not isinstance(ops_raw, (list, tuple)) or not 1 <= len(ops_raw) <= MAX_OPERATIONS:
        raise ReorgError("operations 必须是 1 到 " + str(MAX_OPERATIONS) + " 条固定操作", code="invalid_plan")
    if action == REVERT_ACTION:
        if "target_changeset_id" not in data:
            raise ReorgError("补偿撤销计划缺少 target_changeset_id", code="invalid_plan")
        target = _pos_int(data["target_changeset_id"], "target_changeset_id")
        if len(ops_raw) != 1:
            raise ReorgError("补偿撤销计划只能包含一条 revert 操作", code="invalid_plan")
        op = _require_mapping(ops_raw[0], "operations[0]")
        _check_keys(op, {"op_id", "type", "target_changeset_id", "reason"}, "operations[0]")
        if op.get("type") != "revert":
            raise ReorgError("补偿撤销计划的操作类型必须是 revert", code="invalid_plan")
        op_id = _clean_text(op.get("op_id", "revert-1"), "operations[0].op_id", 64, required=True)
        if not re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", op_id):
            raise ReorgError("op_id 非法", code="invalid_plan")
        if _pos_int(op.get("target_changeset_id"), "operations[0].target_changeset_id") != target:
            raise ReorgError("revert 操作与计划的目标变更集不一致", code="invalid_plan")
        return {"schema_version": PLAN_SCHEMA_VERSION, "action_type": REVERT_ACTION,
                "account_scope_id": a, "group_scope_id": g, "title": title, "rationale": rationale,
                "summary": summary, "target_changeset_id": target,
                "operations": [{"op_id": op_id, "type": "revert", "target_changeset_id": target,
                                  "reason": _clean_text(op.get("reason", ""), "operations[0].reason", 500)}]}
    if "target_changeset_id" in data:
        raise ReorgError("只有补偿撤销计划可以带 target_changeset_id", code="invalid_plan")
    # 第一遍：收集所有 split 临时键并检查唯一性/引用的基本形态。
    all_temps: set[str] = set()
    op_ids: set[str] = set()
    for i, raw in enumerate(ops_raw):
        item = _require_mapping(raw, "operations[" + str(i) + "]")
        op_id = item.get("op_id")
        if not isinstance(op_id, str) or not re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$", op_id):
            raise ReorgError("operations[" + str(i) + "].op_id 非法", code="invalid_plan")
        if op_id in op_ids:
            raise ReorgError("op_id 重复：" + op_id, code="invalid_plan")
        op_ids.add(op_id)
        typ = item.get("type")
        if typ not in ("merge", "split"):
            raise ReorgError("不支持的固定操作：" + repr(typ) + "；只允许 merge / split", code="invalid_plan")
        if typ == "split":
            parts = item.get("parts")
            if isinstance(parts, (list, tuple)):
                for j, part in enumerate(parts):
                    if isinstance(part, Mapping):
                        tid = part.get("temp_id")
                        if isinstance(tid, str) and _TEMP_RE.match(tid):
                            if tid in all_temps:
                                raise ReorgError("临时键在变更集内重复：" + tid, code="invalid_plan")
                            all_temps.add(tid)
    earlier: set[str] = set()
    ops: list[dict[str, Any]] = []
    for raw in ops_raw:
        op_id = str(raw["op_id"])
        if raw["type"] == "merge":
            op = _normalize_merge(None, raw, op_id, earlier)
        else:
            op = _normalize_split(conn, g, 0, raw, op_id, all_temps)
            for part in op["parts"]:
                earlier.add(part["temp_id"])
        ops.append(op)
    return {"schema_version": PLAN_SCHEMA_VERSION, "action_type": APPLY_ACTION,
            "account_scope_id": a, "group_scope_id": g, "title": title, "rationale": rationale,
            "summary": summary, "operations": ops}


def plan_digest(normalized_plan: Mapping[str, Any]) -> str:
    return digest({"v": PREVIEW_VERSION, "plan": dict(normalized_plan)})

# ---------------------------------------------------------------- read-only state projection

def _load_snapshot(conn, oid: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, object_type, scope_id, status, version FROM objects WHERE id=?", (int(oid),),
    ).fetchone()
    if row is None:
        return None
    kind = str(row["object_type"])
    table = repo.SUBTYPE_TABLES.get(kind)
    fields: dict[str, Any] = {}
    if table:
        sub = conn.execute("SELECT * FROM " + table + " WHERE object_id=?", (int(oid),)).fetchone()
        if sub is not None:
            fields = {k: sub[k] for k in sub.keys() if k not in ("object_id", "object_type", "scope_id")}
    return {"id": int(row["id"]), "object_type": kind, "scope_id": int(row["scope_id"]),
            "status": str(row["status"]), "version": int(row["version"]), "fields": fields}


def _copy_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    return None if row is None else copy.deepcopy(dict(row))


class _State:
    """在内存中投影一次变更集的对象/关系最终状态；不写数据库。"""

    def __init__(self, conn, scope_set, account: int, group: int, gid: int):
        self.conn = conn
        self.scope_set = scope_set
        self.account = int(account)
        self.group = int(group)
        self.gid = int(gid)
        self.objects: dict[int, dict[str, Any]] = {}
        self.temp_proxy: dict[str, int] = {}
        self.proxy_temp: dict[int, str] = {}
        self.next_proxy = -1
        self.next_synth_rel = -1000000
        self.rel: dict[tuple[str, str], dict[str, Any]] = {}
        self.blocking: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.impact: dict[str, Any] = {"objects": [], "fields": [], "sources": [], "aliases": [],
                                       "links": [], "hierarchy": [], "redirects": [],
                                       "classification_refs": [], "classification_views": [],
                                       "provenance_ranges": []}
        self.source_range_rows: list[dict[str, Any]] = []
        self.temps_created_in_plan: list[str] = []
        self.primary_target_proxy: int | None = None

    def alloc_temp(self, temp_id: str) -> int:
        if temp_id in self.temp_proxy:
            return self.temp_proxy[temp_id]
        proxy = self.next_proxy
        self.next_proxy -= 1
        self.temp_proxy[temp_id] = proxy
        self.proxy_temp[proxy] = temp_id
        return proxy

    def alloc_rel_id(self) -> int:
        value = self.next_synth_rel
        self.next_synth_rel -= 1
        return value

    def add_conflict(self, code: str, message: str, **detail) -> None:
        item = {"code": str(code), "message": str(message)}
        item.update(detail)
        self.blocking.append(item)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def public_ref(self, oid: int) -> dict[str, Any]:
        if oid < 0 and oid in self.proxy_temp:
            return {"object_id": None, "temp_id": self.proxy_temp[oid]}
        return {"object_id": int(oid)}

    def load_existing(self, oid: int, what: str = "对象") -> dict[str, Any] | None:
        if oid in self.objects:
            return self.objects[oid]
        snap = _load_snapshot(self.conn, oid)
        if snap is None:
            self.add_conflict("object_missing", what + " 不存在：object_id=" + str(oid), object_id=int(oid))
            return None
        entry = {
            "key": int(oid), "temp_id": None, "object_type": snap["object_type"],
            "scope_id": int(snap["scope_id"]), "status": snap["status"],
            "version": int(snap["version"]), "fields": copy.deepcopy(snap["fields"]),
            "orig": snap, "orig_status": snap["status"], "orig_version": int(snap["version"]),
            "touched": False, "created": False, "from_temp_created": False,
        }
        self.objects[int(oid)] = entry
        return entry

    def check_ref(self, ref: Mapping[str, Any], what: str, *, allow_temp: bool = True,
                  expected_active: bool = True) -> int | None:
        if "ref" in ref:
            if not allow_temp:
                self.add_conflict("invalid_temp_ref", what + " 不接受临时键引用", ref=ref)
                return None
            temp_id = ref["ref"]
            if temp_id not in self.temp_proxy:
                self.add_conflict("invalid_ref", what + " 引用了未声明临时键：" + temp_id, ref=temp_id)
                return None
            return self.temp_proxy[temp_id]
        oid = int(ref["object_id"])
        entry = self.load_existing(oid, what)
        if entry is None:
            return None
        expected = ref.get("expected_version")
        if expected is not None and int(expected) != int(entry["orig_version"]):
            self.add_conflict(
                "version_conflict",
                what + " 版本冲突：计划基于 v" + str(expected) + "，当前 v" + str(entry["orig_version"]),
                object_id=oid, expected_version=int(expected), current_version=int(entry["orig_version"]),
            )
        if entry["scope_id"] != self.group:
            self.add_conflict("scope_mismatch", what + " 不在当前群作用域，不能参与本群重组",
                              object_id=oid, scope_id=entry["scope_id"], group_scope_id=self.group)
        if expected_active and entry["status"] != "active":
            self.add_conflict("object_archived", what + " 已归档，不能作为有效目标", object_id=oid)
        return oid

    def resolve_target_ref(self, ref: Mapping[str, Any], what: str, *, allow_archived: bool = False,
                           expected_type: str | None = None) -> int | None:
        if "ref" in ref:
            temp_id = ref["ref"]
            if temp_id not in self.temp_proxy:
                self.add_conflict("invalid_ref", what + " 引用了未声明临时键：" + temp_id, ref=temp_id)
                return None
            oid = self.temp_proxy[temp_id]
        else:
            oid = int(ref["object_id"])
            if self.load_existing(oid, what) is None:
                return None
        entry = self.objects[oid]
        if entry["scope_id"] != self.group:
            self.add_conflict("scope_mismatch", what + " 不在当前群作用域", object_id=oid)
        if not allow_archived and entry["status"] != "active":
            self.add_conflict("object_archived", what + " 目标不是有效对象", object_id=oid)
        if expected_type is not None and entry["object_type"] != expected_type:
            self.add_conflict("invalid_target_type", what + " 必须是 " + expected_type + " 对象", object_id=oid)
        return oid

    def projected_version(self, entry: Mapping[str, Any]) -> int:
        if entry["created"]:
            return 1 if entry["status"] == "active" else 2
        if entry["orig_status"] == "active":
            return int(entry["orig_version"]) + (1 if entry["touched"] or entry["status"] != "active" else 0)
        return int(entry["orig_version"]) + (1 if entry["status"] == "active" or entry["touched"] else 0)

    # ---- relation baselines and overlays
    def _rel_set(self, kind: str, key: str, after: Mapping[str, Any] | None,
                 before: Mapping[str, Any] | None | object = ..., ) -> None:
        token = (kind, str(key))
        if token not in self.rel:
            base = None if before is ... else _copy_row(before)
            self.rel[token] = {"before": base, "after": _copy_row(after), "had_before_arg": before is not ...}
        else:
            self.rel[token]["after"] = _copy_row(after)

    def _rel_before(self, kind: str, key: str, current: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        token = (kind, str(key))
        if token in self.rel:
            return self.rel[token]["before"]
        return current

    def _baseline_aliases(self, oid: int) -> dict[str, dict[str, Any]]:
        if oid < 0:
            return {}
        rows = self.conn.execute(
            "SELECT id,alias,target_object_id,scope_id,match_mode,version,created_at,updated_at "
            "FROM aliases WHERE target_object_id=? ORDER BY id", (oid,),
        ).fetchall()
        return {"alias:" + str(r["id"]): dict(r) for r in rows}

    def aliases_for(self, oid: int) -> dict[str, dict[str, Any]]:
        rows = self._baseline_aliases(oid)
        for (kind, key), item in self.rel.items():
            if kind != "alias":
                continue
            rows.pop(key, None)
            after = item["after"]
            if after is not None and int(after["target_object_id"]) == int(oid):
                rows[key] = copy.deepcopy(after)
        return rows

    def _baseline_links(self, oid: int) -> dict[str, dict[str, Any]]:
        if oid < 0:
            return {}
        rows = self.conn.execute(
            "SELECT id,src_object_id,relation,dst_object_id,note,confidence,created_at "
            "FROM links WHERE src_object_id=? OR dst_object_id=? ORDER BY id", (oid, oid),
        ).fetchall()
        return {"link:" + str(r["id"]): dict(r) for r in rows}

    def links_for(self, oid: int) -> dict[str, dict[str, Any]]:
        rows = self._baseline_links(oid)
        for (kind, key), item in self.rel.items():
            if kind != "link":
                continue
            rows.pop(key, None)
            after = item["after"]
            if after is not None and int(oid) in (int(after["src_object_id"]), int(after["dst_object_id"])):
                rows[key] = copy.deepcopy(after)
        return rows

    def _baseline_sources(self, oid: int) -> dict[str, dict[str, Any]]:
        if oid < 0:
            return {}
        rows = self.conn.execute(
            "SELECT object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at "
            "FROM object_sources WHERE object_id=? ORDER BY msg_uid,source_role", (oid,),
        ).fetchall()
        return {"source:" + str(oid) + ":" + str(r["msg_uid"]) + ":" + str(r["source_role"]): dict(r) for r in rows}

    def sources_for(self, oid: int) -> dict[str, dict[str, Any]]:
        rows = self._baseline_sources(oid)
        for (kind, key), item in self.rel.items():
            if kind != "source":
                continue
            rows.pop(key, None)
            after = item["after"]
            if after is not None and int(after["object_id"]) == int(oid):
                rows[key] = copy.deepcopy(after)
        return rows

    def _baseline_children(self, work_oid: int) -> dict[str, dict[str, Any]]:
        if work_oid < 0:
            return {}
        rows = self.conn.execute(
            "SELECT c.object_id,c.work_object_id FROM chapters c JOIN objects o ON o.id=c.object_id "
            "WHERE c.work_object_id=? AND o.status='active' ORDER BY c.object_id", (work_oid,),
        ).fetchall()
        return {"chapter:" + str(r["object_id"]): dict(r) for r in rows}

    def chapter_parent(self, child_oid: int) -> dict[str, Any] | None:
        token = ("chapter_parent", str(child_oid))
        if token in self.rel:
            return copy.deepcopy(self.rel[token]["after"])
        if child_oid < 0:
            entry = self.objects.get(child_oid)
            if entry and entry["object_type"] == "chapter":
                w = entry["fields"].get("work_object_id")
                if _is_int(w):
                    return {"object_id": int(child_oid), "work_object_id": int(w)}
            return None
        row = self.conn.execute("SELECT object_id,work_object_id FROM chapters WHERE object_id=?", (int(child_oid),)).fetchone()
        return None if row is None else dict(row)

    def children_for(self, work_oid: int) -> dict[str, dict[str, Any]]:
        rows = self._baseline_children(work_oid)
        for (kind, key), item in self.rel.items():
            if kind != "chapter_parent":
                continue
            rows.pop(key, None)
            after = item["after"]
            if after is not None and int(after.get("work_object_id", 0)) == int(work_oid):
                cid = int(after["object_id"])
                child_entry = self.objects.get(cid)
                if child_entry is None:
                    child_snap = _load_snapshot(self.conn, cid) if cid > 0 else None
                    active = bool(child_snap and child_snap["status"] == "active")
                else:
                    active = child_entry["status"] == "active"
                if active:
                    rows[key] = {"object_id": cid, "work_object_id": int(after["work_object_id"])}
        return rows

    def redirects(self) -> dict[int, dict[str, Any]]:
        rows: dict[int, dict[str, Any]] = {}
        for row in self.conn.execute(
            "SELECT source_object_id,target_object_id,changeset_id,created_at FROM reorg_redirects ORDER BY source_object_id"
        ).fetchall():
            rows[int(row["source_object_id"])] = dict(row)
        for (kind, key), item in self.rel.items():
            if kind != "redirect":
                continue
            after = item["after"]
            if after is None:
                rows.pop(int(key), None)
            else:
                rows[int(after["source_object_id"])] = copy.deepcopy(after)
        return rows

    def _resolve_redirect_target(self, oid: int, redirects: Mapping[int, Mapping[str, Any]]) -> tuple[int, list[int]]:
        path = [int(oid)]
        seen = {int(oid)}
        cur = int(oid)
        while cur in redirects:
            nxt = int(redirects[cur]["target_object_id"])
            if nxt in seen:
                return None, path + [nxt]
            seen.add(nxt)
            path.append(nxt)
            cur = nxt
        return cur, path

    def plan_redirects(self, new_redirects: Mapping[int, int | None], changeset_id_marker: int | None) -> None:
        """计算一跳规范化重定向；检测环并把被链式指向的旧记录一起压平。"""
        current = self.redirects()
        # 先加入意图，检测环。target None 代表撤销/移除该源的跳转。
        proposed = {int(k): int(v["target_object_id"]) for k, v in current.items()}
        proposed_rows = {int(k): dict(v) for k, v in current.items()}
        touched_sources = set(int(k) for k in new_redirects)
        for source, target in new_redirects.items():
            source = int(source)
            if target is None:
                proposed.pop(source, None)
                proposed_rows.pop(source, None)
            else:
                target = int(target)
                if target == source:
                    self.add_conflict("redirect_cycle", "重定向不能指向自身：object_id=" + str(source), object_id=source)
                    continue
                proposed[source] = target
                proposed_rows[source] = {"source_object_id": source, "target_object_id": target,
                                         "changeset_id": changeset_id_marker, "created_at": None}
        # 全图检测环。
        for start in list(proposed):
            resolved, path = self._resolve_redirect_target(start, proposed_rows)
            if resolved is None:
                self.add_conflict("redirect_cycle", "重定向形成环：" + " -> ".join(map(str, path)),
                                  cycle=path)
                return
        # 规范化为一跳：把所有指向已重定向源的目标压平。
        final_map: dict[int, int] = {}
        for source in list(proposed):
            resolved, path = self._resolve_redirect_target(source, proposed_rows)
            if resolved is None:
                self.add_conflict("redirect_cycle", "重定向形成环：" + " -> ".join(map(str, path)), cycle=path)
                return
            if resolved != source:
                final_map[source] = resolved
        # 记录所有变化的 redirect 行；旧记录被压平时也计入。
        for source in sorted(set(current) | set(final_map)):
            old = current.get(source)
            new_target = final_map.get(source)
            new = None if new_target is None else {
                "source_object_id": int(source), "target_object_id": int(new_target),
                "changeset_id": changeset_id_marker, "created_at": None,
            }
            old_target = None if old is None else int(old["target_object_id"])
            if old_target != new_target or old is None and new is not None:
                # 保留原本未变的 changeset_id/created_at，由执行阶段规范补全。
                key = str(source)
                self._rel_set("redirect", key, new, before=old)
                self.impact["redirects"].append({
                    "source": self.public_ref(int(source)),
                    "before_target": None if old_target is None else self.public_ref(old_target),
                    "after_target": None if new_target is None else self.public_ref(int(new_target)),
                    "action": "remove" if new_target is None else ("add" if old is None else ("update" if old_target != new_target else "keep")),
                })

    def redirects_to_one_hop(self, source_oid: int) -> int:
        rows = self.redirects()
        resolved, _ = self._resolve_redirect_target(source_oid, rows)
        return source_oid if resolved is None else int(resolved)

# ---------------------------------------------------------------- analysis helpers

def _clip(value: Any, limit: int = 180) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    return copy.deepcopy(value) if isinstance(value, (int, float, bool)) or value is None else str(value)[:limit]


def _field_preview(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"preview": _clip(value), "length": len(value)}
    return {"value": value}


def _source_meta(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: row.get(k) for k in ("source_order", "sharing_approved", "approved_by", "approved_at", "created_at")}


def _template_conflicts(kind: str, entries: list[Mapping[str, Any]]) -> None:
    if len(entries) < 2:
        return
    for key in ("template_id", "template_version"):
        vals = [e["fields"].get(key) for e in entries]
        if any(v is not None for v in vals) and len({canonical_json(v) for v in vals}) > 1:
            raise ReorgError(
                "同类 " + kind + " 绑定不同模板/版本，不能把不兼容字段硬塞进一个对象；请建立分类或关系，或创建适合的通用记录。",
                code="merge_template_mismatch", detail={"field": key, "values": vals},
            )
    if kind == "chapter":
        vals = [e["fields"].get("work_object_id") for e in entries]
        if len({canonical_json(v) for v in vals}) > 1:
            raise ReorgError(
                "属于不同作品的章节不能直接合并字段；请先显式移动父子关系，或建立 related_to 关系。",
                code="merge_parent_mismatch", detail={"work_object_id": vals},
            )


def _temp_types_for(plan: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for op in plan.get("operations", []):
        if op.get("type") == "split":
            for part in op.get("parts", []):
                out[part["temp_id"]] = part["object_type"]
    return out


def _precreate_temps(state: _State, plan: Mapping[str, Any]) -> None:
    """为所有 split parts 分配稳定的负代理 id 并校验创建字段。"""
    temp_types = _temp_types_for(plan)
    for op in plan["operations"]:
        if op["type"] != "split":
            continue
        for part in op["parts"]:
            proxy = state.alloc_temp(part["temp_id"])
            if proxy in state.objects:
                continue
            kind = part["object_type"]
            fields = copy.deepcopy(part["fields"])
            # 先建条目，再解析 work_object_id 等对象引用。
            entry = {"key": proxy, "temp_id": part["temp_id"], "object_type": kind,
                     "scope_id": state.group, "status": "active", "version": 1,
                     "fields": fields, "orig": None, "orig_status": None, "orig_version": 0,
                     "touched": True, "created": True, "from_temp_created": True}
            state.objects[proxy] = entry
    for op in plan["operations"]:
        if op["type"] != "split":
            continue
        for part in op["parts"]:
            proxy = state.temp_proxy[part["temp_id"]]
            entry = state.objects[proxy]
            fields = entry["fields"]
            kind = entry["object_type"]
            for name in list(fields):
                if name == "work_object_id":
                    ref = fields[name]
                    if "ref" in ref:
                        tid = ref["ref"]
                        if tid not in state.temp_proxy:
                            state.add_conflict("invalid_ref", "work_object_id 引用未声明临时键：" + tid, temp_id=part["temp_id"])
                            continue
                        if temp_types.get(tid) != "work":
                            state.add_conflict("invalid_target_type", "work_object_id 临时目标必须是 work 类型", temp_id=part["temp_id"], target_temp_id=tid)
                            continue
                        fields[name] = state.temp_proxy[tid]
                    else:
                        target = state.resolve_target_ref(ref, "work_object_id", allow_archived=False, expected_type="work")
                        if target is None:
                            fields[name] = None
                        else:
                            fields[name] = target
                elif name == "author_object_id":
                    oid = fields[name]
                    if oid is not None:
                        row = state.conn.execute(
                            "SELECT 1 FROM group_members gm JOIN objects o ON o.id=gm.member_object_id "
                            "WHERE gm.group_scope_id=? AND gm.member_object_id=? AND gm.active=1 "
                            "AND o.status='active' AND o.object_type='member'",
                            (state.group, oid),
                        ).fetchone()
                        if row is None:
                            state.add_conflict("author_not_group_member", "显式指定的作品作者不是本群有效成员；不会从消息发送者推定作者",
                                               temp_id=part["temp_id"], object_id=oid)
            if kind == "chapter" and fields.get("work_object_id") is None:
                # 缺少可解析父作品已由上一步记录冲突。
                pass
            if kind == "chapter" and "work_object_id" in fields and _is_int(fields["work_object_id"]):
                parent = fields["work_object_id"]
                if parent == proxy:
                    state.add_conflict("hierarchy_cycle", "章节不能把自己作为所属作品", temp_id=part["temp_id"])
    # 临时对象父子依赖不得成环/不得指向章节等非 work。
    for proxy, entry in list(state.objects.items()):
        if not entry["created"] or entry["object_type"] != "chapter":
            continue
        parent = entry["fields"].get("work_object_id")
        if _is_int(parent) and parent in state.objects:
            pe = state.objects[parent]
            if pe["object_type"] != "work":
                state.add_conflict("invalid_target_type", "新章节的所属对象必须是 work", temp_id=entry["temp_id"])
            elif parent < 0:
                # work 对象若被后续操作归档，在末尾统一校验 active child。
                pass


def _alias_rows_in_scope(state: _State, scope_id: int) -> list[dict[str, Any]]:
    """当前/投影中同一 scope 的 aliases（用于新建别名重名检查）。"""
    base: dict[str, dict[str, Any]] = {}
    if scope_id > 0:
        for row in state.conn.execute(
            "SELECT id,alias,target_object_id,scope_id,match_mode,version,created_at,updated_at "
            "FROM aliases WHERE scope_id=? ORDER BY id", (scope_id,),
        ).fetchall():
            base["alias:" + str(row["id"])] = dict(row)
    for (kind, key), item in state.rel.items():
        if kind != "alias":
            continue
        base.pop(key, None)
        after = item["after"]
        if after is not None and int(after.get("scope_id", 0)) == int(scope_id):
            base[key] = copy.deepcopy(after)
    # 通过投影 target 检查别名是否仍被有效对象持有。
    out = []
    for key, row in base.items():
        target = int(row["target_object_id"])
        entry = state.objects.get(target)
        if entry is None:
            if target < 0:
                continue
            status_row = state.conn.execute("SELECT status FROM objects WHERE id=?", (target,)).fetchone()
            if status_row is None or status_row[0] != "active":
                continue
        elif entry["status"] != "active":
            continue
        out.append(row)
    return out

def _public_object_ref(state: _State, oid: int) -> dict[str, Any]:
    return state.public_ref(int(oid))

def _object_label(ref: Mapping[str, Any]) -> str:
    return ("临时对象 $" + ref["temp_id"]) if ref.get("temp_id") else ("对象 #" + str(ref.get("object_id")))

def _vals_equal(left: Any, right: Any) -> bool:
    try:
        return canonical_json(left) == canonical_json(right)
    except (TypeError, ValueError):
        return left == right


def _alias_collides(rows: Mapping[str, Mapping[str, Any]], scope_id: int, alias: str, *, skip_key: str | None = None) -> str | None:
    for key, row in rows.items():
        if key == skip_key:
            continue
        if int(row.get("scope_id", 0)) == int(scope_id) and str(row.get("alias")) == str(alias):
            return key
    return None


def _analyze_merge(state: _State, op: Mapping[str, Any]) -> None:
    ret = state.check_ref(op["retain"], "merge.retain", allow_temp=False)
    if ret is None:
        return
    ret_entry = state.objects[ret]
    if ret_entry["status"] != "active":
        state.add_conflict("object_archived", "合并保留对象已不是有效对象", object_id=ret)
        return
    absorb: list[int] = []
    seen = {ret}
    for i, ref in enumerate(op["absorb"]):
        key = state.check_ref(ref, "merge.absorb[" + str(i) + "]", allow_temp=True)
        if key is None:
            continue
        if key in seen:
            state.add_conflict("duplicate_absorb", "同一对象被重复列为吸收对象", object_id=None if key < 0 else key)
            continue
        seen.add(key)
        entry = state.objects[key]
        if entry["object_type"] != ret_entry["object_type"]:
            raise ReorgError(
                "不同类型（" + str(ret_entry["object_type"]) + " / " + str(entry["object_type"]) +
                "）不能硬塞进旧类型合并；请先建立分类或关系，确实需要新内容时创建适合的对象或通用 record 记录。",
                code="merge_type_mismatch",
                detail={"retain_type": ret_entry["object_type"], "absorb_type": entry["object_type"]},
            )
        if entry["object_type"] == "member":
            raise ReorgError("成员实体跨身份合并不在本任务可执行重组范围；请保留为人工核对项。", code="member_identity_not_allowed")
        if entry["scope_id"] != ret_entry["scope_id"]:
            state.add_conflict("scope_mismatch", "合并对象与保留对象不在同一作用域", object_id=None if key < 0 else key)
            continue
        if entry["status"] != "active":
            state.add_conflict("object_archived", "被吸收对象已归档", object_id=None if key < 0 else key)
            continue
        absorb.append(key)
    if not absorb:
        return
    kind = ret_entry["object_type"]
    entries = [ret_entry] + [state.objects[k] for k in absorb]
    _template_conflicts(kind, entries)
    # ---- 字段冲突逐项解决
    merge_fields = sorted(_updatable_names(kind) - {"char_count"})
    res_map = {r["field"]: r for r in op.get("field_resolutions", [])}
    unknown = sorted(set(res_map) - set(merge_fields))
    if unknown:
        raise ReorgError("field_resolutions 含不可合并字段：" + ", ".join(unknown), code="invalid_field")
    contributor_keys = [ret] + absorb
    new_values = copy.deepcopy(ret_entry["fields"])
    changed_fields: list[str] = []
    content_explicit = False
    for field in merge_fields:
        rv = ret_entry["fields"].get(field)
        incoming = [(k, state.objects[k]["fields"].get(field)) for k in absorb]
        conflict = any(not _vals_equal(val, rv) for _, val in incoming)
        resolution = res_map.get(field)
        if resolution is None:
            if conflict:
                state.add_conflict(
                    "field_conflict", "字段 " + field + " 在合并对象间不一致，需明确保留/选择/写入/拼接策略",
                    object_id=ret, field=field, retained=rv if not isinstance(rv, str) else None,
                )
                state.impact["fields"].append({
                    "object_id": ret, "field": field, "status": "unresolved", "conflict": True,
                    "retained": _field_preview(rv),
                    "incoming": [{"source": state.public_ref(k), "value": _field_preview(v)} for k, v in incoming],
                    "resolution": None, "proposed": None,
                })
            continue
        strategy = resolution["strategy"]
        value: Any
        if strategy == "retain":
            value = rv
        elif strategy == "choose":
            src_key = _ref_key(resolution["source_ref"])
            if src_key not in contributor_keys:
                raise ReorgError("field_resolutions.choose 必须指向保留或吸收对象", code="invalid_resolution", detail={"field": field})
            value = state.objects[src_key]["fields"].get(field)
        elif strategy == "value":
            value = resolution["value"]
        else:
            order_refs = resolution.get("order")
            order_keys = [_ref_key(x) for x in order_refs] if order_refs else contributor_keys
            if any(k not in contributor_keys for k in order_keys):
                raise ReorgError("field_resolutions.append.order 只能引用参与合并的对象", code="invalid_resolution", detail={"field": field})
            parts = []
            for k in order_keys:
                val = state.objects[k]["fields"].get(field)
                if val is None:
                    continue
                if not isinstance(val, str):
                    state.add_conflict("field_append_type", "字段 " + field + " 不是文本，不能用 append 拼接", object_id=k, field=field)
                    parts = []
                    break
                if val:
                    parts.append(val)
            value = resolution.get("separator", "\n\n").join(parts)
        value = _check_scalar(kind, field, value, "field_resolutions[" + field + "].value",
                              required_field=field in set(repo.FIELD_SPECS[kind]["required"]))
        if field == "content":
            content_explicit = True
        if not _vals_equal(value, rv):
            new_values[field] = value
            if field not in changed_fields:
                changed_fields.append(field)
        state.impact["fields"].append({
            "object_id": ret, "field": field, "status": "resolved", "conflict": bool(conflict),
            "retained": _field_preview(rv),
            "incoming": [{"source": state.public_ref(k), "value": _field_preview(v)} for k, v in incoming],
            "resolution": strategy, "proposed": _field_preview(value),
        })
    if kind == "chapter" and content_explicit:
        new_values["char_count"] = len(str(new_values.get("content") or ""))
        if not _vals_equal(new_values["char_count"], ret_entry["fields"].get("char_count")) and "char_count" not in changed_fields:
            changed_fields.append("char_count")
    if "author_object_id" in changed_fields and new_values.get("author_object_id") is not None:
        oid = new_values["author_object_id"]
        row = state.conn.execute(
            "SELECT 1 FROM group_members gm JOIN objects o ON o.id=gm.member_object_id "
            "WHERE gm.group_scope_id=? AND gm.member_object_id=? AND gm.active=1 AND o.status='active'",
            (state.group, oid),
        ).fetchone()
        if row is None:
            state.add_conflict("author_not_group_member", "显式选定的作者不是本群有效成员", object_id=ret, field="author_object_id")
    if changed_fields:
        ret_entry["fields"] = new_values
        ret_entry["touched"] = True

    # ---- 来源：迁移、去重、冲突保留
    used_source_res: set[tuple[str, str]] = set()
    target_sources = state.sources_for(ret)
    for abs_key in absorb:
        for skey, srow in list(state.sources_for(abs_key).items()):
            uid, role = str(srow["msg_uid"]), str(srow["source_role"])
            tkey = "source:" + str(ret) + ":" + uid + ":" + role
            existing_target = target_sources.get(tkey)
            if existing_target is None:
                new_row = copy.deepcopy(srow)
                new_row["object_id"] = ret
                state._rel_set("source", skey, None, before=srow)
                state._rel_set("source", tkey, new_row, before=None)
                target_sources[tkey] = new_row
                state.impact["sources"].append({
                    "action": "move", "status": "resolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "before": _clip(srow), "after": _clip(new_row),
                })
                ret_entry["touched"] = True
                continue
            if _vals_equal(_source_meta(existing_target), _source_meta(srow)):
                state._rel_set("source", skey, None, before=srow)
                state.impact["sources"].append({
                    "action": "dedupe", "status": "resolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "reason": "identical_source_key_metadata",
                })
                ret_entry["touched"] = True
                continue
            resolution = next((r for r in op.get("source_resolutions", [])
                               if r["msg_uid"] == uid and r["source_role"] == role), None)
            diff_fields = [k for k in _source_meta(srow) if not _vals_equal(existing_target.get(k), srow.get(k))]
            if resolution is None:
                state.add_conflict(
                    "source_conflict", "来源 " + uid + "(" + role + ") 在保留对象已有元数据不同的同键记录，需明确保留哪方或换角色保留双方证据",
                    msg_uid=uid, source_role=role, differing_fields=diff_fields,
                    from_object=state.public_ref(abs_key), to_object=state.public_ref(ret),
                )
                state.impact["sources"].append({
                    "action": "conflict", "status": "unresolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "differing_fields": diff_fields,
                    "target": _clip(existing_target), "incoming": _clip(srow), "resolution": None,
                })
                continue
            used_source_res.add((uid, role))
            strategy = resolution["strategy"]
            if strategy in ("keep_target", "dedupe"):
                state._rel_set("source", skey, None, before=srow)
                action = "keep_target" if strategy == "keep_target" else "dedupe"
                state.impact["sources"].append({
                    "action": "conflict_resolved", "status": "resolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "differing_fields": diff_fields, "resolution": strategy,
                    "target": _clip(existing_target), "incoming": _clip(srow),
                })
            elif strategy == "keep_source":
                updated = copy.deepcopy(existing_target)
                for meta_key in _source_meta(srow):
                    updated[meta_key] = srow.get(meta_key)
                state._rel_set("source", tkey, updated, before=existing_target)
                target_sources[tkey] = updated
                state._rel_set("source", skey, None, before=srow)
                state.impact["sources"].append({
                    "action": "conflict_resolved", "status": "resolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "differing_fields": diff_fields, "resolution": "keep_source",
                    "before": _clip(existing_target), "after": _clip(updated),
                })
            else:  # move_role
                new_role = resolution["new_role"]
                tkey2 = "source:" + str(ret) + ":" + uid + ":" + new_role
                if tkey2 in target_sources:
                    state.add_conflict("source_role_collision", "move_role 目标角色 " + new_role + " 已有同消息来源",
                                       msg_uid=uid, new_role=new_role)
                    continue
                new_row = copy.deepcopy(srow)
                new_row["object_id"] = ret
                new_row["source_role"] = new_role
                state._rel_set("source", skey, None, before=srow)
                state._rel_set("source", tkey2, new_row, before=None)
                target_sources[tkey2] = new_row
                state.impact["sources"].append({
                    "action": "conflict_resolved", "status": "resolved", "msg_uid": uid, "source_role": role,
                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                    "differing_fields": diff_fields, "resolution": "move_role", "new_role": new_role,
                    "target": _clip(existing_target), "incoming": _clip(new_row),
                })
            ret_entry["touched"] = True
    unused_source = [r for r in op.get("source_resolutions", []) if (r["msg_uid"], r["source_role"]) not in used_source_res]
    if unused_source:
        raise ReorgError("source_resolutions 指定了不存在或无需冲突处理的来源：" + repr(unused_source[0]), code="invalid_resolution")

    # ---- 别名
    target_aliases = state.aliases_for(ret)
    alias_res = {r["alias_id"]: r for r in op.get("alias_resolutions", [])}
    used_alias: set[int] = set()
    for abs_key in absorb:
        for akey, arow in list(state.aliases_for(abs_key).items()):
            alias_id = int(arow["id"])
            collision_key = _alias_collides(target_aliases, int(arow["scope_id"]), str(arow["alias"]))
            res = alias_res.get(alias_id)
            action = res["action"] if res else ("move" if collision_key is None else None)
            if res is not None:
                used_alias.add(alias_id)
            if action is None:
                state.add_conflict("alias_conflict", "别名 '" + str(arow["alias"]) + "' 迁移到保留对象会与现有别名冲突",
                                   alias_id=alias_id, object_id=ret, field="alias")
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                                                "action": "needs_review", "status": "unresolved"})
                continue
            if action == "move":
                if collision_key is not None:
                    state.add_conflict("alias_conflict", "别名 '" + str(arow["alias"]) + "' 已存在于目标；请改为 dedupe/drop/keep",
                                       alias_id=alias_id, object_id=ret, field="alias")
                    state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                    "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                                                    "action": "move", "status": "unresolved"})
                    continue
                new_row = copy.deepcopy(arow)
                new_row["target_object_id"] = ret
                new_row["version"] = int(arow.get("version", 1)) + 1
                state._rel_set("alias", akey, new_row, before=arow)
                target_aliases[akey] = new_row
                ret_entry["touched"] = True
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                                                "action": "move", "status": "resolved"})
            elif action == "dedupe":
                if collision_key is None:
                    state.add_conflict("invalid_resolution", "alias_id=" + str(alias_id) + " 在目标没有可去重的同别名",
                                       alias_id=alias_id, object_id=ret)
                    continue
                state._rel_set("alias", akey, None, before=arow)
                ret_entry["touched"] = True
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(abs_key), "to": state.public_ref(ret),
                                                "action": "dedupe", "status": "resolved"})
            elif action == "drop":
                state._rel_set("alias", akey, None, before=arow)
                ret_entry["touched"] = True
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(abs_key), "to": None,
                                                "action": "drop", "status": "resolved"})
            else:  # keep on archived source
                state.warn("别名 '" + str(arow["alias"]) + "' 保留在归档来源 #" + str(abs_key) + "，不会参与有效对象匹配")
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(abs_key), "to": state.public_ref(abs_key),
                                                "action": "keep_source_archived", "status": "resolved"})
    unused_alias = [r for r in op.get("alias_resolutions", []) if r["alias_id"] not in used_alias]
    if unused_alias:
        raise ReorgError("alias_resolutions 指向了不存在或不属于被吸收对象的别名", code="invalid_resolution")

    # ---- 关系 Links：默认待核对，逐条显式 redirect/dedupe/drop/keep
    absorb_set = set(absorb)
    seen_links: set[str] = set()
    link_res = {r["link_id"]: r for r in op.get("link_resolutions", [])}
    used_link: set[int] = set()
    all_links: dict[str, dict[str, Any]] = {}
    for abs_key in absorb:
        for lkey, lrow in state.links_for(abs_key).items():
            if lkey not in all_links:
                all_links[lkey] = lrow
    for lkey, lrow in all_links.items():
        if lkey in seen_links:
            continue
        seen_links.add(lkey)
        link_id = int(lrow["id"])
        res = link_res.get(link_id)
        if res is not None:
            used_link.add(link_id)
        action = res["action"] if res else None
        src, dst, relation = int(lrow["src_object_id"]), int(lrow["dst_object_id"]), str(lrow["relation"])
        before_public = {"link_id": link_id, "src": state.public_ref(src), "dst": state.public_ref(dst), "relation": relation}
        if action is None:
            state.add_conflict("link_unresolved", "关系 #" + str(link_id) + " 涉及被吸收对象；默认不静默重定向，请显式选择 redirect/drop/dedupe/keep",
                               link_id=link_id, object_id=ret)
            state.impact["links"].append({**before_public, "action": "needs_review", "status": "unresolved", "after": None})
            continue
        if action == "keep":
            state.warn("关系 #" + str(link_id) + " 按显式决定保留，可能仍指向已归档来源")
            state.impact["links"].append({**before_public, "action": "keep", "status": "resolved", "after": before_public})
            continue
        if action == "drop":
            state._rel_set("link", lkey, None, before=lrow)
            ret_entry["touched"] = True
            state.impact["links"].append({**before_public, "action": "drop", "status": "resolved", "after": None})
            continue
        new_src = ret if src in absorb_set else src
        new_dst = ret if dst in absorb_set else dst
        if new_src == new_dst:
            state.add_conflict("link_self_redirect", "关系 #" + str(link_id) + " 重定向后两端都是保留对象；请明确 drop/dedupe",
                               link_id=link_id, object_id=ret)
            state.impact["links"].append({**before_public, "action": action, "status": "unresolved", "after": None})
            continue
        current_links = state.links_for(ret)
        # 也要考虑同计划中其它被重定向至保留对象的关系。
        for k in (new_src, new_dst):
            if k != ret:
                current_links.update(state.links_for(k))
        collision = None
        for ckey, crow in current_links.items():
            if ckey == lkey:
                continue
            if (int(crow["src_object_id"]), str(crow["relation"]), int(crow["dst_object_id"])) == (new_src, relation, new_dst):
                collision = ckey
                break
        if action == "dedupe":
            if collision is None:
                state.add_conflict("invalid_resolution", "关系 #" + str(link_id) + " 重定向后没有可去重的重复关系",
                                   link_id=link_id, object_id=ret)
                state.impact["links"].append({**before_public, "action": "dedupe", "status": "unresolved", "after": None})
                continue
            state._rel_set("link", lkey, None, before=lrow)
            ret_entry["touched"] = True
            state.impact["links"].append({**before_public, "action": "dedupe", "status": "resolved", "after": None,
                                            "deduped_against": collision})
            continue
        if collision is not None:
            state.add_conflict("link_duplicate", "关系 #" + str(link_id) + " 重定向后与已有关系重复；请显式 dedupe 或 drop",
                               link_id=link_id, object_id=ret)
            state.impact["links"].append({**before_public, "action": "redirect", "status": "unresolved", "after": None})
            continue
        new_row = copy.deepcopy(lrow)
        new_row["src_object_id"] = new_src
        new_row["dst_object_id"] = new_dst
        state._rel_set("link", lkey, new_row, before=lrow)
        ret_entry["touched"] = True
        for endpoint in {new_src, new_dst, src, dst}:
            if endpoint == ret or endpoint in absorb_set:
                continue
            other = state.load_existing(endpoint, "关系端点")
            if other is not None and other["status"] == "active":
                other["touched"] = True
        after_public = {"link_id": link_id, "src": state.public_ref(new_src),
                        "dst": state.public_ref(new_dst), "relation": relation}
        state.impact["links"].append({**before_public, "action": "redirect", "status": "resolved", "after": after_public})
    unused_link = [r for r in op.get("link_resolutions", []) if r["link_id"] not in used_link]
    if unused_link:
        raise ReorgError("link_resolutions 指向了不存在或不涉及被吸收对象的关系", code="invalid_resolution")

    # ---- 父子结构（合并 work 时吸收作品的章节）
    used_child: set[int] = set()
    child_res = {r["child_object_id"]: r for r in op.get("child_resolutions", [])}
    if kind == "work":
        for abs_key in absorb:
            for ckey, crow in list(state.children_for(abs_key).items()):
                cid = int(crow["object_id"])
                res = child_res.get(cid)
                before_parent = abs_key
                if res is None:
                    state.add_conflict("child_parent_unresolved", "章节 #" + str(cid) + " 仍挂在将归档的作品下；请显式 move 或 keep",
                                       child_object_id=cid, object_id=ret)
                    state.impact["hierarchy"].append({"kind": "chapter_parent", "object_id": cid,
                                                      "before_parent": state.public_ref(before_parent),
                                                      "after_parent": state.public_ref(ret), "action": "needs_review",
                                                      "status": "unresolved"})
                    continue
                used_child.add(cid)
                if res["action"] == "keep":
                    state.add_conflict("child_would_be_orphaned", "作品 #" + str(abs_key) + " 将被归档；章节 #" + str(cid) + " 不能保留在其下",
                                       child_object_id=cid, object_id=ret)
                    state.impact["hierarchy"].append({"kind": "chapter_parent", "object_id": cid,
                                                      "before_parent": state.public_ref(before_parent),
                                                      "after_parent": None, "action": "keep", "status": "unresolved"})
                    continue
                after_row = {"object_id": cid, "work_object_id": ret}
                state._rel_set("chapter_parent", str(cid), after_row, before=crow)
                child_entry = state.load_existing(cid, "章节")
                if child_entry is not None:
                    child_entry["fields"]["work_object_id"] = ret
                    child_entry["touched"] = True
                ret_entry["touched"] = True
                state.impact["hierarchy"].append({"kind": "chapter_parent", "object_id": cid,
                                                  "before_parent": state.public_ref(before_parent),
                                                  "after_parent": state.public_ref(ret), "action": "move",
                                                  "status": "resolved"})
    unused_child = [r for r in op.get("child_resolutions", []) if r["child_object_id"] not in used_child]
    if unused_child:
        raise ReorgError("child_resolutions 指向了不存在或不属于被吸收作品的章节", code="invalid_resolution")

    # ---- 重定向与归档吸收对象
    if op.get("redirect", True):
        planned = {k: ret for k in absorb}
        # 只记录本操作新涉及的 redirect；plan_redirects 同时压平旧链。
        state.plan_redirects(planned, None)
    for abs_key in absorb:
        entry = state.objects[abs_key]
        entry["status"] = "archived"
        entry["touched"] = True
    ret_entry["touched"] = True

def _analyze_split(state: _State, op: Mapping[str, Any]) -> None:
    src = state.check_ref(op["source"], "split.source", allow_temp=False)
    if src is None:
        return
    src_entry = state.objects[src]
    if src_entry["status"] != "active":
        state.add_conflict("object_archived", "拆分源对象已不是有效对象", object_id=src)
        return
    kind = src_entry["object_type"]
    if kind == "member":
        raise ReorgError("成员实体不能通过重组拆分或推定身份；请保留为人工核对项。", code="member_identity_not_allowed")
    keep_source = op["source_action"] == "retain"
    raw_source_fields = op.get("source_fields")
    if raw_source_fields is not None:
        sf = _normalize_fields(raw_source_fields, kind, create=False, what="split.source_fields")
        for name, value in sf.items():
            if not _vals_equal(src_entry["fields"].get(name), value):
                src_entry["fields"][name] = value
                src_entry["touched"] = True
        if kind == "chapter" and "content" in sf:
            src_entry["fields"]["char_count"] = len(str(sf["content"]))
        if "author_object_id" in sf and sf.get("author_object_id") is not None:
            oid = sf["author_object_id"]
            row = state.conn.execute(
                "SELECT 1 FROM group_members gm JOIN objects o ON o.id=gm.member_object_id "
                "WHERE gm.group_scope_id=? AND gm.member_object_id=? AND gm.active=1 AND o.status='active'",
                (state.group, oid),
            ).fetchone()
            if row is None:
                state.add_conflict("author_not_group_member", "显式指定的作者不是本群有效成员", object_id=src)
    proxy_by_temp = {p["temp_id"]: state.temp_proxy[p["temp_id"]] for p in op["parts"]}
    # ---- 新对象的原文范围、保留内容来源、新别名、新关系
    for part in op["parts"]:
        temp_id = part["temp_id"]
        proxy = proxy_by_temp[temp_id]
        entry = state.objects.get(proxy)
        if entry is None:
            continue
        if len(part["source_refs"]) < 1:
            state.add_conflict("source_range_required", "拆分新对象必须记录原文/来源范围", temp_id=temp_id)
        attached: set[tuple[str, str]] = set()
        for sref in part["source_refs"]:
            start, end = sref["range"]
            uid, role = sref["msg_uid"], sref["source_role"]
            state.source_range_rows.append({"object_id": proxy, "part_key": temp_id, "msg_uid": uid,
                                            "source_role": role, "range_start": int(start), "range_end": int(end),
                                            "excerpt": sref["excerpt"], "attach": bool(sref["attach"])})
            state.impact["provenance_ranges"].append({
                "part": state.public_ref(proxy), "msg_uid": uid, "source_role": role,
                "range": [int(start), int(end)], "excerpt_preview": _clip(sref["excerpt"], 120),
                "excerpt_length": len(sref["excerpt"]), "excerpt_digest": digest(sref["excerpt"]),
                "attach": bool(sref["attach"]), "status": "planned",
            })
            if not sref["attach"] or (uid, role) in attached:
                continue
            skey = "source:" + str(proxy) + ":" + uid + ":" + role
            if skey in state.sources_for(proxy):
                continue
            srow = {"object_id": proxy, "msg_uid": uid, "source_role": role, "source_order": 0,
                    "sharing_approved": 0, "approved_by": "", "approved_at": None, "created_at": None}
            state._rel_set("source", skey, srow, before=None)
            attached.add((uid, role))
            state.impact["sources"].append({
                "action": "attach_range", "status": "resolved", "msg_uid": uid, "source_role": role,
                "from": None, "to": state.public_ref(proxy), "after": _clip(srow),
            })
        # 新对象的别名（只接受显式新建；同 scope 重名需核对）
        for idx, alias_spec in enumerate(part["aliases"]):
            scope_id = int(entry["scope_id"])
            existing_scope = _alias_rows_in_scope(state, scope_id)
            if any(str(r["alias"]) == alias_spec["alias"] for r in existing_scope):
                state.add_conflict("alias_conflict", "新对象的别名 '" + alias_spec["alias"] + "' 在当前群已有别名，请先人工核对",
                                   temp_id=temp_id, field="alias")
                state.impact["aliases"].append({"alias_id": None, "alias": alias_spec["alias"],
                                                "from": None, "to": state.public_ref(proxy),
                                                "action": "create", "status": "unresolved"})
                continue
            rid = state.alloc_rel_id()
            akey = "alias:new:" + temp_id + ":" + str(idx)
            arow = {"id": rid, "alias": alias_spec["alias"], "target_object_id": proxy,
                    "scope_id": scope_id, "match_mode": alias_spec["match_mode"], "version": 1,
                    "created_at": None, "updated_at": None}
            state._rel_set("alias", akey, arow, before=None)
            state.impact["aliases"].append({"alias_id": None, "alias": alias_spec["alias"],
                                            "from": None, "to": state.public_ref(proxy),
                                            "action": "create", "status": "resolved"})
        # 新对象间的显式关系
        for idx, link_spec in enumerate(part["links"]):
            target = state.resolve_target_ref(link_spec["to"], "split.parts[" + temp_id + "].links.to", allow_archived=False)
            if target is None:
                state.impact["links"].append({"link_id": None, "src": state.public_ref(proxy),
                                              "relation": link_spec["relation"], "action": "create",
                                              "status": "unresolved"})
                continue
            if target == proxy:
                state.add_conflict("link_self", "新对象不能与自己建立 Link", temp_id=temp_id)
                continue
            if link_spec["direction"] == "out":
                s_oid, d_oid = proxy, target
            else:
                s_oid, d_oid = target, proxy
            s_entry, d_entry = state.objects[s_oid], state.objects[d_oid]
            decision = sp.check_link(int(s_entry["scope_id"]), int(d_entry["scope_id"]), state.gid)
            if not decision.allowed:
                state.add_conflict(decision.code, "新关系违反作用域规则：" + decision.message, temp_id=temp_id)
                continue
            current = {}
            current.update(state.links_for(s_oid))
            current.update(state.links_for(d_oid))
            if any((int(r["src_object_id"]), str(r["relation"]), int(r["dst_object_id"])) == (s_oid, link_spec["relation"], d_oid)
                   for r in current.values()):
                state.add_conflict("link_duplicate", "新关系与现有关系完全相同，不能重复创建", temp_id=temp_id)
                state.impact["links"].append({"link_id": None, "src": state.public_ref(s_oid),
                                              "dst": state.public_ref(d_oid), "relation": link_spec["relation"],
                                              "action": "create", "status": "unresolved"})
                continue
            lid = state.alloc_rel_id()
            lkey = "link:new:" + temp_id + ":" + str(idx)
            lrow = {"id": lid, "src_object_id": s_oid, "relation": link_spec["relation"],
                    "dst_object_id": d_oid, "note": link_spec["note"], "confidence": 1.0,
                    "created_at": None}
            state._rel_set("link", lkey, lrow, before=None)
            if target > 0:
                te = state.objects[target]
                if te["status"] == "active" and not te["created"]:
                    te["touched"] = True
            state.impact["links"].append({"link_id": None, "src": state.public_ref(s_oid),
                                          "dst": state.public_ref(d_oid), "relation": link_spec["relation"],
                                          "action": "create", "status": "resolved"})
    # ---- 源对象别名去向
    alias_res = {r["alias_id"]: r for r in op.get("alias_resolutions", [])}
    used_alias: set[int] = set()
    for akey, arow in list(state.aliases_for(src).items()):
        alias_id = int(arow["id"])
        res = alias_res.get(alias_id)
        if res is not None:
            used_alias.add(alias_id)
        action = res["action"] if res else ("keep" if keep_source else None)
        if action is None:
            state.add_conflict("alias_unresolved", "拆分源归档时别名 '" + str(arow["alias"]) + "' 需显式 move/drop/dedupe/keep",
                               alias_id=alias_id, object_id=src)
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": None,
                                            "action": "needs_review", "status": "unresolved"})
            continue
        if action == "keep":
            if not keep_source:
                state.warn("别名 '" + str(arow["alias"]) + "' 显式保留在归档来源 #" + str(src))
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": state.public_ref(src),
                                            "action": "keep", "status": "resolved"})
            continue
        if action == "drop":
            state._rel_set("alias", akey, None, before=arow)
            src_entry["touched"] = True
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": None,
                                            "action": "drop", "status": "resolved"})
            continue
        target = state.resolve_target_ref(res["to"], "split.alias_resolutions.to", allow_archived=False) if res and "to" in res else None
        if target is None:
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": None,
                                            "action": action, "status": "unresolved"})
            continue
        if target == src:
            state.add_conflict("alias_conflict", "别名移动目标不能是同一源对象", alias_id=alias_id, object_id=src)
            continue
        collision = _alias_collides(state.aliases_for(target), int(arow["scope_id"]), str(arow["alias"]))
        if action == "move":
            if collision is not None:
                state.add_conflict("alias_conflict", "别名 '" + str(arow["alias"]) + "' 移到目标时冲突", alias_id=alias_id, object_id=src)
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(src), "to": state.public_ref(target),
                                                "action": "move", "status": "unresolved"})
                continue
            new_row = copy.deepcopy(arow)
            new_row["target_object_id"] = target
            new_row["version"] = int(arow.get("version", 1)) + 1
            state._rel_set("alias", akey, new_row, before=arow)
            src_entry["touched"] = True
            if target > 0:
                te = state.objects[target]
                if te["status"] == "active" and not te["created"]:
                    te["touched"] = True
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": state.public_ref(target),
                                            "action": "move", "status": "resolved"})
        else:  # dedupe
            if collision is None:
                state.add_conflict("invalid_resolution", "别名 #" + str(alias_id) + " 目标没有同名可去重别名",
                                   alias_id=alias_id, object_id=src)
                state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                                "from": state.public_ref(src), "to": state.public_ref(target),
                                                "action": "dedupe", "status": "unresolved"})
                continue
            state._rel_set("alias", akey, None, before=arow)
            src_entry["touched"] = True
            state.impact["aliases"].append({"alias_id": alias_id, "alias": arow["alias"],
                                            "from": state.public_ref(src), "to": state.public_ref(target),
                                            "action": "dedupe", "status": "resolved"})
    unused_alias = [r for r in op.get("alias_resolutions", []) if r["alias_id"] not in used_alias]
    if unused_alias:
        raise ReorgError("alias_resolutions 指向了不存在或不属于拆分源对象的别名", code="invalid_resolution")

    # ---- 源对象关系去向
    link_res = {r["link_id"]: r for r in op.get("link_resolutions", [])}
    used_link: set[int] = set()
    for lkey, lrow in list(state.links_for(src).items()):
        link_id = int(lrow["id"])
        res = link_res.get(link_id)
        if res is not None:
            used_link.add(link_id)
        action = res["action"] if res else ("keep" if keep_source else None)
        old_src, old_dst = int(lrow["src_object_id"]), int(lrow["dst_object_id"])
        relation = str(lrow["relation"])
        before_public = {"link_id": link_id, "src": state.public_ref(old_src),
                         "dst": state.public_ref(old_dst), "relation": relation}
        if action is None:
            state.add_conflict("link_unresolved", "关系 #" + str(link_id) + " 涉及拆分源；请显式 redirect/drop/dedupe/keep，不静默重定向",
                               link_id=link_id, object_id=src)
            state.impact["links"].append({**before_public, "action": "needs_review", "status": "unresolved", "after": None})
            continue
        if action == "keep":
            if not keep_source:
                state.warn("关系 #" + str(link_id) + " 显式保留在归档拆分源上")
            state.impact["links"].append({**before_public, "action": "keep", "status": "resolved", "after": before_public})
            continue
        if action == "drop":
            state._rel_set("link", lkey, None, before=lrow)
            src_entry["touched"] = True
            state.impact["links"].append({**before_public, "action": "drop", "status": "resolved", "after": None})
            continue
        target = state.resolve_target_ref(res["to"], "split.link_resolutions.to", allow_archived=False) if res and "to" in res else None
        if target is None:
            state.impact["links"].append({**before_public, "action": action, "status": "unresolved", "after": None})
            continue
        new_src, new_dst = (target, old_dst) if old_src == src else (old_src, target)
        if new_src == new_dst:
            state.add_conflict("link_self_redirect", "关系 #" + str(link_id) + " 重定向后两端相同", link_id=link_id, object_id=src)
            state.impact["links"].append({**before_public, "action": action, "status": "unresolved", "after": None})
            continue
        # 检查目标端点存在与作用域
        s_ent = state.objects.get(new_src); d_ent = state.objects.get(new_dst)
        if s_ent is None and new_src > 0:
            s_ent = state.load_existing(new_src, "关系端点")
        if d_ent is None and new_dst > 0:
            d_ent = state.load_existing(new_dst, "关系端点")
        if s_ent is None or d_ent is None:
            continue
        decision = sp.check_link(int(s_ent["scope_id"]), int(d_ent["scope_id"]), state.gid)
        if not decision.allowed:
            state.add_conflict(decision.code, "重定向关系违反作用域规则：" + decision.message, link_id=link_id, object_id=src)
            continue
        current = {}
        current.update(state.links_for(new_src))
        current.update(state.links_for(new_dst))
        collision = next((ck for ck, cr in current.items() if ck != lkey and
                           (int(cr["src_object_id"]), str(cr["relation"]), int(cr["dst_object_id"])) == (new_src, relation, new_dst)), None)
        if action == "dedupe":
            if collision is None:
                state.add_conflict("invalid_resolution", "关系 #" + str(link_id) + " 重定向后没有可去重关系", link_id=link_id, object_id=src)
                state.impact["links"].append({**before_public, "action": "dedupe", "status": "unresolved", "after": None})
                continue
            state._rel_set("link", lkey, None, before=lrow)
            src_entry["touched"] = True
            state.impact["links"].append({**before_public, "action": "dedupe", "status": "resolved", "after": None})
            continue
        if collision is not None:
            state.add_conflict("link_duplicate", "关系 #" + str(link_id) + " 重定向后与已有关系重复；请 dedupe/drop", link_id=link_id, object_id=src)
            state.impact["links"].append({**before_public, "action": "redirect", "status": "unresolved", "after": None})
            continue
        new_row = copy.deepcopy(lrow)
        new_row["src_object_id"] = new_src
        new_row["dst_object_id"] = new_dst
        state._rel_set("link", lkey, new_row, before=lrow)
        src_entry["touched"] = True
        for endpoint in {new_src, new_dst, old_src, old_dst}:
            if endpoint == src or endpoint < 0:
                continue
            other = state.objects.get(endpoint)
            if other is not None and other["status"] == "active" and not other["created"]:
                other["touched"] = True
        state.impact["links"].append({**before_public, "action": "redirect", "status": "resolved",
                                      "after": {"link_id": link_id, "src": state.public_ref(new_src),
                                                "dst": state.public_ref(new_dst), "relation": relation}})
    unused_link = [r for r in op.get("link_resolutions", []) if r["link_id"] not in used_link]
    if unused_link:
        raise ReorgError("link_resolutions 指向了不存在或不属于拆分源的关系", code="invalid_resolution")

    # ---- 父子结构（拆分 work 时章节向新作品/保留源的离职）
    child_res = {r["child_object_id"]: r for r in op.get("child_resolutions", [])}
    used_child: set[int] = set()
    if kind == "work":
        for ckey, crow in list(state.children_for(src).items()):
            cid = int(crow["object_id"])
            res = child_res.get(cid)
            if res is not None:
                used_child.add(cid)
            action = res["action"] if res else ("keep" if keep_source else None)
            before_public = {"kind": "chapter_parent", "object_id": cid,
                             "before_parent": state.public_ref(src)}
            if action is None:
                state.add_conflict("child_parent_unresolved", "章节 #" + str(cid) + " 仍挂在将归档的拆分源下；请显式 move/keep",
                                   child_object_id=cid, object_id=src)
                state.impact["hierarchy"].append({**before_public, "after_parent": None, "action": "needs_review", "status": "unresolved"})
                continue
            if action == "keep":
                if not keep_source:
                    state.add_conflict("child_would_be_orphaned", "拆分源将归档，章节 #" + str(cid) + " 不能保留在其下",
                                       child_object_id=cid, object_id=src)
                    state.impact["hierarchy"].append({**before_public, "after_parent": state.public_ref(src), "action": "keep", "status": "unresolved"})
                else:
                    state.impact["hierarchy"].append({**before_public, "after_parent": state.public_ref(src), "action": "keep", "status": "resolved"})
                continue
            target = state.resolve_target_ref(res["to"], "split.child_resolutions.to", allow_archived=False, expected_type="work") if res else None
            if target is None:
                state.impact["hierarchy"].append({**before_public, "after_parent": None, "action": "move", "status": "unresolved"})
                continue
            if target in (src, cid):
                state.add_conflict("hierarchy_cycle", "章节 #" + str(cid) + " 不能挂到自身或原作品/自身形成环", child_object_id=cid, object_id=src)
                state.impact["hierarchy"].append({**before_public, "after_parent": None, "action": "move", "status": "unresolved"})
                continue
            after_row = {"object_id": cid, "work_object_id": target}
            state._rel_set("chapter_parent", str(cid), after_row, before=crow)
            child_entry = state.load_existing(cid, "章节")
            if child_entry is not None:
                child_entry["fields"]["work_object_id"] = target
                child_entry["touched"] = True
            if target > 0:
                te = state.objects[target]
                if te["status"] == "active" and not te["created"]:
                    te["touched"] = True
            src_entry["touched"] = True
            state.impact["hierarchy"].append({**before_public, "after_parent": state.public_ref(target),
                                              "action": "move", "status": "resolved"})
    unused_child = [r for r in op.get("child_resolutions", []) if r["child_object_id"] not in used_child]
    if unused_child:
        raise ReorgError("child_resolutions 指向了不存在或不属于拆分源的章节", code="invalid_resolution")
    # ---- 源的显式保留/归档与重定向
    if keep_source:
        if src_entry["fields"] != state.objects[src]["orig"]["fields"]:
            src_entry["touched"] = True
    else:
        src_entry["status"] = "archived"
        src_entry["touched"] = True
        if op.get("redirect_source", True):
            primary = proxy_by_temp[op["primary_part"]]
            state.plan_redirects({src: primary}, None)

# ---------------------------------------------------------------- snapshots, fingerprint, classification impact

def _collect_relation_snapshot(state: _State) -> list[dict[str, Any]]:
    tokens: dict[tuple[str, str], dict[str, Any] | None] = {}
    for oid, entry in state.objects.items():
        for key, row in state.aliases_for(oid).items():
            tokens[("alias", key)] = row
        for key, row in state.links_for(oid).items():
            tokens[("link", key)] = row
        for key, row in state.sources_for(oid).items():
            tokens[("source", key)] = row
        if entry["object_type"] == "work":
            for key, row in state.children_for(oid).items():
                tokens[("chapter_parent", str(row["object_id"]))] = row
        if entry["object_type"] == "chapter":
            cp = state.chapter_parent(oid)
            if cp is not None:
                tokens[("chapter_parent", str(oid))] = cp
    redirects = state.redirects()
    for source, row in redirects.items():
        if source in state.objects or int(row["target_object_id"]) in state.objects:
            tokens[("redirect", str(source))] = row
    for (kind, key), item in state.rel.items():
        tokens[(kind, key)] = item["after"]
    out = []
    for (kind, key), after in sorted(tokens.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        token = (kind, key)
        if token in state.rel:
            before = state.rel[token]["before"]
        else:
            before = after
        out.append({"kind": kind, "key": key, "before": _copy_row(before), "after": _copy_row(after)})
    return out


def _add_plan_ids(ids: set[int], ref: Any) -> None:
    if isinstance(ref, Mapping):
        if _is_int(ref.get("object_id")):
            ids.add(int(ref["object_id"]))
        elif _is_int(ref.get("to")):  # 非规范引用形态不应出现；忽略
            pass
    elif _is_int(ref):
        ids.add(int(ref))


def _referenced_existing_ids(plan: Mapping[str, Any]) -> set[int]:
    ids: set[int] = set()
    if plan.get("action_type") == REVERT_ACTION:
        return ids
    for op in plan.get("operations", []):
        if op["type"] == "merge":
            _add_plan_ids(ids, op["retain"])
            for ref in op["absorb"]:
                _add_plan_ids(ids, ref)
            for res in op.get("field_resolutions", []):
                if res.get("source_ref"):
                    _add_plan_ids(ids, res["source_ref"])
                for ref in res.get("order", []):
                    _add_plan_ids(ids, ref)
            for group in ("alias_resolutions", "link_resolutions", "child_resolutions"):
                for res in op.get(group, []):
                    _add_plan_ids(ids, res.get("to"))
        else:
            _add_plan_ids(ids, op["source"])
            for part in op["parts"]:
                w = part["fields"].get("work_object_id")
                if isinstance(w, Mapping):
                    _add_plan_ids(ids, w)
                if part["fields"].get("author_object_id"):
                    ids.add(int(part["fields"]["author_object_id"]))
                for link in part.get("links", []):
                    _add_plan_ids(ids, link["to"])
            for group in ("alias_resolutions", "link_resolutions", "child_resolutions"):
                for res in op.get(group, []):
                    _add_plan_ids(ids, res.get("to"))
    return ids


def _state_fingerprint(conn, scope_set, plan: Mapping[str, Any], account: int, group: int, gid: int,
                       *, seed_ids: set[int] | None = None, extra: Any = None) -> str:
    """计划涉及对象、关键关系、父子、重定向与正式分类版本的只读状态摘要。"""
    seen: set[int] = set(seed_ids) if seed_ids is not None else set(_referenced_existing_ids(plan))
    queue = list(seen)
    snaps: dict[int, Any] = {}
    rel_by_id: dict[int, dict[str, Any]] = {}
    while queue:
        oid = int(queue.pop())
        if oid in snaps:
            continue
        snap = _load_snapshot(conn, oid)
        snaps[oid] = snap
        linked: set[int] = set()
        aliases = [dict(r) for r in conn.execute(
            "SELECT id,alias,target_object_id,scope_id,match_mode,version,created_at,updated_at "
            "FROM aliases WHERE target_object_id=? ORDER BY id", (oid,)).fetchall()]
        links = [dict(r) for r in conn.execute(
            "SELECT id,src_object_id,relation,dst_object_id,note,confidence,created_at "
            "FROM links WHERE src_object_id=? OR dst_object_id=? ORDER BY id", (oid, oid)).fetchall()]
        sources = [dict(r) for r in conn.execute(
            "SELECT object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at "
            "FROM object_sources WHERE object_id=? ORDER BY msg_uid,source_role", (oid,)).fetchall()]
        children: list[dict[str, Any]] = []
        parent: dict[str, Any] | None = None
        if snap is not None and snap["object_type"] == "work":
            rows = conn.execute(
                "SELECT c.object_id,c.work_object_id,c.order_no,c.title,c.chapter_summary,c.content,c.char_count,c_o.version AS version,c_o.status AS status "
                "FROM chapters c JOIN objects c_o ON c_o.id=c.object_id JOIN objects wo ON wo.id=c.work_object_id "
                "WHERE c.work_object_id=? ORDER BY c.object_id", (oid,)).fetchall()
            for row in rows:
                item = dict(row); children.append(item); linked.add(int(row["object_id"]))
        if snap is not None and snap["object_type"] == "chapter":
            pid = snap["fields"].get("work_object_id")
            if _is_int(pid):
                linked.add(int(pid))
                prow = conn.execute("SELECT id,object_type,scope_id,status,version FROM objects WHERE id=?", (int(pid),)).fetchone()
                parent = dict(prow) if prow is not None else {"missing": int(pid)}
        redirects = [dict(r) for r in conn.execute(
            "SELECT source_object_id,target_object_id,changeset_id,created_at FROM reorg_redirects "
            "WHERE source_object_id=? OR target_object_id=? ORDER BY source_object_id", (oid, oid)).fetchall()]
        for r in links:
            linked.add(int(r["src_object_id"])); linked.add(int(r["dst_object_id"]))
        for r in redirects:
            linked.add(int(r["source_object_id"])); linked.add(int(r["target_object_id"]))
        rel_by_id[oid] = {"aliases": aliases, "links": links, "sources": sources,
                          "children": children, "parent": parent, "redirects": redirects}
        for other in sorted(linked):
            if other not in snaps and other not in queue:
                queue.append(other)
    all_redirects = [dict(r) for r in conn.execute(
        "SELECT source_object_id,target_object_id,changeset_id,created_at FROM reorg_redirects ORDER BY source_object_id"
    ).fetchall()]
    classification = []
    try:
        if classification_registry.tables_ready(conn):
            for row in conn.execute(
                "SELECT class_id,head_version FROM semantic_classes WHERE account_scope_id=? AND group_scope_id=? ORDER BY class_id",
                (account, group),
            ).fetchall():
                cid, hv = int(row[0]), int(row[1])
                ver = conn.execute(
                    "SELECT version,status,definition_json FROM semantic_class_versions WHERE class_id=? AND version=?",
                    (cid, hv),
                ).fetchone()
                classification.append([cid, hv, None if ver is None else ver[1], None if ver is None else ver[2]])
    except sqlite3.Error as exc:
        classification.append(["error", type(exc).__name__])
    scopes = list(scope_set.readable_ids()) if scope_set is not None else []
    payload = {
        "v": PREVIEW_VERSION, "account": int(account), "group": int(group), "gid": int(gid),
        "scopes": sorted(int(x) for x in scopes), "objects": snaps, "relations": rel_by_id,
        "redirects": all_redirects, "classification": classification,
    }
    if extra is not None:
        payload["extra"] = extra
    return digest(payload)


def _candidate_limit_ok(truncated: bool) -> str | None:
    return "候选池超过 5000 条，分类视图影响只核对前 5000 条候选" if truncated else None


def _candidate_from_entry(state: _State, entry: Mapping[str, Any]) -> dict[str, Any]:
    kind = entry["object_type"]
    fields = entry["fields"]
    title_map = {"work": "title", "chapter": "title", "entity": "canonical_name",
                 "meme": "term", "member": "display_name", "episode": "topic_title"}
    title_col = title_map.get(kind, "title")
    summary_cols = {"work": ("overview", "worldview_summary"), "chapter": ("chapter_summary",),
                    "entity": ("summary", "detail"), "meme": ("meaning", "usage_context", "origin_summary"),
                    "member": ("profile_summary",), "episode": ("summary",)}.get(kind, ("summary", "detail"))
    category = fields.get("entity_type") or fields.get("work_type") or fields.get("category") or ""
    summary = "\n\n".join(str(fields.get(c) or "").strip() for c in summary_cols if str(fields.get(c) or "").strip())
    aliases = [str(r["alias"]) for r in state.aliases_for(int(entry["key"])).values()]
    parent_id = fields.get("work_object_id")
    parent_status = "active"
    if kind == "chapter" and _is_int(parent_id):
        pe = state.objects.get(int(parent_id))
        if pe is not None:
            parent_status = pe["status"]
        elif int(parent_id) > 0:
            prow = state.conn.execute("SELECT status FROM objects WHERE id=?", (int(parent_id),)).fetchone()
            parent_status = str(prow[0]) if prow is not None else "missing"
    return {
        "id": int(entry["key"]), "kind": kind, "scope_id": int(entry["scope_id"]),
        "version": state.projected_version(entry), "title": str(fields.get(title_col) or ""),
        "category": str(category or ""), "domain": str(fields.get("domain") or ""),
        "summary": summary[:500], "aliases": aliases, "parent_id": parent_id,
        "parent_status": parent_status,
    }


def _classification_impact(state: _State, account: int, group: int) -> dict[str, Any]:
    out = {"checked": False, "available": False, "classes_checked": 0, "affected_count": 0,
           "truncated": False, "views": [], "refs": [], "note": ""}
    if not classification_registry.tables_ready(state.conn):
        out["note"] = "classification_schema_missing"
        return out
    try:
        candidates, truncated = classification_registry.candidate_metadata(state.conn, state.scope_set, limit=5000)
        classes = classification_registry.list_classes(state.conn, account, group, include_retired=False)
    except Exception as exc:
        out["note"] = "classification_read_failed:" + type(exc).__name__
        return out
    out["checked"] = True; out["available"] = True; out["truncated"] = bool(truncated)
    before_map = {int(c["id"]): copy.deepcopy(c) for c in candidates}
    projected = {oid: copy.deepcopy(c) for oid, c in before_map.items()}
    # 受计划影响的对象更新或移除；恢复/活跃对象补入投影。
    for oid, entry in state.objects.items():
        if entry["created"]:
            continue
        if entry["status"] != "active":
            projected.pop(oid, None)
            continue
        if entry["touched"] or entry["status"] != entry["orig_status"]:
            projected[oid] = _candidate_from_entry(state, entry)
        elif oid in projected:
            projected[oid]["version"] = state.projected_version(entry)
    for oid, cand in list(projected.items()):
        if cand.get("kind") == "chapter":
            pid = cand.get("parent_id")
            if _is_int(pid):
                pe = state.objects.get(int(pid))
                if pe is not None and pe["status"] != "active":
                    projected.pop(oid, None)
                elif cand.get("parent_status") not in (None, "active"):
                    projected.pop(oid, None)
    projected_list = [projected[k] for k in sorted(projected)]
    affected_existing = {oid for oid, e in state.objects.items() if oid > 0 and (e["touched"] or e["status"] != e["orig_status"])}
    notes: list[str] = []
    if truncated:
        notes.append("候选池超过 5000 条，分类视图影响仅核对前 5000 条候选")
    for cls in classes:
        definition = cls.get("definition")
        if not isinstance(definition, Mapping):
            continue
        try:
            before_verdict = classification_rules.evaluate(definition, list(before_map.values()),
                                                           allowed_kinds=classification_rules.RUNTIME_KINDS)
            after_verdict = classification_rules.evaluate(definition, projected_list,
                                                          allowed_kinds=classification_rules.RUNTIME_KINDS)
        except Exception as exc:
            notes.append("分类 #" + str(cls["class_id"]) + " 定义无法评估：" + type(exc).__name__)
            continue
        before_ids = {int(m["object_id"]) for m in before_verdict["matched"]}
        after_ids = {int(m["object_id"]) for m in after_verdict["matched"]}
        refs_out = []
        for ref in definition.get("match", {}).get("include_refs", []):
            oid, rv = int(ref["object_id"]), int(ref["version"])
            entry = state.objects.get(oid)
            current_snap = entry["orig"] if entry is not None and not entry["created"] else (_load_snapshot(state.conn, oid) if oid > 0 else None)
            in_affected = oid in affected_existing
            before_stale = next((s for s in before_verdict["stale_refs"] if int(s["object_id"]) == oid), None)
            in_after = oid in after_ids
            in_before = oid in before_ids
            effect = "unchanged"
            final_version = None
            if entry is not None:
                final_version = state.projected_version(entry)
                if entry["status"] != "active":
                    effect = "object_will_be_archived"
                elif rv != final_version:
                    effect = "version_will_change"
                elif not in_after:
                    effect = "rule_no_longer_matches"
            elif current_snap is None:
                effect = "already_missing"
            elif current_snap["status"] != "active":
                effect = "already_archived"
            elif current_snap["version"] != rv:
                effect = "already_stale_version"
            elif not in_after:
                effect = "not_visible_after"
            needs_review = (
                (in_affected and effect != "unchanged")
                or (before_stale is not None)
                or (in_affected and not in_after)
                or (effect == "object_will_be_archived")
            )
            if needs_review or in_affected or before_stale is not None:
                item = {
                    "class_id": int(cls["class_id"]), "class_version": int(cls["head_version"]),
                    "class_name": str((definition.get("name") if isinstance(definition, Mapping) else "") or ""),
                    "ref_object_id": oid, "ref_version": rv,
                    "current_version": None if current_snap is None else current_snap["version"],
                    "current_status": None if current_snap is None else current_snap["status"],
                    "final_version": final_version, "effect": effect,
                    "needs_review": bool(needs_review),
                    "matched_before": bool(in_before), "matched_after": bool(in_after),
                    "message": ("手选引用需复核：" + effect) if needs_review else "手选引用应用后仍有效",
                }
                refs_out.append(item)
        class_changed = before_ids != after_ids
        class_needs_review = any(r["needs_review"] for r in refs_out)
        if class_changed or class_needs_review:
            view = {
                "class_id": int(cls["class_id"]), "class_version": int(cls["head_version"]),
                "name": str(definition.get("name") or "") if isinstance(definition, Mapping) else "",
                "status": str(cls.get("status") or ""),
                "matched_before": sorted(before_ids), "matched_after": sorted(after_ids),
                "added": sorted(after_ids - before_ids), "removed": sorted(before_ids - after_ids),
                "needs_review": class_needs_review, "refs": refs_out,
            }
            out["views"].append(view)
            out["refs"].extend(refs_out)
            if class_needs_review:
                notes.append("分类 #" + str(cls["class_id"]) + " 的手选引用受本次重组影响，需复核；不会自动修改分类成员")
            elif class_changed:
                notes.append("分类 #" + str(cls["class_id"]) + " 的匹配视图会随对象版本/归档变化，请复核")
    out["classes_checked"] = len(classes)
    out["affected_count"] = len(out["views"])
    out["note"] = "；".join(dict.fromkeys(notes))
    return out

def _changed_field_names(entry: Mapping[str, Any]) -> list[str]:
    if entry["created"]:
        return sorted(entry["fields"])
    orig = entry["orig"]["fields"]
    changed = []
    for key in sorted(set(orig) | set(entry["fields"])):
        if not _vals_equal(orig.get(key), entry["fields"].get(key)):
            changed.append(key)
    return changed


def _finalize_state(state: _State, normalized_plan: Mapping[str, Any], account: int, group: int) -> dict[str, Any]:
    # 最终父子一致性：不能有活跃章节挂在归档/缺失父作品下。
    for entry in list(state.objects.values()):
        if entry["object_type"] != "chapter" or entry["status"] != "active":
            continue
        parent = entry["fields"].get("work_object_id")
        pe = state.objects.get(parent) if _is_int(parent) else None
        if pe is None and _is_int(parent) and parent > 0:
            snap = _load_snapshot(state.conn, int(parent))
            if snap is None or snap["status"] != "active" or snap["object_type"] != "work":
                state.add_conflict("active_child_under_archived_parent", "有效章节 #" + str(entry["key"]) + " 的父作品不可用",
                                   object_id=None if entry["key"] < 0 else int(entry["key"]),
                                   parent_object_id=None if not _is_int(parent) or parent < 0 else int(parent))
        elif pe is not None and (pe["status"] != "active" or pe["object_type"] != "work"):
            state.add_conflict("active_child_under_archived_parent", "有效章节的父作品已归档或类型不符",
                               object_id=None if entry["key"] < 0 else int(entry["key"]),
                               parent_object_id=None if parent is None or parent < 0 else int(parent))

    # 对象影响
    for key in sorted(state.objects, key=lambda k: (k < 0, abs(k))):
        entry = state.objects[key]
        if not (entry["created"] or entry["touched"] or entry["status"] != entry["orig_status"]):
            continue
        ref = state.public_ref(key)
        after_version = state.projected_version(entry)
        changed = _changed_field_names(entry)
        if entry["created"]:
            op_name = "create" if entry["status"] == "active" else "create_then_archive"
        elif entry["orig_status"] == "archived" and entry["status"] == "active":
            op_name = "restore"
        elif entry["status"] == "archived":
            op_name = "archive"
        elif changed:
            op_name = "update"
        else:
            op_name = "update_relations"
        item = {
            "object_id": ref["object_id"], "temp_id": ref.get("temp_id"),
            "object_type": entry["object_type"], "scope_id": int(entry["scope_id"]),
            "operation": op_name, "before_version": None if entry["created"] else int(entry["orig_version"]),
            "after_version": after_version, "before_status": entry["orig_status"],
            "after_status": entry["status"], "fields_changed": changed,
            "outbox_event": "archive" if entry["status"] == "archived" and not (entry["created"] and after_version == 1) else "upsert",
            "audit_required": True,
        }
        state.impact["objects"].append(item)
        # 索引后果：归档对象必须清掉旧 chunks；恢复/更新对象重索引。
        if entry["created"]:
            idx_action = "write_new" if entry["status"] == "active" else "do_not_index_archived"
        elif entry["orig_status"] == "active" and entry["status"] == "archived":
            idx_action = "purge_chunks"
        elif entry["orig_status"] == "archived" and entry["status"] == "active":
            idx_action = "reindex_restored"
        else:
            idx_action = "reindex"
        state.impact.setdefault("index", []).append({
            "object_id": ref["object_id"], "temp_id": ref.get("temp_id"),
            "action": idx_action, "after_version": after_version, "after_status": entry["status"],
            "must_purge_archived_chunks": entry["status"] == "archived",
        })
    state.impact["index_summary"] = {
        "objects_to_purge": sum(1 for x in state.impact.get("index", []) if x["action"] == "purge_chunks"),
        "objects_to_index_active": sum(1 for x in state.impact.get("index", []) if x["after_status"] == "active"),
        "deferred_to_sync": True,
        "note": "索引为可丢弃派生数据；world 事务提交后由 reorg_index.sync_index 重建/清除，绝不以旧 chunks 恢复归档对象",
    }
    # 分类手选引用与视图后果
    cl = _classification_impact(state, account, group)
    state.impact["classification_refs"] = cl.pop("refs", [])
    state.impact["classification_views"] = cl.pop("views", [])
    state.impact["views"] = {
        "classification": cl,
        "saved_views": {"checked": False, "available": False,
                        "note": "管理台保存的视图定义位于 worklog；本预览只读 world，不冒称核对保存视图。跟随正式分类的视图会在新分类版本下重算成员。"},
    }
    if cl.get("note"):
        for part in cl["note"].split("；"):
            if part:
                state.warn(part)
    # 来源范围可读摘要
    summary = {
        "operations": len(normalized_plan["operations"]),
        "objects": len(state.impact["objects"]),
        "objects_created": sum(1 for o in state.impact["objects"] if o["operation"].startswith("create")),
        "objects_updated": sum(1 for o in state.impact["objects"] if o["operation"].startswith("update")),
        "objects_archived": sum(1 for o in state.impact["objects"] if o["operation"] in ("archive", "create_then_archive")),
        "objects_restored": sum(1 for o in state.impact["objects"] if o["operation"] == "restore"),
        "fields_resolved": sum(1 for f in state.impact["fields"] if f["status"] == "resolved"),
        "field_conflicts_unresolved": sum(1 for f in state.impact["fields"] if f["status"] == "unresolved"),
        "sources_moved": sum(1 for s in state.impact["sources"] if s["action"] == "move"),
        "sources_deduped": sum(1 for s in state.impact["sources"] if s["action"] == "dedupe"),
        "sources_conflict_unresolved": sum(1 for s in state.impact["sources"] if s["status"] == "unresolved"),
        "aliases": len(state.impact["aliases"]),
        "links": len(state.impact["links"]),
        "hierarchy": len(state.impact["hierarchy"]),
        "redirects": len(state.impact["redirects"]),
        "provenance_ranges": len(state.source_range_rows),
        "classification_refs_needing_review": sum(1 for r in state.impact["classification_refs"] if r["needs_review"]),
        "blocking_conflicts": len(state.blocking),
    }
    return summary


def _default_trial_result() -> dict[str, Any]:
    return {"status": "not_run", "executed": False, "passed": None,
            "before": None, "after": None, "reason": "not_requested"}


def _invoke_trial(trial, normalized_plan: Mapping[str, Any], core_preview: Mapping[str, Any]) -> dict[str, Any]:
    if trial is None:
        return _default_trial_result()
    if not callable(trial):
        return {"status": "not_run", "executed": False, "passed": None, "before": None, "after": None,
                "reason": "trial_hook_not_callable"}
    try:
        raw = trial(dict(normalized_plan), dict(core_preview))
    except Exception as exc:
        return {"status": "failed", "executed": True, "passed": None, "before": None, "after": None,
                "error": type(exc).__name__ + ": " + str(exc)[:300]}
    if not isinstance(raw, Mapping):
        return {"status": "invalid_result", "executed": True, "passed": None, "before": None, "after": None,
                "error": "trial 回调必须返回对象（status/before/after 等）"}
    out = copy.deepcopy(dict(raw))
    status = out.get("status", "completed")
    if not isinstance(status, str) or not status:
        status = "unknown"
    out["status"] = status[:64]
    out["executed"] = bool(out.get("executed", status in ("completed", "passed", "ran")))
    if "passed" not in out or out["passed"] is None:
        out["passed"] = None
    # 未提供的结果保持 None，绝不伪造 before/after 或通过结论。
    out.setdefault("before", None)
    out.setdefault("after", None)
    return out


def _build_public_preview(analysis: Mapping[str, Any]) -> dict[str, Any]:
    normalized = analysis["normalized_plan"]
    blocking = analysis["blocking"]
    ready = not blocking
    impact = copy.deepcopy(analysis["impact"])
    draft = {
        "title": normalized.get("title", ""), "summary": normalized.get("summary", ""),
        "action_type": normalized["action_type"], "plan_digest": analysis["plan_digest"],
        "preview_digest": analysis["preview_digest"], "ready": ready,
        "operations": len(normalized["operations"]), "highlights": {
            "objects": impact.get("objects", []), "fields": impact.get("fields", []),
            "sources": impact.get("sources", []), "aliases": impact.get("aliases", []),
            "links": impact.get("links", []), "hierarchy": impact.get("hierarchy", []),
            "redirects": impact.get("redirects", []),
            "classification_refs": impact.get("classification_refs", []),
        },
        "conflicts": copy.deepcopy(blocking),
    }
    return {
        "ok": True, "schema_version": PLAN_SCHEMA_VERSION, "action_type": normalized["action_type"],
        "account_scope_id": normalized["account_scope_id"], "group_scope_id": normalized["group_scope_id"],
        "target_changeset_id": normalized.get("target_changeset_id"),
        "plan": normalized, "plan_digest": analysis["plan_digest"],
        "state_digest": analysis["state_digest"], "preview_digest": analysis["preview_digest"],
        "ready": ready, "blocking": copy.deepcopy(blocking), "conflicts": copy.deepcopy(blocking),
        "warnings": list(analysis["warnings"]), "summary": copy.deepcopy(analysis["summary"]),
        "impact": impact, "draft": draft, "trial": _default_trial_result(),
    }


def _analyze_apply(conn, scope_set, normalized: Mapping[str, Any], account: int, group: int, gid: int) -> dict[str, Any]:
    state = _State(conn, scope_set, account, group, gid)
    state_digest = _state_fingerprint(conn, scope_set, normalized, account, group, gid)
    _precreate_temps(state, normalized)
    for op in normalized["operations"]:
        if op["type"] == "merge":
            _analyze_merge(state, op)
        elif op["type"] == "split":
            _analyze_split(state, op)
        else:
            raise ReorgError("不支持的固定操作：" + str(op["type"]), code="invalid_plan")
    summary = _finalize_state(state, normalized, account, group)
    pd = plan_digest(normalized)
    active_state = _state_fingerprint(conn, scope_set, normalized, account, group, gid)
    # Read-only analysis must not change the state digest; if it does, fail closed.
    if active_state != state_digest:
        raise RuntimeError("reorganization preview unexpectedly mutated state")
    px = digest({"v": PREVIEW_VERSION, "action": normalized["action_type"], "plan_digest": pd,
                 "state_digest": state_digest, "account": account, "group": group,
                 "blocking": [c["code"] for c in state.blocking]})
    return {"normalized_plan": copy.deepcopy(dict(normalized)), "action_type": normalized["action_type"],
            "plan_digest": pd, "state_digest": state_digest, "preview_digest": px,
            "blocking": state.blocking, "warnings": state.warnings, "summary": summary,
            "impact": state.impact, "account_scope_id": account, "group_scope_id": group,
            "origin": "apply", "_runtime": {"state": state, "relation_snapshot": _collect_relation_snapshot(state),
                                               "source_range_rows": state.source_range_rows}}

# ---------------------------------------------------------------- write execution inside one transaction

_REF_COLUMNS = ("object_id", "scope_id", "target_object_id", "src_object_id", "dst_object_id",
                "work_object_id", "source_object_id", "member_object_id")


def _map_ids_in_row(row: Mapping[str, Any] | None, mapping: Mapping[int, int]) -> dict[str, Any] | None:
    if row is None:
        return None
    out = copy.deepcopy(dict(row))
    for key in _REF_COLUMNS:
        if key in out and _is_int(out[key]) and out[key] < 0 and out[key] in mapping:
            out[key] = int(mapping[out[key]])
    return out


def _map_relation_key(kind: str, key: str, mapping: Mapping[int, int]) -> str:
    if kind == "source" and key.startswith("source:"):
        parts = key.split(":", 3)
        if len(parts) == 4 and parts[1].lstrip("-").isdigit():
            proxy = int(parts[1])
            return "source:" + str(mapping.get(proxy, proxy)) + ":" + parts[2] + ":" + parts[3]
    if kind in ("chapter_parent", "redirect") and key.lstrip("-").isdigit():
        proxy = int(key)
        return str(mapping.get(proxy, proxy))
    return key


def _temp_creation_order(state: _State) -> list[int]:
    pending = [key for key, e in state.objects.items() if e["created"]]
    pending.sort(key=lambda k: (state.objects[k]["object_type"] != "work", abs(k)))
    ordered: list[int] = []
    visiting: set[int] = set()
    done: set[int] = set()
    def visit(key: int) -> None:
        if key in done:
            return
        if key in visiting:
            raise ReorgError("临时对象父子依赖形成环，拒绝创建", code="hierarchy_cycle")
        visiting.add(key)
        parent = state.objects[key]["fields"].get("work_object_id")
        if _is_int(parent) and parent < 0 and parent in state.objects:
            visit(int(parent))
        visiting.discard(key)
        done.add(key)
        ordered.append(key)
    for key in pending:
        visit(key)
    return ordered


def _apply_relation_changes(conn, state: _State, mapping: Mapping[int, int], changeset_id: int, now: str) -> int:
    """把分析得到的基线 -> 目标关系差量落库。before/after 相等的不写。"""
    changes = []
    for (kind, key), item in state.rel.items():
        before, after = item["before"], item["after"]
        if _vals_equal(before, after):
            continue
        changes.append((kind, key, before, after))
    order = {"alias": 0, "link": 0, "source": 0, "redirect": 0, "chapter_parent": 1}
    # 先删除，再插入/更新，避免唯一键在移动过程中短暂碰撞。
    changes.sort(key=lambda x: (order.get(x[0], 2), 0 if x[2] is not None and x[3] is None else 1, x[1]))
    count = 0
    for kind, key, before, after in changes:
        b = _map_ids_in_row(before, mapping)
        a = _map_ids_in_row(after, mapping)
        token = (kind, key)
        if kind == "alias":
            if b is not None and a is None:
                if int(b["id"]) < 0:
                    continue
                conn.execute("DELETE FROM aliases WHERE id=?", (int(b["id"]),))
            elif b is None and a is not None:
                cur = conn.execute(
                    "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (a["alias"], int(a["target_object_id"]), int(a["scope_id"]), a["match_mode"], 1, now, now),
                )
                a["id"] = int(cur.lastrowid); a["version"] = 1; a["created_at"] = now; a["updated_at"] = now
            elif b is not None and a is not None:
                new_version = int(b.get("version", 1)) + 1
                conn.execute(
                    "UPDATE aliases SET alias=?,target_object_id=?,scope_id=?,match_mode=?,version=?,updated_at=? WHERE id=?",
                    (a["alias"], int(a["target_object_id"]), int(a["scope_id"]), a["match_mode"], new_version, now, int(b["id"])),
                )
                a["id"] = int(b["id"]); a["version"] = new_version; a["updated_at"] = now
            if token in state.rel:
                state.rel[token]["after"] = _copy_row(a)
            count += 1
        elif kind == "link":
            if b is not None and a is None:
                if int(b["id"]) < 0:
                    continue
                conn.execute("DELETE FROM links WHERE id=?", (int(b["id"]),))
            elif b is None and a is not None:
                cur = conn.execute(
                    "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
                    (int(a["src_object_id"]), a["relation"], int(a["dst_object_id"]), a.get("note", ""),
                     float(a.get("confidence", 1.0)), now),
                )
                a["id"] = int(cur.lastrowid); a["created_at"] = now
            elif b is not None and a is not None:
                conn.execute(
                    "UPDATE links SET src_object_id=?,relation=?,dst_object_id=?,note=?,confidence=? WHERE id=?",
                    (int(a["src_object_id"]), a["relation"], int(a["dst_object_id"]), a.get("note", ""),
                     float(a.get("confidence", 1.0)), int(b["id"])),
                )
                a["id"] = int(b["id"])
            if token in state.rel:
                state.rel[token]["after"] = _copy_row(a)
            count += 1
        elif kind == "source":
            if b is not None and a is None:
                conn.execute(
                    "DELETE FROM object_sources WHERE object_id=? AND msg_uid=? AND source_role=?",
                    (int(b["object_id"]), b["msg_uid"], b["source_role"]),
                )
            elif b is None and a is not None:
                created_at = a.get("created_at") or now
                conn.execute(
                    "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,"
                    "approved_by,approved_at,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (int(a["object_id"]), a["msg_uid"], a["source_role"], int(a.get("source_order", 0)),
                     int(a.get("sharing_approved", 0)), str(a.get("approved_by") or ""), a.get("approved_at"), created_at),
                )
                a["created_at"] = created_at
            elif b is not None and a is not None:
                conn.execute(
                    "UPDATE object_sources SET source_order=?,sharing_approved=?,approved_by=?,approved_at=? "
                    "WHERE object_id=? AND msg_uid=? AND source_role=?",
                    (int(a.get("source_order", 0)), int(a.get("sharing_approved", 0)),
                     str(a.get("approved_by") or ""), a.get("approved_at"),
                     int(b["object_id"]), b["msg_uid"], b["source_role"]),
                )
            if token in state.rel:
                state.rel[token]["after"] = _copy_row(a)
            count += 1
        elif kind == "redirect":
            if b is not None and a is None:
                conn.execute("DELETE FROM reorg_redirects WHERE source_object_id=?", (int(b["source_object_id"]),))
            elif b is None and a is not None:
                conn.execute(
                    "INSERT INTO reorg_redirects(source_object_id,target_object_id,changeset_id,created_at) VALUES(?,?,?,?)",
                    (int(a["source_object_id"]), int(a["target_object_id"]), int(changeset_id), now),
                )
                a["changeset_id"] = int(changeset_id); a["created_at"] = now
            elif b is not None and a is not None:
                conn.execute(
                    "UPDATE reorg_redirects SET target_object_id=?,changeset_id=?,created_at=? WHERE source_object_id=?",
                    (int(a["target_object_id"]), int(changeset_id), now, int(b["source_object_id"])),
                )
                a["changeset_id"] = int(changeset_id); a["created_at"] = now
            if token in state.rel:
                state.rel[token]["after"] = _copy_row(a)
            count += 1
        elif kind == "chapter_parent":
            if b is not None and a is not None and int(b["work_object_id"]) != int(a["work_object_id"]):
                cur = conn.execute("UPDATE chapters SET work_object_id=? WHERE object_id=?",
                                   (int(a["work_object_id"]), int(a["object_id"])))
                if cur.rowcount != 1:
                    raise ReorgError("章节父子迁移失败：object_id=" + str(a["object_id"]), code="apply_failed")
                count += 1
            elif b is None and a is not None:
                # 新章节在 create_object 时已经带有父作品，无需二次修改。
                pass
            elif b is not None and a is None:
                raise ReorgError("不支持把章节设为无父作品", code="invalid_plan")
    return count


def _execute_analysis(conn, scope_set, analysis: Mapping[str, Any], *, actor_type: str, actor_id: str,
                      proposal_id: int | None, changeset_id: int, now: str, is_revert: bool = False) -> dict[str, Any]:
    state: _State = analysis["_runtime"]["state"]
    mapping: dict[int, int] = {}
    created_pairs: list[dict[str, Any]] = []
    # 1) 先创建全部新对象（按父子拓扑序）。
    for proxy in _temp_creation_order(state):
        entry = state.objects[proxy]
        kind = entry["object_type"]
        fields = copy.deepcopy(entry["fields"])
        for name, value in list(fields.items()):
            if _is_int(value) and value < 0 and value in mapping and (name.endswith("_object_id") or name == "work_object_id"):
                fields[name] = int(mapping[value])
            if _is_int(value) and value < 0 and name == "work_object_id":
                raise ReorgError("临时章节父对象尚未创建，依赖顺序异常", code="apply_failed")
        new_id = repo.create_object(conn, kind, int(entry["scope_id"]), fields)
        mapping[proxy] = int(new_id)
        entry["real_id"] = int(new_id)
        created_pairs.append({"temp_id": entry["temp_id"], "object_id": int(new_id), "object_type": kind})
    # 2) 关系差量（移动/删除/新增/重定向/父子）。
    relation_changes = _apply_relation_changes(conn, state, mapping, changeset_id, now)
    # 3) 对象主表/子表写入（每个变更对象走 repo.create/update/archive/restore）。
    updated_ids: list[int] = []
    archived_ids: list[int] = []
    restored_ids: list[int] = []
    for key in sorted(list(state.objects), key=lambda k: (state.objects[k]["created"], k < 0, abs(k))):
        entry = state.objects[key]
        if entry["created"]:
            real_id = mapping[key]
            if entry["status"] == "archived":
                new_ver = repo.archive_object(conn, real_id, 1, scope_set=scope_set)
                if new_ver != 2:
                    raise RuntimeError("created-then-archived object version mismatch")
                archived_ids.append(real_id)
            continue
        oid = int(key)
        orig = entry["orig"]
        orig_status, final_status = orig["status"], entry["status"]
        if orig_status == final_status and not entry["touched"]:
            continue
        kind = orig["object_type"]
        updatable = _updatable_names(kind)
        if orig_status == "active" and final_status == "archived":
            if entry["fields"] != orig["fields"]:
                raise ReorgError("归档对象不能在同一操作内改写字段", code="invalid_plan")
            new_ver = repo.archive_object(conn, oid, int(orig["version"]), scope_set=scope_set)
            if new_ver != state.projected_version(entry):
                raise RuntimeError("archive version projection mismatch")
            archived_ids.append(oid)
        elif orig_status == "archived" and final_status == "active":
            new_ver = repo._restore_archive(conn, oid, int(orig["version"]))
            diff = {name: entry["fields"].get(name) for name in updatable
                    if not _vals_equal(entry["fields"].get(name), orig["fields"].get(name))}
            if diff:
                new_ver = repo.update_object(conn, oid, int(new_ver), diff, scope_set=scope_set)
            if new_ver != state.projected_version(entry):
                raise RuntimeError("restore version projection mismatch")
            restored_ids.append(oid)
        elif orig_status == "active" and final_status == "active":
            if not entry["touched"]:
                continue
            diff = {name: entry["fields"].get(name) for name in updatable
                    if not _vals_equal(entry["fields"].get(name), orig["fields"].get(name))}
            if not diff:
                # 仅关系变化：选一个非空的可更新业务字段写入原值，让 version/outbox 正常递增。
                noop = next((name for name in sorted(updatable)
                             if entry["fields"].get(name) is not None), None)
                if noop is None:
                    raise ReorgError("对象没有可用于版本递增的更新字段", code="apply_failed")
                diff = {noop: entry["fields"].get(noop)}
            new_ver = repo.update_object(conn, oid, int(orig["version"]), diff, scope_set=scope_set)
            if new_ver != state.projected_version(entry):
                raise RuntimeError("update version projection mismatch")
            updated_ids.append(oid)
        elif orig_status == "archived" and final_status == "archived":
            continue
        else:
            raise RuntimeError("unexpected status transition")
    # 4) 实际快照与关系快照（使用真实 id）。
    affected_entries = [e for e in state.objects.values()
                        if e["created"] or e["touched"] or e["status"] != e["orig_status"]]
    affected_entries.sort(key=lambda e: (e["created"], e["key"] < 0, abs(e["key"])))
    object_rows = []
    audit_ids = []
    for entry in affected_entries:
        real_id = mapping[entry["key"]] if entry["created"] else int(entry["key"])
        after = _load_snapshot(conn, real_id)
        if after is None:
            raise RuntimeError("实际对象缺失，无法写审计快照")
        before = None if entry["created"] else _map_ids_in_row(entry["orig"], mapping)
        temp_id = entry.get("temp_id")
        object_rows.append({"object_id": real_id, "temp_id": temp_id, "existed": 0 if entry["created"] else 1,
                            "before": before, "after": after, "before_version": None if before is None else int(before["version"]),
                            "after_version": int(after["version"])})
        if before is None:
            base_action = "create_archive" if after["status"] == "archived" else "create"
        elif before["status"] == "archived" and after["status"] == "active":
            base_action = "restore"
        elif before["status"] == "active" and after["status"] == "archived":
            base_action = "archive"
        else:
            base_action = "update"
        action_name = ("reorganize_revert_" if is_revert else "reorganize_") + base_action
        before_for_audit = before if before is not None else {}
        after_for_audit = copy.deepcopy(after)
        after_for_audit["changeset_id"] = int(changeset_id)
        if temp_id:
            after_for_audit["temp_id"] = temp_id
        audit_id = audit_mod.append(
            conn, target_object_id=int(real_id), action=action_name, to_version=int(after["version"]),
            actor_type=actor_type, proposal_id=proposal_id, actor_id=str(actor_id or actor_type),
            from_version=(int(before["version"]) if before is not None else None),
            before=before_for_audit, after=after_for_audit, created_at=now,
        )
        audit_ids.append(int(audit_id))
    # 5) 重组工作区持久快照表。
    for item in object_rows:
        conn.execute(
            "INSERT INTO reorg_changeset_objects(changeset_id,object_id,temp_id,existed,before_json,after_json,"
            "before_version,after_version) VALUES(?,?,?,?,?,?,?,?)",
            (int(changeset_id), int(item["object_id"]), item["temp_id"], int(item["existed"]),
             None if item["before"] is None else _dumps(item["before"]), _dumps(item["after"]),
             item["before_version"], int(item["after_version"])),
        )
    relation_rows = _collect_relation_snapshot(state)
    persisted_rel = 0
    for item in relation_rows:
        before = _map_ids_in_row(item["before"], mapping)
        after = _map_ids_in_row(item["after"], mapping)
        key = _map_relation_key(item["kind"], item["key"], mapping)
        # 只读一致性：新写入别名/关系没有 id 时应有实际 id。
        if after is not None and item["kind"] in ("alias", "link") and (after.get("id") is None or int(after["id"]) < 0):
            raise RuntimeError("新别名/关系缺少实际 id")
        conn.execute(
            "INSERT INTO reorg_changeset_relations(changeset_id,kind,relation_key,before_json,after_json) VALUES(?,?,?,?,?)",
            (int(changeset_id), item["kind"], key, None if before is None else _dumps(before),
             None if after is None else _dumps(after)),
        )
        persisted_rel += 1
    for item in runtime_source_rows(analysis):
        real_oid = mapping.get(int(item["object_id"]), int(item["object_id"]))
        conn.execute(
            "INSERT INTO reorg_source_ranges(changeset_id,object_id,part_key,msg_uid,source_role,"
            "range_start,range_end,excerpt,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (int(changeset_id), real_oid, item["part_key"], item["msg_uid"], item["source_role"],
             int(item["range_start"]), int(item["range_end"]), item["excerpt"], now),
        )
    for pair in created_pairs:
        conn.execute(
            "INSERT INTO reorg_created_objects(changeset_id,temp_id,object_id,object_type,created_at) VALUES(?,?,?,?,?)",
            (int(changeset_id), pair["temp_id"], int(pair["object_id"]), pair["object_type"], now),
        )
    return {
        "created": created_pairs, "updated": updated_ids, "archived": archived_ids, "restored": restored_ids,
        "objects": [{"object_id": r["object_id"], "temp_id": r["temp_id"], "before_version": r["before_version"],
                      "after_version": r["after_version"], "after_status": r["after"]["status"]} for r in object_rows],
        "audit_ids": audit_ids, "relation_snapshots": persisted_rel, "relation_changes": relation_changes,
        "source_ranges": len(runtime_source_rows(analysis)), "outbox_events": len(audit_ids) * 1,
    }


def runtime_source_rows(analysis: Mapping[str, Any]):
    return analysis.get("_runtime", {}).get("source_range_rows", [])

# ---------------------------------------------------------------- compensation / revert analysis

def _load_changeset(conn, changeset_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id,account_scope_id,group_scope_id,action_type,status,revision,title,rationale,"
        "plan_json,plan_digest,preview_json,preview_digest,base_state_json,base_state_digest,"
        "source_changeset_id,proposal_id,conflict_json,result_json,created_by,created_at,updated_at,"
        "submitted_at,applied_at,reverted_at FROM reorg_changesets WHERE id=?", (int(changeset_id),),
    ).fetchone()
    return None if row is None else dict(row)


def _current_from_relation(conn, kind: str, after: Mapping[str, Any] | None, before: Mapping[str, Any] | None):
    ident = after if after is not None else before
    if ident is None:
        return None
    if kind == "alias":
        row = conn.execute(
            "SELECT id,alias,target_object_id,scope_id,match_mode,version,created_at,updated_at FROM aliases WHERE id=?",
            (int(ident["id"]),),
        ).fetchone()
        return None if row is None else dict(row)
    if kind == "link":
        row = conn.execute(
            "SELECT id,src_object_id,relation,dst_object_id,note,confidence,created_at FROM links WHERE id=?",
            (int(ident["id"]),),
        ).fetchone()
        return None if row is None else dict(row)
    if kind == "source":
        row = conn.execute(
            "SELECT object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at "
            "FROM object_sources WHERE object_id=? AND msg_uid=? AND source_role=?",
            (int(ident["object_id"]), ident["msg_uid"], ident["source_role"]),
        ).fetchone()
        return None if row is None else dict(row)
    if kind == "redirect":
        row = conn.execute(
            "SELECT source_object_id,target_object_id,changeset_id,created_at FROM reorg_redirects WHERE source_object_id=?",
            (int(ident["source_object_id"]),),
        ).fetchone()
        return None if row is None else dict(row)
    if kind == "chapter_parent":
        row = conn.execute("SELECT object_id,work_object_id FROM chapters WHERE object_id=?",
                           (int(ident["object_id"]),)).fetchone()
        return None if row is None else {"object_id": int(row[0]), "work_object_id": int(row[1])}
    raise ReorgError("未知关系类型：" + str(kind), code="invalid_plan")


def _current_relation_sets_for_ids(conn, ids: set[int]) -> dict[str, set[Any]]:
    cur = {"alias": set(), "link": set(), "source": set(), "redirect": set(), "chapter_parent": set()}
    id_list = sorted(int(x) for x in ids if int(x) > 0)
    if not id_list:
        return cur
    marks = ",".join("?" for _ in id_list)
    for row in conn.execute("SELECT id FROM aliases WHERE target_object_id IN (" + marks + ")", id_list):
        cur["alias"].add(int(row[0]))
    for row in conn.execute("SELECT id FROM links WHERE src_object_id IN (" + marks + ") OR dst_object_id IN (" + marks + ")", id_list + id_list):
        cur["link"].add(int(row[0]))
    for row in conn.execute("SELECT object_id,msg_uid,source_role FROM object_sources WHERE object_id IN (" + marks + ")", id_list):
        cur["source"].add((int(row[0]), str(row[1]), str(row[2])))
    for row in conn.execute(
        "SELECT source_object_id FROM reorg_redirects WHERE source_object_id IN (" + marks + ") OR target_object_id IN (" + marks + ")",
        id_list + id_list,
    ):
        cur["redirect"].add(int(row[0]))
    for row in conn.execute(
        "SELECT object_id,work_object_id FROM chapters WHERE object_id IN (" + marks + ") OR work_object_id IN (" + marks + ")",
        id_list + id_list,
    ):
        cur["chapter_parent"].add((int(row[0]), int(row[1])))
    return cur


def _analyze_revert(conn, scope_set, normalized: Mapping[str, Any], account: int, group: int, gid: int) -> dict[str, Any]:
    target_id = int(normalized["target_changeset_id"])
    cs = _load_changeset(conn, target_id)
    if cs is None:
        raise ReorgError("目标变更集不存在：" + str(target_id), code="not_found", status=404)
    if cs["action_type"] != APPLY_ACTION:
        raise ReorgError("只能对 apply_reorganization 变更集生成补偿撤销", code="not_applied")
    if int(cs["account_scope_id"]) != account or int(cs["group_scope_id"]) != group:
        raise ReorgError("目标变更集不属于当前账号/群范围", code="scope_denied", status=403)
    if cs["status"] == "reverted":
        raise ReorgError("该变更集已经补偿撤销", code="already_reverted")
    if cs["status"] != "applied":
        raise ReorgError("只有已应用的变更集可以生成补偿提案（当前状态：" + str(cs["status"]) + "）", code="not_applied")
    obj_rows = conn.execute(
        "SELECT object_id,temp_id,existed,before_json,after_json,before_version,after_version "
        "FROM reorg_changeset_objects WHERE changeset_id=? ORDER BY object_id", (target_id,),
    ).fetchall()
    rel_rows = conn.execute(
        "SELECT kind,relation_key,before_json,after_json FROM reorg_changeset_relations "
        "WHERE changeset_id=? ORDER BY id", (target_id,),
    ).fetchall()
    seed_ids = {int(r["object_id"]) for r in obj_rows}
    state = _State(conn, scope_set, account, group, gid)
    for row in obj_rows:
        oid = int(row["object_id"])
        current = _load_snapshot(conn, oid)
        expected_after = _loads(row["after_json"], {})
        if current is None:
            state.add_conflict("object_missing_after_apply", "对象 #" + str(oid) + " 已不存在，无法补偿撤销", object_id=oid)
            continue
        if not _vals_equal(current, expected_after):
            state.add_conflict(
                "object_changed_after_apply",
                "对象 #" + str(oid) + " 在应用后已被修改（当前 v" + str(current.get("version")) +
                "，应用后快照 v" + str(expected_after.get("version")) + "）；拒绝部分覆盖并保留双方证据",
                object_id=oid, expected_after=expected_after, current=current,
            )
            continue
        entry = state.load_existing(oid, "补偿对象")
        before = _loads(row["before_json"], None) if row["before_json"] is not None else None
        entry["_revert_before"] = before
        if int(row["existed"]) == 0:
            # 原始变更集新建的对象：补偿撤销归档而非物理删除。
            if entry["status"] == "active":
                entry["status"] = "archived"
                entry["touched"] = True
        else:
            if before is None:
                state.add_conflict("snapshot_invalid", "变更集历史快照缺少应用前状态", object_id=oid)
                continue
            if entry["status"] != before["status"] or not _vals_equal(entry["fields"], before["fields"]):
                entry["status"] = before["status"]
                entry["fields"] = copy.deepcopy(before["fields"])
                entry["touched"] = True
    expected_after_sets = {"alias": set(), "link": set(), "source": set(), "redirect": set(), "chapter_parent": set()}
    for rr in rel_rows:
        kind, rkey = str(rr["kind"]), str(rr["relation_key"])
        after = _loads(rr["after_json"], None) if rr["after_json"] is not None else None
        before = _loads(rr["before_json"], None) if rr["before_json"] is not None else None
        if after is not None:
            if kind == "alias":
                expected_after_sets[kind].add(int(after["id"]))
            elif kind == "link":
                expected_after_sets[kind].add(int(after["id"]))
            elif kind == "source":
                expected_after_sets[kind].add((int(after["object_id"]), str(after["msg_uid"]), str(after["source_role"])))
            elif kind == "redirect":
                expected_after_sets[kind].add(int(after["source_object_id"]))
            elif kind == "chapter_parent":
                expected_after_sets[kind].add((int(after["object_id"]), int(after["work_object_id"])))
        current = _current_from_relation(conn, kind, after, before)
        if not _vals_equal(current, after):
            state.add_conflict(
                "relation_changed_after_apply",
                "关键关系 " + kind + "(" + rkey + ") 在应用后已被改动；拒绝部分覆盖",
                kind=kind, relation_key=rkey, expected_after=after, current=current,
            )
            continue
        if not _vals_equal(after, before):
            state.rel[(kind, rkey)] = {"before": copy.deepcopy(after), "after": copy.deepcopy(before)}
    if not state.blocking:
        current_sets = _current_relation_sets_for_ids(conn, seed_ids)
        for kind in expected_after_sets:
            extra = current_sets[kind] - expected_after_sets[kind]
            if extra:
                sample = sorted(extra, key=str)[:8]
                state.add_conflict(
                    "relation_added_after_apply",
                    "应用后新增了关键关系 " + kind + "，补偿撤销不能部分覆盖；请先人工核对",
                    kind=kind, extra=[list(x) if isinstance(x, tuple) else x for x in sample],
                )
    # 关系回迁会改动端点对象的版本，即便字段未变也需递增/outbox。
    changed_oids: set[int] = set()
    for (kind, _key), item in state.rel.items():
        for row in (item["before"], item["after"]):
            if row is None:
                continue
            if kind == "alias":
                changed_oids.add(int(row["target_object_id"]))
            elif kind == "link":
                changed_oids.add(int(row["src_object_id"])); changed_oids.add(int(row["dst_object_id"]))
            elif kind == "source":
                changed_oids.add(int(row["object_id"]))
            elif kind == "redirect":
                changed_oids.add(int(row["source_object_id"])); changed_oids.add(int(row["target_object_id"]))
            elif kind == "chapter_parent":
                changed_oids.add(int(row["object_id"]))
                changed_oids.add(int(row["work_object_id"]))
    for oid in changed_oids:
        if oid in seed_ids and oid in state.objects and state.objects[oid]["status"] == "active":
            state.objects[oid]["touched"] = True
    _finalize_state(state, normalized, account, group)
    # 追加冲突双方证据与补偿目标到摘要，便于审批页审核。
    state.impact["revert"] = {
        "target_changeset_id": target_id, "target_title": cs.get("title") or "",
        "target_plan_digest": cs.get("plan_digest"), "conflict_count": len(state.blocking),
        "evidence_note": "冲突时保留应用后快照、当前库状态和补偿意图，不覆盖后续合法修改",
    }
    pd = plan_digest(normalized)
    sd = _state_fingerprint(conn, scope_set, normalized, account, group, gid,
                            seed_ids=seed_ids, extra={"revert_of": target_id})
    px = digest({"v": PREVIEW_VERSION, "action": REVERT_ACTION, "plan_digest": pd,
                 "state_digest": sd, "account": account, "group": group,
                 "blocking": [c["code"] for c in state.blocking]})
    state.impact["summary"] = state.impact.get("summary") or {}
    return {"normalized_plan": copy.deepcopy(dict(normalized)), "action_type": REVERT_ACTION,
            "plan_digest": pd, "state_digest": sd, "preview_digest": px,
            "blocking": state.blocking, "warnings": state.warnings, "summary": state.impact.get("summary"),
            "impact": state.impact, "account_scope_id": account, "group_scope_id": group,
            "target_changeset_id": target_id, "origin": "revert",
            "_runtime": {"state": state, "relation_snapshot": _collect_relation_snapshot(state),
                           "source_range_rows": [], "target_changeset_id": target_id}}

# ---------------------------------------------------------------- public preview / compensation

def _analyze_plan(conn, scope_set, normalized: Mapping[str, Any], account: int, group: int, gid: int) -> dict[str, Any]:
    if normalized["action_type"] == REVERT_ACTION:
        return _analyze_revert(conn, scope_set, normalized, account, group, gid)
    return _analyze_apply(conn, scope_set, normalized, account, group, gid)


def preview(conn, scope_set, plan, *, trial=None, account_scope_id=None, group_scope_id=None) -> dict[str, Any]:
    """纯只读预览直接变更集或补偿撤销计划；不写 proposal/changeset/objects/audit/outbox。"""
    _require_installed(conn)
    normalized = _normalize_plan(conn, plan, account_scope_id, group_scope_id)
    account, group = _scope_checked(conn, scope_set, normalized["account_scope_id"], normalized["group_scope_id"])
    gid = repo.global_scope_id(conn)
    analysis = _analyze_plan(conn, scope_set, normalized, account, group, gid)
    public = _build_public_preview(analysis)
    trial_result = _invoke_trial(trial, normalized, copy.deepcopy(public))
    public["trial"] = trial_result
    public["draft"]["trial_status"] = trial_result.get("status")
    public["draft"]["trial"] = copy.deepcopy(trial_result)
    return public


def compensation_plan(conn, scope_set, changeset_id: int, *, rationale: str = "") -> dict[str, Any]:
    """读取已应用变更集快照，生成只针对该变更集的补偿撤销计划（只读）。"""
    _require_installed(conn)
    cid = _pos_int(changeset_id, "changeset_id")
    cs = _load_changeset(conn, cid)
    if cs is None:
        raise ReorgError("目标变更集不存在：" + str(cid), code="not_found", status=404)
    if cs["action_type"] != APPLY_ACTION:
        raise ReorgError("只能对已应用的重组变更集生成补偿撤销", code="not_applied")
    if cs["status"] == "reverted":
        raise ReorgError("该变更集已经补偿撤销", code="already_reverted")
    if cs["status"] != "applied":
        raise ReorgError("只有已应用的变更集可补偿撤销（当前：" + str(cs["status"]) + "）", code="not_applied")
    account, group = _scope_checked(conn, scope_set, int(cs["account_scope_id"]), int(cs["group_scope_id"]))
    reason = _clean_text(rationale or ("补偿撤销变更集 #" + str(cid)), "rationale", MAX_RATIONALE)
    title = ("补偿撤销变更集 #" + str(cid) + "：" + str(cs.get("title") or ""))[:MAX_TITLE]
    raw = {
        "schema_version": PLAN_SCHEMA_VERSION, "action_type": REVERT_ACTION,
        "account_scope_id": account, "group_scope_id": group, "title": title,
        "rationale": reason, "summary": "基于已应用变更集 #" + str(cid) + " 的快照做逐项补偿，不整库覆盖",
        "target_changeset_id": cid,
        "operations": [{"op_id": "revert-1", "type": "revert", "target_changeset_id": cid, "reason": reason}],
    }
    return _normalize_plan(conn, raw)


# ---------------------------------------------------------------- proposal submission (server-owned payload)

def _existing_proposal(conn, key: str):
    return conn.execute(
        "SELECT id,action_type,payload_json,diff_json,review_status,target_object_id,base_version "
        "FROM proposals WHERE idempotency_key=?", (key,),
    ).fetchone()


def _primary_target_id(conn, normalized: Mapping[str, Any]) -> tuple[int | None, int | None]:
    if normalized["action_type"] == APPLY_ACTION:
        for op in normalized["operations"]:
            ref = op["retain"] if op["type"] == "merge" else op["source"]
            if "object_id" in ref:
                oid = int(ref["object_id"])
                snap = _load_snapshot(conn, oid)
                if snap is not None:
                    return oid, int(snap["version"])
    return None, None


def _reorg_key(action: str, account: int, group: int, pd: str) -> str:
    return "reorg:v1:" + digest({"v": 1, "action": action, "account": account, "group": group, "plan_digest": pd})


def submit(conn, scope_set, plan, *, account_scope_id=None, group_scope_id=None, actor_type="admin",
           actor_id="", rationale=None, run_id=None, trial=None) -> dict[str, Any]:
    """服务端规范化/预览后，原子创建待审 changeset + proposal；同计划同范围幂等。"""
    _require_installed(conn)
    normalized = _normalize_plan(conn, plan, account_scope_id, group_scope_id)
    account, group = _scope_checked(conn, scope_set, normalized["account_scope_id"], normalized["group_scope_id"])
    if rationale is not None:
        normalized["rationale"] = _clean_text(rationale, "rationale", MAX_RATIONALE)
    pd = plan_digest(normalized)
    action = normalized["action_type"]
    key = _reorg_key(action, account, group, pd)
    existing = _existing_proposal(conn, key)
    if existing is not None:
        payload = _loads(existing["payload_json"], {})
        if str(existing["action_type"]) != action or not isinstance(payload, dict) or payload.get("plan_digest") != pd:
            raise ReorgError("同一幂等键对应了不同重组计划，拒绝覆盖", code="idempotency_conflict", status=409)
        cs = conn.execute("SELECT * FROM reorg_changesets WHERE proposal_id=?", (int(existing["id"]),)).fetchone()
        return {"created": False, "proposal_id": int(existing["id"]),
                "changeset_id": None if cs is None else int(cs["id"]),
                "review_status": str(existing["review_status"]),
                "preview": None if cs is None else _loads(cs["preview_json"], {}),
                "plan_digest": pd}
    if action == REVERT_ACTION:
        source_id = int(normalized["target_changeset_id"])
        source_cs = _load_changeset(conn, source_id)
        if source_cs is None:
            raise ReorgError("补偿目标变更集不存在", code="not_found", status=404)
        if source_cs["status"] == "reverted":
            raise ReorgError("该变更集已经补偿撤销", code="already_reverted")
        if source_cs["status"] == "applied":
            prior = conn.execute(
                "SELECT id,status FROM reorg_changesets WHERE source_changeset_id=? AND action_type=? "
                "AND status IN ('pending','applied','reverted') ORDER BY id DESC LIMIT 1",
                (source_id, REVERT_ACTION),
            ).fetchone()
            if prior is not None:
                raise ReorgError("该变更集已有补偿撤销提案或已撤销（变更集 #" + str(prior["id"]) + "）",
                                 code="revert_already_exists", status=409, detail={"revert_changeset_id": int(prior["id"])})
    public = preview(conn, scope_set, normalized)
    if not public["ready"]:
        raise ReorgError("变更集存在未解决冲突，不能送审", code="unresolved_conflicts",
                         detail={"conflicts": public["conflicts"]})
    trial_result = _invoke_trial(trial, normalized, copy.deepcopy(public))
    public["trial"] = trial_result
    public["draft"]["trial_status"] = trial_result.get("status")
    public["draft"]["trial"] = copy.deepcopy(trial_result)
    target_oid, base_version = _primary_target_id(conn, normalized)
    now = utc_now_iso()
    try:
        with repo.transaction(conn):
            # 事务内二次幂等检查，避免并发提交双写。
            existing = _existing_proposal(conn, key)
            if existing is not None:
                payload = _loads(existing["payload_json"], {})
                if str(existing["action_type"]) != action or payload.get("plan_digest") != pd:
                    raise ReorgError("同一幂等键对应了不同重组计划，拒绝覆盖", code="idempotency_conflict", status=409)
                cs = conn.execute("SELECT * FROM reorg_changesets WHERE proposal_id=?", (int(existing["id"]),)).fetchone()
                return {"created": False, "proposal_id": int(existing["id"]),
                        "changeset_id": None if cs is None else int(cs["id"]),
                        "review_status": str(existing["review_status"]),
                        "preview": None if cs is None else _loads(cs["preview_json"], {}),
                        "plan_digest": pd}
            if action == REVERT_ACTION:
                prior = conn.execute(
                    "SELECT id,status FROM reorg_changesets WHERE source_changeset_id=? AND action_type=? "
                    "AND status IN ('pending','applied','reverted') ORDER BY id DESC LIMIT 1",
                    (int(normalized["target_changeset_id"]), REVERT_ACTION),
                ).fetchone()
                if prior is not None:
                    raise ReorgError("该变更集已有补偿撤销提案或已撤销（变更集 #" + str(prior["id"]) + "）",
                                     code="revert_already_exists", status=409, detail={"revert_changeset_id": int(prior["id"])})
            src_id = int(normalized["target_changeset_id"]) if action == REVERT_ACTION else None
            cur = conn.execute(
                "INSERT INTO reorg_changesets(account_scope_id,group_scope_id,action_type,status,revision,title,"
                "rationale,plan_json,plan_digest,preview_json,preview_digest,base_state_json,base_state_digest,"
                "source_changeset_id,created_by,created_at,updated_at,submitted_at) "
                "VALUES(?,?,?,'pending',1,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (account, group, action, normalized.get("title", ""), normalized.get("rationale", ""),
                 _dumps(normalized), pd, _dumps(public), public["preview_digest"],
                 _dumps({"state_digest": public["state_digest"], "plan_digest": pd}),
                 public["state_digest"], src_id, str(actor_id or actor_type), now, now, now),
            )
            changeset_id = int(cur.lastrowid)
            payload = {
                "action": action, "account_scope_id": account, "group_scope_id": group,
                "changeset_id": changeset_id, "plan": normalized, "plan_digest": pd,
                "preview_digest": public["preview_digest"], "base_state_digest": public["state_digest"],
                "summary": public["summary"], "trial": trial_result,
            }
            if src_id is not None:
                payload["reverts_changeset_id"] = src_id
            diff = {
                "marker": MARKER, "action_type": action, "changeset_id": changeset_id,
                "title": normalized.get("title", ""), "summary": public["summary"],
                "plan_digest": pd, "base_state_digest": public["state_digest"],
                "preview_digest": public["preview_digest"], "trial": trial_result,
                "blocking": public["blocking"],
            }
            if src_id is not None:
                diff["reverts_changeset_id"] = src_id
            try:
                cur = conn.execute(
                    "INSERT INTO proposals(run_id,action_type,target_object_id,base_version,idempotency_key,"
                    "payload_json,diff_json,rationale,review_status,created_at) VALUES(?,?,?,?,?,?,?,?, 'pending', ?)",
                    (run_id, action, target_oid, base_version, key, _dumps(payload), _dumps(diff),
                     normalized.get("rationale", "") or "", now),
                )
            except sqlite3.IntegrityError as exc:
                text = str(exc)
                if "CHECK constraint failed" in text or "action_type" in text:
                    raise ReorgError("proposals.action_type CHECK 尚未允许 " + action +
                                     "；请先接入 schema 迁移，不能绕过人审或降级写入",
                                     code="proposal_schema_not_ready", status=503) from exc
                if "proposal_evidence" in text or "FOREIGN KEY" in text:
                    raise ReorgError("重组提案关联的运行/目标不存在：" + text, code="proposal_create_failed") from exc
                raise ReorgError("创建重组提案失败：" + text, code="proposal_create_failed") from exc
            proposal_id = int(cur.lastrowid)
            conn.execute("UPDATE reorg_changesets SET proposal_id=?, updated_at=? WHERE id=?",
                         (proposal_id, now, changeset_id))
            public["changeset_id"] = changeset_id
            public["proposal_id"] = proposal_id
            conn.execute("UPDATE reorg_changesets SET preview_json=?, result_json=? WHERE id=?",
                         (_dumps(public), _dumps({"proposal_id": proposal_id}), changeset_id))
            return {"created": True, "proposal_id": proposal_id, "changeset_id": changeset_id,
                    "review_status": "pending", "preview": public, "plan_digest": pd,
                    "state_digest": public["state_digest"], "preview_digest": public["preview_digest"]}
    except ReorgError:
        raise
    except sqlite3.Error as exc:
        raise ReorgError("提交重组提案失败：" + str(exc), code="proposal_create_failed") from exc


# ---------------------------------------------------------------- apply / approval adapter / undo

def _proposal_payload(proposal: Mapping[str, Any]) -> dict[str, Any]:
    raw = proposal.get("payload")
    if isinstance(raw, Mapping):
        return dict(raw)
    raw = _loads(proposal.get("payload_json"), {})
    return dict(raw) if isinstance(raw, Mapping) else {}


def _idempotent_success(conn, pid: int | None, cs_id: int | None, proposal: Mapping[str, Any] | None = None) -> ReorgApproval | None:
    cs = _load_changeset(conn, cs_id) if cs_id is not None else None
    if cs is None and pid is not None:
        row = conn.execute("SELECT id FROM reorg_changesets WHERE proposal_id=?", (int(pid),)).fetchone()
        if row is not None:
            cs = _load_changeset(conn, int(row[0])); cs_id = int(row[0])
    if cs is None:
        return None
    if cs["status"] == "applied":
        detail = _loads(cs["result_json"], {})
        if not isinstance(detail, dict):
            detail = {}
        detail = dict(detail)
        detail.update({"changeset_id": int(cs["id"]), "proposal_id": cs["proposal_id"],
                       "idempotent": True, "action_type": cs["action_type"]})
        return ReorgApproval("success", "", "该重组变更集已经应用，本次未重复写入", detail)
    return None


def apply(conn, payload=None, *, actor_type="admin", actor_id="", note="", allowed_scope_ids=None,
          scope_set=None, proposal_id=None, proposal=None) -> ReorgApproval:
    """审批/服务端落地入口：校验基线版本与关键关系，一个事务执行全部固定操作。

    接受：已提交提案（proposal= 或 payload 为 proposal）、changeset_id、或内联 {plan: ...}。
    重复应用到已应用且状态未撤销的同一 changeset 返回幂等成功，不重复创建或迁移。
    """
    _require_installed(conn)
    try:
        if proposal is None and isinstance(payload, Mapping) and payload.get("action_type") in ACTIONS \
                and ("payload" in payload or "payload_json" in payload):
            proposal = payload
        pid = int(proposal_id) if proposal_id is not None else (int(proposal["id"]) if proposal is not None else None)
        meta: dict[str, Any] = {}
        if proposal is not None:
            meta = _proposal_payload(proposal)
        plan_input = None
        cs_id: int | None = None
        baseline_digest = None
        if proposal is not None:
            cs_id = meta.get("changeset_id") if _is_int(meta.get("changeset_id")) else None
            baseline_digest = meta.get("base_state_digest")
            plan_input = meta.get("plan")
        elif _is_int(payload):
            cs_id = int(payload)
        elif isinstance(payload, Mapping):
            if "plan" in payload:
                plan_input = payload["plan"]
                cs_id = int(payload["changeset_id"]) if _is_int(payload.get("changeset_id")) else cs_id
                baseline_digest = payload.get("base_state_digest")
            elif "changeset_id" in payload and "operations" not in payload and "action_type" not in payload:
                cs_id = int(payload["changeset_id"])
                baseline_digest = payload.get("base_state_digest")
            else:
                plan_input = payload
                if _is_int(payload.get("changeset_id")):
                    cs_id = int(payload["changeset_id"])
                    baseline_digest = payload.get("base_state_digest")
        else:
            raise ReorgError("apply 需要 proposal、changeset_id 或包含 operations 的计划", code="invalid_payload")
        if proposal is not None and str(proposal.get("action_type")) not in ACTIONS:
            return ReorgApproval("failed", "payload_action_mismatch", "不是重组提案动作", {"proposal_id": pid})
        if cs_id is not None:
            row = _load_changeset(conn, cs_id)
            if row is None:
                return ReorgApproval("failed", "not_found", "重组变更集不存在：" + str(cs_id), {"changeset_id": cs_id})
            if plan_input is None:
                plan_input = _loads(row["plan_json"], {})
            if row.get("base_state_digest"):
                baseline_digest = row["base_state_digest"]
        if plan_input is None:
            return ReorgApproval("failed", "not_found", "找不到要应用的重组计划", {"changeset_id": cs_id})
        normalized = _normalize_plan(conn, plan_input)
        action = normalized["action_type"]
        if proposal is not None and str(proposal.get("action_type")) != action:
            return ReorgApproval("failed", "payload_action_mismatch", "提案动作与计划不一致", {"proposal_id": pid})
        pd = plan_digest(normalized)
        if proposal is not None:
            expected_pd = meta.get("plan_digest")
            if expected_pd is not None and expected_pd != pd:
                return ReorgApproval("failed", "payload_action_mismatch", "提案 payload 与计划摘要不一致", {"proposal_id": pid})
            if pid is not None:
                prow = conn.execute("SELECT id,action_type,review_status,payload_json,diff_json,base_version,target_object_id FROM proposals WHERE id=?", (pid,)).fetchone()
                if prow is None:
                    return ReorgApproval("failed", "not_found", "提案不存在", {"proposal_id": pid})
                if str(prow["review_status"]) == "approved":
                    done = _idempotent_success(conn, pid, cs_id)
                    if done is not None:
                        return done
                    return ReorgApproval("failed", "already_reverted", "原提案已应用但变更集已撤销，不能再次应用", {"proposal_id": pid})
                if str(prow["review_status"]) == "conflict":
                    prev = _loads(prow["diff_json"], {})
                    prev_conf = prev.get("conflict") if isinstance(prev, dict) else None
                    return ReorgApproval("conflict", "already_conflict", "该提案已标记冲突，请重新预览后提交新提案",
                                         {"proposal_id": pid, "changeset_id": cs_id, "conflict": prev_conf})
                if str(prow["review_status"]) != "pending":
                    return ReorgApproval("failed", "not_pending", "提案状态为 " + str(prow["review_status"]) + "，不可审批", {"proposal_id": pid})
        if cs_id is not None:
            cs = _load_changeset(conn, cs_id)
            if cs is None:
                return ReorgApproval("failed", "not_found", "重组变更集不存在", {"changeset_id": cs_id})
            if cs["action_type"] != action:
                return ReorgApproval("failed", "payload_action_mismatch", "变更集动作与计划不一致", {"changeset_id": cs_id})
            if cs["status"] == "applied":
                done = _idempotent_success(conn, pid, cs_id)
                if done is not None:
                    return done
            if cs["status"] == "conflict":
                return ReorgApproval("conflict", "already_conflict", "该变更集已标记冲突，需重新预览提交", {"changeset_id": cs_id, "proposal_id": pid})
            if cs["status"] in ("reverted", "rejected", "abandoned"):
                return ReorgApproval("failed", "not_pending", "变更集状态为 " + str(cs["status"]) + "，不可应用", {"changeset_id": cs_id})
            if cs["plan_digest"] != pd:
                return ReorgApproval("failed", "payload_action_mismatch", "变更集存储计划摘要不一致", {"changeset_id": cs_id})
        if actor_type not in ("owner", "admin"):
            return ReorgApproval("failed", "scope_denied", "重组变更集必须由管理员/所有者人工审批", {"proposal_id": pid})
        account, group = int(normalized["account_scope_id"]), int(normalized["group_scope_id"])
        if allowed_scope_ids is not None:
            allowed = {int(x) for x in allowed_scope_ids}
            if account not in allowed or group not in allowed:
                return ReorgApproval("failed", "scope_denied", "账号或群不在当前管理范围", {"proposal_id": pid})
        gid = repo.global_scope_id(conn)
        if gid is None:
            return ReorgApproval("failed", "scope_denied", "缺少 Global 作用域", {"proposal_id": pid})
        if scope_set is None:
            scope_set = sp.resolve_scope_set(int(gid), account, group)
        account, group = _scope_checked(conn, scope_set, account, group)
        now = utc_now_iso()
        try:
            with repo.transaction(conn):
                # 在写锁内重新读取提案和变更集，避免审批并发/重复。
                if pid is not None:
                    prow = conn.execute("SELECT id,action_type,review_status,payload_json,diff_json FROM proposals WHERE id=?", (pid,)).fetchone()
                    if prow is None:
                        return ReorgApproval("failed", "not_found", "提案不存在", {"proposal_id": pid})
                    if prow["review_status"] == "approved":
                        done = _idempotent_success(conn, pid, cs_id)
                        if done is not None:
                            return done
                        return ReorgApproval("failed", "already_reverted", "原提案已应用但已撤销", {"proposal_id": pid})
                    if prow["review_status"] == "conflict":
                        prev = _loads(prow["diff_json"], {})
                        return ReorgApproval("conflict", "already_conflict", "该提案已标记冲突",
                                             {"proposal_id": pid, "changeset_id": cs_id,
                                              "conflict": prev.get("conflict") if isinstance(prev, dict) else None})
                    if prow["review_status"] != "pending":
                        return ReorgApproval("failed", "not_pending", "提案状态已变化：" + str(prow["review_status"]), {"proposal_id": pid})
                cs_row = _load_changeset(conn, cs_id) if cs_id is not None else None
                if cs_row is not None:
                    if cs_row["status"] == "applied":
                        done = _idempotent_success(conn, pid, cs_id)
                        if done is not None:
                            return done
                    if cs_row["status"] == "conflict":
                        return ReorgApproval("conflict", "already_conflict", "变更集已标记冲突", {"changeset_id": cs_id, "proposal_id": pid})
                    if cs_row["status"] not in ("draft", "pending"):
                        return ReorgApproval("failed", "not_pending", "变更集状态为 " + str(cs_row["status"]) + "，不可应用", {"changeset_id": cs_id})
                    if cs_row["base_state_digest"]:
                        baseline_digest = cs_row["base_state_digest"]
                # 重新做纯只读分析（当前状态）。
                analysis = _analyze_plan(conn, scope_set, normalized, account, group, int(gid))
                def mark_conflict(code: str, message: str, conflicts: list[dict[str, Any]]) -> ReorgApproval:
                    conflict_payload = {
                        "code": code, "message": message, "conflicts": conflicts,
                        "at": now, "plan_digest": pd, "state_digest": analysis["state_digest"],
                        "baseline_state_digest": baseline_digest,
                        "evidence": {"analysis_summary": analysis.get("summary"),
                                     "target_changeset_id": normalized.get("target_changeset_id")},
                    }
                    cur_cs_id = cs_id
                    if cur_cs_id is not None:
                        conn.execute(
                            "UPDATE reorg_changesets SET status='conflict', conflict_json=?, updated_at=? "
                            "WHERE id=? AND status IN ('draft','pending')",
                            (_dumps(conflict_payload), now, cur_cs_id),
                        )
                    if pid is not None:
                        prev = conn.execute("SELECT diff_json FROM proposals WHERE id=?", (pid,)).fetchone()
                        diff = _loads(prev[0], {}) if prev is not None else {}
                        if not isinstance(diff, dict):
                            diff = {}
                        diff["conflict"] = conflict_payload
                        cur = conn.execute(
                            "UPDATE proposals SET review_status='conflict', reviewed_by=?, reviewed_at=?, review_note=?, diff_json=? "
                            "WHERE id=? AND review_status='pending'",
                            (str(actor_id or actor_type), now, message[:500], _dumps(diff), pid),
                        )
                        if cur.rowcount != 1:
                            raise ReorgError("提案状态在审批中被并发改动", code="not_pending")
                    return ReorgApproval("conflict", code, message,
                                         {"changeset_id": cur_cs_id, "proposal_id": pid, "conflicts": conflicts,
                                          "conflict": conflict_payload})
                blocking = list(analysis.get("blocking", []))
                if baseline_digest is not None and baseline_digest != analysis["state_digest"]:
                    extra_conflict = {
                        "code": "state_changed_after_submit",
                        "message": "提交后目标版本、关键关系或分类版本已变化；批准冲突且零覆盖",
                        "baseline_state_digest": baseline_digest, "current_state_digest": analysis["state_digest"],
                    }
                    if not any(c.get("code") == "state_changed_after_submit" for c in blocking):
                        blocking.insert(0, extra_conflict)
                if blocking:
                    code = "version_conflict" if any(c.get("code") in ("version_conflict", "state_changed_after_submit", "object_archived", "object_missing", "object_changed_after_apply", "relation_changed_after_apply", "relation_added_after_apply") for c in blocking) else "unresolved_conflicts"
                    return mark_conflict(code, blocking[0].get("message") or "重组变更集存在冲突", blocking)
                # 若为内联直接应用且尚无 changeset，则在同一事务内补建 pending 行。
                if cs_id is None:
                    src_id = int(normalized["target_changeset_id"]) if action == REVERT_ACTION else None
                    cur = conn.execute(
                        "INSERT INTO reorg_changesets(account_scope_id,group_scope_id,action_type,status,revision,title,"
                        "rationale,plan_json,plan_digest,preview_json,preview_digest,base_state_json,base_state_digest,"
                        "source_changeset_id,created_by,created_at,updated_at,submitted_at) "
                        "VALUES(?,?,?,'pending',1,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (account, group, action, normalized.get("title", ""), normalized.get("rationale", ""),
                         _dumps(normalized), pd, _dumps(_build_public_preview(analysis)), analysis["preview_digest"],
                         _dumps({"state_digest": analysis["state_digest"], "plan_digest": pd}),
                         analysis["state_digest"], src_id, str(actor_id or actor_type), now, now, now),
                    )
                    cs_id = int(cur.lastrowid)
                    if pid is not None:
                        conn.execute("UPDATE reorg_changesets SET proposal_id=? WHERE id=?", (pid, cs_id))
                result = _execute_analysis(
                    conn, scope_set, analysis, actor_type=actor_type, actor_id=actor_id,
                    proposal_id=pid, changeset_id=int(cs_id), now=now, is_revert=action == REVERT_ACTION,
                )
                detail = dict(result)
                detail.update({"changeset_id": int(cs_id), "proposal_id": pid,
                               "action_type": action, "plan_digest": pd, "idempotent": False,
                               "state_digest": analysis["state_digest"],
                               "trial": _loads((_load_changeset(conn, int(cs_id)) or {}).get("preview_json"), {}).get("trial")
                                        if action == APPLY_ACTION else None})
                if action == REVERT_ACTION:
                    orig_id = int(normalized["target_changeset_id"])
                    orig = _load_changeset(conn, orig_id)
                    cur = conn.execute(
                        "UPDATE reorg_changesets SET status='reverted', reverted_at=?, updated_at=? WHERE id=? AND status='applied'",
                        (now, now, orig_id),
                    )
                    if cur.rowcount != 1:
                        raise ReorgError("原变更集状态已变化，无法完成补偿撤销", code="state_conflict")
                    if orig is not None and orig.get("proposal_id"):
                        conn.execute(
                            "UPDATE proposals SET review_status='reverted', review_note=? WHERE id=? AND review_status='approved'",
                            (("由补偿变更集 #" + str(cs_id) + " 撤销")[:500], int(orig["proposal_id"])),
                        )
                    detail["reverted_changeset_id"] = orig_id
                    detail["revert_changeset_id"] = int(cs_id)
                conn.execute(
                    "UPDATE reorg_changesets SET status='applied', applied_at=?, updated_at=?, result_json=?, conflict_json='{}' "
                    "WHERE id=? AND status IN ('draft','pending')",
                    (now, now, _dumps(detail), int(cs_id)),
                )
                if pid is not None:
                    diff = _loads((conn.execute("SELECT diff_json FROM proposals WHERE id=?", (pid,)).fetchone() or ["{}"])[0], {})
                    if not isinstance(diff, dict):
                        diff = {}
                    diff["result"] = {k: detail.get(k) for k in ("changeset_id", "created", "updated", "archived",
                                                                   "restored", "source_ranges", "idempotent")}
                    if action == REVERT_ACTION:
                        diff["reverted_changeset_id"] = int(normalized["target_changeset_id"])
                    cur = conn.execute(
                        "UPDATE proposals SET review_status='approved', reviewed_by=?, reviewed_at=?, review_note=?, diff_json=? "
                        "WHERE id=? AND review_status='pending'",
                        (str(actor_id or actor_type), now, str(note or "")[:500], _dumps(diff), pid),
                    )
                    if cur.rowcount != 1:
                        raise ReorgError("提案在批准过程中被并发改动", code="not_pending")
                detail["idempotent"] = False
                return ReorgApproval("success", "", "补偿撤销已应用" if action == REVERT_ACTION else "重组变更集已应用", detail)
        except ReorgError as exc:
            return ReorgApproval("failed", exc.code, str(exc), dict(exc.detail, changeset_id=cs_id, proposal_id=pid))
        except (audit_mod.AuditError, repo.RepositoryError, sqlite3.Error, ValueError) as exc:
            return ReorgApproval("failed", getattr(exc, "code", "apply_failed"), str(exc),
                                 {"changeset_id": cs_id, "proposal_id": pid, "error_type": type(exc).__name__})
        except Exception as exc:
            return ReorgApproval("failed", "apply_failed", type(exc).__name__ + ": " + str(exc),
                                 {"changeset_id": cs_id, "proposal_id": pid})
    except ReorgError as exc:
        return ReorgApproval("failed", exc.code, str(exc), exc.detail)


def approve_proposal(conn, proposal, *, allowed_scope_ids=None, actor_type="owner", actor_id="", note="") -> ReorgApproval:
    """供 ontology.approval 分发调用；返回 outcome/code/message/detail，重复批准幂等。"""
    if not isinstance(proposal, Mapping) or str(proposal.get("action_type")) not in ACTIONS:
        return ReorgApproval("failed", "payload_action_mismatch", "不是可分发的重组提案")
    return apply(conn, proposal=proposal, allowed_scope_ids=allowed_scope_ids,
                 actor_type=actor_type, actor_id=actor_id, note=note)


def submit_revert(conn, scope_set, changeset_id: int, *, actor_id="", rationale="", trial=None) -> dict[str, Any]:
    """生成并提交补偿提案；不应用、不修改正式对象。"""
    plan = compensation_plan(conn, scope_set, changeset_id, rationale=rationale)
    return submit(conn, scope_set, plan, actor_id=actor_id, trial=trial)


def undo(conn, payload, *, actor_type="admin", actor_id="", note="", allowed_scope_ids=None,
         scope_set=None, proposal=None, rationale="") -> ReorgApproval:
    """补偿撤销服务入口。

    - 传补偿提案/撤销计划：走审批 apply（同一事务）；
    - 传原 apply changeset_id / {target_changeset_id}：生成补偿计划并直接应用（测试/运维适配器）。
    """
    if proposal is not None:
        return approve_proposal(conn, proposal, allowed_scope_ids=allowed_scope_ids,
                                actor_type=actor_type, actor_id=actor_id, note=note)
    if isinstance(payload, Mapping) and payload.get("action_type") in ACTIONS and ("payload" in payload or "payload_json" in payload):
        return approve_proposal(conn, payload, allowed_scope_ids=allowed_scope_ids,
                                actor_type=actor_type, actor_id=actor_id, note=note)
    if isinstance(payload, Mapping) and (
        payload.get("action_type") == REVERT_ACTION
        or (isinstance(payload.get("plan"), Mapping) and payload["plan"].get("action_type") == REVERT_ACTION)
    ):
        return apply(conn, payload, actor_type=actor_type, actor_id=actor_id, note=note,
                     allowed_scope_ids=allowed_scope_ids, scope_set=scope_set)
    target = None
    if _is_int(payload):
        target = int(payload)
    elif isinstance(payload, Mapping):
        target = payload.get("target_changeset_id", payload.get("changeset_id"))
        rationale = payload.get("rationale", rationale)
    if not _is_int(target):
        return ReorgApproval("failed", "invalid_payload", "undo 需要原 changeset_id 或补偿计划/提案")
    try:
        cs = _load_changeset(conn, int(target))
        if cs is None:
            return ReorgApproval("failed", "not_found", "原变更集不存在", {"target_changeset_id": int(target)})
        gid = repo.global_scope_id(conn)
        if scope_set is None:
            scope_set = sp.resolve_scope_set(int(gid), int(cs["account_scope_id"]), int(cs["group_scope_id"]))
        plan = compensation_plan(conn, scope_set, int(target), rationale=rationale)
        return apply(conn, {"plan": plan}, actor_type=actor_type, actor_id=actor_id, note=note,
                     allowed_scope_ids=allowed_scope_ids, scope_set=scope_set)
    except ReorgError as exc:
        return ReorgApproval("failed", exc.code, str(exc), exc.detail)


__all__ = [
    "APPLY_ACTION", "REVERT_ACTION", "ACTIONS", "MARKER", "PLAN_SCHEMA_VERSION",
    "ReorgError", "ReorgApproval", "preview", "compensation_plan", "submit", "submit_revert",
    "apply", "approve_proposal", "undo", "plan_digest",
]












def _norm_link_res(raw: Any, what: str) -> list[dict[str, Any]]:
    items = _normalize_resolution_list(raw, {"redirect", "dedupe", "drop", "keep"}, {"link_id", "to"}, what)
    for row in items:
        if what.startswith("split") and row["action"] == "redirect" and "to" not in row:
            raise ReorgError(what + " redirect 必须给出 to 目标", code="invalid_plan")
        if (what.startswith("merge") or row["action"] != "redirect") and "to" in row:
            raise ReorgError(what + " 只有 split 的 redirect 接受 to", code="invalid_plan")
    return items


def _norm_child_res(raw: Any, what: str) -> list[dict[str, Any]]:
    items = _normalize_resolution_list(raw, {"move", "keep"}, {"child_object_id", "to"}, what)
    for row in items:
        if row["action"] == "move" and "to" not in row and what.startswith("split"):
            raise ReorgError(what + " move 必须给出 to 目标", code="invalid_plan")
        if row["action"] != "move" and "to" in row:
            raise ReorgError(what + " 仅 move 接受 to", code="invalid_plan")
    return items
