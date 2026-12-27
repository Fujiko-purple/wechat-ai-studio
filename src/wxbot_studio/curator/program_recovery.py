"""R5 · 治理断点中 run_program 的只读回执恢复（不重跑程序，不新增长期存储）。

恢复只消费既有工作库 ProgramReceiptStore 中、同 bucket 且服务端已绑定祖先链内的完成回执：
- owner 链由 runner 从服务端 Journal 的 recover=true 父链解析并验证 continued_by 领取关系；
- 本模块用当前批次重算 prepare_program_call 的 op_key/version/input/refs，再按祖先顺序只读查找；
- 核对完成态、身份、程序/协议/输入/引用绑定、输出摘要与大小、产物字节、稳定结果摘要；
- 任一项缺失/损坏/不符均抛 ProgramRecoveryRefused(Problem, 409)，不调用执行器、不继续模型。
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import re

from .manifest import Problem, VERSION
from .program_inputs import ProgramInputError, prepare_program_call
from .program_ledger import RECEIPT_SCHEMA, ReceiptError, receipt_fingerprint
from .programs import canonical_json, builtin_registry, validate_program_output
from ..ontology.draft_policy import digest

STABLE_PROGRAM_FIELDS = (
    "status", "ok", "program", "version", "op_key", "input_sha256",
    "output", "artifacts", "error_code", "message",
)
_ARTIFACT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_ANCESTORS = 32
_ACTIVE = ("queued", "running")


class ProgramRecoveryRefused(Problem):
    """安全拒绝：409，只暴露稳定错误码，不泄漏回执内容/原文/异常文本。"""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"程序回执恢复被拒绝（{code}）。", 409)


def _refuse(code: str, detail: str = ""):
    raise ProgramRecoveryRefused(code, detail)


def stable_program_digest(outcome) -> str:
    """Stable public result digest: runtime-only attempt/reused fields are excluded."""
    if not isinstance(outcome, Mapping):
        return digest(outcome)
    return digest({key: outcome.get(key) for key in STABLE_PROGRAM_FIELDS})


def point_has_program(point) -> bool:
    if not isinstance(point, Mapping):
        return False
    operations = point.get("operations")
    return isinstance(operations, list) and any(
        isinstance(op, Mapping) and op.get("tool") == "run_program" for op in operations
    )


def receipt_owners(log, bucket: str, job_id: str, spec) -> tuple[str, ...]:
    """Resolve receipt-owner ancestors from the server-bound recover=true chain only.

    Each link must be an actual recovery job whose parent is verified in the same bucket.
    For an already claimed link the parent's continued_by must name the child; only the
    current running job's still-unclaimed parent breakpoint may match by _resume digest.
    A non-recover parent's own parent (e.g. follow-up context) is never followed.
    """
    if not isinstance(spec, Mapping) or spec.get("recover") is not True:
        _refuse("ancestor_chain_invalid", "当前任务不是 recover=true 的恢复任务")
    child_id = job_id
    child_spec = spec
    owners: list[str] = []
    seen: set[str] = set()
    while True:
        if child_spec.get("recover") is not True:
            break
        parent_id = child_spec.get("parent")
        if (
            not isinstance(parent_id, str) or not 1 <= len(parent_id) <= 80
            or parent_id in seen or len(owners) >= _MAX_ANCESTORS
        ):
            _refuse("ancestor_chain_invalid", "祖先链无效、成环或过长")
        seen.add(parent_id)
        try:
            parent = log.get(bucket, parent_id)
        except Exception:
            _refuse("ancestor_chain_invalid", "父任务不可核实")
        if (
            not isinstance(parent, Mapping)
            or parent.get("id") != parent_id
            or parent.get("version") != VERSION
            or parent.get("status") in _ACTIVE
        ):
            _refuse("ancestor_chain_invalid", "父任务身份或版本不可核实")
        continued = parent.get("continued_by")
        parent_resume = parent.get("_resume")
        if continued == child_id:
            if parent_resume is not None:
                _refuse("ancestor_chain_invalid", "已领取的父断点不应保留 _resume")
        else:
            # Only the current job's not-yet-claimed parent breakpoint is allowed to be unclaimed.
            if child_id != job_id:
                _refuse("ancestor_chain_invalid", "祖先断点未指向恢复子任务")
            declared_digest = child_spec.get("point_digest")
            if (
                continued not in (None, "")
                or not isinstance(parent_resume, Mapping)
                or not isinstance(declared_digest, str)
            ):
                _refuse("ancestor_chain_invalid", "父断点领取关系不一致")
            try:
                matches = digest(parent_resume) == declared_digest
            except Exception:
                matches = False
            if not matches:
                _refuse("ancestor_chain_invalid", "父断点摘要与恢复任务不一致")
        owners.append(parent_id)
        child_id, child_spec = parent_id, parent
    return tuple(owners)


def _validate_operation(operation):
    if not isinstance(operation, Mapping) or operation.get("tool") != "run_program":
        _refuse("invalid_operation", "操作不是 run_program")
    args = operation.get("arguments")
    references = operation.get("references")
    op_key = operation.get("op_key")
    result_digest = operation.get("result_digest")
    recorded_digest = operation.get("digest")
    if (
        not isinstance(args, Mapping)
        or not isinstance(references, (list, tuple))
        or any(not isinstance(ref, str) for ref in references)
        or not isinstance(op_key, str)
        or not isinstance(result_digest, str)
        or not isinstance(recorded_digest, str)
    ):
        _refuse("invalid_operation", "操作记录缺少稳定摘要或引用")
    if recorded_digest != result_digest:
        _refuse("result_digest_mismatch", "操作记录的两个稳定摘要不一致")
    return args, list(references), op_key, result_digest


def _verify_artifacts(store, bucket, owner, op_key, attempt, receipt, audit, spec):
    expected = audit.get("artifacts")
    listed = receipt.get("artifacts")
    if not isinstance(expected, list) or not isinstance(listed, list):
        _refuse("artifact_mismatch", "产物列表格式不符")
    expected_names = [item.get("name") for item in expected if isinstance(item, Mapping)]
    listed_names = [item.get("name") for item in listed if isinstance(item, Mapping)]
    if any(name not in listed_names for name in expected_names):
        _refuse("artifact_missing", "审计列出的产物在回执中缺失")
    if listed != expected:
        _refuse("artifact_mismatch", "产物元数据与审计不一致")
    if len(listed) > spec.max_artifacts:
        _refuse("artifact_limit_exceeded", "产物数量超过程序上限")
    seen = set()
    total = 0
    restored = []
    for item in listed:
        if not isinstance(item, Mapping):
            _refuse("artifact_mismatch", "产物元数据格式不符")
        name, media, sha, size = (
            item.get("name"), item.get("media_type"), item.get("sha256"), item.get("size_bytes"),
        )
        if (
            not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name) or name in seen
            or not isinstance(media, str) or not 1 <= len(media) <= 100
            or not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha)
            or type(size) is not int or size < 0
        ):
            _refuse("artifact_mismatch", "产物元数据字段非法")
        seen.add(name)
        total += size
        if total > spec.max_artifact_bytes:
            _refuse("artifact_limit_exceeded", "产物总大小超过程序上限")
        try:
            raw = store.artifact_bytes(bucket, owner, op_key, name, attempt=attempt)
        except ReceiptError:
            _refuse("artifact_corrupt", "产物字节在读取校验时损坏")
        except Exception:
            _refuse("artifact_corrupt", "产物读取失败")
        if raw is None:
            _refuse("artifact_missing", "产物字节缺失")
        if len(raw) != size:
            _refuse("artifact_size_mismatch", "产物字节长度与元数据不符")
        if "sha256:" + hashlib.sha256(raw).hexdigest() != sha:
            _refuse("artifact_digest_mismatch", "产物字节摘要与元数据不符")
        restored.append(dict(item))
    return restored


def _restore_from_receipt(store, bucket, owner, prepared, operation, result_digest, receipt):
    def fail(code, detail=""):
        _refuse(code, detail)

    if not isinstance(receipt, Mapping):
        fail("receipt_invalid")
    if (
        receipt.get("schema") != RECEIPT_SCHEMA
        or receipt.get("bucket") != bucket
        or receipt.get("job") != owner
        or receipt.get("op_key") != prepared.op_key
        or receipt.get("program") != prepared.call.program
    ):
        fail("identity_mismatch")
    if receipt.get("state") != "completed":
        fail("receipt_not_completed")
    if (
        receipt.get("program_version") != prepared.call.version
        or receipt.get("protocol_version") != prepared.binding["protocol_version"]
    ):
        fail("version_mismatch")
    if (
        receipt.get("input_sha256") != prepared.binding["input_sha256"]
        or receipt.get("input_bytes") != prepared.binding["input_bytes"]
    ):
        fail("input_mismatch")
    if receipt.get("input_refs") != list(prepared.call.input_refs):
        fail("references_mismatch")
    if receipt.get("purpose") != prepared.call.purpose or receipt.get("public_args") != prepared.public_args:
        fail("identity_mismatch")
    if receipt.get("fingerprint") != receipt_fingerprint(
        prepared.call.program, prepared.call.version, prepared.binding["input_sha256"]
    ):
        fail("fingerprint_mismatch")
    if receipt.get("error_code") is not None:
        fail("receipt_invalid")
    attempt = receipt.get("attempt")
    if type(attempt) is not int or not 1 <= attempt < 2**63:
        fail("receipt_invalid")
    audit = receipt.get("audit")
    if (
        not isinstance(audit, Mapping)
        or audit.get("schema") != "w4.program_call.v1"
        or audit.get("status") != "succeeded"
        or audit.get("ok") is not True
    ):
        fail("receipt_invalid")
    if audit.get("program") != prepared.call.program:
        fail("identity_mismatch")
    if (
        audit.get("version") != prepared.call.version
        or audit.get("protocol_version") != prepared.binding["protocol_version"]
    ):
        fail("version_mismatch")
    if (
        audit.get("input_sha256") != prepared.binding["input_sha256"]
        or audit.get("input_bytes") != prepared.binding["input_bytes"]
    ):
        fail("input_mismatch")
    if audit.get("input_refs") != list(prepared.call.input_refs):
        fail("references_mismatch")
    if audit.get("purpose") != prepared.call.purpose:
        fail("identity_mismatch")
    output = receipt.get("output")
    if not isinstance(output, Mapping):
        fail("output_invalid")
    spec = builtin_registry().resolve(prepared.call.program, prepared.call.version)
    try:
        validate_program_output(spec, output)
    except Exception:
        fail("output_schema_mismatch")
    try:
        encoded = canonical_json(output).encode("utf-8")
    except Exception:
        fail("output_invalid")
    if len(encoded) != receipt.get("output_bytes") or len(encoded) > spec.max_output_bytes:
        fail("output_size_mismatch")
    actual_digest = "sha256:" + hashlib.sha256(encoded).hexdigest()
    if actual_digest != receipt.get("output_sha256"):
        fail("output_digest_mismatch")
    if (
        audit.get("output_sha256") != actual_digest
        or audit.get("output_bytes") != len(encoded)
    ):
        fail("receipt_invalid")

    artifacts = _verify_artifacts(store, bucket, owner, prepared.op_key, attempt, receipt, audit, spec)
    outcome = {
        "status": "completed", "ok": True, "program": prepared.call.program,
        "version": prepared.call.version, "op_key": prepared.op_key, "attempt": attempt,
        "input_sha256": prepared.binding["input_sha256"], "reused": True,
        "output": output, "artifacts": artifacts, "error_code": None, "message": "",
    }
    if stable_program_digest(outcome) != result_digest:
        fail("result_digest_mismatch")
    return outcome


def restore_program_result(store, bucket: str, ancestors, materials, operation, *, analysis_context=None) -> dict:
    """Recompute the operation from the current batch and read back a verified ancestor receipt."""
    if (
        not isinstance(ancestors, (list, tuple)) or len(ancestors) > _MAX_ANCESTORS
        or any(not isinstance(job, str) or not 1 <= len(job) <= 80 for job in ancestors)
        or len(set(ancestors)) != len(ancestors)
    ):
        _refuse("invalid_ancestors", "祖先 job 列表非法")
    args, references, op_key, result_digest = _validate_operation(operation)
    try:
        prepared = prepare_program_call(materials, args, analysis_context=analysis_context)
    except (ProgramInputError, TypeError, ValueError):
        _refuse("input_mismatch", "当前批次材料无法重算出原请求")
    if prepared.op_key != op_key:
        _refuse("input_mismatch", "当前批次重算 op_key 与断点记录不一致")
    if list(prepared.call.input_refs) != references:
        _refuse("references_mismatch", "引用与重算 input_refs 不一致")
    for owner in ancestors:
        try:
            receipt = store.get(bucket, owner, prepared.op_key)
        except Exception:
            _refuse("receipt_unreadable", "父任务回执不可读")
        if receipt is None:
            continue
        return _restore_from_receipt(store, bucket, owner, prepared, operation, result_digest, receipt)
    _refuse("receipt_missing", "服务端祖先任务中没有该操作回执")
