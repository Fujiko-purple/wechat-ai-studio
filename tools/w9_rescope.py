"""tools.w9_rescope · 通用搬家：派生对象 Global → 主群（原地改，不新建）。

为什么需要：v3 的 `knowledge.group_id` 在 1,358 行里只有 6 行有值，等于**全丢了**。
迁移时只能塞进 Global（scope 1），于是 1,090 / 1,097 个对象落在 Global。两处后果：
1. 违反 §3.6「群聊内容转 Global 存在必须经过发布审批」；
2. 更要命的：`scope_policy.check_source` 对 Global 对象挂群消息来源要求 `sharing_approved=1`，
   所以 `object_sources` **一条都写不进去** —— 证据链永远建不起来。

**按 ADR-007 用原地改（`repo.rescope_object`），不做「归档 + 新建」**：
后者实测会把对象从 1,097 涨到 2,052（882 条永久墓碑 + id 全线漂移 + migration_map 二次手术）。
本次改动的合法前提是「导入时作用域就错了」，且三个关系表当前都是 0 行（没有引用要跟着改）。

搬什么 / 不搬什么：
- 搬：`entity` / `meme` / `work` / `chapter` 中**有 migration_map mapped 行**（= v3 派生）且 **active** 的对象；
- 不搬：`member`（§3.3 铁律：Member 永远 Global）、已归档对象（不参与检索，搬了没意义）。

顺序：work → chapter → entity/meme。章节必须跟着作品走（`check_chapter_scope`），所以 work 先搬。

用法：
    python tools/w9_rescope.py --list-scopes
    python tools/w9_rescope.py --dry-run --target-scope 2
    python tools/w9_rescope.py --target-scope 2
    python tools/w9_rescope.py --target-scope 2 --sample 8
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402

#: 允许搬的类型。member 不在其中（永远是 Global）。
MOVABLE_TYPES = ("work", "chapter", "entity", "meme")

#: 源作用域按 scope_type 查，不写死 id。
SOURCE_SCOPE_TYPE = "global"

#: 动作名（写进 audit_logs.action）。
AUDIT_ACTION = "w9_rescope"


def _global_scope(conn) -> int:
    row = conn.execute("SELECT id FROM scopes WHERE scope_type = ?", (SOURCE_SCOPE_TYPE,)).fetchone()
    if row is None:
        raise SystemExit("库里没有 Global Scope，先跑 tools/init_db.py")
    return int(row[0])


def _target_scope(conn, requested) -> int:
    """目标作用域必须是 group（派生知识落群）。"""
    if requested is None:
        raise SystemExit("必须用 --target-scope 指定要搬进哪个群作用域（--list-scopes 看可选项）")
    row = conn.execute("SELECT scope_type FROM scopes WHERE id = ?", (int(requested),)).fetchone()
    if row is None:
        raise SystemExit("作用域不存在：" + str(requested))
    if str(row[0]) != "group":
        raise SystemExit("目标作用域必须是 group（派生知识落群），实际 " + str(row[0]))
    return int(requested)


def _candidates(conn, source_scope: int) -> list[dict]:
    """有 migration_map mapped 行的派生对象，按 work→chapter→entity/meme 排序。"""
    rows = conn.execute(
        "SELECT DISTINCT o.id AS object_id, o.object_type AS object_type, o.status AS status,"
        " o.version AS version, mm.source_pk AS source_pk, mm.note AS note"
        " FROM objects o"
        " JOIN migration_map mm ON mm.target_id = CAST(o.id AS TEXT)"
        " WHERE o.scope_id = ? AND o.object_type IN ('work','chapter','entity','meme')"
        " AND o.status = 'active' AND mm.status = 'mapped'"
        " ORDER BY CASE o.object_type WHEN 'work' THEN 0 WHEN 'chapter' THEN 1 ELSE 2 END, o.id",
        (int(source_scope),),
    ).fetchall()
    return [dict(row) for row in rows]


def _headline(conn, object_type: str, object_id: int) -> str:
    """抽样用的一行摘要（标题/词条名/正文开头）。"""
    table = repo.SUBTYPE_TABLES.get(object_type)
    column = {"work": "title", "meme": "term", "entity": "canonical_name", "chapter": "content"}.get(
        object_type, ""
    )
    if not table or not column:
        return ""
    row = conn.execute("SELECT " + column + " FROM " + table + " WHERE object_id = ?", (object_id,)).fetchone()
    return "" if row is None or row[0] is None else str(row[0])[:60].replace("\n", " ")


def _units(conn, rows) -> list[list[dict]]:
    """把候选按「同一事务的原子单元」分组：work 与它名下的 candidate chapters 一组。

    为什么必须成组：子表之间有复合外键（chapters.work_object_id + scope_id → works），
    先搬作品会把还没搬的章节外键悬空，COMMIT 时 deferred 检查会拒。
    """
    chapters_by_work: dict[int, list[dict]] = {}
    work_ids = {int(r["object_id"]) for r in rows if str(r["object_type"]) == "work"}
    for row in rows:
        if str(row["object_type"]) != "chapter":
            continue
        found = conn.execute(
            "SELECT work_object_id FROM chapters WHERE object_id = ?", (int(row["object_id"]),)
        ).fetchone()
        if found is not None and int(found[0]) in work_ids:
            chapters_by_work.setdefault(int(found[0]), []).append(row)

    units: list[list[dict]] = []
    placed: set[int] = set()
    for row in rows:
        object_id = int(row["object_id"])
        if object_id in placed:
            continue
        unit = [row]
        placed.add(object_id)
        if str(row["object_type"]) == "work" and object_id in chapters_by_work:
            for chapter in chapters_by_work[object_id]:
                if int(chapter["object_id"]) not in placed:
                    unit.append(chapter)
                    placed.add(int(chapter["object_id"]))
        units.append(unit)
    return units


def run(db_path: Path, *, target_scope: int, dry_run: bool, sample: int = 0) -> dict:
    """执行搬家。dry-run 用只读连接（结构上写不动）。

    分组原因：work 与它的 chapter 必须**在同一个事务里**搬。子表对 objects 有复合外键
    (object_id, object_type, scope_id)，先搬 work 会把还没搬的 chapter 的外键悬空，
    COMMIT 时 deferred 检查就会拒（实测 IntegrityError）。所以按「work + 它的章」成组。
    """
    conn = dbmod.connect(db_path, readonly=dry_run)
    stats = {
        "source_scope": 0, "target_scope": int(target_scope), "candidates": 0,
        "moved": 0, "skipped_done": 0, "failed": 0, "by_type": {},
        "samples": [], "errors": [], "dry_run": dry_run,
    }
    try:
        source_scope = _global_scope(conn)
        stats["source_scope"] = source_scope
        rows = _candidates(conn, source_scope)
        stats["candidates"] = len(rows)

        for unit in _units(conn, rows):
            for row in unit:
                object_type = str(row["object_type"])
                object_id = int(row["object_id"])
                stats["by_type"].setdefault(object_type, 0)
                if len(stats["samples"]) < sample:
                    stats["samples"].append(
                        "  #" + str(object_id) + "｜" + object_type + "｜"
                        + _headline(conn, object_type, object_id)
                    )

            if dry_run:
                for row in unit:
                    stats["moved"] += 1
                    stats["by_type"][str(row["object_type"])] += 1
                continue

            try:
                with repo.transaction(conn):
                    for row in unit:
                        object_id = int(row["object_id"])
                        new_version = repo.rescope_object(conn, object_id, int(target_scope))
                        audit.append(
                            conn,
                            target_object_id=object_id,
                            action=AUDIT_ACTION,
                            to_version=int(new_version),
                            actor_type="migration",
                            actor_id="tools.w9_rescope",
                            from_version=int(row["version"]),
                            before={"scope_id": source_scope},
                            after={"scope_id": int(target_scope),
                                   "reason": "v3 group_id lost (ADR-007)"},
                        )
                        # 只追加 note（对象 id 没变，target_id 不用动 —— 这正是原地改的好处）
                        conn.execute(
                            "UPDATE migration_map SET note = ? WHERE source_system = 'wxbot_v3'"
                            " AND source_table = 'knowledge' AND source_pk = ?",
                            (str(row["note"] or "").rstrip() + " → scope" + str(target_scope),
                             str(row["source_pk"])),
                        )
                for row in unit:
                    stats["moved"] += 1
                    stats["by_type"][str(row["object_type"])] += 1
            except Exception as exc:                   # 一条组失败不拖垮整批，但必须记下来
                stats["failed"] += len(unit)
                ids = ",".join("#" + str(int(r["object_id"])) for r in unit)
                stats["errors"].append(
                    ids + "：" + type(exc).__name__ + ": " + str(exc)[:140]
                )
        return stats
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W9：派生对象 Global → 主群（原地改，ADR-007）")
    ap.add_argument("--db", default=str(ROOT / "data" / "world.db"))
    ap.add_argument("--target-scope", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--list-scopes", action="store_true")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.is_file():
        print("找不到库：" + str(path), file=sys.stderr)
        return 2

    if args.list_scopes:
        conn = dbmod.connect(path, readonly=True)
        try:
            for row in conn.execute(
                "SELECT s.id, s.scope_type, s.scope_key, g.name FROM scopes s"
                " LEFT JOIN groups g ON g.scope_id = s.id ORDER BY s.id"
            ):
                print("scope " + str(row[0]) + "  " + str(row[1]) + "  " + str(row[2])
                      + "  " + str(row[3] or ""))
        finally:
            conn.close()
        return 0

    probe = dbmod.connect(path, readonly=True)
    try:
        target_scope = _target_scope(probe, args.target_scope)
    finally:
        probe.close()

    stats = run(path, target_scope=target_scope, dry_run=args.dry_run, sample=args.sample)
    prefix = "[dry-run] " if stats["dry_run"] else ""
    print(prefix + "从 scope " + str(stats["source_scope"]) + " → scope " + str(stats["target_scope"]))
    print(prefix + "候选 " + str(stats["candidates"]) + " 条（只搬 active 且有 migration_map mapped 行的派生对象）")
    for name in ("work", "chapter", "entity", "meme"):
        if name in stats["by_type"]:
            print(prefix + "  " + name + " " + str(stats["by_type"][name]))
    print(prefix + "已搬 " + str(stats["moved"]) + "；失败 " + str(stats["failed"])
          + "；跳过（已在目标作用域） " + str(stats["skipped_done"]))
    for line in stats["samples"]:
        print("[抽样] " + line)
    for err in stats["errors"][:10]:
        print("[失败] " + err)
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
