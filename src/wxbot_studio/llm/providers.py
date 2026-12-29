"""llm.providers · OpenAI 兼容 provider 适配（本层唯一发 HTTP 的地方）。

状态：W3 实现 + W5 流式扩展（母文档 §11.1；docs/contracts/llm-provider.md；ADR-033 §5）。

职责：
- `OpenAICompatClient.complete()`：POST `{base_url}/chat/completions`，把 CompletionRequest 渲染成
  OpenAI 兼容请求体，解析 text / usage / finish_reason，并自测 latency_ms
- 多模态是正常路径：`request.images` 非空时把最后一条 user 消息的 content 渲染成 parts
  （text + image_url），不转文字、不跳过图片、不设「纯文本降级」分支
- provider 专用字段（如 `{"thinking": {"type": "disabled"}}`）走 `spec.extra` + `request.extra`，
  request 优先；这是「同一契约下的实现差异」，不是绕过类型层校验的后门
- 关思考链的开关走 `THINKING_DISABLED_EXTRA` / `purpose_extra("router")`：只提供开关，
  由上层并入 `request.extra`，provider 层不按 purpose 隐式改请求体
- 响应里 `reasoning_content` / `reasoning_effort` 等额外字段一律**忽略而不是报错**：
  only_reasoning 模型的正常返回不该被判成 ProviderBadResponse
- usage：标准三项填进 `Usage`，整个 usage 映射原样进 `Usage.raw`（用量页要用），缺的留 None
- 错误分级：400 且命中超窗关键字 → ContextWindowExceeded；429/5xx/连接错误/超时 → ProviderUnavailable；
  非 JSON / 缺 choices[0].message.content → ProviderBadResponse；消息里保留 provider 名与截断片段
- 密钥优先 `spec.api_key`，其次 `spec.api_key_env` 指向的环境变量；密钥不进异常、repr、raw

不做：
- 不发 tools / function_call / tool_choice（主回复不挂工具，ADR-002；extra 里写了也丢弃）
- 不做重试与切换（llm.failover 的事）、不裁剪输入、不估算 token（超窗靠报错，不静默截断）
- 默认仍走原来的非流式 POST；只有 `request.stream`/`use_streaming` 或 `spec.use_streaming`
  显式开启时才发真实流式请求（`stream: true` + `stream_options.include_usage`），
  用独立套接字读取并增量解析 SSE：跨包 UTF-8/data、多行 data、注释/空心跳、[DONE]、
  finish_reason、usage chunk、坏 JSON、异常断流、非正文内容都按 ADR-033 §5 处理
- 单候选分维时限：连接 / 首有效响应 / 持续停滞 / 总时限；心跳不续期，总时限是硬上限；
  已收到的半截正文只留在内存中用于诊断计数，中断/失败时丢弃，不拼到备用模型结果
- 取消旗标在 DNS 之后的连接阶段受 connect 时限约束，在发送/读头/读体阶段按短轮询切片检查；
  连接和响应只在本次调用的 finally 中关闭，不污染其它候选或连接池
- 不从模型名推断能力；不把 provider 的原始报错整段塞进日志（截断后保留片段）
- 不把 base64 图片落盘、不改图片；渲染成 image_url 的 data URI 就交出去

契约：docs/contracts/llm-provider.md、docs/contracts/runtime-dto.md §5；母文档 §11.1
"""
from __future__ import annotations

import json
import math
import os
import re
import select
import socket
import ssl
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable, Mapping
from urllib.parse import urlsplit

from ..core.logging import public_text
from .streaming import SSEParser

from .types import (
    CallTimeouts,
    CallTimings,
    CallCancelled,
    ConnectTimeout,
    CompletionRequest,
    CompletionResult,
    ContextWindowExceeded,
    FirstResponseTimeout,
    LLMError,
    ProviderBadResponse,
    ProviderSpec,
    ProviderUnavailable,
    StreamInterrupted,
    StreamProtocolError,
    StreamStallTimeout,
    TotalTimeout,
    Usage,
    resolve_streaming,
    resolve_timeouts,
)

if TYPE_CHECKING:  # 只为类型注解：运行期不 import httpx，保证 import 本模块很快
    import httpx

#: 错误消息里保留的响应体片段长度。截断是为了不把整段响应落进 trace / 日志。
SNIPPET_LIMIT = 240

#: 判定「输入超窗」的关键词（小写子串匹配 provider 原始报错）。
#: 只用来区分「换更大窗口」和「换个 provider 也许能好」，不做语义推断。
CONTEXT_OVERFLOW_MARKERS: tuple[str, ...] = (
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "max context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "message too long",
    "reduce the length",
    "exceeds the maximum",
)

#: 这三个键由类型层决定，extra 不得改写；tools 系列是铁律（ADR-002），写了也丢弃。
_RESERVED_BODY_KEYS: frozenset[str] = frozenset({"model", "messages"})
_FORBIDDEN_BODY_KEYS: frozenset[str] = frozenset({"tools", "tool_choice", "functions", "function_call"})


def _monotonic() -> float:
    """默认时钟：单调时钟，不受系统时间回拨影响；测试可注入。"""
    return time.monotonic()


def _snippet(text: str, limit: int = SNIPPET_LIMIT) -> str:
    """把任意响应体压成单行、定长的片段（进错误消息用）。"""
    flat = " ".join(str(text).split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _body_snippet(body: Any, limit: int = SNIPPET_LIMIT) -> str:
    """结构体响应体也能给出片段：能 JSON 化就 JSON，不行就 repr。"""
    if isinstance(body, str):
        return _snippet(body, limit)
    try:
        text = json.dumps(body, ensure_ascii=False)
    except (TypeError, ValueError):  # pragma: no cover - 极少数不可序列化对象
        text = repr(body)
    return _snippet(text, limit)


def _as_int(value: Any) -> int | None:
    """只认「确实报出来的计数」；缺失 / 非法一律 None，绝不当 0（§11.3）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def resolve_api_key(
    spec: ProviderSpec, *, env: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """按「裸值优先、环境变量次之」取密钥，返回 (key, 来源)。来源只用于诊断，不含密钥本身。"""
    if spec.api_key:
        return spec.api_key, "spec"
    if spec.api_key_env:
        envmap = os.environ if env is None else env
        value = envmap.get(spec.api_key_env) or ""
        if value:
            return value, "env"
        return "", "env_missing"
    return "", "missing"


def _flatten_extra(extra: Mapping[str, Any]) -> dict[str, Any]:
    """展开嵌套的 extra 块。

    YAML 里写成 `extra:\n  thinking: ...` 时，ProviderSpec.from_mapping 会把整块原样收进
    `spec.extra["extra"]`（from_mapping 不认识 extra 这个键）。这里做一次展平，
    否则请求体里会多一个没用的 "extra" 键、而 thinking 根本没发出去。
    """
    out: dict[str, Any] = {}
    for key, value in extra.items():
        if key == "extra" and isinstance(value, Mapping):
            out.update(_flatten_extra(value))
        else:
            out[key] = value
    return out


def merged_extra(request: CompletionRequest) -> dict[str, Any]:
    """spec.extra 打底、request.extra 覆盖（同一键以调用方为准）。"""
    merged = _flatten_extra(dict(request.spec.extra))
    merged.update(_flatten_extra(dict(request.extra)))
    return merged


#: 关思考链的请求体开关（实测：输出 66->11 tokens、3.2s->1.4s）。
#: only_reasoning 的模型必须能关，否则路由 / 评测这种结构化输出又慢又贵。
THINKING_DISABLED_EXTRA: dict[str, Any] = {"thinking": {"type": "disabled"}}

#: 默认关思考的用途。router 与 eval 要的是结构化、稳定、快；reply 允许开思考。
THINKING_DISABLED_PURPOSES: frozenset[str] = frozenset({"router", "eval"})


def purpose_extra(purpose: str) -> dict[str, Any]:
    """按用途给出默认的请求体附加字段。

    只提供开关，不替调用方决定：context.router / 评测入口把它并进 `request.extra` 即可；
    provider 层不按 purpose 偷偷改请求体（线上行为不该由一个字符串标签隐式决定）。
    """
    if purpose in THINKING_DISABLED_PURPOSES:
        return {key: dict(value) if isinstance(value, Mapping) else value
                for key, value in THINKING_DISABLED_EXTRA.items()}
    return {}


def _last_user_index(messages: list[dict[str, Any]]) -> int | None:
    for idx in range(len(messages) - 1, -1, -1):
        if str(messages[idx].get("role") or "") == "user":
            return idx
    return None


def _content_parts(content: Any) -> list[dict[str, Any]]:
    """把一条消息的 content 归一到 OpenAI 的 parts 形态。"""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, (list, tuple)):
        parts: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, Mapping):
                parts.append(dict(part))
            else:
                parts.append({"type": "text", "text": str(part)})
        return parts
    return [{"type": "text", "text": str(content)}]


def render_image_part(image: Mapping[str, Any] | str) -> dict[str, Any]:
    """把一张图片渲染成 `{"type": "image_url"}` part。

    接受：URL 字符串 / {"url": ...} / {"image_url": "..."} / {"image_url": {"url": ...}} /
    {"data": "<base64>", "mime_type": "image/png"}。全部模型默认多模态，所以没有
    「转成文字描述」或「跳过这张图」的分支；渲染不出来是调用方数据问题，直接报错。
    """
    if isinstance(image, str):
        url = image.strip()
        detail = None
    elif isinstance(image, Mapping):
        inner = image.get("image_url")
        detail = image.get("detail")
        if isinstance(inner, Mapping):
            url = str(inner.get("url") or "").strip()
            detail = inner.get("detail", detail)
        elif isinstance(inner, str):
            url = inner.strip()
        else:
            url = str(image.get("url") or "").strip()
        if not url:
            raw = image.get("data") or image.get("base64")
            mime = str(image.get("mime_type") or image.get("mime") or "image/jpeg")
            if isinstance(raw, str) and raw:
                url = f"data:{mime};base64,{raw}"
    else:
        raise ValueError(f"不认识的图片形态：{type(image).__name__}")
    if not url:
        raise ValueError("图片缺 url / data，无法渲染成 image_url（不做转文字降级）")
    part: dict[str, Any] = {"type": "image_url", "image_url": {"url": url}}
    if isinstance(detail, str) and detail:
        part["image_url"]["detail"] = detail
    return part


def build_messages(request: CompletionRequest) -> list[dict[str, Any]]:
    """渲染 messages。有图片时把最后一条 user 消息改成 parts（正常路径，不是降级）。"""
    messages = [dict(m) for m in request.messages]
    if not request.images:
        return messages
    idx = _last_user_index(messages)
    if idx is None:
        raise ValueError("images 需要一条 user 消息承载：默认多模态，不存在「跳过图片」的分支")
    parts = _content_parts(messages[idx].get("content"))
    parts.extend(render_image_part(image) for image in request.images)
    messages[idx]["content"] = parts
    return messages


def build_payload(request: CompletionRequest) -> dict[str, Any]:
    """渲染请求体。纯函数，不碰网络——测试可以直接断言它。

    顺序：先铺 extra（provider 专用开关），再写类型层决定的字段（它们覆盖 extra）。
    `model` / `messages` 即使出现在 extra 里也不采纳：配置写错不能改到目标模型或吞掉消息。
    """
    payload: dict[str, Any] = {}
    for key, value in merged_extra(request).items():
        if key in _RESERVED_BODY_KEYS or key in _FORBIDDEN_BODY_KEYS:
            continue
        payload[key] = value
    payload["model"] = request.spec.model_id
    payload["messages"] = build_messages(request)
    payload["temperature"] = float(request.temperature)
    payload["max_tokens"] = int(request.effective_max_output())
    return payload


def parse_usage(
    body: Any, *, provider: str = "", model_id: str = "", latency_ms: int | None = None
) -> Usage:
    """解析 usage：标准三项进字段，其余（completion_thinking_tokens / credit / cached_tokens …）
    原样留在 raw；没有的字段留 None，不编数字。"""
    raw_map: dict[str, Any] = {}
    if isinstance(body, Mapping):
        usage_raw = body.get("usage")
        if isinstance(usage_raw, Mapping):
            raw_map = dict(usage_raw)
    return Usage(
        provider=provider,
        model_id=model_id,
        prompt_tokens=_as_int(raw_map.get("prompt_tokens")),
        completion_tokens=_as_int(raw_map.get("completion_tokens")),
        total_tokens=_as_int(raw_map.get("total_tokens")),
        latency_ms=latency_ms,
        raw=raw_map,
    )


def _content_text(content: Any, *, provider: str) -> str:
    """取回复正文。只认 str，或「parts 数组里的 text 段」（有些实现这么回）。

    思考链（reasoning_content）在这里被**忽略**：它是模型的中间过程，不是回复。
    只要 content 存在，多了 reasoning_content / reasoning_effort 也不算坏响应。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and str(part.get("type") or "text") == "text":
                chunks.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                chunks.append(part)
        if chunks:
            return "".join(chunks)
    raise ProviderBadResponse(
        f"返回体缺 choices[0].message.content（content 类型：{type(content).__name__}）",
        provider=provider,
    )


def parse_completion(
    body: Any, *, spec: ProviderSpec, latency_ms: int | None = None
) -> CompletionResult:
    """把 200 响应体解析成 CompletionResult；形状不合契约抛 ProviderBadResponse。"""
    if not isinstance(body, Mapping):
        raise ProviderBadResponse(
            f"返回体不是 JSON 对象：{_body_snippet(body)}", provider=spec.name
        )
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderBadResponse(
            f"返回体缺 choices：{_body_snippet(body)}", provider=spec.name
        )
    first = choices[0]
    if not isinstance(first, Mapping):
        raise ProviderBadResponse(
            f"choices[0] 不是对象：{_body_snippet(first)}", provider=spec.name
        )
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise ProviderBadResponse(
            f"choices[0] 缺 message：{_body_snippet(first)}", provider=spec.name
        )
    usage = parse_usage(body, provider=spec.name, model_id=spec.model_id, latency_ms=latency_ms)
    try:
        text = _content_text(message.get("content"), provider=spec.name)
        if not text.strip():
            raise ProviderBadResponse("模型返回空正文，请尝试下一候选。", provider=spec.name)
    except ProviderBadResponse as exc:
        # A failed answer can still consume tokens. Preserve only reported numeric counters.
        exc.detail = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
        exc.detail["usage"] = {
            key: getattr(usage, key)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
        }
        exc.detail["failure_kind"] = "empty_content"
        raise
    finish = first.get("finish_reason")
    return CompletionResult(
        text=text,
        usage=usage,
        spec=spec,
        finish_reason=str(finish) if finish else "stop",
        raw=dict(body),
        streamed=False,
        timings=CallTimings(total_ms=usage.latency_ms, completed=True),
        executed=True,
        temporary=False,
    )


def looks_like_context_overflow(text: str) -> bool:
    """响应体是否在说「输入超过上下文窗口」。只做子串匹配，不做语义推断。"""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in CONTEXT_OVERFLOW_MARKERS)


def classify_http_error(status: int, body_text: str, *, provider: str = "") -> Exception:
    """HTTP 状态码 → 稳定错误类型。返回异常实例（不抛），便于测试单点断言。"""
    snippet = _snippet(body_text)
    detail = {"status": int(status), "body": snippet, "failure_kind": "http_error"}
    if status == 400 and looks_like_context_overflow(body_text):
        detail["failure_kind"] = "context_window_exceeded"
        return ContextWindowExceeded(
            f"输入超过模型上下文窗口（HTTP 400）：{snippet}", provider=provider, detail=detail
        )
    if status == 429 or status in (408, 409) or status >= 500:
        detail["failure_kind"] = "rate_limited" if status == 429 else (
            "http_5xx" if status >= 500 else "conflict_or_timeout"
        )
        return ProviderUnavailable(
            f"provider 服务不可用（HTTP {status}）：{snippet}", provider=provider, detail=detail
        )
    if status >= 400:
        detail["failure_kind"] = "http_rejected"
        # 400（非超窗）/401/403/404 等：请求被拒。换 provider 有可能过（实现宽严不一），
        # 所以归到可切换的一类，但保留状态码与片段作为证据。
        return ProviderBadResponse(
            f"provider 拒绝请求（HTTP {status}）：{snippet}", provider=provider, detail=detail
        )
    return ProviderBadResponse(
        f"未预期的 HTTP 状态 {status}：{snippet}", provider=provider,
        detail={**detail, "failure_kind": "http_unexpected"},
    )


# ---------------------------------------------------------------- W5 流式传输内部实现

class _StreamExpired(Exception):
    """内部截止时间已到；由调用处按当前阶段映射成具体超时错误。"""


class _StreamCancelled(Exception):
    """内部取消信号；由调用处映射成 CallCancelled。"""


class _StreamTruncated(Exception):
    """分块/长度帧在正常结束前断开。"""


def _close_quiet(sock: Any) -> None:
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


class _SocketConn:
    """一次流式调用独占的连接：连接期用阻塞 socket 超时，读写期非阻塞 + select。

    读循环按较短切片等待，因此取消/停滞/总时限都能在切片边界生效，而不依赖
    httpx 迭代器（它在 ReadTimeout 时会关闭连接，不能再继续读同一响应）。
    """

    def __init__(self, host: str, port: int, tls: bool, *, cancel: Any, clock: Callable[[], float], poll_s: float) -> None:
        self.host = host
        self.port = port
        self.tls = tls
        self.cancel = cancel
        self._clock = clock
        self._poll_s = poll_s
        self._sock: Any = None

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_cancelled():
            raise _StreamCancelled()

    def connect(self, deadline: float) -> None:
        self._check_cancel()
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise _StreamExpired()
        sock = None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=remaining)
            if self.tls:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
            sock.setblocking(False)
        except (TimeoutError, socket.timeout) as exc:
            _close_quiet(sock)
            raise _StreamExpired() from exc
        except BaseException:
            _close_quiet(sock)
            raise
        self._sock = sock

    def send_all(self, data: bytes, deadline: float) -> None:
        if self._sock is None:
            raise OSError("连接未建立")
        view = memoryview(data)
        while view:
            self._check_cancel()
            now = self._clock()
            remaining = deadline - now
            if remaining <= 0:
                raise _StreamExpired()
            wait = max(0.0, min(self._poll_s, remaining))
            try:
                _, writable, _ = select.select([], [self._sock], [], wait)
            except (OSError, ValueError) as exc:
                raise OSError(f"等待写入失败：{type(exc).__name__}") from exc
            if not writable:
                continue
            try:
                sent = self._sock.send(view)
            except (BlockingIOError, ssl.SSLWantWriteError, ssl.SSLWantReadError):
                continue
            if sent == 0:
                raise ConnectionError("发送返回 0")
            view = view[sent:]

    def recv(self, slice_s: float, deadline: float) -> bytes | None:
        """切片内无数据返回 None；正常对端关闭返回 b''；否则返回一段字节。"""
        self._check_cancel()
        if self._sock is None:
            raise OSError("连接未建立")
        now = self._clock()
        remaining = deadline - now
        if remaining <= 0:
            raise _StreamExpired()
        wait = max(0.0, min(float(slice_s), remaining))
        try:
            readable, _, exceptional = select.select([self._sock], [], [self._sock], wait)
        except (OSError, ValueError) as exc:
            raise OSError(f"等待读取失败：{type(exc).__name__}") from exc
        if not readable and not exceptional:
            return None
        self._check_cancel()
        try:
            return self._sock.recv(65536)
        except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return None

    def close(self) -> None:
        _close_quiet(self._sock)
        self._sock = None


class _BodyReader:
    """HTTP/1.1 响应正文读取：chunked / Content-Length / 关闭连接定界；逐段产出已解码数据。"""

    def __init__(self, conn: _SocketConn, headers: Mapping[str, str], initial: bytes = b"") -> None:
        te = str(headers.get("transfer-encoding") or "").lower()
        self.conn = conn
        self.chunked = "chunked" in te
        self.content_length: int | None = None
        raw_length = headers.get("content-length")
        if not self.chunked and raw_length is not None:
            try:
                parsed = int(str(raw_length).strip())
            except ValueError:
                parsed = -1
            if parsed < 0:
                raise ValueError("Content-Length 非法")
            self.content_length = parsed
        self.buf = bytearray(initial)
        self.eof = False
        self.done_chunks = False
        self.chunk_remaining: int | None = None
        self.seen = 0

    def _drain(self) -> bytes | None:
        if not self.chunked:
            if self.content_length is not None:
                remaining = self.content_length - self.seen
                if remaining <= 0:
                    return b""
                if not self.buf:
                    return None
                take = min(len(self.buf), remaining)
                out = bytes(self.buf[:take])
                del self.buf[:take]
                self.seen += take
                return out
            if self.buf:
                out = bytes(self.buf)
                self.buf.clear()
                self.seen += len(out)
                return out
            return b"" if self.eof else None
        while True:
            if self.done_chunks:
                return b""
            if self.chunk_remaining is None:
                idx = self.buf.find(b"\r\n")
                if idx < 0:
                    if len(self.buf) > 8192:
                        raise _StreamTruncated("chunk 头过长")
                    return None
                line = bytes(self.buf[:idx])
                del self.buf[: idx + 2]
                token = line.split(b";", 1)[0].strip()
                try:
                    size = int(token, 16)
                except ValueError:
                    raise _StreamTruncated("非法 chunk 长度") from None
                if size < 0:
                    raise _StreamTruncated("负 chunk 长度")
                if size == 0:
                    if self.buf.startswith(b"\r\n"):
                        del self.buf[:2]
                        self.done_chunks = True
                        self.eof = True
                        return b""
                    trailer_end = self.buf.find(b"\r\n\r\n")
                    if trailer_end >= 0:
                        del self.buf[: trailer_end + 4]
                        self.done_chunks = True
                        self.eof = True
                        return b""
                    return None
                self.chunk_remaining = size
            if self.chunk_remaining == 0:
                if len(self.buf) < 2:
                    return None
                if self.buf[:2] != b"\r\n":
                    raise _StreamTruncated("chunk 数据后缺少 CRLF")
                del self.buf[:2]
                self.chunk_remaining = None
                continue
            if not self.buf:
                return None
            take = min(len(self.buf), self.chunk_remaining)
            out = bytes(self.buf[:take])
            del self.buf[:take]
            self.chunk_remaining -= take
            self.seen += take
            return out

    def next(self, slice_s: float, deadline: float) -> bytes | None:
        while True:
            out = self._drain()
            if out is not None:
                return out
            got = self.conn.recv(slice_s, deadline)
            if got is None:
                return None
            if got == b"":
                if self.chunked and not self.done_chunks:
                    raise _StreamTruncated("分块响应在终止块前结束")
                if (
                    not self.chunked
                    and self.content_length is not None
                    and self.seen + len(self.buf) < self.content_length
                ):
                    raise _StreamTruncated("响应正文短于 Content-Length")
                self.eof = True
                if self.buf:
                    continue
                return b""
            self.buf.extend(got)


class _StreamState:
    """一次候选流式调用的诊断状态（只累计计数，不把半截正文写进错误或日志）。"""

    def __init__(self, spec: ProviderSpec, timeouts: CallTimeouts, started: float, clock: Callable[[], float]) -> None:
        self.spec = spec
        self.timeouts = timeouts
        self.started = started
        self._clock = clock
        self.connect_ms: int | None = None
        self.headers_ms: int | None = None
        self.first_response_ms: int | None = None
        self.first_token_ms: int | None = None
        self.last_valid_at: float | None = None
        self.stall_ms: int | None = None
        self.chunks = 0
        self.empty_heartbeats = 0
        self.comment_lines = 0
        self.parts: list[str] = []
        self.saw_reasoning = False
        self.reasoning_chars = 0
        self.reported_usage: dict[str, Any] = {}
        self.finish_reason: str | None = None
        self.executed = False

    def now(self) -> float:
        return self._clock()

    def elapsed_ms(self) -> int:
        return max(0, int(round((self._clock() - self.started) * 1000.0)))

    def text_chars(self) -> int:
        return sum(len(part) for part in self.parts)

    def usage_int_fields(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = _as_int(self.reported_usage.get(key))
            if value is not None:
                out[key] = value
        return out

    def timings(self, *, completed: bool = False) -> CallTimings:
        stall = self.stall_ms
        if not completed and self.last_valid_at is not None:
            gap = max(0, int(round((self._clock() - self.last_valid_at) * 1000.0)))
            stall = gap if stall is None else max(stall, gap)
        return CallTimings(
            connect_ms=self.connect_ms,
            headers_ms=self.headers_ms,
            first_response_ms=self.first_response_ms,
            first_token_ms=self.first_token_ms,
            stall_ms=stall,
            total_ms=self.elapsed_ms(),
            chunks=self.chunks,
            heartbeats=self.empty_heartbeats + self.comment_lines,
            completed=completed,
        )


def _phase_deadline(
    state: _StreamState, *, first_ok: bool
) -> tuple[float, str, type[ProviderUnavailable], str]:
    """返回当前阶段生效的截止时间与对应错误类型；总时限与阶段时限同时到优先阶段原因。"""
    timeouts = state.timeouts
    total_dl = state.started + timeouts.total_s
    if not first_ok:
        stage_dl = state.started + timeouts.first_response_s
        stage_kind = "first_response_timeout"
        stage_cls: type[ProviderUnavailable] = FirstResponseTimeout
        stage_msg = f"首有效响应超时（{timeouts.first_response_s:g}s 内没有有效 SSE 数据；心跳不续期）"
    else:
        base = state.last_valid_at if state.last_valid_at is not None else state.started
        stage_dl = base + timeouts.stall_s
        stage_kind = "stream_stall_timeout"
        stage_cls = StreamStallTimeout
        stage_msg = f"流式响应持续停滞（{timeouts.stall_s:g}s 无新的有效数据；心跳不续期）"
    if total_dl < stage_dl:
        return total_dl, "total_timeout", TotalTimeout, f"单候选总时限已用尽（{timeouts.total_s:g}s）"
    return stage_dl, stage_kind, stage_cls, stage_msg


def _stream_detail(
    state: _StreamState,
    failure_kind: str,
    *,
    executed: bool | None = None,
    temporary: bool | None = None,
    partial_usage: bool = False,
    completed: bool = False,
) -> dict[str, Any]:
    executed_flag = state.executed if executed is None else bool(executed)
    has_temporary = bool(state.parts) or state.saw_reasoning
    temporary_flag = has_temporary if temporary is None else bool(temporary)
    return {
        "failure_kind": failure_kind,
        "executed": executed_flag,
        "temporary": temporary_flag,
        "partial_usage": bool(partial_usage),
        "discarded_chars": state.text_chars() if temporary_flag else 0,
        "saw_reasoning": state.saw_reasoning,
        "reasoning_chars": state.reasoning_chars,
        "usage": state.usage_int_fields(),
        "timings": state.timings(completed=completed).to_trace(),
        "timeouts": state.timeouts.to_trace(),
    }


def _stream_failure(
    state: _StreamState, cls: type[LLMError], message: str, failure_kind: str, **kwargs: Any
) -> LLMError:
    return cls(message, provider=state.spec.name, detail=_stream_detail(state, failure_kind, **kwargs))


def _parse_response_headers(raw: bytes) -> tuple[int, dict[str, str]]:
    text = raw.decode("latin-1", "replace")
    lines = text.split("\r\n") if "\r\n" in text else text.split("\n")
    if not lines:
        raise ValueError("空响应头")
    match = re.match(r"HTTP/\d+(?:\.\d+)?\s+(\d{3})(?:\s+(.*))?\s*$", lines[0].strip())
    if not match:
        raise ValueError("响应状态行不合 HTTP 格式")
    status = int(match.group(1))
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line.strip() or line[0] in " \t":
            continue
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    return status, headers


def _read_response_headers(
    conn: _SocketConn, state: _StreamState, *, poll_s: float, max_bytes: int = 65536
) -> tuple[int, dict[str, str], bytes]:
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        end = 4
        if idx < 0:
            idx = buf.find(b"\n\n")
            end = 2
        if idx >= 0:
            state.headers_ms = state.elapsed_ms()
            try:
                status, headers = _parse_response_headers(bytes(buf[:idx]))
                # 响应头与首批正文可能在同一网络包到达，余下字节必须交给正文读取器。
                return status, headers, bytes(buf[idx + end:])
            except ValueError as exc:
                raise _stream_failure(
                    state, StreamProtocolError, f"响应头不合协议：{_snippet(str(exc))}",
                    "bad_http_headers", partial_usage=True,
                ) from exc
        if len(buf) > max_bytes:
            raise _stream_failure(
                state, StreamProtocolError, "响应头超过 64 KiB 上限", "headers_too_large", partial_usage=True
            )
        deadline, kind, cls, msg = _phase_deadline(state, first_ok=False)
        if state.now() >= deadline:
            raise _stream_failure(state, cls, msg, kind, partial_usage=True)
        slice_s = max(0.001, min(poll_s, deadline - state.now()))
        try:
            chunk = conn.recv(slice_s, deadline)
        except _StreamExpired as exc:
            raise _stream_failure(state, cls, msg, kind, partial_usage=True) from exc
        except _StreamCancelled:
            raise
        except OSError as exc:
            raise _stream_failure(
                state, StreamInterrupted, f"读取响应头时连接异常：{type(exc).__name__}",
                "stream_interrupted", partial_usage=True,
            ) from exc
        if chunk is None:
            continue
        if chunk == b"":
            raise _stream_failure(
                state, StreamInterrupted, "连接在响应头完成前关闭", "stream_interrupted", partial_usage=True
            )
        buf.extend(chunk)


def _delta_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, Mapping) and str(part.get("type") or "text") == "text":
                chunks.append(str(part.get("text") or ""))
        return "".join(chunks)
    return ""


def _augment_stream_error(
    exc: LLMError,
    state: _StreamState,
    *,
    failure_kind: str,
    executed: bool,
    temporary: bool = False,
    partial_usage: bool = False,
) -> LLMError:
    existing = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
    existing_usage = existing.get("usage")
    fresh = _stream_detail(
        state, failure_kind, executed=executed, temporary=temporary, partial_usage=partial_usage
    )
    if isinstance(existing_usage, Mapping) and existing_usage and not fresh["usage"]:
        fresh["usage"] = dict(existing_usage)
    existing.update(fresh)
    exc.detail = existing
    return exc



class _GovernanceMetadata:
    """Per-attempt, bounded collector. Never retain ordinary content or provider payloads."""

    def __init__(self):
        self.parts = {"reasoning_summary": [], "reasoning_content": []}
        self.lengths = dict.fromkeys(self.parts, 0)

    def add(self, choices, *, streamed=False):
        if len(choices) != 1 or choices[0].get("index", 0) != 0:
            self.parts.clear()
            return
        choice = choices[0]
        message = choice.get("delta") if streamed else choice.get("message")
        if streamed and message is None:
            message = choice.get("message")
        if not isinstance(message, Mapping):
            return
        if message.get("role", "assistant") != "assistant":
            self.parts.clear()
            return
        for name in tuple(self.parts):
            text = message.get(name)
            if text is None or text == "":
                continue
            if not isinstance(text, str) or self.lengths[name] + len(text) > 64_000:
                # Never deliver a partial field, even when an invalid fragment arrives last.
                del self.parts[name]
                continue
            self.parts[name].append(text)
            self.lengths[name] += len(text)

    def publish(self, callback, key):
        message = {}
        for name, parts in self.parts.items():
            text = "".join(parts)
            if text.strip():
                message[name] = public_text(text, (key,))
        if message:
            try:
                callback({"choices": [{"message": {"role": "assistant", **message}}]})
            except Exception:
                # Optional display failures must not repeat a paid model request.
                return


class OpenAICompatClient:
    """OpenAI 兼容 /chat/completions 客户端。

    transport / client 都可注入：测试用 `httpx.MockTransport` 就完全不联网。
    默认懒加载 httpx（重依赖延迟 import），建连接也推迟到第一次调用。

    >>> client = OpenAICompatClient(transport=httpx.MockTransport(handler))
    >>> result = client.complete(request)   # 测试里不会碰网络
    """

    def __init__(
        self,
        *,
        transport: "httpx.BaseTransport | None" = None,
        client: "httpx.Client | None" = None,
        clock: Callable[[], float] | None = None,
        env: Mapping[str, str] | None = None,
        poll_s: float = 0.05,
    ) -> None:
        self._transport = transport
        self._client = client
        self._clock = clock or _monotonic
        self._env = env
        if isinstance(poll_s, bool) or not isinstance(poll_s, (int, float)) or not math.isfinite(float(poll_s)) or poll_s <= 0:
            raise ValueError("poll_s 必须是正数秒")
        self._poll_s = float(poll_s)

    # ---------------------------------------------------------------- 组装

    @staticmethod
    def endpoint(spec: ProviderSpec) -> str:
        """`{base_url}/chat/completions`；缺 base_url 是配置错误，早失败早发现。"""
        base = str(spec.base_url or "").strip().rstrip("/")
        if not base:
            raise ValueError(f"ProviderSpec({spec.name}) 缺少 base_url，无法定位 /chat/completions")
        return f"{base}/chat/completions"

    def headers(self, spec: ProviderSpec) -> dict[str, str]:
        """请求头。没有密钥就不带 Authorization（本地无鉴权 provider 是合法的）。"""
        headers = {"Content-Type": "application/json"}
        key, _source = resolve_api_key(spec, env=self._env)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _http(self) -> "httpx.Client":
        import httpx

        if self._client is None:
            self._client = httpx.Client(transport=self._transport)
        return self._client

    def close(self) -> None:
        """释放连接。注入的 client 由注入方自己关（这里也关，因为所有权已经转移给本对象）。"""
        if self._client is not None:
            self._client.close()
            self._client = None

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int(round((self._clock() - started) * 1000.0)))

    # ---------------------------------------------------------------- 调用

    def _verify(self, spec: ProviderSpec) -> None:
        if spec.managed_endpoint:
            from .catalog import CatalogError, verify_destination
            try:
                verify_destination(spec.base_url)
            except CatalogError as exc:
                raise ProviderUnavailable("服务地址校验未通过。", provider=spec.name) from exc

    def complete(self, request: CompletionRequest) -> CompletionResult:
        """发一次补全。默认非流式；request/spec 显式开启时走真实 SSE 流式。

        失败按类型抛 ContextWindowExceeded / ProviderUnavailable（含流式超时/断流）/
        ProviderBadResponse（含流式协议/空正文）/ CallCancelled。取消不切换备用。
        """
        spec = request.spec
        self._verify(spec)
        stream = resolve_streaming(request)
        callback = getattr(request, "on_governance_metadata", None)
        if request.purpose != "curator" or not callable(callback):
            return self._complete_stream(request) if stream else self._complete_json(request)
        notes = _GovernanceMetadata()
        key = resolve_api_key(spec, env=self._env)[0]
        try:
            result = self._complete_stream(request, notes=notes) if stream else self._complete_json(request)
        except LLMError as exc:
            # Do not allow an upstream error body or malformed chunk into a governance trace.
            detail = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
            detail.pop("body", None)
            raise type(exc)("治理模型请求未完成。", provider=spec.name, detail=detail) from None
        if result.finish_reason == "stop" and not (request.cancel and request.cancel.is_cancelled()):
            if not result.streamed:
                notes.add(result.raw["choices"])
            notes.publish(callback, key)
        return replace(result, raw={}, usage=replace(result.usage, raw={}))

    def _complete_json(self, request: CompletionRequest) -> CompletionResult:
        import httpx

        spec = request.spec
        payload = build_payload(request)
        url = self.endpoint(spec)
        headers = self.headers(spec)
        timeout = request.effective_timeout()
        http = self._http()

        started = self._clock()
        try:
            response = http.post(url, json=payload, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            latency_ms = self._elapsed_ms(started)
            raise ProviderUnavailable(
                f"调用超时（{timeout:g}s）：{type(exc).__name__}",
                provider=spec.name,
                detail={
                    "latency_ms": latency_ms, "timeout_s": timeout,
                    "failure_kind": "timeout", "executed": True, "partial_usage": True,
                    "timings": {"total_ms": latency_ms},
                },
            ) from exc
        except httpx.HTTPError as exc:
            latency_ms = self._elapsed_ms(started)
            detail: dict[str, Any] = {"latency_ms": latency_ms, "failure_kind": "connect_error"}
            executed = getattr(exc, "_request", None) is not None
            detail["executed"] = executed
            raise ProviderUnavailable(
                f"连接失败：{type(exc).__name__}: {_snippet(str(exc))}",
                provider=spec.name,
                detail=detail,
            ) from exc

        latency_ms = self._elapsed_ms(started)
        body_text = response.text
        if response.status_code >= 400:
            exc = classify_http_error(response.status_code, body_text, provider=spec.name)
            if isinstance(exc.detail, Mapping):
                exc.detail = {**exc.detail, "executed": True, "timings": {"total_ms": latency_ms}}
            raise exc

        try:
            body = json.loads(body_text)
        except ValueError as exc:
            raise ProviderBadResponse(
                f"返回体不是合法 JSON：{_snippet(body_text)}",
                provider=spec.name,
                detail={"status": response.status_code, "latency_ms": latency_ms,
                        "failure_kind": "bad_json", "executed": True},
            ) from exc
        return parse_completion(body, spec=spec, latency_ms=latency_ms)

    def _complete_stream(self, request: CompletionRequest, *, notes=None) -> CompletionResult:
        spec = request.spec
        cancel = request.cancel
        timeouts = resolve_timeouts(request)
        clock = self._clock
        started = clock()
        state = _StreamState(spec, timeouts, started, clock)
        conn: _SocketConn | None = None
        poll_s = self._poll_s
        try:
            if cancel is not None and cancel.is_cancelled():
                raise _StreamCancelled()
            payload = build_payload(request)
            payload["stream"] = True
            stream_options = payload.get("stream_options")
            if isinstance(stream_options, Mapping):
                merged_options = dict(stream_options)
                merged_options.setdefault("include_usage", True)
                payload["stream_options"] = merged_options
            elif stream_options is None:
                payload["stream_options"] = {"include_usage": True}

            url = self.endpoint(spec)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(f"ProviderSpec({spec.name}) 的 base_url 不是 http/https 地址")
            tls = parts.scheme == "https"
            host = parts.hostname
            port = parts.port or (443 if tls else 80)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            host_header = host
            if ":" in host and not host.startswith("["):
                host_header = f"[{host}]"
            if parts.port is not None:
                host_header += f":{parts.port}"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = self.headers(spec)
            headers.update({
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
                "Connection": "close",
                "Content-Length": str(len(body)),
                "Host": host_header,
            })
            head = (
                f"POST {path} HTTP/1.1\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                + "\r\n"
            ).encode("utf-8")

            conn = _SocketConn(host, port, tls, cancel=cancel, clock=clock, poll_s=poll_s)
            total_dl = started + timeouts.total_s
            connect_dl = started + min(timeouts.connect_s, timeouts.total_s)
            try:
                conn.connect(connect_dl)
            except _StreamCancelled:
                raise
            except _StreamExpired as exc:
                if timeouts.connect_s <= timeouts.total_s:
                    raise _stream_failure(
                        state, ConnectTimeout,
                        f"连接超时（{timeouts.connect_s:g}s 内未建立连接）",
                        "connect_timeout", executed=False, temporary=False, partial_usage=False,
                    ) from exc
                raise _stream_failure(
                    state, TotalTimeout, f"单候选总时限已用尽（{timeouts.total_s:g}s）",
                    "total_timeout", executed=False, temporary=False, partial_usage=False,
                ) from exc
            except OSError as exc:
                raise ProviderUnavailable(
                    f"连接失败：{type(exc).__name__}: {_snippet(str(exc))}",
                    provider=spec.name,
                    detail=_stream_detail(
                        state, "connect_error", executed=False, temporary=False, partial_usage=False
                    ),
                ) from exc
            state.connect_ms = state.elapsed_ms()

            try:
                conn.send_all(head + body, total_dl)
            except _StreamCancelled:
                raise
            except _StreamExpired as exc:
                raise _stream_failure(
                    state, TotalTimeout, f"发送请求前总时限已用尽（{timeouts.total_s:g}s）",
                    "total_timeout", executed=False, temporary=False, partial_usage=False,
                ) from exc
            except OSError as exc:
                raise ProviderUnavailable(
                    f"发送请求失败：{type(exc).__name__}: {_snippet(str(exc))}",
                    provider=spec.name,
                    detail=_stream_detail(
                        state, "send_error", executed=False, temporary=False, partial_usage=False
                    ),
                ) from exc
            state.executed = True

            status, resp_headers, leftover = _read_response_headers(conn, state, poll_s=poll_s)
            ctype = str(resp_headers.get("content-type") or "").lower()

            if status != 200:
                body_bytes = bytearray()
                try:
                    err_reader = _BodyReader(conn, resp_headers, leftover)
                    while len(body_bytes) < 65536:
                        if cancel is not None and cancel.is_cancelled():
                            raise _StreamCancelled()
                        now = state.now()
                        if now >= total_dl:
                            break
                        try:
                            piece = err_reader.next(max(0.001, min(poll_s, total_dl - now)), total_dl)
                        except (_StreamExpired, _StreamTruncated, OSError):
                            break
                        if piece is None:
                            continue
                        if piece == b"":
                            break
                        body_bytes.extend(piece[: 65536 - len(body_bytes)])
                except _StreamCancelled:
                    raise
                body_text = bytes(body_bytes).decode("utf-8", "replace")
                exc = classify_http_error(status, body_text, provider=spec.name)
                if isinstance(exc, LLMError):
                    status_detail = exc.detail if isinstance(exc.detail, Mapping) else {}
                    failure_kind = str(status_detail.get("failure_kind") or "http_error")
                    _augment_stream_error(
                        exc, state, failure_kind=failure_kind, executed=True,
                        temporary=False, partial_usage=False,
                    )
                raise exc

            if "text/event-stream" not in ctype and ctype.startswith("application/"):
                # 兼容服务端忽略 stream 参数直接回 JSON 的情况：按非流式结果返回，
                # 并在 streamed=False 明示；能力探测会据此判为「未支持流式」。
                reader = _BodyReader(conn, resp_headers, leftover)
                raw_bytes = bytearray()
                while True:
                    if cancel is not None and cancel.is_cancelled():
                        raise _StreamCancelled()
                    now = state.now()
                    if now >= total_dl:
                        raise _stream_failure(
                            state, TotalTimeout, f"单候选总时限已用尽（{timeouts.total_s:g}s）",
                            "total_timeout", partial_usage=True,
                        )
                    try:
                        piece = reader.next(max(0.001, min(poll_s, total_dl - now)), total_dl)
                    except _StreamExpired as exc:
                        raise _stream_failure(
                            state, TotalTimeout, f"单候选总时限已用尽（{timeouts.total_s:g}s）",
                            "total_timeout", partial_usage=True,
                        ) from exc
                    except _StreamCancelled:
                        raise
                    except _StreamTruncated as exc:
                        raise _stream_failure(
                            state, StreamInterrupted, f"JSON 响应被截断：{_snippet(str(exc))}",
                            "stream_interrupted", partial_usage=True,
                        ) from exc
                    except OSError as exc:
                        raise _stream_failure(
                            state, StreamInterrupted, f"读取 JSON 响应异常：{type(exc).__name__}",
                            "stream_interrupted", partial_usage=True,
                        ) from exc
                    if piece is None:
                        continue
                    if piece == b"":
                        break
                    raw_bytes.extend(piece)
                    if len(raw_bytes) > 4 * 1024 * 1024:
                        raise _stream_failure(
                            state, StreamProtocolError, "JSON 响应超过 4 MiB 上限",
                            "response_too_large", partial_usage=True,
                        )
                latency_ms = state.elapsed_ms()
                text_body = bytes(raw_bytes).decode("utf-8", "replace")
                try:
                    parsed = json.loads(text_body)
                except ValueError as exc:
                    raise _stream_failure(
                        state, ProviderBadResponse, f"返回体不是合法 JSON：{_snippet(text_body)}",
                        "bad_json", partial_usage=True,
                    ) from exc
                result = parse_completion(parsed, spec=spec, latency_ms=latency_ms)
                timings = state.timings(completed=True)
                return replace(
                    result,
                    streamed=False,
                    timings=CallTimings(
                        connect_ms=timings.connect_ms,
                        headers_ms=timings.headers_ms,
                        total_ms=latency_ms,
                        completed=True,
                    ),
                    executed=True,
                    temporary=False,
                )

            parser = SSEParser()
            reader = _BodyReader(conn, resp_headers, leftover)
            saw_done = False
            eof = False
            while True:
                if cancel is not None and cancel.is_cancelled():
                    raise _StreamCancelled()
                now = state.now()
                deadline, kind, cls, msg = _phase_deadline(
                    state, first_ok=state.first_response_ms is not None
                )
                if now >= deadline:
                    raise _stream_failure(state, cls, msg, kind, partial_usage=True)
                try:
                    chunk = reader.next(max(0.001, min(poll_s, deadline - now)), deadline)
                except _StreamExpired as exc:
                    raise _stream_failure(state, cls, msg, kind, partial_usage=True) from exc
                except _StreamCancelled:
                    raise
                except _StreamTruncated as exc:
                    raise _stream_failure(
                        state, StreamInterrupted,
                        f"流式响应在完成前被截断：{_snippet(str(exc))}",
                        "stream_interrupted", partial_usage=True,
                    ) from exc
                except OSError as exc:
                    raise _stream_failure(
                        state, StreamInterrupted, f"流式连接异常：{type(exc).__name__}",
                        "stream_interrupted", partial_usage=True,
                    ) from exc
                if chunk is None:
                    continue
                if chunk == b"":
                    eof = True
                    try:
                        events = parser.finish()
                    except UnicodeDecodeError as exc:
                        raise _stream_failure(
                            state, StreamProtocolError,
                            "SSE 流包含非法 UTF-8 或末尾多字节字符不完整",
                            "invalid_utf8", partial_usage=True,
                        ) from exc
                else:
                    try:
                        events = parser.feed(chunk)
                    except UnicodeDecodeError as exc:
                        raise _stream_failure(
                            state, StreamProtocolError, "SSE 流包含非法 UTF-8 字节序列",
                            "invalid_utf8", partial_usage=True,
                        ) from exc
                state.comment_lines = parser.comment_lines
                for ev in events:
                    data = ev.data
                    stripped = data.strip()
                    if stripped == "":
                        # 空 data / 注释心跳：只计数，不当作有效响应，也不重置任何时钟。
                        state.empty_heartbeats += 1
                        continue
                    if stripped == "[DONE]":
                        saw_done = True
                        break
                    try:
                        obj = json.loads(data)
                    except (ValueError, RecursionError) as exc:
                        raise _stream_failure(
                            state, StreamProtocolError, f"SSE data 不是合法 JSON：{_snippet(data)}",
                            "bad_chunk_json", partial_usage=True,
                        ) from exc
                    if not isinstance(obj, Mapping):
                        raise _stream_failure(
                            state, StreamProtocolError, f"SSE data 不是 JSON 对象：{_snippet(data)}",
                            "bad_chunk_json", partial_usage=True,
                        )
                    if "error" in obj and "choices" not in obj:
                        err = obj.get("error")
                        err_msg = err.get("message") if isinstance(err, Mapping) else str(err)
                        raise _stream_failure(
                            state, ProviderBadResponse,
                            f"流式响应返回错误：{_snippet(str(err_msg or ''))}",
                            "stream_error_payload", partial_usage=True,
                        )
                    if "choices" not in obj and "usage" not in obj:
                        raise _stream_failure(
                            state, StreamProtocolError,
                            f"SSE 数据块缺 choices/usage：{_snippet(data)}",
                            "bad_chunk_shape", partial_usage=True,
                        )
                    chunk_valid = False
                    choices = obj.get("choices")
                    if choices is not None:
                        if not isinstance(choices, list):
                            raise _stream_failure(
                                state, StreamProtocolError, "SSE choices 不是数组",
                                "bad_chunk_shape", partial_usage=True,
                            )
                        if choices:
                            first = choices[0]
                            if not isinstance(first, Mapping):
                                raise _stream_failure(
                                    state, StreamProtocolError, "SSE choices[0] 不是对象",
                                    "bad_chunk_shape", partial_usage=True,
                                )
                            delta = first.get("delta")
                            if delta is None:
                                delta = first.get("message")
                            if delta is not None and not isinstance(delta, Mapping):
                                raise _stream_failure(
                                    state, StreamProtocolError, "SSE delta 不是对象",
                                    "bad_chunk_shape", partial_usage=True,
                                )
                            if isinstance(delta, Mapping):
                                if notes is not None:
                                    notes.add(choices, streamed=True)
                                piece = _delta_text(delta.get("content"))
                                if piece:
                                    state.parts.append(piece)
                                    if state.first_token_ms is None:
                                        state.first_token_ms = state.elapsed_ms()
                                reasoning = delta.get("reasoning_content")
                                if reasoning is None:
                                    reasoning = delta.get("reasoning")
                                if isinstance(reasoning, str) and reasoning:
                                    # 不保存推理文本，只记录是否出现与字符数。
                                    state.saw_reasoning = True
                                    state.reasoning_chars += len(reasoning)
                            finish = first.get("finish_reason")
                            if finish is not None:
                                state.finish_reason = str(finish)
                            chunk_valid = True
                    usage_obj = obj.get("usage")
                    if usage_obj is not None:
                        if not isinstance(usage_obj, Mapping):
                            raise _stream_failure(
                                state, StreamProtocolError, "SSE usage 不是对象",
                                "bad_chunk_shape", partial_usage=True,
                            )
                        if usage_obj:
                            state.reported_usage.update(dict(usage_obj))
                            chunk_valid = True
                    if chunk_valid:
                        now_valid = state.now()
                        if state.first_response_ms is None:
                            state.first_response_ms = state.elapsed_ms()
                        elif state.last_valid_at is not None:
                            gap = max(0, int(round((now_valid - state.last_valid_at) * 1000.0)))
                            state.stall_ms = gap if state.stall_ms is None else max(state.stall_ms, gap)
                        state.last_valid_at = now_valid
                        state.chunks += 1
                if saw_done or eof:
                    break

            if not saw_done and state.finish_reason is None:
                raise _stream_failure(
                    state, StreamInterrupted,
                    "SSE 流在 finish_reason/[DONE] 前结束",
                    "stream_interrupted", partial_usage=True,
                )
            text = "".join(state.parts)
            timings = state.timings(completed=True)
            latency_ms = int(timings.total_ms or 0)
            usage = parse_usage(
                {"usage": state.reported_usage} if state.reported_usage else {},
                provider=spec.name, model_id=spec.model_id, latency_ms=latency_ms,
            )
            if not text.strip():
                exc = _stream_failure(
                    state, ProviderBadResponse,
                    "模型仅返回思考/空白内容，没有可见正文。" if state.saw_reasoning
                    else "模型返回空正文，请尝试下一候选。",
                    "reasoning_only" if state.saw_reasoning else "empty_content",
                    executed=True, temporary=True, partial_usage=False, completed=True,
                )
                exc.detail["usage"] = {
                    key: getattr(usage, key)
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
                }
                raise exc
            finish_reason = state.finish_reason or "stop"
            raw = {
                "streamed": True,
                "chunks": state.chunks,
                "heartbeats": timings.heartbeats,
                "usage": dict(state.reported_usage),
                "finish_reason": finish_reason,
                "timeouts": timeouts.to_trace(),
            }
            return CompletionResult(
                text=text,
                usage=usage,
                spec=spec,
                finish_reason=finish_reason,
                raw=raw,
                streamed=True,
                timings=timings,
                executed=True,
                temporary=False,
            )
        except _StreamCancelled:
            raise _stream_failure(
                state, CallCancelled, "调用已取消", "cancelled",
                partial_usage=bool(state.executed),
            ) from None
        except LLMError:
            raise
        except OSError as exc:
            raise _stream_failure(
                state, StreamInterrupted, f"流式连接异常：{type(exc).__name__}",
                "stream_interrupted", partial_usage=bool(state.executed),
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    def probe_tools(self, spec: ProviderSpec, *, timeout_s: float | None = None, cancel: Any = None) -> dict[str, Any]:
        """显式能力探测：强制一次哑工具调用，返回原始 JSON 对象；普通 complete 永远不用 tools。"""
        import httpx

        self._verify(spec)
        if cancel is not None and cancel.is_cancelled():
            raise CallCancelled("调用已取消", provider=spec.name)
        payload = {
            "model": spec.model_id,
            "messages": [
                {"role": "system", "content": "This is an explicit capability probe. Call the probe_ping tool."},
                {"role": "user", "content": "Call probe_ping now."},
            ],
            "temperature": 0,
            "max_tokens": min(64, spec.max_output_tokens),
            "tools": [{
                "type": "function",
                "function": {
                    "name": "probe_ping",
                    "description": "Capability probe acknowledgement.",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                },
            }],
            "tool_choice": {"type": "function", "function": {"name": "probe_ping"}},
        }
        timeout = float(timeout_s if timeout_s is not None else spec.timeout_s)
        http = self._http()
        try:
            response = http.post(self.endpoint(spec), json=payload, headers=self.headers(spec), timeout=timeout)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailable(
                f"能力探测超时（{timeout:g}s）：{type(exc).__name__}", provider=spec.name,
                detail={"failure_kind": "timeout", "timeout_s": timeout, "executed": True},
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(
                f"能力探测连接失败：{type(exc).__name__}: {_snippet(str(exc))}", provider=spec.name,
                detail={"failure_kind": "connect_error", "executed": False},
            ) from exc
        if response.status_code >= 400:
            exc = classify_http_error(response.status_code, response.text, provider=spec.name)
            if isinstance(exc.detail, Mapping):
                exc.detail = {**exc.detail, "executed": True}
            raise exc
        try:
            body = json.loads(response.text)
        except ValueError as exc:
            raise ProviderBadResponse(
                f"能力探测返回体不是合法 JSON：{_snippet(response.text)}", provider=spec.name,
                detail={"status": response.status_code, "failure_kind": "bad_json", "executed": True},
            ) from exc
        if not isinstance(body, Mapping):
            raise ProviderBadResponse(
                "能力探测返回体不是 JSON 对象", provider=spec.name,
                detail={"failure_kind": "bad_json", "executed": True},
            )
        return dict(body)


def client_factory_default() -> "OpenAICompatClient":
    """默认客户端工厂（failover 用）。返回新实例，便于并发下各自持连接。"""
    return OpenAICompatClient()
