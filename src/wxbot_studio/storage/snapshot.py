"""Save Studio's knowledge and private governance work together, off the live path.

A stable pair is required. Neither restore nor verification replaces a live file.
No models, configuration, vector resources or network are involved.
"""

from __future__ import annotations

from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import time

from . import db

WORLD = "world.db"
WORK = "world.db.govern.db"
FEED = "incoming.db"
MANIFEST = "studio-snapshot.json"
TABLES = {
    WORLD: (
        "schema_migrations",
        "messages",
        "objects",
        "proposals",
        "outbox_events",
        "runtime_channels",
        "runtime_turns",
        "runtime_receipts",
        "media_assets",
        "media_preferences",
        "media_message_refs",
        "media_simulations",
        "channel_sessions", "runtime_payloads", "simulated_peer_receipts",
        "real_import_runs", "legacy_knowledge_snapshots",
        "semantic_classes", "semantic_class_versions", "classification_settings",
        "field_templates", "field_template_versions", "records", "classification_lineage",
        "reorg_schema_meta", "reorg_changesets", "reorg_created_objects", "reorg_redirects",
        "reorg_changeset_objects", "reorg_changeset_relations", "reorg_source_ranges",
    ),
    FEED: ("feed_identity", "streams", "events"),
    WORK: (
        "jobs",
        "origins",
        "receipts",
        "activity_details",
        "view_versions",
        "view_samples",
        "studio_profiles",
        "studio_contexts",
        "studio_trials",
        "studio_cases",
        "studio_services",
        "studio_imports",
        "studio_search",
        "studio_search_checks",
        "studio_search_counts",
        "studio_search_cache",
        "studio_daily_plans",
        "studio_daily_runs",
        "studio_memo_drafts",
        "studio_games",
        "studio_game_events",
        "studio_public_policy", "studio_model_search",
        "memory_settings", "memory_events", "memory_jobs", "memory_drafts", "memory_audit",
    ),
}


def _folder(path):
    folder = Path(path).resolve(strict=True)
    if (
        not folder.is_dir()
        or any(s.casefold() == "wechat-ai-bot-v3" for s in folder.parts)
        or any(ch in str(folder) for ch in "#?%")
    ):
        raise ValueError("请选择独立的 Studio 数据目录，路径请避开 #、? 和 %。")
    return folder


def _files(folder):
    names = [WORLD]
    if (folder / WORK).exists() or (folder / WORK).is_symlink():
        names.append(WORK)
    elif any((folder / (WORK + ext)).exists() for ext in ("-wal", "-shm", "-journal")):
        raise ValueError("工作库缺失且仍有日志文件，请先核对来源。")
    if (folder / FEED).exists() or (folder / FEED).is_symlink():
        names.append(FEED)
    elif any((folder / (FEED + ext)).exists() for ext in ("-wal", "-shm", "-journal")):
        raise ValueError("独立收件箱缺失且仍有日志文件。")
    for name in names:
        file = folder / name
        if not file.is_file() or file.resolve() != file or file.stat().st_nlink != 1:
            raise ValueError("请选择本机 Studio 原始数据库文件所在的目录。")
    return names


def _counts(conn, name):
    tables = db.table_names(conn)
    if name == WORLD:
        required = set(TABLES[WORLD][:5])
        if (
            "schema_migrations" in tables
            and conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version=3"
            ).fetchone()
        ):
            required.update(TABLES[WORLD][5:8])
        if "schema_migrations" in tables and conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version=4"
        ).fetchone():
            required.update(TABLES[WORLD][8:12])
        if "schema_migrations" in tables and conn.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone():
            required.update(TABLES[WORLD][12:17])
        if "schema_migrations" in tables and conn.execute("SELECT 1 FROM schema_migrations WHERE version=7").fetchone():
            required.update(TABLES[WORLD][17:20])
        if "schema_migrations" in tables and conn.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
            required.update(TABLES[WORLD][20:24])
        if "schema_migrations" in tables and conn.execute("SELECT 1 FROM schema_migrations WHERE version=9").fetchone():
            required.update(TABLES[WORLD][24:])
        if not required.issubset(tables):
            raise ValueError("未识别到 Studio 世界库。")
    elif name == FEED:
        if not set(TABLES[FEED]).issubset(tables):
            raise ValueError("未识别到独立事件收件箱。")
    elif not {"jobs", "origins", "receipts"}.issubset(tables):
        raise ValueError("未识别到对应的工作库。")
    elif conn.execute(
        "SELECT 1 FROM jobs WHERE status IN ('queued','running') AND lease>? LIMIT 1",
        (time.time(),),
    ).fetchone():
        raise ValueError("管家仍有任务，请在完成或停止后重试。")
    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in TABLES[name]
        if table in tables
    }


def _hash(file):
    digest = hashlib.sha256()
    with file.open("rb") as src:
        for buf in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(buf)
    return digest.hexdigest()


def _copy(conn, path):
    with closing(db.connect(path)) as dst:
        conn.backup(dst)
        # A complete backup must be portable without any WAL sidecar.
        if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
            raise ValueError("无法生成独立的备份文件。")


def _state(conn):
    return conn.execute("PRAGMA data_version").fetchone()[0]


def _capture(folder, target=None):
    names = _files(folder)
    with ExitStack() as stack:
        conns = {
            name: stack.enter_context(closing(db.connect(folder / name, readonly=True)))
            for name in names
        }
        versions = {name: _state(conn) for name, conn in conns.items()}
        for conn in conns.values():
            conn.execute("BEGIN")
        counts = {name: _counts(conn, name) for name, conn in conns.items()}
        if target is not None:
            for name, conn in conns.items():
                _copy(conn, target / name)
        for conn in conns.values():
            conn.rollback()
        # Test after leaving all read snapshots. A concurrent write to either
        # database (including creating the first journal) makes this pair stale.
        if _files(folder) != names or any(
            _state(conn) != versions[name] for name, conn in conns.items()
        ):
            raise ValueError("备份过程中有新写入，未发布本次副本。请在空闲时重试。")
    return counts


def _inspect(folder, expected):
    names = _files(folder)
    if not isinstance(expected, dict) or set(expected) != set(names):
        raise ValueError("实际文件与本次备份清单不符。")
    if {p.name for p in folder.iterdir()} - {MANIFEST, *names}:
        raise ValueError("备份中有额外文件，不能混用不同快照或日志。")
    result = {}
    for name in names:
        file = folder / name
        item = expected[name]
        if not isinstance(item, dict) or _hash(file) != item.get("sha256"):
            raise ValueError("备份校验码不符。")
        with closing(db.connect(file, readonly=True)) as c:
            rows = _counts(c, name)
            if (
                rows != item.get("rows")
                or db.integrity_check(c) != "ok"
                or db.foreign_key_violations(c)
            ):
                raise ValueError("备份行数、完整性或外键检查未通过。")
            result[name] = rows
    return result


def _manifest(folder):
    path = folder / MANIFEST
    if not path.is_file() or path.resolve() != path or path.stat().st_size > 16384:
        raise ValueError("缺少完整的 Studio 备份清单。")
    report = json.loads(path.read_text("utf-8"))
    if not isinstance(report, dict) or report.get("format") != "studio-snapshot-v1":
        raise ValueError("备份格式不匹配。")
    return report.get("files")


def create(data_dir):
    folder = _folder(data_dir)
    _files(folder)
    dest = folder / "backups"
    if dest.resolve() != dest:
        raise ValueError("请使用 Studio 内的独立备份目录。")
    dest.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with tempfile.TemporaryDirectory(dir=dest, prefix=".saving-") as tmp:
        stage = Path(tmp) / "pair"
        stage.mkdir()
        rows = _capture(folder, stage)
        files = {
            name: dict(sha256=_hash(stage / name), rows=count)
            for name, count in rows.items()
        }
        _inspect(stage, files)
        report = dict(format="studio-snapshot-v1", created_utc=stamp, files=files)
        (stage / MANIFEST).write_text(json.dumps(report, indent=2), encoding="utf-8")
        target = dest / (
            "studio-" + stamp + "-" + Path(tmp).name.removeprefix(".saving-")
        )
        if target.exists():
            raise ValueError("备份目录重名，请重试。")
        stage.rename(target)
    return dict(backup=str(target), rows=rows)


def verify(path, *, restore=False):
    folder = _folder(path)
    files = _manifest(folder)
    rows = _inspect(folder, files)
    if not restore:
        return dict(verified=True, rows=rows)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".restore-") as tmp:
        stage = Path(tmp) / "pair"
        stage.mkdir()
        for name in rows:
            shutil.copyfile(folder / name, stage / name)
        _inspect(stage, files)
        target = folder.parent / (
            "restored-" + Path(tmp).name.removeprefix(".restore-")
        )
        if target.exists():
            raise ValueError("恢复目录重名，请重试。")
        stage.rename(target)
    return dict(restored=str(target), rows=rows)
