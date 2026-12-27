"""Operator controls through reception, generation and interrupted delivery."""

import json
import unittest

from runtime_fixture import Fixture
from wxbot_studio.ontology import room_policy
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn
from wxbot_studio.runtime import queue, room_controls, worker
from wxbot_studio.runtime.inbox import Stale
from wxbot_studio.admin.data_rooms import dispatch


class RoomPolicy(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)

    def save(self, **updates):
        f = self.f
        value, _, basis = room_policy.read(f.world, f.target.room)
        return room_controls.save(f.world, f.target.account, f.target.room,
                                 dict(value, **updates), basis, now=f.clock)

    def run_one(self):
        f = self.f
        return worker.run_next(f.target, TurnDeps(world=f.world, cfg=f.cfg,
            call=f.fake, recall=lambda _: []), clock=lambda: f.clock)

    def test_pause_preserves_messages_and_resume_skips_old_queue(self):
        f = self.f
        initial = len(f.rows("messages"))
        f.ready("waiting")
        self.assertEqual(self.save(paused=True)["retired"], 1)
        self.assertEqual(self.run_one().status, "idle")
        f.add("paused")
        counts, _ = f.poll()
        self.assertEqual(counts["paused"], 1)
        self.assertEqual(len(f.rows("messages")), initial + 2)
        self.save(paused=False)
        self.assertEqual(self.run_one().status, "idle")
        f.clock += 1000
        f.add("new")
        f.poll()
        self.assertEqual(self.run_one().status, "simulated")
        self.assertEqual(len(f.fake.requests), 2)

    def test_custom_names_and_all_text_share_receiver_and_pipeline_rules(self):
        f = self.f
        self.save(names=["小舟"])
        f.begin()
        f.add("old")
        f.add("custom", "小舟 谁负责签到？")
        counts, _ = f.poll()
        self.assertEqual((counts["queued"], counts["background"]), (1, 1))
        self.assertEqual(self.run_one().status, "simulated")
        self.save(require_mention=False)
        f.add("plain", "明天谁负责签到？")
        self.assertEqual(f.poll()[0]["queued"], 1)
        self.assertEqual(self.run_one().status, "simulated")

    def test_cooldown_uses_successful_turn_and_does_not_replay_waiting_calls(self):
        f = self.f
        self.save(cooldown_seconds=30)
        f.ready("one", "two")
        self.assertEqual(self.run_one().status, "simulated")
        self.assertEqual(self.run_one().status, "idle")
        self.assertEqual(f.rows()[-1]["reason"], "room_cooldown")
        f.clock += 31000
        f.add("later")
        f.poll()
        self.assertEqual(self.run_one().status, "simulated")

    def test_change_retires_generation_and_rejects_late_result(self):
        f = self.f
        f.ready()
        task = queue.claim(f.world, f.target, now=f.clock)
        self.save(paused=True)
        self.save(paused=False)
        with self.assertRaises(Stale):
            queue.reserve(f.world, task, f.clock, trace="late",
                parts=[queue.Part("text", "旧答案")], index=1, lease_ms=10000)
        self.assertEqual(f.rows()[0]["status"], "skipped")

    def test_change_during_partial_delivery_holds_receipts_for_review(self):
        f = self.f
        f.ready()
        task = queue.claim(f.world, f.target, now=f.clock)
        queue.reserve(f.world, task, f.clock, trace="partial",
            parts=[queue.Part("text", "第一段"), queue.Part("text", "第二段")],
            index=1, lease_ms=10000)
        self.save(paused=True)
        self.save(paused=False)
        self.assertEqual(f.rows()[0]["status"], "held")
        self.assertEqual(f.rows("runtime_receipts")[0]["status"], "unknown")
        self.assertEqual(self.run_one().status, "held")

    def test_compare_and_swap_preserves_unrelated_settings_and_old_schema(self):
        f = self.f
        f.world.execute("UPDATE groups SET settings_json=? WHERE scope_id=?",
                        (json.dumps(dict(other=dict(enabled=True))), f.target.room))
        _, _, basis = room_policy.read(f.world, f.target.room)
        self.save(names=["小舟", " 小舟 "])
        with self.assertRaises(Stale):
            room_controls.save(f.world, f.target.account, f.target.room,
                               dict(room_policy.DEFAULT), basis, now=f.clock)
        value, settings, _ = room_policy.read(f.world, f.target.room)
        self.assertEqual(value["names"], ["小舟"])
        self.assertEqual(settings["other"], dict(enabled=True))
        self.assertEqual(len(settings["reply_policy_history"]), 1)
        for table in ("runtime_receipts", "runtime_turns", "runtime_channels"):
            f.world.execute("DROP TABLE " + table)
        self.save(paused=True)
        self.assertTrue(room_policy.read(f.world, f.target.room)[0]["paused"])

    def test_direct_pipeline_honors_pause_without_model_call(self):
        f = self.f
        f.ready()
        self.save(paused=True)
        message = dict(f.world.execute("SELECT * FROM messages LIMIT 1").fetchone(),
                       account_scope_id=f.target.account)
        result = run_turn(TurnRequest(message), deps=TurnDeps(world=f.world,
            cfg=f.cfg, call=f.fake, recall=lambda _: []))
        self.assertEqual(result.reason_code, "room_paused")
        self.assertEqual(len(f.fake.requests), 0)

    def test_operator_endpoint_validates_value_and_current_basis(self):
        f = self.f
        body = dict(account=f.target.account, room=f.target.room, source="archive")
        saved = dispatch(f.cfg, "policy", body)
        bad = dict(saved["value"], cooldown_seconds=True)
        with self.assertRaises(ValueError):
            room_policy.validate(bad)
        result = dispatch(f.cfg, "save_policy", dict(body, value=dict(saved["value"], paused=True),
                           basis=saved["basis"], confirm=True))
        self.assertTrue(result["value"]["paused"])
        self.assertIn("basis", result)

    def test_resume_skips_unread_messages_from_the_paused_period(self):
        f = self.f
        f.begin()
        self.save(paused=True)
        f.add("unread")
        f.clock += 1000
        self.save(paused=False)
        self.assertEqual(f.poll()[0]["before_resume"], 1)
        self.assertEqual(f.rows(), [])

    def test_delayed_poll_does_not_replay_a_call_inside_cooldown(self):
        f = self.f
        self.save(cooldown_seconds=30)
        f.ready()
        self.assertEqual(self.run_one().status, "simulated")
        f.clock += 1000
        f.add("during-gap")
        f.clock += 30000
        f.poll()
        self.assertEqual(self.run_one().status, "idle")
        self.assertEqual(f.rows()[-1]["reason"], "room_cooldown")

    def test_pause_during_planning_prevents_reply_model_start(self):
        f = self.f
        f.ready()
        def invoke(request):
            result = f.fake(request)
            if request.purpose == "router":
                self.save(paused=True)
            return result
        with self.assertRaises(Stale):
            worker.run_next(f.target, TurnDeps(world=f.world, cfg=f.cfg,
                call=invoke, recall=lambda _: []), clock=lambda: f.clock)
        self.assertEqual([r.purpose for r in f.fake.requests], ["router"])

    def test_conflicting_operator_write_keeps_stale_error(self):
        f = self.f
        body = dict(account=f.target.account, room=f.target.room, source="archive")
        saved = dispatch(f.cfg, "policy", body)
        self.save(paused=True)
        with self.assertRaises(Stale):
            dispatch(f.cfg, "save_policy", dict(body, value=saved["value"],
                        basis=saved["basis"], confirm=True))


if __name__ == "__main__":
    unittest.main()
