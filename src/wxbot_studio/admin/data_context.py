"""Reconstruct only what was stored. Current evidence is never filled in as historic prompt text."""

from __future__ import annotations

from ..core.message_text import visible as message_view

from collections import Counter
import sqlite3

from ..context.packet import SECTION_ORDER
from ..core.logging import credentials, public_text
from ..curator.manifest import authorize
from ..storage import worklog
from . import model_records as mr
from .data import db_path, open_readonly
from .data_bookshelf import passage_href
from .data_studio import StudioError, _trace
from .data_traces import duration_seconds, reply_block

STAGES = ("gate", "l0", "l1", "l2", "l3", "l4", "post")
SIZE_KEYS = (
    "passage_duplicates_dropped",
    "recent_kept",
    "recent_configured",
    "outside_quotes",
    "quote_links",
    "simultaneous_neighbors",
    "nickname_only_rows",
    "direct_reply_links",
    "unpaired_replies",
    "reply_overflow",
    "weak_message_matches_dropped",
    "unanchored_expansions",
    "long_messages_preserved",
    "exact_reviewed",
    "exact_excluded",
    "collection_requested",
    "collection_applied",
    "collection_conflicts",
    "collection_terms_removed",
    "background_kept",
    "shared_recent_sources",
    "repeated_source_text",
    "multi_excerpt_messages",
    "revisions_after_question",
    "episodes_kept",
    "assets_tier_a",
    "assets_tier_b",
    "web_kept",
    "images_kept",
    "identity_duplicates_dropped",
    "scope_dropped",
    "tier_b_dropped",
    "episodes_dropped_by_cap",
    "web_dropped_by_cap",
)


def _numbered_posts(value):
    data = mr.obj(value)
    total = mr.count(data.get("reply"))
    shown = mr.count(data.get("planner"))
    if (total is not None and shown is not None and shown < total
            and type(data.get("hinted")) is bool):
        return dict(reply=total, planner=shown, hinted=data["hinted"])
    return None


def _counts(value, keys):
    return {
        mr.label(k, keys): mr.count(n)
        for k, n in mr.obj(value).items()
        if mr.label(k, keys) and mr.count(n) is not None
    }


def _body(raw, keys, limit):
    raw = mr.obj(raw)
    if raw.get("omitted") is True:
        return {"omitted": True}
    if not isinstance(raw.get("text"), str):
        return {}
    text = public_text(raw["text"], keys)
    return dict(
        text=text[:limit],
        redacted=raw.get("redacted") is True or text != raw["text"],
        truncated=raw.get("truncated") is True or len(text) > limit,
    )


def _private(path, uid, owner, audience):
    try:
        entry = worklog.read_context(path, uid, owner, audience)
    except (ValueError, TypeError, RecursionError, sqlite3.Error, OSError):
        return {}, None, "unavailable"
    if not entry:
        return {}, None, "summary"
    content = mr.obj(entry.get("content"))
    if content.get("version") != 1 or not isinstance(content.get("calls"), list):
        return {}, None, "unavailable"
    return content, entry["expires"], "captured"


def _attach(calls, private, keys):
    recorded = mr.items(private.get("calls"))
    for call in calls:
        call["totals"] = mr.metrics(call["attempts"])
        source = next(
            (r for r in recorded if r.get("purpose") == call["purpose"]), None
        )
        if not source:
            continue
        pieces = mr.items(source.get("messages"))
        if len(pieces) != len(call["messages"]):
            call["mismatch"] = True
            continue
        for meta, raw in zip(call["messages"], pieces):
            meta.update(_body(raw, keys, 400000))
        call["output"] = _body(source.get("output"), keys, 48000)
        call["prior"] = [
            dict(
                provider=mr.label(prev.get("provider"), keys),
                messages=[
                    _body(m, keys, 400000) for m in mr.items(prev.get("messages"))
                ],
            )
            for prev in mr.items(source.get("prior"))
        ]


def _link(world, scope, span):
    """Current links need an active object in scope. Never resolve a recycled chunk id."""
    oid = span.get("object")
    if not str(oid).isdecimal() or len(str(oid)) > 18:
        return {}
    oid = int(oid)
    row = world.execute(
        """SELECT o.scope_id,o.version,o.object_type,ch.work_object_id,w.scope_id,w.status
           FROM objects o LEFT JOIN chapters ch ON ch.object_id=o.id
           LEFT JOIN objects w ON w.id=ch.work_object_id
           WHERE o.id=? AND o.scope_id IN (?,?,?) AND o.status='active'""",
        (oid, *scope.readable_ids()),
    ).fetchone()
    if not row or span.get("scope") not in (None, row[0]):
        return {}
    result = dict(object=oid, version=mr.count(span.get("version")), current=row[1],
                  updated=mr.count(span.get("updated")))
    if row[2] != "chapter":
        return result if not span.get("chapter") else {}
    if (
        row[4] not in scope.readable_ids()
        or row[5] != "active"
        or span.get("work") not in (None, row[3])
    ):
        return {}
    begin, end = mr.count(span.get("offset")), mr.count(span.get("limit"))
    if (
        span.get("chapter") is True
        and result["version"] == row[1]
        and begin is not None
        and end is not None
        and end > begin
        and row[3] == span.get("work")
    ):
        result["reader"] = passage_href(row[3], oid, begin, end - begin, row[1])
    return result


def _materials(world, scope, calls, private, refs, keys):
    reply = next((c for c in calls if c["purpose"] == "reply"), {})
    messages = reply.get("messages", [])
    if not messages or not messages[-1].get("text"):
        return []
    # Offsets are Python Unicode code points. Only resolve against the exact recorded string.
    raw = next(
        (c for c in mr.items(private.get("calls")) if c.get("purpose") == "reply"), {}
    )
    saved = mr.items(raw.get("messages"))
    body = messages[-1]["text"]
    if not saved or body != saved[-1].get("text"):
        return []
    results = []
    pos = 0
    digests = {
        worklog.digest(ref): i + 1 for i, ref in enumerate(refs) if isinstance(ref, str)
    }
    for span in mr.items(private.get("spans"))[:3000]:
        start, end = mr.count(span.get("start")), mr.count(span.get("end"))
        name = span.get("section")
        if (
            start is None
            or end is None
            or not pos <= start < end <= len(body)
            or name not in (*SECTION_ORDER, "question")
        ):
            break
        pos = end
        location = _link(world, scope, span)
        match = span.get("identity_hash")
        merged = span.get("merged_hashes")
        linked = (
            [digests[h] for h in merged if isinstance(h, str) and h in digests]
            if isinstance(merged, list)
            else []
        )
        results.append(
            dict(
                section=name,
                text=body[start:end],
                **({"object": None} | location),
                origin=digests.get(match) if isinstance(match, str) else None,
                merged=linked,
                channel=mr.label(span.get("channel"), keys),
                quoted=span.get("quoted") is True,
                own=span.get("own") is True,
            )
        )
    return results


def _project(world, scope, row, keys, private):
    raw = mr.parse(row["trace_json"])
    notes, plan, recall, packet = [
        mr.obj(raw.get(k)) for k in ("notes", "plan", "recall", "packet")
    ]
    gate, l0, l1, web = [mr.obj(notes.get(k)) for k in ("gate", "l0", "l1", "web")]
    context = mr.obj(l1.get("context"))
    compile_notes = mr.obj(packet.get("notes"))
    profile = mr.obj(notes.get("profile"))
    ledger = [
        mr.ledger_row(r, keys)
        for r in world.execute(
            "SELECT * FROM usage_logs WHERE trace_id=? ORDER BY id", (row["trace_id"],)
        )
    ]
    calls = mr.turn_calls(raw, keys, ledger)
    _attach(calls, private, keys)
    timings = {k: mr.count(mr.obj(raw.get("timings")).get(k)) for k in STAGES}
    total = duration_seconds(row["started_at"], row["finished_at"])
    elapsed = (
        sum(v or 0 for v in timings.values())
        if any(timings.values())
        else (round(total * 1000) if total is not None else None)
    )
    sections = mr.obj(packet.get("sections"))
    refs = recall.get("top_identities")
    refs = refs[:8] if isinstance(refs, list) else []
    materials = _materials(world, scope, calls, private, refs, keys)
    linked = {v["origin"] for v in materials if v["origin"]}
    merged = {i for v in materials for i in v["merged"]}
    candidates = []
    for index, ref in enumerate(refs, 1):
        safe = mr.label(ref, keys)
        candidates.append(
            dict(
                position=index,
                reference=safe or "候选标识未展示",
                included=index in linked,
                merged=index in merged,
            )
        )
    sizes = {k: mr.count(compile_notes.get(k)) for k in SIZE_KEYS}
    for key in (
        "history_already_recent",
        "folded_long_messages",
        "missing_need_positions",
        "missing_originals",
    ):
        if isinstance(compile_notes.get(key), list):
            sizes[key] = len(compile_notes[key])
    checks = mr.obj(recall.get("notes"))
    by_need = mr.obj(checks.get("by_need"))
    counts = [
        mr.count(mr.obj(v).get("chapter_filter_dropped"))
        for v in (by_need.values() if by_need else [checks])
    ]
    old = reply_block(raw)
    final = private.get("final") or old.get("text")
    public = public_text(final, keys) if isinstance(final, str) else ""
    return dict(
        valid=bool(raw),
        elapsed=elapsed,
        timings=timings,
        reason=mr.label(raw.get("reason_code"), keys),
        gate=mr.label(gate.get("reason_code"), keys),
        profile=mr.count(profile.get("revision")),
        retention=mr.count(profile.get("capture_days")),
        profile_error=profile.get("status") == "unavailable",
        totals=mr.metrics([r for call in calls for r in call["attempts"]]),
        calls=calls,
        media=dict(
            images=mr.count(mr.obj(notes.get("media")).get("selected")),
            first_frames=mr.count(mr.obj(notes.get("media")).get("first_frames")),
            image_status=mr.label(mr.obj(notes.get("media")).get("status"), keys),
            intake_bound=mr.count(mr.obj(notes.get("media_intake")).get("bound")),
            intake_waiting=mr.count(mr.obj(notes.get("media_intake")).get("waiting")),
            offered=mr.count(mr.obj(notes.get("sticker")).get("offered")),
            omitted=mr.count(mr.obj(notes.get("sticker")).get("omitted")),
            sticker_status=mr.label(mr.obj(notes.get("sticker")).get("status"), keys),
            tarot_status=mr.label(mr.obj(notes.get("tarot_media")).get("status"), keys),
            expression=mr.label(notes.get("polish"), keys),
        ),
        planning=dict(
            route=mr.label(plan.get("route"), keys),
            intent=mr.label(plan.get("intent"), keys),
            reason=mr.label(l1.get("reason_code") or plan.get("reason_code"), keys),
            recent=mr.count(l0.get("recent")),
            used=mr.count(context.get("recent_kept")),
            planner_only=mr.count(context.get("planner_only")),
            numbered_posts=_numbered_posts(context.get("numbered_posts")),
            clues=mr.count(context.get("clues_kept")),
            needs=mr.count(l1.get("needs")),
            degraded=l1.get("degraded") is True,
            quote=mr.label(context.get("quote_status"), keys),
            previous_bot=context.get("bot_context")
            if type(context.get("bot_context")) is bool
            else None,
            coarse=mr.label(mr.obj(notes.get("l0")).get("coarse"), keys),
            web=plan.get("need_web") is True,
        ),
        retrieval=dict(
            count=mr.count(recall.get("count")),
            candidates=candidates,
            other_chapters=sum(n for n in counts if n is not None)
            if any(n is not None for n in counts)
            else None,
            channels=_counts(recall.get("channels"), keys),
            tiers=_counts(recall.get("tiers"), keys),
            decision=mr.label(mr.obj(notes.get("recall")).get("decision"), keys),
            error=mr.label(recall.get("error"), keys),
        ),
        web=dict(
            requested=web.get("requested") is True or plan.get("need_web") is True,
            calls=mr.count(web.get("calls")),
            hits=mr.count(web.get("hits")),
            provider_calls=mr.count(web.get("provider_calls")),
            cache_hits=mr.count(web.get("cache_hits")),
            compiled=mr.count(web.get("compiled")),
            status=mr.label(web.get("status"), keys),
            outcomes=Counter(
                mr.label(v, keys) or "unknown"
                for v in mr.obj(web.get("results")).values()
            ),
            attempts=[
                dict(
                    status=mr.label(r.get("status"), keys),
                    elapsed=mr.count(r.get("elapsed_ms")),
                    hits=mr.count(r.get("hits")),
                    vendors=[dict(provider=mr.label(p.get("provider"),keys),status=mr.label(p.get("status"),keys),
                                  elapsed=mr.count(p.get("elapsed_ms")),hits=mr.count(p.get("hits")))
                             for p in mr.items(r.get("vendors"))[:4]],
                )
                for r in mr.items(web.get("attempts"))[:6]
            ],
            searches=[
                dict(
                    text=public_text(r["text"], keys)[:512],
                    status=mr.label(r.get("status"), keys),
                )
                for r in mr.items(private.get("searches"))[:6]
                if isinstance(r.get("text"), str)
            ],
        ),
        compiled=dict(
            items=mr.count(packet.get("items")),
            chars=mr.count(packet.get("chars")),
            sections=[
                dict(key=k, chars=mr.count(sections[k]))
                for k in SECTION_ORDER
                if k in sections
            ],
            sizes=sizes,
            materials=materials,
            images=mr.count(packet.get("images")),
        ),
        final=dict(
            text=public[:48000],
            chars=mr.count(old.get("chars")),
            segments=mr.count(old.get("segments")),
            blocked=mr.label(old.get("blocked_reason"), keys),
            truncated=private.get("final_truncated") is True or len(public) > 48000,
        ),
    )


def inspect(cfg, payload):
    if set(payload) != {"account", "room", "id"}:
        raise StudioError("缺少本轮所属账号或群。")
    a, g, uid = payload["account"], payload["room"], payload["id"]
    if not isinstance(uid, str) or not 1 <= len(uid) <= 200:
        raise StudioError("回复记录编号无效。")
    path = db_path(cfg, "paths.world_db")
    keys = credentials(cfg)
    with open_readonly(path) as world:
        world.execute("BEGIN")
        scope = authorize(world, a, g)
        row = _trace(world, scope, uid)
        owner, audience = worklog.identity(world, a, g)
        private, expires, visibility = _private(path, uid, owner, audience)
        labels = world.execute(
            "SELECT a.display_name,g.name FROM accounts a,groups g WHERE a.scope_id=? AND g.scope_id=?",
            (a, g),
        ).fetchone()
        data = _project(world, scope, row, keys, private)
        question = public_text(message_view(row["content"]).text, keys)
        return dict(
            **data,
            id=uid,
            account=a,
            room=g,
            owner=public_text(labels[0], keys),
            group=public_text(labels[1], keys),
            started=row["started_at"],
            status=row["status"],
            sender=public_text(row["sender_name"], keys),
            question=question[:12000],
            question_truncated=len(question) > 12000,
            visibility=visibility,
            expires=expires,
        )
