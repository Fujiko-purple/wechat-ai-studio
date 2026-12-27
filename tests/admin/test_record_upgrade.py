"""R3 管理台：记录升级模板的预览/提交/收件箱审批接口，临时合成库与 TestClient。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin import data_inbox
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"; PORT = 8889; BASE = "http://127.0.0.1:" + str(PORT)


def template_v1():
    return {"schema_version": 1, "name": "研发交接记录", "description": "记录研发交接与回滚", "fields": [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"min_len": 1, "max_len": 30}},
        {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对"]}},
        {"name": "legacy", "label": "旧流程", "type": "text", "required": False, "constraints": {"max_len": 30}},
    ]}


def template_v2():
    return {"schema_version": 1, "name": "研发交接记录", "description": "记录研发交接与回滚", "fields": [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"min_len": 1, "max_len": 20}},
        {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对", "已发布"]}},
        {"name": "approval_code", "label": "发布审批号", "type": "text", "required": True, "constraints": {"min_len": 2, "max_len": 20}},
        {"name": "reviewer", "label": "复核人", "type": "text", "required": False, "constraints": {"max_len": 30}},
        {"name": "ticket", "label": "工单号", "type": "text", "required": False, "constraints": {"max_len": 30}},
    ]}


class RecordUpgradeAdmin(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r3-admin-upgrade-"); self.dbpath = self.tmp / "world.db"; c = db.connect(self.dbpath); schema_world.init(c); self.gid = schema_world.ensure_global_scope(c)
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.group, "room@chatroom", "研发测试群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other@chatroom',?)", (TS,)); self.other = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.other, "other@chatroom", "别的群", TS, TS))
        c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要逐项核对回滚步骤',1000,?)", (self.group, TS))
        c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u2',?,'wxid_b','乙','text','外群私有原文不应外泄',1000,?)", (self.other, TS))
        c.close()
        raw = {"app": {"name": "test", "environment": "test", "timezone": "Asia/Shanghai"},
               "paths": {"world_db": str(self.dbpath), "index_db": str(self.tmp / "index.db")},
               "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]}}
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        self.client.get("/records"); self.csrf = self.client.cookies.get(CSRF_COOKIE)

    def tearDown(self):
        self.client.close()

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"Origin": BASE, CSRF_HEADER: self.csrf, "Accept": "application/json"})

    def api(self, action, **body):
        return self.post("/api/records/" + action, {"account": self.acct, "room": self.group, **body})

    def approve(self, pid, note="人工核对通过"):
        r = self.post("/inbox/" + str(pid) + "/approve", {"note": note}); self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _publish_template(self, definition, template_id=None, head=0):
        body = {"definition": definition, "expected_head": head}
        if template_id is not None: body["template_id"] = template_id
        r = self.api("template_preview", **body); self.assertEqual(r.status_code, 200, r.text)
        r = self.api("template_submit", preview_token=r.json()["preview_token"], rationale="建立字段模板", **body); self.assertEqual(r.status_code, 200, r.text)
        done = self.approve(r.json()["proposal_id"]); self.assertTrue(done["ok"], done)
        return done["detail"]["template_id"]

    def _create_record(self, tid, ver, values):
        r = self.api("record_create_submit", template_id=tid, template_version=ver, title="旧交接记录", summary="旧摘要", values=values, rationale="创建记录", evidence_msg_uids=["u1"])
        self.assertEqual(r.status_code, 200, r.text)
        done = self.approve(r.json()["proposal_id"]); self.assertTrue(done["ok"], done)
        return done["object_id"]

    def test_record_upgrade_admin_api_inbox_and_approval_revalidation(self):
        v1 = template_v1(); v2 = template_v2(); v3 = copy.deepcopy(v2); v3["fields"].append({"name": "signoff", "label": "签发人", "type": "text", "required": False, "constraints": {"max_len": 20}})
        v4 = copy.deepcopy(v3); v4["fields"].append({"name": "ticket_no", "label": "工单编号", "type": "text", "required": False, "constraints": {"max_len": 20}})
        tid = self._publish_template(v1)
        values1 = {"owner": "张三", "status": "已核对", "legacy": "旧流程内容"}
        values2 = {"owner": "李四", "status": "已发布", "approval_code": "REL-001"}
        rid = self._create_record(tid, 1, values1)
        # 既有来源中混入别群消息：HTTP 预览/收件箱都不得泄露其原文。
        c = db.connect(self.dbpath)
        c.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) VALUES(?,?,?,?,?)", (rid, "u2", "evidence", 1, TS))
        c.close()
        self._publish_template(v2, template_id=tid, head=1)
        got = self.api("record_get", record_id=rid).json()
        self.assertEqual((got["record"]["template_version"], got["template"]["head_version"], got["template"]["upgrade_available"]), (1, 2, True))
        # 普通更新接口不能改模板绑定。
        r = self.api("record_update_preview", record_id=rid, expected_version=1, fields={"template_version": 2}); self.assertEqual(r.status_code, 422, r.text); self.assertEqual(r.json()["code"], "unknown_record_field")
        r = self.api("record_update_submit", record_id=rid, expected_version=1, fields={"template_version": 2, "title": "绕过"}, rationale="绕过"); self.assertEqual(r.status_code, 422, r.text); self.assertEqual(r.json()["code"], "unknown_record_field")
        # 预览错误码。
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=1, target_template_version=1, values=values1); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "template_version_current")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=1, target_template_version=9, values=values2); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "template_version_stale")
        bad = dict(values2); bad.pop("approval_code")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=9, target_template_version=2, values=values2); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "version_conflict")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=1, target_template_version=2, values=bad); self.assertEqual(r.status_code, 422, r.text); self.assertEqual(r.json()["code"], "missing_required_value")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=1, target_template_version=2, values=dict(values2, legacy="残留旧值")); self.assertEqual(r.status_code, 422, r.text); self.assertEqual(r.json()["code"], "unknown_value_field")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=1, target_template_version=2, values=values2, evidence_msg_uids=["u2"]); self.assertEqual(r.status_code, 403, r.text); self.assertEqual(r.json()["code"], "evidence_scope_denied")
        # 合法预览：显式差异、来源、校验和。
        preview_body = dict(record_id=rid, expected_version=1, target_template_version=2, title="新交接记录", summary="新摘要", values=values2, evidence_msg_uids=["u1"])
        r = self.api("record_upgrade_preview", **preview_body); self.assertEqual(r.status_code, 200, r.text); pre = r.json()
        self.assertEqual((pre["action"], pre["record_action"], pre["expected_version"], pre["to_version"]), ("record_upgrade", "upgrade", 1, 2))
        self.assertEqual(pre["binding"], {"record_id": rid, "account_scope_id": self.acct, "group_scope_id": self.group, "template_id": tid, "from_template_version": 1, "to_template_version": 2})
        self.assertEqual((pre["template"]["from_version"], pre["template"]["to_version"], pre["template"]["status"], pre["template"]["target_is_head"]), (1, 2, "active", True))
        changes = {c["field"]: c for c in pre["changes"]}
        self.assertEqual((changes["template_version"]["from"], changes["template_version"]["to"]), (1, 2))
        self.assertEqual((changes["values.approval_code"]["status"], changes["values.approval_code"]["to"], changes["values.approval_code"]["label"]), ("added", "REL-001", "发布审批号"))
        self.assertEqual((changes["values.legacy"]["status"], changes["values.legacy"]["from"]), ("removed", "旧流程内容"))
        self.assertEqual(len(pre["preview_checksum"]), 64); self.assertEqual(pre["preview_token"], pre["preview_checksum"])
        self.assertEqual([s["msg_uid"] for s in pre["sources"]["provided"]], ["u1"])
        self.assertIn("上线交接要逐项核对回滚步骤", pre["sources"]["provided"][0]["excerpt"])
        self.assertEqual(pre["sources"]["restricted_existing"], 1)
        self.assertFalse(any(s["msg_uid"] == "u2" for s in pre["sources"]["existing"]))
        self.assertNotIn("外群私有原文不应外泄", json.dumps(pre, ensure_ascii=False))
        self.assertNotIn("外群私有原文不应外泄", json.dumps(pre, ensure_ascii=False))
        # 送审需要与当前内容一致的校验和。
        submit_body = dict(preview_body, rationale="升级到模板 v2 补审批号", actor="伪造管理员")
        r = self.api("record_upgrade_submit", **submit_body); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "preview_required")
        r = self.api("record_upgrade_submit", **submit_body, preview_checksum="f" * 64); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "preview_stale")
        # 非 ASCII 字符串/非字符串校验值不得让 hmac.compare_digest 抛 TypeError 变成 500。
        for bad_token in ("校验和不是ASCII", ["不是字符串"]):
            r = self.api("record_upgrade_submit", **submit_body, preview_checksum=bad_token)
            self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "preview_stale")
        tampered = dict(submit_body); tampered["title"] = "未预览的新标题"
        r = self.api("record_upgrade_submit", **tampered, preview_checksum=pre["preview_checksum"]); self.assertEqual(r.status_code, 409, r.text); self.assertEqual(r.json()["code"], "preview_stale")
        r = self.api("record_upgrade_submit", **submit_body, preview_checksum=pre["preview_checksum"]); self.assertEqual(r.status_code, 200, r.text); sub = r.json()
        self.assertTrue(sub["created"]); pid = sub["proposal_id"]; self.assertEqual((sub["kind"], sub["record_action"], sub["review_status"]), ("record", "upgrade", "pending"))
        r2 = self.api("record_upgrade_submit", **submit_body, preview_checksum=pre["preview_checksum"]); self.assertEqual(r2.status_code, 200, r2.text); self.assertFalse(r2.json()["created"]); self.assertEqual(r2.json()["proposal_id"], pid)
        # 管理台：待审列表、收件箱详情显示升级、版本变化、差异与来源。
        cat = self.api("catalog").json(); pending = {p["id"]: p for p in cat["pending"]}
        self.assertIn(pid, pending); self.assertEqual(pending[pid]["action_label"], "升级记录模板"); self.assertEqual(pending[pid]["status"], "pending")
        snap = data_inbox.detail(self.cfg, pid)
        self.assertEqual(snap["proposal"]["action_label"], "升级记录模板")
        self.assertEqual(snap["payload"]["kind"], "record_upgrade")
        self.assertEqual(snap["payload"]["record_upgrade"]["from_template_version"], 1); self.assertEqual(snap["payload"]["record_upgrade"]["to_template_version"], 2)
        pchanges = {c["field"]: c for c in snap["payload"]["changes"]}
        self.assertEqual((pchanges["template_version"]["old"], pchanges["template_version"]["new"]), ("1", "2"))
        self.assertIn("values.approval_code", pchanges); self.assertIn("values.legacy", pchanges)
        self.assertEqual((pchanges["values.approval_code"]["old"], pchanges["values.approval_code"]["new"]), ("（原无）", "REL-001"))
        self.assertEqual((pchanges["values.legacy"]["old"], pchanges["values.legacy"]["new"]), ("旧流程内容", "（清空）"))
        self.assertNotIn("values.reviewer", pchanges); self.assertNotIn("values.ticket", pchanges)
        self.assertTrue(any(e["msg_uid"] == "u1" for e in snap["evidence"]))
        html = self.client.get("/inbox/" + str(pid)).text
        for marker in ("升级记录模板", "模板版本", "发布审批号", "REL-001", "旧流程", "上线交接要逐项核对回滚步骤"):
            self.assertIn(marker, html)
        self.assertNotIn("外群私有原文不应外泄", html)
        self.assertNotIn("外群私有原文不应外泄", json.dumps(snap, ensure_ascii=False))
        # 从真实 inbox 审批入口批准：重验 scope（all_scope_ids 包含 account/group），审计与详情闭环。
        done = self.approve(pid)
        self.assertTrue(done["ok"], done); self.assertEqual(done["object_id"], rid)
        self.assertEqual((done["detail"]["record_upgrade"]["from_template_version"], done["detail"]["record_upgrade"]["to_template_version"]), (1, 2))
        ac = db.connect(self.dbpath)
        audit_actor = ac.execute("SELECT actor_id FROM audit_logs WHERE target_object_id=? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()[0]
        reviewed_by = ac.execute("SELECT reviewed_by FROM proposals WHERE id=?", (pid,)).fetchone()[0]
        ac.close()
        self.assertEqual((audit_actor, reviewed_by), ("owner", "owner"))
        got = self.api("record_get", record_id=rid).json()
        self.assertEqual((got["object"]["version"], got["record"]["template_version"], got["template"]["version"], got["template"]["is_current"], got["template"]["upgrade_available"]), (2, 2, 2, True, False))
        self.assertEqual(got["values"], values2); self.assertEqual((got["record"]["title"], got["record"]["summary"]), ("新交接记录", "新摘要"))
        hist = got["history"]; self.assertEqual(hist[0]["action"], "update_object")
        tv = [c for c in hist[0]["changes"] if c["field"] == "template_version"]
        self.assertEqual((tv[0]["from"], tv[0]["to"]), (1, 2))
        self.assertEqual(len(got["history"]), 2)
        cat = self.api("catalog").json(); row = [x for x in cat["records"] if x["id"] == rid][0]
        self.assertEqual((row["template_version"], row["title"], row["values"]["approval_code"]), (2, "新交接记录", "REL-001"))
        self.assertNotIn(pid, {p["id"] for p in cat["pending"]})
        # 模板再发新版后，旧的升级提案按目标版本重验为 conflict，不写对象；inbox 详情标冲突。
        self._publish_template(v3, template_id=tid, head=2)
        values3 = dict(values2, signoff="签发甲")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=2, target_template_version=3, title="新交接记录", summary="新摘要", values=values3, evidence_msg_uids=["u1"]); self.assertEqual(r.status_code, 200, r.text); p3 = r.json()
        b3 = dict(record_id=rid, expected_version=2, target_template_version=3, title="新交接记录", summary="新摘要", values=values3, evidence_msg_uids=["u1"], rationale="升级 v3", preview_checksum=p3["preview_checksum"])
        r = self.api("record_upgrade_submit", **b3); self.assertEqual(r.status_code, 200, r.text); pid3 = r.json()["proposal_id"]
        self._publish_template(v4, template_id=tid, head=3)
        snap3 = data_inbox.detail(self.cfg, pid3)
        self.assertIsNotNone(snap3["conflict"]); self.assertIn("v3", snap3["conflict"]["line"]); self.assertIn("v4", snap3["conflict"]["line"])
        inbox = data_inbox.inbox(self.cfg, page=1, page_size=50, view="pending")
        row3 = [x for x in inbox["rows"] if x["id"] == pid3][0]
        self.assertTrue(row3["conflict_line"]); self.assertFalse(row3["selectable"])
        done = self.approve(pid3)
        self.assertFalse(done["ok"]); self.assertEqual((done["outcome"], done["code"]), ("conflict", "template_version_conflict")); self.assertEqual(done["flash"]["kind"], "error")
        self.assertEqual(data_inbox.detail(self.cfg, pid3)["proposal"]["review_status"], "conflict")
        got = self.api("record_get", record_id=rid).json(); self.assertEqual((got["object"]["version"], got["record"]["template_version"]), (2, 2))
        # 按新 head v4 重新预览/送审后可从真实 inbox 正常批准。
        values4 = dict(values3, ticket_no="T-1")
        r = self.api("record_upgrade_preview", record_id=rid, expected_version=2, target_template_version=4, title="新交接记录", summary="新摘要", values=values4, evidence_msg_uids=["u1"]); self.assertEqual(r.status_code, 200, r.text); p4 = r.json()
        r = self.api("record_upgrade_submit", record_id=rid, expected_version=2, target_template_version=4, title="新交接记录", summary="新摘要", values=values4, evidence_msg_uids=["u1"], rationale="升级 v4", preview_checksum=p4["preview_checksum"]); self.assertEqual(r.status_code, 200, r.text)
        done = self.approve(r.json()["proposal_id"]); self.assertTrue(done["ok"], done)
        got = self.api("record_get", record_id=rid).json(); self.assertEqual((got["object"]["version"], got["record"]["template_version"], got["values"]["ticket_no"]), (3, 4, "T-1"))
        # 升级后普通受审更新仍可使用当前模板字段（不误伤旧路径）。
        r = self.api("record_update_submit", record_id=rid, expected_version=3, fields={"title": "升级后的普通修订", "values": values4}, rationale="普通修订", evidence_msg_uids=["u1"]); self.assertEqual(r.status_code, 200, r.text)
        done = self.approve(r.json()["proposal_id"]); self.assertTrue(done["ok"], done); self.assertEqual(done["detail"], {})
        got = self.api("record_get", record_id=rid).json(); self.assertEqual((got["object"]["version"], got["record"]["template_version"], got["record"]["title"]), (4, 4, "升级后的普通修订"))


if __name__ == "__main__":
    unittest.main()
