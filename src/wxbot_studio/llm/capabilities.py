"""llm.capabilities · 模型能力声明、显式探测、结果持久化与状态视图（W5 / ADR-033 §5）。

状态区分（绝不凭模型名或供应商名猜测）：
- unknown：既无声明也无实测；
- declared：仅配置显式声明（supports_streaming / declared_capabilities）；
- supported / unsupported：本次显式探测得到实测结果；
- probe_failed：本次探测失败（超时、网络、限流、鉴权、无法判定等），不是“不支持”。

显式触发：只有调用 CapabilityProber.probe(...) 才会发请求；import、构造 spec、
读取视图和持久化查询都不会自动探测。每条记录绑定服务地址、模型、配置版本/指纹和观测时间；
任一绑定变化后旧记录不再当作本次实测结果。探测过程不保存/展示推理正文，不保存 API Key。

持久化：CapabilityStore 支持 JSON 文件（原子替换）和可选的 SQLite conn。旧 conn 模式只读写
调用方/主代理已建好的无归属观测表；传入 owner 时只读写工作库内按账号隔离的观测表。
本模块不执行任何 DDL、不改共享 schema，建议表结构见 OBSERVATION_SCHEMA_SQL /
SCOPED_OBSERVATION_SCHEMA_SQL。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from .providers import OpenAICompatClient
from .types import (
    CallCancelled,
    CallTimeouts,
    CompletionRequest,
    LLMError,
    ProviderSpec,
)

UNKNOWN = "unknown"
DECLARED = "declared"
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
FAILED = "probe_failed"
MEASURED_STATUSES = (SUPPORTED, UNSUPPORTED, FAILED)
PROBE_FEATURES = ("streaming", "stream_usage", "tools")
DEFAULT_PROBE_FEATURES = PROBE_FEATURES
PROBE_VERSION = "w5-capability-1"
OBSERVATION_TABLE = "llm_capability_observations"
#: 给主代理接入数据库时的建议 DDL；CapabilityStore 不会自动执行它。
OBSERVATION_SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS llm_capability_observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  service TEXT NOT NULL,
  model_id TEXT NOT NULL,
  base_url TEXT NOT NULL,
  config_version TEXT NOT NULL,
  config_fingerprint TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  probe_version TEXT NOT NULL,
  record TEXT NOT NULL
);"""
#: 工作库内的账号隔离观测表；调用方负责显式建表，CapabilityStore 不会自动创建。
SCOPED_OBSERVATION_TABLE = "studio_llm_capability_observations"
SCOPED_OBSERVATION_SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS studio_llm_capability_observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner TEXT NOT NULL,
  service TEXT NOT NULL,
  model_id TEXT NOT NULL,
  base_url TEXT NOT NULL,
  config_version TEXT NOT NULL,
  config_fingerprint TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  probe_version TEXT NOT NULL,
  record TEXT NOT NULL
);"""


class CapabilityStoreError(RuntimeError):
    """能力记录读取/写入失败；不静默吞掉，也不自动建表。"""


def declared_capabilities(spec: ProviderSpec) -> dict[str, bool]:
    """从显式配置读取声明；旧字段 supports_streaming=True 等价于声明 streaming 支持。

    False 只有在显式声明映射（from_mapping 读到 supports_streaming/declared_capabilities）里
    才表示“用户声明不支持”；直接构造 ProviderSpec 的默认 False 不当作声明，仍是未知。
    """
    out: dict[str, bool] = {}
    if spec.supports_streaming is True:
        out["streaming"] = True
    for key, value in (spec.declared_capabilities or {}).items():
        if isinstance(key, str) and key in PROBE_FEATURES:
            out[key] = bool(value)
    return out


@dataclass(frozen=True)
class ModelCapabilities:
    """配置/契约视角的能力字段；仅表达声明值，实测请用 CapabilityRecord。"""

    provider: str
    model_id: str
    context_window: int
    max_output_tokens: int
    supports_streaming: bool | None = None
    declared: Mapping[str, bool] = field(default_factory=dict)

    @classmethod
    def from_spec(cls, spec: ProviderSpec) -> "ModelCapabilities":
        declared = declared_capabilities(spec)
        return cls(
            provider=spec.name,
            model_id=spec.model_id,
            context_window=spec.context_window,
            max_output_tokens=spec.max_output_tokens,
            supports_streaming=declared.get("streaming"),
            declared=declared,
        )


@dataclass(frozen=True)
class CapabilityBinding:
    """一次能力结论绑定的对象：服务地址、模型、配置版本与配置指纹。"""

    service: str
    model_id: str
    base_url: str
    config_version: str
    config_fingerprint: str

    @classmethod
    def from_spec(cls, spec: ProviderSpec, *, config_version: str = "") -> "CapabilityBinding":
        base = str(spec.base_url or "").rstrip("/")
        declared = {k: bool(v) for k, v in sorted(declared_capabilities(spec).items())}
        material = {
            "service": spec.name,
            "model_id": spec.model_id,
            "base_url": base,
            "config_version": str(config_version or ""),
            "context_window": spec.context_window,
            "max_output_tokens": spec.max_output_tokens,
            "supports_streaming": bool(spec.supports_streaming),
            "use_streaming": bool(spec.use_streaming),
            "timeout_s": spec.timeout_s,
            "connect_timeout_s": spec.connect_timeout_s,
            "first_response_timeout_s": spec.first_response_timeout_s,
            "stall_timeout_s": spec.stall_timeout_s,
            "declared": declared,
        }
        raw = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return cls(
            service=spec.name,
            model_id=spec.model_id,
            base_url=base,
            config_version=str(config_version or ""),
            config_fingerprint=fingerprint,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "service": self.service,
            "model_id": self.model_id,
            "base_url": self.base_url,
            "config_version": self.config_version,
            "config_fingerprint": self.config_fingerprint,
        }


@dataclass(frozen=True)
class ProbeOutcome:
    """某个探测项目的实测结论（只允许 supported / unsupported / probe_failed）。"""

    feature: str
    status: str
    detail: Mapping[str, Any] = field(default_factory=dict)
    elapsed_ms: int | None = None
    timings: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.feature not in PROBE_FEATURES:
            raise ValueError(f"未知探测项目：{self.feature!r}")
        if self.status not in MEASURED_STATUSES:
            raise ValueError(f"探测结论状态非法：{self.status!r}")
        if self.elapsed_ms is not None and (
            isinstance(self.elapsed_ms, bool) or not isinstance(self.elapsed_ms, int) or self.elapsed_ms < 0
        ):
            raise ValueError("elapsed_ms 必须是非负整数或 None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "status": self.status,
            "detail": dict(self.detail),
            "elapsed_ms": self.elapsed_ms,
            "timings": dict(self.timings),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ProbeOutcome":
        if not isinstance(data, Mapping):
            raise CapabilityStoreError("能力记录 outcome 不是对象")
        detail = data.get("detail", {})
        timings = data.get("timings", {})
        if not isinstance(detail, Mapping) or not isinstance(timings, Mapping):
            raise CapabilityStoreError("能力记录 detail/timings 不是对象")
        try:
            return cls(
                feature=str(data.get("feature") or ""),
                status=str(data.get("status") or ""),
                detail=dict(detail),
                elapsed_ms=data.get("elapsed_ms"),
                timings=dict(timings),
            )
        except ValueError as exc:
            raise CapabilityStoreError(f"能力记录 outcome 非法：{exc}") from exc


@dataclass(frozen=True)
class CapabilityRecord:
    """一次显式探测的完整结果；绑定地址/模型/配置版本，带观测时间。"""

    service: str
    model_id: str
    base_url: str
    config_version: str
    config_fingerprint: str
    observed_at: str
    probe_version: str
    declarations: Mapping[str, bool] = field(default_factory=dict)
    outcomes: Mapping[str, ProbeOutcome] = field(default_factory=dict)

    @property
    def binding(self) -> CapabilityBinding:
        return CapabilityBinding(
            service=self.service,
            model_id=self.model_id,
            base_url=self.base_url,
            config_version=self.config_version,
            config_fingerprint=self.config_fingerprint,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding": self.binding.to_dict(),
            "observed_at": self.observed_at,
            "probe_version": self.probe_version,
            "declarations": dict(self.declarations),
            "outcomes": {name: outcome.to_dict() for name, outcome in self.outcomes.items()},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CapabilityRecord":
        if not isinstance(data, Mapping):
            raise CapabilityStoreError("能力记录不是对象")
        binding = data.get("binding")
        if not isinstance(binding, Mapping):
            raise CapabilityStoreError("能力记录缺 binding")
        outcomes_raw = data.get("outcomes", {})
        declarations = data.get("declarations", {})
        if not isinstance(outcomes_raw, Mapping) or not isinstance(declarations, Mapping):
            raise CapabilityStoreError("能力记录 outcomes/declarations 格式非法")
        outcomes: dict[str, ProbeOutcome] = {}
        for key, raw in outcomes_raw.items():
            outcome = ProbeOutcome.from_dict(raw)
            outcomes[str(key)] = outcome
        required = ("service", "model_id", "base_url", "config_version", "config_fingerprint")
        if any(not isinstance(binding.get(key), str) for key in required):
            raise CapabilityStoreError("能力记录 binding 字段不完整")
        observed_at = data.get("observed_at")
        probe_version = data.get("probe_version")
        if not isinstance(observed_at, str) or not isinstance(probe_version, str):
            raise CapabilityStoreError("能力记录缺 observed_at/probe_version")
        return cls(
            service=str(binding["service"]),
            model_id=str(binding["model_id"]),
            base_url=str(binding["base_url"]),
            config_version=str(binding["config_version"]),
            config_fingerprint=str(binding["config_fingerprint"]),
            observed_at=observed_at,
            probe_version=probe_version,
            declarations={str(k): bool(v) for k, v in declarations.items()},
            outcomes=outcomes,
        )


def _record_matches(record: CapabilityRecord, binding: CapabilityBinding) -> bool:
    return (
        record.service == binding.service
        and record.model_id == binding.model_id
        and record.base_url == binding.base_url
        and record.config_version == binding.config_version
        and record.config_fingerprint == binding.config_fingerprint
    )


def effective_status(
    spec: ProviderSpec,
    record: CapabilityRecord | None,
    feature: str,
    *,
    config_version: str = "",
) -> str:
    """返回 unknown / declared / supported / unsupported / probe_failed。

    已绑定实测结果优先；探测失败（probe_failed）本身也是实测状态，不退回成声明为真。
    record 的绑定与当前 spec/config_version 不一致时视为不存在。
    """
    if feature not in PROBE_FEATURES:
        raise ValueError(f"未知探测项目：{feature!r}")
    binding = CapabilityBinding.from_spec(spec, config_version=config_version)
    if record is not None and _record_matches(record, binding):
        outcome = record.outcomes.get(feature)
        if outcome is not None:
            return outcome.status
    if feature in declared_capabilities(spec):
        return DECLARED
    return UNKNOWN


def capability_view(
    spec: ProviderSpec,
    record: CapabilityRecord | None = None,
    *,
    config_version: str = "",
    features: Iterable[str] = PROBE_FEATURES,
) -> dict[str, Any]:
    """给管理台/诊断用的可 JSON 化视图；明确区分声明、实测和失败，不伪造支持。"""
    binding = CapabilityBinding.from_spec(spec, config_version=config_version)
    matched = record is not None and _record_matches(record, binding)
    declared = declared_capabilities(spec)
    views: dict[str, Any] = {}
    for feature in features:
        if feature not in PROBE_FEATURES:
            raise ValueError(f"未知探测项目：{feature!r}")
        outcome = record.outcomes.get(feature) if matched and record is not None else None
        if outcome is not None:
            source = "measured"
        elif feature in declared:
            source = "declared"
        else:
            source = "unknown"
        views[feature] = {
            "status": effective_status(spec, record, feature, config_version=config_version),
            "declared": declared.get(feature),
            "source": source,
            "probe_status": outcome.status if outcome is not None else None,
            "detail": dict(outcome.detail) if outcome is not None else {},
            "elapsed_ms": outcome.elapsed_ms if outcome is not None else None,
            "timings": dict(outcome.timings) if outcome is not None else {},
        }
    return {
        "service": binding.service,
        "model_id": binding.model_id,
        "base_url": binding.base_url,
        "config_version": binding.config_version,
        "config_fingerprint": binding.config_fingerprint,
        "probe_version": record.probe_version if matched and record is not None else None,
        "observed_at": record.observed_at if matched and record is not None else None,
        "matched": bool(matched),
        "features": views,
    }


class CapabilityStore:
    """显式探测结果持久化：JSON 文件与/或调用方提供的 SQLite conn。

    - 文件：{"version": 1, "records": [...]}，写入同目录临时文件后 os.replace；
    - conn：未指定 owner 时保留旧 llm_capability_observations 行为（OBSERVATION_SCHEMA_SQL）；
    - conn + owner：只操作已存在、带 owner 列的账号隔离表（SCOPED_OBSERVATION_SCHEMA_SQL），
      不读取旧无归属记录，也不与 path 混用。缺表时抛 CapabilityStoreError，绝不自动建表/迁移。
    """

    def __init__(
        self,
        *,
        path: str | os.PathLike[str] | None = None,
        conn: Any | None = None,
        owner: str | None = None,
    ) -> None:
        if path is None and conn is None:
            raise ValueError("CapabilityStore 需要 path 或 conn")
        if owner is not None:
            if not isinstance(owner, str) or not owner.strip():
                raise ValueError("owner 必须是非空账号标识")
            if conn is None or path is not None:
                raise ValueError("owner 仅用于账号隔离的 SQLite conn，不能与文件存储混用")
        self.path = Path(path) if path is not None else None
        self.conn = conn
        self.owner = owner
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- 读

    def _read_file(self) -> list[CapabilityRecord]:
        if self.path is None or not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CapabilityStoreError(f"能力记录文件无法读取：{type(exc).__name__}") from exc
        if not isinstance(data, Mapping) or data.get("version") != 1 or not isinstance(data.get("records"), list):
            raise CapabilityStoreError("能力记录文件格式非法")
        return [CapabilityRecord.from_dict(item) for item in data["records"]]

    def _observation_table(self) -> str:
        return SCOPED_OBSERVATION_TABLE if self.owner is not None else OBSERVATION_TABLE

    def _check_table(self, table: str | None = None) -> bool:
        table = table or self._observation_table()
        try:
            row = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
        except Exception as exc:
            raise CapabilityStoreError(f"无法读取能力记录表信息：{type(exc).__name__}") from exc
        return row is not None

    def _read_conn(self) -> list[CapabilityRecord]:
        if self.conn is None:
            return []
        table = self._observation_table()
        if not self._check_table(table):
            raise CapabilityStoreError(
                f"缺少 {table} 表；本模块不改 schema，请使用文件存储或由主代理按报告建表。"
            )
        try:
            if self.owner is not None:
                rows = self.conn.execute(
                    f"SELECT record FROM {table} WHERE owner=? ORDER BY id", (self.owner,)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    f"SELECT record FROM {table} ORDER BY id"
                ).fetchall()
        except Exception as exc:
            raise CapabilityStoreError(f"读取能力记录表失败：{type(exc).__name__}") from exc
        records: list[CapabilityRecord] = []
        for row in rows:
            try:
                records.append(CapabilityRecord.from_dict(json.loads(row[0])))
            except (TypeError, ValueError, CapabilityStoreError) as exc:
                raise CapabilityStoreError(f"能力记录表内 JSON 非法：{type(exc).__name__}") from exc
        return records

    def records(self) -> tuple[CapabilityRecord, ...]:
        with self._lock:
            out: list[CapabilityRecord] = []
            if self.path is not None:
                out.extend(self._read_file())
            if self.conn is not None:
                out.extend(self._read_conn())
            return tuple(out)

    @staticmethod
    def _matches(record: CapabilityRecord, binding: CapabilityBinding) -> bool:
        return _record_matches(record, binding)

    def history(self, spec: ProviderSpec, *, config_version: str = "") -> tuple[CapabilityRecord, ...]:
        binding = CapabilityBinding.from_spec(spec, config_version=config_version)
        return tuple(r for r in self.records() if self._matches(r, binding))

    def latest(self, spec: ProviderSpec, *, config_version: str = "") -> CapabilityRecord | None:
        rows = self.history(spec, config_version=config_version)
        if not rows:
            return None
        best_index = 0
        best_key = (rows[0].observed_at, rows[0].probe_version)
        for index, row in enumerate(rows[1:], start=1):
            key = (row.observed_at, row.probe_version)
            if key >= best_key:
                best_key = key
                best_index = index
        return rows[best_index]

    def latest_for(self, binding: CapabilityBinding) -> CapabilityRecord | None:
        rows = [r for r in self.records() if self._matches(r, binding)]
        if not rows:
            return None
        return max(rows, key=lambda r: (r.observed_at, r.probe_version))

    def view(
        self, spec: ProviderSpec, *, config_version: str = "", features: Iterable[str] = PROBE_FEATURES
    ) -> dict[str, Any]:
        return capability_view(
            spec,
            self.latest(spec, config_version=config_version),
            config_version=config_version,
            features=features,
        )

    # ---------------------------------------------------------------- 写

    def _write_file(self, records: list[CapabilityRecord]) -> None:
        assert self.path is not None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CapabilityStoreError(f"无法创建能力记录目录：{type(exc).__name__}") from exc
        payload = json.dumps(
            {"version": 1, "records": [record.to_dict() for record in records]},
            ensure_ascii=False,
            indent=2,
        )
        tmp = self.path.with_name(f"{self.path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise CapabilityStoreError(f"写入能力记录文件失败：{type(exc).__name__}") from exc

    def _insert_conn(self, record: CapabilityRecord) -> None:
        # A caller-owned transaction (e.g. worklog BEGIN IMMEDIATE) keeps its commit/rollback rights.
        # Legacy unowned mode deliberately retains its original always-commit/rollback behavior.
        owns_transaction = self.owner is None or not bool(
            getattr(self.conn, "in_transaction", False)
        )
        table = self._observation_table()
        if not self._check_table(table):
            raise CapabilityStoreError(
                f"缺少 {table} 表；本模块不改 schema，请使用文件存储或由主代理按报告建表。"
            )
        try:
            if self.owner is not None:
                self.conn.execute(
                    f"INSERT INTO {table} "
                    "(owner, service, model_id, base_url, config_version, config_fingerprint, "
                    "observed_at, probe_version, record) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.owner,
                        record.service,
                        record.model_id,
                        record.base_url,
                        record.config_version,
                        record.config_fingerprint,
                        record.observed_at,
                        record.probe_version,
                        json.dumps(record.to_dict(), ensure_ascii=False),
                    ),
                )
            else:
                self.conn.execute(
                    f"INSERT INTO {table} "
                    "(service, model_id, base_url, config_version, config_fingerprint, observed_at, probe_version, record) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.service,
                        record.model_id,
                        record.base_url,
                        record.config_version,
                        record.config_fingerprint,
                        record.observed_at,
                        record.probe_version,
                        json.dumps(record.to_dict(), ensure_ascii=False),
                    ),
                )
            if owns_transaction:
                self.conn.commit()
        except Exception as exc:
            if owns_transaction:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            raise CapabilityStoreError(f"写入能力记录表失败：{type(exc).__name__}") from exc

    def save(self, record: CapabilityRecord) -> None:
        if not isinstance(record, CapabilityRecord):
            raise TypeError("save 只接受 CapabilityRecord")
        with self._lock:
            if self.path is not None:
                rows = self._read_file()
                rows.append(record)
                self._write_file(rows)
            if self.conn is not None:
                self._insert_conn(record)


# ---------------------------------------------------------------- 显式探测


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _usage_present(usage: Any) -> bool:
    if usage is None:
        return False
    if any(getattr(usage, key, None) is not None for key in ("prompt_tokens", "completion_tokens", "total_tokens")):
        return True
    raw = getattr(usage, "raw", None)
    return bool(raw)


def _exception_detail(exc: LLMError) -> dict[str, Any]:
    raw = exc.detail if isinstance(exc.detail, Mapping) else {}

    def _mapping(name: str) -> dict[str, Any]:
        value = raw.get(name)
        return dict(value) if isinstance(value, Mapping) else {}

    status = raw.get("status")
    detail: dict[str, Any] = {
        "reason_code": getattr(exc, "code", type(exc).__name__),
        "failure_kind": str(raw.get("failure_kind") or ""),
        "message": str(getattr(exc, "message", str(exc)))[:300],
        "timings": _mapping("timings"),
    }
    if isinstance(status, int) and not isinstance(status, bool):
        detail["status_code"] = status
    if isinstance(raw.get("executed"), bool):
        detail["executed"] = raw["executed"]
    if isinstance(raw.get("partial_usage"), bool):
        detail["partial_usage"] = raw["partial_usage"]
    timeouts = _mapping("timeouts")
    if timeouts:
        detail["timeouts"] = timeouts
    return detail


def _rejected_with_markers(exc: LLMError, *, subject_markers: tuple[str, ...]) -> bool:
    raw = exc.detail if isinstance(exc.detail, Mapping) else {}
    status = raw.get("status")
    if status not in (400, 404, 405, 422, 501):
        return False
    text = f"{raw.get('body') or ''} {getattr(exc, 'message', '')}".lower()
    reject_words = (
        "not support", "unsupported", "does not support", "not allowed", "unknown",
        "invalid", "unrecognized", "unexpected", "must be false", "not available", "not implemented",
    )
    return any(marker in text for marker in subject_markers) and any(word in text for word in reject_words)


class CapabilityProber:
    """显式能力探测器；只有调用 probe 才发请求。

    now/monotonic 可注入用于测试；记录只含声明/结论/计数，不含推理或 API Key。
    """

    def __init__(
        self,
        client: OpenAICompatClient | None = None,
        *,
        now: Callable[[], str | datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._client = client
        self._now = now
        self._monotonic = monotonic or time.monotonic

    def _timestamp(self) -> str:
        if self._now is None:
            return _timestamp_now()
        value = self._now()
        if isinstance(value, str):
            return value
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        raise TypeError("now 必须返回 ISO 字符串或 datetime")

    def _elapsed(self, started: float) -> int:
        return max(0, int(round((self._monotonic() - started) * 1000.0)))

    def probe(
        self,
        spec: ProviderSpec,
        *,
        features: Iterable[str] = DEFAULT_PROBE_FEATURES,
        config_version: str = "",
        store: CapabilityStore | None = None,
        cancel: Any | None = None,
        timeouts: CallTimeouts | None = None,
        timeout_s: float | None = None,
        before_request: Callable[[], None] | None = None,
    ) -> CapabilityRecord:
        """显式发起探测并返回记录；store 非空时立即持久化。

        before_request 仅供应图在固定外发边界逐次复核内部授权；默认 None 保持旧调用。
        该钩子只在真正发出每条探测请求前执行，其异常原样上抛，不算作探测结论。
        """
        selected = tuple(dict.fromkeys(str(feature) for feature in features))
        if not selected:
            raise ValueError("至少选择一个探测项目")
        unknown = [feature for feature in selected if feature not in PROBE_FEATURES]
        if unknown:
            raise ValueError(f"未知探测项目：{unknown}")
        if timeout_s is not None and (
            isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not (float(timeout_s) > 0)
        ):
            raise ValueError("timeout_s 必须是正数秒")
        if before_request is not None and not callable(before_request):
            raise ValueError("before_request 必须是可调用的内部复核")

        owns_client = self._client is None
        client = self._client if self._client is not None else OpenAICompatClient()
        computed: dict[str, ProbeOutcome] = {}
        try:
            wants_stream = "streaming" in selected or "stream_usage" in selected
            if wants_stream:
                if before_request is not None:
                    before_request()
                stream_outcomes = self._probe_stream(
                    client, spec, selected, cancel=cancel, timeouts=timeouts, timeout_s=timeout_s
                )
                for feature in ("streaming", "stream_usage"):
                    if feature in selected:
                        computed[feature] = stream_outcomes[feature]
            if "tools" in selected:
                # Separate outbound boundary: permissions may have changed while the stream ran.
                if before_request is not None:
                    before_request()
                if timeouts is not None:
                    effective_timeout: float | None = timeouts.total_s
                elif timeout_s is not None:
                    effective_timeout = float(timeout_s)
                else:
                    effective_timeout = None
                computed["tools"] = self._probe_tools(
                    client, spec, cancel=cancel, timeout_s=effective_timeout
                )
        finally:
            if owns_client:
                client.close()

        binding = CapabilityBinding.from_spec(spec, config_version=config_version)
        record = CapabilityRecord(
            service=binding.service,
            model_id=binding.model_id,
            base_url=binding.base_url,
            config_version=binding.config_version,
            config_fingerprint=binding.config_fingerprint,
            observed_at=self._timestamp(),
            probe_version=PROBE_VERSION,
            declarations=declared_capabilities(spec),
            outcomes={feature: computed[feature] for feature in selected},
        )
        if store is not None:
            store.save(record)
        return record

    def _probe_stream(
        self,
        client: OpenAICompatClient,
        spec: ProviderSpec,
        selected: tuple[str, ...],
        *,
        cancel: Any | None,
        timeouts: CallTimeouts | None,
        timeout_s: float | None,
    ) -> dict[str, ProbeOutcome]:
        request = CompletionRequest(
            messages=({"role": "user", "content": "请只回复：OK"},),
            spec=spec,
            purpose="capability_probe",
            temperature=0.0,
            max_output_tokens=min(32, spec.max_output_tokens),
            timeout_s=timeout_s,
            stream=True,
            timeouts=timeouts,
            cancel=cancel,
        )
        started = self._monotonic()
        try:
            result = client.complete(request)
        except CallCancelled as exc:
            elapsed = self._elapsed(started)
            detail = _exception_detail(exc)
            detail["reason"] = "cancelled"
            return {
                feature: ProbeOutcome(feature, FAILED, detail, elapsed_ms=elapsed, timings=detail.get("timings", {}))
                for feature in ("streaming", "stream_usage")
            }
        except LLMError as exc:
            elapsed = self._elapsed(started)
            detail = _exception_detail(exc)
            rejected = _rejected_with_markers(exc, subject_markers=("stream",))
            status = UNSUPPORTED if rejected else FAILED
            detail["reason"] = "stream_rejected" if rejected else "probe_call_failed"
            timings = detail.get("timings", {})
            return {
                feature: ProbeOutcome(feature, status, dict(detail), elapsed_ms=elapsed, timings=timings)
                for feature in ("streaming", "stream_usage")
            }
        except Exception as exc:
            elapsed = self._elapsed(started)
            detail = {"reason": "probe_call_failed", "reason_code": type(exc).__name__}
            return {
                feature: ProbeOutcome(feature, FAILED, detail, elapsed_ms=elapsed, timings={})
                for feature in ("streaming", "stream_usage")
            }
        elapsed = self._elapsed(started)
        timings_obj = getattr(result, "timings", None)
        timings = timings_obj.to_trace() if hasattr(timings_obj, "to_trace") else {}
        streamed = bool(getattr(result, "streamed", False))
        text_ok = bool(str(getattr(result, "text", "") or "").strip())
        if not streamed:
            detail = {
                "reason": "non_stream_response",
                "message": "服务端对 stream 请求返回了非流式 JSON；未观测到真实流式协议。",
                "streamed": False,
            }
            return {
                feature: ProbeOutcome(feature, UNSUPPORTED, dict(detail), elapsed_ms=elapsed, timings=timings)
                for feature in ("streaming", "stream_usage")
            }
        if not text_ok:
            detail = {"reason": "empty_content", "streamed": True}
            return {
                feature: ProbeOutcome(feature, FAILED, dict(detail), elapsed_ms=elapsed, timings=timings)
                for feature in ("streaming", "stream_usage")
            }
        usage_ok = _usage_present(getattr(result, "usage", None))
        finish_reason = str(getattr(result, "finish_reason", "") or "")
        base_detail = {
            "reason": "stream_completed_with_content",
            "streamed": True,
            "finish_reason": finish_reason,
            "chunks": timings.get("chunks") if isinstance(timings, Mapping) else None,
        }
        streaming_outcome = ProbeOutcome("streaming", SUPPORTED, base_detail, elapsed_ms=elapsed, timings=timings)
        if usage_ok:
            usage_detail = {
                "reason": "usage_chunk_observed",
                "streamed": True,
                "finish_reason": finish_reason,
            }
            usage_outcome = ProbeOutcome("stream_usage", SUPPORTED, usage_detail, elapsed_ms=elapsed, timings=timings)
        else:
            usage_detail = {
                "reason": "missing_usage_chunk",
                "message": "流式正文正常完成，但未观察到 usage 字段/chunk。",
                "streamed": True,
            }
            usage_outcome = ProbeOutcome("stream_usage", UNSUPPORTED, usage_detail, elapsed_ms=elapsed, timings=timings)
        return {"streaming": streaming_outcome, "stream_usage": usage_outcome}

    def _probe_tools(
        self,
        client: OpenAICompatClient,
        spec: ProviderSpec,
        *,
        cancel: Any | None,
        timeout_s: float | None,
    ) -> ProbeOutcome:
        started = self._monotonic()
        try:
            body = client.probe_tools(spec, timeout_s=timeout_s, cancel=cancel)
        except CallCancelled as exc:
            elapsed = self._elapsed(started)
            detail = _exception_detail(exc)
            detail["reason"] = "cancelled"
            return ProbeOutcome("tools", FAILED, detail, elapsed_ms=elapsed, timings=detail.get("timings", {}))
        except LLMError as exc:
            elapsed = self._elapsed(started)
            detail = _exception_detail(exc)
            rejected = _rejected_with_markers(exc, subject_markers=("tool", "function"))
            status = UNSUPPORTED if rejected else FAILED
            detail["reason"] = "tools_rejected" if rejected else "probe_call_failed"
            timings = detail.get("timings", {})
            return ProbeOutcome("tools", status, detail, elapsed_ms=elapsed, timings=timings)
        except Exception as exc:
            elapsed = self._elapsed(started)
            return ProbeOutcome(
                "tools", FAILED,
                {"reason": "probe_call_failed", "reason_code": type(exc).__name__},
                elapsed_ms=elapsed, timings={},
            )
        elapsed = self._elapsed(started)
        choices = body.get("choices") if isinstance(body, Mapping) else None
        message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else None
        calls = message.get("tool_calls") if isinstance(message, Mapping) else None
        found = False
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, Mapping):
                    continue
                function = call.get("function")
                if isinstance(function, Mapping) and str(function.get("name") or "") == "probe_ping":
                    found = True
                    break
        if found:
            return ProbeOutcome(
                "tools", SUPPORTED,
                {"reason": "tool_call_returned", "tool": "probe_ping"},
                elapsed_ms=elapsed, timings={},
            )
        detail = {
            "reason": "inconclusive_no_tool_call",
            "message": "服务接受了 tools 请求体但没有返回 probe_ping 调用，不能据此判定支持或不支持。",
        }
        if not isinstance(choices, list) or not choices:
            detail = {"reason": "invalid_tool_probe_response", "message": "工具探测响应缺少 choices。"}
        return ProbeOutcome("tools", FAILED, detail, elapsed_ms=elapsed, timings={})
