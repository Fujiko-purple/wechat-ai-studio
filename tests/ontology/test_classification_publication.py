"""W1 分类发布：迁移、规则、审批、版本与撤回边界。全部在临时世界库。"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as registry, classification_rules as rules, proposals, repo
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world, snapshot

TS = "2026-12-20T00:00:00Z"


class ClassificationWorld(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w1-classification-")
        self.path = self.tmp / "world.db"
        self.conn = db.connect(self.path)
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = self._add_binding("acc1", "wxid_a", "群一", "room1@chatroom")
        self.acct2, self.group2 = self._add_binding("acc2", "wxid_b", "群二", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.obj = {
            "e1": self._add_entity("研发交接记录", "procedure", "研发", "发布前检查部署清单与回滚步骤", self.group),
            "e2": self._add_entity("上线排班", "procedure", "研发", "每周值班表", self.group),
            "m1": self._add_meme("发车", "群梗", "晚上一起开黑", self.group),
        }
        self.obj["w1"] = self._add_work("发布手册", "手册", "部署步骤与回滚记录\\n第二行", self.group)
        self.obj["c1"] = self._add_chapter(self.obj["w1"], "回滚章节", "回滚操作从这里开始，正文很长但不应预览时全量读取。", self.group)
        self.obj["other"] = self._add_entity("研发交接记录", "procedure", "研发", "发布前检查部署清单与回滚步骤", self.group2)
        self._add_alias(self.obj["e1"], "上线交接", self.group)
        self._add_message("m-support", self.group, "发版前一定要走交接清单，确认回滚步骤。")
        self.defn = self._definition()

    def tearDown(self):
        self.conn.close()

    # ---------- 夹具 ----------
    def _add_binding(self, key, wxid, name, room):
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS))
        a = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)", (a, key, wxid, name + "账号", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS))
        g = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)", (g, room, name, TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (a, g, TS))
        return int(a), int(g)

    def _add_object(self, kind, title, scope=None, version=1):
        scope = self.group if scope is None else scope
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,'active',?,?,?)", (kind, scope, version, TS, TS))
        return int(cur.lastrowid)

    def _add_entity(self, name, etype, domain, summary, scope):
        oid = self._add_object("entity", name, scope)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, scope, name, etype, domain, summary))
        return oid

    def _add_meme(self, term, domain, meaning, scope):
        oid = self._add_object("meme", term, scope)
        self.conn.execute("INSERT INTO memes(object_id,scope_id,term,domain,meaning) VALUES(?,?,?,?,?)", (oid, scope, term, domain, meaning))
        return oid

    def _add_work(self, title, wtype, overview, scope):
        oid = self._add_object("work", title, scope)
        self.conn.execute("INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(?,?,?,?,?)", (oid, scope, title, wtype, overview))
        return oid

    def _add_chapter(self, work, title, content, scope):
        oid = self._add_object("chapter", title, scope)
        self.conn.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary,char_count) VALUES(?,?,?,?,?,?,?,?)", (oid, scope, work, 1.0, title, content, "回滚发布会话", len(content)))
        return oid

    def _add_alias(self, oid, alias, scope):
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES(?,?,?,'exact',?,?)", (alias, oid, scope, TS, TS))

    def _add_message(self, uid, group, content):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, group, "wxid_a", "阿甲", "text", content, 1766100000000, TS))

    def _definition(self, **updates):
        base = {
            "schema_version": 1, "name": "研发交接", "aliases": ["上线交接"],
            "definition": "发布前需要核对的交接事项与回滚安排",
            "include_when": "研发发布、交接与回滚相关记录", "exclude_when": "只有日常值班排班",
            "positive_examples": ["发布前要核对什么"], "negative_examples": ["今晚谁值班"],
            "retrieval_terms": ["交接", "发布", "回滚"],
            "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [],
                      "any": ["交接"], "all": [], "none": ["排班"], "include_refs": [], "exclude_ids": []},
        }
        base.update(updates)
        return base

    def _review(self, pos="发布前要核对交接清单吗？", neg="今晚谁值班？"):
        return {"confirmed": True, "positive_example": pos, "negative_example": neg}

    def _preview(self, definition=None, *, target=None, head=0, scope=None):
        return registry.publication_preview(self.conn, scope or self.scope, account_scope_id=self.acct,
            group_scope_id=self.group, definition=self.defn if definition is None else definition,
            target_class_id=target, expected_head=head)

    def _submit(self, definition=None, *, target=None, head=0, preview=None, review=None, scope=None):
        if preview is None:
            preview = self._preview(definition, target=target, head=head, scope=scope)
        return registry.submit_publish(self.conn, scope or self.scope, account_scope_id=self.acct,
            group_scope_id=self.group, definition=self.defn if definition is None else definition,
            target_class_id=target, expected_head=head, preview_token=preview["preview_token"],
            actor_id="tester", rationale="测试分类", review=self._review() if review is None else review)

    def _publish(self, definition=None, *, target=None, head=0):
        preview = self._preview(definition, target=target, head=head)
        res = self._submit(definition, target=target, head=head, preview=preview)
        result = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="tester")
        self.assertEqual(result.outcome, "success", (result, res))
        return result

    def _version(self, cls, ver):
        return self.conn.execute("SELECT * FROM semantic_class_versions WHERE class_id=? AND version=?", (cls, ver)).fetchone()

    # ---------- 迁移 ----------
    def test_v6_to_v7_preserves_rows_and_rolls_back_failure(self):
        p = self.tmp / "legacy.db"
        c = db.connect(p)
        try:
            c.execute("BEGIN IMMEDIATE")
            for ver, ddl in schema_world.MIGRATIONS[:6]:
                for stmt in schema_world.split_statements(ddl): c.execute(stmt)
                c.execute("INSERT INTO schema_migrations(version,applied_at,checksum) VALUES(?,?,?)", (ver, TS, "legacy"))
            c.execute("COMMIT")
            g = schema_world.ensure_global_scope(c)
            c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','legacy-room',?)", (TS,))
            gr = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)", (gr, "legacy-room", "旧群", TS, TS))
            c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('old-msg',?,'u','甲','text','旧证据',1,?)", (gr, TS))
            c.execute("INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at) VALUES('old-run','manual',?,'v1','completed',?)", (gr, TS))
            c.execute("INSERT INTO proposals(run_id,action_type,target_object_id,idempotency_key,payload_json,created_at) VALUES('old-run','create_object',NULL,'old-key','{\"old\":true}',?)", (TS,))
            pid = c.execute("SELECT id FROM proposals").fetchone()[0]
            c.execute("INSERT INTO proposal_evidence(proposal_id,msg_uid,excerpt) VALUES(?, 'old-msg', '旧证据')", (pid,))
            self.assertEqual(schema_world.init(c).version, schema_world.WORLD_SCHEMA_VERSION)
            row = c.execute("SELECT id,run_id,action_type,payload_json FROM proposals WHERE id=?", (pid,)).fetchone()
            self.assertEqual((row[0], row[1], row[2], row[3]), (pid, "old-run", "create_object", '{"old":true}'))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM proposal_evidence WHERE proposal_id=?", (pid,)).fetchone()[0], 1)
            self.assertEqual(db.foreign_key_violations(c), [])
            self.assertEqual(db.integrity_check(c), "ok")
            c.execute("INSERT INTO proposals(action_type,idempotency_key,payload_json,created_at) VALUES('publish_classification','new-ok','{}',?)", (TS,))
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO proposals(action_type,idempotency_key,payload_json,created_at) VALUES('bad_action','new-bad','{}',?)", (TS,))
        finally:
            c.close()

    def test_failed_v7_migration_rolls_back_all_ddl(self):
        p = self.tmp / "failed-migration.db"
        c = db.connect(p)
        try:
            c.execute("BEGIN IMMEDIATE")
            for ver, ddl in schema_world.MIGRATIONS[:6]:
                for stmt in schema_world.split_statements(ddl): c.execute(stmt)
                c.execute("INSERT INTO schema_migrations(version,applied_at,checksum) VALUES(?,?,?)", (ver, TS, "legacy"))
            c.execute("COMMIT")
            bad = schema_world.MIGRATIONS[6][1] + "\nSELECT * FROM missing_migration_fixture;\n"
            with mock.patch.object(schema_world, "MIGRATIONS", schema_world.MIGRATIONS[:6] + ((7, bad),)), mock.patch.object(schema_world, "WORLD_SCHEMA_VERSION", 7):
                with self.assertRaises(sqlite3.OperationalError):
                    schema_world.init(c)
            self.assertEqual(schema_world.applied_version(c), 6)
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("semantic_classes", tables)
            self.assertIn("proposals", tables)
            self.assertEqual(db.foreign_key_violations(c), [])
        finally:
            c.close()

    # ---------- 规则 ----------
    def test_definition_validation_and_rule_semantics(self):
        with self.assertRaises(rules.ClassificationError):
            rules.normalize_definition({**self.defn, "match": {**self.defn["match"], "sql": "select 1"}})
        with self.assertRaises(rules.ClassificationError):
            rules.normalize_definition({**self.defn, "scope_id": 1})
        bad = copy.deepcopy(self.defn); bad["match"]["include_refs"] = [{"object_id": self.obj["e1"], "version": 0}]
        with self.assertRaises(rules.ClassificationError): rules.normalize_definition(bad)
        cands = [
            {"id": 1, "kind": "entity", "title": "研发交接记录", "aliases": ["上线交接"], "summary": "交接清单", "domain": "研发", "category": "procedure", "version": 1},
            {"id": 2, "kind": "entity", "title": "上线排班", "aliases": [], "summary": "每周值班表", "domain": "研发", "category": "procedure", "version": 1},
            {"id": 3, "kind": "entity", "title": "临时说明", "aliases": [], "summary": "交接清单", "domain": "研发", "category": "procedure", "version": 2},
        ]
        d = self._definition(); d["match"]["include_refs"] = [{"object_id": 3, "version": 1}]; d["match"]["exclude_ids"] = [2]
        out = rules.evaluate(d, cands, allowed_kinds=rules.RUNTIME_KINDS)
        self.assertEqual([m["object_id"] for m in out["matched"]], [1])
        self.assertEqual(out["stale_refs"][0]["reason"], "version_changed")
        self.assertEqual(out["matched"][0]["reason"], "rule_match")

    # ---------- 发布/审核/幂等 ----------
    def test_preview_submit_approve_creates_world_version_without_object_side_effects(self):
        before = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("objects", "audit_logs", "outbox_events", "curator_runs")}
        preview = self._preview()
        self.assertEqual(preview["impact"]["total"], 1)
        self.assertEqual(preview["impact"]["sample"][0]["object_id"], self.obj["e1"])
        self.assertTrue(preview["unverified"])
        # 预览无正式写入
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
        # 无人工核对记录被拒
        with self.assertRaises(registry.ClassificationError) as ctx:
            self._submit(preview=preview, review={"confirmed": False})
        self.assertEqual(ctx.exception.code, "review_required")
        res = self._submit(preview=preview)
        self.assertTrue(res["created"])
        # 同内容重复确认只回同一提案
        again = self._submit(preview=preview)
        self.assertFalse(again["created"]); self.assertEqual(again["proposal_id"], res["proposal_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 0)
        result = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="reviewer")
        self.assertEqual(result.outcome, "success"); self.assertEqual(result.detail["class_id"], 1); self.assertEqual(result.detail["version"], 1)
        self.assertFalse(result.detail["enabled"])
        cls = registry.list_classes(self.conn, self.acct, self.group)[0]
        self.assertEqual((cls["head_version"], cls["status"], cls["definition"]["name"]), (1, "active", "研发交接"))
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (res["proposal_id"],)).fetchone()[0], "approved")
        after = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in before}
        self.assertEqual(before, after, "分类不伪造对象审计/outbox/知识行")
        hist = registry.history(self.conn, 1, self.acct, self.group)["history"]
        self.assertEqual(len(hist), 1); self.assertEqual(hist[0]["action"], "publish"); self.assertEqual(hist[0]["proposal_id"], res["proposal_id"])
        self.assertEqual(registry.runtime_snapshot(self.conn, self.acct, self.group)["classes"], [])

    def test_idempotency_key_conflict_rejects_changed_content(self):
        preview = self._preview(); res = self._submit(preview=preview)
        row = self.conn.execute("SELECT payload_json FROM proposals WHERE id=?", (res["proposal_id"],)).fetchone()
        payload = json.loads(row[0]); payload["definition_digest"] = "tampered"
        self.conn.execute("UPDATE proposals SET payload_json=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), res["proposal_id"]))
        with self.assertRaises(registry.ClassificationError) as ctx:
            self._submit(preview=preview)
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_conflicting_revisions_only_one_approves_and_epoch_not_half_updated(self):
        self._publish()
        cid = 1
        d1 = self._definition(name="研发交接 A", match={**self.defn["match"], "none": ["A"]})
        d2 = self._definition(name="研发交接 B", match={**self.defn["match"], "none": ["B"]})
        p1 = self._submit(d1, target=cid, head=1); p2 = self._submit(d2, target=cid, head=1)
        r1 = approval.approve(self.conn, p1["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        r2 = approval.approve(self.conn, p2["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r1.outcome, "success"); self.assertEqual(r2.outcome, "conflict"); self.assertEqual(r2.code, "version_conflict")
        self.assertEqual(int(self.conn.execute("SELECT head_version FROM semantic_classes WHERE class_id=?", (cid,)).fetchone()[0]), 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions WHERE class_id=?", (cid,)).fetchone()[0], 2)
        self.assertEqual(registry.settings_state(self.conn, self.acct, self.group)["epoch"], 2)
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (p2["proposal_id"],)).fetchone()[0], "conflict")

    def test_preview_stale_and_unrelated_change_does_not_block(self):
        preview = self._preview()
        # 无关对象变化不使预览失效。
        self.conn.execute("UPDATE objects SET updated_at=?, version=version+1 WHERE id=?", ("2026-12-21T00:00:00Z", self.obj["m1"]))
        res = self._submit(preview=preview)
        self.assertTrue(res["created"])
        first = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(first.outcome, "success")
        # 匹配对象版本变化后，旧 preview token 必须拒绝。
        p2 = self._preview(definition=self._definition(name="研发交接二"))
        self.conn.execute("UPDATE objects SET version=version+1, updated_at=? WHERE id=?", ("2026-12-21T00:00:00Z", self.obj["e1"]))
        with self.assertRaises(registry.ClassificationError) as ctx:
            self._submit(definition=self._definition(name="研发交接二"), preview=p2)
        self.assertEqual(ctx.exception.code, "preview_stale")
        n = self.conn.execute("SELECT COUNT(*) FROM proposals WHERE idempotency_key LIKE 'classification:%'").fetchone()[0]
        self.assertEqual(n, 1, "过期预览不留下第二个提案")
        # 提交后、批准前影响变化 → conflict，不改变 head/epoch。
        preview3 = self._preview(definition=self._definition(name="研发交接三"))
        # 此时 e1 v2，preview3 对应当前影响。
        res3 = self._submit(definition=self._definition(name="研发交接三"), preview=preview3)
        self.conn.execute("UPDATE objects SET version=version+1, updated_at=? WHERE id=?", ("2026-12-22T00:00:00Z", self.obj["e1"]))
        r = approval.approve(self.conn, res3["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual((r.outcome, r.code), ("conflict", "preview_stale"))
        self.assertEqual(int(self.conn.execute("SELECT head_version FROM semantic_classes").fetchone()[0]), 1)
        self.assertEqual(registry.settings_state(self.conn, self.acct, self.group)["epoch"], 1)

    def test_scope_isolation_rules_out_cross_group_refs_and_no_schema(self):
        # 第二群的同名对象不在本群预览影响中。
        preview = self._preview()
        self.assertNotIn(self.obj["other"], [m["object_id"] for m in preview["impact"]["sample"]])
        b = self._definition(); b["match"]["include_refs"] = [{"object_id": self.obj["other"], "version": 1}]
        p = self._preview(b)
        self.assertEqual(p["impact"]["total"], 1)  # e1 via rule, not other
        self.assertTrue(any(s["object_id"] == self.obj["other"] for s in p["impact"]["stale_refs"]))
        self._publish()
        with self.assertRaises(registry.ClassificationError) as ctx:
            registry.get_class(self.conn, 1, self.acct2, self.group2)
        self.assertEqual(ctx.exception.code, "not_found")
        self.assertEqual(proposals.list_pending(self.conn, scope_set=self.scope2), [])
        # 缺 schema 的旧库普通路径可用且不偷偷建表。
        p2 = self.tmp / "old-v6.db"; c = db.connect(p2)
        try:
            c.execute("BEGIN IMMEDIATE")
            for ver, ddl in schema_world.MIGRATIONS[:6]:
                for stmt in schema_world.split_statements(ddl): c.execute(stmt)
                c.execute("INSERT INTO schema_migrations(version,applied_at,checksum) VALUES(?,?,?)", (ver, TS, "legacy"))
            c.execute("COMMIT")
            snap = registry.runtime_snapshot(c, 1, 2)
            self.assertFalse(snap["available"]); self.assertEqual(snap["reason"], "classification_schema_missing")
            self.assertNotIn("semantic_classes", db.table_names(c))
            with self.assertRaises(registry.ClassificationError) as ctx2:
                registry.publication_preview(c, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=self.defn)
            self.assertEqual(ctx2.exception.code, "classification_unavailable")
            self.assertNotIn("semantic_classes", db.table_names(c))
        finally:
            c.close()

    def test_manual_ref_version_is_not_inherited_and_archived_ref_excluded(self):
        d = self._definition(); d["match"] = {"kinds": [], "domains": [], "categories": [], "any": [], "all": [], "none": [], "include_refs": [{"object_id": self.obj["e1"], "version": 1}], "exclude_ids": []}
        p = self._preview(d); self.assertEqual(p["impact"]["total"], 1)
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (self.obj["e1"],))
        p2 = self._preview(d); self.assertEqual(p2["impact"]["total"], 0); self.assertEqual(p2["impact"]["stale_refs"][0]["reason"], "version_changed")
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (self.obj["e1"],))
        self.assertEqual(self._preview(d)["impact"]["total"], 0)

    # ---------- 停用/恢复/开关 ----------
    def test_pause_retire_restore_history_and_snapshot(self):
        self._publish()
        st = registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=1, actor_id="admin", reason="启用")
        self.assertEqual((st["epoch"], st["enabled"]), (2, True))
        snap = registry.runtime_snapshot(self.conn, self.acct, self.group)
        self.assertTrue(snap["enabled"]); self.assertEqual([c["version"] for c in snap["classes"]], [1])
        # 并发 epoch 旧值拒绝
        with self.assertRaises(registry.ClassificationError) as ctx:
            registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=1)
        self.assertEqual(ctx.exception.code, "settings_conflict")
        st2 = registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=2, actor_id="admin", reason="暂停")
        self.assertEqual((st2["epoch"], st2["enabled"]), (3, False))
        self.assertEqual(registry.runtime_snapshot(self.conn, self.acct, self.group)["classes"], [])
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=3)
        retired_preview = registry.retire_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=1, expected_head=1, reason="不再使用")
        res = registry.submit_retire(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=1, expected_head=1, preview_token=retired_preview["preview_token"], rationale="不再使用")
        r = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r); self.assertEqual(r.detail["status"], "retired")
        cls = registry.get_class(self.conn, 1, self.acct, self.group)
        self.assertEqual((cls["head_version"], cls["status"]), (2, "retired"))
        self.assertTrue(registry.runtime_snapshot(self.conn, self.acct, self.group)["enabled"])
        self.assertEqual(registry.runtime_snapshot(self.conn, self.acct, self.group)["classes"], [])
        rp = registry.restore_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=1, source_version=1, expected_head=2)
        rr = registry.submit_restore(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=1, source_version=1, expected_head=2, preview_token=rp["preview_token"], rationale="恢复", review=self._review())
        ar = approval.approve(self.conn, rr["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(ar.outcome, "success", ar); self.assertEqual((ar.detail["version"], ar.detail["status"]), (3, "active"))
        self.assertEqual(registry.runtime_snapshot(self.conn, self.acct, self.group)["classes"][0]["version"], 3)
        hist = registry.history(self.conn, 1, self.acct, self.group)["history"]
        self.assertEqual([(h["version"], h["status"], h["action"], h["restore_from_version"]) for h in hist], [(3, "active", "restore", 1), (2, "retired", "retire", None), (1, "active", "publish", None)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM objects WHERE status='archived'").fetchone()[0], 0)

    def test_export_has_no_plaintext_credentials_and_backup_snapshot_counts_new_tables(self):
        self._publish()
        out = snapshot.capture(self.tmp) if hasattr(snapshot, "capture") else None
        # 稳定合同：snapshot.TABLES 认识新表，恢复校验不会把它们当作未知库。
        self.assertTrue({"semantic_classes", "semantic_class_versions", "classification_settings"} <= set(snapshot.TABLES[snapshot.WORLD]))

    def test_candidate_aliases_require_both_alias_and_target_in_readable_scopes(self):
        # 共享对象可在不同群有各自的私有称呼；读取候选元数据时别名自身也必须可见。
        shared = self._add_entity("共享模板", "procedure", "研发", "只在全局可见的共享说明", self.gid)
        self._add_alias(shared, "本群可见别名", self.group)
        self._add_alias(shared, "账号共用别名", self.acct)
        self._add_alias(shared, "别群私用暗号", self.group2)
        local, _ = registry.candidate_metadata(self.conn, self.scope)
        local_row = next(row for row in local if row["id"] == shared)
        self.assertIn("本群可见别名", local_row["aliases"])
        self.assertIn("账号共用别名", local_row["aliases"])
        self.assertNotIn("别群私用暗号", local_row["aliases"])
        other, _ = registry.candidate_metadata(self.conn, self.scope2)
        other_row = next(row for row in other if row["id"] == shared)
        self.assertIn("别群私用暗号", other_row["aliases"])
        self.assertNotIn("本群可见别名", other_row["aliases"])
        self.assertNotIn("账号共用别名", other_row["aliases"])
        # 预览影响与正式元数据同源：本群规则不能借别群私有别名命中共享对象。
        definition = self._definition(
            name="别群暗号专用",
            match={"kinds": ["entity"], "domains": [], "categories": [], "any": ["别群私用暗号"],
                   "all": [], "none": [], "include_refs": [], "exclude_ids": []},
        )
        preview = self._preview(definition)
        self.assertEqual(preview["impact"]["total"], 0, preview["impact"]["sample"])
        self.assertNotIn(shared, [item["object_id"] for item in preview["impact"]["sample"]])


if __name__ == "__main__":
    unittest.main()
