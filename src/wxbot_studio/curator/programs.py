"""W4 注册分析程序：显式契约、注册表与确定性的只读分析程序。

这些程序由受信任的仓库代码注册，只接收经输入 schema 与读取范围校验的内存快照，
不接触正式库、宿主文件、网络或凭据。它们是治理工作区的分析工具，不是任意脚本沙箱。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Mapping, Protocol, Sequence

PROTOCOL_VERSION = "w4.analysis.v1"
_NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class ProgramFailure(Exception):
    """受信任程序发现的输入内容或产物错误；由运行器转成失败审计。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


class SchemaError(ValueError):
    """JSON schema 子集校验失败。"""

    def __init__(self, path: str, message: str):
        self.path = path
        self.message = message
        super().__init__(f"{path}: {message}")


class ProgramLookupError(LookupError):
    """未找到程序或指定版本。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class ProgramContext(Protocol):
    """运行器注入的分析上下文：只有协作检查点与内存产物。"""

    def checkpoint(self, stage: str = "") -> None: ...

    def add_artifact(
        self, name: str, content: bytes | str, *, media_type: str = "application/json"
    ) -> None: ...


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_text(value: str) -> str:
    """治理检索常用的可复现规范化：NFKC、casefold、空白合并。"""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_type(value: Any, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, Mapping)
    if kind == "array":
        return type(value) is list
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return _is_number(value)
    if kind == "boolean":
        return type(value) is bool
    if kind == "null":
        return value is None
    return False


def _json_equal(left: Any, right: Any) -> bool:
    try:
        return canonical_json(left) == canonical_json(right)
    except (TypeError, ValueError):
        return False


def validate_schema(value: Any, schema: Mapping[str, Any], path: str = "$") -> None:
    """校验实现所需的 JSON schema 子集，不执行正则、不递归外部引用。"""
    if not isinstance(schema, Mapping):
        raise SchemaError(path, "schema 必须为对象")
    expected = schema.get("type")
    if expected is not None:
        kinds = list(expected) if isinstance(expected, (list, tuple)) else [expected]
        if not any(_is_type(value, kind) for kind in kinds):
            raise SchemaError(path, f"期望类型 {expected!r}")
    if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
        raise SchemaError(path, "取值不在枚举中")
    if isinstance(value, Mapping):
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                raise SchemaError(path, f"缺少字段 {key}")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, child in value.items():
            if not isinstance(key, str):
                raise SchemaError(path, "对象键必须为字符串")
            child_path = f"{path}.{key}"
            if key in properties:
                validate_schema(child, properties[key], child_path)
            elif extra is False:
                raise SchemaError(child_path, "不允许的字段")
            elif isinstance(extra, Mapping):
                validate_schema(child, extra, child_path)
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            raise SchemaError(path, "字段数量不足")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            raise SchemaError(path, "字段数量过多")
    if type(value) is list:
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise SchemaError(path, f"至少需要 {schema['minItems']} 项")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise SchemaError(path, f"至多允许 {schema['maxItems']} 项")
        if "items" in schema:
            for index, child in enumerate(value):
                validate_schema(child, schema["items"], f"{path}[{index}]")
        if schema.get("uniqueItems"):
            seen = set()
            for child in value:
                encoded = canonical_json(child)
                if encoded in seen:
                    raise SchemaError(path, "数组项不得重复")
                seen.add(encoded)
    if isinstance(value, str):
        if "\x00" in value:
            raise SchemaError(path, "字符串不得含 NUL")
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise SchemaError(path, f"长度至少 {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise SchemaError(path, f"长度至多 {schema['maxLength']}")
    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            raise SchemaError(path, f"不能小于 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise SchemaError(path, f"不能大于 {schema['maximum']}")


@dataclass(frozen=True)
class ProgramSpec:
    """一项注册程序的完整公开契约。"""

    name: str
    version: str
    title: str
    description: str
    handler: Callable[[Mapping[str, Any], ProgramContext], Any]
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    read_scope: frozenset[str]
    timeout_seconds: float = 8.0
    max_input_bytes: int = 256 * 1024
    max_output_bytes: int = 256 * 1024
    max_artifact_bytes: int = 256 * 1024
    max_artifacts: int = 4
    max_stdio_bytes: int = 8 * 1024

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_RE.fullmatch(self.name):
            raise ValueError("程序名只能使用小写字母、数字及 . _ -，且以字母开头")
        if not isinstance(self.version, str) or not _VERSION_RE.fullmatch(self.version):
            raise ValueError("程序版本必须为 主.次.修订 三段数字")
        if not isinstance(self.title, str) or not 1 <= len(self.title.strip()) <= 80:
            raise ValueError("程序标题须为 1 至 80 字")
        if not isinstance(self.description, str) or not 1 <= len(self.description.strip()) <= 500:
            raise ValueError("程序说明须为 1 至 500 字")
        if not callable(self.handler):
            raise ValueError("程序 handler 必须可调用")
        if not isinstance(self.input_schema, Mapping) or self.input_schema.get("type") != "object":
            raise ValueError("input_schema 必须是顶层 object")
        if not isinstance(self.output_schema, Mapping) or self.output_schema.get("type") != "object":
            raise ValueError("output_schema 必须是顶层 object")
        properties = self.input_schema.get("properties", {})
        scope = frozenset(self.read_scope) if not isinstance(self.read_scope, frozenset) else self.read_scope
        if not scope or any(not isinstance(key, str) or not key for key in scope):
            raise ValueError("read_scope 必须是非空字段名集合")
        if scope != frozenset(properties):
            raise ValueError("read_scope 必须与 input_schema 顶层属性逐一对应")
        if self.input_schema.get("additionalProperties", True) is not False:
            raise ValueError("input_schema 必须禁止额外字段")
        if isinstance(self.timeout_seconds, bool) or not _is_number(self.timeout_seconds) or not 0 < self.timeout_seconds <= 60:
            raise ValueError("timeout_seconds 必须在 (0, 60]")
        for field_name, maximum in (
            ("max_input_bytes", 4 * 1024 * 1024),
            ("max_output_bytes", 4 * 1024 * 1024),
            ("max_artifact_bytes", 4 * 1024 * 1024),
            ("max_artifacts", 32),
            ("max_stdio_bytes", 1024 * 1024),
        ):
            value = getattr(self, field_name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{field_name} 必须为 1 至 {maximum} 的整数")
        object.__setattr__(self, "read_scope", scope)

    def public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "read_scope": sorted(self.read_scope),
            "limits": {
                "timeout_seconds": self.timeout_seconds,
                "max_input_bytes": self.max_input_bytes,
                "max_output_bytes": self.max_output_bytes,
                "max_artifact_bytes": self.max_artifact_bytes,
                "max_artifacts": self.max_artifacts,
                "max_stdio_bytes": self.max_stdio_bytes,
            },
            "side_effects": "none",
            "cancel_semantics": "cooperative_checkpoint_and_worker_termination",
        }


class ProgramRegistry:
    """按名称与版本注册分析程序；禁止同名同版本覆盖。"""

    def __init__(self) -> None:
        self._specs: dict[tuple[str, str], ProgramSpec] = {}

    def register(self, spec: ProgramSpec) -> ProgramSpec:
        if not isinstance(spec, ProgramSpec):
            raise TypeError("只能注册 ProgramSpec")
        key = (spec.name, spec.version)
        if key in self._specs:
            raise ValueError(f"程序已注册：{spec.name}@{spec.version}")
        self._specs[key] = spec
        return spec

    def resolve(self, name: str, version: str | None = None) -> ProgramSpec:
        if not isinstance(name, str) or not name:
            raise ProgramLookupError("program_not_found", "缺少程序名")
        if version is not None:
            if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
                raise ProgramLookupError("program_version_invalid", "程序版本格式无效")
            key = (name, version)
            if key not in self._specs:
                raise ProgramLookupError("program_version_not_found", f"未注册 {name}@{version}")
            return self._specs[key]
        matches = [spec for (candidate, _), spec in self._specs.items() if candidate == name]
        if not matches:
            raise ProgramLookupError("program_not_found", f"未注册程序 {name}")
        return max(matches, key=lambda spec: tuple(int(part) for part in _VERSION_RE.fullmatch(spec.version).groups()))

    def list_specs(self) -> list[ProgramSpec]:
        return sorted(self._specs.values(), key=lambda spec: (spec.name, tuple(int(p) for p in _VERSION_RE.fullmatch(spec.version).groups())))

    def describe(self) -> list[dict[str, Any]]:
        return [spec.public_dict() for spec in self.list_specs()]

    def signature(self, names: Sequence[str] | None = None) -> str:
        """绑定到当前注册表选定名称的最新版本，用于断点恢复校验。"""
        if names is None:
            specs = self.list_specs()
        else:
            specs = [self.resolve(name) for name in sorted(set(names))]
        return sha256_text(canonical_json([[spec.name, spec.version] for spec in specs]))


def _input_object(properties: Mapping[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": dict(properties),
    }


def _request_schema(data: Any, ctx: ProgramContext) -> None:
    # 每个较长循环都显式留下协作检查点；运行器在超时或取消时另有进程终止。
    ctx.checkpoint("start")


def _norm_for_fingerprint(text: str, mode: str) -> str:
    if mode == "exact":
        return text
    if mode == "trim":
        return text.strip()
    if mode == "collapse_whitespace":
        return " ".join(text.split())
    if mode == "nfkc_collapse":
        return normalize_text(text)
    raise ProgramFailure("unsupported_normalization", "不支持的规范化方式")


def _content_fingerprint(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    mode = data.get("normalization", "exact")
    items_out: list[dict[str, Any]] = []
    groups: dict[str, list[str]] = defaultdict(list)
    seen_ids: set[str] = set()
    for index, item in enumerate(data["items"]):
        ctx.checkpoint(f"fingerprint:{index}")
        if item["id"] in seen_ids:
            raise ProgramFailure("duplicate_item_id", "items 中的 id 不得重复")
        seen_ids.add(item["id"])
        normalized = _norm_for_fingerprint(item["text"], mode)
        content_sha = sha256_text(normalized)
        result: dict[str, Any] = {
            "id": item["id"],
            "chars": len(item["text"]),
            "normalized_chars": len(normalized),
            "content_sha256": content_sha,
            "raw_sha256": sha256_text(item["text"]),
        }
        if "version" in item:
            result["version"] = item["version"]
        items_out.append(result)
        groups[content_sha].append(item["id"])
    duplicate_groups = [
        {"content_sha256": digest, "ids": sorted(ids)}
        for digest, ids in sorted(groups.items())
        if len(ids) > 1
    ]
    return {
        "normalization": mode,
        "items": items_out,
        "duplicate_groups": duplicate_groups,
        "summary": {
            "item_count": len(items_out),
            "duplicate_group_count": len(duplicate_groups),
            "unique_content_count": len(groups),
        },
    }


def _prov_key(record: Mapping[str, Any]) -> tuple[str, str]:
    target = record["target_id"]
    target_key = f"i:{target}" if type(target) is int else f"s:{target}"
    return target_key, record["source_uid"]


def _prov_canonical(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "target_id": record["target_id"],
        "source_uid": record["source_uid"],
        "stamp": record.get("stamp", ""),
        "version": record.get("version", 0),
        "role": record.get("role", "source"),
    }


def _prov_differing_fields(records: Sequence[Mapping[str, Any]]) -> list[str]:
    changed: list[str] = []
    for field_name in ("stamp", "version", "role"):
        values = {canonical_json(record[field_name]) for record in records}
        if len(values) > 1:
            changed.append(field_name)
    return changed


def _provenance_reconcile(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    expected = [_prov_canonical(record) for record in data["expected"]]
    observed = [_prov_canonical(record) for record in data["observed"]]
    exp_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    obs_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in expected:
        exp_groups[_prov_key(record)].append(record)
    for index, record in enumerate(observed):
        ctx.checkpoint(f"provenance:{index}")
        obs_groups[_prov_key(record)].append(record)
    all_keys = sorted(set(exp_groups) | set(obs_groups))
    missing: list[dict[str, Any]] = []
    extra: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    duplicate_expected: list[dict[str, Any]] = []
    duplicate_observed: list[dict[str, Any]] = []
    for key in all_keys:
        exp, obs = exp_groups.get(key, []), obs_groups.get(key, [])
        if len(exp) > 1:
            duplicate_expected.append({
                "target_id": exp[0]["target_id"], "source_uid": exp[0]["source_uid"],
                "records": exp, "fields_differing": _prov_differing_fields(exp),
            })
        if len(obs) > 1:
            duplicate_observed.append({
                "target_id": obs[0]["target_id"], "source_uid": obs[0]["source_uid"],
                "records": obs, "fields_differing": _prov_differing_fields(obs),
            })
        if exp and not obs:
            missing.extend(exp)
        elif obs and not exp:
            extra.extend(obs)
        elif len(exp) == 1 and len(obs) == 1:
            differences = {}
            for field_name in ("stamp", "version", "role"):
                if exp[0][field_name] != obs[0][field_name]:
                    differences[field_name] = {"expected": exp[0][field_name], "observed": obs[0][field_name]}
            if differences:
                changed.append({
                    "target_id": exp[0]["target_id"], "source_uid": exp[0]["source_uid"],
                    "differences": differences,
                })
        else:
            exp_set = sorted(canonical_json(record) for record in exp)
            obs_set = sorted(canonical_json(record) for record in obs)
            if exp_set != obs_set:
                changed.append({
                    "target_id": (exp or obs)[0]["target_id"], "source_uid": (exp or obs)[0]["source_uid"],
                    "differences": {"records": {"expected": exp, "observed": obs}},
                })
    shared: dict[str, set[str]] = defaultdict(set)
    for record in observed:
        target = record["target_id"]
        label = f"i:{target}" if type(target) is int else f"s:{target}"
        shared[record["source_uid"]].add(label)
    shared_sources = [
        {"source_uid": source_uid, "target_keys": sorted(targets)}
        for source_uid, targets in sorted(shared.items())
        if len(targets) > 1
    ]
    return {
        "missing": missing,
        "extra": extra,
        "changed": changed,
        "duplicate_expected": duplicate_expected,
        "duplicate_observed": duplicate_observed,
        "shared_sources": shared_sources,
        "summary": {
            "expected_count": len(expected), "observed_count": len(observed),
            "missing_count": len(missing), "extra_count": len(extra),
            "changed_count": len(changed),
            "duplicate_expected_groups": len(duplicate_expected),
            "duplicate_observed_groups": len(duplicate_observed),
            "shared_source_count": len(shared_sources),
        },
    }


def _duplicates_analyze(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    threshold = float(data.get("similarity_threshold", 0.82))
    max_pairs = int(data.get("max_pairs", 20))
    items = data["items"]
    seen: set[str] = set()
    normalized: list[tuple[str, str, frozenset[str]]] = []
    exact_groups: dict[str, list[str]] = defaultdict(list)
    by_source: dict[str, set[str]] = defaultdict(set)
    for index, item in enumerate(items):
        ctx.checkpoint(f"duplicates:{index}")
        if item["id"] in seen:
            raise ProgramFailure("duplicate_item_id", "items 中的 id 不得重复")
        seen.add(item["id"])
        text = normalize_text(item["text"])
        sources = frozenset(item.get("source_uids", []))
        normalized.append((item["id"], text, sources))
        exact_groups[sha256_text(text)].append(item["id"])
        for source_uid in sources:
            by_source[source_uid].add(item["id"])
    groups = [
        {"content_sha256": digest, "ids": sorted(ids)}
        for digest, ids in sorted(exact_groups.items()) if len(ids) > 1
    ]
    candidates: list[dict[str, Any]] = []
    for left_index in range(len(normalized)):
        left_id, left_text, left_sources = normalized[left_index]
        for right_index in range(left_index + 1, len(normalized)):
            right_id, right_text, right_sources = normalized[right_index]
            shared = sorted(left_sources & right_sources)
            if left_text == right_text:
                continue
            matcher = SequenceMatcher(None, left_text, right_text, autojunk=False)
            if not shared and matcher.quick_ratio() + 1e-12 < threshold:
                continue
            ratio = matcher.ratio()
            if not shared and ratio + 1e-12 < threshold:
                continue
            relation = (
                "same_source_and_near_text" if shared and ratio + 1e-12 >= threshold
                else "same_source" if shared else "near_text"
            )
            candidates.append({
                "left_id": left_id, "right_id": right_id,
                "similarity": round(ratio, 6), "same_sources": shared, "relation": relation,
            })
        ctx.checkpoint(f"duplicates-pairs:{left_index}")
    candidates.sort(key=lambda row: (-row["similarity"], row["left_id"], row["right_id"]))
    truncated = len(candidates) > max_pairs
    returned = candidates[:max_pairs]
    shared_source_groups = [
        {"source_uid": source_uid, "ids": sorted(ids)}
        for source_uid, ids in sorted(by_source.items()) if len(ids) > 1
    ]
    return {
        "threshold": threshold,
        "exact_groups": groups,
        "near_pairs": returned,
        "shared_source_groups": shared_source_groups,
        "truncated": truncated,
        "summary": {
            "item_count": len(items), "exact_group_count": len(groups),
            "candidate_pair_count": len(candidates), "returned_pair_count": len(returned),
            "shared_source_group_count": len(shared_source_groups),
        },
    }


def _rule_terms(rule: Mapping[str, Any], key: str) -> list[str]:
    return [normalize_text(term) for term in rule.get(key, [])]


def _rule_match(rule: Mapping[str, Any], text: str) -> bool:
    all_terms, any_terms, none_terms = _rule_terms(rule, "all"), _rule_terms(rule, "any"), _rule_terms(rule, "none")
    if any(term not in text for term in all_terms):
        return False
    if any_terms and not any(term in text for term in any_terms):
        return False
    if any(term in text for term in none_terms):
        return False
    return True


def _rules_trial(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    rules = data["rules"]
    samples = data["samples"]
    rule_names: set[str] = set()
    sample_ids: set[str] = set()
    for rule in rules:
        if rule["name"] in rule_names:
            raise ProgramFailure("duplicate_rule_name", "rules.name 不得重复")
        rule_names.add(rule["name"])
    normalized_samples = []
    for index, sample in enumerate(samples):
        ctx.checkpoint(f"rules:{index}")
        if sample["id"] in sample_ids:
            raise ProgramFailure("duplicate_sample_id", "samples.id 不得重复")
        sample_ids.add(sample["id"])
        normalized_samples.append((sample["id"], normalize_text(sample["text"]), sample["expected"]))
    rule_results: list[dict[str, Any]] = []
    for rule in rules:
        tp = fp = tn = fn = 0
        mismatches: list[dict[str, Any]] = []
        for sample_id, text, expected in normalized_samples:
            matched = _rule_match(rule, text)
            if expected and matched:
                tp += 1
            elif expected and not matched:
                fn += 1
            elif not expected and matched:
                fp += 1
            else:
                tn += 1
            if matched != expected:
                mismatches.append({"id": sample_id, "expected": expected, "matched": matched})
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        f1 = (2 * precision * recall / (precision + recall)) if precision is not None and recall is not None and precision + recall else None
        total = len(normalized_samples)
        rule_results.append({
            "name": rule["name"],
            "counts": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
            "metrics": {
                "precision": None if precision is None else round(precision, 6),
                "recall": None if recall is None else round(recall, 6),
                "f1": None if f1 is None else round(f1, 6),
                "accuracy": round((tp + tn) / total, 6) if total else None,
            },
            "mismatches": mismatches,
        })
    return {
        "rules": rule_results,
        "summary": {
            "rule_count": len(rule_results), "sample_count": len(normalized_samples),
            "total_mismatches": sum(len(rule["mismatches"]) for rule in rule_results),
        },
    }


def _longtext_units(text: str, unit: str) -> list[tuple[int, int, str]]:
    if unit == "line":
        spans: list[tuple[int, int, str]] = []
        cursor = 0
        for part in text.splitlines(keepends=True):
            spans.append((cursor, cursor + len(part), part))
            cursor += len(part)
        if cursor < len(text):
            spans.append((cursor, len(text), text[cursor:]))
        return spans
    spans = []
    cursor = 0
    for match in re.finditer(r"\n[ \t]*\r?\n+", text):
        if match.start() > cursor:
            spans.append((cursor, match.start(), text[cursor:match.start()]))
        cursor = match.end()
    if cursor < len(text):
        spans.append((cursor, len(text), text[cursor:]))
    return spans


def _align_key(part: str, unit: str, ignore_whitespace: bool) -> str:
    if not ignore_whitespace:
        return part
    if unit == "line":
        return part.strip()
    return " ".join(part.split())


def _longtext_align(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    left, right = data["left"], data["right"]
    unit = data.get("unit", "line")
    ignore_whitespace = data.get("ignore_whitespace", True)
    left_units = _longtext_units(left, unit)
    right_units = _longtext_units(right, unit)
    left_keys = [_align_key(part, unit, ignore_whitespace) for _, _, part in left_units]
    right_keys = [_align_key(part, unit, ignore_whitespace) for _, _, part in right_units]
    matcher = SequenceMatcher(None, left_keys, right_keys, autojunk=False)
    operations: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        ctx.checkpoint(f"align:{len(operations)}")
        left_chars = [left_units[i1][0], left_units[i2 - 1][1]] if i2 > i1 else None
        right_chars = [right_units[j1][0], right_units[j2 - 1][1]] if j2 > j1 else None
        operations.append({
            "op": tag, "left_units": [i1, i2], "right_units": [j1, j2],
            "left_chars": left_chars, "right_chars": right_chars,
        })
    matched_units = sum(block.size for block in matcher.get_matching_blocks() if block.size)
    return {
        "unit": unit, "ignore_whitespace": ignore_whitespace,
        "left_units": len(left_units), "right_units": len(right_units),
        "matched_units": matched_units,
        "ratio": round(matcher.ratio(), 6),
        "operations": operations,
        "summary": {
            "operation_count": len(operations),
            "gap_count": sum(op["op"] != "equal" for op in operations),
        },
    }


def _id_value(value: Any) -> tuple[str, Any] | None:
    if type(value) is int and 0 < value < 2**63:
        return "i", value
    if isinstance(value, str) and 1 <= len(value) <= 80 and "\x00" not in value:
        return "s", value
    return None


def _id_display(key: tuple[str, Any]) -> Any:
    return key[1]


def _valid_fields(value: Any) -> bool:
    if not isinstance(value, Mapping) or len(value) > 40:
        return False
    for key, field_value in value.items():
        if not isinstance(key, str) or not 1 <= len(key) <= 80:
            return False
        if key.startswith("__"):
            return False
        if isinstance(field_value, str):
            if len(field_value) > 4000 or "\x00" in field_value:
                return False
        elif type(field_value) in (bool, int, type(None)):
            pass
        elif type(field_value) is float and math.isfinite(field_value):
            pass
        elif type(field_value) is list and len(field_value) <= 20:
            if any(not isinstance(part, (str, int, float, bool, type(None))) for part in field_value):
                return False
            if any(type(part) is float and not math.isfinite(part) for part in field_value):
                return False
        else:
            return False
    return True


def _relation_cycle(relations: Mapping[tuple[str, Any], Mapping[str, Any]], acyclic_kinds: set[str]) -> bool:
    adjacency: dict[tuple[str, Any], list[tuple[str, Any]]] = defaultdict(list)
    nodes: set[tuple[str, Any]] = set()
    for rel in relations.values():
        if not rel["active"] or rel["kind"] not in acyclic_kinds:
            continue
        adjacency[rel["from"]].append(rel["to"])
        nodes.update((rel["from"], rel["to"]))
    visiting: set[tuple[str, Any]] = set()
    visited: set[tuple[str, Any]] = set()

    def visit(node: tuple[str, Any]) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for target in adjacency.get(node, []):
            if visit(target):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(visit(node) for node in list(nodes))


def _changeset_verify(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    acyclic_kinds = set(data.get("acyclic_kinds", ["parent", "dependency"]))
    # 初始快照损坏属于输入错误，不能伪装成“变更集有冲突”。
    objects: dict[tuple[str, Any], dict[str, Any]] = {}
    for obj in data.get("objects", []):
        key = _id_value(obj["id"])
        if key is None or key in objects:
            raise ProgramFailure("invalid_snapshot", "初始 objects 含无效或重复的 id")
        objects[key] = {"id": obj["id"], "type": obj["type"], "version": obj["version"], "status": obj.get("status", "active")}
    relations: dict[tuple[str, Any], dict[str, Any]] = {}
    for rel in data.get("relations", []):
        key = _id_value(rel["id"])
        source_key, target_key = _id_value(rel["from"]), _id_value(rel["to"])
        if key is None or key in relations or source_key not in objects or target_key not in objects:
            raise ProgramFailure("invalid_snapshot", "初始 relations 含无效、重复或悬空的 id")
        if source_key == target_key:
            raise ProgramFailure("invalid_snapshot", "初始 relations 不得含自环")
        relations[key] = {
            "id": rel["id"], "from": source_key, "to": target_key,
            "kind": rel["kind"], "version": rel.get("version", 0), "active": rel.get("active", True),
        }
    errors: list[dict[str, Any]] = []
    preview = {
        "created_objects": [], "updated_objects": [], "archived_objects": [],
        "created_relations": [], "retargeted_relations": [], "removed_relations": [],
    }
    seen_ops: set[str] = set()
    applied = 0

    def error(index: int, op_id: str, code: str, message: str) -> None:
        errors.append({"op_index": index, "op_id": op_id, "code": code, "message": message})

    def lookup_object(index: int, op_id: str, raw: Any, *, active_required: bool = True) -> tuple[tuple[str, Any], dict[str, Any]] | None:
        key = _id_value(raw)
        if key is None or key not in objects:
            error(index, op_id, "object_not_found", "目标对象不存在")
            return None
        obj = objects[key]
        if active_required and obj["status"] != "active":
            error(index, op_id, "object_inactive", "目标对象已归档")
            return None
        return key, obj

    def version_ok(index: int, op_id: str, current: int, expected: Any) -> bool:
        if type(expected) is not int or expected < 0:
            error(index, op_id, "invalid_expected_version", "expected_version 必须为非负整数")
            return False
        if expected != current:
            error(index, op_id, "version_conflict", f"版本冲突：期望 {expected}，当前 {current}")
            return False
        return True

    def active_relation_refs(key: tuple[str, Any]) -> list[Any]:
        return [
            rel["id"] for rel in relations.values()
            if rel["active"] and (rel["from"] == key or rel["to"] == key)
        ]

    for index, op in enumerate(data.get("operations", [])):
        ctx.checkpoint(f"changeset:{index}")
        op_name = op.get("op")
        op_id = op.get("op_id")
        if not isinstance(op_id, str) or not 1 <= len(op_id) <= 80:
            error(index, str(op_id), "invalid_op_id", "op_id 必须为 1 至 80 字字符串")
            continue
        if op_id in seen_ops:
            error(index, op_id, "duplicate_op_id", "同一变更集中 op_id 不得重复")
            continue
        seen_ops.add(op_id)
        before_state = (len(errors),)
        if op_name == "create_object":
            allowed_keys = {"op", "op_id", "new_id", "object_type", "fields"}
            if set(op) - allowed_keys or not {"op", "op_id", "new_id", "object_type"} <= set(op):
                error(index, op_id, "invalid_operation", "create_object 字段不符合契约")
                continue
            new_key = _id_value(op["new_id"])
            fields = op.get("fields", {})
            if new_key is None:
                error(index, op_id, "invalid_object_id", "new_id 无效")
            elif new_key in objects:
                error(index, op_id, "object_exists", "对象编号已存在")
            elif not isinstance(op["object_type"], str) or not 1 <= len(op["object_type"]) <= 80:
                error(index, op_id, "invalid_object_type", "object_type 须为 1 至 80 字")
            elif not _valid_fields(fields):
                error(index, op_id, "invalid_fields", "fields 必须是受支持的有界标量映射")
            else:
                objects[new_key] = {"id": op["new_id"], "type": op["object_type"], "version": 1, "status": "active"}
                preview["created_objects"].append(op["new_id"])
        elif op_name == "update_object":
            if set(op) != {"op", "op_id", "target", "expected_version", "fields"}:
                error(index, op_id, "invalid_operation", "update_object 字段不符合契约")
                continue
            found = lookup_object(index, op_id, op["target"])
            if found is None:
                continue
            key, obj = found
            if not version_ok(index, op_id, obj["version"], op["expected_version"]):
                continue
            if not _valid_fields(op["fields"]) or not op["fields"]:
                error(index, op_id, "invalid_fields", "fields 必须为非空受支持映射")
                continue
            obj["version"] += 1
            preview["updated_objects"].append(op["target"])
        elif op_name == "archive_object":
            if set(op) != {"op", "op_id", "target", "expected_version"}:
                error(index, op_id, "invalid_operation", "archive_object 字段不符合契约")
                continue
            found = lookup_object(index, op_id, op["target"])
            if found is None:
                continue
            key, obj = found
            if not version_ok(index, op_id, obj["version"], op["expected_version"]):
                continue
            refs = active_relation_refs(key)
            if refs:
                error(index, op_id, "object_referenced", "对象仍被有效关系引用，需先显式移除或改向")
                continue
            obj["status"] = "archived"
            obj["version"] += 1
            preview["archived_objects"].append(op["target"])
        elif op_name == "create_relation":
            if set(op) != {"op", "op_id", "relation_id", "from", "to", "kind"}:
                error(index, op_id, "invalid_operation", "create_relation 字段不符合契约")
                continue
            rel_key = _id_value(op["relation_id"])
            from_key, to_key = _id_value(op["from"]), _id_value(op["to"])
            if rel_key is None:
                error(index, op_id, "invalid_relation_id", "relation_id 无效")
                continue
            if rel_key in relations:
                error(index, op_id, "relation_exists", "关系编号已存在")
                continue
            if from_key not in objects or to_key not in objects:
                error(index, op_id, "object_not_found", "关系端点不存在")
                continue
            if objects[from_key]["status"] != "active" or objects[to_key]["status"] != "active":
                error(index, op_id, "object_inactive", "关系端点已归档")
                continue
            if from_key == to_key:
                error(index, op_id, "self_reference", "关系不得指向自身")
                continue
            if not isinstance(op["kind"], str) or not 1 <= len(op["kind"]) <= 40:
                error(index, op_id, "invalid_relation_kind", "关系类型须为 1 至 40 字")
                continue
            duplicate = any(
                rel["active"] and rel["from"] == from_key and rel["to"] == to_key and rel["kind"] == op["kind"]
                for rel in relations.values()
            )
            if duplicate:
                error(index, op_id, "duplicate_relation", "已存在相同起点、终点和类型的关系")
                continue
            candidate_relation = {
                "id": op["relation_id"], "from": from_key, "to": to_key,
                "kind": op["kind"], "version": 1, "active": True,
            }
            relations[rel_key] = candidate_relation
            if _relation_cycle(relations, acyclic_kinds):
                del relations[rel_key]
                error(index, op_id, "cycle_detected", "新关系会让受约束关系形成环")
                continue
            preview["created_relations"].append(op["relation_id"])
        elif op_name == "retarget_relation":
            if set(op) != {"op", "op_id", "target", "expected_version", "new_to"}:
                error(index, op_id, "invalid_operation", "retarget_relation 字段不符合契约")
                continue
            rel_key = _id_value(op["target"])
            if rel_key is None or rel_key not in relations:
                error(index, op_id, "relation_not_found", "目标关系不存在")
                continue
            rel = relations[rel_key]
            if not rel["active"]:
                error(index, op_id, "relation_inactive", "目标关系已移除")
                continue
            if not version_ok(index, op_id, rel["version"], op["expected_version"]):
                continue
            found = lookup_object(index, op_id, op["new_to"])
            if found is None:
                continue
            new_to_key, _ = found
            if new_to_key == rel["from"]:
                error(index, op_id, "self_reference", "关系不得指向自身")
                continue
            duplicate = any(
                other_key != rel_key and other["active"] and other["from"] == rel["from"]
                and other["to"] == new_to_key and other["kind"] == rel["kind"]
                for other_key, other in relations.items()
            )
            if duplicate:
                error(index, op_id, "duplicate_relation", "改向后会产生重复关系")
                continue
            old_to = rel["to"]
            rel["to"] = new_to_key
            if _relation_cycle(relations, acyclic_kinds):
                rel["to"] = old_to
                error(index, op_id, "cycle_detected", "关系改向会形成环")
                continue
            rel["version"] += 1
            preview["retargeted_relations"].append(op["target"])
        elif op_name == "remove_relation":
            if set(op) != {"op", "op_id", "target", "expected_version"}:
                error(index, op_id, "invalid_operation", "remove_relation 字段不符合契约")
                continue
            rel_key = _id_value(op["target"])
            if rel_key is None or rel_key not in relations:
                error(index, op_id, "relation_not_found", "目标关系不存在")
                continue
            rel = relations[rel_key]
            if not rel["active"]:
                error(index, op_id, "relation_inactive", "目标关系已移除")
                continue
            if not version_ok(index, op_id, rel["version"], op["expected_version"]):
                continue
            rel["active"] = False
            rel["version"] += 1
            preview["removed_relations"].append(op["target"])
        else:
            error(index, op_id, "unsupported_operation", "不支持的变更操作")
        if len(errors) == before_state[0]:
            applied += 1

    ordered_objects = [
        {"id": obj["id"], "type": obj["type"], "version": obj["version"], "status": obj["status"]}
        for _, obj in sorted(objects.items(), key=lambda pair: canonical_json(pair[1]["id"]))
    ]
    ordered_relations = [
        {"id": rel["id"], "from": rel["from"][1], "to": rel["to"][1], "kind": rel["kind"],
         "version": rel["version"], "active": rel["active"]}
        for _, rel in sorted(relations.items(), key=lambda pair: canonical_json(pair[1]["id"]))
    ]
    return {
        "ok": not errors,
        "errors": errors,
        "preview": preview,
        "summary": {
            "operation_count": len(data.get("operations", [])),
            "applied_operations": applied,
            "error_count": len(errors),
        },
        "state_digest": sha256_text(canonical_json({
            "objects": [{**row, "id_key": canonical_json(row["id"])} for row in ordered_objects],
            "relations": [{**row, "from_key": canonical_json(row["from"]), "to_key": canonical_json(row["to"])} for row in ordered_relations],
        })),
    }


def _ranked_unique(ranked: Sequence[str]) -> tuple[list[str], list[dict[str, Any]]]:
    seen: set[str] = set()
    result: list[str] = []
    duplicates: list[dict[str, Any]] = []
    for position, doc_id in enumerate(ranked, 1):
        if doc_id in seen:
            duplicates.append({"id": doc_id, "rank": position})
        else:
            seen.add(doc_id)
            result.append(doc_id)
    return result, duplicates


def _ranking_metrics(ranked: Sequence[str], relevant: set[str], k: int) -> dict[str, Any]:
    unique, duplicates = _ranked_unique(ranked)
    top = unique[:k]
    hits = [doc_id for doc_id in top if doc_id in relevant]
    dcg = sum(1.0 / math.log2(rank + 1) for rank, doc_id in enumerate(top, 1) if doc_id in relevant)
    ideal_count = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_count + 1))
    reciprocal_rank = next((1.0 / rank for rank, doc_id in enumerate(top, 1) if doc_id in relevant), 0.0)
    return {
        "recall_at_k": len(hits) / len(relevant) if relevant else 0.0,
        "precision_at_k": len(hits) / k,
        "mrr_at_k": reciprocal_rank,
        "ndcg_at_k": dcg / idcg if idcg else 0.0,
        "hits": len(hits),
        "duplicates": duplicates,
    }


def _round_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **{key: round(float(metrics[key]), 6) for key in ("recall_at_k", "precision_at_k", "mrr_at_k", "ndcg_at_k")},
        "hits": metrics["hits"],
        "duplicates": metrics["duplicates"],
    }


def _outcome_compare(baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> str:
    left = (baseline["ndcg_at_k"], baseline["recall_at_k"], baseline["mrr_at_k"])
    right = (candidate["ndcg_at_k"], candidate["recall_at_k"], candidate["mrr_at_k"])
    if all(abs(a - b) <= 1e-12 for a, b in zip(left, right)):
        return "same"
    return "improved" if right > left else "regressed"


def _retrieval_compare(data: Mapping[str, Any], ctx: ProgramContext) -> dict[str, Any]:
    _request_schema(data, ctx)
    k = int(data.get("k", 5))
    seen: set[str] = set()
    cases_out: list[dict[str, Any]] = []
    totals = {"baseline": Counter(), "candidate": Counter()}
    metric_names = ("recall_at_k", "precision_at_k", "mrr_at_k", "ndcg_at_k")
    sums = {"baseline": defaultdict(float), "candidate": defaultdict(float), "delta": defaultdict(float)}
    outcomes = Counter()
    for index, case in enumerate(data["cases"]):
        ctx.checkpoint(f"retrieval:{index}")
        if case["id"] in seen:
            raise ProgramFailure("duplicate_case_id", "cases.id 不得重复")
        seen.add(case["id"])
        relevant = set(case["relevant"])
        baseline = _ranking_metrics(case["baseline"], relevant, k)
        candidate = _ranking_metrics(case["candidate"], relevant, k)
        delta = {name: candidate[name] - baseline[name] for name in metric_names}
        outcome = _outcome_compare(baseline, candidate)
        outcomes[outcome] += 1
        for name in metric_names:
            sums["baseline"][name] += baseline[name]
            sums["candidate"][name] += candidate[name]
            sums["delta"][name] += delta[name]
        cases_out.append({
            "id": case["id"], "outcome": outcome,
            "baseline": _round_metrics(baseline), "candidate": _round_metrics(candidate),
            "delta": {name: round(delta[name], 6) for name in metric_names},
        })
    count = len(cases_out)
    aggregate = {
        side: {name: (round(sums[side][name] / count, 6) if count else 0.0) for name in metric_names}
        for side in ("baseline", "candidate")
    }
    aggregate["delta"] = {name: round(sums["delta"][name] / count, 6) for name in metric_names}
    return {
        "k": k, "cases": cases_out, "aggregate": aggregate,
        "summary": {
            "case_count": count, "improved": outcomes["improved"],
            "regressed": outcomes["regressed"], "same": outcomes["same"],
        },
    }


_FP_INPUT = _input_object({
    "items": {
        "type": "array", "minItems": 1, "maxItems": 200,
        "items": _input_object({
            "id": {"type": "string", "minLength": 1, "maxLength": 80},
            "text": {"type": "string", "maxLength": 20000},
            "version": {"type": "string", "minLength": 1, "maxLength": 40},
        }, ["id", "text"]),
    },
    "normalization": {"type": "string", "enum": ["exact", "trim", "collapse_whitespace", "nfkc_collapse"]},
}, ["items"])
_FP_OUTPUT = _input_object({
    "normalization": {"type": "string"},
    "items": {"type": "array"},
    "duplicate_groups": {"type": "array"},
    "summary": {"type": "object"},
}, ["normalization", "items", "duplicate_groups", "summary"])

_PROV_RECORD = _input_object({
    "target_id": {"type": ["string", "integer"]},
    "source_uid": {"type": "string", "minLength": 1, "maxLength": 200},
    "stamp": {"type": "string", "maxLength": 160},
    "version": {"type": "integer", "minimum": 0},
    "role": {"type": "string", "minLength": 1, "maxLength": 40},
}, ["target_id", "source_uid"])
_PROV_INPUT = _input_object({
    "expected": {"type": "array", "maxItems": 500, "items": _PROV_RECORD},
    "observed": {"type": "array", "maxItems": 500, "items": _PROV_RECORD},
}, ["expected", "observed"])
_PROV_OUTPUT = _input_object({
    "missing": {"type": "array"}, "extra": {"type": "array"}, "changed": {"type": "array"},
    "duplicate_expected": {"type": "array"}, "duplicate_observed": {"type": "array"},
    "shared_sources": {"type": "array"}, "summary": {"type": "object"},
}, ["missing", "extra", "changed", "duplicate_expected", "duplicate_observed", "shared_sources", "summary"])

_DUP_INPUT = _input_object({
    "items": {
        "type": "array", "minItems": 1, "maxItems": 60,
        "items": _input_object({
            "id": {"type": "string", "minLength": 1, "maxLength": 80},
            "text": {"type": "string", "minLength": 1, "maxLength": 6000},
            "source_uids": {"type": "array", "maxItems": 32, "uniqueItems": True,
                            "items": {"type": "string", "minLength": 1, "maxLength": 200}},
        }, ["id", "text"]),
    },
    "similarity_threshold": {"type": "number", "minimum": 0.0, "maximum": 1.0},
    "max_pairs": {"type": "integer", "minimum": 1, "maximum": 50},
}, ["items"])
_DUP_OUTPUT = _input_object({
    "threshold": {"type": "number"}, "exact_groups": {"type": "array"},
    "near_pairs": {"type": "array"}, "shared_source_groups": {"type": "array"},
    "truncated": {"type": "boolean"}, "summary": {"type": "object"},
}, ["threshold", "exact_groups", "near_pairs", "shared_source_groups", "truncated", "summary"])

_TERM_LIST = {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 100}}
_RULES_INPUT = _input_object({
    "rules": {
        "type": "array", "minItems": 1, "maxItems": 10,
        "items": _input_object({
            "name": {"type": "string", "minLength": 1, "maxLength": 80},
            "any": _TERM_LIST, "all": _TERM_LIST, "none": _TERM_LIST,
        }, ["name"]),
    },
    "samples": {
        "type": "array", "minItems": 1, "maxItems": 300,
        "items": _input_object({
            "id": {"type": "string", "minLength": 1, "maxLength": 80},
            "text": {"type": "string", "maxLength": 10000},
            "expected": {"type": "boolean"},
        }, ["id", "text", "expected"]),
    },
}, ["rules", "samples"])
_RULES_OUTPUT = _input_object({
    "rules": {"type": "array"}, "summary": {"type": "object"},
}, ["rules", "summary"])

_ALIGN_INPUT = _input_object({
    "left": {"type": "string", "minLength": 1, "maxLength": 60000},
    "right": {"type": "string", "minLength": 1, "maxLength": 60000},
    "unit": {"type": "string", "enum": ["line", "paragraph"]},
    "ignore_whitespace": {"type": "boolean"},
}, ["left", "right"])
_ALIGN_OUTPUT = _input_object({
    "unit": {"type": "string"}, "ignore_whitespace": {"type": "boolean"},
    "left_units": {"type": "integer"}, "right_units": {"type": "integer"},
    "matched_units": {"type": "integer"}, "ratio": {"type": "number"},
    "operations": {"type": "array"}, "summary": {"type": "object"},
}, ["unit", "ignore_whitespace", "left_units", "right_units", "matched_units", "ratio", "operations", "summary"])

_CHANGESET_INPUT = _input_object({
    "objects": {
        "type": "array", "maxItems": 500,
        "items": _input_object({
            "id": {"type": ["string", "integer"]},
            "type": {"type": "string", "minLength": 1, "maxLength": 80},
            "version": {"type": "integer", "minimum": 0},
            "status": {"type": "string", "enum": ["active", "archived"]},
        }, ["id", "type", "version"]),
    },
    "relations": {
        "type": "array", "maxItems": 1000,
        "items": _input_object({
            "id": {"type": ["string", "integer"]},
            "from": {"type": ["string", "integer"]},
            "to": {"type": ["string", "integer"]},
            "kind": {"type": "string", "minLength": 1, "maxLength": 40},
            "version": {"type": "integer", "minimum": 0},
            "active": {"type": "boolean"},
        }, ["id", "from", "to", "kind"]),
    },
    "operations": {
        "type": "array", "minItems": 1, "maxItems": 200,
        "items": {"type": "object", "required": ["op", "op_id"],
                  "properties": {"op": {"type": "string"}, "op_id": {"type": "string"}},
                  "additionalProperties": True},
    },
    "acyclic_kinds": {"type": "array", "maxItems": 20, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1, "maxLength": 40}},
}, ["objects", "relations", "operations"])
_CHANGESET_OUTPUT = _input_object({
    "ok": {"type": "boolean"}, "errors": {"type": "array"}, "preview": {"type": "object"},
    "summary": {"type": "object"}, "state_digest": {"type": "string", "minLength": 8},
}, ["ok", "errors", "preview", "summary", "state_digest"])

_RETRIEVAL_INPUT = _input_object({
    "k": {"type": "integer", "minimum": 1, "maximum": 20},
    "cases": {
        "type": "array", "minItems": 1, "maxItems": 50,
        "items": _input_object({
            "id": {"type": "string", "minLength": 1, "maxLength": 80},
            "relevant": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True,
                         "items": {"type": "string", "minLength": 1, "maxLength": 200}},
            "baseline": {"type": "array", "maxItems": 100,
                         "items": {"type": "string", "minLength": 1, "maxLength": 200}},
            "candidate": {"type": "array", "maxItems": 100,
                          "items": {"type": "string", "minLength": 1, "maxLength": 200}},
        }, ["id", "relevant", "baseline", "candidate"]),
    },
}, ["cases"])
_RETRIEVAL_OUTPUT = _input_object({
    "k": {"type": "integer"}, "cases": {"type": "array"}, "aggregate": {"type": "object"},
    "summary": {"type": "object"},
}, ["k", "cases", "aggregate", "summary"])


def _builtin_specs() -> list[ProgramSpec]:
    common = dict(timeout_seconds=8.0, max_input_bytes=256 * 1024, max_output_bytes=256 * 1024,
                  max_artifacts=2, max_stdio_bytes=8 * 1024)
    return [
        ProgramSpec(
            name="content.fingerprint", version="1.0.0", title="内容指纹与重复分组",
            description="按指定规范化方式为每条内容计算稳定 SHA-256、原文摘要与重复组。",
            handler=_content_fingerprint, input_schema=_FP_INPUT, output_schema=_FP_OUTPUT,
            read_scope=frozenset(_FP_INPUT["properties"]), **common,
        ),
        ProgramSpec(
            name="provenance.reconcile", version="1.0.0", title="来源对账与差异",
            description="按目标与来源身份对账 expected/observed，报告缺失、额外、变化、重复差异与共用来源线索。",
            handler=_provenance_reconcile, input_schema=_PROV_INPUT, output_schema=_PROV_OUTPUT,
            read_scope=frozenset(_PROV_INPUT["properties"]), **common,
        ),
        ProgramSpec(
            name="duplicates.analyze", version="1.0.0", title="重复与近似内容分析",
            description="报告完全同文分组、共用来源线索与有界近似文本候选对；线索不等于应当合并。",
            handler=_duplicates_analyze, input_schema=_DUP_INPUT, output_schema=_DUP_OUTPUT,
            read_scope=frozenset(_DUP_INPUT["properties"]),
            **{**common, "timeout_seconds": 12.0},
        ),
        ProgramSpec(
            name="rules.trial", version="1.0.0", title="确定性分类规则试分",
            description="用 any/all/none 关键词规则在带期望标签的样本上计算混淆计数、精确率、召回率与误判清单。",
            handler=_rules_trial, input_schema=_RULES_INPUT, output_schema=_RULES_OUTPUT,
            read_scope=frozenset(_RULES_INPUT["properties"]), **common,
        ),
        ProgramSpec(
            name="longtext.align", version="1.0.0", title="长文有序对齐",
            description="按行或段落对两段长文做有序对齐，返回 equal/replace/delete/insert 块、单位区间与原文偏移。",
            handler=_longtext_align, input_schema=_ALIGN_INPUT, output_schema=_ALIGN_OUTPUT,
            read_scope=frozenset(_ALIGN_INPUT["properties"]), **common,
        ),
        ProgramSpec(
            name="changeset.verify", version="1.0.0", title="变更集只读验证与影响预演",
            description="在内存快照上验证对象更新、归档、创建及关系改向；检查版本、悬空引用、重复与有向环，不写库。",
            handler=_changeset_verify, input_schema=_CHANGESET_INPUT, output_schema=_CHANGESET_OUTPUT,
            read_scope=frozenset(_CHANGESET_INPUT["properties"]), **common,
        ),
        ProgramSpec(
            name="retrieval.compare", version="1.0.0", title="两组检索结果对照",
            description="在同一相关集合上比较基线与候选排序的 Recall@k、Precision@k、MRR@k 与 nDCG@k，报告改进与回退。",
            handler=_retrieval_compare, input_schema=_RETRIEVAL_INPUT, output_schema=_RETRIEVAL_OUTPUT,
            read_scope=frozenset(_RETRIEVAL_INPUT["properties"]), **common,
        ),
    ]


def register_builtin_programs(registry: ProgramRegistry) -> ProgramRegistry:
    """把七个内置只读分析程序注册进调用方提供的注册表。"""
    if not isinstance(registry, ProgramRegistry):
        raise TypeError("registry 必须是 ProgramRegistry")
    for spec in _builtin_specs():
        registry.register(spec)
    return registry


def builtin_registry() -> ProgramRegistry:
    """每次返回独立注册表，避免模块级可变状态污染测试与运行。"""
    return register_builtin_programs(ProgramRegistry())


def validate_program_input(spec: ProgramSpec, payload: Mapping[str, Any]) -> None:
    """运行器与单测共用：先查读取范围，再查 JSON schema。"""
    if not isinstance(payload, Mapping):
        raise SchemaError("$", "程序输入必须是对象")
    outside = sorted(set(payload) - set(spec.read_scope))
    if outside:
        raise SchemaError(f"$.{outside[0]}", "字段超出声明读取范围")
    validate_schema(payload, spec.input_schema, "$")


def validate_program_output(spec: ProgramSpec, payload: Mapping[str, Any]) -> None:
    validate_schema(payload, spec.output_schema, "$")
