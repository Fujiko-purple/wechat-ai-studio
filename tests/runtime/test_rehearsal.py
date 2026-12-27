"""Exercise the exact customer console with disposable SQLite sources and a capture-only model."""

from contextlib import contextmanager, closing
from dataclasses import replace
import os
import re
import sys
import unittest
from unittest.mock import patch

from runtime_fixture import Fixture, ROOT

sys.path.insert(0, str(ROOT / "tools"))
from fastapi.testclient import TestClient
from build_text_index import build
from wxbot_studio.admin.app import create_app
from wxbot_studio.core.config import deep_merge
from wxbot_studio.curator import shadow
from wxbot_studio.pipeline import preferences
from wxbot_studio.storage import db, worklog
from wxbot_studio.storage.jobs import current_ms
from wxbot_studio.runtime import isolated, inbox, observe
from wxbot_studio.search.text_snapshot import verify_snapshot
from wxbot_studio.search.tokenizer import tokenize


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.f = f = Fixture(self)
        self.where = dict(account=f.target.account, room=f.target.room)
        f.clock = current_ms()
        self.address = "http://127.0.0.1:8897"
        self.cfg = replace(
            f.cfg,
            raw=deep_merge(
                f.cfg.raw,
                dict(
                    paths=dict(index_db=build(f.path.parent)["candidate"]),
                    admin=dict(host="127.0.0.1", port=8897),
                    v3=dict(db_path=str(f.source_path)),
                    bot=dict(persona="这是已审核的群人设。"),
                ),
            ),
        )
        self.app = app = create_app(self.cfg)
        self.controller = app.state.rehearsal
        self.addCleanup(self.controller.close)
        self.client = client = TestClient(app, base_url=self.address)
        self.addCleanup(client.close)
        page = client.get("/rehearsal")
        self.assertEqual(page.status_code, 200)
        self.headers = {
            "origin": self.address,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"', page.text
            )[1],
        }
        self.spec = dict(**self.where, minutes=5, turns=0, profile=False)

    def post(self, action, body, status=200):
        result = self.client.post(
            "/api/rehearsal/" + action, headers=self.headers, json=body
        )
        self.assertEqual(result.status_code, status, result.text[:300])
        return result.json()

    def test_daily_settings_are_inert_until_reviewed_and_use_the_current_group(self):
        self.assertEqual(self.client.get("/rooms/daily").status_code,200)
        def request(action,body,status=200):
            r=self.client.post("/api/daily/"+action,json=body,headers=self.headers)
            self.assertEqual(r.status_code,status,r.text[:160])
            return r.json()
        self.assertEqual(self.client.post("/api/daily/open",json={}).status_code,403)
        data=request("status",self.where)
        self.assertFalse(data["enabled"])
        self.assertFalse(worklog.location(self.f.path).exists())
        plan=dict(**self.where,at="03:00",revision=0,calls=8,members=[data["people"][0]["member"]])
        with patch.dict(os.environ,{"STUDIO_EVAL_KEY":"synthetic-temporary"}):
            review=request("preview",plan)
            self.assertNotIn("synthetic-temporary",str(review))
            self.assertFalse(worklog.location(self.f.path).exists())
            request("enable",dict(plan,ticket=review["ticket"],confirm=True))
            self.assertTrue(request("status",self.where)["enabled"])
            request("pause",dict(self.where,revision=1,confirm=True))
            self.assertFalse(request("status",self.where)["enabled"])
        self.assertEqual(self.f.rows("proposals"),[])

    def test_get_open_and_preview_are_inert_and_body_is_closed(self):
        self.assertFalse(self.controller.current)
        self.assertEqual(
            self.client.post("/api/rehearsal/preview", json=self.spec).status_code, 403
        )
        self.assertFalse(self.post("open", {})["warning"])
        self.assertFalse(self.post("status", self.where)["active"])
        info = self.post("preview", self.spec)
        self.assertEqual(info["calls"], 0)
        self.assertNotIn("wxid_", str(info))
        self.assertNotIn(self.f.path.name, str(info))
        self.post("start", dict(self.spec, confirm=False, ticket=info["ticket"]), 400)
        self.post(
            "start",
            dict(self.spec, confirm=True, ticket=info["ticket"], minutes=15),
            409,
        )
        self.post("preview", dict(self.spec, turns=True), 400)
        self.post("preview", dict(self.spec, path="../not-allowed"), 400)
        self.post("preview", dict(self.spec, account=4), 409)
        self.post("preview", dict(self.spec, profile=True), 400)
        with patch.dict(os.environ, {"STUDIO_EVAL_KEY": ""}):
            self.post("preview", dict(self.spec, turns=1), 409)
        self.assertFalse(worklog.location(self.f.path).exists())
        self.assertFalse(self.controller.current)

    def test_start_stop_and_one_use_ticket(self):
        self.f.add("backfill")
        args = dict(
            self.spec, confirm=True, ticket=self.post("preview", self.spec)["ticket"]
        )
        first = self.post("start", args)
        self.post("start", args, 409)
        self.post("stop", dict(self.where, key="wrong"), 400)
        self.post("stop", dict(self.where, key="0" * 24), 409)
        self.post("stop", dict(self.where, key=first["key"]))
        self.controller.current.thread.join(timeout=10)
        self.assertEqual(self.post("status", self.where)["phase"], "cancelled")
        self.post("start", args, 409)
        self.assertFalse(worklog.location(self.f.path).exists())
        self.assertFalse(self.f.rows("runtime_channels"))

    def test_preparation_under_arrivals_and_reopen_indexes_match(self):
        f = self.f
        f.add("before")
        selected = isolated.selection(self.cfg, **self.where)
        start = selected.source.head()
        f.add("question")
        with isolated.prepare(self.cfg, selected, start=start) as session:
            self.assertEqual(session.fetch(), dict(received=2, backfill=1, queued=1))
            self.assertFalse(session.fetch())
            world = session.cfg.path("paths.world_db")
            index = session.cfg.path("paths.index_db")
            verified = verify_snapshot(world, index)
            self.assertEqual(verified["messages"], 3)
            row = session.index.execute(
                "SELECT tokenized_content FROM message_docs WHERE ts_ms>=? LIMIT 1",
                (f.clock - 1000,),
            ).fetchone()
            stored = session.world.execute(
                "SELECT content FROM messages WHERE source_local_id='before'"
            ).fetchone()
            self.assertEqual(row[0], tokenize(stored[0]))
        self.assertFalse(world.parent.exists())
        self.assertEqual(len(f.rows("messages")), 1)
        self.assertEqual(len(f.rows("runtime_channels")), 0)

    @patch.dict(os.environ, {"STUDIO_EVAL_KEY": "unit-test-credential"})
    def test_synthetic_follow_up_receipts_metered_scoped_and_discarded(self):
        f = self.f
        f.add("backfill")
        spec = dict(self.spec, turns=1, profile=True)
        args = dict(spec, confirm=True, ticket=self.post("preview", spec)["ticket"])
        prepare = isolated.prepare
        paths = []

        @contextmanager
        def in_motion(*a, **kw):
            with prepare(*a, **kw) as session:
                paths.append(session.cfg.path("paths.world_db"))
                f.clock = current_ms()
                f.add("hint", "小禾负责签到。", when=f.clock - 2000)
                f.add("question")
                yield session

        with (
            patch.object(isolated, "prepare", in_motion),
            patch.object(observe.OpenAICompatClient, "complete", side_effect=f.fake),
        ):
            self.post("start", args)
            self.controller.current.thread.join(timeout=10)
        value = self.post("status", self.where)
        self.assertEqual(value["phase"], "finished", value)
        self.assertEqual(
            (value["simulated"], value["calls"], value["tokens"]), (1, 2, 1020)
        )
        self.assertIn("小禾", value["records"][0]["answer"])
        self.assertEqual([r.spec.model_id for r in f.fake.requests], [shadow.MODEL] * 2)
        self.assertIn("这是已审核的群人设", str(f.fake.reply_requests[0].messages))
        self.assertNotIn("这是已审核的群人设", str(f.fake.router_requests[0].messages))
        self.assertNotIn("wxid_", str(f.fake.requests))
        self.assertNotIn("unit-test-credential", str(value))
        self.assertFalse(paths[0].parent.exists())
        self.assertFalse(f.rows("turn_traces"))
        self.assertEqual(len(f.rows("messages")), 1)
        with worklog.open_work(f.path) as log:
            rows = [
                tuple(r) for r in log.execute("SELECT state,meta FROM studio_trials")
            ]
            self.assertEqual(len(rows), 2)
            self.assertNotIn("签到", str(rows))
        usage = self.client.post(
            "/api/activity",
            headers=self.headers,
            json=dict(mode="usage", purpose="rehearsal", **self.where),
        )
        self.assertEqual(usage.status_code, 200)
        self.assertIn("rehearsal", usage.text)
        with patch.object(
            observe, "current_ms", return_value=value["ended"] + observe.LIFETIME_MS
        ):
            self.assertEqual(self.post("status", self.where)["records"], [])
        self.assertNotIn("签到", str(self.app.state.runtime.read()))
        f.world.execute("UPDATE account_groups SET state='inactive'")
        self.post("status", self.where, 409)

    @patch.dict(os.environ, {"STUDIO_EVAL_KEY": "unit-test-credential"})
    def test_active_profile_version_pins_consent_and_stops_future_calls(self):
        f = self.f
        body = dict(self.spec, turns=3, profile=True)
        pending = self.post("preview", body)
        selected = isolated.selection(
            self.cfg, **self.where, profile=True, default_persona="原规则"
        )
        saved = dict(preferences.DEFAULTS, persona="新规则")
        worklog.save(f.path, selected.owner, 0, "activate", saved, "test")
        self.post("start", dict(body, ticket=pending["ticket"], confirm=True), 409)
        with self.assertRaises(inbox.Stale):
            isolated.verify_origin(self.cfg, selected, profile=True)
        plain = isolated.selection(self.cfg, **self.where)
        self.assertNotIn("新规则", plain.persona)
        self.assertEqual(plain.revision, 0)

    def test_feature_configuration_is_copied_and_later_changes_stop_rehearsal(self):
        from wxbot_studio.runtime.games import service as games
        from wxbot_studio.ontology import media_assets
        f = self.f
        current = games.status(self.cfg, **self.where, mode="runtime", now_ms=f.clock)
        games.update(self.cfg, **self.where, mode="runtime", revision=current["revision"],
                     config=dict(current["config"], enabled=True, inherit=False), now_ms=f.clock)
        selected = isolated.selection(self.cfg, **self.where)
        with isolated.prepare(self.cfg, selected) as session:
            copied = games.status(session.cfg, **self.where, mode="runtime", now_ms=f.clock)
            self.assertTrue(copied["config"]["enabled"])
            media_assets.save_preferences(f.world, f.target.account, 0,
                dict(images_enabled=True, window_seconds=180, max_count=3))
            with self.assertRaises(inbox.Stale):
                isolated.verify_origin(self.cfg, selected, profile=False)

    def test_preflight_rejects_wrong_index_shared_path_and_unsafe_flags(self):
        f = self.f
        selected = isolated.selection(self.cfg, **self.where)
        wrong = replace(
            self.cfg, raw=deep_merge(self.cfg.raw, dict(v3=dict(db_path=str(f.path))))
        )
        with self.assertRaises(shadow.Refused):
            isolated.selection(wrong, **self.where)
        wrong = replace(
            self.cfg, raw=deep_merge(self.cfg.raw, dict(bot=dict(shadow_mode=False)))
        )
        with self.assertRaises(shadow.Refused):
            isolated.selection(wrong, **self.where)
        with closing(db.connect(self.cfg.path("paths.index_db"))) as cache:
            cache.execute("UPDATE message_docs SET content_hash='broken'")
        with self.assertRaises(shadow.Refused), isolated.prepare(self.cfg, selected):
            pass
        self.assertFalse(f.rows("runtime_channels"))

    def test_passive_mode_has_no_model_and_no_persistent_effect(self):
        self.f.add("a")
        selected = isolated.selection(self.cfg, **self.where)
        watch = observe.Watch(
            self.cfg, selected, observe.Plan(), self.app.state.runtime
        )
        with patch.object(observe, "OpenAICompatClient") as model:
            watch.run(once=True)
        model.assert_not_called()
        self.assertEqual(watch.snapshot()["phase"], "finished")
        self.assertEqual(watch.snapshot()["backfill"], 1)
        self.assertFalse(worklog.location(self.f.path).exists())


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
