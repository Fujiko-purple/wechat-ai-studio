"""tests.storage · 建库与约束测试。

覆盖母文档 §21 第 1 / 12 / 17 项，以及 §21.1 第 1、2 条
（可从空目录初始化、重复初始化不破坏已有数据）。

可直接运行：python tests/storage/test_schema_init.py
"""
from __future__ import annotations

import sqlite3
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402


def _fresh(prefix):
    d = scratch_dir(prefix="wxbot-studio-" + prefix + "-")
    return d, d / (prefix + ".db")


def _open_world():
    d, p = _fresh("world")
    conn = db.connect(p)
    result = schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, result, gid, p


def _open_index():
    d, p = _fresh("index")
    conn = db.connect(p)
    result = schema_index.init(conn)
    return conn, result, p


def test_world_init_creates_all_tables():
    conn, result, gid, p = _open_world()
    try:
        names = db.table_names(conn)
        missing = [t for t in schema_world.TABLES if t not in names]
        assert not missing, "缺表: " + ", ".join(missing)
        assert result.created is True
        assert gid >= 1
    finally:
        conn.close()


def test_world_init_is_idempotent():
    conn, first, gid, p = _open_world()
    try:
        second = schema_world.init(conn)
        assert second.created is False, "重复初始化不应重新建表"
        rows = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert rows == len(schema_world.MIGRATIONS), "重复初始化不应新增迁移记录，实际 " + str(rows)
        same = schema_world.ensure_global_scope(conn)
        assert same == gid, "重复调用不得创建第二条 Global Scope"
    finally:
        conn.close()


def test_world_can_be_reopened():
    conn, first, gid, p = _open_world()
    conn.close()
    again = db.connect(p)
    try:
        assert schema_world.init(again).created is False
        assert db.integrity_check(again) == "ok"
        assert db.foreign_key_violations(again) == []
    finally:
        again.close()


def test_foreign_key_violation_rejected():
    conn, result, gid, p = _open_world()
    try:
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at)"
            " VALUES(?, ?, ?, ?)",
            ("work", 999999, "2026-12-09T00:00:00Z", "2026-12-09T00:00:00Z"),
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("引用不存在的 scope_id 应被外键拒绝（§21-1）")
    finally:
        conn.close()


def test_second_global_scope_rejected():
    conn, result, gid, p = _open_world()
    try:
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
            ("global", "global-second", "2026-12-09T00:00:00Z"),
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("第二条 Global Scope 应被部分唯一索引拒绝（§21-17）")
    finally:
        conn.close()


def test_object_type_check_rejected():
    conn, result, gid, p = _open_world()
    try:
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at)"
            " VALUES(?, ?, ?, ?)",
            ("not_a_type", gid, "2026-12-09T00:00:00Z", "2026-12-09T00:00:00Z"),
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("object_type 非枚举值应被 CHECK 拒绝")
    finally:
        conn.close()


def test_index_init_creates_fts_tables():
    conn, result, p = _open_index()
    try:
        names = db.table_names(conn)
        for t in list(schema_index.TABLES) + list(schema_index.FTS_TABLES):
            assert t in names, "缺表: " + t
        assert conn.execute("SELECT COUNT(*) FROM fts_chunks").fetchone()[0] == 0
        assert result.created is True
    finally:
        conn.close()


def test_index_meta_has_required_keys():
    conn, result, p = _open_index()
    try:
        meta = schema_index.meta(conn)
        for key in schema_index.INDEX_META_DEFAULTS:
            assert key in meta, "index_meta 缺键: " + key
        assert meta["synced_seq"] == "0"
        assert meta["schema_version"] == str(schema_index.INDEX_SCHEMA_VERSION)
    finally:
        conn.close()


def test_connection_pragmas():
    conn, result, gid, p = _open_world()
    try:
        p = db.assert_connection_pragmas(conn)
        assert p["journal_mode"].lower() == "wal"
    finally:
        conn.close()


def test_world_migrations_applied_stepwise():
    conn, result, gid, p = _open_world()
    try:
        rows = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        assert rows == [1, 2, 3, 4, 5, 6, 7, 8, 9], "迁移应逐步登记版本，实际 " + str(rows)
        assert schema_world.WORLD_SCHEMA_VERSION == 9
        names = db.table_names(conn)
        assert "sync_dead_letters" in names, "v2 应建出 sync_dead_letters"
        assert {"runtime_channels", "runtime_turns", "runtime_receipts"} <= set(names)
        assert {"field_templates", "field_template_versions", "records", "classification_lineage"} <= set(names)
        assert result.version == 9
    finally:
        conn.close()


def test_dead_letter_requires_resolver():
    conn, result, gid, p = _open_world()
    try:
        conn.execute(
            "INSERT INTO sync_dead_letters(seq, aggregate_type, aggregate_id, attempts,"
            " reason_code, first_seen_at, last_try_at, resolved_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "object", "1", 1, "event_aggregate_missing", "2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z"),
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("已解决的死信必须写 resolved_by，应被 CHECK 拒绝")
    finally:
        conn.close()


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
