"""Operator-managed model services. Credentials stay outside prompts, versions and diagnostics."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
import math
import re
import time

import httpx

from ..core import events
from ..core.logging import credentials
from ..llm import capabilities, catalog, routing
from ..llm.capabilities import (
    CapabilityBinding,
    CapabilityProber,
    CapabilityRecord,
    CapabilityStore,
    CapabilityStoreError,
)
from ..llm.providers import OpenAICompatClient
from ..llm.types import CompletionRequest
from ..pipeline import preferences
from ..pipeline.trace import usage_summary
from ..storage import worklog
from .data import db_path, open_readonly
from .data_assistant import _sign, _ticket
from .data_studio import StudioError

COMMON = {"account", "name", "version", "confirm"}
INPUTS = {
    "save": COMMON | {"settings", "secret", "enabled"},
    "models": COMMON,
    "check": COMMON | {"choice"},
    "test": COMMON | {"choice", "ticket"},
    "capabilities": COMMON | {"choice"},
    "probe": COMMON | {"choice", "features"},
}
SAMPLE = "请只回复 OK。"
PROBE_TIMEOUT_CAP = 30.0
_ALLOWED_FEATURES = frozenset(capabilities.PROBE_FEATURES)
_ALLOWED_STATUSES = frozenset((
    capabilities.UNKNOWN,
    capabilities.DECLARED,
    *capabilities.MEASURED_STATUSES,
))
_ALLOWED_SOURCES = frozenset(("unknown", "declared", "measured"))
_DETAIL_STRINGS = ("reason", "reason_code", "failure_kind", "finish_reason", "tool")
_DETAIL_BOOLS = ("executed", "temporary", "partial_usage", "streamed", "saw_reasoning")
_DETAIL_COUNTS = ("status_code", "chunks", "discarded_chars", "reasoning_chars")
_TIMING_KEYS = (
    "connect_ms", "headers_ms", "first_response_ms", "first_token_ms",
    "stall_ms", "total_ms", "chunks", "heartbeats", "latency_ms",
)
_TIMEOUT_KEYS = ("connect_s", "first_response_s", "stall_s", "total_s")
_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
_DETAIL_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{0,80}\Z")


def signature(owner, spec, version):
    return _sign([owner, spec.public(), spec.timeout_s, version])


def _test(path, owner, uid, spec, choice):
    start = time.monotonic()
    request = routing.requested_effort(
        CompletionRequest(
            spec=spec,
            messages=({"role": "user", "content": SAMPLE},),
            purpose="reply",
            temperature=0,
            max_output_tokens=min(128, spec.max_output_tokens),
            timeout_s=min(30, spec.timeout_s),
        ),
        choice["effort"],
    )
    meta = dict(provider=spec.name, model=spec.model_id, stage="check", purpose="trial")
    worklog.trial(path, owner, uid, "running", meta)
    state = "failed"
    try:
        with (
            httpx.Client(trust_env=False, follow_redirects=False) as http,
            closing(OpenAICompatClient(client=http)) as client,
        ):
            result = client.complete(request)
        usage = usage_summary(result.usage)
        meta["usage"] = {
            k: usage[k]
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(usage.get(k)) is int and usage[k] >= 0
        }
        if result.text.strip():
            state = "completed"
    except Exception:
        # Do not return vendor diagnostics, request headers, or echoed prompt content.
        pass
    finally:
        meta["elapsed_ms"] = max(0, round((time.monotonic() - start) * 1000))
        worklog.trial(path, owner, uid, state, meta)
        events.emit(
            "模型",
            "连接测试" + ("成功" if state == "completed" else "未通过"),
            metrics={
                "服务": spec.name,
                "模型": spec.model_id,
                "耗时": events.elapsed(start),
            },
            level="INFO" if state == "completed" else "WARNING",
        )
    if state != "completed":
        raise StudioError(
            "测试没有得到有效文本。请核对地址、模型 ID、认证和思考设置。", 502
        )
    return dict(ok=True, **meta)


def _probe_features(value):
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(not isinstance(item, str) or item not in _ALLOWED_FEATURES for item in value)
    ):
        raise StudioError("请选择有效的探测项目。")
    # Deduplicate before probing: repeated names never enlarge the two-request budget.
    return tuple(dict.fromkeys(value))


def _safe_metrics(raw, keys, *, bool_keys=()):
    if not isinstance(raw, Mapping):
        return {}
    result = {}
    for key in keys:
        if key not in raw:
            continue
        value = raw[key]
        if key in bool_keys:
            if type(value) is bool:
                result[key] = value
        elif value is None:
            result[key] = None
        elif type(value) in (int, float) and math.isfinite(float(value)):
            result[key] = value
    return result


def _safe_timings(raw):
    result = _safe_metrics(raw, _TIMING_KEYS)
    if isinstance(raw, Mapping) and type(raw.get("completed")) is bool:
        result["completed"] = raw["completed"]
    return result


def _safe_detail(raw):
    if not isinstance(raw, Mapping):
        return {}
    result = {}
    for key in _DETAIL_STRINGS:
        value = raw.get(key)
        if isinstance(value, str) and _DETAIL_TOKEN.fullmatch(value):
            result[key] = value
    for key in _DETAIL_BOOLS:
        value = raw.get(key)
        if type(value) is bool:
            result[key] = value
    for key in _DETAIL_COUNTS:
        value = raw.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
    if "usage" in raw:
        result["usage"] = _safe_metrics(raw.get("usage"), _USAGE_KEYS)
    if "timings" in raw:
        result["timings"] = _safe_timings(raw.get("timings"))
    if "timeouts" in raw:
        result["timeouts"] = _safe_metrics(raw.get("timeouts"), _TIMEOUT_KEYS)
    return result


def _safe_status_view(raw):
    """Return only status metadata safe for the admin; never an address, key, message or raw body."""
    if not isinstance(raw, Mapping):
        raise StudioError("能力状态格式无效。", 503)
    raw_features = raw.get("features") if isinstance(raw.get("features"), Mapping) else {}
    features = {}
    for name in capabilities.PROBE_FEATURES:
        item = raw_features.get(name) if isinstance(raw_features.get(name), Mapping) else {}
        status = item.get("status")
        if status not in _ALLOWED_STATUSES:
            status = capabilities.UNKNOWN
        source = item.get("source")
        if source not in _ALLOWED_SOURCES:
            source = "unknown"
        probe_status = item.get("probe_status")
        if probe_status not in capabilities.MEASURED_STATUSES:
            probe_status = None
        declared = item.get("declared") if type(item.get("declared")) is bool else None
        elapsed = item.get("elapsed_ms")
        if type(elapsed) is not int or elapsed < 0:
            elapsed = None
        features[name] = dict(
            status=status,
            declared=declared,
            source=source,
            probe_status=probe_status,
            detail=_safe_detail(item.get("detail")),
            elapsed_ms=elapsed,
            timings=_safe_timings(item.get("timings")),
        )
    def text(key):
        value = raw.get(key)
        return value if isinstance(value, str) else None

    return dict(
        service=text("service") or "",
        model_id=text("model_id") or "",
        config_version=text("config_version") or "",
        config_fingerprint=text("config_fingerprint") or "",
        probe_version=text("probe_version"),
        observed_at=text("observed_at"),
        matched=raw.get("matched") is True,
        features=features,
    )


def _authorized_choice(cfg, path, body, *, work_conn=None, decrypt=False):
    """Resolve one requested row strictly from the account's authorized service catalog."""
    name = body["name"]
    with open_readonly(path) as world:
        world.execute("BEGIN")
        owner = worklog.identity(world, body["account"])
        secret_names = {name} if decrypt else ()
        if work_conn is not None:
            combined = catalog.overlay(cfg, work_conn, owner, decrypt=secret_names)
        else:
            with worklog.open_work(path) as conn:
                combined = catalog.overlay(cfg, conn, owner, decrypt=secret_names)
    registry = {s["name"]: s["version"] for s in combined.get("llm.managed", [])}
    if registry.get(name, 0) != body["version"]:
        raise worklog.Conflict("服务已变更，请刷新后重新核对。")
    entries = preferences.providers(combined)
    spec = entries.get(name)
    if not spec:
        raise StudioError("此服务不可用，请先启用。")
    selected = routing.normalize([body["choice"]], entries, combined)[0]
    if not isinstance(selected, dict) or selected["provider"] != name:
        raise StudioError("测试参数与所选服务不符。")
    resolved = routing.resolve_row(selected, entries)
    return owner, replace(
        resolved,
        base_url=catalog.endpoint(resolved.base_url, port=cfg.get("admin.port")),
    )


def _same_bound_target(
    cfg, path, body, owner, binding, *, message, expected_spec=None, work_conn=None
):
    try:
        current_owner, current_spec = _authorized_choice(
            cfg, path, body, work_conn=work_conn, decrypt=True
        )
    except (ValueError, StudioError) as exc:
        raise worklog.Conflict(message) from exc
    current = CapabilityBinding.from_spec(
        current_spec, config_version=str(body["version"])
    )
    if (
        current_owner != owner
        or current != binding
        or (expected_spec is not None and current_spec != expected_spec)
    ):
        raise worklog.Conflict(message)
    return current_spec


def _capabilities(cfg, path, body):
    owner, spec = _authorized_choice(cfg, path, body)
    version = str(body["version"])
    record = None
    try:
        with worklog.open_work(path) as conn:
            if conn is not None and worklog.exists(
                conn, capabilities.SCOPED_OBSERVATION_TABLE
            ):
                record = CapabilityStore(conn=conn, owner=owner).latest(
                    spec, config_version=version
                )
    except CapabilityStoreError as exc:
        raise StudioError("无法读取能力观测记录，请稍后重试。", 503) from exc
    return dict(
        view=_safe_status_view(
            capabilities.capability_view(spec, record, config_version=version)
        ),
        managed=bool(spec.managed_endpoint),
    )


def _probe_capabilities(cfg, path, body):
    features = _probe_features(body["features"])
    version = str(body["version"])
    owner, spec = _authorized_choice(cfg, path, body, decrypt=True)
    binding = CapabilityBinding.from_spec(spec, config_version=version)
    before_message = "账号或服务配置在探测前发生变化，未发送探测请求，请重新核对后再探测。"
    after_message = "账号或服务配置在探测期间发生变化，本次结果未保存，请重新核对后再探测。"
    spec = _same_bound_target(
        cfg, path, body, owner, binding, message=before_message, expected_spec=spec
    )
    # No world/worklog transaction is open across destination checks or probe I/O.
    catalog.verify_destination(spec.base_url)
    # DNS/validation can take time; recheck once more immediately before the outbound call.
    spec = _same_bound_target(
        cfg, path, body, owner, binding, message=before_message, expected_spec=spec
    )
    budget = min(PROBE_TIMEOUT_CAP, float(spec.timeout_s))
    sent_requests = [0]

    def recheck_before_request():
        # Runs at each fixed outbound boundary inside CapabilityProber; this closure is internal only.
        message = before_message if sent_requests[0] == 0 else after_message
        _same_bound_target(
            cfg,
            path,
            body,
            owner,
            binding,
            message=message,
            expected_spec=spec,
        )
        sent_requests[0] += 1

    with httpx.Client(trust_env=False, follow_redirects=False) as http:
        with closing(OpenAICompatClient(client=http)) as client:
            record = CapabilityProber(client=client).probe(
                spec,
                features=features,
                config_version=version,
                timeout_s=budget,
                before_request=recheck_before_request,
            )
    if not isinstance(record, CapabilityRecord) or record.binding != binding:
        raise worklog.Conflict(after_message)
    _same_bound_target(
        cfg, path, body, owner, binding, message=after_message, expected_spec=spec
    )
    try:
        with worklog.open_work(path, write=True) as conn:
            current = _same_bound_target(
                cfg,
                path,
                body,
                owner,
                binding,
                message=after_message,
                expected_spec=spec,
                work_conn=conn,
            )
            # Caller-owned setup: only this explicitly confirmed probe initializes the scoped table.
            conn.execute(capabilities.SCOPED_OBSERVATION_SCHEMA_SQL)
            CapabilityStore(conn=conn, owner=owner).save(record)
            raw = capabilities.capability_view(
                current, record, config_version=version
            )
    except CapabilityStoreError as exc:
        raise StudioError("无法保存能力观测记录，请检查工作库。", 503) from exc
    return dict(view=_safe_status_view(raw), recorded=True)


def dispatch(cfg, action, body, *, governance_scope=None):
    if governance_scope is not None and action not in {"save", "models"}:
        raise StudioError("不支持这项管理操作。", 403)
    if (
        action not in INPUTS
        or set(body) != INPUTS[action]
        or body.get("confirm") is not True
        or type(body.get("version")) is not int
        or not isinstance(body.get("name"), str)
    ):
        raise StudioError("请核对服务参数并确认操作。")
    path = db_path(cfg, "paths.world_db")
    account = body["account"]
    name = body["name"]
    if action == "capabilities":
        return _capabilities(cfg, path, body)
    if action == "probe":
        return _probe_capabilities(cfg, path, body)
    with open_readonly(path) as world:
        world.execute("BEGIN")
        if governance_scope is None:
            owner = worklog.identity(world, account)
        else:
            # Check the selected room in the same snapshot used to resolve the owner.
            room, expected_owner, expected_binding = governance_scope
            try:
                owner, binding = worklog.identity(world, account, room)
            except ValueError:
                raise StudioError("请重新选择已授权的账号和群。", 403) from None
            if (owner, binding) != (expected_owner, expected_binding):
                raise StudioError("账号或群已变化，请重新选择。", 403)
        if action == "save":
            with worklog.open_work(path, write=True) as conn:
                version = catalog.save(
                    conn,
                    cfg,
                    owner,
                    name=name,
                    version=body["version"],
                    settings=body["settings"],
                    secret=body["secret"],
                    enabled=body["enabled"],
                )
            return dict(version=version)
        with worklog.open_work(path) as conn:
            combined = catalog.overlay(cfg, conn, owner, decrypt={name})
        registry = {s["name"]: s["version"] for s in combined.get("llm.managed", [])}
        if governance_scope is not None and (combined is cfg or name not in registry):
            raise StudioError("请选择当前账号已登记的服务。", 403)
        if registry.get(name, 0) != body["version"]:
            raise worklog.Conflict("服务已变更，请刷新后重新核对。")
        entries = preferences.providers(combined)
        spec = entries.get(name)
        if not spec:
            raise StudioError("此服务不可用，请先启用。")
        if action != "models":
            selected = routing.normalize([body["choice"]], entries, combined)[0]
            if not isinstance(selected, dict) or selected["provider"] != name:
                raise StudioError("测试参数与所选服务不符。")
            bound = ["check", signature(owner, spec, body["version"]), selected, SAMPLE]
            spec = routing.resolve_row(selected, entries)
            if action == "check":
                return dict(
                    ticket=_ticket(bound),
                    text=SAMPLE,
                    timeout=min(30, spec.timeout_s),
                    output=min(128, spec.max_output_tokens),
                )
            uid = _ticket(bound, body["ticket"])
    # No operator/network wait inside the world or worklog transactions.
    spec = replace(
        spec, base_url=catalog.endpoint(spec.base_url, port=cfg.get("admin.port"))
    )
    with events.bind(account=account):
        if action == "models":
            limits = []
            models = catalog.discover(spec, limits=limits)
            keys = credentials(combined)
            result = dict(models=[routing.model_id(m, keys) for m in models])
            if limits:
                result["limits"] = limits
            return result
        catalog.verify_destination(spec.base_url)
        return _test(path, owner, uid, spec, selected)
