"""Ordinary consoles expose actual archives; fixed examples require explicit intent."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_studio import fixture
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.examples import ASSETS
from wxbot_studio.core.config import deep_merge
from wxbot_studio.storage import db


class Examples(unittest.TestCase):
    def setUp(self):
        self.tmp, initial, _ = fixture()
        self.cfg = initial.app.state.cfg
        initial.close()
        self.base = "http://127.0.0.1:" + str(self.cfg.get("admin.port"))

    def client(self, env="local", flag=None):
        raw = deep_merge(self.cfg.raw, dict(app=dict(environment=env)))
        if flag is not None:
            raw["admin"]["show_examples"] = flag
        return TestClient(create_app(replace(self.cfg, raw=raw)), base_url=self.base)

    def test_local_default_hides_routes_assets_and_sample_fill_without_changing_archives(self):
        with closing(db.connect(self.tmp / "world.db")) as world:
            world.execute("UPDATE groups SET name='测试群'")
            before = world.execute("PRAGMA data_version").fetchone()[0]
            with self.client() as client, patch("wxbot_studio.admin.data_studio.OpenAICompatClient", side_effect=AssertionError):
                for page in ("/studio", "/assistant", "/views", "/context/trace-1"):
                    response = client.get(page)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('data-show-examples="false"', response.text)
                    for hidden in ("/examples/context", "/views/demo", "reply-layout.json", "answer-study.json", 'id="example"'):
                        self.assertNotIn(hidden, response.text)
                self.assertIn("从群聊记录选择原题", client.get("/studio").text)
                for path in ("/examples/context", "/views/demo", *ASSETS, "/static/TURN-EXAMPLE.JSON", "/static/%74urn-example.json"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 404, path)
                    self.assertNotIn("星桥创作社", response.text)
                page = client.get("/studio")
                csrf = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
                response = client.post("/api/studio/groups", json={}, headers={"origin": self.base, "x-csrf-token": csrf})
                self.assertEqual(response.status_code, 200)
                self.assertIn("测试群", response.text)
                self.assertEqual(client.get("/views/map").status_code, 200)
                self.assertEqual(client.get("/static/atlas-live.js").status_code, 200)
                tarot = client.get("/rooms/games")
                self.assertEqual(tarot.status_code, 200)
                self.assertNotIn('id="games-play"', tarot.text)
                self.assertNotIn('value="practice"', tarot.text)
                headers = {"origin": self.base, "x-csrf-token": csrf}
                self.assertEqual(client.post("/api/games/open", json={}, headers=headers).json()["players"], {})
                for action, body in (("play", dict(account=3, room=2, player="one", command="抽塔罗", event="no-fictional-data")),
                                     ("simulate", {}), ("status", dict(account=3, room=2, mode="practice"))):
                    self.assertEqual(client.post("/api/games/" + action, json=body, headers=headers).status_code, 403)
                self.assertEqual(client.post("/api/games/status", json=dict(account=3, room=2, mode="runtime"), headers=headers).status_code, 200)
            self.assertEqual(world.execute("PRAGMA data_version").fetchone()[0], before)

    def test_isolated_environments_or_explicit_true_can_read_developer_examples(self):
        for env, flag in (("test", None), ("practice", None), ("local", True)):
            with self.subTest(environment=env, flag=flag), self.client(env, flag) as client:
                self.assertIn('data-show-examples="true"', client.get("/studio").text)
                self.assertEqual(client.get("/examples/context").status_code, 200)
                self.assertEqual(client.get("/views/demo").status_code, 200)
                self.assertEqual(client.get("/static/turn-example.json").json()["group"], "星桥创作社")

    def test_explicit_false_overrides_practice_and_truthy_strings_do_not_enable(self):
        for flag in (False, "true", 1):
            with self.subTest(flag=flag), self.client("practice", flag) as client:
                self.assertEqual(client.get("/examples/context").status_code, 404)
                self.assertEqual(client.get("/static/atlas-data.js").status_code, 404)
                self.assertNotIn("reply-layout.js", client.get("/studio").text)


if __name__ == "__main__":
    unittest.main()
