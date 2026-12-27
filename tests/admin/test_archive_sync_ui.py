"""Synthetic room-page checks. Set WXBOT_RUN_BROWSER_TESTS=1 to run isolated Chromium."""
from __future__ import annotations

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


class ArchiveSyncUI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="studio-sync-ui-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        _seed_world(root / "world.db")
        _seed_index(root / "index.db", synced_seq=0)
        self.cfg = _config(root)

    def client(self, *, offline=True, enabled=True):
        self.cfg.raw["archive_sync"] = {"enabled": enabled, "kind": "archive"}
        client = TestClient(create_app(self.cfg, offline_govern=offline), base_url="http://127.0.0.1:8889")
        self.addCleanup(client.close)
        return client

    def test_panel_requires_both_gates(self):
        for offline, enabled in ((True, True), (True, False), (False, True)):
            with self.subTest(offline=offline, enabled=enabled):
                html = self.client(offline=offline, enabled=enabled).get("/rooms").text
                for marker in ('id="archive-sync"', '/static/archive-sync.js', '/static/archive-sync.css'):
                    self.assertEqual(marker in html, offline and enabled)
                self.assertEqual('id="ro-policy"' in html, not offline)
                self.assertEqual('id="ro-govern"' in html, offline)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_desktop_and_narrow(self):
        from playwright.sync_api import sync_playwright

        client = self.client()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--no-first-run", "--disable-extensions", "--disable-component-update",
                "--disable-background-networking", "--disable-sync", "--disable-default-apps",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server",
            ])
            try:
                for width in (1280, 375):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": 850},
                                                      service_workers="block", accept_downloads=False)
                        try:
                            self.exercise(client, context)
                        finally:
                            context.close()
            finally:
                browser.close()

    def exercise(self, client, context):
        # Intercept every request. Only the template and its static assets reach TestClient.
        errors, writes, stored, deferred = [], [], [], []
        source = dict(id="a"*40, group_name="测试群 <b>甲</b>", account_name="虚构账号",
                      state="new", room=None, account=None, local_count=0)
        blocked = dict(id="b"*40, group_name=source["group_name"], account_name="合成账号",
                       state="blocked", reason="绑定已停用 <b>保留</b>")
        status = dict(kind="archive", login="other", login_name="", client="running",
                      group_count=1, groups=[source, blocked])
        offline = False

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("unexpected network request")
                return route.abort()
            if path == "/rooms" or path.startswith("/static/"):
                response = client.get(path)
                return route.fulfill(body=response.content, content_type=response.headers["content-type"])
            if request.method != "POST" or not request.headers.get("x-csrf-token"):
                errors.append("expected CSRF-protected POST")
                return route.abort()
            if path == "/api/archive-sync/status":
                if offline:
                    return route.fulfill(status=503, json={"error": "暂不可用"})
                return route.fulfill(json=status)
            if path == "/api/archive-sync/sync":
                writes.append(request.post_data_json)
                if len(writes) == 1:
                    deferred.append(route)
                    return
                if len(writes) == 2:
                    return route.fulfill(json=dict(account=5, room=2, cursor=7001, head=9002,
                                                    added=2, duplicates=1, more=True, index_pending=False))
                source.update(state="synced", local_count=4, first_ms=1700000000000,
                              last_ms=1701000000000, synced_at="2026-01-02T05:30:00Z")
                return route.fulfill(json=dict(account=5, room=2, cursor=9002, head=9002,
                                                added=1, duplicates=2, more=False, index_pending=True))
            if path == "/api/rooms/open":
                return route.fulfill(json={"groups": stored})
            if path in ("/api/rooms/members", "/api/rooms/messages"):
                return route.fulfill(json={"rows": []})
            errors.append("unexpected endpoint")
            route.abort()

        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto("https://studio.invalid/rooms")
        page.locator("#as-groups [data-sync]").wait_for()
        self.assertIn("发现 1 个群 · 共 2 项", page.locator("#as-summary").inner_text())
        self.assertIn("最近登录与来源账号不同", page.locator("#as-login").inner_text())
        self.assertEqual(page.locator("#as-groups b").count(), 0)
        self.assertEqual(page.locator(".as-row").last.locator("button").count(), 0)
        self.assertFalse(writes)
        # An in-flight page finishes before a stop. Its 'more' must not trigger another write.
        page.locator("[data-sync]").click()
        page.locator("#as-stop").click()
        self.assertEqual(len(deferred), 1)
        source.update(state="partial", account=5, room=2)
        stored.append(dict(account=5, room=2, owner="合成账号", name="演练群"))
        deferred.pop().fulfill(json=dict(account=5, room=2, cursor=5100, head=9002,
                                         added=3, duplicates=0, more=True, index_pending=False))
        page.get_by_role("button", name="继续同步").wait_for()
        page.locator("#as-stop").wait_for(state="hidden")
        self.assertEqual(len(writes), 1)
        self.assertIn("已停止", page.locator("#as-result").inner_text())
        page.locator("[data-sync]").click()
        page.locator("[data-watch]:enabled").wait_for()
        self.assertIn("全文索引待更新", page.locator("#as-result").inner_text())
        self.assertIn("新增 3 条 · 已有 3 条", page.locator("#as-result").inner_text())
        self.assertIn("本地 4 条", page.locator(".as-row").first.inner_text())
        self.assertNotIn("9002", page.locator("#archive-sync").inner_text())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.assertTrue(page.locator("#as-groups").evaluate("e=>e.scrollWidth<=e.clientWidth"))
        self.assertEqual(page.locator("#ro-govern").get_attribute("href"), "/govern?account=5&room=2")
        self.assertEqual(len(writes), 3)
        # Drive only the minute timer. No sleeps, application workers or service calls.
        page.evaluate("""() => {
          const schedule = window.setTimeout, cancel = window.clearTimeout;
          window.setTimeout = (fn, ms, ...args) => {
            if (ms !== 60000) return schedule(fn, ms, ...args);
            window.advance = () => { window.advance = null; fn(); };
            return -42;
          };
          window.clearTimeout = id => { if (id === -42) window.advance = null; else cancel(id); };
        }""")
        page.locator("[data-watch]").click()
        page.wait_for_function("typeof window.advance==='function'")
        self.assertIn("离开本页即停", page.locator("#as-summary").inner_text())
        page.evaluate("window.advance()")
        page.wait_for_function("typeof window.advance==='function'")
        page.locator("#as-stop").click()
        page.locator("#as-stop").wait_for(state="hidden")
        self.assertFalse(page.evaluate("Boolean(window.advance)"))
        self.assertEqual(writes, [{"id": source["id"]}]*5)
        page.locator("[data-archive]").click()
        self.assertFalse(page.locator("#archive-sync").evaluate("e=>e.open"))
        page.locator("#archive-sync summary").click()
        page.locator("[data-watch]").click()
        page.wait_for_function("typeof window.advance==='function'")
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertFalse(page.evaluate("Boolean(window.advance)"))
        self.assertEqual(writes, [{"id": source["id"]}]*6)
        offline = True
        page.locator("#as-reload").click()
        page.locator("#as-error").wait_for()
        self.assertTrue(page.locator("#ro-govern").is_visible())
        self.assertEqual(page.locator("[data-sync]").count(), 0)
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
