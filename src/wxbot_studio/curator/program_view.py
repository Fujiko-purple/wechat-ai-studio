"""R5 · Manual.request(detail) 的 program_receipts 只读公开投影。

仅服务已由 Manual 完成 authorize/binding/Journal.get 校验的当前任务；
不接受客户端 bucket、不解析祖先、不输出原材料/UID/隐私键/宿主路径/BLOB。
采用白名单投影：公开目的、程序/版本、引用标签、公开参数、状态/尝试、时点、失败码、
有限输出与截断标记、产物名/大小/摘要；分页与输出均有限，损坏行隔离跳过。
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import math
import re

from . import activity
from .program_inputs import PUBLIC_ARGS_SCHEMA
from .program_ledger import ProgramReceiptStore
from .programs import canonical_json, sha256_text, builtin_registry, validate_program_output

DEFAULT_RECEIPT_LIMIT = 10
MAX_RECEIPT_LIMIT = 25
MAX_OUTPUT_CHARS_PER_RECEIPT = 1500
MAX_OUTPUT_CHARS_PER_PAGE = 6000
MAX_ARTIFACTS_PER_RECEIPT = 8
TRUNCATED_OUTPUT_NOTICE = "输出超过详情展示上限，正文已省略；仅保留长度与摘要。"

_STATES = frozenset({"started", "completed", "failed", "cancelled"})
_PROGRAMS = frozenset({"content.fingerprint", "duplicates.analyze", "longtext.align",
    "provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare"})
_PROGRAM_PARAMS = {
    "content.fingerprint": ("normalization",),
    "duplicates.analyze": ("similarity_threshold", "max_pairs"),
    "longtext.align": ("unit", "ignore_whitespace"),
    "retrieval.compare": ("k",),
}
_NORMALIZATIONS = frozenset({"exact", "trim", "collapse_whitespace", "nfkc_collapse"})
_ALIGN_UNITS = frozenset({"line", "paragraph"})
_OP_KEY_RE = re.compile(
    r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*@\d+\.\d+\.\d+:sha256:[0-9a-f]{64}"
)
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_SHA_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CODE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")
_TIME_RE = re.compile(r"[0-9A-Za-z:.+\- ]{1,40}")
_REF_LABEL_RE = re.compile(r"(?:m[1-9][0-9]{0,2}|a:[0-9a-f]{64})")
_OUTPUT_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,79}")
_ARTIFACT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HOST_PATH_RE = re.compile(
    r"(?i)(?:[A-Za-z]:[\\/][^\s\"\x27,}\]]*|\\\\[^\s\"\x27,}\]]+|/(?:home|users|tmp|var|etc|mnt|opt|root)/[^\s\"\x27,}\]]*)"
)
_INT64 = 2**63 - 1

class _CorruptRow(ValueError):
    pass


def _normalize_limit(value) -> int:
    if value is None:
        return DEFAULT_RECEIPT_LIMIT
    if type(value) is int:
        return max(1, min(value, MAX_RECEIPT_LIMIT))
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return max(1, min(int(value), MAX_RECEIPT_LIMIT))
    return DEFAULT_RECEIPT_LIMIT


def _normalize_before(value):
    if type(value) is int and 1 <= value <= _INT64:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        parsed = int(value)
        if 1 <= parsed <= _INT64:
            return parsed
    return None


def _safe_text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    safe = activity.safe_text(value)
    safe = _HOST_PATH_RE.sub("【已隐藏】", safe)
    return safe[:limit]


def _safe_time(value):
    if isinstance(value, str) and _TIME_RE.fullmatch(value):
        return value
    return None


def _safe_code(value):
    if value is None:
        return None
    if isinstance(value, str) and _CODE_RE.fullmatch(value):
        return value
    return None


def _safe_sha(value):
    if isinstance(value, str) and _SHA_RE.fullmatch(value):
        return value
    return None


def _safe_public_params(program: str, raw) -> dict:
    if not isinstance(raw, Mapping):
        return {}
    result = {}
    for key in _PROGRAM_PARAMS.get(program, ()):
        if key not in raw:
            continue
        value = raw[key]
        if program == "content.fingerprint" and key == "normalization":
            if isinstance(value, str) and value in _NORMALIZATIONS:
                result[key] = value
        elif program == "duplicates.analyze" and key == "similarity_threshold":
            if (
                type(value) in (int, float) and math.isfinite(float(value))
                and 0.0 <= float(value) <= 1.0
            ):
                result[key] = float(value)
        elif program == "duplicates.analyze" and key == "max_pairs":
            if type(value) is int and 1 <= value <= 50:
                result[key] = value
        elif program == "longtext.align" and key == "unit":
            if isinstance(value, str) and value in _ALIGN_UNITS:
                result[key] = value
        elif program == "longtext.align" and key == "ignore_whitespace":
            if type(value) is bool:
                result[key] = value
        elif program == "retrieval.compare" and key == "k":
            if type(value) is int and 1 <= value <= 12:
                result[key] = value
    return result


def _safe_public_args(raw_text, program: str, version: str, op_key: str, strategy: str) -> dict:
    try:
        raw = json.loads(raw_text)
    except Exception as exc:
        raise _CorruptRow("public_args") from exc
    if not isinstance(raw, Mapping):
        raise _CorruptRow("public_args")
    result = {}
    if raw.get("schema") == PUBLIC_ARGS_SCHEMA:
        result["schema"] = PUBLIC_ARGS_SCHEMA
    if raw.get("program") == program:
        result["program"] = program
    if raw.get("program_version") == version:
        result["program_version"] = version
    result["params"] = _safe_public_params(program, raw.get("params"))
    for field in ("input_sha256", "materials_sha256"):
        safe = _safe_sha(raw.get(field))
        if safe is not None:
            result[field] = safe
    ref_count = raw.get("ref_count")
    if type(ref_count) is int and 0 <= ref_count <= 200:
        result["ref_count"] = ref_count
    if raw.get("op_key") == op_key:
        result["op_key"] = op_key
    analysis = raw.get("analysis")
    if isinstance(analysis, Mapping):
        result["analysis"] = {"limitations": _safe_text(analysis.get("limitations"), 500)}
        if analysis.get("label_source") in ("server_baseline", "operator", "model_proposed", "mixed"):
            result["analysis"]["label_source"] = analysis["label_source"]
    return result


def _safe_refs(raw_text) -> list[str]:
    try:
        raw = json.loads(raw_text)
    except Exception as exc:
        raise _CorruptRow("input_refs") from exc
    if not isinstance(raw, list):
        raise _CorruptRow("input_refs")
    refs = []
    for value in raw[:50]:
        if isinstance(value, str) and _REF_LABEL_RE.fullmatch(value):
            refs.append(value)
    return refs


def _label(value) -> str:
    if not isinstance(value, str) or not _OUTPUT_TOKEN_RE.fullmatch(value):
        raise _CorruptRow("output_label")
    return value


def _count(value) -> int:
    if type(value) is not int or not 0 <= value <= _INT64:
        raise _CorruptRow("output_count")
    return value


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise _CorruptRow("output_number")
    return float(value)


def _hash(value) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise _CorruptRow("output_hash")
    return value


def _labels(value, limit: int = 200) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise _CorruptRow("output_labels")
    return [_label(item) for item in value]


def _fingerprint_output(parsed: Mapping) -> dict:
    normalization = parsed.get("normalization")
    if not isinstance(normalization, str) or normalization not in (_NORMALIZATIONS | {"raw"}):
        raise _CorruptRow("output_normalization")
    items = parsed.get("items", [])
    if not isinstance(items, list) or len(items) > 200:
        raise _CorruptRow("output_items")
    safe_items = []
    for item in items:
        if not isinstance(item, Mapping):
            raise _CorruptRow("output_item")
        entry = {"id": _label(item.get("id"))}
        for name in ("chars", "normalized_chars"):
            if name in item:
                entry[name] = _count(item[name])
        for name in ("content_sha256", "raw_sha256"):
            if name in item:
                entry[name] = _hash(item[name])
        if "version" in item:
            version = item.get("version")
            if not isinstance(version, str) or not _OUTPUT_TOKEN_RE.fullmatch(version):
                raise _CorruptRow("output_item_version")
            entry["version"] = version
        safe_items.append(entry)
    groups = parsed.get("duplicate_groups", [])
    if not isinstance(groups, list) or len(groups) > 200:
        raise _CorruptRow("output_groups")
    safe_groups = []
    for group in groups:
        if not isinstance(group, Mapping):
            raise _CorruptRow("output_group")
        safe_group = {}
        if "content_sha256" in group:
            safe_group["content_sha256"] = _hash(group["content_sha256"])
        if "ids" in group:
            safe_group["ids"] = _labels(group["ids"])
        if safe_group:
            safe_groups.append(safe_group)
    summary = parsed.get("summary", {})
    if not isinstance(summary, Mapping):
        raise _CorruptRow("output_summary")
    safe_summary = {}
    for key in ("item_count", "duplicate_group_count", "unique_content_count"):
        if key in summary:
            safe_summary[key] = _count(summary[key])
    return {
        "normalization": normalization, "items": safe_items,
        "duplicate_groups": safe_groups, "summary": safe_summary,
    }

def _duplicates_output(parsed: Mapping) -> dict:
    exact_groups = parsed.get("exact_groups", [])
    near_pairs = parsed.get("near_pairs", [])
    shared_groups = parsed.get("shared_source_groups", [])
    if (not isinstance(exact_groups, list) or not isinstance(near_pairs, list)
            or not isinstance(shared_groups, list)):
        raise _CorruptRow("output_duplicates_lists")
    safe_exact = []
    for group in exact_groups[:200]:
        if not isinstance(group, Mapping):
            raise _CorruptRow("output_exact_group")
        safe_exact.append({
            "content_sha256": _hash(group.get("content_sha256")),
            "ids": _labels(group.get("ids")),
        })
    safe_pairs = []
    allowed_relations = {"same_source_and_near_text", "same_source", "near_text"}
    for pair in near_pairs[:200]:
        if not isinstance(pair, Mapping):
            raise _CorruptRow("output_near_pair")
        relation = pair.get("relation")
        if relation not in allowed_relations:
            raise _CorruptRow("output_relation")
        same_sources = pair.get("same_sources", [])
        if not isinstance(same_sources, list) or len(same_sources) > 200:
            raise _CorruptRow("output_same_sources")
        safe_pairs.append({
            "left_id": _label(pair.get("left_id")),
            "right_id": _label(pair.get("right_id")),
            "similarity": _number(pair.get("similarity")),
            "same_source_count": len(same_sources),
            "relation": relation,
        })
    safe_shared = []
    for group in shared_groups[:200]:
        if not isinstance(group, Mapping):
            raise _CorruptRow("output_shared_group")
        # source_uid 是原始来源 ID；只保留引用标签列表，不投影 UID。
        safe_shared.append({"ids": _labels(group.get("ids"))})
    truncated = parsed.get("truncated", False)
    if type(truncated) is not bool:
        raise _CorruptRow("output_truncated_flag")
    summary = parsed.get("summary", {})
    if not isinstance(summary, Mapping):
        raise _CorruptRow("output_summary")
    safe_summary = {}
    for key in ("item_count", "exact_group_count", "candidate_pair_count",
                "returned_pair_count", "shared_source_group_count"):
        if key in summary:
            safe_summary[key] = _count(summary[key])
    result = {
        "exact_groups": safe_exact, "near_pairs": safe_pairs,
        "shared_source_groups": safe_shared, "truncated": truncated, "summary": safe_summary,
    }
    if "threshold" in parsed:
        result["threshold"] = _number(parsed["threshold"])
    return result


def _align_output(parsed: Mapping) -> dict:
    unit = parsed.get("unit")
    ignore = parsed.get("ignore_whitespace")
    if unit not in _ALIGN_UNITS or type(ignore) is not bool:
        raise _CorruptRow("output_align_header")
    operations = parsed.get("operations")
    if not isinstance(operations, list) or len(operations) > 1000:
        raise _CorruptRow("output_operations")
    def interval(value):
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 2:
            raise _CorruptRow("output_interval")
        return [_count(value[0]), _count(value[1])]
    safe_ops = []
    allowed_ops = {"equal", "replace", "delete", "insert"}
    for item in operations:
        if not isinstance(item, Mapping) or item.get("op") not in allowed_ops:
            raise _CorruptRow("output_operation")
        safe_ops.append({
            "op": item["op"],
            "left_units": interval(item.get("left_units")),
            "right_units": interval(item.get("right_units")),
            "left_chars": interval(item.get("left_chars")),
            "right_chars": interval(item.get("right_chars")),
        })
    summary = parsed.get("summary")
    if not isinstance(summary, Mapping):
        raise _CorruptRow("output_summary")
    safe_summary = {}
    for key in ("operation_count", "gap_count"):
        if key in summary:
            safe_summary[key] = _count(summary[key])
    return {
        "unit": unit, "ignore_whitespace": ignore,
        "left_units": _count(parsed.get("left_units")),
        "right_units": _count(parsed.get("right_units")),
        "matched_units": _count(parsed.get("matched_units")),
        "ratio": _number(parsed.get("ratio")), "operations": safe_ops,
        "summary": safe_summary,
    }


_ANALYSIS_OUTPUT_KEYS = frozenset({
    "missing", "extra", "changed", "duplicate_expected", "duplicate_observed", "shared_sources", "summary",
    "target_id", "source_uid", "stamp", "version", "role", "records", "fields_differing", "target_keys", "differences", "expected", "observed",
    "expected_count", "observed_count", "missing_count", "extra_count", "changed_count", "duplicate_expected_groups", "duplicate_observed_groups", "shared_source_count",
    "rules", "name", "counts", "tp", "fp", "tn", "fn", "metrics", "precision", "recall", "f1", "accuracy", "mismatches", "id", "matched", "rule_count", "sample_count", "total_mismatches",
    "ok", "errors", "preview", "operation_count", "applied_operations", "error_count", "state_digest", "op_index", "op_id", "code", "message",
    "created_objects", "updated_objects", "archived_objects", "created_relations", "retargeted_relations", "removed_relations",
    "k", "cases", "aggregate", "outcome", "baseline", "candidate", "delta", "recall_at_k", "precision_at_k", "mrr_at_k", "ndcg_at_k", "hits", "duplicates", "rank", "case_count", "improved", "regressed", "same",
})


def _analysis_output(value, depth=0):
    """Known output fields only; never echo unknown input/raw/private keys."""
    if depth > 10:
        raise _CorruptRow("output_depth")
    if isinstance(value, Mapping):
        return {key: _analysis_output(item, depth + 1) for key, item in value.items() if key in _ANALYSIS_OUTPUT_KEYS}
    if isinstance(value, list):
        if len(value) > 1000:
            raise _CorruptRow("output_count")
        return [_analysis_output(item, depth + 1) for item in value]
    if isinstance(value, str):
        return _safe_text(value, 500)
    if value is None or type(value) in (int, bool):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise _CorruptRow("output_value")


def _project_program_output(program: str, parsed: Mapping) -> dict:
    if program == "content.fingerprint":
        return _fingerprint_output(parsed)
    if program == "duplicates.analyze":
        return _duplicates_output(parsed)
    if program == "longtext.align":
        return _align_output(parsed)
    if program in ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare"):
        try:
            validate_program_output(builtin_registry().resolve(program, "1.0.0"), parsed)
        except (ValueError, TypeError, KeyError) as exc:
            raise _CorruptRow("output_schema") from exc
        return _analysis_output(parsed)
    raise _CorruptRow("output_program")


def _safe_artifacts(raw, allowance: int) -> tuple[list[dict], bool]:
    if not isinstance(raw, list):
        raise _CorruptRow("artifacts")
    valid = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        media = item.get("media_type")
        sha = _safe_sha(item.get("sha256"))
        size = item.get("size_bytes")
        if (
            not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name)
            or not isinstance(media, str) or not 1 <= len(media) <= 100
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in media)
            or sha is None or type(size) is not int or not 0 <= size <= _INT64
        ):
            continue
        valid.append({
            "name": name, "media_type": media, "sha256": sha, "size_bytes": size,
        })
    return valid[:allowance], len(valid) > allowance


def _project_output(row: Mapping, allowance: int, program: str):
    # 非完成态不投任何输出；损坏状态不会显示潜在残留输出。
    state = row.get("state")
    if state != "completed":
        return None, None, False, None, None, None
    kind = row.get("output_kind")
    chars = row.get("output_chars")
    if kind != "text" or type(chars) is not int or chars <= 0:
        raise _CorruptRow("output_shape")
    output_bytes = row.get("output_bytes")
    output_sha = _safe_sha(row.get("output_sha256"))
    if type(output_bytes) is not int or not 0 <= output_bytes <= _INT64 or output_sha is None:
        raise _CorruptRow("output_binding")
    if chars <= allowance:
        head = row.get("output_head")
        if not isinstance(head, str):
            raise _CorruptRow("output_head")
        try:
            parsed = json.loads(head)
        except Exception as exc:
            raise _CorruptRow("output_json") from exc
        if not isinstance(parsed, Mapping):
            raise _CorruptRow("output_json")
        try:
            canonical = canonical_json(parsed)
        except Exception as exc:
            raise _CorruptRow("output_json") from exc
        encoded = canonical.encode("utf-8")
        if (
            canonical != head or len(encoded) != output_bytes
            or sha256_text(canonical) != output_sha
        ):
            raise _CorruptRow("output_binding")
        return _project_program_output(program, parsed), None, False, chars, output_bytes, output_sha
    # 超限（单条上限或页面输出额度耗尽）一律只给固定中文提示与长度/摘要；
    # 不解析也不回传任何原始前缀，避免未知字段、隐私键或截断值泄漏。
    return None, TRUNCATED_OUTPUT_NOTICE, True, chars, output_bytes, output_sha


def _project_row(row: Mapping, allowance: int) -> dict:
    op_key = row.get("op_key")
    attempt = row.get("attempt")
    state = row.get("state")
    program = row.get("program")
    version = row.get("program_version")
    if (
        not isinstance(op_key, str) or not _OP_KEY_RE.fullmatch(op_key) or len(op_key) > 128
        or type(attempt) is not int or not 1 <= attempt <= _INT64
        or state not in _STATES
        or program not in _PROGRAMS
        or not isinstance(version, str) or not _VERSION_RE.fullmatch(version)
    ):
        raise _CorruptRow("identity")
    purpose = _safe_text(row.get("purpose"), 240)
    refs = _safe_refs(row.get("input_refs"))
    public_args = _safe_public_args(row.get("public_args"), program, version, op_key, purpose)
    if "op_key" in public_args and public_args["op_key"] != op_key:
        public_args.pop("op_key", None)
    artifacts, artifacts_truncated = _safe_artifacts(
        row.get("artifacts"), MAX_ARTIFACTS_PER_RECEIPT
    )
    output, preview, truncated, chars, out_bytes, out_sha = _project_output(row, allowance, program)
    return {
        "op_key": op_key,
        "attempt": attempt,
        "state": state,
        "program": program,
        "program_version": version,
        "purpose": purpose,
        "input_refs": refs,
        "public_args": public_args,
        "started_at": _safe_time(row.get("started_at")),
        "updated_at": _safe_time(row.get("updated_at")),
        "finished_at": _safe_time(row.get("finished_at")),
        "error_code": _safe_code(row.get("error_code")),
        "output": output,
        "output_preview": preview,
        "output_truncated": truncated,
        "output_chars": chars,
        "output_bytes": out_bytes,
        "output_sha256": out_sha,
        "artifacts": artifacts,
        "artifacts_truncated": artifacts_truncated,
    }


def _base(limit: int) -> dict:
    return {
        "available": False, "error": None, "items": [], "limit": limit,
        "total": 0, "truncated": False, "next_before": None,
        "skipped": 0, "partial": False,
    }


def program_receipts(world_path, bucket: str, job: str, *, limit=None, before=None) -> dict:
    """Project one authorized task's own program receipts page (newest first, bounded).

    Caller is Manual.request(detail) after authorize/binding/Journal.get; bucket/job are server
    derived. No bucket parameter is accepted from the browser. Errors never escape to break old
    detail; missing store is reported as absent without creating a DB/table.
    """
    page_limit = _normalize_limit(limit)
    result = _base(page_limit)
    try:
        store = ProgramReceiptStore(world_path)
        page = store.receipts_page(
            bucket, job, limit=page_limit, before=_normalize_before(before),
            output_chars=MAX_OUTPUT_CHARS_PER_RECEIPT,
        )
    except Exception:
        result["error"] = "receipt_store_unreadable"
        result["partial"] = True
        return result
    if not page.get("available"):
        error = page.get("error")
        result["error"] = (
            error if error in ("receipt_store_absent", "receipt_store_unreadable")
            else "receipt_store_unreadable"
        )
        result["partial"] = result["error"] == "receipt_store_unreadable"
        return result
    result["available"] = True
    items = []
    skipped = 0
    remaining = MAX_OUTPUT_CHARS_PER_PAGE
    for row in page.get("rows", []):
        try:
            allowance = max(0, min(MAX_OUTPUT_CHARS_PER_RECEIPT, remaining))
            item = _project_row(row, allowance)
        except Exception:
            skipped += 1
            continue
        items.append(item)
        remaining -= max(0, min(item["output_chars"] or 0, allowance))
    total = page.get("total")
    has_more = bool(page.get("has_more"))
    artifacts_available = bool(page.get("artifacts_available", True))
    result.update(
        items=items,
        total=total if type(total) is int and total >= 0 else 0,
        truncated=has_more,
        next_before=page.get("next_before") if has_more else None,
        skipped=skipped,
        partial=skipped > 0 or not artifacts_available,
    )
    return result
