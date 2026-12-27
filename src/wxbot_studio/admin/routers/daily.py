"""Daily member review configuration. Viewing the calendar never starts a run."""

import sqlite3
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manual import Manual
from ...curator.manifest import Problem
from ...runtime.inbox import Stale
from ...storage.worklog import Conflict
from ..data_studio import StudioError
from ..data_daily import dispatch

router = APIRouter()


@router.get("/rooms/daily", response_class=HTMLResponse)
def daily(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(
        request,
        "daily.html",
        state.context(request, scoped=True),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/daily/{action}")
def handle(request: Request, action: str, payload: dict):
    state = request.app.state
    code = 200
    try:
        body = dispatch(Manual(state.cfg), state.calendar, action, payload)
    except (StudioError, Problem) as exc:
        body, code = {"error": str(exc)}, exc.status
    except (Conflict, Stale) as exc:
        body, code = {"error": str(exc)}, 409
    except (
        ValueError,
        TypeError,
        OverflowError,
        sqlite3.Error,
        OSError,
        KeyError,
        RuntimeError,
    ):
        body, code = {"error": "无法核实日程与本群资料。请检查工作库和授权。"}, 503
    return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})
