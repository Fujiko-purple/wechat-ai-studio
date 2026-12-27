"""tests.search · Trie 纯内存结构测试（母文档 §12.1）。

不建库、不加载模型，可直接运行：python tests/search/test_trie.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.search import trie as tr  # noqa: E402


def _chapter_trie() -> tr.Trie:
    """「第三章」与「三章」共存的典型场景：长别名与短别名重叠。"""
    t = tr.Trie()
    t.add("第三章", object_type="chapter", object_id=7)
    t.add("三章", object_type="entity", object_id=9)
    t.add("三章", object_type="work", object_id=3)
    return t


def test_longest_match_wins_over_short_alias():
    """重叠时只留最长那条：「三章」不得把「第三章」再吞一次。"""
    t = _chapter_trie()
    hits = t.scan("他说第三章不错")
    assert len(hits) == 1, hits
    hit = hits[0]
    assert hit.term == "第三章"
    assert (hit.start, hit.end) == (2, 5)
    assert hit.object_type == "chapter" and hit.object_id == 7
    assert "他说第三章不错"[hit.start:hit.end] == "第三章"
    assert hit.length == 3 and hit.span == (2, 5)


def test_equal_length_aliases_all_returned():
    """同一位置等长别名必须全部返回：歧义要暴露，不能悄悄选一个。"""
    t = _chapter_trie()
    hits = t.scan("三章")
    assert len(hits) == 2, hits
    assert {h.term for h in hits} == {"三章"}
    assert {h.span for h in hits} == {(0, 2)}
    assert {(h.object_type, h.object_id) for h in hits} == {("entity", 9), ("work", 3)}
    amb = tr.ambiguous_spans(hits)
    assert list(amb) == [(0, 2)], amb
    assert len(amb[(0, 2)]) == 2


def test_no_hit_and_empty_text():
    t = _chapter_trie()
    assert t.scan("今天天气不错") == []
    assert t.scan("") == []
    assert tr.Trie().scan("第三章") == []
    # 空 Trie 与无命中都必须「返回空」而不是抛异常：L0 每轮都要扫一遍。
    assert tr.ambiguous_spans([]) == {}


def test_remove_term():
    t = _chapter_trie()
    assert t.remove("三章") == 2
    assert t.scan("三章") == []
    assert [h.term for h in t.scan("第三章")] == ["第三章"]
    assert t.size() == 1
    # 删没登记过的词条是幂等的 0，不抛异常（归档事件可能重复投递）。
    assert t.remove("三章") == 0
    assert t.remove("不存在的词") == 0


def test_remove_single_owner():
    """按 (object_type, object_id) 精确下线一个归属，其余归属保留。"""
    t = _chapter_trie()
    assert t.remove("三章", object_type="work", object_id=3) == 1
    hits = t.scan("三章")
    assert [(h.object_type, h.object_id) for h in hits] == [("entity", 9)]
    assert t.size() == 2


def test_repeat_add_same_term_different_objects():
    t = tr.Trie()
    t.add("小红", object_type="member", object_id=1)
    t.add("小红", object_type="entity", object_id=2)
    # 完全相同的三元组重复登记必须幂等，否则 Outbox 重投会把结果放大。
    t.add("小红", object_type="member", object_id=1)
    assert t.size() == 1
    hits = t.scan("小红来了")
    assert len(hits) == 2, hits
    assert {(h.object_type, h.object_id) for h in hits} == {("member", 1), ("entity", 2)}


def test_scan_with_chinese_punctuation():
    """中文标点、全角符号都不能扰动下标。"""
    t = _chapter_trie()
    text = "（第三章）：好看！"
    hits = t.scan(text)
    assert len(hits) == 1, hits
    assert (hits[0].start, hits[0].end) == (1, 4), hits
    assert text[hits[0].start:hits[0].end] == "第三章"
    text2 = "他说：“第三章”不错。"
    assert [text2[h.start:h.end] for h in t.scan(text2)] == ["第三章"]


def test_multiple_occurrences_in_order():
    t = _chapter_trie()
    text = "第三章好看，第三章精彩"
    hits = t.scan(text)
    assert [h.span for h in hits] == [(0, 3), (6, 9)], hits
    assert [text[h.start:h.end] for h in hits] == ["第三章", "第三章"]


def test_case_fold_lower_true_and_false():
    folded = tr.Trie()
    folded.add("BGE", object_type="entity", object_id=5)
    hits = folded.scan("bge 模型")
    assert [h.term for h in hits] == ["BGE"]
    assert hits[0].span == (0, 3)
    # 返回给调用方的是注册时的原始写法，不是折叠后的小写。
    assert "bge 模型"[hits[0].start:hits[0].end] == "bge"
    strict = tr.Trie(lower=False)
    strict.add("BGE", object_type="entity", object_id=5)
    assert strict.scan("bge 模型") == []
    assert [h.term for h in strict.scan("BGE 模型")] == ["BGE"]


def test_case_fold_keeps_offsets_on_odd_characters():
    """个别字符 lower 后长度会变；折叠不得让 start/end 漂移。"""
    t = tr.Trie()
    t.add("第三章", object_type="chapter", object_id=7)
    text = chr(0x0130) + "第三章"  # LATIN CAPITAL I WITH DOT ABOVE，lower() 之后是 2 个码位
    hits = t.scan(text)
    assert len(hits) == 1, hits
    assert (hits[0].start, hits[0].end) == (1, 4), hits
    assert text[hits[0].start:hits[0].end] == "第三章"


def test_build_replaces_previous_content():
    t = _chapter_trie()
    t.build([("序章", "chapter", 1), ("尾声", "chapter", 2)])
    assert t.terms() == sorted(["序章", "尾声"])
    assert t.size() == 2
    assert t.scan("第三章") == []
    assert [h.term for h in t.scan("序章之后")] == ["序章"]


def test_terms_size_clear_and_contains():
    t = _chapter_trie()
    assert t.terms() == ["三章", "第三章"]
    assert t.size() == 2 and len(t) == 2
    assert "第三章" in t and "第四章" not in t
    t.clear()
    assert t.size() == 0 and t.terms() == [] and t.scan("第三章") == []
    assert "" not in t


def test_longest_only_false_returns_nested_candidates():
    """关掉 longest_only 时短别名也要冒出来，供调用方自行判优先级。"""
    t = _chapter_trie()
    hits = t.scan("第三章", longest_only=False)
    assert [(h.term, h.span) for h in hits] == [
        ("第三章", (0, 3)),
        ("三章", (1, 3)),
        ("三章", (1, 3)),
    ], hits


def test_short_alias_does_not_swallow_long_name_midway():
    """短别名落在长名字中间时：只认「从该位置起最长」的那一档。"""
    t = tr.Trie()
    t.add("剑来", object_type="work", object_id=1)
    t.add("剑", object_type="entity", object_id=2)
    hits = t.scan("《剑来》第3章")
    assert [(h.term, h.span) for h in hits] == [("剑来", (1, 3))], hits


def test_rejects_empty_term_and_bad_types():
    t = tr.Trie()
    try:
        t.add("", object_type="work", object_id=1)
    except ValueError:
        pass
    else:
        raise AssertionError("空词条必须被拒绝：它会在任何位置命中")
    try:
        t.add("好书", object_type="", object_id=1)
    except ValueError:
        pass
    else:
        raise AssertionError("空 object_type 必须被拒绝")
    try:
        t.add(123, object_type="work", object_id=1)  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise AssertionError("非 str term 必须被拒绝")
    try:
        t.scan(None)  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise AssertionError("非 str text 必须被拒绝")


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    tests = [(n, o) for n, o in sorted(globals().items()) if n.startswith("test_") and callable(o)]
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
