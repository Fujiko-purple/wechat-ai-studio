"""W4 程序运行器：有界进程执行、调用审计、无进展检测和多轮任务 Harness。

注册程序是受信任的只读分析代码，不是任意脚本安全沙箱。运行器把每次已注册程序调用放进
独立子进程，父进程持有取消、截止时间、输出/产物上限和临时目录清理；临时脚本执行只在
sandbox_isolation 中经过严格能力探测后才可能开放，本环境无已验证隔离后端时一律拒绝。
"""
from __future__ import annotations

import importlib
import io
import json
import multiprocessing as mp
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .programs import (
    PROTOCOL_VERSION,
    ProgramFailure,
    ProgramLookupError,
    ProgramRegistry,
    ProgramSpec,
    SchemaError,
    builtin_registry,
    canonical_json,
    sha256_text,
    validate_program_input,
    validate_program_output,
)

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_TIMED_OUT = "timed_out"
STATUS_CANCELLED = "cancelled"
STATUS_INPUT_INVALID = "invalid_input"
STATUS_OUTPUT_TOO_LARGE = "output_too_large"
STATUS_NOT_FOUND = "not_found"

_FORBIDDEN_INPUT_KEYS = frozenset({
    "path", "paths", "file", "files", "filename", "directory", "dir",
    "url", "urls", "uri", "uri_template", "endpoint", "host",
    "env", "environ", "environment", "token", "tokens", "secret", "secrets",
    "password", "passwd", "api_key", "apikey", "credential", "credentials",
    "command", "cmd", "shell", "script", "code",
})
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{4,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}\b"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*)[^\s,;]+"),
)
_DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class LedgerError(RuntimeError):
    """审计账本读写失败。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _fit_text_bytes(text: str, limit: int) -> tuple[str, bool, int]:
    raw = str(text).encode("utf-8", "replace")
    total = len(raw)
    if total <= limit:
        return str(text), False, total
    return raw[:limit].decode("utf-8", "ignore"), True, total


def _redact(text: str, secrets: Sequence[str] = ()) -> str:
    result = str(text)
    for value in sorted((str(v) for v in secrets if v), key=len, reverse=True):
        result = result.replace(value, "[REDACTED]")
    result = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", result)
    result = _SECRET_PATTERNS[1].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[2].sub(r"\1[REDACTED]", result)
    return result


def _clean_stdio(text: Any, raw_total: Any, limit: int, secrets: Sequence[str]) -> tuple[str, int, bool]:
    if not isinstance(text, str):
        text = ""
    if type(raw_total) is not int or raw_total < 0:
        raw_total = len(text.encode("utf-8", "replace"))
    redacted = _redact(text, secrets)
    fitted, cut, _ = _fit_text_bytes(redacted, limit)
    return fitted, max(raw_total, len(fitted.encode("utf-8"))), bool(cut or raw_total > limit)


class CancelToken:
    """线程安全的协作取消信号；运行器监视线程与子进程由父进程终止。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = ""

    def cancel(self, reason: str = "任务已取消") -> None:
        if not self._event.is_set():
            self._reason = str(reason)[:160] or "任务已取消"
            self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason


class ProgramLedger(Protocol):
    def append(self, record: Mapping[str, Any]) -> None: ...

    def records(self) -> list[dict[str, Any]]: ...


class InMemoryProgramLedger:
    """测试与短任务使用的进程内 JSON 账本；返回副本防外部改动。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []

    def append(self, record: Mapping[str, Any]) -> None:
        try:
            encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True)
            plain = json.loads(encoded)
        except (TypeError, ValueError) as exc:
            raise LedgerError(f"审计记录不是合法 JSON：{exc}") from exc
        with self._lock:
            self._records.append(plain)

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._records, ensure_ascii=False))


class JsonlProgramLedger:
    """追加式 JSONL 审计账本；路径由宿主程序指定，不能来自模型参数。"""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._lock = threading.Lock()

    def append(self, record: Mapping[str, Any]) -> None:
        try:
            line = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True,
                              separators=(",", ":")) + "\n"
        except (TypeError, ValueError) as exc:
            raise LedgerError(f"审计记录不是合法 JSON：{exc}") from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = line.encode("utf-8")
        with self._lock:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            finally:
                os.close(fd)

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        result: list[dict[str, Any]] = []
        with self._lock:
            with self.path.open("r", encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                    except ValueError as exc:
                        raise LedgerError(f"审计账本第 {number} 行不是合法 JSON") from exc
                    if not isinstance(value, dict):
                        raise LedgerError(f"审计账本第 {number} 行不是对象")
                    result.append(value)
        return result


class _BoundedCapture(io.TextIOBase):
    """子进程内捕获 stdout/stderr，只保留前缀，同时累计原始字节数。"""

    def __init__(self, limit: int):
        self.limit = limit
        self._buffer = bytearray()
        self.total_bytes = 0

    @property
    def encoding(self) -> str:
        return "utf-8"

    @property
    def errors(self) -> str:
        return "replace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def flush(self) -> None:
        return None

    def write(self, data: Any) -> int:
        if isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
            original_length = len(raw)
        else:
            text = str(data)
            raw = text.encode("utf-8", "replace")
            original_length = len(text)
        self.total_bytes += len(raw)
        room = self.limit - len(self._buffer)
        if room > 0:
            self._buffer.extend(raw[:room])
        return original_length

    def text(self) -> str:
        return bytes(self._buffer).decode("utf-8", "ignore")


class _ProgramStop(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class _WorkerContext:
    """运行在子进程内的最小上下文；不暴露工作目录、环境或宿主对象。"""

    def __init__(self, deadline: float, max_artifact_bytes: int, max_artifacts: int):
        self.deadline = deadline
        self.max_artifact_bytes = max_artifact_bytes
        self.max_artifacts = max_artifacts
        self.artifacts: list[dict[str, Any]] = []
        self._names: set[str] = set()
        self._total_artifact_bytes = 0

    def checkpoint(self, stage: str = "") -> None:
        if time.monotonic() > self.deadline:
            raise _ProgramStop(STATUS_TIMED_OUT, "程序超过协作时限" + (f"（{stage}）" if stage else ""))

    def add_artifact(self, name: str, content: bytes | str, *, media_type: str = "application/json") -> None:
        self.checkpoint("artifact")
        if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name):
            raise ProgramFailure("invalid_artifact_name", "产物名只允许字母、数字、点、下划线、连字符")
        if name in self._names:
            raise ProgramFailure("duplicate_artifact_name", "产物名不得重复")
        if (
            not isinstance(media_type, str)
            or not 1 <= len(media_type) <= 100
            or _DISALLOWED_CONTROL.search(media_type)
            or "\r" in media_type or "\n" in media_type
        ):
            raise ProgramFailure("invalid_artifact_media_type", "产物 media_type 无效")
        if isinstance(content, str):
            data = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray)):
            data = bytes(content)
        else:
            raise ProgramFailure("invalid_artifact_content", "产物内容必须是 bytes 或 str")
        if len(self.artifacts) >= self.max_artifacts:
            raise ProgramFailure("too_many_artifacts", "产物数量超过上限")
        if self._total_artifact_bytes + len(data) > self.max_artifact_bytes:
            raise ProgramFailure("artifact_too_large", "产物总大小超过上限")
        self._names.add(name)
        self._total_artifact_bytes += len(data)
        self.artifacts.append({
            "name": name, "media_type": media_type,
            "data": data, "sha256": sha256_text_pair(data), "size_bytes": len(data),
        })


def sha256_text_pair(data: bytes) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(data).hexdigest()


def _resolve_handler(reference: str) -> Callable[[Mapping[str, Any], Any], Any]:
    module_name, separator, qualname = str(reference).partition(":")
    if not separator or not module_name or not qualname:
        raise ImportError("handler 引用无效")
    target: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise ImportError("handler 不可调用")
    return target


def _worker_entry(request: Mapping[str, Any], connection: Any) -> None:
    """spawn 子进程入口。异常转成受控结果；os._exit 等硬退出由父进程识别退出码。"""
    stdout = _BoundedCapture(int(request["max_stdio_bytes"]))
    stderr = _BoundedCapture(int(request["max_stdio_bytes"]))
    context = _WorkerContext(
        time.monotonic() + float(request["timeout_seconds"]),
        int(request["max_artifact_bytes"]), int(request["max_artifacts"]),
    )
    payload: dict[str, Any]
    try:
        handler = _resolve_handler(request["handler_ref"])
        # 注册程序只需要内存快照；清空子进程环境，避免父进程凭据变量暴露给程序。
        os.environ.clear()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                output = handler(request["input"], context)
                context.checkpoint("finish")
                if not isinstance(output, Mapping):
                    raise ProgramFailure("invalid_output", "程序结果必须是对象")
                try:
                    encoded = canonical_json(output).encode("utf-8")
                except (TypeError, ValueError, RecursionError) as exc:
                    raise ProgramFailure("invalid_output", f"程序结果无法序列化为 JSON：{type(exc).__name__}") from exc
                if len(encoded) > int(request["max_output_bytes"]):
                    raise ProgramFailure("output_too_large", "结构化结果超过输出字节上限")
                payload = {
                    "status": STATUS_SUCCEEDED, "output": output,
                    "output_sha256": sha256_text(canonical_json(output)),
                    "output_bytes": len(encoded), "artifacts": context.artifacts,
                    "error_code": None, "message": "",
                }
            except _ProgramStop as exc:
                payload = {
                    "status": exc.status, "output": None, "output_sha256": None,
                    "output_bytes": None, "artifacts": [], "error_code": exc.status,
                    "message": exc.message,
                }
            except ProgramFailure as exc:
                payload = {
                    "status": STATUS_FAILED, "output": None, "output_sha256": None,
                    "output_bytes": None, "artifacts": [], "error_code": exc.code,
                    "message": exc.message,
                }
            except BaseException as exc:  # 包括 handler 主动抛出的 SystemExit；os._exit 不经过这里
                payload = {
                    "status": STATUS_FAILED, "output": None, "output_sha256": None,
                    "output_bytes": None, "artifacts": [], "error_code": "program_error",
                    "message": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
    except BaseException as exc:
        payload = {
            "status": STATUS_FAILED, "output": None, "output_sha256": None,
            "output_bytes": None, "artifacts": [], "error_code": "worker_bootstrap_error",
            "message": f"{type(exc).__name__}: {str(exc)[:200]}",
        }
    payload.update({
        "stdout": stdout.text(), "stderr": stderr.text(),
        "stdout_bytes": stdout.total_bytes, "stderr_bytes": stderr.total_bytes,
        "stdout_truncated": stdout.total_bytes > stdout.limit,
        "stderr_truncated": stderr.total_bytes > stderr.limit,
    })
    try:
        connection.send(payload)
    except BaseException:
        pass
    finally:
        try:
            connection.close()
        except BaseException:
            pass


@dataclass(frozen=True)
class ProgramCall:
    program: str
    input: Mapping[str, Any]
    version: str | None = None
    purpose: str = ""
    input_refs: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    scope: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Artifact:
    name: str
    media_type: str
    sha256: str
    size_bytes: int
    relative_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "media_type": self.media_type,
            "sha256": self.sha256, "size_bytes": self.size_bytes,
            "relative_path": self.relative_path,
        }


@dataclass(frozen=True)
class ProgramResult:
    call_id: str
    program: str
    version: str | None
    status: str
    ok: bool
    output: Any = None
    error_code: str | None = None
    message: str = ""
    output_sha256: str | None = None
    output_bytes: int | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    artifacts: tuple[Artifact, ...] = ()
    duration_ms: int = 0
    started_at: str = ""
    finished_at: str = ""
    protocol_version: str = PROTOCOL_VERSION
    purpose: str = ""
    input_refs: tuple[str, ...] = ()
    input_sha256: str | None = None
    input_bytes: int = 0
    read_scope: tuple[str, ...] = ()
    scope: Mapping[str, Any] = field(default_factory=dict)
    limits: Mapping[str, Any] = field(default_factory=dict)
    workspace_cleaned: bool = True

    def to_dict(self) -> dict[str, Any]:
        """完整可展开结果（含结构化 output）；用于 Harness 事件与断点。"""
        return {
            "protocol_version": self.protocol_version,
            "call_id": self.call_id, "program": self.program, "version": self.version,
            "status": self.status, "ok": self.ok, "output": self.output,
            "error": None if self.ok else {"code": self.error_code, "message": self.message},
            "error_code": None if self.ok else self.error_code,
            "message": "" if self.ok else self.message,
            "output_sha256": self.output_sha256, "output_bytes": self.output_bytes,
            "exit_code": self.exit_code,
            "stdout": self.stdout, "stderr": self.stderr,
            "stdout_bytes": self.stdout_bytes, "stderr_bytes": self.stderr_bytes,
            "stdout_truncated": self.stdout_truncated, "stderr_truncated": self.stderr_truncated,
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
            "duration_ms": self.duration_ms, "started_at": self.started_at, "finished_at": self.finished_at,
            "purpose": self.purpose, "input_refs": list(self.input_refs),
            "input_sha256": self.input_sha256, "input_bytes": self.input_bytes,
            "read_scope": list(self.read_scope), "scope": dict(self.scope),
            "limits": dict(self.limits), "workspace_cleaned": self.workspace_cleaned,
        }

    def tool_envelope(self) -> dict[str, Any]:
        """给模型/工作区的公开结果，不暴露宿主路径。"""
        envelope: dict[str, Any] = {
            "call_id": self.call_id, "program": self.program, "version": self.version,
            "status": self.status, "ok": self.ok,
        }
        if self.ok:
            envelope["output"] = self.output
        else:
            envelope["error"] = {"code": self.error_code, "message": self.message}
        if self.stdout:
            envelope["stdout"] = self.stdout
        if self.stderr:
            envelope["stderr"] = self.stderr
        if self.stdout_truncated or self.stderr_truncated:
            envelope["stdio_truncated"] = {"stdout": self.stdout_truncated, "stderr": self.stderr_truncated}
        if self.artifacts:
            envelope["artifacts"] = [
                {"name": item.name, "media_type": item.media_type,
                 "sha256": item.sha256, "size_bytes": item.size_bytes}
                for item in self.artifacts
            ]
        return envelope

    def audit_record(self) -> dict[str, Any]:
        """不保存原始输入正文或结构化输出正文，仅保存公开目的、摘要、stdout/stderr 与产物哈希。"""
        return {
            "schema": "w4.program_call.v1",
            "protocol_version": self.protocol_version,
            "call_id": self.call_id, "program": self.program, "version": self.version,
            "purpose": self.purpose, "input_refs": list(self.input_refs),
            "input_sha256": self.input_sha256, "input_bytes": self.input_bytes,
            "read_scope": list(self.read_scope), "scope": dict(self.scope), "limits": dict(self.limits),
            "status": self.status, "ok": self.ok, "error_code": self.error_code,
            "message": self.message, "exit_code": self.exit_code,
            "duration_ms": self.duration_ms, "started_at": self.started_at, "finished_at": self.finished_at,
            "stdout": self.stdout, "stderr": self.stderr,
            "stdout_bytes": self.stdout_bytes, "stderr_bytes": self.stderr_bytes,
            "stdout_truncated": self.stdout_truncated, "stderr_truncated": self.stderr_truncated,
            "output_sha256": self.output_sha256, "output_bytes": self.output_bytes,
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
            "workspace_cleaned": self.workspace_cleaned,
        }


def _stop_process(process: mp.Process) -> None:
    try:
        if process.is_alive():
            process.terminate()
            process.join(0.3)
            if process.is_alive():
                process.kill()
                process.join(0.3)
        else:
            process.join(0.1)
    except (AssertionError, ValueError, OSError):
        pass


class ProgramExecutor:
    """注册分析程序的受控执行器。"""

    def __init__(
        self,
        registry: ProgramRegistry | None = None,
        ledger: ProgramLedger | None = None,
        *,
        work_root: str | os.PathLike[str] | None = None,
        artifact_root: str | os.PathLike[str] | None = None,
        redact_values: Sequence[str] = (),
    ):
        self.registry = registry if registry is not None else builtin_registry()
        self.ledger: ProgramLedger = ledger if ledger is not None else InMemoryProgramLedger()
        self.work_root = Path(work_root) if work_root is not None else None
        self.artifact_root = Path(artifact_root) if artifact_root is not None else None
        self._redact_values = tuple(str(value) for value in redact_values if value)

    def _finalize(
        self,
        *,
        call_id: str, program: str, version: str | None, status: str,
        started_mono: float, started_at: str, purpose: str, input_refs: tuple[str, ...],
        input_sha256: str | None, input_bytes: int, read_scope: tuple[str, ...],
        scope: Mapping[str, Any], limits: Mapping[str, Any],
        output: Any = None, error_code: str | None = None, message: str = "",
        output_sha256: str | None = None, output_bytes: int | None = None,
        exit_code: int | None = None, stdout: str = "", stderr: str = "",
        stdout_bytes: int = 0, stderr_bytes: int = 0,
        stdout_truncated: bool = False, stderr_truncated: bool = False,
        artifacts: tuple[Artifact, ...] = (), workspace_cleaned: bool = True,
    ) -> ProgramResult:
        ok = status == STATUS_SUCCEEDED
        if not ok:
            output = None
            output_sha256 = None
            output_bytes = None
        message = _redact(_DISALLOWED_CONTROL.sub("", str(message)), getattr(self, "_redact_values", ()))[:300]
        finished_at = _now_iso()
        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        result = ProgramResult(
            call_id=call_id, program=program, version=version, status=status, ok=ok,
            output=output, error_code=None if ok else (error_code or status), message=message,
            output_sha256=output_sha256, output_bytes=output_bytes, exit_code=exit_code,
            stdout=stdout, stderr=stderr, stdout_bytes=stdout_bytes, stderr_bytes=stderr_bytes,
            stdout_truncated=stdout_truncated, stderr_truncated=stderr_truncated,
            artifacts=artifacts, duration_ms=duration_ms, started_at=started_at, finished_at=finished_at,
            purpose=purpose, input_refs=input_refs, input_sha256=input_sha256,
            input_bytes=input_bytes, read_scope=read_scope, scope=dict(scope),
            limits=dict(limits), workspace_cleaned=workspace_cleaned,
        )
        self.ledger.append(result.audit_record())
        return result

    def _materialize(self, call_id: str, raw_items: Any, spec: ProgramSpec) -> tuple[str | None, tuple[Artifact, ...], str]:
        raw_items = raw_items or []
        if type(raw_items) is not list or len(raw_items) > spec.max_artifacts:
            return "artifact_invalid", (), "产物列表无效或数量超过上限"
        if raw_items and self.artifact_root is None:
            return "artifact_store_missing", (), "未配置 artifact_root，拒绝丢弃程序产物"
        total = 0
        seen: set[str] = set()
        pending: list[tuple[str, str, bytes, str]] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                return "artifact_invalid", (), "产物元数据必须为对象"
            name, media_type, data = item.get("name"), item.get("media_type"), item.get("data")
            if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name) or name in seen:
                return "artifact_invalid", (), "产物名非法或重复"
            if (
                not isinstance(media_type, str) or not 1 <= len(media_type) <= 100
                or _DISALLOWED_CONTROL.search(media_type) or "\r" in media_type or "\n" in media_type
            ):
                return "artifact_invalid", (), "产物 media_type 非法"
            if not isinstance(data, (bytes, bytearray)):
                return "artifact_invalid", (), "产物内容必须为字节"
            raw = bytes(data)
            total += len(raw)
            if total > spec.max_artifact_bytes:
                return "artifact_too_large", (), "产物总大小超过上限"
            if item.get("size_bytes") != len(raw) or item.get("sha256") != sha256_text_pair(raw):
                return "artifact_invalid", (), "产物摘要与内容不一致"
            seen.add(name)
            pending.append((name, media_type, raw, item["sha256"]))
        if not pending:
            return None, (), ""
        assert self.artifact_root is not None
        call_dir = self.artifact_root / call_id
        outside_guard = call_dir.resolve()
        try:
            self.artifact_root.mkdir(parents=True, exist_ok=True)
            call_dir.mkdir(parents=False, exist_ok=False)
            artifacts: list[Artifact] = []
            for name, media_type, raw, digest in pending:
                target = call_dir / name
                if target.resolve().parent != outside_guard:
                    raise OSError("产物路径越界")
                tmp = call_dir / (name + ".tmp")
                tmp.write_bytes(raw)
                os.replace(tmp, target)
                artifacts.append(Artifact(
                    name=name, media_type=media_type, sha256=digest,
                    size_bytes=len(raw), relative_path=f"{call_id}/{name}",
                ))
            return None, tuple(artifacts), ""
        except OSError as exc:
            shutil.rmtree(call_dir, ignore_errors=True)
            return "artifact_write_failed", (), f"写入产物失败：{type(exc).__name__}"

    def execute(self, call: ProgramCall, *, cancel_token: CancelToken | None = None) -> ProgramResult:
        if not isinstance(call, ProgramCall):
            raise TypeError("execute 只接受 ProgramCall")
        call_id = uuid.uuid4().hex
        started_mono = time.monotonic()
        started_at = _now_iso()
        raw_program = call.program if isinstance(call.program, str) else str(call.program)
        raw_version = call.version if isinstance(call.version, str) else None
        purpose = call.purpose.strip() if isinstance(call.purpose, str) else ""
        if len(purpose) > 240 or _DISALLOWED_CONTROL.search(purpose):
            purpose = purpose.replace("\n", " ")[:240]

        def fail_early(status: str, code: str, message: str, *, spec: ProgramSpec | None = None,
                       version: str | None = None, input_sha: str | None = None, input_bytes: int = 0,
                       limits: Mapping[str, Any] | None = None, scope: Mapping[str, Any] | None = None,
                       refs: tuple[str, ...] = ()) -> ProgramResult:
            return self._finalize(
                call_id=call_id, program=raw_program, version=version if version is not None else raw_version,
                status=status, started_mono=started_mono, started_at=started_at,
                purpose=purpose[:240], input_refs=refs, input_sha256=input_sha, input_bytes=input_bytes,
                read_scope=tuple(sorted(spec.read_scope)) if spec else (),
                scope=scope or {}, limits=limits or {}, error_code=code, message=message,
                workspace_cleaned=True,
            )

        try:
            spec = self.registry.resolve(call.program, call.version)
        except ProgramLookupError as exc:
            return fail_early(STATUS_NOT_FOUND, exc.code, str(exc))
        version = spec.version
        limits = {
            "timeout_seconds": spec.timeout_seconds, "max_input_bytes": spec.max_input_bytes,
            "max_output_bytes": spec.max_output_bytes, "max_artifact_bytes": spec.max_artifact_bytes,
            "max_artifacts": spec.max_artifacts, "max_stdio_bytes": spec.max_stdio_bytes,
        }
        refs: tuple[str, ...] = ()
        if isinstance(call.input_refs, (list, tuple)):
            if len(call.input_refs) <= 50 and all(
                isinstance(ref, str) and 1 <= len(ref) <= 200 and not _DISALLOWED_CONTROL.search(ref)
                for ref in call.input_refs
            ):
                refs = tuple(call.input_refs)
            else:
                return fail_early(STATUS_INPUT_INVALID, "invalid_input_refs", "input_refs 须为至多 50 个非空短引用",
                                  spec=spec, version=version, limits=limits)
        elif call.input_refs:
            return fail_early(STATUS_INPUT_INVALID, "invalid_input_refs", "input_refs 必须为字符串序列",
                              spec=spec, version=version, limits=limits)
        if not purpose:
            return fail_early(STATUS_INPUT_INVALID, "purpose_required", "调用必须说明公开目的",
                              spec=spec, version=version, limits=limits, refs=refs)
        scope_out: dict[str, Any] = {}
        if call.scope is not None:
            if not isinstance(call.scope, Mapping):
                return fail_early(STATUS_INPUT_INVALID, "invalid_scope", "scope 必须为只含公开标识的对象",
                                  spec=spec, version=version, limits=limits, refs=refs)
            try:
                scope_encoded = canonical_json(dict(call.scope))
            except (TypeError, ValueError):
                return fail_early(STATUS_INPUT_INVALID, "invalid_scope", "scope 必须是可序列化对象",
                                  spec=spec, version=version, limits=limits, refs=refs)
            if len(scope_encoded.encode("utf-8")) > 4096:
                return fail_early(STATUS_INPUT_INVALID, "invalid_scope", "scope 摘要过大",
                                  spec=spec, version=version, limits=limits, refs=refs)
            scope_out = json.loads(scope_encoded)
        try:
            if not isinstance(call.input, Mapping):
                raise SchemaError("$", "程序输入必须是对象")
            outside = sorted(set(call.input) - set(spec.read_scope))
            if outside:
                key = outside[0]
                code = "forbidden_input_field" if key in _FORBIDDEN_INPUT_KEYS else "out_of_read_scope"
                msg = "禁止文件、网络、凭据或命令类字段" if code == "forbidden_input_field" else "字段不在声明的只读输入范围内"
                return fail_early(STATUS_INPUT_INVALID, code, f"$.{key}: {msg}",
                                  spec=spec, version=version, limits=limits, scope=scope_out, refs=refs)
            canonical_input = canonical_json(dict(call.input))
            input_bytes = len(canonical_input.encode("utf-8"))
            input_sha = sha256_text(canonical_input)
            if input_bytes > spec.max_input_bytes:
                return fail_early(STATUS_INPUT_INVALID, "input_too_large",
                                  f"输入 {input_bytes} 字节超过上限 {spec.max_input_bytes}",
                                  spec=spec, version=version, input_sha=input_sha, input_bytes=input_bytes,
                                  limits=limits, scope=scope_out, refs=refs)
            validate_program_input(spec, call.input)
        except SchemaError as exc:
            return fail_early(STATUS_INPUT_INVALID, "invalid_input", f"{exc.path}: {exc.message}",
                              spec=spec, version=version, limits=limits, scope=scope_out, refs=refs)
        except (TypeError, ValueError, RecursionError) as exc:
            return fail_early(STATUS_INPUT_INVALID, "invalid_input", f"输入不是合法 JSON：{type(exc).__name__}",
                              spec=spec, version=version, limits=limits, scope=scope_out, refs=refs)
        effective_timeout = spec.timeout_seconds
        if call.timeout_seconds is not None:
            requested = call.timeout_seconds
            if isinstance(requested, bool) or not isinstance(requested, (int, float)) or not 0 < float(requested) <= spec.timeout_seconds:
                return fail_early(STATUS_INPUT_INVALID, "invalid_timeout",
                                  "调用时限只能为正数且不得放宽程序声明上限",
                                  spec=spec, version=version, input_sha=input_sha, input_bytes=input_bytes,
                                  limits=limits, scope=scope_out, refs=refs)
            effective_timeout = float(requested)
        limits["timeout_seconds"] = effective_timeout
        if cancel_token is not None and cancel_token.cancelled:
            return fail_early(STATUS_CANCELLED, "cancelled", cancel_token.reason or "任务已取消",
                              spec=spec, version=version, input_sha=input_sha, input_bytes=input_bytes,
                              limits=limits, scope=scope_out, refs=refs)

        work_dir: Path | None = None
        process: mp.Process | None = None
        recv = None
        send = None
        payload: Mapping[str, Any] | None = None
        termination: tuple[str, str] | None = None
        exit_code: int | None = None
        workspace_cleaned = True
        artifacts: tuple[Artifact, ...] = ()
        final_status: str | None = None
        error_code: str | None = None
        error_message = ""
        output: Any = None
        output_sha: str | None = None
        output_bytes: int | None = None

        try:
            work_dir = Path(tempfile.mkdtemp(prefix="w4-call-", dir=str(self.work_root) if self.work_root else None))
            request = {
                "handler_ref": f"{spec.handler.__module__}:{spec.handler.__qualname__}",
                "program": spec.name, "version": spec.version,
                "input": json.loads(canonical_input),
                "timeout_seconds": effective_timeout,
                "max_output_bytes": spec.max_output_bytes,
                "max_artifact_bytes": spec.max_artifact_bytes,
                "max_artifacts": spec.max_artifacts,
                "max_stdio_bytes": spec.max_stdio_bytes,
            }
            context = mp.get_context("spawn")
            recv, send = context.Pipe(duplex=False)
            process = context.Process(target=_worker_entry, args=(request, send), daemon=True)
            process.start()
            send.close()
            send = None
            deadline = time.monotonic() + effective_timeout
            while True:
                if cancel_token is not None and cancel_token.cancelled:
                    termination = (STATUS_CANCELLED, cancel_token.reason or "任务已取消")
                    _stop_process(process)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if recv.poll(0):
                        try:
                            payload = recv.recv()
                        except (EOFError, OSError):
                            payload = None
                        if payload is not None:
                            break
                    termination = (STATUS_TIMED_OUT, f"程序超过时限 {effective_timeout:g} 秒，已终止子进程")
                    _stop_process(process)
                    break
                if recv.poll(min(0.02, max(remaining, 0.001))):
                    try:
                        payload = recv.recv()
                    except (EOFError, OSError):
                        payload = None
                    break
                if not process.is_alive():
                    if recv.poll(0.02):
                        try:
                            payload = recv.recv()
                        except (EOFError, OSError):
                            payload = None
                    break
        except BaseException as exc:
            if process is not None:
                _stop_process(process)
            final_status = STATUS_FAILED
            error_code = "worker_runtime_error"
            error_message = f"{type(exc).__name__}: {str(exc)[:180]}"
        finally:
            if process is not None:
                # 已收到子进程结果时先给它正常退出时间，不能因为父进程先抢到管道就终止健康子进程。
                if process.is_alive() and payload is not None and termination is None:
                    try:
                        process.join(1.0)
                    except (AssertionError, ValueError):
                        pass
                if process.is_alive():
                    _stop_process(process)
                try:
                    process.join(0.5)
                except (AssertionError, ValueError):
                    pass
                exit_code = process.exitcode
            if recv is not None:
                try:
                    recv.close()
                except (OSError, ValueError):
                    pass
            if send is not None:
                try:
                    send.close()
                except (OSError, ValueError):
                    pass
            if work_dir is not None:
                try:
                    shutil.rmtree(work_dir)
                    workspace_cleaned = not work_dir.exists()
                except OSError:
                    workspace_cleaned = False

        def worker_stdio(name: str) -> tuple[str, int, bool]:
            if payload is None:
                return "", 0, False
            return _clean_stdio(payload.get(name), payload.get(name + "_bytes"),
                                spec.max_stdio_bytes, self._redact_values)

        if final_status is None:
            if termination is not None:
                final_status, error_message = termination
                error_code = termination[0]
            elif payload is None:
                final_status = STATUS_FAILED
                error_code = "process_exit_without_result"
                error_message = f"程序子进程退出码 {exit_code}，未返回结果"
            else:
                worker_status = payload.get("status")
                error_code_raw = payload.get("error_code")
                message_raw = payload.get("message", "")
                if worker_status == STATUS_SUCCEEDED:
                    if exit_code not in (0, None):
                        final_status = STATUS_FAILED
                        error_code = "worker_nonzero_exit"
                        error_message = f"程序返回结果后异常退出，退出码 {exit_code}"
                    else:
                        candidate = payload.get("output")
                        try:
                            if not isinstance(candidate, Mapping):
                                raise SchemaError("$", "程序输出必须为对象")
                            validate_program_output(spec, candidate)
                            encoded_output = canonical_json(candidate).encode("utf-8")
                            if len(encoded_output) > spec.max_output_bytes:
                                raise SchemaError("$", "输出超过字节上限")
                            output_sha = sha256_text(canonical_json(candidate))
                            output_bytes = len(encoded_output)
                            artifact_error, artifacts, artifact_message = self._materialize(
                                call_id, payload.get("artifacts"), spec
                            )
                            if artifact_error:
                                artifacts = ()
                                final_status, error_code, error_message = STATUS_FAILED, artifact_error, artifact_message
                            else:
                                final_status, output = STATUS_SUCCEEDED, candidate
                        except SchemaError as exc:
                            final_status, error_code = STATUS_FAILED, "output_schema_violation"
                            error_message = f"{exc.path}: {exc.message}"
                elif worker_status == STATUS_OUTPUT_TOO_LARGE or error_code_raw == "output_too_large":
                    final_status, error_code = STATUS_OUTPUT_TOO_LARGE, "output_too_large"
                    error_message = str(message_raw or "结构化结果超过输出字节上限")
                elif worker_status == STATUS_TIMED_OUT:
                    final_status, error_code = STATUS_TIMED_OUT, "timed_out"
                    error_message = str(message_raw or "程序超过协作时限")
                else:
                    final_status = STATUS_FAILED
                    error_code = str(error_code_raw or "program_error")
                    error_message = str(message_raw or "程序执行失败")
        stdout, stdout_bytes, stdout_cut = worker_stdio("stdout")
        stderr, stderr_bytes, stderr_cut = worker_stdio("stderr")
        if payload is not None:
            stdout_cut = bool(stdout_cut or payload.get("stdout_truncated"))
            stderr_cut = bool(stderr_cut or payload.get("stderr_truncated"))
        return self._finalize(
            call_id=call_id, program=spec.name, version=spec.version, status=final_status or STATUS_FAILED,
            started_mono=started_mono, started_at=started_at, purpose=purpose[:240], input_refs=refs,
            input_sha256=input_sha, input_bytes=input_bytes, read_scope=tuple(sorted(spec.read_scope)),
            scope=scope_out, limits=limits, output=output, error_code=error_code, message=error_message,
            output_sha256=output_sha, output_bytes=output_bytes, exit_code=exit_code,
            stdout=stdout, stderr=stderr, stdout_bytes=stdout_bytes, stderr_bytes=stderr_bytes,
            stdout_truncated=stdout_cut, stderr_truncated=stderr_cut,
            artifacts=artifacts, workspace_cleaned=workspace_cleaned,
        )


@dataclass(frozen=True)
class ProgressVerdict:
    progress: bool
    streak: int
    repeated: bool
    reason: str
    should_stop: bool = False


class ProgressTracker:
    """按调用签名与观察摘要检测无进展重复；可 JSON 持久化到任务断点。"""

    def __init__(self, no_progress_limit: int = 2, state: Mapping[str, Any] | None = None):
        if type(no_progress_limit) is not int or not 1 <= no_progress_limit <= 20:
            raise ValueError("no_progress_limit 必须为 1 至 20 的整数")
        self.limit = no_progress_limit
        self._seen: dict[str, str] = {}
        self._streak = 0
        if state:
            seen = state.get("seen", {})
            if not isinstance(seen, Mapping):
                raise ValueError("进度状态 seen 必须为对象")
            self._seen = {str(key): str(value) for key, value in seen.items()}
            streak = state.get("streak", 0)
            if type(streak) is not int or streak < 0:
                raise ValueError("进度状态 streak 无效")
            self._streak = streak

    @staticmethod
    def signature(program: str, version: str | None, payload: Mapping[str, Any]) -> str:
        return sha256_text(canonical_json({"program": program, "version": version, "input": payload}))

    def observe(self, signature: str, observation_digest: str) -> ProgressVerdict:
        previous = self._seen.get(signature)
        if previous is None:
            self._seen[signature] = observation_digest
            self._streak = 0
            return ProgressVerdict(True, 0, False, "new_call")
        if previous != observation_digest:
            self._seen[signature] = observation_digest
            self._streak = 0
            return ProgressVerdict(True, 0, True, "observation_changed")
        self._streak += 1
        return ProgressVerdict(False, self._streak, True, "repeated_call_same_observation", self._streak >= self.limit)

    def record_barren(self, reason: str) -> ProgressVerdict:
        self._streak += 1
        return ProgressVerdict(False, self._streak, False, str(reason), self._streak >= self.limit)

    def state(self) -> dict[str, Any]:
        return {"seen": dict(self._seen), "streak": self._streak}

    @property
    def streak(self) -> int:
        return self._streak


class ModelCallError(Exception):
    """注入式模型调用失败；用于展示失败切换，不定义真实供应商协议。"""

    def __init__(self, code: str = "model_error", message: str = ""):
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)


class ResumeRejected(Exception):
    """断点与当前范围、权限、任务或程序版本不一致时拒绝恢复。"""

    def __init__(self, code: str, message: str, *, conflicts: Sequence[str] = (),
                 checkpoint: Mapping[str, Any] | None = None,
                 remaining: Sequence[Mapping[str, Any]] = ()):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.conflicts = tuple(conflicts)
        self.checkpoint = dict(checkpoint) if checkpoint is not None else None
        self.remaining = tuple(dict(item) for item in remaining)


@dataclass(frozen=True)
class TaskScope:
    account_scope_id: int
    group_scope_id: int
    snapshot_version: str
    snapshot_digest: str
    permission_digest: str

    def __post_init__(self) -> None:
        for name in ("account_scope_id", "group_scope_id"):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError(name + " 必须为正整数")
        for name in ("snapshot_version", "snapshot_digest", "permission_digest"):
            value = getattr(self, name)
            if not isinstance(value, str) or not 1 <= len(value) <= 200 or _DISALLOWED_CONTROL.search(value):
                raise ValueError(name + " 必须为 1 至 200 字的可显示文本")

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_scope_id": self.account_scope_id, "group_scope_id": self.group_scope_id,
            "snapshot_version": self.snapshot_version, "snapshot_digest": self.snapshot_digest,
            "permission_digest": self.permission_digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TaskScope":
        if not isinstance(value, Mapping) or set(value) != {
            "account_scope_id", "group_scope_id", "snapshot_version", "snapshot_digest", "permission_digest"
        }:
            raise ValueError("范围绑定字段不符合契约")
        return cls(
            account_scope_id=value["account_scope_id"], group_scope_id=value["group_scope_id"],
            snapshot_version=value["snapshot_version"], snapshot_digest=value["snapshot_digest"],
            permission_digest=value["permission_digest"],
        )


_REMAINING_STATUSES = ("pending", "in_progress", "done", "blocked")


@dataclass(frozen=True)
class RemainingItem:
    item_id: str
    title: str
    status: str = "pending"
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not 1 <= len(self.item_id) <= 80 or _DISALLOWED_CONTROL.search(self.item_id):
            raise ValueError("剩余事项 item_id 必须为 1 至 80 字文本")
        if not isinstance(self.title, str) or not 1 <= len(self.title.strip()) <= 200 or _DISALLOWED_CONTROL.search(self.title):
            raise ValueError("剩余事项标题必须为 1 至 200 字文本")
        if self.status not in _REMAINING_STATUSES:
            raise ValueError("剩余事项状态无效")
        if not isinstance(self.detail, str) or len(self.detail) > 600 or _DISALLOWED_CONTROL.search(self.detail):
            raise ValueError("剩余事项说明须为至多 600 字文本")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.item_id, "title": self.title, "status": self.status, "detail": self.detail}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RemainingItem":
        if not isinstance(value, Mapping) or not {"id", "title", "status"} <= set(value):
            raise ValueError("剩余事项缺少字段")
        return cls(item_id=value["id"], title=value["title"], status=value["status"], detail=value.get("detail", ""))

    def with_update(self, other: Mapping[str, Any]) -> "RemainingItem":
        detail = other.get("detail", self.detail)
        return RemainingItem(self.item_id, other["title"].strip(), other["status"], detail)


@dataclass(frozen=True)
class Directive:
    directive_id: str
    text: str
    author: str
    appended_at_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.directive_id, str) or not 1 <= len(self.directive_id) <= 40:
            raise ValueError("指令编号无效")
        if not isinstance(self.text, str) or not 1 <= len(self.text.strip()) <= 1200 or "\x00" in self.text:
            raise ValueError("补充指令须为 1 至 1200 字")
        if not isinstance(self.author, str) or not 1 <= len(self.author.strip()) <= 80 or _DISALLOWED_CONTROL.search(self.author):
            raise ValueError("指令来源无效")
        if type(self.appended_at_ms) is not int or self.appended_at_ms < 0:
            raise ValueError("指令时间必须为非负整数毫秒")

    def to_dict(self) -> dict[str, Any]:
        return {
            "directive_id": self.directive_id, "text": self.text,
            "author": self.author, "appended_at_ms": self.appended_at_ms,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Directive":
        if not isinstance(value, Mapping) or set(value) != {"directive_id", "text", "author", "appended_at_ms"}:
            raise ValueError("补充指令字段不符合契约")
        return cls(value["directive_id"], value["text"], value["author"], value["appended_at_ms"])


@dataclass(frozen=True)
class ModelSlot:
    slot_id: str
    call: Callable[[list[dict[str, str]]], Any]

    def __post_init__(self) -> None:
        if not isinstance(self.slot_id, str) or not 1 <= len(self.slot_id) <= 80:
            raise ValueError("模型位置 slot_id 无效")
        if not callable(self.call):
            raise ValueError("模型位置 call 必须可调用")


@dataclass(frozen=True)
class ResolvedProgramCall:
    input: Mapping[str, Any]
    input_refs: tuple[str, ...] = ()
    purpose: str = ""


@dataclass(frozen=True)
class HarnessTask:
    task_id: str
    instructions: str
    scope: TaskScope
    initial_remaining: tuple[RemainingItem, ...] = ()
    max_rounds: int = 8
    no_progress_limit: int = 2
    allowed_programs: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not 1 <= len(self.task_id) <= 80 or _DISALLOWED_CONTROL.search(self.task_id):
            raise ValueError("task_id 须为 1 至 80 字文本")
        if not isinstance(self.instructions, str) or not 1 <= len(self.instructions.strip()) <= 4000 or "\x00" in self.instructions:
            raise ValueError("任务说明须为 1 至 4000 字")
        if not isinstance(self.scope, TaskScope):
            raise ValueError("scope 必须为 TaskScope")
        items = tuple(
            item if isinstance(item, RemainingItem) else RemainingItem.from_dict(item)
            for item in self.initial_remaining
        )
        if len(items) > 100 or len({item.item_id for item in items}) != len(items):
            raise ValueError("初始剩余事项不得超过 100 条且编号不得重复")
        object.__setattr__(self, "initial_remaining", items)
        if type(self.max_rounds) is not int or not 1 <= self.max_rounds <= 32:
            raise ValueError("max_rounds 须为 1 至 32 的整数")
        if type(self.no_progress_limit) is not int or not 1 <= self.no_progress_limit <= 20:
            raise ValueError("no_progress_limit 须为 1 至 20 的整数")
        if self.allowed_programs is not None:
            names = tuple(self.allowed_programs)
            if not names or any(not isinstance(name, str) or not name or len(name) > 80 for name in names):
                raise ValueError("allowed_programs 必须为非空程序名序列")
            object.__setattr__(self, "allowed_programs", tuple(sorted(set(names))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "instructions": self.instructions, "scope": self.scope.to_dict(),
            "initial_remaining": [item.to_dict() for item in self.initial_remaining],
            "max_rounds": self.max_rounds, "no_progress_limit": self.no_progress_limit,
            "allowed_programs": None if self.allowed_programs is None else list(self.allowed_programs),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "HarnessTask":
        if not isinstance(value, Mapping) or set(value) != {
            "task_id", "instructions", "scope", "initial_remaining", "max_rounds", "no_progress_limit", "allowed_programs"
        }:
            raise ValueError("任务快照字段不符合契约")
        allowed = value["allowed_programs"]
        return cls(
            task_id=value["task_id"], instructions=value["instructions"],
            scope=TaskScope.from_dict(value["scope"]),
            initial_remaining=tuple(RemainingItem.from_dict(item) for item in value["initial_remaining"]),
            max_rounds=value["max_rounds"], no_progress_limit=value["no_progress_limit"],
            allowed_programs=None if allowed is None else tuple(allowed),
        )

    def fingerprint(self) -> str:
        return sha256_text(canonical_json(self.to_dict()))


def _deep_plain(value: Any) -> Any:
    return json.loads(canonical_json(value))


@dataclass(frozen=True)
class TaskCheckpoint:
    """可 JSON 持久化的多轮任务断点，不保存模型私有推理。"""

    schema: str
    version: int
    task: Mapping[str, Any]
    task_fingerprint: str
    registry_signature: str
    directives: tuple[Mapping[str, Any], ...]
    remaining: tuple[Mapping[str, Any], ...]
    round: int
    model_calls: int
    program_calls: int
    events: tuple[Mapping[str, Any], ...]
    transcript: tuple[Mapping[str, Any], ...]
    progress: Mapping[str, Any]
    status: str
    summary: str
    error_code: str | None
    last_event_seq: int

    schema_name = "w4.task_checkpoint.v1"
    schema_version = 1

    def to_dict(self) -> dict[str, Any]:
        return _deep_plain({
            "schema": self.schema, "version": self.version, "task": self.task,
            "task_fingerprint": self.task_fingerprint, "registry_signature": self.registry_signature,
            "directives": list(self.directives), "remaining": list(self.remaining),
            "round": self.round, "model_calls": self.model_calls, "program_calls": self.program_calls,
            "events": list(self.events), "transcript": list(self.transcript),
            "progress": self.progress, "status": self.status, "summary": self.summary,
            "error_code": self.error_code, "last_event_seq": self.last_event_seq,
        })

    def to_json(self) -> str:
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | str) -> "TaskCheckpoint":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ValueError("断点不是合法 JSON") from exc
        if not isinstance(value, Mapping):
            raise ValueError("断点必须为对象")
        required = {
            "schema", "version", "task", "task_fingerprint", "registry_signature",
            "directives", "remaining", "round", "model_calls", "program_calls",
            "events", "transcript", "progress", "status", "summary", "error_code", "last_event_seq",
        }
        if set(value) != required:
            raise ValueError("断点字段不符合契约或版本不受支持")
        if value["schema"] != cls.schema_name or value["version"] != cls.schema_version:
            raise ValueError("断点 schema 或版本不受支持")
        plain = _deep_plain(value)
        for field_name in ("directives", "remaining", "events", "transcript"):
            if type(plain[field_name]) is not list:
                raise ValueError("断点集合字段类型无效")
        for field_name in ("round", "model_calls", "program_calls", "last_event_seq"):
            if type(plain[field_name]) is not int or plain[field_name] < 0:
                raise ValueError("断点计数字段无效")
        if not isinstance(plain["progress"], Mapping) or not isinstance(plain["task"], Mapping):
            raise ValueError("断点任务或进度无效")
        statuses = {"running", "completed", "completed_with_remaining", "no_progress",
                    "budget_exhausted", "cancelled", "model_failed", "failed"}
        if plain["status"] not in statuses:
            raise ValueError("断点任务状态无效")
        return cls(
            schema=plain["schema"], version=plain["version"], task=plain["task"],
            task_fingerprint=plain["task_fingerprint"], registry_signature=plain["registry_signature"],
            directives=tuple(plain["directives"]), remaining=tuple(plain["remaining"]),
            round=plain["round"], model_calls=plain["model_calls"], program_calls=plain["program_calls"],
            events=tuple(plain["events"]), transcript=tuple(plain["transcript"]),
            progress=plain["progress"], status=plain["status"], summary=plain["summary"],
            error_code=plain["error_code"], last_event_seq=plain["last_event_seq"],
        )


@dataclass(frozen=True)
class HarnessResult:
    task_id: str
    status: str
    error_code: str | None
    summary: str
    rounds: int
    model_calls: int
    program_calls: int
    remaining: tuple[RemainingItem, ...]
    directives: tuple[Directive, ...]
    events: tuple[dict[str, Any], ...]
    resumed: bool = False

    @property
    def pending_remaining(self) -> tuple[RemainingItem, ...]:
        return tuple(item for item in self.remaining if item.status != "done")

    def to_dict(self) -> dict[str, Any]:
        return _deep_plain({
            "task_id": self.task_id, "status": self.status, "error_code": self.error_code,
            "summary": self.summary, "rounds": self.rounds, "model_calls": self.model_calls,
            "program_calls": self.program_calls,
            "remaining": [item.to_dict() for item in self.remaining],
            "pending_remaining": [item.to_dict() for item in self.pending_remaining],
            "directives": [item.to_dict() for item in self.directives],
            "events": list(self.events), "resumed": self.resumed,
        })


class TaskHarness:
    """多轮治理任务 Harness：模型失败切换、公开展开记录、剩余事项与补充指令、断点恢复。"""

    STATUSES = {"running", "completed", "completed_with_remaining", "no_progress",
                "budget_exhausted", "cancelled", "model_failed", "failed"}

    def __init__(
        self,
        task: HarnessTask,
        slots: Sequence[ModelSlot],
        *,
        registry: ProgramRegistry | None = None,
        executor: ProgramExecutor | None = None,
        ledger: ProgramLedger | None = None,
        artifact_root: str | os.PathLike[str] | None = None,
        work_root: str | os.PathLike[str] | None = None,
        cancel_token: CancelToken | None = None,
        checkpoint_sink: Callable[[TaskCheckpoint], None] | None = None,
        resolve_call: Callable[[Mapping[str, Any], TaskScope], ResolvedProgramCall] | None = None,
        redact_values: Sequence[str] = (),
        max_observation_chars: int = 16000,
        max_model_response_chars: int = 16000,
    ):
        if not isinstance(task, HarnessTask):
            raise TypeError("task 必须为 HarnessTask")
        slots_tuple = tuple(slots)
        if not slots_tuple or any(not isinstance(slot, ModelSlot) for slot in slots_tuple):
            raise ValueError("slots 必须是非空 ModelSlot 序列")
        if type(max_observation_chars) is not int or not 256 <= max_observation_chars <= 200000:
            raise ValueError("max_observation_chars 超出范围")
        if type(max_model_response_chars) is not int or not 256 <= max_model_response_chars <= 200000:
            raise ValueError("max_model_response_chars 超出范围")
        self.task = task
        self.scope = task.scope
        self.slots = slots_tuple
        if executor is not None:
            if registry is not None and registry is not executor.registry:
                raise ValueError("不能同时传入与 executor 不同的 registry")
            self.executor = executor
            self.registry = executor.registry
        else:
            self.registry = registry if registry is not None else builtin_registry()
            self.executor = ProgramExecutor(
                self.registry, ledger=ledger, artifact_root=artifact_root, work_root=work_root,
                redact_values=redact_values,
            )
        self.ledger = self.executor.ledger
        self.cancel_token = cancel_token if cancel_token is not None else CancelToken()
        self.checkpoint_sink = checkpoint_sink
        self.resolve_call = resolve_call
        self._redact_values = tuple(str(v) for v in redact_values if v)
        self.max_observation_chars = max_observation_chars
        self.max_model_response_chars = max_model_response_chars
        self.registry_signature = self.registry.signature(task.allowed_programs)
        self.directives: list[Directive] = []
        self.remaining: list[RemainingItem] = list(task.initial_remaining)
        self.round = 0
        self.model_calls = 0
        self.program_calls = 0
        self.events: list[dict[str, Any]] = []
        self.transcript: list[dict[str, str]] = []
        self.progress = ProgressTracker(task.no_progress_limit)
        self.status = "running"
        self.summary = ""
        self.error_code: str | None = None
        self._event_seq = 0
        self._resumed = False

    def append_directive(self, text: str, *, author: str = "operator", at_ms: int | None = None) -> Directive:
        """宿主/操作者追加指令；模型工具协议不暴露此入口。"""
        if at_ms is None:
            at_ms = int(time.time() * 1000)
        used = [int(item.directive_id[1:]) for item in self.directives if item.directive_id.startswith("d") and item.directive_id[1:].isdigit()]
        directive = Directive(f"d{max(used, default=0) + 1}", text.strip() if isinstance(text, str) else text,
                              author.strip() if isinstance(author, str) else author, at_ms)
        if any(item.directive_id == directive.directive_id for item in self.directives):
            raise ValueError("指令编号冲突")
        self.directives.append(directive)
        return directive

    def pending_remaining(self) -> list[RemainingItem]:
        return [item for item in self.remaining if item.status != "done"]

    def _apply_remaining(self, items: Sequence[Mapping[str, Any]]) -> None:
        for raw in items:
            matched = next((index for index, item in enumerate(self.remaining) if item.item_id == raw["id"]), None)
            if matched is None:
                if len(self.remaining) >= 100:
                    raise ValueError("剩余事项达到 100 条上限")
                parsed = RemainingItem.from_dict(raw)
                self.remaining.append(parsed)
            else:
                self.remaining[matched] = self.remaining[matched].with_update(raw)

    def _event(self, kind: str, **fields: Any) -> dict[str, Any]:
        self._event_seq += 1
        event = {"seq": self._event_seq, "round": self.round, "kind": kind, **fields}
        plain = _deep_plain(event)
        self.events.append(plain)
        return plain

    def _finish(self, status: str, error_code: str | None, summary: str) -> None:
        if status not in self.STATUSES or status == "running":
            raise ValueError("终态无效")
        self.status = status
        self.error_code = error_code
        self.summary = self._redact(summary or "")[:1200]

    def _redact(self, text: str) -> str:
        return _redact(text, self._redact_values)

    def _checkpoint(self) -> TaskCheckpoint:
        return TaskCheckpoint(
            schema=TaskCheckpoint.schema_name, version=TaskCheckpoint.schema_version,
            task=_deep_plain(self.task.to_dict()), task_fingerprint=self.task.fingerprint(),
            registry_signature=self.registry_signature,
            directives=tuple(_deep_plain(item.to_dict()) for item in self.directives),
            remaining=tuple(_deep_plain(item.to_dict()) for item in self.remaining),
            round=self.round, model_calls=self.model_calls, program_calls=self.program_calls,
            events=tuple(_deep_plain(event) for event in self.events),
            transcript=tuple(_deep_plain(message) for message in self.transcript),
            progress=_deep_plain(self.progress.state()), status=self.status,
            summary=self.summary, error_code=self.error_code, last_event_seq=self._event_seq,
        )

    def checkpoint(self) -> TaskCheckpoint:
        """返回当前可 JSON 持久化的完整断点快照。"""
        return self._checkpoint()

    def _emit_checkpoint(self) -> None:
        if self.checkpoint_sink is not None:
            self.checkpoint_sink(self._checkpoint())

    def _result(self, *, resumed: bool) -> HarnessResult:
        return HarnessResult(
            task_id=self.task.task_id, status=self.status, error_code=self.error_code,
            summary=self.summary, rounds=self.round, model_calls=self.model_calls,
            program_calls=self.program_calls, remaining=tuple(self.remaining),
            directives=tuple(self.directives), events=tuple(_deep_plain(event) for event in self.events),
            resumed=resumed,
        )

    def _allowed_specs(self) -> list[ProgramSpec]:
        if self.task.allowed_programs is None:
            return self.registry.list_specs()
        return [self.registry.resolve(name) for name in self.task.allowed_programs]

    def _build_prompt(self) -> list[dict[str, str]]:
        specs = self._allowed_specs()
        public_specs = []
        for spec in specs:
            public_specs.append({
                "name": spec.name, "version": spec.version, "title": spec.title,
                "description": spec.description, "read_scope": sorted(spec.read_scope),
                "input_schema": spec.input_schema, "limits": spec.public_dict()["limits"],
            })
        task_message = {
            "harness_protocol": "w4.task.v1",
            "task_id": self.task.task_id,
            "instructions": self.task.instructions,
            "scope": self.scope.to_dict(),
            "allowed_programs": public_specs,
            "directives": [item.to_dict() for item in self.directives],
            "remaining": [item.to_dict() for item in self.remaining],
            "round": self.round + 1, "max_rounds": self.task.max_rounds,
            "response_contract": {
                "tool_call": {"tool": "run_program", "program": "...", "version": "可选",
                              "arguments": {}, "purpose": "公开目的", "remaining": "可选 upsert 列表"},
                "done": {"done": True, "summary": "结论", "remaining": "可选 upsert 列表"},
                "rule": "只返回一个 JSON 对象；不要输出或保存私有推理。",
            },
        }
        messages = [{"role": "user", "content": canonical_json(task_message)}]
        messages.extend({"role": item["role"], "content": item["content"]} for item in self.transcript)
        return messages

    def _parse_action(self, raw: Any) -> tuple[dict[str, Any] | None, str | None]:
        if isinstance(raw, Mapping):
            try:
                encoded = canonical_json(raw)
            except (TypeError, ValueError, RecursionError):
                return None, "response_not_json"
            if len(encoded) > self.max_model_response_chars:
                return None, "response_too_large"
            try:
                value = json.loads(encoded)
            except ValueError:
                return None, "response_not_json"
        elif isinstance(raw, str):
            if len(raw) > self.max_model_response_chars:
                return None, "response_too_large"
            try:
                value = json.loads(raw, object_pairs_hook=_unique_object_pairs)
            except (ValueError, TypeError, RecursionError):
                return None, "response_not_json"
        else:
            return None, "response_not_object"
        if not isinstance(value, dict):
            return None, "response_not_object"
        remaining = value.get("remaining")
        if remaining is not None:
            remaining, error = _validate_remaining_payload(remaining)
            if error:
                return None, error
        if "done" in value:
            if set(value) - {"done", "summary", "remaining"} or value.get("done") is not True:
                return None, "invalid_done_action"
            summary = value.get("summary")
            if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 1200 or "\x00" in summary:
                return None, "invalid_done_summary"
            action: dict[str, Any] = {"done": True, "summary": summary.strip()}
            if remaining is not None:
                action["remaining"] = remaining
            return action, None
        if value.get("tool") != "run_program":
            return None, "unsupported_tool"
        allowed = {"tool", "program", "version", "arguments", "purpose", "remaining"}
        required = {"tool", "program", "arguments", "purpose"}
        if not required <= set(value) or set(value) - allowed:
            return None, "invalid_tool_action_fields"
        program, arguments, purpose = value["program"], value["arguments"], value["purpose"]
        version = value.get("version")
        if (
            not isinstance(program, str)
            or not re.fullmatch(r"[a-z][a-z0-9._-]{0,79}", program)
            or not isinstance(arguments, Mapping)
            or not isinstance(purpose, str) or not 1 <= len(purpose.strip()) <= 240
            or _DISALLOWED_CONTROL.search(purpose)
            or (version is not None and (not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)))
        ):
            return None, "invalid_tool_action_fields"
        try:
            args_plain = _deep_plain(dict(arguments))
        except (TypeError, ValueError, RecursionError):
            return None, "arguments_not_json"
        if len(canonical_json(args_plain)) > self.max_model_response_chars:
            return None, "arguments_too_large"
        action = {
            "tool": "run_program", "program": program, "arguments": args_plain,
            "purpose": purpose.strip(),
        }
        if version is not None:
            action["version"] = version
        if remaining is not None:
            action["remaining"] = remaining
        return action, None

    def _invoke_model(self, prompt: Sequence[Mapping[str, str]]) -> tuple[dict[str, Any] | None, str, str | None]:
        for slot_index, slot in enumerate(self.slots, 1):
            if self.cancel_token.cancelled:
                return None, "cancelled", None
            self.model_calls += 1
            try:
                raw = slot.call([dict(message) for message in prompt])
            except Exception as exc:
                if isinstance(exc, ModelCallError):
                    code, raw_message = exc.code, exc.message
                else:
                    code, raw_message = "model_call_failed", f"{type(exc).__name__}: {str(exc)[:160]}"
                message = self._redact(_DISALLOWED_CONTROL.sub("", raw_message))[:200]
                self._event("model", slot_index=slot_index, slot_id=slot.slot_id,
                            status="failed", error_code=str(code)[:80], message=message)
                continue
            action, error = self._parse_action(raw)
            if error:
                try:
                    response_chars = len(raw) if isinstance(raw, str) else len(canonical_json(raw)) if isinstance(raw, Mapping) else 0
                except (TypeError, ValueError, RecursionError):
                    response_chars = 0
                response_sha = sha256_text(raw) if isinstance(raw, str) else None
                self._event("model", slot_index=slot_index, slot_id=slot.slot_id,
                            status="invalid", error_code=error, response_chars=response_chars,
                            response_sha256=response_sha)
                return None, "invalid", error
            self._event("model", slot_index=slot_index, slot_id=slot.slot_id,
                        status="succeeded", action=action)
            return action, "ok", None
        return None, "failed", "all_model_slots_failed"

    def _resolve_program(self, action: Mapping[str, Any]) -> ResolvedProgramCall:
        if self.resolve_call is None:
            return ResolvedProgramCall(
                input=dict(action["arguments"]), input_refs=(), purpose=str(action["purpose"])
            )
        resolved = self.resolve_call(action, self.scope)
        if not isinstance(resolved, ResolvedProgramCall):
            raise ValueError("resolve_call 必须返回 ResolvedProgramCall")
        return resolved

    def _prune_observation(self, text: str) -> str:
        if len(text) <= self.max_observation_chars:
            return text
        half = max(64, self.max_observation_chars // 2 - 128)
        return canonical_json({
            "truncated": True, "original_chars": len(text),
            "head": text[:half], "omitted_chars": len(text) - 2 * half, "tail": text[-half:],
            "note": "模型上下文只保留首尾节选；完整结果见本任务事件中的程序结果。",
        })

    def run(self) -> HarnessResult:
        if self.status != "running":
            return self._result(resumed=self._resumed)
        if self.cancel_token.cancelled:
            self._finish("cancelled", "cancelled", self.cancel_token.reason or "任务已取消")
            self._emit_checkpoint()
            return self._result(resumed=self._resumed)
        while self.status == "running":
            if self.cancel_token.cancelled:
                self._finish("cancelled", "cancelled", self.cancel_token.reason or "任务已取消")
                self._emit_checkpoint()
                break
            if self.round >= self.task.max_rounds:
                self._finish("budget_exhausted", "max_rounds", "达到任务最大模型轮次")
                self._emit_checkpoint()
                break
            self.round += 1
            prompt = self._build_prompt()
            action, outcome, error = self._invoke_model(prompt)
            if outcome == "cancelled":
                self._finish("cancelled", "cancelled", self.cancel_token.reason or "任务已取消")
                self._emit_checkpoint()
                break
            if outcome == "failed":
                self._finish("model_failed", error or "all_model_slots_failed", "所有配置模型位置均失败")
                self._emit_checkpoint()
                break
            if outcome == "invalid":
                verdict = self.progress.record_barren("invalid_model_output")
                if verdict.should_stop:
                    self._finish("no_progress", "no_progress", f"模型连续输出不符合协议：{error}")
                    self._emit_checkpoint()
                    break
                self._emit_checkpoint()
                continue
            assert action is not None
            self.transcript.append({"role": "assistant", "content": canonical_json(action)})
            if action.get("done"):
                if "remaining" in action:
                    self._apply_remaining(action["remaining"])
                pending = self.pending_remaining()
                status = "completed" if not pending else "completed_with_remaining"
                self._finish(status, None, action["summary"])
                self._emit_checkpoint()
                break
            try:
                resolved = self._resolve_program(action)
            except Exception as exc:
                message = self._redact(f"{type(exc).__name__}: {str(exc)[:160]}")
                self._event("program_resolution_failed", program=action["program"], message=message)
                observation = canonical_json({"ok": False, "status": "invalid_input", "error": {"code": "call_resolution_failed", "message": message}})
                self.transcript.append({"role": "user", "content": observation})
                if "remaining" in action:
                    self._apply_remaining(action["remaining"])
                verdict = self.progress.record_barren("program_resolution_failed")
                if verdict.should_stop:
                    self._finish("no_progress", "no_progress", "程序调用解析连续失败且无进展")
                self._emit_checkpoint()
                if self.status != "running":
                    break
                continue
            call = ProgramCall(
                program=action["program"], version=action.get("version"), input=resolved.input,
                purpose=resolved.purpose or action["purpose"], input_refs=tuple(resolved.input_refs),
                scope=self.scope.to_dict(),
            )
            result = self.executor.execute(call, cancel_token=self.cancel_token)
            self.program_calls += 1
            if "remaining" in action:
                self._apply_remaining(action["remaining"])
            try:
                signature = ProgressTracker.signature(action["program"], result.version or action.get("version"), resolved.input)
            except (TypeError, ValueError, RecursionError):
                # 自定义 resolver 提供非 JSON 输入时，执行器已拒绝；仍用模型动作摘要稳定计入无进展检测。
                signature = ProgressTracker.signature(
                    action["program"], result.version or action.get("version"),
                    {"invalid_resolved_input_digest": result.input_sha256, "action": action["arguments"]},
                )
            observation_digest = sha256_text(canonical_json({
                "status": result.status, "error_code": result.error_code,
                "output_sha256": result.output_sha256,
                "artifacts": [artifact.sha256 for artifact in result.artifacts],
            }))
            verdict = self.progress.observe(signature, observation_digest)
            self._event(
                "program", call_id=result.call_id, program=action["program"],
                requested_version=action.get("version"), resolved_version=result.version,
                purpose=resolved.purpose or action["purpose"],
                progress=verdict.__dict__, result=result.to_dict(),
            )
            observation = self._prune_observation(canonical_json(result.tool_envelope()))
            self.transcript.append({"role": "user", "content": observation})
            if self.cancel_token.cancelled or result.status == STATUS_CANCELLED:
                self._finish("cancelled", "cancelled", self.cancel_token.reason or result.message or "任务已取消")
                self._emit_checkpoint()
                break
            if verdict.should_stop:
                self._finish("no_progress", "no_progress", f"重复调用且无新观察：{verdict.reason}")
                self._emit_checkpoint()
                break
            self._emit_checkpoint()
        return self._result(resumed=self._resumed)

    @classmethod
    def resume(
        cls,
        checkpoint: TaskCheckpoint | Mapping[str, Any] | str,
        slots: Sequence[ModelSlot],
        *,
        current_scope: TaskScope | Mapping[str, Any],
        registry: ProgramRegistry | None = None,
        executor: ProgramExecutor | None = None,
        ledger: ProgramLedger | None = None,
        artifact_root: str | os.PathLike[str] | None = None,
        work_root: str | os.PathLike[str] | None = None,
        cancel_token: CancelToken | None = None,
        checkpoint_sink: Callable[[TaskCheckpoint], None] | None = None,
        resolve_call: Callable[[Mapping[str, Any], TaskScope], ResolvedProgramCall] | None = None,
        redact_values: Sequence[str] = (),
        max_observation_chars: int = 16000,
        max_model_response_chars: int = 16000,
    ) -> "TaskHarness":
        try:
            parsed = checkpoint if isinstance(checkpoint, TaskCheckpoint) else TaskCheckpoint.from_dict(checkpoint)
        except (TypeError, ValueError) as exc:
            raise ResumeRejected("checkpoint_invalid", f"断点无效：{exc}") from exc
        data = parsed.to_dict()
        remaining_raw = tuple(data["remaining"])
        try:
            task = HarnessTask.from_dict(data["task"])
        except (TypeError, ValueError) as exc:
            raise ResumeRejected("checkpoint_invalid", f"断点任务无效：{exc}", conflicts=("task",),
                                 checkpoint=data, remaining=remaining_raw) from exc
        if task.fingerprint() != data["task_fingerprint"]:
            raise ResumeRejected("checkpoint_integrity", "断点任务指纹不一致", conflicts=("task_fingerprint",),
                                 checkpoint=data, remaining=remaining_raw)
        if not isinstance(current_scope, TaskScope):
            try:
                current_scope = TaskScope.from_dict(current_scope)
            except (TypeError, ValueError) as exc:
                raise ResumeRejected("scope_invalid", f"当前范围无效：{exc}", conflicts=("scope",),
                                     checkpoint=data, remaining=remaining_raw) from exc
        stored_scope = task.scope.to_dict()
        current = current_scope.to_dict()
        conflicts = sorted(key for key in stored_scope if stored_scope[key] != current[key])
        if conflicts:
            raise ResumeRejected(
                "scope_binding_changed", "账号、群、快照版本或权限已变化，拒绝沿用旧断点；请重新核对范围后新建任务。",
                conflicts=conflicts, checkpoint=data, remaining=remaining_raw,
            )
        if executor is not None:
            if registry is not None and registry is not executor.registry:
                raise ValueError("不能同时传入与 executor 不同的 registry")
            harness_registry, harness_executor = executor.registry, executor
        else:
            harness_registry = registry if registry is not None else builtin_registry()
            harness_executor = ProgramExecutor(
                harness_registry, ledger=ledger, work_root=work_root,
                artifact_root=artifact_root, redact_values=redact_values,
            )
        try:
            signature = harness_registry.signature(task.allowed_programs)
        except ProgramLookupError as exc:
            raise ResumeRejected("program_versions_changed", str(exc), conflicts=("registry_signature",),
                                 checkpoint=data, remaining=remaining_raw) from exc
        if signature != data["registry_signature"]:
            raise ResumeRejected(
                "program_versions_changed", "可用分析程序的版本已变化，拒绝复用旧断点；请重新核对程序契约。",
                conflicts=("registry_signature",), checkpoint=data, remaining=remaining_raw,
            )
        harness = cls(
            task, slots, registry=harness_registry, executor=harness_executor,
            artifact_root=artifact_root, work_root=work_root, cancel_token=cancel_token,
            checkpoint_sink=checkpoint_sink, resolve_call=resolve_call,
            redact_values=redact_values, max_observation_chars=max_observation_chars,
            max_model_response_chars=max_model_response_chars,
        )
        try:
            harness.directives = [Directive.from_dict(item) for item in data["directives"]]
            harness.remaining = [RemainingItem.from_dict(item) for item in data["remaining"]]
            harness.progress = ProgressTracker(task.no_progress_limit, data["progress"])
        except (TypeError, ValueError) as exc:
            raise ResumeRejected("checkpoint_invalid", f"断点内容无效：{exc}", conflicts=("state",),
                                 checkpoint=data, remaining=remaining_raw) from exc
        harness.round = data["round"]
        harness.model_calls = data["model_calls"]
        harness.program_calls = data["program_calls"]
        harness.events = [_deep_plain(event) for event in data["events"]]
        harness.transcript = [dict(item) for item in data["transcript"]]
        harness.status = data["status"]
        harness.summary = data["summary"]
        harness.error_code = data["error_code"]
        harness._event_seq = max(
            data["last_event_seq"], max((event.get("seq", 0) for event in harness.events), default=0)
        )
        harness._resumed = True
        return harness


def _unique_object_pairs(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复的 JSON 键")
        result[key] = value
    return result


def _validate_remaining_payload(value: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    if type(value) is not list or len(value) > 100:
        return None, "invalid_remaining"
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or not {"id", "title", "status"} <= set(item) or set(item) - {"id", "title", "status", "detail"}:
            return None, "invalid_remaining"
        try:
            parsed = RemainingItem(
                item_id=item["id"], title=item["title"], status=item["status"],
                detail=item.get("detail", ""),
            )
        except (TypeError, ValueError):
            return None, "invalid_remaining"
        if parsed.item_id in seen:
            return None, "duplicate_remaining_id"
        seen.add(parsed.item_id)
        result.append(parsed.to_dict())
    return result, None
