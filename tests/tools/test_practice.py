"""The interactive rehearsal must stay in its own generated files across restarts."""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools/eval"), str(ROOT / "src")]

import practice as p
from build_text_index import verify_snapshot
from wxbot_studio.curator import runner
from wxbot_studio.admin import data_studio


class TestPractice(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.output = io.StringIO()

    def build(self):
        with redirect_stdout(self.output):
            return p.prepare(self.parent)

    def test_launch_reopen_and_render_keep_ordinary_files_intact(self):
        (self.parent / "world.db").write_bytes(b"untouched")
        with (
            patch.object(
                runner, "_provider", side_effect=AssertionError("gateway contacted")
            ),
            patch.dict(os.environ, {"STUDIO_EVAL_KEY": "test-only"}),
        ):
            cfg = self.build()
            other = self.build()
            self.assertNotEqual(cfg.base_dir, other.base_dir)
            self.assertNotIn("test-only", self.output.getvalue())
            initial = p.manual.Manual(cfg).request("history", p.SCOPE)["runs"]
            self.assertEqual(len(initial), 1)
            again = p.reopen(self.parent, cfg.base_dir.name)
            self.assertEqual(
                p.manual.Manual(again).request("history", p.SCOPE)["runs"], initial
            )
            self.assertEqual(again.sources, ())
            self.assertEqual(again.get("admin.host"), "127.0.0.1")
            self.assertTrue(
                all(
                    again.path(k).is_relative_to(cfg.base_dir)
                    for k in ("paths.world_db", "paths.index_db", "paths.backup_dir")
                )
            )
            self.assertTrue(
                verify_snapshot(
                    again.path("paths.world_db"), again.path("paths.index_db")
                )["messages"]
            )
            with closing(
                p.db.connect(again.path("paths.world_db"), readonly=True)
            ) as w:
                self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            app = p.create_app(again, policy=p.AdminSecurityPolicy.from_config(again))
            self.assertFalse(app.state.router_errors)
            with TestClient(app, base_url="http://127.0.0.1:8893") as c:
                for path in (
                    "/govern",
                    "/ops",
                    "/views/map",
                    "/wiki",
                    "/studio",
                    "/inbox",
                ):
                    page = c.get(path)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("演练库", page.text)
            self.assertEqual((self.parent / "world.db").read_bytes(), b"untouched")

    def test_view_deltas_examples_and_explicit_task_windows(self):
        cfg = self.build()
        views = {v["name"]: v for v in p.dispatch(cfg, "catalog", p.SCOPE)["views"]}
        sel = dict(p.SCOPE, key=views["开发资料"]["key"])
        report = p.dispatch(cfg, "map", sel)
        self.assertEqual(
            (report["counts"]["before"], report["counts"]["added"]), (4, 2)
        )
        self.assertEqual(p.dispatch(cfg, "read", sel)["verification"]["passed"], 8)
        self.assertEqual(len(data_studio.dispatch(cfg, "groups", {})["groups"]), 1)
        m = p.manual.Manual(cfg, llm=lambda _: self.fail("preview must stay local"))
        self.assertEqual(m.request("coverage", p.SCOPE)["total"], 94)
        with closing(p.db.connect(cfg.path("paths.world_db"), readonly=True)) as w:
            oid = w.execute(
                "SELECT object_id FROM entities WHERE canonical_name='雾汀内测'"
            ).fetchone()[0]
        runs = [m.request("preview", req) for _, req in p._requests(oid)]
        self.assertEqual([r["selected"] for r in runs], [0, 84, 0])
        self.assertEqual([r["batches"] for r in runs], [1, 3, 1])

    def test_wrong_location_wrong_identity_and_missing_files_cannot_be_reopened(self):
        cfg = self.build()
        for value in (
            "..",
            "",
            str(cfg.base_dir),
            "../" + cfg.base_dir.name,
            "data",
            "practice-no",
        ):
            with self.assertRaises(ValueError):
                p.reopen(self.parent, value)
        with closing(p.db.connect(cfg.path("paths.world_db"))) as w:
            w.execute("UPDATE accounts SET account_id='different'")
        with self.assertRaises(ValueError):
            p.reopen(self.parent, cfg.base_dir.name)
        with self.assertRaises(ValueError):
            p.prepare(self.parent / "wechat-ai-bot-v3")
        (cfg.base_dir / "index.db").unlink()
        with self.assertRaises(ValueError):
            p.reopen(self.parent, cfg.base_dir.name)

    def test_startup_reopens_latest_without_creating_duplicate_tasks(self):
        with (
            patch.object(
                runner, "_provider", side_effect=AssertionError("no auto-start")
            ),
            redirect_stdout(self.output),
        ):
            first = p.latest(self.parent, 8893)
            second = p.latest(self.parent, 8893)
        self.assertEqual(first.base_dir, second.base_dir)
        m = p.manual.Manual(first, llm=lambda _: self.fail("cannot run on preview"))
        self.assertEqual(len(m.request("history", p.SCOPE)["runs"]), 1)
        self.assertTrue(m.request("options", {})["operator_samples"])
        ids = dict(project=1, lag=2, term=3, spec=4, party=5, test=10, patch=11)
        checks = m.request("preview", p._pinned(ids))["operator_samples"]
        self.assertEqual([v["expected"] for v in checks], [True] * 3 + [False] * 4)

    def test_reply_demo_requires_new_fixture_and_opt_in(self):
        from wxbot_studio.admin.data_context import inspect
        from wxbot_studio.admin.data_activity import activity
        from wxbot_studio.llm.types import CompletionResult, Usage
        from wxbot_studio.llm.providers import OpenAICompatClient

        def complete(req):
            self.assertEqual(req.spec.model_id, "cn:deepseek-v4.1-flash")
            self.assertEqual(req.spec.base_url, "http://127.0.0.1:7863/v1")
            body = (
                '{"intent":"local","standalone_query":"雾港来信 回声 岑舟 把回信 放在哪里",'
                '"target_types":["chapter"],"filters":{"work_title":"雾港来信","chapter_order":2},'
                '"needs":[{"key":"n1","subject":"《雾港来信》第二章《回声》岑舟","question":"岑舟把回信放在哪里，引用原句",'
                '"sources":["chapter"],"work_title":"雾港来信"}],"need_web":false,"reason_code":"chapter_quote"}'
                if req.purpose == "router"
                else "缝进灰帆下摆。"
            )
            return CompletionResult(
                text=body, spec=req.spec, usage=Usage(total_tokens=55)
            )

        with (
            redirect_stdout(self.output),
            redirect_stderr(self.output),
            patch.dict(os.environ, STUDIO_EVAL_KEY="unit-only"),
            patch.object(OpenAICompatClient, "complete", side_effect=complete) as mock,
        ):
            with self.assertRaises(SystemExit):
                p.main(["--latest", "--reply-demo", "--prepare-only"])
            cfg = p.prepare(self.parent, reply_demo=True)
            again = p.reopen(self.parent, cfg.base_dir.name)
            self.assertEqual(mock.call_count, 2)
            events = activity(again, dict(mode="logs", kind="turn"))
            self.assertEqual(events["summary"]["total"], 110)
            args = dict(p.SCOPE, id=events["rows"][0]["id"])
            detail = inspect(again, args)
            self.assertEqual(detail["visibility"], "captured")
            self.assertIn("灰帆", detail["final"]["text"])
            self.assertTrue(detail["calls"][1]["no_tools"])
            self.assertEqual(
                detail["calls"][1]["messages"][-1]["text"].count(
                    "岑舟把回信缝进灰帆下摆。"
                ),
                1,
            )
            self.assertEqual(
                detail["compiled"]["sizes"]["passage_duplicates_dropped"], 1
            )
            self.assertTrue(any(c["merged"] for c in detail["retrieval"]["candidates"]))
            self.assertTrue(any(c["object"] for c in detail["compiled"]["materials"]))
            record = data_studio.dispatch(again, "record", args)
            self.assertEqual(record["reply"], detail["final"]["text"])
            self.assertEqual(record["summary"], events["summary"])
            chapter = next(m for m in detail["compiled"]["materials"] if m["object"])
            self.assertIn("#passage", chapter["reader"])
            with closing(p.db.connect(cfg.path("paths.world_db"))) as world:
                world.execute(
                    "UPDATE objects SET version=version+1 WHERE id=?",
                    (chapter["object"],),
                )
            again_detail = inspect(again, args)
            old = next(m for m in again_detail["compiled"]["materials"] if m["object"])
            self.assertNotIn("reader", old)
            self.assertEqual(old["text"], chapter["text"])
            self.assertNotEqual(old["version"], old["current"])

    def test_reopening_never_automatically_runs_the_model(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            p.prepare(self.parent, live=True)
        self.assertFalse(list(self.parent.iterdir()))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            p.main(["--open", "practice-abcdefgh", "--live", "--prepare-only"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
