"""admin.routers.curator_runs · 管家页路由（运行列表 /curator-runs，详情 /curator-runs/{run_id}）。

状态：W8 实现（w8-curator-run）。

职责：
- GET /curator-runs           运行列表：顶部四张卡片（总 / 成功 / 受控终止 / 失败）+ 分页表格
- GET /curator-runs/{run_id}  单次运行详情：头部字段 + steps_json 时间线 + summary + 该 run 的提案

不做：
- 不写库、不写 audit_logs（只读页面没有审计义务）、不触发也不重启 Curator
- 本文件不出现 SQL：查询一律走 admin/data_curator_runs.py 的参数化函数
- 自己不做鉴权（admin.security 的中间件已全局生效）
- 不做 422：坏页码回到第 1 页；不存在的 run_id 转 404（页面永不白屏）

契约：母文档 §14.1「知识管家」；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import data_curator_runs
from ..data import AdminDataError

router = APIRouter()

#: 库不可读时列表页仍要能打开，给一个空骨架而不是 500
EMPTY_LISTING: dict[str, Any] = {
    "rows": [],
    "total": 0,
    "page": 1,
    "pages": 1,
    "per_page": data_curator_runs.PER_PAGE,
    "overview": {
        "total": 0,
        "completed": 0,
        "cancelled": 0,
        "failed": 0,
        "queued": 0,
        "running": 0,
        "by_status": [],
    },
}


def _render(request: Request, **extra: Any) -> HTMLResponse:
    """统一出口：模板 + 公共上下文（app_name / nav_items / csrf_token / tz_name）。"""
    templates = request.app.state.templates
    factory = getattr(request.app.state, "context", None)
    context: dict[str, Any] = factory(request) if callable(factory) else {"request": request}
    context.update(extra)
    return templates.TemplateResponse(request, "curator_runs.html", context)


def _page_number(raw: Any) -> int:
    """?page= 只接受正整数；空串、负数、乱码一律回到第 1 页（不 500）。"""
    try:
        return max(1, int(str(raw).strip() or "1"))
    except (TypeError, ValueError):
        return 1


@router.get("/curator-runs", response_class=HTMLResponse)
def curator_runs_list(request: Request, page: str = "1", status: str = "") -> HTMLResponse:
    """运行列表：一页 20 条，created_at 倒序；越界页码由数据层夹到有效区间。"""
    cfg = request.app.state.cfg
    error = ""
    try:
        listing = data_curator_runs.list_runs(cfg, page=_page_number(page), status=status)
    except AdminDataError as exc:                 # 库还没建/坏了：页面照样打开并说清楚
        listing = dict(EMPTY_LISTING)
        error = str(exc)
    return _render(request, mode="list", listing=listing, detail=None, error=error)


@router.get("/curator-runs/{run_id}", response_class=HTMLResponse)
def curator_runs_detail(request: Request, run_id: str, status: str = "", page: str = "1") -> HTMLResponse:
    """运行详情：一次主查询 + 三次 JSON 解析；run_id 不存在 → 404。"""
    cfg = request.app.state.cfg
    try:
        detail = data_curator_runs.run_detail(cfg, run_id)
    except AdminDataError as exc:
        return _render(request, mode="detail", listing=dict(EMPTY_LISTING), detail=None, error=str(exc))
    if detail is None:
        raise HTTPException(status_code=404, detail="curator run 不存在：run_id=" + run_id)
    return _render(request, mode="detail", listing=dict(EMPTY_LISTING), detail=detail, error="",
                   origin_page=_page_number(page), origin_status=status if status in data_curator_runs.STATUS_LABELS else "")


__all__ = ["EMPTY_LISTING", "router", "curator_runs_detail", "curator_runs_list"]
