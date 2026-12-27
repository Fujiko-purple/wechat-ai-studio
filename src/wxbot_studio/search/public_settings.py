"""Per-account opt-in for the approved-query boundary. No request is sent while editing."""

from __future__ import annotations
from dataclasses import dataclass
import json
import secrets
from ..core.logging import public_text, redact_contacts
from ..storage import local_secrets, worklog


@dataclass(frozen=True)
class Endpoint:
    title: str
    url: str
    timeout: int


VENDORS = {
    "tavily": Endpoint("Tavily", "https://api.tavily.com/search", 20),
    "exa": Endpoint("Exa", "https://api.exa.ai/search", 20),
    "parallel": Endpoint("Parallel", "https://api.parallel.ai/v1/search", 30),
}
FIELDS = {"enabled", "chain", "groups", "per_turn", "daily", "cache_minutes"}


def defaults():
    return dict(
        enabled=False, chain=[], groups=[], per_turn=2, daily=50, cache_minutes=60
    )


def current(log, owner):
    if not worklog.exists(log, "studio_search"):
        return 0, defaults(), {}
    row = log.execute(
        "SELECT version,settings FROM studio_search WHERE owner=?", (owner,)
    ).fetchone()
    if row is None:
        return 0, defaults(), {}
    body = json.loads(row[1])
    return row[0], body["value"], body.get("audiences", {})


def _rows(log, owner):
    if not worklog.exists(log, "studio_services"):
        return {}
    return {
        row["name"]: row
        for row in log.execute(
            "SELECT name,version,protected FROM studio_services WHERE owner=? AND kind='search'",
            (owner,),
        )
        if row["name"] in VENDORS
    }


def _binding(owner, key):
    return worklog.digest(["studio-search-v1", owner, key, VENDORS[key].url])


def _credential(row, owner, key):
    if not row or not row["protected"]:
        return ""
    return local_secrets.unseal(row["protected"], _binding(owner, key))


def credentials_for(log, owner, selected):
    found = _rows(log, owner)
    return {
        key: _credential(found.get(key), owner, key)
        for key in selected
        if key in VENDORS
    }


def _write_key(log, owner, key, text):
    if not isinstance(key, str) or key not in VENDORS or not isinstance(text, str):
        raise ValueError("请核对搜索供应商和密钥。")
    cipher = local_secrets.seal(text, _binding(owner, key)) if text else b""
    log.execute(
        """INSERT INTO studio_services(owner,name,version,kind,enabled,settings,protected)
        VALUES(?,?,1,'search',?,'{}',?) ON CONFLICT(owner,kind,name)
        DO UPDATE SET version=studio_services.version+1,enabled=excluded.enabled,protected=excluded.protected""",
        (owner, key, int(bool(text)), cipher),
    )
    restored = credentials_for(log, owner, [key])[key]
    if not secrets.compare_digest(text, restored):
        raise ValueError("密钥未能安全保存。")


def _commit(log, owner, expected, config, audiences):
    current_version, _, _ = current(log, owner)
    if type(expected) is not int or expected != current_version:
        raise worklog.Conflict("搜索配置已更新，请刷新核对后再保存。")
    version = expected + 1
    log.execute(
        """INSERT INTO studio_search VALUES(?,?,?,?) ON CONFLICT(owner)
        DO UPDATE SET version=excluded.version,settings=excluded.settings,updated=excluded.updated""",
        (
            owner,
            version,
            worklog.encode(dict(value=config, audiences=audiences)),
            worklog.utc_now_iso(),
        ),
    )
    # A changed key or approved scope invalidates cached responses but not the day's budget.
    for group in audiences.values():
        log.execute("DELETE FROM studio_search_cache WHERE audience=?", (group,))
    return version


def _integer(n, lo, hi):
    return type(n) is int and lo <= n <= hi


def normalize(value, world, account, keys=()):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("搜索设置字段不完整。")
    enabled = value["enabled"]
    groups = value["groups"]
    chain = value["chain"]
    if (
        type(enabled) is not bool
        or not isinstance(groups, list)
        or len(groups) > 256
        or not isinstance(chain, list)
        or len(chain) > len(VENDORS)
    ):
        raise ValueError("请核对搜索启用状态、供应商和群范围。")
    if not (
        _integer(value["per_turn"], 1, 6)
        and _integer(value["daily"], 0, 10000)
        and _integer(value["cache_minutes"], 0, 1440)
    ):
        raise ValueError("每轮查询数应为 1 到 6，每天最多 10000 次，缓存不超过一天。")
    vendors = set()
    for step in chain:
        if (
            not isinstance(step, dict)
            or set(step) != {"provider", "timeout"}
            or not isinstance(step["provider"], str)
            or step["provider"] not in VENDORS
            or step["provider"] in vendors
            or not _integer(step["timeout"], 1, 60)
        ):
            raise ValueError("请选择不同的搜索服务商，每家超时设为 1 到 60 秒。")
        vendors.add(step["provider"])
    approved = []
    audiences = {}
    for target in groups:
        if not isinstance(target, dict) or set(target) != {"room", "queries"}:
            raise ValueError("请检查群授权。")
        room = target["room"]
        audience = worklog.identity(world, account, room)[1]
        if str(room) in audiences:
            raise ValueError("同一个群只能设置一次。")
        items = target["queries"]
        if not isinstance(items, list) or not 1 <= len(items) <= 200:
            raise ValueError("请为每个选中的群填写 1 到 200 个完整公开查询词。")
        queries = []
        for item in items:
            if (
                not isinstance(item, str)
                or not 1 <= len(item.strip()) <= 180
                or not item.isprintable()
                or public_text(item, keys) != item
                or redact_contacts(item) != item
            ):
                raise ValueError(
                    "公开查询词请勿包含网址、账号、联系方式或凭据，每行 1 到 180 字。"
                )
            if item.strip() not in queries:
                queries.append(item.strip())
        audiences[str(room)] = audience
        approved.append(dict(room=room, queries=queries))
    if enabled and not (vendors and approved):
        raise ValueError("启用前至少选择一家供应商，并为一个群批准查询词。")
    return dict(value, groups=approved), audiences


def view(log, owner):
    version, value, _ = current(log, owner)
    rows = _rows(log, owner)
    return dict(
        version=version,
        value=value,
        can_save_keys=local_secrets.available(),
        vendors=[
            dict(
                id=k,
                title=v.title,
                address=v.url,
                timeout=v.timeout,
                auth=bool(k in rows and rows[k]["protected"]),
            )
            for k, v in VENDORS.items()
        ],
    )


def save(log, world, account, version, value, keys=()):
    owner = worklog.identity(world, account)
    value, audiences = normalize(value, world, account, keys)
    if value["enabled"]:
        targets = [step["provider"] for step in value["chain"]]
        credentials = credentials_for(log, owner, targets)
        if not all(credentials.values()):
            raise ValueError("请先为每家已选服务配置密钥。")
        normalize(value, world, account, tuple(credentials.values()))
    return _commit(log, owner, version, value, audiences)


def change_key(log, owner, expected, key, text, *, clear=False):
    version, config, audiences = current(log, owner)
    if type(expected) is not int or expected != version:
        raise worklog.Conflict("密钥或搜索设置已更新，请重新核对。")
    if type(clear) is not bool or not isinstance(text, str) or clear == bool(text):
        raise ValueError("请输入新密钥。清除时需单独确认。")
    if (
        clear
        and config["enabled"]
        and any(r["provider"] == key for r in config["chain"])
    ):
        raise ValueError("正在使用此供应商，请先停用搜索或将它移出顺序。")
    if text and text in json.dumps(config.get("groups", []), ensure_ascii=False):
        raise ValueError("请不要在查询词中写入密钥。")
    _write_key(log, owner, key, text)
    return _commit(log, owner, version, config, audiences)


def migrate(log, world, account, settings, keys):
    owner = worklog.identity(world, account)
    existing = _rows(log, owner)
    version, prior, audiences = current(log, owner)
    config, scopes = normalize(settings, world, account, tuple(keys.values()))
    if config["enabled"] or scopes:
        raise ValueError("迁移不能启用联网搜索。")
    added = []
    for key, secret in keys.items():
        if secret and key not in existing:
            _write_key(log, owner, key, secret)
            added.append(key)
    if not version or added:
        version = _commit(log, owner, version, prior if version else config, audiences)
    return dict(
        version=version, added=added, unchanged=[key for key in keys if key in existing]
    )
