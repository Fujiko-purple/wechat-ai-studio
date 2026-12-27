"""用已经核实的章节原文在同一部作品的指定章内定位另一段，最多补一段。"""

from dataclasses import dataclass, replace
from itertools import zip_longest
import re

from .candidate import RecallCandidate, verified_passage
from .engine import RecallRequest, run_recall
from .tokenizer import tokens


def _words(text):
    return {t for t in tokens(text) if len(t) > 1}


@dataclass
class _Chapter:
    key: str
    request: RecallRequest
    work: int
    source: tuple
    seen: set[str]
    clues: list[str]
    direct: RecallCandidate | None


def _chapter(need, request, source, selected):
    # 不把版本、全书、目录试验、逐字定位或仅仅同名的命中扩成跨章查询。
    if (
        not isinstance(request, RecallRequest)
        or request.catalogue_ids is not None
        or request.locate_literal
        or not need.work_title
        or need.chapter_order is None
        or need.edition
        or set(need.sources) != {"chapter"}
        or request.plan.filter_str("work_title") != need.work_title
        or request.plan.filter_int("chapter_order") != need.chapter_order
    ):
        return None

    def identity(c):
        if not isinstance(c, RecallCandidate):
            return None
        p = c.provenance
        span = verified_passage(c)
        work = p.get("work_object_id")
        if (
            not span
            or p.get("verified_work_filter") != need.work_title
            or p.get("chapter_order") != need.chapter_order
            or type(work) is not int
            or p.get("literal")
            or not request.scope_set
            or c.scope_id not in request.scope_set.readable_ids()
        ):
            return None
        return work, span[:3]

    available = [c for c in source if identity(c)]
    identities = {identity(c) for c in available}
    if len(identities) != 1:
        return None
    work, chapter = identities.pop()
    current = [
        c
        for c in selected
        if identity(c) == (work, chapter)
        and need.key in c.provenance.get("need_keys", ())
    ]
    if not current:
        return None
    query = (
        _words(need.subject + " " + need.question)
        - _words(need.work_title)
        - _words(current[0].title)
    )
    seen = set().union(*(_words(c.snippet) for c in current))
    # 主体和提问会重复场景词。即使其它节选命中了疑问词，也保留首轮中多给出两个问题词的正文。
    best = max(available, key=lambda c: len(query & _words(c.snippet)))
    direct = best if len((query & _words(best.snippet)) - seen) >= 2 else None
    if direct:
        current.append(direct)
        seen.update(_words(direct.snippet))
    clues = {}
    # 只取同一句中和两个以上提问词一起出现的线索。不会把命中的新片段再次当跳板。
    for c in current:
        for line in re.split(r"[。！!？?；;\n]", c.snippet):
            words = tokens(line)
            if len(query.intersection(words)) < 2:
                continue
            # 优先使用紧挨着问题词的词，避免把段首引言占满整个查询。
            for offset, word in enumerate(words):
                if word not in query:
                    continue
                for i in range(max(0, offset - 4), min(offset + 5, len(words))):
                    t = words[i]
                    if 2 <= len(t) <= 40 and t not in query:
                        clues[t] = min(abs(i - offset), clues.get(t, 5))
    return _Chapter(
        need.key, request, work, chapter, seen, sorted(clues, key=clues.get), direct
    )


def _related(world, index, target, chapters, notes):
    peers = [
        c
        for c in chapters
        if c.work == target.work
        and c.source[1] != target.source[1]
        and c.source[0] == target.source[0]
        and c.clues
    ]
    limit = target.request.limit("fts_term_max")
    clues = list(
        dict.fromkeys(
            t
            for row in zip_longest(*(c.clues for c in peers))
            for t in row
            if t and t not in target.seen
        )
    )[:limit]
    if not clues:
        return None, []
    # 只检索已经授权的这一章。目录通道不读消息，不联网，也不调用嵌入或重排服务。
    plan = target.request.plan.model_copy(
        update={"standalone_query": " ".join(clues), "need_web": False}
    )
    request = replace(
        target.request,
        plan=plan,
        need_web=False,
        catalogue_ids=(target.source[1],),
        reply_subject="",
    )
    notes["lookups"] += 1
    result = run_recall(request, world=world, index=index)
    if (
        not result.ok
        or result.notes.get("channel_error")
        or result.notes.get("source_check_error")
    ):
        notes["errors"] += 1
        return None, []
    for hit in result.candidates:
        span = verified_passage(hit)
        p = hit.provenance
        if (
            not span
            or span[:3] != target.source
            or p.get("work_object_id") != target.work
            or p.get("chapter_order") != plan.filter_int("chapter_order")
            or p.get("verified_work_filter") != plan.filter_str("work_title")
        ):
            continue
        found = set(clues) & _words(hit.snippet)
        if found:
            return hit, [c.key for c in peers if found.intersection(c.clues)]
    return None, []


def extend_chapters(world, index, plan, batches, selected, notes):
    """补充候选，不重排群聊，不替换已经入选的资料，不增加编译器名额。"""
    needs = {
        n.key: n
        for n in plan.needs or ()
        if n.chapter_order is not None and n.work_title
    }
    if not needs:
        return []
    counts = {"lookups": 0, "direct": 0, "linked": 0, "errors": 0}
    extras = []
    known = {c.identity for c in selected if isinstance(c, RecallCandidate)}
    try:
        chapters = [
            item
            for key, request, candidates in batches
            if key in needs
            and (item := _chapter(needs[key], request, candidates, selected))
            is not None
        ]
        for chapter in chapters:
            hit, via = chapter.direct, []
            if not hit and not chapter.clues:
                hit, via = _related(world, index, chapter, chapters, counts)
            if not hit or hit.identity in known:
                continue
            known.add(hit.identity)
            kind = "linked" if via else "direct"
            counts[kind] += 1
            evidence = dict(
                hit.provenance,
                need_keys=[chapter.key],
                chapter_match=kind,
                linked_need_keys=via,
                lexical_support=not via,
            )
            extras.append(hit.model_copy(update={"provenance": evidence}))
    except Exception:  # 独立补查失败保留首轮，绝不扩大范围或放弃其它需求。
        counts["errors"] += 1
        extras.clear()
        counts["direct"] = counts["linked"] = 0
    if any(counts.values()):
        notes["chapters"] = counts
    return extras
