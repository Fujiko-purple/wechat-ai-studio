"""tests.llm · providers：请求体渲染 / 错误分级 / usage 解析 / 用量记账。

全部用 httpx.MockTransport，不联网；不加载大模型。
覆盖母文档 §11.1、§11.3 与实测端点（only_reasoning 模型的 reasoning_content、额外 usage 字段）。
可直接运行：python tests/llm/test_providers.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from wxbot_studio.llm.providers import (  # noqa: E402
    CONTEXT_OVERFLOW_MARKERS,
    OpenAICompatClient,
    build_payload,
    looks_like_context_overflow,
    parse_completion,
    parse_usage,
    purpose_extra,
    render_image_part,
    resolve_api_key,
)
from wxbot_studio.llm.types import (  # noqa: E402
    CompletionRequest,
    CompletionResult,
    ContextWindowExceeded,
    ProviderBadResponse,
    ProviderSpec,
    ProviderUnavailable,
    Usage,
)
from wxbot_studio.llm.usage import UsageRecorder, aggregate  # noqa: E402


# ---------------------------------------------------------------- 测试脚手架

class _Clock:
    """可注入时钟：按给定序列返回；用完后停在最后一个值。"""

    def __init__(self, *ticks: float) -> None:
        self._ticks = list(ticks)
        self._i = 0

    def __call__(self) -> float:
        value = self._ticks[min(self._i, len(self._ticks) - 1)]
        self._i += 1
        return value


class _Sent:
    """记录发出去的请求，方便断言请求体。"""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any]] = []

    def handler(self, response):
        def _handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            try:
                self.bodies.append(json.loads(request.content.decode("utf-8")))
            except Exception:  # pragma: no cover - 请求体一定是 JSON
                self.bodies.append({})
            if isinstance(response, Exception):
                raise response
            return response

        return _handle


def _spec(**kwargs: Any) -> ProviderSpec:
    data: dict[str, Any] = {
        "name": "wb2",
        "model_id": "deepseek-v4.1-flash",
        "context_window": 1000000,
        "max_output_tokens": 128000,
        "base_url": "http://127.0.0.1:7863/v1",
        "timeout_s": 120.0,
    }
    data.update(kwargs)
    return ProviderSpec(**data)


def _request(**kwargs: Any) -> CompletionRequest:
    data: dict[str, Any] = {
        "messages": (
            {"role": "system", "content": "你是书友助手。"},
            {"role": "user", "content": "第三章讲了什么？"},
        ),
        "spec": _spec(),
    }
    data.update(kwargs)
    return CompletionRequest(**data)


def _ok_body(text: str = "第三章讲主角南下。", **usage: Any) -> dict[str, Any]:
    """实测形状：content + reasoning_content + reasoning_effort + 加长版 usage。"""
    payload: dict[str, Any] = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "deepseek-v4.1-flash",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": text,
                    "reasoning_content": "先定位作品，再找章节",
                    "reasoning_effort": "medium",
                },
                "finish_reason": "stop",
            }
        ],
    }
    if usage:
        payload["usage"] = usage
    return payload


def _client(handler, *, clock=None, env=None) -> OpenAICompatClient:
    return OpenAICompatClient(
        transport=httpx.MockTransport(handler), clock=clock, env=env
    )


# ---------------------------------------------------------------- 正常路径

def test_completion_parses_text_usage_and_latency():
    sent = _Sent()
    body = _ok_body(
        prompt_tokens=120,
        completion_tokens=11,
        total_tokens=131,
        completion_thinking_tokens=0,
        credit=0.00012,
        cached_tokens=0,
    )
    client = _client(sent.handler(httpx.Response(200, json=body)), clock=_Clock(1000.0, 1000.25))
    result = client.complete(_request())
    assert result.text == "第三章讲主角南下。"
    assert isinstance(result, CompletionResult)
    assert result.usage.prompt_tokens == 120
    assert result.usage.completion_tokens == 11
    assert result.usage.total_tokens == 131
    assert result.usage.latency_ms == 250, result.usage.latency_ms
    assert result.usage.provider == "wb2"
    assert result.finish_reason == "stop"
    assert result.truncated_by_model is False
    # 额外 usage 字段原样带走（用量页要用），thinking token 不能被丢
    assert result.usage.raw["completion_thinking_tokens"] == 0
    assert result.usage.raw["credit"] == 0.00012
    assert result.usage.raw["cached_tokens"] == 0
    # 思考链不当作回复正文，也不让解析失败
    assert "定位作品" not in result.text
    assert sent.requests[0].url.path == "/v1/chat/completions"


def test_payload_has_no_tools_and_is_openai_compatible():
    payload = build_payload(_request(temperature=0.2, max_output_tokens=64))
    assert payload["model"] == "deepseek-v4.1-flash"
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 64
    assert [m["role"] for m in payload["messages"]] == ["system", "user"]
    for forbidden in ("tools", "tool_choice", "functions", "function_call", "stream"):
        assert forbidden not in payload, forbidden


def test_images_render_as_multimodal_parts_not_text_fallback():
    request = _request(
        images=({"url": "https://example.invalid/a.jpg"}, "https://example.invalid/b.png")
    )
    payload = build_payload(request)
    content = payload["messages"][-1]["content"]
    assert isinstance(content, list), "有图时必须走 parts，不能退化成纯文本"
    assert content[0] == {"type": "text", "text": "第三章讲了什么？"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].endswith("a.jpg")
    assert content[2]["image_url"]["url"].endswith("b.png")
    assert sum(1 for part in content if part["type"] == "image_url") == 2


def test_image_part_accepts_data_and_detail():
    part = render_image_part({"data": "QUJD", "mime_type": "image/png", "detail": "high"})
    assert part["image_url"]["url"] == "data:image/png;base64,QUJD"
    assert part["image_url"]["detail"] == "high"
    try:
        render_image_part({"nothing": 1})
    except ValueError:
        return
    raise AssertionError("渲染不出 url 必须报错，不许静默跳过图片")


def test_extra_from_spec_config_and_request_override():
    """config.local.yaml 的 extra 块会被 from_mapping 收成 spec.extra 里的同名键，必须展平。"""
    spec = _spec(extra={"extra": {"thinking": {"type": "disabled"}}, "top_p": 0.9})
    payload = build_payload(_request(spec=spec))
    assert payload["thinking"] == {"type": "disabled"}
    assert "extra" not in payload
    assert payload["top_p"] == 0.9
    opened = build_payload(_request(spec=spec, extra={"thinking": {"type": "enabled"}}))
    assert opened["thinking"] == {"type": "enabled"}


def test_extra_cannot_override_model_or_smuggle_tools():
    spec = _spec(extra={"model": "evil", "messages": [], "tools": [{"type": "function"}]})
    payload = build_payload(_request(spec=spec))
    assert payload["model"] == "deepseek-v4.1-flash"
    assert len(payload["messages"]) == 2
    assert "tools" not in payload, "主回复不挂工具是铁律，配置写错不能变成行为"


def test_purpose_extra_only_disables_thinking_for_router_and_eval():
    assert purpose_extra("router") == {"thinking": {"type": "disabled"}}
    assert purpose_extra("eval") == {"thinking": {"type": "disabled"}}
    assert purpose_extra("reply") == {}
    payload = build_payload(_request(purpose="router", extra=purpose_extra("router")))
    assert payload["thinking"] == {"type": "disabled"}


# ---------------------------------------------------------------- usage 解析

def test_missing_usage_keeps_none_and_never_fabricates():
    body = _ok_body()  # 没有 usage 字段
    result = parse_completion(body, spec=_spec(), latency_ms=1400)
    assert result.usage.prompt_tokens is None
    assert result.usage.completion_tokens is None
    assert result.usage.total_tokens is None
    assert result.usage.total_tokens != 0, "缺失不许落成 0"
    assert result.usage.latency_ms == 1400
    assert result.usage.raw == {}


def test_partial_usage_does_not_derive_total():
    body = {
        "choices": [{"message": {"content": "好"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 30, "completion_thinking_tokens": 7},
    }
    usage = parse_usage(body, provider="wb2", model_id="deepseek-v4.1-flash")
    assert usage.prompt_tokens == 30
    assert usage.completion_tokens is None
    assert usage.total_tokens is None, "不许用 prompt+completion 自己加出 total"
    assert usage.raw["completion_thinking_tokens"] == 7


def test_invalid_usage_values_become_none():
    body = {"usage": {"prompt_tokens": -1, "completion_tokens": True, "total_tokens": "131"}}
    usage = parse_usage(body)
    assert usage.prompt_tokens is None
    assert usage.completion_tokens is None
    assert usage.total_tokens is None


# ---------------------------------------------------------------- 错误分级

def test_rate_limit_maps_to_provider_unavailable():
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(429, json={"error": {"message": "rate limited"}})))
    try:
        client.complete(_request())
    except ProviderUnavailable as exc:
        assert exc.provider == "wb2"
        assert exc.retriable is True
        assert "429" in exc.message
        assert len(sent.requests) == 1
        return
    raise AssertionError("429 必须是 ProviderUnavailable")


def test_server_error_maps_to_provider_unavailable():
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(503, text="upstream connect error")))
    try:
        client.complete(_request())
    except ProviderUnavailable as exc:
        assert "503" in exc.message and "upstream" in exc.message
        return
    raise AssertionError("5xx 必须是 ProviderUnavailable")


def test_context_length_400_maps_to_context_window_exceeded():
    body = {
        "error": {
            "message": "maximum context length is 1000000 tokens",
            "type": "invalid_request_error",
        }
    }
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(400, json=body)))
    try:
        client.complete(_request())
    except ContextWindowExceeded as exc:
        assert exc.retriable is False, "超窗不重试、不换小窗口"
        assert "maximum context length" in exc.message
        assert exc.provider == "wb2"
        return
    raise AssertionError("400 + context length 必须是 ContextWindowExceeded")


def test_plain_400_is_bad_response_not_context_overflow():
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(400, json={"error": {"message": "invalid role"}})))
    try:
        client.complete(_request())
    except ProviderBadResponse as exc:
        assert "400" in exc.message
        return
    raise AssertionError("普通 400 不该被当成超窗")


def test_bad_json_maps_to_provider_bad_response():
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(200, text="<html>gateway error</html>")))
    try:
        client.complete(_request())
    except ProviderBadResponse as exc:
        assert "不是合法 JSON" in exc.message
        assert "gateway error" in exc.message
        return
    raise AssertionError("坏 JSON 必须是 ProviderBadResponse")


def test_missing_content_maps_to_provider_bad_response():
    body = {
        "choices": [
            {"message": {"role": "assistant", "reasoning_content": "只有思考"}, "finish_reason": "length"}
        ]
    }
    try:
        parse_completion(body, spec=_spec())
    except ProviderBadResponse as exc:
        assert "content" in exc.message
        return
    raise AssertionError("缺 content 必须是 ProviderBadResponse")


def test_empty_choices_maps_to_provider_bad_response():
    try:
        parse_completion({"choices": []}, spec=_spec())
    except ProviderBadResponse:
        return
    raise AssertionError("空 choices 必须是 ProviderBadResponse")


def test_timeout_maps_to_provider_unavailable():
    sent = _Sent()
    client = _client(sent.handler(httpx.ReadTimeout("read timed out")))
    try:
        client.complete(_request(timeout_s=3.0))
    except ProviderUnavailable as exc:
        assert "超时" in exc.message
        assert exc.detail["timeout_s"] == 3.0
        return
    raise AssertionError("超时必须是 ProviderUnavailable")


def test_connect_error_maps_to_provider_unavailable():
    sent = _Sent()
    client = _client(sent.handler(httpx.ConnectError("connection refused")))
    try:
        client.complete(_request())
    except ProviderUnavailable as exc:
        assert "ConnectError" in exc.message
        return
    raise AssertionError("连接失败必须是 ProviderUnavailable")


def test_error_message_truncates_snippet_and_never_leaks_key():
    spec = _spec(api_key="sk-SECRET-VALUE")
    noisy = "boom " + "x" * 4000  # 关键片段在前，后半段必须被截掉
    sent = _Sent()
    client = _client(sent.handler(httpx.Response(500, text=noisy)))
    try:
        client.complete(_request(spec=spec))
    except ProviderUnavailable as exc:
        assert exc.provider == "wb2"
        assert "boom" in exc.message
        assert len(exc.message) < 400, "错误消息必须截断"
        assert "sk-SECRET-VALUE" not in exc.message
        assert "sk-SECRET-VALUE" not in repr(spec)
        return
    raise AssertionError("5xx 必须抛 ProviderUnavailable")


# ---------------------------------------------------------------- 密钥

def test_api_key_prefers_spec_value_over_env():
    sent = _Sent()
    spec = _spec(api_key="sk-from-spec", api_key_env="WX_LLM_KEY")
    client = _client(sent.handler(httpx.Response(200, json=_ok_body())), env={"WX_LLM_KEY": "sk-from-env"})
    client.complete(_request(spec=spec))
    assert sent.requests[0].headers["authorization"] == "Bearer sk-from-spec"
    assert resolve_api_key(spec, env={"WX_LLM_KEY": "sk-from-env"}) == ("sk-from-spec", "spec")


def test_api_key_falls_back_to_env_and_then_missing():
    sent = _Sent()
    spec = _spec(api_key_env="WX_LLM_KEY")
    client = _client(sent.handler(httpx.Response(200, json=_ok_body())), env={"WX_LLM_KEY": "sk-from-env"})
    client.complete(_request(spec=spec))
    assert sent.requests[0].headers["authorization"] == "Bearer sk-from-env"
    assert resolve_api_key(_spec(api_key_env="NOT_SET"), env={}) == ("", "env_missing")
    bare = _Sent()
    _client(bare.handler(httpx.Response(200, json=_ok_body())), env={}).complete(_request())
    assert "authorization" not in {k.lower() for k in bare.requests[0].headers}


# ---------------------------------------------------------------- 用量记账

def _result(
    *, prompt=None, completion=None, total=None, latency=None, provider="wb2"
) -> CompletionResult:
    return CompletionResult(
        text="ok",
        usage=Usage(
            provider=provider,
            model_id="deepseek-v4.1-flash",
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            latency_ms=latency,
        ),
        spec=_spec(name=provider),
    )


def test_usage_recorder_never_counts_unknown_as_zero():
    rec = UsageRecorder(default_stage="reply")
    rec.record(_result(prompt=100, completion=20, total=120, latency=1400))
    rec.record(_result(prompt=None, completion=None, total=None, latency=None))
    totals = rec.totals()
    assert totals["calls"] == 2
    assert totals["prompt_tokens"] == 100, "只累加报出来的值"
    assert totals["total_tokens"] == 120
    assert totals["unknown"]["prompt_tokens"] == 1
    assert totals["unknown"]["completion_tokens"] == 1
    assert totals["unknown"]["latency_ms"] == 1
    only_unknown = UsageRecorder()
    only_unknown.record(_result())
    assert only_unknown.totals()["prompt_tokens"] is None
    assert only_unknown.totals()["unknown"]["prompt_tokens"] == 1


def test_usage_local_inference_records_latency_only():
    rec = UsageRecorder(default_stage="embedding")
    rec.record_latency(latency_ms=37, provider="local", model_id="bge-small")
    totals = rec.totals(stage="embedding")
    assert totals["latency_ms"] == 37
    assert totals["prompt_tokens"] is None, "本地推理不得虚构 Token"
    assert totals["unknown"]["prompt_tokens"] == 1
    assert rec.totals(stage="reply")["calls"] == 0


def test_usage_per_provider_and_per_stage():
    rec = UsageRecorder()
    rec.record(_result(prompt=10, completion=5, total=15, latency=100), stage="router")
    rec.record(_result(prompt=90, completion=9, total=99, latency=900, provider="backup"))
    per_provider = rec.per_provider()
    assert set(per_provider) == {"wb2", "backup"}
    assert per_provider["wb2"]["total_tokens"] == 15
    assert per_provider["backup"]["total_tokens"] == 99
    assert rec.per_stage()["router"]["prompt_tokens"] == 10
    assert rec.per_stage()["reply"]["prompt_tokens"] == 90
    assert rec.totals(provider="wb2")["total_tokens"] == 15


def test_usage_to_trace_is_json_serialisable_and_has_no_body():
    rec = UsageRecorder()
    rec.record(_result(prompt=10, completion=5, total=15, latency=100))
    trace = rec.to_trace()
    dumped = json.dumps(trace, ensure_ascii=False)
    assert "totals" in trace and "per_provider" in trace and "rows" in trace
    assert "第三章" not in dumped
    rec.reset()
    assert rec.totals()["calls"] == 0


def test_usage_aggregate_rejects_invalid_values():
    rec = UsageRecorder()
    rec.record_usage(Usage(prompt_tokens=-5, completion_tokens=True, total_tokens="9", latency_ms=12.0))
    totals = rec.totals()
    assert totals["prompt_tokens"] is None
    assert totals["completion_tokens"] is None
    assert totals["total_tokens"] is None
    assert totals["latency_ms"] == 12, "整数值的 float 可以接受"
    assert aggregate([])["calls"] == 0
    assert aggregate([])["prompt_tokens"] is None


# ---------------------------------------------------------------- 纯函数边界

def test_context_overflow_markers_catch_real_provider_wording():
    assert looks_like_context_overflow("maximum context length is 1000000 tokens")
    assert looks_like_context_overflow("prompt is too long: 1200000 tokens above limit")
    assert not looks_like_context_overflow("invalid api key")
    assert "context length" in CONTEXT_OVERFLOW_MARKERS


def test_client_without_base_url_fails_fast():
    try:
        OpenAICompatClient.endpoint(_spec(base_url=""))
    except ValueError as exc:
        assert "base_url" in str(exc)
        return
    raise AssertionError("缺 base_url 必须早失败")



def test_blank_or_reasoning_only_output_is_a_failed_answer_with_reported_usage():
    for text in ("", "  \n\t", [], [{"type": "text", "text": ""}], None):
        body = _ok_body(text, prompt_tokens=12, completion_tokens=40, total_tokens=52)
        try:
            parse_completion(body, spec=_spec(), latency_ms=17)
        except ProviderBadResponse as exc:
            assert exc.detail["usage"] == dict(
                prompt_tokens=12, completion_tokens=40, total_tokens=52, latency_ms=17
            )
            assert "先定位作品" not in str(exc.detail)
        else:
            raise AssertionError(f"blank answer must fail: {text!r}")


def test_stage_effort_overrides_legacy_nested_extra_without_mutating_defaults():
    from wxbot_studio.llm import routing
    spec = _spec(extra={"extra": {"thinking": {"type": "disabled"}, "top_p": 0.8}})
    row = dict(provider=spec.name, model="chosen", timeout=20, window=10000, output=1000, effort="high")
    selected = routing.resolve_row(row, {spec.name: spec})
    request = _request(spec=selected, extra={"extra": {"thinking": {"type": "disabled"}}})
    payload = build_payload(routing.requested_effort(request, "high"))
    assert payload["reasoning_effort"] == "high"
    assert "thinking" not in payload
    assert payload["top_p"] == 0.8
    assert spec.extra["extra"]["thinking"] == {"type": "disabled"}
    assert request.extra["extra"]["thinking"] == {"type": "disabled"}
    selected = routing.resolve_row(dict(row, effort="off"), {spec.name: _spec(extra={"extra": {"reasoning_effort": "high"}})})
    payload = build_payload(routing.requested_effort(_request(spec=selected), "off"))
    assert payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payload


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
