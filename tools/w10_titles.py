"""tools.w10_titles · 作品标题清洗（W10-C2）。

v3 迁移过来的 114 条作品标题有三种毛病，必须分开处理——能用规则修的才用规则修，
**修不了的只报告、不猜**（G19：标题本身就是正文片段的对象，宁可留着也不编一个标题）。

一、机械可修（--apply 会改）

| 规则 | 动作 | 依据 |
| --- | --- | --- |
| N1 | 把尾部括号里的类型词（诗词）（小说）从标题里摘出来 | 类型有 work_type 列，标题里不该再写一遍；摘出来的词记进审计 |
| N2 | 整条被书名号包住时脱壳 | 114 条里多数本来没壳，带壳的全是 v3 导入残留 |
| N3 | 折叠连续空白、去首尾空白 | — |
| N4 | 收紧中点号两侧空白（A· B -> A·B） | 与库内 A·B 的多数写法统一 |

N1 只认白名单，括号里必须**正好**是类型词才摘。像 《安君》（代笔文章·主题「诚信」）
括号里不是类型而是来源说明，**不动**；《天元杂章》· 总览 这种半包书名号，**不动**。
摘下来的类型词**不改 work_type**——标题清洗和类型判定是两件事。

二、只报告（--report，一行不改）

| 类别 | 意思 |
| --- | --- |
| body_text | 标题是正文片段（超 25 字、无标题壳） |
| truncated_quote | 以引号开头且不超 15 字，v3 把对话截断成了标题 |
| chapter_like | 第N章 / 上半部分 之类，其实是章节不是作品 |
| structural | X·总览、X·作者档案 这类结构页 |
| decorated | 含 ** 或 【】 的排版残留 |
| genre_conflict | 标题里标的类型与 work_type 列不一致（标了诗词但列里是 novel/other） |
| duplicate | 归一后与另一条 active 作品重名 |
| empty | 标题为空 |

三、--archive-dups（单独开）

只有「归一后重名」且**空壳**（0 章 / 0 来源 / 0 关系 / 0 别名）的那条会被归档，
保留有内容的那条，并在审计里写明指向。

每条改动都写 audit_logs（action='w10_titles'，before/after 存原/新标题），
走 repo.update_object 所以 version 递增、outbox 也记一笔，索引能看见。

用法：
    python tools/w10_titles.py --report
    python tools/w10_titles.py --dry-run --sample 8
    python tools/w10_titles.py --apply
    python tools/w10_titles.py --archive-dups --dry-run
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402

#: N1 白名单：括号里的词命中本 work_type 的集合才脱。
GENRE_SUFFIX = {
    "poem": frozenset({"诗词", "诗", "诗歌", "古体诗", "近体诗", "词"}),
    "novel": frozenset({"小说", "长篇", "短篇", "长篇连载", "微小说"}),
}

AUDIT_ACTION = "w10_titles"

#: 报告用阈值。
BODY_TEXT_MIN_LEN = 26
TRUNCATED_MAX_LEN = 15

#: 「第二章往日众生」这种带正题的也算章节标题，所以只匹配前缀。
CHAPTER_PREFIX = re.compile(r"^第[一二三四五六七八九十百千零〇0-9]+[章节回卷]")

#: 这几个是整条就一个词，必须全等（否则「下半部分剧情」会被误伤）。
CHAPTER_EXACT = frozenset({
    "上半部分", "下半部分", "上篇", "下篇", "续篇", "未完", "番外",
    "上半", "下半", "续", "完",
})

STRUCTURAL_TAILS = (
    "总览", "设定", "核心设定", "作者档案", "彩蛋暗线", "人物档案", "角色档案", "设定集",
)

QUOTE_HEADS = ("\u201c", "\u300c", "\u300e", "\"", "\u2018")
QUOTE_TAILS = ("\u201d", "\u300d", "\u300f", "\"", "\u2019")

OPEN_TITLE = "\u300a"
CLOSE_TITLE = "\u300b"
FULL_LPAREN = "\uff08"
FULL_RPAREN = "\uff09"
MIDDLE_DOT = "\u00b7"


#: 括号里的类型词 -> work_type，用来判断「标注跟列一致不一致」。
GENRE_TO_TYPE = {}
for _wt, _genres in GENRE_SUFFIX.items():
    for _g in _genres:
        GENRE_TO_TYPE[_g] = _wt

_ALL_GENRES = "|".join(sorted((re.escape(g) for g in GENRE_TO_TYPE), key=len, reverse=True))
_GENRE_SUFFIX_RE = re.compile(
    r"\s*" + FULL_LPAREN + r"\s*(" + _ALL_GENRES + r")\s*" + FULL_RPAREN + r"\s*$"
)


def split_genre(title):
    """(去掉尾部类型标注后的标题, 那个类型词或 None)。原文只有括号时原样返回。"""
    text = "" if title is None else str(title)
    match = _GENRE_SUFFIX_RE.search(text)
    if match is None:
        return text, None
    stripped = text[: match.start()]
    if not stripped.strip():
        return text, None
    return stripped, match.group(1)


def normalize_title(title):
    """按 N1→N4 返回 (新标题, 生效规则列表, 被脱掉的类型词或 None)。

    原文不变时返回 (title, [], None)。
    """
    original = "" if title is None else str(title)
    body = original
    rules = []

    # N1：尾部括号里的类型词搬到 work_type 去（不是丢弃——审计里留底）
    stripped, genre = split_genre(body)
    if genre is not None:
        body = stripped.strip()
        rules.append("N1")

    # N2：整条被书名号包住才脱壳；半包的（《X》· 总览）不动
    if len(body) >= 2 and body.startswith(OPEN_TITLE) and body.endswith(CLOSE_TITLE):
        inner = body[1:-1].strip()
        if inner:
            body = inner
            rules.append("N2")

    # N3：折叠空白
    folded = re.sub(r"\s+", " ", body).strip()
    if folded != body:
        body = folded
        rules.append("N3")

    # N4：收紧中点号两侧空白
    tight = re.sub(r"\s*" + MIDDLE_DOT + r"\s*", MIDDLE_DOT, body)
    if tight != body:
        body = tight
        rules.append("N4")

    if body == original:
        return original, [], None
    return body, rules, genre


def classify(title, work_type):
    """返回该标题的问题码列表（可为空）。只判定，不修改。"""
    text = "" if title is None else str(title)
    stripped = text.strip()
    if not stripped:
        return ["empty"]

    codes = []
    if "**" in text or "\u3010" in text:
        codes.append("decorated")

    if CHAPTER_PREFIX.match(stripped) or stripped in CHAPTER_EXACT:
        codes.append("chapter_like")

    if MIDDLE_DOT in stripped and stripped.endswith(STRUCTURAL_TAILS):
        codes.append("structural")

    bare = stripped
    if bare.startswith(OPEN_TITLE) and bare.endswith(CLOSE_TITLE):
        bare = bare[1:-1].strip()
    if len(bare) > BODY_TEXT_MIN_LEN and "chapter_like" not in codes:
        codes.append("body_text")

    if (
        len(stripped) <= TRUNCATED_MAX_LEN
        and stripped.startswith(QUOTE_HEADS)
        and not stripped.endswith(QUOTE_TAILS)
    ):
        codes.append("truncated_quote")

    return codes


def _active_works(conn):
    sql = (
        "SELECT o.id, o.version, o.scope_id, w.title, w.work_type"
        "  FROM objects o"
        "  JOIN works w ON w.object_id = o.id AND w.object_type = o.object_type"
        " WHERE o.object_type = 'work' AND o.status = 'active'"
        " ORDER BY o.id"
    )
    rows = []
    for r in conn.execute(sql):
        rows.append({
            "object_id": int(r[0]),
            "version": int(r[1]),
            "scope_id": int(r[2]),
            "title": "" if r[3] is None else str(r[3]),
            "work_type": "" if r[4] is None else str(r[4]),
        })
    return rows


def _count(conn, sql, params):
    return int(conn.execute(sql, params).fetchone()[0])


def _shell_counters(conn, object_id):
    """返回 (章, 来源, 关系, 别名) 四元组，用来判一条重名是不是空壳。"""
    oid = int(object_id)
    return (
        _count(conn, "SELECT count(*) FROM chapters WHERE work_object_id = ?", (oid,)),
        _count(conn, "SELECT count(*) FROM object_sources WHERE object_id = ?", (oid,)),
        _count(
            conn,
            "SELECT count(*) FROM links WHERE src_object_id = ? OR dst_object_id = ?",
            (oid, oid),
        ),
        _count(conn, "SELECT count(*) FROM aliases WHERE target_object_id = ?", (oid,)),
    )


def plan(conn):
    """返回 {"total", "renames", "issues", "duplicates"}；全部只读。"""
    works = _active_works(conn)
    renames = []
    issues = []
    seen = {}
    for w in works:
        new_title, rules, genre = normalize_title(w["title"])
        if new_title != w["title"]:
            renames.append({**w, "new_title": new_title, "rules": rules})
        codes = classify(new_title, w["work_type"])
        if genre is not None and GENRE_TO_TYPE[genre] != w["work_type"]:
            # 标题自称是诗词，列里却是 novel / other —— 不猜哪个对，只报出来
            codes.append("genre_conflict")
        if codes:
            issues.append({
                **w,
                "codes": codes,
                "normalized": new_title,
                "genre": genre,
                "genre_type": GENRE_TO_TYPE[genre] if genre is not None else None,
            })
        seen.setdefault(new_title, []).append(w)

    duplicates = []
    for title in sorted(seen):
        group = seen[title]
        if len(group) < 2 or not title:
            continue
        detailed = []
        for w in group:
            chapters, sources, links, aliases = _shell_counters(conn, w["object_id"])
            detailed.append({
                "object_id": w["object_id"],
                "title": w["title"],
                "chapters": chapters,
                "sources": sources,
                "links": links,
                "aliases": aliases,
                "empty": chapters + sources + links + aliases == 0,
            })
        detailed.sort(key=lambda d: (d["empty"], -d["chapters"], d["object_id"]))
        duplicates.append({"title": title, "members": detailed})

    return {
        "total": len(works),
        "renames": renames,
        "issues": issues,
        "duplicates": duplicates,
    }


def apply_renames(conn, renames):
    """逐条改标题（每条一个事务 + 一条审计）。返回实际改动的清单。"""
    changed = []
    for item in renames:
        _, _, genre = normalize_title(item["title"])
        row = conn.execute(
            "SELECT version FROM objects WHERE id = ? AND status = 'active'",
            (int(item["object_id"]),),
        ).fetchone()
        if row is None:
            continue
        version = int(row[0])
        with repo.transaction(conn):
            new_version = repo.update_object(
                conn, int(item["object_id"]), version, {"title": item["new_title"]}
            )
            audit.append(
                conn,
                target_object_id=int(item["object_id"]),
                action=AUDIT_ACTION,
                to_version=new_version,
                from_version=version,
                actor_type="migration",
                actor_id="tools.w10_titles",
                before={"title": item["title"]},
                after={
                    "title": item["new_title"],
                    "rules": item["rules"],
                    # 从标题里摘出来的类型词留底，别让它凭空消失
                    "stripped_genre": genre,
                },
            )
        changed.append(item)
    return changed


def _dup_pending(duplicates):
    """不写库时，算出会被归档的空壳重名清单。"""
    pending = []
    for group in duplicates:
        keeper = group["members"][0]
        if keeper["empty"]:
            continue
        for member in group["members"][1:]:
            if not member["empty"]:
                continue
            pending.append({
                "object_id": member["object_id"],
                "title": member["title"],
                "keeper_id": keeper["object_id"],
                "keeper_title": keeper["title"],
            })
    return pending


def archive_dups(conn, duplicates):
    """把重名组里「空壳」的归档，保住有内容的那条。返回归档清单。"""
    archived = []
    for item in _dup_pending(duplicates):
        row = conn.execute(
            "SELECT version FROM objects WHERE id = ? AND status = 'active'",
            (int(item["object_id"]),),
        ).fetchone()
        if row is None:
            continue
        version = int(row[0])
        with repo.transaction(conn):
            repo.archive_object(conn, item["object_id"], version)
            audit.append(
                conn,
                target_object_id=int(item["object_id"]),
                action=AUDIT_ACTION + "_dup",
                to_version=version + 1,
                from_version=version,
                actor_type="migration",
                actor_id="tools.w10_titles",
                before={"title": item["title"], "status": "active"},
                after={
                    "status": "archived",
                    "replaced_by": int(item["keeper_id"]),
                    "note": "归一后与 #" + str(item["keeper_id"]) + " 重名且无任何内容，"
                            "归档并保留有内容的那条",
                },
            )
        archived.append(item)
    return archived


def run(*, dry_run=False, archive_dups_flag=False, sample=0, world_path=None, json_out=None):
    """普查 +（可选）改标题 +（可选）归档空壳重名。返回统计字典。"""
    if world_path is None:
        from wxbot_studio.core.config import load_config
        configured = load_config().path("paths.world_db")
        if configured is None:
            raise SystemExit("配置缺 paths.world_db")
        world_path = Path(configured)
    if not Path(world_path).is_file():
        raise SystemExit("找不到 world.db：" + str(world_path))

    conn = dbmod.connect(Path(world_path), readonly=dry_run)
    try:
        result = plan(conn)
        if json_out:
            Path(json_out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        stats = {
            "dry_run": bool(dry_run),
            "total": result["total"],
            "planned_renames": len(result["renames"]),
            "renamed": 0,
            "issues": result["issues"],
            "duplicates": result["duplicates"],
            "rename_samples": [],
            "archived": [],
        }
        for item in (result["renames"][:sample] if sample else []):
            stats["rename_samples"].append(
                "#" + str(item["object_id"]) + "  " + item["title"] + "  ->  "
                + item["new_title"] + "  [" + "+".join(item["rules"]) + "]"
            )

        if dry_run:
            stats["renamed"] = len(result["renames"])
        elif result["renames"]:
            stats["renamed"] = len(apply_renames(conn, result["renames"]))

        if archive_dups_flag:
            if dry_run:
                stats["archived"] = _dup_pending(result["duplicates"])
            else:
                stats["archived"] = archive_dups(conn, result["duplicates"])
        return stats
    finally:
        conn.close()


def format_report(stats, sample=3):
    """把 run() 的统计渲染成便于人读的文本行。"""
    issues = stats["issues"]
    buckets = {}
    for issue in issues:
        for code in issue["codes"]:
            buckets.setdefault(code, []).append(issue)

    lines = ["== " + str(stats["total"]) + " 条 active 作品，其中 "
             + str(len(issues)) + " 条有问题 =="]
    for code in sorted(buckets):
        rows = buckets[code]
        lines.append("  [" + code + "] " + str(len(rows)) + " 条")
        for item in rows[:sample]:
            lines.append("     #" + str(item["object_id"]) + "  " + item["normalized"])
        if len(rows) > sample:
            lines.append("     …还有 " + str(len(rows) - sample) + " 条")

    lines.append("")
    lines.append("== 机械可修 " + str(stats["planned_renames"]) + " 条 ==")
    if not stats["rename_samples"]:
        lines.append("  （--sample 0，未打印明细）")
    for line in stats["rename_samples"]:
        lines.append("  " + line)

    lines.append("")
    lines.append("== 归一后重名 " + str(len(stats["duplicates"])) + " 组 ==")
    for group in stats["duplicates"]:
        lines.append("  " + group["title"])
        for member in group["members"]:
            lines.append(
                "     #" + str(member["object_id"]) + "  " + member["title"]
                + "  | 章" + str(member["chapters"]) + " 来源" + str(member["sources"])
                + " 关系" + str(member["links"]) + " 别名" + str(member["aliases"])
                + ("  ← 空壳" if member["empty"] else "  ← 保留")
            )
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W10-C2：作品标题清洗")
    ap.add_argument("--report", action="store_true", help="只普查，不写库")
    ap.add_argument("--dry-run", action="store_true", help="演练：列出将改的，不写库")
    ap.add_argument("--apply", action="store_true", help="真正写库")
    ap.add_argument("--archive-dups", action="store_true", help="顺带归档空壳重名")
    ap.add_argument("--sample", type=int, default=3)
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--data-dir", default=None,
                    help="数据目录（内含 world.db）；不给则读配置")
    args = ap.parse_args(argv)

    world_path = None
    if args.data_dir:
        world_path = Path(args.data_dir) / "world.db"
    dry_run = not args.apply
    stats = run(
        dry_run=dry_run,
        archive_dups_flag=args.archive_dups,
        sample=args.sample,
        world_path=world_path,
        json_out=args.json_out,
    )
    for line in format_report(stats, sample=args.sample):
        print(line)
    print("")
    prefix = "[dry-run] " if dry_run else ""
    print(prefix + ("会改" if dry_run else "已改") + "标题 " + str(stats["renamed"]) + " 条")
    if args.archive_dups:
        print(prefix + ("会归档" if dry_run else "已归档") + "空壳重名 "
              + str(len(stats["archived"])) + " 条")
        for item in stats["archived"]:
            print("   #" + str(item["object_id"]) + "  " + item["title"]
                  + "  -> 保留 #" + str(item["keeper_id"]) + " " + item["keeper_title"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
