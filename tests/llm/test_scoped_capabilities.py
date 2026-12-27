"""R7 · 账号隔离的能力观测 SQLite 存储回归；仅临时合成库和本机替身。"""
from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.llm import capabilities  # noqa: E402
from wxbot_studio.llm.capabilities import (  # noqa: E402
    DECLARED,
    FAILED,
    PROBE_VERSION,
    SUPPORTED,
    UNKNOWN,
    UNSUPPORTED,
    CapabilityBinding,
    CapabilityProber,
    CapabilityRecord,
    CapabilityStore,
    CapabilityStoreError,
    ProbeOutcome,
)
from wxbot_studio.llm.types import ProviderSpec  # noqa: E402

FIXED = "2026-12-21T01:00:00.000Z"
LATER = "2026-12-21T01:05:00.000Z"
API_KEY = "sk-synthetic-SCOPED-STORAGE-SECRET"
RAW_REPLY = "RAW_REPLY_MUST_NOT_BE_PERSISTED"


def _spec(
    base_url: str = "https://example.invalid/v1",
    *,
    name: str = "shared-service",
    model: str = "shared-model",
    timeout_s: float = 20.0,
    api_key: str = "",
    declared: dict[str, bool] | None = None,
    **more,
) -> ProviderSpec:
    return ProviderSpec(
        name=name,
        model_id=model,
        context_window=8192,
        max_output_tokens=512,
        base_url=base_url,
        timeout_s=timeout_s,
        api_key=api_key,
        declared_capabilities=declared or {},
        **more,
    )


def _record(
    spec: ProviderSpec,
    *,
    config_version: str = "1",
    observed_at: str = FIXED,
    status: str = SUPPORTED,
    feature: str = "streaming",
    reason: str = "stream_completed_with_content",
) -> CapabilityRecord:
    binding = CapabilityBinding.from_spec(spec, config_version=config_version)
    return CapabilityRecord(
        service=binding.service,
        model_id=binding.model_id,
        base_url=binding.base_url,
        config_version=binding.config_version,
        config_fingerprint=binding.config_fingerprint,
        observed_at=observed_at,
        probe_version=PROBE_VERSION,
        declarations={"streaming": True},
        outcomes={
            feature: ProbeOutcome(
                feature,
                status,
                {"reason": reason, "streamed": status == SUPPORTED},
                elapsed_ms=12,
                timings={"chunks": 2, "total_ms": 12},
            )
        },
    )


class _Usage:
    prompt_tokens = 3
    completion_tokens = 1
    total_tokens = 4


class _FakeResult:
    text = RAW_REPLY
    streamed = True
    finish_reason = "stop"
    usage = _Usage()
    timings = None


class _FakeClient:
    """Only implements the explicit probe client surface; no sockets or requests module."""

    def __init__(self):
        self.calls = 0
        self.seen = []

    def complete(self, request):
        self.calls += 1
        self.seen.append(request)
        return _FakeResult()


class ScopedCapabilityStoreTest(unittest.TestCase):
    def _scoped_table(self):
        return capabilities.SCOPED_OBSERVATION_TABLE

    def _create_scoped(self, conn):
        conn.execute(capabilities.SCOPED_OBSERVATION_SCHEMA_SQL)
        conn.commit()

    def test_owner_store_requires_caller_created_table_and_never_reads_legacy_rows(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-scoped-cap-") as tmp:
            conn = sqlite3.connect(Path(tmp) / "work.db")
            try:
                # Legacy unscoped rows may exist. They must never count as an account's record.
                conn.execute(capabilities.OBSERVATION_SCHEMA_SQL)
                conn.commit()
                legacy = _record(_spec(), config_version="legacy")
                CapabilityStore(conn=conn).save(legacy)
                store = CapabilityStore(conn=conn, owner="account-a")
                current = _record(_spec(), config_version="1")
                with self.assertRaises(CapabilityStoreError) as missing:
                    store.records()
                self.assertIn(self._scoped_table(), str(missing.exception))
                self.assertIn("不改 schema", str(missing.exception))
                with self.assertRaises(CapabilityStoreError):
                    store.save(current)
                table = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (self._scoped_table(),),
                ).fetchone()
                self.assertIsNone(table, "读取或写入都不能自动创建账号观测表")
                self.assertEqual(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {capabilities.OBSERVATION_TABLE}"
                    ).fetchone()[0],
                    1,
                    "旧表与旧记录必须保持原样",
                )
            finally:
                conn.close()

    def test_scoped_probe_persists_across_restart_isolates_same_names_and_omits_secrets(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-scoped-cap-") as tmp:
            path = Path(tmp) / "work.db"
            conn1 = sqlite3.connect(path)
            try:
                self._create_scoped(conn1)
                spec = _spec(
                    name="same-named-service",
                    model="same-model",
                    api_key=API_KEY,
                    timeout_s=25.0,
                    declared={"streaming": True, "tools": False},
                )
                client = _FakeClient()
                record_a = CapabilityProber(client=client, now=lambda: FIXED).probe(
                    spec,
                    features=("streaming", "stream_usage"),
                    config_version="7",
                    store=CapabilityStore(conn=conn1, owner="account-a"),
                )
                self.assertEqual(client.calls, 1)
                self.assertEqual(record_a.outcomes["streaming"].status, SUPPORTED)
                self.assertEqual(record_a.outcomes["stream_usage"].status, SUPPORTED)
                record_b = replace(
                    record_a,
                    observed_at=LATER,
                    outcomes={
                        "streaming": ProbeOutcome(
                            "streaming",
                            UNSUPPORTED,
                            {"reason": "non_stream_response", "streamed": False},
                            elapsed_ms=8,
                            timings={"chunks": 0},
                        )
                    },
                )
                CapabilityStore(conn=conn1, owner="account-b").save(record_b)
                rows = conn1.execute(
                    "SELECT owner, service, model_id, base_url, config_version, config_fingerprint, "
                    "observed_at, probe_version, record FROM "
                    + self._scoped_table()
                    + " ORDER BY id"
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual([row[0] for row in rows], ["account-a", "account-b"])
                for row in rows:
                    stored = json.loads(row[8])
                    binding = stored["binding"]
                    self.assertEqual(row[1:8], (
                        binding["service"],
                        binding["model_id"],
                        binding["base_url"],
                        binding["config_version"],
                        binding["config_fingerprint"],
                        stored["observed_at"],
                        stored["probe_version"],
                    ))
                    self.assertEqual(stored["observed_at"], row[6])
                    self.assertEqual(stored["probe_version"], row[7])
                dump = json.dumps(rows, ensure_ascii=False)
                self.assertNotIn(API_KEY, dump, "密钥不得进入 SQLite 或记录 JSON")
                self.assertNotIn("api_key", dump.lower())
                self.assertNotIn("authorization", dump.lower())
                self.assertNotIn(RAW_REPLY, dump, "原始模型响应不得持久化")
            finally:
                conn1.close()

            # Restart: reopen without creating/migrating schema; both accounts keep their own result.
            conn2 = sqlite3.connect(path)
            try:
                self.assertEqual(
                    CapabilityStore(conn=conn2, owner="account-a").records(), (record_a,)
                )
                self.assertEqual(
                    CapabilityStore(conn=conn2, owner="account-b").records(), (record_b,)
                )
                self.assertEqual(CapabilityStore(conn=conn2, owner="nobody").records(), ())
                self.assertEqual(
                    CapabilityStore(conn=conn2, owner="account-a").latest(spec, config_version="7"),
                    record_a,
                )
                other = CapabilityStore(conn=conn2, owner="account-b").latest(
                    spec, config_version="7"
                )
                self.assertEqual(other, record_b)
                self.assertEqual(other.outcomes["streaming"].status, UNSUPPORTED)
                view_a = CapabilityStore(conn=conn2, owner="account-a").view(
                    spec, config_version="7"
                )
                view_b = CapabilityStore(conn=conn2, owner="account-b").view(
                    spec, config_version="7"
                )
                self.assertTrue(view_a["matched"] and view_b["matched"])
                self.assertEqual(view_a["features"]["streaming"]["status"], SUPPORTED)
                self.assertEqual(view_b["features"]["streaming"]["status"], UNSUPPORTED)
            finally:
                conn2.close()

            # A read-only connection works for queries and still never issues DDL.
            readonly = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            try:
                store = CapabilityStore(conn=readonly, owner="account-a")
                self.assertEqual(store.records(), (record_a,))
                self.assertEqual(store.latest(spec, config_version="7"), record_a)
            finally:
                readonly.close()

    def test_scoped_matches_account_service_model_version_and_fingerprint(self):
        conn = sqlite3.connect(":memory:")
        try:
            self._create_scoped(conn)
            store = CapabilityStore(conn=conn, owner="account-a")
            spec = _spec(
                base_url="https://one.invalid/v1/",
                name="service-one",
                model="model-one",
                timeout_s=20.0,
                declared={"streaming": True},
            )
            record_v1 = _record(spec, config_version="1", observed_at=FIXED)
            store.save(record_v1)
            self.assertEqual(store.latest(spec, config_version="1"), record_v1)
            self.assertEqual(store.history(spec, config_version="1"), (record_v1,))
            self.assertEqual(store.view(spec, config_version="1")["features"]["streaming"]["status"], SUPPORTED)

            # Same service/model/version but changed fingerprint (timeout here) must not match.
            changed_timeout = replace(spec, timeout_s=21.0)
            self.assertEqual(
                CapabilityBinding.from_spec(spec, config_version="1").config_fingerprint
                != CapabilityBinding.from_spec(changed_timeout, config_version="1").config_fingerprint,
                True,
            )
            for changed in (
                replace(spec, name="service-two"),
                replace(spec, model_id="model-two"),
                replace(spec, base_url="https://two.invalid/v1"),
                changed_timeout,
                replace(spec, use_streaming=True),
            ):
                self.assertIsNone(store.latest(changed, config_version="1"))
                self.assertEqual(store.history(changed, config_version="1"), ())
                view = store.view(changed, config_version="1")
                self.assertFalse(view["matched"])
                self.assertIsNone(view["observed_at"])
                self.assertEqual(view["features"]["streaming"]["status"], DECLARED)
                self.assertEqual(view["features"]["streaming"]["source"], "declared")

            # A different configuration version is a different slot even with the same spec.
            self.assertIsNone(store.latest(spec, config_version="2"))
            view_v2 = store.view(spec, config_version="2")
            self.assertFalse(view_v2["matched"])
            self.assertIsNone(view_v2["observed_at"])
            self.assertEqual(view_v2["features"]["stream_usage"]["status"], UNKNOWN)
            self.assertEqual(view_v2["features"]["streaming"]["status"], DECLARED)

            record_v2 = _record(
                spec,
                config_version="2",
                observed_at=LATER,
                status=UNSUPPORTED,
                reason="non_stream_response",
            )
            store.save(record_v2)
            self.assertEqual(store.latest(spec, config_version="1"), record_v1)
            self.assertEqual(store.latest(spec, config_version="2"), record_v2)
            self.assertEqual(store.history(spec, config_version="1"), (record_v1,))
            self.assertEqual(store.history(spec, config_version="2"), (record_v2,))
            self.assertEqual(len(store.records()), 2)
            self.assertIsNone(store.latest(changed_timeout, config_version="2"))
            # Original bindings remain intact after mismatched reads.
            self.assertEqual(store.latest(spec, config_version="1"), record_v1)
        finally:
            conn.close()

    def test_scoped_and_legacy_stores_do_not_cross_read_or_accept_insecure_owner_modes(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(capabilities.OBSERVATION_SCHEMA_SQL)
            self._create_scoped(conn)
            legacy_spec = _spec(name="legacy-service", model="legacy-model")
            legacy_record = _record(legacy_spec, config_version="old")
            scoped_record = _record(_spec(), config_version="new")
            CapabilityStore(conn=conn).save(legacy_record)
            CapabilityStore(conn=conn, owner="account-a").save(scoped_record)
            self.assertEqual(CapabilityStore(conn=conn).records(), (legacy_record,))
            self.assertEqual(
                CapabilityStore(conn=conn, owner="account-a").records(), (scoped_record,)
            )
            self.assertEqual(CapabilityStore(conn=conn, owner="account-b").records(), ())
            for bad in ("", "   ", 7, True):
                with self.assertRaises(ValueError):
                    CapabilityStore(conn=conn, owner=bad)
            with tempfile.TemporaryDirectory(prefix="wxbot-scoped-cap-") as tmp:
                with self.assertRaises(ValueError):
                    CapabilityStore(path=Path(tmp) / "cap.json", owner="account-a")
        finally:
            conn.close()

    def test_scoped_corrupt_record_is_rejected_without_fallback_or_raw_exposure(self):
        conn = sqlite3.connect(":memory:")
        try:
            self._create_scoped(conn)
            conn.execute(
                f"INSERT INTO {self._scoped_table()} "
                "(owner,service,model_id,base_url,config_version,config_fingerprint,observed_at,probe_version,record) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("account-a", "svc", "m", "https://example.invalid/v1", "1", "fp", FIXED, PROBE_VERSION, "{broken"),
            )
            conn.commit()
            with self.assertRaises(CapabilityStoreError):
                CapabilityStore(conn=conn, owner="account-a").records()
            self.assertEqual(CapabilityStore(conn=conn, owner="account-b").records(), ())
        finally:
            conn.close()

    def test_scoped_duplicate_and_failed_records_keep_history_latest_order(self):
        conn = sqlite3.connect(":memory:")
        try:
            self._create_scoped(conn)
            store = CapabilityStore(conn=conn, owner="account-a")
            spec = _spec(declared={"streaming": True})
            first = _record(spec, config_version="1", observed_at=FIXED, status=SUPPORTED)
            failed = _record(
                spec,
                config_version="1",
                observed_at=LATER,
                status=FAILED,
                reason="probe_call_failed",
            )
            store.save(first)
            store.save(failed)
            self.assertEqual(store.history(spec, config_version="1"), (first, failed))
            self.assertEqual(store.latest(spec, config_version="1"), failed)
            view = store.view(spec, config_version="1")
            self.assertTrue(view["matched"])
            self.assertEqual(view["observed_at"], LATER)
            self.assertEqual(view["features"]["streaming"]["status"], FAILED)
            self.assertEqual(view["features"]["streaming"]["source"], "measured")
            self.assertEqual(view["features"]["streaming"]["declared"], True)
            self.assertEqual(len(CapabilityStore(conn=conn, owner="account-b").records()), 0)
        finally:
            conn.close()

    def test_scoped_save_inside_outer_transaction_rolls_back_with_outer_work(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-scoped-tx-") as tmp:
            path = Path(tmp) / "work.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE tx_markers(n INTEGER NOT NULL)")
                self._create_scoped(conn)
                store = CapabilityStore(conn=conn, owner="account-a")
                record = _record(_spec(), config_version="outer-rollback")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO tx_markers(n) VALUES (1)")
                self.assertTrue(conn.in_transaction)
                store.save(record)
                self.assertTrue(
                    conn.in_transaction,
                    "调用前已有事务时，成功写入也必须把提交权留给外层",
                )
                other = sqlite3.connect(path)
                try:
                    self.assertEqual(
                        other.execute(
                            f"SELECT COUNT(*) FROM {self._scoped_table()}"
                        ).fetchone()[0],
                        0,
                        "外层未提交前，独立连接不得看到观测记录",
                    )
                finally:
                    other.close()
                conn.rollback()
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tx_markers").fetchone()[0], 0)
                self.assertEqual(store.records(), ())
            finally:
                conn.close()

    def test_scoped_save_inside_outer_transaction_commits_only_with_outer_work(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-scoped-tx-") as tmp:
            path = Path(tmp) / "work.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE tx_markers(n INTEGER NOT NULL)")
                self._create_scoped(conn)
                store = CapabilityStore(conn=conn, owner="account-a")
                record = _record(_spec(), config_version="outer-commit")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO tx_markers(n) VALUES (2)")
                store.save(record)
                self.assertTrue(
                    conn.in_transaction,
                    "调用前已有事务时，store.save 不得提前提交",
                )
                other = sqlite3.connect(path)
                try:
                    self.assertEqual(
                        other.execute(
                            f"SELECT COUNT(*) FROM {self._scoped_table()}"
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        other.execute("SELECT COUNT(*) FROM tx_markers").fetchone()[0], 0
                    )
                finally:
                    other.close()
                conn.commit()
                self.assertFalse(conn.in_transaction)
                self.assertEqual(store.records(), (record,))
                self.assertEqual(conn.execute("SELECT n FROM tx_markers").fetchall(), [(2,)])
                other = sqlite3.connect(path)
                try:
                    self.assertEqual(
                        other.execute(
                            f"SELECT COUNT(*) FROM {self._scoped_table()}"
                        ).fetchone()[0],
                        1,
                    )
                finally:
                    other.close()
            finally:
                conn.close()

    def test_scoped_save_failure_inside_outer_transaction_preserves_unrelated_rows(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE tx_markers(n INTEGER NOT NULL)")
            self._create_scoped(conn)
            conn.execute(
                f"CREATE TRIGGER reject_probe BEFORE INSERT ON {self._scoped_table()} "
                "WHEN NEW.config_version='reject' BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"
            )
            conn.commit()
            store = CapabilityStore(conn=conn, owner="account-a")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO tx_markers(n) VALUES (11)")
            with self.assertRaises(CapabilityStoreError):
                store.save(_record(_spec(), config_version="reject"))
            self.assertTrue(
                conn.in_transaction,
                "写入失败不得回滚外层事务，连接仍应处于同一事务中",
            )
            self.assertEqual(
                conn.execute("SELECT n FROM tx_markers").fetchall(),
                [(11,)],
                "失败前外层写入的无关行必须保留",
            )
            self.assertEqual(store.records(), ())
            conn.commit()
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT n FROM tx_markers").fetchall(), [(11,)])
            self.assertEqual(
                conn.execute(f"SELECT COUNT(*) FROM {self._scoped_table()}").fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_scoped_save_without_outer_transaction_still_commits_and_rolls_back_itself(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-scoped-tx-") as tmp:
            path = Path(tmp) / "work.db"
            conn = sqlite3.connect(path)
            try:
                self._create_scoped(conn)
                store = CapabilityStore(conn=conn, owner="account-a")
                record = _record(_spec(), config_version="standalone")
                self.assertFalse(conn.in_transaction)
                store.save(record)
                self.assertFalse(conn.in_transaction, "无外层事务时写入应独立提交")
                conn.rollback()
                self.assertEqual(store.records(), (record,))
                other = sqlite3.connect(path)
                try:
                    self.assertEqual(
                        other.execute(
                            f"SELECT COUNT(*) FROM {self._scoped_table()}"
                        ).fetchone()[0],
                        1,
                    )
                finally:
                    other.close()
            finally:
                conn.close()

    def test_legacy_unowned_store_keeps_original_commit_behavior_inside_outer_transaction(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(capabilities.OBSERVATION_SCHEMA_SQL)
            conn.execute("CREATE TABLE tx_markers(n INTEGER NOT NULL)")
            conn.commit()
            record = _record(_spec(), config_version="legacy")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO tx_markers(n) VALUES (31)")
            CapabilityStore(conn=conn).save(record)
            self.assertFalse(conn.in_transaction, "旧无 owner 模式保持原立即提交语义")
            conn.rollback()
            self.assertEqual(conn.execute("SELECT n FROM tx_markers").fetchall(), [(31,)])
            self.assertEqual(CapabilityStore(conn=conn).records(), (record,))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
