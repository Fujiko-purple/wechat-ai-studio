"""Scoped knowledge links. The sole write is an explicitly confirmed review proposal."""
from __future__ import annotations

from contextlib import closing
import hmac
import json
import secrets
import sqlite3
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ...core.logging import public_text, redact_contacts
from ...curator import activity, views
from ...curator.manifest import Problem, authorize
from ...ontology import relation_changes as changes, repo
from ...storage import db
from ..data_atlas import _date

router = APIRouter()
_SECRET = secrets.token_bytes(32)
_LIMIT = 8
_INPUTS = {
    "read": {"id", "page"},
    "search": {"id", "query", "kind", "page"},
    "sources": {"id", "page"},
    "preview": {"change"},
    "submit": {"change", "confirm", "token"},
}
_VISIBLE = "SELECT o.id,o.scope_id " + views._VISIBLE + views._WHERE
_BRIEF = "(" + views._BRIEF_ROWS + ")"
_LINKS = f"""
WITH visible AS ({_VISIBLE}),
edges AS (
    SELECT l.id,l.src_object_id src,l.dst_object_id dst,l.relation,l.note,
           CASE WHEN l.relation='belongs_to' AND c.work_object_id=l.dst_object_id
                THEN 'chapter' ELSE '' END structure
    FROM links l LEFT JOIN chapters c ON c.object_id=l.src_object_id
    WHERE l.src_object_id=:oid OR l.dst_object_id=:oid
    UNION ALL SELECT NULL,c.object_id,c.work_object_id,'belongs_to','','chapter'
    FROM chapters c WHERE (c.object_id=:oid OR c.work_object_id=:oid)
      AND NOT EXISTS (SELECT 1 FROM links WHERE src_object_id=c.object_id
                      AND dst_object_id=c.work_object_id AND relation='belongs_to')
    UNION ALL SELECT NULL,w.object_id,w.author_object_id,'author','','author'
    FROM works w WHERE w.object_id=:oid OR w.author_object_id=:oid
)
SELECT e.* FROM edges e JOIN visible s ON s.id=e.src JOIN visible d ON d.id=e.dst
WHERE e.src!=e.dst AND (s.scope_id=d.scope_id OR :shared IN (s.scope_id,d.scope_id))
"""
_SOURCE = """
SELECT m.rowid AS locator,m.msg_uid,m.sender_name,m.ts_ms,m.content,
       NOT EXISTS(SELECT 1 FROM accounts a WHERE a.subject_wxid=m.sender_wxid AND a.subject_wxid!='') usable
FROM messages m WHERE m.group_scope_id=:room AND length(trim(m.content))>0
"""


def _positive(value):
    if type(value) is not int or not 0 < value < 2**53:
        raise Problem("请选择有效的知识或页码。")
    return value


def _safe(value, limit=400):
    text = activity.safe_text(str(value or ""))
    return redact_contacts(public_text(text))[:limit]


def _sign(*fields):
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(_SECRET, raw, "sha256").hex()


def _page(world, sql, params, order, number, size=_LIMIT):
    number = _positive(number)
    total = world.execute(f"SELECT count(*) FROM ({sql})", params).fetchone()[0]
    pages = max(1, (total + size - 1) // size)
    number = min(number, pages)
    rows = world.execute(sql + " ORDER BY " + order + " LIMIT :size OFFSET :offset",
                         dict(params, size=size, offset=(number-1)*size)).fetchall()
    return dict(total=total, page=number, pages=pages), rows


def _item(row, scope):
    return dict(id=row["id"], kind=row["kind"], version=row["version"], name=_safe(row["name"], 120),
                context=_safe(row["book"] or row["domain"] or row["category"], 90),
                summary=_safe(" ".join(row["body"].split()), 180),
                editable=row["scope_id"] == scope.group_scope_id and row["kind"] in changes._FIELDS)


def _one(world, scope, params, oid):
    row = world.execute(f"SELECT * FROM {_BRIEF} WHERE id=:oid", dict(params, oid=_positive(oid))).fetchone()
    if row is None:
        raise Problem("本群中没有可查看的该条知识。", 404)
    return _item(row, scope)


def _search(world, scope, params, body):
    q, kind = body.get("query", ""), body.get("kind", "")
    if not isinstance(q, str) or len(q) > 100 or not isinstance(kind, str) or (kind and kind not in changes._FIELDS):
        raise Problem("请核对搜索文字和知识类型。")
    sql = f"""SELECT * FROM {_BRIEF} t
        WHERE scope_id=:room AND id<>:oid AND kind IN ('entity','meme','work','chapter','record')
          AND (:kind='' OR kind=:kind)
          AND (:q='' OR '#'||id=:q OR CAST(id AS TEXT)=:q OR instr(lower(name),lower(:q))
            OR instr(lower(domain),lower(:q)) OR instr(lower(book),lower(:q))
            OR EXISTS (SELECT 1 FROM aliases a WHERE a.target_object_id=t.id AND a.scope_id=:room
                       AND instr(lower(a.alias),lower(:q))))"""
    page, rows = _page(world, sql, dict(params, q=q.strip(), kind=kind), "updated_at DESC,id DESC", body.get("page", 1))
    return dict(page, items=[_item(row, scope) for row in rows])


def _message(row, params):
    result = dict(sender=_safe(row["sender_name"], 60) or "群成员", date=_date(row["ts_ms"]),
                  excerpt=_safe(row["content"], 320), truncated=len(row["content"]) > 320)
    if row["usable"]:
        stamp = _sign(params["account"], params["room"], row["msg_uid"], row["content"], row["ts_ms"], row["sender_name"])
        result["ref"] = f'{row["locator"]}.{stamp}'
    return result


def _sources(world, params, page):
    sql = _SOURCE + """ AND EXISTS(
        SELECT 1 FROM object_sources s JOIN objects o ON o.id=s.object_id
        WHERE s.object_id=:oid AND s.msg_uid=m.msg_uid AND (o.scope_id!=:shared OR s.sharing_approved=1))"""
    meta, rows = _page(world, sql, params, "m.ts_ms DESC,m.msg_uid DESC", page, 4)
    return dict(meta, items=[_message(row, params) for row in rows])


def _approval(world, params, edge):
    """Only an audited, approved relation with both endpoints in this account's room."""
    if not edge["id"] or edge["structure"]:
        return None
    row = world.execute("""
        SELECT p.id,p.diff_json FROM audit_logs a JOIN proposals p ON p.id=a.proposal_id
        WHERE a.target_object_id=:src AND p.target_object_id=:src AND p.review_status='approved'
          AND p.idempotency_key LIKE 'relation-change:v1:%'
          AND CASE WHEN json_valid(a.after_json) THEN json_extract(a.after_json,'$.link.id') END=:lid
        ORDER BY a.id DESC LIMIT 1""", dict(src=edge["src"], lid=edge["id"])).fetchone()
    if not row:
        return None
    try:
        meta = json.loads(row["diff_json"])["relation_change"]
        if (meta["group"] != params["room"] or meta["account"] != params["account"]
                or meta["source"]["id"] != edge["src"] or meta["target"]["id"] != edge["dst"]):
            return None
        quotes = [_safe(q["quote"], 160) for q in meta["quotes"]]
        reason = _safe(meta["rationale"], 1000)
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    refs = world.execute("""
        SELECT m.ts_ms,m.sender_name,e.excerpt FROM proposal_evidence e
        JOIN messages m ON m.msg_uid=e.msg_uid AND m.group_scope_id=?
        WHERE e.proposal_id=? ORDER BY e.source_order LIMIT 8""", (params["room"], row["id"]))
    return dict(id=row["id"], reason=reason, quotes=quotes,
                messages=[dict(date=_date(t), sender=_safe(s, 60), excerpt=_safe(v, 320)) for t, s, v in refs])


def _read(world, scope, params, item, number):
    if item["editable"]:
        obj = repo.get_object(world, item["id"], scope_set=scope)
        item["fields"] = [dict(field=k, text=_safe(obj[k], 160).strip())
                          for k in changes._FIELDS[item["kind"]] if obj.get(k)]
    page, rows = _page(world, _LINKS, params, "structure,src,dst,id", number)
    refs = {row[key] for row in rows for key in ("src", "dst")}
    heads = {}
    if refs:
        marks = ",".join(f":i{i}" for i in range(len(refs)))
        args = dict(params, **{f"i{i}": n for i, n in enumerate(refs)})
        for row in world.execute(f"SELECT * FROM {_BRIEF} WHERE id IN ({marks})", args):
            heads[row["id"]] = _item(row, scope)
    edges = []
    for edge in rows:
        detail = changes.parse_note(edge["note"])
        src, dst = heads[edge["src"]], heads[edge["dst"]]
        edges.append(dict(id=edge["id"], source=src, target=dst, relation=edge["relation"],
                          predicate=_safe(detail["predicate"], 24), note=_safe(detail["note"]),
                          structure=edge["structure"], approval=_approval(world, params, edge),
                          editable=not edge["structure"] and src["editable"] and dst["editable"]))
    return dict(page, item=item, items=edges, sources=_sources(world, params, 1))


def _change(world, params, body, submit):
    change = body.get("change")
    if not isinstance(change, dict) or "evidence_msg_uids" in change:
        raise Problem("请从本群资料中选择原话。")
    change = dict(change)
    refs = change.pop("message_refs", [])
    if not isinstance(refs, list) or len(refs)>8:
        raise Problem("一次最多选择 8 条原话。")
    uids = []
    # Keep message identifiers server-side. A changed or revoked excerpt needs a fresh selection.
    for ref in refs:
        if not isinstance(ref, str) or not ref.isascii() or len(ref)>85 or not ref.partition(".")[0].isdigit():
            raise Problem("请重新选择依据。")
        locator = _positive(int(ref.partition(".")[0]))
        row = world.execute(_SOURCE+""" AND m.rowid=:locator AND EXISTS(
            SELECT 1 FROM object_sources s JOIN objects o ON o.id=s.object_id
            WHERE s.msg_uid=m.msg_uid AND o.scope_id=:room AND s.object_id IN (:src,:dst))""",
            dict(params, locator=locator, src=_positive(change.get("src_object_id")),
                 dst=_positive(change.get("dst_object_id")))).fetchone()
        if not row or not row["usable"] or not hmac.compare_digest(ref, _message(row, params)["ref"]):
            raise Problem("所选原话已变化，请重新选择。", 409)
        uids.append(row["msg_uid"])
    change["evidence_msg_uids"] = uids
    if submit and body.get("confirm") is not True:
        raise Problem("请确认已核对后再送审。")
    return change


def _review(world, scope, params, body, submit):
    change = _change(world, params, body, submit)
    view = changes.preview(world, scope, change)
    stamp = int(time.time())
    if submit:
        token = body.get("token")
        if not isinstance(token, str) or len(token)>90 or not token.isascii():
            raise Problem("请重新预览关系。", 409)
        prefix, _, signature = token.partition(".")
        if (not prefix.isdigit() or not 0<=stamp-int(prefix)<900
                or not hmac.compare_digest(signature, _sign(prefix, view["fingerprint"]))):
            raise Problem("预览已过期或内容已变化，请重新预览。", 409)
        return changes.submit(world, scope, change, fingerprint=view["fingerprint"])
    token = f'{stamp}.' + _sign(str(stamp), view.pop("fingerprint"))
    return dict(view, token=token)


@router.post("/api/relations/{action}")
def relations(request: Request, action: str, payload: dict):
    if action not in _INPUTS:
        return JSONResponse({"error": "未知关系操作。"}, status_code=404)
    write = action == "submit"
    try:
        if set(payload) - {"account", "room"} - _INPUTS[action]:
            raise Problem("请求中包含不支持的字段。")
        with closing(db.connect(request.app.state.cfg.path("paths.world_db"), readonly=not write)) as world:
            world.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            scope = authorize(world, payload.get("account"), payload.get("room"))
            params = views._params(world, scope)
            if action in ("preview", "submit"):
                result = _review(world, scope, params, payload, write)
                if write:
                    world.commit()
            else:
                params["oid"] = _positive(payload.get("id"))
                item = _one(world, scope, params, params["oid"])
                if action == "read":
                    result = _read(world, scope, params, item, payload.get("page", 1))
                elif action == "search":
                    if not item["editable"]:
                        raise Problem("仅能为本群知识添加关系。", 403)
                    result = _search(world, scope, params, payload)
                else:
                    result = _sources(world, params, payload.get("page", 1))
    except (Problem, changes.RelationError) as exc:
        return JSONResponse({"error": str(exc), "code": getattr(exc, "code", "")}, status_code=exc.status)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        return JSONResponse({"error":"请检查关系和依据内容。"}, status_code=400)
    except (sqlite3.Error, OSError):
        return JSONResponse({"error":"暂时无法读取或提交关系，请稍后重试。"}, status_code=503)
    return JSONResponse(result, headers={"Cache-Control":"no-store"})
