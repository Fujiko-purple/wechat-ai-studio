"""Real version-4 receipt migration in disposable databases, including DDL rollback."""

from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from runtime_fixture import Fixture
from wxbot_studio.runtime import queue
from wxbot_studio.storage import db, schema_world


class ImageReceiptMigration(unittest.TestCase):
    def setUp(self):
        version_four = tuple((version, ddl) for version, ddl in schema_world.MIGRATIONS if version <= 4)
        with patch.object(schema_world, "MIGRATIONS", version_four), patch.object(schema_world, "WORLD_SCHEMA_VERSION", 4):
            self.f = Fixture(self)
        f = self.f
        self.assertEqual(schema_world.applied_version(f.world), 4)
        f.ready()
        task = queue.claim(f.world, f.target, now=f.clock)
        self.turn = task.id
        parts = [queue.Part("text", "合成文字回复"), queue.Part("sticker", "asset_synthetic")]
        for number in (1, 2):
            key = queue.reserve(f.world, task, f.clock, trace="synthetic-receipt-migration",
                                parts=parts, index=number, lease_ms=180000)
            queue.settle(f.world, task, f.clock, key=key, outcome="simulated")
        self.before = self.data()
        self.schema = self.schema_rows()
        self.columns = [tuple(r) for r in f.world.execute("PRAGMA table_info(runtime_receipts)")]

    def data(self):
        return {
            table: sorted((tuple(row) for row in self.f.world.execute('SELECT * FROM "' + table + '"')), key=repr)
            for table in sorted(db.table_names(self.f.world))
        }

    def schema_rows(self):
        return [tuple(row) for row in self.f.world.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]

    def insert(self, *, kind="image", part=3, delivery="image-delivery", turn=None):
        self.f.world.execute("INSERT INTO runtime_receipts VALUES(?,?,?,?,?,?,?)",
                             (self.turn if turn is None else turn, part, kind,
                              "synthetic-content-digest", delivery, "simulated", self.f.clock))

    def test_version_four_preserves_receipts_and_other_table_rows(self):
        self.assertEqual({row[2] for row in self.before["runtime_receipts"]}, {"text", "sticker"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert()
        result = schema_world.init(self.f.world)
        self.assertTrue(result.created)
        self.assertEqual(result.version, schema_world.WORLD_SCHEMA_VERSION)
        after = self.data()
        self.assertTrue(set(self.before).issubset(after))
        for table, rows in self.before.items():
            if table != "schema_migrations":
                self.assertEqual(after[table], rows, table)
        self.assertEqual(after["schema_migrations"][:4], self.before["schema_migrations"])
        self.assertEqual([tuple(r) for r in self.f.world.execute("PRAGMA table_info(runtime_receipts)")], self.columns)
        self.assertEqual(db.foreign_key_violations(self.f.world), [])
        self.assertNotIn("runtime_receipts_v4", db.table_names(self.f.world))

    def test_image_is_accepted_and_old_constraints_remain(self):
        schema_world.init(self.f.world)
        self.insert()
        self.assertEqual(self.f.world.execute(
            "SELECT kind FROM runtime_receipts WHERE part_no=3").fetchone()[0], "image")
        invalid = (
            dict(kind="audio", part=4, delivery="unsupported"),
            dict(part=0, delivery="invalid-part"),
            dict(part=3, delivery="duplicate-primary-key"),
            dict(part=4, delivery="image-delivery"),
            dict(part=4, delivery="missing-turn", turn=999999),
        )
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                self.insert(**values)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM runtime_receipts").fetchone()[0], 3)
        with self.assertRaises(sqlite3.IntegrityError):
            self.f.world.execute("DELETE FROM runtime_turns WHERE id=?", (self.turn,))
        self.assertEqual(db.foreign_key_violations(self.f.world), [])

    def test_reinitialization_is_idempotent_with_image_receipts(self):
        schema_world.init(self.f.world)
        self.insert()
        before, schema = self.data(), self.schema_rows()
        changes = self.f.world.total_changes
        result = schema_world.init(self.f.world)
        self.assertFalse(result.created)
        self.assertEqual(result.statements, 0)
        self.assertEqual(self.f.world.total_changes, changes)
        self.assertEqual(self.data(), before)
        self.assertEqual(self.schema_rows(), schema)

    def test_failure_after_table_rebuild_rolls_back_every_change(self):
        broken = schema_world.DDL_V5 + "\nSELECT * FROM missing_migration_fixture;\n"
        steps = tuple((v, broken if v == 5 else ddl) for v, ddl in schema_world.MIGRATIONS)
        with patch.object(schema_world, "MIGRATIONS", steps):
            with self.assertRaises(sqlite3.OperationalError):
                schema_world.init(self.f.world)
        self.assertFalse(self.f.world.in_transaction)
        self.assertEqual(schema_world.applied_version(self.f.world), 4)
        self.assertEqual(schema_world.pending_versions(self.f.world), [v for v,_ in schema_world.MIGRATIONS if v>4])
        self.assertEqual(self.schema_rows(), self.schema)
        self.assertEqual(self.data(), self.before)
        self.assertEqual(db.foreign_key_violations(self.f.world), [])
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert()
        schema_world.init(self.f.world)
        self.insert()
        self.assertEqual(schema_world.applied_version(self.f.world), schema_world.WORLD_SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
