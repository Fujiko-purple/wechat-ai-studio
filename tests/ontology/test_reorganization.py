"""W3 通用知识重组工作区：合成 world 中的核心业务验收。"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as creg, classification_rules as crules, proposals, repo, reorganization as rz
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_reorg, schema_world

TS = "2026-12-20T00:00:00Z"


def enable_reorg_proposal_actions(conn) -> None:
    """测试专用迁移替身：主代理接入 vN 前，仅扩展 proposals.action_type CHECK。"""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='proposals'").fetchone()[0]
    if "'apply_reorganization'" in sql:
        return
    fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""CREATE TABLE proposals_reorg (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
                action_type TEXT NOT NULL CHECK (action_type IN (
                    'create_object','update_object','archive_object','add_alias','remove_alias',
                    'add_link','remove_link','add_source','merge_chapters','reorder_chapters',
                    'publish_classification','retire_classification',
                    'apply_reorganization','revert_reorganization')),
                target_object_id INTEGER REFERENCES objects(id) ON DELETE RESTRICT,
                base_version INTEGER,
                idempotency_key TEXT NOT NULL UNIQUE,
                payload_json TEXT NOT NULL,
                diff_json TEXT NOT NULL DEFAULT '{}',
                rationale TEXT NOT NULL DEFAULT '',
                review_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (review_status IN ('pending','approved','rejected','conflict','reverted')),
                reviewed_by TEXT NOT NULL DEFAULT '',
                review_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )""")
            conn.execute("INSERT INTO proposals_reorg SELECT * FROM proposals")
            conn.execute("DROP TABLE proposals")
            conn.execute("ALTER TABLE proposals_reorg RENAME TO proposals")
            conn.execute("CREATE INDEX idx_proposals_status_time ON proposals(review_status, created_at)")
            bad = conn.execute("PRAGMA foreign_key_check").fetchall()
            if bad:
                raise RuntimeError("proposal migration fixture FK: " + repr(bad[:3]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=" + ("ON" if fk else "OFF"))


class ReorgWorld(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = scratch_dir(prefix="w3-reorg-")
        self.path = self.tmp / "world.db"
        self.conn = db.connect(self.path)
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        enable_reorg_proposal_actions(self.conn)
        schema_reorg.install_schema(self.conn)
        self.acct, self.group = self._binding("acc1", "wxid_a", "合成群", "room@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.allowed = [self.gid, self.acct, self.group]
        self.m1 = self._message("m1", "发布前核对交接清单，确认回滚步骤，由甲负责。")
        self.m2 = self._message("m2", "上线当晚按排班表值班，不处理知识合并。")
        self.m3 = self._message("m3", "发布后记录交接结果，回滚方案另存。")

    def tearDown(self):
        self.conn.close()

    def _binding(self, key, wxid, name, room):
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS))
        a = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)", (a, key, wxid, name + "账号", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS))
        g = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)", (g, room, name, TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (a, g, TS))
        return int(a), int(g)

    def _add_object(self, kind, scope=None):
        scope = self.group if scope is None else scope
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,'active',1,?,?)", (kind, scope, TS, TS))
        return int(cur.lastrowid)

    def _entity(self, name, etype, domain, summary="", scope=None):
        scope = self.group if scope is None else scope
        oid = self._add_object("entity", scope)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, scope, name, etype, domain, summary))
        return oid

    def _meme(self, term, domain, meaning, scope=None):
        scope = self.group if scope is None else scope
        oid = self._add_object("meme", scope)
        self.conn.execute("INSERT INTO memes(object_id,scope_id,term,domain,meaning) VALUES(?,?,?,?,?)", (oid, scope, term, domain, meaning))
        return oid

    def _work(self, title, wtype="procedure", overview="", scope=None):
        scope = self.group if scope is None else scope
        oid = self._add_object("work", scope)
        self.conn.execute("INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(?,?,?,?,?)", (oid, scope, title, wtype, overview))
        return oid

    def _chapter(self, work, title, content, order=1.0, scope=None):
        scope = self.group if scope is None else scope
        oid = self._add_object("chapter", scope)
        self.conn.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary,char_count) VALUES(?,?,?,?,?,?,?,?)", (oid, scope, work, float(order), title, content, "", len(content)))
        return oid

    def _alias(self, oid, alias, scope=None, mode="exact"):
        scope = self.group if scope is None else scope
        cur = self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES(?,?,?,?,?,?)", (alias, oid, scope, mode, TS, TS))
        return int(cur.lastrowid)

    def _link(self, src, relation, dst, note=""):
        cur = self.conn.execute("INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,1.0,?)", (src, relation, dst, note, TS))
        return int(cur.lastrowid)

    def _source(self, oid, uid, role="evidence", order=0, sharing=0, approved_by="", approved_at=None):
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,?,?,?,?)", (oid, uid, role, order, sharing, approved_by, approved_at, TS))

    def _message(self, uid, content, group=None):
        group = self.group if group is None else group
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, group, "wxid_sender", "合成甲", "text", content, 1766100000000, TS))
        return uid

    def _snapshot(self, oid):
        return repo.get_object(self.conn, oid, allow_archived=True)

    def _approve(self, pid, actor_id="reviewer", scope_set=None):
        p = proposals.get(self.conn, pid)
        return rz.approve_proposal(self.conn, p, allowed_scope_ids=self.allowed, actor_type="admin", actor_id=actor_id)

    def _submit(self, plan, trial=None):
        return rz.submit(self.conn, self.scope, plan, actor_id="tester", trial=trial)

    def _plan(self, operations, title="合成重组"):
        return {"schema_version": 1, "account_scope_id": self.acct, "group_scope_id": self.group,
                "title": title, "rationale": "合成库验收", "operations": operations}

    def test_merge_preview_apply_idempotent_with_conflicts_resolved(self):
        keep = self._entity("研发交接记录", "procedure", "研发", "旧摘要", )
        absorb = self._entity("研发交接清单", "procedure", "研发", "发布前检查部署与回滚步骤")
        other = self._entity("发布流程", "procedure", "研发", "发布相关流程")
        a1 = self._alias(absorb, "上线交接")
        a2 = self._alias(keep, "发版交接")
        l_out = self._link(absorb, "related_to", other, "来源关系")
        l_self = self._link(absorb, "mentions", keep, "合并后应处理")
        self._source(keep, "m1", "evidence", order=2)
        self._source(absorb, "m1", "evidence", order=5)
        self._source(absorb, "m2", "origin", order=1)
        plan = self._plan([{
            "op_id": "merge1", "type": "merge",
            "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [
                {"field": "canonical_name", "strategy": "retain"},
                {"field": "summary", "strategy": "choose", "source_ref": {"object_id": absorb}},
            ],
            "source_resolutions": [
                {"msg_uid": "m1", "source_role": "evidence", "strategy": "move_role", "new_role": "origin"},
            ],
            "link_resolutions": [
                {"link_id": l_out, "action": "redirect"},
                {"link_id": l_self, "action": "drop"},
            ],
        }])
        before_counts = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in (
            "objects", "aliases", "links", "object_sources", "proposals", "audit_logs", "outbox_events", "reorg_changesets")}
        pv = rz.preview(self.conn, self.scope, plan)
        self.assertTrue(pv["ready"], pv["conflicts"])
        after_counts = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in before_counts}
        self.assertEqual(before_counts, after_counts, "preview 必须纯只读")
        self.assertEqual(pv["summary"]["fields_resolved"], 2)
        self.assertTrue(any(f["field"] == "summary" and f["status"] == "resolved" for f in pv["impact"]["fields"]))
        self.assertTrue(any(s["action"] == "conflict_resolved" and s.get("new_role") == "origin" for s in pv["impact"]["sources"]))
        self.assertEqual(pv["trial"]["status"], "not_run"); self.assertFalse(pv["trial"]["executed"])
        sub = self._submit(plan)
        self.assertTrue(sub["created"])
        again_sub = self._submit(plan)
        self.assertFalse(again_sub["created"]); self.assertEqual(again_sub["proposal_id"], sub["proposal_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 1)
        res = self._approve(sub["proposal_id"])
        self.assertEqual(res.outcome, "success", (res, pv["conflicts"]))
        self.assertFalse(res.detail["idempotent"])
        kept = self._snapshot(keep); gone = self._snapshot(absorb)
        self.assertEqual(kept["status"], "active"); self.assertEqual(kept["version"], 2)
        self.assertEqual(kept["canonical_name"], "研发交接记录"); self.assertEqual(kept["summary"], "发布前检查部署与回滚步骤")
        self.assertEqual((gone["status"], gone["version"]), ("archived", 2))
        # 来源冲突保留双方：m1 的 evidence 保留在 keep，absorbed 的 m1 以 origin 保留；m2 迁移。
        srcs = [tuple(r) for r in self.conn.execute("SELECT object_id,msg_uid,source_role,source_order FROM object_sources WHERE object_id=? ORDER BY msg_uid,source_role", (keep,))]
        self.assertEqual(srcs, [(keep, "m1", "evidence", 2), (keep, "m1", "origin", 5), (keep, "m2", "origin", 1)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM object_sources WHERE object_id=?", (absorb,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (a1,)).fetchone()[0], keep)
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (a2,)).fetchone()[0], keep)
        self.assertEqual(tuple(self.conn.execute("SELECT src_object_id,dst_object_id FROM links WHERE id=?", (l_out,)).fetchone()), (keep, other))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM links WHERE id=?", (l_self,)).fetchone())
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM reorg_redirects WHERE source_object_id=?", (absorb,)).fetchone()[0], keep)
        # 版本、outbox、审计、提案与变更集状态
        # 保留对象与关系另一端都发生关键关系变化，均需版本递增/outbox/审计。
        self.assertEqual(res.detail["archived"], [absorb]); self.assertEqual(sorted(res.detail["updated"]), sorted([keep, other]))
        audits = self.conn.execute("SELECT target_object_id,action,proposal_id,from_version,to_version FROM audit_logs ORDER BY id").fetchall()
        self.assertEqual(len(audits), 3)
        self.assertTrue(all(int(a["proposal_id"]) == sub["proposal_id"] for a in audits))
        self.assertEqual({int(a["target_object_id"]) for a in audits}, {keep, absorb, other})
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (sub["proposal_id"],)).fetchone()[0], "approved")
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (sub["changeset_id"],)).fetchone()[0], "applied")
        self.assertTrue(self.conn.execute("SELECT 1 FROM outbox_events WHERE aggregate_type='object' AND aggregate_id=? AND aggregate_version=2 AND event_type='archive'", (str(absorb),)).fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM outbox_events WHERE aggregate_type='object' AND aggregate_id=? AND aggregate_version=2 AND event_type='upsert'", (str(keep),)).fetchone())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changeset_objects WHERE changeset_id=?", (sub["changeset_id"],)).fetchone()[0], 3)
        # 重复批准/重试幂等：不再新建/迁移/写审计
        n_audit = self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        n_out = self.conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0]
        res2 = self._approve(sub["proposal_id"])
        self.assertEqual(res2.outcome, "success"); self.assertTrue(res2.detail["idempotent"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], n_audit)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0], n_out)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changesets").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])


    def test_split_with_provenance_temp_links_mixed_merge_and_compensation(self):
        src = self._entity("发布交接", "procedure", "研发", "混合条目：清单与排班")
        other = self._entity("发布流程", "procedure", "研发", "流程说明")
        a_alias = self._alias(src, "发布交接总览")
        l_src = self._link(src, "related_to", other, "原关系")
        ea = self._entity("合并甲", "procedure", "研发", "甲摘要")
        eb = self._entity("合并乙", "procedure", "研发", "乙摘要")
        msg_before = [tuple(r) for r in self.conn.execute("SELECT msg_uid,content FROM messages ORDER BY msg_uid")]
        plan = self._plan([
            {
                "op_id": "split1", "type": "split",
                "source": {"object_id": src, "expected_version": 1},
                "source_action": "archive", "primary_part": "part-a", "redirect_source": True,
                "parts": [
                    {
                        "temp_id": "part-a", "object_type": "entity",
                        "fields": {"canonical_name": "交接清单（拆分）", "entity_type": "procedure", "domain": "研发", "summary": "发布前核对清单"},
                        "source_refs": [{"msg_uid": "m1", "source_role": "evidence", "range": [0, 11], "attach": True}],
                        "aliases": [{"alias": "交接单拆分", "match_mode": "exact"}],
                        "links": [{"to": "$part-b", "relation": "related_to", "direction": "out", "note": "拆分关联"}],
                    },
                    {
                        "temp_id": "part-b", "object_type": "meme",
                        "fields": {"term": "发车交接", "domain": "研发", "meaning": "上线前核对交接"},
                        "source_refs": [{"msg_uid": "m3", "source_role": "evidence", "range": {"start": 0, "end": 14}, "attach": True}],
                        "links": [{"to": other, "relation": "mentions", "direction": "out", "note": "关联发布流程"}],
                    },
                ],
                "alias_resolutions": [{"alias_id": a_alias, "action": "move", "to": "$part-a"}],
                "link_resolutions": [{"link_id": l_src, "action": "redirect", "to": "$part-a"}],
            },
            {
                "op_id": "merge2", "type": "merge",
                "retain": {"object_id": ea, "expected_version": 1},
                "absorb": [{"object_id": eb, "expected_version": 1}],
                "field_resolutions": [
                    {"field": "canonical_name", "strategy": "retain"},
                    {"field": "summary", "strategy": "append", "separator": "；"},
                ],
            },
        ], title="混合拆分+合并")
        pv = rz.preview(self.conn, self.scope, plan)
        self.assertTrue(pv["ready"], pv["conflicts"])
        self.assertEqual(pv["summary"]["objects_created"], 2)
        self.assertEqual(pv["summary"]["provenance_ranges"], 2)
        self.assertTrue(any(r["msg_uid"] == "m1" and r["range"] == [0, 11] for r in pv["impact"]["provenance_ranges"]))
        sub = self._submit(plan)
        res = self._approve(sub["proposal_id"])
        self.assertEqual(res.outcome, "success", res)
        created = {x["temp_id"]: x["object_id"] for x in res.detail["created"]}
        self.assertEqual(set(created), {"part-a", "part-b"})
        part_a, part_b = created["part-a"], created["part-b"]
        self.assertEqual(self._snapshot(src)["status"], "archived")
        self.assertEqual(self._snapshot(part_a)["object_type"], "entity")
        self.assertEqual(self._snapshot(part_b)["object_type"], "meme")
        self.assertEqual(self._snapshot(part_a)["version"], 1); self.assertEqual(self._snapshot(part_b)["version"], 1)
        # 原消息一字节不改；新对象各自记录真实来源范围。
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT msg_uid,content FROM messages ORDER BY msg_uid")], msg_before)
        ranges = [tuple(r) for r in self.conn.execute("SELECT object_id,part_key,msg_uid,source_role,range_start,range_end,excerpt FROM reorg_source_ranges WHERE changeset_id=? ORDER BY id", (sub["changeset_id"],))]
        self.assertEqual(ranges[0][:6], (part_a, "part-a", "m1", "evidence", 0, 11))
        self.assertEqual(ranges[0][6], "发布前核对交接清单，确"[:11])
        self.assertEqual(ranges[1][:6], (part_b, "part-b", "m3", "evidence", 0, 14))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_created_objects WHERE changeset_id=?", (sub["changeset_id"],)).fetchone()[0], 2)
        # 临时键稳定映射为新对象关系；原别名/关系迁到指定 part。
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (a_alias,)).fetchone()[0], part_a)
        self.assertEqual(tuple(self.conn.execute("SELECT src_object_id,dst_object_id FROM links WHERE id=?", (l_src,)).fetchone()), (part_a, other))
        self.assertTrue(self.conn.execute("SELECT 1 FROM links WHERE src_object_id=? AND dst_object_id=? AND relation='related_to'", (part_a, part_b)).fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM aliases WHERE target_object_id=? AND alias='交接单拆分'", (part_a,)).fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM object_sources WHERE object_id=? AND msg_uid='m1' AND source_role='evidence'", (part_a,)).fetchone())
        # 混合操作中独立的合并也已生效。
        self.assertEqual(self._snapshot(ea)["summary"], "甲摘要；乙摘要"); self.assertEqual(self._snapshot(eb)["status"], "archived")
        # 无损补偿撤销提案：预览、送审、批准。
        comp_plan = rz.compensation_plan(self.conn, self.scope, sub["changeset_id"])
        comp_pv = rz.preview(self.conn, self.scope, comp_plan)
        self.assertTrue(comp_pv["ready"], comp_pv["conflicts"])
        self.assertEqual(comp_pv["action_type"], rz.REVERT_ACTION)
        rev_sub = self._submit(comp_plan)
        self.assertTrue(rev_sub["created"])
        rev_res = self._approve(rev_sub["proposal_id"])
        self.assertEqual(rev_res.outcome, "success", rev_res)
        # 原对象/字段/别名/关系/父子恢复；新建对象归档不物理删；原消息仍不变。
        s = self._snapshot(src); self.assertEqual((s["status"], s["version"], s["canonical_name"]), ("active", 3, "发布交接"))
        self.assertEqual(self._snapshot(part_a)["status"], "archived"); self.assertEqual(self._snapshot(part_b)["status"], "archived")
        self.assertEqual(self._snapshot(part_a)["version"], 2); self.assertEqual(self._snapshot(part_b)["version"], 2)
        self.assertEqual(self._snapshot(ea)["summary"], "甲摘要"); self.assertEqual(self._snapshot(eb)["status"], "active")
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (a_alias,)).fetchone()[0], src)
        self.assertEqual(tuple(self.conn.execute("SELECT src_object_id,dst_object_id FROM links WHERE id=?", (l_src,)).fetchone()), (src, other))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM aliases WHERE target_object_id=?", (part_a,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM links WHERE src_object_id IN (?,?) OR dst_object_id IN (?,?)", (part_a, part_b, part_a, part_b)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM object_sources WHERE object_id IN (?,?)", (part_a, part_b)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM objects WHERE id IN (?,?)", (part_a, part_b)).fetchone()[0], 2, "撤销不物理删除新对象")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_redirects").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (sub["changeset_id"],)).fetchone()[0], "reverted")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (sub["proposal_id"],)).fetchone()[0], "reverted")
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (rev_sub["changeset_id"],)).fetchone()[0], "applied")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (rev_sub["proposal_id"],)).fetchone()[0], "approved")
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT msg_uid,content FROM messages ORDER BY msg_uid")], msg_before)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])



    def test_preview_blocks_unresolved_conflicts_and_rejects_bad_plans(self):
        keep = self._entity("交接甲", "procedure", "研发", "甲摘要")
        absorb = self._entity("交接乙", "procedure", "研发", "乙摘要")
        other = self._entity("发布流程", "procedure", "研发", "流程")
        self._alias(keep, "同名交接")
        self._alias(absorb, "同名交接")
        lk = self._link(absorb, "related_to", other)
        self._source(keep, "m1", "evidence", order=1)
        self._source(absorb, "m1", "evidence", order=9)
        plan = self._plan([{
            "op_id": "m1", "type": "merge",
            "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
        }])
        pv = rz.preview(self.conn, self.scope, plan)
        self.assertFalse(pv["ready"])
        codes = {c["code"] for c in pv["conflicts"]}
        self.assertTrue({"field_conflict", "alias_conflict", "link_unresolved", "source_conflict"} <= codes, codes)
        self.assertTrue(any(a["action"] == "needs_review" for a in pv["impact"]["aliases"]))
        self.assertTrue(any(l["status"] == "unresolved" for l in pv["impact"]["links"]))
        with self.assertRaises(rz.ReorgError) as ctx:
            rz.submit(self.conn, self.scope, plan, actor_id="tester")
        self.assertEqual(ctx.exception.code, "unresolved_conflicts")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
        # 不同类型不能硬塞旧类型；提示建类/关系/通用记录。
        meme = self._meme("发车", "研发", "一起开黑")
        incompatible = self._plan([{
            "op_id": "m2", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": meme, "expected_version": 1}],
        }])
        with self.assertRaises(rz.ReorgError) as ctx:
            rz.preview(self.conn, self.scope, incompatible)
        self.assertEqual(ctx.exception.code, "merge_type_mismatch")
        self.assertIn("通用 record", str(ctx.exception))
        self.assertIn("关系", str(ctx.exception))
        # 不接受 SQL/脚本或未知字段。
        with self.assertRaises(rz.ReorgError) as ctx:
            rz.preview(self.conn, self.scope, self._plan([{"op_id": "bad", "type": "merge", "sql": "DELETE FROM objects"}]))
        self.assertEqual(ctx.exception.code, "invalid_plan")
        # 拆分必须有可核对的原消息/来源范围。
        bad_split = self._plan([{
            "op_id": "sbad", "type": "split", "source": {"object_id": absorb, "expected_version": 1},
            "source_action": "archive", "primary_part": "p1",
            "parts": [{"temp_id": "p1", "object_type": "entity", "fields": {"canonical_name": "新对象", "entity_type": "procedure"}}],
        }])
        with self.assertRaises(rz.ReorgError) as ctx:
            rz.preview(self.conn, self.scope, bad_split)
        self.assertEqual(ctx.exception.code, "source_range_required")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 0)

    def test_concurrent_version_and_key_relation_change_conflict_zero_target_writes(self):
        k1 = self._entity("并发保留", "procedure", "研发", "旧摘要")
        a1 = self._entity("并发吸收", "procedure", "研发", "旧摘要二")
        plan1 = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": k1, "expected_version": 1},
            "absorb": [{"object_id": a1, "expected_version": 1}],
            "field_resolutions": [{"field": "summary", "strategy": "retain"}, {"field": "canonical_name", "strategy": "retain"}],
        }])
        sub1 = self._submit(plan1)
        # 提交后的合法并发修改：目标版本变化。
        repo.update_object(self.conn, a1, 1, {"summary": "提交后的并发修改"})
        audits_before = self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        res = self._approve(sub1["proposal_id"])
        self.assertEqual(res.outcome, "conflict", res)
        self.assertEqual(res.code, "version_conflict")
        self.assertEqual((self._snapshot(k1)["status"], self._snapshot(k1)["version"]), ("active", 1))
        self.assertEqual(self._snapshot(a1)["summary"], "提交后的并发修改")
        self.assertEqual(self._snapshot(a1)["status"], "active")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], audits_before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changeset_objects WHERE changeset_id=?", (sub1["changeset_id"],)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (sub1["changeset_id"],)).fetchone()[0], "conflict")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (sub1["proposal_id"],)).fetchone()[0], "conflict")
        self.assertTrue(json.loads(self.conn.execute("SELECT conflict_json FROM reorg_changesets WHERE id=?", (sub1["changeset_id"],)).fetchone()[0])["conflicts"])
        # 已冲突的提案重试仍为 conflict，不写入。
        again = self._approve(sub1["proposal_id"]); self.assertEqual(again.outcome, "conflict")
        # 关键关系在提交后被改（不 bump 版本）也必须冲突且零写入。
        k2 = self._entity("关系保留", "procedure", "研发", "关系摘要")
        a2 = self._entity("关系吸收", "procedure", "研发", "关系摘要二")
        plan2 = self._plan([{
            "op_id": "m2", "type": "merge", "retain": {"object_id": k2, "expected_version": 1},
            "absorb": [{"object_id": a2, "expected_version": 1}],
            "field_resolutions": [{"field": "summary", "strategy": "retain"}, {"field": "canonical_name", "strategy": "retain"}],
        }])
        sub2 = self._submit(plan2)
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES('并发加别名',?,?,'exact',?,?)", (k2, self.group, TS, TS))
        n_out = self.conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0]
        n_aud = self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        res2 = self._approve(sub2["proposal_id"])
        self.assertEqual(res2.outcome, "conflict", res2)
        self.assertEqual((self._snapshot(k2)["version"], self._snapshot(k2)["status"]), (1, "active"))
        self.assertEqual((self._snapshot(a2)["version"], self._snapshot(a2)["status"]), (1, "active"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0], n_out)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], n_aud)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_changeset_objects WHERE changeset_id=?", (sub2["changeset_id"],)).fetchone()[0], 0)
        conflict = json.loads(self.conn.execute("SELECT conflict_json FROM reorg_changesets WHERE id=?", (sub2["changeset_id"],)).fetchone()[0])
        self.assertTrue(any(c["code"] == "state_changed_after_submit" for c in conflict["conflicts"]))

    def test_apply_failure_rolls_back_everything_and_retry_is_clean(self):
        keep = self._entity("回滚保留", "procedure", "研发", "回滚旧摘要")
        absorb = self._entity("回滚吸收", "procedure", "研发", "回滚新摘要")
        self._alias(absorb, "回滚别名")
        self._source(absorb, "m1", "origin")
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "summary", "strategy": "retain"}, {"field": "canonical_name", "strategy": "retain"}],
        }])
        sub = self._submit(plan)
        before_objects = {oid: self._snapshot(oid) for oid in (keep, absorb)}
        before_rel = {t: [tuple(r) for r in self.conn.execute("SELECT * FROM " + t + " ORDER BY 1,2")] for t in ("aliases", "links", "object_sources", "reorg_redirects")}
        counts = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("audit_logs", "outbox_events", "reorg_changeset_objects", "reorg_changeset_relations")}
        with mock.patch.object(rz.audit_mod, "append", side_effect=RuntimeError("injected audit failure")):
            failed = self._approve(sub["proposal_id"], actor_id="rollback-tester")
        self.assertEqual(failed.outcome, "failed")
        self.assertEqual(failed.code, "apply_failed")
        self.assertIn("injected audit failure", failed.message)
        for oid in (keep, absorb):
            self.assertEqual(self._snapshot(oid), before_objects[oid], "对象行/字段/版本必须整体回滚")
        for table, expected in before_rel.items():
            key = "source_object_id" if table == "reorg_redirects" else None
            if key:
                current = [tuple(r) for r in self.conn.execute("SELECT source_object_id,target_object_id,changeset_id,created_at FROM reorg_redirects ORDER BY 1")]
                self.assertEqual(current, expected)
            else:
                self.assertEqual([tuple(r) for r in self.conn.execute("SELECT * FROM " + table + " ORDER BY 1,2")], expected)
        for table, n in counts.items():
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], n, table + " 不得残留")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (sub["proposal_id"],)).fetchone()[0], "pending")
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (sub["changeset_id"],)).fetchone()[0], "pending")
        retry = self._approve(sub["proposal_id"], actor_id="rollback-tester")
        self.assertEqual(retry.outcome, "success", retry)
        self.assertEqual((self._snapshot(keep)["version"], self._snapshot(absorb)["status"]), (2, "archived"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE proposal_id=?", (sub["proposal_id"],)).fetchone()[0], 2)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_compensation_conflict_after_later_edit_preserves_both_evidences(self):
        keep = self._entity("撤销保留", "procedure", "研发", "原始摘要")
        absorb = self._entity("撤销吸收", "procedure", "研发", "被吸收摘要")
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "summary", "strategy": "choose", "source_ref": {"object_id": absorb}},
                                   {"field": "canonical_name", "strategy": "retain"}],
        }])
        sub = self._submit(plan); res = self._approve(sub["proposal_id"]); self.assertEqual(res.outcome, "success", res)
        # 应用后的合法修改。
        repo.update_object(self.conn, keep, 2, {"summary": "后续人工修订，必须保留"})
        comp = rz.compensation_plan(self.conn, self.scope, sub["changeset_id"])
        pv = rz.preview(self.conn, self.scope, comp)
        self.assertFalse(pv["ready"])
        conflict = next(c for c in pv["conflicts"] if c["code"] == "object_changed_after_apply")
        self.assertEqual(conflict["object_id"], keep)
        self.assertEqual(conflict["expected_after"]["fields"]["summary"], "被吸收摘要")
        self.assertEqual(conflict["current"]["fields"]["summary"], "后续人工修订，必须保留")
        self.assertEqual(conflict["current"]["version"], 3)
        with self.assertRaises(rz.ReorgError) as ctx:
            rz.submit(self.conn, self.scope, comp, actor_id="tester")
        self.assertEqual(ctx.exception.code, "unresolved_conflicts")
        audits = self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        # 直接补偿入口也拒绝部分覆盖并保留当前修改。
        direct = rz.undo(self.conn, sub["changeset_id"], actor_type="admin", actor_id="owner", scope_set=self.scope)
        self.assertEqual(direct.outcome, "conflict", direct)
        self.assertEqual(self._snapshot(keep)["summary"], "后续人工修订，必须保留")
        self.assertEqual((self._snapshot(keep)["version"], self._snapshot(absorb)["status"]), (3, "archived"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], audits)
        self.assertEqual(self.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (sub["changeset_id"],)).fetchone()[0], "applied")

    def test_work_merge_moves_chapters_and_redirect_chains_stay_one_hop_then_undo(self):
        wa = self._work("作品甲", "procedure", "相同说明")
        wb = self._work("作品乙", "procedure", "相同说明")
        wc = self._work("作品丙", "procedure", "相同说明")
        ca1 = self._chapter(wa, "甲一", "甲一正文", 1.0)
        ca2 = self._chapter(wa, "甲二", "甲二正文", 2.0)
        cb1 = self._chapter(wb, "乙一", "乙一正文", 1.0)
        plan1 = self._plan([{
            "op_id": "merge1", "type": "merge", "retain": {"object_id": wb, "expected_version": 1},
            "absorb": [{"object_id": wa, "expected_version": 1}],
            "field_resolutions": [{"field": "title", "strategy": "retain"}],
            "child_resolutions": [{"child_object_id": ca1, "action": "move"}, {"child_object_id": ca2, "action": "move"}],
        }])
        s1 = self._submit(plan1); r1 = self._approve(s1["proposal_id"]); self.assertEqual(r1.outcome, "success", r1)
        self.assertEqual((self._snapshot(wa)["status"], self._snapshot(wb)["status"]), ("archived", "active"))
        self.assertEqual(self.conn.execute("SELECT work_object_id FROM chapters WHERE object_id=?", (ca1,)).fetchone()[0], wb)
        self.assertEqual(self.conn.execute("SELECT work_object_id FROM chapters WHERE object_id=?", (ca2,)).fetchone()[0], wb)
        self.assertEqual((self._snapshot(ca1)["version"], self._snapshot(ca2)["version"], self._snapshot(cb1)["version"]), (2, 2, 1))
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM reorg_redirects WHERE source_object_id=?", (wa,)).fetchone()[0], wb)
        # 第二次合并：B 并入 C，旧 A->B 必须压平为 A->C，不得形成链/环。
        plan2 = self._plan([{
            "op_id": "merge2", "type": "merge", "retain": {"object_id": wc, "expected_version": 1},
            "absorb": [{"object_id": wb, "expected_version": 2}],
            "field_resolutions": [{"field": "title", "strategy": "retain"}],
            "child_resolutions": [{"child_object_id": ca1, "action": "move"}, {"child_object_id": ca2, "action": "move"},
                                   {"child_object_id": cb1, "action": "move"}],
        }])
        s2 = self._submit(plan2); r2 = self._approve(s2["proposal_id"]); self.assertEqual(r2.outcome, "success", r2)
        redirects = {int(r["source_object_id"]): int(r["target_object_id"]) for r in self.conn.execute("SELECT source_object_id,target_object_id FROM reorg_redirects")}
        self.assertEqual(redirects, {wa: wc, wb: wc})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_redirects").fetchone()[0], 2)
        for cid in (ca1, ca2, cb1):
            self.assertEqual(self.conn.execute("SELECT c.work_object_id FROM chapters c JOIN objects o ON o.id=c.object_id WHERE c.object_id=? AND o.status='active'", (cid,)).fetchone()[0], wc)
        # 补偿撤销第二次合并：B 恢复 active，章节回迁 B，A->C 回到 A->B，不产生孤立/环。
        comp = rz.compensation_plan(self.conn, self.scope, s2["changeset_id"])
        cpv = rz.preview(self.conn, self.scope, comp); self.assertTrue(cpv["ready"], cpv["conflicts"])
        sr = self._submit(comp); rr = self._approve(sr["proposal_id"]); self.assertEqual(rr.outcome, "success", rr)
        self.assertEqual((self._snapshot(wb)["status"], self._snapshot(wb)["version"]), ("active", 4))
        self.assertEqual((self._snapshot(wc)["status"], self._snapshot(wc)["version"]), ("active", 3))
        for cid in (ca1, ca2, cb1):
            self.assertEqual(self.conn.execute("SELECT work_object_id FROM chapters WHERE object_id=?", (cid,)).fetchone()[0], wb)
        self.assertEqual({int(r["source_object_id"]): int(r["target_object_id"]) for r in self.conn.execute("SELECT source_object_id,target_object_id FROM reorg_redirects")}, {wa: wb})
        # 无活跃章节挂在归档作品下，且所有父作品有效。
        orphan = self.conn.execute("SELECT c.object_id FROM chapters c JOIN objects co ON co.id=c.object_id JOIN objects wo ON wo.id=c.work_object_id WHERE co.status='active' AND wo.status<>'active'").fetchall()
        self.assertEqual(orphan, [])
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_trial_hook_reports_injected_before_after_without_faking(self):
        keep = self._entity("试用保留", "procedure", "研发", "摘要")
        absorb = self._entity("试用吸收", "procedure", "研发", "摘要")
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "summary", "strategy": "retain"}, {"field": "canonical_name", "strategy": "retain"}],
        }])
        calls = []
        def hook(plan_arg, preview_arg):
            calls.append((plan_arg["title"], preview_arg["ready"], preview_arg["trial"]["status"]))
            return {"status": "completed", "executed": True, "passed": True,
                    "queries": ["交接清单"], "before": [{"object_id": keep}], "after": [{"object_id": keep}, {"object_id": absorb}]}
        pv = rz.preview(self.conn, self.scope, plan, trial=hook)
        self.assertEqual(len(calls), 1); self.assertEqual(calls[0][2], "not_run")
        self.assertEqual(pv["trial"]["status"], "completed"); self.assertTrue(pv["trial"]["executed"]); self.assertTrue(pv["trial"]["passed"])
        self.assertEqual(pv["trial"]["before"], [{"object_id": keep}])
        self.assertEqual(pv["trial"]["after"], [{"object_id": keep}, {"object_id": absorb}])
        # 回调抛错不被伪造成通过，也不产生写。
        def bad_hook(_p, _v): raise RuntimeError("trial backend down")
        pv2 = rz.preview(self.conn, self.scope, plan, trial=bad_hook)
        self.assertEqual(pv2["trial"]["status"], "failed"); self.assertIsNone(pv2["trial"]["passed"])
        self.assertIsNone(pv2["trial"]["after"])
        # 未注入/未运行明确标 not_run。
        pv3 = rz.preview(self.conn, self.scope, plan)
        self.assertEqual(pv3["trial"]["status"], "not_run"); self.assertFalse(pv3["trial"]["executed"]); self.assertIsNone(pv3["trial"]["passed"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)
        # 送审时注入的 trial 结果写入提案 diff，不伪称实际模型评测。
        sub = self._submit(plan, trial=hook)
        diff = json.loads(self.conn.execute("SELECT diff_json FROM proposals WHERE id=?", (sub["proposal_id"],)).fetchone()[0])
        self.assertEqual(diff["trial"]["status"], "completed"); self.assertEqual(diff["marker"], rz.MARKER)



    def test_classification_manual_refs_impact_and_membership_not_auto_changed(self):
        keep = self._entity("交接清单主卡", "procedure", "研发", "发布前核对交接清单")
        absorb = self._entity("交接清单副卡", "procedure", "研发", "发布前补充交接清单")
        definition = {
            "schema_version": 1, "name": "交接清单类", "aliases": ["交接类"],
            "definition": "发布前要核对的交接材料", "include_when": "研发交接", "exclude_when": "排班",
            "positive_examples": ["发布前要核对什么"], "negative_examples": ["今晚谁值班"],
            "retrieval_terms": ["交接"],
            "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [],
                      "any": ["不会命中的词"], "all": [], "none": ["排班"],
                      "include_refs": [{"object_id": keep, "version": 1}, {"object_id": absorb, "version": 1}],
                      "exclude_ids": []},
        }
        review = {"confirmed": True, "positive_example": "发布前要核对交接清单吗？", "negative_example": "今晚谁值班？"}
        pv0 = creg.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                       definition=definition, target_class_id=None, expected_head=0, review=review)
        submitted = creg.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                        definition=definition, target_class_id=None, expected_head=0,
                                        preview_token=pv0["preview_token"], actor_id="tester", rationale="分类手选引用", review=review)
        pub = approval.approve(self.conn, submitted["proposal_id"], allowed_scope_ids=self.allowed, actor_type="admin", actor_id="owner")
        self.assertEqual(pub.outcome, "success", pub)
        class_head_before = tuple(self.conn.execute("SELECT class_id,head_version FROM semantic_classes").fetchone())
        ver_count = self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0]
        settings_count = self.conn.execute("SELECT COUNT(*) FROM classification_settings").fetchone()[0]
        snap_before = creg.runtime_snapshot(self.conn, self.acct, self.group)
        self.assertEqual(snap_before["available"], True)
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                   {"field": "summary", "strategy": "choose", "source_ref": {"object_id": absorb}}],
        }])
        pv = rz.preview(self.conn, self.scope, plan)
        self.assertTrue(pv["ready"], pv["conflicts"])
        refs = pv["impact"]["classification_refs"]
        by_ref = {r["ref_object_id"]: r for r in refs}
        self.assertIn(keep, by_ref); self.assertIn(absorb, by_ref)
        self.assertEqual(by_ref[keep]["effect"], "version_will_change"); self.assertTrue(by_ref[keep]["needs_review"])
        self.assertEqual(by_ref[absorb]["effect"], "object_will_be_archived"); self.assertTrue(by_ref[absorb]["needs_review"])
        self.assertEqual(by_ref[keep]["class_id"], class_head_before[0])
        views = pv["impact"]["classification_views"]
        self.assertEqual(len(views), 1); self.assertTrue(views[0]["needs_review"])
        self.assertIn(absorb, views[0]["removed"]); self.assertEqual(views[0]["matched_after"], [])
        self.assertFalse(pv["impact"]["views"]["saved_views"]["checked"])
        # 预览/应用均不自动修改分类成员或版本。
        self.assertEqual(tuple(self.conn.execute("SELECT class_id,head_version FROM semantic_classes").fetchone()), class_head_before)
        sub = self._submit(plan); res = self._approve(sub["proposal_id"]); self.assertEqual(res.outcome, "success", res)
        self.assertEqual(tuple(self.conn.execute("SELECT class_id,head_version FROM semantic_classes").fetchone()), class_head_before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0], ver_count)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM classification_settings").fetchone()[0], settings_count)
        # 原手选引用版本在应用后确已过期，必须由人工复核。
        cands, _ = creg.candidate_metadata(self.conn, self.scope)
        verdict = crules.evaluate(definition, cands, allowed_kinds=crules.RUNTIME_KINDS)
        self.assertEqual(verdict["matched"], [])
        self.assertTrue(verdict["stale_refs"])



    def test_split_can_explicitly_retain_source_with_residual_fields_and_undo(self):
        src = self._entity("混合条目原件", "procedure", "研发", "原摘要")
        alias_id = self._alias(src, "原件别名")
        plan = self._plan([{
            "op_id": "sretain", "type": "split", "source": {"object_id": src, "expected_version": 1},
            "source_action": "retain", "source_fields": {"summary": "保留的残余摘要"},
            "parts": [{
                "temp_id": "part-new", "object_type": "entity",
                "fields": {"canonical_name": "拆出的新条目", "entity_type": "procedure", "domain": "研发", "summary": "新摘要"},
                "source_refs": [{"msg_uid": "m3", "source_role": "origin", "range": [0, 8], "attach": True}],
            }],
        }])
        pv = rz.preview(self.conn, self.scope, plan)
        self.assertTrue(pv["ready"], pv["conflicts"])
        self.assertFalse(pv["impact"]["redirects"])
        sub = self._submit(plan); res = self._approve(sub["proposal_id"]); self.assertEqual(res.outcome, "success", res)
        part = res.detail["created"][0]["object_id"]
        s = self._snapshot(src); self.assertEqual((s["status"], s["version"], s["summary"]), ("active", 2, "保留的残余摘要"))
        self.assertEqual(self._snapshot(part)["status"], "active")
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (alias_id,)).fetchone()[0], src)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reorg_redirects").fetchone()[0], 0)
        self.assertEqual(tuple(self.conn.execute("SELECT source_role,range_start,range_end FROM reorg_source_ranges WHERE object_id=?", (part,)).fetchone()), ("origin", 0, 8))
        # 无冲突补偿：新建部分归档，源对象残余字段恢复为原摘要并继续 active。
        comp = rz.compensation_plan(self.conn, self.scope, sub["changeset_id"])
        cpv = rz.preview(self.conn, self.scope, comp); self.assertTrue(cpv["ready"], cpv["conflicts"])
        sr = self._submit(comp); rr = self._approve(sr["proposal_id"]); self.assertEqual(rr.outcome, "success", rr)
        s = self._snapshot(src); self.assertEqual((s["status"], s["version"], s["summary"]), ("active", 3, "原摘要"))
        self.assertEqual((self._snapshot(part)["status"], self._snapshot(part)["version"]), ("archived", 2))
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (alias_id,)).fetchone()[0], src)

    def test_compensation_detects_later_relation_edit_and_added_relation(self):
        keep = self._entity("关系保留甲", "procedure", "研发", "同摘要")
        absorb = self._entity("关系保留乙", "procedure", "研发", "同摘要")
        other = self._entity("关系目标", "procedure", "研发", "目标")
        src_alias = self._alias(absorb, "迁移别名")
        lk = self._link(absorb, "related_to", other)
        plan = self._plan([{
            "op_id": "m1", "type": "merge", "retain": {"object_id": keep, "expected_version": 1},
            "absorb": [{"object_id": absorb, "expected_version": 1}],
            "field_resolutions": [{"field": "canonical_name", "strategy": "retain"},
                                   {"field": "summary", "strategy": "retain"}],
            "link_resolutions": [{"link_id": lk, "action": "redirect"}],
        }])
        sub = self._submit(plan); res = self._approve(sub["proposal_id"]); self.assertEqual(res.outcome, "success", res)
        # 合法后续操作：关系目标被改名（版本变化）不应影响无关合并；但给保留对象新增关系应使整次撤销冲突。
        self.conn.execute("INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,1.0,?)", (keep, "mentions", other, "后续新增", TS))
        comp = rz.compensation_plan(self.conn, self.scope, sub["changeset_id"])
        pv = rz.preview(self.conn, self.scope, comp)
        self.assertFalse(pv["ready"]); codes = {c["code"] for c in pv["conflicts"]}
        self.assertIn("relation_added_after_apply", codes)
        # 将已迁移别名改指到别处应按关系变化冲突。
        self.conn.execute("DELETE FROM links WHERE src_object_id=? AND dst_object_id=? AND relation='mentions'", (keep, other))
        self.conn.execute("UPDATE aliases SET target_object_id=? WHERE id=?", (other, src_alias))
        pv2 = rz.preview(self.conn, self.scope, comp)
        self.assertFalse(pv2["ready"]); codes2 = {c["code"] for c in pv2["conflicts"]}
        self.assertIn("relation_changed_after_apply", codes2)
        self.assertEqual(self._snapshot(keep)["status"], "active"); self.assertEqual(self._snapshot(absorb)["status"], "archived")
        self.assertEqual(self.conn.execute("SELECT target_object_id FROM aliases WHERE id=?", (src_alias,)).fetchone()[0], other)


if __name__ == "__main__":
    unittest.main()
