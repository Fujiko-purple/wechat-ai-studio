"""search.index_integrity · index.db 派生索引完整性巡检（M0 四个 check_* 的最后一个）。

状态：M0 实现（缺口 G7 收口）。

职责：
- 只读巡检 index.db：元数据必备键、向量维度一致性、FTS5 外部内容表是否与内容表漂移、
  切片 token_count 与 tokenized_text 是否自洽、派生行是否指向已不存在的权威行（孤儿）
- 与 world.db 交叉检查时只读 world（派生索引永远不得反写权威）

不做：
- 不修复、不重建、不删行（修由 tools/rebuild_index.py 与 syncer 重放负责）
- 不复刻 check_outbox_cursor_integrity 的 C1–C6（游标健康度那边已经管了，这里只做索引自身一致性）

契约：docs/contracts/database-schema.md §3；母文档 §6、§7.3；ADR-005
"""
from __future__ import annotations

from typing import Any

from ..storage.schema_index import FTS_TABLES, INDEX_META_DEFAULTS, INDEX_SCHEMA_VERSION, meta as read_meta

#: 与 FTS5 外部内容表配套的内容表（虚表名 -> 内容表名）。
FTS_CONTENT_TABLES: dict[str, str] = {
    "fts_chunks": "chunks",
    "fts_messages": "message_docs",
    "fts_episodes": "episode_docs",
}

#: 派生行的父表归属：chunks.parent_type -> world.db 里应存在的表。
PARENT_SOURCES: dict[str, str] = {
    "object": "objects",
    "message": "messages",
    "episode": "episodes",
}


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')", (name,)
    ).fetchone()
    return row is not None


def _count(conn, table: str) -> int:
    if not _table_exists(conn, table):
        return 0
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _fts_integrity(index, table: str) -> str | None:
    """跑 FTS5 自带的 integrity-check；返回错误文本，None 表示通过。

    外部内容表必须用**带 rank 参数**的形式（``integrity-check``, 1）才会真的去读内容表比对；
    不带参数只验 FTS 内部结构，内容表被绕过写入也查不出来（实测 3.45.3 如此）。
    """
    if not _table_exists(index, table):
        return f"{table} 不存在"
    try:
        index.execute(f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)")
    except Exception as exc:  # FTS5 用异常报漂移
        message = str(exc)
        # integrity-check 走的是虚表插入，只读连接上必然失败；这不是索引坏了
        if "readonly" in message.lower() or "read-only" in message.lower():
            return "READONLY"
        return f"{table} 与内容表漂移：{message}"
    return None


def _orphan_keys(world, index, parent_type: str, source_table: str, limit: int) -> list[str]:
    """派生行的 parent_id 在权威库里找不到 -> 孤儿（C4 同类问题）。"""
    if not _table_exists(index, "chunks") or not _table_exists(world, source_table):
        return []
    rows = index.execute(
        "SELECT DISTINCT parent_id FROM chunks WHERE parent_type = ? LIMIT ?",
        (parent_type, limit),
    ).fetchall()
    if not rows:
        return []
    keys = [str(r[0]) for r in rows]
    placeholders = ",".join("?" for _ in keys)
    id_col = "id" if source_table != "messages" else "msg_uid"
    found = {
        str(r[0])
        for r in world.execute(
            f"SELECT {id_col} FROM {source_table} WHERE {id_col} IN ({placeholders})", keys
        ).fetchall()
    }
    return [k for k in keys if k not in found]


def check_index_integrity(
    index,
    world=None,
    *,
    expected_dimension: int | None = None,
    orphan_sample_limit: int = 50,
) -> dict[str, Any]:
    """巡检 index.db；返回 {ok, errors, warnings, stats}。

    ``world`` 可省略：省略时只做索引内部自洽检查，跨库孤儿检查会标为跳过。
    """
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {}

    # ---- 1. 元数据与版本 -------------------------------------------------
    meta = read_meta(index)
    missing = [k for k in INDEX_META_DEFAULTS if k not in meta]
    if missing:
        errors.append(f"index_meta 缺少必备键：{sorted(missing)}")
    version = meta.get("schema_version", "")
    if str(version) != str(INDEX_SCHEMA_VERSION):
        errors.append(f"index_meta.schema_version={version!r} 与代码版本 {INDEX_SCHEMA_VERSION} 不一致")

    configured_dim = str(meta.get("vector_dimension") or "").strip()
    if configured_dim and not configured_dim.isdigit():
        errors.append(f"index_meta.vector_dimension 不是整数：{configured_dim!r}")
    dim_from_meta = int(configured_dim) if configured_dim.isdigit() else None

    # ---- 2. 向量维度与长度 -----------------------------------------------
    if _table_exists(index, "embeddings"):
        dims = [r[0] for r in index.execute("SELECT DISTINCT dimension FROM embeddings").fetchall()]
        stats["embedding_dimensions"] = dims
        if len(dims) > 1:
            errors.append(f"embeddings 里出现多个维度：{dims}（同一索引只允许一个模型一维）")
        for dim in dims:
            bad = index.execute(
                "SELECT COUNT(*) FROM embeddings WHERE dimension = ? AND length(vector_data) <> dimension * 4",
                (dim,),
            ).fetchone()[0]
            if bad:
                errors.append(f"有 {bad} 条向量长度不等于 dimension*4（dimension={dim}）")
            if dim_from_meta is not None and int(dim) != dim_from_meta:
                errors.append(f"向量实际维度 {dim} 与 index_meta.vector_dimension={dim_from_meta} 不一致")
        if expected_dimension is not None:
            for dim in dims:
                if int(dim) != int(expected_dimension):
                    errors.append(
                        f"向量维度 {dim} 与期望 {expected_dimension} 不一致（换模型必须重建索引）"
                    )

    # ---- 3. FTS5 外部内容表是否漂移 ---------------------------------------
    for fts_table in FTS_TABLES:
        problem = _fts_integrity(index, fts_table)
        if problem == "READONLY":
            warnings.append(f"{fts_table} 跳过漂移检查：连接是只读的（FTS5 校验需要可写连接）")
        elif problem:
            errors.append(problem)

    # ---- 4. 切片自洽：token_count 必须与 tokenized_text 的 token 数一致 ----
    if _table_exists(index, "chunks"):
        mismatched = 0
        samples: list[str] = []
        for row in index.execute("SELECT chunk_id, token_count, tokenized_text FROM chunks"):
            expected = len(str(row[2]).split())
            if int(row[1]) != expected:
                mismatched += 1
                if len(samples) < 5:
                    samples.append(f"chunk_id={row[0]} 声明 {row[1]} 实际 {expected}")
        if mismatched:
            warnings.append(f"{mismatched} 条切片的 token_count 与 tokenized_text 不一致：{samples}")

    # ---- 5. 跨库孤儿 ------------------------------------------------------
    if world is None:
        warnings.append("未提供 world 连接，跳过跨库孤儿检查")
    else:
        for parent_type, source_table in PARENT_SOURCES.items():
            orphans = _orphan_keys(world, index, parent_type, source_table, orphan_sample_limit)
            if orphans:
                errors.append(
                    f"chunks(parent_type={parent_type!r}) 有 {len(orphans)} 个父行在 world.{source_table} 中不存在："
                    f" {orphans[:5]}"
                )

        # 文档表的键名在两边可能不同（episode_docs.episode_object_id vs episodes.object_id）
        for doc_table, source_table, index_col, world_col in (
            ("message_docs", "messages", "msg_uid", "msg_uid"),
            ("episode_docs", "episodes", "episode_object_id", "object_id"),
        ):
            if not _table_exists(index, doc_table) or not _table_exists(world, source_table):
                continue
            rows = index.execute(
                f"SELECT {index_col} FROM {doc_table} LIMIT ?", (orphan_sample_limit,)
            ).fetchall()
            keys = [str(r[0]) for r in rows]
            if not keys:
                continue
            placeholders = ",".join("?" for _ in keys)
            found = {
                str(r[0])
                for r in world.execute(
                    f"SELECT {world_col} FROM {source_table} WHERE {world_col} IN ({placeholders})", keys
                ).fetchall()
            }
            gone = [k for k in keys if k not in found]
            if gone:
                errors.append(f"{doc_table} 有 {len(gone)} 行在 world.{source_table} 中不存在：{gone[:5]}")

    # ---- 6. 规模统计（便于确认「索引到底有没有东西」）---------------------
    for table in ("chunks", "message_docs", "episode_docs", "embeddings"):
        stats[table] = _count(index, table)
    stats["meta"] = {k: meta.get(k, "") for k in INDEX_META_DEFAULTS}

    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}


def object_versions(world, index, scopes=None):
    """Cheap read-only coverage. Counts objects, not chunks or outbox events.

    This is not a body/content check. Only the offline verifier may certify
    that two versions have identical derived content.
    """
    from ..ontology import repo
    from . import indexer

    allowed = set(scopes) if scopes is not None else None
    active = {
        str(oid): (sid, version)
        for oid, sid, version in world.execute("SELECT id,scope_id,version FROM objects WHERE status='active'")
        if allowed is None or sid in allowed
    }
    indexed = {}
    for oid, sid, version in index.execute(
        "SELECT DISTINCT parent_id,scope_id,source_version FROM chunks WHERE parent_type='object'"
    ):
        if allowed is None or sid in allowed:
            indexed.setdefault(oid, set()).add((sid, version))
    current = outdated = missing = no_body = 0
    for oid, expected in active.items():
        if oid in indexed:
            if indexed[oid] == {expected}:
                current += 1
            else:
                outdated += 1
        else:
            obj = repo.get_object(world, int(oid))
            if not obj or indexer.compose_object_text(obj["object_type"], obj)[1]:
                missing += 1
            else:
                no_body += 1
    extra = len(indexed.keys() - active.keys())
    return dict(active=len(active), current=current, outdated=outdated, missing=missing,
                no_body=no_body, extra=extra, issues=outdated + missing + extra)


def format_report(report: dict[str, Any]) -> str:
    """给 CLI 与日志用的可读文本。"""
    lines = ["index integrity: " + ("OK" if report["ok"] else "FAIL")]
    for key, value in report.get("stats", {}).items():
        if isinstance(value, dict):
            lines.append(f"  {key}: " + ", ".join(f"{k}={v}" for k, v in value.items() if v != ""))
        else:
            lines.append(f"  {key}: {value}")
    for err in report.get("errors", ()):
        lines.append(f"  ERROR {err}")
    for warn in report.get("warnings", ()):
        lines.append(f"  WARN  {warn}")
    return "\n".join(lines)
