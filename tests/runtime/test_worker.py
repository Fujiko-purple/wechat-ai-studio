import unittest

from runtime_fixture import Fixture, NOW
from wxbot_studio.runtime import queue, worker
from wxbot_studio.runtime.inbox import Stale
from wxbot_studio.llm.types import ProviderUnavailable
from wxbot_studio.pipeline.turn import TurnDeps
from wxbot_studio.core.events import RuntimeLog

PARTS = tuple(queue.Part("text", f"模拟分段{i}") for i in range(3))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.f = f = Fixture(self)
        self.log = RuntimeLog(f.cfg)
        self.deps = TurnDeps(
            world=f.world,
            cfg=f.cfg,
            call=f.fake,
            recall=lambda _: [],
            persist_trace=True,
            runtime=self.log,
        )
        self.clock = lambda: f.clock

    def run_it(self, **kwargs):
        return worker.run_next(self.f.target, self.deps, clock=self.clock, **kwargs)

    def take(self, **kwargs):
        f = self.f
        return queue.claim(f.world, f.target, now=f.clock, **kwargs)

    def test_default_pure_reply_simulation_is_idempotent_and_private(self):
        f = self.f
        f.begin()
        f.add("history", "小禾负责签到。")
        f.clock += 1000
        f.add("turn")
        f.poll()
        result = self.run_it()
        self.assertEqual((result.status, result.parts), ("simulated", 1))
        self.assertEqual([r.purpose for r in f.fake.requests], ["router", "reply"])
        self.assertIn("小禾负责签到", str(f.fake.reply_requests[0].messages))
        self.assertFalse(hasattr(f.fake.reply_requests[0], "tools"))
        turns = f.rows()
        self.assertEqual(
            (turns[0]["trace_id"], turns[0]["status"]), (result.trace_id, "simulated")
        )
        receipts = f.rows("runtime_receipts")
        self.assertEqual([r["status"] for r in receipts], ["simulated"])
        self.assertNotIn(
            "小禾", str(receipts) + str(turns) + str(result) + str(self.log.read())
        )
        self.assertEqual(len(f.rows("turn_traces")), 1)
        self.assertEqual(self.run_it().status, "idle")
        self.assertEqual(len(f.fake.requests), 2)
        self.assertEqual(f.poll(), ({}, True))

    def test_hold_on_partial_delivery_timeout_then_manually_release_without_replay(
        self,
    ):
        f = self.f
        f.ready("one", "two")
        observed = []

        def peer(key, n, total):
            observed.append((key, n, total))
            with f.open() as other:
                self.assertEqual(
                    other.execute(
                        "SELECT status FROM runtime_receipts WHERE delivery_key=?",
                        (key,),
                    ).fetchone()[0],
                    "attempting",
                )
            if n == 2:
                raise TimeoutError("private")
            return key, "simulated"

        value = self.run_it(receipt=peer, compose=lambda _: PARTS)
        self.assertEqual((value.status, len(observed)), ("held", 2))
        held = f.rows()[0]
        self.assertEqual(
            [r["status"] for r in f.rows("runtime_receipts")], ["simulated", "unknown"]
        )
        self.assertEqual(self.run_it().status, "held")
        self.assertEqual(len(f.fake.requests), 2)
        with self.assertRaises(Stale):
            queue.abandon(
                f.world, f.target, held["id"], now=NOW, expected_update=NOW + 1
            )
        queue.abandon(
            f.world, f.target, held["id"], now=NOW, expected_update=held["updated_ms"]
        )
        self.assertEqual(self.run_it().status, "simulated")
        self.assertEqual([r["status"] for r in f.rows()], ["skipped", "simulated"])
        self.assertEqual(len(f.rows("runtime_receipts")), 3)

    def test_rehearsal_cannot_record_external_success_or_mismatched_key(self):
        f = self.f
        f.ready("m", "n")
        self.assertEqual(
            self.run_it(receipt=lambda key, n, total: (key, "confirmed")).status, "held"
        )
        queue.abandon(f.world, f.target, 1, now=NOW, expected_update=NOW)
        self.assertEqual(
            self.run_it(receipt=lambda key, n, total: ("other", "simulated")).status,
            "held",
        )
        self.assertEqual(
            [r["status"] for r in f.rows("runtime_receipts")], ["unknown", "unknown"]
        )

    def test_inflight_crash_never_retries(self):
        f = self.f
        f.ready("one", "two")
        task = self.take()
        key = queue.reserve(
            f.world, task, NOW, trace="trace-a", parts=PARTS, index=1, lease_ms=1000
        )
        with f.open() as other:
            self.assertIsNone(queue.claim(other, f.target, now=NOW + 999))
            self.assertIsNone(queue.claim(other, f.target, now=NOW + 1000))
        self.assertEqual(f.rows()[0]["status"], "held")
        self.assertEqual(f.rows("runtime_receipts")[0]["status"], "unknown")
        with self.assertRaises(Stale):
            queue.settle(f.world, task, NOW + 1001, key=key, outcome="simulated")
        self.assertEqual(self.run_it().status, "held")
        self.assertFalse(f.fake.requests)

    def test_crash_during_generation_fences_old_owner_and_retries_head_only(self):
        f = self.f
        f.ready("first", "second")
        orig = self.take(lease_ms=1000)
        with f.open() as other:
            self.assertIsNone(queue.claim(other, f.target, now=NOW + 999))
            new = queue.claim(other, f.target, now=NOW + 1000)
            self.assertEqual((orig.id, new.id, new.attempt), (1, 1, 2))
            self.assertNotEqual(orig.token, new.token)
            with self.assertRaises(Stale):
                queue.finish(f.world, orig, NOW + 1000, "failed", "no")
            queue.finish(other, new, NOW + 1001, "failed", "testing")
        self.assertEqual(self.take().id, 2)

    def test_inflight_result_stops_at_deadline_or_scope_loss(self):
        f = self.f
        f.ready("first", "second")

        def expire(_):
            f.clock += 2000
            return PARTS

        result = self.run_it(max_age_ms=1000, compose=expire)
        self.assertEqual(result.status, "skipped")
        self.assertEqual(f.rows("runtime_receipts"), [])

        def revoke(_):
            f.world.execute("UPDATE account_groups SET state='inactive'")
            return PARTS

        with self.assertRaises(Stale):
            self.run_it(compose=revoke)
        self.assertEqual(f.rows("runtime_receipts"), [])

    def test_expire_between_parts_never_sends_rest(self):
        f = self.f
        f.ready()

        def peer(key, n, total):
            f.clock += 1200
            return key, "simulated"

        result = self.run_it(max_age_ms=1000, receipt=peer, compose=lambda _: PARTS)
        self.assertEqual(result.status, "held")
        self.assertEqual(len(f.rows("runtime_receipts")), 1)
        self.assertEqual(f.rows()[0]["reason"], "expired_between_parts")

    def test_expired_queue_without_model_and_declined_first_part(self):
        f = self.f
        f.ready()
        f.clock += 121000
        self.assertEqual(self.run_it().status, "idle")
        self.assertEqual(f.rows()[0]["reason"], "expired")
        f.add("second")
        f.poll()
        self.assertEqual(
            self.run_it(receipt=lambda key, n, c: (key, "declined")).status, "failed"
        )
        self.assertEqual(len(f.fake.requests), 2)

    def test_provider_retry_is_bounded_and_never_crosses_head(self):
        f = self.f
        f.ready("one", "two")

        def unavailable(req):
            if req.purpose == "reply":
                raise ProviderUnavailable("provider failed")
            return f.fake(req)

        self.deps.call = unavailable
        self.assertEqual(self.run_it().status, "pending")
        self.assertEqual(self.run_it().status, "idle")
        f.clock += 1000
        self.assertEqual(self.run_it().status, "failed")
        self.assertEqual([r["attempts"] for r in f.rows()], [2, 0])
        self.assertEqual(f.rows("runtime_receipts"), [])

    def test_invalid_mode_or_substituted_account_cannot_claim_turn(self):
        f = self.f
        f.ready()
        self.deps.account_scope_id = f.target.account + 1
        with self.assertRaises(Stale):
            self.run_it()
        self.deps.account_scope_id = f.target.account
        self.deps.cfg.raw["bot"]["send_enabled"] = True
        with self.assertRaises(Stale):
            self.run_it()
        self.assertFalse(f.fake.requests)
        self.assertEqual(f.rows()[0]["attempts"], 0)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
