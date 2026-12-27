"""search.engine · L2 召回引擎（四通道 + 分层排序）。

状态：W3 实现（2026-12-10）。母文档 §10.3 / §10.4 / §12.2 / §12.3。

职责：
- 按 SearchPlan 跑四条召回通道：本体精确（Tier A）、FTS5 BM25、向量余弦、情景 episode
- 每个候选都带「原始分名」（exact / bm25 / cosine / recency）+ 归一化分，禁止跨来源共用一把尺子
- 所有候选过 ScopePolicy.check_readable 之后才进入 dedupe / rank（§10.3 末段）
- 每个通道的耗时、条数、失败原因都记进 RecallResult.timings / channel_counts / notes
- 同一轮同一 query 的 embedding 只算一次（模块级 LRU，§12.2）

不做：
- 不写 index.db 也不写 world.db：index.db 是可丢弃派生索引，engine 只读（AGENTS 铁律 2）
- 不实现 Reranker：reranker 是注入参数，None 必须能跑通；真重排见 search/reranker.py（§12.4）
- 不联网：need_web=True 只记 notes，联网证据通道属于访问层（§10.3 末段）
- 不决定进不进上下文、不做 token 预算（那是 L3 compiler 的活）
- 不用 standalone_query 去全表扫对象名：对象名命中是 L0/Trie 的职责（§12.1），本通道只吃结构化过滤器

契约：docs/contracts/runtime-dto.md §3；docs/contracts/scope-policy.md；母文档 §10.3、§10.4、§12.2、§12.3
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

import json
import re
import sqlite3
import time
from collections import Counter, OrderedDict
from datetime import datetime
from heapq import merge
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Sequence

import numpy as np

from ..ontology.members import nickname_key
from ..ontology.scope_policy import Decision, check_readable
from ..storage.schema_index import meta as read_index_meta
from .candidate import (
    RecallCandidate,
    RecallChannel,
    chunk_identity,
    dedupe,
    message_identity,
    object_identity,
    rank,
)
from .chunker import can_insert_break_after
from .embedder import unpack_vector
from .plan import SearchPlan
from .tokenizer import TOKENIZER_VERSION, highlight_terms, tokens
from .indexer import OBJECT_TEXT_FIELDS, SUBTYPE_TABLES

# ── 本体通道的相对强度 ────────────────────────────────────────
# 这三个数是**排序用的相对强度，不是概率，也不是与 bm25/cosine 同一把尺子**（§10.4 禁止串味）。
# 它们只回答「同一通道内谁更确定」：名称全等 > 别名映射/作者归属 > 前缀命中。
EXACT_FULL_SCORE = 1.0
EXACT_ALIAS_SCORE = 0.9
EXACT_PREFIX_SCORE = 0.5

#: 每个通道默认上限。limits 可覆盖（RecallRequest.limits）。
DEFAULT_LIMITS: dict[str, int] = {
    "ontology": 20,       # 本体通道总条数
    "fts": 20,            # **每张** FTS5 虚表的上限（消息 / 切片 / 情景各 20）
    "vector": 30,         # 向量通道返回条数
    "episode": 10,        # 情景直取（recency）条数
    "total": 60,          # 最终候选上限（Tier A 永不被这个数字淘汰，见 _trim）
    "snippet_chars": 160, # 给 L3 的片段长度（≤200）
    "vector_scan_max": 20000,  # 单次最多加载多少条向量进矩阵（超出要显式记账）
    "embed_cache_capacity": 128,
    "fts_term_max": 16,   # 单次 MATCH 最多用多少个查询词（2-gram 长句会自然爆量）
    # 0 = 关闭通道级 SQL 作用域预过滤，完全交给 ScopePolicy 兜底（只用于自检/审计；
    # 关闭后会把别的群的行也读进内存再丢掉，线上不要关）
    "prefilter_channels": 1,
}


# ── 请求 / 结果 ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RecallRequest:
    """一轮检索的输入。

    plan 由 L1 产出；scope_set / group_scope_id 一律由服务端注入，模型无权扩张（§10.2）。
    scope_set 只要求具备 readable_ids()；为 None 时本引擎 **fail-closed**（全部拒绝），不当作放行。
    """

    plan: SearchPlan
    scope_set: Any = None
    group_scope_id: int | None = None
    need_web: bool = False
    limits: dict[str, Any] = field(default_factory=dict)

    # 群聊触发边界仅由服务端填写。离线知识库浏览允许无截止时间。
    before_ms: int | None = None
    trigger_msg_uid: str = ""
    # Set by the server only for isolated knowledge tests. Empty means no objects, never all.
    catalogue_ids: tuple[int, ...] | None = None
    # Explicit, local "find this passage" trials only. Never a routing decision.
    locate_literal: bool = False
    # 服务端从当前群消息需求取主题，粗查、旧版计划及知识目录查找均留空。
    reply_subject: str = ""
    # 历史讨论对照只准用严格早于提问的本群原消息。不得由模型或查询过滤器开启。
    messages_only: bool = False
    # 服务端与本轮原话核实过的排除名称。只能收窄当前群知识，不能排除或改写对话。
    exclude_collections: tuple[str, ...] = ()

    def limit(self, name: str) -> int:
        """取限额，非法值一律回落到默认（防止 0/负数把通道关死却没记录）。"""
        default = DEFAULT_LIMITS.get(name, 0)
        raw = self.limits.get(name, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return default
        value = int(raw)
        return value if value > 0 else default


@dataclass(frozen=True, slots=True)
class RecallResult:
    """一轮检索的输出。timings / notes 一律是可 JSON 化的普通 dict。"""

    candidates: list[RecallCandidate] = field(default_factory=list)
    timings: dict[str, int] = field(default_factory=dict)
    channel_counts: dict[str, int] = field(default_factory=dict)
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """只要 run_recall 正常返回就是 True：检索失败不等于不能回答（§10.3 失败语义）。"""
        return not self.notes.get("fatal")

    def to_dict(self) -> dict[str, Any]:
        """整轮结果转成可 JSON 序列化的 dict（Trace 直接落库用）。"""
        return {
            "candidates": [c.model_dump(mode="json") for c in self.candidates],
            "timings": dict(self.timings),
            "channel_counts": dict(self.channel_counts),
            "notes": dict(self.notes),
        }


# ── query embedding 缓存（§12.2） ───────────────────────────


class QueryEmbeddingCache:
    """模块级 LRU。键含 model_id / model_revision / dimension / tokenizer_version / query。

    为什么键里要带 dimension：HashEmbedder 是唯一可配维度的替身，同 model_id 不同维度的
    向量混用会直接算错，而 §12.2 要求的四个键不足以区分它——加维度是超集，不改语义。
    """

    def __init__(self, capacity: int = DEFAULT_LIMITS["embed_cache_capacity"]) -> None:
        self._capacity = max(1, int(capacity))
        self._items: "OrderedDict[tuple, np.ndarray]" = OrderedDict()

    @property
    def capacity(self) -> int:
        return self._capacity

    def set_capacity(self, capacity: int) -> None:
        self._capacity = max(1, int(capacity))
        while len(self._items) > self._capacity:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: tuple) -> np.ndarray | None:
        vec = self._items.get(key)
        if vec is not None:
            self._items.move_to_end(key)
        return vec

    def put(self, key: tuple, vector: np.ndarray) -> np.ndarray:
        self._items[key] = vector
        self._items.move_to_end(key)
        while len(self._items) > self._capacity:
            self._items.popitem(last=False)
        return vector

    def clear(self) -> None:
        self._items.clear()


_EMBED_CACHE = QueryEmbeddingCache()


def clear_embed_cache() -> None:
    """清空查询向量缓存（测试与「换模型后热切换」用）。"""
    _EMBED_CACHE.clear()


def _embedder_identity(embedder: Any) -> tuple[str, str, int]:
    """从 embedder 读 (model_id, revision, dimension)；读不到就把该维度留空，不臆造。"""
    model_id = str(getattr(embedder, "model_id", "") or "")
    revision_obj = getattr(embedder, "revision", "")
    revision = str(getattr(revision_obj, "revision", revision_obj) or "")
    try:
        dimension = int(getattr(embedder, "dimension", 0) or 0)
    except (TypeError, ValueError):
        dimension = 0
    return model_id, revision, dimension


def embed_query_cached(embedder: Any, query: str, *, capacity: int | None = None) -> np.ndarray:
    """算查询向量（带缓存）。同一轮同一 query 只算一次，返回的数组只读。"""
    if embedder is None:
        raise ValueError("embed_query_cached 需要 embedder")
    if capacity is not None:
        _EMBED_CACHE.set_capacity(capacity)
    model_id, revision, dimension = _embedder_identity(embedder)
    key = (model_id, revision, dimension, TOKENIZER_VERSION, str(query))
    cached = _EMBED_CACHE.get(key)
    if cached is not None:
        return cached
    vector = np.asarray(embedder.embed_query(str(query)), dtype=np.float32).reshape(-1)
    vector = np.ascontiguousarray(vector, dtype=np.float32).copy()
    vector.setflags(write=False)  # 缓存对象共享给多个调用方，别让人就地改坏
    return _EMBED_CACHE.put(key, vector)


# ── 纯函数小工具 ───────────────────────────────────────────


def _col(row: Any, name: str, index: int) -> Any:
    """按列名取值；调用方给的连接可能没设 sqlite3.Row，回落到下标。"""
    try:
        return row[name]
    except (TypeError, IndexError, KeyError):
        return row[index]


def _in_clause(column: str, values: Iterable[Any] | None) -> tuple[str, list[Any]]:
    """生成「 AND col IN (?,?,?)」片段；values 为空时退化成空串（= 不按作用域过滤）。"""
    if values is None:
        return "", []
    try:
        ids = sorted({int(v) for v in values})
    except (TypeError, ValueError):
        return "", []
    if not ids:
        return "", []
    return " AND " + column + " IN (" + ",".join("?" for _ in ids) + ")", ids


def _like_prefix(term: str) -> str:
    """把用户输入转成「前缀 LIKE」的安全模式：转义 % / _ / 反斜杠本身。"""
    escaped = str(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _clip(text: str, limit: int) -> str:
    """折叠空白后截断到 limit 字符，截断时补省略号（不静默砍掉半个字）。"""
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    return raw[:limit] + "…"


def _term_hits(text: str, term: str):
    """同一词按结束位置递增。允许重叠，避免为整篇原文存下全部命中。"""
    start = text.find(term)
    while start >= 0:
        yield start + len(term), start, term
        start = text.find(term, start + 1)


def make_snippet(text: str, terms: Sequence[str] = (), *, limit: int = DEFAULT_LIMITS["snippet_chars"]) -> str:
    """在片段长度内尽量保留更多不同查询词，避免反复出现的人名挤掉关键情节。

    terms 是 FTS 查询词（含双引号包装），这里只用于「窗口落在哪」；不改变原文。
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    start, end = _snippet_span(raw, terms, limit)
    return ("…" if start else "") + raw[start:end] + ("…" if end < len(raw) else "")


def _snippet_span(raw: str, terms: Sequence[str], limit: int) -> tuple[int, int]:
    """返回原字符串的半开区间，不改变标点、空白或大小写。"""
    if len(raw) <= limit:
        return 0, len(raw)
    words = {str(t).strip('"').replace('""', '"') for t in terms}
    hits = merge(*(_term_hits(raw, word) for word in words if 0 < len(word) <= limit))
    # 对每个右端点，只需记每个词最靠右的起点。相同覆盖数保留较早的片段。
    latest: dict[str, int] = {}
    best = 0
    start = 0
    for right, left, word in hits:
        latest[word] = left
        positions = [p for p in latest.values() if p >= right - limit]
        if len(positions) > best:
            best = len(positions)
            start = max(0, min(positions) - limit // 4, right - limit)
            if best == len(words):
                break
    if not best:
        return 0, limit
    end = min(len(raw), start + limit)
    start = max(0, end - limit)
    return start, end


_CJK_RANGES = (
    (0x3040, 0x30FF),
    (0x31F0, 0x31FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x20000, 0x2FA1F),
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _all_cjk(text: str) -> bool:
    return bool(text) and all(_is_cjk(ch) for ch in text)


def approx_text_from_tokenized(tokenized: str) -> str:
    """把 cjk2gram 预分词文本**近似还原**成可读片段（不是原文，标点与大小写已丢失）。

    为什么需要它：index.db 的 message_docs / episode_docs 只存 tokenized_content，
    没有原文列；直接把这串「第三 三章 章内」丢给 L3，模型读起来是噪声。
    还原规则是确定性的：重叠 2-gram 只在「下一个 2-gram 的首字 == 当前段尾字」时续接，
    因此不会凭空造字；但**原文的标点与空格无法恢复**，provenance 里必须标注片段来源。
    """
    parts: list[str] = []
    for token in str(tokenized or "").split():
        if (
            len(token) == 2
            and _all_cjk(token)
            and parts
            and _all_cjk(parts[-1])
            and parts[-1][-1] == token[0]
        ):
            parts[-1] += token[-1]
        else:
            parts.append(token)
    out = ""
    for part in parts:
        if not out:
            out = part
        elif _all_cjk(out[-1]) and _all_cjk(part[0]):
            out += part
        else:
            out += " " + part
    return out


# ── 通道 1：本体精确（Tier A） ──────────────────────────────


def _object_meta(world: Any, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """批量取对象的作用域与状态。status 是 ScopePolicy 判 archived 的唯一依据（§9.2-8）。"""
    wanted = sorted({int(i) for i in ids})
    if not wanted:
        return {}
    ph = ",".join("?" for _ in wanted)
    rows = world.execute(
        "SELECT id, object_type, scope_id, status FROM objects WHERE id IN (" + ph + ")",
        wanted,
    ).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        oid = int(_col(row, "id", 0))
        out[oid] = {
            "object_type": str(_col(row, "object_type", 1)),
            "scope_id": int(_col(row, "scope_id", 2)),
            "status": str(_col(row, "status", 3)),
        }
    return out


#: 各对象类型的「标题 + 正文片段」列；只读 world.db，不猜字段名（docs/contracts/database-schema.md §2）。
_DETAIL_SQL: dict[str, str] = {
    "work": "SELECT object_id, title, overview FROM works WHERE object_id IN ({ph})",
    "chapter": (
        "SELECT object_id, title, CASE WHEN chapter_summary <> '' THEN chapter_summary "
        "ELSE substr(content, 1, 200) END FROM chapters WHERE object_id IN ({ph})"
    ),
    "entity": "SELECT object_id, canonical_name, summary FROM entities WHERE object_id IN ({ph})",
    "member": "SELECT object_id, display_name, profile_summary FROM members WHERE object_id IN ({ph})",
    "meme": "SELECT object_id, term, meaning FROM memes WHERE object_id IN ({ph})",
    "episode": "SELECT object_id, topic_title, summary FROM episodes WHERE object_id IN ({ph})",
    "record": "SELECT object_id, title, summary FROM records WHERE object_id IN ({ph})",
}


def _object_details(world: Any, ids_by_type: dict[str, list[int]]) -> dict[int, tuple[str, str]]:
    """批量取 (标题, 正文片段)。类型不在表里（未知类型）就跳过，不抛。"""
    out: dict[int, tuple[str, str]] = {}
    for object_type, ids in ids_by_type.items():
        template = _DETAIL_SQL.get(object_type)
        wanted = sorted({int(i) for i in ids})
        if template is None or not wanted:
            continue
        ph = ",".join("?" for _ in wanted)
        rows = world.execute(template.format(ph=ph), wanted).fetchall()
        for row in rows:
            out[int(_col(row, "object_id", 0))] = (
                str(_col(row, "title", 1) or ""),
                str(_col(row, "snippet", 2) or ""),
            )
    return out


def _match_name(
    world: Any,
    *,
    term: str,
    sql_from: str,
    id_expr: str,
    name_expr: str,
    scope_expr: str,
    scope_ids: Iterable[int] | None,
    add: Any,
    reason: str,
    allowed: bool,
) -> list[int]:
    """对一个名称列做「全等 → 前缀」两档匹配，返回命中的对象 id。

    前缀档一定也会命中全等（LIKE 包含），但 _add 只保留更高强度，所以分档不会被前缀拉低。
    LIKE 由 SQLite 负责 ASCII 大小写不敏感——中文无大小写，拉丁名这样更接近人的直觉。
    """
    if not allowed or not term:
        return []
    scope_sql, scope_params = _in_clause(scope_expr, scope_ids)
    found: list[int] = []
    exact_sql = (
        "SELECT " + id_expr + " AS oid FROM " + sql_from
        + " WHERE " + name_expr + " = ?" + scope_sql
    )
    for row in world.execute(exact_sql, [term] + scope_params).fetchall():
        oid = int(_col(row, "oid", 0))
        add(oid, EXACT_FULL_SCORE, reason + ":exact")
        found.append(oid)
    prefix_sql = (
        "SELECT " + id_expr + " AS oid FROM " + sql_from
        + " WHERE " + name_expr + " LIKE ? ESCAPE '\\'" + scope_sql
    )
    for row in world.execute(prefix_sql, [_like_prefix(term)] + scope_params).fetchall():
        oid = int(_col(row, "oid", 0))
        add(oid, EXACT_PREFIX_SCORE, reason + ":prefix")
        found.append(oid)
    return found


def _match_alias(
    world: Any,
    *,
    term: str,
    scope_ids: Iterable[int] | None,
    target_types: set[str],
    add: Any,
    reason: str,
) -> list[tuple[int, str]]:
    """在 aliases 表里查别名（全等→前缀），返回 [(object_id, object_type)]。

    别名和目标分别检查，避免从其他群的别名推断共享对象。
    """
    if not term:
        return []
    scope_sql, scope_params = _in_clause("o.scope_id", scope_ids)
    alias_sql, alias_params = _in_clause("a.scope_id", scope_ids)
    scope_sql += alias_sql + " AND o.status = 'active'"
    scope_params.extend(alias_params)
    type_sql, type_params = ("", [])
    if target_types:
        ph = ",".join("?" for _ in sorted(target_types))
        type_sql = " AND o.object_type IN (" + ph + ")"
        type_params = sorted(target_types)
    base = (
        "SELECT a.alias AS alias, o.id AS oid, o.object_type AS object_type "
        "FROM aliases a JOIN objects o ON o.id = a.target_object_id "
        "WHERE a.alias "
    )
    out: list[tuple[int, str]] = []
    for op, strength in (("=", EXACT_ALIAS_SCORE), ("LIKE ? ESCAPE '\\'", EXACT_PREFIX_SCORE)):
        if op == "=":
            sql = base + "= ?" + type_sql + scope_sql
            params: list[Any] = [term] + type_params + scope_params
        else:
            sql = base + op + type_sql + scope_sql
            params = [_like_prefix(term)] + type_params + scope_params
        for row in world.execute(sql, params).fetchall():
            oid = int(_col(row, "oid", 1))
            otype = str(_col(row, "object_type", 2))
            add(oid, strength, reason)
            out.append((oid, otype))
    return out


def recall_ontology(
    world: Any,
    plan: SearchPlan,
    *,
    scope_ids: Iterable[int] | None = None,
    limit: int = DEFAULT_LIMITS["ontology"],
    excluded_ids: frozenset[int] = frozenset(),
    snippet_chars: int = DEFAULT_LIMITS["snippet_chars"],
    notes: dict[str, Any] | None = None,
) -> list[RecallCandidate]:
    """本体精确通道：objects + 别名表的结构化命中，**一律 Tier A**（§10.4）。

    匹配强度写死在模块头部（EXACT_FULL_SCORE=1.0 / EXACT_ALIAS_SCORE=0.9 / EXACT_PREFIX_SCORE=0.5）：
    它是「同一通道内的相对强度」，用于排序，**不是概率**，也不与 bm25 / cosine 换算。

    只吃 SearchPlan.filters 里有结构化键的那几个（work_title / author_alias / entity_name /
member_name / chapter_order）；没有过滤器时本通道不猜：全表/子串扫对象名是 L0 Trie 的职责，
在这里扫会变成不可解释的假命中，也会把每个请求拖成全表扫描。
    """
    if world is None:
        _note(notes, "ontology_skipped", "no_world")
        return []
    limit = _positive(limit, DEFAULT_LIMITS["ontology"])
    targets = set(plan.target_types)

    def allowed(object_type: str) -> bool:
        return not targets or object_type in targets

    hits: dict[int, list[Any]] = {}  # object_id -> [strength, [reasons]]

    def add(object_id: int, strength: float, reason: str) -> None:
        if int(object_id) in excluded_ids:
            return
        entry = hits.get(int(object_id))
        if entry is None:
            hits[int(object_id)] = [float(strength), [reason]]
            return
        if strength > entry[0]:
            entry[0] = float(strength)
        if reason not in entry[1]:
            entry[1].append(reason)

    work_title = plan.filter_str("work_title")
    author_alias = plan.filter_str("author_alias")
    entity_name = plan.filter_str("entity_name")
    member_name = plan.filter_str("member_name")
    chapter_order = plan.filter_int("chapter_order")

    # 只查章节时，作品仍是定位章号的条件，但不应把作品概览当作章节返回。
    resolve_work = allowed("work") or (allowed("chapter") and chapter_order is not None)

    def add_work(oid: int, strength: float, reason: str) -> None:
        if allowed("work"):
            add(oid, strength, reason)

    work_ids = _match_name(
        world,
        term=work_title or "",
        sql_from="works w JOIN objects o ON o.id = w.object_id",
        id_expr="w.object_id",
        name_expr="w.title",
        scope_expr="o.scope_id",
        scope_ids=scope_ids,
        add=add_work,
        reason="work_title",
        allowed=resolve_work,
    )
    work_alias_hits = (
        _match_alias(
            world,
            term=work_title,
            scope_ids=scope_ids,
            target_types={"work"},
            add=add_work,
            reason="work_title:alias",
        )
        if work_title and resolve_work
        else []
    )
    for oid, otype in work_alias_hits:
        if otype == "work":
            work_ids.append(oid)

    member_ids = _match_name(
        world,
        term=member_name or "",
        sql_from="members m JOIN objects o ON o.id = m.object_id",
        id_expr="m.object_id",
        name_expr="m.display_name",
        scope_expr="o.scope_id",
        scope_ids=scope_ids,
        add=add,
        reason="member_name",
        allowed=allowed("member"),
    )
    _match_name(
        world,
        term=entity_name or "",
        sql_from="entities e JOIN objects o ON o.id = e.object_id",
        id_expr="e.object_id",
        name_expr="e.canonical_name",
        scope_expr="o.scope_id",
        scope_ids=scope_ids,
        add=add,
        reason="entity_name",
        allowed=allowed("entity"),
    )

    # 作者别名：先落别名/名字命中的 member，再沿 works.author_object_id 展开作品（§10.4 明确作者归属）
    for probe, reason in ((author_alias, "author_alias"), (member_name, "member_name")):
        if not probe:
            continue
        for oid, otype in _match_alias(
            world,
            term=probe,
            scope_ids=scope_ids,
            target_types={"member"},
            add=add,
            reason=reason + ":alias",
        ):
            if otype == "member":
                member_ids.append(oid)

    member_ids = sorted(set(member_ids))
    if member_ids and allowed("work"):
        ph = ",".join("?" for _ in member_ids)
        scope_sql, scope_params = _in_clause("o.scope_id", scope_ids)
        sql = (
            "SELECT w.object_id AS oid FROM works w JOIN objects o ON o.id = w.object_id "
            "WHERE w.author_object_id IN (" + ph + ")" + scope_sql
        )
        for row in world.execute(sql, member_ids + scope_params).fetchall():
            oid = int(_col(row, "oid", 0))
            add(oid, EXACT_ALIAS_SCORE, "author_alias:works")
            work_ids.append(oid)

    work_ids = sorted({int(i) for i in work_ids})
    if chapter_order is not None and allowed("chapter") and (work_ids or not work_title):
        scope_sql, scope_params = _in_clause("o.scope_id", scope_ids)
        if work_ids:
            ph = ",".join("?" for _ in work_ids)
            sql = (
                "SELECT c.object_id AS oid FROM chapters c JOIN objects o ON o.id = c.object_id "
                "WHERE c.work_object_id IN (" + ph + ") AND c.order_no = ?" + scope_sql
            )
            params: list[Any] = work_ids + [float(chapter_order)] + scope_params
            strength, reason = EXACT_FULL_SCORE, "chapter_order:with_work"
        else:
            # 只有章节号没有书名：不是「确定性命中」的完整条件，强度降一档并记账
            sql = (
                "SELECT c.object_id AS oid FROM chapters c JOIN objects o ON o.id = c.object_id "
                "WHERE c.order_no = ?" + scope_sql
            )
            params = [float(chapter_order)] + scope_params
            strength, reason = EXACT_PREFIX_SCORE, "chapter_order:without_work"
            _note(notes, "ontology_chapter_order_without_work", True)
        for row in world.execute(sql, params).fetchall():
            add(int(_col(row, "oid", 0)), strength, reason)

    if not hits:
        return []

    meta = _object_meta(world, hits.keys())
    by_type: dict[str, list[int]] = {}
    for oid, info in meta.items():
        by_type.setdefault(info["object_type"], []).append(oid)
    details = _object_details(world, by_type)

    out: list[RecallCandidate] = []
    for oid, (strength, reasons) in hits.items():
        info = meta.get(oid)
        if info is None:
            continue  # 探测到 id 但对象已不存在：丢弃，不臆造一条只剩 id 的候选
        title, body = details.get(oid, ("", ""))
        out.append(
            RecallCandidate(
                channel=RecallChannel.ONTOLOGY,
                identity=object_identity(info["object_type"], oid),
                scope_id=int(info["scope_id"]),
                tier="A",
                object_type=info["object_type"],
                object_id=str(oid),
                title=title,
                snippet=_clip(body, snippet_chars),
                raw_score=float(strength),
                raw_score_name="exact",
                normalized_score=min(1.0, max(0.0, float(strength))),
                provenance={
                    "table": "objects",
                    "status": info["status"],
                    "matched": list(reasons),
                    "score_scale": "exact_relative",
                },
            )
        )
    out.sort(key=lambda c: (-(c.raw_score or 0.0), c.identity))
    return out[:limit]


# ── 通道 2：FTS5 BM25 ────────────────────────────────────────


def _bm25_batch(batch: list[RecallCandidate]) -> list[RecallCandidate]:
    """批内最大值归一：bm25 无上界，只有批内归一才能拿去粗排（仅粗排，不冒充同一量纲）。"""
    top = max((c.raw_score or 0.0) for c in batch) if batch else 0.0
    if top <= 0.0:
        return [c.model_copy(update={"normalized_score": 0.0}) for c in batch]
    return [
        c.model_copy(update={"normalized_score": min(1.0, max(0.0, (c.raw_score or 0.0) / top))})
        for c in batch
    ]


def _fts_rows(conn: Any, sql: str, params: list[Any], terms: list[str], limit: int) -> tuple[list[Any], str]:
    """跑一次 FTS5 查询并返回 (行, 实际用的匹配模式)。

    模式选择（查询端是 2-gram，这一条直接决定召回率）：
    - 短查询（≤2 个词）先 AND：几乎等于短语匹配，精度最高；一个词时 AND/OR 本来就等价。
    - 长查询先 OR：一句中文能切出十几个 2-gram，全部 AND 等于要求原文包含整句的所有相邻二字，
      在真实语料上几乎必然全灭。BM25 本身就会把「命中词更多」的文档排前面，精度由排序承担。
    - 首选模式返回空时再试另一种，避免两头落空；实际模式记进 provenance["match_mode"]。
    MATCH 表达式整个走参数绑定（? ），绝不字符串拼接——否则用户输入就是 FTS5 语法注入面。
    """
    primary = "all" if len(terms) <= 2 else "any"
    order = [primary] + ([("any" if primary == "all" else "all")] if len(terms) > 1 else [])
    attempts = [(mode, (" AND " if mode == "all" else " OR ").join(terms)) for mode in order]
    last_sql_error: Exception | None = None
    succeeded = False
    for mode, expression in attempts:
        try:
            rows = conn.execute(sql, [expression] + params + [limit]).fetchall()
        except sqlite3.Error as exc:  # 坏查询不该炸整轮：这一档失败就换下一档
            last_sql_error = exc
            continue
        succeeded = True
        if rows:
            return list(rows), mode
    if not succeeded and last_sql_error is not None:
        # 两种模式都失败了才算真错：抛出去，由 run_recall 记 channel_error（不在这里静默吞掉）
        raise last_sql_error
    return [], attempts[0][0]


def recall_fts(
    index: Any,
    plan: SearchPlan,
    *,
    scope_ids: Iterable[int] | None = None,
    before_ms: int | None = None,
    trigger_msg_uid: str = "",
    group_scope_id: int | None = None,
    blocked_episodes: str | None = None,
    catalogue_ids: tuple[int, ...] | None = None,
    messages_only: bool = False,
    limit: int = DEFAULT_LIMITS["fts"],
    snippet_chars: int = DEFAULT_LIMITS["snippet_chars"],
    term_max: int = DEFAULT_LIMITS["fts_term_max"],
    notes: dict[str, Any] | None = None,
) -> list[RecallCandidate]:
    """FTS5 通道：bm25(负数，越小越相关) → raw_score = -bm25，raw_score_name = "bm25"。

    三张虚表都查：fts_messages / fts_chunks / fts_episodes。情景块（fts_episodes）的命中标成
    channel=episode，这样「情景」既是一个独立通道，又不会跟 recall_episodes 各算一次同一条。
    消息与情景只 join 回 doc 表拿作用域 + 预分词正文（原文不在 index.db 里）；切片 join 回
    chunks 拿原文 body 与 header。
    """
    if index is None:
        _note(notes, "fts_skipped", "no_index")
        return []
    limit = _positive(limit, DEFAULT_LIMITS["fts"])
    terms = highlight_terms(plan.standalone_query or "")
    if not terms:
        _note(notes, "fts_skipped", "empty_query")
        return []
    term_max = _positive(term_max, DEFAULT_LIMITS["fts_term_max"])
    if len(terms) > term_max:
        terms = terms[:term_max]
        _note(notes, "fts_terms_truncated", term_max)

    time_from = plan.filter_int("time_from_ms")
    time_to = plan.filter_int("time_to_ms")
    batch: list[RecallCandidate] = []

    # ── 消息 ──
    where: list[str] = []
    params: list[Any] = []
    scope_sql, scope_params = _in_clause("m.group_scope_id", scope_ids)
    if scope_sql:
        where.append(scope_sql[len(" AND "):])
        params.extend(scope_params)
    if group_scope_id is not None:
        where.append("m.group_scope_id = ?")
        params.append(group_scope_id)
    if before_ms is not None:
        where.append("m.ts_ms < ?")
        params.append(before_ms)
    if trigger_msg_uid:
        where.append("m.msg_uid <> ?")
        params.append(trigger_msg_uid)
    if time_from is not None:
        where.append("m.ts_ms >= ?")
        params.append(int(time_from))
    if time_to is not None:
        where.append("m.ts_ms <= ?")
        params.append(int(time_to))
    # 先走全文倒排索引，再按 rowid 取消息并校验群和时间。普通 JOIN 在大群上
    # 可能先扫整群时间索引，对每条消息各做一次 MATCH。显式固定同分顺序。
    sql = (
        "SELECT m.msg_uid AS msg_uid, m.group_scope_id AS scope_id, m.ts_ms AS ts_ms, "
        "m.tokenized_content AS tokenized, bm25(fts_messages) AS score "
        "FROM fts_messages CROSS JOIN message_docs m ON m.doc_id = fts_messages.rowid "
        "WHERE fts_messages MATCH ?"
        + ("".join(" AND " + w for w in where) if where else "")
        + " ORDER BY score, m.ts_ms, m.doc_id LIMIT ?"
    )
    rows, mode = _fts_rows(index, sql, params, terms, limit) if catalogue_ids is None else ([], "omitted")
    modes: dict[str, str] = {"messages": mode}
    msg_batch: list[RecallCandidate] = []
    for row in rows:
        uid = str(_col(row, "msg_uid", 0))
        text = approx_text_from_tokenized(str(_col(row, "tokenized", 3) or ""))
        msg_batch.append(
            RecallCandidate(
                channel=RecallChannel.FTS,
                identity=message_identity(uid),
                scope_id=int(_col(row, "scope_id", 1)),
                tier="B",
                msg_uid=uid,
                title="",
                snippet=make_snippet(text, terms, limit=snippet_chars),
                raw_score=float(-( _col(row, "score", 4) or 0.0 )),
                raw_score_name="bm25",
                provenance={
                    "table": "fts_messages",
                    "ts_ms": int(_col(row, "ts_ms", 2)),
                    "match_mode": mode,
                    "snippet_source": "tokenized_content",
                },
            )
        )
    batch.extend(_bm25_batch(msg_batch))
    if messages_only:
        # Manual source lookup can only use the original conversation. Never widen a catalogue request.
        return batch

    # ── 切片 ──
    scope_sql, scope_params = _in_clause("c.scope_id", scope_ids)
    if catalogue_ids is not None:
        scope_sql += " AND c.parent_id IN (SELECT value FROM json_each(?))"
        scope_params.append(json.dumps([str(i) for i in catalogue_ids]))
    if catalogue_ids is not None or before_ms is not None or time_to is not None or trigger_msg_uid:
        # 无独立时间字段的历史切片走消息/情景专用通道。
        scope_sql += " AND c.parent_type = 'object'"
    if blocked_episodes:
        scope_sql += " AND (c.parent_type <> 'object' OR c.parent_id NOT IN (SELECT value FROM json_each(?)))"
        scope_params.append(blocked_episodes)
    elif before_ms is not None or time_to is not None:
        # 单独调用本通道时无法判定切片是否来自未来情景。
        return batch
    sql_chunks = (
        "SELECT c.chunk_id AS chunk_id, c.scope_id AS scope_id, c.parent_type AS parent_type, "
        "c.parent_id AS parent_id, c.chunk_ord AS chunk_ord, c.header AS header, c.body AS body, "
        "bm25(fts_chunks) AS score, c.source_version AS source_version "
        "FROM fts_chunks JOIN chunks c ON c.chunk_id = fts_chunks.rowid "
        "WHERE fts_chunks MATCH ?" + scope_sql + " ORDER BY score LIMIT ?"
    )
    rows, mode = _fts_rows(index, sql_chunks, scope_params, terms, limit)
    modes["chunks"] = mode
    chunk_batch: list[RecallCandidate] = []
    for row in rows:
        cid = int(_col(row, "chunk_id", 0))
        chunk_batch.append(
            RecallCandidate(
                channel=RecallChannel.FTS,
                identity=chunk_identity(cid),
                scope_id=int(_col(row, "scope_id", 1)),
                tier="B",
                chunk_id=cid,
                title=str(_col(row, "header", 5) or ""),
                snippet=make_snippet(str(_col(row, "body", 6) or ""), terms, limit=snippet_chars),
                raw_score=float(-(_col(row, "score", 7) or 0.0)),
                raw_score_name="bm25",
                provenance={
                    "table": "fts_chunks",
                    "source_version": int(_col(row, "source_version", 8)),
                    "parent_type": str(_col(row, "parent_type", 2)),
                    "parent_id": str(_col(row, "parent_id", 3)),
                    "chunk_ord": int(_col(row, "chunk_ord", 4)),
                    "match_mode": mode,
                    "snippet_source": "chunks.body",
                },
            )
        )
    batch.extend(_bm25_batch(chunk_batch))
    if catalogue_ids is not None:
        _note(notes, "fts_mode", modes)
        return batch

    # ── 情景块 ──
    scope_sql, scope_params = _in_clause("e.group_scope_id", scope_ids)
    # episode_docs 只有开始时间，截止前必须确认整段已结束。
    if group_scope_id is not None:
        scope_sql += " AND e.group_scope_id = ?"
        scope_params.append(group_scope_id)
    if blocked_episodes:
        scope_sql += " AND e.episode_object_id NOT IN (SELECT value FROM json_each(?))"
        scope_params.append(blocked_episodes)
    sql_episodes = (
        "SELECT e.episode_object_id AS episode_id, e.group_scope_id AS scope_id, "
        "e.start_ts_ms AS start_ts_ms, e.tokenized_content AS tokenized, "
        "bm25(fts_episodes) AS score, e.source_version AS source_version "
        "FROM fts_episodes JOIN episode_docs e ON e.doc_id = fts_episodes.rowid "
        "WHERE fts_episodes MATCH ?" + scope_sql + " ORDER BY score LIMIT ?"
    )
    rows, mode = _fts_rows(index, sql_episodes, scope_params, terms, limit)
    modes["episodes"] = mode
    _note(notes, "fts_match_modes", modes)
    ep_batch: list[RecallCandidate] = []
    for row in rows:
        raw_id = _col(row, "episode_id", 0)
        try:
            object_id = int(raw_id)
        except (TypeError, ValueError):
            object_id = None
        ep_batch.append(
            RecallCandidate(
                channel=RecallChannel.EPISODE,
                identity=object_identity("episode", object_id if object_id is not None else raw_id),
                scope_id=int(_col(row, "scope_id", 1)),
                tier="B",
                object_type="episode",
                object_id=None if object_id is None else str(object_id),
                snippet=make_snippet(
                    approx_text_from_tokenized(str(_col(row, "tokenized", 3) or "")),
                    terms,
                    limit=snippet_chars,
                ),
                raw_score=float(-(_col(row, "score", 4) or 0.0)),
                raw_score_name="bm25",
                provenance={
                    "table": "fts_episodes",
                    "source_version": int(_col(row, "source_version", 5)),
                    "start_ts_ms": int(_col(row, "start_ts_ms", 2)),
                    "match_mode": mode,
                    "snippet_source": "tokenized_content",
                },
            )
        )
    batch.extend(_bm25_batch(ep_batch))
    return batch


# ── 通道 3：向量余弦 ────────────────────────────────────────


def recall_vector(
    index: Any,
    plan: SearchPlan,
    query_vector: Any = None,
    *,
    scope_ids: Iterable[int] | None = None,
    objects_only: bool = False,
    blocked_episodes: str | None = None,
    limit: int = DEFAULT_LIMITS["vector"],
    snippet_chars: int = DEFAULT_LIMITS["snippet_chars"],
    model_id: str | None = None,
    model_revision: str | None = None,
    notes: dict[str, Any] | None = None,
) -> list[RecallCandidate]:
    """向量通道：embeddings ⋈ chunks 按 scope 过滤 → float32 矩阵 → 与 query 点积。

    落盘向量在写入前已做 L2 归一化（embedder.pack_vector 的上游），所以**点积即余弦**；
    这里不重算范数，但会把「范数明显不是 1」的行数记进 notes（数据健康信号，属巡检职责）。
    raw_score = cosine，raw_score_name = "cosine"，normalized_score = (cos+1)/2 —— 余弦与
    bm25/exact 不是一把尺子，归一化只用于粗排（§10.4）。
    空表 / 无模型 / 维度不匹配一律返回空列表 + notes 原因，**不抛异常**（检索失败≠不能回答）。
    """
    if index is None:
        _note(notes, "vector_skipped", "no_index")
        return []
    if query_vector is None:
        _note(notes, "vector_skipped", "no_query_vector")
        return []
    try:
        query = np.asarray(query_vector, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError) as exc:
        _note(notes, "vector_skipped", "bad_query_vector: " + type(exc).__name__)
        return []
    if query.size == 0 or not np.all(np.isfinite(query)):
        _note(notes, "vector_skipped", "bad_query_vector")
        return []
    limit = _positive(limit, DEFAULT_LIMITS["vector"])

    meta = _index_meta_soft(index)
    if model_id is None:
        model_id = str(meta.get("embedding_model_id") or "") or None
    if model_revision is None:
        model_revision = str(meta.get("embedding_model_revision") or "") or None

    where = ["e.dimension = ?"]
    if objects_only:
        where.append("c.parent_type = 'object'")
    params: list[Any] = [int(query.size)]
    if blocked_episodes:
        where.append("(c.parent_type <> 'object' OR c.parent_id NOT IN (SELECT value FROM json_each(?)))")
        params.append(blocked_episodes)
    if model_id is not None:
        where.append("e.model_id = ?")
        params.append(str(model_id))
    if model_revision is not None:
        where.append("e.model_revision = ?")
        params.append(str(model_revision))
    scope_sql, scope_params = _in_clause("c.scope_id", scope_ids)
    if scope_sql:
        where.append(scope_sql[len(" AND "):])
        params.extend(scope_params)
    scan_max = _positive(DEFAULT_LIMITS["vector_scan_max"], DEFAULT_LIMITS["vector_scan_max"])
    sql = (
        "SELECT c.chunk_id AS chunk_id, c.scope_id AS scope_id, c.parent_type AS parent_type, "
        "c.parent_id AS parent_id, c.header AS header, c.body AS body, "
        "e.vector_data AS vector_data, e.dimension AS dimension, c.source_version AS source_version "
        "FROM embeddings e JOIN chunks c ON c.chunk_id = e.chunk_id "
        "WHERE " + " AND ".join(where) + " ORDER BY c.chunk_id LIMIT ?"
    )
    started = time.perf_counter()
    rows = list(index.execute(sql, params + [scan_max]).fetchall())
    load_ms = int((time.perf_counter() - started) * 1000)
    if not rows:
        total = _embedding_total(index)
        _note(notes, "vector_skipped", "embeddings_empty" if total == 0 else "no_vector_row_matches_filter")
        _note(notes, "vector_matrix", {"rows": 0, "dimension": int(query.size), "load_ms": load_ms})
        return []
    if len(rows) >= scan_max:
        _note(notes, "vector_matrix_truncated_scan_max", scan_max)

    vectors: list[np.ndarray] = []
    keep: list[Any] = []
    skewed = 0
    for row in rows:
        dim = int(_col(row, "dimension", 7))
        try:
            vec = unpack_vector(bytes(_col(row, "vector_data", 6)), dim)
        except (TypeError, ValueError):
            continue
        if vec.size != query.size:
            continue
        norm = float(np.linalg.norm(vec))
        if abs(norm - 1.0) > 1e-3:
            skewed += 1
        vectors.append(vec)
        keep.append(row)
    if not vectors:
        _note(notes, "vector_skipped", "all_vectors_dimension_mismatch")
        return []
    matrix = np.vstack(vectors).astype(np.float32, copy=False)
    scores = matrix @ query
    order = np.argsort(-scores)[:limit]

    out: list[RecallCandidate] = []
    for position in order:
        row = keep[int(position)]
        cosine = float(scores[int(position)])
        cid = int(_col(row, "chunk_id", 0))
        out.append(
            RecallCandidate(
                channel=RecallChannel.VECTOR,
                identity=chunk_identity(cid),
                scope_id=int(_col(row, "scope_id", 1)),
                tier="B",
                chunk_id=cid,
                title=str(_col(row, "header", 4) or ""),
                snippet=_clip(str(_col(row, "body", 5) or ""), snippet_chars),
                raw_score=cosine,
                raw_score_name="cosine",
                normalized_score=min(1.0, max(0.0, (cosine + 1.0) / 2.0)),
                provenance={
                    "table": "embeddings",
                    "source_version": int(_col(row, "source_version", 8)),
                    "parent_type": str(_col(row, "parent_type", 2)),
                    "parent_id": str(_col(row, "parent_id", 3)),
                    "dimension": int(query.size),
                },
            )
        )
    _note(
        notes,
        "vector_matrix",
        {
            "rows": len(vectors),
            "dimension": int(query.size),
            "load_ms": load_ms,
            "cosine_ms": int((time.perf_counter() - started - load_ms / 1000.0) * 1000),
            "skipped_rows": len(rows) - len(vectors),
            "non_unit_norm_rows": skewed,
        },
    )
    return out


# ── 通道 4：情景直取（recency） ─────────────────────────────


def recall_episodes(
    world: Any,
    plan: SearchPlan,
    *,
    scope_ids: Iterable[int] | None = None,
    before_ms: int | None = None,
    limit: int = DEFAULT_LIMITS["episode"],
    snippet_chars: int = DEFAULT_LIMITS["snippet_chars"],
    notes: dict[str, Any] | None = None,
) -> list[RecallCandidate]:
    """情景通道的「直取」：按时间倒序取最近 episode，raw_score_name = "recency"。

    与 fts_episodes 的分工：BM25 命中的情景块在 recall_fts 里（channel=episode），本函数**不重复**
    查 FTS，只补「最近发生过什么」这个正交信号；同一条 episode 若两边都命中，dedupe 会合并成一个
    候选并记 provenance.channels。没有「episode」类型的请求默认不启用（否则每个请求都被最近情景灌满）。
    """
    if world is None:
        _note(notes, "episode_skipped", "no_world")
        return []
    wants_episode = "episode" in set(plan.target_types)
    has_time_window = plan.filter_int("time_from_ms") is not None or plan.filter_int("time_to_ms") is not None
    if not (wants_episode or has_time_window):
        _note(notes, "episode_skipped", "not_requested")
        return []
    limit = _positive(limit, DEFAULT_LIMITS["episode"])
    scope_sql, scope_params = _in_clause("ep.group_scope_id", scope_ids)
    where = "WHERE o.scope_id = ep.group_scope_id AND o.status = 'active'" + scope_sql
    params: list[Any] = list(scope_params)
    time_to = plan.filter_int("time_to_ms")
    if before_ms is not None:
        where += " AND ep.end_ts_ms < ?"
        params.append(before_ms)
    if (time_from := plan.filter_int("time_from_ms")) is not None:
        where += " AND ep.start_ts_ms >= ?"
        params.append(time_from)
    if time_to is not None:
        where += " AND ep.end_ts_ms <= ?"
        params.append(int(time_to))
    sql = (
        "SELECT ep.object_id AS object_id, ep.group_scope_id AS scope_id, ep.start_ts_ms AS start_ts_ms, "
        "ep.topic_title AS title, ep.summary AS summary, o.status AS status "
        "FROM episodes ep JOIN objects o ON o.id = ep.object_id "
        + where + " ORDER BY ep.start_ts_ms DESC LIMIT ?"
    )
    rows = world.execute(sql, params + [limit]).fetchall()
    out: list[RecallCandidate] = []
    for row in rows:
        oid = int(_col(row, "object_id", 0))
        out.append(
            RecallCandidate(
                channel=RecallChannel.EPISODE,
                identity=object_identity("episode", oid),
                scope_id=int(_col(row, "scope_id", 1)),
                tier="B",
                object_type="episode",
                object_id=str(oid),
                title=str(_col(row, "title", 3) or ""),
                snippet=_clip(str(_col(row, "summary", 4) or ""), snippet_chars),
                raw_score=float(_col(row, "start_ts_ms", 2) or 0),
                raw_score_name="recency",
                provenance={
                    "table": "episodes",
                    "status": str(_col(row, "status", 5)),
                    "score_scale": "recency_epoch_ms",
                },
            )
        )
    return out


# ── 装配 ───────────────────────────────────────────────────


def _chapter_span(content: str, snippet: str) -> tuple[int, int] | None:
    """核对切句增加的换行与折叠空白。只返回原始章节里逐字匹配的区间。"""
    text = snippet.strip("…").strip()
    if not text:
        return None
    start = content.find(text)
    if start >= 0:
        return start, start + len(text)
    if " " not in text:
        return None
    # 长段切句会在原本相连的两句话之间加入换行，摘录又把它折为单个空格。
    # 仅在切句器允许的边界接受空隙为零。词内空格、标点、顺序一律不放宽。
    words = text.split()
    pattern = [re.escape(words[0])]
    for prev, word in zip(words, words[1:]):
        pattern.extend((r"\s*" if can_insert_break_after(prev) else r"\s+", re.escape(word)))
    match = re.search("".join(pattern), content)
    if not match or match.end() - match.start() > 2 * len(text):
        return None
    return match.span()


def _include_split_quote(content: str, span: tuple[int, int], query: str) -> tuple[int, int]:
    """原话恰好跨切片时平移窗口。只接受与命中区间重叠的唯一逐字匹配。"""
    start, end = span
    size = end - start
    if not 2 <= len(query) <= size or query in content[start:end]:
        return span
    left = content.find(query)
    right = left + len(query)
    if left < 0 or right <= start or left >= end or content.find(query, left + 1) >= 0:
        return span
    if left < start:
        return left, left + size
    return right - size, right


def _literal_window(raw: str, query: str, limit: int):
    """Locate an exact contiguous excerpt in one authoritative field, preserving whitespace."""
    pos = raw.find(query)
    if pos < 0 or not query or len(query) > limit:
        return None
    start = max(0, pos - (limit - len(query)) // 2)
    end = min(len(raw), start + limit)
    return max(0, end - limit), end, raw.find(query, pos+1) >= 0


def _object_literal(world, oid, kind, query, limit):
    # Both SQL identifiers come solely from indexer metadata. A title or a boundary
    # between summary and original text cannot constitute a verbatim body match.
    if kind not in ("entity","meme","work","chapter","record"):
        return None
    table, fields = SUBTYPE_TABLES[kind], OBJECT_TEXT_FIELDS[kind][1]
    record = world.execute(f"SELECT {', '.join(fields)} FROM {table} WHERE object_id=?",(oid,)).fetchone()
    if not record:
        return None
    for column, text in zip(fields, record):
        location = _literal_window(text or "",query,limit)
        if location:
            start, end, repeated = location
            return text[start:end], dict(snippet_source=f"{table}.{column}", span_start=start, span_end=end,
                                         literal=True, repeated_in_field=repeated)
    return None


def _collection_ids(world, group, names, positive, notes):
    """仅使用本群在用的精确名称和关系。正文提及、前缀、昵称与视图都不是归属。"""
    if not names or not group or world is None:
        return frozenset(), ()

    def roots(name):
        return world.execute(
            "SELECT DISTINCT w.object_id, w.title FROM works w JOIN objects o ON o.id=w.object_id "
            "WHERE w.scope_id=? AND o.scope_id=? AND o.status='active' AND "
            "(w.title=? OR EXISTS(SELECT 1 FROM aliases a WHERE a.target_object_id=o.id "
            "AND a.scope_id=? AND a.alias=?))", (group, group, name, group, name)
        ).fetchall()

    def members(domain):
        return {r[0] for r in world.execute(
            "SELECT e.object_id FROM entities e JOIN objects o ON o.id=e.object_id "
            "WHERE e.scope_id=? AND o.scope_id=? AND o.status='active' AND e.domain=?",
            (group, group, domain))}

    protected = {r[0] for r in roots(positive)} if positive else set()
    blocked, confirmed = set(), []
    for name in names:
        matches = roots(name)
        if len(matches) > 1 or name == positive or (matches and matches[0][0] in protected):
            notes["collection_conflicts"] = notes.get("collection_conflicts", 0) + 1
            continue
        ids = members(name)
        if matches:
            oid, title = matches[0]
            # 当别名还单独指向另一个领域时，不猜用户排除哪一个。
            if title != name and (ids or len(roots(title)) != 1):
                notes["collection_conflicts"] = notes.get("collection_conflicts", 0) + 1
                continue
            if title != name:
                ids = members(title)
            ids.add(oid)
            ids.update(r[0] for r in world.execute(
                "SELECT c.object_id FROM chapters c JOIN objects o ON o.id=c.object_id "
                "WHERE c.scope_id=? AND o.scope_id=? AND o.status='active' AND c.work_object_id=?",
                (group, group, oid)))
        if ids:
            confirmed.append(name)
            blocked.update(ids)
    notes["collection_applied"] = len(confirmed)
    notes["collection_records"] = len(blocked)
    return frozenset(blocked), confirmed


def _positive_plan(plan, confirmed):
    """不让已确认排除的名称继续主导关键词。保留有正向限制的名称与原始计划。"""
    query = plan.standalone_query
    positive = [plan.filter_str(key) for key in ("work_title", "entity_name", "member_name", "author_alias")]
    for name in sorted(confirmed, key=len, reverse=True):
        if len(name) < 2 or name not in query or any(name in value for value in positive if value):
            continue
        # 英文或数字标识必须逐词命中，不能把另一个项目名从中间拼断。
        query = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", " ", query)
    if query != plan.standalone_query and highlight_terms(query):
        return plan.model_copy(update={"standalone_query": query.strip()})
    return plan


def _chapter_works(world: Any, title: str, readable: Iterable[int]) -> set[int]:
    """Recheck a structured title against live titles and readable aliases, never chunk headers."""
    scope, params = _in_clause("o.scope_id", readable)
    alias_scope, alias_params = _in_clause("a.scope_id", readable)
    for op, term in ((" = ?", title), (" LIKE ? ESCAPE '\\'", _like_prefix(title))):
        query = (
            "SELECT w.object_id FROM works w JOIN objects o ON o.id=w.object_id "
            "WHERE o.status='active' AND w.title" + op + scope +
            " UNION SELECT o.id FROM aliases a JOIN objects o ON o.id=a.target_object_id "
            "WHERE o.object_type='work' AND o.status='active' AND a.alias" + op + scope + alias_scope
        )
        matched = {int(row[0]) for row in world.execute(query, [term, *params, term, *params, *alias_params])}
        if matched:
            return matched
    return set()


def _revision_ms(value):
    """Only timezone-aware storage timestamps can be compared with a question."""
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return int(stamp.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _verify_sources(world: Any, candidates: list[RecallCandidate], request: RecallRequest,
                    group: int | None, notes: dict[str, Any]) -> list[RecallCandidate]:
    """在送入重排器前按主键核实有限候选；索引只负责找到线索。"""
    upper = request.plan.filter_int("time_to_ms")
    lower = request.plan.filter_int("time_from_ms")

    chapter_order = request.plan.filter_int("chapter_order")
    work_title = request.plan.filter_str("work_title")
    work_ids = None
    query = request.plan.standalone_query.strip()
    quoted_chapters = set()
    chapters = {}
    terms = highlight_terms(query)[:request.limit("fts_term_max")]
    limit = request.limit("snippet_chars")
    locate = request.locate_literal is True and 8 <= len(query) <= limit and len(set(terms)) >= 4
    checked_objects = set()

    def verified(c: RecallCandidate) -> RecallCandidate | None:
        nonlocal work_ids
        prov = c.provenance
        if c.msg_uid or prov.get("parent_type") == "message":
            uid = c.msg_uid or prov["parent_id"]
            if uid == request.trigger_msg_uid or (group is not None and c.scope_id != group):
                return None
            # 机器人上句仅供近期语境纠错，不能在知识通道里为自己作证。
            row = world.execute(
                "SELECT ts_ms, sender_name, content, m.rowid, m.sender_wxid, m.quote_uid FROM messages m WHERE msg_uid = ? AND group_scope_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM accounts a WHERE a.scope_id = ? "
                "AND a.subject_wxid = m.sender_wxid AND m.sender_wxid <> '')",
                (uid, c.scope_id, getattr(request.scope_set, "account_scope_id", None))).fetchone()
            if (not row or not row[2].strip() or row[0] != prov.get("ts_ms", row[0])
                    or (request.before_ms is not None and row[0] >= request.before_ms)
                    or (upper is not None and row[0] > upper) or (lower is not None and row[0] < lower)):
                return None
            if c.channel == RecallChannel.REPLY and row[5] != prov.get("reply_anchor"):
                return None
            view = message_view(row[2])
            if not view.spoken:
                return None
            text = view.text
            if view.kind != "plain":
                # 旧全文索引可能只命中了传输包的字段、网址或被引用人的话。
                if c.channel == RecallChannel.FTS and not set(tokens(query)).intersection(tokens(text)):
                    return None
                prov = dict(prov, message_view=view.kind, span_field="appmsg.title")
            exact = _literal_window(text, query, limit) if locate else None
            if exact:
                start, end, repeated = exact
                prov = dict(prov, literal=True, repeated_in_field=repeated)
            else:
                start, end = _snippet_span(text, terms, limit)
            evidence = dict(prov, snippet_source="messages.content", ts_ms=row[0], source_chars=len(text),
                            archive_order=row[3], nickname_only=nickname_key(row[4], row[1]),
                            span_start=start, span_end=end, complete=start == 0 and end == len(text))
            return c.model_copy(update={
                "msg_uid": uid, "identity": message_identity(uid),
                "title": row[1] or "发言人未知", "snippet": text[start:end], "provenance": evidence})
        oid = prov.get("parent_id", c.object_id)
        if oid is None:
            return None
        row = world.execute(
            "SELECT o.version, o.object_type, ep.end_ts_ms, ep.group_scope_id, w.status, w.scope_id, w.id, ch.order_no, "
            "o.updated_at, ep.start_ts_ms, ep.topic_title, ep.summary "
            "FROM objects o LEFT JOIN episodes ep ON ep.object_id = o.id "
            "LEFT JOIN chapters ch ON ch.object_id = o.id LEFT JOIN objects w ON w.id = ch.work_object_id "
            "WHERE o.id = ? AND o.scope_id = ? AND o.status = 'active'", (oid, c.scope_id)
        ).fetchone()
        if not row or row[0] != prov.get("source_version", row[0]):
            return None
        # Object metadata always comes from the active world row. Revision time is not validity.
        prov = dict(prov, source_version=row[0], source_type=row[1], source_updated_ms=_revision_ms(row[8]))
        if row[1] == "episode":
            if (row[3] != c.scope_id or (group is not None and row[3] != group)
                    or (request.before_ms is not None and row[2] >= request.before_ms)
                    or (upper is not None and row[2] > upper) or (lower is not None and row[9] < lower)):
                return None
            evidence = dict(prov, start_ts_ms=row[9], end_ts_ms=row[2], snippet_source="episodes.summary")
            return c.model_copy(update={
                "title": row[10] or "", "snippet": make_snippet(row[11], terms, limit=limit),
                "object_type": "episode", "object_id": str(oid), "identity": object_identity("episode", oid),
                "provenance": evidence})
        if prov.get("parent_type") == "episode" or c.object_type == "episode":
            return None
        if row[1] == "chapter":
            if row[4] != "active" or row[5] not in request.scope_set.readable_ids():
                return None
            # Structured filters are per local need. They apply to every channel,
            # including FTS/vector chunks and headers that mention other chapters.
            if work_title and work_ids is None:
                work_ids = _chapter_works(world, work_title, request.scope_set.readable_ids())
            if ((chapter_order is not None and row[7] != chapter_order)
                    or (work_ids is not None and int(row[6]) not in work_ids)):
                notes["chapter_filter_dropped"] = notes.get("chapter_filter_dropped", 0) + 1
                return None
            prov["chapter_order"] = row[7]
            if work_title:
                prov["verified_work_filter"] = work_title
        if (locate and c.channel == RecallChannel.FTS and prov.get("parent_type") == "object"
                and str(oid) not in checked_objects):
            checked_objects.add(str(oid))
            located = _object_literal(world, oid, row[1], query, limit)
            if located:
                text, marker = located
                title = c.title
                if row[1] == "chapter":
                    work, name = world.execute(
                        "SELECT w.title, ch.title FROM chapters ch JOIN works w ON w.object_id=ch.work_object_id "
                        "WHERE ch.object_id=?", (oid,)).fetchone()
                    marker.update(work_title=work, work_object_id=row[6])
                    marker["hit_start"] = marker["span_start"] + text.find(query)
                    marker["hit_length"] = len(query)
                    title = name if work in name else f"《{work}》{name}"
                    if marker["snippet_source"] == "chapters.content":
                        quoted_chapters.add(str(oid))
                return c.model_copy(update={"title":title, "snippet":text,"object_type": str(row[1]), "object_id": str(oid), "provenance":dict(prov, **marker)})
        if row[1] == "chapter":
            # 索引可能由摘要和正文混合生成，只有能在权威章节里直接定位的片段才标为原文。
            # 多条切片可来自同一长章，本次请求只取一次原文。候选仍逐条核验可见性和版本。
            ref = (str(oid), row[0])
            if ref not in chapters:
                chapters[ref] = world.execute(
                    "SELECT ch.content, ch.title, w.title FROM chapters ch "
                    "JOIN works w ON w.object_id=ch.work_object_id WHERE ch.object_id=?", (oid,)).fetchone()
            chapter = chapters[ref]
            span = _chapter_span(chapter[0], c.snippet) if chapter else None
            if span:
                content, name, work = chapter
                # 同一章相邻切片可能各含半句，只在第一次命中时补齐，避免重复注入。
                if c.chunk_id is not None and str(oid) not in quoted_chapters:
                    span = _include_split_quote(content, span, query)
                    if query in content[span[0]:span[1]]:
                        quoted_chapters.add(str(oid))
                start, end = span
                title = name if work in name else f"《{work}》{name}"
                evidence = dict(prov, snippet_source="chapters.content", span_start=start,
                                span_end=end, work_title=work, work_object_id=row[6], source_version=row[0])
                return c.model_copy(update={
                    "title": title, "snippet": content[start:end], "object_type": "chapter", "object_id": str(oid),
                    "provenance": evidence})
        return c.model_copy(update={"object_type": str(row[1]), "object_id": str(oid), "provenance": prov})

    try:
        kept = [item for c in candidates if (item := verified(c)) is not None]
        if locate:
            hits = [c for c in kept if c.provenance.get("literal")]
            sources = {("message",c.msg_uid) if c.msg_uid else ("object", str(c.provenance["parent_id"]))
                       for c in hits}
            notes["literal_sources"] = len(sources)
            if len(sources) == 1:
                kept = [c.model_copy(update={"provenance":dict(c.provenance, lexical_support=True)})
                        if c.provenance.get("literal") else c for c in kept]
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        notes["source_check_error"] = type(exc).__name__
        kept = []
    notes["source_rejected"] = len(candidates) - len(kept)
    return kept


def _direct_replies(world, request, group, visible, notes):
    """只沿已核实的本群原话反查一层。未找到明确引用关系时绝不拿相邻发言顶替。"""
    if (not request.reply_subject or not group or not request.before_ms or request.locate_literal
            or request.catalogue_ids is not None):
        return visible
    # 没有专门的反向引用索引。每条原话只查之后一小段群时间索引，不能扫全库。
    words = {w for w in tokens(request.reply_subject) if len(w) > 1}
    if not words:
        return visible
    parents = {}
    for c in visible:
        if (c.msg_uid and c.scope_id == group and c.provenance.get("snippet_source") == "messages.content"):
            score = len(words.intersection(tokens(c.snippet)))
            if score >= min(2, len(words)):
                parents[c.msg_uid] = (score, c.provenance["ts_ms"])
    if not parents:
        return visible

    extra, links = [], {}
    try:
        for uid in sorted(parents, key=lambda k: -parents[k][0])[:2]:
            stamp = parents[uid][1]
            upper = request.plan.filter_int("time_to_ms")
            ceiling = min(upper, request.before_ms - 1) if upper is not None else request.before_ms - 1
            rows = world.execute(
                "SELECT msg_uid,ts_ms FROM ("
                " SELECT m.rowid AS seq,msg_uid,quote_uid,ts_ms,sender_wxid FROM messages m"
                " WHERE group_scope_id=? AND ts_ms>? AND ts_ms<=? ORDER BY ts_ms,m.rowid LIMIT 512"
                ") AS r WHERE quote_uid=? AND msg_uid<>? AND NOT EXISTS ("
                " SELECT 1 FROM accounts a WHERE a.scope_id=? AND a.subject_wxid=r.sender_wxid AND r.sender_wxid<>'')"
                " ORDER BY ts_ms,seq",
                (group, stamp, ceiling, uid, request.trigger_msg_uid,
                 getattr(request.scope_set, "account_scope_id", None))).fetchall()
            if len(rows) > 2:
                notes["reply_overflow"] = notes.get("reply_overflow", 0) + len(rows) - 2
                rows = [rows[0], rows[-1]]
            for child, when in rows:
                extra.append(RecallCandidate(
                    channel=RecallChannel.REPLY, identity=message_identity(child), msg_uid=child,
                    scope_id=group, tier="B", provenance={"ts_ms": when, "reply_anchor": uid}))
        if not extra:
            return visible
        permitted, _, _ = apply_scope_policy(extra, request.scope_set)
        checked = {}
        verified = _verify_sources(world, permitted, request, group, checked)
        if checked.get("source_check_error"):
            notes["reply_check_error"] = checked["source_check_error"]
            return visible
        links = {c.msg_uid: c for c in verified}
    except sqlite3.Error as exc:
        notes["reply_check_error"] = type(exc).__name__
        return visible
    notes["direct_replies"] = len(links)
    result = []
    for c in visible:
        linked = links.pop(c.msg_uid, None)
        if linked:
            # 原本就能检索到的回复保留原通道和分数，只补关系，避免重复。
            c = c.model_copy(update={"provenance": dict(
                c.provenance, reply_anchor=linked.provenance["reply_anchor"])})
        result.append(c)
    return result + list(links.values())


def link_visible_sources(world, scope, recent, candidates, *, before_ms, notes=None):
    """Only intersect already visible messages and checked revisions. Never fetch new source text."""
    if not scope or not before_ms or not recent or not candidates:
        return candidates
    uids = sorted({m["msg_uid"] for m in recent if m.get("msg_uid")})
    refs = {}
    for c in candidates:
        if not isinstance(c, RecallCandidate) or c.msg_uid:
            continue
        p = c.provenance
        oid = c.object_id or p.get("parent_id")
        if (p.get("source_type") and type(p.get("source_version")) is int
                and str(oid).isdecimal() and len(str(oid)) <= 18 and c.scope_id in scope.readable_ids()):
            refs[c.identity] = (int(oid), c.scope_id, p["source_version"])
    if not refs or not uids:
        return candidates
    links = {}
    try:
        for oid, sid, version, uid in world.execute(
            "SELECT os.object_id,o.scope_id,o.version,os.msg_uid FROM object_sources os "
            "JOIN objects o ON o.id=os.object_id JOIN messages m ON m.msg_uid=os.msg_uid "
            "WHERE os.object_id IN (SELECT value FROM json_each(?)) AND o.status='active' "
            "AND os.msg_uid IN (SELECT value FROM json_each(?)) AND m.group_scope_id=? AND m.ts_ms<?",
            (json.dumps(sorted({r[0] for r in refs.values()})), json.dumps(uids), scope.group_scope_id, before_ms),
        ):
            links.setdefault((oid, sid, version), set()).add(uid)
    except sqlite3.Error as exc:
        # A source annotation failure cannot change selection, permissions or the recent window.
        if notes is not None:
            notes["source_link_error"] = type(exc).__name__
        return candidates
    result = []
    for c in candidates:
        same = links.get(refs.get(c.identity)) if isinstance(c, RecallCandidate) else None
        if same:
            c = c.model_copy(update={"provenance": dict(c.provenance, recent_sources=sorted(same))})
        result.append(c)
    return result


def run_recall(
    request: RecallRequest,
    *,
    world: Any,
    index: Any,
    embedder: Any = None,
    reranker: Any = None,
) -> RecallResult:
    """跑一轮 L2 召回：本体 → FTS → 向量 → 情景 → ScopePolicy → (重排) → dedupe → rank。

    两个刻意的次序决定：
    1) ScopePolicy 放在 reranker **之前**（§12.4：重排器只处理已过策略的 Tier B），重排后再复核一次，
       防止重排器把越权候选塞回来；lead 给的流程写作「rerank → 过滤」，本实现按基线收紧，
       理由与差异都记在本 docstring 与交付报告里。
    2) 省略概率归一化：每个通道自带 raw_score_name，归一化分只在各自量纲内算，跨通道比较仅用于粗排。

    失败语义：任何单通道异常都被捕获进 notes["channel_error"] 并继续其它通道 —— 检索失败不等于不能回答。
    """
    started = time.perf_counter()
    plan = request.plan
    notes: dict[str, Any] = {}
    timings: dict[str, int] = {k: 0 for k in ("ontology", "fts", "vector", "episode",
                                              "embed_query", "scope_filter", "rerank", "dedupe_rank")}
    limits = {name: request.limit(name) for name in DEFAULT_LIMITS}
    snippet_chars = limits["snippet_chars"]

    scope_ids, scope_note = _readable_ids(request.scope_set)
    if scope_note:
        _note(notes, "scope_policy", scope_note)
    # 通道级 SQL 预过滤（默认开）：少读不可读的行，也让 limit 名额不被别的群占掉；
    # 但**判定权始终在 ScopePolicy**，预过滤只是省 IO，不是第二套权限逻辑。
    prefilter = bool(request.limits.get("prefilter_channels", 1))
    channel_scope = scope_ids if prefilter else None
    _note(notes, "scope_prefilter_mode", "channels_sql" if prefilter else "policy_only")
    group = getattr(request.scope_set, "group_scope_id", request.group_scope_id)
    if not scope_ids or (request.group_scope_id is not None and
                         (request.group_scope_id != group or group not in scope_ids)):
        notes["scope_rejected"] = 0
        notes["group_scope_not_readable"] = request.group_scope_id
        return RecallResult(notes=notes, timings=timings)
    if request.before_ms is not None and (not group or request.before_ms <= 0):
        notes["invalid_history_boundary"] = True
        return RecallResult(notes=notes, timings=timings)
    if request.messages_only and (request.catalogue_ids is not None or not request.before_ms
                                  or not group or not request.trigger_msg_uid):
        return RecallResult(notes={"fatal": "invalid_message_history"}, timings=timings)
    if plan.unknown_filters:
        _note(notes, "unknown_filters", list(plan.unknown_filters))

    # 情景摘要也以普通 object 切片存储。提前排除越界 ID，避免占满 FTS 和向量名额。
    bounds = [plan.filter_int("time_to_ms")]
    if request.before_ms is not None:
        bounds.append(request.before_ms - 1)
    excluded = frozenset()
    if not request.messages_only and request.exclude_collections:
        try:
            excluded, confirmed = _collection_ids(world, group, request.exclude_collections,
                                                  plan.filter_str("work_title"), notes)
            if confirmed and not request.locate_literal and request.catalogue_ids is None:
                plan = _positive_plan(plan, confirmed)
                if plan is not request.plan:
                    notes["collection_terms_removed"] = True
                    request = replace(request, plan=plan)
        except sqlite3.Error as exc:
            # 归属核实不可用时，不因猜测改变任何对象的可见性。
            notes["collection_check_error"] = type(exc).__name__
            notes["collection_applied"] = 0
    # 通道早期使用 blocked_episodes 参数。保留兼容名称，将本项排除的对象与过晚的情景一起预过滤。
    blocked = [str(oid) for oid in sorted(excluded)]
    bounded = not request.messages_only and any(bound is not None for bound in bounds)
    if bounded:
        upper = min(bound for bound in bounds if bound is not None)
        ep_sql, ep_args = _in_clause("group_scope_id", scope_ids)
        try:
            blocked.extend(str(row[0]) for row in world.execute(
                "SELECT object_id FROM episodes WHERE end_ts_ms > ?" + ep_sql, [upper, *ep_args]))
        except sqlite3.Error as exc:
            notes["source_check_error"] = type(exc).__name__
            return RecallResult(notes=notes, timings=timings)

    blocked_objects = json.dumps(blocked) if bounded or blocked else None
    channel_batches: list[RecallCandidate] = []

    def timed(name: str, fn: Any, *args: Any, **kwargs: Any) -> list[RecallCandidate]:
        """计时 + 隔离异常：单通道炸掉只记账，不影响整轮。"""
        mark = time.perf_counter()
        try:
            return list(fn(*args, **kwargs) or [])
        except Exception as exc:  # noqa: BLE001 - 通道内任何异常都必须降级为记账
            notes.setdefault("channel_error", []).append(
                {"channel": name, "error": type(exc).__name__ + ": " + str(exc)}
            )
            return []
        finally:
            timings[name] = timings.get(name, 0) + int((time.perf_counter() - mark) * 1000)

    catalogue = request.catalogue_ids
    if request.messages_only:
        notes["messages_only"] = True
        embedder = reranker = None
        channel_scope = (group,)
    elif catalogue is not None:
        if not isinstance(catalogue, tuple) or any(type(oid) is not int or oid <= 0 for oid in catalogue):
            return RecallResult(notes={"fatal": "invalid_catalogue"}, timings=timings)
        _note(notes, "catalogue_only", True)
        # The same BM25 channel and authority checks as a normal turn, without
        # reading any message, dynamic profile, episode transcript or asking a model.
        embedder = reranker = None
    else:
        channel_batches.extend(
            timed(
                "ontology",
                recall_ontology,
                world,
                plan,
                scope_ids=scope_ids,
                limit=limits["ontology"], excluded_ids=excluded,
                snippet_chars=snippet_chars,
                notes=notes,
            )
        )
    channel_batches.extend(
        timed("fts", recall_fts, index, plan, scope_ids=channel_scope, limit=limits["fts"],
              before_ms=request.before_ms, trigger_msg_uid=request.trigger_msg_uid,
              group_scope_id=group if prefilter or request.before_ms is not None else None,
              blocked_episodes=blocked_objects, catalogue_ids=catalogue, messages_only=request.messages_only,
              snippet_chars=snippet_chars, term_max=limits["fts_term_max"], notes=notes)
    )

    query_vector = None
    if embedder is None:
        _note(notes, "embedder_skipped", "no_embedder")
    elif index is None:
        _note(notes, "embedder_skipped", "no_index")
    else:
        mark = time.perf_counter()
        try:
            cached_key = _cache_key_hint(embedder, plan.standalone_query or "")
            query_vector = embed_query_cached(
                embedder, plan.standalone_query or "", capacity=limits["embed_cache_capacity"]
            )
            _note(notes, "embed_cache", "hit" if cached_key else "miss")
        except Exception as exc:  # noqa: BLE001 - 模型缺失不该让整轮崩掉
            notes.setdefault("channel_error", []).append(
                {"channel": "embed_query", "error": type(exc).__name__ + ": " + str(exc)}
            )
        finally:
            timings["embed_query"] = int((time.perf_counter() - mark) * 1000)
    channel_batches.extend(
        timed(
            "vector",
            recall_vector,
            index,
            plan,
            query_vector,
            scope_ids=channel_scope,
            objects_only=bool(bounded or request.trigger_msg_uid),
            blocked_episodes=blocked_objects,
            limit=limits["vector"],
            snippet_chars=snippet_chars,
            notes=notes,
        )
    )
    if catalogue is None and not request.messages_only:
        channel_batches.extend(
            timed(
                "episode",
                recall_episodes,
                world,
                plan,
                scope_ids=[group] if group is not None else channel_scope, before_ms=request.before_ms,
                limit=limits["episode"],
                snippet_chars=snippet_chars,
                notes=notes,
            )
        )

    if request.messages_only:
        channel_batches = [c for c in channel_batches if c.msg_uid and c.scope_id == group]
    channel_counts: Counter[str] = Counter(c.channel.value for c in channel_batches)

    # ── ScopePolicy：没过策略的候选不得进入排序（§10.3 末段）──
    mark = time.perf_counter()
    visible, rejected, codes = apply_scope_policy(channel_batches, request.scope_set)
    if excluded:
        excluded_keys = {str(oid) for oid in excluded}
        visible = [c for c in visible if c.msg_uid or c.provenance.get("parent_type") == "message"
                   or str(c.provenance.get("parent_id", c.object_id)) not in excluded_keys]
    visible = _verify_sources(world, visible, request, group, notes)
    prior = len(visible)
    visible = _direct_replies(world, request, group, visible, notes)
    if request.messages_only:
        visible = [c for c in visible if c.scope_id == group and c.msg_uid != request.trigger_msg_uid
                   and c.provenance.get("snippet_source") == "messages.content"
                   and type(c.provenance.get("ts_ms")) is int and c.provenance["ts_ms"] < request.before_ms]
    channel_counts[RecallChannel.REPLY.value] = len(visible) - prior
    timings["scope_filter"] = int((time.perf_counter() - mark) * 1000)
    _note(notes, "scope_rejected", rejected)  # 恒有该键：0 也要能被 Trace 看见
    if codes:
        _note(notes, "scope_reject_codes", codes)
    if scope_ids is not None:
        _note(notes, "scope_prefilter", {
            "scope_ids": list(scope_ids),
            "applied_by": "channels_sql" if prefilter else "policy_only",
        })

    # ── 可选重排：只做 Tier B，Tier A 永远原样保留（§12.4）──
    mark = time.perf_counter()
    if reranker is not None:
        try:
            visible = _apply_reranker(reranker, plan, visible, notes)
        except Exception as exc:  # noqa: BLE001 - 重排失败退化为融合排序
            notes.setdefault("channel_error", []).append(
                {"channel": "rerank", "error": type(exc).__name__ + ": " + str(exc)}
            )
    timings["rerank"] = int((time.perf_counter() - mark) * 1000)

    # 重排后再复核一次作用域：防重排器塞回越权候选
    visible, rejected2, codes2 = apply_scope_policy(visible, request.scope_set)
    if rejected2:
        _note(notes, "scope_rejected_after_rerank", rejected2)
        merged = dict(codes)
        for code, count in codes2.items():
            merged[code] = merged.get(code, 0) + count
        _note(notes, "scope_reject_codes", merged)

    mark = time.perf_counter()
    deduped = dedupe(visible)
    ranked = rank(deduped)
    final = _trim(ranked, limits["total"], notes)
    timings["dedupe_rank"] = int((time.perf_counter() - mark) * 1000)

    if request.need_web or plan.need_web:
        _note(notes, "web_evidence", "not_implemented_in_this_wave")
    timings["total"] = int((time.perf_counter() - started) * 1000)

    counts = {channel.value: int(channel_counts.get(channel.value, 0)) for channel in RecallChannel}
    return RecallResult(candidates=final, timings=timings, channel_counts=counts, notes=notes)


# ── 内部装配件 ─────────────────────────────────────────────


def _positive(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _note(store: dict[str, Any] | None, key: str, value: Any) -> Any:
    """写一条备注（notes 为 None 时静默跳过；通道函数因此可以独立调用与单测）。"""
    if store is not None:
        store[key] = value
    return value


def _readable_ids(scope_set: Any) -> tuple[list[int] | None, str | None]:
    """从 scope_set 取可读 id 列表；拿不到就返回 (None, 原因)，调用方 fail-closed。"""
    if scope_set is None:
        return None, "no_scope_set_deny_all"
    getter = getattr(scope_set, "readable_ids", None)
    if not callable(getter):
        return None, "scope_set_has_no_readable_ids_deny_all"
    try:
        ids = sorted({int(v) for v in getter()})
    except (TypeError, ValueError):
        return None, "scope_set_ids_not_ints_deny_all"
    return ids or None, None if ids else "empty_readable_scope_deny_all"


def _scope_verdict(scope_set: Any, scope_id: int, status: str) -> Decision:
    """过 ScopePolicy（纯函数）。判定本身出异常也只能是拒绝，不能是放行。"""
    try:
        return check_readable(scope_set, int(scope_id), status)
    except Exception as exc:  # noqa: BLE001
        return Decision(False, "scope_check_failed", type(exc).__name__)


def apply_scope_policy(
    candidates: Sequence[RecallCandidate],
    scope_set: Any,
) -> tuple[list[RecallCandidate], int, dict[str, int]]:
    """把候选过一遍 ScopePolicy（公开入口：run_recall 与巡检/测试共用同一套判定）。"""
    """按 §3.5 逐条判定；archived 与越权都记进拒绝计数与 code 分布。"""
    kept: list[RecallCandidate] = []
    codes: dict[str, int] = {}
    rejected = 0
    if scope_set is None:
        # fail-closed：没有作用域集合就没有「可读」的概念，全部拒绝并带稳定 code（不是放行）
        total = len(candidates)
        return [], total, {"no_scope_set_deny_all": total} if total else {}
    for cand in candidates:
        status = str(cand.provenance.get("status", "active") or "active")
        decision = _scope_verdict(scope_set, cand.scope_id, status)
        if decision.allowed:
            kept.append(cand)
            continue
        rejected += 1
        codes[decision.code] = codes.get(decision.code, 0) + 1
    return kept, rejected, codes


def _apply_reranker(
    reranker: Any,
    plan: SearchPlan,
    candidates: Sequence[RecallCandidate],
    notes: dict[str, Any],
) -> list[RecallCandidate]:
    """重排协议（本波只留接口位，不实现具体模型）：

    ``reranker.rerank(query=..., candidates=[RecallCandidate...]) -> list``
    返回项可以是 RecallCandidate，也可以是 (RecallCandidate, 分数) —— 后者按 raw_score_name="rr" 记录。
    只对 Tier B 生效；返回里出现新 identity（重排器编造）一律丢弃并记账。
    本波次不做阈值淘汰：重排只改顺序，不静默删候选。
    """
    tier_a = [c for c in candidates if c.tier == "A"]
    tier_b = [c for c in candidates if c.tier != "A"]
    if not tier_b:
        return list(candidates)
    try:
        result = reranker.rerank(query=plan.standalone_query, candidates=list(tier_b))
    except TypeError:
        result = reranker.rerank(plan.standalone_query, list(tier_b))
    if not isinstance(result, (list, tuple)):
        raise TypeError("reranker.rerank 必须返回序列，收到 " + type(result).__name__)

    known = {c.identity: c for c in tier_b}
    reordered: list[RecallCandidate] = []
    seen: set[str] = set()
    dropped = 0
    for item in result:
        score = None
        cand = item
        if isinstance(item, (tuple, list)) and len(item) == 2:
            cand, score = item[0], item[1]
        if not isinstance(cand, RecallCandidate):
            dropped += 1
            continue
        if cand.identity not in known or cand.identity in seen:
            dropped += 1
            continue
        cand = known[cand.identity]  # 重排器只能调整顺序和分数，不能替换已核实的内容。
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            update: dict[str, Any] = {"raw_score": float(score), "raw_score_name": "rr"}
            if 0.0 <= float(score) <= 1.0:
                update["normalized_score"] = float(score)
            cand = cand.model_copy(update=update)
        reordered.append(cand)
        seen.add(cand.identity)
    if dropped:
        _note(notes, "rerank_rejected_items", dropped)
    leftovers = [c for c in tier_b if c.identity not in seen]
    if leftovers:
        _note(notes, "rerank_leftovers_kept", len(leftovers))
    return tier_a + reordered + leftovers


def _trim(candidates: Sequence[RecallCandidate], total: int, notes: dict[str, Any]) -> list[RecallCandidate]:
    """按总数截断时**先保 Tier A**：确定性命中不能被条数上限淘汰（§10.4）。"""
    total = _positive(total, DEFAULT_LIMITS["total"])
    if len(candidates) <= total:
        return list(candidates)
    tier_a = [c for c in candidates if c.tier == "A"]
    tier_b = [c for c in candidates if c.tier != "A"]
    room = max(0, total - len(tier_a))
    kept = tier_a + tier_b[:room]
    _note(notes, "trimmed_by_total", len(candidates) - len(kept))
    return kept


def _index_meta_soft(index: Any) -> dict[str, str]:
    """读 index_meta；表不存在（空库/半初始化）时返回空 dict，不抛。"""
    try:
        return dict(read_index_meta(index))
    except Exception:  # noqa: BLE001 - meta 读不到只影响模型过滤，不该炸掉向量通道
        return {}


def _embedding_total(index: Any) -> int:
    try:
        row = index.execute("SELECT COUNT(*) FROM embeddings").fetchone()
    except Exception:  # noqa: BLE001
        return 0
    return int(_col(row, "COUNT(*)", 0) or 0)


def _cache_key_hint(embedder: Any, query: str) -> bool:
    """在真正计算前探一次缓存，用于把 embed_cache hit/miss 记进 notes（不参与计算）。"""
    model_id, revision, dimension = _embedder_identity(embedder)
    key = (model_id, revision, dimension, TOKENIZER_VERSION, str(query))
    return _EMBED_CACHE.get(key) is not None


__all__ = [
    "DEFAULT_LIMITS",
    "EXACT_ALIAS_SCORE",
    "EXACT_FULL_SCORE",
    "EXACT_PREFIX_SCORE",
    "QueryEmbeddingCache",
    "RecallRequest",
    "RecallResult",
    "apply_scope_policy",
    "approx_text_from_tokenized",
    "clear_embed_cache",
    "embed_query_cached",
    "make_snippet",
    "recall_episodes",
    "recall_fts",
    "recall_ontology",
    "recall_vector",
    "run_recall",
]
