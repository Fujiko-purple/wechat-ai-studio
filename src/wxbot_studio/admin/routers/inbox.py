"""admin.routers.inbox · 收件箱路由（待审提案 / 详情 / 批准 / 拒绝 / 批量批准）。

状态：W8 实现（w8-inbox）。这是管理台唯一会**写业务数据**的页面。

职责：
- `GET /inbox`：待审 + 冲突提案列表（?page=，每页 20）；冲突行标红并写「基于 vN，当前 vM」
- `GET /inbox/{proposal_id}`：单条详情 —— 头信息 + payload 中文表格 + 证据（含消息时间/发言人）+ 冲突提示
- `POST /inbox/{proposal_id}/approve`：走 `ontology.approval.approve`（可写连接），303 回 /inbox
- `POST /inbox/{proposal_id}/reject`：走 `ontology.approval.reject`
- `POST /inbox/approve`：批量，走 `ontology.approval.approve_many`（每条独立事务，逐条返回）

不做：
- 不自己开事务、不自己写 audit_logs：一切落地 + 审计 + outbox + 提案状态由 `ontology.approval` 的原子事务负责
- 不拼业务 SQL：查询全部走 `admin/data_inbox.py`；写操作的 scope 集合也只从库里查（`all_scope_ids`）
- 不做鉴权：Host / Origin / CSRF 双提交由 `admin/security.py` 的中间件强制，本文件不重复实现
- 不做 422：路径参数自己宽松解析，坏输入转 404 或重定向（页面永不白屏）

契约：母文档 §14.1 / §9.4；docs/contracts/governance.md §3；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ...curator import reorg_index
from ...ontology import approval, archival, draft_policy, repo, reorganization as rz
from ...search import approved_sync
from ...storage import db
from .. import data_inbox
from ...core import events
from ..data import AdminDataError, db_path

router = APIRouter()

#: 批量一次最多处理多少条（防一次点选把整库翻一遍；超出部分明确告诉用户没做）。
MAX_BATCH = 200

#: 审批结果 outcome -> 页面横幅。语气按「人点了按钮之后到底发生了什么」写。
FLASH_TITLES: dict[str, str] = {
    "success": "已落地",
    "conflict": "版本冲突",
    "rejected": "已拒绝",
    "failed": "没落地",
}

#: 失败码 -> 中文解释（契约 §3.5 的闭集 + 两个本页自造的 IO 码）。
FAILED_TEXT: dict[str, str] = {
    "not_pending": "这条提案已经不是待审状态（可能刚被处理过），没有再动它",
    "not_found": "找不到这条提案，或目标对象已不存在",
    "scope_denied": "目标作用域不在当前管理范围，提案保持 pending",
    "schema_invalid": "payload 没通过服务端字段校验，提案保持 pending（修正后可再批）",
    "payload_action_mismatch": "payload 的形状与动作类型不匹配，提案保持 pending",
    "version_conflict": "版本冲突，已标记 conflict，对象未改动",
    "apply_failed": "落地时出错，事务已回滚，提案保持 pending",
    "db_missing": "世界库不存在，写操作没有执行（先跑 python tools/init_db.py）",
    "db_error": "打不开世界库，写操作没有执行",
    "no_selection": "没有选中任何提案",
    "template_retired": "字段模板已停用，不能直接发布；请使用恢复/回退",
    "template_version_unknown": "绑定的字段模板版本不存在",
    "record_scope_must_be_group": "通用记录只能写入群范围",
    "object_ref_scope_denied": "记录引用了当前账号/群不可见的对象",
    "object_ref_archived": "记录不能引用已归档对象",
}

#: 默认审批备注（会写进 proposals.review_note 与 audit_logs.actor_id 之外的上下文）。
APPROVE_NOTE = "管理台收件箱：人工批准"
REJECT_NOTE = "管理台收件箱：人工拒绝"
BATCH_NOTE = "管理台收件箱：批量批准"


def _as_int(value: Any) -> int | None:
    """宽松解析整数：解析不了返回 None（页面转 404/默认值，而不是 422）。"""
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _render(request: Request, **extra: Any) -> HTMLResponse:
    """统一出口：模板 + 公共上下文（app_name/nav_items/csrf_token/tz_name）。"""
    templates = request.app.state.templates
    context = request.app.state.context
    return templates.TemplateResponse(request, "inbox.html", context(request, **extra))


def failed_text(code: str) -> str:
    """失败码 -> 中文解释；未知码给「落地失败：<code>」，不吞掉真实原因。"""
    key = str(code or "")
    if key in FAILED_TEXT:
        return FAILED_TEXT[key]
    return "落地失败：" + (key or "unknown")


def flash(result: str, code: str = "", object_id: Any = None, message: str = "") -> dict[str, Any]:
    """把一次写操作的结果翻成页面横幅（模板只渲染，不再做判断）。"""
    outcome = str(result or "")
    oid = _as_int(object_id)
    if outcome == "success":
        return {
            "kind": "success",
            "title": FLASH_TITLES["success"],
            "detail": ("对象 #" + str(oid)) if oid is not None else "对象已写入世界库",
            "code": "",
        }
    if outcome == "rejected":
        return {
            "kind": "info",
            "title": FLASH_TITLES["rejected"],
            "detail": "提案已标记 rejected（只改状态，业务对象未改动）",
            "code": "",
        }
    if outcome == "conflict":
        return {
            "kind": "error",
            "title": FLASH_TITLES["conflict"],
            "detail": "版本冲突，已标记 conflict，对象未改动",
            "code": "version_conflict",
        }
    detail = failed_text(str(code or ""))
    if message:
        detail = detail + "（" + str(message)[:200] + "）"
    return {
        "kind": "error",
        "title": FLASH_TITLES["failed"],
        "detail": detail,
        "code": str(code or ""),
    }


def _summary_label(outcome: str, code: str, object_id: Any) -> str:
    """逐条结果的一行人话（批量结果列表用）。"""
    oid = _as_int(object_id)
    if outcome == "success":
        return "已落地，对象 #" + str(oid) if oid is not None else "已落地"
    if outcome == "conflict":
        return "版本冲突，已标记 conflict，对象未改动"
    if outcome == "rejected":
        return "已拒绝"
    return failed_text(code)


class ApprovalOutcome:
    """路由层用的归一结果（不把 ApprovalResult 的类型泄漏给模板与 JS）。"""

    __slots__ = ("outcome", "code", "message", "object_id", "detail")

    def __init__(self, outcome: str, code: str = "", message: str = "", object_id: Any = None, detail: Any = None):
        self.outcome = outcome
        self.code = code
        self.message = message
        self.object_id = _as_int(object_id)
        self.detail = dict(detail or {})

    def as_dict(self) -> dict[str, Any]:
        out = {
            "outcome": self.outcome,
            "code": self.code,
            "message": self.message,
            "object_id": self.object_id,
            "detail": self.detail,
            "text": _summary_label(self.outcome, self.code, self.object_id),
        }
        if _is_reorg_detail(self.detail):
            sync = self.detail.get("sync") or {}
            status = str(sync.get("status") or "pending")
            out.update({
                "changeset_id": _as_int(self.detail.get("changeset_id")),
                "action_type": str(self.detail.get("action_type") or ""),
                "sync": sync,
                "sync_status": status,
                "sync_ok": status == "synced",
            })
            out["text"] = ("已应用，检索已同步" if status == "synced"
                           else "已应用，索引同步失败，可重试" if status in ("failed", "stale")
                           else "已应用，等待索引同步")
        return out


def _normalise(result: Any) -> ApprovalOutcome:
    """`approval.ApprovalResult` -> 路由层结果；任何缺字段都按 failed 处理。"""
    return ApprovalOutcome(
        str(getattr(result, "outcome", "failed") or "failed"),
        str(getattr(result, "code", "") or ""),
        str(getattr(result, "message", "") or ""),
        getattr(result, "object_id", None),
        getattr(result, "detail", None),
    )


def _with_world(cfg: Any, work: Callable[[Any, list[int]], Any]) -> Any:
    """用**可写**连接跑审批：approval 自己开事务，这里只负责连接与关闭。"""
    path = db_path(cfg, "paths.world_db")
    if not Path(path).is_file():
        return ApprovalOutcome("failed", "db_missing", "库文件不存在：" + str(path))
    try:
        conn = db.connect(path)
    except Exception as exc:
        return ApprovalOutcome("failed", "db_error", type(exc).__name__ + ": " + str(exc))
    try:
        scope_ids = data_inbox.all_scope_ids(conn)
        return work(conn, scope_ids)
    except Exception as exc:                     # 连接/查询炸掉：如实说，不假装成功
        return ApprovalOutcome("failed", "apply_failed", type(exc).__name__ + ": " + str(exc))
    finally:
        conn.close()


def _same_file(left: Any, right: Any) -> bool:
    try:
        return os.path.samefile(str(left), str(right))
    except OSError:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(os.path.realpath(str(right)))


def _is_reorg_detail(detail: Any) -> bool:
    return (isinstance(detail, dict) and detail.get("changeset_id") is not None
            and str(detail.get("action_type") or "") in rz.ACTIONS)


def _pending_sync_view(code: str = "worklog_unavailable", message: str = "同步工作库暂不可用；权威库已应用，可稍后重试。") -> dict[str, Any]:
    return {
        "status": "pending", "stored_status": "pending", "label": "等待同步", "attempts": 0,
        "started_at": None, "finished_at": None, "updated_at": None,
        "error": {"code": code, "message": message}, "result": None,
        "in_sync": None, "index_checked": False, "index_available": None,
        "worklog_available": False, "retryable": True,
    }


def _auto_sync_reorg(cfg: Any, world: Any, outcome: ApprovalOutcome) -> None:
    """真实 inbox 审批提交后自动同步派生索引；路径解析/同步失败只降级 sync 状态，不反悔已提交的审批。"""
    if outcome.outcome != "success" or not _is_reorg_detail(outcome.detail):
        return
    index = None
    view: dict[str, Any] | None = None
    csid: int | None = None
    try:
        csid = int(outcome.detail["changeset_id"])
        raw = cfg.path("paths.index_db")
        wp = reorg_index.database_path(world)
        code = message = None
        if raw is None or not Path(raw).is_file():
            code, message = "index_unavailable", "检索索引不存在，请先初始化或重建索引。"
        elif wp and _same_file(wp, raw):
            code, message = "index_not_independent", "知识库与检索索引不能指向同一数据库文件。"
        if code is not None:
            state = reorg_index.mark_sync_failure(world, csid, code=code, message=message)
            view = dict(state["sync"])
        else:
            try:
                index = db.connect(raw)
            except Exception:
                try:
                    state = reorg_index.mark_sync_failure(
                        world, csid, code="index_unavailable",
                        message="检索索引无法打开或已损坏，请重建后重试。",
                    )
                    view = dict(state["sync"])
                except Exception:
                    view = _pending_sync_view("index_unavailable", "检索索引无法打开或已损坏，请重建后重试。")
            if view is None:
                result = reorg_index.sync_changeset(
                    world, index, csid, target_chars=int(cfg.get("index.target_chunk_chars", 450)),
                )
                view = dict(result["sync"])
    except Exception:
        # 从权威库已应用事实 + 独立工作库恢复状态；world 已提交时审批结果保持成功。
        try:
            if csid is not None:
                view = dict(reorg_index.sync_status(world, index, csid)["sync"])
        except Exception:
            view = _pending_sync_view()
    finally:
        if index is not None:
            try:
                index.close()
            except Exception:
                pass
    if view is None:
        view = _pending_sync_view()
    outcome.detail["sync"] = view
    outcome.detail["sync_status"] = view.get("status")
    outcome.detail["sync_ok"] = view.get("status") == "synced"


def _reorg_flash(action_type: str | None = None, sync_status: str = "") -> dict[str, Any]:
    reverted = action_type == rz.REVERT_ACTION
    applied = "补偿撤销已应用" if reverted else "重组已应用"
    status = str(sync_status or "pending")
    if status == "synced":
        return {"kind": "success", "title": applied + "，检索已同步", "code": "",
                "detail": "世界库已生效，普通检索可使用更新后的知识。"}
    if status in ("failed", "stale"):
        return {"kind": "error", "title": applied + "，索引同步失败", "code": status,
                "detail": "权威库已生效；派生索引同步失败，请到知识重组工作区重试同步。"}
    return {"kind": "info", "title": applied + "，等待索引同步", "code": status,
            "detail": "权威库已生效；请稍后刷新同步状态或到知识重组工作区重试同步。"}


def _reorg_unverified_flash(action_type: str | None = None) -> dict[str, Any]:
    """批准事实成立但服务器无法只读确认当前同步状态时：降级待核对，不给成功结论。"""
    applied = "补偿撤销已应用" if action_type == rz.REVERT_ACTION else "重组已应用"
    return {"kind": "info", "title": applied + "，同步状态待核对", "code": "sync_unverified",
            "detail": "已记录本次批准，但暂时无法确认检索索引的当前同步状态，请到知识重组工作区刷新核对。"}


def _live_reorg_sync_status(cfg: Any, proposal_id: int, action_type: str) -> str | None:
    """只读核对：服务器按 proposal_id 取当前变更集，再用真实派生索引计算 sync_status。

    查不到/不匹配/未 applied/读取失败一律返回 None（调用方降级待核对）；
    不信任前端 query，不写 world/index/工作库状态。
    """
    try:
        world_path = db_path(cfg, "paths.world_db")
        if not Path(world_path).is_file():
            return None
        with closing(db.connect(world_path, readonly=True)) as world:
            row = world.execute(
                "SELECT id,action_type,status FROM reorg_changesets "
                "WHERE proposal_id=? ORDER BY id DESC LIMIT 1",
                (int(proposal_id),),
            ).fetchone()
            if row is None:
                return None
            if str(row["action_type"]) != str(action_type) or str(row["status"]) != "applied":
                return None
            try:
                raw_index = cfg.path("paths.index_db")
            except Exception:
                raw_index = None
            index, _problem = reorg_index.open_readonly_index(raw_index, world_path=world_path)
            try:
                result = reorg_index.sync_status(world, index, int(row["id"]))
            finally:
                if index is not None:
                    try:
                        index.close()
                    except Exception:
                        pass
            value = str(result.get("sync_status") or "")
            return value or None
    except Exception:
        return None


async def _json_body(request: Request) -> dict[str, Any]:
    """读 JSON 请求体（JS 走这条路）；不是 JSON 就返回空 dict，绝不让页面 500。"""
    content_type = str(request.headers.get("content-type") or "").lower()
    if "application/json" not in content_type:
        return {}
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def _note(request: Request, default: str) -> str:
    """可选备注：JSON 体里的 `note`，截断到 500 字（与 approval._mark 的口径一致）。"""
    body = await _json_body(request)
    text = str(body.get("note") or "").strip()
    return text[:500] if text else default


def _wants_json(request: Request) -> bool:
    """前端用 AdminUI.api 调用时会带 Accept: application/json。"""
    return "application/json" in str(request.headers.get("accept") or "").lower()


def _redirect_target(outcome: ApprovalOutcome, proposal_id: int | None) -> str:
    """写完之后回哪里：成功回列表；冲突/失败回详情页（那里能看清为什么）。"""
    if outcome.outcome == "success":
        if outcome.detail.get("resource_type") in ("classification", "field_template"):
            return "/inbox/" + str(proposal_id) + "?done=1&result=success&classification=1"
        if _is_reorg_detail(outcome.detail) and proposal_id is not None:
            sync_status = str((outcome.detail.get("sync") or {}).get("status") or "pending")
            return ("/inbox/" + str(proposal_id) + "?done=1&result=success&reorg=1&sync=" + sync_status)
        if outcome.object_id is not None:
            return "/inbox?done=1&result=success&object=" + str(outcome.object_id)
        return "/inbox?done=1&result=success"
    if outcome.outcome == "rejected":
        return "/inbox?done=1&result=rejected"
    if proposal_id is None:
        code = outcome.code or "not_found"
        return "/inbox?done=1&result=failed&code=" + code
    if outcome.outcome == "conflict":
        return "/inbox/" + str(proposal_id) + "?done=1&result=conflict"
    return ("/inbox/" + str(proposal_id) + "?done=1&result=failed&code="
            + (outcome.code or "apply_failed"))


def _finish(request: Request, outcome: ApprovalOutcome, proposal_id: int | None) -> Any:
    """统一收尾：JS 调用给 JSON（带跳转目标），普通请求给 303。"""
    title = {"success":"提案已批准", "rejected":"提案已驳回", "conflict":"提案版本冲突"}.get(outcome.outcome, "提案处理失败")
    classification = outcome.detail.get("resource_type") == "classification"
    template = outcome.detail.get("resource_type") == "field_template"
    if outcome.outcome == "success" and classification:
        operation = outcome.detail.get("operation")
        aid = outcome.detail.get("class_id"); ver = outcome.detail.get("version")
        enabled_text = "本群分类辅助已启用" if outcome.detail.get("enabled") else "本群分类辅助尚未启用，请到知识库分类设置中开启"
        if operation == "merge":
            title = "分类已合并"
            detail = ("目标分类 #" + str(aid) + " · v" + str(ver) + "；来源分类 "
                      + "、".join("#" + str(x) for x in (outcome.detail.get("merged_class_ids") or []))
                      + " 已追加停用版本并保留历史血缘。")
        elif operation == "split":
            title = "分类已拆分"
            new_classes = outcome.detail.get("new_classes") or []
            detail = ("源分类 #" + str(aid) + " · v" + str(ver) + " · "
                      + ("保持启用" if outcome.detail.get("status") == "active" else "已停用")
                      + "；新分类 " + "、".join("#" + str(c.get("class_id")) + " " + str(c.get("name") or "") for c in new_classes)
                      + "；历史与血缘已保留。")
        else:
            title = "分类已停用" if outcome.detail.get("status") == "retired" else "分类已发布"
            detail = "分类 #" + str(aid) + " · v" + str(ver) + " · " + enabled_text
        flash_view = {"kind": "success", "title": title, "code": "", "detail": detail}
    elif outcome.outcome == "success" and template:
        title = "字段模板已停用" if outcome.detail.get("status") == "retired" else "字段模板已发布"
        flash_view = {"kind": "success", "title": title, "code": "",
                      "detail": "字段模板 #" + str(outcome.detail.get("template_id")) + " · v" + str(outcome.detail.get("version"))
                                + "；旧记录继续按绑定版本读取，不会静默更新。"}
    elif outcome.outcome == "success" and _is_reorg_detail(outcome.detail):
        sync_state = outcome.detail.get("sync") or {}
        flash_view = _reorg_flash(outcome.detail.get("action_type"), str(sync_state.get("status") or "pending"))
        title = flash_view["title"]
    else:
        flash_view = flash(outcome.outcome, outcome.code, outcome.object_id, outcome.message)
    events.emit("知识审核", title, level="WARNING" if outcome.outcome == "conflict" else
                "INFO" if outcome.outcome in ("success", "rejected") else "ERROR",
                metrics={"提案":proposal_id, "对象":outcome.object_id})
    target = _redirect_target(outcome, proposal_id)
    if _wants_json(request):
        return JSONResponse(
            {
                "ok": outcome.outcome == "success",
                **outcome.as_dict(),
                "redirect": target,
                "flash": flash_view,
            },
            status_code=200,
        )
    return RedirectResponse(target, status_code=303)


# ── 列表 ──────────────────────────────────────────────────────────────────
@router.get("/inbox", response_class=HTMLResponse)
async def inbox_list(
    request: Request,
    page: str = Query("", description="页码，从 1 开始；越界贴到最后一页"),
    view: str = "open",
    done: str = Query(""),
    result: str = Query(""),
    code: str = Query(""),
    object_id: str = Query("", alias="object"),
    reviewed: str = Query(""),
) -> HTMLResponse:
    """待审提案列表：冲突排前面并标红；空态指路到「管家」页。"""
    snapshot: dict[str, Any] = {}
    error = ""
    try:
        snapshot = data_inbox.inbox(request.app.state.cfg, page=_as_int(page) or 1, view=view)
    except AdminDataError as exc:
        error = str(exc)
    except Exception as exc:
        error = type(exc).__name__ + ": " + str(exc)
    return _render(
        request,
        mode="list",
        reviewed_id=_as_int(reviewed),
        snapshot=snapshot,
        error=error,
        flash=(flash(result, code, object_id) if done == "1" and result else None),
    )


# ── 详情 ──────────────────────────────────────────────────────────────────
@router.get("/inbox/{proposal_id}", response_class=HTMLResponse)
async def inbox_detail(
    request: Request,
    proposal_id: str,
    view: str = "open",
    page: str = "1",
    done: str = Query(""),
    result: str = Query(""),
    code: str = Query(""),
    reorg: str = Query(""),
    sync: str = Query(""),
) -> HTMLResponse:
    """单条提案详情：payload 中文表格 + 证据 + 冲突提示 + 批准/拒绝按钮。"""
    pid = _as_int(proposal_id)
    if pid is None:
        raise HTTPException(status_code=404, detail="提案不存在：proposal_id=" + str(proposal_id))
    try:
        snapshot = data_inbox.detail(request.app.state.cfg, pid)
    except AdminDataError as exc:
        return _render(request, mode="detail", snapshot={}, error=str(exc), flash=None)
    except Exception as exc:
        return _render(
            request,
            mode="detail",
            snapshot={},
            error=type(exc).__name__ + ": " + str(exc),
            flash=None,
        )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="提案不存在：proposal_id=" + str(pid))
    flash_view = None
    if done == "1" and result:
        # 动作类型与批准事实只取已授权 snapshot；不采信 query 的 reorg 标记。
        proposal_meta = snapshot.get("proposal") if isinstance(snapshot, dict) else None
        proposal_meta = proposal_meta if isinstance(proposal_meta, dict) else {}
        action_type = str(proposal_meta.get("action_type") or "")
        review_status = str(proposal_meta.get("review_status") or "")
        if result == "success":
            if review_status != "approved":
                # 与已授权快照矛盾的“成功”提示直接丢弃，不降级成普通成功横幅。
                flash_view = None
            elif action_type in rz.ACTIONS:
                # 批准的重组不采信 query.sync；按服务器当前变更集与真实索引状态只读核对。
                live_sync = _live_reorg_sync_status(request.app.state.cfg, pid, action_type)
                if live_sync in ("synced", "failed", "stale", "pending", "syncing"):
                    flash_view = _reorg_flash(action_type=action_type, sync_status=live_sync)
                else:
                    flash_view = _reorg_unverified_flash(action_type)
            else:
                flash_view = flash(result, code)
        else:
            flash_view = flash(result, code)
    return _render(
        request,
        mode="detail",
        snapshot=snapshot,
        origin_view=view if view in data_inbox.REVIEW_VIEWS else "open",
        origin_page=max(1, _as_int(page) or 1),
        error="",
        flash=flash_view,
    )


# ── 批准 / 拒绝 ────────────────────────────────────────────────────────────
@router.post("/inbox/{proposal_id}/sync")
async def sync_one(request: Request, proposal_id: str) -> JSONResponse:
    """Explicit one-object repair. Never approve, run models, or consume the queue here."""
    pid = _as_int(proposal_id)
    body = await _json_body(request)
    if pid is None or body.get("confirm") is not True or len(body) != 1:
        return JSONResponse({"message": "请在提案详情确认本次同步。"}, status_code=400)
    cfg = request.app.state.cfg
    try:
        source = db_path(cfg, "paths.world_db")
        target = db_path(cfg, "paths.index_db")
        if not source.is_file() or not target.is_file() or source.samefile(target):
            raise AdminDataError("无法定位独立的检索索引。")
        with closing(db.connect(source, readonly=True)) as world, closing(db.connect(target)) as index:
            result = approved_sync.sync_approved(
                world, index, pid, target_chars=int(cfg.get("index.target_chunk_chars", 450))
            )
        events.emit("索引同步", "已核对并同步获批知识", metrics={"对象":result.parent_id, "切片":result.chunks})
        return JSONResponse({"ok": True, "object_id": result.parent_id, "chunks": result.chunks})
    except approved_sync.Unverified as exc:
        return JSONResponse({"message": str(exc)}, status_code=409)
    except (AdminDataError, OSError, sqlite3.Error, ValueError, TypeError):
        return JSONResponse({"message": "索引暂不可用，请核对运行状态。"}, status_code=503)


@router.post("/inbox/{proposal_id}/restore")
async def restore_archive(request: Request, proposal_id: str) -> JSONResponse:
    """The button reverses only the named, still-current, human-approved archive."""
    pid=_as_int(proposal_id)
    body=await _json_body(request)
    if (not pid or set(body)!={"confirm","target","version"} or body["confirm"] is not True
        or any(type(v)is not int or not 0<v<2**53 for v in (pid,body["target"],body["version"]))):
        return JSONResponse({"message":"请先确认要恢复的归档版本。"},status_code=400)
    try:
        path=db_path(request.app.state.cfg,"paths.world_db")
        if not path.is_file():
            raise AdminDataError("知识库不可用。")
        with closing(db.connect(path))as world:
            version=archival.restore(world,pid,body["target"],body["version"],
                            actor_type="owner",actor_id="owner",allowed_scope_ids=data_inbox.all_scope_ids(world))
    except draft_policy.DraftError as exc:
        return JSONResponse({"message":str(exc)},status_code=409)
    except (AdminDataError,repo.RepositoryError,OSError,sqlite3.Error,ValueError,TypeError):
        return JSONResponse({"message":"无法确认归档或恢复结果，请刷新核对。"},status_code=503)
    events.emit("知识审核","已撤销归档",metrics={"提案":pid,"对象":body["target"],"版本":version})
    return JSONResponse({"ok":True,"version":version,"redirect":f"/inbox/{pid}"})


@router.post("/inbox/{proposal_id}/approve")
async def approve_one(request: Request, proposal_id: str) -> Any:
    """批准一条：approve() 自己保证「业务 + 审计 + outbox + 提案状态」同事务。"""
    pid = _as_int(proposal_id)
    if pid is None:
        return _finish(request, ApprovalOutcome("failed", "not_found", "proposal_id 不是整数"), None)
    note = await _note(request, APPROVE_NOTE)
    cfg = request.app.state.cfg
    def work(conn, scope_ids):
        outcome = _normalise(approval.approve(
            conn, pid,
            allowed_scope_ids=scope_ids,
            actor_type="owner",
            actor_id="owner",
            note=note,
        ))
        _auto_sync_reorg(cfg, conn, outcome)
        return outcome
    outcome = _with_world(cfg, work)
    if not isinstance(outcome, ApprovalOutcome):
        outcome = _normalise(outcome)
    return _finish(request, outcome, pid)


@router.post("/inbox/{proposal_id}/reject")
async def reject_one(request: Request, proposal_id: str) -> Any:
    """拒绝一条：只改提案状态（approval.reject 不写审计，理由进 review_note）。"""
    pid = _as_int(proposal_id)
    if pid is None:
        return _finish(request, ApprovalOutcome("failed", "not_found", "proposal_id 不是整数"), None)
    note = await _note(request, REJECT_NOTE)
    cfg = request.app.state.cfg
    outcome = _normalise(
        _with_world(
            cfg,
            lambda conn, scope_ids: approval.reject(
                conn, pid, actor_type="owner", actor_id="owner", note=note,
            ),
        )
    )
    return _finish(request, outcome, pid)


@router.post("/inbox/approve")
async def approve_selected(request: Request) -> JSONResponse:
    """批量批准：approve_many 每条独立事务，一条失败不影响其他条（§9.4-8）。"""
    body = await _json_body(request)
    raw = body.get("proposal_ids") or body.get("ids") or []
    if not isinstance(raw, list):
        raw = []
    picked: list[int] = []
    for item in raw:
        pid = _as_int(item)
        if pid is not None and pid not in picked:
            picked.append(pid)
    dropped = 0
    if len(picked) > MAX_BATCH:
        dropped = len(picked) - MAX_BATCH
        picked = picked[:MAX_BATCH]
    if not picked:
        return JSONResponse(
            {
                "ok": False,
                "error": "no_selection",
                "message": failed_text("no_selection"),
                "counts": {"success": 0, "conflict": 0, "failed": 0},
                "items": [],
                "dropped": 0,
                "redirect": "/inbox",
            },
            status_code=400,
        )

    note = str(body.get("note") or "").strip()[:500] or BATCH_NOTE
    cfg = request.app.state.cfg
    def work(conn, scope_ids):
        raw_results = approval.approve_many(
            conn, picked,
            allowed_scope_ids=scope_ids,
            actor_type="owner",
            actor_id="owner",
            note=note,
        )
        if not isinstance(raw_results, list):
            return raw_results
        out = []
        for item in raw_results:
            outcome = _normalise(item)
            _auto_sync_reorg(cfg, conn, outcome)
            out.append(outcome)
        return out
    results = _with_world(cfg, work)

    counts = {"success": 0, "conflict": 0, "failed": 0}
    items: list[dict[str, Any]] = []
    if isinstance(results, list):
        for result in results:
            outcome = _normalise(result)
            if outcome.outcome in counts:
                counts[outcome.outcome] += 1
            else:
                counts["failed"] += 1
            items.append(outcome.as_dict())
    else:                                             # 整体打不开库：逐条都给同一个原因
        failure = results if isinstance(results, ApprovalOutcome) else ApprovalOutcome(
            "failed", "apply_failed", "批量审批没有执行"
        )
        counts["failed"] = len(picked)
        for pid in picked:
            item = failure.as_dict()
            item["proposal_id"] = pid
            items.append(item)

    events.emit("知识审核", "批量审批结束",
                level="WARNING" if counts["conflict"] or counts["failed"] else "INFO",
                metrics={"通过":counts["success"], "冲突":counts["conflict"], "失败":counts["failed"]})
    for index, pid in enumerate(picked):
        if index < len(items):
            items[index].setdefault("proposal_id", pid)

    return JSONResponse(
        {
            "ok": counts["failed"] == 0,
            "counts": counts,
            "items": items,
            "dropped": dropped,
            "redirect": "/inbox",
        },
        status_code=200,
    )


__all__ = ["router"]
