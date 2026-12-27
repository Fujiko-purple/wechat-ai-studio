"""成功事件记忆稿的单消费者后台：只在 Studio 前台服务存活期间运行。

一个工作线程、每次 process_pending(limit=1)、每个任务新建一个 MemoryModelAdapter 上下文；
不另开线程、不重做已确认事件、不修改审批或队列，也不在未配置时创建工作库或调用模型。
"""
from __future__ import annotations

from contextlib import closing
import math
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
import time

from ..core import events
from ..storage import db
from ..storage.jobs import current_ms
from . import memory_drafts
from .memory_model import MemoryModelAdapter

IDLE_S = 1.0
ERROR_BACKOFF_S = 5.0
LEASE_MS = 60_000
DEADLINE_MS = 30_000
RECONCILE_LIMIT = 50
RECONCILE_INTERVAL_S = 30.0
ERROR_MESSAGE = "记忆工作稿后台暂时无法处理，稍后重试。"


class MemoryWorkerStopped(RuntimeError):
    """关机途中阻止后续候选模型调用；固定消息，不带请求或异常内容。"""


def _positive_seconds(value, label):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or float(value) <= 0):
        raise ValueError(label + " 必须是大于 0 的有限秒数。")
    return float(value)


class MemoryWorker:
    """前台服务内的单个记忆消费线程；start/close 幂等且可由 stop Event 中断等待。"""

    def __init__(self, cfg, log=None, *, client_factory=None, now=None, monotonic=None,
                 idle_s=IDLE_S, error_backoff_s=ERROR_BACKOFF_S, reconcile_interval_s=RECONCILE_INTERVAL_S,
                 lease_ms=LEASE_MS, deadline_ms=DEADLINE_MS, reconcile_limit=RECONCILE_LIMIT):
        if client_factory is not None and not callable(client_factory):
            raise ValueError("client_factory 必须是可调用对象。")
        if monotonic is not None and not callable(monotonic):
            raise ValueError("monotonic 必须是可调用对象。")
        if type(lease_ms) is not int or not 1000 <= lease_ms <= 600000:
            raise ValueError("任务租约应为 1000 到 600000 毫秒的整数。")
        if type(deadline_ms) is not int or not 100 <= deadline_ms <= 600000:
            raise ValueError("单任务时限应为 100 到 600000 毫秒的整数。")
        if type(reconcile_limit) is not int or not 1 <= reconcile_limit <= 200:
            raise ValueError("启动补偿批量应为 1 到 200 的整数。")
        self.cfg = cfg
        self.log = log
        self.stop = Event()
        self.thread = None
        self._lock = Lock()
        self._started = False
        self._closed = False
        self._client_factory = client_factory
        self._now_arg = now
        self._clock = current_ms if now is None else (now if callable(now) else (lambda: now))
        self._monotonic = monotonic
        self._timer = monotonic or time.monotonic
        self.idle_s = _positive_seconds(idle_s, "空闲等待")
        self.error_backoff_s = _positive_seconds(error_backoff_s, "错误退避")
        self.reconcile_interval_s = _positive_seconds(reconcile_interval_s, "周期补偿间隔")
        self.lease_ms = lease_ms
        self.deadline_ms = deadline_ms
        self.reconcile_limit = reconcile_limit
        self.warning = ""
        self.errors = 0
        self.cycles = 0
        self.processed = 0
        self.last_reconcile = {}

    @property
    def closed(self):
        return self._closed

    def status(self):
        with self._lock:
            thread = self.thread
            return {
                "running": bool(thread is not None and self._started and thread.is_alive()
                                and not self.stop.is_set() and not self._closed),
                "warning": self.warning,
                "errors": self.errors,
                "cycles": self.cycles,
                "processed": self.processed,
                "reconcile": dict(self.last_reconcile) if isinstance(self.last_reconcile, dict) else {},
            }

    def start(self):
        with self._lock:
            if self._started or self._closed:
                return
            thread = Thread(target=self._run, name="studio-memory-worker", daemon=False)
            self.thread = thread
            try:
                thread.start()
            except Exception:
                self.thread = None
                self.warning = "memory_worker_start_failed"
                raise
            self._started = True

    def close(self):
        with self._lock:
            self.stop.set()
            self._closed = True
            thread = self.thread
            started = self._started
        if started and thread is not None and thread is not current_thread():
            thread.join()

    def _clock_value(self):
        if self._now_arg is None:
            return None
        return int(self._clock())

    def _note_error(self, reason):
        with self._lock:
            changed = self.warning != reason
            self.warning = reason
            self.errors += 1
        if changed:
            try:
                events.emit("记忆工作稿", ERROR_MESSAGE, level="WARNING")
            except Exception:
                pass

    def _clear_error(self, *, keep_reconcile=False):
        with self._lock:
            if self.warning and not (keep_reconcile and self.warning == "memory_worker_reconcile_failed"):
                self.warning = ""

    def _reconcile_once(self):
        raw_path = self.cfg.path("paths.world_db")
        if raw_path is None:
            return {"status": "skipped", "reason": "no_world"}
        world_path = Path(raw_path)
        if not world_path.is_file():
            return {"status": "skipped", "reason": "no_world"}
        with closing(db.connect(world_path, readonly=True)) as world:
            return memory_drafts.reconcile(world, now=self._clock_value(), limit=self.reconcile_limit)

    def _consume_once(self):
        if self.stop.is_set():
            return {"processed": 0, "status": "stopped"}
        raw_path = self.cfg.path("paths.world_db")
        if raw_path is None:
            return {"processed": 0, "status": "not_configured", "remaining": 0}
        world_path = str(raw_path)
        box = {}

        def guarded(request):
            if self.stop.is_set():
                raise MemoryWorkerStopped("memory worker stopping")
            if "adapter" not in box:
                options = {}
                if self._client_factory is not None:
                    options["client"] = self._client_factory()
                if self._now_arg is not None:
                    options["now"] = self._now_arg
                if self._monotonic is not None:
                    options["monotonic"] = self._monotonic
                context = MemoryModelAdapter(self.cfg, world_path, **options)
                box["context"] = context
                box["adapter"] = context.__enter__()
            return box["adapter"](request)

        try:
            return memory_drafts.process_pending(
                world_path, guarded, now=self._clock_value(), limit=1,
                lease_ms=self.lease_ms, deadline_ms=self.deadline_ms,
            )
        finally:
            context = box.get("context")
            if context is not None:
                context.__exit__(None, None, None)

    def _run(self):
        timer = self._timer
        with events.bind(self.log):
            if not self.stop.is_set():
                try:
                    self.last_reconcile = self._reconcile_once()
                    self._clear_error()
                except Exception:
                    self._note_error("memory_worker_reconcile_failed")
                    if self.stop.wait(self.error_backoff_s):
                        return
            next_reconcile = timer() + self.reconcile_interval_s
            while not self.stop.is_set():
                if timer() >= next_reconcile:
                    try:
                        self.last_reconcile = self._reconcile_once()
                    except Exception:
                        self._note_error("memory_worker_reconcile_failed")
                        next_reconcile = timer() + max(self.reconcile_interval_s, self.error_backoff_s)
                    else:
                        self._clear_error()
                        next_reconcile = timer() + self.reconcile_interval_s
                    if self.stop.is_set():
                        return
                self.cycles += 1
                try:
                    result = self._consume_once()
                except Exception:
                    self._note_error("memory_worker_cycle_failed")
                    if self.stop.wait(self.error_backoff_s):
                        return
                    continue
                processed = result.get("processed", 0) if isinstance(result, dict) else 0
                if type(processed) is int and processed > 0:
                    self.processed += processed
                outcomes = result.get("results") if isinstance(result, dict) else None
                failed = isinstance(outcomes, list) and any(
                    isinstance(item, dict) and item.get("status") in ("failed", "lost") for item in outcomes
                )
                if failed:
                    self._note_error("memory_worker_job_failed")
                    if self.stop.is_set() or self.stop.wait(self.error_backoff_s):
                        return
                    continue
                self._clear_error(keep_reconcile=True)
                if self.stop.is_set():
                    return
                if type(processed) is int and processed > 0:
                    continue
                remaining = next_reconcile - timer()
                wait_s = self.idle_s if remaining <= 0 else min(self.idle_s, remaining)
                if wait_s <= 0:
                    continue
                if self.stop.wait(wait_s):
                    return
