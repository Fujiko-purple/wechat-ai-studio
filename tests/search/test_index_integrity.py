"""tests.search · index.db 完整性巡检（M0 缺口 G7）。

覆盖：元数据必备键、向量维度一致性、FTS5 外部内容漂移、切片 token_count 自洽、跨库孤儿。
可直接运行：python tests/search/test_index_integrity.py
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
from wxbot_studio.search import index_integrity  # noqa: E402
from wxbot_studio.storage import schema_index, schema_world  # noqa: E402


def _dbs():
    tmp = scratch_dir(prefix="wxbot-idxint-")
    world = sqlite3.connect(str(tmp / "world.db"), isolation_level=None)
    world.execute("PRAGMA foreign_keys = ON")
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    index = sqlite3.connect(str(tmp / "index.db"), isolation_level=None)
    schema_index.init(index)
    return world, index, tmp


def _chunk(index, parent_type="object", parent_id="42", token_count=3):
    index.execute(
        "INSERT INTO chunks(parent_type, parent_id, scope_id, chunk_ord, header, body,"
        " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (parent_type, parent_id, 1, 0, "h", "第三章", "第 三 三 章", token_count, "hash",
         "contextual-v1", "cjk2gram-v1", "2026-12-10T00:00:00Z"),
    )
    # 正常写路径会同时维护 FTS；不维护就会被巡检判成漂移（这正是我们要的检测力）
    index.execute("INSERT INTO fts_chunks(fts_chunks) VALUES('rebuild')")


def test_clean_index_passes():
    world, index, _ = _dbs()
    report = index_integrity.check_index_integrity(index, world)
    assert report["ok"], report
    assert report["errors"] == []
    assert report["stats"]["chunks"] == 0


def test_missing_meta_key_is_error():
    world, index, _ = _dbs()
    index.execute("DELETE FROM index_meta WHERE key = ?", ("chunker_version",))
    report = index_integrity.check_index_integrity(index, world)
    assert not report["ok"]
    assert any("chunker_version" in e for e in report["errors"])


def test_schema_version_mismatch_is_error():
    world, index, _ = _dbs()
    index.execute("UPDATE index_meta SET value = ? WHERE key = ?", ("999", "schema_version"))
    report = index_integrity.check_index_integrity(index, world)
    assert any("schema_version" in e for e in report["errors"])


def test_fts_drift_is_detected():
    world, index, _ = _dbs()
    # 直接往内容表插行、不维护 FTS -> 外部内容表漂移
    index.execute(
        "INSERT INTO message_docs(msg_uid, group_scope_id, ts_ms, tokenized_content, content_hash)"
        " VALUES(?,?,?,?,?)",
        ("m1", 2, 1700000000000, "你 好", "h1"),
    )
    report = index_integrity.check_index_integrity(index, world)
    assert not report["ok"]
    assert any("fts_messages" in e and "漂移" in e for e in report["errors"]), report["errors"]


def test_vector_dimension_mismatch_is_error():
    world, index, _ = _dbs()
    _chunk(index)
    chunk_id = index.execute("SELECT chunk_id FROM chunks").fetchone()[0]
    index.execute(
        "INSERT INTO embeddings(chunk_id, model_id, model_revision, dimension, vector_data, created_at)"
        " VALUES(?,?,?,?,?,?)",
        (chunk_id, "bge-small-zh-v1.5", "r1", 4, b"\x00" * 16, "2026-12-10T00:00:00Z"),
    )
    index.execute("UPDATE index_meta SET value = ? WHERE key = ?", ("512", "vector_dimension"))
    report = index_integrity.check_index_integrity(index, world)
    assert any("vector_dimension" in e for e in report["errors"]), report["errors"]


def test_expected_dimension_is_enforced():
    world, index, _ = _dbs()
    _chunk(index)
    chunk_id = index.execute("SELECT chunk_id FROM chunks").fetchone()[0]
    index.execute(
        "INSERT INTO embeddings(chunk_id, model_id, model_revision, dimension, vector_data, created_at)"
        " VALUES(?,?,?,?,?,?)",
        (chunk_id, "m", "r", 4, b"\x00" * 16, "2026-12-10T00:00:00Z"),
    )
    report = index_integrity.check_index_integrity(index, world, expected_dimension=512)
    assert any("期望 512" in e for e in report["errors"]), report["errors"]


def test_token_count_mismatch_is_warning_not_error():
    world, index, _ = _dbs()
    _chunk(index, token_count=99)
    report = index_integrity.check_index_integrity(index)  # 不传 world：本用例只看切片自洽
    assert report["ok"], report
    assert any("token_count" in w for w in report["warnings"])


def test_orphan_chunk_is_error():
    world, index, _ = _dbs()
    _chunk(index, parent_type="object", parent_id="999999")
    report = index_integrity.check_index_integrity(index, world)
    assert not report["ok"]
    assert any("999999" in e for e in report["errors"]), report["errors"]


def test_orphan_message_doc_is_error():
    world, index, _ = _dbs()
    index.execute(
        "INSERT INTO message_docs(msg_uid, group_scope_id, ts_ms, tokenized_content, content_hash)"
        " VALUES(?,?,?,?,?)",
        ("ghost-uid", 2, 1700000000000, "x", "h"),
    )
    index.execute("INSERT INTO fts_messages(fts_messages) VALUES('rebuild')")
    report = index_integrity.check_index_integrity(index, world)
    assert any("ghost-uid" in e for e in report["errors"]), report["errors"]


def test_without_world_warns_and_skips_orphans():
    world, index, _ = _dbs()
    _chunk(index, parent_type="object", parent_id="999999")
    report = index_integrity.check_index_integrity(index)
    assert report["ok"], report
    assert any("跳过" in w for w in report["warnings"])


def test_format_report_is_readable():
    world, index, _ = _dbs()
    text = index_integrity.format_report(index_integrity.check_index_integrity(index, world))
    assert text.startswith("index integrity: OK")
    assert "chunks: 0" in text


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
