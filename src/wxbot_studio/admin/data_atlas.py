"""只读知识地图。完整集合先验权限和规则，浏览器只接收当前窗口及其直接来源。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
import unicodedata

from ..curator import view_store, views
from ..curator.manifest import Problem
from ..ontology.relation_changes import parse_note

PAGE = 12
SOURCES = 4
MAX_EDGES = 20000
_EDGES = {
    "appears_in": "出现于",
    "related_to": "相关",
    "origin_of": "来源",
    "belongs_to": "属于",
    "mentions": "提及",
    "author": "作者",
}
_LOCAL = timezone(timedelta(hours=8))


def _date(ts):
    try:
        return datetime.fromtimestamp(ts / 1000, _LOCAL).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError, OverflowError):
        return "日期未记录"


def _sources(world, scope, ids):
    """先选原消息标识与时间，再仅取本页限量原文。多种关联角色只算一条原消息。"""
    result = defaultdict(list)
    if not ids:
        return result
    marks = ",".join("?" for _ in ids)
    rows = world.execute(
        f"""
        WITH refs AS (
          SELECT DISTINCT os.object_id, m.msg_uid, m.ts_ms
          FROM object_sources os JOIN objects o ON o.id=os.object_id
          JOIN messages m ON m.msg_uid=os.msg_uid AND m.group_scope_id=?
          WHERE os.object_id IN ({marks}) AND o.status='active'
            AND (o.scope_id IN (?,?) OR (o.scope_id=? AND os.sharing_approved=1))
            AND length(trim(m.content))>0
        ), ranked AS (
          SELECT *, ROW_NUMBER() OVER(PARTITION BY object_id ORDER BY ts_ms DESC,msg_uid) AS rn,
                 COUNT(*) OVER(PARTITION BY object_id) AS n FROM refs
        )
        SELECT r.object_id,r.n,r.ts_ms,substr(m.sender_name,1,60),substr(m.content,1,321)
        FROM ranked r JOIN messages m ON m.msg_uid=r.msg_uid WHERE r.rn<=?
        ORDER BY r.object_id,r.rn DESC""",
        (
            scope.group_scope_id,
            *ids,
            scope.group_scope_id,
            scope.account_scope_id,
            scope.global_scope_id,
            SOURCES,
        ),
    )
    for oid, total, ts, by, text in rows:
        result[oid].append(
            dict(
                by=by or "群成员",
                date=_date(ts),
                text=text[:320],
                state="原话节选" if len(text) > 320 else "原话",
                total=total,
            )
        )
    return result


def _sourced(world, scope, rows):
    """Count the same non-empty, authorized messages as _sources, without reading their text."""
    return {
        oid for (oid,) in world.execute(
            """
            SELECT DISTINCT os.object_id
            FROM object_sources os JOIN objects o ON o.id=os.object_id
            JOIN messages m ON m.msg_uid=os.msg_uid AND m.group_scope_id=:room
            WHERE o.status='active' AND length(trim(m.content))>0
              AND (o.scope_id IN (:room,:account) OR (o.scope_id=:shared AND os.sharing_approved=1))
            """,
            dict(room=scope.group_scope_id, account=scope.account_scope_id, shared=scope.global_scope_id),
        ) if oid in rows
    }


def _relations(world, scope, ids):
    """只使用正式关系及已存在的父作品、作者。主题共现不建立边。"""
    edges, adjacent = {}, defaultdict(set)
    if not ids:
        return edges, adjacent, False
    params = dict(
        group=scope.group_scope_id,
        account=scope.account_scope_id,
        shared=scope.global_scope_id,
        cap=MAX_EDGES + 1,
    )
    rows = world.execute(
        """
        SELECT l.src_object_id,l.dst_object_id,l.relation,l.note FROM links l
          JOIN objects o ON o.id=l.src_object_id AND o.scope_id IN (:group,:account,:shared)
          JOIN objects t ON t.id=l.dst_object_id AND t.scope_id IN (:group,:account,:shared)
          WHERE o.status='active' AND t.status='active'
            AND (o.scope_id=t.scope_id OR :shared IN (o.scope_id,t.scope_id))
        UNION ALL SELECT object_id,work_object_id,'belongs_to',NULL FROM chapters
          WHERE scope_id IN (:group,:account,:shared)
        UNION ALL SELECT object_id,author_object_id,'author',NULL FROM works
          WHERE author_object_id IS NOT NULL AND scope_id IN (:group,:account,:shared)
        ORDER BY 1,2,3 LIMIT :cap""",
        params,
    )
    capped = False
    for n, (left, right, kind, note) in enumerate(rows):
        if n >= MAX_EDGES:
            capped = True
            break
        if left in ids and right in ids and left != right and kind in _EDGES:
            edges.setdefault((left, right), set()).add(parse_note(note)["predicate"] or _EDGES[kind])
            adjacent[left].add(right)
            adjacent[right].add(left)
    return edges, adjacent, capped


def _previous(log, bucket, selected, draft):
    if draft is not None:
        refs = draft.get("based_on", [])
        if not isinstance(refs, list) or len(refs) > 3:
            raise Problem("来源视图记录无效，请重新整理。", 409)
        entries = []
        for ref in refs:
            if not isinstance(ref, dict) or type(ref.get("version")) is not int:
                raise Problem("缺少来源视图版本，请重新整理。", 409)
            old = view_store.read(log, bucket, ref.get("key"), ref["version"])
            if old["archived"]:
                raise Problem("来源版本已停用，请重新核对。", 409)
            entries.append(old)
        return entries
    if selected["version"] > 1:
        return [view_store.read(log, bucket, selected["key"], selected["version"] - 1)]
    return []


def _key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _order(ids, rows, neighbors):
    """高连接度与有出处的条目优先，每轮带两条直接相邻的知识，避免一部大作品占满首屏。"""

    def rank(oid):
        return (
            -bool(neighbors.get(oid)),
            -bool(rows[oid]["sources"]),
            -len(neighbors.get(oid, ())),
            oid,
        )

    ordered, remaining = [], set(ids)
    for oid in sorted(ids, key=rank):
        if oid in remaining:
            nearby = sorted(neighbors.get(oid, set()) & remaining, key=rank)[:2]
            ordered.extend([oid, *nearby])
            remaining.difference_update([oid, *nearby])
    return ordered


def _overview_order(groups, ordered):
    """Lead with cross-topic items, cover different themes, then continue in the usual stable order."""
    by_topic=[{r["id"] for r in records} for records in groups]
    remaining=set(ordered)
    frequency=Counter(i for group in by_topic for i in group)
    preference=sorted(ordered,key=lambda i:-frequency[i])
    front=[]
    covered=set()
    for n,topic in enumerate(by_topic):
        if n in covered:
            continue
        pick=next((oid for oid in preference if oid in topic and oid in remaining),None)
        if pick is not None:
            front.append(pick)
            remaining.remove(pick)
            covered.update(i for i,block in enumerate(by_topic) if pick in block)
    return front+[i for i in ordered if i in remaining]


def _window(ids, rows, neighbors, focus, page, *, topics=None):
    if focus is not None:
        if type(focus) is not int or focus not in ids:
            raise Problem("找不到当前范围内的知识。", 404)
        ordered = sorted(neighbors.get(focus, ()), key=lambda oid: (oid not in ids, oid))
        size = PAGE - 1
    else:
        ordered = _order(ids, rows, neighbors)
        if topics:
            ordered=_overview_order(topics,ordered)
        size = PAGE
    pages = max(1, (len(ordered) + size - 1) // size)
    page = min(page, pages)
    selected = ordered[(page - 1) * size : page * size]
    if focus is not None:
        selected.insert(0, focus)
    return page, pages, selected


def _structure(world, scope, ids, catalog, topic_members, topic, lens, adjacent, edges):
    """Facet counts are before pagination. A shared theme alone never creates a relationship."""
    tags = defaultdict(list)
    for entry in catalog:
        if entry["key"] != "unclassified":
            for oid in topic_members[entry["key"]]:
                tags[oid].append(entry["id"])
    sourced = _sourced(world, scope, ids) if ids else set()
    filters = {
        "all": ids,
        "linked": ids.intersection(adjacent),
        "overlap": {oid for oid, values in tags.items() if len(values) > 1},
        "sourced": sourced,
        "missing": ids - sourced,
    }
    within = topic_members[topic] if topic else ids
    counts = {key: len(group & within) for key, group in filters.items()}
    for entry in catalog:
        members = topic_members[entry["key"]] & filters[lens]
        entry["count"] = len(members)
        entry["overlap"] = len(members & filters["overlap"])
    selected = within & filters[lens]
    # Keep the exact set of memberships on each side. Do not multiply a single edge by
    # the cartesian product of its topics or count each relation label as another pair.
    paths = Counter()
    pairs = 0
    for (left, right), labels in edges.items():
        if left not in selected or right not in selected:
            continue
        pairs += 1
        if tags[left] and tags[right] and tags[left] != tags[right]:
            paths[tuple(tags[left]), tuple(tags[right]), "、".join(sorted(labels))] += 1
    return selected, dict(
        lens=lens,
        counts=counts,
        pairs=pairs,
        paths=[
            dict(left=left, right=right, label=label, count=count)
            for (left, right, label), count in paths.most_common(5)
        ],
        pathTotal=len(paths),
    )


def atlas(world, scope, log, bucket, body, *, draft=None, batch=None):
    """一个请求只做一次可见目录扫描，历史差异按当前权限和当前资料重算。"""
    key, page, phase = (
        body.get("key", ""),
        body.get("page", 1),
        body.get("phase", "current"),
    )
    query, focus = body.get("query", ""), body.get("focus")
    topic = body.get("topic", "")
    lens = body.get("lens", "all")
    if (
        not isinstance(key, str)
        or lens not in ("all", "linked", "overlap", "sourced", "missing")
        or not isinstance(topic, str)
        or len(topic) > 200
        or not isinstance(query, str)
        or len(query) > 80
        or type(page) is not int
        or page < 1
        or phase not in ("current", "before", "added", "removed", "kept")
    ):
        raise Problem("请检查视图、关键词、对照范围和页码。")
    active = view_store.active_definitions(log, bucket) if not batch else []
    if batch:
        selected=dict(key="",name="本次试分全部主题",version=0,definition=dict(name="本次试分全部主题"))
    elif draft is not None:
        if key:
            raise Problem("分类建议和已保存的视图需要分别查看。")
        config = views.normalize(draft["view"])
        selected = dict(key="", name=config["name"], version=0, definition=config)
    else:
        if not active and not key:
            return dict(empty=True)
        selected = next((v for v in active if not key or v["key"] == key), None)
        if not selected:
            raise Problem("当前群找不到此视图，或视图已停用。", 404)
    prior = _previous(log, bucket, selected, draft)
    comparison = draft is not None or bool(prior)
    if not comparison and phase != "current":
        raise Problem("该视图暂无可对照版本。")
    # 先保留所选及其明确来源，再列出同群全部有效视图。目录计数和筛选在分页前计算。
    options = [v for v in active if v["key"] != selected["key"]]
    sides = batch or [selected, *prior, *options]
    rules = [views.normalize(v["definition"]) for v in sides]
    # A view can follow a formal class. Its saved match is only a dormant editing draft.
    published = {}
    if any(rule.get("membership_source") for rule in rules):
        published, _, _ = views.published_members(world, scope)
        if not batch and (source := rules[0].get("membership_source")) and source["class_id"] not in published:
            raise Problem("当前群找不到此视图跟随的有效分类。", 404)
    rows, _, groups = views.browse_groups(world, scope, rules, published)
    if any(v["archived"] for v in prior):
        for n, v in enumerate(prior, 1):
            if v["archived"]:
                groups[n] = []
    totals=Counter(r["id"] for records in groups for r in records) if batch else None
    current = set(totals) if batch else {r["id"] for r in groups[0]}
    old = {r["id"] for group in groups[1 : 1 + len(prior)] for r in group}
    subsets = dict(
        current=current,
        before=old,
        added=current - old,
        removed=old - current,
        kept=current & old,
    )
    ids = subsets[phase].copy()
    if term := _key(query):
        ids = {
            oid
            for oid in ids
            if any(
                term in _key(rows[oid][field])
                for field in ("name", "summary", "author", "aliases")
            )
        }
    broad = {
        "t" + str(i) for i, rule in enumerate(rules)
        if not rule.get("membership_source") and not any(rule["match"].values())
    }
    catalog, topic_members = [], {}
    specific = set()
    for i, (view, records) in enumerate(zip(sides, groups)):
        tid = "t" + str(i)
        if (source := rules[i].get("membership_source")) and source["class_id"] not in published:
            continue
        if tid in broad or (0 < i <= len(prior) and phase not in ("before", "removed")):
            continue
        members = {row["id"] for row in records} & ids
        specific.update(members)
        name = view["definition"]["name"]
        if 0 < i <= len(prior):
            name += f" · 原 v{view['version']}"
        stable = f"view:{view['key']}" if view.get("key") else f"draft:{i}"
        if 0 < i <= len(prior):
            stable += f":{view['version']}"
        topic_members[stable] = members
        catalog.append(dict(id=tid, key=stable, name=name,
                            description=view["definition"]["description"][:120], count=len(members)))
    unclassified = ids - specific
    topic_members["unclassified"] = unclassified
    if unclassified or topic == "unclassified":
        catalog.append(dict(id="unclassified", key="unclassified", name="尚未归入具体主题",
                            description="可交给知识管家核对内容、补充主题或保留原样。", count=len(unclassified)))
    if topic and topic not in topic_members:
        raise Problem("当前范围找不到这个主题，请重新选择。", 404)
    active_topic = next((entry["id"] for entry in catalog if entry["key"] == topic), "")
    edges, adjacent, capped = _relations(world, scope, rows if ids else {})
    ids, structure = _structure(world, scope, ids, catalog, topic_members, topic, lens, adjacent, edges)
    page, pages, selected_ids = _window(ids, rows, adjacent, focus, page,topics=groups if batch else None)
    visible = set(selected_ids)
    sources = _sources(world, scope, selected_ids)
    # The visible catalog already validates chapter and parent access. Display only parents in it.
    parents = {}
    if selected_ids:
        marks = ",".join("?" for _ in selected_ids)
        for child, parent in world.execute(
            f"SELECT object_id,work_object_id FROM chapters WHERE object_id IN ({marks})",
            selected_ids,
        ):
            if parent in rows:
                parents[child] = dict(oid=parent, title=rows[parent]["name"][:120], href=rows[parent]["href"])
    memberships = defaultdict(list)
    topics = []
    for i, (v, records) in enumerate(zip(sides, groups)):
        members = {r["id"] for r in records} & visible
        if not members or (0 < i <= len(prior) and phase not in ("before", "removed")):
            continue
        name = v["definition"]["name"]
        if 0 < i <= len(prior):
            name += f" · 原 v{v['version']}"
        if i == 0 and draft is not None:
            name += " · 草案"
        tid = "t" + str(i)
        topics.append(
            dict(id=tid, name=name, description=v["definition"]["description"][:120])
        )
        for oid in members:
            memberships[oid].append(tid)

    # 不把无条件的“全部”作为所有条目的首要主题。只有命中其他规则的条目才跳过它。
    for oid, tags in memberships.items():
        specific = [tag for tag in tags if tag not in broad]
        memberships[oid] = specific or (["unclassified"] if oid in unclassified else tags[:1])
    used = {t for tags in memberships.values() for t in tags}
    topics = [t for t in topics if t["id"] in used]
    if any("unclassified" in tags for tags in memberships.values()):
        topics.append(dict(id="unclassified", name="尚未归入具体主题",
                           description="可交给知识管家核对内容、补充主题或保留原样。"))
    if visible - memberships.keys():
        topics.append(
            dict(
                id="related",
                name="其他关联材料",
                description="与当前知识直接相关，未归入本页展示的主题。",
            )
        )
    items = []
    for oid in selected_ids:
        row = rows[oid]
        quotes = sources[oid]
        delta = "移出" if oid not in current else "新增" if oid not in old else "保留"
        items.append(
            dict(
                id=f"n{oid}",
                oid=oid,
                title=row["name"][:120],
                href=row["href"],
                parent=parents.get(oid),
                summary=row["summary"],
                kind=views.KINDS.get(row["kind"], "知识"),
                version=row["version"],
                status="有来源" if quotes else "暂无来源",
                topics=memberships[oid] or ["related"],
                sources=quotes,
                sourceTotal=quotes[0]["total"] if quotes else 0,
                degree=len(adjacent[oid]),
                withinDegree=len(adjacent[oid] & ids),
                within=oid in ids,
                change=(
                    "范围外关联" if oid not in ids else delta if comparison else ""
                ),
            )
        )
    links = [
        {"from": f"n{left}", "to": f"n{right}", "label": "、".join(sorted(labels))}
        for (left, right), labels in edges.items()
        if left in visible and right in visible
    ]
    return dict(
        key=selected["key"],
        name=selected["name"],
        version=selected["version"],
        draft=draft is not None or bool(batch),
        **(dict(batch=dict(themes=len(batch),overlap=sum(n>1 for n in totals.values()))) if batch else {}),
        comparison=comparison,
        basis=[
            dict(
                name=v["definition"]["name"],
                version=v["version"],
                archived=v["archived"],
            )
            for v in prior
        ],
        counts={name: len(group) for name, group in subsets.items()},
        phase=phase,
        total=len(ids),
        focus=(dict(oid=focus, title=rows[focus]["name"], neighbors=len(adjacent[focus]),
                    within=len(adjacent[focus] & ids))
               if focus is not None else None),
        page=page,
        pages=pages,
        topics=topics,
        catalog=catalog,
        activeTopic=active_topic,
        structure=structure,
        scope=dict(account=scope.account_scope_id, room=scope.group_scope_id),
        items=items,
        links=links,
        otherThemes=0,
        relationLimit=MAX_EDGES if capped else None,
    )
