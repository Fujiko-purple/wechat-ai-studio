"""Search configuration and single-query tests. Keys stay on the server."""

from __future__ import annotations
import time
from ..core.logging import credentials
from ..core import events
from ..search import public_settings as policy, public_providers
from ..storage import worklog
from .data import db_path, open_readonly
from .data_assistant import _accounts, _confirm, _ticket
from .data_studio import StudioError

BASE = {"account", "version"}
CONSENT = {"ticket", "confirm"}
FIELDS = {
    "open": {"account"},
    "review": BASE | {"value"},
    "save": BASE | {"value"} | CONSENT,
    "credential": BASE | {"provider", "text", "clear", "confirm"},
    "check": BASE | {"room", "query"},
    "test": BASE | {"room", "query"} | CONSENT,
}


def brief(world, log, account):
    owner = worklog.identity(world, account)
    state = policy.view(log, owner)
    rooms = next(a for a in _accounts(world) if a["id"] == account)["rooms"]
    for room in rooms:
        audience = worklog.identity(world, account, room["id"])[1]
        room["today"] = public_providers.taken(log, audience)
    return dict(state, rooms=rooms)


def dispatch(cfg, action, body):
    if action not in FIELDS or set(body) != FIELDS[action]:
        raise StudioError("搜索参数无效。")
    account = body["account"]
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as world:
        world.execute("BEGIN")
        owner = worklog.identity(world, account)
        with worklog.open_work(path) as log:
            if action == "open":
                return brief(world, log, account)
            version, prior, _ = policy.current(log, owner)
            if type(body["version"]) is not int or body["version"] != version:
                raise worklog.Conflict("本账号的搜索设置已更新，重新读取后再保存。")
            if action in ("review", "save"):
                secrets = policy.credentials_for(log, owner, policy.VENDORS)
                value, scopes = policy.normalize(
                    body["value"],
                    world,
                    account,
                    (*credentials(cfg), *secrets.values()),
                )
                if value["enabled"] and not all(
                    secrets[s["provider"]] for s in value["chain"]
                ):
                    raise StudioError("请先为全部选中的搜索供应商配置密钥。")
                decision = ["public-settings-1", owner, version, value, scopes]
                if action == "review":
                    return dict(value=value, ticket=_ticket(decision))
                _confirm(body, decision)
            elif action == "credential":
                if body["confirm"] is not True:
                    raise StudioError("请确认更新凭据。")
            else:
                chain = public_providers.for_group(cfg, world, account, body["room"])
                query = body["query"]
                if (
                    not chain
                    or chain.version != version
                    or not isinstance(query, str)
                    or query not in chain.terms
                ):
                    raise StudioError("请先启用本群的搜索并批准这个完整查询词。")
                decision = ["public-query-1", owner, chain.audience, version, query]
                if action == "check":
                    return dict(
                        ticket=_ticket(decision),
                        query=query,
                        providers=[
                            policy.VENDORS[s["provider"]].title for s in prior["chain"]
                        ],
                    )
                uid = _confirm(body, decision)
        if action in ("save", "credential"):
            with worklog.open_work(path, write=True) as log:
                if action == "save":
                    policy.save(log, world, account, version, value, credentials(cfg))
                else:
                    policy.change_key(
                        log,
                        owner,
                        version,
                        body["provider"],
                        body["text"],
                        clear=body["clear"],
                    )
                return brief(world, log, account)
    # Claim before sending. No model call and no messaging channel.
    with worklog.open_work(path, write=True) as log:
        stamp = int(time.time())
        if not log.execute(
            "INSERT OR IGNORE INTO studio_search_checks VALUES(?,?,?)",
            (owner, uid, stamp),
        ).rowcount:
            raise worklog.Conflict("已提交过这次试查。")
        log.execute("DELETE FROM studio_search_checks WHERE created<?", (stamp - 3600,))
    with events.bind(account=account, room=body["room"]):
        rows = chain(query, timeout_ms=chain.timeout_ms)
        return dict(rows=rows, attempt=chain.last)
