"""R5 · 父任务程序回执只读恢复回归；临时合成工作库，不调用 ProgramExecutor/run_registered。"""
from __future__ import annotations

from contextlib import closing
import copy
import hashlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

try:
    from wxbot_studio.curator import program_recovery
    _IMPORT_ERROR: BaseException | None = None
except Exception as exc:  # 先红：缺实现时逐项报错。
    program_recovery = None
    _IMPORT_ERROR = exc

from wxbot_studio.curator import manifest, program_inputs, program_ledger, program_runtime, programs
from wxbot_studio.curator.manifest import Problem, Piece, VERSION
from wxbot_studio.curator.program_inputs import prepare_program_call
from wxbot_studio.curator.program_ledger import ProgramReceiptStore
from wxbot_studio.curator.program_runtime import Artifact, ProgramResult
from wxbot_studio.curator.programs import (
    PROTOCOL_VERSION, builtin_registry, canonical_json, sha256_text, validate_program_output,
)
from wxbot_studio.ontology.draft_policy import digest
from wxbot_studio.storage import db, worklog

BUCKET = "a" * 64


class _Ctx:
    def checkpoint(self, *args, **kwargs):
        pass

    def add_artifact(self, *args, **kwargs):
        pass


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _materials(refs=("m1",)):
    texts = {"m1": "恢复测试原话一\t含制表符\n", "m2": "恢复测试原话二"}
    result = {}
    for index, ref in enumerate(refs):
        text = texts[ref]
        result[ref] = {
            "type": "message_piece", "version": f"v{index:039d}",
            "content_sha256": sha256_text(text), "text": text,
        }
    return result


def _fixture(tmp, *, state="completed", job="job-parent", refs=("m1",), artifact=None,
             error_code=None):
    world = Path(tmp) / "world.db"
    store = ProgramReceiptStore(world)
    materials = _materials(refs)
    args = {
        "program": "content.fingerprint", "version": "1.0.0",
        "purpose": "恢复父回执核对", "refs": list(refs), "params": {},
    }
    prepared = prepare_program_call(materials, args)
    spec = builtin_registry().resolve("content.fingerprint", "1.0.0")
    output = spec.handler(prepared.call.input, _Ctx())
    validate_program_output(spec, output)
    output_text = canonical_json(output)
    meta = []
    artifacts = []
    blobs = {}
    if artifact is not None:
        name, raw, media = artifact
        artifacts.append(Artifact(
            name=name, media_type=media, sha256=_sha(raw), size_bytes=len(raw),
            relative_path=f"call/{name}",
        ))
        blobs[name] = raw
        meta.append({"name": name, "media_type": media, "sha256": _sha(raw), "size_bytes": len(raw)})
    started_at = "2026-12-21T01:00:00.000Z"
    finished_at = "2026-12-21T01:00:01.000Z"
    if state == "completed":
        status, ok, error, message, exit_code = "succeeded", True, None, "", 0
        out, out_sha, out_bytes, arts = output, sha256_text(output_text), len(output_text.encode("utf-8")), tuple(artifacts)
    else:
        status = "cancelled" if state == "cancelled" else "failed"
        ok, out, out_sha, out_bytes, arts = False, None, None, None, ()
        error = error_code or ("authorization_revoked" if state == "cancelled" else "program_error")
        message = "操作已取消。" if state == "cancelled" else "程序执行失败。"
        exit_code = None if state == "cancelled" else 1
    result = ProgramResult(
        call_id="a" * 32, program=prepared.call.program, version=prepared.call.version,
        status=status, ok=ok, output=out, error_code=error, message=message,
        output_sha256=out_sha, output_bytes=out_bytes, exit_code=exit_code,
        stdout="", stderr="", stdout_bytes=0, stderr_bytes=0,
        stdout_truncated=False, stderr_truncated=False, artifacts=arts,
        duration_ms=5, started_at=started_at, finished_at=finished_at,
        protocol_version=PROTOCOL_VERSION, purpose=prepared.call.purpose,
        input_refs=tuple(prepared.call.input_refs), input_sha256=prepared.binding["input_sha256"],
        input_bytes=prepared.binding["input_bytes"], read_scope=tuple(sorted(spec.read_scope)),
        scope={}, limits={}, workspace_cleaned=True,
    )
    started = store.start(
        BUCKET, job, prepared.op_key, program=prepared.call.program, version=prepared.call.version,
        input_sha256=prepared.binding["input_sha256"], public_args=prepared.public_args,
        input_refs=prepared.call.input_refs, purpose=prepared.call.purpose,
    )
    assert started["acquired"] is True
    if state in ("completed", "failed", "cancelled"):
        store.finish(BUCKET, job, prepared.op_key, 1, result,
                     artifacts=blobs or None, public_args=prepared.public_args)
    public = {
        "status": "completed" if state == "completed" else state,
        "ok": state == "completed",
        "program": prepared.call.program, "version": prepared.call.version,
        "op_key": prepared.op_key, "attempt": 1,
        "input_sha256": prepared.binding["input_sha256"],
        "reused": False, "output": out if state == "completed" else None,
        "artifacts": meta if state == "completed" else [],
        "error_code": None if state == "completed" else error,
        "message": "" if state == "completed" else message,
    }
    stable_digest = program_recovery.stable_program_digest(public) if program_recovery else digest({})
    operation = {
        "tool": "run_program",
        "arguments": args, "references": list(refs), "op_key": prepared.op_key,
        "digest": stable_digest, "result_digest": stable_digest,
    }
    return types.SimpleNamespace(
        store=store, world=world, job=job, bucket=BUCKET, materials=materials, request=args,
        prepared=prepared, operation=operation, public=public, output=output, meta=meta,
        artifact=artifact, result=result,
    )


class ProgramRecoveryTest(unittest.TestCase):
    def setUp(self):
        if program_recovery is None:
            self.fail(f"program_recovery 尚未实现（红测基线）：{_IMPORT_ERROR!r}")

    def _refused(self, code, function):
        with self.assertRaises(program_recovery.ProgramRecoveryRefused) as caught:
            function()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assertEqual(getattr(caught.exception, "status", None), 409)
        return caught.exception

    def _sql(self, fx, query, params=()):
        with closing(db.connect(worklog.location(fx.world))) as conn:
            conn.execute(query, params)

    # ---------------------------------------------------------------- 成功只读还原

    def test_completed_parent_receipt_restores_output_artifacts_read_only(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp, artifact=("report.bin", b"artifact-bytes", "application/octet-stream"))
            before = fx.store.get(fx.bucket, fx.job, fx.prepared.op_key)
            restored = program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation)
            self.assertEqual(restored["status"], "completed")
            self.assertIs(restored["ok"], True)
            self.assertIs(restored["reused"], True)
            self.assertEqual(restored["attempt"], 1)
            self.assertEqual(restored["program"], "content.fingerprint")
            self.assertEqual(restored["version"], "1.0.0")
            self.assertEqual(restored["op_key"], fx.prepared.op_key)
            self.assertEqual(restored["input_sha256"], fx.prepared.binding["input_sha256"])
            self.assertEqual(restored["output"], fx.output)
            self.assertEqual(restored["artifacts"], fx.meta)
            self.assertIsNone(restored["error_code"])
            self.assertEqual(restored["message"], "")
            self.assertEqual(program_recovery.stable_program_digest(restored),
                             fx.operation["result_digest"])
            # 只读：父回执、子分区和产物行都不变化。
            self.assertEqual(fx.store.get(fx.bucket, fx.job, fx.prepared.op_key), before)
            self.assertEqual(fx.store.records(fx.bucket, fx.job), [before])
            self.assertEqual(fx.store.artifact_bytes(fx.bucket, fx.job, fx.prepared.op_key, "report.bin"),
                             b"artifact-bytes")
            self.assertEqual(len(fx.store.records(fx.bucket, "job-child")), 0)
            with closing(db.connect(worklog.location(fx.world))) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM " + program_ledger.RECEIPT_TABLE).fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM " + program_ledger.ARTIFACT_TABLE).fetchone()[0], 1)

    def test_missing_and_nonancestor_receipts_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp)
            for ancestors in ((), ("job-other",), ("job-other-2", "job-other")):
                self._refused("receipt_missing", lambda a=ancestors: program_recovery.restore_program_result(
                    fx.store, fx.bucket, a, fx.materials, fx.operation))
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            # 回执确实存在，但只属于无关任务，不是服务端祖先链成员。
            fx = _fixture(tmp, job="unrelated-job")
            self._refused("receipt_missing", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, ("job-parent",), fx.materials, fx.operation))
            self._refused("receipt_missing", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, ("job-parent", "job-grandparent"), fx.materials, fx.operation))

    def test_noncompleted_receipts_are_refused_not_reused(self):
        for state, error in (("started", None), ("failed", "program_error"),
                             ("cancelled", "authorization_revoked")):
            with self.subTest(state=state), tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
                fx = _fixture(tmp, state=state, error_code=error)
                self._refused("receipt_not_completed", lambda fx=fx: program_recovery.restore_program_result(
                    fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))

    # ---------------------------------------------------------------- 绑定/摘要/产物篡改

    def test_recomputed_input_key_version_references_mismatches_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp)
            changed = copy.deepcopy(fx.materials)
            changed["m1"]["text"] += "（已变更）"
            changed["m1"]["content_sha256"] = sha256_text(changed["m1"]["text"])
            self._refused("input_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), changed, fx.operation))

            wrong_key = copy.deepcopy(fx.operation)
            wrong_key["op_key"] = "content.fingerprint@1.0.0:sha256:" + "0" * 64
            self._refused("input_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, wrong_key))

            wrong_refs = copy.deepcopy(fx.operation)
            wrong_refs["references"] = ["m2"]
            self._refused("references_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, wrong_refs))

            bad_digest = copy.deepcopy(fx.operation)
            bad_digest["result_digest"] = digest({"tampered": True})
            self._refused("result_digest_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, bad_digest))

            missing_args = copy.deepcopy(fx.operation)
            missing_args["result_digest"] = missing_args["digest"] = digest({"not": "receipt"})
            self._refused("result_digest_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, missing_args))

            no_op_key = copy.deepcopy(fx.operation)
            no_op_key.pop("op_key")
            self._refused("invalid_operation", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, no_op_key))
            self._refused("invalid_ancestors", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, ["bad", 3], fx.materials, fx.operation))

    def test_tampered_receipt_identity_program_version_input_and_fingerprint_are_refused(self):
        cases = [
            ("program", "duplicates.analyze", "identity_mismatch"),
            ("program_version", "9.9.9", "version_mismatch"),
            ("protocol_version", "w4.old", "version_mismatch"),
            ("input_sha256", "sha256:" + "0" * 64, "input_mismatch"),
            ("fingerprint", "sha256:" + "0" * 64, "fingerprint_mismatch"),
            ("public_args", "{}", "identity_mismatch"),
            ("purpose", "被改写的公开目的", "identity_mismatch"),
        ]
        for column, value, code in cases:
            with self.subTest(column=column), tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
                fx = _fixture(tmp)
                self._sql(fx, f"UPDATE {program_ledger.RECEIPT_TABLE} SET {column}=? WHERE bucket=? AND job=? AND op_key=?",
                          (value, fx.bucket, fx.job, fx.prepared.op_key))
                self._refused(code, lambda fx=fx: program_recovery.restore_program_result(
                    fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))
        # 读取到的回执标识被错标为另一 job/bucket：即使物理命中也不得复用。
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp)

            class _Mislabelled:
                def get(self, bucket, job, op_key, **kwargs):
                    receipt = fx.store.get(bucket, job, op_key, **kwargs)
                    if receipt is not None:
                        receipt = dict(receipt, job="other-job")
                    return receipt

                def artifact_bytes(self, *args, **kwargs):
                    return fx.store.artifact_bytes(*args, **kwargs)

            self._refused("identity_mismatch", lambda: program_recovery.restore_program_result(
                _Mislabelled(), fx.bucket, (fx.job,), fx.materials, fx.operation))

    def test_tampered_output_digest_size_and_stable_result_digest_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp)
            self._refused("result_digest_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials,
                dict(fx.operation, result_digest=digest({"other": 1}), digest=digest({"other": 1}))))
        for column, value, code in (
            ("output_sha256", "sha256:" + "0" * 64, "output_digest_mismatch"),
            ("output_bytes", 999999, "output_size_mismatch"),
        ):
            with self.subTest(column=column), tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
                fx = _fixture(tmp)
                self._sql(fx, f"UPDATE {program_ledger.RECEIPT_TABLE} SET {column}=? WHERE bucket=? AND job=? AND op_key=?",
                          (value, fx.bucket, fx.job, fx.prepared.op_key))
                self._refused(code, lambda fx=fx: program_recovery.restore_program_result(
                    fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp)
            with closing(db.connect(worklog.location(fx.world))) as conn:
                row = conn.execute(
                    "SELECT output_json FROM " + program_ledger.RECEIPT_TABLE + " WHERE bucket=? AND job=? AND op_key=?",
                    (fx.bucket, fx.job, fx.prepared.op_key),
                ).fetchone()
                altered = json.loads(row[0])
                altered["summary"]["item_count"] = 2  # 等长替换，单测摘要核对
                text = json.dumps(altered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                self.assertEqual(len(text.encode("utf-8")), len(row[0].encode("utf-8")),
                                 "篡改保持等长，只改变输出摘要应为 output_digest_mismatch")
                conn.execute(
                    "UPDATE " + program_ledger.RECEIPT_TABLE + " SET output_json=? WHERE bucket=? AND job=? AND op_key=?",
                    (text, fx.bucket, fx.job, fx.prepared.op_key),
                )
            self._refused("output_digest_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))

    def test_missing_corrupt_or_oversize_artifacts_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp, artifact=("report.bin", b"artifact-bytes", "application/octet-stream"))
            self._sql(fx, f"DELETE FROM {program_ledger.ARTIFACT_TABLE} WHERE bucket=? AND job=? AND op_key=?",
                      (fx.bucket, fx.job, fx.prepared.op_key))
            self._refused("artifact_missing", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp, artifact=("report.bin", b"artifact-bytes", "application/octet-stream"))
            self._sql(fx, f"UPDATE {program_ledger.ARTIFACT_TABLE} SET data=? WHERE bucket=? AND job=? AND op_key=?",
                      (b"X" * len(b"artifact-bytes"), fx.bucket, fx.job, fx.prepared.op_key))
            self._refused("artifact_corrupt", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))
        with tempfile.TemporaryDirectory(prefix="wxbot-prog-recovery-") as tmp:
            fx = _fixture(tmp, artifact=("report.bin", b"artifact-bytes", "application/octet-stream"))
            self._sql(fx, f"UPDATE {program_ledger.ARTIFACT_TABLE} SET size_bytes=? WHERE bucket=? AND job=? AND op_key=?",
                      (3, fx.bucket, fx.job, fx.prepared.op_key))
            self._refused("artifact_mismatch", lambda: program_recovery.restore_program_result(
                fx.store, fx.bucket, (fx.job,), fx.materials, fx.operation))

    # ---------------------------------------------------------------- 服务端祖先链规则

    def test_receipt_owners_follows_recover_chain_and_continued_by_only(self):
        point = {"batch": 1, "round": 0, "operations": [{"tool": "run_program"}]}
        point_digest = digest(point)
        bucket = "a" * 64
        base_rows = {
            "j3": {"id": "j3"},
            "j2": {"id": "j2", "version": VERSION, "recover": True, "parent": "j1",
                   "point_digest": point_digest, "_resume": point},
            "j1": {"id": "j1", "version": VERSION, "recover": False,
                   "parent": "unrelated-follow-up", "continued_by": "j2"},
            "unrelated-follow-up": {"id": "unrelated-follow-up", "version": VERSION,
                                    "recover": False, "parent": ""},
        }

        class _Log:
            def __init__(self, rows):
                self.rows = rows

            def get(self, scope_bucket, job):
                if job not in self.rows:
                    raise Problem("没有这项任务", 404)
                return copy.deepcopy(self.rows[job])

        spec = {"recover": True, "parent": "j2", "point_digest": point_digest}
        self.assertEqual(program_recovery.receipt_owners(_Log(base_rows), bucket, "j3", spec),
                         ("j2", "j1"), "只沿 recover=true 链，并止于非 recover 的父任务")
        self.assertNotIn("unrelated-follow-up",
                         program_recovery.receipt_owners(_Log(base_rows), bucket, "j3", spec))

        # 当前恢复任务尚未领取父断点：parent 仍有 _resume、continued_by 为空但摘要匹配。
        self.assertEqual(program_recovery.receipt_owners(_Log(base_rows), bucket, "j3", spec), ("j2", "j1"))

        # 已领取：上一层 continued_by 指向下一层，且旧 _resume 已清空。
        claimed = copy.deepcopy(base_rows)
        claimed["j2"].update(continued_by="j3")
        claimed["j2"].pop("_resume")
        self.assertEqual(program_recovery.receipt_owners(_Log(claimed), bucket, "j3", spec), ("j2", "j1"))

        # 非 recover 当前任务、错误 continued_by、未领取但摘要不符、旧链路领取断裂、环、版本不符均拒绝。
        def owners_for(rows, current_spec=spec, job="j3"):
            with self.assertRaises(program_recovery.ProgramRecoveryRefused) as caught:
                program_recovery.receipt_owners(_Log(rows), bucket, job, current_spec)
            self.assertEqual(caught.exception.code, "ancestor_chain_invalid")
            self.assertEqual(caught.exception.status, 409)

        owners_for(base_rows, current_spec={"recover": False, "parent": "j2", "point_digest": point_digest})
        bad = copy.deepcopy(base_rows)
        bad["j2"]["continued_by"] = "some-other-job"
        owners_for(bad)
        bad = copy.deepcopy(base_rows)
        bad["j2"]["_resume"] = {"batch": 9}
        owners_for(bad)
        bad = copy.deepcopy(base_rows)
        bad["j1"]["continued_by"] = "some-other-job"
        owners_for(bad)
        bad = copy.deepcopy(base_rows)
        bad["j1"]["continued_by"] = None
        owners_for(bad)
        bad = copy.deepcopy(base_rows)
        bad["j2"]["parent"] = "j3"
        bad["j2"]["recover"] = True
        bad["j2"]["continued_by"] = None
        bad["j2"]["_resume"] = point
        owners_for(bad)
        bad = copy.deepcopy(base_rows)
        bad["j2"]["version"] = "old-version"
        owners_for(bad)

        self.assertTrue(program_recovery.point_has_program(point))
        self.assertFalse(program_recovery.point_has_program({"operations": [{"tool": "find"}]}))
        self.assertFalse(program_recovery.point_has_program({}))
        self.assertFalse(program_recovery.point_has_program(None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
