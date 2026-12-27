"""Long reads survive the ordinary replay-operation cap without replaying pages."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(Path(__file__).parent)]
import test_agent_programs as fx
from wxbot_studio.curator import reading_recovery as rr, source_paging, task_workbench as wb
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.ontology import repo
from wxbot_studio.ontology.draft_policy import digest


def operation(tool, args, outcome):
    return {"tool": tool, "arguments": deepcopy(args), "digest": digest(outcome)}


def point(compacted):
    return {"batch": 1, "round": 1, "pieces": "fixture", "catalogue": "fixture",
            "operations": compacted["operations"], "drafts": 0, "classes": 0, "work_items": 0,
            "reading_checkpoint": compacted["reading_checkpoint"]}


class ReadingRecoveryTest(unittest.TestCase):
    def environment(self):
        ctx = fx._env(); env = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        return env

    def bench(self, env, task):
        return wb.Workbench(env.conn, None, env.scope, allowed_uids=set(), task_id=task, defer_observation=True)

    def entity(self, env, body):
        return repo.create_object(env.conn, "entity", env.group,
            {"canonical_name": "长读材料", "entity_type": "concept", "summary": body})

    def read_once(self, b, oid, state=None):
        args = {"kind": "object", "id": oid, "limit": 1800}
        result = b.read("read_material", args)
        b.accept_observation(result)
        return rr.compact([operation("read_material", args, result)], owner_task_id=b.task_id,
                          reading_state=b.export_reading_state(), previous=state)

    def test_more_than_48_pages_restore_without_replaying_body_and_continue(self):
        env = self.environment(); b = self.bench(env, "parent")
        marker = "以前读过不等于新上下文保留全部原文。"
        oid = self.entity(env, marker * 9000)
        current = None
        for _ in range(56):
            current = self.read_once(b, oid, current["reading_checkpoint"] if current else None)
            self.assertEqual(current["operations"], [])
        self.assertEqual(current["reading_checkpoint"]["folded_counts"], {"read_material": 56})
        self.assertLessEqual(len(current["reading_checkpoint"]["last_reads"]), 8)
        self.assertNotIn(marker, json.dumps(current, ensure_ascii=False))
        self.assertNotIn(("object", oid), b.reads)
        old = point(current); child = self.bench(env, "child")
        with patch.object(child, "read_material", side_effect=AssertionError("must not replay text pages")):
            restored = rr.restore(old, digest(old), ("parent",), child, None)
        self.assertIn("历史正文没有放进", restored["instruction"])
        self.assertEqual(child.reading_progress(), b.reading_progress())
        self.assertNotIn(("object", oid), child.reads)
        previous = current["reading_checkpoint"]
        for _ in range(100):
            if child.reading_progress()["complete_objects"]:
                break
            current = self.read_once(child, oid, previous)
            previous = current["reading_checkpoint"]
        self.assertIn(("object", oid), child.reads)
        self.assertGreater(previous["folded_counts"]["read_material"], 56)
        self.assertEqual(previous["owner"], "child")
        grandchild = self.bench(env, "grandchild")
        final_point = point(current)
        rr.restore(final_point, digest(final_point), ("child", "parent"), grandchild, None)
        self.assertIn(("object", oid), grandchild.reads)

    def test_source_pages_restore_accumulated_ranges_without_reading_them_to_model(self):
        env = self.environment(); oid = self.entity(env, "已有知识")
        raw = "独立合成来源，已读范围可以继续。" * 5000
        fx._add_message(env.conn, env.group, "long-source", raw)
        env.conn.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)", (oid, "long-source", fx.TS))
        grant = source_paging.prepare(env.conn, env.scope,
            {"mode": "catalog", "catalog_sources": True, "object": oid, "end": 999999})
        reader = source_paging.SourceReader(env.conn, env.scope, grant)
        current = None
        for _ in range(52):
            args = {"chars": 1000}
            cursor = reader.status()["next"]
            if cursor:
                args["cursor"] = cursor
            output = reader.read(args); reader.accept(output)
            current = rr.compact([operation("read_sources", args, output)], owner_task_id="parent",
                source_state=reader.export(), previous=current["reading_checkpoint"] if current else None)
        self.assertEqual(current["operations"], [])
        self.assertNotIn(raw[:100], json.dumps(current, ensure_ascii=False))
        fresh = source_paging.SourceReader(env.conn, env.scope, grant)
        saved_point = point(current)
        with patch.object(source_paging.SourceReader, "read", side_effect=AssertionError("page replay forbidden")):
            got = rr.restore(saved_point, digest(saved_point), ("parent",), None, fresh)
        self.assertEqual(got["source_progress"], reader.status())
        self.assertEqual(fresh.status()["read_chars"], 0)
        resumed = got["source_reader"]
        while resumed.status()["more"]:
            page = resumed.read({"cursor": resumed.status()["next"], "chars": 4000})
            resumed.accept(page)
        self.assertEqual(resumed.status()["read"], 1)
        self.assertEqual(resumed.status()["processed"], 0)

    def test_tampered_digest_owner_and_unsupported_state_rejected(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, "短内容")
        current = self.read_once(b, oid)
        saved = point(current); child = self.bench(env, "child")
        with self.assertRaises(Problem): rr.restore(saved, "0" * 64, ("parent",), child, None)
        with self.assertRaises(Problem): rr.restore(saved, digest(saved), ("unrelated",), child, None)
        tampered = deepcopy(saved); tampered["reading_checkpoint"]["owner"] = "unrelated"
        with self.assertRaises(Problem): rr.restore(tampered, digest(tampered), ("parent",), child, None)
        tampered = deepcopy(saved); tampered["reading_checkpoint"]["reading_state"]["raw_text"] = "not accepted"
        with self.assertRaises(Problem): rr.restore(tampered, digest(tampered), ("parent",), child, None)
        self.assertEqual(child.reads, {})

    def test_changed_version_or_scope_refuses_checkpoint_and_rolls_back_memory(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, "第一版")
        current = self.read_once(b, oid); saved = point(current)
        child = self.bench(env, "child")
        env.conn.execute("UPDATE entities SET detail='已更正' WHERE object_id=?", (oid,))
        with self.assertRaises(Problem): rr.restore(saved, digest(saved), ("parent",), child, None)
        self.assertEqual(child.reads, {})
        self.assertEqual(child.coverage.entries, {})
        env.conn.execute("UPDATE account_groups SET state='inactive'")
        with self.assertRaises(Problem): rr.restore(saved, digest(saved), ("parent",), child, None)

    def test_regular_operations_and_receipts_keep_order_and_are_not_folded(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, "短内容")
        args = {"kind": "object", "id": oid}
        read = b.read("read_material", args); b.accept_observation(read)
        first = operation("plan", {"steps": ["核对"]}, {"ok": True})
        last = operation("propose_reorganization", {"title": "工作稿"}, {"ok": True})
        last["work_item"] = {"id": "saved-server-item"}
        suspicious = operation("read_material", args, read); suspicious["work_item"] = {"id": "must-not-drop"}
        operations = [first, operation("read_material", args, read), suspicious, last]
        result = rr.compact(operations, owner_task_id="parent", reading_state=b.export_reading_state())
        self.assertEqual(result["operations"], [first, suspicious, last])
        self.assertEqual(result["reading_checkpoint"]["folded_counts"], {"read_material": 1})
        self.assertEqual(rr.compact(operations, owner_task_id="parent")["operations"], operations)

    def test_delivered_short_inspect_keeps_replay_and_zero_fold_coverage_checkpoint(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, "短内容已经实际交付")
        output = b.stage_object_inspection(Inventory(env.conn, env.scope).inspect(oid))
        op = operation("inspect", {"id": oid}, output)
        op["awaiting_delivery"] = True
        unconfirmed = rr.compact([op], owner_task_id="parent", reading_state=None)
        self.assertEqual(unconfirmed["operations"], [op])
        self.assertIsNone(unconfirmed["reading_checkpoint"])
        self.assertEqual(b.reads, {})

        b.accept_observation(output)
        delivered = deepcopy(op); delivered.pop("awaiting_delivery")
        confirmed = rr.compact([delivered], owner_task_id="parent", reading_state=b.export_reading_state())
        self.assertEqual(confirmed["operations"], [delivered], "inspect仍需普通回放，不因保留阅读账本而被折叠")
        self.assertIsNotNone(confirmed["reading_checkpoint"])
        self.assertEqual(confirmed["reading_checkpoint"]["folded_counts"], {})
        self.assertEqual(confirmed["reading_checkpoint"]["last_reads"], [])
        saved = point(confirmed); child = self.bench(env, "child")
        restored = rr.restore(saved, digest(saved), ("parent",), child, None)
        self.assertEqual(restored["reading_progress"]["complete_objects"], 1)
        self.assertIn(("object", oid), child.reads)
        self.assertNotIn("短内容已经实际交付", json.dumps(saved, ensure_ascii=False))

    def test_source_restore_failure_does_not_leave_material_authority_behind(self):
        env = self.environment(); b = self.bench(env, "parent")
        oid = self.entity(env, "短资料")
        fx._add_message(env.conn, env.group, "evidence", "原始合成来源")
        env.conn.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)", (oid, "evidence", fx.TS))
        grant = source_paging.prepare(env.conn, env.scope,
            {"mode": "catalog", "catalog_sources": True, "object": oid, "end": 999999})
        source = source_paging.SourceReader(env.conn, env.scope, grant)
        args = {"kind": "object", "id": oid}
        material = b.read("read_material", args); b.accept_observation(material)
        page = source.read({}); source.accept(page)
        compacted = rr.compact([operation("read_material", args, material), operation("read_sources", {}, page)],
            owner_task_id="parent", reading_state=b.export_reading_state(), source_state=source.export())
        saved = point(compacted); child = self.bench(env, "child")
        fresh = source_paging.SourceReader(env.conn, env.scope, grant)
        env.conn.execute("UPDATE messages SET content='来源更正' WHERE msg_uid='evidence'")
        with self.assertRaises(Problem): rr.restore(saved, digest(saved), ("parent",), child, fresh)
        self.assertEqual(child.reads, {})
        self.assertEqual(child.coverage.entries, {})
        self.assertEqual(fresh.export()["reads"], {})


if __name__ == "__main__":
    unittest.main()
