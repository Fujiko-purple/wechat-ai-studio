"""Retrieval expectations always belong to one original question, account and group."""

from contextlib import closing
import re
import sys
import unittest
from unittest.mock import patch

from test_admin_app import db
from test_studio import fixture
from wxbot_studio.admin import data_cases, data_studio
from wxbot_studio.storage import worklog


class Cases(unittest.TestCase):
    def setUp(self):
        temp, self.client, _ = fixture()
        self.addCleanup(self.client.close)
        self.path = temp / "world.db"
        self.w = db.connect(self.path)
        self.addCleanup(self.w.close)
        self.w.execute(
            "UPDATE messages SET content='《示例作品05》第二章' WHERE msg_uid='m:test:1'"
        )
        html = self.client.get("/studio").text
        self.headers = {
            "origin": str(self.client.base_url).rstrip("/"),
            "x-csrf-token": re.search('name="csrf-token" content="([^"]+)"', html)[1],
        }
        self.trace = "trace-1"
        self.assertIn("cases.js", html)

    def call(self, action, status=200, **extra):
        payload = dict(account=3, room=2)
        if action not in ("list", "search"):
            payload["trace"] = self.trace
        r = self.client.post(
            "/api/cases/" + action, json={**payload, **extra}, headers=self.headers
        )
        self.assertEqual(status, r.status_code, r.text)
        self.assertIn("no-store", r.headers["cache-control"])
        return r.json()

    def prepare(self, oid=3, *, want=True):
        c = self.call("open", object=oid)
        return dict(
            origin=c["origin"],
            reason="missed",
            revision=c["revision"],
            targets=[dict(id=oid, stamp=c["focus"]["stamp"], want=want)],
        )

    def test_historical_window_used_for_rechecking_without_guessing_from_actual_count(self):
        self.assertIsNone(self.call("open")["recent_window"])
        self.w.execute(
            """UPDATE turn_traces SET trace_json=json_set(trace_json,
            '$.packet.notes.recent_configured',200,'$.packet.notes.recent_kept',1)"""
        )
        self.assertEqual(self.call("open")["recent_window"], 200)
        self.call("save", **self.prepare())
        result = self.call("run", revision=1)
        self.assertEqual(result["recent_limit"], 200)
        self.assertEqual(result["recent"], 1)
        self.assertEqual(result["outside_quotes"], 0)
        for raw in ("200", True, 201, -1, 0, None):
            self.assertIsNone(data_studio.recorded_window({"notes":{"recent_configured":raw}}))

    def test_only_references_saved_no_leak_to_search(self):
        p = self.prepare()
        p["targets"].extend(self.prepare(2, want=False)["targets"])
        self.assertFalse(worklog.location(self.path).exists())
        changes = self.w.total_changes
        self.assertEqual(1, self.call("save", **p)["revision"])
        self.assertEqual(2, self.call("list")["rows"][0]["targets"])
        with (
            patch.object(
                data_studio, "_ai_plan", side_effect=AssertionError("no model")
            ),
            patch.object(data_cases, "experiment", wraps=data_studio.experiment) as run,
        ):
            result = self.call("run", revision=1)
        payload = run.call_args.args[4]
        self.assertEqual(
            set(payload), {"text", "ai", "trace", "recent", "compare_views"}
        )
        self.assertFalse(payload["ai"])
        self.assertEqual(1, result["recent"])
        self.assertTrue(result["base"]["matched"])
        self.assertEqual(
            [True, False], [c["selected"] for c in result["base"]["checks"]]
        )
        with closing(db.connect(worklog.location(self.path), readonly=True)) as conn:
            row = conn.execute("SELECT * FROM studio_cases").fetchone()
            self.assertNotIn("示例作品05", str(tuple(row)))
            self.assertNotIn("第二章", str(tuple(row)))
            self.assertFalse(conn.execute("SELECT 1 FROM studio_trials").fetchone())
        self.assertEqual(changes, self.w.total_changes)
        self.assertEqual(
            0, self.w.execute("SELECT count(*) FROM proposals").fetchone()[0]
        )
        self.assertEqual(
            1, self.w.execute("SELECT count(*) FROM turn_traces").fetchone()[0]
        )

    def test_no_exclusion_is_faked(self):
        self.call("save", **self.prepare(want=False))
        self.assertFalse(self.call("run", revision=1)["base"]["matched"])
        blank = dict(self.prepare(), targets=[], reason="gap")
        self.call("save", **blank)
        self.assertIsNone(self.call("run", revision=2)["base"]["matched"])
        broken = dict(cards=[], selected=0, errors=["不可用"], elapsed=10)
        self.assertIsNone(
            data_cases._score(broken, [dict(id=5, want=False)])["matched"]
        )

    def test_new_version_needs_operator_review(self):
        body = self.prepare()
        self.call("save", **body)
        self.w.execute("UPDATE objects SET version=version+1 WHERE id=3")
        current = self.call("open")
        self.assertTrue(current["changed"])
        self.assertTrue(current["targets"][0]["changed"])
        self.call("run", 409, revision=1)
        self.call("save", 409, **dict(body, revision=1))
        self.call("save", **self.prepare())
        self.assertTrue(self.call("run", revision=2)["base"]["matched"])
        self.w.execute("UPDATE objects SET version=version+1 WHERE id=1")
        self.call("run", 409, revision=2)

    def test_archive_restore_and_edit_conflict(self):
        body = self.prepare()
        self.call("save", **body)
        self.call("save", 409, **body)
        self.call("archive", 409, revision=0)
        self.call("archive", revision=1)
        self.assertFalse(self.call("list")["rows"])
        self.assertTrue(self.call("open")["archived"])
        self.assertEqual(1, len(self.call("list", archived=True)["rows"]))
        self.call("run", 404, revision=2)
        self.call("save", **self.prepare())
        self.assertEqual(3, self.call("list")["rows"][0]["revision"])
        self.assertFalse(self.call("list", archived=True)["rows"])

    def test_edit_to_original_is_definitive(self):
        self.call("save", **self.prepare())
        self.w.execute(
            "UPDATE messages SET content='改变后的内容' WHERE msg_uid='m:test:1'"
        )
        item = self.call("list")["rows"][0]
        self.assertTrue(item["stale"])
        self.assertEqual("", item["question"])
        self.call("open", 409)
        self.call("run", 409, revision=1)
        self.call("archive", revision=1)
        new = self.call("open")
        self.assertTrue(new["fresh"])
        self.assertEqual([], new["targets"])
        self.assertEqual("改变后的内容", new["question"])
        self.assertEqual(3, self.call("save", **self.prepare())["revision"])

    def test_group_and_parent_visibility_revoked(self):
        self.call("save", **self.prepare())
        self.w.execute("UPDATE objects SET status='archived' WHERE id=1")
        row = self.call("open")
        self.assertTrue(row["changed"])
        self.assertNotIn("第 02 章", str(row["targets"]))
        self.assertTrue(row["targets"][0]["unavailable"])
        self.call("run", 409, revision=1)
        self.w.execute("DELETE FROM account_groups")
        for action in ("open", "list"):
            self.call(action, 403)
        self.call("run", 403, revision=1)

    def test_strict_inputs_no_forged_expectations(self):
        p = self.prepare()
        self.call("save", 400, **dict(p, targets=p["targets"] * 2))
        self.call(
            "save", 409, **dict(p, targets=[dict(p["targets"][0], stamp="not-current")])
        )
        self.call("save", 400, **dict(p, targets=[dict(p["targets"][0], want=1)]))
        self.call("save", 400, **dict(p, targets=[dict(p["targets"][0], id=True)]))
        self.call("save", 400, **dict(p, revision=True))
        self.call("save", 400, **dict(p, text="注入问题"))
        self.call("run", 400, revision=1, ai=True)
        self.call("open", 404, trace="other")
        self.call("open", 403, room=4)
        self.call("list", 400, page=True)
        self.assertFalse(worklog.location(self.path).exists())
        self.assertEqual(403, self.client.post("/api/cases/save", json=p).status_code)

    def test_protected_original_and_long_input(self):
        self.w.execute(
            "UPDATE messages SET content='Bearer restricted-value' WHERE msg_uid='m:test:1'"
        )
        value = self.call("save", **self.prepare())
        self.assertTrue(value["redacted"])
        self.assertNotIn("restricted-value", value["question"])
        self.call("run", 400, revision=1)
        self.w.execute("UPDATE turn_traces SET trace_id='long'")
        self.trace = "long"
        self.w.execute(
            "UPDATE messages SET content=? WHERE msg_uid='m:test:1'", ("文" * 2001,)
        )
        self.call("save", **self.prepare())
        self.call("run", 400, revision=1)

    def test_search_by_human_chapter_name(self):
        for query in ("第二章", "第2章", "《示例作品05》第二章", "示例作品05 第 02 章"):
            self.assertEqual(
                [3], [item["id"] for item in self.call("search", query=query)["items"]]
            )
        self.assertFalse(self.call("search", query="《别的书》第二章")["items"])
        self.w.execute("UPDATE objects SET status='archived' WHERE id=1")
        self.assertFalse(self.call("search", query="示例作品05 第二章")["items"])

    def test_catalogue_and_noninteractive_example(self):
        found = self.call("search", query="云帆真人")["items"]
        self.assertEqual(4, found[0]["id"])
        self.assertTrue(found[0]["stamp"])
        self.assertNotIn("cases.js", self.client.get("/examples/context").text)
        self.assertIn("cases.js", self.client.get("/context/trace-1").text)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
