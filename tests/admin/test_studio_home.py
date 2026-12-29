"""Read-only, scoped home projection. Synthetic groups and an injected model only."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval"), str(ROOT / "tests" / "curator")]
from governance import sample
from test_manual import DONE, REQ, launch, service
from wxbot_studio.admin import data_studio
from wxbot_studio.curator.workspace import Journal


class StudioHome(unittest.TestCase):
    def setUp(self):
        self.cfg, self.db = self.enterContext(sample())

    def get(self, **changes):
        return data_studio.dispatch(self.cfg, "overview",
                                    dict({"account": 2, "room": 3, "include_home": True}, **changes))

    def test_additional_data_is_explicit_and_never_creates_a_journal(self):
        before = self.db.execute("PRAGMA data_version").fetchone()[0]
        for flag in (False, "true", 1):
            self.assertNotIn("home", self.get(include_home=flag))
        home = self.get()["home"]
        self.assertEqual(len(home["latest"]), 4)
        self.assertIsNone(home["task"])
        self.assertNotIn("外群测试标志", str(home))
        self.assertFalse(Journal(self.cfg.path("paths.world_db")).path.exists())
        self.assertEqual(before, self.db.execute("PRAGMA data_version").fetchone()[0])
        with self.assertRaises(data_studio.StudioError) as err:
            self.get(room=4)
        self.assertEqual(err.exception.status, 403)

    def test_shanghai_day_rollover_and_minimal_message_projection(self):
        midnight = 20000 * 86400000 - 28800000
        self.db.execute("UPDATE messages SET ts_ms=? WHERE group_scope_id=3", (midnight - 1,))
        for i, (speaker, text) in enumerate((
            ("author", "纸飞机"), ("author", "灯塔"),
            ("", "<msg><img cdnmidimgurl='private-media-data'/></msg>"),
            ("illustrator", "标记 <think>private-thought</think>" + "句" * 120),
            ("wxid_bot", "收到"),
        )):
            self.db.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
                " VALUES(?,3,?,'群友',?,?,'2026-12-08')", (str(i), speaker, text, midnight + i))
        with patch.object(data_studio.time, "time", return_value=(midnight + 5000) / 1000):
            home = self.get()["home"]
        self.assertEqual((home["today"], home["speakers"]), (5, 2))
        self.assertEqual(len(home["latest"]), 5)
        self.assertEqual(set(home["latest"][0]), {"sender", "text", "own", "at"})
        self.assertTrue(home["latest"][0]["own"])
        self.assertEqual(home["latest"][-1]["text"], "纸飞机")
        self.assertLessEqual(len(home["latest"][1]["text"]), 101)
        self.assertNotIn("private-", str(home))
        self.assertNotIn("wxid_bot", str(home))

    def test_only_explicit_group_pending_and_conflicts_are_counted(self):
        for i, (run, status, payload) in enumerate((
            ("r1", "pending", dict(scope_id=3)),
            ("r2", "conflict", dict(group_scope_id=3, account_scope_id=2)),
            ("foreign", "pending", dict(scope_id=3)),
            ("r1", "approved", dict(scope_id=3)),
            ("r1", "pending", dict(scope_id=1)),
            ("r1", "pending", dict(scope_id=2)),
            ("r1", "pending", dict(group_scope_id=4)),
            ("r1", "pending", dict(scope_id=3, group_scope_id=4)),
            ("r1", "pending", dict(group_scope_id=3, account_scope_id=5)),
            ("r1", "pending", {}),
        )):
            self.db.execute(
                "INSERT INTO proposals(run_id,action_type,idempotency_key,payload_json,review_status,created_at)"
                " VALUES(?,'create_object',?,?,?,'2026-12-08')",
                (run, str(i), json.dumps(payload), status))
        self.assertEqual(self.get()["home"]["pending"], 2)

    def test_recent_task_obeys_account_group_and_journal_binding(self):
        task = launch(service(self.cfg, DONE), dict(REQ, task="核对灯塔场景"))
        result = self.get()["home"]["task"]
        self.assertEqual(result, dict(id=task["id"], status="completed", title="核对灯塔场景"))
        self.db.execute("UPDATE groups SET wx_group_id='another-group' WHERE scope_id=3")
        self.assertIsNone(self.get()["home"]["task"])


if __name__ == "__main__":
    unittest.main()
