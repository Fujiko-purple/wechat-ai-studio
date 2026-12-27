"""Group reply preferences stored alongside existing group settings."""

import json

from ..storage import worklog

DEFAULT = dict(paused=False, names=[], require_mention=True, cooldown_seconds=0)


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT):
        raise ValueError("群回复规则字段不完整。")
    if type(value["paused"]) is not bool or type(value["require_mention"]) is not bool:
        raise ValueError("请明确选择暂停状态和呼叫方式。")
    names = value["names"]
    if (not isinstance(names, list) or len(names) > 12
            or any(not isinstance(s, str) or not s.strip() or len(s) > 40
                   or any(ord(c) < 32 for c in s) for s in names)):
        raise ValueError("称呼最多 12 个，每个 1 至 40 字。")
    cooldown = value["cooldown_seconds"]
    if type(cooldown) is not int or not 0 <= cooldown <= 3600:
        raise ValueError("回复间隔应为 0 至 3600 秒。")
    return dict(value, names=list(dict.fromkeys(s.strip() for s in names)))


def read(world, room):
    row = world.execute("SELECT settings_json FROM groups WHERE scope_id=?", (room,)).fetchone()
    if row is None:
        raise ValueError("当前群不存在。")
    try:
        settings = json.loads(row[0])
        if not isinstance(settings, dict):
            raise ValueError()
        cutoff = settings.get("reply_resume_after_ms", 0)
        if type(cutoff) is not int or cutoff < 0:
            raise ValueError()
        value = validate(settings.get("reply_policy", dict(DEFAULT)))
    except (ValueError, TypeError):
        raise ValueError("群回复规则无法读取，请检查群设置。") from None
    return value, settings, worklog.digest(settings)


def effective(world, room, names=(), require_mention=True):
    value, settings, _ = read(world, room)
    if "reply_policy" not in settings:
        value = dict(value, require_mention=require_mention)
    return dict(value, names=tuple(value["names"] or names),
                resume_after_ms=settings.get("reply_resume_after_ms", 0))
