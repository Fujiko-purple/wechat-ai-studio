"""Read-only class comparisons against current approved heads in a synthetic world."""

from __future__ import annotations

import copy
import sqlite3
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_govern_workbench_flow import MODEL, SCOPE, authorize, launch, manual, sample, scripted, tool
from wxbot_studio.curator import task_workbench, views
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.ontology import approval, classification_registry as registry, repo


NAME = "compare_classifications"
REQUEST = dict(SCOPE, mode="catalog", model=MODEL, task="只对比两项已发布分类的实际归属，说明差异。")
DONE = {"done": True, "summary": "已对比当前归属，没有改动正式知识。"}
STAMP = "2026-12-08T10:20:00Z"


class Compare(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.cfg, self.w = stack.enter_context(sample())
        self.scope = authorize(self.w, 2, 3)
        self.objects = {}
        for category in ("港口", "海岛", "灯塔"):
            self.objects[category] = [
                repo.create_object(self.w, "entity", 3, dict(canonical_name=category + str(n), entity_type=category,
                                                           summary="仅作匹配，不应回传的正文"))
                for n in range(5)
            ]
        repo.create_object(self.w, "entity", 4, dict(canonical_name="外群专属航标", entity_type="港口"))
        self.left = self.publish("沿海地区", ["港口", "海岛"])
        self.right = self.publish("航行标记", ["港口", "灯塔"])
        self.params = dict(left_id=self.left, right_id=self.right)

    def publish(self, name, categories, room=3, target=None, approve=True):
        scope = authorize(self.w, 2, room)
        params = dict(account_scope_id=2, group_scope_id=room, expected_head=int(target is not None),
                      target_class_id=target, definition=dict(
                          name=name, definition="用于海图核对", match=dict(categories=categories),
                          positive_examples=["哪些是海图上的标记"], negative_examples=["今天吃什么"]))
        preview = registry.publication_preview(self.w, scope, **params)
        submission = registry.submit_publish(
            self.w, scope, **params, preview_token=preview["preview_token"], actor_id="fixture",
            rationale="核对可见边界", review=dict(
                confirmed=True, positive_example="这些条目在海图中如何归类", negative_example="今天吃什么"
            )
        )
        if not approve:
            return submission["proposal_id"]
        check = approval.approve(self.w, submission["proposal_id"], actor_id="fixture", allowed_scope_ids=[1, 2, room])
        self.assertEqual(check.outcome, "success")
        return check.detail["class_id"]

    def bench(self, deferred=False):
        return task_workbench.Workbench(self.w, None, self.scope, allowed_uids=set(),
                                        task_id="synthetic", defer_observation=deferred)

    def test_counts_samples_no_messages_no_writes_and_no_object_authority(self):
        self.w.execute("UPDATE entities SET canonical_name=? WHERE object_id=?",
                       ("港口备注 https://fixture.invalid/private", self.objects["港口"][0]))
        bench = self.bench(deferred=True)
        initial = bench.read("read_classifications", {})
        with self.assertRaises(Problem):
            bench.read(NAME, self.params)
        bench.accept_observation(initial)
        before = self.w.total_changes
        reads = copy.deepcopy(bench.reads)
        state = bench.export_reading_state()

        def deny_messages(action, table, *unused):
            if action == sqlite3.SQLITE_READ and table in ("messages", "object_sources", "links"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.w.set_authorizer(deny_messages)
        try:
            result = bench.read(NAME, self.params)
        finally:
            self.w.set_authorizer(None)
        self.assertEqual(self.w.total_changes, before)
        self.assertEqual(result["left"], dict(class_id=self.left, version=1, name="沿海地区", count=10))
        self.assertEqual(result["right"]["count"], 10)
        self.assertFalse(result["classification_search_enabled"])
        for key, category in (("shared", "港口"), ("left_only", "海岛"), ("right_only", "灯塔")):
            self.assertEqual(result[key]["count"], 5)
            self.assertEqual([s["object_id"] for s in result[key]["samples"]], self.objects[category][:3])
            for row in result[key]["samples"]:
                self.assertEqual(set(row), {"object_id", "title", "kind"})
        self.assertNotIn("外群", str(result))
        self.assertNotIn("不应回传", str(result))
        self.assertNotIn("fixture.invalid", str(result))
        self.assertNotIn("reading_receipt", result)
        self.assertEqual(bench.accept_observation(result)["accepted_receipts"], 0)
        self.assertEqual(bench.reads, reads)
        self.assertEqual(bench.export_reading_state(), state)
        self.assertFalse(bench.allowed_uids)
        self.assertIn("不能作为发布依据", result["note"])

    def test_unknown_extra_foreign_or_unread_ids_rejected(self):
        self.w.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
                       " VALUES(2,4,'active',?)", (STAMP,))
        foreign = self.publish("别群的分类", ["港口"], room=4)
        bench = self.bench()
        bench.read("read_classifications", dict(class_id=self.left))
        with self.assertRaises(Problem):
            bench.read(NAME, self.params)
        bench.read("read_classifications", dict(class_id=self.right))
        for invalid in (
            {}, dict(self.params, left_id=True), dict(self.params, left_id=2**63),
            dict(self.params, limit=1), dict(self.params, offset=0), dict(self.params, version=1),
            dict(self.params, left_id=self.right), dict(self.params, right_id=foreign), dict(self.params, room=4)
        ):
            with self.subTest(invalid=invalid), self.assertRaises(Problem) as exc:
                bench.read(NAME, invalid)
            self.assertNotIn("别群", str(exc.exception))

    def test_unapproved_retired_changed_and_truncated_not_accepted(self):
        self.publish("待审中的分类", ["海岛"], approve=False)
        bench = self.bench()
        result = bench.read("read_classifications", {})
        self.assertNotIn("待审中的分类", str(result))
        with patch.object(views, "_published_candidates", return_value=([], True)):
            with self.assertRaises(Problem) as exc:
                bench.read(NAME, self.params)
            self.assertEqual(exc.exception.status, 409)
        self.publish("沿海地区", ["灯塔"], target=self.left)
        with self.assertRaises(Problem) as exc:
            bench.read(NAME, self.params)
        self.assertEqual(exc.exception.status, 409)
        bench.read("read_classifications", {})
        result = bench.read(NAME, self.params)
        self.assertEqual(result["left"]["version"], 2)
        self.assertEqual(result["left_only"], {"count": 0, "samples": []})
        params = dict(account_scope_id=2, group_scope_id=3, class_id=self.right, expected_head=1)
        preview = registry.retire_preview(self.w, self.scope, **params)
        item = registry.submit_retire(self.w, self.scope, **params, preview_token=preview["preview_token"],
                                      rationale="停用本次分类")
        check = approval.approve(self.w, item["proposal_id"], actor_id="fixture", allowed_scope_ids=[1, 2, 3])
        self.assertEqual(check.outcome, "success")
        fresh = self.bench()
        fresh.read("read_classifications", {})
        with self.assertRaises(Problem) as exc:
            fresh.read(NAME, self.params)
        self.assertEqual(exc.exception.status, 409)

    def test_revoked_scope_stops_even_when_both_heads_were_observed(self):
        bench = self.bench()
        bench.read("read_classifications", {})
        self.w.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        with self.assertRaises(Problem) as exc:
            bench.read(NAME, self.params)
        self.assertEqual(exc.exception.status, 403)

    def test_special_comparison_does_not_inherit_workbench_permissions(self):
        llm = scripted(tool(NAME, **self.params), DONE)
        worker = manual.Manual(self.cfg, spawn=lambda fn: fn(), llm=llm)
        job = launch(worker, dict(REQUEST, compare_ids=self.objects["港口"][:2]))
        self.assertEqual(job["status"], "failed", job["summary"])
        self.assertNotIn(NAME, str(llm.messages[0]))
        self.assertEqual(llm.calls, 1)
        self.assertFalse(any(e["tool"] == NAME and e["status"] == "ok" for e in job["events"]))

    def test_investigation_records_a_compact_tool_event_no_extra_material_or_work_item(self):
        llm = scripted(tool("read_classifications"), tool(NAME, **self.params), DONE)
        worker = manual.Manual(self.cfg, spawn=lambda fn: fn(), llm=llm)
        before = self.w.total_changes
        job = launch(worker, REQUEST)
        self.assertEqual(job["status"], "completed", job["summary"])
        event, = [e for e in job["events"] if e.get("tool") == NAME]
        self.assertEqual(event["label"], "对比正式分类")
        self.assertEqual(event["status"], "ok")
        self.assertIn("共同 5 条", event["summary"])
        detail = worker.request("event", dict(SCOPE, id=job["id"], seq=event["seq"]))
        self.assertEqual(detail["output"]["shared"]["count"], 5)
        self.assertEqual(detail["input"], self.params)
        self.assertIn(NAME, str(llm.messages[0]))
        self.assertIn("left_only", str(llm.messages[-1]))
        self.assertFalse(job["work_items"] or job["drafts"] or job["classes"])
        self.assertEqual(job["reading_progress"]["total_objects"], 2)
        self.assertEqual(self.w.total_changes, before)

    def test_head_revision_during_final_call_does_not_commit_obsolete_conclusion(self):
        def revise(_messages):
            self.publish("沿海地区", ["灯塔"], target=self.left)
            return DONE
        llm = scripted(tool("read_classifications"), tool(NAME, **self.params), revise)
        worker = manual.Manual(self.cfg, spawn=lambda fn: fn(), llm=llm)
        job = launch(worker, REQUEST)
        self.assertEqual(job["status"], "failed", job["summary"])
        self.assertEqual(job["finished_batches"], 0)
        self.assertIn("正式分类已变化", job["summary"])


if __name__ == "__main__":
    unittest.main()
