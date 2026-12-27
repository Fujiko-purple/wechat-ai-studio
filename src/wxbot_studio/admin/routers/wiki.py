"""admin.routers.wiki · 百科路由（`/wiki` 总览 + `/wiki/{object_id}` 对象卡）。

职责
- GET /wiki 与 POST /api/wiki/search 提供本地知识目录、搜索、筛选和分页。
- GET /wiki/{object_id} 提供详情。
  主信息 + 别名 + 关系（src 或 dst）+ 来源（object_sources，这是「有证据」的唯一可视证据）

不做：
- 不写库、不写 audit_logs（只读页面，§14.1）
- 本文件不出现 SQL：查询一律走 `admin/data_wiki.py` 的参数化函数
- 不做鉴权：Host/Origin/CSRF 由 `admin/security.py` 的全局中间件负责
- 不做 422：路径/查询参数自己宽松解析，坏输入转 404 或默认值（页面永不白屏）

契约：母文档 §14.1；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from ..data import AdminDataError
from ..data_wiki import library, object_card

router = APIRouter()


def _as_int(value: Any) -> int | None:
    """宽松解析整数：解析不了返回 None（页面转 404，而不是 422 打断）。"""
    try:
        number = int(str(value).strip())
        return number if 0 < number < 2**63 else None
    except (TypeError, ValueError):
        return None


def _render(request: Request, **extra: Any) -> HTMLResponse:
    """统一出口：模板 + 公共上下文（app_name/nav_items/csrf_token/tz_name）。"""
    templates = request.app.state.templates
    context = request.app.state.context
    return templates.TemplateResponse(request, "wiki.html", context(request, **extra),
                                      headers={"Cache-Control": "no-store"})


@router.get("/wiki", response_class=HTMLResponse)
async def wiki_list(
    request: Request,
    q: str = Query("", description="按名称、正文、作者或别名搜索，% 与 _ 按字面匹配"),
) -> HTMLResponse:
    return _show_list(request, {**dict(request.query_params), "q": q})


@router.post("/api/wiki/search", response_class=HTMLResponse)
def search_wiki(request: Request, payload: dict[str, str]) -> HTMLResponse:
    """搜索只读取本机数据库，问题不进入地址。"""
    return _show_list(request, payload)


def _show_list(request, options):
    snapshot: dict[str, Any] = {}
    error = ""
    try:
        snapshot = library(request.app.state.cfg, options)
    except AdminDataError as exc:                     # 库缺失/不可读：页面照开，原因写清
        error = str(exc)
    except Exception as exc:                         # 其余意外同样不许白屏
        error = type(exc).__name__ + ": " + str(exc)
    return _render(request, mode="list", snapshot=snapshot, error=error)


@router.get("/wiki/{object_id}", response_class=HTMLResponse)
async def wiki_detail(request: Request, object_id: str) -> HTMLResponse:
    """对象卡。object_id 不存在或不是对象 → 404（app.py 有统一错误页）。"""
    oid = _as_int(object_id)
    if oid is None:
        raise HTTPException(status_code=404, detail="对象不存在：object_id=" + str(object_id))
    try:
        card = object_card(request.app.state.cfg, oid)
    except AdminDataError as exc:
        return _render(request, mode="detail", snapshot={}, error=str(exc))
    except Exception as exc:
        return _render(request, mode="detail", snapshot={}, error=type(exc).__name__ + ": " + str(exc))
    if card is None:
        raise HTTPException(status_code=404, detail="对象不存在：object_id=" + str(oid))
    return _render(request, mode="detail", snapshot=card, error="")


__all__ = ["router"]
