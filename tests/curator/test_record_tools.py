"""W2：治理 Agent 的模板/记录工具只保存 pending 提案，不发布/不直接改正式对象。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.curator import record_tools as tools
from wxbot_studio.ontology import approval, field_templates as ft, records
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"


def _binding(c, key, wxid, room):
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS)); a = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (a, key, wxid, key, TS, TS))
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS)); g = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (g, room, room, TS, TS))
    c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (a, g, TS))
    return int(a), int(g)


class RecordTools(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-record-tools-"); self.conn = db.connect(self.tmp / "world.db"); schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = _binding(self.conn, "acct", "wx_bot", "room@chatroom")
        self.acct2, self.group2 = _binding(self.conn, "acct2", "wx_bot2", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group); self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,summary) VALUES(1,?,'研发交接记录','procedure','发布前核对交接')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(2,'entity',?,'active',1,?,?)", (self.group2, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,summary) VALUES(2,?,'别群记录','procedure','别群')", (self.group2,))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要核对回滚步骤',1000,?)", (self.group, TS))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u2',?,'wxid_b','乙','text','别的群交接',1000,?)", (self.group2, TS))
        self.definition = {"schema_version": 1, "name": "研发交接记录", "description": "记录发布交接", "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"max_len": 30}},
            {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
            {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对"]}},
            {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False, "constraints": {"kinds": ["entity"]}},
        ]}

    def tearDown(self): self.conn.close()

    def tool(self, name, args, scope=None):
        return tools.call_tool(self.conn, name, args, scope_set=scope or self.scope)

    def approve(self, pid):
        r = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group, self.acct2, self.group2], actor_id="admin")
        self.assertEqual(r.outcome, "success", r); return r

    def test_agent_can_read_propose_but_cannot_publish_or_write_directly(self):
        self.assertFalse(any(k in n for n in tools.TOOL_NAMES for k in ("approve", "publish", "settings")))
        self.assertEqual(self.tool("read_field_templates", {})["data"]["templates"], [])
        out = self.tool("propose_field_template", {"definition": self.definition, "rationale": "用模板记录研发交接", "evidence_msg_uids": ["u1"]})
        self.assertTrue(out["ok"], out); pid = out["data"]["proposal_id"]; self.assertTrue(out["data"]["created"])
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0], "pending")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM field_templates").fetchone()[0], 0)
        again = self.tool("propose_field_template", {"definition": self.definition, "rationale": "用模板记录研发交接", "evidence_msg_uids": ["u1"]})
        self.assertFalse(again["data"]["created"]); self.assertEqual(again["data"]["proposal_id"], pid)
        cross = self.tool("propose_field_template", {"definition": self.definition, "rationale": "x", "evidence_msg_uids": ["u2"]})
        self.assertEqual(cross["code"], "evidence_missing")
        bad = self.tool("propose_field_template", {"definition": {"schema_version": 1, "name": "x", "fields": [{"name": "a", "label": "A", "type": "script"}]}, "rationale": "x"})
        self.assertFalse(bad["ok"]); self.assertEqual(bad["code"], "schema_invalid")
        r = self.approve(pid); tid = r.detail["template_id"]
        listed = self.tool("read_field_templates", {}); self.assertTrue(listed["ok"]); self.assertEqual(listed["data"]["templates"][0]["template_id"], tid)
        self.assertEqual(self.tool("read_field_templates", {"template_id": tid}, scope=self.scope2)["code"], "not_found")
        # 记录草案：新建只进 pending；非法引用返回明确 code；跨群记录读不到。
        values = {"owner": "张三", "verified": True, "status": "已核对", "handover": 1}
        out = self.tool("propose_record", {"mode": "create", "template_id": tid, "template_version": 1, "title": "12月20日研发交接记录", "summary": "交接清单", "values": values, "rationale": "录入研发交接", "evidence_msg_uids": ["u1"]})
        self.assertTrue(out["ok"], out); rpid = out["data"]["proposal_id"]; self.assertEqual(out["data"]["review_status"], "pending")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
        bad = self.tool("propose_record", {"mode": "create", "template_id": tid, "template_version": 1, "title": "x", "summary": "", "values": dict(values, handover=2), "rationale": "跨群引用"})
        self.assertEqual(bad["code"], "object_ref_scope_denied")
        stale = self.tool("propose_record", {"mode": "create", "template_id": tid, "template_version": 9, "title": "x", "summary": "", "values": values, "rationale": "未知版本"})
        self.assertEqual(stale["code"], "template_version_unknown")
        self.assertEqual(self.tool("read_records", {})["data"]["records"], [])
        rr = self.approve(rpid); rid = rr.object_id
        got = self.tool("read_records", {"record_id": rid}); self.assertTrue(got["ok"]); rec = got["data"]["records"][0]
        self.assertEqual((rec["title"], rec["template_id"], rec["template_version"], rec["values"]["handover"]), ("12月20日研发交接记录", tid, 1, 1))
        self.assertEqual(self.tool("read_records", {"record_id": rid}, scope=self.scope2)["code"], "not_found")
        # 修改/归档工具由服务端读取 current version；批准前不改变正式记录。
        upd = self.tool("propose_record", {"mode": "update", "record_id": rid, "title": "更正标题", "values": dict(values, owner="李四"), "rationale": "更正负责人", "evidence_msg_uids": ["u1"]})
        self.assertTrue(upd["ok"], upd); self.assertEqual(self.conn.execute("SELECT title FROM records WHERE object_id=?", (rid,)).fetchone()[0], "12月20日研发交接记录")
        self.approve(upd["data"]["proposal_id"])
        self.assertEqual(self.tool("read_records", {"record_id": rid})["data"]["records"][0]["values"]["owner"], "李四")
        arc = self.tool("propose_record", {"mode": "archive", "record_id": rid, "rationale": "交接完成归档", "evidence_msg_uids": ["u1"]})
        self.assertTrue(arc["ok"], arc); self.assertEqual(self.conn.execute("SELECT status FROM objects WHERE id=?", (rid,)).fetchone()[0], "active")
        self.approve(arc["data"]["proposal_id"])
        self.assertEqual(self.conn.execute("SELECT status FROM objects WHERE id=?", (rid,)).fetchone()[0], "archived")
        self.assertTrue(self.tool("read_records", {"record_id": rid})["data"]["records"][0]["read_only"])
        # 模板停用/恢复建议只产生 pending；版本不符先拒绝。
        conflict = self.tool("suggest_field_template_change", {"mode": "retire", "template_id": tid, "observed_version": 9, "rationale": "停用"})
        self.assertEqual(conflict["code"], "version_conflict")
        ret = self.tool("suggest_field_template_change", {"mode": "retire", "template_id": tid, "observed_version": 1, "rationale": "模板换代"})
        self.assertTrue(ret["ok"], ret); self.approve(ret["data"]["proposal_id"])
        self.assertEqual(ft.get_template(self.conn, tid, self.acct, self.group)["status"], "retired")
        self.assertEqual([t["template_id"] for t in self.tool("read_field_templates", {"include_retired": False})["data"]["templates"]], [])
        rest = self.tool("suggest_field_template_change", {"mode": "restore", "template_id": tid, "observed_version": 2, "restore_from_version": 1, "rationale": "恢复 v1 定义"})
        self.assertTrue(rest["ok"], rest); self.approve(rest["data"]["proposal_id"])
        self.assertEqual(ft.get_template(self.conn, tid, self.acct, self.group)["head_version"], 3)
        self.assertEqual(self.tool("read_records", {}, scope=self.scope2)["data"]["records"], [])
        # 原有分类只读工具仍在同一 agent 分发中可用。
        cls_read = __import__("wxbot_studio.curator.classification_tools", fromlist=["call_tool"]).call_tool(self.conn, "read_classifications", {}, scope_set=self.scope)
        self.assertTrue(cls_read["ok"]); self.assertEqual(cls_read["data"]["classes"], [])


if __name__ == "__main__":
    unittest.main()
