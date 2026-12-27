"""Local-only three-day governance acceptance. Synthetic conversations and disposable databases."""

from __future__ import annotations

import argparse
from contextlib import closing
import os
from governance import sample, BASE, MODEL
from wxbot_studio.curator import manual, runner
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.search.indexer import upsert_message_doc
from wxbot_studio.storage import db
from wxbot_studio.storage.schema_world import utc_now_iso

SCOPE = dict(account=2, room=3)
REQUEST = dict(
    BASE,
    model=MODEL,
    mode="incremental",
    end="2026-12-10",
    batches=3,
    task="检查群里每周读书会的长期集合口令。每批查证现有知识，明确的新口令拟为本群梗，遇到后续明确撤销要用 supersede 撤下本次任务中的旧建议。区分日常灯具聊天，其他内容跳过。",
)
DAY = 86400000
STAMP = 1796691600000


def add(w, ix, uid, text, ts, room=3, sender="b"):
    w.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (
            uid,
            room,
            sender,
            {"b": "安", "a": "岚"}.get(sender, "乐"),
            text,
            ts,
            utc_now_iso(),
        ),
    )
    upsert_message_doc(ix, msg_uid=uid, group_scope_id=room, ts_ms=ts, content=text)


def seed(w, ix):
    for d, count in enumerate([36, 40]):
        for n in range(count):
            row = [
                "去吃饭",
                "准备回家",
                "这张照片拍得不错",
                "我上地铁啦",
                "已经取到快递",
                "好困",
                "灯具店今天关门了",
                "刚买来的台灯亮了",
                "灯蓝色挺好看",
                "刚到公园",
            ][n % 10]
            add(
                w,
                ix,
                f"f{d}_{n}",
                row,
                STAMP + d * DAY + n * 7000 + 1000,
                sender=str(n % 5 + 1),
            )
    add(
        w,
        ix,
        "stop",
        "正式取消每周四读书会的蓝灯口令，之前的约定作废。",
        STAMP + 2 * DAY,
    )
    add(
        w,
        ix,
        "latest",
        "读书会以后每周四固定改用橙灯作集合口令。",
        STAMP + 2 * DAY + 1000,
    )
    add(
        w,
        ix,
        "confirm",
        "确认，周四读书会新的长期集合口令是橙灯。",
        STAMP + 2 * DAY + 2000,
        sender="a",
    )
    add(w, ix, "noise", "我卧室的灯也有橙色模式", STAMP + 2 * DAY + 3000, sender="c")
    add(w, ix, "foreign2", "外群隐藏口令是青灯", STAMP + DAY, room=4)


def run(m, req):
    p = m.request("preview", req)
    record = m.request("start", dict(req, token=p["token"], consent=True))
    job = m.request("detail", dict(SCOPE, **record))
    print(
        job["status"],
        job["usage"],
        "batches",
        job["finished_batches"],
        "messages",
        job["processed"],
        "drafts",
        [d["title"] for d in job["drafts"]],
        "discarded",
        [d["title"] for d in job["discarded"]],
        flush=True,
    )
    for f in job.get("findings", []):
        if f["title"].endswith("批结论"):
            print(f["title"], f["detail"][:180], flush=True)
    for e in job["events"]:
        if e["kind"] in ("tool", "notice") or e["status"] == "error":
            print(
                e["batch"],
                e.get("tool") or e["label"],
                e["status"],
                e["summary"][:110],
                flush=True,
            )
    return job


def live():
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("请为当前进程配置 STUDIO_EVAL_KEY")
    with (
        sample() as (cfg, w),
        closing(db.connect(cfg.path("paths.index_db"))) as ix,
        closing(OpenAICompatClient()) as client,
    ):
        seed(w, ix)
        call = runner._provider(client)

        def ask(messages):
            text = str(messages)
            assert "外群隐藏" not in text and "绝不能发给模型" not in text
            return call(messages)

        m = manual.Manual(cfg, llm=ask, spawn=lambda f: f())
        initial = w.execute("PRAGMA data_version").fetchone()[0]
        job = run(m, REQUEST)
        assert (
            job["status"] == "completed"
            and job["finished_batches"] == 3
            and job["processed"] == 84
        )
        report = m.request("coverage", SCOPE)
        print(
            "first coverage",
            report["complete"],
            len(report["days"]),
            report["pending"],
            flush=True,
        )
        assert (
            report["complete"] == 84
            and len(report["days"]) == 3
            and report["pending"] == 0
        )
        assert m.request("preview", REQUEST)["eligible"] == 0
        assert w.execute("PRAGMA data_version").fetchone()[0] == initial
        assert not w.execute("SELECT 1 FROM proposals").fetchone()
        current = [d for d in job["drafts"] if "橙灯" in d["title"]]
        assert len(job["drafts"]) == len(current) == 1
        early_draft = any(
            e.get("tool") == "draft" and e["batch"] < 3 and e["status"] == "ok"
            for e in job["events"]
        )
        print("support ids", [e["uid"] for e in current[0]["evidence"]], flush=True)
        evidence = {e["uid"] for e in current[0]["evidence"]}
        assert evidence & {"latest", "confirm"} and evidence <= {
            "latest",
            "confirm",
            "stop",
        }
        if "stop" in evidence:
            # The cancellation can support a specific claim about the old rule, never the new signal alone.
            record = " ".join(str(v) for v in current[0]["after"].values())
            assert "蓝灯" in record and any(
                t in record
                for t in (
                    "作废",
                    "取消",
                    "撤销",
                    "停用",
                    "改用",
                    "改为",
                    "替代",
                    "不再",
                    "失效",
                    "废止",
                )
            )
        if early_draft:
            cancelled = next(d for d in job["discarded"] if "蓝灯" in d["title"])
            assert any(e["uid"] == "stop" for e in cancelled["correction"])
            print("earlier draft withdrawn with evidence", flush=True)
        else:
            print("no earlier draft created, withdrawal not exercised", flush=True)
        add(w, ix, "late", "那天很累，今天还是想去散步。", STAMP + DAY - 500)
        w.execute("UPDATE messages SET content='我已经到家了' WHERE msg_uid='f0_0'")
        upsert_message_doc(
            ix,
            msg_uid="f0_0",
            group_scope_id=3,
            ts_ms=STAMP + 1000,
            content="我已经到家了",
        )
        before = m.request("coverage", SCOPE)
        assert (before["pending"], before["changed"], before["new"]) == (2, 1, 1)
        print("late and edited", before["new"], before["changed"], flush=True)
        next_job = run(m, dict(REQUEST, start=""))
        assert next_job["processed"] == 2 and not next_job["drafts"]
        report = m.request("coverage", SCOPE)
        print(
            "coverage",
            report["complete"],
            report["total"],
            "pending",
            report["pending"],
            flush=True,
        )
        assert report["total"] == report["complete"] == 85 and report["pending"] == 0
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", required=True)
    p.parse_args()
    live()
