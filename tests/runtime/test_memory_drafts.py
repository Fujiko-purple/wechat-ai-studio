"""W7 离线行为测试：只使用临时合成世界库与替身模型，不联网、不发送。"""

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src")]

from wxbot_studio.access.tail import V3Tail
from wxbot_studio.runtime import delivery, inbox, memory_drafts, queue
from wxbot_studio.storage import db, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"


class Fixture:
    """本测试专用的最小临时世界库，不导入流水线模型或网络配置。"""

    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-")
        case.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "world.db"
        self.world = db.connect(self.path)
        case.addCleanup(self.world.close)
        schema_world.init(self.world)
        gid = schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", ("account", "acct-1", TS))
        account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (account, "acct-1", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", ("group", "room@chatroom", TS))
        room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (room, "room@chatroom", "测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (account, room, TS))
        cur = self.world.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,?,1,?,?)",
                                 ("member", gid, "active", TS, TS))
        member = int(cur.lastrowid)
        self.world.execute("INSERT INTO members(object_id,scope_id,wxid,display_name,profile_summary) VALUES(?,?,?,?,?)",
                           (member, gid, "wxid_alice", "小A", "老群友"))
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", ("h1:turn-test-0001", room, "wxid_alice", "小A", "text", "@示例助手 暗河第三章讲了什么", NOW - 86_400_000, TS))
        self.source_path = self.path.with_name("测试 messages.db")
        self.target = inbox.Binding.select(self.world, account, room)
        with closing(sqlite3.connect(self.source_path)) as source:
            source.execute("""CREATE TABLE messages(group_id TEXT NOT NULL, uid TEXT NOT NULL, ts INTEGER, sender TEXT, speaker TEXT,
                content TEXT, is_own INTEGER, created_at INTEGER, request_id TEXT, UNIQUE(group_id,uid))""")
        self.source = V3Tail(self.source_path, self.target.room, self.target.group_key)
        self.clock = NOW

    def sql(self, sql, *args):
        with closing(sqlite3.connect(self.source_path, isolation_level=None)) as source:
            source.execute(sql, args)

    def add(self, uid, content, *, own=0, sender="wxid_alice", when=None, group=None):
        self.sql("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                 group or self.target.group_key, uid, (when if when is not None else self.clock) // 1000,
                 sender, "小禾", content, own, self.clock // 1000, "")

    def begin(self):
        return inbox.begin(self.world, self.target, self.source, now=self.clock)

    def poll(self, **kw):
        return inbox.poll(self.world, self.target, self.source, now=self.clock, **kw)

CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"


def judge_json(uid, quote=QUOTE, claim="群内约定小林每周三负责整理群精华", useful=True, skip=""):
    return json.dumps({"useful": useful, "skip_reason": skip, "candidates": [{"claim": claim, "evidence": [uid], "quote": quote}]}, ensure_ascii=False)


def draft_json(uid, **over):
    item = {
        "action": "create_object", "kind": "meme", "target": None,
        "fields": {"term": "群精华整理", "meaning": "每周三整理群精华"},
        "evidence": [uid], "reason": "群内有明确约定",
        "positives": ["谁负责整理群精华？", "群精华什么时候整理？"],
        "negatives": ["今天星期几？"],
    }
    item.update(over)
    return json.dumps({"items": [item]}, ensure_ascii=False)


class Scripted:
    def __init__(self, judge=None, draft=None):
        self.calls = []
        self.judge = judge
        self.draft = draft
        self.stages = []

    def __call__(self, request):
        self.calls.append(request)
        self.stages.append(request["stage"])
        handler = self.judge if request["stage"] == "judge" else self.draft
        if handler is None:
            raise AssertionError("unexpected stage " + request["stage"])
        return handler(request)


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.account = self.f.target.account
        self.room = self.f.target.room
        self.f.begin()
        self._seq = 0

    def enable(self, *, now=None, **kw):
        return memory_drafts.configure(self.f.world, self.account, self.room, enabled=True,
                                       now=self.f.clock - 10 if now is None else now, **kw)

    def post(self, source_id, content=CONTENT, when=None, sender="wxid_alice"):
        self.f.add(source_id, content, when=when, sender=sender)
        self.f.poll()
        row = self.f.world.execute("""SELECT t.id,t.msg_uid,t.status FROM runtime_turns t
            JOIN messages m ON m.msg_uid=t.msg_uid WHERE m.source_local_id=? ORDER BY t.id DESC LIMIT 1""", (source_id,)).fetchone()
        self.assertIsNotNone(row)
        return row

    def claim(self, lease_ms=60000):
        task = queue.claim(self.f.world, self.f.target, now=self.f.clock, lease_ms=lease_ms)
        self.assertIsNotNone(task)
        return task

    def confirm_parts(self, turn_id, parts=None, trace="trace-w7", content=None):
        self.post("trigger", CONTENT if content is None else content)
        return self.confirm_current(turn_id, parts=parts, trace=trace)

    def confirm_current(self, turn_id, parts=None, trace="trace-w7"):
        task = self.claim()
        self.assertEqual(task.id, turn_id)
        parts = parts or (queue.Part("text", "回复一"), queue.Part("text", "回复二"))
        delivery.remember(self.f.world, task, parts, trace, self.f.clock)
        states = []
        for number in range(1, len(parts) + 1):
            key = queue.reserve(self.f.world, task, self.f.clock, trace=trace, parts=parts,
                                index=number, lease_ms=60000)
            states.append(delivery.confirm(self.f.world, task, self.f.clock, key=key))
        return states, parts, task

    def work_rows(self, sql, params=()):
        with worklog.open_work(self.f.path) as log:
            if log is None:
                return []
            try:
                return [dict(r) for r in log.execute(sql, params)]
            except sqlite3.OperationalError:
                return []

    def memory_events(self):
        return self.work_rows("SELECT * FROM memory_events ORDER BY created_ms,event_id")

    def memory_jobs(self):
        return self.work_rows("SELECT * FROM memory_jobs ORDER BY created_ms,event_id")

    def list_drafts(self):
        return memory_drafts.list_drafts(self.f.world, self.account, self.room)

    def run_once(self, fake, **kw):
        return memory_drafts.process_pending(self.f.path, fake, now=kw.pop("now", self.f.clock), **kw)


class ConfirmedEventTests(Base):
    def test_full_confirmation_emits_one_stable_event_and_job(self):
        self.enable()
        row = self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "回复一"), queue.Part("text", "回复二"))
        delivery.remember(self.f.world, task, parts, "trace-w7", self.f.clock)
        key1 = queue.reserve(self.f.world, task, self.f.clock, trace="trace-w7", parts=parts, index=1, lease_ms=60000)
        self.assertEqual(delivery.confirm(self.f.world, task, self.f.clock, key=key1), "delivering")
        self.assertEqual(self.memory_events(), [])
        self.assertEqual(self.memory_jobs(), [])
        key2 = queue.reserve(self.f.world, task, self.f.clock, trace="trace-w7", parts=parts, index=2, lease_ms=60000)
        self.assertEqual(delivery.confirm(self.f.world, task, self.f.clock, key=key2), "confirmed")
        events = self.memory_events()
        jobs = self.memory_jobs()
        self.assertEqual(len(events), 1)
        self.assertEqual(len(jobs), 1)
        event = json.loads(events[0]["payload_json"])
        self.assertEqual(event["turn_id"], row["id"])
        self.assertEqual(event["account_scope_id"], self.account)
        self.assertEqual(event["group_scope_id"], self.room)
        self.assertEqual(event["completed_ms"], self.f.clock)
        self.assertEqual(event["version"], 1)
        self.assertEqual(event["part_count"], 2)
        self.assertTrue(event["event_id"].startswith("mse_"))
        self.assertEqual([p["number"] for p in event["parts"]], [1, 2])
        verified = memory_drafts.verify_confirmed(self.f.world, row["id"])
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["event"], event)
        duplicate = memory_drafts.on_delivery_confirmed(self.f.world, row["id"], self.f.clock)
        self.assertEqual((duplicate["status"], duplicate["new_event"]), ("duplicate", False))
        reconciled = memory_drafts.reconcile(self.f.world, now=self.f.clock)
        self.assertEqual((reconciled["recorded"], reconciled["queued"]), (0, 0))
        self.assertEqual(len(self.memory_events()), 1)
        self.assertEqual(len(self.memory_jobs()), 1)
        self.assertEqual(jobs[0]["status"], "queued")

    def test_single_confirmed_text_part_is_complete_confirmation(self):
        self.enable()
        row = self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "只有一段回复"),)
        delivery.remember(self.f.world, task, parts, "trace-one", self.f.clock)
        key = queue.reserve(self.f.world, task, self.f.clock, trace="trace-one", parts=parts, index=1, lease_ms=60000)
        self.assertEqual(delivery.confirm(self.f.world, task, self.f.clock, key=key), "confirmed")
        events = self.memory_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["payload_json"])["part_count"], 1)
        self.assertEqual(self.f.world.execute("SELECT status FROM runtime_turns WHERE id=?", (row["id"],)).fetchone()[0], "confirmed")

    def test_generated_text_attempting_partial_and_other_states_never_succeed(self):
        self.enable()
        # 仅有生成文本/模拟回执：真实模拟流程不产生成功事件。
        self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "回复一"), queue.Part("text", "回复二"))
        delivery.remember(self.f.world, task, parts, "trace-sim", self.f.clock)
        for number in range(1, 3):
            key = queue.reserve(self.f.world, task, self.f.clock, trace="trace-sim", parts=parts, index=number, lease_ms=60000)
            state = queue.settle(self.f.world, task, self.f.clock, key=key, outcome="simulated")
        self.assertEqual(state, "simulated")
        self.assertEqual(self.memory_events(), [])
        self.assertFalse(memory_drafts.verify_confirmed(self.f.world, 1)["ok"])
        # 逐类核对持久状态；不得因有确认文本或 confirmed 字样之外的字段而成功。
        counter = [100]

        def raw_turn(status, receipts, part_count=None, payload=None, trace="trace-raw"):
            counter[0] += 1
            seq = counter[0]
            msg_uid = "raw-msg-%d" % seq
            now_ms = NOW + seq * 1000
            self.f.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (msg_uid, self.room, "wxid_alice", "小A", "text", "原始发言%d" % seq, now_ms, "2026-12-10T00:00:00Z"))
            self.f.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,reason,trace_id,part_count,created_ms,updated_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (self.account, self.room, msg_uid, 1000 + seq, status, "", trace,
                                                 part_count if part_count is not None else len(receipts), now_ms, now_ms))
            turn_id = self.f.world.execute("SELECT last_insert_rowid()").fetchone()[0]
            if payload is not None:
                self.f.world.execute("INSERT INTO runtime_payloads VALUES(?,?,?,?,?,?)", (turn_id, trace, json.dumps(payload, ensure_ascii=False), now_ms, "binding", "policy"))
            for number, (kind, digest_value, receipt_status) in enumerate(receipts, 1):
                self.f.world.execute("INSERT INTO runtime_receipts VALUES(?,?,?,?,?,?,?)",
                                     (turn_id, number, kind, digest_value, "dk-%d-%d" % (seq, number), receipt_status, now_ms))
            return turn_id, msg_uid

        def confirmed(number=1):
            return ("text", worklog.digest(["text", "原始回复%d" % number]), "confirmed")

        cases = [
            ("pending_no_receipts", raw_turn("running", [], 0)[0], "turn_running"),
            ("attempting", raw_turn("delivering", [("text", "d1", "attempting")], 1)[0], "turn_delivering"),
            ("simulated", raw_turn("simulated", [("text", "d1", "simulated")], 1)[0], "turn_simulated"),
            ("unknown_receipt", raw_turn("confirmed", [("text", "d1", "unknown")], 1)[0], "receipt_unknown"),
            ("declined_receipt", raw_turn("confirmed", [("text", "d1", "declined")], 1)[0], "receipt_declined"),
            ("failed_turn", raw_turn("failed", [confirmed(1)], 1)[0], "turn_failed"),
            ("skipped_turn", raw_turn("skipped", [confirmed(1)], 1)[0], "turn_skipped"),
            ("held_turn", raw_turn("held", [confirmed(1)], 1)[0], "turn_held"),
            ("incomplete_count", raw_turn("confirmed", [confirmed(1)], 2)[0], "incomplete_receipts"),
            ("mixed_confirmed_simulated", raw_turn("confirmed", [confirmed(1), ("text", "d2", "simulated")], 2)[0], "receipt_simulated"),
            ("mixed_confirmed_attempting", raw_turn("confirmed", [confirmed(1), ("text", "d2", "attempting")], 2)[0], "receipt_attempting"),
            ("zero_parts", raw_turn("confirmed", [], 0)[0], "no_parts"),
        ]
        for name, turn_id, expected_reason in cases:
            with self.subTest(name=name):
                verified = memory_drafts.verify_confirmed(self.f.world, turn_id)
                self.assertFalse(verified["ok"], name)
                self.assertEqual(verified["reason"], expected_reason, name)
                result = memory_drafts.on_delivery_confirmed(self.f.world, turn_id, self.f.clock)
                self.assertEqual((result["status"], result["reason"]), ("rejected", expected_reason), name)
        # payload 摘要不匹配也不能成功。
        bad_payload_turn, _ = raw_turn("confirmed", [confirmed(1)], 1, payload=[{"kind": "text", "content": "不同的回复"}])
        self.assertEqual(memory_drafts.verify_confirmed(self.f.world, bad_payload_turn), {"ok": False, "reason": "payload_mismatch"})
        self.assertEqual(self.memory_events(), [])
        self.assertEqual(self.memory_jobs(), [])
        # 不存在的轮次与任何非 confirmed 状态都不会成功；取消/跳过在现有表中以 skipped/held 等状态落盘。
        self.assertEqual(memory_drafts.verify_confirmed(self.f.world, 999999), {"ok": False, "reason": "turn_missing"})

    def test_rehearsal_simulated_notification_never_triggers(self):
        self.enable()
        self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "回复一"),)
        delivery.remember(self.f.world, task, parts, "trace-reh", self.f.clock)
        key = queue.reserve(self.f.world, task, self.f.clock, trace="trace-reh", parts=parts, index=1, lease_ms=60000)
        self.assertEqual(queue.settle(self.f.world, task, self.f.clock, key=key, outcome="simulated"), "simulated")
        self.assertEqual(memory_drafts.reconcile(self.f.world, now=self.f.clock)["queued"], 0)
        self.assertEqual(self.memory_events(), [])
        calls = Scripted(judge=lambda r: (_ for _ in ()).throw(AssertionError("no call")), draft=lambda r: "{}")
        self.assertEqual(self.run_once(calls)["processed"], 0)
        self.assertEqual(calls.calls, [])

    def test_delivery_still_succeeds_when_memory_hook_fails(self):
        self.enable()
        row = self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "回复"),)
        delivery.remember(self.f.world, task, parts, "trace-fail-hook", self.f.clock)
        key = queue.reserve(self.f.world, task, self.f.clock, trace="trace-fail-hook", parts=parts, index=1, lease_ms=60000)
        with patch.object(memory_drafts, "on_delivery_confirmed", side_effect=RuntimeError("boom")):
            self.assertEqual(delivery.confirm(self.f.world, task, self.f.clock, key=key), "confirmed")
        self.assertEqual(self.f.world.execute("SELECT status FROM runtime_turns WHERE id=?", (row["id"],)).fetchone()[0], "confirmed")
        self.assertEqual(self.memory_events(), [])
        self.assertEqual(memory_drafts.reconcile(self.f.world, now=self.f.clock)["queued"], 1)



class PolicyFlowTests(Base):
    def test_default_off_has_no_side_effects_and_old_events_never_run(self):
        status = memory_drafts.status(self.f.world, self.account, self.room)
        self.assertFalse(status["configured"])
        self.assertFalse(status["enabled"])
        row = self.post("trigger")
        states, parts, task = self.confirm_current(row["id"])
        self.assertEqual(states[-1], "confirmed")
        self.assertFalse(worklog.location(self.f.path).exists())
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=lambda r: draft_json(row["msg_uid"]))
        idle = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock)
        self.assertEqual((idle["status"], idle["processed"]), ("not_configured", 0))
        self.assertEqual(fake.calls, [])
        self.assertFalse(worklog.location(self.f.path).exists())
        cfg = memory_drafts.configure(self.f.world, self.account, self.room, enabled=False, now=self.f.clock)
        self.assertEqual((cfg["enabled"], cfg["revision"]), (False, 1))
        row2 = self.post("trigger2")
        states2, _, _ = self.confirm_current(row2["id"])
        self.assertEqual(states2[-1], "confirmed")
        self.assertEqual(len(self.memory_events()), 1)
        self.assertEqual(self.memory_jobs(), [])
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock)
        self.assertEqual(result["processed"], 0)
        self.assertEqual(fake.calls, [])
        # 关闭期间完成的事件，重新开启后不会补跑。
        memory_drafts.configure(self.f.world, self.account, self.room, enabled=True, now=self.f.clock + 1000)
        reconciled = memory_drafts.reconcile(self.f.world, now=self.f.clock + 1001)
        self.assertEqual(reconciled["queued"], 0)
        self.assertEqual(self.memory_jobs(), [])
        self.assertEqual(memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1002)["processed"], 0)
        self.assertEqual(fake.calls, [])
        # 新开启后的完整确认才会入队并生成工作稿。
        self.f.clock += 2000
        row3 = self.post("trigger3")
        self.confirm_current(row3["id"])
        done = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1)
        self.assertEqual(done["results"][0]["status"], "completed")
        self.assertEqual(fake.stages, ["judge", "draft"])
        self.assertEqual(len(self.list_drafts()), 1)

    def test_pause_keeps_queue_and_resume_continues(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        paused = memory_drafts.set_paused(self.f.world, self.account, self.room, True, now=self.f.clock + 1)
        self.assertTrue(paused["paused"])
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=lambda r: draft_json(row["msg_uid"]))
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 2)
        self.assertEqual((result["status"], result["processed"]), ("paused", 0))
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.memory_jobs()[0]["status"], "queued")
        memory_drafts.set_paused(self.f.world, self.account, self.room, False, now=self.f.clock + 3)
        done = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 4)
        self.assertEqual(done["results"][0]["status"], "completed")
        self.assertEqual(fake.stages, ["judge", "draft"])
        self.assertEqual(len(self.list_drafts()), 1)

    def test_disable_during_call_invalidates_inflight_and_blocks_new_jobs(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        seen = []

        def judge(request):
            seen.append(request["stage"])
            memory_drafts.configure(self.f.world, self.account, self.room, enabled=False, now=self.f.clock + 5)
            return judge_json(row["msg_uid"])

        fake = Scripted(judge=judge, draft=lambda r: draft_json(row["msg_uid"]))
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 5, deadline_ms=5000)
        self.assertEqual(result["results"][0]["status"], "obsolete")
        self.assertEqual(result["results"][0]["reason"], "settings_changed")
        self.assertEqual(seen, ["judge"])
        self.assertEqual(self.list_drafts(), [])
        self.assertEqual(self.memory_jobs()[0]["status"], "obsolete")
        again = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 6)
        self.assertEqual(again["processed"], 0)
        row2 = self.post("trigger2")
        states, _, _ = self.confirm_current(row2["id"])
        self.assertEqual(states[-1], "confirmed")
        self.assertEqual(len(self.memory_jobs()), 1)
        self.assertEqual(len(self.memory_events()), 2)
        memory_drafts.configure(self.f.world, self.account, self.room, enabled=True, now=self.f.clock + 100)
        self.assertEqual(memory_drafts.reconcile(self.f.world, now=self.f.clock + 100)["queued"], 0)
        self.assertEqual(memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 101)["processed"], 0)
        self.assertEqual(seen, ["judge"])

    def test_pause_during_call_also_invalidates_inflight(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])

        def judge(request):
            memory_drafts.set_paused(self.f.world, self.account, self.room, True, now=self.f.clock + 5)
            return judge_json(row["msg_uid"])

        fake = Scripted(judge=judge, draft=lambda r: (_ for _ in ()).throw(AssertionError("no draft")))
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 5)
        self.assertEqual(result["results"][0]["status"], "obsolete")
        self.assertEqual(self.list_drafts(), [])
        self.assertEqual(self.memory_jobs()[0]["reason"], "settings_changed")

    def test_retry_reuses_successful_judge_and_creates_only_one_draft(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        calls = {"draft": 0}

        def draft(request):
            calls["draft"] += 1
            if calls["draft"] == 1:
                raise RuntimeError("temporary provider failure")
            return draft_json(row["msg_uid"])

        first = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=draft)
        failed = memory_drafts.process_pending(self.f.path, first, now=self.f.clock + 1)
        self.assertEqual((failed["results"][0]["status"], failed["results"][0]["reason"]), ("failed", "draft_failed"))
        self.assertEqual(first.stages, ["judge", "draft"])
        job = self.memory_jobs()[0]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["last_error"], "provider_error")
        stages = json.loads(job["stages_json"])
        self.assertEqual((stages["judge"]["status"], stages["draft"]["status"]), ("ok", "failed"))
        self.assertEqual(self.list_drafts(), [])
        event_id = job["event_id"]
        retried = memory_drafts.retry_job(self.f.world, self.account, self.room, event_id, now=self.f.clock + 2)
        self.assertEqual((retried["status"], retried["reason"]), ("queued", "retry_requested"))
        second = Scripted(judge=lambda r: (_ for _ in ()).throw(AssertionError("judge must not repeat")),
                          draft=lambda r: draft_json(row["msg_uid"]))
        done = memory_drafts.process_pending(self.f.path, second, now=self.f.clock + 3)
        self.assertEqual(done["results"][0]["status"], "completed")
        self.assertEqual(second.stages, ["draft"])
        self.assertEqual(len(self.list_drafts()), 1)
        self.assertEqual(memory_drafts.process_pending(self.f.path, second, now=self.f.clock + 4)["processed"], 0)
        with self.assertRaises(worklog.Conflict):
            memory_drafts.retry_job(self.f.world, self.account, self.room, event_id, now=self.f.clock + 5)
        audit = memory_drafts.list_audit(self.f.world, self.account, self.room, limit=100)
        self.assertIn("retry_requested", [row["action"] for row in audit])
        self.assertIn("job_failed", [row["action"] for row in audit])

    def test_stage_model_chain_failover_and_no_auto_retry(self):
        chains = {
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000}, {"provider": "p2", "model": "m2", "timeout_ms": 2000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1500}, {"provider": "p4", "model": "m4", "timeout_ms": 2500}],
        }
        self.enable(chains=chains)
        row = self.post("trigger")
        self.confirm_current(row["id"])
        def judge(request):
            if request["candidate_index"] == 0:
                raise TimeoutError("first slow")
            return judge_json(row["msg_uid"])
        def draft(request):
            if request["candidate_index"] == 0:
                return "not-json"
            return draft_json(row["msg_uid"])
        fake = Scripted(judge=judge, draft=draft)
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1)
        self.assertEqual(result["results"][0]["status"], "completed")
        self.assertEqual([(r["stage"], r["candidate_index"]) for r in fake.calls], [("judge", 0), ("judge", 1), ("draft", 0), ("draft", 1)])
        job = self.memory_jobs()[0]
        stages = json.loads(job["stages_json"])
        self.assertEqual([a["reason"] for a in stages["judge"]["attempts"]], ["timeout", "ok"])
        self.assertEqual([a["reason"] for a in stages["draft"]["attempts"]], ["json", "ok"])
        self.assertEqual(stages["draft"]["model"], {"provider": "p4", "model": "m4"})
        # 全部候选失败：仅尝试有界链，记录失败，不自动重试。
        row2 = self.post("trigger2")
        self.confirm_current(row2["id"])
        def down(request):
            raise RuntimeError("provider unavailable")
        failed_fake = Scripted(judge=down, draft=down)
        failed = memory_drafts.process_pending(self.f.path, failed_fake, now=self.f.clock + 2)
        self.assertEqual((failed["results"][0]["status"], failed["results"][0]["reason"]), ("failed", "judge_failed"))
        self.assertEqual([(r["stage"], r["candidate_index"]) for r in failed_fake.calls], [("judge", 0), ("judge", 1)])
        self.assertEqual(len(self.list_drafts()), 1)
        idle = memory_drafts.process_pending(self.f.path, failed_fake, now=self.f.clock + 3)
        self.assertEqual(idle["processed"], 0)
        self.assertEqual(len(failed_fake.calls), 2)

    def test_configuration_validation_and_idempotence(self):
        first = self.enable()
        self.assertEqual((first["enabled"], first["paused"], first["revision"]), (True, False, 1))
        same = self.enable(now=self.f.clock + 100)
        self.assertEqual((same["revision"], same["updated_ms"]), (first["revision"], first["updated_ms"]))
        changed = self.enable(rules="只收录由本人明确说明且可复用的约定。")
        self.assertEqual(changed["revision"], 2)
        self.assertNotEqual(changed["signature"], first["signature"])
        for bad in (
            dict(chains={"judge": [], "draft": [{"provider": "p", "model": "m", "timeout_ms": 1000}]}),
            dict(chains={"judge": [{"provider": "p", "model": "m", "timeout_ms": 1000}] * 6, "draft": [{"provider": "p", "model": "m", "timeout_ms": 1000}]}),
            dict(chains={"judge": [{"provider": "p", "model": "m", "timeout_ms": True}], "draft": [{"provider": "p", "model": "m", "timeout_ms": 1000}]}),
            dict(chains={"judge": [{"provider": "p", "model": "m", "timeout_ms": 1000, "x": 1}], "draft": [{"provider": "p", "model": "m", "timeout_ms": 1000}]}),
            dict(params={"temperature": 3}),
            dict(params={"max_items": 99}),
            dict(params={"unknown": 1}),
            dict(params={"judge_prompt": "x" * 3000}),
            dict(rules=""),
            dict(enabled="yes"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                values = dict(enabled=True)
                values.update(bad)
                memory_drafts.configure(self.f.world, self.account, self.room, now=self.f.clock + 200, **values)
        after = memory_drafts.status(self.f.world, self.account, self.room)
        self.assertEqual(after["revision"], 2)
        self.assertEqual(after["rules"], changed["rules"])
        with self.assertRaises(ValueError):
            memory_drafts.process_pending(self.f.path, "not-callable")

    def test_concurrent_workers_duplicate_notice_and_restart_call_once(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        lock = threading.Lock()
        counter = {"judge": 0, "draft": 0}
        errors = []

        def thread_call(request):
            time.sleep(0.05)
            with lock:
                counter[request["stage"]] += 1
            return judge_json(row["msg_uid"]) if request["stage"] == "judge" else draft_json(row["msg_uid"])

        def run_worker():
            try:
                memory_drafts.process_pending(self.f.path, thread_call, now=self.f.clock, limit=1, deadline_ms=5000)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run_worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(counter, {"judge": 1, "draft": 1})
        self.assertEqual(len(self.list_drafts()), 1)
        self.assertEqual(self.memory_jobs()[0]["status"], "completed")
        # 重复通知与进程重启（重新打开连接、重新调用处理入口）不重复调用或建稿。
        duplicate = memory_drafts.on_delivery_confirmed(self.f.world, row["id"], self.f.clock)
        self.assertEqual(duplicate["status"], "duplicate")
        second = Scripted(judge=lambda r: (_ for _ in ()).throw(AssertionError("no call")), draft=lambda r: "{}")
        restarted = memory_drafts.process_pending(self.f.path, second, now=self.f.clock + 10)
        self.assertEqual(restarted["processed"], 0)
        self.assertEqual(second.calls, [])
        self.assertEqual(len(self.list_drafts()), 1)
        self.assertEqual(len(self.memory_jobs()), 1)
        self.assertEqual(len(self.memory_events()), 1)
        # 真正的新进程重启：无内存状态，仍不会再次调用模型或建稿。
        repo_root = Path(__file__).resolve().parents[2]
        program = ("import sys,json; sys.path.insert(0, sys.argv[1]); "
                   "from wxbot_studio.runtime import memory_drafts; "
                   "res=memory_drafts.process_pending(sys.argv[2], lambda req: (_ for _ in ()).throw(AssertionError('model called')), now=int(sys.argv[3])); "
                   "print(json.dumps(res, ensure_ascii=False))")
        child = subprocess.run([sys.executable, "-B", "-c", program, str(repo_root / "src"), str(self.f.path), str(self.f.clock + 50)],
                               capture_output=True, text=True, timeout=30, encoding="utf-8")
        self.assertEqual(child.returncode, 0, child.stderr)
        restarted = json.loads(child.stdout.strip())
        self.assertEqual((restarted["processed"], restarted["status"]), (0, "empty"))
        self.assertEqual(len(self.list_drafts()), 1)

    def test_expired_running_lease_is_failed_without_auto_call_then_retry(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        with worklog.open_work(self.f.path, write=True) as log:
            log.execute("UPDATE memory_jobs SET status='running',lease_token='dead-owner',lease_until_ms=?,attempts=1 WHERE event_id=(SELECT event_id FROM memory_jobs LIMIT 1)", (self.f.clock + 10,))
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=lambda r: draft_json(row["msg_uid"]))
        recovered = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 11)
        self.assertEqual(recovered["processed"], 0)
        self.assertEqual(fake.calls, [])
        job = self.memory_jobs()[0]
        self.assertEqual((job["status"], job["reason"], job["last_error"]), ("failed", "lease_expired", "lease_expired"))
        self.assertEqual(self.list_drafts(), [])
        event_id = job["event_id"]
        memory_drafts.retry_job(self.f.world, self.account, self.room, event_id, now=self.f.clock + 12)
        done = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 13)
        self.assertEqual(done["results"][0]["status"], "completed")
        self.assertEqual(fake.stages, ["judge", "draft"])
        self.assertEqual(len(self.list_drafts()), 1)

    def test_reconcile_recovers_missed_hook_once(self):
        self.enable()
        row = self.post("trigger")
        task = self.claim()
        parts = (queue.Part("text", "单段回复"),)
        delivery.remember(self.f.world, task, parts, "trace-direct", self.f.clock)
        key = queue.reserve(self.f.world, task, self.f.clock, trace="trace-direct", parts=parts, index=1, lease_ms=60000)
        self.assertEqual(queue.settle(self.f.world, task, self.f.clock, key=key, outcome="confirmed"), "confirmed")
        self.assertEqual(self.memory_events(), [])
        first = memory_drafts.reconcile(self.f.world, now=self.f.clock + 1)
        self.assertEqual((first["recorded"], first["queued"]), (1, 1))
        again = memory_drafts.reconcile(self.f.world, now=self.f.clock + 2)
        self.assertEqual((again["recorded"], again["queued"]), (0, 0))
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=lambda r: draft_json(row["msg_uid"]))
        done = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 3)
        self.assertEqual(done["results"][0]["status"], "completed")
        self.assertEqual(len(self.list_drafts()), 1)
        self.assertEqual(len(self.memory_events()), 1)

    def test_judge_skips_without_draft_stage_or_retry(self):
        self.enable()
        row = self.post("trigger")
        self.confirm_current(row["id"])
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"], useful=False, skip="只是一次性闲聊"),
                        draft=lambda r: (_ for _ in ()).throw(AssertionError("no draft call")))
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1)
        self.assertEqual((result["results"][0]["status"], result["results"][0]["reason"]), ("no_draft", "judge_skipped"))
        self.assertEqual(fake.stages, ["judge"])
        self.assertEqual(self.list_drafts(), [])
        job = self.memory_jobs()[0]
        with self.assertRaises(worklog.Conflict):
            memory_drafts.retry_job(self.f.world, self.account, self.room, job["event_id"], now=self.f.clock + 2)


class SchedulingTests(Base):
    """F07：多个账号/群共享持久队列时，调度不得被暂停的队首拖住。"""

    def setUp(self):
        super().setUp()
        self.first = SimpleNamespace(key="a", account=self.account, room=self.room, seq=0)
        self.event_uids = {}
        self.sequence = 0

    def add_scope(self, key, *, new_account=True):
        stamp = self.f.clock
        world = self.f.world
        if new_account:
            cur = world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)",
                                (f"acct-{key}", TS))
            account = int(cur.lastrowid)
            world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
                VALUES(?,?,?,?,1,?,?)""", (account, f"acct-{key}", f"wxid_bot_{key}", f"机器人{key}", TS, TS))
        else:
            account = self.account
        cur = world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)",
                            (f"room-{key}@chatroom", TS))
        room = int(cur.lastrowid)
        world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,'{}',?,?)""", (room, f"room-{key}@chatroom", f"测试群{key}", TS, TS))
        world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (account, room, TS))
        world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (room, account, f"binding-{key}", f"stream-{key}", stamp))
        return SimpleNamespace(key=key, account=account, room=room, seq=0)

    def enable(self, scope, **kw):
        return memory_drafts.configure(self.f.world, scope.account, scope.room, enabled=True,
                                       now=kw.pop("now", self.f.clock - 10), **kw)

    def enqueue(self, scope, *, at=None, content=CONTENT):
        stamp = self.f.clock if at is None else at
        self.sequence += 1
        scope.seq += 1
        uid = f"mem-{scope.key}-{self.sequence:04d}"
        world = self.f.world
        world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, scope.room, "wxid_alice", "小A", "text", content, stamp - 1000, TS))
        cur = world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,?,'confirmed','',?,1,?,?)""",
            (scope.account, scope.room, uid, scope.seq, "trace-" + uid, stamp, stamp))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + uid])
        world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (turn_id, digest, "dk-" + uid, stamp))
        result = memory_drafts.on_delivery_confirmed(world, turn_id, now=stamp)
        self.assertEqual(result["status"], "queued", result)
        event_id = result["event"]["event_id"]
        self.event_uids[event_id] = uid
        return {"event_id": event_id, "turn_id": turn_id, "uid": uid}

    def fake_model(self, *, delay=0):
        lock = threading.Lock()
        calls = []

        def call(request):
            if delay:
                time.sleep(delay)
            with lock:
                calls.append((request["event_id"], request["stage"]))
            uid = self.event_uids[request["event_id"]]
            if request["stage"] == "judge":
                return judge_json(uid)
            return draft_json(uid)

        return call, calls

    def job(self, scope, event):
        row = memory_drafts.get_job(self.f.path, event["event_id"])
        self.assertIsNotNone(row)
        return row

    def test_paused_head_does_not_block_other_account_then_resumes(self):
        other = self.add_scope("b", new_account=True)
        self.enable(self.first)
        self.enable(other)
        paused_event = self.enqueue(self.first, at=self.f.clock + 1)
        other_event = self.enqueue(other, at=self.f.clock + 2)
        self.assertTrue(memory_drafts.set_paused(self.f.world, self.first.account, self.first.room, True,
                                                 now=self.f.clock + 3)["paused"])
        fake, calls = self.fake_model()
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 4, limit=1, deadline_ms=5000)
        self.assertEqual(result["processed"], 1, result)
        self.assertEqual([(r["event_id"], r["status"]) for r in result["results"]],
                         [(other_event["event_id"], "completed")])
        self.assertEqual(calls, [(other_event["event_id"], "judge"), (other_event["event_id"], "draft")])
        self.assertEqual((self.job(self.first, paused_event)["status"],
                          self.job(self.first, paused_event)["attempts"]), ("queued", 0))
        self.assertEqual(memory_drafts.list_drafts(self.f.world, self.first.account, self.first.room), [])
        self.assertEqual([d["event_id"] for d in memory_drafts.list_drafts(self.f.world, other.account, other.room)],
                         [other_event["event_id"]])

        self.assertFalse(memory_drafts.set_paused(self.f.world, self.first.account, self.first.room, False,
                                                  now=self.f.clock + 5)["paused"])
        resumed_fake, resumed_calls = self.fake_model()
        resumed = memory_drafts.process_pending(self.f.path, resumed_fake, now=self.f.clock + 6, limit=1,
                                                deadline_ms=5000)
        self.assertEqual(resumed["processed"], 1, resumed)
        self.assertEqual([(r["event_id"], r["status"]) for r in resumed["results"]],
                         [(paused_event["event_id"], "completed")])
        self.assertEqual(resumed_calls, [(paused_event["event_id"], "judge"),
                                         (paused_event["event_id"], "draft")])
        self.assertEqual(self.job(self.first, paused_event)["status"], "completed")
        self.assertEqual([d["event_id"] for d in memory_drafts.list_drafts(self.f.world, self.first.account,
                                                                             self.first.room)],
                         [paused_event["event_id"]])

    def test_ready_scopes_take_turns_so_backlog_cannot_starve_another_group(self):
        second = self.add_scope("b", new_account=True)
        third = self.add_scope("c", new_account=False)
        for scope in (self.first, second, third):
            self.enable(scope)
        first_jobs = [self.enqueue(self.first, at=self.f.clock + offset) for offset in (1, 2, 3)]
        second_job = self.enqueue(second, at=self.f.clock + 4)
        third_job = self.enqueue(third, at=self.f.clock + 5)
        fake, calls = self.fake_model()
        # 默认 limit=1，连续多轮仍要在三个就绪群间轮转；A 的积压不能独占。
        expected = [first_jobs[0], second_job, third_job, first_jobs[1], first_jobs[2]]
        for round_no, event in enumerate(expected):
            with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
                more = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 6 + round_no,
                                                     deadline_ms=5000)
            self.assertEqual(loop_guard.call_count, 1)
            self.assertEqual(more["processed"], 1, more)
            self.assertEqual([(r["event_id"], r["status"]) for r in more["results"]],
                             [(event["event_id"], "completed")])
        idle = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 20, deadline_ms=5000)
        self.assertEqual((idle["processed"], idle["status"]), (0, "empty"))
        self.assertEqual(len(calls), 10)
        for scope in (self.first, second, third):
            self.assertEqual({row["status"] for row in memory_drafts.list_jobs(
                self.f.world, scope.account, scope.room)}, {"completed"})
        self.assertEqual(len(memory_drafts.list_drafts(self.f.world, self.first.account, self.first.room)), 3)
        self.assertEqual(len(memory_drafts.list_drafts(self.f.world, second.account, second.room)), 1)
        self.assertEqual(len(memory_drafts.list_drafts(self.f.world, third.account, third.room)), 1)

    def test_many_paused_heads_are_skipped_without_blocking_or_spinning(self):
        paused_scopes = [self.add_scope(f"p{i}") for i in range(4)]
        live = self.add_scope("live", new_account=False)
        for scope in paused_scopes + [live]:
            self.enable(scope)
        parked = [self.enqueue(scope, at=self.f.clock + index + 1)
                  for index, scope in enumerate(paused_scopes)]
        live_event = self.enqueue(live, at=self.f.clock + 20)
        for scope in paused_scopes:
            memory_drafts.set_paused(self.f.world, scope.account, scope.room, True, now=self.f.clock + 21)
        fake, calls = self.fake_model()
        with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
            result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 22, limit=1, deadline_ms=5000)
        # 调度循环只执行一次；跳过暂停项不得用重复轮询空转。
        self.assertEqual(loop_guard.call_count, 1)
        self.assertEqual(result["processed"], 1, result)
        self.assertEqual([(r["event_id"], r["status"]) for r in result["results"]],
                         [(live_event["event_id"], "completed")])
        self.assertEqual(calls, [(live_event["event_id"], "judge"), (live_event["event_id"], "draft")])
        for scope, event in zip(paused_scopes, parked):
            job = self.job(scope, event)
            self.assertEqual((job["status"], job["attempts"], job["lease_token"]), ("queued", 0, ""))
            self.assertEqual(memory_drafts.list_drafts(self.f.world, scope.account, scope.room), [])
        # 只剩暂停项时必须及时返回，且不调用模型、不消耗尝试次数。
        idle_fake, idle_calls = self.fake_model()
        with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
            idle = memory_drafts.process_pending(self.f.path, idle_fake, now=self.f.clock + 23, limit=8,
                                                 deadline_ms=5000)
        self.assertEqual(loop_guard.call_count, 1)
        self.assertEqual((idle["processed"], idle["status"]), (0, "paused"))
        self.assertEqual(idle_calls, [])

    def test_ready_work_precedes_bounded_stale_cleanup(self):
        stale_scope = self.add_scope("stale")
        live = self.add_scope("live", new_account=True)
        self.enable(stale_scope)
        self.enable(live)
        stale_events = [self.enqueue(stale_scope, at=self.f.clock + 1 + index) for index in range(6)]
        live_event = self.enqueue(live, at=self.f.clock + 20)
        owner, audience = worklog.identity(self.f.world, stale_scope.account, stale_scope.room)
        with worklog.open_work(self.f.path, write=True) as log:
            log.execute("UPDATE memory_jobs SET signature='obsolete-signature' WHERE owner=? AND audience=? AND status='queued'",
                        (owner, audience))
        fake, calls = self.fake_model()
        # 即使过期积压更老且跨账号，可运行任务先执行，不能被清扫挤掉唯一名额。
        with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
            ready = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 21, deadline_ms=5000)
        self.assertEqual(loop_guard.call_count, 1)
        self.assertEqual(ready["processed"], 1, ready)
        self.assertEqual([(r["event_id"], r["status"]) for r in ready["results"]],
                         [(live_event["event_id"], "completed")])
        self.assertEqual(calls, [(live_event["event_id"], "judge"), (live_event["event_id"], "draft")])
        self.assertEqual([self.job(stale_scope, event)["status"] for event in stale_events], ["queued"] * 6)
        # 没有就绪任务后，默认每轮最多清理 limit=1 条；不能一轮无界扫光或空转。
        for index in range(6):
            with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
                cleaned = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 22 + index,
                                                         deadline_ms=5000)
            self.assertEqual(loop_guard.call_count, 1)
            self.assertEqual(cleaned["processed"], 1, cleaned)
            self.assertEqual([(r["event_id"], r["status"], r["reason"]) for r in cleaned["results"]],
                             [(stale_events[index]["event_id"], "obsolete", "settings_changed")])
            self.assertEqual([self.job(stale_scope, event)["status"] for event in stale_events],
                             ["obsolete"] * (index + 1) + ["queued"] * (5 - index))
        self.assertEqual(len(calls), 2)

    def test_disabled_stale_jobs_are_ready_first_and_cleaned_one_per_call(self):
        stale_scope = self.add_scope("disabled-stale")
        live = self.add_scope("live")
        self.enable(stale_scope)
        self.enable(live)
        stale_events = [self.enqueue(stale_scope, at=self.f.clock + 1 + index) for index in range(3)]
        live_event = self.enqueue(live, at=self.f.clock + 10)
        owner, audience = worklog.identity(self.f.world, stale_scope.account, stale_scope.room)
        with worklog.open_work(self.f.path, write=True) as log:
            # 模拟历史遗留/中断后仍为 queued，但对应配置已关闭的积压。
            log.execute("UPDATE memory_settings SET enabled=0 WHERE owner=? AND audience=?", (owner, audience))
        fake, calls = self.fake_model()
        ready = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 11, deadline_ms=5000)
        self.assertEqual(ready["processed"], 1, ready)
        self.assertEqual([(r["event_id"], r["status"]) for r in ready["results"]],
                         [(live_event["event_id"], "completed")])
        self.assertEqual(calls, [(live_event["event_id"], "judge"), (live_event["event_id"], "draft")])
        for event in stale_events:
            self.assertEqual(self.job(stale_scope, event)["status"], "queued")
        for index, event in enumerate(stale_events):
            cleaned = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 12 + index,
                                                     deadline_ms=5000)
            self.assertEqual(cleaned["processed"], 1, cleaned)
            self.assertEqual([(r["event_id"], r["status"], r["reason"]) for r in cleaned["results"]],
                             [(event["event_id"], "cancelled", "disabled")])
            self.assertEqual([self.job(stale_scope, item)["status"] for item in stale_events],
                             ["cancelled"] * (index + 1) + ["queued"] * (2 - index))
        self.assertEqual(len(calls), 2)

    def test_closed_scope_backlog_does_not_block_ready_group_and_is_cleaned_bounded(self):
        closed_scopes = [self.add_scope(f"closed{i}") for i in range(3)]
        live = self.add_scope("live")
        for scope in closed_scopes + [live]:
            self.enable(scope)
        closed_events = [self.enqueue(scope, at=self.f.clock + 1 + index)
                         for index, scope in enumerate(closed_scopes)]
        live_event = self.enqueue(live, at=self.f.clock + 20)
        self.f.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (closed_scopes[0].account,))
        self.f.world.execute("UPDATE groups SET enabled=0 WHERE scope_id=?", (closed_scopes[1].room,))
        self.f.world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                             (closed_scopes[2].account, closed_scopes[2].room))
        fake, calls = self.fake_model()
        # 账号、群或关联关闭留下的旧队列都不可运行，不能挡住其他就绪账号群。
        with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
            ready = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 21, deadline_ms=5000)
        self.assertEqual(loop_guard.call_count, 1)
        self.assertEqual(ready["processed"], 1, ready)
        self.assertEqual([(r["event_id"], r["status"]) for r in ready["results"]],
                         [(live_event["event_id"], "completed")])
        self.assertEqual(calls, [(live_event["event_id"], "judge"), (live_event["event_id"], "draft")])
        self.assertEqual([self.job(scope, event)["status"] for scope, event in zip(closed_scopes, closed_events)],
                         ["queued"] * 3)
        # 可运行工作完成后才按本轮额度逐个清理关闭范围的旧任务。
        for index, (scope, event) in enumerate(zip(closed_scopes, closed_events)):
            with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
                cleaned = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 22 + index,
                                                         deadline_ms=5000)
            self.assertEqual(loop_guard.call_count, 1)
            self.assertEqual(cleaned["processed"], 1, cleaned)
            self.assertEqual([(r["event_id"], r["status"], r["reason"]) for r in cleaned["results"]],
                             [(event["event_id"], "cancelled", "scope_unavailable")])
            self.assertEqual([self.job(s, e)["status"] for s, e in zip(closed_scopes, closed_events)],
                             ["cancelled"] * (index + 1) + ["queued"] * (2 - index))
        self.assertEqual(len(calls), 2)

    def test_scope_closed_during_batch_is_rechecked_before_next_model_call(self):
        second = self.add_scope("b")
        third = self.add_scope("c", new_account=False)
        for scope in (self.first, second, third):
            self.enable(scope)
        first_event = self.enqueue(self.first, at=self.f.clock + 1)
        second_event = self.enqueue(second, at=self.f.clock + 2)
        third_event = self.enqueue(third, at=self.f.clock + 3)
        calls = []

        def call(request):
            calls.append((request["event_id"], request["stage"]))
            if request["event_id"] == first_event["event_id"] and request["stage"] == "judge":
                self.f.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (second.account,))
            uid = self.event_uids[request["event_id"]]
            return judge_json(uid) if request["stage"] == "judge" else draft_json(uid)

        with patch.object(memory_drafts, "_expire_leases", wraps=memory_drafts._expire_leases) as loop_guard:
            result = memory_drafts.process_pending(self.f.path, call, now=self.f.clock + 4, limit=2,
                                                    deadline_ms=5000)
        self.assertEqual(loop_guard.call_count, 2)
        # 第一批的模型调用关闭了B；下一轮必须重读活跃范围并选C，不能继续调用已关闭的B。
        self.assertEqual(result["processed"], 2, result)
        self.assertEqual([(r["event_id"], r["status"]) for r in result["results"]],
                         [(first_event["event_id"], "completed"), (third_event["event_id"], "completed")])
        self.assertEqual(calls, [(first_event["event_id"], "judge"), (first_event["event_id"], "draft"),
                                 (third_event["event_id"], "judge"), (third_event["event_id"], "draft")])
        self.assertEqual(self.job(second, second_event)["status"], "queued")

        cleanup = memory_drafts.process_pending(self.f.path, call, now=self.f.clock + 5, deadline_ms=5000)
        self.assertEqual(cleanup["processed"], 1, cleanup)
        self.assertEqual([(r["event_id"], r["status"], r["reason"]) for r in cleanup["results"]],
                         [(second_event["event_id"], "cancelled", "scope_unavailable")])
        self.assertEqual(len(calls), 4)

    def test_disabled_scope_is_cleaned_up_while_other_group_runs_and_reenable_needs_new_event(self):
        other = self.add_scope("b")
        self.enable(self.first)
        self.enable(other)
        old_event = self.enqueue(self.first, at=self.f.clock + 1)
        live_event = self.enqueue(other, at=self.f.clock + 2)
        closed = memory_drafts.configure(self.f.world, self.first.account, self.first.room, enabled=False,
                                         now=self.f.clock + 3)
        self.assertFalse(closed["enabled"])
        self.assertEqual((self.job(self.first, old_event)["status"],
                          self.job(self.first, old_event)["reason"]), ("cancelled", "disabled"))
        fake, calls = self.fake_model()
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 4, limit=1, deadline_ms=5000)
        self.assertEqual(result["processed"], 1, result)
        self.assertEqual(result["results"][0]["event_id"], live_event["event_id"])
        self.assertEqual(calls, [(live_event["event_id"], "judge"), (live_event["event_id"], "draft")])

        memory_drafts.configure(self.f.world, self.first.account, self.first.room, enabled=True,
                                now=self.f.clock + 5)
        restarted_fake, restarted_calls = self.fake_model()
        restarted = memory_drafts.process_pending(self.f.path, restarted_fake, now=self.f.clock + 6, limit=1,
                                                  deadline_ms=5000)
        self.assertEqual(restarted["processed"], 0)
        self.assertEqual(restarted_calls, [])
        self.assertEqual(self.job(self.first, old_event)["status"], "cancelled")
        fresh = self.enqueue(self.first, at=self.f.clock + 7)
        done = memory_drafts.process_pending(self.f.path, restarted_fake, now=self.f.clock + 8, limit=1,
                                             deadline_ms=5000)
        self.assertEqual(done["processed"], 1, done)
        self.assertEqual((done["results"][0]["event_id"], done["results"][0]["status"]),
                         (fresh["event_id"], "completed"))
        self.assertEqual(self.job(self.first, old_event)["status"], "cancelled")

    def test_concurrent_workers_across_scopes_process_each_job_once(self):
        parked_scope = self.add_scope("parked")
        other = self.add_scope("b")
        for scope in (self.first, other, parked_scope):
            self.enable(scope)
        parked_event = self.enqueue(parked_scope, at=self.f.clock + 1)
        first_events = [self.enqueue(self.first, at=self.f.clock + offset) for offset in (2, 3)]
        other_events = [self.enqueue(other, at=self.f.clock + offset) for offset in (4, 5)]
        memory_drafts.set_paused(self.f.world, parked_scope.account, parked_scope.room, True, now=self.f.clock + 6)
        runnable = first_events + other_events
        fake, calls = self.fake_model(delay=0.06)
        workers = 4
        barrier = threading.Barrier(workers)
        results = [None] * workers
        errors = []

        def worker(slot):
            try:
                barrier.wait(timeout=10)
                results[slot] = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 7,
                                                               limit=1, deadline_ms=5000)
            except BaseException as exc:  # 线程内异常必须回传主线程断言。
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(slot,)) for slot in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertTrue(all(row is not None and row["processed"] == 1 for row in results), results)
        expected = {(event["event_id"], stage) for event in runnable for stage in ("judge", "draft")}
        self.assertEqual(len(calls), len(expected))
        self.assertEqual(set(calls), expected)
        for event in runnable:
            self.assertEqual(self.job(self.first if event in first_events else other, event)["status"], "completed")
        self.assertEqual(len(memory_drafts.list_drafts(self.f.world, self.first.account, self.first.room)), 2)
        self.assertEqual(len(memory_drafts.list_drafts(self.f.world, other.account, other.room)), 2)
        parked_job = self.job(parked_scope, parked_event)
        self.assertEqual((parked_job["status"], parked_job["attempts"]), ("queued", 0))
        self.assertEqual(memory_drafts.list_drafts(self.f.world, parked_scope.account, parked_scope.room), [])

        # 重复通知、重复扫描与真实重启都不能重复调用或新建任务/稿件。
        for event in [parked_event] + runnable:
            again = memory_drafts.on_delivery_confirmed(self.f.world, event["turn_id"], now=self.f.clock + 8)
            self.assertEqual((again["status"], again["new_event"]), ("duplicate", False))
        self.assertEqual(len(self.memory_events()), 5)
        self.assertEqual(len(self.memory_jobs()), 5)
        quiet_fake, quiet_calls = self.fake_model()
        quiet = memory_drafts.process_pending(self.f.path, quiet_fake, now=self.f.clock + 9, limit=8,
                                              deadline_ms=5000)
        self.assertEqual((quiet["processed"], quiet["status"]), (0, "paused"))
        self.assertEqual(quiet_calls, [])
        self.assertEqual(len(calls), len(expected))


class EvidenceAndReviewTests(Base):
    def insert_message(self, uid, content, *, room=None, sender="wxid_alice", name="小A", ts_ms=None):
        self.f.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room if room is None else room, sender, name, "text", content,
                                          self.f.clock - 500 if ts_ms is None else ts_ms, "2026-12-10T00:00:00Z"))

    def foreign_group(self, uid, content):
        cur = self.f.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','foreign@chatroom','2026-12-10T00:00:00Z')")
        group_id = int(cur.lastrowid)
        self.f.world.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                             (group_id, "foreign@chatroom", "外群", 1, "{}", "2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z"))
        self.insert_message(uid, content, room=group_id, sender="wxid_other")
        return group_id

    def test_bot_self_description_and_foreign_or_unverifiable_refs_are_rejected(self):
        self.enable(params={"max_items": 8, "max_evidence": 4})
        row = self.post("trigger")
        uid = row["msg_uid"]
        states, _, _ = self.confirm_current(row["id"])
        self.assertEqual(states[-1], "confirmed")
        self.insert_message("bot-self", "示例助手说：每周五整理群精华。", sender="wxid_bot", name="示例助手")
        self.insert_message("user-other", "我也记得小林周三整理群精华。", sender="wxid_bob", name="小B")
        self.foreign_group("foreign-self", "小林每周三负责整理群精华")
        observed = {}

        def judge(request):
            payload = json.loads(request["messages"][1]["content"])
            materials = {m["ref"]: m for m in payload["messages"]}
            observed["refs"] = materials
            self.assertFalse(materials[uid]["robot"])
            self.assertTrue(materials["bot-self"]["robot"])
            self.assertNotIn("foreign-self", materials)
            self.assertEqual(len(payload["reply_background_robot_not_evidence"]), 2)
            candidates = [
                {"claim": "小林每周三负责整理群精华", "evidence": [uid], "quote": QUOTE},
                {"claim": "机器人说每周五整理", "evidence": ["bot-self"], "quote": "每周五整理群精华"},
                {"claim": "外群也有同样说法", "evidence": ["foreign-self"], "quote": QUOTE},
                {"claim": "引文不存在的说法", "evidence": [uid], "quote": "每周五负责整理群精华"},
                {"claim": "引用机器人回复", "evidence": ["reply-background"], "quote": "回复一"},
                {"claim": "引用不存在消息", "evidence": ["no-such-message"], "quote": QUOTE},
            ]
            return json.dumps({"useful": True, "skip_reason": "", "candidates": candidates}, ensure_ascii=False)

        def draft(request):
            payload = json.loads(request["messages"][1]["content"])
            claims = payload["verified_claims"]
            observed["claims"] = claims
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0]["evidence"], [uid])
            items = [
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "群精华整理", "meaning": "每周三整理群精华"}, "evidence": [uid],
                 "reason": "有群友原话直接支持", "positives": ["谁整理群精华？", "群精华哪天整理？"], "negatives": ["今天吃什么？"]},
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "每周五整理", "meaning": "机器人自述"}, "evidence": ["bot-self"],
                 "reason": "引用机器人", "positives": ["谁周五整理？", "周五做什么？"], "negatives": ["周三做什么？"]},
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "外群说法", "meaning": "外群"}, "evidence": ["foreign-self"],
                 "reason": "引用外群", "positives": ["外群说什么？", "哪里说的？"], "negatives": ["本群说什么？"]},
            ]
            return json.dumps({"items": items}, ensure_ascii=False)

        fake = Scripted(judge=judge, draft=draft)
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1)
        self.assertEqual(result["results"][0]["status"], "completed")
        self.assertEqual(fake.stages, ["judge", "draft"])
        job = memory_drafts.get_job(self.f.path, result["results"][0]["event_id"])
        stages = job["stages"]
        self.assertEqual(len(stages["judge"]["output"]["candidates"]), 1)
        reasons = [row["reason"] for row in stages["judge"]["rejected"]]
        self.assertIn("bot_not_evidence", reasons)
        self.assertIn("reference_not_in_scope", reasons)
        self.assertIn("quote_mismatch", reasons)
        draft_row = memory_drafts.read_draft(self.f.world, self.account, self.room, result["results"][0]["draft_id"])
        content = draft_row["content"]
        self.assertEqual(len(content["items"]), 1)
        self.assertEqual(content["items"][0]["evidence"], [uid])
        self.assertEqual([s["uid"] for s in content["items"][0]["sources"]], [uid])
        self.assertEqual(content["items"][0]["sources"][0]["quote"], QUOTE)
        self.assertEqual([r["reason"] for r in content["rejected"]], ["bot_not_evidence", "reference_not_in_scope"])
        serialized = json.dumps(content, ensure_ascii=False)
        self.assertNotIn("每周五整理群精华", serialized)
        self.assertNotIn("外群也有同样说法", serialized)
        # 第二轮：判断阶段全部无效引用 -> 不调用 draft、不建稿。
        row2 = self.post("trigger2")
        self.confirm_current(row2["id"])
        def judge_bad(request):
            return json.dumps({"useful": True, "skip_reason": "", "candidates": [
                {"claim": "机器人自述", "evidence": ["bot-self"], "quote": "每周五整理群精华"},
                {"claim": "外群引用", "evidence": ["foreign-self"], "quote": QUOTE}]}, ensure_ascii=False)
        fake2 = Scripted(judge=judge_bad, draft=lambda r: (_ for _ in ()).throw(AssertionError("draft must not run")))
        second = memory_drafts.process_pending(self.f.path, fake2, now=self.f.clock + 2)
        self.assertEqual((second["results"][0]["status"], second["results"][0]["reason"]), ("no_draft", "no_valid_candidate"))
        self.assertEqual(fake2.stages, ["judge"])
        self.assertEqual(len(self.list_drafts()), 1)
        # 第三轮：判断有有效候选，但草案只引用机器人/外群 -> 全部拒绝，不建稿。
        row3 = self.post("trigger3")
        self.confirm_current(row3["id"])
        def draft_bad(request):
            items = [
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "机器人自述"}, "evidence": ["bot-self"],
                 "reason": "引用机器人", "positives": ["问法一", "问法二"], "negatives": ["反例一"]},
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "外群引用"}, "evidence": ["foreign-self"],
                 "reason": "引用外群", "positives": ["问法三", "问法四"], "negatives": ["反例二"]},
            ]
            return json.dumps({"items": items}, ensure_ascii=False)
        fake3 = Scripted(judge=lambda r: judge_json(row3["msg_uid"]), draft=draft_bad)
        third = memory_drafts.process_pending(self.f.path, fake3, now=self.f.clock + 3)
        self.assertEqual((third["results"][0]["status"], third["results"][0]["reason"]), ("no_draft", "all_drafts_rejected"))
        self.assertEqual(fake3.stages, ["judge", "draft"])
        self.assertEqual(len(self.list_drafts()), 1)

    def test_draft_is_reviewable_only_and_never_writes_formal_objects(self):
        self.enable()
        before = {table: self.f.world.execute("SELECT count(*) FROM " + table).fetchone()[0]
                  for table in ("objects", "proposals", "curator_runs", "background_jobs")}
        row = self.post("trigger")
        self.confirm_current(row["id"])
        fake = Scripted(judge=lambda r: judge_json(row["msg_uid"]), draft=lambda r: draft_json(row["msg_uid"]))
        result = memory_drafts.process_pending(self.f.path, fake, now=self.f.clock + 1)
        self.assertEqual(result["results"][0]["status"], "completed")
        draft_id = result["results"][0]["draft_id"]
        draft = memory_drafts.read_draft(self.f.world, self.account, self.room, draft_id)
        content = draft["content"]
        self.assertEqual(draft["status"], "pending_review")
        self.assertEqual(content["format"], "memory-review-draft-v1")
        self.assertTrue(content["requires_human"])
        self.assertFalse(content["auto_governance"])
        self.assertEqual(content["scope"], "room_only")
        self.assertEqual(content["status"], "pending_review")
        item = content["items"][0]
        for key in ("action", "kind", "target", "fields", "evidence", "reason", "positives", "negatives", "sources"):
            self.assertIn(key, item)
        self.assertEqual(item["sources"][0]["uid"], row["msg_uid"])
        stored = self.f.world.execute("SELECT content FROM messages WHERE msg_uid=?", (row["msg_uid"],)).fetchone()[0]
        self.assertIn(item["sources"][0]["quote"], stored)
        self.assertEqual(item["sources"][0]["content_digest"], memory_drafts.hashlib.sha256(stored.encode("utf-8")).hexdigest())
        raw_items = memory_drafts.review_candidates(content)
        self.assertEqual(len(raw_items), 1)
        self.assertEqual(set(raw_items[0]), {"action", "kind", "target", "fields", "evidence", "reason", "positives", "negatives"})
        self.assertNotIn("sources", raw_items[0])
        after = {table: self.f.world.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in before}
        self.assertEqual(before, after)
        self.assertEqual(self.f.world.execute("SELECT status FROM runtime_turns WHERE id=?", (row["id"],)).fetchone()[0], "confirmed")
        with self.assertRaises(ValueError):
            memory_drafts.read_draft(self.f.world, self.account, self.room, "mdr_missing")
        with self.assertRaises(ValueError):
            memory_drafts.read_draft(self.f.world, self.account, self.room + 999, draft_id)
        covered = memory_drafts.coverage(self.f.world, self.account, self.room)
        self.assertEqual((covered["total_confirmed"], covered["covered"]), (1, 1))
        self.assertEqual(covered["statuses"], {"completed": 1})
        # 覆盖记录：人工作废旧稿并保留原因、操作者和审计；原稿不删除。
        out = memory_drafts.supersede_draft(self.f.world, self.account, self.room, draft_id,
                                            reason="管理员人工改写后覆盖旧稿", now=self.f.clock + 5, actor="admin")
        self.assertEqual(out["status"], "superseded")
        saved = memory_drafts.read_draft(self.f.world, self.account, self.room, draft_id)
        self.assertEqual(saved["status"], "superseded")
        self.assertEqual(saved["content"]["status"], "superseded")
        self.assertEqual(saved["content"]["superseded_reason"], "管理员人工改写后覆盖旧稿")
        self.assertEqual(self.memory_jobs()[0]["status"], "superseded")
        audit = memory_drafts.list_audit(self.f.world, self.account, self.room, limit=100)
        actions = [entry["action"] for entry in audit]
        for action in ("config_change", "event_confirmed", "job_enqueued", "job_start", "stage_ok", "draft_created", "job_completed", "draft_superseded"):
            self.assertIn(action, actions)
        overridden = [entry for entry in audit if entry["action"] == "draft_superseded"][0]
        self.assertEqual(overridden["subject"], draft_id)
        self.assertEqual(overridden["detail"]["actor"], "admin")
        self.assertIn("管理员人工改写后覆盖旧稿", overridden["detail"]["reason"])
        with self.assertRaises(worklog.Conflict):
            memory_drafts.supersede_draft(self.f.world, self.account, self.room, draft_id, reason="再次覆盖", now=self.f.clock + 6)
        self.assertEqual(len(self.memory_events()), 1)
        self.assertEqual(len(self.memory_jobs()), 1)
        self.assertEqual(len(self.list_drafts()), 1)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
