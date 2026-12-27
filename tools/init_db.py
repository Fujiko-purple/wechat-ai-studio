"""tools.init_db · 建库入口。

用法：
    python tools/init_db.py --data-dir data

对 world.db 与 index.db 各执行一次幂等初始化，并打印自检结果。
退出码非 0 表示有表缺失、完整性检查失败或存在外键违规。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402


def _report(file_path, conn, result, regular, fts=()):
    names = db.table_names(conn)
    return {
        "file": str(file_path),
        "created": result.created,
        "version": result.version,
        "statements": result.statements,
        "tables": len(db.table_names(conn)),
        "indexes": len(db.index_names(conn)),
        "missing": [t for t in list(regular) + list(fts) if t not in names],
        "integrity_check": db.integrity_check(conn),
        "foreign_key_violations": len(db.foreign_key_violations(conn)),
        "pragmas": db.pragmas(conn),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="初始化 wxbot-studio 的 world.db 与 index.db")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    data = Path(args.data_dir)

    reports = []
    world_path = data / "world.db"
    world = db.connect(world_path, synchronous="FULL")
    try:
        result = schema_world.init(world)
        gid = schema_world.ensure_global_scope(world)
        report = _report(world_path, world, result, schema_world.TABLES)
        report["global_scope_id"] = gid
        reports.append(report)
    finally:
        world.close()

    index_path = data / "index.db"
    index = db.connect(index_path, synchronous="NORMAL")
    try:
        result = schema_index.init(index)
        report = _report(index_path, index, result, schema_index.TABLES, schema_index.FTS_TABLES)
        report["meta"] = schema_index.meta(index)
        reports.append(report)
    finally:
        index.close()

    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print("")
            print(report["file"])
            print("  created           : " + str(report["created"]))
            print("  schema version    : " + str(report["version"]))
            print("  statements run    : " + str(report["statements"]))
            print("  tables present    : " + str(report["tables"]) + " (indexes: " + str(report["indexes"]) + ")")
            print("  integrity_check   : " + str(report["integrity_check"]))
            print("  fk violations     : " + str(report["foreign_key_violations"]))
            print("  pragmas           : " + json.dumps(report["pragmas"]))
            if report["missing"]:
                print("  MISSING           : " + ", ".join(report["missing"]))
            if "global_scope_id" in report:
                print("  global scope id   : " + str(report["global_scope_id"]))
            if "meta" in report:
                print("  index_meta        : " + json.dumps(report["meta"], ensure_ascii=False))

    bad = [r for r in reports if r["missing"] or r["integrity_check"] != "ok" or r["foreign_key_violations"]]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())

