"""admin.data_wiki · 百科页的只读查询层（Entity / Meme / Alias 总览 + 对象卡）。

管理台知识库。本地全库目录及旧版分组查询。

职责：
- library() 以对象为单位汇总章节、作品、成员、词条、群梗和事件。别名独立浏览。
- `/wiki/{object_id}`：对象卡（母文档 §14.1「Entity、Meme、Alias、Links 关系卡」）
  = 主信息 + 别名 + 关系 + 来源（`object_sources` 是「有证据」的唯一可视证据）
- 分组与「前 N 条」由**一条** SQL 取回、Python 分桶；对象卡的对端对象名一次批量解析
  → 页面查询条数与数据量无关（禁 N+1）

不做：
- 不写任何库（只读连接，本模块没有一条 DML）；不写 audit_logs（只读页面，§14.1）
- 不让 SQL 出现在 router / 模板里：本模块是百科页唯一的查询出口
- 不猜数据：字段全来自 DDL（entities / memes / aliases / links / object_sources），空的就是空态

契约：母文档 §14.1；docs/adr/ADR-006-admin-zero-build.md
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..ontology.relation_changes import parse_note
from .data import _count, _rows, db_path, open_readonly
from .data_bookshelf import CHAPTER_PAGE_SIZE, _like_pattern, page_items  # LIKE 转义与书架页同一口径（ESCAPE '!'），不写第二套

#: 每个分组默认显示的前 N 条（总览要能一眼看完，不刷屏）。
TOP_PER_GROUP = 10

#: 搜索时每组最多显示的条数（页面护栏；命中总数照实显示，不静默丢）。
SEARCH_LIMIT = 100

#: 对象卡「来源」只预览前几条；全量在 /lineage/{object_id}。
SOURCE_PREVIEW = 5

#: relation 的中文对照（DDL 的 5 个值，§5.3）。模板只读这张表，不自己写映射。
RELATION_LABELS: dict[str, str] = {
    "appears_in": "出现于",
    "related_to": "相关",
    "origin_of": "源自",
    "belongs_to": "属于",
    "mentions": "提及",
}

#: 作用域列：global / group / account 统一给一个人能读的名字（global 就是 global）。
_SCOPE_COLUMNS = """o.scope_id                                      AS scope_id,
       s.scope_type                                    AS scope_type,
       COALESCE(g.name, ac.display_name, s.scope_key)   AS scope_name"""

#: 作用域连接：三个 LEFT JOIN 让 global 作用域也能拿到一个可读名字。
_SCOPE_JOINS = """JOIN scopes s ON s.id = o.scope_id
       LEFT JOIN groups g ON g.scope_id = o.scope_id
       LEFT JOIN accounts ac ON ac.scope_id = o.scope_id"""

#: 对象名的统一取法（六类子表各有一个「名字」列）。
_NAME_EXPR = ("COALESCE(e.canonical_name, m.term, w.title, mb.display_name,"
               " ch.title, ep.topic_title, '')")

#: 六类子表的名字来源连接；对象卡与对端对象名共用。
_NAME_JOINS = """LEFT JOIN entities e ON e.object_id = o.id
       LEFT JOIN memes m ON m.object_id = o.id
       LEFT JOIN works w ON w.object_id = o.id
       LEFT JOIN members mb ON mb.object_id = o.id
       LEFT JOIN chapters ch ON ch.object_id = o.id
       LEFT JOIN episodes ep ON ep.object_id = o.id"""

# ── 总览：三个分区各一条 SQL ──────────────────────────────────────────────
_ENTITY_ROWS_SQL = """
SELECT e.object_id                AS object_id,
       e.canonical_name           AS name,
       e.entity_type              AS grp,
       e.domain                   AS domain,
       o.status                   AS status,
       o.version                  AS version,
       """ + _SCOPE_COLUMNS + """,
       (SELECT COUNT(*) FROM object_sources os
         WHERE os.object_id = e.object_id) AS source_count
  FROM entities e
  JOIN objects o ON o.id = e.object_id
  """ + _SCOPE_JOINS + """
 WHERE (? = ''
        OR e.canonical_name LIKE ? ESCAPE '!'
        OR EXISTS (SELECT 1 FROM aliases al
                    WHERE al.target_object_id = e.object_id
                      AND al.alias LIKE ? ESCAPE '!'))
 ORDER BY e.entity_type, e.canonical_name, e.object_id
"""

_MEME_ROWS_SQL = """
SELECT m.object_id                AS object_id,
       m.term                     AS name,
       m.domain                   AS grp,
       o.status                   AS status,
       o.version                  AS version,
       """ + _SCOPE_COLUMNS + """,
       (SELECT COUNT(*) FROM object_sources os
         WHERE os.object_id = m.object_id) AS source_count
  FROM memes m
  JOIN objects o ON o.id = m.object_id
  """ + _SCOPE_JOINS + """
 WHERE (? = ''
        OR m.term LIKE ? ESCAPE '!'
        OR EXISTS (SELECT 1 FROM aliases al
                    WHERE al.target_object_id = m.object_id
                      AND al.alias LIKE ? ESCAPE '!'))
 ORDER BY m.domain, m.term, m.object_id
"""

_ALIAS_ROWS_SQL = """
SELECT a.id                     AS alias_id,
       a.alias                  AS alias,
       a.match_mode             AS match_mode,
       a.target_object_id       AS target_object_id,
       a.version                AS version,
       a.scope_id               AS scope_id,
       s.scope_type             AS scope_type,
       COALESCE(g.name, ac.display_name, s.scope_key) AS scope_name,
       o.object_type            AS target_type,
       o.status                 AS status,
       o.updated_at             AS updated_at,
       (SELECT COUNT(*) FROM object_sources os WHERE os.object_id=o.id) AS source_count,
       """ + _NAME_EXPR + """ AS target_name
  FROM aliases a
  JOIN objects o ON o.id = a.target_object_id
  JOIN scopes s ON s.id = a.scope_id
  LEFT JOIN groups g ON g.scope_id = a.scope_id
  LEFT JOIN accounts ac ON ac.scope_id = a.scope_id
  """ + _NAME_JOINS + """
 WHERE (? = '' OR a.alias LIKE ? ESCAPE '!')
 ORDER BY a.alias, a.id
"""


def _iso_from_ms(value: Any) -> str:
    """ts_ms（epoch 毫秒）-> UTC ISO 字符串；解析不了返回空串（模板显示「—」）。"""
    try:
        moment = datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return moment.isoformat().replace("+00:00", "Z")


def _group(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """把「一条 SQL 取回的全量行」按 grp 分桶：计数 + 前 limit 条（顺序稳定）。

    分组顺序按「条数降序、组名升序」；组内顺序沿用 SQL 的 ORDER BY，页面可复现。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(row.get("grp") or "")
        buckets.setdefault(key, []).append(row)
    groups = [
        {
            "group": key,
            "n": len(items),
            "rows": items[:limit],
            "hidden": max(0, len(items) - limit),
        }
        for key, items in buckets.items()
    ]
    groups.sort(key=lambda item: (-item["n"], item["group"]))
    return groups


def _section(rows: list[dict[str, Any]], total: int | None, limit: int) -> dict[str, Any]:
    """一个分区的渲染数据：全量条数、命中条数、分组（含前 N 条）。"""
    return {
        "total": int(total or 0),
        "matched": len(rows),
        "groups": _group(rows, limit),
    }


def entity_rows(conn: sqlite3.Connection, q: str = "") -> list[dict[str, Any]]:
    """Entity 全量行（按 entity_type、名字排序）；q 非空时按名字或别名过滤。"""
    query = (q or "").strip()
    pattern = _like_pattern(query)
    return _rows(conn, _ENTITY_ROWS_SQL, (query, pattern, pattern))


def meme_rows(conn: sqlite3.Connection, q: str = "") -> list[dict[str, Any]]:
    """Meme 全量行（按 domain、词条排序）；q 非空时按词条或别名过滤。"""
    query = (q or "").strip()
    pattern = _like_pattern(query)
    return _rows(conn, _MEME_ROWS_SQL, (query, pattern, pattern))


def alias_rows(conn: sqlite3.Connection, q: str = "") -> list[dict[str, Any]]:
    """Alias 全量行（含目标对象名与作用域名）；q 非空时按别名过滤。"""
    query = (q or "").strip()
    return _rows(conn, _ALIAS_ROWS_SQL, (query, _like_pattern(query)))


def wiki_totals(conn: sqlite3.Connection) -> dict[str, Any]:
    """不受筛选影响的全库口径（顶部卡片用；筛选只影响下面的列表）。"""
    return {
        "entities": _count(conn, "SELECT COUNT(*) FROM entities"),
        "memes": _count(conn, "SELECT COUNT(*) FROM memes"),
        "aliases": _count(conn, "SELECT COUNT(*) FROM aliases"),
        "links": _count(conn, "SELECT COUNT(*) FROM links"),
        "sources": _count(conn, "SELECT COUNT(*) FROM object_sources"),
        "objects": _count(conn, "SELECT COUNT(*) FROM objects"),
        "entity_types": _count(conn, "SELECT COUNT(DISTINCT entity_type) FROM entities"),
        "meme_domains": _count(conn, "SELECT COUNT(DISTINCT domain) FROM memes"),
    }


def wiki_overview(cfg: Any, q: str = "") -> dict[str, Any]:
    """`/wiki` 要的全部数据：三分区（计数 + 前 N 条）+ Alias 全列 + 全库口径。

    库缺失抛 AdminDataError，由路由转成页面提示（页面永不白屏）。
    """
    path = db_path(cfg, "paths.world_db")
    query = (q or "").strip()
    limit = SEARCH_LIMIT if query else TOP_PER_GROUP
    with open_readonly(path) as conn:
        totals = wiki_totals(conn)
        entities = _section(entity_rows(conn, query), totals["entities"], limit)
        memes = _section(meme_rows(conn, query), totals["memes"], limit)
        aliases = alias_rows(conn, query)
        return {
            "path": str(path),
            "q": query,
            "totals": totals,
            "entities": entities,
            "memes": memes,
            "aliases": {
                "total": int(totals["aliases"] or 0),
                "matched": len(aliases),
                "rows": aliases[:SEARCH_LIMIT],
                "hidden": max(0, len(aliases) - SEARCH_LIMIT),
            },
        }


# 用正文定位匹配片段。只把短摘要传给目录，正文留在原始表。
_DIRECTORY_SQL = """
WITH catalogue AS (
    SELECT o.id AS object_id, o.object_type, o.version, o.status, o.updated_at,
           """ + _NAME_EXPR + """ AS name, """ + _SCOPE_COLUMNS + """,
           COALESCE(NULLIF(e.entity_type,''), m.domain, w.work_type, '') AS category,
           COALESCE(e.domain, w.work_type, parent.title, '') AS domain,
           author.display_name AS author,
           ch.work_object_id AS work_id,
           EXISTS(SELECT 1 FROM chapters child WHERE child.work_object_id=w.object_id) AS has_children,
           CASE WHEN ?1<>'' AND ch.object_id IS NOT NULL
                THEN instr(lower(ch.content), lower(?1)) END AS match_at,
           COALESCE((SELECT group_concat(alias, '、') FROM aliases al
                     WHERE al.target_object_id = o.id), '') AS aliases,
           (SELECT COUNT(*) FROM object_sources os WHERE os.object_id=o.id) AS source_count,
           COALESCE(e.summary || char(10) || e.detail,
                    m.meaning || char(10) || m.usage_context || char(10) || m.origin_summary,
                    w.overview || char(10) || w.worldview_summary, mb.profile_summary,
                    ch.chapter_summary || char(10) || ch.content, ep.summary, '') AS body
    FROM objects o
    """ + _SCOPE_JOINS + """
    """ + _NAME_JOINS + """
    LEFT JOIN works parent ON parent.object_id=ch.work_object_id
    LEFT JOIN members author ON author.object_id=COALESCE(w.author_object_id,parent.author_object_id)
)
SELECT object_id, object_type, version, status, updated_at, name, scope_id, scope_name,
       scope_type, category, domain, author, aliases, source_count, work_id, match_at, has_children,
       SUBSTR(body, MAX(1, instr(lower(body), lower(?1))-24), 110) AS excerpt
FROM catalogue
WHERE ?1='' OR instr(lower(name), lower(?1)) OR instr(lower(aliases), lower(?1))
   OR instr(lower(body), lower(?1)) OR instr(lower(author), lower(?1))
   OR instr(lower(domain), lower(?1)) OR instr(lower(category), lower(?1))
ORDER BY status='active' DESC, name=?1 DESC, updated_at DESC, object_id DESC
"""


def library(cfg, options):
    """按同一口径搜索所有对象，别名仅作独立入口，不计为额外知识。"""
    query = options.get("q", "").strip()[:300]
    kind = options.get("kind", "")
    category = options.get("category", "")
    status = options.get("status", "")
    source = options.get("source", "")
    order = options.get("sort", "")
    with open_readonly(db_path(cfg, "paths.world_db")) as conn:
        totals = dict(conn.execute("SELECT object_type, count(*) FROM objects GROUP BY object_type"))
        total = sum(totals.values())
        totals["alias"] = _count(conn, "SELECT COUNT(*) FROM aliases")
        categories = dict(conn.execute("""
            SELECT category, count(*) FROM (
                SELECT entity_type AS category FROM entities UNION ALL SELECT domain FROM memes
            ) WHERE category<>'' GROUP BY category ORDER BY count(*) DESC, category
        """))
        if kind == "alias":
            rows = alias_rows(conn, query)
        else:
            rows = [dict(row) for row in conn.execute(_DIRECTORY_SQL, (query,))]
            if kind:
                rows = [r for r in rows if r["object_type"] == kind]
            if category:
                rows = [r for r in rows if r["category"] == category]
        if kind == "work" and options.get("section") in ("chapters","single"):
            rows = [r for r in rows if bool(r["has_children"]) == (options["section"] == "chapters")]
        if kind == "work" and options.get("section") in ("active","archived"):
            status = options["section"]
        if status in ("active", "archived"):
            rows = [r for r in rows if r["status"] == status]
        if source in ("missing", "linked"):
            rows = [r for r in rows if bool(r["source_count"]) == (source == "linked")]
        if order == "name":
            rows.sort(key=lambda r: r.get("alias", r.get("name", "")).casefold())
        elif order == "sources":
            rows.sort(key=lambda r: r["source_count"], reverse=True)
        elif order == "updated":
            rows.sort(key=lambda r: r["updated_at"], reverse=True)
        result = page_items(rows, options.get("page", 1))
        for item in result["rows"]:
            if item.get("match_at"):
                item["match_page"] = 1 + (item["match_at"] - 1) // CHAPTER_PAGE_SIZE
        return dict(total=total, totals=totals, categories=categories, kind=kind, category=category, section=options.get("section",""),
                    status=status, source=source, q=query, sort=order, **result)


# ── 对象卡 ────────────────────────────────────────────────────────────────
_OBJECT_SQL = """
SELECT o.id                    AS object_id,
       o.object_type           AS object_type,
       o.status                AS status,
       o.version               AS version,
       o.created_at            AS created_at,
       o.updated_at            AS updated_at,
       """ + _SCOPE_COLUMNS + """,
       e.canonical_name        AS entity_name,
       e.entity_type           AS entity_type,
       e.domain                AS entity_domain,
       e.summary               AS entity_summary,
       e.detail                AS entity_detail,
       m.term                  AS meme_term,
       m.domain                AS meme_domain,
       m.meaning               AS meme_meaning,
       m.usage_context         AS meme_usage,
       m.origin_summary        AS meme_origin,
       w.title                 AS work_title,
       w.work_type             AS work_type,
       w.overview              AS work_overview,
       w.worldview_summary     AS work_worldview,
       mb.display_name         AS member_name,
       mb.profile_summary      AS member_profile,
       ch.title                AS chapter_title,
       ch.work_object_id       AS parent_work_id,
       parent.title            AS parent_title,
       author.display_name     AS author_name,
       author.object_id        AS author_id,
       ch.chapter_summary      AS chapter_summary,
       ch.order_no             AS chapter_order,
       ch.char_count           AS chapter_chars,
       ep.topic_title          AS episode_title,
       ep.summary              AS episode_summary,
       ep.start_ts_ms          AS episode_start,
       ep.end_ts_ms            AS episode_end
  FROM objects o
  """ + _SCOPE_JOINS + """
  """ + _NAME_JOINS + """
  LEFT JOIN works parent ON parent.object_id=ch.work_object_id
  LEFT JOIN members author ON author.object_id=COALESCE(w.author_object_id,parent.author_object_id)
 WHERE o.id = ?
"""

_ALIASES_OF_SQL = """
SELECT a.id               AS alias_id,
       a.alias            AS alias,
       a.match_mode       AS match_mode,
       a.scope_id         AS scope_id,
       a.version          AS version,
       a.created_at       AS created_at,
       s.scope_type       AS scope_type,
       COALESCE(g.name, ac.display_name, s.scope_key) AS scope_name
  FROM aliases a
  JOIN scopes s ON s.id = a.scope_id
  LEFT JOIN groups g ON g.scope_id = a.scope_id
  LEFT JOIN accounts ac ON ac.scope_id = a.scope_id
 WHERE a.target_object_id = ?
 ORDER BY a.alias, a.id
"""

_LINKS_OF_SQL = """
SELECT l.id                          AS link_id,
       l.relation                    AS relation,
       l.note                        AS note,
       l.confidence                  AS confidence,
       l.created_at                  AS created_at,
       l.src_object_id               AS src_object_id,
       l.dst_object_id               AS dst_object_id,
       CASE WHEN l.src_object_id = ? THEN 'out' ELSE 'in' END AS direction,
       CASE WHEN l.src_object_id = ? THEN l.dst_object_id
            ELSE l.src_object_id END AS other_id
  FROM links l
 WHERE l.src_object_id = ? OR l.dst_object_id = ?
 ORDER BY l.relation, l.id
"""

_SOURCES_OF_SQL = """
SELECT os.msg_uid         AS msg_uid,
       os.source_role     AS source_role,
       os.source_order    AS source_order,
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


def fetch_object(conn: sqlite3.Connection, object_id: int) -> dict[str, Any] | None:
    """取一个对象（含作用域名与六类子表字段）；不存在返回 None（路由转 404）。"""
    rows = _rows(conn, _OBJECT_SQL, (int(object_id),))
    return rows[0] if rows else None


def object_aliases(conn: sqlite3.Connection, object_id: int) -> list[dict[str, Any]]:
    """该对象作为 target 的别名（aliases.target_object_id）。"""
    return _rows(conn, _ALIASES_OF_SQL, (int(object_id),))


def object_links(conn: sqlite3.Connection, object_id: int) -> list[dict[str, Any]]:
    """该对象作为 src 或 dst 的关系；对端名字一次批量解析（没有 N+1）。"""
    oid = int(object_id)
    rows = _rows(conn, _LINKS_OF_SQL, (oid, oid, oid, oid))
    for row in rows:
        parsed = parse_note(row["note"])
        row["note"] = parsed["note"]
        row["relation_label"] = parsed["predicate"] or RELATION_LABELS.get(row["relation"], row["relation"])
    labels = object_labels(conn, [int(row["other_id"]) for row in rows if row.get("other_id")])
    for row in rows:
        other = labels.get(int(row["other_id"])) if row.get("other_id") else None
        row["other_name"] = (other or {}).get("name") or ""
        row["other_type"] = (other or {}).get("object_type") or ""
    return rows


def object_labels(conn: sqlite3.Connection, object_ids: list[int]) -> dict[int, dict[str, Any]]:
    """批量取对象 id -> {object_type, name}；一条 SQL，空列表直接返回。"""
    ids = sorted({int(i) for i in object_ids})
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    sql = (
        "SELECT o.id AS object_id, o.object_type AS object_type, "
        + _NAME_EXPR + " AS name"
        " FROM objects o " + _NAME_JOINS + " WHERE o.id IN (" + placeholders + ")"
    )
    return {int(row["object_id"]): row for row in _rows(conn, sql, tuple(ids))}


def object_sources(
    conn: sqlite3.Connection, object_id: int, limit: int | None = None
) -> list[dict[str, Any]]:
    """该对象的来源消息（按 source_order、时间）；limit=None 取全部。"""
    cap = 100000 if limit is None else max(1, int(limit))
    rows = _rows(conn, _SOURCES_OF_SQL, (int(object_id), cap))
    for row in rows:
        row["msg_at"] = _iso_from_ms(row.get("ts_ms"))
    return rows


def _pairs(*pairs: tuple[str, Any]) -> list[dict[str, str]]:
    """把 (标签, 值) 过滤成模板能直接循环的 [{label, value}]；空值不占位。"""
    out: list[dict[str, str]] = []
    for label, value in pairs:
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        out.append({"label": label, "value": text})
    return out


def _describe(row: dict[str, Any]) -> dict[str, Any]:
    """按 object_type 取对应的名字 / 短字段 / 长文本（母文档 §14.1 关系卡）。"""
    kind = str(row.get("object_type") or "")
    name = ""
    meta: list[dict[str, str]] = []
    texts: list[dict[str, str]] = []

    if kind == "entity":
        name = str(row.get("entity_name") or "")
        domain = row.get("entity_domain")
        # entities.domain 常常就是 entity_type 的副本，重复的不占一行
        if str(domain or "").strip() == str(row.get("entity_type") or "").strip():
            domain = ""
        meta = _pairs(("实体类型", row.get("entity_type")), ("领域", domain))
        texts = [
            {"label": "概述", "key": "summary", "text": str(row.get("entity_summary") or "")},
            {"label": "详情", "key": "detail", "text": str(row.get("entity_detail") or "")},
        ]
    elif kind == "meme":
        name = str(row.get("meme_term") or "")
        meta = _pairs(("领域", row.get("meme_domain")))
        texts = [
            {"label": "含义", "key": "meaning", "text": str(row.get("meme_meaning") or "")},
            {"label": "使用场景", "key": "usage_context", "text": str(row.get("meme_usage") or "")},
            {"label": "出处", "key": "origin_summary", "text": str(row.get("meme_origin") or "")},
        ]
    elif kind == "work":
        name = str(row.get("work_title") or "")
        meta = _pairs(("作品类型", row.get("work_type")))
        texts = [
            {"label": "概览", "key": "overview", "text": str(row.get("work_overview") or "")},
            {"label": "世界观", "key": "worldview_summary", "text": str(row.get("work_worldview") or "")},
        ]
    elif kind == "member":
        name = str(row.get("member_name") or "")
        texts = [
            {"label": "画像", "key": "profile_summary", "text": str(row.get("member_profile") or "")},
        ]
    elif kind == "chapter":
        name = str(row.get("chapter_title") or "")
        meta = _pairs(("章节序号", row.get("chapter_order")), ("字数", row.get("chapter_chars")))
        texts = [
            {"label": "摘要", "key": "chapter_summary", "text": str(row.get("chapter_summary") or "")},
        ]
    elif kind == "episode":
        name = str(row.get("episode_title") or "")
        meta = _pairs(("开始时间", _iso_from_ms(row.get("episode_start"))), ("结束时间", _iso_from_ms(row.get("episode_end"))))
        texts = [
            {"label": "摘要", "key": "summary", "text": str(row.get("episode_summary") or "")},
        ]

    return {
        "object_id": int(row["object_id"]),
        "object_type": kind,
        "status": str(row.get("status") or ""),
        "version": row.get("version"),
        "scope_id": row.get("scope_id"),
        "scope_type": str(row.get("scope_type") or ""),
        "scope_name": str(row.get("scope_name") or ""),
        "parent_work_id": row.get("parent_work_id"),
        "parent_title": row.get("parent_title"),
        "author_name": row.get("author_name"),
        "author_id": row.get("author_id"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "name": name or "（无名字）",
        "meta": meta,
        "texts": [item for item in texts if item["text"].strip()],
    }


def object_card(cfg: Any, object_id: int) -> dict[str, Any] | None:
    """`/wiki/{object_id}` 要的全部数据；对象不存在返回 None（路由转 404）。"""
    path = db_path(cfg, "paths.world_db")
    oid = int(object_id)
    with open_readonly(path) as conn:
        row = fetch_object(conn, oid)
        if row is None:
            return None
        aliases = object_aliases(conn, oid)
        links = object_links(conn, oid)
        sources = object_sources(conn, oid, SOURCE_PREVIEW)
        source_total = _count(conn, "SELECT COUNT(*) FROM object_sources WHERE object_id = ?", (oid,))
        return {
            "path": str(path),
            "object": _describe(row),
            "aliases": aliases,
            "links": links,
            "link_total": len(links),
            "sources": sources,
            "source_total": int(source_total or 0),
        }


__all__ = [
    "RELATION_LABELS",
    "SEARCH_LIMIT",
    "SOURCE_PREVIEW",
    "TOP_PER_GROUP",
    "alias_rows",
    "library",
    "entity_rows",
    "fetch_object",
    "meme_rows",
    "object_aliases",
    "object_card",
    "object_labels",
    "object_links",
    "object_sources",
    "wiki_overview",
    "wiki_totals",
]
