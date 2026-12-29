"""Read-only, account-and-room scoped browsing. Topic overlap never creates a link."""

from __future__ import annotations

from collections import Counter, defaultdict

from ..curator import semantic_targets, views
from ..curator.manifest import Problem
from ..ontology import semantic_membership as semantic
from . import data_atlas

NEIGHBORS = 10


def _topics(world, scope, heads, query):
    active = [row for row in heads if not row["archived"]]
    configs = [views.normalize(row["definition"]) for row in active]
    published, enabled, incomplete = views.published_members(world, scope, with_decisions=True)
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
                 head["members"] & rows.keys(), semantic=bool(head["decisions"]))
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
    return rows, found, topics, membership, enabled, incomplete, published


def _ordinary(row):
    return row["local"] and row["kind"] in semantic.FIELDS


def _connections(cid, published):
    """Outgoing and incoming links always name both ends. Unverified revisions never inherit a link."""
    result = []
    for src, head in published.items():
        for link in head["connections"]:
            dst = link["class_id"]
            if cid not in (src, dst):
                continue
            valid = dst in published and published[dst]["version"] == link["version"]
            if not valid and src != cid:
                continue
            result.append(dict(source=f"class:{src}", target=f"class:{dst}" if valid else None,
                               predicate=semantic.clean(link["predicate"]), reason=semantic.clean(link["reason"]),
                               stale=not valid))
    return result


def _topic_detail(topic, published, rows):
    if not topic.startswith("class:"):
        return None, {}
    cid = int(topic[6:])
    head = published[cid]
    detail = dict(connections=_connections(cid, published),
                  include_when=semantic.clean(head["include_when"]), exclude_when=semantic.clean(head["exclude_when"]))
    states = {}
    if head["decisions"]:
        for oid, row in rows.items():
            if _ordinary(row):
                decision = head["decisions"].get(oid)
                states[oid] = ("changed" if oid in head.get("stale_decisions", ()) else
                               semantic.state([decision] if decision else None, int(row["version"][1:])))
        detail["counts"] = dict(Counter(states.values()))
    return detail, states


def prepare_exploration(world, scope, body):
    """Resolve an editable handoff. URL values are never instructions or a grant of access."""
    return semantic_targets.describe(world, scope, body.get("ids", []), body.get("class_id"))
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
    bucket = body.get("bucket", "included")
    focus = body.get("focus")
    if (type(page) is not int or page < 1 or not isinstance(query, str) or len(query) > 200
            or not isinstance(topic, str) or len(topic) > 200
            or not isinstance(intersection, str) or len(intersection) > 200
            or intersection and (not topic or topic == intersection)
            or focus is not None and (type(focus) is not int or not 0 < focus < 2**53)):
        raise Problem("请检查关键词、分类、页码和知识编号。")
    rows, found, topics, membership, enabled, incomplete, published = _topics(world, scope, heads, query)
    if focus is not None and focus not in rows:
        raise Problem("本群没有可查看的该条知识。", 404)
    overlaps = _overlaps(topic, topics, membership) if topic else []
    context, states = _topic_detail(topic, published, rows)
    if bucket != "included":
        if (not context or "counts" not in context or intersection
                or bucket not in ("unseen", "excluded", "defer", "changed")):
            raise Problem("请选择本群可用的语义分类和核对范围。")
        found = [oid for oid in found if states.get(oid) == bucket]
    elif topic:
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
            kind=views.KINDS.get(row["kind"], "知识"), kind_key=row["kind"], local=row["local"],
            topics=membership[oid], source_count=row["sources"], state=states.get(oid),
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
            judgments=[dict(key=f"class:{cid}", name=head["name"],
                            **semantic.review_decision(world, scope, head["decisions"][focus]))
                       for cid, head in published.items() if focus in head["decisions"] and _ordinary(rows[focus])],
            sources=quotes, source_href="#library-sources",
            sources_truncated=detail["source_count"] > len(quotes),
            relations=relations, relations_truncated=capped or len(neighbors) > len(relations),
        )
    return dict(all_count=len(rows), total=len(found), page=page, pages=pages, topics=topics,
                overlaps=overlaps, context=context, items=[item(oid) for oid in selected], detail=detail,
                relations_truncated=capped, classification_search_enabled=enabled, classification_truncated=incomplete)
