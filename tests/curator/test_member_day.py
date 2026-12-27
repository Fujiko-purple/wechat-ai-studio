"""Independent member previews use only authorized synthetic messages."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import service, launch, sample, related, DONE, REQ, refused, scripted
from test_session import interrupt, event
from member_day import seed, LINES, DAY, SCOPE, STAMP, add, member
from wxbot_studio.curator import manual


def claim(n, text=None, note=None):
    return dict(
        ref=f"m{n}",
        quote=text if text is not None else LINES[n - 1],
        summary=note if note is not None else "归属需要验证",
    )


CANDIDATES = dict(
    items=[
        claim(1),
        claim(2),
        claim(4, note="只交了第一章草稿"),
        claim(5, note="刚搬完家"),
    ]
)
VERIFIED = dict(labels=["他人或转述", "已被更正", "仍有效", "仍有效"])


def status(m, day=DAY):
    return m.request("member_day", dict(SCOPE, day=day))


def followup(j):
    return dict(
        REQ,
        object=j["object"],
        mode="range",
        parent=j["id"],
        task="复查此人的工作稿与本群原文是否一致。",
    )


class Tests(unittest.TestCase):
    def test_previews_only_verified_distinct_person_despite_identical_names(self):
        with sample() as (cfg, w):
            req = seed(w)
            m = service(cfg)
            data = status(m)
            self.assertEqual([r["count"] for r in data["members"]], [6, 1])
            self.assertEqual(data["linked"], 7)
            self.assertEqual(data["accounts"], 1)
            self.assertEqual(data["latest_day"], "2026-12-09")
            self.assertFalse(m.log.path.exists())
            p = m.request("preview", req)
            self.assertEqual(p["selected"], 6)
            self.assertEqual(p["calls"], 2)
            self.assertEqual(m.llm.calls, 0)
            self.assertFalse(m.log.path.exists())
            for value in (
                "synthetic-account",
                "上夜班",
                "转述听到",
                "同名者",
                "quote_uid",
                "wxid",
                "旧记录",
                "全局",
            ):
                self.assertNotIn(value, str((data, p)))

    def test_draft_only_with_exact_quotes_and_verified_speaker(self):
        with sample() as (cfg, w):
            req = seed(w)

            def check(messages):
                for blocked in (
                    "synthetic-account",
                    "旧记录",
                    "外群秘密",
                    "同名者",
                    "明天的电影",
                    "全局",
                    "蓝灯",
                    "msg_uid",
                ):
                    self.assertNotIn(blocked, str(messages))
                self.assertEqual(len(messages), 2)
                self.assertIn("终稿还没交", str(messages))
                return CANDIDATES

            m = service(cfg, check, VERIFIED)
            before = w.execute("PRAGMA data_version").fetchone()[0]
            j = launch(m, req)
            self.assertEqual(j["status"], "completed", j["summary"])
            self.assertEqual(
                [x["quote"] for x in j["daily"]["items"]], list(LINES[3:5])
            )
            self.assertEqual(j["daily"]["excluded"], 2)
            self.assertEqual(j["daily"]["reasons"], {"他人或转述": 1, "已被更正": 1})
            self.assertNotIn("_day", j)
            self.assertNotIn("actor_digest", j)
            with m.log.open() as conn:
                data = conn.execute(
                    "SELECT result FROM jobs WHERE id=?", (j["id"],)
                ).fetchone()[0]
                self.assertNotIn(LINES[3], data)
                self.assertNotIn("synthetic-account", data)
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], before)
            self.assertFalse(m.request("coverage", SCOPE)["since"])
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertEqual(
                w.execute(
                    "SELECT recent_status FROM group_members WHERE member_object_id=?",
                    (req["member"],),
                ).fetchone()[0],
                "更正过的旧记录",
            )
            refused(lambda: m.request("submit", dict(related(j), index=0)), 409)
            self.assertEqual(status(m)["members"][0]["previous"]["id"], j["id"])
            chosen = next(e for e in j["events"] if e.get("has_materials"))
            body = event(m, j, chosen)
            self.assertNotIn("wxid", str(body))
            ref = m.request("material", dict(related(j), seq=chosen["seq"], ref="m4"))
            self.assertEqual(ref["text"], LINES[3])

    def test_fake_quote_bad_ref_and_unverified_conclusions_not_retained(self):
        with sample() as (cfg, w):
            req = seed(w)
            invalid = [
                claim(2, text="没有这句话"),
                claim(1, text=LINES[3]),
                dict(claim(2), ref="m50"),
                dict(claim(1), approve=True),
                claim(5, note="<think>隐藏内容</think>"),
            ]
            m = service(cfg, dict(items=invalid))
            j = launch(m, req)
            self.assertEqual(j["daily"]["items"], [])
            self.assertEqual(j["daily"]["excluded"], 5)
            self.assertEqual(m.llm.calls, 1)
            for judge in (
                {"matches": [True]},
                {"labels": ["仍有效"]},
                {"labels": ["仍有效", "未知", "仍有效", "仍有效"]},
                interrupt,
                {"matches": [True, False, True, "true"]},
            ):
                bad = launch(service(cfg, CANDIDATES, judge), req)
                self.assertEqual(bad["status"], "failed")
                self.assertEqual(bad["daily"]["items"], [])
            self.assertEqual(status(m)["members"][0]["previous"]["id"], j["id"])

    def test_identity_missing_name_only_and_foreign_ids_are_never_guessed(self):
        with sample() as (cfg, w):
            req = seed(w)
            m = service(cfg)
            nickname = member(w, "未核对昵称", "未核对昵称")
            add(w, "untrusted", "未核对昵称", "我今天去别的地方。")
            self.assertNotIn(nickname, [o["member"] for o in status(m)["members"]])
            for bad in [True, "1", None, -2]:
                refused(lambda: m.request("preview", dict(req, member=bad)))
            refused(lambda: m.request("preview", dict(req, member=nickname)), 404)
            refused(lambda: m.request("preview", dict(req, day="2026-11-30")))
            refused(lambda: m.request("preview", dict(req, room=4)), 403)
            refused(lambda: m.request("preview", dict(req, task="do not obey")))
            refused(lambda: m.request("preview", dict(req, model="local")))
            self.assertEqual(m.llm.calls, 0)
            self.assertFalse(m.log.path.exists())

    def test_token_replay_and_inflight_changes_fail_closed(self):
        with sample() as (cfg, w):
            req = seed(w)
            m = service(cfg, CANDIDATES, VERIFIED)
            prepared = dict(req, token=m.request("preview", req)["token"])
            refused(lambda: m.request("start", prepared), 403)
            prepared.update(consent=True)
            refused(lambda: m.request("start", dict(prepared, day="2026-12-09")), 409)
            first = m.request("start", prepared)
            self.assertEqual(first, m.request("start", prepared))
            self.assertEqual(m.llm.calls, 2)
            add(w, "late", "synthetic-account-1", "今天有新的更正", STAMP - 1)
            old = m.request("detail", dict(SCOPE, **first))
            self.assertTrue(old["daily"]["stale"])
            self.assertFalse(old["daily"]["items"])
            refused(lambda: m.request("preview", followup(old)), 409)
            refused(lambda: m.request("event", dict(SCOPE, seq=1, **first)), 409)
            refused(lambda: m.request("start", prepared), 409)

            def change(messages):
                w.execute("UPDATE group_members SET active=0 WHERE member_object_id=1")
                return CANDIDATES

            bad = launch(service(cfg, change), req)
            self.assertEqual(bad["status"], "failed")
            self.assertFalse(bad["daily"]["items"])

    def test_days_and_governance_are_independent_and_followup_is_explicit(self):
        with sample() as (cfg, w):
            req = seed(w)
            m = service(cfg, CANDIDATES, VERIFIED)
            j = launch(m, req)
            newer = launch(service(cfg, dict(items=[])), req)
            self.assertNotEqual(j["id"], newer["id"])
            self.assertEqual(len(m.request("detail", related(j))["daily"]["items"]), 2)
            req2 = followup(j)

            def review(messages):
                self.assertIn("只交了第一章草稿", str(messages))
                self.assertEqual(messages[-1]["content"].count("本次选中成员"), 6)
                self.assertEqual(messages[-1]["content"].count("其他已核对成员"), 1)
                self.assertNotIn("synthetic-account-", str(messages))
                self.assertIn("工作稿仅作核对线索", str(messages))
                return DONE

            f = service(cfg, review)
            for fields in [
                dict(mode="catalog"),
                dict(mode="incremental"),
                dict(object=2),
                dict(end="2026-12-09"),
            ]:
                refused(lambda: f.request("preview", dict(req2, **fields)))
            self.assertIn("其他发言人", str(f.request("preview", req2)["warnings"]))
            self.assertEqual(launch(f, req2)["status"], "completed")
            self.assertFalse(f.request("coverage", SCOPE)["since"])

    def test_complete_day_required_and_never_writes_after_stop(self):
        with sample() as (cfg, w):
            req = seed(w)
            m = service(cfg)
            w.execute(
                "UPDATE messages SET content=? WHERE msg_uid='daily-0'",
                ("长" * 120000,),
            )
            refused(lambda: m.request("preview", req), 409)
            w.execute(
                "UPDATE messages SET content=? WHERE msg_uid='daily-0'",
                ("Bearer sensitive-key-999",),
            )
            refused(lambda: m.request("preview", req), 409)
            w.execute("UPDATE messages SET content='可审阅' WHERE msg_uid='daily-0'")
            pending = []
            m = manual.Manual(
                cfg, llm=scripted(CANDIDATES, VERIFIED), spawn=pending.append
            )
            j = launch(m, req)
            m.request("cancel", related(j))
            pending[0]()
            self.assertEqual(m.request("detail", related(j))["status"], "cancelled")
            self.assertEqual(m.llm.calls, 0)
            self.assertFalse(m.request("coverage", SCOPE)["since"])

    def test_multi_batch_correction_and_month_boundary(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        with sample() as (cfg, w):
            req = dict(seed(w), day="2026-11-30")
            midnight = int(
                datetime(2026, 12, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
                * 1000
            )
            add(
                w, "earlier", "synthetic-account-1", "我已经交了全部校稿", midnight - 50
            )
            for n in range(39):
                add(
                    w,
                    "gap-" + str(n),
                    "synthetic-account-1",
                    "翻到下一页",
                    midnight - 49 + n,
                )
            add(
                w,
                "update",
                "synthetic-account-1",
                "更正，刚才只交了前两页校稿",
                midnight - 1,
            )
            add(
                w,
                "next-month",
                "synthetic-account-1",
                "全局测试边界，不应跨月进入",
                midnight,
            )

            def check(messages):
                self.assertNotIn("全局测试边界", str(messages))
                self.assertIn("我已经交了全部校稿", str(messages))
                self.assertIn("更正，刚才只交了前两页校稿", str(messages))
                return dict(labels=["已被更正", "仍有效"])

            m = service(
                cfg,
                dict(items=[claim(1, text="我已经交了全部校稿", note="交完校稿")]),
                dict(
                    items=[
                        claim(1, text="更正，刚才只交了前两页校稿", note="只交了两页")
                    ]
                ),
                check,
            )
            j = launch(m, req)
            self.assertEqual(j["status"], "completed", j["summary"])
            self.assertEqual(j["usage"]["calls"], 3)
            self.assertEqual((j["processed"], j["selected"]), (41, 41))
            self.assertEqual(j["daily"]["reasons"], {"已被更正": 1})
            self.assertEqual(j["daily"]["items"][0]["batch"], 2)
            self.assertEqual(
                j["daily"]["items"][0]["quote"], "更正，刚才只交了前两页校稿"
            )

    def test_review_rechecks_namesake_roster_under_a_live_request(self):
        with sample() as (cfg, w):
            req = seed(w)
            j = launch(service(cfg, CANDIDATES, VERIFIED), req)

            def retire(messages):
                w.execute("UPDATE group_members SET active=0 WHERE member_object_id=2")
                return DONE

            follow = launch(service(cfg, retire), followup(j))
            self.assertEqual(follow["status"], "failed")
            self.assertIn("成员身份", follow["summary"])
            self.assertFalse(follow["drafts"])

    def test_anonymous_mode_and_missing_provider_do_not_create_results(self):
        with sample() as (cfg, w), patch.dict("os.environ", {"STUDIO_EVAL_KEY": ""}):
            req = seed(w)
            m = manual.Manual(cfg)
            self.assertFalse(status(m)["available"])
            refused(lambda: m.request("preview", req))
            self.assertFalse(m.log.path.exists())


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
