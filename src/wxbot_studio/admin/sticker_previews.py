"""Display evidence for legacy bot stickers. No writes during browsing."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import tempfile

from ..ontology import media_assets
from ..runtime.identity_import import _registry
from ..storage import db, worklog
from . import data_media, offline

_VERSION = "studio-sticker-display-v1"
_LIMIT = 2 * 1024**2
_FILE = r"[a-fA-F0-9]{32}\.(?:webp|gif|png|jpeg|jpg)"
_MARKER = re.compile(r"\[表情:[^\[\]\r\n]{1,60}\]\s+(" + _FILE + r")", re.ASCII)


def _key(subject, name):
    return worklog.digest([_VERSION, subject, name])


def _enabled(cfg):
    return (cfg.get("archive_sync.enabled") is True
            and cfg.get("archive_sync.kind") == "archive"
            and cfg.get("archive_sync.sticker_previews") is True)


def _path(world):
    return world.with_name("sticker-previews.json")


def build(cfg):
    """Offline maintenance only. Hash fixed manifest files, never a message path."""
    if not _enabled(cfg):
        raise ValueError("请先在独立实例启用存档表情预览。")
    path = offline.external_file(cfg.path("paths.world_db"))
    root = Path(cfg.require("archive_sync.archive_root"))
    if not root.is_absolute() or str(root).startswith(("//", "\\\\")):
        raise ValueError("需要本地明文存档。")
    root = root.resolve(strict=True)
    if path.is_relative_to(root):
        raise ValueError("资料和来源必须分离。")
    accounts = {(r["id"], r["subject"]) for r in _registry(root)
                if r["enabled"] and r["legacy_state"] != "disabled"}
    seen = defaultdict(set)
    allowed = set()
    with closing(db.connect(path, readonly=True)) as world:
        for owner, legacy, subject in world.execute(
                "SELECT scope_id,account_id,subject_wxid FROM accounts WHERE enabled=1"):
            if (legacy, subject) not in accounts:
                continue
            imported = {r[0] for r in world.execute(
                """SELECT digest FROM media_assets WHERE account_scope_id=?
                   AND kind='sticker' AND block='self' AND origin='v3' AND enabled=1""",
                (owner,),
            )}
            if not imported:
                continue
            for source in ("account", "previous", "shared"):
                rows, _ = data_media.legacy(cfg, world, owner, source, archive_root=root, self_only=True)
                for item in rows:
                    file = item["file"]
                    if not re.fullmatch(_FILE, file.name, re.ASCII):
                        continue
                    key = _key(subject, file.name)
                    if not file.resolve(strict=True).is_relative_to(root):
                        raise ValueError("素材超出已授权目录。")
                    with file.open("rb") as src:
                        data = src.read(media_assets.MAX_BYTES + 1)
                    if len(data) != item["size"]:
                        raise ValueError("素材正在变化。")
                    digest = hashlib.sha256(data).hexdigest()
                    seen[key].add(digest)
                    if digest in imported:
                        allowed.add((key, digest))
    matches = {k: d for k, d in sorted(allowed) if len(seen[k]) == 1}
    target = _path(path)
    if target.exists() or target.is_symlink():
        # Do not replace unrelated files or follow links from the private directory.
        if _read(target) is None:
            raise ValueError("已有文件不能识别，请核对备份。")
    payload = worklog.encode({"format": _VERSION, "items": matches})
    if len(payload) > _LIMIT:
        raise ValueError("索引过大。")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        temp.write_text(payload, encoding="utf8")
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return dict(verified=len(matches), omitted=len(seen) - len(matches))


def _read(path):
    try:
        if (not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1
                or path.stat().st_size > _LIMIT):
            return None
        raw = json.loads(path.read_text(encoding="utf8"))
        if (isinstance(raw, dict) and raw.get("format") == _VERSION
                and isinstance(raw.get("items"), dict)):
            return raw["items"]
    except (OSError, ValueError, RecursionError):
        pass
    return None


def read(cfg):
    if not _enabled(cfg):
        return {}
    return _read(_path(cfg.path("paths.world_db"))) or {}


def resolve(world, target, row, catalog):
    """Only the exact former self-sent marker can identify a local sticker."""
    if (not catalog or row["msg_type"] != "sticker"
            or row["sender_wxid"] != target.owner_key):
        return None
    marker = _MARKER.fullmatch(row["content"])
    if not marker:
        return None
    digest = catalog.get(_key(target.owner_key, marker[1]))
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    ref = world.execute(
        """SELECT source_local_id, raw_payload FROM messages
           WHERE group_scope_id=? AND msg_uid=?""",
        (target.room, row["msg_uid"]),
    ).fetchone()
    if not ref or not re.fullmatch(r"bot:" + re.escape(target.group_key) + r":[0-9]{13}:[0-9]{1,18}", ref[0] or ""):
        return None
    try:
        body = json.loads(ref[1])
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(body, dict) or body.get("source") != "wechat-ai-bot-v3"
            or body.get("v3_group_id") != target.group_key
            or body.get("v3_uid") != ref[0] or body.get("v3_is_own") != 1):
        return None
    return world.execute(
        """SELECT id FROM media_assets WHERE account_scope_id=? AND digest=?
           AND kind='sticker' AND block='self' AND origin='v3' AND enabled=1""",
        (target.account, digest),
    ).fetchone()
