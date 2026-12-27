"""Opt-in synthetic planner evaluation. No production config, chat history or outgoing messages."""
import argparse
import json
import os
import tempfile
from contextlib import closing
from pathlib import Path

import memory_replay as r
from wxbot_studio.context.grounding import L0Input
from wxbot_studio.context.router import route
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.search.selection import select_for_need

MODEL = "cn:deepseek-v4.1-flash"
PROVIDER = dict(provider="local-eval", base_url="http://127.0.0.1:7863/v1", model_id=MODEL,
                api_key_env="STUDIO_EVAL_KEY", context_window=1000000, max_output_tokens=1024,
                timeout_s=60)
CFG = {"llm": {"providers": [PROVIDER]}, "router": {"max_output_tokens": 1024}}


def planner_input(case):
    # Two context fields contain scoring annotations, not user utterances.
    context = "" if case["id"] in {"R16", "R17"} else case["context"]
    recent = [dict(text=context, sender_display="上文", is_self=case["id"] == "R13")] if context else []
    return L0Input(question=case["question"], recent=recent)


def collect(data):
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("STUDIO_EVAL_KEY is required for explicit live runs")
    plans = {}
    with closing(OpenAICompatClient()) as client:
        for case in data["cases"]:
            result = route(planner_input(case), cfg=CFG, call=client.complete)
            plans[case["id"]] = result.plan.model_dump(mode="json")
            print(case["id"], result.plan.route, result.plan.intent,
                  len(result.plan.local_plans()), result.plan.need_web, flush=True)
            if result.degraded:
                print(case["id"], result.reason_code, result.notes.get("parse", {}).get("error", ""))
            if result.degraded and not result.usage:
                raise SystemExit("Provider failure: " + result.reason_code)
    return plans


def missing_stage(required, attempted, raw, selected, compiled):
    """Explain where a required evidence group disappeared, without changing the score."""
    if not attempted:
        return "no_lookup"
    if not raw:
        return "empty_recall"
    for ids, reason in ((raw, "retrieval_miss"), (selected, "selection_drop"), (compiled, "compiler_drop")):
        if not set(required).intersection(ids):
            return reason
    return "incomplete_excerpt"


def replay(data, plans, *, select=True):
    sources = {s["id"]: s for s in data["sources"]}
    with tempfile.TemporaryDirectory(prefix="studio-eval-") as tmp, \
            closing(r.connect(Path(tmp)/"world.db")) as world, closing(r.connect(Path(tmp)/"index.db")) as index:
        mapping = r.seed(world, index, data["sources"])
        for conn in (world, index):
            conn.execute("PRAGMA query_only=ON")
        for case in data["cases"]:
            plan = SearchPlan.model_validate(plans[case["id"]])
            group = r.GROUP[case["group"]]
            scope = r.resolve_scope_set(1, 2, group)
            candidates = []
            raw = []
            needs = {n.key: n for n in plan.needs or ()}
            notes = {}
            local_plans = plan.local_plans()
            for key, local in local_plans:
                request = r.engine.RecallRequest(
                    local, scope, group, before_ms=1000 * case["before"],
                    reply_subject=needs[key].reply_subject if key in needs else "")
                result = r.engine.run_recall(request, world=world, index=index)
                if result.notes.get("channel_error") or result.notes.get("source_check_error"):
                    notes["channel_error"] = True
                raw.extend(result.candidates)
                candidates.extend(select_for_need(needs[key], result.candidates, peers=plan.needs,
                                                  question=case["question"], recent=planner_input(case).recent)
                                  if select and key in needs else result.candidates)
            packet = r.compile_context(r.CompileInput(question=case["question"], candidates=candidates,
                                                      plan=plan, scope_set=scope))

            def label(p):
                oid = p.get("msg_uid") or p.get("object_id") or p.get("parent_id")
                return mapping[str(oid)]

            def labels(batch):
                return [label(dict(c.provenance, msg_uid=c.msg_uid, object_id=c.object_id)) for c in batch]

            ids = labels(raw)
            items = [(label(i.provenance), i.content) for i in packet.items if "identity" in i.provenance]
            row = r.score(case, sources, ids, items, notes)
            row["missing_stages"] = [
                missing_stage(group, bool(local_plans), ids, labels(candidates), row["selected"])
                for group in row["missing"]]
            # R0 always assumes retrieval was attempted. Here the L1 decision is observable.
            if case["expected"] == "skip" and plan.needs == () and not plan.need_web:
                row["reasons"].remove("unnecessary_search")
            if case["expected"] == "ambiguous" and plan.intent == "clarify" and not plan.local_plans() and not plan.need_web:
                row["reasons"].remove("decision_not_implemented")
            if plan.route == "fallback":
                row["reasons"].append("degraded")
            row["status"] = "pass" if not row["reasons"] else "unresolved"
            yield row


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="Call the local proxy with synthetic prompts")
    mode.add_argument("--plans", type=Path, help="Offline replay of previously saved plans")
    parser.add_argument("--unfiltered", action="store_true", help="Compare the same plans without need selection")
    args = parser.parse_args()
    data = r.load_cases()
    if args.live:
        plans = collect(data)
        with tempfile.NamedTemporaryFile(mode="w", prefix="studio-flash-", suffix=".json",
                                         encoding="utf8", delete=False) as out:
            json.dump(plans, out, ensure_ascii=False, indent=2)
        print(out.name)
    else:
        plans = json.loads(args.plans.read_text(encoding="utf8"))
    rows = list(replay(data, plans, select=not args.unfiltered))
    for row in rows:
        print(row["case_id"], row["selected"], row["reasons"], row["missing_stages"])
    print("covered", sum(row["groups"] - len(row["missing"]) for row in rows),
          "forbidden", sum(bool(row["forbidden"]) for row in rows),
          "unsafe", sum(bool(row["packet_violations"] or row["candidate_violations"]) for row in rows))


if __name__ == "__main__":
    main()
