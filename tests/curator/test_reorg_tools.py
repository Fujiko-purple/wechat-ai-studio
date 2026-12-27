"""R5 red tests for the curator reorganization draft adapter."""
from __future__ import annotations

import importlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "ontology"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_reorg_workspace as _workspace_fixture
from wxbot_studio.curator import reorg_trial, reorganization_store as reorg_store
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index

TS = "2026-12-20T00:00:00Z"


class ReorgToolsTests(unittest.TestCase):
    _entity = _workspace_fixture.ReorgWorkspaceTests._entity
    _counts = _workspace_fixture.ReorgWorkspaceTests._counts

    def setUp(self):
        _workspace_fixture.ReorgWorkspaceTests.setUp(self)
        self.index = db.connect(self.tmp / "index.db")
        schema_index.init(self.index)
        for item in indexer.list_objects(self.conn):
            header, content = indexer.compose_object_text(item["object_type"], item)
            indexer.write_object_chunks(
                self.index,
                object_id=item["object_id"],
                scope_id=item["scope_id"],
                header=header,
                body=content,
                source_version=item["source_version"],
            )

    def tearDown(self):
        self.index.close()
        _workspace_fixture.ReorgWorkspaceTests.tearDown(self)

    def _tools(self):
        try:
            return importlib.import_module("wxbot_studio.curator.reorg_tools")
        except ModuleNotFoundError as exc:
            if exc.name == "wxbot_studio.curator.reorg_tools":
                self.fail("尚未实现 curator.reorg_tools.call_tool（本任务只补红测）")
            raise

    def _manual_run(self, run_id, *, trigger="manual", status="running", group=None):
        self.conn.execute(
            "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (run_id, trigger, self.group if group is None else group, "red-test", status, TS, TS),
        )

    def _other_group(self):
        cur = self.conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other-room',?)",
            (TS,),
        )
        group = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
            (group, "other-room", "别的合成群", TS, TS),
        )
        return group

    def _entity_in_group(self, group, name, summary):
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('entity',?,'active',1,?,?)",
            (group, TS, TS),
        )
        oid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) "
            "VALUES(?,?,?,?,?,?)",
            (oid, group, name, "procedure", "研发", summary),
        )
        return oid

    def _arguments(self):
        return {
            "title": "合并重复的研发流程",
            "rationale": "两份研发流程重复，保留名称并采用吸收对象的摘要。",
            "merge": {"retain": self.keep, "absorb": self.absorb},
            "destinations": {"fields": {"canonical_name": "retain", "summary": "absorb"}},
            "questions": ["新摘要"],
        }

    def _call(self, arguments, *, run_id, object_versions=None, recheck=None):
        if object_versions is None:
            object_versions = {self.keep: 1, self.absorb: 1}
        if recheck is None:
            def recheck():
                return True
        return self._tools().call_tool(
            self.conn,
            arguments,
            scope_set=self.scope,
            run_id=run_id,
            object_versions=object_versions,
            index=self.index,
            recheck=recheck,
        )

    def _formal_rows(self):
        return {
            "objects": [tuple(row) for row in self.conn.execute("SELECT * FROM objects ORDER BY id")],
            "entities": [tuple(row) for row in self.conn.execute("SELECT * FROM entities ORDER BY object_id")],
        }

    def _assert_rejected(self, out, before):
        self.assertIsInstance(out, dict, out)
        self.assertFalse(out.get("ok", True), out)
        self.assertEqual(
            self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events"),
            before,
            "被拒绝的调用不得建草稿、提案、审计或 outbox",
        )

    def _meme(self, term, meaning):
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('meme',?,'active',1,?,?)",
            (self.group, TS, TS),
        )
        oid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO memes(object_id,scope_id,term,domain,meaning) VALUES(?,?,?,?,?)",
            (oid, self.group, term, "研发", meaning),
        )
        return oid

    def test_positive_only_creates_draft_with_trial_and_keeps_formal_objects(self):
        self._manual_run("run-positive")
        before_counts = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        before_formal = self._formal_rows()
        checks = []

        def recheck():
            checks.append(True)
            return True

        arguments = self._arguments()
        out = self._call(arguments, run_id="run-positive", recheck=recheck)
        self.assertIs(out.get("ok"), True, out)
        self.assertGreaterEqual(len(checks), 1, "必须实际调用 recheck()")

        after_counts = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        self.assertEqual(after_counts["reorg_changesets"], before_counts["reorg_changesets"] + 1)
        for table in ("proposals", "audit_logs", "outbox_events"):
            self.assertEqual(after_counts[table], before_counts[table], table)

        rows = self.conn.execute("SELECT * FROM reorg_changesets").fetchall()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["status"], row["revision"], row["action_type"]),
            ("draft", 1, "apply_reorganization"),
        )
        self.assertEqual((int(row["account_scope_id"]), int(row["group_scope_id"])), (self.acct, self.group))
        plan = json.loads(row["plan_json"])
        preview = json.loads(row["preview_json"])
        self.assertEqual((plan["title"], plan["rationale"]), (arguments["title"], arguments["rationale"]))
        op = plan["operations"][0]
        self.assertEqual(op["type"], "merge")
        self.assertEqual(op["retain"], {"object_id": self.keep, "expected_version": 1})
        self.assertEqual(op["absorb"], [{"object_id": self.absorb, "expected_version": 1}])
        resolutions = {item["field"]: item for item in op["field_resolutions"]}
        self.assertEqual(resolutions["canonical_name"]["strategy"], "retain")
        self.assertEqual(
            (resolutions["summary"]["strategy"], resolutions["summary"]["source_ref"]),
            ("choose", {"object_id": self.absorb}),
        )
        self.assertIs(preview["ready"], True, preview)
        trial = preview["trial"]
        self.assertEqual(trial["status"], "benefited", trial)
        self.assertIs(trial["executed"], True, trial)
        self.assertEqual(trial["questions"], ["新摘要"])
        self.assertEqual(trial["summary"]["improved"], 1, trial)
        self.assertEqual(self._formal_rows(), before_formal, "试查与保存工作稿不得改正式对象")

    def test_same_run_same_arguments_retry_creates_only_one_draft(self):
        self._manual_run("run-retry")
        arguments = self._arguments()
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        first = self._call(arguments, run_id="run-retry")
        second = self._call(arguments, run_id="run-retry")
        self.assertIs(first.get("ok"), True, first)
        self.assertIs(second.get("ok"), True, second)
        rows = self.conn.execute("SELECT id,status,revision,preview_json FROM reorg_changesets").fetchall()
        self.assertEqual(len(rows), 1, "同 run 相同参数重试只能形成一个 draft")
        self.assertEqual(rows[0]["status"], "draft")
        preview = json.loads(rows[0]["preview_json"])
        self.assertEqual(preview["trial"]["status"], "benefited", preview.get("trial"))
        after = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        for table in ("proposals", "audit_logs", "outbox_events"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(after["reorg_changesets"], before["reorg_changesets"] + 1)

    def test_rejects_non_manual_non_running_and_unconfirmed_runs(self):
        arguments = self._arguments()
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        self._assert_rejected(self._call(arguments, run_id="run-missing"), before)

        self._manual_run("run-finished", status="completed")
        self._assert_rejected(self._call(arguments, run_id="run-finished"), before)

        self._manual_run("run-daily", trigger="daily", status="running")
        self._assert_rejected(self._call(arguments, run_id="run-daily"), before)

        other_group = self._other_group()
        self._manual_run("run-other-scope", group=other_group)
        self._assert_rejected(self._call(arguments, run_id="run-other-scope"), before)

        self._manual_run("run-recheck")
        seen = []

        def refuse():
            seen.append("false")
            return False

        self._assert_rejected(self._call(arguments, run_id="run-recheck", recheck=refuse), before)

        def truthy_not_true():
            seen.append("truthy")
            return 1

        self._assert_rejected(
            self._call(arguments, run_id="run-recheck", recheck=truthy_not_true),
            before,
        )
        self.assertGreaterEqual(len(seen), 2, "有效手工任务被拒前仍须调用 recheck()")

    def test_rejects_unread_or_changed_object_versions(self):
        self._manual_run("run-versions")
        arguments = self._arguments()
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        self._assert_rejected(
            self._call(arguments, run_id="run-versions", object_versions={self.keep: 1}),
            before,
        )
        self._assert_rejected(
            self._call(
                arguments,
                run_id="run-versions",
                object_versions={self.keep: 1, self.absorb: 2},
            ),
            before,
        )
        self.conn.execute(
            "UPDATE entities SET summary=? WHERE object_id=?",
            ("读取后已变化的摘要", self.absorb),
        )
        self.conn.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.absorb,))
        self._assert_rejected(
            self._call(
                arguments,
                run_id="run-versions",
                object_versions={self.keep: 1, self.absorb: 1},
            ),
            before,
        )

    def test_rejects_cross_group_non_entity_and_unauthorized_arguments(self):
        self._manual_run("run-reject")
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")

        other_group = self._other_group()
        outsider = self._entity_in_group(other_group, "别群流程", "别群摘要")
        cross = self._arguments()
        cross["merge"] = {"retain": self.keep, "absorb": outsider}
        self._assert_rejected(
            self._call(cross, run_id="run-reject", object_versions={self.keep: 1, outsider: 1}),
            before,
        )

        meme_a = self._meme("合成梗甲", "旧解释")
        meme_b = self._meme("合成梗乙", "新解释")
        non_entity = self._arguments()
        non_entity["merge"] = {"retain": meme_a, "absorb": meme_b}
        non_entity["destinations"] = {"fields": {"term": "retain", "meaning": "retain"}}
        self._assert_rejected(
            self._call(
                non_entity,
                run_id="run-reject",
                object_versions={meme_a: 1, meme_b: 1},
            ),
            before,
        )

        extra = self._arguments()
        extra["account_scope_id"] = self.acct
        self._assert_rejected(self._call(extra, run_id="run-reject"), before)

        unknown_field = self._arguments()
        unknown_field["destinations"] = {
            "fields": {"not_a_field": "retain", "canonical_name": "retain", "summary": "absorb"}
        }
        self._assert_rejected(self._call(unknown_field, run_id="run-reject"), before)

        bad_strategy = self._arguments()
        bad_strategy["destinations"] = {
            "fields": {"canonical_name": "append", "summary": "absorb"}
        }
        self._assert_rejected(self._call(bad_strategy, run_id="run-reject"), before)

        absorb_list = self._arguments()
        absorb_list["merge"] = {"retain": self.keep, "absorb": [self.absorb]}
        self._assert_rejected(self._call(absorb_list, run_id="run-reject"), before)

        bad_question = self._arguments()
        bad_question["questions"] = ["新摘要", 123]
        self._assert_rejected(self._call(bad_question, run_id="run-reject"), before)



    def _table_names(self):
        return [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]

    def _walk_keys(self, value):
        found = set()
        if isinstance(value, dict):
            for key, item in value.items():
                found.add(str(key))
                found.update(self._walk_keys(item))
        elif isinstance(value, (list, tuple)):
            for item in value:
                found.update(self._walk_keys(item))
        return found

    def _other_account(self):
        cur = self.conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','other-acct',?)", (TS,))
        acct = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)", (acct, "other-acc", "wx_other", "别账号", TS, TS))
        return acct


    def _work(self, *, status="active", group=None):
        group = self.group if group is None else group
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('work',?,?,1,?,?)", (group, status, TS, TS))
        oid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO works(object_id,scope_id,title,work_type) VALUES(?,?,?,'novel')",
            (oid, group, "合成作品"))
        return oid

    def _chapter(self, work_id, *, group=None):
        group = self.group if group is None else group
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('chapter',?,'active',1,?,?)", (group, TS, TS))
        oid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary,char_count) "
            "VALUES(?,?,?,0,'合成章节','合成正文','合成章摘要',4)",
            (oid, group, work_id))
        return oid

    def _record(self, *, template_account=None, template_group=None):
        template_account = self.acct if template_account is None else template_account
        template_group = self.group if template_group is None else template_group
        cur = self.conn.execute(
            "INSERT INTO field_templates(account_scope_id,group_scope_id,head_version,created_at,updated_at) "
            "VALUES(?,?,1,?,?)", (template_account, template_group, TS, TS))
        tid = int(cur.lastrowid)
        definition = {
            "schema_version": 1, "name": "合成模板", "description": "合成测试模板",
            "fields": [{"name": "owner", "label": "负责人", "type": "text", "required": True,
                        "constraints": {"max_len": 30}}],
        }
        self.conn.execute(
            "INSERT INTO field_template_versions(template_id,version,definition_json,status,action,created_at) "
            "VALUES(?,1,?,'active','publish',?)",
            (tid, json.dumps(definition, ensure_ascii=False, sort_keys=True), TS))
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
            "VALUES('record',?,'active',1,?,?)", (self.group, TS, TS))
        oid = int(cur.lastrowid)
        values = json.dumps({"owner": "合成负责人"}, ensure_ascii=False, sort_keys=True)
        self.conn.execute(
            "INSERT INTO records(object_id,scope_id,template_id,template_version,title,summary,values_json) "
            "VALUES(?,?,?,1,'合成记录','合成摘要',?)", (oid, self.group, tid, values))
        return oid

    def _message(self, uid, *, group=None):
        self.conn.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
            "VALUES(?,?,'wx_sender','甲','text','合成原话',1000,?)",
            (uid, self.group if group is None else group, TS))

    def _source_row(self, object_id, uid, *, role="evidence", order=0):
        self.conn.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) "
            "VALUES(?,?,?,?,?)", (object_id, uid, role, order, TS))

    def _alias_row(self, target_id, alias, *, scope_id=None):
        cur = self.conn.execute(
            "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at) VALUES(?,?,?,?,?)",
            (self.group if scope_id is None else scope_id, alias, target_id, TS, TS))
        return int(cur.lastrowid)

    def _link_row(self, src_id, dst_id, relation="related_to"):
        cur = self.conn.execute(
            "INSERT INTO links(src_object_id,relation,dst_object_id,created_at) VALUES(?,?,?,?)",
            (src_id, relation, dst_id, TS))
        return int(cur.lastrowid)

    def test_safe_summary_run_binding_and_preview_outside_short_transaction(self):
        self._manual_run("run-safe")
        before_counts = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        before_tables = self._table_names()
        checks = []

        def recheck():
            checks.append(self.conn.in_transaction)
            return True

        original_trial = reorg_trial.run_trial
        seen = {}

        def trial_spy(*args, **kwargs):
            seen["world_in_transaction"] = args[0].in_transaction
            seen["index_in_transaction"] = args[1].in_transaction
            return original_trial(*args, **kwargs)

        with patch.object(reorg_trial, "run_trial", side_effect=trial_spy):
            out = self._call(self._arguments(), run_id="run-safe", recheck=recheck)
        self.assertIs(out.get("ok"), True, out)
        self.assertIs(seen.get("world_in_transaction"), False, seen)
        self.assertIs(seen.get("index_in_transaction"), False, seen)
        self.assertIn(False, checks, "预演前须在事务外重验")
        self.assertIn(True, checks, "保存前须在短写事务内重验")

        data = out["data"]
        self.assertEqual(set(data), {"draft_id", "created", "status", "revision", "summary", "trial", "notice"})
        self.assertIs(data["created"], True)
        self.assertEqual((data["status"], data["revision"]), ("draft", 1))
        self.assertIsInstance(data["notice"], str)
        self.assertTrue(data["notice"].strip())
        row = self.conn.execute("SELECT id,created_by,status FROM reorg_changesets").fetchone()
        self.assertEqual((int(row["id"]), row["created_by"], row["status"]), (data["draft_id"], "run-safe", "draft"))

        safe_summary = data["summary"]
        self.assertEqual(safe_summary["operations"], 1)
        self.assertEqual(safe_summary["fields_resolved"], 2)
        self.assertTrue(all(type(v) is int and v >= 0 for v in safe_summary.values()))
        trial = data["trial"]
        self.assertEqual(set(trial), {"status", "executed", "passed", "reason_code", "summary", "question_count"})
        self.assertEqual((trial["status"], trial["executed"], trial["passed"]), ("benefited", True, True))
        self.assertEqual((trial["question_count"], trial["summary"]["scored"], trial["summary"]["improved"]), (1, 1, 1))
        forbidden = {"questions", "cases", "object_id", "object_ids", "target_object_ids",
                     "before_object_ids", "after_object_ids", "alias_id", "link_id", "msg_uid",
                     "plan", "preview", "impact", "retain", "absorb", "result_json"}
        self.assertTrue(forbidden.isdisjoint(self._walk_keys(data)), self._walk_keys(data) & forbidden)
        blob = json.dumps(data, ensure_ascii=False, sort_keys=True)
        self.assertNotIn("新摘要", blob)
        self.assertNotIn("合成原话", blob)
        self.assertEqual(self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events"),
                         dict(before_counts, reorg_changesets=before_counts["reorg_changesets"] + 1))
        self.assertEqual(self._table_names(), before_tables, "适配器不得创建新表")

    def test_post_preview_recheck_auth_and_run_loss_abort_without_draft(self):
        arguments = self._arguments()
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")

        self._manual_run("run-deny")
        calls = []

        def deny_on_second():
            calls.append(self.conn.in_transaction)
            return len(calls) < 2

        denied = self._call(arguments, run_id="run-deny", recheck=deny_on_second)
        self._assert_rejected(denied, before)
        self.assertEqual(denied.get("code"), "recheck_denied")
        self.assertGreaterEqual(len(calls), 2)

        self._manual_run("run-auth-loss")
        auth_calls = []

        def revoke_account_inside():
            auth_calls.append(self.conn.in_transaction)
            if len(auth_calls) == 2:
                self.conn.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
            return True

        revoked = self._call(arguments, run_id="run-auth-loss", recheck=revoke_account_inside)
        self._assert_rejected(revoked, before)
        self.assertEqual(revoked.get("code"), "scope_denied")
        self.assertGreaterEqual(len(auth_calls), 2)
        self.assertEqual(self.conn.execute("SELECT enabled FROM accounts WHERE scope_id=?", (self.acct,)).fetchone()[0], 1)

        self._manual_run("run-cancel-race")
        run_calls = []

        def finish_run_inside():
            run_calls.append(self.conn.in_transaction)
            if len(run_calls) == 2:
                self.conn.execute("UPDATE curator_runs SET status='completed' WHERE run_id=?", ("run-cancel-race",))
            return True

        cancelled = self._call(arguments, run_id="run-cancel-race", recheck=finish_run_inside)
        self._assert_rejected(cancelled, before)
        self.assertEqual(cancelled.get("code"), "run_denied")
        self.assertGreaterEqual(len(run_calls), 2)
        self.assertEqual(self.conn.execute("SELECT status FROM curator_runs WHERE run_id=?", ("run-cancel-race",)).fetchone()[0], "running")

    def test_object_version_change_during_trial_aborts_without_draft(self):
        self._manual_run("run-version-race")
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        original_trial = reorg_trial.run_trial
        seen = {"changed": False}

        def trial_then_change(*args, **kwargs):
            result = original_trial(*args, **kwargs)
            if not seen["changed"]:
                other = db.connect(self.tmp / "world.db")
                try:
                    other.execute("UPDATE entities SET summary=? WHERE object_id=?", ("试查期间并发修改", self.absorb))
                    other.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.absorb,))
                finally:
                    other.close()
                seen["changed"] = True
            return result

        with patch.object(reorg_trial, "run_trial", side_effect=trial_then_change):
            out = self._call(self._arguments(), run_id="run-version-race")
        self._assert_rejected(out, before)
        self.assertEqual(out.get("code"), "version_conflict")
        self.assertTrue(seen["changed"])
        self.assertEqual(self.conn.execute("SELECT version FROM objects WHERE id=?", (self.absorb,)).fetchone()[0], 2)

    def test_destination_change_after_preview_aborts_and_rolls_back(self):
        self._manual_run("run-dest-race")
        alias_id = self._alias_row(self.absorb, "试查时变更的别名")
        arguments = self._arguments()
        arguments["destinations"]["aliases"] = [{"alias_id": alias_id, "to": "retain"}]
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        calls = []

        def remove_alias_inside():
            calls.append(self.conn.in_transaction)
            if len(calls) == 2:
                self.conn.execute("DELETE FROM aliases WHERE id=?", (alias_id,))
            return True

        out = self._call(arguments, run_id="run-dest-race", recheck=remove_alias_inside)
        self._assert_rejected(out, before)
        self.assertIs(out.get("ok"), False)
        self.assertGreaterEqual(len(calls), 2)
        self.assertIs(calls[1], True)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM aliases WHERE id=?", (alias_id,)).fetchone()[0], 1)

    def test_different_questions_conflict_and_consumed_draft_not_reused(self):
        self._manual_run("run-question")
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        first = self._call(self._arguments(), run_id="run-question")
        self.assertIs(first.get("ok"), True, first)
        self.assertIs(first["data"]["created"], True)
        draft_id = first["data"]["draft_id"]

        other_questions = self._arguments()
        other_questions["questions"] = ["完全不同的问题"]
        conflict = self._call(other_questions, run_id="run-question")
        self.assertIs(conflict.get("ok"), False, conflict)
        self.assertEqual(conflict.get("code"), "questions_conflict")
        self.assertEqual(self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events"),
                         dict(before, reorg_changesets=before["reorg_changesets"] + 1))
        stored = self.conn.execute("SELECT preview_json FROM reorg_changesets WHERE id=?", (draft_id,)).fetchone()[0]
        self.assertEqual(json.loads(stored)["trial"]["questions"], ["新摘要"])

        reorg_store.abandon_draft(self.conn, self.scope, draft_id, expected_revision=1, actor_id="drafter")
        replay = self._call(self._arguments(), run_id="run-question")
        self.assertIs(replay.get("ok"), False, replay)
        self.assertEqual(replay.get("code"), "draft_consumed")
        self.assertEqual(self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events"),
                         dict(before, reorg_changesets=before["reorg_changesets"] + 1))
        state = self.conn.execute("SELECT status,revision FROM reorg_changesets WHERE id=?", (draft_id,)).fetchone()
        self.assertEqual((state["status"], state["revision"]), ("abandoned", 2))

    def test_scoped_source_alias_link_destinations_map_and_keep_formal_rows(self):
        self._manual_run("run-dests-ok")
        related = self._entity("关联流程", "关联摘要")
        self._message("src-shared")
        self._source_row(self.absorb, "src-shared", order=0)
        self._source_row(self.keep, "src-shared", order=1)
        alias_id = self._alias_row(self.absorb, "并入别名")
        link_peer = self._link_row(self.absorb, related, "related_to")
        parent = self._work()
        chapter = self._chapter(parent)
        link_chapter = self._link_row(self.absorb, chapter, "related_to")
        record = self._record()
        link_record = self._link_row(self.absorb, record, "related_to")
        arguments = self._arguments()
        arguments["destinations"] = {
            "fields": {"canonical_name": "retain", "summary": "absorb"},
            "sources": [{"msg_uid": "src-shared", "source_role": "evidence", "to": "retain"}],
            "aliases": [{"alias_id": alias_id, "to": "retain"}],
            "links": [{"link_id": link_peer, "to": "retain"},
                      {"link_id": link_chapter, "to": "retain"},
                      {"link_id": link_record, "to": "retain"}],
        }
        versions = {self.keep: 1, self.absorb: 1, related: 1, parent: 1, chapter: 1, record: 1}
        out = self._call(arguments, run_id="run-dests-ok", object_versions=versions)
        self.assertIs(out.get("ok"), True, out)
        self.assertIs(out["data"]["created"], True)
        row = self.conn.execute("SELECT plan_json,preview_json FROM reorg_changesets").fetchone()
        op = json.loads(row["plan_json"])["operations"][0]
        self.assertEqual(op["source_resolutions"],
                         [{"msg_uid": "src-shared", "source_role": "evidence", "strategy": "keep_target"}])
        self.assertEqual(op["alias_resolutions"], [{"alias_id": alias_id, "action": "move"}])
        self.assertEqual(op["link_resolutions"],
                         [{"link_id": link_peer, "action": "redirect"},
                          {"link_id": link_chapter, "action": "redirect"},
                          {"link_id": link_record, "action": "redirect"}])
        preview = json.loads(row["preview_json"])
        self.assertIs(preview["ready"], True, preview)
        self.assertEqual(preview["trial"]["status"], "benefited")
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (alias_id,)).fetchone()[0], self.absorb)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM links WHERE src_object_id=? AND id IN (?,?,?)",
                                         (self.absorb, link_peer, link_chapter, link_record)).fetchone()[0], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM object_sources WHERE msg_uid='src-shared'").fetchone()[0], 2)

    def test_destination_rows_must_belong_to_absorb_and_scoped_visible_peers(self):
        self._manual_run("run-dests-bad")
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        other_group = self._other_group()

        self._message("foreign-source", group=other_group)
        self._source_row(self.absorb, "foreign-source")
        self._message("retain-only-source")
        self._source_row(self.keep, "retain-only-source")
        foreign_alias = self._alias_row(self.absorb, "别群别名", scope_id=other_group)
        retain_alias = self._alias_row(self.keep, "保留对象别名")

        foreign_peer = self._entity_in_group(other_group, "别群对端", "别群")
        global_peer = self._entity_in_group(self.gid, "全局对端", "全局")
        unread_peer = self._entity("未读对端", "未读")
        other_acct = self._other_account()
        bad_record = self._record(template_account=other_acct)
        archived_parent = self._work(status="archived")
        bad_chapter = self._chapter(archived_parent)
        archived_peer = self._entity("已归档对端", "已归档")
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (archived_peer,))

        cross_link = self._link_row(self.absorb, foreign_peer)
        global_link = self._link_row(self.absorb, global_peer)
        unread_link = self._link_row(self.absorb, unread_peer)
        record_link = self._link_row(self.absorb, bad_record)
        chapter_link = self._link_row(self.absorb, bad_chapter)
        archived_link = self._link_row(self.absorb, archived_peer)
        base_versions = {self.keep: 1, self.absorb: 1}

        def case(sources=None, aliases=None, links=None):
            args = self._arguments()
            args["destinations"] = {"fields": {"canonical_name": "retain", "summary": "absorb"}}
            if sources is not None:
                args["destinations"]["sources"] = sources
            if aliases is not None:
                args["destinations"]["aliases"] = aliases
            if links is not None:
                args["destinations"]["links"] = links
            return args

        cases = [
            ("foreign_source", case(sources=[{"msg_uid": "foreign-source", "to": "retain"}]), base_versions),
            ("source_not_absorb", case(sources=[{"msg_uid": "retain-only-source", "to": "retain"}]), base_versions),
            ("foreign_alias", case(aliases=[{"alias_id": foreign_alias, "to": "retain"}]), base_versions),
            ("alias_not_absorb", case(aliases=[{"alias_id": retain_alias, "to": "retain"}]), base_versions),
            ("cross_group_link", case(links=[{"link_id": cross_link, "to": "retain"}]),
             {**base_versions, foreign_peer: 1}),
            ("global_link", case(links=[{"link_id": global_link, "to": "retain"}]),
             {**base_versions, global_peer: 1}),
            ("unread_peer_link", case(links=[{"link_id": unread_link, "to": "retain"}]), base_versions),
            ("wrong_template_account", case(links=[{"link_id": record_link, "to": "retain"}]),
             {**base_versions, bad_record: 1}),
            ("archived_parent_chapter", case(links=[{"link_id": chapter_link, "to": "retain"}]),
             {**base_versions, bad_chapter: 1, archived_parent: 1}),
            ("archived_peer", case(links=[{"link_id": archived_link, "to": "retain"}]),
             {**base_versions, archived_peer: 1}),
        ]
        for name, arguments, versions in cases:
            with self.subTest(case=name):
                out = self._call(arguments, run_id="run-dests-bad", object_versions=versions)
                self._assert_rejected(out, before)

    def test_trial_outcomes_are_distinct_and_safe_without_raw_text_or_paths(self):
        self._manual_run("run-outcomes")
        no_questions = self._arguments()
        no_questions["title"] = "未评分合并计划"
        del no_questions["questions"]
        first = self._call(no_questions, run_id="run-outcomes")
        self.assertIs(first.get("ok"), True, first)

        failed_raw = {"status": "failed", "executed": True, "passed": None,
                      "reason_code": "trial_retrieval_failed",
                      "reason": "SECRET_PATH /tmp/private/world.db 合成原话",
                      "questions": ["隐藏问题失败"], "target_object_ids": [self.keep],
                      "cases": [{"question": "隐藏问题失败", "change": "regressed"}]}
        failed_args = self._arguments()
        failed_args["title"] = "失败试查合并计划"
        failed_args["questions"] = ["隐藏问题失败"]
        with patch.object(reorg_trial, "run_trial", return_value=failed_raw):
            second = self._call(failed_args, run_id="run-outcomes")
        self.assertIs(second.get("ok"), True, second)

        unknown_raw = {"status": "surprising_status", "executed": True, "passed": None,
                       "reason_code": "../../secret", "reason": "SECRET_PATH /tmp/x",
                       "questions": ["未知问题机密"], "target_object_ids": [self.absorb],
                       "summary": {"scored": 9, "improved": 9},
                       "cases": [{"question": "未知问题机密", "change": "regressed"}]}
        unknown_args = self._arguments()
        unknown_args["title"] = "未知状态合并计划"
        unknown_args["questions"] = ["未知问题机密"]
        with patch.object(reorg_trial, "run_trial", return_value=unknown_raw):
            third = self._call(unknown_args, run_id="run-outcomes")
        self.assertIs(third.get("ok"), True, third)

        first_trial, second_trial, third_trial = (
            first["data"]["trial"], second["data"]["trial"], third["data"]["trial"])
        self.assertEqual((first_trial["status"], first_trial["executed"], first_trial["passed"]),
                         ("not_scored", False, None))
        self.assertEqual(first_trial["summary"]["scored"], 0)
        self.assertEqual((second_trial["status"], second_trial["executed"], second_trial["passed"]),
                         ("failed", True, None))
        self.assertEqual(second_trial["reason_code"], "trial_retrieval_failed")
        self.assertIsNone(second_trial["summary"])
        self.assertEqual((third_trial["status"], third_trial["executed"], third_trial["passed"]),
                         ("unknown", True, None))
        self.assertEqual(third_trial["reason_code"], "unknown_trial_status")
        self.assertIsNone(third_trial["summary"])
        self.assertEqual((first_trial["question_count"], second_trial["question_count"], third_trial["question_count"]), (0, 1, 1))
        self.assertEqual(len({first_trial["status"], second_trial["status"], third_trial["status"]}), 3)

        blob = json.dumps([first, second, third], ensure_ascii=False, sort_keys=True)
        for forbidden_text in ("隐藏问题失败", "未知问题机密", "SECRET_PATH", "/tmp/", "合成原话",
                               "surprising_status", "../../secret"):
            self.assertNotIn(forbidden_text, blob)
        forbidden_keys = {"questions", "cases", "object_id", "object_ids", "target_object_ids",
                          "alias_id", "link_id", "msg_uid", "plan", "preview", "impact"}
        self.assertTrue(forbidden_keys.isdisjoint(self._walk_keys([first, second, third])))

    def test_rejects_plan_scope_and_inline_target_version_arguments(self):
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        cases = []
        plan_injection = self._arguments()
        plan_injection["plan"] = {"operations": []}
        cases.append(plan_injection)
        operations_injection = self._arguments()
        operations_injection["operations"] = []
        cases.append(operations_injection)
        scope_injection = self._arguments()
        scope_injection["scope_set"] = self.scope
        cases.append(scope_injection)
        versions_injection = self._arguments()
        versions_injection["object_versions"] = {self.keep: 1, self.absorb: 1}
        cases.append(versions_injection)
        nested_retain = self._arguments()
        nested_retain["merge"] = {"retain": {"object_id": self.keep, "expected_version": 1}, "absorb": self.absorb}
        cases.append(nested_retain)
        nested_absorb = self._arguments()
        nested_absorb["merge"] = {"retain": self.keep, "absorb": {"object_id": self.absorb, "expected_version": 1}}
        cases.append(nested_absorb)
        for index, arguments in enumerate(cases):
            with self.subTest(case=index):
                out = self._call(arguments, run_id="run-injection")
                self._assert_rejected(out, before)

    def test_reorg_error_text_with_paths_or_original_words_is_not_echoed(self):
        self._manual_run("run-error-text")
        before = self._counts("reorg_changesets", "proposals", "audit_logs", "outbox_events")
        raw_message = "SECRET_PATH /tmp/private/world.db 合成原话"
        error = rz_error = None
        from wxbot_studio.ontology import reorganization as reorg_engine
        error = reorg_engine.ReorgError(raw_message, code="invalid_plan")
        with patch.object(reorg_engine, "preview", side_effect=error):
            out = self._call(self._arguments(), run_id="run-error-text")
        self._assert_rejected(out, before)
        self.assertEqual(out.get("code"), "invalid_plan")
        blob = json.dumps(out, ensure_ascii=False, sort_keys=True)
        for secret in ("SECRET_PATH", "/tmp/", "合成原话"):
            self.assertNotIn(secret, blob)
        self.assertTrue(out.get("message"))
if __name__ == "__main__":
    unittest.main()
