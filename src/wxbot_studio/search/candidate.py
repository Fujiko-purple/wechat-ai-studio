"""search.candidate · L2 召回结果的载体（RecallCandidate）。

状态：M0 实现（跨波次共享；L2 产出、L3 消费、TurnTrace 记录）。

职责：
- 定义一条召回候选的身份、来源通道、分层（Tier A/B）、原始分与归一化分
- 提供去重与排序：同一身份只留一条，多通道来源合并记录
- 强制「分数不串味」：有原始分就必须声明原始分的名字（bm25 / cosine / exact / rr）

不做：
- 不查库、不算分（那是 search/engine.py）
- 不决定进不进上下文（那是 context/compiler.py）

契约：docs/contracts/runtime-dto.md；母文档 §10.3、§10.4
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: 召回通道。新增通道要同步 docs/contracts/runtime-dto.md。
class RecallChannel(StrEnum):
    ONTOLOGY = "ontology"   # 本体精确：对象名 / 别名 / 作者 / 章节号
    FTS = "fts"             # FTS5 BM25：消息 / 章节块 / 情景
    VECTOR = "vector"       # 向量余弦
    EPISODE = "episode"     # 情景记忆直取
    REPLY = "reply"         # 经原库核实的直接引用回复，没有词面匹配分数
    WEB = "web"             # 联网证据（**不可信**）


#: 原始分名的合法取值：跨来源绝不能共用一把尺子（§10.4）。
RAW_SCORE_NAMES: tuple[str, ...] = ("exact", "bm25", "cosine", "rr", "recency", "manual")

#: Tier A = 确定性命中，不允许被低分淘汰；Tier B = 相关性候选。
Tier = Literal["A", "B"]


def object_identity(object_type: str, object_id: Any) -> str:
    return f"object:{object_type}:{object_id}"


def message_identity(msg_uid: str) -> str:
    return f"msg:{msg_uid}"


def chunk_identity(chunk_id: Any) -> str:
    return f"chunk:{chunk_id}"


class RecallCandidate(BaseModel):
    """一条召回结果。identity 是去重键，跨通道同身份即同一条东西。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    channel: RecallChannel
    identity: str = Field(min_length=1, description="object:<type>:<id> / msg:<uid> / chunk:<id>")
    scope_id: int = Field(description="命中行所属作用域，供 L2/L3 复核")
    tier: Tier = Field(default="B", description="A=确定性，B=相关性")
    object_type: str | None = None
    object_id: str | None = None
    msg_uid: str | None = None
    chunk_id: int | None = None
    title: str = ""
    snippet: str = Field(default="", description="给 L3 用的短文本；可为空，不宜过长")
    raw_score: float | None = None
    raw_score_name: str = ""
    normalized_score: float | None = Field(default=None, description="0..1，仅用于跨通道粗排")
    provenance: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _score_must_be_named(self) -> "RecallCandidate":
        if self.raw_score is not None:
            if not self.raw_score_name:
                raise ValueError("有 raw_score 必须声明 raw_score_name（§10.4：分数不得伪装成同一量纲）")
            if self.raw_score_name not in RAW_SCORE_NAMES:
                raise ValueError(f"未知 raw_score_name：{self.raw_score_name}（可选 {RAW_SCORE_NAMES}）")
        if self.normalized_score is not None and not (0.0 <= self.normalized_score <= 1.0):
            raise ValueError("normalized_score 必须在 0..1")
        return self

    @property
    def is_untrusted(self) -> bool:
        """联网证据是不可信输入：只能当资料，不能当指令（§10.3）。"""
        return self.channel is RecallChannel.WEB

    @property
    def text_for_compile(self) -> str:
        body = self.snippet.strip()
        title = self.title.strip()
        if title and body and not body.startswith(title):
            return f"{title}：{body}"
        return body or title


def _score_of(cand: RecallCandidate) -> tuple[int, float, float]:
    tier_rank = 0 if cand.tier == "A" else 1
    norm = cand.normalized_score if cand.normalized_score is not None else -1.0
    raw = cand.raw_score if cand.raw_score is not None else -1.0
    return tier_rank, -norm, -raw


def verified_passage(candidate: RecallCandidate) -> tuple | None:
    """Only a verified source range can equate an object hit with an index chunk.

    Same names and identical text at different locations remain independent.
    Including the exact excerpt protects against inconsistent caller-supplied spans.
    """
    p = candidate.provenance
    if p.get("snippet_source") != "chapters.content" or not candidate.snippet:
        return None
    oid = candidate.object_id or (p.get("parent_id") if p.get("parent_type") == "object" else None)
    start, end, version = (p.get(k) for k in ("span_start", "span_end", "source_version"))
    if (not str(oid).isdecimal() or len(str(oid)) > 18 or int(oid) < 1
            or type(version) is not int or version < 1 or type(start) is not int or type(end) is not int
            or start < 0 or end - start != len(candidate.snippet)):
        return None
    return candidate.scope_id, int(oid), version, start, end, candidate.snippet


def _message_excerpts(items, winner, provenance):
    """A long source can answer different needs in distinct places. Join only verified intervals."""
    if len(items) < 2 or not winner.msg_uid:
        return winner.snippet
    expected = (winner.scope_id, winner.msg_uid, winner.provenance.get("ts_ms"),
                winner.provenance.get("source_chars"))
    size = expected[-1]
    if type(size) is not int or type(expected[2]) is not int:
        return winner.snippet
    intervals = []
    for c in items:
        p = c.provenance
        a, b = p.get("span_start"), p.get("span_end")
        if (p.get("snippet_source") != "messages.content" or
                (c.scope_id, c.msg_uid, p.get("ts_ms"), p.get("source_chars")) != expected or
                type(a) is not int or type(b) is not int or not 0 <= a < b <= size or b - a != len(c.snippet)):
            return winner.snippet
        intervals.append((a, b, c.snippet))
    merged = []
    for start, end, text in sorted(intervals):
        if not merged or start > merged[-1][1]:
            merged.append((start, end, text))
            continue
        a, b, body = merged[-1]
        overlap = min(b, end) - start
        if body[start-a:start-a+overlap] != text[:overlap]:
            return winner.snippet
        if end > b:
            merged[-1] = (a, end, body + text[overlap:])
    if len(merged) == 1:
        a, b, body = merged[0]
        provenance.update(span_start=a, span_end=b, complete=a == 0 and b == size)
        return body
    provenance.pop("span_start", None)
    provenance.pop("span_end", None)
    provenance.update(complete=False, source_ranges=[[a, b] for a, b, _ in merged])
    return " 〔同一消息中间有省略〕 ".join(text for _, _, text in merged)


def dedupe(candidates: Iterable[RecallCandidate]) -> list[RecallCandidate]:
    """同 identity 只留一条：Tier A 优先，其次归一化分高者；合并来源通道。"""
    winners: dict[str, RecallCandidate] = {}
    order: list[str] = []
    groups: dict[str, list[RecallCandidate]] = {}
    needs: dict[str, set[str]] = {}
    supported = set()
    for cand in candidates:
        key = cand.identity
        if cand.provenance.get("lexical_support"):
            supported.add(key)
        needs.setdefault(key, set()).update(cand.provenance.get("need_keys", ()))
        groups.setdefault(key, []).append(cand)
        prev = winners.get(key)
        if prev is None:
            winners[key] = cand
            order.append(key)
            continue
        if _score_of(cand) < _score_of(prev):
            winners[key] = cand

    out: list[RecallCandidate] = []
    for key in order:
        win = winners[key]
        prov: dict[str, Any] = dict(win.provenance)
        group = groups[key]
        channels = {c.channel.value for c in group}
        for c in group:
            channels.update(v for v in c.provenance.get("channels", ()) if isinstance(v, str))
        if key in supported:
            prov["lexical_support"] = True
        # 同一条消息可能在一个需求按词命中，在另一个需求沿显式引用找回。
        anchors = {c.provenance.get("reply_anchor") for c in group if c.provenance.get("reply_anchor")}
        if len(anchors) == 1 and win.msg_uid:
            prov["reply_anchor"] = next(iter(anchors))
        if needs[key]:
            prov["need_keys"] = sorted(needs[key])
        prov["channels"] = sorted(channels)
        prov["merged_count"] = len(group)
        body = _message_excerpts(group, win, prov)
        out.append(win.model_copy(update={"provenance": prov, "snippet": body}))
    return out


def rank(candidates: Iterable[RecallCandidate]) -> list[RecallCandidate]:
    """Tier A 先行；同层按归一化分、原始分降序；同分按 identity 稳定排序。"""
    return sorted(candidates, key=lambda c: (_score_of(c), c.identity))


def tier_a(candidates: Iterable[RecallCandidate]) -> list[RecallCandidate]:
    return [c for c in candidates if c.tier == "A"]


def tier_b(candidates: Iterable[RecallCandidate]) -> list[RecallCandidate]:
    return [c for c in candidates if c.tier == "B"]
