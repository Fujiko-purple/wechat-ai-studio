"""tools.w10_members · 成员去重（W10-C5）。

## 问题

v3 真库的 messages.sender_wxid 有**两套编码**：75,306 条消息写真实 wxid，
约 16,100 条把**昵称**写进了 sender_wxid。同一个群友因此在 members 里最多有 3 行：

| 哪来的 | wxid 列 | profile_summary |
| --- | --- | --- |
| 第一遍导入（真实 wxid） | wxid_xxx | 空 |
| 第二遍导入（昵称当 wxid） | 昵称 | 空 |
| 后来补的档案 | 空 | 有 |

19 条 active Member 其实只有 **8 个人**。

## 怎么认人（全部从数据推，不硬编码）

一个 Member 行的「真实身份」按下面顺序确定：

1. wxid 列本身就是 wxid_* → 直接用它
2. wxid 列是昵称 → 到 messages 里找「sender_name 等于这个昵称 且 sender_wxid 是 wxid_*」，
   取条数最多的那个 wxid（实测每个昵称都只对应一个 wxid，无歧义）
3. wxid 为空 → 用 display_name 走第 2 步
4. 都不行 → 按 display_name 单独成组（例如「未知发送者」这种占位行）

实测推导结果（2026-12-11）：

    成员甲 -> wxid_example_member01  (28,245 条)
    成员乙       -> wxid_example_member02  (22,187 条)
    成员丁 -> wxid_example_member04  ( 7,912 条)
    示例助手     -> wxid_example_member03  (10,232 条)
    成员己     -> wxid_example_member06  (    56 条)
    成员戊       -> wxid_example_member05  (   261 条)
    壹 / 成员庚 -> wxid_example_member07  ( 5,695 + 28 条)  ← 「壹」是成员庚的曾用名

## 保留谁

同一个身份里优先留 **wxid 列是真 wxid** 的那行（身份最硬），其次留**有简介**的，
profile_summary 从被归档的行补过去 —— 是搬运已有文字，不是编。

## 归档前要做的搬家

- group_members：两个群共 18 行，改指向保留者；保留者已有同一群的行时，把老行的
  群昵称/群简介并过去并把老行 active 置 0（软删，保留入群历史）
- works.author_object_id：1 处（#1098 示例作品05 的作者）
- 曾用名/异名：目标不在保留者名字里就补一条 alias（例如「壹」→成员庚）

## 用法

    python tools/w10_members.py --report
    python tools/w10_members.py --dry-run
    python tools/w10_members.py --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, members, repo  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402
from wxbot_studio.storage.schema_world import utc_now_iso  # noqa: E402

AUDIT_ACTION = "w10_members"

#: 真实 wxid 的前缀。不是这个前缀的 wxid 都当成「被当成 wxid 用的昵称」。
WXID_PREFIX = "wxid_"


def _real_wxid(wxid) -> bool:
    return str(wxid or "").strip().startswith(WXID_PREFIX)


def nickname_to_wxid(conn, nickname) -> str:
    """昵称 -> 真实 wxid：同名消息里出现最多的那个 wxid_*；推不出来返回空串。"""
    name = str(nickname or "").strip()
    if not name:
        return ""
    row = conn.execute(
        "SELECT sender_wxid, count(*) AS n FROM messages"
        " WHERE sender_name = ? AND sender_wxid LIKE '" + WXID_PREFIX + "%'"
        " GROUP BY sender_wxid ORDER BY n DESC, sender_wxid LIMIT 1",
        (name,),
    ).fetchone()
    return "" if row is None else str(row[0])


def identity_of(conn, row) -> str:
    """一行 Member 的真实身份键。能推就推成 wxid，推不出来按名字单独成组。"""
    wxid = str(row["wxid"] or "").strip()
    if _real_wxid(wxid):
        return wxid
    if wxid:
        derived = nickname_to_wxid(conn, wxid)
        if derived:
            return derived
    name = str(row["display_name"] or "").strip()
    derived = nickname_to_wxid(conn, name)
    if derived:
        return derived
    return "name:" + name


def _score(row) -> tuple:
    """保留者的优先级：真 wxid > 有简介 > id 小（越靠前越该留）。"""
    has_wxid = 1 if _real_wxid(row["wxid"]) else 0
    has_profile = 1 if str(row["profile_summary"] or "").strip() else 0
    return (has_wxid, has_profile, -int(row["object_id"]))


def _active_members(conn):
    rows = []
    for r in conn.execute(
        "SELECT m.object_id, m.scope_id, m.wxid, m.display_name, m.profile_summary"
        "  FROM members m JOIN objects o ON o.id = m.object_id"
        " WHERE o.object_type = 'member' AND o.status = 'active'"
        " ORDER BY m.object_id"
    ):
        rows.append({
            "object_id": int(r[0]),
            "scope_id": int(r[1]),
            "wxid": "" if r[2] is None else str(r[2]),
            "display_name": "" if r[3] is None else str(r[3]),
            "profile_summary": "" if r[4] is None else str(r[4]),
        })
    return rows


def _group_rows(conn, member_object_id):
    return [
        {
            "group_scope_id": int(r[0]),
            "group_nickname": "" if r[1] is None else str(r[1]),
            "group_profile_summary": "" if r[2] is None else str(r[2]),
            "active": int(r[3]),
        }
        for r in conn.execute(
            "SELECT group_scope_id, group_nickname, group_profile_summary, active"
            "  FROM group_members WHERE member_object_id = ? ORDER BY group_scope_id",
            (int(member_object_id),),
        )
    ]


def _author_of(conn, member_object_id):
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT object_id FROM works WHERE author_object_id = ? ORDER BY object_id",
            (int(member_object_id),),
        )
    ]


def plan(conn):
    """返回 {"active_members", "unique_people", "groups", "duplicates", "coverage_before"}。只读。"""
    rows = _active_members(conn)
    buckets = {}
    for row in rows:
        buckets.setdefault(identity_of(conn, row), []).append(row)

    groups = []
    for identity in sorted(buckets):
        group = buckets[identity]
        group.sort(key=_score, reverse=True)
        keeper = group[0]
        entry = {"identity": identity, "keeper": keeper, "losers": []}
        for loser in group[1:]:
            entry["losers"].append({
                **loser,
                "group_rows": _group_rows(conn, loser["object_id"]),
                "authored_works": _author_of(conn, loser["object_id"]),
            })
        groups.append(entry)

    duplicates = [g for g in groups if g["losers"]]

    return {
        "active_members": len(rows),
        "unique_people": len(groups),
        "groups": groups,
        "duplicates": duplicates,
        "card_before": speaker_card_coverage(conn),
    }


def _merge_group_row(conn, *, keeper_id, loser_row, keeper_has_row):
    """把一条 group_members 行搬到保留者名下；保留者已有同一群的行就并字段、软删老行。"""
    now = utc_now_iso()
    group = int(loser_row["group_scope_id"])
    if keeper_has_row:
        conn.execute(
            "UPDATE group_members SET"
            " group_nickname = CASE WHEN group_nickname = '' THEN ? ELSE group_nickname END,"
            " group_profile_summary = CASE WHEN group_profile_summary = '' THEN ?"
            "   ELSE group_profile_summary END,"
            " version = version + 1, updated_at = ?"
            " WHERE group_scope_id = ? AND member_object_id = ?",
            (loser_row["group_nickname"], loser_row["group_profile_summary"], now,
             group, int(keeper_id)),
        )
        conn.execute(
            "UPDATE group_members SET active = 0, version = version + 1, updated_at = ?"
            " WHERE group_scope_id = ? AND member_object_id = ?",
            (now, group, int(loser_row["member_object_id"])),
        )
        return "merged_into_existing"
    conn.execute(
        "UPDATE group_members SET member_object_id = ?, version = version + 1, updated_at = ?"
        " WHERE group_scope_id = ? AND member_object_id = ?",
        (int(keeper_id), now, group, int(loser_row["member_object_id"])),
    )
    return "repointed"


def _add_alias(conn, alias, target_object_id, scope_id):
    exists = conn.execute(
        "SELECT 1 FROM aliases WHERE alias = ? AND target_object_id = ?",
        (alias, int(target_object_id)),
    ).fetchone()
    if exists is not None:
        return False
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, version,"
        " created_at, updated_at) VALUES(?, ?, ?, 'substring', 1, ?, ?)",
        (alias, int(target_object_id), int(scope_id), now, now),
    )
    return True


def apply(conn, result, *, dry_run=False):
    """把重名成员并到保留者名下。返回统计。"""
    stats = {"profiles_copied": 0, "group_rows": [], "works_repointed": 0,
             "aliases_added": [], "archived": []}

    for entry in result["duplicates"]:
        keeper = entry["keeper"]
        keeper_id = int(keeper["object_id"])

        # 1) 简介：保留者没有就从被归档的行里搬过来（搬已有文字，不编）
        if not str(keeper["profile_summary"] or "").strip():
            source = next(
                (l for l in entry["losers"] if str(l["profile_summary"] or "").strip()),
                None,
            )
            if source is not None:
                stats["profiles_copied"] += 1
                if not dry_run:
                    row = conn.execute(
                        "SELECT version FROM objects WHERE id = ?", (keeper_id,)
                    ).fetchone()
                    with repo.transaction(conn):
                        new_version = repo.update_object(
                            conn, keeper_id, int(row[0]),
                            {"profile_summary": source["profile_summary"]},
                        )
                        audit.append(
                            conn, target_object_id=keeper_id,
                            action=AUDIT_ACTION + "_profile",
                            to_version=new_version, from_version=int(row[0]),
                            actor_type="migration", actor_id="tools.w10_members",
                            after={"profile_summary_from": int(source["object_id"])},
                        )
                    keeper["profile_summary"] = source["profile_summary"]

        for loser in entry["losers"]:
            loser_id = int(loser["object_id"])

            # 2) group_members：搬家或软删
            for gm in loser["group_rows"]:
                keeper_has_row = conn.execute(
                    "SELECT 1 FROM group_members WHERE group_scope_id = ? AND member_object_id = ?",
                    (int(gm["group_scope_id"]), keeper_id),
                ).fetchone() is not None
                stats["group_rows"].append({
                    "loser": loser_id, "keeper": keeper_id,
                    "group_scope_id": int(gm["group_scope_id"]),
                    "action": "merged_into_existing" if keeper_has_row else "repointed",
                })
                if not dry_run:
                    _merge_group_row(
                        conn, keeper_id=keeper_id,
                        loser_row={**gm, "member_object_id": loser_id},
                        keeper_has_row=keeper_has_row,
                    )

            # 3) 作品作者指向
            for work_id in loser["authored_works"]:
                stats["works_repointed"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE works SET author_object_id = ? WHERE object_id = ?",
                        (keeper_id, int(work_id)),
                    )

            # 4) 异名补 alias（曾用名之类），目标就是保留者
            loser_name = str(loser["display_name"] or "").strip()
            keeper_name = str(keeper["display_name"] or "").strip()
            if loser_name and loser_name != keeper_name:
                stats["aliases_added"].append({
                    "alias": loser_name, "target_object_id": keeper_id,
                })
                if not dry_run:
                    _add_alias(conn, loser_name, keeper_id, keeper["scope_id"])

            # 5) 归档 + 审计
            stats["archived"].append({
                "object_id": loser_id, "display_name": loser_name,
                "kept": keeper_id, "kept_name": keeper_name,
            })
            if dry_run:
                continue
            row = conn.execute(
                "SELECT version FROM objects WHERE id = ? AND status = 'active'", (loser_id,)
            ).fetchone()
            if row is None:
                continue
            version = int(row[0])
            with repo.transaction(conn):
                repo.archive_object(conn, loser_id, version)
                audit.append(
                    conn, target_object_id=loser_id,
                    action=AUDIT_ACTION,
                    to_version=version + 1, from_version=version,
                    actor_type="migration", actor_id="tools.w10_members",
                    before={"display_name": loser_name, "wxid": loser["wxid"],
                            "status": "active"},
                    after={"status": "archived", "replaced_by": keeper_id,
                           "reason": "同一个人的重复 Member（v3 两套 sender_wxid 编码导致）"},
                )
    return stats


def speaker_card_coverage(conn):
    """按消息条数算：认到人 的有多少、其中认到的 Member **有简介** 的有多少。

    为什么不用「认到人的比例」：两套编码各自都有对应的 Member 行，所以无论合并前后
    都能「认到人」，那个比例永远是 100%，看不出修了什么。真正的问题是**认到的那行是空的**
    ——说话人卡取 profile_summary，空行等于没有卡。
    """
    out = {"messages": 0, "resolved": 0, "with_profile": 0}
    profiles = {
        int(r[0]): bool(str(r[1] or "").strip())
        for r in conn.execute(
            "SELECT m.object_id, m.profile_summary FROM members m"
            " JOIN objects o ON o.id = m.object_id WHERE o.status = 'active'"
        )
    }
    for sender, n in conn.execute(
        "SELECT sender_wxid, count(*) FROM messages GROUP BY sender_wxid"
    ):
        count = int(n)
        out["messages"] += count
        found = members.resolve_member(conn, sender)
        if found is None:
            continue
        out["resolved"] += count
        if profiles.get(int(found), False):
            out["with_profile"] += count
    return out


def _configured_world():
    from wxbot_studio.core.config import load_config
    return Path(load_config().path("paths.world_db"))


def run(*, dry_run=False, world_path=None, json_out=None):
    if world_path is None:
        world_path = _configured_world()
    if not Path(world_path).is_file():
        raise SystemExit("找不到 world.db：" + str(world_path))

    conn = dbmod.connect(Path(world_path), readonly=dry_run)
    try:
        result = plan(conn)
        if json_out:
            Path(json_out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        stats = apply(conn, result, dry_run=dry_run)
        stats.update({
            "dry_run": bool(dry_run),
            "active_members": result["active_members"],
            "unique_people": result["unique_people"],
            "duplicate_groups": len(result["duplicates"]),
            "card_before": result["card_before"],
        })
        return stats
    finally:
        conn.close()


def format_report(stats, *, coverage_after=None):
    lines = []
    before = stats["card_before"]
    lines.append(
        "== 成员 " + str(stats["active_members"]) + " 条 active，其实 "
        + str(stats["unique_people"]) + " 个人；有重复的 " + str(stats["duplicate_groups"]) + " 组 =="
    )
    lines.append("   说话人卡内容覆盖率（按消息条数，认到的人**有简介**才算有效）：")
    lines.append("     合并前  " + _pct(before))
    if coverage_after is not None:
        lines.append("     合并后  " + _pct(coverage_after))
    lines.append("")
    lines.append("== 搬家动作 ==")
    lines.append("   简介补到保留者：" + str(stats["profiles_copied"]) + " 条")
    repointed = sum(1 for r in stats["group_rows"] if r["action"] == "repointed")
    lines.append("   group_members 行：" + str(len(stats["group_rows"])) + " 行（"
                 + str(repointed) + " 改指向 / "
                 + str(len(stats["group_rows"]) - repointed) + " 软删）")
    lines.append("   作品作者指向：" + str(stats["works_repointed"]) + " 处")
    lines.append("   补别名：" + str(len(stats["aliases_added"])) + " 条")
    for item in stats["aliases_added"]:
        lines.append("     " + item["alias"] + " -> #" + str(item["target_object_id"]))
    lines.append("")
    lines.append("== 归档 " + str(len(stats["archived"])) + " 条 ==")
    for item in stats["archived"]:
        lines.append("   #" + str(item["object_id"]) + "  " + item["display_name"]
                     + "  -> 保留 #" + str(item["kept"]) + " " + item["kept_name"])
    return lines


def _pct(cov):
    return (str(cov["with_profile"]) + "/" + str(cov["messages"]) + " = "
            + ("%.1f%%" % (100.0 * cov["with_profile"] / max(1, cov["messages"]))))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W10-C5：成员去重")
    ap.add_argument("--report", action="store_true", help="只普查，不写库")
    ap.add_argument("--dry-run", action="store_true", help="演练，不写库")
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args(argv)

    world_path = Path(args.data_dir) / "world.db" if args.data_dir else None
    dry_run = not args.apply
    stats = run(dry_run=dry_run, world_path=world_path, json_out=args.json_out)

    coverage_after = None
    if not dry_run:
        conn = dbmod.connect(world_path or _configured_world(), readonly=True)
        try:
            coverage_after = speaker_card_coverage(conn)
        finally:
            conn.close()
    for line in format_report(stats, coverage_after=coverage_after):
        print(line)
    prefix = "[dry-run] " if dry_run else ""
    print("")
    print(prefix + ("会归档" if dry_run else "已归档") + " " + str(len(stats["archived"])) + " 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
