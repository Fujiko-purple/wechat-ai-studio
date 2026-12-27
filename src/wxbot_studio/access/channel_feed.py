"""Studio-owned input feed. No WeChat login, callbacks or outgoing connections."""

from contextlib import closing, contextmanager
from pathlib import Path
import json
import uuid

from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso
from . import media
from .normalize import make_msg_uid, normalize_content
from .tail import Mark, Frame, Page, Discontinuity

DDL = """
CREATE TABLE IF NOT EXISTS feed_identity(id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS streams(id TEXT PRIMARY KEY,owner TEXT NOT NULL,room TEXT NOT NULL,UNIQUE(owner,room));
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,stream TEXT NOT NULL REFERENCES streams(id),
 event_id TEXT NOT NULL,payload TEXT NOT NULL,digest TEXT NOT NULL,UNIQUE(stream,event_id));
"""


def location(cfg):
    expected = cfg.path("paths.world_db").with_name("incoming.db").absolute()
    path = cfg.path("paths.incoming_db") or expected
    path = Path(path).absolute()
    if path != expected:
        raise ValueError("当前独立收件箱须位于世界库同目录，文件名 incoming.db，以便成套备份恢复。")
    if path.is_symlink() or path.resolve() != path or "wechat-ai-bot-v3" in [p.casefold() for p in path.parts]:
        raise ValueError("独立接入需要 Studio 自有文件。")
    if path in (cfg.path("paths.world_db"), cfg.path("paths.index_db")):
        raise ValueError("收件箱不能覆盖世界库或索引。")
    if path.exists() and path.stat().st_nlink != 1:
        raise ValueError("收件箱不能使用文件链接。")
    return path


def initialize(path, owner, room):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(db.connect(path)) as conn:
        conn.executescript(DDL)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not conn.execute("SELECT 1 FROM feed_identity").fetchone():
                conn.execute("INSERT INTO feed_identity VALUES(?)", (uuid.uuid4().hex,))
            conn.execute("INSERT OR IGNORE INTO streams VALUES(?,?,?)", (uuid.uuid4().hex, owner, room))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def normalized(value, *, owner, group_key, room, stream):
    fields = {"id", "sender", "name", "timestamp_ms", "content", "own", "kind", "quote_uid", "server_id"}
    if (not isinstance(value, dict) or set(value) - fields
            or not {"id", "sender", "timestamp_ms", "content", "own"} <= set(value)):
        raise ValueError("消息需要稳定编号、原发言人、时刻、正文与方向。")
    if any(not isinstance(value.get(k), str) or not 1 <= len(value[k]) <= 256 for k in ("id", "sender")):
        raise ValueError("消息身份无效。")
    at = value["timestamp_ms"]
    if (type(at) is not int or not 0 < at < 253402214400000
            or not isinstance(value["content"], str) or len(value["content"]) > 500000
            or type(value["own"]) is not bool or value["own"] != (value["sender"] == owner)):
        raise ValueError("消息正文、时间或发言方向不一致。")
    name, quote, server = value.get("name", ""), value.get("quote_uid", ""), value.get("server_id")
    if (not isinstance(name, str) or len(name) > 256 or not isinstance(quote, str) or len(quote) > 256
            or server is not None and (type(server) is not int or not 0 < server < 2**63)):
        raise ValueError("消息补充字段无效。")
    content = normalize_content(value["content"])
    kind = value.get("kind") or media.build_media_meta(content, msg_type="")["kind"] or "text"
    if kind not in ("text", "image", "sticker", "voice", "video", "file", "system", "unknown"):
        raise ValueError("消息类型不可识别。")
    identity = make_msg_uid(group_wx_id=group_key,sender_wxid=value["sender"],ts_ms=at,
        msg_type=kind,content=content,quote_uid=quote,media_content_hash="",source_local_id=value["id"],server_id=server)
    return dict(msg_uid=identity.msg_uid,server_id=server,group_scope_id=room,sender_wxid=value["sender"],
        sender_name=name or value["sender"],content=content,ts_ms=at,msg_type=kind,quote_uid=quote,
        media_meta_json=worklog.encode(media.build_media_meta(content,msg_type=kind)),media_content_hash="",
        source_local_id=value["id"],parse_version=1,identity_version=1,created_at=utc_now_iso(),
        raw_payload=worklog.encode(dict(source="studio-feed-v1",stream=stream,event_id=value["id"],is_own=value["own"])),
        is_own=int(value["own"]))


def append(path, owner, group_key, room, items):
    if not isinstance(items,list) or not 1 <= len(items) <= 100:
        raise ValueError("每次接收1至100条事件。")
    with closing(db.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            found = conn.execute("SELECT id FROM streams WHERE owner=? AND room=?", (owner,group_key)).fetchone()
            if not found:
                raise ValueError("请先启用本群独立接入。")
            inserted = duplicates = 0
            for value in items:
                message = normalized(value,owner=owner,group_key=group_key,room=room,stream=found[0])
                raw, stamp = worklog.encode(value), worklog.digest(value)
                old = conn.execute("SELECT digest FROM events WHERE stream=? AND event_id=?", (found[0],value["id"])).fetchone()
                if old:
                    if old[0] != stamp:
                        raise Discontinuity("同一来源编号对应不同内容，整批未写入。")
                    duplicates += 1
                    continue
                conn.execute("INSERT INTO events(stream,event_id,payload,digest) VALUES(?,?,?,?)",(found[0],value["id"],raw,stamp))
                inserted += 1
            conn.commit()
            return dict(inserted=inserted,duplicate=duplicates)
        except BaseException:
            conn.rollback()
            raise


def _identity(conn):
    rows=conn.execute("SELECT id FROM feed_identity LIMIT 2").fetchall()
    if len(rows)!=1 or not isinstance(rows[0][0],str) or not rows[0][0].strip():
        raise Discontinuity("独立来源身份缺失或不唯一。")
    return rows[0][0]


class LocalFeed:
    def __init__(self, path, room, group_key, owner):
        self.path, self.room, self.group_key, self.owner = Path(path).resolve(strict=True),room,group_key,owner
        with closing(db.connect(self.path,readonly=True)) as conn:
            row = conn.execute("SELECT id FROM streams WHERE owner=? AND room=?",(owner,group_key)).fetchone()
            if not row:
                raise Discontinuity("本群独立接入尚未登记。")
            self.stream = row[0]
            self.identity = _identity(conn)
        stat = self.path.stat()
        self.file_identity = stat.st_dev, stat.st_ino
        self.stream_id = worklog.digest(["studio-feed-v1",self.identity,self.stream,room,owner,group_key])

    @contextmanager
    def snapshot(self):
        if (self.path.stat().st_dev,self.path.stat().st_ino) != self.file_identity:
            raise Discontinuity("独立来源文件已被替换。")
        with closing(db.connect(self.path,readonly=True)) as conn:
            conn.execute("BEGIN")
            if (_identity(conn) != self.identity
                    or not conn.execute("SELECT 1 FROM streams WHERE id=? AND owner=? AND room=?",(self.stream,self.owner,self.group_key)).fetchone()):
                raise Discontinuity("独立来源身份已改变。")
            yield conn
            if (self.path.stat().st_dev,self.path.stat().st_ino) != self.file_identity:
                raise Discontinuity("读取过程中来源文件被替换。")

    def _mark(self, row):
        if row is None:
            return Mark()
        value = json.loads(row["payload"])
        if worklog.digest(value) != row["digest"]:
            raise Discontinuity("来源事件内容与登记摘要不符。")
        return Mark(row["seq"],row["digest"])

    def _last(self, conn):
        return self._mark(conn.execute("SELECT * FROM events WHERE stream=? ORDER BY seq DESC LIMIT 1",(self.stream,)).fetchone())

    def head(self):
        with self.snapshot() as conn:
            return self._last(conn)

    def page(self, after, baseline, *, limit=500):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("读取批量无效。")
        with self.snapshot() as conn:
            for mark in (after,baseline):
                if mark.seq and self._mark(conn.execute("SELECT * FROM events WHERE stream=? AND seq=?",(self.stream,mark.seq)).fetchone()) != mark:
                    raise Discontinuity("已消费进度发生变化，不能跳过。")
            head = self._last(conn)
            if after.seq > head.seq:
                raise Discontinuity("来源事件发生回退。")
            rows = tuple(Frame(self._mark(row),normalized(json.loads(row["payload"]),owner=self.owner,
                group_key=self.group_key,room=self.room,stream=self.stream)) for row in conn.execute(
                    "SELECT * FROM events WHERE stream=? AND seq>? ORDER BY seq LIMIT ?",(self.stream,after.seq,limit)))
            return Page(self.stream_id,after,head,rows)
