"""llm.failover · 故障转移链（含超窗规则）。

状态：W3 实现（母文档 §11.2；docs/contracts/llm-provider.md §4）。

职责：
- 按配置的 `order` 依次尝试 provider；每次尝试记 provider / model / 起始时钟 / 耗时 /
  失败原因码 / 用量，`attempts` 供 TurnTrace 落盘
- 可切换错误（ProviderUnavailable / ProviderBadResponse）→ 记一次失败、熔断计数 +1、换下一个
- 熔断器 open 的 provider 不发请求，直接记 `breaker_open` 跳过（不把时间花在已知挂掉的目标上）
- 整条链都失败抛 NoProviderAvailable，`detail["attempts"]` 带完整尝试记录
- `rebuild` 钩子可注入：切换 provider 后由上层（context.compiler）按新模型重编译上下文；
  默认实现只把 spec 换成新 provider（消息原样），因为本层不拥有编译逻辑

超窗规则（owner 决策「超窗靠报错，不静默裁剪」的具体实现）：
- 抛 ContextWindowExceeded 时**绝不裁剪输入后重试**，也绝不用同一/更小窗口再试一次；
- 按配置顺序跳过所有同等或更小窗口，继续查找严格大于已超窗窗口的 provider；
- 后续候选仍受这个下限（floor）约束。没有可用的更大窗口时保留超窗结果。

不做：
- 不在本层重新编译上下文（需要 context.compiler；要重编译就注入 `rebuild`）
- 不重试同一个 provider（重试策略留给熔断器的 half-open 试探与上层编排）
- 不裁剪 messages、不估算 token、不改温度等生成参数
- 不记账（UsageRecorder 的事）、不落盘、不 sleep

契约：母文档 §11.2；docs/contracts/llm-provider.md §4/§6；ADR-002 §9
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from ..core import events
from .breaker import CircuitBreaker
from .providers import OpenAICompatClient
from .types import (
    CallCancelled,
    CompletionRequest,
    CompletionResult,
    ContextWindowExceeded,
    LLMClient,
    NoProviderAvailable,
    ProviderBadResponse,
    ProviderSpec,
    ProviderUnavailable,
    Usage,
)

#: 原因码。前四个直接来自错误类的 code（便于跨模块对齐），breaker_open 是本层新增的跳过原因。
REASON_PROVIDER_UNAVAILABLE = ProviderUnavailable.code      # "provider_unavailable"
REASON_PROVIDER_BAD_RESPONSE = ProviderBadResponse.code     # "provider_bad_response"
REASON_CONTEXT_WINDOW_EXCEEDED = ContextWindowExceeded.code  # "context_window_exceeded"
REASON_BREAKER_OPEN = "breaker_open"


def observed_call(invoke, request):
    """Log one real invocation, including attempts that fail before a later service succeeds."""
    spec = request.spec
    source = {"router": "规划", "reply": "主回复"}.get(request.purpose, "模型")
    size = sum(len(m["content"]) for m in request.messages if isinstance(m.get("content"), str))
    events.emit(source, "请求模型，等待返回", metrics={
        "服务":spec.name, "模型":spec.model_id, "消息":len(request.messages), "输入字数":size})
    start = time.monotonic()
    try:
        result = invoke(request)
    except Exception as exc:
        message = ("输入超出窗口" if isinstance(exc, ContextWindowExceeded)
                   else "模型返回格式异常" if isinstance(exc, ProviderBadResponse) else "模型请求失败")
        events.emit(source, message, level="ERROR", metrics={"服务":spec.name, "耗时":events.elapsed(start)})
        raise
    events.emit(source, "模型已返回" if result else "模型未返回结果", level="INFO" if result else "ERROR",
                metrics={"服务":spec.name, "耗时":events.elapsed(start), **events.model_metrics(result)})
    return result


def _monotonic() -> float:
    """默认时钟：单调，用来算耗时与排序；要墙上时间请注入 time.time。"""
    return time.monotonic()


def _usage_trace(usage: Usage) -> dict[str, Any]:
    """用量摘要（可 JSON 化，None 原样保留，不当 0）。"""
    return {
        "provider": usage.provider,
        "model_id": usage.model_id,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "latency_ms": usage.latency_ms,
    }


def _error_usage(exc) -> dict[str, int]:
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    raw = detail.get("usage")
    if not isinstance(raw, Mapping):
        return {}
    return {
        key: value for key, value in raw.items()
        if key in ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
        and type(value) is int and value >= 0
    }


@dataclass(frozen=True)
class Attempt:
    """一次尝试或一次跳过决策。`sent=False` 表示根本没发请求（熔断 open / 超窗拦截）。"""

    provider: str
    model_id: str
    ok: bool
    #: 失败原因码（成功为 None）；取值见 REASON_*。
    reason_code: str | None = None
    #: 错误类的 code（与 reason_code 一致，单独留字段便于和原始异常对齐）。
    error_code: str = ""
    #: 截断后的错误摘要（不含密钥）。
    message: str = ""
    sent: bool = True
    started_at: float | None = None
    latency_ms: int | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)
    #: 是否真的把完整请求发给了服务（连接失败/预检跳过为 False；旧调用方可不填）。
    executed: bool | None = None
    #: 流式未完成正文/推理是否被丢弃（临时输出不作为结果）。
    temporary: bool = False
    #: 失败尝试的用量是否可能不完整；None 字段仍是未知，不落成 0。
    partial_usage: bool = False
    #: 被丢弃的临时正文字符数（不保存/不返回半截正文）。
    discarded_chars: int | None = None
    #: 细分失败原因（connect_timeout / first_response_timeout / stream_stall_timeout /
    #: total_timeout / stream_interrupted / bad_chunk_json / rate_limited 等）。
    failure_kind: str = ""
    #: 本次尝试的分项耗时（connect_ms / headers_ms / first_response_ms / first_token_ms /
    #: stall_ms / total_ms / chunks / heartbeats / completed）。
    timings: Mapping[str, Any] = field(default_factory=dict)
    #: 本次尝试实际使用的分维时限配置（秒）。
    timeouts: Mapping[str, Any] = field(default_factory=dict)

    def to_trace(self) -> dict[str, Any]:
        timings = dict(self.timings)
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "ok": self.ok,
            "sent": self.sent,
            "reason_code": self.reason_code,
            "error_code": self.error_code,
            "message": self.message,
            "started_at": self.started_at,
            "latency_ms": self.latency_ms,
            "usage": dict(self.usage),
            "executed": self.sent if self.executed is None else self.executed,
            "temporary": self.temporary,
            "partial_usage": self.partial_usage,
            "discarded_chars": self.discarded_chars,
            "failure_kind": self.failure_kind,
            "timings": timings,
            "timeouts": dict(self.timeouts),
            # 常用分项也放顶层，现有 recording / trace 消费方不必了解嵌套结构。
            "connect_ms": timings.get("connect_ms"),
            "first_response_ms": timings.get("first_response_ms"),
            "first_token_ms": timings.get("first_token_ms"),
            "stall_ms": timings.get("stall_ms"),
            "total_ms": timings.get("total_ms", self.latency_ms),
        }


def _error_extra(exc: Exception) -> dict[str, Any]:
    """从错误 detail 提取结构化诊断；所有字段向后兼容，缺失不编造。"""
    detail = exc.detail if isinstance(getattr(exc, "detail", None), Mapping) else {}
    executed = detail.get("executed")
    timings = detail.get("timings")
    timeouts = detail.get("timeouts")
    discarded = detail.get("discarded_chars")
    return {
        "executed": executed if isinstance(executed, bool) else None,
        "temporary": detail.get("temporary") is True,
        "partial_usage": detail.get("partial_usage") is True,
        "discarded_chars": discarded if type(discarded) is int and discarded >= 0 else None,
        "failure_kind": str(detail.get("failure_kind") or ""),
        "timings": dict(timings) if isinstance(timings, Mapping) else {},
        "timeouts": dict(timeouts) if isinstance(timeouts, Mapping) else {},
    }


def _result_timings(result: CompletionResult) -> dict[str, Any]:
    timings = getattr(result, "timings", None)
    if hasattr(timings, "to_trace"):
        return dict(timings.to_trace())
    if isinstance(timings, Mapping):
        return dict(timings)
    return {}


def _default_rebuild(request: CompletionRequest, spec: ProviderSpec) -> CompletionRequest:
    """默认切换方式：换 spec、丢弃调用方为旧 provider 定的 timeout_s。

    为什么丢 timeout：timeout 是「这个 provider 的耐心值」，不是上下文预算；
    沿用旧的会把 A 的 120s 套到 B 的 5s 上（§11.2 禁止复用旧预算的同理）。
    messages / images / extra 原样带着——裁剪由上层决定，本层不裁。
    """
    return replace(request, spec=spec, timeout_s=None)


def _default_client_factory(spec: ProviderSpec) -> LLMClient:
    """默认客户端：每个 provider 一个新实例（互不影响 timeout / 连接池）。"""
    del spec  # 客户端自己从 request.spec 读 base_url 与超时
    return OpenAICompatClient()


class FailoverChain:
    """按 order 尝试的一组 provider。

    >>> chain = FailoverChain({"a": spec_a, "b": spec_b}, ["a", "b"])
    >>> result = chain.complete(request)          # a 挂了自动落到 b
    >>> chain.attempts                            # 每次尝试 / 跳过的原因码
    """

    def __init__(
        self,
        specs: Mapping[str, ProviderSpec],
        order: list[str] | tuple[str, ...],
        *,
        breaker: CircuitBreaker | None = None,
        clock: Callable[[], float] | None = None,
        client_factory: Callable[[ProviderSpec], LLMClient] | None = None,
        rebuild: Callable[[CompletionRequest, ProviderSpec], CompletionRequest] | None = None,
    ) -> None:
        self._specs = dict(specs)
        order_tuple = tuple(order)
        if len(set(order_tuple)) != len(order_tuple):
            raise ValueError(f"failover_order 有重复 provider：{order_tuple}（重试交给熔断器，别在链里排两次）")
        missing = [name for name in order_tuple if name not in self._specs]
        if missing:
            raise ValueError(f"failover_order 里的 {missing} 不在 llm.providers 中")
        for name, spec in self._specs.items():
            if spec.name != name:
                raise ValueError(
                    f"specs 的键与 ProviderSpec.name 不一致：键 {name!r} / name {spec.name!r}；"
                    "链按 name 索引，混用会让熔断与 trace 对不上"
                )
        self._order = order_tuple
        self._breaker = breaker
        self._clock = clock or _monotonic
        self._client_factory = client_factory or _default_client_factory
        self._rebuild = rebuild or _default_rebuild
        self._attempts: tuple[Attempt, ...] = ()

    # ---------------------------------------------------------------- 只读视图

    @property
    def order(self) -> tuple[str, ...]:
        return self._order

    @property
    def specs(self) -> dict[str, ProviderSpec]:
        return dict(self._specs)

    @property
    def attempts(self) -> tuple[Attempt, ...]:
        """最近一次 complete() 的尝试记录（成功也记，便于算「第几次才成」）。"""
        return self._attempts

    def with_order(
        self,
        order: list[str] | tuple[str, ...],
        *,
        prepare: Callable[[CompletionRequest, CompletionRequest], CompletionRequest] | None = None,
        specs: Mapping[str, ProviderSpec] | None = None,
    ) -> FailoverChain:
        """Per-request ordering with the same circuit breaker and transport."""
        def rebuild(request: CompletionRequest, spec: ProviderSpec) -> CompletionRequest:
            ready = self._rebuild(request, spec)
            cap = ready.max_output_tokens
            if cap is not None and cap > spec.max_output_tokens:
                ready = replace(ready, max_output_tokens=spec.max_output_tokens)
            return prepare(request, ready) if prepare is not None else ready

        return FailoverChain(self._specs if specs is None else specs, order, breaker=self._breaker, clock=self._clock,
                             client_factory=self._client_factory, rebuild=rebuild)

    def attempts_trace(self) -> list[dict[str, Any]]:
        return [attempt.to_trace() for attempt in self._attempts]

    # ---------------------------------------------------------------- 调用

    def complete(
        self, request: CompletionRequest, *, cancel: Any | None = None
    ) -> CompletionResult:
        """按 order 尝试，返回第一个成功结果；全链失败抛 NoProviderAvailable/ContextWindowExceeded。

        每个候选都从自己的开始时刻独立计算时限；取消立即停止整条链（不切备用）。
        流式候选失败时半截正文已由客户端丢弃，这里只记 temporary/partial usage 诊断。
        """
        attempts: list[Attempt] = []
        ctx_exc: ContextWindowExceeded | None = None
        #: 已经超窗的窗口大小：后续候选必须严格大于它（否则就是用更小窗口重试 = 静默降级）
        floor: int | None = None
        token = cancel if cancel is not None else request.cancel
        if token is not None and request.cancel is not token:
            request = replace(request, cancel=token)

        for name in self._order:
            spec = self._specs[name]

            if token is not None and token.is_cancelled():
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=CallCancelled.code,
                        error_code=CallCancelled.code,
                        message="调用已取消，未请求该候选",
                        sent=False,
                        executed=False,
                        failure_kind="cancelled",
                    )
                )
                self._finish(attempts)
                raise self._cancelled_error(CallCancelled("调用已取消"), attempts)

            if floor is not None and spec.context_window <= floor:
                # 不允许「同一/更小窗口再试一遍」：owner 决策是报错，不是凑合
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=REASON_CONTEXT_WINDOW_EXCEEDED,
                        error_code=REASON_CONTEXT_WINDOW_EXCEEDED,
                        message=f"context_window {spec.context_window} 不大于已超窗的 {floor}，不重试",
                        sent=False,
                        executed=False,
                    )
                )
                events.emit("模型", "窗口不足，跳过备用服务", level="WARNING", metrics={"服务":name, "窗口":spec.context_window})
                # A later eligible service may still have a larger window.
                continue

            if self._breaker is not None and not self._breaker.allow(name):
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=REASON_BREAKER_OPEN,
                        message="熔断器 open，跳过（不发请求）",
                        sent=False,
                        executed=False,
                    )
                )
                events.emit("模型", "服务暂时熔断，未请求", level="WARNING", metrics={"服务":name})
                continue

            try:
                attempt_request = self._rebuild(request, spec)
            except ContextWindowExceeded as exc:
                # Local planner preflight may reject the request before any network I/O.
                attempts.append(Attempt(
                    provider=name, model_id=spec.model_id, ok=False, sent=False,
                    executed=False,
                    reason_code=REASON_CONTEXT_WINDOW_EXCEEDED, error_code=exc.code,
                    message="规划输入仍超过可用窗口",
                ))
                events.emit("模型", "规划输入过长，当前服务未请求", level="WARNING", metrics={"服务":name, "窗口":spec.context_window})
                ctx_exc, floor = exc, spec.context_window
                continue
            if str(attempt_request.spec.name) != name:
                raise ValueError(
                    f"rebuild 必须返回目标 provider({name}) 的请求，实际是 {attempt_request.spec.name!r}"
                )
            if token is not None and attempt_request.cancel is not token:
                attempt_request = replace(attempt_request, cancel=token)

            started = self._clock()
            client = self._client_factory(spec)
            try:
                if attempts:
                    events.emit("模型", "已重建输入，切换备用服务", metrics={"服务":name, "窗口":spec.context_window})
                result = observed_call(client.complete, attempt_request)
                if getattr(result, "temporary", False) is True:
                    # 临时输出绝不能作为成功结果返回，更不能和后续候选拼接。
                    raise ProviderBadResponse(
                        "候选只返回了未完成的临时输出，已丢弃并尝试下一候选。",
                        provider=name,
                        detail={
                            "failure_kind": "temporary_result",
                            "executed": True,
                            "temporary": True,
                            "partial_usage": True,
                            "discarded_chars": len(str(getattr(result, "text", "") or "")),
                        },
                    )
            except CallCancelled as exc:
                latency_ms = self._elapsed_ms(started)
                extra = _error_extra(exc)
                executed = extra.pop("executed")
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=exc.code,
                        error_code=exc.code,
                        message=exc.message,
                        sent=bool(executed is True),
                        started_at=started,
                        latency_ms=latency_ms,
                        usage=_error_usage(exc),
                        executed=executed is True,
                        **extra,
                    )
                )
                self._finish(attempts)
                raise self._cancelled_error(exc, attempts)
            except ContextWindowExceeded as exc:
                latency_ms = self._elapsed_ms(started)
                extra = _error_extra(exc)
                executed = extra.pop("executed")
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=REASON_CONTEXT_WINDOW_EXCEEDED,
                        error_code=exc.code,
                        message=exc.message,
                        started_at=started,
                        latency_ms=latency_ms,
                        usage=_error_usage(exc),
                        executed=True if executed is None else executed,
                        **extra,
                    )
                )
                # provider 本身是健康的（它答了「装不下」），所以不记熔断失败
                ctx_exc = exc
                floor = spec.context_window
                continue
            except (ProviderUnavailable, ProviderBadResponse) as exc:
                latency_ms = self._elapsed_ms(started)
                extra = _error_extra(exc)
                executed = extra.pop("executed")
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=False,
                        reason_code=exc.code,
                        error_code=exc.code,
                        message=exc.message,
                        started_at=started,
                        latency_ms=latency_ms,
                        usage=_error_usage(exc),
                        executed=True if executed is None else executed,
                        **extra,
                    )
                )
                if self._breaker is not None:
                    self._breaker.record_failure(name)
                continue
            else:
                latency_ms = self._elapsed_ms(started)
                if self._breaker is not None:
                    self._breaker.record_success(name)
                result_timings = _result_timings(result)
                raw = getattr(result, "raw", None)
                raw_timeouts = raw.get("timeouts") if isinstance(raw, Mapping) else None
                attempts.append(
                    Attempt(
                        provider=name,
                        model_id=spec.model_id,
                        ok=True,
                        started_at=started,
                        latency_ms=latency_ms,
                        usage=_usage_trace(result.usage),
                        executed=bool(getattr(result, "executed", True)),
                        temporary=False,
                        partial_usage=bool(getattr(result.usage, "partial", False)),
                        failure_kind="",
                        timings=result_timings,
                        timeouts=dict(raw_timeouts) if isinstance(raw_timeouts, Mapping) else {},
                    )
                )
                self._finish(attempts)
                return result

        self._finish(attempts)
        # 超窗是「输入本身装不下」，比「链走完了」更接近真相，优先报它
        if ctx_exc is not None:
            raise self._ctx_error(ctx_exc, attempts, floor if floor is not None else 0)
        raise NoProviderAvailable(
            f"整条 failover 链都失败（order={self._order}，attempts={len(attempts)}）",
            detail={"attempts": [attempt.to_trace() for attempt in attempts]},
        )

    # ---------------------------------------------------------------- 内部

    def _finish(self, attempts: list[Attempt]) -> None:
        self._attempts = tuple(attempts)

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int(round((self._clock() - started) * 1000.0)))

    @staticmethod
    def _cancelled_error(exc: CallCancelled, attempts: list[Attempt]) -> CallCancelled:
        """取消原样上抛，只补实际尝试记录；不记熔断失败、不尝试后续候选。"""
        detail: dict[str, Any] = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
        detail["attempts"] = [attempt.to_trace() for attempt in attempts]
        detail["cancelled"] = True
        exc.detail = detail
        return exc

    @staticmethod
    def _ctx_error(
        exc: ContextWindowExceeded | None, attempts: list[Attempt], floor: int
    ) -> ContextWindowExceeded:
        """把超窗原样上抛，只补上尝试记录；不裁剪、不换小窗口、不改消息。"""
        if exc is None:  # pragma: no cover - floor 非空时必有 exc
            exc = ContextWindowExceeded(f"输入超过上下文窗口（floor={floor}）")
        trace = [attempt.to_trace() for attempt in attempts]
        detail: dict[str, Any] = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
        detail["attempts"] = trace
        detail["required_window_gt"] = floor
        exc.detail = detail
        return exc
