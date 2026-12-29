"""A versioned account preference can only choose existing providers."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import sqlite3

from ..core.config import Config, deep_merge
from ..core.logging import public_text, credentials, redact_contacts
from ..llm.types import ProviderSpec
from ..llm import catalog, routing
from ..storage import worklog

STAGES = tuple(routing.ROLES)
DAYS = (0, 1, 3, 7)
REPLY_WINDOWS = (0, 100, 150, 200)  # 0 inherits the startup value.
PROMPTS = {
    "persona": ("主回复人设", 120000),
    "reminder": ("回复提醒", 6000),
    "expression": ("文字表情", 3000),
    "guidance": ("检索偏好", 12000),
    "search_guidance": ("公开搜索", 4000),
    "memory_guidance": ("收录标准", 3000),
    "classification_guidance": ("分类建议", 600),
    "member_guidance": ("成员近况", 2000),
    "archive_guidance": ("归档评估", 2000),
    "memo_guidance": ("滚动备忘", 6000),
}
GOVERNANCE = frozenset(("memory_guidance","classification_guidance","member_guidance","archive_guidance","memo_guidance"))
DEFAULTS = dict.fromkeys(PROMPTS, "") | dict(router=[], reply=[], capture=0, reply_recent=0)
PRE_ROLES = frozenset(DEFAULTS) - {"memo_guidance"}
DEFAULTS.update({role: [] for role in routing.TASKS})
PRE_LINKS = frozenset(DEFAULTS) - {"memo", "memo_guidance"}
DEFAULTS["links"] = {}
PRE_MEMO = frozenset(DEFAULTS) - {"memo", "memo_guidance"}
LINKS={"follow":"跟随主回复整条链","primary":"只用主回复首选","append":"独立设置，失败后回到主链"}
LEGACY = {"persona", "guidance", "router", "reply", "capture"}


def render_persona(text, now_ms):
    """Resolve legacy time against the turn, never inject an entire knowledge library."""
    if "{now}" in text:
        stamp=datetime.fromtimestamp(now_ms/1000,ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        text=text.replace("{now}",stamp)
    return text.replace("{knowledge}","").strip()


def reply_instructions(persona, value):
    """Account additions share the persona system role. The compiler appends its immutable rules."""
    parts = [persona]
    for k in ("expression", "reminder"):
        if text := (value.get(k) or "").strip():
            parts.append(f"【{PROMPTS[k][0]}】\n{text}")
    return "\n\n".join(p for p in parts if p)


def router_guidance(value, inherited=""):
    return dict(guidance=value["guidance"] or inherited,
                search_guidance=value.get("search_guidance", ""))



def providers(cfg):
    found = {}
    for raw in cfg.get("llm.providers", []) or []:
        if not isinstance(raw, dict):
            continue
        try:
            spec = ProviderSpec.from_mapping(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        if spec.managed_endpoint and (profiles := catalog.profiles(cfg, spec.name)):
            spec = replace(spec, model_profiles={p["id"]: p for p in profiles})
            spec = replace(spec, declared_capabilities=routing.input_declarations(spec, spec.model_id))
        if spec.name in found or spec.max_output_tokens >= spec.context_window:
            raise ValueError(
                "模型配置有重名服务或窗口设置不正确。请先检查 Studio 的模型配置。"
            )
        found[spec.name] = spec
    return found


def defaults(cfg, entries, stage):
    if stage not in routing.CHAT:
        return []
    managed = {s["name"] for s in cfg.get("llm.managed", [])}
    entries = [key for key in entries if key not in managed]
    first = cfg.get(stage + ".provider")
    # A provider registered for another purpose is never implicitly a backup.
    listed = cfg.get("llm.failover_order", []) or []
    if not listed and not first:
        return list(entries)[:1]
    return list(
        dict.fromkeys(
            n for n in [first, *listed] if isinstance(n, str) and n in entries
        )
    )


def resolved_rows(value,stage,primary):
    """Resolve one level only. Inherited startup behavior is intentionally represented by [] otherwise."""
    kind=value.get("links",{}).get(stage)
    if not kind:
        return value[stage]
    main=value["reply"] or primary
    if kind=="primary":
        return list(main[:1])
    if kind=="follow":
        return list(main)
    return [*value[stage],*main]


def effective(value,cfg):
    startup=defaults(cfg,providers(cfg),"reply")
    return dict(value,**{s:resolved_rows(value,s,startup) for s in STAGES})


def normalize(value, cfg, *, saved=False):
    # Historical versions predate the account override. Reading one cannot mutate or invalidate it.
    if saved and isinstance(value, dict) and set(value) in (LEGACY, LEGACY | {"reply_recent"}, PRE_ROLES, PRE_LINKS, PRE_MEMO):
        value = {**DEFAULTS, **value}
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("配置字段不完整，请重新打开。")
    result = {}
    for field, (_, limit) in PROMPTS.items():
        text = value[field]
        if not isinstance(text, str) or len(text) > limit or "\x00" in text:
            raise ValueError(f"提示词内容无效或超过 {limit:,} 字。")
        text = text.replace("\r\n", "\n").strip()
        if public_text(text, credentials(cfg)) != text:
            raise ValueError("提示词中疑似含凭据或私密标记，请移除后再保存。")
        if field in GOVERNANCE and text:
            if redact_contacts(text) != text:
                raise ValueError("管家规则含链接、联系方式或私密标记，请移除后再保存。")
        text.encode("utf-8")
        result[field] = text
    entries = providers(cfg)
    for stage in STAGES:
        result[stage] = routing.normalize(value[stage],entries,cfg)
    links=value["links"]
    if not isinstance(links,dict):
        raise ValueError("请检查各阶段的跟随方式。")
    result["links"]={}
    for stage,kind in links.items():
        if stage=="reply" or stage not in STAGES or not isinstance(kind,str) or kind not in LINKS:
            raise ValueError("只有其他阶段可以跟随主回复，请检查跟随方式。")
        if (kind=="append")!=bool(result[stage]):
            raise ValueError("独立设置回到主链前要先选本阶段的首选。跟随主回复时不应另填模型。")
        if not (result["reply"] or defaults(cfg,entries,"reply")):
            raise ValueError("请先为主回复选择模型，其他阶段才能跟随。")
        result["links"][stage]=kind
    if type(value["capture"]) is not int or value["capture"] not in DAYS:
        raise ValueError("请选择有效的上下文留存时间。")
    if type(value["reply_recent"]) is not int or value["reply_recent"] not in REPLY_WINDOWS:
        raise ValueError("请沿用启动配置，或选择 100、150、200 条连续群聊。")
    return dict(result, capture=value["capture"], reply_recent=value["reply_recent"])


def resolve(cfg, world, account, room):
    """No filesystem reads for caller-provided in-memory or unrelated fixtures."""
    if not isinstance(cfg, Config) or world is None:
        return None
    path = cfg.path("paths.world_db")
    if path is None or not worklog.location(path).is_file():
        return None
    name = world.execute("PRAGMA database_list").fetchone()[2]
    if not name or Path(name).resolve() != path.resolve():
        return None
    owner, audience = worklog.identity(world, account, room)
    with worklog.open_work(path) as log:
        saved = worklog.revision(log, owner, applied=True)
        if not saved or saved["action"] != "activate":
            return None
        combined = catalog.overlay(cfg,log,owner)
        values = effective(normalize(saved["value"],combined,saved=True),combined)
        selected={routing.source_name(row) for stage in routing.CHAT for row in values[stage]}
        if selected and combined is not cfg:
            combined=catalog.overlay(cfg,log,owner,decrypt=selected)
    entries=providers(combined)
    overrides = {}
    for name,text in router_guidance(values).items():
        if text:
            overrides.setdefault("router", {})[name]=text
    if values["reply_recent"]:
        overrides["context"] = {"recent_message_count": values["reply_recent"]}
    active = replace(cfg, raw=deep_merge(cfg.raw, overrides))
    stages = {stage:routing.stage_config(active,entries,stage,values[stage]) for stage in routing.CHAT}
    return dict(
        owner=owner,
        audience=audience,
        path=path,
        revision=saved["revision"],
        config=stages["router"],
        stages=stages,
        orders={stage: [s.name for s in routing.specs_for(stage,values[stage],entries)] for stage in routing.CHAT},
        managed={s["name"] for s in combined.get("llm.managed",[])},
        value=values,
    )


def safe_resolve(cfg, world, account, room, notes):
    try:
        result = resolve(cfg, world, account, room)
    except (
        OSError,
        ValueError,
        TypeError,
        sqlite3.Error,
        AttributeError,
        KeyError,
        RecursionError,
    ):
        notes["profile"] = {"status": "unavailable"}
        return None
    if result:
        notes["profile"] = {
            "status": "active",
            "revision": result["revision"],
            "capture_days": result["value"]["capture"],
        }
    return result
