"""The independent FTS build and approval loop never write to an existing index."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "tools"),
    str(ROOT / "tools/eval"),
    str(ROOT / "tests/curator"),
    str(ROOT / "src"),
]

from build_text_index import build
import run_admin
from run_admin import _check_explicit_index, _find_text_copy, _ask_gateway_key
import os
import io
from contextlib import redirect_stdout
from getpass import GetPassWarning
from test_recheck import publish
from test_align_index import drift
from wxbot_studio.admin import data_ops
from wxbot_studio.curator import recheck
from wxbot_studio.ontology import repo
from wxbot_studio.search import approved_sync, indexer
from wxbot_studio.storage import db, schema_index


class TestTextCopy(unittest.TestCase):
    def test_does_not_open_old_index_or_mutate_world(self):
        with drift() as (cfg, w, old, folder):
            old.execute("UPDATE chunks SET body='old and unusable'")
            prior = (w.total_changes, old.total_changes)
            watched = []
            real = db.connect

            def track(path, **kwargs):
                watched.append((Path(path).resolve(), kwargs.get("readonly")))
                return real(path, **kwargs)

            with patch.object(db, "connect", track):
                report = build(folder)
            path = Path(report["candidate"])
            self.assertEqual(
                watched, [(folder.resolve() / "world.db", True), (path, None)]
            )
            self.assertEqual(report["coverage"]["issues"], 0)
            self.assertEqual(report["coverage"]["no_body"], 1)
            self.assertEqual(report["messages"], 5)
            self.assertEqual(
                _check_explicit_index(folder / "world.db", path), "独立全文副本"
            )
            self.assertFalse(report["vectors"])
            with closing(db.connect(path, readonly=True)) as copy:
                self.assertIsNone(approved_sync._identity(copy))
                self.assertEqual(schema_index.meta(copy)["embedding_mode"], "disabled")
                self.assertEqual(
                    tuple(
                        copy.execute(
                            "SELECT source_version,body FROM chunks"
                        ).fetchone()
                    ),
                    (2, "星夜集合信号"),
                )
            self.assertEqual(prior, (w.total_changes, old.total_changes))
            self.assertEqual(
                old.execute("SELECT body FROM chunks").fetchone()[0], "old and unusable"
            )
            self.assertNotEqual(report["candidate"], build(folder)["candidate"])

    def test_new_approval_can_be_indexed_without_a_vector_model(self):
        with drift() as (cfg, w, old, folder):
            original = old.total_changes
            report = build(folder)
            cfg.raw["paths"]["index_db"] = report["candidate"]
            status = data_ops.index_status(cfg)
            self.assertTrue(status["text_copy"] and status["text_only"])
            with closing(db.connect(report["candidate"])) as idx:
                pid = publish(w, idx)
                pending = recheck.approved(w, cfg, pid)
                self.assertTrue(pending["syncable"])
                result = approved_sync.sync_approved(w, idx, pid)
                self.assertEqual((result.chunks, result.embeddings), (1, 0))
                checked = recheck.approved(w, cfg, pid)
                self.assertEqual(checked["status"], "ok", checked)
                self.assertEqual(
                    [v["selected"] for v in checked["cases"]], [True, True, False]
                )
                self.assertTrue(checked["target_only"])
                self.assertEqual(
                    int(schema_index.meta(idx)["synced_seq"]), report["cursor"]
                )
            self.assertEqual(original, old.total_changes)
            self.assertEqual(
                old.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 1
            )

    def test_only_latest_known_versions_and_active_messages(self):
        with drift() as (_, w, idx, folder):
            for uid, action, version in (
                ("m1", "archive", 2),
                ("m2", "delete", 2),
                ("m2", "upsert", 3),
            ):
                w.execute(
                    "INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,aggregate_version,created_at)"
                    " VALUES('message',?,?,?,'2026-12-13')",
                    (uid, action, version),
                )
            out = build(folder)
            self.assertEqual((out["messages"], out["excluded"]), (4, 1))
            with closing(db.connect(out["candidate"], readonly=True)) as conn:
                self.assertFalse(
                    conn.execute(
                        "SELECT 1 FROM message_docs WHERE msg_uid='m1'"
                    ).fetchone()
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT source_version FROM message_docs WHERE msg_uid='m2'"
                    ).fetchone()[0],
                    3,
                )

    def test_mixed_snapshot_is_never_returned(self):
        with drift() as (_, w, idx, folder):
            writer = indexer.rebuild_fts

            def change(index):
                repo.touch_object(w, 1)
                writer(index)

            with (
                patch.object(indexer, "rebuild_fts", change),
                self.assertRaises(ValueError),
            ):
                build(folder)
            self.assertFalse(list(folder.glob("text-*")))
            with (
                patch.object(
                    indexer, "rebuild_fts", side_effect=sqlite3.OperationalError()
                ),
                self.assertRaises(sqlite3.Error),
            ):
                build(folder)
            self.assertFalse(list(folder.glob("text-*")))
            self.assertTrue((folder / "index.db").exists())

    def test_auto_copy_uses_only_matching_original_text_and_readonly_files(self):
        with drift() as (_, w, idx, folder):
            world = folder / "world.db"
            with self.assertRaises(ValueError):
                _find_text_copy(world)
            report = build(folder)
            valid = Path(report["candidate"])
            invalid = Path(build(folder)["candidate"])
            with closing(db.connect(invalid)) as other:
                other.execute("UPDATE message_docs SET content_hash='incompatible'")
            before = (w.total_changes, idx.total_changes)
            path, stats = _find_text_copy(world)
            self.assertEqual(path, valid)
            self.assertEqual(stats["messages"], report["messages"])
            self.assertEqual(stats["chunks"], report["chunks"])
            self.assertEqual(before, (w.total_changes, idx.total_changes))
            with closing(db.connect(valid)) as other:
                other.execute(
                    "UPDATE chunks SET body='foreign' WHERE parent_type='object'"
                )
            with self.assertRaises(ValueError):
                _find_text_copy(world)

    def test_same_ids_after_restore_or_new_scope_are_not_accepted(self):
        with drift() as (_, w, idx, folder):
            first = Path(build(folder)["candidate"])
            w.execute("UPDATE messages SET content='changed' WHERE msg_uid='m1'")
            with self.assertRaises(ValueError):
                _find_text_copy(folder / "world.db")
            second = Path(build(folder)["candidate"])
            self.assertNotEqual(first, second)
            self.assertEqual(_find_text_copy(folder / "world.db")[0], second)
            w.execute("UPDATE messages SET group_scope_id=4 WHERE msg_uid='m1'")
            with self.assertRaises(ValueError):
                _find_text_copy(folder / "world.db")

    def test_only_checks_flags_no_gateway_or_server(self):
        with drift() as (cfg, w, idx, folder):
            build(folder)
            out = io.StringIO()
            with (
                patch.object(run_admin, "load_config", return_value=cfg),
                patch.object(run_admin, "_ask_gateway_key", side_effect=AssertionError),
                patch("uvicorn.run", side_effect=AssertionError),
                patch.dict(os.environ, {"STUDIO_EVAL_KEY": "hidden-test-value"}),
                redirect_stdout(out),
            ):
                result = run_admin.main(
                    [
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8889",
                        "--check-only",
                        "--ask-key",
                        "--text-copy",
                    ]
                )
            self.assertEqual(result, 0)
            self.assertIn("未启动服务", out.getvalue())
            self.assertNotIn("hidden-test-value", out.getvalue())
            self.assertEqual(cfg.path("paths.index_db"), folder / "index.db")

    def test_only_unique_configured_loopback_key_can_be_reused(self):
        good = dict(base_url="http://127.0.0.1:7863/v1/", api_key="local-key")
        other = dict(base_url="https://example.invalid/v1", api_key="remote-key")

        def select(*providers):
            return run_admin._configured_gateway({"llm.providers": list(providers)})

        with (
            patch.dict(os.environ, {"STUDIO_EVAL_KEY": ""}),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertFalse(select(other))
            self.assertFalse(select(dict(good, base_url=good["base_url"] + "other")))
            self.assertFalse(select(good, dict(good, api_key="different")))
            self.assertEqual(os.environ["STUDIO_EVAL_KEY"],"")
            self.assertTrue(select(good,good,other))
            self.assertEqual(os.environ["STUDIO_EVAL_KEY"],"local-key")
            self.assertFalse(select(dict(good,api_key="different")))
            self.assertNotIn("key",out.getvalue())

    def test_interactive_secret_is_optional_and_never_falls_back_to_echo(self):
        with (
            patch.dict(os.environ, {"STUDIO_EVAL_KEY": ""}),
            patch.object(sys.stdin, "isatty", return_value=True),
            redirect_stdout(io.StringIO()) as out,
        ):
            with patch("getpass.getpass", side_effect=GetPassWarning):
                _ask_gateway_key()
            self.assertFalse(os.environ["STUDIO_EVAL_KEY"])
            with patch("getpass.getpass", return_value="temporary-value") as ask:
                _ask_gateway_key()
                _ask_gateway_key()
                ask.assert_called_once()
            self.assertEqual(os.environ["STUDIO_EVAL_KEY"], "temporary-value")
            self.assertNotIn("temporary-value", out.getvalue())

    def test_corrupt_wrong_or_missing_explicit_index_is_refused(self):
        with drift() as (_, w, idx, folder):
            world = folder / "world.db"
            for path in (world, folder / "missing.db"):
                with self.assertRaises(ValueError):
                    _check_explicit_index(world, path)
            copy = Path(build(folder)["candidate"])
            with closing(db.connect(copy)) as test:
                test.execute(
                    "UPDATE index_meta SET value='999999' WHERE key='synced_seq'"
                )
            with self.assertRaises(ValueError):
                _check_explicit_index(world, copy)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
