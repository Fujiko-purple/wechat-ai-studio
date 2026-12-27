"""Stable registered identities can be copied without starting any channel."""

import json
from pathlib import Path
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_fixture import Fixture
from wxbot_studio.runtime import identity_import as imp


class IdentityImport(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.root = self.f.path.parent / "legacy"
        (self.root / "data").mkdir(parents=True)
        self.registry = self.root / "data/accounts.json"
        self.f.world.execute("UPDATE groups SET wx_group_id='123@chatroom'")
        self.f.world.execute("UPDATE scopes SET scope_key='123@chatroom' WHERE id=?", (self.f.scope["group"],))
        self.records = {
            "acct-1":dict(id="acct-1", subject_id="wxid_bot", display_name="旧显示名", enabled=True,
                          state="ready", groups=[dict(id="123@chatroom",label="旧群名")]),
            "wxid_fall":dict(id="wxid_fall", subject_id="wxid_fall", display_name="秋", enabled=True,
                             state="locked", groups=[dict(id="123@chatroom",label="旧群名")])}
        self.save()

    def save(self):
        self.registry.write_text(json.dumps(dict(accounts=self.records)),encoding="utf-8")

    def plan(self):
        return imp.inspect(self.root, self.f.path)

    def apply(self):
        return imp.apply(self.root, self.f.path, self.plan().expected)

    def test_registered_identity_shared_room_local_only_and_idempotence(self):
        plan = self.plan()
        self.assertEqual(plan.report["new_accounts"],1)
        self.assertEqual(plan.report["new_groups"],0)
        self.assertEqual(plan.report["new_relationships"],1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM accounts").fetchone()[0],1)
        result = self.apply()
        self.assertTrue(result["applied"])
        new = self.f.world.execute("SELECT * FROM accounts WHERE account_id='wxid_fall'").fetchone()
        self.assertEqual(new["subject_wxid"],"wxid_fall")
        self.assertEqual(new["display_name"],"秋")
        for table in ("runtime_channels","runtime_turns","runtime_receipts","channel_sessions"):
            self.assertEqual(self.f.world.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(self.f.world.execute("SELECT display_name FROM accounts WHERE scope_id=?",(self.f.scope["account"],)).fetchone()[0],"示例助手")
        self.assertEqual(self.f.world.execute("SELECT name FROM groups").fetchone()[0],"测试群")
        self.assertFalse(self.apply()["applied"])
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM account_groups").fetchone()[0],2)

    def test_existing_disabled_account_and_inactive_relationship_are_preserved(self):
        self.f.world.execute("UPDATE accounts SET enabled=0")
        self.f.world.execute("UPDATE account_groups SET state='inactive'")
        self.apply()
        self.assertEqual(self.f.world.execute("SELECT enabled FROM accounts WHERE account_id='acct-1'").fetchone()[0],0)
        self.assertEqual(self.f.world.execute("SELECT state FROM account_groups WHERE account_scope_id=?",(self.f.scope["account"],)).fetchone()[0],"inactive")

    def test_new_explicit_group_is_shared_once_without_name_guessing(self):
        for r in self.records.values():
            r["groups"].append(dict(id="999@chatroom",label="测试群"))
        self.save()
        self.assertEqual(self.plan().report["new_groups"],1)
        self.apply()
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM groups").fetchone()[0],2)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM account_groups").fetchone()[0],4)

    def test_missing_stable_identity_and_subject_conflict_refuse(self):
        self.records["wxid_fall"].pop("subject_id")
        self.save()
        with self.assertRaises(imp.IdentityError): self.plan()
        self.records["wxid_fall"]["subject_id"]="wxid_bot"
        self.save()
        with self.assertRaises(imp.IdentityError): self.plan()

    def test_stale_binding_plan_refuses_without_partial_writes(self):
        stale=self.plan()
        self.f.world.execute("UPDATE account_groups SET state='inactive'")
        with self.assertRaises(imp.IdentityError):
            imp.apply(self.root,self.f.path,stale.expected)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM accounts").fetchone()[0],1)

    def test_failed_account_insert_rolls_back_scope_and_relationships(self):
        before=self.f.world.execute("SELECT count(*) FROM scopes").fetchone()[0]
        self.f.world.execute("CREATE TRIGGER no_new_account BEFORE INSERT ON accounts BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError): self.apply()
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM scopes").fetchone()[0],before)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM account_groups").fetchone()[0],1)


if __name__ == "__main__":
    unittest.main()
