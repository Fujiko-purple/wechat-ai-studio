"""Opt-in Studio agent rehearsal, with an entirely synthetic catalogue. No real configuration or chats."""

from __future__ import annotations

import argparse
from contextlib import closing
import os

from governance import VIEW_REQUEST, sample, seed_projects
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.curator import manual, runner, views, manifest
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.ontology.repo import create_object, transaction

SCOPE = dict(account=2, room=3)


def catalogue(world):
    with transaction(world):
        wanted = seed_projects(world)
        # All names and labels are test data. This has representative size, not the user's distribution.
        negative = create_object(
            world,
            "entity",
            3,
            dict(canonical_name="渡口周末约局", entity_type="玩家邀约", summary="普通玩家今晚开黑打游戏。"),
        )
        for n in range(892):
            domain = ("读书札记", "园艺", "骑行", "读稿会", "音乐会", "旅行", "烘焙")[n % 7]
            create_object(
                world,
                "entity",
                3,
                dict(
                    canonical_name=f"{domain}第{n + 1}期",
                    entity_type="记录",
                    domain=domain,
                    summary=f"{domain}活动记录，等下一期通知。",
                ),
            )
        return wanted, negative


def inspect(service, cfg, job):
    info = service.request("detail", dict(SCOPE, **job))
    trace = info["events"]
    print(
        "status",
        info["status"],
        "usage",
        info["usage"],
        "events",
        len(trace),
        "checkpoint",
        bool(info["recovery"]),
        flush=True,
    )
    for e in trace:
        record = service.request("event", dict(SCOPE, id=info["id"], seq=e["seq"]))
        assert "外群专有" not in str(record)
        assert "绝不能发给模型" not in str(record)
        if e["kind"] in ("tool", "checkpoint", "notice") or e["status"] == "error":
            print(
                e["batch"], e["round"], e["tool"] or e["label"], e["status"], e["summary"][:120], flush=True
            )
    return info


def run(interrupt=False):
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("STUDIO_EVAL_KEY is required for an explicit live run")
    with sample() as (cfg, world), closing(OpenAICompatClient()) as client:
        wanted, other = catalogue(world)
        before = [tuple(row) for row in world.execute("SELECT * FROM curator_runs ORDER BY run_id")]
        real = runner._provider(client)
        simulated = []
        pending = []

        def call(messages):
            assert "外群专有" not in str(messages)
            assert "绝不能发给模型" not in str(messages)
            # Abort before sending a new request, after a validated classification is safely checkpointed.
            if interrupt and 'tool="classify"' in str(messages) and "draft_class" in str(messages):
                simulated.append(True)
                raise ConnectionError("simulated interruption")
            return real(messages)

        service = manual.Manual(cfg, llm=call, spawn=pending.append)

        def launch(req):
            p = service.request("preview", req)
            assert p["knowledge"] == 898
            job = service.request("start", dict(req, token=p["token"], consent=True))
            pending.pop()()
            return inspect(service, cfg, job)

        req = dict(
            VIEW_REQUEST,
            depth="standard",
            task="整理现有知识中的游戏开发资料，包括原型、测试反馈、项目用语和设计文稿，排除普通玩家邀约和闲聊。"
            "先盘点候选并试算新规则，核对真实正反例，再提出一个能持续匹配新记录的主题视图，按领域分组。",
        )
        result = launch(req)
        if interrupt:
            if not simulated or not result["recovery"] or not result["recovery"]["classes"]:
                raise SystemExit("Did not reach the planned interruption after classification")
            interrupt = False
            result = launch(dict(req, depth="extended", parent=result["id"], recover=True))
        assert not world.execute("SELECT 1 FROM proposals").fetchone()
        assert before == [tuple(row) for row in world.execute("SELECT * FROM curator_runs ORDER BY run_id")]
        assert len(dispatch(cfg, "catalog", SCOPE)["views"]) == 2
        if result["status"] != "completed" or not result["classes"]:
            raise SystemExit("No completed candidate: " + result["summary"][:120])
        unseen = create_object(
            world,
            "entity",
            3,
            dict(
                canonical_name="渡口改键反馈",
                entity_type="测试反馈",
                domain="渡口",
                summary="游戏开发外测发现改键冲突。",
            ),
        )
        for n, candidate in enumerate(result["classes"]):
            selected = dict(SCOPE, run=result["id"], **{"class": n})
            p = dispatch(cfg, "preview", selected)
            projected = dispatch(cfg, "map", selected)
            assert projected["draft"] and projected["counts"]["current"] == p["total"]
            hits = views.members(world, manifest.authorize(world, 2, 3), p["definition"])
            assert {r["id"] for g in p["groups"] for r in g["rows"]} <= hits
            assert wanted[5] not in hits and p["total"] == len(hits)
            print(
                "coverage",
                len(set(wanted[:4]) & hits),
                "/4",
                "new",
                unseen in hits,
                "forbidden",
                len({wanted[4], other} & hits),
                "foreign",
                wanted[5] in hits,
                "tested_rule",
                candidate.get("rule_test", {}).get("summary", "no"),
                "retested",
                candidate.get("rule_test", {}).get("retested", False),
                "self_check",
                candidate["test"]["summary"],
            )
        assert not world.execute("SELECT 1 FROM proposals").fetchone()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="合成 898 条知识，验证本机 DeepSeek 治理与恢复")
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--interrupt", action="store_true", help="在分类成功后模拟断线，重新确认并接续")
    run(parser.parse_args().interrupt)
