"""tests.search · 中文 FTS 预分词（cjk2gram-v1）。

覆盖母文档 §6.7：CJK 2-gram、拉丁整词、全角归一、索引端与查询端同口径、FTS 语法转义。
可直接运行：python tests/search/test_tokenizer.py
"""
from __future__ import annotations

import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.search import tokenizer as tk  # noqa: E402


def test_version_matches_config():
    """索引端版本号必须与 config 逐字一致：两端不一致时 FTS 不报错，只会命不中。"""
    assert tk.TOKENIZER_VERSION == "cjk2gram-v1"
    cfg = ROOT / "config" / "config.example.yaml"
    if cfg.exists():
        found = re.search(r"^\s*tokenizer_version:\s*(\S+)\s*$", cfg.read_text(encoding="utf-8"), re.M)
        assert found is not None, "config 里没有 index.tokenizer_version"
        assert found.group(1) == tk.TOKENIZER_VERSION


def test_cjk_bigram_split():
    """连续 n 个汉字 → n-1 个重叠 2-gram，顺序即原顺序。"""
    assert tk.tokens("龙头傲天") == ["龙头", "头傲", "傲天"]
    assert tk.tokens("你好") == ["你好"]
    assert tk.tokens("你好世界") == ["你好", "好世", "世界"]
    assert len(tk.tokens("一" * 10)) == 9


def test_single_char_run_kept_alone():
    """1 字独立段必须留成单 token，否则这个字彻底搜不到。"""
    assert tk.tokens("龙") == ["龙"]
    assert tk.tokens("龙，傲天") == ["龙", "傲天"]
    assert tk.tokens("A龙B") == ["a", "龙", "b"]


def test_punctuation_and_whitespace_dropped():
    """标点/空白不产 token，且 n-gram 不得跨标点粘连。"""
    assert tk.tokens("你好，世界！") == ["你好", "世界"]
    assert tk.tokens("龙头 傲天") == ["龙头", "傲天"]
    assert tk.tokens("。。。") == []
    assert tk.tokens("🙂🙂") == []


def test_latin_and_digits_whole_word():
    """拉丁与数字串整词、转小写；不拆驼峰、不拆下划线（第二种切法会让两端口径分叉）。"""
    assert tk.tokens("Hello WORLD 123") == ["hello", "world", "123"]
    assert tk.tokens("V1.2") == ["v1", "2"]
    assert tk.tokens("token_count") == ["token", "count"]
    assert tk.tokens("café") == ["café"]


def test_fullwidth_normalized_to_halfwidth():
    """NFKC：全角字母数字折半角，兼容汉字折回基本区。"""
    assert tk.tokens("ＡＢＣ１２３") == ["abc123"]
    assert tk.tokens("Ｈｅｌｌｏ") == ["hello"]


def test_empty_and_whitespace_only():
    """空串与纯空白必须返回空，不得产出空 token。"""
    for text in ("", "   ", "\n\t\r\n", "\u3000\u3000"):
        assert tk.tokens(text) == [], text
        assert tk.tokenize(text) == "", text
        assert tk.count_tokens(text) == 0, text


def test_tokenize_is_idempotent():
    """tokenize(tokenize(x)) 必须等于 tokenize(x)：产出的 token 只有三种形态，再切不变。"""
    for text in ("龙头傲天，AI女友 v1.2", "你好，世界！", "Hello, 世界 123", "龙", ""):
        once = tk.tokenize(text)
        assert tk.tokenize(once) == once, text


def test_count_tokens_is_tokens_len():
    """count_tokens 是索引侧口径（= len(tokens)），不是 LLM token。"""
    text = "龙头傲天 AI 你好"
    assert tk.count_tokens(text) == len(tk.tokens(text))
    assert tk.count_tokens("你好世界") == 3
    assert tk.count_tokens("hello") == 1


def test_highlight_terms_escape_fts_syntax():
    """用户输入里的引号/OR/* 不得变成 FTS 语法（否则等于让用户改查询结构）。"""
    terms = tk.highlight_terms('龙" OR "头')
    assert terms == ['"龙"', '"or"', '"头"']
    for term in terms:
        assert term.startswith('"') and term.endswith('"')
    # 裸 NEAR( 是 FTS 的邻接运算符；转义后只剩被引号包住的普通词 "near"，运算符失效。
    assert tk.highlight_terms("* NEAR(") == ['"near"']
    assert tk.highlight_terms("") == []


def test_highlight_terms_dedupe_keeps_first_order():
    """去重保持首次出现顺序：查询词顺序决定高亮的先后，不能乱。"""
    assert tk.highlight_terms("龙头 龙头 傲天") == ['"龙头"', '"傲天"']
    assert tk.highlight_terms("你好世界") == ['"你好"', '"好世"', '"世界"']


def test_ngram_does_not_cross_punctuation_or_script():
    """2-gram 只在同一 CJK 连续段内生成：跨标点、跨语种都不粘连。"""
    assert tk.tokens("龙，头") == ["龙", "头"]
    assert tk.tokens("龙A头") == ["龙", "a", "头"]


def test_non_str_raises_type_error():
    """边界用例：None / bytes / int 必须显式报错，不能悄悄变成字符串写进索引。"""
    for bad in (None, 123, b"\xe9\xbe\x99", ["龙"]):
        try:
            tk.tokens(bad)
        except TypeError as exc:
            assert "str" in str(exc)
        else:
            raise AssertionError("应当抛 TypeError：" + repr(bad))

def test_fts5_roundtrip_matches_query_terms():
    """真 FTS5（与 index.db 同一 tokenize 配置）验证预分词确实可检索：两端同口径的实证。"""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE VIRTUAL TABLE fts USING fts5(tokenized_text, tokenize='unicode61 remove_diacritics 0')"
    )
    docs = {
        1: "龙头傲天今天又去打怪了。AI女友在旁边看。",
        2: "今天天气不错，出门散步。",
    }
    for doc_id, doc_text in docs.items():
        conn.execute(
            "INSERT INTO fts(rowid, tokenized_text) VALUES(?, ?)",
            (doc_id, tk.tokenize(doc_text)),
        )

    def search(query):
        terms = tk.highlight_terms(query)
        if not terms:
            return []
        sql = "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY rowid"
        return [row[0] for row in conn.execute(sql, (" AND ".join(terms),)).fetchall()]

    def snippet(query):
        terms = tk.highlight_terms(query)
        sql = "SELECT snippet(fts, 0, '[', ']', '…', 8) FROM fts WHERE fts MATCH ?"
        return conn.execute(sql, (" AND ".join(terms),)).fetchone()[0]

    assert search("龙头傲天") == [1]
    assert search("散步") == [2]
    assert search("傲天 散步") == []  # AND 语义：两个词不在同一篇，不得跨篇拼接命中
    assert search("没有的词") == []
    assert "[" in snippet("龙头傲天")  # snippet() 直接吃这份查询词，无需二次改写
    # 已知代价（不算 bug）：任意三字子串「龙傲天」切出 龙傲/傲天，索引里只有 傲天 而缺 龙傲，
    # 所以 substring 查询不命中。召回改写由检索层负责，本模块不擅自扩写查询。
    assert search("龙傲天") == []
    conn.close()

def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
