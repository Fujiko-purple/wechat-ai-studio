"""Knowledge stays read-only. Operator retrieval labels live only in the work log. The existing admin middleware checks every API request."""
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import data_cases, data_discussions
from ..data import AdminDataError
from ..data_studio import StudioError, directory, dispatch

router = APIRouter()


@router.get("/studio", response_class=HTMLResponse)
def studio(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "studio.html", state.context(request),
                                            headers={"Cache-Control": "no-store"})


@router.post("/api/studio/{action}")
def api(request: Request, action: str, payload: dict):
    return _response(dispatch, request.app.state.cfg, action, payload)


@router.post("/api/discussions/{action}")
def discussions(request: Request, action: str, payload: dict):
    return _response(data_discussions.dispatch, request.app.state.cfg, action, payload)


@router.post("/api/cases/{action}")
def cases(request: Request, action: str, payload: dict):
    try:
        return _response(data_cases.dispatch, request.app.state.cfg, action, payload)
    except (ValueError, KeyError, TypeError, OSError):
        return JSONResponse({"error":"无法读取本群复测题，请核对工作库。"},status_code=503)


@router.post("/api/directory")
def admin_directory(request: Request, payload: dict):
    return _response(directory, request.app.state.cfg, payload)


def _response(read, *args):
    status = 200
    try:
        response = read(*args)
    except StudioError as exc:
        response, status = {"error": str(exc)}, exc.status
    except (AdminDataError, sqlite3.Error):
        response, status = {"error": "无法读取 Studio 数据，请检查本地数据库和索引。"}, 503
    return JSONResponse(response, status_code=status, headers={"Cache-Control": "no-store"})
