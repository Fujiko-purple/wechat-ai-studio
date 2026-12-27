"""Re-evaluate an operator's small set of examples without changing membership."""

from __future__ import annotations

from . import activity, views
from .manifest import Problem
from ..ontology.draft_policy import digest

MAX_PER_SIDE = 8


def from_draft(item):
    tests = (item.get("rule_test") or {}).get("tests", [])
    return {
        key: [t["id"] for t in tests if t.get("expected") is expected]
        for key, expected in (("positive", True), ("negative", False))
    }


def cases(raw):
    if not isinstance(raw, dict) or set(raw) - {"positive", "negative"}:
        raise Problem("复查样本只能指定应归入和应排除的编号。")
    cases = {}
    for key in ("positive", "negative"):
        ids = raw.get(key, [])
        if not isinstance(ids, list) or len(ids) > MAX_PER_SIDE:
            raise Problem("复查样本两组各最多 8 条。")
        for oid in ids:
            if type(oid) is not int or not 0 < oid < 2**53 or oid in cases:
                raise Problem("复查样本需使用互不重复的知识编号。")
            cases[oid] = key == "positive"
    return cases


def bind(world, scope, raw, versions):
    """The journal holds only object references, their original versions and intended inclusion."""
    expected_ids = cases(raw)
    if set(expected_ids) - versions.keys():
        raise Problem("样本已归档或不在可见范围，请重新核对。", 409)
    records = []
    for oid, expected in expected_ids.items():
        sid, version, member = versions[oid]
        kind, created = world.execute(
            "SELECT object_type,created_at FROM objects WHERE id=?", (oid,)
        ).fetchone()
        records.append(
            dict(
                id=oid,
                expected=expected,
                version=version,
                member=member,
                identity=digest([sid, kind, created]),
            )
        )
    return records


def task_samples(inventory, raw):
    """Bind operator expectations independently of model-chosen examples."""
    world, scope = inventory.world, inventory.scope
    rows = bind(world, scope, raw, views.visible_versions(world, scope))
    samples = []
    for row in rows:
        item = inventory.item(row["id"])
        samples.append(dict(
            id=row["id"], expected=row["expected"], version=row["version"],
            title=activity.safe_text(item["name"])[:100],
            book=activity.safe_text(item["book"])[:80],
        ))
    return samples, digest([rows, samples])


def verify_task(world, scope, task):
    if not task.get("view_checks"):
        return
    from .inventory import Inventory
    _, stamp = task_samples(Inventory(world, scope), task["view_checks"])
    if stamp != task.get("view_checks_digest"):
        raise Problem("指定的分类样本已经变化，请重新预览。", 409)


def report(world, scope, definition, samples):
    if not samples:
        return None
    current = views.visible_versions(world, scope)
    rules = definition["match"]
    automatic = views.automatic(rules)
    manual = set(rules["include"] + rules["exclude"])
    definitions = [definition, {"name": "当前可见知识"}]
    if manual and automatic:
        definitions.append(dict(definition, match={**rules, "include": [], "exclude": []}))
    selected, visible, *base = views.trial_members(world, scope, definitions)
    selected = {r["id"] for r in selected}
    auto = {r["id"] for r in base[0]} if base else selected
    names = {r["id"]: r["name"] for r in visible}
    tests = []
    for record in samples:
        oid = record["id"]
        if oid not in current or oid not in names:
            continue
        sid, version, member = current[oid]
        kind, created = world.execute(
            "SELECT object_type,created_at FROM objects WHERE id=?", (oid,)
        ).fetchone()
        if digest([sid, kind, created]) != record["identity"]:
            continue
        expected = record["expected"]
        tests.append(
            dict(
                id=oid,
                title=names[oid][:100],
                expected=expected,
                actual=oid in selected,
                manual=oid in manual,
                rule_match=(oid in auto) if automatic else None,
                passed=(oid in selected) == expected if automatic and oid not in manual else None,
                version=version,
                previous=record["version"],
                changed=(version, member) != (record["version"], record["member"]),
            )
        )
    checks = {
        key: [x["id"] for x in tests if x["expected"] is expected]
        for key, expected in (("positive", True), ("negative", False))
    }
    return dict(
        checks=checks,
        tests=tests,
        missing=len(samples) - len(tests),
        changed=sum(r["changed"] for r in tests),
        scored=sum(r["passed"] is not None for r in tests),
        passed=sum(r["passed"] is True for r in tests),
        manual=sum(r["manual"] for r in tests),
        missed=sum(r["expected"] and not r["actual"] for r in tests),
        false_hits=sum(not r["expected"] and r["actual"] for r in tests),
    )
