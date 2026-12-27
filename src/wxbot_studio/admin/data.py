"""admin.data · 管理台只读查询层（world 真源 + index 派生）。

状态：W6 实现（首页概览所需的查询；各页自己的查询随各页任务追加到本模块或 `data_<页>.py`）。

职责：
- 用 storage.db 打开**只读**连接，给路由提供参数化查询函数
- 查询失败或库缺失时返回可展示的 error 片段，而不是把异常抛到页面上

不做：
- 不写任何库（管理台的写一律走 proposals/audit 链路，见 W7）
- 不让模板里出现 SQL（路由与模板只消费本模块返回的 dict）
- 不读 v3 库（跨库只读由 tools/migrate_from_v3.py 负责）

契约：母文档 §14.1；docs/contracts/database-schema.md
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..storage import db


class AdminDataError(RuntimeError):
    """管理台要读的库不存在或不可读。"""


def db_path(cfg: Any, dotted: str) -> Path:
    """取配置里的库路径（绝对化）。"""
    path = cfg.path(dotted)
    if path is None:
        raise AdminDataError("缺少配置项 " + dotted)
    return Path(path)


@contextmanager
def open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """打开只读连接；文件缺失或不可读一律转成 AdminDataError。"""
    if not Path(path).is_file():
        raise AdminDataError("库文件不存在：" + str(path))
    try:
        conn = db.connect(path, readonly=True)
    except sqlite3.Error as exc:
        raise AdminDataError("打不开库：" + str(path) + "：" + str(exc)) from exc
    try:
        yield conn
    finally:
        conn.close()


def _count(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> int | None:
    """取一个标量计数；表不存在等错误返回 None（页面上显示为「—」）。"""
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None
    return int(row[0]) if row and row[0] is not None else 0


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """取多行并转成普通 dict；出错返回空列表。"""
    try:
        cursor = conn.execute(sql, params)
    except sqlite3.Error:
        return []
    return [dict(row) for row in cursor.fetchall()]


# ── 世界库 ────────────────────────────────────────────────────────────────
def object_counts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """按 object_type × status 统计对象数（含 archived，治理要看得到下架的东西）。"""
    return _rows(
        conn,
        "SELECT object_type, status, COUNT(*) AS n FROM objects"
        " GROUP BY object_type, status ORDER BY object_type, status",
    )


def group_summary(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """各群的事实量：群名、scope_id、消息数、时间范围。"""
    return _rows(
        conn,
        "SELECT g.scope_id AS scope_id, g.name AS name,"
        " (SELECT COUNT(*) FROM messages m WHERE m.group_scope_id = g.scope_id) AS messages,"
        " (SELECT datetime(MIN(m.ts_ms)/1000, 'unixepoch') FROM messages m"
        " WHERE m.group_scope_id = g.scope_id) AS first_at,"
        " (SELECT datetime(MAX(m.ts_ms)/1000, 'unixepoch') FROM messages m"
        " WHERE m.group_scope_id = g.scope_id) AS last_at"
        " FROM groups g ORDER BY messages DESC",
    )


def messages_total(conn: sqlite3.Connection) -> int | None:
    return _count(conn, "SELECT COUNT(*) FROM messages")


def trace_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """TurnTrace 概况：总数、状态分布、最近一条。"""
    rows = _rows(
        conn,
        "SELECT status, COUNT(*) AS n FROM turn_traces GROUP BY status ORDER BY status",
    )
    latest = _rows(
        conn,
        "SELECT t.trace_id, t.status, t.started_at, t.finished_at, g.name AS group_name FROM turn_traces t"
        " LEFT JOIN groups g ON g.scope_id=t.group_scope_id ORDER BY t.started_at DESC LIMIT 5",
    )
    return {
        "by_status": rows,
        "total": sum(int(r["n"]) for r in rows),
        "latest": latest,
    }


def proposal_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT review_status AS status, COUNT(*) AS n FROM proposals"
        " GROUP BY review_status ORDER BY review_status",
    )


def pending_work(conn: sqlite3.Connection) -> dict[str, Any]:
    """积压面：待办提案、待跑任务、未解决死信、未审审计。"""
    return {
        "proposals_pending": _count(
            conn, "SELECT COUNT(*) FROM proposals WHERE review_status = 'pending'"
        ),
        "proposals_conflict": _count(
            conn, "SELECT COUNT(*) FROM proposals WHERE review_status = 'conflict'"
        ),
        "jobs_pending": _count(
            conn, "SELECT COUNT(*) FROM background_jobs WHERE status IN ('pending', 'running')"
        ),
        "jobs_failed": _count(
            conn, "SELECT COUNT(*) FROM background_jobs WHERE status = 'failed'"
        ),
        "dead_letters": _count(
            conn, "SELECT COUNT(*) FROM sync_dead_letters WHERE resolved_at IS NULL"
        ),
        "audit_logs": _count(conn, "SELECT COUNT(*) FROM audit_logs"),
        "outbox_events": _count(conn, "SELECT COUNT(*) FROM outbox_events"),
        "evidence_links": _count(conn, "SELECT COUNT(*) FROM object_sources"),
        "evidence_objects": _count(conn, "SELECT COUNT(DISTINCT object_id) FROM object_sources"),
        "aliases": _count(conn, "SELECT COUNT(*) FROM aliases"),
        "links": _count(conn, "SELECT COUNT(*) FROM links"),
    }


# ── 索引库 ────────────────────────────────────────────────────────────────
def index_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """派生索引概况：切片/向量/消息文档数量与身份键。"""
    meta = {
        row["key"]: row["value"]
        for row in _rows(conn, "SELECT key, value FROM index_meta ORDER BY key")
    }
    return {
        "chunks": _count(conn, "SELECT COUNT(*) FROM chunks"),
        "embeddings": _count(conn, "SELECT COUNT(*) FROM embeddings"),
        "message_docs": _count(conn, "SELECT COUNT(*) FROM message_docs"),
        "episode_docs": _count(conn, "SELECT COUNT(*) FROM episode_docs"),
        "meta": meta,
    }


def sync_lag(world: sqlite3.Connection, index: sqlite3.Connection) -> dict[str, Any]:
    """Outbox 游标差：world 的 outbox 最大 seq 减去 index 已消费到的 seq。"""
    world_seq = _count(world, "SELECT COALESCE(MAX(seq), 0) FROM outbox_events")
    synced = None
    for row in _rows(index, "SELECT value FROM index_meta WHERE key = 'synced_seq'"):
        try:
            synced = int(str(row["value"]).strip())
        except (TypeError, ValueError):
            synced = None
    lag = None if (world_seq is None or synced is None) else max(0, int(world_seq) - int(synced))
    return {"world_seq": world_seq, "synced_seq": synced, "lag": lag}


# ── 首页聚合 ──────────────────────────────────────────────────────────────
def dashboard(cfg: Any) -> dict[str, Any]:
    """首页要的全部数字。任一库出问题只影响它自己那一块，页面仍然能打开。"""
    out: dict[str, Any] = {
        "world_path": "",
        "index_path": "",
        "world": {"ok": False, "error": "未读取"},
        "index": {"ok": False, "error": "未读取"},
        "lag": {"world_seq": None, "synced_seq": None, "lag": None},
    }
    try:
        world_path = db_path(cfg, "paths.world_db")
        out["world_path"] = str(world_path)
        with open_readonly(world_path) as world:
            out["world"] = {
                "ok": True,
                "error": "",
                "objects": object_counts(world),
                "groups": group_summary(world),
                "messages": messages_total(world),
                "traces": trace_stats(world),
                "proposals": proposal_stats(world),
                "pending": pending_work(world),
            }
    except AdminDataError as exc:
        out["world"] = {"ok": False, "error": str(exc)}

    try:
        index_path = db_path(cfg, "paths.index_db")
        out["index_path"] = str(index_path)
        with open_readonly(index_path) as index:
            out["index"] = {"ok": True, "error": "", **index_stats(index)}
            if out["world"].get("ok"):
                with open_readonly(db_path(cfg, "paths.world_db")) as world2:
                    out["lag"] = sync_lag(world2, index)
    except AdminDataError as exc:
        out["index"] = {"ok": False, "error": str(exc)}
    return out
