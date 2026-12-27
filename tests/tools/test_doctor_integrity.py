"""tests.tools · 环境体检的「假绿」防护（缺陷 D-1 回归测试）。

覆盖两件事：
  1 索引全空但权威库有消息 -> 必须 FAIL（曾经报 0 FAIL / 0 WARN，是最危险的假绿）
  2 全新空库 -> 必须不误报
可直接运行：python tests/tools/test_doctor_integrity.py
"""
from __future__ import annotations

import io
import sqlite3
import sys
import traceback
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.storage import schema_index, schema_world  # noqa: E402
from tools import doctor  # noqa: E402


def _make_dir(*, with_message: bool) -> Path:
    tmp = scratch_dir(prefix="wxbot-doctor-")
    world = sqlite3.connect(str(tmp / "world.db"), isolation_level=None)
    world.execute("PRAGMA foreign_keys = ON")
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    if with_message:
        world.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', 'g1', '2026-12-10T00:00:00Z')"
        )
        group_scope = world.execute("SELECT id FROM scopes WHERE scope_type='group'").fetchone()[0]
        world.execute(
            "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
            " VALUES(?, 'group', 'g1', '群', 1, '{}', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')",
            (group_scope,),
        )
        world.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, content,"
            " media_meta_json, quote_uid, ts_ms, parse_version, identity_version, source_local_id, created_at)"
            " VALUES('m1', ?, 'w1', '甲', 'text', '你好', '{}', '', 1000, 1, 1, '', '2026-12-10T00:00:00Z')",
            (group_scope,),
        )
    world.close()

    index = sqlite3.connect(str(tmp / "index.db"), isolation_level=None)
    schema_index.init(index)  # 合法但全空
    index.close()
    return tmp


def _run_doctor(tmp: Path) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = doctor.main(["--data-dir", str(tmp), "--skip-net"])
    return code, buffer.getvalue()


def test_empty_index_with_world_messages_fails():
    tmp = _make_dir(with_message=True)
    code, output = _run_doctor(tmp)
    assert code == 1, output
    assert "index.empty" in output, output
    assert "message_docs=0" in output, output


def test_fresh_empty_database_does_not_false_alarm():
    tmp = _make_dir(with_message=False)
    code, output = _run_doctor(tmp)
    assert code == 0, output
    assert "0 FAIL" in output, output
    assert "index.empty" not in output, output


def test_v2_console_is_read_only_and_missing_legacy_tables_still_fail():
    from contextlib import closing
    from unittest.mock import patch

    with patch.object(schema_world,"WORLD_SCHEMA_VERSION",2), patch.object(
        schema_world,"MIGRATIONS",schema_world.MIGRATIONS[:2]
    ):
        tmp = _make_dir(with_message=False)
    code, output = _run_doctor(tmp)
    assert code == 0 and "仅现有管理台可用" in output, output
    with closing(sqlite3.connect(tmp / "world.db")) as world:
        assert schema_world.applied_version(world) == 2
        world.execute("DROP TABLE migration_map")
    code, output = _run_doctor(tmp)
    assert code == 1 and "缺表 migration_map" in output, output


def test_warnings_are_not_swallowed():
    """子巡检的 warnings 必须出现在结论里（D-1 的核心）。"""
    rep = doctor.Report()
    doctor._surface_warnings(
        rep, "demo", {"ok": True, "warnings": [{"code": "outbox_lag", "message": "积压 92305"}]}
    )
    assert rep.warnings == 1


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
