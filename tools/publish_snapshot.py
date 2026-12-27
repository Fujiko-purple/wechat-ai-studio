"""Publish a reviewed text snapshot without importing the development Git history.

The policy and the publication object's database remain local. This is not an
automatic privacy classifier: every source tree requires an explicit review.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

TARGET = "https://github.invalid/example/private-snapshot.git"
IDENTITY = "snapshot@users.noreply.github.com"
TEXT_SUFFIXES = {".py", ".md", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".txt",
                 ".html", ".css", ".js", ".svg", ".bat", ".cmd", ".ps1", ".sh"}
TEXT_NAMES = {".gitignore", ".gitattributes", ".gitkeep", "LICENSE"}


class SnapshotError(Exception):
    """Only public, non-content-bearing error codes are exposed by the CLI."""


def git(repo: Path, *args: str, data: bytes | None = None, bare: bool = False,
        allow_failure: bool = False) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GCM_GUI_PROMPT="false",
               GIT_AUTHOR_NAME="wxbot-studio", GIT_COMMITTER_NAME="wxbot-studio",
               GIT_AUTHOR_EMAIL=IDENTITY, GIT_COMMITTER_EMAIL=IDENTITY,
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    # Credential Manager is explicitly enabled only for the fixed HTTPS endpoint;
    # arbitrary inherited filters, hooks and configuration are never executed.
    command = ["git", "--git-dir", str(repo)] if bare else ["git", "-C", str(repo)]
    command += ["-c", "core.hooksPath=" + os.devnull]
    if args and args[0] in {"push", "ls-remote"}:
        command += ["-c", "credential.helper=", "-c", "credential.helper=manager"]
    p = subprocess.run(command + list(args), input=data, capture_output=True, env=env,
                       timeout=180)
    if p.returncode and not allow_failure:
        raise SnapshotError("git_command_failed:" + (args[0] if args else "unknown"))
    return p.stdout if p.returncode == 0 else b""


def safe_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or any(ord(c) < 32 for c in value):
        raise SnapshotError("invalid_repository_path")
    p = PurePosixPath(value)
    if p.is_absolute() or ":" in value or any(x in {".", "..", ".git"} for x in p.parts):
        raise SnapshotError("invalid_repository_path")
    if str(p) != value:
        raise SnapshotError("noncanonical_repository_path")
    return value


def allowed_path(path: str) -> None:
    p = PurePosixPath(safe_path(path))
    parts = {x.lower() for x in p.parts}
    name = p.name.lower()
    if parts & {"data", "logs", "backups", "node_modules", "__pycache__", ".venv", "venv"}:
        raise SnapshotError("runtime_path_forbidden")
    if name.startswith(".env") or name.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pem", ".key")):
        raise SnapshotError("private_file_forbidden")
    if "access_token" in name or name == "config.local.yaml":
        raise SnapshotError("private_file_forbidden")
    if p.parts[0] == "config" and path != "config/config.example.yaml" and not path.startswith("config/prompts/"):
        raise SnapshotError("nonexample_config_forbidden")


def read_source(root: Path) -> tuple[str, str, dict[str, tuple[str, bytes]]]:
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    tree = git(root, "rev-parse", commit + "^{tree}").decode().strip()
    records = git(root, "ls-tree", "-rz", "--full-tree", commit).split(b"\0")
    entries = []
    for record in records:
        if not record:
            continue
        meta, path_b = record.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        path = safe_path(path_b.decode("utf-8"))
        if mode not in {"100644", "100755"} or kind != "blob":
            raise SnapshotError("symlink_or_submodule_forbidden")
        entries.append((path, mode, oid))
    raw = git(root, "cat-file", "--batch", data=b"".join(oid.encode() + b"\n" for _, _, oid in entries))
    offset = 0
    files = {}
    for path, mode, expected in entries:
        end = raw.index(b"\n", offset)
        oid, kind, count = raw[offset:end].split()
        if oid.decode() != expected or kind != b"blob":
            raise SnapshotError("source_blob_mismatch")
        size = int(count)
        content = raw[end + 1:end + 1 + size]
        files[path] = (mode, content)
        offset = end + 2 + size
    return commit, tree, files


def rules(policy: dict, key: str) -> dict[str, str]:
    value = policy.get(key, {})
    if not isinstance(value, dict) or any(not isinstance(k, str) or not k or not isinstance(v, str) for k, v in value.items()):
        raise SnapshotError("invalid_replacement_rules")
    return value


def transform(text: str, ordinary: dict[str, str], words: dict[str, str]) -> str:
    # One alternation and one substitution: replacement values are never recursively
    # interpreted as new input and the longest literal wins.
    all_rules = sorted([(k, v, False) for k, v in ordinary.items()] +
                       [(k, v, True) for k, v in words.items()], key=lambda r: -len(r[0]))
    if not all_rules:
        return text
    parts = []
    for i, (key, _, word) in enumerate(all_rules):
        term = re.escape(key)
        if word:
            term = r"(?<![\w\u4e00-\u9fff])" + term + r"(?![\w\u4e00-\u9fff])"
        parts.append(f"(?P<r{i}>{term})")
    pattern = re.compile("|".join(parts))
    return pattern.sub(lambda m: all_rules[int(m.lastgroup[1:])][1], text)


def publication(root: Path) -> Path:
    git_dir = git(root, "rev-parse", "--absolute-git-dir").decode().strip()
    return Path(git_dir) / "github-publication.git"


def load_state(store: Path) -> dict | None:
    if not store.exists():
        return None
    state_path = store / "state.json"
    if (not state_path.is_file() or (store / "objects/info/alternates").exists()
            or (store / "commondir").exists() or store.is_symlink()
            or any((store / p).is_symlink() for p in ("objects", "refs", "config"))):
        raise SnapshotError("unmanaged_publication_store")
    config = git(store, "config", "--local", "--list", "--null", bare=True).split(b"\0")
    allowed_config = {b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.logallrefupdates",
                      b"core.symlinks", b"core.ignorecase"}
    if any(item and item.split(b"\n", 1)[0].lower() not in allowed_config for item in config):
        raise SnapshotError("unexpected_publication_config")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("version") != 1 or state.get("target") != TARGET:
        raise SnapshotError("publication_state_invalid")
    chain = state.get("chain", [])
    if not chain or any(not re.fullmatch(r"[0-9a-f]{40,64}", x) for x in chain):
        raise SnapshotError("publication_chain_invalid")
    published = state.get("published_chain", [])
    if published != chain and published != chain[:-1]:
        raise SnapshotError("published_ancestry_invalid")
    refs = git(store, "for-each-ref", "--format=%(refname) %(objectname)", bare=True).decode().splitlines()
    if refs != ["refs/heads/main " + chain[-1]]:
        raise SnapshotError("unexpected_publication_refs")
    history = git(store, "rev-list", "--reverse", "--parents", "main", bare=True).decode().splitlines()
    expected = [oid + (" " + chain[i-1] if i else "") for i, oid in enumerate(chain)]
    if history != expected:
        raise SnapshotError("publication_ancestry_invalid")
    if git(store, "rev-parse", "main^{tree}", bare=True).decode().strip() != state.get("tree"):
        raise SnapshotError("publication_tree_invalid")
    return state


def prepare(root: Path, policy_path: Path, export: Path | None = None) -> dict:
    root = Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    commit, source_tree, source = read_source(root)
    if policy_path.resolve().is_relative_to(root) and policy_path.resolve().relative_to(root).as_posix() in source:
        raise SnapshotError("policy_must_not_be_tracked")
    policy = json.loads(policy_path.read_text(encoding="utf-8-sig"))
    if policy.get("reviewed_source_tree") != source_tree:
        raise SnapshotError("source_tree_not_reviewed")
    if set(policy.get("reviewed_paths", [])) != set(source):
        raise SnapshotError("source_paths_not_reviewed")
    omitted = set(policy.get("omit_paths", []))
    redacted = set(policy.get("redacted_paths", []))
    binary = set(policy.get("allow_binary_paths", []))
    overrides = policy.get("override_files", {})
    if (omitted | redacted | binary) - source.keys() or not isinstance(overrides, dict):
        raise SnapshotError("policy_path_not_in_source")
    if omitted & (redacted | binary | overrides.keys()):
        raise SnapshotError("conflicting_path_rules")
    ordinary, words = rules(policy, "replacements"), rules(policy, "word_replacements")
    output = {}
    for path in sorted(source.keys() | overrides.keys()):
        if path in omitted:
            continue
        allowed_path(path)
        mode, content = source.get(path, ("100644", b""))
        if path in overrides:
            override_path = Path(overrides[path]).resolve()
            if override_path == policy_path.resolve():
                raise SnapshotError("policy_cannot_be_exported")
            content = override_path.read_bytes()
        elif path in redacted:
            if path.endswith(".json"):
                content = b'{"redacted":true,"note":"Historical local report omitted from publication."}\n'
            elif path.endswith(".md"):
                content = "# 本地历史资料\n\n此报告的原始内容仅保留在本机，未随脱敏快照上传。当前状态与后续工作请从文档入口和路线图读取。\n".encode()
            else:
                raise SnapshotError("redaction_format_unsupported")
        p = PurePosixPath(path)
        is_text = p.suffix.lower() in TEXT_SUFFIXES or p.name in TEXT_NAMES
        if not is_text:
            if path not in binary:
                raise SnapshotError("unreviewed_binary_or_file_type")
        else:
            if b"\0" in content:
                raise SnapshotError("binary_in_text_file")
            content = transform(content.decode("utf-8"), ordinary, words).encode("utf-8")
        output[path] = (mode, content)
    output["SNAPSHOT.md"] = ("100644", (
        "# 脱敏发布快照\n\n"
        f"本地源提交：`{commit}`\n\n"
        "此快照只包含经过本轮人工审查和本机策略处理的代码、合成测试及文档。"
        "不包含本地原始提交历史、真实数据库、群聊原件、私有策略、配置或凭据。"
        "被省略的历史报告保留占位说明。源提交编号仅用于本机对应，不代表该提交已上传。\n\n"
        "第一版是无父提交；后续版本只连接先前的净化版本。"
        "测试与上线状态见 docs/STATE.md 和 docs/ROADMAP-NEXT.md；"
        "发布快照不等于已完成真实资料质量验证或线上接管。\n"
    ).encode("utf-8"))
    if export is not None:
        export = export.resolve()
        if export.is_relative_to(root) or export.exists():
            raise SnapshotError("export_must_be_new_external_directory")
    store = publication(root)
    state = load_state(store)
    if state is None:
        git(root, "init", "--bare", "--initial-branch=main", str(store))
    with tempfile.TemporaryDirectory(prefix="wxbot-publish-") as temp:
        folder = Path(temp)
        paths = []
        for path, (_, content) in output.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            paths.append(target.as_posix())
        object_ids = git(store, "hash-object", "-w", "--no-filters", "--stdin-paths", bare=True,
                         data="".join(json.dumps(p, ensure_ascii=False) + "\n" for p in paths).encode()).decode().splitlines()
        if len(object_ids) != len(output):
            raise SnapshotError("blob_write_count_mismatch")
        hierarchy = {}
        for (path, (mode, _)), oid in zip(output.items(), object_ids):
            current = hierarchy
            parts = path.split("/")
            for part in parts[:-1]:
                current = current.setdefault(part, {})
            current[parts[-1]] = (mode, oid)
        def tree_node(node):
            records = []
            for name, value in node.items():
                if isinstance(value, dict):
                    mode, kind, oid = "040000", "tree", tree_node(value)
                else:
                    mode, oid = value
                    kind = "blob"
                records.append(f"{mode} {kind} {oid}\t{name}".encode() + b"\0")
            return git(store, "mktree", "-z", bare=True, data=b"".join(records)).decode().strip()
        tree = tree_node(hierarchy)
        chain = state.get("published_chain", [])[:] if state else []
        parents = ["-p", chain[-1]] if chain else []
        snapshot = git(store, "commit-tree", tree, *parents, bare=True,
                       data=("Reviewed sanitized snapshot from " + commit + "\n").encode()).decode().strip()
        previous = state["chain"][-1] if state else "0" * len(snapshot)
        published_chain = chain[:]
        chain.append(snapshot)
        receipt = {"version": 1, "target": TARGET, "source_commit": commit,
                   "source_tree": source_tree, "snapshot_commit": snapshot, "tree": tree,
                   "chain": chain, "published_chain": published_chain, "files": len(output),
                   "omitted": len(omitted), "redacted": len(redacted)}
        if export is not None:
            export.mkdir(parents=True, exist_ok=False)
            for path, (_, content) in output.items():
                destination = export / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
        git(store, "update-ref", "refs/heads/main", snapshot, previous, bare=True)
        save_state(store, receipt)
    return {k: receipt[k] for k in ("source_commit", "snapshot_commit", "files", "omitted", "redacted")}


def save_state(store: Path, state: dict) -> None:
    temp_state = store / "state.json.tmp"
    temp_state.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temp_state.replace(store / "state.json")


def push(root: Path) -> dict:
    store = publication(root)
    state = load_state(store)
    if state is None:
        raise SnapshotError("prepare_required")
    git(store, "push", "--porcelain", TARGET,
        state["snapshot_commit"] + ":refs/heads/main", bare=True)
    refs = git(store, "ls-remote", "--heads", "--tags", TARGET, bare=True).decode().splitlines()
    if refs != [state["snapshot_commit"] + "\trefs/heads/main"]:
        raise SnapshotError("remote_ref_verification_failed")
    state["published_chain"] = state["chain"][:]
    save_state(store, state)
    return {"uploaded": True, "url": TARGET.removesuffix(".git"), "branch": "main",
            "snapshot_commit": state["snapshot_commit"], "source_commit": state["source_commit"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare")
    p.add_argument("--policy", type=Path, required=True)
    p.add_argument("--export", type=Path)
    commands.add_parser("push")
    args = parser.parse_args(argv)
    try:
        result = prepare(args.repo, args.policy, args.export) if args.command == "prepare" else push(args.repo)
    except (SnapshotError, OSError, ValueError, UnicodeError, subprocess.TimeoutExpired) as e:
        code = str(e) if isinstance(e, SnapshotError) else type(e).__name__
        print(json.dumps({"ok": False, "error": code}))
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
