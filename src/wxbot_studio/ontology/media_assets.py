"""Account-owned image assets and explicit message bindings."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import hashlib
import json
import secrets
import warnings

from ..storage import worklog
from ..storage.schema_world import utc_now_iso

MAX_BYTES = 8 * 1024 * 1024
MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
STICKERS = dict(enabled=False, probability=100, cooldown_seconds=60, repeat_window=3, source_mode="self_only")
DEFAULTS = dict(images_enabled=False, window_seconds=180, max_count=3, intake_enabled=False, stickers=STICKERS)


class MediaError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@contextmanager
def transaction(world):
    if world.in_transaction:
        raise MediaError("素材修改需要独立事务。", 409)
    world.execute("BEGIN IMMEDIATE")
    try:
        yield
        world.commit()
    except BaseException:
        world.rollback()
        raise


def account(world, owner):
    if type(owner) is not int or owner <= 0:
        raise MediaError("请选择当前账号。")
    worklog.identity(world, owner)
    if not world.execute("SELECT 1 FROM sqlite_master WHERE name='media_assets'").fetchone():
        raise MediaError("素材库需要升级 Studio 数据结构后使用。", 409)


def inspect(data):
    from PIL import Image, UnidentifiedImageError
    if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_BYTES:
        raise MediaError("单张图片大小应在 1 字节到 8 MiB 之间。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                kind, width, height = image.format, image.width, image.height
                if kind not in MIMES or width * height > 16_000_000:
                    raise MediaError("请选择 PNG、JPEG、GIF 或 WebP，单帧不超过 1600 万像素。")
                frames = getattr(image, "n_frames", 1)
                if frames > 300 or width * height * frames > 80_000_000:
                    raise MediaError("动画超过可处理的帧数或解压大小。")
                # Decode every bounded frame so truncated animations cannot enter the library.
                for frame in range(frames):
                    image.seek(frame)
                    image.load()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning, EOFError, SyntaxError):
        raise MediaError("图片内容损坏或尺寸超出可处理范围。") from None
    return dict(mime=MIMES[kind], width=width, height=height, frames=frames,
                digest=hashlib.sha256(data).hexdigest(), size=len(data))


def metadata(value):
    if not isinstance(value, dict) or set(value) != {"name", "tags", "description", "enabled", "kind", "block"}:
        raise MediaError("素材信息不完整。")
    if value["kind"] not in ("image", "sticker") or value["block"] not in ("self", "group"):
        raise MediaError("请选择图片或表情及所属素材集。")
    name, text, tags = value["name"], value["description"], value["tags"]
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
        raise MediaError("素材名称需要 1 至 120 字。")
    if not isinstance(text, str) or len(text) > 1000 or type(value["enabled"]) is not bool:
        raise MediaError("说明最多 1000 字，请明确选择启用状态。")
    if (not isinstance(tags, list) or len(tags) > 12 or
            any(not isinstance(t, str) or not 1 <= len(t.strip()) <= 24 for t in tags)):
        raise MediaError("标签最多 12 个，每个 1 至 24 字。")
    return dict(value, name=name.strip(), tags=list(dict.fromkeys(t.strip() for t in tags)), description=text.strip())


def add(world, owner, data, value, *, origin="upload", legacy_count=0):
    value, shape = metadata(value), inspect(data)
    if origin not in ("upload", "v3") or type(legacy_count) is not int or legacy_count < 0:
        raise MediaError("素材来源或历史计数无效。")
    with transaction(world):
        account(world, owner)
        old = world.execute("SELECT id FROM media_assets WHERE account_scope_id=? AND digest=? AND kind=? AND block=?",
            (owner, shape["digest"], value["kind"], value["block"])).fetchone()
        if old:
            return dict(id=old[0], duplicate=True)
        uid, now = "asset_" + secrets.token_hex(12), utc_now_iso()
        world.execute("""INSERT INTO media_assets(id,account_scope_id,digest,kind,block,name,tags_json,
            description,enabled,mime,width,height,frames,data,origin,legacy_count,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (uid, owner, shape["digest"], value["kind"], value["block"],
            value["name"], worklog.encode(value["tags"]), value["description"], int(value["enabled"]),
            shape["mime"], shape["width"], shape["height"], shape["frames"], data, origin, legacy_count, now, now))
    return dict(id=uid, duplicate=False)


def asset(world, owner, uid, *, enabled=False):
    account(world, owner)
    if not isinstance(uid, str) or len(uid) > 80:
        raise MediaError("请重新选择素材。")
    row = world.execute("SELECT * FROM media_assets WHERE account_scope_id=? AND id=?", (owner, uid)).fetchone()
    if row is None or enabled and not row["enabled"]:
        raise MediaError("素材不存在或已停用。", 404)
    return row


def card(row):
    return dict(id=row["id"], name=row["name"], tags=json.loads(row["tags_json"]), description=row["description"],
        enabled=bool(row["enabled"]), kind=row["kind"], block=row["block"], version=row["version"],
        mime=row["mime"], width=row["width"], height=row["height"], frames=row["frames"], origin=row["origin"],
        size=row["size"] if "size" in row.keys() else len(row["data"]), legacy_count=row["legacy_count"],
        image=f"/api/media/{row['account_scope_id']}/{row['id']}/image")


def listing(world, owner, *, query="", kind="", block="", state="", page=1, sort="name"):
    account(world, owner)
    if (not isinstance(query, str) or len(query) > 100 or kind not in ("", "image", "sticker")
            or block not in ("", "self", "group") or state not in ("", "enabled", "disabled")
            or type(page) is not int or page < 1 or sort not in ("name", "usage", "recent")):
        raise MediaError("筛选条件无效。")
    where, params = ["account_scope_id=?"], [owner]
    for key, value in (("kind", kind), ("block", block)):
        if value:
            where.append(key + "=?")
            params.append(value)
    if state:
        where.append("enabled=?")
        params.append(int(state == "enabled"))
    if query:
        where.append("(instr(lower(name),lower(?))>0 OR instr(lower(tags_json),lower(?))>0 OR instr(lower(description),lower(?))>0)")
        params.extend([query] * 3)
    predicate = " AND ".join(where)
    total, enabled = world.execute(
        "SELECT count(*), coalesce(sum(enabled),0) FROM media_assets WHERE " + predicate, params
    ).fetchone()
    pages = max(1, (total + 23) // 24)
    page = min(page, pages)
    order = {"name": "name,id", "usage": "legacy_count DESC,name,id", "recent": "created_at DESC,id"}[sort]
    columns = "id,account_scope_id,name,tags_json,description,enabled,kind,block,version,mime,width,height,frames,origin,legacy_count,length(data) AS size"
    rows = world.execute("SELECT " + columns + " FROM media_assets WHERE " + predicate + " ORDER BY " + order + " LIMIT 24 OFFSET ?",
        [*params, (page - 1) * 24]).fetchall()
    counts = dict(world.execute("SELECT asset_id,count(*) FROM media_simulations WHERE account_scope_id=? GROUP BY asset_id", (owner,)))
    return dict(rows=[dict(card(r), simulated=counts.get(r["id"], 0)) for r in rows],
                total=total, enabled=enabled, pages=pages, page=page)


def update(world, owner, uid, version, value):
    value = metadata(value)
    with transaction(world):
        old = asset(world, owner, uid)
        if type(version) is not int or version != old["version"]:
            raise MediaError("素材已被修改，请刷新后重新编辑。", 409)
        if (value["kind"], value["block"]) != (old["kind"], old["block"]):
            raise MediaError("素材种类及素材集按导入时的选择保留。")
        world.execute("""UPDATE media_assets SET name=?,tags_json=?,description=?,enabled=?,version=version+1,
            updated_at=? WHERE id=? AND account_scope_id=?""", (value["name"], worklog.encode(value["tags"]),
            value["description"], int(value["enabled"]), utc_now_iso(), uid, owner))
    return card(asset(world, owner, uid))


def bulk(world, owner, selected, enabled):
    if type(enabled) is not bool or not isinstance(selected, list) or not 1 <= len(selected) <= 100:
        raise MediaError("请选择 1 至 100 项素材及目标状态。")
    with transaction(world):
        for item in selected:
            if not isinstance(item, dict) or set(item) != {"id", "version"}:
                raise MediaError("所选素材无效。")
            row = asset(world, owner, item["id"])
            if type(item["version"]) is not int or row["version"] != item["version"]:
                raise MediaError("部分素材已变化，请刷新后重新选择。", 409)
        for item in selected:
            world.execute("UPDATE media_assets SET enabled=?,version=version+1,updated_at=? WHERE id=? AND account_scope_id=?",
                (int(enabled), utc_now_iso(), item["id"], owner))
    return dict(updated=len(selected))


def preferences(world, owner):
    account(world, owner)
    row = world.execute("SELECT version,settings_json FROM media_preferences WHERE account_scope_id=?", (owner,)).fetchone()
    saved = json.loads(row[1]) if row else {}
    value = dict(DEFAULTS, **saved)
    value["stickers"] = dict(STICKERS, **saved.get("stickers", {}))
    return (row[0] if row else 0, value)


def save_preferences(world, owner, version, value):
    if (not isinstance(value, dict) or not {"images_enabled", "window_seconds", "max_count"} <= set(value)
            or set(value) - set(DEFAULTS) or type(value["images_enabled"]) is not bool
            or type(value["window_seconds"]) is not int or not 0 <= value["window_seconds"] <= 3600
            or type(value["max_count"]) is not int or not 1 <= value["max_count"] <= 10):
        raise MediaError("图片跟随窗口为 0 至 3600 秒，每轮为 1 至 10 张。")
    with transaction(world):
        current, prior = preferences(world, owner)
        if type(version) is not int or current != version:
            raise MediaError("图片设置已变化，请刷新。", 409)
        value = dict(prior, **value)
        sticker = value["stickers"]
        if (type(value["intake_enabled"]) is not bool or not isinstance(sticker, dict) or set(sticker) != set(STICKERS)
                or type(sticker["enabled"]) is not bool or sticker["source_mode"] not in ("self_only", "self_then_group", "all")
                or any(type(sticker[k]) is not int or not 0 <= sticker[k] <= cap
                       for k, cap in (("probability", 100), ("cooldown_seconds", 3600), ("repeat_window", 20)))):
            raise MediaError("自动接入或表情设置无效。")
        world.execute("INSERT OR REPLACE INTO media_preferences VALUES(?,?,?,?)",
            (owner, current + 1, worklog.encode(value), utc_now_iso()))
    return dict(version=current + 1, value=value)


MESSAGE_COLUMNS = "group_scope_id,msg_uid,sender_wxid,ts_ms,source_local_id,msg_type,content"


def capture(world, owner, expected, data):
    """Store and bind together after checking the message again under a write lock."""
    shape = inspect(data)
    room, uid = expected[:2]
    with transaction(world):
        account(world, owner)
        worklog.identity(world, owner, room)
        if not preferences(world, owner)[1]["intake_enabled"]:
            raise MediaError("自动图片接入已关闭。", 409)
        actual = world.execute("SELECT " + MESSAGE_COLUMNS + ",sender_name FROM messages WHERE msg_uid=?", (uid,)).fetchone()
        if actual is None or tuple(actual)[:-1] != tuple(expected) or actual["msg_type"] not in ("image", "wxgf"):
            raise MediaError("原消息已变化或不属于本群图片。", 409)
        refs = world.execute("SELECT asset_id FROM media_message_refs WHERE account_scope_id=? AND group_scope_id=? AND msg_uid=?",
                             (owner, room, uid)).fetchall()
        if refs:
            return dict(id=refs[0][0], duplicate=True, preserved=True)
        old = world.execute("SELECT id,enabled FROM media_assets WHERE account_scope_id=? AND digest=? AND kind='image' AND block='group'",
                            (owner, shape["digest"])).fetchone()
        if old and not old["enabled"]:
            raise MediaError("相同图片已被管理员停用，自动接入不会恢复它。", 409)
        now = utc_now_iso()
        sender = " ".join((actual["sender_name"] or "群友").split())[:70] or "群友"
        try:
            sent_at = datetime.fromtimestamp(actual["ts_ms"] / 1000, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError, OverflowError):
            sent_at = "时间未记录"
        title = f"{sender} · {sent_at} 图片"
        asset_id = old[0] if old else "asset_" + secrets.token_hex(12)
        if not old:
            world.execute("""INSERT INTO media_assets(id,account_scope_id,digest,kind,block,name,tags_json,description,
                enabled,mime,width,height,frames,data,origin,created_at,updated_at)
                VALUES(?,?,?,'image','group',?,'[]','',1,?,?,?,?,?,'intake',?,?)""",
                (asset_id, owner, shape["digest"], title, shape["mime"], shape["width"],
                 shape["height"], shape["frames"], data, now, now))
        world.execute("INSERT INTO media_message_refs VALUES(?,?,?,?,?)", (owner, room, uid, asset_id, now))
    return dict(id=asset_id, duplicate=bool(old), preserved=False)


def bind_message(world, owner, room, uid, asset_id):
    with transaction(world):
        worklog.identity(world, owner, room)
        row = asset(world, owner, asset_id, enabled=True)
        message = world.execute("SELECT 1 FROM messages WHERE group_scope_id=? AND msg_uid=?", (room, uid)).fetchone()
        if not message or row["kind"] != "image":
            raise MediaError("只能将本账号图片绑定到本群已有消息。")
        world.execute("INSERT OR IGNORE INTO media_message_refs VALUES(?,?,?,?,?)", (owner, room, uid, asset_id, utc_now_iso()))


def simulate(world, owner, uid, operation):
    if not isinstance(operation, str) or not 8 <= len(operation) <= 100:
        raise MediaError("预演标识无效。")
    with transaction(world):
        row = asset(world, owner, uid, enabled=True)
        if row["kind"] != "sticker" or row["block"] != "self":
            raise MediaError("请选择本账号可用表情集中的表情。")
        previous = world.execute("SELECT asset_id FROM media_simulations WHERE account_scope_id=? AND operation_id=?",
            (owner, operation)).fetchone()
        if previous and previous[0] != uid:
            raise MediaError("这次预演已使用其他表情。", 409)
        world.execute("INSERT OR IGNORE INTO media_simulations VALUES(?,?,?,?)", (owner, operation, uid, utc_now_iso()))
    return dict(asset=card(row), state="simulated", repeated=bool(previous))
