"""search.classifications · 已发布分类的目录、有限补查与撤回边界。

只读 world 的正式快照；不导入 curator，不读取草案，不把分类名称/数量当证据。
每条需求始终保留独立普通召回；这里只返回可追溯的额外候选，由 pipeline 合并。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..ontology import classification_registry as registry
from ..ontology import classification_rules as rules
from ..ontology import scope_policy, semantic_membership
from .candidate import RecallCandidate
from .plan import ClassRef
from .engine import RecallRequest
from .selection import select_for_need
from .tokenizer import tokens as text_tokens

INITIAL_CATALOG = 6
MAX_CATALOG = 12
MAX_REFS_PER_NEED = 3
MAX_LOOKUPS = 6
MAX_METADATA = 96
MAX_EXTRA_PER_NEED = 12
MAX_EXTRA_TOTAL = 36


def _hay(definition: Mapping[str, Any]) -> str:
    parts = [definition.get("name"), definition.get("aliases"), definition.get("definition"),
             definition.get("include_when"), definition.get("exclude_when"),
             definition.get("retrieval_terms")]
    flat: list[str] = []
    for part in parts:
        if isinstance(part, (list, tuple)):
            flat.extend(str(x) for x in part)
        elif part:
            flat.append(str(part))
    return rules.key_text("\n".join(flat))


def _score(definition: Mapping[str, Any], terms: Sequence[str]) -> int:
    hay = _hay(definition)
    name = rules.key_text(definition.get("name") or "")
    score = 0
    for term in terms:
        t = rules.key_text(term)
        if not t:
            continue
        if t in name:
            score += 20
        elif t in hay:
            score += 3
    return score


def _ordered(snapshot: Mapping[str, Any], terms: Sequence[str]) -> list[dict[str, Any]]:
    classes = list(snapshot.get("classes") or [])
    return sorted(classes, key=lambda c: (-_score(c["definition"], terms), c["class_id"]))


def initial_entries(snapshot: Mapping[str, Any], terms: Sequence[str], *,
                    limit: int = INITIAL_CATALOG, max_total: int = MAX_CATALOG) -> list[dict[str, Any]]:
    cap = min(max(1, int(limit)), max_total)
    return [{"class_id": int(c["class_id"]), "version": int(c["version"]),
             "definition": c["definition"], "score": _score(c["definition"], terms)}
            for c in _ordered(snapshot, terms)[:cap]]


def expand_entries(snapshot: Mapping[str, Any], offered: Iterable[Mapping[str, Any]],
                   queries: Sequence[str], *, max_total: int = MAX_CATALOG) -> list[dict[str, Any]]:
    seen = {(int(e["class_id"]), int(e["version"])) for e in offered}
    existing_ids = {int(e["class_id"]) for e in offered}
    room = max(0, max_total - len(offered))
    if not room:
        return []
    terms = [str(q) for q in queries if isinstance(q, str) and q.strip()]
    out: list[dict[str, Any]] = []
    for c in _ordered(snapshot, terms):
        if c["class_id"] in existing_ids:
            continue
        score = _score(c["definition"], terms)
        # 补目录必须至少和一个模型查询有词面联系；无联系时不塞满模型上下文。
        if terms and score <= 0:
            continue
        out.append({"class_id": int(c["class_id"]), "version": int(c["version"]),
                    "definition": c["definition"], "score": score})
        if len(out) >= room:
            break
    return out


def format_catalog(entries: Sequence[Mapping[str, Any]]) -> str:
    if not entries:
        return ""
    lines = ["以下仅是可选分类目录，不是事实证据，也不授予额外权限；只可按当前语境选择或不选。"]
    for entry in entries:
        d = entry["definition"]
        aliases = "、".join(d.get("aliases") or []) or "无"
        inc = (d.get("include_when") or "未填写")[:90]
        exc = (d.get("exclude_when") or "未填写")[:90]
        terms = "、".join((d.get("retrieval_terms") or [])[:8]) or "无"
        lines.append(
            f"[类 {entry['class_id']} · v{entry['version']}] {d['name']}；别称：{aliases}；"
            f"用途：{d['definition'][:140]}；纳入：{inc}；排除：{exc}；补查词：{terms}。"
        )
    return "\n".join(lines)


def offered_set(entries: Sequence[Mapping[str, Any]]) -> set[tuple[int, int]]:
    return {(int(e["class_id"]), int(e["version"])) for e in entries}


def filter_plan_refs(plan: Any, snapshot: Mapping[str, Any], offered: Iterable[Mapping[str, Any]]) -> tuple[Any, list[dict[str, Any]], dict[str, Any]]:
    """丢弃未展示/未知版本/跨快照类引用；保留普通需求与其余有效辅助。"""
    current = {(int(c["class_id"]), int(c["version"])) for c in snapshot.get("classes") or []}
    visible = {(int(e["class_id"]), int(e["version"])) for e in offered}
    if plan.needs is None:
        return plan, [], {"invalid": 0, "removed": 0}
    diagnostics: list[dict[str, Any]] = []
    changed = False
    needs = []
    for need in plan.needs:
        kept = []
        for ref in need.class_refs:
            pair = (int(ref.class_id), int(ref.version))
            if pair not in current:
                same_id = any(cid == pair[0] for cid, _ in current)
                code = "version_mismatch" if same_id else "invalid_class_ref"
                diagnostics.append({"need": need.key, "class_id": pair[0], "version": pair[1], "reason": code})
                changed = True
            elif pair not in visible:
                diagnostics.append({"need": need.key, "class_id": pair[0], "version": pair[1], "reason": "class_not_offered"})
                changed = True
            elif pair not in kept:
                kept.append(pair)
        new_refs = tuple(ClassRef(class_id=a, version=b) for a, b in kept)
        if new_refs != tuple(need.class_refs):
            changed = True
            needs.append(need.model_copy(update={"class_refs": new_refs}))
        else:
            needs.append(need)
    if changed:
        plan = plan.model_copy(update={"needs": tuple(needs)})
    return plan, diagnostics, {"invalid": len(diagnostics), "removed": len(diagnostics)}


@dataclass
class AuxiliaryBudget:
    seen_objects: set[int] = field(default_factory=set)
    lookup_count: int = 0
    added_total: int = 0
    added_by_need: dict[str, int] = field(default_factory=dict)
    max_metadata: int = MAX_METADATA
    max_lookups: int = MAX_LOOKUPS
    max_extra_per_need: int = MAX_EXTRA_PER_NEED
    max_extra_total: int = MAX_EXTRA_TOTAL
    metadata_cache: dict[int, dict[str, Any]] = field(default_factory=dict)
    metadata_order: list[int] = field(default_factory=list)
    metadata_terms_seen: set[str] = field(default_factory=set)
    metadata_ids_seen: set[int] = field(default_factory=set)
    metadata_truncated: bool = False
    metadata_slots: int = 0
    metadata_slots_left: int = 0
    extra_slots: int = 0
    extra_slots_left: int = 0
    timed_cache: dict[tuple[Any, ...], dict[str, Any]] = field(default_factory=dict)
    timed_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    type_cache: dict[int, str | None] = field(default_factory=dict)
    type_query_count: int = 0
    type_cache_hits: int = 0
    lookup_slots: int = 0
    lookup_slots_left: int = 0
    static_recall_calls: int = 0
    timed_collect_calls: int = 0

    @property
    def metadata_checked(self) -> int:
        return len(self.seen_objects)


def _mark(candidates: Sequence[Any], *, class_ref: Mapping[str, int], only: bool) -> list[Any]:
    out = []
    for cand in candidates:
        prov = dict(getattr(cand, "provenance", {}) or {})
        refs = list(prov.get("classification_refs") or [])
        if class_ref not in refs:
            refs.append(dict(class_ref))
        prov["classification_refs"] = refs
        prov["classification_only"] = bool(only)
        if hasattr(cand, "model_copy"):
            out.append(cand.model_copy(update={"provenance": prov}))
        else:
            out.append(cand)
    return out


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _candidate_object_id(cand: Any) -> int | None:
    prov = getattr(cand, "provenance", None) or {}
    oid = getattr(cand, "object_id", None)
    if oid in (None, ""):
        if prov.get("parent_type") == "object":
            oid = prov.get("parent_id")
        elif getattr(cand, "msg_uid", None) is None:
            oid = prov.get("parent_id")
    return _pos_int(oid)


def _term_weight(terms: dict[str, int], text: Any, weight: int, *, split: bool = False) -> None:
    if not isinstance(text, str):
        return
    raw = text.strip().lower()
    if raw and len(raw) <= 60:
        terms[raw] = max(terms.get(raw, 0), int(weight))
    if split:
        for token in text_tokens(raw):
            if 2 <= len(token) <= 30:
                terms[token] = max(terms.get(token, 0), max(1, int(weight) // 2))


def _add_class_terms(terms: dict[str, int], definition: Mapping[str, Any]) -> None:
    _term_weight(terms, definition.get("name"), 10, split=True)
    for alias in definition.get("aliases") or []:
        _term_weight(terms, alias, 8, split=True)
    for term in definition.get("retrieval_terms") or []:
        _term_weight(terms, term, 8, split=True)
    match = definition.get("match") or {}
    if isinstance(match, Mapping):
        for key in ("any", "all"):
            for term in match.get(key) or []:
                _term_weight(terms, term, 9, split=True)
    for key in ("definition", "include_when", "exclude_when"):
        _term_weight(terms, definition.get(key), 1, split=True)


def _collect_metadata_inputs(entry: Mapping[str, Any], need: Any, question: str,
                             base_candidates: Sequence[Any] = ()) -> tuple[list[int], list[tuple[str, int]]]:
    """从需求词、普通候选对象、当前类手选引用与类定义取得定向池输入。"""
    explicit: list[int] = []
    terms: dict[str, int] = {}
    def add_id(value: Any) -> None:
        oid = _pos_int(value)
        if oid is not None and oid not in explicit:
            explicit.append(oid)
    definition = entry.get("definition") or {}
    match = definition.get("match") or {}
    if isinstance(match, Mapping):
        excluded_ids = {int(x) for x in (match.get("exclude_ids") or []) if _pos_int(x) is not None}
        for ref in match.get("include_refs") or []:
            if isinstance(ref, Mapping):
                oid = _pos_int(ref.get("object_id"))
                if oid is not None and oid not in excluded_ids:
                    add_id(oid)
    for cand in base_candidates or ():
        oid = _candidate_object_id(cand)
        if oid is not None:
            add_id(oid)
            _term_weight(terms, getattr(cand, "title", ""), 3, split=True)
    _term_weight(terms, question, 3, split=True)
    for value in (getattr(need, "question", ""), getattr(need, "subject", ""),
                  getattr(need, "public_query", "") or ""):
        _term_weight(terms, value, 4, split=True)
    _add_class_terms(terms, definition)
    ordered = sorted(terms.items(), key=lambda kv: (-kv[1], kv[0]))[:16]
    return explicit, ordered


def _ensure_metadata_pool(world: Any, scope_set: Any, budget: AuxiliaryBudget, *,
                          object_ids: Sequence[int], terms: Sequence[tuple[str, int]],
                          as_of_ms: int | None, limit: int) -> None:
    """共享缓存/全轮 96 对象预算：只为尚未取过的引用与词面读取有界元数据。"""
    new_ids = [oid for oid in object_ids if oid not in budget.metadata_ids_seen]
    new_terms: list[tuple[str, int]] = []
    seen_terms: set[str] = set()
    for term, weight in terms:
        if term in budget.metadata_terms_seen or term in seen_terms:
            continue
        new_terms.append((term, weight)); seen_terms.add(term)
    if not new_ids and not new_terms:
        return
    remaining = budget.max_metadata - len(budget.seen_objects)
    cap = min(max(1, int(limit)), max(0, remaining))
    if cap <= 0:
        budget.metadata_truncated = True
        return
    rows, truncated = registry.targeted_candidate_metadata(
        world, scope_set, limit=cap, kinds=rules.RUNTIME_KINDS,
        object_ids=new_ids, terms=new_terms, as_of_ms=as_of_ms,
    )
    for row in rows:
        oid = int(row["id"])
        if oid not in budget.metadata_cache:
            budget.metadata_order.append(oid)
        budget.metadata_cache[oid] = row
        budget.seen_objects.add(oid)
    budget.metadata_ids_seen.update(new_ids)
    budget.metadata_terms_seen.update(seen_terms)
    if truncated:
        budget.metadata_truncated = True


_SOURCE_BINDING_KEY = secrets.token_bytes(32)


def _object_sources_state(world: Any, oid: int) -> list[dict[str, Any]] | None:
    """授权可见来源的私有绑定摘要；不向候选 provenance 写入 UID/正文。

    先只读来源元数据并按对象作用域与 scope_policy.check_source 复核消息群/共享授权，
    仅对授权通过的消息再读正文计算进程内 HMAC 摘要；未授权来源既不读正文也不计入。
    """
    try:
        obj = world.execute("SELECT scope_id FROM objects WHERE id=?", (int(oid),)).fetchone()
        if obj is None:
            return None
        obj_scope_id = int(obj["scope_id"])
        scope_row = world.execute("SELECT scope_type FROM scopes WHERE id=?", (obj_scope_id,)).fetchone()
        if scope_row is None:
            return None
        obj_scope_type = str(scope_row["scope_type"])
        authorized_groups: tuple[int, ...] = ()
        if obj_scope_type == "account":
            authorized_groups = tuple(sorted(int(r[0]) for r in world.execute(
                "SELECT ag.group_scope_id FROM account_groups ag JOIN groups g ON g.scope_id=ag.group_scope_id"
                " WHERE ag.account_scope_id=? AND ag.state='active' AND g.enabled=1",
                (obj_scope_id,),
            ).fetchall()))
        rows = world.execute(
            "SELECT os.msg_uid,os.source_role,os.sharing_approved,os.created_at,os.approved_at,"
            " msg.group_scope_id AS msg_group,msg.ts_ms AS msg_ts,msg.created_at AS msg_created"
            " FROM object_sources os LEFT JOIN messages msg ON msg.msg_uid=os.msg_uid"
            " WHERE os.object_id=? ORDER BY os.msg_uid,os.source_role", (int(oid),),
        ).fetchall()
    except Exception:
        return None
    authorized: list[Any] = []
    for row in rows:
        if row["msg_group"] is None:
            return None
        decision = scope_policy.check_source(
            obj_scope_type, obj_scope_id, int(row["msg_group"]), bool(row["sharing_approved"]), authorized_groups)
        if not decision.allowed:
            continue
        authorized.append(row)
    contents: dict[str, Any] = {}
    if authorized:
        uids = [str(row["msg_uid"]) for row in authorized]
        try:
            marks = ",".join("?" for _ in uids)
            for item in world.execute("SELECT msg_uid,content FROM messages WHERE msg_uid IN (" + marks + ")", uids).fetchall():
                contents[str(item["msg_uid"])] = item["content"]
        except Exception:
            return None
    out: list[dict[str, Any]] = []
    for row in authorized:
        uid = str(row["msg_uid"])
        content = contents.get(uid)
        if not isinstance(content, str):
            return None
        digest = hmac.new(_SOURCE_BINDING_KEY, (uid + "\0" + content).encode("utf-8"), hashlib.sha256).hexdigest()
        msg_ts = row["msg_ts"]
        out.append({"role": str(row["source_role"]), "sharing_approved": int(row["sharing_approved"]),
                    "created_ms": registry.storage_ms(row["created_at"]),
                    "approved_ms": registry.storage_ms(row["approved_at"]) if row["approved_at"] not in (None, "") else None,
                    "message_ts_ms": int(msg_ts) if isinstance(msg_ts, int) and not isinstance(msg_ts, bool) else None,
                    "message_created_ms": registry.storage_ms(row["msg_created"]),
                    "source_digest": digest})
    out.sort(key=lambda item: (str(item.get("source_digest")), str(item.get("role")), str(item.get("created_ms"))))
    return out

def _stamp_integrity(world: Any, candidates: Sequence[Any]) -> list[Any]:
    """记下入选时的对象/父项/来源版本与时间，供 L3/L4 前复核；读不到不伪造。"""
    out: list[Any] = []
    for cand in candidates:
        oid = _candidate_object_id(cand)
        if oid is None:
            out.append(cand); continue
        row = world.execute(
            "SELECT object_type,scope_id,status,version,created_at,updated_at FROM objects WHERE id=?", (oid,),
        ).fetchone()
        if row is None:
            out.append(cand); continue
        prov = dict(getattr(cand, "provenance", {}) or {})
        recorded = prov.get("source_version")
        stamp = {"object_id": oid, "object_type": str(row["object_type"]),
                 "scope_id": int(row["scope_id"]), "object_status": str(row["status"]),
                 "object_version": int(row["version"]),
                 "object_created_ms": registry.storage_ms(row["created_at"]),
                 "object_updated_ms": registry.storage_ms(row["updated_at"]),
                 "source_version": int(recorded) if isinstance(recorded, int) and not isinstance(recorded, bool) else int(row["version"]),
                 "source_type": str(prov.get("source_type") or row["object_type"]),
                 "source_updated_ms": prov.get("source_updated_ms")}
        if str(row["object_type"]) == "chapter":
            chapter = world.execute("SELECT work_object_id FROM chapters WHERE object_id=? AND scope_id=?",
                                    (oid, int(row["scope_id"]))).fetchone()
            if chapter is not None:
                pid = int(chapter["work_object_id"]); stamp["parent_id"] = pid
                prow = world.execute("SELECT version,status,scope_id,updated_at FROM objects WHERE id=?", (pid,)).fetchone()
                if prow is not None:
                    stamp["parent_version"] = int(prow["version"]); stamp["parent_status"] = str(prow["status"])
                    stamp["parent_scope_id"] = int(prow["scope_id"])
                    stamp["parent_updated_ms"] = registry.storage_ms(prow["updated_at"])
        sources = _object_sources_state(world, oid)
        stamp["sources"] = sources
        if sources is None:
            stamp["sources_unverifiable"] = True
        prov["classification_integrity"] = stamp
        out.append(cand.model_copy(update={"provenance": prov}) if hasattr(cand, "model_copy") else cand)
    return out

def auxiliary_for_need(world: Any, snapshot: Mapping[str, Any], scope_set: Any, need: Any,
                       local_plan: Any, recall_call: Callable[[Any], Any], *, before_ms: int,
                       trigger_msg_uid: str, budget: AuxiliaryBudget, plan: Any = None,
                       question: str = "", base_candidates: Sequence[Any] = (),
                       needs: Sequence[Any] | None = None, timed_before_ms: int | None = None) -> tuple[list[Any], dict[str, Any]]:
    """对一项需求的至多三个类引用做有限补查。基础候选不在此修改。"""
    from . import timed_classifications as timed_mod
    diag: dict[str, Any] = {"need": getattr(need, "key", ""), "lookups": 0, "added": 0,
                            "selected": [], "reasons": [], "metadata_checked": 0, "used": False,
                            "timed": {"checked": 0, "new_objects": 0, "added": 0, "lookups": 0, "reasons": [], "selected": []}}
    classes = {int(c["class_id"]): c for c in snapshot.get("classes") or []}
    timed_before = before_ms if timed_before_ms is None else timed_before_ms
    as_of = snapshot.get("as_of_ms") if snapshot.get("mode") == "as_of" else None
    if snapshot.get("mode") == "as_of" and (isinstance(as_of, bool) or not isinstance(as_of, int) or as_of <= 0):
        diag["reasons"].append("as_of_unavailable")
        return [], diag
    refs_list = list(getattr(need, "class_refs", ()) or ())
    if budget.metadata_slots <= 0 or budget.extra_slots <= 0 or budget.lookup_slots <= 0:
        total_refs = 0
        if needs is not None:
            total_refs = sum(len(getattr(n, "class_refs", ()) or ()) for n in needs)
        elif plan is not None and getattr(plan, "needs", None):
            total_refs = sum(len(getattr(n, "class_refs", ()) or ()) for n in plan.needs)
        total_refs = max(total_refs, len(refs_list), 1)
        if budget.metadata_slots <= 0:
            budget.metadata_slots = total_refs; budget.metadata_slots_left = total_refs
        if budget.extra_slots <= 0:
            budget.extra_slots = total_refs; budget.extra_slots_left = total_refs
        if budget.lookup_slots <= 0:
            budget.lookup_slots = total_refs; budget.lookup_slots_left = total_refs
    candidates_out: list[Any] = []
    room_need = budget.max_extra_per_need - budget.added_by_need.get(need.key, 0)
    for ref_index, ref in enumerate(refs_list):
        cid, ver = int(ref.class_id), int(ref.version)
        entry = classes.get(cid)
        if entry is None or int(entry["version"]) != ver:
            diag["reasons"].append("invalid_class_ref:" + str(cid) + ":" + str(ver))
            continue
        definition = entry["definition"]
        if room_need <= 0 or budget.added_total >= budget.max_extra_total:
            diag["reasons"].append("candidate_budget_exhausted")
            break
        if budget.lookup_count >= budget.max_lookups:
            diag["reasons"].append("lookup_budget_exhausted")
            break
        static_rules_ok = timed_mod.static_rules_reachable(definition)
        raw_refs, excluded = timed_mod.manual_refs(definition)
        effective_refs = [(oid, rver) for oid, rver in raw_refs if oid not in excluded]
        timed_problem = timed_mod.window_problem(need, timed_before)
        if timed_problem and timed_problem not in diag["timed"]["reasons"]:
            diag["timed"]["reasons"].append(timed_problem)
        timed_refs: list[tuple[int, int, str]] = []
        static_ref_possible = False
        if effective_refs:
            try:
                resolved = timed_mod.resolve_include_types(world, scope_set, effective_refs, budget)
            except Exception:
                resolved = {}
                if "timed_type_prescreen_failed" not in diag["timed"]["reasons"]:
                    diag["timed"]["reasons"].append("timed_type_prescreen_failed")
            timed_refs = [(oid, rver, str(kind)) for oid, rver in effective_refs
                          if (kind := resolved.get(oid)) in timed_mod.TIMED_KINDS]
            static_ref_possible = any(resolved.get(oid) in rules.RUNTIME_KINDS for oid, _ in effective_refs)
        static_ok = static_rules_ok or static_ref_possible
        timed_attempt = bool(timed_refs) and not timed_problem
        if not static_ok and not timed_attempt:
            if timed_problem:
                reason = timed_problem
            elif raw_refs and not effective_refs:
                reason = "timed_excluded"
            elif raw_refs and effective_refs and not timed_refs:
                reason = "timed_no_timed_refs"
            else:
                reason = "timed_no_manual_refs"
            for bucket in (diag["timed"]["reasons"], diag["reasons"]):
                if reason not in bucket:
                    bucket.append(reason)
            continue
        remaining_budget = budget.max_metadata - len(budget.seen_objects)
        slots = max(1, budget.metadata_slots_left or 1)
        if budget.metadata_slots_left > 0:
            budget.metadata_slots_left -= 1
        slots_total_left = max(1, budget.extra_slots_left or 1)
        if budget.extra_slots_left > 0:
            budget.extra_slots_left -= 1
        candidate_total_left = max(0, budget.max_extra_total - budget.added_total)
        global_add_cap = max(1, candidate_total_left // slots_total_left) if candidate_total_left > 0 else 0
        valid_remaining = sum(1 for other in refs_list[ref_index:]
                              if classes.get(int(other.class_id)) is not None
                              and int(classes[int(other.class_id)]["version"]) == int(other.version))
        need_add_cap = max(1, room_need // max(1, valid_remaining))
        add_cap = max(1, min(room_need, global_add_cap or 1, need_add_cap, max(1, candidate_total_left)))
        remaining_budget_before = max(0, budget.max_metadata - len(budget.seen_objects))
        ref_metadata_share = (max(1, (remaining_budget_before + slots - 1) // slots)
                              if remaining_budget_before > 0 else 0)
        pending_refs = max(1, budget.lookup_slots_left or 1)
        if budget.lookup_slots_left > 0:
            budget.lookup_slots_left -= 1
        remaining_lookup = max(0, budget.max_lookups - budget.lookup_count)
        ref_lookup_cap = 0 if remaining_lookup <= 0 else max(1, remaining_lookup // pending_refs)
        used_ref_lookups = 0
        static_lookup_reserve = 1 if (static_ok and timed_attempt and ref_lookup_cap >= 1) else 0
        timed_lookup_cap = max(0, ref_lookup_cap - static_lookup_reserve) if timed_attempt else 0
        timed_added = 0
        timed_new_objects = 0
        if timed_attempt:
            if static_ok:
                timed_object_cap = max(1, ref_metadata_share // 2) if ref_metadata_share > 0 else 0
                timed_add_cap = max(1, add_cap // 2)
            else:
                timed_object_cap = ref_metadata_share
                timed_add_cap = add_cap
            try:
                timed_candidates, timed_diag, timed_snaps = timed_mod.auxiliary_for_ref(
                    world, snapshot, scope_set, need, entry, {"class_id": cid, "version": ver},
                    local_plan, before_ms=timed_before, budget=budget,
                    object_cap=timed_object_cap, add_cap=timed_add_cap, question=question,
                    refs=timed_refs, lookup_cap=timed_lookup_cap)
            except Exception as exc:  # noqa: BLE001 - timed branch failure only drops timed aux
                timed_candidates, timed_snaps = [], {}
                timed_diag = {"checked": 0, "new_objects": 0, "added": 0, "lookups": 0,
                              "reasons": ["timed_branch_failed:" + type(exc).__name__], "selected": []}
            timed_new_objects = int(timed_diag.get("new_objects", 0))
            used_ref_lookups += int(timed_diag.get("lookups", 0))
            diag["lookups"] += int(timed_diag.get("lookups", 0))
            diag["timed"]["lookups"] = int(diag["timed"].get("lookups", 0)) + int(timed_diag.get("lookups", 0))
            diag["timed"]["checked"] += int(timed_diag.get("checked", 0))
            diag["timed"]["new_objects"] += timed_new_objects
            for reason in timed_diag.get("reasons", []):
                if reason not in diag["timed"]["reasons"]:
                    diag["timed"]["reasons"].append(reason)
                if not static_ok and reason not in diag["reasons"]:
                    diag["reasons"].append(reason)
            diag["timed"]["selected"].extend(timed_diag.get("selected", []))
            existing_timed = {getattr(c, "identity", None) for c in candidates_out}
            ref_obj_t = {"class_id": cid, "version": ver}
            for cand in timed_candidates:
                ident = getattr(cand, "identity", None)
                if ident in existing_timed:
                    for i, old in enumerate(candidates_out):
                        if getattr(old, "identity", None) != ident:
                            continue
                        p = dict(old.provenance)
                        refs = list(p.get("classification_refs") or [])
                        if ref_obj_t not in refs:
                            refs.append(ref_obj_t)
                        p["classification_refs"] = refs
                        candidates_out[i] = old.model_copy(update={"provenance": p})
                    continue
                if timed_added >= timed_add_cap or room_need - timed_added <= 0 or budget.added_total + timed_added >= budget.max_extra_total:
                    if "timed_candidate_budget_exhausted" not in diag["timed"]["reasons"]:
                        diag["timed"]["reasons"].append("timed_candidate_budget_exhausted")
                    break
                marked = _mark([cand], class_ref=ref_obj_t, only=True)[0]
                existing_timed.add(ident)
                candidates_out.append(marked)
                timed_added += 1
                fp = marked.provenance.get("timed_fingerprint")
                snap = timed_snaps.get(str(fp)) if fp is not None else None
                if snap is not None:
                    budget.timed_snapshots[str(fp)] = snap
            if timed_added:
                budget.added_by_need[need.key] = budget.added_by_need.get(need.key, 0) + timed_added
                budget.added_total += timed_added
                diag["added"] += timed_added
                diag["timed"]["added"] += timed_added
                diag["used"] = True
                room_need -= timed_added
        diag["metadata_checked"] = budget.metadata_checked
        if not static_ok:
            continue
        remaining_add_cap = max(0, add_cap - timed_added)
        if remaining_add_cap <= 0:
            continue
        remaining_budget = max(0, budget.max_metadata - len(budget.seen_objects))
        explicit, terms = _collect_metadata_inputs(entry, need, question, base_candidates)
        try:
            static_metadata_room = max(0, ref_metadata_share - timed_new_objects)
            share_limit = min(remaining_budget, static_metadata_room)
            if share_limit > 0:
                _ensure_metadata_pool(world, scope_set, budget, object_ids=explicit, terms=terms,
                                      as_of_ms=as_of, limit=share_limit)
        except Exception as exc:  # noqa: BLE001 - 元数据异常只影响辅助
            diag["reasons"].append("aux_metadata_failed:" + type(exc).__name__)
            diag["metadata_checked"] = budget.metadata_checked
            continue
        if not budget.metadata_cache and remaining_budget <= 0:
            diag["reasons"].append("metadata_budget_exhausted")
            break
        if budget.metadata_truncated and "metadata_budget_truncated" not in diag["reasons"]:
            diag["reasons"].append("metadata_budget_truncated")
        pool = [budget.metadata_cache[oid] for oid in budget.metadata_order if oid in budget.metadata_cache]
        try:
            verdict = semantic_membership.evaluate(world, scope_set, entry["definition"], pool)
        except Exception as exc:  # noqa: BLE001 - 规则异常只影响该辅助
            diag["reasons"].append("aux_rules_failed:" + type(exc).__name__)
            diag["metadata_checked"] = budget.metadata_checked
            continue
        diag["metadata_checked"] = budget.metadata_checked
        stale = verdict.get("stale_refs") or []
        if stale:
            diag["stale_refs"] = stale[:12]
        ids = [int(m["object_id"]) for m in verdict["matched"]]
        if not ids:
            diag["reasons"].append("empty_class:" + str(cid) + ":v" + str(ver))
            diag["selected"].append({"class_id": cid, "version": ver, "matched": 0, "added": 0})
            continue
        if budget.lookup_count >= budget.max_lookups or used_ref_lookups >= ref_lookup_cap:
            diag["reasons"].append("lookup_budget_exhausted" if budget.lookup_count >= budget.max_lookups else "lookup_share_exhausted")
            continue
        try:
            entry_def = entry["definition"]
            extra_terms = [str(x) for x in (entry_def.get("retrieval_terms") or [])][:12]
            if not extra_terms:
                extra_terms = [entry_def.get("name", ""), *list(entry_def.get("aliases") or [])[:4]]
            aux_query = (str(local_plan.standalone_query or "") + " " + " ".join(t for t in extra_terms if t)).strip()[:500]
            aux_plan = local_plan.model_copy(update={"standalone_query": aux_query or local_plan.standalone_query})
            limit_total = max(1, min(remaining_add_cap, budget.max_extra_total - budget.added_total))
            request = RecallRequest(
                plan=aux_plan, scope_set=scope_set, group_scope_id=int(snapshot["group_scope_id"]),
                before_ms=before_ms, trigger_msg_uid=trigger_msg_uid, catalogue_ids=tuple(ids),
                limits={"total": limit_total,
                        "fts": min(limit_total, 12), "snippet_chars": 160,
                        "ontology": 1, "vector": 1, "episode": 1},
            )
            budget.lookup_count += 1
            budget.static_recall_calls += 1
            used_ref_lookups += 1
            diag["lookups"] += 1
            result = recall_call(request)
            raw = list(getattr(result, "candidates", []) or [])
            notes = dict(getattr(result, "notes", {}) or {})
            if notes.get("fatal") or notes.get("channel_error"):
                diag["reasons"].append("aux_recall_partial:" + str(cid))
            raw = _stamp_integrity(world, raw)
        except Exception as exc:  # noqa: BLE001 - 辅助失败不得拖垮基础
            diag["reasons"].append("aux_recall_failed:" + type(exc).__name__)
            continue
        ref_obj = {"class_id": cid, "version": ver}
        # 与普通候选相同的相关性筛选；被筛掉的不冒充最终证据。
        if raw and all(isinstance(c, RecallCandidate) for c in raw):
            before = len(raw)
            raw = select_for_need(need, raw, audit=diag)
            if before != len(raw):
                diag["selection_removed"] = before - len(raw)
        raw = _mark(raw, class_ref=ref_obj, only=True)
        # 同一辅助候选来自多个类时只增加一次，保留全部类版本依据。
        existing = {getattr(c, "identity", None) for c in candidates_out}
        added = 0
        for cand in raw:
            ident = getattr(cand, "identity", None)
            if ident in existing:
                for i, old in enumerate(candidates_out):
                    if getattr(old, "identity", None) != ident:
                        continue
                    p = dict(old.provenance)
                    refs = list(p.get("classification_refs") or [])
                    if ref_obj not in refs:
                        refs.append(ref_obj)
                    p["classification_refs"] = refs
                    candidates_out[i] = old.model_copy(update={"provenance": p})
                continue
            if added >= remaining_add_cap or room_need - added <= 0 or budget.added_total + added >= budget.max_extra_total:
                break
            existing.add(ident); candidates_out.append(cand); added += 1
        budget.added_by_need[need.key] = budget.added_by_need.get(need.key, 0) + added
        budget.added_total += added; diag["added"] += added
        diag["used"] = diag["used"] or bool(raw)
        diag["selected"].append({"class_id": cid, "version": ver, "matched": len(ids), "added": added})
        room_need -= added
    return candidates_out, diag


def merge_with_base(base: Sequence[Any], auxiliary: Sequence[Any]) -> list[Any]:
    """普通候选优先保留；辅助若撞同身份只补来源标签，不重复放正文。"""
    out = list(base)
    by_identity = {getattr(c, "identity", None): i for i, c in enumerate(out)}
    for cand in auxiliary:
        ident = getattr(cand, "identity", None)
        if ident in by_identity:
            i = by_identity[ident]
            old = out[i]; p = dict(old.provenance)
            refs = list(p.get("classification_refs") or [])
            for ref in cand.provenance.get("classification_refs", []):
                if ref not in refs:
                    refs.append(ref)
            p["classification_refs"] = refs
            p["base_origin"] = True
            for key in ("timed_evidence", "timed_fingerprint"):
                if key in cand.provenance and key not in p:
                    p[key] = cand.provenance[key]
            out[i] = old.model_copy(update={"provenance": p})
        else:
            by_identity[ident] = len(out)
            out.append(cand)
    return out


def remove_classification_only(candidates: Sequence[Any]) -> list[Any]:
    """撤回时只丢仅由分类带入的候选；普通来源永远保留（即使曾被类同时命中）。"""
    out = []
    for cand in candidates:
        prov = dict(getattr(cand, "provenance", {}) or {})
        if prov.get("classification_only"):
            continue
        if any(key in prov for key in ("classification_refs", "base_origin", "timed_evidence", "timed_fingerprint")):
            for key in ("classification_refs", "base_origin", "timed_evidence", "timed_fingerprint"):
                prov.pop(key, None)
            cand = cand.model_copy(update={"provenance": prov})
        out.append(cand)
    return out


def snapshot_still_current(world: Any, snapshot: Mapping[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """重验权限绑定、正式类版本与开关；as_of 快照只在同一截止时点重读，不与当前混用。"""
    mode = str(snapshot.get("mode") or "current")
    try:
        if mode == "as_of":
            fresh = registry.runtime_snapshot_as_of(
                world, int(snapshot["account_scope_id"]), int(snapshot["group_scope_id"]), snapshot.get("as_of_ms"))
        else:
            fresh = registry.runtime_snapshot(world, int(snapshot["account_scope_id"]), int(snapshot["group_scope_id"]))
    except Exception:
        return False, None
    if not fresh.get("available") or not fresh.get("enabled") or fresh.get("fingerprint") != snapshot.get("fingerprint"):
        return False, fresh if fresh.get("available") else None
    return True, fresh


def _invalid_aux_reason(world: Any, scope_set: Any, cand: Any, as_of_ms: int | None) -> str | None:
    """L3/L4 前复核辅助证据的对象/来源版本、父项、权限可见性与历史时点证明。"""
    if scope_set is None:
        return "scope_unavailable"
    try:
        readable = {int(x) for x in scope_set.readable_ids()}
    except Exception:
        return "scope_unavailable"
    prov = getattr(cand, "provenance", None) or {}
    raw_stamp = prov.get("classification_integrity")
    if not isinstance(raw_stamp, Mapping) or not raw_stamp:
        return "missing_integrity_stamp"
    stamp = raw_stamp
    oid = _candidate_object_id(cand) or _pos_int(stamp.get("object_id"))
    if oid is None:
        return "missing_object_id"
    recorded = prov.get("source_version")
    if isinstance(recorded, bool) or not isinstance(recorded, int):
        recorded = stamp.get("source_version")
    if isinstance(recorded, bool) or not isinstance(recorded, int):
        return "missing_source_version"
    row = world.execute(
        "SELECT object_type,scope_id,status,version,created_at,updated_at FROM objects WHERE id=?", (oid,),
    ).fetchone()
    if row is None:
        return "object_missing"
    if str(row["status"]) != "active":
        return "object_archived"
    if int(row["scope_id"]) not in readable:
        return "object_not_visible"
    if int(row["version"]) != int(recorded):
        return "source_version_changed"
    stamped_version = stamp.get("object_version")
    if isinstance(stamped_version, int) and not isinstance(stamped_version, bool) and int(row["version"]) != stamped_version:
        return "object_version_changed"
    stamped_updated = stamp.get("object_updated_ms")
    if isinstance(stamped_updated, int) and not isinstance(stamped_updated, bool):
        current_updated = registry.storage_ms(row["updated_at"])
        if current_updated != stamped_updated:
            return "object_updated_since_selection"
    if prov.get("source_type") and str(prov["source_type"]) != str(row["object_type"]):
        return "source_type_changed"
    if getattr(cand, "object_type", None) and str(cand.object_type) != str(row["object_type"]):
        return "object_type_changed"
    if stamp.get("sources_unverifiable"):
        return "source_binding_unverifiable"
    if "sources" in stamp:
        current_sources = _object_sources_state(world, oid)
        if current_sources is None:
            return "source_binding_unverifiable"
        if current_sources != stamp.get("sources"):
            return "source_binding_changed"
    if as_of_ms is not None:
        created = registry.storage_ms(row["created_at"]); updated = registry.storage_ms(row["updated_at"])
        if created is None or updated is None or created > as_of_ms or updated > as_of_ms:
            return "object_not_known_as_of"
        if isinstance(stamp.get("object_updated_ms"), int) and stamp["object_updated_ms"] > as_of_ms:
            return "object_not_known_as_of"
        src_updated = prov.get("source_updated_ms")
        if isinstance(src_updated, int) and not isinstance(src_updated, bool) and src_updated > as_of_ms:
            return "source_not_known_as_of"
        for source in stamp.get("sources") or []:
            if not isinstance(source, Mapping):
                return "source_not_known_as_of"
            if source.get("created_ms") is None or source["created_ms"] > as_of_ms:
                return "source_not_known_as_of"
            approved = source.get("approved_ms")
            if approved is not None and approved > as_of_ms:
                return "source_not_known_as_of"
            if source.get("message_created_ms") is None or source["message_created_ms"] > as_of_ms:
                return "source_not_known_as_of"
            if source.get("message_ts_ms") is None or source["message_ts_ms"] > as_of_ms:
                return "source_not_known_as_of"
            if not isinstance(source.get("source_digest"), str):
                return "source_not_known_as_of"
    is_chapter = str(row["object_type"]) == "chapter" or getattr(cand, "object_type", None) == "chapter"
    if is_chapter or stamp.get("parent_id") is not None:
        chapter = world.execute("SELECT work_object_id FROM chapters WHERE object_id=? AND scope_id=?",
                                (oid, int(row["scope_id"]))).fetchone()
        if chapter is None:
            return "parent_missing"
        parent_id = int(chapter["work_object_id"])
        expected = _pos_int(stamp.get("parent_id")) or _pos_int(prov.get("work_object_id"))
        if expected is not None and expected != parent_id:
            return "parent_changed"
        prow = world.execute("SELECT status,scope_id,version,created_at,updated_at FROM objects WHERE id=?",
                             (parent_id,)).fetchone()
        if prow is None:
            return "parent_missing"
        if str(prow["status"]) != "active":
            return "parent_archived"
        if int(prow["scope_id"]) not in readable:
            return "parent_not_visible"
        expected_ver = stamp.get("parent_version")
        if isinstance(expected_ver, int) and not isinstance(expected_ver, bool) and int(prow["version"]) != expected_ver:
            return "parent_version_changed"
        stamped_parent_updated = stamp.get("parent_updated_ms")
        if isinstance(stamped_parent_updated, int) and not isinstance(stamped_parent_updated, bool):
            if registry.storage_ms(prow["updated_at"]) != stamped_parent_updated:
                return "parent_updated_since_selection"
        if as_of_ms is not None:
            pc = registry.storage_ms(prow["created_at"]); pu = registry.storage_ms(prow["updated_at"])
            if pc is None or pu is None or pc > as_of_ms or pu > as_of_ms:
                return "parent_not_known_as_of"
            if isinstance(stamp.get("parent_updated_ms"), int) and stamp["parent_updated_ms"] > as_of_ms:
                return "parent_not_known_as_of"
    return None


def prune_invalid_auxiliary(world: Any, scope_set: Any, snapshot: Mapping[str, Any],
                            candidates: Sequence[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """只剔除失效的仅分类辅助；基础来源/同源基础候选保留，变化后由调用方按剩余材料重编译。"""
    as_of_ms = snapshot.get("as_of_ms") if snapshot.get("mode") == "as_of" else None
    kept: list[Any] = []
    invalid: list[dict[str, Any]] = []
    for cand in candidates:
        prov = getattr(cand, "provenance", None) or {}
        if not prov.get("classification_only") or prov.get("timed_evidence"):
            kept.append(cand)
            continue
        try:
            reason = _invalid_aux_reason(world, scope_set, cand, as_of_ms)
        except Exception as exc:  # noqa: BLE001 - 不可复核的辅助不得继续使用
            reason = "recheck_failed:" + type(exc).__name__
        if reason is None:
            kept.append(cand)
        else:
            invalid.append({"identity": getattr(cand, "identity", None),
                            "object_id": _candidate_object_id(cand),
                            "reason": reason,
                            "classification_refs": list(prov.get("classification_refs") or [])})
    return kept, invalid
