"""Only disposable sources. No live ports, account changes or model requests."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

from runtime_fixture import Fixture, NOW
from wxbot_studio.access.tail import Discontinuity, Mark, V3Tail
from wxbot_studio.runtime import inbox
from wxbot_studio.storage import db, schema_world


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)

    def test_full_history_then_same_second_late_own_and_foreign_rows(self):
        f = self.f
        f.add("z")
        f.add("old")
        self.assertEqual(f.begin().seq, 2)
        f.add("else", group="foreign@chatroom")
        f.add("a")
        f.add("earlier", when=NOW - 200000)
        f.add("echo", own=1)
        f.add("mine", sender=f.target.owner_key)
        f.add("blank", sender="")
        f.add("normal", "小禾签到。")
        counts, done = f.poll(limit=1)
        self.assertEqual((counts, done), ({"received": 1, "backfill": 1}, False))
        self.assertEqual(f.begin().seq, 2)
        counts, done = f.poll()
        self.assertTrue(done)
        self.assertEqual(
            dict(counts),
            dict(
                received=7,
                backfill=1,
                queued=1,
                own=2,
                background=1,
                unverified=1,
                outside_window=1,
            ),
        )
        self.assertEqual([r["source_seq"] for r in f.rows()], [4])
        self.assertEqual(len(f.rows("outbox_events")), 8)
        self.assertEqual(f.poll(), ({}, True))
        with f.open() as other:
            self.assertEqual(inbox.begin(other, f.target, f.source, now=NOW + 1).seq, 2)
            self.assertEqual(
                inbox.poll(other, f.target, f.source, now=NOW + 1), ({}, True)
            )
            self.assertEqual(db.foreign_key_violations(other), [])
        with closing(sqlite3.connect(f.source_path)) as source:
            self.assertEqual(
                source.execute("SELECT count(*) FROM messages").fetchone()[0], 9
            )

    def test_rollback_across_messages_events_queue_and_checkpoint(self):
        f = self.f
        f.begin()
        f.add("one")
        f.add("two")
        f.world.execute("""CREATE TRIGGER fail_test BEFORE INSERT ON runtime_turns
            WHEN NEW.source_seq=2 BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            f.poll()
        self.assertEqual(f.rows("runtime_channels")[0]["cursor_seq"], 0)
        self.assertEqual(f.rows(), [])
        self.assertEqual(f.rows("outbox_events"), [])
        self.assertEqual(len(f.rows("messages")), 1)
        f.world.execute("DROP TRIGGER fail_test")
        self.assertEqual(f.poll()[0]["queued"], 2)

    def test_restore_cannot_silently_advance_across_replaced_or_truncated_source(self):
        f = self.f
        f.ready()
        f.sql("UPDATE messages SET request_id='linked' WHERE uid='first'")
        self.assertEqual(f.poll(), ({}, True))
        f.sql("UPDATE messages SET content='changed' WHERE uid='first'")
        with self.assertRaises(Discontinuity):
            f.poll()
        f.sql("DELETE FROM messages")
        with self.assertRaises(Discontinuity):
            f.poll()
        self.assertEqual(len(f.rows()), 1)

    def test_history_boundary_must_be_rechecked_across_pages(self):
        f = self.f
        f.add("one")
        f.add("two")
        f.begin()
        f.poll(limit=1)
        f.sql("UPDATE messages SET uid='different' WHERE uid='two'")
        with self.assertRaises(Discontinuity):
            f.poll()
        self.assertEqual(f.rows("runtime_channels")[0]["cursor_seq"], 1)

    def test_duplicate_and_concurrent_polls(self):
        f = self.f
        f.begin()
        f.add("a")
        stale = f.source.page(Mark(), Mark())
        f.poll()
        with self.assertRaises(inbox.Stale):
            inbox.receive(f.world, f.target, stale, now=NOW)
        f.add("b")
        p = f.source.page(stale.head, Mark())
        same = replace(p, rows=(replace(p.rows[0], message=stale.rows[0].message),))
        self.assertEqual(
            inbox.receive(f.world, f.target, same, now=NOW), {"duplicate": 1}
        )
        self.assertEqual(len(f.rows()), 1)
        self.assertEqual(len(f.rows("outbox_events")), 1)

    def test_malformed_batch_or_wrong_scope(self):
        f = self.f
        f.begin()
        f.add("one")
        f.add("m:unrelated:1:someone:f")
        with self.assertRaises(Discontinuity):
            f.poll()
        self.assertEqual(f.rows("outbox_events"), [])
        f.sql("UPDATE messages SET uid='other', is_own=9 WHERE uid<>'one'")
        with self.assertRaises(Discontinuity):
            f.poll()
        self.assertEqual(f.rows(), [])
        with self.assertRaises(inbox.Stale):
            inbox.begin(f.world, f.target, V3Tail(f.source_path, 2, "other"), now=NOW)

    def test_no_shift_to_a_new_account_or_reactivated_room(self):
        f = self.f
        f.begin()
        f.add("one")
        f.world.execute("UPDATE account_groups SET state='inactive'")
        with self.assertRaises(inbox.Stale):
            f.poll()
        f.world.execute("UPDATE account_groups SET state='active', version=version+1")
        with self.assertRaises(inbox.Stale):
            f.poll()
        other = inbox.Binding.select(f.world, f.target.account, f.target.room)
        with self.assertRaises(inbox.Stale):
            inbox.begin(f.world, other, f.source, now=NOW)
        self.assertEqual(f.rows(), [])

    def test_never_reassign_same_local_id_to_changed_content(self):
        f = self.f
        f.ready()
        f.add("different", content="changed")
        cursor = f.rows("runtime_channels")[0]
        p = f.source.page(Mark(cursor["cursor_seq"], cursor["cursor_key"]), Mark())
        bad = replace(
            p,
            rows=(
                replace(
                    p.rows[0], message=dict(p.rows[0].message, source_local_id="first")
                ),
            ),
        )
        with self.assertRaises(Discontinuity):
            inbox.receive(f.world, f.target, bad, now=NOW)
        self.assertEqual(len(f.rows()), 1)

    def test_v2_upgrade_preserves_authority_and_does_not_touch_source(self):
        with closing(db.connect_memory()) as w:
            with (
                patch.object(schema_world, "WORLD_SCHEMA_VERSION", 2),
                patch.object(schema_world, "MIGRATIONS", schema_world.MIGRATIONS[:2]),
            ):
                self.assertEqual(schema_world.init(w).version, 2)
                gid = schema_world.ensure_global_scope(w)
                old = [tuple(r) for r in w.execute("SELECT * FROM schema_migrations")]
            self.assertTrue(schema_world.init(w).created)
            self.assertFalse(schema_world.init(w).created)
            self.assertEqual(schema_world.ensure_global_scope(w), gid)
            self.assertEqual(
                old,
                [
                    tuple(r)
                    for r in w.execute(
                        "SELECT * FROM schema_migrations WHERE version<3"
                    )
                ],
            )
            self.assertEqual(db.foreign_key_violations(w), [])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
