"""Knowledge relation management uses scoped, synthetic stores and a separate approval step."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / d) for d in ("src", "tools/eval")]

from fastapi.testclient import TestClient
from governance import sample
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app
from wxbot_studio.ontology import approval, repo
from wxbot_studio.storage.schema_world import utc_now_iso


class Relations(unittest.TestCase):
    def setUp(self):
        cfg, self.world = self.enterContext(sample())
        w = self.world
        now = utc_now_iso()
        w.execute("UPDATE accounts SET display_name='小鲸'")
        w.execute("UPDATE groups SET name='海风创作社' WHERE scope_id=3")
        w.execute("UPDATE messages SET sender_name='陈墨',content='蓝灯这个暗号来自《雾港来信》，每周四读书会集合就用它。' WHERE msg_uid='m1'")
        w.execute("UPDATE messages SET sender_name='小鲸' WHERE msg_uid='bot'")
        self.member = repo.create_object(w, "member", 1, dict(display_name="许然", profile_summary="隐藏的成员资料"))
        self.work = repo.create_object(w, "work", 3, dict(
            title="雾港来信", work_type="悬疑小说", overview="第一章，雾港的灯塔首次亮相。守塔人收到一封旧信。", author_object_id=self.member))
        self.chapter = repo.create_object(w, "chapter", 3, dict(
            title="灯塔", work_object_id=self.work, order_no=2, content="守塔人每日入夜之前点起蓝灯。"))
        self.entity = repo.create_object(w, "entity", 3, dict(
            canonical_name="灯塔", entity_type="地点", domain="雾港来信", summary="灯塔在《雾港来信》第一章首次出现。"))
        self.term = repo.create_object(w, "meme", 3, dict(term="蓝灯", meaning="每周四读书会集合的信号。"))
        self.hidden = repo.create_object(w, "entity", 4, dict(canonical_name="外群地点", entity_type="地点"))
        self.link(self.entity, self.work, "appears_in", "第一章出现的地点。")
        self.link(self.work, self.hidden, "mentions", "隐藏的外群关系")
        for uid in ("m1", "bot", "foreign"):
            w.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)", (self.term, uid, now))
        policy = AdminSecurityPolicy.from_config(cfg)
        self.origin = "http://127.0.0.1:" + str(policy.port)
        self.client = TestClient(create_app(cfg, offline_govern=True, policy=policy), base_url=self.origin)
        self.addCleanup(self.client.close)
        self.client.get("/views")
        self.headers = {"origin": self.origin, "x-csrf-token": self.client.cookies.get(policy.csrf_cookie)}
        self.change = dict(mode="add", src_object_id=self.term, src_version=1, dst_object_id=self.work,
                           dst_version=1, relation="mentions", predicate="提及", rationale="示例理由",
                           quotes=[dict(object_id=self.term, field="term", quote="蓝灯"),
                                   dict(object_id=self.work, field="title", quote="雾港来信")])

    def link(self, src, dst, relation, note):
        return self.world.execute("INSERT INTO links(src_object_id,dst_object_id,relation,note,created_at) "
                                  "VALUES(?,?,?,?,?)", (src, dst, relation, note, utc_now_iso())).lastrowid

    def api(self, action, **body):
        return self.client.post("/api/relations/" + action, json={"account":2, "room":3, **body}, headers=self.headers)

    def query(self, action, **body):
        response = self.api(action, **body)
        self.assertEqual(response.status_code, 200, response.text[:200])
        return response.json()

    def test_read_structure_and_visible_edges_only(self):
        data = self.query("read", id=self.work)
        self.assertEqual(data["total"], 3)
        self.assertNotIn("隐藏", str(data))
        self.assertNotIn("外群", str(data))
        chapter, = [e for e in data["items"] if e["structure"]=="chapter"]
        self.assertFalse(chapter["editable"])
        self.assertEqual(chapter["source"]["id"], self.chapter)
        author, = [e for e in data["items"] if e["structure"]=="author"]
        self.assertFalse(author["editable"])
        self.assertEqual(author["target"]["id"], self.member)
        explicit, = [e for e in data["items"] if not e["structure"]]
        self.assertTrue(explicit["editable"])
        self.assertEqual(explicit["source"]["id"], self.entity)
        self.assertEqual(self.api("read", id=self.hidden).status_code, 404)
        self.assertEqual(self.api("read", id=self.term, room=4).status_code, 403)
        self.assertEqual(self.api("search", id=self.member).status_code, 403)
        self.assertEqual(self.api("approve", id=self.term).status_code, 403)

    def test_search_and_untruncated_pagination(self):
        found = self.query("search", id=self.term, query="灯塔")
        self.assertEqual({item["id"] for item in found["items"]}, {self.chapter, self.entity})
        self.assertEqual(self.query("search", id=self.term, query="#"+str(self.entity))["total"], 1)
        for n in range(12):
            item = repo.create_object(self.world, "entity", 3, dict(canonical_name=f"测试地点{n}", entity_type="场所"))
            self.link(self.work, item, "mentions", "")
        first = self.query("read", id=self.work)
        second = self.query("read", id=self.work, page=2)
        self.assertEqual(first["pages"], 2)
        self.assertEqual(first["total"], len(first["items"])+len(second["items"]))
        self.assertEqual(self.query("search", id=self.work, page=2, kind="entity")["total"], 13)

    def test_confirmed_submission_and_separate_approval(self):
        count = lambda: self.world.execute("SELECT count(*) FROM links").fetchone()[0]
        before = count()
        pre = self.query("preview", change=self.change)
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())
        self.assertEqual(self.api("submit", change=self.change, token=pre["token"]).status_code, 400)
        self.assertEqual(self.api("submit", change=dict(self.change, predicate="改编自"), confirm=True,
                                  token=pre["token"]).status_code, 409)
        submitted = self.query("submit", change=self.change, token=pre["token"], confirm=True)
        self.assertEqual(count(), before)
        pid = submitted["proposal_id"]
        self.assertEqual(self.world.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
                         "pending")
        result = approval.approve(self.world, pid, allowed_scope_ids={2, 3})
        self.assertTrue(result.ok, result)
        self.assertEqual(count(), before+1)
        edge, = self.query("read", id=self.term)["items"]
        self.assertEqual(edge["approval"]["quotes"], ["蓝灯", "雾港来信"])
        self.assertEqual(edge["source"]["version"], 2)
        self.assertEqual(self.api("submit", change=self.change, token=pre["token"], confirm=True).status_code, 409)
        edit = dict(self.change, mode="edit", link_id=edge["id"], src_version=2, dst_version=2, predicate="引自")
        self.assertEqual(self.query("preview", change=edit)["before"]["predicate"], "提及")
        remove = dict(edit, mode="remove")
        for name in ("relation", "predicate"):
            del remove[name]
        self.assertIsNone(self.query("preview", change=remove)["after"])

    def test_evidence_and_revocation(self):
        items = self.query("sources", id=self.term)["items"]
        self.assertEqual(len(items), 2)
        self.assertNotIn("外群", str(items))
        self.assertNotIn("wxid_bot", str(items))
        self.assertNotIn("msg_uid", str(items))
        ref, = [m["ref"] for m in items if m.get("ref")]
        change = dict(self.change, quotes=[], message_refs=[ref])
        pre = self.query("preview", change=change)
        self.assertEqual(pre["evidence_count"], 1)
        self.assertEqual(self.api("preview", change=dict(change, evidence_msg_uids=["foreign"])).status_code, 400)
        self.world.execute("UPDATE messages SET content='已修改' WHERE msg_uid='m1'")
        self.assertEqual(self.api("submit", change=change, confirm=True, token=pre["token"]).status_code, 409)
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        self.assertEqual(self.api("preview", change=self.change).status_code, 403)
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())


    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_real_library_entry_to_explicit_review(self):
        from playwright.sync_api import sync_playwright

        errors = []
        self.world.execute("UPDATE entities SET summary=? WHERE object_id=?",
                           ("地点记录\r\n灯塔在《雾港来信》\r\n第一章首次出现。", self.entity))

        def serve(route):
            req, url = route.request, urlsplit(route.request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("unexpected network request")
                return route.abort()
            if req.method == "GET" and (path == "/views" or path.startswith("/static/")):
                res = self.client.get(path)
            elif req.method == "POST" and path in {
                "/api/govern/options", "/api/views/catalog", "/api/views/library", "/api/views/revision",
                "/api/views/classification_catalog", "/api/studio/groups", "/api/relations/read",
                "/api/relations/sources", "/api/relations/search", "/api/relations/preview", "/api/relations/submit",
            }:
                res = self.client.post(path, json=req.post_data_json, headers={
                    "origin": self.origin, "x-csrf-token": req.headers["x-csrf-token"]
                })
            else:
                errors.append(path)
                return route.abort()
            if res.status_code != 200:
                errors.append((path, res.status_code))
            route.fulfill(status=res.status_code, body=res.content, content_type=res.headers["content-type"])

        browser = self.enterContext(sync_playwright()).chromium.launch(
            headless=True, args=["--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        self.addCleanup(browser.close)
        p = browser.new_page(viewport={"width": 1440, "height": 900}, service_workers="block")
        p.route("**/*", serve)
        p.on("pageerror", lambda error: errors.append(str(error)))
        p.set_default_timeout(4000)
        p.goto("https://studio.invalid/views?account=2&room=3")
        p.locator(f'#lib-list th button[data-oid="{self.work}"]').click()
        p.locator("#lib-relations").click()
        sheet = p.locator("#kr-sheet")
        sheet.locator('[data-kr="add"]').wait_for()
        self.assertEqual(sheet.locator('[data-kr="edit"]').count(), 1)
        self.assertIn("章节归属 · 只读", sheet.inner_text())
        sheet.locator('[data-kr="peer"]').first.click()
        sheet.locator(".kr-head h3", has_text="灯塔").wait_for()
        sheet.locator("header [data-kr=back]").click()
        sheet.locator(".kr-head h3", has_text="雾港来信").wait_for()
        sheet.locator('[data-kr="edit"]').click()
        sheet.locator("#kr-quote-0").fill("灯塔在《雾港来信》\n第一章首次出现。")
        sheet.locator("#kr-predicate").fill("首次出现于")
        sheet.locator("#kr-note").fill("第一章，守塔人在灯塔收到旧信。")
        sheet.locator("#kr-reason").fill("地点条目和作品简介都写明灯塔在第一章首次亮相，补上首次出现的顺序。")
        sheet.locator('[data-kr="preview"]').click()
        sheet.locator('[data-kr="submit"]').wait_for()
        self.assertIn("首次出现于", sheet.inner_text())
        sheet.locator("#kr-actions [data-kr=back]").click()
        self.assertEqual(sheet.locator("#kr-predicate").input_value(), "首次出现于")
        sheet.locator("#kr-actions [data-kr=back]").click()
        sheet.locator('[data-kr="add"]').click()
        sheet.locator("#kr-search input").fill("蓝灯")
        sheet.locator("#kr-search input").press("Enter")
        sheet.locator('.kr-match', has_text="蓝灯").last.click()
        sheet.locator('[data-kr="swap"]').click()
        sheet.locator("#kr-predicate").fill("取材自")
        sheet.locator("#kr-basis").select_option("messages")
        sheet.locator('[data-source]:enabled').first.check()
        sheet.locator("#kr-reason").fill("陈墨提到，读书会的蓝灯暗号取自《雾港来信》。")
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())
        p.set_viewport_size({"width": 360, "height": 760})
        self.assertTrue(sheet.evaluate("el=>el.scrollWidth<=el.clientWidth+1"))
        sheet.locator('[data-kr="preview"]').click()
        sheet.locator('[data-kr="submit"]').wait_for()
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())
        sheet.locator('[data-kr="submit"]').click()
        sheet.locator("a[href^='/inbox/']").wait_for()
        self.assertEqual(self.world.execute("SELECT review_status FROM proposals").fetchone()[0], "pending")
        self.assertEqual(self.world.execute("SELECT count(*) FROM links").fetchone()[0], 2)
        # A second change affecting the same work must flag the outstanding proposal before submission.
        p.goto("https://studio.invalid/views?account=2&room=3")
        p.locator(f'#lib-list th button[data-oid="{self.work}"]').click()
        p.locator("#lib-relations").click()
        sheet.locator('[data-kr="edit"]').click()
        sheet.locator("#kr-predicate").fill("首次出现于")
        sheet.locator("#kr-reason").fill("作品简介与地点条目都记录了这一地点首次出现的章节。")
        sheet.locator('[data-kr="preview"]').click()
        sheet.locator("#kr-impact").wait_for()
        self.assertIn("1 份关系提案将过期", sheet.locator("#kr-impact").inner_text())
        self.assertIn("雾港来信", sheet.locator("#kr-impact").inner_text())
        self.assertTrue(sheet.evaluate("el=>el.scrollWidth<=el.clientWidth+1"))
        self.assertEqual(self.world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 1)
        self.assertFalse(errors)

if __name__ == "__main__":
    unittest.main()
