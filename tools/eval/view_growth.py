"""Measure a growing catalogue with the same short question in two different contexts."""

from __future__ import annotations

from contextlib import closing
import argparse
import json
import os
from governance import sample, VIEW_REQUEST
from wxbot_studio.curator import (
    manifest,
    manual,
    runner,
    semantic_trial as semantic,
    view_trials,
    workspace,
    views as definitions,
    view_store,
)
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db

QUESTION = "那具体是什么反应？"
CASES = (
    ("刚才说的双人联调，二号手柄出了毛病。", "coop", "震动三秒"),
    ("阳台小组上周给茉莉换盆时叶片不对劲。", "garden", "叶尖变黄"),
    ("午饭换了家面馆，大家对新口味的评价呢？", None, None),
)


def view(key, name, desc, keyword):
    return dict(
        key=key,
        version=1,
        name=name,
        definition=dict(name=name, description=desc, match={"any": [keyword]}),
    )


def catalogue(count=80):
    labels = [
        "交接单",
        "剧本翻译",
        "烘焙手记",
        "社团票务",
        "晨跑",
        "长篇草稿",
        "单人试玩",
        "图书归还",
        "旧照片",
        "笔记整理",
        "纸雕展",
        "自行车维修",
        "配色练习",
        "原型讨论",
        "网络故障",
        "游园安排",
    ]
    group = [
        view(
            "v" + str(i),
            f"{labels[i % len(labels)]} · 第{i + 1}期",
            "仅收录本期明确资料",
            f"档案{i + 1}批",
        )
        for i in range(count)
    ]
    return group + [
        view("excluded", "双人联调过期记录", "已经停用", "旧测试"),
        view(
            "coop",
            "协作模式排错",
            "双人联调的手柄与控制器异常，排除普通游戏讨论",
            "雾汀内测",
        ),
        view(
            "garden",
            "园艺观察",
            "阳台小组的茉莉换盆与养护记录，排除小说情节",
            "木棉手记",
        ),
    ]


def seed(w, index):
    for name, description in [
        ("雾汀内测", "两名测试者同时进门时，二号控制器会持续震动三秒。"),
        ("木棉手记", "移栽的白花植株第二天出现叶尖变黄和边缘卷曲。"),
    ]:
        garden = repo.create_object(
            w,
            "entity",
            3,
            dict(canonical_name=name, entity_type="记录", summary=description),
        )
    repo.create_object(
        w,
        "entity",
        4,
        dict(canonical_name="雾汀内测", entity_type="记录", summary="不可见的干扰资料"),
    )
    refresh(w, index)
    return garden


def refresh(w, index):
    for row in indexer.list_objects(w):
        header, body = indexer.compose_object_text(row["object_type"], row)
        indexer.write_object_chunks(
            index,
            object_id=row["object_id"],
            scope_id=row["scope_id"],
            header=header,
            body=body,
            source_version=row["source_version"],
        )


def live():
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("请为当前进程配置 STUDIO_EVAL_KEY")
    with (
        sample() as (cfg, w),
        closing(db.connect(cfg.path("paths.index_db"))) as index,
        closing(OpenAICompatClient()) as client,
    ):
        garden = seed(w, index)
        call = runner._provider(client)
        scope = manifest.authorize(w, 2, 3)
        views = catalogue()
        views[-3]["archived"] = True
        before = 1_810_000_000_000
        counts = []
        failures = 0
        for step, (recent, expected, phrase) in enumerate((*CASES, CASES[1])):
            if step == 3:
                # Simulate a later clarification from the author. Do not rewrite the initial outcome.
                repo.update_object(
                    w,
                    garden,
                    1,
                    dict(
                        summary="阳台小组上周换盆的茉莉第二天出现叶尖变黄和边缘卷曲。"
                    ),
                    scope_set=scope,
                )
                refresh(w, index)
            stats = {}
            topics = semantic.available_views(
                views, question=QUESTION, recent=recent, stats=stats
            )

            def choose(cards, directions):
                payload = semantic.request(
                    QUESTION, recent, cards, directions, scope, before, scenario=True
                )
                assert not any(
                    s in str(payload)
                    for s in ("不可见的干扰", "蓝灯", "expected", "已经停用")
                )
                result = call(payload)
                counts.append(result.get("usage", {}).get("total_tokens"))
                try:
                    return semantic.parse(
                        result["content"], len(cards), len(directions)
                    )
                except ValueError:
                    shape = json.loads(result["content"])
                    if isinstance(shape, dict):
                        print(
                            "invalid response schema",
                            {
                                k: type(shape[k]).__name__
                                for k in ("picks", "views", "action")
                                if k in shape
                            },
                            "extra",
                            len(set(shape) - {"picks", "views", "action"}),
                            "stage",
                            int(bool(cards)) + 1,
                        )
                    raise

            # Isolate what a theme can recover when the direct search has no answer.
            try:
                first = choose([], topics)
                selected = [topics[i - 1] for i in first.views]
                extra = semantic.supplement(
                    w, index, scope, before, selected, [], question=QUESTION
                )
                final = choose(extra, []) if extra else first
                texts = [extra[i - 1].snippet for i, _ in final.picks]
                assert all(
                    view_trials._object(c) is not None and not c.msg_uid for c in extra
                )
                if step == 1:
                    print(
                        "weak version",
                        stats,
                        [t["key"] for t in selected],
                        final.action,
                        len(texts),
                        flush=True,
                    )
                    failures += int(bool(texts))
                    continue
                ok = (
                    (
                        len(texts) == 1
                        and phrase in texts[0]
                        and [t["key"] for t in selected] == [expected]
                    )
                    if expected
                    else not texts and not selected
                )
                failures += int(not ok)
                print(
                    expected,
                    stats,
                    [t["key"] for t in selected],
                    final.action,
                    len(texts),
                    "OK" if ok else "MISS",
                    flush=True,
                )
            except ValueError:
                print(expected, "invalid selector response", flush=True)
                failures += 1
        print(
            "calls",
            len(counts),
            "tokens",
            sum(n or 0 for n in counts),
            "misses",
            failures,
        )
        return int(bool(failures))


def prepare_session(cfg, w, count=80):
    with closing(db.connect(cfg.path("paths.index_db"))) as ix:
        seed(w, ix)
    scope = manifest.authorize(w, 2, 3)
    log = workspace.Journal(cfg.path("paths.world_db"))
    bucket = workspace.binding(w, scope)
    for t in catalogue(count):
        if t["key"] != "excluded":
            view_store.save(log, bucket, "", 0, definitions.normalize(t["definition"]))
    return dict(
        VIEW_REQUEST,
        object=1,
        test_target=True,
        semantic=True,
        contrast=True,
        contrast_question=QUESTION,
        contrast_contexts=[CASES[0][0], CASES[2][0]],
        task="请问‘那具体是什么反应？’。分别模拟刚才讨论协作模式手柄故障，以及讨论聚餐口味的上文，第二个正例直接问雾汀内测两人同时进门的反馈。执行同句换语境试查，关注实际入选和错误关联，别把模拟上文当作证据。",
    )


def live_session():
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("请为当前进程配置 STUDIO_EVAL_KEY")
    with sample() as (cfg, w), closing(OpenAICompatClient()) as client:
        request = prepare_session(cfg, w)
        provider = runner._provider(client)

        def call(messages):
            assert not any(
                s in str(messages) for s in ("不可见的干扰", "蓝灯", "绝不能发给模型")
            )
            answer = provider(messages)
            if len(messages) == 2 and "materials" in messages[-1]["content"]:
                try:
                    raw = json.loads(answer["content"])
                    if isinstance(raw, dict):
                        print(
                            "selector",
                            {
                                k: raw.get(k)
                                for k in ("action", "views", "picks")
                                if k in raw
                            },
                            flush=True,
                        )
                except ValueError:
                    print("malformed selector", flush=True)
            return answer

        m = manual.Manual(cfg, llm=call, spawn=lambda f: f())
        s = dict(account=2, room=3)
        before = w.execute("PRAGMA data_version").fetchone()[0]
        p = m.request("preview", request)
        j = m.request("start", dict(request, token=p["token"], consent=True))
        job = m.request("detail", dict(s, **j))
        print(job["status"], job["usage"], flush=True)
        for e in job["events"]:
            if e["kind"] in ("tool", "notice") or e["status"] == "error":
                print(e["status"], e["label"], e["summary"][:140], flush=True)
        assert job["status"] == "completed" and not job["drafts"]
        assert w.execute("PRAGMA data_version").fetchone()[0] == before
        rows = next(
            n["experiment"]["cases"] for n in job["findings"] if n.get("experiment")
        )
        assert (
            rows[0]["text"] == rows[2]["text"]
            and rows[0]["context"] != rows[2]["context"]
        )
        for r in rows:
            a = r["semantic"]
            print(
                r["text"],
                r["context"],
                a["catalogue"],
                a["status"],
                a.get("selected"),
                flush=True,
            )
        return int(
            not all(r["semantic"].get("selected") == r["positive"] for r in rows)
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--session", action="store_true")
    args = parser.parse_args()
    raise SystemExit(live_session() if args.session else live())
