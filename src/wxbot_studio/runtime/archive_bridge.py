"""Optional bridge for an explicitly registered, plaintext legacy archive.

Only ordinary file reads on the source. Even SQLite's WAL reader can create or
update shared-memory files, so only ever give SQLite a private scratch path.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import shutil
import sqlite3
import tempfile

from ..access.tail import Discontinuity, V3Tail
from ..storage.worklog import digest
from .identity_import import _registry


def _regular(path):
    if not path.is_file() or path.resolve(strict=True) != path or path.is_symlink():
        raise Discontinuity("来源需要独立的普通文件。")
    stat = path.stat()
    # Input may have other names. It is never itself a SQLite target.
    if not stat.st_ino:
        raise Discontinuity("无法核实来源文件的身份。")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _signature(main):
    wal, journal = Path(str(main) + "-wal"), Path(str(main) + "-journal")
    if journal.exists() or journal.is_symlink() or wal.is_symlink():
        raise Discontinuity("存档正在变动，请稍后重试。")
    info = _regular(main)
    with main.open("rb") as src:
        header = src.read(100)
    if not header.startswith(b"SQLite format 3\x00"):
        raise Discontinuity("需要已授权的明文消息存档。")
    # File times may not change while another Windows process holds a handle.
    # Include the header and the WAL contents, not only size and timestamps.
    record = None
    if wal.exists():
        stamp = _regular(wal)
        with wal.open("rb") as src:
            record = stamp, hashlib.file_digest(src, "sha256").digest()
    return info, header, record


class _ReplicaTail(V3Tail):
    """The identity belongs to the physical source, not to the temporary copy."""

    def __init__(self, owner, entry, room):
        self.owner, self.entry = owner, entry
        super().__init__(owner.replica, room, entry["group_key"])

    def _identity(self):
        if self.owner.identity() != self.owner.signature[0][:2]:
            raise Discontinuity("存档来源已被替换。")
        return digest(["archive-copy-v1", self.owner.identity(), self.room,
                       self.group_key, self.entry["subject"], self.entry["binding"]])

    @contextmanager
    def _snapshot(self):
        with super()._snapshot() as conn:
            yield conn
            if self.entry not in self.owner.discover():
                raise Discontinuity("群的授权已变更，请重新发现。")


class RegisteredArchive:
    def __init__(self, root, scratch):
        self.root = Path(root).resolve(strict=True)
        self.scratch = Path(scratch).resolve(strict=True)
        if self.scratch.is_relative_to(self.root):
            raise Discontinuity("存档与工作目录必须隔离。")
        self.main = self.root / "data" / "bot.db"
        self.temp = self.signature = self.replica = None
        self.continuation = None

    def identity(self):
        return _regular(self.main)[:2]

    def discover(self):
        self.identity()
        _regular(self.root / "data" / "accounts.json")
        return [
            dict(subject=account["subject"], account_name=account["name"],
                 group_key=gid, group_name=name, binding=account["id"])
            for account in _registry(self.root)
            if account["enabled"] and account["legacy_state"] != "disabled"
            for gid, name in account["groups"]
        ]

    def _refresh(self):
        before = _signature(self.main)
        if before == self.signature:
            return
        self.close()
        temp = tempfile.TemporaryDirectory(prefix="archive-read-", dir=self.scratch)
        try:
            target = Path(temp.name) / "archive.db"
            shutil.copyfile(self.main, target)
            if before[2]:
                shutil.copyfile(str(self.main) + "-wal", str(target) + "-wal")
            if _signature(self.main) != before:
                raise Discontinuity("复制期间存档更新，请重试。")
            copy = _signature(target)
            if (copy[0][2] != before[0][2] or copy[1] != before[1]
                    or (before[2] and copy[2][1] != before[2][1])):
                raise Discontinuity("存档副本不完整。")
            with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as check:
                check.execute("PRAGMA trusted_schema=OFF")
                if (check.execute("SELECT type FROM sqlite_schema WHERE name='messages'").fetchone()
                        != ("table",) or check.execute("PRAGMA quick_check(messages)").fetchone() != ("ok",)):
                    raise Discontinuity("无法核实存档消息表。")
        except BaseException:
            temp.cleanup()
            raise
        self.temp, self.signature, self.replica = temp, before, target

    def tail(self, entry, room):
        if entry not in self.discover():
            raise Discontinuity("请重新核对本群授权。")
        if self.continuation != entry:
            self._refresh()
        return _ReplicaTail(self, entry, room)

    def close(self):
        self.continuation = None
        if self.temp is not None:
            self.temp.cleanup()
            self.temp = self.signature = self.replica = None
