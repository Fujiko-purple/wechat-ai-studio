"""Assistant editor and ordered model chains against a throwaway, synthetic Studio."""
from contextlib import closing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]

from fastapi.testclient import TestClient
from test_admin_app import NOW, _config, _seed_index, _seed_world
from wxbot_studio.admin.app import create_app
from wxbot_studio.storage import db


class AssistantWorkspace(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_desktop_and_mobile(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--disable-sync", "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
            try:
                for width in (1440, 375):
                    with self.subTest(width=width), tempfile.TemporaryDirectory() as td:
                        page = browser.new_page(viewport=dict(width=width, height=850), service_workers="block")
                        try:
                            self.exercise(page, Path(td), width)
                        finally:
                            page.close()
            finally:
                browser.close()

    def exercise(self, page, root, width):
        _seed_world(root / "world.db")
        _seed_index(root / "index.db", synced_seq=0)
        with closing(db.connect(root / "world.db")) as world:
            world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at)"
                          " VALUES(3,2,?)", (NOW,))
        cfg = _config(root)
        cfg.raw["llm"] = {
            "providers": [dict(provider=name, model_id=name + "-v1", base_url="http://127.0.0.1:18123/v1",
                               context_window=32000, max_output_tokens=4000, timeout_s=60)
                          for name in ("alpha", "beta")],
            "failover_order": ["alpha", "beta"],
        }
        origin = "http://127.0.0.1:8889"
        client = TestClient(create_app(cfg), base_url=origin)
        self.addCleanup(client.close)
        errors = []
        calls = []

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("external")
                return route.abort()
            if request.method == "GET" and (path == "/assistant" or path.startswith("/static/")):
                result = client.get(path)
            elif request.method == "POST" and path in (
                "/api/assistant/open", "/api/assistant/preview", "/api/assistant/rule",
                "/api/assistant/draft", "/api/assistant/review", "/api/assistant/version",
            ):
                calls.append(path)
                result = client.post(path, json=request.post_data_json, headers={
                    "origin": origin, "x-csrf-token": request.headers["x-csrf-token"],
                })
            else:
                errors.append(path)
                return route.abort()
            if result.status_code != 200:
                errors.append((path, result.status_code))
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])

        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        page.set_default_timeout(5000)
        page.goto("https://studio.invalid/assistant?account=3#persona/retention")
        loc = page.locator
        loc("#settings").wait_for()
        loc("#keep:focus").wait_for()
        page.goto("https://studio.invalid/assistant?account=3#persona/recent")
        loc("#reply-window:focus").wait_for()
        page.goto("https://studio.invalid/assistant?account=3#persona")

        def fits():
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertEqual(errors, [])

        def choose(key):
            if width < 600:
                loc("#prompt-jump").select_option(key)
            else:
                loc(f'#prompt-menu [data-prompt="{key}"]').click()

        # Find in one section, switch to another and return without losing edits.
        prompt = loc("#prompt-editor")
        phrase = "在读书会简明交流。读书时保留必要的上下文。"
        self.assertTrue(loc("#test-pane").is_hidden())
        prompt.fill(phrase)
        prompt.press("Control+f")
        loc("#prompt-find").fill("读书")
        loc("#prompt-find").press("Enter")
        self.assertEqual(loc("#find-count").inner_text(), "1 / 2")
        loc("#find-prev").click()
        self.assertEqual(prompt.evaluate("e => e.selectionStart"), phrase.rindex("读书"))
        prompt.press("Escape")
        self.assertTrue(loc("#find-bar").is_hidden())
        choose("classification_guidance")
        loc("#try-toggle").click()
        loc("#rule-preview").click()
        loc("#settings-dialog[open]").wait_for()
        page.keyboard.press("Escape")
        loc("#try-close").click()
        choose("persona")
        self.assertEqual(prompt.input_value(), phrase)
        loc("#try-toggle").click()
        loc("#question").fill("周末看什么？")
        loc("#preview").click()
        loc("#settings-dialog[open]").wait_for()
        self.assertIn(phrase, loc("#settings-dialog").text_content())
        page.keyboard.press("Escape")
        loc("#try-close").click()
        fits()

        # Open the same chain from the prompt. Keep row-specific overrides as it moves.
        loc("#inline-task-reply .model-expand").click()
        loc("#inline-task-reply .model-more a[href='#models/reply']").click()
        task = loc("#task-reply")
        task.locator("[data-m=sort]").click()
        backup = task.locator('.backup-entry[data-pos="1"]')
        backup.locator("[data-slot=timeout]").fill("46")
        backup.locator("[data-m=primary]").click()
        self.assertEqual(task.locator(".model-main [data-slot=provider]").input_value(), "beta")
        self.assertEqual(task.locator(".model-main [data-slot=timeout]").input_value(), "46")
        task.locator("[data-m=add]").click()
        backup.locator("[data-slot=timeout]").fill("43")
        self.assertEqual(task.locator(".backup-entry").count(), 2)
        backup.locator("[data-m=down]").click()
        self.assertEqual(backup.locator("[data-slot=timeout]").input_value(), "60")
        task.locator('.backup-entry[data-pos="2"] [data-m=remove]').click()
        task.locator("[data-m=sort]").click()
        stream = task.locator(".model-first [data-slot=use_streaming]")
        stream.focus()
        stream.select_option("1")
        self.assertTrue(stream.evaluate("e => document.activeElement === e"))
        self.assertIn("未保存", task.locator("[data-stage-state]").inner_text())
        fits()

        # Link another stage and verify the derived order and service catalogue.
        loc("#stage-jump").select_option("memo")
        loc('#task-memo [data-mode=memo]').select_option("primary")
        self.assertIn("beta", loc("#task-memo .model-order").inner_text())
        self.assertNotIn("alpha", loc("#task-memo .model-order").inner_text())
        loc('.model-bar a[href="#models/services"]').click()
        loc('.model-vendor[data-provider="beta"] a[href="#models/memo"]').click()
        loc("#task-memo .model-follow-target").wait_for()
        fits()
        self.assertNotIn("未保存", loc('.model-bar a[href="#models/search"]').inner_text())
        loc('.model-bar a[href="#models/search"]').click()
        loc("[data-search=add]").click()
        loc("[data-search=add]").click()
        loc('[data-order="1"] [data-search=up]').click()
        self.assertTrue(loc("#public-save").is_enabled())
        fits()
        loc('.model-bar a[href="#models"]').click()
        loc("#stage-jump").wait_for()
        self.assertIn("未保存", loc('.model-bar a[href="#models/search"]').inner_text())
        loc("#draft").click()
        loc("#revision").filter(has_text="草稿尚未应用").wait_for()
        self.assertIn("草稿", task.locator("[data-stage-state]").inner_text())
        loc("#review").click()
        loc("#commit").wait_for()
        page.keyboard.press("Escape")
        loc("#past").click()
        loc('[data-version="1"]').click()
        loc("#load-version").wait_for()
        page.keyboard.press("Escape")
        loc('.model-bar a[href="#models/search"]').click()
        self.assertTrue(loc("#public-save").is_enabled())
        self.assertEqual(loc(".public-row").count(), 2)
        self.assertEqual(calls.count("/api/assistant/draft"), 1)
        fits()


if __name__ == "__main__":
    unittest.main()
