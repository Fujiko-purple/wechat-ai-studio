"""D1 返修：已授权管家分类工作稿经真实管理 API 读取时只追加一次工作库后缀。

唯一 world/index/worklog 都在临时合成目录；直接使用已授权分类工具生成工作稿，
再由真实 TestClient 走 catalog → preview → submit、跨群拒绝和预览令牌约束。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.curator import classification_tools
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"
PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)
RUN_ID = "run-classification-draft-path"


class ClassificationDraftPath(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="classification-draft-path-")
        self.db_path = self.tmp / "world.db"
        world = db.connect(self.db_path)
        self.world = world
        schema_world.init(world)
        self.gid = schema_world.ensure_global_scope(world)
        self.acct, self.group = self._binding("acct", "wxid_bot", "示例助手", "room@chatroom")
        self.other = self._group("other@chatroom", "另一个已授权群")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.other_scope = resolve_scope_set(self.gid, self.acct, self.other)
        cur = world.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('entity',?, 'active',1,?,?)", (self.group, TS, TS))
        self.object_id = int(cur.lastrowid)
        world.execute(
            "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) "
            "VALUES(?,?,?,?,?,?)",
            (self.object_id, self.group, "研发交接记录", "procedure", "研发", "发布前逐项核对交接与回滚步骤"),
        )
        world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
            "VALUES('u1',?,'wxid_a','甲','text','发布前先看交接清单',1000,?)",
            (self.group, TS),
        )
        world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
            "VALUES('u2',?,'wxid_b','乙','text','别群的交接资料',1000,?)",
            (self.other, TS),
        )
        world.execute(
            "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at) "
            "VALUES(?,'manual',?,'test','completed',?)", (RUN_ID, self.group, TS))
        self.defn = {
            "schema_version": 1, "name": "发布交接路径核验", "aliases": ["交接路径"],
            "definition": "发布前需要核对的交接事项", "include_when": "研发发布交接",
            "exclude_when": "日常值班", "positive_examples": ["发布前要核对什么"],
            "negative_examples": ["今晚谁值班"], "retrieval_terms": ["交接", "回滚"],
            "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [],
                      "any": ["交接"], "all": [], "none": ["排班"],
                      "include_refs": [], "exclude_ids": []},
        }
        self.review = {"confirmed": True, "positive_example": "发布前要核对交接清单吗？",
                       "negative_example": "今晚谁值班？"}
        made = classification_tools.call_tool(
            world, "propose_classification",
            {"definition": self.defn, "rationale": "根据本群交接材料提出分类草案",
             "evidence_msg_uids": ["u1"]},
            scope_set=self.scope, run_id=RUN_ID,
        )
        self.assertTrue(made.get("ok"), made)
        self.assertEqual((made["data"]["kind"], made["data"]["status"]), ("publish", "draft"))
        self.draft_id = made["data"]["draft_id"]
        world.close()
        self.world = None
        raw = {
            "app": {"name": "test", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.db_path), "index_db": str(self.tmp / "index.db")},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
        }
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        page = self.client.get("/views")
        self.assertEqual(page.status_code, 200)
        self.csrf = self.client.cookies.get(CSRF_COOKIE)
        self.assertTrue(self.csrf)

    def tearDown(self):
        self.client.close()
        if self.world is not None:
            self.world.close()

    def _binding(self, key, wxid, name, room):
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS))
        acct = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?)", (acct, key, wxid, name, TS, TS))
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS))
        group = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (group, room, name, TS, TS))
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
            "VALUES(?,?,'active',1,?)", (acct, group, TS))
        return acct, group

    def _group(self, room, name):
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS))
        group = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (group, room, name, TS, TS))
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
            "VALUES(?,?,'active',1,?)", (self.acct, group, TS))
        return group

    def post(self, path, body):
        return self.client.post(path, json=body, headers={
            "Origin": BASE, CSRF_HEADER: self.csrf, "Accept": "application/json",
        })

    def api(self, action, *, room=None, **body):
        return self.post("/api/views/" + action, {
            "account": self.acct, "room": self.group if room is None else room, **body,
        })

    def rows(self, sql, params=()):
        conn = db.connect(self.db_path, readonly=True)
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def assert_single_worklog_suffix(self):
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir() if p.name.endswith(".govern.db")),
            ["world.db.govern.db"],
        )
        self.assertFalse((self.tmp / "world.db.govern.db.govern.db").exists())
        self.assertFalse((self.tmp / "world.db.govern.db.govern.db.govern.db").exists())

    def test_authorized_draft_catalog_preview_submit_stays_on_single_worklog(self):
        catalog_response = self.api("classification_catalog")
        self.assertEqual(catalog_response.status_code, 200, catalog_response.text)
        catalog = catalog_response.json()
        self.assertTrue(catalog["schema_ready"])
        self.assertEqual(catalog["classes"], [])
        self.assertEqual([d["draft_id"] for d in catalog["drafts"]], [self.draft_id])
        listed = catalog["drafts"][0]
        self.assertEqual((listed["kind"], listed["status"], listed["base_version"]), ("publish", "draft", 0))
        self.assertEqual(self.rows("SELECT id FROM proposals"), [])

        preview_response = self.api("classification_preview", draft_id=self.draft_id)
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(preview["action"], "publish_classification")
        self.assertEqual(preview["source"], {"draft_id": self.draft_id})
        self.assertIsNone(preview["target_class_id"])
        self.assertEqual(preview["expected_head"], 0)
        self.assertEqual(preview["impact"]["total"], 1)
        self.assertEqual([int(m["object_id"]) for m in preview["impact"]["sample"]], [self.object_id])
        self.assertTrue(isinstance(preview["preview_token"], str) and preview["preview_token"])
        self.assertEqual(self.rows("SELECT id FROM proposals"), [])
        self.assertEqual(self.rows("SELECT class_id FROM semantic_classes"), [])
        self.assert_single_worklog_suffix()

        missing = self.api("classification_submit", draft_id=self.draft_id, review=self.review)
        self.assertEqual(missing.status_code, 409, missing.text)
        self.assertEqual(missing.json().get("code"), "preview_required")
        tampered = self.api("classification_submit", draft_id=self.draft_id,
                            preview_token=preview["preview_token"] + "0", review=self.review)
        self.assertEqual(tampered.status_code, 409, tampered.text)
        self.assertEqual(tampered.json().get("code"), "preview_stale")
        self.assertEqual(self.rows("SELECT id FROM proposals"), [])

        submitted_response = self.api(
            "classification_submit", draft_id=self.draft_id,
            preview_token=preview["preview_token"], review=self.review,
        )
        self.assertEqual(submitted_response.status_code, 200, submitted_response.text)
        submitted = submitted_response.json()
        self.assertTrue(submitted.get("created"), submitted)
        self.assertEqual(submitted.get("review_status"), "pending")
        proposal_id = int(submitted["proposal_id"])
        proposal_rows = self.rows(
            "SELECT id,run_id,action_type,review_status,payload_json FROM proposals WHERE id=?", (proposal_id,))
        self.assertEqual(len(proposal_rows), 1)
        proposal = proposal_rows[0]
        self.assertEqual((proposal["run_id"], proposal["action_type"], proposal["review_status"]),
                         (RUN_ID, "publish_classification", "pending"))
        payload = json.loads(proposal["payload_json"])
        self.assertEqual(payload["source"], {"draft_id": self.draft_id})
        self.assertEqual((payload["account_scope_id"], payload["group_scope_id"]), (self.acct, self.group))
        self.assertEqual(self.rows("SELECT class_id FROM semantic_classes"), [])
        self.assertEqual(self.rows("SELECT class_id FROM semantic_class_versions"), [])
        self.assertEqual(self.rows("SELECT id FROM audit_logs"), [])
        self.assert_single_worklog_suffix()
        draft_after = classification_tools.get_draft(str(self.db_path), self.scope, self.draft_id)
        self.assertIsNotNone(draft_after)
        self.assertEqual((draft_after["draft_id"], draft_after["status"]), (self.draft_id, "draft"))

    def test_cross_group_rejects_draft_preview_and_submit_without_leak_or_write(self):
        other_catalog = self.api("classification_catalog", room=self.other)
        self.assertEqual(other_catalog.status_code, 200, other_catalog.text)
        other_data = other_catalog.json()
        self.assertTrue(other_data["schema_ready"])
        self.assertEqual((other_data["classes"], other_data["drafts"]), ([], []))
        cross_preview = self.api("classification_preview", room=self.other, draft_id=self.draft_id)
        self.assertEqual(cross_preview.status_code, 404, cross_preview.text)
        self.assertNotIn(self.defn["definition"], cross_preview.text)
        self.assertNotIn("preview_token", cross_preview.json())

        authorized_preview = self.api("classification_preview", draft_id=self.draft_id)
        self.assertEqual(authorized_preview.status_code, 200, authorized_preview.text)
        token = authorized_preview.json()["preview_token"]
        cross_submit = self.api(
            "classification_submit", room=self.other, draft_id=self.draft_id,
            preview_token=token, review=self.review,
        )
        self.assertEqual(cross_submit.status_code, 404, cross_submit.text)
        self.assertNotIn("proposal_id", cross_submit.json())
        self.assertEqual(self.rows("SELECT id FROM proposals"), [])
        self.assertEqual(self.rows("SELECT class_id FROM semantic_classes"), [])
        self.assertEqual(
            [(d["draft_id"], d["status"]) for d in classification_tools.list_drafts(str(self.db_path), self.scope)],
            [(self.draft_id, "draft")],
        )
        self.assertEqual(classification_tools.list_drafts(str(self.db_path), self.other_scope), [])
        self.assert_single_worklog_suffix()

    def test_retire_and_restore_workdrafts_use_the_same_single_worklog(self):
        world = db.connect(self.db_path)
        try:
            preview = registry.publication_preview(
                world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                definition=self.defn, target_class_id=None, expected_head=0)
            submitted = registry.submit_publish(
                world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                definition=self.defn, target_class_id=None, expected_head=0,
                preview_token=preview["preview_token"], actor_id="test", rationale="核对工作稿路径",
                review=self.review)
            approved = approval.approve(
                world, submitted["proposal_id"],
                allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="test")
            self.assertEqual(approved.outcome, "success")
            class_id = int(approved.detail["class_id"])
            run_id = "run-classification-change-path"
            world.execute(
                "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at) "
                "VALUES(?,'manual',?,'test','completed',?)", (run_id, self.group, TS))
            retired = classification_tools.call_tool(
                world, "suggest_classification_change",
                {"mode": "retire", "class_id": class_id, "observed_version": 1,
                 "rationale": "旧规则不再适用"}, scope_set=self.scope, run_id=run_id)
            self.assertTrue(retired.get("ok"), retired)
            self.assertEqual(retired["data"]["kind"], "retire")
            retire_draft = retired["data"]["draft_id"]
        finally:
            world.close()

        retire_preview = self.api(
            "classification_retire_preview", class_id=class_id, expected_head=1, reason="旧规则不再适用")
        self.assertEqual(retire_preview.status_code, 200, retire_preview.text)
        retire_submit = self.api(
            "classification_submit", draft_id=retire_draft,
            preview_token=retire_preview.json()["preview_token"], rationale="人工核对后停用")
        self.assertEqual(retire_submit.status_code, 200, retire_submit.text)
        retire_pid = int(retire_submit.json()["proposal_id"])
        self.assertEqual(
            self.rows("SELECT run_id,action_type,review_status FROM proposals WHERE id=?", (retire_pid,)),
            [{"run_id": run_id, "action_type": "retire_classification", "review_status": "pending"}],
        )
        retired_ok = self.post(f"/inbox/{retire_pid}/approve", {"note": "人工核对停用影响后批准"})
        self.assertEqual(retired_ok.status_code, 200, retired_ok.text)
        self.assertTrue(retired_ok.json().get("ok"), retired_ok.text)
        self.assertEqual((retired_ok.json()["detail"]["status"], retired_ok.json()["detail"]["version"]),
                         ("retired", 2))

        world = db.connect(self.db_path)
        try:
            restored = classification_tools.call_tool(
                world, "suggest_classification_change",
                {"mode": "restore", "class_id": class_id, "observed_version": 2,
                 "restore_from_version": 1, "rationale": "恢复适用版本"},
                scope_set=self.scope, run_id=run_id)
            self.assertTrue(restored.get("ok"), restored)
            self.assertEqual(restored["data"]["kind"], "restore")
            restore_draft = restored["data"]["draft_id"]
        finally:
            world.close()

        restore_preview = self.api(
            "classification_restore_preview", class_id=class_id, source_version=1, expected_head=2)
        self.assertEqual(restore_preview.status_code, 200, restore_preview.text)
        restore_submit = self.api(
            "classification_submit", draft_id=restore_draft,
            preview_token=restore_preview.json()["preview_token"], review=self.review,
            rationale="人工核对后恢复历史定义")
        self.assertEqual(restore_submit.status_code, 200, restore_submit.text)
        restore_pid = int(restore_submit.json()["proposal_id"])
        self.assertEqual(
            self.rows("SELECT run_id,action_type,review_status FROM proposals WHERE id=?", (restore_pid,)),
            [{"run_id": run_id, "action_type": "publish_classification", "review_status": "pending"}],
        )
        self.assertEqual(
            self.rows(
                "SELECT v.status,sc.head_version FROM semantic_classes sc JOIN semantic_class_versions v "
                "ON v.class_id=sc.class_id AND v.version=sc.head_version WHERE sc.class_id=?", (class_id,)),
            [{"status": "retired", "head_version": 2}],
        )
        restored_ok = self.post(f"/inbox/{restore_pid}/approve", {"note": "人工核对历史定义后批准恢复"})
        self.assertEqual(restored_ok.status_code, 200, restored_ok.text)
        self.assertTrue(restored_ok.json().get("ok"), restored_ok.text)
        self.assertEqual((restored_ok.json()["detail"]["status"], restored_ok.json()["detail"]["version"]),
                         ("active", 3))
        self.assert_single_worklog_suffix()


if __name__ == "__main__":
    unittest.main()
