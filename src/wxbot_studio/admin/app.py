"""admin.app · 管理台应用装配与本地访问保护。

以群工作区、知识管理和系统三个分组装配页面。

职责：
- 装配 FastAPI 应用：Jinja2 服务端渲染 + 静态资源 + 路由注册
- 挂上 security.SecurityGate（Host / Origin / access_token / CSRF + 安全响应头）
- 提供首页（真实计数）与 /api/health；非 loopback 时提供 /unlock 登录页
- 按 NAV 表按需挂载 `admin.routers.<名字>`：模块里定义 `router` 就自动出现，
  未装配的功能不显示入口

不做：
- 不允许路由函数直接拼接业务 SQL（§2.3-5）：查询写在 admin/data*.py
- 不开放任意文件读写、目录浏览或任意路径导出（§14.3）
- 不接受 URL query 传递 access_token（§14.2-5）
- 不在本文件做业务写操作（写一律走 W7 的 proposals/audit 链路）

契约：母文档 §14；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

import hashlib
import importlib
import os
from threading import Lock
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from ..core import events
from ..core.config import Config, load_config
from . import data, offline
from .examples import ExampleAssets, enabled as examples_enabled
from .routers.runtime import Monitor
from .security import (
    AdminSecurityError,
    AdminSecurityPolicy,
    SecurityGate,
    assert_loopback_bind,
)

TEMPLATE_DIR = Path(__file__).with_name("templates")
STATIC_DIR = Path(__file__).with_name("static")

# 模块只注册一次。工作区的三个子视图使用同一条 /studio 路由。
NAV: tuple[tuple[str, str, str, str | None], ...] = (
    ("studio", "工作台", "/studio", "studio"),
    ("rooms", "群聊管理", "/rooms", "rooms"),
    ("govern", "知识管家", "/govern", "govern"),
    ("views", "知识库", "/views", "views"),
    ("open_records", "字段与记录", "/records", "records"),
    ("reorganize", "知识重组", "/reorganize", "reorg"),
    ("wiki", "全库检索", "/wiki", "wiki"),
    ("originals", "原始资料", "/originals", "originals"),
    ("bookshelf", "长文阅读", "/bookshelf", "bookshelf"),
    ("lineage", "来源追溯", "/lineage", "lineage"),
    ("curator_runs", "整理记录", "/curator-runs", "curator_runs"),
    ("inbox", "待审核", "/inbox", "inbox"),
    ("logs", "运行日志", "/logs", "runtime"),
    ("usage", "用量统计", "/usage", "activity"),
    ("traces", "调用追踪", "/traces", "traces"),
    ("internal", "内部功能", "/internal", "internal"),
    ("assistant", "人设与提示词", "/assistant", "assistant"),
    ("media", "图片与表情", "/media", "media"),
    ("dashboard", "全库概览", "/", None),
    ("ops", "运行状态", "/ops", "ops"),
)
NAV_GROUPS = {
    "studio": "群工作区", "rooms": "群工作区", "govern": "群工作区",
    "views": "知识管理", "open_records": "知识管理", "reorganize": "知识管理", "wiki": "知识管理", "originals": "知识管理", "bookshelf": "知识管理", "lineage": "知识管理",
    "curator_runs": "知识管理", "inbox": "知识管理",
    "assistant": "机器人设置", "media": "机器人设置",
    "logs": "运行与分析", "usage": "运行与分析", "traces": "运行与分析",
    "internal": "运行与分析",
    "dashboard": "系统", "ops": "系统",
}


def _make_filters(tz: ZoneInfo) -> dict[str, Any]:
    """模板里用得上的小过滤器；不引第三方、不在模板里写逻辑。"""

    def ts(value: Any) -> str:
        """UTC ISO 时间 -> 本地「月-日 时:分」；解析不了就原样返回。"""
        if not value:
            return "—"
        text = str(value).strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(tz).strftime("%m-%d %H:%M")

    def num(value: Any) -> str:
        """整数加千分位；None 显示为破折号。"""
        if value is None:
            return "—"
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return str(value)

    def short(value: Any, limit: int = 40) -> str:
        text = "" if value is None else str(value)
        return text if len(text) <= limit else text[: limit - 1] + "…"

    return {"ts": ts, "num": num, "short": short}


def _register_routers(app: FastAPI) -> set[str]:
    """按 NAV 表挂载已经实现的路由模块，返回「已就绪」的键集合。"""
    ready: set[str] = set()
    errors: list[str] = []
    registered: set[str] = set()
    for key, _label, _path, module_name in NAV:
        if module_name is None:
            ready.add(key)
            continue
        try:
            module = importlib.import_module("wxbot_studio.admin.routers." + module_name)
        except Exception as exc:                     # 单页导入失败不该拖垮整个管理台
            errors.append(module_name + ": " + type(exc).__name__ + ": " + str(exc)[:160])
            continue
        router = getattr(module, "router", None)
        if router is None:
            continue                                 # 还没实现，导航里显示为灰项
        if module_name not in registered:
            app.include_router(router)
            registered.add(module_name)
        ready.add(key)
    app.state.router_errors = errors
    return ready


def create_app(
    cfg: Config | None = None,
    *,
    policy: AdminSecurityPolicy | None = None,
    offline_govern: bool = False,
) -> FastAPI:
    """装配管理台。配置不成立时抛 AdminSecurityError（宁可起不来，也不要裸奔）。"""
    if offline_govern:
        if cfg is None:
            raise AdminSecurityError("请显式指定离线治理副本配置。")
        cfg = offline.isolate(cfg)
    cfg = cfg or load_config()
    policy = policy or AdminSecurityPolicy.from_config(cfg)
    assert_loopback_bind(policy)
    if offline_govern:
        offline.check_bind(policy.bind_host)

    tz_name = str(cfg.get("app.timezone", "Asia/Shanghai") or "Asia/Shanghai")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters.update(_make_filters(tz))
    # 页面共享样式和导航脚本。一起换版，避免浏览器绑定过期的交互。
    revision = hashlib.sha256()
    for asset in sorted(STATIC_DIR.glob("*")):
        if asset.is_file() and asset.suffix in {".js", ".css", ".svg", ".json"}:
            revision.update(asset.name.encode())
            revision.update(asset.read_bytes())
    templates.env.globals["asset_version"] = revision.hexdigest()[:12]

    app = FastAPI(
        title="wxbot-studio 管理台",
        dependencies=[Depends(offline.guard)] if offline_govern else None,
        docs_url=None,          # 不暴露 OpenAPI 文档：本地单人管理台用不上，少一个面
        redoc_url=None,
        openapi_url=None,
    )
    app.state.offline_govern = offline_govern
    app.state.archive_source = None
    if offline_govern and cfg.get("archive_sync.enabled") is True:
        from .archive_source import SourceSession, router as archive_router
        app.state.archive_source = SourceSession(cfg)
        app.include_router(archive_router)
    app.state.is_stopping = lambda: False
    app.state.runtime = events.RuntimeLog(cfg)
    from ..runtime.observe import Controller
    app.state.rehearsal = Controller(cfg, app.state.runtime)
    from ..runtime.calendar_service import Calendar
    app.state.calendar = Calendar(cfg, app.state.runtime)
    from ..runtime.memo_calendar import Calendar as MemoCalendar
    app.state.memo_calendar = MemoCalendar(cfg, app.state.runtime)
    from ..runtime.media_calendar import Calendar as MediaCalendar
    app.state.media_calendar = MediaCalendar(cfg, app.state.runtime)
    from ..runtime.channels import Controller as ChannelController
    app.state.channels = ChannelController(cfg, app.state.runtime)
    from ..runtime.memory_worker import MemoryWorker
    app.state.memory_worker = MemoryWorker(cfg, app.state.runtime)
    app.state.inspection_lock = Lock()
    app.state.room_sync_lock = Lock()
    app.state.cfg = cfg
    app.state.policy = policy
    app.state.templates = templates
    app.state.nav_ready = frozenset()

    def context(request: Request, **extra: Any) -> dict[str, Any]:
        """每个模板都需要的公共上下文。"""
        return {
            "request": request,
            "app_name": str(cfg.get("app.name", "wxbot-studio")),
            "nav_items": [
                {
                    "key": key,
                    "label": label,
                    "href": path,
                    "ready": key in app.state.nav_ready,
                    "group": NAV_GROUPS.get(key, ""),
                    "active": request.url.path == path
                    or (path != "/" and request.url.path.startswith(path + "/"))
                    or (key=="rooms" and request.url.path in ("/rehearsal","/channels")),
                }
                for key, label, path, _module in NAV
                if not offline_govern or key not in offline.HIDDEN_NAV
            ],
            "offline_govern": offline_govern,
            "archive_sync_enabled": app.state.archive_source is not None,
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "environment": str(cfg.get("app.environment", "local")),
            "show_examples": examples_enabled(cfg),
            "tz_name": tz_name,
            "case_support": "studio" in app.state.nav_ready,
            "live_console": "logs" in app.state.nav_ready,
            **extra,
        }

    app.state.context = context

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        """首页：把「这份知识库现在是什么样」用真实计数摆出来。"""
        try:
            snapshot = data.dashboard(cfg)
            world, index = snapshot["world"], snapshot["index"]
            events.emit("管理台", "全库概览统计完成", level="INFO" if world["ok"] and index["ok"] else "WARNING",
                        metrics={"消息": world.get("messages"), "知识切片": index.get("chunks"),
                                 "待同步": snapshot["lag"].get("lag")})
            error = ""
        except Exception as exc:                     # 页面必须能打开，错误如实显示
            snapshot = {}
            error = type(exc).__name__ + ": " + str(exc)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            context(request, snapshot=snapshot, error=error, policy=policy.describe()),
        )

    @app.get("/api/health")
    async def health(request: Request) -> JSONResponse:
        """给运维脚本与测试用的健康探针。不含任何凭据。"""
        try:
            snapshot = data.dashboard(cfg)
            ok = bool(snapshot.get("world", {}).get("ok")) and bool(
                snapshot.get("index", {}).get("ok")
            )
            detail: Mapping[str, Any] = {
                "world": snapshot.get("world", {}).get("ok"),
                "index": snapshot.get("index", {}).get("ok"),
                "lag": snapshot.get("lag", {}).get("lag"),
            }
        except Exception as exc:
            ok, detail = False, {"error": type(exc).__name__ + ": " + str(exc)}
        return JSONResponse(
            {
                "status": "ok" if ok else "degraded",
                "service": "admin",
                "security": policy.describe(),
                "datastores": detail,
            },
            status_code=200 if ok else 503,
        )

    @app.get("/unlock", response_class=HTMLResponse)
    async def unlock_page(request: Request) -> HTMLResponse:
        """非 loopback 监听时的登录页：令牌只从表单体进来，不进 URL。"""
        return templates.TemplateResponse(
            request,
            "unlock.html",
            context(request, required=policy.requires_token, error=""),
        )

    @app.post("/unlock")
    async def unlock_submit(request: Request) -> Any:
        form = await request.form()
        presented = str(form.get("access_token", "") or "")
        if not policy.token_matches(presented):
            return templates.TemplateResponse(
                request,
                "unlock.html",
                context(request, required=policy.requires_token, error="令牌不正确，请重新输入"),
                status_code=403,
            )
        response = RedirectResponse("/studio", status_code=303)
        response.set_cookie(
            policy.token_cookie,
            presented,
            path="/",
            httponly=True,
            samesite="strict",
            max_age=8 * 3600,
        )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Any:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail, "status": exc.status_code}, status_code=exc.status_code)
        return templates.TemplateResponse(
            request,
            "error.html",
            context(request, status=exc.status_code, message=str(exc.detail)),
            status_code=exc.status_code,
        )

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.state.nav_ready = frozenset(_register_routers(app))
    if offline_govern:
        app.state.nav_ready = app.state.nav_ready - offline.HIDDEN_NAV
        app.state.runtime.write("管理台", "离线治理模式，机器人接入、投递和自动任务均已停用。")
        if app.state.archive_source:
            app.state.runtime.write("管理台", "群聊管理已开放按群只读同步，未启动自动接收。")
    app.add_middleware(ExampleAssets, show_examples=examples_enabled(cfg))
    app.add_middleware(Monitor, log=app.state.runtime)
    app.add_middleware(SecurityGate, policy=policy)
    app.state.runtime.write("管理台", "Studio 管理台已就绪", metrics={"进程": os.getpid(), "端口": policy.port})
    app.state.runtime.write(
        "管理台", "功能模块装配完成" if not app.state.router_errors else "部分模块加载失败",
        level="WARNING" if app.state.router_errors else "INFO",
        metrics={"已就绪": len(app.state.nav_ready), "异常": len(app.state.router_errors)},
    )
    app.state.runtime.write(
        "模型", "本机试验通道已配置" if os.environ.get("STUDIO_EVAL_KEY") else "未启用模型试验通道，本地检索和巡检可用",
    )
    return app


def _close_backgrounds(app: FastAPI) -> list[Exception]:
    """关闭并 join 所有后台；单个 close 失败不跳过其余后台，返回首个错误供无主异常时上报。"""
    errors: list[Exception] = []
    for name in (
        "memory_worker", "channels", "media_calendar", "memo_calendar", "calendar", "rehearsal",
        "archive_source",
    ):
        target = getattr(app.state, name, None)
        closer = getattr(target, "close", None)
        if not callable(closer):
            continue
        try:
            closer()
        except Exception as exc:
            errors.append(exc)
    return errors


def serve(app: FastAPI, *, host: str, port: int, access_log: bool = False) -> None:
    """Let infinite subscribers finish when the foreground Studio server shuts down."""
    import uvicorn

    if app.state.offline_govern:
        offline.check_bind(host)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=access_log))
    app.state.is_stopping = lambda: server.should_exit
    primary: BaseException | None = None
    try:
        if not app.state.offline_govern:
            app.state.calendar.start()
            app.state.memo_calendar.start()
            app.state.media_calendar.start()
            app.state.channels.start()
            app.state.memory_worker.start()
        server.run()
    except BaseException as exc:
        primary = exc
        raise
    finally:
        close_errors = _close_backgrounds(app)
        app.state.is_stopping = lambda: False
        if primary is None and close_errors:
            raise close_errors[0]


__all__ = [
    "serve",
    "NAV",
    "STATIC_DIR",
    "TEMPLATE_DIR",
    "AdminSecurityError",
    "create_app",
]
