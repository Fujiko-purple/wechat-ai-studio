"""W2：通用 record 进入群内动态视图（KINDS/查询/行/详情链接）与治理目录清点。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.curator import inventory, manifest, views
from wxbot_studio.ontology import approval, field_templates as ft, records
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"


class RecordViews(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-views-"); self.conn = db.connect(self.tmp / "world.db"); schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        c = self.conn; c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.group, "room@chatroom", "研发测试群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前核对交接与回滚')", (self.group,))
        c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要核对回滚步骤',1000,?)", (self.group, TS))
        self.scope_set = resolve_scope_set(self.gid, self.acct, self.group)
        tdef = {"schema_version": 1, "name": "研发交接记录", "description": "记录发布交接", "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"max_len": 30}},
            {"name": "rollback_note", "label": "回滚说明", "type": "text", "required": False, "constraints": {"max_len": 100}},
            {"name": "checklist", "label": "检查项", "type": "list", "required": False, "constraints": {"item_type": "text", "max_items": 3, "max_len": 30}},
        ]}
        pre = ft.publication_preview(c, self.scope_set, account_scope_id=self.acct, group_scope_id=self.group, definition=tdef, template_id=None, expected_head=0)
        sub = ft.submit_publish(c, self.scope_set, account_scope_id=self.acct, group_scope_id=self.group, definition=tdef, template_id=None, expected_head=0, preview_token=pre["preview_token"], rationale="x")
        tr = approval.approve(c, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(tr.outcome, "success")
        vals = {"owner": "张三", "rollback_note": "回滚步骤逐项确认", "checklist": ["核对备份", "通知值班"]}
        rs = records.submit_create(c, self.scope_set, account_scope_id=self.acct, group_scope_id=self.group, template_id=tr.detail["template_id"], template_version=1,
                                   title="12月20日研发交接记录", summary="发布前交接与回滚核对", values=vals, rationale="录入", evidence_msg_uids=["u1"])
        rr = approval.approve(c, rs["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(rr.outcome, "success")
        self.rid = rr.object_id

    def tearDown(self): self.conn.close()

    def test_views_registry_accepts_record_and_lists_queries_and_links(self):
        self.assertIn("record", views.KINDS); self.assertEqual(views.KINDS["record"], "记录")
        scope = manifest.authorize(self.conn, self.acct, self.group)
        definition = {"name": "通用记录视图", "layout": "list", "group_by": "none", "sort": "updated",
                      "fields": ["kind", "summary", "updated"], "match": {"kinds": ["record"], "any": ["交接"]}}
        normalized = views.normalize(definition)
        self.assertEqual(normalized["match"]["kinds"], ["record"])
        result = views.preview(self.conn, scope, normalized, query="")
        self.assertEqual(result["total"], 1)
        row = result["groups"][0]["rows"][0]
        self.assertEqual(row["id"], self.rid); self.assertEqual(row["title"], "12月20日研发交接记录")
        self.assertEqual(row["href"], f"/records?record_id={self.rid}")
        self.assertEqual(row["values"]["kind"], "记录")
        self.assertIn("发布前交接与回滚核对", row["values"]["summary"])
        self.assertIn("回滚步骤逐项确认", row["values"]["summary"])
        # 搜索词只在模板字段值中也能命中，并按记录行返回。
        searched = views.preview(self.conn, scope, normalized, query="回滚步骤")
        self.assertEqual(searched["total"], 1)
        self.assertEqual(searched["groups"][0]["rows"][0]["id"], self.rid)
        self.assertIn(searched["groups"][0]["rows"][0]["reason"], ("记录", "匹配 交接"))
        outside = views.preview(self.conn, scope, normalized, query="今晚吃什么")
        self.assertEqual(outside["total"], 0)
        self.assertEqual(views.members(self.conn, scope, normalized), {self.rid})
        # 仅 entity 的旧视图不因 record 进入候选而混入。
        only_entity = dict(definition); only_entity["match"] = {"kinds": ["entity"], "any": ["交接"]}
        e = views.preview(self.conn, scope, views.normalize(only_entity))
        self.assertEqual(e["total"], 1); self.assertEqual(e["groups"][0]["rows"][0]["id"], 1)
        # 治理目录清点：record 有名称、可检视字段、可检索，不因未知 kind 崩溃。
        inv = inventory.Inventory(self.conn, scope)
        item = inv.item(self.rid)
        self.assertEqual((item["kind"], item["name"]), ("record", "12月20日研发交接记录"))
        inspected = inv.inspect(self.rid)
        self.assertIn("values_json", inspected["fields"]); self.assertIn("回滚步骤逐项确认", inspected["fields"]["values_json"])
        self.assertIn(str(self.rid), [str(x["id"]) for x in inv.search("20日研发交接")])
        self.assertIn("record", inv.outline()["kinds"])


if __name__ == "__main__":
    unittest.main()
