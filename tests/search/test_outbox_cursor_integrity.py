"""tests.search · 游标一致性巡检测试（对应 ADR-005 §8 的 C1–C4/C5）。

可直接运行：python tests/search/test_outbox_cursor_integrity.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.search import syncer  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _pair():
    d = scratch_dir(prefix="wxbot-studio-sync-")
    world = db.connect(d / "world.db", synchronous="FULL")
    schema_world.init(world)
    gid = schema_world.ensure_global_scope(world)
    index = db.connect(d / "index.db", synchronous="NORMAL")
    schema_index.init(index)
    return world, index, gid


def _object(conn, gid, name="X", status="active"):
    cur = conn.execute(
        "INSERT INTO objects(object_type, scope_id, created_at, updated_at, status)"
        " VALUES(?, ?, ?, ?, ?)",
        ("entity", gid, TS, TS, status),
    )
    oid = cur.lastrowid
    conn.execute(
        "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type)"
        " VALUES(?, ?, ?, ?)",
        (oid, gid, name, "person"),
    )
    return oid


def _event(conn, oid):
    conn.execute(
        "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type, created_at)"
        " VALUES(?, ?, ?, ?)",
        ("object", str(oid), "upsert", TS),
    )


def _chunk(conn, parent_type, parent_id, gid, order=0):
    conn.execute(
        "INSERT INTO chunks(parent_type, parent_id, scope_id, chunk_ord, body,"
        " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (parent_type, str(parent_id), gid, order, "body", "body", 1, "h", "v1", "v1", TS),
    )


def _set_synced(conn, n):
    conn.execute("UPDATE index_meta SET value = ? WHERE key = ?", (str(n), "synced_seq"))


def _codes(result):
    return [e["code"] for e in result["errors"]] + [w["code"] for w in result["warnings"]]


def test_healthy_state_passes():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid)
        _event(world, oid)
        _chunk(index, "object", oid, gid)
        _set_synced(index, 1)
        result = syncer.check_outbox_cursor_integrity(world, index)
        assert result["ok"] is True, result["errors"]
        assert result["errors"] == []
        assert result["stats"]["lag"] == 0
    finally:
        world.close()
        index.close()


def test_orphan_object_chunk_is_error():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid)
        _event(world, oid)
        _chunk(index, "object", oid, gid)
        _chunk(index, "object", 999999, gid, order=1)
        _set_synced(index, 1)
        result = syncer.check_outbox_cursor_integrity(world, index)
        assert result["ok"] is False
        assert "index_orphan_object" in _codes(result)
    finally:
        world.close()
        index.close()


def test_cursor_ahead_is_error():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid)
        _event(world, oid)
        _set_synced(index, 50)
        result = syncer.check_outbox_cursor_integrity(world, index)
        assert result["ok"] is False
        assert "cursor_ahead_of_outbox" in _codes(result)
    finally:
        world.close()
        index.close()


def test_lag_is_warning_not_error():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid)
        _event(world, oid)
        _set_synced(index, 0)
        result = syncer.check_outbox_cursor_integrity(world, index, lag_warn=0)
        assert result["ok"] is True, result["errors"]
        assert "outbox_lag" in _codes(result)
    finally:
        world.close()
        index.close()


def test_archived_object_still_indexed_is_error():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid, status="archived")
        _event(world, oid)
        _chunk(index, "object", oid, gid)
        _set_synced(index, 1)
        result = syncer.check_outbox_cursor_integrity(world, index)
        assert result["ok"] is False
        assert "archived_object_indexed" in _codes(result)
    finally:
        world.close()
        index.close()


def test_dead_letter_stuck_is_error():
    world, index, gid = _pair()
    try:
        oid = _object(world, gid)
        _event(world, oid)
        _set_synced(index, 0)
        world.execute(
            "INSERT INTO sync_dead_letters(seq, aggregate_type, aggregate_id, attempts,"
            " reason_code, detail, first_seen_at, last_try_at, resolved_by)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "object", str(oid), 5, "event_aggregate_missing", "", TS, TS, ""),
        )
        result = syncer.check_outbox_cursor_integrity(world, index)
        assert result["ok"] is False
        assert "dead_letter_not_skipped" in _codes(result)
    finally:
        world.close()
        index.close()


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

