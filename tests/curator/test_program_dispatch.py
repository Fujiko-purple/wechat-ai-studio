"""R5 · 受控执行与程序回执窄适配器回归；真实内置程序 + 合成任务材料/替身执行器。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

try:
    from wxbot_studio.curator import program_dispatch
    _IMPORT_ERROR: BaseException | None = None
except Exception as exc:  # 先红：缺实现时逐项报错，不把一个 ImportError 计成全文件唯一失败。
    program_dispatch = None
    _IMPORT_ERROR = exc

from wxbot_studio.curator import program_inputs, program_ledger, program_runtime, programs
from wxbot_studio.curator.program_inputs import prepare_program_call
from wxbot_studio.curator.program_ledger import ProgramReceiptStore, input_digest
from wxbot_studio.curator.program_runtime import Artifact, CancelToken, ProgramResult
from wxbot_studio.curator.programs import PROTOCOL_VERSION, builtin_registry, canonical_json, sha256_text
from wxbot_studio.storage import worklog

BUCKET = hashlib.sha256(b"wxbot-test/program-dispatch/scope-a").hexdigest()
JOB = "job-dispatch"
FP = "content.fingerprint"
DUP = "duplicates.analyze"
ALIGN = "longtext.align"
VERSION = "1.0.0"
RESULT_KEYS = {
    "status", "ok", "program", "version", "op_key", "attempt", "input_sha256",
    "reused", "output", "artifacts", "error_code", "message",
}
CONTEXT_KEYS = {
    "phase", "bucket", "job", "op_key", "program", "version", "input_sha256",
    "attempt", "acquired",
}


def _mat(text, *, kind="chapter", version=1, content_sha256=None):
    value = {"type": kind, "version": version, "text": text}
    if version is None:
        value.pop("version")
    if content_sha256 is not None:
        value["content_sha256"] = content_sha256
    return value


def _req(program=FP, version=VERSION, purpose="合成任务：核对任务材料", refs=("m1",), params=None):
    return {
        "program": program, "version": version, "purpose": purpose,
        "refs": list(refs), "params": {} if params is None else params,
    }


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _artifact(name, raw, call_id, *, media_type="application/octet-stream"):
    return Artifact(
        name=name, media_type=media_type, sha256=_sha(raw), size_bytes=len(raw),
        relative_path=f"{call_id}/{name}",
    )


def _result_for(call, *, output=None, ok=True, status=None, artifacts=(), call_id="a" * 32,
                stdout="", stderr="", message="", error_code=None, exit_code=None,
                duration_ms=7, started_at="2026-12-21T01:00:00.000Z",
                finished_at="2026-12-21T01:00:01.000Z"):
    spec = builtin_registry().resolve(call.program, call.version)
    input_text = canonical_json(call.input)
    if ok:
        status = status or "succeeded"
        if output is None:
            output = {"ok": True}
        encoded = canonical_json(output)
        out_sha, out_bytes = sha256_text(encoded), len(encoded.encode("utf-8"))
        exit_code = 0 if exit_code is None else exit_code
        error_code = None
        message = ""
    else:
        status = status or "failed"
        output = None
        out_sha = out_bytes = None
        if error_code is None:
            error_code = "cancelled" if status == "cancelled" else "program_error"
        if exit_code is None and status != "cancelled":
            exit_code = 1
    return ProgramResult(
        call_id=call_id, program=call.program, version=call.version, status=status, ok=ok,
        output=output, error_code=error_code, message=message, output_sha256=out_sha,
        output_bytes=out_bytes, exit_code=exit_code, stdout=stdout, stderr=stderr,
        stdout_bytes=len(stdout.encode("utf-8")), stderr_bytes=len(stderr.encode("utf-8")),
        stdout_truncated=False, stderr_truncated=False, artifacts=tuple(artifacts),
        duration_ms=duration_ms, started_at=started_at, finished_at=finished_at,
        protocol_version=PROTOCOL_VERSION, purpose=call.purpose,
        input_refs=tuple(call.input_refs), input_sha256=input_digest(call.input),
        input_bytes=len(input_text.encode("utf-8")),
        read_scope=tuple(sorted(spec.read_scope)), scope={},
        limits={"timeout_seconds": spec.timeout_seconds}, workspace_cleaned=True,
    )


def _fake_factory(impl):
    def factory(work_root, artifact_root):
        class _FakeExecutor:
            def execute(self, call, cancel_token=None):
                return impl(call, Path(artifact_root), Path(work_root))
        return _FakeExecutor()
    return factory


def _db_dump(world: Path) -> str:
    connection = sqlite3.connect(worklog.location(world))
    try:
        parts: list[str] = []
        for table in (program_ledger.RECEIPT_TABLE, program_ledger.ARTIFACT_TABLE):
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists:
                for row in connection.execute("SELECT * FROM " + table):
                    parts.append(repr(tuple(row)))
        return "\n".join(parts)
    finally:
        connection.close()


class _ObservingStore(ProgramReceiptStore):
    """记录 store.finish 当时产物文件是否仍在临时目录中。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observe_paths: list[Path] = []
        self.finish_observations: list[list[tuple[str, bool]]] = []

    def finish(self, *args, **kwargs):
        self.finish_observations.append([(str(path), Path(path).exists()) for path in self.observe_paths])
        return super().finish(*args, **kwargs)


class ProgramDispatchTest(unittest.TestCase):
    def setUp(self):
        if program_dispatch is None:
            self.fail(f"program_dispatch 尚未实现（红测基线）：{_IMPORT_ERROR!r}")
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-program-dispatch-")
        self.addCleanup(self._tmp.cleanup)
        self.world = Path(self._tmp.name) / "world.db"
        self.store = ProgramReceiptStore(self.world)

    def _always_true(self, contexts: list[dict]):
        def check(context):
            contexts.append(dict(context))
            return True
        return check

    # ---------------------------------------------------------------- 真实注册程序正例/复用

    def test_real_content_fingerprint_completes_persists_and_reuses_with_recheck(self):
        text = "第一份合成正文，含标记 PUBLIC_MATERIAL_MARKER_ALPHA"
        materials = {
            "m1": {"type": "chapter", "version": 3, "text": text},
            "m2": {"type": "chapter", "version": 1, "text": "未选材料_NEVER_SELECTED_MARKER"},
        }
        request = _req(refs=["m1"], params={"normalization": "trim"})
        prepared = prepare_program_call(materials, request)
        contexts: list[dict] = []
        result = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(contexts))

        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["status"], "completed")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["program"], FP)
        self.assertEqual(result["version"], VERSION)
        self.assertEqual(result["op_key"], prepared.op_key)
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["input_sha256"], prepared.binding["input_sha256"])
        self.assertIs(result["reused"], False)
        self.assertIsNone(result["error_code"])
        self.assertEqual(result["message"], "")
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(result["output"]["normalization"], "trim")
        self.assertEqual(result["output"]["items"][0]["id"], "m1")
        self.assertEqual(result["output"]["items"][0]["content_sha256"], sha256_text(text))
        self.assertEqual(result["output"]["items"][0]["version"], "3")

        self.assertEqual([item["phase"] for item in contexts],
                         ["before_claim", "before_execute", "before_return"])
        for index, item in enumerate(contexts):
            self.assertEqual(set(item), CONTEXT_KEYS)
            self.assertEqual(item["bucket"], BUCKET)
            self.assertEqual(item["job"], JOB)
            self.assertEqual(item["op_key"], prepared.op_key)
            self.assertEqual(item["program"], FP)
            self.assertEqual(item["version"], VERSION)
            self.assertEqual(item["input_sha256"], prepared.binding["input_sha256"])
            if index == 0:  # 校验完成、start 之前的授权闸，尚无尝试。
                self.assertIsNone(item["attempt"])
                self.assertIs(item["acquired"], False)
            else:
                self.assertEqual(item["attempt"], 1)
                self.assertIs(item["acquired"], True)
        self.assertNotIn("PUBLIC_MATERIAL_MARKER_ALPHA", json.dumps(contexts, ensure_ascii=False))

        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in (text, "PUBLIC_MATERIAL_MARKER_ALPHA", "NEVER_SELECTED_MARKER",
                          str(self.world), str(Path(self._tmp.name)), "started_at", "finished_at",
                          "updated_at", "duration_ms", "call_id", "relative_path", "stdout", "stderr"):
            self.assertNotIn(forbidden, serialized)
        receipt = self.store.get(BUCKET, JOB, prepared.op_key)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["attempt"], 1)
        self.assertEqual(receipt["output"], result["output"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertEqual(receipt["input_sha256"], prepared.binding["input_sha256"])
        self.assertEqual(receipt["audit"]["input_sha256"], prepared.binding["input_sha256"])
        self.assertEqual(receipt["audit"]["purpose"], request["purpose"])
        self.assertEqual(receipt["call_id"], receipt["audit"]["call_id"])
        self.assertTrue(receipt["call_id"])

        reused_contexts: list[dict] = []
        reused = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(reused_contexts))
        self.assertEqual(reused["status"], "completed")
        self.assertIs(reused["ok"], True)
        self.assertIs(reused["reused"], True)
        self.assertEqual(reused["attempt"], 1)
        self.assertEqual(reused["output"], result["output"])
        self.assertEqual(reused["artifacts"], [])
        self.assertIsNone(reused["error_code"])
        self.assertEqual(reused["message"], "")
        self.assertEqual([item["phase"] for item in reused_contexts],
                         ["before_claim", "before_return"])
        self.assertIsNone(reused_contexts[0]["attempt"])
        self.assertIs(reused_contexts[0]["acquired"], False)
        self.assertEqual(reused_contexts[1]["attempt"], 1)
        self.assertIs(reused_contexts[1]["acquired"], False)
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)

    def test_real_duplicates_and_longtext_run_via_existing_registered_executor(self):
        materials = {
            "d1": {"type": "record", "version": 1, "text": "苹果 香蕉 苹果 合成样例一"},
            "d2": {"type": "record", "version": 2, "text": "苹果 香蕉 合成样例二"},
            "t1": {"type": "chapter", "version": 1, "text": "第一行\n第二行\t第三行"},
            "t2": {"type": "chapter", "version": 2, "text": "第一行\n第二行变化"},
        }
        dup_request = _req(program=DUP, refs=["d1", "d2"], purpose="合成重复候选分析",
                           params={"similarity_threshold": 0.5, "max_pairs": 3})
        dup_contexts: list[dict] = []
        dup = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, dup_request, recheck=self._always_true(dup_contexts))
        self.assertEqual(dup["status"], "completed")
        self.assertEqual(dup["program"], DUP)
        self.assertEqual(dup["output"]["threshold"], 0.5)
        self.assertEqual(dup["output"]["summary"]["item_count"], 2)
        self.assertIn("near_pairs", dup["output"])
        self.assertEqual([item["phase"] for item in dup_contexts],
                         ["before_claim", "before_execute", "before_return"])
        self.assertEqual(self.store.get(BUCKET, JOB, dup["op_key"])["state"], "completed")

        align_request = _req(program=ALIGN, refs=["t1", "t2"], purpose="合成有序对齐",
                             params={"unit": "line", "ignore_whitespace": False})
        align = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, align_request, recheck=lambda context: True)
        self.assertEqual(align["status"], "completed")
        self.assertEqual(align["program"], ALIGN)
        self.assertEqual(align["output"]["unit"], "line")
        self.assertEqual(align["output"]["left_units"], 2)
        self.assertEqual(align["output"]["right_units"], 2)
        self.assertEqual(align["output"]["matched_units"], 1)
        self.assertEqual(self.store.get(BUCKET, JOB, align["op_key"])["state"], "completed")
        for item in (dup, align):
            serialized = json.dumps(item, ensure_ascii=False)
            for body in ("合成样例一", "合成样例二", "第二行\t第三行", "第二行变化"):
                self.assertNotIn(body, serialized)

    # ---------------------------------------------------------------- 重验守卫

    def test_missing_or_noncallable_recheck_is_rejected_before_store_or_execution(self):
        materials = {"m1": _mat("重验缺失测试正文")}
        request = _req()
        factory_calls = []

        def factory(work_root, artifact_root):
            factory_calls.append((work_root, artifact_root))
            raise AssertionError("缺失重验时不得构造执行器")

        for bad in (None, "yes", 1, object(), False):
            with self.assertRaises(program_dispatch.ProgramDispatchError) as caught:
                program_dispatch.run_registered(
                    self.store, BUCKET, JOB, materials, request, recheck=bad, executor_factory=factory)
            self.assertEqual(caught.exception.code, "recheck_required")
        with self.assertRaises(TypeError):
            program_dispatch.run_registered(self.store, BUCKET, JOB, materials, request)
        self.assertEqual(factory_calls, [])
        self.assertFalse(worklog.location(self.world).exists(), "缺失重验不得创建或触碰工作库")
        self.assertEqual(self.store.records(BUCKET, JOB), [])

        # 只允许三个内置程序：即使材料/请求合法，其他已注册程序在输入适配阶段即拒绝。
        bad_request = _req(program="provenance.reconcile", refs=["m1"], params={})
        with self.assertRaises(program_inputs.ProgramInputError) as caught:
            program_dispatch.run_registered(
                self.store, BUCKET, JOB, materials, bad_request, recheck=lambda context: True)
        self.assertEqual(caught.exception.code, "program_not_allowed")
        self.assertFalse(worklog.location(self.world).exists())

    def test_before_claim_revocation_creates_no_record_and_pre_execute_revocation_is_terminal(self):
        materials = {"m1": _mat("PRE_EXEC_PRIVATE_BODY_MARKER")}
        request = _req()
        prepared = prepare_program_call(materials, request)

        # A) before_claim：校验完成、store.start 之前拒绝；不建档、不占位、不取消、不暴露运行态。
        claim_world = Path(self._tmp.name) / "preclaim.db"
        claim_store = ProgramReceiptStore(claim_world)
        claim_phases: list[dict] = []
        claim_factory_calls = []

        def claim_factory(work_root, artifact_root):
            claim_factory_calls.append(1)
            raise AssertionError("before_claim 拒绝时不得构造执行器")

        def deny_before_claim(context):
            claim_phases.append(dict(context))
            return False

        denied = program_dispatch.run_registered(
            claim_store, BUCKET, JOB, materials, request,
            recheck=deny_before_claim, executor_factory=claim_factory)
        self.assertEqual(set(denied), RESULT_KEYS)
        self.assertEqual(denied["status"], "revoked")
        self.assertIs(denied["ok"], False)
        self.assertIsNone(denied["output"])
        self.assertEqual(denied["artifacts"], [])
        self.assertEqual(denied["error_code"], "authorization_revoked")
        self.assertEqual(denied["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertIs(denied["reused"], False)
        self.assertIsNone(denied["attempt"])
        self.assertEqual(denied["op_key"], prepared.op_key)
        self.assertEqual(len(claim_phases), 1)
        self.assertEqual(set(claim_phases[0]), CONTEXT_KEYS)
        self.assertEqual(claim_phases[0]["phase"], "before_claim")
        self.assertIsNone(claim_phases[0]["attempt"])
        self.assertIs(claim_phases[0]["acquired"], False)
        self.assertEqual(claim_factory_calls, [])
        self.assertNotIn("PRE_EXEC_PRIVATE_BODY_MARKER", json.dumps(denied, ensure_ascii=False))
        self.assertFalse(worklog.location(claim_world).exists(),
                         "before_claim 拒绝不得建库、建记录、占位或取消既有尝试")
        self.assertEqual(claim_store.records(BUCKET, JOB), [])
        self.assertFalse(worklog.location(claim_world).exists())

        # B) before_claim 通过后，before_execute 拒绝：领取后仍不调执行器，写安全终态而非遗留 started。
        phases: list[dict] = []
        factory_calls = []
        exec_calls = []

        def factory(work_root, artifact_root):
            factory_calls.append(1)

            class _Fake:
                def execute(self, call, cancel_token=None):
                    exec_calls.append(1)
                    return _result_for(call, output={"should": "not-run"})
            return _Fake()

        def recheck(context):
            phases.append(dict(context))
            if context["phase"] == "before_claim":
                return True
            if context["phase"] == "before_execute":
                return False
            raise AssertionError("执行前已撤销，不得到达 before_return")

        result = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=recheck, executor_factory=factory)
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["status"], "revoked")
        self.assertIs(result["ok"], False)
        self.assertIsNone(result["output"])
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(result["error_code"], "authorization_revoked")
        self.assertEqual(result["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertIs(result["reused"], False)
        self.assertEqual(result["attempt"], 1)
        self.assertNotIn("PRE_EXEC_PRIVATE_BODY_MARKER", json.dumps(result, ensure_ascii=False))
        self.assertEqual(factory_calls, [], "执行前重验失败时不得构造/调用执行器")
        self.assertEqual(exec_calls, [])
        self.assertEqual([item["phase"] for item in phases], ["before_claim", "before_execute"])
        self.assertIsNone(phases[0]["attempt"])
        self.assertIs(phases[0]["acquired"], False)
        self.assertEqual(phases[1]["attempt"], 1)
        self.assertIs(phases[1]["acquired"], True)
        receipt = self.store.get(BUCKET, JOB, prepared.op_key)
        self.assertEqual(receipt["state"], "cancelled")
        self.assertEqual(receipt["error_code"], "authorization_revoked")
        self.assertEqual(receipt["attempt"], 1)
        self.assertIsNone(receipt["output"])
        self.assertIsNone(receipt["output_sha256"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertEqual(receipt["audit"]["status"], "cancelled")
        self.assertFalse(receipt["audit"]["ok"])
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertEqual(receipt["audit"]["stdout"], "")
        self.assertEqual(self.store.artifact_bytes(BUCKET, JOB, prepared.op_key, "x"), None)
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)

        # C) 非 True 的真值不算重验通过；在 before_claim 拒绝，不新增记录、不执行。
        trim_request = _req(params={"normalization": "trim"})
        truthy_factory_calls = []
        truthy = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, trim_request,
            recheck=lambda context: "yes",
            executor_factory=_fake_factory(lambda call, root, work: truthy_factory_calls.append(1)),
        )
        self.assertEqual(truthy["status"], "revoked")
        self.assertIsNone(truthy["attempt"])
        self.assertIsNone(truthy["output"])
        self.assertEqual(truthy_factory_calls, [])
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)

        # D) 重新授权后可显式 retry 创建 attempt 2 并完成。
        retry_stages: list[dict] = []
        retry = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(retry_stages),
            retry=True, executor_factory=_fake_factory(lambda call, root, work: _result_for(call, output={"ok": 2})),
        )
        self.assertEqual(retry["status"], "completed")
        self.assertEqual(retry["attempt"], 2)
        self.assertIs(retry["reused"], False)
        self.assertEqual(retry["output"], {"ok": 2})
        self.assertEqual([item["phase"] for item in retry_stages],
                         ["before_claim", "before_execute", "before_return"])
        history = self.store.records(BUCKET, JOB)
        self.assertEqual([(row["attempt"], row["state"]) for row in history], [(1, "cancelled"), (2, "completed")])

    def test_late_revocation_after_execute_discards_output_artifacts_and_writes_safe_terminal(self):
        materials = {"m1": _mat("授权材料正文")}
        request = _req()
        prepared = prepare_program_call(materials, request)
        output_marker = "SENSITIVE_OUTPUT_MARKER_8F3A"
        stdio_marker = "SENSITIVE_STDIO_MARKER_5C2D"
        artifact_marker = b"SENSITIVE_ARTIFACT_MARKER_7B1E"
        paths: dict[str, Path] = {}
        call_id = "b" * 32

        def impl(call, artifact_root, work_root):
            target = artifact_root / call_id / "leak.bin"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(artifact_marker)
            paths.update(artifact=target, artifact_root=artifact_root, work_root=work_root)
            return _result_for(
                call, output={"secret": output_marker},
                artifacts=(_artifact("leak.bin", artifact_marker, call_id),),
                call_id=call_id, stdout=stdio_marker, stderr=stdio_marker,
            )

        phases: list[str] = []

        def recheck(context):
            phases.append(context["phase"])
            return context["phase"] != "before_return"

        result = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=recheck, executor_factory=_fake_factory(impl))
        self.assertEqual(result["status"], "revoked")
        self.assertIs(result["ok"], False)
        self.assertIsNone(result["output"])
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(result["error_code"], "authorization_revoked")
        self.assertEqual(result["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertIs(result["reused"], False)
        self.assertEqual(phases, ["before_claim", "before_execute", "before_return"])
        serialized = json.dumps(result, ensure_ascii=False)
        for marker in (output_marker, stdio_marker, artifact_marker.decode("ascii")):
            self.assertNotIn(marker, serialized)

        receipt = self.store.get(BUCKET, JOB, prepared.op_key)
        self.assertEqual(receipt["state"], "cancelled")
        self.assertEqual(receipt["error_code"], "authorization_revoked")
        self.assertEqual(receipt["attempt"], 1)
        self.assertIsNone(receipt["output"])
        self.assertIsNone(receipt["output_sha256"])
        self.assertIsNone(receipt["output_bytes"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertEqual(receipt["audit"]["stdout"], "")
        self.assertEqual(receipt["audit"]["stderr"], "")
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertEqual(receipt["audit"]["message"], result["message"])
        self.assertIsNone(self.store.artifact_bytes(BUCKET, JOB, prepared.op_key, "leak.bin"))
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)
        everything = json.dumps(receipt, ensure_ascii=False) + "\n" + _db_dump(self.world)
        for marker in (output_marker, stdio_marker, artifact_marker.decode("ascii")):
            self.assertNotIn(marker, everything, "撤权后敏感输出/产物不得写入回执")
        self.assertFalse(paths["artifact"].exists())
        self.assertFalse(paths["artifact_root"].exists())
        self.assertFalse(paths["work_root"].exists())
        self.assertFalse(paths["artifact_root"].parent.exists(), "临时目录应在回执落库后清理")

        # recheck 抛出异常同样按撤权处理，异常文本也不得泄漏。
        trim_request = _req(params={"normalization": "trim"})
        raise_phases: list[str] = []

        def raising_recheck(context):
            raise_phases.append(context["phase"])
            if context["phase"] == "before_return":
                raise RuntimeError("RECHECK_EXCEPTION_MARKER_9911")
            return True

        raised = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, trim_request, recheck=raising_recheck,
            executor_factory=_fake_factory(impl),
        )
        self.assertEqual(raised["status"], "revoked")
        self.assertIsNone(raised["output"])
        self.assertEqual(raised["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertEqual(raise_phases, ["before_claim", "before_execute", "before_return"])
        self.assertNotIn("RECHECK_EXCEPTION_MARKER_9911", json.dumps(raised, ensure_ascii=False))
        raised_receipt = self.store.get(BUCKET, JOB, prepare_program_call(materials, trim_request).op_key)
        self.assertEqual(raised_receipt["state"], "cancelled")
        self.assertEqual(raised_receipt["audit"]["message"], program_dispatch.MESSAGE_REVOKED)
        combined_raised = json.dumps(raised, ensure_ascii=False) + json.dumps(raised_receipt, ensure_ascii=False) + _db_dump(self.world)
        self.assertNotIn("RECHECK_EXCEPTION_MARKER_9911", combined_raised)

    def test_reused_completed_result_is_withheld_when_recheck_fails(self):
        materials = {"m1": _mat("已完成复用测试正文")}
        request = _req()
        marker = "REUSED_SECRET_OUTPUT_MARKER_42"
        executions = []

        def impl(call, artifact_root, work_root):
            executions.append(1)
            return _result_for(call, output={"secret": marker}, stdout=marker)

        first = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["output"], {"secret": marker})
        self.assertEqual(len(executions), 1)

        ctx: list[dict] = []
        denied = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request,
            recheck=lambda context: ctx.append(dict(context)) or context["phase"] == "before_claim",
            executor_factory=_fake_factory(impl))
        self.assertEqual(denied["status"], "revoked")
        self.assertIs(denied["ok"], False)
        self.assertIsNone(denied["output"])
        self.assertEqual(denied["artifacts"], [])
        self.assertEqual(denied["error_code"], "authorization_revoked")
        self.assertIs(denied["reused"], True)
        self.assertEqual(denied["message"], program_dispatch.MESSAGE_REVOKED)
        self.assertEqual(denied["attempt"], 1)
        self.assertNotIn(marker, json.dumps(denied, ensure_ascii=False))
        self.assertEqual([item["phase"] for item in ctx], ["before_claim", "before_return"])
        self.assertIsNone(ctx[0]["attempt"])
        self.assertIs(ctx[0]["acquired"], False)
        self.assertEqual(ctx[1]["attempt"], 1)
        self.assertIs(ctx[1]["acquired"], False)
        self.assertEqual(len(executions), 1, "已完成复用不得再次执行")
        self.assertEqual(self.store.get(BUCKET, JOB, first["op_key"])["state"], "completed")

        allowed_again = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(allowed_again["status"], "completed")
        self.assertIs(allowed_again["reused"], True)
        self.assertEqual(allowed_again["output"], {"secret": marker})
        self.assertEqual(len(executions), 1)

    # ---------------------------------------------------------------- 失败/取消/重试/并发

    def test_failed_result_is_terminal_requires_explicit_retry_and_increments_attempt(self):
        materials = {"m1": _mat("失败重试测试正文")}
        request = _req()
        outcomes = ["failed", "completed"]
        executions = []

        def impl(call, artifact_root, work_root):
            executions.append(call.program)
            if outcomes.pop(0) == "failed":
                return _result_for(call, ok=False, status="failed", error_code="program_error", message="合成程序失败")
            return _result_for(call, output={"recovered": True})

        first = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(first["status"], "failed")
        self.assertIs(first["ok"], False)
        self.assertIsNone(first["output"])
        self.assertEqual(first["artifacts"], [])
        self.assertEqual(first["error_code"], "program_error")
        self.assertEqual(first["message"], program_dispatch.MESSAGE_FAILED)
        self.assertNotIn("合成程序失败", json.dumps(first, ensure_ascii=False))
        self.assertEqual(first["attempt"], 1)
        self.assertIs(first["reused"], False)
        self.assertEqual(len(executions), 1)
        receipt = self.store.get(BUCKET, JOB, first["op_key"])
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["error_code"], "program_error")
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_FAILED)
        self.assertNotIn("合成程序失败", json.dumps(receipt, ensure_ascii=False))
        self.assertEqual(receipt["attempt"], 1)

        # 未显式 retry：只复用失败终态，不调用执行器、不新增尝试。
        passive_ctx: list[dict] = []
        passive = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(passive_ctx),
            executor_factory=_fake_factory(impl))
        self.assertEqual(passive["status"], "failed")
        self.assertEqual(passive["error_code"], "program_error")
        self.assertEqual(passive["message"], program_dispatch.MESSAGE_FAILED)
        self.assertIsNone(passive["output"])
        self.assertIs(passive["reused"], True)
        self.assertEqual(passive["attempt"], 1)
        self.assertEqual(len(executions), 1)
        self.assertEqual([item["phase"] for item in passive_ctx], ["before_claim", "before_return"])
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)

        # 显式 retry 才创建 attempt 2 并执行一次。
        retried = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            retry=True, executor_factory=_fake_factory(impl))
        self.assertEqual(retried["status"], "completed")
        self.assertIs(retried["ok"], True)
        self.assertIs(retried["reused"], False)
        self.assertEqual(retried["attempt"], 2)
        self.assertEqual(retried["output"], {"recovered": True})
        self.assertEqual(len(executions), 2)
        history = self.store.records(BUCKET, JOB)
        self.assertEqual([(row["attempt"], row["state"]) for row in history], [(1, "failed"), (2, "completed")])

    def test_unknown_error_code_and_raw_message_are_normalized_to_safe_values(self):
        materials = {"m1": _mat("异常文本脱敏测试正文")}
        request = _req()
        raw_code = "private_exception_marker_abc"
        raw_message = "RAW_EXCEPTION_DETAIL_MARKER_SHOULD_NOT_APPEAR"

        def impl(call, artifact_root, work_root):
            return _result_for(call, ok=False, status="failed", error_code=raw_code, message=raw_message)

        result = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "program_error")
        self.assertEqual(result["message"], program_dispatch.MESSAGE_FAILED)
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(raw_code, serialized)
        self.assertNotIn(raw_message, serialized)
        receipt = self.store.get(BUCKET, JOB, result["op_key"])
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["error_code"], "program_error")
        self.assertEqual(receipt["audit"]["error_code"], "program_error")
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_FAILED)
        combined = json.dumps(receipt, ensure_ascii=False) + _db_dump(self.world)
        self.assertNotIn(raw_code, combined)
        self.assertNotIn(raw_message, combined)

    def test_cancel_token_terminal_and_explicit_retry_with_real_program(self):
        materials = {"m1": _mat("取消后重试的合成正文")}
        request = _req(params={"normalization": "exact"})
        token = CancelToken()
        token.cancel("合成任务取消")
        first_ctx: list[dict] = []
        cancelled = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request,
            recheck=self._always_true(first_ctx), cancel_token=token)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIs(cancelled["ok"], False)
        self.assertIsNone(cancelled["output"])
        self.assertEqual(cancelled["artifacts"], [])
        self.assertEqual(cancelled["error_code"], "cancelled")
        self.assertEqual(cancelled["message"], program_dispatch.MESSAGE_CANCELLED)
        self.assertNotIn("合成任务取消", json.dumps(cancelled, ensure_ascii=False),
                         "不得在公开 message 回显取消原因原文/原始异常")
        self.assertEqual(cancelled["attempt"], 1)
        self.assertIs(cancelled["reused"], False)
        self.assertEqual([item["phase"] for item in first_ctx],
                         ["before_claim", "before_execute", "before_return"])
        receipt = self.store.get(BUCKET, JOB, cancelled["op_key"])
        self.assertEqual(receipt["state"], "cancelled")
        self.assertEqual(receipt["error_code"], "cancelled")
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_CANCELLED)
        self.assertIsNone(receipt["output"])

        reused_ctx: list[dict] = []
        reused = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(reused_ctx))
        self.assertEqual(reused["status"], "cancelled")
        self.assertIs(reused["reused"], True)
        self.assertEqual(reused["attempt"], 1)
        self.assertIsNone(reused["output"])
        self.assertEqual(reused["message"], program_dispatch.MESSAGE_CANCELLED)
        self.assertEqual([item["phase"] for item in reused_ctx], ["before_claim", "before_return"])

        retried_ctx: list[dict] = []
        completed = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(retried_ctx), retry=True)
        self.assertEqual(completed["status"], "completed")
        self.assertIs(completed["reused"], False)
        self.assertEqual(completed["attempt"], 2)
        self.assertEqual(completed["output"]["normalization"], "exact")
        self.assertEqual([item["phase"] for item in retried_ctx],
                         ["before_claim", "before_execute", "before_return"])
        history = self.store.records(BUCKET, JOB)
        self.assertEqual([(row["attempt"], row["state"]) for row in history], [(1, "cancelled"), (2, "completed")])

    def test_executor_failure_and_receipt_rejection_end_in_safe_terminal_not_started(self):
        materials = {"m1": _mat("执行失败安全终态正文")}
        request = _req()
        exec_ctx: list[dict] = []

        def raising(call, artifact_root, work_root):
            raise RuntimeError("EXECUTOR_EXCEPTION_SENSITIVE_MARKER_7A")

        failed = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request, recheck=self._always_true(exec_ctx),
            executor_factory=_fake_factory(raising))
        self.assertEqual(failed["status"], "failed")
        self.assertIs(failed["ok"], False)
        self.assertIsNone(failed["output"])
        self.assertEqual(failed["artifacts"], [])
        self.assertEqual(failed["error_code"], "executor_error")
        self.assertEqual(failed["message"], program_dispatch.MESSAGE_FAILED)
        self.assertNotIn("EXECUTOR_EXCEPTION_SENSITIVE_MARKER_7A", json.dumps(failed, ensure_ascii=False))
        self.assertEqual(failed["attempt"], 1)
        self.assertIs(failed["reused"], False)
        self.assertEqual([item["phase"] for item in exec_ctx],
                         ["before_claim", "before_execute", "before_return"])
        receipt = self.store.get(BUCKET, JOB, failed["op_key"])
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["error_code"], "executor_error")
        self.assertEqual(receipt["audit"]["message"], program_dispatch.MESSAGE_FAILED)
        self.assertEqual(receipt["attempt"], 1)
        self.assertIsNone(receipt["output"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertNotIn("EXECUTOR_EXCEPTION_SENSITIVE_MARKER_7A",
                         json.dumps(receipt, ensure_ascii=False) + _db_dump(self.world))
        self.assertEqual(len(self.store.records(BUCKET, JOB)), 1)

        # 回执存储拒绝真实结果（如较小的输出上限）时必须转为安全 failed 终态，不能遗留 started。
        small_world = Path(self._tmp.name) / "small.db"
        small_store = ProgramReceiptStore(small_world, max_output_bytes=32)
        trim_request = _req(params={"normalization": "trim"})

        def oversized(call, artifact_root, work_root):
            return _result_for(call, output={"message": "x" * 80})

        rejected = program_dispatch.run_registered(
            small_store, BUCKET, JOB, materials, trim_request, recheck=lambda context: True,
            executor_factory=_fake_factory(oversized))
        self.assertEqual(rejected["status"], "failed")
        self.assertEqual(rejected["error_code"], "receipt_persist_failed")
        self.assertEqual(rejected["message"], program_dispatch.MESSAGE_FAILED)
        self.assertIsNone(rejected["output"])
        self.assertEqual(rejected["artifacts"], [])
        self.assertEqual(rejected["attempt"], 1)
        small_receipt = small_store.get(BUCKET, JOB, rejected["op_key"])
        self.assertEqual(small_receipt["state"], "failed")
        self.assertEqual(small_receipt["error_code"], "receipt_persist_failed")
        self.assertIsNone(small_receipt["output"])
        self.assertIsNone(small_receipt["audit"]["output_sha256"])
        self.assertEqual(len(small_store.records(BUCKET, JOB)), 1)

        # 执行器工厂本身异常也不得遗留 started。
        broken_world = Path(self._tmp.name) / "broken.db"
        broken_store = ProgramReceiptStore(broken_world)

        def broken_factory(work_root, artifact_root):
            raise RuntimeError("FACTORY_EXCEPTION_MARKER_5E")

        broken = program_dispatch.run_registered(
            broken_store, BUCKET, JOB, materials, _req(params={"normalization": "exact"}),
            recheck=lambda context: True, executor_factory=broken_factory)
        self.assertEqual(broken["status"], "failed")
        self.assertEqual(broken["error_code"], "executor_error")
        self.assertEqual(broken["message"], program_dispatch.MESSAGE_FAILED)
        self.assertNotIn("FACTORY_EXCEPTION_MARKER_5E", json.dumps(broken, ensure_ascii=False))
        broken_receipt = broken_store.get(BUCKET, JOB, broken["op_key"])
        self.assertEqual(broken_receipt["state"], "failed")
        self.assertNotIn("FACTORY_EXCEPTION_MARKER_5E", json.dumps(broken_receipt, ensure_ascii=False))

    def test_concurrent_run_does_not_double_execute_or_hold_write_lock_while_executing(self):
        materials = {"m1": _mat("并发执行合成材料正文")}
        request = _req()
        entered = threading.Event()
        release = threading.Event()
        executions: list[str] = []

        def impl(call, artifact_root, work_root):
            executions.append(call.program)
            entered.set()
            if not release.wait(15):
                raise RuntimeError("fake executor wait timed out")
            return _result_for(call, output={"concurrent": "ok"})

        factory = _fake_factory(impl)
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(program_dispatch.run_registered(
                    self.store, BUCKET, JOB, materials, request,
                    recheck=lambda context: True, executor_factory=factory))
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=worker, name="dispatch-owner")
        thread.start()
        self.assertTrue(entered.wait(15), "首个调用应已领取并进入执行")
        # 执行阻塞期间不持有工作库写连接：第二调用应及时原子 start 失败领取并返回 running。
        second_ctx: list[dict] = []
        second = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request,
            recheck=self._always_true(second_ctx), executor_factory=factory)
        self.assertEqual(second["status"], "running")
        self.assertIs(second["ok"], False)
        self.assertIsNone(second["output"])
        self.assertEqual(second["artifacts"], [])
        self.assertIsNone(second["error_code"])
        self.assertEqual(second["message"], program_dispatch.MESSAGE_RUNNING)
        self.assertEqual(second["attempt"], 1)
        self.assertIs(second["reused"], True)
        self.assertEqual([item["phase"] for item in second_ctx], ["before_claim", "before_return"])
        self.assertIsNone(second_ctx[0]["attempt"])
        self.assertIs(second_ctx[0]["acquired"], False)
        self.assertEqual(second_ctx[1]["attempt"], 1)
        self.assertIs(second_ctx[1]["acquired"], False)
        self.assertEqual(executions, [FP], "运行中的尝试不得被第二个调用重复执行")
        prepared = prepare_program_call(materials, request)
        self.assertEqual(self.store.get(BUCKET, JOB, prepared.op_key)["state"], "started")

        release.set()
        thread.join(30)
        self.assertFalse(thread.is_alive(), "首个执行应正常完成")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["status"], "completed")
        self.assertIs(first["reused"], False)
        self.assertEqual(first["output"], {"concurrent": "ok"})
        self.assertEqual(executions, [FP])
        self.assertEqual(self.store.get(BUCKET, JOB, prepared.op_key)["state"], "completed")
        third = program_dispatch.run_registered(
            self.store, BUCKET, JOB, materials, request,
            recheck=lambda context: True, executor_factory=factory)
        self.assertEqual(third["status"], "completed")
        self.assertIs(third["reused"], True)
        self.assertEqual(third["output"], {"concurrent": "ok"})
        self.assertEqual(executions, [FP])

    # ---------------------------------------------------------------- 产物文件校验与清理顺序

    def test_valid_artifacts_are_verified_persisted_before_temporary_directory_cleanup(self):
        materials = {"m1": _mat("产物验证正例正文")}
        request = _req()
        prepared = prepare_program_call(materials, request)
        store = _ObservingStore(self.world)
        observed_paths: list[Path] = []
        store.observe_paths = observed_paths
        raw_report = b'{"answer":42}\n'
        raw_data = bytes(range(16))
        paths: dict[str, Path] = {}
        call_id = "c" * 32

        def impl(call, artifact_root, work_root):
            call_dir = artifact_root / call_id
            call_dir.mkdir(parents=True, exist_ok=True)
            report = call_dir / "report.json"
            data = call_dir / "data.bin"
            report.write_bytes(raw_report)
            data.write_bytes(raw_data)
            observed_paths.extend([report, data])
            paths.update(root=artifact_root, work=work_root)
            artifacts = (
                _artifact("report.json", raw_report, call_id, media_type="application/json"),
                _artifact("data.bin", raw_data, call_id),
            )
            return _result_for(call, output={"answer": 42}, artifacts=artifacts, call_id=call_id)

        result = program_dispatch.run_registered(
            store, BUCKET, JOB, materials, request, recheck=lambda context: True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"], {"answer": 42})
        self.assertEqual(result["artifacts"], [
            {"name": "report.json", "media_type": "application/json",
             "sha256": _sha(raw_report), "size_bytes": len(raw_report)},
            {"name": "data.bin", "media_type": "application/octet-stream",
             "sha256": _sha(raw_data), "size_bytes": len(raw_data)},
        ])
        for item in result["artifacts"]:
            self.assertNotIn("relative_path", item)
            self.assertNotIn("path", item)
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(str(paths["root"]), serialized)
        receipt = store.get(BUCKET, JOB, prepared.op_key)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["artifacts"], result["artifacts"])
        self.assertEqual(store.artifact_bytes(BUCKET, JOB, prepared.op_key, "report.json"), raw_report)
        self.assertEqual(store.artifact_bytes(BUCKET, JOB, prepared.op_key, "data.bin", attempt=1), raw_data)

        self.assertEqual(len(store.finish_observations), 1)
        self.assertEqual(store.finish_observations[0], [(str(path), True) for path in observed_paths],
                         "store.finish 落库当时产物文件必须仍在本次临时目录中")
        for path in observed_paths:
            self.assertFalse(path.exists(), "回执落库后应清理临时产物文件")
        self.assertFalse(paths["root"].exists())
        self.assertFalse(paths["work"].exists())
        self.assertFalse(paths["root"].parent.exists(), "整个 TemporaryDirectory 应在落库后清理")

    def _run_attack(self, name: str, builder, expected_code: str):
        world = Path(self._tmp.name) / f"attack-{name}.db"
        store = ProgramReceiptStore(world)
        materials = {"m1": _mat(f"产物攻击材料-{name}")}
        request = _req(params={"normalization": "exact"})
        prepared = prepare_program_call(materials, request)
        phases: list[str] = []
        leaked_paths: list[Path] = []

        def impl(call, artifact_root, work_root):
            return builder(call, artifact_root, work_root, leaked_paths)

        result = program_dispatch.run_registered(
            store, BUCKET, JOB, materials, request,
            recheck=lambda context: phases.append(context["phase"]) or True,
            executor_factory=_fake_factory(impl))
        self.assertEqual(result["status"], "failed", f"{name}: {result}")
        self.assertIs(result["ok"], False)
        self.assertIsNone(result["output"])
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(result["error_code"], expected_code)
        self.assertIs(result["reused"], False)
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(phases, ["before_claim", "before_execute", "before_return"])
        receipt = store.get(BUCKET, JOB, prepared.op_key)
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["error_code"], expected_code)
        self.assertEqual(receipt["attempt"], 1)
        self.assertIsNone(receipt["output"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertIsNone(receipt["output_sha256"])
        self.assertEqual(receipt["audit"]["stdout"], "")
        self.assertEqual(len(store.records(BUCKET, JOB)), 1)
        for path in leaked_paths:
            self.assertFalse(path.exists(), f"{name}: 临时产物应清理")
        return result, receipt, store

    def test_artifact_links_and_path_escapes_are_rejected_without_reading_or_leaking(self):
        outside = Path(tempfile.mkdtemp(prefix="wxbot-dispatch-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        raw_marker = b"HARDLINK_SENSITIVE_FILE_MARKER_4D2"
        output_marker = "OUTPUT_SHOULD_NEVER_BE_RETURNED_ON_ARTIFACT_FAILURE"
        external = outside / "outside-secret.txt"
        external.write_bytes(raw_marker)

        def hardlink_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "d" * 32
            target = artifact_root / call_id / "linked.bin"
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(external, target)
            leaked_paths.append(target)
            return _result_for(
                call, output={"secret": output_marker},
                artifacts=(_artifact("linked.bin", raw_marker, call_id),), call_id=call_id)

        result, receipt, store = self._run_attack("hardlink", hardlink_builder, "artifact_link_rejected")
        self.assertEqual(external.read_bytes(), raw_marker, "外部硬链接目标不得被修改或删除")
        combined = json.dumps(result, ensure_ascii=False) + json.dumps(receipt, ensure_ascii=False) + _db_dump(store.world_path)
        self.assertNotIn(raw_marker.decode("ascii"), combined)
        self.assertNotIn(output_marker, combined)
        self.assertIsNone(store.artifact_bytes(BUCKET, JOB, receipt["op_key"], "linked.bin"))

        # 符号链接（若本机允许创建）：同样拒绝，且不读目标。
        probe_link = outside / "probe-link.txt"
        symlink_supported = True
        try:
            os.symlink(external, probe_link)
        except (OSError, NotImplementedError):
            symlink_supported = False
        if symlink_supported:
            probe_link.unlink(missing_ok=True)

            def symlink_builder(call, artifact_root, work_root, leaked_paths):
                call_id = "5" * 32
                target = artifact_root / call_id / "symlinked.bin"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(external, target)
                leaked_paths.append(target)
                return _result_for(
                    call, output={"secret": output_marker},
                    artifacts=(_artifact("symlinked.bin", raw_marker, call_id),), call_id=call_id)

            result_s, receipt_s, store_s = self._run_attack(
                "symlink", symlink_builder, "artifact_link_rejected")
            combined_s = json.dumps(result_s, ensure_ascii=False) + json.dumps(receipt_s, ensure_ascii=False) + _db_dump(store_s.world_path)
            self.assertNotIn(raw_marker.decode("ascii"), combined_s)
            self.assertEqual(external.read_bytes(), raw_marker)

        # relative_path 越出本调用目录：拒绝且不触碰外部文件。
        escape_marker = b"PATH_ESCAPE_OUTSIDE_FILE_MARKER_9A7"
        outside_escape = outside / "escape.txt"
        outside_escape.write_bytes(escape_marker)

        def escape_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "e" * 32
            artifact = Artifact(
                name="escape.txt", media_type="text/plain", sha256=_sha(escape_marker),
                size_bytes=len(escape_marker), relative_path="../escape.txt",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,), call_id=call_id)

        result_e, receipt_e, store_e = self._run_attack("escape", escape_builder, "artifact_path_rejected")
        combined_e = json.dumps(result_e, ensure_ascii=False) + json.dumps(receipt_e, ensure_ascii=False) + _db_dump(store_e.world_path)
        self.assertNotIn(escape_marker.decode("ascii"), combined_e)
        self.assertEqual(outside_escape.read_bytes(), escape_marker)

        # call_id 本身带路径穿越：同样拒绝。
        def callid_builder(call, artifact_root, work_root, leaked_paths):
            artifact = Artifact(
                name="escape.txt", media_type="text/plain", sha256=_sha(escape_marker),
                size_bytes=len(escape_marker), relative_path="../escape.txt",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,),
                               call_id="../../outside")

        self._run_attack("callid", callid_builder, "artifact_path_rejected")

    def test_artifact_size_digest_missing_and_limits_are_rejected_with_safe_terminal(self):
        output_marker = "UNTRUSTED_OUTPUT_ON_BAD_ARTIFACT_MARKER"

        def size_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "f" * 32
            raw = b"12345"
            target = artifact_root / call_id / "size.bin"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            leaked_paths.append(target)
            artifact = Artifact(
                name="size.bin", media_type="application/octet-stream", sha256=_sha(raw),
                size_bytes=len(raw) + 1, relative_path=f"{call_id}/size.bin",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,), call_id=call_id)

        _, _, _ = self._run_attack("size", size_builder, "artifact_size_mismatch")

        good_marker = b"GOOD_ARTIFACT_CONTENT_MARKER_A1"
        evil_marker = b"EVIL_ARTIFACT_CONTENT_MARKER_A1"

        def digest_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "6" * 32
            target = artifact_root / call_id / "digest.bin"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(evil_marker)
            leaked_paths.append(target)
            artifact = Artifact(
                name="digest.bin", media_type="application/octet-stream", sha256=_sha(good_marker),
                size_bytes=len(good_marker), relative_path=f"{call_id}/digest.bin",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,), call_id=call_id)

        result_d, receipt_d, store_d = self._run_attack("digest", digest_builder, "artifact_digest_mismatch")
        combined_d = json.dumps(result_d, ensure_ascii=False) + json.dumps(receipt_d, ensure_ascii=False) + _db_dump(store_d.world_path)
        self.assertNotIn(evil_marker.decode("ascii"), combined_d)
        self.assertNotIn(good_marker.decode("ascii"), combined_d)

        def missing_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "7" * 32
            raw = b"never-written"
            artifact = Artifact(
                name="missing.bin", media_type="application/octet-stream", sha256=_sha(raw),
                size_bytes=len(raw), relative_path=f"{call_id}/missing.bin",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,), call_id=call_id)

        self._run_attack("missing", missing_builder, "artifact_missing")

        def count_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "8" * 32
            artifacts = []
            for index in range(3):  # content.fingerprint spec.max_artifacts == 2
                raw = f"tiny-{index}".encode()
                target = artifact_root / call_id / f"f{index}.txt"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                leaked_paths.append(target)
                artifacts.append(_artifact(f"f{index}.txt", raw, call_id))
            return _result_for(call, output={"secret": output_marker}, artifacts=tuple(artifacts), call_id=call_id)

        self._run_attack("count", count_builder, "artifact_limit_exceeded")

        def oversized_builder(call, artifact_root, work_root, leaked_paths):
            call_id = "9" * 32
            artifact = Artifact(
                name="huge.bin", media_type="application/octet-stream",
                sha256="sha256:" + "0" * 64, size_bytes=256 * 1024 + 1,
                relative_path=f"{call_id}/huge.bin",
            )
            return _result_for(call, output={"secret": output_marker}, artifacts=(artifact,), call_id=call_id)

        self._run_attack("oversized", oversized_builder, "artifact_too_large")


if __name__ == "__main__":
    unittest.main(verbosity=2)
