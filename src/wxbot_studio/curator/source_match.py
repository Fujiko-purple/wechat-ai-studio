"""Find possible origins by overlapping the entry's own words with real, visible message text."""

from __future__ import annotations

from ..core.message_text import visible as message_view

from ..ontology import repo
from ..search import tokenizer
from . import activity, evidence_tools

MAX_CANDIDATES = 2400
MAX_WINDOW = 440
MAX_QUOTE = 64


def _samples(text):
    if len(text) <= 3000:
        return [text]
    return [
        text[:1000],
        text[len(text) // 2 - 500 : len(text) // 2 + 500],
        text[-1000:],
    ]


def _longest(text, fields):
    # Keep the best length across starting points. Only extend a hit, with no cross-field joins.
    longest = field = ""
    for key, source in fields:
        for start in range(len(text)):
            n = len(longest) + 1
            if start + n > len(text):
                break
            if text[start : start + n] not in source:
                continue
            while (
                n < MAX_QUOTE
                and start + n < len(text)
                and text[start : start + n + 1] in source
            ):
                n += 1
            field, longest = key, text[start : start + n]
            if n == MAX_QUOTE:
                return field, longest
    return field, longest


def rank(inv, obj, base, params):
    """This never queries object_sources. Later same-score occurrences do not outrank earlier ones."""
    names = list(
        dict.fromkeys(
            n.strip("《》 ")[:100]
            for n in [obj["name"], *obj["aliases"]]
            if 2 <= len(n.strip("《》 ")) and activity.safe_text(n) == n
        )
    )[:4]
    row = repo.get_object(inv.world, obj["id"], scope_set=inv.scope)
    fields = [
        (key, sample)
        for key in evidence_tools._FIELDS[obj["kind"]]
        for sample in _samples(row.get(key) or "")
        if sample.strip()
    ]
    if not names or not fields:
        return [], False, False
    shortened = any(
        len(row.get(k) or "") > 3000 for k in evidence_tools._FIELDS[obj["kind"]]
    )
    tokens = {token for _, s in fields for token in tokenizer.tokens(s)}
    parts, bindings = [], dict(params, limit=MAX_CANDIDATES + 1)
    for i, name in enumerate(names):
        parts.append(f"instr(lower(m.content),lower(:n{i}))>0")
        bindings[f"n{i}"] = name
    rows = inv.world.execute(
        base + " AND (" + " OR ".join(parts) + ") ORDER BY ts_ms,msg_uid LIMIT :limit",
        bindings,
    )
    found = []
    truncated = False
    for msg in rows:
        if len(found) >= MAX_CANDIDATES:
            truncated = True
            break
        body = message_view(msg["content"])
        text = body.text.strip()
        if not body.spoken or not any(term.lower() in text.lower() for term in names):
            continue
        hit = min(
            (i for term in names if (i := text.lower().find(term.lower())) >= 0),
            default=0,
        )
        start = max(0, min(hit - 120, len(text) - MAX_WINDOW))
        window = text[start : start + MAX_WINDOW]
        field, common = _longest(window, fields)
        complete = len(text) > 0 and len(text) <= MAX_QUOTE and len(common) == len(text)
        terms = len(set(tokenizer.tokens(window)) & tokens)
        rank = (-len(common), -int(complete), -terms, len(text))
        found.append((rank, msg["msg_uid"], field, common))
    found.sort(key=lambda x: x[0])
    return found, truncated, shortened
