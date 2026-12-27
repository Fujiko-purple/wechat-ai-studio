"""W2 管理台：/records 页面、模板/记录/分类结构 API、收件箱新提案类型。临时合成库，不启动真实服务。"""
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
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.ontology import approval, classification_registry as registry, scope_policy
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"; PORT = 8889; BASE = "http://127.0.0.1:" + str(PORT)


class RecordsAdmin(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-admin-"); self.dbpath = self.tmp / "world.db"; c = db.connect(self.dbpath); schema_world.init(c); self.gid = schema_world.ensure_global_scope(c)
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.group, "room@chatroom", "研发测试群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other@chatroom',?)", (TS,)); self.other = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.other, "other@chatroom", "别的群", TS, TS))
        c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前逐项核对交接与回滚步骤')", (self.group,))
        c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要逐项核对回滚步骤',1000,?)", (self.group, TS))
        self.c = c
        self._seed_classes(c)
        c.close()
        raw = {"app": {"name": "test", "environment": "test", "timezone": "Asia/Shanghai"},
               "paths": {"world_db": str(self.dbpath), "index_db": str(self.tmp / "index.db")},
               "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]}}
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        self.client.get("/records"); self.csrf = self.client.cookies.get(CSRF_COOKIE)

    def tearDown(self): self.client.close()

    def _seed_classes(self, c):
        # 使用正式发布服务准备两个激活类；本测试重点验证 /api/records 的结构调整接口。
        scope = scope_policy.resolve_scope_set(self.gid, self.acct, self.group)
        def defn(name, term):
            return {"schema_version": 1, "name": name, "aliases": [], "definition": name + "的边界", "include_when": "", "exclude_when": "", "positive_examples": ["例子A"], "negative_examples": ["例子B"], "retrieval_terms": [term], "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": [term], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}
        self.class_defs = [defn("交接类", "交接"), defn("回滚类", "回滚")]
        self.class_ids = []
        for d in self.class_defs:
            p = registry.publication_preview(c, scope, account_scope_id=self.acct, group_scope_id=self.group, definition=d, target_class_id=None, expected_head=0)
            s = registry.submit_publish(c, scope, account_scope_id=self.acct, group_scope_id=self.group, definition=d, target_class_id=None, expected_head=0, preview_token=p["preview_token"], rationale="种子分类", review={"confirmed": True, "positive_example": "交接核对什么", "negative_example": "今晚吃什么"})
            r = approval.approve(c, s["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="seed")
            self.assertEqual(r.outcome, "success", r); self.class_ids.append(r.detail["class_id"])

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"Origin": BASE, CSRF_HEADER: self.csrf, "Accept": "application/json"})

    def api(self, action, **body):
        return self.post("/api/records/" + action, {"account": self.acct, "room": self.group, **body})

    def approve(self, pid, note="人工核对通过"):
        r = self.post(f"/inbox/{pid}/approve", {"note": note}); self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _template(self, name="研发交接记录"):
        return {"schema_version": 1, "name": name, "description": "记录研发交接与回滚", "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"max_len": 30}},
            {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
            {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对"]}},
            {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False, "constraints": {"kinds": ["entity"]}},
            {"name": "checklist", "label": "检查项", "type": "list", "required": False, "constraints": {"item_type": "text", "max_items": 3, "max_len": 30}},
        ]}

    def _publish_template_api(self, definition, template_id=None, head=0):
        body = {"definition": definition, "expected_head": head}
        if template_id is not None: body["template_id"] = template_id
        r = self.api("template_preview", **body); self.assertEqual(r.status_code, 200, r.text); pre = r.json()
        r = self.api("template_submit", preview_token=pre["preview_token"], rationale="建立字段模板", **body); self.assertEqual(r.status_code, 200, r.text); sub = r.json()
        return sub

    def test_records_page_template_and_record_full_admin_flow(self):
        page = self.client.get("/records"); self.assertEqual(page.status_code, 200); html = page.text
        for marker in ("records.js", "records-scope", "通用记录", "字段模板", "分类合并与拆分", "新建记录提案", "字段与记录"):
            self.assertIn(marker, html)
        self.assertEqual(self.client.get("/records/1").status_code, 200)
        cat = self.api("catalog").json(); self.assertTrue(cat["schema_ready"]); self.assertEqual(cat["account_scope_id"], self.acct); self.assertEqual(cat["templates"], [])
        # 模板预览/提交/收件箱详情/批准。
        template = self._template(); sub = self._publish_template_api(template); pid = sub["proposal_id"]
        self.assertIn("字段模板", self.client.get("/inbox").text); self.assertIn("发布字段模板", self.client.get("/inbox").text)
        detail = self.client.get(f"/inbox/{pid}"); self.assertEqual(detail.status_code, 200); self.assertIn("字段模板定义", detail.text); self.assertIn("批准发布字段模板", detail.text); self.assertIn("不可变版本", detail.text)
        done = self.approve(pid); self.assertTrue(done["ok"]); self.assertEqual(done["flash"]["title"], "字段模板已发布"); tid = done["detail"]["template_id"]
        cat = self.api("catalog").json(); self.assertEqual((cat["templates"][0]["template_id"], cat["templates"][0]["head_version"], cat["templates"][0]["status"]), (tid, 1, "active"))
        # 新建记录：预览（各字段类型）→ 提交 → 收件箱批准 → 列表/详情可见。
        values = {"owner": "张三", "verified": True, "status": "已核对", "handover": 1, "checklist": ["核对备份", "通知值班"]}
        r = self.api("record_create_preview", template_id=tid, template_version=1, title="12月20日研发交接记录", summary="发布前交接", values=values); self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["fields"]["values"]["handover"], 1)
        r = self.api("record_create_submit", template_id=tid, template_version=1, title="12月20日研发交接记录", summary="发布前交接", values=values, rationale="创建研发交接通用记录", evidence_msg_uids=["u1"]); self.assertEqual(r.status_code, 200, r.text); created = r.json()
        self.assertTrue(created["created"]); rpid = created["proposal_id"]
        d2 = self.client.get(f"/inbox/{rpid}"); self.assertIn("新增内容", d2.text); self.assertIn("通用记录", d2.text)
        rec_done = self.approve(rpid); self.assertTrue(rec_done["ok"]); rid = rec_done["object_id"]
        cat = self.api("catalog").json(); self.assertEqual(len(cat["records"]), 1); row = cat["records"][0]
        self.assertEqual((row["id"], row["title"], row["template_id"], row["template_version"], row["status"]), (rid, "12月20日研发交接记录", tid, 1, "active"))
        self.assertEqual({f["name"]: f["value"] for f in row["fields"]}["handover"], 1)
        self.assertIn('data-initial-record="' + str(rid) + '"', self.client.get(f"/records/{rid}").text)
        got = self.api("record_get", record_id=rid).json(); self.assertEqual(got["object"]["version"], 1); self.assertEqual(got["values"]["owner"], "张三"); self.assertEqual(got["history"][0]["action"], "create_object")
        # 越权引用/字段缺失在 API 返回明确错误 code，且不写提案。
        badvals = dict(values, handover=999999)
        r = self.api("record_create_preview", template_id=tid, template_version=1, title="坏引用", summary="", values=badvals)
        self.assertEqual(r.status_code, 422); self.assertEqual(r.json()["code"], "object_ref_not_found")
        badvals = dict(values); badvals.pop("owner")
        r = self.api("record_create_preview", template_id=tid, template_version=1, title="缺字段", summary="", values=badvals)
        self.assertEqual(r.status_code, 422); self.assertEqual(r.json()["code"], "missing_required_value")
        # 编辑与归档都通过提案；旧版本保留。
        upd = {"title": "12月20日研发交接记录（已修订）", "values": dict(values, owner="李四")}
        r = self.api("record_update_preview", record_id=rid, expected_version=1, fields=upd); self.assertEqual(r.status_code, 200, r.text); self.assertEqual(r.json()["to_version"], 2)
        r = self.api("record_update_submit", record_id=rid, expected_version=1, fields=upd, rationale="更正负责人", evidence_msg_uids=["u1"]); self.assertEqual(r.status_code, 200, r.text); upid = r.json()["proposal_id"]
        updone = self.approve(upid); self.assertTrue(updone["ok"]); self.assertEqual(updone["detail"], {})
        got = self.api("record_get", record_id=rid).json(); self.assertEqual(got["object"]["version"], 2); self.assertEqual(got["values"]["owner"], "李四"); self.assertEqual(len(got["history"]), 2)
        r = self.api("record_update_submit", record_id=rid, expected_version=1, fields={"title": "过期"}, rationale="过期版本"); self.assertEqual(r.status_code, 409); self.assertEqual(r.json()["code"], "version_conflict")
        r = self.api("record_archive_preview", record_id=rid, expected_version=2); self.assertEqual(r.status_code, 200, r.text)
        r = self.api("record_archive_submit", record_id=rid, expected_version=2, rationale="交接结束归档"); self.assertEqual(r.status_code, 200, r.text); apid = r.json()["proposal_id"]
        done = self.approve(apid); self.assertTrue(done["ok"])
        got = self.api("record_get", record_id=rid).json(); self.assertTrue(got["read_only"]); self.assertEqual(got["object"]["status"], "archived"); self.assertEqual(got["values"]["owner"], "李四")
        cat = self.api("catalog").json(); self.assertEqual(cat["records"][0]["status"], "archived")
        # 模板 v2 / 停用 / 回退全部通过 API 生成受审提案；旧记录仍在 template_version 1。
        v2 = self._template("研发交接记录 v2"); v2["fields"].append({"name": "approval_code", "label": "审批号", "type": "text", "required": True, "constraints": {"max_len": 20}})
        sub2 = self._publish_template_api(v2, template_id=tid, head=1); self.assertTrue(sub2["created"]); self.assertTrue(self.approve(sub2["proposal_id"])["ok"])
        got = self.api("record_get", record_id=rid).json(); self.assertEqual(got["record"]["template_version"], 1); self.assertEqual(got["template"]["version"], 1)
        r = self.api("template_retire_preview", template_id=tid, expected_head=2); self.assertEqual(r.status_code, 200, r.text); rp = r.json()
        r = self.api("template_retire_submit", template_id=tid, expected_head=2, preview_token=rp["preview_token"], rationale="模板停用"); self.assertEqual(r.status_code, 200, r.text); rpid2 = r.json()["proposal_id"]
        detail = self.client.get(f"/inbox/{rpid2}"); self.assertIn("批准停用字段模板", detail.text)
        rd = self.approve(rpid2); self.assertEqual(rd["flash"]["title"], "字段模板已停用")
        r = self.api("template_revert_preview", template_id=tid, source_version=1, expected_head=3); self.assertEqual(r.status_code, 200, r.text); vp = r.json()
        r = self.api("template_revert_submit", template_id=tid, source_version=1, expected_head=3, preview_token=vp["preview_token"], rationale="回退到 v1 定义"); self.assertEqual(r.status_code, 200, r.text); rvid = r.json()["proposal_id"]
        rvd = self.approve(rvid); self.assertEqual(rvd["flash"]["title"], "字段模板已发布"); self.assertEqual(rvd["detail"]["version"], 4)
        cat = self.api("catalog").json(); self.assertEqual(cat["templates"][0]["head_version"], 4); self.assertEqual([f["name"] for f in cat["templates"][0]["definition"]["fields"]][-1], "checklist")

    def test_class_merge_split_admin_api_and_inbox_pages(self):
        c1, c2 = self.class_ids
        # 错误基线 409。
        r = self.api("classification_merge_preview", target_class_id=c1, source_class_ids=[c2], expected_heads={str(c1): 1, str(c2): 9})
        self.assertEqual(r.status_code, 409); self.assertEqual(r.json()["code"], "version_conflict")
        r = self.api("classification_merge_preview", target_class_id=c1, source_class_ids=[c2], expected_heads={str(c1): 1, str(c2): 1}); self.assertEqual(r.status_code, 200, r.text); mp = r.json()
        self.assertEqual(mp["operation"], "merge"); self.assertEqual(mp["definition_origin"], "suggested")
        edited = copy.deepcopy(mp["definition"]); edited["name"] = "研发交接总类"; edited["aliases"] = ["交接", "回滚"]; edited["retrieval_terms"] = ["交接", "回滚"]
        r = self.api("classification_merge_preview", target_class_id=c1, source_class_ids=[c2], expected_heads={str(c1): 1, str(c2): 1}, definition=edited); self.assertEqual(r.status_code, 200, r.text); mp2 = r.json()
        r = self.api("classification_merge_submit", target_class_id=c1, source_class_ids=[c2], expected_heads={str(c1): 1, str(c2): 1}, definition=mp2["definition"], preview_token=mp2["preview_token"], rationale="合并交接与回滚类")
        self.assertEqual(r.status_code, 200, r.text); mpid = r.json()["proposal_id"]
        detail = self.client.get(f"/inbox/{mpid}"); self.assertEqual(detail.status_code, 200); self.assertIn("分类合并影响", detail.text); self.assertIn("批准合并分类", detail.text); self.assertIn("合并后的目标定义", detail.text)
        md = self.approve(mpid); self.assertTrue(md["ok"]); self.assertEqual(md["flash"]["title"], "分类已合并"); self.assertEqual(md["detail"]["operation"], "merge")
        hist = self.api("classification_history", class_id=c2).json(); self.assertEqual(hist["class"]["status"], "retired"); self.assertEqual(hist["lineage"][0]["target_class_id"], c1)
        classes = self.api("catalog").json()["classes"]; self.assertEqual(sorted((c["class_id"], c["status"], c["head_version"]) for c in classes), [(c1, "active", 2), (c2, "retired", 2)])
        # 拆分：源类追加新版本，新类新稳定编号，血缘可查。
        src_def = copy.deepcopy(mp2["definition"]); src_def["match"]["any"] = ["交接"]
        new_defs = [{"schema_version": 1, "name": "交接记录类", "aliases": [], "definition": "交接记录", "include_when": "", "exclude_when": "", "positive_examples": [], "negative_examples": [], "retrieval_terms": ["交接"], "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": ["交接"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}},
                    {"schema_version": 1, "name": "回滚复核类", "aliases": [], "definition": "回滚复核", "include_when": "", "exclude_when": "", "positive_examples": [], "negative_examples": [], "retrieval_terms": ["回滚"], "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": ["回滚"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}]
        r = self.api("classification_split_preview", source_class_id=c1, expected_head=2, source_status="retired", source_definition=src_def, new_definitions=new_defs); self.assertEqual(r.status_code, 200, r.text); sp = r.json()
        self.assertEqual(sp["operation"], "split"); self.assertEqual(len(sp["new_definitions"]), 2)
        r = self.api("classification_split_submit", source_class_id=c1, expected_head=2, source_status="retired", source_definition=sp["source_definition"], new_definitions=sp["new_definitions"], preview_token=sp["preview_token"], rationale="交接与回滚复核拆为两个类")
        self.assertEqual(r.status_code, 200, r.text); spid = r.json()["proposal_id"]
        detail = self.client.get(f"/inbox/{spid}"); self.assertEqual(detail.status_code, 200); self.assertIn("分类拆分影响", detail.text); self.assertIn("批准拆分分类", detail.text); self.assertIn("拆分出的", detail.text)
        sd = self.approve(spid); self.assertTrue(sd["ok"]); self.assertEqual(sd["flash"]["title"], "分类已拆分"); new_ids = [c["class_id"] for c in sd["detail"]["new_classes"]]
        self.assertEqual(len(set(new_ids)), 2); self.assertTrue(all(i > c2 for i in new_ids))
        classes = self.api("catalog").json()["classes"]; by_id = {c["class_id"]: c for c in classes}
        self.assertEqual((by_id[c1]["status"], by_id[c1]["head_version"]), ("retired", 3))
        for nid, d in zip(new_ids, new_defs):
            self.assertEqual((by_id[nid]["status"], by_id[nid]["head_version"], by_id[nid]["definition"]["name"]), ("active", 1, d["name"]))
        h = self.api("classification_history", class_id=c1).json(); self.assertEqual([v["action"] for v in h["history"]], ["split", "merge", "publish"])
        self.assertEqual({l["target_class_id"] for l in h["lineage"] if l["operation"] == "split"}, set(new_ids))
        # 旧分类的版本/血缘与知识对象均保留；非法模板/记录输入返回 422 而非 500。
        r = self.api("template_preview", definition={"schema_version": 1, "name": "坏模板", "fields": [{"name": "a", "label": "A", "type": "script"}]}, expected_head=0)
        self.assertEqual(r.status_code, 422)
        r = self.api("record_create_preview", template_id=999999, template_version=1, title="x", summary="", values={}); self.assertEqual(r.status_code, 404)
        r = self.post("/api/records/catalog", {"account": 999999, "room": self.group}); self.assertIn(r.status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()
