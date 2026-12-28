"""admin.data_traces · 透明追踪页（TurnTrace 与阶段耗时）的只读查询层。

状态：W6 实现（w6-traces）。

职责：
- 列表：分页读 turn_traces，一次查询就把「群名 / 触发消息摘要 / 耗时 / 阶段耗时概览」拼好
  （group_scope_id → groups.name、trigger_msg_uid → messages.content 都在同一条 SQL 里 JOIN，
  阶段耗用 json_extract 只取 timings，循环里不再查库、也不搬整份 trace_json）
- 详情：先读本轮追踪，再取同一编号的模型用量，按 trace_json.timings 里**真实出现的阶段键**出行；
  另给回复、检索召回、上下文包、路由计划、发送闸几块；未识别的顶层键折成脱敏 JSON
- 脱敏：任何键名（小写后）含 key/token/secret/password/authorization 的值一律渲染成 ***

不做：
- 不写库（只读连接）、不写 audit_logs（只读页面没有审计义务）、不发消息
- 不猜字段：trace_json 里没有的阶段不补、没有的键不造；解析不了就如实报错并隐藏原文
- 不在本模块做权限或审批判断（admin.security 已全局把关）

契约：母文档 §14.1「透明追踪」；docs/adr/ADR-006-admin-zero-build.md；docs/STATE.md §7
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from ..core.logging import credentials, public_text, redact_contacts
from ..core.message_text import visible as message_view
from . import model_records as mr
from .data import AdminDataError, _rows, db_path, open_readonly

#: 列表每页条数（§14.1：分页要显示总数与页号）
PER_PAGE = 20
#: 触发消息摘要取 content 前 N 字
TRIGGER_PREVIEW_CHARS = 40
#: 列表里 trace_id 的短形态（真实 id 是 tr- + 32 位十六进制）
TRACE_SHORT_CHARS = 12
#: 阶段渲染顺序：真实 trace_json.timings 里出现过的键按这个顺序排，没出现的阶段不补
STAGE_ORDER: tuple[str, ...] = ("gate", "l0", "l1", "l2", "l3", "l4", "post")
#: 脱敏片段：键名命中任一片段即整值替换成 ***（大小写不敏感）
SECRET_MARKERS: tuple[str, ...] = ("key", "token", "secret", "password", "authorization")
REDACTED = "***"
#: 未识别字段折叠区的字符上限（防止一条异常 trace 把页面撑爆）
UNRECOGNIZED_MAX_CHARS = 24000

_STAGE_KEY = re.compile(r"^(?:gate|post|l\d+)$")
#: 已经结构化渲染过的顶层键；不在其中的折进 <details>（未识别 = 不丢，只是折起来）
STRUCTURED_KEYS = frozenset({
    "trace_id",
    "status",
    "reason_code",
    "ts_ms",
    "finished_ms",
    "account_scope_id",
    "group_scope_id",
    "msg_uid",
    "timings",
    "usage",
    "attempts",
    "notes",
    "reply",
    "recall",
    "packet",
    "plan",
})

#: 列表：一条 SQL 出全部列；trace_json 只用 json_extract 取 timings（还有 json_valid 兜非法 JSON）
LIST_SQL = (
    "SELECT t.trace_id, t.status, t.started_at, t.finished_at, t.group_scope_id,"
    " t.trigger_msg_uid, g.name AS group_name, g.wx_group_id AS group_wx_id,"
    " m.content AS trigger_content, m.sender_name AS trigger_sender,"
    " CASE WHEN json_valid(t.trace_json)"
    "      THEN json_extract(t.trace_json, '$.timings') END AS timings_json"
    " FROM turn_traces t"
    " LEFT JOIN groups g ON g.scope_id = t.group_scope_id"
    " LEFT JOIN messages m ON m.msg_uid = t.trigger_msg_uid AND m.group_scope_id = t.group_scope_id"
    "{where} ORDER BY {order}, t.trace_id ASC"
    " LIMIT ? OFFSET ?"
)

#: 详情：一次查询；触发消息正文与群名/账号名一起带出来，避免模板里再查
DETAIL_SQL = (
    "SELECT t.trace_id, t.status, t.started_at, t.finished_at, t.trace_json,"
    " t.account_scope_id, t.group_scope_id, t.trigger_msg_uid,"
    " g.name AS group_name, g.wx_group_id AS group_wx_id,"
    " m.content AS trigger_content, m.sender_name AS trigger_sender,"
    " m.ts_ms AS trigger_ts_ms, a.display_name AS account_name"
    " FROM turn_traces t"
    " LEFT JOIN groups g ON g.scope_id = t.group_scope_id"
    " LEFT JOIN messages m ON m.msg_uid = t.trigger_msg_uid AND m.group_scope_id = t.group_scope_id"
    " LEFT JOIN accounts a ON a.scope_id = t.account_scope_id"
    " WHERE t.trace_id = ?"
)


# ── 小工具（纯函数，模板与测试都直接用） ──────────────────────────────────
def _as_dict(value: Any) -> dict[str, Any]:
    """只有真 dict 才当 dict 用；其它一律空，避免页面被脏数据打成 500。"""
    return value if isinstance(value, dict) else {}


def _show(value: Any, empty: str = "—") -> str:
    """把标量/列表渲染成短文本；None 与空串统一成破折号。"""
    if value is None:
        return empty
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        if not value:
            return empty
        return "、".join(_show(item, empty) for item in value)
    text = str(value).strip()
    return text if text else empty


def _facts(parts: list[str]) -> str:
    """拼一行「事实备注」：空片段直接丢掉，避免出现「a ·  · b」。"""
    return " · ".join(part for part in parts if part and str(part).strip())


def _parse_time(value: Any) -> datetime | None:
    """UTC ISO 字符串 → 带时区的 datetime；解析不了返回 None（不抛）。"""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def duration_seconds(started_at: Any, finished_at: Any) -> float | None:
    """finished_at - started_at 折成秒；未完成（finished_at 空）或时间倒挂返回 None。"""
    start = _parse_time(started_at)
    end = _parse_time(finished_at)
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    return seconds if seconds >= 0 else None


def fmt_ms(value: Any) -> str:
    """毫秒数 → 人看的文本：1000 以下写 ms，以上折成秒（阶段耗时用）。"""
    try:
        millis = float(value)
    except (TypeError, ValueError):
        return "—"
    if millis >= 1000:
        return format(millis / 1000.0, ".1f") + " s"
    return format(millis, ".0f") + " ms"


def is_secret_key(name: Any) -> bool:
    """键名是否命中脱敏红线（key/token/secret/password/authorization）。"""
    lowered = str(name).lower()
    return any(marker in lowered for marker in SECRET_MARKERS) or lowered in {
        "messages", "request", "response", "raw_request", "raw_response", "prompt",
        "reasoning", "reasoning_content", "headers", "cookie", "base_url",
    }


def redact(value: Any) -> Any:
    """递归脱敏：命中红线的键整值换成 ***，其余原样（用于折叠区，绝不手抖）。"""
    if isinstance(value, dict):
        return {
            key: (REDACTED if is_secret_key(key) else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def preview_text(text: Any, limit: int = TRIGGER_PREVIEW_CHARS) -> str:
    """触发消息摘要：content 前 40 字（超长不补省略号，模板层面用 dim 表示）。"""
    if text is None:
        return ""
    trimmed = str(text).strip()
    return trimmed[:limit]


def is_stage_key(key: Any) -> bool:
    """是不是阶段键：gate / post / l 加数字。recall、scope、send 这些不算阶段。"""
    return bool(_STAGE_KEY.match(str(key).strip().lower()))


def _stage_sort_key(key: str) -> tuple[int, str]:
    lowered = str(key).strip().lower()
    if lowered in STAGE_ORDER:
        return (STAGE_ORDER.index(lowered), lowered)
    return (len(STAGE_ORDER), lowered)  # 将来多出 l5 这类阶段：排在已知阶段之后，但不隐藏


def _load_object(text: Any) -> dict[str, Any]:
    """把 SQL 取出来的 JSON 文本转 dict；解析不了返回空 dict（列表页不因一行坏数据崩）。"""
    if isinstance(text, dict):
        return text
    if text is None:
        return {}
    try:
        data = json.loads(str(text))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _timing_preview(timings: Any) -> dict[str, str]:
    """列表突出最慢的已计时环节，保留所有有效阶段供悬停查看。"""
    data = _as_dict(timings)
    parts: list[str] = []
    slowest, duration = "", 0.0
    for key in sorted(data, key=_stage_sort_key):
        if not is_stage_key(key):
            continue
        try:
            millis = float(data[key])
        except (TypeError, ValueError):
            continue
        if millis <= 0:
            continue
        name = str(key).strip().lower()
        parts.append(name.upper() + " " + fmt_ms(millis))
        if millis > duration:
            slowest, duration = name, millis
    return {
        "stage_summary": _facts(parts),
        "slowest_stage": slowest,
        "slowest_duration": fmt_ms(duration) if slowest else "",
    }


def summarize_timings(timings: Any) -> str:
    return _timing_preview(timings)["stage_summary"]


def stage_total_ms(data: dict[str, Any]) -> int | float:
    """阶段耗时合计（用来跟墙钟时间对照：合计远小于总时长说明有时间花在阶段之外）。"""
    total = 0.0
    for value in _as_dict(data.get("timings")).values():
        try:
            total += float(value)
        except (TypeError, ValueError):
            continue
    return int(total) if float(total).is_integer() else round(total, 3)


def parse_trace_json(raw: Any) -> tuple[dict[str, Any], str]:
    """解析 trace_json：返回 (dict, 错误文本)。异常时保留诊断信息，页面不展示原文。"""
    if isinstance(raw, dict):
        return raw, ""
    text = "" if raw is None else str(raw)
    if not text.strip():
        return {}, ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        return {}, "trace_json 不是合法 JSON：" + type(exc).__name__ + "：" + str(exc)[:120]
    if not isinstance(data, dict):
        return {"_value": data}, "trace_json 顶层不是对象（实际 " + type(data).__name__ + "）"
    return data, ""


def _tokens_text(usage: dict[str, Any]) -> str:
    """一个阶段用了多少 token：总数 + 入/出明细（usage 里没有就写破折号）。"""
    total = usage.get("total_tokens")
    if total is None:
        return "—"
    try:
        total_int = int(total)
    except (TypeError, ValueError):
        return _show(total)
    try:
        prompt_int = int(usage.get("prompt_tokens"))
        completion_int = int(usage.get("completion_tokens"))
    except (TypeError, ValueError):
        return format(total_int, ",")
    return (
        format(total_int, ",")
        + "（入 "
        + format(prompt_int, ",")
        + " / 出 "
        + format(completion_int, ",")
        + "）"
    )


def _gate_stage(note: dict[str, Any]) -> tuple[str, str, str, str]:
    """门槛阶段：候选/token 都没有，只有「该不该回复」的判定事实。"""
    at_names = note.get("at_names") if isinstance(note.get("at_names"), list) else []
    facts = _facts(
        [
            "应回复 " + _show(note.get("should_reply")),
            "原因 " + _show(note.get("reason_code")),
            "点名 " + str(len(at_names)) + " 人",
            "问句 " + _show(note.get("question_chars")) + " 字",
        ]
    )
    return "—", "—", "—", facts


def _l0_stage(note: dict[str, Any]) -> tuple[str, str, str, str]:
    """L0 装配：trie 命中数当候选数；trie 报错就是真实降级，照实写出来。"""
    candidates = _show(note.get("trie_hits"))
    degraded = "—"
    if note.get("trie_error"):
        degraded = "trie 查询失败：" + _show(note.get("trie_error"))
    facts = _facts(
        [
            "最近 " + _show(note.get("recent")) + " 条",
            "目录 " + _show(note.get("catalog_chars")) + " 字",
            "说话人卡 " + _show(note.get("speaker_card_chars")) + " 字",
            "回指 " + _show(note.get("refers_back")),
            "trie 命中 " + _show(note.get("trie_hits")),
        ]
    )
    return candidates, "—", degraded, facts


def _l1_stage(note: dict[str, Any], usage: dict[str, Any]) -> tuple[str, str, str, str]:
    """L1 路由：token 用 usage；没有 usage 就退到估算值（带 ≈ 标明是估算）。"""
    tokens = _tokens_text(usage)
    if tokens == "—" and note.get("est_input_tokens") is not None:
        tokens = "≈" + _show(note.get("est_input_tokens"))
    reasons: list[str] = []
    if note.get("degraded"):
        reasons.append("已降级（DEGRADE_MATRIX）")
    repairs = note.get("repairs")
    if isinstance(repairs, list) and repairs:
        reasons.append("自愈修复 " + str(len(repairs)) + " 处")
    degraded = _facts(reasons) if reasons else "—"
    facts = _facts(
        [
            "路由 " + _show(note.get("route")),
            "估算输入 " + _show(note.get("est_input_tokens")) + " token",
            "理由 " + _show(note.get("reason_code")),
            "调用延时 " + fmt_ms(usage.get("latency_ms")) if usage else "",
        ]
    )
    return "—", tokens, degraded, facts


def _l2_stage(
    recall: dict[str, Any], recall_notes: dict[str, Any], packet_notes: dict[str, Any]
) -> tuple[str, str, str, str]:
    """L2 检索：候选数取 recall.count；错误、去自命中、超预算裁剪都照实列。"""
    candidates = _show(recall.get("count"))
    channels = _as_dict(recall.get("channels"))
    matrix = _as_dict(recall_notes.get("vector_matrix"))
    degraded = "—"
    if recall.get("error"):
        degraded = "检索错误：" + _show(recall.get("error"))
    facts = _facts(
        [
            "FTS " + _show(channels.get("fts")) + " 路",
            "向量 " + _show(channels.get("vector")) + " 路",
            "去自命中 " + _show(recall_notes.get("dropped_self_message")),
            "超预算裁剪 " + _show(recall_notes.get("trimmed_by_total")),
            "向量矩阵 "
            + _show(matrix.get("rows"))
            + " 行 / 维度 "
            + _show(matrix.get("dimension"))
            + " / 载入 "
            + fmt_ms(matrix.get("load_ms")),
            "上下文 " + _show(packet_notes.get("recent_kept")) + " 条时间线",
        ]
    )
    return candidates, "—", degraded, facts


def _l3_stage(note: dict[str, Any]) -> tuple[str, str, str, str]:
    """L3 编译：只有人格来源与长度，没有候选也没有 token。"""
    facts = "人格 " + _show(note.get("persona_chars")) + " 字（" + _show(note.get("persona_source")) + "）"
    return "—", "—", "—", facts


def _l4_stage(note: dict[str, Any], usage: dict[str, Any]) -> tuple[str, str, str, str]:
    """L4 主回复：token 用 usage；被截断/非 stop 都是要显性看到的降级。"""
    tokens = _tokens_text(usage)
    degraded = "—"
    if note.get("truncated_by_model"):
        degraded = "被模型截断（truncated_by_model）"
    finish = note.get("finish_reason")
    if finish and str(finish) != "stop":
        degraded = (degraded if degraded != "—" else "") + "finish_reason=" + str(finish)
    facts = _facts(
        [
            "finish " + _show(note.get("finish_reason")),
            _show(note.get("messages")) + " 条消息",
            "图片 " + _show(note.get("images")),
            "tools " + _show(note.get("tools")),
            "模型 " + _show(mr.label(note.get("model_id"))),
            "调用延时 " + fmt_ms(usage.get("latency_ms")) if usage else "",
        ]
    )
    return "—", tokens, degraded, facts


def _post_stage(note: dict[str, Any]) -> tuple[str, str, str, str]:
    """post 清洗：分段与清洗前后字数；被拦截就是降级的极端形态。"""
    inner = _as_dict(note.get("notes"))
    degraded = "—"
    if note.get("blocked_reason"):
        degraded = "发送前拦截：" + _show(note.get("blocked_reason"))
    facts = _facts(
        [
            "分段 " + _show(note.get("segments")),
            "共 " + _show(note.get("chars")) + " 字",
            "清洗后 " + _show(inner.get("cleaned_chars")) + " 字",
            "原 " + _show(inner.get("original_chars")) + " 字",
            "拦截 " + _show(note.get("blocked_reason"), "无"),
        ]
    )
    return "—", "—", degraded, facts


def stage_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """按真实出现的阶段键出行；每行 = 耗时 / 候选数 / token 数 / 降级原因 / 事实备注。"""
    timings = _as_dict(data.get("timings"))
    notes = _as_dict(data.get("notes"))
    usages = _as_dict(data.get("usage"))
    recall = _as_dict(data.get("recall"))
    recall_notes = _as_dict(recall.get("notes"))
    packet_notes = _as_dict(_as_dict(data.get("packet")).get("notes"))

    keys: list[str] = [str(key) for key in timings if is_stage_key(key)]
    for key in notes:
        # 有阶段备注却没有计时（trace 没写全）也要出现，但不补任何新阶段名
        if is_stage_key(key) and key not in keys:
            keys.append(str(key))
    keys.sort(key=_stage_sort_key)

    rows: list[dict[str, Any]] = []
    for key in keys:
        stage = str(key).strip().lower()
        note = _as_dict(notes.get(key))
        usage = _as_dict(usages.get(key))
        if stage == "gate":
            candidates, tokens, degraded, facts = _gate_stage(note)
        elif stage == "l0":
            candidates, tokens, degraded, facts = _l0_stage(note)
        elif stage == "l1":
            candidates, tokens, degraded, facts = _l1_stage(note, usage)
        elif stage == "l2":
            candidates, tokens, degraded, facts = _l2_stage(recall, recall_notes, packet_notes)
        elif stage == "l3":
            candidates, tokens, degraded, facts = _l3_stage(note)
        elif stage == "l4":
            candidates, tokens, degraded, facts = _l4_stage(note, usage)
        elif stage == "post":
            candidates, tokens, degraded, facts = _post_stage(note)
        else:
            # 将来多出来的阶段：不猜语义，原样折叠它的备注（已脱敏）
            candidates, tokens, degraded = "—", "—", "—"
            facts = json.dumps(redact(note), ensure_ascii=False, sort_keys=True)[:300] if note else ""
        millis = timings.get(key)
        rows.append(
            {
                "key": stage,
                "label": stage.upper(),
                "ms": millis,
                "duration": fmt_ms(millis),
                "candidates": candidates,
                "tokens": tokens,
                "degraded": degraded,
                "facts": facts,
            }
        )
    return rows


def reply_block(data: dict[str, Any]) -> dict[str, Any]:
    """正文回复单独一块：有正文就整段给，没有就如实说「本条没记录正文」。"""
    reply = _as_dict(data.get("reply"))
    inner = _as_dict(reply.get("notes"))
    post = _as_dict(_as_dict(data.get("notes")).get("post"))
    post_inner = _as_dict(post.get("notes"))
    text = ""
    for source in (reply, post):
        for field in ("text", "content", "reply_text"):
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                text = value
                break
        if text:
            break
    return {
        "present": bool(reply) or bool(post),
        "text": text,
        "chars": reply.get("chars") if reply.get("chars") is not None else post.get("chars"),
        "segments": reply.get("segments") if reply.get("segments") is not None else post.get("segments"),
        "segment_chars": reply.get("segment_chars") or post.get("segment_chars") or [],
        "blocked_reason": reply.get("blocked_reason") or post.get("blocked_reason"),
        "at_prefix": inner.get("at_prefix"),
        "at_prefix_added": inner.get("at_prefix_added"),
        "original_chars": inner.get("original_chars", post_inner.get("original_chars")),
        "cleaned_chars": inner.get("cleaned_chars", post_inner.get("cleaned_chars")),
    }


def recall_block(data: dict[str, Any]) -> dict[str, Any]:
    """检索召回：候选来源、层分布、去自命中、向量矩阵开销。"""
    recall = _as_dict(data.get("recall"))
    notes = _as_dict(recall.get("notes"))
    matrix = _as_dict(notes.get("vector_matrix"))
    tiers = _as_dict(recall.get("tiers"))
    channels = _as_dict(recall.get("channels"))
    top = recall.get("top_identities") if isinstance(recall.get("top_identities"), list) else []
    return {
        "present": bool(recall),
        "count": recall.get("count"),
        "fts": channels.get("fts"),
        "vector": channels.get("vector"),
        "tier_a": tiers.get("A"),
        "tier_b": tiers.get("B"),
        "error": recall.get("error"),
        "dropped_self": notes.get("dropped_self_message"),
        "trimmed_by_total": notes.get("trimmed_by_total"),
        "embed_cache": notes.get("embed_cache"),
        "scope_prefilter_mode": notes.get("scope_prefilter_mode"),
        "vector_rows": matrix.get("rows"),
        "vector_dim": matrix.get("dimension"),
        "vector_load_ms": matrix.get("load_ms"),
        "vector_cosine_ms": matrix.get("cosine_ms"),
        "top_identities": [str(item) for item in top[:8]],
    }


def packet_block(data: dict[str, Any]) -> dict[str, Any]:
    """上下文包：字数、条目数、图片、被预算裁掉的候选。"""
    packet = _as_dict(data.get("packet"))
    notes = _as_dict(packet.get("notes"))
    sections = _as_dict(packet.get("sections"))
    limits = _as_dict(notes.get("limits"))
    return {
        "present": bool(packet),
        "chars": packet.get("chars"),
        "item_count": packet.get("items"),  # 不能叫 items：会和 dict.items 方法撞名
        "images": packet.get("images"),
        "has_untrusted": packet.get("has_untrusted"),
        "sections": sections,
        "limits": limits,
        "recent_kept": notes.get("recent_kept"),
        "outside_quotes": notes.get("outside_quotes"),
        "long_messages_preserved": notes.get("long_messages_preserved"),
        "recent_input_count": notes.get("recent_input_count"),
        "assets_tier_a": notes.get("assets_tier_a"),
        "assets_tier_b": notes.get("assets_tier_b"),
        "tier_b_dropped": notes.get("tier_b_dropped"),
        "web_kept": notes.get("web_kept"),
        "persona_chars": notes.get("persona_chars"),
        "episodes_kept": notes.get("episodes_kept"),
    }


def plan_block(data: dict[str, Any]) -> dict[str, Any]:
    """路由计划：L1 给出的意图、置信度、是否联网、目标类型。"""
    plan = _as_dict(data.get("plan"))
    return {
        "present": bool(plan),
        "route": plan.get("route"),
        "intent": plan.get("intent"),
        "confidence": plan.get("confidence"),
        "reason_code": plan.get("reason_code"),
        "need_web": plan.get("need_web"),
        "target_types": plan.get("target_types") or [],
        "filters_count": plan.get("filters_count"),
        "unknown_filter_keys": plan.get("unknown_filter_keys") or [],
        "standalone_query_chars": plan.get("standalone_query_chars"),
    }


def _masked_config(value: Any) -> Any:
    """保留配置键名定位问题，私有配置值不进入页面。"""
    if isinstance(value, dict):
        return {k: _masked_config(v) for k, v in value.items()}
    return REDACTED


def _diagnostic_text(value: Any, keys) -> Any:
    if isinstance(value, dict):
        return {_diagnostic_text(k, keys): _diagnostic_text(v, keys) for k, v in value.items()}
    if isinstance(value, list):
        return [_diagnostic_text(v, keys) for v in value]
    if isinstance(value, str):
        return redact_contacts(public_text(value, keys))
    return value


def unrecognized_payload(data: dict[str, Any], secrets=()) -> tuple[str, list[str]]:
    """未识别的顶层键 → (脱敏后的 JSON 文本, 键名列表)；空的时候返回空串。"""
    extra = {key: value for key, value in data.items() if key not in STRUCTURED_KEYS}
    if not extra:
        return "", []
    for name in ("config", "config_snapshot"):
        if name in extra:
            extra[name] = _masked_config(extra[name])
    safe = _diagnostic_text(redact(extra), secrets)
    keys = sorted(safe)
    body = json.dumps(safe, ensure_ascii=False, indent=2, sort_keys=True)
    if len(body) > UNRECOGNIZED_MAX_CHARS:
        body = body[:UNRECOGNIZED_MAX_CHARS] + "\n…（已截断，原始 " + format(len(body), ",") + " 字符）"
    return body, keys


# ── 对外查询函数 ──────────────────────────────────────────────────────────
def list_traces(cfg: Any, *, page: int = 1, per_page: int = PER_PAGE,
                group: str = "", status: str = "", sort: str = "") -> dict[str, Any]:
    """列表按群和状态在分页前筛选。查询参数中不放发言人或消息正文。"""
    size = max(1, int(per_page or PER_PAGE))
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        groups = _rows(conn, """
            SELECT DISTINCT g.scope_id AS id, COALESCE(NULLIF(g.name, ''), g.wx_group_id) AS name
            FROM turn_traces t JOIN groups g ON g.scope_id = t.group_scope_id ORDER BY name
        """)
        conditions, params = [], []
        if group:
            conditions.append("t.group_scope_id = ?")
            params.append(group)
        scope_filter = " WHERE " + " AND ".join(conditions) if conditions else ""
        counts = {
            item["status"]: item["n"]
            for item in _rows(
                conn, "SELECT t.status, COUNT(*) AS n FROM turn_traces t"
                + scope_filter + " GROUP BY t.status", tuple(params)
            )
        }
        if status:
            conditions.append("t.status = ?")
            params.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        total = counts.get(status, 0) if status else sum(counts.values())
        pages = max(1, (total + size - 1) // size)
        current = max(1, min(int(page or 1), pages))
        order = {
            "oldest": "t.started_at ASC",
            "slowest": "(julianday(t.finished_at) - julianday(t.started_at)) DESC, t.started_at DESC",
        }.get(sort, "t.started_at DESC")
        rows = _rows(conn, LIST_SQL.format(where=where, order=order), (*params, size, (current - 1) * size))

    out_rows: list[dict[str, Any]] = []
    for row in rows:
        trace_id = str(row.get("trace_id") or "")
        out_rows.append(
            {
                "trace_id": trace_id,
                "trace_short": trace_id[:TRACE_SHORT_CHARS],
                "status": row.get("status") or "",
                "started_at": row.get("started_at"),
                "finished_at": row.get("finished_at"),
                "duration_s": duration_seconds(row.get("started_at"), row.get("finished_at")),
                "group_scope_id": row.get("group_scope_id"),
                "group_name": _group_name(row),
                "sender": row.get("trigger_sender") or "",
                "trigger_preview": preview_text(message_view(row.get("trigger_content")).text),
                **_timing_preview(_load_object(row.get("timings_json"))),
            }
        )
    return {
        "rows": out_rows,
        "groups": groups,
        "status_counts": counts,
        "total": total,
        "page": current,
        "pages": pages,
        "per_page": size,
    }


def _group_name(row: dict[str, Any]) -> str:
    """群名：groups.name 优先；空名退群 wx_group_id；再退 scope id（真实库里 group 3 就是空名）。"""
    name = str(row.get("group_name") or "").strip()
    if name:
        return name
    wx_group_id = str(row.get("group_wx_id") or "").strip()
    if wx_group_id:
        return wx_group_id
    return "scope " + str(row.get("group_scope_id"))


def _attempt_details(raw):
    """仅展示已记录的时间、上限和稳定状态，不传递供应商错误正文。"""
    fields = []
    kind = raw.get("failure_kind")
    failures = {
        "connect_timeout": "连接超时", "first_response_timeout": "首响应超时",
        "stall_timeout": "流式响应停滞", "total_timeout": "超过总时限",
        "empty_content": "空回复", "http_error": "服务响应异常",
        "rate_limited": "限流", "context_window_exceeded": "超出上下文窗口",
        "stream_stall_timeout": "流式响应停滞", "stream_interrupted": "流式响应中断",
        "stream_error_payload": "流式响应异常", "cancelled": "已取消",
        "http_unexpected": "非预期响应", "http_rejected": "请求被拒绝",
    }
    if isinstance(kind, str) and kind in failures:
        fields.append(("失败类型", failures[kind]))
    timings = _as_dict(raw.get("timings"))
    timeouts = _as_dict(raw.get("timeouts"))
    for key, label in (
        ("connect", "连接"), ("headers", "响应头"), ("first_response", "首个有效响应"),
        ("first_token", "首个 Token"), ("stall", "停滞"), ("total", "总计"),
    ):
        measured = mr.number(raw.get(key + "_ms"))
        if measured is None:
            measured = mr.number(timings.get(key + "_ms"))
        limit = mr.number(timeouts.get(key + "_s")) if key not in ("headers", "first_token") else None
        parts = []
        if measured is not None:
            parts.append(f"{measured:,} ms")
        if limit is not None:
            parts.append(f"上限 {limit:g} 秒")
        if parts:
            fields.append((label, " · ".join(parts)))
    for source, key, label in (
        (timings, "chunks", "响应片段"), (timings, "heartbeats", "心跳"),
        (raw, "discarded_chars", "丢弃字数"), (raw, "input_chars", "输入字数"),
        (raw, "window", "上下文窗口"), (raw, "max_output_tokens", "最大输出"),
    ):
        count = mr.count(source.get(key))
        if count is not None:
            fields.append((label, f"{count:,}"))
    for key, label in (("partial_usage", "仅部分用量"), ("temporary", "临时输出")):
        if raw.get(key) is True:
            fields.append((label, "是"))
    return fields


def _model_summary(data, stages, ledger, keys):
    """与回复记录复用相同的账本去重逻辑，不读取请求正文或按账号猜测模型。"""
    stage_map = {s["key"]: s for s in stages}
    other, attempts = [], []
    for call in mr.turn_calls(data, keys, ledger, attempt_details=_attempt_details):
        target = stage_map.get({"router": "l1", "reply": "l4"}.get(call["purpose"]))
        for row in call["attempts"]:
            for key in ("provider", "model", "reason"):
                row[key] = redact_contacts(row[key])
            row["duration"] = fmt_ms(row["elapsed"])
            row["purpose_label"] = mr.PURPOSES[row["purpose"]]
            attempts.append(row)
            if target is not None:
                target.setdefault("attempts", []).append(row)
            else:
                other.append(row)
    for stage in stages:
        stage["facts"] = redact_contacts(public_text(stage["facts"], keys))
        stage["degraded"] = redact_contacts(public_text(stage["degraded"], keys))
        stage["issue"] = (
            stage["degraded"] not in ("", "—")
            or any(a["status"] == "failed" for a in stage.get("attempts", []))
        )
    return mr.metrics(attempts), other


def trace_detail(cfg: Any, trace_id: str) -> dict[str, Any] | None:
    """详情：只读本轮追踪与账本，trace_id 不存在返回 None（路由据此 404）。"""
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        rows = _rows(conn, DETAIL_SQL, (str(trace_id),))
        if not rows:
            return None
        keys = credentials(cfg)
        usage_rows = _rows(
            conn,
            "SELECT stage, provider, model, latency_ms, usage_json, input_tokens, output_tokens"
            " FROM usage_logs WHERE trace_id = ? AND curator_run_id IS NULL ORDER BY id",
            (rows[0]["trace_id"],),
        )
        ledger = [mr.ledger_row(r, keys) for r in usage_rows]
    row = rows[0]
    raw = row.pop("trace_json", "") or "{}"
    data, parse_error = parse_trace_json(raw)
    notes = _as_dict(data.get("notes"))
    send = _diagnostic_text(redact(_as_dict(notes.get("send"))), keys)
    if "config" in send:
        send["config"] = {
            key: value for key, value in _as_dict(send["config"]).items()
            if key in ("shadow_mode", "send_enabled") and isinstance(value, bool)
        }
    unrecognized_json, unrecognized_keys = unrecognized_payload({} if parse_error else data, keys)
    # 残缺 JSON 无法可靠地分离请求、身份和配置，保留错误类型与长度即可。
    raw_text = "记录损坏，已隐藏原文。" if parse_error else ""
    stages = stage_rows(data)
    model_summary, other_attempts = _model_summary(data, stages, ledger, keys)
    trace_id_text = str(row.get("trace_id") or "")
    return {
        "trace_id": trace_id_text,
        "trace_short": trace_id_text[:TRACE_SHORT_CHARS],
        "status": row.get("status") or "",
        "trace_status": _diagnostic_text(_show(data.get("status")), keys),
        "reason_code": redact_contacts(mr.label(data.get("reason_code"), keys)) or "—",
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "duration_s": duration_seconds(row.get("started_at"), row.get("finished_at")),
        "group_scope_id": row.get("group_scope_id"),
        "group_name": _group_name(row),
        "account_scope_id": row.get("account_scope_id"),
        "account_name": str(row.get("account_name") or ""),
        "trigger_msg_uid": str(row.get("trigger_msg_uid") or ""),
        "trigger_sender": str(row.get("trigger_sender") or ""),
        "trigger_ts_ms": row.get("trigger_ts_ms"),
        "trigger_preview": preview_text(message_view(row.get("trigger_content")).text),
        "trace_json_chars": len(str(raw)),
        "parse_error": parse_error,
        "raw_text": raw_text,
        "stages": stages,
        "models": model_summary,
        "other_attempts": other_attempts,
        "stage_sum_ms": stage_total_ms(data),
        "reply": reply_block(data),
        "recall": _diagnostic_text(recall_block(data), keys),
        "packet": _diagnostic_text(packet_block(data), keys),
        "plan": _diagnostic_text(plan_block(data), keys),
        "gate": _diagnostic_text(redact(_as_dict(notes.get("gate"))), keys),
        "send": send,
        "scope": _diagnostic_text(redact(_as_dict(notes.get("scope"))), keys),
        "unrecognized_json": unrecognized_json,
        "unrecognized_keys": unrecognized_keys,
    }


__all__ = [
    "PER_PAGE",
    "REDACTED",
    "SECRET_MARKERS",
    "STAGE_ORDER",
    "STRUCTURED_KEYS",
    "TRIGGER_PREVIEW_CHARS",
    "TRACE_SHORT_CHARS",
    "duration_seconds",
    "fmt_ms",
    "is_secret_key",
    "is_stage_key",
    "list_traces",
    "parse_trace_json",
    "preview_text",
    "recall_block",
    "redact",
    "packet_block",
    "plan_block",
    "reply_block",
    "stage_rows",
    "stage_total_ms",
    "summarize_timings",
    "trace_detail",
    "unrecognized_payload",
    "AdminDataError",
]
