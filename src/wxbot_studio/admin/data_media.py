"""Media operations with fixed local import roots and explicit account ownership."""

from contextlib import closing
from pathlib import Path
import json
import re
import stat

from ..ontology import media_assets as assets
from ..runtime import media_intake
from ..storage import db, worklog
from .data import db_path
from .data_assistant import _ticket

FIELDS = dict(open=set(), list={"account", "query", "kind", "block", "state", "page", "sort"},
    update={"account", "id", "version", "value"}, bulk={"account", "selected", "enabled"},
    settings={"account"}, save_settings={"account", "version", "value"},
    simulate={"account", "id", "operation"}, legacy={"account", "source"},
    import_legacy={"account", "source", "ids", "ticket", "confirm"},
    bind={"account", "room", "uid", "id"}, messages={"account", "room"},
    intake={"account", "room"}, sync_intake={"account", "room"})


def connection(cfg, *, write=False):
    path = db_path(cfg, "paths.world_db").resolve()
    if not path.is_file() or "wechat-ai-bot-v3" in (p.casefold() for p in path.parts):
        raise assets.MediaError("请选择独立的 Studio 素材库。", 409)
    return closing(db.connect(path, readonly=not write))


def _legacy_root(cfg, world, owner, source, archive_root=None):
    assets.account(world, owner)
    base = archive_root if archive_root is not None else cfg.base_dir.parent / "wechat-ai-bot-v3"
    acct = world.execute("SELECT account_id FROM accounts WHERE scope_id=?", (owner,)).fetchone()[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", acct):
        raise assets.MediaError("原账号标识无法用于定位素材。")
    roots = dict(shared=base / "stickers", account=base / "data" / "accounts" / acct / "stickers",
                 previous=base / "data" / "stickers" / acct)
    if source not in roots:
        raise assets.MediaError("请选择旧共享库或本账号素材库。")
    root = roots[source]
    if not root.resolve().is_relative_to(base.resolve()) or root.is_symlink():
        raise assets.MediaError("原素材目录超出固定读取范围。")
    return root


EXCLUSION_MESSAGES = {
    "not_found": "文件未找到", "too_large": "超过 8 MiB，保留原文件但不导入",
    "unsafe_path": "链接或路径超出允许范围", "invalid_entry": "清单文件名无效",
    "not_regular_file": "该路径不是普通文件", "unreadable": "文件信息暂不可读取",
}


def legacy(cfg, world, owner, source, *, diagnostics=None, archive_root=None, self_only=False):
    root = _legacy_root(cfg, world, owner, source, archive_root)
    found, missing = [], 0
    counts = {key: 0 for key in EXCLUSION_MESSAGES}
    excluded = []

    def skip(reason, item, name, size=None):
        nonlocal missing
        missing += 1  # Compatibility: historically means all excluded manifest entries.
        counts[reason] += 1
        if len(excluded) < 50:
            title = item.get("name") if isinstance(item, dict) else None
            entry = dict(source=source, name=str(title or name or "无有效名称的条目")[:120],
                         reason=reason, message=EXCLUSION_MESSAGES[reason])
            if size is not None:
                entry["size"] = size
            excluded.append(entry)
    for filename, block, subdir in (("whale.json", "self", "whale"), ("index.json", "group", "")):
        if self_only and block != "self":
            continue
        manifest = root / filename
        if manifest.is_symlink() or not manifest.resolve().is_relative_to(root.resolve()):
            raise assets.MediaError("原素材清单不在授权目录。")
        if not manifest.is_file() or manifest.stat().st_size > 8 * 1024 * 1024:
            continue
        rows = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if isinstance(rows, dict):
            rows = rows.get("items", [])
        if not isinstance(rows, list):
            raise assets.MediaError("原表情索引格式无法识别。")
        if len(rows) > 10000:
            raise assets.MediaError("原素材清单超过一万项，请先按素材集分批整理后迁入。")
        for item in rows:
            name = item.get("file") if isinstance(item, dict) else None
            if not isinstance(name, str) or not name or Path(name).name != name or "/" in name or "\\" in name:
                skip("invalid_entry", item, name)
                continue
            file = root / subdir / name
            try:
                if not subdir and not file.exists() and not file.is_symlink():
                    file = root / "group" / name
                if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
                    skip("unsafe_path", item, name)
                    continue
                info = file.stat()
            except FileNotFoundError:
                skip("not_found", item, name)
                continue
            except OSError:
                skip("unreadable", item, name)
                continue
            if not stat.S_ISREG(info.st_mode):
                skip("not_regular_file", item, name)
                continue
            if info.st_size > assets.MAX_BYTES:
                skip("too_large", item, name, info.st_size)
                continue
            stamp = worklog.digest([block, name, info.st_size, info.st_mtime_ns])
            tags = item.get("tags", [])
            if isinstance(tags, str):
                tags = re.split(r"[,，]", tags)
            if not isinstance(tags, list):
                tags = []
            title = str(item.get("name") or Path(name).stem).strip() or name
            found.append(dict(id=stamp, file=file, value=dict(name=title[:120], kind="sticker", block=block,
                tags=[t.strip()[:24] for t in tags if isinstance(t, str) and t.strip()][:12],
                description=str(item.get("desc") or "")[:1000], enabled=bool(item.get("enabled", True))),
                count=max(0, int(item.get("count") or 0)), size=info.st_size))
    if diagnostics is not None:
        diagnostics.update(counts=counts, items=excluded, omitted=missing-len(excluded))
    return found, missing


def dispatch(cfg, action, body):
    if action not in FIELDS or set(body) != FIELDS[action]:
        raise assets.MediaError("素材操作或参数无效。")
    write = action in {"update", "bulk", "save_settings", "simulate", "import_legacy", "bind", "sync_intake"}
    with connection(cfg, write=write) as world:
        if action == "open":
            return dict(accounts=[dict(id=r[0], name=r[1], rooms=[dict(id=g[0],name=g[1]) for g in world.execute(
                "SELECT g.scope_id,g.name FROM groups g JOIN account_groups a ON a.group_scope_id=g.scope_id "
                "WHERE a.account_scope_id=? AND a.state='active' AND g.enabled=1", (r[0],))]) for r in world.execute(
                "SELECT scope_id,display_name FROM accounts WHERE enabled=1 ORDER BY scope_id")])
        owner = body["account"]
        assets.account(world, owner)
        if action == "intake":
            return media_intake.status(cfg, world, owner, body["room"])
        if action == "sync_intake":
            return media_intake.sync(cfg, world, owner, body["room"], force=True)
        if action == "list":
            return assets.listing(world, owner, **{k:body[k] for k in FIELDS[action] - {"account"}})
        if action == "update":
            return assets.update(world, owner, body["id"], body["version"], body["value"])
        if action == "bulk":
            return assets.bulk(world, owner, body["selected"], body["enabled"])
        if action == "settings":
            version, value = assets.preferences(world, owner)
            return dict(version=version, value=value)
        if action == "save_settings":
            return assets.save_preferences(world, owner, body["version"], body["value"])
        if action == "simulate":
            return assets.simulate(world, owner, body["id"], body["operation"])
        if action == "bind":
            assets.bind_message(world, owner, body["room"], body["uid"], body["id"])
            return dict(ok=True)
        if action == "messages":
            worklog.identity(world, owner, body["room"])
            return dict(rows=[dict(uid=r[0],at=r[1],sender=r[2],text=r[3]) for r in world.execute(
                "SELECT msg_uid,ts_ms,sender_name,substr(content,1,120) FROM messages WHERE group_scope_id=? "
                "AND msg_type IN ('image','sticker','wxgf') ORDER BY ts_ms DESC,rowid DESC LIMIT 50", (body["room"],))])
        diagnostics = {}
        rows, missing = legacy(cfg, world, owner, body["source"], diagnostics=diagnostics)
        bound = ["media-import", owner, body["source"], [[r["id"],r["value"],r["count"]] for r in rows]]
        if action == "legacy":
            return dict(rows=[dict(id=r["id"], **r["value"], size=r["size"], count=r["count"],
                image=f"/api/media-legacy/{owner}/{body['source']}/{r['id']}/image") for r in rows],
                missing=missing, exclusions=diagnostics, ticket=_ticket(bound))
        ids = body["ids"]
        if (body["confirm"] is not True or not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or any(not isinstance(i, str) for i in ids)):
            raise assets.MediaError("请选择本次明确导入的 1 至 100 项素材。")
        _ticket(bound, body["ticket"])
        lookup = {r["id"]:r for r in rows}
        if not set(ids) <= lookup.keys():
            raise assets.MediaError("原素材已变化，请重新预览。", 409)
        imported, duplicates, failed = [], [], []
        for uid in dict.fromkeys(ids):
            row = lookup[uid]
            try:
                data = row["file"].read_bytes()
                result = assets.add(world, owner, data, row["value"], origin="v3", legacy_count=row["count"])
                (duplicates if result["duplicate"] else imported).append(result["id"])
            except (assets.MediaError, OSError):
                failed.append(uid)
        return dict(imported=len(imported), duplicates=len(duplicates), failed=len(failed),
                    missing=missing, exclusions=diagnostics)
