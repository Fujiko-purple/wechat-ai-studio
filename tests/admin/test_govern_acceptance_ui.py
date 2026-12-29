"""Minimum-goal selection, confirmation and honest results using an isolated synthetic service."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("src", "tests/curator", "tools/eval")]
from fastapi.testclient import TestClient
from test_govern_acceptance import REQUEST, sample, seed_projects, trial
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class AcceptanceUI(unittest.TestCase):
    def test_goals_with_mismatched_results(self):
        from playwright.sync_api import sync_playwright

        cfg, world = self.enterContext(sample())
        seed_projects(world)
        world.execute("UPDATE groups SET name='海风创作社' WHERE scope_id=3")
        policy = AdminSecurityPolicy.from_config(cfg)
        origin = "http://127.0.0.1:" + str(policy.port)
        client = self.enterContext(TestClient(create_app(cfg, offline_govern=True, policy=policy), base_url=origin))
        worker = trial(cfg)
        self.enterContext(patch("wxbot_studio.admin.routers.govern.Manual", return_value=worker))
        errors, starts = [], []

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("external request")
                return route.abort()
            if request.method == "GET" and (path == "/govern" or path.startswith("/static/")):
                response = client.get(path)
            elif request.method == "POST" and path in {
                "/api/govern/options", "/api/govern/history", "/api/govern/detail", "/api/govern/event",
                "/api/govern/preview", "/api/govern/start", "/api/govern/catalog_coverage",
            }:
                if path.endswith("/start"):
                    starts.append(request.post_data_json)
                response = client.post(path, json=request.post_data_json, headers={
                    "origin": origin, "x-csrf-token": request.headers["x-csrf-token"]
                })
            else:
                errors.append(path)
                return route.abort()
            if response.status_code != 200:
                errors.append((path, response.status_code))
            route.fulfill(status=response.status_code, body=response.content,
                          content_type=response.headers["content-type"])

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 910}, service_workers="block")
        page.set_default_timeout(6000)
        page.route("**/*", serve)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto("https://studio.invalid/govern?account=2&room=3")
        loc = page.locator
        loc("#gov-task").fill(REQUEST["task"])
        loc("#gov-preview").click()
        loc("#gov-edit-goals").wait_for()
        self.assertIn("从指令识别", loc(".gov-acceptance").inner_text())
        self.assertEqual(starts, [])
        loc("#gov-edit-goals").click()
        formal = loc('[data-goal="classification"]')
        self.assertEqual(formal.input_value(), "2")
        loc('[data-goal="reorganization"]').fill("1")
        loc("#gov-done").click()
        loc("#gov-preview").click()
        loc("#gov-edit-goals").wait_for()
        self.assertIn("需要原话", loc(".gov-acceptance").inner_text())
        self.assertFalse(loc("#gov-ok").count())
        self.assertFalse(starts)
        loc("#gov-edit-goals").click()
        loc('[data-goal="reorganization"]').fill("")
        loc("#gov-done").click()
        loc("#gov-preview").click()
        loc("#gov-consent").check()
        loc("#gov-ok").click()
        report = loc('#gov-conclusion [data-verdict="unmet"]')
        report.wait_for()
        self.assertEqual(starts[0]["acceptance"], {"classification": 2})
        self.assertIn("缺 2 份", report.inner_text())
        self.assertIn("试分视图不计入", report.inner_text())
        self.assertEqual(loc("#gov-state").inner_text(), "目标未达成")
        loc("#gov-runs [data-state=unmet]").first.wait_for(state="attached")
        loc("#gov-panes [data-pane=results]").click()
        self.assertTrue(report.is_visible())
        self.assertNotIn("已完成两份", loc("#gov-conclusion").inner_text())
        self.assertTrue(loc("#gov-conclusion details").count())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 1440)
        page.set_viewport_size(dict(width=375, height=812))
        self.assertTrue(report.is_visible())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 375)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
