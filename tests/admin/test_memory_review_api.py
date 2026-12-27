"""R6 管理台记忆单项核对 API：真实 TestClient、临时库与后台替身客户端。"""

from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.routers import internal as internal_router  # noqa: E402
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core import events  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.runtime import memory_drafts, memory_worker  # noqa: E402
from wxbot_studio.search import indexer  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world, worklog  # noqa: E402

PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)
NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-14T00:00:00Z"
SECRET = "sk-synthetic-api-review-secret-123456"
M1 = "apirev-src1"
M2 = "apirev-src2"
TRIGGER = "apirev-trigger"
QUOTE = "小林每周三负责整理群精华"
M1_TEXT = "小林每周三负责整理群精华，资料放到群公告里。"
M2_TEXT = "群公告写明：小林每周三负责整理群精华，资料放群公告。"


def _model_result(text):
    return SimpleNamespace(text=text, usage=SimpleNamespace(prompt_tokens=8, completion_tokens=5,
                           total_tokens=13, latency_ms=2), finish_reason="stop", temporary=False)


class DummyClient:
    def __init__(self, calls):
        self.calls = calls

    def complete(self, request):
        self.calls.append(request.purpose)
        payload = json.loads(request.messages[-1]["content"])
        if request.purpose == "screen":
            uid = payload["messages"][-1]["ref"]
            text = json.dumps({"useful": True, "skip_reason": "",
                               "candidates": [{"claim": "小林每周三负责整理群精华",
                                               "evidence": [uid], "quote": QUOTE}]}, ensure_ascii=False)
            return _model_result(text)
        if request.purpose == "curator":
            items = [
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "小林整理群精华", "meaning": "每周三负责整理群精华"},
                 "evidence": [M1], "reason": "群内有明确约定，日后可复用。",
                 "positives": ["小林整理群精华", "每周三负责整理群精华"],
                 "negatives": ["火星天气怎么样"]},
                {"action": "create_object", "kind": "meme", "target": None,
                 "fields": {"term": "周三资料群公告", "meaning": "资料放群公告"},
                 "evidence": [M2],
                 "reason": "固定资料位置，内部密钥 " + SECRET + " 不应展示。",
                 "positives": ["周三资料群公告", "资料放群公告"],
                 "negatives": ["火星天气怎么样"]},
            ]
            return _model_result(json.dumps({"items": items}, ensure_ascii=False))
        raise AssertionError("unexpected purpose " + str(request.purpose))


class ApiWorld:
    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-review-api-")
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
                                 ("account", "acct-api", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-api", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "apireview@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "apireview@chatroom", "API核对群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-apirev", "stream-apirev", NOW))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("account", "acct-other", TS))
        self.other_account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.other_account, "acct-other", "wxid_other_bot", "另一账号", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "other-apireview@chatroom", TS))
        self.other_room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.other_room, "other-apireview@chatroom", "别的群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.other_account, self.other_room, TS))
        for uid, sender, name, text, ts in (
            (M1, "wxid_alpha", "小A", M1_TEXT, NOW - 1000),
            (M2, "wxid_beta", "小B", M2_TEXT, NOW - 800),
            (TRIGGER, "wxid_alpha", "小A", "@示例助手 记住：" + M1_TEXT, NOW),
        ):
            self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, sender, name, "text", text, ts, TS))
            indexer.upsert_message_doc(self.index, msg_uid=uid, group_scope_id=self.room,
                                       ts_ms=ts, content=text)
        self.cfg = Config(raw={
            "app": {"name": "wxbot-review-api", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.world_path), "index_db": str(self.index_path)},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
            "llm": {"providers": [{
                "provider": "svc-api", "base_url": "http://127.0.0.1:18063/v1", "model_id": "api-model",
                "context_window": 8192, "max_output_tokens": 2048, "api_key": SECRET, "timeout_s": 60,
            }]},
        }, sources=(), base_dir=self.tmp)
        chains = {"judge": [{"provider": "svc-api", "model": "api-model", "timeout_ms": 20000}],
                  "draft": [{"provider": "svc-api", "model": "api-model", "timeout_ms": 20000}]}
        memory_drafts.configure(self.world, self.account, self.room, enabled=True, chains=chains,
                                now=NOW - 5000)
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,1,'confirmed','',?,1,?,?)""",
            (self.account, self.room, TRIGGER, "trace-apirev", NOW, NOW + 1))
        self.turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + TRIGGER])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (self.turn_id, digest, "dk-apirev", NOW + 1))
        queued = memory_drafts.on_delivery_confirmed(self.world, self.turn_id, now=NOW + 2)
        assert queued["status"] == "queued", queued
        self.draft_id = None

    def make_background_draft(self):
        calls = []
        worker = memory_worker.MemoryWorker(
            self.cfg, events.RuntimeLog(self.cfg), client_factory=lambda: DummyClient(calls),
            now=lambda: NOW + 100, idle_s=0.02, error_backoff_s=0.05,
            lease_ms=5000, deadline_ms=3000, reconcile_limit=5,
        )
        worker.start()
        try:
            deadline = time.monotonic() + 5
            drafts = []
            while time.monotonic() < deadline:
                drafts = memory_drafts.list_drafts(self.world, self.account, self.room)
                if drafts:
                    break
                time.sleep(0.02)
        finally:
            worker.close()
        self.calls = list(calls)
        assert len(drafts) == 1, drafts
        self.draft_id = drafts[0]["id"]
        return self.draft_id


class ApiBase(unittest.TestCase):
    def setUp(self):
        self.f = ApiWorld(self)
        self.draft_id = self.f.make_background_draft()
        self.policy = AdminSecurityPolicy.from_config(self.f.cfg)
        self.app = create_app(self.f.cfg, policy=self.policy)
        if not any(getattr(route, "path", None) == "/internal" for route in self.app.routes):
            self.app.include_router(internal_router.router)
        self.client = TestClient(self.app, base_url=BASE)
        self.addCleanup(self.client.close)

    def csrf(self):
        response = self.client.get("/internal")
        self.assertEqual(response.status_code, 200, response.text[:300])
        token = self.client.cookies.get(CSRF_COOKIE)
        self.assertTrue(token)
        return token

    def post_action(self, action, body):
        return self.client.post("/api/internal/" + action,
                                headers={"Origin": BASE, CSRF_HEADER: self.csrf()}, json=body)

    def ok(self, action, body):
        response = self.post_action(action, body)
        self.assertEqual(response.status_code, 200, response.text[:1000])
        return response.json()

    def inbox_approve(self, proposal_id, note="人工核对后批准"):
        return self.client.post("/inbox/" + str(proposal_id) + "/approve",
                                headers={"Origin": BASE, CSRF_HEADER: self.csrf()},
                                json={"note": note}, follow_redirects=False)

    def scope_body(self, **extra):
        return {"account": self.f.account, "room": self.f.room, "draft_id": self.draft_id, **extra}


class MemoryReviewApiTests(ApiBase):
    def test_e2e_receipt_background_draft_preview_submit_inbox_approve_and_item_links(self):
        self.assertFalse(self.app.state.memory_worker.status()["running"])
        self.assertEqual(self.f.calls, ["screen", "curator"])
        view = self.ok("memory_view", {"account": self.f.account, "room": self.f.room})["memory"]
        self.assertEqual(view["worker"]["running"], False)
        self.assertNotIn("待后台适配", json.dumps(view, ensure_ascii=False))
        self.assertNotIn("尚未接入", json.dumps(view, ensure_ascii=False))
        before = self.ok("memory_draft", {"account": self.f.account, "room": self.f.room,
                                         "draft_id": self.draft_id})
        self.assertEqual(before["draft"]["status"], "pending_review")
        self.assertEqual(len(before["items"]), 2)
        for row in before["items"]:
            self.assertIs(row["submitted"], False)
            self.assertIsNone(row["proposal_id"])
            self.assertIsNone(row["review_url"])
        self.assertNotIn(SECRET, json.dumps(before, ensure_ascii=False))
        self.assertIn("查看不会送审", before["notice"])
        self.assertIn("逐项预览、明确确认才生成待审提案", before["notice"])
        self.assertIn("批准另在收件箱进行", before["notice"])
        self.assertNotIn("本页不会送审", before["notice"])

        preview = self.ok("memory_review_preview", self.scope_body(item_index=0))
        token = preview["preview_token"]
        self.assertEqual(preview["status"], "ok")
        self.assertIs(preview["review_ready"], True)
        self.assertIn(preview["trial"]["status"], ("ok", "warning"))
        self.assertTrue(token.startswith("mrv1:"))
        self.assertEqual(preview["display"]["item"]["index"], 0)
        self.assertEqual(preview["display"]["item"]["total"], 2)
        self.assertEqual(preview["display"]["item"]["title"], "小林整理群精华")
        self.assertEqual(len(preview["display"]["item"]["sources"]), 1)
        self.assertIn(QUOTE, preview["display"]["item"]["sources"][0]["quote"])
        forbidden = {"candidate", "raw", "chains", "rules", "params", "owner", "audience",
                     "sender_wxid", "uid", "content_digest", "binding_digest",
                     "base_binding_digest", "event_id", "turn_id", "trace_id",
                     "receipt_digest", "usage", "event", "evidence"}
        def keys(value):
            if isinstance(value, dict):
                out = set(value)
                for child in value.values():
                    out |= keys(child)
                return out
            if isinstance(value, list):
                out = set()
                for child in value:
                    out |= keys(child)
                return out
            return set()
        self.assertEqual(keys(preview) & forbidden, set())
        self.assertNotIn(SECRET, json.dumps(preview, ensure_ascii=False))
        self.assertNotIn("wxid_", json.dumps(preview, ensure_ascii=False))
        secret_preview = self.ok("memory_review_preview", self.scope_body(item_index=1))
        secret_text = json.dumps(secret_preview, ensure_ascii=False)
        self.assertNotIn(SECRET, secret_text)
        self.assertNotIn("wxid_", secret_text)
        self.assertEqual(keys(secret_preview) & forbidden, set())

        for body in (self.scope_body(item_index=0, preview_token=token),
                     self.scope_body(item_index=0, preview_token=token, confirm=False)):
            response = self.post_action("memory_review_submit", body)
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.post_action("memory_review_preview",
                                          self.scope_body(item_index=0, extra=1)).status_code, 400)
        self.assertEqual(self.post_action("memory_review_submit",
                                          self.scope_body(item_index=0, preview_token=token,
                                                          confirm=True, draft={})).status_code, 400)
        denied = self.post_action("memory_review_preview",
                                  {"account": self.f.account, "room": self.f.other_room,
                                   "draft_id": self.draft_id, "item_index": 0})
        self.assertEqual(denied.status_code, 403, denied.text)
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
            self.assertEqual(world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 0)

        submit_body = self.scope_body(item_index=0, preview_token=token, confirm=True)
        first = self.ok("memory_review_submit", submit_body)
        pid = first["proposal_id"]
        self.assertIs(first["created"], True)
        self.assertIs(first["duplicate"], False)
        self.assertEqual(first["review_status"], "pending")
        self.assertEqual(first["review_url"], "/inbox/" + str(pid))
        self.assertEqual(first["item"]["index"], 0)
        second = self.ok("memory_review_submit", submit_body)
        self.assertEqual(second["proposal_id"], pid)
        self.assertIs(second["created"], False)
        self.assertIs(second["duplicate"], True)
        self.assertEqual(second["review_url"], "/inbox/" + str(pid))
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
            self.assertEqual(world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 1)
            self.assertEqual(world.execute("SELECT count(*) FROM objects").fetchone()[0], 0)

        after_submit = self.ok("memory_draft", {"account": self.f.account, "room": self.f.room,
                                               "draft_id": self.draft_id})
        self.assertEqual(after_submit["draft"]["status"], "pending_review")
        linked = after_submit["items"][0]
        self.assertIs(linked["submitted"], True)
        self.assertEqual(linked["proposal_id"], pid)
        self.assertEqual(linked["review_status"], "pending")
        self.assertEqual(linked["review_url"], "/inbox/" + str(pid))
        self.assertIs(after_submit["items"][1]["submitted"], False)
        self.assertIsNone(after_submit["items"][1]["review_url"])
        self.assertEqual(after_submit["approved_count"], 0)
        self.assertNotIn(SECRET, json.dumps(after_submit, ensure_ascii=False))

        approval = self.inbox_approve(pid)
        self.assertEqual(approval.status_code, 303, approval.text[:500])
        self.assertIn("result=success", approval.headers.get("location", ""))
        approved = self.ok("memory_draft", {"account": self.f.account, "room": self.f.room,
                                            "draft_id": self.draft_id})
        self.assertEqual(approved["draft"]["status"], "pending_review")
        self.assertEqual(approved["items"][0]["review_status"], "approved")
        self.assertIs(approved["items"][0]["approved"], True)
        self.assertEqual(approved["items"][0]["review_url"], "/inbox/" + str(pid))
        self.assertIs(approved["items"][1]["submitted"], False)
        self.assertEqual(approved["approved_count"], 1)
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM objects").fetchone()[0], 1)
        replay = self.ok("memory_review_submit", submit_body)
        self.assertEqual(replay["proposal_id"], pid)
        self.assertEqual(replay["review_status"], "approved")
        self.assertIs(replay["created"], False)
        self.assertIs(replay["duplicate"], True)
        wrong_item = self.post_action("memory_review_submit",
                                      self.scope_body(item_index=1, preview_token=token, confirm=True))
        self.assertEqual(wrong_item.status_code, 409, wrong_item.text)
        self.assertEqual(wrong_item.json()["code"], "preview_stale")

    def test_unknown_fields_incomplete_confirm_bad_token_scope_and_conflict_are_rejected(self):
        preview = self.ok("memory_review_preview", self.scope_body(item_index=0))
        token = preview["preview_token"]
        bad_requests = [
            ("memory_review_preview", self.scope_body(item_index=0, extra=True), 400),
            ("memory_review_preview", {"account": self.f.account, "room": self.f.room,
                                       "draft_id": self.draft_id}, 400),
            ("memory_review_preview", self.scope_body(item_index=True), 400),
            ("memory_review_preview", self.scope_body(item_index=99), 404),
            ("memory_review_preview", {"account": self.f.account, "room": self.f.other_room,
                                       "draft_id": self.draft_id, "item_index": 0}, 403),
            ("memory_review_preview", {"account": self.f.other_account, "room": self.f.other_room,
                                       "draft_id": self.draft_id, "item_index": 0}, 404),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token=token), 400),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token=token,
                                                      confirm=False), 400),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token=token,
                                                      confirm=1), 400),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token=token,
                                                      confirm=True, owner="x"), 400),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token="",
                                                      confirm=True), 422),
            ("memory_review_submit", self.scope_body(item_index=0, preview_token="预览令牌",
                                                      confirm=True), 422),
        ]
        for action, body, expected in bad_requests:
            with self.subTest(action=action, body=body):
                response = self.post_action(action, body)
                self.assertEqual(response.status_code, expected, response.text[:500])
                payload = response.json()
                text = response.text
                for leaked in ("Traceback", "MemoryReviewError", "sqlite3", str(self.f.tmp),
                               "candidate", SECRET):
                    self.assertNotIn(leaked, text)
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
            self.assertEqual(world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 0)

        with worklog.open_work(self.f.world_path, write=True) as log:
            row = log.execute("SELECT content_json FROM memory_drafts WHERE id=?", (self.draft_id,)).fetchone()
            content = json.loads(row["content_json"])
            content["items"][0]["reason"] = "预览后被并发改过的理由"
            log.execute("UPDATE memory_drafts SET content_json=? WHERE id=?",
                        (json.dumps(content, ensure_ascii=False), self.draft_id))
        conflict = self.post_action("memory_review_submit",
                                    self.scope_body(item_index=0, preview_token=token, confirm=True))
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["code"], "preview_stale")
        self.assertNotIn("工作稿被并发", conflict.text)
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
            self.assertEqual(world.execute("SELECT count(*) FROM curator_runs").fetchone()[0], 0)

    def test_corrupt_draft_and_unlinked_items_never_report_false_success(self):
        unlinked = self.ok("memory_draft", {"account": self.f.account, "room": self.f.room,
                                           "draft_id": self.draft_id})
        self.assertEqual(unlinked["approved_count"], 0)
        self.assertTrue(all(not row["submitted"] and row["review_url"] is None
                            for row in unlinked["items"]))
        with worklog.open_work(self.f.world_path, write=True) as log:
            log.execute("UPDATE memory_drafts SET content_json=? WHERE id=?",
                        ("{\"broken\":", self.draft_id))
        for action, body in (
            ("memory_draft", {"account": self.f.account, "room": self.f.room,
                               "draft_id": self.draft_id}),
            ("memory_review_preview", self.scope_body(item_index=0)),
        ):
            response = self.post_action(action, body)
            self.assertGreaterEqual(response.status_code, 400, response.text)
            self.assertLess(response.status_code, 500, response.text)
            text = response.text
            for leaked in ("Expecting", "JSONDecodeError", "Traceback", str(self.f.tmp), SECRET):
                self.assertNotIn(leaked, text)

    def test_memory_view_reports_real_bounded_worker_status_and_retry_is_queue_only(self):
        self.assertFalse(self.app.state.memory_worker.status()["running"])
        view = self.ok("memory_view", {"account": self.f.account, "room": self.f.room})["memory"]
        worker = view["worker"]
        self.assertIs(worker["available"], True)
        self.assertIs(worker["running"], False)
        self.assertIs(view["model_runtime"]["adapter_connected"], False)
        self.assertIs(view["model_runtime"]["measured_probe"], False)
        text = json.dumps(view, ensure_ascii=False)
        for stale in ("待后台适配", "尚未接入", "当前管理台不调用真实模型"):
            self.assertNotIn(stale, text)
        fake = {
            "running": True, "warning": "memory_worker_cycle_failed", "errors": 2,
            "cycles": 3, "processed": 4,
            "reconcile": {"status": "ok", "scanned": 5, "recorded": 1, "queued": 2,
                          "raw_exception": SECRET},
            "last_error": SECRET, "traceback": "sensitive",
        }
        with mock.patch.object(self.app.state.memory_worker, "status", return_value=fake):
            live = self.ok("memory_view", {"account": self.f.account, "room": self.f.room})["memory"]
        shown = live["worker"]
        self.assertIs(shown["running"], True)
        self.assertIs(live["model_runtime"]["adapter_connected"], True)
        self.assertIs(live["model_runtime"]["measured_probe"], False)
        self.assertEqual(shown["warning"], "memory_worker_cycle_failed")
        self.assertEqual((shown["errors"], shown["cycles"], shown["processed"]), (2, 3, 4))
        self.assertEqual(set(shown["reconcile"]), {"status", "scanned", "recorded", "queued"})
        self.assertEqual(shown["reconcile"]["scanned"], 5)
        self.assertNotIn(SECRET, json.dumps(live, ensure_ascii=False))
        self.assertNotIn("raw_exception", json.dumps(live, ensure_ascii=False))
        self.assertNotIn("traceback", json.dumps(live, ensure_ascii=False))

        status = view["status"]
        with closing(db.connect(self.f.world_path, readonly=True)) as world:
            owner, audience = worklog.identity(world, self.f.account, self.f.room)
        with worklog.open_work(self.f.world_path, write=True) as log:
            log.execute("""INSERT INTO memory_events(event_id,turn_id,owner,audience,account_scope_id,
                group_scope_id,completed_ms,version,part_count,trace_id,receipt_digest,payload_json,created_ms)
                VALUES(?,?,?,?,?,?,?,1,1,'trace-failed','rd-failed','{}',?)""",
                ("api-failed-event", 9001, owner, audience, self.f.account, self.f.room, NOW, NOW))
            log.execute("""INSERT INTO memory_jobs(event_id,turn_id,owner,audience,account_scope_id,
                group_scope_id,status,reason,settings_revision,signature,attempts,stages_json,last_error,
                draft_id,lease_token,lease_until_ms,created_ms,updated_ms)
                VALUES(?,?,?,?,?,?,'failed','synthetic_failure',?,?,1,'{}','synthetic_error',
                '','',0,?,?)""",
                ("api-failed-event", 9001, owner, audience, self.f.account, self.f.room,
                 status["revision"], status["signature"], NOW, NOW))
        with mock.patch.object(self.app.state.memory_worker, "start",
                               side_effect=AssertionError("retry must not start worker")), \
                mock.patch.object(memory_drafts, "process_pending",
                                  side_effect=AssertionError("retry must not process queue")):
            retried = self.ok("memory_retry", {"account": self.f.account, "room": self.f.room,
                                               "event_id": "api-failed-event", "confirm": True})
        self.assertIs(retried["retried"], True)
        self.assertIs(retried["queued_only"], True)
        self.assertIs(retried["model_invoked"], False)
        self.assertIn("不会立即调用模型", retried["notice"])
        for stale in ("尚未接入", "待后台适配"):
            self.assertNotIn(stale, retried["notice"])
        self.assertIs(retried["memory"]["worker"]["running"], False)
        self.assertFalse(self.app.state.memory_worker.status()["running"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
