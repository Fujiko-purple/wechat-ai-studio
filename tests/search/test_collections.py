"""按需求排除已核对的集合，不按提及文字排除消息。仅使用临时合成资料。"""

from dataclasses import replace
import json
import sys
import unittest

from test_engine import (
    GROUP_A,
    GROUP_B,
    TS,
    DIMENSION,
    CountingEmbedder,
    RecordingReranker,
    _add_object,
    build_index,
    build_world,
    readable,
)
from wxbot_studio.curator import view_trials
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.indexer import upsert_message_doc, write_object_chunks
from wxbot_studio.search.plan import (
    SearchNeed,
    SearchPlan,
    parse_search_plan,
    plan_schema_for_prompt,
)


def need(key="n", exclude=("雾角港",)):
    return SearchNeed(
        key=key,
        subject="地图",
        question="移动机制",
        sources=["entity", "work", "chapter", "message"],
        exclude_collections=exclude,
    )


def lookup(*needs, **params):
    return SearchPlan(
        intent="lookup", standalone_query="地图移动机制", needs=needs or None, **params
    )


def ids(result):
    return {
        str(c.provenance.get("parent_id", c.object_id))
        for c in result.candidates
        if not c.msg_uid
    }


class CollectionTest(unittest.TestCase):
    def setUp(self):
        self.world = build_world()
        self.index = build_index(with_rows=False)
        self.addCleanup(self.world.close)
        self.addCleanup(self.index.close)
        self.scope = readable()
        self.embedder = CountingEmbedder()
        self.index.execute(
            "UPDATE index_meta SET value = ? WHERE key = 'embedding_model_id'",
            ("hash-ngram-v1",),
        )
        self.index.execute(
            "UPDATE index_meta SET value = ? WHERE key = 'vector_dimension'",
            (str(DIMENSION),),
        )
        self.request = RecallRequest(
            lookup(),
            self.scope,
            GROUP_A,
            before_ms=8000,
            trigger_msg_uid="now",
            exclude_collections=("雾角港",),
        )
        for oid, kind, name, text in (
            (201, "work", "雾角港", "地图移动机制，地图移动机制。"),
            (202, "chapter", "第一关", "地图移动机制，地图移动机制，第一版。"),
            (203, "entity", "海图仪", "地图移动机制，地图移动机制，地图移动机制。"),
            (204, "entity", "吊桥", "雾角港也用过地图移动机制，这里用的是另一种。"),
        ):
            _add_object(self.world, oid, kind, GROUP_A)
            if kind == "work":
                self.world.execute(
                    "INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(?,?,?,'novel',?)",
                    (oid, GROUP_A, name, text),
                )
            elif kind == "chapter":
                self.world.execute(
                    "INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content) VALUES(?,?,201,1,?,?)",
                    (oid, GROUP_A, name, text),
                )
            else:
                self.world.execute(
                    "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary)"
                    " VALUES(?,?,?,'item',?,?)",
                    (oid, GROUP_A, name, "山桥站" if oid == 204 else "雾角港", text),
                )
            write_object_chunks(
                self.index,
                object_id=oid,
                scope_id=GROUP_A,
                header=name,
                body=text,
                embedder=self.embedder,
                model_id="hash-ngram-v1",
                model_revision="",
                now=TS,
            )
        # A message may mention the excluded title or have the same string key as a structured object.
        original = "雾角港是参照，山桥站的地图移动机制是靠潮汐。"
        self.world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
            " VALUES('201',?,'wxid_Test','小秋',?,5000,?)",
            (GROUP_A, original, TS),
        )
        upsert_message_doc(
            self.index,
            msg_uid="201",
            group_scope_id=GROUP_A,
            content=original,
            ts_ms=5000,
            now=TS,
        )
        self.alias("旧港", 201, GROUP_A)

    def alias(self, text, target, scope):
        self.world.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at)"
            " VALUES(?,?,?,'exact',?,?)",
            (text, target, scope, TS, TS),
        )

    def recall(self, **options):
        result = run_recall(
            replace(self.request, **options), world=self.world, index=self.index
        )
        self.assertFalse(
            result.notes.get("channel_error") or result.notes.get("source_check_error"),
            result.notes,
        )
        self.assertNotIn("collection_check_error", result.notes)
        return result

    def test_applies_before_fts_quota_and_preserves_messages_and_mentions(self):
        self.assertEqual(
            ids(self.recall(exclude_collections=())), {"201", "202", "203", "204"}
        )
        for name in ("雾角港", "旧港"):
            trial = self.recall(exclude_collections=(name,), limits={"fts": 1})
            self.assertEqual(ids(trial), {"204"})
            self.assertEqual(trial.notes["collection_applied"], 1)
            self.assertEqual(trial.notes["collection_records"], 3)
            self.assertTrue(any(c.msg_uid == "201" for c in trial.candidates))

    def test_exclusion_terms_do_not_boost_a_negative_title_or_rewrite_the_question(
        self,
    ):
        p = SearchPlan(intent="lookup", standalone_query="除了雾角港，其他地图移动机制")
        asked = []

        class Capture(RecordingReranker):
            def rerank(self, query, candidates):
                asked.append(query)
                return super().rerank(query, candidates)

        result = run_recall(
            replace(self.request, plan=p),
            world=self.world,
            index=self.index,
            reranker=Capture(),
        )
        self.assertTrue(result.notes["collection_terms_removed"])
        self.assertEqual(len(asked), 1)
        self.assertNotIn("雾角港", asked[0])
        self.assertIn("其他地图移动机制", asked[0])
        self.assertEqual(p.standalone_query, "除了雾角港，其他地图移动机制")
        self.assertIn("204", ids(result))
        self.assertNotIn(
            "collection_terms_removed", self.recall(plan=p, locate_literal=True).notes
        )
        self.assertNotIn(
            "collection_terms_removed",
            self.recall(plan=p, exclude_collections=("雾角",)).notes,
        )
        self.assertNotIn(
            "collection_terms_removed",
            self.recall(
                plan=SearchPlan(intent="lookup", standalone_query="雾角港")
            ).notes,
        )
        # 同名开头的另一部作品仍需完整检索。
        other = SearchPlan(
            intent="lookup",
            standalone_query="雾角港续篇 地图移动机制",
            filters={"work_title": "雾角港续篇"},
        )
        self.assertNotIn("collection_terms_removed", self.recall(plan=other).notes)

    def test_vector_and_reranker_only_receive_eligible_structured_sources(self):
        ranker = RecordingReranker()
        data = run_recall(
            self.request,
            world=self.world,
            index=self.index,
            embedder=self.embedder,
            reranker=ranker,
        )
        self.assertFalse(data.notes.get("channel_error"), data.notes)
        self.assertEqual(data.notes["vector_matrix"]["rows"], 1)
        self.assertEqual(ids(data), {"204"})
        self.assertEqual(
            {c.provenance.get("parent_id") for c in ranker.seen if not c.msg_uid},
            {"204"},
        )

    def test_direct_hit_and_catalogue_cannot_restore_excluded_members(self):
        plan = lookup(filters={"entity_name": "海图仪"})
        self.assertNotIn("203", ids(self.recall(plan=plan)))
        self.assertFalse(self.recall(catalogue_ids=(201, 202, 203)).candidates)
        history = self.recall(messages_only=True)
        self.assertEqual([c.msg_uid for c in history.candidates], ["201"])
        self.assertNotIn("collection_records", history.notes)

    def test_no_prefix_cross_room_or_ambiguous_match(self):
        self.alias("外群别名", 201, GROUP_B)
        self.alias("同名", 201, GROUP_A)
        _add_object(self.world, 211, "work", GROUP_A)
        self.world.execute(
            "INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(211,?,'同名','novel','')",
            (GROUP_A,),
        )
        for name in ("雾角", "外群别名", "同名", "其他"):
            result = self.recall(exclude_collections=(name,))
            self.assertEqual(ids(result), {"201", "202", "203", "204"})
            self.assertEqual(result.notes["collection_applied"], 0)
        conflict = self.recall(plan=lookup(filters={"work_title": "旧港"}))
        self.assertEqual(conflict.notes["collection_conflicts"], 1)
        self.assertIn("202", ids(conflict))

    def test_a_unique_alias_with_a_non_unique_parent_title_cannot_choose_the_domain(
        self,
    ):
        _add_object(self.world, 213, "work", GROUP_A)
        self.world.execute(
            "INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(213,?,'雾角港','novel','')",
            (GROUP_A,),
        )
        result = self.recall(exclude_collections=("旧港",))
        self.assertEqual(result.notes["collection_conflicts"], 1)
        self.assertEqual(ids(result), {"201", "202", "203", "204"})

    def test_domain_without_parent_and_alias_with_another_domain(self):
        self.assertEqual(
            ids(self.recall(exclude_collections=("山桥站",))), {"201", "202", "203"}
        )
        self.alias("山桥站", 201, GROUP_A)
        conflict = self.recall(exclude_collections=("山桥站",))
        self.assertEqual(conflict.notes["collection_conflicts"], 1)
        self.assertEqual(ids(conflict), {"201", "202", "203", "204"})

    def test_only_question_verified_quote_and_same_asker_can_ground_names(self):
        item = need(exclude=("《雾角港》", "山桥站", "海盐", "春天"))
        prior = [
            dict(text="雾角港", is_asker=True),
            dict(text="山桥站", quoted=True),
            dict(text="海盐", is_asker=True, nickname_only=True),
            dict(text="春天", is_self=True, quoted=True),
        ]
        self.assertEqual(
            item.grounded_exclusions("先不聊春天", prior), ("雾角港", "山桥站", "春天")
        )
        self.assertEqual(
            item.grounded_exclusions(
                "再想想",
                [
                    dict(text="雾角港"),
                    dict(text="山桥站", planner_only=True, is_asker=True),
                ],
            ),
            (),
        )
        self.assertEqual(item.grounded_exclusions("除了雾角港"), ("雾角港",))

    def test_parallel_lookup_and_comparison_do_not_share_exclusions(self):
        p = lookup(need("a"), need("b", ()), need("c"))
        self.assertEqual([key for key, _ in p.local_plans()], ["a", "b"])
        batches = view_trials.collect(
            self.world,
            self.index,
            self.scope,
            p,
            8000,
            question="除了雾角港，还有谁做过地图？",
        )
        self.assertEqual(ids(batches[0][2]), {"204"})
        self.assertEqual(ids(batches[1][2]), {"201", "202", "203", "204"})
        trial = view_trials.compile_trial(
            self.world, self.index, self.scope, "还要比较雾角港", p, [], batches
        )
        self.assertFalse(trial.failed)
        # 另一组比较仍然需要这批知识。共同材料去重后能支撑三个问题，排除的记录只能属于 b。
        assigned = {
            c.provenance["parent_id"]: c.provenance["need_keys"]
            for c in trial.picked
            if not c.msg_uid
        }
        self.assertEqual(
            assigned, {"201": ["b"], "202": ["b"], "203": ["b"], "204": ["a", "b", "c"]}
        )
        no_ground = view_trials.collect(
            self.world,
            self.index,
            self.scope,
            lookup(need()),
            8000,
            question="还有谁做过地图？",
        )
        self.assertIn("201", ids(no_ground[0][2]))

    def test_legacy_plans_are_accepted_and_arbitrary_filters_never_exclude(self):
        schema = plan_schema_for_prompt()["$defs"]["SearchNeed"]
        self.assertIn("exclude_collections", schema["required"])
        old = lookup(need()).model_dump(mode="json")
        del old["needs"][0]["exclude_collections"]
        self.assertEqual(
            parse_search_plan(json.dumps(old)).plan.needs[0].exclude_collections, ()
        )
        for invalid in ("雾角港", [""], ["x" * 129], [123], [{"scope_id": GROUP_B}]):
            old["needs"][0]["exclude_collections"] = invalid
            self.assertIsNone(parse_search_plan(json.dumps(old)).plan)
        p = lookup(filters={"exclude_collections": ["雾角港"]})
        self.assertEqual(
            ids(self.recall(plan=p, exclude_collections=())),
            {"201", "202", "203", "204"},
        )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
