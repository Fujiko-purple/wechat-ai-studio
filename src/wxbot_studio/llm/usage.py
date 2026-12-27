"""llm.usage · 用量与耗时记账（不虚构 Token）。

状态：W3 实现（母文档 §11.3；docs/contracts/llm-provider.md §5）。

职责：
- `record(result)` 记一次补全的用量与耗时；`record_usage` / `record_latency` 覆盖
  「只有耗时、没有 Token」的本地推理（Embedding / 本地 reranker）
- `totals()` / `per_provider()` / `per_stage()` 汇总：按阶段（router / reply / curator / …）
  与按 provider 两个维度都要能看
- provider 没报的字段记进 `unknown` 计数，**不累加、不落成 0**：未知就是未知（§11.3）
- `to_trace()` 产出可直接 json.dumps 的 dict，供 turn_traces 落盘

不做：
- 不估算 / 推算缺失的 token：没有就是没有，宁可留 None
- 不算钱：本仓库没有权威价目表，估算成本等有了价目再加，不在这里编
- 不写数据库、不读配置、不发网络；唯一的外部状态是内存里的行
- 不裁剪 `Usage.raw`：provider 多报的字段（thinking tokens / credit / cached tokens）原样带走

契约：母文档 §11.3；docs/contracts/llm-provider.md §5；database-schema.md §2.7（usage_logs）
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .types import CompletionResult, Usage

#: 计入汇总的四个数值字段。全部允许 None（= provider 没报 / 本地推理没有 token）。
TRACKED_FIELDS: tuple[str, ...] = ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")

#: 合法阶段名（母文档 §11.3 那一串）。不在这里的阶段名照样记账，只是不会被特别对待。
KNOWN_STAGES: tuple[str, ...] = (
    "router",
    "reply",
    "curator",
    "summary",
    "embedding",
    "reranker",
    "web_search",
)


def _count(value: Any) -> int | None:
    """只接受「真的报出来的计数」：None / bool / 负数 / 字符串一律算未知，不落成 0。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


@dataclass(frozen=True)
class UsageRow:
    """一次调用的一行账。字段为 None 表示「provider 没报」，不是 0。"""

    stage: str
    provider: str
    model_id: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "provider": self.provider,
            "model_id": self.model_id,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": self.latency_ms,
        }


def aggregate(rows: Iterable[UsageRow]) -> dict[str, Any]:
    """把若干行汇总成一个可 JSON 化的 dict（纯函数）。

    规则：只对**有值**的行累加；一个字段若一次都没报过，结果是 ``None`` 而不是 0；
    `unknown` 里逐字段给出「没报的行数」，让「未知」和「零」在 trace 里可区分。
    """
    rows = list(rows)
    sums: dict[str, int] = {name: 0 for name in TRACKED_FIELDS}
    known: dict[str, int] = {name: 0 for name in TRACKED_FIELDS}
    for row in rows:
        for name in TRACKED_FIELDS:
            value = getattr(row, name)
            if value is None:
                continue
            sums[name] += int(value)
            known[name] += 1
    out: dict[str, Any] = {
        "calls": len(rows),
        "unknown": {name: len(rows) - known[name] for name in TRACKED_FIELDS},
    }
    for name in TRACKED_FIELDS:
        out[name] = sums[name] if known[name] else None
    return out


class UsageRecorder:
    """一次流程（一轮 / 一次巡检 / 一次评测）内的用量账本。

    默认阶段是 ``reply``；调用方按需指定 ``stage``（router / curator / embedding …）。
    一个 recorder 只活在进程里，不落盘、不共享；重放与归档由 trace / usage_logs 负责。
    """

    def __init__(self, *, default_stage: str = "reply") -> None:
        self._default_stage = str(default_stage or "reply")
        self._rows: list[UsageRow] = []

    # ---------------------------------------------------------------- 记账

    def record(self, result: CompletionResult, *, stage: str | None = None) -> UsageRow:
        """记一次补全结果。provider / model 取自 usage，缺失时回落到 spec 声明。"""
        usage = result.usage
        spec = result.spec
        return self.record_usage(
            usage,
            stage=stage,
            provider=usage.provider or spec.name,
            model_id=usage.model_id or spec.model_id,
        )

    def record_usage(
        self,
        usage: Usage,
        *,
        stage: str | None = None,
        provider: str | None = None,
        model_id: str | None = None,
    ) -> UsageRow:
        """直接记一个 Usage（没有 CompletionResult 的场景，例如只拿到用量汇总）。"""
        row = UsageRow(
            stage=str(stage or self._default_stage),
            provider=str(provider if provider is not None else (usage.provider or "")),
            model_id=str(model_id if model_id is not None else (usage.model_id or "")),
            prompt_tokens=_count(usage.prompt_tokens),
            completion_tokens=_count(usage.completion_tokens),
            total_tokens=_count(usage.total_tokens),
            latency_ms=_count(usage.latency_ms),
        )
        self._rows.append(row)
        return row

    def record_latency(
        self,
        *,
        latency_ms: int | None,
        stage: str | None = None,
        provider: str = "",
        model_id: str = "",
    ) -> UsageRow:
        """只记耗时、不记 token —— 本地 Embedding / reranker 走这条，绝不虚构 Token 计费。"""
        row = UsageRow(
            stage=str(stage or self._default_stage),
            provider=str(provider or ""),
            model_id=str(model_id or ""),
            latency_ms=_count(latency_ms),
        )
        self._rows.append(row)
        return row

    # ---------------------------------------------------------------- 汇总

    def rows(self) -> tuple[UsageRow, ...]:
        return tuple(self._rows)

    def totals(self, *, stage: str | None = None, provider: str | None = None) -> dict[str, Any]:
        """汇总（可按 stage / provider 过滤，两者都不给 = 全部）。"""
        return aggregate(self._filtered(stage=stage, provider=provider))

    def per_provider(self) -> dict[str, dict[str, Any]]:
        """按 provider 分组汇总；键是 provider 名（空名归到 ""）。"""
        groups: dict[str, list[UsageRow]] = {}
        for row in self._rows:
            groups.setdefault(row.provider, []).append(row)
        return {name: aggregate(rows) for name, rows in groups.items()}

    def per_stage(self) -> dict[str, dict[str, Any]]:
        """按阶段分组汇总（§11.3 要求按阶段记账）。"""
        groups: dict[str, list[UsageRow]] = {}
        for row in self._rows:
            groups.setdefault(row.stage, []).append(row)
        return {name: aggregate(rows) for name, rows in groups.items()}

    def to_trace(self) -> dict[str, Any]:
        """可 JSON 化的完整账本（不含 messages / 正文，只有计数与耗时）。"""
        return {
            "calls": len(self._rows),
            "totals": self.totals(),
            "per_provider": self.per_provider(),
            "per_stage": self.per_stage(),
            "rows": [row.as_dict() for row in self._rows],
        }

    def reset(self) -> None:
        """清空账本（同一进程里跑下一轮时用）。"""
        self._rows.clear()

    def _filtered(
        self, *, stage: str | None = None, provider: str | None = None
    ) -> list[UsageRow]:
        rows = self._rows
        if stage is not None:
            rows = [row for row in rows if row.stage == stage]
        if provider is not None:
            rows = [row for row in rows if row.provider == provider]
        return rows
