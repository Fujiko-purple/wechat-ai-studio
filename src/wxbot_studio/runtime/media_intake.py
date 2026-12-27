"""Opt-in plaintext imports with precise message binding and bounded retries."""

from pathlib import Path
import re
import time

from ..access import media_intake as source
from ..ontology import media_assets as assets
from ..storage import worklog

DDL = """CREATE TABLE IF NOT EXISTS studio_media_intake(
 owner TEXT NOT NULL, audience TEXT NOT NULL, uid TEXT NOT NULL, stamp TEXT NOT NULL,
 state TEXT NOT NULL, attempts INTEGER NOT NULL, retry_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
 detail TEXT NOT NULL, PRIMARY KEY(owner,audience,uid))"""


def source_info(cfg, world, account):
    assets.account(world, account)
    row = world.execute("SELECT account_id,subject_wxid FROM accounts WHERE scope_id=?", (account,)).fetchone()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", row[0]):
        raise assets.MediaError("账号标识无法定位明文来源。")
    roots = cfg.get("media.intake_roots", {}) or {}
    if not isinstance(roots, dict):
        raise assets.MediaError("明文来源配置格式无效。")
    selected = roots.get(row[0])
    root = Path(selected) if isinstance(selected, str) and selected else cfg.base_dir / "data" / "incoming-media" / row[0]
    if not root.is_absolute() or root.resolve() != root or root.is_symlink():
        raise assets.MediaError("请在服务端配置实际的明文来源绝对目录。")
    return root, row[0], row[1]


def source_signature(cfg, world, account):
    """Config-only pin; arriving files do not invalidate an ongoing rehearsal."""
    root, account_id, subject = source_info(cfg, world, account)
    return worklog.digest([str(root), account_id, subject])


def _world_path(world):
    return Path(world.execute("PRAGMA database_list").fetchone()[2])


def _saved(world, owner, audience):
    with worklog.open_work(_world_path(world)) as log:
        if not worklog.exists(log, "studio_media_intake"):
            return {}
        return {r["uid"]: dict(r) for r in log.execute(
            "SELECT * FROM studio_media_intake WHERE owner=? AND audience=?", (owner, audience))}


def _record(world, owner, audience, uid, stamp, state, attempts, now, detail):
    delay = min(300_000, 5000 * (2 ** min(attempts - 1, 6)))
    with worklog.open_work(_world_path(world), write=True) as log:
        log.execute(DDL)
        log.execute("INSERT OR REPLACE INTO studio_media_intake VALUES(?,?,?,?,?,?,?,?,?)",
                    (owner, audience, uid, stamp, state, attempts, now + delay, now, detail))


def _mapping(world, room, row):
    if row["msg_uid"]:
        found = world.execute("SELECT " + assets.MESSAGE_COLUMNS + " FROM messages WHERE group_scope_id=? AND msg_uid=?",
                              (room, row["msg_uid"])).fetchall()
    else:
        found = world.execute("SELECT " + assets.MESSAGE_COLUMNS + " FROM messages WHERE group_scope_id=? AND source_local_id=?",
                              (room, row["source_local_id"])).fetchall()
    if not found:
        return None
    if len(found) != 1:
        raise source.SourceError("原消息标识不唯一，请核对映射。")
    message = found[0]
    if (message["sender_wxid"] != row["sender_wxid"] or message["ts_ms"] != row["ts_ms"]
            or message["msg_type"] not in ("image", "wxgf")
            or row["source_local_id"] and row["source_local_id"] != message["source_local_id"]):
        raise source.SourceError("映射与原消息身份、时间或类型不一致。")
    return message


def status(cfg, world, account, room):
    owner, audience = worklog.identity(world, account, room)
    _, settings = assets.preferences(world, account)
    root, account_id, subject = source_info(cfg, world, account)
    group = world.execute("SELECT wx_group_id FROM groups WHERE scope_id=?", (room,)).fetchone()[0]
    problem = ""
    try:
        incoming = [r for r in source.read_manifest(root, account_id, subject) if r["group_id"] == group]
    except (source.SourceError, OSError) as exc:
        incoming, problem = [], str(exc) if isinstance(exc, source.SourceError) else "明文来源暂时不可读。"
    saved = _saved(world, owner, audience)
    rows = []
    for m in world.execute("SELECT msg_uid,source_local_id,sender_name,ts_ms FROM messages WHERE group_scope_id=? "
                           "AND msg_type IN ('image','wxgf') ORDER BY ts_ms DESC,rowid DESC LIMIT 50", (room,)):
        refs = world.execute("SELECT asset_id FROM media_message_refs WHERE account_scope_id=? AND group_scope_id=? AND msg_uid=?",
                             (account, room, m[0])).fetchall()
        record = saved.get(m[0], saved.get("source:" + m[1], {}))
        known = any(r["msg_uid"] == m[0] or r["source_local_id"] and r["source_local_id"] == m[1] for r in incoming)
        rows.append(dict(uid=m[0], sender=m[2], at=m[3], state="bound" if refs else record.get("state", "pending" if known else "unmapped"),
                         detail="已关联图片" if refs else record.get("detail", "等待读取明文文件" if known else "等待明确的文件映射"),
                         attempts=record.get("attempts", 0), retry_ms=record.get("retry_ms", 0),
                         image=f"/api/media/{account}/{refs[0][0]}/image" if refs else ""))
    return dict(enabled=settings["intake_enabled"], source=str(root), present=(root / "manifest.json").is_file(),
                mapped=len(incoming), problem=problem, rows=rows)


def sync(cfg, world, account, room, *, limit=50, force=False, now_ms=None, priority_uid=None, stopping=lambda: False):
    """Call after message archival, before run_turn, and again for late arrivals."""
    if (type(limit) is not int or not 1 <= limit <= 50 or type(force) is not bool
            or priority_uid is not None and (not isinstance(priority_uid, str) or len(priority_uid) > 512)):
        raise assets.MediaError("每批自动接入为1至50条。")
    owner, audience = worklog.identity(world, account, room)
    _, settings = assets.preferences(world, account)
    result = dict(enabled=settings["intake_enabled"], bound=0, waiting=0, failed=0, deferred=0, inspected=0)
    if not settings["intake_enabled"]:
        return result
    root, account_id, subject = source_info(cfg, world, account)
    group = world.execute("SELECT wx_group_id FROM groups WHERE scope_id=?", (room,)).fetchone()[0]
    try:
        incoming = source.read_manifest(root, account_id, subject)
    except (source.SourceError, OSError) as exc:
        return dict(result, error=str(exc) if isinstance(exc, source.SourceError) else "明文来源暂时不可读。")
    now = int(time.time() * 1000) if now_ms is None else now_ms
    saved = _saved(world, owner, audience)
    targets, mapped = {}, {}
    for row in incoming:
        if stopping():
            return dict(result, stopped=True)
        if row["group_id"] != group:
            continue
        try:
            message = _mapping(world, room, row)
            if message:
                targets[message["msg_uid"]] = targets.get(message["msg_uid"], 0) + 1
                mapped[id(row)] = message["msg_uid"]
        except source.SourceError:
            pass
    def order(row):
        uid = mapped.get(id(row)) or row["msg_uid"] or "source:" + row["source_local_id"]
        prior = saved.get(uid)
        return (bool(priority_uid and uid == priority_uid), prior is None,
                -prior["updated_ms"] if prior else 0, row["ts_ms"])

    # A large set of missing files must not starve entries beyond the first batch.
    incoming.sort(key=order, reverse=True)
    for row in incoming:
        if stopping():
            return dict(result, stopped=True)
        if row["group_id"] != group:
            continue
        try:
            message = _mapping(world, room, row)
        except source.SourceError:
            message = None
        uid = message["msg_uid"] if message else row["msg_uid"] or "source:" + row["source_local_id"]
        if message and world.execute("SELECT 1 FROM media_message_refs WHERE account_scope_id=? AND group_scope_id=? AND msg_uid=?",
                                     (account, room, uid)).fetchone():
            continue
        stamp = worklog.digest([str(root), row])
        previous = saved.get(uid, {})
        if not force and uid != priority_uid and previous.get("stamp") == stamp and previous.get("retry_ms", 0) > now:
            result["deferred"] += 1
            continue
        if result["inspected"] >= limit:
            break
        result["inspected"] += 1
        attempts = previous.get("attempts", 0) + 1 if previous.get("stamp") == stamp else 1
        try:
            message = _mapping(world, room, row)
            if message is None:
                raise FileNotFoundError("等待原消息进入 Studio 存档。")
            if targets.get(message["msg_uid"], 0) > 1:
                raise source.SourceError("多个映射指向同一条消息，请先消除歧义。")
            data = source.read_image(root, row)
            # Recheck configuration and authorization immediately before the write.
            if stopping() or not assets.preferences(world, account)[1]["intake_enabled"]:
                break
            assets.capture(world, account, tuple(message), data)
            state, detail = "bound", "已核对原消息与图片内容并关联"
            result["bound"] += 1
        except FileNotFoundError as exc:
            state, detail = "waiting", str(exc)
            result["waiting"] += 1
        except (source.SourceError, assets.MediaError) as exc:
            state, detail = "failed", str(exc)
            result["failed"] += 1
        except OSError:
            state, detail = "waiting", "文件暂时不可读，稍后重试。"
            result["waiting"] += 1
        _record(world, owner, audience, uid, stamp, state, attempts, now, detail)
    return result
