"""管理台固定问法对照，使用临时库或内存库。"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wxbot_studio.curator import drafts, trials
from wxbot_studio.ontology import repo, scope_policy
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_world

STAMP = "2026-12-13T00:00:00Z"
ROOM = 2
ACCOUNT = 3
TIME = 1500


def _seed(world, index):
    schema_world.init(world)
    schema_index.init(index)
    global_id = schema_world.ensure_global_scope(world)
    for sid, kind in ((ROOM, "group"), (ACCOUNT, "account"), (4, "group")):
        world.execute(
            "INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,?,?,?)",
            (sid, kind, str(sid), STAMP),
        )
        if kind == "group":
            world.execute(
                "INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                (sid, "group" + str(sid), "临时群", STAMP, STAMP),
            )
    world.execute(
        "INSERT INTO accounts(scope_id, account_id,subject_wxid,display_name,created_at,updated_at)"
        " VALUES(3,'a','bot','机器人',?,?)",
        (STAMP, STAMP),
    )
    world.execute(
        "INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(3,2,?)", (STAMP,)
    )
    for uid, group, author, ts in (
        ("source", ROOM, "local", 1000),
        ("other", 4, "x", 1000),
        ("future", ROOM, "local", TIME),
        ("self", ROOM, "bot", 1000),
    ):
        text = "铜铃的去向已公布。我们说的星盘就是《风原》，白羽就是纸鹤。"
        world.execute(
            "INSERT INTO messages(msg_uid, group_scope_id,sender_wxid,ts_ms,content,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (uid, group, author, ts, text, STAMP),
        )
        indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=group, ts_ms=ts, content=text)
    entity_id = repo.create_object(
        world, "entity", ROOM, {"canonical_name": "纸鹤", "entity_type": "物品", "summary": "收藏在木匣边"}
    )
    indexer.write_object_chunks(index, object_id=entity_id, scope_id=ROOM, header="纸鹤", body="收藏在木匣边")
    author = repo.create_object(world, "member", global_id, {"display_name": "阿池"})
    world.execute(
        "INSERT INTO group_members(group_scope_id,member_object_id,updated_at) VALUES(?,?,?)",
        (ROOM, author, STAMP),
    )
    book = repo.create_object(
        world, "work", ROOM, {"title": "风原", "overview": "长风迎面", "author_object_id": author}
    )
    repo.create_object(world, "chapter", ROOM, {"work_object_id": book, "title": "序幕", "content": "起风了"})
    indexer.write_object_chunks(index, object_id=book, scope_id=ROOM, header="风原", body="长风迎面")
    return scope_policy.resolve_scope_set(global_id, ACCOUNT, ROOM), entity_id


@contextmanager
def _fixture(*, memory=False):
    with ExitStack() as stack:
        if memory:
            world = stack.enter_context(closing(db.connect_memory()))
            index = stack.enter_context(closing(db.connect_memory()))
            scope, oid = _seed(world, index)
        else:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="studio-trial-")))
            with closing(db.connect(root / "w.db")) as w, closing(db.connect(root / "i.db")) as i:
                scope, oid = _seed(w, i)
            world = stack.enter_context(closing(db.connect(root / "w.db", readonly=True)))
            index = stack.enter_context(closing(db.connect(root / "i.db", readonly=True)))
        yield world, index, scope, oid


def _draft(w, scope, *, target=None, source_only=False, negative="太空飞船"):
    action = "add_source" if source_only else "create_object" if target is None else "update_object"
    fields = {"summary": "铜铃沉入寒潭深处"}
    if target is None:
        fields.update(canonical_name="旧铃", entity_type="器物")
    return drafts.prepare(
        w,
        scope,
        {
            "action": action,
            "kind": "entity",
            "target": target,
            "fields": {} if source_only else fields,
            "evidence": ["source"],
            "reason": "核对物品去向",
            "positives": ["铜铃", "寒潭深处"],
            "negatives": [negative],
        },
        allowed_uids={"source"},
    )


def _counts(w, i):
    return (
        [
            w.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
            for table in ("objects", "messages", "proposals", "outbox_events", "audit_logs", "object_sources")
        ],
        i.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
        w.total_changes,
        i.total_changes,
    )


def test_same_questions_separate_candidate_and_final_and_keep_sources_unchanged():
    with _fixture() as (w, i, scope, oid):
        previous = _counts(w, i)
        draft = _draft(w, scope)
        with (
            patch.object(trials, "run_recall", wraps=trials.run_recall) as recall,
            patch.object(trials, "compile_context", wraps=trials.compile_context) as compiler,
            patch.object(indexer, "write_object_chunks", wraps=indexer.write_object_chunks) as writer,
        ):
            report = trials.compare(w, i, scope, draft, before_ms=TIME)
        assert report["status"] == "ok", report
        assert [c["before"] for c in report["cases"]] == [False, False, False]
        assert [c["after"] for c in report["cases"]] == [True, True, False]
        assert report["cases"][0]["before_evidence"] and report["cases"][0]["after_evidence"]
        assert writer.call_count == 1 and recall.call_count == compiler.call_count == 6
        plans = [call.args[0].plan for call in recall.call_args_list]
        assert [p.standalone_query for p in plans] == ["铜铃", "寒潭深处", "太空飞船"] * 2
        assert not any(p.filters for p in plans)
        assert _counts(w, i) == previous and not w.in_transaction and not i.in_transaction
        assert "去向已公布" not in json.dumps(report, ensure_ascii=False)


def test_draft_may_help_and_harm_at_the_same_time():
    with _fixture() as (world, index, scope, oid):
        draft = _draft(world, scope, target=oid, negative="走进寒潭")
        before = _counts(world, index)
        result = trials.compare(world, index, scope, draft, before_ms=TIME)
        assert result["status"] == "warning", result
        assert [r["change"] for r in result["cases"]] == ["改善", "改善", "退步"]
        assert "退步 1" in result["summary"]
        assert _counts(world, index) == before
        assert repo.get_object(world, oid)["summary"] == "收藏在木匣边"
        assert trials.compare(world, index, scope, draft, before_ms=TIME) == result


def test_source_only_does_not_invent_new_content():
    with _fixture() as (world, index, scope, oid):
        draft = _draft(world, scope, target=oid, source_only=True)
        draft["positives"] = ["木匣", "纸鹤"]
        result = trials.compare(world, index, scope, draft, before_ms=TIME)
        assert result["status"] == "warning" and "补来源" in result["summary"], result
        assert all(r["before"] == r["after"] for r in result["cases"])
        assert world.execute("SELECT COUNT(*) FROM object_sources").fetchone()[0] == 0


def test_invalid_evidence_and_version_do_not_cause_a_false_pass():
    with _fixture(memory=True) as (w, i, scope, oid):
        draft = _draft(w, scope, target=oid)
        result = trials.compare(w, i, scope, draft, before_ms=TIME)
        assert result["status"] == "ok", result
        for bad in ("other", "future", "self", "missing"):
            item = dict(draft, evidence=[bad])
            assert trials.compare(w, i, scope, item, before_ms=TIME)["status"] == "unavailable"
        assert trials.compare(w, i, scope, draft, before_ms=1000)["status"] == "unavailable"
        assert trials.compare(w, None, scope, draft, before_ms=TIME)["status"] == "unavailable"
        with patch.object(trials, "_MAX_BYTES", 1024):
            assert trials.compare(w, i, scope, draft, before_ms=TIME)["status"] == "unavailable"
        w.execute("UPDATE messages SET content='已更正' WHERE msg_uid='source'")
        assert trials.compare(w, i, scope, draft, before_ms=TIME)["status"] == "unavailable"
        draft = _draft(w, scope, target=oid)
        repo.update_object(w, oid, 1, {"summary": "已修改"})
        assert trials.compare(w, i, scope, draft, before_ms=TIME)["status"] == "unavailable"
        w.execute("UPDATE account_groups SET state='inactive'")
        assert trials.compare(w, i, scope, draft, before_ms=TIME)["status"] == "unavailable"


def test_absent_or_stale_index_cannot_appear_as_an_improvement():
    with _fixture(memory=True) as (w, i, scope, oid):
        draft = _draft(w, scope, target=oid)
        i.execute("UPDATE chunks SET source_version = 2")
        stale = trials.compare(w, i, scope, draft, before_ms=TIME)
        assert stale["status"] == "unavailable" and not stale["cases"]
        indexer.delete_object_chunks(i, object_type="entity", object_id=oid)
        assert trials.compare(w, i, scope, draft, before_ms=TIME)["status"] == "unavailable"


def test_candidate_not_in_context_is_not_a_hit():
    from wxbot_studio.context.packet import ContextPacket

    with _fixture() as (w, i, scope, oid):
        draft = _draft(w, scope)
        with patch.object(trials, "compile_context", return_value=ContextPacket(question="无可用材料")):
            result = trials.compare(w, i, scope, draft, before_ms=TIME)
        assert result["status"] == "warning"
        assert result["cases"][0]["after_recalled"] and not result["cases"][0]["after"]


def test_visible_alias_let_real_work_match_without_hinting_the_answer():
    with _fixture() as (world, index, scope, _):
        book = world.execute("SELECT object_id FROM works WHERE title='风原'").fetchone()[0]
        draft = drafts.prepare(
            world,
            scope,
            {
                "action": "add_alias",
                "kind": "work",
                "target": book,
                "fields": {"alias": "星盘"},
                "evidence": ["source"],
                "reason": "作者确认书名简称",
                "positives": ["星盘", "《星盘》讲了什么"],
                "negatives": ["有哪些星座"],
            },
            allowed_uids={"source"},
        )
        before = _counts(world, index)
        with patch.object(trials, "run_recall", wraps=trials.run_recall) as recall:
            result = trials.compare(world, index, scope, draft, before_ms=TIME)
        assert result["status"] == "ok" and "名称" in result["method"], result
        assert [c["before"] for c in result["cases"]] == [False, False, False]
        assert [c["after"] for c in result["cases"]] == [True, True, False]
        assert result["cases"][0]["before_evidence"] and result["cases"][0]["after_evidence"]
        plans = [call.args[0].plan for call in recall.call_args_list]
        assert [p.filters for p in plans] == [{}, {}, {}, {"work_title": "星盘"}, {"work_title": "星盘"}, {}]
        assert all("风原" not in str(plan) for plan in plans)
        assert _counts(world, index) == before
        assert not world.execute("SELECT 1 FROM aliases").fetchone()


def test_unsupported_entity_alias_reports_no_gain_instead_of_injecting_object():
    with _fixture(memory=True) as (world, index, scope, entity):
        draft = drafts.prepare(
            world,
            scope,
            {
                "action": "add_alias",
                "kind": "entity",
                "target": entity,
                "fields": {"alias": "白羽"},
                "evidence": ["source"],
                "reason": "原话中使用别名",
                "positives": ["白羽", "白羽在哪里"],
                "negatives": ["夜班车"],
            },
            allowed_uids={"source"},
        )
        result = trials.compare(world, index, scope, draft, before_ms=TIME)
        assert result["status"] == "warning", result
        assert all(not r["after"] for r in result["cases"])
        assert all(r["after_name_filter"] for r in result["cases"] if r["positive"])


def test_name_match_respects_alias_and_destination_visibility_and_ambiguity():
    with _fixture(memory=True) as (world, index, scope, entity):
        foreign = repo.create_object(world, "work", 4, {"title": "仅外群有此书"})
        for name, oid, sid in (("外群叫法", entity, 4), ("不可读作品", foreign, ROOM)):
            world.execute(
                "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at)"
                " VALUES (?,?,?,'exact',?,?)",
                (name, oid, sid, STAMP, STAMP),
            )
        assert not trials._name_filters(world, scope, "外群叫法 不可读作品 仅外群有此书")
        assert trials._name_filters(world, scope, "风原") == {"work_title": "风原"}
        repo.create_object(world, "work", ROOM, {"title": "风原"})
        assert trials._name_filters(world, scope, "风原") == {}


def main() -> int:
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_")]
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
