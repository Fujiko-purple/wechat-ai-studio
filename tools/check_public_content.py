"""Read-only public-content guard for staged files and every candidate commit.

Default: --staged (the complete index, not the working tree).
Before pushing: --range origin/main..HEAD, or --all-history HEAD for a new
repository/branch without a trusted public base. Ranges scan each commit tree
and commit metadata, including a secret added then removed before HEAD.

Rules cannot recognize arbitrary private prose or establish consent. Review the
actual staged diff/commit range as well. This tool never rewrites files, commits,
contacts a remote, or prints matched values. Optional --policy must be outside
the worktree and may add exact forbidden_literals or hash-reviewed binaries.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


MAX_BYTES = 8 * 1024 * 1024
RUNTIME_DIRS = {"data", "models", "stickers", "logs", "backups", "exports", "reports.local",
                ".venv", "venv", "node_modules", "__pycache__"}
SYNTHETIC_USERS = {"example", "user", "username", "host", "public", "default", "test"}
PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    ("credential_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|"
                                    r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}|AIza[A-Za-z0-9_-]{35})\b")),
    ("credential_assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|api[_-]?secret|access[_-]?token|auth[_-]?token|password|secret)"
        r"[\"']?\s*[:=]\s*([\"'])([^\r\n\"']{16,})\1")),
    ("credential_unquoted_assignment", re.compile(
        r"(?im)^[ \t]*(?:api[_-]?key|api[_-]?secret|access[_-]?token|auth[_-]?token|password|secret)"
        r"[ \t]*[:=][ \t]*([A-Za-z0-9_./+~=:-]{16,})[ \t]*(?:#.*)?$")),
    ("bearer_literal", re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~-]{20,})")),
    ("personal_directory", re.compile(
        r"(?i)(?:\b[A-Z]:[\\/]+Users[\\/]+|/home/|/Users/)([\w.-]+)")),
)


class ScanError(Exception):
    """Only fixed error codes reach the CLI, never Git stderr or policy values."""


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        result = subprocess.run(["git", "-C", str(root), *args], input=data,
                                capture_output=True, timeout=120, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise ScanError("git_unavailable_or_timed_out") from None
    if result.returncode:
        raise ScanError("git_read_failed")
    return result.stdout


def repository(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()


def resolve(root: Path, ref: str) -> str:
    if not ref or ref.startswith("-") or any(c in ref for c in "\r\n\0"):
        raise ScanError("invalid_revision")
    return git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def load_policy(root: Path, path: Path | None) -> dict:
    if path is None:
        return {"forbidden_literals": [], "reviewed_binary": []}
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ScanError("private_policy_link_forbidden")
    path = path.resolve()
    if path.is_relative_to(root):
        raise ScanError("policy_must_be_outside_worktree")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        raise ScanError("invalid_private_policy") from None
    if not isinstance(value, dict) or set(value) - {"forbidden_literals", "reviewed_binary"}:
        raise ScanError("invalid_private_policy")
    literals = value.get("forbidden_literals", [])
    binary = value.get("reviewed_binary", [])
    if (not isinstance(literals, list) or any(not isinstance(x, str) or len(x) < 3 for x in literals)
            or not isinstance(binary, list)):
        raise ScanError("invalid_private_policy")
    for row in binary:
        if (not isinstance(row, dict) or set(row) != {"path", "sha256"}
                or not isinstance(row["path"], str) or not isinstance(row["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
                or PurePosixPath(row["path"]).is_absolute() or ".." in PurePosixPath(row["path"]).parts
                or "\\" in row["path"] or ":" in row["path"]):
            raise ScanError("invalid_private_policy")
    return {"forbidden_literals": literals, "reviewed_binary": binary}


def path_rules(path: str) -> list[str]:
    p = PurePosixPath(path)
    name, parts = p.name.lower(), {x.lower() for x in p.parts}
    rules = []
    if parts & RUNTIME_DIRS:
        rules.append("runtime_path")
    env_example = name in {".env.example", ".env.sample", ".env.template"}
    if ((name.startswith(".env") and not env_example)
            or name.endswith((".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3",
                              ".pem", ".key", ".p12", ".pfx", ".log"))
            or re.search(r"\.local\.(?:ya?ml|json|toml|ini|env)$", name)
            or "access_token" in name):
        rules.append("private_runtime_file")
    return rules


def placeholder(value: str) -> bool:
    lowered = value.lower()
    words = set(re.split(r"[^a-z]+", lowered))
    return (lowered.startswith(("synthetic", "example", "dummy", "placeholder", "fake", "sk-synthetic-"))
            or bool(words & {"test", "testing", "sentinel", "placeholder", "dummy"})
            or "${" in value or value.startswith(("<", "[")))


def text_findings(text: str, policy: dict) -> list[tuple[int, str]]:
    found = set()
    for rule, regex in PATTERNS:
        for match in regex.finditer(text):
            if rule == "credential_token" and match.group().lower().startswith("sk-synthetic-"):
                continue
            if rule == "personal_directory" and match.group(1).lower() in SYNTHETIC_USERS:
                continue
            if rule in {"credential_assignment", "credential_unquoted_assignment", "bearer_literal"} and placeholder(match.group(2 if rule == "credential_assignment" else 1)):
                continue
            found.add((text.count("\n", 0, match.start()) + 1, rule))
    for literal in policy["forbidden_literals"]:
        start = 0
        while (offset := text.find(literal, start)) >= 0:
            found.add((text.count("\n", 0, offset) + 1, "private_literal"))
            start = offset + len(literal)
    return sorted(found)


def displayed_path(path: str, policy: dict) -> str:
    # A credential can also be a filename. Never echo it as a "safe" path.
    if text_findings(path, policy) or any(ord(c) < 32 for c in path):
        return "[redacted-path:" + hashlib.sha256(path.encode()).hexdigest()[:12] + "]"
    return path


def entries(root: Path, revision: str | None) -> list[tuple[str, str, str]]:
    if revision is None:
        records = git(root, "ls-files", "--stage", "-z").split(b"\0")
    else:
        records = git(root, "ls-tree", "-rz", "--full-tree", revision).split(b"\0")
    result = []
    for record in records:
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        fields = meta.decode("ascii").split()
        if revision is None:
            mode, oid, stage = fields
            if stage != "0":
                raise ScanError("unmerged_index")
        else:
            mode, kind, oid = fields
            if kind not in {"blob", "commit"}:
                raise ScanError("unexpected_tree_entry")
        result.append((path.decode("utf-8"), mode, oid))
    return result


def read_blobs(root: Path, ids: set[str]) -> tuple[dict[str, bytes], set[str]]:
    if not ids:
        return {}, set()
    ordered = sorted(ids)
    sizes = git(root, "cat-file", "--batch-check", data="".join(x + "\n" for x in ordered).encode())
    readable, large = [], set()
    for expected, row in zip(ordered, sizes.splitlines(), strict=True):
        oid, kind, size = row.decode().split()
        if oid != expected or kind != "blob":
            raise ScanError("unexpected_git_object")
        if int(size) > MAX_BYTES:
            large.add(oid)
        else:
            readable.append(oid)
    raw = git(root, "cat-file", "--batch", data="".join(x + "\n" for x in readable).encode()) if readable else b""
    blobs, offset = {}, 0
    for expected in readable:
        end = raw.index(b"\n", offset)
        oid, kind, size = raw[offset:end].decode().split()
        if oid != expected or kind != "blob":
            raise ScanError("unexpected_git_object")
        offset = end + 1
        count = int(size)
        blobs[oid] = raw[offset:offset + count]
        if len(blobs[oid]) != count:
            raise ScanError("incomplete_git_object")
        offset += count + 1
    return blobs, large


def scan(root: Path, *, commit: str | None = None, revision_range: str | None = None,
         all_history: str | None = None, policy_path: Path | None = None) -> dict:
    root = repository(root)
    policy = load_policy(root, policy_path)
    if sum(x is not None for x in (commit, revision_range, all_history)) > 1:
        raise ScanError("choose_one_scan_mode")
    if revision_range is not None:
        if revision_range.count("..") != 1 or "..." in revision_range:
            raise ScanError("range_requires_base_and_head")
        base, head = revision_range.split("..")
        first, last = resolve(root, base), resolve(root, head)
        git(root, "merge-base", "--is-ancestor", first, last)
        revisions = git(root, "rev-list", "--reverse", "--topo-order", last, "^" + first).decode().splitlines()
        mode = "range"
    elif all_history is not None:
        revisions = git(root, "rev-list", "--reverse", "--topo-order", resolve(root, all_history)).decode().splitlines()
        mode = "all-history"
    elif commit is not None:
        revisions, mode = [resolve(root, commit)], "commit"
    else:
        revisions, mode = [None], "staged"
    trees = [(rev, entries(root, rev)) for rev in revisions]
    ids = {oid for _, rows in trees for _, filemode, oid in rows if filemode in {"100644", "100755"}}
    blobs, large = read_blobs(root, ids)
    findings, seen, total_files = [], set(), 0

    def add(rev, path, line, rule):
        findings.append({"revision": rev or "staged", "path": displayed_path(path, policy),
                         "line": line, "rule": rule})

    for rev, rows in trees:
        if rev is not None:
            metadata = git(root, "cat-file", "commit", rev).decode("utf-8", errors="replace")
            for line, rule in text_findings(metadata, policy):
                add(rev, "[commit metadata]", line, rule)
        for path, filemode, oid in rows:
            total_files += 1
            # A duplicate file version has already been checked. Keep the first
            # offending revision so an intermediate leak remains attributable.
            if (path, filemode, oid) in seen:
                continue
            seen.add((path, filemode, oid))
            for rule in path_rules(path):
                add(rev, path, 0, rule)
            for _, rule in text_findings(path, policy):
                add(rev, path, 0, rule)
            if filemode not in {"100644", "100755"}:
                add(rev, path, 0, "symlink_or_submodule_requires_review")
                continue
            if oid in large:
                add(rev, path, 0, "oversized_file_requires_review")
                continue
            data = blobs[oid]
            try:
                if b"\0" in data:
                    raise UnicodeError()
                text = data.decode("utf-8-sig")
            except UnicodeError:
                digest = hashlib.sha256(data).hexdigest()
                if {"path": path, "sha256": digest} not in policy["reviewed_binary"]:
                    add(rev, path, 0, "binary_requires_review")
                # Exact private literals are still checked in binary bytes,
                # including binaries explicitly reviewed by hash.
                if any(x.encode() in data for x in policy["forbidden_literals"]):
                    add(rev, path, 0, "private_literal")
            else:
                for line, rule in text_findings(text, policy):
                    add(rev, path, line, rule)
    return {"ok": not findings, "mode": mode, "revisions": len(revisions),
            "files_examined": total_files, "unique_file_versions": len(seen), "blobs": len(ids),
            "findings": findings, "limits": "Pattern checks do not replace privacy/consent and diff review; range excludes its trusted base."}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--staged", action="store_true")
    selection.add_argument("--commit")
    selection.add_argument("--range", dest="revision_range")
    selection.add_argument("--all-history", nargs="?", const="HEAD")
    parser.add_argument("--policy", type=Path, help="Private JSON outside this worktree; never commit it")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = scan(args.root, commit=args.commit, revision_range=args.revision_range,
                      all_history=args.all_history, policy_path=args.policy)
    except (ScanError, UnicodeError, ValueError):
        # Even malformed Git/path/policy bytes must not escape in error strings.
        print(json.dumps({"ok": False, "error": "scan_failed_check_repository_revision_or_private_policy"}))
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"public-content: {'OK' if result['ok'] else 'BLOCKED'} ({result['mode']}, {result['revisions']} revisions, {result['unique_file_versions']} file versions)")
        for row in result["findings"]:
            print(f"{row['revision']} {row['path']}:{row['line']} {row['rule']}")
        print(result["limits"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
