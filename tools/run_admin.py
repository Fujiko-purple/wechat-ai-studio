"""tools.run_admin · 启动管理台（本机单人自用）。

用法：
    python tools/run_admin.py --text-copy --check-only  # 仅核对当前快照与路由
    python tools/run_admin.py --text-copy --ask-key     # 本机全文副本
    python tools/run_admin.py                      # 原配置
    python tools/run_admin.py --port 8890
    python tools/run_admin.py --host 0.0.0.0       # 必须先配 admin.access_token
    python tools/run_admin.py --offline-govern --config 外部实例配置  # 仅浏览和手动治理副本

为什么单独一个脚本：`serve` 要 app 实例，而 app 需要配置与安全策略；
把「读取配置 → 校验策略 → 起服务」放在一处，避免每次手写三段代码。
注意：启动管理台及已授权的后台任务控制器；独立接入默认停止，须逐群显式开始，只做本机接收或禁发预演，不连接真实微信发送端。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
import sys
from pathlib import Path

from yaml import YAMLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin import offline  # noqa: E402
from wxbot_studio.admin.security import (  # noqa: E402
    AdminSecurityError,
    AdminSecurityPolicy,
    is_loopback,
)
from wxbot_studio.core.config import Config, ConfigError, deep_merge, load_config  # noqa: E402


from wxbot_studio.search import index_integrity
from wxbot_studio.storage import db, schema_index


def _check_explicit_index(world, index):
    """Refuse an unrelated SQLite file before the admin process can open it for single-item sync."""
    if (
        not index.is_file()
        or not world
        or not world.is_file()
        or world.samefile(index)
        or any(
            "wechat-ai-bot-v3" in (part.casefold() for part in p.resolve().parts)
            for p in (world, index)
        )
    ):
        raise ValueError("需要独立的 Studio 检索索引。")
    with (
        closing(db.connect(world, readonly=True)) as w,
        closing(db.connect(index, readonly=True)) as ix,
    ):
        status = index_integrity.check_index_integrity(ix, w)
        meta = schema_index.meta(ix)
        cursor = meta.get("synced_seq", "")
        high = w.execute("SELECT COALESCE(MAX(seq),0) FROM outbox_events").fetchone()[0]
        if not status["ok"] or not cursor.isdigit() or int(cursor) > high:
            raise ValueError("副本结构或同步位置与当前数据不匹配。")
        if meta.get("build_mode") == "studio_text_copy":
            if (
                status["stats"]["embeddings"]
                or meta.get("embedding_mode") != "disabled"
            ):
                raise ValueError("全文副本模式与实际向量数据不符。")
            return "独立全文副本"
        return "指定索引"


def _find_text_copy(world):
    """Only auto-select fully checked, independent files in Studio's own data directory."""
    if __package__:
        from .build_text_index import verify_snapshot
    else:
        from build_text_index import verify_snapshot

    if (
        world is None
        or not world.is_file()
        or world.name != "world.db"
        or "wechat-ai-bot-v3" in (p.casefold() for p in world.resolve().parts)
    ):
        raise ValueError("缺少独立的 Studio 世界库。")
    base = world.resolve().parent
    candidates = sorted(
        base.glob("text-*/index.db"),
        key=lambda p: (p.stat().st_mtime_ns, p.name, str(p)),
        reverse=True,
    )
    for candidate in candidates:
        try:
            if (
                candidate.resolve() != candidate
                or candidate.stat().st_nlink != 1
                or _check_explicit_index(world, candidate) != "独立全文副本"
            ):
                continue
            stats = verify_snapshot(world, candidate)
            return candidate, stats
        except (sqlite3.Error, ValueError, OSError):
            continue
    raise ValueError("未找到与当前消息、知识版本和正文一致的独立全文副本。")


def _ask_gateway_key():
    if os.environ.get("STUDIO_EVAL_KEY") or not sys.stdin or not sys.stdin.isatty():
        return
    from getpass import getpass, GetPassWarning
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            value = getpass(
                "可选输入本机网关密钥（不回显，不写入文件）。直接回车仅用本地功能。\n"
            ).strip()
        except (EOFError, GetPassWarning):
            print("无法安全读取输入，继续使用本地功能。")
            return
    if value:
        os.environ["STUDIO_EVAL_KEY"] = value


def _configured_gateway(cfg):
    """Use only credentials already assigned to the exact loopback evaluation endpoint."""
    entries = cfg.get("llm.providers", []) or []
    if not isinstance(entries, list):
        return False
    keys = {
        p["api_key"]
        for p in entries
        if isinstance(p, dict)
        and isinstance(p.get("base_url"), str)
        and p["base_url"].rstrip("/") == "http://127.0.0.1:7863/v1"
        and isinstance(p.get("api_key"), str)
        and p["api_key"].strip()
    }
    if len(keys) != 1:
        return False
    key = keys.pop()
    if os.environ.get("STUDIO_EVAL_KEY") not in (None, "", key) or "\0" in key:
        return False
    os.environ["STUDIO_EVAL_KEY"] = key
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="启动 wxbot-studio 管理台")
    ap.add_argument("--host", default=None, help="监听地址；默认取 admin.host")
    ap.add_argument(
        "--port", type=int, default=None, help="监听端口；默认取 admin.port"
    )
    ap.add_argument(
        "--config", default=None, help="额外配置文件（叠加在 config.local.yaml 之上）"
    )
    ap.add_argument(
        "--offline-govern", action="store_true",
        help="仅在本机开放仓库外副本的浏览、手动治理与审核，不启动接入、投递或自动任务",
    )
    indices = ap.add_mutually_exclusive_group()
    indices.add_argument(
        "--text-copy",
        action="store_true",
        help="核对 Studio 数据目录内的全文副本并使用最近可用的一份",
    )
    ap.add_argument(
        "--check-only",
        action="store_true",
        help="只核对本次配置与管理台路由，不启动服务",
    )
    gateway = ap.add_mutually_exclusive_group()
    gateway.add_argument(
        "--configured-gateway",
        action="store_true",
        help="本机管理台本次沿用 Studio 为 127.0.0.1:7863/v1 配置的唯一密钥",
    )
    gateway.add_argument(
        "--ask-key",
        action="store_true",
        help="交互启动时可选输入本机网关密钥，仅本进程有效",
    )
    indices.add_argument(
        "--index-db",
        type=Path,
        help="本次管理台使用的 Studio 检索索引副本，不改默认配置",
    )
    ap.add_argument("--list-gateway-models", action="store_true",
                    help="从指定的本机反代读取模型 ID，需搭配 --configured-gateway。")
    args = ap.parse_args(argv)
    if args.list_gateway_models and not args.configured_gateway:
        ap.error("--list-gateway-models 需与 --configured-gateway 一起使用。")

    if args.offline_govern:
        if not args.config or not Path(args.config).is_absolute():
            ap.error("--offline-govern 需要 --config 指定仓库外实例配置的绝对路径。")
        if args.list_gateway_models:
            ap.error("离线治理不在启动时请求网关模型清单。")
        try:
            source = offline.external_file(Path(args.config))
            cfg = load_config(source, base_dir=ROOT, include_local=False)
            offline.check_bind(args.host if args.host is not None else cfg.get("admin.host", "127.0.0.1"))
            # Validate before --text-copy / --index-db can open a database.
            offline.external_file(cfg.path("paths.world_db"))
            if args.index_db is not None:
                offline.external_file(args.index_db)
        except AdminSecurityError as exc:
            ap.error(str(exc))
        except (ConfigError, YAMLError, ValueError, OSError, RuntimeError):
            # YAML errors may contain the original credential line.
            ap.error("请检查仓库外离线配置的文件格式与路径。")
    else:
        cfg = load_config(args.config)
    override = {}
    if args.host is not None:
        override.setdefault("admin", {})["host"] = args.host
    if args.port is not None:
        override.setdefault("admin", {})["port"] = int(args.port)
    if args.text_copy:
        try:
            print("正在只读核对 Studio 全文副本…", flush=True)
            index, stats = _find_text_copy(cfg.path("paths.world_db"))
        except (sqlite3.Error, ValueError, OSError):
            ap.error(
                "请先用 python tools/build_text_index.py --data-dir data 创建当前全文副本。"
                "如有未同步提案，可通过 --index-db 指定原副本进入审核页处理。"
            )
        print(
            f"使用 {index.parent.name}/index.db，核对 {stats['messages']:,} 条消息和 {stats['chunks']:,} 个知识片段。"
        )
        override.setdefault("paths", {})["index_db"] = str(index)
    if args.index_db is not None:
        index = args.index_db.resolve()
        world = cfg.path("paths.world_db")
        try:
            mode = _check_explicit_index(world, index)
        except (sqlite3.Error, ValueError, OSError):
            ap.error("请提供已核验、与当前 Studio 配套的独立检索索引。")
        print("本次检索使用" + mode + "，配置文件未改。")
        override.setdefault("paths", {})["index_db"] = str(index)
    if override:
        cfg = Config(
            raw=deep_merge(cfg.raw, override),
            sources=cfg.sources,
            base_dir=cfg.base_dir,
        )

    try:
        policy = AdminSecurityPolicy.from_config(cfg)
    except AdminSecurityError as exc:
        print("启动被拒绝：" + str(exc), file=sys.stderr)
        return 2

    if args.configured_gateway and not args.check_only:
        if not is_loopback(policy.bind_host):
            ap.error("复用网关配置仅适用于本机管理台。")
        if not _configured_gateway(cfg):
            ap.error("本机网关配置缺失或存在冲突，可改用 --ask-key。")
        if args.list_gateway_models:
            from wxbot_studio.llm.catalog import gateway_catalog
            try:
                cfg = gateway_catalog(cfg)
                print("已读取本机模型清单，未发起试聊。")
            except (OSError,ValueError):
                print("本机模型清单暂时不可用，可在设置中手动获取。",file=sys.stderr)
    if args.ask_key and not args.check_only:
        if not is_loopback(policy.bind_host):
            ap.error("交互输入仅适用于本机管理台。")
        _ask_gateway_key()
    try:
        app = create_app(cfg, policy=policy, offline_govern=args.offline_govern)
    except AdminSecurityError as exc:
        ap.error(str(exc))
    if args.offline_govern:
        print("离线治理已启用。未启动消息接入、投递或自动任务。手动确认治理任务后仍可调用模型。")
        if app.state.archive_source:
            print("群聊管理已启用按群只读同步。进入页面发现来源，选择群后才开始导入。")
    ready = sorted(app.state.nav_ready)
    url = (
        "http://"
        + ("localhost" if is_loopback(policy.bind_host) else policy.bind_host)
        + ":"
        + str(policy.port)
    )
    print(("离线知识管家 " + url + "/govern") if args.offline_govern else ("群工作台 " + url + "/studio"))
    print("全库概览 " + url + "/")
    print("已就绪页面：" + (", ".join(ready) if ready else "（仅首页）"))
    for problem in app.state.router_errors:
        print("  路由加载失败：" + problem, file=sys.stderr)
    if policy.requires_token:
        print(
            "需要访问令牌：浏览器首次访问会跳到 /unlock，或用请求头 " + "X-Admin-Token"
        )
    if not is_loopback(policy.bind_host):
        print(
            "警告：监听地址不是 loopback，请确认防火墙与反向代理（§14.2-6）",
            file=sys.stderr,
        )

    if not args.offline_govern:
        print(
            "模型功能已配置，运行前仍需确认范围。"
            if os.environ.get("STUDIO_EVAL_KEY")
            else "仅本地功能，未配置模型。"
        )
    if args.check_only:
        print("只读检查结束，未启动服务。")
        return 1 if app.state.router_errors else 0
    from wxbot_studio.admin.app import serve

    serve(app, host=policy.bind_host, port=policy.port, access_log=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
