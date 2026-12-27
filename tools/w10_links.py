"""tools.w10_links · 建关系（links 目前 0 条，百科页到处是「还没有关系」）。

只建**结构上确定**的两类关系，不做语义猜测：

1. `belongs_to`：`entity_type='setting'` 且 `domain='示例作品05'` 的设定实体 → 作品《示例作品05》。
   依据：它们本来就是同一部书的设定（v3 同一 category，w9_samplebook 拆出来的）。
2. `mentions`：某实体的 summary 里**出现了**另一个实体的名字（名字长度 ≥2、不是自己、每源最多 5 条）。
   依据：这是字面包含，可逐条复核；不是「我猜它可能提到」。

守卫：每条都过 `scope_policy.check_link`（两端同作用域或一端 Global）、已存在的跳过、
每个源对象写一条审计（`action='w10_links'`，`after_json` 带加了哪几条），并 `repo.touch_object` 让索引看见。

幂等：`links` 有 UNIQUE(src, relation, dst)，重复跑 0 变更。

用法：
    python tools/w10_links.py --dry-run --sample 5
    python tools/w10_links.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.ontology import scope_policy as sp  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402

#: 设定实体归属的作品标题与领域标签（w9_samplebook 建的那部）。
SETTING_DOMAIN = "示例作品05"
SETTING_WORK_TITLE = "示例作品05"

#: 参与「名字出现在 summary 里」规则的实体类型（先只做英雄名，名字短且唯一）。
MENTION_SOURCE_TYPES = ("KPL资料", "王者英雄")
MENTION_TARGET_TYPE = "王者英雄"

#: 每个源对象最多建几条 mentions（防止一个大 summary 挂满）。
MAX_MENTIONS_PER_OBJECT = 5

#: 名字太短会误命中（比如「白」），最少 2 个字。
MIN_NAME_LEN = 2

AUDIT_ACTION = "w10_links"


def _existing(conn, src, relation, dst) -> bool:
    row = conn.execute(
        "SELECT 1 FROM links WHERE src_object_id=? AND relation=? AND dst_object_id=?",
        (int(src), relation, int(dst)),
    ).fetchone()
    return row is not None


def _insert(conn, src, relation, dst, note, scope_pair):
    src_scope, dst_scope, global_id = scope_pair
    decision = sp.check_link(int(src_scope), int(dst_scope), int(global_id))
    if not decision.allowed:
        return decision.code
    conn.execute(
        "INSERT INTO links(src_object_id, relation, dst_object_id, note, created_at)"
        " VALUES(?, ?, ?, ?, ?)",
        (int(src), relation, int(dst), note, _now()),
    )
    return ""


def _now() -> str:
    from wxbot_studio.storage.schema_world import utc_now_iso
    return utc_now_iso()


def _objects_with_scope(conn, object_id):
    row = conn.execute("SELECT scope_id, object_type FROM objects WHERE id=?", (int(object_id),)).fetchone()
    return (None, None) if row is None else (int(row[0]), str(row[1]))


def plan(conn) -> list[dict]:
    """算出「应该建哪些关系」，不写库。返回 [{src, relation, dst, note, reason}]。"""
    global_id = repo.global_scope_id(conn)
    out: list[dict] = []

    # ── 规则 1：设定属于作品 ─────────────────────────────────────────────
    work = conn.execute(
        "SELECT object_id, scope_id FROM works WHERE title=? ORDER BY object_id LIMIT 1",
        (SETTING_WORK_TITLE,),
    ).fetchone()
    if work is not None:
        for row in conn.execute(
            "SELECT e.object_id, o.scope_id FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE o.status = 'active' AND e.entity_type = 'setting' AND e.domain = ?"
            " ORDER BY e.object_id",
            (SETTING_DOMAIN,),
        ).fetchall():
            out.append({
                "src": int(row[0]), "relation": "belongs_to", "dst": int(work[0]),
                "note": "设定属于该作品（v3 同一 category，w9_samplebook 拆分）",
                "reason": "setting_of_work", "src_scope": int(row[1]),
                "dst_scope": int(work[1]), "global_id": global_id,
            })

    # ── 规则 2：summary 里出现别的实体名字 ──────────────────────────────
    placeholders = ",".join("?" for _ in MENTION_SOURCE_TYPES)
    heroes = conn.execute(
        "SELECT e.object_id, e.canonical_name, o.scope_id FROM entities e"
        " JOIN objects o ON o.id = e.object_id"
        " WHERE o.status = 'active' AND e.entity_type = ? AND length(e.canonical_name) >= ?"
        " ORDER BY e.object_id",
        (MENTION_TARGET_TYPE, MIN_NAME_LEN),
    ).fetchall()
    for src in conn.execute(
        "SELECT e.object_id, e.canonical_name, e.summary, o.scope_id FROM entities e"
        " JOIN objects o ON o.id = e.object_id"
        " WHERE o.status = 'active' AND e.entity_type IN (" + placeholders + ")"
        " ORDER BY e.object_id",
        MENTION_SOURCE_TYPES,
    ).fetchall():
        summary = str(src[2] or "")
        if not summary:
            continue
        added = 0
        for hero in heroes:
            if added >= MAX_MENTIONS_PER_OBJECT:
                break
            name = str(hero[1] or "")
            if not name or name == str(src[1] or "") or name not in summary:
                continue
            out.append({
                "src": int(src[0]), "relation": "mentions", "dst": int(hero[0]),
                "note": "summary 里出现了「" + name + "」", "reason": "name_in_summary",
                "src_scope": int(src[3]), "dst_scope": int(hero[2]), "global_id": global_id,
            })
            added += 1
    return out


def run(*, dry_run: bool, sample: int = 0, world_path: Path | None = None) -> dict:
    """建关系。`world_path` 显式给出来是为了测试（不必伪造配置目录）。"""
    if world_path is None:
        from wxbot_studio.core.config import load_config
        configured = load_config().path("paths.world_db")
        if configured is None:
            raise SystemExit("配置缺 paths.world_db")
        world_path = Path(configured)
    if not Path(world_path).is_file():
        raise SystemExit("找不到 world.db：" + str(world_path))
    conn = dbmod.connect(world_path, readonly=dry_run)
    stats = {"planned": 0, "created": 0, "skipped": 0, "denied": 0,
             "by_reason": {}, "samples": [], "errors": [], "dry_run": dry_run}
    try:
        items = plan(conn)
        stats["planned"] = len(items)
        for item in items:
            stats["by_reason"][item["reason"]] = stats["by_reason"].get(item["reason"], 0) + 1
        if sample:
            for item in items[:sample]:
                stats["samples"].append(
                    "  #" + str(item["src"]) + " --" + item["relation"] + "--> #" + str(item["dst"])
                    + "  （" + item["note"] + "）"
                )
        if dry_run:
            stats["created"] = len(items)
            return stats

        # 按源对象分组写：每个源一条审计 + 一次版本递增
        grouped: dict[int, list[dict]] = {}
        for item in items:
            grouped.setdefault(item["src"], []).append(item)
        for src, group in grouped.items():
            try:
                with repo.transaction(conn):
                    added: list[dict] = []
                    for item in group:
                        if _existing(conn, item["src"], item["relation"], item["dst"]):
                            stats["skipped"] += 1
                            continue
                        code = _insert(
                            conn, item["src"], item["relation"], item["dst"], item["note"],
                            (item["src_scope"], item["dst_scope"], item["global_id"]),
                        )
                        if code:
                            stats["denied"] += 1
                            stats["errors"].append("source_scope_mismatch: #" + str(item["src"]))
                            continue
                        added.append({"relation": item["relation"], "dst": item["dst"]})
                    if not added:
                        continue
                    new_version = repo.touch_object(conn, int(src))
                    audit.append(
                        conn, target_object_id=int(src), action=AUDIT_ACTION,
                        to_version=int(new_version), actor_type="migration",
                        actor_id="tools.w10_links",
                        after={"links_added": added, "reason": group[0]["reason"]},
                    )
                stats["created"] += len(added)
            except Exception as exc:
                stats["errors"].append("#" + str(src) + "：" + type(exc).__name__ + ": " + str(exc)[:120])
        return stats
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W10：建关系（setting→作品 / summary 里提到的英雄）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--sample", type=int, default=0)
    args = ap.parse_args(argv)
    stats = run(dry_run=args.dry_run, sample=args.sample)
    prefix = "[dry-run] " if stats["dry_run"] else ""
    print(prefix + "计划建 " + str(stats["planned"]) + " 条关系 " + str(stats["by_reason"]))
    for line in stats["samples"]:
        print("[抽样] " + line)
    print(prefix + ("会建" if stats["dry_run"] else "已建") + " " + str(stats["created"])
          + "；已存在跳过 " + str(stats["skipped"]) + "；作用域拒绝 " + str(stats["denied"]))
    for err in stats["errors"][:5]:
        print("[失败] " + err)
    return 0 if not stats["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
