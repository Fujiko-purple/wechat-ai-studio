"""W8a 内部功能页：真实路由 + 临时合成库离线验收（不联网、不调用模型、不碰 8892/真实库）。

直接用 TestClient，进程内完成；Windows 上仍关闭端口。运行：
    python -X utf8 -B tests/admin/test_internal_features.py
"""
from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_internal  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.routers import internal as internal_router  # noqa: E402
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.curator import program_runtime, sandbox_isolation  # noqa: E402
from wxbot_studio.runtime import memory_drafts  # noqa: E402
from wxbot_studio.search import model_fallback, public_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world, worklog  # noqa: E402

PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)
NOW = "2026-12-20T00:00:00Z"
SECRET = ("sk-c2T7Bu" + "jbVBaP7gamA1n8bw5ekfU")
INT_SECRET = ("Testve6vs" + "Tn64k26vfngf0GpjTyV2Dl")


class InternalFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-internal-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.world_path = self.tmp / "world.db"
        self._seed_world()
        raw = {
            "app": {"name": "wxbot-internal-test", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.world_path), "index_db": str(self.tmp / "index.db")},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
            "llm": {"providers": [{
                "provider": "cfg-model", "base_url": "https://models.invalid/v1", "model_id": "cfg-model-id",
                "context_window": 8192, "max_output_tokens": 2048, "api_key": SECRET,
            }]},
        }
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.policy = AdminSecurityPolicy.from_config(self.cfg)
        self.app = create_app(self.cfg, policy=self.policy)
        if not any(getattr(route, "path", None) == "/internal" for route in self.app.routes):
            self.app.include_router(internal_router.router)
        self.client = TestClient(self.app, base_url=BASE)

    def _seed_world(self):
        conn = db.connect(self.world_path)
        try:
            schema_world.init(conn)
            schema_world.ensure_global_scope(conn)
            def account(key, name):
                cur = conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, NOW))
                sid = int(cur.lastrowid)
                conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",
                             (sid, key, "subject-" + key, name, NOW, NOW))
                return sid
            def group(key, name):
                cur = conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (key, NOW))
                sid = int(cur.lastrowid)
                conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)",
                             (sid, key, name, NOW, NOW))
                return sid
            self.account_a = account("acct-a", "示例助手测试账号甲")
            self.account_b = account("acct-b", "测试账号乙")
            self.room_a1 = group("room-a1@chatroom", "合成测试群甲一")
            self.room_a2 = group("room-a2@chatroom", "停用未授权群甲二")
            self.room_b = group("room-b@chatroom", "合成测试群乙一")
            for acc, room, state in (
                (self.account_a, self.room_a1, "active"), (self.account_a, self.room_a2, "inactive"),
                (self.account_b, self.room_b, "active"),
            ):
                conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,?,1,?)",
                             (acc, room, state, NOW))
            conn.commit()
        finally:
            conn.close()
        with closing(db.connect(self.world_path, readonly=True)) as world:
            self.owner_a = worklog.identity(world, self.account_a)
            self.owner_b = worklog.identity(world, self.account_b)
            self.audience_a1 = worklog.identity(world, self.account_a, self.room_a1)[1]
        self._work(
            "INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)",
            (self.owner_a, "svc-db", 1, "model", 1, json.dumps({"address": "https://db.invalid/v1", "model": "svc-model-a"}), b"cipher-a"),
        )
        self._work(
            "INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)",
            (self.owner_a, "svc-disabled", 1, "model", 0, json.dumps({"address": "https://off.invalid/v1", "model": "off"}), b""),
        )
        self._work(
            "INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)",
            (self.owner_b, "svc-b-only", 1, "model", 1, json.dumps({"address": "https://other.invalid/v1", "model": "b-model"}), b"cipher-b"),
        )

    def _work(self, sql, params=()):
        with worklog.open_work(self.world_path, write=True) as log:
            cur = log.execute(sql, params)
            return cur.fetchone() if cur.description else None

    def _read_work(self, sql, params=()):
        with worklog.open_work(self.world_path) as log:
            return log.execute(sql, params).fetchone() if log is not None else None

    def _scope(self, extra=None):
        value = {"account": self.account_a, "room": self.room_a1}
        if extra:
            value.update(extra)
        return value

    def _csrf(self):
        response = self.client.get("/internal")
        self.assertEqual(response.status_code, 200, response.text[:300])
        token = self.client.cookies.get(CSRF_COOKIE)
        self.assertTrue(token)
        return token

    def _post(self, action, body, csrf=True, origin=True):
        headers = {}
        if origin:
            headers["Origin"] = BASE
        if csrf:
            headers[CSRF_HEADER] = self._csrf()
        return self.client.post("/api/internal/" + action, headers=headers, json=body)

    def _ok(self, action, body):
        response = self._post(action, body)
        self.assertEqual(response.status_code, 200, response.text[:800])
        return response.json()

    def _policy_value(self, **over):
        value = dict(public_policy.defaults())
        value.update(enabled=True, rooms=[self.room_a1], per_turn=2, daily=5, timeout_ms=5000,
                     cache_minutes=10, max_query_chars=40, allowed_topics=["公开科普"], denied_terms=["私人信息"],
                     expires_at=0)
        value.update(over)
        return value

    def _valid_chains(self):
        return {
            "judge": [{"provider": "cfg-model", "model": "cfg-model-id", "timeout_ms": 30000}],
            "draft": [{"provider": "svc-db", "model": "svc-model-a", "timeout_ms": 20000}],
        }

    # ── 页面、入口、CSRF ──
    def test_html_page_has_sections_labels_and_csrf_enforced(self):
        response = self.client.get("/internal")
        self.assertEqual(response.status_code, 200)
        body = response.text
        for needle in ('id="internal-policy"', 'id="internal-model"', 'id="internal-memory"', 'id="internal-programs"',
                       'for="policy-enabled"', 'for="model-enabled"', 'for="memory-enabled"', 'for="program-input"',
                       'aria-live="polite"', 'role="alert"', '/static/internal.css', '/static/internal.js',
                       '当前环境阻塞，不执行任意临时脚本。', '只读查看；覆盖保留原稿并记录原因', 'id="memory-drafts"' ):
            self.assertIn(needle, body)
        self.assertNotIn(SECRET, body)
        # 写接口：缺 CSRF 或缺 Origin 都由中间件拒绝，路由本身不另做鉴权。
        no_csrf = self.client.post("/api/internal/open", headers={"Origin": BASE}, json={})
        self.assertEqual(no_csrf.status_code, 403)
        token = self._csrf()
        no_origin = self.client.post("/api/internal/open", headers={CSRF_HEADER: token}, json={})
        self.assertEqual(no_origin.status_code, 403)

    def test_open_returns_only_currently_authorized_scopes_and_no_secrets(self):
        for bad in ({"owner": self.owner_a}, {"account": self.account_a, "room": self.room_a1, "owner": "x"}):
            self.assertEqual(self._post("open", bad).status_code, 400)
        data = self._ok("open", {})
        pairs = {(s["account"], s["room"]) for s in data["scopes"]}
        self.assertEqual(pairs, {(self.account_a, self.room_a1), (self.account_b, self.room_b)})
        self.assertNotIn(self.room_a2, {s["room"] for s in data["scopes"]})
        text = json.dumps(data, ensure_ascii=False)
        for secret in (SECRET, INT_SECRET, "subject-", "wx_group_id", "cipher", "db.invalid"):
            self.assertNotIn(secret, text)
        self.assertEqual(self._post("no_such_action", {}).status_code, 404)

    # ── W6 公开搜索策略 ──
    def test_policy_default_off_save_revoke_conflict_and_scope_denial(self):
        view = self._ok("policy_view", self._scope())
        p = view["policy"]
        self.assertEqual((p["version"], p["epoch"], p["enabled"]), (0, 0, False))
        self.assertFalse(p["value"]["enabled"])
        self.assertEqual([r["id"] for r in p["authorized_rooms"]], [self.room_a1])
        self.assertEqual(self._read_work("SELECT COUNT(*) FROM studio_public_policy")[0], 0)

        # 错误保留：非法值/未确认都不落库，版本仍为 0。
        value = self._policy_value()
        self.assertEqual(self._post("policy_save", self._scope({"version": 0, "value": value, "confirm": False})).status_code, 400)
        bad = self._policy_value(allowed_topics=[SECRET])
        r = self._post("policy_save", self._scope({"version": 0, "value": bad, "confirm": True}))
        self.assertEqual(r.status_code, 400)
        self.assertNotIn(SECRET, r.text)
        self.assertEqual(self._ok("policy_view", self._scope())["policy"]["version"], 0)

        saved = self._ok("policy_save", self._scope({"version": 0, "value": value, "confirm": True}))
        p = saved["policy"]
        self.assertEqual((p["version"], p["epoch"], p["enabled"]), (1, 1, True))
        self.assertEqual(p["value"]["rooms"], [self.room_a1])
        self.assertEqual(p["value"]["allowed_topics"], ["公开科普"])
        self.assertEqual(saved["policy"]["authorized_room_ids"], [self.room_a1])
        # 保存后重新读取的新视图一致。
        again = self._ok("policy_view", self._scope())["policy"]
        self.assertEqual((again["version"], again["epoch"], again["value"]), (p["version"], p["epoch"], p["value"]))

        # 版本冲突：409 且库内仍为 v1；客户端可保留输入。
        stale = self._post("policy_save", self._scope({"version": 0, "value": self._policy_value(daily=6), "confirm": True}))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "version_conflict")
        self.assertEqual(self._ok("policy_view", self._scope())["policy"]["value"]["daily"], 5)

        # 跨账号群、注入 owner 都被拒绝，且不泄露路径。
        denied = self._post("policy_save", self._scope({"version": 1, "value": self._policy_value(rooms=[self.room_b]), "confirm": True}))
        self.assertEqual(denied.status_code, 400)
        self.assertNotIn(str(self.tmp), denied.text)
        injected = self._post("policy_save", {**self._scope(), "version": 1, "value": value, "confirm": True, "owner": "x"})
        self.assertEqual(injected.status_code, 400)

        revoke_wrong = self._post("policy_revoke", self._scope({"version": 0, "target_room": None, "confirm": True}))
        self.assertEqual(revoke_wrong.status_code, 409)
        revoked = self._ok("policy_revoke", self._scope({"version": 1, "target_room": None, "confirm": True}))
        rv = revoked["policy"]
        self.assertEqual((rv["version"], rv["epoch"], rv["enabled"]), (2, 2, False))
        self.assertEqual(self._ok("policy_view", self._scope())["policy"]["value"]["enabled"], False)
        # 再撤销未设置过 v0 的账号 B：先保存再按群撤销。
        b_save = self._ok("policy_save", {"account": self.account_b, "room": self.room_b, "version": 0, "value": self._policy_value(rooms=[self.room_b]), "confirm": True})
        self.assertTrue(b_save["policy"]["enabled"])
        b_rev = self._ok("policy_revoke", {"account": self.account_b, "room": self.room_b, "version": 1, "target_room": self.room_b, "confirm": True})
        self.assertFalse(b_rev["policy"]["enabled"])
        self.assertEqual(b_rev["policy"]["value"]["rooms"], [])
        # 账号 A 的另一个群越权访问
        cross = self._post("policy_view", {"account": self.account_a, "room": self.room_b})
        self.assertEqual(cross.status_code, 403)

    # ── W6 模型联网兜底 ──
    def test_model_fallback_views_save_set_capability_conflicts_and_no_probe(self):
        with mock.patch.object(model_fallback, "probe_target", side_effect=AssertionError("must not probe")) as probe:
            view = self._ok("model_view", self._scope())["model"]
            self.assertEqual((view["version"], view["epoch"], view["enabled"]), (0, 0, False))
            self.assertEqual(view["services"], ["cfg-model", "svc-db"])
            self.assertNotIn("svc-b-only", view["services"])
            self.assertNotIn("svc-disabled", view["services"])
            text = json.dumps(view, ensure_ascii=False)
            for leak in (SECRET, "https://", "api_key", "cipher-a", "sk-"):
                self.assertNotIn(leak, text)
            self.assertTrue(all(d["enabled"] for d in view["service_details"] if d["name"] in view["services"]))

            value = {"enabled": True, "total_timeout_ms": 15000, "members": [
                {"name": "m1", "service": "cfg-model", "model": "cfg-model-id", "protocol": model_fallback.PROTOCOLS[0], "capability": "unknown", "timeout": 10},
            ]}
            no_confirm = self._post("model_save", self._scope({"version": 0, "value": value, "confirm": False}))
            self.assertEqual(no_confirm.status_code, 400)
            saved = self._ok("model_save", self._scope({"version": 0, "value": value, "confirm": True}))
            m = saved["model"]
            self.assertEqual((m["version"], m["epoch"], m["enabled"]), (1, 1, True))
            self.assertEqual(m["value"]["members"][0]["capability"], "unknown")
            self.assertEqual(self._ok("model_view", self._scope())["model"]["value"]["members"][0]["service"], "cfg-model")

            # 未登记或属于其他账号的服务名不能引用；字段注入/版本冲突都不改库。
            for bad_service in ("unregistered-svc", "svc-b-only", "svc-disabled"):
                bad = json.loads(json.dumps(value))
                bad["members"][0]["service"] = bad_service
                r = self._post("model_save", self._scope({"version": 1, "value": bad, "confirm": True}))
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(self._ok("model_view", self._scope())["model"]["version"], 1)
            bad = json.loads(json.dumps(value)); bad["members"][0]["base_url"] = "https://evil.invalid"
            self.assertEqual(self._post("model_save", self._scope({"version": 1, "value": bad, "confirm": True})).status_code, 400)
            self.assertEqual(self._post("model_save", self._scope({"version": 0, "value": value, "confirm": True})).status_code, 409)
            self.assertEqual(self._post("model_set_capability", self._scope({"version": 1, "name": "m1", "capability": "supported", "protocol": model_fallback.PROTOCOLS[1], "confirm": True, "owner": "x"})).status_code, 400)

            cap_conflict = self._post("model_set_capability", self._scope({"version": 0, "name": "m1", "capability": "supported", "protocol": model_fallback.PROTOCOLS[1], "confirm": True}))
            self.assertEqual(cap_conflict.status_code, 409)
            cap = self._ok("model_set_capability", self._scope({"version": 1, "name": "m1", "capability": "supported", "protocol": model_fallback.PROTOCOLS[1], "confirm": True}))
            self.assertEqual(cap["model"]["version"], 2)
            member = cap["model"]["value"]["members"][0]
            self.assertEqual((member["capability"], member["protocol"]), ("supported", model_fallback.PROTOCOLS[1]))
            # supported 必须搭配明确协议；不存在的成员被 W6 拒绝
            self.assertEqual(self._post("model_set_capability", self._scope({"version": 2, "name": "missing", "capability": "unknown", "protocol": "", "confirm": True})).status_code, 400)
            # 设为 unknown 并清空协议，仍不发请求
            unk = self._ok("model_set_capability", self._scope({"version": 2, "name": "m1", "capability": "unknown", "protocol": "", "confirm": True}))
            self.assertEqual(unk["model"]["version"], 3)
            self.assertEqual(unk["model"]["value"]["members"][0]["capability"], "unknown")
            self.assertEqual(unk["model"]["value"]["members"][0]["protocol"], "")
            probe.assert_not_called()
        # 从未调用真实探测或网络客户端。
        self.assertNotIn("probe_result", json.dumps(self._ok("model_view", self._scope())))

    # ── W7 记忆工作稿 ──
    def test_memory_default_off_save_pause_and_authorization(self):
        view = self._ok("memory_view", self._scope())["memory"]
        self.assertFalse(view["status"]["enabled"]); self.assertFalse(view["status"]["configured"])
        self.assertEqual(view["status"]["revision"], 0)
        self.assertEqual(view["jobs"], []); self.assertEqual(view["drafts"], [])
        self.assertFalse(view["model_runtime"]["adapter_connected"])
        self.assertEqual(view["known_service_names"], ["cfg-model", "svc-db"])
        self.assertNotIn("svc-b-only", json.dumps(view, ensure_ascii=False))
        self.assertIsNone(self._read_work("SELECT name FROM sqlite_master WHERE type='table' AND name='memory_settings'"))
        # 默认 injected 不是已登记服务，不能直接保存。
        base = {"revision": 0, "enabled": False, "paused": False, "rules": view["status"]["rules"], "params": view["status"]["params"], "chains": view["status"]["chains"]}
        r = self._post("memory_save", self._scope({**base, "confirm": True}))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._ok("memory_view", self._scope())["memory"]["status"]["revision"], 0)

        chains = self._valid_chains(); params = dict(view["status"]["params"]); params.update(max_items=3, temperature=0.2)
        r = self._post("memory_save", self._scope({**base, "chains": chains, "params": params, "confirm": False}))
        self.assertEqual(r.status_code, 400)
        saved = self._ok("memory_save", self._scope({**base, "chains": chains, "params": params, "confirm": True}))
        st = saved["memory"]["status"]
        self.assertEqual((st["revision"], st["enabled"], st["paused"], st["configured"]), (1, False, False, True))
        self.assertEqual(saved["memory"]["status"]["chains"]["draft"][0]["provider"], "svc-db")
        # 旧版本/跨账号服务/非法参数都拒绝且不改库
        stale = self._post("memory_save", self._scope({**base, "enabled": True, "chains": chains, "params": params, "confirm": True}))
        self.assertEqual(stale.status_code, 409)
        for bad_chain in (
            {"judge": [{"provider": "svc-b-only", "model": "b-model", "timeout_ms": 1000}], "draft": chains["draft"]},
            {"judge": [{"provider": "injected", "model": "memory-judge", "timeout_ms": 1000}], "draft": chains["draft"]},
            {"judge": [], "draft": chains["draft"]},
        ):
            rr = self._post("memory_save", self._scope({**base, "revision": 1, "chains": bad_chain, "params": params, "confirm": True}))
            self.assertEqual(rr.status_code, 400, rr.text)
        badp = dict(params, unknown_field=1)
        self.assertEqual(self._post("memory_save", self._scope({**base, "revision": 1, "chains": chains, "params": badp, "confirm": True})).status_code, 400)
        self.assertEqual(self._ok("memory_view", self._scope())["memory"]["status"]["revision"], 1)

        enabled = self._ok("memory_save", self._scope({**base, "revision": 1, "enabled": True, "chains": chains, "params": params, "confirm": True}))
        self.assertEqual((enabled["memory"]["status"]["revision"], enabled["memory"]["status"]["enabled"]), (2, True))
        self.assertEqual(self._post("memory_set_paused", self._scope({"paused": True, "confirm": False})).status_code, 400)
        paused = self._ok("memory_set_paused", self._scope({"paused": True, "confirm": True}))
        self.assertTrue(paused["memory"]["status"]["paused"])
        resumed = self._ok("memory_set_paused", self._scope({"paused": False, "confirm": True}))
        self.assertFalse(resumed["memory"]["status"]["paused"])
        # 跨账号 scope / 任意 owner 被拒绝
        self.assertEqual(self._post("memory_save", {"account": self.account_a, "room": self.room_b, **base, "revision": 2, "chains": chains, "confirm": True}).status_code, 403)
        self.assertEqual(self._post("memory_save", {**self._scope(), **base, "revision": 2, "chains": chains, "confirm": True, "owner": self.owner_b}).status_code, 400)
        self.assertEqual(self._post("memory_view", {"account": self.account_b, "room": self.room_a1}).status_code, 403)
        # 只读调用未创建正式对象、提案
        with closing(db.connect(self.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 0)
            self.assertEqual(world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)

    def test_memory_lists_retry_supersede_and_readonly_draft_scope(self):
        # 先用公开接口启用并保存配置，再在临时工作库写入合成的失败任务/待审稿。
        status0 = self._ok("memory_view", self._scope())["memory"]["status"]
        payload = {"account": self.account_a, "room": self.room_a1, "revision": 0, "enabled": True, "paused": False,
                   "rules": status0["rules"], "params": status0["params"], "chains": self._valid_chains(), "confirm": True}
        self.assertEqual(self._ok("memory_save", payload)["memory"]["status"]["revision"], 1)
        now_ms = 1_800_000_000_000
        content = {"format": "memory-review-draft-v1", "status": "pending_review", "requires_human": True, "auto_governance": False,
                   "scope": "room_only", "items": [{"action": "create_object", "kind": "meme", "target": None,
                   "fields": {"term": "合成术语", "meaning": "合成释义"}, "evidence": ["uid-synthetic"],
                   "reason": "合成测试", "positives": ["合成问题"], "negatives": ["合成反例"],
                   "sources": [{"uid": "uid-synthetic", "sender_name": "合成群友", "quote": "合成原话", "content_digest": "abc", "ts_ms": 123}]}]}
        with closing(db.connect(self.world_path, readonly=True)) as lookup_world:
            audience_b = worklog.identity(lookup_world, self.account_b, self.room_b)[1]
        with worklog.open_work(self.world_path, write=True) as log:
            for owner, audience, acc, room, tag in (
                (self.owner_a, self.audience_a1, self.account_a, self.room_a1, "a"),
                (self.owner_b, audience_b, self.account_b, self.room_b, "b"),
            ):
                e1, e2 = "mse_event_" + tag + "_1", "mse_event_" + tag + "_2"
                log.execute("INSERT INTO memory_events(event_id,turn_id,owner,audience,account_scope_id,group_scope_id,completed_ms,version,part_count,trace_id,receipt_digest,payload_json,created_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (e1, 100 if tag == "a" else 200, owner, audience, acc, room, now_ms, 1, 1, "trace-" + tag, "rd-" + tag, "{}", now_ms))
                log.execute("INSERT INTO memory_events(event_id,turn_id,owner,audience,account_scope_id,group_scope_id,completed_ms,version,part_count,trace_id,receipt_digest,payload_json,created_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (e2, 101 if tag == "a" else 201, owner, audience, acc, room, now_ms, 1, 1, "trace2-" + tag, "rd2-" + tag, "{}", now_ms))
                log.execute("INSERT INTO memory_jobs(event_id,turn_id,owner,audience,account_scope_id,group_scope_id,status,reason,settings_revision,signature,attempts,stages_json,last_error,draft_id,lease_token,lease_until_ms,created_ms,updated_ms) VALUES(?,?,?,?,?,?,'failed','synthetic_failure',?,?,1,'{}','synthetic_error','','',0,?,?)",
                            (e1, 100 if tag == "a" else 200, owner, audience, acc, room, 1 if tag == "a" else 0, status0["signature"] if tag == "a" else "x", now_ms, now_ms))
                log.execute("INSERT INTO memory_drafts(id,event_id,turn_id,owner,audience,account_scope_id,group_scope_id,revision,status,content_json,supersedes,reason,created_ms,updated_ms) VALUES(?,?,?,?,?,?,?,1,'pending_review',?,'','',?,?)",
                            ("mdr_" + tag + "_draft", e2, 101 if tag == "a" else 201, owner, audience, acc, room, json.dumps(content, ensure_ascii=False), now_ms, now_ms))
        view = self._ok("memory_view", self._scope())["memory"]
        self.assertEqual(len(view["events"]), 2)
        self.assertEqual(len(view["jobs"]), 1)
        self.assertEqual((view["jobs"][0]["event_id"], view["jobs"][0]["status"], view["jobs"][0]["last_error"]), ("mse_event_a_1", "failed", "synthetic_error"))
        self.assertNotIn("mse_event_b_1", json.dumps(view))
        self.assertEqual([d["id"] for d in view["drafts"]], ["mdr_a_draft"])
        self.assertNotIn(content["items"][0]["fields"]["term"] + "B", json.dumps(view))

        # 只读草稿：本群可读，另一账号的稿不可借本群读；不改正式数据
        draft = self._ok("memory_draft", self._scope({"draft_id": "mdr_a_draft"}))
        self.assertEqual(draft["review_items"][0]["fields"]["term"], "合成术语")
        self.assertEqual(draft["content"]["items"][0]["sources"][0]["quote"], "合成原话")
        self.assertEqual(draft["content"]["requires_human"], True)
        self.assertEqual(self._post("memory_draft", self._scope({"draft_id": "mdr_b_draft"})).status_code, 400)
        self.assertNotIn("mdr_b_draft", json.dumps(self._ok("memory_view", self._scope())))

        # 重试：只重新入队，不立即调用模型；跨账号/未确认拒绝
        self.assertEqual(self._post("memory_retry", self._scope({"event_id": "mse_event_b_1", "confirm": True})).status_code, 400)
        self.assertEqual(self._post("memory_retry", self._scope({"event_id": "mse_event_a_1", "confirm": False})).status_code, 400)
        retried = self._ok("memory_retry", self._scope({"event_id": "mse_event_a_1", "confirm": True}))
        self.assertTrue(retried["retried"]); self.assertTrue(retried["queued_only"]); self.assertFalse(retried["model_invoked"])
        self.assertIn("不会立即调用模型", retried["notice"])
        row = self._read_work("SELECT status,attempts,last_error FROM memory_jobs WHERE event_id=?", ("mse_event_a_1",))
        self.assertEqual((row["status"], row["attempts"], row["last_error"]), ("queued", 1, "synthetic_error"))
        self.assertEqual(retried["memory"]["jobs"][0]["status"], "queued")
        # 已经不处于可重试状态，再次重试 409。
        self.assertEqual(self._post("memory_retry", self._scope({"event_id": "mse_event_a_1", "confirm": True})).status_code, 409)

        # 覆盖：reason 必填；只改独立工作稿，保留原稿并记录原因；重复覆盖 409。
        self.assertEqual(self._post("memory_supersede", self._scope({"draft_id": "mdr_a_draft", "reason": "   ", "confirm": True})).status_code, 400)
        self.assertEqual(self._post("memory_supersede", self._scope({"draft_id": "mdr_b_draft", "reason": "越权", "confirm": True})).status_code, 400)
        sup = self._ok("memory_supersede", self._scope({"draft_id": "mdr_a_draft", "reason": "人工核对后覆盖：合成原因", "confirm": True}))
        self.assertTrue(sup["superseded"]); self.assertEqual(sup["memory"]["drafts"][0]["status"], "superseded")
        after = self._ok("memory_draft", self._scope({"draft_id": "mdr_a_draft"}))
        self.assertEqual(after["draft"]["status"], "superseded")
        self.assertIn("superseded_reason", after["content"])
        self.assertIn("人工核对后覆盖", after["content"]["superseded_reason"])
        self.assertTrue(any(a["action"] == "draft_superseded" for a in sup["memory"]["audit"]))
        self.assertEqual(self._post("memory_supersede", self._scope({"draft_id": "mdr_a_draft", "reason": "再次", "confirm": True})).status_code, 409)
        with closing(db.connect(self.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 0)
            self.assertEqual(world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)

    # ── W4 注册程序、真实执行、拒绝不执行、隔离阻塞 ──
    def test_programs_registry_isolation_and_real_builtin_execution(self):
        overview = self._ok("programs_view", {})
        names = [p["name"] for p in overview["programs"]]
        for name in ("content.fingerprint", "provenance.reconcile", "duplicates.analyze", "rules.trial", "longtext.align", "changeset.verify", "retrieval.compare"):
            self.assertIn(name, names)
        fp = next(p for p in overview["programs"] if p["name"] == "content.fingerprint")
        for key in ("name", "version", "title", "description", "input_schema", "output_schema", "read_scope", "limits", "side_effects"):
            self.assertIn(key, fp)
        self.assertEqual(fp["side_effects"], "none")
        self.assertEqual(overview["isolation"]["verdict"], "blocked")
        self.assertFalse(overview["isolation"]["can_run_temp_script"])
        self.assertTrue(overview["isolation"]["blocked"])
        self.assertEqual(overview["isolation"]["blocker_code"], "isolation_unverified")
        self.assertEqual(overview["isolation"]["statement"], "当前环境阻塞，不执行任意临时脚本。")
        self.assertFalse(overview["isolation"]["script_execution_offered"])
        self.assertTrue(any(c["name"] == "verified_isolation_backend" and c["sufficient"] is False for c in overview["isolation"]["checks"]))
        # 真实隔离探测（只读）结果一致，且不存在执行临时脚本的 API。
        self.assertEqual(sandbox_isolation.probe_isolation().verdict, "blocked")
        self.assertEqual(self._post("temp_script", {"script": "print(1)"}).status_code, 404)

        bad_input = {"program": "content.fingerprint", "version": "1.0.0", "input": {"items": [{"id": "a", "text": "x"}], "path": "/etc/passwd"}, "confirm": True}
        with mock.patch.object(program_runtime.mp, "get_context") as spawn:
            rejected = self._post("program_run", bad_input)
            self.assertEqual(rejected.status_code, 200)
            payload = rejected.json()
            self.assertFalse(payload["result"]["ok"])
            self.assertEqual(payload["result"]["status"], "invalid_input")
            self.assertEqual(payload["result"]["error"]["code"], "forbidden_input_field")
            self.assertEqual(payload["result"]["output"], None)
            spawn.assert_not_called()
        with mock.patch.object(program_runtime.mp, "get_context") as spawn:
            not_object = self._post("program_run", {"program": "content.fingerprint", "version": "1.0.0", "input": ["not", "object"], "confirm": True})
            self.assertFalse(not_object.json()["result"]["ok"])
            self.assertEqual(not_object.json()["result"]["status"], "invalid_input")
            spawn.assert_not_called()
        self.assertEqual(self._post("program_run", {"program": "content.fingerprint", "version": "1.0.0", "input": {}, "confirm": False}).status_code, 400)
        missing_prog = self._ok("program_run", {"program": "not.registered", "version": None, "input": {}, "confirm": True})
        self.assertFalse(missing_prog["result"]["ok"]); self.assertEqual(missing_prog["result"]["status"], "not_found")

        good = {"program": "content.fingerprint", "version": "1.0.0", "confirm": True, "input": {
            "items": [{"id": "a", "text": "Hello  World"}, {"id": "b", "text": "Hello   World"}, {"id": "c", "text": "Other"}],
            "normalization": "collapse_whitespace",
        }}
        response = self._post("program_run", good)
        self.assertEqual(response.status_code, 200, response.text[:1000])
        data = response.json()
        r = data["result"]
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["status"], "succeeded")
        self.assertEqual(r["error"], None)
        self.assertEqual(r["exit_code"], 0)
        self.assertEqual(r["output"]["normalization"], "collapse_whitespace")
        self.assertTrue(r["output"]["duplicate_groups"])
        self.assertGreaterEqual(data["ledger_count"], 1)
        self.assertTrue(r["workspace_cleaned"])
        self.assertEqual(r["artifacts"], [])
        self.assertIsInstance(r["stdout"], str); self.assertIsInstance(r["stderr"], str)
        self.assertIn("stdout_truncated", r); self.assertEqual(r["stdout_bytes"], len(r["stdout"].encode("utf-8")))
        self.assertNotIn("w4-call-", json.dumps(data))
        with closing(db.connect(self.world_path, readonly=True)) as world:
            self.assertEqual(world.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 0)

    def test_js_error_paths_keep_input_and_clear_on_switch(self):
        js = (ROOT / "src/wxbot_studio/admin/static/internal.js").read_text(encoding="utf-8")
        for marker in ("已保留当前输入", "已保留当前表单输入", "state.gen += 1", "resetVisibleForScope", "isCurrent(gen, ticket, key", "renderPolicy();", "renderModel();", "renderMemory();"):
            self.assertIn(marker, js)
        # 服务端失败后不重新渲染表单；只有成功分支才更新 state 并调用 render*。
        self.assertGreaterEqual(js.count("已保留当前输入"), 5)
        for fn in ("policySave", "modelSave", "memorySave"):
            fn_at = js.index("async function " + fn + "(")
            next_fn = js.find("\n  async function ", fn_at + 10)
            block = js[fn_at: next_fn if next_fn > 0 else len(js)]
            catch_at = block.rfind("} catch (error) {")
            finally_at = block.index("} finally", catch_at)
            err_branch = block[catch_at: finally_at]
            self.assertNotIn("render", err_branch)
            self.assertIn("保留", err_branch)
        css = (ROOT / "src/wxbot_studio/admin/static/internal.css").read_text(encoding="utf-8")
        self.assertIn("@media(max-width:440px)", css)
        self.assertIn("focus-visible", css)
        self.assertNotIn("http://", css); self.assertNotIn("https://", css)


if __name__ == "__main__":
    unittest.main(verbosity=2)
