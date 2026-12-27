"""tests.llm · W5 流式请求、SSE 解析、分维时限、取消与备用不拼接。

全部使用 127.0.0.1 的临时 HTTP 替身；不联网、不使用真实密钥或真实模型。
可直接运行：python -B tests/llm/test_streaming.py
"""
from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.llm import routing  # noqa: E402
from wxbot_studio.llm.failover import FailoverChain  # noqa: E402
from wxbot_studio.llm.providers import OpenAICompatClient  # noqa: E402
from wxbot_studio.llm.streaming import SSEParser  # noqa: E402
from wxbot_studio.llm.types import (  # noqa: E402
    CallCancelled,
    CallTimeouts,
    CompletionRequest,
    ConnectTimeout,
    ContextWindowExceeded,
    FirstResponseTimeout,
    ProviderBadResponse,
    ProviderSpec,
    ProviderUnavailable,
    StreamInterrupted,
    StreamProtocolError,
    StreamStallTimeout,
    TotalTimeout,
)


# ---------------------------------------------------------------- 本地 HTTP 替身

class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # 断开/取消后写失败不打印堆栈
        pass


@contextlib.contextmanager
def stub_server(responder):
    seen: list[dict[str, Any]] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = None
            record = {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "payload": payload,
            }
            with lock:
                seen.append(record)
            try:
                responder(self, payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                pass
            finally:
                self.close_connection = True

        def finish(self):
            try:
                super().finish()
            except OSError:
                pass

    server = _Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _write_chunk(h, data: bytes) -> None:
    h.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
    h.wfile.flush()


def _start_sse(h, *, status: int = 200, chunked: bool = True, content_length: int | None = None) -> None:
    h.send_response(status)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    if chunked:
        h.send_header("Transfer-Encoding", "chunked")
    if content_length is not None:
        h.send_header("Content-Length", str(content_length))
    h.send_header("Connection", "close")
    h.end_headers()
    h.wfile.flush()
    h.close_connection = True


def _end_chunks(h) -> None:
    h.wfile.write(b"0\r\n\r\n")
    h.wfile.flush()
    # 让本机回环把已写出的终端块/尾数据交付后再关连接，避免 Windows 关闭竞态吞掉数据。
    time.sleep(0.02)


def _send_json(h, status: int, body: Any) -> None:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(raw)))
    h.send_header("Connection", "close")
    h.end_headers()
    h.wfile.write(raw)
    h.wfile.flush()
    h.close_connection = True


def _chunk(content: str | None = None, *, finish: str | None = None, reasoning: str | None = None,
           role: str | None = None, usage: dict[str, Any] | None = None,
           choices_empty: bool = False) -> bytes:
    if choices_empty:
        body: dict[str, Any] = {"choices": [], "usage": usage or {}}
    else:
        delta: dict[str, Any] = {}
        if role is not None:
            delta["role"] = role
        if content is not None:
            delta["content"] = content
        if reasoning is not None:
            delta["reasoning_content"] = reasoning
        body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage is not None:
            body["usage"] = usage
    return b"data: " + json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n"


_DONE = b"data: [DONE]\n\n"


def _spec(base_url: str, name: str = "stub", model: str = "model-x", **kwargs: Any) -> ProviderSpec:
    data: dict[str, Any] = {
        "name": name,
        "model_id": model,
        "context_window": 8192,
        "max_output_tokens": 1024,
        "base_url": base_url,
        "timeout_s": 3.0,
    }
    data.update(kwargs)
    return ProviderSpec(**data)


def _request(spec: ProviderSpec, **kwargs: Any) -> CompletionRequest:
    data: dict[str, Any] = {
        "messages": ({"role": "user", "content": "测试流式"},),
        "spec": spec,
        "temperature": 0.0,
        "stream": True,
    }
    data.update(kwargs)
    return CompletionRequest(**data)


def _timeouts(*, connect: float = 1.0, first: float = 1.0, stall: float = 1.0, total: float = 3.0) -> CallTimeouts:
    return CallTimeouts(connect_s=connect, first_response_s=first, stall_s=stall, total_s=total)


# ---------------------------------------------------------------- SSE 增量解析

def test_sse_parser_handles_split_utf8_multiline_crlf_comments_and_pending():
    parser = SSEParser()
    raw = (
        ": keepalive\r\n\r\n"
        "event: message\r\nid: 7\r\nretry: 1200\r\n"
        'data: {"a":\r\n'
        'data: "你好"}\r\n\r\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    events = []
    # 逐字节喂入：覆盖 data: 跨包、CRLF 被切开、多字节 UTF-8 字符被切开。
    for byte in raw:
        events.extend(parser.feed(bytes([byte])))
    assert len(events) == 2, events
    assert events[0].event == "message"
    assert events[0].id == "7" and events[0].retry_ms == 1200
    assert events[0].data == '{"a":\n"你好"}'
    assert events[1].data == "[DONE]"
    assert parser.comment_lines == 1
    assert parser.blank_lines >= 1

    pending = SSEParser()
    assert pending.feed(b"data: x\n") == []
    assert pending.finish() == []
    assert pending.pending is True, "没有终止空行的半截事件不得派发"

    try:
        SSEParser().feed(b"\xff")
    except UnicodeDecodeError:
        pass
    else:
        raise AssertionError("非法 UTF-8 必须由增量解码器报错")


# ---------------------------------------------------------------- 真实本地流式

def test_streaming_http_fragmented_unicode_usage_finish_and_no_reasoning_leak():
    internal = "内部推理绝不外泄"

    def responder(h, payload):
        _start_sse(h)
        pieces = [
            b": keepalive\n\n",
            _chunk(role="assistant"),
            _chunk(reasoning=internal),
            b"data:\n\n",
            _chunk("你好，"),
            _chunk("世界！"),
            _chunk(finish="stop"),
            _chunk(choices_empty=True, usage={
                "prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
                "prompt_cache_hit_tokens": 9,
            }),
            _DONE,
        ]
        # 每段再切成 5 字节小块，确保 data: 字段与中文字符跨网络包。
        delay_between_events = {1: 0.04, 2: 0.04, 4: 0.04}
        for index, piece in enumerate(pieces):
            if index in delay_between_events:
                time.sleep(delay_between_events[index])
            for start in range(0, len(piece), 5):
                _write_chunk(h, piece[start:start + 5])
                time.sleep(0.001)
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        spec = _spec(url)
        client = OpenAICompatClient()
        try:
            result = client.complete(_request(spec))
        finally:
            client.close()
        assert len(seen) == 1
        sent = seen[0]["payload"]
        assert sent["stream"] is True
        assert sent["stream_options"] == {"include_usage": True}
        assert "tools" not in sent and "tool_choice" not in sent
        assert seen[0]["headers"]["accept"] == "text/event-stream"
        assert result.text == "你好，世界！"
        assert result.streamed is True and result.executed is True and result.temporary is False
        assert result.finish_reason == "stop"
        assert result.usage.prompt_tokens == 12
        assert result.usage.completion_tokens == 5
        assert result.usage.total_tokens == 17
        assert result.usage.raw.get("prompt_cache_hit_tokens") == 9
        assert result.usage.partial is False
        assert result.timings is not None and result.timings.completed is True
        assert result.timings.connect_ms is not None and result.timings.connect_ms >= 0
        assert result.timings.headers_ms is not None and result.timings.headers_ms >= 0
        assert result.timings.first_response_ms is not None
        assert result.timings.first_token_ms is not None
        # 首个有效响应是 role/reasoning 块；首字在正文块才出现，晚于首有效响应。
        assert result.timings.first_token_ms >= result.timings.first_response_ms + 20, result.timings.to_trace()
        assert result.timings.total_ms >= result.timings.first_token_ms
        assert result.timings.chunks >= 6
        assert result.usage.latency_ms == result.timings.total_ms
        assert internal not in result.text
        assert internal not in json.dumps(result.raw, ensure_ascii=False)
        assert internal not in json.dumps(result.timings.to_trace(), ensure_ascii=False)


def test_comments_and_empty_heartbeats_do_not_extend_first_response_timeout():
    def responder(h, payload):
        _start_sse(h)
        for index in range(300):
            _write_chunk(h, b": keepalive\n\n" if index % 2 == 0 else b"data:\n\n")
            time.sleep(0.02)

    with stub_server(responder) as (url, seen):
        spec = _spec(url)
        client = OpenAICompatClient()
        timeout = _timeouts(connect=1.0, first=0.12, stall=1.0, total=3.0)
        started = time.monotonic()
        try:
            client.complete(_request(spec, timeouts=timeout))
        except FirstResponseTimeout as exc:
            elapsed = time.monotonic() - started
            assert 0.08 <= elapsed < 1.0, elapsed
            assert exc.code == "first_response_timeout"
            detail = exc.detail
            assert detail["failure_kind"] == "first_response_timeout"
            assert detail["executed"] is True
            assert detail["temporary"] is False
            assert detail["partial_usage"] is True
            assert detail["usage"] == {}, "未报用量时不得写 0"
            assert detail["discarded_chars"] == 0
            assert detail["timeouts"] == {"connect_s": 1.0, "first_response_s": 0.12, "stall_s": 1.0, "total_s": 3.0}
            assert detail["timings"]["heartbeats"] >= 1, detail["timings"]
            assert detail["timings"]["first_response_ms"] is None
            assert "心跳" in exc.message
            assert len(seen) == 1
        except Exception as exc:
            raise AssertionError(f"应为首有效响应超时，实际 {type(exc).__name__}: {exc}") from exc
        else:
            raise AssertionError("只有心跳不得成功")
        finally:
            client.close()


def test_heartbeats_do_not_extend_stall_timeout_and_partial_usage_is_preserved():
    def responder(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("开头"))
        _write_chunk(h, _chunk(choices_empty=True, usage={"prompt_tokens": 7, "completion_tokens": 2}))
        for index in range(200):
            _write_chunk(h, b": ping\n\n" if index % 2 == 0 else b"data:\n\n")
            time.sleep(0.02)

    with stub_server(responder) as (url, seen):
        spec = _spec(url)
        client = OpenAICompatClient()
        timeout = _timeouts(connect=1.0, first=0.6, stall=0.12, total=3.0)
        started = time.monotonic()
        try:
            client.complete(_request(spec, timeouts=timeout))
        except StreamStallTimeout as exc:
            elapsed = time.monotonic() - started
            assert 0.1 <= elapsed < 1.0, elapsed
            detail = exc.detail
            assert detail["failure_kind"] == "stream_stall_timeout"
            assert detail["executed"] is True and detail["temporary"] is True
            assert detail["partial_usage"] is True
            assert detail["discarded_chars"] == 2
            assert detail["usage"] == {"prompt_tokens": 7, "completion_tokens": 2}, "缺失 total_tokens 不得补 0"
            assert "开头" not in str(exc) and "开头" not in json.dumps(detail, ensure_ascii=False)
            assert detail["timings"]["first_response_ms"] is not None
            assert detail["timings"]["first_token_ms"] is not None
            assert detail["timings"]["heartbeats"] >= 1
            assert len(seen) == 1
        except Exception as exc:
            raise AssertionError(f"应为持续停滞超时，实际 {type(exc).__name__}: {exc}") from exc
        else:
            raise AssertionError("正文后只有心跳必须超时")
        finally:
            client.close()


def test_total_timeout_is_hard_cap_even_if_valid_chunks_keep_arriving():
    def responder(h, payload):
        _start_sse(h)
        for _ in range(100):
            _write_chunk(h, _chunk("滴"))
            time.sleep(0.03)

    with stub_server(responder) as (url, seen):
        spec = _spec(url)
        client = OpenAICompatClient()
        timeout = _timeouts(connect=0.5, first=1.0, stall=0.5, total=0.16)
        started = time.monotonic()
        try:
            client.complete(_request(spec, timeouts=timeout))
        except TotalTimeout as exc:
            elapsed = time.monotonic() - started
            assert 0.12 <= elapsed < 0.9, elapsed
            detail = exc.detail
            assert detail["failure_kind"] == "total_timeout"
            assert detail["executed"] is True and detail["temporary"] is True
            assert detail["partial_usage"] is True
            assert detail["discarded_chars"] >= 1
            assert detail["usage"] == {}
            assert "滴" not in str(exc) and "滴" not in json.dumps(detail, ensure_ascii=False)
            assert detail["timeouts"]["total_s"] == 0.16
        except Exception as exc:
            raise AssertionError(f"应为总时限超时，实际 {type(exc).__name__}: {exc}") from exc
        else:
            raise AssertionError("总时限必须覆盖持续有效但过长的流")
        finally:
            client.close()


def test_abrupt_eof_before_terminal_marker_is_interrupted_without_leaking_partial_text():
    def responder(h, payload):
        _start_sse(h, chunked=False, content_length=4096)
        raw = _chunk("半截内容") + _chunk(choices_empty=True, usage={
            "prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12,
        })
        h.wfile.write(raw)
        h.wfile.flush()
        # 声明了更长的 Content-Length，未发 finish_reason/[DONE] 就断开。
        time.sleep(0.05)
        h.close_connection = True

    with stub_server(responder) as (url, seen):
        spec = _spec(url)
        client = OpenAICompatClient()
        try:
            client.complete(_request(spec))
        except StreamInterrupted as exc:
            assert isinstance(exc, ProviderUnavailable)
            detail = exc.detail
            assert detail["failure_kind"] == "stream_interrupted"
            assert detail["executed"] is True and detail["temporary"] is True
            assert detail["partial_usage"] is True
            assert detail["discarded_chars"] == 4
            assert detail["usage"] == {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}
            assert "半截内容" not in str(exc) and "半截内容" not in json.dumps(detail, ensure_ascii=False)
        except Exception as exc:
            raise AssertionError(f"应为断流中断，实际 {type(exc).__name__}: {exc}") from exc
        else:
            raise AssertionError("未完成流不得成功")
        finally:
            client.close()


def test_clean_chunked_eof_without_finish_or_done_is_still_interrupted():
    def responder(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("没有结束标记"))
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        client = OpenAICompatClient()
        try:
            client.complete(_request(_spec(url)))
        except StreamInterrupted as exc:
            assert exc.detail["failure_kind"] == "stream_interrupted"
            assert exc.detail["temporary"] is True
            assert exc.detail["discarded_chars"] == 6
        else:
            raise AssertionError("缺 finish_reason 与 [DONE] 的 EOF 必须算异常结束")
        finally:
            client.close()


def test_bad_json_and_invalid_utf8_are_protocol_errors_with_diagnostics():
    def bad_json(h, payload):
        _start_sse(h)
        _write_chunk(h, b'data: {"choices": [\n\n')
        _end_chunks(h)

    def bad_utf8(h, payload):
        _start_sse(h)
        _write_chunk(h, b"data: \xff\xfe\n\n")
        _end_chunks(h)

    client = OpenAICompatClient()
    try:
        with stub_server(bad_json) as (url, _seen):
            try:
                client.complete(_request(_spec(url, model="bad-json")))
            except StreamProtocolError as exc:
                assert isinstance(exc, ProviderBadResponse)
                assert exc.code == "stream_protocol_error"
                assert exc.detail["failure_kind"] == "bad_chunk_json"
                assert exc.detail["executed"] is True
                assert exc.detail["partial_usage"] is True
                assert exc.detail["temporary"] is False
            else:
                raise AssertionError("坏 JSON 必须报协议错误")
        with stub_server(bad_utf8) as (url, _seen):
            try:
                client.complete(_request(_spec(url, model="bad-utf8")))
            except StreamProtocolError as exc:
                assert exc.detail["failure_kind"] == "invalid_utf8"
                assert exc.detail["executed"] is True
            else:
                raise AssertionError("非法 UTF-8 必须报协议错误")
    finally:
        client.close()


def test_reasoning_only_and_whitespace_streams_fail_without_exposing_reasoning_or_zero_usage():
    internal = "私有思考链"

    def responder(h, payload):
        _start_sse(h)
        if payload["model"] == "model-reason":
            _write_chunk(h, _chunk(role="assistant"))
            _write_chunk(h, _chunk(reasoning=internal + "内容"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16,
            }))
        else:
            _write_chunk(h, _chunk("  \n"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5,
            }))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    client = OpenAICompatClient()
    try:
        with stub_server(responder) as (url, seen):
            spec = _spec(url, model="model-reason")
            try:
                client.complete(_request(spec))
            except ProviderBadResponse as exc:
                detail = exc.detail
                assert detail["failure_kind"] == "reasoning_only"
                assert detail["executed"] is True and detail["temporary"] is True
                assert detail["partial_usage"] is False
                assert detail["discarded_chars"] == 0
                assert detail["saw_reasoning"] is True and detail["reasoning_chars"] == len(internal + "内容")
                assert detail["usage"] == {
                    "prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16,
                    "latency_ms": detail["usage"]["latency_ms"],
                }
                assert internal not in str(exc) and internal not in json.dumps(detail, ensure_ascii=False)
                assert detail["timings"]["completed"] is True
            else:
                raise AssertionError("只有 reasoning 的流不得成功")
            try:
                client.complete(_request(_spec(url, model="model-space")))
            except ProviderBadResponse as exc:
                assert exc.detail["failure_kind"] == "empty_content"
                assert exc.detail["discarded_chars"] == 3
                assert exc.detail["usage"]["prompt_tokens"] == 4
                assert exc.detail["usage"]["total_tokens"] == 5
            else:
                raise AssertionError("空白正文不得成功")
            assert len(seen) == 2
    finally:
        client.close()


def test_stream_completion_without_usage_chunk_keeps_usage_unknown_not_zero():
    def responder(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("没有用量块"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(responder) as (url, _seen):
        client = OpenAICompatClient()
        try:
            result = client.complete(_request(_spec(url)))
        finally:
            client.close()
        assert result.text == "没有用量块" and result.streamed is True
        assert result.usage.prompt_tokens is None
        assert result.usage.completion_tokens is None
        assert result.usage.total_tokens is None
        assert result.usage.raw == {}
        assert result.usage.latency_ms is not None and result.usage.latency_ms >= 0
        assert result.finish_reason == "stop"


def test_stream_request_answered_with_json_is_valid_but_marked_not_streamed():
    def responder(h, payload):
        assert payload["stream"] is True
        _send_json(h, 200, {
            "choices": [{"message": {"role": "assistant", "content": "服务端忽略了流式参数"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        })

    with stub_server(responder) as (url, _seen):
        client = OpenAICompatClient()
        try:
            result = client.complete(_request(_spec(url)))
        finally:
            client.close()
        assert result.text == "服务端忽略了流式参数"
        assert result.streamed is False
        assert result.executed is True and result.temporary is False
        assert result.usage.total_tokens == 7
        assert result.timings is not None and result.timings.completed is True


# ---------------------------------------------------------------- 限流 / 超窗 / 备用

def test_rate_limit_and_context_overflow_in_stream_mode_and_failover():
    def responder(h, payload):
        model = payload.get("model")
        if model == "model-rate":
            _send_json(h, 429, {"error": {"message": "rate limit exceeded"}})
        elif model == "model-overflow":
            _send_json(h, 400, {"error": {"message": "maximum context length is 8192 tokens"}})
        else:
            _start_sse(h)
            _write_chunk(h, _chunk("限流后的备用回复"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}))
            _write_chunk(h, _DONE)
            _end_chunks(h)

    with stub_server(responder) as (url, seen):
        specs = {
            "a": _spec(url, "a", "model-rate"),
            "b": _spec(url, "b", "model-good"),
            "overflow": _spec(url, "overflow", "model-overflow"),
        }
        client = OpenAICompatClient()
        try:
            try:
                client.complete(_request(specs["overflow"]))
            except ContextWindowExceeded as exc:
                assert exc.detail["failure_kind"] == "context_window_exceeded"
                assert exc.detail["status"] == 400
                assert exc.detail["executed"] is True
            else:
                raise AssertionError("流式 400 超窗必须报 ContextWindowExceeded")
        finally:
            client.close()

        chain = FailoverChain(specs, ["a", "b"])
        result = chain.complete(_request(specs["a"]))
        assert result.text == "限流后的备用回复" and result.spec.name == "b"
        attempts = chain.attempts_trace()
        first = attempts[0]
        assert first["provider"] == "a" and first["ok"] is False
        assert first["reason_code"] == ProviderUnavailable.code
        assert first["error_code"] == ProviderUnavailable.code
        assert first["failure_kind"] == "rate_limited"
        assert first["executed"] is True and first["temporary"] is False
        assert first["partial_usage"] is False
        assert first["usage"] == {}
        assert first["timings"]["total_ms"] is not None
        assert attempts[1]["ok"] is True and attempts[1]["usage"]["total_tokens"] == 5
        assert [entry["payload"].get("model") for entry in seen] == [
            "model-overflow", "model-rate", "model-good",
        ]
        json.dumps(attempts, ensure_ascii=False)


def test_failover_discards_partial_stream_and_never_concatenates_two_models():
    def responder(h, payload):
        model = payload.get("model")
        _start_sse(h)
        if model == "model-a":
            _write_chunk(h, _chunk("甲模型半截"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25,
            }))
            h.wfile.flush()
            time.sleep(0.05)
            h.close_connection = True
            # 不发终止块 / finish_reason / [DONE]，直接断开。
            try:
                h.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        _write_chunk(h, _chunk("乙模型完整回复"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(h, _chunk(choices_empty=True, usage={
            "prompt_tokens": 30, "completion_tokens": 4, "total_tokens": 34,
        }))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        specs = {
            "a": _spec(url, "a", "model-a"),
            "b": _spec(url, "b", "model-b"),
        }
        chain = FailoverChain(specs, ["a", "b"])
        timeout = _timeouts(connect=1.0, first=1.0, stall=1.0, total=3.0)
        result = chain.complete(_request(specs["a"], timeouts=timeout))
        assert result.text == "乙模型完整回复"
        assert "甲模型" not in result.text
        assert result.spec.name == "b" and result.usage.total_tokens == 34
        assert result.streamed is True and result.temporary is False
        attempts = chain.attempts_trace()
        assert [a["provider"] for a in attempts] == ["a", "b"]
        first, second = attempts
        assert first["ok"] is False and first["sent"] is True and first["executed"] is True
        assert first["reason_code"] == StreamInterrupted.code == "stream_interrupted"
        assert first["failure_kind"] == "stream_interrupted"
        assert first["temporary"] is True and first["partial_usage"] is True
        assert first["discarded_chars"] == len("甲模型半截")
        assert first["usage"] == {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}
        assert first["timings"]["first_token_ms"] is not None
        assert "甲模型半截" not in json.dumps(attempts, ensure_ascii=False)
        assert second["ok"] is True and second["temporary"] is False and second["partial_usage"] is False
        assert second["usage"]["total_tokens"] == 34
        assert second["timings"]["first_token_ms"] is not None
        assert [s["payload"]["model"] for s in seen] == ["model-a", "model-b"], "同一失败候选不重试，备用只请求一次"
        json.dumps(attempts, ensure_ascii=False)


def test_failover_retains_usage_of_reasoning_only_failed_candidate():
    def responder(h, payload):
        _start_sse(h)
        if payload["model"] == "model-reason":
            _write_chunk(h, _chunk(role="assistant"))
            _write_chunk(h, _chunk(reasoning="不外泄推理"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
            }))
        else:
            _write_chunk(h, _chunk("备用可用"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5,
            }))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        specs = {
            "a": _spec(url, "a", "model-reason"),
            "b": _spec(url, "b", "model-ok"),
        }
        chain = FailoverChain(specs, ["a", "b"])
        result = chain.complete(_request(specs["a"]))
        assert result.text == "备用可用"
        attempts = chain.attempts_trace()
        assert attempts[0]["ok"] is False
        assert attempts[0]["reason_code"] == ProviderBadResponse.code
        assert attempts[0]["failure_kind"] == "reasoning_only"
        assert attempts[0]["temporary"] is True and attempts[0]["partial_usage"] is False
        assert attempts[0]["discarded_chars"] == 0
        assert attempts[0]["usage"]["total_tokens"] == 15
        assert attempts[1]["ok"] is True and attempts[1]["usage"]["total_tokens"] == 5
        assert len(seen) == 2


def test_each_candidate_has_independent_time_budget_from_its_own_start():
    def slow_a(h, payload):
        _start_sse(h)
        for _ in range(100):
            _write_chunk(h, b": heartbeat\n\n")
            time.sleep(0.02)

    def slow_b(h, payload):
        time.sleep(0.25)
        _start_sse(h)
        _write_chunk(h, _chunk("独立计时成功"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(h, _chunk(choices_empty=True, usage={
            "prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2,
        }))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(slow_a) as (url_a, _seen_a), stub_server(slow_b) as (url_b, _seen_b):
        specs = {
            "a": _spec(url_a, "a", "model-a", timeout_s=2.0, first_response_timeout_s=0.4),
            "b": _spec(url_b, "b", "model-b", timeout_s=0.45, first_response_timeout_s=0.4),
        }
        chain = FailoverChain(specs, ["a", "b"])
        started = time.monotonic()
        result = chain.complete(_request(specs["a"]))
        total_elapsed = time.monotonic() - started
        assert result.text == "独立计时成功" and result.spec.name == "b"
        attempts = chain.attempts_trace()
        first, second = attempts
        assert first["ok"] is False and first["failure_kind"] == "first_response_timeout"
        assert first["timeouts"]["first_response_s"] == 0.4
        assert first["latency_ms"] >= 350
        assert second["ok"] is True
        assert second["timeouts"]["total_s"] == 0.45
        assert second["timings"]["total_ms"] >= 200, "备用没沿用第一家已消耗的时间"
        # 总耗时约 0.4 + 0.25；若把第一家的超时暗中扣到第二家，0.45-0.4 不足以等到 0.25s 的响应。
        assert 0.6 <= total_elapsed < 1.5, total_elapsed


# ---------------------------------------------------------------- 取消

def test_cancellation_interrupts_blocked_stream_promptly_and_does_not_try_backup():
    def busy_a(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("临时正文"))
        for _ in range(300):
            _write_chunk(h, b": waiting\n\n")
            time.sleep(0.02)

    def backup_b(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("不应请求备用"))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(busy_a) as (url_a, seen_a), stub_server(backup_b) as (url_b, seen_b):
        specs = {
            "a": _spec(url_a, "a", "model-a"),
            "b": _spec(url_b, "b", "model-b"),
        }
        from wxbot_studio.llm.types import CancelToken
        token = CancelToken()
        caught = None
        timer = threading.Timer(0.10, token.cancel)
        chain = FailoverChain(specs, ["a", "b"])
        timeout = _timeouts(connect=1.0, first=2.0, stall=2.0, total=3.0)
        started = time.monotonic()
        timer.start()
        try:
            chain.complete(_request(specs["a"], timeouts=timeout), cancel=token)
        except CallCancelled as exc:
            elapsed = time.monotonic() - started
            caught = exc
        else:
            raise AssertionError("取消必须抛 CallCancelled")
        finally:
            timer.cancel()
        assert caught is not None
        assert 0.09 <= elapsed < 0.8, f"阻塞读必须在下限附近响应取消，实际 {elapsed}"
        detail = caught.detail
        assert detail["cancelled"] is True and detail["failure_kind"] == "cancelled"
        assert detail["executed"] is True and detail["temporary"] is True
        assert detail["partial_usage"] is True and detail["discarded_chars"] == 4
        assert detail["usage"] == {}
        assert "临时正文" not in str(caught) and "临时正文" not in json.dumps(detail, ensure_ascii=False)
        attempts = chain.attempts_trace()
        assert len(attempts) == 1, "取消后不得切换备用"
        assert attempts[0]["provider"] == "a" and attempts[0]["ok"] is False
        assert attempts[0]["reason_code"] == "cancelled" and attempts[0]["failure_kind"] == "cancelled"
        assert attempts[0]["executed"] is True and attempts[0]["temporary"] is True
        assert attempts[0]["partial_usage"] is True and attempts[0]["discarded_chars"] == 4
        assert seen_a and len(seen_b) == 0, "取消后备用的本地替身不得收到请求"


def test_cancel_while_waiting_for_response_headers_returns_promptly():
    def slow_headers(h, payload):
        time.sleep(0.8)
        _start_sse(h)
        _write_chunk(h, _chunk("太迟"))
        _end_chunks(h)

    with stub_server(slow_headers) as (url, seen):
        from wxbot_studio.llm.types import CancelToken
        token = CancelToken()
        timer = threading.Timer(0.08, token.cancel)
        client = OpenAICompatClient()
        timeout = _timeouts(connect=1.0, first=2.0, stall=2.0, total=3.0)
        started = time.monotonic()
        timer.start()
        caught = None
        try:
            client.complete(_request(_spec(url), timeouts=timeout, cancel=token))
        except CallCancelled as exc:
            elapsed = time.monotonic() - started
            caught = exc
        else:
            raise AssertionError("等待响应头时也必须能取消")
        finally:
            timer.cancel()
            client.close()
        assert caught is not None
        assert 0.07 <= elapsed < 0.6, elapsed
        assert caught.detail["executed"] is True
        assert caught.detail["temporary"] is False
        assert caught.detail["partial_usage"] is True
        assert caught.detail["failure_kind"] == "cancelled"
        assert caught.detail["timings"]["headers_ms"] is None
        assert len(seen) == 1


def test_pre_cancelled_chain_does_not_connect_or_send_and_marks_not_executed():
    def responder(h, payload):
        _start_sse(h)
        _write_chunk(h, _chunk("不应到达"))
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        from wxbot_studio.llm.types import CancelToken
        token = CancelToken()
        token.cancel()
        specs = {"a": _spec(url, "a")}
        chain = FailoverChain(specs, ["a"])
        try:
            chain.complete(_request(specs["a"]), cancel=token)
        except CallCancelled as exc:
            attempts = chain.attempts_trace()
            assert len(attempts) == 1
            assert attempts[0]["sent"] is False and attempts[0]["executed"] is False
            assert attempts[0]["reason_code"] == "cancelled"
            assert attempts[0]["failure_kind"] == "cancelled"
            assert exc.detail["attempts"][0]["sent"] is False
        else:
            raise AssertionError("预先取消必须直接抛 CallCancelled")
        assert seen == [], "取消发生在任何请求之前，不得连接服务"
        client = OpenAICompatClient()
        try:
            try:
                client.complete(_request(_spec(url), cancel=token))
            except CallCancelled as exc:
                assert exc.detail["executed"] is False and exc.detail["partial_usage"] is False
            else:
                raise AssertionError("客户端直接调用也必须尊重预先取消")
        finally:
            client.close()
        assert seen == []


# ---------------------------------------------------------------- 默认兼容与配置

def test_non_streaming_default_remains_and_streaming_is_opt_in():
    def responder(h, payload):
        if payload.get("stream") is True:
            _start_sse(h)
            _write_chunk(h, _chunk("显式开启流式"))
            _write_chunk(h, _chunk(finish="stop"))
            _write_chunk(h, _chunk(choices_empty=True, usage={
                "prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4,
            }))
            _write_chunk(h, _DONE)
            _end_chunks(h)
        else:
            _send_json(h, 200, {
                "choices": [{"message": {"role": "assistant", "content": "非流式旧路径"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11},
            })

    with stub_server(responder) as (url, seen):
        client = OpenAICompatClient()
        try:
            # 1) 即使声明 supports_streaming=True，默认仍走原来的非流式请求。
            declared = _spec(url)
            declared = ProviderSpec.from_mapping({
                "provider": "declared", "model_id": "model-x", "context_window": 8192,
                "max_output_tokens": 128, "base_url": url, "supports_streaming": True,
            })
            result1 = client.complete(CompletionRequest(
                messages=({"role": "user", "content": "hello"},), spec=declared,
            ))
            assert result1.text == "非流式旧路径" and result1.streamed is False
            assert "stream" not in seen[-1]["payload"], "默认非流式请求体不得出现 stream"
            assert result1.usage.total_tokens == 11
            assert result1.timings is not None and result1.timings.total_ms is not None
            assert result1.timings.completed is True

            # 2) 配置 use_streaming=True 生效，真实走 SSE。
            streaming_spec = _spec(url, "stream-spec", use_streaming=True)
            result2 = client.complete(CompletionRequest(
                messages=({"role": "user", "content": "hello"},), spec=streaming_spec,
            ))
            assert result2.text == "显式开启流式" and result2.streamed is True
            assert seen[-1]["payload"]["stream"] is True

            # 3) 请求级 stream=False 或显式 use_streaming=True 别名都可用。
            result3 = client.complete(CompletionRequest(
                messages=({"role": "user", "content": "hello"},), spec=streaming_spec, stream=False,
            ))
            assert result3.text == "非流式旧路径" and result3.streamed is False
            assert "stream" not in seen[-1]["payload"]
            result4 = client.complete(CompletionRequest(
                messages=({"role": "user", "content": "hello"},), spec=_spec(url), use_streaming=True,
            ))
            assert result4.text == "显式开启流式" and result4.streamed is True
        finally:
            client.close()


def test_repeated_same_provider_positions_are_preserved_in_streaming_failover():
    calls: list[str] = []

    def responder(h, payload):
        calls.append(payload.get("model", ""))
        if len(calls) <= 2:
            _send_json(h, 503, {"error": {"message": "temporary overloaded"}})
            return
        _start_sse(h)
        _write_chunk(h, _chunk("第三次位置成功"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(h, _chunk(choices_empty=True, usage={
            "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3,
        }))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        base = _spec(url, "a", "m1")
        rows = [
            dict(provider="a", model="m1", timeout=3, window=8192, output=512, effort="default"),
            dict(provider="a", model="m1", timeout=4, window=8192, output=512, effort="default"),
            dict(provider="a", model="m2", timeout=5, window=8192, output=512, effort="default"),
        ]
        specs = routing.specs_for("reply", rows, {"a": base})
        assert [s.name for s in specs] == ["a", "a (2)", "a (3)"]
        assert [s.model_id for s in specs] == ["m1", "m1", "m2"]
        chain = FailoverChain({s.name: s for s in specs}, [s.name for s in specs])
        result = chain.complete(_request(specs[0]))
        assert result.text == "第三次位置成功" and result.spec.name == "a (3)"
        attempts = chain.attempts_trace()
        assert [a["provider"] for a in attempts] == ["a", "a (2)", "a (3)"]
        assert [a["model_id"] for a in attempts] == ["m1", "m1", "m2"]
        assert [a["ok"] for a in attempts] == [False, False, True]
        assert len(seen) == 3


def test_stream_timeout_and_aborted_config_validation():
    for bad in (
        dict(connect_s=0, first_response_s=1, stall_s=1, total_s=1),
        dict(connect_s=1, first_response_s=float("inf"), stall_s=1, total_s=1),
        dict(connect_s=True, first_response_s=1, stall_s=1, total_s=1),
    ):
        try:
            CallTimeouts(**bad)
        except ValueError:
            continue
        raise AssertionError(f"非法时限配置必须拒绝：{bad}")
    try:
        ProviderSpec.from_mapping({
            "provider": "x", "model_id": "m", "context_window": 100, "max_output_tokens": 10,
            "stall_timeout_s": -1,
        })
    except ValueError:
        pass
    else:
        raise AssertionError("负的分维超时必须被 ProviderSpec.from_mapping 拒绝")
    slug = ProviderSpec.from_mapping({
        "provider": "x", "model_id": "m", "context_window": 100, "max_output_tokens": 10,
        "connect_timeout_s": 2, "first_response_timeout_s": 3, "stall_timeout_s": 4,
        "use_streaming": True,
    })
    assert slug.use_streaming is True
    assert slug.connect_timeout_s == 2.0 and slug.first_response_timeout_s == 3.0
    assert slug.stall_timeout_s == 4.0
    assert "connect_timeout_s" not in slug.extra and "use_streaming" not in slug.extra


def test_http_multiline_data_and_either_terminal_marker_are_accepted():
    def responder(h, payload):
        _start_sse(h)
        if payload["model"] == "model-multi":
            event = (
                b'data: {"choices":[{"delta":\n'
                b'data: {"content":"\xe5\xa4\x9a\xe8\xa1\x8c"},\n'
                b'data: "finish_reason":null}]}\n\n'
            )
            for start in range(0, len(event), 4):
                _write_chunk(h, event[start:start + 4])
            _write_chunk(h, _DONE)
        else:
            _write_chunk(h, _chunk("只有 finish_reason"))
            _write_chunk(h, _chunk(finish="length"))
        _end_chunks(h)

    with stub_server(responder) as (url, seen):
        client = OpenAICompatClient()
        try:
            result = client.complete(_request(_spec(url, model="model-multi")))
            assert result.text == "多行" and result.streamed is True
            assert result.finish_reason == "stop", "[DONE] 单独也能正常结束"
            result2 = client.complete(_request(_spec(url, model="model-finish")))
            assert result2.text == "只有 finish_reason"
            assert result2.finish_reason == "length" and result2.truncated_by_model is True
            assert result2.first_token_ms is not None
        finally:
            client.close()
        assert len(seen) == 2


def test_connect_timeout_and_connect_error_happen_before_execution_and_keep_diagnostics():
    from unittest.mock import patch

    captured: dict[str, Any] = {}

    def timeout_connector(address, timeout=None, source_address=None):
        captured["address"] = address
        captured["timeout"] = timeout
        if timeout:
            time.sleep(timeout)
        raise TimeoutError("timed out")

    with patch("wxbot_studio.llm.providers.socket.create_connection", side_effect=timeout_connector):
        spec = _spec("http://127.0.0.1:9/v1")
        client = OpenAICompatClient()
        timeout = _timeouts(connect=0.12, first=1.0, stall=1.0, total=2.0)
        started = time.monotonic()
        try:
            client.complete(_request(spec, timeouts=timeout))
        except ConnectTimeout as exc:
            elapsed = time.monotonic() - started
            detail = exc.detail
            assert elapsed >= 0.1, f"连接阶段应按配置的连接时限阻塞后失败，实际 {elapsed}"
            assert captured["address"] == ("127.0.0.1", 9)
            assert 0.05 <= captured["timeout"] <= 0.12, captured
            assert exc.code == "connect_timeout"
            assert detail["failure_kind"] == "connect_timeout"
            assert detail["executed"] is False and detail["temporary"] is False
            assert detail["partial_usage"] is False and detail["usage"] == {}
            assert detail["timeouts"]["connect_s"] == 0.12
            assert detail["timings"]["connect_ms"] is None
            assert detail["timings"]["chunks"] == 0
        else:
            raise AssertionError("连接超时必须报 ConnectTimeout")
        finally:
            client.close()

    def refused_connector(address, timeout=None, source_address=None):
        raise ConnectionRefusedError("refused")

    with patch("wxbot_studio.llm.providers.socket.create_connection", side_effect=refused_connector):
        client = OpenAICompatClient()
        try:
            client.complete(_request(_spec("http://127.0.0.1:9/v1")))
        except ProviderUnavailable as exc:
            assert not isinstance(exc, (TotalTimeout, FirstResponseTimeout, StreamStallTimeout))
            assert exc.detail["failure_kind"] == "connect_error"
            assert exc.detail["executed"] is False
            assert exc.detail["temporary"] is False and exc.detail["usage"] == {}
            assert "ConnectionRefusedError" in exc.message
        else:
            raise AssertionError("连接被拒绝必须报 ProviderUnavailable")
        finally:
            client.close()



def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
