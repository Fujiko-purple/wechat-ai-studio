"""One authorized room, two distinct read-only sources. Nicknames cannot establish identity."""

from __future__ import annotations

from contextlib import contextmanager, closing
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import re

from ..access.wechat_io import V3MessageSource, map_v3_row
from ..core import events
from ..core.logging import credentials, redact_contacts
from ..core.message_text import visible
from ..curator.manifest import authorize, member_actors
from ..ontology.members import nickname_key
from ..ontology import room_policy
from ..runtime.inbox import Binding, Stale
from ..runtime import archive, room_controls
from ..storage import worklog, db
from ..storage.jobs import current_ms
from . import data_discussions as discussions
from . import sticker_previews
from .data import db_path, open_readonly
from .data_studio import StudioError, groups
from .data_assistant import _ticket, _confirm


PAGE = 36
CHARS = 6000
_MAX_TS = 253402214399000
_REF = re.compile(r"r([1-9]\d{0,18})-([a-f0-9]{64})", re.ASCII)
_COMMON = {"account", "room", "source"}
_FIELDS = dict(
    open=set(),
    policy=_COMMON,
    save_policy=_COMMON | {"value", "basis", "confirm"},
    compare=_COMMON,
    append=_COMMON | {"limit", "ticket", "confirm"},
    messages=_COMMON | {"day", "query", "actor", "anchor", "direction"},
    detail=_COMMON | {"ref", "offset"},
    members=_COMMON,
    member=_COMMON | {"actor"},
)


def _clean(text, keys):
    return redact_contacts(discussions.public(text, keys))


def _span(day, zone):
    if not day:
        return 1, _MAX_TS
    try:
        d = date.fromisoformat(day)
        if d.isoformat() != day or not 1970 <= d.year <= 9998:
            raise ValueError()
        return tuple(
            int(
                datetime.combine(
                    d + timedelta(days=k), time.min, tzinfo=zone
                ).timestamp()
                * 1000
            )
            for k in (0, 1)
        )
    except (TypeError, ValueError, OverflowError, OSError):
        raise StudioError("请选择有效的日期。") from None


@contextmanager
def _source(cfg, world, target, kind):
    if kind == "archive":
        yield world
    elif kind == "recent":
        p = cfg.path("v3.db_path")
        if not p or not p.is_file() or p.samefile(cfg.path("paths.world_db")):
            raise StudioError("本次没有可用的只读消息源。", 409)
        with V3MessageSource(p) as source:
            if source.readonly_report.get("query_only") != 1:
                raise StudioError("消息源未处于只读状态。", 409)
            source.conn.execute("BEGIN")
            yield source.conn
    else:
        raise StudioError("请指定 Studio 存档或只读来源。")


class Reader:
    def __init__(self, world, source, scope, target, keys, zone):
        self.world, self.source = world, source
        self.scope, self.target, self.keys, self.zone = scope, target, keys, zone
        self.archived = source is world
        if self.archived:
            self.group, self.at, self.sender, self.name = (
                "group_scope_id",
                "ts_ms",
                "sender_wxid",
                "sender_name",
            )
            self.value, self.unit = target.room, 1
            self.columns = discussions.COLUMNS
        else:
            self.group, self.at, self.sender, self.name = (
                "group_id",
                "ts",
                "sender",
                "speaker",
            )
            self.value, self.unit = target.group_key, 1000
            self.columns = (
                "group_id,uid,ts,sender,speaker,content,is_own,created_at,request_id"
            )
        self.base = (
            f"SELECT rowid AS pos,{self.columns} FROM messages WHERE {self.group}=?"
        )
        self.has_images = self.archived and worklog.exists(world, "media_message_refs")
        self.stickers = {}
        self.verified = {v["wxid"]: v for v in member_actors(world, scope).values()}

    def clean(self, text):
        return _clean(text, self.keys)

    def actor(self, sender):
        return (
            worklog.digest(["room-speaker", self.target.signature, sender])
            if sender
            else ""
        )

    def resolve(self, key):
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
            raise StudioError("请选择一位本群发言者。")
        rows = self.source.execute(
            f"SELECT DISTINCT {self.sender} FROM messages WHERE {self.group}=? AND {self.sender}<>''",
            (self.value,),
        )
        for row in rows:
            if self.actor(row[0]) == key:
                return row[0]
        for actor in self.verified:
            if self.actor(actor) == key:
                return actor
        raise StudioError("这位发言者不在当前群和数据来源中。", 404)

    def _row(self, r):
        if self.archived:
            return dict(r)
        item = map_v3_row(r, group_scope_id=self.target.room)
        if any(n.startswith("uid_group_mismatch:") for n in item["identity_notes"]):
            raise StudioError("消息与原始群标识不一致，已停止展示。", 409)
        return dict(item, pos=r["pos"], own=r["is_own"], sender_name=r["speaker"] or "")

    def _ref(self, r):
        stamp = worklog.digest(
            [
                self.target.signature,
                self.archived,
                r["pos"],
                r["msg_uid"],
                r["sender_wxid"],
                r["sender_name"],
                r["ts_ms"],
                r["content"],
            ]
        )
        return f"r{r['pos']}-{stamp}"

    def _locate(self, ref):
        match = _REF.fullmatch(ref) if isinstance(ref, str) else None
        if not match or int(match[1]) >= 2**63:
            raise StudioError("请从本群重新选择消息。")
        raw = self.source.execute(
            self.base + " AND rowid=?", (self.value, int(match[1]))
        ).fetchone()
        if raw:
            result = self._row(raw)
            if self._ref(result) == ref:
                return result
        raise StudioError("该消息或群范围发生变化，请重新定位。", 409)

    def _tag(self, sender, name, own=False):
        if sender == self.target.owner_key or own:
            return "self"
        if not sender:
            return "unknown"
        if nickname_key(sender, name):
            return "nickname"
        return "verified" if sender in self.verified else "unlinked"

    def _image_url(self, message):
        # Never interpret user text, sticker names or file paths as a media link.
        if not self.has_images:
            return ""
        # A disabled explicit binding still supersedes any historic filename.
        row = self.world.execute(
            """SELECT CASE WHEN a.enabled=1 THEN a.id ELSE '' END
               FROM media_message_refs r LEFT JOIN media_assets a
               ON a.account_scope_id=r.account_scope_id AND a.id=r.asset_id
               WHERE r.account_scope_id=? AND r.group_scope_id=? AND r.msg_uid=?
               ORDER BY a.enabled DESC,r.created_at,a.id LIMIT 1""",
            (self.target.account, self.target.room, message["msg_uid"]),
        ).fetchone()
        if row is None:
            row = sticker_previews.resolve(self.world, self.target, message, self.stickers)
        if row and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", row[0]):
            return f"/api/media/{self.target.account}/{row[0]}/image"
        return ""

    def _card(self, r, *, query="", offset=None):
        view = visible(r["content"])
        body = self.clean(view.text) or "〔非文字消息〕"
        sender = r["sender_wxid"]
        name = r["sender_name"]
        label = self._tag(sender, name, r.get("own"))
        start = (
            offset
            if offset is not None
            else max(0, body.lower().find(query.lower()) - 60)
            if query
            else 0
        )
        if start >= len(body) and start:
            raise StudioError("正文长度发生变化，请重新打开。", 409)
        end = min(len(body), start + (CHARS if offset is not None else 360))
        details = (
            discussions.reference(self.scope, r)
            if (
                self.archived
                and view.spoken
                and label != "self"
                and r["msg_type"] == "text"
            )
            else ""
        )
        return dict(
            ref=self._ref(r),
            at=r["ts_ms"],
            sender=self.clean(name)[:96] or "未记录昵称",
            actor=self.actor(sender),
            tag=label,
            kind=r["msg_type"],
            image_url=self._image_url(r),
            text=body[start:end],
            start=start,
            end=end,
            size=len(body),
            discussion=details,
        )

    def _select(
        self, day="", query="", actor="", point=None, *, newer=False, limit=PAGE
    ):
        left, right = _span(day, self.zone)
        sql = self.base + f" AND {self.at}>=? AND {self.at}<?"
        args = [self.value, max(1, left // self.unit), right // self.unit]
        if actor:
            sql += f" AND {self.sender}=?"
            args.append(self.resolve(actor))
        if query:
            sql += (
                " AND (instr(lower(content),lower(?))>0 OR instr(content,'<appmsg')>0)"
            )
            args.append(query)
        if point:
            op = ">" if newer else "<"
            sql += f" AND ({self.at},rowid) {op} (?,?)"
            args.extend((point["ts_ms"] // self.unit, point["pos"]))
        order = "ASC" if newer else "DESC"
        sql += f" ORDER BY {self.at} {order},rowid {order}"
        if not query:
            sql += " LIMIT ?"
            args.append(limit + 1)
        rows = []
        for item in self.source.execute(sql, args):
            row = self._row(item)
            if (
                query
                and query.casefold()
                not in self.clean(visible(row["content"]).text).casefold()
            ):
                continue
            rows.append(self._card(row, query=query))
            if len(rows) > limit:
                break
        return rows[:limit], len(rows) > limit

    def messages(self, body):
        query = discussions._phrase(body, "query", 100)
        day = discussions._phrase(body, "day", 10)
        actor = discussions._phrase(body, "actor", 64)
        anchor = discussions._phrase(body, "anchor", 90)
        direction = body.get("direction", "older")
        point = self._locate(anchor) if anchor else None
        if direction == "around":
            if not point or actor or query or day:
                raise StudioError("还原上下文时请清空筛选。")
            before, older = self._select(point=point, limit=18)
            after, newer = self._select(point=point, newer=True, limit=18)
            rows = [*after[::-1], self._card(point), *before]
        else:
            if (
                direction not in ("older", "newer")
                or direction == "newer"
                and not point
            ):
                raise StudioError("翻页位置无效。")
            forward = direction == "newer"
            rows, more = self._select(day, query, actor, point, newer=forward)
            if forward:
                rows.reverse()
            older, newer = (bool(point), more) if forward else (more, bool(point))
        # Within each page, earlier speakers always appear before later speakers.
        rows.reverse()
        return dict(
            rows=rows,
            older=older,
            newer=newer,
            zone=str(self.zone),
            # The message list need not wait for an all-speaker aggregation.
            total=(self.world.execute(
                "SELECT count(*) FROM messages WHERE group_scope_id=?", (self.target.room,)
            ).fetchone()[0] if self.archived else None),
            latest=(
                self.source.execute(
                    f"SELECT max({self.at}) FROM messages WHERE {self.group}=?",
                    (self.value,),
                ).fetchone()[0]
                or 0
            )
            * self.unit,
        )

    def roster(self):
        # Preserve distinct speaker keys even when names collide or have changed.
        people = {}
        names = defaultdict(set)
        rows = self.source.execute(
            f"""SELECT {self.sender} AS speaker_key,{self.name} AS alias,count(*) AS hits,
                       max({self.at}) AS latest
                FROM messages WHERE {self.group}=? GROUP BY {self.sender},{self.name}
                ORDER BY latest DESC,max(rowid) DESC""",
            (self.value,),
        )
        for key, alias, hits, last in rows:
            rec = people.setdefault(
                key, dict(count=0, last=(last or 0) * self.unit, names=[])
            )
            rec["count"] += hits
            if alias and alias.strip():
                rec["names"].append(alias)
                names[alias].add(key)
        for key, member in self.verified.items():
            people.setdefault(key, dict(count=0, last=0, names=[]))
            names[member["name"]].add(key)
        for sender, rec in people.items():
            verified = self.verified.get(sender)
            alias = verified["name"] if verified else next(iter(rec["names"]), "")
            others = list(
                dict.fromkeys(self.clean(v)[:96] for v in rec["names"] if v != alias)
            )
            yield dict(
                actor=self.actor(sender),
                name=self.clean(alias)[:96] or "未记录昵称",
                tag=self._tag(sender, alias),
                count=rec["count"],
                last=rec["last"],
                aliases=others,
                shared=any(len(names[n]) > 1 for n in [alias, *rec["names"]] if n),
                member=verified["member"] if verified else None,
            )

    def member(self, key):
        sender = self.resolve(key)
        info = next((p for p in self.roster() if p["actor"] == key), None)
        if not info:
            raise StudioError("当前名单已变化。", 409)
        if info["member"]:
            r = self.world.execute(
                """SELECT o.profile_summary,g.group_profile_summary,g.recent_status
                   FROM group_members g JOIN members o ON g.member_object_id=o.object_id
                   WHERE g.group_scope_id=? AND g.active=1 AND g.member_object_id=? AND o.wxid=?""",
                (self.target.room, info["member"], sender),
            ).fetchone()
            if r:
                info.update(
                    profile=self.clean(r[0])[:3000],
                    local=self.clean(r[1])[:3000],
                    recent=self.clean(r[2])[:3000],
                )
        rows, _ = self._select(actor=key, limit=5)
        return dict(info=info, messages=rows[::-1])


def _transfer(cfg, action, body):
    if (
        set(body) != _FIELDS[action]
        or body.get("source") != "recent"
        or action == "append"
        and (body.get("confirm") is not True or type(body.get("limit")) is not int)
    ):
        raise StudioError("请在只读来源中核对范围，并确认补入。")
    with events.bind(account=body["account"], room=body["room"]):
        batch = archive.check(
            cfg, body["account"], body["room"], limit=body.get("limit")
        )
        bound = ["room-append-1", batch.signature]
        if action == "compare":
            events.emit(
                "群消息", "已核对当前来源与存档", metrics={"待补入": len(batch.changes)}
            )
            return {
                **batch.summary(),
                "ticket": _ticket(bound) if batch.changes else "",
            }
        _confirm(body, bound)
        return archive.apply(cfg, batch)


def dispatch(cfg, action, body):
    if action not in _FIELDS or set(body) - _FIELDS[action]:
        raise StudioError("不支持的群聊操作或参数。")
    if action in ("compare", "append"):
        return _transfer(cfg, action, body)
    if action in ("policy", "save_policy"):
        path = db_path(cfg, "paths.world_db")
        if not path.is_file() or "wechat-ai-bot-v3" in (p.casefold() for p in path.resolve().parts):
            raise StudioError("请选择独立的 Studio 存档。", 409)
        with closing(db.connect(path, readonly=action == "policy")) as world:
            target = Binding.select(world, body.get("account"), body.get("room"))
            if action == "policy":
                value, _, basis = room_policy.read(world, target.room)
                return dict(value=value, basis=basis, name=target.name,
                            shadow=cfg.get("bot.shadow_mode") is True)
            if body.get("confirm") is not True:
                raise StudioError("请确认应用本群回复规则。")
            try:
                result = room_controls.save(world, target.account, target.room,
                    body.get("value"), body.get("basis"), now=current_ms())
            except Stale:
                raise
            except ValueError as exc:
                raise StudioError(str(exc)) from None
            events.emit("群设置", "本群回复规则已更新", account=target.account,
                        room=target.room, metrics={"结束旧任务":result["retired"]})
            return result
    keys = credentials(cfg)
    with open_readonly(db_path(cfg, "paths.world_db")) as world:
        world.execute("BEGIN")
        if action == "open":
            feed = cfg.path("v3.db_path")
            return dict(
                groups=[
                    dict(
                        g, name=_clean(g["name"], keys), owner=_clean(g["owner"], keys)
                    )
                    for g in groups(world)
                ],
                recent=bool(
                    feed
                    and feed.is_file()
                    and not feed.samefile(cfg.path("paths.world_db"))
                ),
            )
        account, room = body.get("account"), body.get("room")
        scope = authorize(world, account, room)
        target = Binding.select(world, account, room)
        with _source(cfg, world, target, body.get("source")) as feed:
            reader = Reader(
                world,
                feed,
                scope,
                target,
                keys,
                ZoneInfo(cfg.get("app.timezone", "Asia/Shanghai")),
            )
            if reader.has_images and action != "members":
                reader.stickers = sticker_previews.read(cfg)
            if action == "messages":
                return reader.messages(body)
            if action == "detail":
                offset = body.get("offset", 0)
                if type(offset) is not int or offset < 0:
                    raise StudioError("正文位置无效。")
                return reader._card(reader._locate(body.get("ref")), offset=offset)
            if action == "member":
                return reader.member(body.get("actor"))
            rows = sorted(reader.roster(), key=lambda r: (-r["last"], r["name"]))
            return dict(rows=rows, verified=sum(r["tag"] == "verified" for r in rows))
