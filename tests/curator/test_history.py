"""Scoped, cursor-paged local search does not open model responses or scan raw messages."""

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import sample, launch, service, REQ, SCOPE, refused


def seed(m):
    old = launch(m, dict(REQ, mode="range", task="手工 #1"))
    with m.log.open(write=True) as conn:
        for i in range(67):
            conn.execute(
                """INSERT INTO jobs(id,bucket,status,lease,created_at,spec,result)
                SELECT ?,bucket,'completed',lease,created_at,
                json_set(spec,'$.task',?,'$.object_title',?,'$.mode',?),result
                FROM jobs WHERE id=?""",
                (
                    f"test-{i}",
                    f"查找条目 {i}",
                    "指引100%_ABC" if i == 1 else "",
                    "catalog" if i % 2 else "range",
                    old["id"],
                ),
            )
        conn.execute(
            """INSERT INTO jobs(id,bucket,status,lease,created_at,spec,result)
             SELECT 'elsewhere','scope2',status,lease,created_at,json_set(spec,'$.task','隐私'),result
             FROM jobs WHERE id=?""",
            (old["id"],),
        )
    return old


class HistoryTests(unittest.TestCase):
    def test_stable_pagination_under_new_insert_and_scope_cursor(self):
        with sample() as (cfg, w):
            m = service(cfg)
            old = seed(m)

            def page(**kw):
                return m.request("history", dict(SCOPE, **kw))

            one = page(limit=25)
            self.assertEqual(len(one["runs"]), 25)
            launch(m, dict(REQ, mode="range", task="插入新任务"))
            two = page(limit=25, before=one["next"])
            three = page(limit=25, before=two["next"])
            self.assertEqual(three["next"], "")
            ids = [r["id"] for p in [one, two, three] for r in p["runs"]]
            self.assertEqual(len(ids), 68)
            self.assertEqual(len(set(ids)), 68)
            self.assertEqual(ids[-1], old["id"])
            self.assertNotIn("elsewhere", ids)
            refused(lambda: page(before="elsewhere"), 404)
            self.assertEqual(page(query="隐私")["runs"], [])
            self.assertEqual(page(query="%_abc")["runs"][0]["id"], "test-1")
            self.assertEqual(page(query="手工 #1")["runs"][0]["id"], old["id"])
            self.assertFalse(page(filter="knowledge", query="手工")["runs"])
            self.assertTrue(page(query=REQ["start"])["runs"])
            self.assertEqual(m.llm.calls, 2)

    def test_lease_expiry_and_recovery_filters(self):
        with sample() as (cfg, w):
            m = service(cfg)
            seed(m)
            with m.log.open(write=True) as conn:
                conn.execute(
                    "UPDATE jobs SET status='running',lease=1,result=json_set(result,'$._resume',json('{}')) WHERE id='test-8'"
                )
                conn.execute(
                    "UPDATE jobs SET result=json_set(result,'$.classes',json('[{}]')) WHERE id='test-12'"
                )
                conn.execute(
                    "UPDATE jobs SET status='cancelled',result=json_set(result,'$._resume',json('{}'),'$.continued_by','other') WHERE id='test-13'"
                )

            def filtered(name):
                return m.request("history", dict(SCOPE, filter=name))["runs"]

            self.assertEqual([r["id"] for r in filtered("recover")], ["test-8"])
            self.assertEqual([r["id"] for r in filtered("suggestions")], ["test-12"])
            self.assertEqual(len(filtered("broken")), 2)
            self.assertFalse(filtered("active"))
            self.assertNotIn("events", filtered("recover")[0])
            for args in (
                dict(filter=[]),
                dict(filter="unknown"),
                dict(query=None),
                dict(query="a" * 121),
                dict(limit=51),
                dict(limit=True),
                dict(before=1),
            ):
                refused(lambda: m.request("history", dict(SCOPE, **args)))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
