"""access.media · 媒体标记识别与 media_meta_json 组装（只记元数据）。

状态：M0 实现（W4 分片 A）。不落任何媒体字节。

职责：
- detect_media_kind(content)：从微信正文标记（[图片]/[表情包]/[视频]/[语音]/[文件]/wxgf…）识别媒体类型
- build_media_meta(content, msg_type=...)：产出写进 messages.media_meta_json 的字典
- is_media_only(content)：判断这条消息是否「除了媒体什么都没有」（正文无实义）

不做：
- 不复制、不缓存、不解码任何媒体字节（§5.3.2：当前不把数 GB 原始媒体重复复制进本仓库）
- 不承诺微信缓存路径长期存在（缓存清理后原始媒体可能不可恢复）
- 不发明内容哈希：拿不到字节就不填 sha256（宁可空着，也不编造）

契约：母文档 §5.3.2；docs/contracts/access-event.md；docs/contracts/database-schema.md §2.3
"""
from __future__ import annotations

import re

from wxbot_studio.access.normalize import normalize_content

#: 本模块认得的媒体类型。msg_type 直接用这些字面量，不做二次映射（避免出现两套词汇表）。
MEDIA_KINDS = ("image", "sticker", "video", "voice", "file", "wxgf")

#: 写进 media_meta_json 的固定说明：它是缓存引用，不是归档。
CACHE_NOTE = "微信缓存路径引用，不保证长期存在；缓存清理后原始媒体可能不可恢复（§5.3.2）"
#: 明确记录「本仓库没有保存字节」，供以后的运维一眼看出不是漏拷。
NO_BYTES_NOTE = "本仓库不复制媒体字节，只记元数据（§5.3.2）"

#: 标记词 -> 类型。顺序即优先级：先判更具体的「表情包」，再判泛化的「表情」。
#: 注意：微信的单个表情文本标记（[愉快]/[OK]/[旺柴]）不算媒体，它们是文本；只有
#: 「表情包 / 动画表情 / 表情:<名字>」这类整包表情才算 sticker。
_MARKER_KEYWORDS = (
    ("动画表情", "sticker"),
    ("表情包", "sticker"),
    ("表情:", "sticker"),
    ("图片", "image"),
    ("视频", "video"),
    ("语音", "voice"),
    ("文件", "file"),
)

#: 正文开头的方括号标记，如 [图片] / [表情:嫌弃] / [语音消息 - 转文字失败: Silk 解码失败]。
_LEADING_TAG_RE = re.compile(r"^\[([^\[\]]{1,60})\]")
#: 整条正文只由若干方括号标记组成（[图片] / [表情包] / [愉快] 这种）。
_ALL_TAGS_RE = re.compile(r"^(?:\[[^\[\]]{1,60}\])+$")
#: wxgf 是微信新的原图容器；v3 库里目前没有命中，但识别规则要提前留好。
_WXGF_RE = re.compile(r"wxgf", re.IGNORECASE)
#: wxgf 引用体：<wxgf ...> / wxgf://... —— 带别的前后文时只能算「含媒体」，不算「纯媒体」。
_WXGF_ONLY_RE = re.compile(r"^(?:<wxgf[^<>]*>|wxgf://\S+)$", re.IGNORECASE)


def _leading_tag(text: str):
    """取正文开头的方括号标记内容（不含方括号）；没有则 None。"""
    m = _LEADING_TAG_RE.match(text)
    return m.group(1) if m else None


def _tag_to_kind(tag: str):
    """把一个标记内容映射成媒体类型；不是媒体返回 None。"""
    for keyword, kind in _MARKER_KEYWORDS:
        if tag.startswith(keyword):
            return kind
    return None


def detect_media_kind(content):
    """识别正文里的媒体类型；不是媒体返回 None。

    判定顺序（为什么这样排）：
      1. wxgf 引用优先——它可能同时带着 [图片] 标记，原图容器更具体
      2. 开头的方括号标记：微信把媒体放在正文最前面，正文其余部分可能是配文
      3. 只有「开头就是标记」才算：正文中部出现的 [图片] 是引用别人消息的文字，不是本条媒体

    输入先过 normalize_content（NFKC 会把全角冒号归一成半角，否则 [表情包：xx] 认不出来）。
    """
    text = normalize_content(content)
    if not text:
        return None
    if _WXGF_RE.search(text) and (text.lower().startswith("wxgf") or text.startswith("<wxgf")):
        return "wxgf"
    tag = _leading_tag(text)
    if tag is None:
        return None
    return _tag_to_kind(tag)


def is_media_only(content) -> bool:
    """整条正文只有媒体（没有一句实义文字）。

    用来给检索/摘要做「这条没有可用文本」的判断；纯表情包也算纯媒体。
    [疑问][引用 成员丁：[链接]] 这种不算：它带引用正文，属于文本。
    """
    text = normalize_content(content)
    if not text:
        return False
    if detect_media_kind(text) is None:
        return False
    if _WXGF_ONLY_RE.match(text):
        return True
    if _ALL_TAGS_RE.match(text):
        # 全部由方括号标记组成：只要其中有一个不是媒体标记，就说明这条带实义正文。
        for tag in _LEADING_TAG_RE.findall(text):
            if _tag_to_kind(tag) is None:
                return False
        return True
    return False


def build_media_meta(content, *, msg_type) -> dict:
    """组装 messages.media_meta_json 的内容（只放元数据，绝不放字节）。

    字段说明：
      kind            识别出的媒体类型；None 表示「这条不是媒体」（此时仍返回完整结构，便于统一写入）
      msg_type        调用方给的 msg_type（原样回写，便于对账）
      marker          命中的标记文本（如 [图片]），None 表示没命中
      cache_path      微信缓存路径；当前一律 None——本仓库不持有一份本地媒体副本
      note            固定说明，告诉运维「这是缓存引用，不保证长期存在」
      bytes_stored    恒为 False，明确「没有字节」是设计决定，不是漏拷
      sha256 / md5    拿不到字节就是 None，不编造（§5.3.2「可用时」才记）
      size_bytes      同上
      decoded_status  解码状态；本波不做解码，恒为 "not_decoded"

    为什么不趁读库时顺手把媒体文件抄过来：v3 的媒体是数 GB 级，且路径指向微信缓存，
    抄一份既撑大权威库又解决不了「缓存清理后不可恢复」的问题（§5.3.2 末条）。
    """
    text = normalize_content(content)
    kind = detect_media_kind(text)
    marker = None
    if kind == "wxgf":
        marker = "<wxgf>" if text.startswith("<wxgf") else "wxgf://"
    elif kind is not None:
        tag = _leading_tag(text)
        marker = "[" + tag + "]" if tag else None
    return {
        "kind": kind,
        "msg_type": str(msg_type or ""),
        "marker": marker,
        "cache_path": None,
        "note": CACHE_NOTE,
        "no_bytes_note": NO_BYTES_NOTE,
        "bytes_stored": False,
        "sha256": None,
        "md5": None,
        "size_bytes": None,
        "decoded_status": "not_decoded",
    }

