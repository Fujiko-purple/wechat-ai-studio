"""tests.pipeline · 入站准入门。

覆盖「这条消息轮到我们说话吗」：自己发的/空/纯噪声/纯媒体/群聊没 @ 一律跳过。
可直接运行：python tests/pipeline/test_gate.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.pipeline import gate as gatemod  # noqa: E402

NAMES = ("示例助手",)


def test_self_message_is_skipped():
    decision = gatemod.evaluate_incoming({"msg_uid": "u1", "content": "你好", "is_own": 1})
    assert not decision.should_reply
    assert decision.reason_code == "skip_self_message"


def test_empty_and_whitespace_are_skipped():
    assert gatemod.evaluate_incoming({"content": "   "}).reason_code == "skip_empty"


def test_media_only_is_skipped():
    decision = gatemod.evaluate_incoming({"content": "[图片]", "is_own": 0})
    assert decision.reason_code == "skip_media_only"
    assert gatemod.evaluate_incoming({"content": "[表情][图片]"}).reason_code == "skip_media_only"


def test_media_plus_text_is_not_media_only():
    # 带图且有文字：不该被「纯媒体」拦掉（本用例只验这一点，故放开 @ 要求）
    decision = gatemod.evaluate_incoming(
        {"content": "[图片] 这张图里是谁", "is_own": 0}, reply_names=NAMES, require_mention=False
    )
    assert decision.should_reply


def test_group_without_mention_is_skipped_by_default():
    decision = gatemod.evaluate_incoming({"content": "随便聊聊", "is_own": 0}, reply_names=NAMES)
    assert decision.reason_code == "skip_no_mention"


def test_group_with_mention_replies_and_strips_at():
    decision = gatemod.evaluate_incoming({"content": "@示例助手 都说了是从了", "is_own": 0}, reply_names=NAMES)
    assert decision.should_reply
    assert decision.reason_code == "reply_mentioned"
    assert decision.question == "都说了是从了"
    assert decision.at_names == ("示例助手",)


def test_bare_name_deep_in_text_does_not_count():
    """长文里的「裸名字」不算在叫它（引用/顺口提到），要 @ 才算。"""
    filler = "前面说了一大堆无关的话，" * 6
    decision = gatemod.evaluate_incoming(
        {"content": filler + "示例助手说过这话", "is_own": 0}, reply_names=NAMES
    )
    assert decision.reason_code == "skip_no_mention"


def test_at_mention_deep_in_text_still_counts():
    """回归：真实数据里存在「先说一大段、最后才 @」的句子，必须认。曾漏掉 1/50 题。"""
    text = "唯一不爽的就是视频和图片模型怎么都是别人家的，这可是最坏结局@示例助手\u2005@另一个人"
    decision = gatemod.evaluate_incoming({"content": text, "is_own": 0}, reply_names=NAMES)
    assert decision.should_reply
    assert decision.at_names == ("示例助手",)
    assert "示例助手" not in decision.question

def test_direct_message_needs_no_mention():
    decision = gatemod.evaluate_incoming(
        {"content": "在吗", "is_own": 0}, reply_names=NAMES, is_group=False
    )
    assert decision.should_reply
    assert decision.reason_code == "reply_direct"


def test_require_mention_off_allows_any_group_message():
    decision = gatemod.evaluate_incoming(
        {"content": "随便聊聊", "is_own": 0}, reply_names=NAMES, require_mention=False
    )
    assert decision.should_reply


def test_duplicate_uid_is_skipped():
    decision = gatemod.evaluate_incoming(
        {"msg_uid": "dup", "content": "@示例助手 在", "is_own": 0},
        reply_names=NAMES,
        recent_uids=frozenset({"dup"}),
    )
    assert decision.reason_code == "skip_duplicate"


def test_punctuation_only_is_noise():
    decision = gatemod.evaluate_incoming(
        {"content": "@示例助手 。。。！！！", "is_own": 0}, reply_names=NAMES
    )
    assert decision.reason_code == "skip_noise"


def test_is_media_only_helper():
    assert gatemod.is_media_only("[语音]") is True
    assert gatemod.is_media_only("[语音] 你听听") is False
    assert gatemod.is_media_only("") is True


def test_decision_is_pure_same_input_same_output():
    msg = {"msg_uid": "x", "content": "@示例助手 在吗", "is_own": 0}
    first = gatemod.evaluate_incoming(msg, reply_names=NAMES)
    second = gatemod.evaluate_incoming(msg, reply_names=NAMES)
    assert first == second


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