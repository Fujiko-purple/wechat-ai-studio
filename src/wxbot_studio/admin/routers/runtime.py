"""Live process events. Reading or reconnecting must never create an event."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from ...core import events
from .. import data_ops

router = APIRouter()
HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}
# Explicit operation names only. Never log a URL, headers, search terms or form data.
_ACTIONS = {
    "/api/cases/save": ("检索实验", "保存人工复测题"),
    "/api/cases/archive": ("检索实验", "归档复测题"),
    "/api/views/save": ("知识库", "保存视图版本"),
    "/api/views/archive": ("知识库", "停用视图"),
    "/api/views/preview": ("知识库", "试算视图"),
    "/api/views/map": ("知识地图", "生成知识地图"),
    "/api/govern/preview": ("知识管家", "预览整理范围"),
    "/api/govern/cancel": ("知识管家", "停止整理"),
    "/api/govern/submit": ("知识管家", "提交草案"),
    "/api/assistant/draft": ("账号设置", "保存账号草稿"),
    "/api/assistant/apply": ("账号设置", "应用账号设置"),
    "/api/assistant/preview": ("账号设置", "本地预览人设"),
    "/api/context": ("上下文", "读取本轮上下文"),
    "/api/studio/lookup": ("知识库", "查找本群知识"),
    "/api/studio/overview": ("工作台", "统计本群消息和知识"),
}


class Monitor:
    """Bind authorized application requests, including FastAPI's sync worker threads."""

    def __init__(self, app, log):
        self.app, self.log = app, log

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or path.startswith(("/static/", "/api/logs/stream")):
            return await self.app(scope, receive, send)
        started = time.monotonic()
        correlated = path in (
            "/api/logs/check",
            "/api/cases/run",
            "/ops",
            "/api/studio/experiment",
            "/api/assistant/trial",
        )
        with events.bind(
            self.log, operation=events.operation() if correlated else None
        ):

            async def track(message):
                if message["type"] == "http.response.start":
                    status = message["status"]
                    action = _ACTIONS.get(path)
                    if action or status >= 400:
                        source, title = action or ("管理台", "处理请求")
                        events.emit(
                            source,
                            title + ("未完成" if status >= 400 else "完成"),
                            level="ERROR"
                            if status >= 500
                            else "WARNING"
                            if status >= 400
                            else "INFO",
                            metrics={"HTTP": status, "耗时": events.elapsed(started)},
                        )
                await send(message)

            try:
                await self.app(scope, receive, track)
            except Exception:
                events.emit("管理台", "请求处理异常，详情请在本机检查。", level="ERROR")
                raise


@router.get("/logs", response_class=HTMLResponse)
def terminal(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(
        request,
        "runtime.html",
        state.context(request, runtime=True),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/logs")
def tail(request: Request, limit: int = 200):
    log = request.app.state.runtime
    return JSONResponse(dict(log.read(limit=limit), pid=os.getpid()), headers=HEADERS)


def _cursor(value):
    if not value:
        return None
    if not re.fullmatch(r"[a-f0-9]{16}:[0-9]{1,16}", value):
        raise ValueError("无效的日志位置")
    instance, seq = value.split(":")
    return instance, int(seq)


async def stream_frames(request, log, cursor, *, interval=0.25, ping=12, stopping=None):
    """Replay after the last acknowledged sequence. No listeners or queues to leak."""
    yield "retry: 2000\n\n"
    first = True
    last = time.monotonic()
    while not (stopping and stopping()) and not await request.is_disconnected():
        data = log.read(cursor, limit=200 if first else 100)
        if first or data["items"] or data["reset"]:
            data["pid"] = os.getpid()
            cursor = _cursor(data["cursor"])
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            yield f"id: {data['cursor']}\ndata: {body}\n\n"
            last = time.monotonic()
            first = False
        elif time.monotonic() - last >= ping:
            yield "event: heartbeat\ndata: {}\n\n"
            last = time.monotonic()
        await asyncio.sleep(0 if data["more"] else interval)


@router.get("/api/logs/stream")
async def subscribe(request: Request, after: str = ""):
    try:
        cursor = _cursor(request.headers.get("last-event-id") or after)
    except ValueError:
        return JSONResponse({"error": "无效的日志位置"}, status_code=400)
    return StreamingResponse(
        stream_frames(
            request,
            request.app.state.runtime,
            cursor,
            stopping=request.app.state.is_stopping,
        ),
        media_type="text/event-stream",
        headers=HEADERS,
    )


@router.post("/api/logs/check")
def check(request: Request):
    state = request.app.state
    if not state.inspection_lock.acquire(blocking=False):
        return JSONResponse({"error": "本机巡检正在运行。"}, status_code=409)
    try:
        result = data_ops.checks(state.cfg, use_cache=False, copy_fts=True)
        return {
            k: result[k]
            for k in (
                "ok",
                "duration_ms",
                "error_count",
                "warning_count",
                "verified_fts",
            )
        }
    except Exception:
        events.emit("巡检", "未能完成本机检查，请核对运行状态。", level="ERROR")
        return JSONResponse({"error": "未能完成本机检查。"}, status_code=503)
    finally:
        state.inspection_lock.release()
