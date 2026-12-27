"""R5 run_curator 人工治理入口最小接线：临时库、临时配置、替身工厂，不运行真实 CLI。"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

# 只导入被测工具；模块导入不读配置、不连库、不构造模型客户端。
import run_curator as cli  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.curator import manifest  # noqa: E402
from wxbot_studio.ontology import scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

TS = "2026-12-21T00:00:00Z"
NOW_MS = 1797811200000
DAY_MS = 24 * 3600 * 1000


class _FakeLLM:
    """合成模型替身：记录每次调用，只回 done JSON，不访问网络。"""

    def __init__(self):
        self.calls = []

    def __call__(self, messages):
        self.calls.append(messages)
        return {"content": json.dumps({"done": True, "summary": "合成完成"}, ensure_ascii=False),
                "usage": {"total_tokens": 11}}


def _result():
    return SimpleNamespace(
        run_id="cur-synthetic", status="completed", reason="", steps=[],
        proposal_ids=[], summary="合成完成", usage={"total_tokens": 11},
    )


class RunCuratorScopeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-run-curator-scope-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    # ------------------------------------------------------------ 仅临时合成库

    def _account(self, conn, key, *, enabled=1):
        cur = conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)",
            ("acct-" + key, TS),
        )
        scope_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (scope_id, "acct-" + key, "wxid_bot_" + key, "账号" + key, int(enabled), TS, TS),
        )
        return scope_id

    def _group(self, conn, key, *, enabled=1):
        cur = conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)",
            ("group-" + key, TS),
        )
        scope_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (scope_id, "room-" + key + "@chatroom", "合成群" + key, int(enabled), TS, TS),
        )
        return scope_id

    def _world(self, *, accounts=None, bindings=(), groups=None):
        """在独立临时路径建立 world；返回 id 映射后立即关闭夹具连接。"""
        accounts = accounts if accounts is not None else {"a": 1, "b": 1, "c": 1}
        groups = groups if groups is not None else {"room": 1, "other": 1}
        conn = db.connect(self.root / "world.db")
        try:
            schema_world.init(conn)
            gid = schema_world.ensure_global_scope(conn)
            account_ids = {key: self._account(conn, key, enabled=enabled)
                           for key, enabled in accounts.items()}
            group_ids = {key: self._group(conn, key, enabled=enabled)
                         for key, enabled in groups.items()}
            for item in bindings:
                account_key, group_key, state = item
                conn.execute(
                    "INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at) "
                    "VALUES(?,?,?,?)",
                    (account_ids[account_key], group_ids[group_key], state, TS),
                )
            return SimpleNamespace(gid=gid, accounts=account_ids, groups=group_ids)
        finally:
            conn.close()

    def _index(self, path):
        conn = db.connect(path)
        try:
            schema_index.init(conn)
            conn.execute(
                "UPDATE index_meta SET value=? WHERE key='last_full_rebuild_at'",
                ("synthetic-sentinel",),
            )
        finally:
            conn.close()
        return Path(path)

    def _config(self, world_path=None, index_path=None):
        world_path = self.root / "world.db" if world_path is None else Path(world_path)
        index_path = (self.root / "index.db" if index_path is None else Path(index_path))
        raw = {
            "paths": {"world_db": str(world_path), "index_db": str(index_path)},
            "llm": {
                "providers": [{"provider": "synthetic", "name": "synthetic",
                               "model_id": "fake-curator-model"}],
                "failover_order": ["synthetic"],
            },
            "curator": {"max_steps": 4, "max_tokens": 5000, "timeout_seconds": 30,
                        "allow_auto_approve": False},
        }
        return Config(raw=raw, base_dir=self.root)

    def _invoke(self, argv, cfg):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    @contextmanager
    def _recording_connects(self):
        """记录实际连接与 read-only 入参，始终调用原 connect。退出后供断言已关闭。"""
        original = db.connect
        opened = []

        def record(path, *args, **kwargs):
            conn = original(path, *args, **kwargs)
            opened.append(SimpleNamespace(
                path=Path(path).resolve(), conn=conn,
                readonly=kwargs.get("readonly") is True, kwargs=dict(kwargs),
            ))
            return conn

        with patch.object(cli.dbmod, "connect", side_effect=record):
            yield opened

    def _assert_closed(self, opened):
        for item in opened:
            with self.subTest(path=str(item.path)):
                with self.assertRaises(sqlite3.ProgrammingError):
                    item.conn.execute("SELECT 1")

    # ------------------------------------------------------------ 成功路径与参数

    def test_unique_binding_selects_authorized_account_and_passes_readonly_index(self):
        # a 是最早启用账号但只绑定了 other；目标群唯一当前有效账号是 b。
        env = self._world(bindings=[("a", "other", "active"), ("b", "room", "active"),
                                   ("c", "room", "inactive")])
        index_path = self._index(self.root / "index.db")
        cfg = self._config(index_path=index_path)
        fake_llm = _FakeLLM()
        events = []
        real_authorize = manifest.authorize

        def tracked_authorize(*args, **kwargs):
            events.append("authorize")
            return real_authorize(*args, **kwargs)

        def fake_run(conn, **kwargs):
            events.append("run")
            index = kwargs.get("index")
            self.assertIsInstance(index, sqlite3.Connection)
            self.assertEqual(index.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                index.execute("CREATE TABLE must_not_be_created(x TEXT)")
            return _result()

        opened = []
        original_connect = db.connect

        def record(path, *args, **kwargs):
            conn = original_connect(path, *args, **kwargs)
            opened.append(SimpleNamespace(
                path=Path(path).resolve(), conn=conn,
                readonly=kwargs.get("readonly") is True, kwargs=dict(kwargs),
            ))
            return conn

        with (
            patch.object(cli, "load_config", return_value=cfg) as loader,
            patch.object(manifest, "authorize", side_effect=tracked_authorize),
            patch.object(cli.agent, "make_llm_from_config", side_effect=lambda _cfg: (events.append("factory"), fake_llm)[1]) as factory,
            patch.object(cli.agent, "run", side_effect=fake_run) as run,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
            patch.object(cli.dbmod, "connect", side_effect=record),
        ):
            rc, out, err = self._invoke([
                "--group", str(env.groups["room"]), "--days", "2",
                "--max-steps", "3", "--task", "核对群规",
            ], cfg)

        self.assertEqual(rc, 0, (out, err))
        loader.assert_called_once_with(None)
        factory.assert_called_once_with(cfg)
        self.assertEqual(run.call_count, 1)
        args, kwargs = run.call_args
        self.assertEqual(len(args), 1)
        self.assertEqual(kwargs["scope_set"], scope_policy.resolve_scope_set(
            env.gid, env.accounts["b"], env.groups["room"]))
        self.assertEqual(kwargs["scope_set"].account_scope_id, env.accounts["b"])
        self.assertEqual(kwargs["group_scope_id"], env.groups["room"])
        self.assertEqual(kwargs["trigger"], "manual")
        self.assertEqual(kwargs["time_range"], (NOW_MS - 2 * DAY_MS, NOW_MS))
        self.assertIs(kwargs["llm"], fake_llm)
        self.assertEqual(kwargs["config"].max_steps, 3)
        self.assertEqual(kwargs["task_description"], "核对群规")
        self.assertIn("index", kwargs)
        self.assertIsInstance(kwargs["index"], sqlite3.Connection)
        self.assertEqual(events[-2:], ["factory", "run"])
        self.assertGreaterEqual(events.count("authorize"), 1)
        self.assertTrue(all(item == "authorize" for item in events[:-2]), events)

        readonly_calls = [item for item in opened if item.path == index_path.resolve()]
        self.assertEqual(len(readonly_calls), 1, opened)
        self.assertIs(readonly_calls[0].conn, kwargs["index"])
        self.assertTrue(readonly_calls[0].readonly, readonly_calls[0].kwargs)
        world_calls = [item for item in opened if item.path == (self.root / "world.db").resolve()]
        self.assertEqual(len(world_calls), 1, opened)
        self.assertFalse(world_calls[0].readonly)
        self._assert_closed(opened)

    def test_multiple_bindings_require_explicit_account_scope_id(self):
        env = self._world(bindings=[("a", "room", "active"), ("b", "room", "active")])
        index_path = self._index(self.root / "index.db")
        cfg = self._config(index_path=index_path)

        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config") as factory,
            patch.object(cli.agent, "run") as run,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
        ):
            rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
        self.assertEqual(rc, 2, (out, err))
        self.assertIn("--account", err)
        self.assertIn("多个", err)
        factory.assert_not_called()
        run.assert_not_called()

        for key in ("a", "b"):
            with self.subTest(explicit=key):
                fake_llm = _FakeLLM()
                with (
                    patch.object(cli, "load_config", return_value=cfg),
                    patch.object(cli.agent, "make_llm_from_config", return_value=fake_llm) as factory,
                    patch.object(cli.agent, "run", return_value=_result()) as run,
                    patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
                ):
                    rc, out, err = self._invoke([
                        "--group", str(env.groups["room"]),
                        "--account", str(env.accounts[key]),
                    ], cfg)
                self.assertEqual(rc, 0, (out, err))
                factory.assert_called_once_with(cfg)
                self.assertEqual(run.call_count, 1)
                kwargs = run.call_args.kwargs
                self.assertEqual(kwargs["scope_set"], scope_policy.resolve_scope_set(
                    env.gid, env.accounts[key], env.groups["room"]))
                self.assertIsInstance(kwargs["index"], sqlite3.Connection)

    # ------------------------------------------------------------ 未授权/错配零调用

    def test_unavailable_or_mismatched_authorization_rejects_before_model_client(self):
        cases = {
            "no_link": dict(bindings=[], argv_extra=[]),
            "inactive_link": dict(bindings=[("a", "room", "inactive")], argv_extra=[]),
            "disabled_account": dict(accounts={"a": 0, "b": 1, "c": 1},
                                     bindings=[("a", "room", "active")], argv_extra=[]),
            "disabled_group": dict(groups={"room": 0, "other": 1},
                                   bindings=[("a", "room", "active")], argv_extra=[]),
            "wrong_group_account": dict(bindings=[("a", "room", "active"),
                                                   ("c", "other", "active")],
                                        argv_extra=["--account", "@c"]),
            "inactive_explicit": dict(bindings=[("a", "room", "active"),
                                                ("c", "room", "inactive")],
                                      argv_extra=["--account", "@c"]),
            "unbound_explicit": dict(bindings=[("a", "room", "active")],
                                     argv_extra=["--account", "@c"]),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                case_dir = self.root / name
                case_dir.mkdir()
                self.root = case_dir
                # _world/_config 默认落在当前子目录；每个用例独立临时库。
                env = self._world(accounts=case.get("accounts"), groups=case.get("groups"),
                                  bindings=case["bindings"])
                missing_index = case_dir / "absent-dir" / "index.db"
                cfg = self._config(index_path=missing_index)
                argv = ["--group", str(env.groups["room"])]
                for extra in case["argv_extra"]:
                    argv.append(str(env.accounts[extra[1:]]) if extra.startswith("@") else extra)
                with (
                    patch.object(cli, "load_config", return_value=cfg),
                    patch.object(cli.agent, "make_llm_from_config") as factory,
                    patch.object(cli.agent, "run") as run,
                    patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
                ):
                    rc, out, err = self._invoke(argv, cfg)
                self.assertEqual(rc, 2, (name, out, err))
                self.assertIn("授权", err)
                factory.assert_not_called()
                run.assert_not_called()
                self.assertFalse(missing_index.exists(), name)
                self.assertFalse(missing_index.parent.exists(), name)
        # 还原临时根，便于 addCleanup 清理（self.root 仍在其下）。
        self.root = Path(self._tmp.name).resolve()

    def test_non_scope_account_argument_is_rejected_without_model_call(self):
        env = self._world(bindings=[("a", "room", "active")])
        cfg = self._config(index_path=self.root / "missing-index.db")
        for bad in ("0", "-1", "abc", "1.5", "9999999999999999999999999999"):
            with self.subTest(account=bad):
                with (
                    patch.object(cli, "load_config", return_value=cfg),
                    patch.object(cli.agent, "make_llm_from_config") as factory,
                    patch.object(cli.agent, "run") as run,
                ):
                    rc, out, err = self._invoke([
                        "--group", str(env.groups["room"]), "--account", bad,
                    ], cfg)
                self.assertEqual(rc, 2, (bad, out, err))
                self.assertIn("--account", err)
                factory.assert_not_called()
                run.assert_not_called()

    def test_manifest_authorize_recheck_failure_blocks_model_client_and_index(self):
        env = self._world(bindings=[("a", "room", "active")])
        missing_index = self.root / "missing-index.db"
        cfg = self._config(index_path=missing_index)
        real_authorize = manifest.authorize
        calls = []

        def authorize_then_fail_recheck(conn, account, group):
            calls.append((account, group))
            if len(calls) >= 2:
                raise manifest.Problem("合成复核失效", 403)
            return real_authorize(conn, account, group)

        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(manifest, "authorize", side_effect=authorize_then_fail_recheck) as authorize,
            patch.object(cli.agent, "make_llm_from_config") as factory,
            patch.object(cli.agent, "run") as run,
        ):
            rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
        self.assertEqual(rc, 2, (out, err))
        self.assertIn("授权", err)
        self.assertGreaterEqual(authorize.call_count, 2)
        factory.assert_not_called()
        run.assert_not_called()
        self.assertFalse(missing_index.exists())

    # ------------------------------------------------------------ 索引缺失/无效明确降级

    def test_missing_corrupt_or_wrong_schema_index_degrades_without_create_or_mutation(self):
        def prepare_missing(case_dir):
            return case_dir / "new-parent" / "index.db"

        def prepare_corrupt(case_dir):
            path = case_dir / "index.db"
            path.write_bytes(b"this is not a sqlite database for synthetic index")
            return path

        def prepare_wrong_schema(case_dir):
            path = case_dir / "index.db"
            conn = db.connect(path)
            try:
                conn.execute("CREATE TABLE unrelated(value TEXT)")
            finally:
                conn.close()
            return path

        def prepare_directory(case_dir):
            path = case_dir / "index.db"
            path.mkdir()
            return path

        for name, prepare in (("missing", prepare_missing), ("corrupt", prepare_corrupt),
                              ("wrong_schema", prepare_wrong_schema), ("directory", prepare_directory)):
            with self.subTest(case=name):
                case_dir = self.root / name
                case_dir.mkdir()
                self.root = case_dir
                env = self._world(bindings=[("a", "room", "active")])
                index_path = prepare(case_dir)
                before_bytes = index_path.read_bytes() if index_path.is_file() else None
                before_names = None
                if name == "wrong_schema":
                    conn = sqlite3.connect(index_path)
                    try:
                        before_names = {r[0] for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")}
                    finally:
                        conn.close()
                cfg = self._config(index_path=index_path)
                factory_model = _FakeLLM()
                opened = []
                original = db.connect

                def record(path, *args, **kwargs):
                    conn = original(path, *args, **kwargs)
                    opened.append(SimpleNamespace(path=Path(path).resolve(), conn=conn,
                                                  readonly=kwargs.get("readonly") is True))
                    return conn

                with (
                    patch.object(cli, "load_config", return_value=cfg),
                    patch.object(cli.agent, "make_llm_from_config", return_value=factory_model) as factory,
                    patch.object(cli.agent, "run", return_value=_result()) as run,
                    patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
                    patch.object(cli.dbmod, "connect", side_effect=record),
                ):
                    rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
                self.assertEqual(rc, 0, (name, out, err))
                factory.assert_called_once_with(cfg)
                self.assertEqual(run.call_count, 1)
                self.assertIn("index", run.call_args.kwargs)
                self.assertIsNone(run.call_args.kwargs["index"], name)
                self.assertIn("降级", err, name)
                self.assertIn("重组", err, name)
                if name == "missing":
                    self.assertFalse(index_path.exists())
                    self.assertFalse(index_path.parent.exists())
                elif name == "directory":
                    self.assertTrue(index_path.is_dir())
                    self.assertEqual(list(index_path.iterdir()), [])
                else:
                    self.assertEqual(index_path.read_bytes(), before_bytes)
                if before_names is not None:
                    conn = sqlite3.connect(index_path)
                    try:
                        after_names = {r[0] for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")}
                    finally:
                        conn.close()
                    self.assertEqual(after_names, before_names)
                self.assertEqual(list(index_path.parent.glob("index.db-*")), [])
                self._assert_closed(opened)
        self.root = Path(self._tmp.name).resolve()

    def test_world_db_is_never_used_as_the_reorg_index(self):
        env = self._world(bindings=[("a", "room", "active")])
        world_path = self.root / "world.db"
        cfg = self._config(index_path=world_path)
        opened = []
        original = db.connect

        def record(path, *args, **kwargs):
            conn = original(path, *args, **kwargs)
            opened.append(SimpleNamespace(path=Path(path).resolve(), conn=conn,
                                          readonly=kwargs.get("readonly") is True))
            return conn

        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config", return_value=_FakeLLM()) as factory,
            patch.object(cli.agent, "run", return_value=_result()) as run,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
            patch.object(cli.dbmod, "connect", side_effect=record),
        ):
            rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
        self.assertEqual(rc, 0, (out, err))
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(run.call_count, 1)
        self.assertIn("index", run.call_args.kwargs)
        self.assertIsNone(run.call_args.kwargs["index"])
        self.assertIn("world.db", err)
        self.assertFalse(any(item.path == world_path.resolve() and item.readonly for item in opened), opened)
        self._assert_closed(opened)

    # ------------------------------------------------------------ 真实 agent.run + 合成假模型

    def test_real_agent_run_exposes_reorg_only_when_index_is_valid_and_readonly(self):
        env = self._world(bindings=[("a", "room", "active")])
        index_path = self._index(self.root / "index.db")
        cfg = self._config(index_path=index_path)
        fake_llm = _FakeLLM()
        opened = []
        original = db.connect

        def record(path, *args, **kwargs):
            conn = original(path, *args, **kwargs)
            opened.append(SimpleNamespace(path=Path(path).resolve(), conn=conn,
                                          readonly=kwargs.get("readonly") is True))
            return conn

        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config", return_value=fake_llm) as factory,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
            patch.object(cli.dbmod, "connect", side_effect=record),
        ):
            rc, out, err = self._invoke(["--group", str(env.groups["room"]), "--days", "2"], cfg)
        self.assertEqual(rc, 0, (out, err))
        factory.assert_called_once_with(cfg)
        self.assertEqual(len(fake_llm.calls), 1)
        system = fake_llm.calls[0][0]["content"]
        self.assertIn("propose_reorganization", system)
        self.assertIn("read_messages", system)
        self.assertIn("run_program", system)
        self.assertNotIn("降级", err)
        index_calls = [item for item in opened if item.path == index_path.resolve()]
        self.assertGreaterEqual(len(index_calls), 1)
        self.assertTrue(index_calls[0].readonly)
        self._assert_closed(opened)
        check = db.connect(self.root / "world.db", readonly=True)
        try:
            runs = check.execute("SELECT status FROM curator_runs").fetchall()
        finally:
            check.close()
        self.assertEqual([row[0] for row in runs], ["completed"])

    def test_real_agent_run_with_missing_or_corrupt_index_degrades_other_tools_but_keeps_reorg_hidden(self):
        for name in ("missing", "corrupt"):
            with self.subTest(case=name):
                case_dir = self.root / name
                case_dir.mkdir()
                self.root = case_dir
                env = self._world(bindings=[("a", "room", "active")])
                index_path = case_dir / "index.db"
                if name == "corrupt":
                    index_path.write_bytes(b"not a valid index: synthetic")
                before = index_path.read_bytes() if index_path.exists() else None
                cfg = self._config(index_path=index_path)
                fake_llm = _FakeLLM()
                with (
                    patch.object(cli, "load_config", return_value=cfg),
                    patch.object(cli.agent, "make_llm_from_config", return_value=fake_llm) as factory,
                    patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
                ):
                    rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
                self.assertEqual(rc, 0, (name, out, err))
                factory.assert_called_once_with(cfg)
                self.assertEqual(len(fake_llm.calls), 1)
                system = fake_llm.calls[0][0]["content"]
                self.assertNotIn("propose_reorganization", system)
                self.assertIn("read_messages", system)
                self.assertIn("run_program", system)
                self.assertIn("降级", err)
                self.assertIn("重组", err)
                if name == "missing":
                    self.assertFalse(index_path.exists())
                else:
                    self.assertEqual(index_path.read_bytes(), before)
        self.root = Path(self._tmp.name).resolve()

    # ------------------------------------------------------------ 退出关闭与其他入口约束

    def test_world_and_index_connections_close_on_success_and_agent_error(self):
        env = self._world(bindings=[("a", "room", "active")])
        index_path = self._index(self.root / "index.db")
        cfg = self._config(index_path=index_path)
        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config", return_value=_FakeLLM()) as factory,
            patch.object(cli.agent, "run", return_value=_result()) as run,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
        ):
            with self._recording_connects() as opened:
                rc, out, err = self._invoke(["--group", str(env.groups["room"])], cfg)
        self.assertEqual(rc, 0, (out, err))
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(run.call_count, 1)
        self.assertTrue(any(item.path == index_path.resolve() and item.readonly for item in opened))
        self._assert_closed(opened)

        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config", return_value=_FakeLLM()),
            patch.object(cli.agent, "run", side_effect=RuntimeError("synthetic agent crash")),
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
        ):
            with self._recording_connects() as opened:
                with self.assertRaisesRegex(RuntimeError, "synthetic agent crash"):
                    self._invoke(["--group", str(env.groups["room"])], cfg)
        self.assertTrue(any(item.path == index_path.resolve() and item.readonly for item in opened))
        self._assert_closed(opened)

    def test_list_groups_never_calls_model_factory_or_opens_index(self):
        env = self._world(bindings=[("a", "room", "active")])
        index_path = self._index(self.root / "index.db")
        cfg = self._config(index_path=index_path)
        with (
            patch.object(cli, "load_config", return_value=cfg),
            patch.object(cli.agent, "make_llm_from_config") as factory,
            patch.object(cli.agent, "run") as run,
            patch.object(cli.jobs, "current_ms", return_value=NOW_MS),
        ):
            with self._recording_connects() as opened:
                rc, out, err = self._invoke(["--list-groups"], cfg)
        self.assertEqual(rc, 0, (out, err))
        self.assertIn(str(env.groups["room"]), out)
        self.assertIn("合成群room", out)
        factory.assert_not_called()
        run.assert_not_called()
        self.assertEqual([item.path for item in opened], [(self.root / "world.db").resolve()])
        self._assert_closed(opened)

    def test_self_description_documents_authorization_readonly_index_degradation_and_no_auto_approval(self):
        text = cli.__doc__ or ""
        for needle in ("--account", "当前有效", "manifest.authorize", "只读", "重组", "降级",
                       "不提供自动审核", "不创建"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        cfg = self._config(index_path=self.root / "missing-index.db")
        with patch.object(cli, "load_config", return_value=cfg) as loader:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                cli.main(["--group", "1", "--auto-approve"])
        self.assertEqual(caught.exception.code, 2)
        loader.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
