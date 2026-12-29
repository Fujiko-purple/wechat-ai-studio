"""成功事件记忆稿的真实模型适配器（R6）。

仅把 memory_drafts 注入的 call(request) 绑定到账号/群已明确配置的 judge/draft 单个候选：
复用 OpenAICompatClient / ProviderSpec，按需通过 catalog.overlay 解密并解析实际配置；
适配器自身不重试、不切换备用、不做后台调度或页面。固定目标只存活于每轮单任务适配器生命周期，
close()/上下文退出后清除，下一批 process_pending(limit=1) 应创建新的适配器。
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
import json
import math
import sqlite3
import time

from ..context.router import estimate_tokens
from ..llm import catalog, routing
from ..llm.providers import OpenAICompatClient
from ..llm.types import CompletionRequest
from ..pipeline import preferences
from ..storage import db, worklog
from ..storage.jobs import current_ms
from . import memory_drafts

_STAGE_ROLE = {"judge": "screen", "draft": "curator"}
_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
_FORBIDDEN_TOOL_KEYS = frozenset({"tools", "tool_choice", "functions", "function_call"})
_IDENTITY_KEYS = (
    "event_id", "turn_id", "account_scope_id", "group_scope_id", "owner", "audience",
)


class MemoryModelError(RuntimeError):
    """真实记忆适配器拒绝当前请求；code 为稳定的内部原因，不包含凭据或地址。"""

    def __init__(self, message, code="memory_model_refused", *, usage=None):
        super().__init__(message)
        self.code = code
        self.usage = dict(usage) if isinstance(usage, Mapping) else {}


def _refuse(message, code, *, usage=None):
    raise MemoryModelError(message, code, usage=usage)


def _provider_digest(spec):
    try:
        return worklog.digest([
            "memory-model-provider-v1", spec.name, spec.model_id,
            spec.context_window, spec.max_output_tokens, spec.base_url,
            spec.api_key_env, spec.api_key, spec.supports_streaming, spec.timeout_s,
            spec.managed_endpoint, spec.use_streaming, spec.connect_timeout_s,
            spec.first_response_timeout_s, spec.stall_timeout_s,
            dict(spec.extra), dict(spec.declared_capabilities),
        ])
    except (TypeError, ValueError, RecursionError):
        _refuse("模型服务配置无法形成稳定指纹，拒绝外发。", "service_unavailable")


def _matched_applied_row(rows, index, provider, model, base_spec):
    if not isinstance(rows, list) or index >= len(rows):
        return None
    row = rows[index]
    if isinstance(row, str):
        return row if row == provider and base_spec.model_id == model else None
    if isinstance(row, Mapping) and row.get("provider") == provider and row.get("model") == model:
        return row
    return None


def _slot_routing_row(base_spec, entry, matched, memory_max_output_tokens=None):
    """合成记忆候选的有效行：服务、专用记忆参数与匹配账号行取最小，绝不扩大任何授权。"""
    timeout = entry["timeout_ms"] / 1000.0
    window = base_spec.context_window
    output = base_spec.max_output_tokens
    effort = "default"
    optional = {}
    service_timeout = base_spec.timeout_s
    if (isinstance(service_timeout, (int, float)) and not isinstance(service_timeout, bool)
            and math.isfinite(float(service_timeout)) and float(service_timeout) > 0):
        timeout = min(timeout, float(service_timeout))
    if type(memory_max_output_tokens) is int and memory_max_output_tokens > 0:
        output = min(output, memory_max_output_tokens)
    if isinstance(matched, Mapping):
        account_timeout = matched.get("timeout")
        if (isinstance(account_timeout, (int, float)) and not isinstance(account_timeout, bool)
                and math.isfinite(float(account_timeout)) and float(account_timeout) > 0):
            timeout = min(timeout, float(account_timeout))
        account_window = matched.get("window")
        if type(account_window) is int and account_window > 0:
            window = min(window, account_window)
        account_output = matched.get("output")
        if type(account_output) is int and account_output > 0:
            output = min(output, account_output)
        if routing.accepts_effort(base_spec, entry["model"], matched.get("effort")):
            effort = matched["effort"]
        for key in routing.OPTIONAL_FIELDS:
            if key in matched:
                optional[key] = matched[key]
    row = {
        "provider": entry["provider"],
        "model": entry["model"],
        "timeout": timeout,
        "window": window,
        "output": output,
        "effort": effort,
    }
    row.update(optional)
    return row


def _sanitize_spec(spec):
    extra = {key: value for key, value in dict(spec.extra).items() if key not in _FORBIDDEN_TOOL_KEYS}
    return replace(spec, extra=extra) if len(extra) != len(spec.extra) else spec


def _validate_json_object(text, *, usage=None):
    body = text.strip()
    if body.startswith("```"):
        parts = body.splitlines()
        if len(parts) >= 3 and parts[-1].strip() == "```":
            body = "\n".join(parts[1:-1]).strip()
    try:
        value = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        _refuse("模型响应不是 JSON 文本。", "response_not_json", usage=usage)
    if not isinstance(value, dict):
        _refuse("模型响应的 JSON 文本不是对象。", "response_not_json", usage=usage)


def _usage_payload(usage):
    if usage is None:
        return {}
    if isinstance(usage, Mapping):
        source = usage
    else:
        source = {key: getattr(usage, key, None) for key in _USAGE_KEYS}
    result = {}
    for key in _USAGE_KEYS:
        value = source.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            result[key] = value
        elif isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
            result[key] = int(value)
    return result


def _validate_request(request):
    if not isinstance(request, Mapping):
        _refuse("记忆模型请求必须是对象。", "request_invalid")
    stage = request.get("stage")
    if not isinstance(stage, str) or stage not in _STAGE_ROLE:
        _refuse("未知的记忆模型阶段。", "request_invalid")
    index = request.get("candidate_index")
    if type(index) is not int or index < 0:
        _refuse("候选位置编号无效。", "request_invalid")
    event_id = request.get("event_id")
    if (not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 200
            or "\x00" in event_id):
        _refuse("成功事件标识无效。", "request_invalid")
    turn_id = request.get("turn_id")
    account = request.get("account_scope_id")
    group = request.get("group_scope_id")
    if type(turn_id) is not int or turn_id <= 0:
        _refuse("轮次编号无效。", "request_invalid")
    if type(account) is not int or account <= 0 or type(group) is not int or group <= 0:
        _refuse("账号或群范围无效。", "request_invalid")
    revision = request.get("config_revision")
    if type(revision) is not int or revision < 0:
        _refuse("配置版本无效。", "request_invalid")
    provider = request.get("provider")
    model = request.get("model")
    for value in (provider, model):
        if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
            _refuse("候选服务或模型标识无效。", "request_invalid")
    timeout_ms = request.get("timeout_ms")
    if type(timeout_ms) is not int or timeout_ms <= 0:
        _refuse("候选超时设置无效。", "request_invalid")
    remaining_ms = request.get("remaining_ms")
    if type(remaining_ms) is not int:
        _refuse("剩余时限无效。", "request_invalid")
    if remaining_ms <= 0:
        _refuse("本轮剩余时限已用尽，拒绝外发。", "deadline_exceeded")
    temperature = request.get("temperature")
    if (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
            or not math.isfinite(float(temperature))):
        _refuse("温度参数无效。", "request_invalid")
    max_output_tokens = request.get("max_output_tokens")
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        _refuse("最大输出设置无效。", "request_invalid")
    messages = request.get("messages")
    if not isinstance(messages, (list, tuple)) or not messages:
        _refuse("模型消息无效。", "request_invalid")
    copied = []
    for message in messages:
        if (not isinstance(message, Mapping) or not isinstance(message.get("role"), str)
                or not isinstance(message.get("content"), str)):
            _refuse("模型消息结构无效。", "request_invalid")
        copied.append(dict(message))
    return {
        "stage": stage, "candidate_index": index, "event_id": event_id, "turn_id": turn_id,
        "account_scope_id": account, "group_scope_id": group, "config_revision": revision,
        "provider": provider, "model": model, "timeout_ms": timeout_ms, "remaining_ms": remaining_ms,
        "temperature": float(temperature), "max_output_tokens": max_output_tokens,
        "messages": tuple(copied),
    }


class MemoryModelAdapter:
    """把 process_pending 的单个候选请求绑定到服务端实际的记忆模型链位置。

    适配器只执行当前候选一次；失败原样上抛，不自行重试或 failover。它固定一个事件的本轮目标，
    每个适配器实例只服务该事件（下一批任务应创建新适配器并在 with/close 中结束）。
    """

    def __init__(self, cfg, world_path, *, client=None, transport=None, now=None, monotonic=None, env=None):
        if cfg is None or not (isinstance(world_path, (str, bytes)) or hasattr(world_path, "__fspath__")):
            raise ValueError("需要 Studio 配置与世界库路径。")
        if client is not None and transport is not None:
            raise ValueError("注入客户端与回环 transport 只能选择一种。")
        self._cfg = cfg
        self._world_path = str(world_path)
        self._client = client
        self._owns_client = False
        self._transport = transport
        self._env = env
        if now is None:
            self._now = current_ms
        elif callable(now):
            self._now = now
        else:
            self._now = lambda: now
        self._monotonic = monotonic or time.monotonic
        self._pinned = None
        self._closed = False

    @property
    def closed(self):
        return self._closed

    @property
    def pinned_event_id(self):
        return self._pinned["event_id"] if self._pinned is not None else None

    def __enter__(self):
        if self._closed:
            _refuse("记忆模型适配器已关闭。", "adapter_closed")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        """幂等关闭：清空固定目标并释放自建客户端；注入客户端仍归调用方。"""
        self._pinned = None
        self._closed = True
        client = self._client
        owned = self._owns_client
        self._client = None
        self._owns_client = False
        self._transport = None
        self._env = None
        if owned and client is not None:
            client.close()

    def _get_client(self):
        if self._closed:
            _refuse("记忆模型适配器已关闭。", "adapter_closed")
        if self._client is None:
            import httpx
            http = httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False)
            self._client = OpenAICompatClient(client=http, env=self._env)
            self._owns_client = True
        return self._client

    def _clock_ms(self):
        try:
            value = self._now()
        except Exception as exc:
            raise MemoryModelError("无法读取当前时钟。", "state_unavailable") from exc
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value))):
            _refuse("当前时钟无效。", "state_unavailable")
        return int(value)

    def _elapsed(self, started):
        try:
            value = self._monotonic()
        except Exception as exc:
            raise MemoryModelError("无法读取单调时钟。", "state_unavailable") from exc
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value))):
            _refuse("单调时钟无效。", "state_unavailable")
        return max(0.0, float(value) - float(started))

    def _resolve_state(self, req):
        now_ms = self._clock_ms()
        try:
            world = db.connect(self._world_path, readonly=True)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise MemoryModelError("无法读取世界库。", "state_unavailable") from exc
        with closing(world):
            try:
                owner, audience = worklog.identity(world, req["account_scope_id"], req["group_scope_id"])
            except ValueError:
                _refuse("当前账号或群授权不可用。", "scope_denied")
            except sqlite3.Error as exc:
                raise MemoryModelError("无法核对账号群授权。", "state_unavailable") from exc
            try:
                with worklog.open_work(self._world_path) as log:
                    if log is None or not all(worklog.exists(log, name) for name in
                                             ("memory_events", "memory_jobs", "memory_settings")):
                        _refuse("服务端记忆任务状态不存在。", "event_invalid")
                    return self._read_bound_state(world, log, req, owner, audience, now_ms)
            except MemoryModelError:
                raise
            except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, RecursionError) as exc:
                raise MemoryModelError("无法读取服务端记忆任务状态。", "state_unavailable") from exc

    def _read_bound_state(self, world, log, req, owner, audience, now_ms):
        event_id = req["event_id"]
        account, group = req["account_scope_id"], req["group_scope_id"]
        job_row = log.execute("SELECT * FROM memory_jobs WHERE event_id=?", (event_id,)).fetchone()
        if job_row is None:
            _refuse("服务端没有对应的记忆任务。", "event_invalid")
        job = dict(job_row)
        if job["owner"] != owner or job["audience"] != audience:
            _refuse("记忆任务身份与当前账号群不一致。", "identity_changed")
        if (job["turn_id"] != req["turn_id"] or job["account_scope_id"] != account
                or job["group_scope_id"] != group):
            _refuse("记忆任务事件范围与请求不一致。", "event_invalid")
        if job["status"] != "running":
            _refuse("记忆任务当前不持有可消费的运行中租约。", "lease_changed")
        token = job["lease_token"]
        if not isinstance(token, str) or not token:
            _refuse("记忆任务租约代次无效。", "lease_changed")
        lease_until = job["lease_until_ms"]
        if type(lease_until) is not int or lease_until <= now_ms:
            _refuse("记忆任务租约已过期，拒绝外发。", "lease_expired")
        settings_row = log.execute("SELECT * FROM memory_settings WHERE owner=? AND audience=?",
                                   (owner, audience)).fetchone()
        if settings_row is None:
            _refuse("本群记忆设置不存在或未启用。", "settings_changed")
        settings = dict(settings_row)
        if not bool(settings["enabled"]):
            _refuse("成功事件记忆稿已关闭，拒绝外发。", "settings_disabled")
        if bool(settings["paused"]):
            _refuse("成功事件记忆稿已暂停，拒绝外发。", "settings_paused")
        revision = settings["revision"]
        if (type(revision) is not int or revision != req["config_revision"]
                or job["settings_revision"] != revision):
            _refuse("记忆设置版本已变化，拒绝外发。", "settings_changed")
        signature = settings["signature"]
        if not isinstance(signature, str) or not signature or job["signature"] != signature:
            _refuse("记忆设置签名不一致，拒绝外发。", "settings_changed")
        try:
            params = json.loads(settings["params_json"])
            chains = json.loads(settings["chain_json"])
        except (TypeError, ValueError, RecursionError):
            _refuse("记忆设置内容无效。", "settings_changed")
        if not isinstance(params, Mapping):
            _refuse("记忆提示参数无效。", "settings_changed")
        temperature = params.get("temperature")
        max_output = params.get("max_output_tokens")
        if (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
                or not math.isfinite(float(temperature)) or type(max_output) is not int or max_output <= 0):
            _refuse("记忆提示参数无效。", "settings_changed")
        if temperature != req["temperature"] or max_output != req["max_output_tokens"]:
            _refuse("请求的生成参数与服务端记忆设置不一致。", "request_invalid")
        self._validate_chains(chains)
        rows = chains[req["stage"]]
        if req["candidate_index"] >= len(rows):
            _refuse("请求的候选位置不在已配置记忆链内。", "candidate_mismatch")
        entry = rows[req["candidate_index"]]
        if entry["provider"] != req["provider"] or entry["model"] != req["model"]:
            _refuse("请求的服务或模型与实际记忆链候选不一致。", "candidate_mismatch")
        event_row = log.execute("SELECT payload_json FROM memory_events WHERE event_id=?",
                                (event_id,)).fetchone()
        if event_row is None:
            _refuse("服务端成功事件不存在。", "event_invalid")
        try:
            stored_event = json.loads(event_row["payload_json"])
        except (TypeError, ValueError, RecursionError):
            _refuse("服务端成功事件内容无效。", "event_invalid")
        if (not isinstance(stored_event, dict) or stored_event.get("event_id") != event_id
                or stored_event.get("turn_id") != req["turn_id"]
                or stored_event.get("account_scope_id") != account
                or stored_event.get("group_scope_id") != group):
            _refuse("服务端成功事件与请求不一致。", "event_invalid")
        try:
            verified = memory_drafts.verify_confirmed(world, req["turn_id"])
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            _refuse("无法复核可靠投递事件。", "event_invalid")
        if not verified.get("ok") or verified.get("event") != stored_event:
            _refuse("可靠投递事件已失效或内容变化。", "event_invalid")
        snapshot, infos = self._build_targets(log, owner, audience, settings, chains, params)
        snapshot.update({
            "event_id": event_id, "turn_id": req["turn_id"],
            "account_scope_id": account, "group_scope_id": group,
            "owner": owner, "audience": audience,
            "lease_token": token,
        })
        return snapshot, infos

    @staticmethod
    def _validate_chains(chains):
        if not isinstance(chains, Mapping) or set(chains) != {"judge", "draft"}:
            _refuse("记忆模型链配置无效。", "settings_changed")
        for stage in ("judge", "draft"):
            rows = chains.get(stage)
            if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
                _refuse("记忆模型链位置数量无效。", "settings_changed")
            for entry in rows:
                if (not isinstance(entry, Mapping) or set(entry) != {"provider", "model", "timeout_ms"}
                        or not isinstance(entry["provider"], str) or not entry["provider"].strip()
                        or not isinstance(entry["model"], str) or not entry["model"].strip()
                        or type(entry["timeout_ms"]) is not int or not 100 <= entry["timeout_ms"] <= 600000):
                    _refuse("记忆模型链位置字段无效。", "settings_changed")
                if entry["provider"] == "injected":
                    _refuse("真实记忆适配器不支持 injected 模型位置。", "injected_not_supported")

    def _build_targets(self, log, owner, audience, settings, chains, params):
        used = tuple(sorted({entry["provider"] for rows in chains.values() for entry in rows}))
        try:
            combined = catalog.overlay(self._cfg, log, owner, decrypt=used)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError, sqlite3.Error) as exc:
            raise MemoryModelError("无法按账号读取模型服务配置。", "service_unavailable") from exc
        try:
            entries = preferences.providers(combined)
        except (ValueError, TypeError, OverflowError, AttributeError) as exc:
            raise MemoryModelError("模型服务配置无效。", "service_unavailable") from exc
        managed = {}
        for item in combined.get("llm.managed", []) or []:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                version = item.get("version")
                managed[item["name"]] = version if type(version) is int else 0
        active = None
        try:
            active = worklog.revision(log, owner, applied=True)
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            active = None
        applied_revision = active.get("revision") if isinstance(active, Mapping) and type(active.get("revision")) is int else 0
        applied_rows = {}
        if isinstance(active, Mapping) and active.get("action") == "activate":
            try:
                normalized = preferences.normalize(active.get("value"), combined, saved=True)
                applied_rows = preferences.effective(normalized, combined)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError, sqlite3.Error):
                applied_rows = {}
        memory_output_tokens = params.get("max_output_tokens")
        if type(memory_output_tokens) is not int or memory_output_tokens <= 0:
            _refuse("记忆输出上限无效。", "settings_changed")
        targets = {}
        infos = {}
        for stage in ("judge", "draft"):
            role = _STAGE_ROLE[stage]
            account_rows = applied_rows.get(role)
            for index, entry in enumerate(chains[stage]):
                provider, model, timeout_ms = entry["provider"], entry["model"], entry["timeout_ms"]
                base_spec = entries.get(provider)
                if base_spec is None:
                    _refuse("记忆模型链引用的服务不可用。", "service_unavailable")
                service_timeout = base_spec.timeout_s
                if (isinstance(service_timeout, bool) or not isinstance(service_timeout, (int, float))
                        or not math.isfinite(float(service_timeout)) or float(service_timeout) <= 0):
                    _refuse("模型服务时限无效。", "service_unavailable")
                matched = _matched_applied_row(account_rows, index, provider, model, base_spec)
                slot_row = _slot_routing_row(base_spec, entry, matched, memory_output_tokens)
                try:
                    resolved = routing.resolve_row(slot_row, entries)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise MemoryModelError("记忆模型位置无法解析。", "service_unavailable") from exc
                try:
                    base_url = catalog.endpoint(resolved.base_url, port=self._cfg.get("admin.port"))
                except (ValueError, TypeError, AttributeError) as exc:
                    raise MemoryModelError("模型服务地址未通过校验。", "destination_invalid") from exc
                spec = replace(resolved, base_url=base_url)
                digest = _provider_digest(spec)
                version = managed.get(provider, 0)
                is_managed = provider in managed
                target = {
                    "provider": provider, "model": model, "timeout_ms": timeout_ms,
                    "service_version": version, "managed": is_managed,
                    "spec_digest": digest,
                    "fingerprint": worklog.digest(["memory-slot-target-v1", provider, model,
                                                   timeout_ms, version, is_managed, digest]),
                }
                targets["%s:%d" % (stage, index)] = target
                infos[(stage, index)] = {
                    "spec": spec,
                    "service_timeout_s": float(service_timeout),
                    "row_timeout_s": float(resolved.timeout_s),
                    "max_output_tokens": int(resolved.max_output_tokens),
                    "context_window": int(resolved.context_window),
                    "effort": slot_row["effort"],
                }
        try:
            snapshot = {
                "settings_revision": settings["revision"],
                "settings_signature": settings["signature"],
                "chain_digest": worklog.digest(["memory-chains-v1", chains]),
                "applied_revision": applied_revision,
                "targets": targets,
            }
        except (TypeError, ValueError, RecursionError) as exc:
            raise MemoryModelError("记忆目标无法形成稳定指纹。", "service_unavailable") from exc
        return snapshot, infos

    def _pin_or_check(self, snapshot):
        if self._pinned is None:
            self._pinned = snapshot
            return
        pinned = self._pinned
        if snapshot["event_id"] != pinned["event_id"]:
            _refuse("每个适配器每轮只消费一个事件；下一批请创建新的适配器。", "event_scope_exhausted")
        if snapshot["lease_token"] != pinned["lease_token"]:
            _refuse("记忆任务租约代次已变化，拒绝继续外发。", "lease_changed")
        for key in _IDENTITY_KEYS:
            if snapshot[key] != pinned[key]:
                _refuse("账号群身份或事件在本轮消费期间发生变化，拒绝继续外发。", "identity_changed")
        if snapshot != pinned:
            _refuse("本轮固定的模型配置或服务目标已变化，拒绝继续外发。", "target_changed")

    @staticmethod
    def _same_or_refuse(first, second):
        if second["lease_token"] != first["lease_token"]:
            _refuse("记忆任务租约代次在发送前发生变化，拒绝外发。", "lease_changed")
        for key in _IDENTITY_KEYS:
            if second[key] != first[key]:
                _refuse("账号群身份或事件在发送前发生变化，拒绝外发。", "identity_changed")
        if second != first:
            _refuse("模型配置或服务目标在发送前发生变化，拒绝外发。", "target_changed")

    def __call__(self, request):
        if self._closed:
            _refuse("记忆模型适配器已关闭。", "adapter_closed")
        started = self._monotonic()
        req = _validate_request(request)
        first_snapshot, first_infos = self._resolve_state(req)
        self._pin_or_check(first_snapshot)
        key = (req["stage"], req["candidate_index"])
        if key not in first_infos:
            _refuse("请求的候选位置不在已配置记忆链内。", "candidate_mismatch")
        try:
            catalog.verify_destination(first_infos[key]["spec"].base_url)
        except (catalog.CatalogError, ValueError, OSError) as exc:
            raise MemoryModelError("模型服务地址校验未通过。", "destination_invalid") from exc
        second_snapshot, second_infos = self._resolve_state(req)
        self._same_or_refuse(first_snapshot, second_snapshot)
        info = second_infos[key]
        context_window = info["context_window"]
        output_limit = min(req["max_output_tokens"], info["max_output_tokens"])
        if (type(context_window) is not int or context_window <= 0
                or type(output_limit) is not int or output_limit <= 0):
            _refuse("候选有效窗口或输出上限无效。", "service_unavailable")
        estimated_input = 12 + sum(
            estimate_tokens(message.get("content") or "") + 8 for message in req["messages"])
        if estimated_input + output_limit >= context_window:
            _refuse("候选输入与输出预计超过账号行、服务与记忆参数允许的有效窗口，拒绝外发且不裁剪。",
                    "context_window_exceeded")
        budget = min(info["service_timeout_s"], info["row_timeout_s"],
                     req["timeout_ms"] / 1000.0, req["remaining_ms"] / 1000.0)
        if not math.isfinite(budget) or budget <= 0:
            _refuse("候选总时限无效。", "deadline_exceeded")
        elapsed = self._elapsed(started)
        remaining_s = budget - elapsed
        if remaining_s <= 0:
            _refuse("校验耗时已耗尽候选总时限，拒绝外发。", "deadline_exceeded")
        spec = _sanitize_spec(info["spec"])
        completion = CompletionRequest(
            messages=req["messages"],
            spec=spec,
            purpose=_STAGE_ROLE[req["stage"]],
            temperature=req["temperature"],
            max_output_tokens=output_limit,
            timeout_s=remaining_s,
            extra={"response_format": {"type": "json_object"}},
        )
        completion = routing.requested_effort(completion, info.get("effort", "default"))
        client = self._get_client()
        result = client.complete(completion)
        return self._shape_result(result)

    @staticmethod
    def _shape_result(result):
        if result is None:
            _refuse("模型调用没有返回结果。", "response_invalid")
        if isinstance(result, Mapping):
            text = result.get("text")
            finish = result.get("finish_reason", "stop")
            usage = result.get("usage")
            temporary = result.get("temporary", False)
            truncated = result.get("truncated_by_model", False)
        else:
            text = getattr(result, "text", None)
            finish = getattr(result, "finish_reason", "stop")
            usage = getattr(result, "usage", None)
            temporary = getattr(result, "temporary", False)
            truncated = getattr(result, "truncated_by_model", False)
        known_usage = _usage_payload(usage)
        if bool(temporary) or bool(truncated) or finish in ("length", "max_tokens"):
            _refuse("模型响应被截断或未完成，拒绝采纳。", "response_truncated", usage=known_usage)
        if not isinstance(text, str) or not text.strip() or len(text) > 200000:
            _refuse("模型响应正文为空或过长。", "response_invalid", usage=known_usage)
        _validate_json_object(text, usage=known_usage)
        return {"text": text, "usage": known_usage}
