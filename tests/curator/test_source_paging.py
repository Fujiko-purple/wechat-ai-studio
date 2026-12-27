"""Confirmed source ranges stay bounded, restartable and distinct from governance progress."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src"), str(Path(__file__).parent)]
from test_views import fixture, ROOM, OTHER, STAMP
from wxbot_studio.curator import source_paging, catalog_tools, activity, charter
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import Problem, catalog_sources
from wxbot_studio.curator.workspace import dumps
from wxbot_studio.ontology import repo


def add(world, oid, uid, content, *, ts=2000, sender="human", room=ROOM):
    world.execute("INSERT INTO messages(group_scope_id,msg_uid,content,ts_ms,sender_wxid,sender_name,created_at) "
                  "VALUES(?,?,?,?,?,'合成发言者',?)", (room, uid, content, ts, sender, STAMP))
    world.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence',?)",
                  (oid, uid, STAMP))


def spec(oid=None):
    return dict(mode="catalog", catalog_sources=True, object=oid, end=100_000)


class SourcePagingTests(unittest.TestCase):
    def rejects(self, code, action):
        with self.assertRaises(Problem) as caught:
            action()
        self.assertEqual(caught.exception.status, code)

    def test_authorization_is_explicit_and_grant_has_no_chat_text(self):
        with fixture() as (world, scope, ids):
            add(world, ids["game"], "source-a", "只应在读页后展示的原话")
            self.rejects(403, lambda: source_paging.prepare(world, scope, dict(spec(), catalog_sources=False)))
            grant = source_paging.prepare(world, scope, spec())
            self.assertNotIn("只应在读页后展示的原话", dumps(grant))
            self.assertNotIn("source-a", dumps(grant))
            reader = source_paging.SourceReader(world, scope, grant)
            page = reader.read({})
            self.assertEqual(reader.status()["read"], 0)
            self.assertEqual(reader.completed_parts(), [])
            bad = deepcopy(page)
            bad["messages"][0]["text"] += "伪造"
            self.rejects(409, lambda: reader.accept(bad))
            reader.accept(page)
            self.assertGreater(reader.status()["read"], 0)
            self.assertEqual(reader.status()["processed"], 0)

    def test_more_than_128_sources_can_be_read_without_duplicates(self):
        with fixture() as (world, scope, ids):
            world.execute("DELETE FROM object_sources")
            for i in range(256):
                add(world, ids["game"], f"source-{i:03}", f"第{i}条完整合成来源", ts=2000 + i)
            grant = source_paging.prepare(world, scope, spec(ids["game"]))
            self.assertEqual(grant["total"], 256)
            reader = source_paging.SourceReader(world, scope, grant)
            cursor, seen, pages = None, [], 0
            while True:
                args = {"limit": 16}
                if cursor:
                    args["cursor"] = cursor
                page = reader.read(args)
                self.assertFalse(page["truncated"])
                self.assertLessEqual(len(charter.escape_delimiters(dumps(page))), source_paging.MAX_RESULT_CHARS)
                reader.accept(page)
                before = reader.status()
                reader.accept(page)
                self.assertEqual(reader.status(), before)
                seen.extend(m["uid"] for m in page["messages"])
                cursor, pages = page["next"], pages + 1
                if not cursor:
                    break
                self.assertLess(pages, 100)
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(set(seen), {f"source-{i:03}" for i in range(256)})
            status = reader.status()
            self.assertEqual((status["read"], status["remaining"], status["processed"]), (256, 0, 0))
            self.assertIsNone(status["next"])
            self.assertEqual(len(reader.completed_parts()), 256)
            reader.mark_processed(seen[:2])
            self.assertEqual(reader.status()["processed"], 2)

    def test_long_source_missing_first_page_resume_and_out_of_order(self):
        with fixture() as (world, scope, ids):
            world.execute("DELETE FROM object_sources")
            text = "<原文>" * 4000
            add(world, ids["game"], "long-source", text)
            grant = source_paging.prepare(world, scope, spec(ids["game"]))
            reader = source_paging.SourceReader(world, scope, grant)
            first = reader.read({"chars": 4000})
            cursor = first["next"]
            while cursor:
                page = reader.read({"chars": 4000, "cursor": cursor})
                reader.accept(page)
                cursor = page["next"]
            self.assertEqual((reader.status()["read"], reader.status()["partial"]), (0, 1))
            self.assertEqual(reader.completed_parts(), [])
            self.rejects(409, lambda: reader.mark_processed(["long-source"]))
            restored = source_paging.SourceReader(world, scope, grant, reader.export())
            self.assertEqual(restored.status(), reader.status())
            missing = restored.read({"cursor": restored.status()["next"], "chars": 4000})
            restored.accept(missing)
            self.assertEqual(restored.status()["read"], 1)
            self.assertEqual(restored.completed_parts()[0].text, text)
            self.assertEqual(restored.status()["read_chars"], len(text))

    def test_robot_empty_and_redacted_are_excluded_not_complete(self):
        with fixture() as (world, scope, ids):
            world.execute("DELETE FROM object_sources")
            for uid, text, sender in (("r", "机器人转述", "bot"), ("e", "  ", "human"),
                                      ("p", "secret=synthetic-test-only", "human"), ("ok", "可核对原文", "human")):
                add(world, ids["game"], uid, text, sender=sender)
            grant = source_paging.prepare(world, scope, spec())
            self.assertEqual(grant["excluded"], dict(robot=1, empty=1, redacted=1))
            reader = source_paging.SourceReader(world, scope, grant)
            page = reader.read({})
            self.assertEqual([m["uid"] for m in page["messages"]], ["ok"])
            reader.accept(page)
            self.assertEqual(reader.status()["discovered"], 4)
            self.assertEqual(reader.status()["read"], 1)
            self.assertFalse(reader.status()["more"])

    def test_range_changes_permissions_and_restore_fail_closed(self):
        with fixture() as (world, scope, ids):
            grant = source_paging.prepare(world, scope, spec(ids["game"]))
            reader = source_paging.SourceReader(world, scope, grant)
            page = reader.read({})
            world.execute("UPDATE messages SET content='changed' WHERE msg_uid=?", (page["messages"][0]["uid"],))
            self.rejects(409, lambda: reader.accept(page))
            self.rejects(409, lambda: source_paging.SourceReader(world, scope, grant, reader.export()))
        with fixture() as (world, scope, ids):
            grant = source_paging.prepare(world, scope, spec())
            reader = source_paging.SourceReader(world, scope, grant)
            world.execute("UPDATE account_groups SET state='inactive'")
            self.rejects(403, lambda: reader.read({}))
        with fixture() as (world, scope, ids):
            grant = source_paging.prepare(world, scope, spec())
            reader = source_paging.SourceReader(world, scope, grant)
            world.execute("UPDATE accounts SET subject_wxid='new-owner'")
            self.rejects(403, reader.verify)

    def test_new_outside_cutoff_is_ignored_but_late_link_requires_new_confirmation(self):
        with fixture() as (world, scope, ids):
            grant = source_paging.prepare(world, scope, spec())
            reader = source_paging.SourceReader(world, scope, grant)
            add(world, ids["game"], "future", "截止之后", ts=100_001)
            reader.verify()
            add(world, ids["game"], "late", "迟到但在截止之前", ts=10_000)
            self.rejects(409, reader.verify)

    def test_filters_cursors_and_legacy_selection_do_not_expand_scope(self):
        with fixture() as (world, scope, ids):
            add(world, ids["game"], "long", "长" * 20_000)
            grant = source_paging.prepare(world, scope, spec(ids["game"]))
            reader = source_paging.SourceReader(world, scope, grant)
            page = reader.read({"object_id": ids["game"], "chars": 200})
            self.rejects(409, lambda: reader.read({"cursor": page["next"]}))
            self.rejects(403, lambda: reader.read({"object_id": ids["hidden"]}))
            self.rejects(400, lambda: reader.read({"cursor": "bad"}))
            self.rejects(400, lambda: reader.read({"scope": OTHER}))
            old, stats = catalog_sources(world, scope, spec(ids["game"]))
            self.assertLessEqual(len(old), 32)
            self.assertTrue(all(p.uid != "long" for p in old))
            self.assertEqual(stats["selected"], len(old))

    def test_known_local_object_without_sources_is_empty_not_unauthorized(self):
        with fixture() as (world, scope, ids):
            empty = repo.create_object(world, "entity", ROOM, {"canonical_name": "没有来源的合成条目", "entity_type": "条目"})
            reader = source_paging.SourceReader(world, scope, source_paging.prepare(world, scope, spec()))
            page = reader.read({"object_id": empty})
            self.assertEqual((page["total"], page["messages"], page["more"]), (0, [], False))
            reader.accept(page)
            self.assertEqual(reader.status()["read"], 0)

    def test_catalog_cursor_has_stable_query_and_source_version(self):
        with fixture() as (world, scope, ids):
            inv = Inventory(world, scope)
            first = catalog_tools.call(inv, "catalog", {"limit": 2})
            second = catalog_tools.call(inv, "catalog", {"limit": 2, "cursor": first["next_cursor"]})
            old = catalog_tools.call(inv, "catalog", {"limit": 2, "page": 2})
            self.assertEqual(second["found"], old["found"])
            self.assertTrue(set(first["coverage_page"]["ids"]).isdisjoint(second["coverage_page"]["ids"]))
            self.rejects(409, lambda: catalog_tools.call(inv, "catalog", {"limit": 3, "cursor": first["next_cursor"]}))
            self.rejects(400, lambda: catalog_tools.call(inv, "catalog", {"limit": 2, "page": 2, "cursor": first["next_cursor"]}))
            add(world, ids["game"], "new-source", "新增来源")
            self.rejects(409, lambda: catalog_tools.call(inv, "catalog", {"limit": 2, "cursor": first["next_cursor"]}))


if __name__ == "__main__":
    unittest.main()
