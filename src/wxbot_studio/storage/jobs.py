"""storage.jobs · 持久化任务队列与租约。

状态：M0 实现（W1 分片 A，2026-12-10）。enqueue / claim / heartbeat / complete / fail 全部可用。

职责：
- background_jobs 的原子领取（BEGIN IMMEDIATE）、心跳续租、业务提交、失败退避
- lease_token 校验失败即放弃结果：旧 Worker 不得写入业务数据
- 时间口径：created_at / updated_at 用 UTC ISO 字符串（%Y-%m-%dT%H:%M:%SZ），
  其余 *_ms 用整数毫秒；本模块只做格式转换，不改字段语义

不做：
- 不在事务外把任务标记 done（母文档 §8.3）
- 不使用递增 ID 或时间戳作为租约凭证（母文档 §8.1）
- 不在本模块写业务数据：业务写入由调用方以 callable 形式交给 complete()
- 不自动重试：fail() 只把任务放回 pending 并算出下次可领取时间，由下一轮 claim() 领取

契约：docs/contracts/background-jobs.md；母文档 §8、§21 第 9 / 16 / 23 项
"""
from __future__ import annotations

import json
import random
import secrets
import sqlite3
from datetime import datetime, timezone

#: 后台任务类型：必须与 background_jobs.job_type 的 CHECK 完全一致（母文档 §5.5）。
JOB_TYPES = (
    "episode_build",
    "summary_roll",
    "curator_daily",
    "media_decode",
    "wiki_export",
)

#: 后台任务状态：必须与 background_jobs.status 的 CHECK 完全一致。
JOB_STATUSES = ("pending", "running", "done", "failed")

#: 退避基数：第 1 次失败后至少等 1 秒。
RETRY_BASE_MS = 1000
#: 退避倍数：按失败次数做 2 的幂次增长。
RETRY_BACKOFF_FACTOR = 2
#: 退避上限：单次最多等 10 分钟，避免任务被无限推迟。
RETRY_MAX_BACKOFF_MS = 600000
#: 抖动比例：在算出的退避上叠加 [0, base*比例) 的随机毫秒，避免同批任务同时回来抢锁。
RETRY_JITTER_RATIO = 0.2
#: last_error 长度上限：只存脱敏错误摘要，不写正文。
MAX_ERROR_TEXT_LEN = 500
#: 与 schema_world.utc_now_iso() 保持同一格式，不得引入第二种时间字符串表示。
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def current_ms() -> int:
    """当前 UTC Unix 毫秒。仅用于缺省时钟；需要可复现时由调用方注入 now_ms。"""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def ms_to_iso(ms: int) -> str:
    """整数毫秒 → UTC ISO 字符串（秒精度），与 schema_world.utc_now_iso 同格式。"""
    return datetime.fromtimestamp(int(ms) / 1000.0, timezone.utc).strftime(ISO_FORMAT)


def _as_int(value, name, *, minimum=None):
    """把时间/计数类参数收敛成 int；bool 不算合法整数。"""
    if isinstance(value, bool):
        raise ValueError(name + " 必须是整数，不接受布尔值")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(name + " 必须是整数，实际 " + repr(value))
    if minimum is not None and number < minimum:
        raise ValueError(name + " 必须 >= " + str(minimum) + "，实际 " + str(number))
    return number


def _require_text(value, name) -> str:
    """非空字符串校验：worker_id / lease_token / idempotency_key 共用。"""
    if not isinstance(value, str):
        raise ValueError(name + " 必须是字符串，实际 " + type(value).__name__)
    if not value.strip():
        raise ValueError(name + " 不得为空字符串")
    return value


def _row_dict(cursor, row):
    """把一行转成普通 dict；连接未设 Row 工厂时也能工作。"""
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    columns = [desc[0] for desc in (cursor.description or ())]
    return dict(zip(columns, tuple(row)))


def _rollback_quietly(conn) -> None:
    """回滚当前事务；事务已被业务代码提前结束时不再报错。"""
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _normalize_payload(payload_json) -> str:
    """payload_json 归一成 JSON 文本：接受 JSON 字符串或 dict/list，非法值抛 ValueError。"""
    if isinstance(payload_json, (dict, list)):
        try:
            return json.dumps(payload_json, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("payload_json 无法序列化为 JSON: " + str(exc))
    if not isinstance(payload_json, str):
        raise ValueError("payload_json 必须是 JSON 文本或 dict/list，实际 " + type(payload_json).__name__)
    try:
        json.loads(payload_json)
    except json.JSONDecodeError as exc:
        raise ValueError("payload_json 不是合法 JSON: " + str(exc))
    return payload_json


def _normalize_error(error_text) -> str:
    """错误摘要归一成截断后的字符串；dict/list 先序列化，便于以后放结构化错误码。"""
    if isinstance(error_text, (dict, list)):
        try:
            text = json.dumps(error_text, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("error_text 无法序列化为 JSON: " + str(exc))
    elif isinstance(error_text, str):
        text = error_text
    elif error_text is None:
        text = ""
    else:
        text = str(error_text)
    if len(text) > MAX_ERROR_TEXT_LEN:
        text = text[:MAX_ERROR_TEXT_LEN]
    return text


def _normalize_job_types(job_types):
    """领取时的任务类型过滤：None = 全部；其余必须是 JOB_TYPES 的子集且非单个字符串。"""
    if job_types is None:
        return None
    if isinstance(job_types, str):
        raise ValueError("job_types 必须是序列（列表里放 episode_build 这种），不能是单个字符串")
    types = []
    for job_type in job_types:
        if job_type not in JOB_TYPES:
            raise ValueError("未知 job_type: " + repr(job_type) + "，允许值 " + ", ".join(JOB_TYPES))
        if job_type not in types:
            types.append(job_type)
    return tuple(types)


def retry_delay_ms(attempts: int, *, rng=None) -> int:
    """第 attempts 次失败后应等待的毫秒数：指数退避 + 少量随机抖动。

    attempts 是已经发生的失败次数（claim 时已自增），第 1 次从 1s 起，封顶 RETRY_MAX_BACKOFF_MS。
    rng 可注入 random.Random(seed) 让测试可复现。
    """
    count = max(1, _as_int(attempts, "attempts"))
    base = RETRY_BASE_MS
    for _ in range(count - 1):
        if base >= RETRY_MAX_BACKOFF_MS:
            break
        base = base * RETRY_BACKOFF_FACTOR
    base = min(base, RETRY_MAX_BACKOFF_MS)
    jitter_max = int(base * RETRY_JITTER_RATIO)
    jitter = (rng or random).randint(0, jitter_max) if jitter_max > 0 else 0
    return int(base) + int(jitter)


def _lease_row(conn, job_id):
    """读取一条任务的租约相关字段（必须在事务内调用）。"""
    cursor = conn.execute(
        "SELECT id, status, attempts, max_attempts, lease_token, lease_until_ms"
        " FROM background_jobs WHERE id = ?",
        (_as_int(job_id, "job_id"),),
    )
    return _row_dict(cursor, cursor.fetchone())


def _lease_ok(row, lease_token: str, now_ms: int) -> bool:
    """租约是否仍然有效：任务在 running、token 一致、且租约未到期。"""
    if row is None:
        return False
    return (
        row["status"] == "running"
        and row["lease_token"] == lease_token
        and int(row["lease_until_ms"]) > int(now_ms)
    )


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def enqueue(conn, job_type, payload_json, idempotency_key, *, run_after_ms=0, max_attempts=3) -> int:
    """入队一条后台任务，返回任务 id；同 idempotency_key 重复入队返回既有 id。

    参数：
    - job_type：只能是 JOB_TYPES 之一，非法值抛 ValueError（先于 SQL，便于定位）
    - payload_json：JSON 文本（或 dict/list，按 key 排序序列化），非法 JSON 抛 ValueError
    - idempotency_key：业务唯一键，例如 episode_build:{group}:{start}:{end}:{algorithm_version}
    - run_after_ms：最早可领取的绝对 UTC 毫秒；0 表示不设时间约束
    - max_attempts：允许的最大尝试次数（含首次），必须 >= 1

    幂等：靠 background_jobs.idempotency_key UNIQUE 兜底。并发下另一方先写入成功时，
    本函数回读既有行返回它的 id，不新建第二行，也不会重置既有任务状态。
    """
    if job_type not in JOB_TYPES:
        raise ValueError("未知 job_type: " + repr(job_type) + "，允许值 " + ", ".join(JOB_TYPES))
    key = _require_text(idempotency_key, "idempotency_key")
    payload = _normalize_payload(payload_json)
    not_before = _as_int(run_after_ms, "run_after_ms", minimum=0)
    attempts_limit = _as_int(max_attempts, "max_attempts", minimum=1)
    now_iso = ms_to_iso(current_ms())
    try:
        cursor = conn.execute(
            "INSERT INTO background_jobs(job_type, payload_json, idempotency_key, status,"
            " attempts, max_attempts, run_after_ms, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (job_type, payload, key, "pending", attempts_limit, not_before, now_iso, now_iso),
        )
        return int(cursor.lastrowid)
    except sqlite3.IntegrityError:
        # 只有 idempotency_key 的唯一约束会让这里失败：回读既有 id，不新建。
        row = conn.execute(
            "SELECT id FROM background_jobs WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if row is None:
            raise
        return int(row[0])


def claim(conn, worker_id, now_ms, lease_ms, *, job_types=None):
    """原子领取一条任务；没有可领取任务时返回 None。

    单个 BEGIN IMMEDIATE 事务内依次完成：
      1. 选出 status=pending 且 run_after_ms<=now，或 status=running 且 lease_until_ms<now 的任务
         （第二类即租约过期回收，母文档 §21-9）
      2. 按 run_after_ms, id 排序取一条
      3. 更新为 running、attempts+1、新随机 lease_token（secrets.token_hex(16)）、
         locked_by、lease_until_ms、heartbeat_at_ms、updated_at
    提交后才允许调用方执行耗时工作（§8.1）。

    返回：该行 dict（含 job_id 与 id、lease_token、attempts、max_attempts、payload_json 等）；
          无可领取任务返回 None。
    """
    worker = _require_text(worker_id, "worker_id")
    now = _as_int(now_ms, "now_ms")
    lease = _as_int(lease_ms, "lease_ms", minimum=1)
    types = _normalize_job_types(job_types)
    if types is not None and not types:
        return None

    sql = (
        "SELECT id FROM background_jobs"
        " WHERE ((status = ? AND run_after_ms <= ?)"
        "        OR (status = ? AND lease_until_ms < ?))"
    )
    params = ["pending", now, "running", now]
    if types is not None:
        sql += " AND job_type IN (" + ", ".join("?" * len(types)) + ")"
        params.extend(types)
    sql += " ORDER BY run_after_ms, id LIMIT 1"

    token = secrets.token_hex(16)
    now_iso = ms_to_iso(now)
    lease_until = now + lease

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        job_id = int(row[0])
        conn.execute(
            "UPDATE background_jobs"
            " SET status = ?, attempts = attempts + 1, lease_token = ?,"
            " locked_by = ?, lease_until_ms = ?, heartbeat_at_ms = ?, updated_at = ?"
            " WHERE id = ?",
            ("running", token, worker, lease_until, now, now_iso, job_id),
        )
        cursor = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (job_id,))
        job = _row_dict(cursor, cursor.fetchone())
        conn.execute("COMMIT")
    except Exception:
        _rollback_quietly(conn)
        raise
    job["job_id"] = job["id"]
    return job


def heartbeat(conn, job_id, lease_token, now_ms, lease_ms) -> bool:
    """续租：成功返回 True，租约已失效返回 False（必须停止提交业务结果）。

    对应母文档 §8.2：UPDATE ... WHERE id=? AND status=running
    AND lease_token=? AND lease_until_ms > now_ms，rowcount==1 才算成功。
    """
    token = _require_text(lease_token, "lease_token")
    now = _as_int(now_ms, "now_ms")
    lease = _as_int(lease_ms, "lease_ms", minimum=1)
    cursor = conn.execute(
        "UPDATE background_jobs"
        " SET heartbeat_at_ms = ?, lease_until_ms = ?, updated_at = ?"
        " WHERE id = ? AND status = ? AND lease_token = ? AND lease_until_ms > ?",
        (now, now + lease, ms_to_iso(now), _as_int(job_id, "job_id"), "running", token, now),
    )
    return cursor.rowcount == 1


def complete(conn, job_id, lease_token, apply, *, now_ms=None) -> bool:
    """在租约有效时把业务结果与 done 状态一起提交；校验失败返回 False。

    执行顺序（§8.3，业务结果 / outbox / done 必须同事务）：
      BEGIN IMMEDIATE → 校验 id/status/lease_token/lease_until → apply(conn)
      → UPDATE status=done → COMMIT

    - 校验失败：ROLLBACK 并返回 False，绝不留下任何业务写入（§21-16）
    - apply 抛异常：ROLLBACK 后原样抛出；业务写入与 done 状态一起消失（§21-23）
    - apply(conn) 必须只使用传入的连接，不得自行 COMMIT/ROLLBACK，否则破坏原子性
    - now_ms 缺省取当前 UTC 毫秒；测试可注入固定时钟
    """
    token = _require_text(lease_token, "lease_token")
    if not callable(apply):
        raise ValueError("apply 必须可调用：apply(conn) 在事务内写业务数据")
    now = current_ms() if now_ms is None else _as_int(now_ms, "now_ms")
    job = _as_int(job_id, "job_id")

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _lease_row(conn, job)
        if not _lease_ok(row, token, now):
            _rollback_quietly(conn)
            return False
        apply(conn)
        # 防御性复核：BEGIN IMMEDIATE 已持有写锁，这里的条件必然成立；
        # 万一行数不为 1，宁可整体回滚，也不产出「业务已写、状态没变」的分离状态。
        cursor = conn.execute(
            "UPDATE background_jobs"
            " SET status = ?, last_error = ?, heartbeat_at_ms = ?, updated_at = ?"
            " WHERE id = ? AND status = ? AND lease_token = ? AND lease_until_ms > ?",
            ("done", "", now, ms_to_iso(now), job, "running", token, now),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("任务状态更新失败：租约在提交瞬间失效，业务写入已回滚")
        conn.execute("COMMIT")
        return True
    except Exception:
        _rollback_quietly(conn)
        raise


def fail(conn, job_id, lease_token, error_text, now_ms=None) -> str:
    """报告一次失败；返回 retry（已放回 pending 等退避）、failed（到上限）或 lost（租约失效）。

    校验租约（status=running、token 一致、未到期），不通过时不改任何行并返回 lost。
    校验通过后按 attempts 与 max_attempts 决定：
    - attempts <  max_attempts：置回 pending，清空 lease_token/locked_by/lease_until_ms，
      run_after_ms = now + 指数退避 + 随机抖动，返回 retry
    - attempts >= max_attempts：置 failed，写 last_error，返回 failed
    attempts 在 claim 时已自增，因此 max_attempts=3 表示总共尝试 3 次。
    """
    token = _require_text(lease_token, "lease_token")
    now = current_ms() if now_ms is None else _as_int(now_ms, "now_ms")
    job = _as_int(job_id, "job_id")
    error = _normalize_error(error_text)
    now_iso = ms_to_iso(now)

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _lease_row(conn, job)
        if not _lease_ok(row, token, now):
            _rollback_quietly(conn)
            return "lost"

        attempts = int(row["attempts"])
        limit = int(row["max_attempts"])
        if attempts < limit:
            delay = retry_delay_ms(attempts)
            conn.execute(
                "UPDATE background_jobs"
                " SET status = ?, run_after_ms = ?, lease_token = ?,"
                " locked_by = ?, lease_until_ms = 0, heartbeat_at_ms = ?,"
                " last_error = ?, updated_at = ?"
                " WHERE id = ? AND lease_token = ?",
                ("pending", now + delay, "", "", now, error, now_iso, job, token),
            )
            conn.execute("COMMIT")
            return "retry"

        conn.execute(
            "UPDATE background_jobs"
            " SET status = ?, lease_token = ?, lease_until_ms = 0,"
            " heartbeat_at_ms = ?, last_error = ?, updated_at = ?"
            " WHERE id = ? AND lease_token = ?",
            ("failed", "", now, error, now_iso, job, token),
        )
        conn.execute("COMMIT")
        return "failed"
    except Exception:
        _rollback_quietly(conn)
        raise


def get(conn, job_id):
    """读取一条任务（附 job_id 别名）；不存在返回 None。供测试与管理台使用。"""
    cursor = conn.execute(
        "SELECT * FROM background_jobs WHERE id = ?", (_as_int(job_id, "job_id"),)
    )
    job = _row_dict(cursor, cursor.fetchone())
    if job is not None:
        job["job_id"] = job["id"]
    return job


def count_by_status(conn):
    """各状态任务数 {status: count}，缺省补 0；供巡检与管理台使用。"""
    counts = {status: 0 for status in JOB_STATUSES}
    rows = conn.execute("SELECT status, COUNT(*) FROM background_jobs GROUP BY status").fetchall()
    for status, number in rows:
        counts[str(status)] = int(number)
    return counts
