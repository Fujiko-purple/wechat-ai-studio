"""Review and revalidate semantic evidence against the current account and room.

Definitions store exact text spans and fingerprints, not extra copies of knowledge.
Unverified objects never fall back to keyword matching.
"""
from __future__ import annotations

from hashlib import sha256
import sqlite3
import unicodedata
from . import classification_rules as rules, repo, scope_policy
from ..core.logging import credentials, public_text, redact_contacts

FIELDS = {
    "entity": ("summary", "detail", "canonical_name"),
    "meme": ("meaning", "usage_context", "origin_summary", "term"),
    "chapter": ("chapter_summary", "content", "title"),
    "work": ("overview", "worldview_summary", "title"),
    "record": ("summary", "title"),
}


def clean(text):
    return redact_contacts(public_text(text, credentials()))


def _digest(text):
    return sha256(text.encode("utf8")).hexdigest()


def current(conn, scope, oid):
    try:
        obj = repo.get_object(conn, oid, scope_set=scope)
    except repo.ScopeDenied:
        return None
    if (not obj or obj.get("object_id") != oid or obj["scope_id"] != scope.group_scope_id
            or obj["object_type"] not in FIELDS or obj["status"] != "active"):
        return None
    if obj["object_type"] == "chapter" and not conn.execute(
        "SELECT 1 FROM objects WHERE scope_id=? AND id=? AND status='active' AND object_type='work'",
        (scope.group_scope_id, obj["work_object_id"]),
    ).fetchone():
        return None
    return obj


def substantive_quote(text):
    """Require visible content without changing literal offsets, accents or emoji sequences."""
    visible = False
    for char in text:
        category = unicodedata.category(char)
        if category in ("Cc", "Cs") and char not in "\r\n\t":
            return False
        # Permit joiners in natural scripts and tag characters in emoji sequences.
        if category == "Cf" and char not in "\u200c\u200d" and not 0xE0020 <= ord(char) <= 0xE007F:
            return False
        if category[0] in "LNS" and char not in "\u115f\u1160\u2800\u3164\uffa0":
            visible = True
    return visible


def locate(obj, quote, field=None):
    """Find a literal excerpt, never repair a fabricated quotation with a fuzzy match."""
    if not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 160 or quote.strip() != clean(quote.strip()):
        raise ValueError("引文须为已读内容中 1–160 字的连续原文，不能含凭据或联系方式。")
    if not substantive_quote(quote):
        raise ValueError("引文须包含可见文字、数字或符号，不能仅有标点或夹带控制字符。")
    quote = quote.strip()
    fields = FIELDS.get(obj["object_type"], ())
    for name in fields:
        if field and name != field:
            continue
        text = obj.get(name) or ""
        if isinstance(text, str) and quote in text:
            return dict(field=name, offset=text.index(quote), length=len(quote), digest=_digest(text))
    raise ValueError("引文与已读字段不符，请从原文复制连续短句，保留标点，勿改写或拼接。")


# Every selected expression comes from fixed ontology field names. Only requested
# evidence fields leave SQLite, never unrelated chapter bodies or member records.
_TABLES = {"entity": "entities", "meme": "memes", "chapter": "chapters", "work": "works", "record": "records"}
_JOINS = " ".join(
    f"LEFT JOIN {table} AS t{i} ON o.object_type='{kind}' AND t{i}.object_id=o.id AND t{i}.scope_id=o.scope_id"
    for i, (kind, table) in enumerate(_TABLES.items())
)
_BODY = "CASE " + " ".join(
    f"WHEN wanted.field='{field}' AND typeof(t{i}.{field})='text' THEN CAST(t{i}.{field} AS BLOB)"
    for i, kind in enumerate(_TABLES) for field in FIELDS[kind]
) + " END"
_TITLE = "CASE " + " ".join(
    f"WHEN o.object_type='{kind}' THEN CAST(t{i}.{FIELDS[kind][-1]} AS BLOB)"
    for i, kind in enumerate(_TABLES)
) + " END"


def _verified(conn, scope, decisions):
    """Resolve a batch once per (object, field). Only verified excerpts survive this call."""
    wanted = {}
    for cid, items in decisions.items():
        for item in items:
            wanted.setdefault((item["object_id"], item["field"]), []).append((cid, item))
    if not wanted:
        return {}
    verified = {}
    keys = list(wanted)
    batch = min(256, (conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 2) // 2)
    if batch < 1:
        return {}
    for start in range(0, len(keys), batch):
        pairs = keys[start:start + batch]
        marks = ",".join("(?,?)" for _ in pairs)
        params = [part for pair in pairs for part in pair]
        result = conn.execute(f"""
            WITH wanted(oid,field) AS (VALUES {marks})
            SELECT o.id, wanted.field, o.version, {_TITLE}, {_BODY}
            FROM wanted JOIN objects o ON o.id=wanted.oid
            JOIN account_groups ag ON ag.group_scope_id=o.scope_id AND ag.account_scope_id=? AND ag.state='active'
            JOIN accounts a ON a.scope_id=ag.account_scope_id AND a.enabled=1
            JOIN groups g ON g.scope_id=ag.group_scope_id AND g.enabled=1
            {_JOINS}
            WHERE o.scope_id=? AND o.status='active' AND (o.object_type!='chapter' OR EXISTS(
                SELECT 1 FROM chapters c JOIN objects parent ON parent.id=c.work_object_id
                WHERE c.object_id=o.id AND parent.scope_id=o.scope_id AND parent.object_type='work'
                  AND parent.status='active'))""", [*params, scope.account_scope_id, scope.group_scope_id])
        for oid, field, version, raw_name, raw_body in result:
            if raw_body is None or raw_name is None:
                continue
            try:
                body = raw_body.decode("utf8")
                title = clean(raw_name.decode("utf8"))[:120]
            except UnicodeError:
                continue
            checksum = sha256(raw_body).hexdigest()
            for cid, item in wanted[(oid, field)]:
                if item["version"] != version or item["digest"] != checksum:
                    continue
                quote = body[item["offset"]:item["offset"] + item["length"]]
                if len(quote) == item["length"] and substantive_quote(quote) and clean(quote) == quote:
                    verified[cid, oid] = (title, quote)
    return verified


def stale_decisions(conn, scope, by_class):
    """Inputs are normalized decisions. A stale inclusion in one class never poisons another."""
    valid = _verified(conn, scope, by_class)
    return {cid: {d["object_id"] for d in rows if (cid, d["object_id"]) not in valid}
            for cid, rows in by_class.items()}


def evaluate(conn, scope, definition, candidates):
    """Enforce evidence on runtime hits only. Keep ordinary rules and candidate limits unchanged."""
    verdict = rules.evaluate(definition, candidates, allowed_kinds=rules.RUNTIME_KINDS)
    if not definition.get("semantic") or not verdict["matched"]:
        return verdict
    ids = {match["object_id"] for match in verdict["matched"]}
    selected = [d for d in definition["semantic"]["decisions"] if d["object_id"] in ids]
    stale = stale_decisions(conn, scope, {0: selected})[0]
    for match in verdict["matched"]:
        if match["object_id"] in stale:
            verdict["stale_refs"].append(dict(object_id=match["object_id"], version=match["version"],
                                              current_version=match["version"], kind=match["kind"],
                                              reason="evidence_changed"))
    verdict["matched"] = [match for match in verdict["matched"] if match["object_id"] not in stale]
    return verdict


def state(decisions, version):
    """One scope-local queue shared by the operator and the agent."""
    if not decisions:
        return "unseen"
    if any(d["version"] != version for d in decisions):
        return "changed"
    verdicts = {d["verdict"] for d in decisions}
    if "defer" in verdicts:
        return "defer"
    return "included" if "include" in verdicts else "excluded"


def _review_row(item, actual):
    title, text = actual or ("原版本待复核", "")
    return {key: item[key] for key in ("object_id", "version", "verdict", "field")} | dict(
        reason=clean(item["reason"]), title=title, quote=text, stale=not actual)


def review_decision(conn, scope, item):
    return _review_row(item, _verified(conn, scope, {0: [item]}).get((0, item["object_id"])))


def review(conn, definition, account, group):
    """The caller must authorize the scope. Missing or stale references disclose no new text."""
    data = rules.normalize_definition(definition)
    scope = scope_policy.resolve_scope_set(repo.global_scope_id(conn), account, group)
    items = data.get("semantic", {}).get("decisions", ())
    valid = _verified(conn, scope, {0: items})
    rows = [_review_row(item, valid.get((0, item["object_id"]))) for item in items]
    links = []
    for link in data.get("connections", []):
        row = conn.execute(
            """SELECT v.definition_json FROM semantic_classes c
               JOIN semantic_class_versions v ON v.class_id=c.class_id AND v.version=c.head_version
               WHERE c.account_scope_id=? AND c.group_scope_id=? AND c.class_id=? AND
                     c.head_version=? AND v.status='active'""",
            (account, group, link["class_id"], link["version"]),
        ).fetchone()
        name = ""
        if row:
            try:
                import json
                name = clean(rules.normalize_definition(json.loads(row[0]))["name"])
            except (ValueError, TypeError, RecursionError):
                pass
        links.append(dict(link, name=name or "目标版本待复核", reason=clean(link["reason"]),
                          predicate=clean(link["predicate"]), stale=not name))
    return dict(decisions=rows, connections=links)


def validate(conn, definition, account, group, target, *, old=None, retiring=()):
    """Allow an unchanged stale entry in a partial revision, but never new unverified evidence."""
    if "semantic" not in definition and not definition.get("connections"):
        return None
    old = old or {}
    retained = {d["object_id"]: d for d in old.get("semantic", {}).get("decisions", ())}
    public = review(conn, definition, account, group)
    for raw, row in zip(definition.get("semantic", {}).get("decisions", ()), public["decisions"], strict=True):
        if row["stale"] and raw != retained.get(raw["object_id"]):
            raise ValueError("本群知识、正文或版本与判断依据不一致，请重新核对。")
        if row["reason"] != raw["reason"]:
            raise ValueError("判断理由不应包含内部地址、联系方式或凭据。")
    for raw, link in zip(definition.get("connections", []), public["connections"], strict=True):
        if (link["class_id"] == target or link["class_id"] in retiring or
                link["stale"] and raw not in old.get("connections", ())):
            raise ValueError("只能关联当前账号群中其他仍生效的分类版本，请重新核对。")
        if raw["predicate"] != link["predicate"] or raw["reason"] != link["reason"]:
            raise ValueError("分类联系不得包含内部地址、联系方式或凭据。")
    return public
