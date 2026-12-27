"""Pull one authorised group page without starting a receiver or a reply task."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from ..access.ingest import ingest_messages
from ..access.tail import Discontinuity, Mark
from ..curator.shadow import Refused
from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso
from . import identity_import, inbox, isolated


_TABLE = """
CREATE TABLE IF NOT EXISTS studio_archive_sync(
  kind TEXT NOT NULL, account INTEGER NOT NULL, room INTEGER NOT NULL,
  origin TEXT NOT NULL UNIQUE, version INTEGER NOT NULL, stream TEXT NOT NULL,
  cursor INTEGER NOT NULL, anchor TEXT NOT NULL, last_uid TEXT NOT NULL,
  head INTEGER NOT NULL, head_key TEXT NOT NULL, checked_row INTEGER NOT NULL,
  synced_at TEXT NOT NULL, revision INTEGER NOT NULL,
  PRIMARY KEY(kind,account,room)
) WITHOUT ROWID
"""


@dataclass(frozen=True)
class _Plan:
    account: int | None
    room: int | None
    target: int
    version: int
    progress: dict


def _origin(entry, kind):
    if kind not in ("archive", "alpha") or not isinstance(entry, dict):
        raise ValueError("请选择已授权的来源。")
    fields = ("subject", "binding", "group_key", "account_name", "group_name")
    if any(not isinstance(entry.get(k), str) or not entry[k].strip()
           or len(entry[k]) > 256 or "\0" in entry[k] for k in fields):
        raise ValueError("来源缺少有效的账号或群身份。")
    if not entry["group_key"].endswith("@chatroom") or entry["group_key"] == "@chatroom":
        raise ValueError("只能同步群聊。")
    return worklog.digest([kind, entry["subject"], entry["binding"], entry["group_key"]])


def _compatible(world, room, entry, kind, origin, checked):
    # Check already imported history once. Subsequent checks look only at appended
    # world rows. This local high-water mark is never used as a source cursor.
    high = world.execute("SELECT coalesce(max(rowid),0) FROM messages").fetchone()[0]
    if checked > high:
        raise ValueError("本地存档与同步进度不符，请先核对副本。")
    if high == checked:
        return high
    # First pass seeks to one group. After that seek directly past checked rows.
    access = "NOT INDEXED" if checked else "INDEXED BY idx_messages_group_time"
    if kind == "archive":
        same = """json_extract(raw_payload,'$.source')='wechat-ai-bot-v3'
                  AND json_extract(raw_payload,'$.v3_uid')=source_local_id
                  AND json_extract(raw_payload,'$.v3_group_id')=?"""
        match = entry["group_key"]
    else:
        same = """json_extract(raw_payload,'$.source')='alpha'
                  AND json_extract(raw_payload,'$.studio_archive_origin')=?"""
        match = origin
    if world.execute(
        f"""SELECT 1 FROM messages {access} WHERE group_scope_id=? AND rowid>?
            AND (CASE WHEN json_valid(raw_payload) THEN {same} END) IS NOT 1 LIMIT 1""",
        (room, checked, match),
    ).fetchone():
        raise ValueError("群内已有其他来源或无法核对的消息，请先核对消息对应关系。")
    return high


def _plan(world, log, entry, kind, origin):
    if not world.execute("SELECT 1 FROM scopes WHERE scope_type='global'").fetchone():
        raise ValueError("本地存档缺少全局知识范围，请先完成初始化。")
    accounts = world.execute(
        "SELECT * FROM accounts WHERE subject_wxid=? OR account_id=?",
        (entry["subject"], entry["binding"]),
    ).fetchall()
    if len(accounts) > 1 or accounts and accounts[0]["subject_wxid"] != entry["subject"]:
        raise ValueError("来源账号与本地身份冲突。")
    if accounts and not accounts[0]["enabled"]:
        raise ValueError("本地账号已停用。")
    account = accounts[0]["scope_id"] if accounts else None
    group = world.execute(
        "SELECT scope_id,enabled FROM groups WHERE wx_group_id=?", (entry["group_key"],)
    ).fetchone()
    room = group["scope_id"] if group else None
    version = 1
    if group:
        link = world.execute(
            "SELECT state,version FROM account_groups WHERE account_scope_id=? AND group_scope_id=?",
            (account, room),
        ).fetchone()
        if not group["enabled"] or not link or link["state"] != "active":
            raise ValueError("现有群未授权给这个账号，或绑定已停用。")
        version = link["version"]
        target = room
    else:
        # Adapters include the future scope ID in their stream identity. Predict
        # the allocation, then recheck under the write lock after all external I/O.
        for key in ([entry["binding"]] if not account else []) + [entry["group_key"]]:
            if world.execute("SELECT 1 FROM scopes WHERE scope_key=?", (key,)).fetchone():
                raise ValueError("账号或群标识与已有范围冲突。")
        seq = world.execute("SELECT seq FROM sqlite_sequence WHERE name='scopes'").fetchone()
        target = (seq[0] if seq else 0) + (1 if account else 2)

    progress = {}
    if worklog.exists(log, "studio_archive_sync"):
        saved = log.execute(
            """SELECT * FROM studio_archive_sync WHERE origin=?
               OR (kind=? AND account=? AND room=?)""", (origin, kind, account, room)
        ).fetchall()
        if saved:
            progress = dict(saved[0])
            if len(saved) != 1 or (progress["origin"], progress["account"], progress["room"],
                                   progress["version"]) != (origin, account, room, version):
                raise ValueError("账号、群或授权版本已改变，请先核对。")
            if progress["cursor"] and not world.execute(
                "SELECT 1 FROM messages WHERE msg_uid=? AND group_scope_id=?",
                (progress["last_uid"], room),
            ).fetchone():
                raise ValueError("存档缺少上次同步的消息，请先核对副本。")
    return _Plan(account, room, target, version, progress)


def _read(world_path, entry, kind, origin):
    with closing(db.connect(world_path, readonly=True)) as world, worklog.open_work(world_path) as log:
        world.execute("BEGIN")
        plan = _plan(world, log, entry, kind, origin)
        checked = (_compatible(world, plan.room, entry, kind, origin, plan.progress.get("checked_row", 0))
                   if plan.room else 0)
        return plan, checked


def describe(world_path, entry, *, kind):
    """Local state at the last successful check. Discovery never writes or polls."""
    try:
        plan, _ = _read(world_path, entry, kind, _origin(entry, kind))
    except ValueError as exc:
        return dict(account=None, room=None, state="blocked", cursor=0, reason=str(exc), synced_at="")
    saved = plan.progress
    state = "ready" if plan.room else "new"
    if saved:
        state = "partial" if saved["cursor"] < saved["head"] else "synced"
    return dict(account=plan.account, room=plan.room, state=state, cursor=saved.get("cursor", 0),
                reason="", synced_at=saved.get("synced_at", ""))


def _bind(world, entry, plan):
    account, room = plan.account, plan.room
    stamp = utc_now_iso()
    if account is None:
        account = identity_import._scope(world, "account", entry["binding"], stamp)
        world.execute(
            """INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
               VALUES(?,?,?,?,1,?,?)""",
            (account, entry["binding"], entry["subject"], entry["account_name"], stamp, stamp),
        )
    if room is None:
        room = identity_import._scope(world, "group", entry["group_key"], stamp)
        world.execute(
            """INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
               VALUES(?,?,?,1,'{}',?,?)""", (room, entry["group_key"], entry["group_name"], stamp, stamp),
        )
        world.execute(
            """INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
               VALUES(?,?,'active',1,?)""", (account, room, stamp),
        )
    try:
        target = inbox.Binding.select(world, account, room)
    except inbox.Stale as exc:
        raise Discontinuity("当前账号和群的授权无法确认。") from exc
    if (target.room, target.owner_key, target.group_key) != (plan.target, entry["subject"], entry["group_key"]):
        raise ValueError("账号或群范围已改变，请重试。")
    return account, room


def _fetch(adapter, entry, plan, limit):
    saved = plan.progress
    source = adapter.tail(dict(entry), plan.target)
    stream = source.stream_id
    if not stream or saved and stream != saved["stream"]:
        raise Discontinuity("消息来源已改变，请先核对存档。")
    after = Mark(saved.get("cursor", 0), saved.get("anchor", ""))
    previous = Mark(saved.get("head", 0), saved.get("head_key", ""))
    page = source.page(after, previous, limit=limit)
    if (page.stream_id != stream or source.stream_id != stream or page.after != after
            or len(page.rows) > limit or page.head.seq < max(after.seq, previous.seq)
            or (not page.rows and page.head != after)):
        raise Discontinuity("来源进度倒退或返回范围不完整。")
    cursor = after
    for frame in page.rows:
        point = frame.mark
        if (not cursor.seq < point.seq <= page.head.seq
                or point.seq == page.head.seq and point != page.head
                or cursor.seq < previous.seq <= point.seq and point != previous
                or frame.message.get("group_scope_id") != plan.target):
            raise Discontinuity("群范围、消息顺序或上次同步位置无法核对。")
        cursor = point
    return page, cursor


def _apply(world, page, room, entry, kind, origin):
    by_local, by_uid, items = {}, {}, []
    for frame in page.rows:
        row = dict(frame.message)
        uid, local = row["msg_uid"], row["source_local_id"]
        fingerprint = tuple(row[k] for k in ("sender_wxid", "content", "ts_ms", "msg_type", "quote_uid"))
        if (not local or by_local.setdefault(local, uid) != uid
                or by_uid.setdefault(uid, fingerprint) != fingerprint):
            raise Discontinuity("同批消息标识冲突，未覆盖原存档。")
        raw = json.loads(row["raw_payload"])
        if not isinstance(raw, dict):
            raise Discontinuity("消息缺少有效的来源。")
        if kind == "alpha":
            if raw.get("source") != "alpha" or raw.get("stream") != page.stream_id:
                raise Discontinuity("消息来源不一致。")
            row["raw_payload"] = worklog.encode(dict(raw, studio_archive_origin=origin))
        elif (raw.get("source") != "wechat-ai-bot-v3" or raw.get("v3_uid") != local
              or raw.get("v3_group_id") != entry["group_key"]):
            raise Discontinuity("原存档消息标识无法核对。")
        # Both queries use world indexes (msg_uid and idx_messages_group_local).
        inbox._verify_local_id(world, room, row)
        items.append(row)
    report = ingest_messages(world, items)
    if report.failed or report.conflict or report.inserted + report.duplicate != len(items):
        raise Discontinuity("消息冲突或写入失败，本页已回滚。")
    return report


def _save(log, kind, origin, account, room, plan, page, cursor, checked):
    last = page.rows[-1].message["msg_uid"] if page.rows else plan.progress.get("last_uid", "")
    rev = plan.progress.get("revision", 0)
    result = log.execute(
        """INSERT INTO studio_archive_sync VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(kind,account,room) DO UPDATE SET
           cursor=excluded.cursor, anchor=excluded.anchor, last_uid=excluded.last_uid,
           head=excluded.head, head_key=excluded.head_key, checked_row=excluded.checked_row,
           synced_at=excluded.synced_at, revision=excluded.revision
           WHERE revision=? AND origin=excluded.origin AND stream=excluded.stream""",
        (kind, account, room, origin, plan.version, page.stream_id, cursor.seq, cursor.key,
         last, page.head.seq, page.head.key, checked, utc_now_iso(), rev + 1, rev),
    )
    if result.rowcount != 1:
        raise worklog.Conflict("同步进度已变化，请重新读取。")


def _sync_index(world, index_path):
    try:
        if not index_path.is_file():
            return False
        with closing(db.connect(index_path)) as index, inbox.atomic(world):
            isolated.sync_messages(world, index)
            return not world.execute("SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1").fetchone()
    except (Refused, OSError, sqlite3.Error, KeyError, ValueError, RuntimeError):
        return False


def sync_page(world_path, index_path, entry, adapter, *, kind, limit=500):
    """Fetch with no DB locks, then commit world, checkpoint and derived index in order."""
    if type(limit) is not int or not 1 <= limit <= 2000:
        raise ValueError("请每次同步 1 到 2,000 条。")
    origin = _origin(entry, kind)
    entry = dict(entry)
    world_path, index_path = Path(world_path).resolve(strict=True), Path(index_path).resolve()
    if (world_path == index_path or index_path == worklog.location(world_path)
            or any("wechat-ai-bot-v3" in (p.casefold() for p in path.parts)
                   or path.exists() and path.stat().st_nlink != 1 for path in (world_path, index_path))):
        raise ValueError("需要独立的 Studio 资料副本。")
    plan, verified = _read(world_path, entry, kind, origin)
    page, cursor = _fetch(adapter, entry, plan, limit)
    with closing(db.connect(world_path)) as world:
        with worklog.open_work(world_path, write=True) as log:
            log.execute(_TABLE)
            with inbox.atomic(world):
                if _plan(world, log, entry, kind, origin) != plan:
                    raise worklog.Conflict("账号、权限或同步进度已变化，请重试。")
                account, room = _bind(world, entry, plan)
                if plan.room:
                    _compatible(world, room, entry, kind, origin, verified)
                    # A previous first page may have committed before its
                    # checkpoint. Its stream still has to match on replay.
                    if kind == "alpha" and not plan.progress and world.execute(
                        """SELECT 1 FROM messages WHERE group_scope_id=?
                           AND json_extract(raw_payload,'$.stream') IS NOT ? LIMIT 1""",
                        (room, page.stream_id),
                    ).fetchone():
                        raise Discontinuity("原有记录来自其他消息流，请先核对。")
                report = _apply(world, page, room, entry, kind, origin)
                checked = world.execute("SELECT coalesce(max(rowid),0) FROM messages").fetchone()[0]
            # A crash here replays the page through the same UID checks.
            _save(log, kind, origin, account, room, plan, page, cursor, checked)
        ready = _sync_index(world, index_path)
    return dict(account=account, room=room, cursor=cursor.seq, head=page.head.seq,
                added=report.inserted, duplicates=report.duplicate, more=cursor != page.head,
                index_pending=not ready)
