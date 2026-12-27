"""Scoped draft gallery, evidence parity and independent blind cross-checks."""

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools" / "eval"),
    str(ROOT / "tests" / "curator"),
]
from governance import seed_projects, sample, MODEL
from unittest.mock import patch
from test_manual import SCOPE, service, refused, launch
from test_view_flow import prepare_demo, view
from test_discovery import seed, run_guided
from wxbot_studio.curator import view_audit, workspace
from wxbot_studio.ontology import repo


def audit_req(run, number=0, page=1):
    return dict(
        SCOPE,
        mode="catalog",
        model=MODEL,
        audit_view={"run": run, "class": number, "page": page},
    )


class TestSuggestions(unittest.TestCase):
    def test_gallery_is_optional_scoped_and_tracks_dynamic_changes(self):
        with sample() as (cfg, w):
            seed_projects(w)
            initial = view(cfg, "revision")["revision"]
            self.assertEqual(view(cfg, "suggestions")["groups"], [])
            self.assertFalse(
                workspace.Journal(cfg.path("paths.world_db")).path.exists()
            )
            job = prepare_demo(cfg)
            self.assertNotEqual(view(cfg, "revision")["revision"], initial)
            first = view(cfg, "suggestions")
            self.assertEqual(first["count"], 1)
            self.assertEqual(first["covered"], 4)
            card = first["groups"][0]["cards"][0]
            self.assertTrue(card["automatic"])
            self.assertNotIn("外群专有", str(first))
            refused(lambda: view(cfg, "suggestions", room=4), 403)
            refused(lambda: view(cfg, "suggestions", before="???"), 404)
            repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name="进展", entity_type="新内容", summary="游戏开发周报"
                ),
            )
            self.assertEqual(view(cfg, "suggestions")["covered"], 5)
            self.assertEqual(view(cfg, "suggestions", before=job["id"])["count"], 0)
            self.assertEqual(len(view(cfg, "catalog")["views"]), 2)

    def test_discovery_shows_original_and_current_but_revokes_stale_evidence(self):
        with sample() as (cfg, w):
            ids = seed(w)
            run = run_guided(cfg)["id"]
            album = view(cfg, "suggestions")
            self.assertEqual(
                (album["covered"], album["overlap"], album["count"]), (3, 1, 2)
            )
            self.assertTrue(
                all(not c["automatic"] for c in album["groups"][0]["cards"])
            )
            result = view(cfg, "comparison", run=run)
            self.assertEqual(result["report"]["contrast"]["apart"], 2)
            self.assertNotIn("raw", result)
            refused(lambda: view(cfg, "comparison", run=run, room=4), 403)
            refused(lambda: service(cfg).request("preview", audit_req(run)))
            repo.update_object(w, ids[2], 1, dict(summary="资料变化"))
            refused(lambda: view(cfg, "comparison", run=run), 409)
            refused(lambda: view(cfg, "preview", run=run, **{"class": 0}), 409)
            refused(lambda: view(cfg, "map", run=run, **{"class": 0}), 409)
            now = view(cfg, "suggestions")
            self.assertEqual(now["count"], 0)
            self.assertEqual(now["unavailable"], 2)
            self.assertNotIn("观测台", str(now))

    def test_held_out_draft_audit_private_reproducible_and_linked_to_one_page(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            for i in range(21):
                repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name=f"材料{i}",
                        entity_type="秘密标签",
                        summary="未应用例",
                    ),
                )
            run = prepare_demo(cfg)["id"]
            req = audit_req(run)
            other = audit_req(run, page=2)
            first = service(cfg).request("preview", req)
            second = service(cfg).request("preview", other)
            rows = first["audit"]["rows"]
            self.assertEqual(len(rows), 12)
            self.assertTrue(
                {x["id"] for x in rows}.isdisjoint(
                    {x["id"] for x in second["audit"]["rows"]}
                )
            )

            def inspect(msgs):
                text = str(msgs)
                for key in (
                    "秘密标签",
                    "category",
                    "actual",
                    "expected",
                    "domain",
                    "operator_samples",
                    "外群专有",
                ):
                    self.assertNotIn(key, text)
                return dict(reviews=[dict(pick="unsure", reason="不足") for _ in rows])

            m = service(cfg, inspect, inspect)
            refused(
                lambda: m.request(
                    "start", dict(other, consent=True, token=first["token"])
                ),
                409,
            )
            for bad in (
                audit_req(run, page=True),
                audit_req(run, number=False),
                audit_req(run, page=0),
                audit_req(run, page=800),
            ):
                refused(lambda: m.request("preview", bad))
            refused(lambda: m.request("preview", audit_req(run, number=4)), 404)
            for _ in range(2):
                job = launch(m, req)
                self.assertEqual(job["status"], "completed", job["summary"])
            card = view(cfg, "suggestions")["groups"][0]["cards"][0]
            self.assertEqual(len(card["audits"]), 1)
            self.assertEqual(card["audits"][0]["counts"]["unsure"], 12)
            self.assertEqual(card["audits"][0]["job"], job["id"])
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            repo.update_object(w, ids[0], 1, dict(summary="版本变化"))
            fresh = view(cfg, "suggestions")["groups"][0]["cards"][0]
            self.assertTrue(fresh["older_audits"])
            self.assertNotIn("audits", fresh)

    def test_batch_atlas_groups_once_and_never_invents_links_from_shared_topics(self):
        with sample() as (cfg, w):
            ids = seed(w)
            run = run_guided(cfg)["id"]
            atlas = view(cfg, "map", batch=run)
            self.assertTrue(atlas["draft"])
            self.assertFalse(atlas["comparison"] or atlas["links"])
            self.assertEqual(atlas["batch"], dict(themes=2, overlap=1))
            self.assertEqual(atlas["total"], 3)
            self.assertEqual(len(atlas["topics"]), 2)
            self.assertEqual({r["oid"] for r in atlas["items"]}, set(ids[:3]))
            self.assertEqual(
                next(len(r["topics"]) for r in atlas["items"] if r["oid"] == ids[2]), 2
            )
            refused(lambda: view(cfg, "map", batch=run, room=4), 403)
            refused(lambda: view(cfg, "map", batch=run, key="all"))
            refused(lambda: view(cfg, "map", batch=run, phase="before"))
            repo.archive_object(w, ids[2], 1)
            refused(lambda: view(cfg, "map", batch=run), 409)

    def test_legacy_labels_are_a_read_time_projection_only(self):
        with sample() as (cfg, w):
            ids = seed(w)
            job = run_guided(cfg)
            run = job["id"]
            report = view(cfg, "comparison", run=run)["report"]
            rows = report["rows"]
            self.assertEqual({r["id"] for r in rows}, set(ids))
            self.assertEqual({r["origin"]["domain"] for r in rows}, {"旧筐名"})
            self.assertEqual({r["origin"]["category"] for r in rows}, {"旧细类"})
            self.assertTrue(
                all(
                    "origin" not in r
                    for f in job["findings"]
                    if "discovery" in f
                    for r in f["discovery"]["rows"]
                )
            )
            self.assertNotIn("旧筐名", str(job["classes"]))
            repo.update_object(w, ids[0], 1, dict(domain="已更正"))
            refused(lambda: view(cfg, "comparison", run=run), 409)

    def test_alias_lead_does_not_merge_or_reuse_stale_opinion(self):
        from wxbot_studio.storage.schema_world import utc_now_iso

        with sample() as (cfg, w):
            ids = seed(w)
            for oid, alias in (
                (ids[1], "星云镜"),
                (ids[2], "星云镜"),
                (ids[2], "单"),
                (ids[3], "单"),
            ):
                w.execute(
                    "insert into aliases(scope_id,alias,target_object_id,created_at,updated_at) values(3,?,?,?,?)",
                    (alias, oid, utc_now_iso(), utc_now_iso()),
                )
            run = run_guided(cfg)["id"]

            def read():
                return view(cfg, "comparison", run=run)["report"]["links"]

            result = read()
            self.assertEqual(
                result, [dict(ids=ids[1:3], names=["星云镜"], exact=False)]
            )
            req = dict(
                SCOPE,
                mode="catalog",
                model=MODEL,
                task="核对同一物品",
                compare_ids=ids[1:3],
            )
            choice = dict(
                tool="record_comparison",
                arguments=dict(outcome="separate", reason="一项是设备，一项是地点"),
            )
            review = launch(service(cfg, choice), req)
            self.assertEqual(review["status"], "completed", review["summary"])
            self.assertEqual(read()[0]["opinion"]["run"], review["id"])
            self.assertEqual(read()[0]["opinion"]["title"], "建议分别保留")
            w.execute(
                "insert into object_sources(object_id,msg_uid,source_role,sharing_approved,created_at) values(?,'m1','evidence',0,?)",
                (ids[1], utc_now_iso()),
            )
            self.assertNotIn("opinion", read()[0])
            self.assertTrue(read()[0]["older"])
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_focused_links_survive_newer_trials(self):
        with sample() as (cfg, w), patch("wxbot_studio.curator.suggestions.PAGE", 1):
            seed(w)
            first = run_guided(cfg)["id"]
            second = run_guided(cfg)["id"]
            self.assertEqual(view(cfg, "suggestions")["groups"][0]["id"], second)
            found = view(cfg, "suggestions", focus=first)
            self.assertEqual(found["groups"][0]["id"], first)
            self.assertEqual(found["before"], second)
            self.assertFalse(found["next"])
            self.assertEqual(
                view(cfg, "suggestions", focus=second, before=first)["before"], ""
            )
            refused(lambda: view(cfg, "suggestions", focus=True))
            refused(lambda: view(cfg, "suggestions", focus="missing"), 404)
            refused(lambda: view(cfg, "suggestions", focus=first, room=4), 403)

    def test_human_adjustment_is_only_a_preview_until_separate_confirmation(self):
        with sample() as (cfg, w):
            ids = seed(w)
            run = run_guided(cfg)["id"]
            params = {"run": run, "class": 0}
            original = view(cfg, "preview", **params)
            self.assertEqual(
                set(original["definition"]["match"]["include"]), {ids[1], ids[2]}
            )
            current = view(cfg, "preview", **params, members=[ids[1], ids[3]])
            self.assertEqual(
                current["adjustment"], dict(original=2, added=1, removed=1)
            )
            self.assertEqual(current["total"], 2)
            self.assertEqual(
                set(current["definition"]["match"]["include"]), {ids[1], ids[3]}
            )
            for bad in ([], [True], [ids[1], ids[1]], "all"):
                refused(lambda: view(cfg, "preview", **params, members=bad))
            refused(lambda: view(cfg, "preview", **params, members=[999999]), 403)
            refused(lambda: view(cfg, "preview", members=[ids[0]]))
            refused(lambda: view(cfg, "save", **params, members=[ids[0]]))
            refused(
                lambda: view(
                    cfg,
                    "save",
                    version=0,
                    definition=current["definition"],
                    token=original["token"],
                ),
                409,
            )
            saved = view(
                cfg,
                "save",
                version=0,
                definition=current["definition"],
                token=current["token"],
            )
            self.assertEqual(
                view(cfg, "read", key=saved["key"])["definition"], current["definition"]
            )
            self.assertEqual(
                view(cfg, "preview", **params)["definition"], original["definition"]
            )
            self.assertFalse(w.execute("select 1 from proposals").fetchone())
            repo.update_object(w, ids[3], 1, dict(summary="复核后已发生变化"))
            refused(lambda: view(cfg, "preview", **params, members=[ids[3]]), 409)
            refused(
                lambda: view(
                    cfg,
                    "save",
                    version=0,
                    definition=current["definition"],
                    token=current["token"],
                ),
                409,
            )

    def test_sampling_both_sides_excludes_fixed_examples_across_pages(self):
        rows = [
            dict(kind="entity", id=i, version=1, domain="旧域" if i % 2 else "另外")
            for i in range(38)
        ]
        rule = dict(match=dict(domains=["旧域"]))
        selected = {i for i in range(10)}
        seen = set()
        for n in (1, 2, 3):
            total, page = view_audit._draft_sample(rows, selected, {1, 2}, rule, n)
            self.assertEqual(total, 36)
            ids = {r["id"] for r in page}
            self.assertFalse(ids & seen or ids & {1, 2})
            if n == 1:
                self.assertEqual(len(ids & selected), 6)
                self.assertTrue(all(i % 2 for i in ids - selected))
            seen.update(ids)
        self.assertEqual(len(seen), 36)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
