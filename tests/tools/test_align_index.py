"""The version repair must prove content equivalence without mutating the input."""

from contextlib import closing, contextmanager
from pathlib import Path
import sys
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tools/eval"), str(ROOT / "src")]

from align_index import check
from governance import sample
from wxbot_studio.admin import data_ops
from wxbot_studio.curator import manifest, trials
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer, syncer, index_integrity
from wxbot_studio.storage import db, schema_index


@contextmanager
def drift():
    with (
        sample() as (cfg, world),
        closing(db.connect(cfg.path("paths.index_db"))) as index,
    ):
        oid = repo.create_object(
            world, "meme", 3, {"term": "星夜", "meaning": "星夜集合信号"}
        )
        indexer.write_object_chunks(
            index, object_id=oid, scope_id=3, header="星夜", body="星夜集合信号"
        )
        repo.touch_object(world, oid)
        repo.create_object(world, "work", 3, {"title": "仅名称"})
        syncer.IndexSyncer(world, index).run_once()
        yield cfg, world, index, cfg.path("paths.world_db").parent


def test_copy_reinstates_only_matching_versions_and_preserves_original():
    with drift() as (cfg, w, idx, folder):
        scope = manifest.authorize(w, 2, 3)

        def probe(index):
            return trials._probe(
                w, index, scope, "星夜集合", 1796745600000, 1, [], False
            )[1]

        before = data_ops.outbox_and_worker(cfg)
        assert not before["lag"] and before["coverage"]["outdated"] == 1
        assert not probe(idx)
        assert check(folder)["verified"] == 1 and not list(folder.glob("checked-*"))
        original = tuple(c.total_changes for c in (w, idx))
        report = check(folder, copy=True)
        assert (
            report["verified"] == 1
            and not report["after"]["issues"]
            and report["after"]["no_body"] == 1
        )
        with closing(db.connect(report["candidate"], readonly=True)) as dest:
            assert probe(dest) and not probe(idx)
            assert schema_index.meta(dest) == schema_index.meta(idx)
            assert index_integrity.object_versions(w, dest)["current"] == 1
        assert tuple(c.total_changes for c in (w, idx)) == original


def test_content_change_or_misplaced_chunk_cannot_be_relabelled():
    for sql in (
        "UPDATE chunks SET body='相似材料'",
        "UPDATE chunks SET source_version=3",
        "UPDATE chunks SET scope_id=4",
        "UPDATE chunks SET tokenized_text='虚假'",
        "DELETE FROM chunks",
        "UPDATE index_meta SET value='0' WHERE key='synced_seq'",
    ):
        with drift() as (_, w, idx, folder):
            idx.execute(sql)
            try:
                check(folder, copy=True)
            except ValueError:
                assert not list(folder.glob("checked-*"))
            else:
                raise AssertionError(sql)


def test_current_and_title_only_do_not_trigger_a_copy():
    with drift() as (_, w, idx, folder):
        idx.execute("UPDATE chunks SET source_version=2")
        r = check(folder, copy=True)
        assert "candidate" not in r and r["no_body"] == 1 and r["verified"] == 0


def test_query_only_no_user_supplied_dest_and_failed_integrity_leaves_no_copy():
    with drift() as (_, w, idx, folder):
        idx.execute(
            "INSERT INTO fts_messages(fts_messages,rowid,tokenized_content)"
            " SELECT 'delete',doc_id,tokenized_content FROM message_docs"
        )
        try:
            check(folder, copy=True)
        except ValueError:
            assert not list(folder.glob("checked-*"))
        else:
            raise AssertionError("incomplete FTS index was accepted")
        assert idx.execute("SELECT source_version FROM chunks").fetchone()[0] == 1


if __name__ == "__main__":
    tests = [f for k, f in globals().copy().items() if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception:
            failed += 1
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    raise SystemExit(int(bool(failed)))
