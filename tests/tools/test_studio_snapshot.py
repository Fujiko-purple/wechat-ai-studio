"""A portable backup must keep the authority and private journal in the same pair."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tools/eval"), str(ROOT / "src")]

from build_text_index import build, verify_snapshot
import studio_snapshot as cli
from wxbot_studio.storage import snapshot as snap
from test_align_index import drift
from wxbot_studio.curator import view_store
from wxbot_studio.curator.workspace import Journal
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db, worklog


def _seed(folder):
    log = Journal(folder / snap.WORLD)
    with log.open(create=True) as w:
        w.execute("INSERT INTO origins VALUES('b','2026-12-12')")
        w.execute("INSERT INTO receipts VALUES('b','m','sha',0,'j')")
        w.execute(
            "INSERT INTO jobs VALUES('j','b','completed',0,'2026-12-13','{}','{}')"
        )
        w.execute("INSERT INTO activity_details VALUES('j',1,'{}')")
    rule = view_store.read(log, "b", "all")["definition"]
    rule["name"] = "联合调试资料"
    sample = dict(id=1, member=None, version=2, identity="identity", expected=True)
    added = view_store.save(log, "b", "", 0, rule, samples=[sample])
    return log, added["key"]


class TestSnapshot(unittest.TestCase):
    def test_restore_views_receipts_history_and_knowledge_without_old_index(self):
        with drift() as (_, w, idx, folder):
            log, key = _seed(folder)
            old = (w.total_changes, idx.total_changes)
            with log.open(write=True) as ctl:
                ctl.execute("INSERT INTO receipts VALUES('b','m2','sha',0,'j')")
                self.assertTrue(Path(str(log.path) + "-wal").exists())
                saved = snap.create(folder)
            self.assertEqual(old, (w.total_changes, idx.total_changes))
            path = Path(saved["backup"])
            self.assertEqual(
                set(p.name for p in path.iterdir()),
                {snap.WORLD, snap.WORK, snap.MANIFEST},
            )
            self.assertTrue(snap.verify(path)["verified"])
            self.assertEqual(saved["rows"][snap.WORK]["view_samples"], 1)
            # A later change to the source pair may not leak into either copy.
            view_store.archive(log, "b", key, 1)
            with log.open(write=True) as ctl:
                ctl.execute("UPDATE origins SET since='2026-12-13'")
            other = snap.create(folder)
            self.assertNotEqual(saved["backup"], other["backup"])
            target = Path(snap.verify(path, restore=True)["restored"])
            self.assertNotEqual(
                target, Path(snap.verify(path, restore=True)["restored"])
            )
            self.assertFalse((target / "index.db").exists())
            restored = Journal(target / snap.WORLD)
            self.assertFalse(view_store.read(restored, "b", key)["archived"])
            self.assertTrue(view_store.samples(restored, "b", key, 1)[0]["expected"])
            self.assertEqual(restored.since("b"), "2026-12-12")
            self.assertEqual(len(restored.receipts("b")), 2)
            self.assertEqual(restored.get("b", "j")["status"], "completed")
            with restored.open() as ctl:
                self.assertEqual(
                    ctl.execute("SELECT count(*) FROM activity_details").fetchone()[0],
                    1,
                )
            rebuilt = build(target)
            report = verify_snapshot(target / snap.WORLD, Path(rebuilt["candidate"]))
            self.assertEqual(report["messages"], saved["rows"][snap.WORLD]["messages"])
            self.assertTrue(view_store.read(log, "b", key)["archived"])

    def test_profile_trial_and_context_deadline_survive_paired_restore(self):
        with drift() as (_, w, idx, folder):
            _seed(folder)
            path = folder / snap.WORLD
            value = dict(
                persona="演练小助手", guidance="", router=[], reply=[], capture=1
            )
            worklog.save(path, "owner", 0, "activate", value, "test")
            worklog.trial(path, "owner", "trial", "running", dict(purpose="trial"))
            worklog.trial(
                path, "owner", "trial", "completed", dict(usage={"total_tokens": 70})
            )
            self.assertTrue(
                worklog.record(
                    path, "turn", "owner", "room", 1, {"version": 1, "calls": []}
                )
            )
            original = worklog.read_context(path, "turn", "owner", "room")
            saved = snap.create(folder)
            for key in ("studio_trials", "studio_contexts", "studio_profiles"):
                self.assertEqual(saved["rows"][snap.WORK][key], 1)
            self.assertNotIn("演练小助手", json.dumps(saved, ensure_ascii=False))
            target = (
                Path(snap.verify(Path(saved["backup"]), restore=True)["restored"])
                / snap.WORLD
            )
            with worklog.open_work(target) as log:
                self.assertEqual(
                    worklog.revision(log, "owner", applied=True)["value"], value
                )
            self.assertEqual(
                worklog.read_context(target, "turn", "owner", "room"), original
            )
            with patch(
                "wxbot_studio.storage.worklog.time.time",
                return_value=original["expires"] + 1,
            ):
                self.assertIsNone(worklog.read_context(target, "turn", "owner", "room"))
            self.assertIsNone(
                worklog.read_context(target, "turn", "owner", "unrelated")
            )

    def test_first_use_without_journal_does_not_create_one_or_copy_extra_files(self):
        with drift() as (_, w, idx, folder):
            (folder / "private.txt").write_text("private")
            prior = set(folder.iterdir())
            stream = io.StringIO()
            with redirect_stdout(stream):
                self.assertEqual(cli.main(["--check", str(folder)]), 0)
            self.assertEqual(prior, set(folder.iterdir()))
            path = Path(snap.create(folder)["backup"])
            self.assertEqual(set(snap.verify(path)["rows"]), {snap.WORLD})
            self.assertFalse((folder / snap.WORK).exists())
            self.assertFalse((path / "private.txt").exists())
            (folder / (snap.WORK + "-wal")).write_bytes(b"orphan")
            with self.assertRaises(ValueError):
                snap.create(folder)

    def test_snapshot_rejected_when_governance_is_active(self):
        with drift() as (_, w, idx, folder):
            log, key = _seed(folder)
            with log.open(write=True) as c:
                c.execute(
                    "UPDATE jobs SET status='running', lease=?",
                    (int(time.time()) + 90,),
                )
            with self.assertRaisesRegex(ValueError, "仍有任务"):
                snap.create(folder)
            self.assertEqual(list((folder / "backups").iterdir()), [])
            with log.open(write=True) as c:
                c.execute("UPDATE jobs SET lease=0")
            self.assertTrue(snap.create(folder)["backup"])

    def test_simultaneous_commit_to_either_source_or_new_journal_blocks_publication(
        self,
    ):
        for kind in ("world", "work", "first"):
            with self.subTest(db=kind), drift() as (_, w, idx, folder):
                if kind != "first":
                    log, key = _seed(folder)
                original = snap._copy

                def edit(conn, path):
                    original(conn, path)
                    if path.name != snap.WORLD:
                        return
                    if kind == "world":
                        repo.touch_object(w, 1)
                    elif kind == "work":
                        view_store.archive(log, "b", key, 1)
                    else:
                        _seed(folder)

                with (
                    patch.object(snap, "_copy", edit),
                    self.assertRaisesRegex(ValueError, "新写入"),
                ):
                    snap.create(folder)
                self.assertEqual(list((folder / "backups").iterdir()), [])

    def test_rejects_tampered_manifests_databases_and_sidecars(self):
        with drift() as (_, w, idx, folder):
            _seed(folder)
            path = Path(snap.create(folder)["backup"])
            file = path / snap.MANIFEST
            manifest = file.read_bytes()
            bad = json.loads(manifest)
            bad["files"][snap.WORK]["rows"]["jobs"] = 15
            file.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                snap.verify(path, restore=True)
            file.write_bytes(manifest)
            wal = path / (snap.WORLD + "-wal")
            wal.write_bytes(b"not a valid backup")
            with self.assertRaises(ValueError):
                snap.verify(path)
            wal.unlink()
            with (path / snap.WORK).open("ab") as journal:
                journal.write(b"bad")
            with self.assertRaises(ValueError):
                snap.verify(path, restore=True)
            (path / snap.WORK).unlink()
            with self.assertRaises(ValueError):
                snap.verify(path, restore=True)
            self.assertFalse(list((folder / "backups").glob("restored-*")))

    def test_io_failure_never_replaces_an_older_pair_or_publishes_half(self):
        with drift() as (_, w, idx, folder):
            _seed(folder)
            path = Path(snap.create(folder)["backup"])
            with (
                patch.object(snap, "_copy", side_effect=sqlite3.OperationalError()),
                self.assertRaises(sqlite3.Error),
            ):
                snap.create(folder)
            with (
                patch.object(snap.shutil, "copyfile", side_effect=OSError()),
                self.assertRaises(OSError),
            ):
                snap.verify(path, restore=True)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertTrue(snap.verify(path)["verified"])

    def test_rejects_wrong_or_production_directories_and_an_unknown_work_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "WeChat-AI-Bot-V3"
            path.mkdir()
            with (
                patch.object(db, "connect", side_effect=AssertionError()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli.main(["--save", str(path)]), 1)
            self.assertFalse(list(path.iterdir()))
        with drift() as (_, w, idx, folder):
            with closing(db.connect(folder / snap.WORK)) as c:
                c.execute("CREATE TABLE different (a INT)")
            with self.assertRaises(ValueError):
                snap.create(folder)
            self.assertFalse(list((folder / "backups").iterdir()))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
