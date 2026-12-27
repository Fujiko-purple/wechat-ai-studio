"""W1 管理台 API、审核列表/详情及设置：合成临时库，不启动真实服务。"""
from __future__ import annotations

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
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"; PORT = 8889; BASE = "http://127.0.0.1:" + str(PORT)


class ClassificationAdmin(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w1-admin-"); self.dbpath = self.tmp / "world.db"; c = db.connect(self.dbpath)
        schema_world.init(c); self.gid = schema_world.ensure_global_scope(c)
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前逐项核对交接与回滚步骤')", (self.group,))
        c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','发布前先看交接清单',1000,?)", (self.group, TS))
        c.close()
        raw = {"app": {"name": "test", "environment": "test", "timezone": "Asia/Shanghai"},
               "paths": {"world_db": str(self.dbpath), "index_db": str(self.tmp / "index.db")},
               "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]}}
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        self.client.get("/inbox"); self.csrf = self.client.cookies.get(CSRF_COOKIE)
        self.defn = {"schema_version": 1, "name": "发布交接", "aliases": ["上线交接"], "definition": "发布前需要核对的交接事项", "include_when": "研发发布交接", "exclude_when": "日常值班", "positive_examples": ["发布前要核对什么"], "negative_examples": ["今晚谁值班"], "retrieval_terms": ["交接", "回滚"], "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [], "any": ["交接"], "all": [], "none": ["排班"], "include_refs": [], "exclude_ids": []}}
        self.review = {"confirmed": True, "positive_example": "发布前要核对交接清单吗？", "negative_example": "今晚谁值班？"}

    def tearDown(self): self.client.close()

    def post(self, path, body, *, accept_json=True):
        h = {"Origin": BASE, CSRF_HEADER: self.csrf}
        if accept_json: h["Accept"] = "application/json"
        return self.client.post(path, json=body, headers=h)

    def api(self, action, **body): return self.post("/api/views/" + action, {"account": self.acct, "room": self.group, **body})

    def test_end_to_end_catalog_preview_submit_inbox_approve_settings_retire_restore(self):
        page = self.client.get("/views"); self.assertEqual(page.status_code, 200); self.assertIn("classification-workspace", page.text); self.assertIn("classifications.js", page.text); self.assertIn("分类发布", page.text)
        r = self.api("classification_catalog"); self.assertEqual(r.status_code, 200, r.text); data = r.json(); self.assertTrue(data["schema_ready"]); self.assertEqual(data["classes"], []); self.assertEqual(data["settings"]["epoch"], 0)
        r = self.api("classification_preview", definition=self.defn, expected_head=0); self.assertEqual(r.status_code, 200, r.text); p = r.json(); self.assertEqual(p["impact"]["total"], 1); self.assertIn("preview_token", p); self.assertTrue(p["unverified"])
        r = self.api("classification_submit", definition=self.defn, expected_head=0, preview_token=p["preview_token"], rationale="用于发布前后交接", review=self.review); self.assertEqual(r.status_code, 200, r.text); s = r.json(); self.assertTrue(s["created"]); pid = s["proposal_id"]
        # 列表和详情确实显示分类资源与影响，不把空 target 当新建对象。
        page = self.client.get("/inbox?view=open"); self.assertEqual(page.status_code, 200); self.assertIn("发布交接", page.text); self.assertIn("发布分类", page.text); self.assertNotIn("新建 成员", page.text)
        page = self.client.get(f"/inbox/{pid}"); self.assertEqual(page.status_code, 200); self.assertIn("分类定义", page.text); self.assertIn("分类发布影响", page.text); self.assertIn("批准发布分类", page.text)
        r = self.post(f"/inbox/{pid}/approve", {"note": "人工核对通过"}); self.assertEqual(r.status_code, 200, r.text); j = r.json(); self.assertTrue(j["ok"], j); self.assertEqual(j["detail"]["class_id"], 1); self.assertEqual(j["detail"]["version"], 1); self.assertFalse(j["detail"]["enabled"]); self.assertEqual(j["flash"]["title"], "分类已发布"); self.assertIn("尚未启用", j["flash"]["detail"])
        r = self.api("classification_catalog"); data = r.json(); self.assertEqual([(c["class_id"], c["head_version"], c["status"]) for c in data["classes"]], [(1, 1, "active")]); self.assertFalse(data["settings"]["enabled"])
        # 人工开启辅助，epoch 2；陈旧 epoch 409。
        r = self.api("classification_settings", enabled=True, expected_epoch=1, reason="开始本地验证"); self.assertEqual(r.status_code, 200, r.text); self.assertEqual(r.json()["epoch"], 2)
        r2 = self.api("classification_settings", enabled=False, expected_epoch=1); self.assertEqual(r2.status_code, 409)
        # 停用预览 + 提交 + 批准
        r = self.api("classification_retire_preview", class_id=1, expected_head=1, reason="旧规则"); self.assertEqual(r.status_code, 200, r.text); rp = r.json()
        r = self.api("classification_retire_submit", class_id=1, expected_head=1, preview_token=rp["preview_token"], rationale="旧规则不再适用"); self.assertEqual(r.status_code, 200, r.text); rj = r.json()
        r = self.post(f"/inbox/{rj['proposal_id']}/approve", {"note": "同意停用"}); self.assertEqual(r.status_code, 200, r.text); self.assertEqual(r.json()["flash"]["title"], "分类已停用"); self.assertEqual(r.json()["detail"]["status"], "retired")
        # 历史与恢复（新版本 v3，不复用旧号）
        h = self.api("classification_history", class_id=1).json(); self.assertEqual([v["version"] for v in h["history"]], [2, 1])
        r = self.api("classification_restore_preview", class_id=1, source_version=1, expected_head=2); self.assertEqual(r.status_code, 200, r.text); rp = r.json()
        r = self.api("classification_restore_submit", class_id=1, source_version=1, expected_head=2, definition=rp["definition"], preview_token=rp["preview_token"], rationale="恢复适用版本", review=self.review); self.assertEqual(r.status_code, 200, r.text); rs = r.json()
        r = self.post(f"/inbox/{rs['proposal_id']}/approve", {"note": "同意恢复"}); self.assertEqual(r.status_code, 200, r.text); self.assertEqual(r.json()["detail"]["version"], 3); self.assertEqual(r.json()["flash"]["title"], "分类已发布")
        h = self.api("classification_history", class_id=1).json(); self.assertEqual([(v["version"], v["status"], v["action"]) for v in h["history"]], [(3, "active", "restore"), (2, "retired", "retire"), (1, "active", "publish")])
        r = self.api("classification_preview", definition=self.defn, expected_head=0); self.assertEqual(r.status_code, 200)
        # 过期预期 head 的预览为 409，保留可读错误。
        r = self.api("classification_preview", definition=self.defn, target_class_id=1, expected_head=1); self.assertEqual(r.status_code, 409); self.assertIn("版本已变化", r.json()["error"])

    def test_invalid_admin_bodies_and_no_scope_leak(self):
        r = self.post("/api/views/classification_preview", {"account": 999999, "room": self.group, "definition": self.defn, "expected_head": 0}); self.assertEqual(r.status_code, 403)
        r = self.api("classification_preview", definition={**self.defn, "match": {**self.defn["match"], "sql": "drop table"}}, expected_head=0); self.assertEqual(r.status_code, 422); self.assertIn("不支持", r.json()["error"])
        r = self.api("classification_preview", definition="{bad", expected_head=0); self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()