"""Account-scoped provider catalog. Discovery reads only /models, never generates text."""

from __future__ import annotations

from dataclasses import replace
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit
import httpx

from .routing import model_id
from .types import ProviderSpec
from .providers import resolve_api_key
from ..core.config import deep_merge
from ..core.logging import public_text, credentials
from ..storage import local_secrets, worklog

LOCAL = "http://127.0.0.1:7863/v1"
TEST_MODEL = "cn:deepseek-v4.1-flash"
BLOCKED_PORTS = {8789, 8799, 8889, 8891, 8892, 8897, 8899, 30001}
MAX_LIST = 1500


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


def parse_models(payload, keys=()):
    records = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise CatalogError("接口没有返回兼容的模型列表，可手动输入模型 ID。")
    names = []
    for record in records:
        try:
            key = model_id(record.get("id") if isinstance(record, dict) else None, keys)
            if key not in names:
                names.append(key)
        except ValueError:
            continue
        if len(names) >= MAX_LIST:
            break
    if not names:
        raise CatalogError("未读到可选的模型 ID，可以手动添加。")
    return names


def discover(spec, *, transport=None):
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
        return parse_models(json.loads(content), (key,) if key else ())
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


def values(cfg, body):
    """Public parameters, intentionally separate from credentials."""
    if not isinstance(body, dict) or set(body) != {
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
    for key, low, high in (
        ("timeout", 1, 1800),
        ("window", 256, 10000000),
        ("output", 1, 9999999),
    ):
        if type(body[key]) is not int or not low <= body[key] <= high:
            raise CatalogError("窗口、输出和超时必须是有效整数。")
    if body["output"] >= body["window"]:
        raise CatalogError("最大输出必须小于上下文窗口。")
    return dict(body, address=base, model=model)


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
    for raw in (
        worklog.revision(conn, owner),
        worklog.revision(conn, owner, applied=True),
    ):
        if not raw or raw["action"] == "reset":
            continue
        for chain in raw["value"].values():
            if isinstance(chain, list) and any(
                v == name or isinstance(v, dict) and v.get("provider") == name
                for v in chain
            ):
                return True
    return False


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
