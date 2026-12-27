"""Synthetic T1. Always read the checked-in fixture. Never load the Studio databases or configuration."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import tempfile

from model_replay import CFG, MODEL, OpenAICompatClient, SearchPlan, missing_stage, r
from wxbot_studio.context.grounding import L0Input
from wxbot_studio.context.router import route
from wxbot_studio.curator import view_trials
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.pipeline.turn import TurnDeps, _planner_clues

FIXTURE = Path(__file__).with_name("view_cases.json")


@contextmanager
def sample(path=FIXTURE):
    data = json.loads(path.read_text(encoding="utf8"))
    with (
        tempfile.TemporaryDirectory(prefix="studio-views-") as tmp,
        closing(r.connect(Path(tmp) / "world.db")) as w,
        closing(r.connect(Path(tmp) / "index.db")) as ix,
    ):
        mapping = r.seed(w, ix, data["sources"])
        w.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)"
            " VALUES(2,'test','robot','小助手',1,?,?)",
            (r.STAMP, r.STAMP),
        )
        w.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
            " VALUES(2,10,'active',?)",
            (r.STAMP,),
        )
        w.commit()
        for conn in (w, ix):
            conn.execute("PRAGMA query_only=ON")
        scope = authorize(w, 2, 10)
        definitions = [dict(v, version=1) for v in data["views"]]
        yield w, ix, scope, definitions, data, mapping


def inputs(w, ix, scope, definitions, context, question, before):
    """No labels, source IDs, expected classes, sample queries or answers in this interface."""
    recent = (
        [dict(text=context, sender_display="群友", msg_uid="context", quoted=True)]
        if context
        else []
    )
    l0 = L0Input(
        question=question,
        recent=recent,
        group_scope_id=scope.group_scope_id,
        scope_set=scope,
    )
    deps = TurnDeps(
        world=w, index=ix, cfg=CFG, account_scope_id=2, call=None, persona=""
    )
    notes = {}
    clues = _planner_clues(deps, l0, before, "trigger", notes)
    if notes["coarse"] not in ("ok", "empty"):
        raise RuntimeError("Coarse recall failed")
    l0 = replace(l0, clues=clues)
    topics = view_trials.shortlist(
        w,
        scope,
        definitions,
        [("context", context + " " + question)],
        clues={"context": clues},
    )
    hints = []
    for topic in topics:
        c = topic.config
        rule = c["match"]
        hint = dict(
            主题=c["name"],
            说明=c["description"][:100],
            相关词=(rule["all"] + rule["any"])[:5],
            排除词=rule["none"][:3],
        )
        hints.append(
            "[分类线索·只供选择检索词，不是事实] "
            + json.dumps(hint, ensure_ascii=False)
        )
    return l0, replace(l0, clues=clues + tuple(hints)), [t.key for t in topics]


def get_plans(client, first, second):
    def one(l0):
        ans = route(l0, cfg=CFG, call=client.complete)
        if ans.degraded and not ans.usage:
            raise SystemExit("Provider failure: " + ans.reason_code)
        return ans.plan.model_dump(mode="json")

    base = one(first)
    return [base, one(second) if first != second else base]


def evaluate(trial, plan, mapping, case, sources):
    def label(p):
        return mapping[
            str(p.get("msg_uid") or p.get("object_id") or p.get("parent_id"))
        ]

    def labels(items):
        return [
            label(dict(c.provenance, object_id=c.object_id, msg_uid=c.msg_uid))
            for c in items
        ]

    raw = labels(trial.raw.values())
    picked = labels(trial.picked)
    items = [
        (label(i.provenance), i.content)
        for i in trial.packet.items
        if "identity" in i.provenance
    ]
    row = r.score(case, sources, raw, items, {"channel_error": trial.failed})
    row["missing_stages"] = [
        missing_stage(group, bool(plan.local_plans()), raw, picked, row["selected"])
        for group in row["missing"]
    ]
    if plan.needs == () and not plan.need_web:
        if case["expected"] == "skip":
            row["reasons"].remove("unnecessary_search")
        if case["expected"] == "ambiguous" and plan.intent == "clarify":
            row["reasons"].remove("decision_not_implemented")
    if plan.route == "fallback":
        row["reasons"].append("degraded")
    if plan.need_web:
        row["reasons"].append("unexpected_web")
    row["status"] = "unresolved" if row["reasons"] else "pass"
    row["chars"] = sum(len(text) for _, text in items)
    row["picked"] = picked
    row["duplicates"] = len(items) - len(set(items))
    row["recalled"] = sum(
        bool(set(raw).intersection(group)) for group in case["required_any"]
    )
    return row


def replay(fixture, plans, client=None):
    w, ix, scope, definitions, data, mapping = fixture
    sources = {s["id"]: s for s in data["sources"]}
    for case in data["cases"]:
        key, before = case["id"], case["before"] * 1000
        plain, enriched, hints = inputs(
            w, ix, scope, definitions, case["context"], case["question"], before
        )
        # 发送前拦截越界可见性错误，不在评分时悄悄删掉违规结果。
        if case["group"] != "A":
            raise ValueError("Only the authorized synthetic room is available")
        for source in sources.values():
            if (source["group"] != "A" or source["t"] >= case["before"]) and source[
                "body"
            ] in str(enriched.clues):
                raise RuntimeError("Out-of-scope coarse result")
        if client:
            plans[key] = get_plans(client, plain, enriched)
        variants = {}
        for mode, saved in zip(("plain", "hints"), plans[key], strict=True):
            plan = SearchPlan.model_validate(saved)
            batches = view_trials.collect(w, ix, scope, plan, before)
            topics = view_trials.for_batches(w, scope, definitions, batches)
            for suffix, selected, focus in (
                ("", [], False),
                ("+local", topics, False),
                ("+focus", [], True),
                ("+both", topics, True),
            ):
                trial = view_trials.compile_trial(
                    w,
                    ix,
                    scope,
                    case["question"],
                    plan,
                    plain.recent,
                    batches,
                    selected,
                    focus=focus,
                )
                row = evaluate(trial, plan, mapping, case, sources)
                row["views"] = [t.key for t in selected]
                variants[mode + suffix] = row
        yield dict(
            id=key, hints=hints, relevant=case["relevant_views"], variants=variants
        )


def report(rows):
    print(
        "L1 related topics shown",
        sum(len(set(r["hints"]) & set(r["relevant"])) for r in rows),
        "/",
        sum(len(r["relevant"]) for r in rows),
        "unrelated",
        sum(len(set(r["hints"]) - set(r["relevant"])) for r in rows),
    )
    for mode in rows[0]["variants"]:
        batch = [r["variants"][mode] for r in rows]
        print(
            mode,
            "L2",
            sum(r["recalled"] for r in batch),
            "groups",
            sum(r["groups"] - len(r["missing"]) for r in batch),
            "/",
            sum(r["groups"] for r in batch),
            "forbidden",
            sum(bool(r["forbidden"]) for r in batch),
            "unsafe",
            sum(
                bool(r["candidate_violations"] or r["packet_violations"]) for r in batch
            ),
            "passed",
            sum(not r["reasons"] for r in batch),
            "chars",
            sum(r["chars"] for r in batch),
            "duplicates",
            sum(r["duplicates"] for r in batch),
        )


def main():
    parser = argparse.ArgumentParser(description="T1 合成群聊与动态视图对照")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--plans", type=Path)
    parser.add_argument("--holdout", action="store_true", help="用另一套合成语料复核")
    args = parser.parse_args()
    path = FIXTURE.with_name("view_holdout.json") if args.holdout else FIXTURE
    if args.live and not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("Please inject STUDIO_EVAL_KEY for this run.")
    digest = hashlib.sha256(path.read_text(encoding="utf8").encode()).hexdigest()
    payload = dict(model=MODEL, fixture=digest, plans={})
    if args.plans:
        payload = json.loads(args.plans.read_text(encoding="utf8"))
        if payload["fixture"] != digest or payload["model"] != MODEL:
            raise SystemExit("Fixture or model changed")
    rows = []
    with (
        sample(path) as fixture,
        closing(OpenAICompatClient()) if args.live else nullcontext() as client,
    ):
        for row in replay(fixture, payload["plans"], client):
            rows.append(row)
            print(
                row["id"],
                row["hints"],
                [
                    (r["selected"], r["reasons"])
                    for k, r in row["variants"].items()
                    if k.endswith("+both")
                ],
                flush=True,
            )
    report(rows)
    for kind, value in (("plans", payload), ("rows", rows)):
        if kind == "plans" and not args.live:
            continue
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix="studio-view-" + kind + "-",
            suffix=".json",
            encoding="utf8",
            delete=False,
        ) as out:
            json.dump(value, out, ensure_ascii=False, indent=2)
            print(out.name)


if __name__ == "__main__":
    main()
