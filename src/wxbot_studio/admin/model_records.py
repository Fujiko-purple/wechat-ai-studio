"""One projection for context inspection and usage aggregation, including old trace shapes."""

from __future__ import annotations

import json
import math
import re

from ..core.logging import public_text

PURPOSES = {
    "router": "检索规划",
    "reply": "主回复",
    "govern": "知识管家",
    "summary": "成员动态",
    "memo": "滚动备忘",
    "trial": "人设试聊",
    "lab": "检索实验",
    "rehearsal": "群聊预演",
    "other": "其他调用",
}
CODES = {
    "l1": "router",
    "l1_router": "router",
    "router": "router",
    "plan": "router",
    "l4": "reply",
    "l4_reply": "reply",
    "reply": "reply",
    "main": "reply",
    "curator": "govern",
    "governance": "govern",
    "daily": "summary",
}
LABEL = re.compile(r"^[\w\-.:@+ /()]{1,160}$")


def obj(value):
    return value if isinstance(value, dict) else {}


def items(value):
    return (
        [entry for entry in value if isinstance(entry, dict)]
        if isinstance(value, list)
        else []
    )


def parse(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return obj(json.loads(raw))
    except (TypeError, ValueError, RecursionError):
        return {}


def count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def number(value):
    return (
        value
        if type(value) in (int, float) and 0 <= value < 10**12 and math.isfinite(value)
        else None
    )


def label(value, keys=()):
    if (
        not isinstance(value, str)
        or not LABEL.fullmatch(value.strip())
        or "://" in value
    ):
        return ""
    return public_text(value.strip(), keys)


def purpose(value):
    key = value.lower().strip() if isinstance(value, str) else ""
    return CODES.get(key, key if key in PURPOSES else "other")


def _first(*values):
    return next((n for n in map(count, values) if n is not None), None)


def usage(raw):
    raw = obj(raw)
    estimated = raw.get("estimated") is True or raw.get("estimated_tokens") is True
    sent = _first(raw.get("prompt_tokens"), raw.get("input_tokens"), raw.get("input"))
    received = _first(
        raw.get("completion_tokens"), raw.get("output_tokens"), raw.get("output")
    )
    total = _first(raw.get("total_tokens"), raw.get("total"), raw.get("tokens"))
    if sent is not None and received is not None:
        if not sent and not received and total:
            sent = received = None  # legacy schema defaults for an unsplit amount
        elif total is None or total == 0:
            total = sent + received
    return dict(input=sent, output=received, total=total, estimated=estimated)


def record(stage, raw, keys=(), *, source="trace", state=None, fallback=None, calls=1):
    raw, fallback = obj(raw), obj(fallback)
    u = obj(raw.get("usage"))
    status = state or (
        "failed"
        if raw.get("ok") is False
        else "completed"
        if raw.get("ok")
        else "unknown"
    )
    if raw.get("sent") is False:
        calls, status = 0, "skipped"
    provider = raw.get("provider") or u.get("provider") or fallback.get("provider")
    model = (
        raw.get("model_id")
        or raw.get("model")
        or u.get("model_id")
        or fallback.get("model_id")
    )
    return dict(
        purpose=purpose(stage),
        provider=label(provider, keys),
        model=label(model, keys),
        status=status,
        calls=calls,
        source=source,
        reason=label(raw.get("reason_code"), keys),
        input_chars=count(raw.get("input_chars")),
        window=count(raw.get("window")),
        max_output=count(raw.get("max_output_tokens")),
        elapsed=_first(
            raw.get("latency_ms"), raw.get("elapsed_ms"), u.get("latency_ms")
        ),
        **usage(u if calls else {}),
    )


def _legacy_attempts(trace, stage):
    rows = items(trace.get("attempts"))
    tagged = [r for r in rows if purpose(r.get("stage")) == stage]
    if tagged:
        return tagged
    # Earlier versions appended only the *last* unlabelled chain, usually the main reply.
    last = (
        "reply"
        if ("l4" in obj(trace.get("usage")) or obj(trace.get("notes")).get("l4"))
        else "router"
    )
    return [r for r in rows if not r.get("stage")] if stage == last else []


def _metadata(call, notes, stage):
    rows = []
    for msg in items(call.get("messages")):
        role = msg.get("role")
        rows.append(
            dict(
                role=role
                if role in ("system", "user", "assistant", "tool")
                else "unknown",
                chars=count(msg.get("chars")),
            )
        )
    if not rows and stage == "reply" and isinstance(notes.get("roles"), list):
        rows = [
            dict(
                role=role
                if role in ("system", "user", "assistant", "tool")
                else "unknown",
                chars=None,
            )
            for role in notes["roles"][:2048]
        ]
    return dict(
        purpose=stage,
        messages=rows,
        chars=_first(notes.get("chars")),
        images=_first(call.get("images"), notes.get("images")),
        elapsed=_first(call.get("elapsed_ms")),
        output_chars=count(call.get("output_chars")),
        max_output=count(call.get("max_output_tokens")),
        temperature=number(call.get("temperature")),
        no_tools=stage == "reply" and notes.get("tools") is False,
    )


def ledger_row(row, keys=(), *, kind=None):
    extra = parse(row["usage_json"])
    raw = dict(extra)
    for key in ("input_tokens", "output_tokens"):
        raw.setdefault(key, row[key])
    if not any(
        raw.get(k)
        for k in (
            "prompt_tokens",
            "input_tokens",
            "output_tokens",
            "completion_tokens",
            "total_tokens",
            "total",
        )
    ):
        raw = {}  # zero-default columns cannot prove zero billing
    return record(
        kind or row["stage"],
        dict(
            usage=raw,
            provider=row["provider"],
            model=row["model"],
            latency_ms=row["latency_ms"] or extra.get("latency_ms"),
            ok=extra.get("ok"),
            sent=extra.get("sent"),
            reason_code=extra.get("reason_code"),
        ),
        keys,
        source="ledger",
    )


def combine(rows, ledger):
    """The ledger owns billed quantities; preserve the failed/skipped attempts outside it."""
    if not ledger:
        return rows
    used = set()
    added = []
    for billed in ledger:
        candidates = [
            (i, row)
            for i, row in enumerate(rows)
            if i not in used and row["calls"] and row["purpose"] == billed["purpose"]
        ]
        if not candidates:
            added.append(billed)
            continue

        def preference(pair):
            row = pair[1]
            return (
                int(row["model"] == billed["model"] and bool(row["model"])),
                int(row["provider"] == billed["provider"] and bool(row["provider"])),
                int(billed["total"] is not None and row["total"] == billed["total"]),
                int(row["status"] == "completed"),
            )

        i, row = max(candidates, key=preference)
        # A failed request to one target is not proof of a second target's success.
        if (
            row["status"] == "failed"
            and billed["total"] is not None
            and any(
                row[k] and billed[k] and row[k] != billed[k]
                for k in ("provider", "model")
            )
        ):
            added.append(billed)
            continue
        used.add(i)
        if billed["total"] is not None:
            for key in ("input", "output", "total", "estimated", "source"):
                row[key] = billed[key]
        for key in ("model", "provider", "elapsed"):
            if billed[key]:
                row[key] = billed[key]
        if billed["status"] != "unknown":
            row["status"] = billed["status"]
    return rows + added


def turn_calls(trace, keys=(), ledger=(), *, attempt_details=None):
    notes, charges, elapsed = (obj(trace.get(k)) for k in ("notes", "usage", "timings"))
    projections = []
    for stage, k in (("router", "l1"), ("reply", "l4")):
        section = obj(notes.get(k))
        calls = [
            c for c in items(notes.get("calls")) if purpose(c.get("purpose")) == stage
        ]
        raw = obj(charges.get(k)) or obj(charges.get(stage))
        attempts = [
            r for c in calls for r in items(c.get("attempts"))
        ] or _legacy_attempts(trace, stage)
        rows = [record(stage, r, keys, fallback=section) for r in attempts]
        # Attach optional presentation fields before merging ledger rows. Neither
        # a skipped candidate nor a billing-only row should shift diagnostics.
        if attempt_details is not None:
            for row, raw_attempt in zip(rows, attempts):
                row["diagnostics"] = attempt_details(raw_attempt)
        reported = raw and (
            raw.get("reported") is True or usage(raw)["total"] is not None
        )
        if reported and not rows:
            rows.append(
                record(
                    stage,
                    {"usage": raw},
                    keys,
                    source="legacy",
                    state="completed",
                    fallback=section,
                )
            )
        elif reported and rows:
            success = next(
                (r for r in reversed(rows) if r["status"] == "completed"), None
            )
            if success and success["total"] is None:
                success.update(usage(raw))
        charged = [r for r in ledger if r["purpose"] == stage]
        combined = combine(rows, charged)
        if not (combined or calls or section):
            continue
        meta = _metadata(calls[0] if calls else {}, section, stage)
        meta["elapsed"] = _first(
            meta.get("elapsed"), elapsed.get(k), raw.get("latency_ms")
        )
        if stage == "reply":
            meta["output_chars"] = _first(
                meta.get("output_chars"), obj(trace.get("reply")).get("chars")
            )
        projections.append(dict(**meta, attempts=combined))
    other = [r for r in ledger if r["purpose"] not in ("router", "reply")]
    if other:
        projections.append(dict(**_metadata({}, {}, "other"), attempts=other))
    return projections


def metrics(rows):
    sent = [r for r in rows if r["calls"]]
    reported = [r for r in sent if r["total"] is not None and not r["estimated"]]
    return dict(
        calls=sum(r["calls"] for r in sent),
        failed=sum(r["calls"] for r in sent if r["status"] == "failed"),
        skipped=len(rows) - len(sent),
        unknown=sum(r["calls"] for r in sent if r["total"] is None),
        estimated=sum((r["total"] or 0) for r in sent if r["estimated"]),
        total=sum(r["total"] for r in reported),
        input=sum(r["input"] or 0 for r in reported),
        output=sum(r["output"] or 0 for r in reported),
        unsplit=sum(
            max(0, r["total"] - (r["input"] or 0) - (r["output"] or 0))
            for r in reported
        ),
        measured=sum(r["calls"] for r in reported),
    )
