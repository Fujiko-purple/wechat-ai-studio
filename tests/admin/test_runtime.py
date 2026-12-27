"""Local process log, transport and integration. Only synthetic data in these tests."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sys
import threading
import unittest
from unittest.mock import patch

from test_admin_app import _fixture
from test_ops import _fixture as ops_fixture, _sha
from test_studio import fixture

sys.path.extend(
    str(Path(__file__).parents[1] / kind) for kind in ("curator", "pipeline")
)
from test_turn import _fresh_world, _run, FakeCall
from test_manual import FIND, DONE, sample, scripted, manual, REQ

from wxbot_studio.core import events
from wxbot_studio.admin import data_ops
from wxbot_studio.admin.routers.runtime import stream_frames, _cursor
from wxbot_studio.storage import db
from wxbot_studio.llm.types import ProviderUnavailable


class RuntimeTest(unittest.TestCase):
    def test_sequence_resume_missing_and_restart(self):
        log = events.RuntimeLog(capacity=4)
        for i in range(9):
            log.write("巡检", str(i))
        tail = log.read(limit=2)
        self.assertEqual([8, 9], [r["seq"] for r in tail["items"]])
        self.assertFalse(log.read(_cursor(tail["cursor"]))["items"])
        part = log.read((log.instance, 3), limit=2)
        self.assertTrue(part["more"])
        self.assertEqual(2, part["missed"])
        self.assertEqual([6, 7], [r["seq"] for r in part["items"]])
        self.assertTrue(log.read((log.instance, 99))["reset"])
        self.assertTrue(events.RuntimeLog().read(_cursor(tail["cursor"]))["reset"])

    def test_concurrent_nonblocking_and_scoped(self):
        a, b = events.RuntimeLog(), events.RuntimeLog()

        def emit():
            for _ in range(90):
                events.emit("试验", "独立")

        with events.bind(a, account=1):
            with events.bind(b, account=2):
                other = events.worker(emit)
            threads = [
                threading.Thread(target=events.worker(emit, room=i + 1))
                for i in range(6)
            ]
        threads.append(threading.Thread(target=other))
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        rows = a.read(limit=2000)["items"]
        self.assertEqual(list(range(1, 541)), [r["seq"] for r in rows])
        self.assertEqual(set(range(1, 7)), {r["room"] for r in rows})
        self.assertTrue(all(r["account"] == 1 for r in rows))
        self.assertTrue(all(r["account"] == 2 for r in b.read()["items"]))
        events.emit("试验", "未绑定")
        self.assertEqual(b.read()["count"], 90)

    def test_redact_bound_and_drop_untrusted_fields(self):
        with patch.dict("os.environ", STUDIO_EVAL_KEY="nonstandard-hidden-test"):
            log = events.RuntimeLog()
        with events.bind(log, run="bad/url", account=True):
            events.emit(
                "模型",
                "nonstandard-hidden-test <think>not-public</think>\n" + "z" * 600,
                metrics={
                    "口令": "Bearer xyz23456",
                    "model": "nonstandard-hidden-test",
                    "API_KEY": "never",
                    "body": {"x": "not-public"},
                    "输入 tok": 0,
                },
            )
        row = log.read()["items"][0]
        for s in ("nonstandard", "not-public", "xyz23456", "never", "bad/url"):
            self.assertNotIn(s, str(row))
        self.assertEqual("0", row["metrics"]["输入 tok"])
        self.assertNotIn("account", row)
        self.assertNotIn("\n", row["message"])
        self.assertLessEqual(len(row["message"]), 360)

    def test_access_and_no_feedback_from_tail(self):
        _, _, _, client, base = _fixture()
        self.addCleanup(client.close)
        self.assertIn("runtime.js", client.get("/logs").text)
        self.assertIn("activity.js", client.get("/logs/history").text)
        self.assertIn("/logs/history", client.get("/usage").text)
        a = client.get("/api/logs")
        self.assertIn("no-store", a.headers["cache-control"])
        self.assertEqual(a.json(), client.get("/api/logs").json())
        self.assertEqual(403, client.post("/api/logs/check", json={}).status_code)
        self.assertEqual(
            403,
            client.get("/api/logs/stream", headers={"origin": base + "0"}).status_code,
        )
        self.assertEqual(
            400, client.get("/api/logs/stream?after=arbitrary").status_code
        )
        self.assertEqual(
            400,
            client.get(
                "/api/logs/stream", headers={"last-event-id": "bogus"}
            ).status_code,
        )
        self.assertEqual(
            403,
            client.get("/api/logs", headers={"host": "untrusted.invalid"}).status_code,
        )
        _, _, _, locked, _ = _fixture(token="private-locked-value")
        self.addCleanup(locked.close)
        for path in ("/api/logs", "/api/logs/stream"):
            self.assertEqual(401, locked.get(path).status_code)

    def test_stream_delivery_resume_heartbeat_and_disconnect(self):
        class Client:
            closed = False

            async def is_disconnected(self):
                return self.closed

        async def collect():
            client = Client()
            log = events.RuntimeLog()
            feed = stream_frames(client, log, None, interval=0, ping=0)
            self.assertTrue((await anext(feed)).startswith("retry: "))
            first = await anext(feed)
            cursor = first.splitlines()[0][4:]
            log.write("巡检", "已完成")
            item = await anext(feed)
            self.assertEqual(1, json.loads(item.splitlines()[1][6:])["items"][0]["seq"])
            self.assertIn("event: heartbeat", await anext(feed))
            client.closed = True
            self.assertIsNone(await anext(feed, None))
            log.write("巡检", "另一次")
            client.closed = False
            feed = stream_frames(client, log, _cursor(cursor), interval=0)
            await anext(feed)
            batch = json.loads((await anext(feed)).splitlines()[1][6:])
            self.assertEqual([1, 2], [r["seq"] for r in batch["items"]])
            await feed.aclose()

        asyncio.run(collect())

    def test_live_subscriber_does_not_pin_foreground_server(self):
        class Client:
            async def is_disconnected(self):
                return False

        async def closing():
            exiting = False
            feed = stream_frames(
                Client(),
                events.RuntimeLog(),
                None,
                interval=0,
                stopping=lambda: exiting,
            )
            await anext(feed)
            await anext(feed)
            exiting = True
            self.assertIsNone(await anext(feed, None))

        asyncio.run(closing())

    def test_inspection_is_real_and_never_writes_the_index(self):
        temp, cfg, _, client, base = ops_fixture()
        self.addCleanup(client.close)
        paths = [temp / "index.db", temp / "world.db"]
        # The shared ops fixture deliberately bypasses the chunk indexer and seeds one dead letter.
        with closing(db.connect(paths[0])) as target:
            target.execute("INSERT INTO fts_chunks(fts_chunks) VALUES('rebuild')")
        before = list(map(_sha, paths))
        token = re.search(
            'name="csrf-token" content="([^"]+)"', client.get("/logs").text
        )[1]
        auth = {"origin": base, "x-csrf-token": token}
        r = client.post("/api/logs/check", headers=auth, json={})
        self.assertTrue(r.json()["ok"], r.text)
        self.assertEqual(3, r.json()["verified_fts"])
        self.assertEqual(1, r.json()["warning_count"])
        self.assertEqual(before, list(map(_sha, paths)))
        events_ = client.get("/api/logs").json()["items"]
        self.assertIn("副本就绪", str(events_))
        self.assertEqual("3", events_[-1]["metrics"]["全文比对"])
        self.assertEqual(3, data_ops.checks(cfg)["verified_fts"])
        with client.app.state.inspection_lock:
            self.assertEqual(
                409, client.post("/api/logs/check", headers=auth, json={}).status_code
            )
        with patch.object(data_ops, "MAX_CHECK_COPY", 1):
            ch = data_ops.checks(cfg, copy_fts=True)
            self.assertTrue(ch["ok"])
            self.assertGreater(ch["warning_count"], 0)
            self.assertEqual(ch["verified_fts"], 0)
        self.assertEqual(before, list(map(_sha, paths)))

    def test_index_drift_surfaces_from_the_copy(self):
        temp, cfg, _, client, _ = ops_fixture()
        self.addCleanup(client.close)
        idx = temp / "index.db"
        with closing(db.connect(idx)) as conn:
            conn.execute("INSERT INTO fts_chunks(fts_chunks) VALUES('delete-all')")
        before = _sha(idx)
        result = data_ops.checks(cfg, copy_fts=True)
        self.assertFalse(result["ok"])
        self.assertIn("fts_chunks", str(result["checks"][2]["errors"]))
        self.assertEqual(before, _sha(idx))

    def test_slow_reader_and_reconnected_session(self):
        log = events.RuntimeLog()
        for i in range(2400):
            log.write("模型", "运行中", metrics={"次数": i})
        next_id = (log.instance, 300)
        got = []
        missed = 0
        while True:
            part = log.read(next_id, limit=97)
            got.extend(row["seq"] for row in part["items"])
            missed += part["missed"]
            if not part["more"]:
                break
            next_id = _cursor(part["cursor"])
        self.assertEqual(100, missed)
        self.assertEqual(list(range(401, 2401)), got)
        self.assertEqual(200, len(log.read()["items"]))

    def test_bad_observer_does_not_interrupt_pipeline(self):
        log = events.RuntimeLog()
        w, scope = _fresh_world()
        self.addCleanup(w.close)
        with (
            patch.object(log, "write", side_effect=ValueError("unavailable")),
            events.bind(log),
        ):
            result = _run(w, scope)
            self.assertEqual("replied", result.status)

    def test_local_experiment_exposes_counts_only(self):
        _, client, post = fixture()
        self.addCleanup(client.close)
        reply = post("experiment", text="纸飞机记录", compare_views=True)
        self.assertEqual(200, reply.status_code)
        rows = client.get("/api/logs").json()["items"]
        self.assertNotIn("纸飞机记录", str(rows))
        steps = [r for r in rows if r.get("account") == 3 and r.get("room") == 2]
        self.assertEqual(
            ["检索实验", "检索", "编排", "检索实验"], [r["source"] for r in steps]
        )
        self.assertEqual(1, len({r["operation"] for r in steps}))
        self.assertEqual(200, post("experiment", text="第一个月").status_code)
        recent = client.get("/api/logs").json()["items"][-1]
        self.assertNotEqual(steps[-1]["operation"], recent["operation"])
        self.assertEqual(str(len(reply.json()["cards"])), steps[2]["metrics"]["候选"])

    def test_a_real_thread_reports_both_tool_and_model_boundaries(self):
        with sample() as (cfg, w):
            log = events.RuntimeLog()
            threads = []

            def spawn(fn):
                t = threading.Thread(target=fn)
                t.start()
                threads.append(t)

            m = manual.Manual(cfg, spawn=spawn, llm=scripted(FIND, DONE))
            with events.bind(log):
                token = m.request("preview", REQ)["token"]
                uid = m.request("start", dict(REQ, token=token, consent=True))["id"]
            threads[0].join(20)
            self.assertFalse(threads[0].is_alive())
            rows = log.read()["items"]
            self.assertTrue(all(r["run"] == uid for r in rows))
            self.assertNotIn("蓝灯", str(rows))
            tools = [
                r
                for r in rows
                if r["source"] == "管家工具" and r["metrics"].get("工具") == "find"
            ]
            self.assertEqual(len(tools), 2)
            self.assertGreater(tools[0]["step"], 0)
            self.assertEqual(tools[0]["step"], tools[1]["step"])
            detail = m.request(
                "event", {"id": uid, "account": 2, "room": 3, "seq": tools[0]["step"]}
            )
            self.assertEqual("find", detail["event"]["tool"])
            self.assertEqual(
                str(len(detail["output"]["found"])), tools[1]["metrics"]["结果条数"]
            )
            self.assertIn("等待返回", tools[0]["message"])
            self.assertIn("耗时", tools[1]["metrics"])
            self.assertIn("合计 tok", str(rows))
            self.assertEqual("本次整理完成", rows[-1]["message"])

    def test_group_turn_is_correlated_and_excludes_messages(self):
        w, scope = _fresh_world()
        self.addCleanup(w.close)
        log = events.RuntimeLog()
        fake = FakeCall(reply_text="private-message")
        with events.bind(log):
            trace = _run(
                w, scope, call=fake, persist_trace=True, persona="private-persona"
            ).trace
            events.emit("管理员", "测试")
        group = log.read()["items"][:-1]
        self.assertNotIn("private-", str(group))
        self.assertEqual(2, sum(r["message"] == "模型已返回" for r in group))
        self.assertTrue(
            all(
                r["trace"] == trace.trace_id and r["room"] == scope["group"]
                for r in group
            )
        )
        self.assertEqual("已保存", group[-1]["metrics"]["追踪"])
        self.assertNotIn("trace", log.read()["items"][-1])
        with events.bind(log):
            _run(
                w,
                scope,
                call=FakeCall(reply_error=ProviderUnavailable("private-error")),
            )
        self.assertEqual("ERROR", log.read()["items"][-1]["level"])
        self.assertNotIn("private-", str(log.read()))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
