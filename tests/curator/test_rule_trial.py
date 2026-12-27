"""试分只比较可见对象和原规则，不把手选结果当作泛化成绩。"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sys
import tempfile
import traceback
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_views import fixture, ROOM
from wxbot_studio.curator import rule_trial, views
from wxbot_studio.curator.charter import escape_delimiters
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator.workspace import dumps
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db


def denied(fn):
    try:
        fn()
    except Problem as exc:
        return str(exc)
    raise AssertionError("应当拒绝不可信的输入")


def test_matches_actual_view_and_shows_both_errors_without_extra_scan():
    with fixture() as (w, scope, ids):
        rule = {"any": ["游戏"], "none": ["公开测试"]}
        inv = Inventory(w, scope)
        sample = dict(match=rule, should_include=[ids["game"], ids["book"]], should_exclude=[ids["old"]])
        before = w.total_changes
        with patch.object(views, "_catalogue", wraps=views._catalogue) as scan:
            result = rule_trial.call(inv, sample, set(inv.rows))
            assert scan.call_count == 1
        assert result["total"] == len(views.members(w, scope, {"name": "演示", "match": rule})) == 2
        assert result["stats"]["missed"] == result["stats"]["false_hits"] == 1
        assert result["stats"]["checked"] == 3 and result["stats"]["passed"] == 1
        assert result["tests"][0]["actual"] is False and result["tests"][2]["passed"] is False
        assert {r["id"] for r in result["matched"]} == {ids["book"], ids["old"]}
        assert [r["id"] for r in result["excluded"]] == [ids["game"]]
        assert "排除词" in result["excluded"][0]["reason"]
        assert w.total_changes == before and not w.in_transaction


def test_manual_overrides_never_earn_generalization_credit():
    with fixture() as (w, scope, ids):
        inv = Inventory(w, scope)
        rule = {"any": ["已废弃"], "include": [ids["game"]], "exclude": [ids["old"]]}
        sample = dict(match=rule, should_include=[ids["game"]], should_exclude=[ids["old"]])
        data = rule_trial.call(inv, sample, set(inv.rows))
        assert data["stats"]["manual"] == 2 and data["stats"]["checked"] == data["stats"]["passed"] == 0
        assert data["stats"]["rule_missed"] == data["stats"]["rule_false_hits"] == 1
        assert [r["actual"] for r in data["tests"]] == [True, False]
        assert [r["rule_match"] for r in data["tests"]] == [False, True]
        assert all(r["manual"] and r["passed"] is None for r in data["tests"])
        assert "不计分" in data["summary"] and "0/0" not in data["summary"]
        manual = rule_trial.call(inv, dict(sample, match={"include": [ids["game"]]}), set(inv.rows))
        assert manual["total"] == 1 and manual["stats"]["checked"] == 0
        assert all(r["rule_match"] is None for r in manual["tests"])


def test_excluded_only_relevant_rows_and_diverse_match_examples():
    with fixture() as (w, scope, ids):
        for i in range(6):
            repo.create_object(
                w, "entity", ROOM, {"canonical_name": f"详情{i}", "entity_type": "合作项目", "domain": "游戏"}
            )
        other = repo.create_object(w, "meme", ROOM, {"term": "开船", "meaning": "游戏测试口令"})
        inv = Inventory(w, scope)
        result = rule_trial.call(inv, dict(match={"any": ["游戏"]}), set())
        assert not result["excluded"]
        assert result["total"] > len(result["matched"]) == 4
        assert other in {r["id"] for r in result["matched"]}
        assert set(result["stats"]["kinds"]) == {"entity", "meme", "work"}
        result = rule_trial.call(inv, dict(match={"all": ["游戏", "测试"], "kinds": ["meme"]}), set())
        assert result["total"] == 1
        assert all(r["id"] not in {ids["person"], ids["shared"], ids["hidden"]} for r in result["excluded"])
        assert any("类型" in r["reason"] for r in result["excluded"])
        result = rule_trial.call(inv, dict(match={"kinds": ["work"]}), set())
        assert not result["excluded"]
        explicit = rule_trial.call(
            inv, dict(match={"kinds": ["work"]}, should_include=[ids["person"]]), {ids["person"]}
        )
        assert [r["id"] for r in explicit["excluded"]] == [ids["person"]]


def test_parent_and_excerpt_are_based_on_visible_materials_only():
    with fixture() as (w, scope, ids):
        repo.update_object(w, ids["part"], 1, {"content": "铺垫" * 400 + "铜钥匙埋在地下"}, scope_set=scope)
        inv = Inventory(w, scope)
        data = rule_trial.call(inv, {"match": {"any": ["铜钥匙"]}}, set())
        assert {r["id"] for r in data["matched"]} == {ids["part"], ids["book"]}
        assert any("铜钥匙" in r["summary"] for r in data["matched"])
        assert any("下属章节" in r["reason"] for r in data["matched"])
        repo.archive_object(w, ids["book"], 1, scope_set=scope)
        inv = Inventory(w, scope)
        out = rule_trial.call(inv, {"match": {"any": ["铜钥匙", "外群", "全局隐私", "隐藏别名"]}}, set())
        assert out["total"] == 0 and not out["excluded"]


def test_invalid_or_unseen_id_cannot_probe_scope():
    with fixture() as (w, scope, ids):
        inv = Inventory(w, scope)
        args = {"match": {"any": ["港"]}}
        for key in ("should_include", "should_exclude"):
            for bad in (None, "1", [True], [1, 1], [ids["game"]] * 9):
                denied(lambda: rule_trial.call(inv, dict(args, **{key: bad}), set(inv.rows)))
            messages = {
                denied(lambda: rule_trial.call(inv, dict(args, **{key: [oid]}), set()))
                for oid in (ids["hidden"], ids["game"], 9999)
            }
            assert len(messages) == 1
        for key in ("include", "exclude"):
            denied(lambda: rule_trial.call(inv, {"match": {key: [ids["game"]]}}, set()))
            denied(lambda: rule_trial.call(inv, {"match": {key: [ids["hidden"]]}}, {ids["hidden"]}))
        for case in (
            {},
            {"match": {"sql": "users"}},
            dict(args, account=9),
            dict(args, room=2),
            dict(args, should_include=[ids["game"]], should_exclude=[ids["game"]]),
        ):
            denied(lambda: rule_trial.call(inv, case, set(inv.rows)))
        w.execute("UPDATE account_groups SET state='inactive'")
        denied(lambda: rule_trial.call(inv, args, set(inv.rows)))


def test_public_bounded_result_on_readonly_database():
    with fixture() as (w, scope, ids), tempfile.TemporaryDirectory() as folder:
        items = [
            repo.create_object(
                w,
                "entity",
                ROOM,
                {
                    "canonical_name": "<" * 75 + str(i),
                    "entity_type": "例子",
                    "summary": "例子 <think>不可见</think> sk-not-real-secret " + "<" * 1000,
                },
            )
            for i in range(16)
        ]
        path = Path(folder) / "sample.db"
        with closing(db.connect(path)) as disk:
            w.backup(disk)
        with closing(db.connect(path, readonly=True)) as conn:
            conn.execute("BEGIN")
            result = rule_trial.call(
                Inventory(conn, scope),
                {"match": {"any": ["例子"]}, "should_include": items[:8], "should_exclude": items[8:]},
                set(items),
            )
            assert conn.in_transaction and conn.total_changes == 0
            assert len(result["tests"]) == 16 and result["total"] == 16 and result["truncated"]
            text = dumps(result)
            assert len(escape_delimiters(text)) < 8800 and "不可见" not in text and "sk-not-real" not in text


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception:
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    print(len(tests) - failed, "passed,", failed, "failed")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
