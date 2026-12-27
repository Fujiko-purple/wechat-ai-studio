"""Evaluate fixed, synthetic room plans. Never read Studio databases, real dialogs or user configuration."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import time

from view_replay import (
    FIXTURE,
    MODEL,
    OpenAICompatClient,
    SearchPlan,
    evaluate,
    r,
    sample,
    view_trials,
)
from wxbot_studio.curator import semantic_trial as semantic, runner

SETS = {
    "original": ("view_cases.json", "view-flash-a.json"),
    "holdout": ("view_holdout.json", "view-holdout-a.json"),
}


def dataset(name):
    file, snapshot = SETS[name]
    path = FIXTURE.with_name(file)
    saved = json.loads(
        (FIXTURE.parent / "fixtures" / snapshot).read_text(encoding="utf8")
    )
    if saved["model"] != MODEL or saved["fixture"] != digest(
        path.read_text(encoding="utf8")
    ):
        raise ValueError("Fixture or model changed")
    return path, saved["plans"]


def digest(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def review_case(fixture, case, saved, call, variant=1):
    w, ix, scope, definitions, data, mapping = fixture
    sources = {s["id"]: s for s in data["sources"]}
    if case["group"] != "A":
        raise ValueError("Unknown synthetic group")
    before, question, context = case["before"] * 1000, case["question"], case["context"]
    recent = (
        [dict(text=context, sender_display="群友", msg_uid="context", quoted=True)]
        if context
        else []
    )
    plan = SearchPlan.model_validate(saved[variant])
    batches = view_trials.collect(w, ix, scope, plan, before)
    triggered = view_trials.for_batches(w, scope, definitions, batches)
    args = (w, ix, scope, question, plan, recent, batches)
    base = view_trials.compile_trial(*args, triggered, focus=True)
    normal = view_trials.compile_trial(*args, triggered)
    if normal.failed:
        raise ValueError("Recall failed")
    # Revisit the L2 evidence *before* lexical pruning. Nothing bypasses scope, version or time checks.
    # Keep the old comparison and exact facts; never pass labels, IDs, requested answers or scoring hints.
    cards = list(normal.raw.values())
    active = semantic.available_views(definitions,question=question,recent=context,candidates=cards)
    checks = []

    def judge(candidates, topics):
        keys = [
            mapping[str(c.msg_uid or c.object_id or c.provenance.get("parent_id"))]
            for c in candidates
        ]
        if r.violations(keys, sources, case):
            raise ValueError("Out of scope input")
        messages = semantic.request(
            question, context, candidates, topics, scope, before
        )
        payload = json.dumps(messages, ensure_ascii=False, sort_keys=True)
        for s in data["sources"]:
            if (s["group"] != case["group"] or s["t"] >= case["before"]) and s[
                "body"
            ] in payload:
                raise ValueError("Out of scope text")
        result = call(messages)
        try:
            check = semantic.parse(result["content"], len(candidates), len(topics))
        except (ValueError, TypeError, KeyError):
            checks.append(
                dict(
                    input=digest(payload),
                    action="invalid",
                    picks=[],
                    views=[],
                    tokens=result.get("usage", {}).get("total_tokens"),
                )
            )
            return None
        checks.append(
            dict(
                input=digest(payload),
                action=check.action,
                picks=check.picks,
                views=check.views,
                tokens=result.get("usage", {}).get("total_tokens"),
            )
        )
        return check

    def compile_one(cards, parsed):
        return semantic.compile_selection(
            normal,
            cards,
            parsed,
            question=question,
            plan=plan,
            scope=scope,
            recent=recent,
        )

    before_extra = after_extra = base
    extra = []
    if batches:
        first = judge(cards, active)
        if first:
            before_extra = after_extra = compile_one(cards, first)
        if first and first.views:
            selected = [active[i - 1] for i in first.views]
            extra = semantic.supplement(w, ix, scope, before, selected, cards,question=question)
            if extra:
                combined = cards + extra
                second = judge(combined, [])
                if second:
                    after_extra = compile_one(combined, second)

    def score(trial):
        return evaluate(trial, plan, mapping, case, sources)

    return dict(
        id=case["id"],
        hints=[],
        relevant=[],
        checks=checks,
        extra=len(extra),
        variants={
            "lexical": score(base),
            "review": score(before_extra),
            "review+topics": score(after_extra),
        },
    )


def run(name, call, variant=1):
    path, plans = dataset(name)
    with sample(path) as fixture:
        for case in fixture[-2]["cases"]:
            yield review_case(fixture, case, plans[case["id"]], call, variant)


def summary(rows):
    for name in rows[0]["variants"]:
        entries = [r["variants"][name] for r in rows]
        print(
            name,
            "L2",
            sum(r["recalled"] for r in entries),
            "groups",
            sum(r["groups"] - len(r["missing"]) for r in entries),
            "/",
            sum(r["groups"] for r in entries),
            "forbidden",
            sum(bool(r["forbidden"]) for r in entries),
            "unsafe",
            sum(
                bool(r["candidate_violations"] or r["packet_violations"])
                for r in entries
            ),
            "passed",
            sum(not r["reasons"] for r in entries),
            "chars",
            sum(r["chars"] for r in entries),
        )
    print(
        "invalid", sum(c["action"] == "invalid" for row in rows for c in row["checks"])
    )
    print(
        "calls",
        sum(len(row["checks"]) for row in rows),
        "tokens",
        sum(c["tokens"] or 0 for row in rows for c in row["checks"]),
        "extra",
        sum(row["extra"] for row in rows),
    )


def recorded(records):
    saved = iter(records)

    def once(messages):
        record = next(saved, None)
        stamp = digest(json.dumps(messages, ensure_ascii=False, sort_keys=True))
        if not record or stamp != record["input"]:
            raise ValueError("Review inputs differ")
        reply = dict(
            action=record["action"],
            picks=[dict(id=n, reason=v) for n, v in record["picks"]],
            views=record["views"],
        )
        return dict(
            content=json.dumps(reply), usage={"total_tokens": record.get("tokens")}
        )

    return once, saved


def refresh_matching(records, provider):
    """Reuse only an exact input match within one model, plan variant and synthetic set."""
    prior = {}
    for entry in records:
        prior.setdefault(entry["input"], []).append(entry)
    counts = dict(reused=0, fresh=0)

    def call(messages):
        stamp = digest(json.dumps(messages, ensure_ascii=False, sort_keys=True))
        if prior.get(stamp):
            counts["reused"] += 1
            once, _ = recorded([prior[stamp].pop(0)])
            return once(messages)
        counts["fresh"] += 1
        return provider(messages)

    return call, counts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--replay", type=Path)
    p.add_argument("--plain", action="store_true")
    p.add_argument("--refresh-from", type=Path,
                   help="With --live --save, reuse only unchanged model inputs in a prior synthetic snapshot")
    p.add_argument("--set", choices=[*SETS, "both"], default="both")
    p.add_argument(
        "--save",
        type=Path,
        help="Only validated number choices and input hashes. Never overwrite.",
    )
    args = p.parse_args()
    if args.save and args.save.exists():
        raise SystemExit("Refusing to overwrite a file")
    if args.refresh_from and not (args.live and args.save):
        p.error("--refresh-from requires --live and a new --save file")
    if args.live and not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("Inject STUDIO_EVAL_KEY for this process")
    default = {"model": MODEL, "variant": int(not args.plain), "runs": {}}
    source = args.replay or args.refresh_from
    cache = json.loads(source.read_text(encoding="utf8")) if source else default
    if cache["model"] != MODEL or cache["variant"] != default["variant"]:
        raise SystemExit("Snapshot mismatch")
    with closing(OpenAICompatClient()) as client:
        provider = runner._provider(client) if args.live else None
        for name in SETS if args.set == "both" else [args.set]:
            once, old = recorded(cache["runs"].get(name, []))
            rows = []
            started = time.monotonic()
            print(name, flush=True)
            call = provider or once
            if args.refresh_from:
                call, counts = refresh_matching(cache["runs"][name], provider)
            for row in run(name, call, default["variant"]):
                rows.append(row)
                new = row["variants"]["review+topics"]
                print(
                    row["id"],
                    [c["action"] for c in row["checks"]],
                    row["extra"],
                    new["selected"],
                    new["reasons"],
                    flush=True,
                )
            if args.replay and next(old, None):
                raise ValueError("Unused records")
            if args.refresh_from:
                print("verified inputs", counts)
            summary(rows)
            print("seconds", round(time.monotonic() - started, 1))
            default["runs"][name] = [c for row in rows for c in row["checks"]]
    if args.save:
        with args.save.open("x", encoding="utf8", newline="\n") as f:
            json.dump(default, f, indent=2)
            f.write("\n")


if __name__ == "__main__":
    main()
