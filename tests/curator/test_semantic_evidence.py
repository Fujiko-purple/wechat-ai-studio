"""Cross-layer consistency of versioned semantic evidence. Synthetic SQLite fixtures only."""
from __future__ import annotations

import copy
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import sample
from wxbot_studio.curator import semantic_tools, views
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.ontology import approval, classification_registry as registry, relation_changes, repo, semantic_membership as evidence
from wxbot_studio.search import classifications as search
from wxbot_studio.search.plan import ClassRef, SearchPlan


class SemanticEvidence(unittest.TestCase):
    def setUp(self):
        _, self.conn = self.enterContext(sample())
        self.scope = authorize(self.conn, 2, 3)
        self.oid = repo.create_object(self.conn, "entity", 3, dict(
            canonical_name="灯塔", entity_type="地标", summary="🌊 海风吹拂，灯塔位于雾港。", detail="石阶就在灯塔下。"))
        self.main = self.definition(self.oid, "灯塔位于雾港", "海边地标")
        self.cid = self.publish(self.main)
        settings = registry.settings_state(self.conn, 2, 3)
        registry.set_settings(self.conn, account_scope_id=2, group_scope_id=3, enabled=True,
                              expected_epoch=settings["epoch"])

    def definition(self, oid, quote, name, field="summary"):
        obj = repo.get_object(self.conn, oid, self.scope)
        ref = dict(object_id=oid, version=obj["version"])
        decision = dict(**ref, verdict="include", reason="作品中的灯塔位置。",
                        **evidence.locate(obj, quote, field))
        return dict(name=name, definition="作品中的地标", include_when="地点", exclude_when="其他",
                    positive_examples=["灯塔在哪里"], negative_examples=["谁在看书"],
                    match={"include_refs":[ref]}, semantic={"decisions":[decision]})

    def publish(self, definition):
        kwargs = dict(account_scope_id=2, group_scope_id=3, definition=definition, target_class_id=None, expected_head=0)
        preview = registry.publication_preview(self.conn, self.scope, **kwargs)
        pid = registry.submit_publish(
            self.conn, self.scope, **kwargs, preview_token=preview["preview_token"], actor_id="tester",
            rationale="核对地标", review=dict(confirmed=True, positive_example="灯塔在哪里", negative_example="今晚吃什么")
        )["proposal_id"]
        result = approval.approve(self.conn, pid, allowed_scope_ids={1,2,3}, actor_id="tester")
        self.assertTrue(result.ok, result)
        return result.detail["class_id"]

    def recall(self, snapshot):
        plan = SearchPlan.model_validate(dict(
            intent="work_lookup", standalone_query="灯塔在哪里", target_types=["entity"], filters={},
            need_web=False, reason_code="lookup",
            needs=[dict(key="n1", subject="灯塔", question="灯塔在哪里", sources=["entity"], edition=None,
                        exclude_collections=[], class_refs=[ClassRef(class_id=self.cid, version=1)])]))
        ids = []

        def recall(request):
            ids.extend(request.catalogue_ids)
            return SimpleNamespace(candidates=[], notes={})

        _, diag = search.auxiliary_for_need(
            self.conn, snapshot, self.scope, plan.needs[0], plan.local_plans()[0][1], recall,
            before_ms=4102444800000, trigger_msg_uid="trigger", budget=search.AuxiliaryBudget(), plan=plan)
        self.assertFalse(any("failed" in reason for reason in diag["reasons"]), diag)
        return ids, diag

    def test_body_only_drift_filters_library_preview_queue_and_historical_lookups(self):
        other = self.publish(self.definition(self.oid, "石阶", "地标台阶", "detail"))
        snapshots = [registry.runtime_snapshot(self.conn, 2, 3),
                     registry.runtime_snapshot_as_of(self.conn, 2, 3, 4102444800000)]
        self.assertEqual(self.main["semantic"]["decisions"][0]["offset"], len("🌊 海风吹拂，"))
        for snapshot in snapshots:
            self.assertEqual(self.recall(snapshot)[0], [self.oid])
        self.conn.execute("UPDATE entities SET summary='原引用已替换' WHERE object_id=?", (self.oid,))
        heads, enabled, incomplete = views.published_members(self.conn, self.scope, with_decisions=True)
        self.assertTrue(enabled)
        self.assertFalse(incomplete)
        self.assertEqual(heads[self.cid]["stale_decisions"], {self.oid})
        self.assertEqual(heads[self.cid]["members"], set())
        self.assertEqual(heads[other]["members"], {self.oid})
        self.assertFalse(heads[other]["stale_decisions"])
        self.assertEqual(semantic_tools.review_queue(self.conn, self.scope,
                         dict(class_id=self.cid, bucket="changed"))["counts"]["changed"], 1)
        for snapshot in snapshots:
            ids, diag = self.recall(snapshot)
            self.assertEqual(ids, [])
            self.assertEqual(diag["stale_refs"][0]["reason"], "evidence_changed")
        preview = registry.publication_preview(
            self.conn, self.scope, account_scope_id=2, group_scope_id=3,
            definition=dict(self.main, name="雾港地标"), target_class_id=self.cid, expected_head=1)
        self.assertEqual(preview["impact"]["total"], 0)
        self.assertTrue(preview["semantic_review"]["decisions"][0]["stale"])
        self.assertNotIn("原引用已替换", str(preview))
        with self.assertRaises(registry.ClassificationError):
            self.publish(dict(self.main, name="新提案"))

    def test_deduplicated_batch_bounds_bad_encoding_and_scope(self):
        decisions = [self.main["semantic"]["decisions"][0]]
        for n in range(12):
            oid = repo.create_object(self.conn, "entity", 3, dict(
                canonical_name=f"地标{n}", entity_type="地标", summary="港口的石阶"))
            decisions.append(self.definition(oid, "石阶", "台阶")["semantic"]["decisions"][0])
        groups = {n:decisions for n in range(40)}
        rows = []
        old = self.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 18)
        self.conn.set_trace_callback(rows.append)
        try:
            self.assertFalse(any(evidence.stale_decisions(self.conn, self.scope, groups).values()))
        finally:
            self.conn.set_trace_callback(None)
            self.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old)
        self.assertEqual(len(rows), 2)
        broken = copy.deepcopy(decisions[0])
        broken["offset"] += 100
        self.assertEqual(evidence.stale_decisions(self.conn, self.scope, {0:[broken]})[0], {self.oid})
        self.conn.execute("UPDATE entities SET summary=CAST(X'ff' AS TEXT) WHERE object_id=?", (self.oid,))
        self.assertEqual(evidence.stale_decisions(self.conn, self.scope, groups)[0], {self.oid})
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE group_scope_id=3")
        self.assertEqual(len(evidence.stale_decisions(self.conn, self.scope, groups)[0]), len(decisions))

    def test_hidden_or_punctuation_only_quotes_never_authorize_semantic_or_relation_changes(self):
        target = repo.create_object(self.conn, "work", 3, dict(title="作品", overview="海边地标"))
        for bad in ("\u200b", "\ufeff", "\u200d", "\ufe0f", "\u2800", "\u3164", "…！",
                    "正文\u202e文字", "标记\x00正文", "前\u2066后"):
            with self.subTest(chars=ascii(bad)):
                body = "前缀" + bad + "后缀"
                self.conn.execute("UPDATE entities SET summary=? WHERE object_id=?", (body, self.oid))
                obj = repo.get_object(self.conn, self.oid, self.scope)
                with self.assertRaises(ValueError):
                    evidence.locate(obj, bad)
                forged = dict(self.main["semantic"]["decisions"][0], offset=2, length=len(bad),
                              digest=evidence._digest(body))
                self.assertTrue(evidence.review_decision(self.conn, self.scope, forged)["stale"])
                change = dict(mode="add", src_object_id=self.oid, src_version=1,
                              dst_object_id=target, dst_version=1, relation="mentions", rationale="核对文本",
                              quotes=[dict(object_id=self.oid, field="summary", quote=bad),
                                      dict(object_id=target, field="overview", quote="海边地标")])
                with self.assertRaises(relation_changes.RelationError):
                    relation_changes.preview(self.conn, self.scope, change)

    def test_literal_quote_keeps_emoji_joiners_combining_marks_and_multiline_tabs(self):
        text = "👩🏽\u200d💻\r\n灯塔\tCafe\u0301"
        self.conn.execute("UPDATE entities SET summary=? WHERE object_id=?", ("🌊"+text, self.oid))
        definition = self.definition(self.oid, text, "地标")
        item = evidence.review(self.conn, definition, 2, 3)["decisions"][0]
        self.assertFalse(item["stale"])
        self.assertEqual(item["quote"], text)
        obj = repo.get_object(self.conn, self.oid, self.scope)
        self.assertEqual(evidence.locate(obj, "👩🏽\u200d💻")["offset"], 1)
        with self.assertRaises(ValueError):
            evidence.locate(obj, "Café")
        target = repo.create_object(self.conn, "work", 3, dict(title="作品", overview="海边地标"))
        change = dict(mode="add", src_object_id=self.oid, src_version=1,
                      dst_object_id=target, dst_version=1, relation="mentions", rationale="核对文本",
                      quotes=[dict(object_id=self.oid, field="summary", quote=text),
                              dict(object_id=target, field="overview", quote="海边地标")])
        self.assertEqual(relation_changes.preview(self.conn, self.scope, change)["quotes"][0]["quote"], text)

    def test_chapter_parent_must_remain_active(self):
        parent = repo.create_object(self.conn, "work", 3, dict(title="雾港"))
        child = repo.create_object(self.conn, "chapter", 3, dict(title="灯塔", work_object_id=parent,
                                                                 order_no=1, content="潮汐\n🌊蓝灯"))
        definition = self.definition(child, "🌊蓝灯", "蓝灯", "content")
        self.assertEqual(evidence.review(self.conn, definition, 2, 3)["decisions"][0]["quote"], "🌊蓝灯")
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (parent,))
        result = evidence.review(self.conn, definition, 2, 3)["decisions"][0]
        self.assertTrue(result["stale"])
        self.assertEqual(result["quote"], "")


if __name__ == "__main__":
    unittest.main()
