"""Actual Manual tasks use confirmed source pages without promoting partial reads."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval"), str(Path(__file__).parent)]
from test_govern_workbench_flow import fixture, REQ, SCOPE, DONE, tool, launch, scripted, template_step
from wxbot_studio.curator import manual
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import binding

REQUEST = dict(REQ, mode="catalog", catalog_sources=True, catalog_source_paging=True)


def observation(messages, name):
    pattern = re.compile(r'<untrusted_tool_result tool="' + re.escape(name) + r'">\s*'
                         r'(?:<untrusted_chat_log>\s*)?(.*?)\s*'
                         r'(?:</untrusted_chat_log>\s*)?</untrusted_tool_result>', re.S)
    for message in reversed(messages):
        text = message.get("content", "")
        if not isinstance(text, str):
            continue
        found = pattern.search(text)
        if found:
            return json.loads(found[1])
    return None


def evidence_step(uid):
    request = template_step("分页来源核对模板")
    request["arguments"]["evidence_msg_uids"] = [uid]
    return request


def add_source(world, oid, uid, text, index=0):
    world.execute("INSERT INTO messages(group_scope_id,msg_uid,content,ts_ms,sender_wxid,sender_name,created_at) "
                  "VALUES(3,?,?,?,'synthetic-author','合成发言者','2026-12-08T00:00:00Z')",
                  (uid, text, 1796691600000 + index))
    world.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) "
                  "VALUES(?,?,'evidence','2026-12-08T00:00:00Z')", (oid, uid))


class PagedModel:
    """Protocol fixture follows only next cursors that the real tools delivered."""
    def __init__(self, *, evidence=None, start_cursor=None):
        self.calls = 0
        self.pages = []
        self.evidence = evidence
        self.start_cursor = start_cursor
        self.proposed = False
        self.messages = []

    def __call__(self, messages):
        self.messages.append(deepcopy(messages))
        self.calls += 1
        page = observation(messages, "read_sources")
        if page and "messages" in page:
            if not self.pages or self.pages[-1]["receipt"] != page["receipt"]:
                self.pages.append(page)
            cursor = page.get("next")
            action = tool("read_sources", limit=16, cursor=cursor) if cursor else DONE
            if not cursor and self.evidence and not self.proposed:
                self.proposed = True
                action = evidence_step(self.evidence)
        else:
            if self.calls == 1 and self.start_cursor:
                assert self.start_cursor in str(messages), "模型未获得经服务端核对的恢复游标"
                action = tool("read_sources", limit=16, cursor=self.start_cursor)
            else:
                action = tool("read_sources", limit=16)
        if self.proposed and observation(messages, "propose_field_template") is not None:
            action = DONE
        return {"content": json.dumps(action, ensure_ascii=False), "usage": {"total_tokens": 100}}


class GovernSourceFlowTests(unittest.TestCase):
    def test_confirmed_256_source_range_pages_through_manual_and_does_not_write_world(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            for i in range(256):
                add_source(world, keep, f"source-{i:03}", f"第{i}条合成交接原话", i)
            model = PagedModel()
            service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            preview = service.request("preview", REQUEST)
            summary = preview["catalog_sources"]
            self.assertTrue(summary["paging"])
            self.assertEqual(summary["total"], 256)
            self.assertLessEqual(summary["selected"], 32)
            self.assertTrue(summary["more"])
            with self.assertRaises(manual.Problem):
                service.request("start", dict(REQUEST, catalog_source_paging=False,
                                              token=preview["token"], consent=True))
            changes = world.total_changes
            job = launch(service, REQUEST)
            self.assertEqual(job["status"], "completed", job.get("summary"))
            progress = job["source_progress"]
            self.assertEqual((progress["discovered"], progress["read"], progress["remaining"]), (256, 256, 0))
            self.assertFalse(progress["more"])
            seen = [m["uid"] for p in model.pages for m in p["messages"]]
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(set(seen), {f"source-{i:03}" for i in range(256)})
            self.assertLessEqual(model.calls, 28)
            self.assertEqual(job["processed"], 0)  # Catalog does not consume the group's incremental stream.
            self.assertFalse(service.log.receipts(binding(world, authorize(world, 2, 3))))
            self.assertEqual(world.total_changes, changes)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_first_and_last_fragments_cannot_become_complete_evidence(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            add_source(world, keep, "long-source", "交接字段需要按原文核对。" * 1600)
            def tail(messages):
                page = observation(messages, "read_sources")
                item = page["messages"][0]
                cursor = page["next"].split(":")
                cursor[-1] = str(item["length"] - 100)
                return tool("read_sources", cursor=":".join(cursor), chars=100)
            def denied(messages):
                outcome = observation(messages, "propose_field_template")
                self.assertIsNotNone(outcome)
                self.assertIn("refused", outcome)
                return DONE
            model = scripted(tool("read_sources", chars=100), tail, evidence_step("long-source"), denied)
            service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            job = launch(service, REQUEST)
            self.assertEqual(job["status"], "completed", job.get("summary"))
            self.assertEqual(job["work_items"], [])
            self.assertEqual((job["source_progress"]["read"], job["source_progress"]["partial"]), (0, 1))
            self.assertEqual(job["source_progress"]["read_chars"], 200)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_complete_long_source_can_supply_one_work_item_without_publishing(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            add_source(world, keep, "complete-source", "交接字段需要核对负责人、状态和完成情况。" * 650)
            model = PagedModel(evidence="complete-source")
            service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            job = launch(service, REQUEST)
            self.assertEqual(job["status"], "completed", job.get("summary"))
            self.assertEqual(job["source_progress"]["read"], 1)
            self.assertEqual(len(job["work_items"]), 1)
            self.assertEqual(job["work_items"][0]["kind"], "field_template")
            self.assertTrue(job["work_items"][0]["evidence"])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_legacy_confirmation_does_not_open_new_source_range(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            for i in range(170):
                text = "UNCONFIRMED_SOURCE_ZERO" if i == 0 else f"旧授权范围例句{i}"
                add_source(world, keep, f"legacy-{i:03}", text, i)
            model = scripted(tool("read_sources", limit=16), DONE)
            service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            req = dict(REQUEST)
            req.pop("catalog_source_paging")
            preview = service.request("preview", req)
            self.assertLessEqual(preview["catalog_sources"]["selected"], 32)
            self.assertNotIn("catalog_source_grant", preview)
            job = launch(service, req)
            self.assertEqual(job["work_items"], [])
            self.assertNotIn("UNCONFIRMED_SOURCE_ZERO", str(model.messages))
            good = [e for e in job["events"] if e.get("tool") == "read_sources" and e["status"] == "ok"]
            self.assertEqual(good, [])
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_source_mutation_or_permission_change_halts_before_next_page(self):
        for mutation in ("source", "permission"):
            with self.subTest(mutation=mutation), fixture(approved_template=False) as (cfg, world, keep, *_):
                world.execute("DELETE FROM object_sources")
                add_source(world, keep, "changing-source", "原文不能跨版本拼接。" * 1200)
                queue = []
                def change(messages):
                    page = observation(messages, "read_sources")
                    if mutation == "source":
                        world.execute("UPDATE messages SET content='原文已更新' WHERE msg_uid='changing-source'")
                    else:
                        world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=2 AND group_scope_id=3")
                    return tool("read_sources", cursor=page["next"], chars=100)
                model = scripted(tool("read_sources", chars=100), change, DONE)
                service = manual.Manual(cfg, llm=model, spawn=queue.append)
                job = launch(service, REQUEST)
                bucket = binding(world, authorize(world, 2, 3))
                queue.pop()()
                saved = service.log.get(bucket, job["id"])
                self.assertEqual(saved["status"], "failed", saved.get("summary"))
                self.assertEqual(model.calls, 2)
                self.assertEqual(saved["work_items"], [])
                self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())

    def test_cancel_resume_rechecks_same_grant_without_repeating_model_calls(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            text = "逐页核对交接内容。" * 1300
            add_source(world, keep, "resume-source", text)
            queue = []
            def cancel(messages):
                page = observation(messages, "read_sources")
                service.request("cancel", dict(SCOPE, id=job["id"]))
                return tool("read_sources", cursor=page["next"])
            service = manual.Manual(cfg, llm=scripted(tool("read_sources", chars=200), cancel), spawn=queue.append)
            job = launch(service, REQUEST)
            queue.pop()()
            first = service.request("detail", dict(SCOPE, id=job["id"]))
            self.assertEqual(first["status"], "cancelled")
            # The only request containing this page was cancelled; queued text
            # must remain uncredited until a later successful model request.
            self.assertEqual(first["source_progress"]["read_chars"], 0)
            self.assertIsNotNone(first["recovery"])
            model = PagedModel(start_cursor=first["source_progress"]["next"])
            resumed_service = manual.Manual(cfg, llm=model, spawn=lambda fn: fn())
            resumed = launch(resumed_service, dict(REQUEST, parent=job["id"], recover=True))
            self.assertEqual(resumed["status"], "completed", resumed.get("summary"))
            self.assertEqual(resumed["source_progress"]["read_chars"], len(text))
            self.assertEqual(resumed["source_progress"]["read"], 1)
            restored_page = observation(model.messages[0], "read_sources")
            self.assertIsNotNone(restored_page, "未送达的末页不能被账本折叠丢掉")
            self.assertEqual((restored_page["messages"][0]["offset"], restored_page["messages"][0]["end"]), (0, 200))
            # A queued page is replayed by the server, not by a repeated model action.
            self.assertTrue(any("recovery" in m.get("content", "") for m in model.messages[0]))
            successful_new = [e for e in resumed["events"] if e.get("tool") == "read_sources"
                              and e.get("kind") == "tool" and e["status"] == "ok"]
            self.assertEqual(model.calls, len(successful_new) + 1)
            self.assertEqual(resumed["processed"], 0)

    def test_more_than_48_reads_survive_several_budget_bounded_recoveries(self):
        with fixture(approved_template=False) as (cfg, world, keep, *_):
            world.execute("DELETE FROM object_sources")
            text = "来源正文" * 2000
            add_source(world, keep, "many-page-source", text)
            previous = None
            total_new_reads = 0
            rounds = 0
            while previous is None or previous["source_progress"]["remaining"]:
                queue, state = [], {"calls": 0}
                start_cursor = previous["source_progress"]["next"] if previous else None
                def model(messages):
                    state["calls"] += 1
                    if state["calls"] == 1:
                        pending = observation(messages, "read_sources")
                        if pending and "messages" in pending:
                            next_cursor = pending["next"]
                            action = tool("read_sources", chars=100, cursor=next_cursor) if next_cursor else DONE
                        else:
                            if start_cursor:
                                self.assertIn(start_cursor, str(messages), "恢复后的模型必须得到已核对的下一处缺段")
                            action = tool("read_sources", chars=100, **({"cursor": start_cursor} if start_cursor else {}))
                    else:
                        page = observation(messages, "read_sources")
                        self.assertIsNotNone(page)
                        next_cursor = page["next"]
                        if not next_cursor:
                            action = DONE
                        elif state["calls"] == 21:
                            service.request("cancel", dict(SCOPE, id=job["id"]))
                            action = tool("read_sources", chars=100, cursor=next_cursor)
                        else:
                            action = tool("read_sources", chars=100, cursor=next_cursor)
                    return {"content": json.dumps(action, ensure_ascii=False), "usage": {"total_tokens": 100}}
                service = manual.Manual(cfg, llm=model, spawn=queue.append)
                req = dict(REQUEST, task="保持累计已读片段，分次核对同一长篇来源")
                if previous:
                    req.update(parent=previous["id"], recover=True)
                job = launch(service, req)
                queue.pop()()
                current = service.request("detail", dict(SCOPE, id=job["id"]))
                self.assertIn(current["status"], ("cancelled", "completed"), current.get("summary"))
                new_reads = [e for e in current["events"] if e.get("tool") == "read_sources"
                             and e.get("kind") == "tool" and e["status"] == "ok"]
                total_new_reads += len(new_reads)
                self.assertEqual(state["calls"], len(new_reads) + 1)
                self.assertLessEqual(state["calls"], 21)
                if current["status"] == "cancelled":
                    self.assertIsNotNone(current["recovery"], "累计read超过48步仍必须留下有效断点")
                if previous:
                    self.assertGreater(current["source_progress"]["read_chars"], previous["source_progress"]["read_chars"])
                self.assertEqual(current["processed"], 0)
                previous = current
                rounds += 1
                self.assertLess(rounds, 8)
            self.assertGreater(total_new_reads, 48)
            self.assertGreaterEqual(rounds, 4)
            self.assertEqual(previous["source_progress"]["read_chars"], len(text))
            self.assertEqual(previous["source_progress"]["read"], 1)
            self.assertFalse(world.execute("SELECT 1 FROM proposals").fetchone())


if __name__ == "__main__":
    unittest.main()
