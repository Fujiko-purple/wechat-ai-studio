"""Opt-in calendar on an explicitly constructed temporary group. No network."""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import json
import os
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import sample, service
from member_day import DAY, seed, LINES, STAMP, SCOPE
from wxbot_studio.admin.data_daily import dispatch
from wxbot_studio.admin.data_studio import StudioError
from wxbot_studio.runtime import daily, calendar_service
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.storage import worklog

AT = "03:15"
EMPTY = dict(items=[])


def when(c, stamp):
    return int(datetime.fromisoformat(stamp).replace(tzinfo=c.tz).timestamp() * 1000)


@contextmanager
def fixture(*actions):
    with sample() as (cfg, w):
        req = seed(w)
        s = service(cfg, *actions)
        mgr = calendar_service.Calendar(cfg, None)
        now = [when(s, "2026-12-09T02:00")]

        def api(action, body=None):
            return dispatch(
                s, mgr, action, SCOPE if body is None else body, clock=lambda: now[0]
            )

        def enroll(**kw):
            body = {
                **SCOPE,
                "at": AT,
                "members": [req["member"]],
                "calls": 6,
                "revision": 0,
                **kw,
            }
            p = api("preview", body)
            api("enable", dict(body, ticket=p["ticket"], confirm=True))
            return daily.schedules(s.world_path)[0]

        try:
            yield w, s, req, api, enroll, now
        finally:
            mgr.close()


class Daily(unittest.TestCase):
    def test_disabled_and_previews_are_inert(self):
        with fixture() as (w, s, req, api, enroll, now):
            state = api("status")
            self.assertFalse(state["enabled"])
            self.assertEqual(len(state["people"]), 2)
            body = dict(SCOPE, revision=0, members=[req["member"]], at=AT, calls=4)
            p = api("preview", body)
            self.assertEqual(p["first"], DAY)
            self.assertEqual(p["budget"], dict(calls=12, seconds=120, total_seconds=600,
                                                tokens=None, total_tokens=None))
            self.assertNotIn("synthetic-account", str(p))
            args = dict(body, ticket=p["ticket"], confirm=True)
            for kw in (
                dict(calls=6),
                dict(at="03:14"),
                dict(confirm=False),
                dict(revision=3),
                dict(members=[True]),
                dict(provider="other"),
                dict(members=[req["member"]] * 2),
            ):
                with self.assertRaises((Problem, worklog.Conflict, StudioError)):
                    api("enable", {**args, **kw})
            self.assertEqual(daily.schedules(s.world_path), [])
            self.assertFalse(s.log.path.exists())
            self.assertEqual(s.llm.calls, 0)

    def test_new_schedule_confirms_its_own_limits_and_counts_tokens_without_a_ceiling(self):
        with fixture() as (w, s, req, api, enroll, now):
            plan = enroll()
            now[0] = when(s, "2026-12-09T04:00")
            config = plan["config"]
            changed = dict(config, budget=dict(config["budget"], seconds=360))
            with self.assertRaises(Problem):
                daily.tick(s, dict(plan, config=changed), clock=lambda: now[0])
            self.assertEqual(s.llm.calls, 0)
            self.assertFalse(api("status")["history"])

            def costly(_):
                return dict(content=json.dumps(EMPTY), usage=dict(total_tokens=250_000))

            with (
                patch.object(s, "llm", costly),
                patch.object(daily.native_tools, "limits") as probe,
                patch.dict(daily.manifest.BUDGETS["standard"], calls=1, tokens=500, total_tokens=500),
            ):
                daily.tick(s, plan, clock=lambda: now[0])
                probe.assert_not_called()
            row = api("status")["history"][0]
            self.assertEqual(row["state"], "completed", row)
            detail = s.request("detail", dict(SCOPE, id=row["job"]))
            self.assertEqual(detail["usage"]["tokens"], 250_000)
            self.assertIsNone(detail["budget"]["total_tokens"])
            self.assertEqual(detail["budget"]["calls"], 2)
            self.assertEqual(config["budget"]["calls"], 12)

    def test_old_authorization_still_runs_but_keeps_original_token_limits(self):
        with fixture() as (w, s, req, api, enroll, now):
            scope = daily.manifest.authorize(w, SCOPE["account"], SCOPE["room"])
            bucket = daily.workspace.binding(w, scope)
            members = [req["member"]]
            # Recreate the original saved proof independently of the current enrollment code.
            stat = s.world_path.stat()
            target = daily.Binding.select(w, scope.account_scope_id, scope.group_scope_id)
            proof = worklog.digest([
                "member-calendar-1", stat.st_dev, stat.st_ino, target.signature,
                str(s.tz), daily.MODEL, "member-day-1",
                [daily.manifest.member_actors(w, scope)[req["member"]]], "",
            ])
            old = dict(at=AT, members=members, first=DAY, calls=6, proof=proof)
            daily.save(s, scope, bucket, 0, now[0], old)
            plan = daily.schedules(s.world_path)[0]
            self.assertNotIn("budget", plan["config"])
            self.assertFalse(api("status")["issue"])
            self.assertEqual(api("status")["plan"]["budget"]["tokens"], 100_000)
            now[0] = when(s, "2026-12-09T04:00")

            def costly(_):
                return dict(content=json.dumps(EMPTY), usage=dict(total_tokens=100_001))

            with patch.object(s, "llm", costly):
                daily.tick(s, plan, clock=lambda: now[0])
            row = api("status")["history"][0]
            self.assertEqual((row["state"], row["calls"]), ("failed", 1))
            detail = s.request("detail", dict(SCOPE, id=row["job"]))
            self.assertEqual(detail["budget"]["tokens"], 100_000)
            self.assertEqual(detail["budget"]["total_tokens"], 240_000)
            self.assertFalse(detail["finished_batches"])

    def test_gateway_capacity_is_probed_only_once_for_multiple_due_members(self):
        with (
            fixture() as (w, s, req, api, enroll, now),
            patch.dict(os.environ, STUDIO_EVAL_KEY="synthetic-testing-only"),
            patch.object(s, "llm", None),
            patch.object(daily.native_tools, "limits", return_value=dict(window=64_000, output=8192)) as probe,
            patch.object(daily.summary.httpx, "Client") as client,
        ):
            ids = [person["member"] for person in api("status")["people"]]
            plan = enroll(members=ids)
            daily.tick(s, plan, clock=lambda: now[0])
            probe.assert_not_called()
            post = client.return_value.__enter__.return_value.post
            response = post.return_value
            response.status_code = 200
            response.json.return_value = dict(
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(EMPTY)))],
                usage=dict(total_tokens=10),
            )
            now[0] = when(s, "2026-12-09T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            daily.tick(s, plan, clock=lambda: now[0])
            rows = api("status")["history"]
            self.assertEqual([row["state"] for row in rows], ["completed", "completed"])
            probe.assert_called_once_with(s.cfg)
            self.assertEqual([c.kwargs["json"]["max_tokens"] for c in post.call_args_list], [8192, 8192])
            for row in rows:
                detail = s.request("detail", dict(SCOPE, id=row["job"]))
                self.assertEqual(detail["budget"]["window"], 64_000)
                self.assertEqual(detail["budget"]["output"], 8192)

    def test_once_per_person_day_keeps_curator_progress_and_world_untouched(self):
        first = LINES[3]

        def extract(messages):
            self.assertIn(first, str(messages))
            for key in (
                "同名者",
                "绝不能发给模型",
                "synthetic-account",
                "上次的记录",
                "明天的电影",
            ):
                self.assertNotIn(key, str(messages))
            return dict(
                items=[dict(ref="m4", quote=first, summary="只交了第一章的草稿")]
            )

        with fixture(extract, dict(labels=["仍有效"])) as (w, s, req, api, enroll, now):
            before = w.execute("PRAGMA data_version").fetchone()[0]
            plan = enroll()
            daily.tick(s, plan, clock=lambda: now[0])
            self.assertEqual(s.llm.calls, 0)
            now[0] = when(s, "2026-12-09T03:15")
            for _ in range(3):
                daily.tick(s, plan, clock=lambda: now[0])
            runs = api("status")["history"]
            self.assertEqual(len(runs), 1)
            self.assertEqual(
                (s.llm.calls, runs[0]["state"], runs[0]["count"]), (2, "completed", 6)
            )
            details = s.request("detail", dict(SCOPE, id=runs[0]["job"]))
            self.assertEqual(details["daily"]["items"][0]["quote"], first)
            self.assertEqual(s.log.receipts(plan["bucket"]), set())
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], before)
            self.assertEqual(
                w.execute("SELECT count(*) FROM proposals").fetchone()[0], 0
            )
            restarted = service(s.cfg)
            daily.tick(
                restarted, daily.schedules(s.world_path)[0], clock=lambda: now[0]
            )
            self.assertEqual(restarted.llm.calls, 0)

    def test_shared_budget_cannot_be_replenished_by_reenrollment(self):
        with fixture(EMPTY) as (w, s, req, api, enroll, now):
            ids = [r["member"] for r in api("status")["people"]]
            plan = enroll(members=ids, calls=2)
            now[0] = when(s, "2026-12-09T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            state = api("status")
            self.assertEqual(s.llm.calls, 1)
            self.assertCountEqual(
                [r["state"] for r in state["history"]], ["completed", "budget"]
            )
            nxt = enroll(members=ids, calls=8, at="04:30", revision=1)
            now[0] = when(s, "2026-12-09T05:10")
            daily.tick(s, nxt, clock=lambda: now[0])
            self.assertEqual(s.llm.calls, 1)

    def test_busy_curator_defers_and_manual_work_does_not_run_twice(self):
        with fixture(EMPTY) as (w, s, req, api, enroll, now):
            plan = enroll()
            now[0] = when(s, "2026-12-09T04:00")
            callbacks = []
            s.spawn = callbacks.append
            ref = s.request("preview", req)
            job = s.request("start", dict(req, token=ref["token"], consent=True))
            self.assertEqual(len(callbacks), 1)
            daily.tick(s, plan, clock=lambda: now[0])
            self.assertEqual(api("status")["history"], [])
            callbacks.pop()()
            daily.tick(s, plan, clock=lambda: now[0])
            row = api("status")["history"][0]
            self.assertEqual(
                (row["state"], row["job"], s.llm.calls), ("existing", job["id"], 1)
            )

    def test_pause_fences_a_running_call_does_not_commit_a_draft(self):
        def disable(_):
            api("pause", dict(SCOPE, revision=1, confirm=True))
            return dict(items=[dict(ref="m4", quote=LINES[3], summary="草稿")])

        with fixture(disable) as (w, s, req, api, enroll, now):
            plan = enroll()
            now[0] = when(s, "2026-12-09T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            state = api("status")
            self.assertFalse(state["enabled"])
            self.assertEqual(state["history"][0]["state"], "cancelled")
            self.assertEqual(s.llm.calls, 1)
            self.assertEqual(daily.schedules(s.world_path), [])
            self.assertEqual(s.log.receipts(plan["bucket"]), set())

    def test_enrolling_after_time_never_backfills_old_days(self):
        with fixture(EMPTY) as (w, s, req, api, enroll, now):
            now[0] = when(s, "2026-12-09T03:15:01")
            plan = enroll()
            self.assertEqual(plan["config"]["first"], "2026-12-09")
            daily.tick(s, plan, clock=lambda: now[0])
            now[0] = when(s, "2026-12-12T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            runs = api("status")["history"]
            self.assertEqual(len(runs), 1)
            self.assertEqual(
                (runs[0]["day"], runs[0]["state"]), ("2026-12-11", "empty")
            )
            self.assertEqual(s.llm.calls, 0)

    def test_revoked_identity_missing_key_and_changed_rule_cannot_trigger(self):
        with fixture() as (w, s, req, api, enroll, now):
            plan = enroll()
            now[0] = when(s, "2026-12-09T04:00")
            with (
                patch.dict(os.environ, {"STUDIO_EVAL_KEY": ""}),
                patch.object(s, "llm", None),
            ):
                daily.tick(s, plan, clock=lambda: now[0])
            self.assertFalse(api("status")["history"])
            owner = worklog.identity(w, 2)
            from wxbot_studio.pipeline import preferences

            worklog.save(
                s.world_path,
                owner,
                0,
                "activate",
                dict(preferences.DEFAULTS, member_guidance="只保留已完成的项目。"),
                "base",
            )
            self.assertTrue(api("status")["issue"])
            with self.assertRaises(Problem):
                daily.tick(s, plan, clock=lambda: now[0])
            w.execute("UPDATE group_members SET active=0")
            self.assertEqual(api("status")["people"], [])
            with self.assertRaises(Problem):
                daily.tick(s, plan, clock=lambda: now[0])
            self.assertEqual(s.llm.calls, 0)

    def test_unarchived_source_line_blocks_partial_day(self):
        with fixture(EMPTY) as (w, s, req, api, enroll, now):
            path = s.world_path.parent / "feed.db"
            conn = sqlite3.connect(path, isolation_level=None)
            try:
                conn.execute("""CREATE TABLE messages(group_id, uid, ts, sender, speaker, content,
                                is_own, created_at, request_id)""")
                group = w.execute(
                    "SELECT wx_group_id FROM groups WHERE scope_id=3"
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        group,
                        "missing",
                        STAMP // 1000,
                        "other",
                        "同名者",
                        "更正",
                        0,
                        STAMP // 1000,
                        "",
                    ),
                )
            finally:
                conn.close()
            s.cfg.raw["v3"] = dict(db_path=str(path))
            plan = enroll()
            now[0] = when(s, "2026-12-09T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            state = api("status")
            self.assertEqual(state["pending"], 1)
            self.assertFalse(state["history"])
            self.assertEqual(s.llm.calls, 0)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
