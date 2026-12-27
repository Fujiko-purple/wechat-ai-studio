"""tests.ontology · 完整性巡检测试（母文档 §21 第 13 / 17 / 20 项）。

可直接运行：python tests/ontology/test_integrity.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import integrity  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    d = scratch_dir(prefix="wxbot-studio-int-")
    conn = db.connect(d / "world.db", synchronous="FULL")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


def _group(conn, key="g1@chatroom"):
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", key, TS),
    )
    sid = cur.lastrowid
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (sid, key, "G", TS, TS),
    )
    return sid


def _entity(conn, scope_id, name="X"):
    cur = conn.execute(
        "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
        ("entity", scope_id, TS, TS),
    )
    oid = cur.lastrowid
    conn.execute(
        "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type) VALUES(?, ?, ?, ?)",
        (oid, scope_id, name, "person"),
    )
    return oid


def _codes(report):
    return [e["code"] for e in report["errors"]]


def test_clean_database_passes():
    conn, gid = _world()
    try:
        _entity(conn, gid)
        onto = integrity.check_ontology_integrity(conn)
        scope = integrity.check_scope_integrity(conn)
        assert onto["ok"] is True, onto["errors"]
        assert scope["ok"] is True, scope["errors"]
        assert scope["stats"]["global_scopes"] == 1
    finally:
        conn.close()


def test_object_without_subtype_is_error():
    conn, gid = _world()
    try:
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
            ("entity", gid, TS, TS),
        )
        report = integrity.check_ontology_integrity(conn)
        assert report["ok"] is False
        assert "object_missing_subtype" in _codes(report)
    finally:
        conn.close()


def test_global_alias_to_group_object_is_violation():
    conn, gid = _world()
    try:
        gscope = _group(conn)
        target = _entity(conn, gscope, "群内人物")
        conn.execute(
            "INSERT INTO aliases(alias, target_object_id, scope_id, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?)",
            ("老王", target, gid, TS, TS),
        )
        report = integrity.check_scope_integrity(conn)
        assert report["ok"] is False
        assert "alias_scope_violation" in _codes(report)
    finally:
        conn.close()


def test_scope_key_mismatch_detected():
    conn, gid = _world()
    try:
        cur = conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
            ("account", "wrong-key", TS),
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?, ?)",
            (sid, "acc1", "wxid_1", "账号1", TS, TS),
        )
        report = integrity.check_scope_integrity(conn)
        assert report["ok"] is False
        assert "scope_key_mismatch" in _codes(report)
    finally:
        conn.close()


def test_member_in_group_scope_rejected_by_db():
    import sqlite3

    conn, gid = _world()
    try:
        gscope = _group(conn)
        try:
            conn.execute(
                "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
                ("member", gscope, TS, TS),
            )
            oid = conn.execute("SELECT MAX(id) FROM objects").fetchone()[0]
            conn.execute(
                "INSERT INTO members(object_id, scope_id, display_name) VALUES(?, ?, ?)",
                (oid, gscope, "错群成员"),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("Member 落在 group scope 应被复合外键拒绝（§21-20）")
    finally:
        conn.close()


def main() -> int:
    tests = [(n, o) for n, o in sorted(globals().items()) if n.startswith("test_") and callable(o)]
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

