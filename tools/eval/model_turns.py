"""Explicit, local-proxy-only L1 -> L4 smoke test on synthetic conversations."""
import argparse
import os
import tempfile
from contextlib import closing
from pathlib import Path

from model_replay import CFG, OpenAICompatClient, r
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn

SCENARIOS = (
    ("list", "上周主持人是小王，这周主持人也是小王。", "还是他？"),
    ("novel", "我们刚才说的是《河灯》青禾的养父，新版换人了吗？", "还是他？"),
    ("books", "我们聊《河灯》桥洞那段，还有《归帆》救孩子那段。", "两本书都怎么写救人的？给我各自的原文。"),
    ("quote", "我们群里组队的暗号是夜班车。", "谁最先在本群解释了夜班车？请贴那条消息。"),
    ("gap", "《归帆》现在贴出来的只有第三章。", "阿岚上船以后去了哪里？"),
)


def run_case(client, name, quoted, question, *, before=11000, window=3, planner_count=3,
             sources=None):
    with tempfile.TemporaryDirectory(prefix="studio-turn-") as tmp, \
            closing(r.connect(Path(tmp)/"world.db")) as world, closing(r.connect(Path(tmp)/"index.db")) as index:
        if sources is None:
            sources = r.load_cases()["sources"]
        mapping = r.seed(world, index, sources)
        world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)"
                      " VALUES(2,'test','robot','小助手',1,?,?)", (r.STAMP, r.STAMP))
        world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)"
                      " VALUES(2,10,'active',1,?)", (r.STAMP,))
        world.execute("UPDATE messages SET sender_wxid='robot' WHERE sender_name='机器人'")
        chatter = ["刚吃完饭", "好困啊", "我去散散步"]
        if quoted:
            chatter.insert(0, quoted)
        for i, text in enumerate(chatter):
            world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at)"
                          " VALUES(?,10,'群友',?,?,?)", (f"line{i}", text, before-500+i, r.STAMP))
        world.commit()
        for conn in (world, index):
            conn.execute("PRAGMA query_only=ON")
        msg = dict(content="@小助手 " + question, msg_uid="current", ts_ms=before, group_scope_id=10,
                   sender_wxid="asker", sender_name="小林", msg_type="text", is_own=0, quote_uid="line0" if quoted else "")
        cfg = dict(CFG, bot=dict(shadow_mode=True, send_enabled=False, reply_names=["小助手"],
                                require_mention=True), context=dict(recent_message_count=window),
                   router=dict(CFG["router"], recent_message_count=planner_count))
        calls = []
        seen = {}
        history = {s["id"]: s for s in sources if s["kind"] == "message"}

        def call(request):
            calls.append(request.purpose)
            prompt = request.messages[-1]["content"]
            visible = [key for key, source in history.items() if source["body"] in prompt]
            for key in visible:
                if history[key]["t"] * 1000 >= before or history[key]["group"] != "A":
                    raise AssertionError(f"Out of bounds: {key}")
            seen[request.purpose] = visible
            return client.complete(request)

        deps = TurnDeps(world=world, index=index, cfg=cfg, account_scope_id=2, call=call,
                        persona="你是群聊助手。只按材料回答，区分原文与推测。证据不足就说明，回答简洁。")
        result = run_turn(TurnRequest(message=msg, now_ms=before), deps=deps)
        if not quoted:
            selected = [mapping.get(i.provenance.get("msg_uid")) for i in result.packet.items
                        if i.section == "ontology_assets" and i.provenance.get("msg_uid")] if result.packet else []
            print(name, seen, "selected", selected, result.reason_code, result.trace.notes["recall"]["decision"],
                  result.reply.text if result.reply else result.status, flush=True)
        else:
            print(name, calls, result.reason_code, result.trace.notes.get("recall"),
              result.plan.intent if result.plan else "", result.plan.reason_code if result.plan else "",
              [(n.subject, n.question, n.sources) for n in (result.plan.needs or ())] if result.plan else [],
              result.reply.text if result.reply else result.status, flush=True)
        if result.status != "replied" or calls != ["router", "reply"]:
            raise SystemExit("Unexpected turn status or call sequence")


def continuous_cases(client):
    """Exercise L0–L4 without injecting the expected answer, a stored plan, or a production account."""
    from reply_layout import cases, matches, PERSONA, ROOM, MODEL
    from wxbot_studio.llm.providers import build_payload

    keys = {"lan", "lin", "quote", "anchor", "outside", "project", "tie"}
    for case, rows in cases():
        if case.key not in keys:
            continue
        sources = ([dict(group="A", id="note", kind="entity", by=case.background[0], body=case.background[1])]
                   if case.background else [])
        with tempfile.TemporaryDirectory(prefix="studio-window-") as tmp, \
                closing(r.connect(Path(tmp)/"world.db")) as world, closing(r.connect(Path(tmp)/"index.db")) as index:
            r.seed(world, index, sources)
            world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)"
                          " VALUES(2,'test','robot','小助手',1,?,?)", (r.STAMP, r.STAMP))
            world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)"
                          " VALUES(2,10,'active',1,?)", (r.STAMP,))
            world.execute("UPDATE groups SET name=? WHERE scope_id=10", (ROOM,))
            before = rows[-1]["ts_ms"]+1000
            for m in rows:
                world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,sender_wxid,content,"
                              "quote_uid,ts_ms,created_at) VALUES(?,10,?,?,?,?,?,?)",
                              (m["msg_uid"], m["sender_display"], "robot" if m["is_self"] else m["sender_wxid"],
                               m["text"], m["quote_uid"], m["ts_ms"], r.STAMP))
                r.indexer.upsert_message_doc(index, msg_uid=m["msg_uid"], group_scope_id=10, ts_ms=m["ts_ms"],
                                             content=m["text"], now=r.STAMP)
            for sid, ts, uid in ((10,before,"same"), (10,before+1,"future"), (r.GROUP["B"],before-1,"foreign")):
                trap = case.question + "不可见演练数据"
                world.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at) VALUES(?,?,?,?,?)",
                              (uid,sid,trap,ts,r.STAMP))
                r.indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=sid, ts_ms=ts, content=trap, now=r.STAMP)
            for conn in (world, index):
                conn.commit()
                conn.execute("PRAGMA query_only=ON")
            msg = dict(content="@小助手 " + case.question, msg_uid="current", ts_ms=before, group_scope_id=10,
                       sender_wxid="fixture-user-"+(case.actor or case.asker), sender_name=case.asker, msg_type="text", is_own=0,
                       quote_uid=case.quote)
            cfg = dict(CFG, bot=dict(shadow_mode=True,send_enabled=False,reply_names=["小助手"],require_mention=True),
                       context=dict(recent_message_count=case.count), router=dict(CFG["router"],recent_message_count=24),
                       reply=dict(temperature=0))
            steps = []
            def invoke(req):
                if req.spec.model_id != MODEL or req.spec.base_url != "http://127.0.0.1:7863/v1":
                    raise ValueError("Wrong test service")
                payload = build_payload(req)
                if "不可见演练数据" in str(payload) or "tools" in payload or "tool_choice" in payload:
                    raise ValueError("Unsafe prompt")
                res = client.complete(req)
                steps.append((req.purpose, res.usage.prompt_tokens, res.usage.completion_tokens))
                return res

            outcome = run_turn(TurnRequest(message=msg,now_ms=before), deps=TurnDeps(
                world=world, index=index, account_scope_id=2, cfg=cfg, persona=PERSONA, call=invoke))
            if outcome.status != "replied" or [e[0] for e in steps] != ["router", "reply"]:
                raise ValueError(f"Unexpected status or call sequence at {case.key}")
            actual = outcome.packet.by_section()["recent_timeline"]
            if ([i.provenance["msg_uid"] for i in actual] != [row["msg_uid"] for row in rows[-case.count:]]
                    or not all(item.content.endswith(row["text"]) for item,row in zip(actual,rows[-case.count:]))):
                raise ValueError(f"Timeline changed at {case.key}")
            print(case.key, len(actual), "outside", outcome.packet.notes["outside_quotes"],
                  outcome.trace.notes["recall"]["decision"],
                  "extra", outcome.packet.notes["assets_tier_a"] + outcome.packet.notes["assets_tier_b"],
                  "calls", steps,
                  "phrase_hit", matches(case, outcome.reply.text), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    extra = parser.add_mutually_exclusive_group()
    extra.add_argument("--timeline", choices=["near", "between", "far", "all"])
    extra.add_argument("--controls", action="store_true")
    extra.add_argument("--evidence", action="store_true", help="Check the boundary between past and current statements.")
    extra.add_argument("--continuous", action="store_true", help="Seven synthetic real-pipeline timeline checks.")
    args = parser.parse_args()
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("STUDIO_EVAL_KEY is required")
    with closing(OpenAICompatClient()) as client:
        if args.continuous:
            continuous_cases(client)
        elif args.evidence:
            for i in (1, 4):
                run_case(client, *SCENARIOS[i])
            for name, lines in (
                ("outdated", ["去年的舞台监督是李薇。", "群里去年做了两套道具。"]),
                ("confirmed", ["去年的舞台监督是李薇。", "今年的舞台监督确定由李薇继续担任。"]),
                ("updated", ["去年的舞台监督是李薇。", "今年的舞台监督改由陈桥负责，李薇担任顾问。"]),
            ):
                sources = [dict(id=f"evt{i}", group="A", kind="message", t=i+1, by="组织者", body=text)
                           for i,text in enumerate(lines)]
                run_case(client, name, "我们说的是这届的舞台监督。", "今年还是她吗？", sources=sources)
            for case in r.load_cases()["cases"]:
                if case["id"] in ("R10", "R16"):
                    # R16's context is an evaluation note, never send it to the model.
                    run_case(client, case["id"], case["context"] if case["id"]=="R10" else None, case["question"],
                             before=case["before"]*1000, window=100, planner_count=24)
        elif args.controls:
            for name, lines, question in (
                ("different-event", ["我们游泳先约周六下午。"], "聚会定哪天了？"),
                ("different-organizers", ["读书会约在周三晚。", "跑团改到周五。"], "读书会定在什么时候？"),
                ("correction", ["导出功能下周上线。", "刚确认，导出功能要延期，日期未定。"], "导出功能哪天上线？"),
            ):
                sources = [dict(id=f"msg{i}", group="A", kind="message", t=i+1, by=f"成员{i}", body=text)
                           for i, text in enumerate(lines)]
                run_case(client, name, None, question, sources=sources)
        elif args.timeline:
            for mode, window, planner_count in (("near", 100, 24), ("between", 100, 3), ("far", 3, 3)):
                if args.timeline not in ("all", mode):
                    continue
                for case in r.load_cases()["cases"]:
                    if case["id"] in {"R08", "R09", "R16"}:
                        run_case(client, mode + "-" + case["id"], None, case["question"],
                                 before=case["before"] * 1000, window=window, planner_count=planner_count)
        else:
            for scenario in SCENARIOS:
                run_case(client, *scenario)
