"""Business events and per-model accounting share filters and a single projection."""

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manifest import Problem
from ..data import AdminDataError
from ..data_activity import activity
from ..data_context import inspect
from ..data_studio import StudioError
from ..examples import require as require_examples

router = APIRouter()


@router.get("/logs/history", response_class=HTMLResponse)
@router.get("/usage", response_class=HTMLResponse)
def page(request: Request):
    state = request.app.state
    context = state.context(request, activity=True, usage=request.url.path == "/usage")
    return state.templates.TemplateResponse(
        request, "activity.html", context, headers={"Cache-Control": "no-store"}
    )


@router.get("/examples/context", response_class=HTMLResponse)
def example(request: Request):
    """Fixed fictional example only. No live account, model invocation or lookup by a sample id."""
    state = request.app.state
    require_examples(state.cfg)
    return state.templates.TemplateResponse(
        request,
        "context.html",
        state.context(request, context_view=True, example=True, trace_id=""),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/context/{trace_id}", response_class=HTMLResponse)
def context(request: Request, trace_id: str):
    state = request.app.state
    return state.templates.TemplateResponse(
        request,
        "context.html",
        state.context(request, context_view=True, trace_id=trace_id),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/context")
def context_api(request: Request, payload: dict):
    return _response(inspect, request, payload)


@router.post("/api/activity")
def api(request: Request, payload: dict):
    return _response(activity, request, payload)


def _response(read, request, payload):
    status = 200
    try:
        body = read(request.app.state.cfg, payload)
    except (StudioError, Problem) as exc:
        body, status = {"error": str(exc)}, exc.status
    except (sqlite3.Error, AdminDataError, ValueError, OSError):
        body, status = {"error": "暂时无法读取工作记录。请核对本机数据库。"}, 503
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})
