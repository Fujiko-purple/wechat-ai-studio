"""pipeline.trace · TurnTrace 的定义、脱敏与落盘。

状态：W4 实现（母文档 §16.1 八段结构 / §16.2 reason_code / §16.3 安全；DDL 见 database-schema.md §2.7）。

职责：
- 定义 TurnTrace：把一轮的 plan / recall / packet / usage / timings / attempts / notes 压成可回放的摘要
- to_json()：可 json.dumps，且**不含任何密钥**（键名命中密钥片段整条丢弃，值里的 Bearer / sk- 一律打码）
- persist(world, trace)：按 §2.7 的实际 DDL 写入 turn_traces；trace_json 超过 64KB 时**只截 trace**，
  按可丢弃顺序降级并置 "truncated": true（业务数据一个字都不截，缺口 G4 只说 trace 会变大）
- load(world, trace_id)：读回一条 trace（测试与运维页共用同一解码口径）

不做：
- 不写业务表：messages / objects / proposals 都不归它管（AGENTS 铁律 2：world 是唯一真源，本模块只写观测表）
- 不做归档与保留期：G4 未拍板（STATE.md §4），所以这里只截断、不搬家
- 不存整段上下文正文：只存长度、条数、identity——trace 不能变成第二个正文库（§16.3）
- 不发送、不调模型、不做 token 预算（ADR-002 §9）

契约：母文档 §16.1/§16.2/§16.3；docs/contracts/database-schema.md §2.7；缺口 G4（STATE.md §4）
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

#: trace_json 的体积上限（UTF-8 字节）。超了截 trace，不截业务数据。
TRACE_JSON_MAX_BYTES = 64 * 1024

#: 打码占位。整个占位里不含任何密钥字样，便于测试用「搜不到 api_key / Bearer」直接断言。
REDACTED = "***REDACTED***"

#: 键名命中这些片段即整条丢弃（只记条数，不记键名：键名本身也是线索）。
#: 刻意不收裸 "token" / "cookie"：usage 里的 prompt_tokens / total_tokens 是业务指标，不是密钥。
SECRET_KEY_FRAGMENTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "api-key",
    "authorization",
    "secret",
    "password",
    "passwd",
    "credential",
    "private_key",
    "access_token",
    "refresh_token",
    "bearer",
)

#: 值里的密钥痕迹：一律替换成占位。前三条挡真实形态，后两条挡「只是提了一句」的日志。
_SECRET_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9._\-]{6,}", re.IGNORECASE),
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=\-]{4,}", re.IGNORECASE),
    re.compile(r"\bapi[_-]?key\b\s*[:=]\s*[^\s,;]+", re.IGNORECASE),
    re.compile(r"\bbearer\b", re.IGNORECASE),
    re.compile(r"\bapi[_-]?key\b", re.IGNORECASE),
    re.compile(r"\bauthorization\b", re.IGNORECASE),
)

#: 业务状态 → turn_traces.status 的 CHECK 取值（DDL 只认这四个，别自创）。
#: 语义映射：replied=跑完并产出了可发文本；skipped=准入就否了（没有回复，等价 cancelled）；
#: error=某一段失败（已兜底成结构化错误，仍是 failed）。
DB_STATUS: dict[str, str] = {
    "replied": "completed",
    "skipped": "cancelled",
    "error": "failed",
    "started": "started",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}

#: 超限时依次降级的顺序：先丢最占地方、最不影响「为什么这么回」判断的部分。
#: attempts 是最长的（failover 链每条都带 usage），notes 次之，config_snapshot 最有用（放最后）。
DROPPABLE_IN_ORDER: tuple[str, ...] = (
    "attempts",
    "notes",
    "recall_summary",
    "reply_summary",
    "plan_summary",
    "config_snapshot",
)


def new_trace_id() -> str:
    """每轮触发回复生成唯一 trace_id（§16.1）。前缀便于肉眼在日志里认出来。"""
    return "tr-" + uuid.uuid4().hex


def utc_iso(ts_ms: int | None) -> str | None:
    """毫秒时间戳 → DDL 要求的 "YYYY-MM-DDTHH:MM:SSZ"。None 原样返回（finished_at 可空）。"""
    if ts_ms is None:
        return None
    try:
        stamp = float(ts_ms) / 1000.0
        return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 脱敏：trace 是「可以给人看」的产物，密钥连键名都不留
# ---------------------------------------------------------------------------

def _is_secret_key(name: str) -> bool:
    low = str(name).lower()
    return any(frag in low for frag in SECRET_KEY_FRAGMENTS)


def scrub_text(text: str) -> str:
    """把字符串里的密钥痕迹替换成占位。保留其余原文：错误摘要本身就是证据。"""
    out = str(text)
    for pattern in _SECRET_TEXT_PATTERNS:
        out = pattern.sub(REDACTED, out)
    return out


def sanitize(value: Any, *, _depth: int = 0) -> Any:
    """递归脱敏：要么返回可 json.dumps 的纯数据，要么把密钥变成占位。

    丢弃而不是打码键名：一旦留下 "api_key" 这个键，下一次有人 grep trace 就会以为
    「这里本来有密钥」，反而给排查制造噪声。只记 redacted_fields 的条数。
    """
    if _depth > 12:
        return REDACTED
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        redacted = 0
        for key, sub in value.items():
            name = str(key)
            if _is_secret_key(name):
                redacted += 1
                continue
            out[name] = sanitize(sub, _depth=_depth + 1)
        if redacted:
            out["redacted_fields"] = redacted
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_text(str(value))


# ---------------------------------------------------------------------------
# 摘要构造：正文一律不进 trace（§16.3 / G4）
# ---------------------------------------------------------------------------

def _plain(value: Any) -> Any:
    """pydantic 模型 / dataclass 都转成纯数据；转不动就退回 str（不再深挖）。"""
    if isinstance(value, Mapping):
        return dict(value)
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        try:
            return dict(dumper())
        except Exception:
            return str(value)
    return getattr(value, "__dict__", None) or str(value)


def plan_summary(plan: Any) -> dict[str, Any]:
    """SearchPlan 的摘要：只留「为什么这么路由」，不留 standalone_query 正文。

    检索式本身是问题原文的改写（可能含用户原话），属于业务正文；trace 只记长度。
    filters 只留键名：值往往是作品名/人名，属于本体数据，需要时按对象身份回查。
    """
    if plan is None:
        return {}
    data = _plain(plan)
    if not isinstance(data, Mapping) or not data:
        return {"raw_type": type(plan).__name__}
    filters = data.get("filters") or {}
    query = str(data.get("standalone_query") or "")
    return {
        "intent": str(data.get("intent") or ""),
        "target_types": [str(t) for t in (data.get("target_types") or ())],
        "filter_keys": sorted(str(k) for k in filters) if isinstance(filters, Mapping) else [],
        "filters_count": len(filters) if isinstance(filters, Mapping) else 0,
        "unknown_filter_keys": [str(k) for k in (getattr(plan, "unknown_filters", ()) or ())],
        "need_web": bool(data.get("need_web")),
        "reason_code": str(data.get("reason_code") or ""),
        "confidence": data.get("confidence"),
        "route": str(data.get("route") or ""),
        "standalone_query_chars": len(query),
    }


def recall_summary(
    candidates: Any,
    *,
    notes: Mapping[str, Any] | None = None,
    error: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """L2 召回摘要：条数、通道分布、Tier 分布、前若干 identity。**不含 snippet 正文**。"""
    items = list(candidates or ())
    channels: dict[str, int] = {}
    tiers = {"A": 0, "B": 0}
    identities: list[str] = []
    for cand in items:
        channel = getattr(cand, "channel", None)
        channel_name = getattr(channel, "value", None) or str(channel or "unknown")
        channels[channel_name] = channels.get(channel_name, 0) + 1
        tier = str(getattr(cand, "tier", "B") or "B")
        tiers[tier] = tiers.get(tier, 0) + 1
        identity = str(getattr(cand, "identity", "") or "")
        if identity and len(identities) < max(0, int(limit)):
            identities.append(identity)
    return {
        "count": len(items),
        "channels": channels,
        "tiers": tiers,
        "top_identities": identities,
        "error": error,
        "notes": dict(notes or {}),
    }


def reply_summary(cleaned: Any) -> dict[str, Any]:
    """后处理结果摘要：只记长度、段数、拦截原因。回复正文本身不进 trace。"""
    if cleaned is None:
        return {}
    text = str(getattr(cleaned, "text", "") or "")
    segments = tuple(getattr(cleaned, "segments", ()) or ())
    return {
        "chars": len(text),
        "segments": len(segments),
        "segment_chars": [len(str(seg)) for seg in segments],
        "blocked_reason": getattr(cleaned, "blocked_reason", None),
        "notes": dict(getattr(cleaned, "notes", {}) or {}),
    }


def usage_summary(usage: Any) -> dict[str, Any]:
    """用量摘要。provider 没报的字段留 None，不编数字（runtime-dto.md §5）。"""
    if usage is None:
        return {"reported": False}
    if isinstance(usage, Mapping):
        data = dict(usage)
        data.setdefault("reported", True)
        return data
    return {
        "reported": True,
        "provider": getattr(usage, "provider", ""),
        "model_id": getattr(usage, "model_id", ""),
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
        "latency_ms": getattr(usage, "latency_ms", None),
    }


# ---------------------------------------------------------------------------
# TurnTrace
# ---------------------------------------------------------------------------

@dataclass
class TurnTrace:
    """一轮的观测记录。字段与 §16.1 的八段一一对应（ingress→msg_uid，reply→reply_summary）。

    frozen 的取舍：TurnTrace 是编排层逐段填充的产物，构造时还不知道结局；
    对外只读由 to_json()/persist() 保证（写出去就不可变），不在构造期和 dataclass 较劲。
    """

    trace_id: str = field(default_factory=new_trace_id)
    ts_ms: int = 0
    group_scope_id: int | None = None
    #: DDL 里 account_scope_id 是 NOT NULL 的外键，所以它必须进 trace（§16.1「ingress」含账号）。
    account_scope_id: int | None = None
    msg_uid: str = ""
    #: 业务状态：replied / skipped / error（落库时按 DB_STATUS 映射成 DDL 的四个取值）。
    status: str = "error"
    reason_code: str = ""
    plan_summary: dict[str, Any] = field(default_factory=dict)
    recall_summary: dict[str, Any] = field(default_factory=dict)
    packet_summary: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, int] = field(default_factory=dict)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    notes: dict[str, Any] = field(default_factory=dict)
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    reply_summary: dict[str, Any] = field(default_factory=dict)
    finished_ms: int | None = None

    # --- 序列化 -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """纯数据视图（已脱敏）。字段名即 trace_json 的顶层键，改它等于改观测契约。"""
        raw = {
            "trace_id": self.trace_id,
            "ts_ms": self.ts_ms,
            "finished_ms": self.finished_ms,
            "account_scope_id": self.account_scope_id,
            "group_scope_id": self.group_scope_id,
            "msg_uid": self.msg_uid,
            "status": self.status,
            "reason_code": self.reason_code,
            "plan": self.plan_summary,
            "recall": self.recall_summary,
            "packet": self.packet_summary,
            "reply": self.reply_summary,
            "usage": self.usage,
            "timings": self.timings,
            "attempts": self.attempts,
            "notes": self.notes,
            "config_snapshot": self.config_snapshot,
        }
        return sanitize(raw)

    def to_json(self) -> str:
        """给日志 / 管理台用的一行 JSON。不含密钥，可直接 json.dumps 往返。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    # --- 落库口径 ---------------------------------------------------
    @property
    def db_status(self) -> str:
        """DDL 的 status 取值。不认识的业务状态按 failed 记（宁可报错，也不假装成功）。"""
        return DB_STATUS.get(str(self.status or ""), "failed")


# ---------------------------------------------------------------------------
# 体积控制：只截 trace
# ---------------------------------------------------------------------------

def _encoded_size(text: str) -> int:
    """按 UTF-8 字节算体积：中文一个字符三字节，按字符算会低估三倍。"""
    return len(text.encode("utf-8"))


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _shrink(value: Any) -> dict[str, Any]:
    """把一段内容压成「还剩多少」的标记。丢内容必须留痕，不能变成静默消失。"""
    chars = len(_dump({"v": value})) if not isinstance(value, str) else len(value)
    return {"dropped": True, "chars": chars}


def fit_payload(payload: Mapping[str, Any], *, limit: int = TRACE_JSON_MAX_BYTES) -> str:
    """把 trace 序列化成 <= limit 字节的合法 JSON；超限则按 DROPPABLE_IN_ORDER 降级。

    为什么不直接切字符串：切一半的 JSON 读不回来，运维页第一条就会崩。
    所以「截断」= 把小节换成 {dropped, chars} 标记，并在顶层置 truncated=true，
    这样读出来的仍然是一条合法、可解释的 trace。
    """
    data = sanitize(payload)
    text = _dump(data)
    if _encoded_size(text) <= limit:
        return text

    data["truncated"] = True
    data["original_bytes"] = _encoded_size(text)
    text = _dump(data)
    if _encoded_size(text) <= limit:
        return text

    for key in DROPPABLE_IN_ORDER:
        if key not in data:
            continue
        data[key] = _shrink(data[key])
        text = _dump(data)
        if _encoded_size(text) <= limit:
            return text

    # 兜底：只剩骨架。仍然合法、仍然带 truncated 标记。
    minimal = {
        "trace_id": data.get("trace_id"),
        "ts_ms": data.get("ts_ms"),
        "status": data.get("status"),
        "reason_code": data.get("reason_code"),
        "timings": data.get("timings") if isinstance(data.get("timings"), dict) else {},
        "truncated": True,
        "original_bytes": data.get("original_bytes"),
        "dropped_sections": list(DROPPABLE_IN_ORDER),
    }
    return _dump(minimal)


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------

#: 列名逐字取自 docs/contracts/database-schema.md §2.7（不猜列、不补列）。
INSERT_TRACE_SQL = (
    "INSERT INTO turn_traces(trace_id, account_scope_id, group_scope_id, trigger_msg_uid,"
    " status, trace_json, started_at, finished_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)"
)


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"persist 需要 {name}（turn_traces 该列 NOT NULL）")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"persist 的 {name} 不是整数：{value!r}") from exc


def refresh(world: Any, trace: TurnTrace) -> None:
    """Refresh observed local delivery outcomes only on the same archived turn."""
    world.execute("""UPDATE turn_traces SET trace_json=? WHERE trace_id=?
        AND account_scope_id=? AND group_scope_id=? AND trigger_msg_uid=?""",
        (fit_payload(trace.to_dict()), trace.trace_id, trace.account_scope_id, trace.group_scope_id, trace.msg_uid))


def persist(world: Any, trace: TurnTrace) -> str:
    """写入 turn_traces 一行，返回 trace_id。

    前置条件（不满足就明确报错，不偷偷改成 NULL）：
    - group_scope_id / account_scope_id 必须是整数：DDL 里它们是 NOT NULL 外键；
    - msg_uid 非空时必须已存在于 messages：§2.7 的 trigger_msg_uid 是外键，
      历史顺序错了要当场发现，而不是写一条指不到消息的 trace。

    失败语义：参数/前置条件问题抛 ValueError；SQLite 约束问题原样抛（调用方该修数据）。
    """
    if world is None:
        raise ValueError("persist 需要 world 连接")
    account_scope_id = _require_int(trace.account_scope_id, "account_scope_id")
    group_scope_id = _require_int(trace.group_scope_id, "group_scope_id")

    trigger_uid: str | None = str(trace.msg_uid or "").strip() or None
    if trigger_uid is not None:
        row = world.execute("SELECT 1 FROM messages WHERE msg_uid = ?", (trigger_uid,)).fetchone()
        if row is None:
            raise ValueError(
                "persist 的 trigger_msg_uid 不在 messages 表里：" + trigger_uid
                + "（§2.7 是外键；请先入库触发消息，再写 trace）"
            )

    trace_json = fit_payload(trace.to_dict())
    started_at = utc_iso(trace.ts_ms) or utc_iso(0) or "1970-01-01T00:00:00Z"
    finished_at = utc_iso(trace.finished_ms if trace.finished_ms is not None else trace.ts_ms)
    world.execute(
        INSERT_TRACE_SQL,
        (
            str(trace.trace_id),
            account_scope_id,
            group_scope_id,
            trigger_uid,
            trace.db_status,
            trace_json,
            started_at,
            finished_at,
        ),
    )
    return str(trace.trace_id)


def load(world: Any, trace_id: str) -> dict[str, Any] | None:
    """读回一条 trace：{行元数据 + 解析后的 trace}。trace_json 坏了也如实报，不抛异常。"""
    cur = world.execute(
        "SELECT trace_id, account_scope_id, group_scope_id, trigger_msg_uid, status,"
        " trace_json, started_at, finished_at FROM turn_traces WHERE trace_id = ?",
        (str(trace_id),),
    )
    row = cur.fetchone()
    if row is None:
        return None
    # 列名取自游标描述，不依赖 row_factory 形态（与 context.grounding 同一口径）。
    names = [d[0] for d in cur.description]
    record = {name: row[idx] for idx, name in enumerate(names)}
    raw = str(record.get("trace_json") or "{}")
    try:
        record["trace"] = json.loads(raw)
        record["trace_json_ok"] = True
    except ValueError as exc:
        record["trace"] = None
        record["trace_json_ok"] = False
        record["trace_json_error"] = str(exc)
    return record
