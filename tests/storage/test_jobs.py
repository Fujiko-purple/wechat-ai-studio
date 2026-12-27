"""tests.storage · 后台任务队列与租约测试。

覆盖母文档 §21 第 9 / 16 / 23 项，以及 §8.1–§8.4 的入队、幂等、领取、心跳、
退避重试与业务提交原子性。

可直接运行：python tests/storage/test_jobs.py
"""
from __future__ import annotations

import json
import random
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.storage import db, jobs, schema_world  # noqa: E402

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _now():
    """测试用的逻辑时钟，基准取当前 UTC 毫秒（与 complete/fail 的缺省时钟同源）。"""
    return jobs.current_ms()


def _open_world():
    """建一个临时 world.db 并初始化到最新 Schema。"""
    d = scratch_dir(prefix="wxbot-studio-jobs-")
    path = d / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    schema_world.ensure_global_scope(conn)
    return conn, path


def _write_outbox(conn, aggregate_id="1"):
    """模拟业务写入：任务完成时同事务写 outbox 事件（§8.3）。"""
    conn.execute(
        "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type,"
        " aggregate_version, created_at) VALUES(?, ?, ?, ?, ?)",
        ("object", aggregate_id, "upsert", 1, "2026-12-10T00:00:00Z"),
    )


def _outbox_count(conn):
    return int(conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0])


def _job_count(conn):
    return int(conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0])


def test_enqueue_claim_complete_sets_done():
    """正常入队 → 领取 → 完成：状态变 done，业务数据与 outbox 一起落地。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "episode_build", {"group_scope_id": 7}, "episode_build:7:0:100:v1")

        fresh = jobs.get(conn, job_id)
        assert fresh["status"] == "pending", "新任务应为 pending，实际 " + str(fresh["status"])
        assert fresh["attempts"] == 0
        assert fresh["lease_token"] == ""
        assert json.loads(fresh["payload_json"]) == {"group_scope_id": 7}
        assert ISO_RE.match(fresh["created_at"]), "created_at 必须是 UTC ISO，实际 " + fresh["created_at"]
        assert ISO_RE.match(fresh["updated_at"]), "updated_at 必须是 UTC ISO，实际 " + fresh["updated_at"]

        claimed = jobs.claim(conn, "worker-a", now, 30000)
        assert claimed is not None, "应有可领取任务"
        assert claimed["job_id"] == claimed["id"] == job_id
        assert claimed["status"] == "running"
        assert claimed["attempts"] == 1
        assert claimed["locked_by"] == "worker-a"
        assert len(claimed["lease_token"]) == 32, "lease_token 应为 token_hex(16)"
        assert claimed["lease_until_ms"] == now + 30000
        assert claimed["heartbeat_at_ms"] == now
        assert json.loads(claimed["payload_json"]) == {"group_scope_id": 7}

        assert jobs.claim(conn, "worker-b", now, 30000) is None, "已被领走且未过期的任务不应被再次领取"

        ok = jobs.complete(conn, job_id, claimed["lease_token"], _write_outbox, now_ms=now + 1000)
        assert ok is True, "租约有效时 complete 应返回 True"
        after = jobs.get(conn, job_id)
        assert after["status"] == "done", "完成后状态应为 done，实际 " + str(after["status"])
        assert _outbox_count(conn) == 1, "业务写入应已提交"
        assert after["heartbeat_at_ms"] == now + 1000
        assert jobs.claim(conn, "worker-c", now + 999999, 30000) is None, "done 的任务不得被再次领取"
    finally:
        conn.close()


def test_duplicate_idempotency_key_keeps_single_row():
    """重复 idempotency_key 不产生第二行，且不重置既有任务状态。"""
    conn, path = _open_world()
    try:
        now = _now()
        first = jobs.enqueue(conn, "summary_roll", "{}", "summary_roll:g1:2026-12-10")
        second = jobs.enqueue(conn, "summary_roll", {"ignored": True}, "summary_roll:g1:2026-12-10",
                              run_after_ms=now + 5000)
        assert first == second, "重复入队应返回既有 id"
        assert _job_count(conn) == 1, "重复入队不得新建第二行"
        row = jobs.get(conn, first)
        assert row["run_after_ms"] == 0, "重复入队不得改动既有 run_after_ms，实际 " + str(row["run_after_ms"])
        assert json.loads(row["payload_json"]) == {}, "重复入队不得覆盖既有 payload"
        assert row["status"] == "pending"
    finally:
        conn.close()


def test_all_job_types_match_schema_check():
    """JOB_TYPES 必须与 background_jobs.job_type 的 CHECK 完全一致（否则插入被拒绝）。"""
    conn, path = _open_world()
    try:
        for index, job_type in enumerate(jobs.JOB_TYPES):
            job_id = jobs.enqueue(conn, job_type, "{}", "type-check:" + str(index))
            assert job_id > 0
        assert _job_count(conn) == len(jobs.JOB_TYPES)
    finally:
        conn.close()


def test_enqueue_rejects_invalid_arguments():
    """非法 job_type / payload / idempotency_key / max_attempts 一律抛 ValueError。"""
    conn, path = _open_world()
    try:
        cases = [
            ("未知 job_type", lambda: jobs.enqueue(conn, "not_a_job", "{}", "k1")),
            ("坏 JSON", lambda: jobs.enqueue(conn, "episode_build", "{not json", "k2")),
            ("空幂等键", lambda: jobs.enqueue(conn, "episode_build", "{}", "  ")),
            ("max_attempts=0", lambda: jobs.enqueue(conn, "episode_build", "{}", "k3", max_attempts=0)),
            ("负 run_after_ms", lambda: jobs.enqueue(conn, "episode_build", "{}", "k4", run_after_ms=-1)),
        ]
        for name, call in cases:
            try:
                call()
            except ValueError:
                continue
            raise AssertionError(name + " 应抛 ValueError")
        assert _job_count(conn) == 0, "被拒绝的入队不得留下任何行"
    finally:
        conn.close()


def test_expired_lease_takeover_rejects_stale_worker():
    """§21-9 / §21-16：租约过期后 B 接管，A 的心跳与 complete 都失败，且不写业务数据。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "media_decode", "{}", "media_decode:msg-1")
        stale = jobs.claim(conn, "worker-a", now, 1000)
        assert stale is not None and stale["attempts"] == 1
        stale_token = stale["lease_token"]

        assert jobs.claim(conn, "worker-b", now + 500, 1000) is None, "租约未到期时不得被接管"

        taken = jobs.claim(conn, "worker-b", now + 2000, 1000)
        assert taken is not None, "租约过期后应可被接管（§21-9）"
        assert taken["job_id"] == job_id
        assert taken["locked_by"] == "worker-b"
        assert taken["attempts"] == 2, "每次领取都应自增 attempts"
        assert taken["lease_token"] != stale_token, "接管必须换新的随机 lease_token"

        assert jobs.heartbeat(conn, job_id, stale_token, now + 2500, 1000) is False, "旧 token 心跳必须失败"
        assert jobs.complete(conn, job_id, stale_token, _write_outbox, now_ms=now + 2500) is False, \
            "旧 token 不得提交业务结果（§21-16）"
        assert _outbox_count(conn) == 0, "被拒绝的 complete 不得留下业务写入"
        assert jobs.get(conn, job_id)["status"] == "running", "被拒绝的 complete 不得改状态"
        assert jobs.fail(conn, job_id, stale_token, "stale worker", now + 2500) == "lost", \
            "旧 token 报告失败应为 lost"
        assert jobs.get(conn, job_id)["status"] == "running", "lost 不得改动任务行"

        assert jobs.complete(conn, job_id, taken["lease_token"], _write_outbox, now_ms=now + 2600) is True
        assert jobs.get(conn, job_id)["status"] == "done"
        assert _outbox_count(conn) == 1
    finally:
        conn.close()


def test_heartbeat_extends_lease():
    """心跳把 lease_until_ms 往后推；到期后心跳失败、任务可被接管。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "wiki_export", "{}", "wiki_export:1")
        held = jobs.claim(conn, "worker-a", now, 1000)
        assert held is not None
        token = held["lease_token"]

        assert jobs.heartbeat(conn, job_id, token, now + 800, 1000) is True
        row = jobs.get(conn, job_id)
        assert row["lease_until_ms"] == now + 1800, "心跳应把租约推到 now+lease_ms，实际 " + str(row["lease_until_ms"])
        assert row["heartbeat_at_ms"] == now + 800
        assert ISO_RE.match(row["updated_at"])
        assert jobs.claim(conn, "worker-b", now + 1000, 1000) is None, "续租后不应被提前接管"

        assert jobs.heartbeat(conn, job_id, token, now + 1800, 1000) is False, "到期时刻不满足 lease_until_ms > now"
        assert jobs.heartbeat(conn, job_id, "f" * 32, now + 900, 1000) is False, "错误 token 必须失败"
    finally:
        conn.close()


def test_fail_retries_with_exponential_backoff():
    """可重试失败：置回 pending、run_after_ms 推后，且到期前 claim 取不到。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "curator_daily", "{}", "curator_daily:2026-12-10", max_attempts=5)
        first = jobs.claim(conn, "worker-a", now, 30000)
        assert first is not None and first["attempts"] == 1

        outcome = jobs.fail(conn, job_id, first["lease_token"], "timeout: upstream 504", now)
        assert outcome == "retry", "未到上限时应返回 retry，实际 " + str(outcome)
        row = jobs.get(conn, job_id)
        assert row["status"] == "pending"
        assert row["attempts"] == 1
        assert row["lease_token"] == "", "退回 pending 应清空 lease_token"
        assert row["locked_by"] == "", "退回 pending 应清空 locked_by"
        assert row["lease_until_ms"] == 0
        assert row["last_error"] == "timeout: upstream 504"
        delay1 = row["run_after_ms"] - now
        assert delay1 >= jobs.RETRY_BASE_MS, "首次退避至少 1s，实际 " + str(delay1)
        assert delay1 <= jobs.RETRY_BASE_MS * (1 + jobs.RETRY_JITTER_RATIO), \
            "首次退避不得超过基数*(1+抖动比例)，实际 " + str(delay1)

        assert jobs.claim(conn, "worker-b", row["run_after_ms"] - 1, 30000) is None, \
            "退避未到期时不得被领取"
        due = row["run_after_ms"]
        second = jobs.claim(conn, "worker-b", due, 30000)
        assert second is not None, "退避到期后应可领取"
        assert second["attempts"] == 2

        assert jobs.fail(conn, job_id, second["lease_token"], "timeout again", due) == "retry"
        row2 = jobs.get(conn, job_id)
        delay2 = row2["run_after_ms"] - due
        # 抖动会让单次比较不严格翻倍，因此比较退避基数：第 2 次 >= 2*基数，且比第 1 次更久。
        assert delay2 >= jobs.RETRY_BASE_MS * jobs.RETRY_BACKOFF_FACTOR, \
            "第二次退避的基数应翻倍，" + str(delay1) + " → " + str(delay2)
        assert delay2 > delay1, "退避应递增，" + str(delay1) + " → " + str(delay2)
    finally:
        conn.close()


def test_fail_marks_failed_at_max_attempts():
    """§21-9：attempts 达到 max_attempts 后 fail 返回 failed 并留下 last_error。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "media_decode", "{}", "media_decode:msg-2", max_attempts=2)

        first = jobs.claim(conn, "worker-a", now, 30000)
        assert first is not None and first["attempts"] == 1
        assert jobs.fail(conn, job_id, first["lease_token"], "decode error 1", now) == "retry"

        due = jobs.get(conn, job_id)["run_after_ms"]
        second = jobs.claim(conn, "worker-a", due, 30000)
        assert second is not None and second["attempts"] == 2
        outcome = jobs.fail(conn, job_id, second["lease_token"], "decode error 2", due)
        assert outcome == "failed", "达到 max_attempts 应返回 failed，实际 " + str(outcome)

        row = jobs.get(conn, job_id)
        assert row["status"] == "failed"
        assert row["attempts"] == row["max_attempts"] == 2
        assert row["last_error"] == "decode error 2"
        assert row["lease_token"] == ""
        assert jobs.claim(conn, "worker-b", due + 10 ** 9, 30000) is None, "failed 任务不得被再次领取"
        assert jobs.fail(conn, job_id, second["lease_token"], "again", due + 10 ** 9) == "lost"
    finally:
        conn.close()


def test_complete_rolls_back_business_data_on_apply_error():
    """§21-23：apply 抛异常时业务写入与 done 状态一起回滚。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "episode_build", "{}", "episode_build:9:0:1:v1")
        held = jobs.claim(conn, "worker-a", now, 30000)
        assert held is not None
        before_updated_at = jobs.get(conn, job_id)["updated_at"]

        def boom(c):
            _write_outbox(c, "1")
            _write_outbox(c, "2")
            raise RuntimeError("模拟业务写入后失败")

        raised = False
        try:
            jobs.complete(conn, job_id, held["lease_token"], boom, now_ms=now + 100)
        except RuntimeError:
            raised = True
        assert raised, "apply 抛异常应向上抛出（不得吞掉）"

        assert _outbox_count(conn) == 0, "业务写入必须随事务回滚"
        row = jobs.get(conn, job_id)
        assert row["status"] == "running", "done 状态必须一起回滚，实际 " + str(row["status"])
        assert row["updated_at"] == before_updated_at, "rollback 不得改动 updated_at"
        assert conn.in_transaction is False, "异常后不得留下悬挂事务"

        assert jobs.complete(conn, job_id, held["lease_token"], _write_outbox, now_ms=now + 200) is True
        assert jobs.get(conn, job_id)["status"] == "done"
        assert _outbox_count(conn) == 1, "回滚后的成功提交只应留下一条业务数据"
    finally:
        conn.close()


def test_complete_does_not_run_apply_when_lease_invalid():
    """租约过期时 complete 直接返回 False，apply 一次都不执行。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "summary_roll", "{}", "summary_roll:g2:2026-12-10")
        held = jobs.claim(conn, "worker-a", now, 1000)
        assert held is not None

        calls = []

        def spy(c):
            calls.append(1)
            _write_outbox(c)

        assert jobs.complete(conn, job_id, held["lease_token"], spy, now_ms=now + 1000) is False
        assert calls == [], "校验失败时不得调用 apply"
        assert _outbox_count(conn) == 0
        assert jobs.complete(conn, job_id, "0" * 32, spy, now_ms=now + 1) is False, "错误 token 必须失败"
        assert calls == []
    finally:
        conn.close()


def test_complete_uses_current_clock_by_default():
    """complete 省略 now_ms 时用当前 UTC 毫秒，真实租约可以正常提交。"""
    conn, path = _open_world()
    try:
        job_id = jobs.enqueue(conn, "wiki_export", "{}", "wiki_export:now")
        held = jobs.claim(conn, "worker-a", jobs.current_ms(), 60000)
        assert held is not None
        assert jobs.complete(conn, job_id, held["lease_token"], _write_outbox) is True
        assert jobs.get(conn, job_id)["status"] == "done"
    finally:
        conn.close()


def test_claim_filters_by_job_type():
    """job_types 过滤只领取指定类型；空过滤不领取任何任务；非法类型抛 ValueError。"""
    conn, path = _open_world()
    try:
        now = _now()
        episode_id = jobs.enqueue(conn, "episode_build", "{}", "episode_build:a")
        wiki_id = jobs.enqueue(conn, "wiki_export", "{}", "wiki_export:a")

        got = jobs.claim(conn, "worker-a", now, 30000, job_types=["wiki_export"])
        assert got is not None and got["job_id"] == wiki_id, "应只领取 wiki_export"
        assert jobs.claim(conn, "worker-a", now, 30000, job_types=["wiki_export"]) is None
        assert jobs.claim(conn, "worker-a", now, 30000, job_types=[]) is None, "空过滤不应领取任何任务"
        rest = jobs.claim(conn, "worker-a", now, 30000)
        assert rest is not None and rest["job_id"] == episode_id

        try:
            jobs.claim(conn, "worker-a", now, 30000, job_types=["not_a_job"])
        except ValueError:
            pass
        else:
            raise AssertionError("非法 job_types 应抛 ValueError")
    finally:
        conn.close()


def test_claim_orders_by_run_after_then_id():
    """领取顺序按 run_after_ms, id；未到期任务不被提前领取。"""
    conn, path = _open_world()
    try:
        now = _now()
        late_id = jobs.enqueue(conn, "episode_build", "{}", "order:late", run_after_ms=now + 3000)
        soon_b_id = jobs.enqueue(conn, "episode_build", "{}", "order:soon-b", run_after_ms=now + 1000)
        soon_c_id = jobs.enqueue(conn, "episode_build", "{}", "order:soon-c", run_after_ms=now + 1000)

        assert jobs.claim(conn, "worker-a", now, 30000) is None, "全部未到期时不应领取到任务"

        first = jobs.claim(conn, "worker-a", now + 5000, 30000)
        second = jobs.claim(conn, "worker-a", now + 5000, 30000)
        third = jobs.claim(conn, "worker-a", now + 5000, 30000)
        got = [first["job_id"], second["job_id"], third["job_id"]]
        assert got == [soon_b_id, soon_c_id, late_id], "应按 run_after_ms, id 升序领取，实际 " + str(got)
        assert jobs.claim(conn, "worker-a", now + 5000, 30000) is None
    finally:
        conn.close()


def test_claim_rejects_bad_lease_and_worker():
    """lease_ms <= 0、空 worker_id 必须抛 ValueError，不得静默领取。"""
    conn, path = _open_world()
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "episode_build", "{}", "bad-lease")
        for name, call in [
            ("lease_ms=0", lambda: jobs.claim(conn, "worker-a", now, 0)),
            ("空 worker_id", lambda: jobs.claim(conn, "  ", now, 1000)),
        ]:
            try:
                call()
            except ValueError:
                continue
            raise AssertionError(name + " 应抛 ValueError")
        row = jobs.get(conn, job_id)
        assert row["status"] == "pending", "被拒绝的领取不得改动任务"
        assert jobs.count_by_status(conn)["pending"] == 1
    finally:
        conn.close()


def test_two_connections_only_one_worker_wins():
    """两个独立连接（模拟两个 Worker 进程）只有一个能领到同一任务，状态跨连接可见。"""
    conn, path = _open_world()
    other = db.connect(path)
    try:
        now = _now()
        job_id = jobs.enqueue(conn, "media_decode", "{}", "concurrent:1")
        first = jobs.claim(conn, "worker-a", now, 30000)
        second = jobs.claim(other, "worker-b", now, 30000)
        assert first is not None, "先到的 Worker 应领到任务"
        assert second is None, "后到的 Worker 不得领到同一任务（§21 并发写不串）"
        assert jobs.get(other, job_id)["locked_by"] == "worker-a"

        assert jobs.complete(other, job_id, first["lease_token"], _write_outbox, now_ms=now + 1) is True
        assert _outbox_count(conn) == 1
        assert jobs.get(conn, job_id)["status"] == "done"
    finally:
        other.close()
        conn.close()


def test_retry_delay_grows_and_is_capped():
    """retry_delay_ms：按次数翻倍、带抖动、封顶，且同 seed 可复现。"""
    first = jobs.retry_delay_ms(1, rng=random.Random(0))
    third = jobs.retry_delay_ms(3, rng=random.Random(0))
    base1 = jobs.RETRY_BASE_MS
    base3 = jobs.RETRY_BASE_MS * jobs.RETRY_BACKOFF_FACTOR ** 2
    jitter1 = int(base1 * jobs.RETRY_JITTER_RATIO)
    jitter3 = int(base3 * jobs.RETRY_JITTER_RATIO)
    assert base1 <= first <= base1 + jitter1, "第 1 次退避应在 [基数, 基数+抖动] 内，实际 " + str(first)
    assert base3 <= third <= base3 + jitter3, "第 3 次退避应翻两番，实际 " + str(third)
    assert third > first
    capped = jobs.retry_delay_ms(1000, rng=random.Random(0))
    limit = jobs.RETRY_MAX_BACKOFF_MS * (1 + jobs.RETRY_JITTER_RATIO)
    assert jobs.RETRY_MAX_BACKOFF_MS <= capped <= limit, "退避必须封顶，实际 " + str(capped)
    assert jobs.retry_delay_ms(2, rng=random.Random(7)) == jobs.retry_delay_ms(2, rng=random.Random(7)), \
        "同 seed 应可复现"


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
