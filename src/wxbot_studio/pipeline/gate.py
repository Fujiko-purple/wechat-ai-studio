"""pipeline.gate · 入站准入门（回答「这条消息轮到我们说话吗」）。

状态：M0 实现（纯函数，零 IO）。

职责：
- 判断一条入站消息是否触发回复：自己发的、空消息、纯噪声、纯媒体、没 @ 且群聊要求 @ 的一律跳过
- 给出稳定的 reason_code（进 TurnTrace，便于事后统计「为什么没回」）
- 剥掉 @ 前缀，得到真正要回答的问题

不做：
- 不解析作用域、不读库（那是 context.grounding 的 L0）
- 不做内容审核、不做意图判断（那是 L1）
- 不发送任何东西

契约：母文档 §10.1（L0 之前的准入）；reason_code 见 §16.2
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

import re
from dataclasses import dataclass, field

#: 图片/表情/语音等占位标记：只有这些内容时，文字回复没有意义。
MEDIA_TOKENS: tuple[str, ...] = ("[图片]", "[表情]", "[视频]", "[语音]", "[文件]", "[动画表情]", "[链接]")

#: 纯噪声：空白、标点、单字表情符号。
_WORDLIKE = re.compile(r"[\w\u4e00-\u9fff]")


@dataclass(frozen=True)
class GateDecision:
    """准入结论。should_reply 为假时 reason_code 说明原因。"""

    should_reply: bool
    reason_code: str
    question: str = ""
    at_names: tuple[str, ...] = ()
    notes: dict[str, object] = field(default_factory=dict)


def is_media_only(text: str) -> bool:
    """去掉媒体占位后是否还有文字。"""
    body = str(text or "")
    for token in MEDIA_TOKENS:
        body = body.replace(token, " ")
    return not _WORDLIKE.search(body)


#: 裸名字（没有 @）只在正文前部算「在叫它」，避免长文里顺口提到名字就误判。
#: 实测校准：影子跑真实点名里存在「先说一大段再叫人」的句式（称呼落在第 45 字），
#: 所以带 @ 的称呼按结构化信号处理、允许出现在正文任意位置；裸名字仍然只看开头。
MENTION_SCAN_WINDOW = 40


def detect_mention(text: str, names: tuple[str, ...]) -> tuple[str, str | None]:
    """返回 (剥掉称呼之后的正文, 被叫的名字)。

    两档信号，强弱不同：
      1 形如「@名字」的：微信里 @ 是结构化动作，几乎不会出现在随口一提里，
        所以允许它在正文任意位置（实测存在「先说一大段、最后才 @」的句式）。
      2 只有裸名字的：只在正文开头 MENTION_SCAN_WINDOW 字内算数，
        避免「示例助手说过……」这种引用被误判成在叫它。
    """
    body = str(text or "")
    for name in names:
        if not name:
            continue
        for pattern in (f"@{name}", f"@ {name}"):
            idx = body.find(pattern)
            if idx != -1:
                rest = (body[:idx] + body[idx + len(pattern) :]).strip()
                return rest, name
    for name in names:
        if not name:
            continue
        idx = body.find(name)
        if 0 <= idx <= MENTION_SCAN_WINDOW:
            rest = (body[:idx] + body[idx + len(name) :]).strip()
            return rest, name
    return body.strip(), None

def evaluate_incoming(
    message: dict,
    *,
    reply_names: tuple[str, ...] = (),
    require_mention: bool = True,
    is_group: bool = True,
    recent_uids: frozenset[str] = frozenset(),
    user_text_key: str = "content",
    uid_key: str = "msg_uid",
) -> GateDecision:
    """判断是否该回复。纯函数：同样的入参永远同样的结论（可重放）。"""
    uid = str(message.get(uid_key) or "")
    notes: dict[str, object] = {"uid": uid}

    if recent_uids and uid and uid in recent_uids:
        return GateDecision(False, "skip_duplicate", notes=notes)

    if int(message.get("is_own") or 0):
        return GateDecision(False, "skip_self_message", notes=notes)

    raw = str(message.get(user_text_key) or "")
    view = message_view(raw)
    text = view.text.strip()
    if not view.spoken and view.kind != "plain":
        return GateDecision(False, "skip_media_only", notes=notes)
    if not text:
        return GateDecision(False, "skip_empty", notes=notes)

    if is_media_only(text):
        notes["media_only"] = True
        return GateDecision(False, "skip_media_only", notes=notes)

    names = tuple(name for name in reply_names if name)
    question, at_name = detect_mention(text, names)
    notes["mention"] = at_name or ""

    if not _WORDLIKE.search(question or ""):
        return GateDecision(False, "skip_noise", notes=notes)

    if is_group and require_mention and at_name is None:
        return GateDecision(False, "skip_no_mention", notes=notes)

    if not question:
        question = text

    return GateDecision(
        True,
        "reply_mentioned" if at_name else "reply_direct",
        question=question,
        at_names=(at_name,) if at_name else (),
        notes=notes,
    )