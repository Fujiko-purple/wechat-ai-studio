"""Exercise the actual gallery and read-only grants with synthetic local assets."""
from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from PIL import Image
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools/eval")]
from governance import sample
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_HEADER
from wxbot_studio.ontology import media_assets

BASE = "http://127.0.0.1:18897"


class Gallery(unittest.TestCase):
    def setUp(self):
        self.stack = stack = ExitStack()
        self.addCleanup(stack.close)
        self.cfg, self.world = stack.enter_context(sample())
        self.cfg.raw["admin"] = dict(port=18897, browse_media=True)
        self.world.execute("UPDATE accounts SET display_name='示例账号' WHERE scope_id=2")
        for i in range(5):
            buf = BytesIO()
            Image.new("RGB", (24, 24), (150+i*14, 199, 245-i*9)).save(buf, "PNG")
            media_assets.add(self.world, 2, buf.getvalue(), dict(name=f"素材 {i+1}", kind="sticker",
                tags=["打招呼"], block="group" if i==4 else "self", description="一张合成素材", enabled=i%2==0))

    def client(self, offline):
        app = create_app(self.cfg, offline_govern=offline)
        client = self.stack.enter_context(TestClient(app, base_url=BASE))
        client.get("/api/health")
        client.headers.update({"Origin": BASE, CSRF_HEADER: client.cookies[app.state.policy.csrf_cookie]})
        return client

    def test_offline_gallery_only_grants_open_list_and_local_previews(self):
        client = self.client(True)
        resp = client.get("/media")
        self.assertEqual(resp.status_code, 200)
        for key in ("ma-upload", "ma-enable", "ma-more", "ma-intake", "ma-legacy"):
            self.assertNotIn('id="' + key + '"', resp.text)
        self.assertIn("仅浏览本地素材", resp.text)
        res = client.post("/api/media/list", json=dict(account=2, kind="", block="",
                          query="", page=1, state="", sort="name"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual((res.json()["total"], res.json()["enabled"]), (5, 3))
        self.assertEqual(client.get(res.json()["rows"][0]["image"]).status_code, 200)
        for action in ("bulk", "legacy", "import_legacy", "settings", "simulate", "update", "save_settings",
                       "bind", "intake", "sync_intake", "messages"):
            self.assertEqual(client.post("/api/media/"+action, json={"account":2}).status_code, 403)
        self.assertEqual(client.post("/api/media-upload", json={}).status_code, 403)
        self.cfg.raw["admin"]["browse_media"] = False
        client = self.client(True)
        self.assertEqual(client.get("/media").status_code, 403)
        self.assertEqual(client.post("/api/media/list", json={"account":2}).status_code, 403)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_filters_account_and_readonly_preview(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--disable-background-networking",
                "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                for width, offline in ((1280,True), (375,True), (1280,False), (375,False)):
                    with self.subTest(width=width, offline=offline):
                        self.exercise(browser, width, offline)
            finally:
                browser.close()

    def exercise(self, browser, width, offline):
        client, errors = self.client(offline), []
        def intercept(route):
            req = route.request
            url = urlsplit(req.url)
            if url.netloc != "studio.invalid":
                errors.append("unexpected service")
                return route.abort()
            if req.method == "GET":
                res = client.get(url.path)
            elif req.method == "POST" and req.headers.get("x-csrf-token") and (
                    url.path in ("/api/media/open", "/api/media/list")
                    or not offline and url.path == "/api/media/bulk"):
                res = client.post(url.path, json=req.post_data_json)
            else:
                errors.append(url.path)
                return route.abort()
            if res.status_code >= 400:
                errors.append((url.path, res.status_code))
            route.fulfill(body=res.content, content_type=res.headers["content-type"], status=res.status_code)

        context = browser.new_context(viewport=dict(width=width, height=820), service_workers="block")
        try:
            context.route("**/*", intercept)
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(5000)
            page.goto("https://studio.invalid/media?account=2")
            page.locator(".ma-card").first.wait_for()
            self.assertEqual(page.locator(".ma-card").count(), 5)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            self.assertIn("5 项",page.locator("#ma-count").text_content())
            page.locator('[data-block="group"]').click()
            page.wait_for_function("document.querySelectorAll('.ma-card').length===1")
            page.locator(".ma-cover button").first.click()
            page.locator("#ma-dialog[open] .ma-preview").wait_for()
            self.assertEqual(page.locator("#ma-form").count(), 0 if offline else 1)
            page.keyboard.press("Escape")
            page.locator("#ma-clear").click()
            page.wait_for_function("document.querySelectorAll('.ma-card').length===5")
            if offline:
                self.assertEqual(page.locator("[data-toggle],[data-select]").count(), 0)
            else:
                page.locator("#ma-all").check()
                self.assertTrue(page.locator("#ma-bulk").is_visible())
                page.locator("#ma-all").uncheck()
                toggle = page.locator("[data-toggle]").first
                previous = toggle.get_attribute("aria-checked")
                toggle.click()
                page.wait_for_function("v=>document.querySelector('[data-toggle]').getAttribute('aria-checked')!==v", arg=previous)
                page.locator("#ma-more summary").click()
                self.assertTrue(page.locator("#ma-stickers").is_visible())
                page.keyboard.press("Escape")
                page.evaluate("""() => {
                  const dt = new DataTransfer();
                  dt.items.add(new File(['demo'], 'sample.png', {type:'image/png'}));
                  window.dispatchEvent(new DragEvent("drop", {dataTransfer:dt, cancelable:true}));
                }""")
                page.locator("#ma-dialog[open] input[type=file]").wait_for()
                self.assertEqual(page.locator("#ma-form input[name=name]").input_value(), "sample.png")
                page.keyboard.press("Escape")
            self.assertFalse(errors)
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
