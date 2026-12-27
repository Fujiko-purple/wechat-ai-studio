"""长文阅读器与历史链接。集合展示由 /views 的统一渲染器负责。

旧的筛选书签沿用管理员全库检索，正文按章节归属和版本核对。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..data import AdminDataError
from ..data_bookshelf import locate_passage, work_detail

router = APIRouter()


def _as_int(value: Any) -> int | None:
    """宽松解析整数：解析不了返回 None（页面转 404/默认值，而不是 422 打断）。"""
    try:
        number = int(str(value).strip())
        return number if 0 < number < 2**63 else None
    except (TypeError, ValueError):
        return None


def _render(request: Request, **extra: Any) -> HTMLResponse:
    """统一出口：模板 + 公共上下文（app_name/nav_items/csrf_token/tz_name）。"""
    templates = request.app.state.templates
    context = request.app.state.context
    return templates.TemplateResponse(request, "bookshelf.html", context(request, **extra),
                                      headers={"Cache-Control": "no-store"})


@router.get("/bookshelf", response_class=HTMLResponse)
def legacy_collection(request: Request):
    """普通入口进入可编辑视图，带老筛选参数的书签在全库检索中打开。"""
    if any(request.query_params.get(name) for name in ("q", "type", "section")):
        from .wiki import _show_list
        params = request.query_params
        return _show_list(request, dict(kind="work", q=params.get("q",""),
                         category=params.get("type",""), section=params.get("section","")))
    return RedirectResponse("/views?view=works", status_code=303)


@router.get("/bookshelf/{object_id}", response_class=HTMLResponse)
async def bookshelf_detail(
    request: Request,
    object_id: str,
    chapter: str = Query("", description="要展开正文的章节 object_id"),
    page: str = Query("", description="正文分段页码，从 1 开始"),
) -> HTMLResponse:
    """单部作品详情。作品不存在或不是 work → 404（app.py 有统一错误页）。"""
    oid = _as_int(object_id)
    if oid is None:
        raise HTTPException(status_code=404, detail="作品不存在：object_id=" + str(object_id))

    chapter_id: int | None = None
    raw_chapter = (chapter or "").strip()
    if raw_chapter:
        chapter_id = _as_int(raw_chapter)
        if chapter_id is None:
            raise HTTPException(status_code=404, detail="章节不存在：chapter=" + raw_chapter)

    page_no = min(_as_int(page) or 1, 2**31)
    if page_no < 1:
        page_no = 1

    try:
        detail = work_detail(
            request.app.state.cfg, oid, chapter_id=chapter_id, page=page_no
        )
    except AdminDataError as exc:
        return _render(request, mode="detail", snapshot={}, error=str(exc), chapter_id=None, page=1)
    except Exception as exc:
        return _render(
            request,
            mode="detail",
            snapshot={},
            error=type(exc).__name__ + ": " + str(exc),
            chapter_id=None,
            page=1,
        )

    if detail is None:
        raise HTTPException(status_code=404, detail="作品不存在：object_id=" + str(oid))
    if chapter_id is not None and detail.get("chapter") is None:
        raise HTTPException(
            status_code=404,
            detail="章节 " + str(chapter_id) + " 不存在，或不属于作品 " + str(oid),
        )

    shown = detail.get("chapter") or {}
    return _render(
        request,
        mode="detail",
        snapshot=detail,
        passage=locate_passage(shown, *(_as_int(request.query_params.get(k))
                                       for k in ("position", "length", "version"))),
        error="",
        chapter_id=detail.get("chapter_id"),
        page=int(shown.get("page") or 1),
    )


__all__ = ["router"]
