"""tools/w10_entity_types · 按外部判定表给实体补真正的 entity_type + domain（W10-C1）。

## 为什么不是脚本自己判

实体目前的情况是：**entity_type 和 domain 是同一个值**，而且那个值是个大杂烩标签。

    entity_type=KPL资料   domain=KPL资料   333 条
    entity_type=王者英雄   domain=王者英雄    33 条
    entity_type=setting   domain=示例作品05    59 条   ← 只有这一组是对的

语义上 entity_type 该说「这是什么东西」（人 / 队 / 赛事 / 规则 / 概念），
domain 该说「它属于哪个领域」（KPL / 王者荣耀 / 示例作品05）。
「333 条都是一个叫 KPL资料 的类型」等于没有分类 —— 百科页上 333 条挤一格。

但「某条到底是人还是规则」是**读内容才判得了的事**，不是正则能干的。
所以本工具不判，只**执行**一张人工/子代理产出的判定表。

## 判定表格式

JSON 数组，每条三项：

    [{"id": 206, "entity_type": "概念", "reason": "KPL 是什么，名词解释"}, ...]

- id 必须在库里存在且是 active
- entity_type 必须在下方的 CLOSED_TYPES 里（闭集，防止一边跑一边冒出奇怪取值）
- reason 只是记录，不写库

## 守卫

- 表覆盖不全 → 默认拒绝（部分重分类会让旧桶里剩一半，比不做更糟）；真要部分跑加 --allow-partial
- 表里出现库里没有的 id、或该 id 已经不是 from_type → 拒绝并列出
- 一条一事务：改 entity_type + domain、写 audit_logs（action=w10_entity_types，before/after 都留）
- 幂等：第二次跑 0 变更
- 只改 entity_type / domain，**不动 canonical_name / summary / detail / scope**

## 用法

    python tools/w10_entity_types.py --table _kpl_types.json --report
    python tools/w10_entity_types.py --table _kpl_types.json --dry-run
    python tools/w10_entity_types.py --table _kpl_types.json --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402

AUDIT_ACTION = "w10_entity_types"

#: 闭集：entity_type 只准取这几个。加值要改这里，别在数据里悄悄冒新词。
CLOSED_TYPES = (
    "人物",   # 具体的人：选手、教练、解说、联盟负责人
    "战队",   # 具体的队伍 / 俱乐部
    "赛事",   # 具体的比赛或赛事体系
    "规则",   # 赛制、流程、机制条款
    "概念",   # 术语、定义、组织、历史沿革、名词解释
)

#: 默认把 from_type 那一桶的 domain 换成什么领域标签。
DEFAULT_DOMAIN = "KPL"

#: 默认要重分类的旧类型。
DEFAULT_FROM_TYPE = "KPL资料"


class TableError(Exception):
    """判定表本身不合格。"""


def load_table(path) -> list[dict]:
    """读判定表并做结构校验（不查库）。"""
    text = Path(path).read_text(encoding="utf-8")
    try:
        rows = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TableError("判定表不是合法 JSON：" + str(exc)) from exc
    if not isinstance(rows, list) or not rows:
        raise TableError("判定表必须是非空数组")
    out = []
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise TableError("第 " + str(index) + " 条不是对象")
        try:
            object_id = int(row["id"])
        except (KeyError, TypeError, ValueError):
            raise TableError("第 " + str(index) + " 条缺合法 id") from None
        entity_type = str(row.get("entity_type") or "").strip()
        if entity_type not in CLOSED_TYPES:
            raise TableError(
                "第 " + str(index) + " 条（id=" + str(object_id) + "）的 entity_type="
                + repr(entity_type) + " 不在闭集 " + "/".join(CLOSED_TYPES)
            )
        if object_id in seen:
            raise TableError("判定表里 id=" + str(object_id) + " 重复")
        seen.add(object_id)
        out.append({
            "id": object_id,
            "entity_type": entity_type,
            "reason": str(row.get("reason") or "").strip(),
        })
    return out


def _target_rows(conn, from_type):
    return [
        {
            "object_id": int(r[0]),
            "version": int(r[1]),
            "canonical_name": str(r[2]),
            "entity_type": str(r[3]),
            "domain": "" if r[4] is None else str(r[4]),
        }
        for r in conn.execute(
            "SELECT e.object_id, o.version, e.canonical_name, e.entity_type, e.domain"
            "  FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE o.object_type = 'entity' AND o.status = 'active' AND e.entity_type = ?"
            " ORDER BY e.object_id",
            (str(from_type),),
        )
    ]


def plan(conn, table, *, from_type=DEFAULT_FROM_TYPE, to_domain=DEFAULT_DOMAIN,
         allow_partial=False):
    """返回 {"targets", "changes", "problems", "unchanged"}；只读。

    幂等靠这一条：表里的 id 如果**已经是目标值**，算 unchanged（跳过）而不是问题，
    否则第二次跑会把上一趟刚改好的行当成错误报出来。
    已存在、但既不是 from_type 也不是目标值 → 仍然算出问题（说明表和库对不上，不猜）。
    """
    targets = _target_rows(conn, from_type)
    by_id = {t["object_id"]: t for t in targets}
    changes = []
    problems = []
    unchanged = []
    for row in table:
        target = by_id.get(row["id"])
        if target is None:
            existing = _entity_row(conn, row["id"])
            if existing is None:
                problems.append("id=" + str(row["id"]) + " 不是 active 的 entity")
            elif (existing["entity_type"] == row["entity_type"]
                  and existing["domain"] == to_domain):
                unchanged.append(existing)
            else:
                problems.append(
                    "id=" + str(row["id"]) + " 现在是 entity_type="
                    + existing["entity_type"] + "/domain=" + existing["domain"]
                    + "，既不是 " + from_type + " 也不是目标值"
                )
            continue
        if target["entity_type"] == row["entity_type"] and target["domain"] == to_domain:
            unchanged.append(target)
            continue
        changes.append({**target, "new_entity_type": row["entity_type"],
                        "new_domain": to_domain, "reason": row["reason"]})

    covered = {c["object_id"] for c in changes} | {t["object_id"] for t in unchanged}
    missing = [t for t in targets if t["object_id"] not in covered]
    if missing and not allow_partial:
        problems.append(
            "判定表没覆盖 "
            + str(len(missing)) + " 条未改动的 " + from_type + " 实体（例如 #"
            + ", #".join(str(t["object_id"]) for t in missing[:5])
            + "）；默认拒绝部分重分类，要部分跑加 --allow-partial"
        )
    return {
        "targets": len(targets),
        "changes": changes,
        "unchanged": unchanged,
        "missing": missing,
        "problems": problems,
        "distribution": Counter(c["new_entity_type"] for c in changes),
    }


def _entity_row(conn, object_id):
    """按 id 取一条 active 实体（不管 entity_type）；认不出返回 None。"""
    row = conn.execute(
        "SELECT e.object_id, o.version, e.canonical_name, e.entity_type, e.domain"
        "  FROM entities e JOIN objects o ON o.id = e.object_id"
        " WHERE o.object_type = 'entity' AND o.status = 'active' AND e.object_id = ?",
        (int(object_id),),
    ).fetchone()
    if row is None:
        return None
    return {
        "object_id": int(row[0]),
        "version": int(row[1]),
        "canonical_name": str(row[2]),
        "entity_type": str(row[3]),
        "domain": "" if row[4] is None else str(row[4]),
    }


def apply(conn, result):
    """逐条改 entity_type + domain（一条一事务 + 一条审计）。返回改动清单。"""
    changed = []
    for item in result["changes"]:
        row = conn.execute(
            "SELECT version FROM objects WHERE id = ? AND status = 'active'",
            (int(item["object_id"]),),
        ).fetchone()
        if row is None:
            continue
        version = int(row[0])
        with repo.transaction(conn):
            new_version = repo.update_object(
                conn, int(item["object_id"]), version,
                {"entity_type": item["new_entity_type"], "domain": item["new_domain"]},
            )
            audit.append(
                conn,
                target_object_id=int(item["object_id"]),
                action=AUDIT_ACTION,
                to_version=new_version,
                from_version=version,
                actor_type="migration",
                actor_id="tools.w10_entity_types",
                before={"entity_type": item["entity_type"], "domain": item["domain"]},
                after={"entity_type": item["new_entity_type"],
                       "domain": item["new_domain"], "reason": item["reason"]},
            )
        changed.append(item)
    return changed


def run(*, table_path, dry_run=False, from_type=DEFAULT_FROM_TYPE,
        to_domain=DEFAULT_DOMAIN, allow_partial=False, world_path=None, json_out=None):
    table = load_table(table_path)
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
        result = plan(conn, table, from_type=from_type, to_domain=to_domain,
                      allow_partial=allow_partial)
        if json_out:
            Path(json_out).write_text(
                json.dumps(
                    {k: v for k, v in result.items() if k != "distribution"}
                    | {"distribution": dict(result["distribution"])},
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
        stats = {
            "dry_run": bool(dry_run),
            "table_rows": len(table),
            "targets": result["targets"],
            "planned": len(result["changes"]),
            "changed": 0,
            "unchanged": len(result["unchanged"]),
            "missing": len(result["missing"]),
            "problems": list(result["problems"]),
            "distribution": dict(result["distribution"]),
        }
        if not result["problems"] and not dry_run and result["changes"]:
            stats["changed"] = len(apply(conn, result))
        elif dry_run:
            stats["changed"] = len(result["changes"])
        return stats
    finally:
        conn.close()


def format_report(stats):
    lines = ["== 判定表 " + str(stats["table_rows"]) + " 条；库里待分类 "
             + str(stats["targets"]) + " 条 =="]
    lines.append("   计划改 " + str(stats["planned"]) + " 条，已一致跳过 "
                 + str(stats["unchanged"]) + " 条，表未覆盖 " + str(stats["missing"]) + " 条")
    if stats["distribution"]:
        lines.append("   分类结果：" + "、".join(
            k + " " + str(v) for k, v in sorted(stats["distribution"].items(),
                                                key=lambda kv: -kv[1])
        ))
    if stats["problems"]:
        lines.append("")
        lines.append("== 问题 " + str(len(stats["problems"])) + " 条（一条都不写库） ==")
        for item in stats["problems"]:
            lines.append("   " + item)
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W10-C1：按判定表补 entity_type + domain")
    ap.add_argument("--table", required=True, help="判定表 JSON 路径")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--from-type", default=DEFAULT_FROM_TYPE)
    ap.add_argument("--to-domain", default=DEFAULT_DOMAIN)
    ap.add_argument("--allow-partial", action="store_true")
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args(argv)

    world_path = Path(args.data_dir) / "world.db" if args.data_dir else None
    dry_run = not args.apply
    try:
        stats = run(
            table_path=args.table,
            dry_run=dry_run,
            from_type=args.from_type,
            to_domain=args.to_domain,
            allow_partial=args.allow_partial,
            world_path=world_path,
            json_out=args.json_out,
        )
    except TableError as exc:
        print("判定表不合格：" + str(exc), file=sys.stderr)
        return 2

    for line in format_report(stats):
        print(line)
    if stats["problems"]:
        return 1
    prefix = "[dry-run] " if dry_run else ""
    print("")
    print(prefix + ("会改" if dry_run else "已改") + " " + str(stats["changed"]) + " 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
