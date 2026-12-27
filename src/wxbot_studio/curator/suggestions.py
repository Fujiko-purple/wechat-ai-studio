"""Read-only projections of finished classification jobs. Drafts never activate a view."""

from __future__ import annotations

from collections import Counter, defaultdict

from ..storage import worklog
from . import activity, discovery, view_checks, views
from . import comparison as compare
from .manifest import Problem, source, source_stamp
from .inventory import Inventory
from .workspace import binding

PAGE = 10
_DONE = "status IN ('completed','partial')"
_HAS_CLASSES = """(json_array_length(result,'$.classes')>0 OR
                   json_type(spec,'$.discover')='object')"""


def revision(log, bucket):
    """Only a scoped change token travels to the browser. Avoid reading task bodies on idle polls."""
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            return 0, 0
        return tuple(
            conn.execute(
                f"SELECT count(*),coalesce(max(rowid),0) FROM jobs WHERE bucket=? AND {_DONE}",
                (bucket,),
            ).fetchone()
        )


def has_drafts(log, bucket):
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            return False
        return (
            conn.execute(
                f"SELECT 1 FROM jobs WHERE bucket=? AND {_DONE} AND {_HAS_CLASSES} LIMIT 1",
                (bucket,),
            ).fetchone()
            is not None
        )


def _ready(row):
    if row["status"] not in ("completed", "partial"):
        raise Problem("请等待这次整理结束，再查看分类建议。", 409)


def _validated(world, scope, item, versions):
    for uid in item.get("evidence", ()):
        stamp = item.get("references", {}).get(uid, [])
        message = source(world, scope.group_scope_id, uid)
        if not stamp or not message or source_stamp(message) != stamp[0]:
            raise Problem("分类依据已变化，请先重新核对建议。", 409)
    fallback = item.get("view") or {
        "name": item["name"][:48],
        "description": item["definition"][:500],
        "match": {"any": [item["name"][:48]]},
    }
    config = views.normalize(fallback)
    rules = config["match"]
    refs = set(rules["include"] + rules["exclude"])
    refs.update(view_checks.cases(view_checks.from_draft(item)))
    if refs - versions.keys():
        raise Problem("分类引用的条目已不可见，请重新核对。", 409)
    if item.get("method") == "discovery":
        stored = item.get("member_versions", {})
        if not rules["include"] or any(
            stored.get(str(i)) != versions[i][1] for i in rules["include"]
        ):
            raise Problem("按内容试分的原条目已变化，请重新整理。", 409)
    return dict(item, view=config)


def get(log, bucket, run_id, index, world, scope):
    row = log.get(bucket, run_id)
    _ready(row)
    if type(index) is not int or not 0 <= index < len(row["classes"]):
        raise Problem("当前任务没有这份分类建议。", 404)
    if binding(world, scope) != bucket:
        raise Problem("账号或群已变化。", 403)
    view_checks.verify_task(world, scope, row)
    return _validated(
        world, scope, row["classes"][index], views.visible_versions(world, scope)
    )


def definitions(log, bucket, run_id, world, scope):
    """A batch is a temporary set of peer definitions, never an enabled or merged view."""
    row = log.get(bucket, run_id)
    _ready(row)
    if binding(world, scope) != bucket:
        raise Problem("账号或群已变化。", 403)
    if not row["classes"]:
        raise Problem("这次整理没有可用的主题草稿。", 409)
    view_checks.verify_task(world, scope, row)
    versions = views.visible_versions(world, scope)
    defs = []
    for i, item in enumerate(row["classes"]):
        current = _validated(world, scope, item, versions)["view"]
        defs.append(
            dict(
                key="draft-" + str(i),
                name=current["name"],
                version=0,
                definition=current,
            )
        )
    return defs


def _summary(row):
    report = next((f["discovery"] for f in row["findings"] if "discovery" in f), None)
    if not report:
        return None
    diff = report.get("contrast") or discovery.contrast(report["rows"])
    counts = Counter(c["outcome"] for c in report.get("checks", []))
    basis = report.get("basis")
    return dict(
        basis=dict(
            run=basis["run"],
            reused=basis["reused"],
            added=len(basis["new_ids"]),
            fill=bool(basis.get("fill")),
            added_themes=basis.get("added_themes", []),
            unassigned=basis["unassigned"],
            disagree=basis["disagree"],
        )
        if basis
        else None,
        guided=report["guided"],
        total=len(report["rows"]),
        assigned=report["assigned"],
        multiple=report["multiple"],
        disagree=report["disagree"],
        empty=report["empty"],
        together=diff["together"],
        apart=diff["apart"],
        labels=diff["labels"],
        checks=dict(counts),
        sources=_labels(row["discover"]["match"]),
    )


def _labels(match):
    return [
        *match.get("domains", []),
        *match.get("categories", []),
        *match.get("any", []),
        *match.get("all", []),
    ][:8]


def _jobs(log, bucket, before, focus):
    if any(not isinstance(key, str) or len(key) > 80 for key in (before, focus)):
        raise Problem("翻页位置无效。")
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            if focus or before:
                raise Problem("找不到本群的试分记录。", 404)
            return [], "", ""
        conn.execute("BEGIN")
        if focus:
            # Resolve the current page of a stable link, even after newer jobs push it back.
            inside = f"bucket=? AND {_DONE} AND {_HAS_CLASSES}"
            selected = conn.execute(
                f"SELECT rowid FROM jobs WHERE {inside} AND id=?", (bucket, focus)
            ).fetchone()
            if not selected:
                raise Problem("找不到本群的试分记录。", 404)
            newer = conn.execute(
                f"SELECT count(*) FROM jobs WHERE {inside} AND rowid>?",
                (bucket, selected[0]),
            ).fetchone()[0]
            first = newer // PAGE * PAGE
            before = (
                conn.execute(
                    f"SELECT id FROM jobs WHERE {inside} ORDER BY rowid DESC LIMIT 1 OFFSET ?",
                    (bucket, first - 1),
                ).fetchone()[0]
                if first
                else ""
            )

        bound = ""
        args = [bucket]
        if before:
            row = conn.execute(
                "SELECT rowid FROM jobs WHERE bucket=? AND id=?", (bucket, before)
            ).fetchone()
            if not row:
                raise Problem("找不到本群的翻页位置。", 404)
            bound = " AND rowid<?"
            args.append(row[0])
        ids = conn.execute(
            f"""SELECT id FROM jobs WHERE bucket=? AND {_DONE} AND {_HAS_CLASSES}
                               {bound} ORDER BY rowid DESC LIMIT ?""",
            (*args, PAGE + 1),
        ).fetchall()
        more = ids[PAGE - 1][0] if len(ids) > PAGE else ""
        return [log._read(conn, bucket, r[0]) for r in ids[:PAGE]], more, before


def _card(group, index, item):
    config = item["view"]
    stats = (item.get("rule_test") or {}).get("stats", {})
    summary = {
        k: stats[k]
        for k in (
            "checked",
            "passed",
            "missed",
            "false_hits",
            "manual",
            "operator",
            "operator_passed",
            "conflicts",
        )
        if k in stats
    }
    return dict(
        run=group["id"],
        number=index,
        name=config["name"],
        description=config["description"],
        automatic=views.automatic(config["match"]),
        initial=item.get("matches"),
        tests=summary,
        labels=_labels(config["match"]),
        method=item.get("method", "rule"),
    )


def _audits(world, scope, log, bucket, cards):
    # Compare only the newest completed result of a page at the same catalogue revision.
    by_key = {(c["run"], c["number"]): c for c in cards if c["automatic"]}
    if not by_key:
        return
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            return
        ids = list({k[0] for k in by_key})
        placeholders = ",".join("?" for _ in ids)
        audit_ids = conn.execute(
            f"""
            SELECT id FROM jobs WHERE bucket=? AND status='completed'
            AND json_extract(spec,'$.audit_view.run') IN ({placeholders})
            ORDER BY rowid DESC LIMIT 300""",
            (bucket, *ids),
        ).fetchall()
        if not audit_ids:
            return
        signature = Inventory(world, scope).signature()
        seen = set()
        for (job,) in audit_ids:
            row = log._read(conn, bucket, job)
            ref = row["audit_view"]
            key = ref["run"], ref["class"]
            page = ref["page"]
            if key not in by_key or (key, page) in seen:
                continue
            seen.add((key, page))
            card = by_key[key]
            if row.get("signature") != signature:
                card["older_audits"] = True
                continue
            report = next(
                (f["view_audit"] for f in row["findings"] if f.get("view_audit")), None
            )
            if not report:
                continue
            entry = dict(
                job=job,
                page=page,
                pages=report["pages"],
                counts=report["counts"],
                examples=[
                    dict(title=r["item"]["title"][:50], outcome=r["outcome"])
                    for r in report["rows"]
                    if r["outcome"] != "agree"
                ][:3],
            )
            card.setdefault("audits", []).append(entry)


def _probes(world, scope, log, bucket, groups):
    if not groups:
        return
    known = {g["id"]: g for g in groups}
    seen = {}
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            return
        marks = ",".join("?" for _ in known)
        rows = conn.execute(
            "SELECT id,json_extract(spec,'$.probe_topics.run') FROM jobs "
            "WHERE bucket=? AND status='completed' AND "
            f"json_extract(spec,'$.probe_topics.run') IN ({marks}) "
            "ORDER BY rowid DESC LIMIT 180",
            (bucket, *known),
        ).fetchall()
        signature = Inventory(world, scope).signature() if rows else ""
        for job, run in rows:
            row = log._read(conn, bucket, job)
            check = next(
                (f["topic_probe"] for f in row["findings"] if f.get("topic_probe")),
                None,
            )
            if not check:
                continue
            key = run, check["question"], check.get("context", "")
            if key in seen:
                seen[key]["previous"].append(job)
                continue
            if len(known[run].get("probes", [])) >= 6:
                continue
            seen[key] = dict(
                id=job,
                question=check["question"][:96],
                used=check["used"],
                kept=len(check["evidence"]),
                stale=row.get("signature") != signature,
                contextual=bool(check.get("context")),
                previous=[],
            )
            known[run].setdefault("probes", []).append(seen[key])


def gallery(world, scope, log, bucket, before="", focus=""):
    if binding(world, scope) != bucket:
        raise Problem("账号或群已变化。", 403)
    jobs, more, before = _jobs(log, bucket, before, focus)
    versions = views.visible_versions(world, scope)
    groups, defs, cards = [], [], []
    stale = 0
    for row in jobs:
        try:
            view_checks.verify_task(world, scope, row)
        except Problem:
            stale += len(row["classes"])
            continue
        group = dict(
            id=row["id"],
            at=row["created_at"],
            status=row["status"],
            discovery=_summary(row),
            cards=[],
            unavailable=0,
        )
        if group["discovery"]:
            report = next(f["discovery"] for f in row["findings"] if f.get("discovery"))
            changed = sum(
                r["id"] not in versions or versions[r["id"]][1] != r["version"]
                for r in report["rows"]
            )
            if changed:
                group["outdated"] = changed
                # Do not expose out-of-scope IDs, old evidence or the operator's examples.
                # An exact-list view must never turn into a match-all when its last member leaves.
                rules = row["discover"]["match"]
                if not (rules.get("include") or rules.get("exclude")):
                    group["reselect"] = {"match": rules}
        for n, raw in enumerate(row["classes"]):
            try:
                item = _validated(world, scope, raw, versions)
            except (Problem, views.ViewError):
                stale += 1
                group["unavailable"] += 1
                continue
            card = _card(group, n, item)
            group["cards"].append(card)
            cards.append(card)
            defs.append(item["view"])
        if group["cards"] or group["discovery"]:
            groups.append(group)
    if focus and not any(g["id"] == focus for g in groups):
        raise Problem("本批分类所依赖的资料已变化，请重新整理。", 409)
    # Keep the original job accessible when a later trial has filled its gaps, across pages.
    incomplete = {
        g["id"]: g for g in groups if g["discovery"] and g["discovery"]["empty"]
    }
    if incomplete:
        marks = ",".join("?" for _ in incomplete)
        with log.open() as conn:
            for child, parent in conn.execute(
                f"""SELECT id,json_extract(spec,'$.discover.basis') FROM jobs
                    WHERE bucket=? AND status='completed' AND json_extract(spec,'$.discover.fill')=1
                     AND json_extract(spec,'$.discover.basis') IN ({marks}) ORDER BY rowid DESC""",
                (bucket, *incomplete),
            ):
                incomplete[parent].setdefault("child", child)
    _audits(world, scope, log, bucket, cards)
    _probes(world, scope, log, bucket, groups)
    covered = Counter()
    for card, rows in zip(
        cards, views.trial_members(world, scope, defs) if defs else [], strict=True
    ):
        covered.update(r["id"] for r in rows)
        labels = Counter(
            r["domain"] or r["category"] or views.KINDS.get(r["kind"], "资料")
            for r in rows
        )
        card.update(
            count=len(rows),
            distribution=labels.most_common(5),
            samples=[dict(id=r["id"], title=r["name"][:42]) for r in rows[:4]],
        )
    return activity.public(
        dict(
            groups=groups,
            next=more,
            before=before,
            total=len(versions),
            covered=len(covered),
            overlap=sum(n > 1 for n in covered.values()),
            count=len(cards),
            unavailable=stale,
        )
    )


def _name_links(inv, log, bucket, records):
    """Locate exact names or aliases in this batch. An earlier opinion needs exact inputs too."""
    named = defaultdict(set)
    labels = {}
    for row in records:
        oid = row["id"]
        for raw in (inv.rows[oid]["name"], *inv.aliases[oid]):
            key = views._key(raw)
            if 2 <= len(key) <= 80 and key != "未命名" and discovery._clean(key) == key:
                named[key].add(oid)
                labels.setdefault(key, discovery._clean(raw.strip())[:80])
    links = {}
    for key, members in named.items():
        if len(members) < 2:
            continue
        ids = tuple(sorted(members))
        if ids not in links:
            links[ids] = dict(ids=ids, names=[], exact=False)
        if len(links[ids]["names"]) < 3:
            links[ids]["names"].append(labels[key])
        if all(views._key(inv.rows[i]["name"]) == key for i in ids):
            links[ids]["exact"] = True
    if not links:
        return []
    with log.open() as conn:
        if not worklog.exists(conn, "jobs"):
            return list(links.values())
        history = conn.execute(
            """SELECT id FROM jobs WHERE bucket=? AND status='completed'
               AND json_type(spec,'$.compare_ids')='array' ORDER BY rowid DESC LIMIT 240""",
            (bucket,),
        ).fetchall()
        for (key,) in history:
            entry = log._read(conn, bucket, key)
            ids = entry["compare_ids"]
            group = links.get(tuple(sorted(ids)))
            if not group or "opinion" in group:
                continue
            finding = next(
                (f for f in entry.get("findings", []) if "comparison" in f), None
            )
            if not finding:
                continue
            if compare.select(inv, ids)[1] != entry.get("comparison_digest"):
                group["older"] = True
                continue
            group["opinion"] = dict(
                run=key,
                title=discovery._clean(finding["title"]),
                detail=discovery._clean(finding["detail"])[:260],
            )
    return sorted(links.values(), key=lambda x: (not x["exact"], x["ids"]))


def comparison(world, scope, log, bucket, job):
    row = log.get(bucket, job)
    _ready(row)
    if not row.get("discover") or binding(world, scope) != bucket:
        raise Problem("请先选择按内容试分的任务。", 404)
    data = next((f["discovery"] for f in row["findings"] if "discovery" in f), None)
    if not data:
        raise Problem("本批没有完成试分对照。", 409)
    versions = views.visible_versions(world, scope)
    if any(
        r["id"] not in versions or versions[r["id"]][1] != r["version"]
        for r in data["rows"]
    ):
        raise Problem("试分材料有归档、撤权或版本变化，请按当前知识重新整理。", 409)
    # Project old labels only after verifying the completed job. They must never feed
    # discovery, independent review, trial resume payloads or the static evidence compiler.
    inv = Inventory(world, scope)
    sources = inv.rows

    def origin(record):
        oid = record["id"]
        item = sources.get(oid)
        if not item or item["kind"] not in discovery._STATIC:
            raise Problem("本批资料已不可见，请重新选择。", 409)
        return dict(
            domain=discovery._clean(item["domain"]),
            category=discovery._clean(item["category"]),
            kind=views.KINDS.get(item["kind"], "知识"),
        )

    result = dict(data, rows=[dict(r, origin=origin(r)) for r in data["rows"]])
    result["links"] = _name_links(inv, log, bucket, result["rows"])
    result["contrast"] = result.get("contrast") or discovery.contrast(result["rows"])
    return activity.public(
        dict(id=job, at=row["created_at"], options=row["discover"], report=result)
    )


def adjusted(world, scope, log, bucket, job, item, ids):
    """A human can preview a derived list without altering a job or the official catalogue."""
    if (
        item.get("method") != "discovery"
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= discovery.MAX_ROWS
    ):
        raise Problem("按内容试分只能调整为非空的条目清单。")
    if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
        raise Problem("调整清单存在无效或重复的条目。")
    report = comparison(world, scope, log, bucket, job)["report"]
    selected = set(ids)
    ordered = [r["id"] for r in report["rows"] if r["id"] in selected]
    if len(ordered) != len(selected):
        raise Problem("只能选取本次试分范围里的条目。", 403)
    original = set(item["view"]["match"]["include"])
    return dict(item["view"], match=dict(include=ordered)), dict(
        original=len(original),
        added=len(selected - original),
        removed=len(original - selected),
    )
