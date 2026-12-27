"""R5 · 任务可见材料到 ProgramCall 的纯输入转换器回归；仅合成材料/内存注册表，无执行、无数据库、无网络。"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

try:
    from wxbot_studio.curator import program_inputs
    _IMPORT_ERROR: BaseException | None = None
except Exception as exc:  # 先红：缺实现时逐项报错，不把一个 ImportError 计成全文件唯一失败。
    program_inputs = None
    _IMPORT_ERROR = exc

from wxbot_studio.curator import program_ledger, programs
from wxbot_studio.curator.program_ledger import input_digest
from wxbot_studio.curator.program_runtime import ProgramCall
from wxbot_studio.curator.programs import (
    PROTOCOL_VERSION, ProgramRegistry, ProgramSpec, builtin_registry, canonical_json,
    sha256_text, validate_program_input,
)

FP = "content.fingerprint"
DUP = "duplicates.analyze"
ALIGN = "longtext.align"
VERSION = "1.0.0"


def _mat(text, *, kind="chapter", version=1, content_sha256=None, **extra):
    value = {"type": kind, "text": text}
    if version is not None:
        value["version"] = version
    if content_sha256 is not None:
        value["content_sha256"] = content_sha256
    value.update(extra)
    return value


def _req(program=FP, version=VERSION, purpose="核对任务材料的公开摘要", refs=("m1", "m2"), params=None):
    return {
        "program": program,
        "version": version,
        "purpose": purpose,
        "refs": list(refs),
        "params": {} if params is None else params,
    }


def _all_keys(value):
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(key)
            found |= _all_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= _all_keys(item)
    return found


class ProgramInputAdapterTest(unittest.TestCase):
    def setUp(self):
        if program_inputs is None:
            self.fail(f"program_inputs 尚未实现（红测基线）：{_IMPORT_ERROR!r}")

    def _raises_code(self, code, materials, request, **kwargs):
        with self.assertRaises(program_inputs.ProgramInputError) as caught:
            program_inputs.prepare_program_call(materials, request, **kwargs)
        self.assertEqual(getattr(caught.exception, "code", None), code, str(caught.exception))
        return caught.exception

    # ---------------------------------------------------------------- 三个程序的正例

    def test_content_fingerprint_builds_complete_call_and_safe_summaries(self):
        text_2 = "第二份正文：合成标记 ALPHA_2"
        text_1 = "第一份正文：合成标记 BETA_1"
        materials = {
            "m2": {"type": "message", "content_sha256": sha256_text(text_2), "text": text_2},
            "m1": {"type": "chapter", "version": 7, "text": text_1},
            "unused": {"type": "chapter", "version": 1, "text": "UNUSED_MATERIAL_TEXT_MUST_NOT_ENTER_CALL"},
        }
        request = {
            "program": FP, "version": VERSION, "purpose": "  核对两份材料的内容指纹  ",
            "refs": ["m2", "m1"], "params": {"normalization": "trim"},
        }
        snapshot = (copy.deepcopy(materials), copy.deepcopy(request))
        prepared = program_inputs.prepare_program_call(materials, request)

        self.assertIsInstance(prepared, program_inputs.PreparedProgramCall)
        self.assertIsInstance(prepared.call, ProgramCall)
        call = prepared.call
        self.assertEqual(call.program, FP)
        self.assertEqual(call.version, VERSION)
        self.assertEqual(call.purpose, "核对两份材料的内容指纹")
        self.assertEqual(call.input_refs, ("m2", "m1"))
        self.assertIsNone(call.timeout_seconds)
        self.assertIsNone(call.scope)
        expected_input = {
            "normalization": "trim",
            "items": [
                {"id": "m2", "text": text_2},
                {"id": "m1", "text": text_1, "version": "7"},
            ],
        }
        self.assertEqual(call.input, expected_input)
        self.assertEqual(dict(call.input), expected_input)
        validate_program_input(builtin_registry().resolve(FP, VERSION), call.input)

        expected_refs = [
            {"ref": "m2", "type": "message", "version": None, "content_sha256": sha256_text(text_2)},
            {"ref": "m1", "type": "chapter", "version": "7", "content_sha256": None},
        ]
        expected_sha = input_digest(expected_input)
        expected_bytes = len(canonical_json(expected_input).encode("utf-8"))
        self.assertEqual(expected_sha, sha256_text(canonical_json(expected_input)))
        self.assertEqual(prepared.op_key, f"{FP}@{VERSION}:{prepared.op_key.split(':', 1)[1]}")
        self.assertRegex(prepared.op_key, r"^content\.fingerprint@1\.0\.0:sha256:[0-9a-f]{64}$")
        self.assertEqual(prepared.binding, {
            "schema": program_inputs.BINDING_SCHEMA,
            "program": FP, "program_version": VERSION, "protocol_version": PROTOCOL_VERSION,
            "params": {"normalization": "trim"}, "refs": expected_refs,
            "input_sha256": expected_sha, "input_bytes": expected_bytes,
            "op_key": prepared.op_key,
        })
        self.assertEqual(prepared.public_args, {
            "schema": program_inputs.PUBLIC_ARGS_SCHEMA,
            "program": FP, "program_version": VERSION, "params": {"normalization": "trim"},
            "input_sha256": expected_sha, "materials_sha256": input_digest(expected_refs),
            "ref_count": 2, "op_key": prepared.op_key,
        })
        public_bytes = len(canonical_json(prepared.public_args).encode("utf-8"))
        self.assertLessEqual(public_bytes, 4096, "public_args 必须可直接满足回执默认 4KiB 上限")
        self.assertEqual(materials, snapshot[0], "不得改动调用端已授权材料")
        self.assertEqual(request, snapshot[1], "不得改动模型请求")
        self.assertNotIn("text", _all_keys(prepared.binding))
        self.assertNotIn("text", _all_keys(prepared.public_args))
        summary = json.dumps({
            "op_key": prepared.op_key, "public_args": prepared.public_args, "binding": prepared.binding,
            "purpose": prepared.call.purpose,
        }, ensure_ascii=False)
        for marker in (text_2, text_1, "ALPHA_2", "BETA_1", "UNUSED_MATERIAL_TEXT"):
            self.assertNotIn(marker, summary, "公开摘要/绑定不能包含原文")
        self.assertNotIn("UNUSED_MATERIAL_TEXT", json.dumps(call.input, ensure_ascii=False))

    def test_duplicates_analyze_uses_items_and_bounded_defaults(self):
        text_1 = "苹果 香蕉 苹果 重复样例一"
        text_2 = "苹果 香蕉 相似样例二"
        materials = {
            "d1": {"type": "record", "version": "v2", "text": text_1},
            "d2": {"type": "record", "version": "v2", "text": text_2},
        }
        request = _req(program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 1})
        prepared = program_inputs.prepare_program_call(materials, request)
        call = prepared.call
        self.assertEqual(call.program, DUP)
        self.assertEqual(call.version, VERSION)
        self.assertEqual(call.input_refs, ("d1", "d2"))
        self.assertEqual(call.input, {
            "items": [{"id": "d1", "text": text_1}, {"id": "d2", "text": text_2}],
            "similarity_threshold": 1.0, "max_pairs": 20,
        })
        self.assertIs(type(call.input["similarity_threshold"]), float)
        self.assertIs(type(call.input["max_pairs"]), int)
        self.assertEqual(prepared.binding["params"], {"similarity_threshold": 1.0, "max_pairs": 20})
        validate_program_input(builtin_registry().resolve(DUP, VERSION), call.input)

        defaults = program_inputs.prepare_program_call(materials, _req(program=DUP, refs=["d1", "d2"], params={}))
        self.assertEqual(defaults.binding["params"], {"similarity_threshold": 0.82, "max_pairs": 20})
        self.assertEqual(defaults.call.input["similarity_threshold"], 0.82)
        # 不提供 params 与显式空 params 等价。
        omitted = dict(defaults_request := _req(program=DUP, refs=["d1", "d2"], params={}))
        omitted.pop("params")
        self.assertEqual(program_inputs.prepare_program_call(materials, omitted).op_key, defaults.op_key)
        explicit = program_inputs.prepare_program_call(materials, _req(
            program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 0.82, "max_pairs": 20},
        ))
        self.assertEqual(explicit.op_key, defaults.op_key)
        self.assertEqual(explicit.binding, defaults.binding)
        upper = program_inputs.prepare_program_call(materials, _req(
            program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 0.0, "max_pairs": 50},
        ))
        self.assertEqual(upper.binding["params"], {"similarity_threshold": 0.0, "max_pairs": 50})

    def test_longtext_align_maps_ordered_refs_to_left_right_and_defaults(self):
        text_a = "甲段第一行\n甲段第二行"
        text_b = "乙段第一行\n乙段第二行"
        materials = {
            "a": {"type": "message", "content_sha256": sha256_text(text_a), "text": text_a},
            "b": {"type": "chapter", "version": 4, "text": text_b},
            "c": {"type": "message", "version": 1, "text": "未选中的材料"},
        }
        request = _req(program=ALIGN, refs=["b", "a"], params={"unit": "paragraph", "ignore_whitespace": False})
        prepared = program_inputs.prepare_program_call(materials, request)
        self.assertEqual(prepared.call.program, ALIGN)
        self.assertEqual(prepared.call.input_refs, ("b", "a"))
        self.assertEqual(prepared.call.input, {
            "left": text_b, "right": text_a, "unit": "paragraph", "ignore_whitespace": False,
        })
        validate_program_input(builtin_registry().resolve(ALIGN, VERSION), prepared.call.input)

        default = program_inputs.prepare_program_call(materials, _req(program=ALIGN, refs=["b", "a"], params={}))
        self.assertEqual(default.call.input, {
            "left": text_b, "right": text_a, "unit": "line", "ignore_whitespace": True,
        })
        self.assertEqual(default.binding["params"], {"unit": "line", "ignore_whitespace": True})
        swapped = program_inputs.prepare_program_call(materials, _req(program=ALIGN, refs=["a", "b"], params={}))
        self.assertEqual(swapped.call.input["left"], text_a)
        self.assertEqual(swapped.call.input["right"], text_b)
        self.assertNotEqual(swapped.op_key, default.op_key)

    # ---------------------------------------------------------------- 稳定操作标识与绑定

    def test_operation_key_binds_program_version_ref_versions_and_normalized_params(self):
        materials = {
            "a": {"type": "chapter", "version": 5, "text": "甲材料：同一段已授权原文"},
            "b": {"type": "chapter", "content_sha256": sha256_text("乙材料：另一段已授权原文"),
                  "text": "乙材料：另一段已授权原文"},
        }
        request = _req(refs=["a", "b"], params={"normalization": "collapse_whitespace"})
        first = program_inputs.prepare_program_call(materials, request)
        second = program_inputs.prepare_program_call(copy.deepcopy(materials), copy.deepcopy(request))
        self.assertEqual(first.op_key, second.op_key)
        self.assertEqual(first.binding, second.binding)
        self.assertEqual(first.public_args, second.public_args)
        self.assertEqual(first.call.input, second.call.input)
        self.assertEqual(first.binding["input_sha256"], input_digest(first.call.input))
        # purpose 是公开标签，不参与语义操作标识。
        relabeled = program_inputs.prepare_program_call(materials, dict(request, purpose="另一个公开目的"))
        self.assertEqual(relabeled.op_key, first.op_key)
        self.assertNotEqual(relabeled.call.purpose, first.call.purpose)

        # 即使声明版本/摘要不变，原文变化也必须改变 input_sha256 与 op_key。
        changed_text = copy.deepcopy(materials)
        changed_text["a"]["text"] += "（被改写）"
        rewritten = program_inputs.prepare_program_call(changed_text, request)
        self.assertNotEqual(rewritten.binding["input_sha256"], first.binding["input_sha256"])
        self.assertNotEqual(rewritten.op_key, first.op_key)

        # duplicates.analyze 的输入不含材料版本；版本变化仍必须改变绑定与 op_key。
        dup_materials = {
            "d1": {"type": "record", "version": 5, "text": "重复候选一，内容相同长度近似"},
            "d2": {"type": "record", "version": 5, "text": "重复候选二，另一段合成内容"},
        }
        dup_request = _req(program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 0.5})
        dup_first = program_inputs.prepare_program_call(dup_materials, dup_request)
        bumped = copy.deepcopy(dup_materials)
        bumped["d1"]["version"] = 6
        dup_bumped = program_inputs.prepare_program_call(bumped, dup_request)
        self.assertEqual(dup_bumped.binding["input_sha256"], dup_first.binding["input_sha256"])
        self.assertEqual(dup_bumped.call.input, dup_first.call.input)
        self.assertEqual(dup_bumped.binding["refs"][0]["version"], "6")
        self.assertNotEqual(dup_bumped.op_key, dup_first.op_key)
        self.assertNotEqual(dup_bumped.public_args["materials_sha256"], dup_first.public_args["materials_sha256"])

        # 提供内容指纹时必须核实等于本次输入正文（含换行/制表符）的摘要，不能错绑；
        # 正文与指纹一起变化后 input_sha256 与 op_key 都必须变化。
        shifted_text = "另一枚正文 with\t制表符\n与换行  "
        fingerprinted = copy.deepcopy(dup_materials)
        fingerprinted["d1"]["text"] = shifted_text
        fingerprinted["d1"]["content_sha256"] = sha256_text("别的正文")
        self._raises_code("material_content_sha_mismatch", fingerprinted, dup_request)
        fingerprinted["d1"]["content_sha256"] = sha256_text(shifted_text)
        fp_bound = program_inputs.prepare_program_call(fingerprinted, dup_request)
        self.assertEqual(fp_bound.binding["refs"][0]["content_sha256"], sha256_text(shifted_text))
        self.assertEqual(fp_bound.call.input["items"][0]["text"], shifted_text)
        self.assertNotEqual(fp_bound.binding["input_sha256"], dup_first.binding["input_sha256"])
        self.assertNotEqual(fp_bound.op_key, dup_first.op_key)

        # 规范参数：int/float 等价、默认显式等价、改变参数/引用顺序都必须改变 op_key。
        defaults = program_inputs.prepare_program_call(dup_materials, _req(program=DUP, refs=["d1", "d2"], params={}))
        as_int = program_inputs.prepare_program_call(
            dup_materials, _req(program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 1})
        )
        as_float = program_inputs.prepare_program_call(
            dup_materials, _req(program=DUP, refs=["d1", "d2"], params={"similarity_threshold": 1.0})
        )
        self.assertEqual(as_int.binding["params"], {"similarity_threshold": 1.0, "max_pairs": 20})
        self.assertEqual(as_int.op_key, as_float.op_key)
        self.assertEqual(as_int.binding, as_float.binding)
        changed_param = program_inputs.prepare_program_call(
            dup_materials, _req(program=DUP, refs=["d1", "d2"], params={"max_pairs": 21})
        )
        self.assertNotEqual(changed_param.op_key, defaults.op_key)
        reversed_refs = program_inputs.prepare_program_call(
            dup_materials, _req(program=DUP, refs=["d2", "d1"], params={})
        )
        self.assertNotEqual(reversed_refs.op_key, defaults.op_key)

        # 程序版本改变：仅当 registry 确有该版本时接受，且 op_key 的 program@version 前缀与摘要都变化。
        spec = builtin_registry().resolve(FP, VERSION)
        registry = ProgramRegistry()
        registry.register(spec)
        registry.register(dataclasses.replace(spec, version="2.0.0"))
        v1 = program_inputs.prepare_program_call(
            materials, _req(refs=["a", "b"], params={"normalization": "exact"}))
        v2_request = _req(refs=["a", "b"], params={"normalization": "exact"})
        v2_request["version"] = "2.0.0"
        v2 = program_inputs.prepare_program_call(materials, v2_request, registry=registry)
        self.assertEqual(v2.call.version, "2.0.0")
        self.assertEqual(v2.binding["program_version"], "2.0.0")
        self.assertTrue(v2.op_key.startswith(f"{FP}@2.0.0:sha256:"))
        self.assertNotEqual(v2.op_key, v1.op_key)
        self._raises_code("program_version_not_found", materials, v2_request)

    # ---------------------------------------------------------------- 材料/请求形状与越权

    def test_material_mapping_requires_only_authorized_descriptor_fields(self):
        request = _req(refs=["m1"], params={})
        for bad_materials in ([], None, "materials", 3):
            self._raises_code("materials_invalid", bad_materials, request)
        self._raises_code("material_invalid", {"m1": "just text"}, request)
        self._raises_code("material_invalid", {"m1": ["chapter", 1, "text"]}, request)

        for field, value in (
            ("path", "C:/Users/host/secret.txt"), ("url", "https://example.invalid"),
            ("command", "echo bad"), ("scope", {"group": 1}), ("input", {"items": []}),
            ("raw_input", "原文"), ("text_extra", "x"),
        ):
            self._raises_code("material_field_not_allowed", {"m1": _mat("合法正文", **{field: value})}, request)
        self._raises_code("material_invalid", {"m1": {"version": 1, "text": "ok"}}, request)
        self._raises_code("material_invalid", {"m1": {"type": "chapter", "version": 1}}, request)
        self._raises_code("material_version_missing", {"m1": {"type": "chapter", "text": "ok"}}, request)
        self._raises_code("material_version_missing", {"m1": {"type": "chapter", "version": None,
                                                              "content_sha256": None, "text": "ok"}}, request)
        for bad_type in ("", " ", " chapter", "chapter ", "x" * 41, 5, True, "bad\x00type", "bad\ntype"):
            self._raises_code("material_type_invalid", {"m1": _mat("ok", kind=bad_type)}, request)
        for bad_version in (True, -1, 2**63, "", " ", " 1", "1 ", "1\x00", "v" * 41, 1.5, {}, []):
            self._raises_code("material_version_invalid", {"m1": _mat("ok", version=bad_version)}, request)
        for bad_digest in ("", "abc", "sha256:", "sha256:" + "A" * 64, "sha256:" + "a" * 63,
                           "md5:" + "a" * 32, 5, True, []):
            material = {"type": "chapter", "content_sha256": bad_digest, "text": "ok"}
            self._raises_code("material_content_sha_invalid", {"m1": material}, request)
        for bad_text in (5, True, None, ["ok"], "bad\x00text"):
            self._raises_code("material_text_invalid", {"m1": _mat(bad_text)}, request)

        # 正文允许正常换行/制表符；内容指纹必须按原文精确计算，去掉空白后的摘要不得冒充。
        exact_text = " 第一行\t带制表符\n第二行  \n"
        self._raises_code("material_content_sha_mismatch", {"m1": {
            "type": "chapter", "content_sha256": sha256_text(exact_text.strip()), "text": exact_text,
        }}, request)
        matched = program_inputs.prepare_program_call({"m1": {
            "type": "chapter", "content_sha256": sha256_text(exact_text), "text": exact_text,
        }}, request)
        self.assertEqual(matched.call.input["items"][0]["text"], exact_text)
        self.assertEqual(matched.binding["refs"][0]["content_sha256"], sha256_text(exact_text))

        both = {"m1": _mat("合法正文", version=3, content_sha256=sha256_text("合法正文"))}
        prepared = program_inputs.prepare_program_call(both, request)
        self.assertEqual(prepared.binding["refs"], [{
            "ref": "m1", "type": "chapter", "version": "3",
            "content_sha256": sha256_text("合法正文"),
        }])
        self.assertEqual(prepared.call.input["items"][0]["version"], "3")

    def test_request_rejects_raw_input_paths_commands_client_scope_and_extra_fields(self):
        materials = {"m1": _mat("已授权正文")}
        valid = _req(refs=["m1"], params={})
        for bad_request in ([], None, "run", 3):
            self._raises_code("request_invalid", materials, bad_request)
        for missing in ("program", "version", "purpose", "refs"):
            request = copy.deepcopy(valid)
            request.pop(missing)
            self._raises_code("request_field_missing", materials, request)
        for field, value in (
            ("input", {"items": [{"id": "m1", "text": "替换原文"}]}), ("text", "模型直塞原文"),
            ("raw_input", "原文"), ("scope", {"account": 1, "group": 2}), ("path", "C:/host/file"),
            ("command", "echo bad"), ("cmd", "whoami"), ("script", "print(1)"),
            ("arguments", {"normalization": "exact"}), ("tool", "run_program"),
            ("materials", materials), ("timeout_seconds", 1), ("remaining", []),
            ("registry", {}), ("confirm", True),
        ):
            request = copy.deepcopy(valid)
            request[field] = value
            self._raises_code("request_field_not_allowed", materials, request)
        request = copy.deepcopy(valid)
        request.pop("params")
        prepared = program_inputs.prepare_program_call(materials, request)
        self.assertEqual(prepared.call.program, FP)
        self.assertEqual(prepared.binding["params"], {"normalization": "exact"})

    def test_only_three_programs_and_strictly_registered_versions(self):
        materials = {"m1": _mat("已授权正文")}
        for program in ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare",
                        "os.system", "", "Content.Fingerprint", 1, None, ["content.fingerprint"]):
            request = _req(program=program, refs=["m1"], params={})
            self._raises_code("program_not_allowed", materials, request)
        for version in ("2.0.0", "1.0.1", "9.9.9"):
            self._raises_code("program_version_not_found", materials,
                              _req(version=version, refs=["m1"], params={}))
            self._raises_code("program_version_not_found", materials,
                              _req(program=DUP, version=version, refs=["m1"], params={}))
        for version in ("", "1.0", "1.0.0.0", "latest", None, 1, 1.0, True, ["1.0.0"]):
            self._raises_code("program_version_invalid", materials,
                              _req(version=version, refs=["m1"], params={}))
        # 不传 version 也不得回落到 registry 最新版（缺失键已在 request 形状中拒绝）。
        request = _req(refs=["m1"], params={})
        request.pop("version")
        self._raises_code("request_field_missing", materials, request)
        for program in (FP, DUP, ALIGN):
            registry = builtin_registry()
            spec = registry.resolve(program, VERSION)
            # 三个内置名都在白名单内；显式正确版本可解析到对应 spec。
            if program == ALIGN:
                materials_for = {"m1": _mat("甲文"), "m2": _mat("乙文")}
                valid = program_inputs.prepare_program_call(
                    materials_for, _req(program=ALIGN, refs=["m1", "m2"], params={}))
            else:
                valid = program_inputs.prepare_program_call(
                    materials, _req(program=program, refs=["m1"], params={}))
            self.assertEqual(valid.call.program, spec.name)
            self.assertEqual(valid.call.version, spec.version)

    def test_refs_must_be_visible_deduplicated_and_within_program_and_runtime_limits(self):
        materials = {"m1": _mat("一"), "m2": _mat("二"), "m3": _mat("三")}
        for bad_refs in ("m1", {"m1"}, None, 5, {"m1": True}):
            request = _req(refs=["m1"], params={})
            request["refs"] = bad_refs
            self._raises_code("refs_invalid", materials, request)
        self._raises_code("duplicate_refs", materials, _req(refs=["m1", "m2", "m1"], params={}))
        self._raises_code("ref_not_visible", materials, _req(refs=["m1", "ghost"], params={}))
        for bad_ref in (1, "", " ", " m1", "m1 ", "m1\x00", "r" * 81, None, ["m1"], {}):
            request = _req(refs=["m1"], params={})
            request["refs"] = [bad_ref]
            self._raises_code("ref_invalid", materials, request)
        for program in (FP, DUP, ALIGN):
            self._raises_code("refs_count_invalid", materials, _req(program=program, refs=[], params={}))
        self._raises_code("refs_count_invalid", materials, _req(program=ALIGN, refs=["m1"], params={}))
        self._raises_code("refs_count_invalid", materials, _req(program=ALIGN, refs=["m1", "m2", "m3"], params={}))
        # tuple 可作为只读序列输入，输出仍是规范 tuple/list。
        prepared = program_inputs.prepare_program_call(materials, {
            "program": FP, "version": VERSION, "purpose": "顺序核对", "refs": ("m3", "m1"), "params": {},
        })
        self.assertEqual(prepared.call.input_refs, ("m3", "m1"))
        self.assertEqual([item["id"] for item in prepared.call.input["items"]], ["m3", "m1"])

        many = {f"r{index:02d}": _mat(f"正文{index}") for index in range(51)}
        keys = [f"r{index:02d}" for index in range(51)]
        for program in (FP, DUP):
            self._raises_code("too_many_refs", many, _req(program=program, refs=keys, params={}))
            allowed = program_inputs.prepare_program_call(
                many, _req(program=program, refs=keys[:50], params={}))
            self.assertEqual(len(allowed.call.input_refs), 50)
            self.assertEqual(len(allowed.call.input["items"]), 50)
            self.assertEqual(allowed.binding["refs"][-1]["ref"], "r49")
            self.assertLessEqual(len(canonical_json(allowed.public_args).encode("utf-8")), 4096)

    # ---------------------------------------------------------------- 参数/正文/总量上限

    def test_params_are_per_program_whitelisted_typed_and_bounded(self):
        materials = {"m1": _mat("一"), "m2": _mat("二")}
        for good in ("exact", "trim", "collapse_whitespace", "nfkc_collapse"):
            prepared = program_inputs.prepare_program_call(materials, _req(params={"normalization": good}))
            self.assertEqual(prepared.binding["params"], {"normalization": good})
            self.assertEqual(prepared.call.input["normalization"], good)
        for bad in ("EXACT", "bogus", 1, True, None, ["exact"]):
            self._raises_code("param_invalid", materials, _req(params={"normalization": bad}))
        for unknown in ({"items": []}, {"text": "原文"}, {"scope": {}}, {"input": {}},
                        {"path": "C:/x"}, {"command": "echo"}, {"max_input_bytes": 999999}):
            self._raises_code("param_not_allowed", materials, _req(params=unknown))

        for threshold, expected in ((0, 0.0), (0.0, 0.0), (1, 1.0), (1.0, 1.0), (0.5, 0.5)):
            prepared = program_inputs.prepare_program_call(
                materials, _req(program=DUP, params={"similarity_threshold": threshold, "max_pairs": 1}))
            self.assertEqual(prepared.binding["params"], {"similarity_threshold": expected, "max_pairs": 1})
            self.assertIs(type(prepared.binding["params"]["similarity_threshold"]), float)
        for bad in (-0.01, 1.01, -1, 2, True, False, "0.5", None, float("nan"), float("inf"),
                    float("-inf"), [0.5], {"v": 0.5}):
            self._raises_code("param_invalid", materials,
                              _req(program=DUP, params={"similarity_threshold": bad}))
        for bad in (0, 51, -1, 1.0, True, "20", None, [20]):
            self._raises_code("param_invalid", materials, _req(program=DUP, params={"max_pairs": bad}))
        self._raises_code("param_not_allowed", materials, _req(program=DUP, params={"threshold": 0.5}))
        for max_pairs in (1, 50):
            prepared = program_inputs.prepare_program_call(
                materials, _req(program=DUP, params={"max_pairs": max_pairs}))
            self.assertEqual(prepared.binding["params"]["max_pairs"], max_pairs)

        for unit, ignore in (("line", True), ("line", False), ("paragraph", True), ("paragraph", False)):
            prepared = program_inputs.prepare_program_call(
                materials, _req(program=ALIGN, params={"unit": unit, "ignore_whitespace": ignore}))
            self.assertEqual(prepared.binding["params"], {"unit": unit, "ignore_whitespace": ignore})
        for bad in ("sentence", "LINE", "", 1, True, None):
            self._raises_code("param_invalid", materials, _req(program=ALIGN, params={"unit": bad}))
        for bad in (1, 0, "true", "false", None, [], {}):
            self._raises_code("param_invalid", materials,
                              _req(program=ALIGN, params={"ignore_whitespace": bad}))
        for unknown in ({"left": "模型直塞"}, {"right": "x"}, {"text": "x"}, {"scope": {}}, {"items": []}):
            self._raises_code("param_not_allowed", materials, _req(program=ALIGN, params=unknown))

        for bad_params in ([], "normalization=exact", 5, True, {1: "exact"}, {("a",): "b"}):
            self._raises_code("params_invalid", materials, _req(params=bad_params))
        request = _req(params={})
        request["params"] = None
        self.assertEqual(program_inputs.prepare_program_call(materials, request).binding["params"],
                         {"normalization": "exact"})

    def test_text_lengths_canonical_input_bytes_and_schema_are_bounded(self):
        too_long = "x" * 20001
        self._raises_code("material_text_too_long", {"m1": _mat(too_long)},
                          _req(refs=["m1"], params={}))
        at_max = program_inputs.prepare_program_call({"m1": _mat("x" * 20000)},
                                                      _req(refs=["m1"], params={}))
        self.assertEqual(len(at_max.call.input["items"][0]["text"]), 20000)

        accepts_6000 = program_inputs.prepare_program_call(
            {"m1": _mat("y" * 6000)}, _req(program=DUP, refs=["m1"], params={}))
        self.assertEqual(len(accepts_6000.call.input["items"][0]["text"]), 6000)
        self._raises_code("material_text_too_long", {"m1": _mat("y" * 6001)},
                          _req(program=DUP, refs=["m1"], params={}))
        self._raises_code("material_text_invalid", {"m1": _mat("")},
                          _req(program=DUP, refs=["m1"], params={}))

        accepts_60000 = program_inputs.prepare_program_call(
            {"m1": _mat("z" * 60000), "m2": _mat("w" * 60000)},
            _req(program=ALIGN, refs=["m1", "m2"], params={}))
        self.assertEqual(len(accepts_60000.call.input["left"]), 60000)
        self._raises_code("material_text_too_long",
                          {"m1": _mat("z" * 60001), "m2": _mat("w")},
                          _req(program=ALIGN, refs=["m1", "m2"], params={}))
        self._raises_code("material_text_invalid", {"m1": _mat(""), "m2": _mat("w")},
                          _req(program=ALIGN, refs=["m1", "m2"], params={}))

        # 单字段未超限，但 canonical_json(input) 的 UTF-8 字节超过 registry spec.max_input_bytes。
        huge = {"m1": _mat("汉" * 60000), "m2": _mat("汉" * 60000)}
        self._raises_code("input_too_large", huge, _req(program=ALIGN, refs=["m1", "m2"], params={}))
        for program, materials, refs in (
            (FP, {"m1": _mat("a" * 20000), "m2": _mat("b" * 20000), "m3": _mat("c" * 20000),
                  "m4": _mat("d" * 20000), "m5": _mat("e" * 20000), "m6": _mat("f" * 20000),
                  "m7": _mat("g" * 20000), "m8": _mat("h" * 20000), "m9": _mat("i" * 20000),
                  "m10": _mat("j" * 20000), "m11": _mat("k" * 20000), "m12": _mat("l" * 20000),
                  "m13": _mat("m" * 20000), "m14": _mat("n" * 20000)},
             [f"m{i}" for i in range(1, 15)]),
        ):
            self._raises_code("input_too_large", materials, _req(program=program, refs=refs, params={}))

    # ---------------------------------------------------------------- 无副作用与公开摘要

    def test_public_args_binding_and_op_key_never_contain_text_even_at_max_refs(self):
        marker = "SENSITIVE_MATERIAL_BODY_MARKER_271828"
        materials = {}
        refs = []
        for index in range(50):
            ref = f"ref-{index:02d}-" + "r" * 50
            refs.append(ref)
            materials[ref] = {"type": "chapter", "version": index,
                              "text": marker + f"-{index}"}
        prepared = program_inputs.prepare_program_call(materials, _req(refs=refs, params={}))
        self.assertEqual(len(prepared.binding["refs"]), 50)
        self.assertEqual(prepared.public_args["ref_count"], 50)
        self.assertEqual(len(canonical_json(prepared.binding["refs"]).encode("utf-8")) > 4096, True)
        self.assertLessEqual(len(canonical_json(prepared.public_args).encode("utf-8")), 4096,
                             "public_args 不携带逐引用大列表，仍满足回执默认上限")
        serialized = json.dumps({
            "op_key": prepared.op_key, "public_args": prepared.public_args, "binding": prepared.binding,
        }, ensure_ascii=False)
        self.assertNotIn(marker, serialized)
        self.assertNotIn("SENSITIVE_MATERIAL_BODY", serialized)
        self.assertNotIn("text", _all_keys(prepared.binding))
        self.assertNotIn("text", _all_keys(prepared.public_args))
        self.assertNotIn(marker, prepared.op_key)
        for item in prepared.call.input["items"]:
            self.assertTrue(item["text"].startswith(marker))
        self.assertEqual(prepared.binding["input_sha256"], input_digest(prepared.call.input))

    def test_output_is_accepted_by_program_receipt_store_start_without_adaptation(self):
        materials = {f"m{index}": {"type": "chapter", "version": index, "text": f"兼容正文-{index}"}
                     for index in range(1, 6)}
        request = _req(refs=[f"m{index}" for index in range(1, 6)], params={"normalization": "trim"})
        prepared = program_inputs.prepare_program_call(materials, request)
        self.assertLessEqual(len(prepared.op_key), 128)
        self.assertLessEqual(len(prepared.public_args["params"]), 20)
        bucket = hashlib.sha256(b"wxbot-test/program-inputs/compat").hexdigest()
        with tempfile.TemporaryDirectory(prefix="wxbot-program-inputs-") as folder:
            store = program_ledger.ProgramReceiptStore(Path(folder) / "world.db")
            started = store.start(
                bucket, "job-inputs-compat", prepared.op_key,
                program=prepared.call.program, version=prepared.call.version,
                input_sha256=prepared.binding["input_sha256"], public_args=prepared.public_args,
                input_refs=prepared.call.input_refs, purpose=prepared.call.purpose,
            )
            self.assertTrue(started["acquired"])
            self.assertEqual(started["state"], "started")
            self.assertEqual(started["attempt"], 1)
            self.assertEqual(started["op_key"], prepared.op_key)
            self.assertEqual(started["fingerprint"], program_ledger.receipt_fingerprint(
                prepared.call.program, prepared.call.version, prepared.binding["input_sha256"]))
            self.assertEqual(started["program"], prepared.call.program)
            self.assertEqual(started["program_version"], prepared.call.version)
            self.assertEqual(started["protocol_version"], prepared.binding["protocol_version"])
            self.assertEqual(started["input_sha256"], prepared.binding["input_sha256"])
            self.assertEqual(started["public_args"], prepared.public_args)
            self.assertEqual(started["input_refs"], list(prepared.call.input_refs))
            self.assertEqual(started["purpose"], prepared.call.purpose)
            record = {key: value for key, value in started.items() if key != "acquired"}
            self.assertEqual(store.get(bucket, "job-inputs-compat", prepared.op_key), record)
            self.assertEqual(store.records(bucket, "job-inputs-compat"), [record])

    def test_conversion_is_pure_and_returns_fresh_independent_structures(self):
        materials = {
            "m1": {"type": "chapter", "version": 1, "text": "合成纯函数测试一"},
            "m2": {"type": "message", "content_sha256": sha256_text("合成纯函数测试二"), "text": "合成纯函数测试二"},
        }
        request = _req(refs=["m2", "m1"], params={"normalization": "nfkc_collapse"})
        snapshot = (copy.deepcopy(materials), copy.deepcopy(request))
        first = program_inputs.prepare_program_call(materials, request)
        second = program_inputs.prepare_program_call(materials, request)
        self.assertEqual(materials, snapshot[0])
        self.assertEqual(request, snapshot[1])
        self.assertEqual(first.call.input, second.call.input)
        self.assertIsNot(first.call.input, second.call.input)
        self.assertIsNot(first.call.input["items"], second.call.input["items"])
        self.assertEqual(first.op_key, second.op_key)
        self.assertEqual(first.binding, second.binding)
        self.assertIsNot(first.binding, second.binding)
        self.assertIsNot(first.public_args, second.public_args)
        # 修改第一次返回的嵌套结构不会污染材料、请求或第二次返回值。
        first.call.input["items"][0]["text"] = "被调用端改写"
        first.binding["refs"][0]["ref"] = "tampered"
        self.assertEqual(materials, snapshot[0])
        self.assertEqual(request, snapshot[1])
        self.assertEqual(second.call.input["items"][0]["text"], "合成纯函数测试二")
        self.assertEqual(second.binding["refs"][0]["ref"], "m2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
