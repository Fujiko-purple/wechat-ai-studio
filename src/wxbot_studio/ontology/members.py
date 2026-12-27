"""成员身份解析 —— sender_wxid 到 Member 对象的唯一入口。

**为什么需要这个模块**：v3 真库里的 messages.sender_wxid 有**两套编码**：

- 早期消息写的是**真实 wxid**（wxid_example_member01）
- 另一批写的是**昵称**（成员甲）

2026-12-11 实测：91,411 条消息里 75,306 条是 wxid、约 16,100 条是昵称。
两套编码在 members 里各对应一行对象，于是同一个群友最多有 **3 个 Member 对象**
（真实 wxid 一行、昵称当 wxid 一行、后来补了简介一行）。

后果不是「看起来乱」，是**说话人卡会空**：在线链路原来只按 wxid = ? 精确查，
昵称那批消息查不到人 → 那位群友的简介、外号、近况就都没进上下文。
实测受影响最多的是群里发言最多的人（8,353 条消息拿不到简介）。

本模块把「sender_wxid → Member」收成一处，按三级降级解析：

1. members.wxid 精确匹配（真实 wxid 走这条）
2. members.display_name 精确匹配（昵称当 wxid 的那批走这条，**不需要改写任何消息**）
3. aliases.alias 精确匹配且目标是 Member（曾用名等，比如「壹」→「成员庚」）

三级都是**精确相等**，不用模糊匹配——身份解析猜错比猜不到更糟。
全部只认 active 对象。

本模块只读，不写库。
"""
from __future__ import annotations

from typing import Any


def nickname_key(sender, name):
    """Some imported rows repeated a display name in the ID field. It cannot prove identity."""
    key = str(sender or "").strip()
    return bool(key and key == str(name or "").strip() and not key.lower().startswith("wxid_"))


def _scalar(conn: Any, sql: str, params: tuple = ()) -> int | None:
    row = conn.execute(sql, params).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


#: 三级解析的 SQL。顺序固定，先命中先返回。
_BY_WXID = (
    "SELECT m.object_id FROM members m JOIN objects o ON o.id = m.object_id"
    " WHERE m.wxid = ? AND o.status = 'active' ORDER BY m.object_id LIMIT 1"
)

_BY_DISPLAY_NAME = (
    "SELECT m.object_id FROM members m JOIN objects o ON o.id = m.object_id"
    " WHERE m.display_name = ? AND o.status = 'active' ORDER BY m.object_id LIMIT 1"
)

_BY_ALIAS = (
    "SELECT a.target_object_id FROM aliases a"
    " JOIN objects o ON o.id = a.target_object_id"
    " WHERE a.alias = ? AND o.object_type = 'member' AND o.status = 'active'"
    " ORDER BY a.id LIMIT 1"
)

#: 解析结果的来源标签，写进 Trace 时能看出是「按 wxid 认出来的」还是「按昵称猜的」。
VIA_WXID = "wxid"
VIA_DISPLAY_NAME = "display_name"
VIA_ALIAS = "alias"


def resolve_member(world: Any, sender_wxid: Any) -> int | None:
    """sender_wxid → Member object_id；认不出来返回 None（陌生人第一次说话是常态）。"""
    return resolve_member_with_via(world, sender_wxid)[0]


def resolve_member_with_via(world: Any, sender_wxid: Any) -> tuple[int | None, str]:
    """同 resolve_member，另外返回命中方式（wxid / display_name / alias / 空串）。"""
    key = "" if sender_wxid is None else str(sender_wxid).strip()
    if not key:
        return None, ""
    found = _scalar(world, _BY_WXID, (key,))
    if found is not None:
        return found, VIA_WXID
    found = _scalar(world, _BY_DISPLAY_NAME, (key,))
    if found is not None:
        return found, VIA_DISPLAY_NAME
    found = _scalar(world, _BY_ALIAS, (key,))
    if found is not None:
        return found, VIA_ALIAS
    return None, ""
