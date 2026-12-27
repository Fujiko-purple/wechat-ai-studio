"""Short, reviewed observations of a single authorized group. No paths from the browser."""

from __future__ import annotations
import os

from .data import open_readonly, db_path
from .data_studio import groups, StudioError
from .data_assistant import _ticket, _confirm, _startup
from ..core.logging import credentials, public_text
from ..runtime import inbox, isolated, observe
from ..storage import schema_index

_TARGET = {"account", "room"}
_PLAN = _TARGET | {"minutes", "turns", "profile"}
_FIELDS = {
    "open": set(),
    "status": _TARGET,
    "preview": _PLAN,
    "start": _PLAN | {"confirm", "ticket"},
    "stop": _TARGET | {"key"},
}


def _catalog(cfg, world, controller):
    keys = credentials(cfg)
    items = [
        {
            **entry,
            "name": public_text(entry["name"], keys),
            "owner": public_text(entry["owner"], keys),
        }
        for entry in groups(world)
    ]
    with controller.lock:
        current = controller.current
    focus = None
    if current and any(
        (r["account"], r["room"]) == (current.target.account, current.target.room)
        for r in items
    ):
        try:
            current.target.check(world)
        except inbox.Stale:
            pass
        else:
            focus = dict(
                account=current.target.account,
                room=current.target.room,
                active=current.snapshot()["active"],
            )
    enabled = bool(cfg.path("v3.db_path") and cfg.path("v3.db_path").is_file())
    index = db_path(cfg, "paths.index_db")
    valid = False
    if index and index.is_file():
        with open_readonly(index) as cache:
            valid = schema_index.meta(cache).get("build_mode") == "studio_text_copy"
    allowed = (
        cfg.get("bot.shadow_mode") is True and cfg.get("bot.send_enabled") is False
    )
    warning = (
        "本次配置未明确禁发，无法启动预演。"
        if not allowed
        else "本次没有可用的只读消息源。"
        if not enabled
        else "需要使用已经核对的全文副本启动管理台。"
        if not valid
        else ""
    )
    return dict(
        groups=items,
        focus=focus,
        model_ready=bool(os.environ.get("STUDIO_EVAL_KEY")),
        warning=warning,
        minutes=observe.DURATIONS,
        limits=observe.LIMITS,
    )


def dispatch(cfg, controller, action, payload):
    if action not in _FIELDS or set(payload) != _FIELDS[action]:
        raise StudioError("预演参数不完整或包含不支持的选项。")
    with open_readonly(db_path(cfg, "paths.world_db")) as world:
        world.execute("BEGIN")
        if action == "open":
            return _catalog(cfg, world, controller)
        account, room = payload["account"], payload["room"]
        target = inbox.Binding.select(world, account, room)
        if action in ("status", "stop"):
            key = payload.get("key", "")
            if action == "stop" and (type(key) is not str or len(key) != 24):
                raise StudioError("请重新选择要停止的预演。")
            return controller.status(account, room, stop_key=key)
        plan = observe.Plan(payload["minutes"], payload["turns"], payload["profile"])
        plan.check()
        startup = _startup(cfg) if plan.profile else {}
        selected = isolated.selection(
            cfg,
            account,
            room,
            profile=plan.profile,
            default_persona="" if startup.get("masked") else startup.get("persona", ""),
        )
        if selected.target != target:
            raise inbox.Stale("账号或群已变更。")
        visible = next(
            r for r in groups(world) if (r["account"], r["room"]) == (account, room)
        )
        keys = credentials(cfg)
        report = dict(
            account=account,
            room=room,
            name=public_text(visible["name"], keys),
            owner=public_text(visible["owner"], keys),
            minutes=plan.minutes,
            turns=plan.turns,
            profile=plan.profile,
            revision=selected.revision,
            window=selected.config.get("context.recent_message_count"),
            calls=plan.turns * 2,
        )
        bound = ["observe-1", report, selected.stamp, selected.source.stream_id]
        if action == "preview":
            selected.source.head()
            return dict(**report, ticket=_ticket(bound))
        claim = _confirm(payload, bound)
    return controller.start(selected, plan, claim)
