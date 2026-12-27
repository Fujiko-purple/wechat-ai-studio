"""只核对长消息开头的连续编号。编号不表示主题、作者或资料完整性。"""

from __future__ import annotations

import re
import unicodedata

from ..ontology.members import nickname_key
from .grounding import CHAPTER_RE, parse_chapter_order

MIN_POST = 128
MAX_PAUSE_MS = 2 * 60 * 60 * 1000


def order_number(text):
    start = unicodedata.normalize("NFKC", text[:96]).lstrip()
    if CHAPTER_RE.match(start):
        return parse_chapter_order(start)
    digits = re.match(r"([1-9][0-9]{0,5})(?![0-9])", start)
    return int(digits[1]) if digits else None


def post_gap(rows, selected):
    """主回复时间线与规划节选之间，最长一组连续编号的可见数量差异。

    每位发言人单独计数，允许其他人插话。只读取已授权的时间线，
    不传递身份、原话、序号值或标识。长度相同时取最近的一组。
    """
    shown = set(selected)
    if len(shown) == len(rows):
        return None
    runs = {}
    best = None
    for i, row in enumerate(rows):
        if (
            row.get("is_self")
            or row.get("nickname_only")
            or row.get("planner_only")
            or row.get("outside_window")
            or row.get("msg_type", "text") != "text"
            or row.get("message_view", "plain") != "plain"
        ):
            continue
        body = row.get("text")
        actor = row.get("sender_wxid")
        stamp = row.get("ts_ms")
        if (
            not isinstance(body, str)
            or len(body) < MIN_POST
            or not isinstance(actor, str)
            or not actor.strip()
            or nickname_key(actor, row.get("sender_display"))
            or type(stamp) is not int
            or stamp <= 0
        ):
            continue
        number = order_number(body)
        if number is None or not 1 <= number <= 1_000_000:
            continue
        prev = runs.get(actor)
        total, kept = 1, int(i in shown)
        if prev and number == prev[0] + 1 and 0 < stamp - prev[1] <= MAX_PAUSE_MS:
            total += prev[2]
            kept += prev[3]
        runs[actor] = (number, stamp, total, kept)
        if total >= 3 and kept < total and (best is None or total >= best[0]):
            best = (total, kept)
    return best
