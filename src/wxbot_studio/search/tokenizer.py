"""search.tokenizer · 中文 FTS 预分词与查询词构造（纯函数，零 IO）。

状态：W2 实现（2026-12-10）。cjk2gram-v1 同时用于写入 chunks.tokenized_text 与构造查询。

职责：
- 把原文切成「索引端与查询端完全相同」的 token 序列：CJK 连续段的重叠 2-gram + 单字，
  拉丁/数字串小写整词；标点与空白丢弃；NFKC 归一化（全角转半角）
- tokenize() 产出空格分隔的预分词文本，直接写 tokenized_text 列，交给 FTS5 unicode61（§6.7）
- highlight_terms() 产出可直接 AND 进 FTS 查询的转义词，避免用户输入被当成 FTS 语法

不做：
- 不做分词词典、不做停用词表、不做词性：CJK 无空格，模块外无词典可依，猜词只会带来
  不可解释的命中差异，且词典版本一旦变更就必须重建全量索引
- 不引入 jieba / 外部分词服务（§0.2 不引入外部服务；本波次也不许新增第三方依赖）
- 不做原文高亮：FTS 命中只用于召回与 BM25，最终高亮由检索层基于原文二次定位（§6.7 末两条）
- 不保证单字 CJK 查询命中长段，也不擅自扩写查询（见下文「为什么是 2-gram」）

为什么是 2-gram：
unicode61 把汉字当 L* 类字符，汉字之间没有分隔符，所以「龙头傲天」整段会被当成一个 token，
只有整段完全相同的查询才能命中——中文检索等于失效。2-gram 把任意连续两字都建进索引，
查询「龙头」即可命中含「龙头」的段，无需词典、无版本漂移、纯 stdlib 可穷举测试。
代价有两条，都必须显式承认：索引体积约为字符数（比整词索引大）；单字查询（「龙」）只会
命中「1 字独立段」产出的 token，不命中「龙头」这类 2-gram，召回需要由检索层的查询改写或
补充通道承担，本模块不擅自扩写（擅自扩写会产生不可解释的假命中）。

契约：母文档 §6.7；docs/contracts/database-schema.md §3.6；config `index.tokenizer_version`
"""
from __future__ import annotations

import unicodedata

#: 与 config `index.tokenizer_version` 必须逐字一致。
#: 算法一改就必须改版本号：两端版本不一致时 FTS 不会报错，只会静默命不中。
TOKENIZER_VERSION = "cjk2gram-v1"

#: 重叠 n-gram 的 n。
GRAM = 2

#: CJK 连续段的范围：汉字四个区 + 假名（日文同样没有空格分词）。
#: 谚文不在此列：韩文有空格分词，按整词处理更准，也避免把「整句韩文」切成 2-gram 噪声。
_CJK_RANGES = (
    (0x3040, 0x30FF),    # 平假名 / 片假名
    (0x31F0, 0x31FF),    # 片假名音标扩展
    (0x3400, 0x4DBF),    # CJK 扩展 A
    (0x4E00, 0x9FFF),    # CJK 基本区
    (0xF900, 0xFAFF),    # CJK 兼容表意文字（NFKC 后多半已落到基本区，这里兜底）
    (0x20000, 0x2FA1F),  # 扩展 B 及以后
)


def _is_cjk(ch: str) -> bool:
    """单个字符是否属于「需要 2-gram」的 CJK 区段。"""
    code = ord(ch)
    for low, high in _CJK_RANGES:
        if low <= code <= high:
            return True
    return False


def _require_str(value, name: str) -> str:
    """显式拒绝非字符串：静默 str() 会把 None 变成 "none" 写进索引。"""
    if not isinstance(value, str):
        raise TypeError(name + " 必须是 str，实际为 " + type(value).__name__)
    return value


def tokens(text: str) -> list[str]:
    """把原文切成索引端/查询端共用的 token 序列（顺序与重复都保留）。

    规则（§6.7）：
    1. NFKC 归一化：全角字母数字与全角标点转半角，兼容汉字折回基本区；
    2. CJK 连续段 → 重叠 2-gram；长度为 1 的独立字保留为单 token（否则该字彻底搜不到）；
    3. 拉丁/数字/其他字母的连续段 → 小写整词（不拆驼峰、不再细分，避免出现第二种切法）；
    4. 其余（标点、空白、符号）丢弃：unicode61 的 token 字符只含 L* / N* / Co，
       标点本就不会进 FTS 索引，留着只会让 count_tokens 与 FTS 实际索引数不一致。
    """
    normalized = unicodedata.normalize("NFKC", _require_str(text, "text"))
    out: list[str] = []
    i = 0
    n = len(normalized)
    while i < n:
        ch = normalized[i]
        if _is_cjk(ch):
            j = i + 1
            while j < n and _is_cjk(normalized[j]):
                j += 1
            segment = normalized[i:j]
            if len(segment) == 1:
                out.append(segment)
            else:
                out.extend(segment[k:k + GRAM] for k in range(len(segment) - GRAM + 1))
            i = j
        elif ch.isalnum():
            j = i + 1
            while j < n and normalized[j].isalnum() and not _is_cjk(normalized[j]):
                j += 1
            out.append(normalized[i:j].lower())
            i = j
        else:
            i += 1
    return out


def tokenize(text: str) -> str:
    """tokens() 用单个空格拼接，结果直接写 chunks.tokenized_text。

    幂等：tokenize(tokenize(x)) == tokenize(x)。产出的 token 只有三种形态
    （CJK 2-gram / CJK 单字 / 小写整词），再切一次仍原样返回，所以「对已分词文本重新分词」
    不会破坏索引——重建、比对、迁移都可以放心走同一条路径。
    """
    return " ".join(tokens(text))


def count_tokens(text: str) -> int:
    """索引侧 token 数（= len(tokens(text))），不是 LLM 的 token 数。

    它写进 chunks.token_count（CHECK > 0），供 BM25 长度归一化自查；
    embedding 模型真实 tokenizer 的长度上限由 embedder 负责（§6.6），两者不得混用，
    更不能拿这个数字去做上下文预算（主回复不设预算，ADR-002 §9）。
    """
    return len(tokens(text))


def highlight_terms(query: str) -> list[str]:
    """把用户查询转成可 AND 进 FTS5 的转义词列表（去重、保持首次出现顺序）。

    与 tokens() 完全同一切法：查询端与索引端必须同口径，否则命中率会静默下降（§6.7）。
    每个词包成双引号字符串字面量、词内引号加倍；这样即使用户输入 `龙" OR "头` 或 `*`、
    `NEAR(` 之类 FTS 语法，也只会被当成普通文本，不会改变查询结构。

    不去停用词、不截断长词：删词属于静默裁剪，会让检索结果无法解释。
    """
    terms: list[str] = []
    seen: set[str] = set()
    for token in tokens(query):
        if token in seen:
            continue
        seen.add(token)
        terms.append('"' + token.replace('"', '""') + '"')
    return terms


__all__ = [
    "GRAM",
    "TOKENIZER_VERSION",
    "count_tokens",
    "highlight_terms",
    "tokenize",
    "tokens",
]
