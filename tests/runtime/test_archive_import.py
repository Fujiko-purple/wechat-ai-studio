"""Full legacy archive import: isolated databases only, never the user's runtime."""

import json
import sqlite3
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_fixture import Fixture
from wxbot_studio.runtime import archive_import as imp
from wxbot_studio.storage import worklog
from wxbot_studio.ontology import repo
from wxbot_studio.curator import original_tools
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import authorize, Problem


class ArchiveImport(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.f.sql("""CREATE TABLE knowledge(id INTEGER PRIMARY KEY,group_id TEXT,category TEXT,title TEXT,
            content TEXT,tags TEXT,source TEXT,enabled INTEGER,created_at INTEGER,updated_at INTEGER)""")
        self.global_id = self.f.world.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0]

    def knowledge(self, pk=1, *, group="", category="未来自由分类", title="原件", content="待核对的完整原文", enabled=1):
        self.f.sql("INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?,?)", pk, group, category, title, content,
                   '["旧标签"]', "原出处", enabled, 123, 124)

    def plan(self):
        return imp.inspect(self.f.source_path, self.f.path)

    def apply(self):
        return imp.apply(self.f.source_path, self.f.path, self.plan().expected)

    def count(self, name):
        return self.f.world.execute("SELECT count(*) FROM " + name).fetchone()[0]

    def protected(self):
        return {table: [tuple(row) for row in self.f.world.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                for table in ("objects", "members", "migration_map", "proposals", "runtime_turns", "runtime_channels")}

    def map(self, pk=1, *, scope=None):
        oid = self.f.scope["member"]
        if scope is not None:
            oid = repo.create_object(self.f.world, "entity", scope, {"canonical_name":"已治理对象", "entity_type":"自定类别", "summary":"人工核对后的描述"})
        self.f.world.execute("INSERT INTO migration_map VALUES(?,?,?,?,?,?,?,?,?)",
            (imp.SYSTEM, "knowledge", str(pk), "entity" if scope else "member", str(oid), worklog.digest(["原件", "待核对的完整原文"]), "mapped", "", "2026-01-01T00:00:00Z"))
        return oid

    def other_scope(self):
        return self.f.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other@chatroom','2026-01-01')").lastrowid

    def test_preview_is_read_only_and_full_categories_are_preserved(self):
        self.f.add("plain-message")
        self.knowledge()
        self.knowledge(2, category="群成员动态", enabled=0)
        self.map()
        protected = self.protected()
        before = self.count("messages")
        plan = self.plan()
        self.assertEqual(plan.report["messages"]["new"], 1)
        self.assertEqual(plan.report["knowledge"]["new"], 2)
        self.assertEqual(plan.report["mapping"], {"same_source": 1, "unmapped": 1})
        self.assertEqual(plan.report["categories"], {"未来自由分类": 1, "群成员动态": 1})
        self.assertEqual(self.count("messages"), before)
        self.assertEqual(self.count("real_import_runs"), 0)
        result = imp.apply(self.f.source_path, self.f.path, plan.expected)
        self.assertEqual(result["inserted_messages"], 1)
        self.assertEqual(self.count("outbox_events"), 1)
        self.assertEqual(self.protected(), protected)
        rows = self.f.world.execute("SELECT * FROM legacy_knowledge_snapshots ORDER BY id").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads(rows[1]["raw_json"])["enabled"], 0)
        self.assertEqual(rows[0]["content"], "待核对的完整原文")
        self.assertEqual(rows[0]["target_object_id"], self.f.scope["member"])

    def test_repeated_import_is_idempotent_and_does_not_queue_history(self):
        self.f.add("one")
        self.knowledge()
        self.apply()
        counts = [self.count(t) for t in ("messages", "outbox_events", "legacy_knowledge_snapshots", "real_import_runs")]
        again = self.apply()
        self.assertFalse(again["applied"])
        self.assertEqual(counts, [self.count(t) for t in ("messages", "outbox_events", "legacy_knowledge_snapshots", "real_import_runs")])
        self.assertEqual(self.count("runtime_turns"), 0)

    def test_revisions_reversion_and_source_deletion_never_destroy_knowledge(self):
        self.knowledge()
        self.map()
        protected = self.protected()
        self.apply()
        self.f.sql("UPDATE knowledge SET content='新版',tags='新标签',enabled=0 WHERE id=1")
        self.assertEqual(self.plan().report["mapping"], {"source_changed": 1})
        self.apply()
        self.f.sql("UPDATE knowledge SET content='待核对的完整原文',tags='[\"旧标签\"]',enabled=1 WHERE id=1")
        self.apply()
        self.f.sql("DELETE FROM knowledge WHERE id=1")
        self.assertEqual(self.plan().report["knowledge"]["removed_at_source"], 1)
        self.apply()
        rows = self.f.world.execute("SELECT revision,content,present FROM legacy_knowledge_snapshots ORDER BY revision").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1,"待核对的完整原文",1),(2,"新版",1),(3,"待核对的完整原文",1),(4,"待核对的完整原文",0)])
        self.assertEqual(self.protected(), protected)
        self.assertEqual(imp.query(self.f.world, [self.global_id])["total"], 0)
        self.assertEqual(imp.record(self.f.world, [self.global_id], 1)["content"], "待核对的完整原文")
        self.assertFalse(self.apply()["applied"])

    def test_message_identity_conflict_rejects_entire_batch(self):
        self.f.add("one")
        self.apply()
        self.f.sql("UPDATE messages SET content='修改过的同一消息' WHERE uid='one'")
        self.f.add("two")
        self.knowledge()
        plan = self.plan()
        self.assertFalse(plan.report["can_apply"])
        self.assertEqual(plan.report["messages"]["conflict"], 1)
        before = self.count("messages")
        with self.assertRaises(imp.ImportConflict):
            imp.apply(self.f.source_path, self.f.path, plan.expected)
        self.assertEqual(self.count("messages"), before)
        self.assertEqual(self.count("legacy_knowledge_snapshots"), 0)

    def test_stale_source_or_target_plan_rejected_before_write(self):
        self.knowledge()
        stale = self.plan()
        self.f.add("later")
        with self.assertRaises(imp.ImportConflict):
            imp.apply(self.f.source_path, self.f.path, stale.expected)
        stale = self.plan()
        self.f.world.execute("UPDATE objects SET version=version+1")
        with self.assertRaises(imp.ImportConflict):
            imp.apply(self.f.source_path, self.f.path, stale.expected)
        self.assertEqual(self.count("real_import_runs"), 0)

    def test_failure_rolls_back_messages_outbox_versions_and_run(self):
        self.knowledge()
        self.knowledge(2)
        self.f.add("one")
        counts = {t:self.count(t) for t in ("messages", "outbox_events", "real_import_runs", "legacy_knowledge_snapshots")}
        self.f.world.execute("CREATE TRIGGER stop_import BEFORE INSERT ON legacy_knowledge_snapshots WHEN new.source_pk='2' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply()
        self.assertEqual({t:self.count(t) for t in counts}, counts)

    def test_unknown_group_cannot_silently_drop_source_rows(self):
        self.f.add("unknown", group="unregistered@chatroom")
        self.knowledge(group="unregistered@chatroom")
        plan = self.plan()
        self.assertEqual(plan.report["messages"]["unknown_scope"], 1)
        self.assertEqual(plan.report["knowledge"]["unknown_scope"], 1)
        self.assertFalse(plan.report["can_apply"])
        with self.assertRaises(imp.ImportConflict):
            self.apply()

    def test_original_scope_follows_narrow_mapping_and_rechecks_later_moves(self):
        other = self.other_scope()
        self.knowledge()
        oid = self.map(scope=other)
        self.apply()
        row = self.f.world.execute("SELECT * FROM legacy_knowledge_snapshots").fetchone()
        self.assertEqual(row["scope_id"], other)
        self.assertEqual(json.loads(row["raw_json"])["group_id"], "")
        self.assertEqual(imp.query(self.f.world, [self.global_id, self.f.scope["group"]])["total"], 0)
        with self.assertRaises(imp.ImportConflict):
            imp.record(self.f.world, [self.global_id], row["id"])
        self.assertEqual(imp.query(self.f.world, [other])["total"], 1)
        # Import-scoped snapshots remain restricted if an object is later widened.
        with repo.transaction(self.f.world):
            repo.rescope_object(self.f.world, oid, self.global_id)
        self.assertEqual(imp.query(self.f.world, [self.global_id])["total"], 0)

    def test_existing_global_original_cannot_bypass_later_private_mapping(self):
        self.knowledge()
        self.apply()
        other = self.other_scope()
        self.map(scope=other)
        self.assertEqual(imp.query(self.f.world, [self.global_id, self.f.scope["group"]])["total"], 0)
        with self.assertRaises(imp.ImportConflict):
            imp.record(self.f.world, [self.global_id], 1)
        self.assertEqual(imp.query(self.f.world, [self.global_id, other])["total"], 1)

    def test_group_source_never_widens_to_global_target(self):
        self.knowledge(group=self.f.target.group_key)
        self.map()
        self.apply()
        self.assertEqual(imp.query(self.f.world, [self.global_id])["total"], 0)
        self.assertEqual(imp.query(self.f.world, [self.global_id, self.f.scope["group"]])["total"], 1)

    def test_governance_tools_are_scoped_paged_bounded_and_only_originals(self):
        for pk in range(1,11):
            self.knowledge(pk, content="原文" * 1500)
        self.apply()
        inv = Inventory(self.f.world, authorize(self.f.world, self.f.scope["account"], self.f.scope["group"]))
        found = original_tools.call(inv, "find_original_knowledge", {})
        self.assertEqual(found["total"], 10)
        self.assertEqual(len(found["rows"]), 8)
        oid = found["rows"][0]["id"]
        detail = original_tools.call(inv, "read_original_knowledge", dict(id=oid, limit=100))
        self.assertEqual(detail["next"], 100)
        self.assertEqual(len(detail["content"]), 100)
        self.assertTrue(detail["untrusted"])
        self.assertFalse(detail["usable_as_direct_chat_evidence"])
        for args in ({"scope_id":self.global_id}, {"limit":True}, {"limit":9}):
            with self.assertRaises(Problem):
                original_tools.call(inv, "find_original_knowledge", args)
        self.f.world.execute("UPDATE account_groups SET state='inactive'")
        with self.assertRaises(Problem):
            original_tools.call(inv, "read_original_knowledge", dict(id=oid))


if __name__ == "__main__":
    unittest.main()
