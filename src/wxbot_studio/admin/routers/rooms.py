"""Read-only timeline and speaker directory, sharing one workspace with rehearsals."""

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manifest import Problem
from ...runtime.inbox import Stale
from ...access.tail import Discontinuity
from ...storage.worklog import Conflict
from ...curator.shadow import Refused
from ..data import AdminDataError
from ..data_rooms import dispatch
from ..data_studio import StudioError
from . import daily, rehearsal, memo, games, channels

router = APIRouter()
router.include_router(rehearsal.router)
router.include_router(daily.router)
router.include_router(memo.router)
router.include_router(games.router)
router.include_router(channels.router)


@router.get("/rooms", response_class=HTMLResponse)
def rooms(request: Request):
    app = request.app.state
    return app.templates.TemplateResponse(
        request,
        "rooms.html",
        app.context(request, scoped=True),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/rooms/{action}")
def api(request: Request, action: str, payload: dict):
    code = 200
    try:
        if action in ("compare", "append"):
            state = request.app.state
            if not state.room_sync_lock.acquire(blocking=False):
                raise Stale("已有核对或补入任务正在运行。")
            try:
                with state.rehearsal.lock:
                    current = state.rehearsal.current
                if action == "append" and current and current.snapshot()["active"]:
                    raise Stale("请先停止当前群聊预演，再补入存档。")
                result = dispatch(state.cfg, action, payload)
            finally:
                state.room_sync_lock.release()
        else:
            result = dispatch(request.app.state.cfg, action, payload)
    except (Problem, StudioError) as exc:
        result, code = {"error": str(exc)}, exc.status
    except (Stale, Discontinuity, Refused, Conflict) as exc:
        result, code = {"error": str(exc)}, 409
    except (
        OSError,
        AdminDataError,
        sqlite3.Error,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
    ):
        result, code = {"error": "暂时无法读取本群记录，请核对群、消息源和存档。"}, 503
    return JSONResponse(result, status_code=code, headers={"Cache-Control": "no-store"})
