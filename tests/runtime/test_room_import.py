"""Confirm an append only into a disposable Studio. No access to the developer data directory."""

import unittest
from unittest.mock import patch
from dataclasses import replace
from contextlib import closing
import sqlite3
import sys

from runtime_fixture import Fixture, ROOT, NOW

sys.path.insert(0, str(ROOT / "tools"))
from build_text_index import build
from wxbot_studio.admin import data_rooms
from wxbot_studio.admin.data_studio import StudioError
from wxbot_studio.core.config import deep_merge
from wxbot_studio.curator.shadow import Refused
from wxbot_studio.storage import worklog, snapshot
from wxbot_studio.search.text_snapshot import verify_snapshot
from wxbot_studio.runtime import archive


class ImportTests(unittest.TestCase):
    def setUp(self):
        f = self.f = Fixture(self)
        self.cfg = replace(
            f.cfg,
            raw=deep_merge(
                f.cfg.raw,
                dict(
                    v3=dict(db_path=str(f.source_path)),
                    paths=dict(index_db=build(f.path.parent)["candidate"]),
                ),
            ),
        )
        self.index = self.cfg.path("paths.index_db")
        self.scope = dict(account=f.target.account, room=f.target.room, source="recent")
        self.backups = f.path.parent / "backups"

    def preview(self):
        return data_rooms.dispatch(self.cfg, "compare", self.scope)

    def append(self, info, **over):
        params = dict(
            self.scope, ticket=info["ticket"], confirm=True, limit=info["limit"]
        )
        params.update(over)
        return data_rooms.dispatch(self.cfg, "append", params)

    def test_confirmation_limit_excludes_later_rows_and_recreates_verified_backup(self):
        f = self.f
        f.add("a", "第一条")
        f.add("b", "另一群", group="another@chatroom")
        p = self.preview()
        self.assertFalse(self.backups.exists())
        self.assertEqual(p["count"], 1)
        self.assertNotIn("第一条", str(p))
        f.add("c", "同一秒稍后进来")
        f.add("late", "迟到记录", when=NOW - 30000)
        first = self.append(p)
        self.assertEqual(first["inserted"], 1)
        self.assertTrue(first["ready"])
        self.assertNotIn("同一秒稍后进来", str(f.rows("messages")))
        self.assertEqual(len(f.rows("outbox_events")), 1)
        self.assertEqual(f.rows("runtime_turns"), [])
        self.assertEqual(f.rows("proposals"), [])
        self.assertFalse(worklog.location(f.path).exists())
        with self.assertRaises((Refused, worklog.Conflict)):
            self.append(p)
        backup = snapshot.verify(self.backups / first["backup"])
        self.assertTrue(backup["verified"])
        self.assertEqual(backup["rows"]["world.db"]["messages"], 1)
        next_p = self.preview()
        self.assertEqual((next_p["count"], next_p["late"]), (2, 2))
        self.assertEqual(self.append(next_p)["inserted"], 2)
        self.assertEqual(verify_snapshot(f.path, self.index)["messages"], 4)
        self.assertEqual(self.preview()["count"], 0)
        self.assertEqual(len(list(self.backups.iterdir())), 2)
        with closing(sqlite3.connect(f.source_path)) as source:
            self.assertEqual(
                source.execute("select count(*) from messages").fetchone()[0], 4
            )

    def test_changed_source_and_caller_parameters_cannot_expand_scope(self):
        f = self.f
        f.add("one")
        p = self.preview()
        with self.assertRaises(StudioError):
            self.append(p, confirm=False)
        with self.assertRaises(StudioError):
            self.append(p, source="archive")
        with self.assertRaises(StudioError):
            self.append(p, allow_write=True)
        f.add("two")
        with self.assertRaises(worklog.Conflict):
            self.append(p, limit=p["limit"] + 1)
        f.sql("UPDATE messages SET content='edited' WHERE uid='one'")
        with self.assertRaises(worklog.Conflict):
            self.append(p)
        self.assertFalse(self.backups.exists())
        self.assertEqual(len(f.rows("messages")), 1)

    def test_previous_record_disappears_or_changes_never_replace_or_duplicate(self):
        f = self.f
        f.add("one")
        self.assertTrue(self.append(self.preview())["ready"])
        f.sql("UPDATE messages SET content='edited'")
        with self.assertRaises(Refused):
            self.preview()
        f.sql("DELETE FROM messages")
        with self.assertRaises(Refused):
            self.preview()
        self.assertEqual(len(f.rows("messages")), 2)

    def test_backup_failure_or_conflicting_identity_aborts_before_commit(self):
        f = self.f
        f.add("extra")
        p = self.preview()
        with (
            patch.object(snapshot, "create", side_effect=OSError()),
            self.assertRaises(OSError),
        ):
            self.append(p)
        self.assertEqual(f.rows("outbox_events"), [])
        f.sql("UPDATE messages SET is_own=1")
        with self.assertRaises(Refused):
            self.preview()
        self.assertFalse(self.backups.exists())

    def test_full_rollback_and_only_one_backup_when_row_write_fails(self):
        f = self.f
        f.add("a")
        f.add("b")
        p = self.preview()
        f.world.execute("""CREATE TRIGGER fault BEFORE INSERT ON messages
                          WHEN new.source_local_id='b' BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(Refused):
            self.append(p)
        self.assertEqual(len(f.rows("messages")), 1)
        self.assertEqual(len(f.rows("outbox_events")), 0)
        self.assertEqual(len(list(self.backups.iterdir())), 1)
        self.assertEqual(verify_snapshot(f.path, self.index)["messages"], 1)

    def test_failure_after_world_commit_is_explicit_and_rebuild_does_not_repeat(self):
        f = self.f
        f.add("new")
        p = self.preview()
        with patch.object(archive.isolated, "sync_messages", side_effect=ValueError()):
            outcome = self.append(p)
        self.assertEqual((outcome["inserted"], outcome["ready"]), (1, False))
        self.assertEqual(len(f.rows("messages")), 2)
        with self.assertRaises(Refused):
            self.preview()
        self.cfg.raw["paths"]["index_db"] = build(f.path.parent)["candidate"]
        self.assertEqual(self.preview()["count"], 0)
        self.assertEqual(len(f.rows("outbox_events")), 1)

    def test_do_not_import_into_a_running_receiver_or_unrelated_index(self):
        self.f.begin()
        with self.assertRaises(Refused):
            self.preview()
        self.cfg.raw["paths"]["index_db"] = str(self.f.source_path)
        with self.assertRaises(Refused):
            self.preview()
        self.assertFalse(self.backups.exists())


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
