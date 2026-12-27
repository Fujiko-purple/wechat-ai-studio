"""R8 隔离守卫：历史真实数据冒烟只能显式手工开启。

本文件只做 AST 静态校验和临时合成替身检查；不打开、不复制、不探测任何
真实 world/index/v3，也不加载本地配置。先以静态守卫锁定旧实现的危险入口，
再以合成门禁验证缺省跳过且环境变量不能代开。
"""
from __future__ import annotations

import ast
import contextlib
import functools
import importlib.util
import os
import shutil
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _scratch  # noqa: E402

# (文件, 冒烟函数, 原有业务断言数)。断言数只许增加，不许为隔离而删除或放宽。
REAL_DATA_SMOKES = {
    "tests/admin/test_security_matrix.py": {
        "test_real_database_pages_render_when_present": 3,
    },
    "tests/tools/test_w9_memes.py": {
        "test_real_database_dry_run_accounts_for_all_four_thirty_four": 5,
    },
    "tests/tools/test_w9_samplebook.py": {
        "test_real_db_copy_dry_run_then_apply_then_idempotent": 37,
    },
    "tests/tools/test_w9_sources_aliases.py": {
        "test_real_db_copy_dry_run_is_read_only": 7,
    },
    "tests/tools/test_w9_works.py": {
        "test_real_copy_dry_run_is_read_only": 4,
        "test_real_copy_idempotent_and_guarded": 11,
    },
    "tests/access/test_ingest.py": {
        "test_real_v3_readonly_smoke": 9,
    },
    "tests/migrate/test_migrate_from_v3.py": {
        "test_real_v3_dry_run_smoke": 8,
    },
}
ALL_GUARDED_FILES = [*REAL_DATA_SMOKES, "tests/core/test_config.py"]


def _module(path: str) -> ast.Module:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _call_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _call_name(node.func)
    return None


def _assert_count(node: ast.AST) -> int:
    return sum(isinstance(item, ast.Assert) for item in ast.walk(node))


class StaticIsolationContract(unittest.TestCase):
    def test_manual_gate_exists_on_scratch_helper(self):
        self.assertTrue(hasattr(_scratch, "MANUAL_REAL_DATA_SMOKE_FLAG"))
        self.assertTrue(callable(getattr(_scratch, "manual_real_data_smoke", None)))

    def test_manual_gate_never_reads_environment_or_probes_real_paths(self):
        tree = ast.parse((ROOT / "tests" / "_scratch.py").read_text(encoding="utf-8"))
        gate_nodes = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in {"_manual_real_data_smoke_requested", "manual_real_data_smoke"}
        ]
        self.assertEqual(
            {node.name for node in gate_nodes},
            {"_manual_real_data_smoke_requested", "manual_real_data_smoke"},
        )
        text = "\n".join(ast.unparse(node) for node in gate_nodes)
        for forbidden in ("environ", "getenv", "default_v3_db_path", ".is_file(", ".exists("):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)

    def test_eight_real_data_smokes_are_manual_only_and_keep_assertions(self):
        found = 0
        for path, expected in REAL_DATA_SMOKES.items():
            funcs = _functions(_module(path))
            for name, assertion_count in expected.items():
                with self.subTest(file=path, test=name):
                    self.assertIn(name, funcs)
                    func = funcs[name]
                    deco = [_call_name(item) for item in func.decorator_list]
                    self.assertEqual(
                        deco,
                        ["manual_real_data_smoke"],
                        name + " 必须且只能由显式手工隔离门控保护，不得再自动探测真实路径",
                    )
                    self.assertGreaterEqual(
                        _assert_count(func),
                        assertion_count,
                        name + " 的原业务断言不得因隔离而删除或放宽",
                    )
                found += 1
        self.assertEqual(found, 8)

    def test_no_default_v3_probe_at_import_or_decoration_time(self):
        for path in ALL_GUARDED_FILES:
            tree = _module(path)
            target_names = set(REAL_DATA_SMOKES.get(path, {}))
            target_nodes = [
                n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name in target_names
            ]
            target_calls = {
                id(item)
                for target in target_nodes
                for item in ast.walk(target)
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _call_name(node.func) == "default_v3_db_path":
                    with self.subTest(file=path, line=node.lineno):
                        self.assertIn(
                            id(node), target_calls,
                            "default_v3_db_path 只能在已手工授权的冒烟函数体内调用",
                        )
            for target in target_nodes:
                for item in ast.walk(target):
                    if not isinstance(item, ast.Call) or _call_name(item.func) not in {"is_file", "exists"}:
                        continue
                    # 路径探测可留在手工函数体（授权后才执行），不能留在装饰器表达式。
                    decorator_calls = {
                        id(inner)
                        for deco in target.decorator_list
                        for inner in ast.walk(deco)
                    }
                    with self.subTest(file=path, line=item.lineno):
                        self.assertNotIn(
                            id(item), decorator_calls,
                            "导入/装饰时不得探测真实库路径",
                        )
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for deco in node.decorator_list:
                    name = _call_name(deco)
                    with self.subTest(file=path, node=node.name, line=deco.lineno):
                        self.assertFalse(
                            (name or "").startswith("skipUnless") or (name or "").startswith("skipIf"),
                            "真实数据冒烟不得用导入时路径探测的 skipUnless/skipIf",
                        )

    def test_repo_config_test_reads_only_bundled_example(self):
        func = _functions(_module("tests/core/test_config.py"))["test_repo_config_is_clean"]
        calls = [
            node for node in ast.walk(func)
            if isinstance(node, ast.Call) and _call_name(node.func) == "load_config"
        ]
        self.assertEqual(len(calls), 1, calls)
        call = calls[0]
        keywords = {kw.arg: kw.value for kw in call.keywords}
        self.assertIn("include_local", keywords, "必须显式关闭本地覆盖")
        self.assertIsInstance(keywords["include_local"], ast.Constant)
        self.assertIs(keywords["include_local"].value, False)
        self.assertIn("base_dir", keywords, "应显式指向仓库根，只查自带示例")
        self.assertIn("ROOT", {node.id for node in ast.walk(keywords["base_dir"]) if isinstance(node, ast.Name)})

    def test_each_custom_main_counts_skipbefore_generic_exception(self):
        for path in ALL_GUARDED_FILES:
            main = _functions(_module(path)).get("main")
            with self.subTest(file=path):
                self.assertIsNotNone(main, "缺少入口 main")
                skip_before_generic = False
                for node in ast.walk(main):
                    if not isinstance(node, ast.Try):
                        continue
                    names = [_call_name(h.type) if h.type is not None else None for h in node.handlers]
                    if "SkipTest" in names and "Exception" in names:
                        skip_before_generic = names.index("SkipTest") < names.index("Exception")
                self.assertTrue(
                    skip_before_generic,
                    "自定义 main 必须在通用 Exception 前捕获 unittest.SkipTest",
                )
                inc_skip = any(
                    isinstance(node, ast.AugAssign)
                    and isinstance(node.target, ast.Name)
                    and node.target.id == "skipped"
                    and isinstance(node.op, ast.Add)
                    and isinstance(node.value, ast.Constant)
                    and node.value.value == 1
                    for node in ast.walk(main)
                )
                self.assertTrue(inc_skip, "main 必须有独立的 skipped += 1 计数")
                strings = [
                    node.value for node in ast.walk(main)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                ]
                self.assertTrue(any("skipped" in text for text in strings), "汇总必须报告 skipped")


class SyntheticManualGate(unittest.TestCase):
    """只用无害替身验证门禁语义；绝不把替身称为真实库验收。"""

    def setUp(self):
        self.calls = []
        calls = self.calls

        @_scratch.manual_real_data_smoke
        def harmless_body(*args, **kwargs):
            calls.append((args, kwargs))
            return "authorized-fixture"

        self.body = harmless_body
        self.this_file = str(Path(__file__).resolve())

    def test_default_skips_before_body_even_with_enabling_env_values(self):
        suspicious = {
            _scratch.MANUAL_REAL_DATA_SMOKE_FLAG.lstrip("-").replace("-", "_").upper(): "1",
            "WXBOT_REAL_DATA_SMOKE": "1",
            "WXBOT_ALLOW_REAL_DATA_SMOKE": "1",
            "ALLOW_REAL_DATA_SMOKE": "1",
            "RUN_REAL_DATA_TESTS": "1",
        }
        with (
            mock.patch.dict(os.environ, suspicious, clear=False),
            mock.patch.object(sys, "argv", [self.this_file]),
        ):
            with self.assertRaises(unittest.SkipTest) as caught:
                self.body()
        self.assertEqual(self.calls, [])
        self.assertIn(_scratch.MANUAL_REAL_DATA_SMOKE_FLAG, str(caught.exception))

    def test_only_exact_single_file_manual_flag_reaches_harmless_body(self):
        rejected = [
            [self.this_file],
            [self.this_file, "--unrelated"],
            [self.this_file, _scratch.MANUAL_REAL_DATA_SMOKE_FLAG, "extra"],
            [str(ROOT / "tools" / "run_all_tests.py"), _scratch.MANUAL_REAL_DATA_SMOKE_FLAG],
        ]
        for argv in rejected:
            with self.subTest(argv=argv):
                with mock.patch.object(sys, "argv", argv):
                    with self.assertRaises(unittest.SkipTest):
                        self.body()
                self.assertEqual(self.calls, [])
        with mock.patch.object(sys, "argv", [self.this_file, _scratch.MANUAL_REAL_DATA_SMOKE_FLAG]):
            self.assertEqual(self.body(), "authorized-fixture")
        self.assertEqual(len(self.calls), 1)


class _ForbiddenRealDataAccess(AssertionError):
    pass


class _RealPathFirewall:
    """默认模式试验的保险丝：命中真实数据/本地配置路径时先抛出，绝不触盘。"""

    def __init__(self):
        self.root = self._norm(ROOT)
        self.data_root = self._norm(ROOT / "data")
        self.v3_root = self._norm(ROOT.parent / "wechat-ai-bot-v3")
        self.config_root = self._norm(ROOT / "config")
        self.example_config = self._norm(ROOT / "config" / "config.example.yaml")
        self.events = []

    @staticmethod
    def _norm(path):
        if isinstance(path, int):
            return None
        try:
            raw = os.fspath(path)
        except TypeError:
            return None
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        return os.path.normcase(os.path.abspath(raw))

    @staticmethod
    def _under(path, base):
        try:
            return os.path.commonpath([path, base]) == base
        except ValueError:
            return False

    def check(self, path, operation):
        normalized = self._norm(path)
        if normalized is None:
            return
        reason = None
        if normalized == self.data_root or self._under(normalized, self.data_root):
            reason = "真实 data 路径"
        elif normalized == self.v3_root or self._under(normalized, self.v3_root):
            reason = "旧项目 v3 路径"
        elif self._under(normalized, self.config_root) and normalized != self.example_config:
            reason = "仓库本地配置（只允许自带示例 config.example.yaml）"
        if reason is not None:
            self.events.append((operation, normalized, reason))
            raise _ForbiddenRealDataAccess(
                "默认隔离模式下禁止 " + operation + " 触达" + reason + "：" + normalized
            )


@contextlib.contextmanager
def _firewall_for_default_smoke(firewall, wechat_io):
    with contextlib.ExitStack() as stack:
        for method_name in ("is_file", "exists", "open", "read_bytes", "read_text"):
            original = getattr(Path, method_name)

            @functools.wraps(original)
            def guarded(path_self, *args, _original=original, _name=method_name, **kwargs):
                firewall.check(path_self, "Path." + _name)
                return _original(path_self, *args, **kwargs)

            stack.enter_context(mock.patch.object(Path, method_name, new=guarded))

        original_connect = sqlite3.connect

        def guarded_connect(database, *args, **kwargs):
            firewall.check(database, "sqlite3.connect")
            return original_connect(database, *args, **kwargs)

        stack.enter_context(mock.patch.object(sqlite3, "connect", new=guarded_connect))

        original_copy = shutil.copy2

        def guarded_copy(src, dst, *args, **kwargs):
            firewall.check(src, "shutil.copy2.src")
            firewall.check(dst, "shutil.copy2.dst")
            return original_copy(src, dst, *args, **kwargs)

        stack.enter_context(mock.patch.object(shutil, "copy2", new=guarded_copy))

        def forbidden_default(*_args, **_kwargs):
            firewall.events.append(
                ("wechat_io.default_v3_db_path", "<resolver>", "缺省禁用时不得解析默认 v3 路径")
            )
            raise _ForbiddenRealDataAccess(
                "默认隔离模式下禁止调用 wechat_io.default_v3_db_path"
            )

        stack.enter_context(
            mock.patch.object(wechat_io, "default_v3_db_path", new=forbidden_default)
        )
        yield


class SafeDefaultDynamicGuard(unittest.TestCase):
    def test_safe_defaults_skip_guarded_smokes_and_never_read_real_paths(self):
        """用拦路保险丝导入并调用真实模块：旧式自动访问会安全失败，不会触盘。"""
        from wxbot_studio.access import wechat_io

        for index, path in enumerate(ALL_GUARDED_FILES):
            firewall = _RealPathFirewall()
            module_name = "_isolation_guard_" + str(index) + "_" + Path(path).stem
            with self.subTest(file=path):
                with (
                    mock.patch.object(sys, "argv", [str(ROOT / path)]),
                    _firewall_for_default_smoke(firewall, wechat_io),
                ):
                    spec = importlib.util.spec_from_file_location(module_name, ROOT / path)
                    self.assertIsNotNone(spec)
                    self.assertIsNotNone(spec.loader)
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[module_name] = module
                    try:
                        spec.loader.exec_module(module)
                        if path == "tests/core/test_config.py":
                            module.test_repo_config_is_clean()
                        else:
                            for name in REAL_DATA_SMOKES[path]:
                                with self.subTest(test=name):
                                    with self.assertRaises(unittest.SkipTest) as caught:
                                        getattr(module, name)()
                                    self.assertIn(
                                        _scratch.MANUAL_REAL_DATA_SMOKE_FLAG,
                                        str(caught.exception),
                                    )
                    finally:
                        sys.modules.pop(module_name, None)
                self.assertEqual(firewall.events, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
