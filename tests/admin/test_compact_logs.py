"""Synthetic-only coverage for process logs and the separate task history."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_app import _seed_world, _seed_index, _config, create_app, db, NOW, TestClient
from wxbot_studio.core.events import RuntimeLog

BASE = "http://127.0.0.1:8889"


class CompactLogs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        _seed_world(root / "world.db")
        _seed_index(root / "index.db", synced_seq=0)
        conn = db.connect(root / "world.db")
        try:
            conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(3,2,?)", (NOW,))
            conn.execute("INSERT INTO usage_logs(trace_id,stage,provider,model,input_tokens,output_tokens,created_at)"
                         " VALUES('trace-1','l4_reply','service','example',30,5,?)", (NOW,))
        finally:
            conn.close()
        self.client = TestClient(create_app(_config(root), offline_govern=True), base_url=BASE)
        self.addCleanup(self.client.close)

    def test_views_and_controls(self):
        for path, markers in (
            ("/logs", ["reload-logs", "levels", "log-query", "log-source", "check-now", "follow",
                       "toggle-live", "log-scope", "live-lines", "earlier", "restore-lines", "log-detail"]),
            ("/logs/history", ["activity-since", "sync", "auto-sync", "related", "activity-filter", "numbers"]),
        ):
            html = self.client.get(path).text
            self.assertIn(f'href="{path}" aria-current="page"', html)
            for marker in markers:
                self.assertEqual(html.count(f'id="{marker}"'), 1, marker)
        usage = self.client.get("/usage").text
        self.assertNotIn("/static/logs.css", usage)
        self.assertEqual(usage.count('id="activity-search"'), 1)
        self.assertLess(usage.index('id="activity-search"'), usage.index('id="numbers"'))
        self.assertIn('<option value="memo">', usage)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "opt-in browser checks")
    def test_desktop_and_mobile(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--disable-sync", "--no-first-run",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server",
            ])
            try:
                for width in (1440, 768, 375, 320):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": 850},
                                                      service_workers="block", accept_downloads=False)
                        try:
                            self.exercise(context, width)
                        finally:
                            context.close()
            finally:
                browser.close()

    def exercise(self, context, width):
        errors, refreshes = [], []
        failure = None
        log = RuntimeLog()
        for i in range(45):
            log.write("历史检查", f"批次 {i} 已核对")
        log.write("检索实验", "试查完成", context={"trace": "example", "account": 3, "room": 2})
        log.write("知识管家", "需要重新核对来源", level="WARNING", metrics={"待核对": 2},
                  context={"account": 3, "room": 2, "run": "demo", "step": 2})
        log.write("索引", "示例 <b>未完成</b>", level="ERROR", metrics={"耗时": "15 ms"})
        data = dict(log.read(), pid=1234)

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc == "studio.invalid":
                path = url.path
                if path in ("/logs", "/logs/history", "/usage") or path.startswith("/static/"):
                    resp = self.client.get(path)
                    return route.fulfill(body=resp.content, content_type=resp.headers["content-type"])
                if path == "/api/logs":
                    refreshes.append(path)
                    return route.fulfill(json=data)
                if request.method == "POST" and request.headers.get("x-csrf-token"):
                    if path == "/api/studio/groups":
                        return route.fulfill(json={"groups": [{"account": 3, "room": 2,
                                                               "owner": "示例助手", "name": "云帆读书演练群"}]})
                    if path == "/api/activity":
                        if failure:
                            return route.fulfill(status=failure, json={"error":"模拟查询中断"})
                        resp = self.client.post(path, json=request.post_data_json, headers={
                            "origin": BASE, "x-csrf-token": request.headers["x-csrf-token"]})
                        return route.fulfill(body=resp.content, status=resp.status_code, content_type="application/json")
            errors.append(url.path)
            return route.abort()

        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("""
          window.EventSource = class {
            constructor() { window.feed = this }
            addEventListener() {}
            close() { this.closed = true }
          }
        """)
        page.goto("https://studio.invalid/logs")
        page.wait_for_function("Boolean(window.feed)")
        page.evaluate("data => window.feed.onmessage({data})", json.dumps(dict(log.read(limit=30), pid=1234)))
        page.locator(".log-entry.error").first.wait_for()
        self.assertEqual(page.locator("#issue-count").inner_text(), "2")
        self.assertEqual(page.locator("#error-count").inner_text(), "1")
        self.assertTrue(page.locator(".log-switch a[href='/traces']").is_visible())
        self.assertFalse(page.locator(".log-message b").count())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.assertTrue(page.locator("#live-lines").evaluate("e=>e.scrollWidth<=e.clientWidth"))
        if width > 1000:
            self.assertTrue(page.locator(".log-entry.error").first.evaluate("""e=>
                e.querySelector(".log-metrics").getBoundingClientRect().left -
                e.querySelector(".log-message").getBoundingClientRect().right < 24"""))
        self.assertTrue(page.locator(".log-switch a[href='/ops']").is_visible())
        # While reading a specific item, fetching older rows must not jump to
        # the bottom or resume the live stream.
        page.locator("#live-lines").evaluate("e=>e.scrollTop=130")
        page.locator("#follow[aria-pressed=false]").wait_for()
        page.locator("#toggle-live").click()
        visible = """e=>{
          const top=e.getBoundingClientRect().top;
          const row=[...e.querySelectorAll('.log-entry')].find(r=>r.getBoundingClientRect().bottom>top);
          return [row.dataset.seq, Math.round(row.getBoundingClientRect().top-top)];
        }"""
        before = page.locator("#live-lines").evaluate(visible)
        page.locator("#earlier").click()
        page.locator("#earlier").wait_for(state="hidden")
        self.assertEqual(page.locator("#live-lines").evaluate(visible), before)
        self.assertEqual(page.locator("#follow").get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator("#connection").inner_text(), "已暂停")
        page.locator("[data-level=errors]").click()
        self.assertEqual(page.locator(".log-entry:not(.error)").count(), 0)
        error_id = page.locator(".log-entry.error").get_attribute("data-seq")
        page.locator(".log-entry.error .log-message").click()
        page.locator("#show-around").click()
        self.assertEqual(page.locator(".log-located").get_attribute("data-seq"), error_id)
        self.assertTrue(page.locator(".log-entry.warning").is_visible())
        page.locator("#restore-filter").click()
        self.assertEqual(page.locator(".log-entry:not(.error)").count(), 0)
        self.assertEqual(page.locator("#connection").inner_text(), "已暂停")
        page.locator("#reload-logs").click()
        page.locator("#reload-logs:enabled").wait_for()
        page.wait_for_function("document.querySelector('#connection').textContent === '已暂停'")
        self.assertEqual(len(refreshes), 2)
        self.assertEqual(page.locator(".log-entry:not(.error)").count(), 0)
        page.locator("#clear-shown").click()
        page.locator("#restore-lines").click()
        page.locator("[data-level=all]").click()
        self.assertEqual(page.locator("#live-lines").evaluate(visible), before)
        page.locator("#log-query").fill("核对来源")
        page.locator(".log-message mark").first.wait_for()
        page.locator(".log-message").first.click()
        page.locator("#filter-current").click()
        self.assertIn("demo", page.locator("#only-flow").inner_text())
        page.locator("#end-flow").click()
        page.locator("[data-level=issues]").click()
        self.assertEqual(page.locator(".log-entry").count(), 2)
        page.locator("#reset-filters").click()
        self.assertTrue(page.locator("#reset-filters").is_disabled())
        page.locator(".log-switch a[href='/logs/history']").click()
        page.locator("#activity-list .event-row").first.wait_for()
        self.assertTrue(page.locator("#related").is_visible())
        self.assertLessEqual(page.locator("#activity-since").bounding_box()["x"] +
                             page.locator("#activity-since").bounding_box()["width"], width)
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        original_count = page.locator("#records-body .event-row").count()
        failure = 503
        page.locator("#sync").click()
        page.locator("#activity-error").wait_for()
        self.assertEqual(page.locator("#records-body .event-row").count(), original_count)
        self.assertIn("仍显示上次结果", page.locator("#activity-error").text_content())
        failure = 403
        page.locator("#sync").click()
        page.locator("#activity-list").wait_for(state="hidden")
        self.assertFalse(page.locator("#records-body .event-row").count())
        failure = None
        page.locator("#sync").click()
        page.locator("#activity-list .event-row").first.wait_for()
        page.locator("#sync:enabled").wait_for()
        page.locator(".log-switch a[href='/logs']").click()
        page.wait_for_function("Boolean(window.feed)")
        page.evaluate("data => window.feed.onmessage({data})", json.dumps(data))
        page.locator(".log-entry").first.wait_for()
        self.assertEqual(page.locator(".log-entry").count(), len(data["items"]))
        page.goto("https://studio.invalid/usage")
        page.locator("button.usage-row").first.wait_for()
        page.locator("button.usage-row").first.click()
        self.assertTrue(page.locator('#activity-dialog a[href="/traces/trace-1"]').is_visible())
        page.keyboard.press("Escape")
        page.locator("#failed-only").click()
        page.locator("#view-all").wait_for()
        self.assertEqual(page.locator("#state-filter").input_value(), "failed")
        page.locator("#failed-only").click()
        page.locator("button.usage-row").first.wait_for()
        page.locator("#model-filter summary").click()
        menu = page.locator("#model-filter > div").bounding_box()
        self.assertGreaterEqual(menu["x"], 0)
        self.assertLessEqual(menu["x"] + menu["width"], width)
        page.locator("#model").select_option("example")
        page.locator("#reset-model:enabled").wait_for()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator("#reset-model").click()
        page.wait_for_function("!document.querySelector('#model').value")
        page.locator("[data-measure=calls]").click()
        page.locator("[data-by=services]").click()
        page.locator("#breakdown button").first.click()
        page.wait_for_function("!!document.querySelector('#model').value")
        page.locator(".chart-bar").first.click()
        page.locator("#custom-dates").wait_for()
        page.locator("#sync:enabled").wait_for()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        search = page.locator("#activity-search")
        search.click()
        top = search.bounding_box()["y"]
        search.fill("无此项XYZ")
        page.locator("#view-all").wait_for()
        self.assertEqual(search.bounding_box()["y"], top)
        page.locator("#view-all").click()
        page.locator("button.usage-row").first.wait_for()
        page.locator("#purpose").select_option("memo")
        page.locator("#view-all").wait_for()
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
