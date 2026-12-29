"""llm.types · 模型调用的跨模块类型（请求/响应/用量/错误）。

状态：M0 实现（跨波次共享；context.router 与 pipeline 消费，llm.providers 实现）。

职责：
- 定义 ProviderSpec / CompletionRequest / CompletionResult / Usage
- 定义错误等级：ContextWindowExceeded（**不重试**，必须上抛）、ProviderUnavailable（可切换）
- 说明「全部模型默认多模态」：images 是请求的一部分，不存在纯文本降级分支

不做：
- 不发起 HTTP、不做重试与切换（那是 llm/providers.py、llm/failover.py）
- 不估算 token、不裁剪消息（owner 决策：主回复不设输入预算）

契约：docs/contracts/llm-provider.md、docs/contracts/runtime-dto.md；母文档 §11
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

#: 请求用途。用途不同，提示词与温度策略不同，但都不代表可以裁剪输入。
Purpose = str  # "router" | "reply" | "curator" | "eval"


@dataclass(frozen=True)
class ProviderSpec:
    """一个可调用目标的能力声明。能力必须来自配置，不得从模型名猜测（§11.1）。"""

    name: str
    model_id: str
    context_window: int
    max_output_tokens: int
    base_url: str = ""
    api_key_env: str = ""
    api_key: str = field(default="", repr=False)
    supports_streaming: bool = False
    timeout_s: float = 60.0
    extra: Mapping[str, Any] = field(default_factory=dict)
    managed_endpoint: bool = False
    #: 显式开启真实流式调用；默认仍走原来的非流式请求，supports_streaming 只是声明。
    use_streaming: bool = False
    #: 分维度时限；None 表示沿用 timeout_s（总时限）作为该维度的上限。
    connect_timeout_s: float | None = None
    first_response_timeout_s: float | None = None
    stall_timeout_s: float | None = None
    #: 来自配置的显式能力声明（如 {"streaming": True, "tools": False}），不等于实测。
    declared_capabilities: Mapping[str, bool] = field(default_factory=dict)
    #: 只来自当前账号已校验的服务登记表，不进入 extra 或模型请求。
    model_profiles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict, repr=False)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, default_name: str = "") -> "ProviderSpec":
        name = str(raw.get("provider") or raw.get("name") or default_name or raw.get("model_id", ""))
        if not name:
            raise ValueError("ProviderSpec 缺少 provider 名称")
        model_id = str(raw.get("model_id") or "")
        if not model_id:
            raise ValueError(f"ProviderSpec({name}) 缺少 model_id")
        window = raw.get("context_window")
        max_out = raw.get("max_output_tokens")
        if not isinstance(window, int) or window <= 0:
            raise ValueError(f"ProviderSpec({name}) 的 context_window 必须是正整数")
        if not isinstance(max_out, int) or max_out <= 0:
            raise ValueError(f"ProviderSpec({name}) 的 max_output_tokens 必须是正整数")
        #: YAML 里的 extra: 块要**提平**进 extra，不能变成 extra["extra"]（否则 thinking 永远发不出去）
        provided_extra = raw.get("extra")
        extra: dict[str, Any] = {}
        if isinstance(provided_extra, Mapping):
            extra.update(provided_extra)
        extra.update({k: v for k, v in raw.items() if k not in PROVIDER_KNOWN_KEYS and k != "extra"})

        def optional_seconds(key: str) -> float | None:
            value = raw.get(key)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"ProviderSpec({name}) 的 {key} 必须是正数秒")
            value = float(value)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"ProviderSpec({name}) 的 {key} 必须是正数秒")
            return value

        declared: dict[str, bool] = {}
        raw_declared = raw.get("declared_capabilities")
        has_declared_map = isinstance(raw_declared, Mapping)
        if isinstance(raw_declared, Mapping):
            declared.update({str(k): bool(v) for k, v in raw_declared.items()})
        if not has_declared_map:
            # 直接配置里写 supports_streaming/supports_tools 视为声明；内部重建配置时会显式带
            # declared_capabilities 映射，避免把默认 supports_streaming=False 误当用户声明。
            for raw_key, feature in (("supports_streaming", "streaming"), ("supports_tools", "tools")):
                if raw_key in raw:
                    declared[feature] = bool(raw[raw_key])
        return cls(
            name=name,
            model_id=model_id,
            context_window=window,
            max_output_tokens=max_out,
            base_url=str(raw.get("base_url") or ""),
            api_key_env=str(raw.get("api_key_env") or ""),
            api_key=str(raw.get("api_key") or ""),
            supports_streaming=bool(raw.get("supports_streaming", False)),
            timeout_s=float(raw.get("timeout_s", 60.0)),
            managed_endpoint=raw.get("managed_endpoint") is True,
            extra=extra,
            use_streaming=bool(raw.get("use_streaming", False)),
            connect_timeout_s=optional_seconds("connect_timeout_s"),
            first_response_timeout_s=optional_seconds("first_response_timeout_s"),
            stall_timeout_s=optional_seconds("stall_timeout_s"),
            declared_capabilities=declared,
        )

    def public(self) -> dict[str, Any]:
        """去掉密钥的展示版（写日志/Trace/管理台）。"""
        return {
            "name": self.name,
            "model_id": self.model_id,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "base_url": self.base_url,
            "supports_streaming": self.supports_streaming,
        }


PROVIDER_KNOWN_KEYS: frozenset[str] = frozenset(
    {
        "provider",
        "name",
        "model_id",
        "base_url",
        "api_key",
        "api_key_env",
        "context_window",
        "max_output_tokens",
        "supports_streaming",
        "timeout_s",
        "managed_endpoint",
        "use_streaming",
        "connect_timeout_s",
        "first_response_timeout_s",
        "stall_timeout_s",
        "supports_tools",
        "declared_capabilities",
        "model_profiles",
        "profiles",
        "extra",
    }
)


class CancelToken:
    """线程安全的调用取消旗标；可经 ``CompletionRequest.cancel`` 传入，也可用 ``cancel()`` 触发。"""

    __slots__ = ("_event",)

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)

    @property
    def cancelled(self) -> bool:
        return self.is_cancelled()


def _positive_seconds(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是正数秒")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} 必须是正数秒")
    return number


@dataclass(frozen=True)
class CallTimeouts:
    """单个候选的独立时限配置：连接 / 首有效响应 / 持续停滞 / 总时限，单位秒。

    这些时限按候选分别起算；心跳不算有效响应，也不会续期。总时限是硬上限，
    因此任一阶段的最长等待都不会超过 ``total_s``。
    """

    connect_s: float
    first_response_s: float
    stall_s: float
    total_s: float

    def __post_init__(self) -> None:
        for name in ("connect_s", "first_response_s", "stall_s", "total_s"):
            object.__setattr__(self, name, _positive_seconds(getattr(self, name), name))

    @classmethod
    def uniform(cls, timeout_s: float) -> "CallTimeouts":
        total = _positive_seconds(timeout_s, "timeout_s")
        return cls(total, total, total, total)

    @classmethod
    def from_spec(cls, spec: ProviderSpec, *, total_s: float | None = None) -> "CallTimeouts":
        """从 spec 的显式分维配置解析；缺省维度回落到总时限，且各维不超过总时限。"""
        total = _positive_seconds(spec.timeout_s if total_s is None else total_s, "timeout_s")
        connect = spec.connect_timeout_s if spec.connect_timeout_s is not None else total
        first = spec.first_response_timeout_s if spec.first_response_timeout_s is not None else total
        stall = spec.stall_timeout_s if spec.stall_timeout_s is not None else total
        return cls(
            connect_s=min(_positive_seconds(connect, "connect_timeout_s"), total),
            first_response_s=min(_positive_seconds(first, "first_response_timeout_s"), total),
            stall_s=min(_positive_seconds(stall, "stall_timeout_s"), total),
            total_s=total,
        )

    def capped(self, total_s: float) -> "CallTimeouts":
        total = _positive_seconds(total_s, "total_s")
        return CallTimeouts(
            connect_s=min(self.connect_s, total),
            first_response_s=min(self.first_response_s, total),
            stall_s=min(self.stall_s, total),
            total_s=total,
        )

    def to_trace(self) -> dict[str, float]:
        return {
            "connect_s": self.connect_s,
            "first_response_s": self.first_response_s,
            "stall_s": self.stall_s,
            "total_s": self.total_s,
        }


def resolve_timeouts(request: "CompletionRequest") -> CallTimeouts:
    """解析一次调用的分维时限：显式 timeouts 优先，否则用 spec 分维配置 + 旧 timeout_s。"""
    if request.timeouts is not None:
        return request.timeouts
    return CallTimeouts.from_spec(request.spec, total_s=request.effective_timeout())


def resolve_streaming(request: "CompletionRequest") -> bool:
    """解析是否流式：请求显式开关优先，其次 spec.use_streaming，默认 false（旧行为）。"""
    stream = request.stream
    legacy = request.use_streaming
    if stream is not None and legacy is not None and bool(stream) != bool(legacy):
        raise ValueError("stream 与 use_streaming 冲突")
    chosen = stream if stream is not None else legacy
    if chosen is not None:
        return bool(chosen)
    return bool(request.spec.use_streaming)


@dataclass(frozen=True)
class Usage:
    """一次调用的用量。provider 没报就留 None，不要编数字。"""

    provider: str = ""
    model_id: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)
    #: True 表示调用/流式响应在完成前中断，已知计数可能只是部分；缺失字段仍为 None。
    partial: bool = False

    def to_trace(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": self.latency_ms,
            "partial": self.partial,
        }


@dataclass(frozen=True)
class CallTimings:
    """一次流式/非流式调用的分项耗时（毫秒，未知为 None，不填 0）。"""

    connect_ms: int | None = None
    headers_ms: int | None = None
    first_response_ms: int | None = None
    first_token_ms: int | None = None
    stall_ms: int | None = None
    total_ms: int | None = None
    chunks: int = 0
    heartbeats: int = 0
    completed: bool = False

    def to_trace(self) -> dict[str, Any]:
        return {
            "connect_ms": self.connect_ms,
            "headers_ms": self.headers_ms,
            "first_response_ms": self.first_response_ms,
            "first_token_ms": self.first_token_ms,
            "stall_ms": self.stall_ms,
            "total_ms": self.total_ms,
            "chunks": self.chunks,
            "heartbeats": self.heartbeats,
            "completed": self.completed,
        }


@dataclass(frozen=True)
class CompletionRequest:
    """一次补全请求。messages 已是 provider 消息格式（role/content）。"""

    messages: tuple[Mapping[str, Any], ...]
    spec: ProviderSpec
    purpose: Purpose = "reply"
    temperature: float = 0.7
    max_output_tokens: int | None = None
    timeout_s: float | None = None
    images: tuple[Mapping[str, Any], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: provider 专用请求体附加字段（如 {"thinking": {"type": "disabled"}}）。
    #: 只用于「同一契约下的实现差异」，不得用来绕过类型层校验。
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: True 走真实流式；None 跟随 spec.use_streaming；默认非流式。
    stream: bool | None = None
    #: 与 stream 等价的显式别名；两者同时给且冲突会报 ValueError。
    use_streaming: bool | None = None
    #: 分维时限覆盖；None 使用 spec 的 timeout_s/分维配置。
    timeouts: CallTimeouts | None = None
    #: 可选的线程安全取消旗标。
    cancel: CancelToken | None = None
    #: 仅治理成功后可选的临时展示回调，不参与请求体、比较或调试输出。
    on_governance_metadata: Callable[[dict[str, Any]], None] | None = field(
        default=None, compare=False, repr=False
    )

    def effective_max_output(self) -> int:
        if self.max_output_tokens is not None:
            return int(self.max_output_tokens)
        return int(self.spec.max_output_tokens)

    def effective_timeout(self) -> float:
        return float(self.timeout_s if self.timeout_s is not None else self.spec.timeout_s)


@dataclass(frozen=True)
class CompletionResult:
    """一次补全结果。text 是**未清洗**的原文，清洗属 pipeline.postprocess。"""

    text: str
    usage: Usage
    spec: ProviderSpec
    finish_reason: str = "stop"
    raw: Mapping[str, Any] = field(default_factory=dict)
    #: 本次结果是否来自真实 SSE 流式响应。
    streamed: bool = False
    #: 分项耗时诊断。
    timings: CallTimings | None = None
    #: 请求是否确实已发出（成功结果恒为 True；失败尝试见错误 detail/Attempt）。
    executed: bool = True
    #: 未完成并被丢弃的临时输出标记；正常返回的结果恒为 False。
    temporary: bool = False

    @property
    def truncated_by_model(self) -> bool:
        return self.finish_reason in {"length", "max_tokens"}

    @property
    def first_response_ms(self) -> int | None:
        """首个有效响应块到达耗时（毫秒）；非流式或未知为 None。"""
        return self.timings.first_response_ms if self.timings is not None else None

    @property
    def first_token_ms(self) -> int | None:
        """首个非空正文片段到达耗时（毫秒）；非流式或未知为 None。"""
        return self.timings.first_token_ms if self.timings is not None else None


class LLMError(RuntimeError):
    """模型调用错误的基类。code 稳定可直接进 trace / reason_code。"""

    code: str = "llm_error"
    retriable: bool = False

    def __init__(self, message: str, *, provider: str = "", detail: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.detail = detail

    def __str__(self) -> str:
        prefix = f"[{self.provider}] " if self.provider else ""
        return f"{prefix}{self.code}: {self.message}"


class ContextWindowExceeded(LLMError):
    """输入超窗。owner 决策：**报错，不静默裁剪**；也不重试同一请求。"""

    code = "context_window_exceeded"
    retriable = False


class ProviderUnavailable(LLMError):
    """网络/限流/5xx：可以换下一个 provider。"""

    code = "provider_unavailable"
    retriable = True


class ProviderBadResponse(LLMError):
    """返回体不合契约（非 JSON、缺 choices 等）。可以换 provider，但换之前先记证据。"""

    code = "provider_bad_response"
    retriable = True


class ConnectTimeout(ProviderUnavailable):
    """建立连接超时；请求尚未发出/尚未被服务处理。"""

    code = "connect_timeout"


class FirstResponseTimeout(ProviderUnavailable):
    """连接成功但首有效响应（有效 SSE 数据块）未及时到达；心跳不算。"""

    code = "first_response_timeout"


class StreamStallTimeout(ProviderUnavailable):
    """已开始有效响应后，持续停滞超过阈值；心跳不算续期。"""

    code = "stream_stall_timeout"


class TotalTimeout(ProviderUnavailable):
    """单候选总时限耗尽（覆盖连接/首响应/停滞/读取全过程）。"""

    code = "total_timeout"


class StreamInterrupted(ProviderUnavailable):
    """流式连接在正常终止前断开或截断；已收到的临时正文应丢弃。"""

    code = "stream_interrupted"


class StreamProtocolError(ProviderBadResponse):
    """SSE 事件本身不合协议（坏 JSON、非法 UTF-8、缺 choices/usage 等）。"""

    code = "stream_protocol_error"


class CallCancelled(LLMError):
    """调用被显式取消；不得切换备用，也不得冒充 provider 故障。"""

    code = "cancelled"
    retriable = False


class NoProviderAvailable(LLMError):
    """整条 failover 链都失败。"""

    code = "no_provider_available"
    retriable = False


@runtime_checkable
class LLMClient(Protocol):
    """一个能发补全请求的客户端。实现方：llm.providers.OpenAICompatClient。"""

    def complete(self, request: CompletionRequest) -> CompletionResult:
        ...


#: 便于注入的简写类型（测试里用 fake 即可，不必起 mock server）。
CallLLM = Callable[[CompletionRequest], CompletionResult]
