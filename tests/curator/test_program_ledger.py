"""R5 · 工作库程序回执存储原语回归；仅临时合成库与内存 ProgramResult，不执行脚本或模型。"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

try:
    from wxbot_studio.curator import program_ledger
    _IMPORT_ERROR: BaseException | None = None
except Exception as exc:  # 先红：缺实现时逐项报错，不把一个 ImportError 计成全文件唯一失败。
    program_ledger = None
    _IMPORT_ERROR = exc

from wxbot_studio.curator.program_runtime import Artifact, ProgramResult
from wxbot_studio.curator.programs import PROTOCOL_VERSION, canonical_json, sha256_text
from wxbot_studio.storage import worklog

RECEIPT_TABLE = "studio_program_receipts"
ARTIFACT_TABLE = "studio_program_receipt_artifacts"
PROGRAM = "content.fingerprint"
VERSION = "1.0.0"
BUCKET_A = hashlib.sha256(b"wxbot-test/binding/account-a/group-1").hexdigest()
BUCKET_B = hashlib.sha256(b"wxbot-test/binding/account-b/group-1").hexdigest()
INPUT = {
    "items": [
        {"id": "a", "text": "原始输入正文_RAW_INPUT_TEXT_SHOULD_NOT_BE_STORED_314159"},
        {"id": "b", "text": "第二项"},
    ],
    "normalization": "raw",
}
INPUT_SHA = sha256_text(canonical_json(INPUT))
INPUT_SHA_2 = sha256_text(canonical_json({"items": [{"id": "a", "text": "changed"}]}))
FIXED_STARTED = "2026-12-21T01:00:00.000Z"
FIXED_FINISHED = "2026-12-21T01:00:01.000Z"
HOST_RELATIVE_PATH = "C:/Users/Example/private-host/artifact-root/call/report.txt"


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _canon_bytes(value) -> bytes:
    return canonical_json(value).encode("utf-8")


def _output(tag: str = "v1") -> dict:
    return {
        "normalization": "raw",
        "items": [{"id": "a", "content_sha256": _sha(b"hello"), "tag": tag}],
        "summary": {"item_count": 1, "tag": tag},
    }


def _artifact(name: str, raw: bytes, media_type: str = "application/octet-stream",
              relative_path: str = HOST_RELATIVE_PATH) -> Artifact:
    return Artifact(name=name, media_type=media_type, sha256=_sha(raw), size_bytes=len(raw),
                    relative_path=relative_path)


def _result(
    *,
    program: str = PROGRAM,
    version: str = VERSION,
    input_sha: str = INPUT_SHA,
    output=None,
    ok: bool = True,
    status: str | None = None,
    artifacts=(),
    call_id: str = "1" * 32,
    purpose: str = "核对合成内容指纹",
    input_refs=("snapshot:test:v1",),
    scope=None,
    limits=None,
    stdout: str = "",
    stderr: str = "",
    error_code: str | None = None,
    message: str = "",
    exit_code: int | None = None,
    started_at: str = FIXED_STARTED,
    finished_at: str = FIXED_FINISHED,
) -> ProgramResult:
    if status is None:
        status = "succeeded" if ok else "failed"
    if ok:
        if output is None:
            output = _output()
        raw_output = _canon_bytes(output)
        output_sha, output_bytes = _sha(raw_output), len(raw_output)
        exit_code = 0 if exit_code is None else exit_code
        message = ""
        error_code = None
    else:
        output = None
        output_sha, output_bytes = None, None
        if error_code is None:
            error_code = "cancelled" if status == "cancelled" else "program_error"
        if not message:
            message = "合成取消" if status == "cancelled" else "合成程序失败"
        if exit_code is None and status != "cancelled":
            exit_code = 1
    stdout_bytes = len(stdout.encode("utf-8"))
    stderr_bytes = len(stderr.encode("utf-8"))
    return ProgramResult(
        call_id=call_id,
        program=program,
        version=version,
        status=status,
        ok=ok,
        output=output,
        error_code=error_code,
        message=message,
        output_sha256=output_sha,
        output_bytes=output_bytes,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        stdout_truncated=False,
        stderr_truncated=False,
        artifacts=tuple(artifacts),
        duration_ms=12,
        started_at=started_at,
        finished_at=finished_at,
        protocol_version=PROTOCOL_VERSION,
        purpose=purpose,
        input_refs=tuple(input_refs),
        input_sha256=input_sha,
        input_bytes=len(_canon_bytes(INPUT)),
        read_scope=("items", "normalization"),
        scope=dict(scope or {"snapshot_version": "sv-1", "permission_digest": "perm-digest-1"}),
        limits=dict(limits or {"timeout_seconds": 8.0, "max_output_bytes": 262144}),
        workspace_cleaned=True,
    )


RAW_INPUT_MARKER = "RAW_INPUT_EXTRA_FIELD_MUST_NOT_BE_STORED_314159"
REASONING_MARKER = "PRIVATE_REASONING_MUST_NOT_BE_STORED_271828"
KEY_MARKER = "sk-SYNTHETIC-SECRET-MUST-NOT-BE-STORED-161803"
HOST_PATH_MARKER = "C:/Users/Example/HOST_PATH_MUST_NEVER_BE_STORED_141421"


class _LeakyResult(ProgramResult):
    """替身：模拟调用方/未来实现把私有字段或宿主路径塞进 audit/envelope。"""

    def audit_record(self):
        record = super().audit_record()
        record.update({
            "raw_input": {"marker": RAW_INPUT_MARKER},
            "reasoning": REASONING_MARKER,
            "api_key": KEY_MARKER,
            "host_path": HOST_PATH_MARKER,
            "private_reasoning": REASONING_MARKER,
        })
        record["artifacts"] = [dict(item, relative_path=HOST_PATH_MARKER) for item in record["artifacts"]]
        return record

    def tool_envelope(self):
        envelope = super().tool_envelope()
        envelope.update({
            "raw_input": RAW_INPUT_MARKER,
            "reasoning": REASONING_MARKER,
            "api_key": KEY_MARKER,
            "host_path": HOST_PATH_MARKER,
        })
        if "artifacts" in envelope:
            envelope["artifacts"] = [dict(item, relative_path=HOST_PATH_MARKER)
                                     for item in envelope["artifacts"]]
        return envelope


def _leaky(result: ProgramResult) -> _LeakyResult:
    return _LeakyResult(**{field.name: getattr(result, field.name) for field in dataclasses.fields(ProgramResult)})


def _record(value: dict) -> dict:
    """返回持久回执本体，去掉仅 start 领取结果携带的 acquired。"""
    return {key: item for key, item in value.items() if key != "acquired"}


def _db_rows_dump(world_path: Path) -> str:
    connection = sqlite3.connect(worklog.location(world_path))
    try:
        parts: list[str] = []
        for table in (RECEIPT_TABLE, ARTIFACT_TABLE):
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists:
                for row in connection.execute("SELECT * FROM " + table):
                    parts.append(repr(tuple(row)))
        return "\n".join(parts)
    finally:
        connection.close()


class ProgramReceiptLedgerTest(unittest.TestCase):
    def setUp(self):
        if program_ledger is None:
            self.fail(f"program_ledger 尚未实现（红测基线）：{_IMPORT_ERROR!r}")
        self.assertEqual(program_ledger.RECEIPT_TABLE, RECEIPT_TABLE)
        self.assertEqual(program_ledger.ARTIFACT_TABLE, ARTIFACT_TABLE)
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-program-ledger-")
        self.addCleanup(self._tmp.cleanup)
        self.world = Path(self._tmp.name) / "world.db"
        self.store = program_ledger.ProgramReceiptStore(self.world)

    def _raises_code(self, code: str, error_type, function, *args, **kwargs):
        with self.assertRaises(error_type) as caught:
            function(*args, **kwargs)
        self.assertEqual(getattr(caught.exception, "code", None), code, str(caught.exception))
        return caught.exception

    def _start(self, op_key: str = "op-1", *, bucket: str = BUCKET_A, job: str = "job-1", **overrides):
        params = dict(
            program=PROGRAM,
            version=VERSION,
            input_sha256=INPUT_SHA,
            public_args={"stage": "test"},
            input_refs=("snapshot:test:v1",),
            purpose="核对合成内容指纹",
        )
        params.update(overrides)
        return self.store.start(bucket, job, op_key, **params)

    # ---------------------------------------------------------------- 只读、重开

    def test_read_only_missing_work_db_or_table_returns_empty_and_creates_nothing(self):
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [])
        self.assertIsNone(self.store.get(BUCKET_A, "job-1", "op-1"))
        self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "report.txt"))
        self.assertFalse(worklog.location(self.world).exists(), "只读回读不得创建工作库")

        with worklog.open_work(self.world, write=True) as conn:
            self.assertFalse(worklog.exists(conn, RECEIPT_TABLE))
        db = worklog.location(self.world)
        self.assertTrue(db.is_file())

        def ledger_schema_names():
            connection = sqlite3.connect(db)
            try:
                return sorted(
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE name LIKE 'studio_program_receipt%'"
                    )
                )
            finally:
                connection.close()

        before = ledger_schema_names()
        self.assertEqual(before, [])
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [])
        self.assertIsNone(self.store.get(BUCKET_A, "job-1", "op-1"))
        self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "report.txt"))
        self.assertEqual(ledger_schema_names(), before, "未建表只读不得建表或建索引")

    def test_start_complete_persists_across_reopen_and_returns_verified_bytes(self):
        raw_artifact = "合成产物字节：报告第一行\n第二行\n".encode("utf-8")
        artifact = _artifact("report.txt", raw_artifact, media_type="text/plain; charset=utf-8")
        result = _result(artifacts=(artifact,), stdout="处理完成\n")
        public_args = {"normalization": "raw", "limit": 3}

        started = self.store.start(
            BUCKET_A, "job-1", "op-1", program=PROGRAM, version=VERSION, input_sha256=INPUT_SHA,
            public_args=public_args, input_refs=("snapshot:test:v1", "object:7@v2"),
            purpose="核对合成内容指纹",
        )
        self.assertTrue(started["acquired"], "首个 start 必须显式领取成功")
        self.assertEqual(started["schema"], program_ledger.RECEIPT_SCHEMA)
        self.assertEqual(started["state"], "started")
        self.assertEqual(started["attempt"], 1)
        self.assertEqual(started["bucket"], BUCKET_A)
        self.assertEqual(started["job"], "job-1")
        self.assertEqual(started["op_key"], "op-1")
        self.assertEqual(started["program"], PROGRAM)
        self.assertEqual(started["program_version"], VERSION)
        self.assertEqual(started["protocol_version"], PROTOCOL_VERSION)
        self.assertEqual(started["input_sha256"], INPUT_SHA)
        self.assertEqual(started["fingerprint"], program_ledger.receipt_fingerprint(PROGRAM, VERSION, INPUT_SHA))
        self.assertRegex(started["fingerprint"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(started["public_args"], public_args)
        self.assertEqual(started["input_refs"], ["snapshot:test:v1", "object:7@v2"])
        self.assertEqual(started["purpose"], "核对合成内容指纹")
        self.assertIsNone(started["audit"])
        self.assertIsNone(started["output"])
        self.assertIsNone(started["output_sha256"])
        self.assertIsNone(started["output_bytes"])
        self.assertIsNone(started["error_code"])
        self.assertIsNone(started["finished_at"])
        self.assertEqual(started["artifacts"], [])

        completed = self.store.finish(BUCKET_A, "job-1", "op-1", 1, result,
                                      artifacts={"report.txt": raw_artifact})
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["attempt"], 1)
        self.assertEqual(completed["output"], result.output)
        self.assertEqual(completed["audit"]["schema"], "w4.program_call.v1")
        self.assertEqual(completed["audit"]["call_id"], result.call_id)
        self.assertEqual(completed["audit"]["status"], "succeeded")
        self.assertTrue(completed["audit"]["ok"])
        self.assertEqual(completed["audit"]["stdout"], "处理完成\n")
        self.assertEqual(completed["audit"]["input_refs"], ["snapshot:test:v1"])
        self.assertEqual(completed["input_refs"], ["snapshot:test:v1"])
        self.assertEqual(completed["audit"]["purpose"], "核对合成内容指纹")
        self.assertEqual(completed["audit"]["input_sha256"], INPUT_SHA)
        self.assertEqual(completed["output_sha256"], _sha(_canon_bytes(result.output)))
        self.assertEqual(completed["output_bytes"], len(_canon_bytes(result.output)))
        self.assertEqual(completed["audit"]["output_sha256"], completed["output_sha256"])
        self.assertEqual(completed["audit"]["output_bytes"], completed["output_bytes"])
        self.assertIsNone(completed["error_code"])
        self.assertTrue(completed["finished_at"])
        expected_meta = [{
            "name": "report.txt", "media_type": artifact.media_type,
            "sha256": artifact.sha256, "size_bytes": len(raw_artifact),
        }]
        self.assertEqual(completed["artifacts"], expected_meta)
        self.assertEqual(completed["audit"]["artifacts"], expected_meta)
        self.assertNotIn("relative_path", completed["artifacts"][0])
        self.assertNotIn("private-host", json.dumps(completed, ensure_ascii=False))
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "report.txt"), raw_artifact)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "report.txt", attempt=1), raw_artifact)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "missing.txt"), None)

        reopened = program_ledger.ProgramReceiptStore(self.world)
        self.assertEqual(reopened.get(BUCKET_A, "job-1", "op-1"), completed)
        self.assertEqual(reopened.get(BUCKET_A, "job-1", "op-1", attempt=1), completed)
        self.assertEqual(reopened.records(BUCKET_A, "job-1"), [completed])
        self.assertEqual(reopened.artifact_bytes(BUCKET_A, "job-1", "op-1", "report.txt"), raw_artifact)

        db = worklog.location(self.world)
        self.assertTrue(db.is_file())
        connection = sqlite3.connect(db)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM " + RECEIPT_TABLE).fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM " + ARTIFACT_TABLE).fetchone()[0], 1)
        finally:
            connection.close()
        self.assertEqual(program_ledger.input_digest(INPUT), INPUT_SHA)

    # ---------------------------------------------------------------- 隔离与指纹

    def test_bucket_and_job_isolation_for_same_op_key(self):
        raw_a, raw_b, raw_c = b"artifact in bucket A job 1", b"artifact in bucket A job 2", b"artifact in bucket B job 1"
        artifacts_specs = {
            "a": _artifact("shared.txt", raw_a, media_type="text/plain"),
            "b": _artifact("shared.txt", raw_b, media_type="text/plain"),
            "c": _artifact("shared.txt", raw_c, media_type="text/plain"),
        }
        self.assertTrue(self._start(op_key="op-same", job="job-1", public_args={"stage": "A1"})["acquired"])
        done_a = self.store.finish(BUCKET_A, "job-1", "op-same", 1,
                                   _result(output=_output("A1"), artifacts=(artifacts_specs["a"],), call_id="a" * 32),
                                   artifacts={"shared.txt": raw_a})
        self.assertTrue(self._start(op_key="op-same", job="job-2", public_args={"stage": "A2"})["acquired"])
        done_b = self.store.finish(BUCKET_A, "job-2", "op-same", 1,
                                   _result(output=_output("A2"), artifacts=(artifacts_specs["b"],), call_id="b" * 32),
                                   artifacts={"shared.txt": raw_b})
        self.assertTrue(self._start(bucket=BUCKET_B, job="job-1", op_key="op-same", program="duplicates.analyze",
                                    version="1.0.1", input_sha256=INPUT_SHA_2,
                                    public_args={"stage": "B1"})["acquired"])
        done_c = self.store.finish(BUCKET_B, "job-1", "op-same", 1,
                                   _result(program="duplicates.analyze", version="1.0.1", input_sha=INPUT_SHA_2,
                                           output=_output("B1"), artifacts=(artifacts_specs["c"],), call_id="c" * 32),
                                   artifacts={"shared.txt": raw_c})

        self.assertEqual(done_a["output"]["summary"]["tag"], "A1")
        self.assertEqual(done_b["output"]["summary"]["tag"], "A2")
        self.assertEqual(done_c["output"]["summary"]["tag"], "B1")
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-same"), done_a)
        self.assertEqual(self.store.get(BUCKET_A, "job-2", "op-same"), done_b)
        self.assertEqual(self.store.get(BUCKET_B, "job-1", "op-same"), done_c)
        self.assertIsNone(self.store.get(BUCKET_B, "job-2", "op-same"))
        self.assertIsNone(self.store.get(BUCKET_A, "job-3", "op-same"))
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [done_a])
        self.assertEqual(self.store.records(BUCKET_A, "job-2"), [done_b])
        self.assertEqual(self.store.records(BUCKET_B, "job-1"), [done_c])
        self.assertEqual(self.store.records(BUCKET_B, "job-2"), [])
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-same", "shared.txt"), raw_a)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-2", "op-same", "shared.txt"), raw_b)
        self.assertEqual(self.store.artifact_bytes(BUCKET_B, "job-1", "op-same", "shared.txt"), raw_c)
        self.assertIsNone(self.store.artifact_bytes(BUCKET_B, "job-2", "op-same", "shared.txt"))
        self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", "op-same", "other.txt"))

        # 同 op_key 但错 bucket/job 的终态不能命中别人的回执，也不得写入任何行。
        self._start(op_key="op-pending", job="job-1")
        pending = self.store.get(BUCKET_A, "job-1", "op-pending")
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_B, "job-1", "op-pending", 1, _result())
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_A, "job-2", "op-pending", 1, _result())
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-pending"), pending)
        self.assertIsNone(self.store.get(BUCKET_B, "job-1", "op-pending"))
        self.assertIsNone(self.store.get(BUCKET_A, "job-2", "op-pending"))
        self.assertEqual(self.store.records(BUCKET_B, "job-1"), [done_c])
        self.assertEqual(self.store.records(BUCKET_A, "job-2"), [done_b])

    def test_same_key_changed_input_or_program_version_conflicts_instead_of_hitting(self):
        fingerprint = program_ledger.receipt_fingerprint(PROGRAM, VERSION, INPUT_SHA)
        self.assertRegex(fingerprint, r"^sha256:[0-9a-f]{64}$")
        self.assertNotEqual(fingerprint, program_ledger.receipt_fingerprint(PROGRAM, VERSION, INPUT_SHA_2))
        self.assertNotEqual(fingerprint, program_ledger.receipt_fingerprint(PROGRAM, "1.0.1", INPUT_SHA))
        self.assertNotEqual(fingerprint, program_ledger.receipt_fingerprint("duplicates.analyze", VERSION, INPUT_SHA))
        self.assertEqual(program_ledger.input_digest(INPUT), INPUT_SHA)
        self.assertNotEqual(program_ledger.input_digest(INPUT), INPUT_SHA_2)

        self._start()
        started = self.store.get(BUCKET_A, "job-1", "op-1")
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self._start, input_sha256=INPUT_SHA_2)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), started)
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self._start, version="1.0.1")
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), started)
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self._start, program="duplicates.analyze")
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), started)
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self._start,
                          input_sha256=INPUT_SHA_2, retry=True)
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [started])

        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, _result(version="1.0.1"))
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, _result(input_sha=INPUT_SHA_2))
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, _result(program="duplicates.analyze"))
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), started)
        self.assertIsNone(started["audit"])
        self.assertIsNone(started["output"])

        good = _result(output=_output("correct"))
        completed = self.store.finish(BUCKET_A, "job-1", "op-1", 1, good)
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["output"], good.output)
        self.assertEqual(completed["fingerprint"], fingerprint)

        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self._start, input_sha256=INPUT_SHA_2)
        self._raises_code("fingerprint_mismatch", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, _result(input_sha=INPUT_SHA_2))
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), completed)

    # ---------------------------------------------------------------- 终态不可覆盖、显式 retry 与历史

    def test_completed_attempt_is_immutable_exact_replay_idempotent_and_not_retryable(self):
        raw = b"immutable-artifact"
        artifact = _artifact("frozen.bin", raw)
        first = _result(output=_output("first"), artifacts=(artifact,), call_id="1" * 32)
        started = self._start()
        self.assertTrue(started["acquired"])
        completed = self.store.finish(BUCKET_A, "job-1", "op-1", 1, first, artifacts={"frozen.bin": raw})
        self.assertEqual(completed["state"], "completed")
        snapshot = self.store.get(BUCKET_A, "job-1", "op-1")
        self.assertEqual(snapshot, completed)

        again = self._start()
        self.assertFalse(again["acquired"], "已有记录时重复 start 不得再次领取执行权")
        self.assertEqual(_record(again), snapshot, "重复 start 不得重置或改动记录")
        replay = self.store.finish(BUCKET_A, "job-1", "op-1", 1, first, artifacts={"frozen.bin": raw})
        self.assertEqual(replay, snapshot, "完全相同的终态重放应幂等返回原记录")

        second = _result(output=_output("second"), artifacts=(artifact,), call_id="2" * 32)
        self._raises_code("terminal_immutable", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, second, artifacts={"frozen.bin": raw})
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), snapshot)
        failed = _result(ok=False, call_id="3" * 32)
        self._raises_code("terminal_immutable", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, failed)
        self._raises_code("terminal_immutable", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, first, artifacts={"frozen.bin": raw},
                          public_args={"stage": "changed"})
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), snapshot)

        # completed 之后 retry=True 也不能再领取新尝试，不得重复已完成操作。
        retry_after_done = self._start(retry=True)
        self.assertFalse(retry_after_done["acquired"])
        self.assertEqual(_record(retry_after_done), snapshot)
        self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 1)
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 2, second, artifacts={"frozen.bin": raw})
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), snapshot)

        # 已完成也不是绕过产物校验的后门：坏产物必须报错而不是伪装成幂等命中。
        self._raises_code("artifact_digest_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
                          BUCKET_A, "job-1", "op-1", 1, first, artifacts={"frozen.bin": b"X" * len(raw)})
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-1"), snapshot)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-1", "frozen.bin"), raw)

        reopened = program_ledger.ProgramReceiptStore(self.world)
        self.assertEqual(reopened.get(BUCKET_A, "job-1", "op-1"), snapshot)
        connection = sqlite3.connect(worklog.location(self.world))
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM " + RECEIPT_TABLE).fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM " + ARTIFACT_TABLE).fetchone()[0], 1)
        finally:
            connection.close()

    def test_failed_and_cancelled_attempts_are_immutable_history_and_retry_increments_attempt(self):
        self._start(op_key="op-fail")
        failed = _result(ok=False, call_id="f" * 32, error_code="program_error", message="合成程序失败")
        record = self.store.finish(BUCKET_A, "job-1", "op-fail", 1, failed)
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["attempt"], 1)
        self.assertEqual(record["error_code"], "program_error")
        self.assertEqual(record["audit"]["status"], "failed")
        self.assertFalse(record["audit"]["ok"])
        self.assertEqual(record["audit"]["message"], "合成程序失败")
        self.assertIsNone(record["output"])
        self.assertIsNone(record["output_sha256"])
        self.assertEqual(record["artifacts"], [])

        # failed 是终态：迟到的成功结果不能直接覆盖 attempt 1；相同重放幂等。
        replay = self.store.finish(BUCKET_A, "job-1", "op-fail", 1, failed)
        self.assertEqual(replay, record)
        self._raises_code("terminal_immutable", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-fail", 1, _result(call_id="g" * 32))
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail"), record)

        # 未显式 retry 的 start 只是回读已有终态，不领取执行权、不递增 attempt。
        passive = self._start(op_key="op-fail")
        self.assertFalse(passive["acquired"])
        self.assertEqual(_record(passive), record)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail")["attempt"], 1)

        # 显式 retry 才创建 attempt 2；attempt 1 的失败回执与产物历史保留。
        retried = self._start(op_key="op-fail", retry=True)
        self.assertTrue(retried["acquired"])
        self.assertEqual(retried["state"], "started")
        self.assertEqual(retried["attempt"], 2)
        self.assertIsNone(retried["audit"])
        self.assertIsNone(retried["finished_at"])
        self.assertIsNone(retried["error_code"])
        self.assertIsNone(retried["output"])
        self.assertEqual(retried["artifacts"], [])
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail", attempt=1), record)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail", attempt=2), _record(retried))
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail"), _record(retried))
        self.assertEqual([item["attempt"] for item in self.store.records(BUCKET_A, "job-1")], [1, 2])
        self.assertEqual(self.store.records(BUCKET_A, "job-1")[0], record)

        # 旧尝试不能覆盖新尝试：迟到 finish(attempt=1) 无论内容都拒绝，且新尝试保持 started。
        good = _result(call_id="g" * 32)
        self._raises_code("stale_attempt", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-fail", 1, good)
        self._raises_code("stale_attempt", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-fail", 1, failed)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail", attempt=1), record)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail", attempt=2), _record(retried))
        # 活动尝试不会被二次 retry 领取。
        active_retry = self._start(op_key="op-fail", retry=True)
        self.assertFalse(active_retry["acquired"])
        self.assertEqual(active_retry["attempt"], 2)
        self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 2)

        done = self.store.finish(BUCKET_A, "job-1", "op-fail", 2, good)
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["attempt"], 2)
        self.assertEqual(done["output"], good.output)
        self.assertEqual(done["call_id"], good.call_id)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-fail", attempt=1), record)
        self.assertEqual(self.store.records(BUCKET_A, "job-1")[0]["state"], "failed")
        self.assertEqual(self.store.records(BUCKET_A, "job-1")[1], done)

        # 取消终态同样按 attempt 不可变，只能显式 retry 开启下一尝试。
        self._start(op_key="op-cancel")
        cancelled_result = _result(ok=False, status="cancelled", call_id="c" * 32,
                                   error_code="cancelled", message="程序被取消")
        cancelled = self.store.finish(BUCKET_A, "job-1", "op-cancel", 1, cancelled_result)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["attempt"], 1)
        self.assertEqual(cancelled["error_code"], "cancelled")
        self.assertFalse(cancelled["audit"]["ok"])
        self.assertEqual(cancelled["audit"]["status"], "cancelled")
        self.assertEqual(cancelled["audit"]["message"], "程序被取消")
        self.assertIsNone(cancelled["output"])
        self.assertNotEqual(cancelled["error_code"], None)
        self.assertEqual(self.store.finish(BUCKET_A, "job-1", "op-cancel", 1, cancelled_result), cancelled)
        self._raises_code("terminal_immutable", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-cancel", 1, _result(call_id="d" * 32))
        self.assertFalse(self._start(op_key="op-cancel")["acquired"])
        retry_cancel = self._start(op_key="op-cancel", retry=True)
        self.assertTrue(retry_cancel["acquired"])
        self.assertEqual(retry_cancel["attempt"], 2)
        self._raises_code("stale_attempt", program_ledger.ReceiptConflict, self.store.finish,
                          BUCKET_A, "job-1", "op-cancel", 1, _result(call_id="e" * 32))
        done_cancel = self.store.finish(BUCKET_A, "job-1", "op-cancel", 2, _result(call_id="h" * 32))
        self.assertEqual(done_cancel["state"], "completed")
        self.assertEqual(done_cancel["attempt"], 2)
        history = self.store.records(BUCKET_A, "job-1")
        self.assertEqual([(item["op_key"], item["attempt"], item["state"]) for item in history], [
            ("op-fail", 1, "failed"), ("op-fail", 2, "completed"),
            ("op-cancel", 1, "cancelled"), ("op-cancel", 2, "completed"),
        ])

        # 失败/取消历史中的产物字节不因重试被清除或混用。
        raw_old = b"failed-attempt-artifact"
        old_artifact = _artifact("old.bin", raw_old)
        self._start(op_key="op-history")
        failed_with_artifact = _result(ok=False, call_id="i" * 32, artifacts=(old_artifact,))
        first_attempt = self.store.finish(BUCKET_A, "job-1", "op-history", 1, failed_with_artifact,
                                          artifacts={"old.bin": raw_old})
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "old.bin"), raw_old)
        self.assertTrue(self._start(op_key="op-history", retry=True)["acquired"])
        raw_new = b"new-attempt-artifact"
        new_artifact = _artifact("new.bin", raw_new)
        second_attempt = self.store.finish(BUCKET_A, "job-1", "op-history", 2,
                                           _result(call_id="j" * 32, artifacts=(new_artifact,)),
                                           artifacts={"new.bin": raw_new})
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-history", attempt=1), first_attempt)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-history", attempt=2), second_attempt)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "old.bin", attempt=1), raw_old)
        self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "old.bin", attempt=2))
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "new.bin", attempt=2), raw_new)
        self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "new.bin", attempt=1))
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-history", "new.bin"), raw_new)

        # 真实执行器在解析版本/校验输入前就失败时会给出 version=None、input_sha256=None；
        # 这类 failed 仍绑定起始指纹（program/protocol 必须匹配），可正常记录而不是被迫丢弃。
        self._start(op_key="op-early-fail")
        early_failed = _result(ok=False, status="failed", version=None, input_sha=None,
                               call_id="k" * 32, error_code="invalid_input", message="输入未通过程序契约")
        early_record = self.store.finish(BUCKET_A, "job-1", "op-early-fail", 1, early_failed)
        self.assertEqual(early_record["state"], "failed")
        self.assertEqual(early_record["attempt"], 1)
        self.assertEqual(early_record["error_code"], "invalid_input")
        self.assertIsNone(early_record["audit"]["version"])
        self.assertIsNone(early_record["audit"]["input_sha256"])
        self.assertEqual(early_record["input_sha256"], INPUT_SHA)
        self.assertEqual(early_record["program_version"], VERSION)

    def test_concurrent_start_acquires_exactly_once(self):
        self._start(op_key="warm-up")
        barrier = threading.Barrier(6)
        results: list[dict] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def worker():
            try:
                store = program_ledger.ProgramReceiptStore(self.world)
                barrier.wait(timeout=10)
                value = store.start(BUCKET_A, "job-race", "op-race", program=PROGRAM, version=VERSION,
                                    input_sha256=INPUT_SHA, public_args={"stage": "race"})
                with guard:
                    results.append(value)
            except BaseException as exc:  # 测试线程内异常交回主线程断言
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, name=f"ledger-start-{index}") for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 6)
        self.assertEqual(sum(1 for item in results if item["acquired"]), 1, "并发 start 只能有一个领取者")
        self.assertTrue(all(item["attempt"] == 1 and item["state"] == "started" for item in results))
        self.assertEqual(len({item["fingerprint"] for item in results}), 1)
        rows = self.store.records(BUCKET_A, "job-race")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "started")
        self.assertFalse(self.store.start(BUCKET_A, "job-race", "op-race", program=PROGRAM, version=VERSION,
                                          input_sha256=INPUT_SHA, retry=True)["acquired"])
        self.assertEqual(len(self.store.records(BUCKET_A, "job-race")), 1)

        # 失败后并发 retry 也只能有一个领取者创建 attempt 2，其余回读同一活动尝试。
        self.store.finish(BUCKET_A, "job-race", "op-race", 1,
                          _result(ok=False, call_id="r" * 32, error_code="program_error", message="首轮失败"))
        barrier2 = threading.Barrier(6)
        retry_results: list[dict] = []
        retry_errors: list[BaseException] = []

        def retry_worker():
            try:
                store = program_ledger.ProgramReceiptStore(self.world)
                barrier2.wait(timeout=10)
                value = store.start(BUCKET_A, "job-race", "op-race", program=PROGRAM, version=VERSION,
                                    input_sha256=INPUT_SHA, public_args={"stage": "retry"}, retry=True)
                with guard:
                    retry_results.append(value)
            except BaseException as exc:
                with guard:
                    retry_errors.append(exc)

        retry_threads = [threading.Thread(target=retry_worker, name=f"ledger-retry-{index}") for index in range(6)]
        for thread in retry_threads:
            thread.start()
        for thread in retry_threads:
            thread.join(timeout=20)
        self.assertEqual(retry_errors, [])
        self.assertEqual(len(retry_results), 6)
        self.assertEqual(sum(1 for item in retry_results if item["acquired"]), 1, "并发 retry 也只能有一个领取者")
        self.assertTrue(all(item["attempt"] == 2 and item["state"] == "started" for item in retry_results))
        rows = self.store.records(BUCKET_A, "job-race")
        self.assertEqual([(row["attempt"], row["state"]) for row in rows], [(1, "failed"), (2, "started")])
        self.assertFalse(self.store.start(BUCKET_A, "job-race", "op-race", program=PROGRAM, version=VERSION,
                                          input_sha256=INPUT_SHA, retry=True)["acquired"])
        self.assertEqual(len(self.store.records(BUCKET_A, "job-race")), 2)

    # ---------------------------------------------------------------- 摘要/大小校验与事务回滚

    def test_bad_artifacts_and_output_failures_roll_back_terminal_state_output_and_artifacts(self):
        bytes_a = b'{"report": 1}\n'
        bytes_b = b"\x00\x01binary-payload"
        artifact_a = _artifact("a.json", bytes_a, media_type="application/json")
        artifact_b = _artifact("b.bin", bytes_b)
        result = _result(output=_output("with-artifacts"), artifacts=(artifact_a, artifact_b), call_id="e" * 32)
        op = "op-bad-art"
        self._start(op_key=op)
        before = self.store.get(BUCKET_A, "job-1", op)

        def assert_untouched():
            current = self.store.get(BUCKET_A, "job-1", op)
            self.assertEqual(current, before)
            self.assertEqual(current["state"], "started")
            self.assertEqual(current["public_args"], {"stage": "test"})
            self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 1)
            connection = sqlite3.connect(worklog.location(self.world))
            try:
                row = connection.execute(
                    "SELECT state, audit_json, output_json, output_sha256, output_bytes, error_code, finished_at "
                    "FROM " + RECEIPT_TABLE + " WHERE bucket=? AND job=? AND op_key=? AND attempt=1",
                    (BUCKET_A, "job-1", op),
                ).fetchone()
                self.assertEqual(row[0], "started")
                self.assertEqual(list(row[1:]), [None] * 6)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM " + ARTIFACT_TABLE + " WHERE bucket=? AND job=? AND op_key=? AND attempt=1",
                    (BUCKET_A, "job-1", op),
                ).fetchone()[0], 0, "失败终态不得留下部分产物字节")
            finally:
                connection.close()
            self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", op, "a.json"))
            self.assertIsNone(self.store.artifact_bytes(BUCKET_A, "job-1", op, "b.bin"))

        # 第二个产物摘要错误，且同时尝试更新 public_args：终态、输出、产物与公开参数都不落库。
        self._raises_code(
            "artifact_digest_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, result,
            artifacts={"a.json": bytes_a, "b.bin": b"Z" * len(bytes_b)}, public_args={"stage": "terminal"},
        )
        assert_untouched()
        # 第二个产物字节数错误。
        self._raises_code(
            "artifact_size_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, result, artifacts={"a.json": bytes_a, "b.bin": bytes_b[:-1]},
        )
        assert_untouched()
        # 缺产物字节 / 多出来历不明的产物名 / 整个参数不是映射。
        self._raises_code(
            "artifact_set_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, result, artifacts={"a.json": bytes_a},
        )
        assert_untouched()
        self._raises_code(
            "artifact_set_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, result,
            artifacts={"a.json": bytes_a, "b.bin": bytes_b, "extra.bin": b"x"},
        )
        assert_untouched()
        self._raises_code(
            "artifact_invalid", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, result,
            artifacts=[("a.json", bytes_a), ("b.bin", bytes_b)],
        )
        assert_untouched()

        # 产物只能由调用方以字节传入：外部路径、str、Path、嵌套 path、memoryview 全部拒绝且不读文件。
        external_file = Path(self._tmp.name) / "external-artifact.bin"
        external_file.write_bytes(bytes_a)
        for bad_value in (str(external_file), external_file, {"path": str(external_file)}, memoryview(bytes_a)):
            self._raises_code(
                "artifact_not_bytes", program_ledger.ReceiptInvalid, self.store.finish,
                BUCKET_A, "job-1", op, 1, result, artifacts={"a.json": bad_value, "b.bin": bytes_b},
            )
            assert_untouched()

        # 输出摘要/大小错误（产物字节都正确）也必须整体回滚。
        bad_digest = dataclasses.replace(result, output_sha256=_sha(b"other-output"))
        self._raises_code(
            "output_digest_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, bad_digest,
            artifacts={"a.json": bytes_a, "b.bin": bytes_b}, public_args={"stage": "terminal"},
        )
        assert_untouched()
        bad_size = dataclasses.replace(result, output_bytes=result.output_bytes + 1)
        self._raises_code(
            "output_size_mismatch", program_ledger.ReceiptInvalid, self.store.finish,
            BUCKET_A, "job-1", op, 1, bad_size, artifacts={"a.json": bytes_a, "b.bin": bytes_b},
        )
        assert_untouched()

        # 正常终态：输出、公开参数、终态与两个产物字节同事务落库。
        done = self.store.finish(
            BUCKET_A, "job-1", op, 1, result,
            artifacts={"b.bin": bytes_b, "a.json": bytes_a}, public_args={"stage": "terminal"},
        )
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["public_args"], {"stage": "terminal"})
        self.assertEqual(done["output"], result.output)
        self.assertEqual([item["name"] for item in done["artifacts"]], ["a.json", "b.bin"])
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", op, "a.json"), bytes_a)
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", op, "b.bin"), bytes_b)

    def test_bounds_for_public_args_refs_output_and_artifacts(self):
        bounded = program_ledger.ProgramReceiptStore(
            self.world, max_public_args_bytes=64, max_input_refs=2, max_output_bytes=48,
            max_artifact_bytes=16, max_artifacts=1,
        )
        base = dict(program=PROGRAM, version=VERSION, input_sha256=INPUT_SHA)
        self._raises_code("public_args_too_large", program_ledger.ReceiptInvalid, bounded.start,
                          BUCKET_A, "job-1", "op-args", public_args={"note": "x" * 80}, **base)
        for forbidden in (
            {"input": {"text": "raw"}},
            {"raw_input": "raw"},
            {"nested": {"api_key": KEY_MARKER}},
            {"reasoning": "private"},
            {"items": [{"relative_path": HOST_PATH_MARKER}]},
            {"command": "rm -rf"},
            {"prompt": "raw conversation"},
        ):
            self._raises_code("public_args_forbidden", program_ledger.ReceiptInvalid, bounded.start,
                              BUCKET_A, "job-1", "op-args", public_args=forbidden, **base)
        for invalid in ({"n": float("nan")}, ["not", "object"], {"values": {1, 2}}, {"x": object()}):
            self._raises_code("public_args_invalid", program_ledger.ReceiptInvalid, bounded.start,
                              BUCKET_A, "job-1", "op-args", public_args=invalid, **base)
        self.assertIsNone(bounded.get(BUCKET_A, "job-1", "op-args"))

        for bad_refs in (("a", "b", "c"), ("a", "x" * 201), ("a", "bad\x00ref"), "not-a-sequence"):
            self._raises_code("invalid_input_refs", program_ledger.ReceiptInvalid, bounded.start,
                              BUCKET_A, "job-1", "op-bin", input_refs=bad_refs, **base)
        self.assertIsNone(bounded.get(BUCKET_A, "job-1", "op-bin"))

        # 输出超过上限：即使摘要/大小自洽也拒绝，记录保持 started。
        oversized_output = {"text": "y" * 80}
        oversized_result = _result(output=oversized_output)
        self.assertGreater(len(_canon_bytes(oversized_output)), 48)
        bounded.start(BUCKET_A, "job-1", "op-output", **base)
        self._raises_code("output_too_large", program_ledger.ReceiptInvalid, bounded.finish,
                          BUCKET_A, "job-1", "op-output", 1, oversized_result)
        self.assertEqual(bounded.get(BUCKET_A, "job-1", "op-output")["state"], "started")
        self.assertIsNone(bounded.get(BUCKET_A, "job-1", "op-output")["output"])
        small_output = {"ok": 1}
        self.assertLessEqual(len(_canon_bytes(small_output)), 48)
        done = bounded.finish(BUCKET_A, "job-1", "op-output", 1, _result(output=small_output))
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["output"], small_output)

        # 产物总数上限与总字节上限。
        big_bytes = b"q" * 17
        big_artifact = _artifact("big.bin", big_bytes)
        bounded.start(BUCKET_A, "job-1", "op-big", **base)
        self._raises_code("artifact_too_large", program_ledger.ReceiptInvalid, bounded.finish,
                          BUCKET_A, "job-1", "op-big", 1, _result(artifacts=(big_artifact,)),
                          artifacts={"big.bin": big_bytes})
        self.assertEqual(bounded.get(BUCKET_A, "job-1", "op-big")["state"], "started")

        one_bytes, two_bytes = b"1", b"2"
        one = _artifact("one.bin", one_bytes)
        two = _artifact("two.bin", two_bytes)
        bounded.start(BUCKET_A, "job-1", "op-many", **base)
        self._raises_code("too_many_artifacts", program_ledger.ReceiptInvalid, bounded.finish,
                          BUCKET_A, "job-1", "op-many", 1, _result(artifacts=(one, two)),
                          artifacts={"one.bin": one_bytes, "two.bin": two_bytes})
        self.assertEqual(bounded.get(BUCKET_A, "job-1", "op-many")["state"], "started")

        # 上限内（等于上限）可以通过。
        ok_bytes = b"s" * 16
        ok_artifact = _artifact("ok.bin", ok_bytes)
        bounded.start(BUCKET_A, "job-1", "op-ok", **base)
        ok_done = bounded.finish(BUCKET_A, "job-1", "op-ok", 1, _result(output={"ok": 2}, artifacts=(ok_artifact,)),
                                 artifacts={"ok.bin": ok_bytes})
        self.assertEqual(ok_done["state"], "completed")
        self.assertEqual(bounded.artifact_bytes(BUCKET_A, "job-1", "op-ok", "ok.bin"), ok_bytes)

    def test_audit_and_envelope_whitelists_drop_private_extra_fields_and_artifact_relative_path(self):
        raw = b"public artifact bytes"
        base_result = _result(
            output=_output("whitelist"),
            artifacts=(_artifact("public.txt", raw, media_type="text/plain", relative_path=HOST_PATH_MARKER),),
            stdout="allowed stdout", stderr="",
        )
        leaky = _leaky(base_result)
        self._start(op_key="op-leak")
        done = self.store.finish(BUCKET_A, "job-1", "op-leak", 1, leaky, artifacts={"public.txt": raw})
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["output"], base_result.output)
        self.assertEqual(set(done["audit"]), set(program_ledger.AUDIT_FIELDS))
        for forbidden in (
            "raw_input", "input", "reasoning", "private_reasoning", "reasoning_content",
            "api_key", "host_path", "relative_path", "path",
        ):
            self.assertNotIn(forbidden, done["audit"])
        self.assertEqual(set(done["audit"]["artifacts"][0]),
                         {"name", "media_type", "sha256", "size_bytes"})
        self.assertEqual(done["audit"]["stdout"], "allowed stdout")
        self.assertEqual(done["audit"]["schema"], "w4.program_call.v1")
        self.assertEqual(done["audit"]["purpose"], "核对合成内容指纹")
        self.assertEqual(self.store.artifact_bytes(BUCKET_A, "job-1", "op-leak", "public.txt"), raw)

        serialized = json.dumps(done, ensure_ascii=False) + "\n" + _db_rows_dump(self.world)
        for marker in (RAW_INPUT_MARKER, REASONING_MARKER, KEY_MARKER, HOST_PATH_MARKER,
                       "RAW_INPUT_TEXT_SHOULD_NOT_BE_STORED_314159"):
            self.assertNotIn(marker, serialized)
        self.assertNotIn("relative_path", serialized)
        self.assertNotIn("private_reasoning", serialized)

    # ---------------------------------------------------------------- 入口校验

    def test_identifier_and_call_shape_validation(self):
        base = dict(program=PROGRAM, version=VERSION, input_sha256=INPUT_SHA)
        for bucket in ("", "1", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "sha256:" + "a" * 64):
            self._raises_code("invalid_bucket", program_ledger.ReceiptInvalid, self.store.start,
                              bucket, "job-1", "op-1", **base)
        for job in ("", " ", "j" * 81, "bad\njob", "bad\x00job"):
            self._raises_code("invalid_job", program_ledger.ReceiptInvalid, self.store.start,
                              BUCKET_A, job, "op-1", **base)
        for op_key in ("", " ", "o" * 129, "op\tkey", "op\x00key"):
            self._raises_code("invalid_op_key", program_ledger.ReceiptInvalid, self.store.start,
                              BUCKET_A, "job-1", op_key, **base)
        for program in ("", "Content.Fingerprint", "bad program", "1abc", "a" * 90):
            self._raises_code("invalid_program", program_ledger.ReceiptInvalid, self.store.start,
                              BUCKET_A, "job-1", "op-1", program=program, version=VERSION, input_sha256=INPUT_SHA)
        for version in ("", "1.0", "v1.0.0", "1.0.0.0", 1, None):
            self._raises_code("invalid_version", program_ledger.ReceiptInvalid, self.store.start,
                              BUCKET_A, "job-1", "op-1", program=PROGRAM, version=version, input_sha256=INPUT_SHA)
        for digest in ("", "sha256:", "sha256:" + "A" * 64, "a" * 64, "md5:" + "a" * 32, None):
            self._raises_code("invalid_input_digest", program_ledger.ReceiptInvalid, self.store.start,
                              BUCKET_A, "job-1", "op-1", program=PROGRAM, version=VERSION, input_sha256=digest)
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [])

        self._raises_code("invalid_bucket", program_ledger.ReceiptInvalid, self.store.get, "not-a-bucket", "job-1", "op-1")
        self._raises_code("invalid_bucket", program_ledger.ReceiptInvalid, self.store.records, "not-a-bucket", "job-1")
        self._raises_code("invalid_job", program_ledger.ReceiptInvalid, self.store.records, BUCKET_A, "")
        self._raises_code("invalid_artifact_name", program_ledger.ReceiptInvalid, self.store.artifact_bytes,
                          BUCKET_A, "job-1", "op-1", "../escape")
        for bad_attempt in (0, -1, True, "1", 1.0):
            self._raises_code("invalid_attempt", program_ledger.ReceiptInvalid, self.store.get,
                              BUCKET_A, "job-1", "op-1", attempt=bad_attempt)

        result = _result()
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_A, "job-1", "missing-op", 1, result)
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_A, "job-1", "missing-op", 5, result)
        self.assertEqual(self.store.records(BUCKET_A, "job-1"), [])

        self._start(op_key="op-shape")
        started = self.store.get(BUCKET_A, "job-1", "op-shape")
        for bad_attempt in (0, -1, True, "1", 1.0, None):
            self._raises_code("invalid_attempt", program_ledger.ReceiptInvalid, self.store.finish,
                              BUCKET_A, "job-1", "op-shape", bad_attempt, result)
        self._raises_code("receipt_not_found", program_ledger.ReceiptNotFound, self.store.finish,
                          BUCKET_A, "job-1", "op-shape", 2, result)
        for bad_result in (result.to_dict(), None, {"audit_record": result.audit_record, "tool_envelope": result.tool_envelope}):
            self._raises_code("result_required", program_ledger.ReceiptInvalid, self.store.finish,
                              BUCKET_A, "job-1", "op-shape", 1, bad_result)
        inconsistent = dataclasses.replace(result, status="failed")
        self._raises_code("result_invalid", program_ledger.ReceiptInvalid, self.store.finish,
                          BUCKET_A, "job-1", "op-shape", 1, inconsistent)
        for bad_attempt in (0, True, "1"):
            self._raises_code("invalid_attempt", program_ledger.ReceiptInvalid, self.store.artifact_bytes,
                              BUCKET_A, "job-1", "op-shape", "a.txt", attempt=bad_attempt)
        self.assertEqual(self.store.get(BUCKET_A, "job-1", "op-shape"), started)

    def test_start_returns_existing_without_reacquiring(self):
        first = self._start(public_args={"stage": "test", "limit": 2})
        self.assertTrue(first["acquired"])
        again = self._start(public_args={"stage": "other"})
        self.assertFalse(again["acquired"], "已有活动尝试时重复 start 不得再次领取")
        self.assertEqual(_record(again), _record(first), "重复 start 不得改动既有记录或公开参数")
        self.assertEqual(again["public_args"], {"stage": "test", "limit": 2})
        self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 1)
        retry_active = self._start(retry=True)
        self.assertFalse(retry_active["acquired"])
        self.assertEqual(retry_active["attempt"], 1)
        self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 1)

        done = self.store.finish(BUCKET_A, "job-1", "op-1", 1, _result())
        completed = self.store.get(BUCKET_A, "job-1", "op-1")
        self.assertEqual(done, completed)
        again_done = self._start()
        self.assertFalse(again_done["acquired"])
        self.assertEqual(_record(again_done), completed)
        self.assertEqual(len(self.store.records(BUCKET_A, "job-1")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
