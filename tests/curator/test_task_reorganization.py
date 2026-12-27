"""Persistent-task candidates remain read-only until an explicit workspace handoff."""
from __future__ import annotations
import copy
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(ROOT / "tests" / "ontology"), str(Path(__file__).parent)]
import test_reorg_workspace as fixture
from wxbot_studio.curator import task_reorganization as task, reorganization_store as store
from wxbot_studio.curator import task_workbench, reorg_trial
from wxbot_studio.curator.workspace import Stopped
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index


class TaskReorganizationTests(unittest.TestCase):
    _entity = fixture.ReorgWorkspaceTests._entity
    setUp = fixture.ReorgWorkspaceTests.setUp
    tearDown = fixture.ReorgWorkspaceTests.tearDown
    _plan = fixture.ReorgWorkspaceTests._plan

    def args(self, *, resolved=True):
        raw = self._plan(resolved=resolved)
        return {k: raw[k] for k in ("title", "rationale", "operations")}

    def candidate(self, **kwargs):
        return task.prepare(self.conn, None, self.scope, self.args(),
                            observed_versions={self.keep: 1, self.absorb: 1}, **kwargs)

    def counts(self):
        return {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in ("objects", "proposals", "reorg_changesets", "audit_logs", "outbox_events")}

    def indexed(self):
        index = db.connect(self.tmp / "index.db")
        schema_index.init(index)
        for item in indexer.list_objects(self.conn):
            header, body = indexer.compose_object_text(item["object_type"], item)
            indexer.write_object_chunks(index, object_id=item["object_id"], scope_id=item["scope_id"],
                header=header, body=body, source_version=item["source_version"])
        return index

    def query_args(self):
        args = self.args()
        args["operations"][0]["field_resolutions"][1] = {"field": "summary", "strategy": "append", "separator": "\n"}
        args["questions"] = ["新摘要"]
        return args

    def query_candidate(self, index):
        return task.prepare(self.conn, index, self.scope, self.query_args(),
                            observed_versions={self.keep: 1, self.absorb: 1})

    def test_prepare_and_revalidate_work_with_readonly_connection_and_no_world_writes(self):
        before = self.counts()
        ro = db.connect(self.tmp / "world.db", readonly=True)
        try:
            candidate = task.prepare(ro, None, self.scope, self.args(),
                                     observed_versions={self.keep: 1, self.absorb: 1})
            persisted = json.loads(json.dumps(candidate))
            preview = task.revalidate(ro, None, self.scope, persisted)
            self.assertTrue(preview["ready"])
            self.assertEqual(candidate["trial"]["status"], "not_scored")
        finally:
            ro.close()
        self.assertEqual(before, self.counts())

    def test_human_handoff_only_creates_draft_and_retry_survives_workspace_edits(self):
        item = self.candidate()
        before = self.counts()
        saved = task.save_candidate(self.conn, None, self.scope, item, task_ref="task-1:work-1")
        after = self.counts()
        self.assertTrue(saved["created"])
        self.assertEqual(after["reorg_changesets"], before["reorg_changesets"] + 1)
        self.assertEqual(after["proposals"], before["proposals"])
        plan = copy.deepcopy(item["payload"]["plan"])
        plan["title"] = "管理员修订的工作稿"
        store.save_draft(self.conn, self.scope, plan, draft_id=saved["draft_id"], expected_revision=1)
        self.conn.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.keep,))
        retry = task.save_candidate(self.conn, None, self.scope, item, task_ref="task-1:work-1")
        self.assertFalse(retry["created"])
        self.assertEqual((retry["draft_id"], retry["revision"]), (saved["draft_id"], 2))
        self.assertEqual(self.counts()["reorg_changesets"], after["reorg_changesets"])

    def test_same_task_ref_cannot_be_reused_with_another_candidate(self):
        item = self.candidate()
        task.save_candidate(self.conn, None, self.scope, item, task_ref="task-1:work-1")
        changed = copy.deepcopy(item)
        changed["payload"]["plan"]["title"] = "另一个候选"
        with self.assertRaises(task.CandidateError) as error:
            task.save_candidate(self.conn, None, self.scope, changed, task_ref="task-1:work-1")
        self.assertEqual(error.exception.code, "candidate_changed")

    def test_outer_transaction_failure_rolls_back_handoff_and_keeps_outer_work(self):
        item = self.candidate()
        before = self.counts()
        with self.assertRaisesRegex(RuntimeError, "later failure"):
            with repo.transaction(self.conn):
                self.conn.execute("UPDATE entities SET summary='外层写入' WHERE object_id=?", (self.keep,))
                # Establish a fresh candidate before the outer transaction; a
                # change here is deliberately unrelated to its bindings.
                self.conn.execute("UPDATE entities SET summary='旧摘要' WHERE object_id=?", (self.keep,))
                saved = task.save_candidate(self.conn, None, self.scope, item, task_ref="outer:item")
                self.assertTrue(self.conn.in_transaction)
                self.assertIn(f"account={self.acct}&room={self.group}&draft=", saved["href"])
                raise RuntimeError("later failure")
        self.assertEqual(before, self.counts())
        with repo.transaction(self.conn):
            self.conn.execute("UPDATE entities SET summary='不相关外层改动' WHERE object_id=?", (self.absorb,))
            with self.assertRaises(task.CandidateError):
                task.save_candidate(self.conn, None, self.scope, item, task_ref="outer:item")
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(self.conn.execute("SELECT summary FROM entities WHERE object_id=?", (self.absorb,)).fetchone()[0], "不相关外层改动")

    def test_unread_and_changed_targets_are_refused(self):
        before = self.counts()
        with self.assertRaises(task.CandidateError):
            task.prepare(self.conn, None, self.scope, self.args(), observed_versions={self.keep: 1})
        item = self.candidate()
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (self.absorb,))
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, item)
        with self.assertRaises(task.CandidateError):
            task.save_candidate(self.conn, None, self.scope, item, task_ref="no-write")
        self.assertEqual(before, self.counts())

    def test_scope_override_and_members_are_refused(self):
        args = self.args()
        args["account_scope_id"] = self.acct
        with self.assertRaises(task.CandidateError):
            task.prepare(self.conn, None, self.scope, args, observed_versions={self.keep: 1, self.absorb: 1})
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=?", (self.acct,))
        with self.assertRaises(Exception):
            self.candidate()
        self.assertEqual(self.counts()["reorg_changesets"], 0)

    def test_non_entity_merge_is_a_real_domain_preview(self):
        a = repo.create_object(self.conn, "meme", self.group,
                               {"term": "重复名一", "domain": "玩法", "meaning": "同一个含义"})
        b = repo.create_object(self.conn, "meme", self.group,
                               {"term": "重复名二", "domain": "玩法", "meaning": "同一个含义"})
        op = {"op_id": "merge", "type": "merge", "retain": {"object_id": a, "expected_version": 1},
              "absorb": [{"object_id": b, "expected_version": 1}],
              "field_resolutions": [{"field": "term", "strategy": "retain"}]}
        item = task.prepare(self.conn, None, self.scope, {"title": "梗合并", "operations": [op]},
                            observed_versions={a: 1, b: 1})
        self.assertTrue(item["preview"]["ready"], item["preview"].get("conflicts"))
        self.assertEqual(item["summary"]["objects_archived"], 1)
        self.assertEqual(repo.get_object(self.conn, b)["status"], "active")

    def test_split_candidate_preserves_original_and_creates_nothing(self):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at) VALUES('split-source',?,?,1,'2026-12-20T00:00:00Z')", (self.group, "一部分另一部分"))
        args = {"title": "把混合知识拆开", "operations": [{
            "op_id": "split", "type": "split", "source": {"object_id": self.keep, "expected_version": 1},
            "source_action": "archive", "primary_part": "one", "parts": [
                {"temp_id": "one", "object_type": "entity", "fields": {"canonical_name": "一", "entity_type": "concept", "domain": "研发", "summary": "一部分"}, "source_refs": [{"msg_uid": "split-source", "range": [0, 3]}]},
                {"temp_id": "two", "object_type": "meme", "fields": {"term": "二", "domain": "研发", "meaning": "另一部分"}, "source_refs": [{"msg_uid": "split-source", "range": [3, 7]}]},
            ]}]}
        before = self.counts()
        with self.assertRaises(task.CandidateError) as denied:
            task.prepare(self.conn, None, self.scope, args, observed_versions={self.keep: 1})
        self.assertEqual(denied.exception.code, "source_unread")
        item = task.prepare(self.conn, None, self.scope, args, observed_versions={self.keep: 1}, allowed_source_uids={"split-source"})
        self.assertTrue(item["preview"]["ready"], item["preview"].get("conflicts"))
        self.assertEqual(item["summary"]["objects_created"], 2)
        self.assertEqual(before, self.counts())

    def test_trial_tampering_and_source_changes_invalidate_candidate(self):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at) VALUES('evidence',?,?,1,'2026-12-20T00:00:00Z')", (self.group, "原始说法"))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,'evidence','evidence','2026-12-20T00:00:00Z')", (self.keep,))
        item = self.candidate()
        changed = copy.deepcopy(item)
        changed["trial"]["passed"] = True
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, changed)
        self.conn.execute("UPDATE messages SET content='后来改过的来源' WHERE msg_uid='evidence'")
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, item)

    def test_related_objects_require_read_versions_and_reject_cross_group(self):
        third = self._entity("关联实体", "关系终点")
        self.conn.execute("INSERT INTO links(src_object_id,relation,dst_object_id,created_at) VALUES(?,'related_to',?,?)", (self.absorb, third, fixture.TS))
        with self.assertRaises(task.CandidateError) as error:
            self.candidate()
        self.assertEqual(error.exception.code, "object_unread")
        item = task.prepare(self.conn, None, self.scope, self.args(), observed_versions={self.keep: 1, self.absorb: 1, third: 1})
        self.assertIn(str(third), item["binding"]["objects"])
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','foreign',?)", (fixture.TS,))
        foreign = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        foreign_object = repo.create_object(self.conn, "entity", foreign, {"canonical_name": "外群", "entity_type": "concept", "domain": "研发", "summary": "外群对象"})
        self.conn.execute("UPDATE links SET dst_object_id=? WHERE src_object_id=?", (foreign_object, self.absorb))
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, item)
        with self.assertRaises(task.CandidateError) as error:
            task.prepare(self.conn, None, self.scope, self.args(), observed_versions={self.keep: 1, self.absorb: 1, foreign_object: 1})
        self.assertEqual(error.exception.code, "object_denied")

    def test_chapter_parent_must_be_read_and_remain_active(self):
        parent = repo.create_object(self.conn, "work", self.group, {"title": "作品", "work_type": "novel"})
        chapters = [repo.create_object(self.conn, "chapter", self.group, {"work_object_id": parent, "order_no": 1, "title": "章节", "content": "内容"}) for _ in range(2)]
        args = {"title": "章节合并", "operations": [{"op_id": "merge", "type": "merge", "retain": {"object_id": chapters[0], "expected_version": 1}, "absorb": [{"object_id": chapters[1], "expected_version": 1}]}]}
        versions = {oid: 1 for oid in chapters}
        with self.assertRaises(task.CandidateError):
            task.prepare(self.conn, None, self.scope, args, observed_versions=versions)
        versions[parent] = 1
        item = task.prepare(self.conn, None, self.scope, args, observed_versions=versions)
        self.assertTrue(item["preview"]["ready"])
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (parent,))
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, item)

    def test_record_reference_and_template_change_are_bound(self):
        definition = {"schema_version": 1, "name": "引用模板", "description": "合成", "fields": [{"name": "target", "label": "对象", "type": "object_ref", "required": True, "constraints": {}}]}
        tid = self.conn.execute("INSERT INTO field_templates(account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(?,?,1,?,?)", (self.acct, self.group, fixture.TS, fixture.TS)).lastrowid
        self.conn.execute("INSERT INTO field_template_versions(template_id,version,definition_json,status,action,created_at) VALUES(?,1,?,'active','publish',?)", (tid, json.dumps(definition), fixture.TS))
        ids = []
        for _ in range(2):
            oid = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('record',?,'active',1,?,?)", (self.group, fixture.TS, fixture.TS)).lastrowid
            self.conn.execute("INSERT INTO records(object_id,scope_id,template_id,template_version,title,summary,values_json) VALUES(?,?,?,1,'记录','说明',?)", (oid, self.group, tid, json.dumps({"target": self.keep})))
            ids.append(oid)
        args = {"title": "合并记录", "operations": [{"op_id": "merge", "type": "merge", "retain": {"object_id": ids[0], "expected_version": 1}, "absorb": [{"object_id": ids[1], "expected_version": 1}]}]}
        versions = {oid: 1 for oid in ids}
        with self.assertRaises(task.CandidateError):
            task.prepare(self.conn, None, self.scope, args, observed_versions=versions)
        versions[self.keep] = 1
        item = task.prepare(self.conn, None, self.scope, args, observed_versions=versions)
        self.assertTrue(item["preview"]["ready"], item["preview"].get("conflicts"))
        self.conn.execute("UPDATE field_templates SET head_version=2 WHERE template_id=?", (tid,))
        with self.assertRaises(task.CandidateError):
            task.revalidate(self.conn, None, self.scope, item)

    def test_two_connection_handoff_creates_one_workspace_and_exact_return_link(self):
        item = self.candidate()
        gate = Barrier(2)
        def save():
            conn = db.connect(self.tmp / "world.db")
            try:
                gate.wait(timeout=5)
                return task.save_candidate(conn, None, self.scope, item, task_ref="origin:item", task_id="origin-task")
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: save(), range(2)))
        self.assertEqual(len({r["draft_id"] for r in results}), 1)
        self.assertEqual(sum(r["created"] for r in results), 1)
        self.assertEqual(self.counts()["proposals"], 0)
        self.assertEqual(self.counts()["reorg_changesets"], 1)
        self.assertIn("&task=origin-task", results[0]["href"])
        saved = results[0]
        submitted = store.submit_draft(self.conn, self.scope, saved["draft_id"], expected_revision=saved["revision"], actor_id="human")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (submitted["proposal_id"],)).fetchone()[0], "pending")

    def test_index_loss_refuses_restore_and_new_work_item_reports_failed_trial(self):
        with closing(self.indexed()) as index:
            workbench = task_workbench.Workbench(self.conn, index, self.scope, allowed_uids=set(), task_id="trial-task")
            for oid in (self.keep, self.absorb): workbench.observe_object(oid, 1)
            original = workbench.prepare("propose_reorganization", self.query_args())
            self.assertEqual(original["payload"]["trial"]["status"], "benefited")
            before = self.counts()
            index.execute("DELETE FROM chunks")
            with self.assertRaises(task.CandidateError) as error:
                workbench.restore(original)
            self.assertEqual(error.exception.code, "candidate_stale")
            with self.assertRaises(task.CandidateError):
                task.save_candidate(self.conn, index, self.scope, original["payload"], task_ref="no-stale-save")
            self.assertEqual(self.counts(), before)
            refreshed = workbench.prepare("propose_reorganization", self.query_args())
            preview = task_workbench.preview_item(self.conn, index, self.scope, refreshed)["preview"]
            self.assertEqual(preview["trial"]["status"], "failed")
            self.assertEqual(preview["trial"]["reason_code"], "trial_index_unavailable")
            self.assertIsNone(preview["trial"]["passed"])
            self.assertNotEqual(refreshed["id"], original["id"])
            saved = task.save_candidate(self.conn, index, self.scope, refreshed["payload"], task_ref="refreshed")
            stored = store.get_changeset(self.conn, self.scope, saved["draft_id"])
            self.assertEqual(stored["preview"]["trial"]["status"], "failed")
            self.assertEqual(self.counts()["proposals"], before["proposals"])

    def test_query_change_to_no_benefit_refuses_old_result_and_reprepare_is_honest(self):
        with closing(self.indexed()) as index:
            candidate = self.query_candidate(index)
            self.assertEqual(candidate["trial"]["status"], "benefited")
            indexer.write_object_chunks(index, object_id=self.keep, scope_id=self.group,
                header="工作稿保留", body="旧摘要 新摘要", source_version=1)
            with self.assertRaises(task.CandidateError) as error:
                task.revalidate(self.conn, index, self.scope, candidate)
            self.assertEqual(error.exception.code, "candidate_stale")
            current = self.query_candidate(index)
            self.assertEqual(current["trial"]["status"], "no_benefit")
            self.assertFalse(current["trial"]["passed"])
            self.assertEqual(task.revalidate(self.conn, index, self.scope, current)["trial"]["status"], "no_benefit")

    def test_same_trial_status_with_changed_actual_hits_is_stale(self):
        third = self._entity("其他条目", "无关内容")
        with closing(self.indexed()) as index:
            candidate = self.query_candidate(index)
            indexer.write_object_chunks(index, object_id=third, scope_id=self.group,
                header="其他条目", body="新摘要", source_version=1)
            actual = reorg_trial.run_trial(self.conn, index, self.scope, candidate["payload"]["plan"], questions=["新摘要"])
            self.assertEqual(actual["status"], candidate["trial"]["status"])
            self.assertNotEqual(actual["cases"], candidate["trial"]["cases"])
            with self.assertRaises(task.CandidateError) as error:
                task.revalidate(self.conn, index, self.scope, candidate)
            self.assertEqual(error.exception.code, "candidate_stale")

    def test_stop_during_readonly_trial_forces_fresh_handoff_on_retry(self):
        with closing(self.indexed()) as index:
            candidate = self.query_candidate(index)
            before = self.counts()
            stopped = False
            recall = reorg_trial._recall

            def stop_after_recall(*args):
                nonlocal stopped
                hits = recall(*args)
                stopped = True
                return hits

            def guard():
                if stopped:
                    raise Stopped()
                return True

            with patch.object(reorg_trial, "_recall", side_effect=stop_after_recall):
                with self.assertRaises(Stopped):
                    task.save_candidate(self.conn, index, self.scope, candidate,
                                        task_ref="stopped", recheck=guard)
            self.assertEqual(self.counts(), before)
            saved = task.save_candidate(self.conn, index, self.scope, candidate, task_ref="stopped")
            self.assertTrue(saved["created"])
            self.assertEqual(self.counts()["reorg_changesets"], 1)

    def test_index_change_after_review_rolls_back_draft(self):
        with closing(self.indexed()) as index, closing(db.connect(self.tmp / "index.db")) as writer:
            candidate = self.query_candidate(index)
            before = self.counts()

            def change_index(_preview):
                writer.execute("DELETE FROM chunks")

            with self.assertRaises(task.CandidateError) as error:
                task.save_candidate(self.conn, index, self.scope, candidate, task_ref="post-review-race",
                                    confirm_preview=change_index)
            self.assertEqual(error.exception.code, "candidate_stale")
            self.assertEqual(self.counts(), before)

    def test_concurrent_index_commit_during_trial_cannot_authorize_handoff(self):
        with closing(self.indexed()) as index, closing(db.connect(self.tmp / "index.db")) as writer:
            candidate = self.query_candidate(index)
            before = self.counts()
            recall = reorg_trial._recall
            changed = False

            def concurrent_update(*args):
                nonlocal changed
                if not changed:
                    changed = True
                    indexer.write_object_chunks(writer, object_id=self.keep, scope_id=self.group,
                        header="工作稿保留", body="旧摘要 新摘要", source_version=1)
                return recall(*args)

            with patch.object(reorg_trial, "_recall", side_effect=concurrent_update):
                with self.assertRaises(task.CandidateError) as error:
                    task.save_candidate(self.conn, index, self.scope, candidate, task_ref="index-race")
            self.assertTrue(changed)
            self.assertEqual(error.exception.code, "candidate_stale")
            self.assertEqual(self.counts(), before)
            self.assertEqual(self.query_candidate(index)["trial"]["status"], "no_benefit")

    def test_trial_sees_uncommitted_search_hit_without_applying_merge_to_original(self):
        before = self.counts()
        with closing(db.connect(self.tmp / "world.db", readonly=True)) as observer:
            with self.assertRaisesRegex(RuntimeError, "abort pending hit"):
                with repo.transaction(self.conn):
                    # The index can nominate this object, but only the writer's current
                    # world snapshot can confirm it is visible to this group.
                    pending = self._entity("临时核对条目", "新摘要")
                    self.assertIsNone(repo.get_object(observer, pending))
                    with closing(self.indexed()) as index:
                        candidate = self.query_candidate(index)
                        saved = task.save_candidate(self.conn, index, self.scope, candidate,
                                                    task_ref="pending-hit")
                        trial = store.get_changeset(self.conn, self.scope, saved["draft_id"])["preview"]["trial"]
                        self.assertEqual(trial["status"], "benefited")
                        case, = trial["cases"]
                        self.assertIn(pending, case["before_object_ids"])
                        self.assertIn(pending, case["after_object_ids"])
                        self.assertNotIn(self.keep, case["before_object_ids"])
                        self.assertIn(self.keep, case["after_object_ids"])
                    self.assertEqual(repo.get_object(self.conn, self.keep)["version"], 1)
                    self.assertEqual(repo.get_object(self.conn, self.absorb)["status"], "active")
                    self.assertIsNone(repo.get_object(observer, pending))
                    raise RuntimeError("abort pending hit")
            self.assertIsNone(repo.get_object(self.conn, pending))
            self.assertEqual(self.counts(), before)

    def test_trial_recheck_inside_outer_transaction_uses_exact_pending_state_and_rolls_back(self):
        with closing(self.indexed()) as index:
            candidate = self.query_candidate(index)
            before = self.counts()
            with self.assertRaisesRegex(RuntimeError, "outer abort"):
                with repo.transaction(self.conn):
                    self.conn.execute("UPDATE entities SET summary=summary WHERE object_id=?", (self.keep,))
                    saved = task.save_candidate(self.conn, index, self.scope, candidate, task_ref="outer-trial")
                    self.assertTrue(self.conn.in_transaction)
                    self.assertEqual(store.get_changeset(self.conn, self.scope, saved["draft_id"])["preview"]["trial"]["status"], "benefited")
                    raise RuntimeError("outer abort")
            self.assertEqual(self.counts(), before)
            with repo.transaction(index):
                indexer.write_object_chunks(index, object_id=self.keep, scope_id=self.group,
                    header="工作稿保留", body="旧摘要 新摘要", source_version=1)
                with self.assertRaises(task.CandidateError) as error:
                    task.revalidate(self.conn, index, self.scope, candidate)
                self.assertEqual(error.exception.code, "candidate_stale")
                self.assertTrue(index.in_transaction)

    def test_trial_runtime_metadata_does_not_invalidate_equivalent_results(self):
        original = reorg_trial.run_trial
        serial = 0
        def with_runtime(*args, **kwargs):
            nonlocal serial
            serial += 1
            result = original(*args, **kwargs)
            result["elapsed_ms"] = serial
            result["started_at"] = str(serial)
            result["summary"]["elapsed_ms"] = serial
            for case in result["cases"]: case["duration_ms"] = serial
            return result
        with closing(self.indexed()) as index, patch.object(reorg_trial, "run_trial", side_effect=with_runtime):
            candidate = self.query_candidate(index)
            checked = task.revalidate(self.conn, index, self.scope, candidate)
            self.assertEqual(checked["trial"]["status"], "benefited")
            self.assertNotIn("elapsed_ms", checked["trial"])
            self.assertNotIn("elapsed_ms", checked["trial"]["summary"])


if __name__ == "__main__":
    unittest.main()
