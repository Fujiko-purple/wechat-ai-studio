"""Tarot controls and local draws bound to the current account and room."""

from contextlib import closing
import re

from ..runtime.games import service, policy, cards
from ..storage import db, worklog
from ..storage.jobs import current_ms
from .data_studio import StudioError, groups
from .examples import enabled as examples_enabled

_COMMON = {"account", "room"}
_FIELDS = dict(open=set(), status=_COMMON | {"mode"},
    save=_COMMON | {"revision", "config", "confirm"},
    save_defaults=_COMMON | {"revision", "value", "confirm"},
    assets=_COMMON | {"query"},
    play=_COMMON | {"player", "command", "event"})
PLAYERS = {"one": "小禾", "two": "阿岚", "three": "小林"}


def dispatch(cfg, action, body, *, now=None):
    examples = examples_enabled(cfg)
    if not examples and (action in ("play", "simulate") or action == "status" and body.get("mode") == "practice"):
        raise StudioError("本机未开启开发试玩，请查看本群运行记录。", 403)
    if action not in _FIELDS or set(body) != _FIELDS[action]:
        raise StudioError("不支持的塔罗操作或字段。")
    now = current_ms() if now is None else now
    if action == "open":
        with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as world:
            return dict(groups=groups(world), kinds=service.KINDS, players=PLAYERS if examples else {},
                        cards=[dict(id=c["id"],name=c["name"]) for c in cards.CARDS])
    account, room = body["account"], body["room"]
    if action == "status":
        return service.status(cfg, account, room, mode=body["mode"], now_ms=now)
    if action == "assets":
        query=body["query"]
        if not isinstance(query,str) or len(query)>80:
            raise StudioError("素材搜索词最多 80 字。")
        with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as world:
            worklog.identity(world,account,room)
            rows=world.execute("SELECT id,name,version,kind,enabled FROM media_assets WHERE account_scope_id=? AND enabled=1 AND instr(name,?)>0 ORDER BY name,id LIMIT 201",(account,query)).fetchall()
            return dict(items=[dict(r,image=f"/api/media/{account}/{r['id']}/image") for r in rows[:200]],more=len(rows)>200)
    if action == "play":
        if not isinstance(body["player"], str) or body["player"] not in PLAYERS or not isinstance(body["event"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}",body["event"]):
            raise StudioError("请选择试玩角色并重新提交。")
        return service.play(cfg, account, room, actor="practice:"+body["player"], name=PLAYERS[body["player"]],
            command=body["command"], event_id=body["event"], now_ms=now, mode="practice")
    if body["confirm"] is not True:
        raise StudioError("请确认本次设置。")
    if action=="save_defaults":
        with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
            worklog.identity(world,account,room)
        return policy.save(cfg,account,body["revision"],body["value"],now_ms=now)
    return service.update(cfg, account, room, revision=body["revision"], now_ms=now,
        mode="runtime", config=body["config"])
