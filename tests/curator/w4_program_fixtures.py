"""W4 程序运行器测试专用替身程序；不进入正式注册表。"""
from __future__ import annotations

import os
import time


def slow_loop(data, ctx):
    while True:
        ctx.checkpoint("slow-loop")
        if data.get("wait_for_deadline"):
            time.sleep(0.05)
    return {"unreachable": True}


def crash_exit(data, ctx):
    os._exit(int(data.get("code", 7)))


def large_output(data, ctx):
    return {"text": "x" * int(data.get("chars", 4096))}


def noisy(data, ctx):
    print("sk-test-FAKE123456 CUSTOM_TOPSECRET_991 " + ("A" * int(data.get("stdout_chars", 4000))))
    print("Bearer syntheticBearerToken12345 CUSTOM_TOPSECRET_991 " + ("B" * int(data.get("stderr_chars", 4000))), file=__import__("sys").stderr)
    return {"env_secret_visible": os.environ.get("W4_TEST_SECRET") is not None, "ok": True}


def artifact_writer(data, ctx):
    ctx.add_artifact(
        data.get("name", "report.json"), data.get("content", '{"ok":true}'),
        media_type=data.get("media_type", "application/json"),
    )
    return {"written": True}


def raise_error(data, ctx):
    raise RuntimeError(str(data.get("message", "synthetic failure")))


def echo(data, ctx):
    return {"echo": data.get("value")}
