"""Synthetic catalogue navigation. Optional Chromium is entirely request-intercepted."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]

from fastapi.testclient import TestClient
from test_admin_app import _config, _seed_index, _seed_world
from wxbot_studio.admin.app import create_app
from wxbot_studio.curator import views

URL = "https://studio.invalid/views"
SCOPE = dict(account=2, room=7)
SAMPLES = [
    ("湖畔采风计划", "周六上午在北门集合，先去湖边记录候鸟，再回到书屋交换笔记。", "线下活动"),
    ("《灯塔信号》第二章", "灯塔熄灭的第三晚，海鸥带来了远方的信。", "连载"),
    ("海岸线", "棋盘以海岸为界，两队分别扮演商船和灯塔守望者。", "桌游规则"),
    ("秋季摄影展", "本次主题是雨后街景，每位参与者最多提交三张。", "共同创作"),
    ("角色小传 · 阿禾", "出生在沿海的小镇，在钟表店长大，擅长修补旧物。", "人物设定"),
    ("周末观星", "带上望远镜和备用电池，入夜前抵达山顶观景台。", "线下活动"),
    ("玻璃海", "只在月光下出现的港口，正是旅途的终点。", "世界设定"),
    ("夏季读书会", "每人推荐一本近来读过的书，一起讨论最喜欢的段落。", "读书笔记"),
    ("春日出游图册", "收录四月的旅行照片，按日期排列。", "共同创作"),
    ("城堡交换日", "每轮允许交换两块地形，完成贸易后结算金币。", "桌游规则"),
]


class CompactViews(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        _seed_world(folder / "world.db")
        _seed_index(folder / "index.db", synced_seq=0)
        self.client = TestClient(create_app(_config(folder), offline_govern=True),
                                 base_url="http://127.0.0.1:8889")
        self.addCleanup(self.client.close)

    def test_links_and_tools_remain_in_offline_workspace(self):
        page = self.client.get("/views")
        self.assertEqual(page.status_code, 200)
        for element in ("v-map", "classification-toggle", "v-key", "v-more", "v-new",
                        "v-settings", "v-log", "v-audit", "v-originals", "v-q", "v-layout"):
            self.assertIn(f'id="{element}"', page.text)
        self.assertNotIn("/views/demo", page.text)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_desktop_and_phone(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--no-first-run", "--disable-extensions", "--disable-component-update",
                "--disable-background-networking", "--disable-sync", "--disable-default-apps",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server",
            ])
            try:
                for width in (1440, 375):
                    with self.subTest(width=width):
                        ctx = browser.new_context(viewport=dict(width=width, height=850), service_workers="block")
                        try:
                            self.exercise(ctx, width)
                        finally:
                            ctx.close()
            finally:
                browser.close()

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_map_keeps_current_page_while_reading_and_clears_on_denial(self):
        from playwright.sync_api import sync_playwright
        from test_atlas import sample, view_store

        _, client, journal, binding, _ = sample()
        self.addCleanup(client.close)
        old = views.normalize(dict(name="摄影计划", match={"include": [1, 2, 4]}))
        key = view_store.save(journal, binding, "", 0, old)["key"]
        new = views.normalize(dict(name="摄影计划", match={"include": [1, 3]}))
        view_store.save(journal, binding, key, 1, new)
        errors, held = [], []
        defer = denied = False

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("external")
                return route.abort()
            if request.method == "GET" and (path == "/views/map" or path.startswith("/static/")):
                res = client.get(path)
                return route.fulfill(body=res.content, content_type=res.headers["content-type"])
            if (request.method != "POST" or not request.headers.get("x-csrf-token") or path not in (
                    "/api/studio/groups", "/api/views/suggestions", "/api/views/catalog", "/api/views/map",
                    "/api/views/revision", "/api/govern/catalog_coverage")):
                errors.append(path)
                return route.abort()
            resp = client.post(path, json=request.post_data_json, headers={
                "origin": "http://127.0.0.1:8889", "x-csrf-token": request.headers["x-csrf-token"]})
            if resp.status_code != 200:
                errors.append((path, resp.status_code))
            if denied and path == "/api/views/map":
                return route.fulfill(status=403, json={"error":"群权限已撤销"})
            if defer and path == "/api/views/map":
                held.append((route, resp.json()))
                return
            route.fulfill(status=resp.status_code, json=resp.json())

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--disable-background-networking",
                "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                page = browser.new_page(viewport={"width": 1366, "height": 768}, service_workers="block")
                page.set_default_timeout(6000)
                page.route("**/*", serve)
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(URL + "/map?account=3&room=2&view=" + key)
                page.locator("#layout").wait_for()
                self.assertEqual(page.locator("#al-phases button").count(), 5)
                defer = True
                with page.expect_request("**/api/views/map"):
                    page.locator('[data-phase="added"]').click()
                page.locator('#layout[aria-busy="true"]').wait_for()
                self.assertTrue(page.locator("#layout").is_visible())
                self.assertTrue(page.locator("#layout").evaluate("e=>e.inert"))
                route, data = held.pop()
                route.fulfill(json=data)
                page.locator('#layout[aria-busy="false"]').wait_for()
                self.assertEqual(page.locator("#al-phases button").count(), 5)
                self.assertFalse(page.locator("#layout").evaluate("e=>e.inert"))
                page.set_viewport_size({"width": 375, "height": 812})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
                denied = True
                with page.expect_response("**/api/views/map"):
                    page.locator("#al-refresh").click()
                page.locator("#al-state").wait_for()
                self.assertFalse(page.locator("#layout").is_visible())
                self.assertFalse(page.locator("#al-coverage").is_visible())
                self.assertFalse(errors)
            finally:
                browser.close()

    def exercise(self, ctx, width):
        errors, traffic, delayed = [], [], []
        hold = False
        groups = [dict(**SCOPE, name="星桥创作社", owner="合成账号")]
        catalogue = [dict(key=key, name=label, layout="list", archived=key=="old")
                     for key, label in (("all", "全部可见知识"), ("travel", "采风活动"),
                                        ("cards", "桌游设计"), ("old", "历史视图"))]
        cards = [dict(run="demo", number=i, name=title, count=1, labels=[], samples=[dict(id=i, title=text)],
                      description=summary) for i, (text, summary, title) in enumerate(SAMPLES[:3], 1)]
        job = dict(id="demo", at="2026-01-01T08:00:00Z", status="completed", cards=cards)

        def serve(route):
            req = route.request
            u = urlsplit(req.url)
            path = u.path
            if u.netloc != "studio.invalid":
                errors.append("external request")
                return route.abort()
            if path == "/views" or path.startswith("/static/"):
                response = self.client.get(path)
                return route.fulfill(body=response.content, content_type=response.headers["content-type"])
            if req.method != "POST" or not req.headers.get("x-csrf-token"):
                errors.append("missing POST or CSRF")
                return route.abort()
            if path == "/api/govern/options":
                return route.fulfill(json=dict(groups=groups, models=[], timezone="Asia/Shanghai"))
            body = req.post_data_json
            if any(body.get(k) != v for k, v in SCOPE.items()):
                errors.append("wrong scope")
                return route.abort()
            traffic.append(path)
            if path == "/api/views/catalog":
                return route.fulfill(json=dict(views=catalogue, layouts=views.LAYOUTS, fields=views.FIELDS,
                                                kinds=views.KINDS, groups=views.GROUPS, sorts=views.SORTS,
                                                has_suggestions=True))
            if path == "/api/views/suggestions":
                return route.fulfill(json=dict(groups=[job], count=3))
            if path == "/api/views/read":
                if hold:
                    delayed.append(route)
                    return
                entry = next(e for e in catalogue if e["key"] == body["key"])
                links = {1: "/records?record_id=1", 2: "/records?record_id=2&room=9",
                         3: "/records?record_id=4", 4: "/records?record_id=-4"}
                selection = [dict(id=i, title=name, href=links.get(i, f"/wiki/{i}"), reason="符合视图条件",
                                  values=dict(summary=summary, category=tag, scope="本群", updated="2026-01-01 16:30:00"))
                             for i, (name, summary, tag) in enumerate(SAMPLES, 1)
                             if body.get("query", "") in name]
                definition = dict(layout="list", fields=["summary", "category", "scope", "updated"],
                                  name=entry["name"], description="面向当前群的合成资料", group_by="none",
                                  sort="updated", match=dict(kinds=["work"]))
                return route.fulfill(json=dict(**entry, version=2, latest=2, definition=definition,
                                                revisions=[dict(version=2)], total=len(selection), page=1,
                                                pages=1, groups=[dict(name="", rows=selection)]))
            errors.append(path)
            route.abort()

        ctx.route("**/*", serve)
        page = ctx.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda err: errors.append(str(err)))
        # Exercise an explicit saved layout. The landing page now uses the combined library.
        page.goto(URL + "?account=2&room=7&view=all")
        page.locator(".v-table tbody tr").first.wait_for()
        if width < 700:
            self.assertTrue(page.locator("#mobile-group").is_visible())
            self.assertIn("星桥创作社", page.locator("#mobile-group").text_content())
        self.assertEqual(page.locator(".v-table tbody tr").count(), len(SAMPLES))
        self.assertNotIn("/api/views/suggestions", traffic)
        links = page.locator(".v-table tbody a")
        self.assertEqual(links.first.get_attribute("href"), "/records?account=2&room=7&record_id=1")
        for i in range(1, 4):
            self.assertEqual(links.nth(i).get_attribute("href"), f"/wiki/{i+1}")
        self.assertFalse(page.locator(".v-reason").count())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        self.assertLess(page.locator(".v-table").bounding_box()["y"] -
                        page.locator(".knowledge-tabs").bounding_box()["height"], 265 if width < 700 else 205)
        self.assertIn("room=7", page.locator("#v-map").get_attribute("href"))
        hold = True
        with page.expect_request("**/api/views/read"):
            page.locator("#v-key").select_option("travel")
        page.locator('#v-results[aria-busy="true"]').wait_for()
        self.assertTrue(page.locator(".v-table").is_visible())
        self.assertTrue(page.locator("#v-space").evaluate("e=>e.inert"))
        hold = False
        delayed.pop().fulfill(status=503, json={"error": "请稍后再试"})
        page.locator("#v-alert").wait_for()
        self.assertEqual(page.locator("#v-key").input_value(), "all")
        self.assertTrue(page.locator(".v-table").is_visible())
        self.assertFalse(page.locator("#v-space").evaluate("e=>e.inert"))
        self.assertNotIn("view=travel", page.url)
        page.locator("#v-more summary").click()
        self.assertTrue(page.locator("#v-log").is_visible())
        self.assertFalse(page.locator("#v-audit").is_visible())
        page.keyboard.press("Escape")
        self.assertFalse(page.locator("#v-log").is_visible())
        page.locator("#v-q").fill("湖畔")
        page.get_by_text("1 条 · 最近更新", exact=True).wait_for()
        page.locator("#v-clear").click()
        page.get_by_text("10 条 · 最近更新", exact=True).wait_for()
        for layout, target in (("cards", ".v-grid"), ("timeline", ".v-timeline"), ("list", ".v-table")):
            page.locator(f"[data-layout={layout}]").click()
            page.locator(target).wait_for()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator("#v-more summary").click()
        page.locator("#v-log").click()
        page.locator(".v-revisions").wait_for()
        page.locator("#v-close").click()
        if width > 1050:
            page.locator("[data-ideas]").click()
        else:
            page.locator("#v-key").select_option(":ideas")
        page.locator(".sg-card").first.wait_for()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        self.assertIn("account=2", page.url)
        self.assertIn("ideas=1", page.url)
        page.locator("#v-more summary").click()
        self.assertFalse(page.locator("#v-log").is_visible())
        page.keyboard.press("Escape")
        page.locator("#v-key").select_option("old")
        page.locator("[data-act=restore]").wait_for()
        self.assertFalse(page.locator("#v-settings").is_visible())
        page.locator("#v-key").select_option("cards")
        page.locator("#v-settings").click()
        page.locator("#v-definition").wait_for()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator("#v-definition [name=name]").fill("新名称")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));"
                      "window.dispatchEvent(new PopStateEvent('popstate'))")
        self.assertFalse(page.locator("#v-dialog").is_visible())
        self.assertEqual(page.locator("#v-definition [name=name]").input_value(), "新名称")
        page.locator("#v-key").select_option("travel")
        page.locator("#v-cancel").click()
        self.assertEqual(page.locator("#v-definition [name=name]").input_value(), "新名称")
        page.locator("#v-key").select_option("travel")
        page.locator("#v-confirm").click()
        page.locator(".v-table").wait_for()
        self.assertIn("view=travel", page.url)
        self.assertIn("room=7", page.url)
        page.goto(URL + "?account=2&room=7&ideas=1&focus=demo")
        page.locator(".sg-card").first.wait_for()
        page.goto(URL + "?account=99&room=999")
        page.locator("#v-alert").wait_for()
        self.assertEqual(page.locator(".v-table").count(), 0)
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
