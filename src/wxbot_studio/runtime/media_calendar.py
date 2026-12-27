"""Retry enabled plaintext sources while Studio runs, independent of chat access."""

from contextlib import closing
import json
from threading import Event, Lock, Thread

from ..core import events
from ..storage import db, worklog
from . import media_intake


class Calendar:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.stop = Event()
        self.thread = None
        self.lock = Lock()
        self.alerts = set()
        interval = cfg.get("media.scan_interval_seconds", 15)
        self.interval = interval if type(interval) is int and 2 <= interval <= 300 else 15
        batch = cfg.get("media.scan_batch_size", 20)
        self.batch = batch if type(batch) is int and 1 <= batch <= 50 else 20

    def start(self):
        with self.lock:
            if self.thread is None and not self.stop.is_set():
                self.thread = Thread(target=self._run, name="studio-media", daemon=False)
                self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    def _warning(self, scope, failed):
        if not failed:
            self.alerts.discard(scope)
        elif scope not in self.alerts:
            self.alerts.add(scope)
            events.emit("图片接入", "明文图片接入暂未完成，请到素材页核对来源与映射。", level="WARNING",
                        **(dict(account=scope[0], room=scope[1]) if scope else {}))

    def tick(self):
        """One bounded pass; no files or work logs are created for disabled accounts."""
        path = self.cfg.path("paths.world_db")
        if not path or not path.is_file() or "wechat-ai-bot-v3" in (p.casefold() for p in path.resolve().parts):
            raise ValueError("需要已存在的独立 Studio 数据库。")
        with closing(db.connect(path, readonly=True, busy_timeout_ms=1000)) as world:
            if not worklog.exists(world, "media_preferences"):
                return 0
            selected = world.execute("""SELECT ag.account_scope_id,ag.group_scope_id,p.settings_json
                FROM account_groups ag JOIN accounts a ON a.scope_id=ag.account_scope_id
                JOIN groups g ON g.scope_id=ag.group_scope_id
                JOIN media_preferences p ON p.account_scope_id=a.scope_id
                WHERE ag.state='active' AND a.enabled=1 AND g.enabled=1
                ORDER BY ag.account_scope_id,ag.group_scope_id""").fetchall()
        processed = 0
        for account, room, raw in selected:
            if self.stop.is_set():
                break
            scope = (account, room)
            try:
                setting = json.loads(raw)
                if not isinstance(setting, dict) or setting.get("intake_enabled") is not True:
                    continue
                with closing(db.connect(path, busy_timeout_ms=1000)) as world:
                    # sync revalidates enabled settings, account and room authorization.
                    result = media_intake.sync(self.cfg, world, account, room, limit=self.batch, stopping=self.stop.is_set)
                processed += 1
                self._warning(scope, bool(result.get("error") or result["failed"]))
                if result["bound"]:
                    events.emit("图片接入", "已关联本群的明文图片。", account=account, room=room,
                                metrics={"已关联": result["bound"], "等待": result["waiting"]})
            except Exception:
                self._warning(scope, True)
        return processed

    def _run(self):
        with events.bind(self.log):
            while not self.stop.is_set():
                try:
                    self.tick()
                    self._warning(None, False)
                except Exception:
                    self._warning(None, True)
                self.stop.wait(self.interval)
