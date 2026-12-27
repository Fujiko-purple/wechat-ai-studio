"""Opt-in, temporary plaintext archive and loopback-only administrative API."""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_HEADER
from wxbot_studio.core.config import Config
from wxbot_studio.runtime import archive_bridge
from wxbot_studio.storage import db, schema_index, schema_world, worklog

URL = "http://127.0.0.1:18895"
DISCOVER = "/api/archive-sync/status"
SYNC = "/api/archive-sync/sync"


class ArchiveSourceAPI(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = base / "work"
        self.home.mkdir()
        folder = base / "source" / "data"
        folder.mkdir(parents=True)
        self.reg = folder / "accounts.json"
        self.registration = dict(id="acct-test", subject_id="wxid_demo", display_name="示例助手",
                                 enabled=True, groups=[dict(id="101@chatroom", label="春游")])
        self.save()
        self.origin = folder / "bot.db"
        self.writer = stack.enter_context(closing(db.connect(self.origin)))
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("""CREATE TABLE messages(
            group_id TEXT, uid TEXT, ts INTEGER, sender TEXT, speaker TEXT, content TEXT,
            is_own INTEGER, created_at INTEGER, request_id TEXT)""")
        self.add(1)
        self.add(2, group="100@chatroom")
        self.path = self.home / "world.db"
        self.world = stack.enter_context(closing(db.connect(self.path)))
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        with closing(db.connect(self.home / "index.db")) as ix:
            schema_index.init(ix)
        self.config = Config(raw=dict(
            paths=dict(world_db=str(self.path), index_db=str(self.home / "index.db")),
            archive_sync=dict(enabled=True, kind="archive", archive_root=str(folder.parent),
                              inspect_login=True), admin=dict(port=18895),
        ), base_dir=self.home)
        stack.enter_context(patch("wxbot_studio.access.alpha_archive.login_hint", return_value="wxid_demo"))
        stack.enter_context(patch("wxbot_studio.admin.archive_source.client_status", return_value="running"))
        self.app, self.client = self.launch()

    def launch(self, offline=True):
        app = create_app(self.config, offline_govern=offline)
        if app.state.archive_source:
            self.stack.callback(app.state.archive_source.close)
        client = self.stack.enter_context(TestClient(app, base_url=URL))
        client.get("/api/health")
        client.headers.update({"Origin": URL, CSRF_HEADER: client.cookies[app.state.policy.csrf_cookie]})
        return app, client

    def save(self):
        self.reg.write_text(json.dumps(dict(accounts={"acct-test": self.registration})), encoding="utf8")

    def add(self, n, group="101@chatroom"):
        self.writer.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                            (group, str(n), 1600000000, "wxid_demo_member", "小禾",
                             "@示例助手 这周去哪里", 0, 1600000000, ""))

    def discover(self, client=None):
        resp = (client or self.client).post(DISCOVER, json={})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["groups"][0]

    def test_discovery_read_only_login_hint_no_raw_source_parameters(self):
        html = self.client.get("/rooms")
        self.assertIn('id="archive-sync"', html.text)
        resp = self.client.post(DISCOVER, json={})
        self.assertEqual(resp.json()["login"], "matched")
        self.assertEqual(resp.json()["group_count"], 1)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        for private in (str(self.origin), "wxid_demo", "101@chatroom", "acct-test"):
            self.assertNotIn(private, resp.text)
        self.assertFalse(worklog.location(self.path).exists())
        self.assertEqual(self.world.execute("select count(*) from groups").fetchone()[0], 0)
        group = self.discover()
        self.assertEqual(group["state"], "new")
        self.assertEqual(group["id"], resp.json()["groups"][0]["id"])
        with patch("wxbot_studio.admin.archive_source.client_status", return_value="stopped"):
            self.assertEqual(self.client.post(DISCOVER, json={}).json()["login"], "recent")
        with patch("wxbot_studio.access.alpha_archive.login_hint", return_value="unrelated"):
            self.assertEqual(self.client.post(DISCOVER, json={}).json()["login"], "other")
        with patch("wxbot_studio.access.alpha_archive.login_hint", return_value=""):
            self.assertEqual(self.client.post(DISCOVER, json={}).json()["login"], "unknown")
        self.assertEqual(list(self.home.glob("archive-read-*")), [])

    def test_new_group_wal_history_and_resumed_incremental_never_send(self):
        key = self.discover()["id"]
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.origin.parent.iterdir()}
        original = sqlite3.connect

        def checked(path, *args, **kwargs):
            self.assertNotIn(self.origin.as_uri(), str(path))
            self.assertNotIn(str(self.origin), str(path))
            return original(path, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=checked):
            result = self.client.post(SYNC, json={"id": key})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["added"], 1)
        self.assertFalse(result.json()["index_pending"])
        self.assertEqual(before, {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                                  for p in self.origin.parent.iterdir()})
        self.assertEqual(self.discover()["local_count"], 1)
        self.assertEqual(self.client.post(SYNC, json={"id": key}).json()["added"], 0)
        self.app.state.archive_source.close()
        self.assertFalse(list(self.home.glob("archive-read-*")))
        self.add(3)
        _, other = self.launch()
        next_key = self.discover(other)["id"]
        self.assertNotEqual(key, next_key)
        self.assertEqual(other.post(SYNC, json={"id": next_key}).json()["added"], 1)
        group = self.discover(other)
        self.assertEqual((group["state"], group["local_count"], group["last_ms"]), ("synced", 2, 1600000000000))
        self.assertTrue(group["synced_at"])
        local = other.post("/api/rooms/open", json={})
        self.assertEqual(local.status_code, 200)
        self.assertEqual(len(local.json()["groups"]), 1)
        self.assertEqual(other.post("/api/channels/start", json={}).status_code, 403)
        for table in ("runtime_turns", "runtime_channels", "runtime_receipts", "proposals", "channel_sessions"):
            self.assertEqual(self.world.execute("select count(*) from " + table).fetchone()[0], 0)
        with worklog.open_work(self.path) as log:
            self.assertEqual(log.execute("select count(*) from jobs").fetchone()[0], 0)

    def test_reject_forged_scopes_cross_origin_and_revocation(self):
        key = self.discover()["id"]
        for payload in (dict(id=key, path="x"), dict(id=key, room=2), {}, dict(id=1)):
            self.assertEqual(self.client.post(SYNC, json=payload).status_code, 400)
        self.assertEqual(self.client.post(SYNC, json={"id": key},
                                         headers={"Origin": "https://invalid.example"}).status_code, 403)
        self.assertEqual(self.client.post(SYNC, json=dict(id="f" * 40)).status_code, 409)
        key = self.discover()["id"]
        self.registration["enabled"] = False
        self.save()
        self.assertEqual(self.client.post(SYNC, json={"id": key}).status_code, 409)
        self.registration.update(enabled=True, state="disabled")
        self.save()
        self.assertEqual(self.client.post(DISCOVER, json={}).json()["groups"], [])
        self.assertEqual(self.world.execute("select count(*) from messages").fetchone()[0], 0)

    def test_busy_copy_fails_closed_no_scratch_leak_or_progress(self):
        key = self.discover()["id"]
        original = archive_bridge.shutil.copyfile

        def mutate(src, dest):
            result = original(src, dest)
            if Path(src).samefile(self.origin):
                with closing(db.connect(self.origin)) as writer:
                    writer.execute("UPDATE messages SET ts=ts+1")
            return result

        with patch.object(archive_bridge.shutil, "copyfile", side_effect=mutate):
            res = self.client.post(SYNC, json=dict(id=key))
        self.assertEqual(res.status_code, 409)
        self.assertFalse(list(self.home.glob("archive-read-*")))
        self.assertEqual(self.discover()["state"], "new")
        self.assertEqual(self.world.execute("select count(*) from messages").fetchone()[0], 0)
        self.assertFalse(worklog.location(self.path).exists())

    def test_not_enabled_on_normal_or_ordinary_offline_servers(self):
        _, normal = self.launch(offline=False)
        self.config.raw["archive_sync"]["enabled"] = False
        _, plain = self.launch()
        for client in (normal, plain):
            self.assertEqual(client.post(DISCOVER, json={}).status_code, 404)
            self.assertNotIn('id="archive-sync"', client.get("/rooms").text)

    def test_source_failure_does_not_disable_local_governance(self):
        self.reg.write_text("invalid", encoding="utf8")
        res = self.client.post(DISCOVER, json={})
        self.assertEqual(res.status_code, 503)
        self.assertNotIn("accounts.json", res.text)
        self.assertEqual(self.client.get("/rooms").status_code, 200)
        self.assertEqual(self.client.get("/govern").status_code, 200)


if __name__ == "__main__":
    unittest.main()
