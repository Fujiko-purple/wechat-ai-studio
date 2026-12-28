"""admin.data_lineage · 血缘页的只读查询层（治理台账总览 + 单对象版本时间线）。

状态：W8 实现（w8-lineage）。

职责：
- `/lineage`：`migration_map` 按 status 计数 + 按 category 分组（note 里 category:X / manual_review:X）；
  以及「有证据 / 无证据」两个数字（`object_sources` 覆盖了多少对象）
- `/lineage/{object_id}`：`audit_logs` 时间线（含 before/after 快照）+ 指向该对象的 `migration_map` 行
  + 该对象的 `object_sources`（指向哪几条群消息）

不做：
- 不写任何库（只读连接）；**不写 audit_logs**：本页是只读页，审计只由 ontology.approval 写（§9.4）
- 不让 SQL 出现在 router / 模板里：本模块是血缘页唯一的查询出口
- 不发明语义：`migration_map.note` 是自由文本，本模块只按 `category:` / `manual_review:` 前缀解析，
  解析不出就归到「未分类」，不猜

契约：母文档 §14.1；docs/contracts/governance.md §4（审计时间线）；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .data import _count, _rows, db_path, open_readonly

#: 单个对象的时间线最多显示多少行（与 docs/contracts/governance.md §4 的 timeline 上限 200 一致）。
AUDIT_LIMIT = 200

#: 单个对象的来源消息最多列多少条（页面护栏；总数照实显示）。
SOURCE_LIMIT = 200

#: migration_map.note 里认的两个前缀（W9 的迁移脚本就是这么写的）。
CATEGORY_PREFIXES: tuple[str, ...] = ("category:", "manual_review:")

#: 解析不出 category 时用的桶名（不猜、不丢）。
UNCATEGORIZED = "（未分类）"


# ── 总览 ──────────────────────────────────────────────────────────────────
_MIGRATION_ROWS_SQL = """
SELECT status, note FROM migration_map ORDER BY migrated_at, source_table, source_pk
"""

_EVIDENCE_SQL = """
SELECT (SELECT COUNT(*) FROM objects)                        AS objects,
       (SELECT COUNT(DISTINCT object_id) FROM object_sources) AS covered,
       (SELECT COUNT(*) FROM object_sources)                  AS sources
"""


def note_category(note: Any) -> tuple[str, str]:
    """从 note 里取出 (前缀类型, 分类名)：`category:KPL资料 → scope2` -> ("category", "KPL资料")。

    note 是分号分隔的自由文本，箭头 `→` 之后是去向（不是分类名）、`·` 之后是补充说明，
    所以两个都截断，只留分类名本身。认不出前缀返回 ("", "")——调用方归到 UNCATEGORIZED，不猜。
    """
    for segment in str(note or "").split(";"):
        text = segment.strip()
        for prefix in CATEGORY_PREFIXES:
            if not text.startswith(prefix):
                continue
            name = text[len(prefix):].split("→")[0].split("·")[0].strip()
            if name:
                return prefix.rstrip(":"), name
    return "", ""


def migration_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """整张 migration_map 的 (status, note)。一条 SQL；计数与分类都从这一份数据算，不会互相打架。"""
    return _rows(conn, _MIGRATION_ROWS_SQL)


def migration_status_counts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 status 计数（mapped / needs_review / archived，其余状态出现就一起列）。"""
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get("status") or "")
        counts[key] = counts.get(key, 0) + 1
    out = [{"status": key, "n": n} for key, n in counts.items()]
    out.sort(key=lambda item: (-item["n"], item["status"]))
    return out


def migration_categories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 note 里的 category / manual_review 分组计数（解析不出的归「未分类」）。"""
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        kind, name = note_category(row.get("note"))
        if not name:
            kind, name = "", UNCATEGORIZED
        counts[(kind, name)] = counts.get((kind, name), 0) + 1
    out = [
        {"kind": kind, "name": name, "n": n}
        for (kind, name), n in counts.items()
    ]
    out.sort(key=lambda item: (-item["n"], item["kind"], item["name"]))
    return out


def evidence_coverage(conn: sqlite3.Connection) -> dict[str, Any]:
    """「有证据 / 无证据」：object_sources 覆盖了多少对象（含 archived，不挑好看的数）。"""
    rows = _rows(conn, _EVIDENCE_SQL)
    row = rows[0] if rows else {}
    objects = int(row.get("objects") or 0)
    covered = int(row.get("covered") or 0)
    sources = int(row.get("sources") or 0)
    return {
        "objects": objects,
        "covered": covered,
        "uncovered": max(0, objects - covered),
        "sources": sources,
        "percent": round(covered * 100.0 / objects, 1) if objects else 0.0,
    }


def lineage_overview(cfg: Any, *, evidence: str = "", page: int = 1) -> dict[str, Any]:
    """`/lineage` 要的全部数据。库缺失抛 AdminDataError，由路由转成页面提示。"""
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        rows = migration_rows(conn)
        statuses = migration_status_counts(rows)
        return {
            "path": str(path),
            "listing": _object_listing(conn, evidence, page),
            "migration": {
                "total": len(rows),
                "by_status": statuses,
                "mapped": _status_n(statuses, "mapped"),
                "needs_review": _status_n(statuses, "needs_review"),
                "archived": _status_n(statuses, "archived"),
            },
            "categories": migration_categories(rows),
            "evidence": evidence_coverage(conn),
            "audit_total": _count(conn, "SELECT COUNT(*) FROM audit_logs"),
        }


def _status_n(statuses: list[dict[str, Any]], wanted: str) -> int:
    """在状态计数里取某一个状态的条数（没有就是 0）。"""
    for item in statuses:
        if item["status"] == wanted:
            return int(item["n"])
    return 0


# ── 单对象 ────────────────────────────────────────────────────────────────
_OBJECT_SELECT = """
SELECT o.id            AS object_id,
       o.object_type   AS object_type,
       o.status        AS status,
       o.version       AS version,
       o.created_at    AS created_at,
       o.updated_at    AS updated_at,
       o.scope_id      AS scope_id,
       s.scope_type    AS scope_type,
       COALESCE(g.name, ac.display_name, s.scope_key) AS scope_name,
       COALESCE(e.canonical_name, m.term, w.title, mb.display_name,
                ch.title, ep.topic_title, rec.title, '') AS name
  FROM objects o
  JOIN scopes s ON s.id = o.scope_id
  LEFT JOIN groups g ON g.scope_id = o.scope_id
  LEFT JOIN accounts ac ON ac.scope_id = o.scope_id
  LEFT JOIN entities e ON e.object_id = o.id
  LEFT JOIN memes m ON m.object_id = o.id
  LEFT JOIN works w ON w.object_id = o.id
  LEFT JOIN members mb ON mb.object_id = o.id
  LEFT JOIN chapters ch ON ch.object_id = o.id
  LEFT JOIN episodes ep ON ep.object_id = o.id
  LEFT JOIN records rec ON rec.object_id = o.id
"""
_OBJECT_SQL = _OBJECT_SELECT + " WHERE o.id = ?"


def _object_listing(conn: sqlite3.Connection, evidence: str, page: int) -> dict[str, Any]:
    """来源覆盖筛选在分页之前执行，只取本页显示所需的名称和计数。"""
    has_source = "EXISTS (SELECT 1 FROM object_sources os WHERE os.object_id = o.id)"
    where = {"with": " WHERE " + has_source, "without": " WHERE NOT " + has_source}.get(evidence, "")
    total = _count(conn, "SELECT COUNT(*) FROM objects o" + where) or 0
    limit = 12
    pages = max(1, (total + limit - 1) // limit)
    current = min(pages, max(1, page))
    sql = """
        SELECT pick.*, (SELECT COUNT(*) FROM object_sources src
                        WHERE src.object_id = pick.object_id) AS sources
        FROM (""" + _OBJECT_SELECT + where + """
            ORDER BY o.updated_at DESC, o.id DESC LIMIT ? OFFSET ?
        ) pick ORDER BY pick.updated_at DESC, pick.object_id DESC
    """
    rows = _rows(conn, sql, (limit, (current - 1) * limit))
    return {"rows": rows, "pages": pages, "page": current, "total": total}

_AUDIT_SQL = """
SELECT a.id               AS audit_id,
       a.proposal_id      AS proposal_id,
       a.actor_type       AS actor_type,
       a.actor_id         AS actor_id,
       a.action           AS action,
       a.from_version     AS from_version,
       a.to_version       AS to_version,
       a.reverted_from    AS reverted_from,
       a.created_at       AS created_at,
       a.before_json      AS before_json,
       a.after_json       AS after_json
  FROM audit_logs a
 WHERE a.target_object_id = ?
 ORDER BY a.created_at DESC, a.id DESC
 LIMIT ?
"""

_MIGRATION_OF_SQL = """
SELECT source_system, source_table, source_pk, target_type, target_id,
       status, note, migrated_at, source_hash
  FROM migration_map
 WHERE target_id = ?
 ORDER BY migrated_at DESC, source_table, source_pk
"""

_SOURCES_OF_SQL = """
SELECT os.msg_uid         AS msg_uid,
       os.source_role     AS source_role,
       os.source_order    AS source_order,
       os.sharing_approved AS sharing_approved,
       os.created_at      AS created_at,
       msg.sender_name    AS sender_name,
       msg.msg_type       AS msg_type,
       msg.ts_ms          AS ts_ms,
       SUBSTR(msg.content, 1, 120) AS excerpt
  FROM object_sources os
  LEFT JOIN messages msg ON msg.msg_uid = os.msg_uid
 WHERE os.object_id = ?
 ORDER BY os.source_order, os.created_at, os.msg_uid
 LIMIT ?
"""


def pretty_json(raw: Any) -> str:
    """审计快照 -> 可折叠的文本；空快照返回空串（模板据此不渲染 <details>）。"""
    text = str(raw or "").strip()
    if not text or text in ("{}", "null"):
        return ""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return text                                   # 坏 JSON 原样显示，不吞掉
    if isinstance(value, dict) and not value:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return text


def _iso_from_ms(value: Any) -> str:
    """ts_ms（epoch 毫秒）-> UTC ISO 字符串；解析不了返回空串（模板显示「—」）。"""
    try:
        moment = datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return moment.isoformat().replace("+00:00", "Z")


def fetch_object(conn: sqlite3.Connection, object_id: int) -> dict[str, Any] | None:
    """取对象头信息；不存在返回 None（路由转 404）。"""
    rows = _rows(conn, _OBJECT_SQL, (int(object_id),))
    return rows[0] if rows else None


_FIELD_NAMES = {
    "title": "标题", "topic_title": "主题", "canonical_name": "名称",
    "display_name": "显示名", "term": "用语", "summary": "摘要", "description": "说明", "overview": "概览",
    "definition": "定义", "content": "内容", "body": "正文", "meaning": "含义",
    "entity_type": "类型", "domain": "领域", "scope_id": "范围编号", "status": "状态",
    "template_version": "模板版本",
}


def _snapshot_changes(before: str, after: str) -> list[dict[str, str]]:
    """只对两侧快照中均明确记录的业务字段作摘录。审计原文始终保留。"""
    if not before or not after:
        return []
    try:
        left, right = json.loads(before), json.loads(after)
    except (ValueError, TypeError):
        return []
    if not isinstance(left, dict) or not isinstance(right, dict):
        return []

    def excerpt(key: str, value: Any) -> str:
        if key == "status" and value in ("active", "archived"):
            return "使用中" if value == "active" else "已归档"
        text = str(value) if value is not None else "未设置"
        return (text[:100] + "…" if len(text) > 100 else text) or "空文本"

    changes = []
    for old, new in ((left, right), (left.get("fields"), right.get("fields"))):
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        for key, label in _FIELD_NAMES.items():
            if key not in old or key not in new or old[key] == new[key]:
                continue
            if any(isinstance(v, (list, dict)) for v in (old[key], new[key])):
                continue
            a, b = excerpt(key, old[key]), excerpt(key, new[key])
            if a != b:
                changes.append({"label": label, "before": a, "after": b})
    return changes[:3]


def audit_timeline(
    conn: sqlite3.Connection, object_id: int, limit: int = AUDIT_LIMIT
) -> list[dict[str, Any]]:
    """该对象的审计时间线（created_at 倒序，同一时刻按 id 倒序）。"""
    rows = _rows(conn, _AUDIT_SQL, (int(object_id), max(1, int(limit))))
    for row in rows:
        row["before_text"] = pretty_json(row.get("before_json"))
        row["after_text"] = pretty_json(row.get("after_json"))
        row["has_snapshot"] = bool(row["before_text"] or row["after_text"])
        row["change_samples"] = _snapshot_changes(row["before_text"], row["after_text"])
    return rows


def migration_rows_for(conn: sqlite3.Connection, object_id: int) -> list[dict[str, Any]]:
    """migration_map 里指向该对象的行（target_id = object_id）；note 全文照原样给模板。"""
    return _rows(conn, _MIGRATION_OF_SQL, (str(int(object_id)),))


def sources_of(
    conn: sqlite3.Connection, object_id: int, limit: int = SOURCE_LIMIT
) -> list[dict[str, Any]]:
    """该对象的来源消息（指向哪几条群消息）。"""
    rows = _rows(conn, _SOURCES_OF_SQL, (int(object_id), max(1, int(limit))))
    for row in rows:
        row["msg_at"] = _iso_from_ms(row.get("ts_ms"))
    return rows


def lineage_object(cfg: Any, object_id: int) -> dict[str, Any] | None:
    """`/lineage/{object_id}` 要的全部数据；对象不存在返回 None（路由转 404）。"""
    path = db_path(cfg, "paths.world_db")
    oid = int(object_id)
    with open_readonly(path) as conn:
        row = fetch_object(conn, oid)
        if row is None:
            return None
        timeline = audit_timeline(conn, oid)
        sources = sources_of(conn, oid)
        return {
            "path": str(path),
            "object": {
                "object_id": int(row["object_id"]),
                "object_type": str(row.get("object_type") or ""),
                "name": str(row.get("name") or "") or "（无名字）",
                "status": str(row.get("status") or ""),
                "version": row.get("version"),
                "scope_id": row.get("scope_id"),
                "scope_type": str(row.get("scope_type") or ""),
                "scope_name": str(row.get("scope_name") or ""),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
            },
            "timeline": timeline,
            "audit_total": int(
                _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE target_object_id = ?", (oid,)) or 0
            ),
            "audit_limit": AUDIT_LIMIT,
            "migrations": migration_rows_for(conn, oid),
            "sources": sources,
            "source_total": int(
                _count(conn, "SELECT COUNT(*) FROM object_sources WHERE object_id = ?", (oid,)) or 0
            ),
            "source_limit": SOURCE_LIMIT,
        }


__all__ = [
    "AUDIT_LIMIT",
    "CATEGORY_PREFIXES",
    "SOURCE_LIMIT",
    "UNCATEGORIZED",
    "audit_timeline",
    "evidence_coverage",
    "fetch_object",
    "lineage_object",
    "lineage_overview",
    "migration_categories",
    "migration_rows",
    "migration_rows_for",
    "migration_status_counts",
    "note_category",
    "pretty_json",
    "sources_of",
]
