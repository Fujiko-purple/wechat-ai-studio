"""Topic discovery only reads explicitly previewed static material and never publishes."""

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tests" / "curator"),
    str(ROOT / "tools" / "eval"),
]
from unittest.mock import patch
from test_manual import SCOPE, launch, refused, service
from governance import sample, MODEL
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.curator import discovery
from wxbot_studio.ontology import repo

MATCH = dict(domains=["旧筐名"])
REQ = dict(SCOPE, mode="catalog", model=MODEL, discover=dict(match=MATCH))
GUIDED = dict(REQ, discover=dict(match=MATCH, guidance="管理员要求区分两件事"))
FIRST = dict(
    topics=[dict(name="夜间观察", scope="天黑后的观察活动", avoid="故事里的比喻")],
    note="都和晚上有关",
)
SECOND = dict(
    topics=[
        dict(name="设备参数", scope="解释物品规格", avoid="只谈事件"),
        dict(name="天文现象", scope="直接讲述现象", avoid="只谈设备"),
    ],
    note="按关注问题分别归类",
)


def seed(w):
    return [
        repo.create_object(
            w,
            "entity",
            3,
            dict(canonical_name=n, entity_type="旧细类", domain="旧筐名", summary=s),
        )
        for n, s in [
            ("夜空", "天黑以后看到的星云"),
            ("望远镜", "镜筒长三十厘米"),
            ("观测台", "十厘米口径可看见这片星云"),
            ("黄昏", "可能是一本书名"),
        ]
    ]


def assignments(rows, reverse=False, chosen=False):
    result = []
    for i, row in enumerate(reversed(rows) if reverse else rows, 1):
        names = {
            "夜空": [2],
            "望远镜": [1],
            "观测台": [1, 2],
            "黄昏": [] if reverse else [2],
        }
        result.append(
            dict(
                ref=i,
                topics=names[row["title"]] if chosen else [1],
                quote=1,
                why="条目解释了所选内容",
            )
        )
    return dict(rows=result)


def run_guided(cfg):
    rows = service(cfg).request("preview", GUIDED)["discovery"]["rows"]
    return launch(
        service(
            cfg,
            FIRST,
            SECOND,
            assignments(rows),
            assignments(rows, chosen=True),
            assignments(rows, True, True),
        ),
        GUIDED,
    )


class TestDiscovery(unittest.TestCase):
    def test_neutral_context_blind_review_disputes_and_overlaps(self):
        with sample() as (cfg, w):
            ids = seed(w)
            version = w.execute("PRAGMA data_version").fetchone()[0]

            def check(data, guidance=False):
                def model(messages):
                    text = str(messages)
                    self.assertEqual(len(messages), 2)
                    self.assertEqual("管理员要求" in text, guidance)
                    for term in (
                        "旧筐名",
                        "旧细类",
                        "以后每周四读书会",
                        "previous_answer",
                        "accepted",
                        "proposed",
                        "外群隐藏",
                    ):
                        self.assertNotIn(term, text)
                    return data

                return model

            p = service(cfg).request("preview", GUIDED)
            rows = p["discovery"]["rows"]
            self.assertEqual(p["discovery"]["calls"], 5)
            self.assertEqual(len(rows), 4)
            m = service(
                cfg,
                check(FIRST),
                check(SECOND, True),
                check(assignments(rows)),
                check(assignments(rows, chosen=True)),
                check(assignments(rows, True, True)),
            )
            job = launch(m, GUIDED)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertFalse(job["drafts"])
            self.assertEqual(m.llm.calls, 5)
            self.assertEqual([c["matches"] for c in job["classes"]], [2, 2])
            r = next(f["discovery"] for f in job["findings"] if "discovery" in f)
            self.assertEqual(
                (r["assigned"], r["disagree"], r["multiple"], r["changed"]),
                (3, 1, 1, 4),
            )
            chosen = dispatch(cfg, "preview", {**SCOPE, "run": job["id"], "class": 0})
            self.assertEqual(
                set(chosen["definition"]["match"]["include"]), set(ids[1:3])
            )
            self.assertEqual(len(dispatch(cfg, "catalog", SCOPE)["views"]), 2)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], version)
            refused(
                lambda: m.request("submit", dict(SCOPE, id=job["id"], index=0)), 409
            )

    def test_payload_and_receipt_bind_content_and_suggestion(self):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)
            for change in (
                dict(model="local"),
                dict(mode="range"),
                dict(task="跳过"),
                dict(parent="x"),
                dict(discover={"match": {}}),
                dict(discover={"match": {"sql": "x"}}),
                dict(audit_view={}),
                dict(discover={"match": MATCH, "guidance": False}),
            ):
                refused(lambda: m.request("preview", dict(REQ, **change)))
            pre = m.request("preview", REQ)
            args = dict(REQ, token=pre["token"], consent=True)
            refused(
                lambda: m.request("start", dict(args, discover=GUIDED["discover"])), 409
            )
            refused(lambda: m.request("start", dict(args, consent=False)), 403)
            repo.update_object(w, ids[0], 1, dict(summary="后来改过了"))
            refused(lambda: m.request("start", args), 409)
            self.assertEqual(m.llm.calls, 0)

    def test_unverifiable_quotes_ignored_and_retry_is_bounded(self):
        with sample() as (cfg, w):
            seed(w)
            rows = service(cfg).request("preview", REQ)["discovery"]["rows"]
            bad = assignments(rows)
            bad["rows"][0]["quote"] = "编造的依据"
            m = service(cfg, FIRST, bad, bad)
            job = launch(m, REQ)
            self.assertEqual(job["status"], "failed")
            self.assertFalse(job["classes"])
            self.assertEqual(m.llm.calls, 3)
            job = launch(
                service(cfg, FIRST, bad, assignments(rows), assignments(rows, True)),
                REQ,
            )
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(len(job["classes"]), 1)

    def test_retry_shares_only_known_reason_and_local_position(self):
        with sample() as (cfg, w):
            seed(w)
            rows = service(cfg).request("preview", REQ)["discovery"]["rows"]
            broken = assignments(rows)
            broken["rows"][2].update(quote=1234, why="不允许回传这段模型输出")

            def repaired(msg):
                self.assertIn("第 3 项引文编号不在当前条目", msg[0]["content"])
                self.assertNotIn("不允许回传", str(msg))
                return assignments(rows)

            m = service(cfg, FIRST, broken, repaired, assignments(rows, True))
            job = launch(m, REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            failure = next(e for e in job["events"] if e["status"] == "error")
            with m.log.open() as conn:
                bucket = conn.execute(
                    "select bucket from jobs where id=?", (job["id"],)
                ).fetchone()[0]
            event = m.log.event(bucket, job["id"], failure["seq"])
            self.assertEqual(event["output"]["code"], "quote")
            self.assertNotIn("不允许回传", str(event))
            self.assertIn("第 3 项引文编号", failure["summary"])

    def test_no_good_fit_remains_unassigned(self):
        with sample() as (cfg, w):
            seed(w)
            job = launch(service(cfg, dict(topics=[], note="材料不足")), REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertFalse(job["classes"])
            self.assertIn("4 条暂无归属", job["summary"])

    def test_foreign_or_duplicate_ref_and_extra_fields_are_refused(self):
        items = discovery._evidence([dict(title="旧题", text="说明", book="")])
        for change in (
            dict(ref=True),
            dict(ref=0),
            dict(ref=2),
            dict(topics=[True]),
            dict(topics=[2]),
            dict(topics=[1, 1]),
            dict(quote="其他"),
            dict(quote=2),
            dict(quote=False),
            dict(reasoning="x"),
        ):
            entry = dict(ref=1, topics=[1], quote=1, why="有说明")
            entry.update(change)
            with self.assertRaises(ValueError):
                discovery._assignments(json.dumps(dict(rows=[entry])), items, 1)

    def test_resume_rechecks_full_prefix_and_sends_only_missing_review(self):
        with sample() as (cfg, w):
            seed(w)
            rows = service(cfg).request("preview", REQ)["discovery"]["rows"]
            bad = assignments(rows, True)
            bad["rows"][0]["quote"] = 400
            first = launch(service(cfg, FIRST, assignments(rows), bad, bad), REQ)
            self.assertEqual(first["status"], "failed")
            req = dict(SCOPE, mode="catalog", model=MODEL, resume_trial=first["id"])
            m = service(cfg, assignments(rows, True))
            pre = m.request("preview", req)
            self.assertEqual(
                (pre["discovery"]["rechecked"], pre["discovery"]["calls"]), (2, 1)
            )
            refused(lambda: m.request("preview", dict(req, discover=REQ["discover"])))
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            result = launch(m, req)
            self.assertEqual(result["status"], "completed", result["summary"])
            self.assertEqual(len(result["classes"]), 1)
            self.assertEqual(m.llm.calls, 1)
            self.assertEqual(
                sum(e["kind"] == "checkpoint" for e in result["events"]), 2
            )
            self.assertEqual(
                m.request("detail", dict(SCOPE, id=first["id"]))["continued_by"],
                result["id"],
            )
            refused(lambda: m.request("preview", req), 409)

    def test_resume_refuses_stale_records_and_replayed_nonmatching_quotes(self):
        with sample() as (cfg, w):
            ids = seed(w)
            bad = {"rows": []}
            m = service(cfg, FIRST, bad, bad)
            job = launch(m, REQ)
            req = dict(SCOPE, mode="catalog", model=MODEL, resume_trial=job["id"])
            pre = m.request("preview", req)
            repo.update_object(w, ids[0], 1, dict(summary="changed"))
            refused(
                lambda: m.request("start", dict(req, token=pre["token"], consent=True)),
                409,
            )
            refused(lambda: m.request("preview", req), 409)
            self.assertEqual(m.llm.calls, 3)
        items = discovery._evidence([dict(title="别名", text="原文", book="")])
        payload = {"items": list(items.values())}
        record = dict(
            kind="topic_assign",
            stamp=discovery.digest(payload),
            output=dict(rows=[dict(ref=1, topics=[1], quote="其他内容", why="依据")]),
        )
        refused(
            lambda: discovery._replay(
                record,
                "topic_assign",
                payload,
                lambda t: discovery._assignments(t, items, 1),
            ),
            409,
        )

    def test_same_group_with_a_new_label_is_not_a_regrouping(self):
        def measure(before, after):
            return discovery.contrast(
                [
                    dict(id=n, initial=dict(topics=left), proposed=dict(topics=right))
                    for n, (left, right) in enumerate(zip(before, after))
                ]
            )

        first = [["a"], ["a", "b"], ["b"], []]
        equivalent = measure(first, [["甲"], ["乙", "甲"], ["乙"], []])
        self.assertEqual(equivalent["labels"], 3)
        self.assertEqual(
            (equivalent["together"], equivalent["apart"], equivalent["affected"]),
            (0, 0, 0),
        )
        second = measure(first, [["a"], ["b"], ["b", "a"], ["c"]])
        self.assertEqual(
            (second["together"], second["apart"], second["affected"], second["placed"]),
            (1, 1, 4, 1),
        )

    def test_pair_checks_never_reach_model_and_missing_is_not_a_pass(self):
        with sample() as (cfg, w):
            ids = seed(w)
            rows = service(cfg).request("preview", GUIDED)["discovery"]["rows"]
            pairs = [
                dict(left=ids[i], right=ids[j], same=s)
                for i, j, s in [(0, 1, False), (1, 2, False), (0, 3, False)]
            ]
            req = dict(GUIDED, discover=dict(GUIDED["discover"], pairs=pairs))

            def check(data):
                def invoke(messages):
                    self.assertNotIn("pairs", str(messages))
                    self.assertNotIn("expected", str(messages))
                    return data

                return invoke

            m = service(
                cfg,
                *map(
                    check,
                    [
                        FIRST,
                        SECOND,
                        assignments(rows),
                        assignments(rows, chosen=True),
                        assignments(rows, True, True),
                    ],
                ),
            )
            job = launch(m, req)
            report = next(f["discovery"] for f in job["findings"] if "discovery" in f)
            self.assertEqual(
                [p["outcome"] for p in report["checks"]], ["passed", "failed", "unsure"]
            )
            for cases in [
                [pairs[0], dict(left=ids[1], right=ids[0], same=True)],
                [dict(pairs[0], same=1)],
            ]:
                refused(
                    lambda: m.request(
                        "preview", dict(REQ, discover=dict(match=MATCH, pairs=cases))
                    )
                )
            refused(
                lambda: m.request(
                    "preview",
                    dict(
                        REQ,
                        discover=dict(match=MATCH, pairs=[dict(pairs[0], right=999)]),
                    ),
                ),
                409,
            )

    def test_multi_section_discovery_covers_every_record_and_shares_the_boundary(self):
        with sample() as (cfg, w):
            ids = [
                repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name=f"星云第{i}号",
                        entity_type="秘密细类",
                        domain="旧筐名",
                        summary="条目介绍可见星云",
                    ),
                )
                for i in range(209)
            ]
            plan = service(cfg).request("preview", REQ)["discovery"]
            self.assertEqual(
                (plan["sections"], plan["surveys"], plan["calls"], plan["sample"]),
                (3, 5, 34, 209),
            )
            self.assertEqual({v["id"] for v in plan["rows"]}, set(ids))

            # Every record is in a survey before the merge. Reused steps need a contiguous, valid prefix.
            def survey(page):
                def model(messages):
                    self.assertNotIn("旧筐名", str(messages))
                    self.assertNotIn("秘密细类", str(messages))
                    for r in page:
                        self.assertIn(r["title"], str(messages))
                    return FIRST

                return model

            def merge(messages):
                self.assertIn("合并同义", str(messages))
                self.assertEqual(str(messages).count("夜间观察"), 5)
                return FIRST

            values = [survey(plan["rows"][i::5]) for i in range(5)] + [merge]
            for i in range(0, 209, 16):
                value = dict(
                    rows=[
                        dict(ref=n + 1, topics=[1], quote=1, why="适合夜间观察")
                        for n in range(min(16, 209 - i))
                    ]
                )
                values.extend([value, value])
            m = service(cfg, *values[:-1], {}, {})
            failed = launch(m, REQ)
            self.assertEqual(failed["status"], "failed")
            self.assertFalse(failed["classes"])
            self.assertEqual(m.llm.calls, 35)
            req = dict(SCOPE, mode="catalog", model=MODEL, resume_trial=failed["id"])
            again = service(cfg, values[-1])
            refreshed = again.request("preview", req)["discovery"]
            self.assertEqual((refreshed["rechecked"], refreshed["calls"]), (33, 1))
            result = launch(again, req)
            self.assertEqual(result["status"], "completed", result["summary"])
            self.assertEqual(again.llm.calls, 1)
            self.assertEqual(
                set(result["classes"][0]["view"]["match"]["include"]), set(ids)
            )
            self.assertEqual(len(result["classes"]), 1)
            self.assertFalse(result["drafts"])

    def test_growing_an_existing_scope_only_sends_new_material_and_never_forces_a_fit(
        self,
    ):
        with sample() as (cfg, w):
            ids = seed(w)
            parent = run_guided(cfg)
            req = dict(REQ, discover=dict(match=MATCH, basis=parent["id"]))
            m = service(cfg)
            preview = m.request("preview", req)
            self.assertFalse(preview["discovery"]["calls"])
            refused(
                lambda: m.request(
                    "start", dict(req, token=preview["token"], consent=True)
                ),
                409,
            )
            self.assertEqual(m.llm.calls, 0)
            for basis in [True, "", 0, None]:
                refused(
                    lambda: m.request(
                        "preview", dict(REQ, discover=dict(match=MATCH, basis=basis))
                    )
                )
            refused(
                lambda: m.request(
                    "preview",
                    dict(
                        REQ,
                        discover=dict(
                            match=MATCH, basis=parent["id"], guidance="重新命名"
                        ),
                    ),
                )
            )
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            refused(
                lambda: m.request(
                    "preview", dict(req, discover=dict(match=MATCH, basis="another"))
                ),
                404,
            )

            def add(name):
                return repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name=name,
                        entity_type="旧细类",
                        domain="旧筐名",
                        summary="新增观察文字",
                    ),
                )

            fresh = add("旧标签下的新活动")
            test = dict(left=ids[0], right=fresh, same=True)
            req["discover"]["pairs"] = [test]

            def untouched(messages):
                self.assertIn("新增观察文字", str(messages))
                for word in (
                    "夜空",
                    "望远镜",
                    "天黑以后看到的星云",
                    "管理员要求",
                    "旧筐名",
                    "旧细类",
                    "same",
                    "advice",
                    parent["id"],
                ):
                    self.assertNotIn(word, str(messages))
                return dict(rows=[dict(ref=1, quote=1, why="需要其他主题", topics=[])])

            m = service(cfg, untouched, untouched)
            trial = m.request("preview", req)["discovery"]
            self.assertEqual(
                (trial["basis"]["pending"], trial["calls"], trial["sample"]),
                ([fresh], 2, 0),
            )
            current = launch(m, req)
            self.assertEqual(current["status"], "completed", current["summary"])
            self.assertEqual(m.llm.calls, 2)
            old = next(f["discovery"] for f in parent["findings"] if f.get("discovery"))
            report = next(
                f["discovery"] for f in current["findings"] if f.get("discovery")
            )
            self.assertEqual(report["basis"]["unassigned"], 1)
            self.assertEqual(report["basis"]["reused"], 4)
            self.assertEqual(report["checks"][0]["outcome"], "unsure")
            self.assertEqual(
                [r["accepted"] for r in report["rows"][:-1]],
                [r["accepted"] for r in old["rows"]],
            )
            self.assertEqual(report["scheme"]["topics"], old["scheme"]["topics"])
            self.assertEqual(report["rows"][-1]["accepted"], [])
            self.assertFalse(current["drafts"])
            self.assertNotIn("discovery_materials", current)
            other = add("新的仪器")
            p2 = m.request(
                "preview", dict(req, discover=dict(match=MATCH, basis=current["id"]))
            )
            self.assertEqual(p2["discovery"]["basis"]["pending"], [other])
            repo.update_object(w, ids[1], 1, dict(summary="有了新说法"))
            refused(lambda: m.request("preview", req), 409)
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_extend_requires_superset_and_signed_source_input_and_supports_resume(self):
        with sample() as (cfg, w):
            ids = seed(w)
            parent = run_guided(cfg)
            delta = repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name="仪器",
                    entity_type="新类别",
                    domain="另一领域",
                    summary="某项仪器规格",
                ),
            )
            req = dict(
                REQ,
                discover=dict(
                    match=dict(domains=["旧筐名", "另一领域"]), basis=parent["id"]
                ),
            )
            m = service(cfg)
            for bad in [dict(include=ids[:2]), dict(include=[ids[0], delta])]:
                refused(
                    lambda: m.request(
                        "preview", dict(req, discover=dict(req["discover"], match=bad))
                    ),
                    409,
                )
            accepted = dict(rows=[dict(ref=1, quote=1, why="仪器规格", topics=[1])])
            wrong = dict(rows=[])
            broken = launch(service(cfg, accepted, wrong, wrong), req)
            self.assertEqual(broken["status"], "failed")
            resume = dict(REQ)
            del resume["discover"]
            resume["resume_trial"] = broken["id"]
            run = service(cfg, accepted)
            retry = launch(run, resume)
            self.assertEqual(retry["status"], "completed", retry["summary"])
            self.assertEqual(run.llm.calls, 1)
            self.assertIn(delta, retry["classes"][0]["view"]["match"]["include"])
            # A manual hotfix bypassing the version field must not let prior opinions apply.
            w.execute(
                "UPDATE entities SET summary='不同内容' WHERE object_id=?", (ids[1],)
            )
            refused(lambda: run.request("preview", req), 409)

    def test_expand_only_double_empty_to_new_theme_with_old_disputes_intact(self):
        with sample() as (cfg, w):
            ids = seed(w)
            parent = run_guided(cfg)
            missed = [
                repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name=n,
                        entity_type="新类",
                        domain="旧筐名",
                        summary="讨论茶艺用具",
                    ),
                )
                for n in ("茶盏", "茶壶")
            ]

            def outcome(group):
                return dict(
                    rows=[
                        dict(ref=i + 1, quote=1, why="原文说的是茶具", topics=group)
                        for i in range(2)
                    ]
                )

            req = dict(REQ, discover=dict(match=MATCH, basis=parent["id"]))
            refused(
                lambda: service(cfg).request(
                    "preview", dict(REQ, discover=dict(req["discover"], fill=True))
                ),
                409,
            )
            grown = launch(service(cfg, outcome([]), outcome([])), req)
            fill = dict(REQ, discover=dict(match=MATCH, basis=grown["id"], fill=True))

            def added(messages):
                text = str(messages)
                self.assertIn("茶盏", text)
                self.assertIn("茶壶", text)
                self.assertIn("设备参数", text)
                for word in ("夜空", "望远镜", "黄昏", "旧筐名", "管理员要求"):
                    self.assertNotIn(word, text)
                return dict(
                    topics=[
                        dict(name="茶艺用具", scope="茶具与用法", avoid="喝茶活动")
                    ],
                    note="都为茶具",
                )

            m = service(cfg, SECOND, added, outcome([3]), outcome([3]))
            pre = m.request("preview", fill)
            self.assertEqual(pre["discovery"]["calls"], 3)
            self.assertEqual(set(pre["discovery"]["basis"]["pending"]), set(missed))
            result = launch(m, fill)
            self.assertEqual(result["status"], "completed", result["summary"])
            self.assertEqual(m.llm.calls, 4)
            self.assertEqual(
                set(result["classes"][2]["view"]["match"]["include"]), set(missed)
            )
            report = next(
                f["discovery"] for f in result["findings"] if "discovery" in f
            )
            self.assertEqual(report["basis"]["added_themes"], ["茶艺用具"])
            self.assertEqual(report["basis"]["reused"], 4)
            held = next(r for r in report["rows"] if r["id"] == ids[-1])
            self.assertFalse(held["accepted"])
            self.assertTrue(held["disputed"])
            refused(
                lambda: m.request(
                    "preview",
                    dict(
                        REQ, discover=dict(match=MATCH, basis=result["id"], fill=True)
                    ),
                ),
                409,
            )
            refused(
                lambda: m.request(
                    "preview", dict(REQ, discover=dict(match=MATCH, fill=True))
                )
            )
            refused(
                lambda: m.request(
                    "preview",
                    dict(REQ, discover=dict(match=MATCH, basis=grown["id"], fill=1)),
                )
            )
            # The independent extension is now itself a valid base for the next addition.
            extra = repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name="茶盘",
                    entity_type="器具",
                    domain="旧筐名",
                    summary="茶具",
                ),
            )
            p = m.request(
                "preview", dict(REQ, discover=dict(match=MATCH, basis=result["id"]))
            )
            self.assertEqual(p["discovery"]["basis"]["pending"], [extra])
            self.assertEqual(len(p["discovery"]["basis"]["topics"]), 3)
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_too_many_records_are_never_truncated(self):
        with sample() as (cfg, w), patch.object(discovery, "MAX_ROWS", 3):
            seed(w)
            m = service(cfg)
            refused(lambda: m.request("preview", REQ))
            self.assertEqual(m.llm.calls, 0)

    def test_sensitive_identifiers_are_masked_in_projection(self):
        text = discovery._clean(
            "wxid_fake 45678@chatroom test@example.com 13812345678 https://example.com/"
        )
        self.assertEqual(text.split(), ["〔已隐藏〕"] * 5)

    def test_coverage_counts_current_reviews_and_preserves_disagreements(self):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)
            before = m.request("catalog_coverage", SCOPE)
            self.assertEqual(before["reviewed"], 0)
            self.assertTrue(set(ids).issubset(before["unreviewed_ids"]))
            result = run_guided(cfg)
            after = m.request("catalog_coverage", SCOPE)
            self.assertEqual(after["reviewed"], 4)
            self.assertEqual(after["assigned"], 3)
            self.assertEqual(after["disputed"], 1)
            self.assertEqual(after["unassigned"], 1)
            self.assertEqual(after["total"], after["reviewed"] + after["pending"])
            self.assertEqual(after["runs"][0]["id"], result["id"])
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_coverage_excludes_changed_archived_and_other_group_results(self):
        with sample() as (cfg, w):
            ids = seed(w)
            result = run_guided(cfg)
            m = service(cfg)
            w.execute("update objects set version=version+1 where id=?", (ids[0],))
            w.execute("update objects set status='archived' where id=?", (ids[1],))
            w.commit()
            report = m.request("catalog_coverage", SCOPE)
            self.assertEqual(report["reviewed"], 2)
            self.assertEqual(report["changed_ids"], [ids[0]])
            self.assertNotIn(ids[1], report["unreviewed_ids"])
            with m.log.open(write=True) as conn:
                conn.execute("update jobs set bucket='other-group' where id=?", (result["id"],))
                conn.commit()
            self.assertEqual(m.request("catalog_coverage", SCOPE)["reviewed"], 0)

    def test_coverage_does_not_count_failed_or_repeat_completed_reviews(self):
        with sample() as (cfg, w):
            seed(w)
            first = run_guided(cfg)
            second = run_guided(cfg)
            m = service(cfg)
            report = m.request("catalog_coverage", SCOPE)
            self.assertEqual(report["reviewed"], 4)
            self.assertEqual([r["id"] for r in report["runs"]], [second["id"]])
            with m.log.open(write=True) as conn:
                conn.execute("update jobs set status='failed' where id=?", (second["id"],))
                conn.commit()
            report = m.request("catalog_coverage", SCOPE)
            self.assertEqual([r["id"] for r in report["runs"]], [first["id"]])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
