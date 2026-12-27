"""W2：world v7 → v8 迁移、旧数据/FK 保留、失败回滚、快照识别新表。"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import integrity
from wxbot_studio.storage import db, schema_world, snapshot

TS = "2026-12-20T00:00:00Z"


def _legacy_v7(path):
    c = db.connect(path)
    c.execute("BEGIN IMMEDIATE")
    for ver, ddl in schema_world.MIGRATIONS[:7]:
        for stmt in schema_world.split_statements(ddl):
            c.execute(stmt)
        c.execute("INSERT INTO schema_migrations(version,applied_at,checksum) VALUES(?,?,?)", (ver, TS, "legacy"))
    c.execute("COMMIT")
    gid = schema_world.ensure_global_scope(c)
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,))
    acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (acct, "acct", "wx_bot", "示例助手", TS, TS))
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,))
    group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (group, "room@chatroom", "旧群", TS, TS))
    c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (acct, group, TS))
    # 六种旧对象与子表完整保留。
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'member',?,'active',2,?,?)", (gid, TS, TS))
    c.execute("INSERT INTO members(object_id,scope_id,scope_type,display_name,profile_summary) VALUES(1,?,'global','甲','旧成员画像')", (gid,))
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(2,'work',?,'active',1,?,?)", (group, TS, TS))
    c.execute("INSERT INTO works(object_id,scope_id,title,overview) VALUES(2,?,'旧作品','不应被 v8 改写')", (group,))
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(3,'chapter',?,'active',1,?,?)", (group, TS, TS))
    c.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary) VALUES(3,?,2,1,'旧章','旧章正文不能变','旧摘要')", (group,))
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(4,'entity',?,'active',1,?,?)", (group, TS, TS))
    c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,summary) VALUES(4,?,'旧词条','procedure','旧词条摘要')", (group,))
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(5,'meme',?,'archived',3,?,?)", (group, TS, TS))
    c.execute("INSERT INTO memes(object_id,scope_id,term,meaning) VALUES(5,?,'旧梗','旧梗释义')", (group,))
    c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(6,'episode',?,'active',1,?,?)", (group, TS, TS))
    c.execute("INSERT INTO episodes(object_id,group_scope_id,start_ts_ms,end_ts_ms,topic_title,transcript) VALUES(6,?,1,2,'旧话题','旧原话')", (group,))
    c.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('old-msg',?,'wxid_a','甲','text','旧证据原话',1,?)", (group, TS))
    c.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES('旧别名',4,?,'exact',?,?)", (group, TS, TS))
    c.execute("INSERT INTO links(src_object_id,relation,dst_object_id,note,created_at) VALUES(4,'belongs_to',2,'旧关系',?)", (TS,))
    c.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(4,'old-msg','evidence',?)", (TS,))
    c.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,aggregate_version,created_at) VALUES('object','4','upsert',1,?)", (TS,))
    c.execute("INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at) VALUES('old-run','manual',?,'v1','completed',?)", (group, TS))
    c.execute("INSERT INTO proposals(run_id,action_type,payload_json,idempotency_key,created_at) VALUES('old-run','create_object',?,'old-key',?)", ('{"old":true}', TS))
    pid = c.execute("SELECT id FROM proposals").fetchone()[0]
    c.execute("INSERT INTO proposal_evidence(proposal_id,msg_uid,excerpt) VALUES(?,'old-msg','旧证据')", (pid,))
    c.execute("INSERT INTO audit_logs(proposal_id,actor_type,action,target_object_id,to_version,created_at) VALUES(?,'owner','create_object',4,1,?)", (pid, TS))
    c.execute("INSERT INTO semantic_classes(class_id,account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(1,?,?,1,?,?)", (acct, group, TS, TS))
    old_class = {"schema_version": 1, "name": "旧分类", "aliases": [], "definition": "旧分类定义", "include_when": "", "exclude_when": "", "positive_examples": [], "negative_examples": [], "retrieval_terms": [], "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": [], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}
    c.execute("INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,previous_version,actor,created_at,reason,proposal_id) VALUES(1,1,?,'active','publish',NULL,'t',?,'旧分类',NULL)", (json.dumps(old_class, ensure_ascii=False), TS))
    c.execute("INSERT INTO classification_settings(account_scope_id,group_scope_id,epoch,enabled,actor,reason,created_at,class_id,class_version,proposal_id) VALUES(?,?,1,0,'t','',?,1,1,NULL)", (acct, group, TS))
    return c, {"gid": gid, "acct": acct, "group": group, "pid": pid}


class WorldV8Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-migrate-")

    def test_v7_to_v8_preserves_old_rows_and_rebuilds_checks(self):
        path = self.tmp / "legacy-v7.db"
        c, ids = _legacy_v7(path)
        try:
            before = {t: c.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("objects", "members", "works", "chapters", "entities", "memes", "episodes", "messages", "aliases", "links", "object_sources", "outbox_events", "proposals", "proposal_evidence", "audit_logs", "semantic_classes", "semantic_class_versions")}
            res = schema_world.init(c)
            self.assertEqual(res.version, schema_world.WORLD_SCHEMA_VERSION)
            self.assertEqual([r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")], list(range(1, schema_world.WORLD_SCHEMA_VERSION + 1)))
            after = {t: c.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in before}
            self.assertEqual(before, after)
            self.assertEqual(c.execute("SELECT content FROM chapters WHERE object_id=3").fetchone()[0], "旧章正文不能变")
            self.assertEqual(c.execute("SELECT status,version FROM objects WHERE id=5").fetchone()[:], ("archived", 3))
            self.assertEqual(c.execute("SELECT id,action_type,payload_json FROM proposals WHERE id=?", (ids["pid"],)).fetchone()[:], (ids["pid"], "create_object", '{"old":true}'))
            self.assertEqual(db.foreign_key_violations(c), [])
            self.assertEqual(db.integrity_check(c), "ok")
            # objects/proposals 新 CHECK 生效，旧动作仍可写。
            c.execute("SAVEPOINT try_record")
            c.execute("INSERT INTO objects(object_type,scope_id,created_at,updated_at) VALUES('record',?,?,?)", (ids["group"], TS, TS))
            c.execute("ROLLBACK TO try_record"); c.execute("RELEASE try_record")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO objects(object_type,scope_id,created_at,updated_at) VALUES('not_a_type',?,?,?)", (ids["group"], TS, TS))
            c.execute("INSERT INTO proposals(action_type,idempotency_key,payload_json,created_at) VALUES('merge_classification','new-merge','{}',?)", (TS,))
            c.execute("INSERT INTO proposals(action_type,idempotency_key,payload_json,created_at) VALUES('publish_field_template','new-template','{}',?)", (TS,))
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO proposals(action_type,idempotency_key,payload_json,created_at) VALUES('bad_action','new-bad','{}',?)", (TS,))
            names = set(db.table_names(c))
            self.assertTrue({"field_templates", "field_template_versions", "records", "classification_lineage"} <= names)
            report = integrity.check_ontology_integrity(c)
            self.assertTrue(report["ok"], report["errors"])
            self.assertIn("field_templates", report["stats"])
        finally:
            c.close()

    def test_failed_v8_migration_rolls_back_entire_ddl(self):
        path = self.tmp / "failed-v8.db"
        c, ids = _legacy_v7(path)
        try:
            bad = schema_world.MIGRATIONS[7][1] + "\nSELECT * FROM missing_v8_fixture;\n"
            with mock.patch.object(schema_world, "MIGRATIONS", schema_world.MIGRATIONS[:7] + ((8, bad),)), mock.patch.object(schema_world, "WORLD_SCHEMA_VERSION", 8):
                with self.assertRaises(sqlite3.OperationalError):
                    schema_world.init(c)
            self.assertEqual(schema_world.applied_version(c), 7)
            names = set(db.table_names(c))
            self.assertNotIn("field_templates", names)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM objects WHERE object_type='record'").fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO objects(object_type,scope_id,created_at,updated_at) VALUES('record',?,?,?)", (ids["group"], TS, TS))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 6)
            self.assertEqual(db.foreign_key_violations(c), [])
        finally:
            c.close()

    def test_snapshot_backup_recognizes_v8_tables_and_rows(self):
        folder = self.tmp / "studio-data"; folder.mkdir()
        world_path = folder / snapshot.WORLD
        c = db.connect(world_path)
        try:
            schema_world.init(c); schema_world.ensure_global_scope(c)
            # 让新表有真实计数：建模板 + 记录需要绑定与版本行；直接只做表计数验证也足够识别。
            c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (acct, "acct", "wx_bot", "示例助手", TS, TS))
            c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (group, "room@chatroom", "测试群", TS, TS))
            c.execute("INSERT INTO field_templates(account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(?,?,0,?,?)", (acct, group, TS, TS))
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            c.close()
        saved = snapshot.create(folder)
        world_rows = saved["rows"][snapshot.WORLD]
        self.assertEqual(world_rows["field_templates"], 1)
        self.assertIn("records", world_rows)
        self.assertIn("field_template_versions", world_rows)
        self.assertIn("classification_lineage", world_rows)
        self.assertTrue(snapshot.verify(saved["backup"])["verified"])
        # 故意删掉 v8 表应被 snapshot 识别为不是可接受的 world 库。
        broken = self.tmp / "broken-v8"
        broken.mkdir()
        import shutil
        shutil.copyfile(world_path, broken / snapshot.WORLD)
        bc = db.connect(broken / snapshot.WORLD)
        bc.execute("DROP TABLE records"); bc.close()
        with self.assertRaises(ValueError):
            snapshot.create(broken)


if __name__ == "__main__":
    unittest.main()
