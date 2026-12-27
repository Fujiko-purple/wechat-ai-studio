"""tests.llm · failover：切换 / 超窗规则 / 熔断 / 尝试记录。

全部用假 client（client_factory 注入），不联网、不加载模型。
覆盖母文档 §11.2 与 owner 决策「超窗靠报错，不静默裁剪」。
可直接运行：python tests/llm/test_failover.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.llm.breaker import (  # noqa: E402
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
)
from wxbot_studio.llm.failover import (  # noqa: E402
    REASON_BREAKER_OPEN,
    REASON_CONTEXT_WINDOW_EXCEEDED,
    REASON_PROVIDER_BAD_RESPONSE,
    REASON_PROVIDER_UNAVAILABLE,
    Attempt,
    FailoverChain,
)
from wxbot_studio.llm.types import (  # noqa: E402
    CompletionRequest,
    CompletionResult,
    ContextWindowExceeded,
    NoProviderAvailable,
    ProviderBadResponse,
    ProviderSpec,
    ProviderUnavailable,
    Usage,
)


# ---------------------------------------------------------------- 测试脚手架

class _Clock:
    """可手动推进的时钟：熔断冷却期靠它走。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeClient:
    """按脚本返回结果或抛异常，并记录每次调用。"""

    def __init__(self, spec: ProviderSpec, outcome: Any) -> None:
        self.spec = spec
        self.outcome = outcome
        self.calls: list[CompletionRequest] = []

    def complete(self, request: CompletionRequest) -> CompletionResult:
        self.calls.append(request)
        outcome = self.outcome
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(request)
        return outcome


def _factory(outcomes: dict[str, Any]):
    """client_factory：每个 provider 一个假 client，脚本可查。"""
    clients: dict[str, _FakeClient] = {}

    def make(spec: ProviderSpec) -> _FakeClient:
        if spec.name not in clients:
            clients[spec.name] = _FakeClient(spec, outcomes[spec.name])
        return clients[spec.name]

    make.clients = clients  # type: ignore[attr-defined]
    return make


def _spec(name: str, window: int = 8000, **kwargs: Any) -> ProviderSpec:
    data: dict[str, Any] = {
        "name": name,
        "model_id": f"model-{name}",
        "context_window": window,
        "max_output_tokens": 1024,
        "base_url": "http://127.0.0.1:7863/v1",
        "timeout_s": 5.0,
    }
    data.update(kwargs)
    return ProviderSpec(**data)


def _request(spec: ProviderSpec | None = None, **kwargs: Any) -> CompletionRequest:
    data: dict[str, Any] = {
        "messages": ({"role": "user", "content": "第三章讲了什么？"},),
        "spec": spec or _spec("a"),
    }
    data.update(kwargs)
    return CompletionRequest(**data)


def _ok(name: str, *, total_tokens: int = 111) -> CompletionResult:
    return CompletionResult(
        text=f"reply-from-{name}",
        usage=Usage(
            provider=name,
            model_id=f"model-{name}",
            prompt_tokens=100,
            completion_tokens=11,
            total_tokens=total_tokens,
            latency_ms=42,
        ),
        spec=_spec(name),
    )


def _ctx_error(window: int) -> ContextWindowExceeded:
    return ContextWindowExceeded(
        f"maximum context length is {window} tokens", provider="", detail={"body": "too long"}
    )


def _chain(specs, order, *, outcomes=None, breaker=None, clock=None, **kwargs):
    return FailoverChain(
        specs,
        order,
        breaker=breaker,
        clock=clock,
        client_factory=_factory(outcomes or {}),
        **kwargs,
    )


# ---------------------------------------------------------------- 正常切换

def test_switch_on_unavailable_records_reason_and_returns_b():
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": ProviderUnavailable("boom", provider="a"),
        "b": _ok("b"),
    })
    result = chain.complete(_request())
    assert result.text == "reply-from-b"
    assert result.spec.name == "b"
    assert [attempt.provider for attempt in chain.attempts] == ["a", "b"]
    assert chain.attempts[0].reason_code == REASON_PROVIDER_UNAVAILABLE
    assert chain.attempts[0].sent is True and chain.attempts[0].ok is False
    assert chain.attempts[1].ok is True and chain.attempts[1].reason_code is None
    assert chain.attempts[1].usage["total_tokens"] == 111
    assert json.dumps(chain.attempts_trace(), ensure_ascii=False)


def test_switch_on_bad_response():
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": ProviderBadResponse("缺 choices", provider="a"),
        "b": _ok("b"),
    })
    result = chain.complete(_request())
    assert result.spec.name == "b"
    assert chain.attempts[0].reason_code == REASON_PROVIDER_BAD_RESPONSE


def test_all_fail_raises_no_provider_available_with_attempts():
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": ProviderUnavailable("a down", provider="a"),
        "b": ProviderBadResponse("b garbage", provider="b"),
    })
    try:
        chain.complete(_request())
    except NoProviderAvailable as exc:
        assert exc.code == "no_provider_available"
        attempts = exc.detail["attempts"]
        assert [item["provider"] for item in attempts] == ["a", "b"]
        assert attempts[0]["reason_code"] == REASON_PROVIDER_UNAVAILABLE
        assert attempts[1]["reason_code"] == REASON_PROVIDER_BAD_RESPONSE
        assert len(chain.attempts) == 2
        return
    raise AssertionError("全链失败必须抛 NoProviderAvailable")


def test_empty_order_raises_no_provider_available():
    chain = _chain({}, [])
    try:
        chain.complete(_request())
    except NoProviderAvailable as exc:
        assert exc.detail["attempts"] == []
        return
    raise AssertionError("空链必须抛 NoProviderAvailable")


def test_default_rebuild_resets_timeout_but_keeps_messages():
    specs = {"a": _spec("a", timeout_s=120.0), "b": _spec("b", timeout_s=5.0)}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": ProviderUnavailable("timeout", provider="a"),
        "b": _ok("b"),
    })
    chain.complete(_request(timeout_s=120.0))
    captured = chain._client_factory.clients["b"].calls[0]
    assert captured.spec.name == "b"
    assert captured.timeout_s is None, "不得沿用旧 provider 的 timeout"
    assert captured.effective_timeout() == 5.0
    assert captured.messages == _request().messages, "本层不许改 messages（裁剪是上层的事）"


def test_rebuild_hook_can_recompile_for_new_spec():
    specs = {"a": _spec("a", window=8000), "b": _spec("b", window=64000)}
    seen: list[str] = []

    def rebuild(request: CompletionRequest, spec: ProviderSpec) -> CompletionRequest:
        seen.append(spec.name)
        import dataclasses

        return dataclasses.replace(
            request, spec=spec, messages=({"role": "user", "content": f"recompiled-for-{spec.name}"},)
        )

    chain = _chain(
        specs,
        ["a", "b"],
        outcomes={"a": ProviderUnavailable("down", provider="a"), "b": _ok("b")},
        rebuild=rebuild,
    )
    chain.complete(_request())
    assert seen == ["a", "b"]
    assert chain._client_factory.clients["b"].calls[0].messages[0]["content"] == "recompiled-for-b"


def test_rebuild_must_return_target_spec():
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(
        specs,
        ["a", "b"],
        outcomes={"a": ProviderUnavailable("down", provider="a"), "b": _ok("b")},
        rebuild=lambda request, spec: request,  # 没换 spec：调用方 bug
    )
    try:
        chain.complete(_request())
    except ValueError as exc:
        assert "rebuild" in str(exc)
        return
    raise AssertionError("rebuild 没换 spec 必须报错")


# ---------------------------------------------------------------- 超窗规则

def test_context_exceeded_allows_strictly_larger_next_window():
    specs = {"a": _spec("a", window=8000), "b": _spec("b", window=64000)}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": _ctx_error(8000),
        "b": _ok("b"),
    })
    result = chain.complete(_request())
    assert result.spec.name == "b"
    assert chain.attempts[0].reason_code == REASON_CONTEXT_WINDOW_EXCEEDED
    assert chain.attempts[0].error_code == "context_window_exceeded"


def test_context_exceeded_with_same_window_raises_immediately():
    specs = {"a": _spec("a", window=8000), "b": _spec("b", window=8000)}
    chain = _chain(specs, ["a", "b"], outcomes={
        "a": _ctx_error(8000),
        "b": _ok("b"),
    })
    try:
        chain.complete(_request())
    except ContextWindowExceeded as exc:
        assert exc.retriable is False
        assert exc.detail["required_window_gt"] == 8000
        assert len(chain._client_factory.clients["a"].calls) == 1, "超窗的 provider 只试一次"
        return
    raise AssertionError("同窗口不得重试，必须当场抛 ContextWindowExceeded")


def test_context_exceeded_never_retries_same_provider():
    specs = {"a": _spec("a", window=8000), "b": _spec("b", window=8000)}
    chain = _chain(specs, ["a", "b"], outcomes={"a": _ctx_error(8000), "b": _ok("b")})
    try:
        chain.complete(_request())
    except ContextWindowExceeded:
        pass
    else:
        raise AssertionError("必须抛 ContextWindowExceeded")
    assert len(chain._client_factory.clients["a"].calls) == 1, "同一 provider 不许再试一次"
    assert "b" not in chain._client_factory.clients or chain._client_factory.clients["b"].calls == []
    assert chain.attempts[0].reason_code == REASON_CONTEXT_WINDOW_EXCEEDED
    assert all(attempt.provider in {"a", "b"} for attempt in chain.attempts)
    blocked = [a for a in chain.attempts if a.sent is False]
    assert blocked and blocked[0].provider == "b", "被拦下的候选要留痕"


def test_context_exceeded_smaller_candidate_after_bigger_failure_is_blocked():
    specs = {
        "a": _spec("a", window=8000),
        "b": _spec("b", window=64000),
        "c": _spec("c", window=8000),
    }
    chain = _chain(specs, ["a", "b", "c"], outcomes={
        "a": _ctx_error(8000),
        "b": ProviderUnavailable("b down", provider="b"),
        "c": _ok("c"),
    })
    try:
        chain.complete(_request())
    except ContextWindowExceeded as exc:
        assert exc.detail["required_window_gt"] == 8000
        # c 连 client 都不该被创建：不许退回更小窗口凑合
        clients = chain._client_factory.clients
        assert "c" not in clients or clients["c"].calls == []
        assert [item["reason_code"] for item in exc.detail["attempts"]][:2] == [
            REASON_CONTEXT_WINDOW_EXCEEDED,
            REASON_PROVIDER_UNAVAILABLE,
        ]
        return
    raise AssertionError("更大的也失败后，必须报超窗而不是静默退小窗口")


def test_context_exceeded_on_last_provider_reports_context_error():
    specs = {"a": _spec("a", window=8000)}
    chain = _chain(specs, ["a"], outcomes={"a": _ctx_error(8000)})
    try:
        chain.complete(_request())
    except ContextWindowExceeded:
        assert chain.attempts[0].reason_code == REASON_CONTEXT_WINDOW_EXCEEDED
        return
    raise AssertionError("链上只有超窗时，必须报 ContextWindowExceeded 而不是 NoProviderAvailable")


def test_context_exceeded_does_not_trip_breaker():
    specs = {"a": _spec("a", window=8000)}
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=_Clock())
    chain = _chain(specs, ["a"], outcomes={"a": _ctx_error(8000)}, breaker=breaker)
    try:
        chain.complete(_request())
    except ContextWindowExceeded:
        pass
    assert breaker.state("a") == CLOSED, "超窗是输入太大，不是 provider 坏了"
    assert breaker.allow("a") is True


# ---------------------------------------------------------------- 链的构造校验

def test_order_rejects_duplicate_provider():
    specs = {"a": _spec("a")}
    try:
        FailoverChain(specs, ["a", "a"])
    except ValueError as exc:
        assert "重复" in str(exc)
        return
    raise AssertionError("重复 order 必须报错（重试归熔断器）")


def test_order_rejects_unknown_provider():
    specs = {"a": _spec("a")}
    try:
        FailoverChain(specs, ["a", "zzz"])
    except ValueError as exc:
        assert "zzz" in str(exc)
        return
    raise AssertionError("order 里的未知 provider 必须报错")


def test_specs_key_must_match_spec_name():
    try:
        FailoverChain({"alias": _spec("a")}, ["alias"])
    except ValueError as exc:
        assert "alias" in str(exc)
        return
    raise AssertionError("键与 spec.name 不一致必须报错")


# ---------------------------------------------------------------- 熔断器

def test_breaker_opens_after_threshold_and_blocks_requests():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=3, cooldown_s=30.0, clock=clock)
    assert breaker.state("a") == CLOSED
    breaker.record_failure("a")
    breaker.record_failure("a")
    assert breaker.state("a") == CLOSED, "两次失败还不到阈值"
    breaker.record_failure("a")
    assert breaker.state("a") == OPEN
    assert breaker.allow("a") is False, "open 期间不浪费时间"


def test_breaker_cooldown_enters_half_open_and_allows_only_one_probe():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=10.0, clock=clock)
    breaker.record_failure("a")
    breaker.record_failure("a")
    assert breaker.allow("a") is False
    clock.advance(9.9)
    assert breaker.allow("a") is False
    clock.advance(0.1)
    assert breaker.state("a") == HALF_OPEN
    assert breaker.allow("a") is True, "冷却后放行一次试探"
    assert breaker.allow("a") is False, "同一时刻只放一个试探"


def test_breaker_probe_success_closes_and_failure_reopens():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=clock)
    breaker.record_failure("a")
    clock.advance(5.0)
    assert breaker.allow("a") is True
    breaker.record_success("a")
    assert breaker.state("a") == CLOSED
    assert breaker.allow("a") is True
    breaker.record_failure("a")
    clock.advance(5.0)
    assert breaker.allow("a") is True
    breaker.record_failure("a")
    assert breaker.state("a") == OPEN
    assert breaker.allow("a") is False


def test_breaker_lost_probe_reopens_instead_of_sticking_half_open():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=clock)
    breaker.record_failure("a")
    clock.advance(5.0)
    assert breaker.allow("a") is True
    clock.advance(6.0)
    assert breaker.allow("a") is False
    assert breaker.state("a") == OPEN, "试探丢结果不能把 key 永久卡在 half-open"


def test_breaker_is_per_key_and_observable():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=clock)
    breaker.record_failure("a")
    assert breaker.state("a") == OPEN
    assert breaker.state("b") == CLOSED, "provider 之间不许连坐"
    snapshot = breaker.snapshot()
    assert snapshot["a"]["state"] == OPEN and snapshot["a"]["trips_total"] == 1
    assert json.dumps(snapshot, ensure_ascii=False)
    breaker.reset("a")
    assert breaker.state("a") == CLOSED
    breaker.record_failure("a")
    breaker.reset()
    assert breaker.snapshot() == {}


def test_breaker_rejects_nonsense_configuration():
    for kwargs in ({"failure_threshold": 0}, {"cooldown_s": 0.0}):
        try:
            CircuitBreaker(**kwargs)
        except ValueError:
            continue
        raise AssertionError(f"非法配置必须报错：{kwargs}")


def test_breaker_open_provider_is_skipped_without_request():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=30.0, clock=clock)
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(
        specs,
        ["a", "b"],
        outcomes={"a": ProviderUnavailable("down", provider="a"), "b": _ok("b")},
        breaker=breaker,
    )
    chain.complete(_request())
    chain.complete(_request())
    assert len(chain._client_factory.clients["a"].calls) == 2
    third = chain.complete(_request())
    assert third.spec.name == "b"
    assert len(chain._client_factory.clients["a"].calls) == 2, "open 后不许再打 provider"
    assert chain.attempts[0].provider == "a"
    assert chain.attempts[0].reason_code == REASON_BREAKER_OPEN
    assert chain.attempts[0].sent is False
    assert chain.attempts[1].ok is True


def test_all_breakers_open_raises_no_provider_available():
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=30.0, clock=clock)
    breaker.record_failure("a")
    breaker.record_failure("b")
    specs = {"a": _spec("a"), "b": _spec("b")}
    chain = _chain(
        specs,
        ["a", "b"],
        outcomes={"a": _ok("a"), "b": _ok("b")},
        breaker=breaker,
    )
    try:
        chain.complete(_request())
    except NoProviderAvailable as exc:
        reasons = [item["reason_code"] for item in exc.detail["attempts"]]
        assert reasons == [REASON_BREAKER_OPEN, REASON_BREAKER_OPEN]
        assert chain._client_factory.clients == {}, "全被熔断时一次请求都不该发"
        return
    raise AssertionError("全部熔断必须抛 NoProviderAvailable")


def test_attempt_records_started_at_and_latency():
    clock = _Clock(start=500.0)
    specs = {"a": _spec("a")}

    def outcome(request: CompletionRequest) -> CompletionResult:
        clock.advance(0.25)
        return _ok("a")

    chain = _chain(specs, ["a"], outcomes={"a": outcome}, clock=clock)
    chain.complete(_request())
    attempt = chain.attempts[0]
    assert isinstance(attempt, Attempt)
    assert attempt.started_at == 500.0
    assert attempt.latency_ms == 250
    assert json.dumps(attempt.to_trace(), ensure_ascii=False)



def test_http_blank_answer_advances_every_explicit_slot_and_keeps_failed_usage():
    import httpx
    from wxbot_studio.llm.providers import OpenAICompatClient
    from wxbot_studio.llm.routing import specs_for
    source = _spec("a")
    rows = [dict(provider="a", model="first", timeout=7, window=8000, output=1024, effort="default"),
            dict(provider="a", model="first", timeout=11, window=8000, output=1024, effort="default"),
            dict(provider="a", model="last", timeout=19, window=8000, output=1024, effort="default")]
    specs = specs_for("reply", rows, {"a": source})
    seen = []
    def handle(request):
        payload = json.loads(request.content)
        seen.append((payload["model"], request.extensions["timeout"]["read"]))
        text = "可用回复" if payload["model"] == "last" else "  "
        return httpx.Response(200, json={
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}})
    client = OpenAICompatClient(transport=httpx.MockTransport(handle))
    try:
        chain = FailoverChain({s.name: s for s in specs}, [s.name for s in specs], client_factory=lambda _: client)
        result = chain.complete(_request(spec=specs[0]))
        assert result.text == "可用回复"
        assert seen == [("first", 7), ("first", 11), ("last", 19)]
        assert [a.ok for a in chain.attempts] == [False, False, True]
        assert [a.reason_code for a in chain.attempts[:2]] == [REASON_PROVIDER_BAD_RESPONSE] * 2
        assert sum(a.usage["total_tokens"] for a in chain.attempts) == 90
        assert all(a.sent for a in chain.attempts)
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
