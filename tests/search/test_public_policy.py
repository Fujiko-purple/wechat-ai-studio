"""W6 公开查询策略、版本化缓存、撤销与旧精确模式兼容（全部离线替身）。"""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.search import model_fallback, public_policy, public_providers, public_settings  # noqa: E402
from wxbot_studio.storage import db, schema_world, worklog  # noqa: E402

TS = "2026-12-20T00:00:00Z"
QUERY = "北京今天公开天气预报"
URL = "https://example.org/public-page"
RESULT = {"title": "公开天气", "url": URL, "content": "周末晴朗，适合出行"}
KEYS = {name: "dummy-for-w6-" + name for name in public_settings.VENDORS}


def _fresh_world():
    folder = scratch_dir(prefix="w6-policy-")
    conn = db.connect(folder / "world.db")
    schema_world.init(conn)
    global_scope = schema_world.ensure_global_scope(conn)
    cur = conn.execute(
        "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
        ("account", "w6-account-1", TS),
    )
    account = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
        "VALUES(?,?,?,?,1,?,?)",
        (account, "w6-acct", "wxid_w6_bot", "W6测试账号", TS, TS),
    )

    def add_group(key, name):
        cursor = conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
            ("group", key, TS),
        )
        scope = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) "
            "VALUES(?,?,?,1,?,?,?)",
            (scope, key, name, "{}", TS, TS),
        )
        conn.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
            "VALUES(?,?,?,1,?)",
            (account, scope, "active", TS),
        )
        return scope

    room = add_group("w6-room-one@chatroom", "测试群")
    room2 = add_group("w6-room-two@chatroom", "保密研发群")
    return conn, {"account": account, "room": room, "room2": room2, "global": global_scope}


def ok_response():
    return httpx.Response(200, json={"results": [RESULT]})


class Base(unittest.TestCase):
    def setUp(self):
        self.w, self.scope = _fresh_world()
        self.addCleanup(self.w.close)
        self.path = Path(self.w.execute("PRAGMA database_list").fetchone()[2])
        self.account, self.room, self.room2 = (
            self.scope["account"], self.scope["room"], self.scope["room2"],
        )
        self.owner, self.audience = worklog.identity(self.w, self.account, self.room)
        _, self.audience2 = worklog.identity(self.w, self.account, self.room2)
        self.keys = KEYS
        self.patch = patch.object(
            public_settings,
            "credentials_for",
            side_effect=lambda log, owner, selected: {k: self.keys[k] for k in selected},
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def cfg(self, **extra):
        raw = {"paths": {"world_db": str(self.path)}}
        raw.update(extra)
        return Config(raw=raw, base_dir=self.path.parent)

    def legacy_value(self, **over):
        value = dict(
            public_settings.defaults(),
            chain=[dict(provider=key, timeout=n + 1) for n, key in enumerate(KEYS)],
        )
        value.update(over)
        return value

    def save_legacy(self, expected, value):
        with worklog.open_work(self.path, write=True) as log:
            return public_settings.save(log, self.w, self.account, expected, value, tuple(self.keys.values()))

    def policy_value(self, **over):
        value = dict(
            public_policy.defaults(),
            enabled=True,
            rooms=[self.room],
            per_turn=2,
            daily=20,
            timeout_ms=5000,
            cache_minutes=30,
            max_query_chars=80,
        )
        value.update(over)
        return value

    def save_policy(self, expected, value, **kwargs):
        with worklog.open_work(self.path, write=True) as log:
            return public_policy.save(
                log, self.w, self.account, expected, value, tuple(self.keys.values()), **kwargs
            )

    def policy_now(self):
        with worklog.open_work(self.path) as log:
            return public_policy.current(log, self.owner)


class PolicyStorageTests(Base):
    def test_default_off_and_existing_config_preserved(self):
        legacy = self.legacy_value(enabled=True, groups=[dict(room=self.room, queries=["北京天气"])])
        version = self.save_legacy(0, legacy)
        self.assertEqual(version, 1)
        before = self.policy_now()
        self.assertFalse(before.enabled)
        self.assertEqual((before.version, before.epoch), (0, 0))
        with worklog.open_work(self.path) as log:
            legacy_before = public_settings.current(log, self.owner)
        saved = self.save_policy(0, self.policy_value())
        self.assertEqual(saved, 1)
        with worklog.open_work(self.path) as log:
            legacy_after = public_settings.current(log, self.owner)
        self.assertEqual(legacy_before, legacy_after)
        self.assertEqual(legacy_after[0], 1)
        self.assertTrue(legacy_after[1]["enabled"])
        self.assertEqual(legacy_after[1]["groups"], [dict(room=self.room, queries=["北京天气"])])
        # 撤销策略同样不修改旧精确模式配置。
        with worklog.open_work(self.path, write=True) as log:
            public_policy.revoke(log, self.w, self.account, 1)
        with worklog.open_work(self.path) as log:
            self.assertEqual(public_settings.current(log, self.owner), legacy_after)

    def test_normalize_rejects_bad_fields_bounds_and_terms(self):
        base = self.policy_value()
        cases = []
        bad = dict(base)
        bad.pop("expires_at")
        cases.append(bad)
        cases.append(dict(base, extra=1))
        cases.append(dict(base, enabled="yes"))
        cases.append(dict(base, enabled=True, rooms=[]))
        cases.append(dict(base, rooms=[self.room, self.room]))
        cases.append(dict(base, rooms=[999999]))
        cases.append(dict(base, rooms=[True]))
        for field, value in (
            ("per_turn", 0), ("per_turn", True), ("per_turn", 7),
            ("daily", 0), ("daily", 10001), ("timeout_ms", 999), ("timeout_ms", 120001),
            ("cache_minutes", -1), ("cache_minutes", 1441),
            ("max_query_chars", 7), ("max_query_chars", 161),
            ("expires_at", True), ("expires_at", int(time.time()) - 10),
        ):
            cases.append(dict(base, **{field: value}))
        for term in ("https://example.org", "wxid_hidden", "sk-abcdef123456", "带\n换行", "x"):
            cases.append(dict(base, allowed_topics=[term]))
            cases.append(dict(base, denied_terms=[term]))
        cases.append(dict(base, allowed_topics=["天气", "天气"]))
        cases.append(dict(base, allowed_topics=["天气"], denied_terms=["天气"]))
        for value in cases:
            with self.assertRaises(ValueError, msg=str(value)):
                with worklog.open_work(self.path, write=True) as log:
                    public_policy.save(log, self.w, self.account, 0, value, tuple(self.keys.values()))
        before = self.policy_now()
        self.assertFalse(before.enabled)
        self.assertEqual(before.version, 0)

    def test_cas_epoch_expiry_and_revoke_room(self):
        future = int(time.time()) + 3600
        first = self.save_policy(0, self.policy_value(rooms=[self.room, self.room2], expires_at=future))
        self.assertEqual(first, 1)
        current = self.policy_now()
        self.assertEqual((current.version, current.epoch), (1, 1))
        self.assertTrue(current.enabled)
        with self.assertRaises(worklog.Conflict):
            self.save_policy(0, self.policy_value())
        with self.assertRaises(worklog.Conflict):
            with worklog.open_work(self.path, write=True) as log:
                public_policy.revoke(log, self.w, self.account, 0, room=self.room)
        with worklog.open_work(self.path, write=True) as log:
            self.assertEqual(public_policy.revoke(log, self.w, self.account, 1, room=self.room), 2)
        after = self.policy_now()
        self.assertEqual((after.version, after.epoch), (2, 2))
        self.assertTrue(after.enabled)
        self.assertEqual(after.value["rooms"], [self.room2])
        self.assertNotIn(str(self.room), after.audiences)
        rejected = public_policy.validate_proposal(
            after, QUERY, owner=self.owner, room=self.room, audience=self.audience,
            material=public_policy.PrivateMaterial(complete=True),
        )
        self.assertFalse(rejected.allowed)
        self.assertEqual(rejected.status, "cross_group")
        allowed = public_policy.validate_proposal(
            after, QUERY, owner=self.owner, room=self.room2, audience=self.audience2,
            material=public_policy.PrivateMaterial(complete=True),
        )
        self.assertTrue(allowed.allowed, allowed)
        with worklog.open_work(self.path, write=True) as log:
            self.assertEqual(public_policy.revoke(log, self.w, self.account, 2, room=self.room2), 3)
        after_all = self.policy_now()
        self.assertFalse(after_all.enabled)
        self.assertEqual(after_all.value["rooms"], [])
        self.assertEqual((after_all.version, after_all.epoch), (3, 3))
        with worklog.open_work(self.path, write=True) as log:
            public_policy.revoke(log, self.w, self.account, 3)
        self.assertEqual(self.policy_now().epoch, 4)

    def test_view_quota_namespaced_and_corruption_refuses(self):
        self.save_policy(0, self.policy_value(daily=3))
        with worklog.open_work(self.path, write=True) as log:
            log.execute(
                "INSERT INTO studio_search_counts VALUES(?,?,?)",
                (public_policy.count_key(self.audience), public_policy._day(int(time.time())), 2),
            )
        with worklog.open_work(self.path) as log:
            view = public_policy.view(log, self.w, self.account)
            self.assertEqual(view["today"][str(self.room)], 2)
            self.assertEqual(public_providers.taken(log, self.audience), 0)
            self.assertEqual(public_policy.policy_taken(log, self.audience), 2)
        with worklog.open_work(self.path, write=True) as log:
            log.execute("UPDATE studio_public_policy SET settings=? WHERE owner=?", ("{broken", self.owner))
        with worklog.open_work(self.path) as log:
            with self.assertRaises(ValueError):
                public_policy.current(log, self.owner)
        self.assertIsNone(
            public_providers.for_policy_group(self.cfg(), self.w, self.account, self.room)
        )


class PolicyValidationTests(Base):
    def snapshot(self, **over):
        value = self.policy_value(**over)
        return public_policy.PolicySnapshot(
            self.owner, 1, 1, value, {str(self.room): self.audience},
        )

    def complete(self, **over):
        return public_policy.PrivateMaterial(complete=True, **over)

    def test_allowed_normalized_and_scope_rejections(self):
        snap = self.snapshot()
        decision = public_policy.validate_proposal(
            snap, "  北京  今天公开天气预报  ", owner=self.owner, room=self.room,
            audience=self.audience, material=self.complete(),
        )
        self.assertTrue(decision.allowed, decision)
        self.assertEqual(decision.query, "北京 今天公开天气预报")
        self.assertEqual(
            public_policy.validate_proposal(
                snap, QUERY, owner="other-owner", room=self.room, audience=self.audience,
                material=self.complete(),
            ).status,
            "not_in_scope",
        )
        self.assertEqual(
            public_policy.validate_proposal(
                snap, QUERY, owner=self.owner, room=self.room2, audience=self.audience2,
                material=self.complete(),
            ).status,
            "cross_group",
        )
        self.assertEqual(
            public_policy.validate_proposal(
                snap, QUERY, owner=self.owner, room=self.room, audience=self.audience2,
                material=self.complete(),
            ).status,
            "not_in_scope",
        )
        disabled = self.snapshot(enabled=False)
        self.assertEqual(
            public_policy.validate_proposal(
                disabled, QUERY, owner=self.owner, room=self.room, audience=self.audience,
                material=self.complete(),
            ).status,
            "policy_disabled",
        )
        expired = self.snapshot(expires_at=1000)
        self.assertEqual(
            public_policy.validate_proposal(
                expired, QUERY, owner=self.owner, room=self.room, audience=self.audience,
                material=self.complete(), now=2000,
            ).status,
            "expired",
        )

    def test_private_original_identity_and_cross_group_blocked(self):
        snap = self.snapshot()
        material = public_policy.PrivateMaterial(
            texts=("小A昨天说暗河第三章结局是主角离开雾港", "另一条私有原话用于核对片段"),
            names=("小A", "测试群"),
            other_groups=("保密研发群",),
            credentials=("tvly-w6-secret-value",),
            complete=True,
        )
        cases = {
            "暗河第三章结局是主角离开雾港": "contains_private_fragment",
            "暗河第三章结局是什么": "contains_private_fragment",
            "小A近况怎么样": "contains_identity",
            "测试群最近在聊什么": "contains_identity",
            "保密研发群 项目进度": "cross_group",
            "查询 tvly-w6-secret-value": "contains_credential",
        }
        for query, expected in cases.items():
            result = public_policy.validate_proposal(
                snap, query, owner=self.owner, room=self.room, audience=self.audience,
                material=material,
            )
            self.assertFalse(result.allowed, query)
            self.assertEqual(result.status, expected, (query, result))
        partial = public_policy.PrivateMaterial(texts=("小A昨天说暗河第三章结局是主角离开雾港",), complete=False)
        self.assertEqual(
            public_policy.validate_proposal(
                snap, "暗河第三章结局是主角离开雾港", owner=self.owner, room=self.room,
                audience=self.audience, material=partial,
            ).status,
            "contains_private_fragment",
        )
        self.assertEqual(
            public_policy.validate_proposal(
                snap, QUERY, owner=self.owner, room=self.room, audience=self.audience,
                material=partial,
            ).status,
            "needs_confirmation",
        )
        unknown = public_policy.validate_proposal(
            snap, QUERY, owner=self.owner, room=self.room, audience=self.audience,
            material=None,
        )
        self.assertFalse(unknown.allowed)
        self.assertTrue(unknown.requires_confirmation)
        self.assertEqual(unknown.status, "needs_confirmation")
        collected = public_policy.collect_material(
            texts=[{"content": "一条群消息"}], names=["小A"], complete=True,
        )
        self.assertEqual(collected.texts, ("一条群消息",))
        self.assertTrue(collected.complete)

    def test_outbound_patterns_and_policy_terms(self):
        snap = self.snapshot(allowed_topics=["天气", "公开"], denied_terms=["内部爆料"], max_query_chars=40)
        rejected = {
            "": "invalid_query",
            "https://example.org/a": "contains_url",
            "www.example.org 页面": "contains_url",
            "联系 user@example.org": "contains_identity",
            "wxid_abcdef123456 说的": "contains_identity",
            "电话 13800138000": "contains_identity",
            "使用 sk-abcdef123456 查询": "contains_credential",
            "第一行\n第二行天气": "contains_group_chat",
            "查“暗河结局”天气": "contains_group_chat",
            "聊天记录 天气": "contains_group_chat",
            "天气" * 21: "too_long",
            "天气怎么样？会下雨吗？要带伞吗？": "not_public_query",
            "内部爆料 天气": "denied_term",
            "股票行情": "topic_not_allowed",
        }
        for query, expected in rejected.items():
            result = public_policy.validate_proposal(
                snap, query, owner=self.owner, room=self.room, audience=self.audience,
                material=self.complete(),
            )
            self.assertFalse(result.allowed, query)
            self.assertEqual(result.status, expected, (query, result))
        for query in ("北京公开天气", "周末公开天气如何"):
            result = public_policy.validate_proposal(
                snap, query, owner=self.owner, room=self.room, audience=self.audience,
                material=self.complete(),
            )
            self.assertTrue(result.allowed, result)


class PolicyChainTests(Base):
    def setUp(self):
        super().setUp()
        self.provider_version = self.save_legacy(0, self.legacy_value())
        self.policy_version = self.save_policy(0, self.policy_value())

    def material(self, **over):
        base = dict(texts=("群友私聊原文：暗河第三章结局是主角离开雾港",), names=("小A", "测试群"))
        base.update(over)
        return public_policy.PrivateMaterial(complete=True, **base)

    def chain(self, handler=None, *, cfg=None, model_transport=None):
        transport = httpx.MockTransport(handler) if handler is not None else None
        return public_providers.for_policy_group(
            cfg or self.cfg(), self.w, self.account, self.room,
            transport=transport, model_transport=model_transport,
        )

    def test_authorization_and_private_material_block_before_http(self):
        calls = []
        def handler(req):
            calls.append(req)
            return ok_response()
        chain = self.chain(handler)
        self.assertIsNotNone(chain)
        self.assertIsInstance(chain, public_providers.Chain)
        rows = chain(QUERY, timeout_ms=5000)
        self.assertEqual(rows, [])
        self.assertEqual(chain.last["status"], "needs_confirmation")
        rows = chain(QUERY, timeout_ms=5000, material=public_policy.PrivateMaterial(texts=("群聊原文",), complete=False))
        self.assertEqual(rows, [])
        self.assertEqual(chain.last["status"], "needs_confirmation")
        rows = chain(QUERY, timeout_ms=5000, material=public_policy.PrivateMaterial(texts=(QUERY,), complete=True))
        self.assertEqual(rows, [])
        self.assertEqual(chain.last["status"], "contains_private_fragment")
        self.assertEqual(calls, [])
        decision = chain.authorize(QUERY, self.material())
        self.assertTrue(decision.allowed, decision)
        rows = chain(QUERY, timeout_ms=5000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(calls), 1)
        body = json.loads(calls[0].content)
        self.assertEqual(body["query"], QUERY)
        self.assertNotIn("暗河第三章", calls[0].content.decode())
        self.assertEqual(chain.last["vendors"][0]["provider_id"], "tavily")
        self.assertEqual(chain.diagnostic()["status"], "ok")

    def test_vendor_empty_error_timeout_switch_in_order(self):
        calls = []
        def handler(req):
            calls.append(req)
            if len(calls) == 1:
                return httpx.Response(200, json={"results": []})
            if len(calls) == 2:
                return httpx.Response(500)
            return ok_response()
        chain = self.chain(handler)
        self.assertTrue(chain.authorize(QUERY, self.material()).allowed)
        rows = chain(QUERY, timeout_ms=5000)
        self.assertEqual(len(rows), 1)
        self.assertEqual([item["status"] for item in chain.last["vendors"]], ["empty", "http_error", "ok"])
        self.assertEqual([str(req.url) for req in calls], [policy_url for policy_url in (
            public_settings.VENDORS["tavily"].url,
            public_settings.VENDORS["exa"].url,
            public_settings.VENDORS["parallel"].url,
        )])
        self.assertEqual([item["provider_id"] for item in chain.last["vendors"]], ["tavily", "exa", "parallel"])
        self.assertNotIn("dummy-for-w6", json.dumps(chain.last, ensure_ascii=False))
        self.assertNotIn("cookie", str(calls[0].headers).lower())
        # 单独验证超时、限流也按顺序切换。
        calls2 = []
        def handler2(req):
            calls2.append(req)
            if len(calls2) == 1:
                raise httpx.ReadTimeout("timeout-shim")
            if len(calls2) == 2:
                return httpx.Response(429)
            return ok_response()
        chain2 = self.chain(handler2)
        query2 = "上海公开天气预报"
        self.assertTrue(chain2.authorize(query2, self.material()).allowed)
        rows = chain2(query2, timeout_ms=5000)
        self.assertEqual(len(rows), 1)
        self.assertEqual([item["status"] for item in chain2.last["vendors"]], ["timeout", "rate", "ok"])
        self.assertEqual(len(calls2), 3)

    def test_versioned_cache_hit_and_miss_after_policy_change(self):
        calls = []
        def handler(req):
            calls.append(req)
            return ok_response()
        first = self.chain(handler)
        self.assertTrue(first.authorize(QUERY, self.material()).allowed)
        rows = first(QUERY, timeout_ms=5000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(first.last["status"], "ok")
        self.assertEqual(len(calls), 1)
        second = self.chain(handler)
        self.assertTrue(second.authorize(QUERY, self.material()).allowed)
        cached_rows = second(QUERY, timeout_ms=5000)
        self.assertEqual(cached_rows, rows)
        self.assertEqual(second.last["status"], "cache")
        self.assertTrue(second.last["cached_outcome"])
        self.assertEqual(len(calls), 1)
        # 策略改版：epoch 递增并清掉旧缓存，同一查询必须重新外发。
        self.save_policy(1, self.policy_value(denied_terms=["内部爆料"]))
        third = self.chain(handler)
        self.assertEqual(third.epoch, 2)
        self.assertTrue(third.authorize(QUERY, self.material()).allowed)
        fresh_rows = third(QUERY, timeout_ms=5000)
        self.assertEqual(fresh_rows, rows)
        self.assertEqual(third.last["status"], "ok")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(first.last.get("policy_epoch"), third.epoch)

    def test_all_failed_empty_timeout_and_cache_disabled_never_resend(self):
        for index, (label, handler) in enumerate((
            ("error", lambda req: httpx.Response(500)),
            ("empty", lambda req: httpx.Response(200, json={"results": []})),
            ("timeout", lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout-shim"))),
        )):
            with self.subTest(label=label):
                calls = []
                def wrapped(req, handler=handler, calls=calls):
                    calls.append(req)
                    return handler(req)
                query = f"{label} 测试公开查询词"
                expected = {"error": "error", "empty": "empty", "timeout": "timeout"}[label]
                chain = self.chain(wrapped)
                self.assertTrue(chain.authorize(query, self.material()).allowed)
                before = self.policy_quota()
                self.assertEqual(chain(query, timeout_ms=5000), [])
                self.assertEqual(chain.last["status"], expected)
                self.assertEqual(len(calls), 3)
                self.assertEqual(self.policy_quota(), before + 1)
                # 同一 Chain 重复调用不再外发，也不重复占额度。
                self.assertEqual(chain(query, timeout_ms=5000), [])
                self.assertEqual(chain.last["status"], expected)
                self.assertTrue(chain.last["cached_outcome"])
                self.assertEqual(len(calls), 3)
                self.assertEqual(self.policy_quota(), before + 1)
                # 重建 Chain（模拟下一轮/进程重启）仍命中短期失败结果，不重复外发。
                again = self.chain(wrapped)
                self.assertTrue(again.authorize(query, self.material()).allowed)
                self.assertEqual(again(query, timeout_ms=5000), [])
                self.assertEqual(again.last["status"], expected)
                self.assertTrue(again.last["cached_outcome"])
                self.assertEqual(len(calls), 3)
                self.assertEqual(self.policy_quota(), before + 1)
        # cache_minutes=0 也不让失败结果重发。
        self.save_policy(1, self.policy_value(cache_minutes=0))
        calls = []
        def failing(req):
            calls.append(req)
            return httpx.Response(500)
        zero = self.chain(failing)
        q = "零缓存失败查询词"
        self.assertTrue(zero.authorize(q, self.material()).allowed)
        zero(q, timeout_ms=5000)
        self.assertEqual(len(calls), 3)
        rebuilt = self.chain(failing)
        self.assertTrue(rebuilt.authorize(q, self.material()).allowed)
        rebuilt(q, timeout_ms=5000)
        self.assertEqual(rebuilt.last["status"], "error")
        self.assertEqual(len(calls), 3)

    def policy_quota(self):
        with worklog.open_work(self.path) as log:
            return public_policy.policy_taken(log, self.audience)

    def test_cancel_stops_remaining_vendors_and_never_resends(self):
        calls = []
        stopped = False
        class StopTask(Exception):
            pass
        def handler(req):
            nonlocal stopped
            calls.append(req)
            stopped = True
            return httpx.Response(200, json={"results": []})
        def guard():
            if stopped:
                raise StopTask("任务已取消")
        chain = self.chain(handler)
        self.assertTrue(chain.authorize(QUERY, self.material()).allowed)
        with self.assertRaises(StopTask):
            chain(QUERY, timeout_ms=5000, guard=guard)
        self.assertEqual(len(calls), 1)
        self.assertEqual(chain.last["status"], "cancelled")
        self.assertEqual(self.policy_quota(), 1)
        # 重建 Chain 后同一查询直接回放取消结果，不再尝试剩余供应商。
        second = self.chain(handler)
        self.assertTrue(second.authorize(QUERY, self.material()).allowed)
        self.assertEqual(second(QUERY, timeout_ms=5000), [])
        self.assertEqual(second.last["status"], "cancelled")
        self.assertTrue(second.last["cached_outcome"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.policy_quota(), 1)

    def test_revocation_immediately_blocks_in_flight_and_cached(self):
        calls = []
        def handler(req):
            calls.append(req)
            with worklog.open_work(self.path, write=True) as log:
                public_policy.revoke(log, self.w, self.account, 1)
            return ok_response()
        chain = self.chain(handler)
        self.assertTrue(chain.authorize(QUERY, self.material()).allowed)
        self.assertEqual(chain(QUERY, timeout_ms=5000), [])
        self.assertEqual(chain.last["status"], "changed")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.chain(handler))
        current = self.policy_now()
        self.assertFalse(current.enabled)
        decision = public_policy.validate_proposal(
            current, QUERY, owner=self.owner, room=self.room, audience=self.audience,
            material=self.material(),
        )
        self.assertEqual(decision.status, "policy_disabled")
        with worklog.open_work(self.path) as log:
            self.assertEqual(log.execute("SELECT count(*) FROM studio_search_cache WHERE audience=?", (self.audience,)).fetchone()[0], 0)
        # 旧 Chain 的 guard 也会在下一次调用拒绝已撤销授权。
        self.assertEqual(chain(QUERY, timeout_ms=5000), [])
        self.assertEqual(len(calls), 1)

    def test_per_turn_daily_limits_and_replay_without_extra_quota(self):
        self.save_policy(1, self.policy_value(per_turn=1, daily=2, cache_minutes=60))
        calls = []
        def handler(req):
            calls.append(req)
            return ok_response()
        first = self.chain(handler)
        self.assertTrue(first.authorize(QUERY, self.material()).allowed)
        self.assertEqual(len(first(QUERY, timeout_ms=5000)), 1)
        query2 = "上海公开天气预报"
        self.assertTrue(first.authorize(query2, self.material()).allowed)
        self.assertEqual(first(query2, timeout_ms=5000), [])
        self.assertEqual(first.last["status"], "limit")
        self.assertEqual(len(calls), 1)
        # 新一轮重建 Chain：QUERY 命中缓存不占额度，query2 才真正外发。
        second = self.chain(handler)
        self.assertTrue(second.authorize(QUERY, self.material()).allowed)
        self.assertTrue(second.authorize(query2, self.material()).allowed)
        self.assertEqual(len(second(QUERY, timeout_ms=5000)), 1)
        self.assertEqual(second.last["status"], "cache")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(second(query2, timeout_ms=5000)), 1)
        self.assertEqual(len(calls), 2)
        third = self.chain(handler)
        query3 = "广州公开天气预报"
        self.assertTrue(third.authorize(query3, self.material()).allowed)
        self.assertEqual(third(query3, timeout_ms=5000), [])
        self.assertEqual(third.last["status"], "daily_limit")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.policy_quota(), 2)

    def test_expired_policy_and_disabled_are_not_usable(self):
        with worklog.open_work(self.path, write=True) as log:
            row = log.execute("SELECT settings FROM studio_public_policy WHERE owner=?", (self.owner,)).fetchone()
            body = json.loads(row[0])
            body["value"]["expires_at"] = 1
            log.execute(
                "UPDATE studio_public_policy SET version=version+1,epoch=epoch+1,settings=? WHERE owner=?",
                (worklog.encode(body), self.owner),
            )
        self.assertIsNone(self.chain(lambda req: ok_response()))

    def test_legacy_exact_mode_compatible_with_policy_enabled(self):
        legacy = self.legacy_value(
            enabled=True, groups=[dict(room=self.room, queries=["北京天气"])],
        )
        version = self.save_legacy(self.provider_version, legacy)
        self.assertEqual(version, 2)
        with worklog.open_work(self.path) as log:
            before = public_settings.current(log, self.owner)
        self.assertEqual(before[1]["groups"], [dict(room=self.room, queries=["北京天气"])])
        calls = []
        def handler(req):
            calls.append(req)
            return ok_response()
        transport = httpx.MockTransport(handler)
        legacy_chain = public_providers.for_group(self.cfg(), self.w, self.account, self.room, transport=transport)
        self.assertIsNotNone(legacy_chain)
        self.assertEqual(legacy_chain("未批准的词", timeout_ms=4000), [])
        self.assertEqual(legacy_chain.last["status"], "not_approved")
        self.assertEqual(calls, [])
        rows = legacy_chain("北京天气", timeout_ms=4000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(legacy_chain.last["status"], "ok")
        cached = public_providers.for_group(self.cfg(), self.w, self.account, self.room, transport=transport)
        self.assertEqual(cached("北京天气", timeout_ms=4000), rows)
        self.assertEqual(cached.last["status"], "cache")
        # 新策略模式仍可独立外发并保持自己的缓存与计数。
        policy_chain = self.chain(handler)
        self.assertTrue(policy_chain.authorize(QUERY, self.material()).allowed)
        self.assertEqual(len(policy_chain(QUERY, timeout_ms=5000)), 1)
        self.assertEqual(policy_chain.last["status"], "ok")
        self.assertEqual(len(calls), 2)
        with worklog.open_work(self.path) as log:
            self.assertEqual(public_settings.current(log, self.owner), before)
            self.assertEqual(public_providers.taken(log, self.audience), 1)
            self.assertEqual(public_policy.policy_taken(log, self.audience), 1)

    def test_legacy_failure_memo_within_same_chain(self):
        legacy = self.legacy_value(enabled=True, groups=[dict(room=self.room, queries=[QUERY])], daily=10)
        self.save_legacy(self.provider_version, legacy)
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(500)
        chain = public_providers.for_group(
            self.cfg(), self.w, self.account, self.room, transport=httpx.MockTransport(handler)
        )
        self.assertEqual(chain(QUERY, timeout_ms=5000), [])
        self.assertEqual(chain.last["status"], "error")
        self.assertEqual(len(calls), 3)
        self.assertEqual(chain(QUERY, timeout_ms=5000), [])
        self.assertEqual(chain.last["status"], "error")
        self.assertTrue(chain.last["cached_outcome"])
        self.assertEqual(len(calls), 3)
        rebuilt = public_providers.for_group(
            self.cfg(), self.w, self.account, self.room, transport=httpx.MockTransport(handler)
        )
        self.assertEqual(rebuilt(QUERY, timeout_ms=5000), [])
        self.assertEqual(rebuilt.last["status"], "error")
        self.assertTrue(rebuilt.last["cached_outcome"])
        self.assertEqual(len(calls), 3)
        with worklog.open_work(self.path) as log:
            self.assertEqual(public_providers.taken(log, self.audience), 1)

    def test_legacy_cancel_stops_and_rebuilt_chain_does_not_resend(self):
        legacy = self.legacy_value(enabled=True, groups=[dict(room=self.room, queries=[QUERY])], daily=10)
        self.save_legacy(self.provider_version, legacy)
        calls = []
        stopped = False
        class StopTask(Exception):
            pass
        def handler(req):
            nonlocal stopped
            calls.append(req)
            stopped = True
            return httpx.Response(500)
        def guard():
            if stopped:
                raise StopTask("任务已取消")
        chain = public_providers.for_group(
            self.cfg(), self.w, self.account, self.room, transport=httpx.MockTransport(handler)
        )
        with self.assertRaises(StopTask):
            chain(QUERY, timeout_ms=5000, guard=guard)
        self.assertEqual(len(calls), 1)
        self.assertEqual(chain.last["status"], "cancelled")
        rebuilt = public_providers.for_group(
            self.cfg(), self.w, self.account, self.room, transport=httpx.MockTransport(handler)
        )
        self.assertEqual(rebuilt(QUERY, timeout_ms=5000), [])
        self.assertEqual(rebuilt.last["status"], "cancelled")
        self.assertTrue(rebuilt.last["cached_outcome"])
        self.assertEqual(len(calls), 1)

    def test_policy_chain_uses_model_fallback_after_vendor_failure(self):
        legacy = self.legacy_value(enabled=False, chain=[dict(provider="tavily", timeout=2)])
        self.save_legacy(self.provider_version, legacy)
        self.save_policy(1, self.policy_value())
        cfg = self.cfg(**{
            "llm": {"providers": [{
                "provider": "w6-model", "base_url": "https://model.example/v1",
                "model_id": "fake-1", "api_key": "sk-w6-model-dummy",
            }]}
        })
        with worklog.open_work(self.path, write=True) as log:
            self.assertEqual(model_fallback.save(log, self.owner, 0, {
                "enabled": True,
                "members": [{
                    "name": "first", "service": "w6-model", "model": "fake-search-model",
                    "protocol": "openai_chat_web_search_options", "capability": "supported", "timeout": 5,
                }],
                "total_timeout_ms": 5000,
            }), 1)
        vendor_calls, model_calls = [], []
        def vendor(req):
            vendor_calls.append(req)
            return httpx.Response(500)
        def model(req):
            model_calls.append(req)
            return httpx.Response(200, json={"choices": [{"message": {
                "content": "根据公开预报，周末晴朗。",
                "annotations": [{"type": "url_citation", "url_citation": {"url": URL, "title": "公开天气"}}],
            }}]})
        chain = self.chain(vendor, cfg=cfg, model_transport=httpx.MockTransport(model))
        self.assertTrue(chain.authorize(QUERY, self.material()).allowed)
        rows = chain(QUERY, timeout_ms=5000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], URL)
        self.assertEqual(len(vendor_calls), 1)
        self.assertEqual(len(model_calls), 1)
        self.assertEqual(chain.last["status"], "ok")
        self.assertEqual(chain.last["fallback"]["status"], "ok")
        self.assertEqual(chain.last["model_attempts"][0]["sent"], True)
        body = json.loads(model_calls[0].content)
        self.assertEqual(body["messages"], [{"role": "user", "content": QUERY}])
        self.assertEqual(body["model"], "fake-search-model")
        self.assertIn("web_search_options", body)
        self.assertNotIn("暗河第三章", model_calls[0].content.decode())
        self.assertNotIn("sk-w6-model-dummy", json.dumps(chain.diagnostic(), ensure_ascii=False))
        # 成功后命中缓存，不再调用供应商或模型兜底。
        again = self.chain(vendor, cfg=cfg, model_transport=httpx.MockTransport(model))
        self.assertTrue(again.authorize(QUERY, self.material()).allowed)
        cached = again(QUERY, timeout_ms=5000)
        self.assertEqual(cached, rows)
        self.assertEqual(again.last["status"], "cache")
        self.assertEqual(len(vendor_calls), 1)
        self.assertEqual(len(model_calls), 1)


if __name__ == "__main__":
    unittest.main()