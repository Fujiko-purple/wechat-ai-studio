"""Synthetic group and explicit relations. No running service or external model is used."""

from contextlib import closing
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "curator"))
from test_drafts import SCOPE, fixture
from wxbot_studio.ontology import approval, proposals, relation_changes as rel, repo, scope_policy, semantic_membership
from wxbot_studio.storage import db


class RelationTest(unittest.TestCase):
    def setUp(self):
        context = fixture()
        self.conn, self.path = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.src = repo.create_object(self.conn, "meme", 3, dict(term="蓝灯", meaning="读书会集合信号"))
        self.dst = repo.create_object(self.conn, "work", 3, dict(title="蓝灯之约", overview="记录蓝灯的约定"))
        self.quotes = [
            dict(object_id=self.src, field="meaning", quote="读书会集合信号"),
            dict(object_id=self.dst, field="overview", quote="蓝灯的约定"),
        ]
        self.req = dict(mode="add", src_object_id=self.src, dst_object_id=self.dst,
                        src_version=1, dst_version=1, relation="appears_in", predicate="出自",
                        note="书中原句", rationale="两端均有说明", quotes=self.quotes)

    def queue(self, request=None, run=None):
        request = request or self.req
        fp = rel.preview(self.conn, SCOPE, request)["fingerprint"]
        return rel.submit(self.conn, SCOPE, request, fingerprint=fp, run_id=run)["proposal_id"]

    def state(self):
        return [
            [tuple(row) for row in self.conn.execute("SELECT * FROM " + table)]
            for table in ("objects", "links", "audit_logs", "outbox_events")
        ]

    def approve(self, pid):
        result = approval.approve(self.conn, pid, allowed_scope_ids={2, 3})
        self.assertTrue(result.ok, result)
        return result.detail["link_id"]

    def test_read_only_preview_pending_diff_and_three_reviewed_transitions(self):
        before = self.state()
        with closing(db.connect(self.path, readonly=True)) as read:
            preview = rel.preview(read, SCOPE, self.req)
            self.assertEqual(read.total_changes, 0)
            self.assertFalse(read.in_transaction)
            self.assertIsNone(preview["before"])
            self.assertEqual(preview["after"]["predicate"], "出自")
        pid = self.queue(run="r1")
        proposal = proposals.get(self.conn, pid)
        with closing(db.connect(self.path, readonly=True)) as read:
            self.assertEqual(rel.review(read, SCOPE, proposal), preview)
            with self.assertRaises(rel.RelationError):
                rel.review(read, scope_policy.ScopeSet(1, 5, 3), proposal)
        self.assertEqual(proposal["action_type"], "add_link")
        self.assertEqual(proposal["diff"]["relation_change"],
                         {**{k:v for k,v in preview.items() if k != "impact"}, "account": 2, "group": 3})
        self.assertNotIn("impact", proposal["diff"]["relation_change"])
        self.assertEqual(proposal["review_status"], "pending")
        self.assertEqual(before, self.state())
        ident = self.approve(pid)
        self.assertEqual(approval.approve(self.conn, pid).code, "not_pending")
        self.assertEqual(self.state()[1][0][1:4], (self.src, "appears_in", self.dst))
        self.assertEqual(rel.parse_note(self.state()[1][0][4]), dict(predicate="出自", note="书中原句"))
        revision = dict(self.req, mode="edit", link_id=ident, src_version=2, dst_version=2,
                        relation="origin_of", predicate="启发", note="补充说明")
        self.assertEqual(self.approve(self.queue(revision)), ident)
        self.assertEqual(self.state()[1][0][1:4], (self.src, "origin_of", self.dst))
        self.assertEqual(rel.parse_note(self.state()[1][0][4]), dict(predicate="启发", note="补充说明"))
        remove = dict(mode="remove", link_id=ident, src_object_id=self.src, dst_object_id=self.dst,
                      src_version=3, dst_version=3, rationale="旧依据不充分", evidence_msg_uids=["m2", "m1"])
        removal = self.queue(remove)
        self.assertEqual(proposals.get(self.conn, removal)["action_type"], "remove_link")
        self.assertEqual(len(proposals.evidence_of(self.conn, removal)), 2)
        self.assertEqual(self.approve(removal), ident)
        _, links, audit, outbox = self.state()
        self.assertFalse(links)
        self.assertEqual((len(audit), len(outbox)), (6, len(before[3]) + 6))
        for oid in (self.src, self.dst):
            self.assertEqual(repo.get_object(self.conn, oid)["version"], 4)
            history = self.conn.execute("SELECT from_version,to_version,before_json,after_json FROM audit_logs"
                                        " WHERE target_object_id=? ORDER BY id", (oid,)).fetchall()
            self.assertEqual([r[:2] for r in history], [(1, 2), (2, 3), (3, 4)])
            self.assertEqual(json.loads(history[1][2])["link"]["predicate"], "出自")
            self.assertIsNone(json.loads(history[2][3])["link"])

    def test_unsupported_members_cross_scope_self_loops_archives_and_bad_evidence_are_blocked(self):
        foreign = repo.create_object(self.conn, "meme", 4, dict(term="另一群"))
        member = repo.create_object(self.conn, "member", 1, dict(display_name="合成成员"))
        episode = repo.create_object(self.conn, "episode", 3, dict(start_ts_ms=1, end_ts_ms=2, transcript="测试"))
        for override in (
            dict(dst_object_id=foreign), dict(dst_object_id=member), dict(dst_object_id=episode),
            dict(dst_object_id=self.src),
            dict(dst_object_id=True), dict(dst_version=2), dict(src_version=False), dict(src_version=0),
            dict(mode="arbitrary"), dict(group_scope_id=3), dict(relation="made_up"), dict(link_id=1),
            dict(predicate="non-Chinese"), dict(predicate="汉" * 25), dict(note="https://example.org"),
            dict(note="wxid_synthetic"), dict(rationale=""), dict(quotes=[]), dict(quotes=self.quotes[:1]),
            dict(quotes=self.quotes[:1] * 2),
            dict(quotes=[self.quotes[0], dict(self.quotes[1], quote="未出现的语句")]),
            dict(quotes=[self.quotes[0], dict(self.quotes[1], field="title")]),
            dict(quotes=[self.quotes[0], dict(self.quotes[1], field="version")]),
            *(dict(evidence_msg_uids=[uid]) for uid in ("foreign", "empty", "bot", "unknown")),
        ):
            with self.subTest(override=override), self.assertRaises(rel.RelationError):
                rel.preview(self.conn, SCOPE, dict(self.req, **override))
        repo.archive_object(self.conn, self.dst, 1)
        with self.assertRaises(rel.RelationError):
            self.queue()
        self.assertFalse(self.conn.execute("SELECT * FROM proposals").fetchall())

    def test_rechecked_scope_identity_and_both_management_permissions(self):
        pid = self.queue()
        self.assertEqual([p["id"] for p in proposals.list_pending(self.conn, scope_set=SCOPE)], [pid])
        self.assertEqual(proposals.list_pending(self.conn, scope_set=scope_policy.ScopeSet(1, 5, 3)), [])
        for kwargs in (dict(allowed_scope_ids={3}), dict(allowed_scope_ids={2}), dict(actor_type="curator_system")):
            self.assertEqual(approval.approve(self.conn, pid, **kwargs).code, "scope_denied")
        self.conn.execute("UPDATE account_groups SET state='inactive'")
        self.assertEqual(proposals.list_pending(self.conn, scope_set=SCOPE), [])
        self.assertEqual(approval.approve(self.conn, pid).code, "scope_denied")
        self.conn.execute("UPDATE account_groups SET state='active'")
        self.conn.execute("UPDATE accounts SET account_id='replaced'")
        self.assertEqual(proposals.list_pending(self.conn, scope_set=SCOPE), [])
        self.assertFalse(approval.approve(self.conn, pid).ok)
        self.assertFalse(self.state()[1])

    def test_pending_evidence_excerpt_masks_contacts_without_granting_cross_group_access(self):
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("查阅合成内容 demo@example.org",))
        pid = self.queue(dict(self.req, evidence_msg_uids=["m1"]))
        evidence, = proposals.evidence_of(self.conn, pid)
        self.assertNotIn("example.org", evidence["excerpt"])
        self.assertIn("查阅合成内容", evidence["excerpt"])
        self.approve(pid)

    def test_chapter_structure_cannot_be_created_edited_or_removed_via_explicit_links(self):
        chapter = repo.create_object(self.conn, "chapter", 3, dict(work_object_id=self.dst, content="第一章"))
        args = dict(self.req, src_object_id=chapter, relation="belongs_to", quotes=[], evidence_msg_uids=["m1"])
        with self.assertRaises(rel.RelationError):
            self.queue(args)
        ident = self.conn.execute(
            "INSERT INTO links(src_object_id,dst_object_id,relation,created_at) VALUES(?,?,'belongs_to','now')",
            (chapter, self.dst)).lastrowid
        with self.assertRaises(rel.RelationError):
            self.queue(dict(args, mode="edit", link_id=ident, relation="mentions"))
        remove = {k: v for k, v in args.items() if k not in ("predicate", "note", "relation")}
        with self.assertRaises(rel.RelationError):
            self.queue(dict(remove, mode="remove", link_id=ident))

    def test_epoch_check_rejects_an_object_or_evidence_change_since_preview(self):
        req = dict(self.req, evidence_msg_uids=["m1"])
        fp = rel.preview(self.conn, SCOPE, req)["fingerprint"]
        self.conn.execute("UPDATE messages SET sender_name='新名称' WHERE msg_uid='m1'")
        with self.assertRaises(rel.RelationError):
            rel.submit(self.conn, SCOPE, req, fingerprint=fp)
        pid = self.queue()
        self.conn.execute("UPDATE works SET overview='仍有蓝灯的约定，另加新内容' WHERE object_id=?", (self.dst,))
        result = approval.approve(self.conn, pid)
        self.assertEqual(result.outcome, "conflict")
        self.assertFalse(self.state()[1])

    def test_legacy_note_roundtrip_and_recheck_original_link_even_without_object_version_bump(self):
        self.assertEqual(rel.parse_note("旧说明"), dict(predicate="", note="旧说明"))
        self.assertEqual(rel.parse_note("studio-predicate-v1:broken")["note"], "studio-predicate-v1:broken")
        pid = proposals.create(self.conn, action_type="add_link", target_object_id=self.src, base_version=None,
                               payload=dict(dst_object_id=self.dst, relation="mentions"),
                               rationale="旧路径", evidence_msg_uids=[], idempotency_key="legacy").id
        self.assertTrue(approval.approve(self.conn, pid).ok)
        ident = self.state()[1][0][0]
        self.conn.execute("UPDATE links SET note='旧备注'")
        edit = dict(self.req, mode="edit", link_id=ident, src_version=2)
        view = rel.preview(self.conn, SCOPE, edit)
        self.assertEqual(view["before"]["note"], "旧备注")
        with self.assertRaises(rel.RelationError):
            self.queue(dict(edit, link_id=ident + 1))
        pid = self.queue(edit)
        self.conn.execute("UPDATE links SET note='已经被改动'")
        before = self.state()
        self.assertFalse(approval.approve(self.conn, pid).ok)
        self.assertEqual(before, self.state())

    def test_message_content_must_be_unchanged_beyond_the_display_excerpt(self):
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("文" * 300 + "末尾",))
        req = dict(self.req, quotes=[], evidence_msg_uids=["m1"])
        pid = self.queue(req)
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("文" * 300 + "修改",))
        outcome = approval.approve(self.conn, pid)
        self.assertEqual(outcome.outcome, "conflict")
        self.assertFalse(self.state()[1])

    def test_confirmation_and_non_duplicate_pending_protection(self):
        fp = rel.preview(self.conn, SCOPE, self.req)["fingerprint"]
        with self.assertRaises(rel.RelationError):
            rel.submit(self.conn, SCOPE, dict(self.req, note="另外内容"), fingerprint=fp)
        with self.assertRaises(rel.RelationError):
            self.queue(run="foreign")
        pid = self.queue()
        with self.assertRaises(rel.RelationError):
            self.queue(dict(self.req, note="仍是重复关系"))
        self.approve(pid)
        with self.assertRaises(rel.RelationError):
            self.queue(dict(self.req, src_version=2, dst_version=2))

    def test_sibling_proposal_must_rebase_after_source_and_destination_advance(self):
        first = self.queue()
        sibling = self.queue(dict(self.req, relation="related_to"))
        self.approve(first)
        with self.assertRaises(rel.RelationError) as exc:
            rel.review(self.conn, SCOPE, proposals.get(self.conn, sibling))
        self.assertEqual(exc.exception.code, "version_conflict")
        result = approval.approve(self.conn, sibling)
        self.assertEqual((result.outcome, result.code), ("conflict", "version_conflict"))
        self.assertEqual(len(self.state()[1]), 1)

    def test_impact_is_live_scoped_and_never_invalidates_or_counts_the_proposal_itself(self):
        before = rel.preview(self.conn, SCOPE, self.req)
        self.assertEqual(before["impact"]["relation_count"], 0)
        third = repo.create_object(self.conn, "meme", 3, dict(term="仅相邻对象，不得透露"))
        common = dict(self.req, quotes=[], evidence_msg_uids=["m1"], rationale="不显示这条理由")
        one = self.queue(dict(common, src_object_id=third))
        two = self.queue(dict(common, dst_object_id=third))
        self.conn.execute("INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(5,'account','alt','now')")
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at)"
                          " VALUES(5,'alt','wxid_alt','账号乙','now','now')")
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
                          " VALUES(5,3,'active','now')")
        other = scope_policy.ScopeSet(1, 5, 3)
        req = dict(common, relation="related_to")
        alt = rel.preview(self.conn, other, req)
        self.assertFalse(alt["impact"]["relations"])
        rel.submit(self.conn, other, req, fingerprint=alt["fingerprint"])
        current = rel.preview(self.conn, SCOPE, self.req)
        self.assertEqual(current["fingerprint"], before["fingerprint"])
        impact = current["impact"]
        self.assertEqual(impact["relation_count"], 2)
        self.assertEqual(impact["relations"], [
            dict(proposal_id=one, mode="add", object_ids=[self.dst]),
            dict(proposal_id=two, mode="add", object_ids=[self.src]),
        ])
        self.assertNotIn("相邻对象", str(impact))
        self.assertNotIn("这条理由", str(impact))
        own = rel.submit(self.conn, SCOPE, self.req, fingerprint=before["fingerprint"])["proposal_id"]
        proposal = proposals.get(self.conn, own)
        self.assertEqual(rel.review(self.conn, SCOPE, proposal)["impact"], impact)
        approval.reject(self.conn, one)
        self.assertEqual(rel.review(self.conn, SCOPE, proposal)["impact"]["relation_count"], 1)
        repo.touch_object(self.conn, third)
        self.assertEqual(rel.review(self.conn, SCOPE, proposal)["impact"]["relation_count"], 0)
        self.approve(own)

    def test_only_current_verified_semantic_decisions_count_once_per_class_and_endpoint(self):
        def publish(name, *, group=3, status="active", stale=False):
            cid = self.conn.execute(
                "INSERT INTO semantic_classes(account_scope_id,group_scope_id,head_version,created_at,updated_at)"
                " VALUES(2,?,1,'now','now')", (group,)).lastrowid
            decisions = []
            for quote, verdict in zip(self.quotes, ("include", "defer")):
                obj = repo.get_object(self.conn, quote["object_id"])
                span = semantic_membership.locate(obj, quote["quote"], quote["field"])
                decisions.append(dict(object_id=obj["id"], version=1, verdict=verdict,
                                      reason="不在影响中重复理由", **span))
            if stale:
                decisions[0]["digest"] = "0" * 64
                decisions[1]["version"] = 99
            definition = dict(name=name, definition="合成核对", semantic=dict(decisions=decisions),
                              match=dict(include_refs=[dict(object_id=self.src, version=1)]))
            self.conn.execute(
                "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,created_at)"
                " VALUES(?,1,?,?,'publish','now')", (cid, json.dumps(definition), status))
            return cid

        publish("已停用", status="retired")
        publish("内容已变", stale=True)
        publish("其他范围", group=4)
        first = publish("作品与信号")
        view = rel.preview(self.conn, SCOPE, self.req)
        impact = view["impact"]
        self.assertEqual((impact["classification_count"], impact["decision_count"]), (1, 2))
        self.assertEqual(impact["classifications"], [dict(class_id=first, version=1, name="作品与信号",
                          objects=[dict(id=self.src, verdict="include"), dict(id=self.dst, verdict="defer")])])
        for i in range(20):
            publish(f"另一种用途{i}")
        pid = rel.submit(self.conn, SCOPE, self.req, fingerprint=view["fingerprint"])["proposal_id"]
        latest = rel.review(self.conn, SCOPE, proposals.get(self.conn, pid))["impact"]
        self.assertEqual((len(latest["classifications"]), latest["classification_count"], latest["decision_count"]),
                         (20, 21, 42))
        self.assertNotIn("重复理由", str(latest))
        self.approve(pid)
        next_change = dict(self.req, relation="related_to", src_version=2, dst_version=2)
        self.assertEqual(rel.preview(self.conn, SCOPE, next_change)["impact"]["decision_count"], 0)

    def test_forged_payload_metadata_evidence_and_key_are_not_approved(self):
        pid = self.queue(dict(self.req, evidence_msg_uids=["m1"]))
        for sql in ("UPDATE proposals SET diff_json='{}'", "UPDATE proposals SET payload_json='{}'",
                    "UPDATE proposals SET action_type='remove_link'", "UPDATE proposals SET idempotency_key='wrong'",
                    "UPDATE proposals SET rationale='改写'", "UPDATE proposal_evidence SET excerpt='改写'",
                    "DELETE FROM proposal_evidence"):
            with self.subTest(sql=sql):
                self.conn.execute("SAVEPOINT tamper")
                self.conn.execute(sql)
                before = self.state()
                self.assertFalse(approval.approve(self.conn, pid).ok)
                self.assertEqual(self.state(), before)
                self.conn.execute("ROLLBACK TO tamper")
                self.conn.execute("RELEASE tamper")

    def test_audit_failure_rolls_back_entire_pair_and_reject_has_no_side_effects(self):
        pid = self.queue()
        before = self.state()
        append = rel.audit.append
        with patch.object(rel.audit, "append", side_effect=lambda *a, **kw: (
                append(*a, **kw) if kw["target_object_id"] == self.src else 1 / 0)):
            self.assertFalse(approval.approve(self.conn, pid).ok)
        self.assertEqual(self.state(), before)
        self.assertEqual(proposals.get(self.conn, pid)["review_status"], "pending")
        self.assertEqual(approval.reject(self.conn, pid).outcome, "rejected")
        self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
