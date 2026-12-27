"""tests.search · 派生索引写入（chunks + FTS5 + embeddings）。

覆盖母文档 §6.3（外部内容表维护必须不漂移）、§6.4（向量长度）、§6.6（切片）。
可直接运行：python tests/search/test_indexer.py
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
from wxbot_studio.search import index_integrity, indexer  # noqa: E402
from wxbot_studio.search.embedder import EMBEDDING_DIMENSION  # noqa: E402
from wxbot_studio.storage import schema_index, schema_world  # noqa: E402


def _dbs():
    tmp = scratch_dir(prefix="wxbot-indexer-")
    world = sqlite3.connect(str(tmp / "world.db"), isolation_level=None)
    world.execute("PRAGMA foreign_keys = ON")
    schema_world.init(world)
    schema_world.ensure_global_scope(world)
    index = sqlite3.connect(str(tmp / "index.db"), isolation_level=None)
    index.execute("PRAGMA foreign_keys = ON")
    schema_index.init(index)
    return world, index


def _hash_embedder():
    from wxbot_studio.search.embedder import HashEmbedder

    return HashEmbedder()


def test_compose_object_text_per_type():
    header, body = indexer.compose_object_text(
        "chapter", {"title": "南下", "order_no": 3, "content": "正文", "chapter_summary": "摘要"}
    )
    assert header == "南下（第3章）"
    assert "正文" in body and "摘要" in body

    header2, body2 = indexer.compose_object_text("entity", {"canonical_name": "宁志", "summary": "剑修"})
    assert header2 == "宁志" and body2 == "剑修"

    assert indexer.compose_object_text("work", {"title": "作品A"}) == ("作品A", "")


def test_write_chunks_creates_rows_fts_and_embeddings():
    world, index = _dbs()
    result = indexer.write_object_chunks(
        index,
        object_id=1,
        scope_id=1,
        header="作品A 第3章",
        body="主角南下，遇见了首席崇高者。" * 40,
        target_chars=120,
        embedder=_hash_embedder(),
    )
    assert result.chunks > 1
    assert result.embeddings == result.chunks

    stored = index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert stored == result.chunks
    hit = index.execute("SELECT COUNT(*) FROM fts_chunks WHERE fts_chunks MATCH ?", ("南下",)).fetchone()[0]
    assert hit >= 1

    row = index.execute("SELECT dimension, length(vector_data) FROM embeddings LIMIT 1").fetchone()
    assert row[0] == EMBEDDING_DIMENSION and row[1] == EMBEDDING_DIMENSION * 4

    report = index_integrity.check_index_integrity(index)
    assert report["ok"], report["errors"]


def test_write_is_idempotent():
    world, index = _dbs()
    kwargs = dict(object_id=2, scope_id=1, header="作品B", body="第三章讲了什么。" * 50, target_chars=120)
    first = indexer.write_object_chunks(index, embedder=_hash_embedder(), **kwargs)
    second = indexer.write_object_chunks(index, embedder=_hash_embedder(), **kwargs)
    assert first.chunks == second.chunks
    assert second.deleted == first.chunks
    assert index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == first.chunks
    assert index_integrity.check_index_integrity(index)["ok"]


def test_delete_removes_rows_and_fts_entries():
    world, index = _dbs()
    # 中文按 2-gram 入索引，所以查询词必须也是 2-gram 才命中（单字查不到是预期行为）
    indexer.write_object_chunks(index, object_id=3, scope_id=1, header="作品C", body="独特词元甲。", target_chars=200)
    assert index.execute("SELECT COUNT(*) FROM fts_chunks WHERE fts_chunks MATCH ?", ("词元",)).fetchone()[0] >= 1
    deleted = indexer.delete_object_chunks(index, object_type="object", object_id=3)
    assert deleted >= 1
    assert index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
    assert index.execute("SELECT COUNT(*) FROM fts_chunks WHERE fts_chunks MATCH ?", ("词元",)).fetchone()[0] == 0
    assert index_integrity.check_index_integrity(index)["ok"]


def test_empty_body_is_skipped_not_written():
    world, index = _dbs()
    result = indexer.write_object_chunks(index, object_id=4, scope_id=1, header="", body="   ")
    assert result.skipped_reason == "empty_text"
    assert index.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0


def test_upsert_message_doc_insert_update_unchanged():
    world, index = _dbs()
    assert indexer.upsert_message_doc(index, msg_uid="m1", group_scope_id=2, ts_ms=1000, content="你好呀") == "inserted"
    assert indexer.upsert_message_doc(index, msg_uid="m1", group_scope_id=2, ts_ms=1000, content="你好呀") == "unchanged"
    assert indexer.upsert_message_doc(index, msg_uid="m1", group_scope_id=2, ts_ms=1000, content="改成了别的话") == "updated"
    assert index.execute("SELECT COUNT(*) FROM message_docs").fetchone()[0] == 1
    assert index_integrity.check_index_integrity(index)["ok"]


def test_fts_index_is_queryable_by_tokenizer():
    world, index = _dbs()
    indexer.upsert_message_doc(index, msg_uid="m2", group_scope_id=2, ts_ms=2000, content="第三章讲了什么")
    from wxbot_studio.search.tokenizer import highlight_terms

    terms = highlight_terms("第三章")
    assert terms
    hit = index.execute(
        "SELECT COUNT(*) FROM fts_messages WHERE fts_messages MATCH ?", (" ".join(terms),)
    ).fetchone()[0]
    assert hit >= 1


def test_delete_message_doc():
    world, index = _dbs()
    indexer.upsert_message_doc(index, msg_uid="m3", group_scope_id=2, ts_ms=3000, content="要删掉的消息")
    assert indexer.delete_message_doc(index, "m3") is True
    assert indexer.delete_message_doc(index, "m3") is False
    assert index.execute("SELECT COUNT(*) FROM message_docs").fetchone()[0] == 0
    assert index_integrity.check_index_integrity(index)["ok"]


def test_set_index_meta_records_identity():
    world, index = _dbs()
    values = indexer.set_index_meta(index, model_revision="", dimension=EMBEDDING_DIMENSION, full_rebuild=True)
    assert values["embedding_model_revision"] == "unknown"   # 不编造哈希
    assert values["tokenizer_version"] == "cjk2gram-v1"
    report = index_integrity.check_index_integrity(index)
    assert report["ok"], report["errors"]


def test_rebuild_fts_fixes_drift():
    world, index = _dbs()
    indexer.write_object_chunks(index, object_id=5, scope_id=1, header="作品D", body="漂移测试内容。", target_chars=200)
    # 人为制造漂移：直接删内容表行，FTS 还留着
    index.execute("DELETE FROM chunks")
    assert not index_integrity.check_index_integrity(index)["ok"]
    indexer.rebuild_fts(index)
    assert index_integrity.check_index_integrity(index)["ok"]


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
