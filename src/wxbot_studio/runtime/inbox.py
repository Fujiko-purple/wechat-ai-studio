"""Bind exactly one receiver per room and advance only with committed history."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field

from ..access.ingest import ingest_messages
from ..access.tail import Discontinuity, Mark, Page
from ..context.grounding import resolve_scopes
from ..core import events
from ..pipeline.gate import evaluate_incoming
from ..ontology import room_policy
from ..storage import worklog


class Stale(ValueError):
    """Do not retry with the current scope or cursor."""


@contextmanager
def atomic(world):
    if world.in_transaction:
        raise RuntimeError("一次接收需要独立事务。")
    world.execute("BEGIN IMMEDIATE")
    try:
        yield
        world.commit()
    except BaseException:
        world.rollback()
        raise


@dataclass(frozen=True)
class Binding:
    account: int
    room: int
    signature: str
    group_key: str = field(repr=False)
    owner_key: str = field(repr=False)
    name: str = field(repr=False)

    @classmethod
    def select(cls, world, account, room):
        if (
            not all(type(n) is int and 0 < n < 2**63 for n in (account, room))
            or not resolve_scopes(
                world, account_scope_id=account, group_scope_id=room
            ).allowed
        ):
            raise Stale("账号、群或群授权已停用。")
        row = world.execute(
            """SELECT a.subject_wxid,g.wx_group_id,a.account_id,ag.version,a.display_name
               FROM account_groups ag JOIN accounts a ON a.scope_id=ag.account_scope_id
               JOIN groups g ON g.scope_id=ag.group_scope_id
               WHERE a.scope_id=? AND g.scope_id=? AND ag.state='active'
               AND a.enabled=1 AND g.enabled=1""",
            (account, room),
        ).fetchone()
        if not row or not all(str(v or "").strip() for v in row):
            raise Stale("账号身份、群标识或呼叫名称缺失。")
        return cls(
            account, room, worklog.digest([account, room, *row]), row[1], row[0], row[4]
        )

    def check(self, world):
        if Binding.select(world, self.account, self.room) != self:
            raise Stale("当前账号或群的绑定已改变。")

    def channel(self, world, stream_id=None):
        self.check(world)
        row = world.execute(
            "SELECT * FROM runtime_channels WHERE group_scope_id=?", (self.room,)
        ).fetchone()
        if (
            row is None
            or row["account_scope_id"] != self.account
            or row["binding"] != self.signature
            or (stream_id is not None and row["stream_id"] != stream_id)
        ):
            raise Stale("这组进度已绑定其他账号、群版本或消息来源。")
        return row


def begin(world, target: Binding, source, *, now, start=None):
    """On first start freeze the end of history, including the empty-stream case."""
    if (target.group_key, target.room) != (source.group_key, source.room):
        raise Stale("选择的群与来源不一致。")
    head = source.head() if start is None else start
    with atomic(world):
        target.check(world)
        world.execute(
            """INSERT INTO runtime_channels(group_scope_id, account_scope_id, binding,stream_id,
               baseline_seq,baseline_key,updated_ms) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(group_scope_id) DO NOTHING""",
            (
                target.room,
                target.account,
                target.signature,
                source.stream_id,
                head.seq,
                head.key,
                now,
            ),
        )
        saved = target.channel(world, source.stream_id)
    return Mark(saved["baseline_seq"], saved["baseline_key"])


def eligible(message, target, names, *, now, max_age_ms, policy=None):
    """Gate only eligibility and addressing. Semantic work always belongs to the planner."""
    if message.get("is_own") or message.get("sender_wxid") == target.owner_key:
        return "own"
    if not message.get("sender_wxid") or message.get("is_own") != 0:
        return "unverified"
    if not -5000 <= now - message["ts_ms"] <= max_age_ms:
        return "outside_window"
    if policy and policy["paused"]:
        return "paused"
    if policy and message["ts_ms"] <= policy["resume_after_ms"]:
        return "before_resume"
    decision = evaluate_incoming(
        message, reply_names=policy["names"] if policy else names,
        require_mention=policy["require_mention"] if policy else True,
    )
    return "queued" if decision.should_reply else "background"


def _verify_local_id(world, room, item):
    prior = world.execute("SELECT * FROM messages WHERE msg_uid=?", (item["msg_uid"],)).fetchone()
    if prior and any(prior[k] != item.get(k) for k in ("group_scope_id","sender_wxid","content","ts_ms","msg_type","quote_uid")):
        raise Discontinuity("已归档消息身份相同但正文或来源不同，未覆盖旧记录。")
    source_id = item.get("source_local_id")
    if not source_id:
        return
    other = world.execute(
        """SELECT 1 FROM messages WHERE group_scope_id=? AND source_local_id<>''
           AND source_local_id=? AND msg_uid<>? LIMIT 1""",
        (room, source_id, item["msg_uid"]),
    ).fetchone()
    if other:
        raise Discontinuity("已有来源标识指向不同内容，进度未移动。")


def receive(world, target: Binding, page: Page, *, now, names=(), max_age_ms=120000, enqueue=True, guard=None):
    if type(max_age_ms) is not int or not 1000 <= max_age_ms <= 3600000:
        raise ValueError("仅允许处理足够新鲜的群消息。")
    names = tuple(names or (target.name,))
    tally = Counter()
    with atomic(world):
        if guard:
            guard()
        channel = target.channel(world, page.stream_id)
        policy = room_policy.effective(world, target.room, names)
        cursor = Mark(channel["cursor_seq"], channel["cursor_key"])
        if page.after != cursor:
            raise Stale("接收进度已被其他进程推进，请重新读取。")
        if page.head.seq < cursor.seq or (not page.rows and page.head != cursor):
            raise Discontinuity("未能解释消息源进度。")
        for frame in page.rows:
            msg, point = frame.message, frame.mark
            if (
                msg.get("group_scope_id") != target.room
                or not cursor.seq < point.seq <= page.head.seq
                or (point.seq == page.head.seq and point != page.head)
            ):
                raise Discontinuity("接收批次的范围或顺序无效。")
            start = channel["baseline_seq"]
            if cursor.seq < start <= point.seq and (
                start != point.seq or point.key != channel["baseline_key"]
            ):
                raise Discontinuity("无法确认接收起点。")
            cursor = point
            _verify_local_id(world, target.room, msg)
            report = ingest_messages(world, [msg], now_ms=now)
            if (
                report.failed
                or report.conflict
                or report.inserted + report.duplicate != 1
            ):
                raise Discontinuity("消息身份冲突或写入不完整，整批保持原进度。")
            if report.duplicate:
                tally["duplicate"] += 1
                continue
            tally["received"] += 1
            action = (
                "backfill"
                if point.seq <= start
                else eligible(msg, target, names, now=now, max_age_ms=max_age_ms, policy=policy)
            )
            if action == "background" and enqueue:
                from .games.service import is_enabled_command
                if is_enabled_command(world, dict(msg, account_scope_id=target.account)):
                    action = "queued"
            if not enqueue and action == "queued":
                action = "background"
            tally[action] += 1
            if action == "queued":
                world.execute(
                    """INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,
                       status,created_ms,updated_ms) VALUES (?,?,?,?,'pending',?,?)""",
                    (target.account, target.room, msg["msg_uid"], point.seq, now, now),
                )
        if page.rows:
            world.execute(
                "UPDATE runtime_channels SET cursor_seq=?,cursor_key=?,updated_ms=? WHERE group_scope_id=?",
                (cursor.seq, cursor.key, now, target.room),
            )
    return tally


def poll(world, target, source, *, now, limit=500, names=(), max_age_ms=120000, enqueue=True, guard=None):
    if (target.room, target.group_key) != (source.room, source.group_key):
        raise Stale("消息来源与所选群不匹配。")
    row = target.channel(world, source.stream_id)
    page = source.page(
        Mark(row["cursor_seq"], row["cursor_key"]),
        Mark(row["baseline_seq"], row["baseline_key"]),
        limit=limit,
    )
    if page.rows:
        counts = receive(
            world, target, page, now=now, names=names, max_age_ms=max_age_ms, enqueue=enqueue, guard=guard
        )
        if counts["received"]:
            events.emit(
                "消息接收",
                "本群新消息已入库",
                account=target.account,
                room=target.room,
                metrics={
                    "新增": counts["received"],
                    "补历史": counts["backfill"],
                    "自己": counts["own"],
                    "待回复": counts["queued"],
                },
            )
    else:
        counts = Counter()
    return counts, not page.rows or page.rows[-1].mark == page.head
