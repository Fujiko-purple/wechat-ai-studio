"""Formal task work items remain read-only until human submission."""
from __future__ import annotations
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(Path(__file__).parent)]
import test_agent_programs as fx
from wxbot_studio.curator import task_workbench as wb
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.ontology import approval, repo, field_templates, records

REVIEW = {"confirmed": True, "positive_example": "交接清单怎么核对", "negative_example": "今天吃什么"}


def bench(env):
    return wb.Workbench(env.conn, None, env.scope, allowed_uids={"u1"}, task_id=fx.RUN)


def run_row(env):
    fx._run(env, [fx._done()])


def prepare_template(b):
    return b.prepare("propose_field_template", {"definition": fx.TEMPLATE_DEF,
        "rationale": "统一交接结构", "evidence_msg_uids": ["u1"]})


def submit(env, item, **kwargs):
    with repo.transaction(env.conn):
        return wb.submit_item(env.conn, None, env.scope, item, run_id=fx.RUN, actor_id="admin", **kwargs)


def approve(env, pid):
    res = approval.approve(env.conn, pid, actor_id="admin", allowed_scope_ids=[env.gid, env.acct, env.group])
    if res.outcome != "success":
        raise AssertionError(res)


class WorkbenchTest(unittest.TestCase):
    def environment(self):
        ctx = fx._env()
        env = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        fx._add_message(env.conn, env.group, "u1", "交接需要负责人、核对状态以及回滚步骤")
        return env

    def test_prepare_and_preview_never_write_world_or_pending(self):
        env = self.environment(); b = bench(env)
        before = env.conn.total_changes
        item = prepare_template(b)
        peek = wb.preview_item(env.conn, None, env.scope, item)
        self.assertEqual(before, env.conn.total_changes)
        self.assertEqual(env.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.assertNotIn("payload", peek["item"])
        self.assertEqual(item, b.restore(item))

    def test_template_human_submission_evidence_and_idempotent_crash_recovery(self):
        env = self.environment(); b = bench(env); run_row(env)
        item = prepare_template(b)
        result = submit(env, item)
        self.assertEqual(env.conn.execute("SELECT count(*) FROM field_templates").fetchone()[0], 0)
        self.assertEqual(env.conn.execute("SELECT msg_uid FROM proposal_evidence WHERE proposal_id=?", (result["proposal_id"],)).fetchone()[0], "u1")
        approve(env, result["proposal_id"])
        self.assertEqual(submit(env, item), result)
        self.assertEqual(wb.find_submission(env.conn, env.scope, item, run_id=fx.RUN), result)
        self.assertEqual(env.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)

    def test_one_task_uses_approved_template_then_record_and_classification(self):
        env = self.environment(); b = bench(env); run_row(env)
        item = prepare_template(b); approve(env, submit(env, item)["proposal_id"])
        got = b.read("read_field_templates", {})
        tid = got["data"]["templates"][0]["template_id"]
        record = b.prepare("propose_record", {"mode": "create", "template_id": tid,
            "template_version": 1, "title": "发布交接", "summary": "已有负责人核验",
            "values": {"owner": "甲", "verified": True, "status": "已核对"},
            "rationale": "保留已确认信息", "evidence_msg_uids": ["u1"]})
        approve(env, submit(env, record)["proposal_id"])
        # Usage counts are keyed by integer template versions in Python, but JSON keys are strings.
        self.assertTrue(b.read("read_field_templates", {})["data"]["templates"])
        rid = b.read("read_records", {})["data"]["records"][0]["record_id"]
        changed = b.prepare("propose_record", {"mode": "update", "record_id": rid,
            "observed_version": 1, "summary": "重新核验负责人", "rationale": "补充说明", "evidence_msg_uids": ["u1"]})
        approve(env, submit(env, changed)["proposal_id"])
        classification = b.prepare("propose_classification", {"definition": fx.CLASS_DEF, "rationale": "组织交接资料"})
        approve(env, submit(env, classification, review=REVIEW)["proposal_id"])
        self.assertTrue(b.read("read_classifications", {})["data"]["classes"])

    def test_pending_template_cannot_be_used_by_record(self):
        env = self.environment(); b = bench(env); run_row(env)
        submit(env, prepare_template(b))
        with self.assertRaises(Problem):
            b.prepare("propose_record", {"mode": "create", "template_id": 1,
                "template_version": 1, "rationale": "还未批准", "title": "不合法",
                "evidence_msg_uids": ["u1"]})

    def test_changed_evidence_and_tampered_items_rejected(self):
        env = self.environment(); b = bench(env); item = prepare_template(b)
        forged = copy.deepcopy(item); forged["payload"]["definition"]["name"] = "篡改"
        with self.assertRaises(Problem): wb.preview_item(env.conn, None, env.scope, forged)
        env.conn.execute("UPDATE messages SET sender_name='换人' WHERE msg_uid='u1'")
        with self.assertRaises(Problem): b.restore(item)

    def test_other_scope_and_unseen_message_rejected(self):
        env = self.environment(); b = bench(env)
        fx._add_message(env.conn, env.group, "u2", "没展示的原话")
        for uid in ("u2", "other"):
            with self.subTest(uid=uid), self.assertRaises(Problem):
                b.prepare("propose_field_template", {"definition": fx.TEMPLATE_DEF,
                    "rationale": "猜原话", "evidence_msg_uids": [uid]})
        item = prepare_template(b)
        env.conn.execute("UPDATE accounts SET subject_wxid='changed' WHERE scope_id=?", (env.acct,))
        with self.assertRaises(Problem): wb.preview_item(env.conn, None, env.scope, item)

    def test_classification_requires_explicit_review_and_rollback_leaves_no_receipt(self):
        env = self.environment(); b = bench(env); run_row(env)
        item = b.prepare("propose_classification", {"definition": fx.CLASS_DEF, "rationale": "分类"})
        with self.assertRaises(ValueError): submit(env, item)
        self.assertIsNone(wb.find_submission(env.conn, env.scope, item, run_id=fx.RUN))
        self.assertEqual(env.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.assertTrue(submit(env, item, review=REVIEW)["proposal_id"])

    def test_explicit_transaction_and_audit_parent_required(self):
        env = self.environment(); item = prepare_template(bench(env))
        with self.assertRaises(Problem): wb.submit_item(env.conn, None, env.scope, item, run_id=fx.RUN)
        with self.assertRaises(Exception): submit(env, item)
        self.assertEqual(env.conn.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)

    def test_classification_publish_merge_split_retire_restore(self):
        env = self.environment(); b = bench(env); run_row(env)
        for name in ("交接基础", "交接补充"):
            definition = copy.deepcopy(fx.CLASS_DEF); definition["name"] = name
            item = b.prepare("propose_classification", {"definition": definition, "rationale": "组织资料"})
            approve(env, submit(env, item, review=REVIEW)["proposal_id"])
        rows = b.read("read_classifications", {})["data"]["classes"]
        target, source = rows[0]["class_id"], rows[1]["class_id"]
        merged = b.prepare("propose_classification_merge", {"target_class_id": target,
            "source_class_ids": [source], "expected_heads": {str(target): 1, str(source): 1}, "rationale": "合并相近分类"})
        approve(env, submit(env, merged, review=REVIEW)["proposal_id"])
        rows = b.read("read_classifications", {})["data"]["classes"]
        head = next(r for r in rows if r["class_id"] == target)
        definition = copy.deepcopy(fx.CLASS_DEF); definition["name"] = "交接核查细分"
        split = b.prepare("propose_classification_split", {"source_class_id": target,
            "observed_version": head["version"], "source_status": "active", "source_definition": head["definition"],
            "new_definitions": [definition], "rationale": "细分用途"})
        approve(env, submit(env, split, review=REVIEW)["proposal_id"])
        rows = b.read("read_classifications", {})["data"]["classes"]
        child = next(r for r in rows if r["definition"]["name"] == definition["name"])
        retired = b.prepare("suggest_classification_change", {"mode": "retire", "class_id": child["class_id"],
            "observed_version": child["version"], "rationale": "暂时停用"})
        approve(env, submit(env, retired)["proposal_id"])
        b.read("read_classifications", {"class_id": child["class_id"]})
        restored = b.prepare("suggest_classification_change", {"mode": "restore", "class_id": child["class_id"],
            "observed_version": 2, "restore_from_version": 1, "rationale": "恢复用途"})
        approve(env, submit(env, restored, review=REVIEW)["proposal_id"])

    def test_template_update_retire_restore_and_changed_target_rejected(self):
        env = self.environment(); b = bench(env); run_row(env)
        approve(env, submit(env, prepare_template(b))["proposal_id"])
        tid = b.read("read_field_templates", {})["data"]["templates"][0]["template_id"]
        definition = copy.deepcopy(fx.TEMPLATE_DEF); definition["description"] = "补充说明"
        item = b.prepare("propose_field_template", {"template_id": tid, "observed_version": 1,
            "definition": definition, "rationale": "改进说明", "evidence_msg_uids": ["u1"]})
        approve(env, submit(env, item)["proposal_id"])
        with self.assertRaises(Problem): b.restore(item)
        b.read("read_field_templates", {"template_id": tid})
        item = b.prepare("suggest_field_template_change", {"mode": "retire", "template_id": tid,
            "observed_version": 2, "rationale": "停用旧格式", "evidence_msg_uids": ["u1"]})
        approve(env, submit(env, item)["proposal_id"])
        b.read("read_field_templates", {"template_id": tid})
        item = b.prepare("suggest_field_template_change", {"mode": "restore", "template_id": tid,
            "observed_version": 3, "restore_from_version": 1, "rationale": "恢复旧格式"})
        approve(env, submit(env, item)["proposal_id"])

    def test_redacted_oversized_or_changed_reads_do_not_grant_write_capability(self):
        env = self.environment(); b = bench(env); run_row(env)
        approve(env, submit(env, prepare_template(b))["proposal_id"])
        real = wb.record_tools.call_tool
        for bad in ("redacted", "large", "changed"):
            b = bench(env)
            def projected(*args, **kwargs):
                result = real(*args, **kwargs)
                if bad == "large": result["padding"] = "x" * 31000
                if bad == "changed":
                    projected.count += 1
                    result["count"] = projected.count
                return result
            projected.count = 0
            with patch.object(wb.record_tools, "call_tool", side_effect=projected), self.subTest(bad=bad):
                if bad == "redacted":
                    with patch.object(wb.activity, "public", return_value={}), self.assertRaises(Problem):
                        b.read("read_field_templates", {})
                else:
                    with self.assertRaises(Problem): b.read("read_field_templates", {})
                self.assertEqual(b.reads, {})

    def test_formal_directory_paginates_and_only_returned_versions_are_observed(self):
        env = self.environment(); b = bench(env); run_row(env)
        for number in range(12):
            definition = copy.deepcopy(fx.TEMPLATE_DEF)
            definition["name"] = "交接模板" + str(number)
            item = b.prepare("propose_field_template", {"definition": definition, "rationale": "区分用途"})
            approve(env, submit(env, item)["proposal_id"])
        first = b.read("read_field_templates", {"limit": 3})
        self.assertEqual(first["data"]["pagination"]["next_offset"], 3)
        self.assertEqual(len(b.reads), 3)
        hidden = next(t["template_id"] for t in field_templates.list_templates(env.conn, env.acct, env.group)
                      if ("field_template", t["template_id"]) not in b.reads)
        with self.assertRaises(Problem):
            b.prepare("suggest_field_template_change", {"mode": "retire", "template_id": hidden,
                "observed_version": 1, "rationale": "未读不可修改"})
        offset = first["data"]["pagination"]["next_offset"]
        while offset is not None:
            page = b.read("read_field_templates", {"offset": offset, "limit": 3})
            self.assertLessEqual(len(wb._dump(page)), 7000)
            offset = page["data"]["pagination"]["next_offset"]
        self.assertEqual(len(b.reads), 12)


if __name__ == "__main__":
    unittest.main()
