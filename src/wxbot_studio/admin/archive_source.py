"""Read-only source discovery for the explicitly enabled offline workspace."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
from threading import Lock, Timer

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..access.tail import Discontinuity
from ..runtime.archive_bridge import RegisteredArchive
from ..runtime import archive_sync
from ..storage import db, worklog


router = APIRouter()


def client_status():
    """Check the client process name only. Its presence cannot attest to a login."""
    if os.name != "nt":
        return "unknown"
    try:
        task = Path(os.environ["SystemRoot"]) / "System32" / "tasklist.exe"
        for image in ("Weixin.exe", "WeChat.exe"):
            result = subprocess.run(
                [str(task), "/FI", "IMAGENAME eq " + image, "/FO", "CSV", "/NH"],
                timeout=3, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                return "unknown"
            if any(line.lower().startswith(f'"{image.lower()}",'.encode("ascii"))
                   for line in result.stdout.splitlines()):
                return "running"
        return "stopped"
    except (OSError, KeyError, subprocess.TimeoutExpired):
        pass
    return "unknown"


class SourceSession:
    """No worker. Only an explicit sync request can advance a single scope."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.kind = cfg.get("archive_sync.kind")
        self.world = cfg.path("paths.world_db")
        self.index = cfg.path("paths.index_db")
        self.lock = Lock()
        self.tokens = {}
        self.adapter = self.timer = None

    def source(self):
        if self.adapter is None:
            if self.kind == "archive":
                root = Path(self.cfg.get("archive_sync.archive_root", ""))
                if not root.is_absolute() or str(root).startswith(("//", "\\\\")):
                    raise ValueError("需要本地存档目录。")
                self.adapter = RegisteredArchive(root, self.world.parent)
            elif self.kind == "alpha":
                from ..access.alpha_archive import AlphaArchive
                env = self.cfg.get("archive_sync.token_env", "")
                token = os.environ[env] if env else ""
                if env and not token.strip():
                    raise ValueError("读取凭据缺失。")
                self.adapter = AlphaArchive(self.cfg.get("archive_sync.base_url", ""), token)
            else:
                raise ValueError("未配置读取来源。")
        return self.adapter

    def status(self):
        entries = self.source().discover()
        hint, client = "", "unknown"
        if self.cfg.get("archive_sync.inspect_login") is True:
            from ..access.alpha_archive import login_hint
            hint, client = login_hint(), client_status()
        previous, self.tokens = self.tokens, {}
        groups, names, coverage = [], {}, {}
        with closing(db.connect(self.world, readonly=True)) as world:
            for entry in entries:
                key = (entry["subject"], entry["binding"], entry["group_key"])
                if key in self.tokens:
                    raise Discontinuity("来源返回了重复绑定。")
                opaque = previous.get(key, (secrets.token_hex(20),))[0]
                self.tokens[key] = opaque, entry
                names[entry["subject"]] = entry["account_name"]
                local = archive_sync.describe(self.world, entry, kind=self.kind)
                room = local["room"]
                if room and room not in coverage:
                    coverage[room] = world.execute(
                        "SELECT count(*),min(ts_ms),max(ts_ms) FROM messages WHERE group_scope_id=?",
                        (room,),
                    ).fetchone()
                count, first, last = coverage.get(room, (0, None, None))
                groups.append(dict(id=opaque, account_name=entry["account_name"],
                                   group_name=entry["group_name"], local_count=count,
                                   first_ms=first, last_ms=last, **local))
        login = "unknown"
        if hint in names:
            login = "matched" if client == "running" else "recent"
        elif hint and names:
            login = "other"
        return dict(kind=self.kind, login=login, login_name=names.get(hint, ""),
                    client=client, groups=groups,
                    group_count=len({entry["group_key"] for entry in entries}))

    def _expire(self, timer):
        with self.lock:
            if timer is self.timer:
                self.close()

    def close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if isinstance(self.adapter, RegisteredArchive):
            self.adapter.close()

    def sync(self, token):
        entry = next((e for opaque, e in self.tokens.values() if opaque == token), None)
        if entry is None:
            raise Discontinuity("请重新选择可同步的群。")
        adapter = self.source()
        if isinstance(adapter, RegisteredArchive):
            # Reuse one frozen copy through a backfill, even as the source grows.
            # An interrupted import releases the scratch copy after two idle minutes.
            if self.timer:
                self.timer.cancel()
            timer = self.timer = Timer(120, lambda: self._expire(timer))
            timer.daemon = True
            timer.start()
        result = archive_sync.sync_page(
            self.world, self.index, entry, adapter, kind=self.kind, limit=1000,
        )
        if isinstance(adapter, RegisteredArchive):
            adapter.continuation = entry if result["more"] else None
        return result


@router.post("/api/archive-sync/{action}")
def api(request: Request, action: str, payload: dict):
    state = request.app.state
    service = state.archive_source

    def fail(text, code):
        return JSONResponse({"error": text}, status_code=code, headers={"Cache-Control": "no-store"})

    if not state.offline_govern or not service or state.is_stopping():
        return fail("此实例未开放存档同步。", 403)
    if not ((action == "status" and not payload) or (
        action == "sync" and set(payload) == {"id"} and isinstance(payload["id"], str)
        and len(payload["id"]) == 40
    )):
        return fail("请先选择已发现的群。", 400)
    if not service.lock.acquire(blocking=False):
        return fail("正在核对其他请求，请稍后重试。", 409)
    try:
        data = service.status() if action == "status" else service.sync(payload["id"])
        if action == "sync" and (data["added"] or not data["more"]):
            state.runtime.write("群聊管理", "只读同步完成一页，未触发回复。",
                                metrics={"新增": data["added"], "重复": data["duplicates"]})
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except (Discontinuity, worklog.Conflict):
        service.tokens.clear()
        service.close()
        return fail("来源、授权或进度无法核对。请重新发现群聊，已同步的记录会保留。", 409)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError, sqlite3.Error):
        service.tokens.clear()
        service.close()
        return fail("暂时无法读取或同步，请检查本机来源和存档。仍可查看已保存的群聊。", 503)
    finally:
        service.lock.release()
