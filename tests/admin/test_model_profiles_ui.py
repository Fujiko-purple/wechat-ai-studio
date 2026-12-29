"""Exercise actual provider edits and stage payloads against a synthetic workspace."""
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


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class ModelProfilesUI(unittest.TestCase):
    def test_profiles_and_stage_choices(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"
            ])
            try:
                for width in (1440, 375):
                    with self.subTest(width=width), tempfile.TemporaryDirectory() as tmp:
                        page = browser.new_page(viewport=dict(width=width, height=900), service_workers="block")
                        try:
                            self.exercise(page, Path(tmp), width)
                        finally:
                            page.close()
            finally:
                browser.close()

    def exercise(self, page, root, width):
        _seed_world(root / "world.db")
        _seed_index(root / "index.db")
        with closing(db.connect(root / "world.db")) as world:
            world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at)"
                          " VALUES(3,2,?)", (NOW,))
        cfg = _config(root)
        cfg.raw["llm"] = dict(providers=[dict(
            provider="示例服务", model_id="basic-v1", base_url="http://127.0.0.1:18123/v1",
            context_window=32000, max_output_tokens=4000, timeout_s=60
        )], failover_order=["示例服务"])
        origin = "http://127.0.0.1:8889"
        errors, saves, drafts = [], [], []
        client = TestClient(create_app(cfg), base_url=origin)
        self.addCleanup(client.close)

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("external")
                return route.abort()
            if request.method == "GET" and (path == "/assistant" or path.startswith("/static/")):
                result = client.get(path)
            elif request.method == "POST" and path == "/api/services/models":
                return route.fulfill(json=dict(models=["wave-chat", "wave-mini", "wave-vision"],
                                               limits=[dict(id="wave-mini", window=64000, output=4000)]))
            elif request.method == "POST" and path in (
                "/api/assistant/open", "/api/services/save", "/api/assistant/draft",
            ):
                body = request.post_data_json
                if path.endswith("/save"):
                    saves.append(body)
                if path.endswith("/draft"):
                    drafts.append(body)
                result = client.post(path, json=body, headers={
                    "origin": origin, "x-csrf-token": request.headers["x-csrf-token"]
                })
            else:
                errors.append(path)
                return route.abort()
            if result.status_code != 200:
                errors.append((path, result.status_code, result.text[:100]))
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])

        page.route("**/*", serve)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        page.goto("https://studio.invalid/assistant?account=3#models/services")
        loc = page.locator
        form = loc("#service-form")
        save = loc('button[form="service-form"]')
        card = form.locator(".service-model")
        first = card.first
        loc(".model-bar [data-m=create]").click()
        form.locator("[name=name]").fill("海风网关")
        form.locator("[name=address]").fill("https://models.example.com/v1")
        first.locator("[data-profile-field=id]").fill("wave-chat")
        first.locator("[data-profile-field=label]").fill("远帆 · 综合")
        first.locator("[data-profile-field=window]").fill("1M")
        first.locator("[data-profile-field=output]").fill("1M")
        save.click()
        self.assertIn("小于", loc(".dialog-feedback").inner_text())
        self.assertEqual(saves, [])
        first.locator("[data-profile-field=output]").fill("128k")
        first.locator("[data-profile-field=image]").check()
        first.locator("[data-profile-field=reasoning]").check()
        for i, (label, value) in enumerate([("快速", "low"), ("标准", "medium"), ("深度", "xhigh")]):
            if i:
                first.locator("[data-a=add-step]").click()
            first.locator("[data-step=label]").nth(i).fill(label)
            first.locator("[data-step=value]").nth(i).fill(value)
        first.locator("[data-a=add-step]").click()
        first.locator("[data-a=remove-step]").last.click()
        form.locator("[data-a=add-model]").click()
        card.last.locator("[data-profile-field=id]").fill("wave-chat")
        save.click()
        self.assertIn("不重复", loc(".dialog-feedback").inner_text())
        self.assertEqual(saves, [])
        card.last.locator("[data-a=remove-model]").click()
        save.click()
        form.wait_for(state="hidden")
        self.assertEqual(errors, [])
        self.assertEqual(saves[0]["settings"]["profiles"][0]["inputs"], ["text", "image"])
        vendor = loc('.model-vendor[data-provider="海风网关"]')
        vendor.locator("[data-m=edit]").click()
        self.assertFalse(form.locator("[name=address]").is_editable())
        self.assertEqual(form.locator("[name=secret]").input_value(), "")
        self.assertEqual(first.locator("[data-profile-field=window]").input_value(), "1M")
        self.assertEqual(first.locator("[data-profile-field=output]").input_value(), "128K")
        self.assertEqual(first.locator("[data-step=value]").last.input_value(), "xhigh")
        form.locator("[data-a=pick]").click()
        form.locator("[data-a=fetch]").click()
        loc('[data-a=pick-model][data-id="wave-mini"]').click()
        self.assertEqual(card.last.locator("[data-profile-field=window]").input_value(), "64K")
        self.assertEqual(card.last.locator("[data-profile-field=output]").input_value(), "4K")
        card.last.locator("[data-profile-field=label]").fill("远帆 · 轻量")
        card.last.locator("[name=primary]").check()
        save.click()
        form.wait_for(state="hidden")
        self.assertEqual(saves[1]["settings"]["model"], "wave-mini")
        self.assertEqual(saves[1]["settings"]["window"], 64000)
        self.assertEqual(saves[1]["settings"]["profiles"][0], saves[0]["settings"]["profiles"][0])
        vendor.locator("[data-m=edit]").click()
        first.locator("[data-a=expand]").click()
        card.last.locator("[data-a=expand]").click()
        self.assertLessEqual(loc(".console-dialog-body").evaluate("e=>e.scrollWidth-e.clientWidth"), 1)
        self.assertEqual(errors, [])
        page.keyboard.press("Escape")
        loc('.model-bar a[href="#models"]').click()
        stage = loc("#task-reply")
        stage.locator('[data-pos="0"] [data-slot=provider]').select_option("海风网关")
        chosen = stage.locator('[data-pos="0"] [data-slot=model]')
        self.assertEqual(chosen.input_value(), "wave-mini")
        self.assertIn("远帆 · 综合", chosen.inner_text())
        # A fresh discovery must not erase manually registered models or parameters.
        chosen.select_option("+list")
        loc("#do-list").click()
        loc(".model-find").wait_for()
        page.keyboard.press("Escape")
        self.assertIn("wave-vision", chosen.inner_text())
        loc("#only-configured").check()
        self.assertNotIn("wave-vision", chosen.inner_text())
        self.assertIn("wave-chat", chosen.inner_text())
        chosen.select_option("wave-chat")
        stage.locator("[data-m=toggle]").click()
        stage.locator('[data-pos="0"] [data-m=details]').click()
        advanced = stage.locator(".model-first .model-advanced")
        self.assertEqual(advanced.locator("[data-slot=window]").input_value(), "1000000")
        self.assertEqual(advanced.locator("[data-slot=output]").input_value(), "128000")
        self.assertIn("深度", advanced.locator("[data-slot=effort]").inner_text())
        advanced.locator("[data-slot=effort]").select_option("xhigh")
        chosen.select_option("wave-mini")
        self.assertEqual(advanced.locator("[data-slot=effort]").input_value(), "default")
        self.assertNotIn("xhigh", advanced.locator("[data-slot=effort]").inner_text())
        chosen.select_option("wave-chat")
        advanced.locator("[data-slot=effort]").select_option("xhigh")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        with page.expect_response("**/api/assistant/draft") as response:
            loc("#draft").click()
        self.assertEqual(response.value.status, 200, errors)
        row = drafts[-1]["value"]["reply"][0]
        self.assertEqual((row["model"], row["effort"], row["window"]), ("wave-chat", "xhigh", 1000000))
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
