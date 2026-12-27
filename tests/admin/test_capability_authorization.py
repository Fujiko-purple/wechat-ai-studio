"""R7 · 显式能力探测后端的授权、输入白名单与回写前重验回归。

只使用临时合成世界/工作库和 tests/llm/test_streaming.py 的临时回环 stub_server；
不调用真实模型、外网、默认服务或管理台 UI。
"""
from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for _p in (
    ROOT / "src",
    ROOT / "tests",
    ROOT / "tests" / "pipeline",
    ROOT / "tests" / "llm",
    ROOT / "tests" / "admin",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_admin_app import _fixture, NOW, db  # noqa: E402
from test_streaming import (  # noqa: E402
    _DONE,
    _chunk,
    _end_chunks,
    _send_json,
    _start_sse,
    _write_chunk,
    stub_server,
)
from wxbot_studio.llm import capabilities, catalog  # noqa: E402
from wxbot_studio.admin import data_services  # noqa: E402
from wxbot_studio.storage import worklog  # noqa: E402

SECRET = "SECRET_SENTINEL"
RAW_SENTINEL = "RAW_RESPONSE_NEVER_RETURNED"


def _ok_sse(h, payload):
    _start_sse(h)
    _write_chunk(h, _chunk("OK", role="assistant"))
    _write_chunk(h, _chunk(finish="stop"))
    _write_chunk(h, _chunk(choices_empty=True, usage={
        "prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
    }))
    _write_chunk(h, _DONE)
    _end_chunks(h)


class CapabilityAuthorizationTest(unittest.TestCase):
    def setUp(self):
        self.path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.world = self.path / "world.db"
        self.work = worklog.location(self.world)
        self.headers = {
            "origin": base,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"',
                self.client.get("/assistant").text,
            )[1],
        }
        self.choice = dict(
            provider="alpha",
            model="a",
            timeout=9,
            window=5000,
            output=1200,
            effort="off",
            use_streaming=True,
            connect_timeout_s=1.2,
            first_response_timeout_s=2.2,
            stall_timeout_s=3.2,
        )

    def _startup(self, url):
        self.cfg.raw.update(
            dict(
                bot={"persona": "测试机器人。"},
                llm={
                    "providers": [
                        dict(
                            provider="alpha",
                            model_id="a",
                            context_window=10000,
                            base_url=url,
                            api_key=SECRET,
                            max_output_tokens=800,
                            supports_streaming=True,
                            declared_capabilities={"tools": False},
                        )
                    ]
                },
            )
        )

    def _post(self, action, body):
        return self.client.post(
            "/api/services/" + action, headers=self.headers, json=body
        )

    def _caps(self, **over):
        body = dict(
            account=3,
            name="alpha",
            version=0,
            confirm=True,
            choice=dict(self.choice),
        )
        body.update(over)
        return self._post("capabilities", body)

    def _probe(self, **over):
        body = dict(
            account=3,
            name="alpha",
            version=0,
            confirm=True,
            choice=dict(self.choice),
            features=["streaming", "stream_usage", "tools"],
        )
        body.update(over)
        return self._post("probe", body)

    def _save_managed(self, url, name="探测服务", model="a", timeout=9):
        return self._post(
            "save",
            dict(
                account=3,
                name=name,
                version=0,
                confirm=True,
                enabled=True,
                secret="",
                settings=dict(
                    address=url,
                    model=model,
                    timeout=timeout,
                    window=5000,
                    output=1200,
                ),
            ),
        )

    def _managed_choice(self, name="探测服务", model="a", timeout=9):
        return dict(
            provider=name,
            model=model,
            timeout=timeout,
            window=5000,
            output=1200,
            effort="off",
            use_streaming=True,
            connect_timeout_s=1.2,
        )

    def _scoped_rows(self):
        if not self.work.is_file():
            return []
        conn = sqlite3.connect(self.work)
        try:
            if not worklog.exists(conn, capabilities.SCOPED_OBSERVATION_TABLE):
                return []
            return conn.execute(
                "SELECT owner, config_version, record FROM "
                + capabilities.SCOPED_OBSERVATION_TABLE
                + " ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _second_account(self):
        with closing(db.connect(self.world)) as world:
            cur = world.execute(
                "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account','acc-cap-2',?)",
                (NOW,),
            )
            sid = int(cur.lastrowid)
            world.execute(
                "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
                " enabled, created_at, updated_at) VALUES(?, 'account', 'acc-cap-2', 'wxid_cap2',"
                " '第二账号', 1, ?, ?)",
                (sid, NOW, NOW),
            )
            world.commit()
            return sid

    def test_unconfirmed_malformed_and_extra_address_or_key_never_sends_or_creates_workdb(self):
        with stub_server(_ok_sse) as (url, seen):
            self._startup(url)
            choice = dict(self.choice)
            cases = [
                ("capabilities", dict(account=3, name="alpha", version=0, confirm=False, choice=choice)),
                ("probe", dict(account=3, name="alpha", version=0, confirm=False, choice=choice, features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm="true", choice=choice, features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=[])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["unknown"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features="streaming")),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming", 1])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, base_url=url), features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, address=url), features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, api_key=SECRET), features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, headers={"X-Override": "1"}), features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, provider="beta"), features=["streaming"])),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming"], base_url=url)),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming"], address=url)),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming"], api_key=SECRET)),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming"], headers={})),
                ("probe", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, features=["streaming"], before_request="not-a-callback")),
                ("capabilities", dict(account=3, name="alpha", version=0, confirm=True, choice=choice, base_url=url)),
                ("capabilities", dict(account=3, name="alpha", version=0, confirm=True, choice=dict(choice, api_key=SECRET))),
            ]
            for action, body in cases:
                with self.subTest(action=action, body=body):
                    response = self._post(action, body)
                    self.assertGreaterEqual(response.status_code, 400, response.text)
                    self.assertLess(response.status_code, 500, response.text)
                    self.assertEqual(seen, [], "非法/未确认请求不得外发")
                    self.assertFalse(self.work.exists(), "失败校验不得创建或写入工作库")
                    self.assertNotIn(SECRET, response.text)

    def test_non_account_and_other_account_managed_service_are_denied_without_probe(self):
        with stub_server(_ok_sse) as (url, seen):
            self._startup(url)
            saved = self._save_managed(url, name="私人服务")
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["version"], 1)
            other = self._second_account()
            self.assertEqual(self._probe(
                account=other, name="私人服务", version=1,
                choice=self._managed_choice(name="私人服务"), features=["streaming"],
            ).status_code, 409)
            self.assertEqual(self._caps(
                account=other, name="私人服务", version=1,
                choice=self._managed_choice(name="私人服务"),
            ).status_code, 409)
            self.assertEqual(self._probe(
                account=999, name="私人服务", version=1,
                choice=self._managed_choice(name="私人服务"), features=["streaming"],
            ).status_code, 400)
            with closing(db.connect(self.world)) as world:
                world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=3")
                world.commit()
            disabled = self._probe(
                name="私人服务", version=1,
                choice=self._managed_choice(name="私人服务"), features=["streaming"],
            )
            self.assertEqual(disabled.status_code, 400, disabled.text)
            self.assertEqual(self._caps(
                account=other, name="alpha", version=0, choice=dict(self.choice),
            ).status_code, 200)
            self.assertEqual(seen, [], "未授权账号不得触发任何探测请求")
            self.assertEqual(self._scoped_rows(), [], "被拒绝的探测不得写入任何账号的记录")

    def test_capabilities_read_is_declared_only_and_never_creates_workdb_or_probes(self):
        with stub_server(_ok_sse) as (url, seen):
            self._startup(url)
            before = self._caps()
            self.assertEqual(before.status_code, 200, before.text)
            view = before.json()["view"]
            self.assertFalse(view["matched"])
            self.assertEqual(view["features"]["streaming"]["status"], "declared")
            self.assertEqual(view["features"]["stream_usage"]["status"], "unknown")
            self.assertEqual(view["features"]["tools"]["status"], "declared")
            self.assertEqual(seen, [])
            self.assertFalse(self.work.exists(), "只读能力视图不得创建或初始化工作库")

    def test_repeated_feature_names_are_deduplicated_within_two_request_budget(self):
        with stub_server(_ok_sse) as (url, seen):
            self._startup(url)
            response = self._probe(features=[
                "streaming", "streaming", "stream_usage", "tools", "streaming", "tools",
            ])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["recorded"])
            # One stream request covers streaming + stream_usage; one tools probe is the only other request.
            self.assertEqual(len(seen), 2)
            self.assertEqual(sum(1 for item in seen if "tools" in item["payload"]), 1)
            self.assertEqual(sum(1 for item in seen if item["payload"].get("stream") is True), 1)

    def test_redirect_is_not_followed_and_response_projection_hides_address_secret_and_raw_body(self):
        def target(h, payload):
            _send_json(h, 200, {"choices": [], "raw": RAW_SENTINEL})

        with stub_server(target) as (target_url, target_seen):
            def redirect(h, payload):
                raw = json.dumps({"raw_response": RAW_SENTINEL}).encode("utf-8")
                h.send_response(302)
                h.send_header("Location", target_url + "/chat/completions")
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(raw)))
                h.send_header("Connection", "close")
                h.end_headers()
                h.wfile.write(raw)
                h.wfile.flush()
                h.close_connection = True

            with stub_server(redirect) as (source_url, source_seen):
                self._startup(source_url)
                response = self._probe()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["recorded"])
                view = response.json()["view"]
                self.assertNotIn("base_url", view)
                self.assertEqual(
                    {view["features"][name]["status"] for name in ("streaming", "stream_usage", "tools")},
                    {"probe_failed"},
                )
                self.assertGreaterEqual(len(source_seen), 1)
                self.assertEqual(target_seen, [], "重定向目标绝不能被访问")
                self.assertNotIn(SECRET, response.text)
                self.assertNotIn(source_url, response.text)
                self.assertNotIn(target_url, response.text)
                self.assertNotIn(RAW_SENTINEL, response.text, "管理端投影不得回显原始响应")
                self.assertNotIn("message", view["features"]["streaming"]["detail"])

    def test_startup_config_change_during_probe_is_not_recorded(self):
        mutated = {"done": False}

        def responder(h, payload):
            if not mutated["done"]:
                self.cfg.raw["llm"]["providers"][0]["supports_streaming"] = False
                self.cfg.raw["llm"]["providers"][0].pop("declared_capabilities", None)
                mutated["done"] = True
            _ok_sse(h, payload)

        with stub_server(responder) as (url, seen):
            self._startup(url)
            response = self._probe(features=["streaming"])
            self.assertTrue(mutated["done"], "探测应已到达回环替身并触发配置变化")
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(seen), 1)
            self.assertEqual(self._scoped_rows(), [], "配置已变时不得把旧探测写入当前绑定")
            self.assertNotIn(url, response.text)

    def test_config_change_during_preflight_destination_check_blocks_outbound(self):
        with stub_server(_ok_sse) as (url, seen):
            self._startup(url)
            original = catalog.verify_destination

            def changed_during_check(base_url):
                self.cfg.raw["llm"]["providers"][0]["supports_streaming"] = False
                self.cfg.raw["llm"]["providers"][0].pop("declared_capabilities", None)
                return original(base_url)

            with patch.object(data_services.catalog, "verify_destination", side_effect=changed_during_check):
                response = self._probe(features=["streaming"])
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(seen, [], "外发前最终复核发现配置变化时必须零网络请求")
            self.assertEqual(self._scoped_rows(), [])
            self.assertNotIn(url, response.text)

    def test_managed_service_change_during_probe_keeps_network_outside_tx_and_refuses_record(self):
        with closing(db.connect(self.world)) as world:
            owner = worklog.identity(world, 3)
        mutation = {"version": None, "error": None}

        def responder(h, payload):
            if mutation["version"] is None and mutation["error"] is None:
                try:
                    with closing(db.connect(self.work)) as conn:
                        mutation["version"] = catalog.save(
                            conn,
                            self.cfg,
                            owner,
                            name="探测服务",
                            version=1,
                            settings=dict(
                                address=url,
                                model="b",
                                timeout=11,
                                window=5000,
                                output=1200,
                            ),
                            secret="",
                            enabled=True,
                        )
                        conn.commit()
                except Exception as exc:  # surfaced as assertion, not a vendor message
                    mutation["error"] = type(exc).__name__
            _ok_sse(h, payload)

        with stub_server(responder) as (url, seen):
            saved = self._save_managed(url)
            self.assertEqual(saved.status_code, 200, saved.text)
            response = self._probe(
                name="探测服务",
                version=1,
                choice=self._managed_choice(),
                features=["streaming"],
            )
            self.assertIsNone(mutation["error"], "网络等待期间不得占用工作库事务，其他服务更新应成功")
            self.assertEqual(mutation["version"], 2)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(seen), 1)
            self.assertEqual(self._scoped_rows(), [], "探测期间版本已变，不得把结果错记到旧版本")
            self.assertNotIn(url, response.text)

    def test_account_disabled_after_stream_blocks_tools_request_and_records_nothing(self):
        mutation = {"disabled": False, "error": None}

        def responder(h, payload):
            if "tools" in payload:
                _send_json(h, 200, {"choices": []})
                return
            if not mutation["disabled"] and mutation["error"] is None:
                try:
                    with closing(db.connect(self.world)) as world:
                        changed = world.execute(
                            "UPDATE accounts SET enabled=0 WHERE scope_id=3"
                        )
                        if changed.rowcount != 1:
                            raise RuntimeError("synthetic account missing")
                        world.commit()
                    mutation["disabled"] = True
                except Exception as exc:
                    mutation["error"] = type(exc).__name__
            _ok_sse(h, payload)

        with stub_server(responder) as (url, seen):
            self._startup(url)
            response = self._probe(features=["streaming", "tools"])
            self.assertIsNone(mutation["error"], "等待流式响应时不得占用世界库事务")
            self.assertTrue(mutation["disabled"], "流式替身应已禁用账号")
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(seen), 1, "失效后工具协议请求必须为零")
            self.assertFalse(any("tools" in item["payload"] for item in seen))
            self.assertEqual(self._scoped_rows(), [], "探测中途失效时整次不写观测")
            self.assertFalse(self.work.exists(), "两次请求之间失效不得创建工作库")
            self.assertNotIn(url, response.text)

    def test_managed_service_changed_after_stream_blocks_tools_request_and_record(self):
        with closing(db.connect(self.world)) as world:
            owner = worklog.identity(world, 3)
        mutation = {"version": None, "error": None}

        def responder(h, payload):
            if "tools" in payload:
                _send_json(h, 200, {"choices": []})
                return
            if mutation["version"] is None and mutation["error"] is None:
                try:
                    with closing(db.connect(self.work)) as conn:
                        mutation["version"] = catalog.save(
                            conn,
                            self.cfg,
                            owner,
                            name="探测服务",
                            version=1,
                            settings=dict(
                                address=url,
                                model="b",
                                timeout=11,
                                window=5000,
                                output=1200,
                            ),
                            secret="",
                            enabled=True,
                        )
                        conn.commit()
                except Exception as exc:
                    mutation["error"] = type(exc).__name__
            _ok_sse(h, payload)

        with stub_server(responder) as (url, seen):
            saved = self._save_managed(url)
            self.assertEqual(saved.status_code, 200, saved.text)
            response = self._probe(
                name="探测服务",
                version=1,
                choice=self._managed_choice(),
                features=["streaming", "tools"],
            )
            self.assertIsNone(mutation["error"], "等待首个响应时不得占用工作库事务")
            self.assertEqual(mutation["version"], 2)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(seen), 1, "服务版本在两次请求之间变化后不得再发工具请求")
            self.assertFalse(any("tools" in item["payload"] for item in seen))
            self.assertEqual(self._scoped_rows(), [], "服务已变时不得记录混合结果")
            self.assertNotIn(url, response.text)

    def test_startup_binding_change_after_stream_blocks_tools_request_and_record(self):
        mutation = {"changed": False}

        def responder(h, payload):
            if "tools" in payload:
                _send_json(h, 200, {"choices": []})
                return
            if not mutation["changed"]:
                self.cfg.raw["llm"]["providers"][0]["supports_streaming"] = False
                self.cfg.raw["llm"]["providers"][0].pop("declared_capabilities", None)
                mutation["changed"] = True
            _ok_sse(h, payload)

        with stub_server(responder) as (url, seen):
            self._startup(url)
            response = self._probe(features=["streaming", "tools"])
            self.assertTrue(mutation["changed"])
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(len(seen), 1, "同一版本下配置指纹/绑定变化也必须阻止第二次外发")
            self.assertFalse(any("tools" in item["payload"] for item in seen))
            self.assertEqual(self._scoped_rows(), [])
            self.assertFalse(self.work.exists())
            self.assertNotIn(url, response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
