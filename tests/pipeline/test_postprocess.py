"""tests.pipeline · 回复清洗、分段与发送前安全检查。

覆盖母文档 §10.6：回复清洗、分段、发送安全闸在模型调用后由 pipeline 执行。
可直接运行：python tests/pipeline/test_postprocess.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.pipeline import postprocess as pp  # noqa: E402


def test_strip_noise_removes_zero_width_and_collapses_blank_lines():
    raw = "你好\u200b呀\n\n\n\n这是第二段\ufeff"
    assert pp.strip_noise(raw) == "你好呀\n\n这是第二段"


def test_strip_noise_drops_role_prefix_and_code_fence():
    assert pp.strip_noise("assistant: 我来了") == "我来了"
    assert pp.strip_noise("```json\n我来了\n```") == "我来了"


def test_strip_noise_is_idempotent():
    raw = "  a\u200b  b \n\n\n c  "
    once = pp.strip_noise(raw)
    assert pp.strip_noise(once) == once


def test_detect_protocol_leak_hits_and_misses():
    assert pp.detect_protocol_leak("我按 SearchPlan 查了") == "SearchPlan"
    assert pp.detect_protocol_leak("tool_calls: []") == "tool_calls"
    assert pp.detect_protocol_leak("这书第三章讲的是南下") is None


def test_ensure_at_prefix_is_idempotent():
    assert pp.ensure_at_prefix("在的", "宁志") == "@宁志 在的"
    assert pp.ensure_at_prefix("@宁志 在的", "宁志") == "@宁志 在的"
    assert pp.ensure_at_prefix("在的", "") == "在的"
    assert pp.ensure_at_prefix("在的", None) == "在的"


def test_split_segments_loses_no_characters():
    text = "第一句。第二句！第三句？"
    segments = pp.split_segments(text, max_chars=8)
    assert len(segments) > 1
    assert "".join(segments).replace(" ", "") == text.replace(" ", "")


def test_split_segments_keeps_single_sentence_whole_when_it_fits():
    segments = pp.split_segments("短句。", max_chars=100)
    assert segments == ("短句。",)


def test_split_segments_hard_splits_overlong_sentence_without_loss():
    long_sentence = "字" * 1300 + "。"
    segments = pp.split_segments(long_sentence, max_chars=400)
    assert sum(len(s) for s in segments) == len(long_sentence)
    assert all(len(s) <= pp.HARD_SEGMENT_CHARS for s in segments)


def test_clean_reply_adds_at_prefix_and_returns_segments():
    result = pp.clean_reply("在的，我刚看完第三章。", at_name="宁志")
    assert result.ok
    assert result.text.startswith("@宁志 ")
    assert result.notes["at_prefix_added"] == "宁志"


def test_clean_reply_blocks_empty_and_punctuation():
    assert pp.clean_reply("   ").blocked_reason == "reply_empty"
    assert pp.clean_reply("。。。！！！").blocked_reason == "reply_no_content"


def test_clean_reply_blocks_protocol_leak():
    result = pp.clean_reply("我按 SearchPlan 去查了")
    assert result.blocked_reason == "reply_protocol_leak"
    assert result.notes["leak"] == "SearchPlan"


def test_clean_reply_segment_cap_is_recorded_not_silent():
    raw = "。".join("这是一句话" for _ in range(40))
    result = pp.clean_reply(raw, max_chars=10, max_segments=3)
    assert len(result.segments) == 3
    assert result.notes["segments_dropped"] is True
    assert result.notes["segments_over_limit"] > 3


def test_clean_reply_does_not_rewrite_content():
    raw = "第三章讲的是主角南下，遇见了「首席崇高者」。"
    result = pp.clean_reply(raw)
    assert result.text == raw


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
