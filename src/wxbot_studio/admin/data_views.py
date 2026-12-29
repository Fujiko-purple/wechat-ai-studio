"""Read-only, account-and-room scoped browsing. Topic overlap never creates a link."""

from __future__ import annotations

from collections import Counter, defaultdict

from ..curator import views
from ..curator.manifest import Problem
from . import data_atlas

NEIGHBORS = 10


def _topics(world, scope, heads, query):
    active = [row for row in heads if not row["archived"]]
    configs = [views.normalize(row["definition"]) for row in active]
    published, enabled, incomplete = views.published_members(world, scope)
    rows, found, groups = views.browse_groups(world, scope, configs, published, query=query)
    topics = []
    membership = defaultdict(list)

    def register(key, kind, name, description, version, ids, **extra):
        topics.append(dict(key=key, kind=kind, name=name, description=description[:120],
                           version=version, count=len(ids), **extra))
        for oid in ids:
            membership[oid].append(key)

    for cid, head in published.items():
        register(f"class:{cid}", "class", head["name"], head["description"], head["version"],
                 head["members"] & rows.keys())
    for view, config, matches in zip(active, configs, groups, strict=True):
        source = config.get("membership_source")
        if source:
            # A linked view is a presentation of the class, never an independent rule match.
            if source["class_id"] not in published:
                continue
        elif not any(config["match"].values()):
            continue  # An unrestricted layout adds no classification information.
        register("view:" + view["key"], "view", config["name"], config["description"], view["version"],
                 [row["id"] for row in matches], follows=f"class:{source['class_id']}" if source else None)
    return rows, found, topics, membership, enabled, incomplete


def _overlaps(topic, topics, membership):
    """Count each visible object once per peer. Linked layouts represent their formal class."""
    canonical = {t["key"]: t.get("follows") or t["key"] for t in topics}
    if topic not in canonical:
        raise Problem("此分类已停用或在当前群不可用，请重新选择。", 404)
    counts = Counter()
    for keys in membership.values():
        if topic in keys:
            counts.update({canonical[k] for k in keys} - {canonical[topic]})
    return [dict(key=key, count=counts[key]) for key in sorted(counts, key=lambda k: (-counts[k], k))[:8]]


def library(world, scope, heads, body):
    page = body.get("page", 1)
    query, topic = body.get("query", ""), body.get("topic", "")
    intersection = body.get("intersection", "")
    focus = body.get("focus")
    if (type(page) is not int or page < 1 or not isinstance(query, str) or len(query) > 200
            or not isinstance(topic, str) or len(topic) > 200
            or not isinstance(intersection, str) or len(intersection) > 200
            or intersection and (not topic or topic == intersection)
            or focus is not None and (type(focus) is not int or not 0 < focus < 2**53)):
        raise Problem("请检查关键词、分类、页码和知识编号。")
    rows, found, topics, membership, enabled, incomplete = _topics(world, scope, heads, query)
    if focus is not None and focus not in rows:
        raise Problem("本群没有可查看的该条知识。", 404)
    overlaps = _overlaps(topic, topics, membership) if topic else []
    if topic:
        found = [oid for oid in found if topic in membership.get(oid, ())]
    if intersection:
        if not any(t["key"] == intersection and not t.get("follows") for t in topics):
            raise Problem("第二个分组已停用或在当前群不可用。", 404)
        found = [oid for oid in found if intersection in membership.get(oid, ())]
    found.sort(key=lambda oid: (rows[oid]["updated"], oid), reverse=True)
    pages = max(1, (len(found) + views.PAGE_SIZE - 1) // views.PAGE_SIZE)
    page = min(page, pages)
    selected = found[(page - 1) * views.PAGE_SIZE:page * views.PAGE_SIZE]
    edges, adjacent, capped = data_atlas._relations(world, scope, rows)

    def item(oid):
        row = rows[oid]
        return dict(
            id=oid, title=row["name"][:120], href=row["href"], summary=row["summary"],
            updated=row["updated"], scope=row["scope"], category=row["category"][:80],
            domain=row["domain"][:80], author=row["author"][:80], version=row["version"],
            kind=views.KINDS.get(row["kind"], "知识"), kind_key=row["kind"],
            topics=membership[oid], source_count=row["sources"],
            relation_count=len(adjacent[oid]),
        )

    detail = None
    if focus is not None:
        detail = item(focus)
        quotes = data_atlas._sources(world, scope, [focus])[focus]
        neighbors = sorted(adjacent[focus], key=lambda oid: (rows[oid]["name"], oid))
        relations = []
        for oid in neighbors[:NEIGHBORS]:
            target = rows[oid]
            outward, inward = edges.get((focus, oid)), edges.get((oid, focus))
            relations.append(dict(
                id=oid, title=target["name"][:120], href=target["href"],
                direction="out" if outward else "in", labels=sorted(outward or inward),
                reverse_labels=sorted(inward) if outward and inward else [],
            ))
        detail.update(
            sources=quotes, source_href="#library-sources",
            sources_truncated=detail["source_count"] > len(quotes),
            relations=relations, relations_truncated=capped or len(neighbors) > len(relations),
        )
    return dict(all_count=len(rows), total=len(found), page=page, pages=pages, topics=topics,
                overlaps=overlaps, items=[item(oid) for oid in selected], detail=detail,
                relations_truncated=capped, classification_search_enabled=enabled, classification_truncated=incomplete)
