"""tests.context · L1 router：输入硬顶裁剪、提示词、G2 降级与 scope 洁净。

覆盖母文档 §10.2 与 docs/contracts/runtime-dto.md §2：L1 输入硬顶是「输入」硬顶，
不是回复预算；路由失败必须有记录地降级成 fallback_plan，且 SearchPlan 永不携带作用域。
可直接运行：python tests/context/test_router.py
"""
from __future__ import annotations

import copy
import json
import math
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.context import router as r  # noqa: E402
from wxbot_studio.context.grounding import L0Input  # noqa: E402
from wxbot_studio.context import timeline  # noqa: E402
from wxbot_studio.context.numbered import MAX_PAUSE_MS, post_gap  # noqa: E402
from wxbot_studio.llm.types import CompletionResult, ProviderUnavailable, Usage  # noqa: E402
from wxbot_studio.search.plan import plan_schema_for_prompt  # noqa: E402

CFG = {
    "router": {
        "max_input_tokens": 2500,
        "recent_message_count": 8,
        "recent_message_budget_tokens": 900,
        "catalog_max_chars": 800,
        "speaker_card_max_chars": 150,
        "max_output_tokens": 512,
    },
    "llm": {
        "providers": [
            {"provider": "fake", "model_id": "fake-router", "context_window": 8000, "max_output_tokens": 512}
        ],
        "failover_order": ["fake"],
    },
}

VALID_PLAN = {
    "intent": "work_chapter_lookup",
    "standalone_query": "查询作品《暗河》第三章的内容",
    "target_types": ["work", "chapter"],
    "filters": {"work_title": "暗河", "chapter_order": 3},
    "need_web": False,
    "reason_code": "explicit_work_chapter",
    "confidence": 0.9,
}


def _cfg(**router_over):
    """复制一份配置，只改 router 小节的若干键。"""
    raw = copy.deepcopy(CFG)
    raw["router"].update(router_over)
    return raw


def _recent(count=4):
    """4 条等长近邻消息：便于断言「先砍最早的那条」。"""
    return [
        {
            "msg_uid": "m%d" % (i + 1),
            "ts_ms": 1000 * (i + 1),
            "sender_display": "成员%d" % (i + 1),
            "text": "第%d句暗河第三章节大概讲什么" % (i + 1),
            "msg_type": "text",
            "is_self": False,
        }
        for i in range(count)
    ]


def _l0(**kw):
    base_kw = {"question": "第三章讲了什么？", "recent": _recent(), "catalog": "群：书友会\n作品：暗河"}
    base_kw.update(kw)
    return L0Input(**base_kw)


def _caller(text="", *, raises=None, seen=None):
    """假调用：记录请求并返回固定原文。只在外部边界上假，被测逻辑全是真的。"""
    box = seen if seen is not None else []

    def call(request):
        box.append(request)
        if raises is not None:
            raise raises
        return CompletionResult(
            text=text,
            usage=Usage(provider="fake", model_id="fake-router", prompt_tokens=800,
                        completion_tokens=60, total_tokens=860, latency_ms=120),
            spec=request.spec,
        )

    return call, box


# --------------------------------------------------------------------- 估算器


def test_estimate_tokens_rough_rules():
    assert r.estimate_tokens("") == 0
    assert r.estimate_tokens("你好") == 2, "CJK 字按 1 token"
    assert r.estimate_tokens("abc") == 2, "拉丁词 1.3 → 向上取整"
    assert r.estimate_tokens("hello world") == 4, "两个词 2.6 + 空格 0.5 = 3.1 → 4"
    assert r.estimate_tokens("？？") == 1, "符号 0.5 一个，向上取整"
    assert r.estimate_tokens("你好世界") > r.estimate_tokens("你好")
    # 估算是「只服务 L1」的口径：Docstring 必须写明，避免被当成主回复预算。
    assert "只用于 L1" in r.estimate_tokens.__doc__


def test_budget_from_config_reads_router_section_and_defaults():
    budget = r.budget_from_config(_cfg(max_input_tokens=1234, recent_message_count=6))
    assert budget.max_input_tokens == 1234 and budget.recent_message_count == 6
    assert budget.catalog_max_chars == 800 and budget.speaker_card_max_chars == 150
    default = r.budget_from_config({})
    assert default.max_input_tokens is None
    assert default.recent_message_budget_tokens is None


def test_planner_keeps_context_beyond_legacy_limits():
    cfg = {"llm": CFG["llm"], "router": {"recent_message_count": 100}}
    rows = _recent(40)
    for row in rows:
        row["text"] += "桥洞" * 23
    messages, note = r.build_l1_messages(_l0(recent=rows), cfg=cfg)
    assert note["est_input_tokens"] > 2500
    assert note["budget"]["max_input_tokens"] == 8000 - 512
    assert note["recent_kept"] == 40
    assert "第1句" in messages[1]["content"]
    cfg["router"]["recent_message_budget_tokens"] = 900
    _, limited = r.build_l1_messages(_l0(recent=rows), cfg=cfg)
    assert limited["recent_dropped_by_budget"] > 0


def test_planner_respects_model_even_with_large_override():
    cfg = _cfg(max_input_tokens=50000, recent_message_budget_tokens=50000)
    rows = _recent(7)
    for row in rows:
        row["text"] += "原" * 1200
    _, note = r.build_l1_messages(_l0(recent=rows), cfg=cfg)
    assert note["budget"]["max_input_tokens"] == 7488
    assert 0 < note["recent_kept"] < len(rows)
    assert note["est_input_tokens_scaled"] <= 7488
    call, seen = _caller()
    outcome = r.route(_l0(question="原" * 10000), cfg=cfg, call=call)
    assert not seen and outcome.degraded
    assert outcome.plan.reason_code == "context_window_exceeded"
    assert outcome.notes["over_hard_cap"]


# --------------------------------------------------------------------- 提示词


def test_router_prompt_inlines_schema_and_forbids_scope():
    prompt = r.router_prompt()
    schema = json.dumps(plan_schema_for_prompt(), ensure_ascii=False, separators=(",", ":"))
    assert schema in prompt, "Schema 必须内联，且只有一份来源"
    assert "standalone_query" in prompt and "JSON" in prompt
    assert "scope_id" in prompt, "提示词必须明确禁止输出作用域字段"
    assert "禁止输出任何作用域字段" in prompt
    assert prompt == r.router_prompt(), "提示词必须确定性可复现"
    assert "仅规划可见" in prompt and '"needs":[]' in prompt and "继续检索相应原件" in prompt


# --------------------------------------------------------------------- 输入组装


def _posts():
    return [dict(sender_wxid="wxid_test", sender_display="小鱼", ts_ms=i*100,
                 text=prefix+"正文"*85, msg_uid=f"hidden-{i}")
            for i, prefix in enumerate(["第一节", "２.", "第三回"], 1)]


def test_numbered_gap_counts_exact_window_only():
    rows = _posts()
    assert post_gap(rows, [2, 0]) == (3, 2)
    assert post_gap(rows, [2, 0, 1]) is None
    # 隔着其他人的发言也保持各自时序，只计入主回复连续窗口，不计窗口外引用。
    with_chatter = [rows[0], dict(rows[1], sender_wxid="wxid_another"), *rows[1:]]
    assert post_gap(with_chatter, [1]) == (3, 0)
    assert post_gap(timeline.planner_rows(rows, 2), []) is None
    rows[0]["quoted"] = True
    assert post_gap(timeline.planner_rows(rows, 2), [0]) is None
    assert "outside_window" not in rows[0]


def test_numbered_gap_ignores_uncertain_slots():
    rows = _posts()
    for different in (dict(ts_ms=100), dict(ts_ms=100+MAX_PAUSE_MS+1), dict(ts_ms=None),
                      dict(ts_ms="200"), dict(nickname_only=True), dict(sender_wxid="小鱼"),
                      dict(sender_wxid=""), dict(sender_wxid="wxid_another"), dict(is_self=True),
                      dict(msg_type="image"), dict(message_view="reference"), dict(text="2短"),
                      dict(text="4"+"不同序号"*80), dict(text="内容"*100)):
        assert post_gap([rows[0], dict(rows[1], **different), rows[2]], []) is None, different


def test_range_hint_never_displaces_original_planning_input():
    rows = _posts()
    cfg = {"router": {"recent_message_count": 2}}
    turn = dict(question="那又是怎么回事？", turn=timeline.TurnInfo(asker="阿琴"),
                catalog="目录照旧", clues=("近邻线索",))
    l0 = L0Input(**turn, recent=rows)
    base, original = r.build_l1_messages(L0Input(**turn, recent=rows[1:]), cfg=cfg)
    hinted, note = r.build_l1_messages(l0, cfg=cfg)
    assert "numbered_posts" not in original
    assert note["numbered_posts"] == dict(reply=3, planner=2, hinted=True)
    assert hinted[0] == base[0] and hinted[1]["content"].endswith(base[1]["content"])
    assert "第一节" not in str(hinted) and "wxid_" not in str(hinted) and "hidden-" not in str(hinted)
    assert note["est_input_tokens"] == sum(r.estimate_tokens(m["content"]) for m in hinted)
    cfg["router"]["max_input_tokens"] = math.ceil(original["est_input_tokens"] * r.ESTIMATE_SAFETY_FACTOR)
    tight, note = r.build_l1_messages(l0, cfg=cfg)
    assert tight == base and note["clues_kept"] == 1 and not note["over_hard_cap"]
    assert note["numbered_posts"] == dict(reply=3, planner=2, hinted=False)


def test_build_l1_messages_shape():
    messages, note = r.build_l1_messages(_l0(), cfg=CFG)
    assert [m["role"] for m in messages] == ["system", "user"]
    user = messages[1]["content"]
    assert "【当前问题】\n第三章讲了什么？" in user
    assert "【最近对话】" in user and "【可读目录】" in user
    assert note["question_unchanged"] is True
    assert note["est_input_tokens"] <= note["budget"]["max_input_tokens"]
    assert note["recent_kept"] == 4
    assert "rough" in note["estimate"], "估算口径必须自己声明是粗估"


def test_build_l1_messages_drops_oldest_first_and_keeps_question_intact():
    question = "第三章讲了什么？"
    _, base_note = r.build_l1_messages(_l0(question=question), cfg=_cfg(max_input_tokens=100000))
    base_est = base_note["est_input_tokens"]
    # 硬顶按「估算值 × 安全系数」判定（见 router.ESTIMATE_SAFETY_FACTOR），
    # 所以这里把 cap 设在刚好低于当前有效用量，才能只砍掉一条而不是砍光。
    cap = int(base_est * r.ESTIMATE_SAFETY_FACTOR) - 5
    messages, note = r.build_l1_messages(_l0(question=question), cfg=_cfg(max_input_tokens=cap))
    user = messages[1]["content"]
    assert note["recent_dropped_by_total_cap"] >= 1, "超硬顶必须先砍最早的近邻消息"
    assert note["est_input_tokens"] <= cap
    assert "第1句暗河第三章节大概讲什么" not in user, "砍的必须是最早那条"
    assert "第4句暗河第三章节大概讲什么" in user, "最新的那条必须留下"
    assert "【当前问题】\n" + question in user, "问题必须一字不改"
    assert note["catalog_truncated"] is False, "先砍消息，目录还没动"


def test_build_l1_messages_keeps_the_newest_by_count_limit():
    """回归（D-2）：条数上限必须留**最新** N 条。曾经写成 [:N]，把最新的一批全丢了。"""
    rows = [
        {"msg_uid": f"m{i}", "text": f"第{i}句暗河第三章节大概讲什么", "ts_ms": 1000 + i}
        for i in range(10)
    ]
    messages, note = r.build_l1_messages(
        _l0(question="第三章讲了什么？", recent=rows),
        cfg=_cfg(recent_message_count=3, max_input_tokens=100000),
    )
    user = messages[1]["content"]
    assert "第9句" in user and "第8句" in user and "第7句" in user
    assert "第6句" not in user and "第0句" not in user
    assert note["recent_kept"] == 3
    assert note["recent_dropped_by_count"] == 7


def test_build_l1_messages_shrinks_catalog_only_after_messages():
    long_catalog = "实体：" + "、".join("实体%d" % i for i in range(200))
    _, base_note = r.build_l1_messages(_l0(recent=[], catalog=long_catalog),
                                      cfg=_cfg(max_input_tokens=100000))
    cap = base_note["est_input_tokens"] - 200
    messages, note = r.build_l1_messages(_l0(recent=[], catalog=long_catalog),
                                         cfg=_cfg(max_input_tokens=cap))
    assert note["recent_dropped_by_total_cap"] == 0, "没有消息可砍时才开始收目录"
    assert note["catalog_truncated"] is True
    assert note["catalog_chars"] < len(long_catalog)
    assert note["est_input_tokens"] <= cap
    assert "第三章讲了什么？" in messages[1]["content"]


def test_build_l1_messages_caps_speaker_card():
    _, note = r.build_l1_messages(_l0(speaker_card="张" * 400), cfg=_cfg(max_input_tokens=100000))
    assert note["speaker_card_cut"] is True
    assert note["speaker_card_chars"] == 150


def test_build_l1_messages_hard_caps_catalog():
    long_catalog = "实体：" + "、".join("实体%d" % i for i in range(300))
    _, note = r.build_l1_messages(_l0(recent=[], catalog=long_catalog), cfg=_cfg(max_input_tokens=100000))
    assert note["catalog_truncated"] is True
    assert note["catalog_chars"] == 800, "目录必须被 catalog_max_chars 挡住，不依赖 L0 老实"


# --------------------------------------------------------------------- 正常路径


def test_optional_stickers_never_displace_original_context():
    from dataclasses import replace
    original = _l0()
    cfg = _cfg(max_input_tokens=6000)
    base, base_note = r.build_l1_messages(original, cfg=cfg)
    enriched, note = r.build_l1_messages(replace(original, sticker_catalog="表情目录" * 20000), cfg=cfg)
    assert enriched == base
    assert not note["sticker_catalog_visible"]
    assert note["recent_kept"] == base_note["recent_kept"]
    visible, visible_note = r.build_l1_messages(replace(original, sticker_catalog="庆祝 asset_" + "a" * 24), cfg=cfg)
    assert visible_note["sticker_catalog_visible"]
    assert "庆祝" in visible[-1]["content"]
    assert visible[-1]["content"].endswith(original.question)


def test_route_normal_path_returns_plan_and_disables_thinking():
    call, seen = _caller(json.dumps(VALID_PLAN, ensure_ascii=False))
    result = r.route(_l0(), cfg=CFG, call=call)
    assert result.degraded is False and result.error is None
    assert result.plan.route == "l1_router", "route 字段由本模块写死，不信模型自报"
    assert result.plan.intent == "work_chapter_lookup"
    assert result.plan.filter_int("chapter_order") == 3
    assert result.repairs == ()
    assert len(seen) == 1, "L1 只发一次调用"
    request = seen[0]
    assert request.purpose == "router"
    assert request.max_output_tokens <= 512, "路由输出预算必须小"
    assert request.temperature == 0.0
    assert request.extra == {"thinking": {"type": "disabled"}}, "only_reasoning 模型必须显式关思考链"
    assert [m["role"] for m in request.messages] == ["system", "user"]
    assert result.notes["usage"]["prompt_tokens"] == 800
    assert result.notes["request"]["extra"] == {"thinking": {"type": "disabled"}}
    assert result.notes["plan"]["need_web"] is False


# --------------------------------------------------------------------- G2 降级


def test_route_degrades_when_provider_unavailable():
    call, _ = _caller(raises=ProviderUnavailable("网关 503", provider="fake"))
    result = r.route(_l0(), cfg=CFG, call=call)
    assert result.degraded is True
    assert result.plan.route == "fallback"
    assert result.plan.reason_code == "provider_unavailable"
    assert result.plan.standalone_query == "第三章讲了什么？", "降级必须用问题原文当检索式"
    assert result.plan.intent == "fallback_recall"
    assert "网关 503" in result.error
    assert result.notes["degrade_reason"] == "provider_unavailable"
    assert "failover" in result.notes["degrade_plan"]
    assert result.notes.get("attention") is None, "provider 抖动不是实现缺陷"


def test_route_degrades_on_bad_json():
    call, _ = _caller("我觉得应该查一下第三章，但不是 JSON")
    result = r.route(_l0(), cfg=CFG, call=call)
    assert result.degraded is True
    assert result.plan.reason_code == "router_parse_failed"
    assert result.plan.standalone_query == "第三章讲了什么？"
    assert result.notes["parse"]["ok"] is False
    assert result.notes["parse"]["error"], "解析错误必须留痕（no_json_object / invalid_json）"


def test_route_degrades_on_schema_violation():
    call, _ = _caller("{}")
    result = r.route(_l0(), cfg=CFG, call=call)
    assert result.degraded is True
    assert result.plan.reason_code == "router_parse_failed"
    assert "schema" in result.notes["parse"]["error"]
    assert result.plan.standalone_query != "", "降级也不能返回空检索式"


def test_route_degrades_without_provider_spec():
    call, seen = _caller(json.dumps(VALID_PLAN, ensure_ascii=False))
    result = r.route(_l0(), cfg={"router": {"max_input_tokens": 2500}}, call=call)
    assert seen == [], "配置没有 provider 时不允许编一个 spec 再发请求"
    assert result.plan.reason_code == "router_spec_unavailable"
    assert result.notes["attention"] is True
    assert result.degraded is True


# --------------------------------------------------------------------- scope 洁净


def test_route_never_carries_scope_fields_even_if_model_sends_them():
    payload = dict(VALID_PLAN)
    payload["scope_id"] = 99
    payload["account_id"] = "acc-1"
    payload["group_scope_id"] = 7
    payload["filters"] = {"group_scope_id": 7, "work_title": "暗河"}
    call, _ = _caller(json.dumps(payload, ensure_ascii=False))
    result = r.route(_l0(), cfg=CFG, call=call)
    assert result.degraded is False
    assert result.plan.filters == {"work_title": "暗河"}
    assert "dropped_scope_field:scope_id" in result.repairs
    assert "dropped_scope_field:account_id" in result.repairs
    assert "dropped_scope_filter:group_scope_id" in result.repairs
    dumped = json.dumps(result.plan.model_dump(), ensure_ascii=False)
    assert "scope" not in dumped.lower()
    assert "99" not in dumped and "acc-1" not in dumped
    assert 7 not in result.plan.filters.values()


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
