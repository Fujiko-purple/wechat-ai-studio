"""R7 · 八阶段模型参数版本保存、实际调用接线、显式能力探测与管理页行为回归。

全部使用临时合成世界库与回环 HTTP 替身；不读取真实配置/凭据，不启动服务，不调用外网。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT / "tests", ROOT / "tests" / "pipeline", ROOT / "tests" / "llm"):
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
from test_turn import FakeCall, _cfg as _turn_cfg, _fresh_world, _run  # noqa: E402

from wxbot_studio.admin import data_services  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.llm import capabilities  # noqa: E402
from wxbot_studio.llm.capabilities import CapabilityStore  # noqa: E402
from wxbot_studio.pipeline import preferences  # noqa: E402
from wxbot_studio.storage import worklog  # noqa: E402


def _capability_responder(mode):
    """Local HTTP substitute: SSE/tool capability probe in ok / fail / reject modes."""

    def responder(h, payload):
        kind = mode["kind"]
        if "tools" in payload:
            if kind == "fail":
                _send_json(h, 503, {"error": {"message": "temporarily unavailable"}})
            elif kind == "reject":
                _send_json(h, 400, {"error": {"message": "tools are not supported"}})
            else:
                _send_json(
                    h,
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "probe_ping",
                                                "arguments": "{}",
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                )
            return
        if kind == "fail":
            _send_json(h, 503, {"error": {"message": "temporarily unavailable"}})
            return
        if kind == "reject":
            _send_json(
                h,
                200,
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "OK"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                },
            )
            return
        _start_sse(h)
        _write_chunk(h, _chunk("OK", role="assistant"))
        _write_chunk(h, _chunk(finish="stop"))
        _write_chunk(
            h,
            _chunk(
                choices_empty=True,
                usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            ),
        )
        _write_chunk(h, _DONE)
        _end_chunks(h)

    return responder


class StageParamsAdminTest(unittest.TestCase):
    def setUp(self):
        self.path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.cfg.raw.update(
            dict(
                bot={"persona": "测试机器人。"},
                llm={
                    "providers": [
                        dict(
                            provider="alpha",
                            model_id="a",
                            context_window=10000,
                            base_url="http://127.0.0.1:18123/v1",
                            api_key="SECRET_SENTINEL",
                            max_output_tokens=800,
                        ),
                        dict(
                            provider="beta",
                            model_id="b",
                            context_window=70000,
                            max_output_tokens=1000,
                        ),
                    ]
                },
            )
        )
        self.world = self.path / "world.db"
        with closing(db.connect(self.world)) as w:
            w.execute(
                "INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at) VALUES(3,2,?)",
                (NOW,),
            )
        self.headers = {
            "origin": base,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"',
                self.client.get("/assistant").text,
            )[1],
        }
        state = self.post("open", account=3).json()
        self.form = dict(
            account=3,
            basis=state["basis"],
            revision=state["latest"]["revision"],
            value=dict(
                state["latest"]["value"],
                persona="测试白鲸，只用中文。",
                guidance="优先核实时间。",
                router=["beta", "alpha"],
                reply=["alpha"],
                capture=1,
            ),
        )

    def post(self, action, **payload):
        return self.client.post(
            "/api/assistant/" + action, headers=self.headers, json=payload
        )

    def _state(self):
        return self.post("open", account=3).json()

    def test_stage_row_parameters_roundtrip_versions_and_reject_invalid_values(self):
        # 旧配置原样回读：字符串行和六键行都不被自动改写。
        self.assertEqual(self.form["value"]["router"], ["beta", "alpha"])
        legacy_row = dict(
            provider="alpha",
            model="a",
            timeout=8,
            window=5000,
            output=1200,
            effort="off",
        )
        legacy_value = dict(self.form["value"], router=[legacy_row], reply=[legacy_row])
        legacy_draft = self.post("draft", **dict(self.form, value=legacy_value))
        self.assertEqual(legacy_draft.status_code, 200, legacy_draft.text)
        rev1 = legacy_draft.json()["revision"]
        loaded = self._state()
        self.assertEqual(loaded["latest"]["value"]["router"], [legacy_row])
        self.assertEqual(loaded["latest"]["value"]["reply"], [legacy_row])
        self.assertEqual(
            sorted(loaded["latest"]["value"]["reply"][0]),
            ["effort", "model", "output", "provider", "timeout", "window"],
        )

        # 新参数：流式 + 连接/首有效响应/停滞；总时限继续用 timeout；备用可不同。
        row = dict(
            provider="alpha",
            model="server:model_A",
            timeout=21,
            window=8000,
            output=1500,
            effort="low",
            use_streaming=True,
            connect_timeout_s=2.5,
            first_response_timeout_s=3,
            stall_timeout_s=4.5,
        )
        backup = dict(
            provider="alpha",
            model="server:model_B",
            timeout=58,
            window=8000,
            output=1500,
            effort="default",
            use_streaming=False,
            connect_timeout_s=5,
            first_response_timeout_s=6,
            stall_timeout_s=7,
        )
        value = dict(
            self.form["value"], reply=[row, backup], router=[dict(row, model="router-x")]
        )
        draft = self.post("draft", **dict(self.form, revision=rev1, value=value))
        self.assertEqual(draft.status_code, 200, draft.text)
        rev2 = draft.json()["revision"]
        loaded = self._state()
        self.assertEqual(loaded["latest"]["value"]["reply"], [row, backup])
        self.assertEqual(loaded["latest"]["value"]["router"], [dict(row, model="router-x")])

        invalid_rows = [
            dict(row, use_streaming="yes"),
            dict(row, connect_timeout_s=0),
            dict(row, first_response_timeout_s=True),
            dict(row, stall_timeout_s=1801),
            dict(row, connect_timeout_s="2"),
            dict(row, extra={"x": 1}),
        ]
        for bad_row in invalid_rows:
            bad = self.post(
                "draft", **dict(self.form, revision=rev2, value=dict(value, reply=[bad_row]))
            )
            self.assertEqual(bad.status_code, 400, (bad_row, bad.text))
        self.assertNotIn("SECRET_SENTINEL", draft.text)
        # 拒绝非法输入不改版本；显式留下的合法草稿仍是 v2。
        self.assertEqual(self._state()["latest"]["revision"], rev2)

        proposal = dict(self.form, revision=rev2, value=value, mode="activate")
        review = self.post("review", **proposal)
        self.assertEqual(review.status_code, 200, review.text)
        changes = review.json()["changes"]
        reply_change = next(c for c in changes if c["key"] == "reply")
        self.assertIn("流式", reply_change["after"])
        self.assertIn("连接", reply_change["after"])
        self.assertIn("停滞", reply_change["after"])
        applied = self.post(
            "apply", **proposal, ticket=review.json()["ticket"], confirm=True
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        active = self._state()["active"]
        self.assertEqual(active["value"]["reply"], [row, backup])
        versioned = self.post("version", account=3, number=rev2).json()
        self.assertEqual(versioned["value"]["reply"], [row, backup])
        # 更早版本仍是旧形状，不被新字段污染。
        old = self.post("version", account=3, number=rev1).json()
        self.assertEqual(old["value"]["reply"], [legacy_row])


class PipelineStageParamsTest(unittest.TestCase):
    def test_saved_stage_parameters_reach_actual_router_and_reply_requests(self):
        w, scope = _fresh_world()
        self.addCleanup(w.close)
        path = Path(w.execute("PRAGMA database_list").fetchone()[2])
        raw = _turn_cfg(
            paths=dict(world_db=str(path)), bot=dict(persona="默认人设不可落入摘要。")
        )
        raw["llm"]["providers"].append(
            dict(
                provider="backup",
                model_id="second",
                context_window=150000,
                max_output_tokens=1024,
            )
        )
        cfg = Config(raw=raw, base_dir=path.parent)
        owner, _room = worklog.identity(w, scope["account"], scope["group"])
        reply_rows = [
            dict(
                provider="fake",
                model="chosen",
                timeout=21,
                window=50000,
                output=3000,
                effort="default",
                use_streaming=True,
                connect_timeout_s=2,
                first_response_timeout_s=3,
                stall_timeout_s=4,
            ),
            dict(
                provider="backup",
                model="second",
                timeout=58,
                window=60000,
                output=3000,
                effort="default",
                use_streaming=False,
                connect_timeout_s=5,
                first_response_timeout_s=6,
                stall_timeout_s=7,
            ),
        ]
        router_rows = [
            dict(
                provider="backup",
                model="second",
                timeout=12,
                window=60000,
                output=3000,
                effort="off",
                use_streaming=True,
                connect_timeout_s=1.5,
                first_response_timeout_s=2.5,
                stall_timeout_s=3.5,
            )
        ]
        value = dict(
            preferences.DEFAULTS, reply=reply_rows, router=router_rows, capture=0
        )
        worklog.save(path, owner, 0, "activate", value, "demo")
        fake = FakeCall(reply_text="收到。")
        result = _run(w, scope, cfg=cfg, call=fake, persist_trace=True)
        self.assertEqual(result.status, "replied", result.reason_code)
        plan = fake.router_requests[0]
        reply = fake.reply_requests[0]
        self.assertIs(plan.spec.use_streaming, True)
        self.assertEqual(plan.spec.timeout_s, 12)
        self.assertEqual(plan.spec.connect_timeout_s, 1.5)
        self.assertEqual(plan.spec.first_response_timeout_s, 2.5)
        self.assertEqual(plan.spec.stall_timeout_s, 3.5)
        self.assertIs(reply.spec.use_streaming, True)
        self.assertEqual(reply.spec.timeout_s, 21)
        self.assertEqual(reply.spec.connect_timeout_s, 2.0)
        self.assertEqual(reply.spec.first_response_timeout_s, 3.0)
        self.assertEqual(reply.spec.stall_timeout_s, 4.0)
        # 默认旧行为：未填新字段时仍非流式，分项继承（无显式值），总时限取旧字段。
        old = dict(reply_rows[0])
        for key in (
            "use_streaming",
            "connect_timeout_s",
            "first_response_timeout_s",
            "stall_timeout_s",
        ):
            old.pop(key)
        old_value = dict(preferences.DEFAULTS, reply=[old], router=[], capture=0)
        worklog.save(path, owner, 1, "activate", old_value, "demo2")
        fake2 = FakeCall(reply_text="旧行为。")
        result2 = _run(w, scope, cfg=cfg, call=fake2, persist_trace=False)
        self.assertEqual(result2.status, "replied", result2.reason_code)
        req2 = fake2.reply_requests[0]
        self.assertIs(req2.spec.use_streaming, False)
        self.assertIsNone(req2.spec.connect_timeout_s)
        self.assertIsNone(req2.spec.first_response_timeout_s)
        self.assertIsNone(req2.spec.stall_timeout_s)
        self.assertEqual(req2.spec.timeout_s, 21)


class CapabilityAdminTest(unittest.TestCase):
    def setUp(self):
        self.path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.cfg.raw.update(
            dict(
                bot={"persona": "测试机器人。"},
                llm={
                    "providers": [
                        dict(
                            provider="alpha",
                            model_id="a",
                            context_window=10000,
                            base_url="http://127.0.0.1:18123/v1",
                            api_key="SECRET_SENTINEL",
                            max_output_tokens=800,
                            supports_streaming=True,
                            declared_capabilities={"tools": False},
                        )
                    ]
                },
            )
        )
        self.world = self.path / "world.db"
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

    def post(self, action, **payload):
        return self.client.post(
            "/api/assistant/" + action, headers=self.headers, json=payload
        )

    def service(self, action, **kwargs):
        payload = dict(account=3, name="服务", version=0, confirm=True)
        return self.client.post(
            "/api/services/" + action, headers=self.headers, json={**payload, **kwargs}
        )

    def _caps(self, **over):
        payload = dict(
            account=3,
            name="alpha",
            version=0,
            confirm=True,
            choice=self.choice,
        )
        payload.update(over)
        return self.client.post(
            "/api/services/capabilities",
            headers=self.headers,
            json=payload,
        )

    def _probe(self, features=("streaming", "stream_usage", "tools"), **over):
        payload = dict(
            account=3,
            name="alpha",
            version=0,
            confirm=True,
            choice=self.choice,
            features=list(features),
        )
        payload.update(over)
        return self.client.post(
            "/api/services/probe",
            headers=self.headers,
            json=payload,
        )

    def test_declaration_view_never_auto_probes_and_probe_outcomes_stay_distinct(self):
        mode = {"kind": "ok"}
        with stub_server(_capability_responder(mode)) as (url, seen):
            self.cfg.raw["llm"]["providers"][0]["base_url"] = url
            work = worklog.location(self.world)
            # 普通打开/查看声明不创建工作库，更不会发起探测。
            with patch.object(data_services, "CapabilityProber", create=True) as prober:
                prober.side_effect = AssertionError("不得自动探测")
                opened = self.post("open", account=3)
                self.assertEqual(opened.status_code, 200, opened.text)
                before = self._caps()
                self.assertEqual(before.status_code, 200, before.text)
                self.assertEqual(prober.call_count, 0)
            self.assertEqual(seen, [])
            self.assertFalse(work.exists(), "只读能力视图不得创建工作库或写探测记录")
            self.assertEqual(list(self.path.glob("*capabilit*")), [])

            before_json = before.json()
            view = before_json["view"]
            self.assertFalse(view["matched"])
            self.assertIsNone(view["observed_at"])
            features = view["features"]
            self.assertEqual(features["streaming"]["status"], "declared")
            self.assertIs(features["streaming"]["declared"], True)
            self.assertEqual(features["streaming"]["source"], "declared")
            self.assertIsNone(features["streaming"]["probe_status"])
            self.assertEqual(features["stream_usage"]["status"], "unknown")
            self.assertIsNone(features["stream_usage"]["declared"])
            self.assertEqual(features["tools"]["status"], "declared")
            self.assertIs(features["tools"]["declared"], False)
            self.assertNotIn("SECRET_SENTINEL", before.text)
            self.assertNotIn("127.0.0.1", before.text)

            # 非法请求不能外发。
            for bad in (
                self._probe(features=[]),
                self._probe(features=["unknown"]),
                self._probe(features="streaming"),
                self._probe(choice=dict(self.choice, provider="beta")),
                self._probe(choice=dict(self.choice, connect_timeout_s=0)),
                self._probe(confirm=False),
            ):
                self.assertEqual(bad.status_code, 400, bad.text)
            self.assertEqual(seen, [])

            # 显式探测：真实本地 HTTP 替身；一次流式 + 一次 tools。
            explicit = self._probe()
            self.assertEqual(explicit.status_code, 200, explicit.text)
            self.assertEqual(len(seen), 2)
            self.assertNotIn("SECRET_SENTINEL", explicit.text)
            self.assertNotIn("127.0.0.1", explicit.text)
            measured = explicit.json()["view"]
            self.assertTrue(measured["matched"])
            self.assertIsInstance(measured["observed_at"], str)
            mf = measured["features"]
            self.assertEqual(
                {name: mf[name]["status"] for name in ("streaming", "stream_usage", "tools")},
                {"streaming": "supported", "stream_usage": "supported", "tools": "supported"},
            )
            # 实测不能抹掉用户声明；声明也不等于实测。
            self.assertIs(mf["streaming"]["declared"], True)
            self.assertIs(mf["tools"]["declared"], False)
            self.assertEqual(mf["tools"]["source"], "measured")
            self.assertEqual(mf["tools"]["probe_status"], "supported")

            # 持久结果在工作库的独立表里，带 owner；不产生旁路文件，记录里无密钥。
            self.assertTrue(work.exists())
            self.assertEqual(list(self.path.glob("*capabilit*")), [])
            with closing(db.connect(self.world)) as world:
                owner = worklog.identity(world, 3)
            with closing(db.connect(work)) as conn:
                rows = conn.execute(
                    "SELECT owner,service,model_id,base_url,config_version,observed_at,record "
                    "FROM " + capabilities.SCOPED_OBSERVATION_TABLE
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], owner)
                self.assertEqual(rows[0][1], "alpha")
                self.assertEqual(rows[0][2], "a")
                self.assertEqual(rows[0][3], url.rstrip("/"))
                self.assertEqual(rows[0][4], "0")
                self.assertIsInstance(rows[0][5], str)
                self.assertNotIn("SECRET_SENTINEL", rows[0][6])
                self.assertEqual(len(CapabilityStore(conn=conn, owner=owner).records()), 1)
                self.assertEqual(CapabilityStore(conn=conn, owner="other-owner").records(), ())

            # 再次只读即可命中同一记录（不是按服务名猜）。
            again = self._caps()
            self.assertEqual(again.status_code, 200, again.text)
            self.assertTrue(again.json()["view"]["matched"])
            self.assertEqual(again.json()["view"]["observed_at"], measured["observed_at"])
            self.assertEqual(len(seen), 2)

            # 另一账号看不到该账号的实测结果（即使使用同名启动服务）。
            with closing(db.connect(self.world)) as world:
                cur = world.execute(
                    "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account','acc-stage-2',?)",
                    (NOW,),
                )
                sid = int(cur.lastrowid)
                world.execute(
                    "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
                    " enabled, created_at, updated_at) VALUES(?, 'account', 'acc-stage-2', 'wxid_bot2',"
                    " '第二账号', 1, ?, ?)",
                    (sid, NOW, NOW),
                )
                world.commit()
            other = self._caps(account=sid)
            self.assertEqual(other.status_code, 200, other.text)
            self.assertFalse(other.json()["view"]["matched"])
            self.assertIsNone(other.json()["view"]["observed_at"])

            # 模型或任一行参数变化 → 指纹变化，旧探测不命中；声明状态仍可见。
            for changed_choice in (
                dict(self.choice, model="other-model"),
                dict(self.choice, stall_timeout_s=8.0),
                dict(self.choice, use_streaming=False),
            ):
                changed = self._caps(choice=changed_choice)
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertFalse(changed.json()["view"]["matched"], changed_choice)
                self.assertEqual(
                    changed.json()["view"]["features"]["streaming"]["status"], "declared"
                )
                self.assertEqual(
                    changed.json()["view"]["features"]["streaming"]["source"], "declared"
                )

            # 探测失败是 probe_failed，不是永久 unsupported；声明仍在。
            mode["kind"] = "fail"
            failed = self._probe()
            self.assertEqual(failed.status_code, 200, failed.text)
            self.assertEqual(len(seen), 4)
            ff = failed.json()["view"]["features"]
            self.assertEqual(
                {name: ff[name]["status"] for name in ("streaming", "stream_usage", "tools")},
                {
                    "streaming": "probe_failed",
                    "stream_usage": "probe_failed",
                    "tools": "probe_failed",
                },
            )
            self.assertIs(ff["streaming"]["declared"], True)
            self.assertIs(ff["tools"]["declared"], False)
            self.assertIsNotNone(ff["streaming"]["elapsed_ms"])
            # 之前成功的记录仍在历史里，没被失败抹掉。
            with closing(db.connect(work)) as conn:
                store = CapabilityStore(conn=conn, owner=owner)
                self.assertEqual(len(store.records()), 2)
                self.assertEqual(len(store.history(self._spec_for_test(), config_version="0")), 2)

            # 明确不支持（服务忽略 stream 返回 JSON；tools 被拒）归 unsupported。
            mode["kind"] = "reject"
            rejected = self._probe()
            self.assertEqual(rejected.status_code, 200, rejected.text)
            rf = rejected.json()["view"]["features"]
            self.assertEqual(
                {name: rf[name]["status"] for name in ("streaming", "stream_usage", "tools")},
                {
                    "streaming": "unsupported",
                    "stream_usage": "unsupported",
                    "tools": "unsupported",
                },
            )
            self.assertNotEqual(rf["streaming"]["status"], "probe_failed")

    def _spec_for_test(self):
        from wxbot_studio.llm import routing

        entries = preferences.providers(self.cfg)
        row = routing.normalize([self.choice], entries, self.cfg)[0]
        return routing.resolve_row(row, entries)

    def test_managed_service_version_change_invalidates_old_probe_and_bad_version_rejected(self):
        mode = {"kind": "ok"}
        with stub_server(_capability_responder(mode)) as (url, seen):
            created = self.service(
                "save",
                name="探测服务",
                version=0,
                enabled=True,
                secret="",
                settings=dict(
                    address=url, model="a", timeout=9, window=5000, output=1200
                ),
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json()["version"], 1)
            choice = dict(
                provider="探测服务",
                model="a",
                timeout=9,
                window=5000,
                output=1200,
                effort="off",
                use_streaming=True,
                connect_timeout_s=1.2,
            )
            base = dict(account=3, name="探测服务", version=1, confirm=True, choice=choice)
            probed = self.client.post(
                "/api/services/probe",
                headers=self.headers,
                json={**base, "features": ["streaming", "stream_usage", "tools"]},
            )
            self.assertEqual(probed.status_code, 200, probed.text)
            view = probed.json()["view"]
            self.assertTrue(view["matched"], view)
            self.assertEqual(view["config_version"], "1")
            self.assertEqual(view["features"]["streaming"]["status"], "supported")
            caps = self.client.post(
                "/api/services/capabilities", headers=self.headers, json=base
            )
            self.assertEqual(caps.status_code, 200, caps.text)
            self.assertTrue(caps.json()["view"]["matched"])
            self.assertNotIn("SECRET_SENTINEL", probed.text)

            # 同版本换模型不命中。
            changed_model = self.client.post(
                "/api/services/capabilities",
                headers=self.headers,
                json={**base, "choice": dict(choice, model="a2")},
            )
            self.assertEqual(changed_model.status_code, 200, changed_model.text)
            self.assertFalse(changed_model.json()["view"]["matched"])

            # 服务配置新版本（地址不变、模型/时限变化）→ 旧探测不再命中。
            updated = self.service(
                "save",
                name="探测服务",
                version=1,
                enabled=True,
                secret="",
                settings=dict(
                    address=url, model="b", timeout=11, window=5000, output=1200
                ),
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["version"], 2)
            new_choice = dict(choice, model="b", timeout=11)
            base2 = dict(account=3, name="探测服务", version=2, confirm=True, choice=new_choice)
            after_update = self.client.post(
                "/api/services/capabilities", headers=self.headers, json=base2
            )
            self.assertEqual(after_update.status_code, 200, after_update.text)
            self.assertFalse(after_update.json()["view"]["matched"])
            self.assertIsNone(after_update.json()["view"]["observed_at"])
            # 旧版本号请求被明确拒绝（防重放/错配），且不发网络请求。
            stale = self.client.post(
                "/api/services/probe",
                headers=self.headers,
                json={**base, "features": ["streaming", "tools"]},
            )
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(len(seen), 2)

            probed2 = self.client.post(
                "/api/services/probe",
                headers=self.headers,
                json={**base2, "features": ["streaming", "tools"]},
            )
            self.assertEqual(probed2.status_code, 200, probed2.text)
            self.assertTrue(probed2.json()["view"]["matched"])
            self.assertEqual(probed2.json()["view"]["config_version"], "2")
            self.assertEqual(len(seen), 4)
            with closing(db.connect(self.world)) as world:
                owner = worklog.identity(world, 3)
            with closing(db.connect(worklog.location(self.world))) as conn:
                rows = conn.execute(
                    "SELECT config_version FROM "
                    + capabilities.SCOPED_OBSERVATION_TABLE
                    + " WHERE owner=? ORDER BY id",
                    (owner,),
                ).fetchall()
                self.assertEqual([row[0] for row in rows], ["1", "2"])


UI_HARNESS = r"""
 (async () => {
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8");
function fail(message) { console.error("UI ASSERT FAILED: " + message); process.exit(1); }
function assert(ok, message) { if (!ok) fail(message); }
function eq(actual, expected, message) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    fail(message + "\n  actual=" + JSON.stringify(actual) + "\n  expect=" + JSON.stringify(expected));
  }
}
const flush = () => new Promise(resolve => setImmediate(resolve));

function makeEl(selector) {
  return {
    selector, listeners: {}, innerHTML: "", textContent: "", hidden: false, dataset: {}, style: {},
    disabled: false,
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    contains() { return false; },
    dispatch(type, event) { for (const fn of this.listeners[type] || []) fn(event); },
  };
}
const panel = makeEl("#chains");
const quick = makeEl("#prompt-model");
const requests = [], toasts = [];
const declaredView = {
  service: "alpha", model_id: "a", config_version: "0", config_fingerprint: "fp-declared",
  matched: false, observed_at: null,
  features: {
    streaming: { status: "declared", declared: true, source: "declared", probe_status: null, detail: {}, elapsed_ms: null, timings: {} },
    stream_usage: { status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {} },
    tools: { status: "declared", declared: false, source: "declared", probe_status: null, detail: {}, elapsed_ms: null, timings: {} },
  },
};
const measuredView = {
  service: "alpha", model_id: "a", config_version: "0", config_fingerprint: "fp-declared",
  matched: true, observed_at: "2026-12-20T12:00:00.000Z",
  features: {
    streaming: { status: "supported", declared: true, source: "measured", probe_status: "supported", detail: { reason: "stream_completed_with_content" }, elapsed_ms: 12, timings: {} },
    stream_usage: { status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {} },
    tools: { status: "probe_failed", declared: false, source: "measured", probe_status: "probe_failed", detail: { reason: "probe_call_failed" }, elapsed_ms: 5, timings: {} },
  },
};
async function request(url, data) {
  requests.push({ url, data: JSON.parse(JSON.stringify(data)) });
  if (url === "/api/services/capabilities") return { view: JSON.parse(JSON.stringify(declaredView)), managed: false };
  if (url === "/api/services/probe") return { view: JSON.parse(JSON.stringify(measuredView)), recorded: true };
  throw new Error("unexpected request " + url);
}
const modal = {
  shows: [],
  body: {
    innerHTML: "", checked: ["streaming", "stream_usage", "tools"],
    querySelectorAll(selector) {
      if (selector === "input[data-cap-feature]:checked") return this.checked.map(value => ({ value }));
      return [];
    },
  },
  footer: { innerHTML: "", inert: false, onclick: null },
  notice: {},
  element: { open: false, showModal() { this.open = true; }, close() { this.open = false; } },
  show(title, html, controls) {
    this.shows.push({ title, html, controls: controls || "" });
    this.body.innerHTML = html;
    this.footer.innerHTML = controls || "";
    this.footer.onclick = null;
    this.element.open = true;
  },
};
const esc = value => String(value ?? "").replace(/[&<>"']/g, s => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[s]));
const num = v => Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—";
const icon = () => "";
const $ = selector => selector === "#chains" ? panel : selector === "#prompt-model" ? quick : null;
const $$ = () => [];
const StudioConsole = { $, $$, esc, icon, num, ms: v => String(v) + " ms", date: () => "", request, toast: m => toasts.push(m), field: () => {}, dialog: () => modal };
const sandbox = { console, setTimeout, clearTimeout, Promise, JSON, Number, Array, Object, Set, Map, Math, String, Date };
sandbox.window = sandbox; sandbox.globalThis = sandbox;
sandbox.location = { hash: "#models/reply" };
sandbox.document = { activeElement: null, querySelector() { return null; }, querySelectorAll() { return []; } };
sandbox.StudioConsole = StudioConsole;
sandbox.PublicSearch = () => ({ reset() {}, view: () => "", dirty: false });
sandbox.ModelServices = () => ({ view: () => "", editor() {}, handle() { throw new Error("unexpected services.handle"); }, list() {}, probe() {} });

const roleKeys = [
  ["router", "检索与工具规划", "guidance", true],
  ["reply", "主回复", "persona", true],
  ["curator", "知识管家", "memory_guidance", false],
  ["classify", "动态分类", "classification_guidance", false],
  ["screen", "收录筛查", "memory_guidance", false],
  ["archive", "归档评估", "archive_guidance", false],
  ["member", "成员动态", "member_guidance", false],
  ["memo", "滚动备忘", "memo_guidance", false],
];
const roles = roleKeys.map(([key, title, prompt, chat]) => ({ key, title, prompt, chat, help: "说明" }));
const legacy = { provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default" };
const setup = {
  roles,
  models: [{ name: "alpha", model: "a", ids: ["a"], local: false, managed: false, auth: true, window: 10000, output: 800, timeout: 60 }],
  registry: [], links: {}, model_limit: 10, fixed_model: "cn:deepseek-v4.1-flash", task_routing: true,
  encrypted_keys: true,
};
for (const r of roles) setup[r.key] = [];
setup.reply = [{ ...legacy }];
setup.router = [{ ...legacy }];
const state = {
  account: 3, fieldName: "persona",
  value: { links: {} },
  data: {
    account: 3, setup,
    latest: { revision: 0, value: {} }, active: { revision: 0, value: {} },
    accounts: [{ id: 3, name: "测试账号", rooms: [] }],
  },
};
for (const r of roles) state.value[r.key] = [];
const context = { current: () => state, status: () => {}, modal, run: async fn => { await fn(); }, reload: async () => {} };

vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: process.argv[2] });
assert(typeof sandbox.ModelSettings === "function", "window.ModelSettings 必须导出");
const api = sandbox.ModelSettings(context);

// A. 八个阶段都有流式/分维时限/能力探测控件。
for (const r of roles) state.value[r.key] = [{ ...legacy }];
for (const r of roles) {
  sandbox.location.hash = "#models/" + r.key;
  api.render();
  const html = panel.innerHTML;
  const marker = 'data-task="' + r.key + '"';
  const start = html.indexOf(marker);
  assert(start !== -1, "阶段 " + r.key + " 未渲染");
  let end = html.indexOf('data-task="', start + marker.length);
  if (end === -1) end = html.length;
  const segment = html.slice(start, end);
  for (const slot of ["use_streaming", "connect_timeout_s", "first_response_timeout_s", "stall_timeout_s"]) {
    assert(segment.includes('data-slot="' + slot + '"'), r.key + " 缺少参数控件 " + slot);
  }
  assert(segment.includes('data-m="capability"'), r.key + " 缺少能力状态与探测入口");
  assert(segment.includes("流式"), r.key + " 缺少流式选项文案");
}

// B. 编辑流式与分项时限：落到当前阶段行；留空/沿用会移除显式字段。
function control(k, slot, value, type, pos) {
  return {
    type: type || "number", value: String(value),
    dataset: { slot },
    closest(sel) {
      if (sel === "[data-task]") return { dataset: { task: k } };
      if (sel === "[data-pos]") return { dataset: { pos: String(pos || 0) } };
      if (sel === ".model-stage") return { querySelector() { return null; } };
      return null;
    },
  };
}
for (const r of roles) state.value[r.key] = [];
state.value.reply = [];
sandbox.location.hash = "#models/reply";
api.render();
assert(panel.innerHTML.includes('data-slot="use_streaming"'), "主回复默认行必须可编辑流式");
panel.dispatch("change", { type: "change", target: control("reply", "use_streaming", "1", "select-one", 0) });
assert(state.value.reply.length === 1, "编辑后应写入具体阶段行");
assert(state.value.reply[0].use_streaming === true, "流式开启应为布尔 true");
for (const [slot, text, expect] of [["connect_timeout_s", "2.5", 2.5], ["first_response_timeout_s", "3", 3], ["stall_timeout_s", "4.5", 4.5]]) {
  panel.dispatch("input", { type: "input", target: control("reply", slot, text, "number", 0) });
  assert(state.value.reply[0][slot] === expect, slot + " 应保存为数字 " + expect);
}
panel.dispatch("input", { type: "input", target: control("reply", "stall_timeout_s", "", "number", 0) });
assert(!("stall_timeout_s" in state.value.reply[0]), "清空可选时限应删除显式字段以继承");
panel.dispatch("input", { type: "input", target: control("reply", "stall_timeout_s", "4.5", "number", 0) });
panel.dispatch("change", { type: "change", target: control("reply", "use_streaming", "", "select-one", 0) });
assert(!("use_streaming" in state.value.reply[0]), "选择沿用服务默认应移除显式流式字段");
panel.dispatch("change", { type: "change", target: control("reply", "use_streaming", "1", "select-one", 0) });
assert(state.value.reply[0].use_streaming === true, "重新开启流式");
const expectedChoice = {
  provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default",
  use_streaming: true, connect_timeout_s: 2.5, first_response_timeout_s: 3, stall_timeout_s: 4.5,
};
eq(state.value.reply[0], expectedChoice, "阶段行编辑结果");
assert(requests.length === 0, "渲染/编辑阶段不得自动请求能力或探测");

// C. 点击“能力状态与探测”：只读视图显示声明与未探测；确认后才 POST probe，更新结果显示实测。
function clickControl(act, k, pos) {
  const controlEl = {
    disabled: false, dataset: { m: act },
    closest(sel) {
      if (sel === "button[data-m]") return controlEl;
      if (sel === "[data-task]") return { dataset: { task: k } };
      if (sel === "[data-pos]") return { dataset: { pos: String(pos || 0) } };
      return null;
    },
  };
  panel.dispatch("click", { target: controlEl });
}
clickControl("capability", "reply", 0);
await flush(); await flush();
assert(requests.length === 1, "点击能力按钮应只读拉取一次视图，实际请求数 " + requests.length);
assert(requests[0].url === "/api/services/capabilities", "第一次应是只读能力视图: " + requests[0].url);
eq(Object.keys(requests[0].data).sort(), ["account", "choice", "confirm", "name", "version"], "能力视图请求体字段");
assert(requests[0].data.confirm === true && requests[0].data.account === 3 && requests[0].data.name === "alpha" && requests[0].data.version === 0, "能力视图绑定账号/服务/版本/显式确认");
eq(requests[0].data.choice, expectedChoice, "能力视图的 choice 必须传当前行参数");
assert(!requests.some(r => r.url === "/api/services/probe"), "未确认前不得发起探测");
assert(modal.shows.length >= 1, "应显示能力弹窗");
const viewHtml = modal.shows[modal.shows.length - 1].html;
assert(viewHtml.includes("已声明支持"), "视图必须显示用户声明支持");
assert(viewHtml.includes("已声明不支持"), "视图必须显示用户声明不支持");
assert(viewHtml.includes("未声明"), "视图必须显示未声明");
assert(viewHtml.includes("未探测"), "视图必须显示尚未实测");
assert(!viewHtml.includes("实测支持"), "仅声明不得显示成实测支持");
assert(modal.body.innerHTML.includes("data-cap-feature"), "必须显示可选探测项目");
assert(modal.footer.innerHTML.includes("data-cap-probe"), "必须提供显式探测确认按钮");

modal.body.checked = ["streaming", "tools"];
assert(typeof modal.footer.onclick === "function", "确认按钮应有事件处理");
await modal.footer.onclick({ target: { closest: sel => sel === "[data-cap-probe]" ? {} : null } });
await flush(); await flush();
assert(requests.length === 2, "确认探测应触发一次 probe 请求，实际 " + requests.length);
assert(requests[1].url === "/api/services/probe", "第二次应是显式探测");
assert(requests[1].data.confirm === true && requests[1].data.account === 3 && requests[1].data.name === "alpha" && requests[1].data.version === 0, "探测请求绑定账号/服务/版本/确认");
eq(requests[1].data.features, ["streaming", "tools"], "探测项目取用户勾选");
eq(requests[1].data.choice, expectedChoice, "探测 choice 必须与当前行一致");
const afterHtml = modal.body.innerHTML;
assert(afterHtml.includes("实测支持"), "探测后显示实测支持");
assert(afterHtml.includes("本次探测失败"), "探测失败单列，不能当作永久不支持");
assert(afterHtml.includes("已声明支持"), "实测后仍显示原声明");
assert(afterHtml.includes("已声明不支持"), "实测失败不抹掉不支持声明");
assert(!afterHtml.includes("实测不支持"), "probe_failed 不得显示为实测不支持");
assert(afterHtml.includes("未探测"), "未选项目仍未探测");
assert(requests.filter(r => r.url === "/api/services/probe").length === 1, "不得自动重复探测");
console.log("UI_OK");
 })().catch(err => { console.error(err && err.stack || err); process.exit(1); });
"""


class StageSettingsUiTest(unittest.TestCase):
    def test_model_page_js_edits_parameters_and_probes_only_explicitly(self):
        node = shutil.which("node")
        if not node:
            self.fail("需要 Node.js 执行实际 model-settings.js 行为测试")
        with tempfile.TemporaryDirectory(prefix="wxbot-stage-ui-") as tmp:
            script = Path(tmp) / "check_stage_ui.js"
            script.write_text(UI_HARNESS, encoding="utf-8")
            proc = subprocess.run(
                [node, str(script), str(ROOT / "src" / "wxbot_studio" / "admin" / "static" / "model-settings.js")],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=40,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
