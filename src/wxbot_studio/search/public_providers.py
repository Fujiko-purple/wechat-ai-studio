"""Independent public search providers. Only exact, operator-approved terms may leave the process."""

from __future__ import annotations
import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import ipaddress
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..core import events
from ..core.logging import public_text
from ..storage import db, worklog
from . import public_settings as policy
from . import model_fallback, public_policy

LIMIT = 3
CAP = 2_000_000
CACHE_SIZE = 300


def _request(key, query, secret):
    if key == "tavily":
        return {"Authorization": "Bearer " + secret}, dict(
            query=query,
            search_depth="basic",
            max_results=5,
            include_answer=False,
            include_raw_content=False,
        )
    if key == "exa":
        return {"x-api-key": secret}, dict(
            query=query, numResults=5, contents={"highlights": True}
        )
    if key == "parallel":
        return {"x-api-key": secret}, dict(search_queries=[query], objective=query)
    raise ValueError("未注册的搜索服务。")


def _url(raw):
    if (
        not isinstance(raw, str)
        or len(raw) > 1200
        or any(c.isspace() or ord(c) < 32 for c in raw)
    ):
        return ""
    try:
        url = urlsplit(raw)
        host = url.hostname
        if (
            not host
            or not host.isascii()
            or not host.isprintable()
            or "." not in host
            or "@" in url.netloc
            or "\\" in raw
            or url.scheme not in ("https", "http")
            or url.port not in (None, 443, 80)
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


def normalize(payload, private):
    raw = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    rows = []
    for value in raw[:20]:
        if not isinstance(value, dict):
            continue
        url = _url(value.get("url"))
        if not url or any(i["url"] == url for i in rows):
            continue
        text = (
            value.get("content")
            or value.get("highlights")
            or value.get("excerpts")
            or value.get("text")
        )
        if isinstance(text, list):
            text = " ".join(t for t in text[:5] if isinstance(t, str))
        snippet = _clean(text, 500)
        if not snippet:
            continue
        title = _clean(value.get("title"), 120)
        date = _clean(
            value.get("publishedDate")
            or value.get("published_date")
            or value.get("published"),
            32,
        )
        row = dict(url=url, title=title, published=date, snippet=snippet)
        if any(public_text(s, private) != s for s in row.values()):
            continue
        rows.append(row)
        if len(rows) == LIMIT:
            break
    return rows


async def _fetch(provider, secret, query, timeout, transport=None):
    import httpx

    headers, body = _request(provider, query, secret)
    # The only destination is the hardcoded endpoint for this exact key type.
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                timeout=timeout,
                follow_redirects=False,
            ) as client,
        ):
            async with client.stream(
                "POST", policy.VENDORS[provider].url, headers=headers, json=body
            ) as resp:
                if resp.status_code != 200:
                    return (
                        {
                            401: "auth",
                            403: "auth",
                            429: "rate",
                            408: "timeout",
                            504: "timeout",
                        }.get(resp.status_code, "http_error"),
                        [],
                    )
                data = bytearray()
                async for part in resp.aiter_bytes():
                    if len(data) + len(part) > CAP:
                        return "response_size", []
                    data.extend(part)
                rows = normalize(json.loads(data), (secret,))
                return ("ok" if rows else "empty"), rows
    except (TimeoutError, httpx.TimeoutException):
        return "timeout", []
    except (httpx.HTTPError, ValueError, RecursionError, OSError):
        return "error", []


def _clock():
    return int(time.time())


def _day(timestamp):
    return (
        datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai")).date().isoformat()
    )


def taken(log, audience, now=None):
    if not worklog.exists(log, "studio_search_counts"):
        return 0
    result = log.execute(
        "SELECT taken FROM studio_search_counts WHERE audience=? AND day=?",
        (audience, _day(_clock() if now is None else now)),
    ).fetchone()
    return result[0] if result else 0


@dataclass
class Chain:
    path: Path
    account: int
    room: int
    owner: str
    audience: str
    version: int
    config: dict
    terms: tuple[str, ...]
    transport: object = None

    def __post_init__(self):
        self.history = []
        self.last = {}
        # 同一 Chain 实例内，失败/超时/空结果/取消/全部失败都只外发一次；
        # 成功仍走原有版本化缓存（状态 cache）。
        self._terminal = {}
        self._in_flight = False
        self.timeout_ms = (
            sum(item["timeout"] * 1000 for item in self.config["chain"]) + 2000
        )

    def runtime_config(self):
        return dict(
            enabled=True,
            approved_queries={str(self.room): self.terms},
            max_calls=self.config["per_turn"],
            timeout_ms=self.timeout_ms,
        )

    def _guard(self, log):
        version, current, bound = policy.current(log, self.owner)
        if (
            version != self.version
            or current != self.config
            or not current["enabled"]
            or bound.get(str(self.room)) != self.audience
        ):
            raise worklog.Conflict("本轮授权已变化。")
        with closing(db.connect(self.path, readonly=True)) as world:
            if worklog.identity(world, self.account, self.room) != (
                self.owner,
                self.audience,
            ):
                raise worklog.Conflict("群身份已变化。")

    def _reserve(self, key):
        now = _clock()
        with worklog.open_work(self.path, write=True) as log:
            self._guard(log)
            ttl = self.config["cache_minutes"] * 60
            found = log.execute(
                "SELECT content,created FROM studio_search_cache WHERE audience=? AND digest=? AND created<=?",
                (self.audience, key, now),
            ).fetchone()
            if found is not None:
                try:
                    content = json.loads(found[0])
                    created = int(found[1])
                except (TypeError, ValueError):
                    content, created = None, 0
                if isinstance(content, list) and content and ttl and created > now - ttl:
                    return "cache", content[:LIMIT]
                if (
                    isinstance(content, dict)
                    and content.get("kind") == "legacy_outcome"
                    and created > now - public_policy.FAILURE_TTL
                ):
                    return "stored_outcome", content
            maximum = self.config["daily"]
            if maximum and taken(log, self.audience, now) >= maximum:
                return "daily_limit", []
            log.execute(
                """INSERT INTO studio_search_counts VALUES(?,?,1)
                 ON CONFLICT(audience,day) DO UPDATE SET taken=taken+1""",
                (self.audience, _day(now)),
            )
            return "go", []

    def _store_failure(self, key, status, vendors=None):
        """旧精确模式也记住失败/超时/空结果/取消，60 秒内同一查询不重复外发。"""
        now = _clock()
        with worklog.open_work(self.path, write=True) as log:
            self._guard(log)
            payload = dict(
                kind="legacy_outcome", status=status, vendors=list(vendors or []), created=now
            )
            log.execute(
                "DELETE FROM studio_search_cache WHERE audience=? AND created<=?",
                (self.audience, now - 86400),
            )
            log.execute(
                "INSERT OR REPLACE INTO studio_search_cache VALUES(?,?,?,?)",
                (self.audience, key, now, worklog.encode(payload)),
            )
            log.execute(
                """DELETE FROM studio_search_cache WHERE audience=? AND digest IN (
                SELECT digest FROM studio_search_cache WHERE audience=? ORDER BY created DESC,digest LIMIT -1 OFFSET ?)""",
                (self.audience, self.audience, CACHE_SIZE),
            )

    def _store(self, key, rows):
        now = _clock()
        with worklog.open_work(self.path, write=True) as log:
            self._guard(log)
            ttl = self.config["cache_minutes"] * 60
            if not ttl:
                return
            log.execute(
                "DELETE FROM studio_search_cache WHERE audience=? AND created<=?",
                (self.audience, now - ttl),
            )
            log.execute(
                "INSERT OR REPLACE INTO studio_search_cache VALUES(?,?,?,?)",
                (self.audience, key, now, worklog.encode(rows)),
            )
            log.execute(
                """DELETE FROM studio_search_cache WHERE audience=? AND digest IN (
                SELECT digest FROM studio_search_cache WHERE audience=? ORDER BY created DESC,digest LIMIT -1 OFFSET ?)""",
                (self.audience, self.audience, CACHE_SIZE),
            )

    def _end(self, status, rows):
        self.last["status"] = status
        self.last["hits"] = len(rows)
        self.history.append(self.last)
        return rows

    def __call__(self, query, *, timeout_ms, guard=None):
        self.last = dict(status="started", vendors=[], hits=0)
        self._in_flight = False
        if guard:
            guard()
        if query not in self.terms:
            return self._end("not_approved", [])
        if query in self._terminal:
            status, rows = self._terminal[query]
            self.last["cached_outcome"] = True
            return self._end(status, list(rows))
        if len(self.history) >= self.config["per_turn"]:
            return self._end("limit", [])
        cache_key = worklog.digest([self.version, query])
        deadline = time.monotonic() + min(timeout_ms, self.timeout_ms) / 1000
        config_errors = (worklog.Conflict, ValueError, KeyError, sqlite3.Error, OSError)
        try:
            action, rows = self._reserve(cache_key)
        except config_errors:
            return self._end("changed", [])
        if action == "stored_outcome":
            status = rows.get("status", "error")
            self.last["cached_outcome"] = True
            if rows.get("vendors"):
                self.last["vendors"] = rows["vendors"]
            self._terminal[query] = (status, [])
            return self._end(status, [])
        if action != "go":
            return self._end(action, rows)
        self._in_flight = True

        def check_guard():
            if not guard:
                return
            try:
                guard()
            except BaseException:
                # 取消后记住该查询已进入外发阶段，同一实例及重建实例均不再外发。
                self._terminal[query] = ("cancelled", [])
                self.last["status"] = "cancelled"
                try:
                    self._store_failure(cache_key, "cancelled", self.last.get("vendors"))
                except Exception:
                    pass
                raise

        def remember(status):
            self._terminal[query] = (status, [])
            self._in_flight = False

        check_guard()
        for step in self.config["chain"]:
            try:
                provider = step["provider"]
                title = policy.VENDORS[provider].title
                with worklog.open_work(self.path) as log:
                    self._guard(log)
                    secret = policy.credentials_for(log, self.owner, [provider])[
                        provider
                    ]
                span = min(step["timeout"], deadline - time.monotonic())
            except config_errors:
                return self._end("changed", [])
            if span <= 0:
                remember("timeout")
                try:
                    self._store_failure(cache_key, "timeout", self.last.get("vendors"))
                except config_errors:
                    return self._end("changed", [])
                return self._end("timeout", [])
            # Task cancellation must propagate, independently of search configuration changes.
            check_guard()
            started = time.monotonic()
            events.emit(
                "公开搜索",
                "开始访问 " + title,
                metrics={"时限": str(step["timeout"]) + " 秒"},
            )
            if secret:
                status, rows = asyncio.run(
                    _fetch(provider, secret, query, span, self.transport)
                )
            else:
                status, rows = "missing_key", []
            elapsed = time.monotonic() - started
            if elapsed > span:
                status, rows = "timeout", []
            self.last["vendors"].append(
                dict(
                    provider=title,
                    status=status,
                    hits=len(rows),
                    elapsed_ms=round(elapsed * 1000),
                )
            )
            events.emit(
                "公开搜索",
                title + (" 返回资料" if rows else " 未取得可用结果"),
                level="INFO" if rows else "WARNING",
                metrics={
                    "结果": status,
                    "条数": len(rows),
                    "耗时": events.elapsed(started),
                },
            )
            check_guard()
            if rows:
                try:
                    self._store(cache_key, rows)
                except config_errors:
                    return self._end("changed", [])
                self._in_flight = False
                return self._end("ok", rows)
        statuses = {r["status"] for r in self.last["vendors"]}
        final = (
            "empty"
            if statuses == {"empty"}
            else "timeout"
            if statuses == {"timeout"}
            else "error"
        )
        remember(final)
        try:
            self._store_failure(cache_key, final, self.last.get("vendors"))
        except config_errors:
            return self._end("changed", [])
        return self._end(final, [])


def for_group(cfg, world, account, room, *, transport=None):
    if not hasattr(cfg, "path") or world is None:
        return None
    path = cfg.path("paths.world_db")
    if not path or not worklog.location(path).is_file():
        return None
    actual = world.execute("PRAGMA database_list").fetchone()[2]
    if not actual or Path(actual).resolve() != path.resolve():
        return None
    owner, audience = worklog.identity(world, account, room)
    with worklog.open_work(path) as log:
        version, value, bound = policy.current(log, owner)
    if not value["enabled"] or bound.get(str(room)) != audience:
        return None
    value, audiences = policy.normalize(value, world, account)
    if audiences != bound:
        return None
    allow = next((p["queries"] for p in value["groups"] if p["room"] == room), [])
    return Chain(
        path, account, room, owner, audience, version, value, tuple(allow), transport
    )


class _PolicyChanged(Exception):
    """内部哨兵：策略/配置/身份变化时停止本轮后续尝试。"""


def _final_policy_status(statuses, deadline_reached, fallback_status=None):
    rows = list(statuses)
    if fallback_status:
        rows.append(fallback_status)
    if deadline_reached and not any(s in ("empty", "no_sources") for s in rows):
        return "timeout"
    if not rows:
        return "timeout" if deadline_reached else "not_configured"
    if all(s == "empty" for s in rows):
        return "empty"
    if all(s == "no_sources" for s in rows):
        return "no_sources"
    if all(s == "timeout" for s in rows):
        return "timeout"
    if all(s == "resolver_busy" for s in rows):
        return "resolver_busy"
    if all(s == "unsupported" for s in rows):
        return "unsupported"
    if all(s in ("unknown", "unsupported", "missing_service") for s in rows):
        if any(s == "unknown" for s in rows):
            return "unknown"
        if any(s == "missing_service" for s in rows):
            return "missing_service"
        return "unsupported"
    return "error"


class PolicyChain(Chain):
    """ADR-033 §6 公开查询策略的执行端。

    与旧 Chain 保持同一调用形状（可直接作为 search 传入现有上下文层）：
- 先对 L1 提议的公开 query 做可验证策略校验；未授权/无法核验/跨群/私有/身份/
  凭据均返回明确状态且不发起任何 HTTP。
- 供应商链与旧 studio_search 的 chain/凭据/顺序/超时一致，只发送通过校验的最小
  公开查询词；供应商之后按需尝试独立配置的模型联网兜底链。
- 成功结果按 policy epoch/账号/群/身份版本化缓存；失败/超时/空结果/全部失败/取消
  结果在短时限内记住，重复调用同一 Chain 或重建 Chain 都不会重复外发。
- last / diagnostic() 提供结构化供应商、模型尝试摘要，供调用方落现有调用记录。
    """

    def __init__(
        self,
        path,
        account,
        room,
        owner,
        audience,
        snapshot,
        provider_version,
        provider_value,
        model_version,
        model_value,
        model_epoch,
        model_targets,
        *,
        transport=None,
        model_transport=None,
        allow_model_network=False,
        model_cfg=None,
    ):
        self.path = Path(path)
        self.account = account
        self.room = room
        self.owner = owner
        self.audience = audience
        self.version = snapshot.version
        self.epoch = snapshot.epoch
        self.config = dict(snapshot.value)
        self.audiences = dict(snapshot.audiences)
        self.provider_version = provider_version
        self.provider_value = provider_value
        self.model_version = model_version
        self.model_value = model_value
        self.model_epoch = model_epoch
        self.model_targets = tuple(model_targets)
        self.transport = transport
        self.model_transport = model_transport
        self.allow_model_network = allow_model_network is True
        self.model_cfg = model_cfg
        self.history = []
        self.last = {}
        self.timeout_ms = int(self.config["timeout_ms"])
        self.terms = ()
        self._authorized = {}
        self._started = 0
        self._in_flight = False
        self.fallback_result = None

    @property
    def available(self):
        vendors = bool(self.provider_value.get("chain"))
        models = bool(self.model_value.get("enabled") and self.model_targets)
        return vendors or models

    def runtime_config(self):
        return dict(
            enabled=True,
            mode="public_policy",
            approved_queries={str(self.room): []},
            max_calls=self.config["per_turn"],
            timeout_ms=self.timeout_ms,
            policy_version=self.version,
            policy_epoch=self.epoch,
            room=self.room,
        )

    def _snapshot(self):
        return public_policy.PolicySnapshot(
            self.owner, self.version, self.epoch, self.config, self.audiences
        )

    def _guard(self, log):
        try:
            snap = public_policy.current(log, self.owner)
        except ValueError as exc:
            raise worklog.Conflict(str(exc)) from exc
        if (
            snap.version != self.version
            or snap.epoch != self.epoch
            or snap.value != self.config
            or snap.audiences != self.audiences
            or snap.enabled is not True
            or snap.audiences.get(str(self.room)) != self.audience
        ):
            raise worklog.Conflict("本轮公开查询授权已变化。")
        expires = snap.value.get("expires_at", 0)
        if isinstance(expires, int) and expires and int(time.time()) >= expires:
            raise worklog.Conflict("公开查询策略已到期。")
        try:
            provider_version, provider_value, _ = policy.current(log, self.owner)
            model_version, model_value, model_epoch = model_fallback.current(log, self.owner)
        except ValueError as exc:
            raise worklog.Conflict(str(exc)) from exc
        if provider_version != self.provider_version or provider_value != self.provider_value:
            raise worklog.Conflict("搜索供应商配置已变化。")
        if (
            model_version != self.model_version
            or model_value != self.model_value
            or model_epoch != self.model_epoch
        ):
            raise worklog.Conflict("模型联网兜底配置已变化。")
        if self.model_cfg is not None and tuple(model_fallback.resolve_targets(
            self.model_cfg, log, self.owner, model_value
        )) != self.model_targets:
            raise worklog.Conflict("模型联网服务授权或配置已变化。")
        with closing(db.connect(self.path, readonly=True)) as world:
            if worklog.identity(world, self.account, self.room) != (self.owner, self.audience):
                raise worklog.Conflict("群身份已变化。")

    def authorize(self, query, material=None):
        """对一条 L1 提议做校验；allowed 时记住本轮已授权的最小公开查询词。"""
        decision = public_policy.validate_proposal(
            self._snapshot(),
            query,
            owner=self.owner,
            room=self.room,
            audience=self.audience,
            material=material,
            now=int(time.time()),
        )
        if decision.allowed:
            self._authorized[query] = decision
            self._authorized[decision.query] = decision
        return decision

    def _decision_for(self, query, material=None):
        if isinstance(query, str):
            if query in self._authorized:
                return self._authorized[query]
            normalized = public_policy.normalize_query(query)
            if normalized in self._authorized:
                return self._authorized[normalized]
        if material is not None:
            return self.authorize(query, material)
        return public_policy.validate_proposal(
            self._snapshot(),
            query,
            owner=self.owner,
            room=self.room,
            audience=self.audience,
            material=None,
            now=int(time.time()),
        )

    def diagnostic(self):
        """给调用方写入现有调用记录的结构化诊断（不含查询原文与凭据）。"""
        return {
            "mode": "public_policy",
            "status": self.last.get("status"),
            "policy_version": self.version,
            "policy_epoch": self.epoch,
            "room": self.room,
            "hits": self.last.get("hits", 0),
            "elapsed_ms": self.last.get("elapsed_ms", 0),
            "cached_outcome": bool(self.last.get("cached_outcome")),
            "vendors": [dict(item) for item in self.last.get("vendors", [])],
            "model_attempts": [dict(item) for item in self.last.get("model_attempts", [])],
            "fallback": dict(self.last.get("fallback", {})) if isinstance(self.last.get("fallback"), dict) else None,
        }

    def _finish(self, status, rows, started):
        self.last["status"] = status
        self.last["hits"] = len(rows)
        self.last["elapsed_ms"] = max(0, round((time.monotonic() - started) * 1000))
        self.last["mode"] = "public_policy"
        self.last["policy_version"] = self.version
        self.last["policy_epoch"] = self.epoch
        self.history.append(dict(self.last))
        self._in_flight = False
        return rows

    def _reserve_policy(self, key):
        now = int(time.time())
        with worklog.open_work(self.path, write=True) as log:
            self._guard(log)
            row = log.execute(
                "SELECT content,created FROM studio_search_cache WHERE audience=? AND digest=?",
                (self.audience, key),
            ).fetchone()
            if row is not None:
                try:
                    payload = json.loads(row[0])
                    created = int(row[1])
                except (TypeError, ValueError):
                    payload, created = None, 0
                if isinstance(payload, dict) and payload.get("kind") == "policy_outcome":
                    status = payload.get("status", "")
                    ttl = (
                        self.config["cache_minutes"] * 60
                        if status == "ok"
                        else public_policy.FAILURE_TTL
                    )
                    if ttl > 0 and created > now - ttl and created <= now:
                        return "outcome", payload
            if self._started >= self.config["per_turn"]:
                return "limit", {}
            day = _day(now)
            count_key = public_policy.count_key(self.audience)
            seen = log.execute(
                "SELECT taken FROM studio_search_counts WHERE audience=? AND day=?",
                (count_key, day),
            ).fetchone()
            if seen and seen[0] >= self.config["daily"]:
                return "daily_limit", {}
            log.execute(
                """INSERT INTO studio_search_counts VALUES(?,?,1)
                 ON CONFLICT(audience,day) DO UPDATE SET taken=taken+1""",
                (count_key, day),
            )
            self._started += 1
            return "go", {}

    def _store_outcome(
        self, key, status, rows=(), *, vendors=None, model_attempts=None, fallback=None
    ):
        with worklog.open_work(self.path, write=True) as log:
            self._guard(log)
            now = int(time.time())
            payload = dict(
                kind="policy_outcome",
                status=status,
                rows=list(rows) if status == "ok" else [],
                vendors=list(vendors or []),
                model_attempts=list(model_attempts or []),
                created=now,
            )
            if fallback is not None:
                payload["fallback"] = fallback
            log.execute(
                "DELETE FROM studio_search_cache WHERE audience=? AND created<=?",
                (self.audience, now - 86400),
            )
            log.execute(
                "INSERT OR REPLACE INTO studio_search_cache VALUES(?,?,?,?)",
                (self.audience, key, now, worklog.encode(payload)),
            )
            log.execute(
                """DELETE FROM studio_search_cache WHERE audience=? AND digest IN (
                SELECT digest FROM studio_search_cache WHERE audience=? ORDER BY created DESC,digest LIMIT -1 OFFSET ?)""",
                (self.audience, self.audience, CACHE_SIZE),
            )

    def _remember_cancel(self, key):
        if not self._in_flight or key is None:
            self._in_flight = False
            return
        try:
            self._store_outcome(
                key,
                "cancelled",
                [],
                vendors=self.last.get("vendors"),
                model_attempts=self.last.get("model_attempts"),
            )
        except Exception:
            # 取消必须原样上抛；补偿记录失败不改变调用方观察到的取消。
            pass
        self.last["status"] = "cancelled"
        self._in_flight = False

    def __call__(self, query, *, timeout_ms=None, guard=None, material=None):
        started = time.monotonic()
        self.last = dict(
            mode="public_policy",
            status="started",
            vendors=[],
            model_attempts=[],
            hits=0,
            policy_version=self.version,
            policy_epoch=self.epoch,
            room=self.room,
        )
        self.fallback_result = None
        self._in_flight = False
        key = None

        def call_guard():
            if not guard:
                return
            try:
                guard()
            except BaseException:
                self._remember_cancel(key)
                raise

        call_guard()
        config_errors = (worklog.Conflict, ValueError, KeyError, sqlite3.Error, OSError)
        try:
            decision = self._decision_for(query, material)
        except config_errors as exc:
            self.last["reason"] = str(exc)[:160]
            return self._finish("changed", [], started)
        if not decision.allowed:
            self.last.update(
                status=decision.status,
                reason=decision.reason,
                requires_confirmation=decision.requires_confirmation,
            )
            return self._finish(decision.status, [], started)
        normalized = decision.query
        key = public_policy.cache_digest(
            self.owner, self.room, self.audience, self.epoch, normalized
        )
        call_guard()
        try:
            action, cached = self._reserve_policy(key)
        except config_errors:
            return self._finish("changed", [], started)
        if action == "outcome":
            status = cached.get("status", "error")
            if cached.get("vendors"):
                self.last["vendors"] = cached["vendors"]
            if cached.get("model_attempts"):
                self.last["model_attempts"] = cached["model_attempts"]
            if cached.get("fallback"):
                self.last["fallback"] = cached["fallback"]
            self.last["cached_outcome"] = True
            if status == "ok":
                rows = cached.get("rows") if isinstance(cached.get("rows"), list) else []
                return self._finish("cache", rows, started)
            return self._finish(status, [], started)
        if action != "go":
            return self._finish(action, [], started)
        self._in_flight = True
        budget_ms = self.timeout_ms if timeout_ms is None else min(int(timeout_ms), self.timeout_ms)
        deadline = time.monotonic() + max(0, budget_ms) / 1000
        deadline_reached = False
        call_guard()
        for step in self.provider_value.get("chain") or []:
            if time.monotonic() >= deadline:
                deadline_reached = True
                break
            try:
                provider = step["provider"]
                title = policy.VENDORS[provider].title
                with worklog.open_work(self.path) as log:
                    self._guard(log)
                    secret = policy.credentials_for(log, self.owner, [provider])[provider]
                span = min(step["timeout"], deadline - time.monotonic())
            except config_errors:
                return self._finish("changed", [], started)
            if span <= 0:
                deadline_reached = True
                break
            call_guard()
            pstarted = time.monotonic()
            events.emit(
                "公开搜索",
                "开始访问 " + title,
                metrics={"时限": str(step["timeout"]) + " 秒"},
            )
            if secret:
                status, rows = asyncio.run(
                    _fetch(provider, secret, normalized, span, self.transport)
                )
            else:
                status, rows = "missing_key", []
            elapsed = time.monotonic() - pstarted
            if elapsed > span:
                status, rows = "timeout", []
            self.last["vendors"].append(
                dict(
                    provider=title,
                    provider_id=provider,
                    status=status,
                    hits=len(rows),
                    elapsed_ms=round(elapsed * 1000),
                )
            )
            events.emit(
                "公开搜索",
                title + (" 返回资料" if rows else " 未取得可用结果"),
                level="INFO" if rows else "WARNING",
                metrics={"结果": status, "条数": len(rows), "耗时": events.elapsed(pstarted)},
            )
            call_guard()
            if rows:
                try:
                    self._store_outcome(key, "ok", rows, vendors=self.last["vendors"])
                except config_errors:
                    return self._finish("changed", [], started)
                return self._finish("ok", rows, started)
        fallback_status = None
        if self.model_value.get("enabled") and self.model_targets and not deadline_reached:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                deadline_reached = True
            else:
                def fallback_guard():
                    # The fallback records its in-flight attempt before the outer
                    # cancellation handler persists the final diagnostic.
                    if guard:
                        guard()
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    try:
                        with worklog.open_work(self.path) as log:
                            self._guard(log)
                    except config_errors as exc:
                        raise _PolicyChanged(str(exc)) from exc
                fallback = model_fallback.ModelFallbackChain(
                    self.model_targets,
                    transport=self.model_transport,
                    allow_network=self.allow_model_network,
                    total_timeout_ms=min(int(self.model_value["total_timeout_ms"]),
                                         max(1, int(remaining * 1000))),
                    version=self.model_version,
                    epoch=self.model_epoch,
                )
                try:
                    result = fallback.search(
                        normalized,
                        timeout_ms=max(1, int(remaining * 1000)),
                        guard=fallback_guard,
                    )
                except _PolicyChanged:
                    self.last["model_attempts"] = [dict(item) for item in fallback.last.attempts]
                    self.last["fallback"] = fallback.last.to_dict(include_answer=False)
                    return self._finish("changed", [], started)
                except TimeoutError:
                    self.last["model_attempts"] = [dict(item) for item in fallback.last.attempts]
                    deadline_reached = True
                    fallback_status = "timeout"
                except BaseException:
                    self.last["model_attempts"] = [dict(item) for item in fallback.last.attempts]
                    self.last["fallback"] = fallback.last.to_dict(include_answer=False)
                    self._remember_cancel(key)
                    raise
                else:
                    self.fallback_result = result
                    self.last["model_attempts"] = [dict(item) for item in result.attempts]
                    self.last["fallback"] = result.to_dict(include_answer=False)
                    fallback_status = result.status
                    if result.status == "ok":
                        rows = model_fallback.rows_from_result(result)
                        if rows:
                            try:
                                self._store_outcome(
                                    key,
                                    "ok",
                                    rows,
                                    vendors=self.last["vendors"],
                                    model_attempts=self.last["model_attempts"],
                                    fallback=self.last["fallback"],
                                )
                            except config_errors:
                                return self._finish("changed", [], started)
                            self.last["model_answer"] = result.answer[:4000]
                            return self._finish("ok", rows, started)
                        fallback_status = "no_sources"
        final = _final_policy_status(
            [item["status"] for item in self.last.get("vendors", [])],
            deadline_reached,
            fallback_status,
        )
        self.last["reason"] = "all_failed" if final not in ("not_configured",) else "no_supplier"
        try:
            self._store_outcome(
                key,
                final,
                [],
                vendors=self.last.get("vendors"),
                model_attempts=self.last.get("model_attempts"),
                fallback=self.last.get("fallback"),
            )
        except config_errors:
            return self._finish("changed", [], started)
        return self._finish(final, [], started)


def for_policy_group(
    cfg, world, account, room, *, transport=None, model_transport=None,
    allow_model_network=False,
):
    """读取显式启用的账号/群策略；未启用、越权、过期或配置损坏时返回 None。"""
    if not hasattr(cfg, "path") or world is None:
        return None
    path = cfg.path("paths.world_db")
    if not path or not worklog.location(path).is_file():
        return None
    actual = world.execute("PRAGMA database_list").fetchone()[2]
    if not actual or Path(actual).resolve() != path.resolve():
        return None
    owner, audience = worklog.identity(world, account, room)
    try:
        with worklog.open_work(path) as log:
            snapshot = public_policy.current(log, owner)
            if (
                not snapshot.enabled
                or snapshot.audiences.get(str(room)) != audience
            ):
                return None
            expires = snapshot.value.get("expires_at", 0)
            if isinstance(expires, int) and expires and int(time.time()) >= expires:
                return None
            provider_version, provider_value, _ = policy.current(log, owner)
            model_version, model_value, model_epoch = model_fallback.current(log, owner)
            targets = model_fallback.resolve_targets(cfg, log, owner, model_value)
    except (ValueError, KeyError, sqlite3.Error, OSError):
        return None
    return PolicyChain(
        path,
        account,
        room,
        owner,
        audience,
        snapshot,
        provider_version,
        provider_value,
        model_version,
        model_value,
        model_epoch,
        targets,
        transport=transport,
        model_transport=model_transport,
        allow_model_network=allow_model_network,
        model_cfg=cfg,
    )
