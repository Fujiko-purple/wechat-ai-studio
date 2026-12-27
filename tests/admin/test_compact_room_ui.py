"""Small synthetic conversation behind a fully intercepted browser fixture."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]
from fastapi.testclient import TestClient
from test_admin_app import _config, _seed_index, _seed_world
from wxbot_studio.admin.app import create_app


def sample_rows():
    sentences = [
        ("小禾", "周日还是从东门集合吗？"),
        ("溪舟", "早上风大，换到图书馆门口吧，那里有屋檐。"),
        ("小禾", "我带一只三脚架，还有人需要借镜头吗？"),
        ("青柠", "能帮我带下广角吗"),
        ("小禾", "没问题。"),
        ("青柠", "上次那个看日落的平台可以预约了吗？"),
        ("示例助手", "上次说的是南边观景台，周末要提前两天预约。"),
        ("溪舟", "我整理了一份路线，大家先看看：" + "沿着河边走到第二座桥，右转过街是小公园。到了竹林入口可以休息一下。" * 7),
        ("青柠", "我们可以先拍桥，再去老街吃饭。"),
        ("小禾", "好主意！"),
        ("云杉", "最后定的是几点出发？"),
        ("溪舟", "八点半在图书馆门口，九点出发。"),
        ("示例助手", "记下了，周日上午八点半图书馆门口集合，九点出发。"),
        ("云杉", "收到，我带热水。"),
        ("青柠", "还有谁想一起拼车？"),
        ("溪舟", "我这边还空两个位置。"),
        ("小禾", "算上我一个"),
        ("云杉", "那我就坐公交过去，沿路看看早市。"),
        ("小禾", "这是我们上周设计的社团图标。"),
        ("青柠", "周日见！"),
    ]
    return [dict(ref=f"m{i}", actor=str(ord(name[0])), sender=name, tag="self" if name=="示例助手" else "nickname",
                 text=text, at=1700000000000 + i * 45000, start=0, end=len(text), size=len(text),
                 discussion="example") for i, (name, text) in enumerate(sentences)]


class CompactRooms(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        _seed_world(root / "world.db")
        _seed_index(root / "index.db", synced_seq=0)
        cfg = _config(root)
        cfg.raw["archive_sync"] = dict(enabled=True, kind="archive")
        self.client = TestClient(create_app(cfg, offline_govern=True), base_url="http://127.0.0.1:8889")
        self.addCleanup(self.client.close)

    def test_room_controls(self):
        html = self.client.get("/rooms").text
        for key in ("ro-scope", "scope", "archive-sync", "ro-govern", "ro-filter", "ro-older", "ro-latest"):
            self.assertEqual(html.count('id="' + key + '"'), 1)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_message_rows(self):
        from playwright.sync_api import sync_playwright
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
        errors, requests, deferred = [], [], []
        pause = ""
        rows = sample_rows()
        rows[-2]["image_url"] = "/api/media/2/asset_demo/image"
        rows[2]["image_url"] = "/api/media/2/unavailable/image"
        rows[6]["image_url"] = "/api/media/3/wrong_account/image"
        rows[9]["image_url"] = "https://img.invalid/unsafe"
        people = {r["actor"]:dict(actor=r["actor"], name=r["sender"], count=10, aliases=[],
                  tag=r["tag"], last=r["at"]) for r in rows}
        stored = [dict(room=i, account=2, name=name, owner="示例助手")
                  for i,name in enumerate(["周末摄影社", "读书小组"], 3)]

        def serve(route):
            req = route.request
            url = urlsplit(req.url)
            path = url.path
            if url.netloc == "studio.invalid":
                if path == "/govern":
                    return route.fulfill(content_type="text/html", body="<p>Next page</p>")
                if path == pause:
                    deferred.append(route)
                    return
                if path == "/api/media/2/asset_demo/image":
                    return route.fulfill(body=self.client.get("/static/favicon.svg").content,
                                         content_type="image/svg+xml")
                if path == "/api/media/2/unavailable/image":
                    return route.fulfill(status=404)
                if req.method == "GET" and (path == "/rooms" or path.startswith("/static/")):
                    r = self.client.get(path)
                    return route.fulfill(body=r.content, content_type=r.headers["content-type"])
                if req.method == "POST" and req.headers.get("x-csrf-token"):
                    if path == "/api/archive-sync/status":
                        return route.fulfill(json=dict(kind="archive", login="unknown", client="stopped",
                            groups=[], group_count=0))
                    if path == "/api/rooms/open":
                        return route.fulfill(json=dict(groups=stored))
                    if path == "/api/rooms/members":
                        return route.fulfill(json=dict(rows=list(people.values())))
                    if path == "/api/rooms/member":
                        actor = req.post_data_json["actor"]
                        return route.fulfill(json=dict(info=people[actor], messages=[
                            row for row in rows if row["actor"] == actor
                        ]))
                    if path == "/api/rooms/messages":
                        data = req.post_data_json
                        requests.append(data)
                        return route.fulfill(json=dict(rows=rows, older=True, newer=False, latest=rows[-1]["at"]))
            errors.append(path)
            route.abort()

        context.route("**/*", serve)
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(10000)
        page.goto("https://studio.invalid/rooms")
        page.locator(".ro-message").last.wait_for()
        page.locator(".ro-thumb.missing").wait_for()
        self.assertEqual(page.locator(".ro-thumb").count(), 2)
        self.assertEqual(page.locator(".ro-message").nth(2).inner_text(), rows[2]["text"])
        self.assertEqual(page.locator(".ro-message").all_text_contents(), [r["text"] for r in rows])
        self.assertEqual(page.locator(".ro-line.own").count(), 2)
        self.assertTrue(page.locator("#ro-scroll").evaluate("s=>s.scrollHeight-s.scrollTop-s.clientHeight<2"))
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        self.assertTrue(page.locator("#ro-scroll").evaluate("s=>s.scrollWidth<=s.clientWidth"))
        self.assertGreater(page.locator("#ro-scroll").bounding_box()["height"], 540)
        if width > 1000:
            self.assertLess(page.locator(".ro-line").last.bounding_box()["height"], 60)
            self.assertGreater(page.locator(".ro-content").last.bounding_box()["width"], width/2)
        self.assertTrue(page.locator("#ro-who").is_hidden())
        pause = "/api/rooms/messages"
        page.locator("#ro-older").click()
        page.locator('#ro-list[aria-busy="true"]').wait_for()
        self.assertEqual(page.locator(".ro-line").count(), len(rows))
        deferred.pop().fulfill(status=503, json={"error":"临时中断"})
        self.assertEqual(page.locator(".ro-line").count(), len(rows))
        pause = ""
        page.locator("#room-note button").click()
        page.locator("#ro-list:not([aria-busy])").wait_for()
        self.assertEqual(requests[-1]["direction"], "older")
        page.locator("#ro-scroll").evaluate("s=>s.scrollTop=55")
        page.locator("#ro-govern").click()
        page.go_back()
        page.locator(".ro-message").last.wait_for()
        self.assertEqual(requests[-1]["direction"], "older")
        self.assertEqual(page.locator("#ro-scroll").evaluate("s=>s.scrollTop"), 55)
        page.locator(".ro-thumb img").click()
        page.locator(".ro-image img").wait_for()
        self.assertEqual(page.locator(".ro-detail").inner_text(), rows[-2]["text"])
        page.locator("#ro-dialog [data-close]").click()
        fold = page.locator(".ro-fold:visible").first
        fold.click()
        self.assertEqual(fold.inner_text(), "收起")
        fold.click()
        page.locator(".ro-message").last.click()
        self.assertIn("周日见", page.locator(".ro-detail").inner_text())
        page.locator("#ro-near").click()
        page.locator(".ro-line.focused").wait_for()
        self.assertEqual(requests[-1]["direction"], "around")
        page.locator("#ro-back").click()
        page.locator("#ro-more").click()
        page.locator("#ro-day").fill("2023-11-15")
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
        page.locator("#ro-filter [type=submit]").click()
        page.locator("#ro-filter.filtered").wait_for()
        self.assertTrue(page.locator("#ro-who").is_hidden())
        pause = "/api/rooms/members"
        page.locator("#ro-reload").click()
        self.assertEqual(page.locator(".ro-line").count(), len(rows))
        deferred.pop().fulfill(json=dict(rows=list(people.values())))
        page.locator("#ro-older:enabled").wait_for()
        pause = "/api/rooms/messages"
        with page.expect_request("**/api/rooms/messages"):
            page.locator("#ro-scope").select_option("1")
        self.assertEqual(page.locator(".ro-line").count(), 0)
        # New messages should be readable before a slow all-speaker query completes.
        pause = "/api/rooms/members"
        with page.expect_request("**/api/rooms/members"):
            deferred.pop().fulfill(json=dict(rows=rows, older=True, newer=False, latest=rows[-1]["at"]))
        self.assertEqual(page.locator(".ro-line").count(), len(rows))
        self.assertTrue(page.locator("#ro-who").is_disabled())
        pause = ""
        deferred.pop().fulfill(json=dict(rows=list(people.values())))
        page.wait_for_function("!document.querySelector('#ro-who').disabled")
        page.wait_for_function("document.querySelector('#room-title').textContent==='读书小组'")
        self.assertEqual(page.locator("#scope").input_value(), "1")
        self.assertEqual(page.locator("#ro-govern").get_attribute("href"), "/govern?account=2&room=4")
        page.locator(".ro-by").last.click()
        page.locator("#person-lines").wait_for()
        self.assertIn("青柠", page.locator(".ro-person-heading").inner_text())
        page.locator("#person-lines").click()
        page.locator(".ro-message").last.wait_for()
        self.assertEqual(requests[-1]["actor"], rows[-1]["actor"])
        page.locator("#ro-latest").click()
        page.locator(".ro-message").last.wait_for()
        self.assertFalse(requests[-1].get("actor"))
        page.locator("#ro-text").fill("private-phrase")
        page.locator("#ro-filter [type=submit]").click()
        page.locator(".ro-message").last.wait_for()
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertNotIn("private-phrase",page.evaluate("JSON.stringify(history.state)"))
        self.assertNotIn("private-phrase",page.evaluate("JSON.stringify(localStorage)"))
        self.assertNotIn("private-phrase",page.evaluate("JSON.stringify(sessionStorage)"))
        self.assertFalse(errors)


if __name__ == "__main__":
    unittest.main()
