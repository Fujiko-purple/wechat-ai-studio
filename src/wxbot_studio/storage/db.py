"""storage.db · SQLite 连接工厂。

状态：M0 实现（连接 + PRAGMA）。

职责：
- 每个新连接设置 foreign_keys=ON 与 busy_timeout
- 集中管理 WAL / synchronous 策略

不做：
- 不允许任何模块绕过本模块直接 sqlite3.connect（§4.2）
- 不在建库时执行一次 PRAGMA 就认为永久生效

契约：母文档 §4.2；docs/contracts/database-schema.md §1
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

DEFAULT_BUSY_TIMEOUT_MS = 5000


def connect(path, *, readonly=False, busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS, synchronous=None):
    """打开连接并按 §4.2 设置连接级 PRAGMA。

    synchronous: None 保持库默认；"FULL" / "NORMAL" 按 §4.2 建议分别用于权威库与派生库。
    """
    p = Path(path)
    if not readonly:
        p.parent.mkdir(parents=True, exist_ok=True)
    mode = "ro" if readonly else "rwc"
    uri = "file:" + p.resolve().as_posix() + "?mode=" + mode
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = " + str(int(busy_timeout_ms)))
        if not readonly:
            # Two first-time openers can race while switching the journal format.
            # SQLite can return BUSY here without invoking its busy handler.
            # Retry only connection setup, before any business transaction starts.
            deadline = time.monotonic() + max(0, busy_timeout_ms) / 1000
            while True:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                    remaining = deadline - time.monotonic()
                    if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or remaining <= 0:
                        raise
                    time.sleep(min(0.01, remaining))
        if synchronous is not None:
            if synchronous not in ("OFF", "NORMAL", "FULL", "EXTRA"):
                raise ValueError("不支持的 synchronous 取值: " + str(synchronous))
            conn.execute("PRAGMA synchronous = " + synchronous)
    except BaseException:
        conn.close()
        raise
    return conn


def connect_memory():
    """隔离试验专用，关闭连接即丢弃。禁止把 :memory: 当作磁盘文件名。"""
    conn = sqlite3.connect(":memory:", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = " + str(DEFAULT_BUSY_TIMEOUT_MS))
    return conn


def pragmas(conn):
    """读取当前连接的关键 PRAGMA，用于自检与运维展示。"""
    return {
        "foreign_keys": conn.execute("PRAGMA foreign_keys").fetchone()[0],
        "busy_timeout": conn.execute("PRAGMA busy_timeout").fetchone()[0],
        "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
        "synchronous": conn.execute("PRAGMA synchronous").fetchone()[0],
    }


def assert_connection_pragmas(conn):
    """启动自检：foreign_keys 必须为 1，否则拒绝服务。"""
    p = pragmas(conn)
    if p["foreign_keys"] != 1:
        raise RuntimeError("foreign_keys 未启用：违反 docs/contracts/database-schema.md §1.2")
    return p


def objects_of_type(conn, kind):
    """按 sqlite_master.type 取对象名（table / index / view / trigger）。"""
    rows = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
    return {r[1] for r in rows if r[0] == kind and not str(r[1]).startswith("sqlite_")}


def table_names(conn):
    """普通表名集合（含 FTS5 虚表；不含 sqlite_* 与索引）。"""
    return objects_of_type(conn, "table")


def index_names(conn):
    """索引名集合（不含 sqlite_autoindex_*）。"""
    return objects_of_type(conn, "index")


def foreign_key_violations(conn):
    """PRAGMA foreign_key_check 的行列表；空列表 = 干净。"""
    return [tuple(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]


def integrity_check(conn):
    """PRAGMA integrity_check 的结论字符串（正常为 ok）。"""
    return conn.execute("PRAGMA integrity_check").fetchone()[0]

