"""通用知识重组工作区入口：建/送审待审提案、隔离同题试查、同步状态与重试；正式应用仍走 /inbox。"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import data_reorg
from ...curator import reorganization_store as store
from ...curator import reorg_index, reorg_trial
from ...curator.manifest import Problem
from ...ontology import reorganization as rz
from ...storage import db

router = APIRouter()
HEADERS = {"Cache-Control": "no-store"}
_MISSING = object()


class _ApiProblem(Exception):
    def __init__(self, payload: dict, status: int):
        self.payload = payload
        self.status = int(status)
        super().__init__(str(payload.get("error") or payload.get("code") or "api error"))


def _response(fn):
    try:
        return JSONResponse(fn(), headers=HEADERS)
    except (rz.ReorgError, Problem, reorg_trial.TrialInputError) as exc:
        code = getattr(exc, "code", "invalid_request")
        status = getattr(exc, "status", 400)
        return JSONResponse({"error": str(exc), "code": code}, status_code=status, headers=HEADERS)
    except sqlite3.Error:
        return JSONResponse({"error": "本地世界库暂时不可用，请核对 schema v9 迁移。"}, status_code=503, headers=HEADERS)


@router.get("/reorganize", response_class=HTMLResponse)
def page(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "reorganize.html", state.context(request, scoped=False), headers=HEADERS)


def _with_world(cfg, body, work, *, readonly=False):
    raw = cfg.path("paths.world_db")
    conn = db.connect(raw, readonly=readonly)
    try:
        # 不在这里绕过管理员会话；authorize 仅允许当前启用的账号群组合。
        from ...curator.manifest import authorize
        try:
            scope = authorize(conn, body.get("account"), body.get("room"))
        except Problem as exc:
            if int(getattr(exc, "status", 400) or 400) == 403:
                raise rz.ReorgError(str(exc), code="scope_denied", status=403) from exc
            raise
        return work(conn, scope)
    finally:
        conn.close()


def _same_file(left, right) -> bool:
    try:
        return os.path.samefile(str(left), str(right))
    except OSError:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(os.path.realpath(str(right)))


def _open_readonly_index(cfg, world=None):
    try:
        raw = cfg.path("paths.index_db")
        wp = reorg_index.database_path(world) if world is not None else None
        conn, _problem = reorg_index.open_readonly_index(raw, world_path=wp)
        return conn
    except Exception:
        return None


def _trial_request(body, *, explicit=False):
    """读取同题试查请求：questions/queries，或 trial={questions,target_object_ids}/true/list。"""
    raw = body.get("trial", _MISSING)
    requested = explicit
    questions = body.get("questions", body.get("queries", _MISSING))
    targets = body.get("target_object_ids", _MISSING)
    if raw is not _MISSING and raw is not None and raw is not False:
        requested = True
        if isinstance(raw, dict):
            if "questions" in raw or "queries" in raw:
                questions = raw.get("questions", raw.get("queries"))
            if "target_object_ids" in raw:
                targets = raw.get("target_object_ids")
        elif isinstance(raw, (list, tuple)):
            questions = raw
        elif raw is not True:
            raise reorg_trial.TrialInputError("trial 只接受布尔值、问题数组或 {questions,target_object_ids}。")
    if questions is not _MISSING and questions is not None:
        requested = True
    if targets is not _MISSING and targets is not None:
        requested = True
    if not requested:
        return None
    return {
        "questions": None if questions is _MISSING else questions,
        "target_object_ids": None if targets is _MISSING else targets,
    }


def _trial_hook(conn, index, scope, request, error_code=None):
    def hook(normalized_plan, core_preview):
        if isinstance(core_preview, dict) and not core_preview.get("ready", False):
            return reorg_trial.failed(reason_code="unresolved_conflicts",
                                      reason="计划仍有未解决冲突，不能试查。",
                                      questions=request.get("questions") or [])
        if index is None:
            try:
                qs = reorg_trial.normalize_questions(request.get("questions"))
            except reorg_trial.TrialInputError:
                qs = []
            return reorg_trial.failed(reason_code=error_code or "trial_index_unavailable",
                                      reason="缺少独立可读的检索索引，未评分。", questions=qs)
        try:
            return reorg_trial.run_trial(
                conn, index, scope, normalized_plan,
                questions=request.get("questions"),
                target_object_ids=request.get("target_object_ids"),
            )
        except reorg_trial.TrialInputError as exc:
            return reorg_trial.failed(reason_code="invalid_trial_input", reason=str(exc))
        except reorg_index.ReorgIndexError:
            return reorg_trial.failed(reason_code="trial_index_sync_failed",
                                      reason="隔离副本的索引同步未成功，未评分。")
        except Exception:
            return reorg_trial.failed(reason_code="trial_failed")
    return hook


def _run_with_optional_trial(cfg, conn, scope, request, work):
    """work(trial_hook_or_None)；只有请求同题试查时才打开只读索引快照。"""
    if request is None:
        return work(None)
    # 先校验问题输入，避免无效参数仍写入草稿/提案。
    reorg_trial.normalize_questions(request.get("questions"))
    index = _open_readonly_index(cfg, conn)
    error_code = None if index is not None else "trial_index_unavailable"
    hook = _trial_hook(conn, index, scope, request, error_code)
    try:
        return work(hook)
    finally:
        if index is not None:
            index.close()


def _sync_status_for(cfg, conn, scope, changeset_id):
    try:
        raw = cfg.path("paths.index_db")
    except Exception:
        raw = None
    index, problem = reorg_index.open_readonly_index(raw, world_path=reorg_index.database_path(conn))
    try:
        return reorg_index.sync_status(conn, index, changeset_id, scope_set=scope, index_error=problem)
    finally:
        if index is not None:
            try:
                index.close()
            except Exception:
                pass


def _retry_failure(conn, scope, cid, code, message, status):
    """记录一次在打开/读取索引阶段失败的尝试，并返回可重试的错误负载。"""
    try:
        state = reorg_index.mark_sync_failure(conn, cid, code=code, message=message, scope_set=scope)
    except reorg_index.ReorgIndexError as exc:
        payload = {"ok": False, "error": str(exc), "code": exc.code, "changeset_id": cid}
        raise _ApiProblem(payload, exc.status) from exc
    payload = {"ok": False, "error": message, "code": code,
               "changeset_id": cid, "world_status": state["world_status"],
               "sync_status": state["sync_status"], "retryable": state["retryable"], "sync": state["sync"]}
    raise _ApiProblem(payload, status)


def _retry_sync(cfg, conn, scope, body):
    try:
        cid = int(body.get("changeset_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    # 先按当前会话的账号/群核对 changeset；跨群不得读写其工作库状态或索引。
    before = _sync_status_for(cfg, conn, scope, cid)
    if before["world_status"] not in ("applied", "reverted"):
        raise rz.ReorgError("只有已应用或已补偿撤销的变更集可以同步索引", code="not_applied", status=409)
    raw = None
    try:
        raw = cfg.path("paths.index_db")
    except Exception:
        _retry_failure(conn, scope, cid, "index_unavailable", "检索索引路径无法解析，请核对配置后重试。", 503)
    wp = reorg_index.database_path(conn)
    problem_code = None
    problem_message = ""
    problem_status = 503
    if raw is None or not Path(raw).is_file():
        problem_code = "index_unavailable"
        problem_message = "检索索引不存在或无法打开，请先初始化或重建索引。"
    elif wp and _same_file(wp, raw):
        problem_code = "index_not_independent"
        problem_message = "知识库与检索索引不能指向同一数据库文件。"
        problem_status = 409
    if problem_code is not None:
        _retry_failure(conn, scope, cid, problem_code, problem_message, problem_status)
    index = None
    try:
        try:
            index = db.connect(raw)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            _retry_failure(conn, scope, cid, "index_unavailable",
                           "检索索引无法打开或已损坏，请重建后重试。", 503)
        try:
            return reorg_index.sync_changeset(
                conn, index, cid, target_chars=int(cfg.get("index.target_chunk_chars", 450)), scope_set=scope,
            )
        except reorg_index.ReorgIndexError as exc:
            state = None
            if exc.code not in ("scope_denied", "not_found"):
                try:
                    state = reorg_index.sync_status(conn, index, cid, scope_set=scope)
                except Exception:
                    state = None
            payload = {"ok": False, "error": str(exc), "code": exc.code, "changeset_id": cid}
            if state is not None:
                payload.update({"world_status": state["world_status"], "sync_status": state["sync_status"],
                                "retryable": state["retryable"], "sync": state["sync"]})
            raise _ApiProblem(payload, exc.status) from exc
        except (sqlite3.Error, OSError, ValueError, TypeError):
            _retry_failure(conn, scope, cid, "index_unavailable",
                           "检索索引暂不可用或已损坏，请重建后重试。", 503)
    finally:
        if index is not None:
            try:
                index.close()
            except Exception:
                pass


def _configured_index_path(cfg):
    try:
        return cfg.path("paths.index_db")
    except Exception:
        return None


def dispatch(cfg, action, body):
    if not isinstance(body, dict):
        raise rz.ReorgError("请求格式无效")
    if action == "options":
        raw = cfg.path("paths.world_db")
        conn = db.connect(raw, readonly=True)
        try:
            rows = conn.execute("""SELECT a.scope_id,a.display_name,g.scope_id,g.name FROM accounts a JOIN account_groups ag ON ag.account_scope_id=a.scope_id AND ag.state='active' JOIN groups g ON g.scope_id=ag.group_scope_id WHERE a.enabled=1 AND g.enabled=1 ORDER BY a.scope_id,g.scope_id""").fetchall()
            return {"groups": [{"account": int(r[0]), "owner": str(r[1]), "room": int(r[2]), "name": str(r[3])} for r in rows],
                    "selector": data_reorg.selector_options()}
        finally:
            conn.close()
    if action in ("objects", "object_detail"):
        # 选择器只读：readonly=True，缺失库也不会被意外创建。
        return _with_world(cfg, body, lambda conn, scope: _dispatch(conn, scope, action, body, cfg=cfg), readonly=True)
    if action in ("preview", "save", "submit_draft", "abandon", "list", "get", "compensate",
                  "trial", "sync_status", "retry_sync"):
        return _with_world(cfg, body, lambda conn, scope: _dispatch(conn, scope, action, body, cfg=cfg))
    raise rz.ReorgError("未知的重组工作区操作", code="unknown_action", status=404)


def _dispatch(conn, scope, action, body, *, cfg=None):
    account, room = int(scope.account_scope_id), int(scope.group_scope_id)
    if action == "objects":
        return data_reorg.list_objects(
            conn, scope, account_scope_id=account, group_scope_id=room,
            query=body.get("query"), object_type=body.get("object_type"),
            page=body.get("page", 1), page_size=body.get("page_size", data_reorg.DEFAULT_PAGE_SIZE),
        )
    if action == "object_detail":
        return data_reorg.object_detail(
            conn, scope, body.get("object_id"), account_scope_id=account, group_scope_id=room,
        )
    if action == "list":
        return {"items": store.list_changesets(conn, scope, account, room,
                                               index_path=_configured_index_path(cfg)),
                "schema_ready": True}
    if action == "get":
        return store.get_changeset(conn, scope, int(body.get("changeset_id") or 0),
                                   index_path=_configured_index_path(cfg))
    if action == "sync_status":
        try:
            cid = int(body.get("changeset_id") or 0)
        except (TypeError, ValueError):
            cid = 0
        return _sync_status_for(cfg, conn, scope, cid)
    if action == "retry_sync":
        return _retry_sync(cfg, conn, scope, body)
    if action == "trial":
        plan = body.get("plan")
        if not isinstance(plan, dict):
            cid = body.get("draft_id", body.get("changeset_id"))
            if cid is not None:
                plan = store.get_changeset(conn, scope, int(cid)).get("plan")
        if not isinstance(plan, dict):
            raise rz.ReorgError("请提供 JSON 重组计划或已保存草稿。")
        request = _trial_request(body, explicit=True)
        try:
            questions = reorg_trial.normalize_questions(request.get("questions"))
        except reorg_trial.TrialInputError as exc:
            raise rz.ReorgError(str(exc), code="invalid_trial_input", status=400) from exc
        index = _open_readonly_index(cfg, conn)
        try:
            if index is None:
                return reorg_trial.failed(
                    reason_code="trial_index_unavailable",
                    reason="缺少独立可读的检索索引，未评分。", questions=questions,
                    targets=request.get("target_object_ids") or [],
                )
            try:
                return reorg_trial.run_trial(
                    conn, index, scope, plan, questions=questions,
                    target_object_ids=request.get("target_object_ids"),
                )
            except reorg_trial.TrialInputError as exc:
                raise rz.ReorgError(str(exc), code="invalid_trial_input", status=400) from exc
        finally:
            if index is not None:
                index.close()
    if action == "preview":
        plan = body.get("plan")
        if not isinstance(plan, dict):
            raise rz.ReorgError("请提供 JSON 重组计划")
        request = _trial_request(body)
        return _run_with_optional_trial(cfg, conn, scope, request,
            lambda hook: rz.preview(conn, scope, plan, trial=hook))
    if action == "save":
        plan = body.get("plan")
        if not isinstance(plan, dict):
            raise rz.ReorgError("请提供 JSON 重组计划")
        request = _trial_request(body)
        return _run_with_optional_trial(cfg, conn, scope, request,
            lambda hook: store.save_draft(conn, scope, plan,
                draft_id=body.get("draft_id"), expected_revision=body.get("expected_revision"),
                actor_id=str(body.get("actor") or "admin"), trial=hook))
    if action == "submit_draft":
        request = _trial_request(body)
        return _run_with_optional_trial(cfg, conn, scope, request,
            lambda hook: store.submit_draft(conn, scope, int(body.get("draft_id") or 0),
                expected_revision=int(body.get("expected_revision") or 0),
                actor_id=str(body.get("actor") or "admin"), rationale=body.get("rationale"), trial=hook))
    if action == "abandon":
        return store.abandon_draft(conn, scope, int(body.get("draft_id") or 0),
            expected_revision=int(body.get("expected_revision") or 0), actor_id=str(body.get("actor") or "admin"))
    if action == "compensate":
        request = _trial_request(body)
        return _run_with_optional_trial(cfg, conn, scope, request,
            lambda hook: rz.submit_revert(conn, scope, int(body.get("changeset_id") or 0),
                actor_id=str(body.get("actor") or "admin"), rationale=str(body.get("rationale") or "")[:1000], trial=hook))
    raise rz.ReorgError("未知的重组工作区操作", code="unknown_action", status=404)


@router.post("/api/reorg/{action}")
def api(request: Request, action: str, payload: dict):
    try:
        result = dispatch(request.app.state.cfg, action, payload)
        return JSONResponse(result, headers=HEADERS)
    except _ApiProblem as exc:
        return JSONResponse(exc.payload, status_code=exc.status, headers=HEADERS)
    except (reorg_index.ReorgIndexError,) as exc:
        return JSONResponse({"ok": False, "error": str(exc), "code": exc.code},
                            status_code=exc.status, headers=HEADERS)
    except (rz.ReorgError, Problem, reorg_trial.TrialInputError) as exc:
        return JSONResponse({"error": str(exc), "code": getattr(exc, "code", "invalid_request")},
                            status_code=getattr(exc, "status", 400), headers=HEADERS)
    except (sqlite3.Error, OSError):
        return JSONResponse({"error": "本地世界库暂时不可用，请核对 schema v9 迁移。"}, status_code=503, headers=HEADERS)
