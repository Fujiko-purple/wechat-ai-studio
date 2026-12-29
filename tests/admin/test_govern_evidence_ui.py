"""Semantic evidence and proposed relation changes stay scoped and inspectable."""
from pathlib import Path
import os
import sys
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("src", "tests/curator", "tools/eval")]
from fastapi.testclient import TestClient
from test_govern_workbench_flow import sample, SCOPE
from wxbot_studio.admin import data_inbox
from wxbot_studio.admin.app import AdminSecurityPolicy, create_app
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.ontology import approval, classification_registry as registry, relation_changes, repo, semantic_membership


class Evidence(unittest.TestCase):
    def setUp(self):
        self.cfg, self.world = self.enterContext(sample())
        self.scope = authorize(self.world, 2, 3)
        self.world.execute("UPDATE groups SET name='海风创作社' WHERE scope_id=3")
        self.items = [
            repo.create_object(self.world, "entity", 3, dict(canonical_name=title, entity_type="设定", summary=body))
            for title, body in [
                ("雾港灯塔", "灯塔在雾港最北端，值守人每晚点亮信号灯。"),
                ("航路手册", "手册的第七页提到雾港灯塔，并标出避风航线。"),
                ("潮落旅店", "旅店门口悬挂的灯笼是否参与领航仍未定。"),
            ]
        ]
        a, b, _ = self.items
        self.change = dict(mode="add", src_object_id=b, dst_object_id=a, src_version=1, dst_version=1,
                           rationale="手册明确标注了这座灯塔，关联后可以沿航线追溯地点。",
                           relation="mentions", predicate="标注了", note="第七页的避风航线图",
                           quotes=[dict(object_id=a, field="summary", quote="灯塔在雾港最北端"),
                                   dict(object_id=b, field="summary", quote="手册的第七页提到雾港灯塔")])
        other = self.category("港口地标", {"match": {"categories": ["设定"]}})
        result = approval.approve(self.world, other, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertEqual(result.outcome, "success")
        self.other_id = result.detail["class_id"]
        decisions = []
        for oid, verdict, reason in zip(self.items, ("include", "exclude", "defer"), (
            "固定提供雾天航行信号，属于助航设施。", "手册仅提及灯塔，本身是资料。", "还没有证据说明这里的灯笼用于领航。"
        ), strict=True):
            obj = repo.get_object(self.world, oid)
            decisions.append(dict(object_id=oid, version=1, verdict=verdict, reason=reason,
                                  **semantic_membership.locate(obj, obj["summary"])))
        self.definition = dict(
            semantic=dict(decisions=decisions),
            match=dict(include_refs=[dict(object_id=a,version=1)]),
            connections=[dict(class_id=self.other_id, version=1, predicate="部分属于",
                              reason="港口的固定信号设施有时也是船员辨认位置的地标。")]
        )
        self.semantic_id = self.category("助航设施", self.definition)
        self.relation_id = self.relation(self.change)
        policy = AdminSecurityPolicy.from_config(self.cfg)
        self.origin = "http://127.0.0.1:" + str(policy.port)
        self.client = self.enterContext(TestClient(create_app(self.cfg, offline_govern=True, policy=policy),
                                                   base_url=self.origin))

    def relation(self, change):
        preview = relation_changes.preview(self.world, self.scope, change)
        return relation_changes.submit(self.world, self.scope, change, fingerprint=preview["fingerprint"],
                                       run_id=None)["proposal_id"]

    def category(self, name, extra, target=None):
        params = dict(account_scope_id=2, group_scope_id=3, definition=dict(name=name, definition="整理海港设定",
                      positive_examples=["海港有哪些助航设施"], negative_examples=["周末吃什么"], **extra),
                      target_class_id=target, expected_head=int(target is not None))
        preview = registry.publication_preview(self.world, self.scope, **params)
        return registry.submit_publish(
            self.world, self.scope, **params, preview_token=preview["preview_token"], actor_id="fixture",
            rationale="按条目实际用途归类，保留存疑材料。", review=dict(
                confirmed=True, positive_example="哪些设施负责雾中领航", negative_example="有哪些旅行游记"
            )
        )["proposal_id"]

    def run_task(self):
        from test_govern_workbench_flow import MODEL, launch, manual, scripted, tool
        items = self.items
        decisions = [
            dict(object_id=d["object_id"], reason=d["reason"], verdict=d["verdict"],
                 quote=repo.get_object(self.world, d["object_id"])["summary"])
            for d in self.definition["semantic"]["decisions"]
        ]
        definition = dict(name="雾港导引设备", definition="给航行中的船只提供信号的固定设施。",
                          include_when="能够直接提供航行信号。", exclude_when="仅在文字资料中提到。",
                          positive_examples=["雾天靠哪些设备领航"], negative_examples=["哪里买航路手册"])
        llm = scripted(
            tool("inspect_many", ids=items),
            tool("propose_semantic_classification", definition=definition, decisions=decisions,
                 rationale="按条目实际用途归类，保留存疑材料。"),
            tool("propose_relation", mode="add", src_object_id=items[1], dst_object_id=items[0], relation="related_to",
                 predicate="记录了", note="第七页列出避风航线。",
                 src_quote="手册的第七页提到雾港灯塔", dst_quote="灯塔在雾港最北端",
                 rationale="手册里有灯塔位置和避风航线。"),
            dict(done=True, summary="整理出一份语义分类和一条关联建议。请核对引文。"),
        )
        worker = manual.Manual(self.cfg, llm=llm, spawn=lambda fn: fn())
        job = launch(worker, dict(SCOPE, mode="catalog", model=MODEL, task="核对雾港灯塔与航路手册的联系，按用途区分助航设施。",
                                  acceptance={"semantic": 1, "relation": 1}))
        self.assertEqual(job["status"], "completed", job["summary"])
        self.assertEqual(job["acceptance_result"]["status"], "met", job["acceptance_result"])
        return job, worker

    def test_review_evidence_and_no_foreign_resolution(self):
        semantic = data_inbox.detail(self.cfg, self.semantic_id)["semantic_review"]
        self.assertEqual([r["verdict"] for r in semantic["decisions"]], ["include", "exclude", "defer"])
        self.assertEqual(semantic["connections"][0]["name"], "港口地标")
        relation = data_inbox.detail(self.cfg, self.relation_id)["relation"]
        self.assertEqual(relation["title"], "航路手册 → 雾港灯塔")
        self.assertEqual(relation["after"]["label"], "标注了")
        self.assertEqual(len(relation["quotes"]), 2)
        statements = []
        self.world.set_trace_callback(statements.append)
        data_inbox.list_pending(self.world)
        self.world.set_trace_callback(None)
        self.assertEqual(sum(sql.strip().upper().startswith("SELECT") for sql in statements), 1)
        self.world.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.items[0],))
        self.assertIsNotNone(data_inbox.detail(self.cfg, self.relation_id)["conflict"])
        stale = data_inbox.detail(self.cfg, self.semantic_id)["semantic_review"]["decisions"][0]
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["quote"], "")
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        for pid in (self.relation_id, self.semantic_id):
            self.assertIsNone(data_inbox.detail(self.cfg, pid))
            response = self.client.get(f"/inbox/{pid}")
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("灯塔在雾港最北端", response.text)

    def test_pending_warnings_cover_peer_relations_and_active_semantic_judgments(self):
        approved = approval.approve(self.world, self.semantic_id, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertTrue(approved.ok)
        peer = self.relation(dict(self.change, relation="related_to"))
        impact = data_inbox.detail(self.cfg, self.relation_id)["relation"]["impact"]
        self.assertEqual((impact["classification_count"], impact["decision_count"]), (1, 2))
        self.assertEqual([r["proposal_id"] for r in impact["relations"]], [peer])
        html = self.client.get(f"/inbox/{self.relation_id}").text
        self.assertIn("批准后需复核", html)
        self.assertIn("助航设施", html)
        self.assertIn("1 条待审关系", html)

    def test_removed_connection_is_visible_when_the_new_definition_has_no_links(self):
        approved = approval.approve(self.world, self.semantic_id, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        target = approved.detail["class_id"]
        pid = self.category("助航设施", dict(self.definition, connections=[]), target=target)
        review = data_inbox.detail(self.cfg, pid)["semantic_review"]
        self.assertEqual(review["connections"], [])
        self.assertEqual(review["removed"][0]["name"], "港口地标")
        self.assertIn("建议解除", self.client.get(f"/inbox/{pid}").text)

    def test_historical_snapshots_and_both_relation_edit_actions(self):
        add = approval.approve(self.world, self.relation_id, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertTrue(add.ok)
        self.assertEqual(data_inbox.detail(self.cfg, self.relation_id)["relation"]["after"]["label"], "标注了")
        revised = dict(self.change, mode="edit", link_id=add.detail["link_id"], predicate="收录了",
                       src_version=2, dst_version=2)
        pid = self.relation(revised)
        view = data_inbox.detail(self.cfg, pid)
        self.assertEqual(view["proposal"]["action_label"], "修订关系")
        self.assertEqual([view["relation"][k]["label"] for k in ("before","after")], ["标注了", "收录了"])
        result = approval.approve(self.world, pid, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertTrue(result.ok)
        removal = {k: v for k, v in revised.items() if k not in ("relation", "predicate", "note")}
        pid = self.relation(dict(removal, mode="remove", src_version=3, dst_version=3))
        view = data_inbox.detail(self.cfg, pid)
        self.assertIsNone(view["relation"]["after"])
        self.assertIn("移除这条关系，保留两端知识", self.client.get(f"/inbox/{pid}").text)

    @unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
    def test_review_semantic_and_relation_desktop_mobile(self):
        from playwright.sync_api import sync_playwright

        job, _ = self.run_task()
        errors, submitted = [], []

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.netloc != "studio.invalid":
                errors.append("external")
                return route.abort()
            if request.method == "GET" and (path in ("/govern", "/inbox") or path.startswith(("/static/", "/inbox/"))):
                result = self.client.get(path)
            elif request.method == "POST" and path in {
                "/api/govern/options", "/api/govern/detail", "/api/govern/event", "/api/govern/history",
                "/api/govern/catalog_coverage", "/api/govern/work_preview", "/api/govern/work_submit",
            }:
                if path.endswith("/work_submit"):
                    submitted.append(request.post_data_json)
                result = self.client.post(path, json=request.post_data_json, headers={
                    "origin": self.origin, "x-csrf-token": request.headers["x-csrf-token"]})
            else:
                errors.append(path)
                return route.abort()
            if result.status_code != 200:
                errors.append((path, result.status_code))
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"
        ])
        self.addCleanup(browser.close)
        page = browser.new_page(viewport=dict(width=1440,height=960), service_workers="block")
        page.route("**/*", serve)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(6000)
        loc = page.locator
        page.goto("https://studio.invalid/govern?account=2&room=3&run="+job["id"])
        loc("#gov-panes [data-pane=results]").click()
        cards = loc(".gw-card")
        cards.first.wait_for()
        self.assertEqual(cards.count(), 2)
        self.assertIn("待核对 1", cards.first.inner_text())
        cards.last.click()
        loc("#gw-confirmed").wait_for()
        self.assertTrue(loc("#gw-submit").is_disabled())
        self.assertIn("1 份同任务工作稿", loc(".proof-alert").inner_text())
        self.assertIn("1 条待审关系", loc(".proof-alert").inner_text())
        self.assertIn("记录了", loc(".proof-link").inner_text())
        self.assertEqual(loc(".proof-link blockquote").count(), 2)
        self.assertEqual(submitted, [])
        page.keyboard.press("Escape")
        cards.first.click()
        loc("#gw-confirmed").wait_for()
        self.assertIn("共用知识版本", loc(".proof-alert").inner_text())
        self.assertEqual(loc(".proof-entry").count(), 3)
        self.assertIn("灯塔在雾港最北端", loc("[data-verdict=include] blockquote").inner_text())
        self.assertIn("仅提及", loc("[data-verdict=exclude]").inner_text())
        loc("#gw-positive").fill("雾天哪些设备能为船只领航")
        loc("#gw-negative").fill("手册里还记录了哪些景点")
        loc("#gw-confirmed").check()
        loc("#gw-submit").click()
        loc(".gw-receipt").wait_for()
        self.assertEqual(len(submitted), 1)
        self.assertTrue(submitted[0]["review"]["confirmed"])
        loc(".gw-receipt a").click()
        loc("#review-semantic").wait_for()
        self.assertIn("run=" + job["id"], loc('.review-top a[href^="/govern"]').get_attribute("href"))
        self.assertIn("待核对 1", loc("#review-semantic").inner_text())
        loc("#inbox-approve").click()
        self.assertIn("3 条归类判断", loc("#review-confirm").inner_text())
        page.keyboard.press("Escape")
        self.assertEqual(self.world.execute("SELECT COUNT(*) FROM proposals WHERE review_status='pending'").fetchone()[0],3)
        page.goto("https://studio.invalid/inbox/" + str(self.semantic_id))
        self.assertIn("港口地标", loc(".proof-connection").inner_text())
        approved = approval.approve(self.world, self.semantic_id, allowed_scope_ids=[1, 2, 3], actor_id="fixture")
        self.assertTrue(approved.ok)
        page.goto("https://studio.invalid/inbox/" + str(self.relation_id))
        self.assertIn("批准后需复核", loc(".proof-alert").inner_text())
        self.assertIn("标注了", loc("#review-link").inner_text())
        loc("#inbox-approve").click()
        self.assertIn("航路手册 → 雾港灯塔", loc("#review-confirm").inner_text())
        page.keyboard.press("Escape")
        for pid in (self.semantic_id, self.relation_id):
            page.set_viewport_size(dict(width=375, height=812))
            page.goto("https://studio.invalid/inbox/"+str(pid))
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 375)
            self.assertEqual(loc("#inbox-approve").is_visible(), pid == self.relation_id)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
