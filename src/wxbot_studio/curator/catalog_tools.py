"""只读知识盘点。限定本次授权的有效对象，不读取聊天正文、事件转录或未审核摘要。"""

from __future__ import annotations

from collections import Counter
from itertools import combinations
import json
import re

from ..ontology import draft_policy
from . import activity, charter, comparison, views
from .manifest import Problem
from .workspace import dumps

TOOLS = {
    "catalog": "盘点可见知识",
    "inspect_many": "批量核对知识",
    "overlaps": "查找重复与同源线索",
}
INSTRUCTIONS = """catalog {} 查看总量、类别、领域、来源分布和一页短摘要。先看分布再缩小范围，不必逐页扫完。
可选 query 短语，any/all/none 为任一/全部/排除的关键词数组，查名称、别名、作者、领域、分类与正文；cross 为共同命中数。可选 kinds、domains、categories 数组及 source=direct/indirect/missing（本群来源、关联线索、待核对），条件同时满足。page 从 1 开始，limit 1–16，sample=true 按类别与来源分散取样。续页优先保持原筛选和limit并传返回的next_cursor，不同时传page；游标绑定当前目录与关联来源，变化后明确失效。coverage_page只表示这页返回了哪些目录条目，不表示已读完它们的正文或已治理。
overlaps {} 查可见知识的同名 name、正文相同 body、共用本群原话 source 三类线索。可按 criterion 取一种，target 指定一个知识编号，page 从 1 起。每组先给两个样本，传 key 和 page 可逐页看完整名单。线索不代表内容应当合并。先看作品归属和独立来源，再用 inspect_many 核对。
inspect_many {"ids":[1,2]} 一次核对 1–8 个可见条目的内容片段、版本、来源、关联及待审查重线索。sources 是本群已关联原话数，approved_sources 是其中能核对到批准证据的数量。shared_sources 指同一条关联消息，unique_sources 只数不同消息，不说明其内容支持该知识。pending 为相关待审数量，pending_exact 为 query 同名待审数量。仅作排重线索，不是确认事实。"""
# Keep an entire page within the driver’s single-observation budget.
MAX_RESULT_CHARS = 8_800
_KEYS = {"query", "any", "all", "none", "kinds", "domains", "categories", "source", "sample", "page", "limit", "cursor"}


def _text(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
        raise Problem("关键词和分类名须为 1 至 100 字")
    if not value.isprintable():
        raise Problem("关键词和分类名需使用可显示的文字")
    return draft_policy.normalize(value)


def _terms(args, key):
    words = args.get(key, [])
    if not isinstance(words, list) or len(words) > 8:
        raise Problem("每组筛选条件至多 8 个短词，请使用数组")
    return list(dict.fromkeys(_text(v) for v in words))


def _source(inv, oid):
    return "direct" if oid in inv.direct else "indirect" if oid in inv.indirect else "missing"


def _bodies(inv, ids):
    # 闭集字段投影。长文逐行匹配，不能因为关键词位于开头摘要之外就漏掉。
    return inv.world.execute(
        """
        SELECT o.id, COALESCE(e.summary||char(10)||e.detail, k.meaning||char(10)||k.usage_context||
          char(10)||k.origin_summary, w.overview||char(10)||w.worldview_summary,
          c.chapter_summary||char(10)||c.content, gm.group_profile_summary, ep.summary,'') AS text
        FROM json_each(?) pick JOIN objects o ON o.id=pick.value
        LEFT JOIN entities e ON e.object_id=o.id
        LEFT JOIN memes k ON k.object_id=o.id
        LEFT JOIN works w ON w.object_id=o.id
        LEFT JOIN chapters c ON c.object_id=o.id
        LEFT JOIN group_members gm ON gm.member_object_id=o.id AND gm.group_scope_id=? AND gm.active=1
        LEFT JOIN episodes ep ON ep.object_id=o.id AND ep.group_scope_id=?
        WHERE o.status='active'
    """,
        (dumps(list(ids)), inv.scope.group_scope_id, inv.scope.group_scope_id),
    )


def _pending(inv, query=""):
    """只交付数量。新建建议依类型、同群、同名和父项找线索，不发送提案内容。"""
    room = inv.scope.group_scope_id
    by_target, by_name = Counter(), Counter()
    exact = 0
    for oid, action, raw in inv.world.execute(
        """
        SELECT p.target_object_id, p.action_type,
               CASE WHEN p.action_type='create_object' THEN p.payload_json END
        FROM proposals p LEFT JOIN curator_runs r ON r.run_id=p.run_id
        WHERE p.review_status='pending' AND (p.run_id IS NULL OR r.scope_id=?)
    """,
        (room,),
    ):
        if action == "create_object":
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError, RecursionError):
                continue
            if (
                not isinstance(payload, dict)
                or type(payload.get("scope_id")) is not int
                or payload["scope_id"] != room
            ):
                continue
            kind, fields = payload.get("object_type"), payload.get("fields")
            if not isinstance(kind, str) or kind not in draft_policy.TITLES or not isinstance(fields, dict):
                continue
            parent = fields.get("work_object_id") if kind == "chapter" else None
            if kind == "chapter" and (
                type(parent) is not int
                or parent not in inv.rows
                or inv.rows[parent]["kind"] != "work"
                or inv.rows[parent]["scope_id"] != room
            ):
                continue
            name = fields.get(draft_policy.TITLES[kind])
            if not isinstance(name, str) or not name.strip():
                continue
            key = draft_policy.normalize(name).strip("《》 ")
            by_name[(kind, parent, key)] += 1
        elif oid in inv.rows and inv.rows[oid]["scope_id"] == room:
            by_target[oid] += 1
            key = draft_policy.normalize(inv.rows[oid]["name"]).strip("《》 ")
        else:
            continue
        if query and key and query.strip("《》 ") == key:
            exact += 1
    for oid, row in inv.rows.items():
        if row["scope_id"] == room:
            key = draft_policy.normalize(row["name"]).strip("《》 ")
            by_target[oid] += by_name[row["kind"], row["parent"], key]
    return by_target, exact


def _excerpt(text, terms, length):
    clean = " ".join(activity.safe_text(text).split())
    folded = draft_policy.normalize(clean)
    pos = next((n for q in terms if (n := folded.find(q)) >= 0), 0)
    start = min(max(0, pos - length // 4), max(0, len(clean) - length))
    end = start + length
    return ("…" if start else "") + clean[start:end] + ("…" if end < len(clean) else "")


def _details(inv, ids, pending, *, terms=(), inspect=False):
    refs, approved = comparison.sources(inv, ids)
    texts = dict(_bodies(inv, ids))
    rows = []
    for oid in ids:
        item = inv.item(oid)
        row = dict(
            id=oid,
            name=item["name"][:80],
            kind=item["kind"],
            category=inv.rows[oid]["category"][:60],
            domain=item["domain"][:60],
            local=item["local"],
            version=item["version"],
            source=_source(inv, oid),
            sources=len(refs[oid]),
            approved_sources=len(approved[oid]),
            pending=pending[oid],
            summary=_excerpt(texts[oid], terms, 500 if inspect else 120),
        )
        for key in ("book", "author", "order"):
            if item[key] not in (None, ""):
                row[key] = item[key]
        if item["aliases"]:
            row["aliases"] = item["aliases"][: 4 if inspect else 2]
        if inspect:
            related = inv.related.get(oid, set())
            row["links"] = len(related)
            row["related"] = [{"id": k, "name": inv.rows[k]["name"][:40]} for k in sorted(related)[:4]]
        rows.append(row)
    return rows, refs


def _inspect(inv, args):
    ids = args.get("ids")
    if (
        set(args) != {"ids"}
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= 8
        or any(type(i) is not int or i not in inv.rows for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise Problem("请提供本群可见的 1 到 8 个不重复的有效知识编号")
    rows, refs = _details(inv, ids, _pending(inv)[0], inspect=True)
    common = [dict(ids=[a, b], count=n) for a, b in combinations(ids, 2) if (n := len(refs[a] & refs[b]))]
    return dict(items=rows, shared_sources=common, unique_sources=len(set().union(*refs.values())))


def _catalog(inv, args):
    page, limit, sample = args.get("page", 1), args.get("limit", 10), args.get("sample", False)
    source = args.get("source", "all")
    if "cross" in args:
        raise Problem("cross 是返回的共同命中数。请传 all 或 any 数组表达查询条件。")
    if "domain" in args or "category" in args or "kind" in args:
        raise Problem("catalog 筛选请用复数键 domains、categories、kinds，值为短名称数组。")
    if (
        set(args) - _KEYS
        or type(page) is not int
        or not 1 <= page < 2**31
        or type(limit) is not int
        or not 1 <= limit <= 16
        or type(sample) is not bool
        or source not in ("all", "direct", "indirect", "missing")
    ):
        raise Problem("请核对目录筛选字段、正整数页码和每页条数（1–16）")
    query = _text(args["query"]) if args.get("query", "") != "" else ""
    kinds, domains, categories = (_terms(args, k) for k in ("kinds", "domains", "categories"))
    if set(kinds) - views.KINDS.keys():
        raise Problem("kinds 只能选 entity、meme、work、chapter、episode、member、record")
    any_of, all_of, excluded = (_terms(args, k) for k in ("any", "all", "none"))
    if query:
        all_of.append(query)
    positive = list(dict.fromkeys(all_of + any_of))
    words = positive + excluded
    fold = draft_policy.normalize
    rows = inv.rows
    ids = [
        i
        for i, r in rows.items()
        if (not kinds or r["kind"] in kinds)
        and (not domains or fold(r["domain"]) in domains)
        and (not categories or fold(r["category"]) in categories)
        and (source == "all" or _source(inv, i) == source)
    ]
    matched, cross, counts_by_term = [], Counter(), Counter()
    for oid, body in _bodies(inv, ids) if words else ((i, "") for i in ids):
        row = rows[oid]
        names = [row["name"], *inv.aliases.get(oid, [])]
        fields = [
            *names,
            row["category"],
            row["domain"],
            body,
            rows.get(row["parent"], {}).get("name", ""),
            rows.get(row["author"], {}).get("name", ""),
        ]
        text = "\n".join(fold(t) for t in fields if t) if words else ""
        hits = [q for q in positive if q in text]
        if (
            (any_of and not any(q in hits for q in any_of))
            or not set(all_of).issubset(hits)
            or any(q in text for q in excluded)
        ):
            continue
        exact = query and any(query == fold(name) for name in names)
        counts_by_term.update(hits)
        cross.update(combinations(hits, 2))
        matched.append((not exact, -len(hits), oid))
    ordered = [r[-1] for r in sorted(matched)]
    if sample:
        # 每一层先取一个，再取第二个。分页复用同一稳定次序，避免样本跨页重叠。
        counts, positions = Counter(), []
        for rank, oid in enumerate(ordered):
            r = rows[oid]
            key = r["kind"], r["category"], r["domain"], _source(inv, oid)
            positions.append((counts[key], rank, oid))
            counts[key] += 1
        ordered = [i for _, _, i in sorted(positions)]
    total = len(ordered)
    filters = dict(query=query, kinds=sorted(kinds), domains=sorted(domains), categories=sorted(categories),
                   any=sorted(any_of), all=sorted(all_of), none=sorted(excluded), source=source,
                   sample=sample, limit=limit)
    sources = list(inv.world.execute(
        "SELECT os.object_id,os.msg_uid,os.source_role,os.sharing_approved "
        "FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid "
        "JOIN json_each(?) pick ON pick.value=os.object_id WHERE m.group_scope_id=? "
        "ORDER BY os.object_id,os.msg_uid,os.source_role",
        (dumps(ordered), inv.scope.group_scope_id),
    ))
    snapshot = draft_policy.digest([inv.binding, inv.signature(), filters, ordered,
                                   [[i, _source(inv, i), sorted(inv.related.get(i, []))] for i in ordered],
                                   [list(s) for s in sources]])
    start = (page - 1) * limit
    cursor = args.get("cursor")
    if cursor is not None:
        if "page" in args or not isinstance(cursor, str) or not re.fullmatch(r"c1:[a-f0-9]{64}:\d{1,10}", cursor):
            raise Problem("请使用返回的next_cursor续页，不同时传page，并保持原筛选和limit。")
        _, prior, position = cursor.split(":")
        if prior != snapshot:
            raise Problem("目录、来源或筛选条件已变化，旧游标失效，请重新查第一页。", 409)
        start = int(position)
        if start >= total or start % limit:
            raise Problem("目录游标位置无效。", 409)
        page = start // limit + 1
    pending, exact = _pending(inv, query)
    found, _ = _details(inv, ordered[start : start + limit], pending, terms=positive)
    stats = dict(
        kinds=dict(Counter(rows[i]["kind"] for i in ordered)),
        sources=dict(Counter(_source(inv, i) for i in ordered)),
        terms=[[q, counts_by_term[q]] for q in positive],
        with_pending=sum(bool(pending[i]) for i in ordered),
    )
    for field in ("domain", "category"):
        labels = Counter(rows[i][field] for i in ordered if rows[i][field])
        name = "domains" if field == "domain" else "categories"
        stats[name] = [[key[:80], n] for key, n in labels.most_common(10)]
        stats[name + "_total"] = len(labels)
    return dict(
        found=found,
        total=total,
        page=page,
        pages=max(1, (total + limit - 1) // limit),
        more=page * limit < total,
        limit=limit,
        sample=sample,
        snapshot=snapshot,
        next_cursor=f"c1:{snapshot}:{start + limit}" if start + limit < total else None,
        coverage_page=dict(position=start, returned=len(found), total=total,
                           ids=[r["id"] for r in found], kind="catalogue_entries_only"),
        stats=stats,
        pending_exact=exact,
        cross=[dict(terms=[a, b], count=n) for (a, b), n in cross.most_common(8)],
    )


def call(inventory, tool, args):
    """Use a single read snapshot; leave transactions owned by callers untouched."""
    if not isinstance(tool, str) or tool not in TOOLS or not isinstance(args, dict):
        raise Problem("请使用已注册的只读目录工具和结构化参数。")
    world = inventory.world
    own = not world.in_transaction
    if own:
        world.execute("BEGIN")
    try:
        inv = inventory.verified()
        if tool == "overlaps":
            data = comparison.overlaps(inv, args)
        else:
            data = _catalog(inv, args) if tool == "catalog" else _inspect(inv, args)
    finally:
        if own:
            world.rollback()
    data = activity.public(data)
    data["truncated"] = False
    if len(charter.escape_delimiters(dumps(data))) > MAX_RESULT_CHARS:
        data["truncated"] = True
        for row in data.get("found", data.get("items", [])):
            row["summary"] = row["summary"][:80] + ("…" if len(row["summary"]) > 80 else "")
            row.pop("related", None)
            row.pop("aliases", None)
        if len(charter.escape_delimiters(dumps(data))) > MAX_RESULT_CHARS:
            raise Problem("输出超过本次工具限额，请减少 limit 或核对更少的编号。")
    return data
