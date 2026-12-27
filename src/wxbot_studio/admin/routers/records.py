"""admin.routers.records · 字段模板 / 通用记录 / 分类合并拆分的管理台入口。

页面为服务端模板 + 零构建脚本；所有写操作仍是 pending 提案，由 /inbox 人工批准。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manifest import Problem, authorize
from ...ontology import classification_registry, field_templates, records
from ...ontology import classification_rules as rules
from ...ontology import proposals
from ...storage import db
from .. import data_inbox, data_records
from ..data import db_path

router = APIRouter()

_WRITE_ACTIONS = frozenset({
    "template_submit", "template_retire_submit", "template_revert_submit", "template_restore_submit",
    "record_create_submit", "record_update_submit", "record_archive_submit",
    "record_upgrade_submit",
    "classification_merge_submit", "classification_split_submit",
})


def _int_arg(body: dict[str, Any], name: str, *, default: Any = None, minimum: int = 1) -> int:
    value = body.get(name, default)
    if isinstance(value, bool):
        raise Problem("参数 " + name + " 必须是整数", 422)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value < minimum:
        raise Problem("参数 " + name + " 必须是 >= " + str(minimum) + " 的整数", 422)
    return int(value)


def _definition(value: Any, name: str = "definition") -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as exc:
            raise Problem(name + " 不是有效 JSON：" + str(exc)[:120], 422) from exc
    if value is None:
        return None
    return value


def _record_list(value: Any, name: str) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise Problem(name + " 不是有效 JSON：" + str(exc)[:120], 422) from exc
    if not isinstance(value, list):
        raise Problem(name + " 必须是数组", 422)
    return value


def _values(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as exc:
            raise Problem("values 不是有效 JSON：" + str(exc)[:120], 422) from exc
    return {} if value is None else value


def _dispatch(cfg: Any, action: str, body: dict[str, Any]) -> Any:
    if not isinstance(body, dict):
        raise Problem("请求格式无效", 422)
    path = db_path(cfg, "paths.world_db")
    write = action in _WRITE_ACTIONS
    with closing(db.connect(path, readonly=not write)) as conn:
        if action == "catalog":
            groups = data_records.authorized_groups(conn)
            account, room = body.get("account"), body.get("room")
            if account is None and room is None and groups:
                account, room = groups[0]["account"], groups[0]["room"]
            if not groups:
                return {"account_scope_id": None, "group_scope_id": None, "groups": [], "schema_ready": False,
                        "templates": [], "records": [], "classes": [], "pending": [], "reference_options": [],
                        "warnings": ["当前库中没有已启用的账号与群授权。"]}
            scope = authorize(conn, account, room)
            data = data_records.catalog(conn, scope)
            data["groups"] = groups
            return data
        scope = authorize(conn, body.get("account"), body.get("room"))
        acct, group = scope.account_scope_id, scope.group_scope_id
        if action == "template_history":
            return data_records.template_history(conn, scope, _int_arg(body, "template_id"))
        if action == "template_preview":
            return field_templates.publication_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                definition=_definition(body.get("definition")),
                template_id=(_int_arg(body, "template_id") if body.get("template_id") not in (None, "") else None),
                expected_head=_int_arg(body, "expected_head", default=0, minimum=0),
                source=body.get("source"),
            )
        if action == "template_submit":
            return field_templates.submit_publish(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                definition=_definition(body.get("definition")),
                template_id=(_int_arg(body, "template_id") if body.get("template_id") not in (None, "") else None),
                expected_head=_int_arg(body, "expected_head", default=0, minimum=0),
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or ""), run_id=body.get("run_id") or None,
                restore_from_version=(_int_arg(body, "restore_from_version") if body.get("restore_from_version") not in (None, "") else None),
            )
        if action == "template_retire_preview":
            return field_templates.retire_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group, template_id=_int_arg(body, "template_id"),
                expected_head=_int_arg(body, "expected_head", default=0, minimum=0), reason=str(body.get("reason") or ""),
            )
        if action == "template_retire_submit":
            return field_templates.submit_retire(
                conn, scope, account_scope_id=acct, group_scope_id=group, template_id=_int_arg(body, "template_id"),
                expected_head=_int_arg(body, "expected_head", default=0, minimum=0), preview_token=body.get("preview_token"),
                actor_id=str(body.get("actor") or "admin"), rationale=str(body.get("rationale") or ""),
                run_id=body.get("run_id") or None,
            )
        if action in ("template_restore_preview", "template_revert_preview"):
            return field_templates.restore_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group, template_id=_int_arg(body, "template_id"),
                source_version=_int_arg(body, "source_version"), expected_head=_int_arg(body, "expected_head", default=0, minimum=0),
            )
        if action in ("template_restore_submit", "template_revert_submit"):
            return field_templates.submit_restore(
                conn, scope, account_scope_id=acct, group_scope_id=group, template_id=_int_arg(body, "template_id"),
                source_version=_int_arg(body, "source_version"), expected_head=_int_arg(body, "expected_head", default=0, minimum=0),
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or ""), run_id=body.get("run_id") or None,
                definition=_definition(body.get("definition")) if "definition" in body else None,
            )
        if action == "record_get":
            return data_records.record_detail(conn, scope, _int_arg(body, "record_id"))
        if action == "record_create_preview":
            return records.preview_create(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                template_id=_int_arg(body, "template_id"), template_version=_int_arg(body, "template_version"),
                title=body.get("title"), summary=body.get("summary"), values=_values(body.get("values")),
            )
        if action == "record_create_submit":
            return records.submit_create(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                template_id=_int_arg(body, "template_id"), template_version=_int_arg(body, "template_version"),
                title=body.get("title"), summary=body.get("summary"), values=_values(body.get("values")),
                rationale=str(body.get("rationale") or ""), evidence_msg_uids=_record_list(body.get("evidence_msg_uids") or [], "evidence_msg_uids"),
                run_id=body.get("run_id") or None, actor_id=str(body.get("actor") or "admin"),
            )
        if action == "record_update_preview":
            return records.preview_update(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
                fields=_values(body.get("fields")),
            )
        if action == "record_update_submit":
            return records.submit_update(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
                fields=_values(body.get("fields")), rationale=str(body.get("rationale") or ""),
                evidence_msg_uids=_record_list(body.get("evidence_msg_uids") or [], "evidence_msg_uids"),
                run_id=body.get("run_id") or None, actor_id=str(body.get("actor") or "admin"),
            )
        if action == "record_upgrade_preview":
            return records.preview_upgrade(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
                target_template_version=_int_arg(body, "target_template_version"),
                values=_values(body.get("values")), title=body.get("title"), summary=body.get("summary"),
                evidence_msg_uids=_record_list(body.get("evidence_msg_uids") or [], "evidence_msg_uids"),
            )
        if action == "record_upgrade_submit":
            # 只接收预览校验和（完整性）；审批身份/权限由服务端 inbox 审批与账号群重验决定。
            checksum = body.get("preview_checksum")
            if checksum is None:
                checksum = body.get("preview_token")
            return records.submit_upgrade(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
                target_template_version=_int_arg(body, "target_template_version"),
                values=_values(body.get("values")), title=body.get("title"), summary=body.get("summary"),
                preview_checksum=checksum, rationale=str(body.get("rationale") or ""),
                evidence_msg_uids=_record_list(body.get("evidence_msg_uids") or [], "evidence_msg_uids"),
                run_id=body.get("run_id") or None,
            )
        if action == "record_archive_preview":
            return records.preview_archive(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
            )
        if action == "record_archive_submit":
            return records.submit_archive(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                record_id=_int_arg(body, "record_id"), expected_version=_int_arg(body, "expected_version"),
                rationale=str(body.get("rationale") or ""),
                evidence_msg_uids=_record_list(body.get("evidence_msg_uids") or [], "evidence_msg_uids"),
                run_id=body.get("run_id") or None, actor_id=str(body.get("actor") or "admin"),
            )
        if action == "classification_history":
            return data_records.class_history(conn, scope, _int_arg(body, "class_id"))
        if action in ("classification_merge_preview", "classification_merge_submit"):
            target = _int_arg(body, "target_class_id")
            sources = _record_list(body.get("source_class_ids"), "source_class_ids")
            raw_heads = body.get("expected_heads")
            if isinstance(raw_heads, str):
                try:
                    raw_heads = json.loads(raw_heads)
                except ValueError as exc:
                    raise Problem("expected_heads 不是有效 JSON", 422) from exc
            definition = _definition(body.get("definition")) if body.get("definition") not in (None, "") else None
            if action.endswith("_preview"):
                return classification_registry.merge_preview(
                    conn, scope, account_scope_id=acct, group_scope_id=group, target_class_id=target,
                    source_class_ids=sources, expected_heads=raw_heads, definition=definition,
                    source=body.get("source"),
                )
            return classification_registry.submit_merge(
                conn, scope, account_scope_id=acct, group_scope_id=group, target_class_id=target,
                source_class_ids=sources, expected_heads=raw_heads, definition=definition,
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or ""), source=body.get("source"),
                review=body.get("review"), run_id=body.get("run_id") or None,
            )
        if action in ("classification_split_preview", "classification_split_submit"):
            source_definition = _definition(body.get("source_definition")) if body.get("source_definition") not in (None, "") else None
            new_defs = _record_list(body.get("new_definitions"), "new_definitions")
            if action.endswith("_preview"):
                return classification_registry.split_preview(
                    conn, scope, account_scope_id=acct, group_scope_id=group,
                    source_class_id=_int_arg(body, "source_class_id"),
                    expected_head=_int_arg(body, "expected_head"),
                    source_status=str(body.get("source_status") or "retired"),
                    source_definition=source_definition, new_definitions=new_defs,
                    source=body.get("source"),
                )
            return classification_registry.submit_split(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                source_class_id=_int_arg(body, "source_class_id"), expected_head=_int_arg(body, "expected_head"),
                source_status=str(body.get("source_status") or "retired"), source_definition=source_definition,
                new_definitions=new_defs, preview_token=body.get("preview_token"),
                actor_id=str(body.get("actor") or "admin"), rationale=str(body.get("rationale") or ""),
                source=body.get("source"), review=body.get("review"), run_id=body.get("run_id") or None,
            )
        raise Problem("未知的字段模板/记录操作：" + str(action), 404)


def _error(exc: BaseException) -> JSONResponse:
    status = getattr(exc, "status", None)
    if status is None:
        status = 409 if getattr(exc, "code", "") in ("version_conflict", "preview_stale", "idempotency_conflict", "already_retired") else 422
    detail = getattr(exc, "detail", None)
    payload: dict[str, Any] = {"error": str(exc), "code": getattr(exc, "code", "invalid")}
    if isinstance(detail, (dict, list)) and detail:
        payload["detail"] = detail
    return JSONResponse(payload, status_code=int(status), headers={"Cache-Control": "no-store"})


@router.get("/records", response_class=HTMLResponse)
def records_page(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "records.html", state.context(request), headers={"Cache-Control": "no-store"})


@router.get("/records/{record_id}", response_class=HTMLResponse)
def records_detail_page(request: Request, record_id: int):
    state = request.app.state
    return state.templates.TemplateResponse(request, "records.html",
                                            state.context(request, initial_record_id=int(record_id)),
                                            headers={"Cache-Control": "no-store"})


@router.post("/api/records/{action}")
def records_api(request: Request, action: str, payload: dict):
    try:
        return JSONResponse(_dispatch(request.app.state.cfg, action, payload), headers={"Cache-Control": "no-store"})
    except Problem as exc:
        return JSONResponse({"error": str(exc), "code": "problem"}, status_code=exc.status)
    except (field_templates.TemplateError, records.RecordError) as exc:
        return _error(exc)
    except classification_registry.ClassificationError as exc:
        return _error(exc)
    except rules.ClassificationError as exc:
        return _error(exc)
    except proposals.ProposalError as exc:
        return JSONResponse({"error": exc.message, "code": exc.code, "detail": exc.detail}, status_code=422)
    except (sqlite3.Error, OSError):
        return JSONResponse({"error": "暂时无法读写世界库，请检查本地存储或 schema 是否已升级。"}, status_code=503)
