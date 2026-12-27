"""Exercise the shared receiver and reply entry points with the new features."""

import unittest
import json
import base64
from dataclasses import replace
from io import BytesIO
from PIL import Image
from unittest.mock import patch

from runtime_fixture import Fixture
from test_media_assets import picture
from wxbot_studio.ontology import media_assets
from wxbot_studio.pipeline.turn import TurnDeps
from wxbot_studio.runtime import worker
from wxbot_studio.runtime.games import service as games
from wxbot_studio.llm.types import ProviderUnavailable
from wxbot_studio.core.config import deep_merge


class FeaturePipeline(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)

    def run_one(self):
        f = self.f
        return worker.run_next(f.target, TurnDeps(world=f.world, cfg=f.cfg,
            call=f.fake, recall=lambda _: [], persist_trace=True), clock=lambda: f.clock)

    def test_explicit_game_command_reaches_normal_queue_and_simulated_delivery(self):
        f = self.f
        current = games.status(f.cfg, f.target.account, f.target.room, mode="runtime", now_ms=f.clock)
        games.update(f.cfg, f.target.account, f.target.room, mode="runtime",
            revision=current["revision"], config=dict(current["config"], enabled=True, inherit=False), now_ms=f.clock)
        f.begin()
        f.add("tarot", "抽塔罗")
        self.assertEqual(f.poll()[0]["queued"], 1)
        result = self.run_one()
        self.assertEqual(result.status, "simulated")
        self.assertEqual(result.reason, "game_command")
        self.assertEqual(f.fake.requests, [])
        self.assertEqual(self.run_one().status, "idle")
        state = games.status(f.cfg, f.target.account, f.target.room, mode="runtime", now_ms=f.clock)
        self.assertEqual(state["usage"]["tarot"]["today"], 1)
        self.assertEqual(f.rows("runtime_receipts")[0]["status"], "simulated")

    def test_image_arrives_in_model_payload_without_entering_trace_or_provenance(self):
        f = self.f
        f.begin()
        f.add("picture", "[图片]")
        f.clock += 1000
        f.add("ask", "@示例助手 这张图是什么？")
        f.poll()
        msg = f.world.execute("SELECT msg_uid FROM messages WHERE content='[图片]'").fetchone()[0]
        item = media_assets.add(f.world, f.target.account, picture(), dict(name="示例图",
            tags=[], description="蓝色示例", enabled=True, kind="image", block="self"))
        media_assets.bind_message(f.world, f.target.account, f.target.room, msg, item["id"])
        media_assets.save_preferences(f.world, f.target.account, 0,
            dict(images_enabled=True, window_seconds=180, max_count=3))
        result = self.run_one()
        self.assertEqual(result.status, "simulated")
        attached = f.fake.reply_requests[0].images
        self.assertEqual(len(attached), 1)
        self.assertTrue(attached[0]["url"].startswith("data:image/jpeg;base64,"))
        with Image.open(BytesIO(base64.b64decode(attached[0]["url"].split(",", 1)[1]))) as payload:
            self.assertEqual(payload.format, "JPEG")
            self.assertGreater(payload.width, 0)
        self.assertNotIn("base64", result.result.trace.to_json())
        self.assertNotIn("base64", str(result.result.packet.images[0]["provenance"]))

    def test_memo_has_its_own_background_section_and_preserves_raw_order(self):
        f = self.f
        f.begin()
        f.add("a", "第一句话")
        f.add("b", "第二句话")
        f.add("question")
        f.add("after", "触发后同秒的消息")
        f.poll()
        memo = dict(text="旧计划已经改期，等本人确认。", revision=2, covered=25, through_ms=f.clock-10000)
        with patch("wxbot_studio.pipeline.turn.conversation_memo.read_for_turn", return_value=memo):
            result = self.run_one()
        self.assertEqual(result.status, "simulated")
        items = result.result.packet.by_section()
        self.assertEqual(items["rolling_memo"][0].content, memo["text"])
        self.assertFalse(items["rolling_memo"][0].trusted)
        text = str(f.fake.reply_requests[0].messages)
        self.assertLess(text.index("第一句话"), text.index("第二句话"))
        self.assertNotIn("触发后同秒的消息", text)

    def test_invalidated_memo_does_not_block_current_conversation(self):
        self.f.ready()
        with patch("wxbot_studio.pipeline.turn.conversation_memo.read_for_turn", side_effect=ValueError("changed")):
            result = self.run_one()
        self.assertEqual(result.status, "simulated")
        self.assertEqual(result.result.notes["rolling_memo"]["status"], "unavailable")

    def sticker(self):
        f = self.f
        f.cfg = replace(f.cfg, raw=deep_merge(f.cfg.raw, {"router": {"max_input_tokens": 20000}}))
        item = media_assets.add(f.world, f.target.account, picture(), dict(name="庆祝",
            tags=["开心"], description="一起庆祝", enabled=True, kind="sticker", block="self"))
        revision, prefs = media_assets.preferences(f.world, f.target.account)
        prefs["stickers"].update(enabled=True, probability=100, cooldown_seconds=0)
        media_assets.save_preferences(f.world, f.target.account, revision, prefs)
        f.fake.plan_text = json.dumps(dict(intent="context_only", standalone_query="一起庆祝", needs=[],
            need_web=False, sticker=item["id"]))
        f.ready()
        return item["id"]

    def test_planner_sticker_is_a_separate_simulated_part_without_reply_tools(self):
        item = self.sticker()
        result = self.run_one()
        self.assertEqual(result.status, "simulated")
        self.assertEqual(result.result.notes["sticker"]["status"], "simulated")
        self.assertEqual([r["kind"] for r in self.f.rows("runtime_receipts")], ["text", "sticker"])
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM media_simulations").fetchone()[0], 1)
        self.assertIn(item, str(self.f.fake.router_requests[0].messages))
        self.assertNotIn(item, str(self.f.fake.reply_requests[0].messages))
        self.assertNotIn("tools", self.f.fake.reply_requests[0].extra)

    def test_sticker_disabled_after_text_cannot_receive_a_simulated_receipt(self):
        item = self.sticker()
        def receipt(key, number, total):
            if number == 1:
                self.f.world.execute("UPDATE media_assets SET enabled=0,version=version+1 WHERE id=?", (item,))
            return key, "simulated"
        f = self.f
        result = worker.run_next(f.target, TurnDeps(world=f.world, cfg=f.cfg, call=f.fake,
            recall=lambda _: [], persist_trace=True), clock=lambda: f.clock, receipt=receipt)
        self.assertEqual(result.status, "held")
        self.assertEqual(f.world.execute("SELECT count(*) FROM media_simulations").fetchone()[0], 0)
        self.assertEqual(f.rows("runtime_receipts")[-1]["status"], "unknown")

    def test_tarot_picture_and_optional_expression_keep_fixed_draw_on_model_failure(self):
        f = self.f
        item = media_assets.add(f.world, f.target.account, picture(), dict(name="牌面",
            tags=[], description="演示", enabled=True, kind="image", block="self"))
        state = games.status(f.cfg, f.target.account, f.target.room, mode="runtime", now_ms=f.clock)
        mapping = {str(n) + suffix: item["id"] for n in range(22) for suffix in ("-up", "-rev")}
        games.update(f.cfg, f.target.account, f.target.room, mode="runtime", revision=state["revision"],
            config=dict(state["config"], enabled=True, inherit=False, expressive=True, tarot_assets=mapping), now_ms=f.clock)
        f.fake.reply_error = ProviderUnavailable("model offline")
        f.begin()
        f.add("tarot", "抽塔罗")
        f.poll()
        result = self.run_one()
        self.assertEqual(result.status, "simulated")
        self.assertEqual(len(f.fake.requests), 1)
        self.assertIn(result.result.notes["polish"], ("provider_unavailable", "no_provider_available"))
        self.assertTrue(result.result.reply.text)
        self.assertEqual([r["kind"] for r in f.rows("runtime_receipts")], ["text", "image"])

    def test_removed_games_are_background_and_do_not_create_activities(self):
        f = self.f
        state = games.status(f.cfg, f.target.account, f.target.room, mode="runtime", now_ms=f.clock)
        games.update(f.cfg, f.target.account, f.target.room, mode="runtime", revision=state["revision"],
            config=dict(state["config"], enabled=True, inherit=False), now_ms=f.clock)
        f.begin()
        for i, command in enumerate(("3d6", "签到", "今日运势", "来局21点")):
            f.add("removed" + str(i), command)
        self.assertEqual(f.poll()[0]["queued"], 0)
        self.assertEqual(self.run_one().status, "idle")

    def test_optional_tarot_expression_keeps_result_on_bad_config_or_excess_text(self):
        from wxbot_studio.pipeline import game_reply
        from test_turn import FakeCall
        from wxbot_studio.runtime.inbox import Stale
        f = self.f
        msg = dict(account_scope_id=f.target.account, group_scope_id=f.target.room,
                   msg_uid="synthetic", content="抽塔罗", ts_ms=f.clock)
        fixed = "愚者 · 正位\n今天的牌义是踏出第一步。"
        outcome = dict(kind="tarot", text=fixed, scene=dict(kind="tarot", allow_polish=True))
        for fake, expected in ((FakeCall(reply_error=ValueError("missing endpoint")), "invalid_model_config"),
                               (FakeCall(reply_text="很多字" * 200), "invalid_output")):
            result = game_reply.render(msg, outcome, TurnDeps(world=f.world,cfg=f.cfg,call=fake), f.clock)
            self.assertEqual(result.reply.text, fixed)
            self.assertEqual(result.notes["polish"], expected)
        def cancelled():
            raise Stale("scope changed")
        with self.assertRaises(Stale):
            game_reply.render(msg, outcome, TurnDeps(world=f.world,cfg=f.cfg,call=FakeCall(),guard=cancelled), f.clock)


if __name__ == "__main__":
    unittest.main()
