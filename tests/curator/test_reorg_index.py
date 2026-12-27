"""W3 索引联动：归档/撤销后 FTS chunks 不复活旧对象，恢复对象按当前版本重建。"""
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
from wxbot_studio.curator import reorg_index
from wxbot_studio.ontology import proposals, repo, reorganization as rz
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_reorg, schema_world

TS = "2026-12-20T00:00:00Z"


class ReorgIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w3-reorg-index-")
        self.world = db.connect(self.tmp / "world.db")
        schema_world.init(self.world)
        self.gid = schema_world.ensure_global_scope(self.world)
        enable_reorg_proposal_actions(self.world)
        schema_reorg.install_schema(self.world)
        self.index = db.connect(self.tmp / "index.db")
        schema_index.init(self.index)
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acc',?)", (TS,))
        self.acct = self.world.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)", (self.acct, "acc", "wxid_a", "账号", TS, TS))
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room',?)", (TS,))
        self.group = self.world.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.world.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)", (self.group, "room", "合成群", TS, TS))
        self.world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.allowed = [self.gid, self.acct, self.group]
        self.world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('im1',?,'wxid_s','合成甲','text','发布交接清单原文',1766100000000,?)", (self.group, TS))

    def tearDown(self):
        self.index.close(); self.world.close()

    def _entity(self, name, summary):
        cur = self.world.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.group, TS, TS))
        oid = int(cur.lastrowid)
        self.world.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", "研发", summary))
        return oid

    def _write_all(self):
        for item in indexer.list_objects(self.world):
            header, body = indexer.compose_object_text(item["object_type"], item)
            indexer.write_object_chunks(self.index, object_id=item["object_id"], scope_id=item["scope_id"],
                                        header=header, body=body, source_version=item["source_version"])

    def _chunks(self, oid):
        return [tuple(r) for r in self.index.execute("SELECT chunk_id,source_version,body FROM chunks WHERE parent_type='object' AND parent_id=? ORDER BY chunk_id", (str(oid),))]

    def _plan(self, ops):
        return {"schema_version": 1, "account_scope_id": self.acct, "group_scope_id": self.group,
                "title": "索引联动", "rationale": "合成验收", "operations": ops}

    def _apply(self, plan):
        sub = rz.submit(self.world, self.scope, plan, actor_id="tester")
        res = rz.approve_proposal(self.world, proposals.get(self.world, sub["proposal_id"]),
                                  allowed_scope_ids=self.allowed, actor_type="admin", actor_id="reviewer")
        self.assertEqual(res.outcome, "success", res)
        return sub, res

    def test_merge_and_compensation_purge_archived_chunks_and_restore_current_version(self):
        keep = self._entity("保留词", "保留对象摘要正文")
        absorb = self._entity("旧对象独有词", "旧对象独有摘要，归档后索引不得复活")
        self._write_all()
        old_absorb_chunks = self._chunks(absorb); old_keep_chunks = self._chunks(keep)
        self.assertTrue(old_absorb_chunks); self.assertTrue(old_keep_chunks)
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                   {"field": "summary", "strategy": "retain"}],
        }])
        sub, res = self._apply(plan)
        synced = reorg_index.sync_changeset(self.world, self.index, sub["changeset_id"])
        self.assertIn(absorb, synced["purged"]); self.assertIn(keep, synced["indexed"])
        self.assertEqual(self._chunks(absorb), [], "归档对象的旧 chunks 必须清空")
        new_keep = self._chunks(keep)
        self.assertTrue(new_keep); self.assertTrue(all(v == 2 for _, v, _ in new_keep))
        self.assertFalse(any("旧对象独有词" in body or "旧对象独有摘要" in body for _, _, body in new_keep))
        old_ids = {c[0] for c in old_absorb_chunks}
        self.assertFalse(self.index.execute("SELECT 1 FROM chunks WHERE chunk_id IN (" + ",".join("?" for _ in old_ids) + ")", list(old_ids)).fetchone())
        self.assertEqual(self.index.execute("SELECT COUNT(*) FROM fts_chunks f JOIN chunks c ON c.chunk_id=f.rowid WHERE c.parent_id=?", (str(absorb),)).fetchone()[0], 0)
        self.assertNotIn(absorb, [int(x["object_id"]) for x in indexer.list_objects(self.world)])
        # 补偿撤销：吸收对象恢复 active v3，索引按当前版本重建；不在旧 chunk 上复活。
        comp = rz.compensation_plan(self.world, self.scope, sub["changeset_id"])
        rev_sub, rev_res = self._apply(comp)
        self.assertEqual(self._chunks(absorb), [], "撤销批准本身不写索引；同步前不伪造")
        synced2 = reorg_index.sync_changeset(self.world, self.index, rev_res.detail["changeset_id"])
        self.assertIn(absorb, synced2["indexed"]); self.assertIn(keep, synced2["indexed"])
        restored_chunks = self._chunks(absorb)
        self.assertTrue(restored_chunks); self.assertTrue(all(v == 3 for _, v, _ in restored_chunks))
        self.assertTrue(any("旧对象独有摘要" in body for _, _, body in restored_chunks))
        self.assertTrue(all(v == 3 for _, v, _ in self._chunks(keep)))

    def test_split_then_undo_removes_created_object_chunks_and_restores_source(self):
        src = self._entity("拆分源", "原始正文与排班混合")
        self._write_all()
        old_src = self._chunks(src); self.assertTrue(old_src)
        plan = self._plan([{
            "op_id": "s1", "type": "split", "source": {"object_id": src, "expected_version": 1},
            "source_action": "archive", "primary_part": "part-z", "redirect_source": True,
            "parts": [{
                "temp_id": "part-z", "object_type": "entity",
                "fields": {"canonical_name": "拆出新条目", "entity_type": "procedure", "domain": "研发", "summary": "新条目独有正文"},
                "source_refs": [{"msg_uid": "im1", "source_role": "evidence", "range": [0, 6], "attach": True}],
            }],
        }])
        sub, res = self._apply(plan)
        part = res.detail["created"][0]["object_id"]
        reorg_index.sync_changeset(self.world, self.index, sub["changeset_id"])
        self.assertEqual(self._chunks(src), [])
        part_chunks = self._chunks(part)
        self.assertTrue(part_chunks); self.assertTrue(all(v == 1 for _, v, _ in part_chunks))
        self.assertTrue(any("新条目独有正文" in body for _, _, body in part_chunks))
        comp = rz.compensation_plan(self.world, self.scope, sub["changeset_id"])
        rev_sub, rev_res = self._apply(comp)
        reorg_index.sync_changeset(self.world, self.index, rev_res.detail["changeset_id"])
        self.assertEqual(self._chunks(part), [], "撤销新建对象后旧索引 chunks 必须清除")
        src_chunks = self._chunks(src)
        self.assertTrue(src_chunks); self.assertTrue(all(v == 3 for _, v, _ in src_chunks), src_chunks)
        self.assertTrue(self.index.execute("SELECT COUNT(*) FROM fts_chunks f JOIN chunks c ON c.chunk_id=f.rowid WHERE c.parent_id=?", (str(part),)).fetchone()[0] == 0)
        # 全库不再有归档对象的 chunks。
        archived = {str(r[0]) for r in self.world.execute("SELECT id FROM objects WHERE status='archived'")}
        indexed_parents = {str(r[0]) for r in self.index.execute("SELECT DISTINCT parent_id FROM chunks WHERE parent_type='object'")}
        self.assertEqual(archived & indexed_parents, set())
        self.assertIn(src, [int(x["object_id"]) for x in indexer.list_objects(self.world)])

    def test_sync_state_lives_in_worklog_and_stale_attempt_cannot_overwrite_newer_lease(self):
        keep = self._entity("主卡", "旧摘要")
        absorb = self._entity("副卡", "新内容")
        self._write_all()
        plan = self._plan([{"op_id": "m1", "type": "merge",
                            "retain": {"object_id": keep, "expected_version": 1},
                            "absorb": [{"object_id": absorb, "expected_version": 1}],
                            "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                                   {"field": "summary", "strategy": "retain"}]}])
        sub, _res = self._apply(plan)
        cid = int(sub["changeset_id"])
        synced = reorg_index.sync_changeset(self.world, self.index, cid)
        self.assertEqual(synced["sync"]["status"], "synced")
        self.assertEqual(synced["sync"]["attempts"], 1)
        # 权威变更集/补偿依据保持原样，不混入派生索引回执。
        world_result = json.loads(self.world.execute(
            "SELECT result_json FROM reorg_changesets WHERE id=?", (cid,)).fetchone()[0])
        self.assertNotIn("sync", world_result)
        self.assertNotIn("sync_status", world_result)
        from wxbot_studio.storage import worklog
        work_path = worklog.location(self.tmp / "world.db")
        work_row = db.connect(work_path, readonly=True)
        try:
            rows = [dict(x) for x in work_row.execute("SELECT * FROM studio_reorg_sync").fetchall()]
        finally:
            work_row.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["account_scope_id"], rows[0]["group_scope_id"], rows[0]["changeset_id"]),
                         (self.acct, self.group, cid))
        self.assertEqual(rows[0]["status"], "synced")
        # 两个 attempt 竞争：旧 attempt 迟到的完成回执必须被 CAS 拒绝。
        row = reorg_index._load_row(self.world, cid)
        now1 = schema_world.utc_now_iso()
        claimed1, first = reorg_index._claim_sync(row, str(self.tmp / "world.db"), now1, "synced")
        self.assertTrue(claimed1)
        self.assertEqual(first["attempts"], 2)
        with patch.object(reorg_index, "SYNC_LOCK_SECONDS", -1):
            claimed2, second = reorg_index._claim_sync(row, str(self.tmp / "world.db"), schema_world.utc_now_iso(), "syncing")
        self.assertTrue(claimed2)
        self.assertEqual(second["attempts"], 3)
        stale_finish = dict(first, status="synced", finished_at=now1, updated_at=now1,
                            result={"ok": True, "stale_attempt": True})
        self.assertFalse(reorg_index._save_state(str(self.tmp / "world.db"), row, stale_finish),
                         "过期 lease 的完成不得覆盖新 attempt")
        check = db.connect(work_path, readonly=True)
        try:
            state = dict(check.execute("SELECT status,attempts,result_json FROM studio_reorg_sync").fetchone())
        finally:
            check.close()
        self.assertEqual((state["status"], state["attempts"]), ("syncing", 3))
        self.assertNotIn("stale_attempt", state["result_json"])
        fresh_finish = dict(second, status="synced", finished_at=schema_world.utc_now_iso(),
                            updated_at=schema_world.utc_now_iso(), result={"ok": True, "fresh_attempt": True})
        self.assertTrue(reorg_index._save_state(str(self.tmp / "world.db"), row, fresh_finish))
        check = db.connect(work_path, readonly=True)
        try:
            state = dict(check.execute("SELECT status,attempts,result_json FROM studio_reorg_sync").fetchone())
        finally:
            check.close()
        self.assertEqual((state["status"], state["attempts"]), ("synced", 3))
        self.assertIn("fresh_attempt", state["result_json"])
        self.assertEqual(json.loads(self.world.execute(
            "SELECT result_json FROM reorg_changesets WHERE id=?", (cid,)).fetchone()[0]), world_result)

    def test_cached_success_requires_the_passed_index_and_rebuilds_a_different_index_file(self):
        keep = self._entity("缓存主卡", "旧摘要")
        absorb = self._entity("缓存副卡", "新内容")
        self._write_all()
        plan = self._plan([{"op_id": "m1", "type": "merge",
                            "retain": {"object_id": keep, "expected_version": 1},
                            "absorb": [{"object_id": absorb, "expected_version": 1}],
                            "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                                   {"field": "summary", "strategy": "retain"}]}])
        sub, _res = self._apply(plan)
        cid = int(sub["changeset_id"])
        first = reorg_index.sync_changeset(self.world, self.index, cid)
        self.assertEqual((first["sync"]["status"], first["sync"]["attempts"]), ("synced", 1))
        other_path = self.tmp / "other-index.db"
        other = db.connect(other_path)
        schema_index.init(other)
        try:
            stale_view = reorg_index.sync_status(self.world, other, cid)
            self.assertEqual(stale_view["sync_status"], "stale", stale_view)
            self.assertIs(stale_view["sync"]["in_sync"], False, stale_view)
            real_read = reorg_index._read_work_state
            calls = {"n": 0}
            def first_read_stale(row, world_path, *, work=None):
                if work is not None:
                    return real_read(row, world_path, work=work)
                calls["n"] += 1
                if calls["n"] == 1:
                    return reorg_index._empty_state(), True
                return real_read(row, world_path)
            with patch.object(reorg_index, "_read_work_state", side_effect=first_read_stale):
                result = reorg_index.sync_changeset(self.world, other, cid)
            self.assertEqual(calls["n"], 1, calls)
            self.assertFalse(result.get("already_synced", False),
                             "另一索引文件的 synced 回执不得当作传入索引已同步")
            self.assertEqual(result["sync"]["status"], "synced", result)
            self.assertEqual(result["sync"]["attempts"], 2, result)
            self.assertTrue(reorg_index.index_matches_changeset(self.world, other, cid))
            self.assertEqual(other.execute(
                "SELECT COUNT(*) FROM chunks WHERE parent_type='object' AND parent_id=?", (str(absorb),)).fetchone()[0], 0)
            self.assertTrue(all(int(r[0]) == 2 for r in other.execute(
                "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(keep),)).fetchall()))
            self.assertTrue(reorg_index.index_matches_changeset(self.world, self.index, cid),
                            "原索引仍保持同步")
            from wxbot_studio.storage import worklog
            with worklog.open_work(str(self.tmp / "world.db"), write=False) as work:
                saved = dict(work.execute(
                    "SELECT status,attempts,result_json FROM studio_reorg_sync WHERE changeset_id=?", (cid,)).fetchone())
            self.assertEqual((saved["status"], saved["attempts"]), ("synced", 2), saved)
            # 同一已同步且实核一致的索引再次调用才是幂等命中，且不再增加尝试或改写世界库。
            world_changes = self.world.total_changes
            again = reorg_index.sync_changeset(self.world, other, cid)
            self.assertTrue(again.get("already_synced"), again)
            self.assertEqual(again["sync"]["attempts"], 2, again)
            self.assertEqual(self.world.total_changes, world_changes)
            self.assertTrue(reorg_index.sync_changeset(self.world, self.index, cid).get("already_synced"))
            world_result = json.loads(self.world.execute(
                "SELECT result_json FROM reorg_changesets WHERE id=?", (cid,)).fetchone()[0])
            self.assertNotIn("sync", world_result)
            self.assertIsNone(self.world.execute(
                "SELECT name FROM sqlite_master WHERE name='studio_reorg_sync'").fetchone())
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
