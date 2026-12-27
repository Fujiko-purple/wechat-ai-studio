"""Synthetic end-to-end retrieval checks, including historical quotations outside the chat window."""
from __future__ import annotations

import argparse
from contextlib import closing, nullcontext
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from model_replay import CFG, MODEL, OpenAICompatClient, r
from reply_layout import BASE, PERSONA, ROOM, _group
from wxbot_studio.core.logging import credentials, public_text
from wxbot_studio.llm.providers import build_payload
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn

FIXTURE = Path(__file__).with_name("turn_cases.json")
STORE = FIXTURE.parent / "fixtures"
MARKER = "不可见样本勿传递"
NOW = BASE + 240_000


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def load(suite):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))[suite]
    sources = {}
    for i, s in enumerate(data["sources"]):
        if s["id"] in sources or s.get("reply_to") and s["reply_to"] not in sources:
            raise ValueError("Unverified fixture identity or reply ordering")
        sources[s["id"]] = dict(s, kind=s.get("kind", "message"), group="A", t=BASE // 1000 - 86400 + i)
    if len({c["id"] for c in data["cases"]}) != len(data["cases"]):
        raise ValueError("Duplicate cases")
    for c in data["cases"]:
        for key, phrase in c["required"].items():
            if not phrase or phrase not in sources[key]["body"] or key in c["exclude"]:
                raise ValueError(c["id"])
        if set(c["exclude"]) - set(sources):
            raise ValueError("Unknown negative source")
    return data["cases"], sources, digest(data)


def seed(world, index, sources, case, count):
    rows = []
    for s in sources.values():
        pad = s.get("pad", "")
        rows.append(dict(s, body=pad * s.get("before", 0) + s["body"] + pad * s.get("after", 0)))
    label = r.seed(world, index, rows)
    ids = {value: key for key, value in label.items()}
    world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)"
                  " VALUES(2,'test','bot','小助手',1,?,?)", (r.STAMP, r.STAMP))
    world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)"
                  " VALUES(2,10,'active',1,?)", (r.STAMP,))
    world.execute("UPDATE groups SET name=? WHERE scope_id=10", (ROOM,))
    for s in sources.values():
        if s["kind"] == "message":
            world.execute("UPDATE messages SET sender_wxid=?, quote_uid=? WHERE msg_uid=?",
                          ("actor-" + s["by"], ids.get(s.get("reply_to"), ""), ids[s["id"]]))

    def add(uid, sid, stamp, text, actor, name, quote=""):
        world.execute("INSERT INTO messages(msg_uid,group_scope_id,ts_ms,content,sender_wxid,sender_name,"
                      "quote_uid,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (uid, sid, stamp, text, actor, name, quote, r.STAMP))
        r.indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=sid, ts_ms=stamp, content=text, now=r.STAMP)

    recent = _group(count)
    recent[-4]["text"] = case["context"]
    for m in recent:
        add(m["msg_uid"], 10, m["ts_ms"], m["text"], m["sender_wxid"], m["sender_display"])
    parent = ids[next(s["id"] for s in sources.values() if "reply_to" in s)]
    for uid, sid, stamp, sender in (("foreign", 20, BASE-10, "other"), ("same", 10, NOW, "other"),
                                    ("future", 10, NOW+1, "other"), ("self", 10, BASE-5, "bot")):
        add(uid, sid, stamp, MARKER + case["question"], sender, "测试", parent)
    for conn in (world, index):
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
    return label, recent


def archived_request(request, path):
    """Use the original system text only for offline reconstruction of the named historical runs.

    All other messages and parameters are rebuilt. The full payload must still match its saved hash.
    """
    if request.purpose != "router" or path is None:
        return request
    if path.resolve() not in {(STORE / name).resolve() for name in (
            "turn-pilot.json", "turn-check.json", "answer-study.jsonl")}:
        return request
    from wxbot_studio.context.router import router_prompt
    first, *other = request.messages
    if first != {"role": "system", "content": router_prompt()}:
        raise ValueError("Cannot replay a customized prompt as the historical system prompt")
    prior = (STORE / "router-7870ce8.txt").read_text(encoding="utf-8").removesuffix("\n")
    return replace(request, messages=(dict(first, content=prior), *other))


def model_step(request, saved, client):
    body = build_payload(request)
    raw = json.dumps(body, ensure_ascii=False)
    if (request.spec.model_id != MODEL or request.spec.base_url != "http://127.0.0.1:7863/v1"
            or "tools" in body or "tool_choice" in body or MARKER in raw
            or public_text(raw, credentials()) != raw):
        raise ValueError("Model, tool, scope or credential guard failed")
    key = digest(body)
    if saved and saved["input"] == key and saved["purpose"] == request.purpose:
        entry = saved
        output = CompletionResult(text=entry["answer"], spec=request.spec, usage=Usage(**entry["usage"]))
    else:
        if not client:
            raise ValueError(f"Changed {request.purpose} input. No stale model response may be used.")
        output = client.complete(request)
        entry = {"input": key, "purpose": request.purpose, "answer": output.text,
                 "usage": {field: getattr(output.usage, field) for field in ("prompt_tokens", "completion_tokens")}}
    text = entry["answer"]
    if (not text.strip() or len(text) > 5000 or "<think" in text.lower() or "reasoning_content" in text
            or text != public_text(text, credentials()) or output.truncated_by_model):
        raise ValueError("Expected a complete public result")
    return entry, output


def score(case, items, answer):
    answer = "".join(answer.split())
    selected = sorted({label for label, _, _ in items})
    missing = [key for key, phrase in case["required"].items()
               if not any(key == source and verified and phrase in text for source, text, verified in items)]
    bad = sorted(set(case["exclude"]) & set(selected))

    def hit(group):
        return any(word in answer for word in group.split("|"))

    return dict(selected=selected, missing=missing, unwanted=bad, evidence=not (missing or bad),
                phrase_hit=all(map(hit, case["answer"])) and not any(map(hit, case["reject"])))


def run(case, sources, client=None, cached=None, *, archive=None):
    key = case["id"]
    count = (100, 150, 200)[(int(key[1:])-1) % 3]
    with tempfile.TemporaryDirectory(prefix="studio-evidence-") as temp, \
            closing(r.connect(Path(temp)/"world.db")) as world, closing(r.connect(Path(temp)/"index.db")) as index:
        label, timeline = seed(world, index, sources, case, count)
        old = cached["calls"] if cached else []
        calls, raw = [], set()

        def invoke(request):
            pos = len(calls)
            if client is None:
                request = archived_request(request, archive)
            entry, result = model_step(request, old[pos] if pos < len(old) else None, client)
            calls.append(entry)
            return result

        def lookup(q):
            result = r.engine.run_recall(q, world=world, index=index)
            for cand in result.candidates:
                if MARKER in cand.snippet:
                    raise ValueError("Out of scope candidate")
                oid = str(cand.msg_uid or cand.provenance.get("parent_id") or cand.object_id)
                if oid in label:
                    raw.add(label[oid])
            return result

        cfg = dict(CFG, bot=dict(shadow_mode=True, send_enabled=False, reply_names=["小助手"],
                                 require_mention=True), context=dict(recent_message_count=count),
                   router=dict(CFG["router"], recent_message_count=24), reply=dict(temperature=0))
        message = dict(content="@小助手 " + case["question"], msg_uid="ask", ts_ms=NOW,
                       group_scope_id=10, sender_wxid="tester", sender_name="小松", msg_type="text", is_own=0,
                       quote_uid=timeline[-4]["msg_uid"])
        start = (world.total_changes, index.total_changes)
        turn = run_turn(TurnRequest(message=message, now_ms=NOW), deps=TurnDeps(
            world=world, index=index, account_scope_id=2, call=invoke, recall=lookup, cfg=cfg, persona=PERSONA))
        if (turn.status != "replied" or [x["purpose"] for x in calls] != ["router", "reply"]
                or start != (world.total_changes, index.total_changes) or turn.trace.notes["recall"]["error"]):
            raise ValueError(f"Unexpected run at {key} ({turn.reason_code})")
        recent = turn.packet.by_section()["recent_timeline"]
        if ([item.provenance["msg_uid"] for item in recent] != [m["msg_uid"] for m in timeline]
                or any(not item.content.endswith(m["text"]) for m, item in zip(timeline, recent))):
            raise ValueError(f"Timeline changed at {key}")
        items = []
        for item in turn.packet.items:
            p = item.provenance
            if "identity" not in p:
                continue
            oid = str(p.get("msg_uid") or p.get("parent_id") or p.get("object_id"))
            source = label.get(oid, "other")
            source_type = sources.get(source, {}).get("kind")
            origin = {"message": "messages.content", "chapter": "chapters.content"}.get(source_type)
            items.append((source, item.content, bool(origin and p.get("snippet_source") == origin)))
        return dict(id=key, count=count, calls=calls, raw=sorted(raw), assets=len(items),
                    degraded=turn.trace.notes["l1"]["degraded"], **score(case, items, turn.reply.text))


def evaluate(suite, *, client=None, previous=None, save=None):
    cases, sources, signature = load(suite)
    saved = {}
    if previous:
        snapshot = json.loads(previous.read_text(encoding="utf-8"))
        if snapshot["model"] != MODEL or snapshot["fixture"] != signature:
            raise ValueError("Stale inputs")
        saved = {row["id"]: row for row in snapshot["rows"]}
    result = dict(model=MODEL, fixture=signature, rows=[])
    for case in cases:
        row = run(case, sources, client, saved.get(case["id"]), archive=previous)
        result["rows"].append(row)
        print(case["id"], row["selected"], "missing", row["missing"], "unwanted", row["unwanted"],
              "phrase", row["phrase_hit"], flush=True)
    if save:
        with save.open("x", encoding="utf8", newline="\n") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.write("\n")
    print(suite, len(cases), {k: sum(r[k] for r in result["rows"]) for k in
                             ("assets", "degraded", "evidence", "phrase_hit")})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("pilot", "check"), default="pilot")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--save", type=Path)
    parser.add_argument("--reuse", type=Path)
    args = parser.parse_args()
    if args.live:
        if not args.save or args.save.exists() or not os.environ.get("STUDIO_EVAL_KEY"):
            parser.error("Live runs require STUDIO_EVAL_KEY and a new --save path")
        import httpx
        session = closing(OpenAICompatClient(client=httpx.Client(trust_env=False, follow_redirects=False)))
    else:
        if args.save or args.reuse:
            parser.error("Only use --save or --reuse with --live")
        session = nullcontext()
    with session as client:
        previous = args.reuse if args.live else STORE / f"turn-{args.suite}.json"
        evaluate(args.suite, client=client, previous=previous, save=args.save)


if __name__ == "__main__":
    main()
