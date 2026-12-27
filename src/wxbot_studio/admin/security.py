"""admin.security · 本地访问保护（母文档 §14.2 / §14.3）。

状态：W6 实现（纯函数策略 + 一个纯 ASGI 中间件）。

职责：
- 从 core.config 生成 AdminSecurityPolicy；**绑定非 loopback 却没配 access_token 时直接拒绝启动**
- 校验 Host / Origin / access_token（只认 Header 或登录后 HttpOnly Cookie） / CSRF（签名双提交）
- 统一安全响应头；写方法默认拒绝，除非同时满足 Host、Origin 与 CSRF，或持有 access_token 的受信任 API 客户端

不做：
- 不把 Host/Origin 当作完整身份认证（§14.3 第一条）
- 不接受 URL query 里的 access_token（§14.2 第五条）
- 不做多用户 / RBAC / 会话存储（本地单人管理台，登录态只有一个 token）
- 不提供任意文件读写或目录浏览（由路由层保证，本模块只给拒绝规则）

契约：母文档 §14.2、§14.3；docs/adr/ADR-006-admin-zero-build.md §6
"""
from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

#: 只读方法。其余方法（含未知方法）一律按写操作处理。
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: CSRF 双提交用的 Cookie 名与请求头名。
CSRF_COOKIE = "wxbot_admin_csrf"
CSRF_HEADER = "x-csrf-token"

#: access_token 的请求头。禁止走 URL query。
TOKEN_HEADER = "x-admin-token"

#: 登录后保存 token 的 Cookie（HttpOnly；不是 URL query，符合 §14.2-5）。
TOKEN_COOKIE = "wxbot_admin_token"

#: CSRF token 有效期；本地单人管理台，8 小时足够覆盖一次审阅。
CSRF_MAX_AGE_SECONDS = 8 * 3600

#: 登录页路径：唯一允许在「未持 token」时访问的写入口。
UNLOCK_PATH = "/unlock"

#: loopback 主机名集合（含 IPv6 字面量与 127.0.0.0/8）。
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
_WILDCARD_NAMES = frozenset({"0.0.0.0", "::", "*", ""})

#: 所有响应都带的固定安全头（§14.3）。CSP 里不出现任何外域，禁 CDN。
BASE_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("x-content-type-options", "nosniff"),
    ("x-frame-options", "DENY"),
    ("referrer-policy", "no-referrer"),
    ("cross-origin-opener-policy", "same-origin"),
    ("cross-origin-resource-policy", "same-origin"),
    (
        "content-security-policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
    ),
)


class AdminSecurityError(RuntimeError):
    """管理台安全策略不成立（配置非法或与监听地址冲突）。"""


def is_loopback(host: str) -> bool:
    """是否为 loopback 地址（含 127.0.0.0/8）。"""
    name = str(host or "").strip().strip("[]").lower()
    if name in _LOOPBACK_NAMES:
        return True
    return name.startswith("127.")


def is_wildcard(host: str) -> bool:
    """是否为通配监听（0.0.0.0 / :: / 空）。"""
    return str(host or "").strip().strip("[]").lower() in _WILDCARD_NAMES


def normalize_origin(value: Any) -> str:
    """把 Origin 归一化成 scheme://host[:port]。

    浏览器发出的 Origin 不带路径；这里仍然解析一次，避免配置里写「带斜杠」的地址
    在比较时永远不相等。null（沙箱 iframe / file://）保留原样，交给调用方拒绝。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower() == "null":
        return "null"
    parts = urlsplit(text)
    if not parts.scheme or not parts.hostname:
        return text.rstrip("/").lower()
    host = parts.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    port = ":" + str(parts.port) if parts.port else ""
    return parts.scheme.lower() + "://" + host + port


def _split_host(header_value: str) -> tuple[str, str]:
    """把 Host 头拆成 (主机名, 端口字面量)；端口缺失返回空串。"""
    text = str(header_value or "").strip().lower().rstrip(".")
    if not text:
        return "", ""
    if text.startswith("["):            # IPv6 字面量
        end = text.find("]")
        if end < 0:
            return text, ""
        host = text[1:end]
        rest = text[end + 1:]
        return host, rest[1:] if rest.startswith(":") else ""
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        if port.isdigit() or port == "":
            return host, port
    return text, ""


def _deny(status: int, reason: str, detail: str) -> JSONResponse:
    """统一拒绝响应：只给原因码，不回显任何凭据内容。"""
    return JSONResponse(
        {"error": reason, "detail": detail, "status": status},
        status_code=status,
    )


@dataclass(frozen=True)
class AdminSecurityPolicy:
    """一次运行期固定的安全策略。全部字段由配置推导，不随请求变化。"""

    bind_host: str
    port: int
    access_token: str = ""
    allowed_origins: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    allowed_hostnames: tuple[str, ...] = ()
    csrf_secret: str = ""
    csrf_max_age: int = CSRF_MAX_AGE_SECONDS
    unlock_path: str = UNLOCK_PATH

    # ── 构造 ────────────────────────────────────────────────────────────
    @classmethod
    def from_config(cls, cfg: Any) -> "AdminSecurityPolicy":
        """从 Config 构造；配置不成立时抛 AdminSecurityError（启动即失败）。"""
        bind_host = str(cfg.get("admin.host", "127.0.0.1") or "127.0.0.1").strip()
        try:
            port = int(cfg.get("admin.port", 8889))
        except (TypeError, ValueError) as exc:
            raise AdminSecurityError("admin.port 必须是整数") from exc
        if not 1 <= port <= 65535:
            raise AdminSecurityError("admin.port 超出范围：" + str(port))

        token = str(cfg.get("admin.access_token", "") or "").strip()
        wildcard = is_wildcard(bind_host)
        loopback = is_loopback(bind_host)

        # §14.2-5：非 loopback 监听必须配置 access_token，否则拒绝启动。
        if not loopback and not token:
            raise AdminSecurityError(
                "监听地址 " + bind_host + " 不是 loopback，必须在 admin.access_token 配置访问令牌"
                "（§14.2-5）；只在本机自用就改回 127.0.0.1"
            )

        configured = [normalize_origin(o) for o in (cfg.get("admin.allowed_origins") or [])]
        defaults = ["http://127.0.0.1:" + str(port), "http://localhost:" + str(port)]
        if loopback and not wildcard:
            defaults.append("http://" + bind_host + ":" + str(port))
        origins = tuple(dict.fromkeys([o for o in (configured + defaults) if o and o != "null"]))

        hostnames = ["127.0.0.1", "localhost"]
        if loopback and not wildcard:
            hostnames.append(bind_host.strip("[]").lower())
        for origin in configured:            # 显式白名单里的主机名也要能进来
            parts = urlsplit(origin)
            if parts.hostname:
                hostnames.append(parts.hostname.lower())
        hostnames = tuple(dict.fromkeys(hostnames))
        allowed_hosts = tuple(
            dict.fromkeys([h + ":" + str(port) for h in hostnames] + list(hostnames))
        )

        secret = token or secrets.token_urlsafe(32)
        return cls(
            bind_host=bind_host,
            port=port,
            access_token=token,
            allowed_origins=origins,
            allowed_hosts=allowed_hosts,
            allowed_hostnames=hostnames,
            csrf_secret=secret,
        )

    # ── 性质 ────────────────────────────────────────────────────────────
    def _cookie(self, name: str) -> str:
        # Two loopback ports share one browser cookie jar. Keep legacy names on the default port.
        return name if self.port == 8889 else f"{name}_{self.port}"

    @property
    def csrf_cookie(self) -> str:
        return self._cookie(CSRF_COOKIE)

    @property
    def token_cookie(self) -> str:
        return self._cookie(TOKEN_COOKIE)

    @property
    def requires_token(self) -> bool:
        """是否需要 access_token 才能访问（非 loopback 监听或显式配了 token）。"""
        return bool(self.access_token)

    @property
    def opens_on_all_interfaces(self) -> bool:
        """是否监听通配地址（0.0.0.0 / ::）——运维页会显著提示。"""
        return is_wildcard(self.bind_host)

    def describe(self) -> dict[str, Any]:
        """给运维页与启动日志看的策略快照。**不包含 token 明文**。"""
        return {
            "bind_host": self.bind_host,
            "port": self.port,
            "allowed_origins": list(self.allowed_origins),
            "allowed_hosts": list(self.allowed_hosts),
            "requires_token": self.requires_token,
            "opens_on_all_interfaces": self.opens_on_all_interfaces,
        }

    # ── 单项校验：返回 "" 表示通过，否则是拒绝原因码 ──────────────────────
    def check_host(self, host_header: str) -> str:
        """校验 Host 头。缺失、未知主机、错误端口都拒绝（DNS rebinding 防护）。"""
        if not str(host_header or "").strip():
            return "host_missing"
        hostname, port = _split_host(host_header)
        if not hostname:
            return "host_missing"
        if hostname in self.allowed_hostnames:
            if not port or port == str(self.port):
                return ""
            if (hostname + ":" + port) in self.allowed_hosts:
                return ""
            return "host_port_not_allowed"
        if (hostname + ":" + port) in self.allowed_hosts:
            return ""
        return "host_not_allowed"

    def check_origin(self, origin: str | None, *, write: bool) -> str:
        """校验 Origin。写操作必须带 Origin（受信任 API 客户端带 token 时另行豁免）。"""
        if origin is None or str(origin).strip() == "":
            return "origin_missing" if write else ""
        try:
            norm = normalize_origin(origin)
        except ValueError:
            return "origin_not_allowed"
        if norm == "null":
            return "origin_null"
        if norm in self.allowed_origins:
            return ""
        return "origin_not_allowed"

    # ── CSRF ────────────────────────────────────────────────────────────
    def _serializer(self) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(self.csrf_secret, salt=self._cookie("wxbot-admin-csrf"))

    def issue_csrf(self) -> str:
        """签发一个新 CSRF token（带签名与时间戳）。"""
        return self._serializer().dumps({"n": secrets.token_urlsafe(18)})

    def csrf_is_valid(self, token: str) -> bool:
        """签名与时效是否成立（不比较 Cookie）。"""
        if not token:
            return False
        try:
            self._serializer().loads(token, max_age=self.csrf_max_age)
        except (SignatureExpired, BadSignature):
            return False
        except Exception:                      # 畸形 token 一律当非法
            return False
        return True

    def check_csrf(self, header_token: str, cookie_token: str) -> str:
        """签名双提交：请求头与 Cookie 必须一致且签名有效。"""
        if not header_token:
            return "csrf_missing"
        if not cookie_token:
            return "csrf_cookie_missing"
        if not hmac.compare_digest(str(header_token), str(cookie_token)):
            return "csrf_mismatch"
        if not self.csrf_is_valid(header_token):
            return "csrf_invalid"
        return ""

    # ── access_token ────────────────────────────────────────────────────
    def token_matches(self, presented: str | None) -> bool:
        """常量时间比较 access_token。"""
        if not self.access_token or presented is None:
            return False
        return hmac.compare_digest(str(presented), self.access_token)

    def token_from(self, headers: Mapping[str, str], cookies: Mapping[str, str]) -> tuple[str, str]:
        """取请求携带的 token：优先 Header，其次登录 Cookie。返回 (值, 来源)。"""
        header = headers.get(TOKEN_HEADER)
        if header:
            return header, "header"
        cookie = cookies.get(self.token_cookie)
        if cookie:
            return cookie, "cookie"
        return "", "none"


class SecurityGate:
    """纯 ASGI 中间件：先判后放，再给通过者补安全头与 CSRF Cookie。"""

    def __init__(self, app: Any, policy: AdminSecurityPolicy, *, asset_version: str = "") -> None:
        self.app = app
        self.policy = policy
        self.shell_version = ("v=" + asset_version).encode("ascii") if asset_version else None

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        method = str(scope.get("method", "GET")).upper()
        is_write = method not in SAFE_METHODS
        path = str(scope.get("path", "/"))
        headers: Headers = request.headers
        cookies = request.cookies

        # 1) §14.2-5：URL query 里带 token 一律判错（不能让人从访问日志里捡到凭据）。
        if "access_token" in request.query_params:
            await _deny(400, "token_in_query", "access_token 只能放在请求头，不得出现在 URL")(
                scope, receive, send
            )
            return

        # 2) Host 白名单（DNS rebinding / 反代误暴露防护）。
        host_reason = self.policy.check_host(headers.get("host", ""))
        if host_reason:
            await _deny(403, host_reason, "Host 不在白名单")(scope, receive, send)
            return

        # 3) access_token 门槛（仅在配置了 token 时生效）。
        #    登录页自身放行：它还没有会话，token 校验发生在路由里。
        is_unlock = path == self.policy.unlock_path
        presented, source = self.policy.token_from(headers, cookies)
        authenticated_api = False
        if self.policy.requires_token:
            if self.policy.token_matches(presented):
                authenticated_api = source == "header"
            elif is_unlock or (path == "/static/unlock.css" and method in {"GET", "HEAD"}):
                # 登录页只需要这一份独立的样式表，其他页面和资源仍需认证。
                pass
            elif (method == "GET" and "text/html" in headers.get("accept", "")
                  and not path.startswith(("/api/", "/static/")) and source != "header"):
                response = RedirectResponse(self.policy.unlock_path, status_code=303,
                                            headers={"Cache-Control": "no-store"})
                for name, value in BASE_SECURITY_HEADERS:
                    response.headers[name] = value
                await response(scope, receive, send)
                return
            else:
                await _deny(401, "token_required", "需要在请求头 " + TOKEN_HEADER + " 提供访问令牌")(
                    scope, receive, send
                )
                return

        # 4) Origin（写操作必须给且必须白名单内；只读带 Origin 时也校验）。
        origin_reason = self.policy.check_origin(headers.get("origin"), write=is_write)
        if origin_reason and not authenticated_api and not is_unlock:
            await _deny(403, origin_reason, "Origin 校验未通过")(scope, receive, send)
            return

        # 5) CSRF：写操作 + 浏览器会话必须双提交；登录页与受信任 API 客户端例外。
        if is_write and not authenticated_api and not is_unlock:
            csrf_reason = self.policy.check_csrf(
                headers.get(CSRF_HEADER, ""), cookies.get(self.policy.csrf_cookie, "")
            )
            if csrf_reason:
                await _deny(403, csrf_reason, "写操作需要 " + CSRF_HEADER + " 与 CSRF Cookie 双提交")(
                    scope, receive, send
                )
                return

        # 6) 只读请求：保证页面里有一个可用的 CSRF token（Cookie 与模板 meta 一致）。
        issued_cookie: str | None = None
        if not is_write and not is_unlock and not path.startswith("/static/"):
            existing = cookies.get(self.policy.csrf_cookie, "")
            if self.policy.csrf_is_valid(existing):
                request.state.csrf_token = existing
            else:
                issued_cookie = self.policy.issue_csrf()
                request.state.csrf_token = issued_cookie
        else:
            request.state.csrf_token = cookies.get(self.policy.csrf_cookie, "")

        extra: list[tuple[str, str]] = list(BASE_SECURITY_HEADERS)
        if issued_cookie:
            extra.append(
                (
                    "set-cookie",
                    self.policy.csrf_cookie
                    + "=" + issued_cookie
                    + "; Path=/; SameSite=Strict; Max-Age=" + str(self.policy.csrf_max_age),
                )
            )

        async def send_wrapper(message: dict) -> None:
            if message.get("type") == "http.response.start":
                mutable = MutableHeaders(scope=message)
                for key, value in extra:
                    mutable.append(key, value)
                # Only shared public chrome with the exact current build stamp.
                # Pages, JSON, media and even denials must not inherit this.
                if (method in ("GET", "HEAD") and message["status"] == 200
                        and path in ("/static/admin.js", "/static/admin.css", "/static/studio.css", "/static/favicon.svg")
                        and self.shell_version and scope.get("query_string") == self.shell_version):
                    mutable.setdefault("cache-control", "private, max-age=3600, immutable")
                else:
                    mutable.setdefault("cache-control", "no-cache" if path.startswith("/static/") else "no-store")
            await send(message)

        await self.app(scope, receive, send_wrapper)


def assert_loopback_bind(policy: AdminSecurityPolicy) -> None:
    """启动前的最后一道检查：非 loopback 必须已经有 token（与 from_config 重复，防绕过）。"""
    if not is_loopback(policy.bind_host) and not policy.access_token:
        raise AdminSecurityError("非 loopback 监听缺少 admin.access_token")


def summarize_denials(reasons: Iterable[str]) -> str:
    """把一批原因码拼成一行中文说明（运维页与测试失败信息用）。"""
    labels = {
        "host_missing": "Host 头缺失",
        "host_not_allowed": "Host 不在白名单",
        "host_port_not_allowed": "Host 端口与监听端口不符",
        "origin_missing": "写操作缺 Origin",
        "origin_null": "Origin 为 null",
        "origin_not_allowed": "Origin 不在白名单",
        "csrf_missing": "缺 CSRF 请求头",
        "csrf_cookie_missing": "缺 CSRF Cookie",
        "csrf_mismatch": "CSRF 请求头与 Cookie 不一致",
        "csrf_invalid": "CSRF token 签名无效或已过期",
        "token_required": "缺少访问令牌",
        "token_in_query": "access_token 出现在 URL query",
    }
    out = [labels.get(r, r) for r in reasons]
    return "；".join(out)
