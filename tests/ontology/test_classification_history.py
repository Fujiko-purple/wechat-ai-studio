"""R2 历史分类底层：当时可知（as_of）正式版本/开关/权限复核，以及 as_of 元数据时点证明。"""
from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as registry, classification_rules as rules
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import classifications as class_search
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"


def ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class ClassificationHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r2-history-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,))
        self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,))
        self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.e1 = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (self.e1, self.group, "研发交接记录", "procedure", "研发", "发布前检查部署清单与回滚步骤"))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _definition(self, name="交接类"):
        return {"schema_version": 1, "name": name, "aliases": ["交接"], "definition": "交接与回滚说明",
                "include_when": "研发交接", "exclude_when": "闲聊", "positive_examples": ["发布前要核对交接清单吗？"], "negative_examples": ["今晚谁值班？"],
                "retrieval_terms": ["交接"],
                "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": ["交接"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def _review(self):
        return {"confirmed": True, "positive_example": "发布前要核对交接清单吗？", "negative_example": "今晚谁值班？"}

    def _publish(self, defn=None, *, target=None, head=0):
        defn = self._definition() if defn is None else defn
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=target, expected_head=head)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=target, expected_head=head, preview_token=pre["preview_token"], actor_id="t", rationale="测试", review=self._review())
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return int(r.detail["class_id"]), int(r.detail["version"])

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        return registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])["epoch"]

    def _settings_ts(self, epoch, iso):
        self.conn.execute("UPDATE classification_settings SET created_at=? WHERE account_scope_id=? AND group_scope_id=? AND epoch=?", (iso, self.acct, self.group, int(epoch)))
        self.conn.commit()

    def _version_ts(self, class_id, version, iso, *, class_row=False):
        self.conn.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=?", (iso, int(class_id), int(version)))
        if class_row:
            self.conn.execute("UPDATE semantic_classes SET created_at=?, updated_at=? WHERE class_id=?", (iso, iso, int(class_id)))
        self.conn.commit()

    def test_as_of_class_versions_exclude_future_classes_and_match_current_separately(self):
        a, _ = self._publish(self._definition("历史类一")); self._version_ts(a, 1, "2026-01-01T00:00:00Z", class_row=True)
        self._settings_ts(1, "2025-12-01T00:00:00Z")
        e2 = self._enable(); self._settings_ts(e2, "2025-12-02T00:00:00Z")
        _, _ = self._publish(self._definition("历史类一改"), target=a, head=1); self._version_ts(a, 2, "2026-03-01T00:00:00Z")
        # 发布新版本/新类会 bump epoch，但这些设置行在真实当前时间才出现；保留在更晚时刻。
        current_settings = self.conn.execute("SELECT epoch FROM classification_settings WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC", (self.acct, self.group)).fetchone()[0]
        self.conn.execute("UPDATE classification_settings SET created_at='2026-05-01T00:00:00Z' WHERE epoch>?", (e2,)); self.conn.commit()
        b, _ = self._publish(self._definition("未来类")); self._version_ts(b, 1, "2026-05-01T00:00:00Z", class_row=True)
        latest_epoch = self.conn.execute("SELECT epoch FROM classification_settings WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC", (self.acct, self.group)).fetchone()[0]
        self.conn.execute("UPDATE classification_settings SET created_at='2026-05-01T00:00:00Z' WHERE epoch=?", (latest_epoch,)); self.conn.commit()
        s1 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-02-01T00:00:00Z"))
        self.assertTrue(s1["available"]); self.assertEqual(s1.get("mode"), "as_of"); self.assertEqual(s1.get("as_of_ms"), ms("2026-02-01T00:00:00Z"))
        self.assertEqual([(c["class_id"], c["version"], c["definition"]["name"]) for c in s1["classes"]], [(a, 1, "历史类一")])
        s2 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-04-01T00:00:00Z"))
        self.assertEqual([(c["class_id"], c["version"], c["definition"]["name"]) for c in s2["classes"]], [(a, 2, "历史类一改")])
        s3 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-06-01T00:00:00Z"))
        self.assertEqual([(c["class_id"], c["version"]) for c in s3["classes"]], [(a, 2), (b, 1)])
        current = registry.runtime_snapshot(self.conn, self.acct, self.group)
        self.assertEqual(current.get("mode"), "current")
        self.assertEqual([(c["class_id"], c["version"]) for c in current["classes"]], [(a, 2), (b, 1)])
        self.assertNotEqual(s3["fingerprint"], current["fingerprint"], "历史模式不得与当前快照共享指纹/缓存键")
        self.assertNotEqual(s1["fingerprint"], s2["fingerprint"])
        same = registry.snapshot_for_turn(self.conn, self.acct, self.group, mode="as_of", as_of_ms=ms("2026-04-01T00:00:00Z"))
        self.assertEqual(same["fingerprint"], s2["fingerprint"]); self.assertEqual(same.get("mode"), "as_of")
        self.assertEqual(same.get("object_knowledge"), "as_of_filtered_current_state"); self.assertFalse(same.get("history_complete", True))
        cur = registry.snapshot_for_turn(self.conn, self.acct, self.group)
        self.assertEqual(cur.get("mode"), "current"); self.assertEqual(cur.get("object_knowledge"), "current")
        self.assertEqual([c["class_id"] for c in cur["classes"]], [a, b])

    def test_as_of_retire_and_restore_version_rollback_no_future_leak(self):
        a, _ = self._publish(self._definition("交接类")); self._version_ts(a, 1, "2026-01-01T00:00:00Z", class_row=True)
        e1 = self.conn.execute("SELECT epoch FROM classification_settings WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC", (self.acct, self.group)).fetchone()[0]
        self._settings_ts(e1, "2025-12-01T00:00:00Z")
        e2 = self._enable()
        rp = registry.retire_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=a, expected_head=1, reason="停用")
        res = registry.submit_retire(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=a, expected_head=1, preview_token=rp["preview_token"], rationale="停用")
        rr = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r"); self.assertEqual(rr.outcome, "success", rr)
        self._version_ts(a, 2, "2026-03-01T00:00:00Z")
        rp2 = registry.restore_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=a, source_version=1, expected_head=2)
        res2 = registry.submit_restore(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, class_id=a, source_version=1, expected_head=2, preview_token=rp2["preview_token"], rationale="恢复", review=self._review())
        rr2 = approval.approve(self.conn, res2["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r"); self.assertEqual(rr2.outcome, "success", rr2)
        self._version_ts(a, 3, "2026-05-01T00:00:00Z")
        # 后续 epoch 行都不早于恢复/停用时间；把它们放到更晚时刻，避免污染更早的 as_of。
        self.conn.execute("UPDATE classification_settings SET created_at='2026-02-01T00:00:00Z' WHERE epoch=?", (e2,))
        self.conn.execute("UPDATE classification_settings SET created_at='2026-02-15T00:00:00Z' WHERE epoch>?", (e2,)); self.conn.commit()
        before = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-02-10T00:00:00Z"))
        self.assertEqual([(c["class_id"], c["version"]) for c in before["classes"]], [(a, 1)], "停用前仍为当时有效版本")
        retired = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-04-01T00:00:00Z"))
        self.assertEqual(retired["classes"], [], "停用版本在截止时点不可见，恢复发生在之后也不得提前出现")
        restored = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-06-01T00:00:00Z"))
        self.assertEqual([(c["class_id"], c["version"], c["definition"]["name"]) for c in restored["classes"]], [(a, 3, "交接类")])
        self.assertEqual(restored["classes"][0]["definition"], before["classes"][0]["definition"], "版本回退使用已恢复定义但版本号不倒退")

    def test_as_of_settings_enabled_and_epoch_follow_history(self):
        a, _ = self._publish(self._definition("交接类")); self._version_ts(a, 1, "2026-01-01T00:00:00Z", class_row=True)
        self._settings_ts(1, "2026-01-01T00:00:00Z")
        e2 = self._enable(); self._settings_ts(e2, "2026-03-01T00:00:00Z")
        self.conn.execute("SELECT 1")
        # 关闭再开启，验证历史时点采用最近一条已知设置而非当前值。
        st = registry.settings_state(self.conn, self.acct, self.group)
        e3 = registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=st["epoch"], actor_id="admin", reason="暂停")["epoch"]; self._settings_ts(e3, "2026-05-01T00:00:00Z")
        st = registry.settings_state(self.conn, self.acct, self.group)
        e4 = registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"], actor_id="admin", reason="恢复")["epoch"]; self._settings_ts(e4, "2026-07-01T00:00:00Z")
        s0 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2025-12-01T00:00:00Z"))
        self.assertTrue(s0["available"]); self.assertFalse(s0["enabled"]); self.assertEqual(s0["epoch"], 0); self.assertEqual(s0["classes"], [])
        s1 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-02-01T00:00:00Z"))
        self.assertFalse(s1["enabled"]); self.assertEqual([c["class_id"] for c in s1["classes"]], [])
        s2 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-04-01T00:00:00Z"))
        self.assertTrue(s2["enabled"]); self.assertEqual(s2["epoch"], e2); self.assertEqual([c["class_id"] for c in s2["classes"]], [a])
        s3 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-06-01T00:00:00Z"))
        self.assertFalse(s3["enabled"]); self.assertEqual(s3["epoch"], e3); self.assertEqual(s3["classes"], [])
        s4 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-08-01T00:00:00Z"))
        self.assertTrue(s4["enabled"]); self.assertEqual(s4["epoch"], e4); self.assertEqual([c["class_id"] for c in s4["classes"]], [a])
        self.assertTrue(registry.runtime_snapshot(self.conn, self.acct, self.group)["enabled"])

    def test_as_of_invalid_cutoff_mode_and_permission_binding(self):
        for bad in (None, 0, -1, True, "2026-01-01"):
            snap = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, bad)
            self.assertFalse(snap["available"], (bad, snap)); self.assertEqual(snap.get("reason"), "invalid_as_of")
        bad_mode = registry.snapshot_for_turn(self.conn, self.acct, self.group, mode="draft")
        self.assertFalse(bad_mode["available"]); self.assertEqual(bad_mode.get("reason"), "invalid_classification_mode")
        a, _ = self._publish(self._definition("交接类"))
        self._version_ts(a, 1, "2026-01-01T00:00:00Z", class_row=True)
        # 权限在读取时点被撤回：历史分类也不能绕过当前读取权限。
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,)); self.conn.commit()
        with self.assertRaises(registry.ClassificationError) as ctx:
            registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, ms("2026-02-01T00:00:00Z"))
        self.assertEqual(ctx.exception.code, "scope_denied")

    def test_snapshot_still_current_respects_as_of_cutoff_and_permission(self):
        a, _ = self._publish(self._definition("交接类")); self._version_ts(a, 1, "2026-01-01T00:00:00Z", class_row=True)
        e1 = self.conn.execute("SELECT epoch FROM classification_settings WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC", (self.acct, self.group)).fetchone()[0]
        self._settings_ts(e1, "2025-12-01T00:00:00Z"); e2 = self._enable(); self._settings_ts(e2, "2025-12-02T00:00:00Z")
        cutoff = ms("2026-02-01T00:00:00Z")
        snap = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, cutoff)
        current_before = registry.runtime_snapshot(self.conn, self.acct, self.group)
        # 截止之后才发布的新类不影响历史快照是否仍为当前可证明的 as_of。
        b, _ = self._publish(self._definition("未来类")); self._version_ts(b, 1, "2026-06-01T00:00:00Z", class_row=True)
        latest = self.conn.execute("SELECT MAX(epoch) FROM classification_settings WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)).fetchone()[0]
        self._settings_ts(latest, "2026-06-01T00:00:00Z")
        ok, fresh = class_search.snapshot_still_current(self.conn, snap)
        self.assertTrue(ok, "未来当前变更不能推翻历史定点快照"); self.assertEqual(fresh["fingerprint"], snap["fingerprint"])
        self.assertFalse(class_search.snapshot_still_current(self.conn, current_before)[0], "当前模式仍须感知新发布")
        # 把历史版本改成截止后才出现（回填/时点变化）→ as_of 快照不再一致。
        self._version_ts(a, 1, "2026-03-01T00:00:00Z")
        stale, _ = class_search.snapshot_still_current(self.conn, snap)
        self.assertFalse(stale, "同一截止时点的投影变化必须触发撤回")
        snap2 = registry.runtime_snapshot_as_of(self.conn, self.acct, self.group, cutoff)
        self.assertEqual(snap2["classes"], [])
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)); self.conn.commit()
        denied, fresh_denied = class_search.snapshot_still_current(self.conn, snap)
        self.assertFalse(denied); self.assertIsNone(fresh_denied)

    def _obj(self, kind="entity", *, created="2026-01-01T00:00:00Z", updated="2026-01-01T00:00:00Z", version=1, status="active", name="对象", summary="说明"):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?)", (kind, self.group, status, int(version), created, updated))
        oid = int(cur.lastrowid)
        if kind == "entity":
            self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", "研发", summary))
        self.conn.commit(); return oid

    def test_as_of_metadata_pool_filters_future_modified_objects_parents_aliases_sources(self):
        cutoff = ms("2026-02-01T00:00:00Z")
        old = self._obj(created="2026-01-01T00:00:00Z", updated="2026-01-01T00:00:00Z", name="历史回滚步骤对象", summary="回滚步骤历史说明")
        updated_late = self._obj(created="2026-01-01T00:00:00Z", updated="2026-03-01T00:00:00Z", version=1, name="回滚步骤已改对象", summary="截止后修改并回退版本")
        future = self._obj(created="2026-03-01T00:00:00Z", updated="2026-03-01T00:00:00Z", name="未来回滚步骤对象", summary="回滚步骤未来出现")
        rows, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["回滚步骤"], as_of_ms=cutoff)
        ids = {int(r["id"]) for r in rows}
        self.assertIn(old, ids); self.assertNotIn(updated_late, ids, "截止后修改/版本回退的对象无法证明当时内容，必须跳过"); self.assertNotIn(future, ids)
        # 别名：截止后才加的别名不能帮助对象进入当时分类辅助。
        aliased = self._obj(name="普通标题对象", summary="普通说明")
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,'exact',1,'2026-03-01T00:00:00Z','2026-03-01T00:00:00Z')", ("暗号别名", aliased, self.group)); self.conn.commit()
        hit_future, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["暗号别名"], as_of_ms=cutoff)
        self.assertNotIn(aliased, {int(r["id"]) for r in hit_future})
        no_asof, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["暗号别名"])
        self.assertIn(aliased, {int(r["id"]) for r in no_asof})
        old_alias = self._obj(name="旧别名对象", summary="没有标题匹配")
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,'exact',1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')", ("旧时别称", old_alias, self.group)); self.conn.commit()
        hit_old, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["旧时别称"], as_of_ms=cutoff)
        self.assertIn(old_alias, {int(r["id"]) for r in hit_old})
        # 父项：章节本身及父作品都在截止前，父作品截止后修改/归档 → 章节不得进入 as_of 元数据池。
        def chapter(work_created="2026-01-01T00:00:00Z", work_updated="2026-01-01T00:00:00Z", work_status="active"):
            w = self._obj("work", created=work_created, updated=work_updated, status=work_status)
            self.conn.execute("INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(?,?,?,?,?)", (w, self.group, "回滚步骤父作品", "手册", "父说明")); self.conn.commit()
            ch = self._obj("chapter", name="回滚步骤章节", summary="章节摘要")
            self.conn.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary,char_count) VALUES(?,?,?,?,?,?,?,?)", (ch, self.group, w, 1.0, "回滚步骤章节", "回滚步骤正文", "摘要", 6)); self.conn.commit()
            return w, ch
        w_old, ch_old = chapter()
        w_late, ch_late = chapter(work_updated="2026-03-01T00:00:00Z")
        w_gone, ch_gone = chapter(work_updated="2026-01-02T00:00:00Z", work_status="archived")
        prow, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=("chapter",), terms=["回滚步骤"], as_of_ms=cutoff)
        pids = {int(r["id"]) for r in prow}
        self.assertIn(ch_old, pids); self.assertNotIn(ch_late, pids, "父项截止后修改，无历史版本可证明"); self.assertNotIn(ch_gone, pids, "父项当前失效/归档")
        # 来源：截止后才新增的来源消息/绑定不能进入当时可知的元数据池。
        def source_obj(msg_uid, ts_iso, os_created):
            o = self._obj(name="回滚步骤来源对象" + msg_uid, summary="回滚步骤来源说明")
            self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (msg_uid, self.group, "wxid_u", "小A", "text", "回滚步骤来源原话", ms(ts_iso), "2026-01-01T00:00:00Z"))
            self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,created_at) VALUES(?,?,?,?,0,?)", (o, msg_uid, "evidence", 0, os_created)); self.conn.commit(); return o
        src_old = source_obj("msg-old", "2026-01-10T00:00:00Z", "2026-01-10T00:00:00Z")
        src_late = source_obj("msg-future", "2026-03-10T00:00:00Z", "2026-03-10T00:00:00Z")
        src_link_late = source_obj("msg-old-2", "2026-01-10T00:00:00Z", "2026-03-10T00:00:00Z")
        srow, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["回滚步骤来源"], as_of_ms=cutoff)
        sids = {int(r["id"]) for r in srow}
        self.assertIn(src_old, sids); self.assertNotIn(src_late, sids, "截止后的来源消息不可用"); self.assertNotIn(src_link_late, sids, "截止后新增的来源绑定不可用")

    def test_as_of_metadata_uses_parsed_ms_for_mixed_iso_offsets_and_fractions(self):
        cutoff = ms("2026-02-01T00:00:00Z")
        # +08:00 的 2026-02-01T07:00 是 2026-01-31T23:00Z（截止前）；纯字符串比较会误判为截止后。
        inside = self._obj(created="2026-01-01T00:00:00+08:00", updated="2026-02-01T07:00:00+08:00", name="回滚步骤混合时区内", summary="回滚步骤时区正例")
        # -05:00 的 2026-01-31T20:00 是 2026-02-01T01:00Z（截止后）；纯字符串比较会误判为截止前。
        outside = self._obj(created="2026-01-01T00:00:00-05:00", updated="2026-01-31T20:00:00-05:00", name="回滚步骤混合时区外", summary="回滚步骤时区反例")
        frac = self._obj(created="2026-01-01T00:00:00.500Z", updated="2026-01-31T23:59:59.999Z", name="回滚步骤小数秒内", summary="回滚步骤小数秒正例")
        rows, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["回滚步骤"], as_of_ms=cutoff)
        ids = {int(r["id"]) for r in rows}
        self.assertIn(inside, ids); self.assertIn(frac, ids, "带小数秒的 ISO 必须按解析毫秒比较")
        self.assertNotIn(outside, ids)


if __name__ == "__main__":
    unittest.main()