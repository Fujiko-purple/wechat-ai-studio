"""Synthetic review and provenance UI workflows. No network or live credentials."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_inbox
import test_lineage

SITE = "https://studio.invalid"


class ReviewLineageUI(unittest.TestCase):
    def test_record_title_lookup_is_opt_in_only_for_admin_lineage(self):
        tmp, _, ids, client = test_inbox._fixture(with_proposals=False)
        self.addCleanup(client.close)
        db = test_inbox.db.connect(tmp / "world.db")
        self.addCleanup(db.close)
        now = test_inbox.NOW
        account, room = ids["account_scope"], ids["group_scope"]
        db.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)"
                   " VALUES(?,?,'active',1,?)", (account, room, now))
        db.execute("INSERT INTO field_templates(template_id,account_scope_id,group_scope_id,head_version,"
                   "created_at,updated_at) VALUES(1,?,?,1,?,?)", (account, room, now, now))
        db.execute("INSERT INTO field_template_versions(template_id,version,definition_json,status,action,"
                   "actor,created_at) VALUES(1,1,'{}','active','publish','test',?)", (now,))
        oid = test_inbox._add_object(db, "record", room)
        archived = test_inbox._add_object(db, "record", room)
        for key, title in ((oid, "轮值安排"), (archived, "旧轮值安排")):
            db.execute("INSERT INTO records(object_id,scope_id,template_id,template_version,title,summary)"
                       " VALUES(?,?,1,1,?,'不应返回记录正文')", (key, room, title))
        db.execute("UPDATE objects SET status='archived' WHERE id=?", (archived,))
        payload = {"query": "轮值", "source": "lineage"}
        scoped = dict(payload, account=account, room=room)
        self.assertEqual(client.post("/api/directory", json=payload).status_code, 403)
        self.assertEqual(test_inbox._post(client, "/api/directory", json_body=scoped).status_code, 400)
        plain = test_inbox._post(client, "/api/directory", json_body={"query": "轮值"})
        self.assertEqual(plain.json()["items"], [])
        group = test_inbox._post(client, "/api/studio/lookup", json_body=scoped)
        self.assertEqual(group.json()["items"], [])
        admin = test_inbox._post(client, "/api/directory", json_body=payload)
        self.assertEqual(admin.json()["items"], [{"name": "轮值安排", "id": oid, "work": None, "kind": "通用记录"}])
        self.assertIn("no-store", admin.headers["cache-control"])
        self.assertIn("轮值安排", client.get("/lineage/" + str(oid)).text)
        self.assertIn("旧轮值安排", client.get("/lineage").text)

    def test_samples_are_only_explicit_scalar_changes(self):
        compare = test_lineage.data_lineage._snapshot_changes
        self.assertEqual(compare('{"fields":{"title":"A","wxid":"x"}}', '{"fields":{"title":"B","wxid":"y"}}'),
                         [{"label": "标题", "before": "A", "after": "B"}])
        for value in ("not JSON", "", "{}", "[]", '{"title":"A"}', '{"title":{"a":1}}'):
            self.assertFalse(compare(value, '{"title":"A"}'))

    def test_detail_preserves_evidence_and_full_snapshot(self):
        _, _, ids, client = test_lineage._fixture()
        self.addCleanup(client.close)
        body = client.get("/lineage/" + str(ids["entity_id"])).text
        self.assertIn("<b>摘要</b><del>旧</del><ins>新</ins>", body)
        self.assertIn("before_json", body)
        self.assertIn("after_json", body)
        self.assertIn("消息标识", body)
        self.assertIn("120 字", body)

    def test_compare_never_injects_markup(self):
        tmp, _, ids, client = test_lineage._fixture()
        self.addCleanup(client.close)
        conn = sqlite3.connect(tmp / "world.db")
        self.addCleanup(conn.close)
        with conn:
            conn.execute("UPDATE audit_logs SET after_json=? WHERE action='update_object'",
                         ('{"summary":"<img src=bad>"}',))
        body = client.get("/lineage/" + str(ids["entity_id"])).text
        self.assertIn("<ins>&lt;img src=bad&gt;</ins>", body)
        self.assertNotIn("<img src=bad>", body)

    def serve(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        target = path + ("?" + url.query if url.query else "")
        if url.netloc != "studio.invalid":
            self.errors.append("external request")
            return route.abort()
        if request.method == "GET" and path.startswith(("/inbox", "/lineage", "/static/")):
            response = self.client.get(target)
        elif request.method == "POST" and path in self.posts:
            self.actions.append((path, request.post_data_json))
            response = self.client.post(path, json=request.post_data_json, headers={
                "origin": test_inbox.BASE, "x-csrf-token": request.headers["x-csrf-token"],
                "accept": "application/json"
            })
        else:
            self.errors.append(target)
            return route.abort()
        if response.status_code != 200:
            self.errors.append((target, response.status_code))
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers["content-type"])

    def check_width(self, page):
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_review_and_lookup(self):
        from playwright.sync_api import sync_playwright
        self.errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
            try:
                for width in (1440, 390, 320):
                    with self.subTest(width=width):
                        page = browser.new_page(viewport={"width": width, "height": 900}, service_workers="block")
                        page.set_default_timeout(5000)
                        page.route("**/*", self.serve)
                        page.on("pageerror", lambda err: self.errors.append(str(err)))
                        if width == 1440:
                            self.side_by_side(page)
                        self.review(page)
                        self.lookup(page)
                        if width == 320:
                            self.large_ids(page)
                        page.close()
            finally:
                browser.close()
        self.assertFalse(self.errors)

    def side_by_side(self, page):
        tmp, _, ids, self.client = test_inbox._fixture()
        self.addCleanup(self.client.close)
        creation, change = str(ids["p_create"]), str(ids["p_update"])
        db = test_inbox.db.connect(tmp / "world.db")
        try:
            now = test_inbox.NOW
            # The same visible name in two groups must not hide different write targets.
            other = db.execute(
                "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','second-demo',?)",
                (now,),
            ).lastrowid
            db.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (other, "second-demo", test_inbox.GROUP_NAME, now, now))
            db.execute("UPDATE proposals SET payload_json=json_set(payload_json, '$.scope_id',?) WHERE id=?",
                       (other, creation))
        finally:
            db.close()
        self.actions, self.posts = [], set()
        page.goto(SITE + "/inbox")
        reader = page.locator("#inbox-reader")
        reader.locator('.review-document[data-proposal="' + str(ids["p_stale"]) + '"]').wait_for()
        self.assertEqual(reader.locator("#inbox-approve").count(), 0)
        page.locator("#proposal-" + str(ids["p_stale2"])).click()
        self.assertTrue(reader.locator("#inbox-approve").is_disabled())
        page.locator("#proposal-" + creation).click()
        reader.locator('#inbox-approve[data-proposal="' + creation + '"]').wait_for()
        self.assertIn("#" + str(other), reader.locator(".review-bar").inner_text())
        self.assertEqual(reader.locator("#review-evidence .review-quote:visible").count(), 2)
        page.locator("#proposal-" + change).click()
        reader.locator('#inbox-approve[data-proposal="' + change + '"]').wait_for()
        self.assertIn("#" + str(ids["group_scope"]), reader.locator(".review-bar").inner_text())
        self.assertIn("《测试长篇》", reader.locator("#review-title").inner_text())
        self.assertGreater(reader.locator(".review-change mark").count(), 0)
        for pid in (creation, change):
            page.locator('input[name="proposal"][value="' + pid + '"]').check()
        page.locator("#inbox-approve-selected").click()
        targets = page.locator("#review-items").inner_text()
        for scope in (ids["group_scope"], other):
            self.assertIn("范围 #" + str(scope), targets)
        page.locator("#review-cancel").click()
        page.locator("#inbox-filter").fill("不匹配任何建议")
        self.assertEqual(reader.locator("#inbox-approve").count(), 0)
        self.assertTrue(page.locator("#inbox-approve-selected").is_disabled())
        page.locator("#inbox-filter").fill("#" + creation)
        reader.locator('#inbox-approve[data-proposal="' + creation + '"]').click()
        self.assertIn("范围 #" + str(other), page.locator("#review-items").inner_text())
        page.locator("#review-cancel").click()
        self.assertFalse(self.actions)

    def review(self, page):
        _, _, ids, self.client = test_inbox._fixture()
        self.addCleanup(self.client.close)
        creation = str(ids["p_create"])
        change = str(ids["p_update"])
        stale = str(ids["p_stale2"])
        self.posts = {"/inbox/" + change + "/approve"}
        self.actions = []
        page.goto(SITE + "/inbox")
        self.check_width(page)
        page.locator("#inbox-select-all").check()
        page.locator("#inbox-filter").fill("新提案的书")
        self.assertEqual(page.locator(".review-queue tbody tr:visible").count(), 1)
        self.assertEqual(page.locator('input[name="proposal"]:checked').count(), 1)
        page.locator("#inbox-select-all").uncheck()
        page.locator("#inbox-select-all").check()
        page.locator("#inbox-approve-selected").click()
        self.assertEqual(page.locator("#review-items li").count(), 1)
        self.assertIn("#" + creation, page.locator("#review-items").inner_text())
        page.locator("#review-cancel").click()
        page.locator("#inbox-filter").fill("#" + stale)
        page.locator("#inbox-filter").press("Enter")
        page.locator("#inbox-approve").wait_for()
        self.assertTrue(page.locator("#inbox-approve").is_disabled())
        page.locator("#review-back").click()
        page.wait_for_url("**/inbox?page=1#proposal-" + stale)
        page.locator('.review-tabs [href="/inbox?view=pending"]').click()
        page.locator("#proposal-" + change).click()
        page.locator("#review-evidence").wait_for()
        self.check_width(page)
        self.assertTrue(page.locator(".review-change mark").count())
        page.locator('a[href="#review-evidence"]').click()
        page.locator("#review-evidence .review-raw summary").first.click()
        self.assertTrue(page.locator("#review-evidence .review-ref").first.is_visible())
        page.locator("#inbox-reject").click()
        page.locator("#review-cancel").click()
        self.assertFalse(self.actions)
        page.locator("#inbox-approve").click()
        page.locator("#review-note").fill("已核对")
        page.locator("#review-submit").click()
        page.locator(".review-feedback").first.wait_for()
        self.assertIn("view=pending", page.url)
        self.assertEqual(self.actions, [("/inbox/" + change + "/approve", {"note": "已核对"})])

    def large_ids(self, page):
        """Single routes keep decimal text. A mixed batch must never round to the adjacent id."""
        tmp, _, ids, self.client = test_inbox._fixture()
        self.addCleanup(self.client.close)
        path = tmp / "world.db"
        adjacent, chosen = 2**53, 2**53 + 1
        db = test_inbox.db.connect(path)
        try:
            for pid in (adjacent, chosen):
                db.execute(
                    "INSERT INTO proposals(id,run_id,action_type,target_object_id,base_version,"
                    "idempotency_key,payload_json,diff_json,rationale,created_at)"
                    " SELECT ?,run_id,action_type,target_object_id,base_version,?,payload_json,"
                    "diff_json,rationale,created_at FROM proposals WHERE id=?",
                    (pid, f"synthetic-review-{pid}", ids["p_update"]),
                )
                db.execute(
                    "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order)"
                    " SELECT ?,msg_uid,evidence_role,excerpt,source_order FROM proposal_evidence"
                    " WHERE proposal_id=?", (pid, ids["p_update"]),
                )
        finally:
            db.close()
        self.actions = []
        self.posts = {f"/inbox/{chosen}/approve"}
        page.goto(SITE + "/inbox")
        high = page.locator(f'input[name="proposal"][value="{chosen}"]')
        high.check()
        page.locator(f'input[name="proposal"][value="{ids["p_create"]}"]').check()
        page.locator("#inbox-approve-selected").click()
        self.assertTrue(page.locator("#review-submit").is_disabled())
        self.assertIn("整批未提交", page.locator("#review-impact").inner_text())
        page.locator("#review-cancel").click()
        high.uncheck()
        page.locator("#inbox-approve-selected").click()
        self.assertTrue(page.locator("#review-submit").is_enabled())
        page.locator("#review-cancel").click()
        self.assertEqual(self.actions, [])

        page.locator("#inbox-filter").fill("#" + str(chosen))
        page.locator("#inbox-filter").press("Enter")
        page.locator("#inbox-approve").click()
        self.assertIn("#" + str(chosen), page.locator("#review-items").inner_text())
        page.locator("#review-submit").click()
        page.locator(".review-feedback").first.wait_for()
        self.assertEqual(self.actions, [(f"/inbox/{chosen}/approve", {"note": ""})])
        self.assertEqual(test_inbox._proposal_row(path, chosen)["review_status"], "approved")
        self.assertEqual(test_inbox._proposal_row(path, adjacent)["review_status"], "pending")
        self.assertIn("reviewed=" + str(chosen), page.url)

    def lookup(self, page):
        tmp, _, ids, self.client = test_lineage._fixture()
        self.addCleanup(self.client.close)
        oid = str(ids["entity_id"])
        archived = str(ids["meme_id"])
        conn = sqlite3.connect(tmp / "world.db")
        self.addCleanup(conn.close)
        with conn:
            conn.execute("UPDATE objects SET version=3 WHERE id=?", (oid,))
            conn.execute("UPDATE objects SET status='archived' WHERE id=?", (archived,))
            conn.execute("UPDATE audit_logs SET before_json=?, after_json=? WHERE action='update_object'",
                         ('{"summary":"下次小组赛再看表现。"}', '{"summary":"小组赛已获胜，下一轮关注淘汰赛。"}'))
        self.posts = {"/api/directory"}
        self.actions = []
        page.goto(SITE + "/lineage")
        self.check_width(page)
        page.locator('#knowledge [href="/lineage?evidence=with#knowledge"]').click()
        page.wait_for_url("**/lineage?evidence=with#knowledge")
        field = page.locator("#lineage-query")
        field.fill("狼队")
        page.locator("#lineage-options a").first.wait_for()
        self.assertEqual(self.actions, [("/api/directory", {"query": "狼队", "source": "lineage"})])
        self.assertNotIn("狼队", page.url)
        self.assertNotIn("query=", page.url)
        field.press("Escape")
        self.assertTrue(page.locator("#lineage-results").is_hidden())
        field.fill("重庆狼队")
        page.locator("#lineage-options a").first.wait_for()
        field.press("Enter")
        page.locator("#sources").wait_for()
        self.assertIn("/lineage/" + oid, page.url)
        self.check_width(page)
        page.locator("#history details:not(.lineage-ids) summary").first.click()
        self.assertTrue(page.locator("#history pre").first.is_visible())
        page.locator("#sources .lineage-ids summary").click()
        self.assertIn("h1:lineage01", page.locator("#sources").inner_text())
        page.locator(".lineage .back-link").click()
        page.wait_for_url("**/lineage?page=1&evidence=with#knowledge")
        field.fill("#" + archived)
        field.press("Enter")
        page.locator("#sources").wait_for()
        self.assertIn("已归档", page.locator(".inspect-object").inner_text())
        self.assertIn("没有来源消息", page.locator("#sources").inner_text())
        self.assertEqual(len(self.actions), 2)


if __name__ == "__main__":
    unittest.main()
