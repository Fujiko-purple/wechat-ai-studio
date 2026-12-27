"""Applied conversation notes and their original-message boundaries live in world.db."""

import hashlib
import json

from ..storage import worklog
from ..storage.schema_world import utc_now_iso

MAX_TEXT = 24000
COLUMNS = "rowid AS position,msg_uid,ts_ms,sender_name,sender_wxid,content,quote_uid"


def current(world, account, room):
    worklog.identity(world, account, room)
    row = world.execute("SELECT settings_json FROM groups WHERE scope_id=?", (room,)).fetchone()
    settings = json.loads(row[0])
    value = settings.get("rolling_memos", {}).get(str(account), {})
    return dict(revision=0, text="", enabled=False, count=0, through=None,
                start_ms=0, digest="", updated_ms=0, history=[]) | value, settings


def basis(value):
    return worklog.digest(value)


def source_digest(world, room, start_ms, through):
    if through is None:
        return "", 0
    h = hashlib.sha256()
    count = 0
    for row in world.execute(
        f"SELECT {COLUMNS} FROM messages WHERE group_scope_id=? AND ts_ms>=? "
        "AND (ts_ms<? OR (ts_ms=? AND rowid<=?)) ORDER BY ts_ms,rowid",
        (room, start_ms, through[0], through[0], through[1]),
    ):
        h.update(worklog.encode(list(row)).encode("utf-8"))
        h.update(b"\n")
        count += 1
    return h.hexdigest(), count


def verify(world, room, record):
    actual = source_digest(world, room, record["start_ms"], record["through"])
    if actual != (record["digest"], record["count"]):
        raise worklog.Conflict("已覆盖的原话发生变化或补入了更早消息，请重新核对备忘范围。")


def apply(world, account, room, expected, draft, text, *, enabled=True, now, draft_id=None):
    if not isinstance(text, str) or len(text) > MAX_TEXT:
        raise ValueError("备忘正文应在 24000 字以内。")
    if type(enabled) is not bool:
        raise ValueError("请选择备忘启用状态。")
    if world.in_transaction:
        raise RuntimeError("备忘保存需要独立事务。")
    world.execute("BEGIN IMMEDIATE")
    try:
        previous, settings = current(world, account, room)
        applications = previous.get("applied_drafts", [])
        receipt = next((r for r in applications if r["id"] == draft_id), None)
        if receipt:
            if receipt["text_digest"] != worklog.digest(text.strip()):
                raise worklog.Conflict("这份草稿已经应用，请从当前备忘编辑新的修订。")
            world.commit()
            return previous
        if basis(previous) != expected:
            raise worklog.Conflict("备忘已被其他操作更新，请重新载入。")
        verify(world, room, draft)
        history = previous["history"][-19:]
        if previous["revision"]:
            history.append({k: v for k, v in previous.items() if k not in ("history", "applied_drafts")})
        record = dict(
            revision=previous["revision"] + 1, text=text.strip(), enabled=enabled,
            count=draft["count"], digest=draft["digest"], start_ms=draft["start_ms"],
            through=draft["through"], updated_ms=now, history=history,
        )
        if draft_id:
            applications = [*applications[-19:], dict(id=draft_id,
                revision=record["revision"], text_digest=worklog.digest(text.strip()))]
        if applications:
            record["applied_drafts"] = applications
        settings.setdefault("rolling_memos", {})[str(account)] = record
        world.execute("UPDATE groups SET settings_json=?,updated_at=? WHERE scope_id=?",
                      (worklog.encode(settings), utc_now_iso(), room))
        world.commit()
        return record
    except BaseException:
        world.rollback()
        raise


def read_for_turn(world, account, room, *, before_ms, recent):
    """A later correction and a memo overlapping the recent window cannot enter an older turn."""
    value, _ = current(world, account, room)
    if not value["enabled"] or not value["text"] or value["updated_ms"] >= before_ms:
        return None
    end = value["through"]
    if end and (end[0] >= before_ms or any(
        int(r.get("ts_ms") or 0) <= end[0] for r in recent
    )):
        return None
    verify(world, room, value)
    first_ms = world.execute(
        "SELECT min(ts_ms) FROM messages WHERE group_scope_id=? AND ts_ms>=? AND ts_ms<=?",
        (room, value["start_ms"], end[0]),
    ).fetchone()[0] if end else None
    return dict(text=value["text"], revision=value["revision"],
                from_ms=first_ms, through_ms=end[0] if end else None,
                covered=value["count"], updated_ms=value["updated_ms"],
                source="管理员核对的窗口外备忘，按原始群消息范围追溯")
