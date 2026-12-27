"""Four analysis programs through the real persistent Manual/runner investigation."""
from __future__ import annotations
import json
import sys
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]
from test_govern_workbench_flow import fixture, scripted, launch, tool, DONE, REQ, SCOPE
from wxbot_studio.curator import manual, view_store, views
from wxbot_studio.curator import program_dispatch
from wxbot_studio.curator.program_runtime import CancelToken
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import Journal, binding
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db


def program_step(program, **params):
    """Choose only an actual returned server handle, including in browser scripts."""
    def choose(messages):
        found = []
        for message in messages:
            text = message.get("content", "")
            marker = '"program_inputs":'
            start = 0
            while (at := text.find(marker, start)) >= 0:
                start = at + len(marker)
                try:
                    refs, _ = json.JSONDecoder().raw_decode(text[start:].lstrip())
                except ValueError:
                    continue
                found.extend(r for r in refs if r.get("program") == program)
        if not found:
            raise AssertionError("No actual server input for " + program)
        return tool("run_program", program=program, version="1.0.0", purpose="核对已读任务材料",
                    refs=[found[-1]["ref"]], params=params)
    return choose


def analysis_steps(program, cfg, world, keep, absorb):
    if program == "provenance.reconcile":
        return [tool("inspect", id=keep), program_step(program)]
    if program == "rules.trial":
        return [tool("inspect_many", ids=[keep, absorb]),
            tool("test_view", match={"any": ["负责人甲"]}, should_include=[keep], should_exclude=[absorb]),
            program_step(program)]
    if program == "changeset.verify":
        # The supported projection explicitly excludes source/alias/relation operations.
        first = repo.create_object(world, "entity", 3, {"canonical_name": "候选甲", "entity_type": "concept", "domain": "研发", "summary": "同一知识"})
        second = repo.create_object(world, "entity", 3, {"canonical_name": "候选乙", "entity_type": "concept", "domain": "研发", "summary": "同一知识"})
        return [tool("inspect_many", ids=[first, second]),
            tool("propose_reorganization", title="候选合并", rationale="同类知识的重复条目", evidence_msg_uids=["m3"],
                 operations=[{"op_id": "merge", "type": "merge", "retain": {"object_id": first, "expected_version": 1},
                 "absorb": [{"object_id": second, "expected_version": 1}],
                 "field_resolutions": [{"field": "canonical_name", "strategy": "retain"}]}]),
            program_step(program)]
    if program == "retrieval.compare":
        with closing(db.connect(cfg.path("paths.index_db"))) as index:
            for item in indexer.list_objects(world):
                header, body = indexer.compose_object_text(item["object_type"], item)
                indexer.write_object_chunks(index, object_id=item["object_id"], scope_id=item["scope_id"], header=header, body=body, source_version=item["source_version"])
        scope = authorize(world, 2, 3)
        saved = view_store.save(Journal(cfg.path("paths.world_db")), binding(world, scope), "", 0,
                                views.normalize({"name": "交接材料", "match": {"any": ["交接"]}}))
        return [tool("inspect", id=keep), tool("read_view", **saved),
            tool("test_retrieval", target=keep, view=saved, positives=["交接负责人甲是谁", "发布交接说明"], negatives=["今晚吃什么"]),
            program_step(program, k=5)]
    raise AssertionError(program)


PROGRAMS = ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare")


class GovernAnalysisFlow(unittest.TestCase):
    def run_program(self, program, *, fail=False, cancel=False):
        with fixture(approved_template=False) as (cfg, world, keep, absorb, _):
            steps = analysis_steps(program, cfg, world, keep, absorb)
            def model_failure(_): raise RuntimeError("isolated model failure after program")
            llm = scripted(*steps, model_failure if fail else DONE)
            service = manual.Manual(cfg, llm=llm, spawn=lambda fn: fn())
            counts = {name: world.execute("SELECT count(*) FROM " + name).fetchone()[0] for name in ("proposals", "reorg_changesets", "audit_logs", "outbox_events")}
            def cancelled(*args, **kwargs):
                token = CancelToken(); token.cancel("isolated cancellation")
                return program_dispatch.run_registered(*args, **{**kwargs, "cancel_token": token})
            with (patch("wxbot_studio.curator.investigation.run_registered", side_effect=cancelled) if cancel else nullcontext()):
                job = launch(service)
            self.assertEqual(job["status"], "failed" if fail or cancel else "completed", job)
            receipts = job["program_receipts"]["items"]
            self.assertEqual(len(receipts), 1, job)
            self.assertEqual(receipts[0]["program"], program)
            self.assertEqual(receipts[0]["state"], "cancelled" if cancel else "completed", receipts)
            if cancel:
                self.assertIsNone(receipts[0]["output"])
                self.assertEqual(llm.calls, len(steps), "Cancellation must stop the next model call")
            else:
                self.assertIsNotNone(receipts[0]["output"])
            self.assertTrue(receipts[0]["public_args"]["analysis"]["limitations"])
            self.assertTrue(any('"program_inputs"' in str(m) for m in llm.messages[1:]))
            self.assertEqual(counts, {name: world.execute("SELECT count(*) FROM " + name).fetchone()[0] for name in counts})
            if fail:
                service.llm = scripted(DONE)
                with patch("wxbot_studio.curator.investigation.run_registered", side_effect=AssertionError("completed programs must not rerun")):
                    resumed = launch(service, dict(REQ, recover=True, parent=job["id"]))
                self.assertEqual(resumed["status"], "completed", resumed)
                self.assertEqual(service.llm.calls, 1)
                self.assertIn(receipts[0]["op_key"], str(service.llm.messages[0]))

    def test_provenance_from_actual_task_read(self): self.run_program("provenance.reconcile")
    def test_rules_from_actual_task_trial(self): self.run_program("rules.trial")
    def test_changeset_from_actual_task_work_item(self): self.run_program("changeset.verify")
    def test_retrieval_from_actual_task_rankings(self): self.run_program("retrieval.compare")
    def test_all_four_recover_from_receipts_without_executor(self):
        for program in PROGRAMS:
            with self.subTest(program=program): self.run_program(program, fail=True)

    def test_all_four_cancel_without_output_or_next_model_call(self):
        for program in PROGRAMS:
            with self.subTest(program=program): self.run_program(program, cancel=True)


if __name__ == "__main__": unittest.main()
