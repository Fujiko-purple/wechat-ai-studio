"""独立可配置的模型联网兜底链。

设计边界（ADR-033 §6）：
- 默认关闭，配置与旧 studio_search 分开保存在工作库表 studio_model_search。
- 只使用明确实现并声明的联网协议；“支持/不支持/未知”来自配置记录或显式探测，
  绝不按模型名称、服务名称或厂商名猜测。
- 普通模型生成的纯文本不算联网成功：必须由协议返回可核验的来源 URL，且正文非空，
  状态才是 ok；无来源/空结果/不支持/超时/错误分别返回明确状态。
- 独立调用必须注入 transport（测试用 httpx.MockTransport）；只有日常策略入口显式
  allow_network=True 才创建网络连接。所有请求复用已登记服务地址并核验目标。
- 失败、超时、空结果与取消的重复外发由 public_providers.PolicyChain 统一记录与抑制；
  本模块只执行一条模型兜底链并返回结构化诊断。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..core.logging import public_text
from ..llm import catalog
from ..llm.providers import parse_usage
from ..storage import local_secrets, worklog

PROTOCOLS = ("openai_chat_web_search_options", "openai_responses_web_search")
CAPABILITIES = ("unknown", "supported", "unsupported")
FAILURE_TTL = 60
MAX_MEMBERS = 6
CAP = 2_000_000
# OS DNS cannot be forcibly cancelled. At most two daemon checks may remain in
# progress after a caller leaves; no queued work, default executor, or HTTP here.
_DESTINATION_SLOTS = threading.BoundedSemaphore(2)


class _DestinationBusy(Exception):
    pass


class _GuardRejected(BaseException):
    """Carry the caller's cancellation unchanged past network-error handling."""


def _start_destination_check(url):
    if not _DESTINATION_SLOTS.acquire(blocking=False):
        raise _DestinationBusy()
    result = Future()

    def verify():
        error = None
        addresses = None
        try:
            addresses = catalog.resolve_destination(url)
        except BaseException as exc:
            error = exc
        finally:
            # A cancelled caller cannot release capacity while OS DNS still runs.
            _DESTINATION_SLOTS.release()
        if error is None:
            result.set_result(addresses)
        else:
            result.set_exception(error)

    try:
        threading.Thread(target=verify, name="studio-search-destination", daemon=True).start()
    except Exception:
        _DESTINATION_SLOTS.release()
        raise _DestinationBusy() from None
    return result


async def _verify_destination(url):
    result = _start_destination_check(url)
    while not result.done():
        await asyncio.sleep(0.01)
    return result.result()

FIELDS = frozenset({"enabled", "members", "total_timeout_ms"})
MEMBER_FIELDS = frozenset({"name", "service", "model", "protocol", "capability", "timeout"})

MODEL_DDL = """
CREATE TABLE IF NOT EXISTS studio_model_search(
  owner TEXT PRIMARY KEY,
  version INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  settings TEXT NOT NULL,
  updated INTEGER NOT NULL
) WITHOUT ROWID;
"""

_MODEL_ID = re.compile(r"[\w._:+@/() -]+")
_SERVICE = re.compile(r"[\w .+\-]{1,80}")
_MEMBER_NAME = re.compile(r"[\w .+\-]{1,40}")
_UNSUPPORTED_MARKERS = (
    "unsupported parameter",
    "unknown parameter",
    "unrecognized request argument",
    "extra inputs are not permitted",
    "unsupported field",
    "unknown field",
    "invalid parameter",
    "not supported",
)


def defaults():
    return dict(enabled=False, members=[], total_timeout_ms=30000)


def _clock():
    return int(time.time())


def _safe_model(value, secrets=()):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 180
        or value != value.strip()
        or not _MODEL_ID.fullmatch(value)
        or "://" in value
        or ".." in value
        or not (value[0].isalnum() or value[0] == "_")
        or public_text(value, secrets) != value
    ):
        raise ValueError("模型 ID 格式无效，不能含地址或密钥。")
    return value


def normalize(value, keys=()):
    """纯函数校验模型兜底配置；不解析凭据、不进行任何网络调用。"""
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("模型联网兜底配置字段不完整。")
    enabled = value["enabled"]
    members = value["members"]
    if type(enabled) is not bool or not isinstance(members, list) or len(members) > MAX_MEMBERS:
        raise ValueError("请核对模型联网兜底的启用状态与成员数量。")
    total = value["total_timeout_ms"]
    if type(total) is not int or not 1000 <= total <= 180000:
        raise ValueError("整条兜底链总时限需为 1 到 180 秒。")
    if enabled and not members:
        raise ValueError("启用模型联网兜底前至少配置一个成员。")
    names = set()
    result = []
    for row in members:
        if not isinstance(row, dict) or set(row) != MEMBER_FIELDS:
            raise ValueError("模型联网兜底成员字段不完整。")
        name, service, model = row["name"], row["service"], row["model"]
        if (
            not isinstance(name, str)
            or not _MEMBER_NAME.fullmatch(name)
            or name != name.strip()
            or name.casefold() in names
            or public_text(name, keys) != name
        ):
            raise ValueError("成员名称需唯一且为 1 到 40 字的普通文本。")
        if (
            not isinstance(service, str)
            or not _SERVICE.fullmatch(service)
            or service != service.strip()
            or public_text(service, keys) != service
        ):
            raise ValueError("请选择已登记的服务名称，不要在配置中填写地址或密钥。")
        model = _safe_model(model, keys)
        protocol = row["protocol"]
        capability = row["capability"]
        if not isinstance(protocol, str) or protocol not in ("", *PROTOCOLS):
            raise ValueError("未实现的联网协议不能写入配置。")
        if capability not in CAPABILITIES:
            raise ValueError("协议能力只能是未知、支持或不支持。")
        if capability == "supported" and protocol not in PROTOCOLS:
            raise ValueError("标记为支持时必须先选择明确实现的联网协议。")
        timeout = row["timeout"]
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise ValueError("单个模型成员超时需为 1 到 120 秒。")
        names.add(name.casefold())
        result.append(dict(name=name, service=service, model=model, protocol=protocol, capability=capability, timeout=timeout))
    return dict(enabled=enabled, members=result, total_timeout_ms=total)


def _table_exists(log):
    return log is not None and worklog.exists(log, "studio_model_search")


def current(log, owner):
    if not _table_exists(log):
        return 0, defaults(), 0
    row = log.execute(
        "SELECT version,epoch,settings FROM studio_model_search WHERE owner=?", (owner,)
    ).fetchone()
    if row is None:
        return 0, defaults(), 0
    try:
        value = json.loads(row[2])
    except (TypeError, ValueError) as exc:
        raise ValueError("模型联网兜底配置损坏，请重新保存。") from exc
    if not isinstance(value, dict):
        raise ValueError("模型联网兜底配置损坏，请重新保存。")
    return int(row[0]), value, int(row[1])


def save(log, owner, expected, value, keys=()):
    version, _, epoch = current(log, owner)
    if type(expected) is not int or expected != version:
        raise worklog.Conflict("模型联网兜底配置已更新，请刷新核对后再保存。")
    normalized = normalize(value, keys)
    log.execute(MODEL_DDL)
    new_version, new_epoch = version + 1, epoch + 1
    log.execute(
        """INSERT INTO studio_model_search(owner,version,epoch,settings,updated)
        VALUES(?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET version=excluded.version,
        epoch=excluded.epoch,settings=excluded.settings,updated=excluded.updated""",
        (owner, new_version, new_epoch, worklog.encode(normalized), _clock()),
    )
    return new_version


def view(log, owner, *, services=None):
    version, value, epoch = current(log, owner)
    return dict(
        version=version,
        epoch=epoch,
        enabled=value.get("enabled") is True,
        value=value,
        fields=sorted(FIELDS),
        member_fields=sorted(MEMBER_FIELDS),
        protocols=list(PROTOCOLS),
        capabilities=list(CAPABILITIES),
        defaults=defaults(),
        services=list(services) if services is not None else None,
    )


def set_capability(log, owner, expected, name, capability, protocol=None):
    """把显式探测/管理员确认的结果写回某成员；不凭模型名推断。"""
    if capability not in CAPABILITIES:
        raise ValueError("协议能力只能是未知、支持或不支持。")
    version, value, _ = current(log, owner)
    if type(expected) is not int or expected != version:
        raise worklog.Conflict("模型联网兜底配置已更新，请刷新核对后再保存。")
    members = [dict(item) for item in value.get("members", [])]
    hit = False
    for item in members:
        if item.get("name") == name:
            item["capability"] = capability
            if protocol is not None:
                item["protocol"] = protocol
            hit = True
            break
    if not hit:
        raise ValueError("未找到该模型成员。")
    return save(log, owner, version, dict(value, members=members))


@dataclass(frozen=True)
class ModelTarget:
    name: str
    service: str
    model: str
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    protocol: str = ""
    capability: str = "unknown"
    timeout: float = 20.0


def resolve_targets(cfg, log, owner, value):
    """把配置中的服务名解析成运行时目标（地址/密钥只在内存中使用）。"""
    if not isinstance(value, dict) or value.get("enabled") is not True:
        return []
    entries = {}
    if hasattr(cfg, "get"):
        for raw in cfg.get("llm.providers", []) or []:
            if isinstance(raw, dict):
                name = raw.get("provider") or raw.get("name")
                if isinstance(name, str):
                    entries[name] = raw
    targets = []
    for member in value.get("members", []):
        service = member["service"]
        base, secret = "", ""
        raw = entries.get(service)
        if raw:
            base = str(raw.get("base_url") or "")
            secret = str(raw.get("api_key") or "")
            if not secret and raw.get("api_key_env"):
                secret = os.environ.get(str(raw.get("api_key_env")), "")
        elif log is not None and worklog.exists(log, "studio_services"):
            try:
                row = log.execute(
                    "SELECT enabled,settings,protected FROM studio_services WHERE owner=? AND kind='model' AND name=?",
                    (owner, service),
                ).fetchone()
            except Exception:
                row = None
            if row is not None and row[0]:
                try:
                    info = json.loads(row[1])
                    base = str(info.get("address") or "")
                    if row[2]:
                        binding = worklog.digest(["studio-service-1", owner, "model", service, base])
                        secret = local_secrets.unseal(row[2], binding)
                except Exception:
                    base, secret = "", ""
        targets.append(
            ModelTarget(
                name=member["name"],
                service=service,
                model=member["model"],
                base_url=base,
                api_key=secret,
                protocol=member.get("protocol", ""),
                capability=member.get("capability", "unknown"),
                timeout=float(member.get("timeout", 20)),
            )
        )
    return targets


@dataclass(frozen=True)
class CapabilityDecision:
    status: str
    executable: bool
    reason: str
    protocol: str = ""


def assess(target):
    """只按显式配置判断协议能力；不查看模型名、服务名或返回文本。"""
    capability = target.capability
    protocol = target.protocol if target.protocol in PROTOCOLS else ""
    if capability == "unsupported":
        return CapabilityDecision("unsupported", False, "配置记录该成员不支持联网协议", protocol)
    if capability == "unknown":
        return CapabilityDecision("unknown", False, "协议能力未知，未发送请求", protocol)
    if capability == "supported":
        if protocol in PROTOCOLS:
            return CapabilityDecision("supported", True, "配置记录该成员支持所选联网协议", protocol)
        return CapabilityDecision("unknown", False, "已声明支持但未选择可执行的联网协议", "")
    return CapabilityDecision("unknown", False, "协议能力状态无效，按未知处理", "")


def _valid_base(raw):
    try:
        return catalog.endpoint(raw)
    except catalog.CatalogError:
        return ""


def _public_url(raw):
    if not isinstance(raw, str) or len(raw) > 1200 or any(c.isspace() or ord(c) < 32 for c in raw):
        return ""
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        if (
            not host
            or not host.isascii()
            or "." not in host
            or "@" in parts.netloc
            or "\\" in raw
            or parts.scheme not in ("https", "http")
            or parts.port not in (None, 443, 80)
            or host.endswith((".local", ".internal", ".localhost"))
        ):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            if not any(c.isalpha() for c in host):
                return ""
    except ValueError:
        return ""
    return raw


def _clean(value, cap):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:cap]


def _source(raw):
    if isinstance(raw, str):
        url, title, snippet, published = raw, "", "", ""
    elif isinstance(raw, dict):
        inner = raw.get("url_citation") if isinstance(raw.get("url_citation"), dict) else {}
        url = inner.get("url") or raw.get("url") or raw.get("uri") or raw.get("link") or ""
        title = inner.get("title") or raw.get("title") or raw.get("name") or ""
        snippet = raw.get("snippet") or raw.get("text") or raw.get("content") or raw.get("excerpt") or ""
        published = raw.get("published") or raw.get("publishedDate") or raw.get("date") or ""
    else:
        return None
    url = _public_url(url)
    if not url:
        return None
    return dict(
        url=url,
        title=_clean(title, 120),
        snippet=_clean(snippet, 500),
        published=_clean(published, 32),
    )


def _sources(candidates):
    rows = []
    if not isinstance(candidates, (list, tuple)):
        return rows
    for raw in candidates[:20]:
        item = _source(raw)
        if item and not any(old["url"] == item["url"] for old in rows):
            rows.append(item)
    return rows[:3]


def _chat_parse(payload):
    if not isinstance(payload, dict):
        return "bad_response", "", []
    if payload.get("error"):
        return "error", "", []
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "bad_response", "", []
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return "bad_response", "", []
    content = message.get("content")
    if isinstance(content, str):
        answer = content.strip()
    elif isinstance(content, list):
        answer = "".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") in ("text", "output_text")
        ).strip()
    else:
        answer = ""
    raw_sources = message.get("annotations")
    if not raw_sources:
        raw_sources = message.get("citations") or choices[0].get("citations") or payload.get("citations")
    sources = _sources(raw_sources)
    if not answer:
        return "empty", "", sources
    if not sources:
        return "no_sources", answer, []
    return "ok", answer[:4000], sources


def _responses_parse(payload):
    if not isinstance(payload, dict):
        return "bad_response", "", []
    if payload.get("error"):
        return "error", "", []
    output = payload.get("output")
    if output is None and isinstance(payload.get("output_text"), str):
        answer = payload["output_text"].strip()
        sources = _sources(payload.get("citations"))
    elif isinstance(output, list):
        texts, raw_sources = [], []
        for item in output:
            if not isinstance(item, dict):
                continue
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str) and part.get("type") in (None, "output_text", "text"):
                    texts.append(part["text"])
                if part.get("annotations"):
                    raw_sources.extend(part["annotations"] if isinstance(part["annotations"], list) else [])
            if item.get("annotations"):
                raw_sources.extend(item["annotations"] if isinstance(item["annotations"], list) else [])
        if payload.get("citations"):
            raw_sources.extend(payload["citations"] if isinstance(payload["citations"], list) else [])
        answer = "".join(texts).strip()
        sources = _sources(raw_sources)
    else:
        return "bad_response", "", []
    if not answer:
        return "empty", "", sources
    if not sources:
        return "no_sources", answer, []
    return "ok", answer[:4000], sources


def _request_shape(target, query):
    base = _valid_base(target.base_url)
    if not base:
        raise ValueError("模型服务地址无效或未配置。")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if target.api_key:
        headers["Authorization"] = "Bearer " + target.api_key
    if target.protocol == "openai_chat_web_search_options":
        return (
            base + "/chat/completions",
            headers,
            {
                "model": target.model,
                "messages": [{"role": "user", "content": query}],
                "web_search_options": {"search_context_size": "low"},
                "temperature": 0.2,
                "max_tokens": 700,
                "stream": False,
            },
        )
    if target.protocol == "openai_responses_web_search":
        return (
            base + "/responses",
            headers,
            {
                "model": target.model,
                "input": [{"role": "user", "content": [{"type": "input_text", "text": query}]}],
                "tools": [{"type": "web_search"}],
                "max_output_tokens": 700,
                "temperature": 0.2,
                "stream": False,
            },
        )
    raise ValueError("未实现的联网协议。")


async def _fetch_model(target, query, span, transport, *, allow_network=False, on_sent=None, deadline=None):
    deadline = time.monotonic() + span if deadline is None else deadline
    if transport is None and not allow_network:
        return dict(status="transport_missing", answer="", sources=[], http_status=None)
    try:
        url, headers, body = _request_shape(target, query)
    except ValueError:
        return dict(status="unsupported", answer="", sources=[], http_status=None)
    import httpx

    def fail(status, http_status=None):
        return dict(status=status, answer="", sources=[], http_status=http_status)

    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            extensions = None
            if transport is None:
                addresses = await _verify_destination(target.base_url)
                # Public HTTPX IP-pinning contract: keep the original authority
                # for HTTP and TLS verification, while connecting only to a
                # checked IP. Do not resolve again or retry another address.
                original = httpx.URL(url)
                headers = dict(headers, Host=original.netloc.decode("ascii"))
                extensions = {"sni_hostname": original.host}
                url = original.copy_with(host=addresses[0])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return fail("timeout")
            async with httpx.AsyncClient(
                transport=transport, trust_env=False, timeout=remaining, follow_redirects=False
            ) as client:
                if time.monotonic() >= deadline:
                    return fail("timeout")
                if on_sent:
                    on_sent()
                async with client.stream("POST", url, headers=headers, json=body, extensions=extensions) as resp:
                    if resp.status_code != 200:
                        raw = bytearray()
                        async for part in resp.aiter_bytes():
                            if len(raw) + len(part) > 8192:
                                break
                            raw.extend(part)
                        low = bytes(raw).decode("utf-8", "replace").casefold()
                        code = {401: "auth", 403: "auth", 429: "rate", 408: "timeout", 504: "timeout"}.get(resp.status_code, "http_error")
                        if resp.status_code in (400, 422) and any(marker in low for marker in _UNSUPPORTED_MARKERS):
                            code = "unsupported"
                        return fail(code, resp.status_code)
                    data = bytearray()
                    async for part in resp.aiter_bytes():
                        if len(data) + len(part) > CAP:
                            return fail("response_size", resp.status_code)
                        data.extend(part)
        payload = json.loads(data)
        parser = _responses_parse if target.protocol == "openai_responses_web_search" else _chat_parse
        status, answer, sources = parser(payload)
        usage_body = payload
        if target.protocol == "openai_responses_web_search" and isinstance(payload, dict):
            raw_usage = payload.get("usage")
            if isinstance(raw_usage, dict):
                usage_body = {"usage": {
                    "prompt_tokens": raw_usage.get("input_tokens"),
                    "completion_tokens": raw_usage.get("output_tokens"),
                    "total_tokens": raw_usage.get("total_tokens"),
                }}
        usage = parse_usage(usage_body, provider=target.service, model_id=target.model).to_trace()
        secret = target.api_key
        if secret and (secret in answer or any(secret in json.dumps(item, ensure_ascii=False) for item in sources)):
            return fail("bad_response", 200)
        if time.monotonic() >= deadline:
            return dict(fail("timeout", 200), usage=usage)
        return dict(status=status, answer=answer, sources=sources, http_status=200, usage=usage)
    except _DestinationBusy:
        return fail("resolver_busy")
    except (TimeoutError, httpx.TimeoutException):
        return fail("timeout")
    except (httpx.HTTPError, OSError, ValueError, RecursionError):
        return fail("error")


async def _guarded_fetch_model(target, query, span, transport, *, allow_network, guard, on_sent, deadline):
    """Poll the existing task/authorization guard while awaiting I/O, closing it on cancellation."""
    def before_send():
        if time.monotonic() >= deadline:
            raise TimeoutError()
        try:
            if guard:
                guard()
        except BaseException as exc:
            raise _GuardRejected(exc) from None
        if time.monotonic() >= deadline:
            raise TimeoutError()
        on_sent()

    task = asyncio.create_task(_fetch_model(target, query, span, transport,
                                          allow_network=allow_network, on_sent=before_send,
                                          deadline=deadline))
    try:
        while not task.done():
            if guard:
                guard()
            await asyncio.wait((task,), timeout=0.05)
        return await task
    except _GuardRejected as rejected:
        raise rejected.args[0]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@dataclass(frozen=True)
class FallbackResult:
    status: str
    answer: str = ""
    sources: tuple = ()
    attempts: tuple = ()
    elapsed_ms: int = 0

    @property
    def ok(self):
        return self.status == "ok" and bool(self.sources) and bool(self.answer)

    def to_dict(self, *, include_answer=True):
        body = dict(
            status=self.status,
            ok=self.ok,
            answer_chars=len(self.answer),
            hits=len(self.sources),
            attempts=[dict(item) for item in self.attempts],
            elapsed_ms=self.elapsed_ms,
            sources=[dict(item) for item in self.sources],
        )
        if include_answer:
            body["answer"] = self.answer
        return body


class ModelFallbackChain:
    """按配置顺序尝试模型联网成员；只有带来源的结构化结果才算成功。"""

    def __init__(self, targets=(), *, transport=None, allow_network=False, total_timeout_ms=30000, version=0, epoch=0):
        self.targets = tuple(targets)
        self.transport = transport
        self.allow_network = allow_network is True
        self.total_timeout_ms = int(total_timeout_ms)
        self.version = int(version)
        self.epoch = int(epoch)
        self.last = FallbackResult("not_run")

    def runtime_config(self):
        return dict(enabled=bool(self.targets), max_calls=len(self.targets), timeout_ms=self.total_timeout_ms)

    def search(self, query, *, timeout_ms=None, guard=None):
        started = time.monotonic()
        budget = self.total_timeout_ms if timeout_ms is None else min(int(timeout_ms), self.total_timeout_ms)
        deadline = started + max(0, budget) / 1000
        attempts = []
        def cleanup(status):
            rows = [dict(a, status=status) if a["status"] == "started" else dict(a) for a in attempts]
            return FallbackResult(status, attempts=tuple(rows), elapsed_ms=max(0, round((time.monotonic() - started) * 1000)))
        try:
            if not self.targets:
                result = FallbackResult("not_configured", elapsed_ms=0)
                self.last = result
                return result
            for target in self.targets:
                if guard:
                    guard()
                decision = assess(target)
                if not decision.executable:
                    attempts.append(dict(
                        name=target.name, model=target.model, protocol=target.protocol,
                        capability=target.capability, status=decision.status, sent=False,
                        hits=0, elapsed_ms=0, reason=decision.reason,
                    ))
                    continue
                if not _valid_base(target.base_url):
                    attempts.append(dict(
                        name=target.name, model=target.model, protocol=target.protocol,
                        capability=target.capability, status="missing_service", sent=False,
                        hits=0, elapsed_ms=0, reason="未找到已启用的模型服务或地址无效",
                    ))
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    attempts.append(dict(
                        name=target.name, model=target.model, protocol=target.protocol,
                        capability=target.capability, status="timeout", sent=False,
                        hits=0, elapsed_ms=0, reason="整条兜底链时限已用完",
                    ))
                    continue
                span = min(float(target.timeout), remaining)
                sent_started = time.monotonic()
                attempt = dict(
                    name=target.name, model=target.model, protocol=target.protocol,
                    capability=target.capability, status="started", sent=False,
                    hits=0, elapsed_ms=0,
                )
                attempts.append(attempt)
                outcome = asyncio.run(_guarded_fetch_model(
                    target, query, span, self.transport,
                    allow_network=self.allow_network, guard=guard,
                    on_sent=lambda: attempt.update(sent=True),
                    deadline=min(deadline, sent_started + span),
                ))
                if time.monotonic() >= min(deadline, sent_started + span):
                    outcome = dict(outcome, status="timeout", answer="", sources=[])
                elapsed = max(0, round((time.monotonic() - sent_started) * 1000))
                attempt.update(
                    status=outcome["status"],
                    hits=len(outcome.get("sources") or []), elapsed_ms=elapsed,
                )
                if outcome.get("http_status") is not None:
                    attempt["http_status"] = outcome["http_status"]
                if outcome.get("usage") is not None:
                    attempt["usage"] = dict(outcome["usage"], latency_ms=elapsed)
                if outcome["status"] != "ok" and outcome.get("answer"):
                    attempt["answer_chars"] = len(outcome["answer"])
                if guard:
                    guard()
                if outcome["status"] == "ok" and outcome.get("answer") and outcome.get("sources"):
                    result = FallbackResult(
                        "ok",
                        outcome["answer"],
                        tuple(outcome["sources"]),
                        tuple(dict(item) for item in attempts),
                        max(0, round((time.monotonic() - started) * 1000)),
                    )
                    self.last = result
                    return result
            sent = [item for item in attempts if item.get("sent")]
            if not sent:
                statuses = {item["status"] for item in attempts}
                if len(statuses) == 1 and statuses <= {"unsupported", "unknown", "missing_service", "transport_missing", "timeout", "resolver_busy"}:
                    status = next(iter(statuses))
                elif "timeout" in statuses:
                    status = "timeout"
                elif "resolver_busy" in statuses:
                    status = "resolver_busy"
                elif statuses == {"unsupported"}:
                    status = "unsupported"
                elif "missing_service" in statuses and statuses <= {"missing_service", "unsupported", "unknown"}:
                    status = "missing_service"
                elif statuses & {"unknown", "unsupported"}:
                    status = "unknown" if "unknown" in statuses else "unsupported"
                else:
                    status = "error"
            else:
                statuses = {item["status"] for item in sent}
                if len(statuses) == 1:
                    status = next(iter(statuses))
                elif statuses == {"no_sources"}:
                    status = "no_sources"
                elif statuses == {"empty"}:
                    status = "empty"
                elif statuses == {"timeout"}:
                    status = "timeout"
                elif statuses == {"unsupported"}:
                    status = "unsupported"
                elif statuses == {"transport_missing"}:
                    status = "transport_missing"
                else:
                    status = "error"
            result = FallbackResult(status, attempts=tuple(dict(item) for item in attempts), elapsed_ms=max(0, round((time.monotonic() - started) * 1000)))
            self.last = result
            return result
        except BaseException as exc:
            self.last = cleanup("timeout" if isinstance(exc, TimeoutError) else "cancelled")
            raise


def rows_from_result(result):
    """把带来源的模型结果转成与供应商结果同形的网页候选行。"""
    if not isinstance(result, FallbackResult) or not result.ok:
        return []
    rows = []
    fallback_snippet = " ".join((result.answer or "").split())[:500]
    for source in result.sources[:3]:
        url = _public_url(source.get("url", ""))
        if not url:
            continue
        snippet = _clean(source.get("snippet"), 500) or fallback_snippet
        if not snippet:
            continue
        rows.append(dict(
            url=url,
            title=_clean(source.get("title"), 120),
            published=_clean(source.get("published"), 32),
            snippet=snippet,
        ))
    return rows


def capability_from_probe(status):
    if status == "ok":
        return "supported"
    if status in ("unsupported", "unsupported_parameter"):
        return "unsupported"
    return "unknown"


def probe_target(target, query, *, transport, timeout=None):
    """显式探测单个目标：仅本次发送，不自动改配置；无来源/超时/错误不算支持。"""
    started = time.monotonic()
    if target.protocol not in PROTOCOLS:
        outcome = dict(status="unsupported", answer="", sources=[], http_status=None)
    else:
        span = float(timeout if timeout is not None else target.timeout)
        replaced = target if timeout is None else ModelTarget(
            name=target.name, service=target.service, model=target.model,
            base_url=target.base_url, api_key=target.api_key, protocol=target.protocol,
            capability=target.capability, timeout=float(timeout),
        )
        outcome = asyncio.run(_fetch_model(replaced, query, span, transport))
    status = outcome["status"]
    return dict(
        status=status,
        capability=capability_from_probe(status),
        sources=[dict(item) for item in outcome.get("sources") or []],
        answer_chars=len(outcome.get("answer") or ""),
        http_status=outcome.get("http_status"),
        elapsed_ms=max(0, round((time.monotonic() - started) * 1000)),
        model=target.model,
        protocol=target.protocol,
    )
