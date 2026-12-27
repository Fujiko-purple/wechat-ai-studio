"""Plaintext intake uses synthetic files and never contacts a running WeChat."""

from dataclasses import replace
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import hashlib
import json
import unittest

from PIL import Image
from runtime_fixture import Fixture
from test_media_assets import picture
from wxbot_studio.access import image_payload
from wxbot_studio.admin import data_media
from wxbot_studio.core.config import deep_merge
from wxbot_studio.ontology import media_assets as assets
from wxbot_studio.runtime import media_intake as intake
from wxbot_studio.storage import db, schema_media, worklog


class Intake(unittest.TestCase):
    def setUp(self):
        f = self.f = Fixture(self)
        self.w, self.owner, self.room = f.world, f.target.account, f.target.room
        if not worklog.exists(self.w, "media_assets"):
            self.w.executescript(schema_media.DDL)
        self.root = f.path.parent / "plain-images"
        self.root.mkdir()
        self.account_id, self.subject = self.w.execute("SELECT account_id,subject_wxid FROM accounts WHERE scope_id=?", (self.owner,)).fetchone()
        self.cfg = replace(f.cfg, raw=deep_merge(f.cfg.raw, {"media": {"intake_roots": {self.account_id: str(self.root)}}}))
        f.begin()
        f.add("picture-source", "[图片]")
        f.poll()
        self.message = self.w.execute("SELECT " + assets.MESSAGE_COLUMNS + " FROM messages WHERE msg_type='image' ORDER BY rowid DESC LIMIT 1").fetchone()
        self.uid = self.message["msg_uid"]
        self.w.execute("UPDATE messages SET source_local_id='source-picture-1' WHERE msg_uid=?", (self.uid,))
        self.message = self.w.execute("SELECT " + assets.MESSAGE_COLUMNS + " FROM messages WHERE msg_uid=?", (self.uid,)).fetchone()
        self.data = picture()
        self.row = dict(msg_uid=self.uid, group_id=f.target.group_key, sender_wxid=self.message["sender_wxid"],
                        ts_ms=self.message["ts_ms"], file="photo.png", sha256=hashlib.sha256(self.data).hexdigest())
        self.enable(True)

    def enable(self, value):
        version, settings = assets.preferences(self.w, self.owner)
        settings["intake_enabled"] = value
        assets.save_preferences(self.w, self.owner, version, settings)

    def manifest(self, rows=None, **values):
        value = dict(version=1, account_id=self.account_id, subject_wxid=self.subject, items=rows or [self.row])
        value.update(values)
        (self.root / "manifest.json").write_text(json.dumps(value), encoding="utf-8")

    def run_sync(self, **kw):
        return intake.sync(self.cfg, self.w, self.owner, self.room, **kw)

    def test_disabled_and_unmapped_history_stay_readable(self):
        self.enable(False)
        result = intake.status(self.cfg, self.w, self.owner, self.room)
        self.assertFalse(result["present"])
        self.assertEqual(result["rows"][0]["state"], "unmapped")
        self.manifest()
        (self.root / "photo.png").write_bytes(self.data)
        self.assertFalse(self.run_sync()["enabled"])
        self.assertEqual(self.w.execute("SELECT count(*) FROM media_assets").fetchone()[0], 0)

    def test_late_file_retry_idempotency_and_unchanged_source(self):
        self.manifest()
        self.assertEqual(self.run_sync(now_ms=10000)["waiting"], 1)
        self.assertEqual(self.run_sync(now_ms=11000)["deferred"], 1)
        file = self.root / "photo.png"
        file.write_bytes(self.data)
        stamp = file.stat().st_mtime_ns
        self.assertEqual(self.run_sync(now_ms=20000)["bound"], 1)
        self.assertEqual(self.run_sync(now_ms=30000)["bound"], 0)
        self.assertEqual(file.read_bytes(), self.data)
        self.assertEqual(file.stat().st_mtime_ns, stamp)
        self.assertEqual(self.w.execute("SELECT count(*) FROM media_assets").fetchone()[0], 1)
        self.assertEqual(intake.status(self.cfg, self.w, self.owner, self.room)["rows"][0]["state"], "bound")

    def test_source_local_id_matches_without_guessing(self):
        self.manifest([dict(self.row, msg_uid="", source_local_id="source-picture-1")])
        (self.root / "photo.png").write_bytes(self.data)
        self.assertEqual(self.run_sync()["bound"], 1)

    def test_current_picture_can_retry_before_background_delay(self):
        self.manifest()
        self.assertEqual(self.run_sync(now_ms=10000)["waiting"], 1)
        (self.root / "photo.png").write_bytes(self.data)
        self.assertEqual(self.run_sync(now_ms=11000, priority_uid=self.uid, limit=1)["bound"], 1)

    def test_small_batches_do_not_starve_unchecked_older_messages(self):
        rows = [self.row]
        for n in (1, 2):
            uid = "unavailable-photo-" + str(n)
            stamp = self.message["ts_ms"] + n
            self.w.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,ts_ms,msg_type,content,created_at) "
                           "VALUES(?,?,?,?,'image','[图片]','now')",
                           (uid, self.room, self.message["sender_wxid"], stamp))
            rows.append(dict(self.row, msg_uid=uid, ts_ms=stamp))
        self.manifest(rows)
        for now in (1000, 400000, 800000):
            self.assertEqual(self.run_sync(now_ms=now, limit=1)["waiting"], 1)
        with worklog.open_work(self.f.path) as log:
            self.assertEqual(log.execute("SELECT count(*) FROM studio_media_intake").fetchone()[0], 3)

    def test_reject_other_account_group_sender_and_changed_content(self):
        (self.root / "photo.png").write_bytes(self.data)
        self.manifest(account_id="another-account")
        self.assertIn("error", self.run_sync())
        self.manifest([dict(self.row, group_id="foreign@chatroom")])
        self.assertEqual(self.run_sync()["inspected"], 0)
        self.manifest([dict(self.row, sender_wxid="different-person")])
        self.assertEqual(self.run_sync(force=True)["failed"], 1)
        self.manifest()
        (self.root / "photo.png").write_bytes(picture("red"))
        self.assertEqual(self.run_sync(force=True)["failed"], 1)
        self.assertFalse(self.w.execute("SELECT 1 FROM media_assets").fetchone())

    def test_path_escape_and_conflicting_identity_aliases_are_rejected(self):
        self.manifest([dict(self.row, file="../outside.png")])
        self.assertEqual(self.run_sync(force=True)["failed"], 1)
        (self.root / "photo.png").write_bytes(self.data)
        self.manifest([self.row, dict(self.row, msg_uid="", source_local_id="source-picture-1")])
        self.assertEqual(self.run_sync(force=True)["failed"], 2)
        self.assertFalse(self.w.execute("SELECT 1 FROM media_assets").fetchone())

    def test_capture_checks_source_change_and_disabled_setting_inside_transaction(self):
        self.w.execute("UPDATE messages SET content='已更正' WHERE msg_uid=?", (self.uid,))
        with self.assertRaises(assets.MediaError):
            assets.capture(self.w, self.owner, tuple(self.message), self.data)
        self.enable(False)
        with self.assertRaises(assets.MediaError):
            assets.capture(self.w, self.owner, tuple(self.message), self.data)
        self.assertFalse(self.w.execute("SELECT 1 FROM media_assets").fetchone())

    def test_manual_binding_and_disabled_duplicate_are_preserved(self):
        value = dict(name="人工图片", kind="image", block="group", tags=[], description="", enabled=True)
        created = assets.add(self.w, self.owner, self.data, value)
        assets.update(self.w, self.owner, created["id"], 1, dict(value, enabled=False))
        self.manifest()
        (self.root / "photo.png").write_bytes(self.data)
        self.assertEqual(self.run_sync(force=True)["failed"], 1)
        manual = assets.add(self.w, self.owner, picture("red"), dict(value, block="self"))["id"]
        assets.bind_message(self.w, self.owner, self.room, self.uid, manual)
        self.assertEqual(self.run_sync(force=True)["inspected"], 0)
        self.assertEqual(self.w.execute("SELECT asset_id FROM media_message_refs").fetchone()[0], manual)

    def test_settings_compatibility_and_operator_status_dispatch(self):
        version, prior = assets.preferences(self.w, self.owner)
        prior["stickers"]["enabled"] = True
        assets.save_preferences(self.w, self.owner, version, prior)
        version, _ = assets.preferences(self.w, self.owner)
        assets.save_preferences(self.w, self.owner, version, dict(images_enabled=True, window_seconds=200, max_count=2))
        saved = assets.preferences(self.w, self.owner)[1]
        self.assertTrue(saved["intake_enabled"] and saved["stickers"]["enabled"])
        result = data_media.dispatch(self.cfg, "intake", dict(account=self.owner, room=self.room))
        self.assertEqual(result["rows"][0]["uid"], self.uid)
        with self.assertRaises(ValueError):
            data_media.dispatch(self.cfg, "sync_intake", dict(account=self.owner, room=999))

    def test_model_payload_is_bounded_and_does_not_change_library_bytes(self):
        output = BytesIO()
        Image.new("RGB", (2400, 1300), "blue").save(output, format="PNG")
        original = output.getvalue()
        result = image_payload.prepare(original, max_edge=800, max_bytes=16384)
        self.assertLessEqual(result["size"], 16384)
        self.assertEqual(result["width"], 800)
        with Image.open(BytesIO(result["data"])) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertNotIn("exif", decoded.info)
        self.assertEqual(output.getvalue(), original)

    def test_concurrent_intake_creates_one_asset_and_one_binding(self):
        self.manifest()
        (self.root / "photo.png").write_bytes(self.data)

        def once():
            with closing(db.connect(self.f.path)) as world:
                return intake.sync(self.cfg, world, self.owner, self.room, force=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: once(), range(2)))
        self.assertTrue(all(r["failed"] == 0 for r in results))
        self.assertEqual(self.w.execute("SELECT count(*) FROM media_assets").fetchone()[0], 1)
        self.assertEqual(self.w.execute("SELECT count(*) FROM media_message_refs").fetchone()[0], 1)

    def test_http_status_scope_csrf_and_explicit_sync(self):
        from fastapi.testclient import TestClient
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.admin.security import CSRF_COOKIE

        self.manifest()
        (self.root / "photo.png").write_bytes(self.data)
        app = create_app(self.cfg)
        base = "http://127.0.0.1:" + str(app.state.policy.port)
        body = dict(account=self.owner, room=self.room)
        with TestClient(app, base_url=base) as client:
            page = client.get("/media")
            self.assertIn('id="ma-intake"', page.text)
            self.assertIn('id="ma-stickers"', page.text)
            self.assertEqual(client.post("/api/media/sync_intake", json=body).status_code, 403)
            headers = {"origin": base, "x-csrf-token": client.cookies.get(CSRF_COOKIE)}
            status = client.post("/api/media/intake", json=body, headers=headers)
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.json()["rows"][0]["state"], "pending")
            self.assertFalse(self.w.execute("SELECT 1 FROM media_assets").fetchone())
            synced = client.post("/api/media/sync_intake", json=body, headers=headers)
            self.assertEqual(synced.status_code, 200)
            self.assertEqual(synced.json()["bound"], 1)
            invalid = client.post("/api/media/intake", json=dict(body, room=999), headers=headers)
            self.assertNotEqual(invalid.status_code, 200)


if __name__ == "__main__":
    unittest.main()
