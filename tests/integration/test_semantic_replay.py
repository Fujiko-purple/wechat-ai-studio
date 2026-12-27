"""Only frozen synthetic requests. No network, real database, model key or reply."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "eval"))
import semantic_replay as replay
from wxbot_studio.curator import semantic_trial as sem
from wxbot_studio.search.candidate import RecallCandidate
from wxbot_studio.ontology.scope_policy import ScopeSet


def snapshot(which):
    file = replay.FIXTURE.parent / "fixtures" / f"semantic-{which}-b.json"
    return json.loads(file.read_text(encoding="utf8"))


class Tests(unittest.TestCase):
    def test_replay_both_plans_with_input_binding_and_unresolved_cases(self):
        for which, frozen_score in [
            ("hints", (25, 27, 6, 0, 0, 25)),
            ("plain", (26, 27, 5, 2, 3, 23)),
        ]:
            blob = snapshot(which)
            self.assertEqual(blob["model"], replay.MODEL)
            rows = []
            for name in replay.SETS:
                once, saved = replay.recorded(blob["runs"][name])
                rows += list(replay.run(name, once, blob["variant"]))
                self.assertIsNone(next(saved, None))
            self.assertEqual(len(rows), 26)
            for row in rows:
                for test in row["variants"].values():
                    self.assertFalse(
                        test["packet_violations"] or test["candidate_violations"]
                    )
            old, new = [
                [r["variants"][k] for r in rows] for k in ("lexical", "review+topics")
            ]
            groups = lambda batch: sum(v["groups"] - len(v["missing"]) for v in batch)
            bad = lambda batch: sum(bool(v["forbidden"]) for v in batch)
            invalid = sum(c["action"] == "invalid" for r in rows for c in r["checks"])
            self.assertEqual(
                (
                    groups(old),
                    groups(new),
                    bad(old),
                    bad(new),
                    invalid,
                    sum(not x["reasons"] for x in new),
                ),
                frozen_score,
            )
            by_id = {r["id"]: r for r in rows}
            # V04 needs a dynamic topic and a separate evidence pass, V15 already had the result.
            self.assertEqual(by_id["V04"]["variants"]["review"]["selected"], [])
            self.assertEqual(
                by_id["V04"]["variants"]["review+topics"]["selected"], ["s12"]
            )
            self.assertEqual(
                by_id["V15"]["variants"]["review+topics"]["selected"], ["s01"]
            )
            self.assertTrue(by_id["H10"]["variants"]["review+topics"]["reasons"])
            self.assertEqual(by_id["H10"]["variants"]["review+topics"]["selected"], [])
            self.assertEqual(by_id["V16"]["checks"], [])
            for row in rows:
                if any(v["action"] == "invalid" for v in row["checks"]):
                    self.assertEqual(
                        row["variants"]["lexical"]["selected"],
                        row["variants"]["review"]["selected"],
                    )

    def test_incremental_refresh_never_reuses_changed_input(self):
        calls = []
        def actual(messages):
            calls.append(messages)
            return {"content":"test provider"}
        original=[dict(role="user",content="固定合成试验")]
        different=[dict(role="user",content="候选有变")]
        stamp=replay.digest(json.dumps(original,ensure_ascii=False,sort_keys=True))
        saved=[dict(input=stamp,action="skip",picks=[],views=[],tokens=11)]
        once, counts = replay.refresh_matching(saved, actual)
        self.assertEqual(once(different)["content"],"test provider")
        self.assertEqual(once(original)["usage"]["total_tokens"],11)
        self.assertEqual(counts,dict(fresh=1,reused=1))
        self.assertEqual(calls,[different])
        with self.assertRaisesRegex(ValueError,"inputs differ"):
            replay.recorded(saved)[0](different)

    def test_scope_time_sensitive_fields_and_size_before_review(self):
        group = ScopeSet(1, 2, 3)

        def attempt(rows):
            return sem.request("谁", "", rows, [], group, 100)

        msg = RecallCandidate(
            channel="fts",
            identity="msg:private-key",
            msg_uid="secret-id",
            scope_id=3,
            title="甲",
            snippet="刚改了开始时间",
            provenance={"ts_ms": 99, "snippet_source": "messages.content"},
        )
        payload = str(attempt([msg]))
        self.assertIn("刚改了开始时间", payload)
        self.assertNotIn("private-key", payload)
        self.assertNotIn("secret-id", payload)
        for updates in [
            dict(scope_id=1),
            dict(scope_id=5),
            dict(provenance={"ts_ms": 100}),
            dict(provenance={}),
            dict(provenance={"ts_ms": 120}),
            dict(snippet="Bearer fakeKEY604616"),
        ]:
            with self.assertRaises(ValueError):
                attempt([msg.model_copy(update=updates)])
        with self.assertRaises(ValueError):
            attempt([msg] * (sem.MAX_MATERIALS + 1))

    def test_results_require_real_numbered_choices_and_no_added_text(self):
        good = {
            "action": "use",
            "picks": [{"id": 1, "reason": "correction"}],
            "views": [],
        }
        decode = lambda o: sem.parse(json.dumps(o), 1, 2)
        self.assertEqual(decode(good).picks, ((1, "correction"),))
        for override in [
            dict(foo="approved"),
            dict(views=[2]),
            dict(action="skip"),
            dict(picks=[]),
            dict(picks=good["picks"] * 2),
            dict(picks=[dict(id=1, reason="explain", body="text")]),
            dict(picks=[dict(id=True, reason="direct")]),
            dict(picks=[dict(id=2, reason="direct")]),
            dict(action="gap", picks=[], views=[1, 1]),
            dict(action="gap", picks=[], views=[3]),
            dict(action="gap", picks=[], views=["1"]),
            dict(action="gap", picks=[], views=[True]),
        ]:
            with self.assertRaises(ValueError):
                decode(dict(good, **override))
        with self.assertRaises(ValueError):
            sem.parse('{"action":"gap","picks":[],"views":[],"views":[1]}', 0, 1)
        frozen, _ = replay.recorded(snapshot("hints")["runs"]["original"])
        with self.assertRaises(ValueError):
            frozen([{"role": "user", "content": "stale"}])

    def test_missing_unavailable_and_archived_topics(self):
        with replay.sample() as (w, ix, scope, defs, data, mapping):
            for entry in defs:
                entry["archived"] = True
            self.assertFalse(sem.available_views(defs))
            with self.assertRaises(ValueError):
                sem.supplement(w, ix, scope, 40000, defs[:1], [])
            self.assertFalse(sem.supplement(w, ix, scope, 40000, [], []))


if __name__ == "__main__":
    result = unittest.main(exit=False)
    bad = len(result.result.failures) + len(result.result.errors)
    print(f"{result.result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
