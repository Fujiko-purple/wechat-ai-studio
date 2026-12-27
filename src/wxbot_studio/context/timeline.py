"""One chronological window per group. Labels are local to a request, never public IDs."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..ontology.members import nickname_key


def display(value, fallback=""):
    """A display field cannot add a second speaker, section or line."""
    text = " ".join(str(value or "").split())
    if not text or "wxid_" in text.lower() or "@chatroom" in text.lower():
        return fallback
    return text[:96].translate(str.maketrans("【】[]", "〔〕（）"))


@dataclass(frozen=True)
class TurnInfo:
    asker: str = ""
    room: str = ""
    bot: str = ""
    at_ms: int | None = None
    zone: str = "Asia/Shanghai"
    quote_requested: bool = False
    nickname_only: bool = False

    def _local_stamp(self, at_ms):
        if at_ms is None:
            return None
        try:
            zone = ZoneInfo(self.zone)
        except (ZoneInfoNotFoundError, TypeError, ValueError):
            zone = timezone.utc
        try:
            return datetime.fromtimestamp(int(at_ms) // 1000, zone)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def local_time(self):
        stamp = self._local_stamp(self.at_ms)
        return f"{stamp:%Y-%m-%d %H:%M:%S %z}" if stamp else ""

    def line_time(self, at_ms, previous_day=None, *, cross_day=False):
        """Retain exact time, restating the date and offset at each change, including DST."""
        stamp = self._local_stamp(at_ms)
        if not stamp:
            return "时间未知", None
        day = stamp.date(), stamp.utcoffset()
        clock = f"{stamp:%H:%M:%S}"
        if millis := int(at_ms) % 1000:
            clock += f".{millis:03d}"
        # On a multi-day timeline, keep the speaker and the calendar reference on the same line.
        current = self._local_stamp(self.at_ms)
        if current:
            age = (current.date() - stamp.date()).days
            if age >= 14:
                # Older archives are easier to read as a date than as a four-digit day offset.
                if day != previous_day:
                    clock = f"周{'一二三四五六日'[stamp.weekday()]} {clock}"
            elif age > 0 or (age == 0 and (cross_day or previous_day and day != previous_day)):
                label = {0: "今天", 1: "昨天", 2: "前天"}.get(age, f"{age}天前")
                # Local calendar weeks begin on Monday, regardless of month or year boundaries.
                week_age = (age + 6 - current.weekday()) // 7
                week = {0: "本周", 1: "上周"}.get(week_age, "周")
                clock = f"{label} {week}{'一二三四五六日'[stamp.weekday()]} {clock}"
        if day != previous_day:
            clock = f"{stamp:%Y-%m-%d} {clock} {stamp:%z}"
        return clock, day

    def different_day(self, at_ms):
        now, then = self._local_stamp(self.at_ms), self._local_stamp(at_ms)
        return bool(now and then and now.date() != then.date())

    def describe(self, quote="", *, tied=False, cross_day=False, unverified=False):
        parts = ["提问人：" + display(self.asker, "称呼未知")]
        if room := display(self.room):
            parts.append("所在群：" + room)
        if bot := display(self.bot):
            parts.append("机器人：" + bot)
        if when := self.local_time():
            parts.append("提问时间：" + when + "（群聊短时间沿用上方日期和时区，Z 表示 UTC）")
        if quote:
            parts.append("本次引用：" + quote)
        elif self.quote_requested:
            parts.append("本次引用：未取得可见原文，不推测内容")
        if unverified or self.nickname_only:
            parts.append("仅昵称的发言无法确认身份，不能据此认定同名者是同一个人或不同的人")
        if tied:
            parts.append("同一时间戳按归档顺序列出，无法据此确认发送先后")
        if cross_day and (today := self._local_stamp(self.at_ms)):
            parts.append(f"今天是本周{'一二三四五六日'[today.weekday()]}，每周一换周。先找对应发言人，按该句旁的日期理解时间，"
                         "再换算到提问当天。引用原话时不改写。")
        return "　".join(parts)


def identify(rows, *, sender="", name=""):
    """Annotate a fresh read only. No global identity guesses based on matching nicknames."""
    aliases = defaultdict(dict)
    nickname_only = nickname_key(sender, name)
    actor = "" if nickname_only else str(sender or "")
    asker = display(name)[:80]
    if not asker and actor:
        asker = next((display(m["sender_display"])[:80] for m in reversed(rows)
                      if m.get("sender_wxid") == actor and not m.get("nickname_only")
                      and display(m.get("sender_display")) not in ("", "群成员")), "")
    if not asker:
        asker = "称呼未知"
    for m in rows:
        who = m.get("sender_wxid")
        label = display(m.get("sender_display"), "群成员")[:80]
        if who and not m.get("is_self") and not m.get("nickname_only"):
            aliases[label].setdefault(who, len(aliases[label]) + 1)
    if actor:
        aliases[asker].setdefault(actor, len(aliases[asker]) + 1)

    def name_for(label, key):
        if len(aliases[label]) <= 1:
            return label
        if key not in aliases[label]:
            return label + "（同名，身份未知）"
        return f"{label}（同名{aliases[label][key]}）"

    for m in rows:
        who = m.get("sender_wxid")
        label = display(m.get("sender_display"), "群成员")[:80]
        if m.get("is_self"):
            continue
        if m.get("nickname_only"):
            m["sender_display"] = label + "（仅昵称）"
            continue
        m["sender_display"] = name_for(label, who)
        if actor and who == actor:
            m["is_asker"] = True
    if nickname_only:
        return asker + "（仅昵称，身份未核实）"
    if not actor and aliases.get(asker):
        return asker + "（身份未核实）"
    return name_for(asker, actor)


def message_limit(value):
    """The account may inherit a custom startup window. Invalid values fall back to 100."""
    return value if type(value) is int and value > 0 else 100


def planner_rows(recent, reply_count):
    """Flag only the prefix unavailable to the responder. Never change the L4 suffix."""
    start = max(0, len(recent) - max(0, reply_count))
    # A quote outside the reply suffix is delivered separately, never counted as a post in it.
    return [row if i >= start else
            dict(row, outside_window=True) if row.get("quoted") else dict(row, planner_only=True)
            for i, row in enumerate(recent)]


def window(recent, count):
    """A visible direct quote may lie inside L1's window but outside L4's, or vice versa."""
    start = max(0, len(recent) - max(0, count))
    earlier = [dict(row, outside_window=True) for row in recent[:start] if row.get("quoted")]
    return [*earlier, *recent[start:]]
