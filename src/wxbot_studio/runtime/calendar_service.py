"""Wake while the operator's Studio server is running. No OS tasks and no auto-enrollment."""

from __future__ import annotations
from threading import Event, Lock, Thread

from . import daily
from ..core import events
from ..curator.manual import Manual


class Calendar:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.stop = Event()
        self.thread = None
        self.lock = Lock()
        self.alerts = {}

    def start(self):
        with self.lock:
            if self.thread is None:
                self.thread = Thread(
                    target=self._run, name="studio-daily", daemon=False
                )
                self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    def status(self, bucket):
        with self.lock:
            return dict(
                running=bool(
                    self.thread and self.thread.is_alive() and not self.stop.is_set()
                ),
                warning=self.alerts.get(bucket) or self.alerts.get("*", ""),
            )

    def _alert(self, key, code):
        with self.lock:
            if self.alerts.get(key) == code:
                return
            if not code:
                self.alerts.pop(key, None)
                return
            self.alerts[key] = code
        events.emit("成员动态", code, level="WARNING")

    def _run(self):
        with events.bind(self.log):
            while not self.stop.is_set():
                try:
                    service = Manual(self.cfg)
                    plans = daily.schedules(service.world_path)
                    self._alert("*", "")
                    for plan in plans:
                        if self.stop.is_set():
                            break
                        with events.bind(account=plan["account"], room=plan["room"]):
                            try:
                                daily.tick(service, plan, stopping=self.stop.is_set)
                                self._alert(plan["bucket"], "")
                            except Exception:
                                self._alert(
                                    plan["bucket"],
                                    "未能执行本群日程，请核对身份、规则与存档。",
                                )
                except Exception:
                    self._alert("*", "无法读取本机日程，稍后重试。")
                self.stop.wait(45)
