"""An operator may append missing raw messages. The source always stays read-only."""

from __future__ import annotations
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import shutil
import sqlite3

from . import inbox, isolated
from ..access.ingest import ingest_messages
from ..access.wechat_io import V3MessageSource, V3_COLUMNS, map_v3_row
from ..access.tail import V3Tail, Discontinuity
from ..core import events
from ..curator.shadow import Refused
from ..storage import db, snapshot, worklog, schema_index
from ..search.text_snapshot import verify_snapshot


@dataclass(frozen=True)
class Batch:
    target: inbox.Binding
    limit: int
    high: int
    signature: str
    changes: tuple = field(repr=False)
    checked: int
    late: int
    backup_bytes: int

    def summary(self):
        stamps = [m["ts_ms"] for m in self.changes]
        return dict(
            checked=self.checked,
            count=len(stamps),
            limit=self.limit,
            earliest=min(stamps, default=None),
            latest=max(stamps, default=None),
            late=self.late,
            backup=self.backup_bytes if stamps else 0,
        )


def _locations(cfg):
    world = cfg.path("paths.world_db")
    ix = cfg.path("paths.index_db")
    src = cfg.path("v3.db_path")
    if not all(p and p.is_file() for p in (world, ix, src)):
        raise Refused("请先配置独立的 Studio 数据目录、全文副本和只读来源。")
    if (
        world.name != snapshot.WORLD
        or world.samefile(ix)
        or world.samefile(src)
        or ix.samefile(src)
        or any(
            p.is_symlink() or p.stat().st_nlink != 1 or p.resolve() != p
            for p in (world, ix)
        )
        or not ix.is_relative_to(world.parent)
        or ix.parent == world.parent
        or any(
            "wechat-ai-bot-v3" in [part.lower() for part in p.parts]
            for p in (world, ix)
        )
    ):
        raise Refused("需要 Studio 自己的世界库和单独核对过的全文副本。")
    return world, ix, src


def _can_write(world, index):
    if (
        worklog.exists(world, "runtime_channels")
        and world.execute("SELECT 1 FROM runtime_channels LIMIT 1").fetchone()
    ):
        raise Refused("这个库已有连续接收进度，请在接收端核对。")
    if world.execute(
        "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
    ).fetchone():
        raise Refused("请先处理未解决的同步异常。")
    high = world.execute("SELECT coalesce(max(seq),0) FROM outbox_events").fetchone()[0]
    meta = schema_index.meta(index)
    if (
        meta.get("build_mode") != "studio_text_copy"
        or meta.get("embedding_mode") != "disabled"
        or str(high) != meta.get("synced_seq")
    ):
        raise Refused("请先将当前 Studio 全文副本与存档对齐。")
    return high


def _fingerprint(target, source, head, high, rows):
    return worklog.digest(
        [
            "room-import-v1",
            target.signature,
            source.stream_id,
            head,
            high,
            [[r["msg_uid"], r["sender_name"], r["raw_payload"]] for r in rows],
        ]
    )


def check(cfg, account, room, *, limit=None):
    """Scan the entire selected source range so late inserts cannot hide behind a timestamp."""
    if limit is not None and (type(limit) is not int or not 0 <= limit < 2**63):
        raise Refused("请重新核对消息范围。")
    root, ix, origin = _locations(cfg)
    files = snapshot._files(root.parent)
    size = sum((root.parent / p).stat().st_size for p in files)
    changes = []
    late = checked = 0
    with (
        closing(db.connect(root, readonly=True)) as world,
        closing(db.connect(ix, readonly=True)) as index,
    ):
        world.execute("BEGIN")
        index.execute("BEGIN")
        target = inbox.Binding.select(world, account, room)
        high = _can_write(world, index)
        existing = {}
        other_ids = set()
        last = 0
        for row in world.execute(
            """SELECT msg_uid,source_local_id,ts_ms,raw_payload FROM messages
               WHERE group_scope_id=? AND source_local_id<>''""",
            (room,),
        ):
            last = max(last, row["ts_ms"])
            if '"v3_uid"' in row["raw_payload"]:
                if row["source_local_id"] in existing:
                    raise Refused("存档中存在重复的来源标识，请先核对。")
                existing[row["source_local_id"]] = row["msg_uid"]
            else:
                other_ids.add(row["source_local_id"])
        source = V3Tail(origin, room, target.group_key)
        with V3MessageSource(origin) as feed:
            if feed.readonly_report.get("query_only") != 1:
                raise Refused("需要只读消息来源。")
            feed.conn.execute("BEGIN")
            current = feed.conn.execute(
                "SELECT coalesce(max(rowid),0) FROM messages WHERE group_id=?",
                (target.group_key,),
            ).fetchone()[0]
            boundary = current if limit is None else limit
            if current < boundary:
                raise Refused("只读来源已改变，请重新核对。")
            endpoint = None
            data = feed.conn.execute(
                "SELECT rowid AS pos,"
                + ",".join(V3_COLUMNS)
                + " FROM messages NOT INDEXED WHERE group_id=? AND rowid<=? ORDER BY rowid",
                (target.group_key, boundary),
            )
            for raw in data:
                checked += 1
                normalized = map_v3_row(raw, group_scope_id=room)
                if raw["pos"] == boundary:
                    endpoint = normalized["msg_uid"]
                uid = normalized["source_local_id"]
                prev = existing.pop(uid, None)
                if prev:
                    if prev != normalized["msg_uid"]:
                        raise Refused("有旧记录的内容或身份改变，未覆盖原存档。")
                    continue
                if (
                    raw["is_own"] not in (0, 1)
                    or bool(raw["is_own"])
                    != (normalized["sender_wxid"] == target.owner_key)
                    or any(
                        s.startswith("uid_group_mismatch:")
                        for s in normalized["identity_notes"]
                    )
                ):
                    raise Refused("有新增消息的发言方向或群身份无法核对。")
                if uid in other_ids:
                    raise Refused("已有其他消息使用这一来源标识，未合并。")
                other_ids.add(uid)
                if normalized["ts_ms"] <= last:
                    late += 1
                changes.append(normalized)
            if existing or boundary and not endpoint:
                raise Refused("消息源缺少已存档记录或确认位置，未补入。")
            if feed.conn.total_changes or source._identity() != source.stream_id:
                raise Discontinuity("读取期间消息来源已变更。")
    return Batch(
        target,
        boundary,
        high,
        _fingerprint(target, source, [boundary, endpoint], high, changes),
        tuple(changes),
        checked,
        late,
        size,
    )


def _archive(world, index, batch):
    with inbox.atomic(world):
        batch.target.check(world)
        if _can_write(world, index) != batch.high:
            raise Refused("存档进度已变化，请重新核对。")
        # A v2 archive lacks the new local-id index. Check once, not once per message.
        ids = {m["source_local_id"] for m in batch.changes}
        if (
            len(ids) != len(batch.changes)
            or any(m["group_scope_id"] != batch.target.room for m in batch.changes)
            or any(
                r[0] in ids
                for r in world.execute(
                    "SELECT source_local_id FROM messages WHERE group_scope_id=? AND source_local_id<>''",
                    (batch.target.room,),
                )
            )
        ):
            raise Refused("本次资料有冲突或群范围发生变化。")
        result = ingest_messages(world, batch.changes)
        if result.inserted != len(batch.changes) or result.failed or result.conflict:
            raise Refused("有重复或无法补入的消息，已整批回滚。")
    return result.inserted


def apply(cfg, batch):
    """Called after a fresh scan and a matched confirmation. No reply queue or governance receipt."""
    if not batch.changes:
        raise Refused("没有需要补入的新消息。")
    root, ix, _ = _locations(cfg)
    if shutil.disk_usage(root.parent).free < batch.backup_bytes * 2 + 256 * 1024**2:
        raise Refused("磁盘余量不足以保留一份安全备份，请先核对空间。")
    verify_snapshot(root, ix)
    with closing(db.connect(root)) as world, closing(db.connect(ix)) as index:
        batch.target.check(world)
        if _can_write(world, index) != batch.high:
            raise Refused("当前资料已改变，请重新预览。")
        saved = snapshot.create(root.parent)
        events.emit(
            "群消息", "补入前成套备份已验证", metrics={"条数": len(batch.changes)}
        )
        inserted = _archive(world, index, batch)
        outcome = dict(
            inserted=inserted, backup=Path(saved["backup"]).name, ready=False
        )
        events.emit(
            "群消息",
            "原话已补入 Studio，正在对齐全文副本",
            metrics={"新增": inserted, "重放回复": 0},
        )
        # A committed authority is never described as a rollback when a derived write fails.
        try:
            with inbox.atomic(world):
                batch.target.check(world)
                isolated.sync_messages(world, index)
            verify_snapshot(root, ix)
            outcome["ready"] = True
            events.emit(
                "群消息", "新增消息的范围和全文已核对", metrics={"新增": inserted}
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            sqlite3.Error,
            RuntimeError,
            OSError,
            Refused,
        ):
            events.emit(
                "群消息", "原话已补入，全文核对未完成，请按存档重建副本", level="ERROR"
            )
    return outcome
