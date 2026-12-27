"""tools.backup_db · world.db 备份 / 轮转 / 恢复演练（CLI）。

用法：
    python tools/backup_db.py                      # 备份一次（保留 storage.backup_keep_count 份）
    python tools/backup_db.py --keep 3 --dry-run   # 只看会做什么
    python tools/backup_db.py --list               # 列出现有备份
    python tools/backup_db.py --restore-check      # 校验后清理本次生成的临时副本
    python tools/backup_db.py --restore-check --keep-restore  # 另保留本次演练副本

为什么需要它：`storage/backup.py` 之前是桩，数据现在值钱了（1,261 对象 + 1,428 审计），
而母文档 §15.1 要求「每日用 SQLite Online Backup API 生成一致性备份」。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.core.config import load_config  # noqa: E402
from wxbot_studio.storage import backup as backup_mod  # noqa: E402


def _paths(cfg):
    world = cfg.path("paths.world_db")
    directory = cfg.path("paths.backup_dir") or (ROOT / "data" / "backups")
    if world is None:
        raise SystemExit("配置缺 paths.world_db")
    return Path(world), Path(directory)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="world.db 备份 / 轮转 / 恢复演练")
    ap.add_argument("--config", default=None)
    ap.add_argument("--keep", type=int, default=None, help="保留份数（默认取 storage.backup_keep_count）")
    ap.add_argument("--dry-run", action="store_true", help="只说要做什么，不写文件")
    ap.add_argument("--list", action="store_true", help="列出已有备份")
    ap.add_argument("--restore-check", action="store_true", help="演练最新一份备份并清理本次临时副本")
    ap.add_argument("--keep-restore", action="store_true", help="与 --restore-check 合用，保留演练副本供人工检查")
    ap.add_argument("--no-verify", action="store_true", help="跳过备份后的 integrity 校验（不推荐）")
    args = ap.parse_args(argv)
    if args.keep_restore and not args.restore_check:
        ap.error("--keep-restore 必须与 --restore-check 一起使用")

    cfg = load_config(args.config)
    world, directory = _paths(cfg)
    keep_default = cfg.get("storage.backup_keep_count", backup_mod.DEFAULT_KEEP)
    keep = args.keep if args.keep is not None else int(keep_default)

    if args.list:
        items = backup_mod.list_backups(directory)
        if not items:
            print("还没有备份：" + str(directory))
            return 0
        for item in items:
            print(
                "  " + item["name"] + "  " + f"{item['bytes']:,}" + " bytes"
            )
        print("共 " + str(len(items)) + " 份（保留上限 " + str(keep) + "）")
        return 0

    if args.restore_check:
        items = backup_mod.list_backups(directory)
        if not items:
            print("没有可演练的备份", file=sys.stderr)
            return 2
        source = items[0]["path"]
        if args.dry_run:
            print("[dry-run] 拟演练备份 " + str(source))
            print("[dry-run] " + ("将保留演练副本" if args.keep_restore else "完成后清理本次演练副本"))
            return 0
        if args.keep_restore:
            report = backup_mod.restore_check(source)
        else:
            with tempfile.TemporaryDirectory(prefix="wxbot-restore-") as folder:
                report = backup_mod.restore_check(source, work_dir=folder)
        print("恢复演练：" + ("OK" if report["ok"] else "FAIL"))
        print("  备份      " + report["backup"])
        if args.keep_restore:
            print("  还原到    " + report["restored_to"])
        else:
            print("  本次演练副本已清理，原备份保留。")
        print("  integrity " + report["integrity"] + "；外键违规 " + str(report["foreign_key_violations"]))
        print("  行数      " + str(report["counts"]))
        return 0 if report["ok"] else 1

    if args.dry_run:
        items = backup_mod.list_backups(directory)
        print("[dry-run] 源库   " + str(world) + "（" + f"{world.stat().st_size:,}" + " bytes）"
              if world.is_file() else "[dry-run] 源库不存在：" + str(world))
        print("[dry-run] 目标   " + str(directory))
        print("[dry-run] 保留   " + str(keep) + " 份；现有 " + str(len(items)) + " 份")
        return 0

    result = backup_mod.create_backup(world, directory, keep=keep, verify=not args.no_verify)
    if not result.ok:
        print("备份失败：" + result.error, file=sys.stderr)
        return 1
    print("备份完成：" + result.file.name if result.file else "备份完成")
    print("  大小      " + f"{result.bytes:,}" + " bytes")
    print("  schema    v" + str(result.schema_version) + "；对象 " + str(result.objects))
    print("  校验      " + result.integrity)
    print("  sha256    " + result.sha256[:24] + "…")
    if result.purged:
        print("  轮转删除  " + ", ".join(p.name for p in result.purged))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
