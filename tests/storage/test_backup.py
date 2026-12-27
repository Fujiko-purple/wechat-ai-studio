"""tests.storage · world.db 备份、轮转与恢复演练（母文档 §15.1）。

覆盖：
- 备份：文件名含 UTC 时间 + schema 版本、大小/校验/对象数/sha256 都对、日志两条
- 一致性：用 Online Backup API（不是复制文件），备份里对象数与源库相同
- 轮转：只留最近 N 份；刚做好的那份永不被删；只有一份时绝不清空
- 重名：同一秒跑两次不覆盖，第二份加 -2
- 失败：源库不存在 → ok=False 且不留残缺文件
- 恢复演练：复制出来真打开、integrity ok、外键 0 违规、行数对得上

可直接运行：python tests/storage/test_backup.py
"""
from __future__ import annotations

import json
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import backup as backup_mod  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
NAME_RE = re.compile(r"^world-\d{8}T\d{6}Z(-v\d+)?(-\d+)?\.db$")


def _world(**extra_objects):
    """临时 world.db：Global + 群 + 若干对象（让备份里有点真东西）。"""
    tmp = scratch_dir(prefix="wxbot-studio-backup-")
    path = tmp / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    for name in extra_objects.get("entities", ("苏晚", "云帆")):
        repo.create_object(conn, "entity", gid, {"canonical_name": name, "entity_type": "person"})
    conn.close()
    return path, tmp, gid


def _count(path: Path, sql: str) -> int:
    conn = db.connect(path, readonly=True)
    try:
        return int(conn.execute(sql).fetchone()[0])
    finally:
        conn.close()


def test_create_backup_produces_verified_file():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    result = backup_mod.create_backup(world, out)
    assert result.ok, result.error
    name = result.file.name
    assert NAME_RE.match(name), name
    assert name.startswith("world-") and name.endswith(f"-v{schema_world.WORLD_SCHEMA_VERSION}.db"), "文件名要带 schema 版本：" + name
    assert result.bytes > 0 and result.file.stat().st_size == result.bytes
    assert result.integrity == "ok"
    assert result.schema_version == schema_world.WORLD_SCHEMA_VERSION
    assert result.objects == _count(world, "SELECT COUNT(*) FROM objects"), "备份里的对象数要和源库一致"
    assert len(result.sha256) == 64 and all(c in "0123456789abcdef" for c in result.sha256)
    assert result.finished_at


def test_pre_receiver_backup_keeps_original_version_and_has_no_queue():
    from unittest.mock import patch

    with patch.object(schema_world, "WORLD_SCHEMA_VERSION", 2), patch.object(
        schema_world, "MIGRATIONS", schema_world.MIGRATIONS[:2]
    ):
        old, tmp, _gid = _world()
    result = backup_mod.create_backup(old, tmp / "backups")
    assert result.ok, result.error
    assert result.schema_version == 2 and result.file.name.endswith("-v2.db")
    for path in (old, result.file):
        assert _count(path, "SELECT max(version) FROM schema_migrations") == 2
        assert _count(path, "SELECT count(*) FROM sqlite_master WHERE name='runtime_channels'") == 0


def test_backup_logs_two_lines():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    backup_mod.create_backup(world, out)
    lines = (out / backup_mod.LOG_NAME).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2, lines
    events = [json.loads(line)["event"] for line in lines]
    assert events == ["backup_start", "backup_done"], events
    done = json.loads(lines[1])
    assert done["integrity"] == "ok" and done["objects"] and done["sha256"]


def test_backup_is_consistent_not_a_raw_copy():
    """备份是 Online Backup API 的结果：打开它能看到完整 schema 与数据。"""
    world, tmp, _gid = _world()
    out = tmp / "backups"
    result = backup_mod.create_backup(world, out)
    conn = db.connect(result.file, readonly=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ("objects", "messages", "proposals", "audit_logs"):
            assert name in tables, name + " 应该存在于备份里"
        assert conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 2
    finally:
        conn.close()


def test_rotation_keeps_latest_and_protects_newest():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    base = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    results = []
    for index in range(5):
        results.append(
            backup_mod.create_backup(world, out, keep=2, now=base + timedelta(minutes=index))
        )
    remaining = [item["path"] for item in backup_mod.list_backups(out)]
    assert len(remaining) == 2, [p.name for p in remaining]
    assert results[-1].file in remaining, "刚做好的那份必须留着"
    assert results[0].file not in remaining, "最老的应该被轮转掉"
    assert any(item.purged for item in results), "被轮转掉的必须记在某一次的 purged 里"


def test_never_deletes_the_only_backup():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    result = backup_mod.create_backup(world, out, keep=1)
    assert result.ok and result.file.exists()
    again = backup_mod.create_backup(world, out, keep=1)
    assert again.ok
    remaining = backup_mod.list_backups(out)
    assert len(remaining) == 1 and remaining[0]["path"] == again.file


def test_same_second_does_not_overwrite():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    moment = datetime(2026, 12, 10, 1, 2, 3, tzinfo=timezone.utc)
    first = backup_mod.create_backup(world, out, now=moment)
    second = backup_mod.create_backup(world, out, now=moment)
    assert first.ok and second.ok
    assert first.file != second.file, "同一秒两跑不许覆盖同一份"
    assert second.file.name.endswith("-2.db"), second.file.name
    assert first.file.exists() and second.file.exists()


def test_missing_source_fails_without_leftovers():
    tmp = scratch_dir(prefix="wxbot-studio-backup-miss-")
    out = tmp / "backups"
    result = backup_mod.create_backup(tmp / "nope.db", out)
    assert result.ok is False
    assert "源库不存在" in result.error
    assert backup_mod.list_backups(out) == [], "失败时不许留下半截文件"
    log = (out / backup_mod.LOG_NAME).read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(log[-1])["event"] == "backup_failed"


def test_restore_check_really_opens_the_copy():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    result = backup_mod.create_backup(world, out)
    report = backup_mod.restore_check(result.file, work_dir=tmp / "restore-check")
    assert report["ok"] is True, report
    assert report["integrity"] == "ok"
    assert report["foreign_key_violations"] == 0
    assert report["counts"]["objects"] == _count(world, "SELECT COUNT(*) FROM objects")
    assert Path(report["restored_to"]).is_file(), "演练必须真的复制出一份"
    assert Path(report["restored_to"]) != Path(result.file), "不许直接打开原件"


def test_list_backups_newest_first():
    world, tmp, _gid = _world()
    out = tmp / "backups"
    base = datetime(2026, 12, 10, 3, 0, 0, tzinfo=timezone.utc)
    for index in range(3):
        backup_mod.create_backup(world, out, keep=9, now=base + timedelta(minutes=index))
    items = backup_mod.list_backups(out)
    names = [item["name"] for item in items]
    assert names == sorted(names, reverse=True), names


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
