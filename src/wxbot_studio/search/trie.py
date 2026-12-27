"""search.trie · 纯内存作用域 Trie。

状态：W2 实现（母文档 §12.1；词条来源 aliases / entities / works，见 docs/contracts/database-schema.md）。

职责：
- add / build / remove / clear：把 (term, object_type, object_id) 装进前缀树；零 IO、零正则
- scan：一次扫描取出全部命中，返回 term + 原文区间 [start, end) + 归属对象
- 重叠取最长；同一区间多个等长别名全部返回，歧义交给调用方裁决
- lower=True 时做大小写归一，且保证归一是「逐字符一对一」，命中下标仍能对回原文

不做：
- 不替代 ScopePolicy（§12.1）：只给候选与位置，可见性由调用方判定
- 不判定 aliases.match_mode 的 exact / word_boundary：另两种模式由调用方拿到命中位置后再筛
- 不持久化、不连库、不读文件、不加载模型：Trie 是进程内结构，热更新由调用方重建或增删
- 不做模糊匹配 / 拼音 / 编辑距离：命中必须可解释，否则 L0 无法解释自己为什么缩窄了范围

契约：母文档 §12.1
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True, slots=True)
class Match:
    """一次命中。start/end 是**原文**下标（半开区间），可直接切片取原文。"""

    term: str
    start: int
    end: int
    object_type: str
    object_id: int

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def span(self) -> tuple[int, int]:
        return (self.start, self.end)


class _Node:
    """一个前缀节点。entries 只在「这里确实是一个完整词条」时非空。"""

    __slots__ = ("children", "entries")

    def __init__(self) -> None:
        self.children: dict[str, _Node] = {}
        # 键包含「注册时的原始写法」：lower=True 时 "AI" 与 "ai" 会落到同一节点，
        # 但回给调用方的是各自注册的写法，不做二次臆断。
        self.entries: dict[tuple[str, str, int], None] = {}


class Trie:
    """词条前缀树。构造与查询都是 O(文本长度 × 最长词条长度)，无回溯风险。"""

    def __init__(self, *, lower: bool = True) -> None:
        self._lower = bool(lower)
        self._root = _Node()
        self._size = 0  # 有词条落地的节点数 = 去重后的匹配键数量

    # ── 写入 ────────────────────────────────────────────────

    def add(self, term: str, *, object_type: str, object_id: int) -> None:
        """登记一个词条。完全相同的 (term, type, id) 重复登记是幂等的。"""
        if not isinstance(term, str):
            raise TypeError("term 必须是 str，收到 " + type(term).__name__)
        if not term:
            raise ValueError("term 不能为空字符串：空词条会在任何位置命中，污染整条链路")
        if not isinstance(object_type, str) or not object_type:
            raise ValueError("object_type 必须是非空字符串")
        node = self._node_for(term)
        if not node.entries:
            self._size += 1
        node.entries[(term, object_type, object_id)] = None

    def build(self, items: Iterable[tuple[str, str, int]]) -> "Trie":
        """整体重建：先 clear 再逐条 add。用于 Outbox 触发的整表快照替换。"""
        self.clear()
        for term, object_type, object_id in items:
            self.add(term, object_type=object_type, object_id=object_id)
        return self

    def remove(
        self,
        term: str,
        *,
        object_type: str | None = None,
        object_id: int | None = None,
    ) -> int:
        """删除词条，返回真正删掉的对象条目数。

        三个参数都给 = 只删这一个归属；只给 term = 这个词条整体下线；
        只给 object_type / object_id = 按维度批量下线（对象归档时用）。
        """
        if not isinstance(term, str) or not term:
            raise ValueError("term 必须是非空字符串")
        folded = self._fold(term)
        path = self._path(folded)
        if path is None:
            return 0
        node = path[-1]
        doomed = [
            key
            for key in node.entries
            if (object_type is None or key[1] == object_type)
            and (object_id is None or key[2] == object_id)
        ]
        for key in doomed:
            del node.entries[key]
        if not node.entries:
            self._size -= 1
            self._prune(folded, path)
        return len(doomed)

    def clear(self) -> None:
        self._root = _Node()
        self._size = 0

    # ── 查询 ────────────────────────────────────────────────

    def scan(self, text: str, *, longest_only: bool = True) -> list[Match]:
        """扫描文本，返回命中列表（按 start 升序、同起点按 end 升序）。

        longest_only=True（默认）：每个起点只保留最长的那一档长度，命中之间不重叠，
        常用于「第三章」不该被「三章」再吞一次的场景。
        longest_only=False：每个起点返回所有档长度（含被长词条覆盖的短词条），调用方可自行裁决。
        两种模式下，同一区间内的多个别名（不同对象）一律全部返回。
        """
        if not isinstance(text, str):
            raise TypeError("text 必须是 str，收到 " + type(text).__name__)
        if not text or not self._size:
            return []
        haystack = self._fold(text)
        out: list[Match] = []
        total = len(haystack)
        i = 0
        while i < total:
            cursor = self._root
            j = i
            best_end = -1
            best_entries: dict[tuple[str, str, int], None] | None = None
            found: list[tuple[int, dict[tuple[str, str, int], None]]] = []
            while j < total:
                child = cursor.children.get(haystack[j])
                if child is None:
                    break
                cursor = child
                j += 1
                if cursor.entries:
                    if longest_only:
                        # 越长的匹配越优先：同一文本越往后走越晚出现词条，所以取最后一个即可。
                        best_end = j
                        best_entries = cursor.entries
                    else:
                        found.append((j, cursor.entries))
            if longest_only:
                if best_entries is None:
                    i += 1
                    continue
                for term, object_type, object_id in best_entries:
                    out.append(Match(term, i, best_end, object_type, object_id))
                i = best_end  # 已消费的区间不再参与重叠判定
            else:
                for end, entries in found:
                    for term, object_type, object_id in entries:
                        out.append(Match(term, i, end, object_type, object_id))
                i += 1
        # 结果顺序必须与插入顺序无关：同输入同输出，才能被测试与 Trace 复现。
        out.sort(key=lambda m: (m.start, m.end, m.object_type, m.term, str(m.object_id)))
        return out

    def terms(self) -> list[str]:
        """返回全部匹配键（lower=True 时是折叠后的写法），升序。"""
        out: list[str] = []
        stack: list[tuple[str, _Node]] = [("", self._root)]
        while stack:
            prefix, node = stack.pop()
            if node.entries:
                out.append(prefix)
            for char, child in node.children.items():
                stack.append((prefix + char, child))
        out.sort()
        return out

    def size(self) -> int:
        """去重后的匹配键数量（等于 len(terms())）。"""
        return self._size

    def __len__(self) -> int:
        return self._size

    def __contains__(self, term: object) -> bool:
        if not isinstance(term, str) or not term:
            return False
        path = self._path(self._fold(term))
        return bool(path and path[-1].entries)

    # ── 内部 ────────────────────────────────────────────────

    def _fold(self, text: str) -> str:
        if not self._lower:
            return text
        # 逐字符 lower：直接 str.lower() 对个别字符会改变长度（例如 "İ" -> "i̇"），
        # 长度一变 start/end 就对不回原文了，所以这类字符保持原样，宁可漏一次大小写归一。
        out: list[str] = []
        for char in text:
            low = char.lower()
            out.append(low if len(low) == 1 else char)
        return "".join(out)

    def _path(self, term: str) -> list[_Node] | None:
        """沿折叠后的词条走一遍，返回根到词条节点的路径；中途断开返回 None。"""
        node = self._root
        path = [node]
        for char in term:
            child = node.children.get(char)
            if child is None:
                return None
            node = child
            path.append(node)
        return path

    def _node_for(self, term: str) -> _Node:
        """取出（必要时创建）词条末端的节点。"""
        node = self._root
        for char in self._fold(term):
            child = node.children.get(char)
            if child is None:
                child = _Node()
                node.children[char] = child
            node = child
        return node

    def _prune(self, folded: str, path: list[_Node]) -> None:
        """自底向上剪掉「没有词条也没有子节点」的空节点，避免反复增删后内存只涨不落。"""
        for depth in range(len(path) - 1, 0, -1):
            node = path[depth]
            if node.entries or node.children:
                return
            # 路径与 folded 一一对应：走到第 depth 层用的就是 folded[depth-1]
            path[depth - 1].children.pop(folded[depth - 1], None)


def group_by_span(matches: Iterable[Match]) -> dict[tuple[int, int], list[Match]]:
    """按原文区间分组，便于调用方按「同一处命中」统一裁决。"""
    groups: dict[tuple[int, int], list[Match]] = {}
    for match in matches:
        groups.setdefault(match.span, []).append(match)
    return groups


def ambiguous_spans(matches: Iterable[Match]) -> dict[tuple[int, int], list[Match]]:
    """只保留「同一区间指向多个不同对象」的命中：歧义必须被显式暴露，不能悄悄选一个。"""
    out: dict[tuple[int, int], list[Match]] = {}
    for span, group in group_by_span(matches).items():
        owners = {(m.object_type, m.object_id) for m in group}
        if len(owners) > 1:
            out[span] = group
    return out
