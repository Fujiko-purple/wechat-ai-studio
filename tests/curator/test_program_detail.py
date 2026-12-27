"""R5 · 实际任务详情 program_receipts 只读公开投影回归。"""
from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for extra in ("src", "tools/eval", "tests/curator"):
    if str(ROOT / extra) not in sys.path:
        sys.path.insert(0, str(ROOT / extra))

try:
    from wxbot_studio.curator import program_view
    _VIEW_IMPORT_ERROR: BaseException | None = None
except Exception as exc:
    program_view = None
    _VIEW_IMPORT_ERROR = exc

from test_manual import DONE, REQ, SCOPE, launch, related, sample, scripted, service
from test_program_ledger import _artifact, _result
from wxbot_studio.curator import manifest, manual as manual_module, program_dispatch
from wxbot_studio.curator.program_ledger import (
    ARTIFACT_TABLE, RECEIPT_TABLE, ProgramReceiptStore, input_digest,
)
from wxbot_studio.curator.programs import canonical_json, sha256_text
from wxbot_studio.curator.workspace import binding
from wxbot_studio.storage import db, worklog

RUN_PROGRAM = "run_program"
RAW_MARKER = "RAW_INPUT_MARKER_DETAIL_314159"
UID_MARKER = "wxid_detail_raw_uid_271828"
HOST_MARKER = "C:/Users/Example/private-host/detail-artifact.txt"
FAIL_MARKER = "RAW_FAILURE_MESSAGE_DETAIL_161803"
BLOB_MARKER = "SECRET_BLOB_BYTES_DETAIL_141421"
TRUNCATED_NOTICE = "输出超过详情展示上限，正文已省略；仅保留长度与摘要。"


def _run_program(refs, *, purpose="核对本批原话的内容指纹", params=None):
    return {
        "tool": RUN_PROGRAM,
        "arguments": {
            "program": "content.fingerprint", "version": "1.0.0", "purpose": purpose,
            "refs": list(refs), "params": {} if params is None else params,
        },
    }


def _bucket(world):
    scope = manifest.authorize(world, SCOPE["account"], SCOPE["room"])
    return binding(world, scope)


def _store(cfg):
    return ProgramReceiptStore(cfg.path("paths.world_db"))


def _work_db(cfg):
    return worklog.location(cfg.path("paths.world_db"))


def _assert_public_receipt_shape(test, pr):
    test.assertIsInstance(pr, dict)
    for key in ("available", "items", "limit", "total", "truncated", "next_before",
                "skipped", "partial"):
        test.assertIn(key, pr)
    test.assertIsInstance(pr["items"], list)
    test.assertGreaterEqual(pr["limit"], 1)
    test.assertLessEqual(pr["limit"], 25)


def _add_receipt(store, bucket, job, number, *, output=None, artifacts=(), input_refs=("m3",),
                 purpose=None):
    input_sha = sha256_text(canonical_json({"detail-fixture": number, "bucket": bucket}))
    op_key = f"content.fingerprint@1.0.0:{input_sha}"
    public_args = {
        "schema": "w4.program_input_public.v1", "program": "content.fingerprint",
        "program_version": "1.0.0", "params": {"normalization": "exact"},
        "input_sha256": input_sha, "materials_sha256": input_sha, "ref_count": len(input_refs),
        "op_key": op_key,
    }
    started = store.start(
        bucket, job, op_key, program="content.fingerprint", version="1.0.0",
        input_sha256=input_sha, public_args=public_args, input_refs=input_refs,
        purpose=purpose or f"合成详情投影回执 {number}",
    )
    assert started["acquired"] is True
    if output is None:
        tag_sha = sha256_text(f"r{number}")
        output = {
            "normalization": "exact",
            "items": [{"id": "m3", "chars": 8, "normalized_chars": 8,
                       "content_sha256": tag_sha, "raw_sha256": tag_sha}],
            "duplicate_groups": [],
            "summary": {"item_count": 1, "duplicate_group_count": 0, "unique_content_count": 1},
        }
    artifact_specs = tuple(item[0] for item in artifacts)
    blobs = {item[0].name: item[1] for item in artifacts}
    result = _result(
        program="content.fingerprint", version="1.0.0", input_sha=input_sha, output=output,
        purpose=purpose or f"合成详情投影回执 {number}", input_refs=input_refs,
        artifacts=artifact_specs, call_id=f"{number:032x}",
    )
    store.finish(bucket, job, op_key, 1, result, artifacts=blobs)
    return op_key


class ProgramDetailTest(unittest.TestCase):
    def test_success_detail_projects_public_receipt_without_raw_uid_path_or_blob(self):
        with sample() as (cfg, w):
            action = _run_program(["m3", "m4"], purpose="公开目的：核对两条原话指纹")
            m = service(cfg, action, DONE)
            job = launch(m)
            self.assertEqual(job["status"], "completed", job["summary"])
            detail = m.request("detail", related(job))
            self.assertEqual(detail["id"], job["id"])
            self.assertEqual(detail["status"], "completed")
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertTrue(pr["available"])
            self.assertIsNone(pr.get("error"))
            self.assertEqual(pr["total"], 1)
            self.assertEqual(pr["skipped"], 0)
            self.assertFalse(pr["partial"])
            self.assertFalse(pr["truncated"])
            self.assertIsNone(pr["next_before"])
            self.assertEqual(len(pr["items"]), 1)
            item = pr["items"][0]
            self.assertEqual(item["state"], "completed")
            self.assertEqual(item["attempt"], 1)
            self.assertEqual(item["program"], "content.fingerprint")
            self.assertEqual(item["program_version"], "1.0.0")
            self.assertEqual(item["purpose"], "公开目的：核对两条原话指纹")
            self.assertEqual(item["input_refs"], ["m3", "m4"])
            self.assertIsNone(item["error_code"])
            self.assertEqual(item["public_args"]["program"], "content.fingerprint")
            self.assertEqual(item["public_args"]["program_version"], "1.0.0")
            self.assertEqual(item["public_args"]["params"], {"normalization": "exact"})
            self.assertEqual(item["public_args"]["op_key"], item["op_key"])
            self.assertEqual(item["public_args"]["ref_count"], 2)
            self.assertRegex(item["op_key"], r"^content\.fingerprint@1\.0\.0:sha256:[0-9a-f]{64}$")
            self.assertRegex(item["public_args"]["input_sha256"], r"^sha256:[0-9a-f]{64}$")
            self.assertIsNotNone(item["started_at"])
            self.assertIsNotNone(item["updated_at"])
            self.assertIsNotNone(item["finished_at"])
            self.assertFalse(item["output_truncated"])
            self.assertIsInstance(item["output"], dict)
            self.assertIsNone(item["output_preview"])
            self.assertEqual(item["output"]["summary"]["item_count"], 2)
            self.assertGreater(item["output_chars"], 0)
            self.assertEqual(item["output_bytes"], len(canonical_json(item["output"]).encode("utf-8")))
            self.assertRegex(item["output_sha256"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(item["artifacts"], [])
            self.assertFalse(item["artifacts_truncated"])
            serialized = json.dumps(pr, ensure_ascii=False)
            for forbidden in ("raw-uid", "以后每周四读书会", str(cfg.base_dir), "audit_json",
                              "raw_input", "stdout", "stderr"):
                self.assertNotIn(forbidden, serialized)
            for unsafe_key in ("audit", "message", "stdout", "stderr", "raw_input"):
                self.assertNotIn(unsafe_key, item)

    def test_failed_task_detail_projects_failed_receipt_without_message_leak(self):
        with sample() as (cfg, w):
            action = _run_program(["m3"], purpose="公开目的：验证失败回执")

            def fake_execute(self, call, *, cancel_token=None):
                return _result(
                    program=call.program, version=call.version,
                    input_sha=input_digest(call.input), input_refs=tuple(call.input_refs),
                    purpose=call.purpose, ok=False, status="failed", error_code="program_error",
                    message=FAIL_MARKER, call_id="f" * 32,
                )

            m = service(cfg, action, DONE)
            with patch.object(program_dispatch.ProgramExecutor, "execute", fake_execute):
                job = launch(m)
            self.assertEqual(job["status"], "completed", job["summary"])
            detail = m.request("detail", related(job))
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertTrue(pr["available"])
            self.assertEqual(pr["total"], 1)
            item = pr["items"][0]
            self.assertEqual(item["state"], "failed")
            self.assertEqual(item["error_code"], "program_error")
            self.assertEqual(item["purpose"], "公开目的：验证失败回执")
            self.assertEqual(item["input_refs"], ["m3"])
            self.assertIsNone(item["output"])
            self.assertIsNone(item["output_preview"])
            self.assertFalse(item["output_truncated"])
            self.assertIsNone(item["output_bytes"])
            self.assertIsNone(item["output_sha256"])
            self.assertEqual(item["artifacts"], [])
            self.assertNotIn(FAIL_MARKER, json.dumps(pr, ensure_ascii=False))

    def test_cancelled_task_detail_projects_terminal_cancelled_receipt(self):
        with sample() as (cfg, w):
            queue = []
            m = manual_module.Manual(
                cfg, llm=scripted(_run_program(["m3"], purpose="公开目的：在途取消"), DONE),
                spawn=queue.append,
            )
            job = launch(m)
            entered = threading.Event()

            def controlled_execute(executor, call, *, cancel_token=None):
                entered.set()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if cancel_token is not None and cancel_token.cancelled:
                        return _result(
                            program=call.program, version=call.version,
                            input_sha=input_digest(call.input),
                            input_refs=tuple(call.input_refs), purpose=call.purpose,
                            ok=False, status="cancelled", error_code="cancelled",
                            message=cancel_token.reason, call_id="c" * 32,
                        )
                    time.sleep(0.01)
                raise AssertionError("等待在途取消超时")

            thread = threading.Thread(target=queue[0], name="detail-cancel-worker")
            with patch.object(program_dispatch.ProgramExecutor, "execute", controlled_execute):
                thread.start()
                self.assertTrue(entered.wait(10), "程序应已进入受控执行")
                manual_result = m.request("cancel", related(job))
                self.assertTrue(manual_result["ok"])
                thread.join(20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(m.llm.calls, 1)
            detail = m.request("detail", related(job))
            self.assertEqual(detail["status"], "cancelled")
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertTrue(pr["available"])
            self.assertEqual(pr["total"], 1)
            item = pr["items"][0]
            self.assertEqual(item["state"], "cancelled")
            self.assertIn(item["error_code"], ("authorization_revoked", "cancelled"))
            self.assertEqual(item["input_refs"], ["m3"])
            self.assertIsNone(item["output"])
            self.assertIsNone(item["output_preview"])
            self.assertFalse(item["output_truncated"])
            self.assertIsNone(item["output_bytes"])
            self.assertEqual(item["artifacts"], [])

    def test_detail_refuses_cross_group_and_never_accepts_client_bucket(self):
        with sample() as (cfg, w):
            m = service(cfg, _run_program(["m3"], purpose="公开目的：本群任务"), DONE)
            job = launch(m)
            self.assertEqual(job["status"], "completed", job["summary"])
            bucket = _bucket(w)
            base = m.request("detail", related(job))
            self.assertEqual(base["program_receipts"]["total"], 1)
            own_key = base["program_receipts"]["items"][0]["op_key"]
            with self.assertRaises(manual_module.Problem) as caught:
                m.request("detail", dict(related(job), room=4))
            self.assertEqual(caught.exception.status, 403)
            for leak in (own_key, "公开目的：本群任务", "program_receipts"):
                self.assertNotIn(leak, str(caught.exception))
            foreign_bucket = "b" * 64
            self.assertNotEqual(foreign_bucket, bucket)
            _add_receipt(_store(cfg), foreign_bucket, job["id"], 999, purpose="外群不可见回执")
            spoof = dict(related(job), bucket=foreign_bucket)
            detail = m.request("detail", spoof)
            _assert_public_receipt_shape(self, detail["program_receipts"])
            self.assertEqual(detail["program_receipts"]["total"], 1)
            self.assertEqual([it["op_key"] for it in detail["program_receipts"]["items"]], [own_key])
            self.assertNotIn("外群不可见回执", json.dumps(detail["program_receipts"], ensure_ascii=False))
            self.assertNotIn("bucket", detail["program_receipts"])

    def test_old_task_without_receipt_tables_is_empty_and_creates_nothing(self):
        with sample() as (cfg, w):
            m = service(cfg)
            job = launch(m, dict(REQ, model="local"))
            self.assertEqual(job["status"], "completed", job["summary"])
            work_path = _work_db(cfg)
            with closing(db.connect(work_path)) as conn:
                names_before = {
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            self.assertNotIn(RECEIPT_TABLE, names_before)
            self.assertNotIn(ARTIFACT_TABLE, names_before)
            detail = m.request("detail", related(job))
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(detail["id"], job["id"])
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertFalse(pr["available"])
            self.assertEqual(pr["error"], "receipt_store_absent")
            self.assertEqual(pr["items"], [])
            self.assertEqual(pr["total"], 0)
            self.assertFalse(pr["truncated"])
            self.assertIsNone(pr["next_before"])
            self.assertEqual(pr["skipped"], 0)
            self.assertFalse(pr["partial"])
            with closing(db.connect(work_path)) as conn:
                names_after = {
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            self.assertEqual(names_after, names_before, "只读投影不得建表或改变 work 库 schema")
            self.assertIsNotNone(program_view, f"program_view 未实现：{_VIEW_IMPORT_ERROR!r}")
            with tempfile.TemporaryDirectory(prefix="wxbot-detail-view-") as tmp:
                missing = Path(tmp) / "missing-world.db"
                result = program_view.program_receipts(missing, "a" * 64, "job-empty", limit=5)
                self.assertFalse(result["available"])
                self.assertEqual(result["items"], [])
                self.assertEqual(result["total"], 0)
                self.assertFalse(missing.exists(), "无库只读投影不得建库")

    def test_detail_caps_page_output_and_artifacts_and_exposes_only_metadata(self):
        with sample() as (cfg, w):
            base = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(base["status"], "completed", base["summary"])
            bucket = _bucket(w)
            store = _store(cfg)
            for index in range(1, 12):
                _add_receipt(store, bucket, base["id"], index)
            artifacts = []
            for index in range(10):
                raw = f"{BLOB_MARKER}-{index}".encode("utf-8")
                artifacts.append((_artifact(f"artifact-{index}.txt", raw, "text/plain"), raw))
            huge_output = {
                "normalization": "exact", "items": [{"id": "m3", "blob": "x" * 24000}],
                "duplicate_groups": [], "summary": {"item_count": 1},
            }
            latest_key = _add_receipt(
                store, bucket, base["id"], 12, output=huge_output, artifacts=artifacts,
                purpose="公开目的：超长输出与产物",
            )
            m = service(cfg)
            detail = m.request("detail", related(base))
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertTrue(pr["available"])
            self.assertEqual(pr["total"], 12)
            self.assertEqual(len(pr["items"]), 10)
            self.assertEqual(pr["limit"], 10)
            self.assertTrue(pr["truncated"])
            self.assertIsInstance(pr["next_before"], int)
            self.assertEqual(pr["skipped"], 0)
            self.assertFalse(pr["partial"])
            latest = pr["items"][0]
            self.assertEqual(latest["op_key"], latest_key)
            self.assertEqual(latest["purpose"], "公开目的：超长输出与产物")
            self.assertTrue(latest["output_truncated"])
            self.assertIsNone(latest["output"])
            self.assertIsInstance(latest["output_preview"], str)
            self.assertTrue(0 < len(latest["output_preview"]) <= 2000)
            self.assertNotIn("x" * 2001, latest["output_preview"])
            self.assertGreater(latest["output_chars"], 24000)
            self.assertGreater(latest["output_bytes"], 24000)
            self.assertRegex(latest["output_sha256"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(len(latest["artifacts"]), 8)
            self.assertTrue(latest["artifacts_truncated"])
            for art in latest["artifacts"]:
                self.assertEqual(set(art), {"name", "media_type", "sha256", "size_bytes"})
                self.assertRegex(art["sha256"], r"^sha256:[0-9a-f]{64}$")
                self.assertGreater(art["size_bytes"], 0)
            serialized_page = json.dumps(pr, ensure_ascii=False)
            self.assertLess(len(serialized_page), 30000, "整页输出必须有限")
            for forbidden in (BLOB_MARKER, "relative_path", HOST_MARKER, "data:", "artifact_root"):
                self.assertNotIn(forbidden, serialized_page)
            for item in pr["items"][1:]:
                self.assertEqual(item["state"], "completed")
                self.assertFalse(item["output_truncated"])
                self.assertIsInstance(item["output"], dict)
                self.assertIsNone(item["output_preview"])
                self.assertEqual(item["artifacts"], [])
                self.assertFalse(item["artifacts_truncated"])
            page1 = m.request("detail", dict(related(base), program_limit=5))
            p1 = page1["program_receipts"]
            self.assertEqual(p1["limit"], 5)
            self.assertEqual(len(p1["items"]), 5)
            self.assertTrue(p1["truncated"])
            cursor = p1["next_before"]
            self.assertIsInstance(cursor, int)
            page2 = m.request("detail", dict(related(base), program_limit=5, program_before=cursor))
            p2 = page2["program_receipts"]
            self.assertEqual(len(p2["items"]), 5)
            self.assertTrue(p2["truncated"])
            page3 = m.request("detail", dict(related(base), program_limit=5,
                                             program_before=p2["next_before"]))
            p3 = page3["program_receipts"]
            self.assertEqual(len(p3["items"]), 2)
            self.assertFalse(p3["truncated"])
            self.assertIsNone(p3["next_before"])
            page_keys = [item["op_key"] for page in (p1, p2, p3) for item in page["items"]]
            self.assertEqual(len(set(page_keys)), 12)
            self.assertEqual(page_keys[0], latest_key)
            capped = m.request("detail", dict(related(base), program_limit=999))
            self.assertEqual(capped["program_receipts"]["limit"], 25)
            self.assertEqual(capped["program_receipts"]["total"], 12)
            self.assertLessEqual(len(capped["program_receipts"]["items"]), 12)
            other = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(other["status"], "completed", other["summary"])
            self.assertNotEqual(other["id"], base["id"])
            other_pr = m.request("detail", related(other))["program_receipts"]
            self.assertEqual(other_pr["total"], 0)
            self.assertEqual(other_pr["items"], [])

    def test_output_whitelist_strips_source_uid_raw_text_private_keys_and_host_paths(self):
        with sample() as (cfg, w):
            base = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(base["status"], "completed", base["summary"])
            bucket = _bucket(w)
            store = _store(cfg)
            input_sha = sha256_text(canonical_json({"detail-fixture": "duplicates"}))
            op_key = f"duplicates.analyze@1.0.0:{input_sha}"
            public_args = {
                "schema": "w4.program_input_public.v1", "program": "duplicates.analyze",
                "program_version": "1.0.0",
                "params": {"similarity_threshold": 0.82, "max_pairs": 20},
                "input_sha256": input_sha, "materials_sha256": input_sha,
                "ref_count": 2, "op_key": op_key,
            }
            store.start(
                bucket, base["id"], op_key, program="duplicates.analyze", version="1.0.0",
                input_sha256=input_sha, public_args=public_args, input_refs=("m3", "m4"),
                purpose="公开目的：重复分析安全投影",
            )
            content_sha = sha256_text("重复内容")
            output = {
                "threshold": 0.82,
                "exact_groups": [{"content_sha256": content_sha, "ids": ["m3", "m4"]}],
                "near_pairs": [{
                    "left_id": "m3", "right_id": "m4", "similarity": 0.9,
                    "same_sources": [UID_MARKER], "relation": "same_source",
                    "raw_text": RAW_MARKER, "api_key": "sk-" + RAW_MARKER,
                }],
                "shared_source_groups": [{"source_uid": UID_MARKER, "ids": ["m3", "m4"]}],
                "truncated": False,
                "summary": {"item_count": 2, "exact_group_count": 1,
                            "candidate_pair_count": 1, "returned_pair_count": 1,
                            "shared_source_group_count": 1, "raw_input": RAW_MARKER},
                "raw_input": RAW_MARKER, "api_key": "sk-" + RAW_MARKER,
                "path": HOST_MARKER, "source_uid": UID_MARKER,
            }
            result = _result(
                program="duplicates.analyze", version="1.0.0", input_sha=input_sha,
                output=output, purpose="公开目的：重复分析安全投影",
                input_refs=("m3", "m4"), call_id="d" * 32,
            )
            store.finish(bucket, base["id"], op_key, 1, result)
            malicious_public = canonical_json({
                "schema": "w4.program_input_public.v1", "program": "duplicates.analyze",
                "program_version": "1.0.0",
                "params": {"similarity_threshold": 0.82, "max_pairs": 20,
                           "api_key": UID_MARKER, "unit": HOST_MARKER},
                "input_sha256": input_sha, "materials_sha256": input_sha,
                "ref_count": 2, "op_key": op_key,
                "raw_input": RAW_MARKER, "path": HOST_MARKER,
            })
            with closing(db.connect(_work_db(cfg))) as conn:
                conn.execute(
                    f"UPDATE {RECEIPT_TABLE} SET public_args=? "
                    "WHERE bucket=? AND job=? AND op_key=?",
                    (malicious_public, bucket, base["id"], op_key),
                )
            pr = service(cfg).request("detail", related(base))["program_receipts"]
            self.assertEqual(pr["total"], 1)
            item = pr["items"][0]
            self.assertEqual(set(item["public_args"]["params"]),
                             {"similarity_threshold", "max_pairs"})
            self.assertEqual(item["public_args"]["params"]["similarity_threshold"], 0.82)
            self.assertEqual(item["public_args"]["params"]["max_pairs"], 20)
            self.assertNotIn("raw_input", item["public_args"])
            self.assertNotIn("path", item["public_args"])
            self.assertEqual(set(item["output"]), {
                "threshold", "exact_groups", "near_pairs", "shared_source_groups",
                "truncated", "summary",
            })
            self.assertEqual(set(item["output"]["near_pairs"][0]), {
                "left_id", "right_id", "similarity", "same_source_count", "relation",
            })
            self.assertEqual(item["output"]["near_pairs"][0]["same_source_count"], 1)
            self.assertEqual(item["output"]["shared_source_groups"], [{"ids": ["m3", "m4"]}])
            serialized = json.dumps(pr, ensure_ascii=False)
            for forbidden in (UID_MARKER, RAW_MARKER, HOST_MARKER, "source_uid",
                              "same_sources", "api_key", "raw_input", "raw_text", "path"):
                self.assertNotIn(forbidden, serialized)

    def test_oversized_output_never_returns_prefix_for_unknown_or_boundary_privacy_fields(self):
        with sample() as (cfg, w):
            base = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(base["status"], "completed", base["summary"])
            bucket = _bucket(w)
            store = _store(cfg)
            unknown_top = "UNKNOWN_TOP_LEVEL_MARKER_MUST_NOT_ESCAPE_314159"
            unknown_nested = "UNKNOWN_NESTED_MARKER_MUST_NOT_ESCAPE_271828"
            secret_marker = ("sk-Ff4xWX" + "h9OwS4AJR1WiiCVuYqqG8drj")
            uid_marker = "wxid_boundary_private_uid_141421"
            nested_uid = "wxid_nested_only_uid_271828"
            digest = sha256_text("oversized-safe-content")
            output = {
                "normalization": "exact",
                "unknown_top_key": unknown_top + " " + "Z" * 80,
                "items": [{
                    "id": "m3", "chars": 1, "normalized_chars": 1,
                    "content_sha256": digest, "raw_sha256": digest,
                }],
                "duplicate_groups": [],
                "nested": {
                    "unknown_extra": unknown_nested,
                    "privacy": {"api_key": secret_marker, "source_uid": nested_uid},
                },
                "zz_padding": "",
                "zz_private_boundary": {
                    "source_uid": uid_marker, "api_key": secret_marker,
                },
                "summary": {"item_count": 1, "duplicate_group_count": 0, "unique_content_count": 1},
            }
            baseline = canonical_json(output)
            marker_at = baseline.find(uid_marker)
            self.assertGreater(marker_at, 0)
            pad = 1490 - marker_at
            self.assertGreater(pad, 0)
            output["zz_padding"] = "P" * pad
            text = canonical_json(output)
            self.assertEqual(text.find(uid_marker), 1490,
                             "隐私 UID 值必须横跨 1500 字符截断边界（前半在旧前缀内）")
            self.assertGreater(len(text), 1500)
            op_key = _add_receipt(
                store, bucket, base["id"], 401, output=output,
                purpose="公开目的：超长未知键与边界隐私",
            )
            detail = service(cfg).request("detail", related(base))
            item = detail["program_receipts"]["items"][0]
            self.assertEqual(item["op_key"], op_key)
            self.assertTrue(item["output_truncated"])
            self.assertIsNone(item["output"])
            self.assertEqual(item["output_preview"], TRUNCATED_NOTICE,
                             "超长只允许固定中文提示，不得回传未经全量解析的前缀")
            self.assertEqual(item["output_chars"], len(text))
            self.assertEqual(item["output_bytes"], len(text.encode("utf-8")))
            self.assertEqual(item["output_sha256"], sha256_text(text))
            serialized = json.dumps(item, ensure_ascii=False)
            for forbidden in (
                unknown_top, unknown_nested, secret_marker, uid_marker, nested_uid,
                uid_marker[:12], nested_uid[:12], secret_marker[:12],
                "UNKNOWN_TOP_LEVEL", "UNKNOWN_NESTED", "PRIVACY_BOUNDARY",
                "wxid_boundary", "P" * 24, "Z" * 24,
            ):
                self.assertNotIn(forbidden, serialized)
            self.assertEqual(program_view.TRUNCATED_OUTPUT_NOTICE, TRUNCATED_NOTICE)

    def test_exhausted_page_output_budget_never_returns_prefix_for_later_items(self):
        with sample() as (cfg, w):
            base = launch(service(cfg, DONE), dict(REQ, mode="range"))
            self.assertEqual(base["status"], "completed", base["summary"])
            bucket = _bucket(w)
            store = _store(cfg)
            digest = sha256_text("budget-safe-content")
            small_output = {
                "normalization": "exact",
                "unknown_small_key": "SMALL_OUTPUT_BUDGET_MARKER_161803",
                "items": [{
                    "id": "m3", "chars": 1, "normalized_chars": 1,
                    "content_sha256": digest, "raw_sha256": digest,
                }],
                "duplicate_groups": [],
                "summary": {"item_count": 1, "duplicate_group_count": 0, "unique_content_count": 1},
            }
            small_text = canonical_json(small_output)
            self.assertLess(len(small_text), 1500)
            small_key = _add_receipt(
                store, bucket, base["id"], 500, output=small_output,
                purpose="公开目的：页额度耗尽后的小输出",
            )
            large_keys = []
            for index in range(1, 5):
                big_output = {
                    "normalization": "exact",
                    "unknown_big_key": f"BIG_UNKNOWN_MARKER_{index}_" + "Q" * 2200,
                    "items": [{
                        "id": "m3", "chars": 1, "normalized_chars": 1,
                        "content_sha256": digest, "raw_sha256": digest,
                    }],
                    "duplicate_groups": [],
                    "summary": {"item_count": 1, "duplicate_group_count": 0,
                                "unique_content_count": 1},
                }
                large_keys.append(_add_receipt(
                    store, bucket, base["id"], 500 + index, output=big_output,
                    purpose=f"公开目的：耗尽页额度 {index}",
                ))
            pr = service(cfg).request("detail", related(base))["program_receipts"]
            self.assertEqual(pr["total"], 5)
            self.assertEqual(len(pr["items"]), 5)
            self.assertEqual([item["op_key"] for item in pr["items"]],
                             [*reversed(large_keys), small_key])
            for index, item in enumerate(pr["items"][:4]):
                self.assertEqual(item["op_key"], large_keys[3 - index])
                self.assertTrue(item["output_truncated"])
                self.assertIsNone(item["output"])
                self.assertEqual(item["output_preview"], TRUNCATED_NOTICE)
                self.assertGreater(item["output_chars"], 2200)
                self.assertGreater(item["output_bytes"], 2200)
                self.assertRegex(item["output_sha256"], r"^sha256:[0-9a-f]{64}$")
            small_item = pr["items"][-1]
            self.assertEqual(small_item["op_key"], small_key)
            self.assertTrue(small_item["output_truncated"],
                             "页输出额度耗尽后即便原始输出较小也不得回传前缀")
            self.assertIsNone(small_item["output"])
            self.assertEqual(small_item["output_preview"], TRUNCATED_NOTICE)
            self.assertEqual(small_item["output_chars"], len(small_text))
            self.assertEqual(small_item["output_bytes"], len(small_text.encode("utf-8")))
            self.assertEqual(small_item["output_sha256"], sha256_text(small_text))
            serialized = json.dumps(pr, ensure_ascii=False)
            for marker in ("BIG_UNKNOWN_MARKER", "SMALL_OUTPUT_BUDGET_MARKER",
                           "Q" * 24, "UNKNOWN_SMALL"):
                self.assertNotIn(marker, serialized)
            self.assertLess(len(serialized), 30000)

    def test_corrupt_receipt_rows_and_store_are_isolated_from_old_detail(self):
        with sample() as (cfg, w):
            m = service(cfg, _run_program(["m3"], purpose="公开目的：损坏隔离原回执"), DONE)
            job = launch(m)
            self.assertEqual(job["status"], "completed", job["summary"])
            bucket = _bucket(w)
            store = _store(cfg)
            good_before = store.records(bucket, job["id"])
            self.assertEqual(len(good_before), 1)
            good_key = good_before[0]["op_key"]
            bad_key = _add_receipt(store, bucket, job["id"], 77, purpose="损坏的合成回执")
            work_path = _work_db(cfg)
            with closing(db.connect(work_path)) as conn:
                conn.execute(
                    f"UPDATE {RECEIPT_TABLE} SET output_json=?, audit_json=?, public_args=? "
                    "WHERE bucket=? AND job=? AND op_key=?",
                    ("{not-json-" + RAW_MARKER, "{not-audit-" + UID_MARKER,
                     '{"api_key":"' + HOST_MARKER + '"}', bucket, job["id"], bad_key),
                )
            detail = m.request("detail", related(job))
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(detail["id"], job["id"])
            self.assertTrue(detail["summary"])
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertTrue(pr["available"])
            self.assertEqual(pr["total"], 2)
            self.assertEqual(pr["skipped"], 1)
            self.assertTrue(pr["partial"])
            self.assertEqual([item["op_key"] for item in pr["items"]], [good_key])
            self.assertEqual(pr["items"][0]["purpose"], "公开目的：损坏隔离原回执")
            serialized = json.dumps(pr, ensure_ascii=False)
            for marker in (RAW_MARKER, UID_MARKER, HOST_MARKER, bad_key):
                self.assertNotIn(marker, serialized)

        with sample() as (cfg, w):
            m = service(cfg, _run_program(["m3"], purpose="公开目的：表结构损坏"), DONE)
            job = launch(m)
            self.assertEqual(job["status"], "completed", job["summary"])
            with closing(db.connect(_work_db(cfg))) as conn:
                conn.execute(f"DROP TABLE {ARTIFACT_TABLE}")
                conn.execute(f"DROP TABLE {RECEIPT_TABLE}")
                conn.execute(f"CREATE TABLE {RECEIPT_TABLE} (bucket TEXT)")
            detail = m.request("detail", related(job))
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(detail["id"], job["id"])
            self.assertTrue(detail["summary"])
            pr = detail["program_receipts"]
            _assert_public_receipt_shape(self, pr)
            self.assertFalse(pr["available"])
            self.assertEqual(pr["error"], "receipt_store_unreadable")
            self.assertEqual(pr["items"], [])
            self.assertEqual(pr["total"], 0)
            self.assertFalse(pr["truncated"])
            self.assertNotIn(str(cfg.base_dir), json.dumps(pr, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
