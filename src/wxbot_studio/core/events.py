"""One in-memory runtime log per Studio process/app. Never use it as a job store.

Only emit operation names, validated local references and aggregate metrics. No request
bodies, exception strings, group messages, user instructions or provider responses.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import re
import secrets
from threading import Lock
import time

from .logging import credentials, public_text


class RuntimeLog:
    def __init__(self, cfg=None, capacity=2000):
        self.capacity = max(1, min(5000, int(capacity)))
        self.instance = secrets.token_hex(8)
        self.started = int(time.time() * 1000)
        self._secrets = credentials(cfg)
        self._lock = Lock()
        self._rows = deque(maxlen=self.capacity)
        self._seq = 0

    def _text(self, value, limit):
        text = public_text(value, self._secrets)
        return " ".join(text.split())[:limit]

    def write(self, source, message, *, level="INFO", metrics=None, context=None):
        # Format outside the lock. Do not block an emitter on a subscriber or on I/O.
        row = {
            "source": self._text(source, 28),
            "message": self._text(message, 360),
            "level": level if level in ("INFO", "WARNING", "ERROR") else "INFO",
            "metrics": {},
        }
        for key, value in (metrics or {}).items():
            if len(row["metrics"]) == 8:
                break
            if type(value) not in (str, int, float) or value == "":
                continue
            if re.search(
                r"secret|passwd|cookie|api.?key|authorization|password|prompt$|token$",
                key,
                re.I,
            ):
                continue
            row["metrics"][self._text(key, 18)] = self._text(str(value), 64)
        context = context or {}
        for k in ("account", "room", "step"):
            n = context.get(k)
            if type(n) is int and 0 < n < 2**53:
                row[k] = n
        for k in ("run", "trace", "operation"):
            ref = context.get(k)
            if isinstance(ref, str) and re.fullmatch(r"[\w.-]{1,100}", ref, re.ASCII):
                if self._text(ref, 100) == ref:
                    row[k] = ref
        with self._lock:
            self._seq += 1
            row.update(seq=self._seq, ts=int(time.time() * 1000))
            self._rows.append(row)

    def read(self, cursor=None, *, limit=200):
        """Atomic tail + cursor. A reader can resume across wraps and identify restarts."""
        limit = min(self.capacity, max(1, limit))
        with self._lock:
            end = self._seq
            first = end - len(self._rows)
            reset = False
            if cursor is None:
                start = max(first, end - limit)
            else:
                instance, index = cursor
                reset = instance != self.instance or index > end
                start = max(first, end - limit) if reset else index
            gap = max(0, first - start)
            after = max(first, start)
            # No O(capacity) copies when the client has already caught up.
            rows = []
            if after < end:
                rows = list(self._rows)[after - first : after - first + limit]
            last = rows[-1]["seq"] if rows else end
            return dict(
                instance=self.instance,
                started=self.started,
                capacity=self.capacity,
                count=len(self._rows),
                total=end,
                cursor=f"{self.instance}:{last}",
                more=last < end,
                reset=reset,
                missed=gap,
                items=rows,
            )


_current = ContextVar("studio_runtime", default=(None, {}))


@contextmanager
def bind(log=None, **identity):
    """Carry only local IDs across nested operations. Never share state between apps."""
    old, info = _current.get()
    if log is not None and log is not old:
        info = {}
    token = _current.set((log if log is not None else old, {**info, **identity}))
    try:
        yield
    finally:
        _current.reset(token)


def identify(account, room):
    # Updated only inside a per-turn bind() context, which resets it on all exits.
    log, info = _current.get()
    if log is not None:
        _current.set((log, dict(info, account=account, room=room)))


def worker(fn, **identity):
    """A new background thread inherits a console, without inheriting the HTTP request."""
    log, info = _current.get()
    context = {**info, **identity}

    def run():
        with bind(log, **context):
            return fn()

    return run


def emit(source, message, *, level="INFO", metrics=None, **identity):
    log, info = _current.get()
    if log is not None:
        try:
            log.write(
                source,
                message,
                level=level,
                metrics=metrics,
                context={**info, **identity},
            )
        except Exception:
            # A telemetry failure may never change the result of an operation.
            pass


def operation():
    return secrets.token_hex(6)


def elapsed(start):
    return f"{max(0, round((time.monotonic() - start) * 1000))} ms"


def model_metrics(result):
    usage = getattr(result, "usage", None)
    return {
        "输入 tok": getattr(usage, "prompt_tokens", None),
        "输出 tok": getattr(usage, "completion_tokens", None),
        "合计 tok": getattr(usage, "total_tokens", None),
        "输出字数": len(getattr(result, "text", "") or ""),
    }
