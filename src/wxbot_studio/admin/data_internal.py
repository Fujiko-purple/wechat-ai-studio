"""W8 管理台「内部功能」数据层：W6 搜索策略 / W7 记忆工作稿 / W4 注册分析程序。

所有 owner / audience 都从服务端 world 的账号、群关系经 worklog.identity 推导；
请求只提交账号和当前账号下的群 scope，不接受 owner、路径、密钥或任意脚本。
本模块只做合成/显式操作：不调用模型、不发起网络探测、不写正式 objects/proposals。
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing, nullcontext
from pathlib import Path
import json
import math
import sqlite3
import tempfile

from ..core.logging import credentials, public_text, redact_contacts
from ..curator import program_runtime, programs, sandbox_isolation
from ..runtime import memory_drafts
from ..search import model_fallback, public_policy
from ..storage import db, worklog
from . import data_memory_review as memory_review
from .data import AdminDataError, db_path, open_readonly

SCOPE = {"account", "room"}
ACTIONS = {
    "open": set(),
    "policy_view": set(SCOPE),
    "policy_save": set(SCOPE) | {"version", "value", "confirm"},
    "policy_revoke": set(SCOPE) | {"version", "target_room", "confirm"},
    "model_view": set(SCOPE),
    "model_save": set(SCOPE) | {"version", "value", "confirm"},
    "model_set_capability": set(SCOPE) | {"version", "name", "capability", "protocol", "confirm"},
    "memory_view": set(SCOPE),
    "memory_save": set(SCOPE) | {"revision", "enabled", "paused", "rules", "params", "chains", "confirm"},
    "memory_set_paused": set(SCOPE) | {"paused", "confirm"},
    "memory_retry": set(SCOPE) | {"event_id", "confirm"},
    "memory_supersede": set(SCOPE) | {"draft_id", "reason", "confirm"},
    "memory_draft": set(SCOPE) | {"draft_id"},
    "memory_review_preview": set(SCOPE) | {"draft_id", "item_index"},
    "memory_review_submit": set(SCOPE) | {"draft_id", "item_index", "preview_token", "confirm"},
    "programs_view": set(),
    "program_run": {"program", "version", "input", "confirm"},
}
MEMORY_ACTION_LABEL = "管理台内部功能"
RETRY_NOTICE = "已重新入队。重试只更新任务队列，不会立即调用模型；由后台记忆工作者在运行时按已配置模型链处理。"
ISOLATION_TEXT = "当前环境阻塞，不执行任意临时脚本。"


class InternalError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = ""):
        self.status = int(status)
        self.code = code
        super().__init__(message)


def _fields(payload, allowed):
    if not isinstance(payload, Mapping) or set(payload) != set(allowed):
        raise InternalError("操作参数无效，或包含未授权的字段。", 400, "invalid_fields")


def _int(value, label: str) -> int:
    if type(value) is not int or value <= 0 or value > 2**63 - 1:
        raise InternalError("请选择有效的" + label + "。", 400, "invalid_scope")
    return value


def _text(value, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise InternalError(label + "无效。", 400, "invalid_text")
    return value.strip()


def _keys(cfg):
    try:
        return tuple(credentials(cfg))
    except Exception:
        return ()


def list_scopes(world, keys=()):
    """只返回服务端已启用账号与 active 授权群；名称按敏感信息脱敏。"""
    rows = world.execute(
        """SELECT a.scope_id AS account, a.display_name AS owner,
                  g.scope_id AS room, g.name AS room_name
           FROM accounts a
           JOIN account_groups ag ON ag.account_scope_id=a.scope_id
           JOIN groups g ON g.scope_id=ag.group_scope_id
           WHERE a.enabled=1 AND g.enabled=1 AND ag.state='active'
           ORDER BY a.scope_id, g.scope_id"""
    ).fetchall()
    result = []
    for row in rows:
        account, room = int(row["account"]), int(row["room"])
        owner = public_text(row["owner"] or "", keys) or ("账号 " + str(account))
        name = public_text(row["room_name"] or "", keys) or ("群 " + str(room))
        result.append({"account": account, "owner": owner, "room": room, "name": name})
    return result


def resolve_scope(world, account, room):
    """由服务端账号+群授权取得 owner/audience，跨账号或未授权群一律 403。"""
    account = _int(account, "账号")
    room = _int(room, "群")
    try:
        owner, audience = worklog.identity(world, account, room)
    except ValueError:
        raise InternalError("所选账号或群不在当前授权范围，请重新选择。", 403, "scope_denied") from None
    return {"account": account, "room": room, "owner": owner, "audience": audience}


def _world(cfg):
    path = db_path(cfg, "paths.world_db")
    return path


def registered_model_services(cfg, log=None, owner=None):
    """可引用的已登记模型服务；只回名称、状态与模型建议，绝不回地址或凭据。"""
    items: dict[str, dict] = {}
    entries = cfg.get("llm.providers", []) or []
    if isinstance(entries, (list, tuple)):
        for raw in entries:
            if not isinstance(raw, Mapping):
                continue
            name = raw.get("provider") or raw.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            model = raw.get("model_id") or raw.get("model")
            models = [model] if isinstance(model, str) and model.strip() else []
            items[name] = {"name": name, "source": "配置 providers", "enabled": True, "models": models}
    if log is not None and owner is not None and worklog.exists(log, "studio_services"):
        try:
            rows = log.execute(
                "SELECT name, enabled, settings FROM studio_services WHERE owner=? AND kind='model' ORDER BY name",
                (owner,),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            name = str(row["name"])
            enabled = bool(row["enabled"])
            model = ""
            try:
                info = json.loads(row["settings"])
                if isinstance(info, dict) and isinstance(info.get("model"), str):
                    model = info["model"]
            except (TypeError, ValueError):
                pass
            if name not in items:
                items[name] = {
                    "name": name,
                    "source": "studio_services",
                    "enabled": enabled,
                    "models": [model] if model else [],
                }
    return sorted(items.values(), key=lambda item: (item["name"].casefold(), item["name"]))


def _known_services(details):
    return [item["name"] for item in details if item["enabled"]]



def _with_services(cfg, path, owner):
    with worklog.open_work(path) as log:
        return registered_model_services(cfg, log, owner)


def _policy_payload(world, log, account, room, keys):
    view = public_policy.view(log, world, account)
    room_rows = [s for s in list_scopes(world, keys) if s["account"] == account]
    return {
        **view,
        "authorized_rooms": [{"id": s["room"], "name": s["name"]} for s in room_rows],
        "authorized_room_ids": [s["room"] for s in room_rows],
    }


def _policy_view(cfg, body):
    _fields(body, ACTIONS["policy_view"])
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        with worklog.open_work(path) as log:
            view = _policy_payload(world, log, scope["account"], scope["room"], keys)
    return {"scope": {"account": scope["account"], "room": scope["room"]}, "policy": view, "notice": "公开搜索策略默认关闭；保存、撤销都会递增 version / epoch 并清理相关缓存。"}


def _policy_save(cfg, body):
    _fields(body, ACTIONS["policy_save"])
    if body["confirm"] is not True:
        raise InternalError("请明确确认保存公开搜索策略及其授权群范围。", 400, "confirm_required")
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        account = scope["account"]
        with worklog.open_work(path, write=True) as log:
            public_policy.save(log, world, account, body["version"], body["value"], keys=keys)
        with worklog.open_work(path) as log:
            view = _policy_payload(world, log, account, scope["room"], keys)
    return {"saved": True, "policy": view, "notice": "公开搜索策略已保存，已重新读取当前版本。"}


def _policy_revoke(cfg, body):
    _fields(body, ACTIONS["policy_revoke"])
    if body["confirm"] is not True:
        raise InternalError("请确认撤销公开搜索策略。", 400, "confirm_required")
    target = body["target_room"]
    if target is not None:
        target = _int(target, "撤销的群")
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        account = scope["account"]
        with worklog.open_work(path, write=True) as log:
            public_policy.revoke(log, world, account, body["version"], target)
        with worklog.open_work(path) as log:
            view = _policy_payload(world, log, account, scope["room"], keys)
    return {"revoked": True, "policy": view, "notice": "公开搜索策略已撤销，已重新读取当前版本；后续尝试立即停止。"}


def _model_state(cfg, path, scope):
    owner = scope["owner"]
    details = _with_services(cfg, path, owner)
    known = _known_services(details)
    with worklog.open_work(path) as log:
        view = model_fallback.view(log, owner, services=known)
    return {
        **view,
        "service_details": details,
        "known_service_names": known,
        "notice": "模型联网兜底默认关闭，只引用已登记模型服务名。本页不发起真实网络探测：unknown 表示未知，supported 只表示配置声明，未实测。",
    }


def _model_view(cfg, body):
    _fields(body, ACTIONS["model_view"])
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
    return {"scope": {"account": scope["account"], "room": scope["room"]}, "model": _model_state(cfg, path, scope)}


def _check_model_services(value, details, keys):
    normalized = model_fallback.normalize(value, keys=keys)
    known = set(_known_services(details))
    missing = sorted({m["service"] for m in normalized["members"] if m["service"] not in known})
    if missing:
        raise InternalError("模型成员只能引用已登记且启用的模型服务：" + "、".join(missing[:8]), 400, "unregistered_service")
    return normalized


def _model_save(cfg, body):
    _fields(body, ACTIONS["model_save"])
    if body["confirm"] is not True:
        raise InternalError("请确认保存模型联网兜底配置。", 400, "confirm_required")
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
    details = _with_services(cfg, path, scope["owner"])
    value = _check_model_services(body["value"], details, keys)
    with worklog.open_work(path, write=True) as log:
        model_fallback.save(log, scope["owner"], body["version"], value, keys=keys)
    return {"saved": True, "model": _model_state(cfg, path, scope), "notice": "模型联网兜底配置已保存，已重新读取当前版本。"}


def _model_set_capability(cfg, body):
    _fields(body, ACTIONS["model_set_capability"])
    if body["confirm"] is not True:
        raise InternalError("请确认记录该成员的能力状态。", 400, "confirm_required")
    path = _world(cfg)
    keys = _keys(cfg)
    name = _text(body["name"], "成员名称", 40)
    capability = body["capability"]
    if capability not in model_fallback.CAPABILITIES:
        raise InternalError("协议能力只能是未知、支持或不支持。", 400, "invalid_capability")
    protocol = body["protocol"]
    if protocol is not None and (not isinstance(protocol, str) or protocol not in ("", *model_fallback.PROTOCOLS)):
        raise InternalError("未实现的联网协议不能写入配置。", 400, "invalid_protocol")
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
    with worklog.open_work(path, write=True) as log:
        model_fallback.set_capability(log, scope["owner"], body["version"], name, capability, protocol=protocol)
    return {"saved": True, "model": _model_state(cfg, path, scope), "notice": "能力状态已记录为配置声明；本次没有发起网络探测，未实测。"}


def _public_job(job):
    if not isinstance(job, Mapping):
        return job
    return {key: job.get(key) for key in ("event_id", "turn_id", "status", "reason", "attempts", "last_error", "draft_id", "created_ms", "updated_ms") if key in job}


def _recent_events(path, owner, audience, limit=20):
    with worklog.open_work(path) as log:
        if log is None or not worklog.exists(log, "memory_events"):
            return []
        rows = log.execute(
            """SELECT event_id, turn_id, completed_ms, version, part_count, trace_id, created_ms
               FROM memory_events WHERE owner=? AND audience=?
               ORDER BY created_ms DESC, event_id DESC LIMIT ?""",
            (owner, audience, limit),
        ).fetchall()
    return [{key: row[key] for key in ("event_id", "turn_id", "completed_ms", "version", "part_count", "trace_id", "created_ms")} for row in rows]


def _code_text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 80:
        return ""
    return value if all(char.islower() or char.isdigit() or char == "_" for char in value) else ""


def _worker_count(value):
    return value if type(value) is int and 0 <= value <= 10**9 else 0


def _worker_diagnostics(worker):
    """只投影 MemoryWorker.status() 的启停与有限诊断，不暴露异常、路径或任意字段。"""
    base = {"available": False, "running": False, "warning": "worker_unavailable",
            "errors": 0, "cycles": 0, "processed": 0, "reconcile": {}}
    if worker is None:
        return base
    try:
        raw = worker.status()
    except Exception:
        return {**base, "warning": "worker_status_unavailable"}
    if not isinstance(raw, Mapping):
        return {**base, "warning": "worker_status_invalid"}
    reconcile = {}
    raw_reconcile = raw.get("reconcile")
    if isinstance(raw_reconcile, Mapping):
        for key in ("status", "reason"):
            if key in raw_reconcile:
                reconcile[key] = _code_text(raw_reconcile.get(key))
        for key in ("scanned", "recorded", "queued"):
            if key in raw_reconcile:
                reconcile[key] = _worker_count(raw_reconcile.get(key))
    return {"available": True, "running": raw.get("running") is True,
            "warning": _code_text(raw.get("warning")),
            "errors": _worker_count(raw.get("errors")),
            "cycles": _worker_count(raw.get("cycles")),
            "processed": _worker_count(raw.get("processed")),
            "reconcile": reconcile}


def _memory_state_from(world, path, cfg, scope, limit=20, worker=None):
    account, room, owner, audience = scope["account"], scope["room"], scope["owner"], scope["audience"]
    status = memory_drafts.status(world, account, room)
    jobs = memory_drafts.list_jobs(world, account, room, limit=limit)
    drafts = memory_drafts.list_drafts(world, account, room, limit=limit)
    audit = memory_drafts.list_audit(world, account, room, limit=limit)
    coverage = memory_drafts.coverage(world, account, room)
    details = _with_services(cfg, path, owner)
    worker_view = _worker_diagnostics(worker)
    return {
        "status": status,
        "jobs": [_public_job(job) for job in jobs],
        "drafts": drafts,
        "events": _recent_events(path, owner, audience, limit),
        "audit": [
            {"id": item.get("id"), "at_ms": item.get("at_ms"), "action": item.get("action"), "subject": item.get("subject"), "detail": item.get("detail")}
            for item in audit
        ],
        "coverage": coverage,
        "service_details": details,
        "known_service_names": _known_services(details),
        "worker": worker_view,
        "model_runtime": {
            "adapter_connected": bool(worker_view["available"] and worker_view["running"]),
            "measured_probe": False,
            "label": "后台记忆工作者按已配置模型链运行；重试只重新入队，不会立即调用模型。",
            "worker": worker_view,
        },
    }


def _memory_view(cfg, body, worker=None):
    _fields(body, ACTIONS["memory_view"])
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        state = _memory_state_from(world, path, cfg, scope, worker=worker)
    return {"scope": {"account": scope["account"], "room": scope["room"]}, "memory": state}


def _validate_chain_services(chains, known):
    if not isinstance(chains, Mapping):
        return
    missing = []
    for stage in ("judge", "draft"):
        rows = chains.get(stage)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, Mapping):
                provider = row.get("provider")
                if isinstance(provider, str) and provider not in known and provider not in missing:
                    missing.append(provider)
    if missing:
        labels = ["未选择服务" if not str(x).strip() else str(x)[:80] for x in missing[:8]]
        raise InternalError("模型链只可引用已登记且启用的模型服务：" + "、".join(labels), 400, "unregistered_service")


def _memory_save(cfg, body, worker=None):
    _fields(body, ACTIONS["memory_save"])
    if body["confirm"] is not True:
        raise InternalError("请明确确认保存记忆工作稿设置。", 400, "confirm_required")
    if type(body["revision"]) is not int or body["revision"] < 0:
        raise InternalError("设置版本无效，请重新读取。", 400, "invalid_revision")
    if type(body["enabled"]) is not bool or type(body["paused"]) is not bool:
        raise InternalError("请核对启用与暂停状态。", 400, "invalid_toggle")
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        state = memory_drafts.status(world, scope["account"], scope["room"])
        if state["revision"] != body["revision"]:
            raise worklog.Conflict("本群记忆设置已更新，请重新读取后再保存。")
        details = _with_services(cfg, path, scope["owner"])
        _validate_chain_services(body["chains"], set(_known_services(details)))
        before = state["revision"]
        memory_drafts.configure(
            world, scope["account"], scope["room"],
            enabled=body["enabled"], paused=body["paused"],
            rules=body["rules"], params=body["params"], chains=body["chains"],
            actor=MEMORY_ACTION_LABEL,
        )
        refreshed = _memory_state_from(world, path, cfg, scope, worker=worker)
    return {"saved": True, "changed": refreshed["status"]["revision"] != before, "memory": refreshed, "notice": "记忆工作稿设置已保存，已重新读取当前状态。"}


def _memory_set_paused(cfg, body, worker=None):
    _fields(body, ACTIONS["memory_set_paused"])
    if body["confirm"] is not True:
        raise InternalError("请确认暂停或恢复。", 400, "confirm_required")
    if type(body["paused"]) is not bool:
        raise InternalError("暂停状态必须是布尔值。", 400, "invalid_toggle")
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        current = memory_drafts.status(world, scope["account"], scope["room"])
        if not current["enabled"]:
            raise InternalError("请先开启并保存记忆工作稿，再暂停或恢复。", 409, "not_enabled")
        if current["paused"] == body["paused"]:
            pass
        else:
            memory_drafts.set_paused(world, scope["account"], scope["room"], body["paused"], actor=MEMORY_ACTION_LABEL)
        refreshed = _memory_state_from(world, path, cfg, scope, worker=worker)
    return {"saved": True, "memory": refreshed, "notice": "已更新暂停状态。" if body["paused"] else "已恢复；后台适配器可按规则处理已入队任务。"}


def _memory_retry(cfg, body, worker=None):
    _fields(body, ACTIONS["memory_retry"])
    if body["confirm"] is not True:
        raise InternalError("请确认重试该任务。", 400, "confirm_required")
    event_id = _text(body["event_id"], "事件 ID", 200)
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        job = memory_drafts.retry_job(world, scope["account"], scope["room"], event_id, actor=MEMORY_ACTION_LABEL)
        refreshed = _memory_state_from(world, path, cfg, scope, worker=worker)
    return {"retried": True, "job": _public_job(job), "queued_only": True, "model_invoked": False, "memory": refreshed, "notice": RETRY_NOTICE}


def _memory_supersede(cfg, body, worker=None):
    _fields(body, ACTIONS["memory_supersede"])
    if body["confirm"] is not True:
        raise InternalError("请确认覆盖这份工作稿并填写原因。", 400, "confirm_required")
    draft_id = _text(body["draft_id"], "工作稿 ID", 200)
    reason = _text(body["reason"], "覆盖原因", 500)
    path = _world(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        result = memory_drafts.supersede_draft(world, scope["account"], scope["room"], draft_id, reason=reason, actor=MEMORY_ACTION_LABEL)
        refreshed = _memory_state_from(world, path, cfg, scope, worker=worker)
    return {"superseded": True, "draft": result, "memory": refreshed, "notice": "原稿已标记为 superseded 并保留内容与原因；未删除原稿。"}


def _safe_display_text(value, keys, limit=1000):
    if value is None:
        return ""
    return redact_contacts(public_text(str(value), keys))[:limit]


def _safe_plain(value, keys, depth=0):
    if value is None or type(value) is bool:
        return value
    if type(value) is int or type(value) is float:
        if type(value) is float and not math.isfinite(value):
            return None
        return value
    if isinstance(value, str):
        return _safe_display_text(value, keys, 2000)
    if depth >= 5:
        return ""
    if isinstance(value, (list, tuple)):
        return [_safe_plain(item, keys, depth + 1) for item in list(value)[:40]]
    if isinstance(value, Mapping):
        result = {}
        for key, item in list(value.items())[:40]:
            safe_key = _safe_display_text(key, keys, 64)
            if safe_key:
                result[safe_key] = _safe_plain(item, keys, depth + 1)
        return result
    return _safe_display_text(value, keys, 300)

def _safe_source(source, keys):
    if not isinstance(source, Mapping):
        return {}
    result = {}
    name = source.get("sender_name", source.get("sender"))
    if name is not None:
        result["sender_name"] = _safe_display_text(name, keys, 80)
    if "quote" in source:
        result["quote"] = _safe_display_text(source.get("quote"), keys, 500)
    if type(source.get("ts_ms")) is int:
        result["ts_ms"] = source["ts_ms"]
    return result


def _safe_memory_item(item, keys):
    if not isinstance(item, Mapping):
        return {}
    result = {}
    for key in ("action", "kind"):
        if key in item:
            result[key] = _safe_display_text(item.get(key), keys, 40)
    if "target" in item and (item.get("target") is None or type(item.get("target")) is int):
        result["target"] = item.get("target")
    if isinstance(item.get("fields"), Mapping):
        result["fields"] = _safe_plain(item["fields"], keys)
    if "reason" in item:
        result["reason"] = _safe_display_text(item.get("reason"), keys, 1000)
    for key in ("positives", "negatives"):
        if isinstance(item.get(key), list):
            result[key] = [_safe_display_text(text, keys, 200) for text in item[key][:20]]
    if isinstance(item.get("sources"), list):
        result["sources"] = [_safe_source(source, keys) for source in item["sources"][:20]]
    return result


def _safe_review_items(items, keys):
    if not isinstance(items, list):
        return []
    return [_safe_memory_item(item, keys) for item in items[:20]]


def _safe_draft_content(content, keys):
    if not isinstance(content, Mapping):
        return {}
    result = {}
    for key in ("format", "status", "scope"):
        if isinstance(content.get(key), str):
            result[key] = _safe_display_text(content[key], keys, 80)
    for key in ("requires_human", "auto_governance"):
        if type(content.get(key)) is bool:
            result[key] = content[key]
    if isinstance(content.get("items"), list):
        result["items"] = [_safe_memory_item(item, keys) for item in content["items"][:20]]
    if "superseded_reason" in content:
        result["superseded_reason"] = _safe_display_text(content.get("superseded_reason"), keys, 500)
    return result


_REVIEW_ERROR_TEXT = {
    "scope_denied": "当前账号群无权访问该记忆工作稿。",
    "draft_missing": "工作稿不存在或不属于当前账号群。",
    "draft_not_pending": "工作稿已不是待审稿，请重新读取。",
    "draft_invalid": "工作稿格式或内容无效，无法核对。",
    "event_invalid": "工作稿对应的可靠确认事件已失效。",
    "item_index_invalid": "条目序号无效或不存在。",
    "evidence_mismatch": "条目证据与来源原消息不一致。",
    "draft_rejected": "该条目未通过现有治理草案规则。",
    "preview_stale": "预览后工作稿、证据、上下文或目标版本已变化，请重新预览。",
    "preview_token_invalid": "预览凭据无效，请重新预览。",
    "trial_unavailable": "隔离试查未评分，不能作为已核对送审依据。",
    "proposal_conflict": "该条目已有无法精确对应的其他提案，未关联为本次提交。",
    "confirm_required": "请明确确认本次单项送审。",
    "unavailable": "本地数据暂时无法读取，请稍后重试。",
}


def _review_fail(exc):
    code = getattr(exc, "code", "")
    if not isinstance(code, str) or not 1 <= len(code) <= 64 or not all(
            char.islower() or char.isdigit() or char == "_" for char in code):
        code = "review_invalid"
    message = _REVIEW_ERROR_TEXT.get(code)
    if message is None and code.startswith("source_"):
        message = "来源原消息或证据未通过核对。"
    if message is None:
        message = "该记忆工作稿操作未通过核对。"
    status = getattr(exc, "status", 409)
    if type(status) is not int or not 400 <= status <= 599:
        status = 409
    raise InternalError(message, status, code)

_REVIEW_STATUSES = frozenset({"pending", "approved", "rejected", "conflict", "reverted"})


def _safe_linked_items(result, keys):
    rows = result.get("items") if isinstance(result, Mapping) else None
    output = []
    if isinstance(rows, list):
        for raw in rows[:20]:
            if not isinstance(raw, Mapping):
                continue
            item_meta = raw.get("item") if isinstance(raw.get("item"), Mapping) else {}
            index = item_meta.get("index")
            if type(index) is not int or index < 0:
                continue
            pid = raw.get("proposal_id")
            status = raw.get("review_status")
            submitted = (raw.get("bound") is True and type(pid) is int and 0 < pid < 2**63
                         and status in _REVIEW_STATUSES)
            review_at = raw.get("reviewed_at") if submitted else None
            review_note = raw.get("review_note") if submitted else ""
            output.append({
                "index": index,
                "submitted": submitted,
                "proposal_id": pid if submitted else None,
                "review_status": status if submitted else None,
                "approved": bool(submitted and status == "approved"),
                "reviewed_at": (_safe_display_text(review_at, keys, 80)
                                if isinstance(review_at, str) and review_at else None),
                "review_note": _safe_display_text(review_note, keys, 400),
                "review_url": ("/inbox/" + str(pid)) if submitted else None,
            })
    return output


def _linked_items(world, scope, draft_id, keys):
    try:
        result = memory_review.draft_submissions(world, scope["account"], scope["room"], draft_id)
    except memory_review.MemoryReviewError as exc:
        _review_fail(exc)
    return _safe_linked_items(result, keys)


def _link_counts(items):
    return {"submitted_count": sum(1 for item in items if item["submitted"]),
            "pending_count": sum(1 for item in items if item["review_status"] == "pending"),
            "approved_count": sum(1 for item in items if item["approved"])}

def _safe_preview_item(item, keys):
    if not isinstance(item, Mapping):
        return {}
    result = {}
    for key in ("index", "total"):
        if type(item.get(key)) is int and item[key] >= 0:
            result[key] = item[key]
    for key in ("action", "kind"):
        result[key] = _safe_display_text(item.get(key), keys, 40)
    if item.get("target") is None or type(item.get("target")) is int:
        result["target"] = item.get("target")
    result["title"] = _safe_display_text(item.get("title"), keys, 200)
    result["before"] = _safe_plain(item.get("before") or {}, keys)
    result["after"] = _safe_plain(item.get("after") or {}, keys)
    result["reason"] = _safe_display_text(item.get("reason"), keys, 1000)
    for key in ("positives", "negatives"):
        values = item.get(key) if isinstance(item.get(key), list) else []
        result[key] = [_safe_display_text(text, keys, 200) for text in values[:20]]
    sources = []
    for source in (item.get("sources") if isinstance(item.get("sources"), list) else [])[:20]:
        if not isinstance(source, Mapping):
            continue
        row = {"sender": _safe_display_text(source.get("sender", source.get("sender_name")), keys, 80),
               "quote": _safe_display_text(source.get("quote"), keys, 500)}
        if type(source.get("ts_ms")) is int:
            row["ts_ms"] = source["ts_ms"]
        sources.append(row)
    result["sources"] = sources
    return result

def _safe_preview_trial(trial, keys):
    if not isinstance(trial, Mapping):
        return {}
    result = {
        "status": _safe_display_text(trial.get("status"), keys, 40),
        "summary": _safe_display_text(trial.get("summary"), keys, 500),
        "method": _safe_display_text(trial.get("method"), keys, 500),
        "before_ms": trial.get("before_ms") if type(trial.get("before_ms")) is int else None,
    }
    cases = []
    for case in (trial.get("cases") if isinstance(trial.get("cases"), list) else [])[:20]:
        if not isinstance(case, Mapping):
            continue
        cases.append({
            "text": _safe_display_text(case.get("text"), keys, 500),
            "positive": case.get("positive") is True,
            "before": case.get("before") is True,
            "after": case.get("after") is True,
            "change": _safe_display_text(case.get("change"), keys, 40),
            "note": _safe_display_text(case.get("note"), keys, 300),
        })
    result["cases"] = cases
    return result

def _preview_token(value):
    if (not isinstance(value, str) or not value.startswith("mrv1:") or len(value) != 69
            or any(char not in "0123456789abcdef" for char in value[5:])):
        raise InternalError("预览凭据暂时无法生成，请稍后重试。", 503, "unavailable")
    return value


def _safe_preview_payload(raw, scope, keys):
    if not isinstance(raw, Mapping) or raw.get("status") != "ok":
        raise InternalError("预览未能完成，请稍后重试。", 503, "unavailable")
    display = raw.get("display") if isinstance(raw.get("display"), Mapping) else {}
    draft_raw = display.get("draft") if isinstance(display.get("draft"), Mapping) else {}
    draft = {
        "id": _safe_display_text(draft_raw.get("id"), keys, 200),
        "revision": draft_raw.get("revision") if type(draft_raw.get("revision")) is int else 0,
        "status": _safe_display_text(draft_raw.get("status"), keys, 40),
    }
    item = _safe_preview_item(display.get("item"), keys)
    trial = _safe_preview_trial(display.get("trial"), keys)
    scope_out = {"account": scope["account"], "room": scope["room"]}
    return {
        "status": "ok", "scope": scope_out, "draft": draft,
        "display": {"scope": scope_out, "draft": draft, "item": item, "trial": trial},
        "item": item, "trial": trial,
        "review_ready": raw.get("review_ready") is True,
        "review_reason": _safe_display_text(raw.get("review_reason"), keys, 500),
        "preview_token": _preview_token(raw.get("preview_token")),
        "notice": _safe_display_text(raw.get("notice"), keys, 300),
    }

def _memory_draft(cfg, body):
    _fields(body, ACTIONS["memory_draft"])
    draft_id = _text(body["draft_id"], "工作稿 ID", 200)
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        try:
            draft = memory_drafts.read_draft(world, scope["account"], scope["room"], draft_id)
        except json.JSONDecodeError:
            raise InternalError("工作稿内容损坏，无法核对关联状态。", 409, "draft_invalid") from None
        except ValueError:
            raise InternalError("工作稿不存在或不属于当前账号群。", 400, "draft_missing") from None
        content = draft.pop("content", {})
        if not isinstance(content, Mapping) or not isinstance(content.get("items"), list):
            raise InternalError("工作稿内容无效，无法核对关联状态。", 409, "draft_invalid")
        try:
            review_items = memory_drafts.review_candidates(content)
        except (ValueError, TypeError, KeyError):
            raise InternalError("工作稿条目无效，无法核对关联状态。", 409, "draft_invalid") from None
        items = _linked_items(world, scope, draft_id, keys)
    draft_meta = {
        "id": _safe_display_text(draft.get("id"), keys, 200),
        "revision": draft.get("revision") if type(draft.get("revision")) is int else 0,
        "status": _safe_display_text(draft.get("status"), keys, 40),
        "created_ms": draft.get("created_ms") if type(draft.get("created_ms")) is int else None,
        "updated_ms": draft.get("updated_ms") if type(draft.get("updated_ms")) is int else None,
    }
    counts = _link_counts(items)
    return {**{
        "draft": draft_meta, "content": _safe_draft_content(content, keys),
        "review_items": _safe_review_items(review_items, keys), "items": items,
        "notice": "只读工作稿，逐项关联状态以 world 当前审批结果为准；查看不会送审；逐项预览、明确确认才生成待审提案，批准另在收件箱进行。",
    }, **counts}


def _review_item_index(value):
    if type(value) is not int or not 0 <= value <= 1000:
        raise InternalError("条目序号无效。", 400, "invalid_item_index")
    return value


def _index_context(cfg):
    try:
        path = db_path(cfg, "paths.index_db")
    except AdminDataError:
        return nullcontext(None)
    if not Path(path).is_file():
        return nullcontext(None)
    return open_readonly(path)

def _safe_submit_payload(raw, scope, keys, items):
    if not isinstance(raw, Mapping) or raw.get("status") != "ok":
        raise InternalError("送审未能完成，请稍后重试。", 503, "unavailable")
    pid = raw.get("proposal_id")
    review_status = raw.get("review_status")
    if (type(pid) is not int or not 0 < pid < 2**63
            or review_status not in _REVIEW_STATUSES):
        raise InternalError("送审回执不完整，请刷新逐项状态核对。", 503, "unavailable")
    draft_raw = raw.get("draft") if isinstance(raw.get("draft"), Mapping) else {}
    item_raw = raw.get("item") if isinstance(raw.get("item"), Mapping) else {}
    draft = {
        "id": _safe_display_text(draft_raw.get("id"), keys, 200),
        "revision": draft_raw.get("revision") if type(draft_raw.get("revision")) is int else 0,
        "status": _safe_display_text(draft_raw.get("status"), keys, 40),
    }
    item = {"index": item_raw.get("index") if type(item_raw.get("index")) is int else 0,
            "total": item_raw.get("total") if type(item_raw.get("total")) is int else len(items)}
    counts = _link_counts(items)
    return {
        "status": "ok", "scope": {"account": scope["account"], "room": scope["room"]},
        "draft": draft, "item": item, "proposal_id": pid,
        "review_status": review_status, "approved": review_status == "approved",
        "created": raw.get("created") is True, "duplicate": raw.get("duplicate") is True,
        "review_url": "/inbox/" + str(pid), "items": items, **counts,
        "notice": _safe_display_text(raw.get("notice"), keys, 300),
    }

def _memory_review_preview(cfg, body):
    _fields(body, ACTIONS["memory_review_preview"])
    draft_id = _text(body["draft_id"], "工作稿 ID", 200)
    item_index = _review_item_index(body["item_index"])
    path = _world(cfg)
    keys = _keys(cfg)
    with open_readonly(path) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        with _index_context(cfg) as index:
            try:
                raw = memory_review.preview(world, index, scope["account"], scope["room"],
                                            draft_id, item_index)
            except memory_review.MemoryReviewError as exc:
                _review_fail(exc)
    return _safe_preview_payload(raw, scope, keys)

def _memory_review_submit(cfg, body):
    _fields(body, ACTIONS["memory_review_submit"])
    if body["confirm"] is not True:
        raise InternalError("请明确确认本次记忆工作稿单项送审。", 400, "confirm_required")
    draft_id = _text(body["draft_id"], "工作稿 ID", 200)
    item_index = _review_item_index(body["item_index"])
    preview_token = body["preview_token"]
    path = _world(cfg)
    keys = _keys(cfg)
    if not Path(path).is_file():
        raise AdminDataError("世界库不存在")
    with closing(db.connect(path)) as world:
        scope = resolve_scope(world, body["account"], body["room"])
        with _index_context(cfg) as index:
            try:
                raw = memory_review.submit(world, index, scope["account"], scope["room"],
                                           draft_id, item_index, preview_token, confirm=True)
            except memory_review.MemoryReviewError as exc:
                _review_fail(exc)
            items = _linked_items(world, scope, draft_id, keys)
    return _safe_submit_payload(raw, scope, keys, items)

def isolation_payload():
    try:
        report = sandbox_isolation.probe_isolation().to_dict()
        blocked = not bool(report.get("can_run_temp_script"))
        return {
            **report,
            "blocked": blocked,
            "statement": ISOLATION_TEXT if blocked else "当前环境未提供可核验的隔离后端，本页不提供任意临时脚本执行入口。",
            "script_execution_offered": False,
        }
    except Exception:
        return {
            "verdict": "blocked", "can_run_temp_script": False, "blocked": True,
            "blocker_code": sandbox_isolation.ISOLATION_BLOCKER_CODE,
            "blocker_summary": ISOLATION_TEXT, "statement": ISOLATION_TEXT,
            "checks": [], "requirements": list(sandbox_isolation.REQUIRED_ISOLATION),
            "platform": "", "probed_at": "", "verified_backend": None, "script_execution_offered": False,
        }


def _programs_view(cfg, body):
    _fields(body, ACTIONS["programs_view"])
    return {
        "programs": programs.builtin_registry().describe(),
        "isolation": isolation_payload(),
        "note": "仅运行受信任的内置只读分析程序；输入来自操作者显式提交的合成/只读 JSON，不写正式库、不触发模型。",
    }


def _program_run(cfg, body):
    _fields(body, ACTIONS["program_run"])
    if body["confirm"] is not True:
        raise InternalError("请确认这是操作者显式提交的合成/只读输入。", 400, "confirm_required")
    program = body["program"]
    version = body["version"]
    if not isinstance(program, str) or not program:
        raise InternalError("请选择已注册的分析程序。", 400, "invalid_program")
    if version is not None and not isinstance(version, str):
        raise InternalError("程序版本无效。", 400, "invalid_program")
    registry = programs.builtin_registry()
    with tempfile.TemporaryDirectory(prefix="wxbot-internal-prog-") as tmp:
        root = Path(tmp)
        work_root, artifact_root = root / "work", root / "artifacts"
        work_root.mkdir(mode=0o700)
        artifact_root.mkdir(mode=0o700)
        ledger = program_runtime.InMemoryProgramLedger()
        executor = program_runtime.ProgramExecutor(
            registry, ledger, work_root=work_root, artifact_root=artifact_root,
            redact_values=_keys(cfg),
        )
        call = program_runtime.ProgramCall(
            program=program, version=version, input=body["input"],
            purpose="管理台内部功能：操作者显式运行注册分析程序（合成/只读输入）",
            input_refs=("admin-ui:explicit-json",), scope={"surface": "admin.internal"},
        )
        result = executor.execute(call)
    return {
        "result": result.to_dict(),
        "ledger_count": len(ledger.records()),
        "notice": "由受信任内置程序在独立子进程与本次临时目录中执行；仅返回分析结果，不改正式库、不调用模型。",
    }


def dispatch(cfg, action: str, payload: Mapping, *, worker=None):
    if action not in ACTIONS:
        raise InternalError("未知的内部功能操作。", 404, "unknown_action")
    if not isinstance(payload, Mapping):
        raise InternalError("请求须为 JSON 对象。", 400, "invalid_json")
    if action == "open":
        _fields(payload, ACTIONS["open"])
        path = _world(cfg)
        keys = _keys(cfg)
        with open_readonly(path) as world:
            scopes = list_scopes(world, keys)
        return {"scopes": scopes}
    if action == "policy_view":
        return _policy_view(cfg, payload)
    if action == "policy_save":
        return _policy_save(cfg, payload)
    if action == "policy_revoke":
        return _policy_revoke(cfg, payload)
    if action == "model_view":
        return _model_view(cfg, payload)
    if action == "model_save":
        return _model_save(cfg, payload)
    if action == "model_set_capability":
        return _model_set_capability(cfg, payload)
    if action == "memory_view":
        return _memory_view(cfg, payload, worker=worker)
    if action == "memory_save":
        return _memory_save(cfg, payload, worker=worker)
    if action == "memory_set_paused":
        return _memory_set_paused(cfg, payload, worker=worker)
    if action == "memory_retry":
        return _memory_retry(cfg, payload, worker=worker)
    if action == "memory_supersede":
        return _memory_supersede(cfg, payload, worker=worker)
    if action == "memory_draft":
        return _memory_draft(cfg, payload)
    if action == "memory_review_preview":
        return _memory_review_preview(cfg, payload)
    if action == "memory_review_submit":
        return _memory_review_submit(cfg, payload)
    if action == "programs_view":
        return _programs_view(cfg, payload)
    if action == "program_run":
        return _program_run(cfg, payload)
    raise InternalError("未知的内部功能操作。", 404, "unknown_action")
