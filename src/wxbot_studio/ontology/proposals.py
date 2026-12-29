"""ontology.proposals · 提案写入层（治理链路第 ② 段）。

状态：W7 实现（docs/contracts/governance.md §2；母文档 §9.4；ADR-003）。

职责：
- create：服务端算 diff、服务端截 excerpt、幂等去重、payload 形状校验，
  只写 proposals + proposal_evidence 两张表
- get / list_pending / evidence_of：给审批层（③）与管理台收件箱读回提案

不做：
- **不写 objects / 子表 / outbox_events / audit_logs**（ADR-003 红线：AI 不直写正式对象）；
  本模块对 objects 只有 SELECT，从不 INSERT / UPDATE / DELETE
- 不做审批、不做回滚（那属 ontology.approval 与 §9.5 的补偿操作）
- 不连网络、不调模型、不读文件；唯一外部状态是注入的连接

行为约定：
- 提案创建在**一个事务**里写 proposals + 全部 proposal_evidence：任一条证据不合格整条拒收，
  不留「有提案、证据缺一半」的残行
- 幂等：同一 idempotency_key 重复调用返回既有行且 created=False，不报错、不新增行
- diff_json 与 excerpt 都由服务端算：模型/调用方传进来的 diff / excerpt 一律忽略

契约：docs/contracts/governance.md §2（行级不变量、payload 形状、证据、错误码）
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from ..storage.schema_world import utc_now_iso
from . import repo

#: proposals.action_type 的 18 个合法值（与 world v9 DDL CHECK 逐字一致）。
ACTION_TYPES = (
    "create_object",
    "update_object",
    "archive_object",
    "add_alias",
    "remove_alias",
    "add_link",
    "remove_link",
    "add_source",
    "merge_chapters",
    "reorder_chapters",
    "publish_classification",
    "retire_classification",
    "merge_classification",
    "split_classification",
    "publish_field_template",
    "retire_field_template",
    "apply_reorganization",
    "revert_reorganization",
)

#: 分类提案走独立注册表/发布事务，不由通用 create() 接受。
CLASSIFICATION_ACTION_TYPES = frozenset({
    "publish_classification", "retire_classification",
    "merge_classification", "split_classification",
})

#: 字段模板提案走受审模板注册表，不由通用 create() 接受。
FIELD_TEMPLATE_ACTION_TYPES = frozenset({"publish_field_template", "retire_field_template"})
REORGANIZATION_ACTION_TYPES = frozenset({"apply_reorganization", "revert_reorganization"})

#: §13.3 允许 Curator 主动提出的 7 种 action_type。
#: 其余 4 种（remove_alias / remove_link / reorder_chapters / merge_chapters 之外的删除类）
#: 属管理台人工操作；Curator 侧由 tools_propose 只暴露 7 个提案工具来保证。
CURATOR_ACTION_TYPES = frozenset({
    "create_object",
    "update_object",
    "archive_object",
    "add_alias",
    "add_link",
    "add_source",
    "merge_chapters",
})

#: 单条提案最多携带的证据条数；超出截断并写 diff_json["notice"]（§2.3）。
MAX_EVIDENCE = 8
#: excerpt 从 messages.content 截取的字符上限（服务端截，不接受模型提供）。
EXCERPT_MAX_CHARS = 200
#: rationale 截断长度（§2.1）。
RATIONALE_MAX_CHARS = 2000
#: idempotency_key 长度上限（§2.1）。
IDEMPOTENCY_MAX_CHARS = 200
#: 新建提案的固定初始状态；② 段不允许写别的状态。
PENDING = "pending"
#: proposal_evidence.evidence_role 的固定取值（§2.3 只要求「证据」这一种角色）。
DEFAULT_EVIDENCE_ROLE = "support"

#: add_source 的 source_role：**与 object_sources.source_role 的 DDL CHECK 完全同一套词表**。
#: 早先一版曾想用 primary/supporting/mention（动作语义），但那样提案侧与落地侧各有一套词表、
#: 审批层要再翻译一次，翻译表一漏就是脏数据。Lead 裁决：全链路只认 DDL 这五个值。
SOURCE_ROLES = ("chapter_part", "origin", "evidence", "episode_msg", "member_evidence")
#: links.relation 的 5 个合法值（与 DDL CHECK 一致）。
LINK_RELATIONS = ("appears_in", "related_to", "origin_of", "belongs_to", "mentions")

#: 模型不得写进 payload.fields 的越权列：出现即 schema_invalid（§2.2，防越权）。
FORBIDDEN_FIELDS = frozenset({"version", "id", "status", "created_at", "scope_type"})


class ProposalError(Exception):
    """提案层拒绝。

    code 是稳定字符串（§2.4 的 4 个之一：schema_invalid / not_found /
    evidence_missing / action_not_allowed），可直接写进 Trace 与提案审阅页面；
    detail 只放可机器读的上下文（哪个字段、哪个 id），不放整段正文。
    """

    def __init__(self, message="", *, code="schema_invalid", detail=None):
        self.code = code
        self.message = message or code
        self.detail = dict(detail or {})
        super().__init__(self.code + ": " + self.message)


@dataclass(frozen=True)
class ProposalResult:
    """一次 create 的结果。

    id：提案 id（既有或新建）；created=False 表示幂等命中、本次没有新写行；
    review_status：该提案此刻的状态（新建一律 pending）。

    返回 dataclass 而不是 dict：调用方拿错键会立刻 AttributeError，而不是静默 None。
    """

    id: int
    created: bool
    review_status: str


# ---------------------------------------------------------------- 参数归一


def _is_int(value) -> bool:
    """真正的整数（排除 bool：True 在 Python 里会被当成 1）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _as_int(value):
    """宽松转 int：整数原样返回；整值浮点/纯数字字符串转 int；其余返回 None。"""
    if _is_int(value):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    return None


def _positive_int(value, what):
    """把正整数参数归一；不合规抛 schema_invalid（detail 指出是哪一项、原值）。"""
    number = _as_int(value)
    if number is None or number < 1:
        raise ProposalError(
            what + " 必须是 >= 1 的整数，实际 " + repr(value),
            code="schema_invalid",
            detail={"field": what, "value": value},
        )
    return number


def _dumps(value, what):
    """把 dict/list 序列化成 JSON 文本；不可序列化 → schema_invalid（写库前就拒绝）。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ProposalError(
            what + " 里含不可 JSON 序列化的值：" + str(exc),
            code="schema_invalid",
            detail={"field": what},
        ) from exc


def _loads(text, default):
    """反序列化：坏 JSON 不抛异常（历史行只影响展示），返回 default。"""
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _require_dict(value, what):
    """要求 dict；None 当空 dict 处理（仅 archive_object 的 payload 合法为空）。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProposalError(
            what + " 必须是对象（dict），实际 " + type(value).__name__,
            code="schema_invalid",
            detail={"field": what},
        )
    return dict(value)


def _require_keys(payload, required, optional, what):
    """形状校验：缺必填 → schema_invalid；多出任何键 → schema_invalid（不接受模型自创字段）。"""
    missing = [name for name in required if name not in payload]
    if missing:
        raise ProposalError(
            what + " 缺少必填键：" + ", ".join(missing),
            code="schema_invalid",
            detail={"missing": missing, "payload_keys": sorted(payload)},
        )
    unknown = sorted(set(payload) - set(required) - set(optional))
    if unknown:
        raise ProposalError(
            what + " 不接受这些键：" + ", ".join(unknown),
            code="schema_invalid",
            detail={"unknown": unknown, "allowed": sorted(set(required) | set(optional))},
        )


# ---------------------------------------------------------------- 对象读取（只读）


def _load_object(conn, object_id):
    """读 objects 行（只读、不做作用域判定）；不存在返回 None。

    提案层没有 ScopePolicy 的输入（create 的签名里没有 scope_set），因此这里只做
    「对象是否存在」这一层；作用域越权由调用方（curator/tools_propose）与审批层（③）判定。
    """
    oid = _as_int(object_id)
    if oid is None:
        return None
    row = conn.execute(
        "SELECT id, object_type, scope_id, status, version FROM objects WHERE id = ?",
        (oid,),
    ).fetchone()
    return None if row is None else dict(row)


def _load_merged_object(conn, object_id, what):
    """读 objects+子表合并行（diff 需要旧值）；不存在 → not_found（§2.2 update_object）。

    走 repo.get_object 且 allow_archived=True：提案阶段允许对「已归档但待改」的对象出提案，
    归档状态是否可改由审批层（③）决定；无法读取（作用域/状态拒绝）同样按 not_found 处理。
    """
    oid = _as_int(object_id)
    if oid is None:
        raise ProposalError(
            what + " 必须是对象 id，实际 " + repr(object_id),
            code="not_found",
            detail={"object_id": None if object_id is None else str(object_id)},
        )
    try:
        merged = repo.get_object(conn, oid, allow_archived=True)
    except repo.RepositoryError as exc:
        raise ProposalError(
            what + " 读不到：object_id=" + str(oid) + "（" + exc.code + "）",
            code="not_found",
            detail={"object_id": oid, "reason": exc.code},
        ) from exc
    if merged is None:
        raise ProposalError(
            what + " 不存在：object_id=" + str(oid),
            code="not_found",
            detail={"object_id": oid},
        )
    return merged


def _chapter_rows(conn, chapter_ids):
    """按 id 批量读 chapters 子表（参数化 IN）；只返回查到的行，由调用方判缺失。"""
    if not chapter_ids:
        return {}
    placeholders = ", ".join(["?"] * len(chapter_ids))
    rows = conn.execute(
        "SELECT object_id, work_object_id, order_no, title FROM chapters"
        " WHERE object_id IN (" + placeholders + ")",
        tuple(chapter_ids),
    ).fetchall()
    return {int(row["object_id"]): dict(row) for row in rows}


# ---------------------------------------------------------------- payload 形状


def _check_no_forbidden_fields(fields, what):
    """防越权：fields 里出现 version / id / status / created_at / scope_type 一律拒收。"""
    hits = sorted(set(fields) & FORBIDDEN_FIELDS)
    if hits:
        raise ProposalError(
            what + " 不允许出现这些越权列：" + ", ".join(hits),
            code="schema_invalid",
            detail={"forbidden_fields": hits},
        )


def _check_fields(fields, object_type, *, for_update):
    """按 repo._field_spec(object_type) 的白名单校验字段名（§2.2）。

    create_object：白名单内的必填列必须齐全；
    update_object：字段必须在「可更新列」内且至少一个（空更新等于没提案）。
    """
    try:
        spec = repo._field_spec(object_type)
    except ValueError as exc:
        raise ProposalError(
            "未知的 object_type：" + repr(object_type),
            code="schema_invalid",
            detail={"object_type": object_type},
        ) from exc

    if for_update:
        allowed = repo._updatable(object_type)
    else:
        allowed = set(spec["required"]) | set(spec["optional"])
    unknown = sorted(name for name in fields if name not in allowed)
    if unknown:
        raise ProposalError(
            object_type + " 不接受这些字段：" + ", ".join(unknown),
            code="schema_invalid",
            detail={"object_type": object_type, "unknown_fields": unknown},
        )
    if for_update:
        if not fields:
            raise ProposalError(
                "update_object 的 fields 不能为空",
                code="schema_invalid",
                detail={"action_type": "update_object"},
            )
        return
    missing = [name for name in spec["required"] if name not in fields]
    if missing:
        raise ProposalError(
            object_type + " 缺少必填字段：" + ", ".join(missing),
            code="schema_invalid",
            detail={"object_type": object_type, "missing_fields": missing},
        )


def _normalize_create_object(conn, payload):
    """create_object：{"object_type": str, "scope_id": int, "fields": {...}}。"""
    payload = _require_dict(payload, "create_object 的 payload")
    _require_keys(payload, ("object_type", "scope_id", "fields"), (), "create_object 的 payload")
    object_type = payload["object_type"]
    if object_type not in repo.OBJECT_TYPES:
        raise ProposalError(
            "create_object 的 object_type 只允许 " + " / ".join(repo.OBJECT_TYPES)
            + "，实际 " + repr(object_type),
            code="schema_invalid",
            detail={"object_type": object_type},
        )
    scope_id = _positive_int(payload["scope_id"], "create_object 的 scope_id")
    row = conn.execute("SELECT id FROM scopes WHERE id = ?", (scope_id,)).fetchone()
    if row is None:
        raise ProposalError(
            "create_object 的目标作用域不存在：scope_id=" + str(scope_id),
            code="not_found",
            detail={"scope_id": scope_id},
        )
    fields = _require_dict(payload["fields"], "create_object 的 fields")
    _check_no_forbidden_fields(fields, "create_object 的 fields")
    if object_type == "record":
        from . import records as records_mod
        try:
            fields = records_mod.normalize_create_fields(conn, scope_id, fields)
        except records_mod.RecordError as exc:
            raise ProposalError(str(exc), code=exc.code, detail=exc.detail) from exc
    else:
        _check_fields(fields, object_type, for_update=False)
    return {"object_type": object_type, "scope_id": scope_id, "fields": fields}


def _normalize_update_object(conn, payload, target_obj, *, allow_record_upgrade=False):
    """update_object：{"fields": {...}}；白名单按目标对象的类型取。"""
    payload = _require_dict(payload, "update_object 的 payload")
    _require_keys(payload, ("fields",), (), "update_object 的 payload")
    fields = _require_dict(payload["fields"], "update_object 的 fields")
    if not fields:
        raise ProposalError(
            "update_object 的 fields 不能为空",
            code="schema_invalid",
            detail={"action_type": "update_object"},
        )
    _check_no_forbidden_fields(fields, "update_object 的 fields")
    if str(target_obj["object_type"]) == "record":
        from . import records as records_mod
        try:
            # 普通提案路径默认拒绝 record_upgrade 绑定；只有 records.submit_upgrade 在核对预览
            # 校验和/来源后显式开启 allow_record_upgrade，审批时仍会再次重验。
            fields = records_mod.normalize_update_fields(
                conn, int(target_obj["id"]), fields, allow_upgrade=allow_record_upgrade)
        except records_mod.RecordError as exc:
            raise ProposalError(str(exc), code=exc.code, detail=exc.detail) from exc
    else:
        _check_fields(fields, str(target_obj["object_type"]), for_update=True)
    return {"fields": fields}


def _normalize_archive_object(payload):
    """archive_object：payload 必须是空对象（要归档什么由 target_object_id 决定）。"""
    payload = _require_dict(payload, "archive_object 的 payload")
    if payload:
        raise ProposalError(
            "archive_object 的 payload 必须为空对象，实际键：" + ", ".join(sorted(payload)),
            code="schema_invalid",
            detail={"payload_keys": sorted(payload)},
        )
    return {}


def _normalize_add_alias(conn, payload):
    """add_alias：{"alias": str, "scope_id": int}。"""
    payload = _require_dict(payload, "add_alias 的 payload")
    _require_keys(payload, ("alias", "scope_id"), (), "add_alias 的 payload")
    alias = payload["alias"]
    if not isinstance(alias, str) or not alias.strip():
        raise ProposalError(
            "add_alias 的 alias 必须是非空字符串，实际 " + repr(alias),
            code="schema_invalid",
            detail={"field": "alias"},
        )
    scope_id = _positive_int(payload["scope_id"], "add_alias 的 scope_id")
    row = conn.execute("SELECT id FROM scopes WHERE id = ?", (scope_id,)).fetchone()
    if row is None:
        raise ProposalError(
            "add_alias 的作用域不存在：scope_id=" + str(scope_id),
            code="not_found",
            detail={"scope_id": scope_id},
        )
    return {"alias": alias.strip(), "scope_id": scope_id}


def _normalize_remove_alias(conn, payload):
    """remove_alias：{"alias_id": int}；别名行必须存在（否则审批时无行可删）。"""
    payload = _require_dict(payload, "remove_alias 的 payload")
    _require_keys(payload, ("alias_id",), (), "remove_alias 的 payload")
    alias_id = _positive_int(payload["alias_id"], "remove_alias 的 alias_id")
    row = conn.execute(
        "SELECT id, alias, target_object_id, scope_id FROM aliases WHERE id = ?",
        (alias_id,),
    ).fetchone()
    if row is None:
        raise ProposalError(
            "remove_alias 指向的别名不存在：alias_id=" + str(alias_id),
            code="not_found",
            detail={"alias_id": alias_id},
        )
    return {"alias_id": alias_id, "alias_row": dict(row)}


def _normalize_add_link(conn, payload, target_id):
    """add_link：{"dst_object_id": int, "relation": str}；两端都必须是存在的对象且不能自指。"""
    payload = _require_dict(payload, "add_link 的 payload")
    _require_keys(payload, ("dst_object_id", "relation"), (), "add_link 的 payload")
    dst_id = _positive_int(payload["dst_object_id"], "add_link 的 dst_object_id")
    relation = payload["relation"]
    if relation not in LINK_RELATIONS:
        raise ProposalError(
            "add_link 的 relation 只允许 " + " / ".join(LINK_RELATIONS)
            + "，实际 " + repr(relation),
            code="schema_invalid",
            detail={"relation": relation if isinstance(relation, str) else None},
        )
    if dst_id == target_id:
        raise ProposalError(
            "add_link 不允许自指（dst_object_id 与 target_object_id 相同）",
            code="schema_invalid",
            detail={"src_object_id": target_id, "dst_object_id": dst_id},
        )
    if _load_object(conn, dst_id) is None:
        raise ProposalError(
            "add_link 的目标对象不存在：dst_object_id=" + str(dst_id),
            code="not_found",
            detail={"dst_object_id": dst_id},
        )
    return {"dst_object_id": dst_id, "relation": relation}


def _normalize_remove_link(conn, payload):
    """remove_link：{"link_id": int}；关系行必须存在。"""
    payload = _require_dict(payload, "remove_link 的 payload")
    _require_keys(payload, ("link_id",), (), "remove_link 的 payload")
    link_id = _positive_int(payload["link_id"], "remove_link 的 link_id")
    row = conn.execute(
        "SELECT id, src_object_id, relation, dst_object_id FROM links WHERE id = ?",
        (link_id,),
    ).fetchone()
    if row is None:
        raise ProposalError(
            "remove_link 指向的关系不存在：link_id=" + str(link_id),
            code="not_found",
            detail={"link_id": link_id},
        )
    return {"link_id": link_id, "link_row": dict(row)}


def _normalize_add_source(payload):
    """add_source：{"msg_uid": str, "source_role": chapter_part|origin|evidence|episode_msg|member_evidence}。"""
    payload = _require_dict(payload, "add_source 的 payload")
    _require_keys(payload, ("msg_uid", "source_role"), (), "add_source 的 payload")
    msg_uid = payload["msg_uid"]
    if not isinstance(msg_uid, str) or not msg_uid.strip():
        raise ProposalError(
            "add_source 的 msg_uid 必须是非空字符串，实际 " + repr(msg_uid),
            code="schema_invalid",
            detail={"field": "msg_uid"},
        )
    role = payload["source_role"]
    if role not in SOURCE_ROLES:
        raise ProposalError(
            "add_source 的 source_role 只允许 " + " / ".join(SOURCE_ROLES)
            + "，实际 " + repr(role),
            code="schema_invalid",
            detail={"source_role": role if isinstance(role, str) else None},
        )
    return {"msg_uid": msg_uid.strip(), "source_role": role}


def _normalize_merge_chapters(conn, payload):
    """merge_chapters：{"chapter_ids": [int, ...], "target_chapter_id": int}。

    额外两条服务端约束（契约没写、但不允许的提案不该落库）：
    - 所有章节必须存在且都属于同一个 Work（跨作品合并没有语义）；
    - chapter_ids 至少两条、去重后仍至少两条（一条不构成合并）。
    """
    payload = _require_dict(payload, "merge_chapters 的 payload")
    _require_keys(payload, ("chapter_ids", "target_chapter_id"), (), "merge_chapters 的 payload")
    raw_ids = payload["chapter_ids"]
    if not isinstance(raw_ids, (list, tuple)):
        raise ProposalError(
            "merge_chapters 的 chapter_ids 必须是数组，实际 " + type(raw_ids).__name__,
            code="schema_invalid",
            detail={"field": "chapter_ids"},
        )
    chapter_ids = []
    for value in raw_ids:
        cid = _positive_int(value, "merge_chapters 的 chapter_ids 元素")
        if cid not in chapter_ids:
            chapter_ids.append(cid)
    if len(chapter_ids) < 2:
        raise ProposalError(
            "merge_chapters 至少需要两个不同的 chapter_id（去重后 " + str(len(chapter_ids)) + " 个）",
            code="schema_invalid",
            detail={"chapter_ids": chapter_ids},
        )
    target_id = _positive_int(payload["target_chapter_id"], "merge_chapters 的 target_chapter_id")
    fetch_ids = list(chapter_ids) + ([] if target_id in chapter_ids else [target_id])
    rows = _chapter_rows(conn, fetch_ids)
    missing = [cid for cid in chapter_ids if cid not in rows]
    if missing:
        raise ProposalError(
            "merge_chapters 指向的章节不存在（或不是 chapter）：" + ", ".join(str(x) for x in missing),
            code="not_found",
            detail={"missing_chapter_ids": missing},
        )
    if target_id not in rows:
        target_obj = _load_object(conn, target_id)
        if target_obj is None:
            raise ProposalError(
                "merge_chapters 的目标章节不存在：target_chapter_id=" + str(target_id),
                code="not_found",
                detail={"target_chapter_id": target_id},
            )
        raise ProposalError(
            "merge_chapters 的目标必须是 chapter 对象：target_chapter_id=" + str(target_id)
            + " 是 " + str(target_obj["object_type"]),
            code="schema_invalid",
            detail={"target_chapter_id": target_id, "object_type": str(target_obj["object_type"])},
        )
    rows = {cid: rows[cid] for cid in chapter_ids}
    works = {int(row["work_object_id"]) for row in rows.values()}
    if len(works) > 1:
        raise ProposalError(
            "merge_chapters 的章节不属于同一部作品：work_object_id=" + ", ".join(str(x) for x in sorted(works)),
            code="schema_invalid",
            detail={"work_object_ids": sorted(works)},
        )
    return {"chapter_ids": chapter_ids, "target_chapter_id": target_id, "chapter_rows": rows}


def _normalize_reorder_chapters(conn, payload):
    """reorder_chapters：{"orders": [[chapter_id, order_no], ...]}。"""
    payload = _require_dict(payload, "reorder_chapters 的 payload")
    _require_keys(payload, ("orders",), (), "reorder_chapters 的 payload")
    raw_orders = payload["orders"]
    if not isinstance(raw_orders, (list, tuple)) or not raw_orders:
        raise ProposalError(
            "reorder_chapters 的 orders 必须是非空数组",
            code="schema_invalid",
            detail={"field": "orders"},
        )
    orders = []
    for item in raw_orders:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ProposalError(
                "reorder_chapters 的每个元素必须是 [chapter_id, order_no]，实际 " + repr(item),
                code="schema_invalid",
                detail={"field": "orders"},
            )
        cid = _positive_int(item[0], "reorder_chapters 的 chapter_id")
        order_no = item[1]
        if not (_is_int(order_no) or isinstance(order_no, float)) or isinstance(order_no, bool):
            raise ProposalError(
                "reorder_chapters 的 order_no 必须是数字，实际 " + repr(order_no),
                code="schema_invalid",
                detail={"field": "order_no", "chapter_id": cid},
            )
        orders.append((cid, order_no))
    rows = _chapter_rows(conn, [cid for cid, _ in orders])
    missing = [cid for cid, _ in orders if cid not in rows]
    if missing:
        raise ProposalError(
            "reorder_chapters 指向的章节不存在（或不是 chapter）：" + ", ".join(str(x) for x in missing),
            code="not_found",
            detail={"missing_chapter_ids": missing},
        )
    return {"orders": orders, "chapter_rows": rows}


def _normalize_payload(conn, action_type, payload, target_obj, *, allow_record_upgrade=False):
    """按 §2.2 的表格校验并归一 payload_json；形状不对一律 schema_invalid。"""
    if action_type == "create_object":
        return _normalize_create_object(conn, payload)
    if action_type == "update_object":
        return _normalize_update_object(conn, payload, target_obj, allow_record_upgrade=allow_record_upgrade)
    if action_type == "archive_object":
        return _normalize_archive_object(payload)
    if action_type == "add_alias":
        return _normalize_add_alias(conn, payload)
    if action_type == "remove_alias":
        return _normalize_remove_alias(conn, payload)
    if action_type == "add_link":
        return _normalize_add_link(conn, payload, int(target_obj["id"]))
    if action_type == "remove_link":
        return _normalize_remove_link(conn, payload)
    if action_type == "add_source":
        return _normalize_add_source(payload)
    if action_type == "merge_chapters":
        return _normalize_merge_chapters(conn, payload)
    if action_type == "reorder_chapters":
        return _normalize_reorder_chapters(conn, payload)
    # ACTION_TYPES 已覆盖全部值，走到这里说明常量与分支不同步
    raise ProposalError(
        "未实现的 action_type：" + repr(action_type),
        code="schema_invalid",
        detail={"action_type": action_type},
    )


# ---------------------------------------------------------------- diff（服务端算）


#: 归一过程中为算 diff 临时塞进 payload 的内部键：落库前必须去掉，payload_json 只留契约形状。
_HIDDEN_PAYLOAD_KEYS = ("alias_row", "link_row", "chapter_rows")


def _public_payload(normalized):
    """payload_json 的落库形状：去掉内部辅助键，只留 §2.2 表格里的样子。"""
    return {key: value for key, value in normalized.items() if key not in _HIDDEN_PAYLOAD_KEYS}


def _build_diff(action_type, payload, target_obj, base_version):
    """按 action_type 生成 diff_json 的骨架 {"action","target","changes"}。

    - create_object：changes 是「将要创建的字段」（from 一律 None）
    - update_object：changes 是 fields 的键与旧值对比（旧值读一次对象）
    - 其余：changes 描述将要落地的关系/来源/顺序变化，同样带旧值
    """
    if action_type == "create_object":
        changes = [
            {"field": name, "from": None, "to": payload["fields"][name]}
            for name in sorted(payload["fields"])
        ]
        return {
            "action": action_type,
            "target": None,
            "object_type": payload["object_type"],
            "scope_id": payload["scope_id"],
            "changes": changes,
        }

    target_id = int(target_obj["id"])
    if action_type == "update_object":
        changes = [
            {"field": name, "from": target_obj.get(name), "to": payload["fields"][name]}
            for name in sorted(payload["fields"])
        ]
    elif action_type == "archive_object":
        changes = [{"field": "status", "from": str(target_obj["status"]), "to": "archived"}]
    elif action_type == "add_alias":
        changes = [
            {"field": "alias", "from": None, "to": payload["alias"]},
            {"field": "alias_scope_id", "from": None, "to": payload["scope_id"]},
        ]
    elif action_type == "remove_alias":
        row = payload["alias_row"]
        changes = [
            {"field": "alias", "from": row["alias"], "to": None},
            {"field": "alias_target_object_id", "from": int(row["target_object_id"]), "to": None},
        ]
    elif action_type == "add_link":
        changes = [{
            "field": "link",
            "from": None,
            "to": {
                "src_object_id": target_id,
                "dst_object_id": payload["dst_object_id"],
                "relation": payload["relation"],
            },
        }]
    elif action_type == "remove_link":
        row = payload["link_row"]
        changes = [{
            "field": "link",
            "from": {
                "src_object_id": int(row["src_object_id"]),
                "dst_object_id": int(row["dst_object_id"]),
                "relation": row["relation"],
            },
            "to": None,
        }]
    elif action_type == "add_source":
        changes = [{
            "field": "source",
            "from": None,
            "to": {"msg_uid": payload["msg_uid"], "source_role": payload["source_role"]},
        }]
    elif action_type == "merge_chapters":
        target_chapter = payload["target_chapter_id"]
        changes = [
            {
                "field": "chapter:" + str(cid),
                "from": {
                    "order_no": payload["chapter_rows"][cid]["order_no"],
                    "title": payload["chapter_rows"][cid]["title"],
                },
                "to": {"status": "archived", "merged_into": target_chapter},
            }
            for cid in payload["chapter_ids"]
            if cid != target_chapter
        ]
        changes.append({"field": "target_chapter_id", "from": None, "to": target_chapter})
    elif action_type == "reorder_chapters":
        changes = [
            {"field": "order_no:" + str(cid), "from": payload["chapter_rows"][cid]["order_no"], "to": new_order}
            for cid, new_order in payload["orders"]
        ]
    else:
        changes = []

    diff = {"action": action_type, "target": target_id, "changes": changes}
    if base_version is not None:
        diff["base_version"] = int(base_version)
    return diff


# ---------------------------------------------------------------- 证据


def _normalize_uids(evidence_msg_uids):
    """把证据 uid 归一成去重、保序的列表；类型不对 → schema_invalid。

    去重是必须的：proposal_evidence 主键是 (proposal_id, msg_uid, evidence_role)，
    重复 uid 会直接撞主键。
    """
    if evidence_msg_uids is None:
        return []
    if not isinstance(evidence_msg_uids, (list, tuple)):
        raise ProposalError(
            "evidence_msg_uids 必须是数组，实际 " + type(evidence_msg_uids).__name__,
            code="schema_invalid",
            detail={"field": "evidence_msg_uids"},
        )
    uids = []
    for value in evidence_msg_uids:
        if not isinstance(value, str) or not value.strip():
            raise ProposalError(
                "evidence_msg_uids 的元素必须是非空字符串，实际 " + repr(value),
                code="schema_invalid",
                detail={"field": "evidence_msg_uids"},
            )
        uid = value.strip()
        if uid not in uids:
            uids.append(uid)
    return uids


def _load_excerpts(conn, uids):
    """一次参数化查询取回全部证据行的 content，服务端截成 excerpt。

    任何一个 uid 不存在 → evidence_missing，且整条提案拒收（§2.3：不留半条证据链）。
    空列表直接返回 []，不查库。
    """
    if not uids:
        return []
    placeholders = ", ".join(["?"] * len(uids))
    rows = conn.execute(
        "SELECT msg_uid, content FROM messages WHERE msg_uid IN (" + placeholders + ")",
        tuple(uids),
    ).fetchall()
    by_uid = {str(row["msg_uid"]): str(row["content"] or "") for row in rows}
    missing = [uid for uid in uids if uid not in by_uid]
    if missing:
        raise ProposalError(
            "证据消息不存在：" + ", ".join(missing),
            code="evidence_missing",
            detail={"missing_msg_uids": missing},
        )
    return [
        {"msg_uid": uid, "excerpt": by_uid[uid][:EXCERPT_MAX_CHARS]}
        for uid in uids
    ]


# ---------------------------------------------------------------- 创建


def _find_by_key(conn, key):
    """按 idempotency_key 找既有提案；没有返回 None。"""
    row = conn.execute(
        "SELECT id, review_status FROM proposals WHERE idempotency_key = ?",
        (key,),
    ).fetchone()
    return None if row is None else dict(row)


def create(conn, *, action_type, target_object_id, base_version, payload, rationale,
           evidence_msg_uids, run_id=None, idempotency_key, allowed_actions=None, allow_record_upgrade=False):
    """创建一条提案（只写 proposals + proposal_evidence，绝不动正式对象）。

    参数：
    - action_type：10 个 DDL 值之一；不在表里 → schema_invalid
    - target_object_id：create_object 必须 None（否则 schema_invalid）；其余必须给出且指向存在的对象
      （没给或不是整数 → schema_invalid；给了但查不到 → not_found）
    - base_version：update_object / archive_object 必填（>=1）；create_object 必须 None；
      其余类型可空。类型不对或该填不填 → schema_invalid
    - payload：按 §2.2 表格逐类型校验形状；形状不对 → schema_invalid；
      payload.fields 里出现 version / id / status / created_at / scope_type → schema_invalid
    - rationale：可空，服务端截断到 2000 字符
    - evidence_msg_uids：证据 uid 列表；有不存在的 uid → evidence_missing（整条拒收）；
      超过 8 条截断并在 diff_json["notice"] 记一句；excerpt 由服务端从 messages.content 截
    - run_id：给出时必须在 curator_runs 里存在，否则 not_found
    - idempotency_key：必填、非空、<=200 字符；重复调用返回既有行（created=False），不报错
    - allowed_actions：可选白名单（如 CURATOR_ACTION_TYPES）；action_type 不在其中 →
      action_not_allowed。默认 None 表示接受全部 10 个 DDL 值

    返回：ProposalResult(id, created, review_status)。

    失败：抛 ProposalError，code ∈ {schema_invalid, not_found, evidence_missing,
    action_not_allowed}，被拒绝时 proposals / proposal_evidence 一行都不留。

    数据库约束拒绝（例如幂等键并发撞车之外的意外外键/CHECK 失败）也转成 ProposalError，
    不向调用方泄漏 sqlite3 异常。
    """
    if not isinstance(action_type, str) or action_type not in ACTION_TYPES:
        raise ProposalError(
            "未知 action_type：" + repr(action_type) + "；只允许 " + " / ".join(ACTION_TYPES),
            code="schema_invalid",
            detail={"action_type": action_type if isinstance(action_type, str) else None},
        )
    if allowed_actions is not None and action_type not in allowed_actions:
        raise ProposalError(
            "该调用方不允许提出 " + action_type + " 提案；允许：" + " / ".join(sorted(allowed_actions)),
            code="action_not_allowed",
            detail={"action_type": action_type, "allowed": sorted(allowed_actions)},
        )

    # 幂等键先校验、先查：同一次运行重试同一提案必须原样返回既有行。
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ProposalError(
            "idempotency_key 必须是非空字符串，实际 " + repr(idempotency_key),
            code="schema_invalid",
            detail={"field": "idempotency_key"},
        )
    key = idempotency_key.strip()
    if len(key) > IDEMPOTENCY_MAX_CHARS:
        raise ProposalError(
            "idempotency_key 不能超过 " + str(IDEMPOTENCY_MAX_CHARS) + " 字符，实际 " + str(len(key)),
            code="schema_invalid",
            detail={"field": "idempotency_key", "length": len(key)},
        )
    existing = _find_by_key(conn, key)
    if existing is not None:
        return ProposalResult(
            id=int(existing["id"]),
            created=False,
            review_status=str(existing["review_status"]),
        )

    # target / base_version 的行级不变量（§2.1）。
    if action_type == "create_object":
        if target_object_id is not None:
            raise ProposalError(
                "create_object 的 target_object_id 必须为 NULL，实际 " + repr(target_object_id),
                code="schema_invalid",
                detail={"field": "target_object_id"},
            )
        target_id = None
        if base_version is not None:
            raise ProposalError(
                "create_object 的 base_version 必须为 NULL（新对象没有基线版本）",
                code="schema_invalid",
                detail={"field": "base_version"},
            )
        version_base = None
        target_obj = None
    else:
        if target_object_id is None:
            raise ProposalError(
                action_type + " 必须给出 target_object_id",
                code="schema_invalid",
                detail={"field": "target_object_id"},
            )
        target_obj = _load_merged_object(conn, target_object_id, action_type + " 的 target_object_id")
        target_id = int(target_obj["id"])
        if action_type in ("update_object", "archive_object"):
            if base_version is None:
                raise ProposalError(
                    action_type + " 必须给出 base_version（乐观锁基线，模型不得自己编）",
                    code="schema_invalid",
                    detail={"field": "base_version"},
                )
            version_base = _positive_int(base_version, action_type + " 的 base_version")
        else:
            version_base = None if base_version is None else _positive_int(
                base_version, action_type + " 的 base_version",
            )

    normalized = _normalize_payload(conn, action_type, payload, target_obj,
                                    allow_record_upgrade=allow_record_upgrade)

    if rationale is None:
        rationale_text = ""
    elif isinstance(rationale, str):
        rationale_text = rationale.strip()[:RATIONALE_MAX_CHARS]
    else:
        raise ProposalError(
            "rationale 必须是字符串，实际 " + type(rationale).__name__,
            code="schema_invalid",
            detail={"field": "rationale"},
        )

    if run_id is not None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ProposalError(
                "run_id 必须是字符串或 None，实际 " + repr(run_id),
                code="schema_invalid",
                detail={"field": "run_id"},
            )
        run_id = run_id.strip()
        row = conn.execute(
            "SELECT run_id FROM curator_runs WHERE run_id = ?", (run_id,),
        ).fetchone()
        if row is None:
            raise ProposalError(
                "run_id 不存在于 curator_runs：" + run_id,
                code="not_found",
                detail={"run_id": run_id},
            )

    uids = _normalize_uids(evidence_msg_uids)
    dropped = max(0, len(uids) - MAX_EVIDENCE)
    evidence_rows = _load_excerpts(conn, uids[:MAX_EVIDENCE])

    diff = _build_diff(action_type, normalized, target_obj, version_base)
    if dropped:
        diff["notice"] = (
            "证据超过 " + str(MAX_EVIDENCE) + " 条，已保留前 " + str(MAX_EVIDENCE)
            + " 条（丢弃 " + str(dropped) + " 条）"
        )
    payload_text = _dumps(_public_payload(normalized), "payload")
    diff_text = _dumps(diff, "diff_json")
    now = utc_now_iso()

    try:
        with repo.transaction(conn):
            cur = conn.execute(
                "INSERT INTO proposals(run_id, action_type, target_object_id, base_version,"
                " idempotency_key, payload_json, diff_json, rationale, review_status, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    action_type,
                    target_id,
                    version_base,
                    key,
                    payload_text,
                    diff_text,
                    rationale_text,
                    PENDING,
                    now,
                ),
            )
            proposal_id = int(cur.lastrowid)
            for order, item in enumerate(evidence_rows):
                conn.execute(
                    "INSERT INTO proposal_evidence(proposal_id, msg_uid, evidence_role,"
                    " excerpt, source_order) VALUES(?, ?, ?, ?, ?)",
                    (proposal_id, item["msg_uid"], DEFAULT_EVIDENCE_ROLE, item["excerpt"], order),
                )
    except sqlite3.IntegrityError as exc:
        # 唯一的可恢复原因是并发写者用同一个幂等键抢先插入。
        raced = _find_by_key(conn, key)
        if raced is not None:
            return ProposalResult(
                id=int(raced["id"]),
                created=False,
                review_status=str(raced["review_status"]),
            )
        raise ProposalError(
            "数据库拒绝写入提案：" + str(exc),
            code="schema_invalid",
            detail={"action_type": action_type, "idempotency_key": key},
        ) from exc

    return ProposalResult(id=proposal_id, created=True, review_status=PENDING)


# ---------------------------------------------------------------- 读取


def _row_to_proposal(row):
    """proposals 行 → dict，并把 payload_json / diff_json 解析成 payload / diff。

    原始字符串照旧保留（payload_json / diff_json），审批层与页面既能拿结构化数据，
    也能在 JSON 损坏时看到原始文本。
    """
    item = dict(row)
    item["payload"] = _loads(item.get("payload_json"), {})
    item["diff"] = _loads(item.get("diff_json"), {})
    return item


def get(conn, proposal_id):
    """读一条提案（含解析后的 payload / diff）。

    不存在、或 proposal_id 不是整数 → 返回 None（不抛异常：读不是写，缺行是正常状态）。
    """
    pid = _as_int(proposal_id)
    if pid is None:
        return None
    row = conn.execute(
        "SELECT id, run_id, action_type, target_object_id, base_version, idempotency_key,"
        " payload_json, diff_json, rationale, review_status, reviewed_by, review_note,"
        " created_at, reviewed_at FROM proposals WHERE id = ?",
        (pid,),
    ).fetchone()
    return None if row is None else _row_to_proposal(row)


def _proposal_scope(conn, item):
    """一条提案涉及的作用域 id：优先目标对象的 scope，其次 payload.scope_id。

    两者都取不到（历史坏行）返回 None —— 调用方按「不可判定」处理。
    """
    target_id = _as_int(item.get("target_object_id"))
    if target_id is not None:
        row = conn.execute("SELECT scope_id FROM objects WHERE id = ?", (target_id,)).fetchone()
        if row is not None:
            return int(row[0])
    payload = item.get("payload") or {}
    if isinstance(payload, dict):
        scope_id = _as_int(payload.get("scope_id"))
        if scope_id is not None:
            return scope_id
        # 分类正式提案没有虚拟 object 目标；可见范围由账号群绑定的群作用域判定。
        if (str(item.get("action_type") or "") in CLASSIFICATION_ACTION_TYPES
                or str(item.get("action_type") or "") in FIELD_TEMPLATE_ACTION_TYPES
                or str(item.get("action_type") or "") in REORGANIZATION_ACTION_TYPES):
            return _as_int(payload.get("group_scope_id"))
    return None


def list_pending(conn, *, scope_set=None, limit=50):
    """读待审提案（收件箱），新的在前。

    scope_set 给出时按作用域过滤：目标对象的作用域（create_object 则用 payload.scope_id）
    必须在可读集合内；作用域无法判定的历史行**不返回**（宁缺勿越权）。
    limit 默认 50、上限 200（超出按 200 截，不报错）。

    失败：limit 不是正整数 → ValueError（参数问题，不是数据问题）。
    """
    if not _is_int(limit) or limit < 1:
        raise ValueError("limit 必须是 >= 1 的整数，实际 " + repr(limit))
    capped = min(int(limit), 200)
    rows = conn.execute(
        "SELECT id, run_id, action_type, target_object_id, base_version, idempotency_key,"
        " payload_json, diff_json, rationale, review_status, reviewed_by, review_note,"
        " created_at, reviewed_at FROM proposals WHERE review_status = ?"
        " ORDER BY created_at DESC, id DESC",
        (PENDING,),
    ).fetchall()

    pending = [_row_to_proposal(row) for row in rows]
    if scope_set is None:
        return pending[:capped]

    from . import relation_changes

    readable = scope_set.readable_ids()
    visible = []
    for item in pending:
        scope_id = _proposal_scope(conn, item)
        if scope_id is None or scope_id not in readable:
            continue
        if relation_changes.managed(item) and not relation_changes.visible_to(conn, scope_set, item):
            continue
        visible.append(item)
        if len(visible) >= capped:
            break
    return visible


def evidence_of(conn, proposal_id):
    """读一条提案的证据链（按 source_order 升序）。

    每条是 proposal_evidence 的行：msg_uid / evidence_role / excerpt / source_order。
    提案不存在或 id 非法 → 返回空列表（读接口不抛异常）。
    """
    pid = _as_int(proposal_id)
    if pid is None:
        return []
    rows = conn.execute(
        "SELECT proposal_id, msg_uid, evidence_role, excerpt, source_order"
        " FROM proposal_evidence WHERE proposal_id = ?"
        " ORDER BY source_order, msg_uid",
        (pid,),
    ).fetchall()
    return [dict(row) for row in rows]


def pending_count(conn):
    """待审提案条数（管理台徽标用）。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM proposals WHERE review_status = ?", (PENDING,),
    ).fetchone()
    return int(row[0])
