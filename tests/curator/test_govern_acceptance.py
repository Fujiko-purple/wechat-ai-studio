"""Verified results come from committed batches and server tool receipts, never model prose."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_govern_workbench_flow import (
    MODEL, REQ, SCOPE, fixture, four_steps, launch, manual, sample, scripted, tool,
)
from test_view_tools import classify, seed_projects
from wxbot_studio.curator import acceptance
from wxbot_studio.curator.manifest import Problem

REQUEST = dict(SCOPE, model=MODEL, mode="catalog", task="请为开发项目准备两份正式分类工作稿，区分剧情资料与测试进度。")


def trial(cfg):
    draft = classify([], {"layout": "list", "match": {"any": ["风廊", "渡口"]}})
    del draft["arguments"]["based_on"]
    llm = scripted(tool("find", query="风廊"), draft, {"matches": [True, False]},
                   dict(done=True, summary="已完成两份正式分类工作稿。"))
    return manual.Manual(cfg, spawn=lambda fn: fn(), llm=llm)


class Acceptance(unittest.TestCase):
    def test_one_trial_view_does_not_satisfy_two_official_drafts(self):
        with sample() as (cfg, world):
            seed_projects(world)
            worker = trial(cfg)
            preview = worker.request("preview", REQUEST)
            self.assertEqual(preview["acceptance"], {"classification": 2})
            self.assertTrue(preview["acceptance_preview"]["automatic"])
            self.assertFalse(preview["acceptance_preview"]["blocked"])
            job = launch(worker, REQUEST)
            self.assertEqual((job["status"], len(job["classes"])), ("completed", 1))
            self.assertIn("已完成两份", job["summary"])
            result = job["acceptance_result"]
            self.assertEqual(result["status"], "unmet")
            row, = result["rows"]
            self.assertEqual((row["count"], row["missing"]), (0, 2))
            self.assertIn("试分视图不计入", result["next"])
            self.assertIn("正式分类工作稿至少 2 份", str(worker.llm.messages[0]))
            entry, = worker.request("history", dict(SCOPE, filter="broken"))["runs"]
            self.assertEqual(entry["acceptance_state"], "unmet")
            self.assertEqual(entry["status"], "completed")
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)

    def test_explicit_override_checked_before_start_and_repeat_and_legacy_opt_out(self):
        with sample() as (cfg, world):
            seed_projects(world)
            worker = trial(cfg)
            explicit = dict(REQUEST, acceptance={"view": 1})
            pre = worker.request("preview", explicit)
            self.assertFalse(pre["acceptance_preview"]["automatic"])
            body = dict(explicit, token=pre["token"], consent=True)
            with self.assertRaises(Problem) as exc:
                worker.request("start", dict(body, acceptance={}))
            self.assertEqual(exc.exception.status, 409)
            self.assertEqual(worker.llm.calls, 0)
            job = worker.request("start", body)
            self.assertEqual(worker.request("start", body), job)
            with self.assertRaises(Problem):
                worker.request("start", dict(body, acceptance={"view": 2}))
            detail = worker.request("detail", dict(SCOPE, **job))
            self.assertEqual(detail["acceptance_result"]["status"], "met")
            self.assertNotIn("acceptance_result", launch(worker, dict(REQUEST, acceptance={})))
            self.assertNotIn("acceptance_state", worker.request("history", SCOPE)["runs"][0])

    def test_validation_and_incompatible_modes_do_not_run(self):
        with sample() as (cfg, world):
            worker = trial(cfg)
            for bad in (None, [], {"not_a_tool": 1}, {"view": True}, {"view": 0}, {"view": "2"}, {"view": 100}):
                with self.subTest(bad=bad), self.assertRaises(Problem):
                    worker.request("preview", dict(REQUEST, acceptance=bad))
            for req in (dict(REQUEST, acceptance={"compare": 1}),
                        dict(REQ, screen=True, acceptance={"classification": 2}),
                        dict(REQUEST, model="local", acceptance={"relation": 1}),
                        dict(REQUEST, acceptance={"reorganization": 1}),
                        dict(REQUEST, acceptance={"view": 3})):
                preview = worker.request("preview", req)
                self.assertTrue(preview["acceptance_preview"]["blocked"])
                with self.assertRaises(Problem):
                    worker.request("start", dict(req, token=preview["token"], consent=True))
            self.assertEqual(worker.llm.calls, 0)
            self.assertFalse(worker.request("history", SCOPE)["runs"])
            for kind in ("classification", "semantic", "relation"):
                p = worker.request("preview", dict(REQUEST, acceptance={kind: 1}))
                self.assertFalse(p["acceptance_preview"]["blocked"])
                self.assertIn("不读取群聊原话", p["acceptance_preview"]["note"])

    def test_reorganization_and_formal_work_items_not_other_proposals(self):
        with fixture() as (cfg, _, keep, absorb, first):
            worker = manual.Manual(cfg, spawn=lambda fn: fn(), llm=scripted(*four_steps(keep, absorb)))
            request = dict(REQ, acceptance={"classification": 1, "semantic": 1, "reorganization": 1, "relation": 1})
            job = launch(worker, request)
            self.assertEqual(job["status"], "completed")
            self.assertEqual({r["key"]: r["count"] for r in job["acceptance_result"]["rows"]},
                             dict(classification=1, semantic=0, reorganization=1, relation=0))
            self.assertEqual(job["acceptance_result"]["status"], "unmet")
            self.assertNotIn("acceptance_result", first)

    def test_only_distinct_targets_and_accepted_comparison_pairs_count(self):
        head = dict(kind="tool", tool="compare_classifications", status="ok")
        body = dict(input=dict(left_id=4, right_id=5),
                    output=dict(left=dict(class_id=4, version=1), right=dict(class_id=5, version=1)))
        pair = acceptance.comparison(head, body)
        self.assertEqual(pair, (4, 5))
        self.assertIsNone(acceptance.comparison(dict(head, status="error"), body))
        self.assertIsNone(acceptance.comparison(head, dict(body, truncated=True)))
        self.assertIsNone(acceptance.comparison(head, dict(body, input=dict(left_id=4, right_id=9))))
        replay = dict(body, input=dict(tool=head["tool"], arguments=body["input"]))
        self.assertEqual(pair, acceptance.comparison(dict(head, kind="checkpoint", tool=""), replay))
        relation = dict(id="rel", kind="relation", action="create_relation",
                        payload=dict(src_object_id=4, dst_object_id=5, relation="mentions"))
        official = dict(id="draft", kind="classification", action="publish",
                        payload=dict(definition=dict(name="海岸场景")), semantic=dict(decisions=[{"object_id": 4}]))
        linked = dict(official, id="link", class_connection={"class_id": 4, "target_class_id": 5},
                      payload=dict(target_class_id=4, definition=dict(name="港口")))
        data = dict(work_items=[relation, dict(relation, id="more"), official, dict(official, id="again"), linked])
        result = acceptance.evaluate(dict(semantic=1, classification=1, relation=1, compare=1), data, [pair, pair])
        self.assertEqual(result["status"], "met")
        self.assertEqual([row["count"] for row in result["rows"]], [1, 1, 1, 1])
        self.assertEqual(acceptance.evaluate(dict(compare=1), data, [pair])["status"], "unmet")
        links_only = acceptance.evaluate(dict(semantic=1, classification=1), {"work_items": [linked]})
        self.assertEqual([r["count"] for r in links_only["rows"]], [0, 0])

    def test_recovery_cannot_replace_goals_or_reinterpret_legacy_task(self):
        prior = dict(acceptance={"relation": 1})
        with self.assertRaises(Problem):
            acceptance.bind({}, {"acceptance": {}}, prior)
        spec = dict(REQUEST)
        acceptance.bind(spec, {}, {})
        self.assertNotIn("acceptance", spec)
        acceptance.bind(spec, {}, prior)
        self.assertEqual(spec["acceptance"], prior["acceptance"])
        for status in ("running", "failed", "partial", "cancelled"):
            row = dict(spec, status=status, acceptance_result={"status": "met"})
            acceptance.report(row)
            self.assertNotEqual(row["acceptance_result"]["status"], "met")

    def test_suggestions_remain_conservative(self):
        self.assertEqual(acceptance.suggest("请准备 ２ 份正式分类工作稿和三条关系建议。"),
                         {"classification": 2, "relation": 3})
        self.assertEqual(acceptance.suggest("对比两个已发布分类的实际归属。"), {"compare": 1})
        for instruction in ("不要生成两份正式分类", "查看两份正式分类", "检查活动安排", "100个正式分类"):
            self.assertEqual(acceptance.suggest(instruction), {})


if __name__ == "__main__":
    unittest.main()
