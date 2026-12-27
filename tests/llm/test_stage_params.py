"""R7 · 阶段模型参数（流式/分维时限）协议回归。全部为纯内存对象，不发网络。"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.llm import routing  # noqa: E402
from wxbot_studio.llm.types import CompletionRequest, ProviderSpec, resolve_timeouts  # noqa: E402

BASE_URL = "http://127.0.0.1:18063/v1"


def _raw(**over):
    raw = dict(
        provider="a",
        model_id="default",
        context_window=8192,
        max_output_tokens=512,
        base_url=BASE_URL,
        timeout_s=60,
    )
    raw.update(over)
    return raw


def _spec(**over):
    return ProviderSpec.from_mapping(_raw(**over))


def _legacy(model="m", timeout=20, **more):
    row = dict(
        provider="a",
        model=model,
        timeout=timeout,
        window=8192,
        output=512,
        effort="default",
    )
    row.update(more)
    return row


def test_legacy_rows_keep_their_shape_and_inherit_service_level_defaults():
    entries = {
        "a": _spec(
            use_streaming=True,
            connect_timeout_s=1.5,
            first_response_timeout_s=2.5,
            stall_timeout_s=3.5,
        )
    }
    cfg = Config(raw={})
    legacy = _legacy()
    original = ["a", legacy]
    assert routing.normalize(original, entries, cfg) == original, (
        "旧字符串/六键行必须原样回读，不自动补新字段"
    )
    for raw in ("a", legacy):
        spec = routing.resolve_row(raw, entries)
        assert spec.use_streaming is True
        assert (spec.connect_timeout_s, spec.first_response_timeout_s, spec.stall_timeout_s) == (
            1.5,
            2.5,
            3.5,
        )
    # 显式只覆盖所列字段；未列的分项仍继承服务配置，总时限仍取本行的 timeout。
    row = _legacy(timeout=8, use_streaming=False, connect_timeout_s=0.5)
    normalized = routing.normalize([row], entries, cfg)
    assert normalized == [row]
    spec = routing.resolve_row(normalized[0], entries)
    assert spec.use_streaming is False
    assert spec.timeout_s == 8
    assert spec.connect_timeout_s == 0.5
    assert spec.first_response_timeout_s == 2.5
    assert spec.stall_timeout_s == 3.5


def test_stage_row_edits_streaming_and_dimension_timeouts_independently_per_backup():
    from wxbot_studio.pipeline import preferences

    base_raw = _raw()
    base = ProviderSpec.from_mapping(base_raw)
    entries = {"a": base}
    cfg = Config(raw={"llm": {"providers": [dict(base_raw)]}})
    first = _legacy(
        "m1",
        20,
        use_streaming=True,
        connect_timeout_s=2,
        first_response_timeout_s=3,
        stall_timeout_s=4,
    )
    backup = _legacy(
        "m2",
        7,
        use_streaming=False,
        connect_timeout_s=0.4,
        first_response_timeout_s=0.8,
        stall_timeout_s=1.1,
    )
    rows = [first, backup]
    normalized = routing.normalize(rows, entries, cfg)
    assert normalized == rows
    spec = routing.resolve_row(normalized[0], entries)
    assert spec.use_streaming is True
    assert spec.timeout_s == 20
    assert spec.model_id == "m1"
    assert (spec.connect_timeout_s, spec.first_response_timeout_s, spec.stall_timeout_s) == (
        2.0,
        3.0,
        4.0,
    )
    timeouts = resolve_timeouts(CompletionRequest(messages=(), spec=spec)).to_trace()
    assert timeouts == {
        "connect_s": 2.0,
        "first_response_s": 3.0,
        "stall_s": 4.0,
        "total_s": 20.0,
    }
    specs = routing.specs_for("reply", normalized, entries)
    assert [s.name for s in specs] == ["a", "a (2)"]
    assert [s.model_id for s in specs] == ["m1", "m2"]
    assert [s.use_streaming for s in specs] == [True, False]
    assert [s.timeout_s for s in specs] == [20.0, 7.0]
    assert [s.connect_timeout_s for s in specs] == [2.0, 0.4]
    assert [s.first_response_timeout_s for s in specs] == [3.0, 0.8]
    assert [s.stall_timeout_s for s in specs] == [4.0, 1.1]
    # stage_config 写回 per-stage raw providers；实际调用方用 preferences.providers 读回，参数不得丢。
    stage_cfg = routing.stage_config(cfg, entries, "reply", normalized)
    assert stage_cfg.get("reply.provider") == "a"
    assert stage_cfg.get("llm.failover_order") == ["a", "a (2)"]
    roundtrip = preferences.providers(stage_cfg)
    assert list(roundtrip) == ["a", "a (2)"]
    assert [s.use_streaming for s in roundtrip.values()] == [True, False]
    assert [s.timeout_s for s in roundtrip.values()] == [20.0, 7.0]
    assert [s.connect_timeout_s for s in roundtrip.values()] == [2.0, 0.4]
    assert [s.first_response_timeout_s for s in roundtrip.values()] == [3.0, 0.8]
    assert [s.stall_timeout_s for s in roundtrip.values()] == [4.0, 1.1]


def test_none_optional_fields_are_inherited_not_saved_as_values():
    entries = {"a": _spec()}
    cfg = Config(raw={})
    legacy = _legacy()
    row = dict(legacy, use_streaming=None, connect_timeout_s=None, stall_timeout_s=None)
    assert routing.normalize([row], entries, cfg) == [legacy]


def test_stage_row_rejects_unknown_and_invalid_new_parameters():
    entries = {"a": _spec()}
    cfg = Config(raw={})
    base = _legacy(
        use_streaming=True,
        connect_timeout_s=2,
        first_response_timeout_s=3,
        stall_timeout_s=4,
    )
    bad_cases = [
        dict(use_streaming="yes"),
        dict(use_streaming=1),
        dict(connect_timeout_s=0),
        dict(connect_timeout_s=-1),
        dict(connect_timeout_s=True),
        dict(connect_timeout_s="2"),
        dict(first_response_timeout_s=float("inf")),
        dict(first_response_timeout_s=float("nan")),
        dict(stall_timeout_s=1800.1),
        dict(stall_timeout_s=[1]),
        dict(extra={"x": 1}),
        dict(timeout_s=5),
    ]
    for change in bad_cases:
        try:
            routing.normalize([dict(base, **change)], entries, cfg)
        except ValueError:
            continue
        raise AssertionError(f"非法阶段参数必须拒绝：{change!r}")
    missing = dict(base)
    missing.pop("effort")
    try:
        routing.normalize([missing], entries, cfg)
    except ValueError:
        pass
    else:
        raise AssertionError("缺少旧必填字段的行必须拒绝")


def test_describe_shows_explicit_streaming_and_timeout_parameters():
    legacy = _legacy()
    old_text = routing.describe([legacy])
    assert "流式" not in old_text and "连接" not in old_text
    row = dict(legacy, use_streaming=True, connect_timeout_s=2, stall_timeout_s=4)
    text = routing.describe([row])
    assert "流式" in text
    assert "连接 2 秒" in text or "连接2秒" in text
    assert "停滞 4 秒" in text or "停滞4秒" in text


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
