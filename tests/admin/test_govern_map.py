"""A real task, its authorized receipts and its draft map, with synthetic data only."""

from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("src", "tests/curator", "tools/eval")]

from fastapi.testclient import TestClient
from test_discovery import SCOPE, run_guided, sample, seed
from test_manual import DONE, DRAFT, FIND, MODEL, launch, service
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app
from wxbot_studio.storage.schema_world import utc_now_iso


class TaskMap(unittest.TestCase):
    def setUp(self):
        cfg, world = self.enterContext(sample())
        self.ids = seed(world)
        world.execute(
            "INSERT INTO links(src_object_id,dst_object_id,relation,created_at) VALUES(?,?,'mentions',?)",
            (self.ids[2], self.ids[0], utc_now_iso()),
        )
        world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,'m1',?)",
            (self.ids[1], utc_now_iso()),
        )
        self.world = world
        self.version = world.execute("PRAGMA data_version").fetchone()[0]
        self.job = run_guided(cfg)
        self.assertEqual(self.job["status"], "completed")
        self.compare = next(e for e in self.job["events"] if e["tool"] == "compare_topics")
        policy = AdminSecurityPolicy.from_config(cfg)
        self.origin = "http://127.0.0.1:" + str(policy.port)
        self.client = TestClient(create_app(cfg, offline_govern=True, policy=policy), base_url=self.origin)
        self.addCleanup(self.client.close)
        self.actions = Counter()
        self.errors = []

    def test_batch_excludes_disputed_only_row_and_keeps_overlap(self):
        self.client.get("/govern")
        policy = AdminSecurityPolicy.from_config(self.client.app.state.cfg)
        headers = {"origin": self.origin, "x-csrf-token": self.client.cookies.get(policy.csrf_cookie)}
        response = self.client.post("/api/views/map", headers=headers, json=dict(SCOPE, batch=self.job["id"]))
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(self.compare["subject"], "4 条知识")
        self.assertTrue(self.compare["intent"])
        self.assertNotIn("本次选择 0 条", self.job["events"][0]["summary"])
        self.assertEqual(result["batch"], dict(themes=2, overlap=1))
        self.assertEqual(result["structure"]["counts"], dict(all=3, linked=2, overlap=1, sourced=1, missing=2))
        self.assertEqual(result["structure"]["pairs"], 1)
        self.assertEqual({item["oid"] for item in result["items"]}, set(self.ids[:3]))
        self.assertEqual(self.version, self.world.execute("PRAGMA data_version").fetchone()[0])

    def serve(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        reads = {
            "/api/studio/groups", "/api/views/catalog", "/api/views/map", "/api/views/suggestions",
            "/api/views/revision", "/api/govern/options", "/api/govern/history", "/api/govern/detail",
            "/api/govern/event", "/api/govern/catalog_coverage",
        }
        if url.netloc != "studio.invalid":
            self.errors.append("external request")
            return route.abort()
        if path == "/api/govern/preview" and hasattr(self, "previews"):
            self.previews.append(request.post_data_json)
            reads.add(path)
        if request.method == "GET" and (path in ("/govern", "/views/map") or path.startswith("/static/")):
            response = self.client.get(path)
        elif request.method == "POST" and path in reads:
            self.actions[path] += 1
            response = self.client.post(path, json=request.post_data_json, headers={
                "origin": self.origin, "x-csrf-token": request.headers["x-csrf-token"],
            })
        else:
            self.errors.append(path)
            return route.abort()
        if response.status_code != 200:
            self.errors.append((path, response.status_code))
        if path == "/api/govern/detail" and hasattr(self, "display_sample"):
            self.assertIs(request.post_data_json.get("show_thought"), True)
            data = response.json()
            event = next(e for e in reversed(data["events"]) if e["kind"] == "model")
            event.update(thought=self.display_sample, thought_ttl_ms=2200)
            return route.fulfill(status=200, json=data)
        if path == "/api/govern/detail" and hasattr(self, "running_events"):
            # A stable saved task supplies the real receipt. Only the poll responses
            # differ, so the test controls exactly when the next step arrives.
            return route.fulfill(status=200, json=dict(response.json(), status="running",
                                 events=self.running_events, summary="", findings=[], classes=[]))
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers["content-type"])

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_receipts_map_sources_and_return(self):
        self.browse(self.exercise)

    def browse(self, exercise):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 910}, service_workers="block")
                page.set_default_timeout(6500)
                page.route("**/*", self.serve)
                page.on("pageerror", lambda err: self.errors.append(str(err)))
                exercise(page)
                self.assertFalse(self.errors)
            finally:
                browser.close()
        self.assertEqual(self.version, self.world.execute("PRAGMA data_version").fetchone()[0])

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_conversation_preserves_notes_and_loads_only_requested_round(self):
        worker = service(self.client.app.state.cfg, DONE, DONE)
        req = dict(SCOPE, model=MODEL, mode="catalog")
        first = launch(worker, dict(req, task="查找观测台的记录 <旧版本>"))
        second = launch(worker, dict(req, parent=first["id"], task="再核对重名条目"))
        self.assertEqual(second["status"], "completed")

        def check(page):
            page.set_viewport_size(dict(width=1280, height=720))
            page.goto("https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=second["id"])))
            page.locator("#gov-previous .gov-load-round").wait_for()
            self.assertEqual(self.actions["/api/govern/detail"], 1)
            self.assertTrue(page.locator("#gov-presets").is_hidden())
            self.assertTrue(page.locator("#gov-history").is_hidden())
            self.assertEqual(page.locator("#gov-toggle-history").get_attribute("aria-expanded"), "false")
            self.assertEqual(page.locator("#gov-name").inner_text(), second["task"])
            page.locator("#gov-toggle-history").click()
            self.assertTrue(page.locator("#gov-history").is_visible())
            page.locator("#gov-toggle-history").click()
            self.assertTrue(page.locator("#gov-history").is_hidden())
            page.locator("#gov-toggle-history").click()
            page.locator("[data-run-filter=live]").click()
            page.locator(".gov-filter-empty").wait_for()
            self.assertEqual(page.locator("#gov-runs a:visible").count(), 0)
            page.locator("[data-run-filter=all]").click()
            self.assertEqual(page.locator("#gov-runs a:visible").count(), 3)
            page.locator("#gov-toggle-history").click()
            page.locator("#gov-tools > summary").click()
            self.assertTrue(page.locator("#gov-coverage").is_visible())
            page.keyboard.press("Escape")
            self.assertFalse(page.locator("#gov-tools").evaluate("el=>el.open"))
            page.locator("#gov-info > summary").click()
            self.assertTrue(page.locator("#gov-meter").is_visible())
            page.locator("#gov-show-activity").click()
            self.assertEqual(page.locator("#govern").get_attribute("data-pane"), "activity")
            page.locator("#gov-panes [data-pane=chat]").click()
            task = page.locator("#gov-task")
            self.assertIn("备注", page.locator("#gov-composer-title").inner_text())
            self.assertLessEqual(page.locator("#gov-editor").bounding_box()["height"], 108)
            task.fill("保留未提交的说明")
            page.locator(".gov-load-round").click()
            page.locator(".gov-prior").wait_for()
            self.assertIn(first["task"], page.locator(".gov-prior").inner_text())
            self.assertEqual(self.actions["/api/govern/detail"], 2)
            self.assertIn(second["task"], page.locator("#gov-request").inner_text())
            self.assertEqual(page.locator("#gov-model").input_value(), "local")
            self.assertIn("备注", task.get_attribute("placeholder"))
            page.set_viewport_size(dict(width=375, height=812))
            page.locator("#gov-list").click()
            self.assertTrue(page.locator("#gov-history").is_visible())
            page.locator("#gov-hide-list").click()
            self.assertFalse(page.locator("#gov-history").is_visible())
            for key in ("activity", "results", "chat"):
                button = page.locator("#gov-panes [data-pane=" + key + "]")
                button.click()
                self.assertEqual(button.get_attribute("aria-pressed"), "true")
                self.assertEqual(task.is_visible(), key == "chat")
                self.assertEqual(page.locator("#gov-execution").evaluate("el=>el.open"), key == "activity")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            page.locator("#gov-back").click()
            page.locator("#gov-follow #gov-continue").click()
            self.assertEqual(task.input_value(), "保留未提交的说明")
            self.assertEqual(page.locator("button#gov-continue").count(), 0)
            self.assertLessEqual(page.locator("#gov-editor").bounding_box()["height"], 108)
            page.locator("#gov-panes [data-pane=activity]").click()
            self.assertTrue(task.is_hidden())
            page.locator("#gov-panes [data-pane=chat]").click()
            page.locator("#gov-previous a").click()
            page.locator("#gov-previous").wait_for(state="hidden")
            page.locator("#gov-editor").wait_for()
            self.assertEqual(task.input_value(), "")
            self.assertEqual(page.locator(".gov-prior").count(), 0)
            page.locator("#gov-reset").click()
            page.locator("#gov-presets").wait_for()
            self.assertTrue(page.locator("#gov-panes").is_hidden())
            self.assertEqual(page.locator("#gov-window").input_value(), "catalog")
            self.assertCountEqual(page.locator("#gov-presets button").evaluate_all(
                "buttons => buttons.map(b => b.dataset.prompt)"),
                ["audit", "check", "probe", "class", "organize", "relate"])
        self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_optional_model_display_text_is_inline_escaped_and_expires(self):
        self.display_sample = "测试说明 <img src=x onerror=alert(1)>\n仅用于检查折叠显示。"

        def check(page):
            task = "https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=self.job["id"]))
            page.goto(task)
            row = page.locator("#gov-recap details.ga-thought")
            row.wait_for()
            self.assertFalse(row.evaluate("e=>e.open"))
            self.assertFalse(row.locator("img").count())
            row.locator("summary").focus()
            page.keyboard.press("Enter")
            self.assertTrue(row.evaluate("e=>e.open"))
            self.assertIn("仅用于检查折叠显示", row.inner_text())
            self.assertFalse(page.locator("#govern .ga-thought img").count())
            self.assertFalse(self.actions["/api/govern/event"])
            page.wait_for_function("document.querySelectorAll('#govern .ga-thought').length===0")
            self.assertNotIn("仅用于检查折叠显示", page.locator("#govern").text_content())

        self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_followup_editor_and_step_shortcuts(self):
        def check(page):
            task = "https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=self.job["id"]))
            page.goto(task)
            page.locator("#gov-recap .gov-action-line").first.wait_for()
            self.assertEqual(page.locator(".gov-answer > svg").count(), 0)
            self.assertEqual(page.locator("#gov-recap .gov-action-line").count(), 5)
            page.locator("#gov-panes [data-pane=activity]").click()
            page.locator(".ga-search").fill("不在本次记录中的工具")
            self.assertEqual(page.locator(".ga-activity:visible").count(), 0)
            page.locator("#gov-panes [data-pane=chat]").click()
            page.locator(".gov-older-steps").click()
            self.assertEqual(page.locator(".ga-search").input_value(), "")
            self.assertTrue(page.locator(".ga-located").is_visible())
            page.locator("#gov-panes [data-pane=chat]").click()
            self.assertFalse(self.actions["/api/govern/event"])
            button = page.locator("#gov-recap [data-step='%s']" % self.compare["seq"])
            page.mouse.move(0, 0)
            glyph = button.locator(".gov-step-icon svg").first
            caret = button.locator(".gov-step-icon svg").last
            self.assertTrue(glyph.is_visible())
            self.assertFalse(caret.is_visible())
            self.assertFalse(button.locator(":scope > svg").count())
            button.hover()
            self.assertFalse(glyph.is_visible())
            self.assertTrue(caret.is_visible())
            self.assertFalse(self.actions["/api/govern/event"])
            button.click()
            results = page.locator("#gov-recap .gov-inline-receipt .ga-results li").first
            results.wait_for()
            self.assertEqual(button.get_attribute("aria-expanded"), "true")
            self.assertEqual(page.locator("#govern").get_attribute("data-pane"), "chat")
            self.assertEqual(self.actions["/api/govern/event"], 1)
            button.press("Space")
            self.assertFalse(results.is_visible())
            button.press("Enter")
            self.assertTrue(results.is_visible())
            self.assertEqual(self.actions["/api/govern/event"], 1)
            page.locator("#gov-recap [data-jump-step='%s']" % self.compare["seq"]).click()
            page.locator(".ga-located .ga-results li").first.wait_for()
            page.locator("#gov-panes [data-pane=chat]").click()
            for width, height in ((1280, 720), (375, 812), (320, 568)):
                page.set_viewport_size(dict(width=width, height=height))
                editor = page.locator("#gov-editor")
                self.assertLessEqual(editor.bounding_box()["height"], 108)
                page.locator("#gov-window").select_option("range")
                page.locator("#gov-panel").wait_for()
                page.locator("#gov-from").fill("2026-01-01")
                page.locator("#gov-to").fill("2026-01-02")
                page.keyboard.press("Escape")
                self.assertTrue(page.locator("#gov-dates").is_hidden())
                self.assertIn("01-02", page.locator("#gov-window").get_attribute("title"))
                self.assertLessEqual(editor.bounding_box()["height"], 108)
                page.locator("#gov-options > summary").click()
                self.assertEqual(page.locator("#gov-from").input_value(), "2026-01-01")
                page.locator("#gov-batches").fill("")
                page.locator("#gov-done").click()
                page.locator("#gov-window").select_option("catalog")
                self.assertTrue(page.locator("#gov-batches").is_disabled())
                page.locator("#gov-task").fill("核对已有知识")
                self.assertTrue(editor.evaluate("el=>el.checkValidity()"))
                page.locator("#gov-task").fill("")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
                self.assertTrue(page.locator(".gov-bottom").evaluate("el=>el.scrollWidth<=el.clientWidth+1"))
                self.assertTrue(page.locator("#gov-preview").is_visible())
        self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_draft_summary_and_evidence_are_available_before_review(self):
        draft = dict(DRAFT, arguments=dict(DRAFT["arguments"],
            fields=dict(term="蓝灯", meaning="周四读书会集合信号，见到蓝灯就到约定地点集合。")))
        worker = service(self.client.app.state.cfg, FIND, draft, DONE)
        run = launch(worker)
        self.assertEqual(len(run["drafts"]), 1)

        def check(page):
            page.goto("https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=run["id"])))
            card = page.locator(".gov-card[data-type=drafts]")
            self.assertIn("尚未送审", page.locator(".gov-review-state").inner_text())
            self.assertIn("集合信号", card.locator(".gov-change").inner_text())
            for width in (1280, 375, 320):
                page.set_viewport_size(dict(width=width, height=760))
                self.assertTrue(page.locator("#gov-stream").evaluate(
                    "el=>el.scrollWidth<=el.clientWidth+1"))
            card.click()
            page.locator("#gov-submit").wait_for()
            self.assertIn("集合信号", page.locator("#gov-inspector").inner_text())
            self.assertTrue(page.locator("#gov-inspector blockquote").first.is_visible())
            self.assertFalse(self.actions["/api/govern/submit"])

        with patch("wxbot_studio.admin.routers.govern.Manual", return_value=worker):
            self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_optional_limit_is_separate_from_each_model_window(self):
        self.previews = []
        worker = service(self.client.app.state.cfg, DONE)

        def check(page):
            page.set_viewport_size(dict(width=375, height=812))
            page.goto("https://studio.invalid/govern?" + urlencode(SCOPE))
            page.locator("#gov-task").fill("核对已有知识")
            page.locator("#gov-model").select_option(MODEL)
            page.locator("#gov-window").select_option("catalog")
            page.locator("#gov-preview").click()
            limits = page.locator("#gov-modal-content .gov-limits")
            self.assertIn("累计用量仅统计", limits.inner_text())
            self.assertIn("单次上下文", limits.inner_text())
            self.assertIn("最大输出", limits.inner_text())
            self.assertNotIn("NaN", limits.inner_text())
            self.assertNotIn("token_limit", self.previews[-1])
            self.assertTrue(page.locator("#gov-ok").is_disabled())
            page.locator("#gov-dialog [data-close]").first.click()
            page.locator("#gov-options > summary").click()
            limit = page.locator("#gov-token-limit")
            for bad in ("0", "2.5", "2147483648"):
                limit.fill(bad)
                self.assertFalse(limit.evaluate("el=>el.checkValidity()"))
            limit.fill("750000")
            page.locator("#gov-depth").select_option("extended")
            page.locator("#gov-done").click()
            page.locator("#gov-preview").click()
            self.assertIn("累计上限 750,000 token", limits.inner_text())
            self.assertIn("最后一次可能超出", limits.inner_text())
            self.assertEqual(self.previews[-1]["token_limit"], 750000)
            self.assertTrue(page.locator("#gov-ok").is_disabled())
            page.locator("#gov-dialog [data-close]").first.click()
            page.locator("#gov-model").select_option("local")
            self.assertTrue(limit.is_disabled())
            page.locator("#gov-preview").click()
            page.locator("#gov-ok").wait_for()
            self.assertNotIn("token_limit", self.previews[-1])
            self.assertTrue(limits.is_hidden())

        with patch("wxbot_studio.admin.routers.govern.Manual", return_value=worker):
            self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_adjustment_links_to_actual_next_attempt_without_replaying_payloads(self):
        bad = dict(tool="catalog", arguments={"purpose": "查阅目录"})
        good = dict(tool="catalog", arguments={}, purpose="核对现有知识及可见范围")
        done = dict(done=True, summary="【结论】已核对。1. 分类建议：分别归档。二、待核对：<b>标题</b>。")
        cfg = self.client.app.state.cfg
        task = dict(SCOPE, mode="catalog", model=MODEL, task="核对已有知识")
        corrected = launch(service(cfg, bad, bad, good, done), task)
        failed = launch(service(cfg, bad, bad, bad), task)
        self.assertEqual((corrected["status"], failed["status"]), ("completed", "failed"))
        next_tool = next(e for e in corrected["events"] if e["tool"] == "catalog")

        def check(page):
            url = "https://studio.invalid/govern?"
            page.set_viewport_size(dict(width=320, height=660))
            page.goto(url + urlencode(dict(SCOPE, run=corrected["id"])))
            issues = page.locator("#gov-issues")
            issues.wait_for()
            self.assertIn("调整 1 次 · 任务已完成", issues.inner_text())
            self.assertIn("请求未执行 ×2", page.locator("#gov-recap").inner_text())
            self.assertIn("工具参数格式", page.locator("#gov-recap").inner_text())
            self.assertNotIn("purpose", page.locator("#gov-recap").inner_text())
            self.assertEqual(page.locator("#gov-outputs .gov-finding:visible").count(), 0)
            self.assertIn("未执行的请求 · 2 条", page.locator("#gov-outputs").inner_text())
            self.assertEqual(page.locator("#gov-conclusion .gov-statement strong").count(), 3)
            self.assertIn("<b>标题</b>", page.locator("#gov-conclusion").inner_text())
            page.locator("#gov-task").fill("保留这一轮整理建议")
            page.locator("#gov-panes [data-pane=activity]").click()
            page.locator(".ga-search").fill("没有这样的工具")
            page.locator("#gov-panes [data-pane=chat]").click()
            issues.click()
            self.assertEqual(page.locator(".ga-search").input_value(), "")
            self.assertEqual(page.locator("[data-filter=error]").get_attribute("aria-pressed"), "true")
            self.assertEqual(page.locator(".ga-activity:visible .ga-rejected").count(), 2)
            self.assertNotIn("arguments", page.locator(".ga-events").inner_text())
            self.assertEqual(page.locator('.ga-activity[data-adjustment=true]:visible').count(), 1)
            self.assertTrue(page.locator(f'[data-event="{next_tool["seq"]}"]').is_visible())
            self.assertEqual(page.locator('.ga-activity[data-kind=tool]:visible').count(), 1)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            page.locator("#gov-panes [data-pane=chat]").click()
            self.assertEqual(page.locator("#gov-task").input_value(), "保留这一轮整理建议")
            page.goto(url + urlencode(dict(SCOPE, run=failed["id"])))
            issues.wait_for()
            self.assertIn("调整 1 次 · 任务失败", issues.inner_text())
            issues.click()
            self.assertEqual(page.locator(".ga-activity:visible .ga-rejected").count(), 3)
            self.assertEqual(page.locator('.ga-activity[data-kind=tool]:visible').count(), 0)
            self.assertEqual(self.actions["/api/govern/event"], 0)

        self.browse(check)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_live_reading_pauses_outer_follow_and_keeps_filter_controls(self):
        self.running_events = [e for e in self.job["events"] if e["seq"] <= self.compare["seq"]]
        def check(page):
            page.set_viewport_size(dict(width=375, height=670))
            page.goto("https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=self.job["id"])))
            page.locator("#gov-panes [data-pane=activity]").click()
            search = page.locator(".ga-search")
            search.fill("不存在的工具")
            page.locator("#gov-panes [data-pane=chat]").click()
            self.assertTrue(search.is_visible())
            search.fill("")
            toggle = page.locator(f'[data-event="{self.compare["seq"]}"] .ga-detail-toggle')
            toggle.click()
            page.locator(".ga-results li").first.wait_for()
            start = toggle.bounding_box()["y"]
            with page.expect_response("**/api/govern/detail"):
                self.running_events.append(dict(self.compare, seq=self.compare["seq"]+1,
                                                label="到达的新活动", has_detail=False))
            page.locator(".ga-activity").filter(has_text="到达的新活动").wait_for()
            self.assertAlmostEqual(toggle.bounding_box()["y"], start, delta=3)
            page.locator("#gov-latest").click()
            self.assertTrue(page.locator("#gov-stream").evaluate(
                "el=>el.scrollHeight-el.scrollTop-el.clientHeight<3"))
            self.assertEqual(self.actions["/api/govern/event"], 1)
        self.browse(check)

    def exercise(self, page):
        task = "https://studio.invalid/govern?" + urlencode(dict(SCOPE, run=self.job["id"]))
        page.goto(task)
        page.locator(".gov-topic-summary").wait_for()
        page.locator("#gov-panes [data-pane=results]").click()
        self.assertTrue(page.locator("#gov-request").is_hidden())
        self.assertEqual(page.locator("#gov-result-count").inner_text(), "2")
        self.assertTrue(page.locator(".gov-topic-actions").is_visible())
        page.locator("#gov-panes [data-pane=chat]").click()
        self.assertIn("1 条暂未归类", page.locator(".gov-topic-summary").inner_text())
        self.assertEqual(page.locator(".gov-unresolved li").count(), 1)
        self.assertIn("黄昏", page.locator(".gov-unresolved li").inner_text())
        self.assertFalse(page.locator("#gov-execution").evaluate("el=>el.open"))
        page.locator("#gov-execution > summary").click()
        page.locator(".ga-search").fill("compare_topics")
        self.assertEqual(page.locator(".ga-activity:visible").count(), 1)
        self.assertFalse(self.actions["/api/govern/event"])
        page.locator(".ga-activity:visible .ga-detail-toggle").click()
        page.locator(".ga-results li").first.wait_for()
        self.assertEqual(page.locator(".ga-results li").count(), 4)
        self.assertEqual(page.locator(".ga-disputed").count(), 1)
        self.assertFalse(page.locator(".ga-technical").evaluate("el=>el.open"))
        self.assertEqual(self.actions["/api/govern/event"], 1)
        page.locator(".gov-topic-actions a[href^='/views/map']").click()
        page.locator(".al-entry").first.wait_for()
        self.assertEqual(parse_qs(urlsplit(page.url).query),
                         {k: [str(v)] for k, v in dict(SCOPE, batch=self.job["id"]).items()})
        self.assertEqual(page.locator(".al-entry").count(), 3)
        self.assertEqual(page.locator(".al-example").count(), 1)
        self.assertNotIn("黄昏", page.locator(".al-browser").inner_text())
        self.assertEqual(page.locator("#atlas-flag").inner_text(), "草案预览")
        # Same room, same document. Wait for the new data, not the retained previous frame.
        with page.expect_response("**/api/views/map"):
            page.locator("#al-view").select_option("all")
        page.locator('#layout[aria-busy="false"] .al-entry').first.wait_for()
        self.assertIn("黄昏", page.locator(".al-browser").inner_text())
        with self.subTest(view="saved"):
            self.assertEqual(page.locator("#atlas-flag").inner_text(), "已保存视图")
        with page.expect_response("**/api/views/map"):
            page.locator("#al-latest").click()
        page.locator('#layout[aria-busy="false"] .al-entry').first.wait_for()
        self.assertEqual(page.locator("#al-view").input_value(), "batch/" + self.job["id"])
        self.assertNotIn("黄昏", page.locator(".al-browser").inner_text())
        with self.subTest(view="draft"):
            self.assertEqual(page.locator("#atlas-flag").inner_text(), "草案预览")
        page.locator(".al-example").click()
        page.locator(".al-tree").wait_for()
        self.assertEqual(page.locator(".al-branch .al-relation-row").count(), 1)
        self.assertIn("观测台 提及 夜空", page.locator(".al-branch .al-relation-row").get_attribute("aria-label"))
        self.assertIn("望远镜", page.locator(".al-same-topic").inner_text())
        page.locator(".al-branch .al-relation-row").click()
        self.assertEqual(page.locator(".al-predicate").get_attribute("data-incoming"), "true")
        page.locator("#al-task").click()
        page.locator(".gov-topic-summary").wait_for()
        page.go_back()
        page.locator('#layout[aria-busy="false"] .al-tree').wait_for()
        self.assertEqual(page.locator(".al-relation-subject h2").inner_text(), "夜空")
        self.assertEqual(page.locator(".al-predicate").get_attribute("data-incoming"), "true")
        page.set_viewport_size({"width": 375, "height": 812})
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator("[data-mode=topics]").click()
        for lens in ("overlap", "sourced"):
            page.locator(f"[data-lens={lens}]").click()
            page.locator(f'[data-lens={lens}][aria-pressed="true"]').wait_for()
            self.assertEqual(page.locator(".al-entry").count(), 1)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator(".al-row-actions [data-jump=flow]").click()
        page.locator(".af-root").wait_for()
        self.assertIn("望远镜", page.locator(".af-fact").inner_text())
        self.assertIn("读书会", page.locator(".af-quotes").inner_text())
        page.locator("#al-switch").click()
        page.locator("#al-task").click()
        page.locator(".gov-topic-summary").wait_for()
        self.assertEqual(parse_qs(urlsplit(page.url).query)["run"], [self.job["id"]])
        page.go_back()
        page.locator('#layout[aria-busy="false"] .af-fact').wait_for()
        self.assertEqual(page.locator("#al-view").input_value(), "batch/" + self.job["id"])
        self.assertEqual(page.locator("#al-lenses [aria-pressed=true]").get_attribute("data-lens"), "sourced")
        self.assertIn("望远镜", page.locator(".af-fact").inner_text())
        page.locator("[data-mode=topics]").click()
        page.locator(".al-entry").first.wait_for()
        self.assertEqual(page.locator(".al-entry").count(), 1)
        self.assertIn("望远镜", page.locator(".al-entry").inner_text())
        page.goto(task + "&step=" + str(self.compare["seq"]))
        page.locator(".ga-located").wait_for()
        self.assertTrue(page.locator("#gov-execution").evaluate("el=>el.open"))
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))


if __name__ == "__main__":
    unittest.main()
