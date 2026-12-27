"""Page API -> Manual -> runner -> investigation, using only temporary synthetic stores."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval"), str(Path(__file__).parent)]
from governance import BASE, MODEL, sample
from test_agent_programs import CLASS_DEF, TEMPLATE_DEF
from wxbot_studio.curator import manual
from wxbot_studio.curator import reorganization_store
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import binding, dumps
from wxbot_studio.ontology import approval, repo, reorganization
from wxbot_studio.ontology.classification_registry import ClassificationError

SCOPE = {"account": 2, "room": 3}
REQ = dict(BASE, model=MODEL, depth="extended", task="核对正式分类、模板、记录和重组工作稿")
DONE = {"done": True, "summary": "已准备工作稿，尚未送审。"}
REVIEW = {"confirmed": True, "positive_example": "交接清单怎样核对", "negative_example": "晚饭吃什么"}


def tool(name, **arguments):
    return {"tool": name, "arguments": arguments}


def scripted(*outputs):
    def llm(messages):
        llm.messages.append(copy.deepcopy(messages))
        result = outputs[llm.calls] if llm.calls < len(outputs) else DONE
        llm.calls += 1
        if callable(result):
            result = result(messages)
        return {"content": json.dumps(result, ensure_ascii=False), "usage": {"total_tokens": 100}}
    llm.calls, llm.messages = 0, []
    return llm


def launch(service, request=REQ):
    preview = service.request("preview", request)
    job = service.request("start", dict(request, token=preview["token"], consent=True))
    return service.request("detail", dict(SCOPE, **job))


def submit(service, job, item, **extra):
    body = dict(SCOPE, id=job["id"], item_id=item["id"])
    preview = service.request("work_preview", body)
    return service.request("work_submit", dict(body, token=preview["token"], confirmed=True, review=REVIEW, **extra))


def template_step(name="研发交接记录"):
    definition = copy.deepcopy(TEMPLATE_DEF)
    definition["name"] = name
    return tool("propose_field_template", definition=definition,
                rationale="统一已经确认的交接字段", evidence_msg_uids=["m3"])


def four_steps(keep, absorb, tid=1):
    return [
        tool("read_classifications"), tool("read_field_templates"), tool("read_records"),
        tool("propose_classification", definition=CLASS_DEF, rationale="组织交接知识", evidence_msg_uids=["m3"]),
        template_step("第二组交接模板"),
        tool("propose_record", mode="create", template_id=tid, template_version=1,
             title="周四发布交接", summary="甲已核对发布步骤", values={"owner": "甲", "verified": True, "status": "已核对"},
             rationale="保留已确认交接信息", evidence_msg_uids=["m3"]),
        tool("inspect_many", ids=[keep, absorb]),
        tool("propose_reorganization", title="合并两份交接说明", rationale="同一交接约定分散在两条知识",
             evidence_msg_uids=["m3"], operations=[{"op_id": "merge1", "type": "merge",
                 "retain": {"object_id": keep, "expected_version": 1},
                 "absorb": [{"object_id": absorb, "expected_version": 1}],
                 "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                       {"field": "summary", "strategy": "retain"}]}]), DONE,
    ]


@contextmanager
def fixture(*, approved_template=True):
    with sample() as (cfg, world):
        keep = repo.create_object(world, "entity", 3, {"canonical_name": "交接说明甲", "entity_type": "procedure", "domain": "研发", "summary": "交接负责人甲"})
        absorb = repo.create_object(world, "entity", 3, {"canonical_name": "交接说明乙", "entity_type": "procedure", "domain": "研发", "summary": "发布交接已核对"})
        for oid, uid in ((keep, "m1"), (absorb, "m2")):
            world.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence','2026-12-08T00:00:00Z')", (oid, uid))
        first = None
        if approved_template:
            service = manual.Manual(cfg, llm=scripted(template_step(), DONE), spawn=lambda fn: fn())
            first = launch(service, dict(REQ, task="先准备正式交接模板"))
            assert first["status"] == "completed", first
            result = submit(service, first, first["work_items"][0])
            outcome = approval.approve(world, result["proposal_id"], actor_id="owner", allowed_scope_ids=[1, 2, 3])
            assert outcome.ok, outcome
        yield cfg, world, keep, absorb, first


class GovernWorkbenchFlow(unittest.TestCase):
    def test_four_types_from_manual_through_real_investigation_and_human_boundary(self):
        with fixture() as (cfg, world, keep, absorb, first):
            llm = scripted(*four_steps(keep, absorb))
            service = manual.Manual(cfg, llm=llm, spawn=lambda fn: fn())
            before = world.total_changes
            job = launch(service, dict(REQ, parent=first["id"]))
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual([i["kind"] for i in job["work_items"]], ["classification", "field_template", "record", "reorganization"])
            self.assertEqual(before, world.total_changes)
            self.assertEqual(world.execute("SELECT count(*) FROM proposals WHERE review_status='pending'").fetchone()[0], 0)
            self.assertTrue(any("read_field_templates" in str(messages) and "负责人" in str(messages) for messages in llm.messages[2:]))
            self.assertTrue(all("payload" not in item and item["evidence"][0]["text"] for item in job["work_items"]))
            proposals = []
            for item in job["work_items"]:
                receipt = submit(service, job, item)
                retry = service.request("work_submit", dict(SCOPE, id=job["id"], item_id=item["id"]))
                self.assertEqual(receipt, retry)
                if item["kind"] == "reorganization":
                    self.assertTrue(receipt["draft_id"])
                    self.assertEqual(receipt["status"], "draft")
                else:
                    proposals.append(receipt["proposal_id"])
            for pid in proposals:
                self.assertTrue(approval.approve(world, pid, actor_id="owner", allowed_scope_ids=[1, 2, 3]).ok)
            detail = service.request("detail", dict(SCOPE, id=job["id"]))
            self.assertEqual([i["status"] for i in detail["work_items"]], ["approved", "approved", "approved", "draft"])
            self.assertEqual(world.execute("SELECT count(*) FROM records").fetchone()[0], 1)
            self.assertEqual(world.execute("SELECT count(*) FROM semantic_classes").fetchone()[0], 1)
            self.assertEqual(world.execute("SELECT count(*) FROM reorg_changesets").fetchone()[0], 1)

    def test_preview_confirmations_scope_changes_and_signed_item_binding(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            service = manual.Manual(cfg, llm=scripted(template_step(), DONE), spawn=lambda fn: fn())
            job = launch(service)
            body = dict(SCOPE, id=job["id"], item_id=job["work_items"][0]["id"])
            p = service.request("work_preview", body)
            with self.assertRaises(manual.Problem):
                service.request("work_submit", dict(body, token=p["token"], confirmed=False))
            with self.assertRaises(manual.Problem):
                service.request("work_preview", dict(body, room=4))
            world.execute("UPDATE messages SET content='来源改变' WHERE msg_uid='m1'")
            with self.assertRaises(manual.Problem):
                service.request("work_submit", dict(body, token=p["token"], confirmed=True))
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())
            self.assertTrue(service.request("detail", dict(SCOPE, id=job["id"]))["work_items"][0]["evidence"][0]["stale"])

    def test_world_commit_journal_gap_and_concurrent_retry_only_one_pending(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            service = manual.Manual(cfg, llm=scripted(template_step(), DONE), spawn=lambda fn: fn())
            job = launch(service); item = job["work_items"][0]
            body = dict(SCOPE, id=job["id"], item_id=item["id"])
            preview = service.request("work_preview", body)
            body.update(token=preview["token"], confirmed=True)
            with patch.object(service.log, "link_work", side_effect=OSError("simulated journal gap")):
                with self.assertRaises(OSError): service.request("work_submit", body)
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
            barrier = Barrier(2)
            def retry():
                barrier.wait()
                return manual.Manual(cfg).request("work_submit", body)
            with ThreadPoolExecutor(max_workers=2) as pool:
                a, b = [future.result() for future in (pool.submit(retry), pool.submit(retry))]
            self.assertEqual(a["proposal_id"], b["proposal_id"])
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)

    def test_concurrent_first_submission_and_review_required_before_audit_creation(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            service = manual.Manual(cfg, llm=scripted(tool("propose_classification", definition=CLASS_DEF,
                rationale="分类交接资料", evidence_msg_uids=["m3"]), DONE), spawn=lambda fn: fn())
            job = launch(service)
            body = dict(SCOPE, id=job["id"], item_id=job["work_items"][0]["id"])
            preview = service.request("work_preview", body)
            self.assertTrue(preview["review_required"])
            self.assertTrue(preview["preview"]["changes"])
            body.update(token=preview["token"], confirmed=True)
            with self.assertRaises(ClassificationError):
                service.request("work_submit", dict(body, review={"confirmed": True,
                    "positive_example": "相同", "negative_example": "相同"}))
            self.assertFalse(world.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (job["id"],)).fetchone())
            body["review"] = REVIEW
            barrier = Barrier(2)
            def first_submit():
                barrier.wait()
                return manual.Manual(cfg).request("work_submit", body)
            with ThreadPoolExecutor(max_workers=2) as pool:
                a, b = [future.result() for future in (pool.submit(first_submit), pool.submit(first_submit))]
            self.assertEqual(a["proposal_id"], b["proposal_id"])
            self.assertEqual(world.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)

    def test_interrupted_work_item_recovery_preserves_origin_and_does_not_repeat_tools(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            def fail(_): raise RuntimeError("simulated model failure")
            service = manual.Manual(cfg, llm=scripted(template_step(), fail), spawn=lambda fn: fn())
            first = launch(service)
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["work_items"], [])
            self.assertEqual(first["recovery"]["work_items"], 1)
            service.llm = scripted(DONE)
            second = launch(service, dict(REQ, recover=True, parent=first["id"]))
            self.assertEqual(second["status"], "completed", second)
            self.assertEqual(service.llm.calls, 1)
            self.assertEqual(second["work_items"][0]["task_id"], first["id"])
            receipt = submit(service, second, second["work_items"][0])
            self.assertEqual(world.execute("SELECT run_id FROM proposals WHERE id=?", (receipt["proposal_id"],)).fetchone()[0], first["id"])
            self.assertFalse(world.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (second["id"],)).fetchone())

    def test_catalog_source_opt_in_is_visible_signed_and_never_advances_coverage(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            step = template_step(); step["arguments"]["evidence_msg_uids"] = ["m1"]
            service = manual.Manual(cfg, llm=scripted(step, DONE), spawn=lambda fn: fn())
            request = dict(REQ, mode="catalog", catalog_sources=True)
            preview = service.request("preview", request)
            self.assertEqual(preview["catalog_sources"]["selected"], 2)
            self.assertTrue(all(i["text"] for i in preview["catalog_sources"]["messages"]))
            with self.assertRaises(manual.Problem):
                service.request("start", dict(request, catalog_sources=False, token=preview["token"], consent=True))
            job = launch(service, request)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(len(job["work_items"]), 1)
            self.assertEqual(job["processed"], 0)
            self.assertFalse(service.log.receipts(binding(world, authorize(world, 2, 3))))
            self.assertTrue(submit(service, job, job["work_items"][0])["proposal_id"])

    def test_catalog_defaults_to_readonly_and_special_modes_refuse_source_expansion(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            service = manual.Manual(cfg, llm=scripted(template_step(), DONE), spawn=lambda fn: fn())
            job = launch(service, dict(REQ, mode="catalog"))
            self.assertEqual(job["work_items"], [])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())
            for extra in ({"compare_ids": [keep]}, {"test_target": True, "object": keep}, {"model": "local"}):
                with self.assertRaises(manual.Problem):
                    service.request("preview", dict(REQ, mode="catalog", catalog_sources=True, **extra))

    def test_recovery_rejects_forged_origin_before_any_new_model_call(self):
        with fixture(approved_template=False) as (cfg, world, *_):
            def fail(_): raise RuntimeError("simulated interruption")
            service = manual.Manual(cfg, llm=scripted(template_step(), fail), spawn=lambda fn: fn())
            first = launch(service)
            bucket = binding(world, authorize(world, 2, 3))
            row = service.log.get(bucket, first["id"])
            point = row["_resume"]
            item = point["operations"][0]["work_item"]
            item["task_id"] = "not-an-ancestor"
            item["state_digest"] = manual.task_workbench._digest({k: v for k, v in item.items() if k != "state_digest"})
            with service.log.open(write=True) as conn:
                conn.execute("UPDATE jobs SET result=json_set(result,'$._resume',json(?)) WHERE id=?", (dumps(point), first["id"]))
            service.llm = scripted(DONE)
            restored = launch(service, dict(REQ, recover=True, parent=first["id"]))
            self.assertEqual(restored["status"], "failed")
            self.assertEqual(service.llm.calls, 0)
            self.assertEqual(restored["work_items"], [])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_unread_truncated_object_and_catalog_source_membership_changes_refused(self):
        with fixture(approved_template=False) as (cfg, world, keep, absorb, _):
            world.execute("UPDATE entities SET detail=? WHERE object_id=?", ("很长的未完整读取正文" * 1000, keep))
            steps = four_steps(keep, absorb)
            service = manual.Manual(cfg, llm=scripted(steps[-3], steps[-2], DONE), spawn=lambda fn: fn())
            job = launch(service)
            self.assertEqual(job["work_items"], [])
            self.assertFalse(world.execute("SELECT 1 FROM reorg_changesets").fetchone())
            req = dict(REQ, mode="catalog", catalog_sources=True)
            preview = service.request("preview", req)
            world.execute("DELETE FROM object_sources WHERE object_id=?", (absorb,))
            with self.assertRaises(manual.Problem):
                service.request("start", dict(req, token=preview["token"], consent=True))

    def test_reorganization_checks_confirmation_before_audit_and_rolls_back_failed_save(self):
        with fixture(approved_template=False) as (cfg, world, keep, absorb, _):
            service = manual.Manual(cfg, llm=scripted(*four_steps(keep, absorb)[-3:]), spawn=lambda fn: fn())
            job = launch(service)
            body = dict(SCOPE, id=job["id"], item_id=job["work_items"][0]["id"])
            token = service.request("work_preview", body)["token"]
            invalid = token[:-1] + ("1" if token[-1] == "0" else "0")

            def assert_clean():
                self.assertFalse(world.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (job["id"],)).fetchone())
                self.assertFalse(world.execute("SELECT 1 FROM reorg_changesets").fetchone())
                self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

            with self.assertRaises(manual.Problem):
                service.request("work_submit", dict(body, confirmed=True, token=invalid))
            assert_clean()
            with patch.object(reorganization_store, "save_draft", side_effect=OSError("simulated storage error")):
                with self.assertRaises(OSError):
                    service.request("work_submit", dict(body, confirmed=True, token=token))
            assert_clean()
            receipt = service.request("work_submit", dict(body, confirmed=True, token=token))
            self.assertEqual(receipt["status"], "draft")
            self.assertEqual(service.request("work_submit", body), receipt)
            self.assertEqual(world.execute("SELECT count(*) FROM reorg_changesets").fetchone()[0], 1)

    def test_reorganization_receipt_follows_exact_submitted_changeset_and_compensation(self):
        with fixture(approved_template=False) as (cfg, world, keep, absorb, _):
            steps = four_steps(keep, absorb)
            service = manual.Manual(cfg, llm=scripted(*steps[-3:]), spawn=lambda fn: fn())
            job = launch(service)
            handoff = submit(service, job, job["work_items"][0])
            scope = authorize(world, 2, 3)
            draft = reorganization_store.get_changeset(world, scope, handoff["draft_id"])
            plan = draft["plan"]
            plan["title"] = "管理员核对后的交接合并"
            revised = reorganization_store.save_draft(world, scope, plan, draft_id=handoff["draft_id"], expected_revision=1)
            sent = reorganization_store.submit_draft(world, scope, handoff["draft_id"], expected_revision=revised["revision"])
            def receipt():
                return service.request("detail", dict(SCOPE, id=job["id"]))["work_items"][0]["receipt"]
            pending = receipt()
            self.assertEqual((pending["changeset_id"], pending["proposal_id"], pending["status"]),
                             (sent["changeset_id"], sent["proposal_id"], "pending"))
            self.assertIn("draft=" + str(sent["changeset_id"]), pending["href"])
            self.assertIn("task=" + job["id"], pending["href"])
            self.assertIn("task=" + job["id"], pending["draft_href"])
            self.assertEqual(pending["proposal_href"], "/inbox/" + str(sent["proposal_id"]))
            self.assertTrue(approval.approve(world, sent["proposal_id"], allowed_scope_ids=[1, 2, 3]).ok)
            self.assertEqual(receipt()["status"], "applied")
            # Direct domain approval does not pretend the separate admin auto-sync ran.
            self.assertNotEqual(receipt()["sync_status"], "synced")
            reverted = reorganization.submit_revert(world, scope, sent["changeset_id"], rationale="恢复原始两条说明")
            self.assertTrue(approval.approve(world, reverted["proposal_id"], allowed_scope_ids=[1, 2, 3]).ok)
            self.assertEqual(receipt()["status"], "reverted")
            self.assertEqual(repo.get_object(world, absorb)["status"], "active")

    def test_reorganization_rejected_handoff_and_corrupt_association_are_distinct(self):
        with fixture(approved_template=False) as (cfg, world, keep, absorb, _):
            service = manual.Manual(cfg, llm=scripted(*four_steps(keep, absorb)[-3:]), spawn=lambda fn: fn())
            job = launch(service)
            handoff = submit(service, job, job["work_items"][0])
            sent = reorganization_store.submit_draft(world, authorize(world, 2, 3), handoff["draft_id"], expected_revision=1)
            self.assertEqual(approval.reject(world, sent["proposal_id"], note="暂不合并").outcome, "rejected")
            item = service.request("detail", dict(SCOPE, id=job["id"]))["work_items"][0]
            self.assertEqual((item["status"], item["receipt"]["review_status"]), ("rejected", "rejected"))
            world.execute("UPDATE reorg_changesets SET result_json=json_set(result_json,'$.submitted_proposal_id',999) WHERE id=?", (handoff["draft_id"],))
            with self.assertRaises(reorganization.ReorgError):
                service.request("detail", dict(SCOPE, id=job["id"]))

    def test_model_can_correct_wrong_record_identifier_without_losing_the_task(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            def correct(messages):
                self.assertIn("refused", str(messages))
                return tool("read_records")
            service = manual.Manual(cfg, llm=scripted(tool("read_records", record_id=keep), correct,
                template_step(), DONE), spawn=lambda fn: fn())
            job = launch(service)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(len(job["work_items"]), 1)
            self.assertEqual(service.llm.calls, 4)
            refused = [event for event in job["events"] if event["tool"] == "read_records" and event["status"] == "error"]
            self.assertEqual(len(refused), 1)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_legacy_signed_task_does_not_admit_new_analysis_handles_or_programs(self):
        parameters = manual.manifest.parameters
        def legacy_parameters(*args, **kwargs):
            spec = parameters(*args, **kwargs)
            spec.pop("workbench_version", None)
            return spec
        for program in ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare"):
            with self.subTest(program=program), fixture(approved_template=False) as (cfg, world, keep, *_):
                def attempt(messages):
                    self.assertNotIn("program_inputs", str(messages))
                    return tool("run_program", program=program, version="1.0.0", purpose="尝试旧任务未授权程序",
                                refs=["a:" + "0" * 64], params={})
                service = manual.Manual(cfg, llm=scripted(tool("inspect", id=keep), attempt, DONE), spawn=lambda fn: fn())
                with patch.object(manual.manifest, "parameters", side_effect=legacy_parameters):
                    job = launch(service)
                self.assertEqual(job["status"], "completed", job)
                self.assertEqual(job["program_receipts"]["items"], [])
                rejected = [event for event in job["events"] if event["tool"] == "run_program"]
                self.assertEqual(len(rejected), 1)
                self.assertEqual(rejected[0]["status"], "error")
                self.assertIn("program_not_allowed", rejected[0]["summary"])

    def test_legacy_signed_task_retains_all_three_message_programs(self):
        parameters = manual.manifest.parameters
        def legacy_parameters(*args, **kwargs):
            spec = parameters(*args, **kwargs)
            spec.pop("workbench_version", None)
            return spec
        programs = ("content.fingerprint", "duplicates.analyze", "longtext.align")
        with fixture(approved_template=False) as (cfg, world, *_):
            steps = [tool("run_program", program=program, version="1.0.0", purpose="核对原有消息分析授权",
                          refs=["m3", "m4"], params={}) for program in programs]
            service = manual.Manual(cfg, llm=scripted(*steps, DONE), spawn=lambda fn: fn())
            with patch.object(manual.manifest, "parameters", side_effect=legacy_parameters):
                job = launch(service)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual({row["program"] for row in job["program_receipts"]["items"]}, set(programs))
            self.assertTrue(all(row["state"] == "completed" for row in job["program_receipts"]["items"]))


if __name__ == "__main__":
    unittest.main()
