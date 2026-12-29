"""Account-scoped provider catalog. Discovery reads only /models, never generates text."""

from __future__ import annotations

from dataclasses import replace
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit
import httpx

from .routing import EFFORTS, model_id
from .types import ProviderSpec
from .providers import resolve_api_key
from ..core.config import deep_merge
from ..core.logging import public_text, credentials, redact_contacts
from ..storage import local_secrets, worklog

LOCAL = "http://127.0.0.1:7863/v1"
TEST_MODEL = "cn:deepseek-v4.1-flash"
BLOCKED_PORTS = {8789, 8799, 8889, 8891, 8892, 8897, 8899, 30001}
MAX_LIST = 1500
MAX_PROFILES = 128
MAX_EFFORTS = 16
_RESERVED = {"__proto__", "prototype", "constructor"}


class CatalogError(ValueError):
    pass


def endpoint(value, *, port=None):
    """Destination is immutable. Never forward an existing key to a user-supplied replacement URL."""
    if (
        not isinstance(value, str)
        or len(value) > 256
        or not value.isascii()
        or any(ch in value for ch in ("@", "?", "#", "%", "\\"))
        or any(ord(x) <= 32 or ord(x) == 127 for x in value)
    ):
        raise CatalogError("请填写不带账号、密钥、参数或片段的兼容接口地址。")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        number = parts.port
    except ValueError:
        raise CatalogError("接口地址格式无效。") from None
    if (
        not host
        or not re.fullmatch(r"[a-z0-9.-]+", host)
        or ".." in host
        or not re.fullmatch(r"(?:/[\w.-]+)*/?", parts.path, re.ASCII)
        or ".." in parts.path
        or public_text(value) != value
        or parts.path.rstrip("/").endswith(("/models", "/chat/completions"))
        or number == 0
        or number in BLOCKED_PORTS
        or (port and number == port)
    ):
        raise CatalogError("地址或端口不可用，填写服务根地址，不要附加请求路径。")
    if host in ("localhost", "127.0.0.1"):
        if (
            not number
            or number < 1024
            or parts.scheme not in ("http", "https")
            or parts.path.rstrip("/") not in ("/v1", "/openai/v1", "/api/v1")
        ):
            raise CatalogError("本机服务需使用单独的端口和以 /v1 结束的地址。")
        if host == "localhost":
            host = "127.0.0.1"
    elif (
        parts.scheme != "https"
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host)
        or host.endswith((".internal", ".local", ".localhost", ".localdomain"))
    ):
        raise CatalogError("远程模型服务需要有效的 HTTPS 域名。")
    return (
        f"{parts.scheme}://{host}"
        + (f":{number}" if number else "")
        + parts.path.rstrip("/")
    )


def resolve_destination(url):
    """Return checked IPs for callers that must pin a connection without a second DNS lookup."""
    parts = urlsplit(endpoint(url))
    if parts.hostname == "127.0.0.1":
        return ("127.0.0.1",)
    try:
        rows = socket.getaddrinfo(
            parts.hostname, parts.port or 443, type=socket.SOCK_STREAM
        )
        if not rows or any(not ipaddress.ip_address(r[4][0]).is_global for r in rows):
            raise CatalogError("目标地址不属于可直接访问的公网服务。")
        return tuple(dict.fromkeys(r[4][0] for r in rows))
    except OSError:
        raise CatalogError("无法解析模型服务地址。") from None


def verify_destination(url):
    resolve_destination(url)


def _model_limits(record):
    """Use only explicit integer declarations. Ignore contradictory or ambiguous limits."""
    limits = {}
    for name, aliases, low, high in (
        ("window", ("context_window", "context_length"), 256, 10_000_000),
        ("output", ("max_output_tokens",), 1, 9_999_999),
    ):
        values = [record[key] for key in aliases if key in record]
        if values and all(type(v) is int and v == values[0] and low <= v <= high for v in values):
            limits[name] = values[0]
    if limits.get("output", 0) >= limits.get("window", 10_000_000):
        return {}
    return limits


def parse_models(payload, keys=(), *, limits=None):
    records = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise CatalogError("接口没有返回兼容的模型列表，可手动输入模型 ID。")
    names = {}
    for record in records:
        try:
            key = model_id(record.get("id") if isinstance(record, dict) else None, keys)
            if key in _RESERVED:
                continue
            metadata = _model_limits(record) if limits is not None else {}
            if names.setdefault(key, metadata) != metadata:
                names[key] = {}
        except ValueError:
            continue
        if len(names) >= MAX_LIST:
            break
    if not names:
        raise CatalogError("未读到可选的模型 ID，可以手动添加。")
    if limits is not None:
        limits.extend(dict(id=key, **fields) for key, fields in names.items() if fields)
    return list(names)


def discover(spec, *, transport=None, limits=None):
    base = endpoint(spec.base_url)
    verify_destination(base)
    key, _source = resolve_api_key(spec)
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        with httpx.Client(
            trust_env=False, follow_redirects=False, timeout=10, transport=transport
        ) as client:
            with client.stream("GET", base + "/models", headers=headers) as response:
                if response.status_code != 200:
                    raise CatalogError(
                        f"模型清单读取失败（HTTP {response.status_code}），请检查地址和认证。"
                    )
                content = bytearray()
                for part in response.iter_bytes():
                    if len(content) + len(part) > 4 * 1024**2:
                        raise CatalogError("模型列表过大，请手动添加。")
                    content.extend(part)
        return parse_models(json.loads(content), (key,) if key else (), limits=limits)
    except (
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
        httpx.HTTPError,
        OSError,
    ):
        raise CatalogError("无法取得清单，请核对网络与服务的模型列表接口。") from None


def gateway_catalog(cfg):
    """Explicit server startup option. Only the authorized local proxy is queried once."""
    known = {}
    ids = None
    for entry in cfg.get("llm.providers", []) or []:
        if (
            not isinstance(entry, dict)
            or str(entry.get("base_url", "")).rstrip("/") != LOCAL
        ):
            continue
        spec = ProviderSpec.from_mapping(entry)
        if not resolve_api_key(spec)[0]:
            continue
        if ids is None:
            ids = discover(spec)
        known[spec.name] = ids
    return replace(cfg, raw=deep_merge(cfg.raw, dict(llm={"discovered": known})))


def service_name(value, cfg):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 50
        or value != value.strip()
        or not re.fullmatch(r"[\w .+-]+", value)
        or public_text(value, credentials(cfg)) != value
        or value
        in (
            "__proto__",
            "prototype",
            "constructor",
            "local",
            "account",
            "studio-eval",
            "studio-govern",
        )
    ):
        raise CatalogError(
            "服务名称限 50 字，可使用中文、字母、数字、空格、短横线和下划线。"
        )
    return value


def _load(conn, owner, kind="model"):
    if conn is None or not worklog.exists(conn, "studio_services"):
        return {}
    return {
        row["name"]: row
        for row in conn.execute(
            "SELECT * FROM studio_services WHERE owner=? AND kind=? ORDER BY name",
            (owner, kind),
        )
    }


def binding(owner, kind, name, base):
    return worklog.digest(["studio-service-1", owner, kind, name, base])


def profiles(cfg, name):
    """Validated local metadata from overlay, never an upstream request field."""
    return next((s.get("profiles", []) for s in cfg.get("llm.managed", []) if s["name"] == name), [])


def _limits(row):
    if (type(row["window"]) is not int or not 256 <= row["window"] <= 10_000_000
            or type(row["output"]) is not int or not 1 <= row["output"] < row["window"]):
        raise CatalogError("窗口必须为 256 到 10,000,000 的整数，最大输出必须为小于窗口的正整数。")


def _label(text, limit, keys):
    if (not isinstance(text, str) or not 1 <= len(text) <= limit or text != text.strip()
            or not re.fullmatch(r"[\w .+:@/()（）\[\]：·-]+", text) or text in _RESERVED
            or "://" in text or public_text(text, keys) != text or redact_contacts(text) != text):
        raise CatalogError(f"请填写 1 到 {limit} 字的显示名称，不含地址、凭据或特殊控制符。")
    return text


def _profiles(rows, keys):
    if not isinstance(rows, list) or len(rows) > MAX_PROFILES:
        raise CatalogError(f"每个服务最多登记 {MAX_PROFILES} 个模型。")
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "label", "window", "output", "inputs", "efforts"}:
            raise CatalogError("模型资料字段不完整或包含不支持的参数。")
        key = model_id(row["id"], keys)
        if key in _RESERVED or key in by_id or redact_contacts(key) != key:
            raise CatalogError("模型 ID 不可重复或包含保留名称和联系方式。")
        _label(row["label"], 80, keys)
        _limits(row)
        if row["inputs"] not in (["text"], ["text", "image"]):
            raise CatalogError("模型输入应为文本或文本和图片。")
        steps = row["efforts"]
        if not isinstance(steps, list) or len(steps) > MAX_EFFORTS:
            raise CatalogError(f"每个模型最多登记 {MAX_EFFORTS} 个推理档位。")
        names, values = set(), set()
        for step in steps:
            if not isinstance(step, dict) or set(step) != {"label", "value"}:
                raise CatalogError("每个推理档位只能指定名称和发送值。")
            label = _label(step["label"], 32, keys)
            value = step["value"]
            if (not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value)
                    or value in _RESERVED or value in ("default", "off")
                    or public_text(value, keys) != value or redact_contacts(value) != value):
                raise CatalogError("推理值请以小写字母开头，限 32 位小写字母、数字、短横线或下划线，避开保留值。")
            if label in names or value in values:
                raise CatalogError("同一模型的推理档位名称和发送值不能重复。")
            names.add(label)
            values.add(value)
        by_id[key] = row
    return by_id


def values(cfg, body):
    """Public parameters, intentionally separate from credentials."""
    if not isinstance(body, dict) or set(body) - {"profiles"} != {
        "address",
        "model",
        "timeout",
        "window",
        "output",
    }:
        raise CatalogError("服务配置不完整。")
    base = endpoint(body["address"], port=cfg.get("admin.port"))
    model = model_id(
        body["model"].strip() if isinstance(body["model"], str) else None,
        credentials(cfg),
    )
    if type(body["timeout"]) is not int or not 1 <= body["timeout"] <= 1800:
        raise CatalogError("超时必须为 1 到 1800 的整数。")
    _limits(body)
    models = _profiles(body.get("profiles", []), credentials(cfg))
    if models and (model not in models or any(body[k] != models[model][k] for k in ("window", "output"))):
        raise CatalogError("请选定已登记的默认模型，并保持窗口和输出与其一致。")
    return dict(body, address=base, model=model, profiles=list(models.values()))


def overlay(cfg, conn, owner, *, decrypt=()):
    """Make a private config view for a single account. No mutation of the shared startup config."""
    rows = _load(conn, owner)
    if not rows:
        return cfg
    providers = list(cfg.get("llm.providers", []) or [])
    names = {r.get("provider") or r.get("name") for r in providers}
    metadata = []
    for raw in rows.values():
        name = service_name(raw["name"], cfg)
        if name in names:
            raise CatalogError("新增服务与启动配置重名，请核对本机设置。")
        info = values(cfg, json.loads(raw["settings"]))
        secret = ""
        if raw["enabled"] and name in decrypt and raw["protected"]:
            secret = local_secrets.unseal(
                raw["protected"], binding(owner, "model", name, info["address"])
            )
        metadata.append(
            dict(
                name=name,
                version=raw["version"],
                enabled=bool(raw["enabled"]),
                auth=bool(raw["protected"]),
                **info,
            )
        )
        if raw["enabled"]:
            providers.append(
                dict(
                    provider=name,
                    base_url=info["address"],
                    model_id=info["model"],
                    timeout_s=info["timeout"],
                    context_window=info["window"],
                    max_output_tokens=info["output"],
                    api_key=secret,
                    managed_endpoint=True,
                )
            )
    return replace(
        cfg,
        raw=deep_merge(cfg.raw, {"llm": {"providers": providers, "managed": metadata}}),
    )


def referenced(conn, owner, name):
    return next(_references(conn, owner, name), None) is not None


def _references(conn, owner, name):
    for raw in (
        worklog.revision(conn, owner),
        worklog.revision(conn, owner, applied=True),
    ):
        if not raw or raw["action"] == "reset":
            continue
        for chain in raw["value"].values():
            if isinstance(chain, list):
                for row in chain:
                    if row == name or isinstance(row, dict) and row.get("provider") == name:
                        yield row


def save(conn, cfg, owner, *, name, version, settings, secret, enabled):
    name = service_name(name, cfg)
    if (
        type(version) is not int
        or version < 0
        or type(enabled) is not bool
        or not isinstance(secret, str)
    ):
        raise CatalogError("请核对服务版本和启用状态。")
    if any(
        (p.get("provider") or p.get("name")) == name
        for p in cfg.get("llm.providers", []) or []
    ):
        raise CatalogError("同名服务已在启动配置中登记。")
    previous = _load(conn, owner).get(name)
    if (previous["version"] if previous else 0) != version:
        raise worklog.Conflict("服务已变更，请重新载入。")
    if previous:
        old = json.loads(previous["settings"])
        if settings is None:
            settings = old
        elif isinstance(settings, dict) and "profiles" not in settings and old.get("profiles"):
            # An older editor can still update a service without erasing its model list.
            settings = dict(settings, profiles=old["profiles"])
        if (
            not isinstance(settings, dict)
            or old["address"] != settings.get("address")
            or referenced(conn, owner, name)
            and not enabled
        ):
            raise CatalogError(
                "请将新地址登记为新服务。停用前先移除生效版本和最新草稿中的引用。"
            )
    elif not enabled:
        raise CatalogError("找不到该服务。")
    info = values(cfg, settings)
    if previous and info["profiles"] != old.get("profiles", []):
        choices = {(p["id"], e["value"]) for p in info["profiles"] for e in p["efforts"]}
        for row in _references(conn, owner, name):
            if (isinstance(row, dict) and row.get("effort", "default") not in EFFORTS
                    and (row.get("model"), row["effort"]) not in choices):
                raise CatalogError("这个推理档位仍在使用。请先修改生效版本和最新草稿中的调用链。")
        if previous["protected"] and not secret:
            current = local_secrets.unseal(previous["protected"], binding(owner, "model", name, info["address"]))
            if current and current in str(info["profiles"]):
                raise CatalogError("密钥不能出现在模型名称、标识或推理值里。")
    if secret and (secret in str(info) or secret in name):
        raise CatalogError("密钥不能出现在服务名称、模型或地址里。")
    cipher = previous["protected"] if previous else b""
    if secret:
        cipher = local_secrets.seal(
            secret, binding(owner, "model", name, info["address"])
        )
    conn.execute(
        """INSERT INTO studio_services VALUES(?,?,?,'model',?,?,?)
        ON CONFLICT(owner,kind,name) DO UPDATE SET version=excluded.version,
        enabled=excluded.enabled,settings=excluded.settings,protected=excluded.protected""",
        (owner, name, version + 1, int(enabled), worklog.encode(info), cipher),
    )
    return version + 1
