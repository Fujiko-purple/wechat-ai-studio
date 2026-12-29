"""End-to-end knowledge browsing in an isolated synthetic world. No real HTTP destinations."""

from contextlib import ExitStack
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval")]
from fastapi.testclient import TestClient
from governance import sample
from wxbot_studio.admin.app import create_app
from wxbot_studio.curator import manual, task_workbench, view_store, views
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import Journal, binding
from wxbot_studio.ontology import approval, classification_registry as registry, repo


ORIGIN = "http://127.0.0.1:18895"
ADDRESS = "https://studio.invalid/views?account=2&room=3"
STAMP = "2026-12-08T10:20:00Z"
QUOTE = "旧码头会保留沿岸小路，日落后点灯。"


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class LibraryUI(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        stack = ExitStack()
        self.addCleanup(stack.close)
        cfg, w = stack.enter_context(sample())
        cfg.raw["admin"] = {"port": 18895}
        self.world = w
        self.cfg = cfg
        w.execute("UPDATE groups SET name=CASE WHEN scope_id=3 THEN '创作组' ELSE '设计组' END")
        w.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
                  " VALUES(2,4,'active',?)", (STAMP,))
        self.ids = [
            repo.create_object(w, "entity", group, dict(canonical_name=name, entity_type=kind, summary=summary))
            for group, name, kind, summary in [
                (3, "旧码头", "场景", "从山脚到码头有一条小路。"),
                (3, "补给船", "道具", "经过航标后驶向港口。"),
                (3, "旧城地图", "地图", "包含小路和水道的地图。"),
                (4, "设计组周报", "记录", "另一组的工作记录。"),
            ]
        ]
        dock, ship, _, _ = self.ids
        w.execute("INSERT INTO links(src_object_id,dst_object_id,relation,created_at)"
                  " VALUES(?,?,'mentions',?)", (ship, dock, STAMP))
        w.execute("UPDATE messages SET content=?,sender_name='小林' WHERE msg_uid='m1'", (QUOTE,))
        w.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at)"
                  " VALUES(?,'m1','evidence',?)", (dock, STAMP))
        self.log = Journal(cfg.path("paths.world_db"))
        self.bucket = binding(w, authorize(w, 2, 3))
        self.port = self.save("港口设定", self.ids[:2])
        self.map = self.save("关卡草图", self.ids[0:3:2])
        self.client = stack.enter_context(TestClient(create_app(cfg, offline_govern=True), base_url=ORIGIN))
        self.delayed, self.errors = [], []
        self.pause = None
        self.denied = False
        pw = stack.enter_context(sync_playwright())
        self.browser = pw.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"
        ])
        stack.callback(self.browser.close)

    def tearDown(self):
        self.assertFalse(self.errors)

    def save(self, name, ids, key=""):
        rule = views.normalize(dict(name=name, match=dict(include=ids), layout="list"))
        return view_store.save(self.log, self.bucket, key, int(bool(key)), rule)["key"]

    def serve(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if url.netloc != "studio.invalid":
            self.errors.append("blocked external address")
            return route.abort()
        if request.method == "GET" and (path in ("/views", "/govern", "/favicon.ico") or path.startswith("/static/")):
            response = self.client.get(path + ("?" + url.query if url.query else ""))
        elif request.method == "POST" and request.headers.get("x-csrf-token") and path in (
            "/api/govern/options", "/api/views/catalog", "/api/views/library", "/api/views/read",
            "/api/views/revision", "/api/views/preview", "/api/views/classification_catalog",
            "/api/records/catalog", "/api/views/save", "/api/govern/history", "/api/views/exploration",
            "/api/govern/preview", "/api/govern/catalog_coverage"
        ):
            response = self.client.post(path, json=request.post_data_json,
                                        headers={"origin": ORIGIN, "x-csrf-token": request.headers["x-csrf-token"]})
            if path == "/api/views/library" and self.pause and self.pause(request.post_data_json):
                self.pause = None
                self.delayed.append((route, response.content))
                return
        else:
            self.errors.append((request.method, path))
            return route.abort()
        if response.status_code != 200 and not (self.denied and response.status_code == 403):
            self.errors.append((path, response.status_code))
        return route.fulfill(body=response.content, content_type=response.headers["content-type"],
                             status=response.status_code)

    def page(self, width=1440, suffix=""):
        p = self.browser.new_page(viewport=dict(width=width, height=850), service_workers="block")
        p.route("**/*", self.serve)
        p.on("pageerror", lambda error: self.errors.append(str(error)))
        p.set_default_timeout(6000)
        p.goto(ADDRESS + suffix)
        return p

    def names(self, p, expected):
        p.wait_for_function("""count => {
             const list = document.querySelector('#lib-list');
             return list && !list.hasAttribute('aria-busy') && list.querySelectorAll('tbody th button').length===count;
        }""", arg=len(expected))
        self.assertCountEqual(p.locator("#lib-list tbody th button").all_text_contents(), expected)

    def release(self, p):
        self.assertEqual(len(self.delayed), 1)
        route, content = self.delayed.pop()
        with p.expect_response("**/api/views/library"):
            route.fulfill(body=content, content_type="application/json")
        p.evaluate("() => new Promise(resolve => requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())))")

    def test_detail_neighbors_source_and_back_desktop_and_mobile(self):
        dock, ship, _, _ = self.ids
        for width in (1440, 375):
            with self.subTest(width=width):
                p = self.page(width)
                self.names(p, ["旧码头", "补给船", "旧城地图"])
                row = p.locator("#lib-list tbody tr", has_text="旧码头")
                self.assertCountEqual(row.locator(".lib-tags button").all_text_contents(), ["港口设定", "关卡草图"])
                self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), width)
                self.assertNotIn(QUOTE, p.locator("#lib-panel").inner_text())
                self.assertNotIn("设计组周报", p.locator("#lib-panel").inner_text())
                row.locator('[data-to="library-sources"]').click()
                p.locator("#library-sources").wait_for()
                self.assertEqual(p.locator("#lib-name").text_content(), "旧码头")
                self.assertIn(QUOTE, p.locator("#lib-body blockquote").inner_text())
                self.assertTrue(p.locator("#lib-sheet").evaluate("el=>el.scrollWidth<=el.clientWidth+1"))
                self.assertEqual(p.locator("#lib-body [data-neighbor]").all_text_contents(), ["补给船"])
                self.assertIn("补给船 → 提及 → 旧码头", p.locator("#lib-body .lib-edge").inner_text())
                self.assertEqual(p.locator('#lib-footer a[href^="/wiki/"]').get_attribute("href"), f"/wiki/{dock}")
                url = urlsplit(p.locator('#lib-footer a[href^="/govern"]').get_attribute("href"))
                self.assertEqual(parse_qs(url.query), dict(account=["2"],room=["3"],object=[str(dock)]))
                p.locator(f'#lib-body [data-neighbor="{ship}"]').click()
                p.locator("#lib-body [data-previous]").wait_for()
                self.assertEqual(p.locator("#lib-name").text_content(), "补给船")
                self.assertNotIn(QUOTE, p.locator("#lib-body").text_content())
                p.locator("#lib-body [data-previous]").click()
                p.locator("#lib-body blockquote").wait_for()
                self.assertEqual(p.locator("#lib-name").text_content(), "旧码头")
                p.keyboard.press("Escape")
                p.locator("#lib-sheet").wait_for(state="hidden")
                self.assertFalse(p.locator("#lib-body").text_content())
                p.close()

    def test_intersection_narrows_current_group_and_can_be_cleared(self):
        p = self.page(375)
        self.names(p, ["旧码头", "补给船", "旧城地图"])
        p.locator("#lib-topics").select_option("view:" + self.port)
        self.names(p, ["旧码头", "补给船"])
        p.locator(".lib-overlap [data-intersection]", has_text="关卡草图").click()
        self.names(p, ["旧码头"])
        p.locator("[data-remove-intersection]").click()
        self.names(p, ["旧码头", "补给船"])
        self.assertEqual(p.locator("#lib-topics").input_value(), "view:" + self.port)
        self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), 375)

    def test_live_rule_update_and_view_editor_link(self):
        p = self.page()
        p.locator("#lib-topics").select_option("view:" + self.map)
        self.names(p, ["旧码头", "旧城地图"])
        self.save("游戏关卡", self.ids[2:3], self.map)
        with p.expect_response("**/api/views/library"):
            p.evaluate("window.dispatchEvent(new Event('focus'))")
        self.names(p, ["旧城地图"])
        self.assertIn("游戏关卡", p.locator("#lib-context").inner_text())
        self.assertNotIn("关卡草图", p.locator("#lib-panel").inner_text())
        p.locator("#lib-context [data-view-key]").click()
        p.locator("#v-settings").wait_for()
        self.assertEqual(parse_qs(urlsplit(p.url).query)["view"], [self.map])
        self.assertTrue(p.locator("#lib-panel").is_hidden())
        p.locator("#v-settings").click()
        p.locator("#v-definition").wait_for()
        self.assertEqual(p.locator("#v-definition [name=name]").input_value(), "游戏关卡")
        p.locator("#v-definition [name=name]").fill("未保存的标题")
        p.locator("#v-preview").click()
        p.locator("#v-save:enabled").wait_for()
        self.assertEqual(view_store.read(self.log, self.bucket, self.map)["definition"]["name"], "游戏关卡")

    def propose_coast(self, name="海岸场景", match=None):
        scope = authorize(self.world, 2, 3)
        definition = dict(name=name, definition="场景设定，不包含流程或制作排期",
                          positive_examples=["有哪些场景"], negative_examples=["本周排期"],
                          match=match or dict(categories=["场景"]))
        inputs = dict(account_scope_id=2, group_scope_id=3, definition=definition,
                      target_class_id=None, expected_head=0)
        preview = registry.publication_preview(self.world, scope, **inputs)
        return registry.submit_publish(
            self.world, scope, **inputs, preview_token=preview["preview_token"], actor_id="fixture",
            rationale="按用途区分场景和流程", review=dict(
                confirmed=True, positive_example="沿岸有哪些场景", negative_example="哪天测试"
            )
        )

    def test_compare_button_only_prepares_scoped_task_after_intersection(self):
        ids = []
        for name, match in [("海岸场景", None), ("地图线索", dict(any=["小路"]))]:
            pid = self.propose_coast(name, match)["proposal_id"]
            result = approval.approve(self.world, pid, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
            ids.append(result.detail["class_id"])
        p = self.page()
        p.locator(f'#lib-shortcuts [data-topic="class:{ids[0]}"]').click()
        p.locator(f'[data-intersection="class:{ids[1]}"]').click()
        p.locator("[data-compare-classes]").click()
        p.locator("#gov-composer-title").wait_for()
        self.assertIn("「海岸场景」 与 「地图线索」", p.locator("#gov-composer-title").inner_text())
        self.assertIn(f"#{ids[0]} 和 #{ids[1]}", p.locator("#gov-task").input_value())
        self.assertEqual(p.locator("#gov-window").input_value(), "catalog")
        self.assertNotIn("海岸场景", p.url)
        p.goto(p.url.replace("room=3", "room=4"))
        p.wait_for_function("document.body.innerText.includes('分类已停用或不在本群')")
        self.assertEqual(p.locator("#gov-task").input_value(), "")

    def seed_semantic(self):
        scope = authorize(self.world, 2, 3)
        other = self.propose_coast("地图与场景", dict(any=["小路", "码头"]))["proposal_id"]
        peer = approval.approve(self.world, other, allowed_scope_ids=[1, 2, 3], actor_id="fixture").detail["class_id"]
        b = task_workbench.Workbench(self.world, None, scope, allowed_uids=set(), task_id="fixture")
        dock, ship, chart, _ = self.ids
        for oid in (dock, ship, chart):
            b.observe_object(oid, 1)
        args = dict(definition=dict(name="陆上通行", definition="描述从一个地点步行前往另一个地点的走法",
                                    include_when="明确的步行起点与去向", exclude_when="水上路线",
                                    positive_examples=["怎样走到码头"], negative_examples=["航标在哪"]),
                    decisions=[dict(object_id=dock, verdict="include", quote="从山脚到码头有一条小路",
                                    reason="连接两个地点的步行路线"),
                               dict(object_id=ship, verdict="exclude", quote="经过航标后驶向港口", reason="航行路线"),
                               dict(object_id=chart, verdict="defer", quote="包含小路和水道", reason="未明确起点")],
                    rationale="区分水陆通行方式")
        payload = b.prepare("propose_semantic_classification", args)["payload"]
        payload["definition"]["connections"] = [dict(class_id=peer, version=1, predicate="细分自",
                                                      reason="只收录地图上可步行的路线，场景范围更广。")]
        opts = dict(payload, account_scope_id=2, group_scope_id=3)
        preview = registry.publication_preview(self.world, scope, **opts)
        result = registry.submit_publish(self.world, scope, **opts, preview_token=preview["preview_token"],
            actor_id="fixture", rationale="步行路线便于导航",
            review=dict(confirmed=True, positive_example="山脚到码头怎么走", negative_example="今天几度"))
        approved = approval.approve(self.world, result["proposal_id"], allowed_scope_ids=[1,2,3], actor_id="fixture")
        worker = manual.Manual(self.cfg, llm=lambda _: self.fail("must not start"), spawn=lambda _: self.fail("no start"))
        self.enterContext(patch("wxbot_studio.admin.routers.govern.Manual", return_value=worker))
        return approved.detail["class_id"]

    def test_semantic_judgments_filters_and_scoped_handoff(self):
        cid = self.seed_semantic()
        for width in (1440, 390):
            p = self.page(width, f"&topic=class:{cid}")
            self.names(p, ["旧码头"])
            self.assertIn("细分自", p.locator(".lib-connections").inner_text())
            self.assertNotIn(QUOTE, p.locator("#lib-panel").inner_text())
            p.locator("[data-bucket=excluded]").click()
            self.names(p, ["补给船"])
            p.locator("#lib-list th [data-oid]").click()
            self.assertIn("航行路线", p.locator(".lib-decision").inner_text())
            self.assertIn("经过航标后驶向港口", p.locator(".lib-decision blockquote").inner_text())
            self.assertTrue(p.locator("#lib-sheet").evaluate("el=>el.scrollWidth<=el.clientWidth+1"))
            p.keyboard.press("Escape")
            p.locator("[data-bucket=defer]").click()
            self.names(p, ["旧城地图"])
            p.locator("#lib-context [data-pick]").click()
            p.locator("[data-select]").check()
            self.assertTrue(p.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            p.locator("#lib-selection a.btn-primary").click()
            p.locator("#gov-composer-title").wait_for()
            self.assertIn("陆上通行", p.locator("#gov-composer-title").inner_text())
            self.assertNotIn("陆上通行", p.url)
            self.assertIn(f"正式分类 #{cid}", p.locator("#gov-task").input_value())
            self.assertEqual(p.locator("#gov-window").input_value(), "catalog")
            self.assertFalse(p.locator("#gov-catalog-sources").is_checked())
            self.assertEqual(p.locator('[data-goal="semantic"]').input_value(), "1")
            self.assertTrue(p.evaluate("document.documentElement.scrollWidth<=innerWidth"))
            p.locator("#gov-preview").click()
            p.locator("#gov-dialog .gov-acceptance").wait_for()
            self.assertIn("语义归类", p.locator("#gov-dialog").inner_text())
            self.assertIn("旧城地图", p.locator("#gov-dialog").inner_text())
            self.assertIn("陆上通行", p.locator("#gov-dialog").inner_text())
            p.close()

    def test_exploration_basket_multi_page_and_no_url_instructions(self):
        self.seed_semantic()
        p = self.page()
        self.names(p, ["旧码头", "旧城地图", "补给船"])
        p.locator("#lib-context [data-pick]").click()
        p.locator(f'[data-select="{self.ids[0]}"]').check()
        p.locator("#lib-q").fill("补给船")
        self.names(p, ["补给船"])
        p.locator("[data-select]").check()
        self.assertEqual(p.locator("[data-unpick]").count(), 2)
        p.locator("#lib-selection a[href*='intent=relate']").click()
        p.locator("#gov-composer-title").wait_for()
        self.assertIn("发现关系", p.locator("#gov-composer-title").inner_text())
        self.assertEqual(p.locator('[data-goal="relation"]').input_value(), "1")
        for oid in self.ids[:2]:
            self.assertIn("#"+str(oid), p.locator("#gov-task").input_value())
        p.goto(p.url.split("&ids=")[0]+"&ids=bad&task=external")
        p.locator("#gov-alert").wait_for()
        self.assertEqual(p.locator("#gov-task").input_value(), "")

    def test_linked_layout_keeps_membership_until_explicit_detach(self):
        proposed = self.propose_coast()
        approved = approval.approve(self.world, proposed["proposal_id"], allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        source = dict(kind="published_class", class_id=approved.detail["class_id"])
        # The saved independent rule deliberately conflicts with the published class.
        rule = views.normalize(dict(name="海岸图册", match=dict(include=[self.ids[1]]), membership_source=source))
        key = view_store.save(self.log, self.bucket, "", 0, rule)["key"]
        p = self.page(suffix="&view=" + key)
        p.locator("#v-settings").click()
        self.assertIn("跟随已发布分类「海岸场景」v1", p.locator("#v-state").inner_text())
        self.assertTrue(p.locator("#v-filters").is_hidden())
        p.locator("#v-definition [name=name]").fill("海岸场景图册")
        p.locator("#v-definition [name=layout]").select_option("list")
        p.locator("#v-preview").click()
        p.locator("#v-save:enabled").wait_for()
        self.assertIn("旧码头", p.locator("#v-results").inner_text())
        self.assertNotIn("补给船", p.locator("#v-results").inner_text())
        p.locator("#v-save").click()
        with p.expect_response("**/api/views/read"):
            p.locator("#v-confirm").click()
        saved = view_store.read(self.log, self.bucket, key)["definition"]
        self.assertEqual(saved["name"], "海岸场景图册")
        self.assertEqual(saved["layout"], "list")
        self.assertEqual(saved["membership_source"], source)
        self.assertEqual(saved["match"], rule["match"])
        p.locator("#v-settings").click()
        p.locator("#v-definition [name=membership]").select_option("rule")
        self.assertTrue(p.locator("#v-filters").is_visible())
        self.assertTrue(p.locator("#v-save").is_disabled())
        p.locator("#v-preview").click()
        p.locator("#v-save:enabled").wait_for()
        self.assertIn("补给船", p.locator("#v-results").inner_text())
        self.assertNotIn("旧码头", p.locator("#v-results").inner_text())
        p.locator("#v-save").click()
        self.assertIn("解除分类跟随", p.locator("#v-prompt").inner_text())
        with p.expect_response("**/api/views/read"):
            p.locator("#v-confirm").click()
        self.assertNotIn("membership_source", view_store.read(self.log, self.bucket, key)["definition"])

    def test_pending_class_appears_only_after_approval_without_losing_the_open_object(self):
        p = self.page(suffix=f"&item={self.ids[0]}")
        p.locator("#lib-body blockquote").wait_for()
        proposed = self.propose_coast()
        with p.expect_response("**/api/views/revision"):
            p.evaluate("window.dispatchEvent(new Event('focus'))")
        self.assertNotIn("海岸场景", p.locator("#views").text_content())
        result = approval.approve(self.world, proposed["proposal_id"], allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertEqual(result.outcome, "success")
        with p.expect_response("**/api/views/library"):
            p.evaluate("window.dispatchEvent(new Event('focus'))")
        p.locator("#lib-body .lib-tag.official", has_text="海岸场景").wait_for()
        self.assertEqual(p.locator("#lib-name").text_content(), "旧码头")
        self.assertCountEqual(p.locator("#lib-body .lib-tags button").all_text_contents(),
                              ["海岸场景", "港口设定", "关卡草图"])
        self.assertIn(QUOTE, p.locator("#lib-body blockquote").inner_text())
        p.locator("#lib-body .lib-tag.official").click()
        self.names(p, ["旧码头"])
        self.assertIn("已发布分类", p.locator("#lib-context").inner_text())
        self.assertFalse(p.locator("#lib-sheet").is_visible())

    def test_late_filter_and_detail_responses_cannot_cross_groups(self):
        p = self.page()
        self.names(p, ["旧码头", "补给船", "旧城地图"])
        self.pause = lambda body: body["topic"] == "view:" + self.port
        with p.expect_request("**/api/views/library"):
            p.locator("#lib-topics").select_option("view:" + self.port)
        p.locator("#lib-topics").select_option("view:" + self.map)
        self.names(p, ["旧码头", "旧城地图"])
        self.release(p)
        self.names(p, ["旧码头", "旧城地图"])
        self.pause = lambda body: body["focus"] == self.ids[0]
        with p.expect_request("**/api/views/library"):
            p.locator(f'#lib-list th [data-oid="{self.ids[0]}"]').click()
        p.locator("#scope").select_option(label=p.locator("#scope option", has_text="设计组").inner_text())
        self.names(p, ["设计组周报"])
        self.release(p)
        self.assertFalse(p.locator("#lib-sheet").is_visible())
        self.assertNotIn("旧码头", p.locator("#views").text_content())
        self.assertNotIn(QUOTE, p.locator("#views").text_content())
        self.assertEqual(parse_qs(urlsplit(p.url).query)["room"], ["4"])

    def test_classification_never_reuses_scope_index_after_revocation(self):
        p = self.page()
        self.names(p, ["旧码头", "补给船", "旧城地图"])
        self.assertEqual(p.locator("#scope").input_value(), "0")
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        self.denied = True
        # A second options request would now return 设计组 at index 0.
        with p.expect_response("**/api/views/classification_catalog") as catalog:
            p.locator("#classification-toggle").click()
        self.assertEqual(catalog.value.request.post_data_json, dict(account=2, room=3))
        self.assertEqual(catalog.value.status, 403)
        p.locator("#v-alert").wait_for()
        self.assertTrue(p.locator("#classification-toggle").is_disabled())
        self.assertFalse(p.locator("#classification-workspace").is_visible())
        self.assertNotIn("旧码头", p.locator("#views").text_content())
        self.assertNotIn("设计组周报", p.locator("#views").text_content())

    def test_classification_deep_link_tracks_scope_and_closes_on_revision_denial(self):
        p = self.page(suffix="&classifications=1")
        p.locator("#cls-scope-body", has_text="创作组").wait_for()
        with p.expect_response(
                lambda r: r.url.endswith("/api/records/catalog") and r.request.post_data_json["room"] == 4):
            p.locator("#scope").select_option(label=p.locator("#scope option", has_text="设计组").inner_text())
        self.names(p, ["设计组周报"])
        p.locator("#cls-scope-body", has_text="设计组").wait_for()
        self.assertNotIn("创作组", p.locator("#classification-workspace").text_content())
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=4")
        self.denied = True
        with p.expect_response("**/api/views/revision") as denied:
            p.evaluate("window.dispatchEvent(new Event('focus'))")
        self.assertEqual(denied.value.status, 403)
        p.locator("#v-alert").wait_for()
        self.assertTrue(p.locator("#classification-toggle").is_disabled())
        self.assertFalse(p.locator("#classification-workspace").text_content())
        self.assertFalse(p.locator("#cls-settings-toggle").count())

    def test_revocation_clears_open_detail_and_full_list(self):
        p = self.page(suffix=f"&item={self.ids[0]}")
        p.locator("#lib-body blockquote").wait_for()
        self.assertIn(QUOTE, p.locator("#lib-body").text_content())
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        self.denied = True
        with p.expect_response("**/api/views/revision") as denied:
            p.evaluate("window.dispatchEvent(new Event('focus'))")
        self.assertEqual(denied.value.status, 403)
        p.locator("#v-alert").wait_for()
        self.assertFalse(p.locator("#lib-sheet").is_visible())
        self.assertFalse(p.locator("#lib-body").text_content())
        self.assertFalse(p.locator("#lib-list").text_content())
        self.assertFalse(p.locator("#lib-topics option").count())
        self.assertTrue(p.locator("#scope").is_disabled())
        self.assertNotIn(QUOTE, p.locator("body").text_content())


if __name__ == "__main__":
    unittest.main()
