"""Trusted task inputs through the existing executor, ledger, recovery and view."""
from __future__ import annotations
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(ROOT / "tests" / "ontology"), str(Path(__file__).parent)]
import test_reorg_workspace as fixture
from wxbot_studio.curator import inventory, rule_trial, evidence_tools, views, task_workbench
from wxbot_studio.curator.program_context import AnalysisContext
from wxbot_studio.curator.program_inputs import prepare_program_call, ProgramInputError
from wxbot_studio.curator.program_dispatch import run_registered
from wxbot_studio.curator.program_ledger import ProgramReceiptStore
from wxbot_studio.curator.program_recovery import restore_program_result, stable_program_digest, ProgramRecoveryRefused
from wxbot_studio.curator.program_runtime import CancelToken
from wxbot_studio.curator.program_view import program_receipts
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index

BUCKET = "c" * 64


class ProgramContextTests(unittest.TestCase):
    _entity = fixture.ReorgWorkspaceTests._entity
    _plan = fixture.ReorgWorkspaceTests._plan
    setUp = fixture.ReorgWorkspaceTests.setUp
    tearDown = fixture.ReorgWorkspaceTests.tearDown

    def context(self):
        context = AnalysisContext(self.conn, None, self.scope)
        inv = inventory.Inventory(self.conn, self.scope)
        handles = []
        for oid in (self.keep, self.absorb):
            handles.extend(context.observe_object(inv.inspect(oid)))
        return context, inv, handles

    def request(self, handle, **params):
        return {"program": handle["program"], "version": "1.0.0", "purpose": "核对任务材料",
                "refs": [handle["ref"]], "params": params}

    def execute(self, context, handle, *, job="analysis-parent", **params):
        request = self.request(handle, **params)
        store = ProgramReceiptStore(self.tmp / "world.db")
        outcome = run_registered(store, BUCKET, job, {}, request, recheck=lambda _: True, analysis_context=context)
        self.assertTrue(outcome["ok"], outcome)
        return store, request, outcome

    def test_provenance_has_server_baseline_and_source_changes_are_real_differences(self):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at) VALUES('private-source',?,'不应出现在程序回执的原文',1,?)", (self.group, fixture.TS))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,'private-source','evidence',?)", (self.keep, fixture.TS))
        context, _, handles = self.context()
        self.conn.execute("UPDATE messages SET content='已变化的原文',ts_ms=2 WHERE msg_uid='private-source'")
        store, request, outcome = self.execute(context, handles[0])
        self.assertEqual(outcome["output"]["summary"]["changed_count"], 1)
        self.assertNotIn("private-source", json.dumps(outcome))
        self.assertNotIn("原文", json.dumps(outcome, ensure_ascii=False))
        page = program_receipts(self.tmp / "world.db", BUCKET, "analysis-parent")
        self.assertEqual(page["items"][0]["public_args"]["analysis"]["label_source"], "server_baseline")
        self.assertEqual(page["items"][0]["input_refs"], request["refs"])

    def test_actual_rule_trial_labels_are_marked_and_unsupported_semantics_not_mapped(self):
        context, inv, _ = self.context()
        args = {"match": {"any": ["旧摘要"]}, "should_include": [self.keep], "should_exclude": [self.absorb]}
        trial = rule_trial.call(inv, args, {self.keep, self.absorb})
        handles = context.observe_rule_trial(args, trial)
        self.assertEqual(handles[0]["label_source"], "model_proposed")
        _, _, outcome = self.execute(context, handles[0])
        self.assertEqual(outcome["output"]["summary"]["sample_count"], 2)
        self.assertEqual(outcome["output"]["rules"][0]["counts"], {"tp": 1, "fp": 0, "tn": 1, "fn": 0})
        self.assertEqual(context.observe_rule_trial({**args, "match": {"any": ["旧摘要"], "kinds": ["entity"]}}, trial), [])
        supplied = [{"id": self.keep, "expected": True}, {"id": self.absorb, "expected": False}]
        self.assertEqual(context.observe_rule_trial(args, trial, operator_samples=supplied)[0]["label_source"], "operator")
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (self.keep,))
        context.observe_object(inventory.Inventory(self.conn, self.scope).inspect(self.keep))
        with self.assertRaises(ProgramInputError):
            prepare_program_call({}, self.request(handles[0]), analysis_context=context)

    def test_changeset_uses_real_candidate_and_domain_revalidation(self):
        context, _, _ = self.context()
        wb = task_workbench.Workbench(self.conn, None, self.scope, allowed_uids=set(), task_id="real-task")
        for oid in (self.keep, self.absorb): wb.observe_object(oid, 1)
        raw = self._plan(resolved=True)
        item = wb.prepare("propose_reorganization", {k: raw[k] for k in ("title", "rationale", "operations")})
        handles = context.observe_work_item(item)
        self.assertEqual(len(handles), 1)
        _, _, outcome = self.execute(context, handles[0])
        self.assertTrue(outcome["output"]["ok"])
        self.assertEqual(outcome["output"]["preview"]["archived_objects"], [self.absorb])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.conn.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.keep,))
        with self.assertRaises(ValueError): prepare_program_call({}, self.request(handles[0]), analysis_context=context)

    def test_actual_retrieval_order_is_bound_and_unscored_cannot_be_run(self):
        context, inv, _ = self.context()
        index = db.connect(self.tmp / "index.db")
        schema_index.init(index)
        try:
            for item in indexer.list_objects(self.conn):
                header, body = indexer.compose_object_text(item["object_type"], item)
                indexer.write_object_chunks(index, object_id=item["object_id"], scope_id=item["scope_id"], header=header, body=body, source_version=item["source_version"])
            args = {"target": self.keep, "positives": ["工作稿保留旧摘要"], "negatives": ["今晚吃什么"], "draft_view": "工作稿"}
            categories = [{"name": "工作稿", "view": views.normalize({"name": "工作稿", "match": {"any": ["工作稿"]}})}]
            outcome = evidence_tools.test_retrieval(inv, index, args, {self.keep}, categories, None, None)
            handles = context.observe_retrieval_trial(args, outcome)
            self.assertEqual(len(handles), 1, outcome)
            prepared = prepare_program_call({}, self.request(handles[0], k=3), analysis_context=context)
            self.assertEqual(prepared.call.input["cases"][0]["baseline"], ["o:" + str(r["id"]) for r in outcome["cases"][0]["baseline"]["first"]])
            self.execute(context, handles[0], k=3)
            self.assertEqual(context.observe_retrieval_trial(args, {"status": "unavailable", "cases": []}), [])
            with self.assertRaises(ProgramInputError): prepare_program_call({}, self.request(handles[0], k=13), analysis_context=context)
        finally:
            index.close()

    def test_model_raw_inputs_wrong_handle_program_scope_and_version_are_rejected(self):
        context, _, handles = self.context()
        request = self.request(handles[0])
        for patch in ({"expected": []}, {"raw": {}}, {"scope": 3}, {"params": {"observed": []}}, {"version": "9.9.9"}, {"refs": ["m1"]}, {"program": "rules.trial"}):
            with self.assertRaises(ProgramInputError): prepare_program_call({}, {**request, **patch}, analysis_context=context)
        with self.assertRaises(ProgramInputError): prepare_program_call({}, request, analysis_context={"raw": "forged"})
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=?", (self.acct,))
        with self.assertRaises(ValueError): prepare_program_call({}, request, analysis_context=context)

    def test_recovery_reads_same_receipt_and_rejects_changed_baseline(self):
        context, _, handles = self.context()
        store, request, outcome = self.execute(context, handles[0])
        operation = {"tool": "run_program", "arguments": request, "references": request["refs"], "op_key": outcome["op_key"],
                     "digest": stable_program_digest(outcome), "result_digest": stable_program_digest(outcome)}
        replay, _, restored_handles = self.context()
        self.assertEqual(restored_handles[0]["ref"], handles[0]["ref"])
        restored = restore_program_result(store, BUCKET, ["analysis-parent"], {}, operation, analysis_context=replay)
        self.assertEqual(stable_program_digest(restored), stable_program_digest(outcome))
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (self.keep,))
        with self.assertRaises(ProgramRecoveryRefused): restore_program_result(store, BUCKET, ["analysis-parent"], {}, operation, analysis_context=replay)

    def test_cancelled_program_leaves_no_output_and_truncated_inspect_gives_no_handle(self):
        context, inv, handles = self.context()
        token = CancelToken(); token.cancel("test")
        store = ProgramReceiptStore(self.tmp / "world.db")
        result = run_registered(store, BUCKET, "cancel", {}, self.request(handles[0]), recheck=lambda _: True, cancel_token=token, analysis_context=context)
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNone(result["output"])
        self.assertEqual(context.observe_object({**inv.inspect(self.keep), "truncated": True}), [])


if __name__ == "__main__": unittest.main()
