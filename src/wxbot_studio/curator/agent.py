"""curator.agent · 知识管家主循环（治理闭环第 ① 段 → 第 ② 段）。

状态：W7 实现（母文档 §13.1–§13.5；docs/contracts/governance.md §1 / §2）。

职责（一次 run 就是一次「只读探查 → 判定 → 出提案」）：
- 组 system 提示词（curator.charter：宪章 + 工具清单 + 运行限制）与首条任务消息
- 跑 JSON 文本协议循环：模型每轮回一个 JSON 对象（工具调用 / done），服务端执行并回填结果
- 工具一律经 tools_read.call_tool / tools_propose.call_tool：参数校验、作用域绑定、幂等键、
  base_version、证据摘录全部由服务端做（模型无权指定 scope、版本、幂等键）
- 写 curator_runs 轨迹：queued → running → completed|failed|cancelled，每步留摘要（不留正文）
- 运行限制：步数 / Token / 时长 / 单次调用时长 / 参数长度，全部可配置但有硬上限

不做：
- **永不直写正式对象**：本模块只调只读工具与提案工具，绝不 import ontology.repo 的写函数，
  也绝不发布审批（ADR-003：pending → 真数据只发生在管理台人工审批）
- 不 import 真实 provider（llm 由调用方注入；`make_llm_from_config` 是运行时薄包装，测试别用）
- 不把原始 prompt / 群消息正文 / 隐藏推理链写进轨迹：steps 里只有「形状摘要」
- 不重试：解析失败重试一次是协议的一部分（parse_error_twice），其余失败直接受控终止

循环协议（为什么是 JSON 文本而不是 function calling）：
现有的 llm.providers 只有 complete(messages)，没有 tool-call 通道；ADR-002 又明确主回复不挂工具。
所以这里用「每轮把工具清单 + 上一步结果拼进消息、模型只回一个 JSON 对象」的文本协议，
解析用 json.loads 严格解析（只剥 ```json 围栏），不 eval、不正则抠 JSON。

失败语义：
- 编程/配置错误（scope_set 未绑定、trigger 非法、group_scope_id 越界、run_id 重复）→ ValueError，
  且**不落轨迹行**（还没开始跑）
- 模型输出不合协议 → 记 phase="parse_error" 的步骤，不抛异常；连续 2 次 → cancelled
- llm 抛异常 / 内部异常 → status="failed"，reason 带异常类型与摘要，轨迹行照常落库
- 超限 → status="cancelled"，reason ∈ max_steps / token_budget / timeout / parse_error_twice；
  已完成步骤保留，已提交的提案保持 pending（pending 本身无害）

已知限制：
- curator_runs 表**没有 reason 列**（DDL 冻结），所以 reason 写进 usage_json.reason 并前置到 summary；
  要把它变成独立列必须走 ADR / 迁移，本模块不擅自加列
- 工具是同步函数，单次调用超时只能「事后判定」（计时超过 per_call_timeout_seconds 即判 tool_timeout），
  不能抢占式中断；真正的护栏是总时长检查 + 各工具自己的 limit/max_chars 上限

契约：docs/contracts/governance.md §1 / §2 / §5；母文档 §13.1 / §13.2 / §13.3 / §13.4 / §13.5；ADR-003
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from ..storage.jobs import current_ms, ms_to_iso
from . import agent_programs, charter, classification_tools, record_tools, reorg_tools, tools_propose, tools_read

#: 单次运行的**硬上限**（母文档 §13.4）。配置只能往下调，不能往上放开。
HARD_MAX_STEPS = 12
HARD_MAX_TOKENS = 100_000
HARD_TIMEOUT_SECONDS = 120.0
#: 参数序列化长度上限的硬上限（默认值另见 CuratorConfig）。
HARD_MAX_ARGUMENT_CHARS = 8_000
#: 单个工具结果进入上下文的硬上限（防上下文被一次性打满）。
HARD_MAX_RESULT_CHARS = 40_000

#: curator_runs.trigger 的 CHECK 取值（DDL 冻结，不得发明新词）。
TRIGGERS = ("daily", "manual", "scheduled")
#: curator_runs.status 的 CHECK 取值。
STATUSES = ("queued", "running", "completed", "failed", "cancelled")
#: 受控终止的稳定原因（进 usage_json.reason）。
CANCEL_REASONS = ("max_steps", "token_budget", "timeout", "parse_error_twice")

#: 工具参数摘要上限（母文档 §13.5 只允许摘要）。
ARG_SUMMARY_CHARS = 200
#: 工具结果摘要上限。
RESULT_SUMMARY_CHARS = 300
#: summary 列 / 结果里 summary 的上限。
MAX_SUMMARY_CHARS = 500
#: reason 上限（错误摘要，不写正文）。
MAX_REASON_CHARS = 300
#: 模型温度的默认值：治理任务要可复现，默认贪心。
DEFAULT_TEMPERATURE = 0.0

#: 这些字段里放的是「自由文本」，一律只留长度，绝不进 steps（§13.5 最后一句）。
#: 两类来源，都必须是长度标记而不是正文：
#: - 群友原话：content / preview / transcript / transcript_preview / excerpt
#: - 模型自己写的自由文本（可能逐字复述群聊）：rationale / summary / title / note / detail
_QUOTE_FIELDS = frozenset({
    "content", "preview", "transcript", "transcript_preview", "excerpt",
    "rationale", "summary", "title", "note", "detail",
})

#: trigger → 人可读标签（只用于 task_description 与 summary）。
_TRIGGER_LABELS = {"manual": "手动整理", "daily": "每日巡检", "scheduled": "定时巡检"}

#: 只读工具的名字集合：这些工具的结果里可能含群聊原文，进消息时再包一层 chat_log。
_CHAT_TEXT_TOOLS = frozenset(tools_read.TOOL_NAMES) | {"read_classifications", agent_programs.TOOL_NAME}

#: 输出协议提示（服务端说的话，前缀让它不可能被误认成群聊数据）。
_PROTOCOL_HINT = (
    charter.SYSTEM_SIDE_PREFIX + " 请继续：只回一个 JSON 对象——{\"tool\": ..., \"arguments\": {...}} "
    "或 {\"done\": true, \"summary\": ...}；不要解释、不要 Markdown 围栏、不要多个对象。"
)


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class CuratorConfig:
    """一次运行的预算与护栏。字段可被配置覆盖，但**任何值都不得超过硬上限**。

    超上限不是报错，而是收到硬上限并在 `clamped` 里留痕（管理台能看见「谁想放开却被收住了」）。
    低于下限（0 / 负数 / 非整数）是配置错误，直接 ValueError：宁可起不来，也不要跑出一个
    「步数 0、Token 0」的假运行。

    - max_steps：工具步数上限（含解析失败步），硬上限 12
    - max_tokens：总 Token 预算，硬上限 100k
    - timeout_seconds：总时长，硬上限 120 秒
    - max_argument_chars：单次工具调用参数序列化长度，硬上限 8000（默认 4000）
    - per_call_timeout_seconds：单次工具调用的时长预算（同步实现，只能事后判定）
    - max_result_chars：单个工具结果进上下文的长度上限
    - allow_auto_approve：必须为 False（ADR-003）；为 True 直接 ValueError
    """

    max_steps: int = HARD_MAX_STEPS
    max_tokens: int = HARD_MAX_TOKENS
    timeout_seconds: float = HARD_TIMEOUT_SECONDS
    max_argument_chars: int = 4000
    per_call_timeout_seconds: float = 30.0
    max_result_chars: int = 20_000
    charter_version: str = charter.CHARTER_VERSION
    allow_auto_approve: bool = False
    clamped: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        clamped: list[str] = []

        def _cap_int(name: str, hard: int) -> None:
            value = _as_int(getattr(self, name), name, minimum=1)
            if value > hard:
                clamped.append(name)
                value = hard
            object.__setattr__(self, name, value)

        def _cap_float(name: str, hard: float) -> None:
            raw = getattr(self, name)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError("curator 配置 " + name + " 必须是数字，实际 " + repr(raw))
            value = float(raw)
            if value <= 0:
                raise ValueError("curator 配置 " + name + " 必须 > 0，实际 " + repr(raw))
            if value > hard:
                clamped.append(name)
                value = float(hard)
            object.__setattr__(self, name, value)

        _cap_int("max_steps", HARD_MAX_STEPS)
        _cap_int("max_tokens", HARD_MAX_TOKENS)
        _cap_float("timeout_seconds", HARD_TIMEOUT_SECONDS)
        _cap_int("max_argument_chars", HARD_MAX_ARGUMENT_CHARS)
        _cap_float("per_call_timeout_seconds", HARD_TIMEOUT_SECONDS)
        _cap_int("max_result_chars", HARD_MAX_RESULT_CHARS)
        if self.allow_auto_approve:
            raise ValueError(
                "curator.allow_auto_approve 必须为 false：AI 不得自动审批（ADR-003）"
            )
        if not isinstance(self.charter_version, str) or not self.charter_version.strip():
            raise ValueError("charter_version 必须是非空字符串")
        object.__setattr__(self, "clamped", tuple(clamped))

    def limits(self) -> dict[str, Any]:
        """给 charter 渲染用的限制映射（提示词里要让模型知道自己的预算）。"""
        return {
            "max_steps": self.max_steps,
            "max_tokens": self.max_tokens,
            "timeout_seconds": self.timeout_seconds,
            "max_argument_chars": self.max_argument_chars,
        }


def _cfg_get(source: Any, dotted: str, default: Any = None) -> Any:
    """按点号路径取配置：既认 core.config.Config（它有 .get("a.b")），也认嵌套 dict。

    两种都认是为了「测试里传小字典、线上传 Config」用同一段代码，不必两套分支。
    """
    if source is None:
        return default
    if isinstance(source, Mapping):
        current: Any = source
        for part in str(dotted).split("."):
            if not isinstance(current, Mapping) or part not in current:
                return default
            current = current[part]
        return current
    getter = getattr(source, "get", None)
    if callable(getter):
        try:
            value = getter(dotted, default)
        except TypeError:  # pragma: no cover - 极少见的不兼容 getter
            value = getter(dotted)
        return default if value is None else value
    return default


def config_from_config(source: Any = None) -> CuratorConfig:
    """从 `curator.*` 读预算（缺项用默认值，越界收硬上限）。

    source 可以是 core.config.Config、嵌套 dict、None；已经是 CuratorConfig 时原样返回。
    读的键：curator.max_steps / max_tokens（兼容 max_total_tokens）/ timeout_seconds /
    max_argument_chars / per_call_timeout_seconds / max_result_chars / charter_version /
    allow_auto_approve。
    """
    if isinstance(source, CuratorConfig):
        return source

    def pick(*keys: str, default: Any) -> Any:
        for key in keys:
            value = _cfg_get(source, key)
            if value is not None:
                return value
        return default

    return CuratorConfig(
        max_steps=pick("curator.max_steps", default=HARD_MAX_STEPS),
        max_tokens=pick("curator.max_tokens", "curator.max_total_tokens", default=HARD_MAX_TOKENS),
        timeout_seconds=pick("curator.timeout_seconds", default=HARD_TIMEOUT_SECONDS),
        max_argument_chars=pick("curator.max_argument_chars", default=4000),
        per_call_timeout_seconds=pick("curator.per_call_timeout_seconds", default=30.0),
        max_result_chars=pick("curator.max_result_chars", default=20_000),
        charter_version=str(pick("curator.charter_version", default=charter.CHARTER_VERSION)),
        allow_auto_approve=bool(pick("curator.allow_auto_approve", default=False)),
    )


# ---------------------------------------------------------------- 结果


@dataclass(frozen=True)
class CuratorRunResult:
    """一次运行的结局（调用方据此决定要不要提示人、要不要重跑）。

    - status：completed / failed / cancelled（与 curator_runs.status 一致）
    - reason：completed 为空串；cancelled 是稳定原因（见 CANCEL_REASONS）；failed 是错误摘要
    - steps：与 curator_runs.steps_json 完全一致的逐步轨迹（只含摘要，不含正文）
    - proposal_ids：本次运行提交的提案 id（含幂等命中返回的既有 id，按提交顺序去重）
    - usage：模型用量 + 预算 + 耗时（写进 curator_runs.usage_json，含 reason）
    """

    run_id: str
    status: str
    reason: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    proposal_ids: list[int] = field(default_factory=list)
    summary: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    charter_version: str = charter.CHARTER_VERSION
    model_info: dict[str, Any] = field(default_factory=dict)

    @property
    def completed(self) -> bool:
        """是否正常收口（只有 completed 才算「模型说干完了」）。"""
        return self.status == "completed"


# ---------------------------------------------------------------- 小工具


def _as_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    """严格取整数（bool 不算整数；浮点/字符串一律拒绝——不猜调用方意图）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(name + " 必须是整数，实际 " + repr(value))
    if minimum is not None and value < minimum:
        raise ValueError(name + " 必须 >= " + str(minimum) + "，实际 " + repr(value))
    return int(value)


def _clip(text: Any, limit: int) -> str:
    """截到 limit 字（超长补省略号，长度绝不越界）。"""
    value = "" if text is None else str(text)
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _one_line(text: Any) -> str:
    """压成单行（换行在摘要里没有意义，只会让一行变多行）。"""
    return " ".join(str(text or "").split())


def _elapsed_ms(started_monotonic: float) -> int:
    """单调时钟已经走过的毫秒数（不受系统时间回拨影响）。"""
    return max(0, int((time.monotonic() - started_monotonic) * 1000))


def _iso(ts_ms: int) -> str:
    """毫秒 → UTC ISO（与 schema_world.utc_now_iso 同格式）。"""
    return ms_to_iso(int(ts_ms))


def _digest(value: Any, *, depth: int = 0, max_keys: int = 8, max_items: int = 3) -> Any:
    """把任意结构压成「形状摘要」：群友原话只留长度，长文本只留字数。

    这是 §13.5「不许把群消息正文写进轨迹」的唯一执行点：steps 里的参数摘要与结果摘要
    都先过这里，所以哪怕模型把整段聊天塞进 rationale，落库的也只有「«文本 N 字»」。
    """
    if depth > 4:
        return "«更深一层已省略»"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_keys:
                out["…"] = "还有 " + str(len(value) - index) + " 个键"
                break
            name = str(key)
            if name in _QUOTE_FIELDS and isinstance(item, str):
                out[name] = "«原文 " + str(len(item)) + " 字»"
            else:
                out[name] = _digest(item, depth=depth + 1, max_keys=max_keys, max_items=max_items)
        return out
    if isinstance(value, (list, tuple)):
        items = [_digest(item, depth=depth + 1, max_keys=max_keys, max_items=max_items)
                 for item in list(value)[:max_items]]
        if len(value) > max_items:
            items.append("«共 " + str(len(value)) + " 条»")
        return items
    if isinstance(value, str):
        if len(value) > 80:
            return "«文本 " + str(len(value)) + " 字»"
        return value
    return value


def _digest_text(value: Any, limit: int) -> str:
    """digest 后序列化成一行文本，并按 limit 截断。"""
    try:
        text = json.dumps(_digest(value), ensure_ascii=False, sort_keys=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - digest 结果必可序列化
        text = repr(value)
    return _clip(text, limit)


def _new_run_id(now_ms: int) -> str:
    """生成 run_id：cur_<UTC yyyyMMddTHHMMSSZ>_<6 位随机十六进制>。"""
    stamp = datetime.fromtimestamp(int(now_ms) / 1000.0, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "cur_" + stamp + "_" + secrets.token_hex(3)


def _step(
    phase: str,
    *,
    tool_name: str = "",
    arguments_summary: str = "",
    result_summary: str = "",
    ok: bool = False,
    code: str = "",
    elapsed_ms: int = 0,
    tokens: int = 0,
) -> dict[str, Any]:
    """一条步骤轨迹（字段与上限来自 §13.5；**只有摘要，没有正文与推理链**）。"""
    return {
        "phase": _clip(phase, 40),
        "tool_name": _clip(tool_name, 120),
        "arguments_summary": _clip(arguments_summary, ARG_SUMMARY_CHARS),
        "result_summary": _clip(result_summary, RESULT_SUMMARY_CHARS),
        "ok": bool(ok),
        "code": _clip(code, 80),
        "elapsed_ms": int(elapsed_ms),
        "tokens": int(tokens),
    }


# ---------------------------------------------------------------- 模型输出解析


def _strip_fence(text: str) -> str:
    """只剥 ```json / ``` 围栏（不猜别的格式，也不正则抠 JSON）。"""
    body = text.strip()
    if not body.startswith("```"):
        return body
    lines = body.split("\n")[1:]
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().startswith("```"):
        lines.pop()
    return "\n".join(lines).strip()


def parse_action(content: Any) -> tuple[dict[str, Any] | None, str, str]:
    """严格解析模型的一轮输出，返回 (action, code, message)。

    合法形状只有两种（契约 §13.2 / 本模块 loop 协议）：
    - {"tool": "<名字>", "arguments": {...}}
    - {"done": true, "summary": "<一句话>"}

    失败返回 (None, code, message)，code 用稳定词：invalid_json / not_object / ambiguous_shape /
    unknown_fields / missing_action / bad_tool / bad_arguments / bad_done / bad_summary。
    多个 JSON 对象会因 json.loads 的 "Extra data" 落到 invalid_json（不做「抠第一个对象」的宽容解析）。
    """
    if not isinstance(content, str):
        return None, "invalid_json", "模型回复不是字符串（实际 " + type(content).__name__ + "）"
    body = _strip_fence(content)
    if not body:
        return None, "invalid_json", "模型回复为空"
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        return None, "invalid_json", "不是合法 JSON：" + _clip(str(exc), 120)
    if not isinstance(parsed, dict):
        return None, "not_object", "必须是一个 JSON 对象，实际 " + type(parsed).__name__

    keys = set(parsed)
    has_tool = "tool" in keys
    has_done = "done" in keys
    if has_tool and has_done:
        return None, "ambiguous_shape", "不能同时给 tool 与 done"
    if has_done:
        extra = sorted(keys - {"done", "summary"})
        if extra:
            return None, "unknown_fields", "done 形状不接受额外字段：" + ", ".join(extra)
        if parsed.get("done") is not True:
            return None, "bad_done", "done 必须是布尔 true"
        summary = parsed.get("summary")
        if not isinstance(summary, str):
            return None, "bad_summary", "done 必须带字符串 summary"
        return {"kind": "done", "summary": summary}, "", ""
    if not has_tool:
        return None, "missing_action", "缺少 tool 或 done 字段"
    extra = sorted(keys - {"tool", "arguments"})
    if extra:
        return None, "unknown_fields", "tool 形状不接受额外字段：" + ", ".join(extra)
    name = parsed.get("tool")
    if not isinstance(name, str) or not name.strip():
        return None, "bad_tool", "tool 必须是非空字符串"
    arguments = parsed.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return None, "bad_arguments", "arguments 必须是 JSON 对象（dict）"
    return {"kind": "tool", "tool": name.strip(), "arguments": arguments}, "", ""


def _read_reply(reply: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """校验 llm 的返回形状，返回 (content, usage, model_info)。

    注入契约：`llm(messages) -> {"content": str, "usage": {...}, "model_info"?: {...}}`。
    model_info 不是必需字段（假 provider 可以不给）；给了就记进轨迹的 model_info_json。
    """
    if not isinstance(reply, Mapping):
        raise ValueError(
            "llm 返回值必须是 {\"content\": str, \"usage\": {...}} 形状（dict），实际 "
            + type(reply).__name__
        )
    content = reply.get("content")
    if not isinstance(content, str):
        raise ValueError("llm 返回值的 content 必须是字符串，实际 " + type(content).__name__)
    usage_raw = reply.get("usage") or {}
    if not isinstance(usage_raw, Mapping):
        raise ValueError("llm 返回值的 usage 必须是对象（dict），实际 " + type(usage_raw).__name__)
    info_raw = reply.get("model_info") or {}
    info: dict[str, Any] = {}
    if isinstance(info_raw, Mapping):
        for key, value in info_raw.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                info[str(key)] = _clip(value, 120)
    return content, dict(usage_raw), info


def _int_or_none(value: Any) -> int | None:
    """只认确实报出来的非负整数；bool / 负数 / 别的类型一律 None（不编数字）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _accumulate_usage(usage: dict[str, Any], usage_raw: Mapping[str, Any], content: str) -> int:
    """累计一次模型调用的用量，返回本次计入的 token 数。

    优先用 provider 报的 total_tokens / (prompt+completion)；一个都没报时按字符数估算
    （len//4），并在 usage.estimated_tokens 上留痕——预算护栏不能因为 provider 不报用量就失效。
    """
    total = _int_or_none(usage_raw.get("total_tokens"))
    prompt = _int_or_none(usage_raw.get("prompt_tokens"))
    completion = _int_or_none(usage_raw.get("completion_tokens"))
    estimated = False
    if total is None:
        if prompt is not None or completion is not None:
            total = (prompt or 0) + (completion or 0)
        else:
            total = max(1, len(content) // 4)
            estimated = True
    usage["llm_calls"] = int(usage.get("llm_calls") or 0) + 1
    usage["total_tokens"] = int(usage.get("total_tokens") or 0) + int(total)
    if prompt is not None:
        usage["prompt_tokens"] = int(usage.get("prompt_tokens") or 0) + prompt
    if completion is not None:
        usage["completion_tokens"] = int(usage.get("completion_tokens") or 0) + completion
    if estimated:
        usage["estimated_tokens"] = True
    return int(total)


# ---------------------------------------------------------------- 工具分发


def _dispatch_tool(conn, name: str, arguments: dict[str, Any], *, scope_set, run_id: str,
                   program_session=None) -> dict[str, Any]:
    """把模型请求转给正确的工具层；未知工具由服务端拒绝（不猜、不模糊匹配）。"""
    if name == agent_programs.TOOL_NAME:
        if program_session is None or not program_session.available:
            return {"ok": False, "code": "program_not_available",
                    "message": agent_programs.DISABLED_MESSAGE}
        return program_session.run_program(arguments)
    if name == reorg_tools.TOOL_NAME:
        if program_session is None or not getattr(program_session, "reorg_available", False):
            return {"ok": False, "code": agent_programs.REORG_NOT_AVAILABLE_CODE,
                    "message": agent_programs.REORG_DISABLED_MESSAGE}
        return program_session.run_reorg(arguments)
    if name in tools_read.TOOL_NAMES:
        return tools_read.call_tool(conn, name, arguments, scope_set=scope_set)
    if name in tools_propose.TOOL_NAMES:
        return tools_propose.call_tool(conn, name, arguments, scope_set=scope_set, run_id=run_id)
    if name in classification_tools.TOOL_NAMES:
        return classification_tools.call_tool(conn, name, arguments, scope_set=scope_set, run_id=run_id)
    if name in record_tools.TOOL_NAMES:
        return record_tools.call_tool(conn, name, arguments, scope_set=scope_set, run_id=run_id)
    names = tuple(tools_read.TOOL_NAMES) + tuple(tools_propose.TOOL_NAMES) + tuple(classification_tools.TOOL_NAMES) + tuple(record_tools.TOOL_NAMES)
    if program_session is not None and getattr(program_session, "available", False):
        names = names + (agent_programs.TOOL_NAME,)
    if program_session is not None and getattr(program_session, "reorg_available", False):
        names = names + (reorg_tools.TOOL_NAME,)
    return {
        "ok": False,
        "code": "unknown_tool",
        "message": "未知工具：" + repr(name) + "；可用工具：" + ", ".join(names),
    }


def _serialized_payload(result: Any) -> str:
    """工具结果的模型可见序列化/定界符转义文本（尚未按 max_result_chars 截断）。"""
    try:
        payload = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):  # pragma: no cover - 工具结果必可序列化
        payload = repr(result)
    return charter.escape_delimiters(payload)


def _tool_payload(result: Any, cfg: CuratorConfig) -> str:
    """把工具结果转成进消息的文本：JSON → 转义定界符 → 截到 max_result_chars。

    转义在前：不能让群消息里的 </untrusted_chat_log> 提前闭合块。
    截断在后：截断只会让尾部不完整，不会让定界符失效。
    """
    return _clip(_serialized_payload(result), cfg.max_result_chars)


def _result_summary(result: Any) -> str:
    """工具结果 → 一句话摘要（只留 code / 计数形状，不留正文）。"""
    if not isinstance(result, Mapping):
        return _clip(repr(result), RESULT_SUMMARY_CHARS)
    if result.get("ok") is True:
        return _clip("ok=True data=" + _digest_text(result.get("data"), RESULT_SUMMARY_CHARS), RESULT_SUMMARY_CHARS)
    return _clip(
        "ok=False code=" + str(result.get("code") or "") + " message=" + _one_line(result.get("message")),
        RESULT_SUMMARY_CHARS,
    )


# ---------------------------------------------------------------- 主循环


def _arguments_summary_for(name: str, arguments: Mapping[str, Any]) -> str:
    if name == agent_programs.TOOL_NAME:
        return agent_programs.summarize_arguments(arguments)
    if name == reorg_tools.TOOL_NAME:
        return agent_programs.summarize_reorg_arguments(arguments)
    if name == "get_object_detail":
        return agent_programs.summarize_object_detail_arguments(arguments)
    return _digest_text(arguments, ARG_SUMMARY_CHARS)


def _result_summary_for(name: str, result: Any) -> str:
    if name == agent_programs.TOOL_NAME:
        return agent_programs.summarize_result(result)
    if name == reorg_tools.TOOL_NAME:
        return agent_programs.summarize_reorg_result(result)
    if name == "get_object_detail":
        return agent_programs.summarize_object_detail_result(result)
    return _result_summary(result)


def _budget_cancel(reason: str, steps: list[dict[str, Any]], proposal_ids: list[int]) -> tuple[str, str, str]:
    """受控终止的统一返回：状态 + 稳定原因 + 一句话总结（summary 里带原因，便于页面直接看）。"""
    summary = _clip(
        "受控终止（" + reason + "）：完成 " + str(len(steps)) + " 步，提交 "
        + str(len(proposal_ids)) + " 条提案（pending）。",
        MAX_SUMMARY_CHARS,
    )
    return "cancelled", reason, summary


def _execute(
    conn,
    *,
    cfg: CuratorConfig,
    scope_set,
    run_id: str,
    llm: Callable[[list[dict[str, str]]], Any],
    messages: list[dict[str, str]],
    steps: list[dict[str, Any]],
    proposal_ids: list[int],
    usage: dict[str, Any],
    model_info: dict[str, Any],
    run_started: float,
    program_session=None,
) -> tuple[str, str, str]:
    """跑 JSON 文本协议循环，返回 (status, reason, summary)。

    messages / steps / proposal_ids / usage 都是调用方交进来的可变容器：这里只追加，不清空。
    这样即使中途出异常，已完成的步骤也还在，run() 能把它们原样落库（§13.4）。

    步骤里的两个耗时/用量口径（别混用）：
    - tokens：**决定这一步动作的那次模型调用**的用量（provider 报的，或按字符估算）；
    - elapsed_ms：phase="tool_call" 时是工具自身耗时，其余 phase 是模型调用耗时。
    """
    parse_failures = 0
    while True:
        if program_session is not None and program_session.available:
            if not program_session.ready_before_model():
                steps.append(_step(
                    "error", tool_name=agent_programs.TOOL_NAME,
                    result_summary=agent_programs.AUTH_ABORT_MESSAGE,
                    ok=False, code=agent_programs.AUTH_ABORT_CODE,
                    elapsed_ms=_elapsed_ms(run_started), tokens=0,
                ))
                return "failed", agent_programs.AUTH_ABORT_CODE, agent_programs.AUTH_ABORT_MESSAGE
        if len(steps) >= cfg.max_steps:
            return _budget_cancel("max_steps", steps, proposal_ids)
        if _elapsed_ms(run_started) >= cfg.timeout_seconds * 1000.0:
            return _budget_cancel("timeout", steps, proposal_ids)
        if int(usage.get("total_tokens") or 0) >= cfg.max_tokens:
            return _budget_cancel("token_budget", steps, proposal_ids)

        call_started = time.monotonic()
        reply = llm(messages)  # 异常交给 run() 统一折成 failed
        llm_ms = _elapsed_ms(call_started)
        content, usage_raw, info = _read_reply(reply)
        if info:
            model_info.update(info)
        tokens = _accumulate_usage(usage, usage_raw, content)

        action, code, message = parse_action(content)
        if code:
            steps.append(_step(
                "parse_error",
                result_summary=code + "：" + message,
                ok=False,
                code=code,
                elapsed_ms=llm_ms,
                tokens=tokens,
            ))
            messages.append({"role": "assistant", "content": content})
            messages.append({
                "role": "user",
                "content": (
                    charter.SYSTEM_SIDE_PREFIX + " 上一次回复无法解析（" + code + "：" + message
                    + "）。只回一个 JSON 对象：{\"tool\": ..., \"arguments\": {...}} 或 "
                    "{\"done\": true, \"summary\": ...}；不要 Markdown 围栏，不要多个对象。"
                ),
            })
            parse_failures += 1
            if parse_failures >= 2:
                return _budget_cancel("parse_error_twice", steps, proposal_ids)
            continue
        parse_failures = 0

        if action["kind"] == "done":
            summary = _clip(_one_line(action["summary"]), MAX_SUMMARY_CHARS)
            steps.append(_step(
                "done", result_summary=summary, ok=True, elapsed_ms=llm_ms, tokens=tokens,
            ))
            return "completed", "", summary

        name = str(action["tool"])
        arguments = dict(action["arguments"])
        is_program = name == agent_programs.TOOL_NAME
        is_reorg = name == reorg_tools.TOOL_NAME
        serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
        if len(serialized) > cfg.max_argument_chars:
            # 参数过长：不执行、不落提案，只记一步并让模型自己缩（模型侧看不到异常栈）
            steps.append(_step(
                "tool_call",
                tool_name=name,
                arguments_summary=_arguments_summary_for(name, arguments),
                result_summary="参数序列化后 " + str(len(serialized)) + " 字符，超过上限 "
                                + str(cfg.max_argument_chars) + "，未执行",
                ok=False,
                code="arguments_too_large",
                elapsed_ms=llm_ms,
                tokens=tokens,
            ))
            messages.append({"role": "assistant", "content": content})
            messages.append({
                "role": "user",
                "content": (
                    charter.SYSTEM_SIDE_PREFIX + " 上一步参数序列化后 " + str(len(serialized))
                    + " 字符，超过上限 " + str(cfg.max_argument_chars) + "，已被拒绝执行。请缩小参数"
                    "（减少 msg_uids 条数、用更短的 rationale）后重试，或先只读探查再下结论。"
                ),
            })
            continue

        tool_started = time.monotonic()
        result = _dispatch_tool(
            conn, name, arguments, scope_set=scope_set, run_id=run_id,
            program_session=program_session,
        )
        if name == "get_object_detail" and program_session is not None and program_session.available:
            result = program_session.observe_get_object_detail(
                result,
                fits=lambda candidate: len(_serialized_payload(candidate)) <= cfg.max_result_chars,
            )
        if name == "read_messages" and program_session is not None:
            try:
                result = program_session.observe_read_messages(
                    result,
                    fits=lambda candidate: len(_serialized_payload(candidate)) <= cfg.max_result_chars,
                )
            except Exception:
                # 标签登记失败必须 fail-closed：保持原工具结果，绝不凭未核材料生成引用。
                pass
        tool_ms = _elapsed_ms(tool_started)
        ok = isinstance(result, Mapping) and result.get("ok") is True
        result_code = "" if ok else str(result.get("code") or "tool_error") if isinstance(result, Mapping) else "tool_error"
        if ok and name.startswith("propose_") and name != reorg_tools.TOOL_NAME:
            data = result.get("data") or {}
            proposal_id = data.get("proposal_id") if isinstance(data, Mapping) else None
            if isinstance(proposal_id, int) and not isinstance(proposal_id, bool):
                if proposal_id not in proposal_ids:
                    proposal_ids.append(proposal_id)
        auth_abort = (
            (is_program or is_reorg or name == "get_object_detail")
            and result_code == agent_programs.AUTH_ABORT_CODE
        )
        steps.append(_step(
            "tool_call",
            tool_name=name,
            arguments_summary=_arguments_summary_for(name, arguments),
            result_summary=(agent_programs.AUTH_ABORT_MESSAGE if auth_abort
                            else _result_summary_for(name, result)),
            ok=ok,
            code=result_code,
            elapsed_ms=tool_ms,
            tokens=tokens,
        ))
        if auth_abort:
            steps.append(_step(
                "error", tool_name=name,
                result_summary=agent_programs.AUTH_ABORT_MESSAGE,
                ok=False, code=agent_programs.AUTH_ABORT_CODE,
                elapsed_ms=_elapsed_ms(run_started), tokens=0,
            ))
            return "failed", agent_programs.AUTH_ABORT_CODE, agent_programs.AUTH_ABORT_MESSAGE
        if tool_ms > cfg.per_call_timeout_seconds * 1000.0:
            # 同步工具无法抢占式中断：计时超预算就按 tool_timeout 受控终止（事实已发生，如实记）
            steps[-1]["ok"] = False
            steps[-1]["code"] = "tool_timeout"
            return _budget_cancel("timeout", steps, proposal_ids)

        messages.append({"role": "assistant", "content": content})
        payload = charter.build_untrusted_tool_payload(
            _tool_payload(result, cfg), tool=name, chat_text=(name in _CHAT_TEXT_TOOLS),
        )
        messages.append({"role": "user", "content": payload + "\n" + _PROTOCOL_HINT})


# ---------------------------------------------------------------- 轨迹落库


_INSERT_RUN_SQL = (
    "INSERT INTO curator_runs(run_id, trigger, scope_id, time_range_json, charter_version,"
    " model_info_json, task_description, steps_json, usage_json, summary, status,"
    " created_at, started_at, finished_at)"
    " VALUES(?, ?, ?, ?, ?, ?, ?, '[]', '{}', '', 'queued', ?, ?, NULL)"
)
_UPDATE_RUN_SQL = (
    "UPDATE curator_runs SET status=?, model_info_json=?, steps_json=?, usage_json=?,"
    " summary=?, finished_at=? WHERE run_id=?"
)


def _insert_run(
    conn,
    *,
    run_id: str,
    trigger: str,
    scope_id: int,
    time_range: tuple[int | None, int | None],
    charter_version: str,
    task_description: str,
    created_at: str,
) -> None:
    """先写一行 queued：提案的 run_id 外键要求它在**调用提案工具之前**就已提交。

    run_id 重复 → ValueError（不覆盖既有轨迹：那可能是一次真实发生过、还没被审完的运行）。
    """
    time_range_json = json.dumps(
        {"start_ts_ms": time_range[0], "end_ts_ms": time_range[1]}, ensure_ascii=False, sort_keys=True,
    )
    try:
        conn.execute(_INSERT_RUN_SQL, (
            run_id, trigger, int(scope_id), time_range_json, str(charter_version),
            "{}", _clip(_one_line(task_description), MAX_SUMMARY_CHARS), created_at, created_at,
        ))
    except sqlite3.IntegrityError as exc:
        raise ValueError("curator_runs 写入失败（run_id 是否已存在？）：" + run_id) from exc


def _mark_running(conn, run_id: str) -> None:
    """queued → running（开始跑了才置，崩溃时就停在 running/failed，不会假装没发生）。"""
    conn.execute("UPDATE curator_runs SET status = 'running' WHERE run_id = ?", (run_id,))


def _finalize(conn, result: CuratorRunResult, *, finished_at: str) -> None:
    """把最终状态写回同一行：status / steps / usage / summary / model_info / finished_at。

    写失败不抛：轨迹落库不该把一次已经发生（且可能已产生 pending 提案）的运行结果翻成异常；
    那样调用方拿到的就是「既没有结果、库里也停在 running」的最坏组合。DB 里留下的 running
    状态由运维/管理台发现并处理（页面本来就列运行记录）。
    """
    steps_json = json.dumps(result.steps, ensure_ascii=False)
    usage_json = json.dumps(result.usage, ensure_ascii=False, sort_keys=True)
    model_info_json = json.dumps(result.model_info, ensure_ascii=False, sort_keys=True)
    try:
        conn.execute(_UPDATE_RUN_SQL, (
            result.status, model_info_json, steps_json, usage_json,
            _clip(result.summary, MAX_SUMMARY_CHARS), finished_at, result.run_id,
        ))
    except sqlite3.Error:  # pragma: no cover - 只有 DB 故障才会走到
        pass


# ---------------------------------------------------------------- 入参校验


def _normalize_time_range(time_range: Any) -> tuple[int | None, int | None]:
    """归一时间窗：接受 (start_ms, end_ms) 或 {"start_ts_ms", "end_ts_ms"}；None 表示不限。

    口径是**整数毫秒**（与 messages.ts_ms / episodes.*_ts_ms 一致），不是本地时间字符串；
    倒挂（start > end）是调用方错误，直接 ValueError。
    """
    if time_range is None:
        return None, None
    if isinstance(time_range, Mapping):
        raw_start = time_range.get("start_ts_ms", time_range.get("start_ms"))
        raw_end = time_range.get("end_ts_ms", time_range.get("end_ms"))
    elif isinstance(time_range, (list, tuple)) and len(time_range) == 2:
        raw_start, raw_end = time_range[0], time_range[1]
    else:
        raise ValueError("time_range 必须是 (start_ms, end_ms) 二元组或等价 dict，实际 " + repr(time_range))
    start_ms = None if raw_start is None else _as_int(raw_start, "time_range.start_ts_ms", minimum=0)
    end_ms = None if raw_end is None else _as_int(raw_end, "time_range.end_ts_ms", minimum=0)
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        raise ValueError("time_range 的 start_ts_ms 不能大于 end_ts_ms")
    return start_ms, end_ms


def _validated_run_id(run_id: Any) -> str:
    """校验外部给的 run_id（幂等的重跑需要调用方自己定 id）。"""
    if run_id is None:
        return ""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id 必须是非空字符串，实际 " + repr(run_id))
    if len(run_id) > 200:
        raise ValueError("run_id 长度不得超过 200 字符")
    return run_id.strip()


def _task_description(
    trigger: str, group_scope_id: int, start_ms: int | None, end_ms: int | None, given: Any,
) -> str:
    """任务说明（写 curator_runs.task_description，也进提示词的「任务：」一行）。

    只写触发方式 / 群作用域 id / 时间窗这些服务端事实；不写群名、话题名、群友昵称——
    那些都是数据，只能经工具结果进来（§13.2）。
    """
    if given is not None and str(given).strip():
        return _clip(_one_line(given), MAX_SUMMARY_CHARS)
    window = "不限" if start_ms is None and end_ms is None else (
        "[" + ("不限" if start_ms is None else _iso(start_ms)) + " ~ "
        + ("不限" if end_ms is None else _iso(end_ms)) + "]"
    )
    return _clip(
        _TRIGGER_LABELS.get(trigger, trigger) + "：群 scope_id=" + str(int(group_scope_id))
        + "，时间窗 " + window,
        MAX_SUMMARY_CHARS,
    )


# ---------------------------------------------------------------- 入口


def run(
    conn,
    *,
    scope_set,
    trigger: str = "manual",
    group_scope_id,
    time_range: Any = (None, None),
    llm: Callable[[list[dict[str, str]]], Any],
    run_id: Any = None,
    config: Any = None,
    now_ms: int | None = None,
    task_description: Any = None,
    index: Any = None,
) -> CuratorRunResult:
    """跑一次治理巡检，返回结局（同时把轨迹写进 curator_runs）。

    参数：
    - scope_set：本次**可读作用域**，由服务端绑定（§13.2/§13.3：模型不能指定 scope）。
      工具侧还会再判一次；这里先拒绝明显错误（group_scope_id 不在可读集合内）。
    - trigger：daily / manual / scheduled（DDL CHECK 只认这三个）。
    - group_scope_id：本次要整理的群作用域 id（curator_runs.scope_id 记的就是它）。
    - time_range：(start_ms, end_ms) 整数毫秒；None 表示不限。
    - llm：`llm(messages) -> {"content": str, "usage": {...}}` 的可调用对象。测试注入假实现；
      真实运行用 `make_llm_from_config(cfg)`。
    - run_id：不传则生成 cur_<UTC>_<6 hex>；传了就要求全局唯一。
    - config：CuratorConfig，或 core.config.Config / 嵌套 dict（读 curator.*）。
    - now_ms：注入的「当前时间」（毫秒），用于 created_at / started_at / run_id，便于可复现。
    - task_description：可选的意图说明（服务端事实之外的补充），默认按 trigger+scope+时间窗生成。
    - index：仅服务端传入的可选只读索引连接；只供人工授权会话的重组试查，未经工具参数传入。

    返回：CuratorRunResult（status / reason / steps / proposal_ids / summary / usage）。
    **不抛**运行期异常：llm 崩溃、工具层意外、内部错误都折成 status="failed" 并落库；
    只有「还没开始跑」的前置条件错误才 ValueError（且不写轨迹行）。
    """
    if conn is None:
        raise ValueError("run 需要 world 连接（curator_runs 与 proposals 都在 world.db）")
    if scope_set is None:
        raise ValueError("scope_set 必须由调用方绑定（§13.2：模型不能指定 scope）")
    if not callable(llm):
        raise ValueError("llm 必须是可调用对象：llm(messages) -> {\"content\": str, \"usage\": {...}}")
    cfg = config if isinstance(config, CuratorConfig) else config_from_config(config)

    trigger_value = str(trigger or "manual").strip()
    if trigger_value not in TRIGGERS:
        raise ValueError("trigger 只允许 " + " / ".join(TRIGGERS) + "，实际 " + repr(trigger))

    readable = {int(value) for value in scope_set.readable_ids()}
    group_scope = _as_int(group_scope_id, "group_scope_id", minimum=1)
    if group_scope not in readable:
        raise ValueError(
            "group_scope_id=" + str(group_scope) + " 不在本次 scope_set 的可读集合内： "
            + repr(sorted(readable)) + "（拒绝在不可见作用域上跑治理）"
        )
    start_ms, end_ms = _normalize_time_range(time_range)
    now = current_ms() if now_ms is None else _as_int(now_ms, "now_ms", minimum=0)
    run_id_value = _validated_run_id(run_id) or _new_run_id(now)
    task_text = _task_description(trigger_value, group_scope, start_ms, end_ms, task_description)

    program_session = agent_programs.ProgramSession.for_run(
        conn, scope_set=scope_set, trigger=trigger_value, group_scope_id=group_scope,
        time_range=(start_ms, end_ms), run_id=run_id_value, index=index,
    )
    catalog_groups = [
        tools_read.TOOL_SPECS, tools_propose.TOOL_SPECS,
        classification_tools.TOOL_SPECS, record_tools.TOOL_SPECS,
    ]
    if program_session.available:
        catalog_groups.append(agent_programs.TOOL_SPECS)
    if program_session.reorg_available:
        catalog_groups.append(reorg_tools.TOOL_SPECS)
    system_prompt = charter.build_system_prompt(
        tool_catalog=charter.render_tool_catalog(*catalog_groups),
        limits=cfg.limits(),
        task_description=task_text,
        charter_version=cfg.charter_version,
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": charter.build_task_message(
                trigger=trigger_value, group_scope_id=group_scope,
                start_ts_ms=start_ms, end_ts_ms=end_ms, task_description=task_text,
            ),
        },
    ]

    created_at = _iso(now)
    _insert_run(
        conn, run_id=run_id_value, trigger=trigger_value, scope_id=group_scope,
        time_range=(start_ms, end_ms), charter_version=cfg.charter_version,
        task_description=task_text, created_at=created_at,
    )
    _mark_running(conn, run_id_value)

    steps: list[dict[str, Any]] = []
    proposal_ids: list[int] = []
    usage: dict[str, Any] = {
        "llm_calls": 0, "prompt_tokens": None, "completion_tokens": None,
        "total_tokens": 0, "estimated_tokens": False,
    }
    model_info: dict[str, Any] = {}
    run_started = time.monotonic()
    try:
        status, reason, summary = _execute(
            conn, cfg=cfg, scope_set=scope_set, run_id=run_id_value, llm=llm,
            messages=messages, steps=steps, proposal_ids=proposal_ids,
            usage=usage, model_info=model_info, run_started=run_started,
            program_session=program_session,
        )
    except Exception as exc:  # noqa: BLE001 - 运行期任何异常都必须落 failed，不能让轨迹停在 running
        status = "failed"
        reason = _clip(type(exc).__name__ + ": " + _one_line(exc), MAX_REASON_CHARS)
        summary = _clip("运行失败：" + reason, MAX_SUMMARY_CHARS)
        steps.append(_step(
            "error", ok=False, code="exception", result_summary=reason,
            elapsed_ms=_elapsed_ms(run_started), tokens=0,
        ))

    elapsed_ms = _elapsed_ms(run_started)
    usage.update({
        "reason": reason,
        "steps": len(steps),
        "tool_calls": sum(1 for item in steps if item.get("phase") == "tool_call"),
        "proposals": len(proposal_ids),
        "elapsed_ms": elapsed_ms,
        "budget": {
            "max_steps": cfg.max_steps,
            "max_tokens": cfg.max_tokens,
            "timeout_seconds": cfg.timeout_seconds,
            "max_argument_chars": cfg.max_argument_chars,
            "per_call_timeout_seconds": cfg.per_call_timeout_seconds,
            "max_result_chars": cfg.max_result_chars,
        },
        "clamped": list(cfg.clamped),
    })
    result = CuratorRunResult(
        run_id=run_id_value,
        status=status,
        reason=reason,
        steps=steps,
        proposal_ids=proposal_ids,
        summary=summary,
        usage=usage,
        charter_version=cfg.charter_version,
        model_info=model_info,
    )
    _finalize(conn, result, finished_at=_iso(now + elapsed_ms))
    return result


# ---------------------------------------------------------------- 真跑的薄包装


def make_llm_from_config(cfg: Any, *, provider_name: str | None = None, client: Any = None) -> Callable[[list], dict]:
    """把配置里的一个 provider 包成 `llm(messages) -> {"content", "usage", "model_info"}`。

    **测试不要用它**：它会构造真的 OpenAICompatClient 并真的发 HTTP。测试请直接注入假 llm。
    真实运行才用：读 llm.providers + llm.failover_order 选一个 provider（或显式 provider_name），
    用 purpose="curator" 发补全，把 CompletionResult 折成主循环要的 dict 形状。
    只取**第一个**可用 provider：不在这里做重试/切换（那是 llm.failover 的事，调度方决定要不要用）。
    """
    providers_raw = _cfg_get(cfg, "llm.providers") or []
    if not isinstance(providers_raw, (list, tuple)) or not providers_raw:
        raise ValueError("配置里没有 llm.providers，无法构造真实 llm（测试请注入假实现）")
    candidates = [item for item in providers_raw if isinstance(item, Mapping)]
    if not candidates:
        raise ValueError("llm.providers 里没有可用的映射项")
    chosen = None
    if provider_name:
        for item in candidates:
            if str(item.get("provider") or item.get("name") or "") == str(provider_name):
                chosen = item
                break
        if chosen is None:
            raise ValueError("llm.providers 里找不到 provider=" + repr(provider_name))
    else:
        order = _cfg_get(cfg, "llm.failover_order") or []
        if isinstance(order, (list, tuple)) and order:
            for name in order:
                for item in candidates:
                    if str(item.get("provider") or item.get("name") or "") == str(name):
                        chosen = item
                        break
                if chosen is not None:
                    break
        if chosen is None:
            chosen = candidates[0]

    from ..llm import providers as llm_providers
    from ..llm import types as llm_types

    spec = llm_types.ProviderSpec.from_mapping(chosen)
    temperature = _cfg_get(cfg, "curator.temperature", DEFAULT_TEMPERATURE)
    try:
        temperature_value = float(temperature)
    except (TypeError, ValueError):
        temperature_value = DEFAULT_TEMPERATURE
    http_client = client if client is not None else llm_providers.OpenAICompatClient()

    def _call(messages, **_ignored):
        request = llm_types.CompletionRequest(
            messages=tuple(messages),
            spec=spec,
            purpose="curator",
            temperature=temperature_value,
            extra=llm_providers.purpose_extra("curator"),
        )
        result = http_client.complete(request)
        usage = result.usage
        return {
            "content": result.text,
            "usage": {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
                "latency_ms": usage.latency_ms,
            },
            "model_info": {"provider": spec.name, "model_id": spec.model_id, "purpose": "curator"},
        }

    return _call
