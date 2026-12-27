"""tests.llm · W5 能力声明、显式探测、绑定失效与持久化。

全部使用本机临时 HTTP 替身与临时文件/临时 SQLite；不联网、不调用真实模型、不存真实凭据。
可直接运行：python -B tests/llm/test_capabilities.py
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import traceback
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_streaming import (  # noqa: E402  复用本地 HTTP 替身，不在 import 时运行测试
    _DONE,
    _chunk,
    _end_chunks,
    _send_json,
    _start_sse,
    _write_chunk,
    stub_server,
)
from wxbot_studio.llm import capabilities  # noqa: E402
from wxbot_studio.llm.capabilities import (  # noqa: E402
    DECLARED,
    FAILED,
    OBSERVATION_SCHEMA_SQL,
    PROBE_VERSION,
    SUPPORTED,
    UNKNOWN,
    UNSUPPORTED,
    CapabilityBinding,
    CapabilityProber,
    CapabilityRecord,
    CapabilityStore,
    CapabilityStoreError,
    ModelCapabilities,
    capability_view,
    declared_capabilities,
    effective_status,
)
from wxbot_studio.llm.providers import build_payload  # noqa: E402
from wxbot_studio.llm.types import CompletionRequest, ProviderSpec  # noqa: E402

FIXED_TIME = "2026-12-20T10:00:00.000Z"


def _spec(base_url: str, *, name: str = "svc", model: str = "m1", **kwargs: Any) -> ProviderSpec:
    data: dict[str, Any] = {
        "name": name,
        "model_id": model,
        "context_window": 8192,
        "max_output_tokens": 512,
        "base_url": base_url,
        "timeout_s": 2.0,
    }
    data.update(kwargs)
    return ProviderSpec(**data)


def _sse_ok(content: str = "OK", *, usage: dict[str, Any] | None = None) -> Any:
    def responder(h, payload):
        assert payload.get("stream") is True, payload
        _start_sse(h)
        _write_chunk(h, _chunk(content))
        _write_chunk(h, _chunk(finish="stop"))
        if usage is not None:
            _write_chunk(h, _chunk(choices_empty=True, usage=usage))
        _write_chunk(h, _DONE)
        _end_chunks(h)
    return responder


# ---------------------------------------------------------------- 状态区分与不猜测

def test_unknown_without_declaration_or_probe_and_never_guessed_from_name():
    spec = _spec("http://127.0.0.1:9/v1", name="guess", model="deepseek-v4-stream-tools-omni")
    caps = ModelCapabilities.from_spec(spec)
    assert caps.supports_streaming is None, "配置未声明时不能仅凭名称或默认 False 当作声明"
    assert caps.declared == {}
    view = capability_view(spec)
    assert view["matched"] is False and view["observed_at"] is None
    for feature in ("streaming", "stream_usage", "tools"):
        info = view["features"][feature]
        assert info["status"] == UNKNOWN
        assert info["source"] == "unknown"
        assert info["declared"] is None and info["probe_status"] is None
        assert effective_status(spec, None, feature) == UNKNOWN


def test_declaration_is_not_measurement_and_false_declaration_is_kept_separate():
    mapped = ProviderSpec.from_mapping({
        "provider": "svc", "model_id": "m1", "context_window": 8192,
        "max_output_tokens": 512, "base_url": "http://127.0.0.1:9/v1",
        "supports_streaming": True, "supports_tools": False,
    })
    assert declared_capabilities(mapped) == {"streaming": True, "tools": False}
    caps = ModelCapabilities.from_spec(mapped)
    assert caps.supports_streaming is True
    assert caps.declared == {"streaming": True, "tools": False}
    view = capability_view(mapped)
    assert view["features"]["streaming"]["status"] == DECLARED
    assert view["features"]["streaming"]["declared"] is True
    assert view["features"]["streaming"]["source"] == "declared"
    assert view["features"]["streaming"]["probe_status"] is None
    assert view["features"]["tools"]["status"] == DECLARED
    assert view["features"]["tools"]["declared"] is False
    assert view["features"]["stream_usage"]["status"] == UNKNOWN
    assert view["observed_at"] is None, "声明本身不是这一次探测"

    # 从配置显式写 supports_streaming: false 也是用户声明，而不是实测；默认 dataclass False 则是未知。
    false_declared = ProviderSpec.from_mapping({
        "provider": "svc", "model_id": "m1", "context_window": 8192,
        "max_output_tokens": 512, "supports_streaming": False,
    })
    assert declared_capabilities(false_declared) == {"streaming": False}
    assert capability_view(false_declared)["features"]["streaming"]["status"] == DECLARED
    assert declared_capabilities(_spec("http://127.0.0.1:9/v1")) == {}
    assert ModelCapabilities.from_spec(_spec("http://127.0.0.1:9/v1")).supports_streaming is None


# ---------------------------------------------------------------- 显式流式探测 + 持久化

def test_real_streaming_probe_supported_persists_binding_time_and_hides_secret():
    secret = ("sk-w2agkF" + "Y1Jz9XoteY8ofj")
    with tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
        path = Path(tmp) / "capabilities.json"
        store = CapabilityStore(path=path)
        with stub_server(_sse_ok("OK", usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4})) as (url, seen):
            spec = _spec(
                url, declared_capabilities={"streaming": True, "tools": True},
                api_key=secret, timeout_s=2.0,
            )
            prober = CapabilityProber(now=lambda: FIXED_TIME)
            assert seen == [], "构造 prober/读取状态不得自动发探测请求"
            record = prober.probe(
                spec, features=("streaming", "stream_usage"), config_version="v3", store=store
            )
            assert len(seen) == 1
            payload = seen[0]["payload"]
            assert payload["stream"] is True and payload["stream_options"] == {"include_usage": True}
            assert "tools" not in payload and "tool_choice" not in payload, "流式探测不是主回复，不挂工具"
            assert seen[0]["headers"]["authorization"] == "Bearer " + secret
        assert record.service == "svc" and record.model_id == "m1"
        assert record.base_url == url and record.config_version == "v3"
        assert len(record.config_fingerprint) == 24
        assert record.observed_at == FIXED_TIME and record.probe_version == PROBE_VERSION
        assert record.declarations == {"streaming": True, "tools": True}
        assert set(record.outcomes) == {"streaming", "stream_usage"}
        assert record.outcomes["streaming"].status == SUPPORTED
        assert record.outcomes["streaming"].detail["reason"] == "stream_completed_with_content"
        assert record.outcomes["streaming"].detail["streamed"] is True
        assert record.outcomes["stream_usage"].status == SUPPORTED
        assert record.outcomes["stream_usage"].detail["reason"] == "usage_chunk_observed"
        assert isinstance(record.outcomes["streaming"].elapsed_ms, int)
        assert record.outcomes["streaming"].timings["chunks"] >= 2

        raw_file = path.read_text(encoding="utf-8")
        assert secret not in raw_file, "能力记录不得包含 API Key"
        assert secret not in json.dumps(record.to_dict(), ensure_ascii=False)
        assert [p.name for p in Path(tmp).iterdir()] == ["capabilities.json"], "原子写不得留下临时文件"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["version"] == 1 and len(data["records"]) == 1
        assert data["records"][0]["binding"]["config_fingerprint"] == record.config_fingerprint

        reloaded = CapabilityStore(path=path)
        assert reloaded.latest(spec, config_version="v3") == record
        assert reloaded.latest(spec, config_version="v4") is None
        view = reloaded.view(spec, config_version="v3")
        assert view["matched"] is True and view["observed_at"] == FIXED_TIME
        assert view["features"]["streaming"]["status"] == SUPPORTED
        assert view["features"]["streaming"]["source"] == "measured"
        assert view["features"]["streaming"]["declared"] is True
        assert view["features"]["stream_usage"]["status"] == SUPPORTED
        assert view["features"]["tools"]["status"] == DECLARED, "未探测的项目仍只显示用户声明"
        assert effective_status(spec, record, "streaming", config_version="v3") == SUPPORTED


def test_probe_non_stream_response_is_measured_unsupported_not_failure():
    def responder(h, payload):
        assert payload["stream"] is True
        _send_json(h, 200, {
            "choices": [{"message": {"role": "assistant", "content": "忽略 stream"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    with stub_server(responder) as (url, seen), tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
        spec = _spec(url)
        store = CapabilityStore(path=Path(tmp) / "cap.json")
        record = CapabilityProber(now=lambda: FIXED_TIME).probe(
            spec, features=("streaming", "stream_usage"), config_version="v1", store=store
        )
        for feature in ("streaming", "stream_usage"):
            outcome = record.outcomes[feature]
            assert outcome.status == UNSUPPORTED
            assert outcome.detail["reason"] == "non_stream_response"
            assert outcome.detail["streamed"] is False
            assert effective_status(spec, record, feature, config_version="v1") == UNSUPPORTED
        assert len(seen) == 1
        assert store.view(spec, config_version="v1")["features"]["streaming"]["probe_status"] == UNSUPPORTED


def test_stream_probe_without_usage_chunk_marks_only_stream_usage_unsupported():
    with stub_server(_sse_ok("OK", usage=None)) as (url, seen):
        spec = _spec(url)
        record = CapabilityProber(now=lambda: FIXED_TIME).probe(
            spec, features=("streaming", "stream_usage"), config_version="v1"
        )
        assert record.outcomes["streaming"].status == SUPPORTED
        assert record.outcomes["stream_usage"].status == UNSUPPORTED
        assert record.outcomes["stream_usage"].detail["reason"] == "missing_usage_chunk"
        assert len(seen) == 1


# ---------------------------------------------------------------- 失败不误判、可恢复、绑定失效

def test_probe_failure_is_not_permanent_unsupported_and_later_probe_can_recover():
    calls = {"n": 0}

    def responder(h, payload):
        calls["n"] += 1
        if calls["n"] == 1:
            _send_json(h, 503, {"error": {"message": "temporarily overloaded"}})
            return
        assert payload["stream"] is True
        _start_sse(h)
        _write_chunk(h, _chunk("OK"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(h, _chunk(choices_empty=True, usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}))
        _write_chunk(h, _DONE)
        _end_chunks(h)

    times = iter(["2026-12-20T10:00:00.000Z", "2026-12-20T10:05:00.000Z"])
    with stub_server(responder) as (url, seen), tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
        spec = _spec(url, declared_capabilities={"streaming": True})
        store = CapabilityStore(path=Path(tmp) / "cap.json")
        prober = CapabilityProber(now=lambda: next(times))
        first = prober.probe(spec, features=("streaming",), config_version="v1", store=store)
        failed = first.outcomes["streaming"]
        assert failed.status == FAILED
        assert failed.detail["reason"] == "probe_call_failed"
        assert failed.detail["reason_code"] == "provider_unavailable"
        assert failed.detail["status_code"] == 503
        assert failed.detail["failure_kind"] == "http_5xx"
        failed_view = store.view(spec, config_version="v1")
        assert failed_view["features"]["streaming"]["status"] == FAILED
        assert failed_view["features"]["streaming"]["declared"] is True, "失败记录仍保留用户声明供展示，但状态是本次失败"
        assert failed_view["features"]["streaming"]["probe_status"] == FAILED

        second = prober.probe(spec, features=("streaming",), config_version="v1", store=store)
        assert second.outcomes["streaming"].status == SUPPORTED
        history = store.history(spec, config_version="v1")
        assert [r.observed_at for r in history] == ["2026-12-20T10:00:00.000Z", "2026-12-20T10:05:00.000Z"]
        assert store.latest(spec, config_version="v1") == second
        assert store.view(spec, config_version="v1")["features"]["streaming"]["status"] == SUPPORTED
        assert len(seen) == 2


def test_probe_timeout_is_probe_failed_not_unsupported():
    def heartbeat_only(h, payload):
        _start_sse(h)
        for index in range(200):
            _write_chunk(h, b": ping\n\n")
            time.sleep(0.02)

    with stub_server(heartbeat_only) as (url, seen):
        spec = _spec(url, timeout_s=1.0, first_response_timeout_s=0.12)
        record = CapabilityProber(now=lambda: FIXED_TIME).probe(
            spec, features=("streaming",), config_version="v1"
        )
        outcome = record.outcomes["streaming"]
        assert outcome.status == FAILED, "超时是本次探测失败，不是永久不支持"
        assert outcome.detail["failure_kind"] == "first_response_timeout"
        assert outcome.detail["timings"]["heartbeats"] >= 1
        assert record.observed_at == FIXED_TIME
        assert len(seen) == 1


def test_binding_changes_invalidate_old_probe_across_address_model_version_and_config():
    with stub_server(_sse_ok("OK", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})) as (url, _seen), \
         stub_server(_sse_ok("OK", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})) as (url2, _seen2):
        spec = _spec(url, model="m1", declared_capabilities={"streaming": True})
        with tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
            store = CapabilityStore(path=Path(tmp) / "cap.json")
            record = CapabilityProber(now=lambda: FIXED_TIME).probe(
                spec, features=("streaming",), config_version="v3", store=store
            )
            assert store.latest(spec, config_version="v3") == record

            changed_model = _spec(url, model="m2", declared_capabilities={"streaming": True})
            changed_url = _spec(url2, model="m1", declared_capabilities={"streaming": True})
            changed_timeout = _spec(url, model="m1", timeout_s=9.0, declared_capabilities={"streaming": True})
            for changed in (changed_model, changed_url, changed_timeout):
                assert store.latest(changed, config_version="v3") is None
                view = store.view(changed, config_version="v3")
                assert view["matched"] is False and view["observed_at"] is None
                assert view["features"]["streaming"]["status"] == DECLARED
                assert view["features"]["streaming"]["probe_status"] is None
                assert effective_status(changed, record, "streaming", config_version="v3") == DECLARED
            # 仅配置版本变化也不复用旧实测。
            assert store.latest(spec, config_version="v4") is None
            assert store.view(spec, config_version="v4")["features"]["streaming"]["status"] == DECLARED
            assert effective_status(spec, record, "streaming", config_version="v4") == DECLARED
            # 原绑定仍可取回。
            assert store.latest(spec, config_version="v3") == record
            assert len(store.history(spec, config_version="v3")) == 1
            assert len(store.records()) == 1


def test_probe_is_explicit_only_and_validates_features_and_timeouts():
    with stub_server(_sse_ok("OK", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})) as (url, seen):
        spec = _spec(url)
        prober = CapabilityProber()
        # 读取声明/视图/空存储都不得发请求。
        ModelCapabilities.from_spec(spec)
        capability_view(spec)
        declared_capabilities(spec)
        effective_status(spec, None, "streaming")
        with tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
            store = CapabilityStore(path=Path(tmp) / "cap.json")
            store.view(spec)
            assert seen == []
            for kwargs in (
                {"features": ()},
                {"features": ("gpu",)},
                {"features": ("streaming",), "timeout_s": 0},
                {"features": ("streaming",), "timeout_s": True},
            ):
                try:
                    prober.probe(spec, **kwargs)
                except ValueError:
                    continue
                raise AssertionError(f"非法探测参数必须拒绝：{kwargs}")
            assert seen == [], "参数校验失败不得发请求"
            record = prober.probe(spec, features=("streaming",), timeout_s=1.5)
            assert record.outcomes["streaming"].status == SUPPORTED
            assert len(seen) == 1
            assert seen[0]["payload"]["max_tokens"] == 32 and seen[0]["payload"]["temperature"] == 0


# ---------------------------------------------------------------- 工具探测

def test_tools_probe_supported_inconclusive_and_explicit_rejection_are_distinct():
    def responder(h, payload):
        model = payload["model"]
        if model == "model-tools-ok":
            assert payload["tools"][0]["function"]["name"] == "probe_ping"
            assert payload["tool_choice"] == {"type": "function", "function": {"name": "probe_ping"}}
            _send_json(h, 200, {
                "choices": [{
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": "call_probe_1", "type": "function",
                            "function": {"name": "probe_ping", "arguments": "{}"},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            })
        elif model == "model-tools-text":
            _send_json(h, 200, {
                "choices": [{"message": {"role": "assistant", "content": "probe_ping"}, "finish_reason": "stop"}],
            })
        else:
            _send_json(h, 400, {"error": {"message": "tools are not supported for this model"}})

    with stub_server(responder) as (url, seen), tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
        prober = CapabilityProber(now=lambda: FIXED_TIME)
        ok_spec = _spec(url, name="ok", model="model-tools-ok")
        ok_record = prober.probe(ok_spec, features=("tools",), config_version="v1")
        assert ok_record.outcomes["tools"].status == SUPPORTED
        assert ok_record.outcomes["tools"].detail["reason"] == "tool_call_returned"

        text_spec = _spec(url, name="text", model="model-tools-text")
        text_record = prober.probe(text_spec, features=("tools",), config_version="v1")
        assert text_record.outcomes["tools"].status == FAILED
        assert text_record.outcomes["tools"].detail["reason"] == "inconclusive_no_tool_call"

        reject_spec = _spec(url, name="reject", model="model-tools-reject")
        reject_record = prober.probe(reject_spec, features=("tools",), config_version="v1")
        assert reject_record.outcomes["tools"].status == UNSUPPORTED
        assert reject_record.outcomes["tools"].detail["reason"] == "tools_rejected"
        assert reject_record.outcomes["tools"].detail["status_code"] == 400
        assert len(seen) == 3

    # 正常补全请求体仍绝不携带 tools；工具探测只是显式的独立入口。
    normal_spec = _spec("http://127.0.0.1:9/v1")
    payload = build_payload(CompletionRequest(
        messages=({"role": "user", "content": "x"},), spec=normal_spec,
        extra={"tools": [{"type": "function"}], "tool_choice": "auto"},
    ))
    assert "tools" not in payload and "tool_choice" not in payload


# ---------------------------------------------------------------- conn 存储与文件错误

def test_conn_store_never_creates_schema_and_works_after_caller_creates_table():
    with tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp, \
         stub_server(_sse_ok("OK", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})) as (url, _seen):
        db_path = Path(tmp) / "cap.sqlite"
        conn = sqlite3.connect(db_path)
        try:
            store = CapabilityStore(conn=conn)
            spec = _spec(url)
            try:
                store.records()
            except CapabilityStoreError as exc:
                assert capabilities.OBSERVATION_TABLE in str(exc)
            else:
                raise AssertionError("缺表必须明确报错")
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (capabilities.OBSERVATION_TABLE,),
            ).fetchone()
            assert row is None, "CapabilityStore 不得自行建表或改 schema"
            record = CapabilityProber(now=lambda: FIXED_TIME).probe(spec, features=("streaming",), config_version="v1")
            try:
                store.save(record)
            except CapabilityStoreError:
                pass
            else:
                raise AssertionError("未建表时保存必须明确报错")
            assert conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (capabilities.OBSERVATION_TABLE,),
            ).fetchone() is None

            # 由主代理/调用方在临时库按建议 DDL 建表后才可用；本测试库是一次性临时库。
            conn.execute(OBSERVATION_SCHEMA_SQL)
            conn.commit()
            store = CapabilityStore(conn=conn)
            store.save(record)
            assert store.latest(spec, config_version="v1") == record
            assert store.records() == (record,)
            view = store.view(spec, config_version="v1")
            assert view["features"]["streaming"]["status"] == SUPPORTED
            count = conn.execute(f"SELECT COUNT(*) FROM {capabilities.OBSERVATION_TABLE}").fetchone()[0]
            assert count == 1
        finally:
            conn.close()


def test_corrupt_store_file_raises_clear_error_and_invalid_records_are_rejected():
    with tempfile.TemporaryDirectory(prefix="wxbot-w5-cap-") as tmp:
        path = Path(tmp) / "cap.json"
        path.write_text("{broken", encoding="utf-8")
        try:
            CapabilityStore(path=path).records()
        except CapabilityStoreError as exc:
            assert "能力记录文件" in str(exc)
        else:
            raise AssertionError("损坏文件必须显式报错")
        path.write_text(json.dumps({"version": 9, "records": []}), encoding="utf-8")
        try:
            CapabilityStore(path=path).records()
        except CapabilityStoreError:
            pass
        else:
            raise AssertionError("未知版本的文件格式必须拒绝")
        for raw in ("not-an-object", {"binding": {}, "observed_at": "x", "probe_version": "v", "outcomes": {}}):
            try:
                CapabilityRecord.from_dict(raw)
            except CapabilityStoreError:
                continue
            raise AssertionError(f"非法记录必须拒绝：{raw!r}")
        try:
            CapabilityBinding.from_spec(_spec("http://127.0.0.1:9/v1"), config_version="v1").to_dict()["base_url"]
            CapabilityProber().probe(_spec("http://127.0.0.1:9/v1"), features=("streaming", "bad"))
        except ValueError:
            pass
        else:
            raise AssertionError("未知 feature 必须拒绝")


def test_probe_view_statuses_cover_unknown_declared_supported_unsupported_and_failed():
    # 纯视图层断言：五个状态在 effective_status / capability_view 中语义分开。
    spec = _spec("http://127.0.0.1:9/v1", declared_capabilities={"tools": True})
    assert effective_status(spec, None, "streaming") == UNKNOWN
    assert effective_status(spec, None, "tools") == DECLARED
    binding = CapabilityBinding.from_spec(spec, config_version="v1")
    from wxbot_studio.llm.capabilities import ProbeOutcome
    for feature, status in (("streaming", SUPPORTED), ("stream_usage", UNSUPPORTED)):
        record = CapabilityRecord(
            service=binding.service, model_id=binding.model_id, base_url=binding.base_url,
            config_version=binding.config_version, config_fingerprint=binding.config_fingerprint,
            observed_at=FIXED_TIME, probe_version=PROBE_VERSION,
            declarations={"tools": True},
            outcomes={feature: ProbeOutcome(feature, status, {"reason": "test"})},
        )
        assert effective_status(spec, record, feature, config_version="v1") == status
        assert effective_status(spec, record, "tools", config_version="v1") == DECLARED
        view = capability_view(spec, record, config_version="v1")
        assert view["features"][feature]["probe_status"] == status
        assert view["features"][feature]["source"] == "measured"
    failed = CapabilityRecord(
        service=binding.service, model_id=binding.model_id, base_url=binding.base_url,
        config_version=binding.config_version, config_fingerprint=binding.config_fingerprint,
        observed_at=FIXED_TIME, probe_version=PROBE_VERSION, declarations={"tools": True},
        outcomes={"tools": ProbeOutcome("tools", FAILED, {"reason": "inconclusive_no_tool_call"})},
    )
    assert effective_status(spec, failed, "tools", config_version="v1") == FAILED
    assert capability_view(spec, failed, config_version="v1")["features"]["tools"]["declared"] is True, \
        "失败状态不抹掉用户声明，但有效状态是 probe_failed"
    for bad_status in ("unknown", "declared", "maybe"):
        try:
            ProbeOutcome("streaming", bad_status)
        except ValueError:
            continue
        raise AssertionError("实测 outcome 不得写成非实测状态")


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
