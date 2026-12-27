"""W3 工作区草稿：保存未解决冲突、修订、版本保护、放弃、送审后不改正式对象。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "ontology"))

from _scratch import scratch_dir
from test_reorganization import enable_reorg_proposal_actions
from wxbot_studio.curator import reorganization_store as store
from wxbot_studio.ontology import approval, proposals, repo, reorganization as rz
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.curator import reorg_trial
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_reorg, schema_world, worklog

TS = "2026-12-20T00:00:00Z"


class ReorgWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w3-reorg-work-")
        self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        enable_reorg_proposal_actions(self.conn)
        schema_reorg.install_schema(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acc',?)", (TS,))
        self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)", (self.acct, "acc", "wxid_a", "账号", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room',?)", (TS,))
        self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)", (self.group, "room", "合成群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.allowed = [self.gid, self.acct, self.group]
        self.keep = self._entity("工作稿保留", "旧摘要")
        self.absorb = self._entity("工作稿吸收", "新摘要")

    def tearDown(self):
        self.conn.close()

    def _entity(self, name, summary):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.group, TS, TS))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", "研发", summary))
        return oid

    def _plan(self, *, resolved=False):
        op = {"op_id": "m1", "type": "merge", "retain": {"object_id": self.keep, "expected_version": 1},
              "absorb": [{"object_id": self.absorb, "expected_version": 1}]}
        if resolved:
            op["field_resolutions"] = [{"field": "canonical_name", "strategy": "retain"},
                                       {"field": "summary", "strategy": "retain"}]
        return {"schema_version": 1, "account_scope_id": self.acct, "group_scope_id": self.group,
                "title": "工作区草稿", "rationale": "先保存再修订", "operations": [op]}

    def test_save_update_revision_guard_abandon_and_submit_draft(self):
        # 未解决字段冲突也可保存草稿，但预览明确 ready=False。
        d1 = store.save_draft(self.conn, self.scope, self._plan(resolved=False), actor_id="draft-tester")
        self.assertTrue(d1["created"]); self.assertFalse(d1["preview"]["ready"])
        with self.assertRaises(rz.ReorgError) as ctx:
            store.submit_draft(self.conn, self.scope, d1["draft_id"], expected_revision=1, actor_id="tester")
        self.assertEqual(ctx.exception.code, "unresolved_conflicts")
        self.assertEqual(store.get_changeset(self.conn, self.scope, d1["draft_id"])["status"], "draft")
        # 修订冲突解决，版本递增；旧 revision 再写被拒。
        d2 = store.save_draft(self.conn, self.scope, self._plan(resolved=True), draft_id=d1["draft_id"], expected_revision=1, actor_id="draft-tester")
        self.assertFalse(d2["created"]); self.assertEqual(d2["revision"], 2); self.assertTrue(d2["preview"]["ready"])
        with self.assertRaises(rz.ReorgError) as ctx:
            store.save_draft(self.conn, self.scope, self._plan(resolved=True), draft_id=d1["draft_id"], expected_revision=1)
        self.assertEqual(ctx.exception.code, "revision_conflict")
        listing = store.list_changesets(self.conn, self.scope, self.acct, self.group, status="draft")
        self.assertEqual([x["id"] for x in listing], [d1["draft_id"]]); self.assertEqual(listing[0]["revision"], 2)
        # 放弃另一个草稿不改正式对象。
        d3 = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="draft-tester")
        abandoned = store.abandon_draft(self.conn, self.scope, d3["draft_id"], expected_revision=1, actor_id="draft-tester")
        self.assertEqual(abandoned["status"], "abandoned")
        self.assertEqual(store.get_changeset(self.conn, self.scope, d3["draft_id"])["status"], "abandoned")
        self.assertFalse(repo.get_object(self.conn, self.keep, allow_archived=True)["summary"] == "新摘要")
        # 送审草稿：原子创建 pending 提案；正式对象未变、无审计；原草稿标记 abandoned。
        submitted = store.submit_draft(self.conn, self.scope, d1["draft_id"], expected_revision=2, actor_id="tester")
        self.assertTrue(submitted["created"]); self.assertEqual(submitted["draft_status"], "abandoned")
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (d1["draft_id"],)).fetchone()[0], "abandoned")
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (submitted["changeset_id"],)).fetchone()[0], "pending")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (submitted["proposal_id"],)).fetchone()[0], "pending")
        self.assertEqual((repo.get_object(self.conn, self.keep)["version"], repo.get_object(self.conn, self.absorb)["status"]), (1, "active"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 0)
        result = rz.approve_proposal(self.conn, proposals.get(self.conn, submitted["proposal_id"]),
                                     allowed_scope_ids=self.allowed, actor_type="admin", actor_id="reviewer")
        self.assertEqual(result.outcome, "success", result)
        self.assertEqual(repo.get_object(self.conn, self.keep)["summary"], "旧摘要")
        self.assertEqual(repo.get_object(self.conn, self.absorb, allow_archived=True)["status"], "archived")

    def test_workspace_real_trial_is_isolated_persisted_and_keeps_formal_objects(self):
        index = db.connect(self.tmp / "index.db")
        schema_index.init(index)
        try:
            for item in indexer.list_objects(self.conn):
                header, body = indexer.compose_object_text(item["object_type"], item)
                indexer.write_object_chunks(index, object_id=item["object_id"], scope_id=item["scope_id"],
                                            header=header, body=body, source_version=item["source_version"])
            plan = self._plan(resolved=True)
            for resolution in plan["operations"][0]["field_resolutions"]:
                if resolution["field"] == "summary":
                    resolution.clear()
                    resolution.update({"field": "summary", "strategy": "append", "separator": "\n"})
            detail_before = (repo.get_object(self.conn, self.keep)["version"],
                             repo.get_object(self.conn, self.absorb, allow_archived=True)["status"])
            counts_before = tuple(self.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                                  for table in ("proposals", "audit_logs", "outbox_events", "reorg_changesets"))
            hook = lambda normalized, _core: reorg_trial.run_trial(
                self.conn, index, self.scope, normalized, questions=["新摘要"],
            )
            saved = store.save_draft(self.conn, self.scope, plan, actor_id="trial-tester", trial=hook)
            self.assertEqual(saved["preview"]["trial"]["status"], "benefited", saved)
            self.assertEqual(saved["preview"]["trial"]["summary"]["improved"], 1, saved)
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual(loaded["preview"]["trial"]["status"], "benefited", loaded)
            self.assertEqual((repo.get_object(self.conn, self.keep)["summary"],
                              repo.get_object(self.conn, self.absorb, allow_archived=True)["summary"]),
                             ("旧摘要", "新摘要"))
            submitted = store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                           expected_revision=saved["revision"], actor_id="trial-tester", trial=hook)
            self.assertEqual(submitted["preview"]["trial"]["status"], "benefited", submitted)
            stored = json.loads(self.conn.execute("SELECT preview_json FROM reorg_changesets WHERE id=?",
                                                  (submitted["changeset_id"],)).fetchone()[0])
            self.assertEqual(stored["trial"]["status"], "benefited", stored.get("trial"))
            self.assertEqual((repo.get_object(self.conn, self.keep)["version"],
                              repo.get_object(self.conn, self.absorb, allow_archived=True)["status"]),
                             detail_before)
            # 保存/送审本身新增 2 个 changeset、1 提案/审计/outbox；试查没有额外写正式表。
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0],
                             counts_before[3] + 2)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0],
                             counts_before[0] + 1)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], counts_before[1])
            self.assertFalse(worklog.location(self.tmp / "world.db").exists(),
                             "试查的临时工作库只能存在于隔离目录并随退出清理")
        finally:
            index.close()

    # ── R4：送审的试查在写事务外，写事务内重验并原子消费草稿 ─────────────
    def _counts(self, *tables):
        return {t: int(self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]) for t in tables}

    def _trial_ok(self):
        return {"status": "benefited", "executed": True, "passed": True,
                "summary": {"scored": 1, "improved": 1}, "cases": []}

    def test_submit_draft_rejects_edit_during_trial_without_creating_proposal(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        other = db.connect(self.tmp / "world.db")
        try:
            seen = {}
            def hook(normalized, core):
                seen["in_transaction"] = self.conn.in_transaction
                seen["ready"] = core.get("ready")
                changed = self._plan(resolved=True)
                changed["title"] = "试查期间并发改稿"
                changed["rationale"] = "另一位管理员修改"
                edited = store.save_draft(other, self.scope, changed, draft_id=saved["draft_id"],
                                          expected_revision=saved["revision"], actor_id="other")
                seen["edited_revision"] = edited["revision"]
                return self._trial_ok()
            before = self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events")
            with self.assertRaises(rz.ReorgError) as ctx:
                store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                   expected_revision=saved["revision"], actor_id="drafter", trial=hook)
            self.assertFalse(seen.get("in_transaction"), "试查必须在写事务外执行")
            self.assertTrue(seen.get("ready"), seen)
            self.assertEqual(seen.get("edited_revision"), 2, seen)
            self.assertEqual(ctx.exception.code, "revision_conflict")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events"), before,
                             "并发改稿后不得留下为旧稿创建的新提案/变更集")
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual((loaded["status"], loaded["revision"], loaded["title"]),
                             ("draft", 2, "试查期间并发改稿"))
            self.assertNotIn("submitted_proposal_id", loaded["result"])
            self.assertNotIn("submitted_changeset_id", loaded["result"])
        finally:
            other.close()

    def test_submit_draft_rejects_abandon_during_trial_without_creating_proposal(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        other = db.connect(self.tmp / "world.db")
        try:
            seen = {}
            def hook(normalized, core):
                seen["in_transaction"] = self.conn.in_transaction
                store.abandon_draft(other, self.scope, saved["draft_id"],
                                    expected_revision=saved["revision"], actor_id="other")
                seen["abandoned"] = True
                return self._trial_ok()
            before = self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events")
            with self.assertRaises(rz.ReorgError) as ctx:
                store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                   expected_revision=saved["revision"], actor_id="drafter", trial=hook)
            self.assertFalse(seen.get("in_transaction"), "试查必须在写事务外执行")
            self.assertTrue(seen.get("abandoned"), seen)
            self.assertEqual(ctx.exception.code, "not_draft")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events"), before,
                             "试查期间已放弃的草稿不能仍被送审生成提案")
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual((loaded["status"], loaded["revision"]), ("abandoned", 2))
            self.assertNotIn("submitted_proposal_id", loaded["result"])
        finally:
            other.close()

    def test_submit_draft_rechecks_authorization_inside_write_transaction(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        other = db.connect(self.tmp / "world.db")
        try:
            seen = {}
            def hook(normalized, core):
                seen["in_transaction"] = self.conn.in_transaction
                other.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
                seen["revoked"] = True
                return self._trial_ok()
            before = self._counts("proposals", "reorg_changesets")
            with self.assertRaises(rz.ReorgError) as ctx:
                store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                   expected_revision=saved["revision"], actor_id="drafter", trial=hook)
            self.assertFalse(seen.get("in_transaction"), "试查必须在写事务外执行")
            self.assertTrue(seen.get("revoked"), seen)
            self.assertEqual((ctx.exception.code, ctx.exception.status), ("scope_denied", 403))
            self.assertEqual(self._counts("proposals", "reorg_changesets"), before)
            other.execute("UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,))
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual((loaded["status"], loaded["revision"]), ("draft", 1))
        finally:
            other.execute("UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,))
            other.close()

    def test_submit_draft_rechecks_content_and_preview_validity_inside_write_transaction(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        other = db.connect(self.tmp / "world.db")
        try:
            seen = {}
            def tamper_content(normalized, core):
                seen["in_transaction"] = self.conn.in_transaction
                changed = self._plan(resolved=True)
                changed["title"] = "同修订被换内容"
                other.execute("UPDATE reorg_changesets SET plan_json=? WHERE id=?",
                              (store._dumps(changed), saved["draft_id"]))
                return self._trial_ok()
            before = self._counts("proposals", "reorg_changesets")
            with self.assertRaises(rz.ReorgError) as ctx:
                store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                   expected_revision=saved["revision"], actor_id="drafter", trial=tamper_content)
            self.assertFalse(seen.get("in_transaction"), "试查必须在写事务外执行")
            self.assertEqual((ctx.exception.code, ctx.exception.status), ("draft_changed", 409))
            self.assertEqual(self._counts("proposals", "reorg_changesets"), before)
            self.assertEqual(store.get_changeset(self.conn, self.scope, saved["draft_id"])["status"], "draft")

            saved2 = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
            def stale_preview(normalized, core):
                seen["preview_in_transaction"] = self.conn.in_transaction
                # 试查期间被合并对象被另一事务修改：重算预览应出现未解决冲突，不能仍送审旧预览。
                other.execute("UPDATE entities SET summary=? WHERE object_id=?", ("并发新摘要", self.absorb))
                other.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.absorb,))
                return self._trial_ok()
            before2 = self._counts("proposals", "reorg_changesets")
            with self.assertRaises(rz.ReorgError) as ctx2:
                store.submit_draft(self.conn, self.scope, saved2["draft_id"],
                                   expected_revision=saved2["revision"], actor_id="drafter", trial=stale_preview)
            self.assertFalse(seen.get("preview_in_transaction"), "试查必须在写事务外执行")
            self.assertEqual((ctx2.exception.code, ctx2.exception.status), ("unresolved_conflicts", 422))
            self.assertEqual(self._counts("proposals", "reorg_changesets"), before2)
            loaded2 = store.get_changeset(self.conn, self.scope, saved2["draft_id"])
            self.assertEqual((loaded2["status"], loaded2["revision"]), ("draft", 1))
            self.assertNotIn("submitted_proposal_id", loaded2["result"])
        finally:
            other.close()

    def test_submit_draft_atomically_rolls_back_proposal_when_draft_consume_fails(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        self.conn.execute(
            "CREATE TRIGGER r4_block_draft_consume BEFORE UPDATE OF status ON reorg_changesets "
            "WHEN NEW.status='abandoned' AND NEW.result_json LIKE '%submitted_proposal_id%' "
            "BEGIN SELECT RAISE(ABORT, 'synthetic consume failure'); END")
        try:
            before = self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events")
            with self.assertRaises(rz.ReorgError) as ctx:
                store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                   expected_revision=saved["revision"], actor_id="drafter", trial=lambda n, c: self._trial_ok())
            self.assertIn(ctx.exception.code, {"submit_failed", "proposal_create_failed"})
            self.assertEqual(self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events"), before,
                             "消费草稿失败必须连同同事务中的新提案/变更集一起回滚")
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual((loaded["status"], loaded["revision"]), ("draft", 1))
            self.assertFalse(self.conn.in_transaction)
        finally:
            self.conn.execute("DROP TRIGGER IF EXISTS r4_block_draft_consume")

    def test_submit_draft_repeated_same_revision_is_idempotent_and_does_not_rerun_trial(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        first = store.submit_draft(self.conn, self.scope, saved["draft_id"], expected_revision=saved["revision"],
                                   actor_id="drafter", trial=lambda n, c: self._trial_ok())
        self.assertTrue(first["created"], first)
        self.assertEqual(first["draft_status"], "abandoned")
        self.assertEqual(first["preview"]["trial"]["status"], "benefited", first)
        counts = self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events")
        calls = {"trial": 0, "probe": 0}
        def trial_again(normalized, core):
            calls["trial"] += 1
            return self._trial_ok()
        again = store.submit_draft(self.conn, self.scope, saved["draft_id"], expected_revision=saved["revision"],
                                   actor_id="drafter", trial=trial_again)
        self.assertEqual(calls["trial"], 0, "同一修订的幂等重试不应再次试查")
        self.assertIs(again["created"], False, again)
        self.assertTrue(again.get("already_submitted"), again)
        self.assertEqual((again["proposal_id"], again["changeset_id"]),
                         (first["proposal_id"], first["changeset_id"]), again)
        self.assertEqual((again["draft_id"], again["draft_status"]), (saved["draft_id"], "abandoned"))
        self.assertEqual(again["preview"]["trial"]["status"], "benefited", again)
        self.assertEqual(self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events"), counts,
                         "重复同修订重试不得新增提案、变更集、审计或 outbox")
        loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
        self.assertEqual((loaded["status"], loaded["revision"]), ("abandoned", 2))
        self.assertEqual(loaded["result"]["submitted_proposal_id"], first["proposal_id"])
        self.assertEqual(loaded["result"]["submitted_changeset_id"], first["changeset_id"])
        # 另一修订/已手工放弃的草稿不能借幂等命中跳过校验。
        manual = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        store.abandon_draft(self.conn, self.scope, manual["draft_id"], expected_revision=manual["revision"], actor_id="drafter")
        with self.assertRaises(rz.ReorgError) as ctx:
            store.submit_draft(self.conn, self.scope, manual["draft_id"], expected_revision=manual["revision"], actor_id="drafter")
        self.assertEqual(ctx.exception.code, "not_draft")

    # ── R4：保存时 ready 的摘要基线在送审时必须仍然成立 ─────────────────
    def test_submit_draft_rejects_saved_baseline_invalidated_before_submit(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        self.assertTrue(saved["preview"]["ready"], saved)
        saved_row = self.conn.execute(
            "SELECT plan_digest,base_state_digest,preview_digest FROM reorg_changesets WHERE id=?",
            (saved["draft_id"],)).fetchone()
        self.assertEqual(tuple(saved_row), (saved["plan_digest"], saved["preview"]["state_digest"],
                                            saved["preview"]["preview_digest"]))
        self.assertEqual(saved["preview"]["plan_digest"], saved["plan_digest"])
        other = db.connect(self.tmp / "world.db")
        try:
            # 保存后、送审前只新增一条别名关系：不改草稿修订号，预览仍 ready，
            # 但保存时记录的基线摘要已不再等于当前世界的重算结果。
            other.execute(
                "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at) VALUES(?,?,?,?,?)",
                (self.group, "保存后新增别名", self.keep, TS, TS))
        finally:
            other.close()
        recomputed = rz.preview(self.conn, self.scope, self._plan(resolved=True))
        self.assertTrue(recomputed["ready"], recomputed)
        self.assertEqual(recomputed["plan_digest"], saved["plan_digest"])
        self.assertNotEqual(recomputed["state_digest"], saved["preview"]["state_digest"])
        self.assertNotEqual(recomputed["preview_digest"], saved["preview"]["preview_digest"])
        calls = {"trial": 0}
        def hook(normalized, core):
            calls["trial"] += 1
            return self._trial_ok()
        before = self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events")
        with self.assertRaises(rz.ReorgError) as ctx:
            store.submit_draft(self.conn, self.scope, saved["draft_id"], expected_revision=saved["revision"],
                               actor_id="drafter", trial=hook)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("preview_stale", 409))
        self.assertEqual(calls["trial"], 0, "保存基线已失效时不应运行试查或送审")
        self.assertEqual(self._counts("proposals", "reorg_changesets", "audit_logs", "outbox_events"), before)
        loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
        self.assertEqual((loaded["status"], loaded["revision"]), ("draft", 1))
        self.assertNotIn("submitted_proposal_id", loaded["result"])

    def test_submit_draft_rationale_cannot_rewrite_saved_plan_content(self):
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        saved_rationale = saved["preview"]["plan"]["rationale"]
        self.assertEqual(saved_rationale, "先保存再修订")
        calls = {"trial": 0}
        def hook(normalized, core):
            calls["trial"] += 1
            return self._trial_ok()
        before = self._counts("proposals", "reorg_changesets")
        with self.assertRaises(rz.ReorgError) as ctx:
            store.submit_draft(self.conn, self.scope, saved["draft_id"], expected_revision=saved["revision"],
                               actor_id="drafter", rationale="被送审参数偷换的理由", trial=hook)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("rationale_conflict", 409))
        self.assertEqual(calls["trial"], 0)
        self.assertEqual(self._counts("proposals", "reorg_changesets"), before)
        loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
        self.assertEqual(loaded["status"], "draft")
        self.assertEqual(loaded["plan"]["rationale"], saved_rationale)
        # 相同理由不是偷换，仍可按原保存内容送审。
        submitted = store.submit_draft(self.conn, self.scope, saved["draft_id"],
                                       expected_revision=saved["revision"], actor_id="drafter",
                                       rationale=saved_rationale, trial=hook)
        self.assertTrue(submitted["created"], submitted)
        payload = json.loads(self.conn.execute("SELECT payload_json FROM proposals WHERE id=?",
                                               (submitted["proposal_id"],)).fetchone()[0])
        self.assertEqual(payload["plan"]["rationale"], saved_rationale)
        self.assertEqual(payload["plan_digest"], saved["plan_digest"])
        self.assertEqual(payload["base_state_digest"], saved["preview"]["state_digest"])
        self.assertEqual(payload["preview_digest"], saved["preview"]["preview_digest"])

    def test_consumed_submission_replay_verifies_scope_and_mutual_binding(self):
        plan_a = self._plan(resolved=True)
        saved_a = store.save_draft(self.conn, self.scope, plan_a, actor_id="drafter")
        first_a = store.submit_draft(self.conn, self.scope, saved_a["draft_id"], expected_revision=1,
                                     actor_id="drafter", trial=lambda n, c: self._trial_ok())
        plan_b = self._plan(resolved=True)
        plan_b["title"] = "另一份完全不同的计划"
        saved_b = store.save_draft(self.conn, self.scope, plan_b, actor_id="drafter")
        first_b = store.submit_draft(self.conn, self.scope, saved_b["draft_id"], expected_revision=1,
                                     actor_id="drafter", trial=lambda n, c: self._trial_ok())
        self.assertNotEqual(first_a["changeset_id"], first_b["changeset_id"])
        self.assertNotEqual(first_a["plan_digest"], first_b["plan_digest"])
        # 把 A 的回执标记篡改成指向 B 的合法提案/变更集对：计划摘要不符，不得幂等命中 B。
        self.conn.execute(
            "UPDATE reorg_changesets SET result_json=json_set(result_json, "
            "'$.submitted_proposal_id', ?, '$.submitted_changeset_id', ?) WHERE id=?",
            (first_b["proposal_id"], first_b["changeset_id"], saved_a["draft_id"]))
        before = self._counts("proposals", "reorg_changesets")
        with self.assertRaises(rz.ReorgError) as ctx:
            store.submit_draft(self.conn, self.scope, saved_a["draft_id"], expected_revision=1,
                               actor_id="drafter", trial=lambda n, c: self._trial_ok())
        self.assertEqual(ctx.exception.code, "not_draft")
        self.assertEqual(self._counts("proposals", "reorg_changesets"), before)
        # 仅交换两个 id（提案指向 B、变更集仍是 A）：互绑校验失败，也不得返回任何一对。
        self.conn.execute(
            "UPDATE reorg_changesets SET result_json=json_set(result_json, "
            "'$.submitted_proposal_id', ?, '$.submitted_changeset_id', ?) WHERE id=?",
            (first_b["proposal_id"], first_a["changeset_id"], saved_a["draft_id"]))
        with self.assertRaises(rz.ReorgError) as ctx2:
            store.submit_draft(self.conn, self.scope, saved_a["draft_id"], expected_revision=1,
                               actor_id="drafter", trial=lambda n, c: self._trial_ok())
        self.assertEqual(ctx2.exception.code, "not_draft")
        self.assertEqual(self._counts("proposals", "reorg_changesets"), before)
        # 原始未篡改的 B 草稿仍能正常幂等重放自己的提案。
        replay_b = store.submit_draft(self.conn, self.scope, saved_b["draft_id"], expected_revision=1,
                                      actor_id="drafter", trial=lambda n, c: self._trial_ok())
        self.assertEqual((replay_b["proposal_id"], replay_b["changeset_id"]),
                         (first_b["proposal_id"], first_b["changeset_id"]))
        self.assertFalse(replay_b["created"])


    def test_get_changeset_reuses_one_sync_probe_for_summary_and_top_level(self):
        from wxbot_studio.curator import reorg_index
        saved = store.save_draft(self.conn, self.scope, self._plan(resolved=True), actor_id="drafter")
        calls = []
        def fake_describe(row, **kwargs):
            calls.append(kwargs)
            status = "synced" if len(calls) == 1 else "stale"
            return {"status": status, "stored_status": status, "label": status, "attempts": 1,
                    "retryable": status != "synced", "in_sync": status == "synced", "error": None}
        with patch.object(reorg_index, "describe_sync", side_effect=fake_describe):
            loaded = store.get_changeset(self.conn, self.scope, saved["draft_id"])
        self.assertEqual(len(calls), 1, "get_changeset 的 summary 与顶层 sync 必须使用同一份索引核对结果")
        self.assertIs(loaded["sync"], loaded["summary"]["sync"])
        self.assertEqual((loaded["sync_status"], loaded["summary"]["sync_status"]), ("synced", "synced"))


if __name__ == "__main__":
    unittest.main()
