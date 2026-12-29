"""Synthetic large-class revisions with scoped, delivery-bound partial access."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_semantic_governance as fx
from test_govern_source_flow import observation
from wxbot_studio.curator import session
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.ontology import semantic_membership

READ = "read_classification_boundary"
WRITE = "propose_semantic_classification"
REQ = dict(fx.REQUEST, acceptance={"semantic": 1})


def decision(oid, verdict="include", quote="河岸通行路线"):
    return dict(object_id=oid, verdict=verdict, reason="包含可通行的位置线索", quote=quote)


def fail_request(_messages):
    raise ConnectionError("synthetic interruption")


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        self.cfg, self.world = self.enterContext(fx.sample())
        self.scope = fx.authorize(self.world, 2, 3)
        self.ids = []
        self.rows = []
        with fx.repo.transaction(self.world):
            for n in range(100):
                oid = self._add(f"过河点 {n}")
                self.ids.append(oid)
                obj = fx.repo.get_object(self.world, oid)
                span = semantic_membership.locate(obj, "河岸通行路线", "summary")
                self.rows.append(dict(**span, object_id=oid, version=1, verdict="include" if n == 0 else "defer",
                                      reason="尚需复核具体路线" if n else "原判断仅用于核对起点"))
            self.new = self._add("新过河点")
            self.other = self._add("外群地点", 4)
            self.definition = fx.rules.normalize_definition(dict(
                name="沿岸地点", definition="有可验证步行路线的地点", include_when="包含通行信息",
                exclude_when="只有地名", aliases=["岸边路线"], retrieval_terms=["渡口"],
                positive_examples=["如何到达渡口？"], negative_examples=["这本书好看吗？"],
                semantic=dict(decisions=self.rows), match=dict(include_refs=[dict(object_id=self.ids[0], version=1)])))
            self.cid = self._seed_class(self.definition)
        self.read = fx.tool(READ, class_id=self.cid)
        self.append = dict(target_class_id=self.cid, observed_version=1, decisions=[decision(self.new)],
                           rationale="核对新增路线")

    def _add(self, name, room=3):
        return fx.repo.create_object(self.world, "entity", room,
                                     dict(canonical_name=name, entity_type="地点", summary="北侧为河岸通行路线。"))

    def _seed_class(self, definition, *, status="active", group=3):
        cid = self.world.execute(
            "INSERT INTO semantic_classes(account_scope_id,group_scope_id,head_version,created_at,updated_at)"
            " VALUES(2,?,1,'now','now')", (group,)).lastrowid
        self.world.execute(
            "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,created_at)"
            " VALUES(?,1,?,?,'publish','now')", (cid, json.dumps(definition), status))
        return cid

    def bench(self):
        return fx.wb.Workbench(self.world, None, self.scope, allowed_uids=set(), task_id="boundary-test",
                               defer_observation=True)

    def deliver(self, bench, name, **args):
        reply = bench.read(name, args)
        self.assertEqual(bench.accept_observation(reply)["accepted_receipts"], 1)
        return reply

    def inspect(self, bench, *ids):
        for oid in ids:
            obj = fx.repo.get_object(self.world, oid)
            row = dict(id=oid, kind=obj["object_type"], version=obj["version"])
            result = bench.stage_object_inspection(row)
            self.assertEqual(bench.accept_observation(result)["accepted_receipts"], 1)

    def run_steps(self, *actions, req=REQ):
        llm = fx.scripted(*actions)
        worker = fx.manual.Manual(self.cfg, llm=llm, spawn=lambda fn: fn())
        return worker, fx.launch(worker, req), llm.messages

    def test_large_revision_publishes_only_after_review_and_keeps_all_unseen_decisions(self):
        worker, job, requests = self.run_steps(
            self.read, fx.tool("inspect", id=self.new), fx.tool(WRITE, **self.append), fx.DONE)
        self.assertEqual(job["status"], "completed", job["summary"])
        self.assertEqual(len(requests), 4)
        boundary = observation(requests[1], READ)
        self.assertEqual((boundary["class_id"], boundary["version"], boundary["total"]), (self.cid, 1, 100))
        self.assertNotIn("原判断仅用于核对起点", str(requests))
        self.assertNotIn("尚需复核具体路线", str(requests))
        self.assertLess(len(json.dumps(boundary, ensure_ascii=False)), 1000)
        self.assertEqual(job["reading_progress"]["complete_objects"], 1)
        self.assertEqual(job["work_items"][0]["semantic"]["changed"], [self.new])
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())
        pending = fx.submit(worker, job, job["work_items"][0])
        self.assertEqual(pending["review_status"], "pending")
        self.assertEqual(fx.registry.get_class(self.world, self.cid, 2, 3)["head_version"], 1)
        result = fx.approval.approve(self.world, pending["proposal_id"], allowed_scope_ids=[1, 2, 3])
        self.assertTrue(result.ok, result)
        approved = fx.registry.get_class(self.world, self.cid, 2, 3)["definition"]
        self.assertEqual(approved["semantic"]["decisions"][:-1], self.rows)
        self.assertEqual(approved["semantic"]["decisions"][-1]["object_id"], self.new)
        for key, value in self.definition.items():
            if key not in ("semantic", "match"):
                self.assertEqual(approved[key], value)
        self.assertEqual(approved["match"]["include_refs"],
                         [dict(object_id=i, version=1) for i in (self.ids[0], self.new)])

    def test_no_implicit_authority_from_catalog_or_boundary_metadata(self):
        b = self.bench()
        directory = self.deliver(b, "read_classifications", class_id=self.cid)
        self.assertTrue(directory["data"]["classes"][0]["incomplete"])
        self.inspect(b, self.new)
        reply = b.read(READ, {"class_id": self.cid, "ids": [self.ids[2], self.new]})
        self.assertEqual(reply["unseen_ids"], [self.new])
        self.assertEqual(reply["items"][0]["quote"], "河岸通行路线")
        self.assertEqual(reply["items"][0]["verdict"], "defer")
        self.assertFalse(b.accept_observation(dict(reply, name="另一个名称"))["accepted_receipts"])
        with self.assertRaises(Problem):
            b.prepare(WRITE, self.append)
        self.assertEqual(b.accept_observation(reply)["accepted_receipts"], 1)
        self.assertEqual(b.accept_observation(reply)["accepted_receipts"], 0)
        self.assertNotIn(("classification", self.cid), b.reads)
        self.assertNotIn(("object", self.ids[2]), b.reads)
        with self.assertRaises(Problem):
            b.prepare(WRITE, dict(self.append, decisions=[decision(self.ids[2])]))
        for override in ({"definition": {}}, {"definition": {"name": "私自改名"}}, {"observed_version": 2}):
            with self.subTest(override=override), self.assertRaises(Problem):
                b.prepare(WRITE, dict(self.append, **override))
        with self.assertRaises(Problem):
            b.read("compare_classifications", {"left_id": self.cid, "right_id": self._seed_class(self.definition)})
        with self.assertRaises(Problem):
            b.prepare("propose_classification", dict(definition=self.definition, target_class_id=self.cid,
                                                      observed_version=1, rationale="不能修改未读分类"))
        self.assertEqual(b.prepare(WRITE, self.append)["semantic"]["changed"], [self.new])

    def test_five_hundred_rows_allow_targeted_updates_but_never_drop_history_to_fit(self):
        b = self.bench()
        original = deepcopy(self.definition)
        rows = original["semantic"]["decisions"]
        with fx.repo.transaction(self.world):
            for n in range(100, 500):
                rows.append(dict(rows[-1], object_id=self._add(f"过河点 {n}")))
            cid = self._seed_class(original)
        ids = [d["object_id"] for d in rows[-8:]]
        view = self.deliver(b, READ, class_id=cid, ids=ids)
        self.assertEqual(view["total"], 500)
        self.assertEqual([d["object_id"] for d in view["items"]], ids)
        self.inspect(b, self.new, ids[-1])
        with self.assertRaises(Problem):
            b.prepare(WRITE, dict(self.append, target_class_id=cid))
        item = b.prepare(WRITE, dict(self.append, target_class_id=cid, decisions=[decision(ids[-1])]))
        after = item["payload"]["definition"]["semantic"]["decisions"]
        self.assertEqual(after[:-1], rows[:-1])
        self.assertEqual(after[-1]["verdict"], "include")
        self.assertEqual(fx.registry.get_class(self.world, cid, 2, 3)["definition"], original)

    def test_only_selected_old_rows_are_editable_and_stale_quote_is_never_replayed(self):
        b = self.bench()
        first, second, unselected = self.ids[1:4]
        fx.repo.update_object(self.world, first, 1, {"summary": "改走新修的浮桥。"})
        self.inspect(b, first, second, unselected)
        changed = self.deliver(b, READ, class_id=self.cid, ids=[first])["items"][0]
        self.assertTrue(changed["stale"])
        self.assertEqual(changed["quote"], "")
        self.assertEqual(changed["version"], 1)
        self.deliver(b, READ, class_id=self.cid, ids=[second])
        with self.assertRaises(Problem):
            b.prepare(WRITE, dict(self.append, decisions=[decision(unselected)]))
        with self.assertRaises(Problem):
            b.prepare(WRITE, dict(self.append, decisions=[decision(first)]))
        self.inspect(b, self.new)
        item = b.prepare(WRITE, dict(self.append, decisions=[
            decision(first, quote="新修的浮桥"), decision(second), decision(self.new)
        ]))
        after = item["payload"]["definition"]["semantic"]["decisions"]
        self.assertEqual(len(after), 101)
        self.assertEqual(after[1]["version"], 2)
        self.assertEqual(after[2]["verdict"], "include")
        self.assertEqual(after[3:100], self.rows[3:])

    def test_no_broad_scope_or_forged_ids_and_revoke_before_delivery(self):
        b = self.bench()
        retired = self._seed_class(self.definition, status="retired")
        foreign = self._seed_class(self.definition, group=4)
        rule = self._seed_class({k: v for k, v in self.definition.items() if k != "semantic"})
        for options in ({"ids": self.ids[:9]}, {"ids": [self.other]}, {"ids": [self.new] * 2},
                        {"ids": [True]}, {"ids": [0]}, {"ids": [2**53]}, {"ids": "all"},
                        {"group": 4}, {"class_id": retired}, {"class_id": foreign}, {"class_id": rule}):
            with self.subTest(options=options), self.assertRaises(Problem):
                b.read(READ, dict({"class_id": self.cid}, **options))
        reply = b.read(READ, {"class_id": self.cid})
        self.world.execute("UPDATE account_groups SET state='inactive'")
        with self.assertRaises(Problem):
            b.accept_observation(reply)
        self.assertFalse(b.boundary_reads)
        self.assertFalse(b.pending_readings)

    def test_complete_read_still_allows_updates_of_definition_after_boundary(self):
        b = self.bench()
        definition = deepcopy(self.definition)
        definition["semantic"]["decisions"] = self.rows[:2]
        cid = self._seed_class(definition)
        self.inspect(b, self.ids[1])
        self.deliver(b, READ, class_id=cid)
        rename = dict(self.append, target_class_id=cid, decisions=[decision(self.ids[1])],
                      definition={"name": "沿岸步行路线"})
        with self.assertRaises(Problem):
            b.prepare(WRITE, rename)
        self.deliver(b, "read_classifications", class_id=cid)
        item = b.prepare(WRITE, rename)
        after = item["payload"]["definition"]
        self.assertEqual(after["name"], "沿岸步行路线")
        self.assertEqual(after["semantic"]["decisions"][1]["verdict"], "include")

    def test_pending_receipt_rechecks_quote_and_account_binding(self):
        b = self.bench()
        first = self.ids[0]
        request = {"class_id": self.cid, "ids": [first]}
        reply = b.read(READ, request)
        fx.repo.update_object(self.world, first, 1, {"summary": "新资料与旧引文不同。"})
        with self.assertRaises(Problem):
            b.accept_observation(reply)
        self.assertFalse(b.boundary_reads)
        self.deliver(b, READ, **request)
        pending = b.read(READ, dict(request, ids=self.ids[1:3]))
        self.world.execute("UPDATE accounts SET subject_wxid='synthetic-change' WHERE scope_id=2")
        with self.assertRaises(Problem):
            b.accept_observation(pending)
        self.assertFalse(b.boundary_reads)
        self.assertFalse(b.pending_readings)

    def test_hidden_row_drift_rejected_on_delivery_and_after_delivery(self):
        for timing in ("delivery", "prepare"):
            b = self.bench()
            cid = self._seed_class(self.definition)
            self.inspect(b, self.new)
            reply = b.read(READ, {"class_id": cid})
            if timing == "prepare":
                b.accept_observation(reply)
            altered = deepcopy(self.definition)
            altered["semantic"]["decisions"][-1]["reason"] = "更新了另一条判断"
            self.world.execute("UPDATE semantic_class_versions SET definition_json=? WHERE class_id=?",
                               (json.dumps(altered), cid))
            with self.subTest(timing=timing), self.assertRaises(Problem):
                if timing == "delivery":
                    b.accept_observation(reply)
                else:
                    b.prepare(WRITE, dict(self.append, target_class_id=cid))

    def test_recovery_replays_the_boundary_without_granting_full_access(self):
        _, failed, initial = self.run_steps(self.read, fx.tool("inspect", id=self.new), fail_request)
        self.assertEqual(failed["status"], "failed")
        _, restored, calls = self.run_steps(fx.tool(WRITE, **self.append), fx.DONE,
                                             req=dict(REQ, recover=True, parent=failed["id"]))
        self.assertEqual(restored["status"], "completed", restored["summary"])
        replay = observation(calls[0], READ)
        self.assertNotEqual(replay["reading_receipt"], observation(initial[1], READ)["reading_receipt"])
        self.assertEqual(restored["work_items"][0]["semantic"]["changed"], [self.new])
        self.assertEqual(restored["reading_progress"]["total_objects"], 1)
        self.assertFalse(self.world.execute("SELECT 1 FROM proposals").fetchone())

    def test_compacted_before_delivery_never_grants_a_boundary(self):
        _, failed, _ = self.run_steps(self.read, fx.tool("inspect", id=self.new), fail_request)
        with patch.object(session, "_MAX_HISTORY", 1):
            _, job, calls = self.run_steps(fx.tool(WRITE, **self.append), fx.DONE,
                                           req=dict(REQ, recover=True, parent=failed["id"]))
        self.assertIsNone(observation(calls[0], READ))
        self.assertFalse(job.get("work_items"))
        self.assertTrue(observation(calls[-1], WRITE)["refused"])


if __name__ == "__main__":
    unittest.main()
