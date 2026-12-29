"""Workspace navigation smoke tests with every browser request routed to a synthetic TestClient."""

from contextlib import ExitStack
import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval")]
from fastapi.testclient import TestClient
from governance import sample
from wxbot_studio.admin.app import create_app


BASE = "https://studio.invalid"
ORIGIN = "http://127.0.0.1:18895"
SCOPE = "?account=2&room=3"
READS = {
    "/api/studio/groups", "/api/studio/overview", "/api/studio/lookup",
    "/api/studio/records", "/api/studio/record", "/api/rooms/open",
    "/api/rooms/messages", "/api/rooms/members", "/api/rooms/member", "/api/assistant/open",
    "/api/govern/options", "/api/govern/history", "/api/govern/coverage",
    "/api/govern/catalog_coverage", "/api/views/catalog", "/api/views/library",
    "/api/views/read", "/api/views/revision", "/api/records/catalog", "/api/directory",
}
# All previous primary destinations, including pages now grouped under the library or settings.
PAGES = {
    "/studio#home", "/rooms", "/studio#records", "/rooms#members", "/views", "/logs", "/usage",
    "/assistant#persona", "/assistant#models", "/media", "/rehearsal", "/channels", "/rooms/daily",
    "/rooms/memo", "/rooms/games", "/", "/traces", "/ops", "/internal", "/govern", "/records",
    "/reorganize", "/wiki", "/studio#lab", "/originals", "/lineage", "/inbox", "/curator-runs",
}


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class WorkspaceNav(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg, self.world = self.stack.enter_context(sample())
        self.cfg.raw["admin"] = {"port": 18895}
        self.errors, self.posts = [], []
        pw = self.stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"
        ])
        self.stack.callback(browser.close)
        self.p = browser.new_page(viewport=dict(width=1366, height=768), service_workers="block")
        self.p.set_default_timeout(6000)
        self.p.on("pageerror", lambda error: self.errors.append(str(error)))

    def mount(self, offline=False):
        client = self.stack.enter_context(TestClient(create_app(self.cfg, offline_govern=offline), base_url=ORIGIN))

        def serve(route):
            req = route.request
            u = urlsplit(req.url)
            if u.netloc != "studio.invalid":
                self.errors.append("unexpected browser destination")
                return route.abort()
            if req.method == "GET":
                res = client.get(u.path + ("?" + u.query if u.query else ""))
            elif req.method == "POST" and u.path in READS and req.headers.get("x-csrf-token"):
                self.posts.append(u.path)
                res = client.post(u.path, json=req.post_data_json, headers={
                    "origin": ORIGIN, "x-csrf-token": req.headers["x-csrf-token"]
                })
            else:
                self.errors.append((req.method, u.path))
                return route.abort()
            if res.status_code >= 400:
                self.errors.append((u.path, res.status_code))
            return route.fulfill(status=res.status_code, content_type=res.headers["content-type"], body=res.content)

        self.p.route("**/*", serve)

    def tearDown(self):
        self.assertFalse(self.errors)

    def current(self, label):
        active = self.p.locator('.app-nav [aria-current="page"]')
        self.assertEqual(active.count(), 1)
        self.assertEqual(active.get_attribute("aria-label"), label)
        self.assertEqual(self.p.locator(".app-nav .is-active").count(), 1)

    def links(self, selector):
        return self.p.locator(selector + " a").evaluate_all("a=>a.map(el=>el.pathname+el.hash)")

    def test_quick_find_old_names_and_account_settings(self):
        self.mount()
        p = self.p
        p.goto(BASE + "/studio" + SCOPE + "#home")
        p.locator(".home-heading").wait_for()
        self.current("工作台")
        p.keyboard.press("Control+k")
        self.assertCountEqual(self.links("#jump-links"), PAGES)
        for alias, target in (("群聊管理", "/rooms"), ("回复记录", "/studio#records"),
                              ("知识管家", "/govern"), ("模型调用链", "/assistant#models")):
            with self.subTest(alias=alias):
                p.locator("#jump-field").fill(alias)
                self.assertIn(target, self.links("#jump-links"), alias)
        p.locator('#jump [data-dismiss]').click()
        p.locator("#jump").wait_for(state="hidden")
        p.evaluate('localStorage.setItem("studio.scope","99/99")')
        p.locator("#open-settings").click()
        p.locator("#console-settings").wait_for()
        for path in ("/rooms", "/rehearsal", "/channels", "/rooms/daily", "/rooms/memo", "/rooms/games"):
            self.assertTrue(p.locator(f'#console-settings a[href="{path}{SCOPE}"]').is_visible(), path)
        p.locator('#console-settings a[data-profile="models"]').click()
        p.locator("#chains").wait_for()
        self.assertEqual(p.url, BASE + "/assistant?account=2#models")
        self.current("设置")
        p.locator("#open-settings").click()
        p.locator('#console-settings a[data-profile="persona"]').click()
        p.locator("#prompt-editor").wait_for()
        self.assertEqual(p.url, BASE + "/assistant?account=2#persona")
        self.current("设置")

    def test_member_hashes_and_scoped_library_tools_survive_mobile_switch(self):
        self.mount(offline=True)
        p = self.p
        p.goto(BASE + "/rooms" + SCOPE + "#members")
        p.locator("#ro-members").wait_for()
        self.current("群成员")
        p.locator('.app-nav a[data-nav-page="rooms"]').click()
        p.locator(".ro-line").first.wait_for()
        self.current("最近消息")
        p.locator('.app-nav a[data-nav-page="views"]').click()
        p.locator("#lib-panel").wait_for()
        self.current("知识库")
        self.assertCountEqual(self.links(".kb-sections"), {"/views", "/govern", "/inbox"})
        self.assertEqual(p.locator(".kb-sections [aria-current]").inner_text().strip(), "浏览知识")
        p.set_viewport_size(dict(width=375, height=812))
        p.locator("#kb-tools > summary").click()
        tools = p.locator("#kb-tools > div")
        self.assertTrue(tools.is_visible())
        self.assertEqual(self.links("#kb-tools"), [
            "/views", "/records", "/reorganize", "/originals", "/wiki", "/lineage",
            "/studio#lab", "/curator-runs"
        ])
        self.assertTrue(p.locator('#kb-tools a[href="/views?classifications=1&account=2&room=3"]').is_visible())
        self.assertTrue(p.locator(f'#kb-tools a[href="/reorganize{SCOPE}"]').is_visible())
        self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), 375)
        p.keyboard.press("Escape")
        self.assertFalse(tools.is_visible())
        self.assertTrue(p.locator("#kb-tools > summary").evaluate("el=>document.activeElement===el"))
        p.locator(".kb-sections a[href^='/govern']").click()
        p.locator("#gov-task").wait_for()
        self.current("知识库")
        self.assertEqual(p.locator(".kb-sections [aria-current]").inner_text().strip(), "管家整理")
        self.assertEqual(urlsplit(p.url).query, SCOPE[1:])
        p.locator("#menu-toggle").click()
        p.locator("#open-settings").click()
        self.assertFalse(p.locator("#sidebar").is_visible())
        self.assertCountEqual(self.links("#console-settings"), ["/rooms", "/", "/traces", "/ops"])
        self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), 375)
        p.keyboard.press("Escape")
        p.locator("#console-settings").wait_for(state="hidden")

    def test_no_group_quick_find_is_read_only_and_respects_offline_permissions(self):
        self.world.execute("UPDATE account_groups SET state='inactive'")
        self.mount(offline=True)
        p = self.p
        p.goto(BASE + "/studio#home")
        p.wait_for_function("document.getElementById('group-name').textContent==='未选择'")
        p.keyboard.press("Control+k")
        self.assertCountEqual(self.links("#jump-links"), PAGES - {
            "/assistant#persona", "/assistant#models", "/internal", "/media", "/rooms/daily",
            "/rooms/memo", "/rooms/games", "/rehearsal", "/channels",
        })
        p.locator("#jump-field").fill("模型调用链")
        self.assertFalse(self.links("#jump-links"))
        self.assertIn("请先选择账号和群", p.locator("#jump-results").inner_text())
        p.locator("#jump-field").fill("回复记录")
        self.assertEqual(self.links("#jump-links"), ["/studio#records"])
        p.keyboard.press("Enter")
        p.wait_for_url(BASE + "/studio#records")
        p.wait_for_function("document.querySelector('.app-header h1').textContent==='上下文'")
        self.current("上下文")
        p.go_back()
        p.wait_for_function("document.querySelector('.app-header h1').textContent==='工作台'")
        self.current("工作台")
        self.assertEqual(set(self.posts), {"/api/studio/groups"})


if __name__ == "__main__":
    unittest.main()
