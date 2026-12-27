"""admin.routers.lineage · 血缘路由（`/lineage` 台账总览 + `/lineage/{object_id}` 版本时间线）。

状态：W8 实现（w8-lineage）。

职责：
- `GET /lineage`：`migration_map` 按 status 计数 + 按 category 分组计数（note 里的
  `category:X` / `manual_review:X`）+「有证据 / 无证据」两个数字（`object_sources` 覆盖了多少对象）
- `GET /lineage/{object_id}`：`audit_logs` 时间线（含 before/after 快照折叠）+ 指向该对象的
  `migration_map` 行（note 全文，里面有血缘箭头）+ 该对象的 `object_sources`（指向哪几条群消息）

不做：
- **不写 audit_logs**：本页只读；审计只由 `ontology.approval` 在审批事务里写（governance.md §3.2/§4）
- 本文件不出现 SQL：查询一律走 `admin/data_lineage.py` 的参数化函数
- 不做鉴权：Host/Origin/CSRF 由 `admin/security.py` 的全局中间件负责
- 不做 422：路径参数自己宽松解析，坏输入转 404（页面永不白屏）

契约：母文档 §14.1；docs/contracts/governance.md §4；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from ..data import AdminDataError
from ..data_lineage import lineage_object, lineage_overview

router = APIRouter()


def _as_int(value: Any) -> int | None:
    """宽松解析整数：解析不了返回 None（页面转 404，而不是 422 打断）。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _render(request: Request, **extra: Any) -> HTMLResponse:
    """统一出口：模板 + 公共上下文（app_name/nav_items/csrf_token/tz_name）。"""
    templates = request.app.state.templates
    context = request.app.state.context
    return templates.TemplateResponse(request, "lineage.html", context(request, **extra))


@router.get("/lineage", response_class=HTMLResponse)
async def lineage_list(request: Request, evidence: str = "", page: str = "1") -> HTMLResponse:
    """治理台账总览：迁移状态、分类分布、证据覆盖率。"""
    snapshot: dict[str, Any] = {}
    error = ""
    try:
        evidence = evidence if evidence in ("with", "without") else ""
        snapshot = lineage_overview(request.app.state.cfg, evidence=evidence, page=_as_int(page) or 1)
    except AdminDataError as exc:                     # 库缺失/不可读：页面照开，原因写清
        error = str(exc)
    except Exception as exc:
        error = type(exc).__name__ + ": " + str(exc)
    return _render(request, mode="list", snapshot=snapshot, evidence=evidence, error=error)


@router.get("/lineage/{object_id}", response_class=HTMLResponse)
async def lineage_detail(request: Request, object_id: str) -> HTMLResponse:
    """单个对象的版本时间线。object_id 不存在 → 404（app.py 有统一错误页）。"""
    oid = _as_int(object_id)
    if oid is None:
        raise HTTPException(status_code=404, detail="对象不存在：object_id=" + str(object_id))
    try:
        detail = lineage_object(request.app.state.cfg, oid)
    except AdminDataError as exc:
        return _render(request, mode="detail", snapshot={}, error=str(exc))
    except Exception as exc:
        return _render(request, mode="detail", snapshot={}, error=type(exc).__name__ + ": " + str(exc))
    if detail is None:
        raise HTTPException(status_code=404, detail="对象不存在：object_id=" + str(oid))
    return _render(request, mode="detail", snapshot=detail, error="")


__all__ = ["router"]
