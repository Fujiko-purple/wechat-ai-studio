"""Preview or explicitly import plaintext legacy images for one Studio account."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wxbot_studio.core.config import load_config
from wxbot_studio.admin import media_archive


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect", default="")
    args = parser.parse_args(argv)
    if args.apply and not args.expect:
        parser.error("--apply 需要本次预览的 --expect")
    try:
        cfg = load_config(args.config)
        if args.apply:
            result = media_archive.apply(cfg, args.account, args.expect)
        else:
            plan = media_archive.inspect(cfg, args.account)
            result = dict(plan.report, expected=plan.expected, dry_run=True)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 1 if result.get("failed", 0) else 0
    except (ValueError, OSError, sqlite3.Error):
        print(json.dumps(dict(error="未完成素材导入，请核对本地账号、清单与计划。"), ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
