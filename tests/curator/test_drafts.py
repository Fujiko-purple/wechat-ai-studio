"""手工治理独立临时库回归。测试覆盖从只读预览到人工审批的全部事务边界。"""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json
import sys
import tempfile
import traceback
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wxbot_studio.curator import drafts
from wxbot_studio.ontology import approval, repo, scope_policy
from wxbot_studio.storage import db, schema_world

NOW = "2026-12-10T00:00:00Z"
SCOPE = scope_policy.ScopeSet(1, 2, 3)
M1 = "周四读书会见到蓝灯就集合"
M2 = "确认，蓝灯是集合信号"
PROBES = ["蓝灯是什么", "读书会怎样集合"]
ALLOWED = {"m1", "m2"}


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as tmp, closing(db.connect(Path(tmp) / "world.db")) as conn:
        schema_world.init(conn)
        schema_world.ensure_global_scope(conn)
        for sid, category, name in [(2, "account", "me"), (3, "group", "room"), (4, "group", "other")]:
            conn.execute(
                "INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,?,?,?)",
                (sid, category, name, NOW),
            )
        conn.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at)"
            " VALUES(2,'me','wxid_bot','机器人',?,?)",
            (NOW, NOW),
        )
        for room in (3, 4):
            conn.execute(
                "INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                (room, "g" + str(room), "测试群", NOW, NOW),
            )
        conn.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
            " VALUES(2,3,'active',?)",
            (NOW,),
        )
        for uid, g, sender, text in [
            ("m1", 3, "a", M1),
            ("m2", 3, "b", M2),
            ("foreign", 4, "a", M1),
            ("bot", 3, "wxid_bot", "我猜蓝灯是读书会"),
            ("empty", 3, "b", " "),
        ]:
            conn.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (uid, g, sender, sender, text, 1000, NOW),
            )
        for key, group in (("r1", 3), ("r2", 3), ("foreign", 4)):
            conn.execute(
                "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at)"
                " VALUES(?,'manual',?,'test','completed',?)",
                (key, group, NOW),
            )
        yield conn, Path(tmp) / "world.db"


def raw(**changes):
    draft = dict(
        action="create_object",
        kind="meme",
        target=None,
        fields={"term": "蓝灯", "meaning": "集合信号"},
        evidence=["m1"],
        reason="读书会成员明确约定",
        positives=PROBES,
        negatives=["故障灯代表什么"],
    )
    return {**draft, **changes}


def make(conn, **changes):
    return drafts.prepare(conn, SCOPE, raw(**changes), allowed_uids=ALLOWED)


def refuse(callback, code=None):
    try:
        callback()
    except drafts.DraftError as exc:
        assert str(exc)
        if code:
            assert exc.code == code, (exc, exc.code)
    else:
        raise AssertionError("应拒绝这次操作")


def counts(conn):
    return tuple(
        conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
        for table in (
            "objects",
            "object_sources",
            "proposals",
            "proposal_evidence",
            "audit_logs",
            "outbox_events",
        )
    )


def test_readonly_preview_and_exactly_once_approval():
    with fixture() as (conn, path), closing(db.connect(path, readonly=True)) as read:
        before = conn.total_changes
        draft = make(read, evidence=["m2", "m1"])
        assert draft["title"] == "蓝灯" and draft["before"] == {}
        assert draft["payload"]["scope_id"] == 3 and draft["base_version"] is None
        assert draft["fingerprint"] == make(read, reason="另一个理由")["fingerprint"]
        assert conn.total_changes == before and read.total_changes == 0
        assert counts(read) == (0, 0, 0, 0, 0, 0)
        pid = drafts.submit(conn, SCOPE, json.loads(json.dumps(draft)), run_id="r1")
        assert counts(conn) == (0, 0, 1, 2, 0, 0)
        assert pid == drafts.submit(conn, SCOPE, draft, run_id="r2")
        refuse(lambda: make(conn), "duplicate_pending")
        refuse(lambda: make(conn, fields={"term": "蓝灯", "meaning": "另一版"}), "pending_name")
        result = approval.approve(conn, pid, allowed_scope_ids=[3])
        assert result.ok, result
        assert counts(conn) == (1, 2, 1, 2, 1, 1)
        assert conn.execute("SELECT scope_id FROM objects").fetchone()[0] == 3
        assert [r[0] for r in conn.execute("SELECT msg_uid FROM object_sources ORDER BY source_order")] == [
            "m1",
            "m2",
        ]
        audit = json.loads(conn.execute("SELECT after_json FROM audit_logs").fetchone()[0])
        assert audit["changes"]["supporting_sources"] == ["m1", "m2"]
        assert approval.approve(conn, pid).code == "not_pending"
        refuse(lambda: make(conn), "duplicate_name")


def test_permissions_and_malformed_model_output():
    with fixture() as (conn, _):
        for changes in [
            {"scope_id": 4},
            {"base_version": 99},
            {"kind": "member"},
            {"kind": "episode"},
            {"kind": ["work"]},
            {"action": "archive_object"},
            {"target": True},
            {"target": 123},
            {"fields": {"term": "蓝灯", "scope_id": 1}},
            {"fields": {"term": "蓝灯", "meaning": {"title": "x"}}},
            {"fields": {"term": ""}},
            {"fields": {}},
            {"reason": " "},
            {"positives": ["同问", "同问？"]},
            {"negatives": ["蓝灯是什么"]},
            {"evidence": []},
            {"evidence": ["m1", "m1"]},
            {"evidence": ["missing"]},
            {"evidence": "m1"},
            {"evidence": ["m1", {}]},
        ]:
            refuse(lambda: make(conn, **changes))
        for uid in ("bot", "foreign", "empty", "missing"):
            refuse(
                lambda: drafts.prepare(conn, SCOPE, raw(evidence=[uid]), allowed_uids={uid}),
                "evidence_missing",
            )
        other = repo.create_object(conn, "meme", 4, {"term": "蓝灯"})
        shared = repo.create_object(conn, "meme", 1, {"term": "蓝灯"})
        for oid in (other, shared):
            refuse(
                lambda: make(conn, action="update_object", target=oid, fields={"meaning": "集合"}),
                "scope_denied",
            )
        draft = make(conn)
        refuse(lambda: drafts.submit(conn, SCOPE, draft, run_id="foreign"), "scope_denied")
        conn.execute("UPDATE account_groups SET state='inactive'")
        refuse(lambda: make(conn), "scope_denied")
        refuse(lambda: drafts.submit(conn, SCOPE, draft, run_id="r1"), "scope_denied")
        assert counts(conn)[2] == 0


def test_update_add_source_and_noop():
    with fixture() as (conn, _):
        target = repo.create_object(conn, "meme", 3, {"term": "蓝灯"})
        draft = make(conn, action="update_object", target=target)
        assert draft["before"] == {"meaning": ""} and draft["after"] == {"meaning": "集合信号"}
        pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
        assert approval.approve(conn, pid).to_version == 2
        refuse(lambda: make(conn, action="update_object", target=target), "no_change")
        refuse(lambda: make(conn, action="add_source", fields={}, target=target), "no_change")
        source = make(conn, action="add_source", fields={}, target=target, evidence=["m2"])
        assert source["base_version"] == 2
        pid = drafts.submit(conn, SCOPE, source, run_id="r2")
        assert approval.approve(conn, pid).to_version == 3
        assert counts(conn) == (1, 2, 2, 2, 2, 3)


def test_two_submitters_share_one_proposal():
    with fixture() as (conn, path):
        draft = make(conn)
        gate = Barrier(2)

        def send(run):
            with closing(db.connect(path)) as writer:
                gate.wait(timeout=5)
                return drafts.submit(writer, SCOPE, draft, run_id=run)

        with ThreadPoolExecutor(2) as pool:
            pids = list(pool.map(send, ("r1", "r2")))
        assert pids[0] == pids[1]
        assert counts(conn) == (0, 0, 1, 1, 0, 0)
        assert approval.approve(conn, pids[0], actor_type="curator_system").code == "scope_denied"
        assert approval.reject(conn, pids[0], actor_type="curator_system").code == "scope_denied"
        assert approval.approve(conn, pids[0], actor_type="owner").ok
        assert counts(conn) == (1, 1, 1, 1, 1, 1)


def test_duplicate_checks_include_old_pending_aliases_and_source_version():
    from wxbot_studio.ontology import proposals

    with fixture() as (conn, _):
        draft = make(conn)
        proposals.create(
            conn,
            action_type="create_object",
            target_object_id=None,
            base_version=None,
            payload=draft["payload"],
            rationale="旧工具",
            evidence_msg_uids=["m1"],
            run_id="r1",
            idempotency_key="legacy",
        )
        refuse(lambda: make(conn), "duplicate_pending")
        target = repo.create_object(conn, "meme", 3, {"term": "聚会"})
        conn.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,created_at,updated_at) "
            "VALUES('绿灯',?,3,?,?)",
            (target, NOW, NOW),
        )
        refuse(lambda: make(conn, fields={"term": "绿灯"}), "duplicate_name")
        source = make(conn, action="add_source", target=target, fields={})
        pid = drafts.submit(conn, SCOPE, source, run_id="r2")
        repo.update_object(conn, target, 1, {"term": "聚会暗号"})
        assert approval.approve(conn, pid).outcome == "conflict"
        assert counts(conn)[1] == 0


def test_reject_requires_new_evidence():
    with fixture() as (conn, _):
        pid = drafts.submit(conn, SCOPE, make(conn), run_id="r1")
        assert approval.reject(conn, pid).outcome == "rejected"
        refuse(lambda: make(conn, reason="改写理由再试"), "already_reviewed")
        conn.execute("UPDATE messages SET sender_wxid='a',content=? WHERE msg_uid='m2'", (M1,))
        refuse(lambda: make(conn, evidence=["m2"]), "already_reviewed")
        conn.execute("UPDATE messages SET sender_wxid='b',content=? WHERE msg_uid='m2'", (M2,))
        draft = make(conn, evidence=["m1", "m2"])
        assert draft["previous"] == [{"id": pid, "status": "rejected"}]
        assert drafts.submit(conn, SCOPE, draft, run_id="r2") != pid


def test_preview_revalidation_and_version_conflict():
    with fixture() as (conn, _):
        target = repo.create_object(conn, "meme", 3, {"term": "蓝灯"})
        draft = make(conn, action="update_object", target=target)
        forged = copy.deepcopy(draft)
        forged["payload"]["fields"]["meaning"] = "伪造的更改"
        refuse(lambda: drafts.submit(conn, SCOPE, forged, run_id="r1"), "draft_changed")
        conn.execute("UPDATE messages SET content='修改后' WHERE msg_uid='m1'")
        refuse(lambda: drafts.submit(conn, SCOPE, draft, run_id="r1"), "draft_changed")
        conn.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", (M1,))
        pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
        repo.update_object(conn, target, 1, {"meaning": "旧说"})
        refuse(lambda: drafts.submit(conn, SCOPE, draft, run_id="r1"), "draft_changed")
        assert approval.approve(conn, pid).outcome == "conflict"
        assert counts(conn)[1] == 0


def test_approval_revalidates_scope_name_source_and_version():
    for sql in (
        "UPDATE account_groups SET state='inactive'",
        "UPDATE messages SET content='新说法' WHERE msg_uid='m1'",
        "UPDATE messages SET sender_wxid='wxid_bot' WHERE msg_uid='m1'",
        "UPDATE proposal_evidence SET evidence_role='background'",
        "UPDATE proposal_evidence SET excerpt='伪造的审核依据'",
        "UPDATE proposals SET payload_json=json_set(payload_json,'$.fields.term','蓝灯 ')",
        "UPDATE proposals SET diff_json='{}'",
        "UPDATE curator_runs SET scope_id=4",
    ):
        with fixture() as (conn, _):
            pid = drafts.submit(conn, SCOPE, make(conn), run_id="r1")
            conn.execute(sql)
            result = approval.approve(conn, pid)
            assert result.outcome == "failed", (sql, result)
            assert counts(conn) == (0, 0, 1, 1, 0, 0)
    with fixture() as (conn, _):
        pid = drafts.submit(conn, SCOPE, make(conn), run_id="r1")
        repo.create_object(conn, "meme", 3, {"term": "蓝灯"})
        assert approval.approve(conn, pid).code == "duplicate_name"
        assert counts(conn) == (1, 0, 1, 1, 0, 1)


def test_approval_rolls_back_everything_on_source_error():
    with fixture() as (conn, _):
        pid = drafts.submit(conn, SCOPE, make(conn, evidence=["m1", "m2"]), run_id="r1")
        conn.execute(
            "CREATE TRIGGER fail_source BEFORE INSERT ON object_sources WHEN NEW.msg_uid='m2' "
            "BEGIN SELECT RAISE(ABORT, 'source failed'); END"
        )
        assert approval.approve(conn, pid).outcome == "failed"
        assert counts(conn) == (0, 0, 1, 2, 0, 0)
        assert conn.execute("SELECT review_status FROM proposals").fetchone()[0] == "pending"
        conn.execute("DROP TRIGGER fail_source")
        assert approval.approve(conn, pid).ok


def test_chapter_requires_real_parent_and_verbatim_content():
    with fixture() as (conn, _):
        book = repo.create_object(conn, "work", 3, {"title": "蓝灯"})
        other = repo.create_object(conn, "work", 4, {"title": "蓝灯"})

        def chapter(**overrides):
            fields = {"work_object_id": book, "order_no": 1, "content": M1, **overrides}
            return make(conn, kind="chapter", fields=fields)

        refuse(lambda: chapter(content="编造正文"), "unverified_content")
        refuse(lambda: chapter(work_object_id=other), "scope_denied")
        refuse(lambda: chapter(order_no=float("nan")))
        refuse(lambda: chapter(char_count=9))
        draft = chapter()
        assert draft["payload"]["fields"]["char_count"] == len(M1)
        pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
        result = approval.approve(conn, pid)
        assert result.ok, result
        assert conn.execute("SELECT source_role FROM object_sources").fetchone()[0] == "chapter_part"
        refuse(lambda: chapter(title="另一个标题"), "duplicate_name")
        draft = chapter(order_no=2)
        repo.update_object(conn, book, 1, {"title": "修订作品名"})
        refuse(lambda: drafts.submit(conn, SCOPE, draft, run_id="r1"), "draft_changed")


def test_work_title_and_author_disambiguation():
    with fixture() as (conn, _):
        first, second = [
            repo.create_object(conn, "member", 1, {"display_name": name}) for name in ("甲", "乙")
        ]
        fields = {"title": "蓝灯", "author_object_id": second}
        refuse(lambda: make(conn, kind="work", fields=fields), "scope_denied")
        for author in (first, second):
            conn.execute(
                "INSERT INTO group_members(group_scope_id,member_object_id,updated_at) VALUES(3,?,?)",
                (author, NOW),
            )
        repo.create_object(conn, "work", 3, {"title": "《蓝灯》", "author_object_id": first})
        refuse(lambda: make(conn, kind="work", fields={"title": "蓝灯"}), "duplicate_name")
        refuse(
            lambda: make(conn, kind="work", fields={**fields, "author_object_id": first}), "duplicate_name"
        )
        assert make(conn, kind="work", fields=fields)["title"] == "蓝灯"


def test_g01_and_g04_group_aliases_and_repeat_submission():
    with fixture() as (conn, _):
        cases = [
            ("work", {"title": "河灯"}, "灯影", "《河灯》的旧标题叫《灯影》，是同一篇。"),
            (
                "entity",
                {"canonical_name": "青禾", "entity_type": "角色"},
                "小禾",
                "《河灯》的主角青禾也叫小禾。",
            ),
        ]
        for kind, fields, alias, text in cases:
            oid = repo.create_object(conn, kind, 3, fields)
            uid = "m1" if kind == "work" else "m2"
            conn.execute("UPDATE messages SET content=? WHERE msg_uid=?", (text, uid))
            request = dict(
                action="add_alias",
                kind=kind,
                target=oid,
                fields={"alias": alias},
                positives=[alias, f"之前提起的{alias}是谁"],
                negatives=["其他同名人物"],
                evidence=[uid],
            )
            draft = make(conn, **request)
            assert draft["payload"] == {"alias": alias, "scope_id": 3}
            assert draft["after"]["match_mode"] == "exact"
            assert not conn.execute("SELECT 1 FROM aliases WHERE alias=?", (alias,)).fetchone()
            pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
            assert drafts.submit(conn, SCOPE, draft, run_id="r2") == pid
            refuse(lambda: make(conn, **request), "duplicate_pending")
            result = approval.approve(conn, pid, allowed_scope_ids=[3])
            assert result.ok and result.to_version == 2, result
            assert tuple(
                conn.execute(
                    "SELECT alias,target_object_id,scope_id,match_mode FROM aliases WHERE target_object_id=?",
                    (oid,),
                ).fetchone()
            ) == (alias, oid, 3, "exact")
            assert conn.execute(
                "SELECT 1 FROM object_sources WHERE object_id=? AND msg_uid=?", (oid, uid)
            ).fetchone()
            refuse(lambda: make(conn, **request), "no_change")
        assert counts(conn) == (2, 2, 2, 2, 2, 4)


def test_alias_rejects_spoofed_evidence_and_duplicate_targets():
    with fixture() as (conn, _):
        oid = repo.create_object(conn, "meme", 3, {"term": "读书会"})
        other = repo.create_object(conn, "meme", 3, {"term": "约定暗号"})
        foreign = repo.create_object(conn, "meme", 4, {"term": "蓝灯"})
        shared = repo.create_object(conn, "entity", 1, {"canonical_name": "集合", "entity_type": "名词"})

        def alias(target=oid, **fields):
            return make(conn, action="add_alias", target=target, fields=fields or {"alias": "蓝灯"})

        refuse(lambda: alias(foreign), "scope_denied")
        refuse(lambda: alias(alias="读书会"), "no_change")
        refuse(lambda: alias(alias="集合"), "alias_conflict")
        refuse(lambda: alias(alias="未在原话中提到"), "unverified_alias")
        refuse(lambda: alias(alias="蓝灯", match_mode="substring"))
        refuse(lambda: alias(alias="蓝灯", scope_id=1))
        refuse(lambda: alias(alias="  "))
        refuse(lambda: alias(alias=["蓝灯"]))
        # 外群同名不会揭示存在性或阻拦本群。全局和本群可见项则要阻止碰撞。
        draft = alias()
        pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
        refuse(lambda: alias(other), "pending_name")
        conn.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,created_at,updated_at) "
            "VALUES('蓝灯',?,1,?,?)",
            (shared, NOW, NOW),
        )
        refuse(lambda: alias(other), "alias_conflict")
        assert approval.approve(conn, pid).code == "alias_conflict"
        assert counts(conn)[1] == 0
        assert conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0] == 1


def test_alias_version_and_scope_are_checked_again_before_approval():
    with fixture() as (conn, _):
        oid = repo.create_object(conn, "meme", 3, {"term": "集合口令"})
        draft = make(conn, action="add_alias", target=oid, fields={"alias": "蓝灯"})
        pid = drafts.submit(conn, SCOPE, draft, run_id="r1")
        assert approval.approve(conn, pid, allowed_scope_ids=[4]).code == "scope_denied"
        repo.update_object(conn, oid, 1, {"term": "换个口令"})
        assert approval.approve(conn, pid).outcome == "conflict"
        assert not conn.execute("SELECT 1 FROM aliases").fetchone()
        assert not conn.execute("SELECT 1 FROM object_sources").fetchone()


def main():
    tests = [(name, f) for name, f in sorted(globals().items()) if name.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
