"""R5 · 实际调查任务在途取消（轻量令牌/手动 cancel/不影响其他任务）回归。"""
from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for extra in ("src", "tools/eval", "tests/curator"):
    if str(ROOT / extra) not in sys.path:
        sys.path.insert(0, str(ROOT / extra))

from test_manual import DONE, REQ, SCOPE, launch, related, sample, scripted, service  # noqa: E402
from wxbot_studio.curator import manifest, program_dispatch, program_ledger, runner  # noqa: E402
from wxbot_studio.curator.program_ledger import ProgramReceiptStore, input_digest  # noqa: E402
from wxbot_studio.curator.program_runtime import ProgramResult  # noqa: E402
from wxbot_studio.curator.programs import PROTOCOL_VERSION, builtin_registry, canonical_json  # noqa: E402
from wxbot_studio.curator.workspace import binding  # noqa: E402
from wxbot_studio.storage import db, worklog  # noqa: E402

RUN_PROGRAM_TOOL = "run_program"


def _run_program(refs, *, purpose="核对本批原话的内容指纹", params=None):
    return {
        "tool": RUN_PROGRAM_TOOL,
        "arguments": {
            "program": "content.fingerprint", "version": "1.0.0", "purpose": purpose,
            "refs": list(refs), "params": {} if params is None else params,
        },
    }


def _event(m, job, step):
    return m.request("event", dict(related(job), seq=step["seq"]))


def _bucket(world):
    scope = manifest.authorize(world, SCOPE["account"], SCOPE["room"])
    return binding(world, scope)


def _store(cfg):
    return ProgramReceiptStore(cfg.path("paths.world_db"))


def _cancelled_result(call, reason):
    spec = builtin_registry().resolve(call.program, call.version)
    input_text = canonical_json(call.input)
    return ProgramResult(
        call_id="c" * 32, program=call.program, version=call.version, status="cancelled",
        ok=False, output=None, error_code="cancelled", message=reason,
        output_sha256=None, output_bytes=None, exit_code=None,
        stdout="", stderr="", stdout_bytes=0, stderr_bytes=0,
        stdout_truncated=False, stderr_truncated=False, artifacts=(),
        duration_ms=5, started_at="2026-12-21T01:00:00.000Z",
        finished_at="2026-12-21T01:00:01.000Z", protocol_version=PROTOCOL_VERSION,
        purpose=call.purpose, input_refs=tuple(call.input_refs),
        input_sha256=input_digest(call.input), input_bytes=len(input_text.encode("utf-8")),
        read_scope=tuple(sorted(spec.read_scope)), scope={}, limits={}, workspace_cleaned=True,
    )


class ProgramCancelTokenTest(unittest.TestCase):
    def setUp(self):
        if not hasattr(runner, "ProgramCancelToken") or not hasattr(runner, "PROGRAM_STOP_REASON"):
            self.fail("runner 轻量取消令牌尚未实现（红测基线）")

    def _token(self, *, clock, reader, started=0.0, batch_started=0.0,
               budget=None, interval=0.5):
        return runner.ProgramCancelToken(
            "unused-work-path", "bucket-a", "job-a",
            started=started, batch_started=batch_started,
            budget=budget or {"seconds": 100.0, "total_seconds": 200.0},
            interval=interval, clock=clock, reader=reader,
        )

    def test_token_throttles_job_reads_and_uses_fixed_safe_reason(self):
        now = [100.0]
        reads = []
        state = {"value": ("running", time.time() + 1000)}

        def reader():
            reads.append(1)
            return state["value"]

        token = self._token(clock=lambda: now[0], reader=reader, started=100.0, batch_started=100.0,
                            interval=0.5)
        for _ in range(1000):
            self.assertFalse(token.cancelled)
        self.assertEqual(len(reads), 1, "同一节流窗口内大量轮询只能读一次轻量状态")
        now[0] = 100.4
        self.assertFalse(token.cancelled)
        self.assertEqual(len(reads), 1, "未到有界频率下限不得重复读库")
        now[0] = 100.5
        self.assertFalse(token.cancelled)
        self.assertEqual(len(reads), 2)

        state["value"] = ("cancelled", time.time() + 1000)
        now[0] = 101.1
        self.assertTrue(token.cancelled)
        self.assertEqual(len(reads), 3)
        self.assertEqual(token.reason, runner.PROGRAM_STOP_REASON)
        self.assertTrue(token.reason and "secret" not in token.reason.lower())
        for _ in range(50):
            self.assertTrue(token.cancelled)
        self.assertEqual(len(reads), 3, "停止后不再继续轮询读库")

        fixed_reason = runner.PROGRAM_STOP_REASON
        for status, lease in (("partial", time.time() + 1000), ("failed", time.time() + 1000),
                              ("running", time.time() - 1), ("running", 0)):
            token_case = self._token(clock=lambda: 100.0, reader=lambda s=status, l=lease: (s, l),
                                     started=100.0, batch_started=100.0, interval=0.5)
            self.assertTrue(token_case.cancelled, (status, lease))
            self.assertEqual(token_case.reason, fixed_reason)

        def missing():
            return None

        token_missing = self._token(clock=lambda: 100.0, reader=missing, started=100.0, batch_started=100.0)
        self.assertTrue(token_missing.cancelled)
        self.assertEqual(token_missing.reason, fixed_reason)

        def broken():
            raise RuntimeError("secret-db-detail-should-not-leak")

        token_broken = self._token(clock=lambda: 100.0, reader=broken, started=100.0, batch_started=100.0)
        self.assertTrue(token_broken.cancelled)
        self.assertEqual(token_broken.reason, fixed_reason)

        queued = self._token(clock=lambda: 100.0, started=100.0, batch_started=100.0,
                             reader=lambda: ("queued", time.time() + 1000))
        self.assertFalse(queued.cancelled)

    def test_token_checks_single_batch_and_total_time_budgets_before_reading(self):
        now = [500.0]
        reads = []

        def active_reader():
            reads.append(1)
            return ("running", time.time() + 1000)

        token = self._token(
            clock=lambda: now[0], reader=active_reader, started=500.0, batch_started=500.0,
            budget={"seconds": 10.0, "total_seconds": 30.0}, interval=100.0,
        )
        self.assertFalse(token.cancelled)
        self.assertEqual(len(reads), 1)
        now[0] = 509.9
        self.assertFalse(token.cancelled)
        self.assertEqual(len(reads), 1)
        now[0] = 510.0
        self.assertTrue(token.cancelled, "单批时间上限到达即停止")
        self.assertEqual(len(reads), 1, "预算超限无需再读库")
        self.assertEqual(token.reason, runner.PROGRAM_STOP_REASON)

        reads_total = []
        token_total = self._token(
            clock=lambda: 1000.0,
            reader=lambda: reads_total.append(1) or ("running", time.time() + 1000),
            started=900.0, batch_started=900.0,
            budget={"seconds": 200.0, "total_seconds": 100.0}, interval=100.0,
        )
        self.assertTrue(token_total.cancelled, "任务总时间上限到达即停止")
        self.assertEqual(reads_total, [])
        self.assertEqual(token_total.reason, runner.PROGRAM_STOP_REASON)

        reads_ok = []
        token_ok = self._token(
            clock=lambda: 1000.0,
            reader=lambda: reads_ok.append(1) or ("running", time.time() + 1000),
            started=950.0, batch_started=990.0,
            budget={"seconds": 20.0, "total_seconds": 100.0}, interval=100.0,
        )
        self.assertFalse(token_ok.cancelled)
        self.assertEqual(len(reads_ok), 1)

    def test_default_reader_only_selects_status_and_lease_for_this_job(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-cancel-token-") as tmp:
            world = Path(tmp) / "world.db"
            work_path = worklog.location(world)
            with worklog.open_work(world, write=True) as conn:
                lease = int(time.time()) + 300
                conn.execute(
                    "INSERT INTO jobs(id,bucket,status,lease,created_at,spec,result) VALUES(?,?,?,?,?,?,?)",
                    ("job-a", "bucket-a", "running", lease, "now", "{}", "{}"),
                )
                conn.execute(
                    "INSERT INTO jobs(id,bucket,status,lease,created_at,spec,result) VALUES(?,?,?,?,?,?,?)",
                    ("job-b", "bucket-a", "cancelled", 0, "now", "{}", "{}"),
                )
            statements = []
            original_connect = db.connect

            def traced_connect(*args, **kwargs):
                conn = original_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            token = runner.ProgramCancelToken(
                work_path, "bucket-a", "job-a",
                started=time.monotonic(), batch_started=time.monotonic(),
                budget={"seconds": 100.0, "total_seconds": 200.0}, interval=0.01,
            )
            with patch.object(runner.db, "connect", side_effect=traced_connect):
                for _ in range(50):
                    self.assertFalse(token.cancelled)
                self.assertEqual(len(statements), 1)
                sql = statements[0].lower()
                self.assertIn("select status, lease from jobs", sql)
                self.assertIn("where bucket=", sql)
                self.assertNotIn("result", sql)
                self.assertNotIn("spec", sql)
                self.assertNotIn("select *", sql)
                with closing(original_connect(work_path)) as writer:
                    writer.execute("UPDATE jobs SET status='cancelled' WHERE id='job-a'")
                time.sleep(0.03)
                self.assertTrue(token.cancelled)
                self.assertEqual(token.reason, runner.PROGRAM_STOP_REASON)
                self.assertEqual(len(statements), 2)
                self.assertTrue(token.cancelled)
                self.assertEqual(len(statements), 2, "停止后不再读库")


class ManualProgramCancelTest(unittest.TestCase):
    def setUp(self):
        if not hasattr(runner, "ProgramCancelToken") or not hasattr(runner, "PROGRAM_STOP_REASON"):
            self.fail("runner 轻量取消令牌尚未实现（红测基线）")

    def test_manual_cancel_stops_inflight_program_without_next_model_step_or_other_task_impact(self):
        with sample() as (cfg, w):
            bucket = _bucket(w)
            store = _store(cfg)
            # 另一个独立任务先正常完成并留下已确认回执，取消不得影响它。
            other = launch(
                service(cfg, _run_program(["m4"], purpose="独立任务的正常核对"), DONE),
                dict(REQ, mode="range"),
            )
            self.assertEqual(other["status"], "completed", other["summary"])
            other_before = store.records(bucket, other["id"])
            self.assertEqual(len(other_before), 1)
            self.assertEqual(other_before[0]["state"], "completed")

            queue = []
            action1 = _run_program(["m3"], purpose="先完成第一条历史回执")
            action2 = _run_program(["m4"], purpose="第二条在途取消")
            from wxbot_studio.curator import manual as manual_module
            m = manual_module.Manual(
                cfg, llm=scripted(action1, action2, DONE), spawn=queue.append,
            )
            job = launch(m, dict(REQ, mode="range"))
            self.assertEqual(len(queue), 1)
            self.assertEqual(m.llm.calls, 0)

            entered = threading.Event()
            cancel_done = threading.Event()
            seen = {"calls": []}
            original_execute = program_dispatch.ProgramExecutor.execute

            def fake_execute(self, call, *, cancel_token=None):
                index = len(seen["calls"])
                seen["calls"].append({"cancel_token": cancel_token})
                if index == 0:
                    return original_execute(self, call, cancel_token=cancel_token)
                entered.set()
                if cancel_token is None:
                    cancel_done.wait(10)
                    seen["observed"] = False
                    seen["reason"] = ""
                    return _cancelled_result(call, "no-token")
                deadline = time.monotonic() + 10
                observed = False
                while time.monotonic() < deadline:
                    if cancel_token.cancelled:
                        observed = True
                        break
                    time.sleep(0.01)
                seen["observed"] = observed
                seen["reason"] = cancel_token.reason
                self.assertTrue(observed, "可控执行替身必须通过 ProgramExecutor 令牌看到停止")
                return _cancelled_result(call, cancel_token.reason)

            thread = threading.Thread(target=queue[0], name="cancel-check-worker")
            with patch.object(program_dispatch.ProgramExecutor, "execute", fake_execute):
                thread.start()
                self.assertTrue(entered.wait(15), "第二次程序执行应已进入替身")
                before_cancel = store.records(bucket, job["id"])
                self.assertEqual(len(before_cancel), 2)
                self.assertEqual(before_cancel[0]["state"], "completed")
                self.assertEqual(before_cancel[1]["state"], "started")
                self.assertIsNotNone(before_cancel[0]["output"])
                try:
                    m.request("cancel", related(job))
                finally:
                    cancel_done.set()
                thread.join(20)
            self.assertFalse(thread.is_alive(), "取消应在途终止本次执行，不遗留工作线程")

            self.assertEqual(len(seen["calls"]), 2)
            self.assertIsNotNone(seen["calls"][0]["cancel_token"])
            self.assertIsNotNone(seen["calls"][1]["cancel_token"])
            self.assertIs(seen["observed"], True)
            self.assertEqual(seen["reason"], runner.PROGRAM_STOP_REASON)
            self.assertEqual(m.llm.calls, 2, "取消后不得进入下一模型步骤（第三个 DONE 不执行）")
            time.sleep(0.05)
            self.assertEqual(m.llm.calls, 2)

            final = m.request("detail", related(job))
            self.assertEqual(final["status"], "cancelled")
            self.assertEqual(final["processed"], 0, "未完成批次不记进度")
            self.assertEqual(final["drafts"], [])
            self.assertEqual(final["classes"], [])
            self.assertEqual(final["recovery"]["tools"], 1,
                             "只保留已确认完成的历史操作断点；在途取消尝试不属于已确认进度")

            records = store.records(bucket, job["id"])
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0], before_cancel[0], "先完成的已确认历史回执必须原样保留")
            self.assertEqual(records[0]["state"], "completed")
            second = records[1]
            self.assertEqual(second["state"], "cancelled", "在途尝试必须落安全终态而非残留 started")
            self.assertIsNone(second["output"])
            self.assertIsNone(second["output_sha256"])
            self.assertEqual(second["artifacts"], [])
            self.assertIn(second["error_code"], ("authorization_revoked", "cancelled"))
            self.assertNotEqual(second["op_key"], records[0]["op_key"])

            # 独立任务不受本次取消影响；取消后仍可正常运行其他新任务。
            self.assertEqual(m.request("detail", related(other))["status"], "completed")
            self.assertEqual(store.records(bucket, other["id"]), other_before)
            after = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(after["status"], "completed", after["summary"])
            self.assertFalse(w.execute("SELECT 1 FROM objects").fetchone())
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())


if __name__ == "__main__":
    unittest.main(verbosity=2)
