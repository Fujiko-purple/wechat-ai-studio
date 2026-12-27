"""R5 · 受控程序执行与回执的窄适配器（只复用现有输入转换器、ProgramExecutor 与回执存储）。

入口 `run_registered(...)` 只接受已由调用端授权的有限任务材料与模型请求：
1. 先 `prepare_program_call` 完成白名单/版本/引用/参数校验；
2. 调调用端 `recheck(context)->True` 的 `before_claim` 闸；未通过时不触碰存储、不建记录、不暴露
   任何已有 running/终态信息；
3. 原子 `store.start` 领取尝试；只有 `acquired=True` 才在本次 TemporaryDirectory 内调用一次既有
   `ProgramExecutor.execute`（仅三个内置白名单程序，不新增执行器、脚本或 subprocess）；
4. 执行前与返回前（含 running/completed 复用）都再次要求 `recheck`；迟到撤权时丢弃输出/产物，
   只把安全 `cancelled/authorization_revoked` 终态落库；任何失败都尽力写安全终态，不留 started；
5. 成功结果的产物文件按本次调用目录作有界、非链接、大小与摘要校验，回执终态提交后才清理临时目录；
6. 返回固定键的稳定公开结果，不含时间、宿主路径、程序 stdout/stderr 或材料原文；message 只给
   安全固定文案，不回显原始异常，细节只以安全 error_code 表示。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import dataclasses
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from .program_inputs import PreparedProgramCall, prepare_program_call
from .program_ledger import ProgramReceiptStore
from .program_runtime import (
    Artifact,
    ProgramExecutor,
    ProgramResult,
    STATUS_CANCELLED,
    STATUS_SUCCEEDED,
)
from .programs import PROTOCOL_VERSION, builtin_registry

MESSAGE_COMPLETED = ""
MESSAGE_FAILED = "程序执行失败。"
MESSAGE_CANCELLED = "操作已取消。"
MESSAGE_RUNNING = "操作正在执行中。"
MESSAGE_REVOKED = "授权重验未通过。"
REVOKED_CODE = "authorization_revoked"
_TERMINAL = frozenset({"completed", "failed", "cancelled"})

_KNOWN_ERROR_CODES = frozenset({
    "program_error", "cancelled", "timed_out",
    "program_not_found", "program_version_invalid", "program_version_not_found",
    "invalid_input_refs", "purpose_required", "invalid_scope", "forbidden_input_field",
    "out_of_read_scope", "input_too_large", "invalid_input", "invalid_timeout", "not_found",
    "artifact_invalid", "artifact_too_large", "artifact_store_missing", "artifact_write_failed",
    "invalid_artifact_name", "duplicate_artifact_name", "invalid_artifact_media_type",
    "invalid_artifact_content", "too_many_artifacts", "invalid_output", "output_too_large",
    "output_schema_violation", "worker_nonzero_exit", "process_exit_without_result",
    "worker_runtime_error", "unsupported_normalization", "duplicate_item_id",
    "duplicate_rule_name", "duplicate_sample_id", "invalid_snapshot", "duplicate_case_id",
    "authorization_revoked", "executor_error", "receipt_persist_failed", "result_invalid",
    "dispatch_error", "receipt_finalize_failed", "artifact_path_rejected",
    "artifact_link_rejected", "artifact_missing", "artifact_size_mismatch",
    "artifact_digest_mismatch", "artifact_read_failed", "artifact_limit_exceeded",
})
_ARTIFACT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CALL_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}")
_DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ProgramDispatchError(ValueError):
    """适配器参数错误（例如缺少调用端重验回调）；`code` 为稳定机器可读原因。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


class _ArtifactError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _public_result(
    prepared: PreparedProgramCall,
    *,
    status: str,
    attempt: int | None,
    reused: bool,
    output: Any = None,
    artifacts: list[dict[str, Any]] | None = None,
    error_code: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    if status != "completed":
        output = None
        artifacts = []
    safe_message = {
        "completed": MESSAGE_COMPLETED, "failed": MESSAGE_FAILED, "cancelled": MESSAGE_CANCELLED,
        "running": MESSAGE_RUNNING, "revoked": MESSAGE_REVOKED,
    }.get(status, MESSAGE_FAILED) if message is None else message
    artifact_list = []
    for item in artifacts or []:
        info = item if isinstance(item, Mapping) else item.to_dict()
        artifact_list.append({
            "name": info["name"], "media_type": info["media_type"],
            "sha256": info["sha256"], "size_bytes": info["size_bytes"],
        })
    return {
        "status": status,
        "ok": status == "completed",
        "program": prepared.call.program,
        "version": prepared.call.version,
        "op_key": prepared.op_key,
        "attempt": attempt,
        "input_sha256": prepared.binding["input_sha256"],
        "reused": bool(reused),
        "output": output if status == "completed" else None,
        "artifacts": artifact_list if status == "completed" else [],
        "error_code": error_code,
        "message": safe_message,
    }


def _recheck_context(
    phase: str, bucket: str, job: str, prepared: PreparedProgramCall,
    attempt: int | None, acquired: bool,
) -> dict[str, Any]:
    return {
        "phase": phase,
        "bucket": bucket,
        "job": job,
        "op_key": prepared.op_key,
        "program": prepared.call.program,
        "version": prepared.call.version,
        "input_sha256": prepared.binding["input_sha256"],
        "attempt": attempt,
        "acquired": bool(acquired),
    }


def _recheck_ok(recheck: Callable[[dict[str, Any]], Any], context: dict[str, Any]) -> bool:
    try:
        verdict = recheck(dict(context))
    except Exception:
        return False
    return verdict is True


def _safe_error_code(value: Any, status: str) -> str:
    if isinstance(value, str) and value in _KNOWN_ERROR_CODES:
        return value
    return STATUS_CANCELLED if status == STATUS_CANCELLED else "program_error"


def _normalize_result(result: ProgramResult) -> ProgramResult:
    """落库前只保留安全 error_code 与固定文案，不回显原始异常/取消原因。"""
    if result.ok is True and result.status == STATUS_SUCCEEDED:
        if result.message == "" and result.error_code is None:
            return result
        return dataclasses.replace(result, error_code=None, message="")
    if result.ok is False:
        code = _safe_error_code(result.error_code, result.status)
        message = MESSAGE_CANCELLED if result.status == STATUS_CANCELLED else MESSAGE_FAILED
        if result.error_code == code and result.message == message:
            return result
        return dataclasses.replace(result, error_code=code, message=message)
    return result


def _synthetic_result(
    prepared: PreparedProgramCall, *, status: str, error_code: str, message: str,
) -> ProgramResult:
    call = prepared.call
    spec = builtin_registry().resolve(call.program, call.version)
    return ProgramResult(
        call_id="", program=call.program, version=call.version, status=status,
        ok=status == STATUS_SUCCEEDED, output=None, error_code=None if status == STATUS_SUCCEEDED else error_code,
        message="" if status == STATUS_SUCCEEDED else message, output_sha256=None, output_bytes=None, exit_code=None,
        stdout="", stderr="", stdout_bytes=0, stderr_bytes=0,
        stdout_truncated=False, stderr_truncated=False, artifacts=(),
        duration_ms=0, started_at="", finished_at="", protocol_version=PROTOCOL_VERSION,
        purpose=call.purpose, input_refs=tuple(call.input_refs),
        input_sha256=prepared.binding["input_sha256"], input_bytes=prepared.binding["input_bytes"],
        read_scope=tuple(sorted(spec.read_scope)), scope={}, limits={}, workspace_cleaned=True,
    )


def _persist_safe(
    store: ProgramReceiptStore, prepared: PreparedProgramCall, bucket: str, job: str, attempt: int,
    *, status: str, error_code: str, message: str,
) -> dict[str, Any]:
    result = _synthetic_result(prepared, status=status, error_code=error_code, message=message)
    try:
        return store.finish(bucket, job, prepared.op_key, attempt, result, artifacts=None,
                            public_args=prepared.public_args)
    except Exception as exc:
        try:
            existing = store.get(bucket, job, prepared.op_key, attempt=attempt)
        except Exception:
            existing = None
        if existing is not None and existing.get("state") in _TERMINAL:
            return existing
        raise ProgramDispatchError("receipt_finalize_failed", "无法把本次尝试写入安全终态。") from exc


def _failed_terminal(
    store: ProgramReceiptStore, prepared: PreparedProgramCall, bucket: str, job: str,
    attempt: int, error_code: str,
) -> dict[str, Any]:
    code = _safe_error_code(error_code, "failed")
    _persist_safe(store, prepared, bucket, job, attempt, status="failed", error_code=code, message=MESSAGE_FAILED)
    return _public_result(
        prepared, status="failed", attempt=attempt, reused=False, output=None, artifacts=[],
        error_code=code, message=MESSAGE_FAILED,
    )


def _revoked_terminal(
    store: ProgramReceiptStore, prepared: PreparedProgramCall, bucket: str, job: str, attempt: int,
) -> dict[str, Any]:
    _persist_safe(store, prepared, bucket, job, attempt, status="cancelled",
                  error_code=REVOKED_CODE, message=MESSAGE_REVOKED)
    return _public_result(
        prepared, status="revoked", attempt=attempt, reused=False, output=None, artifacts=[],
        error_code=REVOKED_CODE, message=MESSAGE_REVOKED,
    )


def _lstat(path: Path, *, missing_code: str = "artifact_missing") -> os.stat_result:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        raise _ArtifactError(missing_code, "产物文件缺失。") from None
    except OSError:
        raise _ArtifactError("artifact_read_failed", "无法检查产物路径。") from None


def _verify_artifacts(result: ProgramResult, artifact_root: Path, spec) -> dict[str, bytes]:
    """只读校验本次调用产物文件；任何不一致都抛安全 _ArtifactError，不读取越界/链接目标。"""
    artifacts = result.artifacts
    if not isinstance(artifacts, (tuple, list)):
        raise _ArtifactError("artifact_invalid", "产物元数据非法。")
    if not artifacts:
        return {}
    if len(artifacts) > spec.max_artifacts:
        raise _ArtifactError("artifact_limit_exceeded", "产物数量超过程序上限。")
    call_id = result.call_id
    if not isinstance(call_id, str) or not _CALL_ID_RE.fullmatch(call_id):
        raise _ArtifactError("artifact_path_rejected", "产物调用标识不能用作本调用目录名。")

    checked: list[tuple[Artifact, Path]] = []
    seen: set[str] = set()
    total = 0
    for item in artifacts:
        if not isinstance(item, Artifact):
            raise _ArtifactError("artifact_invalid", "产物元数据必须是 Artifact。")
        name = item.name
        if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name) or name in seen:
            raise _ArtifactError("artifact_invalid", "产物名非法或重复。")
        media = item.media_type
        if (
            not isinstance(media, str) or not 1 <= len(media) <= 100
            or _DISALLOWED_CONTROL.search(media) or "\r" in media or "\n" in media
        ):
            raise _ArtifactError("artifact_invalid", "产物 media_type 非法。")
        if not isinstance(item.sha256, str) or not _SHA256_RE.fullmatch(item.sha256):
            raise _ArtifactError("artifact_invalid", "产物的 sha256 格式非法。")
        if type(item.size_bytes) is not int or item.size_bytes < 0:
            raise _ArtifactError("artifact_invalid", "产物 size_bytes 非法。")
        if item.size_bytes > spec.max_artifact_bytes:
            raise _ArtifactError("artifact_too_large", "产物大小超过程序上限。")
        total += item.size_bytes
        if total > spec.max_artifact_bytes:
            raise _ArtifactError("artifact_too_large", "产物总大小超过程序上限。")
        if item.relative_path != f"{call_id}/{name}":
            raise _ArtifactError("artifact_path_rejected", "产物相对路径不属于本调用目录。")
        seen.add(name)
        checked.append((item, Path(artifact_root) / call_id / name))

    root = Path(artifact_root)
    root_stat = _lstat(root, missing_code="artifact_path_rejected")
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise _ArtifactError("artifact_link_rejected", "产物根目录必须是非链接目录。")
    root_resolved = root.resolve()
    call_dir = root / call_id
    call_stat = _lstat(call_dir)
    if stat.S_ISLNK(call_stat.st_mode) or not stat.S_ISDIR(call_stat.st_mode):
        raise _ArtifactError("artifact_link_rejected", "产物调用目录必须是非链接目录。")
    if call_dir.resolve().parent != root_resolved:
        raise _ArtifactError("artifact_path_rejected", "产物调用目录越出本次产物根。")

    blobs: dict[str, bytes] = {}
    for item, target in checked:
        if target.parent != call_dir or target.name != item.name:
            raise _ArtifactError("artifact_path_rejected", "产物路径不属于本调用目录。")
        st = _lstat(target)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise _ArtifactError("artifact_link_rejected", "产物必须是本次调用目录内的普通非链接文件。")
        if st.st_size != item.size_bytes:
            raise _ArtifactError("artifact_size_mismatch", "产物文件大小与元数据不一致。")
        try:
            with open(target, "rb") as handle:
                fst = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1
                    or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino)
                ):
                    raise _ArtifactError("artifact_link_rejected", "产物文件在读取前发生链接替换。")
                if fst.st_size != item.size_bytes:
                    raise _ArtifactError("artifact_size_mismatch", "产物文件大小与元数据不一致。")
                raw = handle.read(item.size_bytes + 1)
        except _ArtifactError:
            raise
        except FileNotFoundError:
            raise _ArtifactError("artifact_missing", "产物文件缺失。") from None
        except OSError:
            raise _ArtifactError("artifact_read_failed", "产物文件读取失败。") from None
        if len(raw) != item.size_bytes:
            raise _ArtifactError("artifact_size_mismatch", "产物读取字节数与元数据不一致。")
        if "sha256:" + hashlib.sha256(raw).hexdigest() != item.sha256:
            raise _ArtifactError("artifact_digest_mismatch", "产物字节摘要与元数据不一致。")
        blobs[item.name] = raw
    return blobs


def _execute_acquired(
    store: ProgramReceiptStore, prepared: PreparedProgramCall, bucket: str, job: str, attempt: int,
    work_root: Path, artifact_root: Path, *, recheck, cancel_token, redact_values,
    executor_factory,
) -> dict[str, Any]:
    call = prepared.call
    try:
        if executor_factory is None:
            executor = ProgramExecutor(
                builtin_registry(), work_root=work_root, artifact_root=artifact_root,
                redact_values=tuple(redact_values or ()),
            )
        else:
            executor = executor_factory(work_root, artifact_root)
        if not callable(getattr(executor, "execute", None)):
            raise TypeError("executor lacks execute")
    except Exception:
        if not _recheck_ok(recheck, _recheck_context("before_return", bucket, job, prepared, attempt, True)):
            return _revoked_terminal(store, prepared, bucket, job, attempt)
        return _failed_terminal(store, prepared, bucket, job, attempt, "executor_error")

    result: Any = None
    try:
        result = executor.execute(call, cancel_token=cancel_token)
    except Exception:
        result = None
    # 迟到撤权闸：在任何敏感输出被读取、落库或返回之前复核。
    if not _recheck_ok(recheck, _recheck_context("before_return", bucket, job, prepared, attempt, True)):
        return _revoked_terminal(store, prepared, bucket, job, attempt)
    if not isinstance(result, ProgramResult):
        return _failed_terminal(store, prepared, bucket, job, attempt, "executor_error")

    spec = builtin_registry().resolve(call.program, call.version)
    if result.ok is True and result.status == STATUS_SUCCEEDED:
        try:
            blobs = _verify_artifacts(result, artifact_root, spec)
        except _ArtifactError as exc:
            return _failed_terminal(store, prepared, bucket, job, attempt, exc.code)
        try:
            final = store.finish(
                bucket, job, prepared.op_key, attempt, _normalize_result(result),
                artifacts=blobs or None, public_args=prepared.public_args,
            )
        except Exception:
            return _failed_terminal(store, prepared, bucket, job, attempt, "receipt_persist_failed")
        if final.get("state") != "completed":
            return _failed_terminal(store, prepared, bucket, job, attempt, "receipt_persist_failed")
        return _public_result(
            prepared, status="completed", attempt=attempt, reused=False,
            output=final.get("output"), artifacts=final.get("artifacts") or [],
        )

    if result.ok is False:
        # 失败/取消结果不得夹带输出或产物；有则视为执行器违约，落安全 failed。
        if (
            result.artifacts or result.output is not None
            or result.output_sha256 is not None or result.output_bytes is not None
        ):
            return _failed_terminal(store, prepared, bucket, job, attempt, "result_invalid")
        try:
            final = store.finish(
                bucket, job, prepared.op_key, attempt, _normalize_result(result),
                artifacts=None, public_args=prepared.public_args,
            )
        except Exception:
            return _failed_terminal(store, prepared, bucket, job, attempt, "receipt_persist_failed")
        state = final.get("state")
        if state == "cancelled":
            return _public_result(
                prepared, status="cancelled", attempt=attempt, reused=False, output=None, artifacts=[],
                error_code=_safe_error_code(final.get("error_code"), STATUS_CANCELLED),
                message=MESSAGE_CANCELLED,
            )
        if state == "failed":
            return _public_result(
                prepared, status="failed", attempt=attempt, reused=False, output=None, artifacts=[],
                error_code=_safe_error_code(final.get("error_code"), "failed"),
                message=MESSAGE_FAILED,
            )
        return _failed_terminal(store, prepared, bucket, job, attempt, "receipt_persist_failed")

    return _failed_terminal(store, prepared, bucket, job, attempt, "result_invalid")


def run_registered(
    store: ProgramReceiptStore,
    bucket: str,
    job: str,
    materials: Mapping[str, Mapping[str, Any]],
    request: Mapping[str, Any],
    *,
    recheck: Callable[[dict[str, Any]], Any],
    cancel_token=None,
    retry: bool = False,
    redact_values=(),
    executor_factory=None,
    analysis_context=None,
) -> dict[str, Any]:
    """解析已授权材料、重验授权、原子领取后至多执行一次白名单内置程序并落回执。"""
    if not callable(recheck):
        raise ProgramDispatchError("recheck_required", "必须提供调用端重验回调 recheck(context)->True")
    if type(retry) is not bool:
        raise ProgramDispatchError("invalid_retry", "retry 必须为布尔值")
    if executor_factory is not None and not callable(executor_factory):
        raise ProgramDispatchError("invalid_executor_factory", "executor_factory 必须可调用")
    prepared = prepare_program_call(materials, request, analysis_context=analysis_context)

    # 校验完成、任何存储动作之前：撤权调用者不能建档、占位、取消既有尝试或探测 running。
    if not _recheck_ok(recheck, _recheck_context("before_claim", bucket, job, prepared, None, False)):
        return _public_result(
            prepared, status="revoked", attempt=None, reused=False, output=None, artifacts=[],
            error_code=REVOKED_CODE, message=MESSAGE_REVOKED,
        )

    receipt = store.start(
        bucket, job, prepared.op_key,
        program=prepared.call.program, version=prepared.call.version,
        input_sha256=prepared.binding["input_sha256"], public_args=prepared.public_args,
        input_refs=prepared.call.input_refs, purpose=prepared.call.purpose, retry=retry,
    )
    acquired = bool(receipt.get("acquired"))
    attempt = int(receipt["attempt"])
    if not acquired:
        # 已完成复用、失败/取消复用、以及已有 running：返回前都再次复核授权。
        if not _recheck_ok(recheck, _recheck_context("before_return", bucket, job, prepared, attempt, False)):
            return _public_result(
                prepared, status="revoked", attempt=attempt, reused=True, output=None, artifacts=[],
                error_code=REVOKED_CODE, message=MESSAGE_REVOKED,
            )
        state = receipt.get("state")
        if state == "started":
            return _public_result(
                prepared, status="running", attempt=attempt, reused=True, output=None, artifacts=[],
                error_code=None, message=MESSAGE_RUNNING,
            )
        if state == "completed":
            return _public_result(
                prepared, status="completed", attempt=attempt, reused=True,
                output=receipt.get("output"), artifacts=receipt.get("artifacts") or [],
            )
        if state == "cancelled":
            return _public_result(
                prepared, status="cancelled", attempt=attempt, reused=True, output=None, artifacts=[],
                error_code=_safe_error_code(receipt.get("error_code"), STATUS_CANCELLED),
                message=MESSAGE_CANCELLED,
            )
        return _public_result(
            prepared, status="failed", attempt=attempt, reused=True, output=None, artifacts=[],
            error_code=_safe_error_code(receipt.get("error_code"), "failed"), message=MESSAGE_FAILED,
        )

    # acquired=True：执行前重验；不通过则写安全 cancelled 终态而不是 started。
    if not _recheck_ok(recheck, _recheck_context("before_execute", bucket, job, prepared, attempt, True)):
        return _revoked_terminal(store, prepared, bucket, job, attempt)
    try:
        temporary = tempfile.TemporaryDirectory(prefix="wxbot-program-dispatch-")
    except Exception:
        return _failed_terminal(store, prepared, bucket, job, attempt, "executor_error")
    try:
        root = Path(temporary.name)
        work_root = root / "work"
        artifact_root = root / "artifacts"
        try:
            work_root.mkdir(mode=0o700)
            artifact_root.mkdir(mode=0o700)
            return _execute_acquired(
                store, prepared, bucket, job, attempt, work_root, artifact_root,
                recheck=recheck, cancel_token=cancel_token, redact_values=redact_values,
                executor_factory=executor_factory,
            )
        except ProgramDispatchError:
            raise
        except Exception:
            return _failed_terminal(store, prepared, bucket, job, attempt, "dispatch_error")
    finally:
        temporary.cleanup()
