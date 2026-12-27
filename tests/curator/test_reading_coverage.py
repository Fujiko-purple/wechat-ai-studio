"""Actual delivered long-text ranges confer authority only after complete reading."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(Path(__file__).parent)]
import test_agent_programs as fx
import test_task_workbench as helpers
from wxbot_studio.curator import reading_coverage as cov, task_workbench as wb
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator import task_reorganization, reorganization_store
from wxbot_studio.curator.program_context import AnalysisContext
from wxbot_studio.curator.program_inputs import ProgramInputError, prepare_program_call
from wxbot_studio.ontology import repo


class CoverageTest(unittest.TestCase):
    def environment(self):
        ctx = fx._env()
        env = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        fx._add_message(env.conn, env.group, "u1", "合成证据：资料整理需要核对完整原文")
        return env

    def bench(self, env, task="long-reading"):
        return wb.Workbench(env.conn, None, env.scope, allowed_uids={"u1"}, task_id=task, defer_observation=True)

    def entity(self, env, name="长资料", **fields):
        return repo.create_object(env.conn, scope_id=env.group, object_type="entity",
            fields={"canonical_name": name, "entity_type": "concept", **fields})

    def deliver_all(self, b, kind, ident, *, field=None):
        outputs = []
        for _ in range(300):
            progress = b.reading_progress()["objects"]
            own = next((r for r in progress if r["kind"] == kind and r["id"] == ident), None)
            if own is not None and own["complete"]:
                return outputs
            args = {"kind": kind, "id": ident, "limit": 1800}
            if field is not None:
                args["field"] = field
            out = b.read("read_material", args)
            self.assertLessEqual(len(wb._dump(out)), 7000)
            ack = b.accept_observation(copy.deepcopy(out))
            self.assertEqual(ack["accepted_receipts"], 1)
            outputs.append(out)
        self.fail("Long material did not terminate")

    def test_ranges_are_half_open_idempotent_and_empty_requires_delivery(self):
        intervals = cov.merge_intervals([[5, 10], [15, 20]], 8, 17)
        self.assertEqual(intervals, [[5, 20]])
        status = cov.coverage_status(30, intervals)
        self.assertEqual((status["read_chars"], status["missing"], status["next_offset"]), (15, [[0, 5], [20, 30]], 0))
        self.assertFalse(cov.coverage_status(0, [])["complete"])
        self.assertTrue(cov.coverage_status(0, [], empty_seen=True)["complete"])
        with self.assertRaises(ValueError): cov.coverage_status(3, [[0, 4]])

    def test_no_grant_before_actual_observation_and_partial_or_forged_ignored(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="完整的短资料")
        out = b.stage_object_inspection(Inventory(env.conn, env.scope).inspect(oid))
        self.assertEqual(b.reads, {})
        clipped = copy.deepcopy(out); clipped["fields"]["summary"] = "节选"
        self.assertEqual(b.accept_observation(clipped)["accepted_receipts"], 0)
        forged = copy.deepcopy(out); forged["reading_receipt"] = "not-server-issued"
        self.assertEqual(b.accept_observation(forged)["accepted_receipts"], 0)
        self.assertEqual(b.reads, {})
        ack = b.accept_observation(out)
        self.assertEqual(ack["accepted_receipts"], 1)
        self.assertEqual(ack["completed_objects"][0]["id"], oid)
        self.assertEqual(ack["completed_objects"][0]["fields"]["summary"], "完整的短资料")
        self.assertIn(("object", oid), b.reads)
        self.assertEqual(b.accept_observation(out)["accepted_receipts"], 0)
        with self.assertRaises(Problem): b.observe_object(oid, 1)

    def test_candidate_handles_are_visible_without_pre_delivery_authority(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="短资料")
        out = b.stage_object_inspection(Inventory(env.conn, env.scope).inspect(oid))
        before = copy.deepcopy([b.reads, b.coverage.entries, b.pending_readings])
        changes = env.conn.total_changes
        projected = b.preview_completed_objects(out)
        self.assertEqual([row["id"] for row in projected], [oid])
        self.assertEqual(before, [b.reads, b.coverage.entries, b.pending_readings])
        self.assertEqual(env.conn.total_changes, changes)
        candidate_context = AnalysisContext(env.conn, None, env.scope)
        refs = candidate_context.observe_object(projected[0])
        self.assertEqual(len(refs), 1)
        attached = b.attach_reading_metadata(out, {"program_inputs": refs})
        self.assertNotEqual(attached["reading_receipt"], out["reading_receipt"])
        self.assertEqual(attached["program_inputs"], refs)
        self.assertEqual(b.reads, {})
        actual = AnalysisContext(env.conn, None, env.scope)
        request = {"program": refs[0]["program"], "version": "1.0.0", "purpose": "核对已读材料",
                   "refs": [refs[0]["ref"]], "params": {}}
        with self.assertRaises(ProgramInputError): prepare_program_call({}, request, analysis_context=actual)
        self.assertEqual(b.accept_observation(out)["accepted_receipts"], 0)
        ack = b.accept_observation(attached)
        actual_refs = actual.observe_object(ack["completed_objects"][0])
        self.assertEqual(actual_refs, refs)
        prepare_program_call({}, request, analysis_context=actual)

    def test_projection_includes_complete_rereads_and_cannot_override_payload(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="短资料")
        self.deliver_all(b, "object", oid)
        out = b.stage_object_inspection(Inventory(env.conn, env.scope).inspect(oid))
        self.assertEqual([r["id"] for r in b.preview_completed_objects(out)], [oid])
        before = copy.deepcopy([b.reads, b.coverage.entries, b.pending_readings])
        for metadata in ({"fields": {"summary": "替换正文"}}, {"program_inputs": [{"ref": "forged"}]},
                         {"program_inputs": [], "reading_receipt": "replace"}):
            with self.subTest(metadata=metadata), self.assertRaises(Problem):
                b.attach_reading_metadata(out, metadata)
        tampered = copy.deepcopy(out); tampered["fields"]["summary"] = "不同正文"
        with self.assertRaises(Problem): b.preview_completed_objects(tampered)
        with self.assertRaises(Problem): b.attach_reading_metadata(tampered, {"program_inputs": []})
        self.assertEqual(before, [b.reads, b.coverage.entries, b.pending_readings])
        pending = b.read("read_material", {"kind": "object", "id": oid})
        self.assertEqual([r["id"] for r in b.preview_completed_objects(pending)], [oid])

    def test_large_multifield_material_missing_last_page_does_not_grant(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="甲" * 6000, detail="乙" * 4800)
        initial = b.stage_object_inspection(Inventory(env.conn, env.scope).inspect(oid))
        self.assertTrue(initial["truncated"])
        self.assertNotIn("reading_receipt", initial)
        out = b.read("read_material", {"kind": "object", "id": oid, "field": "detail", "offset": 3600, "limit": 1800})
        self.assertIsNone(out["next_offset"])
        b.accept_observation(out)
        self.assertNotIn(("object", oid), b.reads)
        before = b.reading_progress()["objects"][0]["covered_chars"]
        b.accept_observation(b.read("read_material", {"kind": "object", "id": oid, "field": "detail", "offset": 3600, "limit": 1800}))
        self.assertEqual(b.reading_progress()["objects"][0]["covered_chars"], before)
        for offset in (1800, 0):
            b.accept_observation(b.read("read_material", {"kind": "object", "id": oid, "field": "detail", "offset": offset, "limit": 1800}))
        for offset in (0, 1800, 3600):
            b.accept_observation(b.read("read_material", {"kind": "object", "id": oid, "field": "summary", "offset": offset, "limit": 1800}))
        self.assertNotIn(("object", oid), b.reads)
        b.accept_observation(b.read("read_material", {"kind": "object", "id": oid, "field": "summary", "offset": 5400, "limit": 1800}))
        self.assertEqual(b.reading_progress()["complete_objects"], 1)
        self.assertIn(("object", oid), b.reads)

    def test_version_or_source_mutation_invalidates_cumulative_read(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="甲" * 7000)
        first = b.read("read_material", {"kind": "object", "id": oid, "field": "summary"})
        b.accept_observation(first)
        repo.update_object(env.conn, oid, expected_version=1, fields={"summary": "乙" * 7000}, scope_set=env.scope)
        self.assertEqual(b.reading_progress()["objects"][0]["status"], "invalidated")
        with self.assertRaises(Problem):
            b.read("read_material", {"kind": "object", "id": oid, "field": "summary", "version": 1, "offset": 1600})
        self.deliver_all(b, "object", oid)
        self.assertEqual(b.reads[("object", oid)]["version"], 2)
        env.conn.execute("UPDATE entities SET detail='未升级版本的外部更正' WHERE object_id=?", (oid,))
        self.assertEqual(b.reading_progress()["objects"][0]["status"], "invalidated")
        self.assertNotIn(("object", oid), b.reads)

    def test_change_between_generation_and_delivery_is_rejected(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="甲" * 7000)
        out = b.read("read_material", {"kind": "object", "id": oid})
        env.conn.execute("UPDATE entities SET detail='修改' WHERE object_id=?", (oid,))
        with self.assertRaises(Problem): b.accept_observation(out)
        self.assertNotIn(("object", oid), b.reads)

    def test_redacted_field_never_leaks_fragment_or_grants_complete(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="正文" * 1000 + " api_key=not-a-real-key " + "后文" * 1000)
        with self.assertRaises(Problem):
            b.read("read_material", {"kind": "object", "id": oid, "field": "summary", "offset": 2005})
        self.assertNotIn(("object", oid), b.reads)

    def test_long_chapter_reads_all_original_text_and_summary(self):
        env = self.environment(); b = self.bench(env)
        work = repo.create_object(env.conn, "work", env.group, {"title": "合成故事"})
        text = "第一个角色停下脚步，重新核对前文。\n" * 6500
        oid = repo.create_object(env.conn, "chapter", env.group,
            {"work_object_id": work, "title": "长章节", "content": text, "chapter_summary": "这是摘要，不替代正文"})
        pages = self.deliver_all(b, "object", oid)
        content = "".join(p["text"] for p in pages if p["field"] == "content")
        self.assertEqual(content, text)
        self.assertGreater(len(content), 100000)
        state = b.reading_progress()["objects"][0]
        self.assertTrue(state["complete"])
        self.assertTrue(all(f["complete"] for f in state["fields"]))

    def test_global_material_complete_remains_read_only_and_other_group_denied(self):
        env = self.environment(); b = self.bench(env)
        oid = repo.create_object(env.conn, "entity", env.gid,
            {"canonical_name": "公共资料", "entity_type": "concept", "summary": "公共长文" * 1800})
        self.deliver_all(b, "object", oid)
        row = b.reading_progress()["objects"][0]
        self.assertTrue(row["complete"])
        self.assertTrue(row["read_only"])
        self.assertNotIn(("object", oid), b.reads)
        saved = b.export_reading_state()
        restored = self.bench(env); restored.restore_reading_state(saved)
        self.assertNotIn(("object", oid), restored.reads)
        other = repo.create_object(env.conn, "entity", env.other,
            {"canonical_name": "别群资料", "entity_type": "concept", "summary": "不可读"})
        with self.assertRaises(Problem): b.read("read_material", {"kind": "object", "id": other})
        member = repo.create_object(env.conn, "member", env.gid, {"display_name": "合成成员"})
        with self.assertRaises(Problem): b.read("read_material", {"kind": "object", "id": member})

    def test_linked_source_change_invalidates_even_without_version_increment(self):
        env = self.environment(); b = self.bench(env)
        oid = self.entity(env, summary="已读资料")
        self.deliver_all(b, "object", oid)
        env.conn.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)", (oid, "u1", fx.TS))
        self.assertEqual(b.reading_progress()["objects"][0]["status"], "invalidated")
        self.assertNotIn(("object", oid), b.reads)

    def test_long_complete_read_then_human_handoff_reuses_reorganization(self):
        env = self.environment(); helpers.run_row(env); b = self.bench(env, fx.RUN)
        keep = self.entity(env, name="资料保留", summary="甲" * 8200)
        absorb = self.entity(env, name="资料补充", summary="乙" * 8600)
        args = {"title": "长资料合并建议", "rationale": "完整核对后保留原资料", "operations": [
            {"op_id": "merge1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
             "absorb": [{"object_id": absorb, "expected_version": 1}],
             "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                   {"field": "summary", "strategy": "retain"}]}]}
        self.deliver_all(b, "object", keep)
        with self.assertRaises((Problem, task_reorganization.CandidateError)):
            b.prepare("propose_reorganization", args)
        self.deliver_all(b, "object", absorb)
        before = env.conn.total_changes
        item = b.prepare("propose_reorganization", args)
        self.assertEqual(env.conn.total_changes, before)
        preview = wb.preview_item(env.conn, None, env.scope, item)
        self.assertEqual(preview["item"]["kind"], "reorganization")
        result = helpers.submit(env, item)
        self.assertEqual(env.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        draft = reorganization_store.get_changeset(env.conn, env.scope, result["draft_id"])
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(repo.get_object(env.conn, absorb)["status"], "active")

    def test_long_classification_definition_is_not_a_summary_authority(self):
        env = self.environment(); helpers.run_row(env)
        plain = helpers.bench(env)
        definition = copy.deepcopy(fx.CLASS_DEF)
        definition["positive_examples"] = [str(i) + "如何核对交接" * 65 for i in range(12)]
        item = plain.prepare("propose_classification", {"definition": definition, "rationale": "丰富适用例子"})
        helpers.approve(env, helpers.submit(env, item, review=helpers.REVIEW)["proposal_id"])
        cid = env.conn.execute("SELECT class_id FROM semantic_classes").fetchone()[0]
        b = self.bench(env, fx.RUN)
        listed = b.read("read_classifications", {"class_id": cid})
        self.assertTrue(listed["data"]["classes"][0]["incomplete"])
        b.accept_observation(listed)
        with self.assertRaises(Problem):
            b.prepare("suggest_classification_change", {"class_id": cid, "mode": "retire", "observed_version": 1, "rationale": "尚未读完"})
        self.deliver_all(b, "classification", cid)
        retired = b.prepare("suggest_classification_change", {"class_id": cid, "mode": "retire", "observed_version": 1, "rationale": "人工待核对"})
        self.assertEqual(retired["action"], "retire")

    def test_restore_rechecks_scope_version_and_task_ancestry(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, summary="甲" * 7000)
        b.accept_observation(b.read("read_material", {"kind": "object", "id": oid, "field": "summary"}))
        saved = b.export_reading_state()
        self.assertNotIn("甲" * 20, json.dumps(saved, ensure_ascii=False))
        child = self.bench(env, "child")
        with self.assertRaises(Problem): child.restore_reading_state(saved)
        child.restore_reading_state(saved, allowed_task_ids=["parent"])
        self.assertEqual(child.reading_progress(), b.reading_progress())
        self.deliver_all(child, "object", oid)
        env.conn.execute("UPDATE entities SET detail='变动' WHERE object_id=?", (oid,))
        again = self.bench(env, "child")
        again.restore_reading_state(saved, allowed_task_ids=["parent"])
        self.assertEqual(again.reading_progress()["complete_objects"], 0)
        self.assertEqual(again.reads, {})
        env.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=?", (env.acct,))
        with self.assertRaises(Problem): child.export_reading_state()

    def test_formal_template_large_definition_and_structured_record(self):
        env = self.environment(); helpers.run_row(env)
        plain = helpers.bench(env)
        definition = {"schema_version": 1, "name": "长文记录格式", "description": "合成阅读验证" * 150,
                      "fields": [{"name": "note" + str(i), "label": "完整原文片段" + str(i), "type": "text", "required": True,
                                  "constraints": {"max_len": 20000}} for i in range(40)]}
        item = plain.prepare("propose_field_template", {"definition": definition, "rationale": "结构化长文"})
        helpers.approve(env, helpers.submit(env, item)["proposal_id"])
        tid = env.conn.execute("SELECT template_id FROM field_templates").fetchone()[0]
        b = self.bench(env, fx.RUN)
        result = b.read("read_field_templates", {"template_id": tid})
        self.assertTrue(result["data"]["templates"][0]["incomplete"])
        b.accept_observation(result)
        self.assertEqual(b.reads, {})
        pieces = self.deliver_all(b, "field_template", tid)
        full = "".join(p["text"] for p in pieces if p["field"] == "definition")
        self.assertEqual(len(json.loads(full)["fields"]), 40)
        self.assertIn(("field_template", tid), b.reads)
        values = {"note" + str(i): ("章节\n完整引文\"" * 900 if i == 0 else "段落") for i in range(40)}
        item = b.prepare("propose_record", {"mode": "create", "template_id": tid, "template_version": 1,
            "title": "长文材料", "summary": "摘要不代替正文", "values": values, "rationale": "保留完整值", "evidence_msg_uids": ["u1"]})
        helpers.approve(env, helpers.submit(env, item)["proposal_id"])
        rid = env.conn.execute("SELECT object_id FROM records").fetchone()[0]
        record_pages = self.deliver_all(b, "object", rid)
        literal = "".join(p["text"] for p in record_pages if p["field"] == "values")
        self.assertEqual(json.loads(literal), values)
        self.assertIn(("object", rid), b.reads)


if __name__ == "__main__":
    unittest.main()
