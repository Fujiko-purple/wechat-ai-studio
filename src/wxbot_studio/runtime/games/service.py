"""Scoped activity state, receipts and operator controls. Every play is one transaction."""

from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import random

from ...storage import db, worklog
from ...core.message_text import visible
from ...pipeline.gate import detect_mention
from ...ontology import room_policy
from ..inbox import Binding, Stale
from . import cards, daily_rules

from . import policy
from .policy import KINDS, DEFAULT, normalize


def _bucket(world, account, room, mode):
    if mode not in ("practice", "runtime"):
        raise ValueError("请选择试玩或运行记录。")
    owner, audience = worklog.identity(world, account, room)
    return worklog.digest(["games-v1", owner, audience, mode])


def _read(log, bucket):
    row = log.execute("SELECT revision,config,state FROM studio_games WHERE bucket=?", (bucket,)).fetchone() if worklog.exists(log, "studio_games") else None
    if not row:
        return 0, normalize(dict(DEFAULT, inherit=True)), dict(kv={}, names={}, daily={}, uses={}, feed=[])
    return row[0], normalize(json.loads(row[1])), json.loads(row[2])


def _save(log, bucket, revision, config, state, now):
    log.execute("INSERT INTO studio_games VALUES(?,?,?,?,?) ON CONFLICT(bucket) DO UPDATE SET revision=excluded.revision,config=excluded.config,state=excluded.state,updated_ms=excluded.updated_ms",
                (bucket, revision, worklog.encode(config), worklog.encode(state), now))


def _day(now):
    return datetime.fromtimestamp(now / 1000, ZoneInfo("Asia/Shanghai")).date()


def _perform(state, actor, command, now, rng):
    if not daily_rules.parse(command):
        return dict(handled=False, text="")
    today = _day(now).isoformat()
    key = "tarot:" + actor
    previous = state["daily"].get(key, {})
    if previous.get("date") != today:
        previous = next((r for r in reversed(state.get("tarot_history", []))
                         if r["actor"] == actor and _day(r["at"]).isoformat() == today), {})
        if previous:
            previous = dict(previous, date=today)
    if previous.get("date") == today:
        return dict(handled=True, kind="tarot", text="今天的塔罗牌是 " + previous["text"],
                    card=previous.get("card"), repeated=True)
    card = cards.draw_tarot(rng.randrange(2**63))
    text = "抽到 " + card["name"] + ("（逆位）" if card["reversed"] else "（正位）") + "。" + card["meaning"]
    if state["daily"].get(key, {}).get("date", "") <= today:
        state["daily"][key] = dict(date=today, text=text, actor=actor, kind="tarot", card=card)
    return dict(handled=True, kind="tarot", text=text, card=card)


def _present(result, world, account, config):
    card = result.get("card") or {}
    facts = dict(name=card.get("name", ""), position="逆位" if card.get("reversed") else "正位",
                 keywords=card.get("keywords", []), meaning=card.get("meaning", ""),
                 repeated=bool(result.get("repeated")), text=result["text"])
    return dict(result, scene=dict(kind="tarot", facts=facts,
                                  allow_polish=bool(config["expressive"] and card.get("name"))),
                media_asset=policy.card_asset(world, account, config, result))


def play(cfg, account, room, *, actor, name, command, event_id, now_ms, mode="runtime", rng=None):
    if (not all(isinstance(v, str) and v.strip() for v in (actor, name, command, event_id))
            or len(command) > 500 or len(event_id) > 160 or len(actor) > 200 or len(name) > 80
            or type(now_ms) is not int or now_ms <= 0):
        raise ValueError("玩法请求缺少有效的发言者、命令或消息编号。")
    if not daily_rules.parse(command):
        return dict(handled=False, text="")
    path = cfg.path("paths.world_db")
    with closing(db.connect(path, readonly=True)) as world:
        world.execute("BEGIN")
        bucket = _bucket(world, account, room, mode)
        if mode == "runtime" and room_policy.read(world, room)[0]["paused"]:
            return dict(handled=False, text="", reason="room_paused")
        if mode == "runtime":
            with worklog.open_work(path) as prior:
                if not policy.effective(prior, world, account, room, _read(prior, bucket)[1], mode=mode)[0]["enabled"]:
                    return dict(handled=False, text="", reason="disabled")
        with worklog.open_work(path, write=True) as log:
            revision, stored, state = _read(log, bucket)
            config, _, _ = policy.effective(log, world, account, room, stored, mode=mode)
            stamp = worklog.digest([actor, command])
            old = log.execute("SELECT stamp,result FROM studio_game_events WHERE bucket=? AND event_id=?", (bucket, event_id)).fetchone()
            if old:
                if old[0] != stamp:
                    raise Stale("同一消息编号的内容已变化。")
                return _present(dict(json.loads(old[1]), duplicate=True), world, account, config)
            if not config["enabled"] or not config["features"]["tarot"]:
                return dict(handled=False, text="", reason="disabled")
            actor_key = "player_" + worklog.digest(actor)[:24]
            state["names"][actor_key] = name
            result = _perform(state, actor_key, command.strip(), now_ms, rng or random.SystemRandom())
            if not result["handled"]:
                return result
            today = _day(now_ms).isoformat()
            if not result.get("repeated"):
                usage = state["uses"].setdefault(today, {})
                usage["tarot"] = usage.get("tarot", 0) + 1
                state.setdefault("tarot_history", []).append(
                    dict(actor=actor_key, text=result["text"], card=result.get("card"), at=now_ms))
            result = _present(result, world, account, config)
            _save(log, bucket, revision + 1, stored, state, now_ms)
            log.execute("INSERT INTO studio_game_events VALUES(?,?,?,?,?)", (bucket, event_id, stamp, worklog.encode(result), now_ms))
            return result


def for_message(cfg, world, message, *, now_ms):
    """Only a verified archived message can enter the runtime activity ledger."""
    account, room = message.get("account_scope_id"), message.get("group_scope_id")
    target = Binding.select(world, account, room)
    row = world.execute("SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?", (message.get("msg_uid"), room)).fetchone()
    if (row is None or row["sender_wxid"] != message.get("sender_wxid") or row["content"] != message.get("content")
            or not row["sender_wxid"] or row["sender_wxid"] == target.owner_key or message.get("is_own") != 0):
        raise Stale("玩法发言者与本群存档不一致。")
    room_rules = room_policy.effective(world, room, (target.name,))
    command, _ = detect_mention(visible(row["content"]).text, room_rules["names"])
    if not command:
        return dict(handled=False, text="")
    return play(cfg, account, room, actor=row["sender_wxid"], name=row["sender_name"] or "群友",
                command=command, event_id=row["msg_uid"], now_ms=row["ts_ms"], mode="runtime")


def is_enabled_command(world, message):
    """Read-only eligibility for explicit activity commands without a robot mention."""
    account, room = message.get("account_scope_id"), message.get("group_scope_id")
    target = Binding.select(world, account, room)
    if message.get("is_own") != 0 or not message.get("sender_wxid") or message["sender_wxid"] == target.owner_key:
        return False
    room_rules = room_policy.effective(world, room, (target.name,))
    if room_rules["paused"]:
        return False
    path = world.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return False
    bucket = _bucket(world, account, room, "runtime")
    with worklog.open_work(path) as log:
        _, stored, _ = _read(log, bucket)
        config, _, _ = policy.effective(log, world, account, room, stored, mode="runtime")
    if not config["enabled"]:
        return False
    command, _ = detect_mention(visible(message.get("content")).text, room_rules["names"])
    return bool(config["features"]["tarot"] and daily_rules.parse(command))


def status(cfg, account, room, *, mode, now_ms):
    with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as world:
        bucket = _bucket(world, account, room, mode)
        with worklog.open_work(cfg.path("paths.world_db")) as log:
            revision, stored, state = _read(log, bucket)
            config, policy_revision, origin = policy.effective(log, world, account, room, stored, mode=mode)
            defaults = policy.read(log,world,account)[1]
    today = _day(now_ms).isoformat()
    cutoff = (_day(now_ms) - timedelta(days=6)).isoformat()
    history = state.get("tarot_history", [])
    if not history:
        history = [dict(actor=r["actor"], text=r["text"], card=r.get("card"), at=0, day=r["date"])
                   for r in state["daily"].values() if r.get("kind")=="tarot"]
    rows = [dict(r, name=state["names"].get(r["actor"], "历史成员")) for r in history[-100:][::-1]]
    return dict(revision=revision, config=config, stored=stored, policy_revision=policy_revision,
        defaults=defaults, origin=origin, mode=mode, history=rows, history_total=len(history),
        feed=[dict(actor=r["name"], command="抽塔罗", text=r["text"], at=r["at"]) for r in rows[:20][::-1]],
        usage={"tarot":dict(today=state["uses"].get(today, {}).get("tarot", 0),
                           week=sum(v.get("tarot", 0) for day,v in state["uses"].items() if day>=cutoff))})


def update(cfg, account, room, *, mode, revision, now_ms, config=None, reset=False):
    with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as world:
        bucket = _bucket(world, account, room, mode)
        with worklog.open_work(cfg.path("paths.world_db"), write=True) as log:
            actual, old, state = _read(log, bucket)
            if type(revision) is not int or revision != actual:
                raise Stale("玩法状态已更新，请刷新后重试。")
            if reset:
                raise ValueError("旧玩法复位已停用，历史记录继续保留。")
            if config is not None:
                config = normalize(config)
                policy.validate_assets(world, account, config["tarot_assets"])
            _save(log, bucket, actual+1, config if config is not None else old, state, now_ms)
    return dict(revision=actual+1)
