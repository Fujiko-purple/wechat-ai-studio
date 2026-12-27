"""Search against httpx transports only. Even a request to a public endpoint is a test failure."""

from pathlib import Path
import sys
import json
import asyncio
import unittest
from unittest.mock import patch
import httpx

sys.path.insert(0, str(Path(__file__).parent))
from test_turn import _run, _fresh_world, _cfg, _plan_with, _recall_ok, FakeCall
from wxbot_studio.core.config import Config
from wxbot_studio.context.web_search import search_public
from wxbot_studio.runtime.inbox import Stale
from wxbot_studio.search.plan import parse_search_plan
from wxbot_studio.storage import worklog
from wxbot_studio.search import public_providers as providers, public_settings as policy
from wxbot_studio.admin import data_public_search as admin
from wxbot_studio.admin.data_studio import StudioError

KEYS = {k: "dummy-for-search-" + k for k in policy.VENDORS}
QUERY = "台北市天气公开预报"
URL = "https://example.org/page"
RESULT = {"title": "今日天气", "url": URL, "content": "周末可能下雨"}


def response():
    return httpx.Response(200, json={"results": [RESULT]})


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.w, self.scope = _fresh_world()
        self.addCleanup(self.w.close)
        self.path = Path(self.w.execute("PRAGMA database_list").fetchone()[2])
        self.cfg = Config(
            raw=_cfg(paths={"world_db": str(self.path)}), base_dir=self.path.parent
        )
        self.account, self.room = self.scope["account"], self.scope["group"]
        self.owner, self.group = worklog.identity(self.w, self.account, self.room)
        self.conf = dict(
            policy.defaults(),
            chain=[dict(provider=key, timeout=n + 1) for n, key in enumerate(KEYS)],
            enabled=True,
            groups=[dict(room=self.room, queries=[QUERY, "天气"])],
            daily=1,
        )
        self.keys = patch.object(
            policy,
            "credentials_for",
            side_effect=lambda log, owner, selected: {k: KEYS[k] for k in selected},
        )
        self.keys.start()
        self.addCleanup(self.keys.stop)
        with worklog.open_work(self.path, write=True) as log:
            policy.save(log, self.w, self.account, 0, self.conf)

    def api(self, action, **extra):
        return admin.dispatch(self.cfg, action, dict(account=self.account, **extra))

    def chain(self, handle):
        return providers.for_group(
            self.cfg,
            self.w,
            self.account,
            self.room,
            transport=httpx.MockTransport(handle),
        )

    def test_three_attempts_then_cached_answer_count_once_and_no_other_scope(self):
        events = []

        def check(r):
            events.append(r)
            if len(events) == 1:
                return httpx.Response(429, content=b"retry")
            if len(events) == 2:
                return httpx.Response(200, json={"results": []})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": URL,
                            "title": "公告",
                            "excerpts": ["来自网页", "第二段"],
                        }
                    ]
                },
            )

        chain = self.chain(check)
        self.assertEqual(chain("未同意的词", timeout_ms=5000), [])
        self.assertEqual(events, [])
        result = chain(QUERY, timeout_ms=10000)
        self.assertIn("来自网页", result[0]["snippet"])
        self.assertEqual(
            [v["status"] for v in chain.last["vendors"]], ["rate", "empty", "ok"]
        )
        self.assertEqual(len(events), 3)
        for (key, secret), req in zip(KEYS.items(), events, strict=True):
            self.assertEqual(str(req.url), policy.VENDORS[key].url)
            self.assertEqual(
                req.headers.get("x-api-key", req.headers.get("authorization")),
                ("Bearer " if key == "tavily" else "") + secret,
            )
            self.assertNotIn("cookie", req.headers)
            self.assertNotIn(secret, req.content.decode())
            self.assertTrue(
                all(v not in str(req.headers) for v in KEYS.values() if v != secret)
            )
            body = json.loads(req.content)
            self.assertEqual(body.get("query", body.get("objective")), QUERY)
            if key == "parallel":
                self.assertEqual(body["search_queries"], [QUERY])
        chain = self.chain(check)
        self.assertEqual(chain(QUERY, timeout_ms=5000), result)
        self.assertEqual(chain.last["status"], "cache")
        self.assertEqual(chain("天气", timeout_ms=5000), [])
        self.assertEqual(chain.last["status"], "daily_limit")
        self.assertEqual(len(events), 3)
        self.assertEqual(self.api("open")["rooms"][0]["today"], 1)
        self.assertFalse(any(s in str(chain.last) for s in KEYS.values()))

    def test_redirect_no_secret_echo_and_authorization_removal_during_call(self):
        seen = []

        def handler(r):
            seen.append(r)
            if len(seen) == 1:
                return httpx.Response(302, headers={"location": URL})
            with worklog.open_work(self.path, write=True) as log:
                policy.save(
                    log, self.w, self.account, 1, dict(self.conf, enabled=False)
                )
            return response()

        req = self.chain(handler)
        self.assertEqual(req(QUERY, timeout_ms=5000), [])
        self.assertEqual(len(seen), 2)
        self.assertEqual(req.last["status"], "changed")
        self.assertIsNone(self.chain(handler))

    def test_changing_group_identity_interrupts_remaining_calls(self):
        called = []

        def handler(req):
            called.append(req)
            self.w.execute(
                "UPDATE groups SET wx_group_id='changed' WHERE scope_id=?", (self.room,)
            )
            return httpx.Response(500)

        chain = self.chain(handler)
        self.assertFalse(chain(QUERY, timeout_ms=5000))
        self.assertEqual([r["status"] for r in chain.last["vendors"]], ["http_error"])
        self.assertEqual(chain.last["status"], "changed")
        self.assertEqual(len(called), 1)

    def test_trial_tickets_quota_and_disabled_by_default(self):
        body = dict(version=1, room=self.room, query=QUERY)
        self.assertRaises(StudioError, self.api, "check", **dict(body, query="别的群"))
        receipt = self.api("check", **body)
        self.assertNotIn("dummy-for", str(receipt))
        path = self.chain(lambda req: response())
        with patch.object(providers, "for_group", return_value=path):
            click = dict(body, confirm=True, ticket=receipt["ticket"])
            with self.assertRaises(worklog.Conflict):
                self.api("test", **dict(click, query="天气"))
            checked = self.api("test", **click)
            self.assertEqual(checked["attempt"]["status"], "ok")
            self.assertRaises(worklog.Conflict, self.api, "test", **click)
        state = self.api("open")
        disabled = dict(version=1, value=dict(state["value"], enabled=False))
        preview = self.api("review", **disabled)
        with self.assertRaises(worklog.Conflict):
            self.api(
                "save",
                version=1,
                value=self.conf,
                ticket=preview["ticket"],
                confirm=True,
            )
        after = self.api("save", **disabled, ticket=preview["ticket"], confirm=True)
        self.assertEqual(after["version"], 2)
        self.assertRaises(worklog.Conflict, self.api, "review", **disabled)
        self.assertFalse(any(secret in str(after) for secret in KEYS.values()))

    def test_no_hidden_payloads_or_raw_keys_in_queries(self):
        for term in (
            "x\n隐私",
            "https://example.com",
            "wxid_forbidden",
            "dummy-for-search-tavily",
        ):
            with self.assertRaises(ValueError):
                self.api(
                    "review",
                    version=1,
                    value=dict(
                        self.conf, groups=[dict(room=self.room, queries=[term])]
                    ),
                )
        for bad in (
            dict(provider="arbitrary", timeout=12),
            dict(provider="exa", timeout=True),
            dict(provider="parallel", url=URL, timeout=8),
        ):
            with self.assertRaises(ValueError):
                self.api("review", version=1, value=dict(self.conf, chain=[bad]))
        self.assertRaises(
            ValueError, self.api, "review", version=1, value=dict(self.conf, groups=[])
        )
        self.assertFalse(policy.defaults()["enabled"])

    def test_timeout_is_hard_and_response_cannot_inject_secrets(self):
        async def never(_req):
            await asyncio.sleep(2)
            return response()

        result = asyncio.run(
            providers._fetch(
                "exa", KEYS["exa"], QUERY, 0.02, httpx.MockTransport(never)
            )
        )
        self.assertEqual(result, ("timeout", []))
        result = providers.normalize(
            dict(
                results=[
                    dict(RESULT, url="file:///x"),
                    dict(RESULT, url="http://127.0.0.1/"),
                    dict(RESULT, title=KEYS["exa"]),
                    dict(RESULT, content=None, highlights=["有用节选"]),
                ]
            ),
            tuple(KEYS.values()),
        )
        self.assertEqual([r["snippet"] for r in result], ["有用节选"])

    def two_queries(self):
        return parse_search_plan(_plan_with([
            dict(key=str(i), subject="天气", question="查询天气", sources=["web"], public_query=query)
            for i, query in enumerate((QUERY, "天气"))
        ], need_web=True)).plan

    def test_task_guard_stops_backup_vendors_and_subsequent_queries(self):
        calls = []
        stopped = False
        interrupted = Stale("任务已暂停")
        def guard():
            if stopped:
                raise interrupted
        def fetch(req):
            nonlocal stopped
            calls.append(req)
            stopped = True
            return httpx.Response(500)
        client = self.chain(fetch)
        with self.assertRaises(Stale) as caught:
            search_public(self.two_queries(), group=self.room,
                          config=client.runtime_config(), search=client, guard=guard)
        self.assertIs(caught.exception, interrupted)
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["status"] for r in client.last["vendors"]], ["http_error"])

    def test_task_guard_stops_next_query_after_plain_search_fails(self):
        calls = []
        stopped = False
        def guard():
            if stopped:
                raise Stale("任务已结束")
        def fetch(query, *, timeout_ms):
            nonlocal stopped
            calls.append(query)
            stopped = True
            raise TimeoutError()
        config = dict(enabled=True, approved_queries={str(self.room): [QUERY, "天气"]},
                      max_calls=2, timeout_ms=4000)
        with self.assertRaises(Stale):
            search_public(self.two_queries(), group=self.room, config=config,
                          search=fetch, guard=guard)
        self.assertEqual(calls, [QUERY])

    def test_task_guard_precedes_cached_answer_and_quota_reservation(self):
        calls = []
        def fetch(req):
            calls.append(req)
            return response()
        client = self.chain(fetch)
        self.assertTrue(client(QUERY, timeout_ms=5000))
        def stopped():
            raise Stale("任务已暂停")
        with patch.object(client, "_reserve", wraps=client._reserve) as reserve:
            with self.assertRaises(Stale):
                client(QUERY, timeout_ms=5000, guard=stopped)
            reserve.assert_not_called()
        self.assertEqual(len(calls), 1)

    def test_search_configuration_change_remains_an_incomplete_search(self):
        calls = []
        def fetch(req):
            calls.append(req)
            with worklog.open_work(self.path, write=True) as log:
                policy.save(log, self.w, self.account, 1, dict(self.conf, enabled=False))
            return httpx.Response(500)
        client = self.chain(fetch)
        result, report = search_public(self.two_queries(), group=self.room,
            config=client.runtime_config(), search=client, guard=lambda: None)
        self.assertEqual(result, [])
        self.assertEqual(report["status"], "incomplete")
        self.assertTrue(all(v == "changed" for v in report["results"].values()))
        self.assertEqual(len(calls), 1)

    def test_turn_uses_provider_after_planning_and_before_tool_free_reply(self):
        hits = []

        def fetch(req):
            hits.append(json.loads(req.content))
            return response()

        client = self.chain(fetch)

        def turn(query):
            need = dict(
                key="w",
                subject="天气",
                question="查询天气",
                sources=["web"],
                public_query=query,
            )
            ai = FakeCall(plan_text=_plan_with([need], need_web=True))
            with patch.object(providers, "for_group", return_value=client):
                outcome = _run(
                    self.w,
                    self.scope,
                    cfg=self.cfg,
                    call=ai,
                    recall=_recall_ok(self.room),
                )
            return outcome, ai

        outcome, ai = turn(QUERY)
        self.assertEqual(len(ai.requests), 2)
        self.assertFalse(getattr(ai.requests[-1], "tools", None))
        self.assertEqual(hits[0]["query"], QUERY)
        self.assertNotIn("messages", hits[0])
        self.assertIn("周末可能下雨", str(ai.requests[-1].messages))
        self.assertEqual(outcome.trace.notes["web"]["provider_calls"], 1)
        self.assertNotIn("dummy-for-search", outcome.trace.to_json())
        repeat, _ = turn(QUERY)
        self.assertEqual(repeat.trace.notes["web"]["cache_hits"], 1)
        rejected, ai = turn("未经核对的群记录")
        self.assertEqual(rejected.trace.notes["web"]["calls"], 0)
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
