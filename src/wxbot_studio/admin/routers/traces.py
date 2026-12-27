"""admin.routers.traces · 透明追踪页路由（列表 /traces，详情 /traces/{trace_id}）。

状态：W6 实现（w6-traces）。

职责：
- GET /traces：分页列表（每页 20，显示总数与页号），按 started_at 倒序
- GET /traces/{trace_id}：详情（阶段耗时 / 候选数 / token 数 / 降级原因 / 正文回复 / 未识别字段折叠）
- 两个页面都只读：查询全在 admin/data_traces.py，模板不出现 SQL，本文件不拼 SQL

不做：
- 不写库、不写 audit_logs（只读页面）、不发消息
- 自己不做鉴权（admin.security 的中间件已全局生效）
- 不猜 trace_json 结构：字段全来自 data_traces 的解析结果，缺的就不渲染

契约：母文档 §14.1「透明追踪」；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import data_traces
from ..data import AdminDataError

router = APIRouter()

#: 库不可读时列表页仍要能打开，给一个空骨架而不是 500
EMPTY_LISTING: dict[str, Any] = {
    "rows": [],
    "total": 0,
    "page": 1,
    "pages": 1,
    "per_page": data_traces.PER_PAGE,
}


def _context(request: Request, **extra: Any) -> dict[str, Any]:
    """复用 app.py 装配好的公共上下文（app_name / nav_items / csrf_token / tz_name）。"""
    factory = getattr(request.app.state, "context", None)
    base: dict[str, Any] = factory(request) if callable(factory) else {"request": request}
    base.update(extra)
    return base


def _render(request: Request, context: dict[str, Any]) -> HTMLResponse:
    """统一渲染入口：模板只认 context 里的 mode/listing/detail/error。"""
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "traces.html", context)


def _page_number(raw: Any) -> int:
    """?page= 只接受正整数；空串、负数、乱码一律回到第 1 页（不 500）。"""
    try:
        return max(1, int(str(raw).strip() or "1"))
    except (TypeError, ValueError):
        return 1


@router.get("/traces", response_class=HTMLResponse)
def traces_list(request: Request, page: str = "1", group: str = "", status: str = "",
                sort: str = "") -> HTMLResponse:
    """追踪列表每页 20 条，默认按时间倒序，越界页码夹到有效区间。"""
    cfg = request.app.state.cfg
    error = ""
    try:
        listing = data_traces.list_traces(cfg, page=_page_number(page), group=group, status=status, sort=sort)
    except AdminDataError as exc:                 # 库还没建/坏了：页面照样打开并说清楚
        listing = dict(EMPTY_LISTING)
        error = str(exc)
    return _render(
        request,
        _context(request, mode="list", listing=listing, detail=None, group=group, status=status, sort=sort, error=error),
    )


@router.get("/traces/{trace_id}", response_class=HTMLResponse)
def traces_detail(request: Request, trace_id: str) -> HTMLResponse:
    """追踪详情：一次查询 + 一次 JSON 解析；trace_id 不存在 → 404。"""
    cfg = request.app.state.cfg
    try:
        detail = data_traces.trace_detail(cfg, trace_id)
    except AdminDataError as exc:
        return _render(
            request,
            _context(request, mode="detail", listing=EMPTY_LISTING, detail=None, error=str(exc)),
        )
    if detail is None:
        raise HTTPException(status_code=404, detail="trace 不存在：" + trace_id)
    return _render(
        request,
        _context(request, mode="detail", listing=EMPTY_LISTING, detail=detail, error=""),
    )


__all__ = ["EMPTY_LISTING", "router", "traces_detail", "traces_list"]
