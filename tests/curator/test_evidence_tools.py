"""Bounded passages, library-only probes and answerability checks in a synthetic room."""

from contextlib import contextmanager
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import (
    DONE,
    FIND,
    DRAFT,
    REQ,
    refused,
    launch,
    related,
    service,
    sample,
)
from test_view_flow import seed_projects, DESIGN, VIEW_REQUEST
from test_session import interrupt, recover, event, tool
from test_recheck import base
from test_view_tools import save
from wxbot_studio.curator import evidence_tools, manifest, workspace
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.ontology import approval, repo
from wxbot_studio.search import indexer, syncer
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan


@contextmanager
def library():
    with base() as (cfg, w, idx):
        ids = seed_projects(w)
        for o in indexer.list_objects(w):
            header, body = indexer.compose_object_text(o["object_type"], o)
            indexer.write_object_chunks(
                idx,
                object_id=o["object_id"],
                scope_id=o["scope_id"],
                header=header,
                body=body,
            )
        syncer.IndexSyncer(w, idx).run_once()
        inv = Inventory(w, manifest.authorize(w, 2, 3))
        yield cfg, w, idx, ids, inv


PROBE = tool(
    "test_retrieval",
    target=1,
    positives=["风廊原型", "游戏开发原型"],
    negatives=["蓝灯"],
)
QUERY = tool("catalog", query="游戏")
JUDGE = tool("check_support", number=1)


class Tests(unittest.TestCase):
    def test_target_trial_is_required_and_records_actual_choices(self):
        with library() as (cfg, w, idx, ids, inv):
            request = dict(VIEW_REQUEST, object=ids[0], test_target=True)
            m = service(cfg, DONE, PROBE, DONE)
            j = launch(m, request)
            self.assertEqual(j["status"], "completed", j["summary"])
            self.assertTrue(
                any("先调用 test_retrieval" in e["summary"] for e in j["events"])
            )
            exp = next(f["experiment"] for f in j["findings"] if f.get("experiment"))
            self.assertEqual(exp["target"], ids[0])
            self.assertTrue(exp["cases"][0]["baseline"]["first"])
            self.assertIn("解谜项目", exp["cases"][0]["baseline"]["excerpt"])
            for row in exp["cases"]:
                self.assertEqual(
                    len(row["baseline"]["first"]), row["baseline"]["selected_count"]
                )
            self.assertNotIn("每周四读书会", str(exp))
            for step in [
                tool(
                    "test_retrieval",
                    target=ids[1],
                    positives=["风廊", "游戏开发"],
                    negatives=["蓝灯"],
                ),
                tool(
                    "test_retrieval",
                    target=ids[0],
                    positives=["风廊"],
                    negatives=["蓝灯"],
                ),
                DONE,
            ]:
                bad = launch(
                    service(cfg, step, DONE),
                    dict(request, task="只核对选择的知识" + str(step)[:53]),
                )
                self.assertEqual(bad["status"], "failed")
                self.assertFalse(any(f.get("experiment") for f in bad["findings"]))

    def test_target_request_bound_by_scope_signature_and_recovery(self):
        with library() as (cfg, w, idx, ids, inv):
            request = dict(VIEW_REQUEST, object=ids[0], test_target=True)
            m = service(cfg, PROBE, interrupt)
            for fields in (
                {"object": None},
                {"model": "local"},
                {"test_target": 1},
                {"mode": "range"},
            ):
                refused(lambda: m.request("preview", dict(request, **fields)))
            p = m.request("preview", request)
            self.assertTrue(p["test_target"])
            altered = dict(request, test_target=False, token=p["token"], consent=True)
            refused(lambda: m.request("start", altered), 409)
            job = launch(m, request)
            self.assertTrue(job["recovery"])
            req = recover(job, request)
            refused(lambda: m.request("preview", dict(req, test_target=False)), 409)
            r = launch(service(cfg, DONE), req)
            self.assertEqual(r["status"], "completed", r["summary"])
            self.assertEqual(len([f for f in r["findings"] if f.get("experiment")]), 1)
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_library_probe_compares_candidate_while_never_searching_chat(self):
        with library() as (cfg, w, idx, ids, inv):
            trace = []
            idx.set_trace_callback(trace.append)
            data = evidence_tools.test_retrieval(
                inv, idx, PROBE["arguments"], ids, [], None, 1796745600000
            )
            self.assertEqual(data["status"], "ok")
            self.assertTrue(
                all(
                    row["baseline"]["selected"] == row["positive"]
                    for row in data["cases"]
                )
            )
            selects = " ".join(trace)
            self.assertIn("fts_chunks MATCH", selects)
            self.assertNotIn("fts_messages", selects)
            self.assertNotIn("fts_episodes", selects)
            self.assertNotIn("外群专有", str(data))
            m = service(
                cfg,
                QUERY,
                DESIGN,
                {"matches": [True, False]},
                tool("test_retrieval", **PROBE["arguments"], draft_view="开发中项目"),
                DONE,
            )
            j = launch(m, VIEW_REQUEST)
            self.assertEqual(j["status"], "completed", j["summary"])
            r = next(f["experiment"] for f in j["findings"] if f.get("experiment"))
            self.assertEqual(r["view"], "开发中项目")
            self.assertEqual([q["triggered"] for q in r["cases"]], [False, True, False])
            self.assertTrue(any("assisted" in q for q in r["cases"]))
            self.assertNotIn("绝不能发给模型", str(j))
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_catalogue_only_cannot_escape_by_empty_list_or_web_plan(self):
        with library() as (cfg, w, idx, ids, inv):
            for allowed in [(), (ids[-1],), (True,), ("oops",)]:
                req = RecallRequest(
                    SearchPlan(intent="local", standalone_query="游戏 蓝灯"),
                    inv.scope,
                    3,
                    before_ms=1796745600000,
                    catalogue_ids=allowed,
                )
                self.assertFalse(run_recall(req, world=w, index=idx).candidates)
            normal = RecallRequest(
                SearchPlan(intent="local", standalone_query="蓝灯"),
                inv.scope,
                3,
                before_ms=1796745600000,
            )
            self.assertTrue(
                any(
                    c.msg_uid for c in run_recall(normal, world=w, index=idx).candidates
                )
            )

    def test_scope_version_and_query_checks(self):
        with library() as (cfg, w, idx, ids, inv):

            def probe(seen, **patch):
                args = dict(PROBE["arguments"], **patch)
                return evidence_tools.test_retrieval(
                    inv, idx, args, seen, [], None, 1796745600000
                )

            for patch in (
                dict(target=ids[-1]),
                dict(target=True),
                dict(query="x"),
                dict(positives=[]),
                dict(negatives=["蓝灯", "蓝灯？"]),
                dict(negatives=["风廊原型"]),
                dict(positives=["过长" * 80]),
                dict(positives=["？"]),
                dict(draft_view="不存在"),
            ):
                with self.assertRaises(manifest.Problem):
                    probe(ids, **patch)
            with self.assertRaises(manifest.Problem):
                probe(set())
            idx.execute("UPDATE chunks SET source_version=200 WHERE parent_id='1'")
            self.assertEqual(probe(ids)["status"], "unavailable")
            w.execute("UPDATE groups SET enabled=0 WHERE scope_id=3")
            with self.assertRaises(manifest.Problem):
                probe(ids)

    def test_probe_must_read_the_view_and_repeats_on_recovery(self):
        with library() as (cfg, w, idx, ids, inv):
            log = workspace.Journal(cfg.path("paths.world_db"))
            ref = save(
                log, workspace.binding(w, inv.scope), "自研记录", {"any": ["游戏开发"]}
            )
            query = tool("test_retrieval", **PROBE["arguments"], view=ref)
            m = service(cfg, QUERY, query, tool("read_view", **ref), query, DONE)
            # Refused tool calls are not implicitly assumed to have been completed.
            j = launch(m, VIEW_REQUEST)
            self.assertTrue(
                any(
                    e["tool"] == "test_retrieval" and e["status"] == "error"
                    for e in j["events"]
                )
            )
            self.assertTrue(
                any(
                    e["tool"] == "test_retrieval" and e["status"] == "ok"
                    for e in j["events"]
                )
            )
            j = launch(
                service(cfg, QUERY, tool("read_view", **ref), query, interrupt),
                VIEW_REQUEST,
            )
            resumed = launch(service(cfg, DONE), recover(j, VIEW_REQUEST))
            self.assertEqual(resumed["status"], "completed", resumed["summary"])
            self.assertEqual(
                len([f for f in resumed["findings"] if "experiment" in f]), 1
            )
            self.assertEqual(resumed["usage"]["calls"], 1)

    def test_agent_passage_links_have_no_material_and_require_original_text(self):
        from types import SimpleNamespace
        from wxbot_studio.admin.routers.govern import govern_api

        with sample() as (cfg,w):
            book = repo.create_object(w,"work",3,{"title":"长篇"})
            chapter = repo.create_object(w,"chapter",3,dict(work_object_id=book,order_no=1,
                title="清晨",content="未读"*3003+"雨中听到脚步",chapter_summary="转述听到脚步"))
            req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(cfg=cfg)))
            m=service(cfg,tool("read_passage",id=chapter,query="听到脚步"),
                      tool("read_passage",id=chapter,field="chapter_summary",query="听到脚步"),DONE)
            job=launch(m,dict(VIEW_REQUEST,object=chapter))
            steps=[e for e in job["events"] if e.get("tool")=="read_passage"]
            reports=[json.loads(govern_api(req,"event",dict(related(job),seq=e["seq"])).body)
                     for e in steps]
            self.assertEqual(len(reports),2)
            self.assertEqual(reports[0]["reader"],
                f"/bookshelf/{book}?chapter={chapter}&page=4&position=6009&length=4&version=1#passage")
            self.assertNotIn("reader",reports[1])
            self.assertNotIn("听到脚步",reports[0]["reader"])

    def test_long_chapter_offsets_and_parent_isolation(self):
        with sample() as (cfg, w):
            book = repo.create_object(w, "work", 3, {"title": "暮渡"})
            content = "上文" * 31000 + "石阶\n右侧" + "下文" * 52000 + "石阶在左"
            chapter = repo.create_object(
                w,
                "chapter",
                3,
                {
                    "title": "上篇",
                    "work_object_id": book,
                    "order_no": 1,
                    "content": content,
                    "chapter_summary": "概述不能当作原文",
                },
            )
            inv = Inventory(w, manifest.authorize(w, 2, 3))

            def read(**patch):
                return evidence_tools.read_passage(
                    inv, {"id": chapter, **patch}, {chapter}
                )

            first = read(query="石阶", limit=200)
            self.assertEqual(first["hit"], 62000)
            self.assertTrue(first["chapter_text"])
            self.assertEqual(first["text"], content[first["start"] : first["end"]])
            self.assertEqual(first["length"], len(content))
            self.assertIn(
                "石阶在左", read(query="石阶", offset=first["next_match"])["text"]
            )
            self.assertNotIn("概述", first["text"])
            self.assertFalse(read(field="chapter_summary")["chapter_text"])
            self.assertFalse(read(query="无匹配")["found"])
            for args in (
                {"limit": 99999},
                {"id": True},
                {"offset": -1},
                {"field": "msg_uid"},
                {"op": "write"},
            ):
                with self.assertRaises(manifest.Problem):
                    read(**args)
            repo.archive_object(w, book, 1)
            with self.assertRaises(manifest.Problem):
                read(query="石阶")

    def test_original_text_is_scoped_and_blocked_on_changed_checkpoint(self):
        with library() as (cfg, w, idx, ids, inv):
            for guessed in (ids[-1], ids[0]):
                with self.assertRaises(manifest.Problem):
                    evidence_tools.read_passage(inv, dict(id=guessed), set())
            m = service(
                cfg, QUERY, tool("read_passage", id=ids[0], query="项目"), interrupt
            )
            first = launch(m, VIEW_REQUEST)
            response = event(
                m,
                first,
                next(e for e in first["events"] if e["tool"] == "read_passage"),
            )
            self.assertIn("解谜项目", response["output"]["text"])
            w.execute("UPDATE entities SET summary='其他版本' WHERE object_id=1")
            late = service(cfg, DONE)
            job = launch(late, recover(first, VIEW_REQUEST))
            self.assertFalse(late.llm.calls)
            self.assertEqual(job["status"], "failed")

    def test_support_check_only_receives_compiled_target_and_no_labels(self):
        with sample() as (cfg, w):

            def judge(messages):
                text = json.dumps(messages, ensure_ascii=False)
                self.assertNotIn("管理员要求", text)
                self.assertNotIn("远足路线", text)
                self.assertNotIn("expected", text)
                self.assertNotIn("positive", text)
                self.assertIn("周四读书会集合信号", text)
                self.assertEqual(len(messages), 2)
                return {"matches": [True, True]}

            m = service(cfg, FIND, DRAFT, JUDGE, judge, interrupt)
            j = launch(m)
            self.assertEqual(j["recovery"]["tools"], 3)
            after = launch(service(cfg, DONE), recover(j))
            self.assertEqual(after["usage"]["calls"], 1)
            self.assertEqual(after["status"], "completed", after["summary"])
            s = after["drafts"][0]["trial"]["support"]
            self.assertEqual(s["status"], "ok")
            self.assertIsNone(s["cases"][-1]["supported"])
            pid = m.request("submit", dict(related(after), index=0))["proposal_id"]
            self.assertTrue(approval.approve(w, pid).ok)
            self.assertIn(
                "support",
                json.loads(w.execute("SELECT diff_json FROM proposals").fetchone()[0])[
                    "trial"
                ],
            )

    def test_bad_support_output_and_nested_failure_cannot_fake_success(self):
        with sample() as (cfg, w):
            j = launch(service(cfg, FIND, DRAFT, JUDGE, {"matches": [True]}, DONE))
            self.assertEqual(
                j["drafts"][0]["trial"]["support"]["status"], "unavailable"
            )
            self.assertTrue(
                any(
                    e["label"] == "独立证据检查" and e["status"] == "error"
                    for e in j["events"]
                )
            )
        with sample() as (cfg, w):
            m = service(cfg, FIND, DRAFT, JUDGE, interrupt, DONE)
            j = launch(m)
            self.assertEqual(j["status"], "failed")
            self.assertFalse(j["drafts"])
            self.assertEqual(j["recovery"]["tools"], 2)
            self.assertEqual(m.llm.calls, 4)

    def test_signed_verification_is_not_optional_for_model_or_resume(self):
        with sample() as (cfg, w):
            req = dict(REQ, verify_drafts=True)

            def done(msg):
                self.assertIn("support", str(msg))
                self.assertFalse(
                    any(
                        row["role"] == "assistant" and "check_support" in row["content"]
                        for row in msg
                    )
                )
                return DONE

            m = service(cfg, FIND, DRAFT, {"matches": [True, True]}, done)
            preview = m.request("preview", req)
            self.assertTrue(preview["verify_drafts"])
            refused(
                lambda: m.request(
                    "start", dict(REQ, token=preview["token"], consent=True)
                ),
                409,
            )
            refused(lambda: m.request("preview", dict(REQ, verify_drafts=1)))
            refused(
                lambda: m.request("preview", dict(VIEW_REQUEST, verify_drafts=True))
            )
            job = launch(m, req)
            self.assertEqual(job["status"], "completed", job["summary"])
            event = next(e for e in job["events"] if e["tool"] == "check_support")
            self.assertEqual(event["requested_by"], "policy")
            self.assertEqual(job["usage"]["calls"], 4)
            self.assertEqual(job["drafts"][0]["trial"]["support"]["status"], "ok")
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_recovery_finishes_an_interrupted_required_check_only_once(self):
        with sample() as (cfg, w):
            req = dict(REQ, verify_drafts=True)
            first = launch(service(cfg, FIND, DRAFT, interrupt), req)
            self.assertEqual(first["recovery"]["tools"], 2)
            refused(lambda: service(cfg).request("preview", recover(first)), 409)
            second = launch(
                service(cfg, {"matches": [True, True]}, interrupt), recover(first, req)
            )
            self.assertEqual(second["recovery"]["tools"], 3)
            last = launch(service(cfg, DONE), recover(second, req))
            self.assertEqual(last["usage"]["calls"], 1)
            self.assertEqual(last["drafts"][0]["trial"]["support"]["status"], "ok")

    def test_support_does_not_erase_false_positives(self):
        with sample() as (cfg, w):
            draft = tool("draft", **dict(DRAFT["arguments"], negatives=["蓝灯的品牌"]))
            m = service(
                cfg, FIND, draft, JUDGE, {"matches": [False, False, False]}, DONE
            )
            t = launch(m)["drafts"][0]["trial"]
            self.assertTrue(t["cases"][-1]["after"])
            self.assertEqual(t["status"], "warning")
            self.assertEqual(t["support"]["status"], "warning")
            self.assertIn("反例入选却不能回答 1", t["support"]["summary"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - failed} passed, {failed} failed")
    sys.exit(bool(failed))
