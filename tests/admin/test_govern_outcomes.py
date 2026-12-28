"""Explore only verified memberships and existing work items in an isolated browser."""

import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))


@unittest.skipUnless(os.environ.get("WXBOT_RUN_BROWSER_TESTS") == "1", "optional browser checks")
class GovernOutcomes(unittest.TestCase):
    def setUp(self):
        from test_govern_map import TaskMap, SCOPE

        # Share the synthetic discovery task and its strict read-only HTTP allowlist.
        self.workspace = TaskMap()
        self.addCleanup(self.workspace.doCleanups)
        self.workspace.setUp()
        self.url = "https://studio.invalid/govern?" + urlencode(
            dict(SCOPE, run=self.workspace.job["id"])
        )

    def open_results(self, page):
        page.goto(self.url)
        page.locator(".gov-topic-summary").wait_for()
        page.locator("#gov-panes [data-pane=results]").click()
        page.locator(".go-overlap").wait_for()

    def test_accepted_examples_open_their_draft_without_more_requests(self):
        def exercise(page):
            self.open_results(page)
            overlap = page.locator(".go-overlap li")
            self.assertEqual(overlap.count(), 1)
            self.assertEqual(overlap.locator("b").inner_text(), "观测台")
            self.assertCountEqual(overlap.locator("button").all_inner_texts(), ["设备参数", "天文现象"])
            examples = page.locator(".gov-card .go-examples").all_inner_texts()
            self.assertEqual(len(examples), 2)
            self.assertIn("望远镜", examples[0])
            self.assertIn("夜空", examples[1])
            self.assertNotIn("黄昏", "".join(examples))
            self.assertIn("黄昏", page.locator(".gov-unresolved").inner_text())
            for width in (1280, 375, 320):
                page.set_viewport_size(dict(width=width, height=800))
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))
                for label in ("设备参数", "天文现象"):
                    button = overlap.locator("button").filter(has_text=label)
                    button.click()
                    page.locator("#gov-inspector").wait_for()
                    self.assertEqual(page.locator("#gov-inspector h3").first.inner_text(), label)
                    page.locator("#gov-unselect").click()
                    self.assertTrue(button.evaluate("el=>document.activeElement===el"))
            self.assertEqual(self.workspace.actions["/api/govern/detail"], 1)
            self.assertFalse(self.workspace.actions["/api/govern/event"])
            page.locator("#gov-reset").click()
            page.locator("#gov-presets").wait_for()
            self.assertEqual(page.locator(".go-overlap, .go-examples").count(), 0)

        self.workspace.browse(exercise)

    def test_work_items_distinguish_source_changes_and_index_sync(self):
        def exercise(page):
            self.open_results(page)
            page.evaluate("""() => {
              const host=document.getElementById("gov-work-items");
              const job={id:"sample",status:"completed",work_items:[
                {kind:"field_template",action:"publish",title:"观测说明",evidence_count:2,status:"draft"},
                {kind:"record",action:"create",title:"夜空记录",evidence:[{stale:true}],status:"draft"},
                {kind:"reorganization",action:"merge",title:"合并观测台",
                 status:"applied",receipt:{sync_status:"failed"}}
              ]};
              const env=()=>({job,group:{account:2,room:3},stamp:1});
              const work=window.createGovernWorkbench({host,env,esc:String});
              window.refreshList=()=>work.render(job);
              refreshList();
            }""")
            cards = page.locator("#gov-work-items .gw-card")
            self.assertEqual(cards.count(), 3)
            self.assertIn("2 条来源", cards.first.inner_text())
            self.assertIn("原话已变化", cards.nth(1).inner_text())
            self.assertIn("已应用", cards.last.inner_text())
            self.assertIn("同步失败", cards.last.inner_text())
            self.assertEqual(cards.last.locator(".gw-state").get_attribute("data-tone"), "warn")
            cards.nth(1).focus()
            page.evaluate("refreshList()")
            self.assertTrue(cards.nth(1).evaluate("el=>document.activeElement===el"))
            page.set_viewport_size(dict(width=320, height=800))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth<=innerWidth"))

        self.workspace.browse(exercise)

    def test_disputes_versions_and_repetition_never_invent_cross_membership(self):
        def exercise(page):
            self.open_results(page)
            page.evaluate("""job => {
              const host = document.getElementById("gov-outcome-index");
              const esc = text => {
                const span=document.createElement("span");
                span.textContent=text;
                return span.innerHTML;
              };
              const panel = window.createGovernOutcomes({host,esc,icon:()=>"",num:String});
              const rows = job.findings.find(f=>f.discovery).discovery.rows;
              const row = rows.find(r=>r.accepted.length===2);
              row.title = "<mark>观测台</mark>";
              const [a,b] = row.accepted;
              window.renderTest = mode => {
                rows.splice(0);
                if(mode==="many") {
                  for (let id=20;id<34;id++) {
                    rows.push({...row,id});
                    for(const c of job.classes)c.member_versions[id]=row.version;
                  }
                } else {
                  rows.push({...row,accepted:[a,a],disputed:[b]});
                  rows.push({...row,version:row.version+1});
                }
                panel.render(job);
              };
              renderTest("many");
            }""", self.workspace.job)
            self.assertEqual(page.locator(".go-overlap li").count(), 2)
            self.assertEqual(page.locator(".go-overlap mark").count(), 0)
            self.assertIn("<mark>", page.locator(".go-overlap b").first.inner_text())
            page.locator(".go-more").click()
            page.evaluate('renderTest("many")')
            self.assertEqual(page.locator(".go-overlap li").count(), 10)
            page.locator(".go-more").click()
            self.assertEqual(page.locator(".go-overlap li").count(), 14)
            page.locator(".go-more").click()
            self.assertEqual(page.locator(".go-overlap li").count(), 2)
            page.evaluate('renderTest("disputed")')
            self.assertEqual(page.locator(".go-overlap").count(), 0)
            self.assertEqual(page.locator(".go-examples").count(), 1)

        self.workspace.browse(exercise)


if __name__ == "__main__":
    unittest.main()
