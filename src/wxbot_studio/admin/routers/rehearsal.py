"""Bounded rehearsal on an isolated copy, with the same CSRF protection as other operator actions."""

import sqlite3
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...access.tail import Discontinuity
from ...curator.shadow import Refused
from ...runtime.inbox import Stale
from ...storage.worklog import Conflict
from ..data import AdminDataError
from ..data_rehearsal import dispatch
from ..data_studio import StudioError

router = APIRouter()


@router.get("/rehearsal", response_class=HTMLResponse)
def page(request: Request):
    app = request.app.state
    return app.templates.TemplateResponse(
        request,
        "rehearsal.html",
        app.context(request, scoped=True),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/rehearsal/{action}")
def handle(request: Request, action: str, payload: dict):
    app = request.app.state
    code = 200
    try:
        body = dispatch(app.cfg, app.rehearsal, action, payload)
    except StudioError as exc:
        body, code = {"error": str(exc)}, exc.status
    except (Stale, Conflict, Refused, Discontinuity) as exc:
        body, code = {"error": str(exc)}, 409
    except (AdminDataError, sqlite3.Error, OSError):
        body, code = {"error": "无法读取本机运行材料，请检查消息来源和全文副本。"}, 503
    except (TypeError, ValueError, OverflowError, UnicodeError, KeyError):
        body, code = {"error": "请核对账号、群、时长和试答范围。"}, 400
    return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})
