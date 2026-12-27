"""Public checks must inspect Git objects, not only the final working tree."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("check_public_content", ROOT / "tools/check_public_content.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def credential():
    return "gh" + "p_" + "aB9" * 12


class PublicContentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="public-content-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repository"
        self.repo.mkdir()
        self.git("init", "--initial-branch=main")
        self.write("README.md", "Synthetic project\n")
        self.commit()

    def git(self, *args, data=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="Example", GIT_COMMITTER_NAME="Example",
                   GIT_AUTHOR_EMAIL="example@example.invalid", GIT_COMMITTER_EMAIL="example@example.invalid",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(["git", "-C", str(self.repo), "-c", "core.hooksPath=" + os.devnull, *args],
                                input=data, capture_output=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0, "synthetic Git command failed")
        return result.stdout

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def commit(self, message="Synthetic change"):
        self.git("add", "--all")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").decode().strip()

    def rules(self, result):
        return {x["rule"] for x in result["findings"]}

    def test_index_is_scanned_not_cleaner_working_tree_and_no_mutation(self):
        self.write("source.txt", credential())
        self.git("add", "source.txt")
        self.write("source.txt", "worktree has already been cleaned")
        before_index = (self.repo / ".git/index").read_bytes()
        before_head = self.git("rev-parse", "HEAD")
        result = guard.scan(self.repo)
        self.assertIn("credential_token", self.rules(result))
        self.assertEqual((self.repo / ".git/index").read_bytes(), before_index)
        self.assertEqual(self.git("rev-parse", "HEAD"), before_head)
        self.assertEqual((self.repo / "source.txt").read_text(), "worktree has already been cleaned")

    def test_untracked_and_unstaged_private_content_not_falsely_reported_as_commit(self):
        self.write("untracked.txt", credential())
        self.write("README.md", credential())
        self.assertTrue(guard.scan(self.repo)["ok"])

    def test_every_new_commit_scanned_even_when_head_is_clean(self):
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.write("source.txt", credential())
        bad = self.commit()
        self.write("source.txt", "clean final version")
        self.commit()
        self.assertTrue(guard.scan(self.repo, commit="HEAD")["ok"])
        result = guard.scan(self.repo, revision_range=base + "..HEAD")
        self.assertFalse(result["ok"])
        self.assertEqual(result["revisions"], 2)
        self.assertEqual(result["findings"][0]["revision"], bad)

    def test_commit_metadata_is_scanned(self):
        self.write("source.txt", "clean")
        self.commit("Accidentally included " + credential())
        result = guard.scan(self.repo, commit="HEAD")
        self.assertEqual(result["findings"][0]["path"], "[commit metadata]")
        self.assertNotIn(credential(), json.dumps(result))

    def test_full_history_does_not_assume_base_is_already_reviewed(self):
        self.write("source.txt", credential())
        bad = self.commit()
        self.write("source.txt", "clean")
        self.commit()
        self.assertTrue(guard.scan(self.repo, revision_range=bad + "..HEAD")["ok"])
        self.assertIn("credential_token", self.rules(guard.scan(self.repo, all_history="HEAD")))

    def test_runtime_paths_blocked_without_opening_any_working_database(self):
        self.write("data/sample.db", b"not an actual database")
        self.write("config/settings.local.yaml", "placeholder: true")
        self.write(".env", "placeholder: true")
        self.git("add", "--all")
        rules = self.rules(guard.scan(self.repo))
        self.assertIn("runtime_path", rules)
        self.assertIn("private_runtime_file", rules)

    def test_policy_is_external_and_content_bound_binary_review(self):
        self.write("diagram.png", b"\x89PNG\0synthetic image")
        self.git("add", "--all")
        self.assertIn("binary_requires_review", self.rules(guard.scan(self.repo)))
        policy = self.base / "policy.json"
        policy.write_text(json.dumps({"reviewed_binary": [{"path": "diagram.png", "sha256":
            hashlib.sha256((self.repo / "diagram.png").read_bytes()).hexdigest()}]}))
        self.assertTrue(guard.scan(self.repo, policy_path=policy)["ok"])
        self.write("diagram.png", b"\x89PNG\0changed image")
        self.git("add", "--all")
        self.assertIn("binary_requires_review", self.rules(guard.scan(self.repo, policy_path=policy)))
        private_in_repo = self.repo / ".git/private-policy.json"
        private_in_repo.write_text("{}")
        with self.assertRaises(guard.ScanError):
            guard.scan(self.repo, policy_path=private_in_repo)

    def test_private_policy_literals_detect_prose_binary_and_redact_filenames(self):
        marker = "Synthetic" + "PrivateMember"
        policy = self.base / "policy.json"
        policy.write_text(json.dumps({"forbidden_literals": [marker]}))
        self.write(marker + ".txt", "line one\n" + marker)
        self.write("image.bin", b"\0" + marker.encode())
        self.git("add", "--all")
        result = guard.scan(self.repo, policy_path=policy)
        self.assertEqual(sum(x["rule"] == "private_literal" for x in result["findings"]), 3)
        self.assertNotIn(marker, json.dumps(result))

    def test_known_synthetic_examples_allowed_but_realistic_literals_detected(self):
        policy = guard.load_policy(self.repo, None)
        safe = 'api_key="PRIVATE_TESTING_ONLY"\n' + "Bearer " + "syntheticBearerToken12345\n"
        safe += "C:" + "/Users/Example/private-host/example.txt\n"
        safe += "sk-" + "synthetic-clearly-labelled-fixture-12345\n"
        self.assertEqual(guard.text_findings(safe, policy), [])
        unsafe = 'api_key="' + "9aA7bB6cC5dD4eE3fF" + '"\n'
        unsafe += "C:" + "/Users/" + "PrivateHuman" + "/project/file.py\n"
        rules = {r for _, r in guard.text_findings(unsafe, policy)}
        self.assertEqual(rules, {"credential_assignment", "personal_directory"})

    def test_policy_symlink_rejected_before_reading(self):
        policy = self.base / "policy.json"
        policy.write_text("{}")
        with patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaises(guard.ScanError):
                guard.load_policy(self.repo, policy)

    def test_unquoted_yaml_env_and_escaped_user_paths_are_checked(self):
        policy = guard.load_policy(self.repo, None)
        content = "api_key: " + "aB9cD8eF7gH6iJ5kL4" + "\n"
        content += "PASSWORD=" + "qW8eR7tY6uI5oP4aS3" + "\n"
        content += "C:" + "\\\\Users\\\\" + "PrivateHuman" + "\\\\project\n"
        findings = guard.text_findings(content, policy)
        self.assertEqual(findings, [(1, "credential_unquoted_assignment"),
                                    (2, "credential_unquoted_assignment"), (3, "personal_directory")])

    def test_symlink_and_large_file_do_not_silently_skip_review(self):
        oid = self.git("hash-object", "-w", "--stdin", data=b"../outside-file").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", "120000," + oid + ",external-link")
        self.write("large.txt", b"a" * (guard.MAX_BYTES + 1))
        self.git("add", "large.txt")
        rules = self.rules(guard.scan(self.repo))
        self.assertIn("symlink_or_submodule_requires_review", rules)
        self.assertIn("oversized_file_requires_review", rules)

    def test_invalid_revision_policy_and_cli_errors_do_not_echo_private_values(self):
        private_value = "SyntheticPrivateMarker"
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = guard.main(["--root", str(self.repo), "--commit", private_value])
        self.assertEqual(code, 2)
        self.assertNotIn(private_value, stream.getvalue())
        with self.assertRaises(guard.ScanError):
            guard.scan(self.repo, revision_range="HEAD...HEAD")
        policy = self.base / "bad-policy.json"
        policy.write_text(json.dumps({"forbidden_literals": [private_value], "allow_everything": True}))
        with self.assertRaises(guard.ScanError):
            guard.scan(self.repo, policy_path=policy)

    def test_new_repository_staged_scan_does_not_require_initial_commit(self):
        new_repo = self.base / "empty"
        new_repo.mkdir()
        subprocess.run(["git", "init", str(new_repo)], capture_output=True, check=True)
        self.assertTrue(guard.scan(new_repo)["ok"])


if __name__ == "__main__":
    unittest.main()
