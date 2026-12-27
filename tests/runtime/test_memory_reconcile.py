"""R6 记忆补偿游标回归：临时合成库、分批轮转、持久进度与语义守卫，不联网不发送。"""

from __future__ import annotations

from contextlib import contextmanager
from contextlib import closing
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]

from wxbot_studio.runtime import memory_drafts
from wxbot_studio.storage import db, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"
CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"


class Fixture:
    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-reconcile-")
        case.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "world.db"
        self.world = db.connect(self.path)
        case.addCleanup(self.world.close)
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("account", "acct-1", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-1", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "room@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "room@chatroom", "测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-room", "stream-room", NOW))
        self.clock = NOW
        self.t0 = NOW + 200
        self.seq = 0


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.world = self.f.world
        self.account = self.f.account
        self.room = self.f.room
        self.t0 = self.f.t0

    def memory(self, *, enabled=True, now=None):
        return memory_drafts.configure(self.world, self.account, self.room, enabled=enabled,
                                       now=self.f.clock - 10 if now is None else now)

    def add_turn(self, *, status="confirmed", when=None, content=CONTENT):
        self.f.seq += 1
        seq = self.f.seq
        stamp = self.f.clock + seq if when is None else when
        uid = "reconcile-msg-%04d" % seq
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, "wxid_alice", "小A", "text", content, stamp - 1000, TS))
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,?,?,'',?,1,?,?)""",
            (self.account, self.room, uid, seq, status, "trace-" + uid, stamp, stamp))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + uid])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (turn_id, digest, "dk-" + uid, stamp))
        return {"id": turn_id, "uid": uid, "stamp": stamp}

    def confirm_later(self, turn, when):
        self.world.execute("UPDATE runtime_turns SET status='confirmed',updated_ms=? WHERE id=?", (when, turn["id"]))

    def work_rows(self, sql, params=()):
        with worklog.open_work(self.f.path) as log:
            if log is None:
                return []
            return [dict(row) for row in log.execute(sql, params)]

    def reconcile(self, *, limit, now=None):
        return memory_drafts.reconcile(self.world, now=self.t0 if now is None else now, limit=limit)

    def cursor_columns(self):
        return {row["name"] for row in self.work_rows("PRAGMA table_info(memory_reconcile_cursor)")}

    def cursor_row(self):
        rows = self.work_rows("SELECT cursor_turn_id,round_end_turn_id FROM memory_reconcile_cursor WHERE id=1")
        return (0, 0) if not rows else (rows[0]["cursor_turn_id"], rows[0]["round_end_turn_id"])


class CursorRotationTests(Base):
    def test_batches_rotate_beyond_latest_window_until_all_confirmed_turns_covered(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(5)]
        results = [self.reconcile(limit=2) for _ in range(3)]
        for result in results:
            self.assertEqual(result["status"], "ok")
            self.assertLessEqual(result["scanned"], 2)
            self.assertLessEqual(result["recorded"], 2)
            self.assertLessEqual(result["queued"], 2)
        self.assertEqual([row["scanned"] for row in results], [2, 2, 1])
        self.assertEqual(sum(row["recorded"] for row in results), 5)
        self.assertEqual(sum(row["queued"] for row in results), 5)
        self.assertEqual({row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")},
                         {turn["id"] for turn in turns})
        # 一轮结束后再次扫描确认过的旧事件只去重，不重复建任务。
        again = self.reconcile(limit=2)
        self.assertEqual((again["scanned"], again["recorded"], again["queued"]), (2, 0, 0))
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 5)
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_jobs")), 5)

    def test_known_newest_head_does_not_block_older_unrecorded_turns(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(4)]
        for turn in turns[2:]:
            hooked = memory_drafts.on_delivery_confirmed(self.world, turn["id"], now=self.t0)
            self.assertEqual(hooked["status"], "queued")
        result = self.reconcile(limit=2)
        self.assertEqual((result["scanned"], result["recorded"], result["queued"]), (2, 2, 2))
        queued_turns = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs WHERE status='queued'")}
        self.assertEqual(queued_turns, {turn["id"] for turn in turns})
        next_result = self.reconcile(limit=2)
        self.assertEqual((next_result["scanned"], next_result["recorded"], next_result["queued"]), (2, 0, 0))
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 4)
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_jobs")), 4)

    def test_cursor_persists_across_real_process_restart_and_stays_in_work_db(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(5)]
        first = self.reconcile(limit=2)
        self.assertEqual((first["scanned"], first["recorded"], first["queued"]), (2, 2, 2))
        self.assertEqual(self.work_rows("SELECT cursor_turn_id FROM memory_reconcile_cursor WHERE id=1")[0]["cursor_turn_id"], 2)
        self.assertEqual(self.cursor_row(), (2, 5))
        world_tables = {row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("memory_reconcile_cursor", world_tables)
        program = (
            "import sys,json; sys.path.insert(0,sys.argv[1]); "
            "from wxbot_studio.storage import db; from wxbot_studio.runtime import memory_drafts; "
            "world=db.connect(sys.argv[2],readonly=True); "
            "print(json.dumps(memory_drafts.reconcile(world,now=int(sys.argv[3]),limit=2),ensure_ascii=False)); "
            "world.close()"
        )
        child = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c", program, str(ROOT / "src"),
             str(self.f.path), str(self.t0 + 10)],
            capture_output=True, text=True, timeout=30, encoding="utf-8",
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        second = json.loads(child.stdout.strip())
        self.assertEqual((second["scanned"], second["recorded"], second["queued"]), (2, 2, 2))
        self.assertEqual({row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")},
                         {turn["id"] for turn in turns[:4]})
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 4)
        self.assertEqual(self.work_rows("SELECT cursor_turn_id FROM memory_reconcile_cursor WHERE id=1")[0]["cursor_turn_id"], 4)
        self.assertEqual(self.cursor_row(), (4, 5))
        world_tables_after = {row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("memory_reconcile_cursor", world_tables_after)

    def test_late_confirmed_old_turn_is_found_after_a_completed_round(self):
        self.memory(enabled=True)
        late = self.add_turn(status="delivering", when=self.f.clock + 1)
        others = [self.add_turn(when=self.f.clock + 2 + index) for index in range(5)]
        first = self.reconcile(limit=2)
        second = self.reconcile(limit=2)
        third = self.reconcile(limit=2)
        self.assertEqual([(r["scanned"], r["recorded"], r["queued"]) for r in (first, second, third)],
                         [(2, 2, 2), (2, 2, 2), (1, 1, 1)])
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 5)
        self.assertFalse(self.work_rows("SELECT event_id FROM memory_events WHERE turn_id=?", (late["id"],)))
        self.confirm_later(late, self.f.clock + 50)
        wrapped = self.reconcile(limit=2, now=self.f.clock + 200)
        self.assertEqual((wrapped["scanned"], wrapped["recorded"], wrapped["queued"]), (2, 1, 1))
        jobs = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")}
        self.assertEqual(jobs, {late["id"], *(turn["id"] for turn in others)})
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 6)

    def test_disabled_or_paused_periods_never_backfill_old_turns_by_rotation(self):
        # 停用期间确认、重新开启前尚未记入的事件：只能记 not_started，不能建任务。
        self.memory(enabled=False, now=self.f.clock + 50)
        disabled = self.add_turn(when=self.f.clock + 60)
        self.memory(enabled=True, now=self.f.clock + 100)
        fresh = self.add_turn(when=self.f.clock + 110)
        old_result = self.reconcile(limit=1)
        self.assertEqual((old_result["scanned"], old_result["recorded"], old_result["queued"]), (1, 1, 0))
        fresh_result = self.reconcile(limit=1)
        self.assertEqual((fresh_result["scanned"], fresh_result["recorded"], fresh_result["queued"]), (1, 1, 1))
        for _ in range(3):
            rotated = self.reconcile(limit=1)
            self.assertEqual(rotated["queued"], 0)
        jobs = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")}
        self.assertEqual(jobs, {fresh["id"]})
        audits = self.work_rows("SELECT detail_json FROM memory_audit WHERE action='event_not_started' AND subject=(SELECT event_id FROM memory_events WHERE turn_id=?)", (disabled["id"],))
        self.assertEqual(len(audits), 1)
        self.assertEqual(json.loads(audits[0]["detail_json"]), {"reason": "completed_before_enable"})
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 2)
        # 暂停期间记录为 not_started 的事件在恢复并轮转重扫后同样不追收。
        memory_drafts.set_paused(self.world, self.account, self.room, True, now=self.f.clock + 300)
        paused = self.add_turn(when=self.f.clock + 310)
        # 有限轮次显式验证：暂停期间的确认只记一次 not_started，任何轮转都不入队。
        paused_round = [self.reconcile(limit=1) for _ in range(5)]
        self.assertTrue(all(row["queued"] == 0 for row in paused_round), paused_round)
        self.assertEqual(sum(row["recorded"] for row in paused_round), 1, paused_round)
        self.assertEqual(sum(row["scanned"] for row in paused_round), 5, paused_round)
        paused_audit = self.work_rows("SELECT detail_json FROM memory_audit WHERE action='event_not_started' AND subject=(SELECT event_id FROM memory_events WHERE turn_id=?)", (paused["id"],))
        self.assertEqual(json.loads(paused_audit[0]["detail_json"]), {"reason": "paused"})
        memory_drafts.set_paused(self.world, self.account, self.room, False, now=self.f.clock + 320)
        after = self.add_turn(when=self.f.clock + 330)
        after_round = [self.reconcile(limit=1) for _ in range(8)]
        self.assertEqual(sum(row["recorded"] for row in after_round), 1, after_round)
        self.assertEqual(sum(row["queued"] for row in after_round), 1, after_round)
        self.assertTrue(all(row["scanned"] == 1 for row in after_round), after_round)
        jobs = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")}
        self.assertEqual(jobs, {fresh["id"], after["id"]})

    def test_duplicate_events_and_failed_jobs_are_not_recollected_or_retried(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(3)]
        first = self.reconcile(limit=2)
        self.assertEqual((first["scanned"], first["recorded"], first["queued"]), (2, 2, 2))
        duplicate = memory_drafts.on_delivery_confirmed(self.world, turns[0]["id"], now=self.t0)
        self.assertEqual((duplicate["status"], duplicate["new_event"]), ("duplicate", False))
        with worklog.open_work(self.f.path, write=True) as log:
            changed = log.execute("""UPDATE memory_jobs SET status='failed',reason='judge_failed',
                last_error='provider_error',attempts=1,lease_token='',lease_until_ms=0 WHERE turn_id=?""",
                (turns[1]["id"],)).rowcount
        self.assertEqual(changed, 1)
        second = self.reconcile(limit=2, now=self.t0 + 1)
        self.assertEqual((second["scanned"], second["recorded"], second["queued"]), (1, 1, 1))
        for offset in range(3):
            rotated = self.reconcile(limit=2, now=self.t0 + 2 + offset)
            self.assertEqual((rotated["recorded"], rotated["queued"]), (0, 0))
        jobs = self.work_rows("SELECT turn_id,status,reason,attempts,last_error FROM memory_jobs ORDER BY turn_id")
        self.assertEqual(len(jobs), 3)
        by_turn = {row["turn_id"]: row for row in jobs}
        self.assertEqual((by_turn[turns[1]["id"]]["status"], by_turn[turns[1]["id"]]["reason"],
                          by_turn[turns[1]["id"]]["attempts"], by_turn[turns[1]["id"]]["last_error"]),
                         ("failed", "judge_failed", 1, "provider_error"))
        self.assertEqual((by_turn[turns[0]["id"]]["status"], by_turn[turns[2]["id"]]["status"]), ("queued", "queued"))
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 3)
        self.assertEqual(self.work_rows("SELECT count(*) AS n FROM memory_audit WHERE action='job_enqueued'")[0]["n"], 3)

    def test_known_events_are_queried_only_for_the_current_batch(self):
        self.memory(enabled=True)
        for _ in range(3):
            self.add_turn()
        queries = []
        real_open = memory_drafts.worklog.open_work

        @contextmanager
        def traced_open(path, *, write=False):
            with real_open(path, write=write) as conn:
                if conn is not None:
                    conn.set_trace_callback(queries.append)
                yield conn

        with patch.object(memory_drafts.worklog, "open_work", side_effect=traced_open):
            result = self.reconcile(limit=2)
        self.assertEqual((result["scanned"], result["recorded"], result["queued"]), (2, 2, 2))
        event_queries = [sql for sql in queries
                         if sql.lstrip().upper().startswith("SELECT") and "FROM memory_events" in sql]
        self.assertTrue(event_queries, queries)
        known_queries = [sql for sql in event_queries if "WHERE turn_id IN" in sql]
        self.assertTrue(known_queries, event_queries)
        for sql in known_queries:
            self.assertLessEqual(sql.count("?"), 2)
        self.assertFalse(any("select event_id from memory_events" in sql.lower() and "where" not in sql.lower()
                             for sql in event_queries), event_queries)

    def test_cursor_is_private_work_table_upgrades_legacy_work_db_and_world_is_untouched(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(3)]
        world_tables = {row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        world_changes = self.world.total_changes
        with worklog.open_work(self.f.path, write=True) as log:
            log.execute("DROP TABLE memory_reconcile_cursor")
        result = self.reconcile(limit=1)
        self.assertEqual((result["scanned"], result["recorded"], result["queued"]), (1, 1, 1))
        work_tables = {row["name"] for row in self.work_rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("memory_reconcile_cursor", work_tables)
        self.assertNotIn("memory_reconcile_cursor", world_tables)
        after_world_tables = {row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(after_world_tables, world_tables)
        self.assertEqual(self.world.total_changes, world_changes)
        self.assertEqual(self.work_rows("SELECT cursor_turn_id FROM memory_reconcile_cursor WHERE id=1")[0]["cursor_turn_id"],
                         turns[0]["id"])

    def test_empty_reconcile_does_not_write_cursor_or_touch_world(self):
        self.memory(enabled=True)
        world_changes = self.world.total_changes
        before = self.work_rows("SELECT count(*) AS n FROM memory_reconcile_cursor")[0]["n"]
        self.assertEqual(before, 0)
        for _ in range(4):
            result = self.reconcile(limit=5)
            self.assertEqual((result["status"], result["scanned"], result["recorded"], result["queued"]),
                             ("ok", 0, 0, 0))
        self.assertEqual(self.work_rows("SELECT count(*) AS n FROM memory_reconcile_cursor")[0]["n"], 0)
        self.assertEqual(self.world.total_changes, world_changes)


    def test_full_multiple_batches_wrap_at_fixed_boundary_and_find_late_middle_turn(self):
        self.memory(enabled=True)
        first = [self.add_turn() for _ in range(2)]
        late = self.add_turn(status="delivering")
        rest = [self.add_turn() for _ in range(4)]
        # 初始 6 个已确认（id 1,2,4,5,6,7），limit=2 恰好三批满批。
        batches = [self.reconcile(limit=2) for _ in range(3)]
        self.assertEqual([(r["scanned"], r["recorded"], r["queued"]) for r in batches],
                         [(2, 2, 2), (2, 2, 2), (2, 2, 2)])
        self.assertFalse(self.work_rows("SELECT event_id FROM memory_events WHERE turn_id=?", (late["id"],)))
        # 旧轮次直到末批满批后才确认，确认后应落在新轮中段（第二页）。
        self.confirm_later(late, self.f.clock + 50)
        first_page = self.reconcile(limit=2, now=self.f.clock + 200)
        second_page = self.reconcile(limit=2, now=self.f.clock + 201)
        self.assertEqual((first_page["scanned"], first_page["recorded"], first_page["queued"]), (2, 0, 0))
        self.assertEqual((second_page["scanned"], second_page["recorded"], second_page["queued"]), (2, 1, 1))
        self.assertEqual(self.cursor_row(), (4, 7))
        jobs = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")}
        self.assertEqual(jobs, {*(turn["id"] for turn in first), late["id"], *(turn["id"] for turn in rest)})
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_events")), 7)

    def test_continuous_new_confirmations_keep_fixed_round_boundary_for_late_turn(self):
        self.memory(enabled=True)
        first = [self.add_turn() for _ in range(2)]
        late = self.add_turn(status="delivering")
        rest = [self.add_turn() for _ in range(2)]
        one = self.reconcile(limit=2)
        self.assertEqual((one["scanned"], one["recorded"], one["queued"]), (2, 2, 2))
        self.add_turn()  # id=6 在本轮边界 5 之后持续新增
        two = self.reconcile(limit=2)
        self.assertEqual((two["scanned"], two["recorded"], two["queued"]), (2, 2, 2))
        self.add_turn()  # id=7
        self.confirm_later(late, self.f.clock + 50)  # id=3 旧轮次中段迟确认
        self.add_turn()  # id=8
        three = self.reconcile(limit=2)
        self.assertEqual((three["scanned"], three["recorded"], three["queued"]), (2, 0, 0))
        self.add_turn()  # id=9 在本轮边界 8 之后继续新增
        four = self.reconcile(limit=2)
        self.assertEqual((four["scanned"], four["recorded"], four["queued"]), (2, 1, 1))
        self.assertEqual(self.cursor_row(), (4, 8))
        events = {row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_events")}
        self.assertIn(late["id"], events)
        self.assertEqual(events, {*(turn["id"] for turn in first), late["id"], *(turn["id"] for turn in rest)})

    def test_stale_cursor_writer_cannot_overwrite_newer_progress(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(6)]
        self.assertEqual(self.reconcile(limit=2)["recorded"], 2)
        self.assertEqual(self.cursor_row(), (2, 6))
        self.assertEqual(self.reconcile(limit=2)["recorded"], 2)
        self.assertEqual(self.cursor_row(), (4, 6))
        # 旧调用者仍以 (2,6) 为预期进度，不能覆盖已推进到 (4,6) 的新游标。
        stale_cursor = memory_drafts._write_reconcile_cursor(
            self.f.path, 2, 3, self.t0 + 5, expected_round_end=6, round_end=6)
        self.assertFalse(stale_cursor)
        self.assertEqual(self.cursor_row(), (4, 6))
        stale_boundary = memory_drafts._write_reconcile_cursor(
            self.f.path, 4, 5, self.t0 + 6, expected_round_end=5, round_end=6)
        self.assertFalse(stale_boundary)
        self.assertEqual(self.cursor_row(), (4, 6))
        # 当前调用者按新状态继续；未回退旧进度，后续轮次照常完成。
        final = self.reconcile(limit=2, now=self.t0 + 7)
        self.assertEqual((final["scanned"], final["recorded"], final["queued"]), (2, 2, 2))
        self.assertEqual(self.cursor_row(), (0, 0))
        self.assertEqual(len(self.work_rows("SELECT event_id FROM memory_jobs")), 6)

    def test_legacy_cursor_table_without_round_end_is_migrated_preserving_progress(self):
        self.memory(enabled=True)
        turns = [self.add_turn() for _ in range(5)]
        with worklog.open_work(self.f.path, write=True) as log:
            log.execute("DROP TABLE memory_reconcile_cursor")
            log.execute("""CREATE TABLE memory_reconcile_cursor(
                id INTEGER PRIMARY KEY CHECK(id=1),
                cursor_turn_id INTEGER NOT NULL DEFAULT 0,
                updated_ms INTEGER NOT NULL DEFAULT 0)""")
            log.execute("INSERT INTO memory_reconcile_cursor(id,cursor_turn_id,updated_ms) VALUES(1,2,?)",
                        (self.t0,))
        self.assertEqual(self.cursor_columns(), {"id", "cursor_turn_id", "updated_ms"})
        world_tables = {row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        world_changes = self.world.total_changes
        result = self.reconcile(limit=2)
        self.assertEqual((result["scanned"], result["recorded"], result["queued"]), (2, 2, 2))
        self.assertIn("round_end_turn_id", self.cursor_columns())
        self.assertEqual(self.cursor_row(), (4, 5))
        self.assertEqual({row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")},
                         {turns[2]["id"], turns[3]["id"]})
        self.assertEqual({row[0] for row in self.world.execute("SELECT name FROM sqlite_master WHERE type='table'")},
                         world_tables)
        self.assertEqual(self.world.total_changes, world_changes)
        # 旧进度保留：后续两批完成本轮并回扫旧页，不丢 1、2 号轮次。
        rest = [self.reconcile(limit=2) for _ in range(2)]
        self.assertEqual([(r["scanned"], r["recorded"], r["queued"]) for r in rest], [(1, 1, 1), (2, 2, 2)])
        self.assertEqual({row["turn_id"] for row in self.work_rows("SELECT turn_id FROM memory_jobs")},
                         {turn["id"] for turn in turns})

if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
