"""search.chunker · Token 感知切片（纯函数，零 IO）。

状态：W2 实现（2026-12-10）。contextual-v1：段落优先、句子其次的字符目标切片，不静默截断。

职责：
- 把一段正文切成自我描述的块：每块带 header（如「作品：X 第 3 章」），单独拿出来也能读懂在讲什么
- 先按自然段切，段超长再按句子边界递归切；句子本身超长时单独成块并如实记录，绝不硬切句子
- 产出 ord / char_len / token_count / content_hash，供 chunks 表直接入库与版本比对

不做：
- 不按 embedding 模型的真实 tokenizer 计算长度上限（§6.6 的 480 Token 上限需要模型本体，
  由 embedder 注入；本模块只保证字符目标，且宁可超标也不丢内容）
- 不做句子重叠（§6.6 的 60~80 字重叠）：重叠会让同一句进两块的 FTS 与 BM25，必须先有
  真实模型与评测口径才能定重叠量，故留到 embedder 落地后由评测决定（已在交付报告里点明）
- 不读库、不写库、不取当前时间：ord 与时间戳由调用方（IndexSyncer）决定
- 不静默截断、不丢空行以外的任何非空白字符（见 content_hash 与 tests 的还原用例）

为什么 header 每块都相同：header 参与 content_hash 与 token_count。如果往 header 里塞
「第 3/7 块」这类序号，前面插入一句话就会让后面所有块的哈希变化，重建退化成全量重写。
上下文前缀本身（作品名、章节名）是稳定信息，刚好够让每块自我描述。

契约：母文档 §6.6；docs/contracts/database-schema.md §3.6；config `index.chunker_version`
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from . import tokenizer

#: 与 config `index.chunker_version` 必须逐字一致。切片规则一改就必须升版本号，
#: 否则旧块与新块在 chunks 表里共存（UNIQUE 含 chunker_version），检索会同时看到两种粒度。
CHUNKER_VERSION = "contextual-v1"

#: 母文档 §6.6：450 字是初始目标，不是硬性字符上限。
DEFAULT_TARGET_CHARS = 450
#: 短块下限：比这更短的尾块并进前一块，避免产生语义稀薄、BM25 长度归一化失真的碎块。
DEFAULT_MIN_CHARS = 80

#: 句末终结符。分号与省略号也算断句：微信正文常以「；」「……」断句，不切会让单块过长。
_TERMINATORS = "。！？!?；;…"
#: 紧跟在终结符之后、仍属同一句的右引号/右括号。切在引号内侧会把「他说“好。”」劈成两半。
_CLOSERS = "”’\"'」』）)】》〉]｝}"

#: 空行分段：行内空白不影响「这是空行」。
_PARAGRAPH_SPLIT = re.compile(r"\n[ \t]*\n+")


@dataclass(frozen=True)
class Chunk:
    """一块可入库的切片。ord 从 0 开始，与 chunks.chunk_ord 一致。

    char_len 只算 body：header 是检索上下文，不是正文，混进来会让「450 字」变成约 450 字。
    token_count 与 content_hash 则统一作用于「header + 换行 + body」——那才是真正送去
    embedding 并参与 §6.6 Token 上限判断的字符串（母文档 §6.6 要求含 header）。
    """

    ord: int
    header: str
    body: str
    content_hash: str
    char_len: int
    token_count: int


def _require_int(value, name: str, *, minimum: int) -> int:
    """显式校验：bool 不是合法整数，负数/零目标值必须当场报错，不能夹逼成默认值。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(name + " 必须是 int，实际为 " + type(value).__name__)
    if value < minimum:
        raise ValueError(name + " 必须 >= " + str(minimum) + "，实际为 " + str(value))
    return value


def _require_str(value, name: str) -> str:
    """显式拒绝非字符串：切片对象必须是文本，不做隐式 str() 转换。"""
    if not isinstance(value, str):
        raise TypeError(name + " 必须是 str，实际为 " + type(value).__name__)
    return value


def indexed_text(header: str, body: str) -> str:
    """参与 token_count 与 content_hash 的字符串：`header + 换行 + body`。

    分隔换行始终存在（header 为空时也不省略）：这样 header="" 的块不会和「body 第一行恰好是
    上下文前缀」的块算出同一个哈希，重建时才能靠哈希判断「内容真的变了」。
    """
    return header + "\n" + body


def content_hash(header: str, body: str) -> str:
    """内容哈希：sha256(indexed_text(header, body)) 的十六进制，写 chunks.content_hash。

    只吃 header 与 body，不吃时间戳、不吃 parent_id：同一份内容重建出的哈希必须相同，
    否则 IndexSyncer 无法区分「内容变了」和「重建了一次」。
    """
    payload = indexed_text(header, body)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dot_ends_sentence(text: str, index: int) -> bool:
    """英文句点在什么条件下算句末。

    只在「点后是空白或文本结尾」且「不是数字小数点」时成立，避免把 3.5、v1.2、e.g. 拆开；
    代价是 e.g. 这种缩写会被切成两句，但那只是切片粒度变化，不丢内容、不切错语义。
    """
    following = text[index + 1] if index + 1 < len(text) else ""
    if following and not following.isspace():
        return False
    preceding = text[index - 1] if index > 0 else ""
    if preceding.isdigit() and following.isdigit():
        return False
    return True


def can_insert_break_after(word: str) -> bool:
    """长段切句可以在这些标点（含右引号）后增加换行。英文点号原本需有空白。"""
    return word.rstrip(_CLOSERS).endswith(tuple(_TERMINATORS))


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按句末终结符切出句子区间（区间是原文下标，便于保真拼接）。"""
    spans: list[tuple[int, int]] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _TERMINATORS or (ch == "." and _dot_ends_sentence(text, i)):
            j = i + 1
            # 连续的终结符（「？！」「……」）与右引号一并归入本句，不能留在下一句开头。
            while j < n and (text[j] in _TERMINATORS or text[j] in _CLOSERS):
                j += 1
            spans.append((start, j))
            start = j
            i = j
        else:
            i += 1
    if start < n:
        spans.append((start, n))
    return spans


def _paragraphs(text: str) -> list[str]:
    """按空行分段（统一 \r\n），去掉纯空白段。单换行不算分段：那是软换行，句意还在继续。"""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    return [part for part in _PARAGRAPH_SPLIT.split(unified) if part.strip()]


def _split_units(text: str, target_chars: int) -> list[tuple[str, str]]:
    """把正文拆成「最小不可再分的切片单元」：(单元文本, 拼接分隔符)。

    整段优先，超长段退到句子，句子内再退到硬换行；单元一旦切出就不再被切开，
    这正是「边界不切断句子」的实现方式。分隔符随单元一起带出，段间保留空行、
    句间只留单换行——body 因此仍能看出原文的段落结构，而不是压成一长串。
    """
    units: list[tuple[str, str]] = []
    for paragraph in _paragraphs(text):
        stripped = paragraph.strip()
        if not stripped:
            continue
        if len(stripped) <= target_chars:
            units.append((stripped, "\n\n"))
            continue
        first_in_paragraph = True
        for s_start, s_end in _sentence_spans(stripped):
            sentence = stripped[s_start:s_end].strip()
            if not sentence:
                continue
            if "\n" in sentence:
                # 段内硬换行（微信逐行发送的短句）本身是自然边界：按行断，否则整段会被当成一句。
                pieces = [line.strip() for line in sentence.split("\n") if line.strip()]
            else:
                pieces = [sentence]
            for piece in pieces:
                units.append((piece, "\n\n" if first_in_paragraph else "\n"))
                first_in_paragraph = False
    return units


def _pack(units: list[tuple[str, str]], target_chars: int) -> list[str]:
    """贪心装块：能塞就塞，塞不下就换块。单元内部永远不被切开。"""
    bodies: list[str] = []
    current = ""
    for unit, joiner in units:
        if not current:
            current = unit
            continue
        candidate = current + joiner + unit
        if len(candidate) <= target_chars:
            current = candidate
        else:
            bodies.append(current)
            current = unit
    if current:
        bodies.append(current)
    return bodies


def _merge_short_tail(bodies: list[str], min_chars: int) -> list[str]:
    """把不足 min_chars 的尾块并进前一块。

    允许合并后超过 target_chars：贪心装块时「前块 + 尾块」必然已经超 target（否则早就合并了），
    要守住 min_chars 就只能接受一次超标。短块对 embedding 与 BM25 长度归一化的伤害，
    比「某一块略超 450 字」更大。
    """
    if min_chars <= 0:
        return bodies
    merged = list(bodies)
    while len(merged) >= 2 and len(merged[-1]) < min_chars:
        merged = merged[:-2] + [merged[-2] + "\n" + merged[-1]]
    return merged


def _token_count_of(header: str, body: str) -> int:
    """该块入库时的 token_count（索引侧口径，见 tokenizer.count_tokens）。"""
    return tokenizer.count_tokens(indexed_text(header, body))


def _absorb_untokenized(bodies: list[str], header: str) -> list[str]:
    """把「切不出任何索引 token」的块吸附到相邻块。

    纯表情/纯标点的段落切不出 token，而 chunks.token_count 有 CHECK > 0，直接落库会失败。
    吸附是唯一不丢内容的选择：宁可某块超长，也不把用户发的这段文字从索引里删掉。
    整篇都切不出 token 时无块可吸附，只能返回空列表——这种内容 FTS 本来就命中不了，
    返回空是显式的（调用方按「无可索引内容」处理），不是静默丢弃。
    """
    merged: list[str] = []
    for body in bodies:
        if merged and _token_count_of(header, body) == 0:
            merged[-1] = merged[-1] + "\n" + body
            continue
        if merged and _token_count_of(header, merged[-1]) == 0:
            merged[-1] = merged[-1] + "\n" + body
            continue
        merged.append(body)
    return [body for body in merged if _token_count_of(header, body) > 0]


def chunk_text(
    text: str,
    *,
    target_chars: int = DEFAULT_TARGET_CHARS,
    context_header: str = "",
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[Chunk]:
    """把正文切成自我描述的块。空文本/纯空白返回 []（没有可索引内容）。

    context_header 是每块的自我描述前缀（如「作品：X 第 3 章」），由调用方拼好传进来；
    本模块不猜它，也不从正文里提取——猜错会让整批块的哈希与语义一起错。
    """
    if not isinstance(text, str):
        raise TypeError("text 必须是 str，实际为 " + type(text).__name__)
    _require_str(context_header, "context_header")
    _require_int(target_chars, "target_chars", minimum=1)
    _require_int(min_chars, "min_chars", minimum=0)
    header = context_header.strip()

    units = _split_units(text, target_chars)
    if not units:
        return []
    bodies = _merge_short_tail(_pack(units, target_chars), min_chars)
    bodies = _absorb_untokenized(bodies, header)
    return [
        Chunk(
            ord=index,
            header=header,
            body=body,
            content_hash=content_hash(header, body),
            char_len=len(body),
            token_count=_token_count_of(header, body),
        )
        for index, body in enumerate(bodies)
    ]


def compose_text(title: str, body: str) -> str:
    """把「标题 + 正文」拼成待切文本：标题独占首段，正文另起一段。"""
    clean_title = _require_str(title, "title").strip()
    clean_body = _require_str(body, "body").strip()
    if not clean_title:
        return clean_body
    if not clean_body:
        return clean_title
    return clean_title + "\n\n" + clean_body


def chunk_object(
    title: str,
    body: str,
    *,
    target_chars: int = DEFAULT_TARGET_CHARS,
    context_header: str = "",
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[Chunk]:
    """对象的切片入口（纯函数，不读库）：标题进正文也进 header。

    标题两处都放是故意的：进正文让 FTS 能命中「作品名」，进 header 让整块的 embedding 带上
    上下文。代价是标题词在 BM25 里权重偏高——比「正文里搜不到作品名」划算得多。
    """
    explicit = _require_str(context_header, "context_header").strip()
    header = explicit or _require_str(title, "title").strip()
    return chunk_text(
        compose_text(title, body),
        target_chars=target_chars,
        context_header=header,
        min_chars=min_chars,
    )


__all__ = [
    "CHUNKER_VERSION",
    "DEFAULT_MIN_CHARS",
    "DEFAULT_TARGET_CHARS",
    "Chunk",
    "chunk_object",
    "chunk_text",
    "compose_text",
    "content_hash",
    "indexed_text",
]
