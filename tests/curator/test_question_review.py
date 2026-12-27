"""The curator can compare a probe only under the operator's preview scope."""

import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_evidence_tools import (
    library,
    VIEW_REQUEST,
    tool,
    PROBE,
    service,
    launch,
    DONE,
    save,
    workspace,
    event,
    interrupt,
    recover,
    refused,
)
from test_manual import sample
from wxbot_studio.curator import semantic_trial, manifest
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db
from contextlib import closing


YES = dict(action="use", picks=[dict(id=1, reason="direct")], views=[])
NO = dict(action="gap", picks=[], views=[])
ADD = dict(NO, views=[1])
QUERY = tool(
    "test_retrieval",
    target=1,
    positives=["某个新作在做什么", "风廊原型"],
    negatives=["蓝灯"],
)
REQUEST = dict(VIEW_REQUEST, object=1, test_target=True, semantic=True)


def register(cfg, w, inv):
    log = workspace.Journal(cfg.path("paths.world_db"))
    bucket = workspace.binding(w, inv.scope)
    view = save(log, bucket, "项目制作", dict(any=["风廊原型"]))
    return log, bucket, view


def cases(job):
    return next(
        f["experiment"]["cases"] for f in job["findings"] if f.get("experiment")
    )


class Tests(unittest.TestCase):
    def test_semantic_membership_is_a_direction_not_an_answer(self):
        with library() as (cfg, w, index, ids, inv):
            log, bucket, view = register(cfg, w, inv)

            def authorize(messages):
                self.assertEqual(len(messages), 2)
                self.assertIn("项目制作", str(messages))
                for marker in [
                    "每周四读书会",
                    "外群专有",
                    "target",
                    "positives",
                    "negatives",
                    "baseline",
                    "某个新作在做什么？",
                    view["key"],
                    "风廊的上次任务",
                ]:
                    self.assertNotIn(marker, str(messages))
                return ADD

            m = service(cfg, QUERY, authorize, YES, YES, NO, DONE)
            req = REQUEST
            before = w.execute("PRAGMA data_version").fetchone()[0]
            j = launch(m, req)
            self.assertEqual(j["status"], "completed", j["summary"])
            c = cases(j)
            self.assertFalse(c[0]["baseline"]["selected"])
            result = c[0]["semantic"]
            self.assertEqual(result["views"][0]["name"], "项目制作")
            self.assertFalse(result["first_pass"]["selected"])
            self.assertEqual(result["extra"], 1)
            self.assertEqual(result["extra_kept"], 1)
            self.assertTrue(result["selected"])
            self.assertIn("解谜项目", result["excerpt"])
            self.assertEqual(
                [x["semantic"]["selected"] for x in c], [True, True, False]
            )
            self.assertEqual(j["usage"]["calls"], 6)
            steps = [e for e in j["events"] if e.get("tool") == "review_question"]
            self.assertEqual(len(steps), 4)
            self.assertTrue(all(e["requested_by"] == "policy" for e in steps))
            self.assertIn("补查", event(m, j, steps[0])["output"]["summary"])
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], before)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertFalse(log.receipts(bucket))

    def test_extra_lookups_without_adoption_are_counted_separately(self):
        with library() as (cfg, w, index, ids, inv):
            register(cfg, w, inv)
            m=service(cfg, QUERY, ADD, NO, YES, NO, DONE)
            job=launch(m, REQUEST)
            result=cases(job)[0]["semantic"]
            self.assertFalse(result["selected"])
            self.assertEqual((result["extra"],result["extra_kept"]),(1,0))

    def test_unauthorized_model_tool_request_does_not_activate_review(self):
        with library() as (cfg, w, index, ids, inv):
            task = tool("review_question", case=1, stage=1)
            m = service(cfg, task, PROBE, DONE)
            req = dict(REQUEST, semantic=False)
            p = m.request("preview", req)
            self.assertFalse(p["semantic"])
            refused(lambda: m.request("preview", dict(req, semantic="true")))
            refused(lambda: m.request("preview", dict(REQUEST, test_target=False)))
            refused(
                lambda: m.request(
                    "start", dict(REQUEST, token=p["token"], consent=True)
                ),
                409,
            )
            j = launch(m, req)
            self.assertEqual(j["status"], "completed")
            self.assertEqual(j["usage"]["calls"], 3)
            self.assertTrue(
                any(
                    e["status"] == "error" and e.get("tool") == "review_question"
                    for e in j["events"]
                )
            )
            self.assertFalse(any("semantic" in row for row in cases(j)))

    def test_invalid_number_does_not_erase_lexical_result_or_fabricate_no_hit(self):
        with library() as (cfg, w, index, ids, inv):
            register(cfg, w, inv)
            wrong = dict(YES, picks=[dict(id=999, reason="direct")])
            j = launch(service(cfg, PROBE, wrong, wrong, wrong, DONE), REQUEST)
            self.assertEqual(j["status"], "completed", j["summary"])
            self.assertTrue(cases(j)[0]["baseline"]["selected"])
            for row in cases(j):
                self.assertEqual(row["semantic"]["status"], "unavailable")
                self.assertNotIn("selected", row["semantic"])
            self.assertEqual(
                len(
                    [
                        e
                        for e in j["events"]
                        if e["kind"] == "model" and e["status"] == "error"
                    ]
                ),
                3,
            )

    def test_resume_second_selector_is_bound_to_same_inputs(self):
        with library() as (cfg, w, index, ids, inv):
            register(cfg, w, inv)
            job = launch(service(cfg, QUERY, ADD, interrupt), REQUEST)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["recovery"]["tools"], 2)
            self.assertFalse([f for f in job["findings"] if f.get("experiment")])
            resume = recover(job, REQUEST)
            m = service(cfg, YES, YES, NO, DONE)
            refused(lambda: m.request("preview", dict(resume, semantic=False)), 409)
            j = launch(m, resume)
            self.assertEqual(j["status"], "completed", j["summary"])
            self.assertEqual(j["usage"]["calls"], 4)
            self.assertTrue(cases(j)[0]["semantic"]["selected"])

    def test_changed_rules_cancel_an_inflight_selection(self):
        with library() as (cfg, w, index, ids, inv):
            log, bucket, v = register(cfg, w, inv)

            def change(messages):
                save(log, bucket, "项目制作", dict(any=["游戏开发"]), previous=v)
                return YES

            m = service(cfg, QUERY, ADD, change, DONE)
            j = launch(m, REQUEST)
            self.assertEqual(j["status"], "failed")
            self.assertIn("变化", j["summary"])
            self.assertFalse([f for f in j["findings"] if f.get("experiment")])
            refused(lambda: m.request("preview", recover(j, REQUEST)), 409)

    def test_scope_is_rechecked_after_model_changes_and_work_cannot_publish(self):
        with library() as (cfg, w, index, ids, inv):
            register(cfg, w, inv)

            def archive(messages):
                w.execute("UPDATE objects SET status='archived' WHERE id=1")
                return YES

            j = launch(service(cfg, QUERY, ADD, archive, DONE), REQUEST)
            self.assertEqual(j["status"], "failed")
            self.assertFalse(any(f.get("experiment") for f in j["findings"]))

    def test_limit_one_topic_with_many_repeated_chapter_hits(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as index,
        ):
            scope = manifest.authorize(w, 2, 3)
            book = repo.create_object(
                w, "work", 3, dict(title="旧码头", overview="接力试读的章节")
            )
            for n in range(1, 12):
                repo.create_object(
                    w,
                    "chapter",
                    3,
                    dict(
                        title=f"试读{n}",
                        work_object_id=book,
                        order_no=n,
                        content="\n".join(
                            "旧码头记录" + str(i) + "有很多相似材料。" * 4
                            for i in range(80)
                        ),
                    ),
                )
            with repo.transaction(index):
                for obj in indexer.list_objects(w):
                    h, b = indexer.compose_object_text(obj["object_type"], obj)
                    indexer.write_object_chunks(
                        index,
                        object_id=obj["object_id"],
                        scope_id=obj["scope_id"],
                        header=h,
                        body=b,
                        source_version=obj["source_version"],
                    )
            direction = [
                dict(definition={"name": "码头", "match": {"any": ["旧码头", "试读"]}})
            ]
            more = semantic_trial.supplement(w, index, scope, 2**60, direction, [])
            self.assertGreater(len(more), 0)
            self.assertLessEqual(len(more), 8)
            counts = Counter(c.provenance.get("parent_id", c.object_id) for c in more)
            self.assertLessEqual(max(counts.values()), 2)
            self.assertTrue(all(not c.msg_uid for c in more))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
