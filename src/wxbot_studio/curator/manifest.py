"""Manual governance windows. Read the message stream, never infer coverage from the clock."""

from __future__ import annotations

from ..core.message_text import visible as message_view

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256

from ..context.grounding import resolve_scopes
from ..ontology.draft_policy import digest

MAX_BATCHES = 8
BATCH_MESSAGES = 40
BATCH_CHARS = 12000
VERSION = "manual-preview-6"
BUDGETS = {
    "standard": dict(
        calls=12, tokens=100_000, seconds=120, total_tokens=240_000, total_seconds=600
    ),
    "extended": dict(
        calls=28, tokens=240_000, seconds=360, total_tokens=600_000, total_seconds=1200
    ),
}
MODEL = "cn:deepseek-v4.1-flash"
ACCOUNT = "account"
LABELS = {"local": "本地体检", MODEL: "DeepSeek 4.1 Flash", ACCOUNT: "使用账号分阶段设置"}


class Problem(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


def authorize(world, account, room):
    if not all(type(key) is int and 0 < key < 2**63 for key in (account, room)):
        raise Problem("请选择账号与群")
    resolved = resolve_scopes(world, account_scope_id=account, group_scope_id=room)
    if not resolved.allowed:
        raise Problem("账号与群的授权已失效，请重新选择。", 403)
    return resolved.scope_set


def _date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Problem("请选择有效的整理起止日") from None
    if parsed.isoformat() != value or parsed.year < 1970:
        raise Problem("日期应为年、月、日")
    return parsed


def parameters(payload, tz, since, models):
    mode, model = payload.get("mode"), payload.get("model")
    depth = payload.get("depth", "standard")
    if not isinstance(depth, str) or depth not in BUDGETS:
        raise Problem("请选择标准或深入调查")
    if type(payload.get("recover", False)) is not bool:
        raise Problem("恢复选项无效")
    if model == "local":
        depth = "standard"
    if (
        mode not in ("range", "incremental", "catalog")
        or not isinstance(model, str)
        or model not in models
    ):
        raise Problem("请选择可用的范围与模型")
    task = payload.get("task")
    if not isinstance(task, str) or not 1 <= len(task.strip()) <= 1200:
        raise Problem("请输入 1 到 1200 字的任务说明")
    batches = payload.get("batches", 3)
    if type(batches) is not int or not 1 <= batches <= MAX_BATCHES:
        raise Problem(f"一次可处理 1 至 {MAX_BATCHES} 批")
    obj = payload.get("object")
    if obj is not None and (type(obj) is not int or not 0 < obj < 2**63):
        raise Problem("请重新选择引用的知识")
    parent = payload.get("parent", "")
    if parent is None:
        parent = ""
    if not isinstance(parent, str) or len(parent) > 80:
        raise Problem("无效的上次任务")
    if mode == "catalog":
        return dict(
            task=task.strip(),
            model=model,
            model_label=LABELS[model],
            mode=mode,
            parent=parent,
            object=obj,
            batches=1,
            from_date="",
            to_date="",
            begin=0,
            end=2**62,
            depth=depth,
            budget=BUDGETS[depth].copy(),
            version=VERSION,
            workbench_version=1,
        )
    start = payload.get("start")
    if mode == "incremental":
        if obj:
            raise Problem("指定对象的专项核对请选择日期范围，不占用全群增量进度。")
        if since:
            if start and start != since:
                raise Problem(
                    f"本群的增量起点是 {since}，检查其他日期请切换到日期范围。"
                )
            start = since
        if not start:
            raise Problem("首次增量整理请先指定起点。")
    left, right = _date(start), _date(payload.get("end"))
    if left > right or right > datetime.now(tz).date():
        raise Problem("开始日须早于或等于结束日，结束日不能晚于今天。")

    def midnight(day):
        return int(datetime.combine(day, time.min, tzinfo=tz).timestamp() * 1000)

    return dict(
        task=task.strip(),
        model=model,
        model_label=LABELS[model],
        mode=mode,
        parent=parent,
        object=obj,
        batches=batches,
        from_date=left.isoformat(),
        to_date=right.isoformat(),
        begin=midnight(left),
        end=midnight(right + timedelta(days=1)),
        depth=depth,
        budget=BUDGETS[depth].copy(),
        version=VERSION,
        workbench_version=1,
    )


COLUMNS = """m.msg_uid, m.group_scope_id, m.sender_wxid, m.sender_name, m.msg_type,
             m.ts_ms, m.quote_uid, m.content, EXISTS(
                SELECT 1 FROM accounts a WHERE a.subject_wxid=m.sender_wxid AND m.sender_wxid<>''
             ) AS robot"""


@dataclass(frozen=True)
class Piece:
    uid: str
    stamp: str
    part: int
    parts: int
    text: str
    sender: str
    ts: int
    quote: str
    robot: bool

    def reference(self):
        return self.uid, self.stamp, self.part

    def prompt(self, label, tz, labels):
        return dict(
            ref=label,
            sender=self.sender,
            time=datetime.fromtimestamp(self.ts / 1000, tz).isoformat(),
            robot=self.robot,
            quote=labels.get(self.quote, ""),
            part=self.part + 1,
            parts=self.parts,
            text=self.text,
        )


def source(world, room, uid):
    return world.execute(
        "SELECT "
        + COLUMNS
        + " FROM messages m WHERE m.group_scope_id=? AND m.msg_uid=?",
        (room, uid),
    ).fetchone()


def member_actors(world, scope):
    # A display name, a matching alias, or an account bot must never be resolved as the subject.
    sql = """
    SELECT m.object_id AS member, m.wxid, COALESCE(NULLIF(TRIM(g.group_nickname),''),m.display_name) AS name,
        g.version AS group_version, o.version AS version
    FROM group_members g JOIN members m ON m.object_id=g.member_object_id JOIN objects o ON o.id=m.object_id
    WHERE g.group_scope_id=? AND g.active=1 AND o.status='active' AND o.scope_id=?
        AND m.scope_id=o.scope_id AND o.object_type='member' AND TRIM(COALESCE(m.wxid,''))<>''
        AND m.wxid=TRIM(m.wxid) AND m.wxid<>TRIM(m.display_name) AND m.wxid<>TRIM(g.group_nickname)
        AND NOT EXISTS (SELECT 1 FROM accounts a WHERE a.subject_wxid=m.wxid)
    ORDER BY m.object_id
    """
    return {
        r["member"]: dict(r)
        for r in world.execute(sql, (scope.group_scope_id, scope.global_scope_id))
    }


def verify_batch(world, scope, batch, *, subject=None, roster=None):
    authorize(world, scope.account_scope_id, scope.group_scope_id)
    roles = {}
    if subject is not None:
        people = member_actors(world, scope)
        if subject not in people or digest(list(people.values())) != roster:
            raise Problem("复查涉及的成员身份有变化，请重新预览。", 409)
        speakers = {r["wxid"]: i for i, r in people.items()}
    for part in batch:
        row = source(world, scope.group_scope_id, part.uid)
        if row is None or source_stamp(row) != part.stamp:
            raise Problem("所选消息或发言身份发生变化，请重新预览。", 409)
        if subject is not None:
            oid = speakers.get(row["sender_wxid"])
            roles[part.uid] = (
                "机器人"
                if row["robot"]
                else "本次选中成员"
                if oid == subject
                else "其他已核对成员"
                if oid
                else "身份未核"
            )
    return roles


def source_stamp(row):
    """旧数据包的可见正文改变后必须重新预览。普通消息沿用原来的指纹。"""
    view = message_view(row["content"])
    if view.kind == "plain":
        return digest(dict(row))
    return digest([dict(row), "visible", view.kind, view.text])


def catalog_sources(world, scope, spec):
    """Explicit preview-only source selection, bounded to one complete visible batch."""
    rows = world.execute(
        "SELECT " + COLUMNS + " FROM messages m WHERE m.group_scope_id=? AND m.ts_ms<? "
        "AND EXISTS(SELECT 1 FROM object_sources os JOIN objects o ON o.id=os.object_id "
        "WHERE os.msg_uid=m.msg_uid AND o.scope_id=? AND o.status='active' "
        "AND (o.object_type!='chapter' OR EXISTS(SELECT 1 FROM chapters ch JOIN objects parent ON parent.id=ch.work_object_id "
        "WHERE ch.object_id=o.id AND parent.scope_id=o.scope_id AND parent.status='active')) "
        "AND (? IS NULL OR o.id=?)) ORDER BY m.ts_ms DESC,m.msg_uid LIMIT 129",
        (scope.group_scope_id, spec["end"], scope.group_scope_id, spec.get("object"), spec.get("object")),
    ).fetchall()
    selected, chars = [], 0
    for row in rows[:128]:
        text = message_view(row["content"]).text
        if row["robot"] or not text.strip() or len(selected) >= 32 or chars + len(text) > BATCH_CHARS:
            continue
        selected.append(Piece(row["msg_uid"], source_stamp(row), 0, 1, text,
                              (row["sender_name"] or "群成员")[:80], row["ts_ms"], row["quote_uid"], False))
        chars += len(text)
    return selected, dict(selected=len(selected), scanned=min(len(rows), 128),
                         excluded=min(len(rows), 128) - len(selected), more=len(rows) > 128)


def part_count(chars):
    return max(1, (chars + BATCH_CHARS - 1) // BATCH_CHARS)


def collect(world, scope, spec, covered, *, sender=None):
    """Bound memory by the selected batches. All eligible items contribute to the confirmation."""
    sql = (
        "SELECT "
        + COLUMNS
        + " FROM messages m WHERE m.group_scope_id=? AND ts_ms>=? AND ts_ms<? "
    )
    params = [scope.group_scope_id, spec["begin"], spec["end"]]
    if sender is not None:
        # Daily previews have an independent, server-resolved exact author. Ordinary governance
        # still receives the whole authorized range, regardless of sender and message type.
        sql += (
            " AND m.sender_wxid=? AND m.msg_type='text' AND length(trim(m.content))>0 "
        )
        params.append(sender)
    stream = world.execute(sql + "ORDER BY ts_ms, msg_uid", params)
    batches = []
    used = total = eligible = selected = completed = eligible_parts = 0
    signature = sha256()
    full = False
    for row in stream:
        total += 1
        uid, raw = row["msg_uid"], message_view(row["content"]).text
        stamp = source_stamp(row)
        parts = part_count(len(raw))
        pending = [i for i in range(parts) if (uid, stamp, i) not in covered]
        signature.update(digest([stamp, pending]).encode())
        if not pending:
            continue
        eligible += 1
        eligible_parts += len(pending)
        if full:
            continue
        picked = 0
        for i in pending:
            text = raw[i * BATCH_CHARS : (i + 1) * BATCH_CHARS]
            if (
                not batches
                or len(batches[-1]) >= BATCH_MESSAGES
                or used + len(text) > BATCH_CHARS
            ):
                if len(batches) == spec["batches"]:
                    full = True
                    break
                batches.append([])
                used = 0
            batches[-1].append(
                Piece(
                    uid,
                    stamp,
                    i,
                    parts,
                    text,
                    (row["sender_name"] or "群成员")[:80],
                    row["ts_ms"],
                    row["quote_uid"],
                    bool(row["robot"]),
                )
            )
            picked += 1
            used += len(text)
        selected += int(picked > 0)
        completed += int(picked == len(pending))
    return batches, dict(
        total=total,
        eligible=eligible,
        selected=selected,
        remaining=eligible - completed,
        eligible_parts=eligible_parts,
        signature=signature.hexdigest(),
    )
