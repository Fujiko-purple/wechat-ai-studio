"""A membership audit checks a saved version once without giving the model the rule or answers."""

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools/eval"),
    str(ROOT / "tests/curator"),
]
from classification_growth import seed, SCOPE, FIXED
from governance import sample, VIEW_REQUEST
from test_manual import service, refused, launch
from test_session import event
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.curator import (
    view_audit,
    view_store,
    workspace,
    manifest,
    manual,
    views,
)
from wxbot_studio.ontology import repo


def parts(cfg, w):
    inv = manifest.authorize(w, 2, 3)
    return workspace.Journal(cfg.path("paths.world_db")), workspace.binding(w, inv)


def read_all_unsure(size=8):
    return {"reviews": [dict(pick="unsure", reason="摘要不足") for _ in range(size)]}


def report(job):
    return next(i["view_audit"] for i in job["findings"] if i.get("view_audit"))


class TestViewAudit(unittest.TestCase):
    def test_one_blind_call_exactly_previewed_and_three_disagreements(self):
        with sample() as (cfg, w):
            req, expected = seed(cfg, w)
            before = w.execute("PRAGMA data_version").fetchone()[0]

            def inspect(messages):
                body = str(messages)
                for term in (
                    "外群隐藏",
                    "以后每周四读书会",
                    "卧室",
                    "actual",
                    "expected",
                    "include",
                    "exclude",
                    "view_key",
                    "operator_samples",
                    "manual",
                    "matches",
                    "rule_match",
                ):
                    self.assertNotIn(term, body)
                self.assertEqual(len(messages), 2)
                for row in pre["audit"]["rows"]:
                    self.assertIn(row["item"]["title"], body)
                    self.assertIn(row["item"]["text"], body)
                return dict(
                    reviews=[
                        dict(
                            pick="in" if expected[r["id"]] else "out",
                            reason="有文字依据",
                        )
                        for r in pre["audit"]["rows"]
                    ]
                )

            m = service(cfg, inspect)
            pre = m.request("preview", req)
            self.assertEqual(pre["audit"]["total"], 8)
            self.assertEqual(pre["budget"]["calls"], 1)
            self.assertEqual(m.llm.calls, 0)
            refused(lambda: m.request("start", dict(req, token=pre["token"])), 403)
            start = dict(req, consent=True, token=pre["token"])
            job = m.request("start", start)
            self.assertEqual(m.request("start", start), job)
            detail = m.request("detail", dict(SCOPE, **job))
            self.assertEqual(detail["status"], "completed", detail["summary"])
            outcome = report(detail)
            self.assertEqual(
                outcome["counts"], dict(extra=2, missing=1, agree=5, unsure=0)
            )
            self.assertEqual(m.llm.calls, 1)
            self.assertEqual(
                [e["tool"] for e in detail["events"] if e["kind"] == "tool"],
                ["sample_view", "compare_membership"],
            )
            check = next(e for e in detail["events"] if e["kind"] == "model")
            self.assertEqual(
                event(m, detail, check)["input"]["view_audit"],
                view_audit.material(pre["audit"]),
            )
            self.assertFalse(
                detail["drafts"] or detail["classes"] or detail["recovery"]
            )
            self.assertNotIn("audit_digest", detail)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], before)
            log, bucket = parts(cfg, w)
            self.assertFalse(log.since(bucket) or log.receipts(bucket))
            self.assertEqual(
                view_store.read(log, bucket, req["audit_view"]["key"])["latest"], 2
            )
            refused(lambda: m.request("submit", dict(SCOPE, **job, index=0)), 409)
            checked = [
                r for r in outcome["rows"] if r["outcome"] in ("missing", "extra")
            ]
            chosen = dict(
                positive=[r["id"] for r in checked if r["pick"] == "in"],
                negative=[r["id"] for r in checked if r["pick"] == "out"],
            )
            preview = m.request(
                "preview", dict(VIEW_REQUEST, parent=job["id"], view_checks=chosen)
            )
            self.assertEqual(len(preview["operator_samples"]), 3)

    def test_forbidden_combinations_and_invalid_inputs_create_no_task(self):
        with sample() as (cfg, w):
            req, _ = seed(cfg, w)
            m = service(cfg)
            for extra in (
                dict(task="别的任务"),
                dict(parent="x"),
                dict(view_checks={}),
                dict(mode="incremental"),
                dict(model="local"),
                dict(object=1),
                dict(audit_view=None),
                dict(audit_view={"key": "all", "version": True}),
                dict(audit_view={"key": "all", "version": 1}),
            ):
                refused(lambda: m.request("preview", dict(req, **extra)))
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            refused(
                lambda: m.request(
                    "preview", dict(req, audit_view=dict(req["audit_view"], version=1))
                ),
                409,
            )
            self.assertEqual(m.request("history", SCOPE)["runs"], [])
            self.assertEqual(m.llm.calls, 0)

    def test_skip_manual_and_existing_samples_and_always_use_static_excerpts(self):
        with sample() as (cfg, w):
            req, expected = seed(cfg, w)
            ref = req["audit_view"]
            ids = list(expected)
            repo.create_object(
                w,
                "member",
                1,
                dict(display_name="私人画像", profile_summary="不在静态摘要"),
            )
            repo.create_object(
                w,
                "episode",
                3,
                dict(
                    topic_title="不读取事件",
                    start_ts_ms=10,
                    end_ts_ms=11,
                    transcript="原始消息",
                ),
            )
            changed = dict(
                FIXED, match=dict(FIXED["match"], include=[ids[0]], exclude=[ids[2]])
            )
            args = dict(
                SCOPE,
                key=ref["key"],
                definition=changed,
                checks=dict(positive=[ids[1]], negative=[ids[5]]),
            )
            preview = dispatch(cfg, "preview", args)
            req["audit_view"] = dispatch(
                cfg, "save", dict(args, version=2, token=preview["token"])
            )
            data = service(cfg).request("preview", req)["audit"]
            self.assertEqual(
                {r["id"] for r in data["rows"]},
                set(ids) - {ids[i] for i in (0, 1, 2, 5)},
            )
            self.assertNotIn("私人画像", str(data))
            self.assertNotIn("原始消息", str(data))

    def test_rejects_signature_or_version_drift_before_and_during_run(self):
        with sample() as (cfg, w):
            req, expected = seed(cfg, w)
            log, bucket = parts(cfg, w)

            def archive(_):
                view_store.archive(log, bucket, req["audit_view"]["key"], 2)
                return read_all_unsure()

            m = service(cfg, archive)
            p = m.request("preview", req)
            repo.touch_object(w, next(iter(expected)))
            refused(
                lambda: m.request("start", dict(req, consent=True, token=p["token"])),
                409,
            )
            self.assertFalse(m.llm.calls)
            row = launch(m, req)
            self.assertEqual(row["status"], "failed")
            self.assertFalse(any("view_audit" in f for f in row["findings"]))
            self.assertEqual(m.llm.calls, 1)

    def test_no_network_after_revocation_or_a_changed_queued_view(self):
        for revoke in (True, False):
            with self.subTest(revoke=revoke), sample() as (cfg, w):
                req, _ = seed(cfg, w)
                queue = []
                m = manual.Manual(
                    cfg, llm=lambda _: self.fail("stale request"), spawn=queue.append
                )
                job = launch(m, req)
                self.assertEqual(job["status"], "queued")
                log, bucket = parts(cfg, w)
                if revoke:
                    w.execute("UPDATE account_groups SET state='inactive'")
                else:
                    view_store.archive(log, bucket, req["audit_view"]["key"], 2)
                queue.pop()()
                failed = log.get(bucket, job["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["usage"]["calls"], 0)

    def test_unknown_is_reported_and_malformed_reviews_are_never_scored(self):
        with sample() as (cfg, w):
            req, _ = seed(cfg, w)
            m = service(cfg, read_all_unsure(), read_all_unsure(7))
            first = launch(m, req)
            self.assertEqual(
                report(first)["counts"], dict(unsure=8, extra=0, missing=0, agree=0)
            )
            second = launch(m, req)
            self.assertEqual(second["status"], "failed")
            self.assertFalse(any(f.get("view_audit") for f in second["findings"]))
            for response in (
                {"pick": "in", "reason": "yes", "id": 2},
                {"pick": "in", "reason": ""},
                {"pick": "in", "reason": "<think>private</think>"},
                {"pick": True, "reason": "wrong"},
                {"pick": "pass", "reason": "x"},
                {"pick": "out", "reason": "x" * 81},
            ):
                with self.assertRaises(ValueError):
                    view_audit._decode(json.dumps({"reviews": [response]}), 1)

    def test_recent_sample_capped_balanced_and_order_independent(self):
        rows = [
            dict(id=i, kind="entity", updated=str(9999 + i), version="v1")
            for i in range(1, 41)
        ]
        chosen = {r["id"] for r in rows if r["id"] % 2 == 0}
        total, items = view_audit._choose(rows, chosen, {39})
        self.assertEqual(total, 39)
        self.assertEqual(len(items), 12)
        self.assertEqual({r["id"] for r in items}, set(range(29, 41)) - {39} | {27})
        self.assertEqual(
            view_audit._choose(list(reversed(rows)), chosen, {39})[1], items
        )
        self.assertEqual(len(view_audit._choose(rows, {1}, set())[1]), 12)

    def test_does_not_need_an_index_and_empty_selection_is_blocked(self):
        with sample() as (cfg, w):
            req, expected = seed(cfg, w)
            cfg.raw["paths"]["index_db"] = str(cfg.base_dir / "absent.db")
            job = launch(service(cfg, read_all_unsure()), req)
            self.assertEqual(job["status"], "completed")
            self.assertFalse(cfg.path("paths.index_db").exists())
            log, bucket = parts(cfg, w)
            ref = view_store.save(
                log,
                bucket,
                req["audit_view"]["key"],
                2,
                views.normalize(
                    dict(FIXED, match=dict(FIXED["match"], exclude=list(expected)))
                ),
            )
            refused(lambda: service(cfg).request("preview", dict(req, audit_view=ref)))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
