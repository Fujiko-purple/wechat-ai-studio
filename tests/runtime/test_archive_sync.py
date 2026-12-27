"""Disposable archives and simulated pages only. No WeChat or network access."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wxbot_studio.access.ingest import ingest_messages
from wxbot_studio.access.tail import Discontinuity, V3Tail
from wxbot_studio.runtime import archive_sync as sync
from wxbot_studio.storage import db, schema_world, schema_index, worklog


class Adapter:
    def __init__(self, path):
        self.path = path
        self.fetch = lambda page: page

    def tail(self, entry, room):
        feed = V3Tail(self.path, room, entry["group_key"])
        read = feed.page
        feed.page = lambda *a, **kw: self.fetch(read(*a, **kw))
        return feed


def alpha(page):
    rows = []
    for frame in page.rows:
        data = dict(source="alpha", stream=page.stream_id, is_own=0)
        msg = dict(frame.message, raw_payload=json.dumps(data))
        rows.append(replace(frame, message=msg))
    return replace(page, rows=tuple(rows))


class ArchiveSync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.path, self.index = folder / "world.db", folder / "index.db"
        self.world = db.connect(self.path)
        self.addCleanup(self.world.close)
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        with closing(db.connect(self.index)) as index:
            schema_index.init(index)
        self.adapter = Adapter(folder / "synthetic.db")
        self.source = db.connect(self.adapter.path)
        self.addCleanup(self.source.close)
        self.source.execute("""CREATE TABLE messages(
            group_id TEXT, uid TEXT, ts INTEGER, sender TEXT, speaker TEXT,
            content TEXT, is_own INTEGER, created_at INTEGER, request_id TEXT)""")
        self.entry = dict(subject="wxid_bot", binding="acct-1", account_name="示例助手",
                          group_key="room@chatroom", group_name="示例班级")

    def add(self, uid, *, group=None, ts=1600000000, content="@示例助手 演示"):
        self.source.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                            (group or self.entry["group_key"], uid, ts,
                             "wxid_alice", "小禾", content, 0, ts, ""))

    def pull(self, *, kind="archive", entry=None, **opts):
        return sync.sync_page(self.path, self.index, entry or self.entry, self.adapter, kind=kind, **opts)

    def state(self, kind="archive", entry=None):
        return sync.describe(self.path, entry or self.entry, kind=kind)

    def count(self, table):
        return self.world.execute("SELECT count(*) FROM " + table).fetchone()[0]

    def test_discovery_does_not_write_and_history_preserves_late_messages(self):
        self.add("a")
        self.add("excluded", group="other@chatroom")
        self.add("b")
        self.assertEqual(self.state()["state"], "new")
        self.assertEqual(self.count("accounts"), 0)
        self.assertFalse(worklog.location(self.path).exists())
        first = self.pull(limit=1)
        self.assertEqual((first["cursor"], first["head"], first["added"], first["more"]), (1, 3, 1, True))
        self.assertEqual(self.state()["state"], "partial")
        self.assertTrue(self.state()["synced_at"].endswith("Z"))
        last = self.pull()
        self.assertEqual((last["cursor"], last["more"], last["index_pending"]), (3, False, False))
        self.assertEqual(self.state()["state"], "synced")
        self.add("late", ts=1500000000)
        self.assertEqual(self.pull()["added"], 1)
        self.assertEqual(self.pull()["added"], 0)
        self.assertEqual(self.count("messages"), 3)
        self.assertEqual(self.count("outbox_events"), 3)
        for table in ("runtime_channels", "runtime_turns", "runtime_receipts", "proposals", "channel_sessions"):
            self.assertEqual(self.count(table), 0)
        with closing(db.connect(self.index, readonly=True)) as ix:
            self.assertEqual(ix.execute("SELECT count(*) FROM message_docs").fetchone()[0], 3)
            hits = ix.execute("SELECT count(*) FROM fts_messages WHERE fts_messages MATCH '演示'").fetchone()[0]
            self.assertEqual(hits, 3)

    def test_migrated_archive_deduplicates_and_existing_labels_remain_local(self):
        self.add("old")
        self.add("new")
        self._existing()
        old = self.adapter.tail(self.entry, 3).page(sync.Mark(), sync.Mark(), limit=1).rows[0]
        self.assertEqual(ingest_messages(self.world, [old.message]).inserted, 1)
        self.assertEqual(self.state()["state"], "ready")
        result = self.pull()
        self.assertEqual((result["account"], result["room"], result["duplicates"], result["added"]), (2, 3, 1, 1))
        self.assertEqual(self.count("outbox_events"), 2)
        self.assertEqual(self.world.execute("SELECT name FROM groups").fetchone()[0], "自定群名")
        self.assertEqual(self.world.execute("SELECT display_name FROM accounts").fetchone()[0], "自定昵称")

    def _existing(self):
        self.world.executescript("""
            INSERT INTO scopes VALUES(2,'account','acct-1',''),(3,'group','room@chatroom','');
            INSERT INTO accounts VALUES(2,'account','acct-1','wxid_bot','自定昵称',1,'','');
            INSERT INTO groups VALUES(3,'group','room@chatroom','自定群名',1,'{}','','');
            INSERT INTO account_groups VALUES(2,3,'active',1,'');
        """)

    def test_one_group_two_authorised_accounts_but_no_new_grant(self):
        self.add("a")
        self.pull()
        second = dict(self.entry, binding="acct-2", subject="wxid_fall")
        self.assertEqual(self.state(entry=second)["state"], "blocked")
        with self.assertRaises(ValueError):
            self.pull(entry=second)
        self.assertEqual(self.count("accounts"), 1)
        self.world.executescript("""
            INSERT INTO scopes VALUES(4,'account','acct-2','');
            INSERT INTO accounts VALUES(4,'account','acct-2','wxid_fall','同名',1,'','');
            INSERT INTO account_groups VALUES(4,3,'active',1,'');
        """)
        self.assertEqual(self.pull(entry=second)["duplicates"], 1)
        self.add("b")
        self.assertEqual(self.pull(entry=second)["added"], 1)
        self.assertEqual(self.state()["cursor"], 1)
        self.assertEqual(self.pull()["duplicates"], 1)
        self.assertEqual(self.count("messages"), 2)

    def test_no_automatic_reactivation_or_identity_changes(self):
        self._existing()
        for table, field, bad, good in [
            ("accounts", "enabled", 0, 1), ("groups", "enabled", 0, 1),
            ("account_groups", "state", "inactive", "active")
        ]:
            self.world.execute(f"UPDATE {table} SET {field}=?", (bad,))
            self.assertEqual(self.state()["state"], "blocked")
            with self.assertRaises(ValueError):
                self.pull()
            self.assertEqual(self.world.execute(f"SELECT {field} FROM {table}").fetchone()[0], bad)
            self.world.execute(f"UPDATE {table} SET {field}=?", (good,))
        self.assertEqual(self.state(entry=dict(self.entry, subject="wxid_fall"))["state"], "blocked")
        self.assertEqual(self.state(entry=dict(self.entry, group_key="direct"))["state"], "blocked")
        self.pull()
        self.world.execute("UPDATE account_groups SET version=version+1")
        self.assertEqual(self.state()["state"], "blocked")

    def test_repeated_local_id_or_changed_anchor_does_not_move_cursor(self):
        self.add("a")
        self.pull()
        self.add("b")
        self.add("a", content="有冲突")
        with self.assertRaises(Discontinuity):
            self.pull()
        self.assertEqual(self.state()["cursor"], 1)
        self.assertEqual(self.count("messages"), 1)
        self.source.execute("UPDATE messages SET content='已改变' WHERE uid='a'")
        with self.assertRaises(Discontinuity):
            self.pull()
        self.assertEqual(self.state()["cursor"], 1)

    def test_failure_in_first_page_rolls_back_bindings_and_earlier_rows(self):
        self.add("a")
        self.add("b")
        self.world.execute("""CREATE TRIGGER fail BEFORE INSERT ON messages
            WHEN new.source_local_id='b' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaises(Discontinuity):
            self.pull()
        for table in ("accounts", "account_groups", "groups", "messages", "outbox_events"):
            self.assertEqual(self.count(table), 0)
        self.assertEqual(self.state()["state"], "new")
        self.world.execute("DROP TRIGGER fail")
        self.add("a", content="同一页冲突")
        with self.assertRaises(Discontinuity):
            self.pull()
        self.assertEqual(self.count("messages"), 0)

    def test_crash_between_world_commit_and_checkpoint_replays_without_duplicates(self):
        self.add("a")
        with patch.object(sync, "_save", side_effect=OSError()), self.assertRaises(OSError):
            self.pull()
        self.assertEqual(self.count("messages"), 1)
        self.assertEqual(self.state()["cursor"], 0)
        retry = self.pull()
        self.assertEqual((retry["added"], retry["duplicates"], retry["index_pending"]), (0, 1, False))
        self.assertEqual(self.count("outbox_events"), 1)

    def test_index_failure_retries_even_when_no_more_messages(self):
        self.add("a")
        with patch.object(sync.isolated, "sync_messages", side_effect=sqlite3.OperationalError()):
            self.assertTrue(self.pull()["index_pending"])
        self.assertEqual(self.state()["cursor"], 1)
        self.assertFalse(self.pull()["index_pending"])
        with closing(db.connect(self.index, readonly=True)) as ix:
            self.assertEqual(ix.execute("SELECT count(*) FROM message_docs").fetchone()[0], 1)

    def test_index_never_advances_past_pending_knowledge(self):
        self.world.execute("""INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,created_at)
                              VALUES('object','1','upsert','')""")
        self.add("a")
        self.assertTrue(self.pull()["index_pending"])
        self.assertEqual(self.count("messages"), 1)
        with closing(db.connect(self.index, readonly=True)) as ix:
            self.assertEqual(schema_index.meta(ix)["synced_seq"], "0")

    def test_incomplete_or_wrong_scope_page_never_creates_a_binding(self):
        self.add("a")
        for change in (
            lambda p: replace(p, rows=()),
            lambda p: replace(p, stream_id="unrelated"),
            lambda p: replace(p, rows=(replace(p.rows[0], message=dict(
                p.rows[0].message, group_scope_id=9)),)),
        ):
            self.adapter.fetch = change
            with self.assertRaises(Discontinuity):
                self.pull()
            self.assertEqual(self.count("account_groups"), 0)

    def test_different_alpha_stream_cannot_resume_an_uncheckpointed_first_page(self):
        self.adapter.fetch = alpha
        self.add("a")
        with patch.object(sync, "_save", side_effect=OSError()), self.assertRaises(OSError):
            self.pull(kind="alpha")
        old = self.adapter.path
        new = old.with_name("another-source.db")
        with closing(db.connect(new)) as another:
            self.source.backup(another)
        self.adapter.path = new
        with self.assertRaises(Discontinuity):
            self.pull(kind="alpha")
        self.adapter.path = old
        self.assertEqual(self.pull(kind="alpha")["duplicates"], 1)

    def test_no_foreign_message_identifiers_or_different_alpha_account(self):
        self.add("a")
        self.adapter.fetch = alpha
        self.assertEqual(self.pull(kind="alpha")["added"], 1)
        self.assertEqual(self.state()["state"], "blocked")
        self.assertEqual(self.state("alpha", dict(self.entry, binding="other"))["state"], "blocked")
        self.add("b")
        self.assertEqual(self.pull(kind="alpha")["added"], 1)
        self.world.execute("INSERT INTO messages(msg_uid,group_scope_id,ts_ms,created_at) VALUES('x',3,1,'')")
        self.assertEqual(self.state("alpha")["state"], "blocked")
        with self.assertRaises(ValueError):
            self.pull(kind="alpha")

    def test_no_alpha_into_existing_archive(self):
        self.add("a")
        self.pull()
        self.adapter.fetch = alpha
        self.assertEqual(self.state("alpha")["state"], "blocked")
        with self.assertRaises(ValueError):
            self.pull(kind="alpha")

    def test_racing_writer_or_revocation_during_unlocked_io(self):
        self.pull()
        self.add("a")

        def race(page):
            self.adapter.fetch = lambda p: p
            self.pull()
            return page

        self.adapter.fetch = race
        with self.assertRaises(worklog.Conflict):
            self.pull()
        self.assertEqual(self.count("messages"), 1)
        self.add("b")

        def revoke(page):
            self.world.execute("UPDATE account_groups SET state='inactive'")
            return page

        self.adapter.fetch = revoke
        with self.assertRaises(ValueError):
            self.pull()
        self.assertEqual(self.count("messages"), 1)
        self.assertEqual(self.state()["state"], "blocked")


if __name__ == "__main__":
    unittest.main()
