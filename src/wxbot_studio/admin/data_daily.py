"""Versioned, scoped consent for member notes. No user-selected model, endpoint or callback."""

from contextlib import closing

from ..core.logging import credentials, public_text
from ..curator import manifest, workspace
from ..runtime import daily
from ..storage import db, worklog
from ..storage.jobs import current_ms
from .data_studio import groups, StudioError
from .data_assistant import _ticket, _confirm

_COMMON = {"account", "room"}
_PLAN = _COMMON | {"revision", "at", "members", "calls"}
_FIELDS = {
    "open": set(),
    "status": _COMMON,
    "preview": _PLAN,
    "enable": _PLAN | {"confirm", "ticket"},
    "pause": _COMMON | {"revision", "confirm"},
}


def dispatch(service, calendar, action, body, *, clock=current_ms):
    if action not in _FIELDS or set(body) != _FIELDS[action]:
        raise StudioError("不支持的日程操作或字段。")
    now = clock()
    with closing(db.connect(service.world_path, readonly=True)) as world:
        world.execute("BEGIN")
        keys = credentials(service.cfg)
        if action == "open":
            return dict(
                groups=[
                    dict(
                        r,
                        name=public_text(r["name"], keys),
                        owner=public_text(r["owner"], keys),
                    )
                    for r in groups(world)
                ]
            )
        scope = manifest.authorize(world, body["account"], body["room"])
        key = workspace.binding(world, scope)
        if action == "status":
            return dict(
                **daily.status(service, world, scope, key, now), **calendar.status(key)
            )
        revision = body["revision"]
        if type(revision) is not int or not 0 <= revision < 2**63 - 1:
            raise StudioError("日程版本无效。")
        with worklog.open_work(service.world_path) as log:
            daily._compare(log, key, revision, enabled=action == "pause")
        if action == "pause":
            if body.get("confirm") is not True:
                raise StudioError("请先确认暂停。")
            return dict(revision=daily.save(service, scope, key, revision, now))
        config, report = daily.plan_for(service, world, scope, body, now)
        room = next(
            r
            for r in groups(world)
            if r["room"] == body["room"] and r["account"] == body["account"]
        )
        report.update(
            room=public_text(room["name"], keys),
            account=public_text(room["owner"], keys),
        )
        bound = ["member-schedule-1", key, revision, report, config]
        if action == "preview":
            return {**report, "ticket": _ticket(bound)}
        _confirm(body, bound)
        return dict(revision=daily.save(service, scope, key, revision, now, config))
