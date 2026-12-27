"""tests.tools · 第四个巡检 CLI 的「假绿」防护（缺陷 N-2 回归测试）。

游标齐了但索引一条文档都没有时，CLI 不能给退出码 0。
可直接运行：python tests/tools/test_check_outbox_cursor.py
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
from tools import check_outbox_cursor  # noqa: E402


def _make_dir(*, with_message: bool) -> Path:
    tmp = scratch_dir(prefix="wxbot-cursor-")
    world = sqlite3.connect(str(tmp / "world.db"), isolation_level=None)
    world.execute("PRAGMA foreign_keys = ON")
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    if with_message:
        world.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', 'g1', '2026-12-10T00:00:00Z')"
        )
        g = world.execute("SELECT id FROM scopes WHERE scope_type='group'").fetchone()[0]
        world.execute(
            "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
            " VALUES(?, 'group', 'g1', '群', 1, '{}', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')",
            (g,),
        )
        world.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, content,"
            " media_meta_json, quote_uid, ts_ms, parse_version, identity_version, source_local_id, created_at)"
            " VALUES('m1', ?, 'w1', '甲', 'text', '你好', '{}', '', 1000, 1, 1, '', '2026-12-10T00:00:00Z')",
            (g,),
        )
    world.close()
    index = sqlite3.connect(str(tmp / "index.db"), isolation_level=None)
    schema_index.init(index)
    index.close()
    return tmp


def test_empty_index_with_messages_is_not_green():
    tmp = _make_dir(with_message=True)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = check_outbox_cursor.main(["--data-dir", str(tmp)])
    output = buffer.getvalue()
    assert code == 1, output
    assert "index_empty" in output, output


def test_no_messages_is_green():
    tmp = _make_dir(with_message=False)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = check_outbox_cursor.main(["--data-dir", str(tmp)])
    assert code == 0, buffer.getvalue()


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
