"""The opt-in governance registry stays separate from assistant and network tests."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / folder) for folder in ("src", "tools/eval")]

from fastapi.testclient import TestClient
from governance import sample
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app
from wxbot_studio.llm import catalog
from wxbot_studio.storage import db, local_secrets

SCOPE = dict(account=2, room=3)
URL = "/govern/models?account=2&room=3"
API = "/api/govern-models/"
SETTINGS = dict(address="http://127.0.0.1:17863/v1", timeout=42, model="test-demo",
                window=32000, output=4096)
NEW = dict(SCOPE, name="资料室", settings=SETTINGS, enabled=True, version=0, confirm=True, secret="")


class OfflineModelTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.world = self.enterContext(sample())
        self.enterContext(patch.dict(os.environ, STUDIO_EVAL_KEY=""))
        self.discover = self.enterContext(patch.object(catalog, "discover", return_value=["test-demo", "demo-mini"]))

    def open_console(self, flag=True, offline=True, host="127.0.0.1"):
        cfg = self.cfg
        cfg.raw["admin"] = {"manage_govern_models": flag} if flag is not None else {}
        cfg.raw["llm"] = {"providers": [
            dict(provider="启动项", model_id="bootstrap_hidden", context_window=62000,
                 max_output_tokens=4096, base_url="https://example.invalid/v1", api_key="synthetic-startup-only")
        ]}
        policy = AdminSecurityPolicy.from_config(cfg)
        self.origin = "http://127.0.0.1:" + str(policy.port)
        self.client = TestClient(create_app(cfg, offline_govern=offline, policy=policy),
                                 base_url=self.origin, client=(host, 50000))
        self.addCleanup(self.client.close)
        page = self.client.get("/govern")
        self.assertEqual(page.status_code, 200)
        self.headers = {"origin": self.origin, "x-csrf-token": self.client.cookies.get(policy.csrf_cookie)}
        return page.text

    def post(self, action, data=SCOPE):
        return self.client.post(API + action, headers=self.headers, json=data)

    def test_defaults_and_local_gate(self):
        for params in [dict(flag=None), dict(flag="true"), dict(offline=False), dict(host="192.0.2.1")]:
            with self.subTest(params=params):
                self.assertNotIn("data-govern-only", self.open_console(**params))
                expected = 403 if "host" in params else 404
                self.assertEqual(self.client.get(URL).status_code, expected)
                for action in ("list", "models", "save"):
                    self.assertEqual(self.post(action, NEW).status_code, expected)
        self.discover.assert_not_called()

    def test_scoped_actions_only(self):
        self.assertIn("data-govern-only", self.open_console())
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.assertEqual(self.client.get("/govern/models").status_code, 400)
        self.assertEqual(self.client.get("/govern/models?account=2&room=4").status_code, 403)
        self.assertEqual(self.client.get("/assistant").status_code, 403)
        self.assertEqual(self.client.post(API+"save", json=NEW).status_code, 403)
        for target in ["/api/services/save", "/api/assistant/open", "/api/public-search/save",
                       API+"test", API+"probe", API+"check", API+"capabilities"]:
            self.assertEqual(self.client.post(target, headers=self.headers, json=NEW).status_code, 403)
        self.assertEqual(self.post("save", dict(NEW, room=4)).status_code, 403)
        self.assertEqual(self.post("save", dict(NEW, account=True)).status_code, 400)
        self.assertEqual(self.post("list", dict(SCOPE, more=True)).status_code, 403)
        self.assertEqual(self.post("list").json()["registry"], [])
        bootstrap = dict(SCOPE, name="启动项", version=0, confirm=True)
        self.assertEqual(self.post("models", bootstrap).status_code, 403)
        self.discover.assert_not_called()

    def test_registry_lifecycle_without_secrets_or_startup_data(self):
        self.open_console()
        with patch.object(local_secrets, "seal", return_value=b"OPAQUE_CREDENTIAL"), patch.object(
            local_secrets, "unseal", return_value="TEST_CREDENTIAL"
        ):
            record = self.post("save", dict(NEW, secret="TEST_CREDENTIAL"))
            self.assertEqual(record.json(), {"version": 1})
            result = self.post("list")
            entry, = result.json()["registry"]
            self.assertTrue(entry["auth"])
            self.assertTrue(entry["enabled"])
            for key in ["TEST_CREDENTIAL", "OPAQUE_CREDENTIAL", "bootstrap_hidden", "synthetic-startup-only"]:
                self.assertNotIn(key, result.text)
            self.assertEqual(self.post("save", NEW).status_code, 409)
            self.assertEqual(self.post("save", dict(NEW, version=1, settings=dict(SETTINGS, timeout=70))).status_code, 200)
            query = dict(SCOPE, name="资料室", version=2, confirm=True)
            self.assertEqual(self.post("models", query).json()["models"], ["test-demo", "demo-mini"])
            self.assertEqual(self.post("save", dict(NEW, version=2, settings=None, enabled=False)).status_code, 200)
            self.assertFalse(self.post("list").json()["registry"][0]["enabled"])
            self.assertEqual(self.post("save", dict(NEW, version=3, settings=None)).status_code, 200)

            def revoke(*args, **kwargs):
                with closing(db.connect(self.cfg.path("paths.world_db"))) as world:
                    world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
                return ["never_return_this"]

            self.discover.side_effect = revoke
            refused = self.post("models", dict(query, version=4))
            self.assertEqual(refused.status_code, 403)
            self.assertNotIn("never_return_this", refused.text)
            self.assertEqual(self.post("list").status_code, 403)
            self.assertEqual(self.post("save", dict(NEW, version=4)).status_code, 403)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_picker_opens_registry_in_separate_tab_and_keeps_draft(self):
        from playwright.sync_api import sync_playwright

        self.open_console()
        errors = []

        def serve(route):
            request = route.request
            split = urlsplit(request.url)
            path = split.path
            if split.netloc != "studio.invalid":
                errors.append("unexpected network request")
                return route.abort()
            if request.method == "GET" and (path in {"/govern", "/govern/models"} or path.startswith("/static/")):
                result = self.client.get(path + ("?" + split.query if split.query else ""))
            elif request.method == "POST" and path in {
                API + "list", API + "save", API + "models",
                "/api/govern/options", "/api/govern/history", "/api/studio/groups",
            }:
                result = self.client.post(path, json=request.post_data_json, headers={
                    "origin": self.origin, "x-csrf-token": request.headers["x-csrf-token"],
                })
            else:
                errors.append(path)
                return route.abort()
            if result.status_code != 200:
                errors.append((path, result.status_code))
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])

        browser = self.enterContext(sync_playwright()).chromium.launch(
            headless=True, args=["--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        self.addCleanup(browser.close)
        ctx = browser.new_context(service_workers="block")
        ctx.set_default_timeout(4200)
        ctx.route("**/*", serve)
        ctx.on("page", lambda tab: tab.on("pageerror", lambda error: errors.append(str(error))))
        p = ctx.new_page()
        p.goto("https://studio.invalid/govern?account=2&room=3")
        p.locator("#gov-task").fill("保留草稿")
        p.locator("#gov-model-button").click()
        with ctx.expect_page() as opened:
            p.locator("#gov-model-settings").click()
        app = opened.value
        app.locator("#gm-new").click()
        app.locator("[name=name]").fill(NEW["name"])
        app.locator("[name=address]").fill(SETTINGS["address"])
        for key in ("id", "window", "output"):
            app.locator(f'[data-profile-field="{key}"]').fill(str(SETTINGS["model" if key=="id" else key]))
        app.locator('[form="service-form"]').click()
        app.locator('[data-m="models"]').click()
        self.discover.assert_not_called()
        app.locator('[data-a="fetch"]').click()
        app.locator('[data-id="demo-mini"]').wait_for()
        self.discover.assert_called_once()
        app.keyboard.press("Escape")
        app.set_viewport_size({"width": 360, "height": 740})
        app.locator('[data-m="edit"]').click()
        self.assertTrue(app.locator("#settings-dialog").evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
        app.keyboard.press("Escape")
        self.assertEqual(p.locator("#gov-task").input_value(), "保留草稿")
        self.assertEqual(p.locator("#gov-model").input_value(), "local")
        p.locator("#gov-model-button").click()
        p.locator("#gov-model-list button", has_text=SETTINGS["model"]).click()
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
