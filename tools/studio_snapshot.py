"""Save Studio's knowledge and private governance work together, off the live path.

A stable pair is required. Neither restore nor verification replaces a live file.
No models, configuration, vector resources or network are involved.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.storage.snapshot import WORK, _capture, _folder, create, verify


def main(argv=None):
    ap = argparse.ArgumentParser(description="Studio 本地成套备份和独立恢复演练")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", metavar="DATA", help="只读检查当前目录和活动任务")
    mode.add_argument("--save", metavar="DATA", help="新建备份，不轮转旧备份")
    mode.add_argument("--verify", metavar="SNAPSHOT", help="只读验证完整备份")
    mode.add_argument("--restore-copy", metavar="SNAPSHOT", help="只恢复到同级全新目录")
    args = ap.parse_args(argv)
    try:
        if args.check is not None:
            result = dict(rows=_capture(_folder(args.check)))
        elif args.save is not None:
            result = create(args.save)
        else:
            result = verify(
                args.verify if args.verify is not None else args.restore_copy,
                restore=args.restore_copy is not None,
            )
    except (OSError, ValueError, sqlite3.Error, RecursionError) as exc:
        msg = str(exc) if type(exc) is ValueError else type(exc).__name__
        print("未完成。", msg, file=sys.stderr)
        return 1
    if WORK not in result["rows"]:
        result["notice"] = "仅含知识库。未发现管家工作库，无法恢复历史任务或自定义视图。"
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
