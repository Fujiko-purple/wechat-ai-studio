"""隔离试查。视图只提供查找方向，最终材料必须重新通过常规召回和编译。"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from ..context.compiler import CompileInput, compile_context
from ..context.packet import ContextPacket
from ..context.grounding import CHAPTER_RE, parse_chapter_order
from ..search.candidate import RecallCandidate, dedupe
from ..search.engine import RecallRequest, RecallResult, link_visible_sources, run_recall
from ..search.plan import SearchPlan
from ..search.selection import select_for_need
from ..search.chapter_links import extend_chapters
from ..search.tokenizer import tokens
from . import views


@dataclass(frozen=True)
class Topic:
    key: str
    version: int
    config: dict
    terms: list[str]
    rows: dict[int, dict]
    needs: set[str]

    def summary(self):
        return dict(
            key=self.key,
            version=self.version,
            name=self.config["name"],
            terms=self.terms,
            total=len(self.rows),
        )


def _words(text):
    return {word for word in tokens(text) if len(word) > 1}


def _match(config, text, words):
    rule = config["match"]
    positive = views.topic_terms(rule)
    # 全库、纯显示布局和仅按存储类型筛选的视图没有可验证的主题范围。
    if not (positive or rule["include"]):
        return 0, []
    if any(views._key(t) in text for t in rule["none"]):
        return 0, []
    labels = [config["name"], *positive]
    exact = [s for s in labels if len(s) > 1 and views._key(s) in text]
    common = words & _words(" ".join(labels + [config["description"]]))
    if not exact and len(common) < 2:
        return 0, []
    return len(common) + 3 * len(exact), exact[:4] or sorted(common)[:4]


def shortlist(world, scope, definitions, queries, *, clues=None):
    """只对少量匹配范围求成员。单次请求不因视图数量反复扫描知识正文。"""
    probes = [(key, views._key(q), _words(q)) for key, q in queries]
    # 多个命中片段可以指向同一主题。单条偶然命中不触发扩展，线索不得替代语境。
    fragments = {
        k: list(dict.fromkeys(views._key(s) for s in items))[:6]
        for k, items in (clues or {}).items()
    }
    ranked = []
    for entry in definitions:
        if entry.get("archived"):
            continue
        config = views.normalize(entry["definition"])
        scores = {k: _match(config, text, words) for k, text, words in probes}
        rules = config["match"]
        for key, text, _ in probes:
            if scores[key][0] or any(views._key(t) in text for t in rules["none"]):
                continue
            matching = [
                [
                    t
                    for t in views.topic_terms(rules)
                    if len(t) >= 2 and views._key(t) in s
                ]
                for s in fragments.get(key, ())
                if not any(views._key(t) in s for t in rules["none"])
            ]
            if sum(map(bool, matching)) >= 2:
                scores[key] = (
                    1,
                    list(dict.fromkeys(t for row in matching for t in row))[:4],
                )
        keys = {k for k, (score, _) in scores.items() if score}
        if keys:
            score, terms = max(scores.values(), key=lambda pair: pair[0])
            ranked.append((score, entry, config, terms, keys))
    top = sorted(ranked, key=lambda row: (-row[0], row[2]["name"], row[1]["key"]))[:3]
    if not top:
        return []
    matches = views.trial_members(world, scope, [config for _, _, config, _, _ in top])
    result = []
    for (_, entry, config, terms, keys), rows in zip(top, matches):
        # 事件与群成员近况需要额外的历史时间核验，只保留原本的检索通道。
        eligible = {r["id"]: r for r in rows if r["kind"] not in ("episode", "member")}
        if eligible:
            result.append(
                Topic(entry["key"], entry["version"], config, terms, eligible, keys)
            )
    return result


def _object(candidate):
    p = candidate.provenance
    value = candidate.object_id or (
        p.get("parent_id") if p.get("parent_type") == "object" else None
    )
    return int(value) if str(value).isdecimal() else None


def _supplement(world, index, request, members, seen, need):
    """视图中明确提到的别名可指向索引未包含该词的条目。仅补查能独立消歧的名称。"""
    plan = request.plan
    if plan.filters or (
        need and set(need.sources).isdisjoint({"entity", "meme", "work", "chapter", "record"})
    ):
        return []
    query = views._key(plan.standalone_query)
    # 使用原始别名与匹配方式，不拆解页面上的截断文本。视图外同名也阻止补查。
    aliases = world.execute(
        """
        SELECT a.alias, a.match_mode, a.target_object_id FROM aliases a
        JOIN objects o ON o.id=a.target_object_id
        WHERE a.scope_id IN (?,?,?) AND o.status='active' AND o.scope_id IN (?,?,?)
          AND (a.scope_id=o.scope_id OR o.scope_id=?)""",
        (
            *request.scope_set.readable_ids(),
            *request.scope_set.readable_ids(),
            request.scope_set.global_scope_id,
        ),
    )
    anchors = {}
    for alias, mode, oid in aliases:
        name = views._key(alias)
        if len(name) < 2 or name not in query:
            continue
        if mode == "exact" and query != name:
            continue
        if mode == "word_boundary" and not re.search(
            r"(?<!\w)" + re.escape(name) + r"(?!\w)", query
        ):
            continue
        anchors.setdefault(name, set()).add(oid)
    unique = {
        next(iter(ids)) for ids in anchors.values() if len(ids) == 1
    } & members.keys()
    extra = []
    for oid in sorted(unique - seen)[:2]:
        if (
            plan.target_types and members[oid]["kind"] not in plan.target_types
        ) or members[oid]["name"] == "未命名":
            continue
        local = plan.model_copy(update={"standalone_query": members[oid]["name"]})
        found = run_recall(replace(request, plan=local, locate_literal=False), world=world, index=index)
        if _failed(found):
            raise views.ViewError("补查通道暂不可用")
        # 标题相同也不能把别的对象带进来。只接受本次按原权限、版本、时序核验的一个片段。
        for candidate in found.candidates:
            if _object(candidate) == oid and candidate.tier == "B":
                extra.append(
                    candidate.model_copy(
                        update={
                            "provenance": dict(candidate.provenance, view_alias=True)
                        }
                    )
                )
                break
    return extra


def _failed(result):
    return any(
        result.notes.get(k) for k in ("channel_error", "source_check_error", "fatal")
    )


@dataclass
class Trial:
    raw: dict[str, RecallCandidate]
    picked: list[RecallCandidate]
    matches: dict[str, list[int]]
    packet: ContextPacket
    failed: bool

    @property
    def included(self):
        return [
            i.provenance["identity"]
            for i in self.packet.items
            if i.provenance.get("identity") in self.raw
        ]


def collect(world, index, scope, plan: SearchPlan, before, trigger="", *, locate_literal=False,
            messages_only=False, question="", recent=()):
    """对照各组共享相同的原始候选，不让重放噪声改变基线。"""
    batches = []
    needs = {n.key: n for n in plan.needs or ()}
    for key, local in plan.local_plans():
        request = RecallRequest(
            local,
            scope,
            scope.group_scope_id,
            before_ms=before,
            trigger_msg_uid=trigger,
            locate_literal=locate_literal, messages_only=messages_only,
            reply_subject=needs[key].reply_subject if key in needs else "",
            exclude_collections=needs[key].grounded_exclusions(question, recent)
            if key in needs and not messages_only else (),
        )
        batches.append((key, request, run_recall(request, world=world, index=index)))
    return batches


def for_batches(world, scope, definitions, batches):
    queries = [(key, req.plan.standalone_query) for key, req, _ in batches]
    clues = {
        key: [c.text_for_compile for c in result.candidates[:6]]
        for key, _, result in batches
    }
    return shortlist(world, scope, definitions, queries, clues=clues)


def _focused(world, need, selected, members):
    """实验变量。按需求逐组对比直接支持度，不把归类作为必要条件。"""
    if set(need.sources) == {"chapter"}:
        # 仅当该项规划明确限定同一部作品的单章，且能从原库核对章序时，保留对应原文。
        refs = CHAPTER_RE.findall(need.subject + " " + need.question)
        if len(set(refs)) == 1 and len(refs[0]) <= 8 and need.work_title:
            order = parse_chapter_order(need.subject + " " + need.question)
            exact = [
                c
                for c in selected
                if c.provenance.get("snippet_source") == "chapters.content"
                and c.provenance.get("work_title") == need.work_title
                and world.execute(
                    "SELECT 1 FROM chapters WHERE object_id=? AND order_no=?",
                    (_object(c), order),
                ).fetchone()
            ]
            if exact:
                return exact
        return selected

    subject = _words(need.subject)
    focus = _words(need.question) - subject
    if not subject or not focus:
        return selected
    scores = {}
    direct = set()
    for c in selected:
        words = _words(c.text_for_compile)
        named = len(words & subject)
        detail = len(words & focus)
        # 索引未写入发言人。被点名者的原话可能用完全不同的措辞更正旧知识。
        # 显示名仅决定多保留一份候选，不用它推断真实身份或替换事实。
        if (
            c.msg_uid
            and c.provenance.get("snippet_source") == "messages.content"
            and c.title
            and c.title != "发言人未知"
            and (c.title in need.subject or c.title in need.question)
            and _words(c.snippet) & (subject | focus)
        ):
            direct.add(c.identity)
        if named and detail:
            scores[c.identity] = named + detail
    peak = max(scores.values(), default=0)
    if peak < 5:
        return selected
    # 仅去掉较强证据旁的弱词面命中。同主题最多额外抵一个词，不能单靠视图达标。
    result = []
    for c in selected:
        score = scores.get(c.identity, 0)
        if (
            c.identity in direct
            or c.tier == "A"
            or c.channel.value != "fts"
            or c.provenance.get("view_alias")
            or (score and 2 * (score + int(_object(c) in members)) >= peak)
        ):
            result.append(c)
    return result


def compile_trial(
    world,
    index,
    scope,
    text: str,
    plan: SearchPlan,
    timeline,
    batches: list[tuple[str, RecallRequest, RecallResult]],
    topics=(),
    *,
    focus=False,
    turn=None,
    recover_chapters=True,
) -> Trial:
    needs = {n.key: n for n in plan.needs or ()}
    raw, matches, picked = {}, {}, []
    for number, (key, request, result) in enumerate(batches, 1):
        candidates = list(result.candidates)
        members = {
            oid: row for t in topics if key in t.needs for oid, row in t.rows.items()
        }
        if members:
            seen = {_object(c) for c in candidates}
            candidates.extend(
                _supplement(world, index, request, members, seen, needs.get(key))
            )
        for c in candidates:
            raw.setdefault(c.identity, c)
            matches.setdefault(c.identity, []).append(number)
        selected = (
            select_for_need(needs[key], candidates, peers=plan.needs, question=text, recent=timeline)
            if key in needs else candidates
        )
        if focus and key in needs:
            selected = _focused(world, needs[key], selected, members)
        for c in selected:
            # 每个条目最多加一次。绝不提高层级或把分类当作原话与问题的共同证据。
            if (
                c.tier == "B"
                and _object(c) in members
                and c.normalized_score is not None
            ):
                c = c.model_copy(
                    update={
                        "normalized_score": min(1.0, c.normalized_score + 0.12),
                        "provenance": dict(c.provenance, view_rank=True),
                    }
                )
            picked.append(c)
    chapter_notes = {}
    if recover_chapters:
        usable = [(key, request, res.candidates) for key, request, res in batches if not _failed(res)]
        positions = {key: n for n, (key, _, _) in enumerate(batches, 1)}
        for c in extend_chapters(world, index, plan, usable, picked, chapter_notes):
            raw[c.identity] = c
            matches.setdefault(c.identity, [positions[key] for key in c.provenance["need_keys"]])
            picked.append(c)
    picked = dedupe(picked)
    if turn:
        picked = link_visible_sources(world, scope, timeline, picked, before_ms=turn.at_ms)
    packet = compile_context(
        CompileInput(
            question=text,
            plan=plan,
            scope_set=scope,
            recent=timeline,
            turn=turn,
            candidates=[c for c in picked if c.channel.value != "episode"],
            episodes=[c for c in picked if c.channel.value == "episode"],
        )
    )
    packet.notes.update(chapter_notes)
    packet.notes["clarify"] = plan.intent == "clarify"
    packet.notes["web_gap"] = plan.need_web
    return Trial(
        raw, picked, matches, packet,
        bool(chapter_notes.get("chapters", {}).get("errors")) or any(_failed(res) for _, _, res in batches)
    )
