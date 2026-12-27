"""Read a bounded, explicit plaintext export. No cache discovery or networking."""

import hashlib
import json
from pathlib import Path, PurePosixPath


class SourceError(ValueError):
    pass


def read_manifest(root, account_id, subject):
    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or root.resolve() != root:
        raise SourceError("明文来源目录需为实际的绝对路径。")
    manifest = root / "manifest.json"
    if not manifest.exists():
        return []
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 4 * 1024 * 1024:
        raise SourceError("来源清单无效或超过4 MiB。")
    try:
        value = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError):
        raise SourceError("来源清单不是有效 JSON。") from None
    if (not isinstance(value, dict) or value.get("version") != 1 or value.get("account_id") != account_id
            or value.get("subject_wxid") != subject):
        raise SourceError("来源清单与当前账号身份不一致。")
    rows = value.get("items")
    if not isinstance(rows, list) or len(rows) > 10000:
        raise SourceError("来源清单最多一万项。")
    checked, identities = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise SourceError("来源映射格式无效。")
        text_fields = ("group_id", "sender_wxid", "file", "sha256")
        if any(not isinstance(row.get(k), str) or not 1 <= len(row[k]) <= 512 for k in text_fields):
            raise SourceError("来源映射缺少身份或文件信息。")
        uid, local = row.get("msg_uid", ""), row.get("source_local_id", "")
        if (not isinstance(uid, str) or not isinstance(local, str) or not (uid or local)
                or len(uid) > 512 or len(local) > 512 or type(row.get("ts_ms")) is not int or row["ts_ms"] <= 0
                or len(row["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in row["sha256"])):
            raise SourceError("来源映射缺少可靠的原消息标识、时间或内容摘要。")
        key = (row["group_id"], uid, local)
        if key in identities:
            raise SourceError("来源清单对同一消息存在重复映射，请先核对。")
        identities.add(key)
        checked.append(dict(row, msg_uid=uid, source_local_id=local))
    return checked


def read_image(root, row):
    root = Path(root)
    name = row["file"]
    relative = PurePosixPath(name)
    if (relative.is_absolute() or ".." in relative.parts or not relative.parts
            or "\\" in name or ":" in name or relative.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
        raise SourceError("映射只接受来源目录内的明文图片相对路径。")
    file = root.joinpath(*relative.parts)
    if any(p.is_symlink() for p in (file, *file.parents) if p != root.parent):
        raise SourceError("来源图片不能通过链接指向其他目录。")
    if not file.resolve().is_relative_to(root.resolve()):
        raise SourceError("来源图片超出读取目录。")
    if not file.is_file():
        raise FileNotFoundError("图片文件尚未到达。")
    before = file.stat()
    if before.st_nlink != 1 or not 1 <= before.st_size <= 8 * 1024 * 1024:
        raise SourceError("来源图片大小或文件链接无效。")
    with file.open("rb") as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
    after = file.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise SourceError("图片仍在写入，请稍后重试。")
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise SourceError("图片与清单摘要不一致，等待完整文件或更新清单。")
    return data
