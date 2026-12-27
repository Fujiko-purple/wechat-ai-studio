"""admin.data_bookshelf · 书架页的只读查询层（作品 / 作者 / 章节树 / 全文查看）。

状态：W6 实现（w6-bookshelf）。

职责：
- 用 storage.db 的只读连接，给 `/bookshelf` 与 `/bookshelf/{object_id}` 提供**参数化**查询
- 列表页的「章节数 / 总字数」用**一条聚合 SQL** 算完，绝不逐行再查（禁 N+1）
- 单章正文在库里用 SUBSTR 切片（每页 CHAPTER_PAGE_SIZE 字），长章不会整章拉进内存

不做：
- 不写任何库（只读连接，`db.connect(..., readonly=True)`）；本模块没有任何 DML
- 不把 SQL 交给 router / 模板；本模块是书架页唯一的查询出口
- 不改作品/章节数据（章节重构是 W9 的事，本页只如实展示现状）

契约：母文档 §14.1（书架 = 作品、作者、章节树、全文查看）；docs/contracts/database-schema.md
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .data import AdminDataError, _rows, db_path, open_readonly

#: 单章正文分页大小（字）。母文档 §14.1「全文查看」：长章节必须分段，不许整章刷屏。
CHAPTER_PAGE_SIZE = 2000

#: 参数化 LIKE 的转义符。用 `!` 而不是反斜杠：SQL 里写 ESCAPE '!'，三层语言都不用再转义。
_LIKE_ESCAPE = "!"


def _like_pattern(text: str) -> str:
    """把用户输入变成 LIKE 模式：`%` `_` 与转义符本身按字面匹配（不让输入变成通配符）。"""
    cleaned = text.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    cleaned = cleaned.replace("%", _LIKE_ESCAPE + "%")
    cleaned = cleaned.replace("_", _LIKE_ESCAPE + "_")
    return "%" + cleaned + "%"


def _order_label(value: Any) -> str:
    """order_no 是 REAL：整数就显示整数（1 而不是 1.0），小数最多两位。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "" if value is None else str(value)
    if number.is_integer():
        return str(int(number))
    return ("%.2f" % number).rstrip("0").rstrip(".")


# ── 列表页 ────────────────────────────────────────────────────────────────
#: 一条 SQL 出全部列表列：作品 + 对象状态 + 作者名 + 章节数与字数（派生表聚合）。
_WORK_LIST_SQL = """
SELECT w.object_id                  AS object_id,
       w.title                      AS title,
       w.work_type                  AS work_type,
       w.author_object_id           AS author_object_id,
       m.display_name               AS author_name,
       o.status                     AS status,
       o.updated_at                 AS updated_at,
       COALESCE(g.name, a.display_name, s.scope_key) AS scope_name,
       s.scope_type AS scope_type,
       COALESCE(c.chapter_count, 0) AS chapter_count,
       COALESCE(c.char_total, 0)    AS char_total
  FROM works w
  JOIN objects o
    ON o.id = w.object_id
  JOIN scopes s ON s.id = o.scope_id
  LEFT JOIN groups g ON g.scope_id = o.scope_id
  LEFT JOIN accounts a ON a.scope_id = o.scope_id
  LEFT JOIN members m
    ON m.object_id = w.author_object_id
  LEFT JOIN (
        SELECT work_object_id,
               COUNT(*)        AS chapter_count,
               SUM(char_count) AS char_total
          FROM chapters
         GROUP BY work_object_id
  ) c
    ON c.work_object_id = w.object_id
 WHERE (? = '' OR w.title LIKE ? ESCAPE '!' OR m.display_name LIKE ? ESCAPE '!')
   AND (? = '' OR w.work_type = ?)
 ORDER BY CASE o.status WHEN 'active' THEN 0 ELSE 1 END,
          w.title,
          w.object_id
"""

#: 库里真实出现过的 work_type（不硬编码小说/诗词；W9 之前实测全是 other）。
_WORK_TYPE_SQL = """
SELECT work_type, COUNT(*) AS n
  FROM works
 GROUP BY work_type
 ORDER BY n DESC, work_type
"""

#: 全库概览（不受筛选影响）：用来解释「116 部里 0 章是正常现状」。
_WORKS_OVERVIEW_SQL = """
SELECT COUNT(*)                                                        AS works,
       COALESCE(SUM(CASE WHEN o.status = 'archived' THEN 1 ELSE 0 END), 0) AS archived,
       COALESCE(SUM(CASE WHEN w.author_object_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS authored,
       COALESCE(SUM(COALESCE(c.chapter_count, 0)), 0)                  AS chapters,
       COALESCE(SUM(COALESCE(c.char_total, 0)), 0)                     AS char_total,
       COALESCE(SUM(CASE WHEN COALESCE(c.chapter_count, 0) = 0 THEN 1 ELSE 0 END), 0) AS zero_chapter
  FROM works w
  JOIN objects o
    ON o.id = w.object_id
  LEFT JOIN (
        SELECT work_object_id,
               COUNT(*)        AS chapter_count,
               SUM(char_count) AS char_total
          FROM chapters
         GROUP BY work_object_id
  ) c
    ON c.work_object_id = w.object_id
"""


def work_type_options(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """类型过滤的候选值：从库里真实出现过的 work_type 动态取。"""
    return _rows(conn, _WORK_TYPE_SQL)


def list_works(
    conn: sqlite3.Connection, q: str = "", work_type: str = ""
) -> list[dict[str, Any]]:
    """作品列表：作者名、章节数、总字数在**同一条** SQL 里算完（列表页没有 N+1）。"""
    query = (q or "").strip()
    kind = (work_type or "").strip()
    return _rows(conn, _WORK_LIST_SQL, (query, _like_pattern(query), _like_pattern(query), kind, kind))


def works_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    """全库作品概览；缺表时退化为全 0，页面仍然能打开。"""
    rows = _rows(conn, _WORKS_OVERVIEW_SQL)
    row = rows[0] if rows else {}
    return {
        "works": int(row.get("works") or 0),
        "archived": int(row.get("archived") or 0),
        "authored": int(row.get("authored") or 0),
        "chapters": int(row.get("chapters") or 0),
        "char_total": int(row.get("char_total") or 0),
        "zero_chapter": int(row.get("zero_chapter") or 0),
    }


def page_items(rows, page, size=24):
    """两个目录都只向前端提供一页结果。"""
    pages = max(1, (len(rows) + size - 1) // size)
    try:
        current = min(max(1, int(page)), pages)
    except (ValueError, TypeError):
        current = 1
    return dict(rows=rows[(current - 1) * size:current * size], count=len(rows), page=current, pages=pages)


def bookshelf(cfg: Any, q: str = "", work_type: str = "", *, section="", sort="", page=1) -> dict[str, Any]:
    """列表页要的全部数据。库缺失抛 AdminDataError，由路由转成页面提示。"""
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        rows = list_works(conn, q=q, work_type=work_type)
        if section == "chapters":
            rows = [r for r in rows if r["chapter_count"]]
        elif section == "single":
            rows = [r for r in rows if not r["chapter_count"]]
        elif section in ("active", "archived"):
            rows = [r for r in rows if r["status"] == section]
        if sort in ("updated_at", "char_total", "chapter_count"):
            rows.sort(key=lambda r: (r["status"] == "active", r[sort]), reverse=True)
        return {
            "path": str(path),
            "types": work_type_options(conn),
            "section": section,
            "sort": sort,
            **page_items(rows, page),
            "overview": works_overview(conn),
            "q": (q or "").strip(),
            "work_type": (work_type or "").strip(),
        }


# ── 详情页 ────────────────────────────────────────────────────────────────
_WORK_ONE_SQL = """
SELECT w.object_id         AS object_id,
       w.title             AS title,
       w.work_type         AS work_type,
       w.author_object_id  AS author_object_id,
       m.display_name      AS author_name,
       w.overview          AS overview,
       w.worldview_summary AS worldview_summary,
       o.status            AS status,
       o.version           AS version,
       o.scope_id          AS scope_id,
       o.created_at        AS created_at,
       o.updated_at        AS updated_at
  FROM works w
  JOIN objects o
    ON o.id = w.object_id
   AND o.object_type = 'work'
  LEFT JOIN members m
    ON m.object_id = w.author_object_id
 WHERE w.object_id = ?
"""

_CHAPTERS_SQL = """
SELECT c.object_id  AS object_id,
       c.order_no   AS order_no,
       c.title      AS title,
       c.char_count AS char_count,
       LENGTH(c.content) AS length,
       o.status     AS status
  FROM chapters c
  JOIN objects o
    ON o.id = c.object_id
 WHERE c.work_object_id = ?
 ORDER BY c.order_no, c.object_id
"""

#: 只取一章的一段正文（SUBSTR 在库里切，几万字的长章也不会整章进内存）。
_CHAPTER_SLICE_SQL = """
SELECT c.object_id             AS object_id,
       c.order_no              AS order_no,
       c.title                 AS title,
       c.char_count            AS char_count,
       LENGTH(c.content)       AS total_chars,
       o.status                AS status,
       o.version               AS version,
       SUBSTR(c.content, ?, ?) AS body
  FROM chapters c
  JOIN objects o ON o.id = c.object_id AND o.scope_id = c.scope_id
 WHERE c.work_object_id = ?
   AND c.object_id = ?
"""


def fetch_work(conn: sqlite3.Connection, object_id: int) -> dict[str, Any] | None:
    """取一部作品（含对象状态与作者名）。不存在或不是 work 返回 None（路由转 404）。"""
    rows = _rows(conn, _WORK_ONE_SQL, (int(object_id),))
    return rows[0] if rows else None


def list_chapters(conn: sqlite3.Connection, work_id: int) -> list[dict[str, Any]]:
    """章节树：按 order_no 升序（同序按 object_id，保证顺序稳定）。"""
    rows = _rows(conn, _CHAPTERS_SQL, (int(work_id),))
    for row in rows:
        row["order_label"] = _order_label(row.get("order_no"))
    return rows


def chapter_slice(
    conn: sqlite3.Connection,
    work_id: int,
    chapter_id: int,
    page: int = 1,
    page_size: int = CHAPTER_PAGE_SIZE,
) -> dict[str, Any] | None:
    """取某章第 page 段正文。章节不存在或不属于该作品返回 None。"""
    size = max(1, int(page_size))
    number = max(1, int(page or 1))
    rows = _rows(
        conn,
        _CHAPTER_SLICE_SQL,
        ((number - 1) * size + 1, size, int(work_id), int(chapter_id)),
    )
    if not rows:
        return None
    row = rows[0]
    total = int(row.get("total_chars") or 0)
    return {
        "object_id": int(row["object_id"]),
        "order_no": row.get("order_no"),
        "order_label": _order_label(row.get("order_no")),
        "title": row.get("title") or "",
        "char_count": int(row.get("char_count") or 0),
        "body": row.get("body") or "",
        "total_chars": total,
        "version": row["version"],
        "status": row["status"],
        "page": number,
        "page_size": size,
        "pages": max(1, (total + size - 1) // size),
    }


def neighbor(chapters, chapter, delta, size):
    """上一章从尾页继续，下一章从首页开始。"""
    if chapter:
        size = max(1, int(size))
        for i, row in enumerate(chapters):
            if row["object_id"] == chapter["object_id"] and 0 <= i + delta < len(chapters):
                target = chapters[i + delta]
                pages = max(1, (int(target["length"]) + size - 1) // size)
                return {**target, "page": pages if delta < 0 else 1}
    return None


def passage_href(work, chapter, offset, length, version):
    """Only integer references cross the URL boundary. Offset is zero-based in the authority."""
    if (any(type(v) is not int or v <= 0 or v >= 2**63 for v in (work, chapter, length, version))
            or type(offset) is not int or not 0 <= offset < 2**63 - 1):
        return None
    page = offset // CHAPTER_PAGE_SIZE + 1
    return (f"/bookshelf/{work}?chapter={chapter}&page={page}&position={offset+1}"
            f"&length={min(length,300)}&version={version}#passage")


def locate_passage(chapter, position, length, version):
    """仅在对应章、对应版本的页面内标注原文。位置和 SQL INSTR 一样从 1 开始。"""
    if not all((chapter, position, length, version)) or not 1 <= length <= 300:
        return None
    if version != chapter["version"]:
        return {"stale": True}
    if position < 1 or position - 1 + length > chapter["total_chars"]:
        return None
    relative = position - 1 - (chapter["page"] - 1) * chapter["page_size"]
    begin, end = max(0, relative), min(len(chapter["body"]), relative + length)
    if begin >= end:
        return None
    return dict(stale=False, begin=begin, end=end, position=position, length=length,
                continues=relative + length > end)


def work_detail(
    cfg: Any,
    object_id: int,
    chapter_id: int | None = None,
    page: int = 1,
    page_size: int = CHAPTER_PAGE_SIZE,
) -> dict[str, Any] | None:
    """详情页要的全部数据；作品不存在或不是 work 时返回 None（路由转 404）。

    查询条数固定（作品 1 条 + 章节树 1 条 + 正文 1 条，越界时补 1 条），与作品规模无关。
    """
    path = db_path(cfg, "paths.world_db")
    with open_readonly(path) as conn:
        work = fetch_work(conn, object_id)
        if work is None:
            return None
        chapters = list_chapters(conn, int(work["object_id"]))
        chapter: dict[str, Any] | None = None
        if chapter_id is not None:
            chapter = chapter_slice(
                conn, int(work["object_id"]), int(chapter_id), page, page_size
            )
            if chapter is not None and int(page or 1) > int(chapter["pages"]):
                # 页码越界就贴到最后一页（不报错，也不显示空白）
                chapter = chapter_slice(
                    conn, int(work["object_id"]), int(chapter_id), int(chapter["pages"]), page_size
                )
        return {
            "path": str(path),
            "work": work,
            "chapters": chapters,
            "chapter": chapter,
            "previous": neighbor(chapters, chapter, -1, page_size),
            "next": neighbor(chapters, chapter, 1, page_size),
            "chapter_id": int(chapter["object_id"]) if chapter else None,
            "chapter_total": len(chapters),
            "char_total": sum(int(c.get("char_count") or 0) for c in chapters),
        }


__all__ = [
    "CHAPTER_PAGE_SIZE",
    "AdminDataError",
    "bookshelf",
    "chapter_slice",
    "fetch_work",
    "list_chapters",
    "list_works",
    "work_detail",
    "work_type_options",
    "works_overview",
]
