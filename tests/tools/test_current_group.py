"""Disposable current-group replay. Fixtures have no real gateway, account, or sender."""

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import sys
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools" / "eval"),
    str(ROOT / "tools"),
    str(ROOT / "tests" / "curator"),
]
import current_group as trial
from governance import sample
from wxbot_studio.llm.types import (
    CompletionResult,
    CompletionRequest,
    Usage,
    ProviderSpec,
)
from wxbot_studio.storage import db
from build_text_index import build

TS = 1796691600
DAY = datetime.fromtimestamp(TS, ZoneInfo("Asia/Shanghai")).date()


@contextmanager
def sources(*, wrong_actor=False):
    with sample() as (cfg, w):
        path = cfg.base_dir / "archive.db"
        text = Path(build(cfg.base_dir)["candidate"])
        cfg.raw["v3"] = {"db_path": str(path)}
        with closing(db.connect(path)) as archive:
            archive.execute("""CREATE TABLE messages(group_id TEXT,uid TEXT,ts INTEGER,sender TEXT,
                 speaker TEXT,content TEXT,is_own INTEGER,created_at INTEGER,request_id TEXT)""")
            archive.executemany(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,'')",
                [
                    ("g3", "x0", TS, "someone", "昵称", "同秒到达", 0, TS),
                    (
                        "g3",
                        "x1",
                        TS + 1,
                        "someone",
                        "昵称",
                        "@机器人 这是什么？",
                        0,
                        TS,
                    ),
                    (
                        "g3",
                        "x2",
                        TS + 2,
                        "wrong" if wrong_actor else "wxid_bot",
                        "机器人",
                        "以后才有的回答",
                        1,
                        TS,
                    ),
                    ("g4", "x3", TS + 1, "else", "另一位", "外群私有内容", 0, TS),
                ],
            )
        yield cfg, w, text, path


def request(text="测试"):
    return CompletionRequest(
        messages=(dict(role="user", content=text),),
        spec=ProviderSpec(
            "test",
            trial.MODEL,
            4000,
            500,
            base_url=trial.ENDPOINT,
            api_key_env="STUDIO_EVAL_KEY",
        ),
    )


class Tests(unittest.TestCase):
    def test_replays_same_second_and_ignores_later_and_other_group(self):
        with sources() as (cfg, w, text, path):

            def hashes():
                return [
                    hashlib.sha256(p.read_bytes()).digest()
                    for p in (path, text, cfg.path("paths.world_db"))
                ]

            before = hashes()
            with trial.snapshot(cfg, 2, 3, DAY, text_copy=text) as shot:
                temp = shot.cfg.path("paths.world_db")
                self.assertNotEqual(temp.parent, cfg.base_dir)
                self.assertEqual(shot.stats["in_day"], 3)
                self.assertEqual(shot.stats["triggered"], 1)
                self.assertEqual(shot.stats["own"], 1)
                self.assertFalse(shot.cfg.get("bot.send_enabled"))
                self.assertTrue(shot.cfg.get("bot.shadow_mode"))
                self.assertEqual(len(trial.triggers(shot.rows, shot.aliases)), 1)
                with closing(db.connect(temp, readonly=True)) as replica:
                    self.assertEqual(
                        replica.execute("SELECT count(*) FROM messages").fetchone()[0],
                        8,
                    )
                    self.assertFalse(
                        replica.execute(
                            "SELECT 1 FROM messages WHERE content='外群私有内容'"
                        ).fetchone()
                    )
                self.assertEqual(hashes(), before)
            self.assertFalse(temp.parent.exists())
            self.assertEqual(hashes(), before)

    def test_explicit_local_cutoff_keeps_later_answer_out(self):
        with sources() as (cfg, w, text, path):
            stop = datetime.fromtimestamp(TS + 2, ZoneInfo("Asia/Shanghai")).time()
            with trial.snapshot(cfg, 2, 3, DAY, text_copy=text, before=stop) as shot:
                self.assertEqual(shot.stats["own"], 0)
                self.assertEqual(len(shot.rows), 2)
                self.assertLess(max(r["ts_ms"] for r in shot.rows), (TS + 2) * 1000)

    def test_late_sync_not_used_in_cutoff_replay(self):
        with sources() as (cfg, w, text, path):
            with closing(db.connect(path)) as archive:
                archive.execute(
                    "UPDATE messages SET created_at=? WHERE uid='x1'", (TS + 65,)
                )
            stop = datetime.fromtimestamp(TS + 55, ZoneInfo("Asia/Shanghai")).time()
            with trial.snapshot(cfg, 2, 3, DAY, text_copy=text, before=stop) as shot:
                self.assertEqual(shot.stats["in_day"], 2)
                self.assertEqual(shot.stats["triggered"], 0)

    def test_bad_owner_stops_without_model(self):
        with sources(wrong_actor=True) as (cfg, w, text, path):
            with (
                self.assertRaises(trial.Refused),
                trial.snapshot(cfg, 2, 3, DAY, text_copy=text),
            ):
                self.fail("unexpected ready snapshot")

    def test_gateway_pin_and_revocation_rechecked_before_each_call(self):
        with (
            sources() as (cfg, w, text, path),
            trial.snapshot(cfg, 2, 3, DAY, text_copy=text) as shot,
        ):
            seen = []
            client = SimpleNamespace(complete=lambda r: seen.append(r.messages))
            gate = trial.Loopback(client, shot, cfg)
            req = request("wxid_person 1234@chatroom http://example.invalid/")
            gate.complete(req)
            self.assertFalse(
                any(
                    term in str(seen)
                    for term in ("person", "chatroom", "example.invalid")
                )
            )
            for bad in (
                replace(req, purpose="embed"),
                replace(req, images=({"url": "x"},)),
                replace(req, spec=replace(req.spec, base_url="https://else.invalid")),
                replace(req, spec=replace(req.spec, model_id="other")),
                replace(req, extra={"tools": []}),
            ):
                with self.assertRaises(trial.Refused):
                    gate.complete(bad)
            w.execute("UPDATE groups SET enabled=0 WHERE scope_id=3")
            with self.assertRaises(trial.manifest.Problem):
                gate.complete(req)
            self.assertEqual(len(seen), 1)

    def test_turn_order_and_no_persistence(self):
        with (
            sources() as (cfg, w, text, path),
            trial.snapshot(cfg, 2, 3, DAY, text_copy=text) as shot,
        ):

            def answer(req):
                self.assertNotIn("以后才有的回答", str(req.messages))
                self.assertNotIn("外群私有内容", str(req.messages))
                if req.purpose == "router":
                    msg = json.dumps({"intent": "chat", "needs": [], "need_web": False})
                else:
                    msg = "这是一次测试。"
                return CompletionResult(msg, Usage(total_tokens=20), req.spec)

            proxy = trial.Loopback(SimpleNamespace(complete=answer), shot, cfg)
            result = list(trial.replay(shot, proxy, 1))[0]
            self.assertEqual(result["calls"], ["router", "reply"])
            self.assertEqual((result["timeline"], result["expected"]), (5, 5))
            self.assertTrue(result["ordered"])
            self.assertEqual(result["sent"], 0)
            self.assertNotIn("这是一次测试", str(result))
            self.assertFalse(
                trial.workspace.Journal(shot.cfg.path("paths.world_db")).path.exists()
            )

    def test_governance_works_only_in_temp_journal(self):
        with (
            sources() as (cfg, w, text, path),
            trial.snapshot(cfg, 2, 3, DAY, text_copy=text) as shot,
        ):

            def answer(req):
                self.assertEqual(req.purpose, "curator")
                self.assertNotIn("外群私有内容", str(req.messages))
                return CompletionResult(
                    '{"done":true,"summary":"无更新"}', Usage(total_tokens=5), req.spec
                )

            proxy = trial.Loopback(SimpleNamespace(complete=answer), shot, cfg)
            result = list(trial.govern(shot, proxy, DAY))[0]
            self.assertEqual((result["status"], result["processed"]), ("completed", 7))
            self.assertFalse(
                trial.workspace.Journal(cfg.path("paths.world_db")).path.exists()
            )
            self.assertTrue(
                trial.workspace.Journal(shot.cfg.path("paths.world_db")).path.exists()
            )
            self.assertEqual(
                w.execute("SELECT count(*) FROM proposals").fetchone()[0], 0
            )

    def test_explicit_live_required_and_no_live_by_accident(self):
        args = ["--account", "2", "--room", "3", "--day", str(DAY)]
        with (
            patch.object(trial, "snapshot", side_effect=AssertionError),
            patch("sys.stderr"),
        ):
            for combo in (
                ["--turns", "1"],
                ["--govern"],
                ["--live"],
                ["--configured-gateway"],
            ):
                with self.assertRaises(SystemExit):
                    trial.main(args + combo)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
