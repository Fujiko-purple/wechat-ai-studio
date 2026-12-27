"""R6 记忆工作稿只读治理预览回归：合成可靠确认→实际工作稿，隔离试查不联网不写库。"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]

from wxbot_studio.admin import data_memory_review
from wxbot_studio.admin.data_memory_review import MemoryReviewError, preview, recheck
from wxbot_studio.curator import drafts as curator_drafts
from wxbot_studio.curator import trials as curator_trials
from wxbot_studio.ontology import repo
from wxbot_studio.runtime import memory_drafts
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"
SRC_UID = "memreview-src-0001"
TRIGGER_UID = "memreview-trigger-0001"
BOT_UID = "memreview-bot-0001"
OTHER_UID = "memreview-other-0001"
FUTURE_UID = "memreview-future-0001"
SRC_CONTENT = "小林每周三负责整理群精华，资料放到群公告里。"
TRIGGER_CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"


class ReviewWorld:
    """最小合成世界库/派生索引/私有工作库，并生成一份真实记忆工作稿。"""

    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-review-")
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
                                 ("account", "acct-memreview", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-memreview", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "memreview@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "memreview@chatroom", "记忆测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-memreview", "stream-memreview", NOW))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "other-memreview@chatroom", TS))
        self.other_room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.other_room, "other-memreview@chatroom", "别的群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.other_room, TS))
        self._insert_message(BOT_UID, "wxid_bot", "示例助手", "机器人自己说：" + QUOTE, NOW - 1500)
        self._insert_message(SRC_UID, "wxid_alice", "小A", SRC_CONTENT, NOW - 1000)
        self._insert_message(TRIGGER_UID, "wxid_alice", "小A", TRIGGER_CONTENT, NOW)
        self._insert_message(FUTURE_UID, "wxid_alice", "小A", "之后才说的：" + QUOTE, NOW + 500)
        self._insert_message(OTHER_UID, "wxid_alice", "小A", SRC_CONTENT, NOW - 500, group=self.other_room)
        indexer.upsert_message_doc(self.index, msg_uid=SRC_UID, group_scope_id=self.room,
                                   ts_ms=NOW - 1000, content=SRC_CONTENT)
        indexer.upsert_message_doc(self.index, msg_uid=TRIGGER_UID, group_scope_id=self.room,
                                   ts_ms=NOW, content=TRIGGER_CONTENT)
        memory_drafts.configure(self.world, self.account, self.room, enabled=True, now=NOW - 5000)
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,1,'confirmed','',?,1,?,?)""",
            (self.account, self.room, TRIGGER_UID, "trace-memreview", NOW, NOW + 1))
        self.turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + TRIGGER_UID])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (self.turn_id, digest, "dk-memreview", NOW + 1))
        queued = memory_drafts.on_delivery_confirmed(self.world, self.turn_id, now=NOW + 2)
        assert queued["status"] == "queued", queued
        self.event_id = queued["event"]["event_id"]
        self.draft_id = None

    def _insert_message(self, uid, sender, sender_name, content, ts_ms, *, group=None):
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, group or self.room, sender, sender_name, "text", content, ts_ms, TS))

    def item(self, *, action="create_object", kind="meme", target=None, fields=None,
             evidence=None, reason="群内有明确约定，日后可复用。",
             positives=None, negatives=None):
        return {
            "action": action, "kind": kind, "target": target,
            "fields": fields if fields is not None else {
                "term": "小林整理群精华", "meaning": "每周三负责整理群精华"},
            "evidence": list(evidence or [SRC_UID]), "reason": reason,
            "positives": list(positives or ["小林整理群精华", "每周三负责整理群精华"]),
            "negatives": list(negatives or ["火星天气怎么样"]),
        }

    def make_draft(self, item=None, *, evidence=SRC_UID):
        spec = item or self.item()
        calls = []

        def fake(request):
            calls.append((request["stage"], request["candidate_index"]))
            if request["stage"] == "judge":
                text = json.dumps({
                    "useful": True, "skip_reason": "",
                    "candidates": [{"claim": "小林每周三负责整理群精华", "evidence": [evidence], "quote": QUOTE}],
                }, ensure_ascii=False)
            else:
                text = json.dumps({"items": [spec]}, ensure_ascii=False)
            return {"text": text}

        result = memory_drafts.process_pending(self.world_path, fake, now=NOW + 100,
                                               limit=1, deadline_ms=5000)
        assert result["results"][0]["status"] == "completed", result
        assert calls == [("judge", 0), ("draft", 0)], calls
        self.draft_id = result["results"][0]["draft_id"]
        return self.draft_id

    def edit_content(self, mutate):
        with worklog.open_work(self.world_path, write=True) as log:
            row = log.execute("SELECT content_json FROM memory_drafts WHERE id=?", (self.draft_id,)).fetchone()
            content = json.loads(row["content_json"])
            mutate(content)
            log.execute("UPDATE memory_drafts SET content_json=? WHERE id=?",
                        (json.dumps(content, ensure_ascii=False, allow_nan=False), self.draft_id))

    def source_for(self, uid, *, quote=QUOTE):
        row = self.world.execute("SELECT sender_wxid,sender_name,content,ts_ms FROM messages WHERE msg_uid=?", (uid,)).fetchone()
        return {"uid": uid, "sender_wxid": row["sender_wxid"], "sender_name": row["sender_name"][:80],
                "ts_ms": row["ts_ms"], "quote": quote,
                "content_digest": hashlib.sha256(row["content"].encode("utf-8")).hexdigest()}

    def replace_item_source(self, uid, *, quote=QUOTE):
        def apply(content):
            content["items"][0]["evidence"] = [uid]
            content["items"][0]["sources"] = [self.source_for(uid, quote=quote)]
        self.edit_content(apply)

    def snapshot(self):
        world_counts = [self.world.execute("SELECT count(*) FROM " + table).fetchone()[0]
                        for table in ("objects", "proposals", "audit_logs", "outbox_events",
                                      "object_sources", "messages", "runtime_turns")]
        index_counts = [self.index.execute("SELECT count(*) FROM " + table).fetchone()[0]
                        for table in ("chunks", "fts_chunks", "fts_messages")]
        with worklog.open_work(self.world_path) as log:
            work = {table: log.execute("SELECT count(*) FROM " + table).fetchone()[0]
                    for table in ("memory_drafts", "memory_jobs", "memory_events", "memory_audit",
                                  "memory_settings")}
            row = log.execute("SELECT content_json,status,updated_ms FROM memory_drafts WHERE id=?",
                              (self.draft_id,)).fetchone()
        return {"world_counts": world_counts, "index_counts": index_counts, "work_counts": work,
                "draft_row": (row["content_json"], row["status"], row["updated_ms"]),
                "world_changes": self.world.total_changes, "index_changes": self.index.total_changes}


class Base(unittest.TestCase):
    def setUp(self):
        self.f = ReviewWorld(self)
        self.draft_id = None
        self.token = None

    def ready(self, item=None, *, evidence=SRC_UID):
        self.draft_id = self.f.make_draft(item, evidence=evidence)
        return self.draft_id

    def preview(self, *, account=None, room=None, draft_id=None, item_index=0, **kwargs):
        with closing(db.connect(self.f.world_path, readonly=True)) as world, \
                closing(db.connect(self.f.index_path, readonly=True)) as index:
            return preview(world, index, self.f.account if account is None else account,
                           self.f.room if room is None else room,
                           self.f.draft_id if draft_id is None else draft_id, item_index, **kwargs)

    def recheck(self, preview_token, *, account=None, room=None, draft_id=None, item_index=0, **kwargs):
        with closing(db.connect(self.f.world_path, readonly=True)) as world, \
                closing(db.connect(self.f.index_path, readonly=True)) as index:
            return recheck(world, index, self.f.account if account is None else account,
                           self.f.room if room is None else room,
                           self.f.draft_id if draft_id is None else draft_id, item_index,
                           preview_token, **kwargs)

    def assert_review_error(self, code, call):
        with self.assertRaises(MemoryReviewError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class PreviewAndRecheckTests(Base):
    def test_preview_binds_actual_pending_draft_runs_trial_and_writes_nothing(self):
        self.ready()
        before = self.f.snapshot()
        real_prepare, real_recheck, real_compare = (
            curator_drafts.prepare, curator_drafts.recheck, curator_trials.compare)

        def no_model(*args, **kwargs):
            raise AssertionError("preview must not call models")

        with patch.object(curator_drafts, "prepare", wraps=real_prepare) as prepare_spy, \
                patch.object(curator_drafts, "recheck", wraps=real_recheck) as recheck_spy, \
                patch.object(curator_trials, "compare", wraps=real_compare) as compare_spy, \
                patch("wxbot_studio.llm.providers.OpenAICompatClient.complete", side_effect=no_model):
            result = self.preview()
            self.token = result["preview_token"]
            again = self.preview()
            check = self.recheck(self.token)
            self.assertEqual(prepare_spy.call_count, 3)
            self.assertEqual(recheck_spy.call_count, 3)
            self.assertEqual(compare_spy.call_count, 3)
        after = self.f.snapshot()
        self.assertEqual(after, before)
        self.assertEqual(again["preview_token"], self.token)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["scope"], {"account": self.f.account, "room": self.f.room})
        self.assertEqual(result["draft"], {
            "id": self.f.draft_id, "event_id": self.f.event_id, "turn_id": self.f.turn_id,
            "revision": 1, "status": "pending_review", "created_ms": NOW + 100,
            "updated_ms": NOW + 100,
        })
        self.assertEqual(result["item"], {"index": 0, "total": 1})
        display = result["display"]
        item = display["item"]
        self.assertEqual((item["action"], item["kind"], item["target"]), ("create_object", "meme", None))
        self.assertEqual(item["title"], "小林整理群精华")
        self.assertEqual(item["after"], {"term": "小林整理群精华", "meaning": "每周三负责整理群精华"})
        self.assertEqual(item["evidence"], [SRC_UID])
        self.assertEqual(item["positives"], ["小林整理群精华", "每周三负责整理群精华"])
        self.assertEqual(item["negatives"], ["火星天气怎么样"])
        self.assertEqual(len(item["sources"]), 1)
        source = item["sources"][0]
        self.assertEqual(set(source), {"uid", "sender", "ts_ms", "quote", "content_digest"})
        self.assertEqual((source["uid"], source["sender"], source["ts_ms"], source["quote"]),
                         (SRC_UID, "小A", NOW - 1000, QUOTE))
        self.assertEqual(source["content_digest"], hashlib.sha256(SRC_CONTENT.encode("utf-8")).hexdigest())
        trial = result["trial"]
        self.assertEqual(trial["status"], "ok")
        self.assertEqual(trial["before_ms"], NOW + 1)
        self.assertEqual(len(trial["cases"]), 3)
        self.assertEqual([(case["positive"], case["before"], case["after"]) for case in trial["cases"]],
                         [(True, False, True), (True, False, True), (False, False, False)])
        self.assertEqual(display["trial"]["status"], "ok")
        safe = json.dumps(display, ensure_ascii=False)
        for hidden in ("@示例助手", "chains", "receipt_digest", "trace_id", "settings_revision", "sender_wxid"):
            self.assertNotIn(hidden, safe)
        candidate = result["candidate"]
        self.assertEqual((candidate["action"], candidate["kind"], candidate["target"], candidate["base_version"]),
                         ("create_object", "meme", None, None))
        self.assertEqual(list(candidate["source_hashes"]), [SRC_UID])
        self.assertEqual(candidate["evidence"], [SRC_UID])
        self.assertEqual(candidate["payload"]["object_type"], "meme")
        self.assertEqual(candidate["payload"]["scope_id"], self.f.room)
        self.assertTrue(candidate["fingerprint"])
        self.assertEqual(candidate["preview_token"], self.token)
        self.assertEqual(candidate["trial"]["status"], "ok")
        self.assertEqual(set(candidate["sources"][0]),
                         {"uid", "sender_wxid", "sender_name", "ts_ms", "quote", "content_digest"})
        self.assertTrue(check["rechecked"])
        self.assertEqual(check["status"], "ok")
        self.assertEqual(check["preview_token"], self.token)
        self.assertEqual(check["candidate"]["fingerprint"], candidate["fingerprint"])
        self.assertEqual(check["display"]["item"], display["item"])
        self.assertEqual(check["trial"]["status"], "ok")
        self.assertEqual(self.f.snapshot(), before)

    def test_recheck_rejects_target_version_change(self):
        target = repo.create_object(self.f.world, "meme", self.f.room,
                                    {"term": "群精华整理", "meaning": "旧说明"})
        indexer.write_object_chunks(self.f.index, object_id=target, scope_id=self.f.room,
                                    header="群精华整理", body="旧说明")
        self.ready(self.f.item(action="update_object", target=target,
                               fields={"meaning": "每周三由小林整理群精华"}))
        first = self.preview()
        self.assertEqual(first["candidate"]["target"], target)
        self.assertEqual(first["candidate"]["base_version"], 1)
        self.assertIn(first["trial"]["status"], ("ok", "warning"))
        self.assertEqual(len(first["trial"]["cases"]), 3)
        self.assertEqual(repo.update_object(self.f.world, target, 1, {"meaning": "被人改过的说明"}), 2)
        self.assert_review_error("preview_stale", lambda: self.recheck(first["preview_token"]))
        stale_index = self.preview()
        self.assertEqual(stale_index["candidate"]["base_version"], 2)
        self.assertNotEqual(stale_index["preview_token"], first["preview_token"])
        self.assertEqual(stale_index["trial"]["status"], "unavailable")
        self.assertIs(stale_index["review_ready"], False)
        self.assertIn("未评分", stale_index["review_reason"])
        self.assert_review_error("trial_unavailable",
                                lambda: self.recheck(stale_index["preview_token"]))
        indexer.write_object_chunks(self.f.index, object_id=target, scope_id=self.f.room,
                                    header="群精华整理", body="每周三由小林整理群精华", source_version=2)
        fresh = self.preview()
        self.assertEqual(fresh["candidate"]["base_version"], 2)
        self.assertNotEqual(fresh["preview_token"], first["preview_token"])
        self.assertIn(fresh["trial"]["status"], ("ok", "warning"))
        self.assertIs(fresh["review_ready"], True)
        checked = self.recheck(fresh["preview_token"])
        self.assertTrue(checked["rechecked"])
        self.assertEqual(checked["candidate"]["base_version"], 2)
        self.assertEqual(checked["trial"]["status"], fresh["trial"]["status"])

    def test_server_draft_edit_and_raw_override_cannot_reuse_preview(self):
        self.ready()
        first = self.preview()
        token = first["preview_token"]
        with self.assertRaises(TypeError):
            self.preview(raw_item={"action": "create_object"})
        with self.assertRaises(TypeError):
            self.recheck(token, candidate={"action": "create_object"})
        def mutate(content):
            content["items"][0]["reason"] = "被改造过的理由"
        self.f.edit_content(mutate)
        self.assert_review_error("preview_stale", lambda: self.recheck(token))
        fresh = self.preview()
        self.assertNotEqual(fresh["preview_token"], token)
        self.assertEqual(fresh["display"]["item"]["reason"], "被改造过的理由")
        checked = self.recheck(fresh["preview_token"])
        self.assertEqual(checked["candidate"]["reason"], "被改造过的理由")

    def test_context_change_and_event_invalidation_are_rechecked(self):
        self.ready()
        first = self.preview()
        token = first["preview_token"]
        self.f._insert_message("memreview-inserted-0001", "wxid_alice", "小A", "插入到上下文里的新前文", NOW - 200)
        self.assert_review_error("preview_stale", lambda: self.recheck(token))
        fresh = self.preview()
        self.assertNotEqual(fresh["preview_token"], token)
        self.assertEqual(fresh["display"]["item"], first["display"]["item"])
        self.assertEqual(self.recheck(fresh["preview_token"])["candidate"]["fingerprint"],
                         first["candidate"]["fingerprint"])
        self.f.world.execute("UPDATE runtime_receipts SET status='unknown' WHERE turn_id=?", (self.f.turn_id,))
        self.assert_review_error("event_invalid", lambda: self.preview())
        self.assert_review_error("event_invalid", lambda: self.recheck(fresh["preview_token"]))

    def test_superseded_draft_is_rejected_by_preview_and_recheck(self):
        self.ready()
        first = self.preview()
        memory_drafts.supersede_draft(self.f.world, self.f.account, self.f.room, self.f.draft_id,
                                      reason="人工替换", now=NOW + 200)
        self.assert_review_error("draft_not_pending", lambda: self.preview())
        self.assert_review_error("draft_not_pending", lambda: self.recheck(first["preview_token"]))

    def test_scope_missing_draft_and_item_index_errors(self):
        self.ready()
        self.assert_review_error("scope_denied", lambda: self.preview(account=999999))
        self.assert_review_error("scope_denied", lambda: self.preview(room=999999))
        self.assert_review_error("draft_missing", lambda: self.preview(draft_id="mdr_missing"))
        self.assert_review_error("item_index_invalid", lambda: self.preview(item_index=9))
        self.assert_review_error("item_index_invalid", lambda: self.preview(item_index=-1))
        self.assert_review_error("item_index_invalid", lambda: self.preview(item_index=True))
        self.assert_review_error("preview_token_invalid", lambda: self.recheck(""))


    def test_trial_semantics_are_bound_and_unscored_cannot_be_rechecked(self):
        self.ready()
        with closing(db.connect(self.f.world_path, readonly=True)) as world, \
                closing(db.connect(self.f.index_path, readonly=True)) as index:
            good = preview(world, index, self.f.account, self.f.room, self.f.draft_id, 0)
            self.assertEqual(good["trial"]["status"], "ok")
            unscored = preview(world, None, self.f.account, self.f.room, self.f.draft_id, 0)
            self.assertEqual(unscored["trial"]["status"], "unavailable")
            self.assertNotEqual(unscored["preview_token"], good["preview_token"])
            self.assertIs(unscored.get("review_ready"), False)
            self.assertIs(unscored["candidate"].get("review_ready"), False)
            self.assertIn("未评分", unscored.get("review_reason", ""))
            self.assertIn("送审", unscored.get("review_reason", ""))
            self.assertIn("未评分", unscored.get("notice", ""))
            self.assert_review_error("preview_stale", lambda: recheck(
                world, None, self.f.account, self.f.room, self.f.draft_id, 0, good["preview_token"]))
            refused = self.assert_review_error("trial_unavailable", lambda: recheck(
                world, None, self.f.account, self.f.room, self.f.draft_id, 0, unscored["preview_token"]))
            self.assertIn("未评分", str(refused))
            self.assertIn("送审", str(refused))
            checked = recheck(world, index, self.f.account, self.f.room, self.f.draft_id, 0,
                              good["preview_token"])
            self.assertTrue(checked["rechecked"])
            self.assertIs(checked.get("review_ready"), True)
            self.assertEqual(checked["trial"]["status"], "ok")

    def test_trial_result_changes_invalidate_token_while_timing_is_excluded(self):
        self.ready()
        baseline = self.preview()
        token = baseline["preview_token"]
        self.assertIs(baseline.get("review_ready"), True)
        real_compare = curator_trials.compare

        def with_timings(*args, **kwargs):
            report = real_compare(*args, **kwargs)
            report["elapsed_ms"] = 4321
            report["timings"] = {"total_ms": 4321}
            for case in report["cases"]:
                case["elapsed_ms"] = 77
                case["duration_ms"] = 88
            return report

        with patch.object(curator_trials, "compare", side_effect=with_timings):
            same = self.preview()
        self.assertEqual(same["preview_token"], token)
        self.assertNotIn("elapsed_ms", json.dumps(same["display"]["trial"]))
        self.assertNotIn("duration_ms", json.dumps(same["display"]["trial"]))
        self.assertNotIn("elapsed_ms", json.dumps(same["candidate"]["trial"]))
        self.assertNotIn("duration_ms", json.dumps(same["candidate"]["trial"]))

        def changed_results(*args, **kwargs):
            report = real_compare(*args, **kwargs)
            report["status"] = "warning"
            report["summary"] = "试查题目结果发生变化，需重新核对。"
            report["cases"][0]["after"] = not report["cases"][0]["after"]
            report["cases"][0]["change"] = "不变"
            report["elapsed_ms"] = 999
            return report

        with patch.object(curator_trials, "compare", side_effect=changed_results):
            changed = self.preview()
            self.assertEqual(changed["trial"]["status"], "warning")
            self.assertNotEqual(changed["trial"]["cases"], baseline["trial"]["cases"])
            self.assertNotEqual(changed["preview_token"], token)
            self.assertIs(changed.get("review_ready"), True)
            self.assert_review_error("preview_stale", lambda: self.recheck(token))
            checked = self.recheck(changed["preview_token"])
            self.assertTrue(checked["rechecked"])
            self.assertEqual(checked["trial"]["status"], "warning")
            self.assertEqual(checked["trial"]["cases"][0]["after"],
                             changed["trial"]["cases"][0]["after"])

    def test_warning_trial_remains_viewable_and_recheckable(self):
        self.ready()
        real_compare = curator_trials.compare

        def warning(*args, **kwargs):
            report = real_compare(*args, **kwargs)
            report["status"] = "warning"
            report["summary"] = "正例存在未入选项，仍需人工核对。"
            return report

        with patch.object(curator_trials, "compare", side_effect=warning):
            result = self.preview()
            self.assertEqual(result["trial"]["status"], "warning")
            self.assertIs(result.get("review_ready"), True)
            self.assertEqual(result.get("review_reason", ""), "")
            self.assertEqual(result["display"]["trial"]["status"], "warning")
            checked = self.recheck(result["preview_token"])
            self.assertTrue(checked["rechecked"])
            self.assertEqual(checked["trial"]["status"], "warning")

    def test_non_ascii_and_malformed_preview_tokens_are_rejected_by_format(self):
        self.ready()
        token = self.preview()["preview_token"]
        malformed = ["预览令牌", token + "é", "mrv1:é", "not-a-token", "mrv1:" + "0" * 63,
                     "mrv1:" + "G" * 64, token.upper(), " " + token, b"mrv1:" + b"0" * 64]
        for bad in malformed:
            with self.subTest(token=bad):
                self.assert_review_error("preview_token_invalid", lambda bad=bad: self.recheck(bad))
        wrong = "mrv1:" + "0" * 64
        self.assertNotEqual(wrong, token)
        self.assert_review_error("preview_stale", lambda: self.recheck(wrong))
        self.assertTrue(self.recheck(token)["rechecked"])

class SourceBindingTests(Base):
    def test_bot_source_is_rejected(self):
        self.ready()
        self.f.replace_item_source(BOT_UID)
        self.assert_review_error("source_bot", lambda: self.preview())

    def test_cross_scope_source_is_rejected(self):
        self.ready()
        self.f.replace_item_source(OTHER_UID)
        self.assert_review_error("source_scope", lambda: self.preview())

    def test_later_and_out_of_context_sources_are_rejected(self):
        self.ready()
        self.f.replace_item_source(FUTURE_UID)
        self.assert_review_error("source_later", lambda: self.preview())
        self.f.replace_item_source(SRC_UID)
        def shrink(content):
            content["params"]["context_messages"] = 1
        self.f.edit_content(shrink)
        self.assert_review_error("source_not_in_context", lambda: self.preview())

    def test_source_digest_sender_name_and_time_changes_are_rejected(self):
        self.ready()
        self.f.world.execute("UPDATE messages SET content=? WHERE msg_uid=?", ("被改写的原话，不再有旧引文。", SRC_UID))
        self.assert_review_error("source_digest_changed", lambda: self.preview())
        self.f.world.execute("UPDATE messages SET content=? WHERE msg_uid=?", (SRC_CONTENT, SRC_UID))
        self.f.world.execute("UPDATE messages SET sender_wxid=? WHERE msg_uid=?", ("wxid_bob", SRC_UID))
        self.assert_review_error("source_sender_changed", lambda: self.preview())
        self.f.world.execute("UPDATE messages SET sender_wxid=? WHERE msg_uid=?", ("wxid_alice", SRC_UID))
        self.f.world.execute("UPDATE messages SET sender_name=? WHERE msg_uid=?", ("小B", SRC_UID))
        self.assert_review_error("source_sender_changed", lambda: self.preview())
        self.f.world.execute("UPDATE messages SET sender_name=? WHERE msg_uid=?", ("小A", SRC_UID))
        self.f.world.execute("UPDATE messages SET ts_ms=? WHERE msg_uid=?", (NOW - 900, SRC_UID))
        self.assert_review_error("source_time_changed", lambda: self.preview())
        self.f.world.execute("UPDATE messages SET ts_ms=? WHERE msg_uid=?", (NOW - 1000, SRC_UID))
        self.assertEqual(self.preview()["status"], "ok")

    def test_tampered_quote_and_evidence_mismatch_are_rejected(self):
        self.ready()
        self.f.replace_item_source(SRC_UID, quote="原话里不存在的引文")
        self.assert_review_error("source_quote_changed", lambda: self.preview())
        self.f.replace_item_source(SRC_UID)
        def mismatch(content):
            content["items"][0]["evidence"] = [BOT_UID]
        self.f.edit_content(mismatch)
        self.assert_review_error("evidence_mismatch", lambda: self.preview())


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
