"""admin.data_curator_runs · 管家页（Curator 运行记录）的只读查询层。

状态：W8 实现（w8-curator-run）。

职责：
- 列表：分页读 curator_runs（created_at 倒序），**一条 SQL** 就带出「触发方式 / 群名 / 状态 /
  步数 / 提案数 / 总 token / 起止时间」；步数取 steps_json 的数组长度（轨迹真源），
  提案数取 proposals 里 run_id 相等的行数（与详情页同一口径）
- 概览：按 status 分组的计数（成功 / 受控终止 / 失败），列表页顶部四张卡片用
- 详情：一次查询 + 三次 JSON 解析（steps_json / usage_json / model_info_json），
  给出头部字段、步骤时间线（每步一行）、summary、该 run 产出的提案
- 脱敏红线：键名（小写后）含 key / token / secret / password / authorization 的字段**不渲染**；
  计量类键（max_tokens / token_count / prompt_tokens / completion_tokens / total_tokens ...）
  按数字渲染——统计指标不是凭据，这条口径与 docs/contracts/governance.md §4 一致

不做：
- 不写库（只读连接）、不写 audit_logs（只读页面没有审计义务）、不触发也不重启 Curator
- 不猜字段：步骤里只渲染 phase / tool_name / ok / code / elapsed_ms / tokens / 摘要；
  别的键不渲染，也不编造默认值；steps_json 解析不了就如实报错并给字符数
- 不在本模块做权限或审批判断（admin.security 已全局把关）
- 本模块不拼 SQL 字符串：LIMIT / OFFSET / WHERE 全部参数化

契约：母文档 §14.1「知识管家」；docs/contracts/governance.md；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .data import AdminDataError, _rows, db_path, open_readonly
from .data_inbox import ACTION_LABELS, REVIEW_STATUS_LABELS

#: 列表每页条数（§14.1：分页要显示总数与页号）
PER_PAGE = 20
#: 列表里 run_id 的短形态；真实 id 是 cur_<UTC 时间戳>_<6 位十六进制>（30 字符）
RUN_SHORT_CHARS = 22
#: 结果摘要超过这个字数就折进 details（不丢内容，只是不撑爆表格）
STEP_FOLD_CHARS = 160
#: 提案理由的展示长度
RATIONALE_PREVIEW_CHARS = 60

#: 脱敏红线：键名小写后命中任一片段即「凭据字段」（docs/contracts/governance.md §4）
SECRET_MARKERS: tuple[str, ...] = ("key", "token", "secret", "password", "authorization")
#: 计量类键：命中红线字样但属于统计指标，按数字渲染（不是凭据）
METRIC_KEYS: frozenset[str] = frozenset({
    "token_count",
    "max_tokens",
    "token_budget",
    "token_limit",
    "token_usage",
    "tokens",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "est_input_tokens",
    "estimated_tokens",
})

#: 步骤 phase → 标签配色类（admin.css 里已有的 tag-*；tool_call 用中性灰）
PHASE_CLASS: dict[str, str] = {
    "tool_call": "tag",
    "done": "tag tag-done",
    "parse_error": "tag tag-failed",
    "error": "tag tag-failed",
}

#: status → 人话（卡片与详情头用同一套词，不各写一份）
STATUS_LABELS: dict[str, str] = {
    "completed": "已完成",
    "cancelled": "已停止",
    "failed": "失败",
    "running": "运行中",
    "queued": "排队中",
}

#: usage_json / model_info_json 的中文标签；没登记的键用原始键名（不猜语义）
USAGE_LABELS: dict[str, str] = {
    "steps": "步数",
    "tool_calls": "工具调用",
    "llm_calls": "模型调用",
    "proposals": "提案数",
    "prompt_tokens": "输入 token",
    "completion_tokens": "输出 token",
    "total_tokens": "总 token",
    "estimated_tokens": "token 为估算值",
    "elapsed_ms": "本次自报耗时（ms）",
    "reason": "终止原因",
    "clamped": "被夹紧的参数",
    "max_steps": "步数上限",
    "max_tokens": "token 上限",
    "timeout_seconds": "总超时（秒）",
    "max_argument_chars": "参数上限（字符）",
    "per_call_timeout_seconds": "单次工具超时（秒）",
    "max_result_chars": "结果上限（字符）",
}
MODEL_LABELS: dict[str, str] = {
    "provider": "provider",
    "model_id": "模型",
    "purpose": "用途",
}
#: 这两组键的展示顺序：先按业务阅读顺序，再按字母序补（不让「预算」压过「总 token」）
USAGE_ORDER: tuple[str, ...] = (
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "estimated_tokens",
    "steps",
    "tool_calls",
    "llm_calls",
    "proposals",
    "elapsed_ms",
    "reason",
    "clamped",
)
MODEL_ORDER: tuple[str, ...] = ("provider", "model_id", "purpose")

#: 列表：一条 SQL 出全部列。json_extract / json_array_length 用 json_valid 兜坏 JSON，
#: 坏 JSON 一律退回 NULL（页面显示破折号），不让一行脏数据把整页打成 500。
LIST_SQL = (
    "SELECT r.run_id, r.trigger, r.status, r.scope_id, r.charter_version,"
    " r.created_at, r.started_at, r.finished_at, r.time_range_json, substr(r.task_description,1,120) AS task,"
    " s.scope_type AS scope_type, g.name AS group_name, g.wx_group_id AS group_wx_id,"
    " CASE WHEN json_valid(r.steps_json)"
    "      THEN json_array_length(r.steps_json) END AS step_count,"
    " CASE WHEN json_valid(r.usage_json)"
    "      THEN json_extract(r.usage_json, '$.steps') END AS usage_steps,"
    " CASE WHEN json_valid(r.usage_json)"
    "      THEN json_extract(r.usage_json, '$.total_tokens') END AS total_tokens,"
    " CASE WHEN json_valid(r.usage_json)"
    "      THEN json_extract(r.usage_json, '$.reason') END AS usage_reason,"
    " (SELECT COUNT(*) FROM proposals p WHERE p.run_id = r.run_id) AS proposal_count"
    " FROM curator_runs r"
    " LEFT JOIN scopes s ON s.id = r.scope_id"
    " LEFT JOIN groups g ON g.scope_id = r.scope_id"
    " WHERE (? IS NULL OR r.status=?)"
    " ORDER BY r.created_at DESC, r.run_id ASC"
    " LIMIT ? OFFSET ?"
)

#: 详情：一次查询；steps_json / usage_json / model_info_json 一起带出来，模板不再碰库
DETAIL_SQL = (
    "SELECT r.run_id, r.trigger, r.status, r.scope_id, r.charter_version, r.time_range_json,"
    " r.model_info_json, r.task_description, r.steps_json, r.usage_json, r.summary,"
    " r.created_at, r.started_at, r.finished_at,"
    " s.scope_type AS scope_type, g.name AS group_name, g.wx_group_id AS group_wx_id"
    " FROM curator_runs r"
    " LEFT JOIN scopes s ON s.id = r.scope_id"
    " LEFT JOIN groups g ON g.scope_id = r.scope_id"
    " WHERE r.run_id = ?"
)

#: 该 run 产出的提案（governance.md §2.1：run_id 是 proposals 的外键）
PROPOSALS_SQL = (
    "SELECT id, action_type, review_status, target_object_id, created_at, rationale"
    " FROM proposals WHERE run_id = ? ORDER BY id ASC"
)

#: 概览：按状态分组；卡片要的成功 / 受控终止 / 失败都从这一条出来
OVERVIEW_SQL = "SELECT status, COUNT(*) AS n FROM curator_runs GROUP BY status ORDER BY status"


# ── 小工具（纯函数，模板与测试都直接用） ──────────────────────────────────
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


def iso_from_ms(value: Any) -> str:
    """毫秒时间戳 → UTC ISO 字符串（与库里 created_at 同格式）；坏值返回空串。"""
    try:
        millis = int(value)
        return datetime.fromtimestamp(millis / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def duration_seconds(started_at: Any, finished_at: Any) -> float | None:
    """finished_at - started_at 折成秒；未结束（finished_at 空）或时间倒挂返回 None。"""
    start = _parse_time(started_at)
    end = _parse_time(finished_at)
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    return seconds if seconds >= 0 else None


def fmt_ms(value: Any) -> str:
    """毫秒 → 人看的文本：1000 以下写 ms，以上折成秒（步骤耗时列用）。"""
    try:
        millis = float(value)
    except (TypeError, ValueError):
        return "—"
    if millis >= 1000:
        return format(millis / 1000.0, ".1f") + " s"
    return format(millis, ".0f") + " ms"


def is_secret_key(name: Any) -> bool:
    """键名是否命中脱敏红线字样（只看字样，不判断是否计量类）。"""
    lowered = str(name).strip().lower()
    return any(marker in lowered for marker in SECRET_MARKERS)


def is_metric_key(name: Any) -> bool:
    """是不是计量类键（命中红线字样但属于统计指标，可以按数字渲染）。"""
    return str(name).strip().lower() in METRIC_KEYS


def is_hidden_key(name: Any) -> bool:
    """这个键不渲染：命中红线字样且不是计量类。"""
    lowered = str(name).strip().lower()
    return is_secret_key(lowered) and lowered not in METRIC_KEYS


def short_run_id(run_id: Any, limit: int = RUN_SHORT_CHARS) -> str:
    """run_id 的短形态：超长才截（截断后带省略号，全文由 title 属性兜住）。"""
    text = "" if run_id is None else str(run_id)
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _scalar_text(value: Any) -> str:
    """标量 / 列表 → 单元格文本；None 与空串统一成破折号。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        if not value:
            return "—"
        return "、".join(_scalar_text(item) for item in value)
    if isinstance(value, int):
        return format(value, ",")
    if isinstance(value, float):
        return format(value, "g")
    text = str(value).strip()
    return text if text else "—"


def visible_items(
    mapping: Any,
    *,
    labels: Mapping[str, str] | None = None,
    order: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], int]:
    """把一份 JSON 对象摊平成「键 / 中文标签 / 文本值」，凭据键整条丢掉。

    返回 (items, hidden)：hidden 是被红线拦掉的键数——页面如实说一句「另有 N 个键未渲染」，
    既不泄露值，也不假装这份 JSON 只有这么几个键。
    """
    label_map = dict(labels or {})
    flat: list[tuple[str, Any]] = []
    hidden = 0

    def walk(value: Any, prefix: str) -> None:
        nonlocal hidden
        if isinstance(value, Mapping):
            for key, item in value.items():
                path = prefix + "." + str(key) if prefix else str(key)
                if any(is_hidden_key(seg) for seg in path.split(".")):
                    hidden += 1
                    continue
                walk(item, path)
            return
        if prefix:
            flat.append((prefix, value))

    walk(mapping if isinstance(mapping, Mapping) else {}, "")
    by_key = {key: value for key, value in flat}
    ordered = [key for key in order if key in by_key]
    rest = sorted(key for key in by_key if key not in ordered)
    items = [
        {
            "key": key,
            "label": label_map.get(key) or label_map.get(key.split(".")[-1]) or key,
            "text": _scalar_text(by_key[key]),
        }
        for key in ordered + rest
    ]
    return items, hidden


def parse_json_object(raw: Any, field: str) -> tuple[dict[str, Any], str]:
    """解析一个「本该是对象」的 JSON 列：返回 (dict, 错误文本)；错误不抛。"""
    if isinstance(raw, dict):
        return raw, ""
    text = "" if raw is None else str(raw)
    if not text.strip():
        return {}, ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        return {}, field + " 不是合法 JSON：" + type(exc).__name__ + "：" + str(exc)[:120]
    if not isinstance(data, dict):
        return {}, field + " 顶层不是对象（实际 " + type(data).__name__ + "）"
    return data, ""


def parse_steps(raw: Any) -> tuple[list[Any], str]:
    """解析 steps_json：返回 (步骤列表, 错误文本)；顶层不是数组也算错（不猜形状）。"""
    if isinstance(raw, list):
        return raw, ""
    text = "" if raw is None else str(raw)
    if not text.strip():
        return [], ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        return [], "steps_json 不是合法 JSON：" + type(exc).__name__ + "：" + str(exc)[:120]
    if not isinstance(data, list):
        return [], "steps_json 顶层不是数组（实际 " + type(data).__name__ + "）"
    return data, ""


def step_rows(steps: list[Any]) -> list[dict[str, Any]]:
    """时间线：每步一行（phase / tool / ok / code / 耗时 / token / 摘要）。

    步骤里只认 curator/agent.py 的 _step() 写下的那 8 个键；别的键不渲染，也不补默认值。
    """
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(steps, start=1):
        step = raw if isinstance(raw, Mapping) else {}
        phase = str(step.get("phase") or "").strip() or "unknown"
        ok = step.get("ok") is True
        result_text = "" if step.get("result_summary") is None else str(step.get("result_summary"))
        rows.append(
            {
                "index": index,
                "phase": phase,
                "phase_class": PHASE_CLASS.get(phase, "tag"),
                "tool_name": str(step.get("tool_name") or "").strip(),
                "ok": ok,
                "ok_class": "tag tag-done" if ok else "tag tag-failed",
                "ok_text": "ok" if ok else "失败",
                "code": str(step.get("code") or "").strip(),
                "elapsed": fmt_ms(step.get("elapsed_ms")),
                "tokens": step.get("tokens"),
                "result_summary": result_text,
                "result_chars": len(result_text),
                "folded": len(result_text) > STEP_FOLD_CHARS,
                "arguments_summary": str(step.get("arguments_summary") or "").strip(),
            }
        )
    return rows


def scope_label(row: Mapping[str, Any]) -> str:
    """作用域的人话：群名 → 群 wx id → 「类型 scope N」（空名的群也要能读）。"""
    name = str(row.get("group_name") or "").strip()
    if name:
        return name
    wx_group_id = str(row.get("group_wx_id") or "").strip()
    if wx_group_id:
        return wx_group_id
    scope_type = str(row.get("scope_type") or "").strip() or "unknown"
    return scope_type + " scope " + str(row.get("scope_id"))


def usage_headline(usage: Mapping[str, Any]) -> str:
    """一行用量概览：总 token（入 / 出）· 步数 · 提案数。缺的段直接不写。"""
    parts: list[str] = []
    total = usage.get("total_tokens")
    if total is not None:
        text = "总 token " + _scalar_text(total)
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if prompt is not None or completion is not None:
            text += "（入 " + _scalar_text(prompt) + " / 出 " + _scalar_text(completion) + "）"
        parts.append(text)
    for key, word in (("steps", "步"), ("tool_calls", "次工具调用"), ("proposals", "条提案")):
        value = usage.get(key)
        if value is not None and not isinstance(value, bool):
            parts.append(_scalar_text(value) + " " + word)
    return " · ".join(parts)


def proposal_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """提案行：id / 动作 / 状态 / 目标对象 / 时间 / 理由预览。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        rationale = str(row.get("rationale") or "").strip()
        if len(rationale) > RATIONALE_PREVIEW_CHARS:
            rationale = rationale[: RATIONALE_PREVIEW_CHARS - 1] + "…"
        out.append(
            {
                "id": row.get("id"),
                "action_type": row.get("action_type") or "",
                "action_label": ACTION_LABELS.get(row.get("action_type"), row.get("action_type")),
                "status_label": REVIEW_STATUS_LABELS.get(row.get("review_status"), row.get("review_status")),
                "review_status": row.get("review_status") or "",
                "target_object_id": row.get("target_object_id"),
                "created_at": row.get("created_at"),
                "rationale_preview": rationale,
            }
        )
    return out


def _overview(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """卡片要的四个数：总 / 成功 / 受控终止 / 失败（另有排队与运行中）。"""
    by_status = {str(row.get("status") or ""): int(row.get("n") or 0) for row in rows}
    return {
        "total": sum(by_status.values()),
        "completed": by_status.get("completed", 0),
        "cancelled": by_status.get("cancelled", 0),
        "failed": by_status.get("failed", 0),
        "queued": by_status.get("queued", 0),
        "running": by_status.get("running", 0),
        "by_status": [{"status": key, "n": value} for key, value in sorted(by_status.items())],
    }


# ── 对外查询函数 ──────────────────────────────────────────────────────────
def list_runs(cfg: Any, *, page: int = 1, per_page: int = PER_PAGE, status: str = "") -> dict[str, Any]:
    """列表：一次查询取一页 + 一次概览查询；行内字段全部就绪（模板不再碰库）。"""
    size = max(1, int(per_page or PER_PAGE))
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        selected = status if status in STATUS_LABELS else None
        overview = _overview(_rows(conn, OVERVIEW_SQL))
        total = overview[selected or "total"]
        pages = max(1, (total + size - 1) // size)
        current = max(1, min(int(page or 1), pages))
        rows = _rows(conn, LIST_SQL, (selected, selected, size, (current - 1) * size))

    out_rows: list[dict[str, Any]] = []
    for row in rows:
        run_id = str(row.get("run_id") or "")
        step_count = row.get("step_count")
        if step_count is None:
            step_count = row.get("usage_steps")
        status = str(row.get("status") or "")
        period, _ = parse_json_object(row.get("time_range_json"), "time_range_json")
        out_rows.append(
            {
                "run_id": run_id,
                "window_from": iso_from_ms(period.get("start_ts_ms")),
                "window_to": iso_from_ms(period.get("end_ts_ms")),
                "run_short": short_run_id(run_id),
                "task": str(row.get("task") or "").strip(),
                "trigger": str(row.get("trigger") or ""),
                "status": status,
                "status_label": STATUS_LABELS.get(status, ""),
                "scope_label": scope_label(row),
                "scope_id": row.get("scope_id"),
                "scope_type": str(row.get("scope_type") or ""),
                "step_count": step_count,
                "proposal_count": row.get("proposal_count"),
                "total_tokens": row.get("total_tokens"),
                "reason": str(row.get("usage_reason") or ""),
                "created_at": row.get("created_at"),
                "started_at": row.get("started_at"),
                "finished_at": row.get("finished_at"),
                "duration_s": duration_seconds(row.get("started_at"), row.get("finished_at")),
            }
        )
    return {
        "rows": out_rows,
        "total": total,
        "page": current,
        "pages": pages,
        "per_page": size,
        "overview": overview,
        "status": selected or "",
    }


def run_detail(cfg: Any, run_id: str) -> dict[str, Any] | None:
    """详情：一次主查询 + 一次提案查询 + 三次 JSON 解析；run_id 不存在返回 None。"""
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        rows = _rows(conn, DETAIL_SQL, (str(run_id),))
        if not rows:
            return None
        proposals = proposal_rows(_rows(conn, PROPOSALS_SQL, (str(run_id),)))

    row = rows[0]
    usage, usage_error = parse_json_object(row.get("usage_json"), "usage_json")
    model_info, model_error = parse_json_object(row.get("model_info_json"), "model_info_json")
    time_range, range_error = parse_json_object(row.get("time_range_json"), "time_range_json")
    steps, steps_error = parse_steps(row.get("steps_json"))

    usage_items, usage_hidden = visible_items(usage, labels=USAGE_LABELS, order=USAGE_ORDER)
    model_items, model_hidden = visible_items(model_info, labels=MODEL_LABELS, order=MODEL_ORDER)
    status = str(row.get("status") or "")
    run_id_text = str(row.get("run_id") or "")
    return {
        "run_id": run_id_text,
        "run_short": short_run_id(run_id_text),
        "trigger": str(row.get("trigger") or ""),
        "status": status,
        "status_label": STATUS_LABELS.get(status, ""),
        "scope_id": row.get("scope_id"),
        "scope_type": str(row.get("scope_type") or ""),
        "scope_label": scope_label(row),
        "charter_version": str(row.get("charter_version") or ""),
        "task_description": str(row.get("task_description") or "").strip(),
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "duration_s": duration_seconds(row.get("started_at"), row.get("finished_at")),
        "window_from": iso_from_ms(time_range.get("start_ts_ms")),
        "window_to": iso_from_ms(time_range.get("end_ts_ms")),
        "time_range_error": range_error,
        "provider": str(model_info.get("provider") or ""),
        "model_id": str(model_info.get("model_id") or ""),
        "model_items": model_items,
        "model_hidden": model_hidden,
        "model_error": model_error,
        "usage_items": usage_items,
        "usage_hidden": usage_hidden,
        "usage_error": usage_error,
        "usage_headline": usage_headline(usage),
        "usage_total_tokens": usage.get("total_tokens"),
        "usage_reason": str(usage.get("reason") or ""),
        "steps": step_rows(steps),
        "steps_count": len(steps),
        "steps_error": steps_error,
        "summary": str(row.get("summary") or "").strip(),
        "proposals": proposals,
        "proposal_count": len(proposals),
    }


__all__ = [
    "AdminDataError",
    "METRIC_KEYS",
    "MODEL_LABELS",
    "MODEL_ORDER",
    "OVERVIEW_SQL",
    "PER_PAGE",
    "PHASE_CLASS",
    "PROPOSALS_SQL",
    "RATIONALE_PREVIEW_CHARS",
    "RUN_SHORT_CHARS",
    "SECRET_MARKERS",
    "STATUS_LABELS",
    "STEP_FOLD_CHARS",
    "USAGE_LABELS",
    "USAGE_ORDER",
    "duration_seconds",
    "fmt_ms",
    "is_hidden_key",
    "is_metric_key",
    "is_secret_key",
    "iso_from_ms",
    "list_runs",
    "parse_json_object",
    "parse_steps",
    "proposal_rows",
    "run_detail",
    "scope_label",
    "short_run_id",
    "step_rows",
    "usage_headline",
    "visible_items",
]
