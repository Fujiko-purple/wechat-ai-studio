"""tools.run_curator · 人工手动跑一次治理巡检（会真实调用已配置模型，写 pending 提案与运行轨迹）。

用法：
    python tools/run_curator.py --group 2 --days 7
    python tools/run_curator.py --group 2 --account 12 --days 7
    python tools/run_curator.py --group 90000001@chatroom --days 30 --max-steps 6
    python tools/run_curator.py --list-groups

授权与范围：
- 只按目标群当前有效授权确定账号 scope：唯一有效绑定时可省略 --account；目标群有多个有效绑定时，
  必须用 --account 明确指定账号 scope ID。无有效授权、错配、停用或非法的账号 scope 均拒绝，
  且不会创建模型客户端。
- 选定后由 manifest.authorize 复核；只有复核通过才创建模型客户端。
- --list-groups 只列出群，不调用模型，也不创建模型客户端。

索引与降级：
- 仅当配置 paths.index_db 指向已存在、有效且不是 world.db 的索引时，以只读连接交给人工治理会话，
  供重组试查工具使用；绝不写入索引。
- 缺索引或索引无效时不创建任何库，也不暴露重组工具（该次会话明确降级），其余治理工具仍可用。
- 退出时释放 world 与只读 index 连接。

实际运行只写 world 的 `proposals` + `proposal_evidence` + `curator_runs` 轨迹行；
**不写任何正式对象**（ADR-003）——提案必须由人另行审核。
本命令行不提供自动审核、自动送审或自动审批选项；也不自动清理旧提案（保留是为了可审计）。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config  # noqa: E402
from wxbot_studio.curator import agent, manifest  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402
from wxbot_studio.storage import jobs, schema_index  # noqa: E402

_INDEX_TABLES = frozenset(schema_index.TABLES) | frozenset(schema_index.FTS_TABLES)


def _groups(conn):
    """列出所有群作用域：id / wx_group_id / 名字 / 消息数。"""
    return conn.execute(
        "SELECT g.scope_id, g.wx_group_id, g.name,"
        " (SELECT COUNT(*) FROM messages m WHERE m.group_scope_id = g.scope_id) AS messages"
        " FROM groups g ORDER BY messages DESC"
    ).fetchall()


def _resolve_group(conn, token: str) -> int:
    """按 scope_id 或 wx_group_id（或群名片段）找到群作用域 id。"""
    rows = _groups(conn)
    token = str(token).strip()
    for row in rows:
        if token.isdigit() and int(row["scope_id"]) == int(token):
            return int(row["scope_id"])
        if token == str(row["wx_group_id"]):
            return int(row["scope_id"])
    matches = [row for row in rows if token and token in str(row["name"] or "")]
    if len(matches) == 1:
        return int(matches[0]["scope_id"])
    raise SystemExit(
        "找不到群：" + token + "；用 --list-groups 看可选项（按名字匹配时要求唯一命中）"
    )


def _scope_id(raw):
    """只接受十进制正整数文本（或等价的非 bool 整数）；否则视为非法 scope ID。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    else:
        text = str(raw).strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        value = int(text)
    return value if 0 < value < 2**63 else None


def _resolve_run_scope(conn, group_scope_id: int, account_token):
    """按目标群当前有效授权选定 (账号, 群) 范围；失败返回 (None, 拒绝原因)。

    显式 --account 只接受明确的账号 scope ID，且必须当前确实获该群授权；未给 --account 时，
    只对绑定表中经 manifest.authorize 判定仍有效的账号计数：唯一才自动选择，多个要求显式指定。
    """
    group_id = int(group_scope_id)
    if account_token is not None:
        account_id = _scope_id(account_token)
        if account_id is None:
            return None, "无效的 --account：请填写明确的账号 scope ID（正整数）。"
        try:
            scope = manifest.authorize(conn, account_id, group_id)
        except manifest.Problem:
            return None, "账号 scope " + str(account_id) + " 未获目标群的当前有效授权（或授权已失效），已拒绝。"
        try:
            verified = manifest.authorize(conn, scope.account_scope_id, group_id)
        except manifest.Problem:
            return None, "账号与群的当前有效授权在复核时失效，已拒绝。"
        if verified != scope or verified.account_scope_id != account_id or verified.group_scope_id != group_id:
            return None, "账号与群的授权在复核时发生变化，已拒绝。"
        return verified, None

    rows = conn.execute(
        "SELECT account_scope_id FROM account_groups WHERE group_scope_id = ? ORDER BY account_scope_id",
        (group_id,),
    ).fetchall()
    authorized = {}
    for row in rows:
        try:
            candidate = _scope_id(int(row["account_scope_id"]))
        except (TypeError, ValueError):
            continue
        if candidate is None:
            continue
        try:
            scope = manifest.authorize(conn, candidate, group_id)
        except manifest.Problem:
            continue
        if scope.account_scope_id == candidate and scope.group_scope_id == group_id:
            authorized[candidate] = scope
    if not authorized:
        return None, "目标群没有当前有效授权，已拒绝。"
    if len(authorized) > 1:
        choices = ", ".join(str(item) for item in sorted(authorized))
        return None, "目标群存在多个当前有效授权，请用 --account 明确指定账号 scope ID：" + choices
    scope = next(iter(authorized.values()))
    try:
        verified = manifest.authorize(conn, scope.account_scope_id, group_id)
    except manifest.Problem:
        return None, "账号与群的当前有效授权在复核时失效，已拒绝。"
    if verified != scope:
        return None, "账号与群的授权在复核时发生变化，已拒绝。"
    return verified, None


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.samefile(right)
    except OSError:
        try:
            return left.resolve() == right.resolve()
        except OSError:
            return False


def _open_readonly_index(cfg, world_path):
    """只读打开配置内已存在且有效的非 world 索引；否则 (None, 降级原因)。

    不调用任何建库/迁移函数。缺失时不尝试连接；无法以只读有效索引打开时立即关闭且不暴露重组。
    """
    index_path = cfg.path("paths.index_db")
    if index_path is None:
        return None, "未配置 paths.index_db"
    index_path = Path(index_path)
    try:
        if not index_path.is_file():
            return None, "配置的索引不存在或不是文件"
        if _same_file(index_path, Path(world_path)) or index_path.resolve() == Path(world_path).resolve():
            return None, "配置的索引与 world.db 是同一文件"
    except OSError:
        return None, "无法检查配置的索引"

    index = None
    try:
        index = dbmod.connect(index_path, readonly=True)
        index.execute("PRAGMA query_only = ON")
        names = {
            str(row[0]) for row in index.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not _INDEX_TABLES.issubset(names):
            raise ValueError("index schema tables missing")
        if schema_index.applied_version(index) != schema_index.INDEX_SCHEMA_VERSION:
            raise ValueError("index schema version mismatch")
        check = index.execute("PRAGMA quick_check(1)").fetchone()
        if check is None or str(check[0]).lower() != "ok":
            raise ValueError("index integrity check failed")
        return index, None
    except (sqlite3.Error, OSError, ValueError):
        if index is not None:
            try:
                index.close()
            except sqlite3.Error:
                pass
        return None, "配置的索引无法以有效只读方式打开"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="手动跑一次 Curator 治理巡检（仅产待审提案，不自动审核、不自动审批，不改正式对象）"
    )
    ap.add_argument("--config", default=None, help="额外配置文件")
    ap.add_argument("--group", default=None, help="群 scope_id / wx_group_id / 群名片段")
    ap.add_argument("--account", default=None, help="账号 scope ID；目标群有多个有效授权时必须明确指定")
    ap.add_argument("--days", type=float, default=7.0, help="回溯天数（默认 7）")
    ap.add_argument("--max-steps", type=int, default=None, help="覆盖 curator.max_steps（仍受硬上限约束）")
    ap.add_argument("--task", default=None, help="给这轮加一句意图说明（写给模型看的，服务端事实之外）")
    ap.add_argument("--list-groups", action="store_true", help="只列出群，不跑")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    world_path = cfg.path("paths.world_db")
    if world_path is None or not Path(world_path).is_file():
        print("找不到 world.db，先跑 tools/init_db.py", file=sys.stderr)
        return 2

    with ExitStack() as stack:
        conn = stack.enter_context(closing(dbmod.connect(world_path)))
        if args.list_groups:
            for row in _groups(conn):
                print(
                    "scope " + str(row["scope_id"]) + "  " + str(row["wx_group_id"])
                    + "  " + (str(row["name"]) or "（未命名）")
                    + "  " + str(row["messages"]) + " 条"
                )
            return 0

        if not args.group:
            print("需要 --group（用 --list-groups 看可选项）", file=sys.stderr)
            return 2
        group_scope_id = _resolve_group(conn, args.group)
        scope, denied = _resolve_run_scope(conn, group_scope_id, args.account)
        if scope is None:
            print(denied, file=sys.stderr)
            return 2

        index, degraded = _open_readonly_index(cfg, world_path)
        if index is not None:
            stack.callback(index.close)
        else:
            print(
                "注意：重组工具已降级停用（" + str(degraded) + "）；其余治理工具仍可用。",
                file=sys.stderr,
            )

        override = {}
        if args.max_steps is not None:
            override["curator"] = {"max_steps": int(args.max_steps)}
        curator_cfg = agent.config_from_config(cfg) if not override else agent.config_from_config(
            {**cfg.raw, **override}
        )

        now_ms = jobs.current_ms()
        start_ms = now_ms - int(args.days * 24 * 3600 * 1000)
        # 只有前面的范围授权与 manifest.authorize 复核都通过，才允许构造真实模型客户端。
        llm = agent.make_llm_from_config(cfg)
        readiness = cfg.get("llm.providers")
        model_info = (readiness[0].get("model_id") if readiness else "unknown")
        print(
            "跑一次：群 scope=" + str(group_scope_id) + "，账号 scope=" + str(scope.account_scope_id)
            + "，窗口 " + str(args.days) + " 天，模型 " + str(model_info)
        )
        print("上限：" + str(curator_cfg.limits()))

        result = agent.run(
            conn,
            scope_set=scope,
            trigger="manual",
            group_scope_id=group_scope_id,
            time_range=(start_ms, now_ms),
            llm=llm,
            config=curator_cfg,
            task_description=args.task,
            index=index,
        )
        print("")
        print("run_id  : " + str(result.run_id))
        print("status  : " + str(result.status) + ("（" + str(result.reason) + "）" if result.reason else ""))
        print("steps   : " + str(len(result.steps or [])))
        print("提案    : " + str(len(result.proposal_ids or [])) + " 条 " + str(result.proposal_ids or []))
        print("摘要    : " + str(result.summary or "")[:300])
        usage = result.usage or {}
        print("用量    : " + str(usage))
        for step in (result.steps or []):
            print(
                "  - " + str(step.get("phase")) + " / " + str(step.get("tool_name") or "-")
                + "  ok=" + str(step.get("ok")) + "  " + str(step.get("elapsed_ms")) + "ms"
                + ("  " + str(step.get("result_summary"))[:120] if step.get("result_summary") else "")
            )
        return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
