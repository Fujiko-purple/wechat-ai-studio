"""A draft batch may guide an isolated semantic trial but cannot authorize new sources."""

from contextlib import closing
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools" / "eval"),
    str(ROOT / "tests" / "curator"),
]
from governance import seed_projects, sample, MODEL
from test_manual import SCOPE, service, refused, launch
from test_view_flow import prepare_demo, view
from wxbot_studio.curator import topic_probe, manifest
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db
from wxbot_studio.search import indexer

NEED = dict(action="gap", picks=[], views=[1])
OK = dict(action="use", picks=[dict(id=1, reason="direct")], views=[])
NO = dict(action="gap", picks=[], views=[])


def setup(cfg, w):
    ids = seed_projects(w)
    with closing(db.connect(cfg.path("paths.index_db"))) as index:
        for obj in indexer.list_objects(w):
            h, b = indexer.compose_object_text(obj["object_type"], obj)
            indexer.write_object_chunks(
                index,
                object_id=obj["object_id"],
                scope_id=obj["scope_id"],
                source_version=obj["source_version"],
                header=h,
                body=b,
            )
    run = prepare_demo(cfg)["id"]
    return ids, dict(
        SCOPE,
        mode="catalog",
        model=MODEL,
        probe_topics=dict(run=run, question="有哪些未关单的迭代？"),
    )


def outcome(job):
    return next(row["topic_probe"] for row in job["findings"] if "topic_probe" in row)


class Tests(unittest.TestCase):
    def test_bad_material_choice_shows_only_the_category_and_stops(self):
        from wxbot_studio.curator import semantic_trial, session

        for invalid, code in (
            ('{"action":"gap","views":[2],"picks":[]}', "selection_views"),
            ('{"action":"guess","views":[],"picks":[]}', "selection_action"),
            ('{"action":"use","views":[],"picks":[{"id":1,"reason":[]}]}', "selection_picks"),
            ('{"action":"use","views":[],"picks":[]}', "selection_picks"),
            ('{"action":"use","views":[]}', "fields"),
            ("private-output", "json"),
        ):
            with self.assertRaises(session.InvalidReview) as ctx:
                semantic_trial.parse(invalid, 1, 1)
            self.assertEqual(ctx.exception.code, code)
            self.assertNotIn("private-output", str(ctx.exception))
        with sample() as (cfg, world):
            _, req = setup(cfg, world)
            m = service(cfg, dict(NEED, views=["private-invalid-ref"]))
            job = launch(m, req)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(m.llm.calls, 1)
            event = next(e for e in job["events"] if e["kind"] == "model")
            self.assertIn("补查主题编号", event["summary"])
            self.assertNotIn("private-invalid-ref", str(job))
            self.assertFalse(any(e["tool"] == "query_topics" for e in job["events"]))

    def test_two_pass_probe_scoped_pure_and_review_does_not_see_labels(self):
        with sample() as (cfg, w):
            ids, req = setup(cfg, w)
            version = w.execute("PRAGMA data_version").fetchone()[0]

            def first(messages):
                prompt = str(messages)
                for hidden in (
                    "外群专有",
                    "以后每周四读书会",
                    "expected",
                    "should_include",
                    "固定样本",
                    "wxid_",
                    req["probe_topics"]["run"],
                ):
                    self.assertNotIn(hidden, prompt)
                self.assertIn("开发中项目", prompt)
                return NEED

            def second(messages):
                self.assertNotIn("开发中项目", str(messages))
                return OK

            m = service(cfg, first, second)
            pre = m.request("preview", req)
            self.assertEqual(pre["probe"]["topics"], ["开发中项目"])
            self.assertEqual(m.llm.calls, 0)
            job = launch(m, req)
            self.assertEqual(job["status"], "completed", job["summary"])
            test = outcome(job)
            self.assertEqual((test["selected"], m.llm.calls), (["开发中项目"], 2))
            self.assertGreater(test["extra"], 0)
            self.assertTrue(test["evidence"])
            self.assertTrue(all(s["id"] in ids[:5] for s in test["evidence"]))
            self.assertEqual(
                view(cfg, "suggestions")["groups"][0]["probes"][0]["id"], job["id"]
            )
            self.assertEqual(len(view(cfg, "catalog")["views"]), 2)
            self.assertFalse(job["drafts"] or job["classes"])
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], version)
            refused(
                lambda: m.request("submit", dict(SCOPE, id=job["id"], index=0)), 409
            )

    def test_ambiguous_question_can_skip_all_candidates(self):
        with sample() as (cfg, w):
            ids, req = setup(cfg, w)
            req["probe_topics"].update(
                question="排船什么意思", context="说起前面那个活动"
            )
            m = service(cfg, dict(action="clarify", picks=[], views=[]))
            result = launch(m, req)
            self.assertEqual(result["status"], "completed", result["summary"])
            info = outcome(result)
            self.assertTrue(info["original"])
            self.assertFalse(info["evidence"])
            self.assertEqual(m.llm.calls, 1)

    def test_unauthorized_or_invalid_probe_and_stale_catalogue_are_refused(self):
        with sample() as (cfg, w):
            ids, req = setup(cfg, w)
            m = service(cfg)
            pre = m.request("preview", req)
            for bad in (
                dict(task="xxx"),
                dict(mode="range"),
                dict(model="local"),
                dict(object=ids[0]),
            ):
                refused(lambda: m.request("preview", dict(req, **bad)))
            for bad in (
                dict(question=""),
                dict(context="wxid_private"),
                dict(target=ids[0]),
                dict(question="x" * 181),
            ):
                refused(
                    lambda: m.request(
                        "preview",
                        dict(req, probe_topics=dict(req["probe_topics"], **bad)),
                    )
                )
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            refused(lambda: m.request("start", dict(req, token=pre["token"])), 403)
            repo.update_object(w, ids[0], 1, dict(summary="又改版了"))
            refused(
                lambda: m.request("start", dict(req, token=pre["token"], consent=True)),
                409,
            )
            self.assertEqual(m.llm.calls, 0)

    def test_title_lookup_only_supplies_unambiguous_candidate_and_never_forces_use(
        self,
    ):
        with sample() as (cfg, w):
            ids, req = setup(cfg, w)
            self.assertFalse(topic_probe._mentioned("ag", "请问agi是什么"))
            self.assertTrue(topic_probe._mentioned("ag", "请问ag是什么"))
            inv = Inventory(w, manifest.authorize(w, 2, 3))
            with closing(db.connect(cfg.path("paths.index_db"), readonly=True)) as ix:
                results = topic_probe._title_candidates(
                    inv, ix, 9999999999999, "排船是什么意思", [], tuple(ids[:-1])
                )
                self.assertEqual(len(results), 1)
                self.assertFalse(
                    topic_probe._title_candidates(
                        inv,
                        ix,
                        9999999999999,
                        "排船是什么意思",
                        results,
                        tuple(ids[:-1]),
                    )
                )
                self.assertFalse(
                    topic_probe._title_candidates(
                        inv, ix, 9999999999999, "排船是什么意思", [], tuple(ids[:2])
                    )
                )
                inv.rows[ids[0]]["name"] = "AG"
                with patch.object(topic_probe, "_search", side_effect=AssertionError):
                    self.assertEqual(
                        topic_probe._title_candidates(
                            inv, ix, 1, "AGI 指什么", [], (ids[0],)
                        ),
                        [],
                    )
            job = launch(
                service(cfg, NO),
                dict(req, probe_topics=dict(req["probe_topics"], question="排船")),
            )
            self.assertFalse(outcome(job)["evidence"])

    def test_same_question_with_different_context_has_separate_history(self):
        with sample() as (cfg, w):
            _, req = setup(cfg, w)
            m = service(cfg, NO, NO, NO)
            old = launch(m, req)
            new = launch(m, req)
            other = launch(
                m,
                dict(
                    req,
                    probe_topics=dict(
                        req["probe_topics"], context="前面说到另一个项目"
                    ),
                ),
            )
            trials = view(cfg, "suggestions")["groups"][0]["probes"]
            self.assertEqual([t["id"] for t in trials], [other["id"], new["id"]])
            self.assertTrue(trials[0]["contextual"])
            self.assertEqual(trials[1]["previous"], [old["id"]])
            self.assertFalse(trials[0]["previous"])
            self.assertFalse(trials[1]["stale"])
            repo.update_object(
                w,
                next(iter(Inventory(w, manifest.authorize(w, 2, 3)).rows)),
                1,
                dict(summary="更新"),
            )
            self.assertTrue(view(cfg, "suggestions")["groups"][0]["probes"][0]["stale"])

    def test_output_uses_compiled_order_and_excerpts(self):
        with sample() as (cfg, w):
            _, req = setup(cfg, w)
            choose = dict(
                action="use",
                picks=[dict(id=i, reason="direct") for i in (1, 2)],
                views=[],
            )
            original = topic_probe.semantic.compile_selection
            expected = []

            def change(*args, **kwargs):
                trial = original(*args, **kwargs)
                items = [
                    i
                    for i in reversed(trial.packet.items)
                    if i.provenance.get("identity") in trial.raw
                ]
                self.assertEqual(len(items), 2)
                for i, item in enumerate(items):
                    items[i] = item.model_copy(
                        update={"content": "已编排的资料" + str(i)}
                    )
                    expected.append(
                        topic_probe.view_trials._object(
                            trial.raw[item.provenance["identity"]]
                        )
                    )
                trial.packet.items = items
                return trial

            req["probe_topics"]["question"] = "风廊原型和排船"
            with patch.object(
                topic_probe.semantic, "compile_selection", side_effect=change
            ):
                task = launch(service(cfg, choose), req)
            self.assertEqual(task["status"], "completed", task["summary"])
            evidence = outcome(task)["evidence"]
            self.assertEqual(
                [v["snippet"] for v in evidence], ["已编排的资料0", "已编排的资料1"]
            )
            self.assertEqual([v["id"] for v in evidence], expected)

    def test_unknown_decisions_fail_closed(self):
        with sample() as (cfg, w):
            _, req = setup(cfg, w)
            job = launch(service(cfg, dict(action="gap", picks=[], views=[88])), req)
            self.assertEqual(job["status"], "failed")
            self.assertFalse(job["drafts"] or job["classes"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
