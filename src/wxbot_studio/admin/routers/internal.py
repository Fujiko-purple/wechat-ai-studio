"""W8 管理台统一「内部功能」页与 JSON 操作入口。

GET  /internal                  服务端渲染页面（复用 base.html、现有导航和 AdminUI.api）
POST /api/internal/{action}     JSON 操作；CSRF/Origin 由 SecurityGate 中间件强制

本路由不自行鉴权、不返回路径/密钥/SQL；owner 与 audience 由 data_internal 从 world 身份推导。
"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import data_internal as service
from ..data import AdminDataError
from ...storage.worklog import Conflict

router = APIRouter()
NO_STORE = {"Cache-Control": "no-store"}


@router.get("/internal", response_class=HTMLResponse)
def internal_page(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(
        request, "internal.html", state.context(request, scoped=True), headers=NO_STORE
    )


@router.post("/api/internal/{action}")
def internal_api(request: Request, action: str, payload: dict):
    try:
        value = service.dispatch(request.app.state.cfg, action, payload,
                                 worker=getattr(request.app.state, "memory_worker", None))
        return JSONResponse(value, headers=NO_STORE)
    except Conflict as exc:
        return JSONResponse({"error": str(exc), "code": "version_conflict"}, status_code=409, headers=NO_STORE)
    except service.InternalError as exc:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=exc.status, headers=NO_STORE)
    except AdminDataError:
        return JSONResponse({"error": "本地世界库暂时无法读取，请核对管理台配置后重试。"}, status_code=503, headers=NO_STORE)
    except (OSError, sqlite3.Error):
        return JSONResponse({"error": "内部功能数据暂时无法读取，请核对本地库后重试。"}, status_code=503, headers=NO_STORE)
    except ValueError:
        return JSONResponse({"error": "参数或数据格式无效，请核对后重试。", "code": "invalid_input"}, status_code=400, headers=NO_STORE)
    except (TypeError, KeyError):
        return JSONResponse({"error": "参数格式无效，请核对后重试。", "code": "invalid_input"}, status_code=400, headers=NO_STORE)
    except Exception:
        return JSONResponse({"error": "内部功能暂时无法处理，请稍后重试。", "code": "internal_error"}, status_code=500, headers=NO_STORE)
