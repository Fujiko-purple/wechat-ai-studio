"""Generate a private, replaceable, display-only sticker index."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from wxbot_studio.admin import offline, sticker_previews
from wxbot_studio.admin.security import AdminSecurityError
from wxbot_studio.core.config import load_config, ConfigError


def main():
    ap = argparse.ArgumentParser(description="核对授权存档与已导入表情，生成本机显示索引")
    ap.add_argument("--config", type=Path, required=True, help="仓库外实例配置的绝对路径")
    args = ap.parse_args()
    if not args.config.is_absolute():
        ap.error("请使用仓库外实例配置的绝对路径。")
    try:
        cfg = load_config(offline.external_file(args.config), base_dir=ROOT, include_local=False)
        print(json.dumps(sticker_previews.build(cfg)))
    except (ConfigError, AdminSecurityError, OSError, sqlite3.Error, ValueError, TypeError,
            KeyError, RuntimeError, yaml.YAMLError):
        print("未能生成表情预览，请核对外部配置、素材清单与已导入资料。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
