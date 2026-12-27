"""R6 消费守卫回归：合成回执与回调在途变更，只用临时库与替身。

覆盖：每次 judge/draft 候选（含备用）调用前的内部授权与时限、响应采纳前的二次核对、
撤权/暂停/配置变更/租约换代/可靠事件失效后的终态与用量留存。不联网、不发送。
"""

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src")]

from wxbot_studio.runtime import memory_drafts
from wxbot_studio.storage import db, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"
CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"


class SyntheticWorld:
    """最小合成世界库：账号/群活跃关联、一个可确认轮次与合成回执。"""

    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-guard-")
        case.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "world.db"
        self.world = db.connect(self.path)
        case.addCleanup(self.world.close)
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", ("account", "acct-1", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-1", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", ("group", "room@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "room@chatroom", "测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-room", "stream-room", NOW))
        self.clock = NOW
        self.seq = 0


def judge_json(uid, quote=QUOTE, claim="群内约定小林每周三负责整理群精华", useful=True, skip=""):
    return json.dumps({"useful": useful, "skip_reason": skip,
                       "candidates": [{"claim": claim, "evidence": [uid], "quote": quote}]}, ensure_ascii=False)


def draft_json(uid, term="群精华整理", meaning="每周三整理群精华"):
    return json.dumps({"items": [{
        "action": "create_object", "kind": "meme", "target": None,
        "fields": {"term": term, "meaning": meaning}, "evidence": [uid],
        "reason": "群内有明确约定", "positives": ["谁负责整理群精华？", "群精华什么时候整理？"],
        "negatives": ["今天星期几？"],
    }]}, ensure_ascii=False)


def reply(text, *, prompt_tokens=11, completion_tokens=7):
    return {"text": text, "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                    "total_tokens": prompt_tokens + completion_tokens}}


class Scripted:
    def __init__(self, judge=None, draft=None):
        self.calls = []
        self.requests = []
        self._judge = judge
        self._draft = draft

    def __call__(self, request):
        self.requests.append(request)
        self.calls.append((request["stage"], request["candidate_index"]))
        handler = self._judge if request["stage"] == "judge" else self._draft
        if handler is None:
            raise AssertionError("unexpected stage " + request["stage"])
        return handler(request)


def never(request):
    raise AssertionError("unexpected model call: " + request["stage"])


class Base(unittest.TestCase):
    def setUp(self):
        self.f = SyntheticWorld(self)
        self.world = self.f.world
        self.account = self.f.account
        self.room = self.f.room
        self.clock = self.f.clock
        self.t0 = self.clock + 100
        memory_drafts.configure(self.world, self.account, self.room, enabled=True, now=self.clock - 10)

    def configure(self, **kw):
        kw.setdefault("enabled", True)
        kw.setdefault("now", self.t0 + 1)
        return memory_drafts.configure(self.world, self.account, self.room, **kw)

    def enqueue(self, content=CONTENT):
        self.f.seq += 1
        seq = self.f.seq
        stamp = self.clock + seq
        uid = "guard-msg-%04d" % seq
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, "wxid_alice", "小A", "text", content, stamp - 1000, TS))
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,?,'confirmed','',?,1,?,?)""",
            (self.account, self.room, uid, seq, "trace-" + uid, stamp, stamp))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + uid])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (turn_id, digest, "dk-" + uid, stamp))
        result = memory_drafts.on_delivery_confirmed(self.world, turn_id, now=stamp)
        self.assertEqual(result["status"], "queued", result)
        return {"event_id": result["event"]["event_id"], "turn_id": turn_id, "uid": uid, "stamp": stamp}

    def process(self, fake, **kw):
        kw.setdefault("now", self.t0)
        return memory_drafts.process_pending(self.f.path, fake, **kw)

    def job(self, event_id):
        return memory_drafts.get_job(self.f.path, event_id)

    def work_rows(self, sql, params=()):
        with worklog.open_work(self.f.path) as log:
            if log is None:
                return []
            try:
                return [dict(row) for row in log.execute(sql, params)]
            except sqlite3.OperationalError:
                return []

    def draft_rows(self):
        return self.work_rows("SELECT * FROM memory_drafts ORDER BY id")

    def audit_rows(self):
        rows = self.work_rows("SELECT action,subject,detail_json FROM memory_audit ORDER BY id")
        for row in rows:
            row["detail"] = json.loads(row.pop("detail_json"))
        return rows

    def assert_obsolete(self, event, outcome, status, reason):
        self.assertEqual((outcome["status"], outcome["reason"]), (status, reason), outcome)
        job = self.job(event["event_id"])
        self.assertEqual((job["status"], job["reason"], job["lease_token"], job["lease_until_ms"]),
                         (status, reason, "", 0), job)
        self.assertEqual(self.draft_rows(), [])
        self.assertEqual(job["draft_id"], "")
        self.assertTrue(any(row["action"] == "job_obsolete" and row["subject"] == event["event_id"]
                            and row["detail"].get("reason") == reason for row in self.audit_rows()),
                        self.audit_rows())
        return job


class RequestContractTests(Base):
    def test_request_adds_only_internal_scope_and_remaining_budget(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 3000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 3000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 3000},
                      {"provider": "p4", "model": "m4", "timeout_ms": 3000}],
        })
        event = self.enqueue()
        tokens = []

        def probe_lease():
            with worklog.open_work(self.f.path) as log:
                tokens.append(log.execute("SELECT lease_token FROM memory_jobs WHERE event_id=?",
                                          (event["event_id"],)).fetchone()[0])

        def judge(request):
            time.sleep(0.02)
            probe_lease()
            if request["candidate_index"] == 0:
                return "not-json"
            return reply(judge_json(event["uid"]))

        def draft(request):
            time.sleep(0.02)
            probe_lease()
            if request["candidate_index"] == 0:
                raise RuntimeError("backup needed")
            return reply(draft_json(event["uid"]))

        fake = Scripted(judge=judge, draft=draft)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        self.assertEqual(result["results"][0]["status"], "completed", result)
        self.assertEqual(fake.calls, [("judge", 0), ("judge", 1), ("draft", 0), ("draft", 1)])
        baseline = {"purpose", "stage", "candidate_index", "provider", "model", "timeout_ms", "messages",
                    "temperature", "max_output_tokens", "response_format", "event_id", "turn_id", "config_revision"}
        expected = baseline | {"account_scope_id", "group_scope_id", "remaining_ms"}
        for request in fake.requests:
            self.assertEqual(set(request), expected)
            self.assertEqual((request["account_scope_id"], request["group_scope_id"]), (self.account, self.room))
            self.assertIs(type(request["remaining_ms"]), int)
            self.assertGreater(request["remaining_ms"], 0)
            self.assertLessEqual(request["remaining_ms"], 5000)
            self.assertNotIn("lease_token", request)
            blob = json.dumps(request, ensure_ascii=False, default=str)
            for token in tokens:
                self.assertTrue(token)
                self.assertNotIn(token, blob)
        judged = [request for request in fake.requests if request["stage"] == "judge"]
        drafted = [request for request in fake.requests if request["stage"] == "draft"]
        self.assertLess(judged[1]["remaining_ms"], judged[0]["remaining_ms"])
        self.assertLess(drafted[1]["remaining_ms"], drafted[0]["remaining_ms"])


class AuthorizationGuardTests(Base):
    def test_account_revoked_during_judge_response_stops_consumption_and_keeps_usage(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000},
                      {"provider": "p4", "model": "m4", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            self.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.account,))
            return reply(judge_json(event["uid"]), prompt_tokens=11, completion_tokens=7)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "scope_unavailable")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "scope_unavailable"))
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})
        attempt = stages["judge"]["attempts"][-1]
        self.assertEqual(attempt["reason"], "scope_unavailable")
        self.assertEqual(attempt["usage"], {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})

    def test_group_revoked_during_draft_response_blocks_draft_and_keeps_stage_usage(self):
        event = self.enqueue()

        def judge(request):
            return reply(judge_json(event["uid"]), prompt_tokens=5, completion_tokens=2)

        def draft(request):
            self.world.execute("UPDATE groups SET enabled=0 WHERE scope_id=?", (self.room,))
            return reply(draft_json(event["uid"], term="不应落库草稿"), prompt_tokens=21, completion_tokens=9)

        fake = Scripted(judge=judge, draft=draft)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "scope_unavailable")
        self.assertEqual(fake.calls, [("judge", 0), ("draft", 0)])
        stages = job["stages"]
        self.assertEqual(stages["judge"]["status"], "ok")
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
        self.assertEqual((stages["draft"]["status"], stages["draft"]["reason"]), ("invalidated", "scope_unavailable"))
        self.assertEqual(stages["draft"]["usage"], {"prompt_tokens": 21, "completion_tokens": 9, "total_tokens": 30})
        self.assertEqual(stages["draft"]["attempts"][-1]["usage"],
                         {"prompt_tokens": 21, "completion_tokens": 9, "total_tokens": 30})

    def test_inactive_group_link_during_judge_response_stops_before_backup_or_draft(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            self.world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                               (self.account, self.room))
            return reply(judge_json(event["uid"]), prompt_tokens=6, completion_tokens=3)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "scope_unavailable")
        self.assertEqual(fake.calls, [("judge", 0)])
        self.assertEqual(job["stages"]["judge"]["usage"], {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9})

    def test_account_revoked_during_failed_judge_candidate_blocks_backup_positions(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000},
                      {"provider": "p3", "model": "m3", "timeout_ms": 1000}],
            "draft": [{"provider": "p4", "model": "m4", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            if request["candidate_index"] == 0:
                self.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.account,))
                raise TimeoutError("slow candidate")
            return never(request)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "scope_unavailable")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "scope_unavailable"))
        self.assertEqual([row["reason"] for row in stages["judge"]["attempts"]], ["timeout"])

    def test_owner_identity_rebind_during_judge_response_invalidates_before_adoption(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            self.world.execute("UPDATE accounts SET account_id='acct-rebound' WHERE scope_id=?", (self.account,))
            return reply(judge_json(event["uid"]), prompt_tokens=7, completion_tokens=2)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "identity_changed")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "identity_changed"))
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9})

    def test_audience_identity_rebind_during_draft_response_invalidates_before_draft(self):
        event = self.enqueue()

        def judge(request):
            return reply(judge_json(event["uid"]), prompt_tokens=3, completion_tokens=1)

        def draft(request):
            self.world.execute("UPDATE groups SET wx_group_id='room-rebound@chatroom' WHERE scope_id=?", (self.room,))
            return reply(draft_json(event["uid"], term="不应落库草稿"), prompt_tokens=8, completion_tokens=4)

        fake = Scripted(judge=judge, draft=draft)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "identity_changed")
        self.assertEqual(fake.calls, [("judge", 0), ("draft", 0)])
        stages = job["stages"]
        self.assertEqual(stages["judge"]["status"], "ok")
        self.assertEqual((stages["draft"]["status"], stages["draft"]["reason"]), ("invalidated", "identity_changed"))
        self.assertEqual(stages["draft"]["usage"], {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12})


class ConfigChangeGuardTests(Base):
    def test_rules_change_during_failed_judge_candidate_blocks_backup_positions(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000},
                      {"provider": "p3", "model": "m3", "timeout_ms": 1000}],
            "draft": [{"provider": "p4", "model": "m4", "timeout_ms": 1000},
                      {"provider": "p5", "model": "m5", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            if request["candidate_index"] == 0:
                self.configure(rules="只收录由本人明确说明且可复用的约定。")
                return reply("not-json", prompt_tokens=4, completion_tokens=1)
            return never(request)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "settings_changed")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "settings_changed"))
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5})
        self.assertEqual(stages["judge"]["attempts"][-1]["usage"],
                         {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5})

    def test_pause_during_timed_out_judge_candidate_does_not_try_remaining_positions(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            if request["candidate_index"] == 0:
                memory_drafts.set_paused(self.world, self.account, self.room, True, now=self.t0 + 1)
                raise TimeoutError("slow candidate")
            return never(request)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "settings_changed")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "settings_changed"))
        self.assertEqual([row["reason"] for row in stages["judge"]["attempts"]], ["timeout"])

    def test_disable_during_provider_error_does_not_try_remaining_positions(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            if request["candidate_index"] == 0:
                self.configure(enabled=False)
                raise RuntimeError("provider down")
            return never(request)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "settings_changed")
        self.assertEqual(fake.calls, [("judge", 0)])
        self.assertEqual(job["stages"]["judge"]["status"], "invalidated")
        self.assertEqual([row["reason"] for row in job["stages"]["judge"]["attempts"]], ["provider_error"])

    def test_params_change_during_invalid_draft_candidate_stops_backup_and_keeps_usage(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000}],
            "draft": [{"provider": "p2", "model": "m2", "timeout_ms": 1000},
                      {"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            return reply(judge_json(event["uid"]), prompt_tokens=5, completion_tokens=2)

        def draft(request):
            if request["candidate_index"] == 0:
                self.configure(params={"temperature": 0.2})
                return reply("not-json", prompt_tokens=21, completion_tokens=9)
            return never(request)

        fake = Scripted(judge=judge, draft=draft)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "settings_changed")
        self.assertEqual(fake.calls, [("judge", 0), ("draft", 0)])
        stages = job["stages"]
        self.assertEqual(stages["judge"]["status"], "ok")
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
        self.assertEqual((stages["draft"]["status"], stages["draft"]["reason"]), ("invalidated", "settings_changed"))
        self.assertEqual(stages["draft"]["usage"], {"prompt_tokens": 21, "completion_tokens": 9, "total_tokens": 30})


class ReliableEventGuardTests(Base):
    def test_receipt_no_longer_confirmed_during_judge_call_invalidates_before_adoption(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            self.world.execute("UPDATE runtime_receipts SET status='unknown' WHERE turn_id=?", (event["turn_id"],))
            return reply(judge_json(event["uid"]), prompt_tokens=8, completion_tokens=4)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "event_invalidated")
        self.assertEqual(fake.calls, [("judge", 0)])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "event_invalidated"))
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12})

    def test_turn_leaves_confirmed_during_draft_call_blocks_draft_creation(self):
        event = self.enqueue()

        def judge(request):
            return reply(judge_json(event["uid"]), prompt_tokens=6, completion_tokens=1)

        def draft(request):
            self.world.execute("UPDATE runtime_turns SET status='delivering' WHERE id=?", (event["turn_id"],))
            return reply(draft_json(event["uid"], term="不应落库草稿"), prompt_tokens=10, completion_tokens=6)

        fake = Scripted(judge=judge, draft=draft)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        job = self.assert_obsolete(event, result["results"][0], "obsolete", "event_invalidated")
        self.assertEqual(fake.calls, [("judge", 0), ("draft", 0)])
        stages = job["stages"]
        self.assertEqual(stages["judge"]["status"], "ok")
        self.assertEqual((stages["draft"]["status"], stages["draft"]["reason"]), ("invalidated", "event_invalidated"))
        self.assertEqual(stages["draft"]["usage"], {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16})


class LeaseGuardTests(Base):
    def _takeover(self, event, *, start_now, lease_ms=2000, deadline_ms=5000, b_judge, b_draft):
        later = start_now + lease_ms + 1
        idle = Scripted(judge=never, draft=never)
        expired = memory_drafts.process_pending(self.f.path, idle, now=later, lease_ms=lease_ms, deadline_ms=deadline_ms)
        self.assertEqual(expired["processed"], 0, expired)
        self.assertEqual(idle.calls, [])
        failed = self.job(event["event_id"])
        self.assertEqual((failed["status"], failed["reason"], failed["last_error"]),
                         ("failed", "lease_expired", "lease_expired"))
        memory_drafts.retry_job(self.world, self.account, self.room, event["event_id"], now=later + 1)
        other = Scripted(judge=b_judge, draft=b_draft)
        done = memory_drafts.process_pending(self.f.path, other, now=later + 2, lease_ms=lease_ms, deadline_ms=deadline_ms)
        self.assertEqual(done["processed"], 1, done)
        self.assertEqual(done["results"][0]["status"], "completed", done)
        return other, done["results"][0]

    def test_lease_generation_change_during_judge_call_stops_backup_and_keeps_new_result(self):
        self.configure(chains={
            "judge": [{"provider": "old-j0", "model": "m0", "timeout_ms": 1000},
                      {"provider": "old-j1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "old-j2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "old-d0", "model": "d0", "timeout_ms": 1000},
                      {"provider": "old-d1", "model": "d1", "timeout_ms": 1000}],
        })
        event = self.enqueue()
        taken = {"done": False, "other": None, "outcome": None}

        def new_judge(request):
            self.assertEqual(request["candidate_index"], 0)
            return reply(judge_json(event["uid"], claim="新租约的判断"), prompt_tokens=100, completion_tokens=20)

        def new_draft(request):
            self.assertEqual(request["candidate_index"], 0)
            return reply(draft_json(event["uid"], term="新租约草稿", meaning="新任务的正文"),
                         prompt_tokens=200, completion_tokens=30)

        def old_judge(request):
            if not taken["done"]:
                taken["done"] = True
                taken["other"], taken["outcome"] = self._takeover(
                    event, start_now=self.t0, b_judge=new_judge, b_draft=new_draft)
            return reply("not-json", prompt_tokens=4, completion_tokens=1)

        old = Scripted(judge=old_judge, draft=never)
        result = self.process(old, now=self.t0, lease_ms=2000, deadline_ms=5000)
        self.assertEqual((result["results"][0]["status"], result["results"][0].get("reason")), ("lost", "lease_lost"), result)
        self.assertEqual(old.calls, [("judge", 0)])
        self.assertEqual(taken["other"].calls, [("judge", 0), ("draft", 0)])
        final = self.job(event["event_id"])
        self.assertEqual((final["status"], final["reason"], final["draft_id"]),
                         ("completed", "draft_created", taken["outcome"]["draft_id"]))
        rows = self.draft_rows()
        self.assertEqual([row["id"] for row in rows], [taken["outcome"]["draft_id"]])
        draft = memory_drafts.read_draft(self.world, self.account, self.room, final["draft_id"])
        self.assertEqual(draft["content"]["items"][0]["fields"]["term"], "新租约草稿")
        stages = final["stages"]
        self.assertEqual(stages["judge"]["output"]["candidates"][0]["claim"], "新租约的判断")
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})
        self.assertEqual(stages["draft"]["usage"], {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230})
        self.assertNotIn("not-json", json.dumps(stages, ensure_ascii=False))

    def test_lease_generation_change_during_draft_call_stops_backup_and_keeps_new_draft(self):
        self.configure(chains={
            "judge": [{"provider": "old-j0", "model": "j0", "timeout_ms": 1000},
                      {"provider": "old-j1", "model": "j1", "timeout_ms": 1000}],
            "draft": [{"provider": "old-d0", "model": "d0", "timeout_ms": 1000},
                      {"provider": "old-d1", "model": "d1", "timeout_ms": 1000}],
        })
        event = self.enqueue()
        taken = {"done": False, "other": None, "outcome": None}

        def old_judge(request):
            return reply(judge_json(event["uid"], claim="旧判断仍可复用"), prompt_tokens=5, completion_tokens=2)

        def new_judge(request):
            return never(request)

        def new_draft(request):
            self.assertEqual(request["candidate_index"], 0)
            return reply(draft_json(event["uid"], term="新租约草稿", meaning="新任务的正文"),
                         prompt_tokens=200, completion_tokens=40)

        def old_draft(request):
            if not taken["done"]:
                taken["done"] = True
                taken["other"], taken["outcome"] = self._takeover(
                    event, start_now=self.t0, b_judge=new_judge, b_draft=new_draft)
            if request["candidate_index"] == 0:
                return reply("not-json", prompt_tokens=9, completion_tokens=3)
            return never(request)

        old = Scripted(judge=old_judge, draft=old_draft)
        result = self.process(old, now=self.t0, lease_ms=2000, deadline_ms=5000)
        self.assertEqual((result["results"][0]["status"], result["results"][0].get("reason")), ("lost", "lease_lost"), result)
        self.assertEqual(old.calls, [("judge", 0), ("draft", 0)])
        self.assertEqual(taken["other"].calls, [("draft", 0)])
        final = self.job(event["event_id"])
        self.assertEqual((final["status"], final["draft_id"]), ("completed", taken["outcome"]["draft_id"]))
        self.assertEqual([row["id"] for row in self.draft_rows()], [taken["outcome"]["draft_id"]])
        draft = memory_drafts.read_draft(self.world, self.account, self.room, final["draft_id"])
        self.assertEqual(draft["content"]["items"][0]["fields"]["term"], "新租约草稿")
        self.assertEqual(final["stages"]["judge"]["usage"],
                         {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
        self.assertEqual(final["stages"]["draft"]["usage"],
                         {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240})
        self.assertNotIn("not-json", json.dumps(final["stages"], ensure_ascii=False))

    def test_expired_lease_without_new_owner_marks_failed_and_stops_before_backup(self):
        self.configure(chains={
            "judge": [{"provider": "p1", "model": "m1", "timeout_ms": 1000},
                      {"provider": "p2", "model": "m2", "timeout_ms": 1000}],
            "draft": [{"provider": "p3", "model": "m3", "timeout_ms": 1000}],
        })
        event = self.enqueue()

        def judge(request):
            if request["candidate_index"] == 0:
                with worklog.open_work(self.f.path, write=True) as log:
                    log.execute("UPDATE memory_jobs SET lease_until_ms=? WHERE event_id=? AND status='running'",
                                (self.t0 - 1, event["event_id"]))
                return reply("not-json", prompt_tokens=4, completion_tokens=2)
            return never(request)

        fake = Scripted(judge=judge, draft=never)
        result = self.process(fake, now=self.t0, deadline_ms=5000)
        outcome = result["results"][0]
        self.assertEqual((outcome["status"], outcome["reason"]), ("lost", "lease_expired"), outcome)
        self.assertEqual(fake.calls, [("judge", 0)])
        job = self.job(event["event_id"])
        self.assertEqual((job["status"], job["reason"], job["last_error"], job["lease_token"], job["lease_until_ms"]),
                         ("failed", "lease_expired", "lease_expired", "", 0))
        self.assertEqual(self.draft_rows(), [])
        stages = job["stages"]
        self.assertEqual((stages["judge"]["status"], stages["judge"]["reason"]), ("invalidated", "lease_expired"))
        self.assertEqual(stages["judge"]["usage"], {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
