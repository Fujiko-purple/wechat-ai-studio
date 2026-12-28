"""Manual end-to-end governance tests. All writes and approvals stay inside the test fixture."""

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval")]
from governance import BASE, MODEL, sample
from wxbot_studio.curator import manual
from wxbot_studio.ontology import approval
from wxbot_studio.ontology.draft_policy import DraftError
from wxbot_studio.storage import db
from contextlib import closing

REQ = dict(BASE, model=MODEL, mode="incremental")
SCOPE = dict(account=2, room=3)
DONE = dict(done=True, summary="检查完成。")
FIND = dict(tool="find", arguments={"query": "蓝灯"})
DRAFT = dict(
    tool="draft",
    arguments=dict(
        action="create_object",
        kind="meme",
        target=None,
        fields={"term": "蓝灯", "meaning": "周四读书会集合信号"},
        evidence=["m3", "m4"],
        reason="确认长期约定",
        positives=["蓝灯是什么", "读书会集合信号"],
        negatives=["远足路线"],
    ),
)
CLASS = dict(
    tool="classify",
    arguments=dict(
        name="活动口令",
        definition="集体活动中的固定口令",
        include=["已确认"],
        exclude=["设备灯"],
        examples=["蓝灯是哪个活动的信号"],
        counterexamples=["充电器闪灯"],
        evidence=["m3"],
    ),
)


def scripted(*outputs):
    def llm(messages):
        assert "绝不能发给模型的外群测试标志" not in str(messages)
        action = outputs[llm.calls] if llm.calls < len(outputs) else DONE
        llm.calls += 1
        if callable(action):
            action = action(messages)
        return {"content": json.dumps(action, ensure_ascii=False), "usage": {"total_tokens": 100}}

    llm.calls = 0
    return llm


def service(cfg, *outputs):
    return manual.Manual(cfg, spawn=lambda fn: fn(), llm=scripted(*outputs))


def refused(do, code=400):
    try:
        do()
    except manual.Problem as exc:
        assert exc.status == code, (exc, code)
        return
    raise AssertionError("operation should be refused")


def launch(m, req=REQ):
    preview = m.request("preview", req)
    job = m.request("start", dict(req, token=preview["token"], consent=True))
    return m.request("detail", {**SCOPE, **job})


def related(job):
    return dict(SCOPE, id=job["id"])


def test_readonly_plan_and_scope_confirmation():
    with sample() as (cfg, w):
        m = service(cfg)
        assert m.request("history", SCOPE)["runs"] == []
        p = m.request("preview", REQ)
        assert p["total"] == 4 and p["selected"] == 4
        assert not m.log.path.exists() and not m.llm.calls
        body = dict(REQ, token=p["token"], consent=True)
        refused(lambda: m.request("start", dict(body, consent=False)), 403)
        refused(lambda: m.request("start", dict(body, consent="true")), 403)
        refused(lambda: m.request("start", dict(body, task="替换任务")), 409)
        refused(lambda: m.request("preview", dict(body, room=4)), 403)
        refused(lambda: m.request("preview", dict(body, object=1)))
        refused(lambda: m.request("preview", dict(body, batches=999)))
        refused(lambda: m.request("preview", dict(body, start="")))
        w.execute("UPDATE messages SET content='改变过' WHERE msg_uid='m1'")
        refused(lambda: m.request("start", body), 409)
        assert not m.log.path.exists() and not m.llm.calls


def test_local_range_empty_no_coverage_and_no_world_writes():
    with sample() as (cfg, w):
        m = service(cfg)
        req = dict(REQ, start="2026-12-07", end="2026-12-07", model="local")
        count = w.execute("PRAGMA data_version").fetchone()[0]
        job = launch(m, req)
        assert job["status"] == "completed" and job["processed"] == 0 and job["findings"]
        assert launch(m, dict(REQ, model="local"))["processed"] == 4 and m.llm.calls == 0
        assert m.request("options", {})["groups"][0]["since"] == ""
        refused(lambda: launch(m, dict(req, model=MODEL)))
        assert launch(m, dict(REQ, mode="range"))["processed"] == 4
        assert m.request("preview", REQ)["eligible"] == 4
        assert count == w.execute("PRAGMA data_version").fetchone()[0]


def test_real_draft_review_and_idempotent_recover():
    with sample() as (cfg, w):
        m = service(cfg, FIND, DRAFT, DONE)
        before = w.execute("PRAGMA data_version").fetchone()[0]
        job = launch(m)
        assert job["status"] == "completed" and job["drafts"], job
        assert job["processed"] == 4 and job["remaining"] == 0
        assert before == w.execute("PRAGMA data_version").fetchone()[0]
        d = job["drafts"][0]
        assert d["trial"]["status"] == "ok", d["trial"]
        assert len(d["trial"]["cases"]) == 3 and len(d["evidence"]) == 2
        assert "payload" not in d and d["index"] == 0 and d["proposal_id"] is None
        request = dict(related(job), index=0)
        refused(lambda: m.request("submit", dict(request, index=True)))
        refused(lambda: m.request("submit", dict(request, room=4)), 403)
        pid = m.request("submit", request)["proposal_id"]
        assert pid == m.request("submit", request)["proposal_id"]
        assert w.execute("SELECT count(*) FROM objects").fetchone()[0] == 0
        assert w.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1
        diff = json.loads(w.execute("SELECT diff_json FROM proposals").fetchone()[0])
        assert diff["trial"]["cases"] == d["trial"]["cases"]
        assert approval.approve(w, pid, allowed_scope_ids=[3]).ok
        assert w.execute("SELECT count(*) FROM object_sources").fetchone()[0] == 2
        assert pid == m.request("submit", request)["proposal_id"]
        assert m.request("detail", related(job))["drafts"][0]["proposal_id"] == pid


def test_scope_revoked_and_changed_sources():
    with sample() as (cfg, w):
        m = service(cfg, FIND, DRAFT, DONE)
        job = launch(m)
        w.execute("UPDATE messages SET content='修改后的原文' WHERE msg_uid='m1'")
        row = m.request("detail", related(job))
        assert row["drafts"][0]["evidence"][0]["stale"]
        try:
            m.request("submit", dict(related(job), index=0))
        except DraftError:
            pass
        else:
            raise AssertionError("changed source")
        assert not w.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (job["id"],)).fetchone()
        assert m.request("preview", REQ)["eligible"] == 1
        w.execute("UPDATE account_groups SET state='inactive'")
        refused(lambda: m.request("detail", related(job)), 403)
        assert not m.request("options", {})["groups"]


def test_no_implicit_scope_and_no_model_publish():
    with sample() as (cfg, w):
        m = service(cfg, dict(tool="submit", arguments={}), dict(tool="approve", arguments={}))
        failed = launch(m)
        assert failed["status"] == "failed" and not failed["drafts"]
        assert m.request("preview", REQ)["eligible"] == 4
        other = service(
            cfg, FIND, dict(tool="draft", arguments=dict(DRAFT["arguments"], evidence=["foreign"])), DONE
        )
        job = launch(other, dict(REQ, mode="range"))
        assert not job["drafts"] and any("未执行" in f["title"] for f in job["findings"])
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_late_arrival_and_long_post_resume():
    with sample() as (cfg, w):
        w.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("很" * 25000,))
        m = service(cfg)
        req = dict(REQ, batches=1)
        first = launch(m, req)
        assert first["status"] == "partial" and first["processed"] == 2
        second = launch(m, req)
        assert second["processed"] == 0 and second["remaining"] == 2
        last = launch(m, dict(REQ, start="", batches=3))
        assert last["processed"] == 2 and last["status"] == "completed"
        assert m.request("preview", REQ)["eligible"] == 0
        w.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at)"
            " VALUES('late',3,'迟到',1796691599000,'2026-12-10')"
        )
        assert m.request("preview", REQ)["eligible"] == 1
        assert launch(m, dict(REQ, start=""))["processed"] == 1


def test_range_continuation_separate_from_global_coverage():
    with sample() as (cfg, w):
        w.execute("UPDATE messages SET content=? WHERE msg_uid='m1'", ("文" * 15000,))
        m = service(cfg)
        req = dict(REQ, mode="range")
        first = launch(m, req)
        assert first["processed"] == 2 and first["remaining"] == 2
        next_req = dict(req, parent=first["id"], resume=True, batches=2)
        refused(lambda: m.request("preview", dict(next_req, task="换了任务")))
        assert launch(m, next_req)["remaining"] == 0
        assert m.request("preview", REQ)["eligible"] == 4
        assert m.request("preview", req)["eligible"] == 4


def test_later_correction_can_withdraw_earlier_unsubmitted_draft():
    with sample() as (cfg, w):
        w.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at)"
            " VALUES('later',3,?,1796691600001,'2026-12-08')",
            ("取消本群蓝灯约定" + "。" * 11990,),
        )
        correction = dict(tool="supersede", arguments=dict(index=0, evidence=["m1"], reason="已明确取消"))
        m = service(cfg, FIND, DRAFT, DONE, correction, DONE)
        job = launch(m, dict(REQ, batches=2))
        assert job["status"] == "completed" and job["processed"] == 5
        assert not job["drafts"] and job["discarded"][0]["reason"] == "已明确取消"
        old = job["discarded"][0]
        assert old["corrected_in"] == 2 and old["change"]["term"] == "蓝灯"
        assert {r["uid"] for r in old["prior_evidence"]} == {"m1", "m2"}
        assert len(old["correction"]) == 1 and "取消本群蓝灯约定" in old["correction"][0]["text"]
        assert "correction_refs" not in old and "prior_refs" not in old
        w.execute("UPDATE messages SET content='不同的版本' WHERE msg_uid='later'")
        updated = m.request("detail", related(job))["discarded"][0]
        assert updated["correction"][0]["stale"] and "不同的版本" not in str(updated)
        assert all(not e.get("stale") for e in updated["prior_evidence"])
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_cancellation_and_repeated_start():
    with sample() as (cfg, w):
        queue = []
        m = manual.Manual(cfg, llm=scripted(FIND, DRAFT, DONE), spawn=queue.append)
        payload = dict(REQ, token=m.request("preview", REQ)["token"], consent=True)
        job = m.request("start", payload)
        assert job == m.request("start", payload) and len(queue) == 1
        refused(lambda: launch(m), 409)
        m.request("cancel", related(job))
        queue[0]()
        assert m.request("detail", related(job))["status"] == "cancelled"
        assert m.llm.calls == 0
        nxt = m.request("start", dict(REQ, token=m.request("preview", REQ)["token"], consent=True))
        with closing(db.connect(m.log.path)) as log:
            log.execute("UPDATE jobs SET lease=0 WHERE id=?", (nxt["id"],))
        queue[1]()
        assert m.request("detail", related(nxt))["status"] == "failed"
        assert m.request("preview", REQ)["eligible"] == 4


def test_inflight_stop_and_failure_discard_partial_draft():
    with sample() as (cfg, w):
        queue = []

        def stop(_):
            m.request("cancel", related(job))
            return DONE

        m = manual.Manual(cfg, llm=scripted(FIND, DRAFT, stop), spawn=queue.append)
        job = launch(m)
        queue[0]()
        final = m.request("detail", related(job))
        assert final["status"] == "cancelled" and not final["drafts"]
        assert m.request("preview", REQ)["eligible"] == 4

        def fail(_):
            raise OSError("secret-in-error")

        failure = launch(service(cfg, FIND, DRAFT, fail))
        assert (
            failure["status"] == "failed" and not failure["drafts"] and "secret-in-error" not in str(failure)
        )
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_malformed_action_is_never_executed_logged_or_copied_to_retry():
    from wxbot_studio.curator import session

    for malformed, hint in [('{"tool":"find"}{"tool":"observe"}', "多余内容"),
                            ('{"tool":"find","arguments":{}},"purpose":"未执行"}', "闭合位置"),
                            ('{"tool":"fi', "未闭合"), ('{"x":1,"x":2}', "重复字段"),
                            ('[]', "单个 JSON 对象"), ('bad', "第 1 行")]:
        assert not session.parse(malformed)[0]
        assert hint in session._action_problem(malformed, "invalid_json")
    with sample() as (cfg, w):
        calls = []

        def model(messages):
            calls.append(messages)
            assert "不可回显的响应" not in str(messages)
            if len(calls) == 1:
                return {"content": '{"tool":"find","arguments":{"query":"不可回显的响应"}}{}'}
            assert "多余内容" in str(messages)
            return {"content": json.dumps(DONE)}

        service = manual.Manual(cfg, spawn=lambda fn: fn(), llm=model)
        job = launch(service, dict(REQ, mode="range"))
        assert job["status"] == "completed" and len(calls) == 2
        assert all(e["kind"] != "tool" for e in job["events"])
        event = next(e for e in job["events"] if e["kind"] == "model" and e["status"] == "error")
        assert "多余内容" in event["summary"]
        detail = service.request("event", dict(related(job), seq=event["seq"]))
        assert set(detail["output"]) == {"code", "chars"} and detail["output"]["code"] == "invalid_json"
        assert "不可回显的响应" not in str([detail, job])
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_multiple_names_use_one_authorized_lookup_after_invalid_action():
    with sample() as (cfg, w):
        turns = []

        def model(messages):
            turns.append(messages)
            assert "不要执行的请求" not in str(messages)
            if len(turns) == 1:
                return {"content": '{"tool":"find","arguments":{"query":"不要执行的请求"}}{}'}
            if len(turns) == 2:
                assert '"any"' in str(messages[2]["content"])
                assert "停止输出" in messages[-1]["content"] and "inspect_many" in messages[-1]["content"]
                return {"content": json.dumps(dict(tool="catalog", arguments=dict(any=["蓝灯", "黄灯"], limit=8)))}
            return {"content": json.dumps(DONE)}

        agent = manual.Manual(cfg, spawn=lambda fn: fn(), llm=model)
        job = launch(agent, dict(SCOPE, model=MODEL, mode="catalog", task="核对两个名称"))
        assert job["status"] == "completed" and len(turns) == 3
        assert [e["tool"] for e in job["events"] if e["kind"] == "tool"] == ["catalog"]
        assert "不要执行的请求" not in str(job)
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_long_summary_is_rejected_without_echo_and_corrected_within_budget():
    with sample() as (cfg, w):
        def retry(messages):
            assert "1200" in messages[-1]["content"] and "600" in messages[-1]["content"]
            assert "越界段落" not in str(messages)
            return DONE

        run = service(cfg, dict(done=True, summary="越界段落" * 301), retry)
        job = launch(run, dict(SCOPE, model=MODEL, mode="catalog", task="逐项简述差异"))
        assert job["status"] == "completed" and job["usage"]["calls"] == 2
        assert "越界段落" not in str(job)
        assert not any(e["kind"] == "tool" for e in job["events"])
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_nested_intent_gets_corrective_feedback_without_logging_or_using_arguments():
    from wxbot_studio.curator import session

    for tool in ("catalog", "inspect_many", "find", "inspect"):
        raw = dict(tool=tool, arguments={"ids": [2], "purpose": "放错位置的说明"})
        assert session.parse(json.dumps(raw)) == (None, "nested_purpose", "")
    with sample() as (cfg, w):
        def repair(messages):
            assert "把 purpose 移出 arguments" in str(messages)
            assert "放错位置的说明" not in str(messages)
            return dict(tool="catalog", arguments={"any": ["蓝灯"]}, purpose="核对词条")

        run = service(cfg, dict(tool="inspect_many", arguments=dict(ids=[2], purpose="放错位置的说明")),
                      repair, DONE)
        job = launch(run, dict(SCOPE, mode="catalog", model=MODEL, task="核实词条"))
        assert job["status"] == "completed"
        assert "放错位置的说明" not in str(job)
        assert [e["tool"] for e in job["events"] if e["kind"] == "tool"] == ["catalog"]
        assert not w.execute("SELECT 1 FROM proposals").fetchone()


def test_activity_target_is_structural_and_does_not_promote_arguments():
    from wxbot_studio.curator.activity import Activity

    events = []
    trace = Activity({"events": events}, lambda _: None)
    with trace.running("tool", "核对", tool="inspect_many", intent="核对近似条目",
                       inputs={"ids": [8, 13], "query": "只在详情可用"}) as record:
        record.result("返回两项", {"items": []})
    assert events[0]["subject"] == "#8、#13" and events[0]["intent"] == "核对近似条目"
    assert "只在详情可用" not in str(events)
    with trace.running("tool", "阅读", tool="read_material", inputs={"id": 4, "version": 2, "page": 3}):
        pass
    assert events[-1]["subject"] == "#4 · v2 · 第 3 页"
    for params in ({"ids": [1, True]}, {"id": "非编号"}, {"id": -1}, {"id": 2**54}, {"query": "不展示"}):
        with trace.running("tool", "读取", tool="inspect", inputs=params):
            pass
        assert "subject" not in events[-1]


def test_class_is_private_and_followup_is_group_scoped():
    with sample() as (cfg, w):

        def judge(messages):
            assert "蓝灯是哪个活动的信号" in str(messages) and "以后每周四" not in str(messages)
            assert "expected" not in str(messages)
            return {"matches": [True, False]}

        m = service(cfg, CLASS, judge, DONE)
        job = launch(m, dict(REQ, mode="range"))
        assert job["classes"] and len(job["classes"][0]["test"]["cases"]) == 2
        assert not job["drafts"] and not w.execute("SELECT 1 FROM objects").fetchone()
        refused(lambda: m.request("submit", dict(related(job), index=0)))

        def follow(messages):
            assert "活动口令" in str(messages)
            assert "上轮提出的分类草案" in messages[0]["content"]
            assert "list_views" in messages[0]["content"]
            return DONE

        m2 = service(cfg, follow)
        assert launch(m2, dict(REQ, mode="range", parent=job["id"]))["status"] == "completed"
        refused(lambda: m.request("preview", dict(REQ, parent="unknown")), 404)


def test_discard_retains_failed_probe_without_allowing_submit():
    with sample() as (cfg, w):
        m = service(
            cfg,
            FIND,
            DRAFT,
            dict(tool="discard", arguments={"number": 1, "reason": "检索混入无关片段"}),
            DONE,
        )
        job = launch(m)
        assert not job["drafts"] and job["discarded"][0]["trial"]["cases"]
        refused(lambda: m.request("submit", dict(related(job), index=0)))


def test_browser_endpoints_no_implicit_execution():
    from fastapi.testclient import TestClient
    from wxbot_studio.admin.app import create_app
    from wxbot_studio.admin.security import CSRF_COOKIE

    with sample() as (cfg, w):
        app = create_app(cfg)
        base = "http://127.0.0.1:" + str(app.state.policy.port)
        client = TestClient(app, base_url=base)
        page = client.get("/govern")
        assert page.status_code == 200 and "知识管家" in page.text
        assert "gov-task" in page.text and "gov-dialog" in page.text
        assert client.post("/api/govern/options", json={}).status_code == 403

        def send(action, body):
            return client.post(
                "/api/govern/" + action,
                json=body,
                headers={"origin": base, "x-csrf-token": client.cookies.get(CSRF_COOKIE)},
            )

        assert len(send("options", {}).json()["groups"]) == 1
        assert send("history", dict(SCOPE, room=4)).status_code == 403
        data = send("preview", dict(REQ, model="local")).json()
        assert data["total"] == 4 and not manual.Journal(cfg.path("paths.world_db")).path.exists()
        assert send("start", dict(REQ, model="local", token="bad")).status_code == 409
        m = service(cfg, FIND, DRAFT, DONE)
        job = launch(m)
        res = send("submit", dict(related(job), index=0))
        assert res.status_code == 200
        pid = res.json()["proposal_id"]
        page = client.get("/inbox/" + str(pid)).text
        assert "送审前的检索对照" in page and "远足路线" in page
        assert "直接证据" in page and not w.execute("SELECT 1 FROM objects").fetchone()


def test_archived_console_and_governance_without_wechat_or_old_source():
    """Only the model is scripted; pages, tools, drafts and scope checks are real."""
    from dataclasses import replace
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from wxbot_studio.admin.app import create_app
    from wxbot_studio.admin.security import CSRF_COOKIE
    from wxbot_studio.core.config import deep_merge

    with sample() as (cfg, world):
        missing = cfg.base_dir / "old-program-not-present" / "messages.db"
        cfg = replace(cfg, raw=deep_merge(cfg.raw, {"v3": {"db_path": str(missing)}}))
        agent = service(cfg, FIND, DRAFT, DONE)
        # A login check, Hook connection or online-source fallback must fail this test.
        # Keep Windows asyncio's internal socketpair available to TestClient.
        with patch("socket.create_connection", side_effect=AssertionError("Unexpected network dependency")):
            app = create_app(cfg)
            assert not app.state.router_errors
            base = "http://127.0.0.1:" + str(app.state.policy.port)
            with TestClient(app, base_url=base) as client:
                for page in ("/studio", "/rooms", "/wiki", "/govern", "/views/map", "/assistant"):
                    response = client.get(page)
                    assert response.status_code == 200, (page, response.status_code)

                def send(path, body, status=200):
                    response = client.post(
                        "/api/" + path,
                        json=body,
                        headers={"origin": base, "x-csrf-token": client.cookies.get(CSRF_COOKIE)},
                    )
                    assert response.status_code == status, response.text
                    return response.json()

                available = send("rooms/open", {})
                assert not available["recent"] and len(available["groups"]) == 1
                archived = send("rooms/messages", dict(SCOPE, source="archive"))
                assert len(archived["rows"]) == 4 and "蓝灯" in str(archived)
                assert "绝不能发给模型的外群测试标志" not in str(archived)
                send("rooms/messages", dict(SCOPE, source="recent"), 409)

                before = world.execute("PRAGMA data_version").fetchone()[0]
                with patch("wxbot_studio.admin.routers.govern.Manual", return_value=agent):
                    assert len(send("govern/options", {})["groups"]) == 1
                    preview = send("govern/preview", REQ)
                    job = send("govern/start", dict(REQ, token=preview["token"], consent=True))
                    result = send("govern/detail", dict(SCOPE, **job))
                    assert result["status"] == "completed" and result["drafts"]
                    assert result["drafts"][0]["trial"]["status"] == "ok"
                    assert agent.llm.calls == 3
                    send("govern/history", dict(SCOPE, room=4), 403)
                assert before == world.execute("PRAGMA data_version").fetchone()[0]
                assert not world.execute("SELECT 1 FROM proposals").fetchone()
                assert not missing.exists()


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
