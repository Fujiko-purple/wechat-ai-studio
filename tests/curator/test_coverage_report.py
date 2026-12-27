"""Receipt coverage is independent of dates checked manually and of the language model."""

from pathlib import Path
from datetime import datetime
import json
import re
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import sample, launch, service, REQ, SCOPE, DONE, refused
from test_session import interrupt
from wxbot_studio.admin.app import create_app
from fastapi.testclient import TestClient


def ms(iso):
    return int(
        datetime.fromisoformat(iso)
        .replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        .timestamp()
        * 1000
    )


def add(w, uid, stamp, content="归档记录"):
    w.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,ts_ms,content,created_at) VALUES(?,3,?,?,'2026-12-10')",
        (uid, stamp, content),
    )


def cov(m):
    row = m.request("coverage", SCOPE)
    assert row["partial"] + row["changed"] + row["new"] == row["pending"]
    assert row["complete"] + row["pending"] == row["total"]
    assert row["pieces"] >= row["done_pieces"]
    assert sum(d["total"] for d in row["days"]) == row["total"]
    return row


class Tests(unittest.TestCase):
    def test_before_first_launch_is_readonly_and_excludes_foreign_content(self):
        with sample() as (cfg, w):
            m = service(cfg)
            prior = w.total_changes
            self.assertFalse(m.log.path.exists())
            r = cov(m)
            self.assertFalse(m.log.path.exists())
            self.assertEqual(w.total_changes, prior)
            self.assertEqual(m.llm.calls, 0)
            self.assertEqual((r["since"], r["total"], r["complete"]), ("", 4, 0))
            payload = json.dumps(r, ensure_ascii=False)
            for marker in (
                "蓝灯",
                "origin_uid",
                "m1",
                "uid",
                "绝不能",
                "sender",
                "stamp",
                "content",
            ):
                self.assertNotIn(marker, payload)
            refused(lambda: m.request("coverage", dict(SCOPE, room=4)), 403)
            self.assertEqual(cov(m)["new"], 4)

    def test_midnight_cutoff_review_and_global_counts_never_mix(self):
        with sample() as (cfg, w):
            add(w, "older", ms("2026-12-07T23:59:59"))
            add(w, "midnight", ms("2026-12-09T00:00:00"))
            add(w, "next", ms("2026-12-10T00:00:00"))
            add(w, "future", ms("2040-01-01T00:00:00"))
            m = service(cfg)
            before = cov(m)
            self.assertEqual(before["total"], 7)
            self.assertEqual(
                [d["day"] for d in before["days"]],
                ["2026-12-10", "2026-12-09", "2026-12-08", "2026-12-07"],
            )
            launch(m, dict(REQ, mode="range", start="2026-12-07", end="2026-12-10"))
            launch(m, dict(REQ, model="local"))
            self.assertEqual(cov(m)["complete"], 0)
            launch(m)
            row = cov(m)
            self.assertEqual(
                (row["before_origin"], row["complete"], row["pending"]), (1, 4, 2)
            )
            self.assertEqual(row["earliest_pending"], ms("2026-12-09"))
            self.assertEqual(row["since"], "2026-12-08")
            launch(m, dict(REQ, start="", end="2026-12-10"))
            self.assertEqual(cov(m)["pending"], 0)

    def test_changes_and_late_receipts_reopen_but_no_inference_for_timestamp_ties(self):
        with sample() as (cfg, w):
            m = service(cfg)
            launch(m)
            add(w, "later-added", 1796691599999)
            add(w, "same-time", 1796691600000)
            w.execute("UPDATE messages SET quote_uid='later-added' WHERE msg_uid='m1'")
            w.execute("UPDATE messages SET sender_name='修订身份' WHERE msg_uid='m2'")
            row = cov(m)
            self.assertEqual(
                (row["pending"], row["new"], row["changed"], row["earlier"]),
                (4, 2, 2, 1),
            )
            self.assertEqual(row["earliest_pending"], 1796691599999)
            job = launch(m)
            self.assertEqual(job["processed"], 4)
            self.assertEqual(cov(m)["pending"], 0)
            self.assertEqual(cov(m)["done_pieces"], 6)
            w.execute("DELETE FROM messages WHERE msg_uid='m2'")
            self.assertEqual(cov(m)["complete"], 5)

    def test_long_post_advances_by_parts_even_without_one_completed_message(self):
        with sample() as (cfg, w):
            w.execute(
                "UPDATE messages SET content=? WHERE msg_uid='m1'", ("甲" * 25000,)
            )
            m = service(cfg)
            launch(m)
            p = m.request("preview", REQ)
            self.assertEqual(p["selected_parts"], 1)
            self.assertEqual(p["batch_plan"][0]["split"], [dict(part=1, total=3)])
            self.assertNotIn("甲", str(p["batch_plan"]))
            j = launch(m)
            self.assertEqual((j["processed"], j["processed_parts"]), (0, 1))
            row = cov(m)
            self.assertEqual(
                (row["total"], row["pieces"], row["done_pieces"], row["partial"]),
                (4, 6, 3, 1),
            )
            w.execute(
                "UPDATE messages SET content=? WHERE msg_uid='m1'", ("乙" * 25000,)
            )
            self.assertEqual(
                (cov(m)["changed"], cov(m)["partial"], cov(m)["done_pieces"]), (1, 0, 2)
            )
            self.assertEqual(
                m.request("preview", REQ)["batch_plan"][0]["split"][0]["part"], 1
            )
            j = launch(m, dict(REQ, batches=4))
            self.assertEqual((j["processed_parts"], j["processed"]), (4, 2))
            self.assertEqual(cov(m)["done_pieces"], 6)

    def test_failed_inflight_batch_is_not_counted_or_repeated(self):
        with sample() as (cfg, w):
            for n in range(81):
                add(w, "new-" + str(n), 1796691600000 + n)
            m = service(cfg, DONE, interrupt)
            request = dict(REQ, batches=3)
            stamp = m.request("preview", request)["token"]
            first = m.request("start", dict(request, token=stamp, consent=True))
            self.assertEqual(
                m.request("start", dict(request, token=stamp, consent=True)), first
            )
            r = cov(m)
            self.assertEqual((r["complete"], r["pending"]), (40, 45))
            self.assertEqual(launch(m, request)["processed"], 45)
            self.assertEqual(cov(m)["complete"], 85)

    def test_api_rechecks_scope_and_csrf(self):
        with sample() as (cfg, w):
            cfg.raw.update(admin={"host": "127.0.0.1", "port": 8898})
            with TestClient(
                create_app(cfg), base_url="http://127.0.0.1:8898"
            ) as client:
                page = client.get("/govern")
                self.assertIn("govern-coverage.js", page.text)
                token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
                headers = {"origin": "http://127.0.0.1:8898", "x-csrf-token": token}
                self.assertEqual(
                    client.post("/api/govern/coverage", json=SCOPE).status_code, 403
                )
                data = client.post("/api/govern/coverage", json=SCOPE, headers=headers)
                self.assertEqual(data.status_code, 200, data.text[:100])
                self.assertEqual(data.json()["total"], 4)
                w.execute("UPDATE groups SET enabled=0 WHERE scope_id=3")
                self.assertEqual(
                    client.post(
                        "/api/govern/coverage", json=SCOPE, headers=headers
                    ).status_code,
                    403,
                )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
