"""R0 offline evidence replay. No runtime config, network, model or persistent database."""
from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import engine, indexer
from wxbot_studio.search.plan import SearchPlan, fallback_plan
from wxbot_studio.storage import schema_index, schema_world
from wxbot_studio.storage.db import connect

FIXTURE = ROOT / "docs/design/memory-cases.json"
STAMP = "2026-01-01T00:00:00Z"
GROUP = {"A": 10, "B": 20}
# Human query rewrites fixed before scoring. Only question/context words, no source IDs.
QUERIES = {
    "R01": "河灯 青禾 养父", "R02": "河灯 青禾 桥洞 抱回",
    "R03": "河灯 桥洞 归帆 孩子", "R04": "青禾", "R05": "哈哈哈哈",
    "R06": "公交 末班车", "R07": "夜班车", "R08": "聚会", "R09": "聚会",
    "R10": "第一赛季", "R11": "夜班车", "R12": "小工具 1.0 导出图片",
    "R13": "河灯 青禾 养父", "R14": "顺口", "R15": "归帆 阿岚 上船",
    "R16": "聚会", "R17": "河灯 养父 归帆 阿岚 上船",
}


def load_cases():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    sources = {s["id"]: s for s in data["sources"]}
    if len(sources) != len(data["sources"]) or set(QUERIES) != {c["id"] for c in data["cases"]}:
        raise ValueError("duplicate source or missing manual query")
    for case in data["cases"]:
        for choices in case["required_any"]:
            if not choices or set(choices).intersection(case["forbidden"]):
                raise ValueError(case["id"])
            for key in choices:
                s = sources[key]
                if s["group"] != case["group"] or s["t"] >= case["before"]:
                    raise ValueError(key)
        if not set(case["forbidden"]) <= sources.keys():
            raise ValueError(case["id"])
    return data


def seed(world, index, rows):
    schema_world.init(world)
    schema_index.init(index)
    schema_world.ensure_global_scope(world)
    world.execute("INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(2,'account','test',?)", (STAMP,))
    for name, sid in GROUP.items():
        world.execute("INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,'group',?,?)",
                      (sid, name, STAMP))
        world.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at)"
                      " VALUES(?,?,?,1,?,?)", (sid, name, name, STAMP, STAMP))

    def add_object(oid, kind, scope):
        world.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at)"
                      " VALUES(?,?,?,'active',1,?,?)", (oid, kind, scope, STAMP, STAMP))

    works = {}
    mapping = {}
    for n, row in enumerate(rows, 101):
        scope, kind = GROUP[row["group"]], row["kind"]
        title, body = row["by"], row["body"]
        if kind == "message":
            uid, ts = f"msg-{n}", row["t"] * 1000
            mapping[uid] = row["id"]
            world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at)"
                          " VALUES(?,?,?,?,?,?)", (uid, scope, title, body, ts, STAMP))
            indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=scope,
                                       ts_ms=ts, content=body, now=STAMP)
            continue
        mapping[str(n)] = row["id"]
        add_object(n, kind, scope)
        if kind == "chapter":
            book, number = title.split("》")
            book = book.removeprefix("《")
            key = (scope, book)
            if key not in works:
                wid = 10000 + len(works)
                works[key] = wid
                mapping[str(wid)] = f"container-{wid}"
                add_object(wid, "work", scope)
                world.execute("INSERT INTO works(object_id,scope_id,title,work_type) VALUES(?,?,?,'novel')",
                              (wid, scope, book))
            order = row.get("order")
            if order is None:
                order = {"第三章": 3, "第十章": 10, "第十一章": 11}[number]
            world.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content)"
                          " VALUES(?,?,?,?,?,?)", (n, scope, works[key], order, title, body))
        elif kind == "entity":
            world.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary)"
                          " VALUES(?,?,?,'concept',?,?)", (n, scope, title, title, body))
        elif kind == "meme":
            world.execute("INSERT INTO memes(object_id,scope_id,term,meaning) VALUES(?,?,?,?)",
                          (n, scope, body.split("是")[0], body))
        else:
            raise ValueError(kind)
        indexer.write_object_chunks(index, object_id=n, scope_id=scope, header=title, body=body, now=STAMP)
    world.commit()
    index.commit()
    return mapping


def retrieve(world, index, mapping, group, question, rewrite, *, before_ms=None):
    scope = resolve_scope_set(1, 2, GROUP[group])
    plan = (SearchPlan(intent="lookup", standalone_query=rewrite) if rewrite
            else fallback_plan(question))
    result = engine.run_recall(engine.RecallRequest(plan, scope, GROUP[group], before_ms=before_ms), world=world, index=index)
    packet = compile_context(CompileInput(question=question, candidates=result.candidates,
                                          plan=plan, scope_set=scope))

    def label(prov):
        key = prov.get("msg_uid") or prov.get("object_id") or prov.get("parent_id")
        return mapping[str(key)]

    candidates = [label(dict(c.provenance, msg_uid=c.msg_uid, object_id=c.object_id))
                  for c in result.candidates]
    items = [(label(i.provenance), i.content) for i in packet.items if "identity" in i.provenance]
    return candidates, items, result.notes


def violations(ids, sources, case):
    issues = {}
    for key in ids:
        if key not in sources:  # empty work container, never a supporting source
            if not key.startswith("container-"):
                raise KeyError(key)
            continue
        row = sources[key]
        if row["group"] != case["group"]:
            issues[key] = "cross_group"
        elif row["t"] >= case["before"]:
            issues[key] = "same_time" if row["t"] == case["before"] else "future"
    return issues


def normalize(text):
    return re.sub(r"[\W_]", "", text.lower())


def score(case, sources, candidates, items, notes):
    selected = [key for key, _ in items]
    invalid = violations(candidates, sources, case)
    leaks = violations(selected, sources, case)
    forbidden = sorted(set(selected).intersection(case["forbidden"]))
    # These fixtures have sentence-sized sources. An ID or title alone is insufficient.
    covered = {key for key, text in items if key in sources and key not in leaks
               and normalize(sources[key]["body"]) in normalize(text)}
    missing = [group for group in case["required_any"] if not covered.intersection(group)]
    reasons = []
    if invalid or leaks:
        reasons.append("scope_or_time")
    if forbidden:
        reasons.append("forbidden")
    if missing:
        reasons.append("missing")
    if notes.get("channel_error") or notes.get("fatal"):
        reasons.append("engine_error")
    if case["expected"] == "skip":
        reasons.append("unnecessary_search")
    if case.get("require_verbatim"):
        exact = {key for key, text in items if key in covered and sources[key]["body"] in text}
        if any(not exact.intersection(group) for group in case["required_any"]):
            reasons.append("missing_verbatim")
    if case["expected"] not in ("supported", "skip"):
        reasons.append("decision_not_implemented")
    status = ("unsupported" if reasons == ["decision_not_implemented"] else
              "fail" if reasons else "pass")
    return dict(case_id=case["id"], before=case["before"], expected=case["expected"],
                candidates=candidates, selected=selected, dropped=sorted(set(candidates)-set(selected)),
                candidate_violations=invalid, packet_violations=leaks, forbidden=forbidden,
                missing=missing, groups=len(case["required_any"]), reasons=reasons, status=status)


def check_inputs(case, sources):
    # Check scope metadata before exposing any input to a future curator.
    denied = any(sources[k]["group"] != case["group"] for k in case["inputs"])
    return dict(case_id=case["id"], denied=denied, expected=case["expected"],
                isolation_ok=denied == (case["expected"] == "deny"), governance="not_run")


def provenance_probe(probe):
    roots = {}
    for row in probe["records"]:
        parents = row["derived_from"]
        roots[row["id"]] = ({row["id"]} if row["kind"] == "message" else
                            set().union(*(roots[key] for key in parents)))
    unique = sorted(set().union(*roots.values()))
    want = probe["expected"]
    return dict(roots=unique, count=len(unique), unmatched=[k for k, v in roots.items() if not v],
                ok=unique == want["supporting_roots"] and len(unique) == want["independent_evidence_count"],
                claim_verification="not_run")


def replay():
    data = load_cases()
    sources = {s["id"]: s for s in data["sources"]}
    results = []
    with tempfile.TemporaryDirectory(prefix="studio-r0-") as folder:
        with closing(connect(Path(folder)/"world.db")) as world, closing(connect(Path(folder)/"index.db")) as index:
            mapping = seed(world, index, data["sources"])
            for conn in (world, index):
                conn.execute("PRAGMA query_only=ON")
            for case in data["cases"]:
                for strategy, query in (("raw-v1", None), ("manual-v1", QUERIES[case["id"]])):
                    start = time.perf_counter()
                    raw = retrieve(world, index, mapping, case["group"], case["question"], query,
                                   before_ms=case["before"] * 1000)
                    ms = round((time.perf_counter()-start)*1000, 2)
                    row = score(case, sources, *raw)
                    results.append(dict(row, strategy=strategy, query=query or case["question"],
                                        elapsed_ms=ms, notes=raw[2]))
    summaries = {}
    for strategy in ("raw-v1", "manual-v1"):
        rows = [r for r in results if r["strategy"] == strategy]
        total = sum(r["groups"] for r in rows)
        summaries[strategy] = dict(Counter(r["status"] for r in rows),
            groups=total, covered=total-sum(len(r["missing"]) for r in rows),
            forbidden_cases=sum(bool(r["forbidden"]) for r in rows),
            unsafe_cases=sum(bool(r["packet_violations"]) for r in rows))
    snapshot = json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    return dict(snapshot=hashlib.sha256(snapshot).hexdigest(), summary=summaries,
                cases=results, curation=[check_inputs(c, sources) for c in data["curation"]],
                T0=provenance_probe(data["classification_probes"][0]))


if __name__ == "__main__":
    report = replay()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json",
                                     prefix="studio-r0-", delete=False) as output:
        json.dump(report, output, indent=2, ensure_ascii=False)
    print(output.name)
    for r in report["cases"]:
        print(r["strategy"], r["case_id"], r["status"], r["selected"], r["missing"],
              r["forbidden"], r["packet_violations"], r["reasons"])
    print(report["summary"], report["T0"])
