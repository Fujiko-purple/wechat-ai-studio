"""admin.data_reorg · 重组选择器的只读查询层（不写库、不建库）。

- list_objects：同账号/群重新授权后，只列本群 active 可操作对象（排除成员、失效章节父项、
  不属于当前账号+群的记录模板），支持有界分页与按名称/短摘要/可见别名的字面查询。
- object_detail：只返回白名单业务字段与最小必要关系；受限作者/记录引用、受限来源/关系
  与截断材料统一标 incomplete 并阻断不安全操作，不泄露受限 ID 或数量。
- capabilities（reorganizable）按引擎约束和当前对象真实可见来源推导，不硬编码全部可执行。
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from ..context.grounding import resolve_scopes
from ..ontology import records as records_mod, relation_changes, repo, reorganization as rz
from .data_inbox import OBJECT_TYPE_LABELS

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_QUERY_CHARS = 100
MAX_FIELD_CHARS = 4000
MAX_SOURCE_CHARS = 1000
MAX_RELATED_ITEMS = 200

SELECTABLE_TYPES = ("entity", "meme", "work", "chapter", "episode", "record")
TYPE_LABELS = {kind: OBJECT_TYPE_LABELS.get(kind, kind) for kind in SELECTABLE_TYPES}

FIELD_LABELS = {
    "canonical_name": "名称", "entity_type": "实体类型", "domain": "领域", "summary": "摘要", "detail": "详情",
    "term": "词条", "meaning": "含义", "usage_context": "使用语境", "origin_summary": "来源概述",
    "title": "标题", "work_type": "作品类型", "author_object_id": "作者", "overview": "概述",
    "worldview_summary": "世界观摘要", "work_object_id": "所属作品", "order_no": "章序",
    "content": "正文", "chapter_summary": "章节摘要", "char_count": "字数",
    "start_ts_ms": "开始时间", "end_ts_ms": "结束时间", "topic_title": "话题标题", "transcript": "记录原文",
    "template_id": "模板编号", "template_version": "模板版本",
}
FIELD_KINDS = {
    "order_no": "number", "char_count": "integer", "start_ts_ms": "integer", "end_ts_ms": "integer",
    "author_object_id": "ref", "work_object_id": "ref", "template_id": "integer", "template_version": "integer",
}


def selector_options() -> dict[str, Any]:
    """供 options.selector 下发的静态协议描述。"""
    return {
        "list_action": "objects", "detail_action": "object_detail",
        "page_size_default": DEFAULT_PAGE_SIZE, "page_size_max": MAX_PAGE_SIZE,
        "query_max_chars": MAX_QUERY_CHARS, "selectable_types": list(SELECTABLE_TYPES),
        "type_labels": dict(TYPE_LABELS),
    }


def _authorized(conn, scope_set, account_scope_id=None, group_scope_id=None):
    """每次调用都从库里重新解析账号/群授权，不信任调用方携带的旧可读集合。"""
    default_a = getattr(scope_set, "account_scope_id", None)
    default_g = getattr(scope_set, "group_scope_id", None)
    acct = default_a if account_scope_id is None else account_scope_id
    group = default_g if group_scope_id is None else group_scope_id
    if type(acct) is not int or type(group) is not int or acct <= 0 or group <= 0 or acct >= 2**63 or group >= 2**63:
        raise rz.ReorgError("请选择账号与群", code="scope_denied", status=403)
    resolved = resolve_scopes(conn, account_scope_id=acct, group_scope_id=group)
    if not resolved.allowed or resolved.scope_set is None:
        raise rz.ReorgError("账号与群的授权已失效，请重新选择。", code="scope_denied", status=403)
    return resolved.scope_set, acct, group


def _bounded_int(value, default: int, *, minimum: int, maximum: int | None) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < minimum:
        return minimum
    if maximum is not None and number > maximum:
        return maximum
    return number


def _loads(text, fallback):
    try:
        value = json.loads(text) if isinstance(text, (str, bytes, bytearray)) else text
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _clip_subtitle(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text if len(text) <= 120 else text[:120] + "…"


def _titles(kind: str, title: Any, summary: Any, oid: int) -> tuple[str, str]:
    text = str(title or "").strip()
    if not text:
        text = TYPE_LABELS.get(kind, kind) + " #" + str(int(oid))
    return text, _clip_subtitle(summary)


def _core_row(conn, oid: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id AS object_id, object_type, scope_id, status, version, created_at, updated_at "
        "FROM objects WHERE id=?", (int(oid),),
    ).fetchone()
    return None if row is None else dict(row)


def _eligible(conn, core: Mapping[str, Any], acct: int, group: int) -> bool:
    """对象是否属于当前账号/群的可重组合法操作项（成员、归档、失效父项、他账号模板均否）。"""
    try:
        kind = str(core.get("object_type") or "")
        oid = int(core.get("object_id"))
        if str(core.get("status")) != "active" or int(core.get("scope_id")) != int(group):
            return False
        if kind not in SELECTABLE_TYPES or int(group) != int(core.get("scope_id")):
            return False
        if kind == "chapter":
            row = conn.execute("SELECT work_object_id FROM chapters WHERE object_id=?", (oid,)).fetchone()
            if row is None:
                return False
            parent = conn.execute(
                "SELECT object_type,scope_id,status FROM objects WHERE id=?", (int(row["work_object_id"]),),
            ).fetchone()
            if (parent is None or str(parent["object_type"]) != "work" or str(parent["status"]) != "active"
                    or int(parent["scope_id"]) != int(group)):
                return False
        elif kind == "record":
            row = conn.execute(
                "SELECT template_id,template_version FROM records WHERE object_id=?", (oid,),
            ).fetchone()
            if row is None:
                return False
            owned = conn.execute(
                "SELECT 1 FROM field_templates WHERE template_id=? AND account_scope_id=? AND group_scope_id=?",
                (int(row["template_id"]), int(acct), int(group)),
            ).fetchone()
            if owned is None:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


_DISPLAY_COLUMNS = {
    "entity": ("s.canonical_name", "s.summary"),
    "meme": ("s.term", "s.meaning"),
    "work": ("s.title", "s.overview"),
    "chapter": ("s.title", "s.chapter_summary"),
    "episode": ("s.topic_title", "s.summary"),
    "record": ("s.title", "s.summary"),
}


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _eligible_sql(alias: str, acct: int, group: int) -> str:
    """与 _eligible 同口径的 SQL 可操作对象谓词（用于列表计数/链接批量过滤）。"""
    kinds = ",".join("'" + k + "'" for k in SELECTABLE_TYPES)
    g, a = int(group), int(acct)
    return (
        "(" + alias + ".status='active' AND " + alias + ".scope_id=" + str(g) +
        " AND " + alias + ".object_type IN (" + kinds + ") AND ("
        + alias + ".object_type<>'chapter' OR EXISTS (SELECT 1 FROM chapters lc "
        "JOIN objects lp ON lp.id=lc.work_object_id AND lp.object_type='work' AND lp.status='active' "
        "AND lp.scope_id=" + str(g) + " WHERE lc.object_id=" + alias + ".id AND lc.scope_id=" + str(g) + ")) AND ("
        + alias + ".object_type<>'record' OR EXISTS (SELECT 1 FROM records lr "
        "JOIN field_templates lf ON lf.template_id=lr.template_id AND lf.account_scope_id=" + str(a) +
        " AND lf.group_scope_id=" + str(g) + " WHERE lr.object_id=" + alias + ".id)))"
    )


def _filtered_union_sql(acct: int, group: int, types, text: str, readable_ids) -> tuple[str, list[Any]]:
    """构造按可见性/查询筛选的 UNION ALL SELECT；占位参数全部绑定，不在 SQL 拼用户输入。"""
    parts: list[str] = []
    params: list[Any] = []
    ids = sorted(int(x) for x in readable_ids)
    marks = ",".join("?" for _ in ids)
    pattern = "%" + _escape_like(text) + "%" if text else None
    for kind in types:
        table = repo.SUBTYPE_TABLES.get(kind)
        if not table or kind not in _DISPLAY_COLUMNS:
            continue
        title_col, summary_col = _DISPLAY_COLUMNS[kind]
        if kind == "chapter":
            extra = "s.work_object_id AS extra_a, NULL AS extra_b"
        elif kind == "record":
            extra = "s.template_id AS extra_a, s.template_version AS extra_b"
        else:
            extra = "NULL AS extra_a, NULL AS extra_b"
        sql = (
            "SELECT o.id AS object_id,o.object_type AS object_type,o.scope_id AS scope_id,o.status AS status,"
            "o.version AS version,o.created_at AS created_at,o.updated_at AS updated_at,"
            + title_col + " AS meta_title," + summary_col + " AS meta_summary," + extra +
            " FROM objects o JOIN " + table + " s ON s.object_id=o.id"
        )
        local: list[Any] = []
        if kind == "chapter":
            sql += (" JOIN objects pw ON pw.id=s.work_object_id AND pw.object_type='work' "
                    "AND pw.status='active' AND pw.scope_id=o.scope_id")
        elif kind == "record":
            sql += (" JOIN field_templates ft ON ft.template_id=s.template_id "
                    "AND ft.account_scope_id=? AND ft.group_scope_id=o.scope_id")
            local.append(int(acct))
        sql += " WHERE o.scope_id=? AND o.status='active' AND o.object_type=?"
        local.extend([int(group), kind])
        if pattern is not None:
            # 仅匹配标题与实际展示的短摘要（截断到展示的 120 字），以及当前可读作用域的别名。
            summary_expr = ("substr(replace(replace(replace(COALESCE(" + summary_col + ",''),char(10),' '),"
                            "char(13),' '),char(9),' '),1,120)")
            sql += (" AND (" + title_col + " LIKE ? ESCAPE '\\' OR " + summary_expr +
                    " LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM aliases a WHERE a.target_object_id=o.id "
                    "AND a.scope_id IN (" + marks + ") AND a.alias LIKE ? ESCAPE '\\'))")
            local.extend([pattern, pattern]); local.extend(ids); local.append(pattern)
        parts.append(sql)
        params.extend(local)
    return " UNION ALL ".join(parts), params


def _light_titles(conn, kind_ids: Mapping[int, str]) -> dict[int, str]:
    """批量只取对端对象的标题列（不加载任何子表正文/整份对象）。"""
    grouped: dict[str, list[int]] = {}
    for oid, kind in kind_ids.items():
        grouped.setdefault(str(kind), []).append(int(oid))
    out: dict[int, str] = {}
    for kind, ids in grouped.items():
        table = repo.SUBTYPE_TABLES.get(kind)
        cols = _DISPLAY_COLUMNS.get(kind)
        if table is None or cols is None or not ids:
            continue
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT o.id AS oid," + cols[0] + " AS title FROM objects o JOIN " + table +
            " s ON s.object_id=o.id WHERE o.id IN (" + marks + ")", ids,
        ).fetchall()
        for row in rows:
            oid = int(row["oid"])
            out[oid] = _titles(kind, row["title"], "", oid)[0]
    return out



_LIST_TEXT_COLUMNS = {
    "entity": ("canonical_name", "entity_type", "domain", "summary", "detail"),
    "meme": ("term", "domain", "meaning", "usage_context", "origin_summary"),
    "work": ("title", "work_type", "overview", "worldview_summary"),
    "chapter": ("title", "content", "chapter_summary"),
    "episode": ("topic_title", "summary", "transcript"),
}


def _list_items_from_page(conn, page_rows, acct: int, group: int, readable_ids) -> list[dict[str, Any]]:
    """只为已由 SQLite 分页选出的当前页装配摘要；非 record 项全部走批量只读聚合。"""
    rows = [dict(r) for r in page_rows]
    if not rows:
        return []
    info: dict[int, dict[str, Any]] = {}
    nonrec = [r for r in rows if r["object_type"] != "record"]
    nids = [int(r["object_id"]) for r in nonrec]
    for oid in nids:
        info[oid] = {"counts": {"sources": 0, "aliases": 0, "links": 0, "children": 0},
                     "reasons": [], "any_content": False}
    by_kind: dict[str, list[int]] = {}
    for row in nonrec:
        by_kind.setdefault(row["object_type"], []).append(int(row["object_id"]))
    if nids:
        # 1) 字段截断（只取长度，不取正文）与可见作者。
        for kind, ids in by_kind.items():
            cols = _LIST_TEXT_COLUMNS.get(kind)
            table = repo.SUBTYPE_TABLES.get(kind)
            if not cols or not table:
                continue
            marks = ",".join("?" for _ in ids)
            select = ",".join("length(" + c + ") AS " + c for c in cols)
            for row in conn.execute("SELECT object_id," + select + " FROM " + table +
                                    " WHERE object_id IN (" + marks + ")", ids).fetchall():
                oid = int(row["object_id"])
                for col in cols:
                    length = row[col]
                    if length is not None and int(length) > MAX_FIELD_CHARS:
                        info[oid]["reasons"].append("field_truncated:" + col)
        work_ids = by_kind.get("work", [])
        if work_ids:
            wmarks = ",".join("?" for _ in work_ids)
            authors = conn.execute("SELECT object_id,author_object_id FROM works WHERE object_id IN (" + wmarks + ")",
                                   work_ids).fetchall()
            author_ids = sorted({int(r["author_object_id"]) for r in authors if r["author_object_id"] is not None})
            visible_authors: set[int] = set()
            if author_ids:
                amarks = ",".join("?" for _ in author_ids)
                visible_authors = {int(r[0]) for r in conn.execute(
                    "SELECT o.id FROM objects o JOIN members m ON m.object_id=o.id JOIN group_members gm "
                    "ON gm.member_object_id=o.id AND gm.group_scope_id=? WHERE o.id IN (" + amarks + ") "
                    "AND o.object_type='member' AND o.status='active' AND gm.active=1",
                    [int(group)] + author_ids).fetchall()}
            for r in authors:
                aid = r["author_object_id"]
                if aid is not None and int(aid) not in visible_authors:
                    info[int(r["object_id"])]["reasons"].append("author_reference_restricted")
        mmarks = ",".join("?" for _ in nids)
        # 2) 来源：先按本群可见聚合；原始行数只用于判断是否有隐藏受限来源，不回传数量。
        raw_sources = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT object_id,COUNT(*) FROM object_sources WHERE object_id IN (" + mmarks + ") GROUP BY object_id",
            nids).fetchall()}
        vis_sources = conn.execute(
            "SELECT os.object_id AS oid,COUNT(*) AS total,"
            "MAX(CASE WHEN length(m.content)>? THEN 1 ELSE 0 END) AS any_trunc,"
            "MAX(CASE WHEN length(trim(replace(replace(replace(COALESCE(m.content,''),char(10),' '),"
            "char(13),' '),char(9),' ')))>0 THEN 1 ELSE 0 END) AS any_content "
            "FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid "
            "WHERE os.object_id IN (" + mmarks + ") AND m.group_scope_id=? GROUP BY os.object_id",
            [MAX_SOURCE_CHARS] + nids + [int(group)]).fetchall()
        for r in vis_sources:
            oid = int(r["oid"]); total = int(r["total"] or 0)
            info[oid]["counts"]["sources"] = total
            info[oid]["any_content"] = bool(r["any_content"])
            if raw_sources.get(oid, 0) > total: info[oid]["reasons"].append("restricted_sources_omitted")
            if total > MAX_RELATED_ITEMS: info[oid]["reasons"].append("sources_truncated")
            if int(r["any_trunc"] or 0): info[oid]["reasons"].append("source_content_truncated")
        # 3) 别名：可见作用域聚合 + 原始计数判断隐藏别名。
        raw_aliases = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT target_object_id,COUNT(*) FROM aliases WHERE target_object_id IN (" + mmarks + ") GROUP BY target_object_id",
            nids).fetchall()}
        scope_ids = sorted(int(x) for x in readable_ids)
        smarks = ",".join("?" for _ in scope_ids)
        vis_aliases = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT target_object_id,COUNT(*) FROM aliases WHERE target_object_id IN (" + mmarks +
            ") AND scope_id IN (" + smarks + ") GROUP BY target_object_id", nids + scope_ids).fetchall()}
        for oid in nids:
            total = vis_aliases.get(oid, 0); info[oid]["counts"]["aliases"] = total
            if raw_aliases.get(oid, 0) > total: info[oid]["reasons"].append("restricted_aliases_omitted")
            if total > MAX_RELATED_ITEMS: info[oid]["reasons"].append("aliases_truncated")
        # 4) 关系：先按与 _eligible 同口径的 SQL 判断对端可见性并聚合，再计算隐藏数量标记。
        raw_links: dict[int, int] = {}
        for r in conn.execute(
                "SELECT oid,SUM(c) FROM (SELECT src_object_id AS oid,COUNT(*) AS c FROM links "
                "WHERE src_object_id IN (" + mmarks + ") GROUP BY src_object_id UNION ALL "
                "SELECT dst_object_id AS oid,COUNT(*) AS c FROM links WHERE dst_object_id IN (" + mmarks +
                ") GROUP BY dst_object_id) GROUP BY oid", nids + nids).fetchall():
            raw_links[int(r[0])] = int(r[1])
        elig = _eligible_sql("ot", acct, group)
        vis_links = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT oid,COUNT(*) FROM (SELECT l.src_object_id AS oid FROM links l JOIN objects ot "
            "ON ot.id=l.dst_object_id WHERE l.src_object_id IN (" + mmarks + ") AND " + elig +
            " UNION ALL SELECT l.dst_object_id AS oid FROM links l JOIN objects ot ON ot.id=l.src_object_id "
            "WHERE l.dst_object_id IN (" + mmarks + ") AND " + elig + ") GROUP BY oid", nids + nids).fetchall()}
        for oid in nids:
            total = vis_links.get(oid, 0); info[oid]["counts"]["links"] = total
            if raw_links.get(oid, 0) > total: info[oid]["reasons"].append("restricted_relations_omitted")
            if total > MAX_RELATED_ITEMS: info[oid]["reasons"].append("links_truncated")
        # 5) 作品子项：同群 active chapter 聚合 + 原始 active 计数。
        work_ids = by_kind.get("work", [])
        if work_ids:
            wmarks = ",".join("?" for _ in work_ids)
            for r in conn.execute(
                    "SELECT c.work_object_id AS oid,SUM(CASE WHEN o.status='active' THEN 1 ELSE 0 END) AS raw_active,"
                    "SUM(CASE WHEN o.status='active' AND o.object_type='chapter' AND o.scope_id=? AND c.scope_id=? "
                    "THEN 1 ELSE 0 END) AS visible FROM chapters c JOIN objects o ON o.id=c.object_id "
                    "WHERE c.work_object_id IN (" + wmarks + ") GROUP BY c.work_object_id",
                    [int(group), int(group)] + work_ids).fetchall():
                oid = int(r["oid"]); total = int(r["visible"] or 0)
                info[oid]["counts"]["children"] = total
                if int(r["raw_active"] or 0) > total: info[oid]["reasons"].append("restricted_children_omitted")
                if total > MAX_RELATED_ITEMS: info[oid]["reasons"].append("children_truncated")
    # 合并能力批量计数（与 _merge_peer_exists 同口径）：存在另一个兼容可操作对象时 >1。
    kind_counts: dict[str, int] = {}
    chapter_counts: dict[int, int] = {}
    if nids:
        for r in conn.execute(
                "SELECT object_type,COUNT(*) AS c FROM objects WHERE status='active' AND scope_id=? "
                "AND object_type IN ('entity','meme','work','episode') GROUP BY object_type",(int(group),)).fetchall():
            kind_counts[str(r["object_type"])] = int(r["c"])
        page_parent_ids = sorted({int(row["extra_a"]) for row in nonrec
                                 if row["object_type"] == "chapter" and row.get("extra_a") is not None})
        if page_parent_ids:
            # 仅聚合当前页 chapter 实际需要的父作品集合，不取回全群每部作品的章节数。
            parent_marks = ",".join("?" for _ in page_parent_ids)
            for r in conn.execute(
                    "SELECT c.work_object_id AS pid,COUNT(*) AS c FROM chapters c JOIN objects o ON o.id=c.object_id "
                    "JOIN objects pw ON pw.id=c.work_object_id AND pw.object_type='work' AND pw.status='active' "
                    "AND pw.scope_id=? WHERE o.object_type='chapter' AND o.status='active' AND o.scope_id=? AND c.scope_id=? "
                    "AND c.work_object_id IN (" + parent_marks + ") GROUP BY c.work_object_id",
                    [int(group), int(group), int(group)] + page_parent_ids).fetchall():
                chapter_counts[int(r["pid"])] = int(r["c"])
    built: dict[int, dict[str, Any]] = {}
    for row in rows:
        oid = int(row["object_id"])
        if row["object_type"] == "record":
            core = {key: row[key] for key in ("object_id", "object_type", "scope_id", "status", "version",
                                              "created_at", "updated_at")}
            built[oid] = _build_object(conn, core, acct, group, readable_ids)
    items: list[dict[str, Any]] = []
    for row in rows:
        oid = int(row["object_id"]); kind = row["object_type"]
        if kind == "record":
            full = built[oid]
            items.append({
                "object_id": full["object_id"], "object_type": full["object_type"], "type_label": full["type_label"],
                "version": full["version"], "status": full["status"], "title": full["title"], "subtitle": full["subtitle"],
                "created_at": full["created_at"], "updated_at": full["updated_at"], "selectable": True,
                "reorganizable": dict(full["reorganizable"]), "incomplete": full["incomplete"],
                "incomplete_reasons": list(full["incomplete_reasons"]), "counts": dict(full["counts"]),
            })
            continue
        datum = info[oid]
        reasons = list(dict.fromkeys(datum["reasons"]))
        incomplete = bool(reasons)
        if incomplete:
            merge = split = False
        else:
            if kind in ("entity", "meme", "work", "episode"):
                merge = kind_counts.get(kind, 0) > 1
            elif kind == "chapter":
                merge = chapter_counts.get(int(row.get("extra_a") or 0), 0) > 1
            else:
                merge = False
            split = bool(kind in SELECTABLE_TYPES and datum["any_content"])
        title, subtitle = _titles(kind, row.get("meta_title"), row.get("meta_summary"), oid)
        items.append({
            "object_id": oid, "object_type": kind, "type_label": TYPE_LABELS.get(kind, kind),
            "version": int(row["version"]), "status": str(row["status"]), "title": title, "subtitle": subtitle,
            "created_at": row.get("created_at"), "updated_at": row.get("updated_at"), "selectable": True,
            "reorganizable": {"merge": bool(merge), "split": bool(split)}, "incomplete": incomplete,
            "incomplete_reasons": reasons, "counts": dict(datum["counts"]),
        })
    return items


def list_objects(conn, scope_set, *, account_scope_id=None, group_scope_id=None, query=None,
                 object_type=None, page=1, page_size=DEFAULT_PAGE_SIZE) -> dict[str, Any]:
    """有界分页列出当前群可重组的 active 非成员对象；只做 SELECT。"""
    fresh_scope, acct, group = _authorized(conn, scope_set, account_scope_id, group_scope_id)
    readable_ids = set(int(x) for x in fresh_scope.readable_ids())
    if query is None:
        text = ""
    elif not isinstance(query, str):
        raise rz.ReorgError("query 必须是文本", code="invalid_query", status=400)
    else:
        text = query.strip()
    if len(text) > MAX_QUERY_CHARS:
        raise rz.ReorgError("query 最多 " + str(MAX_QUERY_CHARS) + " 字", code="invalid_query", status=400)
    if object_type is not None and (not isinstance(object_type, str) or object_type not in SELECTABLE_TYPES):
        raise rz.ReorgError("object_type 必须是可重组对象类型之一：" + ", ".join(SELECTABLE_TYPES),
                            code="invalid_object_type", status=400)
    types = (object_type,) if object_type is not None else SELECTABLE_TYPES
    page_no = _bounded_int(page, 1, minimum=1, maximum=None)
    size = _bounded_int(page_size, DEFAULT_PAGE_SIZE, minimum=1, maximum=MAX_PAGE_SIZE)
    # 筛选（含可见别名 EXISTS）、统一排序、总数与分页全部由 SQLite 完成；分页前不读详情。
    union, params = _filtered_union_sql(acct, group, types, text, readable_ids)
    total = int(conn.execute("SELECT COUNT(*) FROM (" + union + ")", params).fetchone()[0] or 0)
    pages = max(1, (total + size - 1) // size)
    start = (page_no - 1) * size
    if start >= total:
        # 已越界页直接空页：不把超出 SQLite int64 的 OFFSET 绑定进查询。
        page_rows = []
    else:
        page_rows = conn.execute(
            "SELECT * FROM (" + union + ") ORDER BY updated_at DESC, object_id DESC LIMIT ? OFFSET ?",
            params + [size, start],
        ).fetchall()
    items = _list_items_from_page(conn, page_rows, acct, group, readable_ids)
    more = start + len(page_rows) < total
    return {
        "ok": True, "account_scope_id": acct, "group_scope_id": group, "items": items,
        "total": total, "page": page_no, "page_size": size, "pages": pages, "more": more,
        "next_page": page_no + 1 if more else None,
        "query": text or None, "object_type": object_type or None,
        "selectable_types": list(SELECTABLE_TYPES),
        "limits": {"max_page_size": MAX_PAGE_SIZE, "max_query_chars": MAX_QUERY_CHARS},
    }


def object_detail(conn, scope_set, object_id, *, account_scope_id=None, group_scope_id=None) -> dict[str, Any]:
    """返回一个当前群可操作对象的白名单详情；越权/归档/成员/非本群统一 404。"""
    fresh_scope, acct, group = _authorized(conn, scope_set, account_scope_id, group_scope_id)
    if type(object_id) is not int or object_id <= 0 or object_id >= 2**63:
        raise rz.ReorgError("object_id 必须是正整数对象编号", code="invalid_object_id", status=400)
    core = _core_row(conn, object_id)
    if core is None or not _eligible(conn, core, acct, group):
        raise rz.ReorgError("对象不存在或不在当前群可重组范围。", code="not_found", status=404)
    readable_ids = set(int(x) for x in fresh_scope.readable_ids())
    return {"ok": True, "account_scope_id": acct, "group_scope_id": group,
            "object": _build_object(conn, core, acct, group, readable_ids)}


# ---------------------------------------------------------------- detail building

def _visible_member(conn, member_id: int, group: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT o.version,m.display_name,gm.group_nickname FROM objects o "
        "JOIN members m ON m.object_id=o.id JOIN group_members gm "
        "ON gm.member_object_id=o.id AND gm.group_scope_id=? "
        "WHERE o.id=? AND o.object_type='member' AND o.status='active' AND gm.active=1",
        (int(group), int(member_id)),
    ).fetchone()
    if row is None:
        return None
    return {"object_id": int(member_id), "display_name": str(row["group_nickname"] or row["display_name"]),
            "version": int(row["version"])}


def _ref_target_state(conn, spec: Mapping[str, Any], raw: Any, readable_ids, acct, group) -> tuple[int | None, str]:
    """按字段约束校验一个 object_ref 标量；返回 (cleaned_id, ok|restricted|invalid)。"""
    kinds = list((spec.get("constraints") or {}).get("kinds") or [])
    version_hint = None
    if isinstance(raw, Mapping):
        if set(raw) - {"object_id", "version"} or "object_id" not in raw:
            return None, "invalid"
        if "version" in raw:
            hint = raw["version"]
            if type(hint) is not int or hint < 1:
                return None, "invalid"
            version_hint = int(hint)
        oid = raw.get("object_id")
    else:
        oid = raw
    if type(oid) is not int or oid <= 0 or oid >= 2**63:
        return None, "invalid"
    row = conn.execute(
        "SELECT object_type,scope_id,status,version,created_at,updated_at FROM objects WHERE id=?", (int(oid),),
    ).fetchone()
    if row is None or str(row["status"]) != "active":
        return None, "restricted"
    if int(row["scope_id"]) not in readable_ids:
        return None, "restricted"
    if version_hint is not None and int(row["version"]) != version_hint:
        return None, "invalid"
    kind = str(row["object_type"])
    if kinds and kind not in kinds:
        return None, "restricted"
    # 记录引用必须同时是当前账号/群可操作对象：同群他账号模板的 record、失效父作品的 chapter 都受限。
    if kind in ("record", "chapter"):
        if acct is None or group is None:
            return None, "restricted"
        core = {"object_id": int(oid), "object_type": kind, "scope_id": int(row["scope_id"]),
                "status": str(row["status"]), "version": int(row["version"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}
        if not _eligible(conn, core, int(acct), int(group)):
            return None, "restricted"
    return int(oid), "ok"


def _filter_record_ref(conn, spec: Mapping[str, Any], value: Any, readable_ids, acct, group) -> tuple[Any, str]:
    """按字段类型/约束过滤 object_ref 标量或 list(item_type=object_ref)。

    返回 (安全值, ok|restricted|invalid)。任一受限/损坏项都令整项为 None，绝不回传原始
    ID、值或列表长度；调用方标 incomplete 并禁用操作。
    """
    ftype = str(spec.get("type") or "")
    constraints = spec.get("constraints") if isinstance(spec.get("constraints"), Mapping) else {}
    if ftype == "object_ref":
        return _ref_target_state(conn, spec, value, readable_ids, acct, group)
    if ftype != "list" or constraints.get("item_type") != "object_ref":
        return None, "invalid"
    if not isinstance(value, list):
        return None, "invalid"
    max_items = constraints.get("max_items")
    if type(max_items) is not int or max_items < 0 or len(value) > max_items:
        return None, "invalid"
    cleaned: list[int] = []
    restricted = invalid = False
    for raw in value:
        oid, state = _ref_target_state(conn, spec, raw, readable_ids, acct, group)
        if state == "ok":
            cleaned.append(oid)
        elif state == "restricted":
            restricted = True
        else:
            invalid = True
    if invalid:
        return None, "invalid"
    if restricted:
        return None, "restricted"
    return cleaned, "ok"


def _sources_for(conn, oid: int, group: int):
    raw_total = int(conn.execute("SELECT COUNT(*) FROM object_sources WHERE object_id=?", (oid,)).fetchone()[0])
    total = int(conn.execute(
        "SELECT COUNT(*) FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid "
        "WHERE os.object_id=? AND m.group_scope_id=?", (oid, int(group)),
    ).fetchone()[0])
    rows = conn.execute(
        "SELECT os.msg_uid,os.source_role,os.source_order,m.ts_ms,m.sender_name,m.msg_type,m.content "
        "FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid "
        "WHERE os.object_id=? AND m.group_scope_id=? "
        "ORDER BY os.source_order,os.msg_uid,os.source_role LIMIT ?",
        (oid, int(group), MAX_RELATED_ITEMS),
    ).fetchall()
    items, any_truncated = [], False
    for row in rows:
        content = str(row["content"] or "")
        truncated = len(content) > MAX_SOURCE_CHARS
        any_truncated = any_truncated or truncated
        items.append({
            "msg_uid": str(row["msg_uid"]), "source_role": str(row["source_role"]),
            "source_order": int(row["source_order"] or 0), "ts_ms": int(row["ts_ms"]),
            "sender_name": str(row["sender_name"] or ""), "msg_type": str(row["msg_type"] or ""),
            "content": content[:MAX_SOURCE_CHARS] if truncated else content,
            "content_length": len(content), "content_truncated": bool(truncated),
        })
    return items, total, total > MAX_RELATED_ITEMS, raw_total, any_truncated


def _aliases_for(conn, oid: int, group: int, uid: int, account: int, readable_ids):
    ids = sorted(int(x) for x in readable_ids)
    marks = ",".join("?" for _ in ids)
    raw_total = int(conn.execute("SELECT COUNT(*) FROM aliases WHERE target_object_id=?", (oid,)).fetchone()[0])
    total = int(conn.execute(
        "SELECT COUNT(*) FROM aliases WHERE target_object_id=? AND scope_id IN (" + marks + ")",
        [oid] + ids,
    ).fetchone()[0])
    rows = conn.execute(
        "SELECT a.id AS alias_id,a.alias,a.scope_id,a.match_mode,a.version,sc.scope_type "
        "FROM aliases a LEFT JOIN scopes sc ON sc.id=a.scope_id "
        "WHERE a.target_object_id=? AND a.scope_id IN (" + marks + ") ORDER BY a.id LIMIT ?",
        [oid] + ids + [MAX_RELATED_ITEMS],
    ).fetchall()
    labels = {int(group): "本群", int(account): "本账号", int(uid): "Global"}
    items = []
    for row in rows:
        sid = int(row["scope_id"])
        items.append({
            "alias_id": int(row["alias_id"]), "alias": str(row["alias"]), "scope_id": sid,
            "scope_type": str(row["scope_type"] or ""), "scope_label": labels.get(sid, str(row["scope_type"] or "")),
            "match_mode": str(row["match_mode"]), "version": int(row["version"]),
        })
    return items, total, total > MAX_RELATED_ITEMS, raw_total


def _links_for(conn, oid: int, acct: int, group: int):
    raw_total = int(conn.execute(
        "SELECT COUNT(*) FROM links WHERE src_object_id=? OR dst_object_id=?", (oid, oid),
    ).fetchone()[0])
    elig = _eligible_sql("ot", acct, group)
    join = (" FROM links l JOIN objects ot ON ot.id = CASE WHEN l.src_object_id=? THEN l.dst_object_id "
            "ELSE l.src_object_id END WHERE (l.src_object_id=? OR l.dst_object_id=?) AND ot.id<>? AND " + elig)
    # 先在数据库中按可见性/权限筛选并算可见计数，再由数据库截断至最多 200 条，最后才装配。
    visible_total = int(conn.execute("SELECT COUNT(*)" + join, (oid, oid, oid, oid)).fetchone()[0] or 0)
    if visible_total <= 0:
        return [], 0, False, raw_total
    rows = conn.execute(
        "SELECT l.id AS link_id,l.src_object_id,l.relation,l.dst_object_id,l.note,l.confidence,"
        "ot.id AS other_id,ot.object_type AS other_type,ot.version AS other_version" + join +
        " ORDER BY l.id LIMIT ?", (oid, oid, oid, oid, MAX_RELATED_ITEMS),
    ).fetchall()
    light_titles = _light_titles(conn, {int(r["other_id"]): str(r["other_type"]) for r in rows})
    visible = []
    for row in rows:
        other_id = int(row["other_id"])
        other_kind = str(row["other_type"])
        decoded = relation_changes.parse_note(row["note"])
        visible.append({
            "link_id": int(row["link_id"]),
            "direction": "out" if int(row["src_object_id"]) == int(oid) else "in",
            "relation": str(row["relation"]), "other_object_id": other_id,
            "other_object_type": other_kind, "other_type_label": TYPE_LABELS.get(other_kind, other_kind),
            "other_title": light_titles.get(other_id) or (TYPE_LABELS.get(other_kind, other_kind) + " #" + str(other_id)),
            "other_version": int(row["other_version"]),
            "note": decoded["note"], "confidence": float(row["confidence"]),
            **({"predicate": decoded["predicate"]} if decoded["predicate"] else {}),
        })
    return visible, visible_total, visible_total > MAX_RELATED_ITEMS, raw_total





def _children_for(conn, oid: int, group: int, kind: str):
    if kind != "work":
        return [], 0, False, 0
    raw_total = int(conn.execute(
        "SELECT COUNT(*) FROM chapters c JOIN objects o ON o.id=c.object_id "
        "WHERE c.work_object_id=? AND o.status='active'", (oid,),
    ).fetchone()[0])
    total = int(conn.execute(
        "SELECT COUNT(*) FROM chapters c JOIN objects o ON o.id=c.object_id "
        "WHERE c.work_object_id=? AND c.scope_id=? AND o.object_type='chapter' AND o.status='active' AND o.scope_id=?",
        (oid, int(group), int(group)),
    ).fetchone()[0])
    rows = conn.execute(
        "SELECT c.object_id,c.order_no,c.title,c.chapter_summary,c.char_count,o.version "
        "FROM chapters c JOIN objects o ON o.id=c.object_id "
        "WHERE c.work_object_id=? AND c.scope_id=? AND o.object_type='chapter' AND o.status='active' AND o.scope_id=? "
        "ORDER BY c.order_no,c.object_id LIMIT ?",
        (oid, int(group), int(group), MAX_RELATED_ITEMS),
    ).fetchall()
    items = []
    for row in rows:
        title = str(row["title"] or "").strip() or ("章节 #" + str(int(row["object_id"])))
        items.append({
            "object_id": int(row["object_id"]), "object_type": "chapter", "type_label": TYPE_LABELS["chapter"],
            "version": int(row["version"]), "title": title, "order_no": float(row["order_no"] or 0),
            "chapter_summary": str(row["chapter_summary"] or ""), "char_count": int(row["char_count"] or 0),
        })
    return items, total, total > MAX_RELATED_ITEMS, raw_total


def _title_from_fields(kind: str, fields: Mapping[str, Any], oid: int) -> tuple[str, str]:
    if kind == "entity":
        return _titles(kind, fields.get("canonical_name"), fields.get("summary"), oid)
    if kind == "meme":
        return _titles(kind, fields.get("term"), fields.get("meaning"), oid)
    if kind == "work":
        return _titles(kind, fields.get("title"), fields.get("overview"), oid)
    if kind == "chapter":
        return _titles(kind, fields.get("title"), fields.get("chapter_summary"), oid)
    if kind == "episode":
        return _titles(kind, fields.get("topic_title"), fields.get("summary"), oid)
    if kind == "record":
        return _titles(kind, fields.get("title"), fields.get("summary"), oid)
    return _titles(kind, "", "", oid)


_WORK_FIELDS = ("title", "work_type", "author_object_id", "overview", "worldview_summary")
_CHAPTER_FIELDS = ("work_object_id", "order_no", "title", "content", "chapter_summary", "char_count")
_EPISODE_FIELDS = ("start_ts_ms", "end_ts_ms", "topic_title", "summary", "transcript")
_PLAIN_FIELDS = {
    "entity": ("canonical_name", "entity_type", "domain", "summary", "detail"),
    "meme": ("term", "domain", "meaning", "usage_context", "origin_summary"),
}


def _merge_peer_exists(conn, kind: str, fields: Mapping[str, Any], oid: int, acct: int, group: int) -> bool:
    """按引擎合并约束判断是否存在另一个兼容、当前账号群可操作的同类型对象。"""
    if kind not in SELECTABLE_TYPES or kind == "member":
        return False
    if kind in ("entity", "meme", "work", "episode"):
        table = repo.SUBTYPE_TABLES[kind]
        row = conn.execute(
            "SELECT 1 FROM objects o JOIN " + table + " s ON s.object_id=o.id "
            "WHERE o.object_type=? AND o.status='active' AND o.scope_id=? AND o.id<>? LIMIT 1",
            (kind, int(group), int(oid)),
        ).fetchone()
        return row is not None
    if kind == "chapter":
        parent = fields.get("work_object_id")
        row = conn.execute(
            "SELECT 1 FROM chapters c JOIN objects o ON o.id=c.object_id "
            "WHERE c.work_object_id=? AND o.object_type='chapter' AND o.status='active' AND o.scope_id=? AND o.id<>? LIMIT 1",
            (parent, int(group), int(oid)),
        ).fetchone()
        return row is not None
    if kind == "record":
        row = conn.execute(
            "SELECT 1 FROM records r JOIN objects o ON o.id=r.object_id "
            "JOIN field_templates ft ON ft.template_id=r.template_id AND ft.account_scope_id=? AND ft.group_scope_id=o.scope_id "
            "WHERE o.object_type='record' AND o.status='active' AND o.scope_id=? AND o.id<>? "
            "AND r.template_id=? AND r.template_version=? LIMIT 1",
            (int(acct), int(group), int(oid), fields.get("template_id"), fields.get("template_version")),
        ).fetchone()
        return row is not None
    return False


def _build_object(conn, core: Mapping[str, Any], acct: int, group: int, readable_ids) -> dict[str, Any]:
    oid, kind = int(core["object_id"]), str(core["object_type"])
    snap = rz._load_snapshot(conn, oid) or {"fields": {}}
    raw = snap.get("fields") or {}
    reasons: list[str] = []
    fields: dict[str, Any] = {}
    items: list[dict[str, Any]] = []

    def note(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    def add_field(name: str, value: Any, *, label=None, field_kind=None, immutable=None) -> None:
        shown = value
        truncated = False
        length = len(value) if isinstance(value, str) else None
        if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
            shown = value[:MAX_FIELD_CHARS]
            truncated = True
            note("field_truncated:" + name)
        fields[name] = shown
        item = {"name": name, "label": label or FIELD_LABELS.get(name, name), "value": shown,
                "kind": field_kind or FIELD_KINDS.get(name, "text"),
                "immutable": bool(name in repo.IMMUTABLE_COLUMNS if immutable is None else immutable)}
        if length is not None:
            item["length"] = length
        if truncated:
            item["truncated"] = True
        items.append(item)

    author_out = None
    template_out = None
    values_out = None
    value_items_out = None
    if kind in _PLAIN_FIELDS:
        for name in _PLAIN_FIELDS[kind]:
            add_field(name, raw.get(name, ""))
    elif kind == "work":
        for name in _WORK_FIELDS:
            if name == "author_object_id":
                raw_author = raw.get(name)
                if raw_author is not None:
                    author = _visible_member(conn, int(raw_author), group)
                    if author is None:
                        note("author_reference_restricted")
                    else:
                        add_field(name, int(raw_author), field_kind="ref", immutable=False)
                        author_out = author
                continue
            add_field(name, raw.get(name, ""))
    elif kind == "chapter":
        for name in _CHAPTER_FIELDS:
            add_field(name, raw.get(name)) if name not in ("order_no", "char_count", "work_object_id") else add_field(name, raw.get(name), immutable=(name == "work_object_id"))
    elif kind == "episode":
        for name in _EPISODE_FIELDS:
            add_field(name, raw.get(name, ""))
    elif kind == "record":
        tid, tver = int(raw.get("template_id")), int(raw.get("template_version"))
        template_out = {"template_id": tid, "template_version": tver}
        add_field("template_id", tid, label=FIELD_LABELS["template_id"], field_kind="integer", immutable=True)
        add_field("template_version", tver, label=FIELD_LABELS["template_version"], field_kind="integer", immutable=True)
        add_field("title", raw.get("title", ""), label=FIELD_LABELS["title"], immutable=False)
        add_field("summary", raw.get("summary", ""), label=FIELD_LABELS["summary"], immutable=False)
        definition_row = conn.execute(
            "SELECT v.definition_json FROM field_template_versions v WHERE v.template_id=? AND v.version=?",
            (tid, tver),
        ).fetchone()
        definition_text = definition_row["definition_json"] if definition_row is not None else ""
        try:
            definition = json.loads(definition_text) if isinstance(definition_text, (str, bytes, bytearray)) else definition_text
        except (TypeError, ValueError):
            definition = None
        specs = definition.get("fields") if isinstance(definition, dict) else None
        if not isinstance(specs, list):
            note("record_template_unreadable")
            specs = []
        raw_values_text = raw.get("values_json")
        try:
            raw_values = json.loads(raw_values_text) if isinstance(raw_values_text, (str, bytes, bytearray)) else raw_values_text
        except (TypeError, ValueError):
            raw_values = None
        if not isinstance(raw_values, dict):
            note("record_values_invalid")
            raw_values = {}
        values_out, value_items_out = {}, []
        valid_specs: list[dict[str, Any]] = []
        for spec in specs:
            if (not isinstance(spec, dict) or not isinstance(spec.get("name"), str) or not spec.get("name")
                    or not isinstance(spec.get("type"), str) or not spec.get("type")):
                note("record_template_structure_unrecognized")
                continue
            valid_specs.append(spec)
        known_names = {spec["name"] for spec in valid_specs}
        if any(not isinstance(key, str) or key not in known_names for key in raw_values):
            note("record_values_unrecognized_fields")
        for spec in valid_specs:
            name = spec["name"]
            ftype = spec["type"]
            label = str(spec.get("label") or FIELD_LABELS.get(name, name))
            if name not in raw_values:
                if spec.get("required"):
                    note("record_values_missing_required")
                continue
            value = raw_values[name]
            if ftype == "object_ref":
                cleaned, state = _filter_record_ref(conn, spec, value, readable_ids, acct, group)
                if state == "restricted":
                    note("record_reference_restricted")
                    values_out[name] = None
                    value_items_out.append({"name": name, "label": label, "value": None,
                                             "kind": "object_ref", "restricted": True})
                elif state != "ok":
                    note("record_value_invalid:" + name)
                    values_out[name] = None
                    value_items_out.append({"name": name, "label": label, "value": None,
                                             "kind": "object_ref", "invalid": True})
                else:
                    values_out[name] = cleaned
                    value_items_out.append({"name": name, "label": label, "value": cleaned, "kind": "object_ref"})
                continue
            if ftype == "list":
                constraints = spec.get("constraints") if isinstance(spec.get("constraints"), Mapping) else {}
                item_type = constraints.get("item_type")
                max_items = constraints.get("max_items")
                valid_shape = (isinstance(value, list) and item_type in ("text", "number", "boolean", "datetime", "enum", "object_ref")
                               and type(max_items) is int and max_items >= 0 and len(value) <= max_items)
                if not valid_shape:
                    note("record_value_invalid:" + name)
                    values_out[name] = None
                    value_items_out.append({"name": name, "label": label, "value": None,
                                             "kind": "list", "invalid": True})
                    continue
                if item_type == "object_ref":
                    cleaned, state = _filter_record_ref(conn, spec, value, readable_ids, acct, group)
                    if state == "restricted":
                        note("record_reference_restricted")
                        values_out[name] = None
                        value_items_out.append({"name": name, "label": label, "value": None,
                                                 "kind": "list", "restricted": True})
                    elif state != "ok":
                        note("record_value_invalid:" + name)
                        values_out[name] = None
                        value_items_out.append({"name": name, "label": label, "value": None,
                                                 "kind": "list", "invalid": True})
                    else:
                        values_out[name] = cleaned
                        value_items_out.append({"name": name, "label": label, "value": cleaned,
                                                 "kind": "list", "length": len(cleaned)})
                    continue
                item_spec = {"type": item_type, "required": False,
                             "constraints": {k: v for k, v in constraints.items() if k not in ("item_type", "max_items")}}
                cleaned_items, invalid = [], False
                for item in value:
                    try:
                        cleaned_items.append(records_mod._clean_scalar(
                            conn, item_spec, item, field=name, scope_id=int(group),
                            account_scope_id=int(acct), check_refs=False))
                    except Exception:
                        invalid = True
                        break
                if invalid:
                    note("record_value_invalid:" + name)
                    values_out[name] = None
                    value_items_out.append({"name": name, "label": label, "value": None,
                                             "kind": "list", "invalid": True})
                else:
                    values_out[name] = cleaned_items
                    value_items_out.append({"name": name, "label": label, "value": cleaned_items,
                                             "kind": "list", "length": len(cleaned_items)})
                continue
            try:
                cleaned = records_mod._clean_scalar(
                    conn, spec, value, field=name, scope_id=int(group),
                    account_scope_id=int(acct), check_refs=False)
            except Exception:
                note("record_value_invalid:" + name)
                values_out[name] = None
                value_items_out.append({"name": name, "label": label, "value": None,
                                         "kind": ftype, "invalid": True})
                continue
            entry = {"name": name, "label": label, "value": cleaned, "kind": ftype}
            if isinstance(cleaned, str):
                entry["length"] = len(cleaned)
                if len(cleaned) > MAX_FIELD_CHARS:
                    cleaned = cleaned[:MAX_FIELD_CHARS]
                    entry["value"] = cleaned
                    entry["truncated"] = True
                    note("field_truncated:values." + name)
            values_out[name] = cleaned
            value_items_out.append(entry)

    title, subtitle = _title_from_fields(kind, raw, oid)
    sources, src_total, src_trunc, src_raw, any_src_trunc = _sources_for(conn, oid, group)
    if src_raw > src_total:
        note("restricted_sources_omitted")
    if src_trunc:
        note("sources_truncated")
    if any_src_trunc:
        note("source_content_truncated")
    # 可读集合固定为 {global, account, group}；用实际 scope id 取标签。
    uid = None
    labels_ids = sorted(int(x) for x in readable_ids)
    for candidate in labels_ids:
        row = conn.execute("SELECT scope_type FROM scopes WHERE id=?", (candidate,)).fetchone()
        if row is not None and str(row["scope_type"]) == "global":
            uid = candidate
            break
    if uid is None:
        uid = min(labels_ids)
    aliases, alias_total, alias_trunc, alias_raw = _aliases_for(conn, oid, group, uid, acct, readable_ids)
    if alias_raw > alias_total:
        note("restricted_aliases_omitted")
    if alias_trunc:
        note("aliases_truncated")
    links, link_total, link_trunc, link_raw = _links_for(conn, oid, acct, group)
    if link_raw > link_total:
        note("restricted_relations_omitted")
    if link_trunc:
        note("links_truncated")
    children, child_total, child_trunc, child_raw = _children_for(conn, oid, group, kind)
    if child_raw > child_total:
        note("restricted_children_omitted")
    if child_trunc:
        note("children_truncated")
    parent = None
    if kind == "chapter":
        pcore = _core_row(conn, int(raw.get("work_object_id") or 0))
        if pcore is not None and _eligible(conn, pcore, acct, group):
            psnap = rz._load_snapshot(conn, int(pcore["object_id"])) or {"fields": {}}
            ptitle, _psub = _title_from_fields("work", psnap.get("fields") or {}, int(pcore["object_id"]))
            parent = {"object_id": int(pcore["object_id"]), "object_type": "work",
                      "type_label": TYPE_LABELS["work"], "version": int(pcore["version"]), "title": ptitle}
    incomplete = bool(reasons)
    if incomplete:
        merge_ok = split_ok = False
        blocked = ["merge", "split"]
    else:
        merge_ok = _merge_peer_exists(conn, kind, raw, oid, acct, group)
        has_source = any(str(s.get("content") or "").strip() and not s.get("content_truncated") for s in sources)
        try:
            rz._spec(kind)
            spec_ok = kind != "member"
        except Exception:
            spec_ok = False
        split_ok = bool(spec_ok and has_source)
        blocked = []
    out: dict[str, Any] = {
        "object_id": oid, "object_type": kind, "type_label": TYPE_LABELS.get(kind, kind),
        "status": str(core["status"]), "version": int(core["version"]), "scope_id": int(core["scope_id"]),
        "created_at": core.get("created_at"), "updated_at": core.get("updated_at"),
        "title": title, "subtitle": subtitle, "selectable": True,
        "fields": fields, "field_items": items,
        "sources": sources, "aliases": aliases, "links": links,
        "children": children[:MAX_RELATED_ITEMS], "parent": parent,
        "counts": {"sources": src_total, "aliases": alias_total, "links": link_total, "children": child_total},
        "truncated": {"sources": bool(src_trunc), "aliases": bool(alias_trunc),
                      "links": bool(link_trunc), "children": bool(child_trunc)},
        "incomplete": incomplete, "incomplete_reasons": list(reasons),
        "blocked_operations": blocked, "reorganizable": {"merge": bool(merge_ok), "split": bool(split_ok)},
    }
    if kind == "work":
        out["author"] = author_out
    if kind == "record":
        out["template"] = template_out
        out["values"] = values_out if values_out is not None else {}
        out["value_items"] = value_items_out if value_items_out is not None else []
    return out


__all__ = ["list_objects", "object_detail", "selector_options", "SELECTABLE_TYPES", "TYPE_LABELS",
           "DEFAULT_PAGE_SIZE", "MAX_PAGE_SIZE", "MAX_QUERY_CHARS", "MAX_FIELD_CHARS", "MAX_SOURCE_CHARS",
           "MAX_RELATED_ITEMS"]
