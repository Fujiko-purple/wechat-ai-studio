"""R5 · 任务可见材料到 ProgramCall 的纯输入转换器。

调用端把当前任务模式已授权的可见材料以 `ref -> {type, version?, content_sha256?, text}` 传入；
模型只能提交 `{program, version, purpose, refs, params}`。本模块只做白名单映射与验证：
不读数据库、不访问网络、不执行程序、不扩充可见集合，也不替调用方决定任何授权。

消息材料允许三个内置程序；其余四项必须使用本任务服务端 AnalysisContext 的准确引用。
版本必须显式给出并在传入的 registry 中精确存在（不回落到最新版）。参数按程序白名单合并默认、
规范类型与上限；材料正文只进入 ProgramCall.input，不进入 op_key / public_args / binding。
提供 `content_sha256` 时必须等于本次输入正文原文（UTF-8）的 `sha256_text` 摘要。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from typing import Any

from .program_ledger import input_digest
from .program_runtime import ProgramCall
from .programs import (
    PROTOCOL_VERSION,
    ProgramLookupError,
    ProgramRegistry,
    SchemaError,
    builtin_registry,
    canonical_json,
    sha256_text,
    validate_program_input,
)

MESSAGE_PROGRAMS = ("content.fingerprint", "duplicates.analyze", "longtext.align")
ANALYSIS_PROGRAMS = ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare")
ALLOWED_PROGRAMS = MESSAGE_PROGRAMS + ANALYSIS_PROGRAMS
BINDING_SCHEMA = "w4.program_input_binding.v1"
PUBLIC_ARGS_SCHEMA = "w4.program_input_public.v1"
OPERATION_DOMAIN = "w4.program_input.op.v1"
MATERIAL_FIELDS = frozenset({"type", "version", "content_sha256", "text"})
REQUEST_FIELDS = frozenset({"program", "version", "purpose", "refs", "params"})
REQUIRED_REQUEST_FIELDS = ("program", "version", "purpose", "refs")

_MAX_REF_CHARS = 80            # 同时是 content.fingerprint / duplicates.analyze 的 item.id 上限
_MAX_REFS = 50                 # ProgramCall.input_refs 的现有执行器上限（严于 items.maxItems）
_MAX_TYPE_CHARS = 40
_MAX_VERSION_CHARS = 40        # 同时是 content.fingerprint item.version 上限
_MAX_PURPOSE_CHARS = 240
_MAX_JSON_DEPTH = 16
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")

# defaults 键序即规范参数键序；allowed 元组描述 (kind, ...) 白名单与上限。
_POLICIES: dict[str, dict[str, Any]] = {
    "content.fingerprint": {
        "min_refs": 1, "max_refs": _MAX_REFS, "text_min": 0, "text_max": 20000,
        "allowed": {
            "normalization": ("enum", ("exact", "trim", "collapse_whitespace", "nfkc_collapse")),
        },
        "defaults": {"normalization": "exact"},
    },
    "duplicates.analyze": {
        "min_refs": 1, "max_refs": _MAX_REFS, "text_min": 1, "text_max": 6000,
        "allowed": {
            "similarity_threshold": ("number", 0.0, 1.0),
            "max_pairs": ("int", 1, 50),
        },
        "defaults": {"similarity_threshold": 0.82, "max_pairs": 20},
    },
    "longtext.align": {
        "min_refs": 2, "max_refs": 2, "text_min": 1, "text_max": 60000,
        "allowed": {
            "unit": ("enum", ("line", "paragraph")),
            "ignore_whitespace": ("bool",),
        },
        "defaults": {"unit": "line", "ignore_whitespace": True},
    },
}
for _analysis_program in ANALYSIS_PROGRAMS:
    _POLICIES[_analysis_program] = {"min_refs": 1, "max_refs": 1, "allowed": {}, "defaults": {}}
_POLICIES["retrieval.compare"].update(allowed={"k": ("int", 1, 12)}, defaults={"k": 5})


class ProgramInputError(ValueError):
    """输入转换/越界验证失败；`code` 为稳定机器可读原因。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class PreparedProgramCall:
    """一次已验证、可直接交给 ProgramExecutor / ProgramReceiptStore 的公开输入。"""

    call: ProgramCall
    op_key: str
    public_args: dict[str, Any]
    binding: dict[str, Any]


def _utf8_ok(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_ref(ref: Any) -> str:
    if (
        not isinstance(ref, str) or not 1 <= len(ref) <= _MAX_REF_CHARS
        or ref.strip() != ref or _CONTROL_RE.search(ref) or not _utf8_ok(ref)
    ):
        raise ProgramInputError("ref_invalid", "refs 只能是 1 至 80 字、无首尾/控制字符的可见引用")
    return ref


def _validate_purpose(value: Any) -> str:
    if not isinstance(value, str):
        raise ProgramInputError("purpose_invalid", "purpose 必须是公开短文本")
    purpose = value.strip()
    if (
        not 1 <= len(purpose) <= _MAX_PURPOSE_CHARS or _CONTROL_RE.search(purpose)
        or not _utf8_ok(purpose)
    ):
        raise ProgramInputError("purpose_invalid", "purpose 须为 1 至 240 字的单行公开文本")
    return purpose


def _resolve_spec(program: Any, version: Any, registry: Any):
    if not isinstance(program, str) or program not in ALLOWED_PROGRAMS:
        raise ProgramInputError("program_not_allowed", "程序不在本任务的内置白名单内")
    if registry is None:
        registry = builtin_registry()
    if not isinstance(registry, ProgramRegistry):
        raise TypeError("registry 必须是 ProgramRegistry")
    if not isinstance(version, str) or not version:
        raise ProgramInputError("program_version_invalid", "必须显式提供 registry 中已注册的三段程序版本")
    try:
        spec = registry.resolve(program, version)
    except ProgramLookupError as exc:
        code = "program_version_invalid" if exc.code == "program_version_invalid" else "program_version_not_found"
        raise ProgramInputError(code, str(exc)) from None
    if spec.name != program or spec.version != version:
        raise ProgramInputError("program_version_not_found", "程序版本未严格匹配")
    return spec


def _normalize_params(program: str, raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping) or any(not isinstance(key, str) for key in raw):
        raise ProgramInputError("params_invalid", "params 必须是键为字符串的 JSON 对象")
    policy = _POLICIES[program]
    allowed = policy["allowed"]
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise ProgramInputError("param_not_allowed", f"该程序不接受参数：{unknown[0]}")
    normalized: dict[str, Any] = {}
    for key, rule in allowed.items():
        value = raw[key] if key in raw else policy["defaults"][key]
        kind = rule[0]
        if kind == "enum":
            if not isinstance(value, str) or value not in rule[1]:
                raise ProgramInputError("param_invalid", f"参数 {key} 不在允许枚举中")
            normalized[key] = value
        elif kind == "bool":
            if type(value) is not bool:
                raise ProgramInputError("param_invalid", f"参数 {key} 必须为布尔值")
            normalized[key] = value
        elif kind == "int":
            _kind, low, high = rule
            if type(value) is not int or not low <= value <= high:
                raise ProgramInputError("param_invalid", f"参数 {key} 必须为 {low} 至 {high} 的整数")
            normalized[key] = value
        elif kind == "number":
            _kind, low, high = rule
            if type(value) not in (int, float):
                raise ProgramInputError("param_invalid", f"参数 {key} 必须为数值")
            try:
                number = float(value)
            except (OverflowError, ValueError):
                raise ProgramInputError("param_invalid", f"参数 {key} 必须为有限数值") from None
            if not math.isfinite(number) or not low <= number <= high:
                raise ProgramInputError("param_invalid", f"参数 {key} 必须位于 [{low}, {high}]")
            normalized[key] = number
        else:  # pragma: no cover - 策略表内部错误
            raise RuntimeError(f"未知参数规则：{kind}")
    return normalized


def _material_metadata(ref: str, raw: Any) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, Mapping):
        raise ProgramInputError("material_invalid", f"材料 {ref} 的描述必须为对象")
    extras = set(raw) - MATERIAL_FIELDS
    if extras:
        raise ProgramInputError("material_field_not_allowed", f"材料 {ref} 含未授权字段")
    if "type" not in raw or "text" not in raw:
        raise ProgramInputError("material_invalid", f"材料 {ref} 缺 type 或 text")
    kind = raw["type"]
    if (
        not isinstance(kind, str) or not 1 <= len(kind) <= _MAX_TYPE_CHARS
        or kind.strip() != kind or _CONTROL_RE.search(kind) or not _utf8_ok(kind)
    ):
        raise ProgramInputError("material_type_invalid", f"材料 {ref} 的 type 非法")
    version_raw = raw.get("version")
    version = None
    if version_raw is not None:
        if type(version_raw) is int and 0 <= version_raw < 2**63:
            version = str(version_raw)
        elif (
            isinstance(version_raw, str) and 1 <= len(version_raw) <= _MAX_VERSION_CHARS
            and version_raw.strip() == version_raw and not _CONTROL_RE.search(version_raw)
            and not any(char.isspace() for char in version_raw) and _utf8_ok(version_raw)
        ):
            version = version_raw
        else:
            raise ProgramInputError("material_version_invalid", f"材料 {ref} 的 version 非法")
    content_sha256 = raw.get("content_sha256")
    if content_sha256 is not None:
        if not isinstance(content_sha256, str) or not _SHA256_RE.fullmatch(content_sha256):
            raise ProgramInputError("material_content_sha_invalid", f"材料 {ref} 的 content_sha256 格式非法")
    text = raw["text"]
    if not isinstance(text, str) or "\x00" in text or not _utf8_ok(text):
        raise ProgramInputError("material_text_invalid", f"材料 {ref} 的 text 必须为无 NUL 的 UTF-8 文本")
    if version is None and content_sha256 is None:
        raise ProgramInputError("material_version_missing", f"材料 {ref} 必须给出 version 或 content_sha256")
    if content_sha256 is not None and sha256_text(text) != content_sha256:
        raise ProgramInputError("material_content_sha_mismatch", f"材料 {ref} 的 content_sha256 与本次输入正文不一致")
    metadata = {
        "ref": ref, "type": kind, "version": version, "content_sha256": content_sha256,
    }
    return metadata, text


def _build_input(program: str, resolved: list[tuple[dict[str, Any], str]], params: dict[str, Any]) -> dict[str, Any]:
    if program == "content.fingerprint":
        items = []
        for metadata, text in resolved:
            item: dict[str, Any] = {"id": metadata["ref"], "text": text}
            if metadata["version"] is not None:
                item["version"] = metadata["version"]
            items.append(item)
        return {"items": items, "normalization": params["normalization"]}
    if program == "duplicates.analyze":
        return {
            "items": [{"id": metadata["ref"], "text": text} for metadata, text in resolved],
            "similarity_threshold": params["similarity_threshold"],
            "max_pairs": params["max_pairs"],
        }
    if program == "longtext.align":
        return {
            "left": resolved[0][1], "right": resolved[1][1],
            "unit": params["unit"], "ignore_whitespace": params["ignore_whitespace"],
        }
    raise AssertionError("unreachable program")


def prepare_program_call(
    materials: Mapping[str, Mapping[str, Any]],
    request: Mapping[str, Any],
    *,
    registry: ProgramRegistry | None = None,
    analysis_context=None,
) -> PreparedProgramCall:
    """把已授权材料映射与模型请求转换为完整 ProgramCall 和回执安全绑定。

    materials 的键集合就是本次任务模式的可见集合；本函数只按 refs 取键，不读其他来源。
    任何越界引用、重复引用、额外请求/参数/材料字段、错误版本或超限输入都抛
    `ProgramInputError`，不返回部分结果，也不产生任何副作用。
    """
    if not isinstance(materials, Mapping):
        raise ProgramInputError("materials_invalid", "materials 必须是引用到材料描述的对象映射")
    if not isinstance(request, Mapping):
        raise ProgramInputError("request_invalid", "模型请求必须是对象")
    extra_keys = [key for key in request if key not in REQUEST_FIELDS]
    if extra_keys:
        raise ProgramInputError("request_field_not_allowed", "模型请求只允许 program/version/purpose/refs/params")
    missing_keys = [key for key in REQUIRED_REQUEST_FIELDS if key not in request]
    if missing_keys:
        raise ProgramInputError("request_field_missing", f"模型请求缺少字段：{missing_keys[0]}")

    if request["program"] in ANALYSIS_PROGRAMS:
        from .program_context import AnalysisContext
        if not isinstance(analysis_context, AnalysisContext):
            raise ProgramInputError("program_not_allowed", "该程序需要本任务服务端已核对的分析材料。")
    spec = _resolve_spec(request["program"], request["version"], registry)
    program = spec.name
    policy = _POLICIES[program]
    purpose = _validate_purpose(request["purpose"])

    refs_raw = request["refs"]
    if not isinstance(refs_raw, (list, tuple)):
        raise ProgramInputError("refs_invalid", "refs 必须是引用数组")
    refs = [_validate_ref(item) for item in refs_raw]
    if len(set(refs)) != len(refs):
        raise ProgramInputError("duplicate_refs", "refs 不得重复")
    if len(refs) < policy["min_refs"] or (
        policy["min_refs"] == policy["max_refs"] and len(refs) != policy["min_refs"]
    ):
        raise ProgramInputError("refs_count_invalid", "选择的任务材料数量不符合该程序要求")
    if len(refs) > policy["max_refs"]:
        raise ProgramInputError("too_many_refs", f"refs 超过该程序允许的 {policy['max_refs']} 项上限")
    not_visible = [ref for ref in refs if ref not in materials] if program in MESSAGE_PROGRAMS else []
    if not_visible:
        raise ProgramInputError("ref_not_visible", f"引用不在本次任务可见材料集合内：{not_visible[0]}")

    params = _normalize_params(program, request.get("params"))

    resolved: list[tuple[dict[str, Any], str]] = []
    analysis_public = None
    if program in ANALYSIS_PROGRAMS:
        program_input, bound_refs, analysis_public = analysis_context.resolve(program, refs, params)
    else:
        for ref in refs:
            metadata, text = _material_metadata(ref, materials[ref])
            if len(text) < policy["text_min"]:
                raise ProgramInputError("material_text_invalid", f"材料 {ref} 的正文为空或过短")
            if len(text) > policy["text_max"]:
                raise ProgramInputError("material_text_too_long", f"材料 {ref} 的正文超过 {policy['text_max']} 字符上限")
            resolved.append((metadata, text))
        program_input = _build_input(program, resolved, params)
        bound_refs = [metadata for metadata, _text in resolved]
    try:
        input_text = canonical_json(program_input)
        input_bytes = len(input_text.encode("utf-8"))
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProgramInputError("input_invalid", "程序输入无法编码为规范 JSON") from exc
    if input_bytes > spec.max_input_bytes:
        raise ProgramInputError("input_too_large", f"规范程序输入 {input_bytes} 字节超过上限 {spec.max_input_bytes}")
    try:
        validate_program_input(spec, program_input)
    except SchemaError as exc:
        raise ProgramInputError("input_invalid", f"程序输入不符合注册契约：{exc.path}: {exc.message}") from exc

    input_sha256 = input_digest(program_input)
    materials_sha256 = input_digest(bound_refs)
    operation_digest = input_digest({
        "domain": OPERATION_DOMAIN,
        "program": spec.name,
        "program_version": spec.version,
        "protocol_version": PROTOCOL_VERSION,
        "refs": bound_refs,
        "params": params,
        "input_sha256": input_sha256,
    })
    op_key = f"{spec.name}@{spec.version}:{operation_digest}"
    public_args = {
        "schema": PUBLIC_ARGS_SCHEMA,
        "program": spec.name,
        "program_version": spec.version,
        "params": dict(params),
        "input_sha256": input_sha256,
        "materials_sha256": materials_sha256,
        "ref_count": len(refs),
        "op_key": op_key,
    }
    binding = {
        "schema": BINDING_SCHEMA,
        "program": spec.name,
        "program_version": spec.version,
        "protocol_version": PROTOCOL_VERSION,
        "params": dict(params),
        "refs": bound_refs,
        "input_sha256": input_sha256,
        "input_bytes": input_bytes,
        "op_key": op_key,
    }
    if analysis_public is not None:
        public_args["analysis"] = dict(analysis_public)
        binding["analysis"] = dict(analysis_public)
    call = ProgramCall(
        program=spec.name, input=program_input, version=spec.version, purpose=purpose,
        input_refs=tuple(refs), timeout_seconds=None, scope=None,
    )
    return PreparedProgramCall(call=call, op_key=op_key, public_args=public_args, binding=binding)
