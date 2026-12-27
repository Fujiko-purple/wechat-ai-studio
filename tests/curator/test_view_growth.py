"""Dynamic topic recall over many user-defined views and identical questions in different situations."""

from pathlib import Path
import sys
import unittest
from contextlib import closing

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2] / "tools" / "eval"),
    str(Path(__file__).parent),
]
from view_growth import catalogue, prepare_session, QUESTION, CASES, view, sample
from test_manual import service, launch, DONE, refused
from test_session import tool, interrupt
from test_question_review import cases, YES, NO, ADD
from wxbot_studio.curator import (
    semantic_trial as sem,
    evidence_tools,
    manifest,
    view_trials,
)
from wxbot_studio.storage import db
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer

QUERY = tool(
    "test_retrieval",
    target=1,
    positives=[QUESTION, "雾汀内测发生了什么"],
    negatives=[QUESTION],
    contexts=[CASES[0][0], CASES[2][0]],
)


class Tests(unittest.TestCase):
    def test_early_middle_late_equivalent_and_no_label_in_selector(self):
        group = catalogue(120)
        group[-3]["archived"] = True
        group.append(
            dict(
                key="not-a-topic",
                definition={"name": "全部", "match": {"kinds": ["entity"]}},
            )
        )
        group.append(
            dict(
                key="not-static",
                definition={
                    "name": "手柄",
                    "match": {"kinds": ["member"], "any": ["手柄"]},
                },
            )
        )
        for utterance, target, _ in CASES[:2]:
            first = next(e for e in group if e["key"] == target)
            others = [e for e in group if e["key"] != target]
            previous = None
            for split in (0, 39, 120):
                arranged = others[:split] + [first] + others[split:]
                stats = {}
                ranked = sem.available_views(
                    arranged, question=QUESTION, recent=utterance, stats=stats
                )
                keys = [t["key"] for t in ranked]
                self.assertEqual(keys[0], target)
                self.assertEqual(stats, dict(eligible=122, shown=24, limited=True))
                self.assertTrue(
                    set(keys).isdisjoint({"excluded", "not-static", "not-a-topic"})
                )
                self.assertEqual(keys, previous or keys)
                previous = keys
                prompt = sem.request(
                    QUESTION, utterance, [], ranked, None, 500, scenario=True
                )
                self.assertNotIn("expected", str(prompt))
                self.assertNotIn("不可见", str(prompt))
                self.assertNotIn("已经停用", str(prompt))
                self.assertNotIn('"key"', str(prompt))

    def test_field_only_views_compete_in_shortlist_without_manual_picks(self):
        entries = catalogue(90)
        for field, title in (("domains", "月面航线"), ("categories", "高空救援")):
            entries.append(
                dict(
                    key=field,
                    definition={"name": "往期资料", "match": {field: [title]}},
                )
            )
        keys = [
            r["key"]
            for r in sem.available_views(entries, question="月面航线里的高空救援过程")
        ]
        self.assertTrue({"domains", "categories"}.issubset(keys))

    def test_duplicate_rule_and_negative_terms_cannot_fill_entire_list(self):
        entries = [
            view(f"d{i}", f"雾汀内测 {i}", "雾汀内测", "雾汀内测") for i in range(48)
        ]
        entries.extend(catalogue(62))
        entries.append(view("real", "排障记录", "双人联调的控制器", "二号控制器"))
        entries.append(view("old", "排障记录副本", "双人联调的控制器", "二号控制器"))
        entries[-1]["definition"]["match"]["none"] = ["控制器"]
        rows = sem.available_views(
            entries, question="雾汀内测双人联调时控制器出了什么问题？"
        )
        keys = [e["key"] for e in rows]
        self.assertIn("real", keys)
        self.assertLessEqual(sum(k.startswith("d") for k in keys), 1)
        if "old" in keys:
            self.assertLess(keys.index("real"), keys.index("old"))

    def test_scenario_probes_separate_the_same_question_without_ground_truth(self):
        with sample() as (cfg, w):
            request = prepare_session(cfg, w, 34)

            def choose(msgs):
                text = str(msgs)
                self.assertIn(QUESTION, text)
                self.assertNotIn(CASES[2][0], text)
                self.assertIn(CASES[0][0], text)
                self.assertNotIn("expected", text)
                self.assertNotIn("检索试验", text)
                self.assertNotIn("不可见的干扰", text)
                self.assertNotIn("蓝灯", text)
                return YES if "震动三秒" in text else ADD

            def judge(msgs):
                return NO if CASES[2][0] in str(msgs) else YES

            def finish(msgs):
                text = str(msgs)
                if "管理员任务" in text:
                    return DONE
                return judge(msgs)

            m = service(cfg, QUERY, choose, finish, finish, finish, DONE)
            j = launch(m, request)
            self.assertEqual(j["status"], "completed", j["summary"])
            rows = cases(j)
            self.assertEqual(rows[0]["baseline"], rows[2]["baseline"])
            self.assertEqual(rows[0]["text"], rows[2]["text"])
            self.assertNotEqual(rows[0]["context"], rows[2]["context"])
            self.assertEqual(
                [r["semantic"].get("selected") for r in rows], [True, True, False]
            )
            self.assertEqual(rows[0]["semantic"]["catalogue"]["shown"], 24)
            self.assertEqual(rows[0]["semantic"]["catalogue"]["eligible"], 36)
            self.assertFalse(j["drafts"] or j["classes"])
            self.assertLessEqual(j["usage"]["calls"], 8)

    def test_invalid_contexts_and_request_binding(self):
        base = QUERY["arguments"]
        for override in (
            dict(contexts=["同样", "同样"]),
            dict(contexts=["同样", "同样？"]),
            dict(contexts=["第一句"]),
            dict(contexts=["甲", "secret=abc123"]),
            dict(contexts=["甲", False]),
            dict(contexts=["甲", ""]),
            dict(contexts="测试"),
            dict(negatives=["不是同一句"]),
        ):
            with self.assertRaises(manifest.Problem):
                evidence_tools._questions({**base, **override})
        with sample() as (cfg, w):
            req = prepare_session(cfg, w, 2)
            m = service(cfg)
            for bad in (dict(semantic=False), dict(contrast=1), dict(model="local")):
                refused(lambda: m.request("preview", {**req, **bad}))
            p = m.request("preview", req)
            self.assertTrue(p["contrast"])
            self.assertEqual(p["contrast_question"], QUESTION)
            self.assertEqual(p["contrast_contexts"], req["contrast_contexts"])
            refused(
                lambda: m.request(
                    "start",
                    dict(
                        req,
                        token=p["token"],
                        consent=True,
                        contrast_contexts=["新的话题", "两个话题"],
                    ),
                ),
                409,
            )
            for pair in (
                ["一样", "一样？"],
                ["缺第二项"],
                [False, "另一项"],
                ["明天", "secret=abc123"],
            ):
                refused(lambda: m.request("preview", dict(req, contrast_contexts=pair)))
            refused(
                lambda: m.request(
                    "start",
                    dict(
                        req,
                        token=p["token"],
                        consent=True,
                        contrast_question="另一种提问",
                    ),
                ),
                409,
            )
            refused(lambda: m.request("preview", dict(req, contrast=False)))
            refused(
                lambda: m.request(
                    "preview", dict(req, contrast_question="secret=abc123")
                )
            )
            refused(
                lambda: m.request(
                    "start",
                    dict(
                        req,
                        token=p["token"],
                        consent=True,
                        contrast=False,
                        contrast_question="",
                        contrast_contexts=[],
                    ),
                ),
                409,
            )
            self.assertFalse(m.llm.calls)

    def test_agent_cannot_substitute_its_example_for_a_confirmed_question(self):
        with sample() as (cfg, w):
            req = prepare_session(cfg, w, 1)
            wrong = tool(
                "test_retrieval",
                target=1,
                positives=["别的追问", "完整问法"],
                negatives=["别的追问"],
                contexts=req["contrast_contexts"],
            )
            m = service(cfg, wrong, DONE)
            j = launch(m, req)
            self.assertEqual(j["status"], "failed")
            self.assertTrue(any("逐字" in e["summary"] for e in j["events"]))
            self.assertFalse(any("experiment" in c for c in j["findings"]))

    def test_interruption_cannot_switch_question_protocol(self):
        with sample() as (cfg, w):
            req = prepare_session(cfg, w, 5)
            m = service(cfg, QUERY, interrupt)
            j = launch(m, req)
            self.assertEqual(j["status"], "failed")
            self.assertTrue(j["recovery"])
            refused(
                lambda: m.request(
                    "preview",
                    dict(
                        req,
                        contrast=False,
                        contrast_question="",
                        contrast_contexts=[],
                        parent=j["id"],
                        recover=True,
                    ),
                ),
                409,
            )
            refused(
                lambda: m.request(
                    "preview",
                    dict(req, contrast_question="新追问", parent=j["id"], recover=True),
                ),
                409,
            )

    def test_busy_view_looks_within_current_members_and_honors_excludes(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as ix,
        ):
            for n in range(40):
                repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name="调试册" + str(n),
                        entity_type="条目",
                        summary="月台测试 通常运行",
                    ),
                )
            name = "灯塔信号"
            sought = repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name=name,
                    entity_type="条目",
                    summary="月台测试 发现圆盘卡死",
                ),
            )
            blocked = repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name="误导项",
                    entity_type="条目",
                    summary="月台测试 灯塔信号圆盘卡死",
                ),
            )
            for o in indexer.list_objects(w):
                header, body = indexer.compose_object_text(o["object_type"], o)
                indexer.write_object_chunks(
                    ix,
                    object_id=o["object_id"],
                    scope_id=o["scope_id"],
                    header=header,
                    body=body,
                )
            entry = view("busy", "月台测试", "信号设备", "月台测试")
            entry["definition"]["match"]["exclude"] = [blocked]
            scope = manifest.authorize(w, 2, 3)
            hits = sem.supplement(
                w, ix, scope, 1810000000000, [entry], [], question="灯塔信号圆盘卡死"
            )
            ids = [view_trials._object(c) for c in hits]
            self.assertIn(sought, ids)
            self.assertNotIn(blocked, ids)
            self.assertLessEqual(len(hits), sem.MAX_EXTRA)
            self.assertFalse(any(c.msg_uid for c in hits))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.failures) + len(result.errors)
    print(result.testsRun - failed, "passed,", failed, "failed")
    raise SystemExit(int(bool(failed)))
