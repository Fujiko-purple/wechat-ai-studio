"""tools.w9_memes · W9-d：番剧台词归并到 meme（entity → meme 转类）。

为什么需要它：v3 的 15 类里「番剧」这一格实际装的是**台词梗**（"会赢的""你才是挑战者"），
迁进来时按 category 落成了 `entity(entity_type='番剧')`。按分类口径（knowledge-taxonomy §11）
它该是 `meme`：一句话、可复用、有出处。

做法（object_type 是身份，不能 UPDATE，所以只能"新建 + 归档 + 留血缘"）：
1. 读 `entity` 的 summary，按「梗名：/出处：/群里怎么用：/怎么二创：」这类标签分段；
2. 在**同一 scope** 新建 `meme`（term / domain / meaning / usage_context / origin_summary）；
3. 原 `entity` 走 `repo.archive_object`（不物理删除）；
4. `migration_map` 标 `status='converted'` 并在 note 追加 `→ meme:<id>`（这就是血缘，可回溯）；
5. 每个动作写一条 `audit_logs`（`actor_type='migration'`）。

幂等：note 里已经有 `→ meme:` 的行跳过；同 scope 已有同名 `meme` 也跳过（记 conflict 清单，不硬塞）。

用法：
    python tools/w9_memes.py --dry-run
    python tools/w9_memes.py --db data/world.db
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402

#: 原始分类名（v3 的 15 类之一）。只处理这一类，别的一律不碰。
SOURCE_CATEGORY = "番剧"

#: summary 里用来分段的行首标签：2–8 个非标点字符后跟全角/半角冒号。
_SECTION_RE = re.compile(r"^([^\s：:]{2,10})[：:]\s*(.*)$")

#: 各字段从哪些标签里取（按顺序取第一个非空的）。
FIELD_LABELS = {
    "meaning": ("含义", "解释", "说明", "意思"),
    "origin": ("出处", "来源", "起源"),
    "usage": ("群里怎么用", "群里", "用法", "怎么用", "怎么二创", "二创"),
}


def parse_sections(text: str) -> dict[str, str]:
    """把「标签：内容」式的正文切成 {标签: 内容}；无标签的行并入上一个标签。"""
    out: dict[str, str] = {}
    current = ""
    for raw in str(text or "").splitlines():
        line = raw.strip()
        match = _SECTION_RE.match(line)
        if match and match.group(1) in _KNOWN_LABELS:
            current = match.group(1)
            out[current] = (out.get(current, "") + " " + match.group(2)).strip()
        elif current:
            out[current] = (out.get(current, "") + "\n" + raw).strip()
        else:
            out.setdefault("", "")
            out[""] = (out[""] + "\n" + raw).strip()
    return out


_KNOWN_LABELS: frozenset[str] = frozenset(
    {label for labels in FIELD_LABELS.values() for label in labels} | {"梗名", "别名", "变体"}
)


def _first(sections: dict[str, str], labels) -> str:
    for label in labels:
        value = (sections.get(label) or "").strip()
        if value:
            return value
    return ""


def build_meme_fields(canonical_name: str, summary: str) -> dict[str, str]:
    """从一条 entity 的 (canonical_name, summary) 推出 meme 的字段。

    规则（可复查）：
    - term：优先「梗名：」；没有就用 canonical_name（原样，不裁括注——括注里通常是作品名，有用信息）
    - meaning：含义/解释/说明 段；都没有就用 summary 去掉标签后的首段（不丢信息）
    - origin_summary：出处/来源/起源 段
    - usage_context：群里怎么用/用法/怎么二创 段拼接
    - domain：固定「番剧」（保留领域标签，不升级成类型）
    """
    sections = parse_sections(summary)
    term = _first(sections, ("梗名",)) or str(canonical_name or "").strip()
    meaning = _first(sections, FIELD_LABELS["meaning"])
    if not meaning:
        plain = (sections.get("") or "").strip()
        meaning = plain.split("\n\n")[0].strip() if plain else ""
    origin = _first(sections, FIELD_LABELS["origin"])
    usage = "\n".join(
        part for part in (_first(sections, ("群里怎么用", "群里", "用法", "怎么用")),
                          _first(sections, ("怎么二创", "二创")))
        if part
    )
    return {
        "term": term[:80],
        "domain": SOURCE_CATEGORY,
        "meaning": meaning,
        "usage_context": usage,
        "origin_summary": origin,
    }


def _candidates(conn):
    """列出所有候选：mapped 且 note 属于「番剧」、对象是 active 的 entity。"""
    return conn.execute(
        "SELECT mm.source_pk AS source_pk, mm.target_id AS entity_id, mm.note AS note,"
        " e.canonical_name AS canonical_name, e.summary AS summary,"
        " o.scope_id AS scope_id, o.version AS version, o.status AS status"
        " FROM migration_map mm"
        " JOIN entities e ON e.object_id = mm.target_id"
        " JOIN objects o ON o.id = mm.target_id"
        # 已转过的行也要收进来（它们的 entity 已归档），否则第二次跑连"跳过几条"都报不出来；
        # 但「v3 里就停用、从没转过」的条目必须排除——那批本就不该有 meme。
        " WHERE mm.note LIKE ? AND (o.status = 'active' OR mm.note LIKE '%→ meme:%')"
        " ORDER BY mm.target_id",
        ("category:" + SOURCE_CATEGORY + "%",),
    ).fetchall()


def _already_done(note: str) -> bool:
    return "→ meme:" in str(note or "")


def _existing_meme(conn, scope_id, term):
    row = conn.execute(
        "SELECT object_id FROM memes WHERE scope_id = ? AND term = ?", (int(scope_id), str(term))
    ).fetchone()
    return None if row is None else int(row[0])


def run(db_path: Path, *, dry_run: bool) -> dict:
    """执行转换，返回统计 dict（dry_run 时只统计不改）。"""
    conn = dbmod.connect(db_path)
    stats = {
        "candidates": 0, "converted": 0, "skipped_done": 0, "skipped_exists": 0,
        "archived": 0, "archived_in_v3": 0, "dry_run": dry_run,
    }
    try:
        rows = _candidates(conn)
        stats["candidates"] = len(rows)
        # v3 里 enabled=0 的条目迁移时就已归档（不在候选里）：它们本来就不该有 meme，
        # 但必须计入总数，否则「34 条番剧」和「33 条转成」对不上账。
        stats["archived_in_v3"] = int(
            conn.execute(
                "SELECT COUNT(*) FROM migration_map WHERE note LIKE ? AND status = 'archived'",
                ("category:" + SOURCE_CATEGORY + "%",),
            ).fetchone()[0]
        )
        for row in rows:
            if _already_done(row["note"]):
                stats["skipped_done"] += 1
                continue
            fields = build_meme_fields(row["canonical_name"], row["summary"])
            if not fields["term"]:
                stats["skipped_exists"] += 1
                continue
            existing = _existing_meme(conn, row["scope_id"], fields["term"])
            if existing is not None:
                stats["skipped_exists"] += 1
                continue
            if dry_run:
                stats["converted"] += 1
                stats["archived"] += 1
                continue

            with repo.transaction(conn):
                meme_id = repo.create_object(conn, "meme", int(row["scope_id"]), fields)
                entity_version = int(row["version"])
                new_version = repo.archive_object(conn, int(row["entity_id"]), entity_version)
                audit.append(
                    conn,
                    target_object_id=int(meme_id),
                    action="w9_meme_convert",
                    to_version=1,
                    actor_type="migration",
                    actor_id="tools.w9_memes",
                    after={"term": fields["term"], "from_entity": int(row["entity_id"])},
                )
                audit.append(
                    conn,
                    target_object_id=int(row["entity_id"]),
                    action="w9_meme_archive",
                    to_version=int(new_version),
                    actor_type="migration",
                    actor_id="tools.w9_memes",
                    from_version=entity_version,
                    after={"converted_to_meme": int(meme_id)},
                )
                # migration_map.status 有 CHECK 白名单（mapped/needs_review/skipped/archived/failed），
                # 没有 converted。所以不改状态，而是把「当前指向」改成新 meme，并把原 entity 记进 note：
                # 这张表本来就是「v3 的某一行 → 现在的哪个对象」，转类后指向变了但血缘没丢。
                # 只追加 note，不动 target_id：这张表的「target」记的是**迁移时创建的那个对象**
                # （现在已归档的 entity），改了它反而会切断血缘——而且 _candidates 靠
                # target_id JOIN entities，一改就再也找不到这条了（踩过）。
                conn.execute(
                    "UPDATE migration_map SET note = ?"
                    " WHERE source_system = 'wxbot_v3' AND source_table = 'knowledge' AND source_pk = ?",
                    (
                        str(row["note"]).rstrip() + " → meme:" + str(meme_id),
                        str(row["source_pk"]),
                    ),
                )
            stats["converted"] += 1
            stats["archived"] += 1
        return stats
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W9-d：番剧台词 entity → meme")
    ap.add_argument("--db", default=str(ROOT / "data" / "world.db"), help="world.db 路径")
    ap.add_argument("--dry-run", action="store_true", help="只统计不改")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.is_file():
        print("找不到库：" + str(path), file=sys.stderr)
        return 2
    stats = run(path, dry_run=args.dry_run)
    prefix = "[dry-run] " if stats["dry_run"] else ""
    print(prefix + "候选 " + str(stats["candidates"]) + " 条")
    print(prefix + "转为 meme " + str(stats["converted"]) + " 条，归档 entity " + str(stats["archived"]) + " 条")
    print(prefix + "跳过（已转过） " + str(stats["skipped_done"]) + " 条；跳过（已有同名 meme） " + str(stats["skipped_exists"]) + " 条")
    total = stats["converted"] + stats["skipped_done"] + stats["skipped_exists"]
    print(prefix + "v3 里已停用（迁移时已归档，不转） " + str(stats["archived_in_v3"]) + " 条")
    print(prefix + "对账：候选 " + str(stats["candidates"]) + " = 转换 " + str(total)
          + "（差 " + str(stats["candidates"] - total) + "）；含已归档共 "
          + str(stats["candidates"] + stats["archived_in_v3"]) + " 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
