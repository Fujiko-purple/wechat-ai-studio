"""Resolve only the stages authorized by a governance preview. Never serialize credentials."""

from __future__ import annotations

from dataclasses import dataclass
import os

from ..context.router import estimate_tokens
from ..core.logging import credentials, public_text
from ..llm import routing
from ..llm.catalog import overlay
from ..llm.providers import purpose_extra, resolve_api_key
from ..llm.types import CompletionRequest, ContextWindowExceeded, ProviderSpec
from ..pipeline import preferences
from ..storage import worklog
from .manifest import ACCOUNT, MODEL, Problem
from .workspace import dumps


def local_ready(service):
    return bool(service.llm or os.environ.get("STUDIO_EVAL_KEY"))


def stage(spec):
    if spec.get("archive_ids"):
        return "archive"
    if spec["mode"] == "member_day":
        return "member"
    if any(spec.get(k) for k in ("audit_view", "discover", "probe_topics")):
        return "classify"
    return "curator"


def _catalogue(cfg, owner):
    """Task targets are enabled account registrations, never browser-supplied addresses."""
    for provider in cfg.get("llm.managed", []):
        if not provider["enabled"]:
            continue
        name = provider["name"]
        models = provider.get("profiles") or [
            dict(id=provider["model"], label=provider["model"], window=provider["window"],
                 output=provider["output"], efforts=[dict(label=e, value=e) for e in routing.EFFORTS[2:]])
        ]
        for model in models:
            mid = model["id"]
            token = worklog.digest(["task-target-1", owner, name, mid, provider["version"]])
            yield dict(id=token, provider=name, model=mid, label=model["label"], window=model["window"],
                       output=model["output"], efforts=model["efforts"]), provider["timeout"]


def choices(service, world, scope):
    owner = worklog.identity(world, scope.account_scope_id, scope.group_scope_id)[0]
    try:
        with worklog.open_work(service.world_path) as log:
            cfg = overlay(service.cfg, log, owner)
        return [] if cfg is service.cfg else [row for row, _ in _catalogue(cfg, owner)]
    except (KeyError, ValueError, TypeError, AttributeError, OSError, RecursionError):
        return []


def _direct(cfg, owner, spec):
    for row, timeout in _catalogue(cfg, owner):
        if row["id"] != spec["target_id"]:
            continue
        effort = spec.get("effort", "default")
        if effort not in ("default", "off") and not any(item["value"] == effort for item in row["efforts"]):
            raise Problem("该模型没有此思考档位，请重新选择。")
        values = dict(provider=row["provider"], model=row["model"], timeout=timeout,
                      window=row["window"], output=row["output"], effort=effort)
        return routing.normalize([values], preferences.providers(cfg), cfg)
    raise Problem("所选模型已变更、停用或不属于当前账号。请刷新后重新选择。", 409)


def _read(service, world, scope, stages=(), *, runtime=False, direct=None):
    owner = worklog.identity(world, scope.account_scope_id, scope.group_scope_id)[0]
    try:
        with worklog.open_work(service.world_path) as log:
            active = worklog.revision(log, owner, applied=True)
            if not direct and (not active or active["action"] != "activate"):
                return {}, {}
            cfg = overlay(service.cfg, log, owner)
            if direct:
                if cfg is service.cfg:
                    raise Problem("当前账号没有已登记的模型。", 409)
                selected = _direct(cfg, owner, direct)
                values = {k: selected for k in stages}
            else:
                values = preferences.effective(preferences.normalize(active["value"], cfg, saved=True),cfg)
            if runtime:
                used = {routing.source_name(row) for k in stages for row in values[k]}
                cfg = overlay(service.cfg, log, owner, decrypt=used)
        registry = {s["name"]: s["version"] for s in cfg.get("llm.managed", [])}
        entries = preferences.providers(cfg)
        public = {}
        material = {}
        for key in stages or routing.TASKS:
            for raw in values[key]:
                choice = routing.resolve_row(raw, entries)
                if any(
                    public_text(s, credentials(cfg)) != s
                    for s in (choice.name, choice.model_id)
                ):
                    raise ValueError("private")
                effort = (
                    raw.get("effort", "default") if isinstance(raw, dict) else "default"
                )
                public.setdefault(key, []).append(
                    dict(
                        provider=choice.name,
                        model=choice.model_id,
                        timeout=choice.timeout_s,
                        window=choice.context_window,
                        output=choice.max_output_tokens,
                        effort=effort,
                        use_streaming=choice.use_streaming,
                        connect_timeout_s=choice.connect_timeout_s,
                        first_response_timeout_s=choice.first_response_timeout_s,
                        stall_timeout_s=choice.stall_timeout_s,
                        signature=worklog.digest(
                            [
                                choice.base_url,
                                choice.extra,
                                registry.get(choice.name, 0),
                                choice.use_streaming,
                                choice.connect_timeout_s,
                                choice.first_response_timeout_s,
                                choice.stall_timeout_s,
                            ]
                        ),
                    )
                )
                material.setdefault(key, []).append((choice, effort))
        return public, material
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OSError,
        RecursionError,
    ) as e:
        raise Problem("无法核对账号模型，请检查已生效的模型设置。", 409) from e


def available(service, world, scope):
    try:
        return list(_read(service, world, scope)[0])
    except Problem:
        return []


def _label(rows):
    return " → ".join(
        f"{r['provider']} / {r['model']}（{r['timeout']:g} 秒）" for r in rows
    )


def _routes(service, world, scope, spec, *, runtime=False):
    primary = stage(spec)
    names = ["screen", primary] if spec.get("screen") else [primary]
    routes, material = _read(service, world, scope, names, runtime=runtime,
                             direct=spec if spec.get("target_id") else None)
    if not routes:
        raise Problem(
            "当前任务还没有指定账号模型。请先应用相应设置，或选择本机试验。", 409
        )
    for k in names:
        if k in routes:
            continue
        if not local_ready(service):
            raise Problem(
                "还需为" + routing.ROLES[k][0] + "选择模型，或启用本机试验通道。", 409
            )
        routes[k] = [
            dict(
                provider="studio-govern",
                model=MODEL,
                timeout=60,
                trial=True,
                use_streaming=False,
                connect_timeout_s=None,
                first_response_timeout_s=None,
                stall_timeout_s=None,
            )
        ]
        material[k] = [None]
    return {key: routes[key] for key in names}, material


def bind(service, world, scope, spec):
    if spec["model"] != ACCOUNT:
        return
    routes, _ = _routes(service, world, scope, spec)
    spec["model_routes"] = routes
    spec["model_label"] = " / ".join(
        routing.ROLES[k][0] + " · " + _label(rows) for k, rows in routes.items()
    )
    # Fixed single-step reviews may use their approved backup positions. Never expand investigation budgets.
    if spec.get("audit_view") or spec.get("archive_ids"):
        spec["budget"]["calls"] = len(routes[stage(spec)])


def bind_day(service, world, scope, spec):
    if "member" in _read(service, world, scope, ["member"])[0]:
        spec["model"] = ACCOUNT
        bind(service, world, scope, spec)
    elif not local_ready(service):
        raise Problem("成员动态尚无可用模型，请配置该阶段或启用本机试验。", 409)


def attempts(spec):
    return len(spec.get("model_routes", {}).get("member", ())) or 1


def same(previous, spec):
    if previous.get("model_routes") != spec.get("model_routes") or (
        "model" in spec and (previous.get("target_id") != spec.get("target_id")
                             or previous.get("effort","default") != spec.get("effort","default")
                             or previous.get("gateway_thinking","default") != spec.get("gateway_thinking","default"))
    ):
        raise Problem(
            "原任务的模型、服务或顺序已变化，不能复用其断点。请重新预览。", 409
        )


@dataclass(frozen=True)
class Attempt:
    provider: str
    model: str
    timeout: float
    index: int
    task: str
    target: ProviderSpec | None
    effort: str = "default"


def request_output(window: int, output: int, messages) -> int:
    """Estimate room for this turn without trimming input or changing the approved model."""
    estimate = 12
    for message in messages:
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = dumps(content)
        if message.get("tool_calls"):
            content += dumps(message["tool_calls"])
        if message.get("tool_call_id"):
            content += message["tool_call_id"]
        # The word estimator alone treats a long opaque identifier as a single word.
        estimate += 8 + max(estimate_tokens(content), (len(content) + 3) // 4)
    room = window - estimate
    # Leave space for a short JSON action, respecting even smaller explicit output limits.
    return min(output, room) if room >= min(64, output) else 0


class Approved:
    def __init__(self, service, world, scope, spec, client, pinned):
        self.service = service
        self.world = world
        self.scope = scope
        self.spec = spec
        self.client = client
        self.pinned = pinned
        self._display = None

    def take_display(self):
        note, self._display = self._display, None
        return note

    def choices(self, probe_type):
        routes, material = _routes(
            self.service, self.world, self.scope, self.spec, runtime=True
        )
        same(self.spec, dict(model_routes=routes))
        key = (
            "screen"
            if probe_type in ("screen", "origin") and "screen" in routes
            else stage(self.spec)
        )
        for i, entry in enumerate(material[key]):
            if i:
                # Settings may change while the previous provider is in flight.
                latest, updated = _routes(
                    self.service, self.world, self.scope, self.spec, runtime=True
                )
                same(self.spec, dict(model_routes=latest))
                entry = updated[key][i]
            if entry:
                target, effort = entry
                yield Attempt(
                    target.name,
                    target.model_id,
                    target.timeout_s,
                    i,
                    key,
                    target,
                    effort,
                )
            else:
                yield Attempt("studio-govern", MODEL, 60, i, key, None)

    @staticmethod
    def fits(choice, messages):
        target = choice.target
        return target is None or request_output(
            target.context_window, target.max_output_tokens, messages
        ) > 0

    def complete(self, choice, messages, remaining):
        self._display = None
        if choice.target is None:
            if hasattr(self.pinned, "text") and not self.pinned.plain:
                result, self._display = self.pinned.text(messages)
                return result
            return self.pinned(messages)
        target = choice.target
        output = request_output(target.context_window, target.max_output_tokens, messages)
        if not output:
            raise ContextWindowExceeded("当前请求没有足够的输出空间。", provider=target.name)
        if self.service.llm:
            return self.pinned(messages)
        extra = {**purpose_extra("curator"), "response_format": {"type": "json_object"}}
        notes = []
        req = routing.requested_effort(
            CompletionRequest(
                messages=tuple(messages),
                spec=target,
                purpose="curator",
                temperature=0,
                max_output_tokens=output,
                extra=extra,
                timeout_s=min(target.timeout_s, max(0.1, remaining)),
                on_governance_metadata=notes.append,
            ),
            choice.effort,
        )
        result = self.client.complete(req)
        self._display = notes.pop() if notes else None
        stats = result.usage
        return dict(
            content=public_text(result.text, (resolve_api_key(target)[0],)),
            usage={
                k: getattr(stats, k, None)
                for k in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "latency_ms",
                )
            },
        )


def worker(service, world, scope, spec, client, pinned):
    if spec["model"] != ACCOUNT:
        return pinned
    return Approved(service, world, scope, spec, client, pinned)
