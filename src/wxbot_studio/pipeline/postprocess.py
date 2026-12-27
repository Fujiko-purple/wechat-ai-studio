"""pipeline.postprocess · 回复清洗、分段与发送前安全检查（母文档 §10.6）。

状态：M0 实现（纯函数，零 IO、零依赖）。

职责：
- 把模型原文清洗成「可以发出去的一段或几段」：去协议泄漏、去零宽、折叠空行、去首尾空白
- 按句读分段（微信单条不宜过长），分段只影响「怎么发」，**不影响送进模型的上下文**
- 群聊 @ 前缀：需要时补上被回复者的名字，避免回复指代不清
- 发送前最后一道检查：空回复、纯标点、疑似工具协议泄漏一律拦下并给 reason_code

不做：
- 不改写内容、不摘要、不裁剪语义（那不是清洗，是篡改）
- 不发消息：真正发送必须过 access.sender_safety 的闸，而本仓库不实现发送
- 不做 token 预算：这里的分段长度是**平台展示约束**，不是上下文预算（ADR-002 §9）

契约：母文档 §10.6、§16.2；docs/contracts/runtime-dto.md
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 一条消息的目标长度（展示约束，不是预算）。超过就分段，不丢内容。
DEFAULT_SEGMENT_CHARS = 400

#: 分段允许的上限字符数；再长也继续分，但会记 note（不静默丢）。
HARD_SEGMENT_CHARS = 1200

#: 内部协议/工具的痕迹：出现在用户可见回复里就是 bug，必须拦下。
PROTOCOL_LEAK_PATTERNS: tuple[str, ...] = (
    r"\bSearchPlan\b",
    r"\btarget_types\b",
    r"\bstandalone_query\b",
    r"\breason_code\b",
    r"\bfunction_call\b",
    r"\btool_calls\b",
    r"<\|?im_start\|?>",
    r"<\|?im_end\|?>",
    r"\[INST\]",
)

_LEAK_RE = re.compile("|".join(PROTOCOL_LEAK_PATTERNS), re.I)
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u202a-\u202e\ufeff]")
_BLANK_RUN = re.compile(r"\n{3,}")
_SPACE_RUN = re.compile(r"[ \t]{2,}")
_ROLE_PREFIX = re.compile(r"^\s*(assistant|AI|机器人|助手)\s*[:：]\s*", re.I)
_CODE_FENCE = re.compile(r"^```[a-zA-Z0-9]*\s*\n?|\n?```\s*$")

#: 句子切分：中文标点 + 英文句末 + 换行。保留标点。
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?…；;\n])")


@dataclass(frozen=True)
class CleanedReply:
    """清洗结果。text 是整条，segments 是按发送约束切好的片段。"""

    text: str
    segments: tuple[str, ...] = field(default=())
    notes: dict[str, object] = field(default_factory=dict)
    blocked_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.blocked_reason is None and bool(self.text)


def strip_noise(text: str) -> str:
    """去零宽、折叠空白与空行、去角色前缀与代码围栏（不改写内容）。"""
    out = _ZERO_WIDTH.sub("", str(text or ""))
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    out = _ROLE_PREFIX.sub("", out)
    out = _CODE_FENCE.sub("", out)
    out = _SPACE_RUN.sub(" ", out)
    out = _BLANK_RUN.sub("\n\n", out)
    return out.strip()


def detect_protocol_leak(text: str) -> str | None:
    """返回命中的泄漏片段，None 表示干净。"""
    match = _LEAK_RE.search(str(text or ""))
    return match.group(0) if match else None


def ensure_at_prefix(text: str, at_name: str | None) -> str:
    """群聊回复补 @：已经带了就不重复加。"""
    body = text.strip()
    if not at_name:
        return body
    name = at_name.strip()
    if not name:
        return body
    for prefix in (f"@{name}", f"@ {name}"):
        if body.startswith(prefix):
            return body
    # 微信 @ 后面习惯跟一个空格（U+2005 四分之一空格），用普通空格更稳
    return f"@{name} {body}"


def split_segments(text: str, *, max_chars: int = DEFAULT_SEGMENT_CHARS) -> tuple[str, ...]:
    """按句读切分；单句超长时按硬上限再切，**绝不丢字**。"""
    body = text.strip()
    if not body:
        return ()
    limit = max(1, int(max_chars))
    pieces = [piece for piece in _SENTENCE_SPLIT.split(body) if piece]

    segments: list[str] = []
    buf = ""
    for piece in pieces:
        candidate = buf + piece
        if len(candidate) <= limit:
            buf = candidate
            continue
        if buf:
            segments.append(buf)
            buf = ""
        if len(piece) <= limit:
            buf = piece
            continue
        # 单句本身超长：按硬上限切开，保证不丢内容
        step = min(limit, HARD_SEGMENT_CHARS)
        for start in range(0, len(piece), step):
            segments.append(piece[start : start + step])
    if buf:
        segments.append(buf)

    return tuple(seg.strip() for seg in segments if seg.strip())


def clean_reply(
    raw: str,
    *,
    at_name: str | None = None,
    max_chars: int = DEFAULT_SEGMENT_CHARS,
    max_segments: int = 6,
    allow_empty: bool = False,
) -> CleanedReply:
    """L4 原文 → 可发送文本。

    拦截条件（返回 blocked_reason，不抛异常，由调用方记 trace 并决定是否静默丢弃）：
    - 清洗后为空（且 allow_empty 为假）
    - 命中内部协议泄漏
    - 全是标点/空白（没有实际内容）
    """
    text = strip_noise(raw)
    notes: dict[str, object] = {"original_chars": len(str(raw or "")), "cleaned_chars": len(text)}

    if not text:
        return CleanedReply(text="", segments=(), notes=notes, blocked_reason="reply_empty")

    leak = detect_protocol_leak(text)
    if leak:
        notes["leak"] = leak
        return CleanedReply(text=text, segments=(), notes=notes, blocked_reason="reply_protocol_leak")

    if not allow_empty and not re.search(r"[\w\u4e00-\u9fff]", text):
        return CleanedReply(text=text, segments=(), notes=notes, blocked_reason="reply_no_content")

    prefixed = ensure_at_prefix(text, at_name)
    if prefixed != text:
        notes["at_prefix_added"] = at_name

    segments = split_segments(prefixed, max_chars=max_chars)
    if len(segments) > max_segments:
        notes["segments_over_limit"] = len(segments)
        segments = segments[:max_segments]
        notes["segments_dropped"] = True        # 显式记录，不静默

    if prefixed != text or len(segments) > 1:
        notes["at_prefix"] = at_name or ""
        notes["segments"] = len(segments)

    return CleanedReply(text=prefixed, segments=segments, notes=notes)
