"""Explicit message selection, authority rechecks, independent support and approval safety."""

from pathlib import Path
import sys
import traceback
import json

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2] / "tools" / "eval"),
    str(Path(__file__).parent),
]
from source_review_session import CLAIM, CONFIRM, CORRECT, SCOPE, request, seed
from governance import sample
from test_manual import DONE, service, launch, refused, related
from wxbot_studio.curator import manifest, workspace
from wxbot_studio.ontology import approval, approved, repo
from wxbot_studio.storage.schema_world import utc_now_iso

CHECK = dict(
    tool="check_source",
    arguments=dict(ref="m1", field="meaning", claim=CLAIM, quote=CONFIRM),
)
SUPPORT = dict(result="supported", reason="原话说明了同一约定。")
CONFLICT = dict(result="contradicted", reason="后续明确取消。")
NOTE = dict(
    tool="observe", arguments=dict(title="暂不补来源", detail="原话不足或有更正")
)
DRAFT = dict(
    tool="draft",
    arguments=dict(
        reason="原话支持集合信号",
        positives=["蓝灯是什么", "周四集合信号是什么"],
        negatives=["爬山集合时间"],
    ),
)


def test_local_lookup_skip_foreign_future_bot_media_and_linked():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        w.execute(
            "UPDATE messages SET content='蓝灯' WHERE msg_uid IN ('bot','foreign')"
        )
        m = service(cfg)
        args = dict(SCOPE, object=oid)
        found = m.request("sources", args)
        assert len(found["items"]) == 1 and found["items"][0]["text"] == CONFIRM
        ref = found["items"][0]["ref"]
        context = m.request("sources", dict(args, ref=ref))
        assert context["before"] == [] and len(context["after"]) == 2
        assert not any(
            s in str(context)
            for s in ("wxid_bot", "msg_uid", "sender_wxid", "source_local_id")
        )
        w.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'origin',?)",
            (oid, "m1", utc_now_iso()),
        )
        assert m.request("sources", dict(args, linked=True))["items"][0]["linked"]
        refused(lambda: m.request("preview", request(m, oid)), 409)
        w.execute("UPDATE messages SET msg_type='image' WHERE msg_uid='m1'")
        assert m.request("sources", args)["items"] == []
        w.execute(
            "UPDATE messages SET msg_type='text',ts_ms=9000000000000 WHERE msg_uid='m1'"
        )
        assert m.request("sources", args)["items"] == []
        assert not m.llm.calls


def test_invalid_filters_and_stamped_cross_target_selections():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        other = repo.create_object(w, "meme", 3, dict(term="别的词"))
        foreign = repo.create_object(w, "meme", 4, dict(term="不能查"))
        m = service(cfg)
        req = request(m, oid)
        params = dict(SCOPE, object=oid)
        ref = req["source_refs"][0]
        for args in (
            dict(page=True),
            dict(linked=1),
            dict(query="%"),
            dict(query="x" * 101),
            dict(ref="bad"),
            dict(query="xx", ref=ref),
            dict(ref=ref, part=0),
            dict(sql="x"),
        ):
            refused(lambda: m.request("sources", {**params, **args}))
        refused(lambda: m.request("sources", dict(params, object=foreign)), 404)
        refused(lambda: m.request("sources", dict(params, room=4)), 403)
        refused(lambda: m.request("sources", dict(params, ref=ref, object=other)), 409)
        for args in (
            dict(source_refs=[ref, ref]),
            dict(source_refs=[ref] * 9),
            dict(batches=2),
            dict(mode="catalog"),
            dict(mode="incremental"),
            dict(resume=True),
            dict(model="local"),
            dict(object=None),
            dict(start="2026-12-07"),
            dict(source_refs="bad"),
        ):
            refused(lambda: m.request("preview", {**req, **args}))
        refused(lambda: m.request("preview", dict(req, object=other)), 409)
        assert m.llm.calls == 0


def test_recheck_only_selected_material_and_exact_time_order_and_no_receipts():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        w.execute(
            "UPDATE messages SET sender_name='安',sender_wxid='different-private-key' WHERE msg_uid='m2'"
        )

        def ordinary(msgs):
            text = str(msgs)
            assert "未选择的私有样本" not in text and "我猜蓝灯" not in text
            assert (
                "different-private-key" not in text
                and "发言人1" in text
                and "发言人2" in text
            )
            return CHECK

        def judge(msgs):
            assert (
                "different-private-key" not in str(msgs)
                and len(msgs) == 2
                and "发言人2" in str(msgs)
            )
            assert "未选择的私有样本" not in str(msgs) and "正例问法" not in str(msgs)
            return SUPPORT

        m = service(cfg, ordinary, judge, DRAFT, DONE)
        req = request(m, oid)
        p = m.request("preview", req)
        assert p["selected"] == 2 and [x["primary"] for x in p["messages"]] == [
            True,
            False,
        ]
        refused(
            lambda: m.request("start", dict(req, token=p["token"], consent=False)), 403
        )
        refused(
            lambda: m.request(
                "start",
                dict(
                    req,
                    source_refs=req["source_refs"][:1],
                    token=p["token"],
                    consent=True,
                ),
            ),
            409,
        )
        j = launch(m, req)
        assert (
            j["status"] == "completed" and len(j["drafts"]) == 1 and j["processed"] == 2
        )
        d = j["drafts"][0]
        assert d["action"] == "add_source" and d["source_check"]["claim"] == CLAIM
        assert "review_guard" not in d and d["evidence"][0]["uid"] == "m1"
        assert "未选择的私有样本" not in str(j)
        bucket = workspace.binding(w, manifest.authorize(w, 2, 3))
        assert (
            not m.log.receipts(bucket)
            and not m.log.receipts(bucket + "/" + j["id"])
            and not m.log.since(bucket)
        )
        assert w.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0
        assert m.llm.calls == 4


def test_direct_source_approval_links_only_focus_and_preserves_review_guard():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, CHECK, SUPPORT, DRAFT, DONE)
        j = launch(m, request(m, oid))
        req = dict(related(j), index=0)
        pid = m.request("submit", req)["proposal_id"]
        assert pid == m.request("submit", req)["proposal_id"]
        diff = json.loads(
            w.execute("SELECT diff_json FROM proposals WHERE id=?", (pid,)).fetchone()[
                0
            ]
        )
        assert diff["trial"]["source_check"]["quote"] == CONFIRM
        assert "好的，记得" not in str(diff)
        assert [r[0] for r in w.execute("SELECT msg_uid FROM proposal_evidence")] == [
            "m1"
        ]
        result = approval.approve(w, pid, allowed_scope_ids=[3])
        assert result.ok, result
        assert [
            tuple(r) for r in w.execute("SELECT object_id,msg_uid FROM object_sources")
        ] == [(oid, "m1")]
        assert pid == m.request("submit", req)["proposal_id"]
        assert approved.resolve(w, pid)
        w.execute("UPDATE messages SET content='不同措辞' WHERE msg_uid='m2'")
        try:
            approved.resolve(w, pid)
        except approved.Unverified:
            pass
        else:
            raise AssertionError("changed context was accepted")


def test_changed_background_detected_at_confirmation_submission_and_approval():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, CHECK, SUPPORT, DRAFT, DONE)
        req = request(m, oid)
        preview = m.request("preview", req)
        w.execute("UPDATE messages SET content='本次更正' WHERE msg_uid='m2'")
        refused(
            lambda: m.request("start", dict(req, token=preview["token"], consent=True)),
            409,
        )
        j = launch(m, request(m, oid))
        w.execute("UPDATE messages SET content=? WHERE msg_uid='m2'", (CORRECT,))
        refused(lambda: m.request("submit", dict(related(j), index=0)), 409)
        assert m.request("detail", related(j))["source_stale"]
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, CHECK, SUPPORT, DRAFT, DONE)
        j = launch(m, request(m, oid))
        pid = m.request("submit", dict(related(j), index=0))["proposal_id"]
        w.execute("UPDATE messages SET content=? WHERE msg_uid='m2'", (CORRECT,))
        assert not approval.approve(w, pid, allowed_scope_ids=[3]).ok
        assert not w.execute("SELECT 1 FROM object_sources").fetchone()


def test_tampered_report_rejected_at_approval():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, CHECK, SUPPORT, DRAFT, DONE)
        j = launch(m, request(m, oid))
        pid = m.request("submit", dict(related(j), index=0))["proposal_id"]
        w.execute(
            "UPDATE proposals SET diff_json=json_set(diff_json,'$.trial.source_check.quote','伪造原话')"
        )
        assert not approval.approve(w, pid, allowed_scope_ids=[3]).ok


def test_contradiction_protocol_error_and_missing_checks_cannot_produce_draft():
    for answer in (
        CONFLICT,
        dict(result="unclear", reason="不清楚"),
        dict(result="supported", bad=3),
    ):
        with sample() as (cfg, w):
            oid = seed(w, cfg, True)
            m = service(cfg, CHECK, answer, DRAFT, NOTE, DONE)
            j = launch(m, request(m, oid))
            assert j["status"] == "completed" and not j["drafts"]
            assert (
                next(n["source_check"] for n in j["findings"] if n.get("source_check"))[
                    "result"
                ]
                != "supported"
            )
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, DRAFT, DONE)
        j = launch(m, request(m, oid))
        assert j["status"] == "failed" and not j["drafts"]


def test_no_fake_quotes_no_context_substitution_and_no_other_writes():
    for change in (
        dict(ref="m2"),
        dict(field="unrelated"),
        dict(quote="伪造原话"),
        dict(claim="伪造知识原句"),
    ):
        with sample() as (cfg, w):
            oid = seed(w, cfg)
            bad = dict(CHECK, arguments={**CHECK["arguments"], **change})
            m = service(cfg, bad, NOTE, DONE)
            j = launch(m, request(m, oid))
            assert (
                j["status"] == "completed"
                and not j["drafts"]
                and not any(n.get("source_check") for n in j["findings"])
            )
    for change in (
        dict(action="update_object"),
        dict(evidence=["m2"]),
        dict(target=1_000),
        dict(fields={"term": "改名"}),
    ):
        with sample() as (cfg, w):
            oid = seed(w, cfg)
            bad = dict(DRAFT, arguments={**DRAFT["arguments"], **change})
            m = service(cfg, CHECK, SUPPORT, bad, NOTE, DONE)
            j = launch(m, request(m, oid))
            assert j["status"] == "completed" and not j["drafts"]


def test_resume_revalidates_automatic_inspection_and_source_judgment():
    with sample() as (cfg, w):
        oid = seed(w, cfg)

        def offline(_):
            raise RuntimeError("停机")

        m = service(cfg, CHECK, SUPPORT, offline, DRAFT, DONE)
        req = request(m, oid)
        j = launch(m, req)
        assert j["status"] == "failed" and j["recovery"]["tools"] == 2
        recovery = dict(req, parent=j["id"], recover=True)
        refused(lambda: m.request("preview", dict(recovery, source_refs=[])), 409)
        j2 = launch(m, recovery)
        assert (
            j2["status"] == "completed"
            and len(j2["drafts"]) == 1
            and j2["usage"]["calls"] == 2
        )
        assert m.llm.calls == 5


def test_long_message_granularity_time_neighbor_limits_and_private_marker():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg, NOTE, DONE)
        req = request(m, oid)
        w.execute(
            "UPDATE messages SET content=? WHERE msg_uid='m1'",
            ("长" * 12000 + CONFIRM,),
        )
        w.execute("UPDATE messages SET ts_ms=ts_ms+3600000 WHERE msg_uid='empty'")
        args = dict(SCOPE, object=oid)
        item = m.request("sources", dict(args, query="看到灯亮"))["items"][0]
        assert item["part"] == 2 and item["parts"] == 2
        around = m.request("sources", dict(args, ref=item["ref"]))
        assert len(around["after"]) == 1 and around["match"]["text"] == CONFIRM
        first = m.request("sources", dict(args, ref=item["ref"], part=1))["match"]
        refused(
            lambda: m.request(
                "preview",
                dict(req, source_refs=[first["ref"], around["after"][0]["ref"]]),
            )
        )
        j = launch(m, dict(req, source_refs=[first["ref"]]))
        assert j["status"] == "completed" and j["processed"] == 1 and not j["remaining"]
        w.execute("UPDATE messages SET content='蓝灯 secret=abc123' WHERE msg_uid='m1'")
        protected = m.request("sources", args)["items"][0]
        assert protected["protected"] and "abc123" not in str(protected)
        refused(lambda: m.request("preview", dict(req, source_refs=[protected["ref"]])))


def test_same_timestamp_paging_and_changed_identity():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        for i in range(17):
            w.execute(
                "INSERT INTO messages(group_scope_id,msg_uid,content,ts_ms,created_at) VALUES(3,?,'原词试验',1796691600000,?)",
                (f"test{i}", utc_now_iso()),
            )
        m = service(cfg)
        req = dict(SCOPE, object=oid, query="原词")
        p1 = m.request("sources", req)
        p2 = m.request("sources", dict(req, page=2))
        assert (
            p1["more"]
            and not p2["more"]
            and len({r["ref"] for r in p1["items"] + p2["items"]}) == 17
        )
        w.execute("UPDATE account_groups SET state='inactive'")
        refused(lambda: m.request("sources", req), 403)


def test_rank_uses_content_and_early_ties_never_source_labels():
    with sample() as (cfg, w):
        oid = seed(w, cfg, True)
        w.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'origin',?)",
            (oid, "m2", utc_now_iso()),
        )
        w.execute(
            "INSERT INTO messages(group_scope_id,msg_uid,sender_name,content,ts_ms,created_at) VALUES(3,'late','乙',?,1796691605000,?)",
            (CONFIRM, utc_now_iso()),
        )
        m = service(cfg)
        req = dict(SCOPE, object=oid)
        origins = m.request("sources", dict(req, match="origin"))
        assert [i["sender"] for i in origins["items"]] == ["安", "乙", "安"]
        assert origins["items"][0]["field"] == "meaning" and origins["items"][0][
            "common"
        ] == len(CLAIM)
        assert [r["linked"] for r in origins["items"]] == [False, False, True]
        assert m.request("sources", req)["items"][0]["sender"] == "乙"
        assert m.llm.calls == 0


def test_origin_for_chapter_project_alias_and_missing_material():
    with sample() as (cfg, w):
        m = service(cfg)
        work = repo.create_object(
            w, "work", 3, dict(title="雾港", overview="小船在夜半启航。")
        )
        chapter = repo.create_object(
            w,
            "chapter",
            3,
            dict(
                title="北岸",
                order_no=2,
                work_object_id=work,
                content="白云" * 3000 + "船长在北岸找到了雪白的羽毛。",
            ),
        )
        project = repo.create_object(
            w,
            "entity",
            3,
            dict(
                canonical_name="巡游地图",
                entity_type="项目",
                summary="路书第六版启用新车道",
            ),
        )
        w.execute(
            "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at) VALUES(3,'路书',?,?,?)",
            (project, utc_now_iso(), utc_now_iso()),
        )
        for i, s in enumerate(
            (
                "北岸",
                "雾港小船在夜半启航。",
                "我叫北岸",
                "北岸找到了雪白的羽毛",
                "路书第六版启用新车道",
            )
        ):
            w.execute(
                "INSERT INTO messages(group_scope_id,msg_uid,content,ts_ms,created_at) VALUES(3,?,?,?,?)",
                ("add" + str(i), s, 1796691610000 + i, utc_now_iso()),
            )
        for oid, expected in [
            (work, "overview"),
            (chapter, "content"),
            (project, "summary"),
        ]:
            result = m.request("sources", dict(SCOPE, object=oid, match="origin"))
            assert (
                result["items"][0]["field"] == expected
                and result["items"][0]["common"] > 6
            )
            assert result["sampled"] == (oid == chapter)
        other = repo.create_object(
            w,
            "entity",
            3,
            dict(
                canonical_name="无人讨论的领域",
                entity_type="资料",
                summary="没有找到原文",
            ),
        )
        assert not m.request("sources", dict(SCOPE, object=other, match="origin"))[
            "items"
        ]
        assert not m.llm.calls


def test_terms_rechecks_time_text_and_scope_missing_index_keeps_literal_search():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        m = service(cfg)
        req = dict(SCOPE, object=oid, match="terms", query="蓝灯 集合")
        result = m.request("sources", req)
        assert len(result["items"]) == 1 and result["items"][0]["text"] == CONFIRM
        assert "蓝灯" in result["items"][0]["terms"] and not m.llm.calls
        w.execute(
            "UPDATE messages SET content='蓝灯负责集合但旧文字已变化' WHERE msg_uid='m1'"
        )
        assert not m.request("sources", req)["items"]
        m.index_path = m.index_path.with_name("missing.db")
        refused(lambda: m.request("sources", req), 503)
        assert len(m.request("sources", dict(SCOPE, object=oid))["items"]) == 1
        assert not m.index_path.exists()


def test_source_sandbox_refuses_other_visible_object():
    with sample() as (cfg, w):
        oid = seed(w, cfg)
        other = repo.create_object(
            w, "meme", 3, dict(term="别的目标", meaning="这段不应交给模型")
        )
        m = service(cfg, dict(tool="inspect", arguments={"id": other}), NOTE, DONE)
        j = launch(m, request(m, oid))
        assert j["status"] == "completed" and not j["drafts"]
        assert any("只核对一个" in n["detail"] for n in j["findings"])
        assert "这段不应交给模型" not in str(j)


if __name__ == "__main__":
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_")]
    failed = 0
    for key, fn in tests:
        try:
            fn()
            print("PASS", key, flush=True)
        except Exception:
            failed += 1
            print("FAIL", key)
            traceback.print_exc()
    print(len(tests) - failed, "passed,", failed, "failed")
    raise SystemExit(int(bool(failed)))
