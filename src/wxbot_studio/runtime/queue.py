"""Room-ordered turns. A lost model attempt can be recomputed. A started delivery cannot."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets

from .inbox import Binding, Stale, atomic
from ..storage.worklog import digest
from ..ontology import room_policy


@dataclass(frozen=True)
class Lease:
    target: Binding
    id: int
    token: str = field(repr=False)
    attempt: int
    uid: str
    deadline: int


@dataclass(frozen=True)
class Part:
    kind: str
    content: str = field(repr=False)

    def __post_init__(self):
        if (
            self.kind not in ("text", "sticker", "image")
            or not isinstance(self.content, str)
            or not self.content.strip()
        ):
            raise ValueError("分段内容无效。")


def _end(world, turn_id, now, status, reason, trace="", retry=0):
    world.execute(
        """UPDATE runtime_turns SET status=?,reason=?,lease_token='',lease_until_ms=0,
           updated_ms=?,trace_id=coalesce(nullif(?,''),trace_id),run_after_ms=? WHERE id=?""",
        (status, reason, now, trace, retry, turn_id),
    )


def _held(world, turn_id, now, reason):
    world.execute(
        """UPDATE runtime_receipts SET status='unknown',updated_ms=?
           WHERE turn_id=? AND status='attempting'""",
        (now, turn_id),
    )
    _end(world, turn_id, now, "held", reason)


def _queue_head(world, room):
    return world.execute(
        """SELECT t.*,m.ts_ms FROM runtime_turns t JOIN messages m ON m.msg_uid=t.msg_uid
           WHERE t.group_scope_id=? AND t.status IN ('pending','running','delivering','held')
           ORDER BY t.id LIMIT 1""",
        (room,),
    ).fetchone()


def claim(
    world, target: Binding, *, now, max_age_ms=120000, lease_ms=180000, max_attempts=2, guard=None
):
    """One active turn per group. Refuse to leapfrog a held or delayed turn."""
    if (
        not 1000 <= max_age_ms <= 3600000
        or not 1000 <= lease_ms <= 900000
        or not 1 <= max_attempts <= 5
    ):
        raise ValueError("回复期限、租约或重试次数无效。")
    with atomic(world):
        if guard:
            guard()
        target.channel(world)
        policy = room_policy.effective(world, target.room)
        if policy["paused"]:
            return None
        while row := _queue_head(world, target.room):
            if (
                row["status"] == "held"
                or row["run_after_ms"] > now
                or row["lease_until_ms"] > now
            ):
                return None
            if row["status"] == "delivering":
                _held(world, row["id"], now, "interrupted_delivery")
                return None
            if (row["status"]=="running" and world.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_payloads'").fetchone()
                    and world.execute("SELECT 1 FROM runtime_payloads WHERE turn_id=?",(row["id"],)).fetchone()):
                _held(world,row["id"],now,"prepared_reply_interrupted")
                return None
            last = world.execute(
                "SELECT max(updated_ms) FROM runtime_turns WHERE group_scope_id=? "
                "AND status IN ('simulated','confirmed')", (target.room,),
            ).fetchone()[0]
            if (policy["cooldown_seconds"] and last is not None
                    and row["ts_ms"] < last + policy["cooldown_seconds"] * 1000):
                _end(world, row["id"], now, "skipped", "room_cooldown")
                continue
            if row["attempts"] >= max_attempts:
                _end(world, row["id"], now, "failed", "attempts_exhausted")
                continue
            deadline = row["ts_ms"] + max_age_ms
            if now >= deadline or now < row["ts_ms"] - 5000:
                _end(world, row["id"], now, "skipped", "expired")
                continue
            task = Lease(
                target,
                row["id"],
                secrets.token_hex(16),
                row["attempts"] + 1,
                row["msg_uid"],
                deadline,
            )
            world.execute(
                """UPDATE runtime_turns SET lease_token=?,lease_until_ms=?,attempts=?,
                   updated_ms=?,status='running',reason='' WHERE id=?""",
                (task.token, now + lease_ms, task.attempt, now, task.id),
            )
            return task
    return None


def _check(world, task, now, status):
    task.target.channel(world)
    row = world.execute(
        """SELECT * FROM runtime_turns WHERE id=? AND group_scope_id=? AND account_scope_id=?
           AND status=? AND lease_token=? AND lease_until_ms>? AND msg_uid=?""",
        (
            task.id,
            task.target.room,
            task.target.account,
            status,
            task.token,
            now,
            task.uid,
        ),
    ).fetchone()
    if row is None:
        raise Stale("本轮已失去处理权，丢弃迟到结果。")
    return row


def load(world, task, now):
    _check(world, task, now, "running")
    row = world.execute(
        """SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?""",
        (task.uid, task.target.room),
    ).fetchone()
    if not row or not row["sender_wxid"] or row["sender_wxid"] == task.target.owner_key:
        raise Stale("原始发言者已无法核实。")
    return dict(row, account_scope_id=task.target.account, is_own=0)


def finish(world, task, now, status, reason, trace="", *, retry_ms=0):
    if status not in ("skipped", "failed", "pending") or (
        status == "pending" and not 1 <= retry_ms <= 600000
    ):
        raise ValueError("任务退出状态无效。")
    with atomic(world):
        _check(world, task, now, "running")
        _end(
            world,
            task.id,
            now,
            status,
            reason,
            trace,
            now + retry_ms if status == "pending" else 0,
        )


def reserve(world, task, now, *, trace, parts, index, lease_ms):
    """Commit the intent *before* leaving the process. Return a stable key for this exact part."""
    if (
        not trace
        or not 1 <= index <= len(parts) <= 32
        or not 1000 <= lease_ms <= 900000
    ):
        raise ValueError("分段位置或回复记录缺失。")
    with atomic(world):
        row = _check(world, task, now, "running" if index == 1 else "delivering")
        if room_policy.effective(world, task.target.room)["paused"]:
            if index == 1:
                _end(world, task.id, now, "skipped", "room_paused", trace)
            else:
                _held(world, task.id, now, "room_paused")
            return None
        if now >= task.deadline:
            if index == 1:
                _end(world, task.id, now, "skipped", "expired", trace)
            else:
                _held(world, task.id, now, "expired_between_parts")
            return None
        if index > 1 and (row["trace_id"] != trace or row["part_count"] != len(parts)):
            raise Stale("分段与原回复不一致。")
        receipts = world.execute(
            "SELECT part_no,content_digest,status FROM runtime_receipts WHERE turn_id=? ORDER BY part_no",
            (task.id,),
        ).fetchall()
        if len(receipts) != index - 1 or any(
            saved["part_no"] != n
            or saved["status"] not in ("confirmed", "simulated")
            or saved["content_digest"]
            != digest([parts[n - 1].kind, parts[n - 1].content])
            for n, saved in enumerate(receipts, 1)
        ):
            raise Stale("有未确认或变化的分段，不能继续。")
        part = parts[index - 1]
        key = digest(["reply-part-v1", task.target.signature, task.uid, index])
        world.execute(
            """INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
               VALUES (?,?,?,?,?,'attempting',?)""",
            (task.id, index, part.kind, digest([part.kind, part.content]), key, now),
        )
        world.execute(
            """UPDATE runtime_turns SET status='delivering',trace_id=?,part_count=?,
               lease_until_ms=?,updated_ms=? WHERE id=?""",
            (trace, len(parts), now + lease_ms, now, task.id),
        )
        return key


def settle(world, task, now, *, key, outcome):
    """No implicit success. Stop the queue if acceptance is unknown or only partial."""
    with atomic(world):
        row = _check(world, task, now, "delivering")
        previous = world.execute(
            """SELECT part_no,delivery_key FROM runtime_receipts
               WHERE turn_id=? AND status='attempting'""",
            (task.id,),
        ).fetchone()
        if not previous:
            raise Stale("这份回执已经处理过。")
        if key != previous["delivery_key"] or outcome not in (
            "simulated",
            "confirmed",
            "declined",
        ):
            _held(world, task.id, now, "unknown_receipt")
            return "held"
        world.execute(
            "UPDATE runtime_receipts SET status=?,updated_ms=? WHERE delivery_key=?",
            (outcome, now, key),
        )
        if outcome == "declined":
            state = "held" if previous["part_no"] > 1 else "failed"
            _end(world, task.id, now, state, "part_declined")
            return state
        mixed = world.execute(
            "SELECT 1 FROM runtime_receipts WHERE turn_id=? AND status<>? LIMIT 1",
            (task.id, outcome),
        ).fetchone()
        if mixed:
            _held(world, task.id, now, "mixed_receipts")
            return "held"
        if row["part_count"] == previous["part_no"]:
            _end(world, task.id, now, outcome, "all_parts_acknowledged")
            return outcome
        return "delivering"


def abandon(world, target, turn_id, *, now, expected_update):
    """Explicitly close a reviewed hold, never replay already attempted content."""
    with atomic(world):
        target.channel(world)
        row = _queue_head(world, target.room)
        if (
            not row
            or row["id"] != turn_id
            or row["status"] != "held"
            or row["updated_ms"] != expected_update
        ):
            raise Stale("队列已经变化，请重新查看待核对记录。")
        _end(world, turn_id, now, "skipped", "operator_closed_without_retry")
