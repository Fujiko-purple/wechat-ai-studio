"""R5 · 工作库里的程序回执原语（只存审计回执，不执行程序、不做授权）。

- 表建在既有 `worklog.open_work(world_path)` 的独立 SQLite 内：`studio_program_receipts` 与
  `studio_program_receipt_artifacts`，写路径懒建；只读回读绝不建库、建表或建索引。
- 主键 `(bucket, job, op_key, attempt)`。`bucket` 必须恰为 `workspace.binding(world, scope)`
  的 64 位小写 hex；`fingerprint` 绑定协议、程序名、已解析程序版本与 canonical 输入摘要。
  同键换输入/程序/版本只会冲突，绝不命中旧回执；范围授权由调用方每次重验。
- `start` 是原子领取：没有记录才创建 attempt=1；重复调用返回既有记录且 `acquired=False`。
  只有最新尝试为 failed/cancelled 且显式 `retry=True` 才新建 attempt+1；旧尝试及其回执、
  产物字节全部保留。completed 之后 retry 不领取。
- `finish` 必须给出匹配最新尝试的 `attempt`：旧尝试 `stale_attempt`；所有终态按 attempt
  不可变（相同 payload 重放幂等，异内容 `terminal_immutable`）。终态、公开参数、安全审计
  白名单、公开输出与产物字节在同一个 BEGIN IMMEDIATE 事务内写入，任何校验失败整体回滚。
- 只消费 `ProgramResult.audit_record()` / `tool_envelope()` 的白名单字段；不接收原始输入、
  私有推理或任意对象。产物只接收调用方内存中的 bytes，元数据取审计白名单，绝不接受路径。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any

from ..storage import worklog
from .program_runtime import (
    ProgramResult,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_INPUT_INVALID,
    STATUS_NOT_FOUND,
    STATUS_OUTPUT_TOO_LARGE,
    STATUS_SUCCEEDED,
    STATUS_TIMED_OUT,
)
from .programs import PROTOCOL_VERSION, canonical_json, sha256_text

RECEIPT_SCHEMA = "w4.program_receipt.v1"
RECEIPT_TABLE = "studio_program_receipts"
ARTIFACT_TABLE = "studio_program_receipt_artifacts"
AUDIT_SCHEMA = "w4.program_call.v1"
ATTEMPT_STARTED = "started"
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})

#: ProgramResult.audit_record() 全部公开字段的固定白名单；artifacts 只取 name/media_type/sha256/size_bytes。
AUDIT_FIELDS = (
    "schema", "protocol_version", "call_id", "program", "version", "purpose", "input_refs",
    "input_sha256", "input_bytes", "read_scope", "scope", "limits", "status", "ok",
    "error_code", "message", "exit_code", "duration_ms", "started_at", "finished_at",
    "stdout", "stderr", "stdout_bytes", "stderr_bytes", "stdout_truncated", "stderr_truncated",
    "output_sha256", "output_bytes", "artifacts", "workspace_cleaned",
)
_AUDIT_KEYS = frozenset(AUDIT_FIELDS)
_ARTIFACT_FIELDS = ("name", "media_type", "sha256", "size_bytes")
_STATUSES = frozenset({
    STATUS_SUCCEEDED, STATUS_FAILED, STATUS_TIMED_OUT, STATUS_CANCELLED,
    STATUS_INPUT_INVALID, STATUS_OUTPUT_TOO_LARGE, STATUS_NOT_FOUND,
})

_BUCKET_RE = re.compile(r"[0-9a-f]{64}")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")
_PROGRAM_RE = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_ARTIFACT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_KEY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_SCOPE_BYTES = 4096
_MAX_LIMITS_BYTES = 4096
_MAX_MESSAGE_CHARS = 512
_INT64 = 2**63 - 1

#: public_args 只接受有界公开投影；以下键名（递归、大小写不敏感）视为私有输入/推理/凭据/宿主路径。
_PUBLIC_PRIVATE_KEYS = frozenset({
    "input", "raw_input", "original_input", "full_input", "raw_inputs",
    "reasoning", "reasoning_content", "private_reasoning", "thought", "thoughts", "thinking",
    "chain_of_thought", "api_key", "apikey", "authorization", "access_token", "refresh_token",
    "auth_token", "secret", "secrets", "password", "passwd", "credential", "credentials",
    "token", "tokens", "path", "paths", "host_path", "host_paths", "relative_path",
    "file_path", "file_paths", "filename", "directory", "dir", "workspace_path", "work_root",
    "artifact_root", "command", "cmd", "shell", "script", "code", "env", "environ",
    "environment", "prompt", "prompts", "messages", "transcript", "raw_response",
    "response", "completion", "logprobs",
})

_COLUMNS = (
    "bucket, job, op_key, attempt, fingerprint, state, program, program_version, "
    "protocol_version, input_sha256, public_args, input_refs, purpose, audit_json, "
    "output_json, output_sha256, output_bytes, error_code, started_at, updated_at, finished_at"
)
_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {RECEIPT_TABLE} (
      bucket TEXT NOT NULL,
      job TEXT NOT NULL,
      op_key TEXT NOT NULL,
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      fingerprint TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('started','completed','failed','cancelled')),
      program TEXT NOT NULL,
      program_version TEXT NOT NULL,
      protocol_version TEXT NOT NULL,
      input_sha256 TEXT NOT NULL,
      public_args TEXT NOT NULL,
      input_refs TEXT NOT NULL,
      purpose TEXT NOT NULL,
      audit_json TEXT,
      output_json TEXT,
      output_sha256 TEXT,
      output_bytes INTEGER,
      error_code TEXT,
      started_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      finished_at TEXT,
      PRIMARY KEY (bucket, job, op_key, attempt)
    )""",
    f"""CREATE INDEX IF NOT EXISTS studio_program_receipts_by_job
      ON {RECEIPT_TABLE}(bucket, job, updated_at DESC)""",
    f"""CREATE TABLE IF NOT EXISTS {ARTIFACT_TABLE} (
      bucket TEXT NOT NULL,
      job TEXT NOT NULL,
      op_key TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      position INTEGER NOT NULL,
      name TEXT NOT NULL,
      media_type TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
      data BLOB NOT NULL,
      PRIMARY KEY (bucket, job, op_key, attempt, name),
      FOREIGN KEY (bucket, job, op_key, attempt)
        REFERENCES {RECEIPT_TABLE}(bucket, job, op_key, attempt) ON DELETE CASCADE
    )""",
)


class ReceiptError(ValueError):
    """回执存储错误基类；`code` 为稳定机器可读原因。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


class ReceiptInvalid(ReceiptError):
    """输入、审计白名单、摘要/大小或产物字节校验失败（写路径整体回滚）。"""


class ReceiptConflict(ReceiptError):
    """同键换内容、旧尝试写入或改写不可变终态。"""


class ReceiptNotFound(ReceiptError):
    """指定任务/尝试没有回执（终态写入要求先 start）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _validate_bucket(bucket: Any) -> str:
    if not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket):
        raise ReceiptInvalid("invalid_bucket", "bucket 必须是 workspace.binding 生成的 64 位小写十六进制摘要")
    return bucket


def _validate_job(job: Any) -> str:
    if (
        not isinstance(job, str) or not 1 <= len(job) <= 80 or not job.strip()
        or _KEY_CONTROL_RE.search(job)
    ):
        raise ReceiptInvalid("invalid_job", "job 必须为 1 至 80 字的非空文本且不含控制字符")
    return job


def _validate_op_key(op_key: Any) -> str:
    if (
        not isinstance(op_key, str) or not 1 <= len(op_key) <= 128 or not op_key.strip()
        or _KEY_CONTROL_RE.search(op_key)
    ):
        raise ReceiptInvalid("invalid_op_key", "op_key 必须为 1 至 128 字的稳定键且不含控制字符")
    return op_key


def _validate_key(bucket: Any, job: Any, op_key: Any) -> None:
    _validate_bucket(bucket)
    _validate_job(job)
    _validate_op_key(op_key)


def _validate_attempt(attempt: Any) -> int:
    if type(attempt) is not int or not 1 <= attempt <= _INT64:
        raise ReceiptInvalid("invalid_attempt", "attempt 必须为正整数")
    return attempt


def _validate_program(program: Any) -> str:
    if not isinstance(program, str) or len(program) > 80 or not _PROGRAM_RE.fullmatch(program):
        raise ReceiptInvalid("invalid_program", "程序名必须为小写注册名且不超过 80 字")
    return program


def _validate_version(version: Any) -> str:
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ReceiptInvalid("invalid_version", "程序版本必须为已解析的 主.次.修订 三段数字")
    return version


def _validate_input_digest(value: Any) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ReceiptInvalid("invalid_input_digest", "input_sha256 必须为 sha256:<64 位小写 hex>")
    return value


def _validate_artifact_name(name: Any, *, code: str = "artifact_invalid") -> str:
    if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name):
        raise ReceiptInvalid(code, "产物名非法")
    return name


def _check_json_tree(value: Any, *, forbidden_code: str | None = None, depth: int = 0) -> None:
    if depth > 64:
        raise ValueError("JSON 嵌套过深")
    if value is None or type(value) in (bool, int, str):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("不允许 NaN/Infinity")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON 对象键必须为字符串")
            if forbidden_code is not None and key.casefold() in _PUBLIC_PRIVATE_KEYS:
                raise ReceiptInvalid(forbidden_code, f"公开参数不得包含私有/宿主字段：{key}")
            _check_json_tree(item, forbidden_code=forbidden_code, depth=depth + 1)
        return
    if type(value) in (list, tuple):
        for item in value:
            _check_json_tree(item, forbidden_code=forbidden_code, depth=depth + 1)
        return
    raise ValueError("只允许 JSON 基础类型")


def _bounded_json(
    value: Any, *, max_bytes: int, code: str, name: str, forbidden_code: str | None = None
) -> tuple[str, Any]:
    """沿用 programs.canonical_json；校验边界并以同一份规范 JSON 往返成普通值。"""
    try:
        _check_json_tree(value, forbidden_code=forbidden_code)
        text = canonical_json(value)
    except ReceiptInvalid:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise ReceiptInvalid(code + "_invalid", f"{name} 不是合法 JSON 对象/字段") from exc
    if len(text.encode("utf-8")) > max_bytes:
        raise ReceiptInvalid(code + "_too_large", f"{name} 超过 {max_bytes} 字节上限")
    return text, json.loads(text)


def _validate_input_refs(value: Any, max_refs: int, code: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > max_refs:
        raise ReceiptInvalid(code, f"input_refs 必须为至多 {max_refs} 个非空短引用")
    refs: list[str] = []
    for ref in value:
        if (
            not isinstance(ref, str) or not 1 <= len(ref) <= 200
            or _DISALLOWED_CONTROL.search(ref)
        ):
            raise ReceiptInvalid(code, "input_refs 须由 1 至 200 字的非空文本组成")
        refs.append(ref)
    return refs


def input_digest(value: Any) -> str:
    """输入版本摘要：现有 canonical_json 的 UTF-8 SHA-256，与 ProgramResult.input_sha256 同格式。"""
    try:
        text = canonical_json(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ReceiptInvalid("invalid_input", "输入无法规范化为 JSON，不能生成摘要") from exc
    return sha256_text(text)


def receipt_fingerprint(program: str, version: str, input_sha256: str) -> str:
    """绑定协议、程序名、已解析程序版本与 canonical 输入摘要的稳定指纹。"""
    _validate_program(program)
    _validate_version(version)
    _validate_input_digest(input_sha256)
    material = canonical_json({
        "domain": RECEIPT_SCHEMA,
        "protocol_version": PROTOCOL_VERSION,
        "program": program,
        "version": version,
        "input_sha256": input_sha256,
    })
    return sha256_text(material)


def _ensure_schema(conn) -> None:
    # 逐条执行而不是 executescript：后者会隐式 COMMIT，破坏与终态写入的同一事务。
    for statement in _DDL:
        conn.execute(statement)


def _sha256_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class ProgramReceiptStore:
    """程序回执的工作库持久化原语；不执行任何程序，不验证账号/群授权。"""

    def __init__(
        self,
        world_path,
        *,
        max_public_args_bytes: int = 4096,
        max_input_refs: int = 50,
        max_output_bytes: int = 256 * 1024,
        max_artifact_bytes: int = 1024 * 1024,
        max_artifacts: int = 16,
        max_stdio_bytes: int = 64 * 1024,
        max_audit_bytes: int = 256 * 1024,
    ):
        for name, value, maximum in (
            ("max_public_args_bytes", max_public_args_bytes, 64 * 1024),
            ("max_input_refs", max_input_refs, 200),
            ("max_output_bytes", max_output_bytes, 8 * 1024 * 1024),
            ("max_artifact_bytes", max_artifact_bytes, 32 * 1024 * 1024),
            ("max_artifacts", max_artifacts, 64),
            ("max_stdio_bytes", max_stdio_bytes, 1024 * 1024),
            ("max_audit_bytes", max_audit_bytes, 8 * 1024 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} 必须为 1 至 {maximum} 的整数")
        self.world_path = world_path
        self.max_public_args_bytes = max_public_args_bytes
        self.max_input_refs = max_input_refs
        self.max_output_bytes = max_output_bytes
        self.max_artifact_bytes = max_artifact_bytes
        self.max_artifacts = max_artifacts
        self.max_stdio_bytes = max_stdio_bytes
        self.max_audit_bytes = max_audit_bytes

    # ---------------------------------------------------------------- 只读回读

    def get(self, bucket: str, job: str, op_key: str, *, attempt: int | None = None) -> dict | None:
        """按 bucket+job+op_key 取最新尝试；给 attempt 时取特定尝试。未建表/无库返回 None。"""
        _validate_key(bucket, job, op_key)
        if attempt is not None:
            _validate_attempt(attempt)
        with worklog.open_work(self.world_path) as conn:
            if conn is None or not worklog.exists(conn, RECEIPT_TABLE):
                return None
            row = (
                self._attempt_row(conn, bucket, job, op_key, attempt)
                if attempt is not None
                else self._latest_row(conn, bucket, job, op_key)
            )
            return self._receipt(conn, row) if row is not None else None

    def records(self, bucket: str, job: str) -> list[dict]:
        """按任务回读该 bucket+job 下全部尝试（含失败/取消历史），按写入顺序返回公开回执。"""
        _validate_bucket(bucket)
        _validate_job(job)
        with worklog.open_work(self.world_path) as conn:
            if conn is None or not worklog.exists(conn, RECEIPT_TABLE):
                return []
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM {RECEIPT_TABLE} WHERE bucket=? AND job=? ORDER BY rowid",
                (bucket, job),
            ).fetchall()
            return [self._receipt(conn, row) for row in rows]

    def receipts_page(
        self, bucket: str, job: str, *, limit: int = 10, before: int | None = None,
        output_chars: int = 2000,
    ) -> dict:
        """有界只读详情页：只 SELECT 公开列、单页 LIMIT 与 output_json 前缀，绝不读取 BLOB/audit。

        未建库/无表返回 available=False，不建库建表；结构损坏静默降级为 unavailable。
        产物只批量读元数据（不读 data BLOB），产物表不可用时仍返回回执但标记 artifacts_available=False。
        """
        _validate_bucket(bucket)
        _validate_job(job)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ReceiptInvalid("invalid_limit", "回执页 limit 必须在 1 至 100 之间")
        if before is not None and (
            type(before) is not int or not 1 <= before <= _INT64
        ):
            raise ReceiptInvalid("invalid_before", "回执页游标必须为正整数")
        if type(output_chars) is not int or not 1 <= output_chars <= 10000:
            raise ReceiptInvalid("invalid_output_chars", "回执页输出前缀上限必须在 1 至 10000 字符之间")

        unavailable = {
            "available": False, "error": None, "rows": [], "total": 0,
            "has_more": False, "next_before": None, "artifacts_available": False,
        }
        try:
            with worklog.open_work(self.world_path) as conn:
                if conn is None or not worklog.exists(conn, RECEIPT_TABLE):
                    unavailable["error"] = "receipt_store_absent"
                    return unavailable
                total = conn.execute(
                    f"SELECT COUNT(*) FROM {RECEIPT_TABLE} WHERE bucket=? AND job=?",
                    (bucket, job),
                ).fetchone()[0]
                where = "bucket=? AND job=?"
                params = [bucket, job]
                if before is not None:
                    where += " AND rowid < ?"
                    params.append(before)
                rows = conn.execute(
                    "SELECT rowid AS cursor, op_key, attempt, state, program, program_version, "
                    "purpose, input_refs, public_args, started_at, updated_at, finished_at, "
                    "error_code, output_sha256, output_bytes, "
                    "CASE WHEN typeof(output_json)='text' "
                    "THEN substr(output_json, 1, ?) ELSE NULL END AS output_head, "
                    "CASE WHEN typeof(output_json)='text' "
                    "THEN length(output_json) ELSE NULL END AS output_chars, "
                    "typeof(output_json) AS output_kind "
                    f"FROM {RECEIPT_TABLE} WHERE {where} ORDER BY rowid DESC LIMIT ?",
                    (output_chars + 1, *params, limit + 1),
                ).fetchall()
                has_more = len(rows) > limit
                selected = rows[:limit]
                artifacts: dict[tuple[str, int], list[dict]] = {}
                artifacts_available = False
                if selected and worklog.exists(conn, ARTIFACT_TABLE):
                    try:
                        clauses = " OR ".join(
                            "(op_key=? AND attempt=?)" for _row in selected
                        )
                        pairs: list[Any] = []
                        for row in selected:
                            pairs.extend((row["op_key"], row["attempt"]))
                        artifact_rows = conn.execute(
                            "SELECT op_key, attempt, name, media_type, sha256, size_bytes "
                            f"FROM {ARTIFACT_TABLE} WHERE bucket=? AND job=? AND ({clauses}) "
                            "ORDER BY op_key, attempt, position LIMIT ?",
                            (bucket, job, *pairs, limit * 64 + 16),
                        ).fetchall()
                        for item in artifact_rows:
                            artifacts.setdefault((item["op_key"], item["attempt"]), []).append({
                                "name": item["name"], "media_type": item["media_type"],
                                "sha256": item["sha256"], "size_bytes": item["size_bytes"],
                            })
                        artifacts_available = True
                    except Exception:
                        artifacts.clear()
                        artifacts_available = False
                page_rows = []
                for row in selected:
                    item = dict(row)
                    item["artifacts"] = artifacts.get(
                        (item["op_key"], item["attempt"]), []
                    )
                    page_rows.append(item)
                return {
                    "available": True, "error": None, "rows": page_rows,
                    "total": int(total), "has_more": has_more,
                    "next_before": int(selected[-1]["cursor"]) if has_more and selected else None,
                    "artifacts_available": artifacts_available,
                }
        except Exception:
            unavailable["error"] = "receipt_store_unreadable"
            return unavailable

    def artifact_bytes(
        self, bucket: str, job: str, op_key: str, name: str, *, attempt: int | None = None
    ) -> bytes | None:
        """读取某尝试（默认最新）的产物字节；读时复核长度与摘要。无表/无记录/无产物返回 None。"""
        _validate_key(bucket, job, op_key)
        if attempt is not None:
            _validate_attempt(attempt)
        _validate_artifact_name(name, code="invalid_artifact_name")
        with worklog.open_work(self.world_path) as conn:
            if (
                conn is None or not worklog.exists(conn, RECEIPT_TABLE)
                or not worklog.exists(conn, ARTIFACT_TABLE)
            ):
                return None
            if attempt is None:
                row = self._latest_row(conn, bucket, job, op_key)
                if row is None:
                    return None
                attempt = int(row["attempt"])
            blob = conn.execute(
                f"SELECT sha256, size_bytes, data FROM {ARTIFACT_TABLE} "
                "WHERE bucket=? AND job=? AND op_key=? AND attempt=? AND name=?",
                (bucket, job, op_key, attempt, name),
            ).fetchone()
            if blob is None:
                return None
            raw = bytes(blob["data"])
            if len(raw) != blob["size_bytes"] or _sha256_bytes(raw) != blob["sha256"]:
                raise ReceiptInvalid("artifact_corrupt", "产物字节与账本摘要或大小不一致")
            return raw

    # ---------------------------------------------------------------- 起始记录（原子领取）

    def start(
        self,
        bucket: str,
        job: str,
        op_key: str,
        *,
        program: str,
        version: str,
        input_sha256: str,
        public_args: Mapping[str, Any] | None = None,
        input_refs=(),
        purpose: str = "",
        retry: bool = False,
    ) -> dict:
        """原子领取一次操作：首个调用 acquired=True；已有记录 acquired=False 原样回读。

        只有最新尝试已是 failed/cancelled 且显式 retry=True 才创建 attempt+1；
        completed 或仍 started 时 retry 也不会再次领取。同键指纹不同一律冲突。
        """
        _validate_key(bucket, job, op_key)
        _validate_program(program)
        _validate_version(version)
        _validate_input_digest(input_sha256)
        if type(retry) is not bool:
            raise ReceiptInvalid("invalid_retry", "retry 必须为布尔值")
        refs = _validate_input_refs(input_refs, self.max_input_refs, "invalid_input_refs")
        if not isinstance(purpose, str) or len(purpose) > 240 or _DISALLOWED_CONTROL.search(purpose):
            raise ReceiptInvalid("invalid_purpose", "purpose 须为至多 240 字的公开文本")
        public_text = None
        if public_args is not None:
            if not isinstance(public_args, Mapping):
                raise ReceiptInvalid("public_args_invalid", "public_args 必须是 JSON 对象")
            public_text, _ = _bounded_json(
                public_args, max_bytes=self.max_public_args_bytes, code="public_args",
                name="public_args", forbidden_code="public_args_forbidden",
            )
        refs_text = canonical_json(refs)
        fingerprint = receipt_fingerprint(program, version, input_sha256)
        now = _now_iso()
        with worklog.open_work(self.world_path, write=True) as conn:
            _ensure_schema(conn)
            latest = self._latest_row(conn, bucket, job, op_key)
            if latest is None:
                self._insert_attempt(
                    conn, bucket, job, op_key, 1, fingerprint, program, version, input_sha256,
                    public_text if public_text is not None else "{}", refs_text, purpose, now,
                )
                return self._receipt(conn, self._attempt_row(conn, bucket, job, op_key, 1), acquired=True)
            if latest["fingerprint"] != fingerprint:
                raise ReceiptConflict("fingerprint_mismatch", "同一操作键的输入摘要或程序版本已变化，拒绝命中旧回执")
            if retry and latest["state"] in ("failed", "cancelled"):
                next_attempt = int(latest["attempt"]) + 1
                self._insert_attempt(
                    conn, bucket, job, op_key, next_attempt, fingerprint, program, version,
                    input_sha256,
                    public_text if public_text is not None else latest["public_args"],
                    refs_text if refs else latest["input_refs"],
                    purpose or latest["purpose"], now,
                )
                row = self._attempt_row(conn, bucket, job, op_key, next_attempt)
                return self._receipt(conn, row, acquired=True)
            return self._receipt(conn, latest, acquired=False)

    # ---------------------------------------------------------------- 终态（同一事务）

    def finish(
        self,
        bucket: str,
        job: str,
        op_key: str,
        attempt: int,
        result: ProgramResult,
        *,
        artifacts: Mapping[str, bytes | bytearray] | None = None,
        public_args: Mapping[str, Any] | None = None,
    ) -> dict:
        """终结指定最新 started 尝试；状态由 result.status/ok 决定，输出/产物/终态同事务。

        completed/failed/cancelled 都是按 attempt 不可变的终态：完全相同的重放幂等返回原记录，
        其他任何内容抛 `terminal_immutable`；旧尝试抛 `stale_attempt`。任何校验失败都不落库。
        """
        _validate_key(bucket, job, op_key)
        _validate_attempt(attempt)
        if not isinstance(result, ProgramResult):
            raise ReceiptInvalid("result_required", "finish 只接受 ProgramResult")
        if (
            type(result.ok) is not bool or result.status not in _STATUSES
            or result.ok != (result.status == STATUS_SUCCEEDED)
        ):
            raise ReceiptInvalid("result_invalid", "ProgramResult 的 ok/status 不一致")
        state = (
            "completed" if result.ok
            else "cancelled" if result.status == STATUS_CANCELLED
            else "failed"
        )
        audit = self._sanitize_audit(result.audit_record())
        self._check_result_consistency(result, audit)
        envelope = result.tool_envelope()
        if public_args is not None:
            if not isinstance(public_args, Mapping):
                raise ReceiptInvalid("public_args_invalid", "public_args 必须是 JSON 对象")
            public_text, _ = _bounded_json(
                public_args, max_bytes=self.max_public_args_bytes, code="public_args",
                name="public_args", forbidden_code="public_args_forbidden",
            )
        else:
            public_text = None
        with worklog.open_work(self.world_path, write=True) as conn:
            _ensure_schema(conn)
            latest = self._latest_row(conn, bucket, job, op_key)
            if latest is None:
                raise ReceiptNotFound("receipt_not_found", "没有对应的起始回执；请先 start")
            self._check_binding(latest, audit, state)
            if attempt != int(latest["attempt"]):
                if attempt > int(latest["attempt"]):
                    raise ReceiptNotFound("receipt_not_found", "没有该尝试的回执")
                raise ReceiptConflict("stale_attempt", "旧尝试不能写入或覆盖最新尝试")
            # 先完成全部字节/摘要/边界校验，再判断终态是否可写；失败时事务内尚无任何修改。
            output_text, output_sha, output_bytes = self._sanitize_envelope(envelope, audit, state)
            blobs = self._check_artifact_blobs(audit["artifacts"], artifacts)
            if public_text is None:
                public_text = latest["public_args"]
            if latest["state"] in TERMINAL_STATES:
                if self._same_terminal(conn, latest, state, audit, output_text, blobs, public_text):
                    return self._receipt(conn, latest)
                raise ReceiptConflict("terminal_immutable", "该尝试已是终态，任何字段都不可覆盖")
            now = _now_iso()
            finished_at = audit["finished_at"] or now
            audit_text = canonical_json(audit)
            updated = conn.execute(
                f"""UPDATE {RECEIPT_TABLE} SET state=?, audit_json=?, output_json=?,
                    output_sha256=?, output_bytes=?, error_code=?, purpose=?, input_refs=?,
                    public_args=?, updated_at=?, finished_at=?
                    WHERE bucket=? AND job=? AND op_key=? AND attempt=? AND state='started'""",
                (
                    state, audit_text, output_text, output_sha, output_bytes,
                    audit["error_code"], audit["purpose"], canonical_json(audit["input_refs"]),
                    public_text, now, finished_at, bucket, job, op_key, attempt,
                ),
            )
            if updated.rowcount != 1:
                raise ReceiptConflict("stale_attempt", "尝试已被其他写入终结或不再是 started")
            self._replace_artifacts(conn, bucket, job, op_key, attempt, blobs)
            return self._receipt(conn, self._attempt_row(conn, bucket, job, op_key, attempt))

    # ---------------------------------------------------------------- 行/回执装配

    @staticmethod
    def _latest_row(conn, bucket: str, job: str, op_key: str):
        return conn.execute(
            f"SELECT {_COLUMNS} FROM {RECEIPT_TABLE} WHERE bucket=? AND job=? AND op_key=? "
            "ORDER BY attempt DESC LIMIT 1",
            (bucket, job, op_key),
        ).fetchone()

    @staticmethod
    def _attempt_row(conn, bucket: str, job: str, op_key: str, attempt: int):
        return conn.execute(
            f"SELECT {_COLUMNS} FROM {RECEIPT_TABLE} "
            "WHERE bucket=? AND job=? AND op_key=? AND attempt=?",
            (bucket, job, op_key, attempt),
        ).fetchone()

    @staticmethod
    def _insert_attempt(
        conn, bucket: str, job: str, op_key: str, attempt: int, fingerprint: str,
        program: str, version: str, input_sha256: str, public_args: str, input_refs: str,
        purpose: str, now: str,
    ) -> None:
        conn.execute(
            f"""INSERT INTO {RECEIPT_TABLE} (
                bucket, job, op_key, attempt, fingerprint, state, program, program_version,
                protocol_version, input_sha256, public_args, input_refs, purpose, audit_json,
                output_json, output_sha256, output_bytes, error_code, started_at, updated_at,
                finished_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,?,?,NULL)""",
            (
                bucket, job, op_key, attempt, fingerprint, ATTEMPT_STARTED, program, version,
                PROTOCOL_VERSION, input_sha256, public_args, input_refs, purpose, now, now,
            ),
        )

    def _receipt(self, conn, row, *, acquired: bool | None = None) -> dict:
        audit = json.loads(row["audit_json"]) if row["audit_json"] is not None else None
        output = json.loads(row["output_json"]) if row["output_json"] is not None else None
        artifact_rows = (
            conn.execute(
                f"SELECT name, media_type, sha256, size_bytes FROM {ARTIFACT_TABLE} "
                "WHERE bucket=? AND job=? AND op_key=? AND attempt=? ORDER BY position",
                (row["bucket"], row["job"], row["op_key"], row["attempt"]),
            ).fetchall()
            if worklog.exists(conn, ARTIFACT_TABLE) else []
        )
        artifact_meta = [
            {"name": item["name"], "media_type": item["media_type"],
             "sha256": item["sha256"], "size_bytes": item["size_bytes"]}
            for item in artifact_rows
        ]
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "bucket": row["bucket"], "job": row["job"], "op_key": row["op_key"],
            "attempt": row["attempt"], "fingerprint": row["fingerprint"], "state": row["state"],
            "program": row["program"], "program_version": row["program_version"],
            "protocol_version": row["protocol_version"], "input_sha256": row["input_sha256"],
            "input_bytes": audit["input_bytes"] if audit is not None else None,
            "public_args": json.loads(row["public_args"]),
            "input_refs": json.loads(row["input_refs"]), "purpose": row["purpose"],
            "call_id": audit["call_id"] if audit is not None else "",
            "started_at": row["started_at"], "updated_at": row["updated_at"],
            "finished_at": row["finished_at"], "error_code": row["error_code"],
            "output_sha256": row["output_sha256"], "output_bytes": row["output_bytes"],
            "audit": audit, "output": output, "artifacts": artifact_meta,
        }
        if acquired is not None:
            receipt["acquired"] = acquired
        return receipt

    @staticmethod
    def _replace_artifacts(conn, bucket: str, job: str, op_key: str, attempt: int, blobs) -> None:
        conn.execute(
            f"DELETE FROM {ARTIFACT_TABLE} WHERE bucket=? AND job=? AND op_key=? AND attempt=?",
            (bucket, job, op_key, attempt),
        )
        conn.executemany(
            f"""INSERT INTO {ARTIFACT_TABLE} (
                bucket, job, op_key, attempt, position, name, media_type, sha256, size_bytes, data
            ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [
                (bucket, job, op_key, attempt, position, name, media_type, sha256, size_bytes, raw)
                for position, name, media_type, sha256, size_bytes, raw in blobs
            ],
        )

    # ---------------------------------------------------------------- 白名单/摘要/大小校验

    def _check_binding(self, row, audit: dict, state: str) -> None:
        version = audit["version"]
        input_sha = audit["input_sha256"]
        mismatch = (
            audit["program"] != row["program"]
            or audit["protocol_version"] != row["protocol_version"]
        )
        if state == "completed":
            mismatch = mismatch or version != row["program_version"] or input_sha != row["input_sha256"]
        else:
            mismatch = mismatch or (
                version is not None and version != row["program_version"]
            ) or (
                input_sha is not None and input_sha != row["input_sha256"]
            )
        if mismatch:
            raise ReceiptConflict("fingerprint_mismatch", "终态结果的程序/版本/输入摘要与起始指纹不一致")

    @staticmethod
    def _check_result_consistency(result: ProgramResult, audit: dict) -> None:
        ok = (
            result.call_id == audit["call_id"] and result.program == audit["program"]
            and result.version == audit["version"] and result.status == audit["status"]
            and result.ok is audit["ok"] and result.purpose == audit["purpose"]
            and result.input_sha256 == audit["input_sha256"]
            and list(result.input_refs) == audit["input_refs"]
            and result.protocol_version == audit["protocol_version"]
        )
        expected_artifacts = [
            {"name": item.name, "media_type": item.media_type,
             "sha256": item.sha256, "size_bytes": item.size_bytes}
            for item in result.artifacts
        ]
        if not ok or expected_artifacts != audit["artifacts"]:
            raise ReceiptInvalid("result_invalid", "audit_record() 与 ProgramResult 字段不一致")

    def _sanitize_envelope(self, raw: Any, audit: dict, state: str):
        if not isinstance(raw, Mapping):
            raise ReceiptInvalid("envelope_invalid", "tool_envelope() 必须返回对象")
        identity_ok = (
            raw.get("call_id") == audit["call_id"] and raw.get("program") == audit["program"]
            and raw.get("version") == audit["version"] and raw.get("status") == audit["status"]
            and raw.get("ok") is audit["ok"]
        )
        if not identity_ok:
            raise ReceiptInvalid("envelope_mismatch", "tool_envelope() 的身份字段与审计不一致")
        if state == "completed":
            if audit["ok"] is not True or "output" not in raw or not isinstance(raw["output"], Mapping):
                raise ReceiptInvalid("output_invalid", "成功终态必须带 JSON 对象输出")
            output_text, _plain = _bounded_json(
                raw["output"], max_bytes=self.max_output_bytes, code="output", name="output"
            )
            raw_bytes = output_text.encode("utf-8")
            actual_sha = _sha256_bytes(raw_bytes)
            if audit["output_sha256"] != actual_sha:
                raise ReceiptInvalid("output_digest_mismatch", "输出摘要与 audit.output_sha256 不一致")
            if audit["output_bytes"] != len(raw_bytes):
                raise ReceiptInvalid("output_size_mismatch", "输出字节数与 audit.output_bytes 不一致")
            return output_text, actual_sha, len(raw_bytes)
        if audit["ok"] is not False or "output" in raw:
            raise ReceiptInvalid("envelope_mismatch", "非成功终态不得携带输出")
        if audit["output_sha256"] is not None or audit["output_bytes"] is not None:
            raise ReceiptInvalid("output_invalid", "非成功终态不得记录输出摘要")
        return None, None, None

    def _check_artifact_blobs(self, metas: list[dict], artifacts: Any):
        if artifacts is None:
            provided: Mapping = {}
        elif isinstance(artifacts, Mapping):
            provided = artifacts
        else:
            raise ReceiptInvalid("artifact_invalid", "artifacts 必须为 {产物名: bytes} 的内存映射")
        if any(not isinstance(key, str) for key in provided):
            raise ReceiptInvalid("artifact_invalid", "产物名必须为字符串")
        expected_names = {item["name"] for item in metas}
        if set(provided) != expected_names:
            raise ReceiptInvalid("artifact_set_mismatch", "传入的产物字节集合与审计列出的产物不一致")
        blobs = []
        total = 0
        for position, meta in enumerate(metas):
            value = provided[meta["name"]]
            if not isinstance(value, (bytes, bytearray)):
                raise ReceiptInvalid("artifact_not_bytes", "产物只能由调用方以 bytes/bytearray 传入，不接受路径")
            raw = bytes(value)
            if len(raw) != meta["size_bytes"]:
                raise ReceiptInvalid("artifact_size_mismatch", "产物字节数与审计记录的大小不一致")
            total += len(raw)
            if total > self.max_artifact_bytes:
                raise ReceiptInvalid("artifact_too_large", "产物总字节数超过账本上限")
            if _sha256_bytes(raw) != meta["sha256"]:
                raise ReceiptInvalid("artifact_digest_mismatch", "产物字节摘要与审计记录不一致")
            blobs.append((position, meta["name"], meta["media_type"], meta["sha256"], len(raw), raw))
        return blobs

    def _same_terminal(self, conn, row, state: str, audit: dict, output_text, blobs, public_text: str) -> bool:
        if row["state"] != state:
            return False
        if (
            row["audit_json"] != canonical_json(audit) or row["output_json"] != output_text
            or row["output_sha256"] != audit["output_sha256"] or row["output_bytes"] != audit["output_bytes"]
            or row["error_code"] != audit["error_code"] or row["public_args"] != public_text
            or row["purpose"] != audit["purpose"]
            or row["input_refs"] != canonical_json(audit["input_refs"])
        ):
            return False
        existing = conn.execute(
            f"SELECT position, name, media_type, sha256, size_bytes, data FROM {ARTIFACT_TABLE} "
            "WHERE bucket=? AND job=? AND op_key=? AND attempt=? ORDER BY position",
            (row["bucket"], row["job"], row["op_key"], row["attempt"]),
        ).fetchall()
        if len(existing) != len(blobs):
            return False
        for meta, blob in zip(existing, blobs):
            if (
                meta["position"] != blob[0] or meta["name"] != blob[1]
                or meta["media_type"] != blob[2] or meta["sha256"] != blob[3]
                or meta["size_bytes"] != blob[4] or bytes(meta["data"]) != blob[5]
            ):
                return False
        return True

    def _sanitize_artifact_metadata(self, raw_artifacts: Any) -> list[dict]:
        if not isinstance(raw_artifacts, (list, tuple)):
            raise ReceiptInvalid("audit_invalid", "artifacts 元数据必须为列表")
        if len(raw_artifacts) > self.max_artifacts:
            raise ReceiptInvalid("too_many_artifacts", "产物数量超过账本上限")
        result: list[dict] = []
        seen: set[str] = set()
        total = 0
        for item in raw_artifacts:
            if not isinstance(item, Mapping):
                raise ReceiptInvalid("artifact_invalid", "产物元数据必须为对象")
            name = _validate_artifact_name(item.get("name"))
            if name in seen:
                raise ReceiptInvalid("artifact_invalid", "产物名重复")
            seen.add(name)
            media_type = item.get("media_type")
            if (
                not isinstance(media_type, str) or not 1 <= len(media_type) <= 100
                or _DISALLOWED_CONTROL.search(media_type) or "\r" in media_type or "\n" in media_type
            ):
                raise ReceiptInvalid("artifact_invalid", "产物 media_type 非法")
            sha256 = item.get("sha256")
            if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
                raise ReceiptInvalid("artifact_invalid", "产物 sha256 非法")
            size_bytes = item.get("size_bytes")
            if type(size_bytes) is not int or not 0 <= size_bytes <= _INT64:
                raise ReceiptInvalid("artifact_invalid", "产物 size_bytes 非法")
            total += size_bytes
            if total > self.max_artifact_bytes:
                raise ReceiptInvalid("artifact_too_large", "产物总大小超过账本上限")
            # 仅保留白名单四字段：relative_path 等宿主路径/额外键在这里被丢弃。
            result.append({
                "name": name, "media_type": media_type,
                "sha256": sha256, "size_bytes": size_bytes,
            })
        return result

    def _sanitize_audit(self, raw: Any) -> dict:
        if not isinstance(raw, Mapping):
            raise ReceiptInvalid("audit_invalid", "audit_record() 必须返回对象")
        missing = _AUDIT_KEYS - set(raw)
        if missing:
            raise ReceiptInvalid("audit_invalid", "audit_record() 缺少白名单字段：" + ",".join(sorted(missing)))

        def text(name: str, low: int, high: int) -> str:
            value = raw[name]
            if (
                not isinstance(value, str) or not low <= len(value) <= high
                or _DISALLOWED_CONTROL.search(value)
            ):
                raise ReceiptInvalid("audit_invalid", f"审计字段 {name} 非法或超过长度上限")
            return value

        def nonneg(name: str) -> int:
            value = raw[name]
            if type(value) is not int or not 0 <= value <= _INT64:
                raise ReceiptInvalid("audit_invalid", f"审计字段 {name} 必须为非负整数")
            return value

        if raw["schema"] != AUDIT_SCHEMA:
            raise ReceiptInvalid("audit_invalid", "audit_record schema 不受支持")
        protocol_version = text("protocol_version", 1, 40)
        call_id = text("call_id", 0, 80)
        program = text("program", 1, 80)
        version = raw["version"]
        if version is not None and (
            not isinstance(version, str) or not 1 <= len(version) <= 40
            or _DISALLOWED_CONTROL.search(version)
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 version 非法")
        purpose = text("purpose", 0, 240)
        input_refs = _validate_input_refs(raw["input_refs"], self.max_input_refs, "audit_invalid")
        input_sha256 = raw["input_sha256"]
        if input_sha256 is not None and (
            not isinstance(input_sha256, str) or not _SHA256_RE.fullmatch(input_sha256)
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 input_sha256 非法")
        input_bytes = nonneg("input_bytes")
        raw_scope = raw["read_scope"]
        if (
            not isinstance(raw_scope, (list, tuple)) or len(raw_scope) > 100
            or any(not isinstance(item, str) or not 1 <= len(item) <= 80
                   or _DISALLOWED_CONTROL.search(item) for item in raw_scope)
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 read_scope 非法")
        read_scope = list(raw_scope)
        if not isinstance(raw["scope"], Mapping) or not isinstance(raw["limits"], Mapping):
            raise ReceiptInvalid("audit_invalid", "审计字段 scope/limits 必须为公开对象")
        _scope_text, scope = _bounded_json(
            raw["scope"], max_bytes=_MAX_SCOPE_BYTES, code="audit", name="scope"
        )
        _limits_text, limits = _bounded_json(
            raw["limits"], max_bytes=_MAX_LIMITS_BYTES, code="audit", name="limits"
        )
        status = raw["status"]
        if status not in _STATUSES:
            raise ReceiptInvalid("audit_invalid", "审计字段 status 不受支持")
        ok = raw["ok"]
        if type(ok) is not bool:
            raise ReceiptInvalid("audit_invalid", "审计字段 ok 必须为布尔值")
        error_code = raw["error_code"]
        if error_code is not None and (
            not isinstance(error_code, str) or len(error_code) > 80 or _DISALLOWED_CONTROL.search(error_code)
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 error_code 非法")
        message = text("message", 0, _MAX_MESSAGE_CHARS)
        exit_code = raw["exit_code"]
        if exit_code is not None and (
            type(exit_code) is not int or not -(2**31) <= exit_code <= _INT64
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 exit_code 非法")
        duration_ms = nonneg("duration_ms")
        started_at = text("started_at", 0, 40)
        finished_at = text("finished_at", 0, 40)
        stdout = raw["stdout"]
        stderr = raw["stderr"]
        for name, value in (("stdout", stdout), ("stderr", stderr)):
            if not isinstance(value, str):
                raise ReceiptInvalid("audit_invalid", f"审计字段 {name} 必须为文本")
            try:
                size = len(value.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise ReceiptInvalid("audit_invalid", f"审计字段 {name} 编码非法") from exc
            if size > self.max_stdio_bytes:
                raise ReceiptInvalid("audit_too_large", f"审计字段 {name} 超过 {self.max_stdio_bytes} 字节上限")
        stdout_bytes = nonneg("stdout_bytes")
        stderr_bytes = nonneg("stderr_bytes")
        for name in ("stdout_truncated", "stderr_truncated", "workspace_cleaned"):
            if type(raw[name]) is not bool:
                raise ReceiptInvalid("audit_invalid", f"审计字段 {name} 必须为布尔值")
        output_sha256 = raw["output_sha256"]
        if output_sha256 is not None and (
            not isinstance(output_sha256, str) or not _SHA256_RE.fullmatch(output_sha256)
        ):
            raise ReceiptInvalid("audit_invalid", "审计字段 output_sha256 非法")
        output_bytes = raw["output_bytes"]
        if output_bytes is not None and (type(output_bytes) is not int or not 0 <= output_bytes <= _INT64):
            raise ReceiptInvalid("audit_invalid", "审计字段 output_bytes 非法")
        artifacts = self._sanitize_artifact_metadata(raw["artifacts"])
        audit = {
            "schema": AUDIT_SCHEMA, "protocol_version": protocol_version, "call_id": call_id,
            "program": program, "version": version, "purpose": purpose, "input_refs": input_refs,
            "input_sha256": input_sha256, "input_bytes": input_bytes, "read_scope": read_scope,
            "scope": scope, "limits": limits, "status": status, "ok": ok,
            "error_code": error_code, "message": message, "exit_code": exit_code,
            "duration_ms": duration_ms, "started_at": started_at, "finished_at": finished_at,
            "stdout": stdout, "stderr": stderr, "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes, "stdout_truncated": raw["stdout_truncated"],
            "stderr_truncated": raw["stderr_truncated"], "output_sha256": output_sha256,
            "output_bytes": output_bytes, "artifacts": artifacts,
            "workspace_cleaned": raw["workspace_cleaned"],
        }
        if len(canonical_json(audit).encode("utf-8")) > self.max_audit_bytes:
            raise ReceiptInvalid("audit_too_large", "安全审计记录超过账本字节上限")
        return audit
