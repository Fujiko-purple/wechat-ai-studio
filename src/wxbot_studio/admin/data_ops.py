"""admin.data_ops · 运维页的只读取数层（四个巡检 + Outbox/Worker + 索引 + 数据占用 + 备份）。

状态：W6 实现（w6-ops）。

职责：
- 复用仓库已有的四个只读巡检函数（本体 / 作用域 / 索引 / outbox 游标），**不重写任何判定**：
  ontology.integrity.check_ontology_integrity / check_scope_integrity、
  search.index_integrity.check_index_integrity、search.syncer.check_outbox_cursor_integrity
- 进程内缓存巡检结论（默认 30 秒 TTL）：巡检会真跑（本机实测合计约 0.2 秒），页面不该每次刷新都重跑；
  缓存只存内存，POST /ops/refresh 清掉它再重跑
- 给 Outbox 游标、background_jobs、未解决死信、index_meta 与备份目录清单提供**参数化**查询

不做：
- 磁盘库全部走 data.open_readonly（mode=ro）。手动巡检只在限大小的内存副本运行 FTS5 校验
- 不写 audit_logs；不发送消息；不读 v3 库；不访问网络
- **不接受任何来自请求的路径参数**（母文档 §14.3 禁任意路径导出）：备份目录只来自
  cfg.path("paths.backup_dir")（缺省 data/backups），调用方无法改它

只读取数的两个已知代价（写进文档而不是偷偷绕开）：
1) 常规巡检的只读连接上 FTS5 的 integrity-check 跑不了，check_index_integrity 会把三项 FTS 漂移检查
   降级成 warning（库自己给的语义），本页照实显示为「提示」而不是失败；
2) tools/check_outbox_cursor.py 在库函数之外额外判了「world 有消息但索引 0 文档」=失败，
   那是 CLI 的附加判定，本页不复刻（不重写判定）。

契约：母文档 §14.1（运维页）/ §14.3；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import stat
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..core import events
from ..storage import db, worklog
from ..ontology import integrity as ontology_integrity
from ..search import index_integrity, syncer
from .data import AdminDataError, db_path, open_readonly

#: 巡检结论的进程内缓存时长（秒）。30 秒是「看一眼不会过期、连点几次不重跑」的折中。
CACHE_TTL_SECONDS = 30.0
MAX_CHECK_COPY = 128 * 1024 * 1024

#: 四个巡检的键与中文名（母文档 §14.1 运维页第一块）。顺序即页面顺序。
CHECK_LABELS: tuple[tuple[str, str], ...] = (
    ("ontology", "本体双向一致"),
    ("scope", "作用域与权限"),
    ("index", "派生索引自洽"),
    ("outbox", "Outbox 游标"),
)

#: background_jobs.status 的全部取值（schema_world 的 CHECK 约束）；页面按这个顺序补齐 0。
JOB_STATUSES: tuple[str, ...] = ("pending", "running", "done", "failed")

#: 备份清单最多列几条（最近修改的在前）。
BACKUP_LIMIT = 10

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}


# ── 小工具 ───────────────────────────────────────────────────────────────
def _iso_utc(value: datetime) -> str:
    """UTC 时间转 ISO-8601（秒级、Z 结尾）；模板用 | ts 转本地。"""
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _now_iso() -> str:
    """当前 UTC 时间（ISO-8601，秒级）。"""
    return _iso_utc(datetime.now(timezone.utc))


def _ms_since(started: float) -> int:
    return int(round((time.perf_counter() - started) * 1000))


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> Any:
    """取一个标量；表不存在等错误返回 None（页面显示为「—」），不抛到页面上。"""
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row is not None else None


def _count(conn: sqlite3.Connection, sql: str) -> int | None:
    value = _scalar(conn, sql)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """取多行并转成普通 dict；出错返回空列表。"""
    try:
        cursor = conn.execute(sql, params)
    except sqlite3.Error:
        return []
    return [dict(row) for row in cursor.fetchall()]


def _as_int(value: Any) -> int | None:
    """库里的 index_meta 值是文本；统一转成 int，转不了就 None。"""
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _iso_from_ms(value: Any) -> str:
    """毫秒时间戳转 ISO-8601 UTC；0 / 非法值返回空串（0 表示「没有租约」）。"""
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return ""
    if ms <= 0:
        return ""
    return _iso_utc(datetime.fromtimestamp(ms / 1000.0, timezone.utc))


def _human_size(size: int) -> str:
    """字节数转人话（1024 进制；B 不带小数）。"""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0:
            return (str(int(value)) + " " + unit) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%.1f TB" % value


def _database_bytes(path: Path) -> int | None:
    """Only the selected file and its SQLite companions. Never enumerate its directory."""
    size = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        part = path.with_name(path.name + suffix)
        try:
            item = part.lstat()
        except FileNotFoundError:
            if not suffix:
                return None
            continue
        if not stat.S_ISREG(item.st_mode) or getattr(item, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("无法确认是普通文件")
        size += item.st_size
    return size


def storage_usage(cfg: Any) -> dict[str, Any]:
    """Show the configured databases separately from free space on the main volume."""
    rows = []
    disk = None
    for key, label in (("world", "群消息与知识"), ("work", "管家与回复记录"), ("index", "当前检索索引")):
        try:
            path = db_path(cfg, "paths.index_db" if key == "index" else "paths.world_db")
            if key == "work":
                path = worklog.location(path)
            size = _database_bytes(path)
            text = _human_size(size) if size is not None else ("未创建" if key == "work" else "未找到")
        except (AdminDataError, OSError, ValueError):
            size, text = None, "无法读取"
        rows.append({"key": key, "label": label, "bytes": size, "text": text})
        if key == "world" and size is not None:
            try:
                volume = shutil.disk_usage(path.parent)
            except OSError:
                continue
            if volume.total > 0:
                disk = {
                    "free": _human_size(volume.free),
                    "total": _human_size(volume.total),
                    "used_percent": round(100 * volume.used / volume.total, 1),
                }
    return {"rows": rows, "disk": disk}


def issue_text(item: Any) -> str:
    """巡检的 errors/warnings 元素可能是 str、也可能是 {code, message, detail}；统一成一行。

    只做展示归一，不改变任何判定：ok 仍由库函数说，这里只决定「怎么念出来」。
    """
    if not isinstance(item, dict):
        return str(item)
    code = str(item.get("code") or "").strip()
    message = str(item.get("message") or "").strip()
    text = (code + "：" + message) if code and message else (message or code)
    detail = item.get("detail")
    if detail:
        text += "（" + str(detail)[:120] + "）"
    return text or str(item)


# ── 四个巡检（带缓存） ────────────────────────────────────────────────────
def _run_one(key, label, runner, *, missing=""):
    events.emit("巡检", "开始检查 · " + label)
    result = _inspect_one(key, label, runner, missing=missing)
    state = "ERROR" if not result["ok"] else "WARNING" if result["warnings"] else "INFO"
    ranks = {
        "ontology": {"objects": "知识对象"},
        "scope": {"account_scopes": "账号", "group_scopes": "群"},
        "index": {"chunks": "切片", "message_docs": "消息", "episode_docs": "事件"},
        "outbox": {"synced_seq": "已同步至", "lag": "待同步"},
    }
    metrics = {name: result["stats"].get(k) for k, name in ranks.get(key, {}).items()}
    metrics["耗时"] = f'{result["duration_ms"]} ms'
    if result["errors"]:
        metrics["错误"] = len(result["errors"])
    if result["warnings"]:
        metrics["提醒"] = len(result["warnings"])
    outcome = {"INFO": "已通过", "WARNING": "有提醒", "ERROR": "未通过"}[state]
    if state == "WARNING" and key == "index" and all("只读" in v for v in result["warnings"]):
        outcome = "常规检查通过，全文比对需手动巡检"
    events.emit("巡检", label + " · " + outcome, level=state, metrics=metrics)
    return result


def _inspect_one(
    key: str,
    label: str,
    runner: Callable[[], dict[str, Any]],
    *,
    missing: str = "",
) -> dict[str, Any]:
    """跑一个巡检并摊平成页面要的形状；单项抛错 = 这一项 FAIL（但整页照常打开）。"""
    started = time.perf_counter()
    try:
        if missing:
            raise AdminDataError(missing)
        report = runner() or {}
    except Exception as exc:                      # 巡检自己坏了也要显示成 FAIL，不能白屏
        return {
            "key": key,
            "label": label,
            "ok": False,
            "errors": [type(exc).__name__ + ": " + str(exc)[:200]],
            "warnings": [],
            "stats": {},
            "duration_ms": _ms_since(started),
        }
    return {
        "key": key,
        "label": label,
        "ok": bool(report.get("ok")),
        "errors": [issue_text(x) for x in (report.get("errors") or ())],
        "warnings": [issue_text(x) for x in (report.get("warnings") or ())],
        "stats": dict(report.get("stats") or {}),
        "duration_ms": _ms_since(started),
    }


def _lag_warn(cfg: Any) -> int:
    """同步积压告警阈值（沿用 index.lag_warn_events，与 tools/doctor.py 一致）。"""
    try:
        return int(cfg.get("index.lag_warn_events", syncer.DEFAULT_LAG_WARN))
    except (TypeError, ValueError):
        return syncer.DEFAULT_LAG_WARN


def _expected_dimension(cfg: Any) -> int | None:
    """期望向量维度；没配或不是整数就不传（与 tools/doctor.py 同一处理）。"""
    value = cfg.get("index.embedding_dimension")
    return value if isinstance(value, int) else None


def _verify_index(index, world, dimension, copy_fts):
    def verify(connection):
        return index_integrity.check_index_integrity(connection, world, expected_dimension=dimension)

    if not copy_fts:
        return verify(index)
    # Pin the SQLite read snapshot before measuring it. A concurrently growing index
    # must not turn a small read into an unbounded memory allocation.
    with closing(db.connect_memory()) as mem:
        index.execute("BEGIN")
        try:
            size = index.execute("PRAGMA page_count").fetchone()[0] * index.execute(
                "PRAGMA page_size"
            ).fetchone()[0]
            if size > MAX_CHECK_COPY:
                events.emit("巡检", "索引超过内存副本上限，保留常规只读检查", level="WARNING",
                            metrics={"索引 MiB":round(size / 1048576, 1), "上限 MiB":MAX_CHECK_COPY//1048576})
                return verify(index)
            started = time.monotonic()
            events.emit("巡检", "准备只读索引的内存副本", metrics={"索引 MiB":round(size / 1048576, 1)})
            index.backup(mem)
        finally:
            index.rollback()
        events.emit("巡检", "副本就绪，逐项比对全文索引与原字段",
                    metrics={"复制耗时":events.elapsed(started), "全文表":len(index_integrity.FTS_TABLES)})
        result = verify(mem)
        result["stats"]["verified_fts_tables"] = len(index_integrity.FTS_TABLES) if (
            result["ok"] and not result.get("warnings")
        ) else 0
        return result


def _run_checks(cfg: Any, *, copy_fts=False) -> dict[str, Any]:
    """真跑四个巡检（不缓存）。world / index 各开一个只读连接，四个巡检共用。"""
    started = time.perf_counter()
    open_errors: dict[str, str] = {}
    dimension = _expected_dimension(cfg)
    lag_warn = _lag_warn(cfg)

    with ExitStack() as stack:
        world = None
        index = None
        try:
            world = stack.enter_context(open_readonly(db_path(cfg, "paths.world_db")))
        except AdminDataError as exc:
            open_errors["world"] = str(exc)
        try:
            index = stack.enter_context(open_readonly(db_path(cfg, "paths.index_db")))
        except AdminDataError as exc:
            open_errors["index"] = str(exc)

        checks = [
            _run_one(
                "ontology",
                "本体双向一致",
                lambda: ontology_integrity.check_ontology_integrity(world),
                missing=open_errors.get("world", ""),
            ),
            _run_one(
                "scope",
                "作用域与权限",
                lambda: ontology_integrity.check_scope_integrity(world),
                missing=open_errors.get("world", ""),
            ),
            _run_one(
                "index",
                "派生索引自洽",
                lambda: _verify_index(index, world, dimension, copy_fts),
                missing=open_errors.get("index", ""),
            ),
            _run_one(
                "outbox",
                "Outbox 游标",
                lambda: syncer.check_outbox_cursor_integrity(world, index, lag_warn=lag_warn),
                missing=open_errors.get("world", "") or open_errors.get("index", ""),
            ),
        ]

    failed = [item["label"] for item in checks if not item["ok"]]
    return {
        "checks": checks,
        "ok": not failed,
        "failed": failed,
        "error_count": sum(len(item["errors"]) for item in checks),
        "warning_count": sum(len(item["warnings"]) for item in checks),
        "checked_at": _now_iso(),
        "duration_ms": _ms_since(started),
        "open_errors": open_errors,
    }


def _cache_key(cfg: Any) -> tuple[str, str, str, str]:
    """缓存键：两个库路径 + 影响判定的两个配置项。换库/换阈值就不会复用旧结论。"""
    def safe(dotted: str) -> str:
        try:
            return str(db_path(cfg, dotted))
        except AdminDataError:
            return ""

    return (
        safe("paths.world_db"),
        safe("paths.index_db"),
        str(_expected_dimension(cfg)),
        str(_lag_warn(cfg)),
    )


def checks(cfg: Any, *, ttl: float | None = None, use_cache: bool = True, copy_fts: bool = False) -> dict[str, Any]:
    """四个巡检的结论（带进程内缓存）。

    返回 {checks[], ok, failed[], error_count, warning_count, checked_at, duration_ms,
          cached, age_seconds, ttl, open_errors}。
    cached/age_seconds 让页面能诚实地写「巡检于 xx:xx:xx（缓存 12 秒）」。
    """
    window = CACHE_TTL_SECONDS if ttl is None else float(ttl)
    key = _cache_key(cfg)

    if use_cache and not copy_fts and window > 0:
        with _LOCK:
            entry = _CACHE.get(key)
        if entry is not None:
            age = time.monotonic() - entry["monotonic"]
            if age < window:
                cached = dict(entry["value"])
                cached["cached"] = True
                cached["age_seconds"] = round(age, 1)
                cached["ttl"] = window
                return cached

    events.emit("巡检", "开始核对知识库、权限与索引")
    fresh = _run_checks(cfg, copy_fts=copy_fts)
    fresh["verified_fts"] = next((item["stats"].get("verified_fts_tables", 0)
                                 for item in fresh["checks"] if item["key"]=="index"), 0)
    events.emit("巡检", "本机巡检结束", level="ERROR" if not fresh["ok"] else "WARNING" if fresh["warning_count"] else "INFO",
                metrics={"耗时": f'{fresh["duration_ms"]} ms', "错误": fresh["error_count"],
                         "提醒": fresh["warning_count"],"全文比对":fresh["verified_fts"] or None})
    with _LOCK:
        _CACHE[key] = {"monotonic": time.monotonic(), "value": fresh}
    result = dict(fresh)
    result["cached"] = False
    result["age_seconds"] = 0.0
    result["ttl"] = window
    return result


def clear_cache() -> int:
    """清空巡检缓存，返回清掉的条目数（POST /ops/refresh 用；只动内存）。"""
    with _LOCK:
        dropped = len(_CACHE)
        _CACHE.clear()
    return dropped


def cache_entries() -> int:
    """当前缓存条目数（自检与测试用）。"""
    with _LOCK:
        return len(_CACHE)


# ── Outbox 与 Worker ──────────────────────────────────────────────────────
def outbox_and_worker(cfg: Any) -> dict[str, Any]:
    """Outbox 游标（world 最大 seq / index synced_seq / 差）+ background_jobs + 未解决死信。

    单独核对对象与切片版本。完整正文验证仅由离线工具执行。
    """
    out: dict[str, Any] = {
        "ok": False,
        "error": "",
        "outbox_max_seq": None,
        "coverage": {},
        "outbox_events": None,
        "synced_seq": None,
        "lag": None,
        "jobs": [],
        "jobs_total": 0,
        "jobs_active": 0,
        "running": [],
        "dead_letters_pending": None,
        "dead_letters_total": None,
    }
    try:
        with ExitStack() as stack:
            world = stack.enter_context(open_readonly(db_path(cfg, "paths.world_db")))
            index = stack.enter_context(open_readonly(db_path(cfg, "paths.index_db")))

            out["outbox_max_seq"] = _count(world, "SELECT COALESCE(MAX(seq), 0) FROM outbox_events")
            out["outbox_events"] = _count(world, "SELECT COUNT(*) FROM outbox_events")
            out["synced_seq"] = _as_int(
                _scalar(index, "SELECT value FROM index_meta WHERE key = ?", ("synced_seq",))
            )
            if out["outbox_max_seq"] is not None and out["synced_seq"] is not None:
                out["lag"] = max(0, int(out["outbox_max_seq"]) - int(out["synced_seq"]))

            out["coverage"] = index_integrity.object_versions(world, index)
            counts = {status: 0 for status in JOB_STATUSES}
            for row in _rows(
                world,
                "SELECT status, COUNT(*) AS n FROM background_jobs GROUP BY status ORDER BY status",
            ):
                key = str(row["status"])
                if key in counts:                # schema CHECK 限定了取值，这里只是兜底
                    counts[key] = int(row["n"])
            out["jobs"] = [{"status": status, "n": counts[status]} for status in JOB_STATUSES]
            out["jobs_total"] = sum(counts.values())
            out["jobs_active"] = counts["pending"] + counts["running"]

            running = _rows(
                world,
                "SELECT id, job_type, attempts, max_attempts, locked_by, lease_until_ms,"
                " heartbeat_at_ms, run_after_ms FROM background_jobs WHERE status = ?"
                " ORDER BY lease_until_ms DESC, id ASC LIMIT ?",
                ("running", BACKUP_LIMIT),
            )
            for job in running:
                job["lease_until"] = _iso_from_ms(job.get("lease_until_ms"))
                job["heartbeat_at"] = _iso_from_ms(job.get("heartbeat_at_ms"))
            out["running"] = running

            out["dead_letters_pending"] = _count(
                world, "SELECT COUNT(*) FROM sync_dead_letters WHERE resolved_at IS NULL"
            )
            out["dead_letters_total"] = _count(world, "SELECT COUNT(*) FROM sync_dead_letters")
        out["ok"] = True
    except AdminDataError as exc:
        out["error"] = str(exc)
    return out


# ── 索引状态 ──────────────────────────────────────────────────────────────
def index_status(cfg: Any) -> dict[str, Any]:
    """index_meta 全部键值 + chunks / embeddings / message_docs 计数（与首页口径一致）。"""
    out: dict[str, Any] = {
        "ok": False,
        "error": "",
        "path": "",
        "chunks": None,
        "embeddings": None,
        "message_docs": None,
        "episode_docs": None,
        "meta": [],
    }
    try:
        path = db_path(cfg, "paths.index_db")
        out["path"] = str(path)
        with open_readonly(path) as index:
            out["chunks"] = _count(index, "SELECT COUNT(*) FROM chunks")
            out["embeddings"] = _count(index, "SELECT COUNT(*) FROM embeddings")
            out["message_docs"] = _count(index, "SELECT COUNT(*) FROM message_docs")
            out["episode_docs"] = _count(index, "SELECT COUNT(*) FROM episode_docs")
            out["meta"] = _rows(index, "SELECT key, value FROM index_meta ORDER BY key")
            meta = {r["key"]: r["value"] for r in out["meta"]}
            out["text_copy"] = meta.get("build_mode") == "studio_text_copy"
            out["text_only"] = meta.get("embedding_mode") == "disabled" and out["embeddings"] == 0
            out["unknown_vectors"] = bool(out["embeddings"]) and meta.get("embedding_model_revision") in (None,"","unknown")
        out["ok"] = True
    except AdminDataError as exc:
        out["error"] = str(exc)
    return out


# ── 备份状态 ──────────────────────────────────────────────────────────────
def backup_directory(cfg: Any) -> Path:
    """备份目录：**只**来自配置（paths.backup_dir，缺省 data/backups）。

    这里刻意不接受任何参数——§14.3 禁任意路径导出，运维页也不许被请求参数诱导去看别处。
    """
    configured = cfg.path("paths.backup_dir", "data/backups")
    if configured is None:
        return Path(cfg.base_dir) / "data" / "backups"
    return Path(configured)


def _backup_info(child: Path):
    """Read metadata only. No symlink traversal, recursive scans or manifest parsing."""
    item = child.lstat()
    if getattr(item, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    if stat.S_ISREG(item.st_mode):
        if child.suffix.lower() not in {".db", ".bak", ".sqlite", ".sqlite3"}:
            return None
        return item.st_size, item.st_mtime, "单文件"
    if not stat.S_ISDIR(item.st_mode) or not re.fullmatch(
        r"studio-[0-9]{8}T[0-9]{6}Z-[a-z0-9_]+", child.name
    ):
        return None
    parts = [(child / name).lstat() for name in ("world.db", "studio-snapshot.json")]
    try:
        parts.append((child / "world.db.govern.db").lstat())
    except FileNotFoundError:
        pass
    if any(
        not stat.S_ISREG(p.st_mode)
        or getattr(p, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        for p in parts
    ):
        return None
    label = "知识和管家工作库" if len(parts) == 3 else "仅知识库"
    return sum(p.st_size for p in parts), max(p.st_mtime for p in parts), label


def backups(cfg: Any, *, limit: int = BACKUP_LIMIT) -> dict[str, Any]:
    """备份目录清单：文件名 / 大小 / 修改时间，按修改时间倒序取最近 limit 个。

    目录不存在、或里面只有隐藏占位文件（.gitkeep）时，exists/ files 都空，页面说「还没有备份」。
    """
    directory = backup_directory(cfg)
    out: dict[str, Any] = {
        "ok": True,
        "error": "",
        "dir": str(directory),
        "exists": False,
        "total": 0,
        "total_bytes": 0,
        "total_size_text": _human_size(0),
        "files": [],
    }
    if not directory.is_dir():
        return out
    out["exists"] = True
    try:
        children = list(directory.iterdir())
    except OSError as exc:
        out["ok"] = False
        out["error"] = "列不出备份目录：" + str(exc)[:120]
        return out

    entries: list[dict[str, Any]] = []
    for child in children:
        if child.name.startswith("."):           # .gitkeep 之类不是备份
            continue
        try:
            info = _backup_info(child)
        except OSError:
            continue
        if info is None:
            continue
        size, changed, kind = info
        entries.append(
            {
                "name": child.name,
                "kind": kind,
                "size": size,
                "size_text": _human_size(size),
                "mtime": _iso_utc(datetime.fromtimestamp(changed, timezone.utc)),
                "mtime_ts": changed,
            }
        )
    entries.sort(key=lambda item: item["mtime_ts"], reverse=True)
    out["total"] = len(entries)
    out["total_bytes"] = sum(item["size"] for item in entries)
    out["total_size_text"] = _human_size(out["total_bytes"])
    out["files"] = entries[: max(1, int(limit))]
    return out


__all__ = [
    "BACKUP_LIMIT",
    "CACHE_TTL_SECONDS",
    "CHECK_LABELS",
    "JOB_STATUSES",
    "backup_directory",
    "backups",
    "cache_entries",
    "checks",
    "clear_cache",
    "index_status",
    "issue_text",
    "outbox_and_worker",
    "storage_usage",
]