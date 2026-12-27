"""R6 记忆后台创建/托管生命周期回归：仅装配与 uvicorn/其他后台替身，不启动真实服务。"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]

from wxbot_studio.admin.app import create_app, serve
from wxbot_studio.admin.security import AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.runtime import memory_worker
from wxbot_studio.runtime.memory_worker import MemoryWorker
from wxbot_studio.storage import worklog

PORT = 18903
ORIGIN = "http://127.0.0.1:" + str(PORT)


def make_config(tmp: Path) -> Config:
    raw = {
        "app": {"name": "wxbot-memory-lifecycle", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db")},
        "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [ORIGIN]},
        "llm": {"providers": []},
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


class FakeBackground:
    def __init__(self, name, events, *, fail_start=False, fail_close=False):
        self.name = name
        self.events = events
        self.fail_start = fail_start
        self.fail_close = fail_close
        self.started = False
        self.close_called = False
        self.joined = False

    def start(self):
        self.events.append(("start", self.name))
        if self.fail_start:
            raise RuntimeError(self.name + " start failed")
        self.started = True

    def close(self):
        self.close_called = True
        self.events.append(("close", self.name))
        if self.fail_close:
            raise RuntimeError(self.name + " close failed")
        self.joined = True


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-lifecycle-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)

    def app(self):
        return create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))

    def install_fakes(self, app, events, *, memory_worker_fake=None, **faults):
        backgrounds = {}
        for name in ("calendar", "memo_calendar", "media_calendar", "channels", "rehearsal"):
            fake = FakeBackground(name, events,
                                  fail_start=faults.get(name + "_start") is True,
                                  fail_close=faults.get(name + "_close") is True)
            setattr(app.state, name, fake)
            backgrounds[name] = fake
        if memory_worker_fake is None:
            memory_worker_fake = FakeBackground(
                "memory_worker", events,
                fail_start=faults.get("memory_worker_start") is True,
                fail_close=faults.get("memory_worker_close") is True)
        app.state.memory_worker = memory_worker_fake
        backgrounds["memory_worker"] = memory_worker_fake
        return backgrounds

    @staticmethod
    def fake_uvicorn(state):
        module = types.ModuleType("uvicorn")

        class FakeConfig:
            def __init__(self, app, **kwargs):
                self.app = app
                self.kwargs = kwargs

        class FakeServer:
            def __init__(self, config):
                self.config = config
                self.should_exit = False
                state["server"] = self

            def run(self):
                app = self.config.app
                state["run_called"] = True
                state["started_at_run"] = list(state["events"])
                state["should_exit_at_run"] = self.should_exit
                state["is_stopping_at_run"] = app.state.is_stopping()
                worker = app.state.memory_worker
                thread = getattr(worker, "thread", None)
                state["worker_thread_at_run"] = thread
                state["worker_alive_at_run"] = bool(thread is not None and thread.is_alive())
                error = state.get("run_error")
                if error is not None:
                    raise error

        module.Config = FakeConfig
        module.Server = FakeServer
        return module

    def test_create_app_only_constructs_worker_without_start_or_io(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("create_app must not touch memory storage or model client")

        with ExitStack() as stack:
            stack.enter_context(patch.object(memory_worker, "MemoryModelAdapter", side_effect=forbidden))
            stack.enter_context(patch.object(memory_worker.db, "connect", side_effect=forbidden))
            stack.enter_context(patch.object(memory_worker.memory_drafts, "process_pending", side_effect=forbidden))
            stack.enter_context(patch.object(memory_worker.memory_drafts, "reconcile", side_effect=forbidden))
            app = self.app()
        worker = app.state.memory_worker
        self.assertIsInstance(worker, MemoryWorker)
        self.assertIsNone(worker.thread)
        self.assertFalse(worker.stop.is_set())
        self.assertFalse(worker.closed)
        self.assertFalse(self.tmp.joinpath("world.db").exists())
        self.assertFalse(worklog.location(self.tmp / "world.db").exists())

    def test_serve_starts_other_backgrounds_and_memory_worker_and_joins_on_exit(self):
        app = self.app()
        events = []
        real_worker = MemoryWorker(self.cfg, app.state.runtime, idle_s=30.0,
                                   now=lambda: 1_700_000_000_000, error_backoff_s=5.0)
        app.state.memory_worker = real_worker
        backgrounds = {}
        for name in ("calendar", "memo_calendar", "media_calendar", "channels", "rehearsal"):
            fake = FakeBackground(name, events)
            setattr(app.state, name, fake)
            backgrounds[name] = fake
        state = {"events": events, "run_error": None}
        fake_uvicorn = self.fake_uvicorn(state)
        with patch.dict(sys.modules, {"uvicorn": fake_uvicorn}):
            serve(app, host="127.0.0.1", port=PORT)
        self.assertTrue(state.get("run_called"))
        self.assertIsNotNone(state.get("worker_thread_at_run"))
        self.assertTrue(state.get("worker_alive_at_run"))
        starts = [name for kind, name in state["started_at_run"] if kind == "start"]
        self.assertEqual(starts, ["calendar", "memo_calendar", "media_calendar", "channels"])
        self.assertFalse(any(kind == "close" for kind, _ in state["started_at_run"]))
        self.assertTrue(all(fake.joined for fake in backgrounds.values()))
        self.assertTrue(all(fake.close_called for fake in backgrounds.values()))
        self.assertIsNotNone(real_worker.thread)
        self.assertFalse(real_worker.thread.is_alive())
        self.assertTrue(real_worker.closed)
        self.assertFalse(app.state.is_stopping())

    def test_serve_closes_and_joins_all_backgrounds_on_start_or_run_failures(self):
        scenarios = [
            ("channels_start", "channels", "channels start failed"),
            ("memory_worker_start", "memory_worker", "memory_worker start failed"),
            ("run_error", "server", "server run failed"),
            ("channels_close", "close", "channels close failed"),
        ]
        for key, mode, message in scenarios:
            with self.subTest(key=key):
                app = self.app()
                events = []
                faults = {}
                if key == "channels_start":
                    faults["channels_start"] = True
                elif key == "memory_worker_start":
                    faults["memory_worker_start"] = True
                elif key == "channels_close":
                    faults["channels_close"] = True
                backgrounds = self.install_fakes(app, events, **faults)
                state = {"events": events, "run_error": RuntimeError("server run failed") if key == "run_error" else None}
                fake_uvicorn = self.fake_uvicorn(state)
                with patch.dict(sys.modules, {"uvicorn": fake_uvicorn}):
                    with self.assertRaises(RuntimeError) as caught:
                        serve(app, host="127.0.0.1", port=PORT)
                self.assertEqual(str(caught.exception), message)
                self.assertFalse(app.state.is_stopping())
                for name, fake in backgrounds.items():
                    self.assertTrue(fake.close_called, name)
                    if not (key == "channels_close" and name == "channels"):
                        self.assertTrue(fake.joined, name)
                if key == "channels_start":
                    self.assertFalse(backgrounds["channels"].started)
                    self.assertFalse(backgrounds["memory_worker"].started)
                elif key == "memory_worker_start":
                    self.assertFalse(backgrounds["memory_worker"].started)
                    self.assertTrue(all(backgrounds[name].started for name in
                                        ("calendar", "memo_calendar", "media_calendar", "channels")))
                elif key == "run_error":
                    self.assertTrue(state.get("run_called"))
                    self.assertTrue(all(backgrounds[name].started for name in
                                        ("calendar", "memo_calendar", "media_calendar", "channels", "memory_worker")))

    def test_serve_keeps_primary_server_error_while_closing_everything_after_close_failure(self):
        app = self.app()
        events = []
        backgrounds = self.install_fakes(app, events, channels_close=True)
        state = {"events": events, "run_error": RuntimeError("server run failed")}
        fake_uvicorn = self.fake_uvicorn(state)
        with patch.dict(sys.modules, {"uvicorn": fake_uvicorn}):
            with self.assertRaises(RuntimeError) as caught:
                serve(app, host="127.0.0.1", port=PORT)
        self.assertEqual(str(caught.exception), "server run failed")
        self.assertFalse(app.state.is_stopping())
        for name, fake in backgrounds.items():
            self.assertTrue(fake.close_called, name)
            if name != "channels":
                self.assertTrue(fake.joined, name)
        self.assertTrue(backgrounds["memory_worker"].joined)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
