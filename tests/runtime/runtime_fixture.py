"""Synthetic, non-network group source shared by runtime exercises."""

import sys
from pathlib import Path
from contextlib import closing
import sqlite3

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/pipeline")]
from test_turn import _fresh_world, TS_MS, _cfg, FakeCall
from wxbot_studio.access.tail import V3Tail
from wxbot_studio.runtime import inbox
from wxbot_studio.storage import db
from wxbot_studio.core.config import Config

NOW = TS_MS + 86400000
ASK = "@示例助手 周末谁负责签到？"


class Fixture:
    def __init__(self, case):
        self.world, self.scope = _fresh_world()
        case.addCleanup(self.world.close)
        self.path = Path(self.world.execute("PRAGMA database_list").fetchone()[2])
        self.source_path = self.path.with_name("测试 messages.db")
        self.target = inbox.Binding.select(
            self.world, self.scope["account"], self.scope["group"]
        )
        with closing(sqlite3.connect(self.source_path)) as source:
            source.execute("""CREATE TABLE messages(
            group_id TEXT NOT NULL, uid TEXT NOT NULL, ts INTEGER, sender TEXT, speaker TEXT,
            content TEXT, is_own INTEGER, created_at INTEGER, request_id TEXT, UNIQUE(group_id,uid))""")
        self.source = V3Tail(self.source_path, self.target.room, self.target.group_key)
        self.clock = NOW
        self.cfg = Config(
            raw=_cfg(paths=dict(world_db=str(self.path))), base_dir=self.path.parent
        )
        self.fake = FakeCall(reply_text="小禾负责签到。")

    def sql(self, sql, *args):
        with closing(sqlite3.connect(self.source_path, isolation_level=None)) as source:
            source.execute(sql, args)

    def add(
        self, uid, content=ASK, *, own=0, sender="wxid_alice", when=None, group=None
    ):
        self.sql(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
            group or self.target.group_key,
            uid,
            (when if when is not None else self.clock) // 1000,
            sender,
            "小禾",
            content,
            own,
            self.clock // 1000,
            "",
        )

    def begin(self):
        return inbox.begin(self.world, self.target, self.source, now=self.clock)

    def poll(self, **kw):
        return inbox.poll(self.world, self.target, self.source, now=self.clock, **kw)

    def rows(self, table="runtime_turns"):
        return [
            dict(r)
            for r in self.world.execute("SELECT * FROM " + table + " ORDER BY rowid")
        ]

    def open(self):
        return closing(db.connect(self.path))

    def ready(self, *keys):
        self.begin()
        for key in keys or ("first",):
            self.add(key)
        self.poll()
