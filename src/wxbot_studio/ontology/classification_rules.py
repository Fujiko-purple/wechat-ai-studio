"""ontology.classification_rules · 正式分类的注册规则（纯函数、无模型、无 SQL）。

正式定义与浏览视图规则是两套语言。这里只接受注册的有限条件，不执行表达式、
正则在长文上扫描或读取权限字段。运行时与发布预览共用同一匹配判定。
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any, Iterable, Mapping

CLASSIFICATION_SCHEMA_VERSION = 1
RUNTIME_KINDS = ("entity", "meme", "work", "chapter", "record")
KNOWN_KINDS = ("member", "work", "chapter", "entity", "meme", "episode", "record")
TOP_KEYS = frozenset({
    "schema_version", "name", "aliases", "definition", "include_when", "exclude_when",
    "positive_examples", "negative_examples", "retrieval_terms", "match", "semantic", "connections",
})
MATCH_KEYS = frozenset({
    "kinds", "domains", "categories", "any", "all", "none", "include_refs", "exclude_ids",
})
MAX_REFS = 500


class ClassificationError(ValueError):
    def __init__(self, message: str, *, code: str = "schema_invalid", detail: Any = None):
        self.code = code
        self.detail = detail or {}
        super().__init__(message)


def _fail(message: str, *, code: str = "schema_invalid", detail: Any = None):
    raise ClassificationError(message, code=code, detail=detail)


def _clean_text(value: Any, where: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where + "必须是文本", detail={"field": where})
    text = value.strip()
    if required and not text:
        _fail(where + "不能为空", detail={"field": where})
    if len(text) > limit:
        _fail(where + "不能超过 " + str(limit) + " 字", detail={"field": where, "limit": limit})
    if any(unicodedata.category(ch) == "Cs" for ch in text):
        _fail(where + "含有无效字符", detail={"field": where})
    return text


def _clean_strings(value: Any, where: str, *, max_items: int, max_len: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        _fail(where + "必须是数组", detail={"field": where})
    if len(value) > max_items:
        _fail(where + "最多 " + str(max_items) + " 项", detail={"field": where})
    out: list[str] = []
    seen = set()
    for item in value:
        text = _clean_text(item, where + "的每一项", max_len)
        if not text:
            continue
        key = key_text(text)
        if key not in seen:
            seen.add(key)
            out.append(text)
    return out


def key_text(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def _pos_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 2**63 - 1:
        _fail(where + "必须是正整数", detail={"field": where})
    return int(value)


def _object_ref(value: Any, where: str) -> dict[str, int]:
    if not isinstance(value, Mapping):
        _fail(where + "必须是 {object_id, version}", detail={"field": where})
    allowed = {"kind", "object_id", "version"}
    if set(value) - allowed or "object_id" not in value or "version" not in value:
        _fail(where + "必须且只能包含 object_id 与 version", detail={"field": where})
    if "kind" in value and value.get("kind") not in ("object_ref", "object"):
        _fail(where + "的对象引用类型不受支持", detail={"field": where})
    return {"object_id": _pos_int(value["object_id"], where + ".object_id"),
            "version": _pos_int(value["version"], where + ".version")}


def _examples(value: Any, where: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        _fail(where + "必须是数组", detail={"field": where})
    if len(value) > 12:
        _fail(where + "最多 12 项", detail={"field": where})
    out = []
    for item in value:
        if isinstance(item, str):
            text = _clean_text(item, where + "的问句", 500, required=True)
            out.append({"kind": "question", "text": text})
        elif isinstance(item, Mapping) and ("question" in item or item.get("kind") == "question"):
            if set(item) - {"kind", "question", "text"}:
                _fail(where + "的问句含有不支持字段", detail={"field": where})
            question = item.get("question") if "question" in item else item.get("text")
            out.append({"kind": "question", "text": _clean_text(question, where + "的问句", 500, required=True)})
        else:
            ref = _object_ref(item, where + "的对象引用")
            out.append({"kind": "object_ref", **ref})
    return out


def _clean_match(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        _fail("match 必须是对象", detail={"field": "match"})
    unknown = set(raw) - MATCH_KEYS
    if unknown:
        _fail("match 含有不支持的条件：" + ", ".join(sorted(map(str, unknown))),
              detail={"field": "match", "unknown": sorted(map(str, unknown))})
    kinds = []
    if raw.get("kinds") is not None:
        if not isinstance(raw.get("kinds"), (list, tuple)):
            _fail("match.kinds 必须是数组", detail={"field": "match.kinds"})
        for kind in raw.get("kinds") or []:
            if kind not in KNOWN_KINDS:
                _fail("不认识的记录类型：" + repr(kind), detail={"field": "match.kinds"})
            if kind not in kinds:
                kinds.append(kind)
    out: dict[str, Any] = {
        "kinds": kinds,
        "domains": _clean_strings(raw.get("domains"), "match.domains", max_items=24, max_len=80),
        "categories": _clean_strings(raw.get("categories"), "match.categories", max_items=24, max_len=80),
        "any": _clean_strings(raw.get("any"), "match.any", max_items=24, max_len=80),
        "all": _clean_strings(raw.get("all"), "match.all", max_items=24, max_len=80),
        "none": _clean_strings(raw.get("none"), "match.none", max_items=24, max_len=80),
    }
    refs_raw = raw.get("include_refs", [])
    if refs_raw is None:
        refs_raw = []
    if not isinstance(refs_raw, (list, tuple)) or len(refs_raw) > MAX_REFS:
        _fail("match.include_refs 必须是不超过 500 项的对象数组", detail={"field": "match.include_refs"})
    refs, seen = [], set()
    for i, item in enumerate(refs_raw):
        ref = _object_ref(item, "match.include_refs[" + str(i) + "]")
        key = (ref["object_id"], ref["version"])
        if key not in seen:
            seen.add(key)
            refs.append(ref)
    out["include_refs"] = refs
    excluded_raw = raw.get("exclude_ids", [])
    if excluded_raw is None:
        excluded_raw = []
    if not isinstance(excluded_raw, (list, tuple)) or len(excluded_raw) > MAX_REFS:
        _fail("match.exclude_ids 必须是不超过 500 项的知识编号数组", detail={"field": "match.exclude_ids"})
    excluded = []
    for value in excluded_raw:
        oid = _pos_int(value, "match.exclude_ids 的元素")
        if oid not in excluded:
            excluded.append(oid)
    out["exclude_ids"] = excluded
    return out


def _semantic(raw, match):
    """The authoritative positives are still versioned refs, even in historical snapshots."""
    if not isinstance(raw, Mapping) or set(raw) != {"decisions"}:
        _fail("逐条归类需要 decisions 清单。")
    items = raw["decisions"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_REFS:
        _fail("每个语义分类可保留 1 至 500 条判断。")
    decisions = []
    seen = set()
    refs = []
    for row in items:
        if not isinstance(row, Mapping) or set(row) != {
            "object_id", "version", "verdict", "reason", "field", "offset", "length", "digest"
        }:
            _fail("归类判断字段不完整，请重新核对。")
        oid = _pos_int(row["object_id"], "知识编号")
        version = _pos_int(row["version"], "知识版本")
        if oid in seen or max(oid, version) >= 2**53:
            _fail("同一条知识只能判断一次，编号和版本必须有效。")
        seen.add(oid)
        if row["verdict"] not in ("include", "exclude", "defer"):
            _fail("判断请选择纳入、排除或待核对。")
        if (type(row["offset"]) is not int or not 0 <= row["offset"] < 2**53
                or type(row["length"]) is not int or not 1 <= row["length"] <= 160
                or not isinstance(row["digest"], str) or len(row["digest"]) != 64
                or not all(c in "0123456789abcdef" for c in row["digest"])):
            _fail("归类依据的文字范围或校验值不正确。")
        decisions.append(dict(row, reason=_clean_text(row["reason"], "判断依据", 250, required=True),
                              field=_clean_text(row["field"], "依据字段", 40, required=True)))
        if row["verdict"] == "include":
            refs.append({"object_id": oid, "version": version})
    if positive_rule(match) or match["none"] or match["exclude_ids"] or match["include_refs"] != refs:
        _fail("语义分类的成员必须与逐条核对的纳入版本完全相同，不能叠加关键词规则。")
    return {"decisions": decisions}


def _connections(raw):
    if not isinstance(raw, list) or len(raw) > 24:
        _fail("分类之间的直接联系最多 24 条。")
    output = []
    for row in raw:
        if not isinstance(row, Mapping) or set(row) != {"class_id", "version", "predicate", "reason"}:
            _fail("分类联系需要对方分类编号、版本、关系名称与理由。")
        cid = _pos_int(row["class_id"], "分类编号")
        version = _pos_int(row["version"], "分类版本")
        if max(cid, version) >= 2**53 or any(c["class_id"] == cid for c in output):
            _fail("目标分类重复或编号越界。")
        output.append(dict(class_id=cid, version=version,
                           predicate=_clean_text(row["predicate"], "关系名称", 24, required=True),
                           reason=_clean_text(row["reason"], "分类关联理由", 250, required=True)))
    return output


def normalize_definition(raw: Any) -> dict[str, Any]:
    """严格规范化 ClassificationDefinitionV1；任何未知键或越界载荷直接拒绝。"""
    if not isinstance(raw, Mapping):
        _fail("分类定义必须是 JSON 对象")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        _fail("分类定义含有不支持的字段：" + ", ".join(sorted(map(str, unknown))),
              detail={"unknown": sorted(map(str, unknown))})
    version = raw.get("schema_version", CLASSIFICATION_SCHEMA_VERSION)
    if isinstance(version, bool) or version != CLASSIFICATION_SCHEMA_VERSION:
        _fail("不支持的定义版本：" + repr(version), detail={"field": "schema_version"})
    result = {
        "schema_version": CLASSIFICATION_SCHEMA_VERSION,
        "name": _clean_text(raw.get("name"), "分类名称", 48, required=True),
        "aliases": _clean_strings(raw.get("aliases"), "别称", max_items=24, max_len=80),
        "definition": _clean_text(raw.get("definition"), "用途说明", 500, required=True),
        "include_when": _clean_text(raw.get("include_when", ""), "纳入边界", 1000),
        "exclude_when": _clean_text(raw.get("exclude_when", ""), "排除边界", 1000),
        "positive_examples": _examples(raw.get("positive_examples"), "正例"),
        "negative_examples": _examples(raw.get("negative_examples"), "反例"),
        "retrieval_terms": _clean_strings(raw.get("retrieval_terms"), "补查词", max_items=24, max_len=80),
        "match": _clean_match(raw.get("match")),
    }
    if "semantic" in raw:
        result["semantic"] = _semantic(raw["semantic"], result["match"])
    if "connections" in raw:
        result["connections"] = _connections(raw["connections"])
    return result


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def definition_digest(definition: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()


def positive_rule(match: Mapping[str, Any]) -> bool:
    return any(bool(match.get(key)) for key in ("kinds", "domains", "categories", "any", "all"))


def candidate_haystack(candidate: Mapping[str, Any]) -> str:
    fields = [candidate.get("title"), candidate.get("summary"), candidate.get("domain"), candidate.get("category")]
    aliases = candidate.get("aliases") or ()
    if isinstance(aliases, (list, tuple)):
        fields.extend(aliases)
    return key_text("\n".join(str(v or "") for v in fields))


def _ref_set(refs: Iterable[Mapping[str, Any]]) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {}
    for ref in refs:
        out.setdefault(int(ref["object_id"]), set()).add(int(ref["version"]))
    return out


def evaluate(definition: Mapping[str, Any], candidates: Iterable[Mapping[str, Any]], *,
             allowed_kinds: Iterable[str] | None = None) -> dict[str, Any]:
    """按规则筛选候选元数据。手选引用必须对象版本完全一致；排除优先于纳入。

    只评估传入的有限元数据；调用方负责先做状态/作用域/父项可见性检查。
    """
    normalized = normalize_definition(definition)
    match = normalized["match"]
    excluded = set(match["exclude_ids"])
    refs = _ref_set(match["include_refs"])
    kinds = set(match["kinds"])
    allowed = set(allowed_kinds) if allowed_kinds is not None else None
    domains = {key_text(v) for v in match["domains"]}
    categories = {key_text(v) for v in match["categories"]}
    any_terms, all_terms, none_terms = (
        {key_text(v) for v in match[key]} for key in ("any", "all", "none")
    )
    has_rule = positive_rule(match)
    matched: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    seen_ids = set()
    for item in candidates:
        oid = int(item["id"])
        if oid in seen_ids:
            continue
        seen_ids.add(oid)
        version = int(item.get("version") or 0)
        kind = str(item.get("kind") or "")
        if oid in excluded:
            continue
        if allowed is not None and kind not in allowed:
            # 仍报告在规则上命中但不属于当前运行时支持的记录，供预览说明边界。
            if has_rule and _rule_matches(item, kinds, domains, categories, any_terms, all_terms, none_terms):
                if kind not in RUNTIME_KINDS:
                    unsupported.append({"object_id": oid, "version": version, "kind": kind,
                                        "title": str(item.get("title") or "")[:120],
                                        "reason": "unsupported_runtime_kind"})
            continue
        ref_versions = refs.get(oid)
        if ref_versions:
            if version in ref_versions:
                matched.append({"object_id": oid, "version": version, "kind": kind,
                                "title": str(item.get("title") or "")[:120], "reason": "manual_ref"})
            else:
                stale.append({"object_id": oid, "version": sorted(ref_versions)[0],
                              "current_version": version, "kind": kind, "reason": "version_changed"})
            continue
        if has_rule and _rule_matches(item, kinds, domains, categories, any_terms, all_terms, none_terms):
            matched.append({"object_id": oid, "version": version, "kind": kind,
                            "title": str(item.get("title") or "")[:120], "reason": "rule_match"})
    # include_refs 指向已归档/不可见/不存在对象时，调用方把 candidate 里找不到的 refs 另列。
    present = seen_ids
    for oid, versions in refs.items():
        for version in sorted(versions):
            if oid not in present:
                stale.append({"object_id": oid, "version": version, "current_version": None,
                              "kind": "", "reason": "missing_or_not_visible"})
                break
    return {"matched": matched, "stale_refs": stale, "unsupported_matches": unsupported}


def _rule_matches(item, kinds, domains, categories, any_terms, all_terms, none_terms) -> bool:
    kind = str(item.get("kind") or "")
    if kinds and kind not in kinds:
        return False
    if domains and key_text(item.get("domain") or "") not in domains:
        return False
    if categories and key_text(item.get("category") or "") not in categories:
        return False
    hay = candidate_haystack(item)
    if none_terms and any(term in hay for term in none_terms):
        return False
    if any_terms and not any(term in hay for term in any_terms):
        return False
    if all_terms and not all(term in hay for term in all_terms):
        return False
    # 只有 none 没有正向条件，不足以成为可计算成员集合。
    return any((kinds, domains, categories, any_terms, all_terms))


def matches(definition: Mapping[str, Any], candidate: Mapping[str, Any], *, allowed_kinds=None) -> bool:
    verdict = evaluate(definition, [candidate], allowed_kinds=allowed_kinds)
    return bool(verdict["matched"])


def diff_definitions(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> list[dict[str, Any]]:
    """人类可读的字段差异，供预览与审核。"""
    old = {} if old is None else normalize_definition(old)
    new = normalize_definition(new)
    changes = []
    for key in ("name", "aliases", "definition", "include_when", "exclude_when",
                "positive_examples", "negative_examples", "retrieval_terms", "match", "semantic", "connections"):
        if old.get(key) != new.get(key):
            changes.append({"field": key, "from": old.get(key), "to": new.get(key)})
    return changes
