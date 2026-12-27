"""Read-only, local target selection test. Never print questions, object IDs or text."""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.curator import manifest, trials
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.search import indexer, tokenizer
from wxbot_studio.storage import db


def sample(world, before, candidate, scope, count):
    allowed = set(scope.readable_ids())
    versions = {
        (row[0], row[1])
        for row in before.execute(
            "SELECT DISTINCT parent_id,source_version FROM chunks WHERE parent_type='object'"
        )
    }
    pool = {"changed": [], "unchanged": []}
    for obj in indexer.list_objects(world):
        if obj["scope_id"] not in allowed:
            continue
        if (
            obj["object_type"] == "chapter"
            and not world.execute(
                "SELECT 1 FROM objects WHERE id=? AND status='active' AND scope_id IN (?,?,?)",
                (obj["work_object_id"], *allowed),
            ).fetchone()
        ):
            continue
        oid = obj["object_id"]
        body = indexer.compose_object_text(obj["object_type"], obj)[1]
        pos = max(0, (len(body) - 18) // 2)
        text = body[pos : pos + 18].strip()
        if len(tokenizer.tokens(text)) < 6:
            continue
        group = (
            "unchanged" if (str(oid), obj["source_version"]) in versions else "changed"
        )
        pool[group].append(
            (sha256(str(oid).encode()).digest(), oid, text, obj["object_type"])
        )
    clock = int(time.time() * 1000)
    report = {}
    for group, items in pool.items():
        metrics = Counter(before=0, after=0, regressions=0, gains=0, n=0, errors=0)
        for _, oid, text, kind in sorted(items)[:count]:
            try:
                probes = [
                    trials._probe(
                        world,
                        index,
                        scope,
                        text,
                        clock,
                        oid,
                        (),
                        False,
                        locate_literal=False,
                    )
                    for index in (before, candidate)
                ]
                hits = [bool(p[1]) for p in probes]
                if not hits[1]:
                    metrics["missed_" + kind] += 1
                    metrics[
                        "lost_after_recall" if probes[1][0] else "not_recalled"
                    ] += 1
                    metrics["shared_quote"] += (
                        sum(record[2] == text for record in items) > 1
                    )
            except trials._Unavailable:
                metrics["errors"] += 1
                continue
            metrics.update(
                before=int(hits[0]),
                after=int(hits[1]),
                n=1,
                gains=int(not hits[0] and hits[1]),
                regressions=int(hits[0] and not hits[1]),
            )
        report[group] = dict(metrics)
    return report


def passages(world, index, scope, count):
    """Compare one immutable index with and without field localization. No labels in either request."""
    groups = Counter()
    clock = int(time.time() * 1000)
    for obj in indexer.list_objects(world):
        if obj["scope_id"] not in scope.readable_ids():
            continue
        body = indexer.compose_object_text(obj["object_type"], obj)[1]
        start = max(0, (len(body) - 18) // 2)
        question = body[start : start + 18].strip()
        if len(tokenizer.tokens(question)) < 6:
            continue
        plan = SearchPlan(intent="local", standalone_query=question)

        def attempt(enabled):
            req = RecallRequest(
                plan,
                scope,
                scope.group_scope_id,
                before_ms=clock,
                locate_literal=enabled,
            )
            recall = run_recall(req, world=world, index=index)
            if any(
                recall.notes.get(k)
                for k in ("channel_error", "source_check_error", "fatal")
            ):
                raise trials._Unavailable("Unverified results")
            packet = compile_context(
                CompileInput(
                    question=question,
                    plan=plan,
                    scope_set=scope,
                    candidates=recall.candidates,
                )
            )
            included = {
                item.provenance.get("identity"): item.content for item in packet.items
            }
            rows = [c for c in recall.candidates if c.identity in included]
            target = [
                c
                for c in rows
                if str(c.provenance.get("parent_id", c.object_id))
                == str(obj["object_id"])
            ]

            def contains(c):
                # The compiler strips boundary whitespace. Require the actual packet to include the
                # snippet body, then test inside that body alone, never the generated header.
                value = c.snippet.strip()
                return bool(
                    value
                    and value in included[c.identity]
                    and " ".join(question.split()) in " ".join(value.split())
                )

            return dict(
                object=bool(target),
                phrase=any(map(contains, rows)),
                same=any(map(contains, target)),
                verbatim=any(question in c.snippet and contains(c) for c in rows),
                sources=recall.notes.get("literal_sources", 0),
            )

        try:
            before, after = attempt(False), attempt(True)
        except trials._Unavailable:
            groups.update(errors=1)
            continue
        groups.update(n=1, multiple=int(after["sources"] > 1))
        for field in ("object", "phrase", "same", "verbatim"):
            groups[field + "_old"] += int(before[field])
            groups[field + "_new"] += int(after[field])
            groups[field + "_lost"] += int(before[field] and not after[field])
        if groups["n"] >= count:
            break
    return dict(groups)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", required=True, type=Path)
    p.add_argument("--candidate", required=True, type=Path)
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--group", type=int, required=True)
    p.add_argument("--count", type=int, default=40)
    p.add_argument(
        "--passages",
        action="store_true",
        help="同一副本对照原字段定位，计分只读编译入选的片段正文",
    )
    args = p.parse_args()
    if not 1 <= args.count <= 1000:
        p.error("每组抽样数为 1 到 1000。")
    if args.passages:
        with (
            closing(db.connect(args.data_dir / "world.db", readonly=True)) as world,
            closing(db.connect(args.candidate, readonly=True)) as index,
        ):
            world.execute("BEGIN")
            index.execute("BEGIN")
            result = passages(
                world,
                index,
                manifest.authorize(world, args.account, args.group),
                args.count,
            )
            print(json.dumps(result, sort_keys=True))
            return int(bool(result.get("errors")))
    with (
        closing(db.connect(args.data_dir / "world.db", readonly=True)) as world,
        closing(db.connect(args.data_dir / "index.db", readonly=True)) as before,
        closing(db.connect(args.candidate, readonly=True)) as after,
    ):
        for conn in (world, before, after):
            conn.execute("BEGIN")
        scope = manifest.authorize(world, args.account, args.group)
        result = sample(world, before, after, scope, args.count)
        print(json.dumps(result, sort_keys=True))
        return int(any(r["errors"] for r in result.values()))


if __name__ == "__main__":
    raise SystemExit(main())
