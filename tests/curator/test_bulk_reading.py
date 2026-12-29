"""Partial inspect_many delivery, acknowledgement and recovery on a synthetic world."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_govern_workbench_flow import sample, manual, launch, scripted, tool, DONE, SCOPE, MODEL, REQ
from test_govern_source_flow import observation
from wxbot_studio.curator import charter, catalog_tools, investigation, session, task_workbench
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import dumps
from wxbot_studio.ontology import repo

CATALOG = dict(SCOPE, mode="catalog", model=MODEL, task="核对天象观察记录。")


def seed(world, sizes=(530,) * 6):
    return [repo.create_object(world, "entity", 3, dict(entity_type="观测", canonical_name=f"天象{i}",
                                                       summary="甲" * size)) for i, size in enumerate(sizes)]


def run(cfg, *actions, req=CATALOG):
    llm = scripted(*actions)
    m = manual.Manual(cfg, llm=llm, spawn=lambda fn: fn())
    return launch(m, req), llm.messages


def interrupt(_messages):
    raise ConnectionError("synthetic disconnect")


class BulkReadingTest(unittest.TestCase):
    def test_only_visible_rows_carry_receipts_and_one_followup_completes_the_sixth(self):
        observed = []
        original = task_workbench.Workbench.accept_observation

        def inspect_pending(self, payload):
            pending = set(self.pending_readings)
            answer = original(self, payload)
            observed.append((pending, answer["accepted_receipts"], len(self.pending_readings)))
            return answer

        with sample() as (cfg, world), patch.object(task_workbench.Workbench, "accept_observation", inspect_pending):
            ids = seed(world)
            job, messages = run(cfg, tool("inspect_many", ids=ids), DONE)
            self.assertEqual(job["status"], "completed", job["summary"])
            body = observation(messages[1], "inspect_many")
            self.assertLessEqual(len(charter.escape_delimiters(dumps(body))), 5000)
            self.assertTrue(body["truncated"])
            self.assertEqual([r["id"] for r in body["items"]], ids)
            complete, short = body["items"][:-1], body["items"][-1]
            receipts = {r["reading_receipt"] for r in complete}
            self.assertEqual(len(receipts), 5)
            self.assertEqual(observed, [(receipts, 5, 0)])
            self.assertTrue(all(r["fields"]["summary"] == "甲" * 530 for r in complete))
            self.assertTrue(short["truncated"])
            self.assertNotIn("reading_receipt", short)
            self.assertEqual(short["continue_reading"], dict(tool="inspect", id=ids[-1]))
            progress = job["reading_progress"]
            self.assertEqual([r["id"] for r in progress["objects"] if r["complete"]], ids[:5])
            follow = dict(short["continue_reading"])
            second = tool(follow.pop("tool"), **follow)
            final, _ = run(cfg, tool("inspect_many", ids=ids), second, DONE)
            self.assertEqual(final["reading_progress"]["complete_objects"], 6)
            self.assertEqual(final["usage"]["calls"], 3)

    def test_one_long_first_item_does_not_block_small_later_items(self):
        with sample() as (cfg, world):
            ids = seed(world, (13000, 890, 890, 890, 890, 20))
            job, messages = run(cfg, tool("inspect_many", ids=ids), DONE)
            body = observation(messages[1], "inspect_many")
            self.assertLessEqual(len(dumps(body)), 5000)
            first, last = body["items"][0], body["items"][-1]
            self.assertNotIn("reading_receipt", first)
            self.assertEqual(first["continue_reading"]["id"], ids[0])
            self.assertEqual(first["continue_reading"]["tool"], "read_material")
            self.assertIn("reading_receipt", last)
            complete = {r["id"] for r in job["reading_progress"]["objects"] if r["complete"]}
            self.assertEqual(complete, {r["id"] for r in body["items"] if "reading_receipt" in r})

    def test_no_credit_for_clipped_delivery(self):
        with sample() as (cfg, world), patch.object(session, "_MAX_OBSERVATION", 700):
            job, messages = run(cfg, tool("inspect_many", ids=seed(world)), DONE)
            self.assertIn("omitted_chars", observation(messages[1], "inspect_many"))
            self.assertEqual(job.get("reading_progress", {}).get("complete_objects", 0), 0)

    def test_interruption_issues_no_credit_until_successful_restored_delivery(self):
        with sample() as (cfg, world):
            ids = seed(world)
            prior, messages = run(cfg, tool("inspect_many", ids=ids), interrupt)
            self.assertEqual(prior["status"], "failed")
            self.assertEqual(prior["recovery"]["tools"], 1)
            self.assertEqual(prior.get("reading_progress", {}).get("complete_objects", 0), 0)
            restored, requests = run(cfg, DONE, req=dict(CATALOG, parent=prior["id"], recover=True))
            self.assertEqual(restored["status"], "completed", restored["summary"])
            self.assertEqual(restored["reading_progress"]["complete_objects"], 5)
            old = observation(messages[1], "inspect_many")
            new = observation(requests[0], "inspect_many")
            self.assertEqual(investigation._operation_digest(old), investigation._operation_digest(new))
            self.assertNotEqual(old["items"][0]["reading_receipt"], new["items"][0]["reading_receipt"])

    def test_prior_excerpt_checkpoint_cannot_gain_authority_on_replay(self):
        with sample() as (cfg, world):
            ids = seed(world)
            scope = authorize(world, 2, 3)
            old = catalog_tools.call(Inventory(world, scope), "inspect_many", {"ids": ids})
            for item in old["items"]:
                item["truncated"] = True
            # Reproduce a pre-change operation digest without modifying the job or signed resume token.
            stable = investigation._operation_digest
            with patch.object(investigation, "_operation_digest", side_effect=lambda value:
                              stable(old) if "shared_sources" in value else stable(value)):
                prior, _ = run(cfg, tool("inspect_many", ids=ids), interrupt)
            restored, requests = run(cfg, DONE, req=dict(CATALOG, parent=prior["id"], recover=True))
            self.assertEqual(restored["status"], "completed", restored["summary"])
            self.assertEqual(observation(requests[0], "inspect_many"), old)
            self.assertEqual(restored["reading_progress"]["complete_objects"], 0)

    def test_optional_analysis_handles_cannot_displace_or_duplicate_receipts(self):
        large = dict(ref="a:" + "0" * 64, program="rules.trial", summary="核对" * 250,
                     label_source="operator", limitations="限制" * 560)
        with sample() as (cfg, world), patch.object(investigation.AnalysisContext, "observe_object",
                                                    return_value=[large]):
            ids = seed(world)
            job, messages = run(cfg, tool("inspect_many", ids=ids), DONE, req=REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            body = observation(messages[1], "inspect_many")
            self.assertLessEqual(len(dumps(body)), 5000)
            self.assertNotIn("program_inputs", str(body))
            self.assertEqual(job["reading_progress"]["complete_objects"], 5)
            self.assertEqual(len({r["reading_receipt"] for r in body["items"] if "reading_receipt" in r}), 5)


if __name__ == "__main__":
    unittest.main()
