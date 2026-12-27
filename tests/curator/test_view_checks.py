"""Membership examples are private, version-bound checks, never a way to include objects."""

from contextlib import closing
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import DONE, FIND, CLASS, launch, service, refused, sample
from test_view_flow import DESIGN, VIEW_REQUEST, seed_projects, view, row_ids
from test_view_tools import tool
from wxbot_studio.curator import manifest, workspace, view_tools, inventory
from wxbot_studio.storage import db
from wxbot_studio.ontology import repo


def draft(cfg, ids, **patch):
    base = {"name": "开发进度", **DESIGN["arguments"]["view"]}
    request = dict(definition=base, checks={"positive": ids[:4], "negative": [ids[4]]})
    return view(cfg, "preview", **{**request, **patch})


def save(cfg, result, **patch):
    args = dict(
        key=result["key"],
        version=result["latest"],
        definition=result["definition"],
        token=result["token"],
        checks=result["verification"]["checks"],
    )
    return view(cfg, "save", **{**args, **patch})


class Checks(unittest.TestCase):
    def test_checked_examples_ride_class_preview_and_report_rule_regression(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            match = DESIGN["arguments"]["view"]["match"]
            m = service(
                cfg,
                tool("catalog", query="游戏"),
                tool("test_view", match=match, should_include=ids[:4], should_exclude=[ids[4]]),
                DESIGN,
                {"matches": [True, False]},
                DONE,
            )
            j = launch(m, VIEW_REQUEST)
            result = view(cfg, "preview", run=j["id"], **{"class": 0})
            self.assertEqual(result["verification"]["passed"], 5)
            key = save(cfg, result)["key"]
            baseline = view(cfg, "read", key=key)
            self.assertEqual(row_ids(baseline), set(ids[:4]))
            self.assertEqual(baseline["verification"]["passed"], 5)
            repo.update_object(
                w, ids[4], 1, {"summary": "参加游戏开发讨论的普通玩家。", "entity_type": "聚会"}
            )
            new = view(cfg, "read", key=key)
            self.assertIn(ids[4], row_ids(new))
            self.assertEqual(new["verification"]["false_hits"], 1)
            self.assertEqual(new["verification"]["changed"], 1)
            self.assertEqual(new["verification"]["passed"], 4)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            scope = manifest.authorize(w, 2, 3)
            table = view_tools.ViewTools(m.log, workspace.binding(w, scope), inventory.Inventory(w, scope))
            report = table.call("read_view", {"key": key})["verification"]
            self.assertEqual(report["false_hits"], 1)
            self.assertIn(ids[4], table.seen)

    def test_token_binds_positive_negative_and_members_even_when_count_is_same(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            before = draft(cfg, ids)
            for checks in ({}, {"positive": []}, {"positive": [ids[4]], "negative": ids[:2]}):
                refused(lambda: save(cfg, before, checks=checks), 409)
            repo.update_object(w, ids[0], 1, {"summary": "游戏开发内容修订"})
            refused(lambda: save(cfg, before), 409)
            again = draft(cfg, ids)
            repo.update_object(w, ids[4], 1, {"summary": "新的游玩聊天，仍然不应入选。"})
            refused(lambda: save(cfg, again), 409)

    def test_archive_restore_and_versions_keep_distinct_examples(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            first = draft(cfg, ids)
            key = save(cfg, first)["key"]
            second = draft(cfg, ids, key=key, checks={"positive": [ids[1]]})
            save(cfg, second)
            view(cfg, "archive", key=key, version=2)
            archived = view(cfg, "read", key=key)
            self.assertTrue(archived["archived"])
            self.assertEqual(archived["verification"]["scored"], 1)
            old = view(cfg, "read", key=key, version=1)
            self.assertEqual(old["verification"]["scored"], 5)
            snapshot = draft(
                cfg, ids, key=key, definition=old["definition"], checks=old["verification"]["checks"]
            )
            self.assertEqual(save(cfg, snapshot)["version"], 4)
            self.assertEqual(view(cfg, "read", key=key)["verification"]["passed"], 5)
            refused(lambda: view(cfg, "preview", key=key, definition=old["definition"]), 409)
            plain = view(cfg, "preview", key=key, definition=old["definition"], checks={})
            view(
                cfg,
                "save",
                key=key,
                version=4,
                definition=plain["definition"],
                token=plain["token"],
                checks={},
            )
            self.assertIsNone(view(cfg, "read", key=key)["verification"])

    def test_manual_example_not_counted_as_automatic_and_unavailable_stays_private(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            d = draft(
                cfg, ids, definition={"name": "手工排除测试", "match": {"any": ["游戏"], "exclude": [ids[4]]}}
            )
            self.assertEqual(d["verification"]["manual"], 1)
            self.assertEqual(d["verification"]["scored"], 4)
            self.assertTrue(d["verification"]["tests"][-1]["rule_match"])
            key = save(cfg, d)["key"]
            repo.archive_object(w, ids[4], 1)
            result = view(cfg, "read", key=key)
            self.assertEqual(result["verification"]["missing"], 1)
            self.assertFalse(result["verification"]["checks"]["negative"])
            self.assertNotIn("昨夜开黑", str(result))
            with closing(
                db.connect(workspace.Journal(cfg.path("paths.world_db")).path, readonly=True)
            ) as private:
                data = private.execute("SELECT examples FROM view_samples").fetchone()[0]
                self.assertNotIn("昨夜开黑", data)
                self.assertNotIn("游戏", data)

    def test_invalid_guesses_and_foreign_examples_are_denied(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            for invalid in (
                {"positive": [True]},
                {"positive": [1], "negative": [1]},
                {"positive": "1"},
                {"positive": list(range(1, 11))},
                {"script": "anything"},
                None,
            ):
                refused(lambda: draft(cfg, ids, checks=invalid))
            refused(lambda: draft(cfg, ids, checks={"negative": [ids[-1]]}), 409)
            refused(lambda: draft(cfg, ids, checks={"positive": [99999]}), 409)
            self.assertFalse(workspace.Journal(cfg.path("paths.world_db")).path.exists())

    def test_structured_filters_roundtrip_and_count_as_automatic(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            w.execute(
                "UPDATE entities SET domain='调试组' WHERE object_id=?", (ids[0],)
            )
            entry = view(cfg, "catalog")
            self.assertEqual(entry["facets"]["domains"]["调试组"], 1)
            definition = dict(name="跨类进度", match=dict(domains=["调试组"]))
            preview = view(
                cfg,
                "preview",
                definition=definition,
                checks=dict(positive=[ids[0]], negative=[ids[4]]),
            )
            self.assertEqual(preview["verification"]["passed"], 2)
            key = save(cfg, preview)["key"]
            current = view(cfg, "read", key=key)
            self.assertEqual(current["definition"]["match"]["domains"], ["调试组"])
            self.assertEqual(row_ids(current), {ids[0]})

    def test_revision_is_opaque_scoped_and_stable_until_data_changes(self):
        with sample() as (cfg, w):
            token = lambda: view(cfg, "revision")["revision"]
            before = token()
            self.assertEqual(before, view(cfg, "catalog", watch=True)["revision"])
            self.assertEqual(len(before), 64)
            self.assertNotIn("revision", view(cfg, "catalog"))
            repo.create_object(w, "entity", 4, dict(canonical_name="别群", entity_type="无权"))
            self.assertEqual(token(), before)
            ids = seed_projects(w)
            after = token()
            self.assertNotEqual(after, before)
            save(cfg, draft(cfg, ids))
            self.assertNotEqual(token(), after)
            refused(lambda: view(cfg, "revision", room=4), 403)
            w.execute("UPDATE groups SET enabled=0 WHERE scope_id=3")
            refused(token, 403)

    def test_example_chooser_applies_current_permissions_and_does_not_write(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            records = view(cfg, "examples", query="游戏")
            self.assertGreater(records["total"], 0)
            self.assertTrue({r["id"] for r in records["items"]} <= set(ids[:-1]))
            self.assertFalse(view(cfg, "examples", query="外群专有")["items"])
            refused(lambda: view(cfg, "examples", query=""))
            refused(lambda: view(cfg, "examples", query="游", room=4), 403)
            self.assertFalse(workspace.Journal(cfg.path("paths.world_db")).path.exists())

    def test_revision_tracks_source_updates_and_does_not_disclose_them(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            w.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at)"
                " VALUES(?,'m1','evidence','t')",
                (ids[0],),
            )
            before = view(cfg, "revision")
            self.assertNotIn("蓝灯", str(before))
            w.execute("UPDATE messages SET content='其他内容' WHERE msg_uid='foreign'")
            self.assertEqual(before, view(cfg, "revision"))
            w.execute("UPDATE messages SET content='新的群内原话' WHERE msg_uid='m1'")
            self.assertNotEqual(before, view(cfg, "revision"))
            self.assertEqual(set(before), {"revision"})

    def test_view_and_map_both_refuse_stale_draft_evidence(self):
        with sample() as (cfg, w):
            job = launch(service(cfg, FIND, CLASS, {"matches": [True, False]}, DONE))
            params = {"run": job["id"], "class": 0}
            self.assertIn("definition", view(cfg, "preview", **params))
            w.execute("UPDATE messages SET content='原话已改' WHERE msg_uid='m1'")
            for command in ("preview", "map"):
                refused(lambda: view(cfg, command, **params), 409)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - failed} passed, {failed} failed")
    sys.exit(bool(failed))
