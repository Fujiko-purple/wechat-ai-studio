"""只投影微信消息的可见文字。绝不读取网址、附件、凭据、媒体属性或嵌套消息正文作为发言。"""

from __future__ import annotations

from dataclasses import dataclass
import re
from xml.etree import ElementTree


@dataclass(frozen=True, slots=True)
class Reference:
    group: str
    sender: str
    second: int
    content: str


@dataclass(frozen=True, slots=True)
class MessageText:
    text: str
    kind: str = "plain"
    reference: Reference | None = None

    @property
    def spoken(self):
        return self.kind in ("plain", "reply") and bool(self.text.strip())


_ENVELOPE = re.compile(
    r"^(?:<msg(?:\s|>)|<appmsg(?:\s|>)|<\?xml\b|<!DOCTYPE\s+msg\b)", re.I
)
_MEDIA = {
    "emoji": "[表情]",
    "img": "[图片]",
    "voicemsg": "[语音]",
    "videomsg": "[视频]",
    "location": "[位置]",
}
_CARD = {
    "5": "[分享]",
    "6": "[文件]",
    "24": "[笔记]",
    "2000": "[转账]",
    "2001": "[红包]",
}
_UNKNOWN = MessageText("[未能读取的消息]", "unreadable")
_MAX_PACKET = 256 * 1024


def _reference(app):
    ref = app.find("refermsg")
    if ref is None or ref.findtext("type") != "1":
        return None
    second = ref.findtext("createtime") or ""
    content = ref.findtext("content") or ""
    sender = ref.findtext("chatusr") or ""
    group = ref.findtext("fromusr") or ""
    if (
        not re.fullmatch("[1-9][0-9]{0,10}", second)
        or not content.strip()
        or not sender
        or not group
        or _ENVELOPE.match(content.lstrip())
    ):
        return None
    # 匹配条件只供本地回核，不能直接展示或发给模型。
    return Reference(group, sender, int(second), content)


def visible(content: str | None) -> MessageText:
    raw = content or ""
    body = raw.lstrip("\ufeff \r\n\t")
    if not _ENVELOPE.match(body):
        return MessageText(raw)
    if (
        len(body) > _MAX_PACKET
        or "\x00" in body
        or "<!DOCTYPE" in body.upper()
        or "<!ENTITY" in body.upper()
    ):
        return _UNKNOWN
    try:
        root = ElementTree.fromstring(body)
    except (ElementTree.ParseError, ValueError, LookupError, OverflowError):
        return _UNKNOWN
    if root.tag not in ("msg", "appmsg"):
        return _UNKNOWN
    app = root if root.tag == "appmsg" else root.find("appmsg")
    if app is None:
        for tag, label in _MEDIA.items():
            if root.find(tag) is not None:
                return MessageText(label, "media")
        return _UNKNOWN
    kind = app.findtext("type")
    if kind != "57":
        return MessageText(_CARD.get(kind, "[分享消息]"), "card")
    title = app.find("title")
    if (
        title is None
        or len(title)
        or len(app.findall("title")) != 1
        or not (title.text or "").strip()
    ):
        return _UNKNOWN
    if _ENVELOPE.match(title.text.lstrip()):
        return _UNKNOWN
    return MessageText(title.text, "reply", _reference(app))
