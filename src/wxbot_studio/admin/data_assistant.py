"""Operator-only Studio settings. The private journal has no authority over knowledge."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import hashlib
import hmac
import os
import secrets
import time

from ..context.compiler import CompileInput, compile_context
from ..context.timeline import TurnInfo, display, message_limit, planner_rows, window
from ..context.grounding import L0Input
from ..context.router import build_l1_messages, router_prompt
from ..core.config import deep_merge
from ..core import events
from ..core.logging import credentials, public_text
from ..curator.manifest import MODEL
from ..llm.providers import OpenAICompatClient
from ..llm import catalog, routing
from ..llm.types import CompletionRequest, ProviderSpec
from ..pipeline import preferences
from ..pipeline.trace import usage_summary
from ..pipeline.turn import load_persona
from ..storage import local_secrets, worklog, settings_import
from .data import db_path, open_readonly
from . import prompt_sections
from .data_studio import StudioError, groups

_KEY = secrets.token_bytes(32)
_FIELDS = dict(
    {k:title for k,(title,_) in preferences.PROMPTS.items()},
    **{key: role[0]+"模型" for key, role in routing.ROLES.items()},
    reply_recent="主回复连续群聊",
    capture="上下文留存",
)
_BASE = {"account", "revision", "basis", "value"}
_INPUTS = dict(
    open={"account"},
    imported={"account","number"},
    history={"account", "before"},
    version={"account", "number"},
    draft=_BASE,
    review=_BASE | {"mode"},
    apply=_BASE | {"mode", "ticket", "confirm"},
    rule=_BASE | {"section"},
    preview=_BASE | {"question", "recent", "asker","stage"},
    trial=_BASE | {"question", "recent", "asker","stage","ticket", "confirm"},
)


def _sign(body):
    return hmac.new(_KEY, worklog.encode(body).encode(), hashlib.sha256).hexdigest()


def _ticket(bound, token=None, *, issued=None):
    if token is None:
        nonce = f"{int(time.time()) if issued is None else issued}.{secrets.token_hex(12)}"
        return nonce + "." + _sign([nonce, bound])
    if isinstance(token, str) and token.isascii() and len(token) < 140:
        parts = token.split(".")
        if len(parts) == 3 and parts[0].isdigit():
            if 0 <= time.time() - int(parts[0]) < 900 and hmac.compare_digest(
                _sign([".".join(parts[:2]), bound]), parts[2]
            ):
                return worklog.digest(token)[:32]
    raise worklog.Conflict("预览已过期或内容有变动，请重新预览。")


def _startup(cfg):
    """Never read an arbitrary file selected by the browser or a linked external prompt."""
    keys = credentials(cfg)
    path = cfg.path("bot.persona_path")
    blocked = bool(
        path
        and not cfg.get("bot.persona")
        and (
            not path.resolve().is_relative_to(cfg.base_dir.resolve())
            or "wechat-ai-bot-v3" in (p.casefold() for p in path.resolve().parts)
            or (
                path.is_file()
                and (path.stat().st_nlink != 1 or path.stat().st_size > 600000)
            )
        )
    )
    persona, source = ("", "external") if blocked else load_persona(cfg)
    guidance = str(cfg.get("router.guidance", "") or "").strip()
    entries = preferences.providers(cfg)
    models = []
    registry = {v["name"]:v for v in cfg.get("llm.managed", [])}
    known = cfg.get("llm.discovered", {})
    for spec in entries.values():
        if any(
            public_text(s, keys) != s or len(s) > 200 or "://" in s
            for s in (spec.name, spec.model_id)
        ):
            raise StudioError("服务名称或模型标识含敏感信息，请先检查本机配置。")
        managed=registry.get(spec.name,{})
        ids=known.get(spec.name,[]) if isinstance(known,dict) else []
        ids=[v for v in ids if isinstance(v,str) and public_text(v,keys)==v]
        profiles = managed.get("profiles", [])
        models.append(
            dict(
                ids=list(dict.fromkeys([p["id"] for p in profiles] + ids)),
                profiles=profiles,
                local=spec.base_url.rstrip("/")==catalog.LOCAL,
                managed=bool(managed),
                name=spec.name,
                model=spec.model_id,
                window=spec.context_window,
                output=spec.max_output_tokens,
                timeout=spec.timeout_s,
                use_streaming=spec.use_streaming,
                connect_timeout_s=spec.connect_timeout_s,
                first_response_timeout_s=spec.first_response_timeout_s,
                stall_timeout_s=spec.stall_timeout_s,
                streaming=spec.supports_streaming,
                auth=bool(managed.get("auth") or spec.api_key or os.environ.get(spec.api_key_env or "")),
            )
        )
    return dict(
        persona=public_text(persona, keys),
        guidance=public_text(guidance, keys),
        sections=prompt_sections.directory(),
        fixed={k:public_text(prompt_sections.policy(k),keys) for k in ("persona",*preferences.GOVERNANCE)},
        search_guidance=public_text(str(cfg.get("router.search_guidance","") or "").strip(),keys),
        **dict.fromkeys(("expression","reminder",*preferences.GOVERNANCE),""),
        source="file" if source.startswith("file:") else source,
        masked=public_text(persona, keys) != persona or blocked,
        models=models,
        registry=list(registry.values()),
        encrypted_keys=local_secrets.available(),
        roles=[dict(key=key,title=v[0],help=v[1],prompt=v[2],chat=key in routing.CHAT)
               for key,v in routing.ROLES.items()],
        task_routing=True,
        links=preferences.LINKS,
        model_limit=routing.LIMIT,
        fixed_model=MODEL,
        protocol=router_prompt(),
        reply_recent=message_limit(cfg.get("context.recent_message_count", 100)),
        **{
            name: preferences.defaults(cfg, entries, name)
            for name in preferences.STAGES
        },
    )


def _accounts(world):
    rooms = groups(world)
    return [
        dict(
            id=r[0],
            name=public_text(r[1]) or f"账号 {r[0]}",
            rooms=[
                dict(id=g["room"], name=public_text(g["name"]))
                for g in rooms
                if g["account"] == r[0]
            ],
        )
        for r in world.execute(
            "SELECT scope_id,display_name FROM accounts WHERE enabled=1 ORDER BY scope_id"
        )
    ]


def _version(row, cfg):
    """Avoid returning extra keys even if the file was externally edited."""
    if not row:
        return dict(action="startup", revision=0, value=preferences.DEFAULTS)
    try:
        value = preferences.normalize(row["value"], cfg, saved=True)
    except (KeyError, ValueError, TypeError):
        raw = row.get("value")
        days = raw.get("capture") if isinstance(raw, dict) else None
        return dict(
            previous_capture=days
            if type(days) is int and days in preferences.DAYS
            else 0,
            action=row["action"],
            revision=row["revision"],
            at=row["at"],
            value=preferences.DEFAULTS,
            invalid=True,
        )
    return dict(
        action=row["action"], revision=row["revision"], at=row["at"], value=value
    )


def _history(log, owner, before=None):
    rows = worklog.history(log, owner, before)
    return dict(history=rows[:30], more=len(rows) > 30)


def _compare(before, after, setup):
    profiles = {(s["name"], p["id"]): p for s in setup["models"] for p in s.get("profiles", [])}

    def label(k, values):
        v=values[k]
        if k in preferences.STAGES:
            rows=preferences.resolved_rows(values,k,setup["reply"]) or setup[k]
            policy=values.get("links",{}).get(k)
            prefix=preferences.LINKS.get(policy,"独立设置" if v else "沿用默认")
            by_name={s["name"]:s for s in setup["models"]}
            display=[]
            for item in rows:
                if isinstance(item,str):
                    s=by_name[item]
                    display.append(f"{item} / {s['model']} · {s['timeout']:g} 秒")
                else:
                    display.append(routing.describe([item], profiles=profiles))
            return prefix+" · "+(" → ".join(display) or ("本机试验通道" if k in routing.TASKS else "未配置"))
        if k == "reply_recent":
            return ("" if v else "沿用 · ") + f"{v or setup[k]} 条"
        if k == "capture":
            return f"{v} 天" if v else "仅摘要"
        return ("自定义" if v else "沿用") + f" · {len(v or setup[k]):,} 字"

    return [
        dict(key=k, title=title, before=label(k, before), after=label(k, after))
        for k, title in _FIELDS.items()
        if before[k] != after[k] or (k in preferences.STAGES and (
            before["links"].get(k)!=after["links"].get(k) or
            preferences.resolved_rows(before,k,setup["reply"])!=preferences.resolved_rows(after,k,setup["reply"])))
    ]


def _preview(cfg, setup, value, payload, *, at=None):
    def inputs(k, length):
        text = payload.get(k, "")
        if not isinstance(text, str) or len(text) > length or "\0" in text:
            raise StudioError(f"试聊文本需在 {length:,} 字以内。")
        if public_text(text, credentials(cfg)) != text:
            raise StudioError("请移除试聊中的凭据或私密字段。")
        return text.strip()

    question = inputs("question", 4000)
    asker = display(inputs("asker", 64), "模拟提问人")
    recent = []
    for i, line in enumerate(inputs("recent", 12000).splitlines()):
        if not line.strip():
            continue
        # A user-written simulation format, not a nickname inference rule for real messages.
        label, marker, text = line.partition("：")
        if not marker or not label.strip() or len(label) > 64 or not text.strip():
            label, text = "群友", line
        same = label.strip() == "我"
        recent.append(dict(msg_uid=f"demo-{i}", text=text, is_asker=same,
                           sender_display=asker if same else display(label, "群友")))
    if not question or len(recent) > 200:
        raise StudioError("请填写试聊问题，模拟群聊最多 200 行。")
    stage=payload.get("stage","reply")
    if stage not in ("router","reply"):
        raise StudioError("只允许试算检索规划或主回复。")
    if setup["masked"] and not value["persona"] and stage=="reply":
        raise StudioError("默认人设无法完整展示，请先填入可预览的测试人设。")
    shadow = replace(
        cfg,
        raw=deep_merge(
            cfg.raw,
            {
                "router": {"guidance": value["guidance"] or setup["guidance"],
                           "search_guidance":value["search_guidance"] or setup["search_guidance"]},
            },
        ),
    )
    providers = preferences.resolved_rows(value,"router",setup["reply"]) or setup["router"]
    spec = routing.resolve_row(providers[0], preferences.providers(cfg)) if providers else None
    turn = TurnInfo(asker=asker)
    limit = value["reply_recent"] or setup["reply_recent"]
    route, notes = build_l1_messages(
        L0Input(question=question, recent=planner_rows(recent, limit), turn=turn), cfg=shadow, spec=spec
    )
    packet = compile_context(
        CompileInput(
            persona=preferences.render_persona(
                preferences.reply_instructions(value["persona"] or setup["persona"], value),
                (at if at is not None else int(time.time()))*1000),
            question=question,
            recent=window(recent, limit), turn=turn,
        ),
        cfg=shadow,
    )
    return dict(
        router=route,
        reply=packet.render(),
        stage=stage,
        over=notes["over_hard_cap"],
        recent=notes["recent_kept"],
        reply_recent=packet.notes["recent_kept"], reply_limit=limit,
        lines=len(recent),
        model=MODEL,
    )


def _trial(cfg, path, owner, uid, messages, revision,stage="reply"):
    name = "试规划" if stage=="router" else "试聊"
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise StudioError("本次启动未配置本机试验通道，仍可使用本地预览。", 503)
    spec = ProviderSpec(
        name="studio-lab",
        base_url="http://127.0.0.1:7863/v1",
        model_id=MODEL,
        api_key_env="STUDIO_EVAL_KEY",
        context_window=1000000,
        max_output_tokens=2048,
        timeout_s=90,
    )
    request = CompletionRequest(
        spec=spec,
        purpose=stage,
        messages=tuple(messages),
        temperature=0 if stage=="router" else 0.7,
        extra={"thinking": {"type": "disabled"}},
    )
    meta = dict(purpose="trial", provider=spec.name, model=MODEL, revision=revision,stage=stage)
    worklog.trial(path, owner, uid, "running", meta)
    start = time.monotonic()
    state, text = "failed", ""
    events.emit("人设试聊", "已确认模拟对话，等待"+name+"结果", metrics={
        "模型":MODEL, "消息":len(messages), "输入字数":sum(len(m["content"]) for m in messages)})
    try:
        with closing(OpenAICompatClient()) as client:
            result = client.complete(request)
        usage = usage_summary(result.usage)
        meta["usage"] = {
            k: usage.get(k)
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(usage.get(k)) is int and usage[k] >= 0
        }
        text = public_text(result.text, credentials(cfg)).strip()
        if text:
            state = "completed"
        else:
            meta["reason"] = "empty_reply"
    except Exception:
        meta["reason"] = "model_unavailable"
    finally:
        meta["elapsed_ms"] = max(0, round((time.monotonic() - start) * 1000))
        events.emit("人设试聊", name+("完成" if state=="completed" else "未取得有效结果"),
                    level="INFO" if state=="completed" else "ERROR",
                    metrics={"耗时":events.elapsed(start), "输入 tok":meta.get("usage",{}).get("prompt_tokens"),
                             "输出 tok":meta.get("usage",{}).get("completion_tokens"), "回复字数": len(text)})
        worklog.trial(path, owner, uid, state, meta)
    if state == "failed":
        raise StudioError("这次试聊没有得到可显示的回复。可在运行日志核对。", 502)
    result=dict(id=uid,text=text,usage=meta["usage"],elapsed=meta["elapsed_ms"],model=MODEL,stage=stage)
    if stage=="router":
        from ..search.plan import parse_search_plan
        parsed=parse_search_plan(text,route="l1_router")
        result["valid"]=parsed.ok
        if parsed.ok:
            result.update(local=[p.standalone_query for _,p in parsed.plan.local_plans()],
                          web=parsed.plan.need_web,intent=parsed.plan.intent)
    return result


def _number(n):
    if type(n) is not int or not 0 < n < 2**63:
        raise StudioError("版本编号无效。")
    return n


def dispatch(cfg, action, payload):
    if action not in _INPUTS or set(payload) - _INPUTS[action]:
        raise StudioError("操作或配置字段无效。")
    path = db_path(cfg, "paths.world_db")
    account = payload.get("account")
    with open_readonly(path) as world:
        world.execute("BEGIN")
        accounts = _accounts(world)
        if action == "open" and account is None:
            if not accounts:
                return {"accounts": []}
            account = accounts[0]["id"]
        owner = worklog.identity(world, account)
        info = next(a for a in accounts if a["id"] == account)
        scope = [worklog.identity(world, account, r["id"])[1] for r in info["rooms"]]
        with worklog.open_work(path) as log:
            if action=="imported":
                return settings_import.read(log,owner,_number(payload.get("number")))
            cfg=catalog.overlay(cfg,log,owner)
            if action == "history":
                return _history(log, owner, _number(payload.get("before")))
            if action == "version":
                row = worklog.revision(
                    log, owner, number=_number(payload.get("number"))
                )
                if not row:
                    raise StudioError("没有找到该账号的版本。", 404)
                return _version(row, cfg)
            latest = _version(worklog.revision(log, owner), cfg)
            active = _version(worklog.revision(log, owner, applied=True), cfg)
            if action == "open":
                from .data_public_search import brief
                search=brief(world,log,account)
                history = _history(log, owner)
                incoming=settings_import.header(log,owner)
        setup = _startup(cfg)
        # Only user-managed service addresses are editable metadata. Startup credentials stay private.
        basis = _sign(
            [
                owner,
                scope,
                info,
                setup,
                [s.base_url for s in preferences.providers(cfg).values()],
            ]
        )
        if action == "open":
            return dict(
                accounts=accounts,
                account=account,
                setup=setup,
                basis=basis,
                latest=latest,
                active=active,
                can_trial=bool(os.environ.get("STUDIO_EVAL_KEY")),
                incoming=incoming,
                search=search,
                **history,
            )
        revision = payload.get("revision")
        if (
            type(revision) is not int
            or revision != latest["revision"]
            or payload.get("basis") != basis
        ):
            raise worklog.Conflict(
                "账号、模型或最新版本已变化。请先核对最新版本，当前输入已保留。"
            )
        value = preferences.normalize(payload.get("value"), cfg)
        services={s["name"]:s["version"] for s in setup["registry"]}
        if action=="rule":
            field=payload.get("section")
            if not isinstance(field,str) or field not in preferences.GOVERNANCE:
                raise StudioError("请选择管家规则。")
            return dict(parts=prompt_sections.inspect(field,value[field]))
        if action == "draft":
            return dict(
                revision=worklog.save(path, owner, revision, "draft", value, basis,services=services)
            )
        if action in ("review", "apply"):
            mode = payload.get("mode")
            if mode not in ("activate", "reset"):
                raise StudioError("请选择应用配置或恢复启动配置。")
            final = preferences.DEFAULTS if mode == "reset" else value
            changes = _compare(active["value"], final, setup)
            if not changes and not active.get("invalid") and latest == active:
                raise StudioError("当前内容与生效配置一致。")
            bound = [basis, mode, revision, value, active]
            if action == "review":
                return dict(
                    changes=changes,
                    account=info,
                    ticket=_ticket(bound),
                    value=final,
                    clears=final["capture"]
                    < active.get("previous_capture", active["value"]["capture"]),
                )
            _confirm(payload, bound)
            return dict(
                revision=worklog.save(path, owner, revision, mode, final, basis,services=services)
            )
        # A hand-written preview and its confirmation use the same visible clock, even across minutes.
        issued=int(time.time())
        if action=="trial":
            token=payload.get("ticket")
            stamp=token.split(".",1)[0] if isinstance(token,str) else ""
            if not (stamp.isascii() and stamp.isdigit() and len(stamp)<=11 and 0<=issued-int(stamp)<900):
                raise worklog.Conflict("预览已过期，请重新核对。")
            issued=int(stamp)
        preview = _preview(cfg, setup, value, payload,at=issued)
        bound = [basis, "trial", revision, value, preview]
        if action == "preview":
            return dict(ticket=_ticket(bound,issued=issued), **preview)
        uid = _confirm(payload, bound)
    # The ticket binds both the selected stage and its exact text. No search or tool execution.
    stage=preview["stage"]
    if stage=="router" and preview["over"]:
        raise StudioError("规划输入超出当前窗口，请先调整模拟内容。")
    with events.bind(account=account):
        return _trial(cfg,path,owner,uid,preview[stage],revision,stage)


def _confirm(payload, bound):
    if payload.get("confirm") is not True or not payload.get("ticket"):
        raise StudioError("请先预览并确认操作。")
    return _ticket(bound, payload["ticket"])
