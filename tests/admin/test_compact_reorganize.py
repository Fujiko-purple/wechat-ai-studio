"""Scoped reorganization controls against a disposable local TestClient only."""
from contextlib import closing
import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_reorg_workspace_admin as fixture


class CompactReorganize(unittest.TestCase):
    def setUp(self):
        self.example = fixture.ReorgAdmin()
        self.example.setUp()
        self.addCleanup(self.example.tearDown)

    def test_standard_and_advanced_workflows_remain_available(self):
        html = self.example.client.get("/reorganize").text
        for key in ("reorg-scope", "reorg-object-query", "reorg-split-query", "reorg-plan",
                    "reorg-abandon", "reorg-trial-questions", "reorg-raw-details", "reorg-list"):
            self.assertEqual(html.count(f'id="{key}"'), 1)
        self.assertIn("人工批准", html)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_scope_search_preview_and_advanced_editor(self):
        from playwright.sync_api import sync_playwright
        sample = self.example
        with closing(fixture.db.connect(sample.path)) as conn:
            conn.execute("UPDATE accounts SET display_name='示例助手'")
            conn.execute("UPDATE groups SET name='周末摄影社'")
            room = conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','club@chatroom',?)",
                                (fixture.TS,)).lastrowid
            conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
                         (room, 'club@chatroom', '读书小组', fixture.TS, fixture.TS))
            conn.execute("INSERT INTO account_groups VALUES(?,?,'active',1,?)", (sample.acct, room, fixture.TS))
            for oid, name in zip(sample.ids, ("周末约拍", "周末外拍")):
                conn.execute("UPDATE entities SET canonical_name=?,summary='周末到公园取景' WHERE object_id=?", (name, oid))
        plan = dict(schema_version=1, account_scope_id=sample.acct, group_scope_id=sample.group,
                    title="合并两份外拍安排", rationale="重复活动", operations=[dict(op_id="m", type="merge",
                    retain=dict(object_id=sample.ids[0], expected_version=1),
                    absorb=[dict(object_id=sample.ids[1], expected_version=1)],
                    field_resolutions=[dict(field=field, strategy="retain") for field in ("canonical_name", "summary")])])
        self.assertEqual(sample.api("save", plan=plan).status_code, 200)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--disable-background-networking",
                "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server"])
            try:
                for width in (1440, 375):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport=dict(width=width, height=850), service_workers="block")
                        try:
                            self.exercise(context, width)
                        finally:
                            context.close()
            finally:
                browser.close()

    def exercise(self, context, width):
        errors = []
        sample = self.example

        def serve(route):
            req = route.request
            url = urlsplit(req.url)
            path = url.path
            if url.netloc == "studio.invalid":
                if req.method == "GET" and (path == "/reorganize" or path.startswith("/static/")):
                    response = sample.client.get(path)
                    return route.fulfill(body=response.content, content_type=response.headers["content-type"])
                if req.method == "POST" and req.headers.get("x-csrf-token") and path in {
                    "/api/reorg/options", "/api/reorg/list", "/api/reorg/objects",
                    "/api/reorg/object_detail", "/api/reorg/preview",
                }:
                    response = sample.post(path, req.post_data_json)
                    return route.fulfill(status=response.status_code, json=response.json())
            errors.append(path)
            return route.abort()

        context.route("**/*", serve)
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(7000)
        page.goto("https://studio.invalid/reorganize")
        page.locator("#reorg-object-list article").first.wait_for()
        page.locator("#reorg-list [data-load]").wait_for()
        self.assertIn("周末摄影社", page.locator("#scope-label").text_content())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator("#reorg-object-query").fill("周末约拍")
        page.locator("#reorg-object-query").press("Enter")
        page.wait_for_function("document.querySelectorAll('#reorg-object-list article').length===1")
        page.locator("[data-merge-action=retain]").click()
        page.locator("[data-merge-selected=retain]").wait_for()
        page.locator("#reorg-object-query").fill("周末外拍")
        page.locator("#reorg-object-query").press("Enter")
        page.locator("[data-merge-action=absorb]:enabled").click()
        page.locator("[data-merge-selected=absorb]").wait_for()
        page.locator("#reorg-preview").click()
        page.locator("#reorg-preview-summary").wait_for()
        self.assertTrue(page.locator("#reorg-submit").is_disabled())
        page.locator("#reorg-advanced-json summary").click()
        self.assertIn("merge", page.locator("#reorg-plan").input_value())
        page.locator("#reorg-scope").select_option("1")
        self.assertEqual(page.locator("#reorg-plan").input_value(),"")
        self.assertIn("读书小组",page.locator("#scope-label").text_content())
        self.assertIn("读书小组",page.locator("#mobile-group").text_content())
        self.assertIn("account=", page.url)
        self.assertIn("room=", page.url)
        page.evaluate("localStorage.removeItem('studio.scope')")
        page.reload()
        page.locator("#reorg-scope:enabled").wait_for()
        page.wait_for_function("document.querySelector('#scope-label').textContent.includes('读书小组')")
        self.assertNotIn("无效", page.locator("#reorg-error").text_content())
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
