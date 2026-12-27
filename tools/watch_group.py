"""Observe one group in a temporary copy. There is no send or deployment option."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from run_admin import _configured_gateway, _find_text_copy
from wxbot_studio.access.tail import Discontinuity
from wxbot_studio.core.config import deep_merge, load_config
from wxbot_studio.core.events import RuntimeLog
from wxbot_studio.curator.shadow import Refused
from wxbot_studio.runtime import isolated, observe, inbox


def report(watch):
    stats = watch.snapshot()
    # Never print per-message identifiers, query strings, drafts or file paths.
    print(
        json.dumps(
            {
                k: v
                for k, v in stats.items()
                if k
                not in (
                    "key",
                    "records",
                    "room",
                    "account",
                    "owner",
                    "started",
                    "ended",
                    "until",
                    "heartbeat",
                )
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        flush=True,
    )
    return stats["phase"]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="独立副本核对一个群。默认只观察，始终禁发。"
    )
    parser.add_argument(
        "--account", type=int, required=True, help="Studio 账号范围编号"
    )
    parser.add_argument("--room", type=int, required=True, help="Studio 群范围编号")
    parser.add_argument(
        "--text-copy", action="store_true", help="自动查找已验证的全文副本"
    )
    times = parser.add_mutually_exclusive_group(required=True)
    times.add_argument(
        "--once", action="store_true", help="补齐并核对至当前批末端，随后退出"
    )
    times.add_argument("--minutes", type=int, choices=observe.DURATIONS)
    parser.add_argument(
        "--turns",
        type=int,
        default=0,
        choices=observe.LIMITS,
        help="仅对新呼叫试答，最多指定轮数，默认 0",
    )
    parser.add_argument(
        "--configured-gateway",
        action="store_true",
        help="允许将近期上下文和选材经本机反代交给指定 DeepSeek 并记录用量",
    )
    opts = parser.parse_args(argv)
    if bool(opts.turns) != opts.configured_gateway or opts.turns and opts.once:
        parser.error(
            "试答需要同时明确 --minutes、非零 --turns 和 --configured-gateway。"
        )
    try:
        cfg = load_config()
        if opts.text_copy:
            index, _ = _find_text_copy(cfg.path("paths.world_db"))
            cfg = replace(
                cfg, raw=deep_merge(cfg.raw, dict(paths=dict(index_db=str(index))))
            )
        if opts.turns and not _configured_gateway(cfg):
            raise Refused("本机网关不可用。")
        selected = isolated.selection(cfg, opts.account, opts.room)
        plan = observe.Plan(opts.minutes or 5, opts.turns)
        if opts.once:
            item = observe.Watch(cfg, selected, plan, RuntimeLog(cfg))
            item.run(once=True)
        else:
            controller = observe.Controller(cfg, RuntimeLog(cfg))
            try:
                controller.start(selected, plan, "cli")
                item = controller.current
                old = None
                while item.thread.is_alive():
                    progress = item.snapshot()
                    key = tuple(
                        progress[k] for k in ("phase", "received", "calls", "attempted")
                    )
                    if old != key:
                        report(item)
                        old = key
                    item.thread.join(timeout=1)
            finally:
                controller.close()
        return int(report(item) == "failed" or item.snapshot()["failures"] > 0)
    except (Refused, Discontinuity, inbox.Stale) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已停止，正在清理临时目录。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            f"无法开始预演（{type(exc).__name__}），请核对账号、只读消息源和副本。",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
