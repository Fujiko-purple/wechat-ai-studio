"""tools.doctor · 环境体检（一条命令回答「现在到底能不能跑」）。

用法：
    python tools/doctor.py [--data-dir data] [--skip-net]

检查项（全部只读，不改任何数据、不发群）：
  1 配置能加载且零问题（含回归守卫：已废除的预算键会被抓出来）
  2 world.db / index.db 存在、版本对得上、表齐
  3 四个 check_*：本体 / 作用域 / 索引 / outbox 游标
  4 本地嵌入模型目录是否就位（只读复用 v3）
  5 v3 真库可只读打开、行数与群数
  6 模型网关是否可达（--skip-net 可跳过）
  7 安全位：shadow_mode 必须为真、send_enabled 必须为假

退出码：0 = 全通过（警告不算失败）；1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config, validate  # noqa: E402
from wxbot_studio.ontology import integrity as onto_integrity  # noqa: E402
from wxbot_studio.search import index_integrity, syncer  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402
from wxbot_studio.storage import schema_index, schema_world  # noqa: E402


class Report:
    def __init__(self) -> None:
        self.failures = 0
        self.warnings = 0

    def ok(self, name: str, detail: str = "") -> None:
        print(f"  OK   {name}" + (f"  {detail}" if detail else ""))

    def warn(self, name: str, detail: str = "") -> None:
        self.warnings += 1
        print(f"  WARN {name}" + (f"  {detail}" if detail else ""))

    def fail(self, name: str, detail: str = "") -> None:
        self.failures += 1
        print(f"  FAIL {name}" + (f"  {detail}" if detail else ""))


def check_config(cfg, rep: Report) -> None:
    print("[1] 配置")
    print(f"      来源：{[p.name for p in cfg.sources]}")
    problems = validate(cfg)
    if problems:
        for problem in problems:
            rep.fail("config", problem)
    else:
        rep.ok("config", f"providers={len(cfg.get('llm.providers') or [])} failover={cfg.get('llm.failover_order')}")


def check_databases(cfg, rep: Report) -> tuple[object | None, object | None]:
    print("[2] 数据库")
    world_path, index_path = cfg.path("paths.world_db"), cfg.path("paths.index_db")
    if world_path is None or not Path(world_path).is_file():
        rep.fail("world.db", f"不存在：{world_path}（跑 tools/init_db.py）")
        world = None
    else:
        world = dbmod.connect(world_path, readonly=True)
        version = schema_world.applied_version(world)
        expected = schema_world.WORLD_SCHEMA_VERSION
        tables = len(dbmod.table_names(world))
        # The v2 read-only console never creates the receiver tables. Running a receiver
        # directly on this file is still forbidden until an explicit, verified migration.
        legacy = version in (2, 3, 4, 5, 6, 7, 8) and version < expected <= 9 and cfg.flag("bot.shadow_mode",True) and not cfg.flag("bot.send_enabled",False)
        required = {t for t in schema_world.TABLES if not legacy
                    or not ((version < 3 and t.startswith("runtime_")) or (version < 4 and t.startswith("media_"))
                        or (version < 6 and t in {"channel_sessions","runtime_payloads","simulated_peer_receipts","real_import_runs","legacy_knowledge_snapshots"})
                        or (version < 7 and t in {"semantic_classes","semantic_class_versions","classification_settings"})
                        or (version < 8 and t in {"field_templates","field_template_versions","records","classification_lineage"})
                        or (version < 9 and t in {"reorg_schema_meta","reorg_changesets","reorg_created_objects","reorg_redirects","reorg_changeset_objects","reorg_changeset_relations","reorg_source_ranges"}))}
        missing = required - set(dbmod.table_names(world))
        message = f"version={version}/{expected} tables={tables}"
        if missing or version != expected and not legacy:
            rep.fail("world.db", message + (" 缺表 " + ", ".join(sorted(missing)) if missing else ""))
        elif legacy:
            rep.warn("world.db", message + " 仅现有管理台可用。新功能须先备份并核验相应结构升级。")
        else:
            rep.ok("world.db", message)

    if index_path is None or not Path(index_path).is_file():
        rep.fail("index.db", f"不存在：{index_path}（跑 tools/init_db.py）")
        index = None
    else:
        index = dbmod.connect(index_path, readonly=False)
        version = schema_index.applied_version(index)
        expected = schema_index.INDEX_SCHEMA_VERSION
        tables = len(dbmod.table_names(index))
        (rep.ok if version == expected else rep.fail)(
            "index.db", f"version={version}/{expected} tables={tables}"
        )
    return world, index


def _surface_warnings(rep: Report, label: str, report: dict) -> None:
    """子巡检的 warnings 必须出现在体检结论里——否则「有 9 万条积压」会被静默吞掉（D-1）。"""
    for item in report.get("warnings", ()) or ():
        if isinstance(item, dict):
            rep.warn(f"{label}.{item.get('code', 'warning')}", str(item.get("message", ""))[:120])
        else:
            rep.warn(f"{label}.warning", str(item)[:120])


def check_integrity(world, index, cfg, rep: Report) -> None:
    print("[3] 四个巡检")
    if world is not None:
        for label, fn in (
            ("ontology", onto_integrity.check_ontology_integrity),
            ("scope", onto_integrity.check_scope_integrity),
        ):
            report = fn(world)
            if report["ok"]:
                rep.ok(label)
            else:
                rep.fail(label, "; ".join(report["errors"][:3]))
            _surface_warnings(rep, label, report)

    if index is not None:
        dimension = cfg.get("index.embedding_dimension")
        report = index_integrity.check_index_integrity(
            index, world, expected_dimension=dimension if isinstance(dimension, int) else None
        )
        stats = report.get("stats") or {}
        if report.get("ok") and stats:
            rep.ok("index", f"chunks={stats.get('chunks')} message_docs={stats.get('message_docs')} embeddings={stats.get('embeddings')}")
        elif not report.get("ok"):
            rep.fail("index", "; ".join((report.get("errors") or [])[:3]))
        else:
            rep.warn("index", "巡检未返回 stats（结构异常）")
        _surface_warnings(rep, "index", report)

        # 「权威库有消息、派生索引却是空的」是致命状态：检索会一条都返回不了。
        # 巡检本身查不出这种组合（索引自洽但没内容），所以体检这里单独判一次。
        if world is not None:
            try:
                world_messages = int(world.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            except Exception:
                world_messages = 0
            if world_messages > 0 and int((stats or {}).get("message_docs", 0)) == 0:
                rep.fail(
                    "index.empty",
                    f"world 里有 {world_messages} 条消息，但 index.message_docs=0 —— 跑 tools/rebuild_index.py",
                )

    if world is not None and index is not None:
        try:
            report = syncer.check_outbox_cursor_integrity(
                world, index, lag_warn=int(cfg.get("index.lag_warn_events", 1000))
            )
            codes = [item.get("code") for item in report.get("errors", [])]
            if report.get("ok"):
                detail = {k: v for k, v in report.items() if k not in {"ok", "errors", "warnings"}}
                rep.ok("outbox-cursor", json.dumps(detail, ensure_ascii=False)[:120])
            else:
                rep.warn("outbox-cursor", f"codes={codes[:5]}")
            _surface_warnings(rep, "outbox-cursor", report)
        except Exception as exc:
            rep.warn("outbox-cursor", f"巡检抛错：{exc}")


def check_model_dir(cfg, rep: Report) -> None:
    print("[4] 本地嵌入模型")
    model_dir = cfg.path("paths.model_dir")
    if model_dir is None or not Path(model_dir).is_dir():
        rep.warn("model_dir", f"不存在：{model_dir}（向量检索会退化，全文仍可用）")
        return
    candidates = sorted(p.name for p in Path(model_dir).iterdir() if p.is_dir())
    rep.ok("model_dir", f"{model_dir} -> {candidates}")


def check_v3(cfg, rep: Report) -> None:
    print("[5] v3 真库（只读）")
    v3_path = cfg.get("v3.db_path")
    if not v3_path:
        rep.warn("v3.db_path", "未配置")
        return
    path = cfg.path("v3.db_path")
    if path is None or not Path(path).is_file():
        rep.warn("v3.db", f"不存在：{path}")
        return
    try:
        conn = dbmod.connect(str(path), readonly=True)
        try:
            messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            groups = conn.execute("SELECT COUNT(DISTINCT group_id) FROM messages").fetchone()[0]
            knowledge = conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0]
            rep.ok("v3.db", f"messages={messages} groups={groups} knowledge={knowledge} size={Path(path).stat().st_size // (1024*1024)}MB")
        finally:
            conn.close()
    except Exception as exc:
        rep.warn("v3.db", f"打不开：{exc}")


def check_gateway(cfg, rep: Report) -> None:
    print("[6] 模型网关")
    providers = cfg.get("llm.providers") or []
    if not providers:
        rep.warn("gateway", "配置里没有 provider")
        return
    spec = providers[0]
    base = str(spec.get("base_url") or "").rstrip("/")
    if not base:
        rep.warn("gateway", "provider 没配 base_url")
        return
    key = str(spec.get("api_key") or "")
    key_env = str(spec.get("api_key_env") or "")
    if not key and key_env:
        key = __import__("os").environ.get(key_env, "")
    request = urllib.request.Request(
        base + "/models", headers={"Authorization": "Bearer " + key} if key else {}
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8", "replace"))
        ids = [m.get("id") for m in body.get("data", [])]
        wanted = str(spec.get("model_id") or "")
        # 网关会把模型标成 cn:/global: 前缀，接受「等值或后缀匹配」，但不接受猜
        hit = any(one == wanted or one.endswith(":" + wanted) for one in ids)
        (rep.ok if hit else rep.warn)(
            "gateway",
            f"{base} models={ids[:6]}" + ("" if hit else f"（未见 {wanted}）"),
        )
    except urllib.error.HTTPError as exc:
        rep.warn("gateway", f"{base} HTTP {exc.code}（密钥无效或未授权）")
    except Exception as exc:
        rep.warn("gateway", f"{base} 不可达：{exc}（真实调用会失败，离线测试仍可跑）")


def check_safety(cfg, rep: Report) -> None:
    print("[7] 安全位")
    shadow = cfg.flag("bot.shadow_mode", False)
    send = cfg.flag("bot.send_enabled", False)
    (rep.ok if shadow else rep.fail)("shadow_mode", str(shadow))
    (rep.ok if not send else rep.fail)("send_enabled", str(send))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="wxbot-studio 环境体检")
    ap.add_argument("--data-dir", default=None, help="覆盖 paths 里的 data 目录")
    ap.add_argument("--skip-net", action="store_true", help="跳过网关连通性检查")
    args = ap.parse_args(argv)

    cfg = load_config()
    if args.data_dir:
        raw = dict(cfg.raw)
        paths = dict(raw.get("paths") or {})
        paths["world_db"] = str(Path(args.data_dir) / "world.db")
        paths["index_db"] = str(Path(args.data_dir) / "index.db")
        raw["paths"] = paths
        cfg = cfg.__class__(raw=raw, sources=cfg.sources, base_dir=cfg.base_dir)

    rep = Report()
    check_config(cfg, rep)
    world, index = check_databases(cfg, rep)
    try:
        check_integrity(world, index, cfg, rep)
    finally:
        if world is not None:
            world.close()
        if index is not None:
            index.close()
    check_model_dir(cfg, rep)
    check_v3(cfg, rep)
    if not args.skip_net:
        check_gateway(cfg, rep)
    check_safety(cfg, rep)

    print()
    print(f"结论：{rep.failures} FAIL / {rep.warnings} WARN")
    return 1 if rep.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
