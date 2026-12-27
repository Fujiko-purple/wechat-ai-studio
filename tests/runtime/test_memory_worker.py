"""R6 记忆后台单消费者回归：临时合成库、注入客户端与真实线程，不联网、不发消息。"""

from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src")]

from wxbot_studio.core import events
from wxbot_studio.core.config import Config
from wxbot_studio.llm.types import ProviderUnavailable
from wxbot_studio.runtime import memory_drafts, memory_worker
from wxbot_studio.runtime.memory_worker import MemoryWorker
from wxbot_studio.storage import db, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"
CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"


def judge_json(uid, quote=QUOTE, claim="群内约定小林每周三负责整理群精华", useful=True, skip=""):
    return json.dumps({"useful": useful, "skip_reason": skip,
                       "candidates": [{"claim": claim, "evidence": [uid], "quote": quote}] if useful else []},
                      ensure_ascii=False)


def draft_json(uid, term="群精华整理", meaning="每周三整理群精华"):
    return json.dumps({"items": [{
        "action": "create_object", "kind": "meme", "target": None,
        "fields": {"term": term, "meaning": meaning}, "evidence": [uid],
        "reason": "群内有明确约定", "positives": ["谁负责整理群精华？", "群精华什么时候整理？"],
        "negatives": ["今天星期几？"],
    }]}, ensure_ascii=False)


def model_result(text, *, prompt_tokens=11, completion_tokens=7, latency_ms=5, finish_reason="stop"):
    return SimpleNamespace(
        text=text,
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                              total_tokens=prompt_tokens + completion_tokens, latency_ms=latency_ms),
        finish_reason=finish_reason, temporary=False,
    )


def standard_handler(request):
    payload = json.loads(request.messages[-1]["content"])
    if request.purpose == "screen":
        uid = payload["messages"][-1]["ref"]
        return model_result(judge_json(uid), prompt_tokens=11, completion_tokens=7, latency_ms=5)
    if request.purpose == "curator":
        uid = payload["verified_claims"][0]["evidence"][0]
        return model_result(draft_json(uid), prompt_tokens=13, completion_tokens=9, latency_ms=6)
    raise AssertionError("unexpected purpose " + str(request.purpose))


class DummyClient:
    def __init__(self, handler, calls):
        self.handler = handler
        self.calls = calls

    def complete(self, request):
        self.calls.append(request)
        return self.handler(request)


class Fixture:
    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-worker-")
        case.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.path = self.tmp / "world.db"
        self.world = db.connect(self.path)
        case.addCleanup(self.world.close)
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("account", "acct-1", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-1", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "room@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "room@chatroom", "测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-room", "stream-room", NOW))
        self.clock = NOW
        self.t0 = NOW + 100
        self.seq = 0
        self.cfg = Config(raw={
            "admin": {"port": 18899},
            "paths": {"world_db": str(self.path), "index_db": str(self.tmp / "index.db")},
            "llm": {"providers": [{
                "provider": "svc-a", "model_id": "base-a", "context_window": 32768,
                "max_output_tokens": 2048, "base_url": "http://127.0.0.1:18063/v1", "timeout_s": 60,
            }]},
        }, sources=(), base_dir=self.tmp)

    def work(self):
        return worklog.location(self.path)


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.world = self.f.world
        self.cfg = self.f.cfg
        self.account = self.f.account
        self.room = self.f.room
        self.t0 = self.f.t0
        self.log = events.RuntimeLog(self.cfg)

    def configure_memory(self, judge=None, draft=None, *, params=None):
        chains = {
            "judge": list(judge or [{"provider": "svc-a", "model": "judge-m", "timeout_ms": 20000}]),
            "draft": list(draft or [{"provider": "svc-a", "model": "draft-m", "timeout_ms": 25000}]),
        }
        return memory_drafts.configure(self.world, self.account, self.room, enabled=True,
                                       chains=chains, params=params, now=self.f.clock - 10)

    def _insert_confirmed(self, content=CONTENT):
        self.f.seq += 1
        seq = self.f.seq
        stamp = self.f.clock + seq
        uid = "worker-msg-%04d" % seq
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, "wxid_alice", "小A", "text", content, stamp - 1000, TS))
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,?,'confirmed','',?,1,?,?)""",
            (self.account, self.room, uid, seq, "trace-" + uid, stamp, stamp))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + uid])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (turn_id, digest, "dk-" + uid, stamp))
        return {"turn_id": turn_id, "uid": uid, "stamp": stamp}

    def enqueue(self):
        event = self._insert_confirmed()
        result = memory_drafts.on_delivery_confirmed(self.world, event["turn_id"], now=event["stamp"])
        self.assertEqual(result["status"], "queued", result)
        event["event_id"] = result["event"]["event_id"]
        return event

    def seed_unhooked(self):
        event = self._insert_confirmed()
        verified = memory_drafts.verify_confirmed(self.world, event["turn_id"])
        self.assertTrue(verified["ok"])
        event["event_id"] = verified["event"]["event_id"]
        return event

    def wait_for(self, predicate, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def make_worker(self, calls, *, handler=standard_handler, **options):
        opts = dict(
            client_factory=lambda: DummyClient(handler, calls),
            now=lambda: self.t0,
            idle_s=0.02,
            error_backoff_s=0.05,
            lease_ms=5000,
            deadline_ms=3000,
            reconcile_limit=5,
        )
        opts.update(options)
        return MemoryWorker(self.cfg, self.log, **opts)


class WorkerFlowTests(Base):
    def test_confirmed_event_is_consumed_by_real_thread_to_pending_review_and_duplicate_not_redone(self):
        self.configure_memory()
        event = self.enqueue()
        calls = []
        worker = self.make_worker(calls)
        worker.start()
        self.assertTrue(self.wait_for(lambda: len(memory_drafts.list_drafts(self.world, self.account, self.room)) == 1))
        worker.close()
        thread = worker.thread
        self.assertIsNotNone(thread)
        self.assertIs(thread.daemon, False)
        self.assertEqual(thread.name, "studio-memory-worker")
        self.assertFalse(thread.is_alive())
        drafts = memory_drafts.list_drafts(self.world, self.account, self.room)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["status"], "pending_review")
        self.assertEqual([request.purpose for request in calls], ["screen", "curator"])
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        self.assertEqual((job["status"], job["reason"]), ("completed", "draft_created"))
        self.assertEqual(job["stages"]["judge"]["usage"],
                         {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18, "latency_ms": 5})
        draft = memory_drafts.read_draft(self.world, self.account, self.room, drafts[0]["id"])
        self.assertEqual(draft["content"]["status"], "pending_review")
        self.assertEqual(draft["content"]["items"][0]["fields"]["term"], "群精华整理")
        before = memory_drafts.status(self.world, self.account, self.room)
        self.assertEqual((before["draft_count"], before["counts"].get("completed")), (1, 1))
        duplicate = memory_drafts.on_delivery_confirmed(self.world, event["turn_id"], now=self.t0)
        self.assertEqual((duplicate["status"], duplicate["new_event"]), ("duplicate", False))
        second_calls = []
        second = self.make_worker(second_calls)
        second.start()
        self.assertTrue(self.wait_for(lambda: second.cycles >= 3, timeout=2.0))
        second.close()
        after = memory_drafts.status(self.world, self.account, self.room)
        self.assertEqual(second_calls, [])
        self.assertEqual((after["draft_count"], after["counts"].get("completed")), (1, 1))
        self.assertEqual(len(memory_drafts.list_jobs(self.world, self.account, self.room)), 1)

    def test_startup_reconcile_once_consumes_missed_confirmed_turn_with_readonly_world(self):
        self.configure_memory()
        event = self.seed_unhooked()
        world_path = self.f.path.resolve()
        real_connect = memory_worker.db.connect
        connects = []

        def spy_connect(path, *args, **kwargs):
            connects.append((Path(str(path)).resolve(), kwargs.get("readonly")))
            return real_connect(path, *args, **kwargs)

        calls = []
        with patch.object(memory_worker.db, "connect", side_effect=spy_connect):
            worker = self.make_worker(calls)
            worker.start()
            self.assertTrue(self.wait_for(lambda: len(memory_drafts.list_drafts(self.world, self.account, self.room)) == 1))
            worker.close()
        drafts = memory_drafts.list_drafts(self.world, self.account, self.room)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["status"], "pending_review")
        self.assertEqual([request.purpose for request in calls], ["screen", "curator"])
        self.assertEqual((worker.last_reconcile.get("status"), worker.last_reconcile.get("queued")), ("ok", 1))
        world_calls = [readonly for path, readonly in connects if path == world_path]
        self.assertTrue(world_calls)
        self.assertTrue(all(readonly is True for readonly in world_calls))
        self.assertEqual(memory_drafts.get_job(self.f.path, event["event_id"])["status"], "completed")

    def test_each_cycle_builds_and_closes_a_fresh_adapter_with_bounded_pending_call(self):
        self.configure_memory()
        self.enqueue()
        self.enqueue()
        calls = []
        real_adapter = memory_worker.MemoryModelAdapter
        instances = []

        def adapter_factory(*args, **kwargs):
            instance = real_adapter(*args, **kwargs)
            instances.append(instance)
            return instance

        real_process = memory_worker.memory_drafts.process_pending
        captured = []

        def spy_process(*args, **kwargs):
            captured.append(dict(kwargs))
            return real_process(*args, **kwargs)

        with patch.object(memory_worker, "MemoryModelAdapter", side_effect=adapter_factory), \
                patch.object(memory_worker.memory_drafts, "process_pending", side_effect=spy_process):
            worker = self.make_worker(calls, lease_ms=6000, deadline_ms=2500, idle_s=0.02)
            worker.start()
            self.assertTrue(self.wait_for(lambda: len(memory_drafts.list_drafts(self.world, self.account, self.room)) == 2))
            worker.close()
        self.assertEqual(len(instances), 2)
        self.assertNotEqual(id(instances[0]), id(instances[1]))
        self.assertTrue(all(instance.closed for instance in instances))
        self.assertTrue(all(instance.pinned_event_id is None for instance in instances))
        self.assertGreaterEqual(len(captured), 2)
        for kwargs in captured:
            self.assertEqual(kwargs["limit"], 1)
            self.assertEqual(kwargs["lease_ms"], 6000)
            self.assertEqual(kwargs["deadline_ms"], 2500)
        self.assertEqual([request.purpose for request in calls], ["screen", "curator", "screen", "curator"])
        self.assertEqual(worker.processed, 2)

    def test_thread_is_single_non_daemon_and_start_close_are_idempotent_and_interruptible(self):
        worker = self.make_worker([], idle_s=30.0, error_backoff_s=5.0)
        worker.start()
        thread = worker.thread
        self.assertIsNotNone(thread)
        self.assertIs(thread.daemon, False)
        self.assertEqual(thread.name, "studio-memory-worker")
        worker.start()
        self.assertIs(worker.thread, thread)
        self.assertEqual(sum(1 for item in __import__("threading").enumerate()
                             if item.name == "studio-memory-worker" and item.is_alive()), 1)
        time.sleep(0.05)
        started = time.monotonic()
        worker.close()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(thread.is_alive())
        worker.close()
        worker.start()
        self.assertIs(worker.thread, thread)
        self.assertFalse(thread.is_alive())


    def test_periodic_reconcile_is_bounded_catches_late_turn_and_writes_no_empty_cursor(self):
        self.configure_memory()
        calls = []
        real_reconcile = memory_worker.memory_drafts.reconcile
        seen = []
        reconciled = []

        def spy(*args, **kwargs):
            seen.append(dict(kwargs))
            result = real_reconcile(*args, **kwargs)
            reconciled.append(dict(result))
            return result

        worker = self.make_worker(calls, idle_s=0.01, reconcile_interval_s=0.08, reconcile_limit=5)
        with patch.object(memory_worker.memory_drafts, "reconcile", side_effect=spy):
            worker.start()
            self.assertTrue(self.wait_for(lambda: worker.cycles >= 3, timeout=2.0))
            with worklog.open_work(self.f.path) as log:
                self.assertEqual(log.execute("SELECT count(*) FROM memory_reconcile_cursor").fetchone()[0], 0)
            late = self.seed_unhooked()
            self.assertTrue(self.wait_for(lambda: len(memory_drafts.list_drafts(self.world, self.account, self.room)) == 1, timeout=3.0))
            worker.close()
        self.assertGreaterEqual(len(seen), 2)
        self.assertLessEqual(len(seen), 10)
        self.assertGreater(worker.cycles, len(seen))
        self.assertTrue(all(row.get("limit") == 5 for row in seen), seen)
        self.assertEqual([request.purpose for request in calls], ["screen", "curator"])
        self.assertEqual(worker.last_reconcile.get("status"), "ok")
        self.assertTrue(any(row.get("scanned") == 1 and row.get("recorded") == 1 and row.get("queued") == 1
                            for row in reconciled), reconciled)
        with worklog.open_work(self.f.path) as log:
            self.assertEqual(log.execute("SELECT count(*) FROM memory_reconcile_cursor").fetchone()[0], 0)
        self.assertEqual(memory_drafts.get_job(self.f.path, late["event_id"])["status"], "completed")

    def test_periodic_reconcile_does_not_block_queued_consumption(self):
        self.configure_memory()
        self.enqueue()
        self.enqueue()
        calls = []
        worker = self.make_worker(calls, idle_s=0.01, reconcile_interval_s=0.01, reconcile_limit=1)
        worker.start()
        self.assertTrue(self.wait_for(lambda: len(memory_drafts.list_drafts(self.world, self.account, self.room)) == 2, timeout=4.0))
        worker.close()
        self.assertEqual([request.purpose for request in calls], ["screen", "curator", "screen", "curator"])
        self.assertEqual(worker.processed, 2)

class WorkerStopAndFailureTests(Base):
    def test_close_during_failed_candidate_blocks_backup_and_next_job(self):
        self.configure_memory(judge=[
            {"provider": "svc-a", "model": "j0", "timeout_ms": 20000},
            {"provider": "svc-a", "model": "j1", "timeout_ms": 20000},
        ])
        first = self.enqueue()
        second = self.enqueue()
        holder = {}
        calls = []

        def handler(request):
            holder["worker"].close()
            raise ProviderUnavailable("UPSTREAM_SECRET_SENTINEL")

        worker = self.make_worker(calls, handler=handler)
        holder["worker"] = worker
        worker.start()
        self.assertTrue(self.wait_for(lambda: worker.thread is not None and not worker.thread.is_alive()))
        worker.close()
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0].purpose, calls[0].spec.model_id), ("screen", "j0"))
        self.assertEqual(memory_drafts.list_drafts(self.world, self.account, self.room), [])
        jobs = {job["event_id"]: job for job in memory_drafts.list_jobs(self.world, self.account, self.room)}
        self.assertEqual((jobs[first["event_id"]]["status"], jobs[first["event_id"]]["reason"]),
                         ("failed", "judge_failed"))
        self.assertEqual(jobs[second["event_id"]]["status"], "queued")

    def test_close_during_judge_response_blocks_draft_model_call(self):
        self.configure_memory()
        first = self.enqueue()
        second = self.enqueue()
        holder = {}
        calls = []

        def handler(request):
            if request.purpose == "screen":
                holder["worker"].close()
                payload = json.loads(request.messages[-1]["content"])
                return model_result(judge_json(payload["messages"][-1]["ref"]))
            raise AssertionError("draft model call must be blocked after stop")

        worker = self.make_worker(calls, handler=handler)
        holder["worker"] = worker
        worker.start()
        self.assertTrue(self.wait_for(lambda: worker.thread is not None and not worker.thread.is_alive()))
        worker.close()
        self.assertEqual([request.purpose for request in calls], ["screen"])
        self.assertEqual(memory_drafts.list_drafts(self.world, self.account, self.room), [])
        jobs = {job["event_id"]: job for job in memory_drafts.list_jobs(self.world, self.account, self.room)}
        self.assertEqual((jobs[first["event_id"]]["status"], jobs[first["event_id"]]["reason"]),
                         ("failed", "draft_failed"))
        self.assertEqual(jobs[second["event_id"]]["status"], "queued")

    def test_cycle_exception_records_fixed_reason_backs_off_and_logs_no_secret(self):
        secret = "SYNTHETIC_SECRET_WORKER_CYCLE /tmp/private/key"
        count = {"calls": 0}

        def boom(*args, **kwargs):
            count["calls"] += 1
            raise RuntimeError(secret)

        with patch.object(memory_worker.memory_drafts, "process_pending", side_effect=boom):
            worker = self.make_worker([], error_backoff_s=0.08, idle_s=0.01)
            worker.start()
            self.assertTrue(self.wait_for(lambda: worker.warning == "memory_worker_cycle_failed", timeout=2.0))
            first = count["calls"]
            time.sleep(0.20)
            later = count["calls"]
            worker.close()
        self.assertGreaterEqual(first, 1)
        self.assertLessEqual(later - first, 5)
        self.assertEqual(worker.warning, "memory_worker_cycle_failed")
        self.assertNotIn(secret, worker.warning)
        log_rows = self.log.read(limit=200)["items"]
        blob = json.dumps(log_rows, ensure_ascii=False)
        self.assertNotIn(secret, blob)
        self.assertTrue(any("稍后重试" in str(row.get("message", "")) for row in log_rows))

    def test_reconcile_exception_records_fixed_reason_and_error_wait_is_interruptible(self):
        secret = "SYNTHETIC_SECRET_RECONCILE /tmp/private/key"
        count = {"calls": 0}

        def boom(*args, **kwargs):
            count["calls"] += 1
            raise RuntimeError(secret)

        with patch.object(memory_worker.memory_drafts, "reconcile", side_effect=boom):
            worker = self.make_worker([], error_backoff_s=5.0, idle_s=0.01)
            worker.start()
            self.assertTrue(self.wait_for(lambda: worker.warning == "memory_worker_reconcile_failed", timeout=2.0))
            self.assertEqual(count["calls"], 1)
            started = time.monotonic()
            worker.close()
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(worker.warning, "memory_worker_reconcile_failed")
        blob = json.dumps(self.log.read(limit=200)["items"], ensure_ascii=False)
        self.assertNotIn(secret, blob)

    def test_unconfigured_memory_creates_no_work_db_and_calls_no_model(self):
        work_path = self.f.work()
        self.assertFalse(work_path.exists())
        before = self.f.path.read_bytes()
        calls = []
        factories = {"count": 0}

        def factory():
            factories["count"] += 1
            return DummyClient(standard_handler, calls)

        worker = MemoryWorker(self.cfg, self.log, client_factory=factory, now=lambda: self.t0,
                              idle_s=0.02, error_backoff_s=0.05, lease_ms=5000, deadline_ms=3000,
                              reconcile_limit=5)
        worker.start()
        self.assertTrue(self.wait_for(lambda: worker.cycles >= 3, timeout=2.0))
        worker.close()
        self.assertFalse(work_path.exists())
        self.assertEqual(factories["count"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(worker.warning, "")
        self.assertEqual(self.f.path.read_bytes(), before)


    def test_failed_job_result_records_fixed_reason_and_backs_off_without_event_details(self):
        count = {"calls": 0}

        def failed(*args, **kwargs):
            count["calls"] += 1
            return {"processed": 1, "results": [{"event_id": "mse_PRIVATE_EVENT", "status": "failed",
                                                     "reason": "judge_failed"}], "status": "ok", "remaining": 0}

        with patch.object(memory_worker.memory_drafts, "process_pending", side_effect=failed):
            worker = self.make_worker([], error_backoff_s=0.08, idle_s=0.01)
            worker.start()
            self.assertTrue(self.wait_for(lambda: worker.warning == "memory_worker_job_failed", timeout=2.0))
            first = count["calls"]
            time.sleep(0.20)
            later = count["calls"]
            worker.close()
        self.assertGreaterEqual(first, 1)
        self.assertLessEqual(later - first, 5)
        self.assertEqual(worker.warning, "memory_worker_job_failed")
        blob = json.dumps(self.log.read(limit=200)["items"], ensure_ascii=False)
        self.assertNotIn("mse_PRIVATE_EVENT", blob)
        self.assertNotIn("judge_failed", blob)
        self.assertTrue(any("稍后重试" in str(row.get("message", "")) for row in self.log.read(limit=200)["items"]))

    def test_thread_start_failure_is_fixed_and_close_remains_safe(self):
        class BrokenThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("PRIVATE_START_DETAIL /tmp/private")

        worker = self.make_worker([])
        with patch.object(memory_worker, "Thread", BrokenThread):
            with self.assertRaises(RuntimeError):
                worker.start()
        self.assertIsNone(worker.thread)
        self.assertEqual(worker.warning, "memory_worker_start_failed")
        self.assertNotIn("PRIVATE_START_DETAIL", worker.warning)
        worker.close()
        self.assertTrue(worker.closed)
        worker.close()
        worker.start()
        self.assertIsNone(worker.thread)

if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
