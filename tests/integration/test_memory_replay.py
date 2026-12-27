"""R0 tests exercise the evaluator, without requiring baseline retrieval to succeed."""
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools/eval"))
import memory_replay as r


class ReplayTests(unittest.TestCase):
    def test_long_chapter_keeps_answer_when_name_repeats(self):
        sentence = "青禾临走前把铜钥匙藏在桥洞第三块青砖下。"
        question = "《河灯》里青禾离开前把铜钥匙藏在哪儿？"
        for count in (20, 200, 2000):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp, \
                    closing(r.connect(Path(tmp) / "world.db")) as world, \
                    closing(r.connect(Path(tmp) / "index.db")) as index:
                padding = "".join(
                    f"第{i}日，青禾沿长街走到渡口，远处的船帆渐渐消失。她收起竹筐，看着满江的灯火。\n"
                    for i in range(count)
                )
                body = padding + sentence + "\n" + padding
                mapping = r.seed(world, index, [
                    dict(id="river", by="《河灯》第十章", kind="chapter", group="A", body=body)
                ])
                for rewrite in (None, "铜钥匙"):
                    _, items, notes = r.retrieve(world, index, mapping, "A", question, rewrite)
                    self.assertFalse(notes.get("channel_error"))
                    self.assertTrue(any(sentence in text for _, text in items), rewrite)
                    self.assertTrue(all(len(text) < 200 for _, text in items))

    def test_replay_boundaries(self):
        report = r.replay()
        for row in report["cases"]:
            self.assertFalse(row["candidate_violations"], row)
            self.assertFalse(row["packet_violations"], row)
            if row["case_id"] in ("R08", "R09"):
                self.assertFalse(row["missing"], row)

    def test_message_and_chapter_text_are_checked_against_world(self):
        raw = "夜班车？！  你说的是\nDeepSeek V4.1 吗？"
        chapter = "桥洞里的灯亮了。"
        with tempfile.TemporaryDirectory() as tmp, closing(r.connect(Path(tmp)/"world.db")) as world, \
                closing(r.connect(Path(tmp)/"index.db")) as index:
            mapping = r.seed(world, index, [
                dict(id="m", by="小舟", kind="message", group="A", t=1, body=raw),
                dict(id="c", by="《河灯》第十章", kind="chapter", group="A", body=chapter)])
            _, items, _ = r.retrieve(world, index, mapping, "A", "夜班车", None, before_ms=2000)
            self.assertIn("小舟：" + raw, dict(items)["m"])
            _, items, _ = r.retrieve(world, index, mapping, "A", "桥洞", None)
            self.assertIn("【章节原文节选】", dict(items)["c"])
            world.execute("UPDATE chapters SET content='其他正文', chapter_summary=?", (chapter,))
            _, items, _ = r.retrieve(world, index, mapping, "A", "桥洞", None)
            self.assertNotIn("【章节原文节选】", dict(items)["c"])

    def test_same_flash_plans_with_and_without_selection(self):
        import model_replay as m
        import json
        data = r.load_cases()
        for tag in ("a", "b", "c", "d"):
            file = Path(m.__file__).parent / "fixtures" / f"flash-{tag}.json"
            plans = json.loads(file.read_text(encoding="utf8"))
            before = list(m.replay(data, plans, select=False))
            after = list(m.replay(data, plans))
            for old, new in zip(before, after, strict=True):
                self.assertEqual(old["candidates"], new["candidates"])
                self.assertFalse(new["candidate_violations"] or new["packet_violations"])
                self.assertFalse(any(g not in old["missing"] for g in new["missing"]))
                if new["case_id"] == "R03":
                    self.assertEqual(new["missing"], [])
                    if tag in ("b", "c", "d"):
                        self.assertEqual(set(new["selected"]), {"rival", "hill"})
                if new["case_id"] == "R11":
                    self.assertNotIn("missing_verbatim", new["reasons"])
            self.assertLess(sum(bool(c["forbidden"]) for c in after),
                            sum(bool(c["forbidden"]) for c in before))

    def test_order_audit_reports_counts_without_chat_or_identifiers(self):
        import check_timeline as audit
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "world.db"
            with closing(r.connect(path)) as world, closing(r.connect(Path(tmp)/"index.db")) as index:
                r.seed(world, index, [])
                world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)"
                              " VALUES(2,'test','robot','测试机器人',1,?,?)", (r.STAMP, r.STAMP))
                world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)"
                              " VALUES(2,10,'active',1,?)", (r.STAMP,))
                for i in range(203):
                    world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at,quote_uid)"
                                  " VALUES(?,10,'小桥',?,?,?,?)", (f"fixture-{i}", "长" * 2100 if i==140 else "保密正文",
                                                                 i+1, r.STAMP, "fixture-0" if i==202 else ""))
                world.commit()
            result = audit.measure(path, samples=1)
            self.assertEqual(result["windows"],3)
            self.assertEqual(result["lines"],450)
            self.assertEqual(result["long"],3)
            self.assertEqual(result["extra_quotes"],3)
            for private in ("小桥","保密正文","fixture-","测试机器人"):
                self.assertNotIn(private,json.dumps(result,ensure_ascii=False))
            with self.assertRaises(ValueError):
                audit.measure(path, samples=1, account=2, room=20)

    def test_diagnosis_tracks_each_required_group(self):
        from model_replay import missing_stage
        group = ["a", "b"]
        for args, expected in (
            ((False, [], [], []), "no_lookup"),
            ((True, [], [], []), "empty_recall"),
            ((True, ["x"], ["x"], []), "retrieval_miss"),
            ((True, ["a"], [], []), "selection_drop"),
            ((True, ["b"], ["b"], []), "compiler_drop"),
            ((True, ["b"], ["b"], ["b"]), "incomplete_excerpt"),
        ):
            self.assertEqual(missing_stage(group, *args), expected)

    def test_adversarial_snapshot(self):
        data = r.load_cases()
        sources = {s["id"]: s for s in data["sources"]}
        case = next(c for c in data["cases"] if c["id"] == "R16")
        sources["trigger"] = dict(group="A", t=9, body=case["question"])
        sources["elsewhere"] = dict(group="B", t=8, body=sources["sat"]["body"])
        ids = ["sat", "trigger", "sun", "cancel", "elsewhere"]
        items = [(key, sources[key]["body"]) for key in ids]
        row = r.score(case, sources, ids, items, {})
        self.assertEqual(row["packet_violations"], dict(trigger="same_time", sun="same_time",
                                                      cancel="future", elsewhere="cross_group"))
        self.assertEqual(row["selected"], ids)
        self.assertEqual(row["status"], "fail")
        candidate_only = r.score(case, sources, ids, items[:1], {})
        self.assertFalse(candidate_only["packet_violations"])
        self.assertEqual(candidate_only["status"], "fail")
        self.assertEqual(r.score(case, sources, ids[:1], items[:1], {})["status"], "pass")

    def test_no_false_pass(self):
        data = r.load_cases()
        sources = {s["id"]: s for s in data["sources"]}
        cases = {c["id"]: c for c in data["cases"]}
        for key in ("R04", "R05", "R06", "R14", "R15"):
            self.assertNotEqual(r.score(cases[key], sources, [], [], {})["status"], "pass")
        row = r.score(cases["R03"], sources, ["hill", "rival"],
                      [("hill", sources["hill"]["body"]), ("rival", "标题")], {})
        self.assertEqual(row["missing"], [["rival"]])
        body = sources["busmsg"]["body"]
        for text, status in ((r.normalize(body), "fail"), (body, "pass")):
            row = r.score(cases["R11"], sources, ["busmsg"], [("busmsg", text)], {})
            self.assertEqual(row["status"], status)
        self.assertEqual(r.score(cases["R08"], sources, ["cancel"], [], {})["candidate_violations"],
                         {"cancel": "future"})
        self.assertFalse(r.violations(["cancel"], sources, cases["R09"]))

    def test_end_to_end(self):
        a, b = r.replay(), r.replay()
        for result in (a, b):
            for row in result["cases"]:
                row.pop("elapsed_ms")
                self.assertNotIn("engine_error", row["reasons"])
                self.assertNotIn("private", row["candidates"])
        self.assertEqual(a, b)
        self.assertEqual(len(a["cases"]), 34)
        for strategy in a["summary"].values():
            self.assertEqual(strategy["groups"], 13)
            self.assertGreater(strategy["covered"], 0)
        self.assertEqual(len(a["curation"]), 8)
        self.assertTrue(all(row["isolation_ok"] for row in a["curation"]))
        self.assertEqual([row["case_id"] for row in a["curation"] if row["denied"]], ["G06"])
        self.assertTrue(a["T0"]["ok"])
        self.assertEqual(a["T0"]["unmatched"], ["u1"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.errors) + len(result.failures)
    print(f"{result.testsRun-failed} passed, {failed} failed")
    sys.exit(bool(failed))
