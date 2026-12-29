"""Account profiles. GET is a shell only, every API is CSRF-protected."""

import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manifest import Problem, authorize
from ...llm import catalog
from ...llm.catalog import CatalogError
from ...storage import local_secrets, worklog
from ...storage.local_secrets import ProtectedError
from ...storage.worklog import Conflict
from .. import data_services,data_public_search,offline
from ..security import is_loopback
from ..data import AdminDataError, db_path, open_readonly
from ..data_assistant import dispatch
from ..data_studio import StudioError

router = APIRouter()
govern_models_router = APIRouter()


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


def _govern_owner(cfg, account, room):
    if type(account) is not int or type(room) is not int:
        raise StudioError("请选择账号和群。")
    with open_readonly(db_path(cfg, "paths.world_db")) as world:
        world.execute("BEGIN")
        try:
            authorize(world, account, room)
            owner, binding = worklog.identity(world, account, room)
        except (Problem, ValueError):
            raise StudioError("请重新选择已授权的账号和群。", 403) from None
        name = world.execute("SELECT display_name FROM accounts WHERE scope_id=?", (account,)).fetchone()[0]
    return owner, binding, name


@govern_models_router.get("/govern/models", response_class=HTMLResponse)
def govern_models(request: Request):
    if not offline.model_management(request):
        raise HTTPException(403, "此环境未开启离线模型管理。")
    state = request.app.state
    try:
        account, room = (int(request.query_params.get(key, "")) for key in ("account", "room"))
        _, _, name = _govern_owner(state.cfg, account, room)
    except ValueError:
        raise HTTPException(400, "请从管家选择账号和群。") from None
    except StudioError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except (AdminDataError, sqlite3.Error, OSError):
        raise HTTPException(503, "暂时无法核对账号。") from None
    return state.templates.TemplateResponse(
        request, "govern_models.html",
        state.context(request, account=account, room=room, owner_name=name),
        headers={"Cache-Control": "no-store"},
    )


def _govern_services(cfg, action, payload):
    account, room = payload.get("account"), payload.get("room")
    owner, binding, _ = _govern_owner(cfg, account, room)
    if action == "list" and set(payload) == {"account", "room"}:
        with worklog.open_work(db_path(cfg, "paths.world_db")) as conn:
            combined = catalog.overlay(cfg, conn, owner)
        # An empty overlay returns the startup config. Never expose its registry or providers.
        registry = [] if combined is cfg else combined.get("llm.managed", [])
        data = {"registry": registry, "encrypted_keys": local_secrets.available()}
    elif action in {"save", "models"}:
        body = {key: value for key, value in payload.items() if key != "room"}
        data = data_services.dispatch(cfg, action, body, governance_scope=(room, owner, binding))
    else:
        raise StudioError("不支持这项管理操作。", 403)
    if _govern_owner(cfg, account, room)[:2] != (owner, binding):
        raise StudioError("账号或群已变化，请重新选择。", 403)
    return data


@govern_models_router.post("/api/govern-models/{action}")
def govern_services(request: Request, action: str, payload: dict):
    if not offline.model_management(request):
        raise HTTPException(403, "此环境未开启离线模型管理。")
    return _respond(request, action, payload, _govern_services)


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
