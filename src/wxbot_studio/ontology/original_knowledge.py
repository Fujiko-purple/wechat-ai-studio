"""Scoped, read-only access to immutable legacy knowledge originals (ADR-031)."""

from ..storage import worklog

SYSTEM = "wxbot_v3"


class OriginalError(ValueError):
    pass


def _scope(scope_ids):
    ids = tuple(scope_ids)
    if not ids or any(type(i) is not int or i <= 0 for i in ids):
        raise OriginalError("请提供已核对的知识范围。")
    marks = ",".join("?" for _ in ids)
    # A historical source cannot evade later narrowing of either its saved
    # target or its current migration target. Original group scope never widens.
    where = (f"k.source_system=? AND k.scope_id IN ({marks}) "
             f"AND (o.id IS NULL OR o.scope_id IN ({marks})) "
             f"AND (live.id IS NULL OR live.scope_id IN ({marks}))")
    joins = (" LEFT JOIN objects o ON o.id=k.target_object_id "
             "LEFT JOIN migration_map m ON m.source_system=k.source_system "
             "AND m.source_table='knowledge' AND m.source_pk=k.source_pk "
             "LEFT JOIN objects live ON live.id=CAST(m.target_id AS INTEGER) ")
    return where, [SYSTEM, *ids, *ids, *ids], joins


def query(world, scope_ids, *, query="", category="", page=1, limit=40):
    """List current originals, including disabled records, inside authorized scopes."""
    where, args, joins = _scope(scope_ids)
    if type(page) is not int or page < 1 or type(limit) is not int or not 1 <= limit <= 100:
        raise OriginalError("分页参数无效。")
    if not isinstance(query, str) or len(query) > 200 or not isinstance(category, str) or len(category) > 200:
        raise OriginalError("查询条件过长。")
    if not worklog.exists(world, "legacy_knowledge_snapshots"):
        return dict(total=0, rows=[])
    where += (" AND k.present=1 AND k.revision=(SELECT max(v.revision) "
              "FROM legacy_knowledge_snapshots v WHERE v.source_system=k.source_system AND v.source_pk=k.source_pk)")
    if query:
        where += " AND (instr(k.title,?)>0 OR instr(k.content,?)>0)"
        args.extend([query, query])
    if category:
        where += " AND k.category=?"
        args.append(category)
    total = world.execute("SELECT count(*) FROM legacy_knowledge_snapshots k" + joins + "WHERE " + where, args).fetchone()[0]
    rows = world.execute(
        "SELECT k.id,k.source_pk,k.revision,k.scope_id,k.category,k.title,substr(k.content,1,400) AS excerpt,"
        "k.enabled,k.target_object_id,k.target_version,k.mapping_status,k.mapping_difference,"
        "o.version AS current_target_version,o.status AS current_target_status "
        "FROM legacy_knowledge_snapshots k" + joins + "WHERE " + where +
        " ORDER BY k.id DESC LIMIT ? OFFSET ?", [*args, limit, (page - 1) * limit]).fetchall()
    return dict(total=total, rows=[dict(row) for row in rows])


def record(world, scope_ids, snapshot_id):
    where, args, joins = _scope(scope_ids)
    if type(snapshot_id) is not int or snapshot_id <= 0:
        raise OriginalError("原文编号无效。")
    if not worklog.exists(world, "legacy_knowledge_snapshots"):
        raise OriginalError("当前范围无法查看这份原件。")
    row = world.execute("SELECT k.* FROM legacy_knowledge_snapshots k" + joins +
                        "WHERE " + where + " AND k.id=?", [*args, snapshot_id]).fetchone()
    if row is None:
        raise OriginalError("当前范围无法查看这份原件。")
    return dict(row)
