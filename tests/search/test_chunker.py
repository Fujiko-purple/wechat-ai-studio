"""tests.search · Token 感知切片（contextual-v1）。

覆盖母文档 §6.6：450 字目标切片、段落优先/句子其次、不静默截断、header 自我描述、content_hash。
可直接运行：python tests/search/test_chunker.py
"""
from __future__ import annotations

import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.search import chunker as ck  # noqa: E402
from wxbot_studio.search import tokenizer as tk  # noqa: E402


def _squash(text: str) -> str:
    """去掉所有空白后再比：切片允许改写换行位置，但不许丢任何非空白字符。"""
    return re.sub(r"\s+", "", text)


def test_version_matches_config():
    """切片规则版本号必须与 config 一致：不一致会在 chunks 表里留下两种粒度。"""
    assert ck.CHUNKER_VERSION == "contextual-v1"
    cfg = ROOT / "config" / "config.example.yaml"
    if cfg.exists():
        found = re.search(r"^\s*chunker_version:\s*(\S+)\s*$", cfg.read_text(encoding="utf-8"), re.M)
        assert found is not None, "config 里没有 index.chunker_version"
        assert found.group(1) == ck.CHUNKER_VERSION


def test_empty_and_whitespace_text_yields_no_chunks():
    """边界用例：空文本/纯空白没有可索引内容，返回空列表而不是一块空 body。"""
    for text in ("", "   ", "\n\n\t\n"):
        assert ck.chunk_text(text) == [], text


def test_short_text_is_one_chunk():
    """短文本一块搞定，字段齐全且自洽。"""
    chunks = ck.chunk_text("今天下雨了。", context_header="作品：雨天 第 3 章")
    assert len(chunks) == 1
    one = chunks[0]
    assert (one.ord, one.header, one.body) == (0, "作品：雨天 第 3 章", "今天下雨了。")
    assert one.char_len == len(one.body) == 6
    assert one.token_count > 0
    assert one.content_hash == ck.content_hash("作品：雨天 第 3 章", "今天下雨了。")


def test_paragraph_kept_verbatim_when_it_fits():
    """段落优先：装得下就整段搬，不在句号处插换行、不改写原文。"""
    para = "今天下雨了。我们没出门。改天再去吧。"
    chunks = ck.chunk_text(para, target_chars=100)
    assert len(chunks) == 1
    assert chunks[0].body == para


def test_paragraphs_never_split_across_chunks():
    """段长超目标时按段落断开，而不是把一段劈成两半。"""
    paras = ["第一段内容。", "第二段内容。", "第三段内容。"]
    chunks = ck.chunk_text("\n\n".join(paras), target_chars=6, min_chars=0)
    assert [c.body for c in chunks] == paras


def test_boundaries_do_not_cut_sentences():
    """每句 40 字、目标 60 字：强制一句一块，每句必须完整落在恰好一块内。"""
    sentences = ["第" + str(i) + "句" + ("填充" * 18) + "。" for i in range(1, 6)]
    text = "".join(sentences)
    assert all(len(s) == 40 for s in sentences)
    chunks = ck.chunk_text(text, target_chars=60, min_chars=0)
    assert len(chunks) == 5, len(chunks)
    for sentence in sentences:
        hits = [c for c in chunks if sentence in c.body]
        assert len(hits) == 1, sentence[0:6] + " 落在 " + str(len(hits)) + " 块里"
    for chunk in chunks:
        assert chunk.body.endswith("。"), chunk.body[-5:]
        assert chunk.char_len <= 60, chunk.char_len


def test_overlong_single_sentence_is_kept_whole():
    """超长单句不硬切、不丢字：单独成块并如实记录超出目标。"""
    sentence = "龙" * 800 + "。"
    chunks = ck.chunk_text(sentence, target_chars=450)
    assert len(chunks) == 1
    assert chunks[0].body == sentence
    assert chunks[0].char_len == 801
    assert chunks[0].char_len > 450
    assert chunks[0].token_count == 799


def test_no_content_lost_when_bodies_concatenated():
    """多段 + 标点 + 表情混排：拼回后非空白字符一个不少、顺序不乱（不静默截断）。"""
    text = "第一段有句子。还有一句！问号句？\n\n第二段比较长，" + "补" * 200 + "。\n\n🙂🙂\n\n第三段收尾。"
    chunks = ck.chunk_text(text, target_chars=120, min_chars=10)
    assert chunks, "至少要有块"
    assert _squash("".join(c.body for c in chunks)) == _squash(text)


def test_header_propagates_to_every_chunk():
    """header 传播：每块都自带上下文前缀，单独取出来也知道出自哪一章。"""
    header = "作品：X 第 3 章"
    text = "。".join(["第" + str(i) + "句内容占位足够长" for i in range(1, 12)]) + "。"
    chunks = ck.chunk_text(text, target_chars=40, context_header=header, min_chars=0)
    assert len(chunks) >= 2
    assert all(c.header == header for c in chunks)
    bare = ck.chunk_text(text, target_chars=40, min_chars=0)
    assert [c.body for c in chunks] == [c.body for c in bare]


def test_content_hash_stable_and_header_sensitive():
    """哈希稳定（同内容重建不变）且对 header 敏感（上下文变了必须算新内容）。"""
    text = "龙头傲天出现。他走了。"
    first = ck.chunk_text(text, context_header="作品：X")
    second = ck.chunk_text(text, context_header="作品：X")
    assert [c.content_hash for c in first] == [c.content_hash for c in second]
    other = ck.chunk_text(text, context_header="作品：Y")
    assert [c.content_hash for c in first] != [c.content_hash for c in other]
    assert all(len(c.content_hash) == 64 for c in first)
    assert first[0].content_hash == ck.content_hash("作品：X", first[0].body)


def test_ord_is_contiguous_from_zero():
    """ord 必须从 0 连续递增：chunk_ord 参与 UNIQUE，跳号会让重建立即撞键。"""
    text = "。".join(["第" + str(i) + "段" for i in range(1, 40)]) + "。"
    chunks = ck.chunk_text(text, target_chars=60)
    assert [c.ord for c in chunks] == list(range(len(chunks)))
    assert len(chunks) > 1


def test_token_count_positive_and_matches_tokenizer():
    """token_count 走 header+body 口径（§6.6），且必须 > 0：chunks 表有 CHECK > 0。"""
    header = "作品：X 第 3 章"
    chunks = ck.chunk_text("龙头傲天出现。", context_header=header)
    assert chunks[0].token_count > 0
    assert chunks[0].token_count == tk.count_tokens(header + "\n" + chunks[0].body)
    longer = ck.chunk_text("。".join(["句子" * 10] * 12) + "。", target_chars=80)
    assert all(c.token_count > 0 for c in longer)


def test_short_tail_merged_into_previous():
    """尾块不足 min_chars 时并进前一块；宁可某块超目标，也不留语义稀薄的碎块。"""
    text = "甲" * 49 + "。" + "乙" * 49 + "。" + "丙" * 9 + "。"
    merged = ck.chunk_text(text, target_chars=100, min_chars=80)
    assert len(merged) == 1
    assert merged[0].char_len == 112
    assert merged[0].char_len > 100
    raw = ck.chunk_text(text, target_chars=100, min_chars=0)
    assert len(raw) == 2
    assert _squash("".join(c.body for c in merged)) == _squash(text)


def test_untokenizable_text_absorbed_or_skipped_explicitly():
    """纯表情切不出 token：有 header 时吸附保留，无 header 时显式返回空（不是静默丢）。"""
    assert ck.chunk_text("……！🙂") == []
    rescued = ck.chunk_text("……！🙂", context_header="作品：X")
    assert len(rescued) == 1 and rescued[0].body == "……！🙂"
    assert rescued[0].token_count > 0
    mixed = ck.chunk_text("正文一句。\n\n🙂🙂\n\n正文又一句。", target_chars=450, min_chars=0)
    assert "🙂🙂" in "".join(c.body for c in mixed)
    assert all(c.token_count > 0 for c in mixed)


def test_chunk_object_puts_title_in_body_and_header():
    """对象入口：标题既进正文（FTS 可命中作品名）也进 header（embedding 带上下文）。"""
    chunks = ck.chunk_object("作品A", "第一章讲的是龙。", target_chars=450)
    assert len(chunks) == 1
    assert chunks[0].header == "作品A"
    assert chunks[0].body == "作品A\n\n第一章讲的是龙。"
    assert ck.compose_text("作品A", "") == "作品A"
    assert ck.compose_text("", "正文") == "正文"
    named = ck.chunk_object("作品A", "正文。", context_header="作品：A 第 1 章")
    assert named[0].header == "作品：A 第 1 章"


def test_invalid_arguments_raise():
    """边界用例：类型/取值错误必须当场报错，不得夹逼成默认值。"""
    for bad in (None, 5, b"abc"):
        try:
            ck.chunk_text(bad)
        except TypeError:
            pass
        else:
            raise AssertionError("text 非 str 应抛 TypeError：" + repr(bad))
    for kwargs in ({"target_chars": 0}, {"target_chars": -5}, {"min_chars": -1}):
        try:
            ck.chunk_text("正文。", **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError("非法取值应抛 ValueError：" + repr(kwargs))
    try:
        ck.chunk_text("正文。", target_chars=True)
    except TypeError:
        pass
    else:
        raise AssertionError("bool 不是合法 int，应抛 TypeError")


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
