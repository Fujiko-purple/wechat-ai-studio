"""Exercise the dashboard → failed trace → operator checks path on synthetic data only."""
from contextlib import closing
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_traces as traces
import test_ops as ops


class OperationsUI(unittest.TestCase):
    def setUp(self):
        tmp, self.cfg, self.client = traces._fixture(count=8)
        self.addCleanup(self.client.close)
        self.key = traces._trace_id(0)
        data = json.loads(traces._trace_payload(0))
        data["notes"]["l0"].pop("trie_error", None)
        data["notes"]["l4"].update(model_id="文案模型", provider="线路甲")
        data["notes"]["send"]["config"]["extra"] = "no-service-config"
        data["notes"]["calls"] = [
            dict(purpose="router", attempts=[
                dict(provider="线路甲", model="规划模型", ok=False, reason_code="timeout",
                     failure_kind="stream_stall_timeout", stall_ms=512, discarded_chars=30,
                     timings=dict(first_response_ms=101, connect_ms=0, extra="no-stream-body"),
                     timeouts=dict(stall_s=0.5, total_s=3, extra="no-stream-key"),
                     latency_ms=700, request="no-model-prompt", headers="no-headers"),
                dict(provider="线路乙", model="规划模型", ok=True, latency_ms=410),
            ]),
            dict(purpose="reply", attempts=[
                dict(provider="线路丙", model="文案模型", sent=False, reason_code="context_limit"),
                dict(provider="线路甲", model="文案模型", ok=False, reason_code="timeout", latency_ms=900),
            ]),
        ]
        data["usage"].pop("l4", None)
        data.pop("reply", None)
        data["notes"].pop("post")
        data["timings"].pop("post")
        data.update(status="failed", reason_code="reply_timeout", raw_request="no-raw-request")
        data["config_snapshot"]["values"]["extra"] = "no-local-config"
        with closing(traces.db.connect(tmp / "world.db")) as conn:
            conn.execute("UPDATE groups SET name='星港研讨社' WHERE scope_id=3")
            conn.execute("INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at)"
                         " VALUES(4, 2, ?)", (traces.NOW,))
            work = conn.execute(
                "INSERT INTO objects(object_type,scope_id,created_at,updated_at)"
                " VALUES('work',2,?,?)", (traces.NOW, traces.NOW)
            ).lastrowid
            conn.execute("INSERT INTO works(object_id,scope_id,title,work_type) VALUES(?,2,'灯塔','novel')",
                         (work,))
            for number in range(1, 5):
                chapter = conn.execute(
                    "INSERT INTO objects(object_type,scope_id,created_at,updated_at)"
                    " VALUES('chapter',2,?,?)", (traces.NOW, traces.NOW)
                ).lastrowid
                conn.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,"
                             "content,char_count) VALUES(?,2,?,?,?,'章节样例',4)",
                             (chapter, work, number, f"第 {number} 章"))
            prompts = [
                ("木棉", "第三章留下的那张车票，后来出现过几次？"),
                ("南风", "活动计划改到周几了？"),
                ("阿溪", "想找一下上次的阅读笔记。"),
                ("南风", "谁负责周末的活动海报？"),
                ("晓山", "灯塔的故事后来有续篇吗？"),
                ("木棉", "帮我回忆一下我们的活动规则。"),
                ("小舟", "下周的线下交流都有哪些主题？"),
                ("雨声", "上次展示的海报是哪一版？"),
            ]
            conn.executemany("UPDATE messages SET sender_name=?,content=? WHERE msg_uid=?",
                             [(name, prompt, "h1:%032x" % i)
                              for i, (name, prompt) in enumerate(prompts)])
            conn.execute("UPDATE turn_traces SET status='failed', trace_json=? WHERE trace_id=?",
                         (json.dumps(data), self.key))
            conn.executemany(
                "INSERT INTO usage_logs(trace_id,stage,provider,model,usage_json,created_at)"
                " VALUES(?,?,?,?,?,?)", [
                    (self.key, "l1_router", "线路乙", "规划模型",
                     json.dumps(dict(total_tokens=1200, ok=True, payload="no-ledger-prompt")), traces.NOW),
                    (traces._trace_id(1), "router", "private-model", "other-model", "{}", traces.NOW),
                    (self.key, "memo", "wxid_hidden", "hidden@example.invalid",
                     json.dumps(dict(ok=True, reason_code="wxid_not_for_export")), traces.NOW),
                ],
            )
        self.world = tmp / "world.db"

    def test_redacted_calls_only_in_their_own_turn(self):
        before = ops._sha(self.world)
        detail = traces.data_traces.trace_detail(self.cfg, self.key)
        self.assertEqual(detail["models"]["calls"], 4)
        self.assertEqual(detail["models"]["skipped"], 1)
        self.assertEqual(detail["models"]["failed"], 2)
        self.assertEqual(detail["models"]["total"], 1200)
        body = self.client.get("/traces/" + self.key).text
        for forbidden in ("no-stream-body", "no-stream-key", "private-model", "other-model", "no-ledger-prompt", "no-model-prompt",
                          "no-headers", "no-local-config", "no-service-config", "no-raw-request", "wxid_hidden",
                          "hidden@example.invalid", "wxid_not_for_export"):
            self.assertNotIn(forbidden, body)
        for field in ("未调用", "文案模型", "规划模型", "查看", 'href="#phase-l1"', "滚动备忘"):
            self.assertIn(field, body)
        self.assertEqual(ops._sha(self.world), before)

    def test_legacy_diagnostics_are_scoped_and_redacted(self):
        old = json.loads(traces._trace_payload(0))
        old["notes"].pop("calls", None)
        old["attempts"] = [dict(stage="reply", ok=False, failure_kind="stall_timeout",
                                stall_ms=1100, discarded_chars=30, timeouts=dict(connect_s=-3),
                                timings=dict(first_token_ms="no-leak"), request="no-leak")]
        old["recall"] = {"error": "example_credential_value"}
        with closing(traces.db.connect(self.world)) as conn:
            conn.execute("UPDATE turn_traces SET trace_json=? WHERE trace_id=?",
                         (json.dumps(old), traces._trace_id(1)))
            conn.commit()
        with patch.object(traces.data_traces, "credentials", return_value=("example_credential_value",)):
            page = self.client.get("/traces/" + traces._trace_id(1))
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("example_credential_value", page.text)
        self.assertNotIn("no-leak", page.text)
        self.assertNotIn("上限 -3", page.text)
        self.assertIn("流式响应停滞", page.text)
        self.assertIn("1,100 ms", page.text)
        self.assertIn("丢弃字数", page.text)

    def test_history_without_ledger_or_well_formed_trace(self):
        with closing(traces.db.connect(self.world)) as conn:
            conn.execute("ALTER TABLE usage_logs RENAME TO unused_fixture")
            conn.execute("UPDATE turn_traces SET trace_json=? WHERE trace_id=?",
                         ('{"notes":{"calls":[{"request":"no-recovery-body"}]', traces._trace_id(1)))
        history = self.client.get("/traces/" + self.key)
        self.assertEqual(history.status_code, 200)
        self.assertIn("规划模型", history.text)
        broken = self.client.get("/traces/" + traces._trace_id(1))
        self.assertIn("已隐藏原文", broken.text)
        self.assertNotIn("no-recovery-body", broken.text)

    def test_counts_before_paging_and_in_group(self):
        for group, failed, count in [("", 1, 8), ("2", 1, 4), ("3", 0, 4)]:
            scope = traces.data_traces.list_traces(self.cfg, per_page=1, group=group, status="failed")
            self.assertEqual(scope["total"], failed)
            self.assertEqual(sum(scope["status_counts"].values()), count)
        dashboard = self.client.get("/").text
        for link in ("/traces?status=failed", "/wiki?kind=work", "/wiki?kind=chapter"):
            self.assertIn(f'href="{link}"', dashboard)
        self.assertIn("规划检索", self.client.get("/traces").text)
        row = traces.data_traces.list_traces(self.cfg, sort="oldest")["rows"][0]
        self.assertEqual(row["slowest_stage"], "l1")
        self.assertEqual(row["slowest_duration"], "1.2 s")

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_traces_and_ops_layout(self):
        from playwright.sync_api import sync_playwright
        _, _, _, self.ops, self.origin = ops._fixture()
        self.addCleanup(self.ops.close)
        self.errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
            try:
                for width in (1440, 375, 320):
                    with self.subTest(width=width):
                        page = browser.new_page(viewport={"width": width, "height": 910},
                                                service_workers="block")
                        try:
                            page.set_default_timeout(6000)
                            page.route("**/*", self.serve)
                            page.on("pageerror", lambda err: self.errors.append(str(err)))
                            self.exercise(page)
                        finally:
                            page.close()
            finally:
                browser.close()
        self.assertEqual(self.errors, [])

    def serve(self, route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.hostname != "studio.invalid":
            self.errors.append("external request")
            return route.abort()
        if req.method == "GET" and path == "/ops":
            response = self.ops.get(path, params=url.query)
        elif req.method == "GET" and (
            path in ("/", "/traces", "/studio") or path.startswith(("/static/", "/traces/", "/context/"))
        ):
            response = self.client.get(path, params=url.query)
        elif req.method == "POST" and path in (
                "/api/studio/groups", "/api/studio/records", "/api/studio/record", "/api/context"):
            response = self.client.post(path, json=req.post_data_json, headers={
                "origin": str(self.client.base_url).rstrip("/"),
                "x-csrf-token": req.headers.get("x-csrf-token", ""),
            })
        elif req.method == "POST" and path == "/ops/refresh":
            response = self.ops.post(path, headers={
                "origin": self.origin, "x-csrf-token": req.headers.get("x-csrf-token", ""),
            })
        else:
            self.errors.append(path)
            return route.abort()
        if response.status_code != 200:
            self.errors.append((path, response.status_code))
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers["content-type"])

    def fits(self, page, name):
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name)
        self.assertTrue(page.locator("#content").evaluate("n => n.scrollWidth <= n.clientWidth + 1"), name)

    def exercise(self, page):
        page.goto("https://studio.invalid/")
        self.fits(page, "overview")
        page.locator('.overview-counts a[href="#groups"]').click()
        self.assertTrue(page.url.endswith("#groups"))
        page.locator('.overview-counts a[href="/traces?status=failed"]').click()
        page.locator(".inspect-trace").first.wait_for()
        self.assertEqual(page.locator(".inspect-trace").count(), 1)
        page.locator(".trace-navigation a").first.click()
        page.locator('.trace-navigation [aria-current]').filter(has_text="全部").wait_for()
        self.fits(page, "traces")
        page.locator('select[name=group]').select_option("2")
        page.locator('select[name=sort]').select_option("slowest")
        page.locator(".inspect-filter button").click()
        page.locator('.trace-navigation a').filter(has_text="失败").click()
        page.locator('.inspect-trace').click()
        page.locator("#phase-l1").wait_for()
        self.assertEqual(page.locator("#phase-l1 .trace-result").all_text_contents(), ["失败", "成功"])
        self.assertEqual(page.locator("#phase-l4 .trace-result").all_text_contents(), ["未调用", "失败"])
        self.fits(page, "trace-detail")
        page.locator('.trace-recap a[href="#phase-l4"]').click()
        self.assertTrue(page.url.endswith("#phase-l4"))
        page.locator('.trace-recap a[href="#phase-l1"]').click()
        self.assertTrue(page.url.endswith("#phase-l1"))
        page.locator("#phase-l1 summary.inspect-between").click()
        page.locator("#phase-l1 details[open] summary.inspect-between").wait_for()
        diag = page.locator("#phase-l1 .trace-diagnostics-step")
        diag.locator("summary").click()
        self.assertIn("512 ms · 上限 0.5 秒", diag.inner_text())
        self.assertIn("丢弃字数", diag.inner_text())
        self.assertIn("0 ms", diag.inner_text())
        self.fits(page, "attempt-details")
        page.locator(".back-link").click()
        page.locator('.inspect-trace').wait_for()
        self.assertEqual(page.locator("select[name=group]").input_value(), "2")
        self.assertEqual(page.locator("select[name=sort]").input_value(), "slowest")
        self.assertEqual(page.locator(".inspect-trace").count(), 1)
        self.records(page)
        page.goto("https://studio.invalid/ops")
        self.fits(page, "ops")
        page.locator('.inspect-signals a[href="#storage"]').click()
        self.assertTrue(page.url.endswith("#storage"))
        page.locator("#storage a").click()
        self.assertTrue(page.url.endswith("#backup"))
        page.locator("#ops-refresh").click()
        page.locator("#ops-refresh-status").filter(has_text="已清空巡检缓存").wait_for()

    def records(self, page):
        page.goto("https://studio.invalid/studio?account=4&room=2#records")
        page.locator(".record").first.wait_for()
        self.fits(page, "records")
        page.locator("#record-status").select_option("failed")
        page.locator("#record-reset").wait_for()
        self.assertEqual(page.locator(".record").count(), 1)
        page.locator(".record").click()
        page.locator(".detail .context-entry").wait_for()
        self.assertIn("3 次用量未知", page.locator(".detail").inner_text())
        self.fits(page, "records-detail")
        page.locator(".context-entry a").click()
        page.locator("#snapshot").wait_for()
        self.assertIn("阶段合计", page.locator("#turn-figures").inner_text())
        self.assertTrue(page.locator("#retention-link").get_attribute("href").endswith("#persona/retention"))
        self.fits(page, "context")
        page.locator("[data-phase=router]").click()
        page.locator("[data-phase=router][aria-pressed=true]").wait_for()
        self.assertIn("失败后成功", page.locator("[data-phase=router]").inner_text())
        self.fits(page, "context-router")
        if page.viewport_size["width"] <= 680:
            page.locator("#piece-picker").select_option(index=1)
        else:
            page.locator("#stage-items button").last.click()
        self.assertEqual(page.locator("#piece-title").inner_text(), "请求结构")
        page.locator("#find-text").click()
        page.locator("#text-search").fill("router")
        page.locator("#piece mark").first.wait_for()
        self.fits(page, "context-find")
        page.locator("[data-phase=reply]").click()
        self.assertEqual(page.locator("#piece-picker").input_value(), "0")
        self.assertEqual(page.locator("#matches").inner_text(), "")
        self.assertTrue(page.locator("#text-filter").is_hidden())
        page.locator("#records-link").click()
        page.locator(".detail .context-entry").wait_for()
        self.assertIn(self.key, page.url)


if __name__ == "__main__":
    unittest.main()
