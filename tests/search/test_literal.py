"""Only explicit local probes locate a full literal across search chunk boundaries."""

from contextlib import closing
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval")]
from governance import sample
from wxbot_studio.ontology import repo
from wxbot_studio.curator import manifest
from wxbot_studio.search import engine, indexer
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage import db

LEFT = "当夜的最后一艘长船。"
RIGHT = "岸边散落几盏渔火。"
QUOTE = LEFT + RIGHT


def add(w, idx, kind, fields):
    oid = repo.create_object(w, kind, 3, fields)
    obj = repo.get_object(w, oid)
    head, text = indexer.compose_object_text(kind, obj)
    indexer.write_object_chunks(
        idx,
        object_id=oid,
        scope_id=3,
        header=head,
        body=text,
        source_version=obj["version"],
        target_chars=90,
    )
    return oid


def find(w, idx, text=QUOTE, *, locate=True, before=1796745600000):
    scope = manifest.authorize(w, 2, 3)
    plan = SearchPlan(intent="local", standalone_query=text)
    request = engine.RecallRequest(
        plan,
        scope,
        3,
        before_ms=before,
        locate_literal=locate,
        limits=dict(snippet_chars=44),
    )
    r = engine.run_recall(request, world=w, index=idx)
    assert not r.notes.get("source_check_error") and not r.notes.get("channel_error")
    return r, [c for c in r.candidates if c.provenance.get("literal")]


class Tests(unittest.TestCase):
    def test_long_field_cross_chunk_window_and_original_offset(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            body = "日落后孩子跑回家。" * 8 + QUOTE + "午后路口安静下来。" * 25
            add(
                w,
                idx,
                "entity",
                dict(canonical_name="渡口", entity_type="记录", detail=body),
            )
            self.assertFalse(
                any(QUOTE in r[0] for r in idx.execute("SELECT body FROM chunks"))
            )
            old, _ = find(w, idx, locate=False)
            r, found = find(w, idx)
            self.assertNotIn("literal_sources", old.notes)
            self.assertEqual(
                [c.identity for c in old.candidates], [c.identity for c in r.candidates]
            )
            self.assertEqual(r.notes["literal_sources"], 1)
            self.assertEqual(len(found), 1)
            c = found[0]
            self.assertEqual(c.provenance["snippet_source"], "entities.detail")
            self.assertIn(QUOTE, c.snippet)
            self.assertTrue(c.provenance["lexical_support"])
            self.assertLessEqual(len(c.snippet), 44)
            self.assertEqual(
                body[c.provenance["span_start"] : c.provenance["span_end"]], c.snippet
            )

    def test_material_fields_never_stitched_and_summary_not_marked_as_chapter_text(
        self,
    ):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            book = add(
                w,
                idx,
                "work",
                dict(title="行舟", overview=LEFT, worldview_summary=RIGHT),
            )
            r, found = find(w, idx, LEFT + "\n\n" + RIGHT)
            self.assertFalse(found)
            add(
                w,
                idx,
                "chapter",
                dict(
                    title="灯火",
                    work_object_id=book,
                    order_no=1,
                    content="故事内容讲的是另外一件事。",
                    chapter_summary=QUOTE,
                ),
            )
            r, found = find(w, idx)
            self.assertEqual(len(found), 1)
            self.assertEqual(
                found[0].provenance["snippet_source"], "chapters.chapter_summary"
            )
            w.execute("UPDATE objects SET status='archived' WHERE id=?", (book,))
            self.assertFalse(find(w, idx)[1])

    def test_multiple_sources_repeated_text_and_stale_version(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            add(w, idx, "meme", dict(term="岸边", meaning=QUOTE + QUOTE))
            oid = add(
                w,
                idx,
                "entity",
                dict(canonical_name="岸边", entity_type="地点", detail=QUOTE),
            )
            r, found = find(w, idx)
            self.assertEqual(r.notes["literal_sources"], 2)
            self.assertTrue(any(c.provenance["repeated_in_field"] for c in found))
            self.assertFalse(any(c.provenance.get("lexical_support") for c in found))
            repo.touch_object(w, oid)
            self.assertEqual(find(w, idx)[0].notes["literal_sources"], 1)

    def test_message_is_contiguous_and_strictly_earlier_and_visible(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            text = LEFT + "\n  " + RIGHT
            for uid in ("m1", "foreign"):
                body = LEFT * 60 + text + RIGHT * 20
                w.execute(
                    "UPDATE messages SET content=?,ts_ms=15000 WHERE msg_uid=?",
                    (body, uid),
                )
                row = w.execute(
                    "SELECT msg_uid,group_scope_id,ts_ms,content FROM messages WHERE msg_uid=?",
                    (uid,),
                ).fetchone()
                indexer.upsert_message_doc(idx, **dict(row))
            r, found = find(w, idx, text, before=15001)
            self.assertEqual([c.msg_uid for c in found], ["m1"])
            self.assertIn(text, found[0].snippet)
            self.assertFalse(find(w, idx, text, before=15000)[1])
            self.assertFalse(find(w, idx, "长船")[1])

    def test_common_or_overlong_text_has_no_literal_priority(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            add(w, idx, "meme", dict(term="船", meaning="哈哈" * 120 + QUOTE * 3))
            for q in ("哈哈" * 10, QUOTE * 3):
                r, found = find(w, idx, q)
                self.assertFalse(found)
                self.assertNotIn("literal_sources", r.notes)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
