"""R1 F04：外发策略必须核对首轮/续轮规划真正看到的全部材料，含独立短标记。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).parent))

from _scratch import scratch_dir
from test_turn import (
    FakeCall, TS, TS_MS, _cfg, _fresh_world, _history, _message, _recall_ok, _run,
)
from wxbot_studio.context.router import RouteResult
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import indexer, public_policy
from wxbot_studio.search.plan import parse_search_plan
from wxbot_studio.storage import db, schema_index


POLICY = {"max_query_chars": 80, "allowed_topics": [], "denied_terms": []}


def web_plan(public_query: str, *, key: str = "w") -> dict:
    return {
        "intent": "lookup",
        "standalone_query": "公开资料查询",
        "target_types": [],
        "filters": {},
        "need_web": True,
        "reason_code": "public_weather",
        "needs": [{
            "key": key, "subject": "天气", "question": "查询公开资料", "sources": ["web"],
            "public_query": public_query, "edition": None, "exclude_collections": [],
        }],
    }


def policy_config(group_scope_id: int, **over) -> dict:
    cfg = _cfg(**over)
    cfg["web_search"] = {
        "enabled": True, "mode": "public_policy",
        "approved_queries": {str(group_scope_id): []}, "max_calls": 1, "timeout_ms": 3000,
    }
    return cfg


class PolicyProbe:
    """替身授权器：调用真实纯函数外发检查；被放行的查询才记作一次本应外发。"""

    def __init__(self):
        self.authorized = []
        self.calls = []

    def authorize(self, query, material=None):
        decision = public_policy.check_outbound(query, POLICY, material)
        self.authorized.append((query, material, decision))
        return decision

    def __call__(self, query, *, timeout_ms=None, guard=None, material=None):
        self.calls.append((query, timeout_ms, material))
        return [{"title": "西湖景区天气", "url": "https://example.org/weather", "snippet": "周末晴，适合出行。"}]


class PlannerPrivacy(unittest.TestCase):
    def assert_blocked(self, result, call, probe, marker):
        self.assertEqual(result.status, "replied", (result.reason_code, result.trace.notes))
        self.assertTrue(probe.authorized, "策略检查未被调用")
        query, material, decision = probe.authorized[-1]
        self.assertEqual(decision.status, "contains_private_fragment", (query, decision, material))
        self.assertFalse(decision.allowed)
        self.assertEqual(probe.calls, [], "命中私有材料后不得调用外发传输")
        self.assertEqual(result.trace.notes["web"]["calls"], 0)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "contains_private_fragment")
        self.assertTrue(material.complete, "来源已完整取得，只是命中私有内容")
        visible = [str(m.get("content") or "") for req in call.router_requests for m in req.messages]
        self.assertTrue(any(marker in text for text in visible), "夹具必须让规划器实际看到该标记")

    def test_short_marker_only_in_current_question_blocks_before_transport(self):
        conn, scopes = _fresh_world()
        try:
            marker = "QK7Z"
            call = FakeCall(plan_text=json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False))
            probe = PolicyProbe()
            msg = _message("@示例助手 关于" + marker + "七号方案，后续怎么安排？", group_scope_id=scopes["group"])
            result = _run(conn, scopes, cfg=policy_config(scopes["group"]), call=call,
                          recall=_recall_ok(scopes["group"]), message=msg, web_search=probe)
            self.assert_blocked(result, call, probe, marker)
        finally:
            conn.close()

    def test_short_marker_only_in_quoted_message_blocks_before_transport(self):
        conn, scopes = _fresh_world()
        try:
            marker = "W9P4"
            _history(conn, scopes, "quoted-private", "较早的原话：" + marker + " 属于被引用的原始说明", 20)
            call = FakeCall(plan_text=json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False))
            probe = PolicyProbe()
            msg = _message("@示例助手 刚才那条引用消息后面怎么安排？", group_scope_id=scopes["group"], quote_uid="quoted-private")
            result = _run(conn, scopes, cfg=policy_config(scopes["group"]), call=call,
                          recall=_recall_ok(scopes["group"]), message=msg, web_search=probe)
            self.assert_blocked(result, call, probe, marker)
        finally:
            conn.close()

    def test_short_marker_only_in_coarse_clue_blocks_before_transport(self):
        conn, scopes = _fresh_world()
        index = db.connect(scratch_dir(prefix="wxbot-privacy-index-") / "index.db")
        try:
            schema_index.init(index)
            marker = "H8M4"
            old_body = marker + " 七号方案后续按原计划安排"
            _history(conn, scopes, "old-clue", old_body, 30)
            _history(conn, scopes, "new-chatter", "刚吃完饭", 2)
            indexer.upsert_message_doc(index, msg_uid="old-clue", group_scope_id=scopes["group"],
                                       ts_ms=TS_MS - 30, content=old_body, now=TS)
            indexer.upsert_message_doc(index, msg_uid="new-chatter", group_scope_id=scopes["group"],
                                       ts_ms=TS_MS - 2, content="刚吃完饭", now=TS)
            cfg = policy_config(scopes["group"], router={"recent_message_count": 1},
                                context={"recent_message_count": 1})
            call = FakeCall(plan_text=json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False))
            probe = PolicyProbe()
            msg = _message("@示例助手 七号方案后续按原计划安排吗？", group_scope_id=scopes["group"])
            result = _run(conn, scopes, cfg=cfg, call=call, recall=_recall_ok(scopes["group"]),
                          message=msg, index=index, web_search=probe)
            visible = call.router_requests[0].messages[-1]["content"]
            self.assertIn("粗检索线索", visible)
            self.assertIn(marker, visible)
            self.assertNotIn(marker, call.reply_requests[0].messages[-1]["content"], "标记只应来自粗查")
            self.assert_blocked(result, call, probe, marker)
        finally:
            index.close(); conn.close()

    def test_short_marker_only_in_sticker_catalog_blocks_before_transport(self):
        conn, scopes = _fresh_world()
        try:
            marker = "S7K2"
            prepared = {"status": "ready", "omitted": 0, "candidates": [
                {"id": "stk-7", "version": 1, "name": marker + "专属贴图", "tags": ["日常"], "description": "只在规划目录展示"},
            ]}
            call = FakeCall(plan_text=json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False))
            probe = PolicyProbe()
            msg = _message("@示例助手 今天适合用什么表情？", group_scope_id=scopes["group"])
            with mock.patch.object(turnmod.sticker_selection, "prepare", return_value=prepared):
                result = _run(conn, scopes, cfg=policy_config(scopes["group"]), call=call,
                              recall=_recall_ok(scopes["group"]), message=msg, web_search=probe)
            self.assertIn(marker + "专属贴图", call.router_requests[0].messages[-1]["content"])
            self.assert_blocked(result, call, probe, marker)
        finally:
            conn.close()

    def test_short_marker_only_in_account_router_or_search_guidance_blocks_before_transport(self):
        for field, marker in (("guidance", "G4T7"), ("search_guidance", "N6V3")):
            with self.subTest(field=field):
                conn, scopes = _fresh_world()
                try:
                    call = FakeCall(plan_text=json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False))
                    probe = PolicyProbe()
                    cfg = policy_config(scopes["group"], router={field: marker})
                    result = _run(conn, scopes, cfg=cfg, call=call, recall=_recall_ok(scopes["group"]),
                                  web_search=probe)
                    system = call.router_requests[0].messages[0]
                    self.assertEqual(system["role"], "system")
                    self.assertIn(marker, system["content"])
                    self.assert_blocked(result, call, probe, marker)
                finally:
                    conn.close()

    def test_missing_planner_capture_never_claims_complete_and_refuses(self):
        conn, scopes = _fresh_world()
        try:
            marker = "MISS7QX"
            parsed = parse_search_plan(json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False), route="l1_router")
            self.assertTrue(parsed.ok, parsed.error)
            # 绕开真实规划调用：没有任何可核对的规划输入，不能借原始 L0 标 complete。
            with mock.patch.object(turnmod, "route", return_value=RouteResult(plan=parsed.plan)):
                call = FakeCall()
                probe = PolicyProbe()
                msg = _message("@示例助手 查一下公开资料", group_scope_id=scopes["group"])
                result = _run(conn, scopes, cfg=policy_config(scopes["group"]), call=call,
                              recall=_recall_ok(scopes["group"]), message=msg, web_search=probe)
            self.assertEqual(result.status, "replied", (result.reason_code, result.trace.notes))
            query, material, decision = probe.authorized[-1]
            self.assertEqual(decision.status, "needs_confirmation", (query, decision))
            self.assertTrue(decision.requires_confirmation)
            self.assertFalse(material.complete, "没有实际规划请求时不得声明 complete")
            self.assertEqual(probe.calls, [])
            self.assertEqual(result.trace.notes["web"]["calls"], 0)
            self.assertEqual(result.trace.notes["web"]["results"]["w"], "needs_confirmation")
        finally:
            conn.close()

    def test_public_query_without_private_overlap_still_reaches_transport(self):
        conn, scopes = _fresh_world()
        try:
            marker = "QK7Z"
            call = FakeCall(plan_text=json.dumps(web_plan("西湖景区天气"), ensure_ascii=False))
            probe = PolicyProbe()
            msg = _message("@示例助手 关于" + marker + "七号方案，帮我查一下外部公开资料", group_scope_id=scopes["group"])
            result = _run(conn, scopes, cfg=policy_config(scopes["group"]), call=call,
                          recall=_recall_ok(scopes["group"]), message=msg, web_search=probe)
            self.assertEqual(result.status, "replied", (result.reason_code, result.trace.notes))
            query, material, decision = probe.authorized[-1]
            self.assertTrue(decision.allowed, (query, decision))
            self.assertTrue(material.complete)
            self.assertEqual(len(probe.calls), 1)
            self.assertEqual(probe.calls[0][0], "西湖景区天气")
            self.assertEqual(result.trace.notes["web"]["results"]["w"], "ok")
            # 正例也必须已经纳入问题里的短标记，证明不是靠漏收材料而放行。
            self.assertTrue(any(marker.casefold() in text.casefold() for text in material.texts), material.texts)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
