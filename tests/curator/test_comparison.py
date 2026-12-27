"""同源线索不读消息原文，核对名单和结果只出现在指定工作记录内。"""

from pathlib import Path
import sys
import traceback

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2] / "tools" / "eval"),
    str(Path(__file__).parent),
]
from comparison_session import request, seed, SCOPE
from governance import sample
from test_manual import DONE, service, launch, refused, related
from wxbot_studio.ontology import repo
from wxbot_studio.curator.manual import Manual
from wxbot_studio.curator.workspace import dumps
from wxbot_studio.storage.schema_world import utc_now_iso

RECORD = dict(
    tool="record_comparison",
    arguments=dict(outcome="separate", reason="同名不同作品，未核对到原消息。"),
)


def source(w, i, uid, approved=0):
    w.execute(
        "INSERT INTO object_sources(object_id,msg_uid,source_role,sharing_approved,created_at)"
        " VALUES(?,?, 'evidence',?,?)",
        (i, uid, approved, utc_now_iso()),
    )


def test_grouped_by_distinct_dimensions_no_transcript_or_identifier():
    with sample() as (cfg, w):
        a, b, c, d = seed(w)
        source(w, a, "foreign")
        source(w, b, "foreign")
        source(w, d, "m2")
        m = Manual(cfg)
        before = w.execute("PRAGMA data_version").fetchone()[0]
        r = m.request("overlaps", SCOPE)
        assert r["counts"] == {"body": 1, "source": 1, "name": 1}
        assert r["entries"] == 4 and r["total"] == 3
        body, origin, names = r["groups"]
        assert [i["id"] for i in body["items"]] == [c, d]
        assert origin["shared_sources"] == 1 and origin["unique_sources"] == 2
        assert [i["book"] for i in names["items"]] == ["北岸来信", "星轨关卡手册"]
        assert names["unique_sources"] == 0 and names["different_contexts"]
        assert all(
            x not in dumps(r)
            for x in ("外群专有", "每周四", "展厅钥匙", "msg_uid", "绝不能发给模型")
        )
        assert m.request("overlaps", dict(SCOPE, target=a))["counts"]["body"] == 0
        assert w.execute("PRAGMA data_version").fetchone()[0] == before


def test_pagination_and_stale_groups():
    with sample() as (cfg, w):
        seed(w)
        for n in range(9):
            for j in range(17 if n == 0 else 2):
                repo.create_object(
                    w,
                    "entity",
                    3,
                    dict(
                        canonical_name=f"同名 {n}",
                        domain=f"话题{j}",
                        entity_type="例子",
                    ),
                )
        m = Manual(cfg)
        req = dict(SCOPE, criterion="name")
        first = m.request("overlaps", req)
        assert first["more"] and first["pages"] == 3 and len(first["groups"]) == 4
        third = m.request("overlaps", dict(req, page=3))
        assert len(third["groups"]) == 2 and not third["more"]
        head = first["groups"][0]
        assert head["count"] == 17 and len(head["items"]) == 2
        group = dict(req, key=head["key"])
        values = [m.request("overlaps", dict(group, page=p)) for p in (1, 2, 3)]
        assert [len(r["groups"][0]["items"]) for r in values] == [8, 8, 1]
        assert len({i["id"] for r in values for i in r["groups"][0]["items"]}) == 17
        refused(lambda: m.request("overlaps", dict(group, page=4)))
        w.execute(
            "UPDATE objects SET version=version+1 WHERE id=?", (head["items"][0]["id"],)
        )
        refused(lambda: m.request("overlaps", group), 409)


def test_no_short_or_prefix_only_body_and_no_member_text():
    with sample() as (cfg, w):
        m = Manual(cfg)
        for idx, content in enumerate(
            ("一句", "一句", "长段" * 8000 + "甲", "长段" * 8000 + "乙")
        ):
            repo.create_object(
                w,
                "entity",
                3,
                dict(canonical_name=str(idx), entity_type="材料", detail=content),
            )
        for n in ("小北", "小南"):
            repo.create_object(
                w,
                "member",
                1,
                dict(display_name=n, profile_summary="绝不能发给模型" * 30),
            )
        assert m.request("overlaps", SCOPE)["total"] == 0
        for i, content in enumerate(("新的材料" * 8 + " Ａ", "新的材料" * 8 + "   A")):
            repo.create_object(
                w,
                "entity",
                3,
                dict(canonical_name=f"补充{i}", entity_type="材料", summary=content),
            )
        assert m.request("overlaps", SCOPE)["counts"] == {
            "body": 1,
            "source": 0,
            "name": 0,
        }


def test_hidden_sharing_foreign_and_invalid_args():
    with sample() as (cfg, w):
        a, b, c, d = seed(w)
        member = repo.create_object(w, "member", 1, dict(display_name="成员丁"))
        source(w, member, "m1")
        m = service(cfg)
        req = dict(SCOPE, criterion="source")
        assert m.request("overlaps", req)["entries"] == 2
        w.execute(
            "UPDATE object_sources SET sharing_approved=1,approved_at=? WHERE object_id=?",
            (utc_now_iso(), member),
        )
        assert m.request("overlaps", req)["entries"] == 3
        for args in (
            dict(criterion=[]),
            dict(page=True),
            dict(target=True),
            dict(key="xx"),
            dict(target=None),
            dict(criterion="sql"),
            dict(target=d + 1),
            dict(message="m2"),
        ):
            refused(lambda: m.request("overlaps", {**SCOPE, **args}))
        for ids in ([a], [a, a], [a, True], [a, d + 1], [1] * 9, None, "1,2"):
            refused(lambda: m.request("preview", request(ids)))
        for bad in (dict(mode="range"), dict(model="local"), dict(object=c)):
            refused(lambda: m.request("preview", {**request([a, b]), **bad}))
        w.execute("UPDATE account_groups SET state='inactive'")
        refused(lambda: m.request("overlaps", req), 403)


def test_real_batch_requires_records_and_preserves_world():
    with sample() as (cfg, w):
        ids = seed(w)
        before = w.execute("PRAGMA data_version").fetchone()[0]

        def check(messages):
            assert "北岸来信" in str(messages) and "每周四读书会" not in str(messages)
            return DONE

        m = service(cfg, check, RECORD, {"unexpected": "不应再请求模型收尾"})
        result = launch(m, request(ids[:2]))
        assert result["status"] == "completed" and not result["comparison_stale"]
        assert (
            not result["classes"]
            and not result["drafts"]
            and "comparison_digest" not in result
        )
        assert "comparison" in result["findings"][-2]
        event = next(e for e in result["events"] if e.get("tool") == "inspect_many")
        assert event["requested_by"] == "policy"
        assert result["usage"]["calls"] == 2
        assert m.llm.calls == 2
        assert result["findings"][-2]["detail"] in result["summary"]
        assert any("record_comparison" in f["detail"] for f in result["findings"])
        assert w.execute("PRAGMA data_version").fetchone()[0] == before
        w.execute("UPDATE objects SET version=version+1 WHERE id=?", (ids[0],))
        assert m.request("detail", related(result))["comparison_stale"]


def test_changed_references_and_idempotency():
    with sample() as (cfg, w):
        ids = seed(w)
        m = service(cfg, RECORD, DONE)
        req = request(ids[2:])
        p = m.request("preview", req)
        assert p["comparison"]["unique_sources"] == 1
        w.execute("UPDATE object_sources SET msg_uid='m2'")
        refused(
            lambda: m.request("start", dict(req, token=p["token"], consent=True)), 409
        )
        new = m.request("preview", req)
        payload = dict(req, token=new["token"], consent=True)
        job = m.request("start", payload)
        assert m.request("start", payload) == job and m.llm.calls == 1
        refused(lambda: m.request("start", dict(payload, compare_ids=ids[:2])), 409)


def test_failed_batch_cannot_bypass_or_change_selection_on_recovery():
    with sample() as (cfg, w):
        ids = seed(w)
        invalid = dict(
            tool="record_comparison", arguments=dict(outcome="merge", reason="无需核对")
        )
        m = service(cfg, invalid, DONE, RECORD, DONE)
        req = request(ids[:2])
        j = launch(m, req)
        assert (
            j["status"] == "failed"
            and j["recovery"]
            and not any("comparison" in n for n in j["findings"])
        )
        recovery = dict(req, parent=j["id"], recover=True)
        refused(lambda: m.request("preview", dict(recovery, compare_ids=ids[2:])), 409)
        assert launch(m, recovery)["status"] == "completed"
        assert m.llm.calls == 3


def test_recover_checked_opinion_without_another_model_request():
    from unittest.mock import patch
    from wxbot_studio.curator.activity import Activity
    from wxbot_studio.curator.manifest import Problem

    with sample() as (cfg, w):
        ids = seed(w)
        m = service(cfg, RECORD, {"not": "a second valid action"})
        req = request(ids[:2])
        old = Activity._write

        def stop_after_review(self, record):
            old(self, record)
            if (
                record.header["tool"] == "record_comparison"
                and record.header["status"] == "ok"
            ):
                raise Problem("中断演练")

        with patch.object(Activity, "_write", stop_after_review):
            j = launch(m, req)
        assert j["status"] == "failed" and j["recovery"]
        assert not any("comparison" in n for n in j["findings"])
        result = launch(m, dict(req, parent=j["id"], recover=True))
        assert result["status"] == "completed", result["summary"]
        assert sum("comparison" in f for f in result["findings"]) == 1
        assert m.llm.calls == 1 and result["usage"]["calls"] == 0


def test_change_during_model_call_cancels_result():
    with sample() as (cfg, w):
        ids = seed(w)

        def change(_):
            w.execute("UPDATE object_sources SET msg_uid='m2'")
            return RECORD

        m = service(cfg, change, DONE)
        j = launch(m, request(ids[2:]))
        assert j["status"] == "failed" and not any(
            "comparison" in n for n in j["findings"]
        )


if __name__ == "__main__":
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_")]
    failed = 0
    for key, fn in tests:
        try:
            fn()
            print("PASS", key)
        except Exception:
            failed += 1
            print("FAIL", key)
            traceback.print_exc()
    print(len(tests) - failed, "passed,", failed, "failed")
    raise SystemExit(int(bool(failed)))
