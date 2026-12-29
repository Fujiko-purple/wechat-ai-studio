"""Operator-owned knowledge views. A saved definition never changes source records or chat access."""

from __future__ import annotations

from contextlib import closing
import hmac
import secrets
import sqlite3
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator import classification_tools, suggestions, view_checks, view_store, views
from ...curator.manifest import Problem, authorize
from ...curator.workspace import Journal, binding
from ...ontology.draft_policy import digest
from ...ontology import classification_registry as classification_registry
from ...ontology.classification_registry import ClassificationError
from ...ontology.classification_rules import ClassificationError as RuleError
from ...storage import db
from ..data_atlas import atlas
from ..data_views import library, prepare_exploration
from ..examples import require as require_examples

router = APIRouter()
_SECRET = secrets.token_bytes(32)


@router.get("/views", response_class=HTMLResponse)
def knowledge(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "views.html", state.context(request))


@router.get("/views/demo", response_class=HTMLResponse)
def atlas_demo(request: Request):
    """Self-contained design comparison, with no room, knowledge or governance lookups."""
    state = request.app.state
    require_examples(state.cfg)
    return state.templates.TemplateResponse(request, "atlas.html", state.context(request))


@router.get("/views/map", response_class=HTMLResponse)
def atlas_page(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "atlas.html", state.context(request, live=True))


def _signature(bucket, key, version, definition, versions, samples, timestamp):
    fingerprint = digest([bucket, key, version, definition, versions, samples, timestamp])
    return f"{timestamp}." + hmac.digest(_SECRET, fingerprint.encode(), "sha256").hex()


def _revision(world, scope, bucket, heads, log):
    # Class publication, retirement, restore and search settings advance this scoped epoch.
    epoch = (classification_registry.settings_state(world, scope.account_scope_id, scope.group_scope_id)["epoch"]
             if classification_registry.tables_ready(world) else None)
    fingerprint = digest([views.revision(world, scope, bucket, heads), suggestions.revision(log,bucket), epoch])
    return hmac.digest(_SECRET, fingerprint.encode(), "sha256").hex()



def _int_arg(body: dict, name: str, *, optional: bool = False, default=None):
    value = body.get(name, default)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        else:
            raise Problem("请填写有效的" + name, 422)
    return int(value)


def _draft_or_definition(world_path, scope, body, *, expected_kind="publish"):
    draft_id = body.get("draft_id")
    draft = None
    if draft_id:
        draft = classification_tools.get_draft(world_path, scope, str(draft_id))
        if draft is None:
            raise Problem("当前账号和群中没有这份分类工作稿。", 404)
        if draft["kind"] != expected_kind or (expected_kind == "publish" and draft["kind"] != "publish"):
            raise Problem("这份工作稿不是当前操作所需的类型。", 422)
    definition = body.get("definition")
    if definition is None and draft is not None:
        definition = draft["definition"]
    if definition is None:
        raise Problem("请先填写或载入分类定义。", 422)
    return draft, definition


def classification_dispatch(cfg, action, body):
    """分类工作区的轻量 API；沿用 /api/views 的账号群授权与 CSRF 中间件。"""
    if not isinstance(body, dict):
        raise Problem("请求格式无效")
    path = cfg.path("paths.world_db")
    log = Journal(path)
    write = action in ("classification_submit", "classification_retire_submit",
                       "classification_restore_submit", "classification_settings")
    conn = db.connect(path) if write else db.connect(path, readonly=True)
    try:
        try:
            scope = authorize(conn, body.get("account"), body.get("room"))
        except Problem:
            raise
        acct, group = scope.account_scope_id, scope.group_scope_id
        if action == "classification_catalog":
            if not classification_registry.tables_ready(conn):
                return {"schema_ready": False, "classes": [], "settings": {"epoch": 0, "enabled": False},
                        "pending": [], "drafts": [], "runtime_kinds": ["entity", "meme", "work", "chapter", "record"],
                        "message": "分类功能尚未安装；普通检索和群聊保持原路径。"}
            classes = classification_registry.list_classes(conn, acct, group)
            settings = classification_registry.settings_state(conn, acct, group)
            pending = classification_registry.pending_for_scope(conn, acct, group)
            drafts = classification_tools.list_drafts(path, scope)
            return {"schema_ready": True, "classes": classes, "settings": settings,
                    "pending": [{"id": p["id"], "action_type": p["action_type"],
                                 "review_status": p["review_status"], "base_version": p["base_version"],
                                 "payload": {k: v for k, v in p["payload"].items() if k != "review_checks"}}
                                for p in pending],
                    "drafts": [{"draft_id": d["draft_id"], "kind": d["kind"], "status": d["status"],
                                "target_class_id": d["target_class_id"], "base_version": d["base_version"],
                                "restore_from_version": d.get("restore_from_version"),
                                "rationale": d["rationale"], "definition": d["definition"],
                                "created_at": d["created_at"]} for d in drafts],
                    "runtime_kinds": ["entity", "meme", "work", "chapter", "record"],
                    "unsupported_runtime_kinds": ["member", "episode"]}
        if action == "classification_history":
            cid = _int_arg(body, "class_id")
            if not classification_registry.tables_ready(conn):
                raise Problem("分类功能尚未安装。", 503)
            return classification_registry.history(conn, cid, acct, group)
        if action == "classification_preview":
            draft, definition = _draft_or_definition(path, scope, body)
            source = {"draft_id": draft["draft_id"]} if draft else body.get("source")
            target = body.get("target_class_id")
            expected = body.get("expected_head")
            if draft is not None:
                if target is None:
                    target = draft["target_class_id"]
                if expected is None:
                    expected = draft["base_version"] if draft["base_version"] is not None else 0
            if expected is None:
                expected = 0
            return classification_registry.publication_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                definition=definition, target_class_id=target, expected_head=int(expected),
                source=source, review=body.get("review"))
        if action == "classification_retire_preview":
            cid = _int_arg(body, "class_id")
            expected = _int_arg(body, "expected_head")
            return classification_registry.retire_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                class_id=cid, expected_head=expected, reason=str(body.get("reason") or "")[:2000])
        if action == "classification_restore_preview":
            cid = _int_arg(body, "class_id")
            source_version = _int_arg(body, "source_version")
            expected = _int_arg(body, "expected_head")
            return classification_registry.restore_preview(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                class_id=cid, source_version=source_version, expected_head=expected)
        if action == "classification_settings":
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                raise Problem("请选择是否启用本群分类辅助。", 422)
            expected = _int_arg(body, "expected_epoch", optional=True, default=0)
            result = classification_registry.set_settings(
                conn, account_scope_id=acct, group_scope_id=group, enabled=enabled,
                expected_epoch=expected, actor_id=str(body.get("actor") or "admin"),
                reason=str(body.get("reason") or "")[:500])
            return result
        # 提交：需要可写连接与人工确认过的预审凭据。
        draft = None
        if action == "classification_submit":
            draft = classification_tools.get_draft(path, scope, str(body.get("draft_id") or "")) if body.get("draft_id") else None
            if draft is not None and draft["kind"] == "retire":
                action = "classification_retire_submit"
            elif draft is not None and draft["kind"] == "restore":
                action = "classification_restore_submit"
        if action == "classification_retire_submit":
            cid = body.get("class_id")
            if cid is None and draft is not None:
                cid = draft["target_class_id"]
            expected = body.get("expected_head")
            if expected is None and draft is not None:
                expected = draft["observed_version"]
            return classification_registry.submit_retire(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                class_id=_int_arg({"class_id": cid}, "class_id"),
                expected_head=_int_arg({"expected_head": expected}, "expected_head"),
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or (draft or {}).get("rationale") or ""),
                run_id=body.get("run_id") or ((draft or {}).get("run_id") or None))
        if action == "classification_restore_submit":
            cid = body.get("class_id")
            source_version = body.get("source_version")
            expected = body.get("expected_head")
            if draft is not None:
                if cid is None: cid = draft["target_class_id"]
                if source_version is None: source_version = draft.get("restore_from_version")
                if expected is None: expected = draft["observed_version"]
            definition = body.get("definition")
            if definition is None and draft is not None:
                definition = draft["definition"]
            if definition is None:
                # 恢复只接受原始历史定义，由服务端重核。
                raise Problem("恢复预览缺少定义，请重新打开历史版本。", 422)
            return classification_registry.submit_restore(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                class_id=_int_arg({"class_id": cid}, "class_id"),
                source_version=_int_arg({"source_version": source_version}, "source_version"),
                expected_head=_int_arg({"expected_head": expected}, "expected_head"),
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or (draft or {}).get("rationale") or ""),
                review=body.get("review"), run_id=body.get("run_id") or ((draft or {}).get("run_id") or None))
        if action == "classification_submit":
            draft, definition = _draft_or_definition(path, scope, body)
            target = body.get("target_class_id")
            expected = body.get("expected_head")
            if draft is not None:
                if target is None: target = draft["target_class_id"]
                if expected is None: expected = draft["base_version"] or 0
            if expected is None:
                expected = 0
            return classification_registry.submit_publish(
                conn, scope, account_scope_id=acct, group_scope_id=group,
                definition=definition, target_class_id=target, expected_head=int(expected),
                preview_token=body.get("preview_token"), actor_id=str(body.get("actor") or "admin"),
                rationale=str(body.get("rationale") or (draft or {}).get("rationale") or ""),
                source=body.get("source") or ({"draft_id": draft["draft_id"]} if draft else None),
                review=body.get("review"),
                restore_from_version=body.get("restore_from_version"),
                run_id=body.get("run_id") or ((draft or {}).get("run_id") or None))
        raise Problem("未知的分类操作", 404)
    finally:
        conn.close()

def dispatch(cfg, action, body):
    if action.startswith("classification_"):
        return classification_dispatch(cfg, action, body)
    path = cfg.path("paths.world_db")
    log = Journal(path)
    with closing(db.connect(path, readonly=True)) as world:
        world.execute("BEGIN")
        scope = authorize(world, body.get("account"), body.get("room"))
        bucket = binding(world, scope)
        if action == "exploration":
            return prepare_exploration(world, scope, body)
        if action == "library":
            heads = view_store.catalog(log, bucket, with_rules=True)
            return dict(library(world, scope, heads, body), revision=_revision(world, scope, bucket, heads, log))
        if action == "suggestions":
            return suggestions.gallery(
                world, scope, log, bucket, body.get("before", ""), body.get("focus", "")
            )
        if action == "comparison":
            return suggestions.comparison(world,scope,log,bucket,body.get("run"))
        if action == "map":
            if "batch" in body:
                if any(k in body for k in ("run","class","key")):
                    raise Problem("整批主题地图不能混用单个视图或单项草案。")
                group=suggestions.definitions(log,bucket,body["batch"],world,scope)
                return atlas(world,scope,log,bucket,body,batch=group)
            draft = None
            if "run" in body or "class" in body:
                draft = suggestions.get(log, bucket, body.get("run"), body.get("class"), world, scope)
            return atlas(world, scope, log, bucket, body, draft=draft)
        if action in ("revision", "catalog"):
            heads = view_store.catalog(log, bucket)
            if action == "revision":
                return dict(revision=_revision(world, scope, bucket, heads, log))
            return dict(
                **({"revision": _revision(world, scope, bucket, heads, log)} if body.get("watch") is True else {}),
                views=heads,
                has_suggestions=suggestions.has_drafts(log,bucket),
                layouts=views.LAYOUTS,
                groups=views.GROUPS,
                sorts=views.SORTS,
                fields=views.FIELDS,
                kinds=views.KINDS,
                facets=views.facet_choices(world, scope),
            )
        key = body.get("key", "")
        if not isinstance(key, str):
            raise Problem("无效的视图编号")
        if action == "examples":
            q = body.get("query")
            if not isinstance(q, str) or not 1 <= len(q.strip()) <= 80:
                raise Problem("请输入 1 至 80 字的样本关键词。")
            result = views.preview(
                world,
                scope,
                dict(name="核对样本", layout="list", sort="name", fields=["kind", "domain", "summary"]),
                query=q,
            )
            return dict(
                total=result["total"],
                items=[
                    dict(
                        id=r["id"],
                        title=r["title"][:100],
                        kind=r["values"]["kind"],
                        domain=r["values"]["domain"][:40],
                        summary=r["values"]["summary"][:90],
                    )
                    for g in result["groups"]
                    for r in g["rows"]
                ][:8],
            )
        if action == "archive":
            return view_store.archive(log, bucket, key, body.get("version"))
        query, page = body.get("query", ""), body.get("page", 1)
        if action == "read":
            entry = view_store.read(log, bucket, key, body.get("version"))
            result = views.preview(world, scope, entry["definition"], query=query, page=page, strict=False)
            samples = view_store.samples(log, bucket, key, entry["version"])
            entry["verification"] = view_checks.report(world, scope, entry["definition"], samples)
            safe = views.sanitize(world, scope, entry["definition"])
            entry["filtered"] = safe != entry["definition"]
            entry["definition"] = safe
            return dict(entry, **result)
        if action not in ("preview", "save"):
            raise Problem("未知的视图操作", 404)
        prior = (
            view_store.read(log, bucket, key)
            if key
            else dict(key="", version=0, latest=0, archived=False, revisions=[])
        )
        raw = body.get("definition")
        checks = body.get("checks", {})
        if "members" in body and (action != "preview" or not body.get("run")):
            raise Problem("调整条目时请先预览指定的分类草稿。")
        if action == "preview" and body.get("run"):
            if key or raw is not None or "checks" in body:
                raise Problem("分类草案请先单独预览")
            suggestion = suggestions.get(log, bucket, body["run"], body.get("class"), world, scope)
            raw = suggestion["view"]
            if "members" in body:
                raw, prior["adjustment"] = suggestions.adjusted(
                    world, scope, log, bucket, body["run"], suggestion, body["members"]
                )
            checks = view_checks.from_draft(suggestion)
        elif key and "checks" not in body and view_store.samples(log, bucket, key, prior["latest"]):
            raise Problem("该视图已有复查样本，请在当前版本的编辑器重新预览。", 409)
        definition = views.normalize(raw)
        members = views.members(world, scope, definition)
        versions = views.visible_versions(world, scope)
        samples = view_checks.bind(world, scope, checks, versions)
        member_versions = [(oid, versions[oid]) for oid in sorted(members)]
        now = int(time.time())
        if action == "save":
            token = body.get("token")
            if not isinstance(token, str) or not token.isascii() or len(token) > 100:
                raise Problem("请先预览效果并确认。", 409)
            ts = token.partition(".")[0]
            if (
                not ts.isdigit()
                or not 0 <= now - int(ts) <= 900
                or body.get("version") != prior["latest"]
                or not secrets.compare_digest(
                    token,
                    _signature(bucket, key, prior["latest"], definition, member_versions, samples, int(ts)),
                )
            ):
                raise Problem("规则、命中范围或视图版本已变化，请重新预览。", 409)
            return view_store.save(log, bucket, key, body["version"], definition, samples=samples)
        old = (
            views.members(world, scope, prior["definition"], strict=False)
            if key and not prior["archived"]
            else set()
        )
        result = views.preview(world, scope, definition, query=query, page=page)
        prior.update(
            definition=definition,
            added=len(members - old),
            removed=len(old - members),
            verification=view_checks.report(world, scope, definition, samples),
            token=_signature(bucket, key, prior["latest"], definition, member_versions, samples, now),
        )
        return dict(prior, **result)


@router.post("/api/views/{action}")
def views_api(request: Request, action: str, payload: dict):
    try:
        return JSONResponse(dispatch(request.app.state.cfg, action, payload))
    except Problem as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except (ClassificationError, RuleError) as exc:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=getattr(exc, "status", 422))
    except views.ViewError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except (sqlite3.Error, OSError):
        return JSONResponse({"error": "暂时无法读取知识或视图版本，请检查本机存储。"}, status_code=503)
