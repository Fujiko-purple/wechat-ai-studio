"""同名、正文和同源只产生独立核对线索。没有改写、重定向或合并权限。"""

from __future__ import annotations

from collections import Counter, defaultdict
import unicodedata

from ..ontology.draft_policy import digest, normalize
from . import activity
from .manifest import Problem
from .workspace import dumps

LABELS = {"body": "正文相同", "source": "共用原话", "name": "名称相同"}
OUTCOMES = {
    "separate": "建议分别保留",
    "duplicate": "疑似重复，待人工核对",
    "conflict": "说法有分歧",
    "uncertain": "依据不足",
}
GROUPS = 4
ITEMS = 8


def sources(inv, ids):
    """正式来源和已审核支持证据分开。仅内存交集使用消息键。"""
    refs, approved = defaultdict(set), defaultdict(set)
    room = inv.scope.group_scope_id
    # Start from the visible IDs, never 90k messages × every candidate ID.
    for oid, uid, checked in inv.world.execute(
        """
        SELECT os.object_id, os.msg_uid, EXISTS (
            SELECT 1 FROM proposal_evidence pe JOIN proposals p ON p.id=pe.proposal_id
            LEFT JOIN curator_runs r ON r.run_id=p.run_id
            WHERE pe.msg_uid=os.msg_uid AND pe.evidence_role='support' AND p.review_status='approved'
              AND (r.scope_id=:room OR p.run_id IS NULL)
              AND (p.target_object_id=os.object_id OR EXISTS (
                  SELECT 1 FROM audit_logs a WHERE a.proposal_id=p.id AND a.target_object_id=os.object_id))
        )
        FROM json_each(:ids) pick
        CROSS JOIN object_sources os ON os.object_id=pick.value
        CROSS JOIN messages m ON m.msg_uid=os.msg_uid
        JOIN objects o ON os.object_id=o.id
        WHERE m.group_scope_id=:room
          AND (o.scope_id!=:shared OR os.sharing_approved=1)
    """,
        {"ids": dumps(ids), "room": room, "shared": inv.scope.global_scope_id},
    ):
        refs[oid].add(uid)
        if checked:
            approved[oid].add(uid)
    return refs, approved


def _bodies(inv, ids):
    """完整读静态内容再计算摘要。不按片首比对，不读成员画像或动态。"""
    rows = inv.world.execute(
        """
        SELECT o.id, CASE o.object_type
        WHEN 'entity' THEN e.summary||char(10)||e.detail
        WHEN 'meme' THEN k.meaning||char(10)||k.usage_context||char(10)||k.origin_summary
        WHEN 'work' THEN w.overview||char(10)||w.worldview_summary
        WHEN 'chapter' THEN c.chapter_summary||char(10)||c.content
        WHEN 'record' THEN rec.summary||char(10)||rec.values_json END
        FROM json_each(?) pick JOIN objects o ON o.id=pick.value
        LEFT JOIN entities e ON e.object_id=o.id LEFT JOIN memes k ON k.object_id=o.id
        LEFT JOIN works w ON w.object_id=o.id LEFT JOIN chapters c ON c.object_id=o.id
        LEFT JOIN records rec ON rec.object_id=o.id
        WHERE o.status='active' AND o.object_type IN ('entity','meme','work','chapter','record')
        ORDER BY o.id
        """,
        (dumps(ids),),
    )
    for oid, text in rows:
        clean = " ".join(unicodedata.normalize("NFKC", text or "").split())
        if len(clean) >= 16:
            yield oid, digest(clean)


def _item(inv, refs, oid):
    obj = inv.item(oid)
    row = {
        k: obj[k]
        for k in ("id", "kind", "version", "local", "order")
        if obj[k] is not None
    }
    row.update(name=obj["name"][:60], sources=len(refs[oid]))
    for key in ("book", "author", "domain"):
        if obj[key]:
            row[key] = obj[key][:40]
    if inv.rows[oid]["parent"]:
        row["work_id"] = inv.rows[oid]["parent"]
    return row


def _stats(ids, refs):
    counted = Counter(uid for i in ids for uid in refs[i])
    return dict(
        unique_sources=len(counted), shared_sources=sum(n > 1 for n in counted.values())
    )


def _references(ids, refs):
    # A substitution with the same source count invalidates selection and replay.
    return [[i, sorted(refs[i])] for i in ids]


def _candidates(inv, ids, refs):
    groups = defaultdict(list)
    for oid in ids:
        key = normalize(inv.rows[oid]["name"])
        if key:
            groups["name", key].append(oid)
    for oid, key in _bodies(inv, ids):
        groups["body", key].append(oid)
    # Group several common messages for the exact same set of entries only once.
    origins = defaultdict(list)
    for oid in ids:
        for uid in refs[oid]:
            origins[uid].append(oid)
    for owners in origins.values():
        if len(owners) > 1:
            groups["source", tuple(owners)] = owners
    return [
        (by, key, members) for (by, key), members in groups.items() if len(members) > 1
    ]


def overlaps(inv, args):
    criterion = args.get("criterion", "all")
    page, target, key = args.get("page", 1), args.get("target"), args.get("key")
    if (
        set(args) - {"page", "criterion", "target", "key"}
        or not isinstance(criterion, str)
        or criterion not in ("all", *LABELS)
        or type(page) is not int
        or not 1 <= page < 2**31
        or ("target" in args and (type(target) is not int or target not in inv.rows))
        or ("key" in args and (not isinstance(key, str) or len(key) != 24))
    ):
        raise Problem("请从可见知识中选择条目、线索类型和有效页码。")
    ids = list(inv.rows)
    refs = sources(inv, ids)[0]
    rows = [r for r in _candidates(inv, ids, refs) if not target or target in r[2]]
    counts = Counter(r[0] for r in rows)
    rows.sort(key=lambda r: (tuple(LABELS).index(r[0]), -len(r[2]), r[2]))
    filtered = [r for r in rows if criterion in ("all", r[0])]
    groups = []
    pages = (len(filtered) + GROUPS - 1) // GROUPS
    start = (page - 1) * GROUPS
    for by, marker, members in filtered if key else filtered[start : start + GROUPS]:
        versions = [inv.rows[i]["version"] for i in members]
        token = digest([inv.binding, by, marker, versions, _references(members, refs)])[
            :24
        ]
        if key and token != key:
            continue
        size = len(members)
        if key:
            start = (page - 1) * ITEMS
            pages = (size + ITEMS - 1) // ITEMS
            shown = members[start : start + ITEMS]
        else:
            shown = members[:2]
        groups.append(
            dict(
                criterion=by,
                label=LABELS[by],
                key=token,
                count=size,
                items=[_item(inv, refs, i) for i in shown],
                different_contexts=len(
                    {
                        (
                            inv.rows[i]["scope_id"],
                            inv.rows[i]["kind"],
                            inv.rows[i]["parent"],
                            inv.rows[i]["domain"],
                            inv.rows[i]["author"],
                        )
                        for i in members
                    }
                )
                > 1,
                **_stats(members, refs),
            )
        )
        if key:
            break
    if key and not groups:
        raise Problem("该组线索已发生变化或不在本次范围内，请重新查看。", 409)
    if page > max(1, pages):
        raise Problem("已到最后一页，请从第一页重新核对。")
    return dict(
        page=page,
        pages=pages,
        more=page < pages,
        groups=groups,
        counts={by: counts[by] for by in LABELS},
        total=len(filtered),
        entries=len({i for _, _, members in filtered for i in members}),
        summary=(
            f"第 {page} 页，共 {groups[0]['count']} 条知识"
            if key
            else f"共 {len(filtered)} 组线索，本页 {len(groups)} 组"
        ),
    )


def select(inv, ids):
    """Bind the exact entries, versions, knowledge extracts and authorised reference sets."""
    if (
        not isinstance(ids, list)
        or not 2 <= len(ids) <= ITEMS
        or any(type(i) is not int or i not in inv.rows for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise Problem("请选择 2 至 8 个不同的本群可见知识编号。")
    refs, checked = sources(inv, ids)
    signals = sorted(
        (
            dict(criterion=by, label=LABELS[by], ids=members)
            for by, _, members in _candidates(inv, ids, refs)
            if by != "source"
        ),
        key=lambda s: (s["criterion"], s["ids"]),
    )
    signature = digest(
        [
            _references(ids, refs),
            _references(ids, checked),
            signals,
            [inv.inspect(i) for i in ids],
        ]
    )
    return activity.public(
        dict(
            items=[_item(inv, refs, i) for i in ids],
            signals=signals,
            **_stats(ids, refs),
        )
    ), signature


def note(inv, args, ids, inspected):
    if set(args) - {"outcome", "reason"}:
        raise Problem(
            "请删除额外字段。名单和统计由程序生成，只能提交 "
            '{"tool":"record_comparison","arguments":{"outcome":"separate","reason":"比对理由"}}。'
            "根据实际情况选择 outcome。"
        )
    if (
        set(args) != {"outcome", "reason"}
        or not isinstance(args["outcome"], str)
        or args["outcome"] not in OUTCOMES
        or not isinstance(args["reason"], str)
        or not 1 <= len(args["reason"].strip()) <= 900
    ):
        raise Problem(
            "请用 outcome 记录 separate、duplicate、conflict 或 uncertain，reason 说明具体依据。"
        )
    if not ids or not all(i in inspected for i in ids):
        raise Problem("只可对本次指定且已逐项核对的知识记录比较意见。")
    return dict(
        title=OUTCOMES[args["outcome"]],
        detail=activity.safe_text(args["reason"].strip()),
        comparison=select(inv, ids)[0],
    )
