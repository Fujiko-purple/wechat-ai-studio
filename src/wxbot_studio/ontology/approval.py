"""ontology.approval · 提案审批（人审）与落地。

状态：W7 实现（w7-approve）。

职责：
- `approve()`：按母文档 §9.4 的七步顺序，把一条 pending 提案落成真数据
- `reject()`：只改提案状态，不动业务对象、不写 audit
- `approve_many()`：批处理，**每条独立事务**（§9.4-8），逐条返回 success/conflict/failed
- 落地时:业务写（一律经 `ontology.repo`）→ `audit.append` → `outbox`（repo 自己写）→ 提案置 approved，**同一事务**

不做：
- 不做自动审批；不做批量聚合（逐条返回，不因为一条 conflict 就中断）
- 不物理删除任何对象（归档走 repo.archive_object）
- 不写 proposals 之外的状态机跳转（`pending → approved|conflict|rejected` 之外一律拒绝）
- 不做 Curator 的工具调用（那是 curator/ 的事；本模块只被人类会话调用）

契约：docs/contracts/governance.md §3；母文档 §9.1 / §9.4 / §9.5
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..storage.schema_world import utc_now_iso
from . import audit as audit_mod
from . import archival, draft_policy, repo
from . import classification_registry
from . import field_templates
from . import records as records_mod
from . import relation_changes, reorganization
from . import scope_policy as sp

#: 需要 base_version 的动作（§9.4-4）。`create_object` 没有基线版本，其余可空。
VERSIONED_ACTIONS = frozenset({"update_object", "archive_object"})

#: 需要目标对象的动作。`create_object` 是唯一没有 target 的。
NEEDS_TARGET = frozenset({
    "update_object", "archive_object", "add_alias", "remove_alias",
    "add_link", "remove_link", "add_source", "merge_chapters", "reorder_chapters",
})

#: DDL 里 object_sources.source_role 的合法值（不要自己发明 primary/supporting）。
SOURCE_ROLES = frozenset({"chapter_part", "origin", "evidence", "episode_msg", "member_evidence"})

#: DDL 里 links.relation 的合法值。
LINK_RELATIONS = frozenset({"appears_in", "related_to", "origin_of", "belongs_to", "mentions"})

#: DDL 里 aliases.match_mode 的合法值。
MATCH_MODES = frozenset({"substring", "word_boundary", "exact"})

#: 模型/提案里绝不允许出现的键（出现即判 schema_invalid，防止借字段越权）。
FORBIDDEN_FIELD_KEYS = frozenset({
    "id", "object_id", "object_type", "version", "status", "scope_id", "scope_type",
    "created_at", "updated_at", "group_scope_id", "work_object_id",
})

_ACTOR_TYPES = frozenset({"owner", "admin", "curator_system", "migration"})


class ApprovalError(Exception):
    """审批过程中的可预期拒绝。code 是稳定字符串，可直接写进 Trace 与页面提示。"""

    def __init__(self, message: str = "", *, code: str = "approval_failed", detail: Any = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


@dataclass(frozen=True)
class ApprovalResult:
    """一条提案的审批结果。

    outcome: success（落地成功）/ conflict（版本冲突，提案已标 conflict）/ rejected / failed
    object_id: 落地后的对象 id（create 是新 id；其余是目标 id；失败为 None）
    to_version: 落地后的对象版本（失败为 None）
    """

    proposal_id: int
    outcome: str
    code: str = ""
    message: str = ""
    object_id: int | None = None
    to_version: int | None = None
    audit_id: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome == "success"


# ──────────────────────────────────────────────────────────────── 内部读取
def _load_proposal(conn, proposal_id):
    """读一条提案并解析 payload/diff；不存在返回 None。"""
    row = conn.execute(
        "SELECT id, action_type, target_object_id, base_version, idempotency_key,"
        " payload_json, diff_json, rationale, review_status, run_id"
        " FROM proposals WHERE id = ?",
        (int(proposal_id),),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    for key in ("payload_json", "diff_json"):
        try:
            data[key.replace("_json", "")] = json.loads(data.get(key) or "{}")
        except (TypeError, ValueError):
            data[key.replace("_json", "")] = {}
    return data


def _load_object(conn, object_id):
    """读 objects 行的最小投影；不存在返回 None。"""
    row = conn.execute(
        "SELECT id, object_type, scope_id, status, version FROM objects WHERE id = ?",
        (int(object_id),),
    ).fetchone()
    return None if row is None else dict(row)


def _snapshot(conn, object_id):
    """对象快照：objects 行 + 对应子表行的浅拷贝（写进审计 before/after）。"""
    obj = _load_object(conn, object_id)
    if obj is None:
        return {}
    table = repo.SUBTYPE_TABLES.get(str(obj["object_type"]))
    out = dict(obj)
    if table:
        row = conn.execute("SELECT * FROM " + table + " WHERE object_id = ?", (int(object_id),)).fetchone()
        if row is not None:
            out["fields"] = dict(row)
            if table == "records":
                try:
                    parsed = json.loads(out["fields"].get("values_json") or "{}")
                except (TypeError, ValueError):
                    parsed = None
                out["fields"]["values"] = parsed if isinstance(parsed, dict) else None
    return out


def _mark(conn, proposal_id, status, *, actor_type, actor_id, note):
    """把 pending 提案改成某个终态；返回是否真的改了（并发审批时只有一个能改到）。

    用 `WHERE review_status = 'pending'` 做条件更新：两个人同时点批准，只有一个 rowcount=1。
    """
    cur = conn.execute(
        "UPDATE proposals SET review_status = ?, reviewed_by = ?, reviewed_at = ?, review_note = ?"
        " WHERE id = ? AND review_status = 'pending'",
        (status, str(actor_id or actor_type), utc_now_iso(), str(note or "")[:500], int(proposal_id)),
    )
    return cur.rowcount == 1


# ──────────────────────────────────────────────────────────── payload 校验
def _require_mapping(payload: Any, action: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApprovalError(
            "payload 必须是对象（dict），实际 " + type(payload).__name__,
            code="schema_invalid",
        )
    return payload


def _check_fields(action: str, fields: Any, *, chapter_parent=False) -> dict[str, Any]:
    """校验 `fields` 是可用的子表字段映射（键与值都过一遍）。"""
    if not isinstance(fields, dict):
        raise ApprovalError("fields 必须是对象，实际 " + type(fields).__name__, code="schema_invalid")
    if not fields:
        raise ApprovalError("fields 不能为空", code="schema_invalid")
    forbidden = FORBIDDEN_FIELD_KEYS - {"work_object_id"} if chapter_parent else FORBIDDEN_FIELD_KEYS
    bad = sorted(set(fields) & forbidden)
    if bad:
        raise ApprovalError(
            "fields 里不允许出现身份/版本/作用域字段：" + ", ".join(bad),
            code="schema_invalid",
            detail={"keys": bad},
        )
    for key, value in fields.items():
        if isinstance(value, (dict, list, tuple, set, bytes)):
            raise ApprovalError(
                "字段 " + str(key) + " 的值必须是标量（文本/数字/None），不接受复合类型",
                code="schema_invalid",
            )
    return fields


def validate_payload(conn, proposal) -> dict[str, Any]:
    """对 payload 做服务端 Schema 校验，返回规范化后的 payload（不写库）。

    失败抛 ApprovalError(code="schema_invalid"|"payload_action_mismatch")。
    """
    action = str(proposal["action_type"])
    payload = _require_mapping(proposal.get("payload"), action)
    target = proposal.get("target_object_id")

    if action in NEEDS_TARGET and target is None:
        raise ApprovalError(
            action + " 必须带 target_object_id",
            code="payload_action_mismatch",
        )
    if action == "create_object" and target is not None:
        raise ApprovalError(
            "create_object 不应带 target_object_id（提案只能创建新对象）",
            code="payload_action_mismatch",
        )

    if action == "create_object":
        object_type = payload.get("object_type")
        if object_type not in repo.OBJECT_TYPES:
            raise ApprovalError(
                "object_type 非法：" + repr(object_type) + "；只允许 " + " / ".join(repo.OBJECT_TYPES),
                code="schema_invalid",
            )
        if not isinstance(payload.get("scope_id"), int) or isinstance(payload.get("scope_id"), bool):
            raise ApprovalError("create_object 必须给出整数 scope_id", code="schema_invalid")
        if object_type == "record":
            try:
                normalized_fields = records_mod.normalize_create_fields(
                    conn, int(payload["scope_id"]), payload.get("fields"))
            except records_mod.RecordError as exc:
                raise ApprovalError(str(exc), code=exc.code, detail=exc.detail) from exc
            return {"object_type": "record", "scope_id": int(payload["scope_id"]), "fields": normalized_fields}
        fields = _check_fields(action, payload.get("fields"),
                               chapter_parent=object_type == "chapter" and draft_policy.guarded(proposal))
        spec = repo.FIELD_SPECS[object_type]
        allowed = set(spec["required"]) | set(spec["optional"])
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise ApprovalError(
                object_type + " 不接受这些字段：" + ", ".join(unknown),
                code="schema_invalid",
            )
        missing = [name for name in spec["required"] if name not in fields]
        if missing:
            raise ApprovalError(object_type + " 缺少必填字段：" + ", ".join(missing), code="schema_invalid")
        return {"object_type": object_type, "scope_id": int(payload["scope_id"]), "fields": dict(fields)}

    if action == "update_object":
        target_row = _load_object(conn, target) if target is not None else None
        if target_row is not None and str(target_row.get("object_type")) == "record":
            try:
                normalized_fields = records_mod.normalize_update_fields(
                    conn, int(target), payload.get("fields"), allow_upgrade=True)
            except records_mod.RecordError as exc:
                raise ApprovalError(str(exc), code=exc.code, detail=exc.detail) from exc
            return {"fields": normalized_fields}
        return {"fields": dict(_check_fields(action, payload.get("fields")))}

    if action == "archive_object":
        return {}

    if action == "add_alias":
        alias = payload.get("alias")
        if not isinstance(alias, str) or not alias.strip():
            raise ApprovalError("add_alias 需要非空字符串 alias", code="schema_invalid")
        if len(alias) > 200:
            raise ApprovalError("alias 过长（>200 字符）", code="schema_invalid")
        scope_id = payload.get("scope_id")
        if not isinstance(scope_id, int) or isinstance(scope_id, bool):
            raise ApprovalError("add_alias 需要整数 scope_id", code="schema_invalid")
        # 原有工具和人工入口仍沿用原匹配策略。手工治理只批准精确别名。
        mode = "exact" if draft_policy.guarded(proposal) else str(payload.get("match_mode") or "substring")
        if mode not in MATCH_MODES:
            raise ApprovalError("match_mode 非法：" + mode, code="schema_invalid")
        return {"alias": alias.strip(), "scope_id": int(scope_id), "match_mode": mode}

    if action == "remove_alias":
        alias_id = payload.get("alias_id")
        if not isinstance(alias_id, int) or isinstance(alias_id, bool):
            raise ApprovalError("remove_alias 需要整数 alias_id", code="schema_invalid")
        return {"alias_id": int(alias_id)}

    if action == "add_link":
        dst = payload.get("dst_object_id")
        if not isinstance(dst, int) or isinstance(dst, bool):
            raise ApprovalError("add_link 需要整数 dst_object_id", code="schema_invalid")
        relation = str(payload.get("relation") or "")
        if relation not in LINK_RELATIONS:
            raise ApprovalError(
                "relation 非法：" + repr(relation) + "；只允许 " + " / ".join(sorted(LINK_RELATIONS)),
                code="schema_invalid",
            )
        return {"dst_object_id": int(dst), "relation": relation, "note": str(payload.get("note") or "")[:500]}

    if action == "remove_link":
        link_id = payload.get("link_id")
        if not isinstance(link_id, int) or isinstance(link_id, bool):
            raise ApprovalError("remove_link 需要整数 link_id", code="schema_invalid")
        return {"link_id": int(link_id)}

    if action == "add_source":
        msg_uid = payload.get("msg_uid")
        if not isinstance(msg_uid, str) or not msg_uid.strip():
            raise ApprovalError("add_source 需要非空 msg_uid", code="schema_invalid")
        role = str(payload.get("source_role") or "evidence")
        if role not in SOURCE_ROLES:
            raise ApprovalError(
                "source_role 非法：" + repr(role) + "；只允许 " + " / ".join(sorted(SOURCE_ROLES)),
                code="schema_invalid",
            )
        return {"msg_uid": msg_uid.strip(), "source_role": role}

    if action == "merge_chapters":
        ids = payload.get("chapter_ids")
        target_chapter = payload.get("target_chapter_id")
        if not isinstance(ids, list) or not ids or any(not isinstance(x, int) for x in ids):
            raise ApprovalError("merge_chapters 需要非空整数数组 chapter_ids", code="schema_invalid")
        if not isinstance(target_chapter, int) or isinstance(target_chapter, bool):
            raise ApprovalError("merge_chapters 需要整数 target_chapter_id", code="schema_invalid")
        sources = [int(x) for x in ids if int(x) != int(target_chapter)]
        if not sources:
            raise ApprovalError("merge_chapters 的 chapter_ids 去掉目标章之后为空", code="schema_invalid")
        return {"chapter_ids": sources, "target_chapter_id": int(target_chapter)}

    if action == "reorder_chapters":
        orders = payload.get("orders")
        if not isinstance(orders, list) or not orders:
            raise ApprovalError("reorder_chapters 需要非空 orders 数组", code="schema_invalid")
        pairs = []
        for item in orders:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ApprovalError("orders 的每一项必须是 [chapter_id, order_no]", code="schema_invalid")
            chapter_id, order_no = item
            if not isinstance(chapter_id, int) or isinstance(chapter_id, bool):
                raise ApprovalError("chapter_id 必须是整数", code="schema_invalid")
            if not isinstance(order_no, (int, float)) or isinstance(order_no, bool):
                raise ApprovalError("order_no 必须是数字", code="schema_invalid")
            pairs.append((int(chapter_id), float(order_no)))
        return {"orders": pairs}

    raise ApprovalError("未知的 action_type：" + action, code="payload_action_mismatch")




# ── record 模板升级审批复核（复用 update_object/audit，不新增动作）──────────────
_UPGRADE_CONFLICT_RECORD_CODES = {
    "template_version_stale": "template_version_conflict",
    "template_version_current": "template_version_conflict",
    "template_retired": "template_version_conflict",
    "template_binding_conflict": "template_binding_conflict",
}


def _upgrade_conflict_detail(exc) -> dict:
    detail = dict(getattr(exc, "detail", None) or {})
    if "target_template_version" in detail:
        detail["expected_template_version"] = detail.get("target_template_version")
    if "current_head" in detail:
        detail["current_template_head"] = detail.pop("current_head")
    return detail


def _precheck_record_upgrade(conn, proposal, pid, allowed_scope_ids, *, actor_type="owner", actor_id=""):
    """审批前置复核：先按库内真实归属核验管理权限与活动授权，再检查绑定/版本。

    权限不足或账号/群/授权非 active：直接 failed scope_denied，绝不改提案状态或写审计。
    权限通过后才发现模板/记录版本冲突：标 conflict，reviewed_by 保留真实审核人，失败返回 failed。
    """
    target = int(proposal["target_object_id"])
    # 1) 管理归属只从库内记录/模板读取，不信任 payload 里的账号/群。
    try:
        owner = records_mod.upgrade_ownership(conn, target)
    except records_mod.RecordError as exc:
        return ApprovalResult(pid, "failed", exc.code, str(exc), detail=exc.detail)
    if (not _scope_allowed(conn, allowed_scope_ids, owner["account_scope_id"])
            or not _scope_allowed(conn, allowed_scope_ids, owner["group_scope_id"])
            or not _scope_allowed(conn, allowed_scope_ids, owner["object_scope_id"])
            or int(owner["group_scope_id"]) != int(owner["object_scope_id"])):
        return ApprovalResult(pid, "failed", "scope_denied",
                              "升级需要同时具备目标账号与目标群的管理范围",
                              detail={"account_scope_id": owner["account_scope_id"],
                                      "group_scope_id": owner["group_scope_id"]})
    try:
        records_mod._require_management_binding(conn, owner["account_scope_id"], owner["group_scope_id"])
    except records_mod.RecordError as exc:
        return ApprovalResult(pid, "failed", "scope_denied", str(exc),
                              detail={"account_scope_id": owner["account_scope_id"],
                                      "group_scope_id": owner["group_scope_id"]})
    # 2) 权限与活动授权通过后才解析绑定、重验载荷身份与版本状态；冲突记录真实审核人。
    raw_fields = (proposal.get("payload") or {}).get("fields") or {}
    try:
        binding = records_mod.validate_upgrade_binding(raw_fields.get(records_mod.UPGRADE_BINDING_KEY))
    except records_mod.RecordError as exc:
        return ApprovalResult(pid, "failed", exc.code, str(exc), detail=exc.detail)
    if binding["record_id"] != target:
        return ApprovalResult(pid, "failed", "payload_action_mismatch",
                              "升级绑定记录与提案目标不一致", detail={"record_id": target})
    try:
        records_mod.inspect_upgrade_state(conn, target, binding)
    except records_mod.RecordError as exc:
        mapped = _UPGRADE_CONFLICT_RECORD_CODES.get(exc.code)
        if mapped:
            detail = _upgrade_conflict_detail(exc)
            if not _mark(conn, pid, "conflict", actor_type=actor_type, actor_id=actor_id, note=str(exc)[:400]):
                return ApprovalResult(pid, "failed", "not_pending", "提案状态已变化，无法标记版本冲突")
            return ApprovalResult(pid, "conflict", mapped, str(exc), object_id=target, detail=detail)
        return ApprovalResult(pid, "failed", exc.code, str(exc), object_id=target, detail=exc.detail)
    base_version = proposal.get("base_version")
    obj = _load_object(conn, target)
    if obj is None:
        return ApprovalResult(pid, "failed", "not_found", "目标对象不存在：" + str(target))
    if base_version is None or int(base_version) != int(obj["version"]):
        note = "base_version=" + str(base_version) + " 与当前 version=" + str(obj["version"]) + " 不一致"
        if not _mark(conn, pid, "conflict", actor_type=actor_type, actor_id=actor_id, note=note):
            return ApprovalResult(pid, "failed", "not_pending", "提案状态已变化，无法标记版本冲突")
        return ApprovalResult(pid, "conflict", "version_conflict",
                              "版本冲突：提案基于 v" + str(base_version) + "，当前是 v" + str(obj["version"]),
                              object_id=target, detail={"base_version": base_version, "current_version": int(obj["version"])})
    return None


# ──────────────────────────────────────────────────────────── 落地（写）
def _apply(conn, proposal, payload, *, scope_set=None):
    """把已校验的 payload 落成真数据，返回 (object_id, to_version, extra)。

    一切 objects/子表写入都经 `ontology.repo`（§9.1）。关系/别名/来源三类允许直接
    INSERT/DELETE，但必须先过 ScopePolicy（§9.1 最后一行）。
    """
    action = str(proposal["action_type"])
    target = proposal.get("target_object_id")
    base_version = proposal.get("base_version")
    global_id = repo.global_scope_id(conn)

    if action == "create_object":
        new_id = repo.create_object(
            conn, payload["object_type"], payload["scope_id"], payload["fields"]
        )
        return int(new_id), 1, {}

    target_obj = _load_object(conn, target)
    if target_obj is None:
        raise ApprovalError("目标对象不存在：object_id=" + str(target), code="not_found")

    if action == "update_object":
        upgrade_binding = None
        applied_fields = payload.get("fields")
        if isinstance(applied_fields, dict) and records_mod.UPGRADE_BINDING_KEY in applied_fields:
            upgrade_binding = applied_fields.get(records_mod.UPGRADE_BINDING_KEY)
        new_version = repo.update_object(
            conn, int(target), int(base_version), applied_fields, scope_set=scope_set,
            approved_upgrade=upgrade_binding,
        )
        if upgrade_binding is not None:
            return int(target), int(new_version), {"record_upgrade": dict(upgrade_binding)}
        return int(target), int(new_version), {}

    if action == "archive_object":
        new_version = repo.archive_object(
            conn, int(target), int(base_version), scope_set=scope_set
        )
        return int(target), int(new_version), {}

    if action == "add_alias":
        alias_scope_id = payload["scope_id"]
        row = conn.execute("SELECT scope_type FROM scopes WHERE id = ?", (alias_scope_id,)).fetchone()
        if row is None:
            raise ApprovalError("别名作用域不存在：scope_id=" + str(alias_scope_id), code="not_found")
        decision = sp.check_alias(str(row[0]), alias_scope_id, int(target_obj["scope_id"]), global_id)
        if not decision.allowed:
            raise ApprovalError(decision.message, code=decision.code)
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?, ?)",
            (payload["alias"], int(target), alias_scope_id, payload["match_mode"], now, now),
        )
        return int(target), repo.touch_object(conn, int(target)), {}

    if action == "remove_alias":
        alias_row = conn.execute(
            "SELECT id, target_object_id FROM aliases WHERE id = ?", (payload["alias_id"],)
        ).fetchone()
        if alias_row is None:
            raise ApprovalError("别名不存在：alias_id=" + str(payload["alias_id"]), code="not_found")
        if int(alias_row[1]) != int(target):
            raise ApprovalError(
                "别名 " + str(payload["alias_id"]) + " 不属于对象 " + str(target),
                code="payload_action_mismatch",
            )
        conn.execute("DELETE FROM aliases WHERE id = ?", (payload["alias_id"],))
        return int(target), repo.touch_object(conn, int(target)), {}

    if action == "add_link":
        dst = payload["dst_object_id"]
        dst_obj = _load_object(conn, dst)
        if dst_obj is None:
            raise ApprovalError("目标对象不存在：object_id=" + str(dst), code="not_found")
        if dst == int(target):
            raise ApprovalError("Link 两端不能是同一个对象", code="schema_invalid")
        decision = sp.check_link(int(target_obj["scope_id"]), int(dst_obj["scope_id"]), global_id)
        if not decision.allowed:
            raise ApprovalError(decision.message, code=decision.code)
        conn.execute(
            "INSERT INTO links(src_object_id, relation, dst_object_id, note, created_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (int(target), payload["relation"], dst, payload["note"], utc_now_iso()),
        )
        return int(target), repo.touch_object(conn, int(target)), {}

    if action == "remove_link":
        link_row = conn.execute(
            "SELECT id, src_object_id FROM links WHERE id = ?", (payload["link_id"],)
        ).fetchone()
        if link_row is None:
            raise ApprovalError("关系不存在：link_id=" + str(payload["link_id"]), code="not_found")
        if int(link_row[1]) != int(target):
            raise ApprovalError(
                "关系 " + str(payload["link_id"]) + " 的源不是对象 " + str(target),
                code="payload_action_mismatch",
            )
        conn.execute("DELETE FROM links WHERE id = ?", (payload["link_id"],))
        return int(target), repo.touch_object(conn, int(target)), {}

    if action == "add_source":
        msg = conn.execute(
            "SELECT group_scope_id FROM messages WHERE msg_uid = ?", (payload["msg_uid"],)
        ).fetchone()
        if msg is None:
            raise ApprovalError("消息不存在：msg_uid=" + payload["msg_uid"], code="not_found")
        obj_scope_row = conn.execute(
            "SELECT scope_type FROM scopes WHERE id = ?", (int(target_obj["scope_id"]),)
        ).fetchone()
        decision = sp.check_source(
            str(obj_scope_row[0]) if obj_scope_row else "",
            int(target_obj["scope_id"]),
            int(msg[0]),
            False,
        )
        if not decision.allowed:
            raise ApprovalError(decision.message, code=decision.code)
        conn.execute(
            "INSERT INTO object_sources(object_id, msg_uid, source_role, created_at)"
            " VALUES(?, ?, ?, ?)",
            (int(target), payload["msg_uid"], payload["source_role"], utc_now_iso()),
        )
        return int(target), repo.touch_object(conn, int(target)), {}

    if action == "merge_chapters":
        target_chapter = payload["target_chapter_id"]
        target_row = conn.execute(
            "SELECT object_id, work_object_id, content, char_count, order_no FROM chapters WHERE object_id = ?",
            (target_chapter,),
        ).fetchone()
        if target_row is None:
            raise ApprovalError("目标章节不存在：" + str(target_chapter), code="not_found")
        if int(target_row[1]) != int(target):
            raise ApprovalError(
                "章节 " + str(target_chapter) + " 不属于作品 " + str(target),
                code="payload_action_mismatch",
            )
        pieces = [str(target_row[2] or "")]
        for chapter_id in payload["chapter_ids"]:
            row = conn.execute(
                "SELECT work_object_id, content FROM chapters WHERE object_id = ?", (chapter_id,)
            ).fetchone()
            if row is None:
                raise ApprovalError("章节不存在：" + str(chapter_id), code="not_found")
            if int(row[0]) != int(target):
                raise ApprovalError(
                    "章节 " + str(chapter_id) + " 不属于作品 " + str(target),
                    code="payload_action_mismatch",
                )
            pieces.append(str(row[1] or ""))
        merged = "\n\n".join(piece for piece in pieces if piece)
        current = _load_object(conn, target_chapter)
        repo.update_object(
            conn, int(target_chapter), int(current["version"]),
            {"content": merged, "char_count": len(merged)},
        )
        # 源章节归档（不物理删除，§9.6）
        for chapter_id in payload["chapter_ids"]:
            src = _load_object(conn, chapter_id)
            if src is not None and str(src["status"]) == "active":
                repo.archive_object(conn, int(chapter_id), int(src["version"]))
        # 作品的结构变了：作品自身也要 +1（版本是「这个对象变过」的凭据，不是章节的）
        work_version = repo.touch_object(conn, int(target))
        return int(target), int(work_version), {
            "merged_chapters": [int(x) for x in payload["chapter_ids"]],
            "target_chapter_id": int(target_chapter),
        }

    if action == "reorder_chapters":
        for chapter_id, order_no in payload["orders"]:
            row = conn.execute(
                "SELECT work_object_id FROM chapters WHERE object_id = ?", (chapter_id,)
            ).fetchone()
            if row is None:
                raise ApprovalError("章节不存在：" + str(chapter_id), code="not_found")
            if int(row[0]) != int(target):
                raise ApprovalError(
                    "章节 " + str(chapter_id) + " 不属于作品 " + str(target),
                    code="payload_action_mismatch",
                )
            current = _load_object(conn, chapter_id)
            repo.update_object(conn, int(chapter_id), int(current["version"]), {"order_no": order_no})
        work_version = repo.touch_object(conn, int(target))
        return int(target), int(work_version), {
            "orders": [[int(cid), float(no)] for cid, no in payload["orders"]],
        }

    raise ApprovalError("未知的 action_type：" + action, code="payload_action_mismatch")


# ──────────────────────────────────────────────────────────── scope 判定
def _scope_allowed(conn, allowed_scope_ids, scope_id) -> bool:
    """目标作用域是否在操作者的管理范围内。

    allowed_scope_ids=None 表示「本机管理员 = 全作用域」（只允许来自管理台的人工会话；
    Curator 不调用本模块）。测试里永远传显式集合，以证明这条判定真的在跑。
    """
    if allowed_scope_ids is None:
        return True
    try:
        return int(scope_id) in {int(x) for x in allowed_scope_ids}
    except (TypeError, ValueError):
        return False


# ──────────────────────────────────────────────────────────── 对外 API
def _approve_relation(conn, proposal, allowed_scope_ids, actor_type, actor_id, note):
    pid = proposal["id"]
    if actor_type not in ("owner", "admin"):
        return ApprovalResult(pid, "failed", "scope_denied", "关系变更须由管理员审核。")
    try:
        with repo.transaction(conn):
            if proposal["review_status"] != "pending" or _load_proposal(conn, pid) != proposal:
                raise ApprovalError("提案状态已变化，请重新核对。", code="not_pending")
            try:
                view = relation_changes._verify(conn, proposal, allowed_scope_ids)
            except relation_changes.RelationError as exc:
                if exc.status != 409:
                    return ApprovalResult(pid, "failed", exc.code, str(exc))
                if not _mark(conn, pid, "conflict", actor_type=actor_type, actor_id=actor_id, note=str(exc)):
                    raise ApprovalError("提案状态已变化。", code="not_pending")
                return ApprovalResult(pid, "conflict", exc.code, str(exc))
            result = relation_changes._apply_verified(conn, proposal, view, actor_type=actor_type, actor_id=actor_id)
            if not _mark(conn, pid, "approved", actor_type=actor_type, actor_id=actor_id, note=note):
                raise ApprovalError("提案状态已变化。", code="not_pending")
    except ApprovalError as exc:
        return ApprovalResult(pid, "failed", exc.code, str(exc))
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError):
        return ApprovalResult(pid, "failed", "schema_invalid", "关系提案信息不完整，请重新预览。")
    except Exception:
        return ApprovalResult(pid, "failed", "apply_failed", "关系变更未落地，请检查存储和审计状态。")
    return ApprovalResult(pid, "success", "", "关系已变更。", **result)


def approve(conn, proposal_id, *, allowed_scope_ids=None, actor_type="owner", actor_id="", note=""):
    """审批一条提案并落地；返回 ApprovalResult（不抛业务异常，全部走 outcome/code）。

    判定顺序严格按 §9.4：
      存在 → pending → 作用域 → 版本 → payload Schema → 一个事务里落地+审计+outbox+状态
    """
    if actor_type not in _ACTOR_TYPES:
        raise ValueError("非法 actor_type：" + repr(actor_type) + "；只允许 " + " / ".join(sorted(_ACTOR_TYPES)))

    proposal = _load_proposal(conn, proposal_id)
    if proposal is None:
        return ApprovalResult(int(proposal_id), "failed", "not_found", "提案不存在")
    if relation_changes.managed(proposal):
        return _approve_relation(conn, proposal, allowed_scope_ids, actor_type, actor_id, note)
    # 重组适配器自行处理重复批准幂等与已冲突状态；必须在通用 pending 判断前分发。
    if str(proposal["action_type"]) in reorganization.ACTIONS:
        reorg = reorganization.approve_proposal(
            conn, proposal, allowed_scope_ids=allowed_scope_ids,
            actor_type=actor_type, actor_id=actor_id, note=note,
        )
        return ApprovalResult(
            int(proposal_id), reorg.outcome, reorg.code, reorg.message,
            object_id=reorg.detail.get("object_id"),
            to_version=reorg.detail.get("to_version"), detail=dict(reorg.detail),
        )
    if str(proposal["review_status"]) != "pending":
        return ApprovalResult(
            int(proposal_id), "failed", "not_pending",
            "提案状态是 " + str(proposal["review_status"]) + "，只有 pending 可以被审批",
        )

    if str(proposal["action_type"]) in classification_registry.CLASSIFICATION_ACTIONS:
        classified = classification_registry.approve_proposal(
            conn, proposal, allowed_scope_ids=allowed_scope_ids,
            actor_type=actor_type, actor_id=actor_id, note=note,
        )
        return ApprovalResult(
            int(proposal_id), classified.outcome, classified.code, classified.message,
            object_id=None, to_version=classified.detail.get("version"), detail=dict(classified.detail),
        )

    if str(proposal["action_type"]) in field_templates.TEMPLATE_ACTIONS:
        templated = field_templates.approve_proposal(
            conn, proposal, allowed_scope_ids=allowed_scope_ids,
            actor_type=actor_type, actor_id=actor_id, note=note,
        )
        return ApprovalResult(
            int(proposal_id), templated.outcome, templated.code, templated.message,
            object_id=None, to_version=templated.detail.get("version"), detail=dict(templated.detail),
        )

    # record 模板升级：在通用 schema 校验前先按库内现状复核绑定与目标模板版本/权限，
    # 让“批准前模板又发新版/记录又变了”归类为 conflict，而不是普通 schema 失败。
    raw_payload = proposal.get("payload")
    if str(proposal["action_type"]) == "update_object" and isinstance(raw_payload, dict):
        raw_fields = raw_payload.get("fields")
        if isinstance(raw_fields, dict) and records_mod.UPGRADE_BINDING_KEY in raw_fields \
                and proposal.get("target_object_id") is not None:
            candidate_target = _load_object(conn, proposal.get("target_object_id"))
            if candidate_target is not None and str(candidate_target.get("object_type")) == "record":
                early = _precheck_record_upgrade(conn, proposal, int(proposal_id), allowed_scope_ids,
                                                 actor_type=actor_type, actor_id=actor_id)
                if early is not None:
                    return early

    try:
        payload = validate_payload(conn, proposal)
    except ApprovalError as exc:
        mapped = _UPGRADE_CONFLICT_RECORD_CODES.get(exc.code)
        if mapped:
            if not _mark(conn, proposal_id, "conflict", actor_type=actor_type, actor_id=actor_id, note=str(exc)[:400]):
                return ApprovalResult(int(proposal_id), "failed", "not_pending", "提案状态已变化，无法标记版本冲突")
            detail = dict(exc.detail or {})
            if "target_template_version" in detail:
                detail["expected_template_version"] = detail.get("target_template_version")
            if "current_head" in detail:
                detail["current_template_head"] = detail.pop("current_head")
            return ApprovalResult(int(proposal_id), "conflict", mapped, str(exc),
                                  object_id=int(proposal.get("target_object_id") or 0) or None, detail=detail)
        return ApprovalResult(int(proposal_id), "failed", exc.code, str(exc), detail=exc.detail)

    action = str(proposal["action_type"])
    target = proposal.get("target_object_id")

    # 作用域：create 看 payload 里的 scope，其余看目标对象的 scope。
    scope_id = payload.get("scope_id") if action == "create_object" else None
    if scope_id is None and target is not None:
        obj = _load_object(conn, target)
        if obj is None:
            return ApprovalResult(int(proposal_id), "failed", "not_found", "目标对象不存在：" + str(target))
        scope_id = int(obj["scope_id"])
    if scope_id is not None and not _scope_allowed(conn, allowed_scope_ids, scope_id):
        return ApprovalResult(
            int(proposal_id), "failed", "scope_denied",
            "目标作用域 " + str(scope_id) + " 不在当前管理范围内",
        )

    # 版本比对（§9.4-4/5）：不一致 → 标 conflict，业务对象一个字节都不写。
    managed_archive = archival.managed(proposal)
    guarded = managed_archive or draft_policy.guarded(proposal)
    if guarded and actor_type not in ("admin", "owner"):
        return ApprovalResult(int(proposal_id), "failed", "scope_denied", "手工整理提案须由管理员审核")
    if action in VERSIONED_ACTIONS or (guarded and action in {"add_source", "add_alias"}):
        obj = _load_object(conn, target)
        if obj is None:
            return ApprovalResult(int(proposal_id), "failed", "not_found", "目标对象不存在：" + str(target))
        base_version = proposal.get("base_version")
        if base_version is None or int(base_version) != int(obj["version"]):
            _mark(conn, proposal_id, "conflict", actor_type=actor_type, actor_id=actor_id,
                  note="base_version=" + str(base_version) + " 与当前 version=" + str(obj["version"]) + " 不一致")
            return ApprovalResult(
                int(proposal_id), "conflict", "version_conflict",
                "版本冲突：提案基于 v" + str(base_version) + "，当前是 v" + str(obj["version"]),
                object_id=int(target),
                detail={"base_version": base_version, "current_version": int(obj["version"])},
            )

    before = _snapshot(conn, target) if target is not None else {}
    upgrade_detail = None
    try:
        with repo.transaction(conn):
            if guarded:
                # 批准与原证据写入在同一写锁内完成。再次取数，防止检查与写入之间被改动。
                if _load_proposal(conn, proposal_id) != proposal:
                    raise ApprovalError("提案已发生变化，请刷新后再试", code="not_pending")
                checked = (
                    archival.verify(conn, proposal) if managed_archive
                    else draft_policy.verify_approval(conn, proposal)
                )
                if target is not None:
                    before = _snapshot(conn, target)
            # record 模板升级：在同一写事务里重查 pending 与实时管理归属/活动授权；
            # 不能只依赖事务外的预检。失败抛 ApprovalError 整体回滚，不写对象或审计。
            upgrade_payload = None
            if action == "update_object" and isinstance(payload.get("fields"), dict):
                upgrade_payload = payload["fields"].get(records_mod.UPGRADE_BINDING_KEY)
            if upgrade_payload is not None:
                fresh_upgrade = _load_proposal(conn, proposal_id)
                if (fresh_upgrade is None or str(fresh_upgrade.get("review_status")) != "pending"
                        or str(fresh_upgrade.get("action_type")) != "update_object"
                        or fresh_upgrade.get("payload") != payload):
                    raise ApprovalError("提案在审批过程中被其他事务改动（并发审批）", code="not_pending")
                try:
                    own_now = records_mod.upgrade_ownership(conn, int(target))
                    records_mod._require_management_binding(conn, own_now["account_scope_id"], own_now["group_scope_id"])
                except records_mod.RecordError as exc:
                    raise ApprovalError(str(exc), code="scope_denied") from exc
                if (not _scope_allowed(conn, allowed_scope_ids, own_now["account_scope_id"])
                        or not _scope_allowed(conn, allowed_scope_ids, own_now["group_scope_id"])
                        or not _scope_allowed(conn, allowed_scope_ids, own_now["object_scope_id"])
                        or int(own_now["group_scope_id"]) != int(own_now["object_scope_id"])):
                    raise ApprovalError("升级需要同时具备目标账号与目标群的管理范围", code="scope_denied")
            object_id, to_version, extra = _apply(conn, proposal, payload)
            if isinstance(extra, dict) and isinstance(extra.get("record_upgrade"), dict):
                upgrade_detail = dict(extra["record_upgrade"])
            if guarded and not managed_archive:
                extra["supporting_sources"] = draft_policy.attach_sources(conn, checked, object_id, utc_now_iso())
                if action == "add_alias":
                    extra.update(checked["after"])
                diff = proposal["diff"]
                if "trial" in diff:
                    extra["trial_digest"] = draft_policy.digest([diff.get("queries"), diff["trial"]])
            after = _snapshot(conn, object_id)
            if extra:
                after["changes"] = extra
            audit_id = audit_mod.append(
                conn,
                target_object_id=int(object_id),
                action=action,
                to_version=int(to_version),
                actor_type=actor_type,
                proposal_id=int(proposal_id),
                actor_id=str(actor_id or actor_type),
                from_version=(int(before.get("version")) if before.get("version") else None),
                before=before,
                after=after,
            )
            if not _mark(conn, proposal_id, "approved", actor_type=actor_type,
                         actor_id=actor_id, note=note):
                # 提交前发现提案已被别的事务改过状态：整段回滚，不留下无主审计。
                raise ApprovalError(
                    "提案在审批过程中被其他事务改动（并发审批）",
                    code="not_pending",
                )
    except repo.VersionConflict as exc:
        _mark(conn, proposal_id, "conflict", actor_type=actor_type, actor_id=actor_id,
              note="乐观锁冲突：" + str(exc)[:200])
        return ApprovalResult(int(proposal_id), "conflict", "version_conflict", str(exc),
                              object_id=int(target) if target else None)
    except records_mod.RecordError as exc:
        mapped = _UPGRADE_CONFLICT_RECORD_CODES.get(exc.code)
        if mapped:
            if not _mark(conn, proposal_id, "conflict", actor_type=actor_type, actor_id=actor_id, note=str(exc)[:400]):
                return ApprovalResult(int(proposal_id), "failed", "not_pending", "提案状态已变化，无法标记版本冲突")
            return ApprovalResult(int(proposal_id), "conflict", mapped, str(exc),
                                  object_id=int(target) if target else None,
                                  detail=_upgrade_conflict_detail(exc))
        return ApprovalResult(int(proposal_id), "failed", exc.code, str(exc), detail=exc.detail)
    except ApprovalError as exc:
        return ApprovalResult(int(proposal_id), "failed", exc.code, str(exc), detail=exc.detail)
    except (repo.RepositoryError, ValueError) as exc:
        code = getattr(exc, "code", "apply_failed")
        return ApprovalResult(int(proposal_id), "failed", str(code), str(exc))
    except Exception as exc:                       # 审计/JSON 之类的意外，一律 failed 且已回滚
        return ApprovalResult(int(proposal_id), "failed", "apply_failed",
                              type(exc).__name__ + ": " + str(exc))

    return ApprovalResult(
        int(proposal_id), "success", "", "已落地",
        object_id=int(object_id), to_version=int(to_version), audit_id=int(audit_id),
        detail=(({"record_upgrade": upgrade_detail}) if upgrade_detail is not None else {}),
    )


def reject(conn, proposal_id, *, actor_type="owner", actor_id="", note=""):
    """拒绝一条提案：只改状态，不动业务对象、不写 audit（理由进 review_note）。"""
    proposal = _load_proposal(conn, proposal_id)
    if proposal is None:
        return ApprovalResult(int(proposal_id), "failed", "not_found", "提案不存在")
    if str(proposal["review_status"]) != "pending":
        return ApprovalResult(
            int(proposal_id), "failed", "not_pending",
            "提案状态是 " + str(proposal["review_status"]),
        )
    if draft_policy.guarded(proposal) and actor_type not in ("admin", "owner"):
        return ApprovalResult(int(proposal_id), "failed", "scope_denied", "手工整理提案须由管理员审核")
    if not _mark(conn, proposal_id, "rejected", actor_type=actor_type, actor_id=actor_id, note=note):
        return ApprovalResult(int(proposal_id), "failed", "not_pending", "并发拒绝：状态已被改动")
    if str(proposal["action_type"]) in reorganization.ACTIONS:
        try:
            conn.execute("UPDATE reorg_changesets SET status='rejected', updated_at=? WHERE proposal_id=? AND status='pending'",
                         (utc_now_iso(), int(proposal_id)))
        except Exception:
            # 旧 schema 或异常关联表不改变提案拒绝结果；完整迁移下该更新与状态同事务。
            pass
    return ApprovalResult(int(proposal_id), "rejected", "", "已拒绝")


def approve_many(conn, proposal_ids: Iterable[int], *, allowed_scope_ids=None,
                 actor_type="owner", actor_id="", note=""):
    """批量审批：**每条独立事务**（§9.4-8），顺序与入参一致，一条失败不影响其他条。"""
    out: list[ApprovalResult] = []
    for proposal_id in proposal_ids:
        try:
            out.append(
                approve(
                    conn, int(proposal_id),
                    allowed_scope_ids=allowed_scope_ids,
                    actor_type=actor_type, actor_id=actor_id, note=note,
                )
            )
        except Exception as exc:                   # 单条炸掉不能拖垮整批
            out.append(
                ApprovalResult(int(proposal_id), "failed", "apply_failed",
                               type(exc).__name__ + ": " + str(exc))
            )
    return out


__all__ = [
    "ApprovalError",
    "ApprovalResult",
    "FORBIDDEN_FIELD_KEYS",
    "LINK_RELATIONS",
    "MATCH_MODES",
    "SOURCE_ROLES",
    "VERSIONED_ACTIONS",
    "approve",
    "approve_many",
    "reject",
    "validate_payload",
]
