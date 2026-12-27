"""Context viewer projections use only snapshots and scoped, unexpired text."""

import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
from test_turn import _history, _message, _cfg, _fresh_world, _run, _plan_with, _recall_ok, FakeCall
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.data_context import inspect
from wxbot_studio.core.config import Config
from wxbot_studio.core.logging import public_text
from wxbot_studio.pipeline import preferences
from wxbot_studio.storage import worklog


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.w, self.ids = _fresh_world()
        self.addCleanup(self.w.close)
        self.path = Path(self.w.execute("PRAGMA database_list").fetchone()[2])
        self.cfg = Config(
            _cfg(
                paths=dict(world_db=str(self.path)),
                admin={"port": 8894, "show_examples": True},
                web_search={
                    "enabled": True,
                    "approved_queries": {str(self.ids["group"]): ["产品文档"]},
                },
            ),
            base_dir=self.path.parent,
        )
        self.a, self.g = self.ids["account"], self.ids["group"]
        self.owner, self.audience = worklog.identity(self.w, self.a, self.g)
        self.fake = FakeCall(reply_text="核对完毕，🔎第三章有改动。")
        self.profile = dict(
            preferences.DEFAULTS, persona="我是合成群聊助手。", capture=3
        )

    def capture(self):
        worklog.save(self.path, self.owner, 0, "activate", self.profile, "basis")

    def send(self, **kwargs):
        out = _run(
            self.w, self.ids, cfg=self.cfg, call=self.fake, persist_trace=True, **kwargs
        )
        self.assertTrue(out.trace.notes["persist"]["ok"])
        return dict(id=out.trace.trace_id, account=self.a, room=self.g)

    def test_public_example_is_fixed_fiction_and_has_no_active_links(self):
        host = "http://127.0.0.1:8894"
        with TestClient(create_app(self.cfg), base_url=host) as client:
            body = client.get("/examples/context").text
            self.assertIn("虚构群", body)
            self.assertIn("data-example=", body)
            self.assertNotIn('href="/context/', body)
            example = client.get("/static/turn-example.json").json()
            self.assertEqual(example["group"], "星桥创作社")
            self.assertEqual(example["totals"]["calls"], 2)
            self.assertEqual(
                example["calls"][1]["messages"][-1]["text"].count(
                    "岑舟把回信缝进灰帆下摆。"
                ),
                1,
            )
            self.assertEqual(
                example["compiled"]["sizes"]["passage_duplicates_dropped"], 1
            )
            for k in ("id", "account", "room", "owner", "expires", "retention"):
                self.assertNotIn(k, example)
            self.assertTrue(
                all(
                    "object" not in m and "reader" not in m
                    for m in example["compiled"]["materials"]
                )
            )
            self.assertNotIn("STUDIO_EVAL_KEY", str(example))
            self.assertEqual(
                self.w.execute("SELECT count(*) FROM turn_traces").fetchone()[0], 0
            )
            self.assertFalse(worklog.location(self.path).exists())

    def _check_range_hint(self, attached):
        for i in range(1, 5):
            _history(self.w, self.ids, f"post-{i}", f"{i}未保留的投稿" + "内容" * 80, 100 - i)
        for i in range(9):
            _history(self.w, self.ids, f"talk-{i}", "插话", 20 - i)
        args = self.send(message=_message(group_scope_id=self.g))
        result = inspect(self.cfg, args)
        prompt = self.fake.router_requests[0].messages[-1]["content"]
        self.assertEqual("【前文范围】" in prompt, attached)
        self.assertEqual(
            result["planning"]["numbered_posts"], dict(reply=4, planner=0, hinted=attached)
        )
        self.assertNotIn("未保留的投稿", str(result["planning"]))
        self.assertNotIn("wxid_alice", str(result["planning"]))

    def test_numbered_post_counts_survive_trace_without_body_retention(self):
        self.cfg.raw["router"].pop("max_input_tokens")
        self._check_range_hint(True)

    def test_legacy_small_cap_did_not_include_range_hint(self):
        self._check_range_hint(False)

    def test_excluded_domain_is_per_need_and_never_erases_recent_conversation(self):
        self.cfg.raw["router"].pop("max_input_tokens")
        stamp = "2026-12-10T00:00:00+00:00"
        for domain, text in (
            ("雾角港", "旧图标有金色描边"),
            ("山桥站", "新图标由弧线组成"),
        ):
            oid = self.w.execute(
                "INSERT INTO objects(object_type,scope_id,status,created_at,updated_at)"
                " VALUES('entity',?,'active',?,?)",
                (self.g, stamp, stamp),
            ).lastrowid
            self.w.execute(
                "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary)"
                " VALUES(?,?,'地图图标','item',?,?)",
                (oid, self.g, domain, text),
            )
        _history(self.w, self.ids, "mention", "雾角港我已经看过了", 10)
        self.fake.plan_text = _plan_with(
            [
                dict(
                    key="n1",
                    subject="其他项目的地图图标",
                    question="除雾角港外还有哪些外观",
                    sources=["entity"],
                    exclude_collections=["雾角港", "无中生有"],
                )
            ],
            filters={"entity_name": "地图图标"},
        )
        args = self.send(
            message=_message(
                "@示例助手 除了雾角港，还有哪种地图图标？", group_scope_id=self.g
            )
        )
        sizes = inspect(self.cfg, args)["compiled"]["sizes"]
        self.assertEqual(
            (sizes["collection_requested"], sizes["collection_applied"]), (2, 1)
        )
        self.assertEqual(sizes["collection_terms_removed"], 1)
        prompt = self.fake.reply_requests[0].messages[-1]["content"]
        self.assertIn("新图标由弧线组成", prompt)
        self.assertIn("雾角港我已经看过了", prompt)
        self.assertNotIn("旧图标有金色描边", prompt)
        self.assertNotIn("无中生有", prompt)
        self.assertNotIn("tools",self.fake.reply_requests[0].extra)

    def test_captured_offsets_for_timeline_outside_quote_and_asker(self):
        self.capture()
        _history(self.w, self.ids, "earlier", "夜航" * 1100, 420)
        for i in range(100):
            _history(self.w, self.ids, f"item-{i}", f"第{i}条插话", 200-i, "wxid_friend")
        args = self.send(message=_message(group_scope_id=self.g, quote_uid="earlier", sender_name="小鱼"))
        result = inspect(self.cfg, args)
        sizes = result["compiled"]["sizes"]
        self.assertEqual(sizes["recent_kept"], 100)
        self.assertEqual(sizes["outside_quotes"], 1)
        self.assertEqual(sizes["long_messages_preserved"], 1)
        texts = result["compiled"]["materials"]
        self.assertEqual(texts[0]["section"], "outside_quote")
        self.assertTrue(texts[0]["quoted"])
        self.assertTrue(texts[0]["text"].endswith("夜航" * 1100))
        self.assertIn("#1 ", texts[1]["text"])
        self.assertIn("#100 ", texts[100]["text"])
        self.assertEqual(texts[-2]["section"], "turn_info")
        self.assertIn("提问人：小鱼", texts[-2]["text"])
        self.assertEqual(texts[-1]["section"], "question")
        self.assertNotIn("wxid_friend", str(texts))

    def test_private_messages_materials_and_final(self):
        self.capture()
        args = self.send(recall=_recall_ok(self.g))
        result = inspect(self.cfg, args)
        self.assertEqual(result["visibility"], "captured")
        self.assertEqual(result["totals"]["total"], 1020)
        self.assertIn("合成群聊助手", result["calls"][1]["messages"][0]["text"])
        self.assertIn("第三章", result["calls"][1]["output"]["text"])
        self.assertIn("🔎", result["final"]["text"])
        self.assertTrue(result["calls"][1]["no_tools"])
        texts = result["compiled"]["materials"]
        self.assertTrue(
            any("河道改了" in it["text"] and it["origin"] == 1 for it in texts)
        )
        self.assertEqual(texts[-1]["section"], "question")
        self.assertTrue(result["retrieval"]["candidates"][0]["included"])
        self.assertNotIn("config_snapshot", str(result))
        self.assertNotIn("DEADBEEF", str(result))
        with patch(
            "wxbot_studio.storage.worklog.time.time", return_value=result["expires"] + 1
        ):
            after = inspect(self.cfg, args)
            self.assertEqual(after["visibility"], "summary")
            self.assertEqual(after["final"]["text"], "")
            self.assertNotIn("合成群聊助手", str(after))
            self.assertNotIn("河道改了", str(after))
            self.assertEqual(after["totals"], result["totals"])

    def test_scoped_api_no_cache_no_csrf_and_no_cross_group(self):
        self.capture()
        args = self.send()
        host = "http://127.0.0.1:8894"
        with TestClient(create_app(self.cfg), base_url=host) as client:
            page = client.get("/context/" + args["id"])
            self.assertIn("本轮上下文", page.text)
            self.assertNotIn("合成群聊助手", page.text)
            token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
            headers = {"origin": host, "x-csrf-token": token}
            self.assertEqual(client.post("/api/context", json=args).status_code, 403)

            def post(**kw):
                return client.post(
                    "/api/context", json=dict(args, **kw), headers=headers
                )

            self.assertEqual(post().headers["cache-control"], "no-store")
            self.assertEqual(post(id="unrelated").status_code, 404)
            for kw in (
                dict(room=4),
                dict(account=100),
                dict(url="unsafe"),
                dict(room=False),
            ):
                self.assertIn(post(**kw).status_code, (400, 403))
            self.w.execute("UPDATE account_groups SET state='inactive'")
            self.assertEqual(post().status_code, 403)

    def test_tools_and_injection_are_separate(self):
        self.capture()
        need = dict(
            key="docs",
            subject="软件",
            question="文档在哪里",
            sources=["web"],
            public_query="产品文档",
        )
        self.fake.plan_text = _plan_with([need], need_web=True)
        args = self.send(
            web_search=lambda *a, **kw: [
                dict(
                    title="说明",
                    url="https://example.invalid/doc",
                    snippet="外部文档示例",
                )
            ]
        )
        result = inspect(self.cfg, args)
        self.assertEqual(result["web"]["calls"], 1)
        self.assertEqual(len(result["web"]["attempts"]), 1)
        self.assertEqual(result["web"]["attempts"][0]["hits"], 1)
        self.assertGreaterEqual(result["web"]["attempts"][0]["elapsed"], 0)
        self.assertEqual(result["web"]["compiled"], 1)
        self.assertEqual(
            result["web"]["searches"], [dict(text="产品文档", status="ok")]
        )
        self.assertIn("外部文档示例", str(result["compiled"]["materials"]))
        self.assertEqual(result["totals"]["calls"], 2)
        self.assertTrue(result["calls"][1]["no_tools"])

    def test_legacy_only_metadata_never_reconstructed(self):
        args = self.send()
        self.w.execute(
            "UPDATE turn_traces SET trace_json=?",
            (
                json.dumps(
                    {
                        "notes": {
                            "l4": {
                                "roles": ["system", "user"],
                                "extra": {"secret": "legacy-secret"},
                            }
                        },
                        "usage": {
                            "l1": {"total_tokens": 200},
                            "l4": {"total_tokens": 300},
                        },
                        "packet": {
                            "sections": {"persona": 500, "recent_timeline": 1200}
                        },
                        "config_snapshot": {"bot.persona": "do-not-show"},
                        "reply": {"chars": 25},
                    }
                ),
            ),
        )
        self.capture()
        old = inspect(self.cfg, args)
        self.assertEqual(old["visibility"], "summary")
        self.assertNotIn("do-not-show", str(old))
        self.assertNotIn("legacy-secret", str(old))
        self.assertEqual(old["totals"]["total"], 500)
        self.assertEqual(old["compiled"]["sections"][0]["chars"], 500)
        self.assertFalse(any("text" in m for c in old["calls"] for m in c["messages"]))
        self.w.execute("UPDATE turn_traces SET trace_json='not JSON'")
        self.assertFalse(inspect(self.cfg, args)["valid"])

    def test_private_raw_strings_and_active_change(self):
        self.capture()
        self.fake.reply_text = (
            "答复。<think>invisible</think> Authorization: Bearer nonstandard_key"
        )
        result = inspect(self.cfg, self.send())
        self.assertNotIn("invisible", str(result))
        self.assertNotIn("nonstandard_key", str(result))
        self.assertNotIn(
            "critically-private",
            public_text('{"reasoning_content":"critically-private"}'),
        )
        self.w.execute("UPDATE accounts SET subject_wxid='changed'")
        result = inspect(self.cfg, dict(account=self.a, room=self.g, id=result["id"]))
        self.assertEqual(result["visibility"], "summary")

    def test_untrusted_legacy_metrics_are_redacted_and_only_numeric_values_pass(self):
        args = self.send()
        self.w.execute(
            "UPDATE turn_traces SET trace_json=?",
            (
                json.dumps(
                    {
                        "recall": {
                            "channels": {
                                "sk-this-must-be-hidden": 3,
                                "fts": 2,
                                "other": "unsafe value",
                            }
                        },
                        "config_snapshot": {"token": "never"},
                    }
                ),
            ),
        )
        detail = inspect(self.cfg, args)
        self.assertEqual(detail["retrieval"]["channels"]["fts"], 2)
        for secret in ("this-must-be-hidden", "unsafe value", "never"):
            self.assertNotIn(secret, str(detail))

    def test_partial_text_does_not_fabricate_ranges(self):
        self.capture()
        with patch("wxbot_studio.pipeline.recording.MAX_TEXT", 1):
            args = self.send(recall=_recall_ok(self.g))
        result = inspect(self.cfg, args)
        self.assertTrue(result["calls"][1]["messages"][-1]["truncated"])
        self.assertEqual(result["compiled"]["materials"], [])
        self.assertIn("河道改了", str(self.fake.reply_requests[0].messages))
        self.assertNotIn("河道改了", str(result))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
