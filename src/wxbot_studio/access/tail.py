"""Read a scoped append-only stream with a checked cursor, without sorting by chat time."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from ..storage.worklog import digest
from .wechat_io import V3MessageSource, V3_COLUMNS, map_v3_row


class Discontinuity(ValueError):
    """A source could no longer prove the caller's last position. Never skip to the end."""


@dataclass(frozen=True)
class Mark:
    seq: int = 0
    key: str = ""

    def __post_init__(self):
        if (
            type(self.seq) is not int
            or not 0 <= self.seq < 2**63
            or not isinstance(self.key, str)
            or (len(self.key) != (64 if self.seq else 0))
        ):
            raise Discontinuity("消息进度无效。")


@dataclass(frozen=True)
class Frame:
    mark: Mark
    message: dict


@dataclass(frozen=True)
class Page:
    stream_id: str
    after: Mark
    head: Mark
    rows: tuple[Frame, ...]


def _mark(row):
    if row is None:
        return Mark()
    # request_id can be attached after reply generation. Only immutable input belongs in this key.
    return Mark(
        row["source_seq"], digest([row[k] for k in V3_COLUMNS if k != "request_id"])
    )


class V3Tail:
    """Input adapter only. rowid is scoped to one physical source, never a message identifier."""

    _select = (
        "SELECT rowid AS source_seq,"
        + ",".join(V3_COLUMNS)
        + " FROM messages NOT INDEXED "
    )

    def __init__(self, path, room, group_key):
        if (
            type(room) is not int
            or room < 1
            or not isinstance(group_key, str)
            or not group_key.strip()
        ):
            raise ValueError("未指定接收群。")
        self.path = Path(path).resolve(strict=True)
        self.room, self.group_key = room, group_key
        self.stream_id = self._identity()

    def _identity(self):
        stat = self.path.stat()
        if not stat.st_ino:
            raise Discontinuity("当前文件系统无法辨别消息来源。")
        return digest(
            ["v3-rowid-1", stat.st_dev, stat.st_ino, self.room, self.group_key]
        )

    @contextmanager
    def _snapshot(self):
        try:
            with V3MessageSource(self.path) as source:
                if (
                    self.stream_id != self._identity()
                    or source.readonly_report.get("uri_mode") != "ro"
                    or source.readonly_report.get("query_only") != 1
                ):
                    raise Discontinuity("只读消息来源已改变。")
                source.conn.execute("BEGIN")
                yield source.conn
                if source.conn.total_changes or self.stream_id != self._identity():
                    raise Discontinuity("读取期间消息来源发生变化。")
        except (OSError, sqlite3.Error) as exc:
            raise Discontinuity("消息源暂不可读取，请检查来源和占用。") from exc

    def _last(self, conn):
        row = conn.execute(
            self._select + "WHERE group_id=? ORDER BY rowid DESC LIMIT 1",
            (self.group_key,),
        ).fetchone()
        return _mark(row)

    def _verify(self, conn, point):
        if point.seq:
            current = conn.execute(
                self._select + "WHERE rowid=? AND group_id=?",
                (point.seq, self.group_key),
            ).fetchone()
            if _mark(current) != point:
                raise Discontinuity("消息进度所指的原记录已更改或缺失，请停下核对。")

    def head(self):
        with self._snapshot() as conn:
            return self._last(conn)

    def page(self, after: Mark, baseline: Mark, *, limit=500):
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("接收批量应在 1 至 2,000 条之间。")
        with self._snapshot() as conn:
            self._verify(conn, after)
            if after.seq < baseline.seq:
                self._verify(conn, baseline)
            head = self._last(conn)
            if head.seq < max(after.seq, baseline.seq):
                raise Discontinuity("消息源进度倒退，不能自动继续。")
            rows = []
            if head != after:
                records = conn.execute(
                    self._select
                    + "WHERE rowid>? AND group_id=? ORDER BY rowid LIMIT ?",
                    (after.seq, self.group_key, limit),
                )
                for row in records:
                    if type(row["is_own"]) is not int or row["is_own"] not in (0, 1):
                        raise Discontinuity("消息缺少可靠的发言方向。")
                    try:
                        item = map_v3_row(row, group_scope_id=self.room)
                    except (ValueError, TypeError, KeyError, OverflowError) as exc:
                        raise Discontinuity("消息字段不完整，未跳过此批。") from exc
                    if any(
                        n.startswith("uid_group_mismatch:")
                        for n in item["identity_notes"]
                    ):
                        raise Discontinuity("消息标识与群不匹配。")
                    rows.append(Frame(_mark(row), dict(item, is_own=row["is_own"])))
            return Page(self.stream_id, after, head, tuple(rows))
