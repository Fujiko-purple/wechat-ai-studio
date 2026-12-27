"""Account defaults, explicit group overrides and validated card-to-asset mappings."""

import json
from contextlib import closing
from ...storage import worklog, db
from ...ontology import media_assets

KINDS = {"tarot": "塔罗牌"}
DEFAULT = dict(enabled=False, features={"tarot": True}, inherit=False, expressive=False, tarot_assets={})
GLOBAL = dict(mode="allowlist", allow=[], deny=[], new_default=False,
              features={"tarot": True}, expressive=False, tarot_assets={})
LEGACY_FEATURES = {"blackjack", "fortune", "checkin", "dice"}


def normalize(value):
    if not isinstance(value, dict) or not {"enabled", "features"} <= set(value) <= set(DEFAULT) | {"daily_games"}:
        raise ValueError("塔罗设置字段不完整。")
    value = {**DEFAULT, **value}
    if (type(value["enabled"]) is not bool or type(value["inherit"]) is not bool
            or type(value["expressive"]) is not bool
            or not isinstance(value["features"], dict) or "tarot" not in value["features"]
            or set(value["features"]) - {"tarot"} - LEGACY_FEATURES
            or type(value["features"]["tarot"]) is not bool):
        raise ValueError("请选择完整的塔罗开关。")
    mappings = value["tarot_assets"]
    faces = {str(n) + suffix for n in range(22) for suffix in ("-up", "-rev")}
    if (not isinstance(mappings, dict) or set(mappings) - faces
            or any(not isinstance(v,str) or not v.startswith("asset_") or len(v)>80 for v in mappings.values())):
        raise ValueError("请选择有效牌面对应的素材。")
    return dict(enabled=value["enabled"], features={"tarot":value["features"]["tarot"]},
                inherit=value["inherit"], expressive=value["expressive"], tarot_assets=dict(mappings))


def bucket(world, account):
    return worklog.digest(["games-policy-v1",worklog.identity(world,account)])


def normalize_global(world, account, value):
    if not isinstance(value,dict) or set(value)!=set(GLOBAL) or value["mode"] not in ("allowlist","denylist") or type(value["new_default"]) is not bool:
        raise ValueError("账号默认玩法规则不完整。")
    rooms = {r[0] for r in world.execute("SELECT group_scope_id FROM account_groups WHERE account_scope_id=? AND state='active'",(account,))}
    for key in ("allow","deny"):
        if not isinstance(value[key],list) or any(type(n) is not int or n not in rooms for n in value[key]):
            raise ValueError("名单含当前账号不可管理的群。")
    if set(value["allow"]) & set(value["deny"]):
        raise ValueError("同一个群不能同时允许和停用。")
    normalize(dict(enabled=value["new_default"], **{k:value[k] for k in ("features","expressive","tarot_assets")}))
    return value


def read(log, world, account):
    row=log.execute("SELECT revision,config FROM studio_games WHERE bucket=?",(bucket(world,account),)).fetchone() if worklog.exists(log,"studio_games") else None
    return (row[0],json.loads(row[1])) if row else (0,json.loads(worklog.encode(GLOBAL)))


def effective(log, world, account, room, value, *, mode):
    version, defaults=read(log,world,account)
    if mode=="practice":
        return dict(value,enabled=True),version,"独立试玩"
    if not value["inherit"]:
        return value,version,"本群单独设置"
    enabled = True if room in defaults["allow"] else False if room in defaults["deny"] else defaults["new_default"]
    result=normalize(dict(enabled=enabled,inherit=True,**{k:defaults[k] for k in ("features","expressive","tarot_assets")}))
    return result,version,"账号默认规则"


def validate_assets(world, account, mappings):
    for uid in mappings.values():
        media_assets.asset(world,account,uid,enabled=True)


def card_asset(world, account, config, result):
    card=result.get("card")
    if not isinstance(card,dict):
        return None
    from .cards import CARDS
    number=next((c["id"] for c in CARDS if c["name"]==card.get("name")),None)
    key=str(number)+("-rev" if card.get("reversed") else "-up")
    uid=config["tarot_assets"].get(key)
    if not uid:
        return None
    try:
        row=media_assets.asset(world,account,uid,enabled=True)
    except media_assets.MediaError:
        return None
    return dict(id=row["id"],version=row["version"],kind=row["kind"])


def save(cfg, account, revision, value, *, now_ms):
    with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
        worklog.identity(world,account)
        value=normalize_global(world,account,value)
        validate_assets(world,account,value["tarot_assets"])
        key=bucket(world,account)
        with worklog.open_work(cfg.path("paths.world_db"),write=True) as log:
            actual,old=read(log,world,account)
            if type(revision) is not int or revision!=actual:
                raise worklog.Conflict("账号默认规则已更新，请重新打开。")
            previous=log.execute("SELECT state FROM studio_games WHERE bucket=?",(key,)).fetchone()
            history=json.loads(previous[0]) if previous else []
            history=[*history,dict(version=actual,config=old,at=now_ms)]
            log.execute("INSERT INTO studio_games VALUES(?,?,?,?,?) ON CONFLICT(bucket) DO UPDATE SET revision=excluded.revision,config=excluded.config,state=excluded.state,updated_ms=excluded.updated_ms",
                (key,actual+1,worklog.encode(value),worklog.encode(history),now_ms))
    return dict(revision=actual+1)
