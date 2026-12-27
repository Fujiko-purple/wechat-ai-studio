"""R5/R7 人工治理 Agent 重组草稿：真实 agent.run + 假模型 + 已读 get_object_detail 登记。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_agent_programs as _agent_fixtures
from wxbot_studio.curator import agent, agent_programs, reorg_tools, tools_read
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_reorg

_UNSET = object()
NOW_MS = 1797811200000
TS = "2026-12-21T00:00:00Z"
CANON_KEEP = "保留实体_RAW_CANON_NAME_MARKER_314159"
CANON_ABSORB = "并入实体_RAW_CANON_NAME_MARKER_271828"
SUMMARY_ABSORB = "新摘要"
DETAIL_MARKER = "RAW_DETAIL_CONTENT_MARKER_173205"
UID_MARKER = "RAW_MESSAGE_UID_TRACE_MARKER_223606"
CONTENT_MARKER = "RAW_MESSAGE_CONTENT_TRACE_MARKER_264575"
TITLE_MARKER = "RAW_TITLE_MARKER_161803"
RATIONALE_MARKER = "RAW_RATIONALE_MARKER_141421"
QUESTION_MARKER = "RAW_QUESTION_TRACE_MARKER_244948"
PATH_MARKER = "C:/private/secret/index.db"


@contextmanager
def _env():
    with _agent_fixtures._env() as base:
        index = db.connect(base.path.parent / "index.db")
        schema_index.init(index)
        schema_reorg.install_schema(base.conn)
        env = SimpleNamespace(**vars(base), index=index)
        try:
            yield env
        finally:
            index.close()


def _add_entity(env, name, summary, *, detail=""):
    cur = env.conn.execute(
        "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
        "VALUES('entity',?,'active',1,?,?)", (env.group, TS, TS))
    oid = int(cur.lastrowid)
    env.conn.execute(
        "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary,detail) "
        "VALUES(?,?,?,?,?,?,?)", (oid, env.group, name, "procedure", "研发", summary, detail))
    return oid


def _index_objects(env):
    for item in indexer.list_objects(env.conn):
        header, body = indexer.compose_object_text(item["object_type"], item)
        indexer.write_object_chunks(
            env.index, object_id=item["object_id"], scope_id=item["scope_id"],
            header=header, body=body, source_version=item["source_version"],
        )
    env.index.execute("PRAGMA query_only=ON")


def _add_source(env, object_id):
    env.conn.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (UID_MARKER, env.group, "wx_sender", "甲", "text", CONTENT_MARKER, 1000, TS))
    env.conn.execute(
        "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) "
        "VALUES(?,?,'evidence',0,?)", (object_id, UID_MARKER, TS))


def _objects(env):
    shared_detail = "共同档案_" + DETAIL_MARKER
    keep = _add_entity(env, CANON_KEEP, "旧摘要", detail=shared_detail)
    absorb = _add_entity(env, CANON_ABSORB, SUMMARY_ABSORB, detail=shared_detail)
    _add_source(env, keep)
    _index_objects(env)
    return keep, absorb


def _reorg_args(keep, absorb):
    return {
        "title": "合并重复流程_" + TITLE_MARKER,
        "rationale": "两份流程重复_" + RATIONALE_MARKER,
        "merge": {"retain": keep, "absorb": absorb},
        "destinations": {"fields": {"canonical_name": "retain", "summary": "absorb"}},
        "questions": ["新摘要", "另一问_" + QUESTION_MARKER],
    }


def _detail(object_id):
    return _agent_fixtures._tool("get_object_detail", object_id=object_id)


def _reorg(keep, absorb):
    return _agent_fixtures._tool("propose_reorganization", **_reorg_args(keep, absorb))


def _run_agent(env, script, *, run_id, index=_UNSET, **overrides):
    llm = _agent_fixtures.FakeLLM(script)
    params = dict(
        scope_set=env.scope, trigger="manual", group_scope_id=env.group,
        time_range=(500, 5000), llm=llm, run_id=run_id, now_ms=NOW_MS,
        task_description="人工治理重组草稿专项",
    )
    if index is not _UNSET:
        params["index"] = index
    params.update(overrides)
    result = agent.run(env.conn, **params)
    return result, llm


class AgentReorgToolsTests(unittest.TestCase):
    def test_manual_agent_reads_full_details_then_saves_only_draft_with_safe_trace(self):
        with _env() as env:
            keep, absorb = _objects(env)
            run_id = "run-agent-reorg-ok"
            script = [_detail(keep), _detail(absorb), _reorg(keep, absorb), _agent_fixtures._done("完成")]
            result, llm = _run_agent(env, script, run_id=run_id, index=env.index)
            self.assertEqual(result.status, "completed", (result.reason, result.steps))
            self.assertIn("propose_reorganization", llm.calls[0][0]["content"])
            names = [s.get("tool_name") or s["phase"] for s in result.steps]
            self.assertEqual(names, ["get_object_detail", "get_object_detail", "propose_reorganization", "done"])
            self.assertTrue(all(s["ok"] for s in result.steps[:3]), result.steps)

            payload_after_reorg = llm.calls[3][-1]["content"]
            self.assertIn("draft_id", payload_after_reorg)
            self.assertIn("benefited", payload_after_reorg)
            for marker in (TITLE_MARKER, RATIONALE_MARKER, QUESTION_MARKER, UID_MARKER, DETAIL_MARKER):
                self.assertNotIn(marker, payload_after_reorg)

            trace = env.conn.execute(
                "SELECT status,steps_json,usage_json,summary FROM curator_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            self.assertEqual(trace["status"], "completed")
            self.assertEqual(json.loads(trace["steps_json"]), result.steps)
            trace_blob = json.dumps({
                "steps": result.steps, "usage": result.usage, "summary": result.summary,
                "steps_json": trace["steps_json"], "usage_json": trace["usage_json"],
                "trace_summary": trace["summary"],
            }, ensure_ascii=False, sort_keys=True)
            for marker in (TITLE_MARKER, RATIONALE_MARKER, QUESTION_MARKER, UID_MARKER,
                           CONTENT_MARKER, DETAIL_MARKER, "RAW_CANON_NAME_MARKER", PATH_MARKER):
                self.assertNotIn(marker, trace_blob)

            self.assertEqual(result.proposal_ids, [])
            drafts = env.conn.execute(
                "SELECT id,status,action_type,created_by,revision,proposal_id,submitted_at,preview_json "
                "FROM reorg_changesets"
            ).fetchall()
            self.assertEqual(len(drafts), 1, drafts)
            draft = drafts[0]
            self.assertEqual((draft["status"], draft["action_type"], draft["revision"]),
                             ("draft", "apply_reorganization", 1))
            self.assertEqual(draft["created_by"], run_id)
            self.assertIsNone(draft["proposal_id"])
            self.assertIsNone(draft["submitted_at"])
            preview = json.loads(draft["preview_json"])
            self.assertIs(preview["ready"], True)
            self.assertEqual(preview["trial"]["status"], "benefited")
            self.assertEqual(preview["trial"]["questions"], ["新摘要", "另一问_" + QUESTION_MARKER])
            for table in ("proposals", "audit_logs", "outbox_events"):
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)

            formal = env.conn.execute(
                "SELECT status,version FROM objects WHERE id IN (?,?) ORDER BY id", (keep, absorb)
            ).fetchall()
            self.assertEqual([(r["status"], r["version"]) for r in formal], [("active", 1), ("active", 1)])
            rows = env.conn.execute(
                "SELECT object_id,canonical_name,summary FROM entities WHERE object_id IN (?,?) ORDER BY object_id",
                (keep, absorb),
            ).fetchall()
            self.assertEqual([(r["canonical_name"], r["summary"]) for r in rows],
                             [(CANON_KEEP, "旧摘要"), (CANON_ABSORB, SUMMARY_ABSORB)])

    def test_tool_hidden_without_server_index_or_outside_manual_authorized_session(self):
        with self.subTest(case="manual_index_omitted"), _env() as env:
            script = [_agent_fixtures._tool("propose_reorganization", **_reorg_args(1, 2)),
                      _agent_fixtures._done()]
            result, llm = _run_agent(env, script, run_id="run-agent-no-index")
            self.assertEqual(result.status, "completed", result.steps)
            system = llm.calls[0][0]["content"]
            self.assertNotIn("propose_reorganization", system)
            self.assertIn("run_program", system, "旧调用兼容：人工授权会话的原程序工具仍在")
            self.assertFalse(result.steps[0]["ok"])
            self.assertEqual(result.steps[0]["code"], "reorg_not_available")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)



        for trigger in ("daily", "scheduled"):
            with self.subTest(case=trigger), _env() as env:
                script = [_agent_fixtures._tool("propose_reorganization", **_reorg_args(1, 2)),
                          _agent_fixtures._done()]
                result, llm = _run_agent(env, script, run_id="run-auto-" + trigger,
                                         index=env.index, trigger=trigger)
                self.assertEqual(result.status, "completed", result.steps)
                system = llm.calls[0][0]["content"]
                self.assertNotIn("propose_reorganization", system)
                self.assertNotIn("run_program", system)
                self.assertFalse(result.steps[0]["ok"])
                self.assertEqual(result.steps[0]["code"], "reorg_not_available")
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

        with self.subTest(case="inactive_authorization"), _env() as env:
            env.conn.execute("UPDATE account_groups SET state='inactive'")
            script = [_agent_fixtures._tool("propose_reorganization", **_reorg_args(1, 2)),
                      _agent_fixtures._done()]
            result, llm = _run_agent(env, script, run_id="run-agent-inactive", index=env.index)
            self.assertEqual(result.status, "completed", result.steps)
            self.assertNotIn("propose_reorganization", llm.calls[0][0]["content"])
            self.assertEqual(result.steps[0]["code"], "reorg_not_available")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

    def test_detail_registry_is_run_scoped_and_unread_objects_reject_without_write(self):
        with _env() as env:
            keep, absorb = _objects(env)
            warm, _ = _run_agent(
                env, [_detail(keep), _detail(absorb), _agent_fixtures._done()],
                run_id="run-registry-warm", index=env.index,
            )
            self.assertEqual(warm.status, "completed", warm.steps)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)
            result, _llm = _run_agent(
                env, [_reorg(keep, absorb), _agent_fixtures._done()],
                run_id="run-registry-new", index=env.index,
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertFalse(result.steps[0]["ok"])
            self.assertEqual(result.steps[0]["code"], "object_unread")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)

        with self.subTest(case="same_run_without_detail"), _env() as env:
            keep, absorb = _objects(env)
            result, _llm = _run_agent(
                env, [_reorg(keep, absorb), _agent_fixtures._done()],
                run_id="run-unread-direct", index=env.index,
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertEqual(result.steps[0]["code"], "object_unread")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

    def test_changed_version_after_full_detail_is_rejected_without_draft(self):
        with _env() as env:
            keep, absorb = _objects(env)
            arguments = _reorg_args(keep, absorb)

            def mutate_then_propose(_messages):
                env.conn.execute("UPDATE entities SET summary=? WHERE object_id=?",
                                 ("变更后的新摘要", absorb))
                env.conn.execute("UPDATE objects SET version=version+1 WHERE id=?", (absorb,))
                return _agent_fixtures._tool("propose_reorganization", **arguments)

            result, _llm = _run_agent(
                env, [_detail(keep), _detail(absorb), mutate_then_propose, _agent_fixtures._done()],
                run_id="run-version-change", index=env.index,
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertEqual([s["ok"] for s in result.steps[:3]], [True, True, False], result.steps)
            self.assertEqual(result.steps[2]["code"], "version_conflict")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)

    def test_truncated_or_unfit_detail_is_not_registered_and_cannot_form_draft(self):
        with self.subTest(case="field_truncated_chars"), _env() as env:
            keep = _add_entity(env, CANON_KEEP, "旧摘要", detail="保留档案_" + DETAIL_MARKER)
            absorb = _add_entity(env, CANON_ABSORB, SUMMARY_ABSORB,
                                 detail="长" * (tools_read.DETAIL_TEXT_CHARS + 100) + DETAIL_MARKER)
            _index_objects(env)
            result, _llm = _run_agent(
                env, [_detail(keep), _detail(absorb), _reorg(keep, absorb), _agent_fixtures._done()],
                run_id="run-detail-chars", index=env.index,
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertEqual([s["ok"] for s in result.steps[:3]], [True, True, False], result.steps)
            self.assertEqual(result.steps[2]["code"], "object_unread")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

        with self.subTest(case="result_clipped_by_budget"), _env() as env:
            keep, absorb = _objects(env)
            result, _llm = _run_agent(
                env, [_detail(keep), _detail(absorb), _reorg(keep, absorb), _agent_fixtures._done()],
                run_id="run-detail-clipped", index=env.index,
                config=agent.CuratorConfig(max_result_chars=200),
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertEqual(result.steps[2]["code"], "object_unread")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

        with self.subTest(case="list_truncated"), _env() as env:
            keep, absorb = _objects(env)
            for order in range(tools_read.DETAIL_LIST_LIMIT + 1):
                env.conn.execute(
                    "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (env.group, "截断别名_" + str(order), keep, TS, TS),
                )
            result, _llm = _run_agent(
                env, [_detail(keep), _detail(absorb), _reorg(keep, absorb), _agent_fixtures._done()],
                run_id="run-detail-list-truncated", index=env.index,
            )
            self.assertEqual(result.status, "completed", result.steps)
            self.assertEqual(result.steps[2]["code"], "object_unread")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

    def test_reorg_tool_arguments_cannot_supply_index_versions_scope_or_plan(self):
        with _env() as env:
            keep, absorb = _objects(env)
            base = _reorg_args(keep, absorb)
            with_versions = copy.deepcopy(base)
            with_versions["object_versions"] = {str(keep): 1, str(absorb): 1}
            with_scope = copy.deepcopy(base)
            with_scope["scope_set"] = {"account_scope_id": env.acct, "group_scope_id": env.group}
            with_index = copy.deepcopy(base)
            with_index["index"] = PATH_MARKER
            with_inline_version = copy.deepcopy(base)
            with_inline_version["merge"] = {
                "retain": {"object_id": keep, "expected_version": 1}, "absorb": absorb,
            }
            script = [
                _detail(keep), _detail(absorb),
                _agent_fixtures._tool("propose_reorganization", **with_versions),
                _agent_fixtures._tool("propose_reorganization", **with_scope),
                _agent_fixtures._tool("propose_reorganization", **with_index),
                _agent_fixtures._tool("propose_reorganization", **with_inline_version),
                _agent_fixtures._done(),
            ]
            run_id = "run-arg-injection"
            result, _llm = _run_agent(env, script, run_id=run_id, index=env.index)
            self.assertEqual(result.status, "completed", result.steps)
            calls = [s for s in result.steps if s.get("tool_name") == "propose_reorganization"]
            self.assertEqual(len(calls), 4)
            self.assertTrue(all(not s["ok"] and s["code"] == "invalid_arguments" for s in calls), calls)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
            trace = env.conn.execute(
                "SELECT steps_json,usage_json,summary FROM curator_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            blob = json.dumps({
                "steps": result.steps, "usage": result.usage, "summary": result.summary,
                "steps_json": trace["steps_json"], "usage_json": trace["usage_json"],
                "trace_summary": trace["summary"],
            }, ensure_ascii=False, sort_keys=True)
            for marker in (TITLE_MARKER, RATIONALE_MARKER, QUESTION_MARKER, PATH_MARKER,
                           UID_MARKER, CONTENT_MARKER, DETAIL_MARKER, "RAW_CANON_NAME_MARKER"):
                self.assertNotIn(marker, blob)

    def test_authorization_loss_during_detail_observation_or_reorg_save_aborts_run(self):
        with self.subTest(case="revoke_after_detail_read"), _env() as env:
            keep, _absorb = _objects(env)
            original_call = tools_read.call_tool

            def call_then_revoke(conn, name, arguments, *, scope_set):
                result = original_call(conn, name, arguments, scope_set=scope_set)
                if name == "get_object_detail" and isinstance(result, dict) and result.get("ok") is True:
                    env.conn.execute(
                        "UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                        (env.acct, env.group),
                    )
                return result

            script = [_detail(keep), lambda _messages: (_ for _ in ()).throw(
                AssertionError("model called after authorization_revoked"))]
            with patch.object(tools_read, "call_tool", call_then_revoke):
                result, llm = _run_agent(env, script, run_id="run-auth-detail", index=env.index)
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, agent_programs.AUTH_ABORT_CODE)
            self.assertEqual(len(llm.calls), 1)
            self.assertEqual(result.steps[0]["tool_name"], "get_object_detail")
            self.assertFalse(result.steps[0]["ok"])
            self.assertEqual(result.steps[0]["code"], agent_programs.AUTH_ABORT_CODE)
            self.assertEqual(result.steps[-1]["phase"], "error")
            self.assertEqual(result.steps[-1]["code"], agent_programs.AUTH_ABORT_CODE)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)

        with self.subTest(case="revoke_during_reorg_trial_before_save"), _env() as env:
            keep, absorb = _objects(env)
            original_trial = reorg_tools.reorg_trial.run_trial
            changed = {"done": False}

            def trial_then_revoke(*args, **kwargs):
                trial = original_trial(*args, **kwargs)
                if not changed["done"]:
                    env.conn.execute(
                        "UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                        (env.acct, env.group),
                    )
                    changed["done"] = True
                return trial

            script = [_detail(keep), _detail(absorb), _reorg(keep, absorb),
                      lambda _messages: (_ for _ in ()).throw(
                          AssertionError("model called after authorization_revoked"))]
            with patch.object(reorg_tools.reorg_trial, "run_trial", side_effect=trial_then_revoke):
                result, llm = _run_agent(env, script, run_id="run-auth-reorg", index=env.index)
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, agent_programs.AUTH_ABORT_CODE)
            self.assertEqual(len(llm.calls), 3)
            self.assertEqual(result.steps[2]["tool_name"], "propose_reorganization")
            self.assertFalse(result.steps[2]["ok"])
            self.assertEqual(result.steps[2]["code"], agent_programs.AUTH_ABORT_CODE)
            self.assertEqual(result.steps[-1]["phase"], "error")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
            self.assertNotIn(agent_programs.AUTH_ABORT_CODE, json.dumps(llm.calls, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
