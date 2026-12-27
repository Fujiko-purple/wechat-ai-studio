"""Prepare an isolated receiver. Only the new, private directory gets an upgraded schema."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import shutil
import tempfile
import sqlite3
from collections import Counter

from . import inbox, media_intake
from ..access.tail import V3Tail
from ..core.config import Config
from ..core import events
from ..curator import shadow
from ..context.grounding import resolve_scopes
from ..pipeline import preferences
from ..ontology import room_policy
from ..search.syncer import IndexSyncer
from ..search.text_snapshot import verify_snapshot
from ..storage import db, worklog, schema_world, schema_index
from ..storage.jobs import current_ms


def copy_database(source, target):
    """Use SQLite backup, including committed WAL contents. Never modify an existing file."""
    if (
        target.exists()
        or target.is_symlink()
        or not source.is_file()
        or "wechat-ai-bot-v3" in (p.casefold() for p in target.resolve().parts)
    ):
        raise shadow.Refused("只可写入新建的临时目录。")
    with (
        closing(db.connect(source, readonly=True)) as origin,
        closing(db.connect(target)) as replica,
    ):
        origin.execute("PRAGMA query_only=ON")
        origin.execute("BEGIN")
        origin.backup(replica)


@dataclass(frozen=True)
class Selection:
    target: inbox.Binding
    source: V3Tail = field(repr=False)
    stamp: str
    owner: str
    audience: str
    scope: object = field(repr=False)
    revision: int
    config: Config = field(repr=False)
    persona: str = field(repr=False)

    def check(self, world):
        self.target.check(world)
        if (
            _stamp(world, self.target, self.config, self.revision, self.persona)
            != self.stamp
        ):
            raise inbox.Stale("本群配置或知识已更新，请重新预演。")


def _game_state(world, target):
    from .games.service import _bucket
    path = world.execute("PRAGMA database_list").fetchone()[2]
    with worklog.open_work(path) as log:
        if not worklog.exists(log, "studio_games"):
            return None
        row = log.execute("SELECT * FROM studio_games WHERE bucket=?",
                          (_bucket(world, target.account, target.room, "runtime"),)).fetchone()
        return tuple(row) if row else None


def _media_stamp(world, target):
    if not worklog.exists(world, "media_assets"):
        return [[], [], []]
    return [
        [tuple(r) for r in world.execute(
            "SELECT id,version,enabled,digest FROM media_assets WHERE account_scope_id=? ORDER BY id", (target.account,))],
        [tuple(r) for r in world.execute(
            "SELECT version,settings_json FROM media_preferences WHERE account_scope_id=?", (target.account,))],
        [tuple(r) for r in world.execute(
            "SELECT msg_uid,asset_id FROM media_message_refs WHERE account_scope_id=? AND group_scope_id=? ORDER BY msg_uid,asset_id",
            (target.account, target.room))],
    ]


def _game_policy(world, target):
    from .games.policy import bucket
    path = world.execute("PRAGMA database_list").fetchone()[2]
    with worklog.open_work(path) as log:
        if not worklog.exists(log, "studio_games"):
            return None
        row = log.execute("SELECT * FROM studio_games WHERE bucket=?", (bucket(world, target.account),)).fetchone()
        return tuple(row) if row else None


def _stamp(world, target, cfg, revision, persona):
    latest = world.execute("SELECT coalesce(max(seq),0) FROM outbox_events").fetchone()[
        0
    ]
    game = _game_state(world, target)
    policy = _game_policy(world, target)
    try:
        intake_stamp = media_intake.source_signature(cfg, world, target.account)
    except ValueError:
        intake_stamp = worklog.digest(["unavailable", cfg.get("media.intake_roots")])
    return worklog.digest(
        [
            game[:3] if game else None,
            policy[:3] if policy else None,
            _media_stamp(world, target),
            intake_stamp,
            target.signature,
            room_policy.read(world, target.room)[2],
            latest,
            revision,
            persona,
            cfg.get("context.recent_message_count"),
            cfg.get("router.guidance"),
            cfg.get("router.search_guidance"),
        ]
    )


def selection(cfg, account, room, *, profile=False, default_persona=""):
    """Only the explicitly chosen profile can be transmitted to the test model."""
    original = cfg.path("paths.world_db")
    index = cfg.path("paths.index_db")
    feed = cfg.path("v3.db_path")
    if (
        cfg.get("bot.shadow_mode") is not True
        or cfg.get("bot.send_enabled") is not False
        or not all(p and p.is_file() for p in (original, index, feed))
        or original.samefile(index)
        or original.samefile(feed)
        or index.samefile(feed)
        or any(
            "wechat-ai-bot-v3" in (s.casefold() for s in p.resolve().parts)
            for p in (original, index)
        )
    ):
        raise shadow.Refused("需要禁发模式、独立的 Studio 库、全文副本和只读消息源。")
    with closing(db.connect(original, readonly=True)) as world:
        world.execute("BEGIN")
        target = inbox.Binding.select(world, account, room)
        owner, audience = worklog.identity(world, account, room)
        scope = resolve_scopes(
            world, account_scope_id=account, group_scope_id=room
        ).scope_set
        source = V3Tail(feed, room, target.group_key)
        active = preferences.resolve(cfg, world, account, room) if profile else None
        value = active["value"] if active else {}
        revision = active["revision"] if active else 0
        persona = shadow.PERSONA
        if profile:
            persona = preferences.reply_instructions(
                value.get("persona") or default_persona, value
            )
            if not persona.strip():
                raise shadow.Refused("此账号没有可预演的人设，请先检查账号设置。")
        count = value.get("reply_recent") or cfg.get(
            "context.recent_message_count", 100
        )
        if type(count) is not int or not 1 <= count <= 200:
            count = 100
        # Never copy provider credentials, default tools, user-controlled URLs or live sender settings.
        safe = replace(
            cfg,
            raw=dict(
                app=dict(
                    timezone=cfg.get("app.timezone", "Asia/Shanghai"),
                    config_version=cfg.get("app.config_version", 1),
                ),
                bot=dict(
                    shadow_mode=True,
                    send_enabled=False,
                    reply_names=[target.name],
                    require_mention=True,
                ),
                llm=dict(
                    providers=[
                        dict(
                            provider="studio-rehearsal",
                            model_id=shadow.MODEL,
                            base_url=shadow.ENDPOINT,
                            context_window=1000000,
                            max_output_tokens=1800,
                            api_key_env="STUDIO_EVAL_KEY",
                            timeout_s=75,
                        )
                    ]
                ),
                router=dict(
                    recent_message_count=24,
                    max_output_tokens=1024,
                    guidance=(value.get("guidance") or cfg.get("router.guidance", ""))
                    if profile
                    else "",
                    search_guidance=(
                        value.get("search_guidance")
                        or cfg.get("router.search_guidance", "")
                    )
                    if profile
                    else "",
                ),
                context=dict(recent_message_count=count),
                media=dict(intake_roots=cfg.get("media.intake_roots", {})),
                reply=dict(temperature=0.5),
                web_search=dict(enabled=False),
            ),
        )
        stamp = _stamp(world, target, safe, revision, persona)
    return Selection(
        target, source, stamp, owner, audience, scope, revision, safe, persona
    )


def verify_origin(cfg, selected, *, profile):
    with closing(db.connect(cfg.path("paths.world_db"), readonly=True)) as original:
        original.execute("BEGIN")
        selected.check(original)
        if profile:
            active = preferences.resolve(
                cfg, original, selected.target.account, selected.target.room
            )
            if (active["revision"] if active else 0) != selected.revision:
                raise inbox.Stale("账号提示词已经修改，请重新确认预演。")


def sync_messages(world, index, syncer=None):
    """Consume only message events on a verified text replica. Never skip a failed event."""
    syncer = syncer or IndexSyncer(world, index, batch_size=1000)
    high = world.execute("SELECT coalesce(max(seq),0) FROM outbox_events").fetchone()[0]
    at = int(schema_index.meta(index)["synced_seq"])
    if (
        at > high
        or world.execute(
            "SELECT 1 FROM outbox_events WHERE seq>? AND aggregate_type<>'message' LIMIT 1",
            (at,),
        ).fetchone()
    ):
        raise shadow.Refused("知识或索引进度发生变化，已停止同步。")
    while at < high:
        result = syncer.run_once()
        if (
            result["dead_letters"]
            or result["skipped"]
            or result["synced_seq"] <= at
            or result["synced_seq"] > high
            or syncer.last_deferred
        ):
            raise shadow.Refused("新消息的索引同步未完成，请核对状态。")
        at = result["synced_seq"]


class Session:
    def __init__(self, selected, cfg, world, index):
        self.selected = selected
        self.target = selected.target
        self.scope = selected.scope
        self.owner_key = self.target.owner_key
        self.room_key = self.target.group_key
        self.cfg, self.world, self.index = cfg, world, index
        self.syncer = IndexSyncer(world, index, batch_size=1000)

    def synchronize(self):
        sync_messages(self.world, self.index, self.syncer)

    def fetch(
        self, *, guard=lambda: None, progress=lambda diff, done: None, clock=current_ms
    ):
        counts = Counter()
        while True:
            guard()
            diff, done = inbox.poll(
                self.world, self.target, self.selected.source, now=clock(), limit=1000
            )
            self.synchronize()
            try:
                media_intake.sync(self.cfg, self.world, self.target.account, self.target.room,
                                 now_ms=clock())
            except (ValueError, OSError, sqlite3.Error):
                events.emit("图片接入", "本次图片尚未取得，文字消息继续预演", level="WARNING")
            counts.update(diff)
            if diff:
                progress(diff, done)
            if done:
                return counts


@contextmanager
def prepare(cfg, selected, *, start=None, guard=lambda: None):
    """The intake boundary is taken before copying. Even a slow backup cannot lose new arrivals."""
    start = selected.source.head() if start is None else start
    root = cfg.path("paths.world_db")
    ix = cfg.path("paths.index_db")
    guard()
    with tempfile.TemporaryDirectory(prefix="studio-watch-") as tmp:
        folder = Path(tmp).resolve()
        if (
            shutil.disk_usage(folder).free
            < (root.stat().st_size + ix.stat().st_size) * 2 + 256 * 1024**2
        ):
            raise shadow.Refused("临时磁盘空间不足，已取消创建副本。")
        archive, index = folder / "world.db", folder / "index.db"
        copy_database(root, archive)
        guard()
        copy_database(ix, index)
        guard()
        try:
            verify_snapshot(archive, index)
        except ValueError as exc:
            raise shadow.Refused("全文副本与当前资料不一致，需先核对索引。") from exc
        guard()
        paths = dict(world_db=str(archive), index_db=str(index))
        private = replace(selected.config, raw={**selected.config.raw, "paths": paths})
        with closing(db.connect(archive)) as world, closing(db.connect(index)) as cache:
            with closing(db.connect(root, readonly=True)) as origin:
                game = _game_state(origin, selected.target)
                policy = _game_policy(origin, selected.target)
            if game:
                with worklog.open_work(archive, write=True) as log:
                    log.execute("INSERT INTO studio_games VALUES(?,?,?,?,?)", game)
            if policy:
                with worklog.open_work(archive, write=True) as log:
                    log.execute("INSERT INTO studio_games VALUES(?,?,?,?,?)", policy)
            selected.check(world)
            if (
                int(schema_index.meta(cache)["synced_seq"])
                != world.execute(
                    "SELECT coalesce(max(seq),0) FROM outbox_events"
                ).fetchone()[0]
            ):
                raise shadow.Refused("消息与全文副本的同步位置不一致。")
            schema_world.init(world)
            if world.execute("SELECT 1 FROM runtime_channels LIMIT 1").fetchone():
                raise shadow.Refused("不能把已有接收进度的库当作新预演起点。")
            inbox.begin(
                world, selected.target, selected.source, now=current_ms(), start=start
            )
            yield Session(selected, private, world, cache)
