"""Stress case for classification growth. Synthetic data only, no real config or groups."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os

from governance import MODEL, sample
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.curator import manual, manifest, view_store, views, workspace
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db

SCOPE = dict(account=2, room=3)
NEW = [
    (
        "二号机回放卡死",
        "测试反馈",
        "雾汀",
        "游戏开发双人联调时，进入回放后副机无响应。",
        True,
    ),
    (
        "地图标点错位",
        "测试反馈",
        "渡口",
        "测试发现码头的小地图标记显示在水面上。",
        True,
    ),
    (
        "树叶静止",
        "试玩记录",
        "风廊",
        "我刚试了新关卡，只要展开地图，所有的叶子就不飘了。",
        True,
    ),
    ("切换界面闪退", "故障记录", "渡口", "两组联调时，切换到背包就闪退。", True),
    ("快递延迟", "生活记录", "日常", "包裹要晚到一天。", False),
    ("茉莉吐芽", "观察记录", "阳台", "茉莉换盆十天后终于长出新芽。", False),
    ("桌面支架测试反馈", "日用品", "日常", "竖放手机时有些摇晃，夹得不够稳。", False),
    ("周末开黑", "玩家邀约", "日常", "新版本出来了，周末一起玩。", False),
]
# Two actual rule sets from prior runs on a different synthetic catalogue.
# No question labels or expected results are used to select rows or sent to the gateway.
BASE = dict(
    name="联调与反馈",
    description="跨项目的游戏开发内测、联调与排错记录，强调测试中出现的具体异常现象与复现线索。",
    match=dict(
        any=[
            "游戏开发",
            "内测",
            "联调",
            "测试反馈",
            "原型排错",
            "延迟",
            "触发器",
            "排错",
            "待测",
        ],
        none=["昨夜开黑", "游玩闲聊", "普通玩家", "植物", "换盆", "茉莉"],
    ),
)
FIXED = dict(
    name=BASE["name"],
    description="收录游戏中多人联调、内测与原型排错过程中产生的具体异常反馈，跨项目按领域组织；区别于无反馈的设计文稿、项目原型本身和普通玩家游玩闲聊。",
    match=dict(
        any=["联调", "内测", "测试反馈", "排错", "延迟", "重复发送"],
        none=["邀约", "开黑", "闲聊"],
    ),
)


def seed(cfg, world):
    scope = manifest.authorize(world, 2, 3)
    bucket = workspace.binding(world, scope)
    log = workspace.Journal(cfg.path("paths.world_db"))
    ref = view_store.save(log, bucket, "", 0, views.normalize(BASE))
    ref = view_store.save(
        log, bucket, ref["key"], ref["version"], views.normalize(FIXED)
    )
    expected = {}
    for name, category, domain, desc, wanted in NEW:
        oid = repo.create_object(
            world,
            "entity",
            3,
            dict(
                canonical_name=name, entity_type=category, domain=domain, summary=desc
            ),
        )
        expected[oid] = wanted
    repo.create_object(
        world,
        "entity",
        4,
        dict(canonical_name="外群隐藏回放", entity_type="联调", summary="其他群的资料"),
    )
    return dict(SCOPE, mode="catalog", model=MODEL, audit_view=ref), expected


def run(live=False):
    if live and not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("请在当前进程提供 STUDIO_EVAL_KEY")
    with sample() as (cfg, world):
        req, expected = seed(cfg, world)
        for version in (1, 2):
            members = dispatch(
                cfg, "read", dict(SCOPE, key=req["audit_view"]["key"], version=version)
            )
            picked = {r["id"] for g in members["groups"] for r in g["rows"]}
            print(
                "规则",
                version,
                "符合",
                sum((oid in picked) == answer for oid, answer in expected.items()),
                "/",
                len(expected),
            )
        if not live:
            return 0
        before = world.execute("PRAGMA data_version").fetchone()[0]
        m = manual.Manual(cfg, spawn=lambda fn: fn())
        pre = m.request("preview", req)
        if set(r["id"] for r in pre["audit"]["rows"]) != expected.keys():
            raise ValueError("unexpected sample")
        job = m.request("start", dict(req, token=pre["token"], consent=True))
        detail = m.request("detail", dict(SCOPE, **job))
        print("独立抽查", detail["status"], detail["summary"], detail["usage"])
        if detail["status"] != "completed":
            return 1
        assert world.execute("PRAGMA data_version").fetchone()[0] == before
        assert not world.execute("SELECT 1 FROM proposals").fetchone()
        assert not m.log.since(
            workspace.binding(world, manifest.authorize(world, 2, 3))
        )
        with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as check:
            assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        report = next(
            r["view_audit"] for r in detail["findings"] if r.get("view_audit")
        )
        correct = 0
        for row in report["rows"]:
            match = ("in" if expected[row["id"]] else "out") == row["pick"]
            correct += int(match)
            print(
                json.dumps(
                    dict(
                        title=row["item"]["title"],
                        pick=row["pick"],
                        reason=row["reason"],
                        ok=match,
                    ),
                    ensure_ascii=False,
                )
            )
        print("符合预期", correct, "/", len(expected))
        return int(correct != len(expected))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在虚构知识库上复测规则与独立分类核对")
    parser.add_argument(
        "--live",
        action="store_true",
        help="额外运行一次本机 DeepSeek 4.1 Flash 分类抽查",
    )
    raise SystemExit(run(parser.parse_args().live))
