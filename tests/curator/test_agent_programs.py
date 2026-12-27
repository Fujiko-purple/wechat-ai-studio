"""R5 · curator.agent 人工触发 run_program 接口/拒绝回归（合成磁盘库+假模型+真实内置程序）。"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

try:
    from wxbot_studio.curator import agent_programs
    _IMPORT_ERROR: BaseException | None = None
except Exception as exc:
    agent_programs = None
    _IMPORT_ERROR = exc

from wxbot_studio.curator import (
    agent, classification_tools, program_dispatch, program_ledger, tools_read,
)
from wxbot_studio.curator.program_ledger import ProgramReceiptStore
from wxbot_studio.curator.programs import canonical_json, sha256_text
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world, worklog

TS = "2026-12-21T00:00:00Z"
NOW_MS = 1797811200000
RUN = "run-agent-program-test"
PROGRAM = "content.fingerprint"
VERSION = "1.0.0"
RAW_OLD = "蓝灯是周四读书会集合信号。"
RAW_LONG_PREFIX = "甲" * 20
RAW_LONG_TAIL = "TAIL_SECRET_MUST_NOT_ENTER_PROGRAM_161803"
PURPOSE_MARKER = "PURPOSE_TRACE_PRIVATE_MARKER_271828"
CLIENT_TEXT_MARKER = "RAW_CLIENT_TEXT_SHOULD_NOT_ECHO_141421"
CLIENT_PATH = "C:/Users/Example/private-host/client-path.txt"
SECRET_PARAM = "sk-synthetic-PARAM_PRIVATE_MARKER_314159"
PRIVATE_KEY_NAME_MARKER = "PRIVATE_ARG_KEY_NAME_MARKER_271828"

CLASS_DEF = {
    "schema_version": 1, "name": "发布交接", "aliases": [],
    "definition": "发布前核对交接清单", "include_when": "研发", "exclude_when": "闲聊",
    "positive_examples": ["上线核对什么"], "negative_examples": ["吃什么"],
    "retrieval_terms": ["交接", "回滚"],
    "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [], "any": ["交接"],
              "all": [], "none": [], "include_refs": [], "exclude_ids": []},
}
TEMPLATE_DEF = {
    "schema_version": 1, "name": "研发交接记录", "description": "记录发布交接",
    "fields": [
        {"name": "owner", "label": "负责人", "type": "text", "required": True,
         "constraints": {"max_len": 30}},
        {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
        {"name": "status", "label": "状态", "type": "enum", "required": True,
         "constraints": {"values": ["草案", "已核对"]}},
    ],
}


def _tool(name, **arguments):
    return {"tool": name, "arguments": arguments}


def _done(summary="完成"):
    return {"done": True, "summary": summary}


def _run_program(refs, *, program=PROGRAM, version=VERSION,
                 purpose="核对可见文本指纹 " + PURPOSE_MARKER, params=None):
    args = {"program": program, "version": version, "purpose": purpose, "refs": list(refs)}
    if params is not None:
        args["params"] = params
    return _tool("run_program", **args)


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, messages):
        self.calls.append(copy.deepcopy(messages))
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if callable(item):
            item = item(messages)
        return {"content": json.dumps(item, ensure_ascii=False),
                "usage": {"total_tokens": 15}}


def _account(conn, scope_id, account_id, wxid):
    conn.execute(
        "INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,?,?,?)",
        (scope_id, "account", account_id, TS),
    )
    conn.execute(
        "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,"
        "created_at,updated_at) VALUES(?,?,?,?,1,?,?)",
        (scope_id, account_id, wxid, "机器人账号", TS, TS),
    )


def _group(conn, scope_id, wx_group_id):
    conn.execute(
        "INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,?,?,?)",
        (scope_id, "group", wx_group_id, TS),
    )
    conn.execute(
        "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) "
        "VALUES(?,?,?,1,?,?)",
        (scope_id, wx_group_id, "测试群", TS, TS),
    )


def _add_message(conn, group, uid, content, ts_ms=1000):
    conn.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,"
        "content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (uid, group, "wxid_sender_" + uid, "群友", "text", content, int(ts_ms), TS),
    )


@contextmanager
def _env(*, memory=False):
    tmp = tempfile.TemporaryDirectory(prefix="wxbot-agent-prog-") if not memory else None
    path = None if memory else Path(tmp.name) / "world.db"
    conn = db.connect_memory() if memory else db.connect(path)
    try:
        schema_world.init(conn)
        gid = schema_world.ensure_global_scope(conn)
        acct, group, other = 101, 102, 103
        _account(conn, acct, "acct", "wxid_bot")
        _group(conn, group, "g@chatroom")
        _group(conn, other, "other@chatroom")
        conn.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at) "
            "VALUES(?,?,'active',?)",
            (acct, group, TS),
        )
        scope = resolve_scope_set(gid, acct, group)
        from wxbot_studio.curator.workspace import binding
        bucket = binding(conn, scope)
        yield SimpleNamespace(
            tmp=tmp, path=path, conn=conn, gid=gid, acct=acct, group=group,
            other=other, scope=scope, bucket=bucket,
        )
    finally:
        conn.close()
        if tmp is not None:
            tmp.cleanup()


def _run(env, script, **overrides):
    llm = FakeLLM(script)
    params = dict(
        scope_set=env.scope,
        trigger="manual",
        group_scope_id=env.group,
        time_range=(500, 5000),
        llm=llm,
        run_id=RUN,
        now_ms=NOW_MS,
        task_description="测试人工触发的只读程序工具",
    )
    params.update(overrides)
    result = agent.run(env.conn, **params)
    return result, llm


def _store(env):
    return ProgramReceiptStore(env.path)


def _job(env, run_id=RUN):
    return agent_programs.job_id_for_run(run_id)


def _run_steps(result):
    return [step for step in result.steps if step.get("tool_name") == "run_program"]


class AgentProgramsTest(unittest.TestCase):
    def setUp(self):
        if agent_programs is None:
            self.fail(f"agent_programs 尚未实现（红测基线）：{_IMPORT_ERROR!r}")

    def test_manual_read_messages_labels_visible_text_and_real_builtins_complete(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            _add_message(env.conn, env.group, "u2", RAW_LONG_PREFIX + RAW_LONG_TAIL, 2000)
            _add_message(env.conn, env.group, "u3", "窗外消息不生成引用", 9000)
            script = [
                _tool("read_messages", msg_uids=["u1", "u2", "u3"], max_chars=20),
                _run_program(["m1", "m2"], purpose="核对可见文本指纹 " + PURPOSE_MARKER),
                _run_program(["m1", "m2"], program="duplicates.analyze", purpose="重复分析",
                             params={"similarity_threshold": 0.5, "max_pairs": 5}),
                _run_program(["m1", "m2"], program="longtext.align", purpose="长文对照",
                             params={"unit": "line", "ignore_whitespace": True}),
                _done("已完成程序核对"),
            ]
            result, llm = _run(env, script)
            self.assertEqual(result.status, "completed", (result.reason, result.steps))
            self.assertEqual([s.get("tool_name") or s["phase"] for s in result.steps],
                             ["read_messages", "run_program", "run_program", "run_program", "done"])

            read_payload = llm.calls[1][-1]["content"]
            self.assertIn("agent_program_refs", read_payload)
            self.assertIn('"program_ref": "m1"', read_payload)
            self.assertIn('"program_ref": "m2"', read_payload)
            self.assertIn('"ref": "m1"', read_payload)
            self.assertIn('"ref": "m2"', read_payload)
            self.assertNotIn('"program_ref": "m3"', read_payload)
            self.assertNotIn('"ref": "m3"', read_payload)
            self.assertIn('"truncated_chars": true', read_payload)
            self.assertIn("窗外消息不生成引用", read_payload)

            program_payload = llm.calls[2][-1]["content"]
            self.assertIn('"status": "completed"', program_payload)
            self.assertIn("content.fingerprint", program_payload)
            self.assertIn("untrusted_tool_result", program_payload)

            run_steps = _run_steps(result)
            self.assertEqual(len(run_steps), 3)
            for step in run_steps:
                self.assertTrue(step["ok"], step)
                self.assertEqual(step["code"], "")
                self.assertNotIn(PURPOSE_MARKER, step["arguments_summary"])
                self.assertNotIn(PURPOSE_MARKER, step["result_summary"])
                self.assertNotIn("u1", step["arguments_summary"])
                self.assertNotIn("u2", step["arguments_summary"])
                self.assertNotIn("TAIL_SECRET", step["result_summary"])

            receipts = _store(env).records(env.bucket, _job(env))
            self.assertEqual(len(receipts), 3)
            self.assertEqual([r["program"] for r in receipts],
                             [PROGRAM, "duplicates.analyze", "longtext.align"])
            for receipt in receipts:
                self.assertEqual(receipt["state"], "completed")
                self.assertEqual(receipt["attempt"], 1)
                self.assertTrue(receipt["output"])
            branch = receipts[0]["output"]
            self.assertEqual([it["id"] for it in branch["items"]], ["m1", "m2"])
            self.assertEqual(branch["items"][0]["chars"], len(RAW_OLD))
            self.assertEqual(branch["items"][1]["chars"], 20)
            self.assertEqual(branch["items"][1]["content_sha256"], sha256_text(RAW_LONG_PREFIX))
            self.assertEqual(branch["items"][1]["raw_sha256"], sha256_text(RAW_LONG_PREFIX))
            blob = json.dumps(receipts, ensure_ascii=False)
            self.assertNotIn(RAW_LONG_TAIL, blob)
            self.assertNotIn(RAW_OLD, blob)
            self.assertNotIn(RAW_LONG_PREFIX, blob)
            self.assertNotIn("u1", blob)
            self.assertNotIn("u2", blob)
            row = env.conn.execute("SELECT * FROM curator_runs WHERE run_id=?", (RUN,)).fetchone()
            self.assertEqual(row["status"], "completed")
            steps_json = row["steps_json"]
            self.assertNotIn(PURPOSE_MARKER, steps_json)
            self.assertNotIn(PURPOSE_MARKER, row["usage_json"])
            self.assertNotIn(RAW_LONG_TAIL, steps_json)
            self.assertNotIn(RAW_LONG_TAIL, row["usage_json"])

    def test_reread_larger_text_does_not_expand_or_rebind_first_truncated_label(self):
        with _env() as env:
            long_text = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            _add_message(env.conn, env.group, "u1", long_text, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=5),
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _run_program(["m1"]),
                _done(),
            ]
            result, llm = _run(env, script, run_id=RUN)
            self.assertEqual(result.status, "completed", result.steps)
            second_read_payload = llm.calls[2][-1]["content"]
            self.assertNotIn('"program_ref": "m1"', second_read_payload,
                             "更长的重读文本不得复用只绑定 5 字截断片段的标签")
            self.assertNotIn('"program_ref": "m2"', second_read_payload)
            self.assertNotIn("agent_program_refs", second_read_payload)
            self.assertIn(long_text, second_read_payload)
            receipts = _store(env).records(env.bucket, _job(env))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "completed")
            item = receipts[0]["output"]["items"][0]
            self.assertEqual(item["id"], "m1")
            self.assertEqual(item["chars"], 5)
            self.assertEqual(item["content_sha256"], sha256_text("ABCDE"))

    def test_manual_run_program_rejects_unlabeled_forged_fields_and_bad_params(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            evil = "evil.program." + SECRET_PARAM
            script = [
                _run_program(["m1"]),
                _tool("read_messages", msg_uids=[]),
                _run_program(["m1"]),
                _tool("read_messages", msg_uids=["u1"]),
                _run_program(["m1"], params=None),
                _run_program(["u1"]),
                _run_program(["m1"], params={"api_key": SECRET_PARAM}),
                _run_program(["m1"], program=evil),
                _run_program(["m1"], params={"normalization": "bogus"}),
                _done(),
            ]
            script[4] = _tool(
                "run_program", program=PROGRAM, version=VERSION,
                purpose="核对 " + PURPOSE_MARKER, refs=["m1"],
                uid="u1", text=CLIENT_TEXT_MARKER, path=CLIENT_PATH,
                job="forged-job", bucket="b" * 64,
                **{PRIVATE_KEY_NAME_MARKER: "arbitrary-value"},
            )
            original = program_dispatch.ProgramExecutor.execute
            with patch.object(program_dispatch.ProgramExecutor, "execute",
                              side_effect=AssertionError("invalid program call must not execute")):
                result, llm = _run(env, script, run_id=RUN)
            self.assertEqual(result.status, "completed", result.steps)
            codes = [s["code"] for s in _run_steps(result)]
            self.assertEqual(codes, [
                "ref_not_visible", "ref_not_visible", "request_field_not_allowed",
                "ref_not_visible", "param_not_allowed", "program_not_allowed", "param_invalid",
            ])
            for step in _run_steps(result):
                self.assertFalse(step["ok"], step)
                for marker in (CLIENT_TEXT_MARKER, CLIENT_PATH, SECRET_PARAM,
                               "forged-job", "u1", PURPOSE_MARKER, PRIVATE_KEY_NAME_MARKER,
                               "arbitrary-value"):
                    self.assertNotIn(marker, step["arguments_summary"])
                    self.assertNotIn(marker, step["result_summary"])
            self.assertEqual(_store(env).records(env.bucket, _job(env)), [])
            self.assertFalse(worklog.location(env.path).exists())
            row = env.conn.execute("SELECT * FROM curator_runs WHERE run_id=?", (RUN,)).fetchone()
            for marker in (CLIENT_TEXT_MARKER, CLIENT_PATH, SECRET_PARAM,
                           "forged-job", "evil.program"):
                self.assertNotIn(marker, row["steps_json"])
                self.assertNotIn(marker, row["usage_json"])
            last_payload = llm.calls[9][-1]["content"]
            self.assertNotIn(CLIENT_PATH, last_payload)
            self.assertNotIn(SECRET_PARAM, last_payload)

    def test_manual_only_authorized_group_and_disk_store_enable_the_tool(self):
        for label, kwargs in (
            ("daily", {"trigger": "daily"}),
            ("scheduled", {"trigger": "scheduled"}),
            ("global_group", {"group_scope_id_override": True}),
        ):
            with self.subTest(label=label), _env() as env:
                _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
                overrides = {"run_id": "run-disabled-" + label}
                if kwargs.pop("group_scope_id_override", False):
                    overrides["group_scope_id"] = env.gid
                overrides.update(kwargs)
                script = [_run_program(["m1"]), _done()]
                result, llm = _run(env, script, **overrides)
                self.assertEqual(result.status, "completed", result.steps)
                self.assertNotIn("run_program", llm.calls[0][0]["content"])
                run_steps = _run_steps(result)
                self.assertEqual(len(run_steps), 1)
                self.assertFalse(run_steps[0]["ok"])
                self.assertEqual(run_steps[0]["code"], "program_not_available")
                self.assertFalse(worklog.location(env.path).exists())

        with self.subTest(label="inactive_account_group"), _env() as env:
            env.conn.execute("UPDATE account_groups SET state='inactive'")
            script = [_run_program(["m1"]), _done()]
            result, llm = _run(env, script, run_id="run-disabled-inactive")
            self.assertEqual(result.status, "completed", result.steps)
            self.assertNotIn("run_program", llm.calls[0][0]["content"])
            self.assertFalse(_run_steps(result)[0]["ok"])
            self.assertEqual(_run_steps(result)[0]["code"], "program_not_available")
            self.assertFalse(worklog.location(env.path).exists())

        with self.subTest(label="memory_world"), _env(memory=True) as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [_run_program(["m1"]), _done()]
            result, llm = _run(env, script, run_id="run-disabled-memory")
            self.assertEqual(result.status, "completed", result.steps)
            self.assertNotIn("run_program", llm.calls[0][0]["content"])
            self.assertFalse(_run_steps(result)[0]["ok"])
            self.assertEqual(_run_steps(result)[0]["code"], "program_not_available")

    def test_read_then_replaced_source_before_registration_is_not_bound_to_new_stamp(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", "旧正文_OLD_SOURCE_TEXT", 1000)
            original_call = tools_read.call_tool

            def call_then_replace(conn, name, arguments, *, scope_set):
                result = original_call(conn, name, arguments, scope_set=scope_set)
                if name == "read_messages" and isinstance(result, dict) and result.get("ok") is True:
                    env.conn.execute(
                        "UPDATE messages SET content=? WHERE msg_uid='u1'",
                        ("已替换_NEW_SOURCE_TEXT_AFTER_READ",),
                    )
                return result

            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _run_program(["m1"]),
                _done(),
            ]
            llm = FakeLLM(script)
            params = dict(
                scope_set=env.scope, trigger="manual", group_scope_id=env.group,
                time_range=(500, 5000), llm=llm, run_id="run-read-replaced",
                now_ms=NOW_MS, task_description="登记时版本重验",
            )
            with patch.object(tools_read, "call_tool", call_then_replace):
                result = agent.run(env.conn, **params)
            self.assertEqual(result.status, "completed", result.steps)
            read_payload = llm.calls[1][-1]["content"]
            self.assertIn("旧正文_OLD_SOURCE_TEXT", read_payload)
            self.assertNotIn("program_ref", read_payload)
            self.assertNotIn("agent_program_refs", read_payload)
            run_steps = _run_steps(result)
            self.assertEqual(len(run_steps), 1)
            self.assertFalse(run_steps[0]["ok"])
            self.assertEqual(run_steps[0]["code"], "ref_not_visible")
            self.assertEqual(_store(env).records(env.bucket, _job(env, "run-read-replaced")), [])
            self.assertFalse(worklog.location(env.path).exists())

    def test_rechecks_source_stamp_and_authorization_after_execution_before_returning_output(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _run_program(["m1"]),
                lambda _messages: (_ for _ in ()).throw(
                    AssertionError("model called after authorization_revoked")
                ),
            ]
            original = program_dispatch.ProgramExecutor.execute
            replacement = "已被替换的新正文_MUTATED_SOURCE_314159"

            def mutate_source(executor, call, *, cancel_token=None):
                env.conn.execute("UPDATE messages SET content=? WHERE msg_uid='u1'", (replacement,))
                return original(executor, call, cancel_token=cancel_token)

            with patch.object(program_dispatch.ProgramExecutor, "execute", mutate_source):
                result, llm = _run(env, script, run_id="run-mut-source")
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, "authorization_revoked")
            self.assertFalse(result.completed)
            self.assertIn("authorization_revoked", result.summary)
            self.assertEqual(len(llm.calls), 2,
                             "authorization_revoked 后不得再调用模型；完整历史含此前 read_messages 原文")
            sent = json.dumps(llm.calls, ensure_ascii=False)
            for marker in (replacement, "MUTATED_SOURCE", "authorization_revoked"):
                self.assertNotIn(marker, sent)
            step = _run_steps(result)[0]
            self.assertFalse(step["ok"])
            self.assertEqual(step["code"], "authorization_revoked")
            self.assertEqual(result.steps[0]["tool_name"], "read_messages")
            self.assertTrue(result.steps[0]["ok"], "此前成功步骤保留")
            self.assertEqual(result.steps[-1]["code"], "authorization_revoked")
            for marker in (RAW_OLD, replacement, "MUTATED_SOURCE"):
                self.assertNotIn(marker, step["arguments_summary"])
                self.assertNotIn(marker, step["result_summary"])
            receipts = _store(env).records(env.bucket, _job(env, "run-mut-source"))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "cancelled")
            self.assertEqual(receipts[0]["error_code"], "authorization_revoked")
            self.assertIsNone(receipts[0]["output"])
            self.assertEqual(receipts[0]["artifacts"], [])
            receipt_json = json.dumps(receipts, ensure_ascii=False)
            self.assertNotIn(RAW_OLD, receipt_json)
            self.assertNotIn(replacement, receipt_json)
            row = env.conn.execute(
                "SELECT status,summary,steps_json,usage_json FROM curator_runs WHERE run_id=?",
                ("run-mut-source",),
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("authorization_revoked", row["summary"])
            self.assertEqual(json.loads(row["steps_json"]), result.steps)
            self.assertEqual(json.loads(row["usage_json"])["reason"], "authorization_revoked")
            self.assertNotIn(RAW_OLD, row["steps_json"])
            self.assertNotIn(replacement, row["steps_json"])
            self.assertNotIn(replacement, row["usage_json"])

        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _run_program(["m1"]),
                lambda _messages: (_ for _ in ()).throw(
                    AssertionError("model called after authorization_revoked")
                ),
            ]
            original = program_dispatch.ProgramExecutor.execute

            def revoke_authorization(executor, call, *, cancel_token=None):
                env.conn.execute("UPDATE account_groups SET state='inactive' "
                                 "WHERE account_scope_id=? AND group_scope_id=?",
                                 (env.acct, env.group))
                return original(executor, call, cancel_token=cancel_token)

            with patch.object(program_dispatch.ProgramExecutor, "execute", revoke_authorization):
                result, llm = _run(env, script, run_id="run-mut-auth")
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, "authorization_revoked")
            self.assertFalse(result.completed)
            self.assertEqual(len(llm.calls), 2,
                             "撤权后模型调用次数必须停在撤权前；整个 messages 历史不得重发")
            sent = json.dumps(llm.calls, ensure_ascii=False)
            self.assertNotIn("authorization_revoked", sent)
            for marker in ("已替换", "MUTATED"):
                self.assertNotIn(marker, sent)
            step = _run_steps(result)[0]
            self.assertFalse(step["ok"])
            self.assertEqual(step["code"], "authorization_revoked")
            self.assertTrue(result.steps[0]["ok"])
            self.assertEqual(result.steps[-1]["code"], "authorization_revoked")
            receipts = _store(env).records(env.bucket, _job(env, "run-mut-auth"))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "cancelled")
            self.assertEqual(receipts[0]["error_code"], "authorization_revoked")
            self.assertIsNone(receipts[0]["output"])
            self.assertEqual(receipts[0]["artifacts"], [])
            row = env.conn.execute(
                "SELECT status,summary,steps_json,usage_json FROM curator_runs WHERE run_id=?",
                ("run-mut-auth",),
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("authorization_revoked", row["summary"])
            self.assertEqual(json.loads(row["usage_json"])["reason"], "authorization_revoked")

    def test_pre_model_call_revalidates_bound_material_and_never_resends_full_history(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _done("不应在换原话后继续"),
            ]
            original_observe = agent_programs.ProgramSession.observe_read_messages
            replacement = "两轮之间换掉的原话_AFTER_READ_314159"

            def observe_then_replace(session, result, *, fits):
                annotated = original_observe(session, result, fits=fits)
                env.conn.execute("UPDATE messages SET content=? WHERE msg_uid='u1'", (replacement,))
                return annotated

            with patch.object(agent_programs.ProgramSession, "observe_read_messages",
                              observe_then_replace):
                result, llm = _run(env, script, run_id="run-pre-source")
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, "authorization_revoked")
            self.assertFalse(result.completed)
            self.assertEqual(len(llm.calls), 1,
                             "已绑定材料在两轮间变化：下一次模型调用前即中止，完整历史不得重发")
            sent = json.dumps(llm.calls, ensure_ascii=False)
            self.assertNotIn(RAW_OLD, sent)
            self.assertNotIn(replacement, sent)
            self.assertNotIn("authorization_revoked", sent)
            self.assertEqual(result.steps[0]["tool_name"], "read_messages")
            self.assertTrue(result.steps[0]["ok"], "中止前的已完成步骤与轨迹保留")
            self.assertEqual(result.steps[-1]["code"], "authorization_revoked")
            self.assertEqual(result.steps[-1]["phase"], "error")
            row = env.conn.execute(
                "SELECT status,summary,steps_json,usage_json FROM curator_runs WHERE run_id=?",
                ("run-pre-source",),
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("authorization_revoked", row["summary"])
            self.assertEqual(json.loads(row["steps_json"]), result.steps)
            self.assertEqual(json.loads(row["usage_json"])["reason"], "authorization_revoked")
            self.assertFalse(worklog.location(env.path).exists())

        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _done("不应在撤权后继续"),
            ]
            original_observe = agent_programs.ProgramSession.observe_read_messages

            def observe_then_revoke(session, result, *, fits):
                annotated = original_observe(session, result, fits=fits)
                env.conn.execute("UPDATE account_groups SET state='inactive' "
                                 "WHERE account_scope_id=? AND group_scope_id=?",
                                 (env.acct, env.group))
                return annotated

            with patch.object(agent_programs.ProgramSession, "observe_read_messages",
                              observe_then_revoke):
                result, llm = _run(env, script, run_id="run-pre-auth")
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, "authorization_revoked")
            self.assertFalse(result.completed)
            self.assertEqual(len(llm.calls), 1,
                             "撤权后下一次模型调用不得发生；完整历史含此前原文也不得发送")
            sent = json.dumps(llm.calls, ensure_ascii=False)
            self.assertNotIn(RAW_OLD, sent)
            self.assertNotIn("authorization_revoked", sent)
            self.assertTrue(result.steps[0]["ok"], result.steps)
            self.assertEqual(result.steps[-1]["code"], "authorization_revoked")
            row = env.conn.execute(
                "SELECT status,steps_json,usage_json FROM curator_runs WHERE run_id=?",
                ("run-pre-auth",),
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertEqual(json.loads(row["steps_json"]), result.steps)
            self.assertEqual(json.loads(row["usage_json"])["reason"], "authorization_revoked")
            self.assertFalse(worklog.location(env.path).exists())

    def test_authorization_revocation_keeps_trace_and_prior_completed_proposals(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _tool("propose_field_template", definition=TEMPLATE_DEF,
                      rationale="撤权前已完成的普通草案", evidence_msg_uids=["u1"]),
                _run_program(["m1"]),
                lambda _messages: (_ for _ in ()).throw(
                    AssertionError("model called after authorization_revoked")
                ),
            ]
            original = program_dispatch.ProgramExecutor.execute

            def mutate_source(executor, call, *, cancel_token=None):
                env.conn.execute("UPDATE messages SET content=? WHERE msg_uid='u1'",
                                 ("撤权时的新原话_AFTER_PROPOSAL_271828",))
                return original(executor, call, cancel_token=cancel_token)

            with patch.object(program_dispatch.ProgramExecutor, "execute", mutate_source):
                result, llm = _run(env, script, run_id="run-retain-prior")
            self.assertEqual(result.status, "failed", result.steps)
            self.assertEqual(result.reason, "authorization_revoked")
            self.assertEqual(len(llm.calls), 3, "撤权后不再调用模型；此前 3 次合法调用保留")
            sent = json.dumps(llm.calls, ensure_ascii=False)
            for marker in ("authorization_revoked", "AFTER_PROPOSAL"):
                self.assertNotIn(marker, sent)
            names = [s.get("tool_name") or s["phase"] for s in result.steps]
            self.assertEqual(names[:3], ["read_messages", "propose_field_template", "run_program"])
            self.assertTrue(all(result.steps[i]["ok"] for i in range(2)))
            self.assertEqual(result.steps[2]["code"], "authorization_revoked")
            self.assertEqual(result.steps[-1]["code"], "authorization_revoked")
            self.assertEqual(result.steps[-1]["phase"], "error")
            self.assertTrue(result.proposal_ids, "此前完成的提案 id 保留")
            pending = env.conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE review_status='pending'"
            ).fetchone()[0]
            self.assertGreaterEqual(pending, 1, "撤权不回滚此前已完成的普通草案")
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM field_templates").fetchone()[0], 0)
            row = env.conn.execute(
                "SELECT status,steps_json,usage_json FROM curator_runs WHERE run_id=?",
                ("run-retain-prior",),
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertEqual(json.loads(row["steps_json"]), result.steps)
            usage = json.loads(row["usage_json"])
            self.assertEqual(usage["reason"], "authorization_revoked")
            self.assertGreaterEqual(usage["proposals"], 1)
            self.assertNotIn(RAW_OLD, row["steps_json"])
            self.assertNotIn("AFTER_PROPOSAL", row["steps_json"])

    def test_same_round_classification_and_template_draft_tools_still_work_after_run_program(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", RAW_OLD, 1000)
            script = [
                _tool("read_messages", msg_uids=["u1"], max_chars=100),
                _run_program(["m1"]),
                _tool("propose_classification", definition=CLASS_DEF,
                      rationale="同回合分类草案", evidence_msg_uids=["u1"]),
                _tool("propose_field_template", definition=TEMPLATE_DEF,
                      rationale="同回合模板草案", evidence_msg_uids=["u1"]),
                _done("程序与普通草案工具均完成"),
            ]
            result, llm = _run(env, script, run_id="run-same-round")
            self.assertEqual(result.status, "completed", (result.reason, result.steps))
            self.assertEqual([s.get("tool_name") or s["phase"] for s in result.steps], [
                "read_messages", "run_program", "propose_classification",
                "propose_field_template", "done",
            ])
            self.assertTrue(all(s["ok"] for s in result.steps if s["tool_name"] != "done"), result.steps)
            self.assertEqual(_run_steps(result)[0]["code"], "")
            drafts = classification_tools.list_drafts(str(env.path), env.scope)
            self.assertEqual(len(drafts), 1)
            self.assertTrue(result.proposal_ids)
            template_proposals = env.conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE review_status='pending'"
            ).fetchone()[0]
            self.assertGreaterEqual(template_proposals, 1)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM field_templates").fetchone()[0], 0)
            receipts = _store(env).records(env.bucket, _job(env, "run-same-round"))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "completed")

    def test_small_result_budget_withholds_all_labels_and_prompts_smaller_read_then_retry_works(self):
        with _env() as env:
            _add_message(env.conn, env.group, "u1", "A" * 300, 1000)
            _add_message(env.conn, env.group, "u2", "B" * 300, 2000)
            script = [
                _tool("read_messages", msg_uids=["u1", "u2"], max_chars=300),
                _run_program(["m1"]),
                _tool("read_messages", msg_uids=["u1"], max_chars=30),
                _run_program(["m1"]),
                _done(),
            ]
            cfg = agent.CuratorConfig(max_steps=8, max_result_chars=1000)
            result, llm = _run(env, script, run_id="run-small-budget", config=cfg)
            self.assertEqual(result.status, "completed", (result.reason, result.steps))
            first_read_payload = llm.calls[1][-1]["content"]
            self.assertIn("agent_program_notice", first_read_payload)
            self.assertIn("未登记任何程序引用标签", first_read_payload)
            self.assertIn("缩小", first_read_payload)
            self.assertNotIn("agent_program_refs", first_read_payload)
            self.assertNotIn('"program_ref"', first_read_payload)
            small_read_payload = llm.calls[3][-1]["content"]
            self.assertIn("agent_program_refs", small_read_payload)
            self.assertIn('"program_ref": "m1"', small_read_payload)
            self.assertIn("A" * 30, small_read_payload)
            self.assertNotIn("A" * 300, small_read_payload)
            run_steps = _run_steps(result)
            self.assertEqual(len(run_steps), 2)
            self.assertFalse(run_steps[0]["ok"])
            self.assertEqual(run_steps[0]["code"], "ref_not_visible")
            self.assertTrue(run_steps[1]["ok"], run_steps[1])
            receipts = _store(env).records(env.bucket, _job(env, "run-small-budget"))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "completed")
            output = receipts[0]["output"]["items"][0]
            self.assertEqual(output["id"], "m1")
            self.assertEqual(output["chars"], 30)
            self.assertEqual(output["content_sha256"], sha256_text("A" * 30))


if __name__ == "__main__":
    unittest.main(verbosity=2)
