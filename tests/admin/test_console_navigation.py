"""Navigation, scope continuity and delayed data using an isolated fixture."""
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


class ConsoleNavigation(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        cfg, world = stack.enter_context(sample())
        cfg.raw["admin"] = {"port": 18895, "browse_media": True}
        world.execute("UPDATE groups SET name='摄影社' WHERE scope_id=3")
        world.execute("UPDATE accounts SET display_name='示例助手' WHERE scope_id=2")
        self.client = stack.enter_context(TestClient(create_app(cfg, offline_govern=True),
                                                    base_url="http://127.0.0.1:18895"))

    def test_only_current_public_shell_is_cacheable(self):
        import re

        page = self.client.get("/rooms")
        self.assertEqual(page.headers["cache-control"], "no-store")
        stamp = re.search(r'/static/admin\.js\?v=([a-f0-9]{12})', page.text)[1]
        for path in ("/static/admin.js", "/static/studio.css", "/static/admin.css", "/static/favicon.svg"):
            self.assertIn("immutable", self.client.get(path + "?v=" + stamp).headers["cache-control"])
            for suffix in ("", "?v=old", "?v=" + stamp + "&x=1"):
                self.assertEqual(self.client.get(path + suffix).headers["cache-control"], "no-cache")
        self.assertEqual(self.client.get("/static/rooms.js?v=" + stamp).headers["cache-control"], "no-cache")
        self.assertEqual(self.client.get("/rooms?v=" + stamp).headers["cache-control"], "no-store")
        self.assertNotIn("immutable", self.client.get("/static/admin.js?v=" + stamp,
                                                     headers={"Host": "invalid.test"}).headers.get("cache-control", ""))

    def test_menu_scope_and_single_active_link(self):
        for path in ("/rooms", "/studio", "/views", "/govern", "/records", "/reorganize", "/usage"):
            html = self.client.get(path).text
            menu = html.split('aria-label="主导航"', 1)[1].split("</nav>", 1)[0]
            self.assertEqual(menu.count('aria-current="page"'), 1)
            self.assertLess(menu.index('href="/rooms"'), menu.index('href="/views"'))
            self.assertNotIn('href="/govern"', menu)
            self.assertIn('href="/govern"', html.split('id="knowledge-directory"', 1)[1])
            self.assertNotIn("模型与搜索", html)
            if path in ("/views", "/govern", "/records", "/reorganize"):
                self.assertIn('href="/views" aria-current="page"', menu)
                tabs = html.split('<nav class="knowledge-tabs"', 1)[1].split("</nav>", 1)[0]
                self.assertIn('href="' + path + '" aria-current="page"', tabs)
            if path in ("/records", "/reorganize"):
                self.assertIn('id="scope-label">选择范围', html)
                self.assertNotIn('id="scope-label">所有账号与群', html)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_navigation_while_data_is_slow(self):
        from playwright.sync_api import sync_playwright

        failures, held, queries, original_queries = [], [], [], []
        document = dict(id=5, title="合成原件", category="出行安排", content="出发时间待定。",
                        excerpt="出发时间待定", source_pk=1, revision=1, observed_at=1000)
        delay = False

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            key = url.path
            if url.netloc != "studio.invalid":
                failures.append("external")
                return route.abort()
            if request.method == "GET":
                response = self.client.get(key + ("?" + url.query if url.query else ""))
                return route.fulfill(body=response.content, content_type=response.headers["content-type"],
                                     status=response.status_code)
            if key.startswith("/api/originals/") and request.headers.get("x-csrf-token"):
                body = request.post_data_json
                if key == "/api/originals/open":
                    return route.fulfill(json={"groups": [{"account": 2, "room": 3, "name":"摄影社", "owner":"示例助手"}]})
                if (body.get("account"), body.get("room")) != (2,3):
                    failures.append("wrong archive scope")
                    return route.abort()
                original_queries.append(key)
                if key == "/api/originals/list":
                    return route.fulfill(json=dict(rows=[document], page=1, pages=1, total=1,
                                                   categories=["出行安排"]))
                if key == "/api/originals/detail" and body.get("id")==5:
                    return route.fulfill(json=document)
            if not request.headers.get("x-csrf-token") or key not in (
                    "/api/studio/groups", "/api/studio/overview", "/api/studio/records", "/api/studio/lookup",
                    "/api/studio/record", "/api/records/catalog", "/api/rooms/open",
                    "/api/rooms/messages", "/api/rooms/members", "/api/govern/options",
                    "/api/govern/history", "/api/govern/coverage"):
                failures.append(key)
                return route.abort()
            if key == "/api/records/catalog":
                queries.append(request.post_data_json)
            if key == "/api/govern/history" and request.post_data_json.get("room")==4:
                return route.fulfill(json={"runs":[]})
            res = self.client.post(key, headers={"Origin": "http://127.0.0.1:18895",
                                   "X-CSRF-Token": request.headers["x-csrf-token"]},
                                   json=request.post_data_json)
            if key == "/api/govern/options":
                options = res.json()
                options["groups"].append({**options["groups"][0], "room":4, "name":"另一组"})
                return route.fulfill(json=options)
            if delay and key == "/api/studio/records":
                held.append((route, res.json()))
                return
            return route.fulfill(status=res.status_code, json=res.json())

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--disable-background-networking",
                "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                page = browser.new_page(viewport={"width": 1366, "height": 768}, service_workers="block")
                page.route("**/*", serve)
                page.on("pageerror", lambda e: failures.append(str(e)))
                page.set_default_timeout(6000)
                url = "https://studio.invalid"
                page.goto(url + "/studio#home")
                page.locator(".home-heading").wait_for()
                page.locator("#open-settings").click()
                self.assertTrue(page.locator('#console-settings a[href^="/media"]').is_visible())
                self.assertEqual(page.locator('#console-settings a[href^="/media"]').get_attribute("href"),
                                 "/media?account=2")
                self.assertFalse(page.locator('#console-settings a[href^="/assistant"]').count())
                page.keyboard.press("Escape")
                for height in (720, 768, 850, 936):
                    page.set_viewport_size({"width": 1366, "height": height})
                    self.assertTrue(page.locator(".app-nav").evaluate("""nav=>{
                        const links = [...nav.querySelectorAll("a,button")];
                        const bottom = nav.getBoundingClientRect().bottom;
                        return links.length===8 && links.every(a=>a.offsetHeight>=28) &&
                            links.at(-1).getBoundingClientRect().bottom <= bottom+1;
                    }"""), height)
                page.set_viewport_size({"width": 1366, "height": 768})
                page.locator("#collapse-nav").click()
                page.locator("body.compact").wait_for()
                self.assertTrue(page.locator("#mobile-group").is_visible())
                width = page.locator("#sidebar").bounding_box()["width"]
                delay = True
                with page.expect_request("**/api/studio/records"):
                    page.locator('.app-nav [data-view="records"]').click()
                page.wait_for_selector('#content[aria-busy="true"]')
                self.assertTrue(page.locator(".home-heading").is_visible())
                self.assertEqual(page.locator(".app-nav [aria-current]").get_attribute("data-view"), "records")
                self.assertTrue(held)
                delay = False
                route, payload = held.pop()
                route.fulfill(json=payload)
                page.locator("#record-filter").wait_for()
                self.assertFalse(page.locator("#content").evaluate("e=>e.inert"))
                page.evaluate('localStorage.setItem("studio.scope", "99/99")')
                page.keyboard.press("Control+k")
                self.assertEqual(page.locator('#jump-links a[href*="#lab"]').get_attribute("href"),
                                 url + "/studio?account=2&room=3#lab")
                self.assertEqual(page.locator('#jump-links a[href*="/reorganize"]').get_attribute("href"),
                                 url + "/reorganize?account=2&room=3")
                page.keyboard.press("Escape")
                page.locator('.app-nav a[href="/rooms?account=2&room=3"]').click()
                page.locator(".ro-line").first.wait_for()
                self.assertEqual(page.locator("#sidebar").bounding_box()["width"], width)
                page.locator("#collapse-nav").click()
                page.locator("#ro-govern").click()
                page.locator("#gov-task").wait_for()
                self.assertEqual(page.locator("#gov-room").text_content(), "摄影社")
                page.locator('[data-prompt="audit"]').click()
                self.assertTrue(page.locator("#gov-task").input_value())
                page.locator("#gov-task").fill("尚未提交的任务说明")
                with page.expect_response("**/api/govern/history"):
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
                self.assertEqual(page.locator("#gov-task").input_value(), "尚未提交的任务说明")
                self.assertNotIn("任务说明", page.url)
                self.assertIn("account=2", page.url)
                self.assertIn("room=3", page.url)
                page.locator("#scope").select_option("1")
                self.assertEqual(page.locator("#gov-room").text_content(), "另一组")
                self.assertEqual(page.locator("#gov-task").input_value(), "")
                self.assertIn("room=4", page.url)
                page.go_back()
                page.wait_for_function("document.getElementById('gov-room').textContent==='摄影社'")
                self.assertEqual(page.locator("#gov-task").input_value(), "尚未提交的任务说明")
                self.assertIn("room=3", page.url)
                page.keyboard.press("Control+k")
                page.locator("#jump-field").fill("最近消息")
                page.locator("#jump-links a").first.wait_for()
                page.keyboard.press("Escape")
                page.goto(url + "/records?account=2&room=3")
                page.locator("#records-scope:enabled").wait_for()
                self.assertEqual(queries[-1], {"account": 2, "room": 3})
                self.assertEqual(page.locator("#scope-label b").text_content(), "摄影社")
                self.assertEqual(page.locator("#scope-label small").text_content(), "示例助手")
                page.set_viewport_size({"width": 375, "height": 812})
                page.locator("#menu-toggle").click()
                page.locator('#sidebar label[for="records-scope"]').click()
                self.assertFalse(page.locator("#sidebar").is_visible())
                self.assertTrue(page.locator("#records-scope").evaluate("el=>document.activeElement===el"))
                page.set_viewport_size({"width": 1366, "height": 768})
                page.locator('#kb-tools > summary').click()
                page.locator('#kb-tools a[href^="/originals?"]').click()
                page.locator("#or-content").wait_for()
                with page.expect_response("**/api/originals/detail"):
                    page.locator("#or-query").fill("出发时间")
                    page.locator("#or-query").press("Enter")
                with page.expect_response("**/api/originals/detail"):
                    page.locator("#or-category").select_option("出行安排")
                self.assertEqual(page.locator("#or-content").text_content(), document["content"])
                self.assertEqual(urlsplit(page.url).query, "account=2&room=3&id=5")
                reads = len(original_queries)
                page.goto(url + "/originals?account=77&room=88&id=5")
                page.locator("#or-alert").wait_for()
                self.assertEqual(len(original_queries), reads)
                self.assertFalse(page.locator("#or-content").count())
                count = len(queries)
                page.goto(url + "/records?room=3&record_id=12")
                page.locator("#records-flash").wait_for()
                self.assertEqual(len(queries), count)
                self.assertTrue(page.locator('#record-list a[href="/records"]').is_visible())
                page.set_viewport_size({"width": 375, "height": 812})
                page.goto(url + "/studio#lab")
                page.locator("#question").wait_for()
                self.assertTrue(page.locator("#mobile-group").is_visible())
                page.locator("#menu-toggle").click()
                self.assertEqual(page.locator(".app-nav [aria-current]").get_attribute("data-nav-page"), "views")
                self.assertEqual(page.locator(".app-header h1").text_content(), "检索实验室")
                page.keyboard.press("Escape")
                self.assertFalse(page.locator("#sidebar").is_visible())
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 375)
                self.assertFalse(failures)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
