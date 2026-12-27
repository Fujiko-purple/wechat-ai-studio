"""tools.w9_needs_review · 给 276 条 `needs_review` 分类口径，机械的那部分直接结案。

背景：v3 的 15 分类里有四类当时没法定，迁成 `migration_map.status='needs_review'`（target_type='none'）：

| 类别 | 条数 | 本质 | 处理 |
|---|---|---|---|
| `manual_review:大事记` | 99 | 一段时间里发生了什么 = **群记录** | → `skipped`（owner 2026-12-10 定：本质是群记录，不建对象） |
| `manual_review:话题` | 75 | 同上（「群友讨论某位女玩家…」+ 出处时间） | → `skipped`（同上；要复活就等 `episode_build` 从消息重建） |
| `manual_review:群成员动态` | 84 | 「某成员 2026-09 月度画像」 | → `skipped`（成员画像是 `summary_roll` 管道的活，不是迁一条二手摘要进 `profile_summary`） |
| `manual_review:群友补充` | 18 | 混杂：人物事实 / 群梗 / 杂项 | **不动**，留在 needs_review，输出清单交人 |

为什么不让 84 条群成员动态直接写进 `group_members.group_profile_summary`：那是 12 个月 × 多人的月度摘要，
拼起来会变成一个几千字糊在一起的字段；而 `summary_roll` 作业本来就是按月重算画像的（`curator/summary.py` 是它的桩）。
用迁移脚本往那儿塞二手摘要，等于绕过设计的管道。

不做：不创建对象、不改任何 objects 行、不动 `群友补充` 那 18 条。

用法：
    python tools/w9_needs_review.py --dry-run
    python tools/w9_needs_review.py --report data/needs_review_open.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.storage import db as dbmod  # noqa: E402

#: 机械可结案的类别 → 结案理由（写进 migration_map.note，可复查）。
CLOSE_RULES = {
    "manual_review:大事记": "群记录（有时间窗的事情），不建知识对象；将来由 episode_build 从消息重建",
    "manual_review:话题": "群记录（一次讨论的时间切片），同上，不建知识对象",
    "manual_review:群成员动态": "成员画像归 summary_roll 管道按月重算，不迁二手摘要",
}

#: 留给人的类别。
KEEP_FOR_HUMAN = "manual_review:群友补充"

V3_DB = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"


def _rows(conn, note):
    return conn.execute(
        "SELECT source_pk FROM migration_map WHERE status = 'needs_review' AND note = ?"
        " ORDER BY CAST(source_pk AS INTEGER)",
        (note,),
    ).fetchall()


def _v3_text(v3_path: Path, pks) -> dict:
    """取 v3 原文（只读）；取不到就返回空串，不编。"""
    out: dict[str, dict] = {}
    if not v3_path.is_file() or not pks:
        return out
    conn = dbmod_connect_ro(v3_path)
    try:
        for pk in pks:
            row = conn.execute(
                "SELECT title, content FROM knowledge WHERE id = ?", (int(pk),)
            ).fetchone()
            if row is not None:
                out[str(pk)] = {"title": str(row[0] or ""), "content": str(row[1] or "")}
    finally:
        conn.close()
    return out


def dbmod_connect_ro(path: Path):
    import sqlite3
    return sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)


def run(world_path: Path, *, dry_run: bool, v3_path: Path = V3_DB) -> dict:
    """结案机械类别，返回统计（dry_run 只读）。"""
    conn = dbmod.connect(world_path, readonly=dry_run)
    stats = {"closed": {}, "kept": 0, "kept_items": [], "dry_run": dry_run}
    try:
        for note, reason in CLOSE_RULES.items():
            pks = [str(r[0]) for r in _rows(conn, note)]
            stats["closed"][note] = {"count": len(pks), "reason": reason}
            if dry_run or not pks:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                for pk in pks:
                    conn.execute(
                        "UPDATE migration_map SET status = 'skipped',"
                        " note = ? WHERE source_pk = ? AND status = 'needs_review'",
                        (note + " · skipped：" + reason, pk),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        kept_pks = [str(r[0]) for r in _rows(conn, KEEP_FOR_HUMAN)]
        stats["kept"] = len(kept_pks)
        texts = _v3_text(v3_path, kept_pks)
        for pk in kept_pks:
            item = texts.get(pk, {"title": "", "content": ""})
            stats["kept_items"].append(
                {
                    "source_pk": pk,
                    "title": item["title"],
                    "excerpt": item["content"][:400],
                    "content_chars": len(item["content"]),
                }
            )
        return stats
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W9：276 条 needs_review 的分类口径")
    ap.add_argument("--db", default=str(ROOT / "data" / "world.db"))
    ap.add_argument("--v3-db", default=str(V3_DB))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default=None, help="把「留给人」的清单写到这个 JSON")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.is_file():
        print("找不到库：" + str(path), file=sys.stderr)
        return 2
    stats = run(path, dry_run=args.dry_run, v3_path=Path(args.v3_db))
    prefix = "[dry-run] " if stats["dry_run"] else ""
    total = 0
    for note, info in stats["closed"].items():
        print(prefix + note + "：" + str(info["count"]) + " 条 → skipped（" + info["reason"] + "）")
        total += info["count"]
    print(prefix + "共结案 " + str(total) + " 条；留给人 " + str(stats["kept"]) + " 条（" + KEEP_FOR_HUMAN + "）")
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {"closed": stats["closed"], "kept": stats["kept_items"]},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        print(prefix + "清单已写入 " + str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
