"""Read authorized Alpha history over loopback. No login, writes or live events."""

from __future__ import annotations

from contextlib import contextmanager
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import httpx

from ..storage.worklog import digest, encode
from .channel_feed import normalized
from .tail import Discontinuity, Frame, Mark, Page

_MAX_BYTES = 8 * 1024**2
_BAD_SOURCE = "本机来源格式不完整，无法确认身份或进度。"
_CHANGED = "来源的账号或群已改变，请重新发现并核对。"
_MOVED = "消息顺序或锚点已改变，请停下核对来源。"


def login_hint(profile=None) -> str:
    """Newest marker by mtime alone. Never open the files or infer an active session."""
    home = profile if profile is not None else os.environ.get("USERPROFILE")
    if not home:
        return ""
    try:
        root = Path(home)
        if not root.is_absolute() or str(root).startswith(("//", "\\\\")):
            return ""
        for name in ("xwechat_files", "all_users", "login"):
            root /= name
            if root.is_symlink() or root.is_junction():
                return ""
        latest, hint = 0, ""
        for folder in root.iterdir():
            if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
                continue
            marker = folder / "key_info.db"
            if marker.is_symlink() or not marker.is_file():
                continue
            stamp = marker.stat().st_mtime_ns
            if stamp > latest:
                latest, hint = stamp, folder.name
            elif stamp == latest:
                hint = ""
        return hint
    except (ValueError, OSError):
        return ""


def _origin(value):
    try:
        url = urlsplit(value)
        host = ip_address(url.hostname)
        if (not host.is_loopback or "%" in url.hostname or url.scheme not in ("http", "https")
                or not url.port or url.username is not None or url.path not in ("", "/")
                or url.query or url.fragment or not value.isascii()
                or any(not 33 <= ord(char) <= 126 for char in value)):
            raise ValueError
        addr = f"[{host}]" if host.version == 6 else str(host)
        return f"{url.scheme}://{addr}:{url.port}"
    except (AttributeError, TypeError, ValueError):
        raise ValueError("请填写带端口的本机回环 IP 地址，不含路径或凭据。") from None


def _identifier(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 256
            or any(c.isspace() or not c.isprintable() for c in value)):
        raise Discontinuity(_BAD_SOURCE)
    return value


def _subject(value):
    # Only the documented directory suffix can be removed. Do not fold case,
    # trim arbitrary suffixes, or interpret a nickname as an account identity.
    match = re.fullmatch(r"(wxid_[0-9A-Za-z]+)_[0-9a-fA-F]{4}", _identifier(value))
    return match[1] if match else value


def _alias(data, first, second):
    if first in data and second in data and data[first] != data[second]:
        raise Discontinuity(_BAD_SOURCE)
    return data.get(first, data.get(second))


def _binding(data):
    return _alias(data, "account_id", "accountId")


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Discontinuity(_BAD_SOURCE)
    return data


def _batch(data, field, offset, limit):
    if not isinstance(data, dict):
        raise Discontinuity(_BAD_SOURCE)
    rows, more, nxt = data.get(field), data.get("hasMore"), data.get("nextOffset")
    if (data.get("success", True) is not True or data.get("offset", offset) != offset
            or not isinstance(rows, list) or len(rows) > limit or type(more) is not bool
            or any(not isinstance(row, dict) for row in rows)
            or (more and (not rows or type(nxt) is not int or nxt != offset + len(rows)))
            or (not more and nxt not in (None, 0, offset + len(rows)))):
        raise Discontinuity("来源分页不连续，本批未跳过。")
    return rows, more


class AlphaArchive:
    """Only reads accounts, sessions and messages from one explicitly configured origin."""

    def __init__(self, base_url, token="", *, transport=None):
        self._base = _origin(base_url)
        if not isinstance(token, str) or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("本机来源凭据格式有误。")
        self._headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if token:
            self._headers["Authorization"] = "Bearer " + token
        self._transport = transport

    @contextmanager
    def _reader(self):
        deadline = time.monotonic() + 30

        def get(endpoint, **params):
            if time.monotonic() >= deadline:
                raise Discontinuity("本机来源读取超时，请稍后重试。")
            with client.stream("GET", self._base + "/api/v1/" + endpoint, params=params) as res:
                if res.status_code != 200:
                    raise Discontinuity("无法读取本机来源，请检查授权与服务状态。")
                if res.headers.get("content-encoding", "identity").lower() != "identity":
                    raise Discontinuity(_BAD_SOURCE)
                buf = bytearray()
                for chunk in res.iter_bytes():
                    if time.monotonic() >= deadline or len(buf) + len(chunk) > _MAX_BYTES:
                        raise Discontinuity("本机来源响应过大或超时，请缩小批量。")
                    buf.extend(chunk)
                return json.loads(buf.decode("utf-8"), object_pairs_hook=_unique_fields)

        try:
            with httpx.Client(headers=self._headers, timeout=5, trust_env=False,
                              follow_redirects=False, transport=self._transport) as client:
                yield get
        except Discontinuity:
            raise
        except (OSError, ValueError, OverflowError, RecursionError, httpx.HTTPError):
            raise Discontinuity("本机来源不可用或响应无效，本批进度未更新。") from None

    @staticmethod
    def _account(get):
        data = get("accounts")
        info = data if isinstance(data, dict) else {}
        accounts = info.get("accounts") if info else data
        if (info.get("success", True) is not True or not isinstance(accounts, list)
                or any(not isinstance(a, dict) for a in accounts)):
            raise Discontinuity(_BAD_SOURCE)
        selected = _alias(info, "selected_account_id", "selectedAccountId")
        if selected not in (None, ""):
            _identifier(selected)
        ids, subjects, chosen = set(), set(), []
        for row in accounts:
            key = _identifier(row.get("id"))
            subject = _subject(_alias(row, "subject_id", "subjectId"))
            if (key in ids or subject in subjects or type(row.get("selected", False)) is not bool
                    or (selected and "selected" in row and row["selected"] != (key == selected))):
                raise Discontinuity(_CHANGED)
            ids.add(key)
            subjects.add(subject)
            if (selected and key == selected) or row.get("selected"):
                if any(row.get(flag, True) is not True for flag in ("enabled", "usable", "ready")):
                    raise Discontinuity("当前来源账号未就绪或未获授权。")
                name = row.get("display_name") or row.get("displayName")
                chosen.append((key, subject, name if isinstance(name, str) and name else subject))
        if len(chosen) != 1:
            raise Discontinuity("请在授权来源中明确选中一个账号。")
        return chosen[0]

    @staticmethod
    def _groups(get, account):
        key, subject, name = account
        seen = set()
        for _ in range(100):
            data = get("sessions", offset=len(seen), limit=100)
            rows, more = _batch(data, "items", len(seen), 100)
            if _binding(data) != key:
                raise Discontinuity(_CHANGED)
            for row in rows:
                gid = _identifier(row.get("id"))
                if gid in seen or _binding(row) not in (None, key):
                    raise Discontinuity(_CHANGED)
                seen.add(gid)
                if (str(row.get("kind")).lower() in ("2", "group")
                        and gid.endswith("@chatroom") and gid != "@chatroom"):
                    label = row.get("display_name")
                    yield dict(subject=subject, account_name=name, binding=key, group_key=gid,
                               group_name=label if isinstance(label, str) and label else gid)
            if not more:
                return
        raise Discontinuity("来源会话页数超出限制，未返回不完整清单。")

    def discover(self) -> list[dict]:
        with self._reader() as get:
            account = self._account(get)
            groups = list(self._groups(get, account))
            if self._account(get)[:2] != account[:2]:
                raise Discontinuity(_CHANGED)
            return groups

    def tail(self, entry: dict, room: int) -> AlphaTail:
        return AlphaTail(self, entry, room)


class AlphaTail:
    """One-based ranks in ascending source order, anchored by immutable input."""

    def __init__(self, source, entry, room):
        if not isinstance(entry, dict) or type(room) is not int or room < 1:
            raise ValueError("未选择账号和群。")
        self._source, self.room = source, room
        self.binding = _identifier(entry.get("binding"))
        self.subject = _identifier(entry.get("subject"))
        self.group_key = _identifier(entry.get("group_key"))
        if not self.group_key.endswith("@chatroom"):
            raise Discontinuity(_CHANGED)
        self.stream_id = digest(["alpha-asc-1", source._base, self.binding, self.subject,
                                 self.group_key, room])

    def _verify_access(self, get):
        account = self._source._account(get)
        if account[:2] != (self.binding, self.subject) or not any(
            row["group_key"] == self.group_key for row in self._source._groups(get, account)
        ):
            raise Discontinuity(_CHANGED)

    def _frame(self, raw, seq, session):
        if (raw.get("conversation_id", session) != self.group_key
                or raw.get("session_id", self.group_key) != self.group_key
                or _binding(raw) not in (None, self.binding)):
            raise Discontinuity(_CHANGED)
        direction, kind = raw.get("direction"), raw.get("kind", "text")
        if (type(direction) is not int or direction not in (1, 2)
                or not isinstance(kind, str) or len(kind) > 64):
            raise Discontinuity(_BAD_SOURCE)
        server = raw.get("server_id") or raw.get("platform_message_id")
        if isinstance(server, str) and server.isascii() and server.isdigit():
            server = int(server)
        if type(server) is not int or not 0 < server < 2**63:
            server = None
        uid = raw.get("id")
        if type(uid) is int and uid > 0:
            uid = str(uid)
        if not uid and type(raw.get("local_id")) is int and raw["local_id"] > 0:
            uid = "local:" + str(raw["local_id"])
        if not uid and server:
            uid = "server:" + str(server)
        value = {
            "id": "alpha:" + _identifier(uid), "server_id": server,
            "sender": _identifier(raw.get("sender_id")), "own": direction == 2,
            "timestamp_ms": raw.get("sent_at_unix_ms"), "content": raw.get("text", ""),
            "kind": kind if kind in ("text", "image", "sticker", "voice", "video", "file",
                                    "system") else "unknown",
        }
        if value["kind"] == "text" and "text" not in raw:
            raise Discontinuity(_BAD_SOURCE)
        item = normalized(dict(value, name=raw.get("sender_name") or ""), owner=self.subject,
                          group_key=self.group_key, room=self.room, stream=self.stream_id)
        item["raw_payload"] = encode(dict(source="alpha", stream=self.stream_id, kind=kind,
                                          is_own=item["is_own"]))
        return Frame(Mark(seq, digest([self.stream_id, kind, value])), item)

    def _read(self, get, offset, limit):
        data = get("messages", session_id=self.group_key, order="asc", offset=offset, limit=limit)
        rows, more = _batch(data, "messages", offset, limit)
        if (_binding(data) not in (None, self.binding)
                or data.get("session_id", self.group_key) != self.group_key
                or data.get("conversation_id", self.group_key) != self.group_key
                or data.get("order", "asc") != "asc"):
            raise Discontinuity(_CHANGED)
        frames = tuple(self._frame(raw, i, data.get("session_id"))
                       for i, raw in enumerate(rows, offset + 1))
        if (len({f.message["source_local_id"] for f in frames}) != len(frames)
                or len({f.message["msg_uid"] for f in frames}) != len(frames)
                or any(a.message["ts_ms"] > b.message["ts_ms"]
                       for a, b in zip(frames, frames[1:]))):
            raise Discontinuity(_MOVED)
        return frames, more

    def _last(self, get, floor: Mark):
        # No total in the Alpha contract. Probe one ascending row at a time,
        # doubling until the first miss, then bisect. Never fetch the whole group.
        offset = max(0, floor.seq - 1)
        frames, more = self._read(get, offset, 1)
        if floor.seq and (not frames or frames[0].mark != floor):
            raise Discontinuity(_MOVED)
        if not more:
            return frames[0].mark if frames else Mark()
        lo, hi, step = offset, None, 1
        for _ in range(64):
            pos = lo + step if hi is None else (lo + hi) // 2
            if pos <= lo or pos >= 2**32:
                break
            rows, more = self._read(get, pos, 1)
            if not rows:
                hi = pos
            elif not more:
                return rows[0].mark
            else:
                lo, step = pos, step * 2
        raise Discontinuity(_MOVED)

    def head(self):
        with self._source._reader() as get:
            self._verify_access(get)
            head = self._last(get, Mark())
            self._verify_access(get)
            return head

    def page(self, after: Mark, baseline: Mark, *, limit=500) -> Page:
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("接收批量应在 1 至 2,000 条之间。")
        with self._source._reader() as get:
            self._verify_access(get)
            overlap = int(after.seq > 0)
            rows, more = self._read(get, after.seq - overlap, limit + overlap)
            if overlap and (not rows or rows[0].mark != after):
                raise Discontinuity(_MOVED)
            rows = rows[overlap:]
            end = rows[-1].mark if rows else after
            if more and not rows:
                raise Discontinuity(_MOVED)
            if after.seq < baseline.seq <= end.seq:
                if rows[baseline.seq - after.seq - 1].mark != baseline:
                    raise Discontinuity(_MOVED)
            if after.seq == baseline.seq and after != baseline:
                raise Discontinuity(_MOVED)
            if baseline.seq > end.seq:
                if not more:
                    raise Discontinuity(_MOVED)
                head = self._last(get, baseline)
            else:
                head = self._last(get, end) if more else end
            if more and head.seq <= end.seq:
                raise Discontinuity(_MOVED)
            self._verify_access(get)
            return Page(self.stream_id, after, head, rows)
