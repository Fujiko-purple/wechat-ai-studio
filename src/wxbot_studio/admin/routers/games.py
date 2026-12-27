"""Scoped activity settings and local practice room."""

import sqlite3
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..data_games import dispatch
from ..data_studio import StudioError
from ...runtime.inbox import Stale
from ...storage.worklog import Conflict

router = APIRouter()


@router.get("/rooms/games", response_class=HTMLResponse)
def page(request: Request):
    state=request.app.state
    return state.templates.TemplateResponse(request, "games.html", state.context(request, scoped=True),
        headers={"Cache-Control":"no-store"})


@router.post("/api/games/{action}")
def api(request: Request, action: str, payload: dict):
    try:
        value, status=dispatch(request.app.state.cfg, action, payload), 200
    except (Stale, Conflict) as exc:
        value, status=dict(error=str(exc)), 409
    except StudioError as exc:
        value, status=dict(error=str(exc)), exc.status
    except ValueError as exc:
        value, status=dict(error=str(exc)), 400
    except (OSError, sqlite3.Error, TypeError, KeyError, RuntimeError):
        value, status=dict(error="玩法资料暂时无法读取，请核对当前群与工作库。"), 503
    return JSONResponse(value, status_code=status, headers={"Cache-Control":"no-store"})
