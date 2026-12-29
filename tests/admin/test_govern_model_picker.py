"""The governance picker's per-task selection must survive preview, consent and follow-up."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / folder) for folder in ("src", "tests/curator", "tools/eval")]

from fastapi.testclient import TestClient
from test_manual import DONE, MODEL, service
from test_model_routes import configure, row, sample, worklog
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app
from wxbot_studio.curator import gateway_capabilities
from wxbot_studio.llm import catalog


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class ModelPicker(unittest.TestCase):
    def open_picker(self, *, offline=False):
        from playwright.sync_api import sync_playwright

        cfg, world = self.enterContext(sample())
        self.worker = service(cfg, DONE)
        self.enterContext(patch("wxbot_studio.admin.routers.govern.Manual", return_value=self.worker))
        configure(world, self.worker, curator=[row("日常")])
        world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at) "
            "VALUES(2,4,'active','2026-12-08T10:20:00Z')"
        )
        short = dict(id="short-demo", label="速读", window=9000, output=1024, inputs=["text"], efforts=[])
        long = dict(short, id="long-demo", label="长文模型", efforts=[dict(label="精读", value="long_read")])
        settings = dict(address="http://127.0.0.1:17863/v1", timeout=42, model=short["id"],
                        window=9000, output=1024, profiles=[short, long])
        owner = worklog.identity(world, 2)
        with worklog.open_work(self.worker.world_path, write=True) as log:
            catalog.save(log, cfg, owner, name="资料室", settings=settings, enabled=True, secret="", version=0)
        self.target = self.worker.request("options", {})["groups"][0]["model_choices"][1]["id"]
        policy = AdminSecurityPolicy.from_config(cfg)
        self.origin = "http://127.0.0.1:" + str(policy.port)
        self.client = TestClient(create_app(cfg, offline_govern=offline, policy=policy), base_url=self.origin)
        self.addCleanup(self.client.close)
        self.requests, self.errors = [], []
        self.mismatch = False
        browser = self.enterContext(sync_playwright()).chromium.launch(
            headless=True, args=["--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 1400, "height": 890}, service_workers="block")
        self.page.set_default_timeout(4500)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.serve)
        self.page.goto("https://studio.invalid/govern?account=2&room=3")
        self.page.locator("#gov-model-button").wait_for()

    def serve(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if url.netloc != "studio.invalid":
            self.errors.append("unexpected network request")
            return route.abort()
        if request.method == "GET" and (path == "/govern" or path.startswith("/static/")):
            response = self.client.get(path)
        elif request.method == "POST" and path in {
            "/api/govern/options", "/api/govern/history", "/api/govern/preview", "/api/govern/start",
            "/api/govern/detail", "/api/govern/catalog_coverage", "/api/studio/groups",
        }:
            payload = request.post_data_json
            self.requests.append((path, payload))
            response = self.client.post(path, json=payload, headers={
                "origin": self.origin, "x-csrf-token": request.headers["x-csrf-token"],
            })
            if path == "/api/govern/preview" and self.mismatch:
                return route.fulfill(status=200, json=dict(response.json(), effort="off"))
        else:
            self.errors.append(path)
            return route.abort()
        if response.status_code != 200:
            self.errors.append((path, response.status_code, response.text[:100]))
        route.fulfill(status=response.status_code, body=response.content, content_type=response.headers["content-type"])

    def test_normal_settings_notify_open_editor_without_overwriting_its_prompt(self):
        self.open_picker()
        p = self.page
        p.locator("#gov-task").fill("核对交叉归类")
        with p.expect_response("**/api/govern/options"):
            p.evaluate("""() => {
                const channel = new BroadcastChannel('studio-govern-registry');
                channel.postMessage({account:2});
                channel.close();
            }""")
        self.assertEqual(p.locator("#gov-task").input_value(), "核对交叉归类")
        self.assertEqual(self.worker.llm.calls, 0)
        self.assertFalse(self.errors)

    def test_direct_selection_draft_confirmation_and_followup(self):
        self.open_picker()
        p = self.page
        select = p.locator("#gov-model")
        p.locator("#gov-model-button").click()
        self.assertEqual(p.locator("#gov-model-settings").get_attribute("href"), "/assistant?account=2#models")
        query = p.locator("#gov-model-query")
        query.fill("资料室")
        self.assertEqual(p.locator("#gov-model-list button").count(), 2)
        query.fill("LONG-demo")
        query.press("ArrowDown")
        p.keyboard.press("Enter")
        self.assertEqual(p.locator("#gov-model-button").inner_text(), "长文模型")
        p.locator("#gov-effort-button").click()
        p.locator('[data-value="long_read"]').click()
        p.locator("#gov-task").fill("按资料核对本群已有知识。")
        p.locator("#scope").select_option("1", force=True)
        self.assertEqual(p.locator("#gov-task").input_value(), "")
        p.locator("#scope").select_option("0", force=True)
        self.assertEqual(p.locator("#gov-task").input_value(), "按资料核对本群已有知识。")
        self.assertEqual(p.locator("#gov-effort-button").inner_text(), "精读")
        p.locator("#gov-preview").click()
        p.locator("#gov-consent").wait_for()
        self.assertIn("精读", p.locator("#gov-modal-content").inner_text())
        self.assertTrue(p.locator("#gov-ok").is_disabled())
        self.assertEqual(self.worker.llm.calls, 0)
        p.locator("#gov-consent").check()
        p.locator("#gov-ok").click()
        p.locator("#gov-continue").wait_for()
        for action in ("preview", "start"):
            body, = [body for path, body in self.requests if path == "/api/govern/" + action]
            self.assertEqual((body["model"], body["target_id"], body["effort"]), ("account", self.target, "long_read"))
        self.assertEqual(p.locator("#gov-effort-button").inner_text(), "精读")
        p.locator("#gov-task").fill("再检查上一次结果。")
        select.select_option("account")
        self.assertTrue(p.locator("#gov-effort-button").is_hidden())
        p.locator("#gov-preview").click()
        p.locator("#gov-consent").wait_for()
        body = [data for path, data in self.requests if path == "/api/govern/preview"][-1]
        self.assertTrue(body["parent"])
        self.assertNotIn("target_id", body)
        self.assertNotIn("effort", body)
        self.assertFalse(self.errors)

    def test_preset_keeps_selection_and_switching_models_resets_effort(self):
        self.open_picker(offline=True)
        p = self.page
        model = p.locator("#gov-model-button")
        level = p.locator("#gov-effort-button")
        model.click()
        p.locator("#gov-model-list button", has_text="长文模型").click()
        level.click()
        p.locator('[data-value="long_read"]').click()
        p.locator('[data-prompt="class"]').click()
        self.assertEqual((model.inner_text(), level.inner_text()), ("长文模型", "精读"))
        model.click()
        p.locator("#gov-model-list button", has_text="速读").click()
        self.assertEqual(level.inner_text(), "默认")
        level.click()
        self.assertEqual(p.locator("#gov-model-list button").all_inner_texts(), ["默认", "关闭"])
        p.locator('[data-value="off"]').click()
        p.locator('[data-prompt="audit"]').click()
        self.assertTrue(level.is_hidden())
        p.locator("#gov-preview").click()
        p.locator("#gov-ok").wait_for()
        body, = [data for path, data in self.requests if path == "/api/govern/preview"]
        self.assertEqual(body["model"], "local")
        self.assertNotIn("target_id", body)
        self.assertNotIn("effort", body)
        self.assertFalse(self.errors)

    def test_gateway_declaration_refresh_invalidates_choice_without_replacing_it(self):
        caps = gateway_capabilities.parse([dict(id=MODEL, supported_reasoning_levels=["high","max"],
                                               reasoning_default_effort="high", can_disable_thinking=False)])
        snapshot = self.enterContext(patch.object(gateway_capabilities, "snapshot", return_value=caps))
        self.open_picker(offline=True)
        p = self.page
        p.locator("#gov-model").select_option(MODEL)
        p.locator("#gov-task").fill("核对这次整理的来源。")
        level = p.locator("#gov-effort-button")
        snapshot.assert_not_called()
        level.click()
        p.locator('[data-value="max"]').wait_for()
        self.assertEqual(p.locator("#gov-model-list button").all_inner_texts(), ["默认", "High", "Max"])
        self.assertIn("默认 High", p.locator("#gov-effort-info").inner_text())
        p.locator('[data-value="max"]').click()
        level.click()
        snapshot.assert_called_once()
        snapshot.return_value = gateway_capabilities.parse([
            dict(id=MODEL, reasoning_supported_efforts=["low"], supported_reasoning_levels=["high"])
        ])
        p.locator("#gov-effort-refresh").click()
        p.locator("#gov-effort-info", has_text="声明不一致").wait_for()
        self.assertEqual(p.locator("#gov-model-list button").all_inner_texts(), ["默认"])
        self.assertEqual(level.inner_text().lower(), "max")
        self.assertIn("unconfirmed", level.get_attribute("class"))
        self.assertEqual(p.locator('#gov-model-list [aria-pressed="true"]').count(), 0)
        p.locator('[data-value="default"]').click()
        p.locator("#gov-preview").click()
        p.locator("#gov-consent").wait_for()
        self.assertIn("声明不一致", p.locator("#gov-modal-content").inner_text())
        self.assertEqual(self.worker.llm.calls, 0)
        self.assertFalse(self.errors)

    def test_offline_fixed_effort_and_changed_preview(self):
        snapshot = self.enterContext(patch.object(gateway_capabilities, "snapshot",
            return_value=gateway_capabilities.parse([dict(id=MODEL, reasoning_supported_efforts=["medium","max"])])))
        self.open_picker(offline=True)
        p = self.page
        self.assertEqual(p.locator("#gov-model-settings").count(), 0)
        p.locator("#gov-model").select_option(MODEL)
        snapshot.assert_not_called()
        p.locator("#gov-effort-button").click()
        p.locator('[data-value="max"]').click()
        snapshot.assert_called_once()
        p.locator("#gov-task").fill("查看现有知识")
        for width in (320, 390, 880):
            p.set_viewport_size({"width": width, "height": 680})
            p.locator("#gov-model-button").click()
            menu = p.locator("#gov-model-menu").bounding_box()
            self.assertTrue(0 < menu["x"] and menu["x"] + menu["width"] < width)
            self.assertTrue(p.locator(".gov-bottom").evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
            p.keyboard.press("Escape")
            self.assertTrue(p.locator("#gov-model-button").evaluate("el => el === document.activeElement"))
        self.mismatch = True
        p.locator("#gov-preview").click()
        p.locator("#gov-alert").wait_for()
        self.assertIn("推理强度", p.locator("#gov-alert").inner_text())
        self.assertEqual(self.worker.llm.calls, 0)
        self.assertNotIn("/api/govern/start", [path for path, body in self.requests])
        self.assertFalse(self.errors)


if __name__ == "__main__":
    unittest.main()
