"""R6 记忆工作稿人工单项送审：可靠确认到待审提案、稳定 run、幂等回执与既有人工审批。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]

from wxbot_studio.admin import data_memory_review
from wxbot_studio.admin.data_memory_review import (
    MemoryReviewError,
    draft_submissions,
    preview,
    submit,
    submission_status,
)
from wxbot_studio.curator import drafts as curator_drafts
from wxbot_studio.curator import trials as curator_trials
from wxbot_studio.ontology import approval, draft_policy, repo
from wxbot_studio.runtime import memory_drafts
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-14T00:00:00Z"
SRC1_UID = "memsub-src1-0001"
SRC2_UID = "memsub-src2-0001"
TRIGGER_UID = "memsub-trigger-0001"
SRC1_CONTENT = "小林每周三负责整理群精华，资料放到群公告里。"
SRC2_CONTENT = "群公告写明：小林每周三负责整理群精华，资料放群公告。"
TRIGGER_CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"


class SubmitWorld:
    """临时 world.db / index.db / 私有工作库；可靠确认后生成真实 pending 记忆稿。"""

    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-submit-")
        case.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.world_path = self.tmp / "world.db"
        self.index_path = self.tmp / "index.db"
        self.world = db.connect(self.world_path)
        self.index = db.connect(self.index_path)
        case.addCleanup(self.world.close)
        case.addCleanup(self.index.close)
        schema_world.init(self.world)
        schema_index.init(self.index)
        schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("account", "acct-memsub", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-memsub", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "memsub@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "memsub@chatroom", "记忆送审群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-memsub", "stream-memsub", NOW))
        self._message(SRC1_UID, "wxid_alice", "小A", SRC1_CONTENT, NOW - 1000)
        self._message(SRC2_UID, "wxid_bob", "小B", SRC2_CONTENT, NOW - 800)
        self._message(TRIGGER_UID, "wxid_alice", "小A", TRIGGER_CONTENT, NOW)
        for uid, content, ts_ms in ((SRC1_UID, SRC1_CONTENT, NOW - 1000),
                                    (SRC2_UID, SRC2_CONTENT, NOW - 800),
                                    (TRIGGER_UID, TRIGGER_CONTENT, NOW)):
            indexer.upsert_message_doc(self.index, msg_uid=uid, group_scope_id=self.room,
                                       ts_ms=ts_ms, content=content)
        memory_drafts.configure(self.world, self.account, self.room, enabled=True, now=NOW - 5000)
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,1,'confirmed','',?,1,?,?)""",
            (self.account, self.room, TRIGGER_UID, "trace-memsub", NOW, NOW + 1))
        self.turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + TRIGGER_UID])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (self.turn_id, digest, "dk-memsub", NOW + 1))
        queued = memory_drafts.on_delivery_confirmed(self.world, self.turn_id, now=NOW + 2)
        assert queued["status"] == "queued", queued
        self.event_id = queued["event"]["event_id"]
        self.draft_id = None

    def _message(self, uid, sender, name, content, ts_ms):
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, sender, name, "text", content, ts_ms, TS))

    def item(self, *, term="小林整理群精华", meaning="每周三负责整理群精华",
             evidence=SRC1_UID, positives=None, negatives=None,
             reason="群内有明确约定，日后可复用。"):
        return {
            "action": "create_object", "kind": "meme", "target": None,
            "fields": {"term": term, "meaning": meaning},
            "evidence": [evidence], "reason": reason,
            "positives": list(positives or [term, meaning]),
            "negatives": list(negatives or ["火星天气怎么样"]),
        }

    def make_draft(self, items=None):
        specs = items or [self.item()]
        calls = []

        def fake(request):
            calls.append(request["stage"])
            if request["stage"] == "judge":
                text = json.dumps({
                    "useful": True, "skip_reason": "",
                    "candidates": [{"claim": "小林每周三负责整理群精华",
                                    "evidence": [SRC1_UID], "quote": QUOTE}],
                }, ensure_ascii=False)
            else:
                text = json.dumps({"items": specs}, ensure_ascii=False)
            return {"text": text}

        result = memory_drafts.process_pending(self.world_path, fake, now=NOW + 100,
                                               limit=1, deadline_ms=5000)
        assert result["results"][0]["status"] == "completed", result
        assert calls == ["judge", "draft"], calls
        self.draft_id = result["results"][0]["draft_id"]
        return self.draft_id

    def snapshot(self):
        world = {table: self.world.execute("SELECT count(*) FROM " + table).fetchone()[0]
                 for table in ("objects", "object_sources", "proposals", "proposal_evidence",
                               "curator_runs", "audit_logs", "outbox_events", "messages", "runtime_turns")}
        with worklog.open_work(self.world_path) as log:
            work = {table: log.execute("SELECT count(*) FROM " + table).fetchone()[0]
                    for table in ("memory_drafts", "memory_jobs", "memory_events", "memory_audit", "memory_settings")}
            row = log.execute("SELECT content_json,status,revision,updated_ms FROM memory_drafts WHERE id=?",
                              (self.draft_id,)).fetchone()
        index = {table: self.index.execute("SELECT count(*) FROM " + table).fetchone()[0]
                 for table in ("chunks", "fts_chunks", "fts_messages")}
        return {"world": world, "work": work, "index": index,
                "draft_row": (row["content_json"], row["status"], row["revision"], row["updated_ms"]),
                "world_changes": self.world.total_changes, "index_changes": self.index.total_changes}

    def proposal(self, pid):
        row = self.world.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
        result = dict(row) if row else None
        if result:
            result["payload"] = json.loads(result["payload_json"])
            result["diff"] = json.loads(result["diff_json"])
        return result

    def run(self, run_id):
        row = self.world.execute("SELECT * FROM curator_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        for name, key in (("time_range", "time_range_json"), ("model_info", "model_info_json"),
                          ("steps", "steps_json"), ("usage", "usage_json")):
            result[name] = json.loads(result.pop(key))
        return result


class Base(unittest.TestCase):
    def setUp(self):
        self.f = SubmitWorld(self)
        self.draft_id = None

    def ready(self, items=None):
        self.draft_id = self.f.make_draft(items)
        return self.draft_id

    def preview(self, item_index=0):
        with closing(db.connect(self.f.world_path, readonly=True)) as world, \
                closing(db.connect(self.f.index_path, readonly=True)) as index:
            return preview(world, index, self.f.account, self.f.room, self.f.draft_id, item_index)

    def submit(self, token, *, item_index=0, confirm=True, **kwargs):
        with closing(db.connect(self.f.index_path, readonly=True)) as index:
            return submit(self.f.world, index, self.f.account, self.f.room, self.f.draft_id,
                          item_index, token, confirm=confirm, **kwargs)

    def status(self, item_index=0):
        return submission_status(self.f.world, self.f.account, self.f.room,
                                 self.f.draft_id, item_index)

    def assert_review_error(self, code, call):
        with self.assertRaises(MemoryReviewError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def worker_submit(self, token, item_index=0):
        try:
            with closing(db.connect(self.f.world_path)) as world, \
                    closing(db.connect(self.f.index_path, readonly=True)) as index:
                result = submit(world, index, self.f.account, self.f.room, self.f.draft_id,
                                item_index, token, confirm=True)
            return "ok", result
        except Exception as exc:
            return "error", exc


class SubmitTests(Base):
    def test_confirm_bad_tokens_and_client_overrides_are_rejected_without_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        before = self.f.snapshot()
        for bad in (False, None, 1, "true"):
            with self.subTest(confirm=bad):
                self.assert_review_error("confirm_required", lambda bad=bad: self.submit(token, confirm=bad))
        self.assert_review_error("preview_token_invalid", lambda: self.submit(""))
        self.assert_review_error("preview_token_invalid", lambda: self.submit("预览令牌"))
        self.assert_review_error("preview_token_invalid", lambda: self.submit(token + "é"))
        self.assert_review_error("item_index_invalid", lambda: self.submit(token, item_index=9))
        self.assert_review_error("item_index_invalid", lambda: self.submit(token, item_index=True))
        for kwargs in ({"item": {"action": "create_object"}},
                       {"draft": {"items": []}}, {"account_scope_id": 1}, {"group_scope_id": 1},
                       {"fields": {"term": "篡改"}}, {"confirm": True}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TypeError):
                    if "confirm" in kwargs:
                        with closing(db.connect(self.f.index_path, readonly=True)) as index:
                            submit(self.f.world, index, self.f.account, self.f.room, self.f.draft_id, 0,
                                   token, **kwargs, confirm=True)
                    else:
                        self.submit(token, **kwargs)
        self.assertEqual(self.f.snapshot(), before)
        self.assertFalse(self.f.world.execute("SELECT 1 FROM proposals").fetchone())
        self.assertFalse(self.f.world.execute("SELECT 1 FROM curator_runs").fetchone())

    def test_submit_creates_only_pending_proposal_and_manual_run_then_world_approval_applies(self):
        self.ready()
        token = self.preview()["preview_token"]
        before = self.f.snapshot()
        seen = []
        real_compare = curator_trials.compare

        def watched(*args, **kwargs):
            seen.append(self.f.world.in_transaction)
            return real_compare(*args, **kwargs)

        with patch.object(curator_trials, "compare", side_effect=watched):
            result = self.submit(token)
        self.assertEqual(seen, [False])
        pid = result["proposal_id"]
        run_id = result["run_id"]
        self.assertEqual(result["status"], "ok")
        self.assertIs(result["created"], True)
        self.assertIs(result["duplicate"], False)
        self.assertEqual(result["review_status"], "pending")
        self.assertIsInstance(pid, int)
        self.assertTrue(run_id and isinstance(run_id, str))
        self.assertEqual(result["scope"], {"account": self.f.account, "room": self.f.room})
        self.assertEqual(result["draft"]["id"], self.f.draft_id)
        self.assertEqual(result["draft"]["revision"], 1)
        self.assertEqual(result["item"], {"index": 0, "total": 1})
        after = self.f.snapshot()
        for table in ("objects", "object_sources", "audit_logs", "outbox_events", "messages", "runtime_turns"):
            self.assertEqual(after["world"][table], before["world"][table], table)
        self.assertEqual(after["world"]["proposals"], before["world"]["proposals"] + 1)
        self.assertEqual(after["world"]["proposal_evidence"], before["world"]["proposal_evidence"] + 1)
        self.assertEqual(after["world"]["curator_runs"], before["world"]["curator_runs"] + 1)
        self.assertEqual(after["work"], before["work"])
        self.assertEqual(after["draft_row"], before["draft_row"])
        self.assertEqual(after["index"], before["index"])
        proposal = self.f.proposal(pid)
        self.assertEqual(proposal["run_id"], run_id)
        self.assertEqual(proposal["action_type"], "create_object")
        self.assertIsNone(proposal["target_object_id"])
        self.assertIsNone(proposal["base_version"])
        self.assertEqual(proposal["review_status"], "pending")
        self.assertTrue(proposal["idempotency_key"].startswith(draft_policy.PREFIX))
        self.assertEqual(proposal["payload"]["fields"],
                         {"term": "小林整理群精华", "meaning": "每周三负责整理群精华"})
        evidence = [r[0] for r in self.f.world.execute(
            "SELECT msg_uid FROM proposal_evidence WHERE proposal_id=? ORDER BY source_order", (pid,))]
        self.assertEqual(evidence, [SRC1_UID])
        diff = proposal["diff"]
        self.assertIn(draft_policy.MARKER, diff)
        self.assertEqual(diff["queries"]["positives"], ["小林整理群精华", "每周三负责整理群精华"])
        self.assertIn(diff["trial"]["status"], ("ok", "warning"))
        self.assertEqual(len(diff["trial"]["cases"]), 3)
        self.assertEqual(diff["trial"]["before_ms"], NOW + 1)
        meta = diff["memory_review_submission"]
        self.assertEqual(meta["run_id"], run_id)
        self.assertEqual(meta["draft"]["id"], self.f.draft_id)
        self.assertEqual(meta["draft"]["revision"], 1)
        self.assertEqual(meta["item"]["index"], 0)
        self.assertEqual(meta["proposal"]["id"], pid)
        run = self.f.run(run_id)
        self.assertEqual((run["trigger"], run["status"], run["scope_id"]), ("manual", "completed", self.f.room))
        self.assertIn(self.f.draft_id, run["task_description"])
        self.assertIn(str(pid), run["summary"])
        self.assertEqual(len(run["steps"]), 1)
        self.assertTrue(run["steps"][0]["ok"])
        self.assertEqual((run["usage"]["total_tokens"], run["usage"]["calls"]), (0, 0))
        self.assertEqual(run["time_range"]["end_ts_ms"], NOW + 1)
        self.assertLessEqual(run["time_range"]["start_ts_ms"], run["time_range"]["end_ts_ms"])
        self.assertEqual(self.status(0)["review_status"], "pending")

        approved = approval.approve(self.f.world, pid, allowed_scope_ids=[self.f.room])
        self.assertTrue(approved.ok, approved)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM objects").fetchone()[0], 1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM audit_logs").fetchone()[0], 1)
        self.assertEqual(self.f.snapshot()["draft_row"], before["draft_row"])
        status = self.status(0)
        self.assertIs(status["bound"], True)
        self.assertEqual(status["proposal_id"], pid)
        self.assertEqual(status["review_status"], "approved")
        self.assertIs(status["approved"], True)
        self.assertTrue(status["reviewed_at"])
        self.assertEqual(status["run_id"], run_id)
        self.assertEqual(status["draft_status"], "pending_review")
        self.assertEqual(status["draft_content_status"], "pending_review")
        summary = draft_submissions(self.f.world, self.f.account, self.f.room, self.f.draft_id)
        self.assertEqual(summary["draft"]["status"], "pending_review")
        self.assertEqual(summary["items"][0]["review_status"], "approved")
        self.assertEqual(summary["approved_count"], 1)

        after_approval = self.f.snapshot()
        with patch.object(curator_trials, "compare", side_effect=AssertionError("approved retry must not trial")):
            again = self.submit(token)
        self.assertEqual(again["proposal_id"], pid)
        self.assertEqual(again["review_status"], "approved")
        self.assertIs(again["created"], False)
        self.assertIs(again["duplicate"], True)
        self.assertEqual(again["run_id"], run_id)
        self.assertEqual(self.f.snapshot(), after_approval)

    def test_response_loss_retry_reuses_exact_binding_without_trial_or_extra_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        first = self.submit(token)
        before = self.f.snapshot()
        with patch.object(curator_trials, "compare", side_effect=AssertionError("replay must not trial")):
            again = self.submit(token)
        self.assertEqual(again["proposal_id"], first["proposal_id"])
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertEqual(again["review_status"], "pending")
        self.assertIs(again["created"], False)
        self.assertIs(again["duplicate"], True)
        self.assertEqual(self.f.snapshot(), before)
        wrong = "mrv1:" + "0" * 64
        self.assertNotEqual(wrong, token)
        self.assert_review_error("preview_stale", lambda: self.submit(wrong))
        self.assertEqual(self.f.snapshot(), before)

    def test_concurrent_same_item_token_across_two_connections_reuses_one_proposal(self):
        self.ready()
        token = self.preview()["preview_token"]
        barrier = threading.Barrier(2)
        real_recheck = data_memory_review.recheck

        def both_passed_lookup(*args, **kwargs):
            barrier.wait(timeout=10)
            return real_recheck(*args, **kwargs)

        observed = []
        real_compare = curator_trials.compare

        def watch_compare(*args, **kwargs):
            observed.append(bool(args[0].in_transaction))
            return real_compare(*args, **kwargs)

        with patch.object(data_memory_review, "recheck", side_effect=both_passed_lookup), \
                patch.object(curator_trials, "compare", side_effect=watch_compare):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(self.worker_submit, token) for _ in range(2)]
                outcomes = [future.result(timeout=25) for future in futures]
        self.assertTrue(all(item[0] == "ok" for item in outcomes), outcomes)
        results = [item[1] for item in outcomes]
        pids = {item["proposal_id"] for item in results}
        runs = {item["run_id"] for item in results}
        self.assertEqual(len(pids), 1)
        self.assertEqual(len(runs), 1)
        self.assertEqual(sorted(item["created"] for item in results), [False, True])
        self.assertEqual(sorted(item["duplicate"] for item in results), [False, True])
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 1)
        pid, = pids
        self.assertEqual(self.f.proposal(pid)["run_id"], next(iter(runs)))
        self.assertEqual(self.status(0)["proposal_id"], pid)
        self.assertEqual(self.status(0)["draft_status"], "pending_review")
        self.assertTrue(observed)
        self.assertFalse(any(observed))

    def test_concurrent_commit_before_recheck_prepare_recovers_exact_existing(self):
        self.ready()
        token = self.preview()["preview_token"]
        entered = threading.Event()
        allow = threading.Event()
        gate_first = [True]
        real_recheck = data_memory_review.recheck

        def gated_recheck(*args, **kwargs):
            if gate_first[0]:
                gate_first[0] = False
                entered.set()
                self.assertTrue(allow.wait(timeout=10))
            return real_recheck(*args, **kwargs)

        observed = []
        real_compare = curator_trials.compare

        def watch_compare(*args, **kwargs):
            observed.append(bool(args[0].in_transaction))
            return real_compare(*args, **kwargs)

        with patch.object(data_memory_review, "recheck", side_effect=gated_recheck), \
                patch.object(curator_trials, "compare", side_effect=watch_compare):
            with ThreadPoolExecutor(max_workers=1) as pool:
                lagging = pool.submit(self.worker_submit, token)
                self.assertTrue(entered.wait(timeout=10))
                leading = self.submit(token)
                allow.set()
                other = lagging.result(timeout=25)
        self.assertEqual(other[0], "ok", other)
        second = other[1]
        self.assertEqual(second["proposal_id"], leading["proposal_id"])
        self.assertEqual(second["run_id"], leading["run_id"])
        self.assertIs(leading["created"], True)
        self.assertIs(second["created"], False)
        self.assertIs(second["duplicate"], True)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 1)
        self.assertEqual(self.f.proposal(leading["proposal_id"])["run_id"], leading["run_id"])
        self.assertTrue(observed)
        self.assertFalse(any(observed))

    def test_multi_item_draft_tracks_world_status_per_item_without_marking_draft_approved(self):
        second = self.f.item(term="周三资料群公告", meaning="资料放群公告", evidence=SRC2_UID,
                             positives=["周三资料群公告", "资料放群公告"],
                             reason="资料固定存放位置，日后可复用。")
        self.ready([self.f.item(), second])
        token0 = self.preview(0)["preview_token"]
        token1 = self.preview(1)["preview_token"]
        self.assertNotEqual(token0, token1)
        first = self.submit(token0, item_index=0)
        p0 = first["proposal_id"]
        self.assertEqual(self.status(0)["review_status"], "pending")
        unsubmitted = self.status(1)
        self.assertIs(unsubmitted["bound"], False)
        self.assertIsNone(unsubmitted["proposal_id"])
        self.assertNotEqual(unsubmitted["run_id"], first["run_id"])
        snapshot = draft_submissions(self.f.world, self.f.account, self.f.room, self.f.draft_id)
        self.assertEqual(len(snapshot["items"]), 2)
        self.assertEqual(snapshot["items"][0]["review_status"], "pending")
        self.assertIs(snapshot["items"][1]["bound"], False)
        self.assertEqual(snapshot["approved_count"], 0)
        self.assertEqual(snapshot["draft"]["status"], "pending_review")

        self.assertTrue(approval.approve(self.f.world, p0, allowed_scope_ids=[self.f.room]).ok)
        self.assertEqual(self.status(0)["review_status"], "approved")
        self.assertIs(self.status(1)["bound"], False)
        snapshot = draft_submissions(self.f.world, self.f.account, self.f.room, self.f.draft_id)
        self.assertEqual(snapshot["approved_count"], 1)
        self.assertEqual(snapshot["draft"]["status"], "pending_review")
        self.assertEqual(snapshot["draft"]["content_status"], "pending_review")
        work_draft_row = self.f.snapshot()["draft_row"]

        before = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token0, item_index=1))
        self.assertEqual(self.f.snapshot(), before)

        second_result = self.submit(token1, item_index=1)
        p1 = second_result["proposal_id"]
        self.assertNotEqual(p1, p0)
        self.assertNotEqual(second_result["run_id"], first["run_id"])
        self.assertEqual(second_result["review_status"], "pending")
        self.assertEqual(self.status(0)["review_status"], "approved")
        self.assertEqual(self.status(1)["review_status"], "pending")
        self.assertTrue(approval.approve(self.f.world, p1, allowed_scope_ids=[self.f.room]).ok)
        snapshot = draft_submissions(self.f.world, self.f.account, self.f.room, self.f.draft_id)
        self.assertEqual([item["review_status"] for item in snapshot["items"]], ["approved", "approved"])
        self.assertEqual(snapshot["approved_count"], 2)
        self.assertEqual(snapshot["draft"]["status"], "pending_review")
        self.assertEqual(self.f.snapshot()["draft_row"], work_draft_row)
        before = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token0, item_index=1))
        self.assertEqual(self.f.snapshot(), before)

    def test_same_content_different_evidence_never_associates_other_proposal_or_run(self):
        self.ready([
            self.f.item(evidence=SRC1_UID),
            self.f.item(evidence=SRC2_UID),
        ])
        token0 = self.preview(0)["preview_token"]
        token1 = self.preview(1)["preview_token"]
        first = self.submit(token0, item_index=0)
        p0, run0 = first["proposal_id"], first["run_id"]
        other = self.status(1)
        self.assertIs(other["bound"], False)
        self.assertIsNone(other["proposal_id"])
        self.assertNotEqual(other["run_id"], run0)
        self.assertEqual(self.status(0)["proposal_id"], p0)
        before = self.f.snapshot()
        error = self.assert_review_error("proposal_conflict", lambda: self.submit(token1, item_index=1))
        self.assertIn("证据", str(error))
        self.assertIn("提案", str(error))
        self.assertEqual(self.f.snapshot(), before)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 1)
        self.assertIsNone(self.status(1)["proposal_id"])
        self.assertEqual(self.f.proposal(p0)["run_id"], run0)

    def test_bad_or_revoked_scope_rejects_submit_and_status_without_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        before = self.f.snapshot()
        with closing(db.connect(self.f.index_path, readonly=True)) as index:
            for account, room in ((999999, self.f.room), (self.f.account, 999999)):
                with self.assertRaises(MemoryReviewError) as caught:
                    submit(self.f.world, index, account, room, self.f.draft_id, 0, token, confirm=True)
                self.assertEqual(caught.exception.code, "scope_denied")
        self.assertEqual(self.f.snapshot(), before)
        self.f.world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                             (self.f.account, self.f.room))
        revoked = self.f.snapshot()
        self.assert_review_error("scope_denied", lambda: self.submit(token))
        self.assert_review_error("scope_denied", lambda: self.status(0))
        self.assertEqual(self.f.snapshot(), revoked)

    def test_changed_source_after_preview_is_rejected_without_submission_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        before = self.f.snapshot()
        self.f.world.execute("UPDATE messages SET content=? WHERE msg_uid=?", ("被改写后的原话。", SRC1_UID))
        self.assert_review_error("source_digest_changed", lambda: self.submit(token))
        after = self.f.snapshot()
        for table in ("objects", "proposals", "proposal_evidence", "curator_runs", "audit_logs"):
            self.assertEqual(after["world"][table], before["world"][table], table)
        self.assertEqual(after["work"], before["work"])
        self.assertEqual(after["draft_row"], before["draft_row"])
        self.assertEqual(after["index"], before["index"])

    def test_server_draft_edit_or_revision_bump_rejects_old_preview_without_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        with worklog.open_work(self.f.world_path, write=True) as log:
            row = log.execute("SELECT content_json FROM memory_drafts WHERE id=?", (self.f.draft_id,)).fetchone()
            content = json.loads(row["content_json"])
            content["items"][0]["reason"] = "服务端工作稿被并发改过的理由"
            log.execute("UPDATE memory_drafts SET content_json=? WHERE id=?",
                        (json.dumps(content, ensure_ascii=False), self.f.draft_id))
        edited = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token))
        self.assertEqual(self.f.snapshot(), edited)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 0)
        with worklog.open_work(self.f.world_path, write=True) as log:
            log.execute("UPDATE memory_drafts SET revision=2 WHERE id=?", (self.f.draft_id,))
        bumped = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token))
        self.assertEqual(self.f.snapshot(), bumped)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 0)

    def test_target_version_change_after_preview_rejected_without_writes(self):
        target = repo.create_object(self.f.world, "meme", self.f.room,
                                    {"term": "群精华整理", "meaning": "旧说明"})
        indexer.write_object_chunks(self.f.index, object_id=target, scope_id=self.f.room,
                                    header="群精华整理", body="旧说明")
        item = {
            "action": "update_object", "kind": "meme", "target": target,
            "fields": {"meaning": "每周三由小林整理群精华"},
            "evidence": [SRC1_UID], "reason": "补充明确固定安排，便于日后复用。",
            "positives": ["群精华整理", "每周三由小林整理群精华"],
            "negatives": ["火星天气怎么样"],
        }
        self.ready([item])
        token = self.preview()["preview_token"]
        self.assertEqual(repo.update_object(self.f.world, target, 1, {"meaning": "被人改过的说明"}), 2)
        before = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token))
        after = self.f.snapshot()
        for table in ("objects", "proposals", "proposal_evidence", "curator_runs", "audit_logs"):
            self.assertEqual(after["world"][table], before["world"][table], table)
        self.assertEqual(after["work"], before["work"])
        self.assertEqual(after["draft_row"], before["draft_row"])

    def test_submit_refuses_existing_write_transaction_before_trial_or_writes(self):
        self.ready()
        token = self.preview()["preview_token"]
        before = self.f.snapshot()
        with repo.transaction(self.f.world):
            self.assertTrue(self.f.world.in_transaction)
            with patch.object(curator_trials, "compare", side_effect=AssertionError("no trial under lock")):
                self.assert_review_error("transaction_active", lambda: self.submit(token))
        self.assertEqual(self.f.snapshot(), before)

    def test_write_transaction_blocks_concurrent_supersede_and_commits_pending_proposal(self):
        self.ready()
        token = self.preview()["preview_token"]
        real_submit = curator_drafts.submit
        observed = {}

        def concurrent_supersede(world, scope, draft, *, run_id):
            with closing(db.connect(worklog.location(self.f.world_path))) as other:
                other.execute("PRAGMA busy_timeout=0")
                try:
                    other.execute("UPDATE memory_drafts SET status='superseded', reason='并发覆盖', updated_ms=? WHERE id=?",
                                  (NOW + 500, self.f.draft_id))
                    other.commit()
                except sqlite3.OperationalError:
                    observed["blocked"] = True
                else:
                    observed["blocked"] = False
            return real_submit(world, scope, draft, run_id=run_id)

        with patch.object(curator_drafts, "submit", side_effect=concurrent_supersede):
            result = self.submit(token)
        self.assertIs(observed.get("blocked"), True)
        self.assertEqual(result["review_status"], "pending")
        status = self.status(0)
        self.assertEqual(status["draft_status"], "pending_review")
        self.assertEqual(status["draft_content_status"], "pending_review")
        self.assertEqual(status["proposal_id"], result["proposal_id"])

    def test_world_approval_conflict_and_replay_reflect_world_status_not_draft(self):
        target = repo.create_object(self.f.world, "meme", self.f.room,
                                    {"term": "群精华整理", "meaning": "旧说明"})
        indexer.write_object_chunks(self.f.index, object_id=target, scope_id=self.f.room,
                                    header="群精华整理", body="旧说明")
        item = {
            "action": "update_object", "kind": "meme", "target": target,
            "fields": {"meaning": "每周三由小林整理群精华"},
            "evidence": [SRC1_UID], "reason": "补充明确固定安排，便于日后复用。",
            "positives": ["群精华整理", "每周三由小林整理群精华"],
            "negatives": ["火星天气怎么样"],
        }
        self.ready([item])
        token = self.preview()["preview_token"]
        draft_row = self.f.snapshot()["draft_row"]
        first = self.submit(token)
        pid = first["proposal_id"]
        self.assertEqual(repo.update_object(self.f.world, target, 1, {"meaning": "后来有人改过的说明"}), 2)
        outcome = approval.approve(self.f.world, pid, allowed_scope_ids=[self.f.room])
        self.assertEqual(outcome.outcome, "conflict")
        self.assertFalse(outcome.ok)
        self.assertEqual(self.f.proposal(pid)["review_status"], "conflict")
        status = self.status(0)
        self.assertIs(status["bound"], True)
        self.assertEqual((status["proposal_id"], status["review_status"]), (pid, "conflict"))
        self.assertIs(status["approved"], False)
        self.assertEqual(status["draft_status"], "pending_review")
        self.assertEqual(self.f.snapshot()["draft_row"], draft_row)
        before = self.f.snapshot()
        with patch.object(curator_trials, "compare", side_effect=AssertionError("replay must not trial")):
            again = self.submit(token)
        self.assertEqual((again["proposal_id"], again["review_status"]), (pid, "conflict"))
        self.assertIs(again["created"], False)
        self.assertIs(again["duplicate"], True)
        self.assertEqual(self.f.snapshot(), before)

    def test_world_rejection_is_reported_without_marking_work_draft_or_creating_new_proposal(self):
        self.ready()
        token = self.preview()["preview_token"]
        draft_row = self.f.snapshot()["draft_row"]
        first = self.submit(token)
        pid = first["proposal_id"]
        rejection = approval.reject(self.f.world, pid, note="暂不收录")
        self.assertEqual(rejection.outcome, "rejected")
        status = self.status(0)
        self.assertEqual((status["proposal_id"], status["review_status"]), (pid, "rejected"))
        self.assertIs(status["approved"], False)
        self.assertEqual(status["review_note"], "暂不收录")
        self.assertEqual(status["draft_status"], "pending_review")
        self.assertEqual(self.f.snapshot()["draft_row"], draft_row)
        before = self.f.snapshot()
        with patch.object(curator_trials, "compare", side_effect=AssertionError("replay must not trial")):
            again = self.submit(token)
        self.assertEqual((again["proposal_id"], again["review_status"]), (pid, "rejected"))
        self.assertIs(again["created"], False)
        self.assertIs(again["duplicate"], True)
        self.assertEqual(self.f.snapshot(), before)

    def test_proposal_actual_run_id_is_required_for_status_and_replay(self):
        self.ready()
        token = self.preview()["preview_token"]
        first = self.submit(token)
        pid = first["proposal_id"]
        with repo.transaction(self.f.world):
            self.f.world.execute("""INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at)
                VALUES(?,'manual',?,'foreign','completed',?)""", ("foreign-review-run", self.f.room, TS))
            self.f.world.execute("UPDATE proposals SET run_id=? WHERE id=?", ("foreign-review-run", pid))
        before = self.f.snapshot()
        status = self.status(0)
        self.assertIs(status["bound"], False)
        self.assertIsNone(status["proposal_id"])
        self.assertIsNone(status["review_status"])
        self.assertIs(status["approved"], False)
        self.assertEqual(self.f.snapshot(), before)
        with patch.object(curator_trials, "compare", side_effect=AssertionError("must not trial")):
            self.assert_review_error("proposal_conflict", lambda: self.submit(token))
        self.assertEqual(self.f.snapshot(), before)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)

    def test_dependency_version_change_after_preview_rejected_without_writes(self):
        work_id = repo.create_object(self.f.world, "work", self.f.room,
                                     {"title": "群聊资料", "overview": "资料整理办法"})
        item = {
            "action": "create_object", "kind": "chapter", "target": None,
            "fields": {"work_object_id": work_id, "title": "第 1 章", "order_no": 1,
                       "content": SRC1_CONTENT},
            "evidence": [SRC1_UID], "reason": "将群内明确资料整理办法收入作品章节。",
            "positives": ["小林整理群精华", "每周三负责整理群精华"],
            "negatives": ["火星天气怎么样"],
        }
        self.ready([item])
        token = self.preview()["preview_token"]
        self.assertEqual(repo.update_object(self.f.world, work_id, 1, {"overview": "改过说明"}), 2)
        before = self.f.snapshot()
        self.assert_review_error("preview_stale", lambda: self.submit(token))
        after = self.f.snapshot()
        for table in ("objects", "proposals", "proposal_evidence", "curator_runs", "audit_logs"):
            self.assertEqual(after["world"][table], before["world"][table], table)
        self.assertEqual(after["work"], before["work"])
        self.assertEqual(after["draft_row"], before["draft_row"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
