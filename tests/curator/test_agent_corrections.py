"""Offline Manual runs exercise corrective turns, read receipts and stop guards."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import DONE, DRAFT, FIND, REQ, launch, manual, refused, related, sample, service
from test_view_flow import VIEW_REQUEST, seed_projects
from test_govern_source_flow import observation
from wxbot_studio.curator import session


MARKER = "被拒参数不得回传"
BAD_IDS = dict(tool="inspect_many", arguments=dict(ids=[MARKER]))
BAD_PAGE = dict(tool="catalog", arguments=dict(query=MARKER, limit=0))


def read(*ids):
    return dict(tool="inspect_many", arguments=dict(ids=list(ids)))


def adjustments(job):
    return [e for e in job["events"] if e["kind"] == "notice" and e["label"] == "调整执行方式"]


class CorrectionTest(unittest.TestCase):
    def test_second_error_guides_a_corrected_read_without_replaying_rejected_arguments(self):
        with sample() as (cfg, world):
            ids = seed_projects(world)
            turns = []

            def respond(action):
                def model(messages):
                    turns.append(messages)
                    return action
                return model

            run = service(cfg, read(ids[0]), BAD_IDS, respond(BAD_PAGE), respond(read(ids[1])), respond(DONE))
            job = launch(run, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["usage"]["calls"], 5)
            self.assertEqual(len(adjustments(job)), 1)
            self.assertNotIn(MARKER, str(turns))
            for attempt, tool in enumerate(("inspect_many", "catalog"), 1):
                reply = observation(turns[attempt - 1], tool)
                self.assertTrue(reply["refused"])
                error = reply["error"]
                self.assertEqual((error["tool"], error["attempt"]), (tool, attempt))
                self.assertTrue(error["code"] and error["hint"])
            self.assertIn("跳跃延迟", str(turns[-1]))
            self.assertEqual({r["id"] for r in job["reading_progress"]["objects"] if r["complete"]}, set(ids[:2]))
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_compacted_history_keeps_verified_targets_across_an_isolated_error(self):
        with sample() as (cfg, world), patch.object(session, "_MAX_HISTORY", 128):
            ids = seed_projects(world)
            run = service(cfg, read(ids[0]), read(ids[1]), BAD_IDS, read(ids[2]), read(ids[3]), DONE)
            job = launch(run, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["usage"]["calls"], 6)
            self.assertFalse(adjustments(job))
            self.assertTrue(any(e["label"] == "整理历史工具结果" for e in job["events"]))
            progress = job["reading_progress"]
            self.assertEqual(progress["complete_objects"], 4)
            self.assertEqual({r["id"] for r in progress["objects"]}, set(ids[:4]))
            self.assertNotIn("外群专有游戏开发样本", str(job))

    def test_repeated_error_allows_only_a_final_summary_and_cannot_run_another_tool(self):
        with sample() as (cfg, world):
            ids = seed_projects(world)
            run = service(cfg, read(ids[0]), BAD_IDS, BAD_IDS, BAD_IDS, read(ids[1]), DONE)
            job = launch(run, VIEW_REQUEST)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(run.llm.calls, 5)
            self.assertEqual(job["usage"]["calls"], 5)
            self.assertEqual(len(adjustments(job)), 1)
            self.assertEqual(job["finished_batches"], 0)
            successes = [e for e in job["events"] if e["kind"] == "tool" and e["status"] == "ok"]
            self.assertEqual([e["tool"] for e in successes], ["inspect_many"])
            receipt = run.request("event", dict(related(job), seq=successes[0]["seq"]))
            self.assertEqual([r["id"] for r in receipt["output"]["items"]], ids[:1])
            self.assertEqual(job["recovery"]["tools"], 1)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_final_summary_preserves_gaps_and_marks_only_the_confirmed_target_read(self):
        with sample() as (cfg, world):
            ids = seed_projects(world)
            conclusion = "已确认风廊原型是解谜项目。尚未核对跳跃延迟，缺少测试反馈。"
            final_turn = []

            def finish(messages):
                final_turn.extend(messages)
                return dict(done=True, summary=conclusion)

            run = service(cfg, read(ids[0]), BAD_IDS, BAD_IDS, BAD_IDS, finish)
            job = launch(run, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["usage"]["calls"], 5)
            self.assertIn("工具调用已停止", final_turn[-1]["content"])
            self.assertNotIn(MARKER, str(final_turn))
            self.assertIn(conclusion, job["summary"])
            self.assertTrue(any("未执行" in f["title"] for f in job["findings"]))
            progress = job["reading_progress"]
            self.assertEqual(progress["complete_objects"], 1)
            self.assertEqual([r["id"] for r in progress["objects"]], ids[:1])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_invalid_json_alone_never_counts_as_work(self):
        with sample() as (cfg, world):
            turns = []

            def malformed(messages):
                turns.append(messages)
                return {"content": '{"tool":"find","arguments":{"query":"' + MARKER}

            run = manual.Manual(cfg, spawn=lambda fn: fn(), llm=malformed)
            job = launch(run)
            self.assertEqual(job["status"], "failed")
            self.assertTrue(2 <= len(turns) <= 3)
            self.assertEqual(job["usage"]["calls"], len(turns))
            self.assertNotIn(MARKER, str(turns) + str(job))
            self.assertFalse(any(e["kind"] == "tool" for e in job["events"]))
            self.assertEqual(run.request("preview", REQ)["eligible"], 4)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_inflight_correction_cannot_write_after_cancel_or_loss_of_scope(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel), sample() as (cfg, world):
                queue = []

                def stop(_):
                    if cancel:
                        run.request("cancel", related(job))
                    else:
                        world.execute("UPDATE account_groups SET state='inactive'")
                    return DRAFT

                run = service(cfg, FIND, BAD_IDS, BAD_PAGE, stop)
                run.spawn = queue.append
                job = launch(run)
                queue[0]()
                if not cancel:
                    refused(lambda: run.request("detail", related(job)), 403)
                    world.execute("UPDATE account_groups SET state='active'")
                result = run.request("detail", related(job))
                self.assertEqual(result["status"], "cancelled" if cancel else "failed")
                self.assertEqual(run.llm.calls, 4)
                self.assertFalse(any(e["tool"] == "draft" for e in result["events"]))
                self.assertEqual(run.request("preview", REQ)["eligible"], 4)
                self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_correction_does_not_reset_write_deduplication(self):
        with sample() as (cfg, world):
            run = service(cfg, FIND, DRAFT, BAD_IDS, DRAFT, DONE)
            job = launch(run)
            states = [e["status"] for e in job["events"] if e["tool"] == "draft"]
            self.assertEqual(states, ["ok", "error"])
            self.assertEqual(job["status"], "failed")
            self.assertFalse(job["drafts"])
            self.assertEqual(job["recovery"]["drafts"], 1)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())


if __name__ == "__main__":
    unittest.main()
