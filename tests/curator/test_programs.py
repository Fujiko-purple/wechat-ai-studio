"""W4 注册分析程序、运行器、多轮恢复和隔离拒绝的离线测试。"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import w4_program_fixtures as fixtures
from wxbot_studio.curator import program_runtime, programs, sandbox_isolation
from wxbot_studio.curator.program_runtime import (
    CancelToken, HarnessTask, InMemoryProgramLedger, JsonlProgramLedger,
    ModelCallError, ModelSlot, ProgramCall, ProgramExecutor, ProgressTracker,
    ResolvedProgramCall, ResumeRejected, TaskCheckpoint, TaskHarness, TaskScope,
)
from wxbot_studio.curator.programs import (
    ProgramLookupError, ProgramRegistry, ProgramSpec, SchemaError, canonical_json,
    sha256_text, validate_schema,
)


class DummyContext:
    def __init__(self):
        self.checks = 0
        self.artifacts = []

    def checkpoint(self, stage=""):
        self.checks += 1

    def add_artifact(self, name, content, *, media_type="application/json"):
        self.artifacts.append((name, content, media_type))


def run_builtin(name, payload):
    registry = programs.builtin_registry()
    spec = registry.resolve(name)
    programs.validate_program_input(spec, payload)
    context = DummyContext()
    output = spec.handler(payload, context)
    programs.validate_program_output(spec, output)
    assert context.checks > 0, "长循环程序必须留下协作检查点"
    return output, context


def _input_schema(properties, required=()):
    return {"type": "object", "additionalProperties": False,
            "required": list(required), "properties": dict(properties)}


def fixture_spec(name, handler_name, properties, required=(), **overrides):
    options = dict(
        title="测试替身程序", description="仅用于 W4 离线边界测试，不进入正式注册表。",
        version="1.0.0", timeout_seconds=2.0, max_input_bytes=64 * 1024,
        max_output_bytes=64 * 1024, max_artifact_bytes=2048, max_artifacts=2,
        max_stdio_bytes=128, output_schema={"type": "object"},
    )
    options.update(overrides)
    return ProgramSpec(
        name=name, handler=getattr(fixtures, handler_name),
        input_schema=_input_schema(properties, required), read_scope=frozenset(properties), **options,
    )


def fixture_registry(*specs):
    registry = ProgramRegistry()
    for spec in specs or (
        fixture_spec("fixture.slow", "slow_loop", {"wait_for_deadline": {"type": "boolean"}}, timeout_seconds=4.0),
        fixture_spec("fixture.crash", "crash_exit", {"code": {"type": "integer", "minimum": 0, "maximum": 255}}),
        fixture_spec("fixture.large", "large_output", {"chars": {"type": "integer", "minimum": 1, "maximum": 200000}},
                     max_output_bytes=256),
        fixture_spec("fixture.noisy", "noisy", {
            "stdout_chars": {"type": "integer", "minimum": 1, "maximum": 20000},
            "stderr_chars": {"type": "integer", "minimum": 1, "maximum": 20000},
        }),
        fixture_spec("fixture.artifact", "artifact_writer", {
            "name": {"type": "string", "minLength": 1, "maxLength": 80},
            "content": {"type": "string", "maxLength": 2000},
            "media_type": {"type": "string", "minLength": 1, "maxLength": 100},
        }),
        fixture_spec("fixture.error", "raise_error", {"message": {"type": "string", "maxLength": 2000}}),
        fixture_spec("fixture.echo", "echo", {"value": {"type": "string", "minLength": 1}}, required=["value"],
                     output_schema={"type": "object", "additionalProperties": False, "required": ["echo"],
                                    "properties": {"echo": {"type": "string"}}}),
    ):
        registry.register(spec)
    return registry


# ---------------------------------------------------------------- 内置分析程序（直接调用纯函数）


def test_fingerprint_normalization_duplicates_and_determinism():
    payload = {
        "items": [
            {"id": "a", "text": " Hello   World ", "version": "v1"},
            {"id": "b", "text": "hello world", "version": "v2"},
            {"id": "c", "text": "HELLO\nWORLD"},
        ],
        "normalization": "nfkc_collapse",
    }
    first, context = run_builtin("content.fingerprint", payload)
    second, _ = run_builtin("content.fingerprint", payload)
    assert first == second
    hashes = [item["content_sha256"] for item in first["items"]]
    assert hashes[0] == hashes[1] == hashes[2]
    assert first["items"][0]["raw_sha256"] != first["items"][1]["raw_sha256"]
    assert first["items"][0]["version"] == "v1"
    assert first["duplicate_groups"] == [{"content_sha256": hashes[0], "ids": ["a", "b", "c"]}]
    assert first["summary"] == {"item_count": 3, "duplicate_group_count": 1, "unique_content_count": 1}
    exact, _ = run_builtin("content.fingerprint", {"items": payload["items"], "normalization": "exact"})
    assert exact["items"][0]["content_sha256"] != exact["items"][1]["content_sha256"]
    assert exact["duplicate_groups"] == []
    assert context.checks >= 4
    try:
        run_builtin("content.fingerprint", {"items": [{"id": "x", "text": "x"}, {"id": "x", "text": "y"}]})
    except programs.ProgramFailure as exc:
        assert exc.code == "duplicate_item_id"
    else:
        raise AssertionError("重复 id 应拒绝")


def test_provenance_reconcile_detects_missing_extra_changed_duplicates():
    payload = {
        "expected": [
            {"target_id": 1, "source_uid": "s1", "stamp": "aa", "version": 1, "role": "source"},
            {"target_id": 2, "source_uid": "s2", "stamp": "bb", "version": 1, "role": "source"},
            {"target_id": 3, "source_uid": "s3", "stamp": "cc", "version": 1, "role": "source"},
        ],
        "observed": [
            {"target_id": 1, "source_uid": "s1", "stamp": "aa", "version": 1, "role": "source"},
            {"target_id": "6", "source_uid": "s1", "stamp": "same-source", "version": 1, "role": "context"},
            {"target_id": 2, "source_uid": "s2", "stamp": "bb2", "version": 2, "role": "source"},
            {"target_id": 4, "source_uid": "s4", "stamp": "dd", "version": 1, "role": "source"},
            {"target_id": 5, "source_uid": "s5", "stamp": "ee", "version": 1, "role": "source"},
            {"target_id": 5, "source_uid": "s5", "stamp": "ee2", "version": 2, "role": "context"},
        ],
    }
    out, context = run_builtin("provenance.reconcile", payload)
    assert [(row["target_id"], row["source_uid"]) for row in out["missing"]] == [(3, "s3")]
    assert {(row["target_id"], row["source_uid"]) for row in out["extra"]} == {(4, "s4"), (5, "s5"), ("6", "s1")}
    assert len(out["extra"]) == 4
    assert len(out["changed"]) == 1
    diff = out["changed"][0]["differences"]
    assert diff["stamp"] == {"expected": "bb", "observed": "bb2"}
    assert diff["version"] == {"expected": 1, "observed": 2}
    assert len(out["duplicate_observed"]) == 1
    assert set(out["duplicate_observed"][0]["fields_differing"]) == {"stamp", "version", "role"}
    assert out["duplicate_expected"] == []
    assert out["shared_sources"] == [{"source_uid": "s1", "target_keys": ["i:1", "s:6"]}]
    assert out["summary"]["changed_count"] == 1 and out["summary"]["shared_source_count"] == 1
    assert context.checks > 0


def test_duplicates_analyze_exact_near_shared_source_and_pair_cap():
    payload = {
        "items": [
            {"id": "a", "text": "项目进度：今天完成接口联调，并等待验收。", "source_uids": ["s1"]},
            {"id": "b", "text": "项目进度：今天完成接口调试，并等待验收。", "source_uids": ["s2"]},
            {"id": "c", "text": "项目进度：今天完成接口联调，并等待验收。", "source_uids": ["s1"]},
            {"id": "d", "text": "中午吃牛肉面，与项目无关。", "source_uids": ["s3"]},
            {"id": "e", "text": "这是一段完全不同的话题，只是碰巧引用了同一个来源。", "source_uids": ["s1"]},
        ],
        "similarity_threshold": 0.8,
        "max_pairs": 10,
    }
    out, _ = run_builtin("duplicates.analyze", payload)
    assert len(out["exact_groups"]) == 1 and out["exact_groups"][0]["ids"] == ["a", "c"]
    pairs = {(row["left_id"], row["right_id"]): row for row in out["near_pairs"]}
    assert pairs[("a", "b")]["relation"] in ("near_text", "same_source_and_near_text")
    assert pairs[("a", "b")]["similarity"] > 0.8
    assert ("a", "e") in pairs and pairs[("a", "e")]["relation"] == "same_source"
    assert pairs[("a", "e")]["same_sources"] == ["s1"]
    assert all("d" not in key for key in pairs)
    assert out["shared_source_groups"] == [{"source_uid": "s1", "ids": ["a", "c", "e"]}]
    assert out["truncated"] is False
    capped, _ = run_builtin("duplicates.analyze", dict(payload, max_pairs=1))
    assert capped["truncated"] is True and len(capped["near_pairs"]) == 1
    assert capped["summary"]["candidate_pair_count"] > 1


def test_rules_trial_counts_metrics_mismatches_and_trials_are_not_truth():
    payload = {
        "rules": [
            {"name": "含游戏但不含广告", "any": ["游戏"], "none": ["广告"]},
            {"name": "游戏攻略双条件", "all": ["游戏", "攻略"]},
        ],
        "samples": [
            {"id": "s1", "text": "今晚开黑打游戏", "expected": True},
            {"id": "s2", "text": "游戏攻略分享", "expected": True},
            {"id": "s3", "text": "游戏广告推广", "expected": False},
            {"id": "s4", "text": "今天吃什么", "expected": False},
            {"id": "s5", "text": "别的游戏", "expected": False},
        ],
    }
    out, _ = run_builtin("rules.trial", payload)
    first, second = out["rules"]
    assert first["counts"] == {"tp": 2, "fp": 1, "tn": 2, "fn": 0}
    assert first["metrics"]["precision"] == round(2 / 3, 6)
    assert first["metrics"]["recall"] == 1.0
    assert first["mismatches"] == [{"id": "s5", "expected": False, "matched": True}]
    assert second["counts"] == {"tp": 1, "fp": 0, "tn": 3, "fn": 1}
    assert second["metrics"]["precision"] == 1.0 and second["metrics"]["recall"] == 0.5
    assert second["metrics"]["f1"] == round(2 / 3, 6)
    assert second["mismatches"] == [{"id": "s1", "expected": True, "matched": False}]
    assert out["summary"] == {"rule_count": 2, "sample_count": 5, "total_mismatches": 2}
    # 无任何预测正例时 precision 必须为 null，不能伪造 0 分以外的“精确率”。
    only_negative, _ = run_builtin("rules.trial", {
        "rules": [{"name": "不命中", "any": ["不存在的词"]}],
        "samples": [{"id": "n1", "text": "普通文本", "expected": False}],
    })
    assert only_negative["rules"][0]["metrics"]["precision"] is None
    assert only_negative["rules"][0]["metrics"]["recall"] is None
    assert only_negative["rules"][0]["metrics"]["f1"] is None


def test_longtext_align_reports_spans_for_replace_and_insert():
    left = "第一段\n第二段\n第三段\n"
    right = "第一段\n第二段改写\n第三段\n新增段\n"
    out, _ = run_builtin("longtext.align", {"left": left, "right": right, "unit": "line"})
    assert out["unit"] == "line" and out["left_units"] == 3 and out["right_units"] == 4
    assert out["matched_units"] == 2 and 0 < out["ratio"] < 1
    tags = [op["op"] for op in out["operations"]]
    assert "equal" in tags and "replace" in tags and "insert" in tags
    assert out["summary"]["gap_count"] == 2
    for op in out["operations"]:
        if op["left_chars"] is not None:
            start, end = op["left_chars"]
            assert 0 <= start < end <= len(left)
        if op["right_chars"] is not None:
            start, end = op["right_chars"]
            assert 0 <= start < end <= len(right)
        if op["op"] == "equal":
            l0, l1 = op["left_chars"]
            r0, r1 = op["right_chars"]
            assert left[l0:l1].strip() == right[r0:r1].strip()
    paragraph, _ = run_builtin("longtext.align", {
        "left": "甲段\n\n乙段", "right": "甲段\n\n乙段修订", "unit": "paragraph", "ignore_whitespace": False,
    })
    assert paragraph["left_units"] == 2 and paragraph["right_units"] == 2
    assert {op["op"] for op in paragraph["operations"]} >= {"equal", "replace"}


def test_changeset_verify_valid_preview_and_invalid_conflicts():
    snapshot = {
        "objects": [
            {"id": "a", "type": "entity", "version": 1, "status": "active"},
            {"id": "b", "type": "entity", "version": 1, "status": "active"},
            {"id": "c", "type": "entity", "version": 1, "status": "active"},
        ],
        "relations": [{"id": "r1", "from": "a", "to": "b", "kind": "parent", "version": 1}],
        "acyclic_kinds": ["parent", "dependency"],
    }
    ops = [
        {"op": "update_object", "op_id": "u1", "target": "b", "expected_version": 1, "fields": {"name": "B2"}},
        {"op": "archive_object", "op_id": "a1", "target": "c", "expected_version": 1},
        {"op": "create_object", "op_id": "c1", "new_id": "d", "object_type": "entity", "fields": {"name": "D"}},
        {"op": "retarget_relation", "op_id": "t1", "target": "r1", "expected_version": 1, "new_to": "d"},
        {"op": "create_relation", "op_id": "c2", "relation_id": "r2", "from": "b", "to": "d", "kind": "dependency"},
    ]
    unchanged_input = copy.deepcopy(dict(snapshot, operations=ops))
    out, _ = run_builtin("changeset.verify", dict(snapshot, operations=ops))
    assert out["ok"] is True and out["errors"] == []
    assert out["summary"] == {"operation_count": 5, "applied_operations": 5, "error_count": 0}
    assert out["preview"]["updated_objects"] == ["b"]
    assert out["preview"]["archived_objects"] == ["c"]
    assert out["preview"]["created_objects"] == ["d"]
    assert out["preview"]["retargeted_relations"] == ["r1"]
    assert out["preview"]["created_relations"] == ["r2"]
    assert len(out["state_digest"]) > 20
    # 纯函数不修改调用者快照
    assert dict(snapshot, operations=ops) == unchanged_input

    invalid_ops = [
        {"op": "update_object", "op_id": "badver", "target": "a", "expected_version": 9, "fields": {"name": "x"}},
        {"op": "archive_object", "op_id": "badref", "target": "b", "expected_version": 1},
        {"op": "retarget_relation", "op_id": "self", "target": "r1", "expected_version": 1, "new_to": "a"},
        {"op": "create_relation", "op_id": "cycle", "relation_id": "r2", "from": "b", "to": "a", "kind": "parent"},
        {"op": "create_relation", "op_id": "dup", "relation_id": "r3", "from": "a", "to": "b", "kind": "parent"},
        {"op": "archive_object", "op_id": "a1", "target": "c", "expected_version": 1},
        {"op": "archive_object", "op_id": "a1", "target": "c", "expected_version": 1},
    ]
    bad, _ = run_builtin("changeset.verify", dict(snapshot, operations=invalid_ops))
    assert bad["ok"] is False
    codes = [error["code"] for error in bad["errors"]]
    for expected_code in ("version_conflict", "object_referenced", "self_reference", "cycle_detected",
                          "duplicate_relation", "duplicate_op_id"):
        assert expected_code in codes, (expected_code, codes)
    assert "c" in bad["preview"]["archived_objects"], "有效操作仍可进入预演，但整体 ok 必须为 false"


def test_retrieval_compare_metrics_improvement_regression_and_duplicates():
    payload = {
        "k": 3,
        "cases": [
            {"id": "q1", "relevant": ["a", "b"], "baseline": ["x", "a", "c", "b"], "candidate": ["b", "a"]},
            {"id": "q2", "relevant": ["z"], "baseline": ["z"], "candidate": ["y", "y"]},
        ],
    }
    out, _ = run_builtin("retrieval.compare", payload)
    q1, q2 = out["cases"]
    assert q1["outcome"] == "improved"
    assert q1["baseline"]["recall_at_k"] == 0.5 and q1["baseline"]["mrr_at_k"] == 0.5
    assert q1["candidate"]["recall_at_k"] == 1.0 and q1["candidate"]["mrr_at_k"] == 1.0
    assert q1["candidate"]["ndcg_at_k"] == 1.0
    assert q2["outcome"] == "regressed"
    assert q2["baseline"]["recall_at_k"] == 1.0 and q2["candidate"]["recall_at_k"] == 0.0
    assert q2["candidate"]["duplicates"] == [{"id": "y", "rank": 2}]
    assert out["summary"] == {"case_count": 2, "improved": 1, "regressed": 1, "same": 0}
    assert out["aggregate"]["delta"]["recall_at_k"] == -0.25


def test_schema_contract_registry_and_input_overreach_rejection():
    registry = programs.builtin_registry()
    names = [spec.name for spec in registry.list_specs()]
    assert names == sorted(names) and len(names) == 7
    for spec in registry.list_specs():
        assert spec.public_dict()["side_effects"] == "none"
        assert set(spec.read_scope) == set(spec.input_schema["properties"])
        assert spec.input_schema["additionalProperties"] is False
    assert registry.resolve("content.fingerprint").version == "1.0.0"
    try:
        registry.resolve("content.fingerprint", "9.9.9")
    except ProgramLookupError as exc:
        assert exc.code == "program_version_not_found"
    else:
        raise AssertionError("未注册版本应拒绝")
    try:
        registry.register(registry.resolve("content.fingerprint"))
    except ValueError:
        pass
    else:
        raise AssertionError("重复注册必须拒绝")
    for key in ("path", "url", "token", "credentials", "command"):
        try:
            programs.validate_program_input(registry.resolve("content.fingerprint"), {
                "items": [{"id": "a", "text": "x"}], key: "overreach",
            })
        except SchemaError as exc:
            assert "超出" in exc.message or "范围" in exc.message or "字段" in exc.message
        else:
            raise AssertionError(f"{key} 应被 schema 拒绝")
    validate_schema({"a": True, "n": 2}, {"type": "object", "required": ["a", "n"], "properties": {
        "a": {"type": "boolean"}, "n": {"type": "integer", "minimum": 0}}})
    try:
        validate_schema({"a": 1}, {"type": "object", "properties": {"a": {"type": "string"}}})
    except SchemaError as exc:
        assert "数量" in exc.message or "^.a" in str(exc) or "期望类型" in exc.message
    else:
        raise AssertionError("bool 不能冒充 string 或不合法整数")
    try:
        validate_schema(True, {"type": "integer"})
    except SchemaError:
        pass
    else:
        raise AssertionError("bool 不能冒充整数")
    # 读取范围声明与 schema 属性必须一致
    try:
        ProgramSpec(name="bad.scope", version="1.0.0", title="坏范围", description="应被拒绝",
                    handler=lambda data, ctx: {}, input_schema=_input_schema({"a": {"type": "string"}}, ["a"]),
                    output_schema={"type": "object"}, read_scope=frozenset({"b"}))
    except ValueError:
        pass
    else:
        raise AssertionError("read_scope 错配必须拒绝")


# ---------------------------------------------------------------- 运行器：真实子进程、超时、取消、退出与输出


def _executor(reg, work_root, artifact_root=None, ledger=None, redact_values=()):
    return ProgramExecutor(reg, ledger=ledger, work_root=work_root, artifact_root=artifact_root,
                           redact_values=redact_values)


def test_executor_builtin_success_jsonl_audit_and_temp_cleanup():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = JsonlProgramLedger(base / "audit" / "calls.jsonl")
        executor = _executor(programs.builtin_registry(), base / "work", base / "artifacts", ledger)
        (base / "work").mkdir()
        result = executor.execute(ProgramCall(
            program="content.fingerprint", purpose="核对合成知识内容指纹",
            input={"items": [{"id": "k1", "text": "PRIVATE_TEXT_MARKER_123"}]},
            input_refs=("object:1", "snapshot:v7"),
            scope={"account_scope_id": 1, "group_scope_id": 3, "snapshot_version": "7"},
        ))
        assert result.ok and result.status == "succeeded" and result.exit_code == 0
        assert result.output["summary"]["item_count"] == 1
        assert result.output_sha256 == sha256_text(canonical_json(result.output))
        assert result.workspace_cleaned is True
        assert list((base / "work").iterdir()) == [], "每次调用的临时目录必须清理"
        records = ledger.records()
        assert len(records) == 1
        record = records[0]
        assert record["schema"] == "w4.program_call.v1"
        assert record["call_id"] == result.call_id and record["program"] == "content.fingerprint"
        assert record["status"] == "succeeded" and record["ok"] is True and record["exit_code"] == 0
        assert record["purpose"] == "核对合成知识内容指纹"
        assert record["input_refs"] == ["object:1", "snapshot:v7"]
        assert record["read_scope"] == ["items", "normalization"]
        assert record["limits"]["timeout_seconds"] == 8.0
        assert record["started_at"] and record["finished_at"]
        assert record["output_sha256"] == result.output_sha256 and record["output_bytes"] > 0
        raw_line = (base / "audit" / "calls.jsonl").read_text(encoding="utf-8")
        assert "PRIVATE_TEXT_MARKER_123" not in raw_line, "审计账本不应保存原始输入正文"
        assert "output" not in record
        # 内存账本与 JSONL 账本均可读取且相互独立
        memory = InMemoryProgramLedger()
        memory.append(record)
        assert memory.records() == [record]
        assert memory.records() is not memory.records()


def test_executor_rejects_overreach_before_spawn_and_audits_refusal():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = InMemoryProgramLedger()
        executor = _executor(programs.builtin_registry(), base, None, ledger)
        for key in ("path", "url", "token", "credentials", "command", "env"):
            result = executor.execute(ProgramCall(
                program="content.fingerprint", purpose="尝试越权",
                input={"items": [{"id": "a", "text": "x"}], key: "C:/Windows/secret"},
            ))
            assert result.status == "invalid_input" and result.error_code == "forbidden_input_field"
            assert result.exit_code is None and result.stdout == "" and result.workspace_cleaned is True
        out_of_scope = executor.execute(ProgramCall(
            program="content.fingerprint", purpose="额外字段",
            input={"items": [{"id": "a", "text": "x"}], "extra": "y"},
        ))
        assert out_of_scope.status == "invalid_input" and out_of_scope.error_code == "out_of_read_scope"
        missing_purpose = executor.execute(ProgramCall(
            program="content.fingerprint", input={"items": [{"id": "a", "text": "x"}]},
        ))
        assert missing_purpose.error_code == "purpose_required"
        unknown = executor.execute(ProgramCall(program="nope", input={}, purpose="不存在"))
        assert unknown.status == "not_found" and unknown.error_code == "program_not_found"
        records = ledger.records()
        assert len(records) == 9
        assert all(record["exit_code"] is None for record in records)
        assert all(record["status"] in ("invalid_input", "not_found") for record in records)
        assert records[0]["error_code"] == "forbidden_input_field"
        assert not (base / "w4-call-any").exists()


def test_executor_timeout_kills_process_and_cleans_work_directory():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = InMemoryProgramLedger()
        slow = fixture_spec("fixture.slow", "slow_loop", {"wait_for_deadline": {"type": "boolean"}}, timeout_seconds=0.45)
        executor = _executor(fixture_registry(slow), base, None, ledger)
        began = time.monotonic()
        result = executor.execute(ProgramCall(
            program="fixture.slow", input={"wait_for_deadline": True}, purpose="超时终止测试",
        ))
        elapsed = time.monotonic() - began
        assert result.status == "timed_out" and not result.ok
        assert result.error_code == "timed_out" and result.exit_code is not None
        assert elapsed < 4.0, f"超时终止耗时过长：{elapsed}"
        assert result.workspace_cleaned is True and list(base.iterdir()) == []
        record = ledger.records()[0]
        assert record["status"] == "timed_out" and record["exit_code"] is not None
        assert record["workspace_cleaned"] is True
        assert "时限" in record["message"]


def test_executor_cancel_before_start_and_during_run():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = InMemoryProgramLedger()
        slow = fixture_spec("fixture.slow", "slow_loop", {"wait_for_deadline": {"type": "boolean"}}, timeout_seconds=5.0)
        executor = _executor(fixture_registry(slow), base, None, ledger)
        token = CancelToken()
        token.cancel("操作者预先取消")
        pre = executor.execute(ProgramCall(program="fixture.slow", input={}, purpose="预先取消"), cancel_token=token)
        assert pre.status == "cancelled" and pre.error_code == "cancelled"
        assert pre.exit_code is None and "预先取消" in pre.message
        assert base.exists() and list(base.iterdir()) == []

        token2 = CancelToken()
        timer = threading.Timer(0.2, lambda: token2.cancel("操作者中途取消"))
        timer.daemon = True
        began = time.monotonic()
        timer.start()
        try:
            mid = executor.execute(ProgramCall(
                program="fixture.slow", input={"wait_for_deadline": True}, purpose="中途取消",
            ), cancel_token=token2)
        finally:
            timer.cancel()
            timer.join(0.5)
        elapsed = time.monotonic() - began
        assert mid.status == "cancelled" and mid.error_code == "cancelled"
        assert mid.exit_code is not None and elapsed < 4.0
        assert "中途取消" in mid.message and list(base.iterdir()) == []
        records = ledger.records()
        assert [record["status"] for record in records] == ["cancelled", "cancelled"]
        assert records[1]["exit_code"] is not None and records[1]["workspace_cleaned"] is True


def test_executor_process_exit_and_handler_exception_are_audited_without_traceback():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = InMemoryProgramLedger()
        executor = _executor(fixture_registry(), base, None, ledger, ("CUSTOM_TOPSECRET_991",))
        crash = executor.execute(ProgramCall(program="fixture.crash", input={"code": 7}, purpose="进程硬退出"))
        assert crash.status == "failed" and crash.error_code == "process_exit_without_result"
        assert crash.exit_code == 7 and "7" in crash.message
        boom = executor.execute(ProgramCall(
            program="fixture.error", input={"message": "boom sk-test-FAKE123456 CUSTOM_TOPSECRET_991"},
            purpose="异常审计",
        ))
        assert boom.status == "failed" and boom.error_code == "program_error"
        assert boom.exit_code == 0 and "RuntimeError" in boom.message
        assert "Traceback" not in boom.message
        assert "sk-test-FAKE123456" not in boom.message and "CUSTOM_TOPSECRET_991" not in boom.message
        assert "[REDACTED]" in boom.message
        records = ledger.records()
        assert records[0]["exit_code"] == 7 and records[0]["error_code"] == "process_exit_without_result"
        assert records[1]["status"] == "failed" and "CUSTOM_TOPSECRET_991" not in json.dumps(records, ensure_ascii=False)


def test_executor_output_cap_and_stdio_truncation_secret_redaction_env_cleared():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        ledger = InMemoryProgramLedger()
        noisy_spec = fixture_spec("fixture.noisy", "noisy", {
            "stdout_chars": {"type": "integer", "minimum": 1, "maximum": 20000},
            "stderr_chars": {"type": "integer", "minimum": 1, "maximum": 20000},
        }, max_output_bytes=2048, max_stdio_bytes=128)
        large_spec = fixture_spec("fixture.large", "large_output",
                                  {"chars": {"type": "integer", "minimum": 1, "maximum": 200000}}, max_output_bytes=256)
        executor = _executor(fixture_registry(noisy_spec, large_spec), base, None, ledger, ("CUSTOM_TOPSECRET_991",))
        too_large = executor.execute(ProgramCall(program="fixture.large", input={"chars": 5000}, purpose="输出超限"))
        assert too_large.status == "output_too_large" and too_large.error_code == "output_too_large"
        assert too_large.output is None and too_large.output_sha256 is None and too_large.exit_code == 0
        with patch.dict(os.environ, {"W4_TEST_SECRET": "do-not-leak-env-secret"}):
            noisy = executor.execute(ProgramCall(
                program="fixture.noisy", input={"stdout_chars": 5000, "stderr_chars": 5000}, purpose="输出截断与脱敏",
            ))
        assert noisy.ok and noisy.exit_code == 0
        assert noisy.output == {"env_secret_visible": False, "ok": True}, "子进程不应看到父进程凭据环境变量"
        assert noisy.stdout_truncated and noisy.stderr_truncated
        assert noisy.stdout_bytes > 5000 and noisy.stderr_bytes > 5000
        for stream in (noisy.stdout, noisy.stderr):
            assert len(stream.encode("utf-8")) <= 128
            assert "[REDACTED]" in stream
            for secret in ("sk-test-FAKE123456", "CUSTOM_TOPSECRET_991", "syntheticBearerToken12345"):
                assert secret not in stream
        for record in ledger.records():
            text = json.dumps(record, ensure_ascii=False)
            assert "do-not-leak-env-secret" not in text
            assert "sk-test-FAKE123456" not in text and "CUSTOM_TOPSECRET_991" not in text
            assert "syntheticBearerToken12345" not in text
        assert ledger.records()[1]["stdout_truncated"] and ledger.records()[1]["stderr_truncated"]


def test_executor_artifacts_materialized_and_traversal_or_missing_store_rejected():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        work, artifacts = base / "work", base / "artifacts"
        work.mkdir()
        ledger = InMemoryProgramLedger()
        spec = fixture_spec("fixture.artifact", "artifact_writer", {
            "name": {"type": "string", "minLength": 1, "maxLength": 80},
            "content": {"type": "string", "maxLength": 2000},
            "media_type": {"type": "string", "minLength": 1, "maxLength": 100},
        }, max_artifact_bytes=128, max_artifacts=2)
        executor = _executor(fixture_registry(spec), work, artifacts, ledger)
        good = executor.execute(ProgramCall(
            program="fixture.artifact", input={"name": "report.json", "content": "artifact-body", "media_type": "text/plain"},
            purpose="产物写入测试",
        ))
        assert good.ok and good.exit_code == 0 and len(good.artifacts) == 1
        artifact = good.artifacts[0]
        assert artifact.name == "report.json" and artifact.media_type == "text/plain"
        assert artifact.size_bytes == len(b"artifact-body")
        assert artifact.sha256 == "sha256:" + hashlib.sha256(b"artifact-body").hexdigest()
        assert artifact.relative_path == good.call_id + "/report.json"
        stored = artifacts / artifact.relative_path
        assert stored.read_bytes() == b"artifact-body"
        assert ledger.records()[0]["artifacts"][0]["relative_path"] == artifact.relative_path
        assert list(work.iterdir()) == []

        bad_name = executor.execute(ProgramCall(
            program="fixture.artifact", input={"name": "../escape.txt", "content": "x"}, purpose="路径越权测试",
        ))
        assert bad_name.status == "failed" and bad_name.error_code == "invalid_artifact_name"
        assert not (base / "escape.txt").exists() and not (artifacts / "escape.txt").exists()

        too_big = executor.execute(ProgramCall(
            program="fixture.artifact", input={"name": "big.txt", "content": "z" * 200}, purpose="产物超限",
        ))
        assert too_big.status == "failed" and too_big.error_code == "artifact_too_large"

        no_store = _executor(fixture_registry(spec), work, None, ledger)
        missing = no_store.execute(ProgramCall(
            program="fixture.artifact", input={"name": "report.json", "content": "abc"}, purpose="缺少产物目录",
        ))
        assert missing.status == "failed" and missing.error_code == "artifact_store_missing"
        assert missing.artifacts == ()


def test_executor_output_schema_violation_and_limit_override_guard():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        bad_output = fixture_spec(
            "fixture.echo", "echo", {"value": {"type": "string", "minLength": 1}}, required=["value"],
            output_schema=_input_schema({"value": {"type": "string"}}, ["value"]),
        )
        ledger = InMemoryProgramLedger()
        executor = _executor(fixture_registry(bad_output), base, None, ledger)
        # handler 返回 {"echo": "..."}，但 output_schema 要求 {"value": ...}，不能当作成功。
        result = executor.execute(ProgramCall(program="fixture.echo", input={"value": "x"}, purpose="输出契约破坏"))
        assert result.status == "failed" and result.error_code == "output_schema_violation"
        assert result.exit_code == 0 and result.output is None
        widen = executor.execute(ProgramCall(program="fixture.echo", input={"value": "x"}, purpose="放宽时限",
                                             timeout_seconds=999.0))
        assert widen.status == "invalid_input" and widen.error_code == "invalid_timeout"
        narrow = executor.execute(ProgramCall(program="fixture.echo", input={"value": "x"}, purpose="缩窄时限",
                                              timeout_seconds=0.5))
        assert narrow.status == "failed" and narrow.error_code == "output_schema_violation"
        assert ledger.records()[-1]["limits"]["timeout_seconds"] == 0.5


def test_progress_tracker_repeat_changed_observation_barren_and_state_roundtrip():
    tracker = ProgressTracker(no_progress_limit=2)
    sig = tracker.signature("p", "1.0.0", {"b": 2, "a": 1})
    sig_same = tracker.signature("p", "1.0.0", {"a": 1, "b": 2})
    assert sig == sig_same and sig != tracker.signature("p", "1.0.0", {"a": 1, "b": 3})
    first = tracker.observe(sig, "obs1")
    assert first.progress and not first.should_stop and first.reason == "new_call"
    second = tracker.observe(sig, "obs1")
    assert not second.progress and second.streak == 1 and not second.should_stop and second.repeated
    changed = tracker.observe(sig, "obs2")
    assert changed.progress and changed.streak == 0 and changed.repeated and changed.reason == "observation_changed"
    again1 = tracker.observe(sig, "obs2")
    again2 = tracker.observe(sig, "obs2")
    assert not again1.should_stop and again2.should_stop and again2.streak == 2
    restored = ProgressTracker(2, tracker.state())
    assert restored.state() == tracker.state()
    barrier = restored.record_barren("invalid_model_output")
    assert barrier.should_stop and barrier.reason == "invalid_model_output"
    for bad in (0, True, 21, "2"):
        try:
            ProgressTracker(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("非法无进展阈值应拒绝")


# ---------------------------------------------------------------- Harness：失败切换、指令、恢复、无进展


def _base_scope(**changes):
    values = dict(account_scope_id=1, group_scope_id=3, snapshot_version="sv-7",
                  snapshot_digest="sha256:" + "a" * 64, permission_digest="perm-1")
    values.update(changes)
    return TaskScope(**values)


def _tool_action(program="content.fingerprint", arguments=None, **extra):
    action = {
        "tool": "run_program", "program": program,
        "arguments": arguments if arguments is not None else {"items": [{"id": "k1", "text": "同一份内容"}]},
        "purpose": "核对合成内容",
    }
    action.update(extra)
    return action


def test_harness_model_failover_appended_directive_remaining_and_full_events():
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        work.mkdir()
        ledger = InMemoryProgramLedger()
        executor = _executor(programs.builtin_registry(), work, None, ledger)
        scope = _base_scope()
        task = HarnessTask(
            task_id="w4-task-1", instructions="核对合成内容并报告。", scope=scope,
            initial_remaining=(program_runtime.RemainingItem("r1", "原事项", "pending"),),
            max_rounds=5, no_progress_limit=2, allowed_programs=("content.fingerprint",),
        )
        holder = {}
        calls = {"primary": 0, "backup": 0}
        prompts = []

        def failing_primary(messages):
            calls["primary"] += 1
            raise ModelCallError("rate_limited", "合成限流")

        def succeeding_same_slot(messages):
            calls["primary"] += 1
            prompts.append(messages)
            if len(prompts) == 1:
                holder["harness"].append_directive("补充指令：只核对本群已授权范围。", author="operator", at_ms=123456)
                return json.dumps(_tool_action(remaining=[
                    {"id": "r1", "title": "原事项", "status": "in_progress", "detail": "正在核对"},
                    {"id": "r2", "title": "补充事项", "status": "pending"},
                ]), ensure_ascii=False)
            return json.dumps({
                "done": True, "summary": "主流程已给出两份成绩单，详细核对已展开。",
                "remaining": [
                    {"id": "r1", "title": "原事项", "status": "done"},
                    {"id": "r2", "title": "补充事项", "status": "blocked", "detail": "缺少独立来源"},
                ],
            }, ensure_ascii=False)

        def backup(messages):
            calls["backup"] += 1
            raise AssertionError("同 slot_id 的第二个位置成功后不应再调用备份")

        slots = [ModelSlot("primary", failing_primary), ModelSlot("primary", succeeding_same_slot),
                 ModelSlot("backup", backup)]
        harness = TaskHarness(task, slots, executor=executor)
        holder["harness"] = harness
        result = harness.run()
        assert result.status == "completed_with_remaining" and result.error_code is None
        assert result.model_calls == 4 and result.program_calls == 1 and calls == {"primary": 4, "backup": 0}
        assert result.summary == "主流程已给出两份成绩单，详细核对已展开。"
        assert [item.item_id for item in result.pending_remaining] == ["r2"]
        assert [(item.item_id, item.status) for item in result.remaining] == [("r1", "done"), ("r2", "blocked")]
        assert len(result.directives) == 1 and result.directives[0].text.startswith("补充指令")
        assert result.directives[0].author == "operator" and result.directives[0].appended_at_ms == 123456
        kinds = [(event["kind"], event.get("status")) for event in result.events]
        assert kinds == [("model", "failed"), ("model", "succeeded"), ("program", None), ("model", "failed"), ("model", "succeeded")]
        program_event = next(event for event in result.events if event["kind"] == "program")
        assert program_event["result"]["status"] == "succeeded"
        assert program_event["result"]["output"]["summary"]["item_count"] == 1
        assert program_event["progress"]["progress"] is True
        # 第二轮模型提示必须包含追加指令、更新后的剩余事项和上一轮完整公开工具结果。
        assert len(prompts) == 2
        second_prompt_text = "\n".join(message["content"] for message in prompts[1])
        assert "补充指令：只核对本群已授权范围。" in second_prompt_text
        assert '"r1"' in second_prompt_text and '"status":"in_progress"' in second_prompt_text
        assert '"call_id"' in second_prompt_text
        assert len(ledger.records()) == 1 and ledger.records()[0]["status"] == "succeeded"
        assert harness._checkpoint().status == "completed_with_remaining"


def test_harness_all_model_slots_failed_preserves_remaining_and_insights():
    scope = _base_scope()
    task = HarnessTask(task_id="w4-model-fail", instructions="合成任务", scope=scope,
                       initial_remaining=(program_runtime.RemainingItem("left", "保留的事项", "pending"),), max_rounds=2)
    calls = []

    def first(messages):
        calls.append("first")
        raise ModelCallError("overloaded", "合成过载")

    def second(messages):
        calls.append("second")
        raise TimeoutError("合成超时")

    snapshots = []
    harness = TaskHarness(task, [ModelSlot("primary", first), ModelSlot("backup", second)],
                          ledger=InMemoryProgramLedger(), checkpoint_sink=lambda cp: snapshots.append(cp.to_dict()))
    result = harness.run()
    assert result.status == "model_failed" and result.error_code == "all_model_slots_failed"
    assert result.model_calls == 2 and result.program_calls == 0 and calls == ["first", "second"]
    assert [event["status"] for event in result.events] == ["failed", "failed"]
    assert [event["slot_index"] for event in result.events] == [1, 2]
    assert [item.item_id for item in result.pending_remaining] == ["left"]
    assert snapshots and snapshots[-1]["status"] == "model_failed" and snapshots[-1]["remaining"][0]["id"] == "left"


def test_harness_repeated_same_call_stops_on_no_progress():
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        work.mkdir()
        ledger = InMemoryProgramLedger()
        executor = _executor(programs.builtin_registry(), work, None, ledger)
        scope = _base_scope()
        task = HarnessTask(task_id="w4-no-progress", instructions="避免反复调用同一分析。", scope=scope,
                           max_rounds=7, no_progress_limit=2, allowed_programs=("content.fingerprint",))
        model_calls = {"n": 0}

        def stuck(messages):
            model_calls["n"] += 1
            return json.dumps(_tool_action(), ensure_ascii=False)

        snapshots = []
        harness = TaskHarness(task, [ModelSlot("primary", stuck)], executor=executor,
                              checkpoint_sink=lambda cp: snapshots.append(cp.to_dict()))
        result = harness.run()
        assert result.status == "no_progress" and result.error_code == "no_progress"
        assert "重复调用且无新观察" in result.summary
        assert result.model_calls == 3 and result.program_calls == 3 and model_calls["n"] == 3
        assert [record["status"] for record in ledger.records()] == ["succeeded"] * 3
        progress_events = [event["progress"] for event in result.events if event["kind"] == "program"]
        assert [p["progress"] for p in progress_events] == [True, False, False]
        assert [p["streak"] for p in progress_events] == [0, 1, 2]
        assert progress_events[-1]["should_stop"] is True
        assert snapshots[-1]["status"] == "no_progress"


def test_harness_cancel_budget_and_invalid_model_output_not_stored_as_reasoning():
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        work.mkdir()
        scope = _base_scope()
        # 1) 模型回调后取消：执行器看到预取消信号，不再启动子进程。
        ledger = InMemoryProgramLedger()
        executor = _executor(programs.builtin_registry(), work, None, ledger)
        token = CancelToken()
        task = HarnessTask(task_id="w4-cancel", instructions="合成取消任务", scope=scope,
                           max_rounds=3, allowed_programs=("content.fingerprint",))

        def cancelling(messages):
            token.cancel("操作者停止")
            return json.dumps(_tool_action(), ensure_ascii=False)

        harness = TaskHarness(task, [ModelSlot("primary", cancelling)], executor=executor, cancel_token=token)
        result = harness.run()
        assert result.status == "cancelled" and result.error_code == "cancelled"
        assert "操作者停止" in result.summary
        assert result.model_calls == 1 and result.program_calls == 1
        assert ledger.records()[0]["status"] == "cancelled" and ledger.records()[0]["exit_code"] is None
        assert list(work.iterdir()) == []

        # 2) 轮次预算耗尽保留剩余事项。
        ledger2 = InMemoryProgramLedger()
        executor2 = _executor(programs.builtin_registry(), work, None, ledger2)
        budget_task = HarnessTask(task_id="w4-budget", instructions="合成预算任务", scope=scope,
                                  initial_remaining=(program_runtime.RemainingItem("todo", "未完成", "pending"),),
                                  max_rounds=1, allowed_programs=("content.fingerprint",))
        budget = TaskHarness(budget_task, [ModelSlot("primary", lambda messages: _tool_action())],
                             executor=executor2).run()
        assert budget.status == "budget_exhausted" and budget.error_code == "max_rounds"
        assert budget.rounds == 1 and budget.program_calls == 1
        assert [item.item_id for item in budget.pending_remaining] == ["todo"]

        # 3) 不合协议/夹带私有字段的模型输出只留错误元数据，绝不落正文。
        task3 = HarnessTask(task_id="w4-invalid-model", instructions="合成无效输出", scope=scope,
                            max_rounds=3, no_progress_limit=1)
        raw_reasoning = "PRIVATE_CHAIN_SHOULD_NOT_BE_STORED"
        seen = {"n": 0}

        def invalid(messages):
            seen["n"] += 1
            return json.dumps({"done": True, "summary": "完成", "reasoning": raw_reasoning})

        snapshots = []
        result3 = TaskHarness(task3, [ModelSlot("primary", invalid)],
                              ledger=InMemoryProgramLedger(),
                              checkpoint_sink=lambda cp: snapshots.append(cp.to_dict())).run()
        assert result3.status == "no_progress" and result3.error_code == "no_progress"
        assert result3.model_calls == 1 and result3.program_calls == 0
        assert result3.events[0]["kind"] == "model" and result3.events[0]["status"] == "invalid"
        assert raw_reasoning not in json.dumps(result3.to_dict(), ensure_ascii=False)
        assert raw_reasoning not in json.dumps(snapshots, ensure_ascii=False)


def test_harness_checkpoint_resume_no_replay_terminal_and_integrity_validation():
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        work.mkdir()
        scope = _base_scope()
        registry = programs.builtin_registry()
        ledger = InMemoryProgramLedger()
        executor = _executor(registry, work, None, ledger)
        task = HarnessTask(
            task_id="w4-resume", instructions="先核对内容，再恢复完成。", scope=scope,
            initial_remaining=(program_runtime.RemainingItem("r1", "恢复后待办", "pending"),),
            max_rounds=4, no_progress_limit=2, allowed_programs=("content.fingerprint",),
        )
        saved = []
        crashed = {"done": False}

        def first_model(messages):
            return _tool_action(remaining=[{"id": "r1", "title": "恢复后待办", "status": "in_progress"}])

        def sink(cp):
            saved.append(cp.to_json())
            if cp.program_calls == 1 and cp.status == "running" and not crashed["done"]:
                crashed["done"] = True
                raise RuntimeError("模拟进程在首轮后崩溃")

        original = TaskHarness(task, [ModelSlot("primary", first_model)], executor=executor, checkpoint_sink=sink)
        try:
            original.run()
        except RuntimeError as exc:
            assert "模拟进程" in str(exc)
        else:
            raise AssertionError("断点回调应模拟中断")
        assert len(saved) == 1 and len(ledger.records()) == 1
        saved_checkpoint = TaskCheckpoint.from_dict(saved[0])
        assert saved_checkpoint.status == "running" and saved_checkpoint.round == 1
        assert saved_checkpoint.program_calls == 1 and len(saved_checkpoint.events) == 2
        # 序列化往返稳定
        assert TaskCheckpoint.from_dict(saved_checkpoint.to_json()).to_json() == saved_checkpoint.to_json()

        resumed_prompts = []
        resumed_calls = {"n": 0}

        def resumed_model(messages):
            resumed_calls["n"] += 1
            resumed_prompts.append(messages)
            return json.dumps({"done": True, "summary": "从断点完成，未重放已成功操作。",
                               "remaining": [{"id": "r1", "title": "恢复后待办", "status": "done"}]})

        resumed_harness = TaskHarness.resume(
            saved[0], [ModelSlot("primary", resumed_model)], current_scope=scope,
            registry=registry, ledger=ledger, work_root=work, artifact_root=None,
            checkpoint_sink=lambda cp: saved.append(cp.to_json()),
        )
        resumed_result = resumed_harness.run()
        assert resumed_result.resumed is True and resumed_result.status == "completed"
        assert resumed_result.rounds == 2 and resumed_result.model_calls == 2 and resumed_result.program_calls == 1
        assert resumed_calls["n"] == 1 and len(ledger.records()) == 1, "已成功的程序调用不得在恢复时重放"
        assert resumed_result.pending_remaining == ()
        assert len(resumed_result.events) == 3
        assert resumed_result.events[1]["kind"] == "program"
        assert any("上一份内容指纹" in msg["content"] or "content_sha256" in msg["content"] for msg in resumed_prompts[0])
        assert saved[-1] and TaskCheckpoint.from_dict(saved[-1]).status == "completed"

        # 已终结断点再次恢复直接返回终态，不再调用模型或工具。
        terminal = TaskHarness.resume(
            saved[-1], [ModelSlot("primary", lambda messages: (_ for _ in ()).throw(AssertionError("不应再调用模型")))],
            current_scope=scope, registry=registry, ledger=ledger, work_root=work,
        )
        terminal_result = terminal.run()
        assert terminal_result.status == "completed" and terminal_result.resumed is True
        assert terminal_result.model_calls == 2 and len(ledger.records()) == 1

        # 范围、快照版本、快照摘要或权限变化都必须拒绝，且不得调用任何回调。
        for changes, field in (
            ({"snapshot_version": "sv-8"}, "snapshot_version"),
            ({"snapshot_digest": "sha256:" + "b" * 64}, "snapshot_digest"),
            ({"permission_digest": "perm-revoked"}, "permission_digest"),
            ({"group_scope_id": 4}, "group_scope_id"),
        ):
            forbidden_model = ModelSlot("primary", lambda messages: (_ for _ in ()).throw(AssertionError("拒绝恢复时不能调用模型")))
            try:
                TaskHarness.resume(saved[0], [forbidden_model], current_scope=_base_scope(**changes),
                                    registry=registry, ledger=ledger, work_root=work)
            except ResumeRejected as exc:
                assert exc.code == "scope_binding_changed", exc
                assert field in exc.conflicts, exc.conflicts
                assert exc.remaining[0]["id"] == "r1"
            else:
                raise AssertionError(f"{field} 变化应拒绝恢复")
        # 任务指纹篡改与未知 schema 断点拒绝。
        tampered = json.loads(saved[0])
        tampered["task"]["instructions"] = "被篡改的指令"
        try:
            TaskHarness.resume(tampered, [ModelSlot("primary", lambda m: "{}")],
                               current_scope=scope, registry=registry, ledger=ledger, work_root=work)
        except ResumeRejected as exc:
            assert exc.code == "checkpoint_integrity"
        else:
            raise AssertionError("任务指纹不一致应拒绝")
        try:
            TaskCheckpoint.from_dict({"schema": "unknown"})
        except ValueError:
            pass
        else:
            raise AssertionError("未知断点 schema 应拒绝")


def test_harness_resume_rejects_program_version_change():
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder) / "work"
        work.mkdir()
        scope = _base_scope()
        spec_v1 = fixture_spec("harness.echo", "echo", {"value": {"type": "string", "minLength": 1}},
                               required=["value"], version="1.0.0",
                               output_schema=_input_schema({"echo": {"type": "string"}}, ["echo"]))
        reg_v1 = fixture_registry(spec_v1)
        ledger = InMemoryProgramLedger()
        executor = _executor(reg_v1, work, None, ledger)
        task = HarnessTask(task_id="w4-version", instructions="程序版本变化保护。", scope=scope,
                           max_rounds=3, allowed_programs=("harness.echo",))
        saved = []

        def tool_model(messages):
            return json.dumps(_tool_action(program="harness.echo", arguments={"value": "v1"}))

        # 首轮程序成功并写入审计后，由断点回调模拟进程崩溃。
        ledger2 = InMemoryProgramLedger()
        executor2 = _executor(reg_v1, work, None, ledger2)
        crashed = {"flag": False}

        def crash_sink(cp):
            saved.append(cp.to_json())
            if cp.program_calls == 1 and not crashed["flag"]:
                crashed["flag"] = True
                raise RuntimeError("模拟崩溃")

        original = TaskHarness(task, [ModelSlot("primary", tool_model)], executor=executor2, checkpoint_sink=crash_sink)
        try:
            original.run()
        except RuntimeError:
            pass
        assert saved and TaskCheckpoint.from_dict(saved[0]).round == 1
        spec_v2 = fixture_spec("harness.echo", "echo", {"value": {"type": "string", "minLength": 1}},
                               required=["value"], version="1.0.1",
                               output_schema=_input_schema({"echo": {"type": "string"}}, ["echo"]))
        reg_v2 = fixture_registry(spec_v2)
        try:
            TaskHarness.resume(
                saved[0], [ModelSlot("primary", lambda m: JSON_DONE)],
                current_scope=scope, registry=reg_v2, ledger=ledger2, work_root=work,
            )
        except ResumeRejected as exc:
            assert exc.code == "program_versions_changed"
            assert exc.conflicts == ("registry_signature",)
        else:
            raise AssertionError("程序版本变化应拒绝断点恢复")
        # 同一版本新注册表实例可正常恢复并完成。
        done = TaskHarness.resume(
            saved[0], [ModelSlot("primary", lambda m: json.dumps({"done": True, "summary": "版本一致，恢复完成"}))],
            current_scope=scope, registry=fixture_registry(spec_v1), ledger=ledger2, work_root=work,
        ).run()
        assert done.status == "completed" and done.resumed is True and done.program_calls == 1
        assert len(ledger2.records()) == 1


JSON_DONE = json.dumps({"done": True, "summary": "完成"}, ensure_ascii=False)


# ---------------------------------------------------------------- 隔离探测与临时脚本拒绝


def test_isolation_probe_conservative_on_windows_linux_and_cli_presence():
    win = sandbox_isolation.probe_isolation(platform_name="Windows", env={"PATH": ""}, executable=lambda name: False)
    assert win.verdict == "blocked" and win.can_run_temp_script is False and win.verified_backend is None
    assert win.blocker_code == "isolation_unverified"
    assert any(check.name == "windows_job_object" and not check.sufficient for check in win.checks)
    assert any(check.name == "verified_isolation_backend" and check.status == "unavailable" for check in win.checks)
    assert all(not check.sufficient for check in win.checks)
    with_cli = sandbox_isolation.probe_isolation(platform_name="Windows", env={"PATH": "C:/fake"},
                                                  executable=lambda name: name == "docker")
    assert with_cli.verdict == "blocked" and with_cli.can_run_temp_script is False
    docker_check = next(check for check in with_cli.checks if check.name == "container_cli:docker")
    assert docker_check.status == "unverified" and not docker_check.sufficient
    linux = sandbox_isolation.probe_isolation(
        platform_name="Linux", env={"PATH": "/usr/bin"},
        executable=lambda name: name in ("bwrap", "docker"),
        path_exists=lambda path: str(path) in ("/.dockerenv", "/proc/self/status"),
    )
    assert linux.verdict == "blocked" and not linux.can_run_temp_script and linux.verified_backend is None
    assert all(not check.sufficient for check in linux.checks)
    assert any(check.name == "container_marker" and check.status == "observed_insufficient" for check in linux.checks)
    assert any(check.name == "sandbox_cli:bwrap" and check.status == "unverified" for check in linux.checks)


def test_temp_script_entry_refuses_execution_records_blocker_and_never_falls_back_to_host():
    with tempfile.TemporaryDirectory() as folder:
        sentinel = Path(folder) / "should_never_exist.txt"
        script = (
            "import os, pathlib, socket\n"
            f"pathlib.Path({str(sentinel)!r}).write_text('executed')\n"
            "print(os.environ.get('W4_TEST_SECRET'))\n"
            "print(socket.gethostname())\n"
        )
        ledger = InMemoryProgramLedger()
        with patch.dict(os.environ, {"W4_TEST_SECRET": "TOP_SECRET_NEVER_LOGGED"}):
            request = sandbox_isolation.TempScriptRequest(
                language="python", script=script, purpose="合成越权脚本拒绝测试",
                input_refs=("snapshot:v1",), timeout_seconds=1.0,
                max_output_bytes=1024, max_memory_bytes=16 * 1024 * 1024, artifact_names=("out.json",),
            )
            decision = sandbox_isolation.execute_temp_script(request, ledger=ledger)
        assert decision.allowed is False and decision.status == "blocked"
        assert decision.code == "isolation_unverified"
        assert not sentinel.exists(), "临时脚本绝不能退回宿主机执行"
        assert decision.report is not None and decision.report.can_run_temp_script is False
        assert decision.script_sha256 == sha256_text(script) and decision.script_chars == len(script)
        assert decision.request_digest and decision.audit["executed"] is False
        assert decision.audit["child_process_started"] is False
        records = ledger.records()
        assert len(records) == 1
        record = records[0]
        assert record["kind"] == "temp_script" and record["status"] == "blocked"
        assert record["allowed"] is False and record["executed"] is False
        assert record["code"] == "isolation_unverified" and record["purpose"] == "合成越权脚本拒绝测试"
        assert record["script_sha256"] == decision.script_sha256
        serialized = json.dumps(record, ensure_ascii=False)
        assert script not in serialized
        assert "should_never_exist" not in serialized
        assert "socket.gethostname" not in serialized
        assert "TOP_SECRET_NEVER_LOGGED" not in serialized
        assert "isolation_unverified" in serialized
        # 即便伪造的探测器宣称可用，本模块没有经过审查的隔离实现，也绝不执行。
        fake_probe = dataclasses.replace(
            sandbox_isolation.probe_isolation(platform_name="Windows", env={"PATH": ""}, executable=lambda n: False),
            can_run_temp_script=True, verified_backend="fake-unreviewed", verdict="ready",
        )
        still_refused = sandbox_isolation.execute_temp_script(request, probe=lambda: fake_probe)
        assert still_refused.allowed is False and still_refused.status == "blocked"
        assert still_refused.code == "isolation_unverified" and not sentinel.exists()
        # 非声明语言/额外字段在入口校验即拒绝，不运行任何内容。
        invalid_ledger = InMemoryProgramLedger()
        invalid = sandbox_isolation.execute_temp_script(
            {"language": "shell", "script": "echo bad", "purpose": "非法语言"}, ledger=invalid_ledger,
        )
        assert invalid.allowed is False and invalid.status == "invalid_request" and invalid.code == "invalid_request"
        assert invalid_ledger.records()[0]["status"] == "invalid_request"
        extra = sandbox_isolation.execute_temp_script(
            {"language": "python", "script": "print(1)", "purpose": "额外字段", "path": sentinel},
        )
        assert extra.allowed is False and extra.code == "invalid_request" and not sentinel.exists()


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        started = time.monotonic()
        try:
            fn()
            print(f"PASS {name} ({int((time.monotonic() - started) * 1000)}ms)")
        except Exception:
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
