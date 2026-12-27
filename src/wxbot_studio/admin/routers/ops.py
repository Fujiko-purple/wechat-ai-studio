"""admin.routers.ops · 运维页路由（Worker / Outbox 游标 / 索引状态 / 备份状态）。

状态：W6 实现（w6-ops）。

职责：
- GET /ops：四块服务端渲染
  1) 四个只读巡检（本体 / 作用域 / 索引 / outbox 游标），FAIL 用 .tag-failed 与 .callout-error 标出来
  2) Outbox 与 Worker：outbox 最大 seq、index synced_seq、滞后、background_jobs 按状态、未解决死信
  3) 索引状态：index_meta 全部键值 + chunks / embeddings / message_docs 计数
  4) 备份状态：paths.backup_dir 下最近 10 个文件的文件名/大小/修改时间
- POST /ops/refresh：清巡检缓存后 303 回 /ops（CSRF 双提交与 Origin 由 security.SecurityGate 强制，
  本文件不再写任何鉴权）
（刷新按钮的脚本是 static/ops-refresh.js：CSP 是 script-src 「self」，模板里不能写内联 script）

不做：
- 不写库、不写 audit_logs：refresh 只清进程内缓存，没有业务写入（不是 §14.1 的「人工写操作」）
- 不发消息、不动 v3 库、不访问网络
- **不接受任何来自请求的路径参数**（§14.3）：备份目录只取 cfg.path("paths.backup_dir")，
  页面里出现的路径全部来自配置，?dir= 之类的请求参数一律无效
- 不拼业务 SQL：取数全部走 admin/data_ops.py 的参数化函数

契约：母文档 §14.1 / §14.3；docs/adr/ADR-006-admin-zero-build.md §6
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import data_ops

router = APIRouter()

def _clock_label(cfg: Any, iso: str) -> str:
    """巡检时间（UTC ISO）转成本地「月-日 时:分:秒」；解析不了就原样返回。"""
    if not iso:
        return ""
    try:
        parsed = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(str(cfg.get("app.timezone", "Asia/Shanghai") or "Asia/Shanghai"))
    except Exception:
        tz = timezone.utc
    return parsed.astimezone(tz).strftime("%m-%d %H:%M:%S")


@router.get("/ops", response_class=HTMLResponse)
def ops_page(request: Request) -> HTMLResponse:
    """巡检结果、数据占用和备份信息由服务端渲染。"""
    cfg = request.app.state.cfg
    templates = request.app.state.templates
    build_context = request.app.state.context

    page_errors: list[str] = []

    def load(label: str, loader: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        """单块出错只影响这一块：原因摆到页面上，不把整页打成 500。"""
        try:
            return loader(cfg)
        except Exception as exc:
            page_errors.append(label + "：" + type(exc).__name__ + ": " + str(exc)[:160])
            return {}

    checks = load("四个巡检", data_ops.checks)
    outbox = load("Outbox 与 Worker", data_ops.outbox_and_worker)
    index_block = load("索引状态", data_ops.index_status)
    storage = load("数据占用", data_ops.storage_usage)
    backup_block = load("备份状态", data_ops.backups)

    for label, block in (
        ("Outbox 与 Worker", outbox),
        ("索引状态", index_block),
        ("备份状态", backup_block),
    ):
        if block.get("error"):
            page_errors.append(label + "：" + str(block["error"]))

    return templates.TemplateResponse(
        request,
        "ops.html",
        build_context(
            request,
            checks=checks,
            outbox=outbox,
            index=index_block,
            backups=backup_block,
            storage=storage,
            page_errors=page_errors,
            refreshed=request.query_params.get("refreshed") == "1",
            checked_label=_clock_label(cfg, str(checks.get("checked_at") or "")),
        ),
    )


@router.post("/ops/refresh")
async def ops_refresh() -> RedirectResponse:
    """清空巡检缓存后 303 回 /ops。不写库、不写 audit_logs——它只是让下一次 GET 重跑巡检。"""
    data_ops.clear_cache()
    return RedirectResponse("/ops?refreshed=1", status_code=303)


__all__ = ["router", "ops_page", "ops_refresh"]
