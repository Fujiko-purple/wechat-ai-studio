"""llm.breaker · 按 provider / model 维度的熔断器。

状态：W3 实现（母文档 §11.2 末条「熔断器按模型/provider 维度管理，状态可观测、可恢复」）。

职责：
- 每个 key（provider 名或 model 名）**独立**累计连续失败；达到阈值即 open
- open 期间 `allow()` 直接返回 False，调用方不再发请求（不把时间花在已知挂掉的目标上）
- 冷却期过后进入 half-open，**只放行一次**试探：成功 → closed（计数清零），失败 → 立刻重新 open
- `state()` / `snapshot()` 可观测，`reset()` 可人工恢复；时钟可注入，默认单调时钟

不做：
- 不做全局熔断：一个 provider 挂了不许连坐其它 provider（否则掩盖单点问题）
- 不判断错误类型：只认 `record_failure` / `record_success`，什么算失败由 failover 决定
  （超窗不算 provider 故障，那种情况 failover 不会记失败）
- 不做重试、不做等待、不 sleep：冷却靠读时钟，不靠阻塞
- 不落盘：状态在进程内存里，重启即清零（重启本来就该重新探测）

契约：母文档 §11.2；docs/contracts/llm-provider.md §4
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

#: 三种状态，字符串而不是 Enum：直接进 trace / 日志，不用再转换。
CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


def _monotonic() -> float:
    """默认时钟：单调、不受系统时间回拨影响。"""
    return time.monotonic()


@dataclass
class _KeyState:
    """一个 key 的熔断状态。"""

    status: str = CLOSED
    consecutive_failures: int = 0
    opened_at: float | None = None
    #: half-open 是否已经放出去一次试探（同一时刻最多一个，避免冷却后一堆请求同时打上去）
    probe_in_flight: bool = False
    probe_started_at: float | None = None
    #: 观测用累计量：这个 key 一共失败/成功/跳闸过多少次
    failures_total: int = 0
    successes_total: int = 0
    trips_total: int = 0
    probes_total: int = 0


class CircuitBreaker:
    """一个进程内的多 key 熔断器。

    用法（failover 里即如此）：

    >>> if not breaker.allow("wb2api"):
    ...     ...                      # 熔断 open：跳过，记 reason_code=breaker_open
    ...     continue
    >>> try:
    ...     result = client.complete(request)
    ... except ProviderUnavailable:
    ...     breaker.record_failure("wb2api")
    ... else:
    ...     breaker.record_success("wb2api")
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold 必须是正整数：0 会让熔断器永远 open")
        if cooldown_s <= 0:
            raise ValueError("cooldown_s 必须为正：否则 half-open 与 open 同时发生")
        self._threshold = int(failure_threshold)
        self._cooldown_s = float(cooldown_s)
        self._clock = clock or _monotonic
        self._keys: dict[str, _KeyState] = {}

    # ---------------------------------------------------------------- 查询

    @property
    def failure_threshold(self) -> int:
        return self._threshold

    @property
    def cooldown_s(self) -> float:
        return self._cooldown_s

    def _state(self, key: str) -> _KeyState:
        return self._keys.setdefault(key, _KeyState())

    def state(self, key: str) -> str:
        """读状态；open 且冷却已过时**只读地**报 half_open（不消耗试探名额）。"""
        st = self._state(key)
        if st.status == OPEN and self._cooldown_elapsed(st):
            return HALF_OPEN
        return st.status

    def allow(self, key: str) -> bool:
        """这次调用能不能放行。放行即视为「占用了试探名额」。"""
        now = self._clock()
        st = self._state(key)
        if st.status == CLOSED:
            return True
        if st.status == OPEN:
            if not self._cooldown_elapsed(st):
                return False
            # 冷却结束：转 half-open，并把这个名额当场用掉
            st.status = HALF_OPEN
            self._start_probe(st, now)
            return True
        # HALF_OPEN：已经有试探在飞就拒绝，否则再放一个
        if st.probe_in_flight:
            # 试探结果迟迟不回（调用方崩了 / 卡死）：按失败处理，重新 open，
            # 否则这个 key 会永久卡在 half-open 上没人放行。
            if st.probe_started_at is not None and now - st.probe_started_at > self._cooldown_s:
                self._trip(st, now)
            return False
        self._start_probe(st, now)
        return True

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """全部 key 的可观测快照（可 JSON 化，进管理台 / Trace）。"""
        return {
            key: {
                "state": self.state(key),
                "consecutive_failures": st.consecutive_failures,
                "opened_at": st.opened_at,
                "failures_total": st.failures_total,
                "successes_total": st.successes_total,
                "trips_total": st.trips_total,
                "probes_total": st.probes_total,
            }
            for key, st in self._keys.items()
        }

    # ---------------------------------------------------------------- 记账

    def record_success(self, key: str) -> None:
        st = self._state(key)
        st.status = CLOSED
        st.consecutive_failures = 0
        st.opened_at = None
        st.probe_in_flight = False
        st.probe_started_at = None
        st.successes_total += 1

    def record_failure(self, key: str) -> None:
        now = self._clock()
        st = self._state(key)
        st.consecutive_failures += 1
        st.failures_total += 1
        # half-open 里失败 = 试探失败，立刻重新 open；否则按连续失败次数判断
        if st.status == HALF_OPEN or st.consecutive_failures >= self._threshold:
            self._trip(st, now)

    def reset(self, key: str | None = None) -> None:
        """人工恢复：清掉指定 key（None = 全部）的熔断状态。"""
        if key is None:
            self._keys.clear()
            return
        self._keys.pop(key, None)

    # ---------------------------------------------------------------- 内部

    def _cooldown_elapsed(self, st: _KeyState) -> bool:
        if st.opened_at is None:
            return True
        return self._clock() - st.opened_at >= self._cooldown_s

    def _start_probe(self, st: _KeyState, now: float) -> None:
        st.probe_in_flight = True
        st.probe_started_at = now
        st.probes_total += 1

    def _trip(self, st: _KeyState, now: float) -> None:
        st.status = OPEN
        st.opened_at = now
        st.probe_in_flight = False
        st.probe_started_at = None
        st.trips_total += 1
