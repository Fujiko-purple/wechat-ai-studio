"""Bounded inspection of archived knowledge and isolated retrieval experiments."""

from __future__ import annotations

from contextlib import contextmanager

from ..ontology import repo
from ..search import index_integrity, indexer, tokenizer
from ..search.engine import RecallRequest, run_recall
from ..search.plan import SearchPlan
from . import activity, view_trials, views
from .manifest import Problem

TOOLS = {"read_passage": "定位知识原段", "test_retrieval": "多问法检索试验"}
INSTRUCTIONS = """read_passage {"id":1,"field":"content","query":"关键原句"} 在本批已见知识的指定字段按原文定位。可选 offset 从 0 起、limit 100 到 1800 字。章节默认 content，其他类型可省略 field 选最长字段。无 query 按偏移顺读。原文与摘要分开，后到的长文用 next 或 next_match 接续。
test_retrieval {"target":1,"positives":["直接问法","另一种说法"],"negatives":["相似但不相关的问题"]} 在全部可见词条、梗、作品和章节做真正的本地全文检索与编译。target 只用于事后核对，须是本批已见知识。正例 1–3 个，反例 1–2 个。可选 draft_view 填本批已提出的分类草案名称，或 view 填已核对的 {"key":"...","version":1}。对比通常路径与视图辅助。不是分类试算，不包含群聊、画像、联网或主回复。不要只用原句，报告召回、最终入选与反例误入。"""
_FIELDS = {
    "work": ("overview", "worldview_summary"),
    "chapter": ("content", "chapter_summary"),
    "entity": ("summary", "detail"),
    "meme": ("meaning", "usage_context", "origin_summary"),
    "episode": ("summary",),
    "member": ("group_profile_summary", "recent_status"),
    "record": ("summary", "values_json"),
}
SEARCHABLE = frozenset(("work", "chapter", "entity", "meme", "record"))


@contextmanager
def _read(conn):
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if own:
            conn.rollback()


def _known(inv, oid, seen):
    if type(oid) is not int or oid not in seen or oid not in inv.rows:
        raise Problem("只能使用本批实际查过的可见知识编号。")
    return inv.rows[oid]


def read_passage(inventory, args, seen):
    """Literal, original offsets in a single version. No assembly of generated summaries as quotes."""
    if not isinstance(args, dict) or set(args) - {"id", "field", "query", "offset", "limit"}:
        raise Problem("仅可指定知识编号、字段、定位原词、起点和长度。")
    oid, query = args.get("id"), args.get("query", "")
    offset, limit = args.get("offset", 0), args.get("limit", 800)
    if (
        type(limit) is not int
        or not 100 <= limit <= 1800
        or type(offset) is not int
        or offset < 0
        or not isinstance(query, str)
        or len(query) > 100
        or (query and not query.strip())
    ):
        raise Problem("请检查定位词、非负整数起点与片段字数（100–1800）。")
    world = inventory.world
    with _read(world):
        inv = inventory.verified()
        row = _known(inv, oid, seen)
        kind = row["kind"]
        allowed = _FIELDS[kind]
        if kind == "member":
            item = world.execute(
                "SELECT group_profile_summary,recent_status FROM group_members "
                "WHERE member_object_id=? AND group_scope_id=? AND active=1",
                (oid, inv.scope.group_scope_id),
            ).fetchone()
            obj = dict(item or {})
        else:
            obj = repo.get_object(world, oid, scope_set=inv.scope)
        field = args.get(
            "field", "content" if kind == "chapter" else max(allowed, key=lambda k: len(obj.get(k) or ""))
        )
        if not isinstance(field, str) or field not in allowed:
            raise Problem("该知识可读字段为 " + "、".join(allowed))
        text = obj.get(field) or ""
        if offset > len(text):
            raise Problem("起点超过字段长度，请核对 offset。")
        result = dict(
            id=oid,
            title=row["name"][:120],
            kind=kind,
            version=row["version"],
            field=field,
            length=len(text),
            chapter_text=kind == "chapter" and field == "content",
            work_id=row.get("parent") if kind == "chapter" and field == "content" else None,
        )
        hit = text.find(query, offset) if query else offset
        if hit < 0 or hit == len(text) or not text:
            return activity.public(dict(result, found=False, summary="当前字段没有匹配原段。"))
        # Offset restricts which occurrence to seek, not its surrounding context.
        start = max(0, hit - (limit - len(query)) // 2) if query else offset
        end = min(len(text), start + limit)
        following = text.find(query, hit + 1) if query else -1
        fragment = text[start:end]
        return activity.public(
            dict(
                result,
                found=True,
                start=start,
                end=end,
                hit=hit if query else None,
                hit_length=len(query) if query else None,
                next=end if end < len(text) else None,
                next_match=following if following >= 0 else None,
                text=fragment,
                redacted=activity.safe_text(fragment) != fragment,
                summary=f"{result['title']} · {field} 第 {start + 1}–{end} 字，共 {len(text)} 字。",
            )
        )


def _definition(args, categories, saved):
    if "draft_view" in args and "view" in args:
        raise Problem("每次只对照一份已核对的视图或本批草案。")
    if "draft_view" in args:
        item = next((c for c in categories if args["draft_view"] == c["name"]), None)
        if item is None:
            raise Problem("本批还没有这份分类草案。")
        return dict(key="draft", version=0, definition=item["view"])
    if "view" in args:
        ref = args["view"]
        if (
            not isinstance(ref, dict)
            or set(ref) != {"key", "version"}
            or not isinstance(ref["key"], str)
            or type(ref["version"]) is not int
            or (ref["key"], ref["version"]) not in saved.opened
        ):
            raise Problem("请先核对本批已启用视图的 key 和 version。")
        saved.verify()
        definition, _, omitted = saved.opened[ref["key"], ref["version"]]
        if omitted:
            raise Problem("已查阅的视图手选范围不完整，无法用于对照。")
        return dict(**ref, definition=definition)
    return None


def _questions(args):
    rows = []
    for key, maximum in (("positives", 3), ("negatives", 2)):
        values = args.get(key)
        if (
            not isinstance(values, list)
            or not 1 <= len(values) <= maximum
            or any(
                not isinstance(q, str) or not 1 <= len(q.strip()) <= 150 or not tokenizer.tokens(q)
                for q in values
            )
        ):
            raise Problem("请提供 1–3 个正例和 1–2 个反例，每题不超过 150 字。")
        rows.extend((q.strip(), key == "positives") for q in values)
    if "contexts" in args:
        contexts = args["contexts"]
        if (
            len(args["positives"])!=2 or len(args["negatives"])!=1
            or not isinstance(contexts,list) or len(contexts)!=2
            or not all(isinstance(v,str) and 1<=len(v.strip())<=240 and tokenizer.tokens(v)
                       and activity.safe_text(v)==v for v in contexts)
            or views._key(contexts[0]).strip("？?。") == views._key(contexts[1]).strip("？?。")
            or rows[0][0]!=rows[2][0]
            or rows[0][0]=="短问原文" or any(rows[0][0] in v for v in contexts)
            or views._key(rows[0][0]).strip("？?。")==views._key(rows[1][0]).strip("？?。")
        ):
            raise Problem("同句对照要求 positives 两题，negatives 一题与第一正例逐字相同。contexts 须提供两段不同上文，各 1–240 字。")
        return rows
    if len({views._key(q).strip("？?。") for q, _ in rows}) != len(rows):
        raise Problem("正反问法不能重复。")
    return rows


def _result(trial, target, inv):
    if trial.failed:
        raise Problem("检索通道暂时不可用，不能可靠试查。")
    hit_ids = {key for key, c in trial.raw.items() if view_trials._object(c) == target}
    kept = {}
    for item in trial.packet.items:
        key = item.provenance.get("identity")
        if key not in trial.raw:
            continue
        c = trial.raw[key]
        oid = view_trials._object(c)
        if c.msg_uid or oid not in inv.rows or inv.rows[oid]["kind"] not in SEARCHABLE:
            raise Problem("检索越出当前可见知识范围，已停止。", 403)
        kept.setdefault(oid, item.content)
    return dict(
        recalled=bool(hit_ids),
        selected=target in kept,
        excerpt=kept[target][:220] if target in kept else "",
        first=[dict(id=oid, title=inv.rows[oid]["name"][:50]) for oid in list(kept)[:12]],
        selected_count=len(kept),
        literal_sources=sum(bool(c.provenance.get("literal")) for c in trial.raw.values()),
    )


def test_retrieval(inventory, index, args, seen, categories, saved, before_ms, *, materials=None):
    """Search across the approved catalogue; labels and target IDs never reach the query."""
    if not isinstance(args, dict) or set(args) - {"target", "positives", "negatives", "draft_view", "view","contexts"}:
        raise Problem("请核对检索试验的字段与目标。")
    if "contexts" in args and materials is None:
        raise Problem("未启用语义对照，不能添加模拟上文。")
    questions = _questions(args)
    target = args.get("target")
    world, scope = inventory.world, inventory.scope
    with _read(world), _read(index):
        inv = inventory.verified()
        row = _known(inv, target, seen)
        if row["kind"] not in SEARCHABLE:
            raise Problem("成员动态与情景有独立的时间边界，暂不进行该项检索试验。")
        definition = _definition(args, categories, saved)
        identity = dict(target=target, title=row["name"][:120], version=row["version"])
        obj = repo.get_object(world, target, scope_set=scope)
        if not indexer.compose_object_text(row["kind"], obj)[1]:
            return dict(**identity, status="unavailable", summary="目标仅有名称，缺少可检索正文。", cases=[])
        coverage = index_integrity.object_versions(world, index, scope.readable_ids())
        if (
            coverage["issues"]
            or world.execute("SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1").fetchone()
        ):
            return dict(
                **identity, status="unavailable", summary="当前可见索引存在版本差异或同步异常，未评分。", cases=[]
            )
        allowed = tuple(oid for oid, r in inv.rows.items() if r["kind"] in SEARCHABLE)
        cases = []
        for idx,(question, expected) in enumerate(questions):
            context=""
            if "contexts" in args and idx in (0,2):
                context = args["contexts"][idx//2].strip()
            plan = SearchPlan(intent="local", standalone_query=question)
            request = RecallRequest(
                plan, scope, scope.group_scope_id, before_ms=before_ms, catalogue_ids=allowed, locate_literal=True
            )
            recall = run_recall(request, world=world, index=index)
            batches = [("legacy", request, recall)]

            def compare(topics=()):
                trial = view_trials.compile_trial(world, index, scope, question, plan, [], batches, topics)
                if materials is not None and not topics:
                    materials[(question,context) if context else question] = trial
                return _result(trial, target, inv)

            baseline = compare()
            case = dict(text=question, positive=expected, baseline=baseline)
            if context:
                case["context"]=context
                # The question-only baseline above remains identical for the two contexts.
                # Neither the target nor positive/negative labels can influence this second pool.
                enriched = SearchPlan(intent="local",standalone_query=f"{question} {context}")
                contextual = RecallRequest(enriched,scope,scope.group_scope_id,before_ms=before_ms,
                    catalogue_ids=allowed,locate_literal=True)
                extra = run_recall(contextual,world=world,index=index)
                if view_trials._failed(extra):
                    raise Problem("模拟上文的目录检索失败，不能可靠比较。")
                materials[(question,context,"pool")]=extra.candidates
            if definition:
                topics = view_trials.for_batches(world, scope, [definition], batches)
                case.update(triggered=bool(topics), assisted=compare(topics) if topics else baseline)
            cases.append(case)

    def score(name):
        return dict(
            missed=sum(c["positive"] and not c[name]["selected"] for c in cases),
            false_hits=sum(not c["positive"] and c[name]["selected"] for c in cases),
        )

    baseline = score("baseline")
    summary = (
        f"共 {len(cases)} 题，原检索漏选 {baseline['missed']} 题，反例误入 {baseline['false_hits']} 题。"
    )
    assisted = score("assisted") if definition else None
    if assisted:
        summary += f"视图辅助漏选 {assisted['missed']} 题，反例误入 {assisted['false_hits']} 题。"
    warning = any(baseline.values()) or bool(assisted and any(assisted.values()))
    return activity.public(
        dict(
            status="warning" if warning else "ok",
            **identity,
            view=definition["definition"]["name"] if definition else "",
            baseline=baseline,
            assisted=assisted,
            cases=cases,
            summary=summary,
            method="仅比对当前目录全文检索与编译，不读群聊、不调用主回复。入选不等于能回答问题。",
        )
    )


def support(cases, questions, judge):
    """Independent relevance diagnosis, never change or overwrite the retrieval verdict."""
    if not questions:
        return dict(status="unavailable", summary="没有入选的目标材料，不能判断其回答能力。", cases=[])
    labels = judge()
    if (
        not isinstance(labels, list)
        or len(labels) != len(questions)
        or any(type(v) is not bool for v in labels)
    ):
        return dict(status="unavailable", summary="核验结果格式不符，未评分。", cases=[])
    answers = {q["question"]: v for q, v in zip(questions, labels)}
    details = []
    for case in cases:
        answer = answers.get(case["text"])
        verdict = "没有入选材料" if answer is None else "材料足以回答" if answer else "材料不足以回答"
        details.append(dict(text=case["text"], positive=case["positive"], supported=answer, verdict=verdict))
    missing = sum(r["positive"] and r["supported"] is not True for r in details)
    unrelated = sum(not r["positive"] and r["supported"] is False for r in details)
    ambiguous = sum(not r["positive"] and r["supported"] is True for r in details)
    if missing:
        review = "请区分正例未召回、入选片段不完整和原资料缺漏。"
    elif ambiguous:
        review = "部分反例也有回答依据，请核对样本定义是否过窄。"
    elif unrelated:
        review = "正例有依据，反例只命中相关词。建议保留草案供审核，另查检索误入。"
    else:
        review = "样本符合当前预期，仍需核对原话是否支持草案。"
    return dict(
        review=review,
        status="warning" if missing or unrelated or ambiguous else "ok",
        summary=f"已核对 {len(questions)} 个问法的入选材料。正例缺依据 {missing} 题，反例入选却不能回答 {unrelated} 题，反例边界待复核 {ambiguous} 题。",
        method="独立上下文只看问题与实际入选的目标材料节选，不提供正反标签。仍需人工复核。",
        cases=details,
    )
