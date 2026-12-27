"""A human-selected question against one uncommitted batch of topics. No chat or reply worker."""

from __future__ import annotations

import re
from collections import defaultdict

from ..ontology.draft_policy import digest
from ..search import index_integrity
from ..search.engine import RecallRequest, run_recall
from ..search.plan import SearchPlan
from . import (
    discovery,
    evidence_tools,
    question_review,
    session,
    suggestions,
    view_trials,
    views,
)
from . import semantic_trial as semantic
from .manifest import ACCOUNT, MODEL, Problem
from .workspace import dumps


def parameters(payload):
    fields = {"account", "room", "mode", "model", "probe_topics", "consent", "token"}
    ask = payload.get("probe_topics")
    if (
        set(payload) - fields
        or payload.get("mode") != "catalog"
        or payload.get("model") not in (MODEL,ACCOUNT)
        or not isinstance(ask, dict)
        or set(ask) - {"run", "question", "context"}
    ):
        raise Problem("请单独选择一批分类草稿和一个试查问题。")
    run, q, prev = ask.get("run"), ask.get("question"), ask.get("context", "")
    if (
        not isinstance(run, str)
        or not 1 <= len(run) <= 80
        or not isinstance(q, str)
        or not 1 <= len(q.strip()) <= 180
        or not q.strip().isprintable()
        or not isinstance(prev, str)
        or len(prev) > 600
        or any(not line.isprintable() for line in prev.splitlines())
        or any(discovery._clean(t) != t for t in (q, prev))
    ):
        raise Problem(
            "请输入 1 至 180 字的试问。上文可留空或不超过 600 字，请先移除标识、链接和联系方式。"
        )
    return dict(
        payload,
        task="试问分类 · " + q.strip(),
        probe_topics=dict(run=run, question=q.strip(), context=prev.strip()),
    )


def preview(log, bucket, inv, ask):
    options = suggestions.definitions(log, bucket, ask["run"], inv.world, inv.scope)
    return dict(
        ask=ask,
        topics=[discovery._clean(v["name"]) for v in options],
        count=sum(
            1 for r in inv.rows.values() if r["kind"] in evidence_tools.SEARCHABLE
        ),
    ), options


def _search(inv, index, before, query, allowed):
    plan = SearchPlan(intent="local", standalone_query=query)
    req = RecallRequest(
        plan,
        inv.scope,
        inv.scope.group_scope_id,
        before_ms=before,
        catalogue_ids=allowed,
        locate_literal=True,
    )
    result = run_recall(req, world=inv.world, index=index)
    if view_trials._failed(result):
        raise Problem("全文索引或资料核对未通过，无法试查。", 409)
    return plan, req, result


def _brief(inv, cards, ids=None, *, excerpts=None):
    rows = []
    for c in cards:
        oid = view_trials._object(c)
        if (
            oid not in inv.rows
            or inv.rows[oid]["kind"] not in evidence_tools.SEARCHABLE
            or c.msg_uid
            or c.channel.value != "fts"
        ):
            raise Problem("试查材料不在本次静态知识范围内。", 403)
        raw = excerpts[c.identity] if excerpts is not None else c.snippet
        excerpt = discovery._clean(raw)
        rows.append(
            dict(
                id=oid,
                title=discovery._clean(inv.rows[oid]["name"])[:96],
                snippet=excerpt[:280],
                clipped=len(excerpt) > 280,
                extra=bool(ids and c.identity in ids),
            )
        )
    return rows


def _mentioned(label, sentence):
    if not label or label not in sentence:
        return False
    if not label.isascii():
        return True
    return bool(
        re.search(r"(?<![a-z0-9])" + re.escape(label) + r"(?![a-z0-9])", sentence)
    )


def distinct_titles(inv, question, scope_ids):
    # Text matches produce candidates only. Resolve longer registered names and ties without
    # treating a title as a query intent or proof of identity.
    query = views._key(question)
    names = defaultdict(list)
    for oid in scope_ids:
        item = inv.rows[oid]
        label = views._key(item["name"])
        if not 2 <= len(label) <= 60 or not _mentioned(label, query):
            continue
        names[label].append(oid)
    for name in sorted(names, key=lambda s: (-len(s), s)):
        if len(names[name]) == 1 and not any(
            name != other and name in other for other in names
        ):
            yield names[name][0], name


def _title_candidates(inv, index, before, question, initial, scope_ids):
    present = {view_trials._object(c) for c in initial}
    result = []
    free = semantic.MAX_MATERIALS - semantic.MAX_EXTRA
    for oid, _ in distinct_titles(inv, question, scope_ids):
        if oid in present:
            continue
        hits = _search(inv, index, before, inv.rows[oid]["name"], (oid,))[2].candidates
        found = next(
            (
                c
                for c in hits
                if view_trials._object(c) == oid and not c.msg_uid and c.tier == "B"
            ),
            None,
        )
        if found:
            result.append(found)
        if len(result) >= min(4, free):
            break
    return result


def _named(inv, definitions, question, recent):
    if not definitions:
        return {}
    visible = views.trial_members(
        inv.world, inv.scope, [x["definition"] for x in definitions]
    )
    sentences = [views._key(x) for x in (question, *recent.splitlines())]
    named = {}
    for d, rows in zip(definitions, visible, strict=True):
        seen = {
            row["name"]
            for row in rows
            if row["kind"] in evidence_tools.SEARCHABLE
            and 2 <= len(row["name"]) <= 48
            and row["name"] != "未命名"
            and any(_mentioned(views._key(row["name"]), s) for s in sentences)
        }
        if seen:
            named[d["key"]] = [
                discovery._clean(n)
                for n in sorted(seen, key=lambda s: (-len(s), s))[:5]
            ]
    return named


def _select(driver, inv, question, recent, cards, definitions, before):
    # A model sees only anonymous local positions, never journal IDs, expected targets, or sample answers.
    _brief(inv, cards)
    named = _named(inv, definitions, question, recent)
    try:
        messages = semantic.request(
            question,
            recent,
            cards,
            definitions,
            inv.scope,
            before,
            scenario=True,
            named=named,
        )
    except ValueError as exc:
        raise Problem("候选材料未通过语义试查校验。", 409) from exc
    messages = [dict(m, content=discovery._clean(m["content"])) for m in messages]
    driver.trace.round += 1
    result = driver.call(
        "判断材料与主题" if definitions else "复核补查材料",
        probe=messages,
        questions=dict(
            question=question,
            context=recent,
            candidates=len(cards),
            topics=[
                dict(
                    name=discovery._clean(d["name"]), mentioned=named.get(d["key"], [])
                )
                for d in definitions
            ],
        ),
        probe_type="materials",
        decode=lambda text: question_review._choice(text, len(cards), len(definitions)),
    )
    if not result:
        raise Problem("模型没有返回有效的材料编号，未采用本次选择。")
    return semantic.parse(dumps(result), len(cards), len(definitions))


def run(log, bucket, inv, index, spec, llm, trace, usage, checkpoint):
    ask = spec["probe_topics"]
    question, recent = ask["question"], ask["context"]
    preview_data, defs = preview(log, bucket, inv, ask)

    def verify(current):
        if spec["probe_digest"] != digest(current):
            raise Problem("所选试分已经变化，请重新预览。", 409)

    verify(defs)
    before = spec["end"]
    driver = session.Session(llm, trace, spec["budget"], usage, checkpoint, [])
    with trace.running(
        "tool",
        "按原问题查阅静态知识",
        tool="search_catalogue",
        inputs=preview_data,
        intent="先在全部可见静态知识中检索，不用分类限制原候选。",
    ) as step:
        step.header["requested_by"] = "policy"
        with evidence_tools._read(inv.world), evidence_tools._read(index):
            if (
                index_integrity.object_versions(
                    inv.world, index, inv.scope.readable_ids()
                )["issues"]
                or inv.world.execute(
                    "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
                ).fetchone()
            ):
                raise Problem("索引与当前可见知识版本不一致，无法试查。", 409)
            allowed = tuple(
                oid
                for oid, v in inv.rows.items()
                if v["kind"] in evidence_tools.SEARCHABLE
            )
            plan, req, results = _search(inv, index, before, question, allowed)
            context_hits = (
                _search(inv, index, before, question + " " + recent, allowed)[
                    2
                ].candidates
                if recent
                else []
            )
            raw = semantic.scenario_pool(results.candidates, context_hits)
            named = _title_candidates(inv, index, before, question, raw, allowed)
            initial = (named + raw)[: semantic.MAX_MATERIALS - semantic.MAX_EXTRA]
            base = view_trials.compile_trial(
                inv.world,
                index,
                inv.scope,
                question,
                plan,
                [],
                [("legacy", req, results)],
            )
            if base.failed:
                raise Problem("无法编译原始材料。", 409)
            stats = {}
            topics = semantic.available_views(
                defs, question=question, recent=recent, candidates=initial, stats=stats
            )
            original = _brief(inv, initial)
            anchored = {item.identity for item in named}
            for row, item in zip(original, initial, strict=True):
                row["title_match"] = item.identity in anchored
        step.result(
            f"原问题找到 {len(results.candidates)} 个片段，标题另定位 {len(named)} 个。合并上文线索并去重后展示 {len(initial)} 个候选。",
            original,
        )
    if not topics and not initial:
        raise Problem("原问题与分类都没有可核对的静态材料。")
    first = _select(driver, inv, question, recent, initial, topics, before)
    chosen = [topics[n - 1] for n in first.views]
    extra = []
    if chosen:
        with trace.running(
            "tool",
            "在指定主题内补查",
            tool="query_topics",
            inputs=[v["name"] for v in chosen],
            intent="按当前归属对照原文。主题只用于寻找资料，不能充当依据。",
        ) as step:
            step.header["requested_by"] = "policy"
            inv.verified()
            verify(preview(log, bucket, inv, ask)[1])
            with evidence_tools._read(inv.world), evidence_tools._read(index):
                try:
                    extra = semantic.supplement(
                        inv.world,
                        index,
                        inv.scope,
                        before,
                        chosen,
                        initial,
                        question=(question + " " + recent).strip(),
                    )
                except ValueError as exc:
                    raise Problem("补查资料无法核对，未采用本次结果。", 409) from exc
            step.result(
                f"在 {len(chosen)} 个主题内补到 {len(extra)} 个不同片段。",
                _brief(inv, extra),
            )
    cards = initial + extra
    last = _select(driver, inv, question, recent, cards, [], before) if extra else first
    final = semantic.compile_selection(
        base, cards, last, question=question, plan=plan, scope=inv.scope, recent=[]
    )
    if final.failed:
        raise Problem("未能核对当前试查结果。", 409)
    verify(preview(log, bucket, inv.verified(), ask)[1])
    # Report the compiler's order and actual excerpts. Selection alone doesn't guarantee inclusion.
    excerpts = {
        item.provenance["identity"]: item.content
        for item in final.packet.items
        if item.provenance.get("identity") in final.raw
    }
    more = {c.identity for c in extra}
    final_cards = [final.raw[key] for key in excerpts]
    evidence = _brief(inv, final_cards, more, excerpts=excerpts)
    for row, item in zip(evidence, final_cards, strict=True):
        row["title_match"] = item.identity in anchored
    used = len(excerpts.keys() & more)
    result = dict(
        question=question,
        context=recent,
        run=ask["run"],
        original=original,
        candidates=len(results.candidates),
        title_matches=len(anchored),
        first=first.action,
        after=last.action,
        eligible=stats["eligible"],
        selected=[discovery._clean(t["name"]) for t in chosen],
        extra=len(extra),
        supplements=_brief(inv, extra, more),
        used=used,
        evidence=evidence,
    )
    label = {
        "use": "有可用依据",
        "partial": "部分问题有依据",
        "gap": "目前依据不足",
        "skip": "近期语境已够用",
        "clarify": "问题有歧义",
    }[last.action]
    summary = f"{label}。初查 {len(initial)} 个候选，分类补查 {len(extra)} 个，最终入选 {len(evidence)} 个，其中 {used} 个来自补查。"
    trace.note("context", "核对实际入选资料", summary, output=evidence)
    return dict(
        summary=summary,
        drafts=[],
        classes=[],
        findings=[
            dict(
                title="分类试问",
                detail="未执行群聊回复或修改知识。",
                topic_probe=result,
            )
        ],
    )
