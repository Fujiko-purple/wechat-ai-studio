"""Exercise the native governance loop with a temporary world and a mock HTTP transport."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import MODEL, REQ, SCOPE, launch, sample
from test_discovery import seed
from wxbot_studio.curator import manifest
from wxbot_studio.curator.manual import Manual
from wxbot_studio.curator.native_tools import Pinned

CATALOG = dict(SCOPE, model=MODEL, mode="catalog", task="核对观测设备与现象，说明仍缺哪些资料。")
KEY = "synthetic-native-only"
REJECTED = "discard-invalid-input"
PRIVATE = "discard-private-provider-data"


def call(name, args, ref="call_read"):
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return dict(id=ref, type="function", function=dict(name=name, arguments=raw))


def reply(*calls, content=None, reason="tool_calls"):
    message = dict(role="assistant", tool_calls=list(calls), content=content, reasoning_content=PRIVATE)
    return dict(choices=[dict(message=message, finish_reason=reason)], usage=dict(total_tokens=100))


READ = reply(call("catalog", dict(any=["望远镜", "夜空"], limit=8)))
FINISH = reply(call("finish", dict(summary="已核对现有条目，未确认的资料留待补充。"), "call_end"))


def schema(body):
    return {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}


def executed(job):
    return [e["tool"] for e in job["events"] if e["kind"] == "tool" and e["status"] == "ok"]


class NativePlannerTest(unittest.TestCase):
    def execute(self, cfg, *responses, req=CATALOG):
        bodies, auth = [], []
        plain = Mock(side_effect=AssertionError("unexpected non-native fallback"))

        def handle(request):
            bodies.append(json.loads(request.content))
            auth.append(request.headers.get("authorization"))
            item = responses[len(bodies) - 1]
            if isinstance(item, int):
                return httpx.Response(item, json={"error": PRIVATE})
            return httpx.Response(200, json=item)

        with (
            patch.dict("os.environ", {"STUDIO_EVAL_KEY": KEY}),
            httpx.Client(transport=httpx.MockTransport(handle), trust_env=False) as client,
            patch("wxbot_studio.curator.session.time.sleep"),
        ):
            m = Manual(cfg, spawn=lambda fn: fn(), llm=Pinned(plain, client))
            job = launch(m, req)
            with m.log.open() as log:
                journal = [r[0] for r in log.execute("SELECT body FROM activity_details")]
                journal += [r[0] for r in log.execute("SELECT result FROM jobs")]

        plain.assert_not_called()
        self.assertEqual(job["usage"]["calls"], len(bodies))
        self.assertEqual(auth, ["Bearer " + KEY] * len(bodies))
        for body in bodies:
            self.assertEqual(body["model"], MODEL)
            self.assertEqual(body["tool_choice"], "required")
            self.assertIs(body["parallel_tool_calls"], False)
        stored, outbound = str((job, journal)), str(bodies)
        for value in (PRIVATE, REJECTED, KEY, "绝不能发给模型的外群测试标志"):
            self.assertFalse(value in stored or value in outbound, "private fixture data leaked")
        for value in ("tool_call_id", "call_read", "call_end"):
            self.assertFalse(value in stored, "provider call identifier persisted")
        return job, bodies

    def pairs(self, body):
        messages = body["messages"]
        result = []
        for index, message in enumerate(messages):
            if message.get("tool_calls"):
                self.assertEqual(message["role"], "assistant")
                self.assertEqual(len(message["tool_calls"]), 1)
                self.assertEqual(messages[index + 1]["role"], "tool")
            if message["role"] == "tool":
                self.assertGreater(index, 0)
                request = messages[index - 1]["tool_calls"][0]
                self.assertEqual(request["id"], message["tool_call_id"])
                fn = request["function"]
                result.append((fn["name"], json.loads(fn["arguments"]), message["content"]))
        return result

    def test_flat_read_schema_and_govern_deliver_paired_receipts_then_finish(self):
        with sample() as (cfg, world):
            ids = seed(world)
            plan = dict(tool="plan", arguments=dict(steps=["核对设备与现象"], current=1))
            job, bodies = self.execute(
                cfg, READ,
                reply(call("inspect_many", dict(ids=ids[:2]), "call_batch")),
                reply(call("govern", plan, "call_plan")), FINISH,
            )
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(executed(job), ["catalog", "inspect_many", "plan"])
            self.assertEqual(job["usage"]["tokens"], 400)
            fields = schema(bodies[0])
            read_fields = dict(catalog="any", inspect="id", inspect_many="ids", find="query", list_views="page")
            self.assertEqual(set(fields), {*read_fields, "govern", "finish"})
            for name, field in read_fields.items():
                self.assertIn(field, fields[name]["properties"])
                self.assertNotIn("arguments", fields[name]["properties"])
            other = fields["govern"]["properties"]["tool"]["enum"]
            self.assertIn("plan", other)
            self.assertFalse(set(other) & {"approve", "draft", "submit", "catalog", "finish"})
            self.assertEqual(fields["finish"]["required"], ["summary"])
            pairs = self.pairs(bodies[-1])
            self.assertEqual([p[0] for p in pairs], ["catalog", "inspect_many", "govern"])
            self.assertIn("望远镜", pairs[0][2])
            self.assertEqual(pairs[1][1], {"ids": ids[:2]})
            self.assertEqual(pairs[2][1], plan)
            self.assertIn('tool="plan"', pairs[2][2])
            self.assertNotIn("reading_status", pairs[2][2])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_reject_the_entire_turn_and_allow_a_fresh_call(self):
        invalid = [
            reply(call("find", dict(query=REJECTED)), call("finish", dict(summary="提前结束"), "call_stop")),
            reply(call("finish", dict(summary=REJECTED)), content=REJECTED),
            reply(call("find", dict(query=REJECTED)), reason="length"),
            reply(call("unknown", dict(summary=REJECTED))),
            reply(call("govern", dict(tool="approve", arguments=dict(id=REJECTED)))),
            reply(call("govern", dict(tool="plan", arguments=None))),
            reply(call("finish", dict(summary=REJECTED, extra=True))),
            reply(call("find", dict(query=REJECTED, extra=True))),
            reply(call("find", dict(query=KEY))),
            reply(call("find", '{"query":"' + REJECTED + '","query":"夜空"}')),
            reply(call("find", REJECTED)),
            reply(call("find", dict(query=REJECTED), "bad id")),
            reply(call("find", dict(query="夜空"), KEY)),
            reply(content=json.dumps(dict(done=True, summary=REJECTED)), reason="stop"),
        ]
        for i, malformed in enumerate(invalid):
            with self.subTest(case=i), sample() as (cfg, world):
                fresh = reply(call("catalog", dict(query="夜空"), "call_fresh"))
                job, bodies = self.execute(cfg, malformed, fresh, FINISH)
                self.assertEqual(job["status"], "completed", job["summary"])
                self.assertEqual(len(bodies), 3)
                self.assertEqual(executed(job), ["catalog"])
                self.assertIn("refused", str(bodies[1]["messages"]))
                for _, args, receipt in self.pairs(bodies[1]):
                    self.assertEqual(args, {})
                    self.assertIn("refused", receipt)
                self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_only_the_read_function_is_used_and_unissued_cursor_is_correctable(self):
        with sample() as (cfg, world):
            intro = reply(call("catalog", dict(query="夜空")), content=PRIVATE)
            wrong = reply(call("catalog", dict(cursor="c1:" + "d" * 64 + ":3")))
            job, bodies = self.execute(cfg, intro, wrong, FINISH)
            self.assertEqual(job["status"], "completed")
            self.assertIn("不匹配", str(bodies[-1]["messages"]))
            self.assertEqual(executed(job), ["catalog"])

    def test_valid_id_with_bad_parameters_gets_empty_arguments_and_corrective_hint(self):
        with sample() as (cfg, world):
            ids = seed(world)
            job, bodies = self.execute(
                cfg, reply(call("inspect_many", dict(ids=[]), "call_bad")),
                reply(call("inspect_many", dict(ids=ids[:2]), "call_fixed")), FINISH,
            )
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(executed(job), ["inspect_many"])
            [(name, args, receipt)] = self.pairs(bodies[1])
            self.assertEqual((name, args), ("inspect_many", {}))
            self.assertNotIn("已收到条目内容", str(bodies[1]))
            self.assertIn("已收到条目内容", str(bodies[2]))
            for field in ("refused", "hint", "ids"):
                self.assertIn(field, receipt)

    def test_early_finish_cannot_bypass_mandatory_comparison(self):
        with sample() as (cfg, world):
            req = dict(CATALOG, compare_ids=seed(world)[:2])
            opinion = dict(tool="record_comparison", arguments=dict(outcome="separate", reason="两条分别描述设备和现象。"))
            job, bodies = self.execute(cfg, FINISH, reply(call("govern", opinion, "call_result")), req=req)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(executed(job), ["inspect_many", "record_comparison"])
            self.assertEqual(self.pairs(bodies[0]), [])
            self.assertNotIn("list_views", schema(bodies[0]))
            [(name, args, receipt)] = self.pairs(bodies[1])
            self.assertEqual((name, args), ("finish", {}))
            self.assertIn("record_comparison", receipt)

    def test_three_errors_after_read_lock_the_next_request_to_finish(self):
        errors = [reply(call("find", "invalid", f"call_{i}")) for i in range(3)]
        for end, status in ((FINISH, "completed"), (reply(call("find", dict(query="夜空"))), "failed")):
            with self.subTest(status=status), sample() as (cfg, world):
                seed(world)
                job, bodies = self.execute(cfg, READ, *errors, end)
                self.assertEqual(job["status"], status, job["summary"])
                self.assertEqual(len(bodies), 5)
                self.assertEqual(set(schema(bodies[-1])), {"finish"})
                self.assertEqual(executed(job), ["catalog"])
        with sample() as (cfg, _):
            job, bodies = self.execute(cfg, *errors, FINISH)
            self.assertEqual((job["status"], len(bodies)), ("failed", 3))

    def test_transient_retry_reuses_context_without_reexecuting_the_tool(self):
        for code in (429, 502):
            with self.subTest(code=code), sample() as (cfg, _):
                job, bodies = self.execute(cfg, READ, code, FINISH)
                self.assertEqual(job["status"], "completed", job["summary"])
                self.assertEqual(job["usage"]["unknown_calls"], 1)
                self.assertEqual(job["usage"]["tokens"], 200)
                self.assertEqual(bodies[1], bodies[2])
                self.assertEqual(executed(job), ["catalog"])

    def test_no_retry_on_auth_error_or_exhausted_attempts_or_budget(self):
        for code, budget, attempts in ((401, 12, 1), (502, 12, 2), (429, 1, 1)):
            limit = dict(manifest.BUDGETS["standard"], calls=budget)
            with (
                self.subTest(code=code),
                sample() as (cfg, _),
                patch.dict(manifest.BUDGETS, {"standard": limit}),
            ):
                job, bodies = self.execute(cfg, code, code, FINISH, req=REQ)
                self.assertEqual((job["status"], len(bodies)), ("failed", attempts))
                self.assertEqual(job["processed"], 0)
                self.assertFalse(executed(job))

    def test_compaction_and_recovery_never_replay_orphan_or_old_call_ids(self):
        with sample() as (cfg, world), patch("wxbot_studio.curator.session._MAX_HISTORY", 1):
            seed(world)
            failed, bodies = self.execute(cfg, READ, reply(call("find", dict(query="夜空"), "call_next")), 401)
            self.assertEqual(failed["status"], "failed")
            self.assertIn("earlier_steps", str(bodies[-1]["messages"]))
            self.assertEqual([p[0] for p in self.pairs(bodies[-1])], ["find"])
            self.assertNotIn("call_read", str(bodies[-1]))
            request = dict(CATALOG, parent=failed["id"], recover=True)
            job, resumed = self.execute(cfg, FINISH, req=request)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertTrue(any(e["label"].startswith("重验") for e in job["events"]))
            self.assertEqual(self.pairs(resumed[0]), [])
            self.assertNotIn("call_next", str(resumed))
            self.assertNotIn("提交 done", str(resumed))
            self.assertFalse(any(m["role"] == "assistant" for m in resumed[0]["messages"]))


if __name__ == "__main__":
    unittest.main()
