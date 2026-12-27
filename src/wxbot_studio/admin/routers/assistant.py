"""Account profiles. GET is a shell only, every API is CSRF-protected."""

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...llm.catalog import CatalogError
from ...storage.local_secrets import ProtectedError
from ...storage.worklog import Conflict
from .. import data_services,data_public_search
from ..security import is_loopback
from ..data import AdminDataError
from ..data_assistant import dispatch
from ..data_studio import StudioError

router = APIRouter()


@router.get("/assistant", response_class=HTMLResponse)
def assistant(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(
        request,
        "assistant.html",
        state.context(request, assistant=True),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/assistant/{action}")
def api(request: Request, action: str, payload: dict):
    return _respond(request,action,payload,dispatch)


@router.post("/api/services/{action}")
def services(request: Request, action: str, payload:dict):
    if not is_loopback(request.app.state.policy.bind_host):
        return JSONResponse({"error":"模型服务管理只支持本机访问。"},status_code=403,
                            headers={"Cache-Control":"no-store"})
    return _respond(request,action,payload,data_services.dispatch)


@router.post("/api/public-search/{action}")
def public_search(request:Request,action:str,payload:dict):
    if not is_loopback(request.app.state.policy.bind_host):
        return JSONResponse({"error":"搜索设置只支持本机访问。"},status_code=403,headers={"Cache-Control":"no-store"})
    return _respond(request,action,payload,data_public_search.dispatch)


def _respond(request,action,payload,handler):
    status = 200
    try:
        body = handler(request.app.state.cfg, action, payload)
    except Conflict as exc:
        body, status = {"error": str(exc)}, 409
    except StudioError as exc:
        body, status = {"error": str(exc)}, exc.status
    except (AdminDataError, sqlite3.Error, OSError):
        body, status = (
            {"error": "无法读取账号或工作记录，请检查 Studio 的数据目录。"},
            503,
        )
    except (UnicodeError, TypeError, OverflowError, RecursionError):
        body, status = {"error": "配置格式不正确。"}, 400
    except (CatalogError,ProtectedError) as exc:
        body,status={"error":str(exc)},400
    except ValueError as exc:
        body, status = (
            {"error": str(exc) if type(exc) is ValueError else "配置格式不正确。"},
            400,
        )
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})
