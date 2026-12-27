"""search.timed_classifications - bounded timed branch for member/episode manual refs."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from ..ontology import classification_rules as rules
from ..ontology import timed_evidence
from .candidate import RecallCandidate, RecallChannel, object_identity
from .tokenizer import tokens as text_tokens

TIMED_KINDS = ("member", "episode")
MAX_TIMED_SNIPPET_CHARS = 1000
TYPE_BATCH_SIZE = 256


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def window_problem(need: Any, before_ms: Any) -> str:
    tf = getattr(need, "time_from_ms", None)
    tt = getattr(need, "time_to_ms", None)
    if not _is_int(tf) or not _is_int(tt):
        return "timed_window_missing"
    if int(tf) < 0 or int(tt) < int(tf):
        return "timed_window_invalid"
    if not _is_int(before_ms) or int(before_ms) <= int(tf):
        return "timed_before_invalid"
    return ""


def manual_refs(definition: Mapping[str, Any]) -> tuple[list[tuple[int, int]], set[int]]:
    match = definition.get("match") or {}
    refs: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for item in match.get("include_refs") or []:
        if not isinstance(item, Mapping):
            continue
        oid, ver = item.get("object_id"), item.get("version")
        if not _is_int(oid) or not _is_int(ver) or oid <= 0 or ver <= 0:
            continue
        pair = (int(oid), int(ver))
        if pair not in seen:
            seen.add(pair)
            refs.append(pair)
    excluded: set[int] = set()
    for value in match.get("exclude_ids") or []:
        if _is_int(value) and value > 0:
            excluded.add(int(value))
    return refs, excluded


def static_rules_reachable(definition: Mapping[str, Any]) -> bool:
    """Pure rule check; ID-based static reachability comes from the batched type cache."""
    match = definition.get("match") or {}
    kinds = set(match.get("kinds") or [])
    runtime = set(rules.RUNTIME_KINDS)
    if kinds:
        return bool(kinds & runtime)
    return any(match.get(key) for key in ("domains", "categories", "any", "all"))


def resolve_include_types(world: Any, scope_set: Any, refs: Sequence[tuple[int, int]], budget: Any) -> dict[int, str | None]:
    """Bounded batched readable-scope pre-screen: only id+type, cached across classes."""
    cache = getattr(budget, "type_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            budget.type_cache = cache
        except Exception:
            pass
    try:
        readable = tuple(sorted({int(x) for x in scope_set.readable_ids()}))
    except Exception:
        readable = ()
    resolved: dict[int, str | None] = {}
    pending: list[int] = []
    seen: set[int] = set()
    for oid, _ver in refs:
        if oid in seen:
            continue
        seen.add(oid)
        if oid in cache:
            try:
                budget.type_cache_hits += 1
            except Exception:
                pass
            resolved[oid] = cache[oid]
        else:
            pending.append(oid)
    if pending and not readable:
        for oid in pending:
            cache[oid] = None
            resolved[oid] = None
        pending = []
    for start in range(0, len(pending), TYPE_BATCH_SIZE):
        chunk = pending[start:start + TYPE_BATCH_SIZE]
        marks = ",".join("?" for _ in chunk)
        scope_marks = ",".join("?" for _ in readable)
        rows = world.execute(
            "SELECT id,object_type FROM objects WHERE id IN (" + marks + ") AND scope_id IN (" + scope_marks + ")",
            chunk + list(readable),
        ).fetchall()
        try:
            budget.type_query_count += 1
        except Exception:
            pass
        found = {int(row[0]): str(row[1]) for row in rows}
        for oid in chunk:
            cache[oid] = found.get(oid)
            resolved[oid] = cache[oid]
    return resolved


def _need_terms(need: Any, local_plan: Any) -> set[str]:
    terms: set[str] = set()
    for text in (getattr(need, "question", ""), getattr(need, "subject", ""),
                 getattr(local_plan, "standalone_query", "")):
        if not isinstance(text, str):
            continue
        for token in text_tokens(text):
            if len(token) >= 2:
                terms.add(token)
    return terms


def _stamp(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def auxiliary_for_ref(world: Any, snapshot: Mapping[str, Any], scope_set: Any, need: Any,
                      entry: Mapping[str, Any], class_ref: Mapping[str, int], local_plan: Any,
                      *, before_ms: int, budget: Any, object_cap: int, add_cap: int,
                      question: str = "", refs: Sequence[tuple[int, int, str]] | None = None,
                      lookup_cap: int | None = None) -> tuple[list[RecallCandidate], dict[str, Any], dict[str, Any]]:
    diag: dict[str, Any] = {"checked": 0, "new_objects": 0, "added": 0, "lookups": 0,
                            "reasons": [], "selected": []}
    problem = window_problem(need, before_ms)
    if problem:
        diag["reasons"].append(problem)
        return [], diag, {}
    known = None
    if str(snapshot.get("mode") or "current") == "as_of":
        known = snapshot.get("as_of_ms")
        if not _is_int(known) or known <= 0:
            diag["reasons"].append("timed_as_of_unavailable")
            return [], diag, {}
    if refs is None:
        definition = entry.get("definition") or {}
        raw_refs, excluded = manual_refs(definition)
        effective = [(oid, ver) for oid, ver in raw_refs if oid not in excluded]
        if not effective:
            diag["reasons"].append("timed_excluded" if excluded and raw_refs else "timed_no_manual_refs")
            return [], diag, {}
        resolved = resolve_include_types(world, scope_set, effective, budget)
        refs = [(oid, ver, str(resolved[oid])) for oid, ver in effective
                if resolved.get(oid) in TIMED_KINDS]
        if not refs:
            diag["reasons"].append("timed_no_timed_refs")
            return [], diag, {}
    else:
        refs = list(refs)
    if lookup_cap is None:
        lookup_cap = max(0, int(budget.max_lookups) - int(budget.lookup_count))
    group = int(scope_set.group_scope_id)
    terms = _need_terms(need, local_plan)
    tf = int(getattr(need, "time_from_ms")); tt = int(getattr(need, "time_to_ms"))
    before = int(before_ms)
    cid, ver = int(class_ref.get("class_id")), int(class_ref.get("version"))
    candidates: list[RecallCandidate] = []
    snapshots: dict[str, Any] = {}
    charged = 0; produced = 0
    for oid, req_ver, kind in refs:
        if produced >= max(1, int(add_cap)):
            diag["reasons"].append("timed_candidate_share_exhausted")
            break
        key = (oid, req_ver, kind, tf, tt, before, known)
        result = budget.timed_cache.get(key)
        if result is None:
            if diag["lookups"] >= max(0, int(lookup_cap)) or budget.lookup_count >= budget.max_lookups:
                diag["reasons"].append("timed_lookup_budget_exhausted")
                break
            is_new = oid not in budget.seen_objects
            if is_new and (charged >= max(1, int(object_cap)) or len(budget.seen_objects) >= int(budget.max_metadata)):
                diag["reasons"].append("timed_metadata_budget_exhausted")
                break
            if is_new:
                budget.seen_objects.add(oid); charged += 1; diag["new_objects"] += 1
            budget.lookup_count += 1
            budget.timed_collect_calls = int(getattr(budget, "timed_collect_calls", 0)) + 1
            diag["lookups"] += 1
            try:
                result = timed_evidence.collect_timed_evidence(
                    world, scope_set, object_id=oid, version=req_ver,
                    time_from_ms=tf, time_to_ms=tt, before_ms=before, known_as_of_ms=known)
            except Exception:
                diag["reasons"].append("timed_verify_failed")
                continue
            budget.timed_cache[key] = result
            diag["checked"] += 1
        if not result.get("ok"):
            reason = "timed_" + str(result.get("reason") or "rejected")
            diag["reasons"].append(reason)
            diag["selected"].append({"class_id": cid, "version": ver, "object_id": oid, "kind": kind,
                                      "matched": 0, "added": 0, "reason": reason})
            continue
        matched = []
        for ev in result.get("evidence") or []:
            text = str(ev.get("text") or "")
            hay = text.lower()
            if any(term in hay for term in terms):
                matched.append(ev)
        if not matched:
            diag["reasons"].append("timed_no_relevant_evidence")
            diag["selected"].append({"class_id": cid, "version": ver, "object_id": oid, "kind": kind,
                                      "matched": 0, "added": 0, "reason": "timed_no_relevant_evidence"})
            continue
        parts: list[str] = []
        total = 0
        for ev in matched:
            text = str(ev.get("text") or "").strip()
            if not text:
                continue
            part = "[" + _stamp(int(ev["ts_ms"])) + "] " + text
            if parts and total + len(part) + 1 > MAX_TIMED_SNIPPET_CHARS:
                break
            if not parts and len(part) > MAX_TIMED_SNIPPET_CHARS:
                part = part[:MAX_TIMED_SNIPPET_CHARS]
            parts.append(part)
            total += len(part) + 1
        if not parts:
            continue
        snippet = "\n".join(parts)
        fp = str(result["fingerprint"])
        candidate = RecallCandidate(channel=RecallChannel.ONTOLOGY,
                                    identity=object_identity(kind, oid), scope_id=group, tier="B",
                                    object_type=kind, object_id=str(oid), title="", snippet=snippet,
                                    provenance={"source_type": kind, "timed_evidence": True,
                                                "timed_fingerprint": fp})
        candidates.append(candidate)
        snapshots[fp] = {"snapshot": result, "kind": kind, "object_id": oid,
                         "version": req_ver, "identity": object_identity(kind, oid)}
        diag["selected"].append({"class_id": cid, "version": ver, "object_id": oid, "kind": kind,
                                  "matched": len(matched), "added": 1})
        produced += 1
    return candidates, diag, snapshots


def revalidate_timed_candidates(world: Any, scope_set: Any, candidates: Sequence[Any],
                                snapshots: Mapping[str, Any]) -> tuple[list[Any], list[dict[str, Any]], set[str], bool, int, int]:
    valid_fps: set[str] = set()
    invalid: list[dict[str, Any]] = []
    for fp, item in (snapshots or {}).items():
        try:
            res = timed_evidence.revalidate_timed_evidence(world, scope_set, item["snapshot"])
        except Exception as exc:
            res = {"ok": False, "reason": "recheck_failed", "cause": type(exc).__name__}
        if res.get("ok"):
            valid_fps.add(str(fp))
        else:
            invalid.append({"fingerprint": str(fp), "identity": item.get("identity"),
                            "kind": item.get("kind"), "object_id": item.get("object_id"),
                            "reason": "timed_" + str(res.get("reason") or "invalid"),
                            "cause": res.get("cause")})
    invalid_fps = {str(item["fingerprint"]) for item in invalid}
    kept: list[Any] = []
    removed = 0; affected = 0; changed = False
    for cand in candidates:
        prov = dict(getattr(cand, "provenance", {}) or {})
        fp = prov.get("timed_fingerprint")
        fp = None if fp is None else str(fp)
        if prov.get("classification_only") and prov.get("timed_evidence"):
            if fp is None or fp not in valid_fps:
                removed += 1; affected += 1; changed = True
                continue
            kept.append(cand)
            continue
        if fp is not None and fp in invalid_fps and not prov.get("classification_only"):
            changed = True; affected += 1
            for key in ("classification_refs", "base_origin", "timed_fingerprint", "timed_evidence"):
                prov.pop(key, None)
            cand = cand.model_copy(update={"provenance": prov})
        kept.append(cand)
    return kept, invalid, valid_fps, changed, removed, affected
