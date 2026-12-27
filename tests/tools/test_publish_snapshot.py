"""Publication must never make development history reachable in its Git store."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("publish_snapshot", ROOT / "tools/publish_snapshot.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wxbot-publish-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        cli.git(self.repo, "init", "--initial-branch=dev")
        self.write("README.md", "PrivatePerson secret-original-message\n")
        self.commit()
        self.old = cli.git(self.repo, "rev-parse", "HEAD").strip()
        self.write("README.md", "PrivatePerson current\n")
        self.write("src/test.py", 'NAME = "PrivatePerson"\n')
        self.write("docs/report.md", "private report body\n")
        self.commit()
        self.policy = self.repo / ".git/policy.json"

    def write(self, name, content):
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self):
        cli.git(self.repo, "add", "--all")
        cli.git(self.repo, "commit", "-m", "synthetic test")

    def configure(self, **extra):
        _, tree, files = cli.read_source(self.repo)
        config = {"reviewed_source_tree": tree, "reviewed_paths": list(files),
                  "replacements": {"PrivatePerson": "ExampleMember"},
                  "redacted_paths": ["docs/report.md"]}
        config.update(extra)
        self.policy.write_text(json.dumps(config), encoding="utf-8")

    def test_history_not_imported_and_worktree_index_unchanged(self):
        self.configure()
        self.write("local-untracked.txt", "never publish me")
        self.write("src/test.py", "unstaged development change")
        before_head = cli.git(self.repo, "rev-parse", "HEAD")
        before_index = (self.repo / ".git/index").read_bytes()
        result = cli.prepare(self.repo, self.policy, self.base / "export")
        store = cli.publication(self.repo)
        self.assertEqual(cli.git(store, "rev-list", "--count", "main", bare=True).strip(), b"1")
        self.assertEqual(cli.git(store, "cat-file", "-t", self.old.decode(), bare=True, allow_failure=True), b"")
        self.assertEqual(cli.git(self.repo, "rev-parse", "HEAD"), before_head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before_index)
        self.assertEqual(cli.git(self.repo, "branch", "--show-current").strip(), b"dev")
        self.assertIn("ExampleMember", (self.base / "export/README.md").read_text())
        self.assertIn("ExampleMember", (self.base / "export/src/test.py").read_text())
        self.assertNotIn("private report body", (self.base / "export/docs/report.md").read_text(encoding="utf-8"))
        self.assertFalse((self.base / "export/local-untracked.txt").exists())
        self.assertEqual(result["files"], 4)

    def test_second_snapshot_has_only_sanitized_parent(self):
        self.configure()
        first = cli.prepare(self.repo, self.policy)
        store = cli.publication(self.repo)
        state = cli.load_state(store)
        state["published_chain"] = state["chain"][:]
        cli.save_state(store, state)  # Model the receipt of a verified prior push.
        self.write("README.md", "PrivatePerson second\n")
        self.commit()
        self.configure()
        second = cli.prepare(self.repo, self.policy)
        self.assertEqual(cli.git(store, "rev-list", "--parents", "-n", "1", "main", bare=True).decode().split(),
                         [second["snapshot_commit"], first["snapshot_commit"]])
        self.assertEqual(len(cli.load_state(store)["chain"]), 2)

    def test_reprepare_does_not_preserve_unpublished_candidate(self):
        self.configure()
        first = cli.prepare(self.repo, self.policy)
        self.configure(replacements={"PrivatePerson": "BetterPlaceholder"})
        second = cli.prepare(self.repo, self.policy)
        store = cli.publication(self.repo)
        self.assertNotEqual(first["snapshot_commit"], second["snapshot_commit"])
        self.assertEqual(cli.git(store, "rev-list", "--parents", "main", bare=True).decode().split(),
                         [second["snapshot_commit"]])
        self.assertEqual(cli.load_state(store)["published_chain"], [])

    def test_unreviewed_binary_rejected_before_initializing_store(self):
        (self.repo / "preview.png").write_bytes(b"\x89PNG\x00private")
        self.commit()
        self.configure()
        with self.assertRaisesRegex(cli.SnapshotError, "unreviewed_binary"):
            cli.prepare(self.repo, self.policy)
        self.assertFalse(cli.publication(self.repo).exists())

    def test_stale_and_incomplete_review_rejected(self):
        self.configure(reviewed_source_tree="0" * 40)
        with self.assertRaisesRegex(cli.SnapshotError, "source_tree_not_reviewed"):
            cli.prepare(self.repo, self.policy)
        self.configure(reviewed_paths=["README.md"])
        with self.assertRaisesRegex(cli.SnapshotError, "source_paths_not_reviewed"):
            cli.prepare(self.repo, self.policy)

    def test_missing_policy_rejected(self):
        with self.assertRaises(FileNotFoundError):
            cli.prepare(self.repo, self.policy)
        self.assertFalse(cli.publication(self.repo).exists())

    def test_private_tracked_file_rejected(self):
        self.write("config/config.local.yaml", "api_key: private")
        self.commit()
        self.configure()
        with self.assertRaisesRegex(cli.SnapshotError, "private_file_forbidden"):
            cli.prepare(self.repo, self.policy)

    def test_omit_and_add_override_without_local_changes(self):
        (self.repo / "preview.png").write_bytes(b"\x89PNG\0private")
        self.commit()
        override = self.repo / ".git/safe-summary.md"
        override.write_text("PrivatePerson summary", encoding="utf-8")
        self.configure(omit_paths=["preview.png"], override_files={"docs/summary.md": str(override)})
        result = cli.prepare(self.repo, self.policy, self.base / "export")
        self.assertEqual(result["omitted"], 1)
        self.assertFalse((self.base / "export/preview.png").exists())
        self.assertEqual((self.base / "export/docs/summary.md").read_text(), "ExampleMember summary")
        self.assertFalse((self.repo / "docs/summary.md").exists())

    def test_export_never_overwrites_or_uses_repository(self):
        self.configure()
        for target in (self.base, self.repo / "export"):
            with self.assertRaisesRegex(cli.SnapshotError, "export_must_be_new_external_directory"):
                cli.prepare(self.repo, self.policy, target)
        self.assertFalse(cli.publication(self.repo).exists())

    def test_unmanaged_store_and_extra_ref_rejected(self):
        self.configure()
        cli.prepare(self.repo, self.policy)
        store = cli.publication(self.repo)
        cli.git(store, "update-ref", "refs/heads/unexpected", "main", bare=True)
        with self.assertRaisesRegex(cli.SnapshotError, "unexpected_publication_refs"):
            cli.prepare(self.repo, self.policy)

    def test_private_policy_cannot_be_used_as_override(self):
        self.configure(override_files={"docs/leak.json": str(self.policy)})
        with self.assertRaisesRegex(cli.SnapshotError, "policy_cannot_be_exported"):
            cli.prepare(self.repo, self.policy)

    def test_bare_local_config_cannot_redirect_push(self):
        self.configure()
        cli.prepare(self.repo, self.policy)
        store = cli.publication(self.repo)
        cli.git(store, "config", "url.https://invalid.example/.insteadOf", "https://github.com/", bare=True)
        with self.assertRaisesRegex(cli.SnapshotError, "unexpected_publication_config"):
            cli.push(self.repo)

    def test_word_replacements_and_nonrecursive_longest_match(self):
        value = cli.transform('甲 甲乙 "甲" PrivatePerson Person',
                              {"PrivatePerson": "Person", "Person": "Other"}, {"甲": "示例"})
        self.assertEqual(value, '示例 甲乙 "示例" Person Other')

    def test_push_only_fixed_explicit_ref_and_checks_remote(self):
        self.configure()
        prepared = cli.prepare(self.repo, self.policy)
        original_git = cli.git
        commands = []
        def fake_git(repo, *args, **kw):
            if args[0] in {"push", "ls-remote"}:
                commands.append(args)
                return ((prepared["snapshot_commit"] + "\trefs/heads/main\n").encode()
                        if args[0] == "ls-remote" else b"")
            return original_git(repo, *args, **kw)
        with patch.object(cli, "git", side_effect=fake_git):
            result = cli.push(self.repo)
        self.assertTrue(result["uploaded"])
        self.assertEqual(commands[0], ("push", "--porcelain", cli.TARGET,
                                      prepared["snapshot_commit"] + ":refs/heads/main"))
        self.assertEqual(len(commands), 2)
        state = cli.load_state(cli.publication(self.repo))
        self.assertEqual(state["published_chain"], [prepared["snapshot_commit"]])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SnapshotTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
