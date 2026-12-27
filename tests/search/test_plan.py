"""tests.search · SearchPlan 解析/修复/降级。

覆盖母文档 §10.2（SearchPlan 必须可校验、不得携带 scope）与 G2（路由失败降级）。
可直接运行：python tests/search/test_plan.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pydantic import ValidationError  # noqa: E402

from wxbot_studio.search import plan as planmod  # noqa: E402


def test_example_plan_validates():
    plan = planmod.SearchPlan.model_validate(planmod.EXAMPLE_PLAN)
    assert plan.intent == "work_chapter_lookup"
    assert plan.filter_int("chapter_order") == 3
    assert plan.target_types == ("work", "chapter", "episode")
    assert plan.unknown_filters == ()


def test_parse_fenced_json_with_preamble():
    text = "好的，结果如下：\n```json\n" + json.dumps(planmod.EXAMPLE_PLAN) + "\n```\n以上。"
    result = planmod.parse_search_plan(text)
    assert result.ok, result.error
    assert result.plan.filter_str("work_title") == "Y"


def test_parse_bare_json_without_fence():
    result = planmod.parse_search_plan(json.dumps(planmod.EXAMPLE_PLAN))
    assert result.ok, result.error


def test_empty_and_garbage_inputs_return_error_not_exception():
    assert planmod.parse_search_plan("").error == "router_empty_output"
    assert planmod.parse_search_plan("   ").error == "router_empty_output"
    assert planmod.parse_search_plan("我觉得应该查一下").error == "router_no_json_object"
    assert planmod.parse_search_plan("{ 坏 json }").error.startswith("router_invalid_json")


def test_scope_fields_are_dropped_not_honoured():
    """§10.2：SearchPlan 不能携带或扩张 scope；服务端注入作用域。"""
    payload = dict(planmod.EXAMPLE_PLAN)
    payload["scope_id"] = 7
    payload["filters"] = dict(payload["filters"], group_scope_id=9, account_id=1)
    result = planmod.parse_search_plan(json.dumps(payload))
    assert result.ok, result.error
    assert "scope_id" not in result.plan.filters
    assert "group_scope_id" not in result.plan.filters
    assert "account_id" not in result.plan.filters
    # 契约：作用域类字段一律记成 dropped_scope_field（即使它同时也是未知字段）
    assert any(r == "dropped_scope_field:scope_id" for r in result.repairs)
    assert any(r.startswith("dropped_scope_filter:group_scope_id") for r in result.repairs)


def test_model_rejects_scope_filter_directly():
    try:
        planmod.SearchPlan(intent="a", standalone_query="b", filters={"scope_id": 1})
    except ValidationError as exc:
        assert "作用域" in str(exc)
        return
    raise AssertionError("SearchPlan 必须直接拒绝作用域字段")


def test_unknown_top_level_field_is_dropped_with_repair_note():
    payload = dict(planmod.EXAMPLE_PLAN, explain="我猜你想查第三章", confidence=0.4)
    result = planmod.parse_search_plan(json.dumps(payload))
    assert result.ok, result.error
    assert any(r == "dropped_unknown_field:explain" for r in result.repairs)
    assert result.plan.confidence == 0.4


def test_target_types_string_and_unknown_types_are_coerced():
    payload = {"intent": "x", "standalone_query": "y", "target_types": "work"}
    first = planmod.parse_search_plan(json.dumps(payload))
    assert first.ok and first.plan.target_types == ("work",)

    payload2 = {"intent": "x", "standalone_query": "y", "target_types": ["work", "unicorn"]}
    second = planmod.parse_search_plan(json.dumps(payload2))
    assert second.ok and second.plan.target_types == ("work",)
    assert "dropped_unknown_target_type" in second.repairs


def test_chapter_order_string_is_coerced_to_int():
    payload = {"intent": "x", "standalone_query": "y", "filters": {"chapter_order": " 3 "}}
    result = planmod.parse_search_plan(json.dumps(payload))
    assert result.ok
    assert result.plan.filters["chapter_order"] == 3
    assert "coerced_chapter_order_to_int" in result.repairs


def test_missing_required_field_is_schema_violation_error():
    result = planmod.parse_search_plan(json.dumps({"intent": "x"}))
    assert not result.ok
    assert result.error.startswith("router_schema_violation")
    assert "standalone_query" in result.error


def test_fallback_plan_keeps_question_and_marks_route():
    plan = planmod.fallback_plan("  他刚才说的那个第三章到底啥意思  ")
    assert plan.route == "fallback"
    assert plan.reason_code == "router_fallback"
    assert plan.standalone_query.startswith("他刚才说的那个第三章")
    assert plan.is_weak


def test_fallback_plan_handles_empty_question():
    plan = planmod.fallback_plan("")
    assert plan.standalone_query


def test_plan_schema_is_exportable_for_prompt():
    schema = planmod.plan_schema_for_prompt()
    assert "properties" in schema and "intent" in schema["properties"]
    assert "title" not in schema
    assert "needs" in schema["required"]
    assert "edition" in schema["$defs"]["SearchNeed"]["required"]
    field = schema["$defs"]["SearchNeed"]["properties"]["chapter_order"]
    assert "title" not in field and "default" not in field
    assert {"minimum": 0, "maximum": 2147483647, "type": "integer"} in field["anyOf"]


def test_route_defaults_to_l1_and_can_be_forced():
    payload = {"intent": "x", "standalone_query": "y"}
    assert planmod.parse_search_plan(json.dumps(payload)).plan.route == "l1_router"
    forced = planmod.parse_search_plan(json.dumps(payload), route="l0_direct")
    assert forced.plan.route == "l0_direct"


def test_needs_require_valid_keys_and_cannot_expand_filters():
    need = dict(key="n1", subject="青禾", question="养父是谁", sources=["message"], time_to_ms=90)
    def parse(needs):
        return planmod.parse_search_plan(json.dumps(dict(intent="lookup", standalone_query="谁",
                                                         filters={"time_to_ms": 50}, needs=needs)))
    for bad in (None, [need, need], [dict(need, question=" ")], [dict(need, scope_id=1)],
                [dict(need, sources=["web"])], [dict(need, sources=[{"group_id": 3}])]):
        assert not parse(bad).ok, bad
    assert parse([]).plan.local_plans() == []
    queries = parse([need, dict(need, key="n2"), dict(need, key="n3", question="在哪")]).plan.local_plans()
    assert len(queries) == 2
    assert queries[0][1].filters["time_to_ms"] == 50
    assert "message" not in queries[0][1].target_types


def test_parallel_works_do_not_share_the_first_title():
    needs = [dict(key="a", subject="《河灯》", question="谁救人", sources=["chapter"]),
             dict(key="b", subject="《归帆》", question="谁救人", sources=["chapter"], work_title="归帆")]
    p = planmod.SearchPlan(intent="compare", standalone_query="两本书", needs=needs,
                           filters={"work_title": "河灯", "chapter_order": 3})
    first, second = p.local_plans()
    assert first[1].filters == {"work_title": "河灯", "chapter_order": 3}
    assert second[1].filters == {"work_title": "归帆"}


def test_parallel_chapters_keep_their_own_orders_and_full_work_lookup():
    source = dict(key="a", subject="落日", work_title="落日", question="谁赢了",
                  sources=["chapter"], chapter_order=4)
    p = planmod.SearchPlan(intent="compare", standalone_query="第几章",
                           filters={"chapter_order": 1, "time_to_ms": 100},
                           needs=[source, dict(source, key="b", chapter_order=5),
                                  dict(source, key="c", chapter_order=None),
                                  dict(source, key="d", chapter_order=4)])
    plans = p.local_plans()
    assert [k for k, _ in plans] == ["a", "b", "c"]
    assert [each.filter_int("chapter_order") for _, each in plans] == [4, 5, None]
    assert all(each.filter_int("time_to_ms") == 100 for _, each in plans)
    assert p.filters == {"chapter_order": 1, "time_to_ms": 100}


def test_chapter_order_remains_local_across_works_and_old_plans_still_parse():
    a = dict(key="a", subject="暮光与落日", question="动作", sources=["chapter"], work_title="暮光")
    b = dict(a, key="b", work_title="落日")
    raw = dict(intent="compare", standalone_query="两本书", filters=dict(work_title="暮光", chapter_order=2),
               needs=[a, b])
    old = planmod.parse_search_plan(json.dumps(raw)).plan.local_plans()
    assert [p.filters.get("chapter_order") for _,p in old] == [2, None]
    raw["needs"] = [dict(a, chapter_order=2), dict(b, chapter_order=0)]
    current = planmod.parse_search_plan(json.dumps(raw)).plan.local_plans()
    assert [p.filters.get("chapter_order") for _,p in current] == [2, 0]
    for bad in (-1, False, 2.5, 10**20):
        raw["needs"] = [dict(a, chapter_order=bad)]
        assert planmod.parse_search_plan(json.dumps(raw)).plan is None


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
