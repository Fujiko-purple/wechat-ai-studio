"""Manual task recovery preserves source labels and delivered analysis handles."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval"), str(Path(__file__).parent)]
from test_govern_workbench_flow import fixture, REQ, SCOPE, DONE, tool, launch, scripted, template_step
from test_govern_source_flow import REQUEST, observation, add_source
from wxbot_studio.curator import manual, drafts
from wxbot_studio.ontology import repo
from wxbot_studio.ontology.draft_policy import DraftError


def statuses(messages):
    return [item for message in messages if (item := observation([message], "reading_status")) is not None]


def source_refs(messages):
    return {item["uid"]: item["ref"] for status in statuses(messages) for item in status.get("source_refs", [])}


def handles(messages):
    return [item for status in statuses(messages) for item in status.get("program_inputs", [])]


class ReadingTaskIntegrityTests(unittest.TestCase):
    def test_unavailable_material_is_reported_as_stale_not_empty_progress(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            service = manual.Manual(cfg, llm=scripted(tool("inspect", id=keep), DONE), spawn=lambda fn: fn())
            job = launch(service, REQ)
            self.assertEqual(job["reading_progress"]["complete_objects"], 1)
            repo.archive_object(world, keep, 1)
            current = service.request("detail", dict(SCOPE, id=job["id"]))
            progress = current["reading_progress"]
            self.assertEqual(progress["status"], "invalidated")
            self.assertEqual(progress["objects"], [], "不可用材料不应继续显示为可读")
            self.assertEqual(progress["total_objects"], 1)
            self.assertEqual(progress["complete_objects"], 0)

    def test_legacy_draft_update_cannot_bypass_incomplete_long_read(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("UPDATE entities SET summary=? WHERE object_id=?", ("必须完整核对的原始长文。" * 900, keep))

            def change(messages):
                looked = observation(messages, "inspect")
                self.assertTrue(looked["truncated"])
                return tool("draft", action="update_object", kind="entity", target=keep,
                            fields={"summary": "不能覆盖未读完的正文"}, evidence=["m3"],
                            reason="验证旧入口遵守完整阅读边界", positives=["交接内容是什么", "交接有什么变化"],
                            negatives=["今晚吃什么"])

            model = scripted(tool("find", query="交接说明甲"), tool("inspect", id=keep), change, DONE)
            service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            with patch.object(drafts, "prepare", side_effect=DraftError("incomplete_target_reached_domain")) as prepared:
                job = launch(service, REQ)
                prepared.assert_not_called()
            self.assertEqual(job["status"], "completed", job.get("summary"))
            self.assertFalse(job["drafts"])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_reverse_source_read_order_survives_cancel_resume_and_s_reference_write(self):
        with fixture(approved_template=False) as (cfg, world, older_object, newer_object, _):
            world.execute("DELETE FROM object_sources")
            add_source(world, older_object, "older-source", "旧条目说明需要确认负责人", 1)
            add_source(world, newer_object, "newer-source", "新条目补充核对交接状态", 2)
            queue, recorded = [], {}

            def stop(messages):
                recorded.update(source_refs(messages))
                self.assertEqual(set(recorded), {"older-source", "newer-source"})
                service.request("cancel", dict(SCOPE, id=job["id"]))
                return tool("observe", title="暂停", detail="保留已核对范围")

            model = scripted(tool("read_sources", object_id=older_object),
                             tool("read_sources", object_id=newer_object),
                             tool("observe", title="来源已读", detail="两条来源的编号保持独立"), stop)
            service = manual.Manual(cfg, llm=model, spawn=queue.append)
            job = launch(service, REQUEST); queue.pop()()
            stopped = service.request("detail", dict(SCOPE, id=job["id"]))
            self.assertEqual(stopped["status"], "cancelled", stopped.get("summary"))
            self.assertIsNotNone(stopped["recovery"])
            self.assertEqual(stopped["source_progress"]["read"], 2)

            def use_original_label(messages):
                self.assertEqual(source_refs(messages), recorded,
                                 "恢复上下文必须提供稳定UID→s编号映射，不能根据完成顺序重新编号")
                request = template_step("恢复后来源编号核对")
                request["arguments"]["evidence_msg_uids"] = [recorded["older-source"]]
                return request

            resumed_model = scripted(use_original_label, DONE)
            resumed_service = manual.Manual(cfg, llm=resumed_model, spawn=lambda fn: fn())
            resumed = launch(resumed_service, dict(REQUEST, parent=job["id"], recover=True))
            self.assertEqual(resumed["status"], "completed", resumed.get("summary"))
            self.assertEqual(len(resumed["work_items"]), 1)
            self.assertEqual(resumed["work_items"][0]["evidence"][0]["uid"], "older-source")
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())
            # Restoring range metadata must not silently reinject every original body.
            self.assertNotIn("旧条目说明需要确认负责人", str(resumed_model.messages[0]))
            self.assertNotIn("新条目补充核对交接状态", str(resumed_model.messages[0]))

    def test_completed_material_handles_are_available_in_new_recovery_context(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            queue, old_handles = [], []

            def stop(messages):
                old_handles.extend(h for h in handles(messages) if h["program"] == "provenance.reconcile")
                self.assertEqual(len(old_handles), 1)
                service.request("cancel", dict(SCOPE, id=job["id"]))
                return tool("observe", title="暂停核对", detail="保留完整阅读的准确版本")

            model = scripted(tool("read_material", kind="object", id=keep),
                             tool("observe", title="材料已读", detail="之后继续来源核对"), stop)
            service = manual.Manual(cfg, llm=model, spawn=queue.append)
            job = launch(service, REQ); queue.pop()()
            stopped = service.request("detail", dict(SCOPE, id=job["id"]))
            self.assertEqual(stopped["status"], "cancelled")
            self.assertEqual(stopped["reading_progress"]["complete_objects"], 1)

            def continue_analysis(messages):
                available = [h for h in handles(messages) if h["program"] == "provenance.reconcile"]
                self.assertEqual([h["ref"] for h in available], [h["ref"] for h in old_handles])
                return tool("run_program", program="provenance.reconcile", version="1.0.0",
                            purpose="使用已核对完整材料继续来源对账", refs=[available[0]["ref"]], params={})

            resumed_service = manual.Manual(cfg, llm=scripted(continue_analysis, DONE), spawn=lambda fn: fn())
            resumed = launch(resumed_service, dict(REQ, parent=job["id"], recover=True))
            self.assertEqual(resumed["status"], "completed", resumed.get("summary"))
            receipts = resumed["program_receipts"]["items"]
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["program"], "provenance.reconcile")
            self.assertEqual(receipts[0]["state"], "completed")
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())


if __name__ == "__main__":
    unittest.main()
