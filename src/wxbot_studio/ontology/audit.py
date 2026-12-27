"""ontology.audit · 审计追加写与版本时间线。

状态：W7 实现（母文档 §9.4-7 / §9.5；docs/contracts/governance.md §4）。

职责：
- append：向 audit_logs 追加一行，返回 audit_logs.id
- timeline：按对象读版本时间线（created_at DESC, id DESC），只回摘要、不回快照正文
- latest_for_object：取某对象最近一条审计（测试 / 趋势用）

不做：
- 只有 INSERT 与 SELECT：本模块没有任何「改一条既有审计」或「删一条既有审计」的入口，
  连私有函数都没有（tests/ontology/test_audit.py 会扫源码断言这一点）
- 不自开事务：append 直接 INSERT，提交 / 回滚由调用方决定（governance.md §4）
- 不判权限与作用域：scope 判定在审批层（§9.4-3），本模块只管「审计行本身合法」
- 不做物理删除、不连网络、不调模型、不读文件

行为约定：
- 审计只追加，写进去就改不掉：所有校验必须在 INSERT 之前完成，宁可拒收也不写一条错行；
  凭据类键一律**拒收**（不是脱敏）——脱敏后的行仍是一条错误记录，而错误记录删不掉。
- 凭据键判定的口径：**计量类 token_count 放行，凭据类 access_token 拒收**（见 _is_credential_entry
  的三条规则：整键命中 / 复合键分段但先剔计量后缀 / 高熵值兜底）。
- 数据库层的拒绝（外键 / CHECK）转成 AuditError，不向调用方泄漏 sqlite3 异常。

契约：母文档 §9.4 / §9.5；docs/contracts/governance.md §4
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime

from ..storage.schema_world import utc_now_iso

#: 允许的 actor_type（与 audit_logs.actor_type 的 DDL CHECK 完全一致）。
ACTOR_TYPES = ("owner", "admin", "curator_system", "migration")

#: timeline 的默认条数与硬上限。上限是给页面用的护栏：时间线不是导出通道。
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

#: action 的最大长度。DDL 没有约束，但审计行删不掉，超长垃圾会永久占位。
MAX_ACTION_LEN = 200

#: timeline / latest_for_object 的返回字段（固定形状，便于调用方与测试直接断言）。
#: 刻意不含 before / after 正文：快照可能很大，要正文按 audit_id 单独取。
TIMELINE_FIELDS = (
    "audit_id",
    "action",
    "actor_type",
    "actor_id",
    "from_version",
    "to_version",
    "proposal_id",
    "created_at",
    "reverted_from",
    "has_snapshot",
)

#: 全仓唯一的时间字符串格式（与 storage.schema_world.utc_now_iso 同源）。
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: 规则 1 · 整键命中即拒（归一化后比较：小写、分隔符统一成下划线）。
#: 这些键名在任何快照里都只可能是凭据本身，不看值也不看上下文。
_CREDENTIAL_KEYS = frozenset({
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "bot_token",
    "wx_token",
    "webhook",
    # 下面三个同样只可能是凭据（Lead 清单之外，语义无歧义，一并拒收）
    "credential",
    "credentials",
    "session_key",
    "private_key",
})

#: 规则 2 · 复合键按分段判，但**先剔除计量后缀**：最后一段属于下面这些就判为计量、放行。
#: 所以 token_count / max_tokens / token_budget / token_limit 放行，access_token / refresh_token 仍拒。
_METRIC_SUFFIXES = frozenset({
    "count", "num", "total", "max", "min", "limit", "budget",
    "usage", "size", "len", "tokens", "ms", "at",
})

#: 规则 2 里「出现即拒」的整段（token / secret / webhook 这类词本身就是凭据信号）。
_CREDENTIAL_SEGMENTS = frozenset({
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "webhook",
})

#: api_key 有 api_key / apikey / api_keys 三种写法，按后缀匹配（x_api_key 也算）。
_CREDENTIAL_SUFFIXES = ("api_key", "api_keys", "apikey")

#: 规则 3 · 值兜底：最后一段是这些词、且值是高熵长串 → 判为凭据。
_SECRETISH_LAST_SEGMENTS = frozenset({"key", "token", "secret"})

#: 高熵判定：长度 >= 20、无空白、同时含数字与大写字母（典型 API key 形态）。
_SECRET_VALUE_MIN_LEN = 20


# ---------------------------------------------------------------- 异常


class AuditError(Exception):
    """审计读写被拒绝。code 是稳定字符串，可直接写进 Trace 与审批结果。

    约定：message 与 detail 只描述「哪个字段、哪个键路径」，**绝不回显字段值**——
    被拒收的值里很可能就是凭据本身。
    """

    code = "audit_error"

    def __init__(self, message="", *, code=None, detail=None):
        if code is not None:
            self.code = code
        self.message = message or self.code
        self.detail = dict(detail or {})
        super().__init__(self.code + ": " + self.message)


# ---------------------------------------------------------------- 内部工具


def _as_int(value, name):
    """整数参数收敛：只收 int。

    bool 不算整数（True 不能当 version=1 混进来）；float 也不收——2.5 被 int() 截成 2 是
    静默改值，写进只追加的审计表就再也改不掉了。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(name + " 必须是整数，实际 " + repr(value))
    return int(value)


def _normalize_key(name):
    """键名归一化：小写，把 - . 空格 / 统一成下划线，便于稳定比对。"""
    text = str(name).strip().lower()
    for sep in ("-", ".", " ", "/", ":"):
        text = text.replace(sep, "_")
    return text


def _looks_like_secret_value(value):
    """规则 3 的值启发式：长度 >= 20、无空白、同时含数字与大写字母。

    这是给「键名太普通但值确实是密钥」兜底的（例如 {"key": "A1b2C3..."}）；
    只看形态、不看内容，也不会把值写进任何错误信息。
    """
    if not isinstance(value, str):
        return False
    if len(value) < _SECRET_VALUE_MIN_LEN:
        return False
    if any(char.isspace() for char in value):
        return False
    return any(char.isdigit() for char in value) and any(char.isupper() for char in value)


def _is_credential_entry(name, value):
    """这个 (键名, 值) 是否属于「凭据类」——命中则整条快照拒收。

    三条规则，顺序即优先级：
    1. 整键命中 _CREDENTIAL_KEYS（token / api_key / access_token / webhook ...）→ 拒；
    2. 复合键按分段判：最后一段是计量后缀（count / total / max / tokens ...）→ **放行**
       （token_count 是计量指标，不是凭据）；否则任一段是凭据词 → 拒（access_token 拒）；
    3. 值兜底：最后一段是 key / token / secret 且值是高熵长串 → 拒。
    """
    normalized = _normalize_key(name)
    if normalized in _CREDENTIAL_KEYS:
        return True

    segments = [piece for piece in normalized.split("_") if piece]
    if segments and segments[-1] in _METRIC_SUFFIXES:
        return False

    for suffix in _CREDENTIAL_SUFFIXES:
        if normalized == suffix or normalized.endswith("_" + suffix):
            return True
    if any(segment in _CREDENTIAL_SEGMENTS for segment in segments):
        return True

    if segments and segments[-1] in _SECRETISH_LAST_SEGMENTS:
        return _looks_like_secret_value(value)
    return False


def _credential_path(value, prefix=""):
    """递归找第一个凭据键，返回它的键路径（如 fields.api_key / items[0].token）。

    只返回键名路径，不返回键值：错误信息里不能带着凭据再传播一次。
    没有命中返回 None。
    """
    if isinstance(value, dict):
        for key in value:
            name = str(key)
            child = (prefix + "." + name) if prefix else name
            if _is_credential_entry(name, value[key]):
                return child
            found = _credential_path(value[key], child)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _credential_path(item, prefix + "[" + str(index) + "]")
            if found is not None:
                return found
    return None


def _snapshot_text(value, field):
    """把 before / after 归一化成入库用的 JSON 文本。

    None → "{}"；必须是 dict；必须能 json.dumps（含 allow_nan=False，NaN/Inf 不算合法 JSON）；
    含凭据类键 → 整条拒收（计量类 token_count 放行，凭据类 access_token 拒收）。
    排序键写死，保证同一份快照得到同一串字节（便于对比与去重）。
    """
    if value is None:
        return "{}"
    if not isinstance(value, dict):
        raise AuditError(
            field + " 必须是 dict 或 None，实际 " + type(value).__name__,
            code="invalid_snapshot",
            detail={"field": field, "type": type(value).__name__},
        )
    path = _credential_path(value)
    if path is not None:
        raise AuditError(
            field + " 含凭据类键，审计里不收凭据：" + path,
            code="credential_in_snapshot",
            detail={"field": field, "key_path": path},
        )
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AuditError(
            field + " 无法序列化成 JSON：" + str(exc),
            code="invalid_snapshot",
            detail={"field": field},
        ) from exc


def _row_exists(conn, sql, params):
    """存在性查询（只读，不判定作用域）。"""
    return conn.execute(sql, params).fetchone() is not None


def _require_object(conn, object_id, field="target_object_id"):
    """对象必须存在：外键会把它报成 IntegrityError（像程序错），先自己查成 not_found。"""
    if not _row_exists(conn, "SELECT 1 FROM objects WHERE id = ?", (object_id,)):
        raise AuditError(
            "对象不存在：" + field + "=" + str(object_id),
            code="not_found",
            detail={field: object_id},
        )


def _as_dict(cursor, row):
    """把一行转成普通 dict；连接有没有设 Row 工厂都能工作。"""
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    return {desc[0]: value for desc, value in zip(cursor.description, row)}


def _normalize_limit(limit):
    """limit：必须是整数且 >= 1；超过 MAX_LIMIT 按 MAX_LIMIT 截断（页面护栏，不是导出）。"""
    value = _as_int(limit, "limit")
    if value < 1:
        raise ValueError("limit 必须 >= 1，实际 " + str(value))
    return min(value, MAX_LIMIT)


# ---------------------------------------------------------------- 追加


def append(
    conn,
    *,
    target_object_id,
    action,
    to_version,
    actor_type,
    proposal_id=None,
    actor_id="",
    from_version=None,
    before=None,
    after=None,
    reverted_from=None,
    created_at=None,
):
    """追加一条审计记录，返回 audit_logs.id。

    **只 INSERT**：本函数不 BEGIN、不 COMMIT、不 SAVEPOINT。调用方（③ 审批）必须把它放在
    `ontology.repo.transaction(conn)` 里，让「业务写 + 审计 + outbox + 提案状态」一起原子提交
    （governance.md §3.2-6 / §3.2-7）。

    校验顺序（先纯参数、后查库；错在哪就报哪个 code）：
    1. actor_type ∈ ACTOR_TYPES（owner / admin / curator_system / migration）→ 否则 invalid_actor
    2. action 是非空字符串且 ≤ MAX_ACTION_LEN → 否则 invalid_action
    3. to_version 是 ≥1 的整数 → 否则 invalid_version
    4. from_version 为 None，或 ≥1 且 < to_version 的整数（版本只增、从 1 起）→ 否则 invalid_version
    5. before / after：None 视为 {}；必须是 dict 且可 json.dumps → 否则 invalid_snapshot；
       含 api_key / token / secret 这类凭据键 → 拒收 credential_in_snapshot（不做脱敏）
    6. created_at 为 None（取 UTC 当前时间）或 "YYYY-MM-DDTHH:MM:SSZ" → 否则 invalid_timestamp
    7. target_object_id 的对象存在 → 否则 not_found
    8. proposal_id 给出时必须存在于 proposals → 否则 not_found
    9. reverted_from 给出时必须存在于 audit_logs → 否则 not_found（§9.5 回滚指针）

    失败语义：AuditError（code 见上）或参数类型错误抛 ValueError；
    **任何失败都不写行**——所有校验都发生在 INSERT 之前。
    """
    if actor_type not in ACTOR_TYPES:
        raise AuditError(
            "actor_type 只允许 " + " / ".join(ACTOR_TYPES) + "，实际 " + repr(actor_type),
            code="invalid_actor",
            detail={"actor_type": None if actor_type is None else str(actor_type)},
        )

    if not isinstance(action, str):
        raise AuditError("action 必须是字符串，实际 " + type(action).__name__, code="invalid_action")
    action = action.strip()
    if not action:
        raise AuditError("action 不得为空字符串", code="invalid_action")
    if len(action) > MAX_ACTION_LEN:
        raise AuditError(
            "action 不得超过 " + str(MAX_ACTION_LEN) + " 字符，实际 " + str(len(action)),
            code="invalid_action",
            detail={"action_len": len(action)},
        )

    try:
        to_version = _as_int(to_version, "to_version")
    except ValueError:
        raise AuditError(
            "to_version 必须是整数，实际 " + repr(to_version),
            code="invalid_version",
            detail={"field": "to_version"},
        )
    if to_version < 1:
        raise AuditError(
            "to_version 必须 >= 1，实际 " + str(to_version),
            code="invalid_version",
            detail={"to_version": to_version},
        )

    if from_version is not None:
        try:
            from_version = _as_int(from_version, "from_version")
        except ValueError:
            raise AuditError(
                "from_version 必须是整数，实际 " + repr(from_version),
                code="invalid_version",
                detail={"field": "from_version"},
            )
        if from_version < 1:
            raise AuditError(
                "from_version 必须 >= 1（对象版本从 1 起），实际 " + str(from_version),
                code="invalid_version",
                detail={"from_version": from_version},
            )
        if from_version >= to_version:
            raise AuditError(
                "from_version 必须小于 to_version（版本只增）："
                + str(from_version) + " >= " + str(to_version),
                code="invalid_version",
                detail={"from_version": from_version, "to_version": to_version},
            )

    before_json = _snapshot_text(before, "before")
    after_json = _snapshot_text(after, "after")

    if created_at is None:
        created_at = utc_now_iso()
    else:
        bad = not isinstance(created_at, str) or not _ISO_RE.match(created_at)
        if not bad:
            try:
                datetime.strptime(created_at, _ISO_FORMAT)
            except ValueError:
                bad = True
        if bad:
            raise AuditError(
                "created_at 必须是 UTC ISO 字符串（YYYY-MM-DDTHH:MM:SSZ），实际 "
                + repr(created_at)[:80],
                code="invalid_timestamp",
                detail={"field": "created_at"},
            )

    target_object_id = _as_int(target_object_id, "target_object_id")
    _require_object(conn, target_object_id)

    if proposal_id is not None:
        proposal_id = _as_int(proposal_id, "proposal_id")
        if not _row_exists(conn, "SELECT 1 FROM proposals WHERE id = ?", (proposal_id,)):
            raise AuditError(
                "提案不存在：proposal_id=" + str(proposal_id),
                code="not_found",
                detail={"proposal_id": proposal_id},
            )

    if reverted_from is not None:
        reverted_from = _as_int(reverted_from, "reverted_from")
        row = conn.execute(
            "SELECT target_object_id FROM audit_logs WHERE id = ?", (reverted_from,)
        ).fetchone()
        if row is None:
            raise AuditError(
                "被回滚的审计行不存在：reverted_from=" + str(reverted_from),
                code="not_found",
                detail={"reverted_from": reverted_from},
            )
        # §9.5：回滚只能回到**同一个对象**的某个历史状态，跨对象指过去就是错的指针。
        if int(row[0]) != int(target_object_id):
            raise AuditError(
                "reverted_from=" + str(reverted_from) + " 属于对象 " + str(row[0])
                + "，与本次审计对象 " + str(target_object_id) + " 不一致",
                code="reverted_from_scope_mismatch",
                detail={"reverted_from": reverted_from, "target_object_id": int(target_object_id)},
            )

    actor_id = "" if actor_id is None else str(actor_id)

    try:
        cursor = conn.execute(
            "INSERT INTO audit_logs(proposal_id, actor_type, actor_id, action,"
            " target_object_id, from_version, to_version, before_json, after_json,"
            " reverted_from, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal_id,
                actor_type,
                actor_id,
                action,
                target_object_id,
                from_version,
                to_version,
                before_json,
                after_json,
                reverted_from,
                created_at,
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise AuditError(
            "数据库拒绝写审计：" + str(exc),
            code="db_integrity_violation",
            detail={"target_object_id": target_object_id, "action": action},
        ) from exc
    except sqlite3.InterfaceError as exc:
        raise ValueError("审计字段值类型不受支持：" + str(exc)) from exc
    return int(cursor.lastrowid)


# ---------------------------------------------------------------- 读取


def _select_audit_summary(conn, where, params):
    """时间线查询的唯一实现：只选摘要列，快照正文留在库里。"""
    sql = (
        "SELECT id, action, actor_type, actor_id, from_version, to_version,"
        " proposal_id, created_at, reverted_from,"
        " CASE WHEN TRIM(before_json) NOT IN ('', '{}')"
        " OR TRIM(after_json) NOT IN ('', '{}')"
        " THEN 1 ELSE 0 END AS has_snapshot"
        " FROM audit_logs WHERE " + where +
        " ORDER BY created_at DESC, id DESC LIMIT ?"
    )
    cursor = conn.execute(sql, tuple(params))
    rows = []
    for row in cursor.fetchall():
        data = _as_dict(cursor, row)
        rows.append({
            "audit_id": int(data["id"]),
            "action": str(data["action"]),
            "actor_type": str(data["actor_type"]),
            "actor_id": str(data["actor_id"]),
            "from_version": None if data["from_version"] is None else int(data["from_version"]),
            "to_version": int(data["to_version"]),
            "proposal_id": None if data["proposal_id"] is None else int(data["proposal_id"]),
            "created_at": str(data["created_at"]),
            "reverted_from": None if data["reverted_from"] is None else int(data["reverted_from"]),
            "has_snapshot": bool(data["has_snapshot"]),
        })
    return rows


def timeline(conn, object_id, *, limit=DEFAULT_LIMIT):
    """读某对象的版本时间线，最新在前（created_at DESC, id DESC），返回 list[dict]。

    每项固定 10 个键（TIMELINE_FIELDS）：audit_id / action / actor_type / actor_id /
    from_version / to_version / proposal_id / created_at / reverted_from / has_snapshot。
    **不含 before / after 正文**：快照可能很大，时间线是页面数据不是导出通道；
    has_snapshot 只回答「这一行有没有快照」。

    limit 默认 50、上限 200（超过按 200 截断）；limit 不是整数或 < 1 → ValueError。

    失败语义：
    - 对象不存在 → AuditError(not_found)（不用空列表假装「没有历史」）
    - 对象存在但一条审计都没有 → 返回 []（正常：新对象还没被审过）
    """
    limit = _normalize_limit(limit)
    object_id = _as_int(object_id, "object_id")
    _require_object(conn, object_id, field="object_id")
    return _select_audit_summary(conn, "target_object_id = ?", (object_id, limit))


def latest_for_object(conn, object_id):
    """某对象最近一条审计（与 timeline 首项同形），没有审计行返回 None。

    用于测试断言与趋势（例如「这个对象最后被谁改过、到第几版」），不返回快照正文。
    失败语义：对象不存在 → AuditError(not_found)；对象存在但没有审计行 → None。
    """
    rows = timeline(conn, object_id, limit=1)
    return rows[0] if rows else None

