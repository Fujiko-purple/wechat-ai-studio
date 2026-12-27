"""storage.backup · world.db 在线备份、校验与轮转。

状态：W10 实现（w10-a3）。

职责（母文档 §15.1）：
- 用 **SQLite Online Backup API** 生成一致性备份（不 STOP 写入、不复制半截文件）
- 文件名含 **UTC 时间 + Schema 版本**：`world-YYYYmmddTHHMMSSZ-v<N>.db`
- 记录「开始 / 完成 / 大小 / SHA-256 / 校验结果 / 错误」到 `backup-log.jsonl`（一行一条，可 grep）
- 轮转：保留最近 N 份（默认读配置），**绝不删最后一份**
- 恢复演练：把备份复制到临时目录，真的打开它跑 `integrity_check` + 数对象

不做：
- 不备份 `index.db`（可从 world 重建）
- 不覆盖同名备份（UTC 时间到秒 + 版本号，重名说明同一秒内跑了两次，直接追加后缀）
- 不自动删除「唯一」备份：轮转永远至少留 1 份

契约：母文档 §15.1；docs/STATE.md §3
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: 备份文件名前缀与日志文件名。
PREFIX = "world-"
LOG_NAME = "backup-log.jsonl"

#: 默认保留份数（配置 `storage.backup_keep_count` 会覆盖它）。
DEFAULT_KEEP = 7

#: 表名：用来在恢复演练里核对「这份备份到底有几个对象」。
COUNT_TABLE = "objects"


class BackupError(RuntimeError):
    """备份或校验失败。"""


@dataclass(frozen=True)
class BackupResult:
    """一次备份的结果。`ok=False` 时 `error` 说明原因。"""

    path: tuple[Path, ...] = ()
    ok: bool = True
    error: str = ""
    bytes: int = 0
    sha256: str = ""
    schema_version: int | None = None
    objects: int | None = None
    integrity: str = ""
    started_at: str = ""
    finished_at: str = ""
    purged: tuple[Path, ...] = field(default_factory=tuple)

    @property
    def file(self) -> Path | None:
        return self.path[0] if self.path else None


def _utc_stamp(now: datetime | None = None) -> str:
    """UTC 时间戳（秒级），文件名与日志共用。"""
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _schema_version(conn: sqlite3.Connection) -> int | None:
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return None
    return int(row[0]) if row and row[0] is not None else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unique_path(directory: Path, base: str) -> Path:
    """同名就加 `-2`、`-3`……（同一秒内跑两次时不覆盖）。"""
    candidate = directory / (base + ".db")
    index = 2
    while candidate.exists():
        candidate = directory / (base + "-" + str(index) + ".db")
        index += 1
    return candidate


#: 备份文件名：world-<UTC>Z[-v<schema>][-<n>].db
_NAME_RE = re.compile(r"^world-(\d{8}T\d{6}Z)(?:-v(\d+))?(?:-(\d+))?\.db$")


def _sort_key(path: Path) -> tuple[str, int]:
    """按「时间戳 + 同秒内的第几份」排序——**不能只按文件名字典序**。

    字典序会把 `...Z-v2.db` 排在 `...Z-v2-2.db` 前面（'-' < '.'），于是同一秒里
    后做的那份反而被当成更旧，轮转就会删错。这里把后缀数字显式取出来比较。
    """
    match = _NAME_RE.match(path.name)
    if not match:
        return (path.name, 0)
    suffix = int(match.group(3) or 1)
    return (match.group(1), suffix)


def list_backups(directory: Path) -> list[dict[str, Any]]:
    """列出目录里所有 world 备份（按文件名倒序 = 新的在前）。"""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    items = []
    for path in sorted(directory.glob(PREFIX + "*.db"), key=_sort_key, reverse=True):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {"path": path, "name": path.name, "bytes": stat.st_size, "mtime_ms": int(stat.st_mtime * 1000)}
        )
    return items


def _append_log(directory: Path, record: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / LOG_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def create_backup(
    world_path: str | Path,
    backup_dir: str | Path,
    *,
    keep: int = DEFAULT_KEEP,
    now: datetime | None = None,
    verify: bool = True,
) -> BackupResult:
    """做一次一致性备份，返回结果（失败不抛，写成 `ok=False`）。

    失败语义：源库不存在 / 备份写不进去 / 校验不过 → `ok=False` 且 `error` 说明；
    **任何失败都不会动已存在的旧备份**。
    """
    world_path = Path(world_path)
    backup_dir = Path(backup_dir)
    started = _utc_stamp(now)
    if not world_path.is_file():
        result = BackupResult(ok=False, error="源库不存在：" + str(world_path), started_at=started)
        _append_log(backup_dir, {"event": "backup_failed", "at": started, "error": result.error})
        return result

    backup_dir.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect("file:" + str(world_path) + "?mode=ro", uri=True)
    schema_version = _schema_version(source)
    base = PREFIX + started + ("-v" + str(schema_version) if schema_version is not None else "")
    target = _unique_path(backup_dir, base)
    _append_log(backup_dir, {"event": "backup_start", "at": started,
                             "target": str(target), "source": str(world_path)})
    try:
        destination = sqlite3.connect(str(target))
        try:
            source.backup(destination)            # 一致性快照（在线，不阻塞写入）
        finally:
            destination.close()
    except (sqlite3.Error, OSError) as exc:
        source.close()
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        error = type(exc).__name__ + ": " + str(exc)
        _append_log(backup_dir, {"event": "backup_failed", "at": started, "error": error})
        return BackupResult(ok=False, error=error, started_at=started)

    try:
        integrity, objects = "未校验", None
        if verify:
            integrity, objects = _verify(target)
        size = target.stat().st_size
        digest = _sha256(target)
        finished = _utc_stamp(now)
        purged = _rotate(backup_dir, keep=keep, protect=target)
        _append_log(
            backup_dir,
            {"event": "backup_done", "at": finished, "target": str(target), "bytes": size,
             "sha256": digest, "integrity": integrity, "objects": objects,
             "schema_version": schema_version, "purged": [p.name for p in purged]},
        )
        return BackupResult(
            path=(target,), ok=True, bytes=size, sha256=digest, schema_version=schema_version,
            objects=objects, integrity=integrity, started_at=started, finished_at=finished,
            purged=tuple(purged),
        )
    finally:
        source.close()


def _verify(path: Path) -> tuple[str, int | None]:
    """打开备份做 `integrity_check` 并数对象；不过就抛 BackupError。"""
    conn = sqlite3.connect(str(path))
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if str(integrity).lower() != "ok":
            raise BackupError("integrity_check 不通过：" + str(integrity))
        try:
            objects = int(conn.execute("SELECT COUNT(*) FROM " + COUNT_TABLE).fetchone()[0])
        except sqlite3.Error:
            objects = None
        return str(integrity), objects
    finally:
        conn.close()


def _rotate(directory: Path, *, keep: int, protect: Path) -> list[Path]:
    """只保留最近 `keep` 份；`protect`（刚做好的这份）永不删。"""
    keep = max(1, int(keep))
    items = [item["path"] for item in list_backups(directory)]
    if len(items) <= keep:
        return []
    removed: list[Path] = []
    # list_backups 已按名字倒序（UTC 时间在名字里，字典序即时间序）
    for path in items[keep:]:
        if path == protect:
            continue
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            continue
    return removed


def restore_check(backup_path: str | Path, *, work_dir: str | Path | None = None) -> dict[str, Any]:
    """恢复演练：把备份复制到临时目录，真的打开它跑校验并数对象。

    为什么复制而不是直接打开原件：演练要证明「这份文件能独立活下来」，
    而直接打开原件只能证明「它能被读」，证明不了「换台机器还能用」。
    """
    backup_path = Path(backup_path)
    if not backup_path.is_file():
        raise BackupError("备份不存在：" + str(backup_path))
    holder = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="wxbot-restore-"))
    holder.mkdir(parents=True, exist_ok=True)
    restored = holder / "restored-world.db"
    shutil.copy2(backup_path, restored)
    conn = sqlite3.connect(str(restored))
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = [tuple(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
        counts = {}
        for table in ("objects", "messages", "chapters", "audit_logs", "proposals"):
            try:
                counts[table] = int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])
            except sqlite3.Error:
                counts[table] = None
        schema_version = _schema_version(conn)
    finally:
        conn.close()
    return {
        "backup": str(backup_path),
        "restored_to": str(restored),
        "integrity": str(integrity),
        "foreign_key_violations": len(foreign_keys),
        "counts": counts,
        "schema_version": schema_version,
        "ok": str(integrity).lower() == "ok" and not foreign_keys,
    }


__all__ = [
    "DEFAULT_KEEP",
    "LOG_NAME",
    "BackupError",
    "BackupResult",
    "create_backup",
    "list_backups",
    "restore_check",
]
