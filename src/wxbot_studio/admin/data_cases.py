"""Human-owned retrieval checks. A check retains references, never a prompt or a reply."""

from __future__ import annotations

from ..core.message_text import visible as message_view

import json

from ..core import events
from ..core.logging import credentials, public_text
from ..context.grounding import resolve_scopes
from ..curator.workspace import Journal
from ..storage import worklog
from ..storage.schema_world import utc_now_iso
from .data import db_path, open_readonly
from . import data_discussions as discussions
from .data_studio import KINDS, StudioError, _catalogue, _trace, experiment, lookup, recorded_window
from .data_traces import parse_trace_json

REASONS = ("missed", "irrelevant", "gap", "reply", "baseline")
LIMIT = 8
FIELDS = {
    "list": {"archived", "page"},
    "open": {"trace", "object"},
    "search": {"query"},
    "save": {"trace", "revision", "origin", "reason", "targets"},
    "archive": {"trace", "revision"},
    "run": {"trace", "revision"},
}


def _number(n, minimum=1):
    if type(n) is not int or not minimum <= n < 2**53:
        raise StudioError("编号或版本无效。")
    return n


def _original(world, scope, trace, keys):
    if discussions.is_history(trace):
        row = discussions.original(world, scope, trace)
        if not row:
            return None
        subject = world.execute("SELECT subject_wxid FROM accounts WHERE scope_id=?",
                                (scope.account_scope_id,)).fetchone()
        if not subject or (subject[0] and row["sender_wxid"] == subject[0]):
            return None
        text = message_view(row["content"]).text
        visible = discussions.public(text,keys)
        return dict(trace=trace, recent_window=None, historical=True,
                    origin=worklog.digest([worklog.identity(world,scope.account_scope_id,scope.group_scope_id),trace]),
                    question=visible[:2000],long=len(text)>2000,redacted=visible!=text,before=row["ts_ms"])
    try:
        row = _trace(world, scope, trace)
    except StudioError as exc:
        if exc.status == 404:
            return None
        raise
    text = message_view(row["content"]).text
    if not (row["msg_uid"] and row["ts_ms"] and text.strip()):
        return None
    archived, _ = parse_trace_json(row["trace_json"])
    return dict(
        trace=trace,
        recent_window=recorded_window(archived.get("packet")),
        origin=worklog.digest(
            [
                worklog.identity(world, scope.account_scope_id, scope.group_scope_id),
                trace,
                row["msg_uid"],
                row["ts_ms"],
                text,
            ]
        ),
        question=public_text(text, keys)[:2000],
        long=len(text) > 2000,
        redacted=public_text(text, keys) != text,
        before=row["ts_ms"],
    )


def _target(world, scope, oid, keys):
    rows = _catalogue(world, scope, object_id=_number(oid))
    if not rows:
        return None
    row = rows[0]
    kind = row["object_type"]
    name = row["name"] or "未命名"
    if kind == "chapter":
        name = f"《{row['book']}》{name}"
    if row["parent"]:
        row["parent_version"] = world.execute(
            "SELECT version FROM objects WHERE id=?", (row["parent"],)
        ).fetchone()[0]
    return dict(
        id=oid,
        name=public_text(name, keys)[:160],
        kind=KINDS.get(kind, "知识"),
        version=row["version"],
        stamp=worklog.digest(row),
    )


def _last(conn, who, uid):
    if not worklog.exists(conn, "studio_cases"):
        return None
    return conn.execute(
        "SELECT * FROM studio_cases WHERE owner=? AND audience=? AND trace_id=? ORDER BY revision DESC LIMIT 1",
        (*who, uid),
    ).fetchone()


def _visible(world, scope, keys, original, row):
    targets = []
    changed = False
    if row:
        for t in json.loads(row["targets"]):
            target = _target(world, scope, t["id"], keys)
            if target is None:
                target = dict(unavailable=True, name="当前不可见或已停用")
            if target.get("stamp") != t["stamp"]:
                changed = True
                target.update(changed=True, previous=t["version"])
            targets.append(dict(target, want=t["want"]))
    return dict(
        **original,
        revision=row["revision"] if row else 0,
        reason=row["reason"] if row else "missed",
        archived=bool(row and row["archived"]),
        targets=targets,
        changed=changed,
    )


def _list(conn, who, world, scope, keys, body):
    page = _number(body.get("page", 1))
    archived = body.get("archived", False)
    if type(archived) is not bool or page > 100000:
        raise StudioError("复测题筛选无效。")
    result = dict(rows=[], page=page, more=False)
    if not worklog.exists(conn, "studio_cases"):
        return result
    records = conn.execute(
        """SELECT c.* FROM studio_cases c
           WHERE owner=? AND audience=? AND archived=?
             AND revision=(SELECT MAX(revision) FROM studio_cases s
             WHERE s.owner=c.owner AND s.audience=c.audience AND s.trace_id=c.trace_id)
           ORDER BY updated DESC, trace_id LIMIT ? OFFSET ?""",
        (*who, int(archived), LIMIT + 1, (page - 1) * LIMIT),
    ).fetchall()
    result["more"] = len(records) > LIMIT
    for row in records[:LIMIT]:
        original = _original(world, scope, row["trace_id"], keys)
        stale = not original or original["origin"] != row["origin"]
        result["rows"].append(
            dict(
                trace=row["trace_id"],
                revision=row["revision"],
                question="" if stale else original["question"][:140],
                updated=row["updated"],
                stale=stale,
                reason=row["reason"],
                targets=len(json.loads(row["targets"])),
            )
        )
    return result


def _checked(world, scope, keys, raw):
    if not isinstance(raw, list) or len(raw) > LIMIT:
        raise StudioError(f"每题最多标记 {LIMIT} 项知识。")
    seen = set()
    out = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "stamp", "want"}
            or type(item["want"]) is not bool
        ):
            raise StudioError("复测标记无效。")
        target = _target(world, scope, item["id"], keys)
        if not target or item["stamp"] != target["stamp"]:
            raise StudioError("知识版本或可见范围已变化，请重新核对。", 409)
        if target["id"] in seen:
            raise StudioError("同一项知识只能设一种预期。")
        seen.add(target["id"])
        out.append(
            dict(
                id=target["id"],
                version=target["version"],
                stamp=target["stamp"],
                want=item["want"],
            )
        )
    return out


def _score(report, targets):
    selected = {c["object"] for c in report["cards"] if c["status"] == "已选入"}
    candidates = {c["object"] for c in report["cards"]}
    checks = []
    for target in targets:
        oid = target["id"]
        checks.append(
            dict(
                selected=oid in selected,
                found=oid in candidates,
                met=(oid in selected) == target["want"],
            )
        )
    return dict(
        count=report["selected"],
        candidates=len(report["cards"]),
        checks=checks,
        incomplete=bool(report["errors"]),
        elapsed=report["elapsed"],
        matched=all(c["met"] for c in checks)
        if checks and not report["errors"]
        else None,
    )


def _run(cfg, world, scope, account, path, current):
    if current["archived"] or current["changed"]:
        raise StudioError("复测题已归档或目标有变动，请核对并保存当前版本。", 409)
    if current["redacted"]:
        raise StudioError("原问题含有已隐藏的内容，请在实验室人工试查。")
    if current["long"]:
        raise StudioError("原问题超过 2,000 字，请在实验室人工选取片段。")
    # No labels, target IDs, candidate hints or model calls in the retrieval request.
    payload = dict(
        trace=current["trace"],
        text=current["question"],
        recent=current.get("recent_window") or 100,
        compare_views=True,
        ai=False,
    )
    anchor = None
    if current.get("historical"):
        anchor = discussions.original(world, scope, payload.pop("trace"))
        if not anchor:
            raise StudioError("原话已变化，请重新核对。",409)
    with open_readonly(db_path(cfg, "paths.index_db")) as index:
        result = experiment(world, index, scope, account, payload, Journal(path),
                            zone=cfg.get("app.timezone", "Asia/Shanghai"), original=anchor)
    other = result["comparison"]

    def project(report):
        return _score(report, current["targets"]) if report else None

    return dict(
        case=current,
        base=project(result),
        assisted=project(other["assisted"]),
        error=other["error"],
        recent=result["recent"], recent_limit=payload["recent"], outside_quotes=result["outside_quotes"],
        views=[t["name"] for t in other["views"]],
    )


def dispatch(cfg, action, body):
    if action not in FIELDS or set(body) - {"account", "room"} - FIELDS[action]:
        raise StudioError("复测请求参数无效。")
    path = db_path(cfg, "paths.world_db")
    a, g = body.get("account"), body.get("room")
    keys = credentials(cfg)
    writing = action in ("save", "archive")
    if action in ("save", "archive", "run"):
        _number(body.get("revision"), 0)
    with open_readonly(path) as world:
        world.execute("BEGIN")
        resolution = resolve_scopes(
            world, account_scope_id=_number(a), group_scope_id=_number(g)
        )
        if not resolution.allowed:
            raise StudioError("当前账号无权查看这个群。", 403)
        scope = resolution.scope_set
        who = worklog.identity(world, a, g)
        if action == "search":
            items = lookup(world, scope, body)["items"]
            return {
                "items": [
                    t for x in items if (t := _target(world, scope, x["id"], keys))
                ]
            }
        uid = body.get("trace")
        if action != "list" and (not isinstance(uid, str) or not 1 <= len(uid) <= 200):
            raise StudioError("请选择本群的原始回复。")
        original = _original(world, scope, uid, keys) if uid else None
        if action not in ("archive", "list") and not original:
            raise StudioError("未找到本群的原始提问或时间，无法固定复测条件。", 404)
        if action == "save":
            if (
                body.get("reason") not in REASONS
                or body.get("origin") != original["origin"]
            ):
                raise StudioError("原问题或标记已变化，请重新打开。", 409)
            targets = _checked(world, scope, keys, body.get("targets"))
        with worklog.open_work(path, write=writing) as conn:
            if action == "list":
                return _list(conn, who, world, scope, keys, body)
            row = _last(conn, who, uid)
            rev = row["revision"] if row else 0
            if action != "open" and _number(body.get("revision"), 0) != rev:
                raise StudioError("其他窗口更新了这道题，请重新打开。", 409)
            if action in ("run", "archive") and (not row or row["archived"]):
                raise StudioError("没有可用的复测题。", 404)
            fresh = False
            if action != "archive" and row and row["origin"] != original["origin"]:
                if not row["archived"]:
                    raise StudioError(
                        "原提问已变化。请先在本群复测题归档旧题，再从回复记录重新标记。",
                        409,
                    )
                # Replacing a stale archived case requires new labels against the new original.
                # Do not reveal or implicitly transfer labels from an earlier message.
                fresh = True
                row = None
            if writing:
                archive = action == "archive"
                conn.execute(
                    "INSERT INTO studio_cases VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        *who,
                        uid,
                        rev + 1,
                        row["origin"] if archive else original["origin"],
                        row["reason"] if archive else body["reason"],
                        row["targets"] if archive else worklog.encode(targets),
                        int(archive),
                        utc_now_iso(),
                    ),
                )
                row = _last(conn, who, uid)
            if action == "archive":
                return {"archived": True, "revision": rev + 1}
            current = _visible(world, scope, keys, original, row)
            if fresh and action == "open":
                current.update(revision=rev, fresh=True)
        if action == "run":
            with events.bind(account=a, room=g):
                events.emit(
                    "检索实验", "按原提问时间进行本地复测", metrics={"题目版本": rev}
                )
                return _run(cfg, world, scope, resolution.account, path, current)
        if action == "open" and body.get("object") is not None:
            current["focus"] = _target(world, scope, body["object"], keys)
        return current
