"""R5 · 常规治理批次 run_program 接入回归；实际 Manual→runner→investigate 入口 + 假模型 + 临时合成库。"""
from __future__ import annotations

from contextlib import closing
import dataclasses
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for extra in ("src", "tools/eval", "tests/curator"):
    if str(ROOT / extra) not in sys.path:
        sys.path.insert(0, str(ROOT / extra))

from test_manual import (  # noqa: E402
    DONE, FIND, REQ, SCOPE, launch, related, sample, service,
)
from test_view_flow import VIEW_REQUEST, seed_projects  # noqa: E402
from wxbot_studio.curator import investigation, manifest, program_dispatch, program_inputs  # noqa: E402
from wxbot_studio.curator.manifest import Piece  # noqa: E402
from wxbot_studio.curator.program_ledger import ProgramReceiptStore  # noqa: E402
from wxbot_studio.curator.programs import canonical_json, sha256_text  # noqa: E402
from wxbot_studio.curator.workspace import binding  # noqa: E402
from wxbot_studio.ontology.draft_policy import digest  # noqa: E402
from wxbot_studio.storage import db  # noqa: E402

RUN_PROGRAM_TOOL = "run_program"
PUBLIC_KEYS = {
    "status", "ok", "program", "version", "op_key", "attempt", "input_sha256",
    "reused", "output", "artifacts", "error_code", "message",
}
STABLE_FIELDS = (
    "status", "ok", "program", "version", "op_key", "input_sha256",
    "output", "artifacts", "error_code", "message",
)


def _run_program(refs, *, program="content.fingerprint", version="1.0.0",
                 purpose="核对本批原话的内容指纹", params=None):
    return {
        "tool": RUN_PROGRAM_TOOL,
        "arguments": {
            "program": program,
            "version": version,
            "purpose": purpose,
            "refs": list(refs),
            "params": {} if params is None else params,
        },
    }


def _event(m, job, step):
    return m.request("event", dict(related(job), seq=step["seq"]))


def _bucket(world):
    scope = manifest.authorize(world, SCOPE["account"], SCOPE["room"])
    return binding(world, scope)


def _store(cfg):
    return ProgramReceiptStore(cfg.path("paths.world_db"))


def _recover(job, req=REQ, **extra):
    return dict(req, parent=job["id"], recover=True, **extra)


def _work_db(cfg):
    return Path(str(cfg.path("paths.world_db")) + ".govern.db")


def _append_messages(world, count, *, prefix="raw-uid-extra"):
    for index in range(count):
        world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                f"{prefix}-{index:02d}-unique", 3, "c", "丙",
                f"程序接入附加原话 {index:02d}", 1796691600000, "2026-12-10",
            ),
        )


class GovernProgramsTest(unittest.TestCase):
    def test_actual_task_entry_runs_fingerprint_persists_receipt_and_allows_followup_find(self):
        with sample() as (cfg, w):
            _append_messages(w, 2)
            text_a = "程序接入附加原话 00"
            text_b = "程序接入附加原话 01"
            action = _run_program(["m5", "m6"], params={"normalization": "trim"})
            observed = {}

            def after_program(messages):
                observed["blob"] = json.dumps(messages, ensure_ascii=False)
                return FIND

            before_counts = {
                table: w.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in ("objects", "object_sources", "proposals", "audit_logs", "outbox_events")
            }
            m = service(cfg, action, after_program, DONE)
            job = launch(m, REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["processed"], 6)
            self.assertEqual(job["usage"]["calls"], 3)
            self.assertEqual(m.llm.calls, 3)

            tool_rows = [e for e in job["events"] if e.get("tool") in (RUN_PROGRAM_TOOL, "find")]
            self.assertEqual([e["tool"] for e in tool_rows], [RUN_PROGRAM_TOOL, "find"])
            self.assertTrue(all(e["status"] == "ok" for e in tool_rows), tool_rows)
            run_row, find_row = tool_rows
            run_body = _event(m, job, run_row)
            self.assertEqual(run_body["input"], action["arguments"])
            result = run_body["output"]
            self.assertEqual(set(result), PUBLIC_KEYS)
            self.assertEqual(result["status"], "completed")
            self.assertIs(result["ok"], True)
            self.assertEqual(result["program"], "content.fingerprint")
            self.assertEqual(result["version"], "1.0.0")
            self.assertTrue(result["op_key"].startswith("content.fingerprint@1.0.0:sha256:"))
            self.assertEqual(result["attempt"], 1)
            self.assertIs(result["reused"], False)
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["artifacts"], [])
            output = result["output"]
            self.assertEqual(output["normalization"], "trim")
            self.assertEqual([item["id"] for item in output["items"]], ["m5", "m6"])
            self.assertEqual(
                [item["content_sha256"] for item in output["items"]],
                [sha256_text(text_a), sha256_text(text_b)],
            )
            for item in output["items"]:
                self.assertEqual(len(item["version"]), 40)
            serialized_result = json.dumps(result, ensure_ascii=False)
            for forbidden in ("raw-uid-extra", text_a, text_b, "程序接入附加原话"):
                self.assertNotIn(forbidden, serialized_result)
            self.assertNotIn("raw-uid-extra", json.dumps(run_body, ensure_ascii=False))
            # 下一次模型调用看到的是公开结果和 m 编号，而非原始 uid。
            self.assertNotIn("raw-uid-extra", observed["blob"])

            find_body = _event(m, job, find_row)
            self.assertEqual(find_body["input"], FIND["arguments"])
            self.assertEqual(find_body["output"]["found"], [])

            bucket = _bucket(w)
            records = _store(cfg).records(bucket, job["id"])
            self.assertEqual(len(records), 1)
            receipt = records[0]
            self.assertEqual(receipt["state"], "completed")
            self.assertEqual(receipt["program"], "content.fingerprint")
            self.assertEqual(receipt["program_version"], "1.0.0")
            self.assertEqual(receipt["op_key"], result["op_key"])
            self.assertEqual(receipt["attempt"], 1)
            self.assertEqual(receipt["input_refs"], ["m5", "m6"])
            self.assertEqual(receipt["input_sha256"], result["input_sha256"])
            self.assertEqual(receipt["output"], output)
            self.assertEqual(receipt["artifacts"], [])
            self.assertIsNone(receipt["error_code"])
            self.assertEqual(receipt["audit"]["status"], "succeeded")
            self.assertEqual(receipt["audit"]["input_refs"], ["m5", "m6"])
            serialized_receipt = json.dumps(receipt, ensure_ascii=False)
            for forbidden in ("raw-uid-extra", text_a, text_b, "程序接入附加原话"):
                self.assertNotIn(forbidden, serialized_receipt)

            after_counts = {
                table: w.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in before_counts
            }
            self.assertEqual(after_counts, before_counts)
            self.assertEqual(sum(after_counts.values()), 0, "只读分析不得写入正式知识或提案")

    def test_forged_refs_raw_uid_and_text_or_scope_fields_are_refused_without_receipt(self):
        with sample() as (cfg, w):
            marker = "伪造原文不应进入执行_MARKER_77"
            args = dict(_run_program(["m3"])["arguments"])
            bad_requests = [
                _run_program(["m99"]),
                {"tool": RUN_PROGRAM_TOOL, "arguments": {
                    "program": "content.fingerprint", "version": "1.0.0",
                    "purpose": "尝试使用 raw uid", "refs": ["bot"], "params": {},
                }},
                {"tool": RUN_PROGRAM_TOOL, "arguments": dict(args, text=marker)},
                {"tool": RUN_PROGRAM_TOOL, "arguments": dict(args, input={"items": [{"id": "m3", "text": marker}]})},
                {"tool": RUN_PROGRAM_TOOL, "arguments": dict(args, scope={"account": 4, "group": 4})},
                {"tool": RUN_PROGRAM_TOOL, "arguments": dict(args, params={"text": marker})},
            ]
            actions = []
            for index, bad in enumerate(bad_requests):
                actions.append(bad)
                actions.append({"tool": "find", "arguments": {"query": f"核对程序请求{index}"}})
            actions.append(DONE)
            m = service(cfg, *actions)
            job = launch(m, dict(REQ, depth="extended"))
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(m.llm.calls, len(actions))
            attempts = [e for e in job["events"] if e.get("tool") == RUN_PROGRAM_TOOL]
            self.assertEqual(len(attempts), 6)
            self.assertTrue(all(e["status"] == "error" for e in attempts))
            expected_codes = [
                "ref_not_visible", "ref_not_visible",
                "request_field_not_allowed", "request_field_not_allowed",
                "request_field_not_allowed", "param_not_allowed",
            ]
            details = []
            for row, code in zip(attempts, expected_codes):
                body = _event(m, job, row)
                self.assertEqual(set(body["output"]), {"refused"})
                # 未校验的任意 arguments（含伪造原文/额外键）不得作为工具输入原文落库。
                self.assertEqual(body["input"], {"invalid_request": True})
                self.assertNotIn(marker, json.dumps(body, ensure_ascii=False))
                detail = body["output"]["refused"]
                details.append(detail)
                self.assertEqual(detail, f"程序请求未通过校验（{code}）。")
                self.assertNotIn(marker, detail)
                self.assertNotIn("m99", detail)
                self.assertNotIn("bot", detail)
            self.assertNotIn(marker, json.dumps(job["findings"], ensure_ascii=False))
            self.assertEqual(
                [e["status"] for e in job["events"] if e.get("tool") == "find"],
                ["ok"] * 6,
            )
            # 所有伪造请求都在输入适配阶段被拒绝：该任务没有任何程序回执。
            bucket = _bucket(w)
            self.assertEqual(_store(cfg).records(bucket, job["id"]), [])
            self.assertFalse(w.execute("SELECT 1 FROM objects").fetchone())
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_program_material_version_binds_batch_and_fragment_and_content_sha_matches_text(self):
        text = "同一段原文\t含制表符\n与换行 "
        piece = Piece(
            uid="raw-uid-secret-9F3A", stamp="stamp-a", part=0, parts=1, text=text,
            sender="张三", ts=1796691600000, quote="", robot=False,
        )
        bucket = "a" * 64
        first = investigation._program_materials({"m1": piece}, [piece], bucket=bucket)
        # 同一范围、同一片段与同一有序批次重算必须稳定（不依赖子任务 job 或批序号）。
        recomputed = investigation._program_materials({"m1": piece}, [piece], bucket=bucket)
        self.assertEqual(recomputed, first)
        other_bucket = investigation._program_materials({"m1": piece}, [piece], bucket="b" * 64)
        self.assertEqual(set(first), {"m1"})
        material = first["m1"]
        self.assertEqual(material["type"], "message_piece")
        self.assertEqual(material["text"], text)
        self.assertEqual(material["content_sha256"], sha256_text(text))
        self.assertEqual(len(material["version"]), 40)
        self.assertNotEqual(material["version"], other_bucket["m1"]["version"],
                            "范围绑定变化必须改变材料版本")

        other = Piece(
            uid="raw-uid-other-7C1", stamp="stamp-x", part=0, parts=1, text="另一段",
            sender="乙", ts=1796691600001, quote="", robot=False,
        )
        ordered = investigation._program_materials(
            {"m1": piece, "m2": other}, [piece, other], bucket=bucket)
        swapped = investigation._program_materials(
            {"m1": piece, "m2": other}, [other, piece], bucket=bucket)
        self.assertNotEqual(ordered["m1"]["version"], swapped["m1"]["version"],
                            "有序批次指纹变化必须改变材料版本")
        changed_stamp = dataclasses.replace(piece, stamp="stamp-b")
        third = investigation._program_materials({"m1": changed_stamp}, [changed_stamp], bucket=bucket)
        self.assertNotEqual(third["m1"]["version"], material["version"])
        changed_part = dataclasses.replace(piece, part=1, parts=2)
        fourth = investigation._program_materials({"m1": changed_part}, [changed_part], bucket=bucket)
        self.assertNotEqual(fourth["m1"]["version"], material["version"])

        request = {
            "program": "content.fingerprint", "version": "1.0.0",
            "purpose": "核对批次片段", "refs": ["m1"], "params": {},
        }
        prepared_first = program_inputs.prepare_program_call(first, request)
        prepared_recomputed = program_inputs.prepare_program_call(recomputed, request)
        prepared_scope = program_inputs.prepare_program_call(other_bucket, request)
        prepared_third = program_inputs.prepare_program_call(third, request)
        self.assertEqual(prepared_first.call.input["items"][0]["id"], "m1")
        self.assertEqual(prepared_first.call.input["items"][0]["version"], material["version"])
        self.assertEqual(prepared_first.call.input["items"][0]["text"], text)
        self.assertEqual(prepared_first.binding["refs"][0]["content_sha256"], sha256_text(text))
        self.assertEqual(prepared_first.op_key, prepared_recomputed.op_key,
                         "同范围同片段同批次重算必须得到同一 op_key")
        self.assertNotEqual(prepared_first.op_key, prepared_scope.op_key,
                            "跨范围同名 m1 必须得到不同 op_key")
        self.assertNotEqual(prepared_first.op_key, prepared_third.op_key,
                            "同批不同片段身份必须得到不同 op_key")
        summary = json.dumps({
            "op_key": prepared_first.op_key, "binding": prepared_first.binding,
            "public_args": prepared_first.public_args, "input": prepared_first.call.input,
            "material": material,
        }, ensure_ascii=False)
        self.assertNotIn("raw-uid-secret-9F3A", summary)

        # 结果摘要去掉运行态字段（reused/attempt），其余公开结果变化仍会改变摘要。
        outcome = {
            "status": "completed", "ok": True, "program": "content.fingerprint",
            "version": "1.0.0", "op_key": prepared_first.op_key,
            "attempt": 1, "input_sha256": prepared_first.binding["input_sha256"],
            "reused": False, "output": {"x": 1}, "artifacts": [], "error_code": None,
            "message": "",
        }
        stable = {
            "status": "completed", "ok": True, "program": "content.fingerprint", "version": "1.0.0",
            "op_key": prepared_first.op_key, "input_sha256": prepared_first.binding["input_sha256"],
            "output": {"x": 1}, "artifacts": [], "error_code": None, "message": "",
        }
        self.assertEqual(investigation._stable_program_digest(outcome), digest(stable))
        moved = dict(outcome, reused=True, attempt=7)
        self.assertEqual(investigation._stable_program_digest(moved), digest(stable))
        self.assertNotEqual(
            investigation._stable_program_digest(dict(outcome, output={"x": 2})),
            digest(stable),
        )

    def test_two_batches_with_same_label_m1_persist_distinct_op_keys(self):
        with sample() as (cfg, w):
            _append_messages(w, 41)
            action = _run_program(["m1"], params={})
            m = service(cfg, action, DONE, action, DONE)
            job = launch(m, dict(REQ, batches=2))
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["processed"], 45)
            self.assertEqual(m.llm.calls, 4)
            rows = [e for e in job["events"] if e.get("tool") == RUN_PROGRAM_TOOL]
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(e["status"] == "ok" for e in rows))
            outputs = [_event(m, job, row)["output"] for row in rows]
            self.assertTrue(all(item["status"] == "completed" for item in outputs))
            self.assertEqual([item["output"]["items"][0]["id"] for item in outputs], ["m1", "m1"])
            self.assertNotEqual(outputs[0]["op_key"], outputs[1]["op_key"])
            self.assertNotEqual(outputs[0]["input_sha256"], outputs[1]["input_sha256"])
            records = _store(cfg).records(_bucket(w), job["id"])
            self.assertEqual(len(records), 2)
            self.assertEqual({record["op_key"] for record in records},
                             {outputs[0]["op_key"], outputs[1]["op_key"]})
            self.assertTrue(all(record["state"] == "completed" for record in records))
            self.assertTrue(all(record["input_refs"] == ["m1"] for record in records))
            self.assertEqual([record["attempt"] for record in records], [1, 1])
            self.assertFalse(w.execute("SELECT 1 FROM objects").fetchone())

    def test_catalog_and_restricted_modes_disable_run_program(self):
        base = {"mode": "range", "model": "deepseek", "object": None, "semantic": False}
        piece = Piece("uid", "stamp", 0, 1, "原文", "甲", 1, "", False)
        host = {"store": object(), "bucket": "a" * 64, "job": "job-1", "recheck": lambda ctx: True}
        self.assertTrue(investigation._program_tool_enabled(base, [piece], host))
        self.assertFalse(investigation._program_tool_enabled(base, [], host))
        self.assertFalse(investigation._program_tool_enabled(base, [piece], None))
        for flag, value in (
            ("mode", "catalog"), ("model", "local"), ("day_review", True),
            ("source_focus", "m1"), ("source_refs", ["u1"]), ("compare_ids", [1]),
            ("archive_ids", [1]), ("sequence", {"id": "s"}), ("probe_topics", {"x": 1}),
            ("discover", {"x": 1}), ("audit_view", {"x": 1}),
        ):
            spec = dict(base, **{flag: value})
            self.assertFalse(investigation._program_tool_enabled(spec, [piece], host), flag)
        for spec in (
            base, dict(base, mode="catalog"), dict(base, source_focus="m1"),
            dict(base, compare_ids=[1]), dict(base, day_review=True),
        ):
            self.assertNotIn(RUN_PROGRAM_TOOL, investigation._available(spec))

        # 实际目录任务：模型若尝试 run_program，只得到“范围未开放”的拒绝，不产生回执。
        with sample() as (cfg, w):
            seed_projects(w)
            m = service(cfg, _run_program(["m1"]), DONE)
            job = launch(m, VIEW_REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(m.llm.calls, 2)
            row = next(e for e in job["events"] if e.get("tool") == RUN_PROGRAM_TOOL)
            self.assertEqual(row["status"], "error")
            body = _event(m, job, row)
            self.assertEqual(set(body["output"]), {"refused"})
            self.assertIn("未开放", body["output"]["refused"])
            self.assertEqual(body["input"], {"invalid_request": True})
            self.assertEqual(_store(cfg).records(_bucket(w), job["id"]), [])

    def test_interrupted_program_point_restores_parent_receipt_and_continues_remaining_steps(self):
        with sample() as (cfg, w):
            action = _run_program(["m3", "m4"], params={})

            def interrupt(_):
                raise ConnectionError("not-for-persistence")

            first = launch(service(cfg, action, interrupt), REQ)
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["recovery"]["tools"], 1)
            bucket = _bucket(w)
            store = _store(cfg)
            before = store.records(bucket, first["id"])
            self.assertEqual(len(before), 1)
            self.assertEqual(before[0]["state"], "completed")
            tool_row = next(e for e in first["events"] if e.get("tool") == RUN_PROGRAM_TOOL)
            # 原始日志中的断点操作记录保存稳定结果摘要、引用和 op_key，不重复原文/uid。
            m_service = service(cfg)
            raw = m_service.log.get(bucket, first["id"])
            point = raw["_resume"]
            self.assertEqual(point["batch"], 1)
            self.assertEqual(len(point["operations"]), 1)
            operation = point["operations"][0]
            self.assertEqual(operation["tool"], RUN_PROGRAM_TOOL)
            self.assertEqual(operation["arguments"], action["arguments"])
            self.assertEqual(operation["references"], ["m3", "m4"])
            self.assertEqual(operation["op_key"], before[0]["op_key"])
            self.assertEqual(operation["result_digest"], operation["digest"])
            outcome = _event(m_service, first, tool_row)["output"]
            stable = {key: outcome[key] for key in STABLE_FIELDS}
            self.assertEqual(operation["result_digest"], digest(stable))
            self.assertNotIn("raw-uid", json.dumps(point, ensure_ascii=False))
            self.assertNotIn("蓝灯就是周四读书会", json.dumps(point, ensure_ascii=False))

            observed: list[str] = []

            def continue_model(messages):
                observed.append(json.dumps(messages, ensure_ascii=False))
                return FIND if len(observed) == 1 else DONE

            resumed = service(cfg, continue_model)
            with patch.object(investigation, "run_registered",
                              side_effect=AssertionError("recovery re-ran program")), \
                 patch.object(program_dispatch, "ProgramExecutor",
                              side_effect=AssertionError("recovery constructed executor")):
                recovered = launch(resumed, _recover(first))
            self.assertEqual(recovered["status"], "completed", recovered["summary"])
            self.assertEqual(recovered["processed"], 4)
            self.assertEqual(resumed.llm.calls, 2, "成功恢复只继续剩余模型/工具步骤")
            self.assertIn(before[0]["op_key"], observed[0], "模型上下文应含还原的公开程序结果")
            self.assertEqual(store.records(bucket, recovered["id"]), [],
                             "恢复只读父回执，不得在当前任务分区新建回执")
            self.assertEqual(store.records(bucket, first["id"]), before)
            restored_events = [
                e for e in recovered["events"]
                if e.get("kind") == "checkpoint" and e.get("label", "").startswith("重验 · ")
            ]
            self.assertEqual(len(restored_events), 1)
            restored = _event(resumed, recovered, restored_events[0])["output"]
            self.assertEqual(restored["status"], "completed")
            self.assertIs(restored["ok"], True)
            self.assertIs(restored["reused"], True)
            self.assertEqual(restored["op_key"], before[0]["op_key"])
            self.assertEqual(restored["output"], before[0]["output"])
            self.assertEqual(restored["artifacts"], before[0]["artifacts"])
            self.assertEqual([e["status"] for e in recovered["events"] if e.get("tool") == "find"], ["ok"])
            self.assertFalse(any(
                e.get("kind") == "tool" and e.get("tool") == RUN_PROGRAM_TOOL
                for e in recovered["events"]
            ), "恢复不得再次把 run_program 当新工具执行")

    def test_chained_recovery_uses_original_ancestor_receipt_after_recovery_job_interrupted(self):
        with sample() as (cfg, w):
            action = _run_program(["m3"], params={})

            def interrupt(_):
                raise ConnectionError("not-for-persistence")

            first = launch(service(cfg, action, interrupt), REQ)
            bucket = _bucket(w)
            store = _store(cfg)
            before = store.records(bucket, first["id"])
            self.assertEqual(len(before), 1)
            # 第一次恢复成功还原父回执并领取父断点，但在下一次模型调用被中断。
            second = launch(service(cfg, interrupt), _recover(first))
            self.assertEqual(second["status"], "failed")
            self.assertEqual(second["recovery"]["tools"], 1)
            probe = service(cfg)
            first_raw = probe.log.get(bucket, first["id"])
            self.assertEqual(first_raw.get("continued_by"), second["id"],
                             "已领取的父断点应指向恢复子任务")
            self.assertEqual(store.records(bucket, second["id"]), [])
            self.assertEqual(store.records(bucket, first["id"]), before)

            third_model = service(cfg, DONE)
            with patch.object(investigation, "run_registered",
                              side_effect=AssertionError("chained recovery re-ran program")), \
                 patch.object(program_dispatch, "ProgramExecutor",
                              side_effect=AssertionError("chained recovery constructed executor")):
                third = launch(third_model, _recover(second))
            self.assertEqual(third["status"], "completed", third["summary"])
            self.assertEqual(third_model.llm.calls, 1)
            self.assertEqual(store.records(bucket, third["id"]), [])
            self.assertEqual(store.records(bucket, second["id"]), [])
            self.assertEqual(store.records(bucket, first["id"]), before,
                             "二次恢复仍只读原始祖先回执且不修改它")

    def test_recovery_rejects_tampered_output_and_missing_receipt_without_calling_model(self):
        with sample() as (cfg, w):
            action = _run_program(["m3"], params={})

            def interrupt(_):
                raise ConnectionError("not-for-persistence")

            first = launch(service(cfg, action, interrupt), REQ)
            bucket = _bucket(w)
            store = _store(cfg)
            receipt = store.records(bucket, first["id"])[0]
            with closing(db.connect(_work_db(cfg))) as work:
                row = work.execute(
                    "SELECT output_json FROM studio_program_receipts WHERE bucket=? AND job=? AND op_key=?",
                    (bucket, first["id"], receipt["op_key"]),
                ).fetchone()
                altered = json.loads(row[0])
                altered["summary"]["item_count"] = 2  # 与 1 等长的篡改，仅摘要变化
                palette = json.dumps(altered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                work.execute(
                    "UPDATE studio_program_receipts SET output_json=? WHERE bucket=? AND job=? AND op_key=?",
                    (palette, bucket, first["id"], receipt["op_key"]),
                )
            resumed = service(cfg, FIND, DONE)
            recovered = launch(resumed, _recover(first))
            self.assertEqual(recovered["status"], "failed")
            self.assertIn("程序回执恢复被拒绝", recovered["summary"])
            self.assertIn("output_digest_mismatch", recovered["summary"])
            self.assertEqual(resumed.llm.calls, 0, "回执损坏必须 409 拒绝且不继续模型")
            self.assertEqual(store.records(bucket, recovered["id"]), [])

        with sample() as (cfg, w):
            action = _run_program(["m3"], params={})

            def interrupt(_):
                raise ConnectionError("not-for-persistence")

            first = launch(service(cfg, action, interrupt), REQ)
            bucket = _bucket(w)
            store = _store(cfg)
            receipt = store.records(bucket, first["id"])[0]
            with closing(db.connect(_work_db(cfg))) as work:
                work.execute(
                    "DELETE FROM studio_program_receipts WHERE bucket=? AND job=? AND op_key=?",
                    (bucket, first["id"], receipt["op_key"]),
                )
            resumed = service(cfg, FIND, DONE)
            recovered = launch(resumed, _recover(first))
            self.assertEqual(recovered["status"], "failed")
            self.assertIn("程序回执恢复被拒绝", recovered["summary"])
            self.assertIn("receipt_missing", recovered["summary"])
            self.assertEqual(resumed.llm.calls, 0, "回执缺失不得当作正常复用")
            self.assertEqual(store.records(bucket, recovered["id"]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
