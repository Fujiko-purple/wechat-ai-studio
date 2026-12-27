"""One turn, two distinct model purposes. Only explicitly enabled private diagnostics keep text."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from time import monotonic

from ..context.packet import SECTION_ORDER, SECTION_HEADERS
from ..context.router import build_l1_messages, router_output_limit
from ..core.logging import public_text, credentials
from ..llm.failover import FailoverChain, observed_call
from ..llm.providers import OpenAICompatClient
from ..llm import routing
from ..llm.types import ContextWindowExceeded, NoProviderAvailable
from ..storage import worklog
from . import preferences
from .trace import usage_summary

MAX_TEXT = 400000
MAX_OUTPUT = 48000


def _usage(raw):
    values = usage_summary(raw)
    return {
        k: values.get(k)
        for k in ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
        if type(values.get(k)) is int and values[k] >= 0
    }


def _response_text(result):
    return getattr(result, "text", "") if result else ""


class Observation:
    def __init__(self, call, invoke, cfg, settings, capture, *, guard=None):
        self.guard = guard
        self.call = call
        self.invoke = invoke
        self.cfg = cfg
        self.settings = settings
        self.capture = capture
        self.calls = []
        self.texts = []
        self.remaining = MAX_TEXT
        self.secrets = tuple({s for item in (settings or {}).get("stages",{}).values() for s in credentials(item)} | set(credentials(cfg)))
        self.router_input = None
        self.router_note = {}
        self.reply_builder = None
        self.prepared = {}
        # 每次实际发出的规划请求（按 provider 尝试逐条，保留各消息的独立文本边界）。
        # plain callable / 真实 failover 链都走这里；后续外发检查只信这份，不信原始 L0。
        self.router_visible: list[tuple[str, ...]] = []
        self.router_material_complete = True

    def _stage(self,purpose):
        return (self.settings or {}).get("stages",{}).get(purpose,self.cfg)

    def _order(self, purpose, target):
        order = self.settings.get("orders",self.settings["value"]).get(purpose) if self.settings else None
        if order:
            return order
        if isinstance(target, FailoverChain):
            return target.order
        if isinstance(target, OpenAICompatClient) and not isinstance(self.cfg, Mapping):
            cfg = self._stage(purpose)
            return preferences.defaults(cfg, preferences.providers(cfg), purpose)
        return ()

    @property
    def rebuild_overflow(self):
        target = getattr(self.call, "__self__", None) or self.call
        if (
            not isinstance(target, (OpenAICompatClient, FailoverChain))
            or self.router_input is None
        ):
            return False
        try:
            return len(self._order("router", target)) > 1
        except ValueError:
            return False

    def _effort(self,request):
        if not self.settings:
            return request
        order=self.settings.get("orders",{}).get(request.purpose,())
        if request.spec.name in order:
            row=self.settings["value"][request.purpose][order.index(request.spec.name)]
            if isinstance(row,dict):
                return routing.requested_effort(request,row["effort"])
        return request

    def _prepare(self, original, ready):
        if self.guard:
            self.guard()
        ready=self._effort(ready)
        spec = ready.spec
        if ready.purpose == "router" and self.router_input is not None:
            messages, note = build_l1_messages(
                self.router_input, cfg=self.cfg, spec=spec
            )
            if note["over_hard_cap"]:
                raise ContextWindowExceeded("规划输入超过可用窗口", provider=spec.name)
            self.router_note = note
            ready = replace(
                ready,
                messages=tuple(messages),
                max_output_tokens=router_output_limit(self.cfg, spec),
                metadata=dict(
                    ready.metadata, est_input_tokens=note.get("est_input_tokens")
                ),
            )
        elif (
            ready.purpose == "reply"
            and self.reply_builder is not None
            and spec.name != original.spec.name
        ):
            # Reuse the authorized L2 snapshot, never perform another search or trim reply evidence.
            ready = replace(ready, messages=tuple(self.reply_builder().render()))
        self.prepared[spec.name] = ready
        return ready

    def target(self, purpose):
        target = getattr(self.call, "__self__", None) or self.call
        order = self._order(purpose, target)
        rows=(self.settings or {}).get("value",{}).get(purpose,[])
        managed=(self.settings or {}).get("managed",set())
        linked=purpose in (self.settings or {}).get("value",{}).get("links",{})
        selected=linked or any(isinstance(r,dict) or r in managed for r in rows)
        specs=preferences.providers(self._stage(purpose)) if selected else None
        if isinstance(target, FailoverChain):
            # Isolate attempt lists even when the same client is injected concurrently.
            return target.with_order(order, prepare=self._prepare,specs=specs)
        if len(order) > 1 and isinstance(target, OpenAICompatClient):
            chain = FailoverChain(
                specs or preferences.providers(self._stage(purpose)), order, client_factory=lambda _: target
            )
            return chain.with_order(order, prepare=self._prepare)
        return target

    def __call__(self, request):
        if self.guard:
            self.guard()
        self.prepared = {}
        try:
            target = self.target(request.purpose)
            if not isinstance(target,FailoverChain):
                request=self._effort(request)
        except ValueError as exc:
            self.calls.append(
                dict(
                    purpose=request.purpose,
                    attempts=[
                        dict(
                            provider=request.spec.name,
                            model_id=request.spec.model_id,
                            ok=False,
                            sent=False,
                            reason_code="chain_unavailable",
                        )
                    ],
                )
            )
            raise NoProviderAvailable("此阶段的模型链与当前客户端不匹配。") from exc
        start = monotonic()
        result = None
        failure = None
        failure_usage = {}
        try:
            result = (target.complete(request) if isinstance(target, FailoverChain)
                      else observed_call(self.invoke, request))
            return result
        except Exception as exc:
            failure = getattr(exc, "code", None) or type(exc).__name__
            detail = getattr(exc, "detail", None)
            if isinstance(detail, Mapping):
                failure_usage = _usage(detail.get("usage"))
            raise
        finally:
            # Nothing in the diagnostics is allowed to mask the original result.
            try:
                self.add(
                    request,
                    target,
                    result,
                    failure,
                    max(0, round((monotonic() - start) * 1000)),
                    failure_usage=failure_usage,
                )
            except Exception:
                self.calls.append(dict(purpose=request.purpose, unavailable=True))

    def add(self, request, target, result, failure, elapsed, *, failure_usage=None):
        self._remember_router_visible(request)
        getter = getattr(target, "attempts_trace", None)
        raw = getter() if callable(getter) else []
        attempts = []
        for attempt in raw or []:
            if not isinstance(attempt, Mapping):
                continue
            item = dict(
                provider=public_text(attempt.get("provider"))[:100],
                model_id=public_text(attempt.get("model_id"))[:120],
                sent=attempt.get("sent") is not False,
                ok=attempt.get("ok") is True,
                reason_code=public_text(attempt.get("reason_code"))[:100],
                latency_ms=attempt.get("latency_ms"),
                usage=_usage(attempt.get("usage")),
            )
            # 流式失败/备用诊断：只复制公开计数与稳定码，不复制任何临时正文/私有推理。
            for key in ("executed", "temporary", "partial_usage", "discarded_chars",
                        "failure_kind", "timings", "timeouts", "connect_ms",
                        "first_response_ms", "first_token_ms", "stall_ms", "total_ms"):
                if key in attempt:
                    item[key] = public_text(attempt[key])[:80] if key == "failure_kind" else attempt[key]
            attempts.append(item)
        for attempt in attempts:
            sent = self.prepared.get(attempt["provider"])
            if sent is not None and attempt["sent"]:
                attempt.update(
                    input_chars=sum(
                        len(m["content"])
                        for m in sent.messages
                        if isinstance(m.get("content"), str)
                    ),
                    max_output_tokens=sent.effective_max_output(),
                    window=sent.spec.context_window,
                )
        if self.prepared:
            # The main inspector displays the last actual request, even following an earlier failure.
            request = next(reversed(self.prepared.values()))
        actual = getattr(result, "spec", None) or request.spec
        usage = _usage(getattr(result, "usage", None)) if result is not None else (failure_usage or {})
        if not attempts:
            attempts.append(
                dict(
                    provider=public_text(actual.name)[:100],
                    model_id=public_text(actual.model_id)[:120],
                    sent=True,
                    ok=result is not None,
                    reason_code=public_text(failure)[:100],
                    latency_ms=elapsed,
                    input_chars=sum(
                        len(m["content"])
                        for m in request.messages
                        if isinstance(m.get("content"), str)
                    ),
                    max_output_tokens=request.effective_max_output(),
                    window=actual.context_window,
                    usage=usage,
                )
            )
        elif result is not None and attempts[-1]["ok"]:
            attempts[-1]["usage"] = {**usage, **attempts[-1]["usage"]}
        sent_any = any(a["sent"] for a in attempts)
        rows = [
            dict(
                role=str(m.get("role", ""))[:20],
                chars=len(m["content"]) if isinstance(m.get("content"), str) else None,
            )
            for m in request.messages
            if sent_any
        ]
        meta = dict(
            purpose=request.purpose,
            attempts=attempts,
            elapsed_ms=elapsed,
            streamed=bool(getattr(result, "streamed", False)) if result is not None else False,
            first_response_ms=getattr(result, "first_response_ms", None) if result is not None else None,
            first_token_ms=getattr(result, "first_token_ms", None) if result is not None else None,
            timings=(result.timings.to_trace() if getattr(result, "timings", None) is not None
                     and hasattr(result.timings, "to_trace") else None),
            messages=rows,
            output_chars=len(_response_text(result) or ""),
            images=len(request.images),
            temperature=request.temperature,
            max_output_tokens=request.effective_max_output(),
        )
        self.calls.append(meta)
        if not self.capture or not sent_any:
            return
        messages = self._capture_messages(request)
        prior = []
        for name, prepared in self.prepared.items():
            if prepared.messages != request.messages:
                prior.append(
                    dict(
                        provider=public_text(name, self.secrets),
                        messages=self._capture_messages(prepared),
                    )
                )
        raw = _response_text(result) or ""
        public = public_text(raw, self.secrets)
        self.texts.append(
            dict(
                purpose=request.purpose,
                messages=messages,
                prior=prior,
                output=dict(
                    text=public[:MAX_OUTPUT],
                    redacted=raw != public,
                    truncated=len(public) > MAX_OUTPUT,
                ),
            )
        )

    def _remember_router_visible(self, request):
        """记下观察器实际交给模型的规划消息；每次尝试按该候选窗口重建后的请求为准。"""
        if getattr(request, "purpose", None) != "router":
            return
        try:
            # FailoverChain 在每个候选自己的窗口下重建请求并放入 prepared；
            # 普通注入 callable 不经过重建，直接发出的就是 route 构建的 request。
            sent = list(self.prepared.values()) if self.prepared else [request]
            for ready in sent:
                messages = getattr(ready, "messages", None)
                if not isinstance(messages, (list, tuple)) or not messages:
                    self.router_material_complete = False
                    continue
                texts = []
                for message in messages:
                    if not isinstance(message, Mapping):
                        self.router_material_complete = False
                        continue
                    content = message.get("content")
                    if isinstance(content, str):
                        texts.append(content)
                    else:
                        # 不认识的载荷不能假装核对过。
                        self.router_material_complete = False
                if texts:
                    self.router_visible.append(tuple(texts))
                else:
                    self.router_material_complete = False
        except Exception:
            self.router_material_complete = False

    @property
    def router_material(self) -> tuple[str, ...]:
        """全部实际发出的规划请求中的可见文本；不合并，保留每条消息的独立边界。"""
        return tuple(text for messages in self.router_visible for text in messages)

    def _capture_messages(self, request):
        messages = []
        for m in request.messages:
            text = m.get("content")
            if isinstance(text, str):
                safe = public_text(text, self.secrets)
                piece = safe[: self.remaining]
                self.remaining -= len(piece)
                messages.append(
                    dict(
                        text=piece,
                        truncated=len(safe) > len(piece),
                        redacted=text != safe,
                    )
                )
            else:
                messages.append(dict(text="", omitted=True))
        return messages

    def _spans(self, packet):
        """Store offsets into the recorded message, never a second copy of evidence.

        Check the actual message at each position. Redaction or a future change in
        the rendering contract may remove a boundary. Stop instead of guessing.
        """
        call = next((c for c in self.texts if c["purpose"] == "reply"), None)
        if not call or not packet or not call["messages"]:
            return []
        text = call["messages"][-1]["text"]
        spans, end = [], 0
        for section in SECTION_ORDER:
            if section == "persona":
                continue
            group = [item for item in packet.items if item.section == section]
            if not group:
                continue
            header = ("\n\n" if end else "") + SECTION_HEADERS[section]
            if not text.startswith(header, end):
                return spans
            end += len(header)
            for item in group:
                content = public_text(item.content, self.secrets)
                if not text.startswith("\n- " + content, end):
                    return spans
                start, end = end + 3, end + 3 + len(content)
                prov = item.provenance
                ident = prov.get("identity")
                spans.append(
                    dict(
                        section=section,
                        start=start,
                        end=end,
                        channel=prov.get("channel"),
                        identity_hash=worklog.digest(ident)
                        if isinstance(ident, str)
                        else "",
                        merged_hashes=[
                            worklog.digest(i)
                            for i in prov.get("same_passage", ())
                            if isinstance(i, str)
                        ],
                        object=prov.get("object_id")
                        or (
                            prov.get("parent_id")
                            if prov.get("parent_type") == "object"
                            else None
                        ),
                        version=prov.get("source_version"),
                        updated=prov.get("source_updated_ms"),
                        work=prov.get("work_object_id"),
                        offset=prov.get("span_start"),
                        limit=prov.get("span_end"),
                        scope=prov.get("scope_id"),
                        chapter=prov.get("snippet_source") == "chapters.content",
                        quoted=prov.get("quoted") is True,
                        own=prov.get("is_self") is True,
                    )
                )
        question = public_text(packet.question.strip(), self.secrets)
        if question and text.endswith("【当前问题】\n" + question):
            spans.append(
                dict(section="question", start=len(text) - len(question), end=len(text))
            )
        return spans

    def persist(self, world, trace, packet, reply, plan):
        if not self.capture or not self.texts:
            return
        settings = self.settings
        owner, audience = worklog.identity(
            world, trace.account_scope_id, trace.group_scope_id
        )
        if owner != settings["owner"] or audience != settings["audience"]:
            return
        public = ""
        if reply and not reply.blocked_reason:
            public = public_text(reply.text, self.secrets)
        web = trace.notes.get("web", {})
        queries = []
        for need in getattr(plan, "needs", None) or ():
            state = web.get("results", {}).get(need.key)
            if state in ("ok", "empty", "timeout", "error"):
                query = public_text(need.public_query, self.secrets)[:512]
                if not any(q["text"] == query for q in queries):
                    queries.append(dict(text=query, status=state))
        worklog.record(
            settings["path"],
            trace.trace_id,
            owner,
            audience,
            settings["revision"],
            dict(
                version=1,
                calls=self.texts,
                spans=self._spans(packet),
                final=public[:MAX_OUTPUT],
                final_truncated=len(public) > MAX_OUTPUT,
                searches=queries,
            ),
        )
