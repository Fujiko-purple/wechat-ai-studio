"""tests.tools · W9：276 条 needs_review 的分类口径。

覆盖：
- dry-run 只读（一个字节都不改）
- 三个机械类别 → skipped 且 note 带理由
- 群友补充类**不动**（留给人），并输出带 v3 原文的清单
- 幂等：第二次 0 条结案
- v3 取不到原文时清单里 excerpt 为空（不编）

可直接运行：python tests/tools/test_w9_needs_review.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

import w9_needs_review as mod  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world(rows=()):
    """临时 world.db + 若干 migration_map needs_review 行。"""
    tmp = scratch_dir(prefix="wxbot-studio-nr-")
    world = tmp / "world.db"
    conn = db.connect(world)
    schema_world.init(conn)
    schema_world.ensure_global_scope(conn)
    for index, note in enumerate(rows):
        conn.execute(
            "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
            " target_id, source_hash, status, note, migrated_at)"
            " VALUES('wxbot_v3','knowledge',?, 'none', NULL, 'h', 'needs_review', ?, ?)",
            (str(1000 + index), note, TS),
        )
    conn.close()
    return tmp, world


def _statuses(world):
    conn = db.connect(world, readonly=True)
    try:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM migration_map GROUP BY status")}
    finally:
        conn.close()


SAMPLE = (
    "manual_review:大事记",
    "manual_review:大事记",
    "manual_review:话题",
    "manual_review:群成员动态",
    "manual_review:群友补充",
)


def test_dry_run_changes_nothing():
    _tmp, world = _world(SAMPLE)
    before = _statuses(world)
    stats = mod.run(world, dry_run=True)
    assert stats["closed"]["manual_review:大事记"]["count"] == 2
    assert stats["kept"] == 1
    assert _statuses(world) == before, "dry-run 一个字节都不许改"


def test_apply_closes_mechanical_categories_and_keeps_group_supplement():
    _tmp, world = _world(SAMPLE)
    mod.run(world, dry_run=False)
    after = _statuses(world)
    assert after.get("skipped") == 4, after
    assert after.get("needs_review") == 1, "群友补充必须留给人"

    conn = db.connect(world, readonly=True)
    try:
        note = conn.execute(
            "SELECT note FROM migration_map WHERE status='skipped' LIMIT 1"
        ).fetchone()[0]
        assert "skipped：" in note and "群记录" in note, "理由必须写进 note 可复查"
    finally:
        conn.close()


def test_kept_items_carry_v3_text_when_available():
    """清单里要带 v3 原文；v3 库不存在时 excerpt 为空（不编）。"""
    _tmp, world = _world(SAMPLE)
    stats = mod.run(world, dry_run=True, v3_path=Path("no-such-v3.db"))
    assert stats["kept"] == 1
    item = stats["kept_items"][0]
    assert item["excerpt"] == "" and item["content_chars"] == 0, "取不到就空着，不许编"


def test_second_run_closes_nothing():
    _tmp, world = _world(SAMPLE)
    mod.run(world, dry_run=False)
    again = mod.run(world, dry_run=False)
    assert all(info["count"] == 0 for info in again["closed"].values()), again["closed"]
    assert again["kept"] == 1


def test_report_file_is_written():
    _tmp, world = _world(SAMPLE)
    out = _tmp / "open.json"
    stats = mod.run(world, dry_run=True)
    payload = {"closed": stats["closed"], "kept": stats["kept_items"]}
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded["kept"][0]["source_pk"] == "1004"
    assert set(loaded["closed"]) == set(mod.CLOSE_RULES)


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
