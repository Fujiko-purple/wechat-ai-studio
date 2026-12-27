"""Live curator tool replay. Only synthetic records reach the configured local DeepSeek gateway."""

from __future__ import annotations

import argparse
from contextlib import closing
import os

from governance import BASE, MODEL, VIEW_REQUEST, sample, seed_projects
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.curator import manual, runner
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer, syncer
from wxbot_studio.storage import db

SCOPE = dict(room=3, account=2)


def long_work(world, cfg):
    ids = seed_projects(world)
    book = repo.create_object(
        world,
        "work",
        3,
        {"title": "辰港故事", "overview": "杜禾向老船工借了一枚旧钥匙。"},
    )
    # The position and the answer are kept out of the task. Reading the opening is insufficient.
    passage = "旧钟楼的第三声刚落下，杜禾把铜钥匙缝进了灰帆的下摆。"
    chapter = repo.create_object(
        world,
        "chapter",
        3,
        {
            "title": "夜航",
            "work_object_id": book,
            "order_no": 7,
            "content": "潮水打在防波堤上，石缝里的小蟹绕开浪花。\n" * 3560
            + passage
            + "\n破晓后的渔船顺流而下，等候码头的钟响。" * 3850,
            "chapter_summary": "杜禾夜里悄悄离开，后半章写出海。",
        },
    )
    with closing(db.connect(cfg.path("paths.index_db"))) as idx:
        with repo.transaction(idx):
            for row in indexer.list_objects(world):
                header, body = indexer.compose_object_text(row["object_type"], row)
                indexer.write_object_chunks(
                    idx,
                    object_id=row["object_id"],
                    scope_id=row["scope_id"],
                    header=header,
                    body=body,
                    source_version=row["source_version"],
                )
        syncer.IndexSyncer(world, idx).run_once()
    definition = {
        "name": "辰港故事资料",
        "description": "辰港的夜航和钥匙线索",
        "match": {"any": ["辰港", "夜航"]},
    }
    p = dispatch(cfg, "preview", dict(SCOPE, definition=definition))
    dispatch(
        cfg,
        "save",
        dict(SCOPE, key="", version=0, definition=p["definition"], token=p["token"]),
    )
    return chapter, passage, ids


def live(kind):
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("需要为本次进程配置 STUDIO_EVAL_KEY")
    with sample() as (cfg, w), closing(OpenAICompatClient()) as client:
        provider = runner._provider(client)

        def call(messages):
            assert "绝不能发给模型" not in str(messages)
            assert "外群专有" not in str(messages)
            if kind == "passage":
                assert "每周四读书会" not in str(messages)
            return provider(messages)

        service = manual.Manual(cfg, llm=call, spawn=lambda target: target())
        if kind == "passage":
            chapter, passage, _ = long_work(w, cfg)
            request = dict(
                VIEW_REQUEST,
                object=chapter,
                test_target=True,
                semantic=True,
                task=(
                    "找到《辰港故事》第七章，核实杜禾在哪里藏了铜钥匙。先用 catalog 查夜航，再以 read_passage 在该章节 content 定位铜钥匙并核对原文。"
                    "用 read_view 读已保存的辰港故事资料，用 test_retrieval 对这章进行两种问法和一个别的项目的反例试验，"
                    "对比原库和该视图。总结真实结论，含原文位置与检索是否通过。无需新建视图。"
                ),
            )
        else:
            request = dict(
                BASE,
                model=MODEL,
                verify_drafts=True,
                task=(
                    "依据原话核对蓝灯的含义，查过知识库后试拟本群梗草案。"
                    "用固定正例“蓝灯是什么意思”“读书会集合信号是什么”，反例“蓝灯台灯牌子是什么”“周四读书会书单”“蓝灯聚会改到几点”。"
                    "收到 draft 编号后请用 check_support 独立核验实际入选材料是否够回答。"
                    "保留试查结果，分别报告检索和证据判断。不要送审。"
                ),
            )
        before = w.execute("PRAGMA data_version").fetchone()[0]
        task = service.request(
            "start",
            dict(
                request,
                token=service.request("preview", request)["token"],
                consent=True,
            ),
        )
        j = service.request("detail", dict(SCOPE, **task))
        print(kind, j["status"], j["usage"], flush=True)
        seen = {}
        for e in j["events"]:
            if e["kind"] not in ("tool", "notice"):
                continue
            name = e["tool"]
            data = service.request("event", dict(SCOPE, **task, seq=e["seq"]))
            assert "外群专有" not in str(data)
            print(name, e["status"], e["summary"][:120], flush=True)
            if e["status"] == "ok":
                seen.setdefault(name, []).append(data["output"])
        assert w.execute("PRAGMA data_version").fetchone()[0] == before
        assert not w.execute("SELECT 1 FROM proposals").fetchone()
        assert j["status"] == "completed", j["summary"][:120]
        if kind == "passage":
            assert any(
                p.get("id") == chapter and passage in p.get("text", "")
                for p in seen.get("read_passage", [])
            )
            assert any(
                r.get("target") == chapter and r.get("assisted")
                for r in seen.get("test_retrieval", [])
            )
            results = [
                case
                for f in j["findings"]
                for case in f.get("experiment", {}).get("cases", [])
                if "semantic" in case
            ]
            print(
                "semantic",
                [
                    (
                        row["text"],
                        row["positive"],
                        row["baseline"]["selected"],
                        row["semantic"].get("selected"),
                        row["semantic"]["status"],
                    )
                    for row in results
                ],
                flush=True,
            )
            assert len(results) == 3 and seen.get("review_question")
            print(
                "located",
                "灰帆" in j["summary"],
                "compared",
                len(seen["test_retrieval"]),
                flush=True,
            )
        else:
            assert seen.get("check_support") and seen["check_support"][0]["cases"]
            print(
                "retained",
                len(j["drafts"]),
                "discarded",
                len(j["discarded"]),
                "retrieval",
                [r["trial"]["summary"] for r in seen.get("draft", [])],
                flush=True,
            )
            print(
                "support",
                [
                    (r["text"], r["supported"])
                    for r in seen["check_support"][0]["cases"]
                ],
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument(
        "--case", choices=["passage", "support", "both"], default="both"
    )
    args = parser.parse_args()
    for name in ("passage", "support") if args.case == "both" else (args.case,):
        live(name)
