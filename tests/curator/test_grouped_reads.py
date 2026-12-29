"""Bounded groups are serialized through the real investigator, never through a fake executor."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_native_planner as fx
import test_session_delivery as delivery
from test_manual import DONE, launch, service
from wxbot_studio.curator import manifest, session
from wxbot_studio.curator.workspace import Stopped


def native(*calls):
    return fx.reply(*(fx.call(name, args, f"ref_{i}") for i, (name, args) in enumerate(calls, 1)))


def lookup(term):
    return dict(tool="find", arguments={"query": term})


def text_group(*terms):
    return dict(content=json.dumps([lookup(term) for term in terms]), usage=dict(total_tokens=100))


class GroupedReadTest(unittest.TestCase):
    execute = fx.NativePlannerTest.execute
    pairs = fx.NativePlannerTest.pairs

    def test_four_native_requests_are_paired_in_order_and_transport_retry_does_not_repeat_reads(self):
        with fx.sample() as (cfg, world):
            ids = fx.seed(world)
            group = native(
                ("find", {"query": "夜空"}), ("inspect", {"id": ids[0]}),
                ("inspect_many", {"ids": ids[1:3]}),
                ("govern", {"tool": "read_classifications", "arguments": {"limit": 2}}),
            )
            job, bodies = self.execute(cfg, group, 429, fx.FINISH)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["usage"]["tokens"], 200)
            self.assertEqual(job["usage"]["unknown_calls"], 1)
            self.assertEqual(bodies[1], bodies[2])
            self.assertEqual(fx.executed(job), ["find", "inspect", "inspect_many", "read_classifications"])
            self.assertEqual([p[0] for p in self.pairs(bodies[1])], ["find", "inspect", "inspect_many", "govern"])
            self.assertEqual([m["tool_call_id"] for m in bodies[1]["messages"] if m["role"] == "tool"],
                             ["ref_1", "ref_2", "ref_3", "ref_4"])
            self.assertEqual(sum(e.get("requested_reads", 0) for e in job["events"]), 4)
            self.assertNotIn("ref_1", str(job))
            self.assertFalse(job["drafts"] or job["work_items"] or job["classes"])

    def test_mixed_ambiguous_or_unauthorized_group_is_rejected_before_dispatch(self):
        read = ("find", {"query": fx.REJECTED})
        bad = [
            native(read, ("finish", {"summary": "不能一起结束"})),
            native(read, ("govern", {"tool": "plan", "arguments": {"steps": ["一步"], "current": 1}})),
            native(read, ("govern", {"tool": "compare_classifications", "arguments": {"left_id": 1, "right_id": 2}})),
            native(read, ("govern", {"tool": "read_material", "arguments": {"id": 1}})),
            native(read, ("inspect_many", {"ids": [True]})),
            native(read, ("inspect", '{"id":1,"id":2}')),
            native(read, ("inspect", {"id": 1, "account": 2})),
            native(read, ("find", {"query": fx.KEY})),
            native(read, read),
            fx.reply(fx.call(*read, "same_id"), fx.call("catalog", {}, "same_id")),
            native(*(read for _ in range(5))),
        ]
        with fx.sample() as (cfg, _):
            for i, reply in enumerate(bad):
                with self.subTest(i=i):
                    job, bodies = self.execute(cfg, reply, fx.READ, fx.FINISH)
                    self.assertEqual(job["status"], "completed", job["summary"])
                    self.assertEqual(fx.executed(job), ["catalog"])
                    self.assertEqual(self.pairs(bodies[1]), [])
                    self.assertIn("refused", str(bodies[1]["messages"]))
                    self.assertNotIn("ref_1", str(bodies))

    def test_first_denial_stops_remainder_and_does_not_replay_bad_args(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            group = native(("find", {"query": "观测"}), ("inspect", {"id": 987654321}),
                           ("find", {"query": fx.REJECTED}))
            job, bodies = self.execute(cfg, group, fx.READ, fx.FINISH)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(fx.executed(job), ["find", "catalog"])
            pairs = self.pairs(bodies[1])
            self.assertEqual(len(pairs), 2)
            self.assertEqual(pairs[-1][:2], ("inspect", {}))
            self.assertIn("skipped_reads", pairs[-1][2])
            self.assertNotIn("987654321", str(bodies))
            self.assertNotIn("ref_3", str(bodies))

    def test_correction_uses_ids_from_a_delivered_directory_and_not_from_the_failed_query(self):
        with fx.sample() as (cfg, world), patch.object(session, "_MAX_HISTORY", 1):
            ids = fx.seed(world)
            job, bodies = self.execute(
                cfg, fx.reply(fx.call("catalog", {"limit": 4})),
                native(("inspect", {"id": 987654321}), ("find", {"query": fx.REJECTED})), fx.FINISH,
            )
            self.assertEqual(fx.executed(job), ["catalog"])
            last, = self.pairs(bodies[-1])
            self.assertEqual(last[:2], ("inspect", {}))
            self.assertIn("recent_directory_ids", last[2])
            self.assertTrue(any(str(oid) in last[2] for oid in ids))
            self.assertNotIn("987654321", last[2])

    def test_text_protocol_accepts_only_complete_independent_reads(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            group = [lookup("夜空"), dict(tool="catalog", arguments={"limit": 2})]
            job = launch(service(cfg, group, DONE), fx.CATALOG)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(fx.executed(job), ["find", "catalog"])
            self.assertEqual(job["usage"]["calls"], 2)
            for bad in ([lookup("夜空"), DONE], [lookup("夜空"), dict(tool="draft", arguments={})],
                        [lookup("夜空"), dict(tool="catalog", arguments={"scope": 3})]):
                job = launch(service(cfg, bad, DONE), fx.CATALOG)
                self.assertEqual(fx.executed(job), [])
                self.assertTrue(any("整组未执行" in e["summary"] for e in job["events"]))

    def test_queued_reads_do_not_grant_delivery_or_bypass_missing_receipt(self):
        replies = iter([text_group("甲", "乙"), delivery.DONE])
        driver, seen, trace = delivery.make(llm=lambda _: next(replies))
        driver.configure_actions({"find"})
        first, *_ = driver.call("规划")
        with self.assertRaises(session.Halt):
            driver.call("不能跳过回执")
        driver.remember(first, {"found": ["甲"]}, "第一条")
        driver.context()
        second, *_ = driver.call("规划")
        self.assertEqual((len(trace.events), driver.calls, driver.spent), (1, 1, 100))
        self.assertEqual(seen, [])
        driver.remember(second, {"found": ["乙"]}, "第二条")
        with patch.object(session, "_MAX_HISTORY", 1):
            driver.call("收尾")
        self.assertEqual(seen, [(1,)])
        self.assertEqual(driver.compacted, 1)

    def test_lease_and_authorization_are_checked_before_next_item(self):
        def stop(label, _):
            if label == "核对同组查询":
                raise Stopped("合成撤权")

        driver, seen, _ = delivery.make(llm=lambda _: text_group("甲", "乙"), checkpoint=stop)
        driver.configure_actions({"find"})
        first, *_ = driver.call("规划")
        driver.remember(first, {"found": ["甲"]}, "查阅")
        with self.assertRaises(Stopped):
            driver.call("规划")
        self.assertEqual(driver.calls, 1)
        self.assertEqual(len(driver.turns), 1)
        self.assertEqual(seen, [])

    def test_step_limit_preflight_reserves_a_finish_slot_and_special_modes_can_opt_out(self):
        pair = native(("catalog", {}), ("find", {"query": "观测"}))
        for limit, expected in ((2, []), (3, ["catalog", "find"])):
            with fx.sample() as (cfg, _), patch.dict(
                    manifest.BUDGETS, {"standard": dict(manifest.BUDGETS["standard"], calls=limit)}):
                job, bodies = self.execute(cfg, pair, fx.FINISH)
                self.assertEqual(fx.executed(job), expected)
                self.assertEqual(len(bodies), 2)
                if expected:
                    self.assertEqual(set(fx.schema(bodies[-1])), {"finish"})
        driver, _, _ = delivery.make(llm=lambda _: text_group("甲", "乙"))
        driver.configure_actions({"find"}, grouped=False)
        self.assertIsNone(driver.call("规划")[0])
        self.assertIn("整组未执行", driver.action_issue)

    def test_compaction_and_recovery_never_fabricate_or_replay_call_ids(self):
        with fx.sample() as (cfg, world), patch.object(session, "_MAX_HISTORY", 1):
            fx.seed(world)
            pair = native(("find", {"query": "观测"}), ("catalog", {"limit": 2}))
            failed, bodies = self.execute(cfg, pair, 401)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual([p[0] for p in self.pairs(bodies[-1])], ["catalog"])
            self.assertNotIn("ref_1", str(bodies[-1]))
            resumed, requests = self.execute(cfg, fx.FINISH, req=dict(fx.CATALOG, parent=failed["id"], recover=True))
            self.assertEqual(resumed["status"], "completed", resumed["summary"])
            self.assertEqual(self.pairs(requests[0]), [])
            self.assertNotIn("ref_2", str(requests))


if __name__ == "__main__":
    unittest.main()
