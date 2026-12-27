"""对每项已规划的细查，区分只命中名称与命中问题内容的材料。"""
from __future__ import annotations

import re

from .candidate import RecallCandidate, rank
from .plan import SearchNeed
from .tokenizer import tokens


def select_for_need(need: SearchNeed, batch: list[RecallCandidate], *, peers=(), audit=None,
                    question="", recent=()) -> list[RecallCandidate]:
    """Review even deterministic name hits, without changing ranking or interpreting the user request."""
    keys = sorted({need.key, *(n.key for n in peers if n.local_signature() == need.local_signature())})
    selected, relevant = _evidence(need, batch)
    before = len(selected)
    selected = _focus_messages(need, selected, question=question, recent=recent, audit=audit)
    if audit is not None:
        if before > len(selected):
            audit["weak_message_matches_dropped"] = before - len(selected)
        audit["exact_reviewed"] = sum(c.tier == "A" for c in batch)
        audit["exact_excluded"] = audit["exact_reviewed"] - sum(c.tier == "A" for c in selected)
    return _annotate(keys, selected, relevant)


def _focus_messages(need, selected, *, question, recent, audit):
    """仅收窄已有明确主体的消息词面命中。保护显式关联、点名者和提供新细节的材料。"""
    if set(need.sources) - {"web"} != {"message"} or need.edition:
        return selected
    subject = {word for word in tokens(need.subject) if len(word) > 1}
    detail = set(tokens(need.question)) - subject
    if len(subject) < 4:
        return selected
    messages = [c for c in selected if c.msg_uid and c.provenance.get("snippet_source") == "messages.content"]
    protected = {c.provenance["reply_anchor"] for c in messages if c.provenance.get("reply_anchor")}
    support = {}
    for c in messages:
        terms = set(tokens(c.snippet))
        support[c.identity] = (subject & terms, detail & terms)
    anchors = [names for names, _ in support.values() if len(names) >= 4]
    # 规划可能把粗查偶遇的时间、地点放进第二个查证问题。只有用户或明确引用
    # 提过的主体词可用于检验这次扩写，线索不能给自己作证。不给普通群聊重新分话题。
    original = str(question) + "\n" + "\n".join(
        str(m.get("text") or "") for m in recent or () if m.get("quoted") and not m.get("is_self"))
    known = subject.intersection(tokens(original)) if original.strip() else set()
    shown = {m.get("msg_uid") for m in recent or ()}
    grounded = [evidence for c in messages if c.msg_uid not in shown
                and len(evidence := support[c.identity][0] & known) >= 2]
    if not anchors and not grounded:
        return selected

    def keep(c):
        if (c.identity not in support or c.channel.value != "fts" or c.tier == "A" or
                c.provenance.get("literal") or c.provenance.get("review_reason") or
                c.provenance.get("reply_anchor") or c.msg_uid in protected or
                (c.title and (c.title in need.subject or c.title in need.question))):
            return True
        names, clues = support[c.identity]
        shared = names & known
        # 单独的确认词、时间词即使重复出现，也不能让不明对象的消息自动归属。
        # 另一条材料若提供了此前没出现过的主体词仍保留。
        if len(shared) < 2 and any(shared < strong for strong in grounded):
            if audit is not None:
                audit["unanchored_expansions"] = audit.get("unanchored_expansions", 0) + 1
            return False
        if not anchors:
            return True
        if not names:
            return len(clues) > 1
        if clues:
            return True
        return not any(names < anchor and len(anchor - names) >= 2 for anchor in anchors)

    return [c for c in selected if keep(c)]


def _evidence(need, batch):
    """只有找到主体和问题的共同线索，才收窄仅匹配名称的词面候选。"""
    subject = set(tokens(need.subject))
    focus = set(tokens(need.question)) - subject
    # 只有规划器明确给出作品，或主体逐字包含已核验的作品名时，才按作品收窄。
    # 其余场景只改变优先顺序，避免把没有消歧的同名角色误压成一个。
    titles = {c.provenance["work_title"] for c in batch
              if c.provenance.get("work_title") and c.provenance["work_title"] in need.subject}
    scope_title = need.work_title or (next(iter(titles)) if len(titles) == 1 else None)
    # 场景词有时同时出现在主体和问题里。保留重合部分，避免只靠书名入选。
    scene = (subject & set(tokens(need.question))) - set(tokens(scope_title or ""))
    edition = (re.compile(r"(?<![0-9A-Za-z])" + re.escape(need.edition) + r"(?![0-9A-Za-z]|[.]\d)", re.I)
               if need.edition else None)
    relevant = []
    scene_matches = []
    alternatives = []
    for candidate in rank(batch):
        prov = candidate.provenance
        title = prov.get("work_title")
        if edition and not edition.search(candidate.text_for_compile):
            continue
        verified_title = bool(scope_title and prov.get("verified_work_filter") == scope_title)
        if title and scope_title and title != scope_title and title not in need.subject and not verified_title:
            continue
        if not candidate.snippet.strip():
            continue
        body = set(tokens(candidate.snippet))
        named = bool(subject.intersection(body.union(tokens(candidate.title))))
        anchored = not scope_title or verified_title or scope_title in candidate.text_for_compile
        if anchored and named and focus.intersection(body):
            relevant.append(candidate)
        elif scope_title and (title == scope_title or verified_title) and scene.intersection(body):
            scene_matches.append(candidate)
        else:
            alternatives.append(candidate)

    if not relevant:
        relevant = scene_matches
    else:
        alternatives.extend(scene_matches)

    # 只请求章节时，先用同一作品的可核对正文。摘要与群聊不冒充原文。
    if set(need.sources) == {"chapter"} and scope_title:
        exact = [c for c in relevant + alternatives
                 if c.provenance.get("snippet_source") == "chapters.content"
                 and scope_title in (c.provenance.get("work_title"), c.provenance.get("verified_work_filter"))]
        if exact:
            supported = [c for c in exact if c in relevant]
            selected = supported or exact
            return selected, supported
    if relevant and scope_title:
        # 纯向量命中可能是同义改写，不能仅凭字面不重合淘汰。
        selected = relevant + [c for c in alternatives if c.channel.value == "vector"]
    else:
        selected = relevant + alternatives
    # A prefix can retrieve a family of similarly named objects. When there is an exact
    # match of the same kind, a bare prefix without a detail match does not qualify.
    exact_types = {c.object_type for c in selected if c.tier == "A" and any(
        m.endswith(":exact") for m in c.provenance.get("matched", ()))}
    requested = set(need.sources) - {"web"}
    required = {"message": "messages.content", "chapter": "chapters.content"}.get(
        next(iter(requested)) if len(requested) == 1 else None)
    original = required and any(c.provenance.get("snippet_source") == required for c in relevant)
    support = {c.identity for c in relevant}

    def keep(c):
        p = c.provenance
        if (c.tier != "A" or c.identity in support or p.get("literal") or
                p.get("snippet_source") in ("messages.content", "chapters.content")):
            return True
        matches = p.get("matched", ())
        if not matches:
            return True
        if c.object_type in exact_types and all(m.endswith(":prefix") for m in matches):
            return False
        # Keep explicitly targeted chapters and conflicting originals. Do not turn
        # a mere title/profile match into an answer to a request for a primary source.
        if original and not any(m.startswith("chapter_order:") for m in matches):
            return False
        return True

    return [c for c in selected if keep(c)], relevant


def _annotate(keys, selected, relevant):
    ids = {c.identity for c in relevant}
    return [c.model_copy(update={"provenance": dict(c.provenance, need_keys=keys,
                                                   lexical_support=c.identity in ids)})
            for c in selected]
