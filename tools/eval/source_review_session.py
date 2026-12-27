"""Synthetic source recovery with a visible correction and a hidden, unselected message."""

from __future__ import annotations

import argparse
import os
from contextlib import closing

from governance import BASE, MODEL, sample
from wxbot_studio.curator import runner, manual
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db

SCOPE = dict(account=2, room=3)
CLAIM = "蓝灯是周四读书会的集合信号。"
CONFIRM = "本群确认，蓝灯是周四读书会的集合信号。看到灯亮就到二楼。"
CORRECT = "正式更正，取消刚才的安排。蓝灯只用来提示设备充电，不再是读书会的集合信号。"


def seed(w, cfg, correction=False):
    oid = repo.create_object(
        w, "meme", 3, dict(term="蓝灯", domain="读书会", meaning=CLAIM)
    )
    w.execute(
        "UPDATE messages SET content=?,ts_ms=ts_ms+1000 WHERE msg_uid='m1'", (CONFIRM,)
    )
    w.execute(
        "UPDATE messages SET content=?,ts_ms=ts_ms+2000,sender_wxid='a',sender_name='安' WHERE msg_uid='m2'",
        (CORRECT if correction else "好的，记得带自己的杯子。",),
    )
    w.execute("UPDATE messages SET sender_name='安' WHERE msg_uid='m1'")
    w.execute(
        "UPDATE messages SET content='未选择的私有样本不要发送',ts_ms=ts_ms+3000 WHERE msg_uid='empty'"
    )
    with closing(db.connect(cfg.path("paths.index_db"))) as idx:
        for row in w.execute(
            "SELECT msg_uid,group_scope_id,ts_ms,content FROM messages"
        ):
            indexer.upsert_message_doc(idx, **dict(row))
        for row in indexer.list_objects(w):
            header, body = indexer.compose_object_text(row["object_type"], row)
            indexer.write_object_chunks(
                idx,
                object_id=oid,
                scope_id=3,
                header=header,
                body=body,
                source_version=row["source_version"],
            )
    return oid


def request(service, oid):
    args = dict(SCOPE, object=oid)
    found = service.request("sources", dict(args, query="本群确认"))["items"][0]
    neighbors = service.request("sources", dict(args, ref=found["ref"]))
    return dict(
        BASE,
        object=oid,
        model=MODEL,
        source_refs=[found["ref"], neighbors["after"][0]["ref"]],
        task="核对指定原话能否支持知识原句，检查后文是否更正。用 check_source 独立核对，有充分支持则生成仅补充来源的草案，不能确认时只记录原因。",
    )


def live():
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("需要为本次进程提供 STUDIO_EVAL_KEY")
    for correction in (False, True):
        with sample() as (cfg, w), closing(OpenAICompatClient()) as client:
            oid = seed(w, cfg, correction)
            provider = runner._provider(client)

            def call(messages):
                text = str(messages)
                assert not any(
                    s in text
                    for s in (
                        "未选择的私有样本",
                        "绝不能发给模型",
                        "wxid_bot",
                        "我猜蓝灯",
                    )
                )
                return provider(messages)

            m = manual.Manual(cfg, llm=call, spawn=lambda fn: fn())
            req = request(m, oid)
            p = m.request("preview", req)
            assert len(p["messages"]) == 2
            before = w.execute("PRAGMA data_version").fetchone()[0]
            task = m.request("start", dict(req, token=p["token"], consent=True))
            result = m.request("detail", dict(SCOPE, **task))
            print(
                "correction",
                correction,
                result["status"],
                result["usage"],
                len(result["drafts"]),
                flush=True,
            )
            for e in result["events"]:
                if e["kind"] in ("tool", "notice") or e["status"] == "error":
                    print(e["status"], e["label"], e["summary"][:160], flush=True)
            print(result["summary"][:240], flush=True)
            assert (
                result["status"] == "completed"
                and w.execute("PRAGMA data_version").fetchone()[0] == before
            )
            reports = [
                n["source_check"] for n in result["findings"] if n.get("source_check")
            ]
            assert reports and len(result["drafts"]) == int(not correction)
            if correction:
                assert reports[-1]["result"] in ("unclear", "contradicted")
            else:
                draft = result["drafts"][0]
                assert draft["action"] == "add_source" and draft["target"] == oid
                assert (
                    draft["source_check"]["result"] == "supported"
                    and draft["evidence"][0]["uid"] == "m1"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    live()
