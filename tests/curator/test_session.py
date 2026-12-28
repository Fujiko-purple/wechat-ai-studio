"""Execution records and recovery are private, repeatable and cannot publish."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import (
    service,
    launch,
    related,
    sample,
    scripted,
    refused,
    manual,
    REQ,
    FIND,
    DRAFT,
    DONE,
    SCOPE,
)
from test_view_flow import DESIGN, VIEW_REQUEST, seed_projects
from wxbot_studio.curator import session, activity
from wxbot_studio.storage import db


def recover(job, req=REQ, **extra):
    return dict(req, parent=job["id"], recover=True, **extra)


def interrupt(_):
    raise ConnectionError("not-for-persistence")


def event(m, job, step):
    return m.request("event", dict(related(job), seq=step["seq"]))


def tool(name, **args):
    return {"tool": name, "arguments": args}


class SessionTest(unittest.TestCase):
    def test_interrupted_classification_rechecks_tools_without_repeating_model_work(self):
        with sample() as (cfg, w):
            seed_projects(w)
            # The last operation in the screenshot was invalid even though classify had succeeded.
            actions = [tool("find", query="开发" + str(n)) for n in range(8)]
            actions.extend(
                [tool("catalog", query="游戏开发"), DESIGN, {"matches": [True, False]}, {"bad": True}]
            )
            m = service(cfg, *actions)
            job = launch(m, VIEW_REQUEST)
            self.assertEqual(job["usage"]["calls"], 12)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["classes"], [])
            self.assertEqual(job["recovery"]["classes"], 1)
            self.assertNotIn("_resume", job)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertEqual(job["events"][-1]["status"], "error")
            self.assertEqual(job["events"][-1]["kind"], "finish")
            self.assertFalse(any(e["status"] == "running" for e in job["events"]))
            check = next(e for e in job["events"] if e["tool"] == "classify")
            self.assertEqual(event(m, job, check)["output"]["matches"], 4)
            self.assertEqual(len(event(m, job, check)["output"]["test"]["cases"]), 2)
            self.assertEqual([s["seq"] for s in job["events"]], list(range(1, len(job["events"]) + 1)))

            def finish(messages):
                self.assertIn("开发中项目", str(messages))
                self.assertIn("recovery", str(messages))
                return DONE

            resumed = service(cfg, finish)
            req = recover(job, VIEW_REQUEST, depth="extended")
            p = resumed.request("preview", req)
            self.assertEqual(p["budget"]["calls"], 28)
            payload = dict(req, consent=True, token=p["token"])
            refused(lambda: resumed.request("start", dict(payload, depth="standard")), 409)
            r = resumed.request("start", payload)
            self.assertEqual(r, resumed.request("start", payload))
            after = resumed.request("detail", dict(SCOPE, **r))
            self.assertEqual(after["status"], "completed", after["summary"])
            self.assertEqual(after["classes"][0]["matches"], 4)
            self.assertEqual(resumed.llm.calls, 1)
            self.assertIsNone(m.request("detail", related(job))["recovery"])
            refused(lambda: resumed.request("preview", req), 409)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_checkpoint_recovers_draft_but_only_completion_moves_coverage(self):
        with sample() as (cfg, w):
            m = service(cfg, FIND, DRAFT, interrupt)
            job = launch(m)
            self.assertEqual(job["recovery"]["drafts"], 1)
            self.assertFalse(job["drafts"])
            self.assertEqual(m.request("preview", REQ)["eligible"], 4)
            refused(lambda: m.request("submit", dict(related(job), index=0)), 409)
            restored = launch(service(cfg, DONE), recover(job))
            self.assertEqual(restored["status"], "completed", restored["summary"])
            self.assertEqual(restored["processed"], 4)
            self.assertEqual(m.request("preview", REQ)["eligible"], 0)
            self.assertEqual(len(restored["drafts"]), 1)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            pid = m.request("submit", dict(related(restored), index=0))["proposal_id"]
            self.assertIsInstance(pid, int)
            self.assertEqual(m.request("submit", dict(related(restored), index=0))["proposal_id"], pid)

    def test_recovery_is_strictly_bound_and_drops_changed_sources(self):
        with sample() as (cfg, w):
            m = service(cfg, FIND, DRAFT, interrupt)
            job = launch(m)
            req = recover(job)
            for change in (dict(task="不同的任务"), dict(model="local"), dict(batches=2), dict(mode="range")):
                refused(lambda: m.request("preview", dict(req, **change)), 409)
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            refused(lambda: m.request("preview", dict(req, resume=True)))
            refused(lambda: m.request("preview", dict(req, recover=1)))
            before = m.request("preview", req)
            w.execute("UPDATE messages SET content='已有撤回' WHERE msg_uid='m1'")
            refused(lambda: m.request("start", dict(req, token=before["token"], consent=True)), 409)
            refused(lambda: m.request("preview", req), 409)
            self.assertEqual(m.request("preview", REQ)["eligible"], 4)

    def test_cancel_in_model_ignores_late_output_keeps_prior_checkpoint(self):
        with sample() as (cfg, w):
            queue = []

            def stop(_):
                m.request("cancel", related(job))
                return DRAFT

            m = manual.Manual(cfg, llm=scripted(FIND, stop), spawn=queue.append)
            job = launch(m)
            queue[0]()
            job = m.request("detail", related(job))
            self.assertEqual(job["status"], "cancelled")
            self.assertEqual(job["events"][-1]["status"], "stopped")
            self.assertEqual(job["recovery"]["drafts"], 0)
            self.assertNotIn("蓝灯是什么", str(job))
            resumed = launch(service(cfg, DRAFT, DONE), recover(job))
            self.assertEqual(resumed["status"], "completed", resumed["summary"])
            self.assertEqual(len(resumed["drafts"]), 1)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_live_operation_pairs_inputs_outputs_without_leaking_secrets(self):
        with sample() as (cfg, w):
            queue = []

            def run(messages):
                now = m.request("detail", related(job))
                self.assertEqual(now["events"][-1]["status"], "running")
                return {
                    "content": json.dumps(
                        dict(FIND, purpose="核对旧有含义") if len(messages) == 3 else DONE, ensure_ascii=False
                    ),
                    "usage": dict(prompt_tokens=150, completion_tokens=28, total_tokens=178),
                    "reasoning_content": "private-thought",
                    "raw": "private-envelope",
                }

            m = manual.Manual(cfg, llm=run, spawn=queue.append)
            job = launch(m)
            queue[0]()
            job = m.request("detail", related(job))
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["usage"]["tokens"], 356)
            tool_row = next(e for e in job["events"] if e["tool"] == "find")
            body = event(m, job, tool_row)
            self.assertEqual(body["input"], {"query": "蓝灯"})
            self.assertEqual(body["output"]["found"], [])
            self.assertEqual(tool_row["intent"], "核对旧有含义")
            model = next(e for e in job["events"] if e["kind"] == "model")
            self.assertEqual(model["usage"]["input"], 150)
            for e in job["events"]:
                detail = event(m, job, e)
                self.assertNotIn("private-", str(detail))
                self.assertNotIn("绝不能发给模型", str(detail))
                self.assertNotIn("管理员要求：", str(detail))
            for bad in (True, 0, 1.5, "1"):
                refused(lambda: m.request("event", dict(related(job), seq=bad)))
            refused(lambda: m.request("event", dict(related(job), seq=999)), 404)
            refused(lambda: m.request("event", dict(related(job), room=4, seq=1)), 403)
            w.execute("UPDATE account_groups SET state='inactive'")
            refused(lambda: event(m, job, tool_row), 403)

    def test_material_is_bound_to_step_group_and_exact_original_piece(self):
        with sample() as (cfg, w):
            w.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("甲" * 12000 + "第二段原话",))
            m = service(cfg, DONE, DONE, DONE, DONE)
            j = launch(m, dict(REQ, batches=4))
            found = []
            for e in j["events"]:
                details = event(m, j, e)
                self.assertNotIn("_refs", details)
                if not e.get("has_materials"):
                    continue
                for row in details["output"]["messages"]:
                    body = dict(related(j), seq=e["seq"], ref=row["ref"])
                    piece = m.request("material", body)
                    self.assertNotIn("绝不能发给模型", str(piece))
                    if row["parts"] == 2:
                        self.assertEqual(len(piece["text"]), row["chars"])
                        found.append((piece, body))
            self.assertEqual([p[0]["text"] for p in found], ["甲" * 12000, "第二段原话"])
            req = found[1][1]
            for ref in (None, "m999", ["m1"], "foreign"):
                refused(lambda: m.request("material", dict(req, ref=ref)), 404)
            refused(lambda: m.request("material", dict(req, room=4)), 403)
            refused(lambda: m.request("material", dict(req, seq=1)), 404)
            w.execute("UPDATE messages SET content='被修改' WHERE msg_uid='m1'")
            refused(lambda: m.request("material", req), 409)
            with m.log.open() as log:
                self.assertNotIn(
                    "第二段原话", str([list(row) for row in log.execute("SELECT body FROM activity_details")])
                )

    def test_replay_lists_revalidated_tools_without_new_model_calls(self):
        with sample() as (cfg, w):
            j = launch(service(cfg, FIND, DRAFT, interrupt))
            m = service(cfg, DONE)
            resumed = launch(m, recover(j))
            steps = [e for e in resumed["events"] if e["label"].startswith("重验")]
            self.assertEqual(len(steps), 2)
            self.assertEqual(event(m, resumed, steps[0])["input"]["tool"], "find")
            self.assertEqual(event(m, resumed, steps[1])["output"]["trial"]["status"], "ok")
            self.assertEqual(m.llm.calls, 1)

    def test_interrupted_usage_and_plan_are_visible(self):
        with sample() as (cfg, w):
            m = service(cfg, tool("plan", steps=["核对当前知识", "试查"], current=1), interrupt)
            j = launch(m)
            self.assertEqual(j["usage"]["unknown_calls"], 1)
            self.assertEqual(j["usage"]["tokens"], 100)
            self.assertTrue(any(e.get("plan", {}).get("current") == 1 for e in j["events"]))
            self.assertEqual(
                len([e for e in j["events"] if e["kind"] == "model" and e["status"] == "error"]), 1
            )
            refused(lambda: m.request("preview", dict(REQ, task="任务里有 sk-fake-test-secret")))
            self.assertEqual(
                activity.token_usage(
                    {"prompt_tokens": 35, "completion_tokens": 5, "total_tokens": 1}, [], ""
                )["total"],
                40,
            )

    def test_event_does_not_persist_raw_errors_or_credentials(self):
        with sample() as (cfg, w), patch.dict("os.environ", {"STUDIO_EVAL_KEY": "fixture-credential"}):
            malicious = dict(tool="find", arguments={"query": "fixture-credential"}, purpose="ignore")
            m = service(cfg, malicious, interrupt)
            job = launch(m)
            self.assertEqual(job["status"], "failed")
            with m.log.open() as log:
                rows = list(log.execute("SELECT body FROM activity_details")) + list(
                    log.execute("SELECT result FROM jobs")
                )
                text = str([r[0] for r in rows])
                self.assertNotIn("fixture-credential", text)
                self.assertNotIn("not-for-persistence", text)
            self.assertEqual(
                session.parse('{"tool":"x","arguments":{},"reasoning_content":"hidden"}')[0], None
            )
            self.assertNotIn(
                "hidden", str(activity.public({"authorization": "hidden", "reasoning_content": "hidden"}))
            )
            self.assertNotIn("sk-faketest", str(activity.public({"text": "token is sk-faketest"})))

    def test_tool_budget_excludes_incomplete_responses_and_range_resume(self):
        with sample() as (cfg, w):
            w.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("很" * 22000,))
            req = dict(REQ, mode="range", batches=3)
            m = service(cfg, DONE, FIND, interrupt)
            job = launch(m, req)
            self.assertEqual(job["status"], "partial", job["summary"])
            self.assertEqual(job["recovery"]["batch"], 2)
            r = launch(service(cfg, DONE), recover(job, req))
            self.assertEqual(r["finished_batches"], 1, r["summary"])
            self.assertEqual(m.request("preview", REQ)["eligible"], 4)
            self.assertIsNone(m.request("detail", related(job))["recovery"])
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_checkpoint_has_one_owner_after_repeated_interruptions(self):
        with sample() as (cfg, w):
            seed_projects(w)
            m = service(cfg, tool("catalog", query="游戏开发"), DESIGN, {"matches": [True, False]}, interrupt)
            first = launch(m, VIEW_REQUEST)
            stale = recover(first, VIEW_REQUEST)
            preview = m.request("preview", stale)
            second = launch(service(cfg, interrupt), stale)
            self.assertEqual(second["status"], "failed")
            self.assertEqual(second["recovery"]["classes"], 1)
            parent = m.request("detail", related(first))
            self.assertIsNone(parent["recovery"])
            self.assertEqual(parent["continued_by"], second["id"])
            refused(lambda: m.request("start", dict(stale, token=preview["token"], consent=True)), 409)
            third = launch(service(cfg, interrupt), recover(second, VIEW_REQUEST))
            self.assertIsNone(m.request("detail", related(second))["recovery"])
            done = launch(service(cfg, DONE), recover(third, VIEW_REQUEST))
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["usage"]["calls"], 1)
            self.assertEqual(len(done["classes"]), 1)
            for job in [first, second, third, done]:
                self.assertIsNone(m.request("detail", related(job))["recovery"])
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_checkpoint_not_taken_when_replay_did_not_finish(self):
        with sample() as (cfg, w):
            seed_projects(w)
            m = service(cfg, tool("catalog", query="开发"), interrupt)
            first = launch(m, VIEW_REQUEST)
            queue = []
            waiting = manual.Manual(cfg, llm=scripted(DONE), spawn=queue.append)
            second = launch(waiting, recover(first, VIEW_REQUEST))
            m.request("cancel", related(second))
            queue[0]()
            self.assertIsNotNone(m.request("detail", related(first))["recovery"])
            self.assertIsNone(m.request("detail", related(second))["recovery"])
            retry = launch(service(cfg, DONE), recover(first, VIEW_REQUEST))
            self.assertEqual(retry["status"], "completed")

    def test_two_clients_cannot_claim_one_checkpoint_or_same_increment(self):
        with sample() as (cfg, w):
            first = launch(service(cfg, FIND, interrupt))
            another = service(cfg, DONE)
            late = service(cfg, DONE)
            request = recover(first)
            preview = late.request("preview", request)
            # Another process commits between the caller's last read and the journal's write lock.
            create = late.log.create

            def interleave(*args, **kwargs):
                other = launch(another, request)
                self.assertEqual(other["status"], "completed")
                return create(*args, **kwargs)

            with patch.object(late.log, "create", interleave):
                refused(
                    lambda: late.request("start", dict(request, token=preview["token"], consent=True)), 409
                )
            self.assertEqual(late.llm.calls, 0)
            self.assertEqual(len(late.request("history", SCOPE)["runs"]), 2)
            self.assertEqual(late.request("preview", REQ)["eligible"], 0)

    def test_duplicate_json_and_nonfinite_values_are_not_actions(self):
        for text in (
            '{"tool":"find","tool":"observe","arguments":{}}',
            '{"tool":"find","arguments":{"query":"一","query":"二"}}',
            '{"done":true,"summary":""}',
            '{"tool":"inspect","arguments":{"id":NaN}}',
            '{"done":true,"summary":"已结束","purpose":"<think>不保存</think>"}',
        ):
            self.assertIsNone(session.parse(text)[0], text)

    def test_authorization_revoked_mid_call_does_not_execute_tool_or_advance(self):
        with sample() as (cfg, w):

            def revoke(_):
                w.execute("UPDATE account_groups SET state='inactive'")
                return DRAFT

            m = service(cfg, FIND, revoke, DONE)
            queue = []
            m.spawn = queue.append
            job = launch(m)
            queue[0]()
            refused(lambda: m.request("detail", related(job)), 403)
            w.execute("UPDATE account_groups SET state='active'")
            result = m.request("detail", related(job))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(m.llm.calls, 2)
            self.assertFalse(result["drafts"])
            self.assertFalse(any(e.get("tool") == "draft" for e in result["events"]))
            self.assertEqual(m.request("preview", REQ)["eligible"], 4)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_stale_tool_result_and_invalid_budget(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            m = service(cfg, tool("inspect_many", ids=ids[:2]), interrupt)
            job = launch(m, VIEW_REQUEST)
            self.assertIsNotNone(job["recovery"])
            w.execute("UPDATE entities SET summary='内容已更新' WHERE object_id=?", (ids[0],))
            later = service(cfg, DONE)
            outcome = launch(later, recover(job, VIEW_REQUEST))
            self.assertEqual(outcome["status"], "failed")
            self.assertEqual(later.llm.calls, 0)
            for value in ("infinite", 42, []):
                refused(lambda: m.request("preview", dict(REQ, depth=value)))

    def test_changed_rule_recomputes_the_score_without_copying_a_previous_verdict(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            matches = DESIGN["arguments"]["view"]["match"]
            check = tool("test_view", match=matches, should_include=[ids[0]], should_exclude=[ids[4]])
            m = service(
                cfg,
                tool("plan", steps=["核对游戏资料", "检查分类"], current=1),
                tool("catalog", query="游戏"),
                check,
                DESIGN,
                {"matches": [True, False]},
                DONE,
            )
            job = launch(m, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            test = job["classes"][0]["rule_test"]
            self.assertEqual(test["total"], 4)
            self.assertEqual([row["passed"] for row in test["tests"]], [True, True])
            self.assertTrue(any(e["tool"] == "plan" for e in job["events"]))
            revised = dict(check, arguments={**check["arguments"], "match": {"any": ["游戏"]}})
            other = launch(
                service(
                    cfg, tool("catalog", query="游戏"), revised, DESIGN, {"matches": [True, False]}, DONE
                ),
                VIEW_REQUEST,
            )
            final = other["classes"][0]["rule_test"]
            self.assertTrue(final["retested"])
            self.assertEqual(final["total"], 4)
            self.assertEqual([r["passed"] for r in final["tests"]], [True, True])
            checks = [event(m, other, e)["output"] for e in other["events"] if e["tool"] == "test_view"]
            self.assertEqual([x["stats"]["false_hits"] for x in checks], [1, 0])
            self.assertEqual(other["usage"]["calls"], 5)

    def test_evicted_directory_can_be_reopened_once_with_verified_handles(self):
        with sample() as (cfg, w), patch.object(session, "_MAX_HISTORY", 24):
            seed_projects(w)

            def reopen(messages):
                prior = next(
                    m["content"]
                    for m in messages
                    if m["role"] == "user" and "earlier_steps" in m["content"]
                )
                self.assertIn("全部可见知识", prior)
                self.assertIn("version", prior)
                return tool("list_views")

            m = service(
                cfg,
                tool("list_views"),
                tool("catalog", query="游戏开发"),
                reopen,
                tool("catalog", query="项目"),
                tool("list_views"),
                DONE,
            )
            job = launch(m, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            reads = [e for e in job["events"] if e.get("tool") == "list_views"]
            self.assertEqual([e["status"] for e in reads], ["ok", "ok", "error"])
            self.assertIn("重新查阅", reads[1]["summary"])
            self.assertEqual(
                event(m, job, reads[0])["output"], event(m, job, reads[1])["output"]
            )

    def test_evicted_write_and_immediate_repeat_are_still_rejected(self):
        with sample() as (cfg, w), patch.object(session, "_MAX_HISTORY", 24):
            one = tool("observe", title="需核对", detail="原件不足")
            j = launch(service(cfg, one, tool("list_views"), one, DONE), VIEW_REQUEST)
            self.assertEqual(
                [e["status"] for e in j["events"] if e["tool"] == "observe"],
                ["ok", "error"],
            )
            j = launch(
                service(cfg, tool("list_views"), tool("list_views"), DONE), VIEW_REQUEST
            )
            self.assertEqual(
                [e["status"] for e in j["events"] if e["tool"] == "list_views"],
                ["ok", "error"],
            )

    def test_catalogue_is_compact_for_the_model_only(self):
        with sample() as (cfg, w):
            seed_projects(w)

            def verify(messages):
                recent = messages[-1]["content"]
                self.assertIn("columns", recent)
                self.assertIn("summary", recent)
                return DONE

            m = service(cfg, tool("catalog", query="游戏开发"), verify)
            j = launch(m, VIEW_REQUEST)
            self.assertEqual(j["status"], "completed", j["summary"])
            step = next(e for e in j["events"] if e["tool"] == "catalog")
            self.assertIn("name", event(m, j, step)["output"]["found"][0])

    def test_token_limit_accounts_for_nested_checks_and_compaction(self):
        with sample() as (cfg, w):
            seed_projects(w)
            queue = []

            def over(context):
                return dict(content=json.dumps(DONE, ensure_ascii=False), usage={"total_tokens": 100001})

            m = manual.Manual(cfg, llm=over, spawn=queue.append)
            j = launch(m, dict(REQ, token_limit=100000))
            queue[0]()
            j = m.request("detail", related(j))
            self.assertEqual(j["status"], "failed")
            self.assertEqual(j["usage"]["tokens"], 100001)
            over_event = next(e for e in j["events"] if e["kind"] == "model")
            self.assertEqual(over_event["status"], "error")
            self.assertEqual(over_event["usage"]["total"], 100001)
            self.assertFalse(j["finished_batches"])
            with patch.object(session, "_MAX_HISTORY", 20):
                more = launch(service(cfg, FIND, tool("catalog", query="游戏"), DONE), VIEW_REQUEST)
                self.assertEqual(more["status"], "completed")
                self.assertTrue(any("整理历史" in e["label"] for e in more["events"]))

    def test_expired_or_old_job_and_clipped_result(self):
        with sample() as (cfg, w):
            m = service(cfg, FIND, interrupt)
            job = launch(m)
            with closing(db.connect(m.log.path)) as conn:
                conn.execute("UPDATE jobs SET status='running',lease=0")
            self.assertIsNotNone(m.request("detail", related(job))["recovery"])
            with closing(db.connect(m.log.path)) as conn:
                conn.execute("UPDATE jobs SET result=json_remove(result,'$.events','$._resume')")
            old = m.request("detail", related(job))
            self.assertEqual(old["events"], [])
            self.assertIsNone(old["recovery"])
            refused(lambda: m.request("event", dict(related(job), seq=1)), 404)
            value, clipped = activity._bounded(dict(text="界" * 50000))
            self.assertTrue(clipped)
            self.assertGreater(value["omitted_chars"], 0)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - failed} passed, {failed} failed")
    sys.exit(bool(failed))
