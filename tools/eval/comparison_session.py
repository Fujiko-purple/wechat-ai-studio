"""Only synthetic knowledge is sent through the local gateway. No group transcript is permitted."""

from __future__ import annotations

import argparse
from contextlib import closing
import os

from governance import VIEW_REQUEST, sample
from wxbot_studio.curator import manual, runner
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.ontology import repo
from wxbot_studio.storage.schema_world import utc_now_iso

SCOPE = dict(account=2, room=3)


def seed(w):
    a, b = [
        repo.create_object(w, "work", 3, {"title": n})
        for n in ("北岸来信", "星轨关卡手册")
    ]
    entries = []
    for book, body in (
        (a, "纸船从堤坝上滑下，舅舅终于想起三十年前当邮差的日子。"),
        (b, "移动铁轨使货车穿过北岸车站，取得第三关的隐藏星星。"),
    ):
        entries.append(
            repo.create_object(
                w,
                "chapter",
                3,
                dict(
                    title="北岸",
                    order_no=1,
                    content=body,
                    work_object_id=book,
                ),
            )
        )
    for name in ("巡检时间", "轮值记录"):
        entries.append(
            repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name=name,
                    entity_type="值班",
                    domain="值班",
                    summary="每周五傍晚六点交接展厅钥匙，确认照明和门锁后登记。",
                ),
            )
        )
    for oid in entries[2:]:
        for role in ("evidence", "origin"):
            w.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,?,?)",
                (oid, "m1", role, utc_now_iso()),
            )
    repo.create_object(
        w,
        "entity",
        4,
        dict(canonical_name="北岸", summary="外群专有", entity_type="测试"),
    )
    return entries


def request(ids):
    return dict(
        VIEW_REQUEST,
        compare_ids=ids,
        task=(
            "核对选中条目，用 overlaps 查看与第一项有关的线索。区分同名不同出处与疑似重复。"
            "说清关联消息去重后有几条，是否已读到原文，哪些仍需人工核对。"
        ),
    )


def live():
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("请为本次进程配置 STUDIO_EVAL_KEY")
    with sample() as (cfg, w), closing(OpenAICompatClient()) as client:
        provider = runner._provider(client)
        ids = seed(w)

        def call(messages):
            if any(
                term in str(messages)
                for term in (
                    "外群专有",
                    "绝不能发给模型",
                    "每周四读书会",
                    "群内长期约定",
                )
            ):
                raise AssertionError("scope or transcript leaked")
            return provider(messages)

        service = manual.Manual(cfg, llm=call, spawn=lambda f: f())
        before = w.execute("PRAGMA data_version").fetchone()[0]
        for group, expect in (
            (ids[:2], "建议分别保留"),
            (ids[2:], "疑似重复，待人工核对"),
        ):
            req = request(group)
            p = service.request("preview", req)
            run = service.request("start", dict(req, token=p["token"], consent=True))
            job = service.request("detail", dict(SCOPE, **run))
            tools = [
                e["tool"]
                for e in job["events"]
                if e["kind"] == "tool" and e["status"] == "ok"
            ]
            results = [f for f in job["findings"] if "comparison" in f]
            print(
                job["status"],
                job["usage"],
                tools,
                results and results[0]["title"],
                flush=True,
            )
            for event in job["events"]:
                if event["status"] == "error":
                    print(
                        event["kind"],
                        event.get("tool"),
                        event["summary"][:180],
                        flush=True,
                    )
            if job["status"] != "completed":
                print(job["summary"][:300])
            assert (
                job["status"] == "completed"
                and not job["drafts"]
                and not job["classes"]
            )
            assert (
                "overlaps" in tools
                and "inspect_many" in tools
                and "record_comparison" in tools
            )
            assert len(results) == 1
            print(results[0]["detail"][:380], flush=True)
            assert [s["criterion"] for s in results[0]["comparison"]["signals"]] == [
                "body" if group == ids[2:] else "name"
            ]
            assert results[0]["title"] == expect
            assert results[0]["comparison"]["unique_sources"] == int(group == ids[2:])
            assert w.execute("PRAGMA data_version").fetchone()[0] == before


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    live()
