"""Summaries of immutable per-piece receipts, scoped to one authorized room."""

from __future__ import annotations

from ..core.message_text import visible as message_view

from datetime import datetime, time
from . import manifest
from .workspace import binding


def batches(items):
    """No names, message identifiers or excerpts in the preflight breakdown."""
    result = []
    for batch in items:
        if not batch:
            continue
        result.append(
            dict(
                messages=len({p.uid for p in batch}),
                pieces=len(batch),
                chars=sum(len(p.text) for p in batch),
                first=batch[0].ts,
                last=batch[-1].ts,
                split=[
                    dict(part=p.part + 1, total=p.parts) for p in batch if p.parts > 1
                ],
            )
        )
    return result


def _state(log, bucket):
    # A concurrent task must not expose an origin without the corresponding receipts.
    with log.open() as conn:
        if conn is None:
            return "", {}
        conn.execute("BEGIN")
        origin = conn.execute(
            "SELECT since FROM origins WHERE bucket=?", (bucket,)
        ).fetchone()
        if not origin:
            return "", {}
        result = {}
        for uid, stamp, part in conn.execute(
            "SELECT uid,stamp,part FROM receipts WHERE bucket=?", (bucket,)
        ):
            result.setdefault(uid, {}).setdefault(stamp, set()).add(part)
        return origin[0], result


def report(world, scope, log, bucket, tz, *, now):
    """Only current records at the requested scope and cut-off. Never advance an origin."""
    since, receipts = _state(log, bucket)
    begin = (
        int(
            datetime.combine(manifest._date(since), time.min, tzinfo=tz).timestamp()
            * 1000
        )
        if since
        else 0
    )
    counts = dict(
        total=0, complete=0, partial=0, changed=0, new=0, pieces=0, done_pieces=0
    )
    first = last = oldest = latest_checked = None
    days = {}
    gap_count = 0
    skipped = world.execute(
        "SELECT COUNT(*) FROM messages WHERE group_scope_id=? AND ts_ms<?",
        (scope.group_scope_id, min(begin, now)),
    ).fetchone()[0]
    # Avoid reading message bodies on a pristine workspace.
    columns = (
        manifest.COLUMNS
        if receipts
        else f"m.ts_ms, m.msg_uid, length(m.content) AS chars, CASE WHEN length(m.content)>{manifest.BATCH_CHARS} THEN m.content END AS content"
    )
    rows = world.execute(
        "SELECT "
        + columns
        + " FROM messages m WHERE group_scope_id=? AND ts_ms>=? AND ts_ms<? "
        "ORDER BY ts_ms DESC, msg_uid DESC",
        (scope.group_scope_id, begin, now),
    )
    for row in rows:
        uid, stamp = row["msg_uid"], row["ts_ms"]
        day = datetime.fromtimestamp(stamp / 1000, tz).date().isoformat()
        if day not in days:
            days[day] = dict(
                day=day, total=0, complete=0, partial=0, changed=0, new=0, earlier=0
            )
        stats = days[day]
        if last is None:
            last = stamp
        first = stamp
        versions = receipts.get(uid)
        parts = manifest.part_count(len(message_view(row["content"]).text) if row["content"] is not None else row["chars"])
        checked = versions.get(manifest.source_stamp(row), set()) if versions else set()
        done = sum(0 <= part < parts for part in checked)
        counts["pieces"] += parts
        counts["done_pieces"] += done
        if done and latest_checked is None:
            latest_checked = stamp
        state = (
            "complete"
            if done == parts
            else "partial"
            if done
            else "changed"
            if versions
            else "new"
        )
        if state != "complete":
            oldest = stamp
        if state == "new" and latest_checked is not None and stamp < latest_checked:
            gap_count += 1
            stats["earlier"] += 1
        for entry in (counts, stats):
            entry["total"] += 1
            entry[state] += 1
    # No claims about messages not yet archived, or about the contents of missing/deleted records.
    again = manifest.authorize(world, scope.account_scope_id, scope.group_scope_id)
    if again != scope or bucket != binding(world, again):
        raise manifest.Problem("范围发生变化，请重新选择群。", 403)
    calendar = list(days.values())
    return dict(
        **counts,
        since=since,
        before_origin=skipped,
        first=first,
        last=last,
        earliest_pending=oldest,
        through=latest_checked,
        pending=counts["total"] - counts["complete"],
        earlier=gap_count,
        days=calendar,
        as_of=now,
        today=datetime.fromtimestamp(now / 1000, tz).date().isoformat(),
        timezone=str(tz),
    )
