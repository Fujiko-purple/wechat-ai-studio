"""R4 回归：从真实 inbox 人工批准，到自动索引、普通检索、失败重试、补偿撤销与工作区同题试查。

全部使用临时合成 world/index；不调用真实配置、真实库或外部模型。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.ontology import repo
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import indexer
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage import db, schema_index, schema_world, worklog

TS = "2026-12-20T00:00:00Z"
PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)
MARKER = "蓝鲸暗号"


class ReorgFlowAdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r4-reorg-flow-")
        self.world_path = self.tmp / "world.db"
        self.index_path = self.tmp / "index.db"
        self.world = db.connect(self.world_path)
        schema_world.init(self.world)
        self.gid = schema_world.ensure_global_scope(self.world)
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acc',?)", (TS,))
        self.acct = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?)",
            (self.acct, "acc", "wxid_a", "合成账号", TS, TS),
        )
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room',?)", (TS,))
        self.group = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (self.group, "room", "合成群", TS, TS),
        )
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
            "VALUES(?,?,'active',1,?)",
            (self.acct, self.group, TS),
        )
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.keep = self._entity("主条目", "基础流程说明")
        self.absorb = self._entity("副条目", "专属" + MARKER + "只在吸收条目出现")
        self.index = db.connect(self.index_path)
        schema_index.init(self.index)
        self._write_all()
        raw = {
            "app": {"name": "r4-test", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.world_path), "index_db": str(self.index_path)},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
        }
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        page = self.client.get("/reorganize")
        self.assertEqual(page.status_code, 200)
        self.csrf = self.client.cookies.get(CSRF_COOKIE)
        self.assertTrue(self.csrf)

    def tearDown(self):
        self.client.close()
        self.index.close()
        self.world.close()

    # ── synthetic fixture ────────────────────────────────────────────────
    def _entity(self, name, summary):
        oid = repo.create_object(
            self.world, "entity", self.group,
            {"canonical_name": name, "entity_type": "procedure", "domain": "研发", "summary": summary},
        )
        return int(oid)

    def _write_all(self):
        for item in indexer.list_objects(self.world):
            header, body = indexer.compose_object_text(item["object_type"], item)
            indexer.write_object_chunks(
                self.index, object_id=item["object_id"], scope_id=item["scope_id"],
                header=header, body=body, source_version=item["source_version"],
            )

    def _plan(self, *, rationale="合成 R4 闭环验证"):
        return {
            "schema_version": 1, "account_scope_id": self.acct, "group_scope_id": self.group,
            "title": "R4 合并闭环", "rationale": rationale,
            "operations": [{
                "op_id": "m1", "type": "merge",
                "retain": {"object_id": self.keep, "expected_version": 1},
                "absorb": [{"object_id": self.absorb, "expected_version": 1}],
                "field_resolutions": [
                    {"field": "canonical_name", "strategy": "retain"},
                    {"field": "summary", "strategy": "append", "separator": "\n"},
                ],
            }],
        }

    def _post(self, path, body=None, *, accept=True):
        headers = {"Origin": BASE, CSRF_HEADER: self.csrf}
        if accept:
            headers["Accept"] = "application/json"
        if body is None:
            return self.client.post(path, headers=headers, follow_redirects=False)
        return self.client.post(path, headers=headers, json=body, follow_redirects=False)

    def _api(self, action, **body):
        payload = {"account": self.acct, "room": self.group, **body}
        return self._post("/api/reorg/" + action, payload)

    def _inbox_detail_text(self, proposal_id, query):
        response = self.client.get("/inbox/" + str(proposal_id) + query)
        self.assertEqual(response.status_code, 200, response.text)
        return response.text

    def _submit_merge(self):
        saved = self._api("save", plan=self._plan())
        self.assertEqual(saved.status_code, 200, saved.text)
        draft = saved.json()
        submitted = self._api(
            "submit_draft", draft_id=draft["draft_id"], expected_revision=draft["revision"]
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        return submitted.json()

    def _chunks(self, oid):
        return [tuple(r) for r in self.index.execute(
            "SELECT source_version, body FROM chunks WHERE parent_type='object' AND parent_id=? ORDER BY chunk_id",
            (str(oid),),
        )]

    def _recall_ids(self, question):
        plan = SearchPlan(intent="local", standalone_query=question)
        result = run_recall(
            RecallRequest(plan, self.scope, self.group), world=self.world, index=self.index,
        )
        self.assertFalse(result.notes.get("channel_error"), result.notes)
        self.assertFalse(result.notes.get("source_check_error"), result.notes)
        ids = set()
        for candidate in result.candidates:
            if candidate.object_id and str(candidate.object_id).isdigit():
                ids.add(int(candidate.object_id))
            provenance = candidate.provenance or {}
            if provenance.get("parent_type") == "object" and str(provenance.get("parent_id", "")).isdigit():
                ids.add(int(provenance["parent_id"]))
        return ids

    def _work_path(self):
        return worklog.location(self.world_path)

    def _add_binding(self, key):
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", ("acct_" + key, TS))
        acct = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?)", (acct, key, "wxid_" + key, "合成账号" + key, TS, TS),
        )
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", ("room_" + key, TS))
        group = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (group, "room_" + key, "合成群" + key, TS, TS),
        )
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
            "VALUES(?,?,'active',1,?)", (acct, group, TS),
        )
        return acct, group

    def _extra_client(self, *, index_path, port):
        base = "http://127.0.0.1:" + str(port)
        raw = {
            "app": {"name": "r4-test-extra", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.world_path), "index_db": str(index_path)},
            "admin": {"host": "127.0.0.1", "port": port, "access_token": "", "allowed_origins": [base]},
        }
        cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        client = TestClient(create_app(cfg, policy=AdminSecurityPolicy.from_config(cfg)), base_url=base)
        page = client.get("/reorganize")
        self.assertEqual(page.status_code, 200)
        return client, client.cookies.get(CSRF_COOKIE), cfg, base

    def _work_rows(self):
        path = self._work_path()
        if not path.is_file():
            return []
        conn = db.connect(path, readonly=True)
        try:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_reorg_sync'").fetchone()
            if not exists:
                return []
            return [dict(r) for r in conn.execute("SELECT * FROM studio_reorg_sync ORDER BY changeset_id").fetchall()]
        finally:
            conn.close()

    def _sync_views(self, csid):
        status = self._api("sync_status", changeset_id=csid)
        self.assertEqual(status.status_code, 200, status.text)
        got = self._api("get", changeset_id=csid)
        self.assertEqual(got.status_code, 200, got.text)
        listed = self._api("list")
        self.assertEqual(listed.status_code, 200, listed.text)
        items = [x for x in listed.json()["items"] if int(x["changeset_id"]) == int(csid)]
        self.assertEqual(len(items), 1, listed.text)
        return status.json(), got.json(), items[0]

    def _assert_not_synced_everywhere(self, csid, *, codes=None, require_out_of_sync=True):
        st, got, item = self._sync_views(csid)
        self.assertNotEqual(st["sync_status"], "synced", st)
        self.assertNotEqual(got["sync_status"], "synced", got)
        self.assertNotEqual(got["sync"]["status"], "synced", got)
        self.assertNotEqual(got["summary"]["sync_status"], "synced", got)
        self.assertNotEqual(item["sync_status"], "synced", item)
        self.assertNotEqual(item["sync"]["status"], "synced", item)
        for view in (st, got, got["summary"], item):
            self.assertTrue(view["sync"]["retryable"], view)
            if require_out_of_sync:
                self.assertIsNot(view["sync"]["in_sync"], True, view)
        if codes is not None:
            for view in (st, got, got["summary"], item):
                self.assertIn((view["sync"].get("error") or {}).get("code"), codes, view)
        return st, got, item

    # ── R4：真正审批 → 自动同步 → 普通检索 → 补偿审批 → 不再复活 ──────
    def test_inbox_approval_syncs_then_compensation_approval_restores_without_resurrecting_archived_chunks(self):
        # 同步前普通检索仍命中吸收对象；已入队 outbox 是真实 repo 写入的。
        self.assertIn(self.absorb, self._recall_ids(MARKER))
        self.assertNotIn(self.keep, self._recall_ids(MARKER))
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        csid = int(submitted["changeset_id"])
        # 待审尚未应用，也尚未同步。
        pending_status = self._api("sync_status", changeset_id=csid)
        self.assertEqual(pending_status.status_code, 200, pending_status.text)
        self.assertEqual(pending_status.json()["sync_status"], "not_applicable", pending_status.text)

        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "人工核对后批准"})
        self.assertEqual(approved.status_code, 200, approved.text)
        data = approved.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["outcome"], "success", data)
        self.assertEqual(data.get("changeset_id"), csid, data)
        self.assertEqual((data.get("sync") or {}).get("status"), "synced", data)
        self.assertEqual(data.get("sync_status"), "synced", data)
        world_result = json.loads(self.world.execute(
            "SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0])
        self.assertNotIn("sync", world_result, "同步状态必须独立落工作库，不能回写 world.result_json")
        self.assertNotIn("sync_status", world_result)

        # 真实审批事务提交了 outbox；同步由审批入口自动完成，测试未调用 sync_changeset。
        events = self.world.execute(
            "SELECT aggregate_id,event_type FROM outbox_events WHERE aggregate_type='object' "
            "AND aggregate_id IN (?,?) ORDER BY seq", (str(self.keep), str(self.absorb)),
        ).fetchall()
        event_set = {(str(r[0]), str(r[1])) for r in events}
        self.assertIn((str(self.keep), "upsert"), event_set)
        self.assertIn((str(self.absorb), "archive"), event_set)

        # 普通检索直接读到合并后的主条目；归档吸收条目及旧 chunks/FTS 不复活。
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])
        self.assertTrue(all(version == 2 for version, _body in self._chunks(self.keep)), self._chunks(self.keep))
        self.assertEqual(self.index.execute(
            "SELECT COUNT(*) FROM fts_chunks f JOIN chunks c ON c.chunk_id=f.rowid WHERE c.parent_id=?",
            (str(self.absorb),),
        ).fetchone()[0], 0)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
        status_after = self._api("sync_status", changeset_id=csid)
        self.assertEqual(status_after.status_code, 200, status_after.text)
        st = status_after.json()
        self.assertEqual(st["sync_status"], "synced", st)
        self.assertIs(st["sync"]["in_sync"], True, st)
        self.assertFalse(st["retryable"], st)
        got = self._api("get", changeset_id=csid)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["sync"]["status"], "synced", got.text)

        # 工作区生成补偿提案；只有真实 inbox 再次批准才恢复。
        comp = self._api("compensate", changeset_id=csid, rationale="人工核对后撤销")
        self.assertEqual(comp.status_code, 200, comp.text)
        comp_data = comp.json()
        rev_pid = int(comp_data["proposal_id"])
        rev_csid = int(comp_data["changeset_id"])
        self.assertNotEqual(rev_pid, pid)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
        reverted = self._post("/inbox/" + str(rev_pid) + "/approve", {"note": "批准补偿"})
        self.assertEqual(reverted.status_code, 200, reverted.text)
        rev = reverted.json()
        self.assertTrue(rev["ok"], rev)
        self.assertEqual(rev["outcome"], "success", rev)
        self.assertEqual((rev.get("sync") or {}).get("status"), "synced", rev)
        self.assertEqual(self._recall_ids(MARKER), {self.absorb})
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "active")
        restored = self._chunks(self.absorb)
        self.assertTrue(restored)
        self.assertTrue(all(version == 3 for version, _body in restored), restored)
        self.assertTrue(all(MARKER not in body for _v, body in self._chunks(self.keep)))
        rev_status = self._api("sync_status", changeset_id=rev_csid).json()
        self.assertEqual(rev_status["sync_status"], "synced", rev_status)
        self.assertIs(rev_status["sync"]["in_sync"], True, rev_status)

    def test_index_failure_is_retryable_from_api_and_retry_is_idempotent_without_reapproval(self):
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        csid = int(submitted["changeset_id"])
        # 故障注入只发生在临时 index：阻止本次重组切片重建，验证不会伪报同步成功。
        self.index.execute(
            "CREATE TRIGGER r4_synthetic_index_failure BEFORE INSERT ON chunks "
            "WHEN NEW.parent_id IN ('%d','%d') BEGIN SELECT RAISE(ABORT, 'synthetic index failure'); END"
            % (self.keep, self.absorb),
        )
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "批准后允许索引失败"})
        self.assertEqual(approved.status_code, 200, approved.text)
        data = approved.json()
        # 世界库批准已经提交，不能因派生索引失败而伪称没落地；但同时必须明确同步失败。
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["outcome"], "success", data)
        self.assertEqual(data["sync"]["status"], "failed", data)
        self.assertEqual(data["sync_status"], "failed", data)
        self.assertTrue(data["sync"]["retryable"], data)
        self.assertEqual((data["sync"].get("error") or {}).get("code"), "index_failed", data)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
        self.assertNotIn(self.keep, self._recall_ids(MARKER), "索引未同步时不能伪称新知识已可检索")
        old_keep = self._chunks(self.keep)
        self.assertTrue(all(version == 1 for version, _body in old_keep), old_keep)
        self.assertTrue(self._chunks(self.absorb), "失败必须回滚本批索引事务，不能留下半同步")

        st = self._api("sync_status", changeset_id=csid)
        self.assertEqual(st.status_code, 200, st.text)
        state = st.json()
        self.assertEqual(state["sync_status"], "failed", state)
        self.assertEqual(state["sync"]["attempts"], 1, state)
        self.assertTrue(state["retryable"], state)
        self.assertIs(state["sync"]["in_sync"], False, state)
        got = self._api("get", changeset_id=csid).json()
        self.assertEqual(got["sync"]["status"], "failed", got)

        # 修复派生索引故障后显式重试；世界库不重复审批、不重复审计/outbox。
        before_result_json = self.world.execute("SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0]
        self.assertNotIn("sync", json.loads(before_result_json))
        before_counts = {t: int(self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0])
                         for t in ("objects", "audit_logs", "outbox_events", "proposals", "reorg_changesets")}
        self.assertGreaterEqual(before_counts["audit_logs"], 1, "批准本身已写审计")
        self.index.execute("DROP TRIGGER r4_synthetic_index_failure")
        retried = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(retried.status_code, 200, retried.text)
        rt = retried.json()
        self.assertTrue(rt["ok"], rt)
        self.assertEqual(rt["sync"]["status"], "synced", rt)
        self.assertEqual(rt["sync_status"], "synced", rt)
        self.assertEqual(rt["sync"]["attempts"], 2, rt)
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])
        self.assertTrue(all(version == 2 for version, _body in self._chunks(self.keep)))
        after_counts = {t: int(self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0])
                        for t in before_counts}
        self.assertEqual(after_counts, before_counts, "重试只补派生索引，不再写权威业务/审计/outbox/变更集")
        self.assertEqual(self.world.execute("SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0],
                         before_result_json, "索引回执不得改写权威变更集/补偿审计快照")

        again = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(again.status_code, 200, again.text)
        ag = again.json()
        self.assertTrue(ag.get("already_synced"), ag)
        self.assertEqual(ag["sync"]["status"], "synced", ag)
        self.assertEqual(ag["sync"]["attempts"], 2, "已经同步的幂等重试不新增尝试")
        self.assertEqual({t: int(self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]) for t in before_counts},
                         before_counts)

    def test_batch_inbox_approval_also_triggers_index_sync(self):
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        batch = self._post("/inbox/approve", {"proposal_ids": [pid], "note": "批量人工批准"})
        self.assertEqual(batch.status_code, 200, batch.text)
        data = batch.json()
        self.assertEqual(data["counts"], {"success": 1, "conflict": 0, "failed": 0}, data)
        item = data["items"][0]
        self.assertEqual(item["outcome"], "success", item)
        self.assertEqual((item.get("sync") or {}).get("status"), "synced", item)
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])

    # ── R4：工作区实际隔离同题对照及有收益/无收益/未评分/失败 ─────────
    def test_workspace_trial_runs_actual_isolated_before_after_and_reports_all_states(self):
        plan = self._plan()
        snapshot = {
            "objects": self.world.execute("SELECT COUNT(*) FROM objects").fetchone()[0],
            "proposals": self.world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0],
            "audit": self.world.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
            "chunks": self.index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
            "world_changes": self.world.total_changes,
            "index_changes": self.index.total_changes,
        }

        benefited = self._api("trial", plan=plan, questions=[MARKER])
        self.assertEqual(benefited.status_code, 200, benefited.text)
        result = benefited.json()
        self.assertEqual(result["status"], "benefited", result)
        self.assertTrue(result["executed"], result)
        self.assertIs(result["passed"], True, result)
        self.assertEqual(result["summary"]["improved"], 1, result)
        self.assertEqual(result["target_object_ids"], [self.keep], result)
        case = result["cases"][0]
        self.assertEqual(case["question"], MARKER)
        self.assertEqual(case["target_before"], [], case)
        self.assertEqual(case["target_after"], [self.keep], case)
        self.assertIn(self.absorb, case["before_object_ids"], case)
        self.assertIn(self.keep, case["after_object_ids"], case)

        no_benefit = self._api("trial", plan=plan, questions=["火星飞船"])
        self.assertEqual(no_benefit.status_code, 200, no_benefit.text)
        nb = no_benefit.json()
        self.assertEqual(nb["status"], "no_benefit", nb)
        self.assertTrue(nb["executed"], nb)
        self.assertIs(nb["passed"], False, nb)
        self.assertEqual(nb["summary"]["improved"], 0, nb)
        self.assertEqual(nb["summary"]["unchanged"], 1, nb)

        unscored = self._api("trial", plan=plan)
        self.assertEqual(unscored.status_code, 200, unscored.text)
        us = unscored.json()
        self.assertEqual(us["status"], "not_scored", us)
        self.assertFalse(us["executed"], us)
        self.assertIsNone(us["passed"], us)
        self.assertEqual(us["summary"]["scored"], 0, us)

        # 工作区 preview 的 trial 回调确实接到同一隔离对照，而非只存在可注入函数。
        preview = self._api("preview", plan=plan, questions=[MARKER])
        self.assertEqual(preview.status_code, 200, preview.text)
        pv = preview.json()
        self.assertTrue(pv["ready"], pv)
        self.assertEqual(pv["trial"]["status"], "benefited", pv["trial"])
        self.assertEqual(pv["draft"]["trial_status"], "benefited", pv["draft"])

        # 只读隔离：试查不改正式世界库/索引/变更集。
        after_snapshot = {
            "objects": self.world.execute("SELECT COUNT(*) FROM objects").fetchone()[0],
            "proposals": self.world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0],
            "audit": self.world.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
            "chunks": self.index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
            "world_changes": self.world.total_changes,
            "index_changes": self.index.total_changes,
        }
        self.assertEqual(after_snapshot, snapshot, "隔离同题对照不能写正式库、正式索引或变更集")
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "active")
        self.assertEqual(repo.get_object(self.world, self.keep)["summary"], "基础流程说明")

        # 索引快照失效时必须失败且不给通过结论，不能把缺索引误算成收益。
        indexer.delete_object_chunks(self.index, object_type="entity", object_id=self.keep)
        failed = self._api("trial", plan=plan, questions=[MARKER])
        self.assertEqual(failed.status_code, 200, failed.text)
        fl = failed.json()
        self.assertEqual(fl["status"], "failed", fl)
        self.assertIsNone(fl["passed"], fl)
        self.assertIn(fl.get("reason_code"), {"trial_index_unavailable", "trial_index_stale", "trial_failed"}, fl)


    def test_workspace_save_and_submit_run_real_trial_hooks_outside_transactions(self):
        plan = self._plan()
        saved = self._api("save", plan=plan, questions=[MARKER])
        self.assertEqual(saved.status_code, 200, saved.text)
        draft = saved.json()
        self.assertEqual(draft["preview"]["trial"]["status"], "benefited", draft)
        self.assertEqual(draft["preview"]["trial"]["summary"]["improved"], 1, draft)
        draft_id = int(draft["draft_id"])
        self.assertEqual(self._work_rows(), [], "隔离试查只能写临时目录，不在正式工作库留同步行")
        loaded = self._api("get", changeset_id=draft_id)
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["preview"]["trial"]["status"], "benefited", loaded.text)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "active")

        submitted = self._api(
            "submit_draft", draft_id=draft_id, expected_revision=draft["revision"], questions=[MARKER],
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        sub = submitted.json()
        self.assertEqual(sub["preview"]["trial"]["status"], "benefited", sub)
        diff = json.loads(self.world.execute(
            "SELECT diff_json FROM proposals WHERE id=?", (sub["proposal_id"],),
        ).fetchone()[0])
        self.assertEqual(diff["trial"]["status"], "benefited", diff)
        pending = self._api("get", changeset_id=sub["changeset_id"]).json()
        self.assertEqual(pending["preview"]["trial"]["status"], "benefited", pending)
        self.assertEqual(pending["sync_status"], "not_applicable", pending)

    def test_trial_explicit_targets_are_limited_scoped_and_must_belong_to_changeset(self):
        plan = self._plan()
        unrelated = self._entity("完全无关条目", "只属于别的主题，不该参与计分")
        other_acct, other_group = self._add_binding("trial-other")
        other_obj = repo.create_object(
            self.world, "entity", other_group,
            {"canonical_name": "别群条目", "entity_type": "procedure", "domain": "研发", "summary": MARKER},
        )
        self._write_all()
        for target in (unrelated, other_obj):
            bad = self._api("trial", plan=plan, questions=[MARKER], target_object_ids=[target])
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertEqual(bad.json()["code"], "invalid_trial_input", bad.text)
        too_many = self._api("trial", plan=plan, questions=[MARKER], target_object_ids=list(range(1, 66)))
        self.assertEqual(too_many.status_code, 400, too_many.text)
        self.assertEqual(too_many.json()["code"], "invalid_trial_input", too_many.text)
        # 归档后的吸收对象不再是变更后的有效目标，也不能人为拿来计“收益”。
        archived_target = self._api("trial", plan=plan, questions=[MARKER], target_object_ids=[self.absorb])
        self.assertEqual(archived_target.status_code, 400, archived_target.text)
        allowed = self._api("trial", plan=plan, questions=[MARKER], target_object_ids=[self.keep])
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["status"], "benefited", allowed.text)
        self.assertEqual(allowed.json()["target_object_ids"], [self.keep])
        self.assertEqual(repo.get_object(self.world, unrelated, allow_archived=True)["status"], "active")
        self.assertEqual(repo.get_object(self.world, other_obj, allow_archived=True)["status"], "active")

    def test_trial_reauthorizes_copied_scope_and_rejects_outer_transaction_without_blocking(self):
        from wxbot_studio.curator import reorg_trial
        plan = self._plan()
        # 外层事务中 SQLite backup 可能等待自身释放；必须立即拒绝而非阻塞。
        with repo.transaction(self.world):
            inside = reorg_trial.run_trial(self.world, self.index, self.scope, plan, questions=[MARKER])
        self.assertEqual(inside["status"], "failed", inside)
        self.assertEqual(inside["reason_code"], "trial_transaction_open", inside)
        self.assertIsNone(inside["passed"], inside)
        self.assertFalse(self.world.in_transaction)
        # 先在仍授权时得到有效预览；随后模拟授权在进入隔离副本前被撤销。
        # 即使调用方仍拿旧 ScopeSet/旧预览，副本应用前也必须重新解析授权并拒绝。
        from wxbot_studio.ontology import reorganization as rz
        previewed = rz.preview(self.world, self.scope, plan)
        self.assertTrue(previewed["ready"], previewed)
        self.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
        with patch.object(reorg_trial.rz, "preview", return_value=previewed):
            revoked = reorg_trial.run_trial(self.world, self.index, self.scope, plan, questions=[MARKER])
        self.assertEqual(revoked["status"], "failed", revoked)
        self.assertEqual(revoked["reason_code"], "trial_scope_denied", revoked)
        self.assertEqual(revoked["summary"]["scored"], 0, revoked)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "active")

    def test_cross_group_sync_status_and_retry_are_denied_and_work_state_is_scope_bound(self):
        other_acct, other_group = self._add_binding("other")
        other_scope = resolve_scope_set(self.gid, other_acct, other_group)
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "本群批准"})
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["sync"]["status"], "synced", approved.text)
        rows = self._work_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["account_scope_id"], rows[0]["group_scope_id"], rows[0]["changeset_id"]),
                         (self.acct, self.group, csid), rows[0])
        self.assertEqual(rows[0]["status"], "synced", rows[0])
        before_world = self.world.total_changes
        for action in ("sync_status", "retry_sync"):
            denied = self._api(action, account=other_acct, room=other_group, changeset_id=csid)
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["code"], "scope_denied", denied.text)
        from wxbot_studio.curator import reorg_index
        with self.assertRaises(reorg_index.ReorgIndexError) as ctx:
            reorg_index.sync_status(self.world, self.index, csid, scope_set=other_scope)
        self.assertEqual(ctx.exception.code, "scope_denied")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(self.world.total_changes, before_world, "被拒绝的跨群请求不得写权威库")
        self.assertEqual(len(self._work_rows()), 1)
        self.assertEqual(self._work_rows()[0]["account_scope_id"], self.acct)

    def test_same_physical_world_and_index_path_is_denied_then_good_config_can_repair(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        bad_client, bad_csrf, _bad_cfg, bad_base = self._extra_client(index_path=self.world_path, port=PORT)
        try:
            headers = {"Origin": bad_base, CSRF_HEADER: bad_csrf, "Accept": "application/json"}
            approved = bad_client.post("/inbox/" + str(pid) + "/approve", headers=headers,
                                       json={"note": "同路径配置必须受保护"})
            self.assertEqual(approved.status_code, 200, approved.text)
            data = approved.json()
            self.assertTrue(data["ok"], data)
            self.assertEqual(data["outcome"], "success", data)
            self.assertEqual(data["sync"]["status"], "failed", data)
            self.assertEqual(data["sync"]["error"]["code"], "index_not_independent", data)
            self.assertTrue(data["sync"]["retryable"], data)
            self.assertIsNone(self.world.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone(),
                "不能把派生索引表写进 world 文件")
            self.assertEqual(self.world.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            world_result = json.loads(self.world.execute(
                "SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0])
            self.assertNotIn("sync", world_result)
            refused = bad_client.post("/api/reorg/retry_sync", headers=headers,
                                      json={"account": self.acct, "room": self.group, "changeset_id": csid})
            self.assertEqual(refused.status_code, 409, refused.text)
            ref = refused.json()
            self.assertEqual(ref["code"], "index_not_independent", ref)
            self.assertEqual(ref["sync_status"], "failed", ref)
            self.assertTrue(ref["retryable"], ref)
        finally:
            bad_client.close()
        self.assertNotIn(self.keep, self._recall_ids(MARKER), "未成功同步前不能伪称新知识已可检索")
        repaired = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(repaired.status_code, 200, repaired.text)
        self.assertEqual(repaired.json()["sync"]["status"], "synced", repaired.text)
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])

    def test_world_committed_but_work_db_unavailable_recovers_pending_then_retries(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        work_path = self._work_path()
        if work_path.is_file():
            work_path.unlink()  # 仅清理本测试临时目录内的派生工作库文件
        self.assertFalse(work_path.exists())
        work_path.mkdir()  # 临时故障：工作库位置不可作为 SQLite 打开
        try:
            approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "工作库失效时批准"})
        finally:
            self.assertEqual(approved.status_code, 200, approved.text)
            data = approved.json()
            self.assertTrue(data["ok"], "权威审批已提交，不能伪报为审批失败")
            self.assertEqual(data["outcome"], "success", data)
            self.assertEqual(data["sync"]["status"], "pending", data)
            self.assertTrue(data["sync"]["retryable"], data)
            self.assertIs(data["sync"]["worklog_available"], False, data)
            self.assertEqual(data["sync_status"], "pending", data)
            self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
            self.assertEqual(repo.get_object(self.world, self.keep)["version"], 2)
            self.assertNotIn(self.keep, self._recall_ids(MARKER))
            self.assertEqual(self._work_rows(), [])
            work_path.rmdir()
        retried = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(retried.status_code, 200, retried.text)
        rt = retried.json()
        self.assertTrue(rt["ok"], rt)
        self.assertEqual(rt["sync"]["status"], "synced", rt)
        self.assertEqual(rt["sync"]["attempts"], 1, rt)
        self.assertTrue(self._work_path().is_file())
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])
        self.assertEqual(self._work_rows()[0]["status"], "synced")

    def test_rebuilt_index_is_stale_then_retry_rebuilds_idempotently_without_world_writes(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "先成功同步"})
        self.assertEqual(approved.json()["sync"]["status"], "synced", approved.text)
        result_before = self.world.execute("SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0]
        counts_before = {t: int(self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0])
                         for t in ("objects", "audit_logs", "outbox_events", "proposals", "reorg_changesets")}
        # 模拟 index 被重建为空库：工作库里的 synced 记录仍是上次成功，不能当当前事实。
        self.index.close()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.index_path) + suffix)
            if path.exists():
                path.unlink()
        self.index = db.connect(self.index_path)
        schema_index.init(self.index)
        status = self._api("sync_status", changeset_id=csid)
        self.assertEqual(status.status_code, 200, status.text)
        st = status.json()
        self.assertEqual(st["sync_status"], "stale", st)
        self.assertTrue(st["retryable"], st)
        self.assertIs(st["sync"]["in_sync"], False, st)
        self.assertEqual(st["sync"]["attempts"], 1, st)
        retried = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(retried.status_code, 200, retried.text)
        rt = retried.json()
        self.assertTrue(rt["ok"], rt)
        self.assertEqual(rt["sync"]["status"], "synced", rt)
        self.assertEqual(rt["sync"]["attempts"], 2, rt)
        self.assertFalse(rt.get("already_synced", False), rt)
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])
        counts_after = {t: int(self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]) for t in counts_before}
        self.assertEqual(counts_after, counts_before, "重建派生索引不得重复写权威对象/审计/outbox")
        self.assertEqual(self.world.execute("SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0],
                         result_before, "索引重建回执不得改写 world.result_json")
        again = self._api("retry_sync", changeset_id=csid).json()
        self.assertTrue(again.get("already_synced"), again)
        self.assertEqual(again["sync"]["attempts"], 2, again)


    # ── R4返修：已同步后索引丢失/损坏/无法打开/同 world 文件不得误报 synced ──
    def test_synced_index_lost_is_reported_not_synced_and_recoverable_by_retry(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "先成功同步"})
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["sync"]["status"], "synced", approved.text)
        world_version = self.world.execute("PRAGMA data_version").fetchone()[0]
        # 模拟派生索引文件被删除：不能继续把工作库里的旧 synced 回执当当前事实。
        self.index.close()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.index_path) + suffix)
            if path.exists():
                path.unlink()
        self.assertFalse(self.index_path.exists())
        st, got, item = self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
        self.assertEqual(st["sync_status"], "stale", st)
        self.assertIs(st["sync"]["in_sync"], False, st)
        self.assertEqual(item["id"], csid, item)
        # 索引缺失时重试必须如实失败并保持可再重试，不能伪报成功。
        failed_retry = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(failed_retry.status_code, 503, failed_retry.text)
        fr = failed_retry.json()
        self.assertFalse(fr["ok"], fr)
        self.assertEqual(fr["code"], "index_unavailable", fr)
        self.assertEqual(fr["sync_status"], "failed", fr)
        self.assertTrue(fr["retryable"], fr)
        self.assertEqual(fr["sync"]["attempts"], 2, fr)
        self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
        # 工作库失败回执只落私有工作库，不反写 world。
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], world_version)
        self.assertIsNone(self.world.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('chunks','index_meta','studio_reorg_sync')").fetchone())
        world_result = json.loads(self.world.execute(
            "SELECT result_json FROM reorg_changesets WHERE id=?", (csid,)).fetchone()[0])
        self.assertNotIn("sync", world_result)
        self.assertEqual(self._work_rows()[0]["status"], "failed")
        self.assertEqual(self._work_rows()[0]["attempts"], 2)
        # 恢复：按既有入口重建派生索引后，显式重试补齐本变更集并恢复普通检索。
        self.index = db.connect(self.index_path)
        schema_index.init(self.index)
        repaired = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(repaired.status_code, 200, repaired.text)
        rp = repaired.json()
        self.assertTrue(rp["ok"], rp)
        self.assertEqual(rp["sync"]["status"], "synced", rp)
        self.assertEqual(rp["sync"]["attempts"], 3, rp)
        self.assertFalse(rp.get("already_synced", False), rp)
        self._assert_recall_after_merge()
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], world_version,
                         "索引重建与重试不得改写权威库")
        st2, got2, item2 = self._sync_views(csid)
        self.assertEqual((st2["sync_status"], got2["sync_status"], got2["sync"]["status"], item2["sync_status"]),
                         ("synced", "synced", "synced", "synced"), (st2, got2, item2))

    def _assert_recall_after_merge(self):
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        self.assertEqual(self._chunks(self.absorb), [])
        self.assertTrue(all(version == 2 for version, _body in self._chunks(self.keep)))

    def test_synced_index_corrupted_then_unopenable_is_not_reported_synced_and_recovers(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "先成功同步"})
        self.assertEqual(approved.json()["sync"]["status"], "synced", approved.text)
        self.index.close()
        for suffix in ("-wal", "-shm"):
            path = Path(str(self.index_path) + suffix)
            if path.exists():
                path.unlink()
        self.index_path.write_bytes(("this is not a sqlite database " * 4096).encode("ascii"))
        st, got, item = self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
        self.assertEqual(st["sync_status"], "stale", st)
        self.assertIs(st["sync"]["in_sync"], False, st)
        failed_retry = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(failed_retry.status_code, 503, failed_retry.text)
        fr = failed_retry.json()
        self.assertFalse(fr["ok"], fr)
        self.assertEqual(fr["code"], "index_unavailable", fr)
        self.assertEqual(fr["sync_status"], "failed", fr)
        self.assertTrue(fr["retryable"], fr)
        self.assertEqual(fr["sync"]["attempts"], 2, fr)
        self.assertIs(fr["sync"]["in_sync"], False, fr)
        self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
        # 索引位置变成不可打开的目录（非普通文件）。
        self.index_path.unlink()
        self.index_path.mkdir()
        try:
            st2, got2, item2 = self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
            self.assertEqual(st2["sync_status"], "failed", st2)
            blocked = self._api("retry_sync", changeset_id=csid)
            self.assertEqual(blocked.status_code, 503, blocked.text)
            br = blocked.json()
            self.assertEqual((br["code"], br["sync_status"]), ("index_unavailable", "failed"), br)
            self.assertTrue(br["retryable"], br)
            self.assertEqual(br["sync"]["attempts"], 3, br)
            self._assert_not_synced_everywhere(csid, codes={"index_unavailable"})
        finally:
            self.index_path.rmdir()
        self.index = db.connect(self.index_path)
        schema_index.init(self.index)
        repaired = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(repaired.status_code, 200, repaired.text)
        rp = repaired.json()
        self.assertEqual((rp["sync"]["status"], rp["sync"]["attempts"]), ("synced", 4), rp)
        self._assert_recall_after_merge()
        self.assertEqual(self._api("sync_status", changeset_id=csid).json()["sync_status"], "synced")

    def test_synced_index_switched_to_world_file_is_not_synced_and_good_config_retry_repairs(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "先成功同步"})
        self.assertEqual(approved.json()["sync"]["status"], "synced", approved.text)
        world_version = self.world.execute("PRAGMA data_version").fetchone()[0]
        # 仅把配置的索引路径切到 world 文件；仍是同一工作库和同一已同步回执。
        bad_client, bad_csrf, _bad_cfg, bad_base = self._extra_client(index_path=self.world_path, port=PORT)
        try:
            headers = {"Origin": bad_base, CSRF_HEADER: bad_csrf, "Accept": "application/json"}
            def post(action, **body):
                return bad_client.post("/api/reorg/" + action, headers=headers,
                                        json={"account": self.acct, "room": self.group, **body})
            status = post("sync_status", changeset_id=csid)
            self.assertEqual(status.status_code, 200, status.text)
            st = status.json()
            self.assertEqual(st["sync_status"], "stale", st)
            self.assertEqual((st["sync"].get("error") or {}).get("code"), "index_not_independent", st)
            self.assertIs(st["sync"]["in_sync"], False, st)
            self.assertTrue(st["retryable"], st)
            got = post("get", changeset_id=csid)
            self.assertEqual(got.status_code, 200, got.text)
            gj = got.json()
            self.assertEqual(gj["sync_status"], "stale", gj)
            self.assertEqual(gj["summary"]["sync_status"], "stale", gj)
            self.assertEqual((gj["sync"].get("error") or {}).get("code"), "index_not_independent", gj)
            self.assertTrue(gj["sync"]["retryable"], gj)
            listed = post("list")
            self.assertEqual(listed.status_code, 200, listed.text)
            item = [x for x in listed.json()["items"] if int(x["changeset_id"]) == csid][0]
            self.assertEqual(item["sync_status"], "stale", item)
            self.assertEqual((item["sync"].get("error") or {}).get("code"), "index_not_independent", item)
            self.assertTrue(item["sync"]["retryable"], item)
            refused = post("retry_sync", changeset_id=csid)
            self.assertEqual(refused.status_code, 409, refused.text)
            ref = refused.json()
            self.assertEqual(ref["code"], "index_not_independent", ref)
            self.assertEqual(ref["sync_status"], "failed", ref)
            self.assertTrue(ref["retryable"], ref)
            self.assertEqual(ref["sync"]["attempts"], 2, ref)
            self.assertIs(ref["sync"]["in_sync"], False, ref)
        finally:
            bad_client.close()
        # 坏配置操作期间没有把索引表写进 world，也没有写权威库。
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], world_version)
        self.assertIsNone(self.world.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('chunks','index_meta','studio_reorg_sync')").fetchone())
        # 工作库最近一次坏配置重试记为 failed；好的独立索引实际仍与 world 一致，但回执未被改写前不能报 synced。
        self._assert_not_synced_everywhere(csid, codes={"index_not_independent"}, require_out_of_sync=False)
        # 坏配置没有碰原来的好索引，它本身仍只含合并后的有效知识；重试修复的只是工作库回执。
        self.assertEqual(self._recall_ids(MARKER), {self.keep})
        # 恢复正常独立索引配置后，显式重试可修复；普通检索恢复且不复活归档对象。
        repaired = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(repaired.status_code, 200, repaired.text)
        rp = repaired.json()
        self.assertEqual((rp["sync"]["status"], rp["sync"]["attempts"]), ("synced", 3), rp)
        self._assert_recall_after_merge()
        self._assert_synced_everywhere(csid)
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], world_version)

    def _assert_synced_everywhere(self, csid):
        st, got, item = self._sync_views(csid)
        self.assertEqual(st["sync_status"], "synced", st)
        self.assertIs(st["sync"]["in_sync"], True, st)
        self.assertEqual(got["sync_status"], "synced", got)
        self.assertEqual(got["summary"]["sync_status"], "synced", got)
        self.assertEqual(item["sync_status"], "synced", item)
        self.assertFalse(st["retryable"], st)

    # ── R4返修：自动同步的路径解析异常不得把已提交审批误报为失败 ────────
    def test_auto_sync_config_path_error_keeps_committed_approval_successful_and_retryable(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        original = Config.path
        def flaky_path(cfg_self, dotted, default=None):
            if dotted == "paths.index_db":
                raise RuntimeError("synthetic index path resolution failure")
            return original(cfg_self, dotted, default)
        with patch.object(Config, "path", flaky_path):
            approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "索引路径解析异常"})
        self.assertEqual(approved.status_code, 200, approved.text)
        data = approved.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["outcome"], "success", data)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
        self.assertEqual(repo.get_object(self.world, self.keep)["version"], 2)
        self.assertEqual((data.get("sync") or {}).get("status"), "pending", data)
        self.assertEqual(data.get("sync_status"), "pending", data)
        self.assertTrue(data["sync"]["retryable"], data)
        self.assertIsNot(data.get("sync", {}).get("in_sync"), True, data)
        st, got, item = self._assert_not_synced_everywhere(csid)
        self.assertEqual((st["sync_status"], got["sync_status"], item["sync_status"]),
                         ("pending", "pending", "pending"))
        self.assertNotIn(self.keep, self._recall_ids(MARKER))
        retried = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(retried.status_code, 200, retried.text)
        rp = retried.json()
        self.assertEqual((rp["sync"]["status"], rp["sync"]["attempts"]), ("synced", 1), rp)
        self._assert_recall_after_merge()
        self._assert_synced_everywhere(csid)

    def test_auto_sync_database_path_error_in_batch_keeps_all_committed_approvals_successful(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        from wxbot_studio.curator import reorg_index
        with patch.object(reorg_index, "database_path", side_effect=RuntimeError("synthetic database_path failure")):
            batch = self._post("/inbox/approve", {"proposal_ids": [pid], "note": "批量路径解析异常"})
        self.assertEqual(batch.status_code, 200, batch.text)
        data = batch.json()
        self.assertEqual(data["counts"], {"success": 1, "conflict": 0, "failed": 0}, data)
        self.assertTrue(data["ok"], data)
        item = data["items"][0]
        self.assertEqual(item["outcome"], "success", item)
        self.assertEqual((item.get("sync") or {}).get("status"), "pending", item)
        self.assertTrue(item["sync"]["retryable"], item)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "archived")
        self.assertEqual(repo.get_object(self.world, self.keep)["version"], 2)
        self._assert_not_synced_everywhere(csid)
        self.assertNotIn(self.keep, self._recall_ids(MARKER))
        retried = self._api("retry_sync", changeset_id=csid)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["sync"]["status"], "synced", retried.text)
        self._assert_recall_after_merge()
        self._assert_synced_everywhere(csid)

    # ── R4返修：隔离试查中索引同步失败仍须返回 failed/未评分而非抛错 ──────
    def test_trial_index_sync_failure_is_failed_unscored_not_raised(self):
        from wxbot_studio.curator import reorg_index, reorg_trial
        plan = self._plan()
        def boom(*args, **kwargs):
            raise reorg_index.ReorgIndexError("synthetic index sync failure", "index_failed")
        with patch.object(reorg_index, "sync_changeset", side_effect=boom):
            direct = reorg_trial.run_trial(self.world, self.index, self.scope, plan, questions=[MARKER])
        self.assertEqual(direct["status"], "failed", direct)
        self.assertTrue(direct["executed"], direct)
        self.assertIsNone(direct["passed"], direct)
        self.assertEqual(direct["summary"]["scored"], 0, direct)
        self.assertEqual(direct["cases"], [], direct)
        with patch.object(reorg_index, "sync_changeset", side_effect=boom):
            response = self._api("trial", plan=plan, questions=[MARKER])
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "failed", payload)
        self.assertTrue(payload["executed"], payload)
        self.assertIsNone(payload["passed"], payload)
        self.assertEqual(payload["summary"]["scored"], 0, payload)
        self.assertEqual((payload.get("reason_code") or ""), "trial_index_sync_failed", payload)
        self.assertEqual(repo.get_object(self.world, self.absorb, allow_archived=True)["status"], "active")
        with patch.object(reorg_index, "sync_changeset", side_effect=boom):
            saved = self._api("save", plan=plan, questions=[MARKER])
        self.assertEqual(saved.status_code, 200, saved.text)
        draft = saved.json()
        self.assertEqual(draft["preview"]["trial"]["status"], "failed", draft)
        self.assertIsNone(draft["preview"]["trial"]["passed"], draft)
        self.assertEqual(draft["preview"]["trial"]["summary"]["scored"], 0, draft)
        self.assertTrue(draft["draft_id"], draft)
        self.assertEqual(self._work_rows(), [], "试查失败也不得在正式工作库留下同步行")


    # ── R4返修：收件箱详情回执只能按已授权快照的动作/批准事实判定 ───────────
    def test_inbox_detail_reorg_flash_uses_approved_snapshot_action_for_apply_and_revert(self):
        submitted = self._submit_merge()
        pid, csid = int(submitted["proposal_id"]), int(submitted["changeset_id"])
        # 仍待审的重组提案即使伪造成功 query，也不能显示任何重组成功横幅。
        pending_text = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步"):
            self.assertNotIn(forbidden, pending_text, forbidden)
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "人工批准应用"})
        self.assertEqual(approved.status_code, 200, approved.text)
        data = approved.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["sync_status"], "synced", data)
        redirect = str(data["redirect"])
        self.assertIn("/inbox/" + str(pid), redirect)
        self.assertIn("reorg=1", redirect)
        # 真正应用批准：按快照 apply_reorganization + approved 显示“重组已应用”。
        apply_text = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertIn("重组已应用，检索已同步", apply_text)
        self.assertNotIn("补偿撤销已应用", apply_text)
        self.assertIn("重组已应用，检索已同步", self.client.get(redirect).text)
        # 动作事实来自快照而非 query：不带 reorg=1 也识别真实 apply 批准。
        self.assertIn("重组已应用，检索已同步", self._inbox_detail_text(pid, "?done=1&result=success&sync=synced"))
        # 生成并批准补偿撤销。
        comp = self._api("compensate", changeset_id=csid, rationale="人工核对后补偿撤销")
        self.assertEqual(comp.status_code, 200, comp.text)
        rev_pid = int(comp.json()["proposal_id"])
        rev_pending = self._inbox_detail_text(rev_pid, "?done=1&result=success&reorg=1&sync=synced")
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步"):
            self.assertNotIn(forbidden, rev_pending, forbidden)
        reverted = self._post("/inbox/" + str(rev_pid) + "/approve", {"note": "人工批准补偿"})
        self.assertEqual(reverted.status_code, 200, reverted.text)
        rev_data = reverted.json()
        self.assertTrue(rev_data["ok"], rev_data)
        self.assertEqual(rev_data["sync_status"], "synced", rev_data)
        rev_redirect = str(rev_data["redirect"])
        self.assertIn("/inbox/" + str(rev_pid), rev_redirect)
        # 真实补偿撤销批准：显示“补偿撤销已应用”，不能笼统说“重组已应用”。
        revert_text = self._inbox_detail_text(rev_pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertIn("补偿撤销已应用，检索已同步", revert_text)
        self.assertNotIn("重组已应用，检索已同步", revert_text)
        self.assertIn("补偿撤销已应用，检索已同步", self.client.get(rev_redirect).text)
        self.assertIn("补偿撤销已应用，检索已同步", self._inbox_detail_text(rev_pid, "?done=1&result=success&sync=synced"))

    def test_inbox_detail_ignores_forged_reorg_query_for_non_reorg_pending_rejected_and_failed(self):
        from wxbot_studio.ontology import approval, proposals
        # 非重组普通提案：待审与真实批准后，伪造 reorg=1 都不得走重组横幅，普通回执保持。
        generic_target = self._entity("普通更新条目", "普通原摘要")
        generic = int(proposals.create(
            self.world, action_type="update_object", target_object_id=generic_target, base_version=1,
            payload={"fields": {"summary": "普通更新摘要"}}, rationale="普通更新提案",
            evidence_msg_uids=[], run_id=None, idempotency_key="r52:generic:update:1").id)
        generic_pending = self._inbox_detail_text(generic, "?done=1&result=success&reorg=1&sync=synced")
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步", "索引同步失败"):
            self.assertNotIn(forbidden, generic_pending, forbidden)
        approved_generic = approval.approve(
            self.world, generic, allowed_scope_ids=[self.gid, self.acct, self.group],
            actor_type="owner", actor_id="owner", note="人工批准普通更新")
        self.assertEqual(approved_generic.outcome, "success", approved_generic)
        normal = self._inbox_detail_text(generic, "?done=1&result=success")
        self.assertIn("已落地", normal)
        forged_generic = self._inbox_detail_text(generic, "?done=1&result=success&reorg=1&sync=synced")
        self.assertIn("已落地", forged_generic)
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步", "索引同步失败"):
            self.assertNotIn(forbidden, forged_generic, forbidden)
        # 待审、已拒绝与失败 query 的重组提案：均不得显示重组成功/补偿成功；失败语义保持普通横幅。
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        failed_text = self._inbox_detail_text(pid, "?done=1&result=failed&code=apply_failed&reorg=1&sync=synced")
        self.assertIn("没落地", failed_text)
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步"):
            self.assertNotIn(forbidden, failed_text, forbidden)
        rejected = self._post("/inbox/" + str(pid) + "/reject", {"note": "人工拒绝"})
        self.assertEqual(rejected.status_code, 200, rejected.text)
        rejected_text = self._inbox_detail_text(pid, "?done=1&result=rejected&reorg=1&sync=synced")
        self.assertIn("已拒绝", rejected_text)
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步"):
            self.assertNotIn(forbidden, rejected_text, forbidden)
        forged_rejected = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        for forbidden in ("重组已应用", "补偿撤销已应用", "检索已同步", "索引同步失败"):
            self.assertNotIn(forbidden, forged_rejected, forbidden)

    # ── R4返修：成功/同步提示必须与已授权快照和服务器真实状态一致 ───────────
    def test_inbox_detail_drops_contradictory_success_flash_for_pending_and_rejected(self):
        from wxbot_studio.ontology import proposals
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        pending = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertNotIn('class="review-feedback"', pending)
        for term in ("已落地", "对象已写入世界库", "重组已应用", "补偿撤销已应用", "检索已同步", "索引同步失败"):
            self.assertNotIn(term, pending, term)
        rejected = self._post("/inbox/" + str(pid) + "/reject", {"note": "人工拒绝"})
        self.assertEqual(rejected.status_code, 200, rejected.text)
        rejected_text = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertNotIn('class="review-feedback"', rejected_text)
        for term in ("已落地", "对象已写入世界库", "重组已应用", "补偿撤销已应用", "检索已同步", "索引同步失败"):
            self.assertNotIn(term, rejected_text, term)
        # 非重组提案同样：待审与已拒绝都不能因伪造 result=success 显示普通成功横幅。
        pending_target = self._entity("普通待审条目", "普通待审摘要")
        pending_generic = int(proposals.create(
            self.world, action_type="update_object", target_object_id=pending_target, base_version=1,
            payload={"fields": {"summary": "待审普通摘要"}}, rationale="普通待审提案",
            evidence_msg_uids=[], run_id=None, idempotency_key="r54:generic:pending:1").id)
        pending_generic_text = self._inbox_detail_text(pending_generic, "?done=1&result=success")
        self.assertNotIn('class="review-feedback"', pending_generic_text)
        for term in ("已落地", "对象已写入世界库", "重组已应用", "检索已同步"):
            self.assertNotIn(term, pending_generic_text, term)
        rejected_target = self._entity("普通拒绝条目", "普通拒绝摘要")
        rejected_generic = int(proposals.create(
            self.world, action_type="update_object", target_object_id=rejected_target, base_version=1,
            payload={"fields": {"summary": "拒绝普通摘要"}}, rationale="普通待拒提案",
            evidence_msg_uids=[], run_id=None, idempotency_key="r54:generic:rejected:1").id)
        rej_generic = self._post("/inbox/" + str(rejected_generic) + "/reject", {"note": "人工拒绝普通"})
        self.assertEqual(rej_generic.status_code, 200, rej_generic.text)
        rejected_generic_text = self._inbox_detail_text(rejected_generic, "?done=1&result=success")
        self.assertNotIn('class="review-feedback"', rejected_generic_text)
        for term in ("已落地", "对象已写入世界库", "重组已应用", "检索已同步"):
            self.assertNotIn(term, rejected_generic_text, term)

    def test_inbox_detail_reorg_flash_uses_live_sync_status_and_degrades_when_unverified(self):
        from wxbot_studio.admin.routers import inbox as inbox_router
        submitted = self._submit_merge()
        pid = int(submitted["proposal_id"])
        approved = self._post("/inbox/" + str(pid) + "/approve", {"note": "人工批准应用"})
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["sync_status"], "synced", approved.text)
        # 已真实同步：伪造 sync=failed 不能把成功横幅改成失败，仍按服务器真实状态显示已同步。
        forged_failed = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=failed")
        self.assertIn("重组已应用，检索已同步", forged_failed)
        self.assertNotIn("索引同步失败", forged_failed)
        # 已同步后索引丢失：刷新详情按真实 sync_status 显示同步失败，伪造 sync=synced 也不得误报成功。
        self.index.close()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.index_path) + suffix)
            if path.exists():
                path.unlink()
        self.assertFalse(self.index_path.exists())
        missing = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertNotIn("重组已应用，检索已同步", missing)
        self.assertNotIn("普通检索可使用更新后的知识", missing)
        self.assertIn("重组已应用，索引同步失败", missing)
        # 服务器无法确认当前变更集/同步状态时降级待核对，不显示任何成功结论。
        with patch.object(inbox_router.reorg_index, "sync_status", side_effect=RuntimeError("synthetic sync truth failure")):
            unverified = self._inbox_detail_text(pid, "?done=1&result=success&reorg=1&sync=synced")
        self.assertNotIn("重组已应用，检索已同步", unverified)
        self.assertNotIn("检索已同步", unverified)
        self.assertNotIn("普通检索可使用更新后的知识", unverified)
        self.assertNotIn("已落地", unverified)
        self.assertIn("核对", unverified)
        self.assertIn("重组已应用", unverified)





if __name__ == "__main__":
    unittest.main()
