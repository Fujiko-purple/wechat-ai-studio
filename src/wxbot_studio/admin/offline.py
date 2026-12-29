"""Process-local isolation for an explicit, external governance workspace."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from ipaddress import ip_address
from pathlib import Path
import sqlite3

from fastapi import HTTPException, Request

from ..core.config import Config, deep_merge
from ..storage import db, schema_index, schema_world, worklog
from .security import AdminSecurityError


_ROOT = Path(__file__).resolve().parents[3]
HIDDEN_NAV = frozenset({"internal", "assistant", "media"})


def hidden_nav(cfg: Config) -> frozenset:
    return HIDDEN_NAV - {"media"} if cfg.get("admin.browse_media") is True else HIDDEN_NAV


def check_bind(host: str) -> None:
    value = str(host or "").strip().lower()
    if value == "localhost":
        return
    try:
        if ip_address(value.strip("[]")).is_loopback:
            return
    except ValueError:
        pass
    raise AdminSecurityError("离线治理只允许监听本机回环地址。")


def external_file(path: Path | None) -> Path:
    """Reject the checkout, the live project and shared database files before opening."""
    try:
        if path is not None:
            resolved = path.resolve(strict=True)
            if (resolved.is_file() and resolved.stat().st_nlink == 1
                    and not any(c in str(resolved) for c in "#?%")
                    and not any((p / ".git").exists() for p in resolved.parents)
                    and not any(p.is_relative_to(_ROOT) or
                                "wechat-ai-bot-v3" in (part.casefold() for part in p.parts)
                                for p in (path.absolute(), resolved))):
                return resolved
    except (OSError, ValueError, RuntimeError):
        pass
    raise AdminSecurityError("离线治理需要仓库外独立的配置文件、世界库与索引，不能使用线上目录或共享文件。")


def _check_stores(world: Path, index: Path, journal: Path) -> None:
    """Read the existing schemas only. Never initialize, upgrade or repair a copy here."""
    try:
        with closing(db.connect(world, readonly=True)) as w, closing(db.connect(index, readonly=True)) as ix:
            if (schema_world.applied_version(w) != schema_world.WORLD_SCHEMA_VERSION
                    or not set(schema_world.TABLES).issubset(db.table_names(w))):
                raise AdminSecurityError("离线副本的世界库版本或表结构不符，请先在独立副本上核对迁移。")
            if (schema_index.applied_version(ix) != schema_index.INDEX_SCHEMA_VERSION
                    or not set(schema_index.TABLES + schema_index.FTS_TABLES).issubset(db.table_names(ix))):
                raise AdminSecurityError("离线索引版本或表结构不符，请先核对或重建配套索引。")
            cursor = schema_index.meta(ix).get("synced_seq", "")
            high = w.execute("SELECT COALESCE(MAX(seq),0) FROM outbox_events").fetchone()[0]
            if not cursor.isdigit() or int(cursor) > high:
                raise AdminSecurityError("离线索引和世界库的同步位置不符，请先核对配套索引。")
        if journal.exists():
            with closing(db.connect(journal, readonly=True)) as log:
                if not {"jobs", "receipts", "origins"}.issubset(db.table_names(log)):
                    raise AdminSecurityError("无法识别已有治理工作库，请核对副本。")
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        raise AdminSecurityError("无法只读核对离线副本，请检查数据库文件与版本。") from None


def isolate(cfg: Config) -> Config:
    world = external_file(cfg.path("paths.world_db"))
    index = external_file(cfg.path("paths.index_db"))
    journal = worklog.location(world)
    if world.samefile(index) or index in (journal, world.with_name("incoming.db")):
        raise AdminSecurityError("请为离线治理指定与世界库配套的独立索引。")
    if journal.exists() or journal.is_symlink():
        if external_file(journal) != journal:
            raise AdminSecurityError("离线工作库需要与世界库保存在同一目录。")
    _check_stores(world, index, journal)
    # Do not rewrite the configuration or disable schedules in the database.
    overrides = {
        "paths": {"world_db": str(world), "index_db": str(index)},
        "admin": {"show_examples": False},
        "v3": {"db_path": None},
        "bot": {"shadow_mode": True, "send_enabled": False},
        "web_search": {"enabled": False},
    }
    return replace(cfg, raw=deep_merge(cfg.raw, overrides))


# FastAPI checks the matched route after the existing Host/token/Origin/CSRF gate.
# The namespaces below dispatch local governance or browsing only. Mixed-purpose
# routers get explicit action checks (in particular, no replay against a live API).
_PAGES = {
    "/", "/unlock", "/api/health", "/studio", "/rooms", "/govern", "/views", "/views/map",
    "/views/demo", "/wiki", "/wiki/{object_id}", "/bookshelf", "/bookshelf/{object_id}",
    "/records", "/records/{record_id}", "/reorganize", "/originals", "/lineage",
    "/lineage/{object_id}", "/curator-runs", "/curator-runs/{run_id}", "/inbox",
    "/inbox/{proposal_id}", "/logs", "/logs/history", "/api/logs", "/api/logs/stream",
    "/usage", "/context/{trace_id}", "/traces", "/traces/{trace_id}", "/ops",
    "/examples/context", "/api/media/{account}/{uid}/image",
}
_LOCAL = {
    "/unlock", "/api/govern/{action}", "/api/views/{action}", "/api/reorg/{action}",
    "/api/records/{action}", "/api/originals/{action}", "/api/cases/{action}",
    "/api/directory", "/api/context", "/api/activity", "/api/wiki/search",
    "/api/logs/check", "/ops/refresh", "/inbox/approve", "/inbox/{proposal_id}/approve",
    "/inbox/{proposal_id}/reject", "/inbox/{proposal_id}/restore", "/inbox/{proposal_id}/sync",
}


def model_management(request: Request) -> bool:
    """Only an explicit local opt-in, never a second settings route in normal mode."""
    state = request.app.state
    if not state.offline_govern or state.cfg.get("admin.manage_govern_models") is not True:
        return False
    try:
        check_bind(state.policy.bind_host)
        return bool(request.client and ip_address(request.client.host).is_loopback)
    except (AdminSecurityError, ValueError):
        return False


async def guard(request: Request) -> None:
    route = request.scope["route"].path
    if route in {"/govern", "/govern/models", "/api/govern-models/{action}"} and model_management(request):
        request.state.manage_govern_models = True
        if request.method == "GET" and route == "/govern/models":
            return
        if (request.method == "POST" and route == "/api/govern-models/{action}"
                and request.path_params.get("action") in {"list", "save", "models"}):
            return
    if request.app.state.cfg.get("admin.browse_media") is True:
        if request.method in {"GET", "HEAD"} and route == "/media":
            return
        if (request.method == "POST" and route == "/api/media/{action}"
                and request.path_params.get("action") in {"open", "list"}):
            return
    if request.method in {"GET", "HEAD"} and route in _PAGES:
        return
    if request.method == "POST":
        if route in _LOCAL:
            return
        action = request.path_params.get("action")
        if route == "/api/relations/{action}" and action in {"read", "search", "sources", "preview", "submit"}:
            return
        if (route == "/api/archive-sync/{action}" and action in {"status", "sync"}
                and request.app.state.archive_source is not None):
            return
        if route == "/api/discussions/{action}" and action in {
            "catalogue", "series", "test-order", "replay-series", "find", "open", "later",
            "windows", "topic-runs", "replay",
        }:
            return
        if route == "/api/rooms/{action}" and action == "open":
            return
        if route == "/api/studio/{action}" and action in {
            "groups", "lookup", "prefill", "overview", "records", "record",
        }:
            return
        if (route == "/api/rooms/{action}" and action in {"messages", "detail", "members", "member"}
                or route == "/api/studio/{action}" and action == "experiment"):
            try:
                body = await request.json()
            except ValueError:
                raise HTTPException(400, "请发送有效的 JSON 对象。") from None
            if isinstance(body, dict):
                if action == "experiment" and body.get("ai", False) is False:
                    return
                if action != "experiment" and body.get("source") == "archive":
                    return
    raise HTTPException(403, "离线治理仅开放本地资料、手动治理与审核，已停用消息接入、后台和其他模型操作。")
