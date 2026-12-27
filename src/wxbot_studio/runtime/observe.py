"""Bounded, explicitly started group rehearsal. No control plane for sending."""

from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass
from copy import deepcopy
from threading import Event, Lock, Thread
import os
import secrets
import time

import httpx

from . import inbox, isolated, worker
from ..access.tail import Discontinuity
from ..core import events
from ..core.logging import credentials
from ..curator import shadow
from ..llm.providers import OpenAICompatClient
from ..pipeline.trials import measured_trial
from ..pipeline.turn import TurnDeps
from ..storage import db
from ..storage.jobs import current_ms

DURATIONS = (5, 15, 30, 60, 120)
LIMITS = (0, 1, 3, 5, 10)
LIFETIME_MS = 30 * 60 * 1000


class _Stopped(Exception):
    pass


@dataclass(frozen=True)
class Plan:
    minutes: int = 15
    turns: int = 0
    profile: bool = False

    def __post_init__(self):
        if (
            type(self.minutes) is not int
            or self.minutes not in DURATIONS
            or type(self.turns) is not int
            or self.turns not in LIMITS
            or type(self.profile) is not bool
            or self.profile
            and not self.turns
        ):
            raise ValueError("请选择观察时长和试答范围。")

    def check(self):
        if self.turns and not os.environ.get("STUDIO_EVAL_KEY"):
            raise shadow.Refused("本次未启用 DeepSeek 4.1 Flash。仍可选择只观察。")


class Watch:
    """One run per local Studio console. Progress contains no paths, keys or account addresses."""

    def __init__(self, cfg, selected, plan, log):
        self.cfg, self.selected, self.plan, self.log = cfg, selected, plan, log
        self.lock = Lock()
        self.cancelled = Event()
        self.target = selected.target
        self.key = secrets.token_hex(12)
        self.thread = None
        self.limit_clock = 0
        self.stats = dict(
            key=self.key,
            account=self.target.account,
            room=self.target.room,
            active=True,
            phase="preparing",
            started=current_ms(),
            ended=0,
            until=0,
            heartbeat=0,
            minutes=plan.minutes,
            turns=plan.turns,
            profile=plan.profile,
            revision=selected.revision,
            window=selected.config.get("context.recent_message_count"),
            scanned=0,
            backfill=0,
            received=0,
            own=0,
            queued=0,
            attempted=0,
            simulated=0,
            failures=0,
            parts=0,
            calls=0,
            tokens=0,
            unreported=0,
            records=[],
            note="",
            inflight=False,
        )

    def snapshot(self):
        with self.lock:
            if (
                self.stats["ended"]
                and current_ms() - self.stats["ended"] >= LIFETIME_MS
            ):
                self.stats["records"] = []
            return deepcopy(self.stats)

    def update(self, **values):
        with self.lock:
            self.stats.update(values)

    def check(self):
        if (
            self.cancelled.is_set()
            or self.limit_clock
            and time.monotonic() >= self.limit_clock
        ):
            raise _Stopped()
        isolated.verify_origin(self.cfg, self.selected, profile=self.plan.profile)

    def _diff(self, counts, done):
        with self.lock:
            s = self.stats
            for key in ("own", "backfill", "queued"):
                s[key] += counts[key]
            s["scanned"] += counts["received"] + counts["duplicate"]
            s["received"] += counts["received"] - counts["backfill"]
            s["heartbeat"] = current_ms()

    def _model(self, session, stack):
        if not self.plan.turns:
            return None
        self.plan.check()
        client = stack.enter_context(
            closing(
                OpenAICompatClient(
                    client=httpx.Client(trust_env=False, follow_redirects=False)
                )
            )
        )
        locked = shadow.Loopback(
            client, session, self.cfg, recheck=lambda _: self.check()
        )
        call = measured_trial(
            locked,
            self.cfg.path("paths.world_db"),
            self.selected.owner,
            self.selected.audience,
            purpose="rehearsal",
            label=lambda stage: "群聊预演 · "
            + ("检索规划" if stage == "router" else "主回复"),
        )

        def counted(request):
            self.check()
            if request.purpose not in ("router", "reply"):
                raise shadow.Refused("预演只运行规划和回复。")
            with self.lock:
                if self.stats["calls"] >= 2 * self.plan.turns:
                    raise _Stopped()
                self.stats["calls"] += 1
                self.stats["phase"] = (
                    "planning" if request.purpose == "router" else "replying"
                )
                self.stats["inflight"] = True
            tokens = None
            try:
                result = call(request)
                tokens = result.usage.total_tokens
                return result
            finally:
                with self.lock:
                    self.stats["inflight"] = False
                    if type(tokens) is int and tokens >= 0:
                        self.stats["tokens"] += tokens
                    else:
                        self.stats["unreported"] += 1

        return counted

    def _record(self, item, session):
        result = item.result
        private = credentials(self.cfg)

        def clean(value, limit):
            return shadow.clean(str(value or ""), private, session)[:limit]

        segments = result.would_send_segments if result else ()
        preview = dict(
            time=current_ms(),
            status=item.status,
            parts=item.parts,
            question=clean(result.question, 600) if result else "",
            answer=clean("\n".join(segments), 2400)
            if item.status == "simulated"
            else "",
            calls=len(result.trace.notes.get("calls") or []) if result else 0,
            elapsed=sum(result.timings.values()) if result else 0,
            web=bool(result and result.plan and result.plan.need_web),
            media=dict(
                images=(result.notes.get("media") or {}).get("selected", 0),
                sticker=(result.notes.get("sticker") or {}).get("status", ""),
                tarot=(result.notes.get("tarot_media") or {}).get("status", ""),
            ) if result else {},
            recent=result.packet.notes.get("recent_kept")
            if result and result.packet
            else 0,
        )
        with self.lock:
            s = self.stats
            s["attempted"] += 1
            if item.status == "simulated":
                s["simulated"] += 1
                s["parts"] += item.parts
            else:
                s["failures"] += 1
            s["records"].insert(0, preview)

    def run(self, *, once=False):
        with events.bind(self.log, room=self.target.room, account=self.target.account):
            phase, note = "finished", "观察时间已到。"
            events.emit(
                "群聊预演",
                "准备独立副本",
                metrics={
                    "时长": f"{self.plan.minutes} 分钟",
                    "试答上限": self.plan.turns,
                },
            )
            try:
                self.plan.check()
                with ExitStack() as stack:
                    session = stack.enter_context(
                        isolated.prepare(self.cfg, self.selected, guard=self.check)
                    )
                    self.update(phase="catching_up")
                    session.fetch(guard=self.check, progress=self._diff)
                    stats = self.snapshot()
                    events.emit(
                        "群聊预演",
                        "已核对旧消息和全文索引",
                        metrics={"已核对": stats["scanned"], "补齐": stats["backfill"]},
                    )
                    model = self._model(session, stack)
                    deps = TurnDeps(
                        world=session.world,
                        index=session.index,
                        cfg=session.cfg,
                        call=model,
                        persona=self.selected.persona,
                        persist_trace=True,
                        runtime=self.log,
                    )
                    self.limit_clock = time.monotonic() + self.plan.minutes * 60
                    self.update(
                        phase="watching", until=current_ms() + self.plan.minutes * 60000
                    )
                    while True:
                        self.check()
                        session.fetch(guard=self.check, progress=self._diff)
                        self.update(heartbeat=current_ms(), phase="watching")
                        if model:
                            result = worker.run_next(
                                self.target, deps, guard=self.check, max_attempts=1
                            )
                            if result.status != "idle":
                                self.check()
                                self._record(result, session)
                                if result.status == "held":
                                    phase, note = (
                                        "failed",
                                        "分段回执需要核对，已停止本次预演。",
                                    )
                                    break
                                if self.snapshot()["attempted"] >= self.plan.turns:
                                    note = "已达到设定的试答轮数。"
                                    break
                                continue
                        if once:
                            note = "已核对至本批末端。"
                            break
                        self.cancelled.wait(2)
            except _Stopped:
                if self.cancelled.is_set():
                    phase, note = "cancelled", "已停止观察。"
            except (shadow.Refused, inbox.Stale, Discontinuity) as exc:
                phase, note = "failed", str(exc)
            except Exception as exc:
                phase, note = (
                    "failed",
                    "无法继续本次预演，请检查独立库、网关和运行日志。",
                )
                events.emit(
                    "群聊预演",
                    "预演中断",
                    level="ERROR",
                    metrics={"类型": type(exc).__name__},
                )
            finally:
                self.update(
                    active=False,
                    phase=phase,
                    note=note,
                    ended=current_ms(),
                    inflight=False,
                )
                events.emit(
                    "群聊预演",
                    note,
                    level="ERROR" if phase == "failed" else "INFO",
                    metrics={
                        "试答": self.stats["simulated"],
                        "实发": 0,
                        "模型调用": self.stats["calls"],
                    },
                )


class Controller:
    """No autostart, no daemon work on page open, no duplicate launches from double-clicks."""

    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.lock = Lock()
        self.current = None
        self.used = {}
        self.closed = False

    def start(self, selected, plan, claim):
        plan.check()
        with self.lock:
            if self.closed or self.current and self.current.snapshot()["active"]:
                raise inbox.Stale("已有观察在运行，或服务正在退出。")
            now = time.monotonic()
            self.used = {k: v for k, v in self.used.items() if v > now}
            if not claim or claim in self.used:
                raise inbox.Stale("这次预演已经开始，请查看记录。")
            self.used[claim] = now + 901
            item = Watch(self.cfg, selected, plan, self.log)
            item.thread = Thread(target=item.run, name="studio-watch", daemon=False)
            item.thread.start()
            self.current = item
            return item.snapshot()

    def status(self, account, room, *, stop_key=""):
        with self.lock:
            item = self.current
        if not item:
            if stop_key:
                raise inbox.Stale("没有这次观察。")
            return {"active": False}
        data = item.snapshot()
        if (account, room) != (item.target.account, item.target.room):
            if stop_key:
                raise inbox.Stale("本次观察与所选群不符。")
            return {"active": False, "busy": data["active"]}
        if stop_key:
            if item.key != stop_key:
                raise inbox.Stale("本次观察已变更，请重新确认。")
            item.cancelled.set()
        if data["active"] and item.cancelled.is_set():
            data["phase"] = "stopping"
        with closing(
            db.connect(self.cfg.path("paths.world_db"), readonly=True)
        ) as original:
            item.target.check(original)
        return data

    def close(self):
        with self.lock:
            self.closed = True
            item = self.current
            if item:
                item.cancelled.set()
        if item and item.thread:
            item.thread.join()
