"""Operator-selected starting points for a catalogue task, never a grant to read messages."""
from __future__ import annotations

from ..ontology import classification_registry as registry, semantic_membership
from .manifest import Problem


def describe(world, scope, ids, cid):
    if (not isinstance(ids, list) or len(ids) > 8 or
            any(type(x) is not int or not 0 < x < 2**53 for x in ids) or len(ids) != len(set(ids))
            or cid is not None and (type(cid) is not int or not 0 < cid < 2**53)):
        raise Problem("请从本群选择至多 8 条不同的知识。")
    items = []
    for oid in ids:
        obj = semantic_membership.current(world, scope, oid)
        if obj is None:
            raise Problem("有条目已不可用，请从本群知识库重新选择。", 404)
        name = obj.get(semantic_membership.FIELDS[obj["object_type"]][-1])
        items.append(dict(id=oid, title=semantic_membership.clean(str(name or "未命名"))[:60], version=obj["version"]))
    topic = None
    if cid is not None:
        try:
            head = registry.get_class(world, cid, scope.account_scope_id, scope.group_scope_id)
        except registry.ClassificationError:
            head = None
        if not head or head["status"] != "active" or not (head.get("definition") or {}).get("semantic"):
            raise Problem("该语义分类已不可用，请重新选择。", 404)
        topic = dict(class_id=cid, name=semantic_membership.clean(head["definition"]["name"]), version=head["head_version"])
    return dict(items=items, topic=topic)


def verify(world, scope, selection):
    actual = describe(world, scope, [x["id"] for x in selection["items"]], selection["class_id"])
    versions = [r["version"] for r in actual["items"]]
    if (versions != [r["version"] for r in selection["items"]] or
            (actual["topic"] or {}).get("version") != selection["class_version"]):
        raise Problem("选中的知识或分类已改版，请重新选择。", 409)
    return actual


def bind(world, scope, spec, raw, prior=None):
    if prior is not None:
        original = prior.get("exploration")
        if raw is not None and raw != original:
            raise Problem("恢复时不能换用另一批知识。", 409)
        raw = original
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"kind", "items", "class_id", "class_version"}:
        raise Problem("请从本群知识库重新选择整理起点。")
    rows, cid, version = raw["items"], raw["class_id"], raw["class_version"]
    if (not isinstance(rows, list) or not rows and cid is None or len(rows) > 8
            or any(not isinstance(r, dict) or set(r) != {"id","version"}
                   or type(r["version"]) is not int or r["version"] < 1 for r in rows)
            or (version is None) != (cid is None) or version is not None and (type(version) is not int or version < 1)):
        raise Problem("请检查每条知识及分类的当前版本。")
    kind = raw["kind"]
    if (kind not in ("semantic", "relation") or cid is not None and kind != "semantic"
            or spec["mode"] != "catalog" or spec.get("semantic_version") != 1 or spec["model"] == "local"
            or any(spec.get(k) for k in ("catalog_sources", "object", "view_checks", "test_target", "compare_ids",
                                         "screen", "audit_view", "archive_ids", "discover", "probe_topics", "source_refs"))):
        raise Problem("所选起点只用于本群现有知识的语义归类与关系发现。")
    actual = verify(world, scope, raw)
    spec["exploration"] = raw
    return actual


def progress(selection, work_items):
    """Count only selected knowledge, and only decisions actually added or revised in this task."""
    ids = {r["id"] for r in selection["items"]}
    covered = set()
    target = selection["class_id"]
    if selection["kind"] == "relation":
        for item in work_items:
            if item["kind"] != "relation":
                continue
            p = item["payload"]
            ends = {p["src_object_id"], p["dst_object_id"]}
            if ids & ends:
                covered |= ids & ends
        return dict(key="selected_relations", label="联系涉及的所选知识", count=len(covered),
                    required=1, missing=int(not covered))
    matched = False
    for item in work_items:
        if not item.get("semantic") or target and item["payload"].get("target_class_id") != target:
            continue
        matched = True
        covered.update(item["semantic"]["changed"])
    if not ids:
        return dict(key="selected_topic", label="指定分类修订", count=int(matched), required=1, missing=int(not matched))
    return dict(key="selected_members", label="逐条核对所选知识", count=len(ids & covered),
                required=len(ids), missing=len(ids-covered))
