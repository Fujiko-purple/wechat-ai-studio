"""Bound, human-reviewed changes to explicit links between two active objects in one group."""

from __future__ import annotations

import json
import re

from ..core.logging import credentials, public_text, redact_contacts
from ..storage.schema_world import utc_now_iso
from . import audit, classification_registry, classification_rules, draft_policy, proposals, repo, scope_policy
from . import semantic_membership
from .draft_policy import digest

MARKER = "relation_change"
PREFIX = "relation-change:v1:"
_NOTE = "studio-predicate-v1:"
_IMPACT_LIMIT = 20
_FIELDS = {
    "entity": ("canonical_name", "summary", "detail"),
    "meme": ("term", "meaning", "usage_context", "origin_summary"),
    "work": ("title", "overview", "worldview_summary"),
    "chapter": ("title", "content", "chapter_summary"),
    "record": ("title", "summary"),
}
_COMMON = {"mode", "src_object_id", "dst_object_id", "src_version", "dst_version", "rationale"}
_PREDICATE = re.compile(r"[\u3400-\u9fff]{1,24}")


class RelationError(ValueError):
    def __init__(self, message, code="invalid_relation", status=400):
        super().__init__(message)
        self.code, self.status = code, status


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _redact(text):
    return redact_contacts(public_text(text, credentials()))


def _text(text, limit, *, optional=False, literal=False):
    if (not isinstance(text, str) or len(text) > limit or text != text.strip()
            or not optional and not text
            or not literal and re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", text)
            or _redact(text) != text):
        raise RelationError(f"请核对文字内容，限 {limit} 字，不含联系方式、地址、密钥或控制符。")
    return text


def _positive(value):
    if type(value) is not int or not 0 < value < 2**53:
        raise RelationError("对象、版本和关系编号必须是正整数。")
    return value


def _encode(predicate, note):
    if not predicate and not note.startswith(_NOTE):
        return note
    return _NOTE + _dumps([predicate, note])


def parse_note(text):
    """Decode only our canonical form. Older notes including malformed prefixes remain verbatim."""
    if not isinstance(text, str):
        return dict(predicate="", note="")
    if text.startswith(_NOTE):
        try:
            pair = json.loads(text[len(_NOTE):])
            if (isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) for v in pair)
                    and (not pair[0] or _PREDICATE.fullmatch(pair[0])) and _encode(*pair) == text):
                return dict(predicate=pair[0], note=pair[1])
        except (RecursionError, ValueError):
            pass
    return dict(predicate="", note=text)


def _identity(conn, scope):
    if not isinstance(scope, scope_policy.ScopeSet):
        raise RelationError("请确认当前账号和群。", "scope_denied", 403)
    account, group = _positive(scope.account_scope_id), _positive(scope.group_scope_id)
    row = conn.execute(
        "SELECT a.enabled,g.enabled,ag.state,a.account_id,a.subject_wxid,g.wx_group_id,ag.version "
        "FROM account_groups ag JOIN accounts a ON a.scope_id=ag.account_scope_id "
        "JOIN groups g ON g.scope_id=ag.group_scope_id WHERE a.scope_id=? AND g.scope_id=? "
        "AND EXISTS (SELECT 1 FROM scopes WHERE scope_type='global' AND id=?)",
        (account, group, _positive(scope.global_scope_id)),
    ).fetchone()
    if not row or not scope_policy.check_account_group(*row[:3]).allowed:
        raise RelationError("当前账号与群授权已失效。", "scope_denied", 403)
    return digest([account, group, *row])


def _object(conn, scope, oid, version):
    row = conn.execute("SELECT object_type,version FROM objects WHERE id=? AND scope_id=? AND status='active'",
                       (oid, scope.group_scope_id)).fetchone()
    if not row:
        raise RelationError("关系两端必须是本群可见的有效知识，不支持成员和对话事件。", "scope_denied", 403)
    kind = row[0]
    if kind not in _FIELDS:
        raise RelationError("仅支持实体、群梗、作品、章节和通用记录，不能用于成员或对话事件。")
    if row[1] != version:
        raise RelationError("关系端点版本已变化，请重新核对两端，其他关系的变更也会更新版本。",
                            "version_conflict", 409)
    obj = repo.get_object(conn, oid, scope_set=scope)
    if obj.get("object_id") != oid:
        raise RelationError("对象缺少对应的知识内容。", "incomplete_object", 409)
    if kind == "chapter" and not conn.execute(
            "SELECT 1 FROM objects WHERE id=? AND object_type='work' AND scope_id=? AND status='active'",
            (obj["work_object_id"], scope.group_scope_id)).fetchone():
        raise RelationError("无法核对所属作品，不能修改章节关系。", "scope_denied", 403)
    return obj


def _head(obj):
    kind = obj["object_type"]
    name = str(obj.get(_FIELDS[kind][0]) or f"#{obj['id']}")
    return dict(id=obj["id"], kind=kind, name=_redact(name)[:120], version=obj["version"])


def _checked_quotes(rows, objects):
    if not isinstance(rows, list) or len(rows) not in (0, 2):
        raise RelationError("引用知识内容时，请为两端各提供一条原文。")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"object_id", "field", "quote"}:
            raise RelationError("每条引文仅填写对象编号、字段和原句。")
        oid, field, quote = _positive(row["object_id"]), row["field"], _text(row["quote"], 160, literal=True)
        if not semantic_membership.substantive_quote(quote):
            raise RelationError("引文须包含可见文字、数字或符号，不能仅有标点或夹带控制字符。")
        obj = objects.get(oid)
        if not obj or oid in result or field not in _FIELDS[obj["object_type"]]:
            raise RelationError("请从关系两端各自的正文或名称字段选择一条引文。")
        if quote not in (obj.get(field) or ""):
            raise RelationError("知识引文与当前字段不符，请重新核对。", "evidence_changed", 409)
        result[oid] = dict(object_id=oid, field=field, quote=quote)
    return list(result.values())


def _evidence(conn, group, uids):
    if not isinstance(uids, list):
        raise RelationError("消息依据必须是本群消息编号列表。")
    if not uids:
        return []
    try:
        items = draft_policy._evidence(conn, group, uids)
    except draft_policy.DraftError as exc:
        raise RelationError(str(exc), exc.code, 409) from exc
    return [dict(msg_uid=row["msg_uid"], evidence_role=proposals.DEFAULT_EVIDENCE_ROLE,
                 source_order=i, excerpt=_redact(row["content"])[:proposals.EXCERPT_MAX_CHARS],
                 stamp=digest(dict(row))) for i, row in enumerate(items)]


def _inspect(conn, scope, request):
    identity = _identity(conn, scope)
    if not isinstance(request, dict) or request.get("mode") not in ("add", "edit", "remove"):
        raise RelationError("请选择新增、修订或撤下关系。")
    mode = request["mode"]
    required = _COMMON | ({"link_id"} if mode != "add" else set())
    optional = {"quotes", "evidence_msg_uids"}
    if mode != "remove":
        required = required | {"relation"}
        optional.update(("predicate", "note"))
    if required - request.keys() or request.keys() - required - optional:
        raise RelationError("关系变更字段不完整或含未授权字段。")
    src, dst = _positive(request["src_object_id"]), _positive(request["dst_object_id"])
    if src == dst:
        raise RelationError("关系两端必须是不同的知识。")
    a = _object(conn, scope, src, _positive(request["src_version"]))
    b = _object(conn, scope, dst, _positive(request["dst_version"]))
    rationale = _text(request["rationale"], 1000)
    quotes = _checked_quotes(request.get("quotes", []), {src: a, dst: b})
    evidence = _evidence(conn, scope.group_scope_id, request.get("evidence_msg_uids", []))
    if not quotes and not evidence:
        raise RelationError("请提供两端知识引文或本群的直接消息依据。", "evidence_missing")
    ident = old = before = after = None
    if mode != "add":
        ident = _positive(request["link_id"])
        old = conn.execute("SELECT * FROM links WHERE id=? AND src_object_id=? AND dst_object_id=?",
                           (ident, src, dst)).fetchone()
        if not old:
            raise RelationError("原关系已变化或方向不匹配，请重新核对。", "link_conflict", 409)
        old = dict(old)
        if old["relation"] == "belongs_to" and a.get("work_object_id") == dst:
            raise RelationError("章节归属由作品结构管理，不能通过此处修订或撤下。")
        decoded = parse_note(old["note"])
        before = dict(id=ident, src_object_id=src, dst_object_id=dst, relation=old["relation"],
                      predicate=decoded["predicate"], note=_redact(decoded["note"]))
    if mode != "remove":
        relation = request["relation"]
        predicate = _text(request.get("predicate", ""), 24, optional=True)
        explanation = _text(request.get("note", ""), 400, optional=True)
        if relation not in proposals.LINK_RELATIONS or predicate and not _PREDICATE.fullmatch(predicate):
            raise RelationError("请使用已有基础关系，语义名称可附 1 到 24 个汉字。")
        if relation == "belongs_to" and a.get("work_object_id") == dst:
            raise RelationError("章节归属由作品结构管理，请勿重复添加。")
        if conn.execute(
                "SELECT 1 FROM links WHERE src_object_id=? AND relation=? AND dst_object_id=? AND id<>?",
                (src, relation, dst, ident or 0)).fetchone():
            raise RelationError("已存在同方向、同类型的关系。", "link_conflict", 409)
        after = dict(id=ident, src_object_id=src, dst_object_id=dst, relation=relation,
                     predicate=predicate, note=explanation)
        if before == after:
            raise RelationError("关系没有变化。")
    preview = dict(mode=mode, source=_head(a), target=_head(b), before=before, after=after,
                   rationale=rationale, quotes=quotes, evidence_count=len(evidence))
    preview["fingerprint"] = digest([PREFIX, identity, a, b, old, preview, evidence])
    return preview, evidence


def _pending_relations(conn, scope, ids, skip):
    """Report only live siblings. No neighbouring title, rationale or evidence leaves this query."""
    identity = _identity(conn, scope)
    rows = conn.execute(
        """SELECT p.id,p.target_object_id,p.run_id,p.idempotency_key,p.diff_json,p.payload_json,dst.id AS dst
           FROM proposals p JOIN objects src ON src.id=p.target_object_id
           JOIN objects dst ON dst.id=CASE WHEN json_valid(p.diff_json)
             THEN json_extract(p.diff_json,'$.relation_change.target.id') END
           WHERE p.review_status='pending' AND p.action_type IN ('add_link','remove_link')
             AND p.id<>? AND src.scope_id=? AND dst.scope_id=src.scope_id
             AND src.status='active' AND dst.status='active' AND src.version=p.base_version
             AND (src.id IN (?,?) OR dst.id IN (?,?))
             AND CASE WHEN json_valid(p.diff_json) THEN
                  json_extract(p.diff_json,'$.relation_change.target.version')=dst.version AND
                  json_extract(p.diff_json,'$.relation_change.account')=? AND
                  json_extract(p.diff_json,'$.relation_change.group')=? END
           ORDER BY p.id""",
        (skip, scope.group_scope_id, *ids, *ids, scope.account_scope_id, scope.group_scope_id),
    )
    for row in rows:
        try:
            meta = json.loads(row["diff_json"])[MARKER]
            if (meta["mode"] not in ("add", "edit", "remove") or meta["source"]["id"] != row["target_object_id"]
                    or json.loads(row["payload_json"])[MARKER] != meta["fingerprint"]
                    or row["idempotency_key"] != PREFIX + digest([identity, meta, row["run_id"]])):
                continue
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
        shared = [oid for oid in ids if oid in (row["target_object_id"], row["dst"])]
        yield dict(proposal_id=row["id"], mode=meta["mode"], object_ids=shared)


def _affected_classes(conn, scope, ids):
    """Check only current heads and revalidate the exact cited fields in one evidence batch."""
    if not classification_registry.tables_ready(conn):
        return
    decisions, names = {}, {}
    rows = conn.execute(
        """SELECT c.class_id, c.head_version, v.definition_json
           FROM semantic_classes c JOIN semantic_class_versions v
             ON v.class_id=c.class_id AND v.version=c.head_version
           WHERE c.account_scope_id=? AND c.group_scope_id=? AND v.status='active'
           ORDER BY c.class_id""", (scope.account_scope_id, scope.group_scope_id))
    for cid, version, raw in rows:
        try:
            definition = json.loads(raw)
            if not isinstance(definition, dict) or "semantic" not in definition:
                continue
            checked = classification_rules.normalize_definition(definition)
        except (TypeError, ValueError, RecursionError):
            continue
        relevant = [d for d in checked["semantic"]["decisions"] if d["object_id"] in ids]
        if relevant:
            decisions[cid] = relevant
            names[cid] = (version, _redact(checked["name"]))
    stale = semantic_membership.stale_decisions(conn, scope, decisions)
    for cid, items in decisions.items():
        affected = [dict(id=d["object_id"], verdict=d["verdict"]) for d in items
                    if d["object_id"] not in stale[cid]]
        if affected:
            version, name = names[cid]
            yield dict(class_id=cid, version=version, name=name, objects=affected)


def _with_impact(conn, scope, view, *, skip=0):
    # Advisory only. A new pending sibling must not invalidate an earlier preview or
    # become part of a signed historical proposal. Never count the reviewed proposal itself.
    ids = (view["source"]["id"], view["target"]["id"])
    impact = dict(relation_count=0, relations=[], classification_count=0, decision_count=0, classifications=[])
    for item in _pending_relations(conn, scope, ids, skip):
        impact["relation_count"] += 1
        if len(impact["relations"]) < _IMPACT_LIMIT:
            impact["relations"].append(item)
    for item in _affected_classes(conn, scope, ids):
        impact["classification_count"] += 1
        impact["decision_count"] += len(item["objects"])
        if len(impact["classifications"]) < _IMPACT_LIMIT:
            impact["classifications"].append(item)
    return dict(view, impact=impact)


def preview(conn, scope, request):
    """Read-only, including when the caller opens the world in SQLite read-only mode."""
    if conn.in_transaction:
        return _with_impact(conn, scope, _inspect(conn, scope, request)[0])
    conn.execute("BEGIN")
    try:
        return _with_impact(conn, scope, _inspect(conn, scope, request)[0])
    finally:
        conn.rollback()


def _proposal(conn, scope, view, run_id):
    source = view["source"]
    after = view["after"]
    action = "add_link" if after else "remove_link"
    payload = (dict(dst_object_id=after["dst_object_id"], relation=after["relation"]) if after
               else dict(link_id=view["before"]["id"]))
    meta = dict(view, account=scope.account_scope_id, group=scope.group_scope_id)
    diff = dict(action=action, target=source["id"], base_version=source["version"],
                changes=[{"field": "link", "from": view["before"], "to": after}], relation_change=meta)
    return dict(run_id=run_id, action_type=action, target_object_id=source["id"], base_version=source["version"],
                rationale=view["rationale"], idempotency_key=PREFIX + digest([_identity(conn, scope), meta, run_id]),
                payload=payload, diff=diff)


def _other_pending(conn, expected):
    meta = expected["diff"][MARKER]
    for item in conn.execute(
            "SELECT payload_json,diff_json FROM proposals WHERE target_object_id=? AND review_status='pending'"
            " AND action_type IN ('add_link','remove_link')", (expected["target_object_id"],)):
        try:
            payload = json.loads(item["payload_json"])
            old = json.loads(item["diff_json"]).get(MARKER, {}).get("before") or {}
            if not isinstance(payload, dict) or not isinstance(old, dict):
                raise ValueError
        except (TypeError, AttributeError, RecursionError, ValueError) as exc:
            raise RelationError("现有待审核关系信息不完整，请先核查。", "invalid_pending", 409) from exc
        if (meta["before"] and meta["before"]["id"] in (old.get("id"), payload.get("link_id"))
                or meta["after"] and payload.get("relation") == meta["after"]["relation"]
                and payload.get("dst_object_id") == meta["after"]["dst_object_id"]):
            raise RelationError("相同关系已有待审核提案，请先审核或拒绝。", "duplicate_pending", 409)


def submit(conn, scope, request, *, fingerprint, run_id=None):
    """Create an ordinary pending proposal. No links, object versions or index rows are changed."""
    with repo.transaction(conn):
        view, evidence = _inspect(conn, scope, request)
        if fingerprint != view["fingerprint"]:
            raise RelationError("关系、依据或授权已变更，请重新预览。", "preview_changed", 409)
        if run_id is not None:
            try:
                draft_policy.validate_binding(conn, scope.group_scope_id, run_id)
            except draft_policy.DraftError as exc:
                raise RelationError(str(exc), exc.code, 403) from exc
        expected = _proposal(conn, scope, view, run_id)
        _other_pending(conn, expected)
        try:
            # Never write an unsanitized excerpt, even in the pending transaction.
            added = proposals.create(conn, evidence_msg_uids=[],
                                     **{k: v for k, v in expected.items() if k != "diff"})
        except proposals.ProposalError as exc:
            raise RelationError("无法提交关系变更，请核对目标和依据。", exc.code, 409) from exc
        if not added.created:
            raise RelationError("该申请已处理过，请重新核对。", "duplicate_pending", 409)
        payload = dict(expected["payload"], relation_change=fingerprint)
        conn.execute("UPDATE proposals SET diff_json=?,payload_json=? WHERE id=?",
                     (_dumps(expected["diff"]), _dumps(payload), added.id))
        conn.executemany(
            "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order) VALUES(?,?,?,?,?)",
            [(added.id, r["msg_uid"], r["evidence_role"], r["excerpt"], r["source_order"]) for r in evidence])
        return dict(proposal_id=added.id, created=True)


def managed(proposal):
    return str(proposal.get("idempotency_key", "")).startswith(PREFIX) or any(
        isinstance(proposal.get(key), dict) and MARKER in proposal[key] for key in ("payload", "diff")
    )


def visible_to(conn, scope, proposal):
    """A shared group does not entitle another local account to inspect this pending change."""
    if not isinstance(scope, scope_policy.ScopeSet):
        return False
    try:
        meta = proposal["diff"][MARKER]
        return (meta["account"] == scope.account_scope_id and meta["group"] == scope.group_scope_id
                and proposal["payload"][MARKER] == meta["fingerprint"]
                and proposal["idempotency_key"] == PREFIX + digest([_identity(conn, scope), meta, proposal["run_id"]]))
    except (TypeError, KeyError, ValueError, RecursionError):
        return False


def review(conn, scope, proposal):
    """Read a pending change under the caller's exact identity, rechecking both endpoints."""
    if not isinstance(proposal, dict) or not visible_to(conn, scope, proposal):
        raise RelationError("关系申请不属于当前授权范围。", "scope_denied", 403)
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        stored = proposals.get(conn, _positive(proposal.get("id")))
        if not stored or stored["review_status"] != "pending":
            raise RelationError("关系申请已处理或已不存在。", "not_pending", 409)
        if not visible_to(conn, scope, stored) or any(stored[k] != proposal.get(k) for k in (
                "action_type", "base_version", "target_object_id", "run_id", "diff", "payload", "rationale")):
            raise RelationError("关系申请已变化，请刷新。", "relation_changed", 409)
        view = _verify(conn, stored, scope.readable_ids())
        return _with_impact(conn, scope, view, skip=stored["id"])
    except RelationError:
        raise
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError) as exc:
        raise RelationError("关系申请信息不完整。", "relation_changed", 409) from exc
    finally:
        if own:
            conn.rollback()


def _verify(conn, proposal, allowed_scope_ids):
    meta = proposal["diff"][MARKER]
    account, group = _positive(meta["account"]), _positive(meta["group"])
    if allowed_scope_ids is not None and not {account, group}.issubset(set(allowed_scope_ids)):
        raise RelationError("审核关系需要同时管理当前账号和群。", "scope_denied", 403)
    global_id = conn.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0]
    scope = scope_policy.ScopeSet(global_id, account, group)
    if proposal["run_id"] is not None:
        try:
            draft_policy.validate_binding(conn, group, proposal["run_id"])
        except draft_policy.DraftError as exc:
            raise RelationError(str(exc), exc.code, 403) from exc
    rows = proposals.evidence_of(conn, proposal["id"])
    request = dict(mode=meta["mode"], src_object_id=meta["source"]["id"], dst_object_id=meta["target"]["id"],
                   src_version=meta["source"]["version"], dst_version=meta["target"]["version"],
                   rationale=meta["rationale"], quotes=meta["quotes"], evidence_msg_uids=[r["msg_uid"] for r in rows])
    if meta["before"]:
        request["link_id"] = meta["before"]["id"]
    if meta["after"]:
        request.update({k: meta["after"][k] for k in ("relation", "predicate", "note")})
    view, evidence = _inspect(conn, scope, request)
    expected = _proposal(conn, scope, view, proposal["run_id"])
    expected["payload"][MARKER] = view["fingerprint"]
    if (digest(expected) != digest({k: proposal[k] for k in expected})
            or rows != [dict(proposal_id=proposal["id"], **{k: v for k, v in r.items() if k != "stamp"})
                        for r in evidence]):
        raise RelationError("关系申请、授权或依据已变化，请重新核对。", "relation_changed", 409)
    return view


def _apply_verified(conn, proposal, view, *, actor_type, actor_id):
    """Called only by approval.approve under its write lock after verification."""
    before, after = view["before"], view["after"]
    if after is None:
        ident = before["id"]
        conn.execute("DELETE FROM links WHERE id=?", (ident,))
    else:
        note = _encode(after["predicate"], after["note"])
        if before:
            ident = before["id"]
            conn.execute("UPDATE links SET relation=?,note=? WHERE id=?", (after["relation"], note, ident))
        else:
            row = conn.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,created_at) VALUES(?,?,?,?,?)",
                (after["src_object_id"], after["relation"], after["dst_object_id"], note, utc_now_iso()))
            ident = row.lastrowid
        after = dict(after, id=ident)
    receipts = []
    for obj in (view["source"], view["target"]):
        version = repo.touch_object(conn, obj["id"])
        aid = audit.append(conn, proposal_id=proposal["id"], action=proposal["action_type"],
                           target_object_id=obj["id"], actor_type=actor_type, actor_id=actor_id or actor_type,
                           from_version=obj["version"], to_version=version,
                           before=dict(obj, link=before), after=dict(obj, version=version, link=after))
        receipts.append(dict(object_id=obj["id"], to_version=version, audit_id=aid))
    return dict(**receipts[0], detail=dict(link_id=ident, mode=view["mode"], endpoints=receipts))
