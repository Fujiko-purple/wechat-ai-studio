"""access.ingest · 消息入库（world.db 的唯一消息写入口）。

状态：M0 实现（W4 分片 A）。只写 messages + outbox_events 两张表。

职责：
- ingest_messages(world, rows, now_ms=...)：一个事务内按 msg_uid 查重、写新消息，
  并在同一事务写 outbox_events（母文档 §7.1：业务数据与 outbox 必须同事务提交）
- 已存在且 group_scope_id 相同 -> duplicate（不写任何东西，不算失败）
- 已存在但 group_scope_id 不同 -> conflict（§5.3.1-2：停止自动合并，如实上报，绝不覆盖）
- IngestReport：inserted / duplicate / conflict / failed + 明细（各上限 MAX_DETAILS 条）

不做：
- 不实现发送、不回写 v3、不建新表、不改消息身份算法（身份算法在 access.normalize）
- 不在 audit_logs 放不下时硬塞审计行，也不为它新建表（见 AUDIT_NOTE）
- 不做跨库事务：index.db 由 IndexSyncer 按 outbox 游标消费（AGENTS 铁律 2）
- 不在事务外写 outbox、也不在 outbox 未写成的状态下提交业务数据（§7.1）

契约：docs/contracts/access-event.md；docs/contracts/outbox-sync.md；母文档 §5.3、§7.1
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Mapping

from wxbot_studio.access.normalize import IDENTITY_VERSION_NUMBER
from wxbot_studio.access.wechat_io import MESSAGE_COLUMNS

#: 报告里每类明细最多留多少条（够定位问题，又不会把报告撑爆）。
MAX_DETAILS = 20

#: 身份冲突的审计去向说明。audit_logs 的 target_object_id 是 NOT NULL 且 REFERENCES objects(id)，
#: 消息身份冲突没有「对象行」可指，因此本模块只上报、不写审计行；要落审计必须由 owner 决定
#: 扩展审计表或加审计对象类型（那是架构变更，按 AGENTS 铁律 5 必须走 ADR），本波不为它建新表。
AUDIT_NOTE = (
    "身份冲突未写入 audit_logs：其 target_object_id 为 NOT NULL REFERENCES objects(id)，"
    "消息级冲突没有对象行可指；按 §5.3.1-2 只上报、不覆盖，等 owner 决定是否走 ADR 扩审计表"
)

#: INSERT 语句按 MESSAGE_COLUMNS 拼一次（列名写死在 access.wechat_io，避免两处漂移）。
INSERT_MESSAGES_SQL = (
    "INSERT INTO messages(" + ", ".join(MESSAGE_COLUMNS) + ")"
    " VALUES(" + ", ".join("?" for _ in MESSAGE_COLUMNS) + ")"
)

INSERT_OUTBOX_SQL = (
    "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type,"
    " aggregate_version, created_at) VALUES(?, ?, ?, ?, ?)"
)

#: 失败原因码（稳定字符串，测试与日志都按它断言）。
REASON_MISSING_UID = "missing_msg_uid"
REASON_BAD_SCOPE = "bad_group_scope_id"
REASON_BAD_TS = "bad_ts_ms"
REASON_BAD_IDENTITY_VERSION = "identity_version_mismatch"
REASON_BAD_MEDIA_META = "bad_media_meta_json"
REASON_INSERT = "insert_error"


@dataclass
class IngestReport:
    """一批消息入库的结果。

    inserted   真正写进 messages（并写了 outbox 事件）的条数
    duplicate  已存在且同群：不写任何东西，不算失败（幂等的正常表现）
    conflict   已存在但跨群：停止自动合并，明细见 conflicts（不覆盖、不发 outbox）
    failed     校验失败或写库失败的条数（明细见 failures）
    """

    inserted: int = 0
    duplicate: int = 0
    conflict: int = 0
    failed: int = 0
    conflicts: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    audit_note: str = AUDIT_NOTE

    @property
    def total(self) -> int:
        """本批输入的条数。"""
        return self.inserted + self.duplicate + self.conflict + self.failed

    @property
    def auto_merge_blocked(self) -> bool:
        """是否有身份冲突（True 表示调用方必须停下来人工看，不能继续合并）。"""
        return self.conflict > 0

    def as_dict(self) -> dict:
        """便于写日志/上报的扁平结构。"""
        return {
            "inserted": self.inserted,
            "duplicate": self.duplicate,
            "conflict": self.conflict,
            "failed": self.failed,
            "total": self.total,
            "auto_merge_blocked": self.auto_merge_blocked,
            "conflicts": list(self.conflicts),
            "failures": list(self.failures),
            "audit_note": self.audit_note,
        }


def _now_iso(now_ms) -> str:
    """摄入时间戳（ISO-8601 UTC）。now_ms 支持整数、可调用对象或 None（取当前时间）。

    时钟一律从参数注入：测试要固定时间，生产不该依赖本函数的隐含时钟。
    """
    if now_ms is None:
        ms = int(time.time() * 1000)
    elif callable(now_ms):
        ms = int(now_ms())
    else:
        ms = int(now_ms)
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_mapping(row):
    """把一行输入统一成 Mapping；tuple/list 按 MESSAGE_COLUMNS 顺序解释（便于直接喂测试数据）。"""
    if isinstance(row, Mapping):
        return row
    if hasattr(row, "keys"):  # sqlite3.Row
        return {k: row[k] for k in row.keys()}
    seq = list(row)
    return {name: seq[i] for i, name in enumerate(MESSAGE_COLUMNS) if i < len(seq)}


def _prepare(row, default_created_at):
    """校验并补齐一行消息，返回 (值元组, None) 或 (None, (原因码, 细节))。

    校验口径（宁可 failed 也不要写坏身份）：
    - msg_uid / group_scope_id / ts_ms 必须合法
    - identity_version 必须等于当前 IDENTITY_VERSION_NUMBER：
      §5.3.1-7 禁止静默批量改既有 msg_uid，遇到别的版本只能拒绝并上报，由 owner 决定迁移
    """
    data = _as_mapping(row or {})
    msg_uid = str(data.get("msg_uid") or "").strip()
    if not msg_uid:
        return None, (REASON_MISSING_UID, "msg_uid 为空或缺失")
    try:
        scope_id = int(data.get("group_scope_id"))
    except (TypeError, ValueError):
        return None, (REASON_BAD_SCOPE, "group_scope_id 不是整数：" + repr(data.get("group_scope_id")))
    if scope_id <= 0:
        return None, (REASON_BAD_SCOPE, "group_scope_id 必须为正整数：" + repr(scope_id))
    try:
        ts_ms = int(data.get("ts_ms"))
    except (TypeError, ValueError):
        return None, (REASON_BAD_TS, "ts_ms 不是整数毫秒：" + repr(data.get("ts_ms")))
    if ts_ms <= 0:
        return None, (REASON_BAD_TS, "ts_ms 必须为正整数：" + repr(ts_ms))

    version = data.get("identity_version", IDENTITY_VERSION_NUMBER)
    try:
        version_num = int(version)
    except (TypeError, ValueError):
        return None, (REASON_BAD_IDENTITY_VERSION, "identity_version 不是整数：" + repr(version))
    if version_num != IDENTITY_VERSION_NUMBER:
        return None, (
            REASON_BAD_IDENTITY_VERSION,
            "identity_version=" + str(version_num) + " 与当前算法 " + str(IDENTITY_VERSION_NUMBER)
            + " 不一致；按 §5.3.1-7 拒绝静默改写，需先做审计映射",
        )

    media_meta = data.get("media_meta_json", "{}")
    if isinstance(media_meta, Mapping):
        media_meta_json = json.dumps(media_meta, ensure_ascii=False, sort_keys=True)
    else:
        media_meta_json = str(media_meta or "{}")
        try:
            json.loads(media_meta_json)
        except ValueError as exc:
            return None, (REASON_BAD_MEDIA_META, "media_meta_json 不是合法 JSON：" + str(exc))

    values = {
        "msg_uid": msg_uid,
        "server_id": data.get("server_id"),
        "group_scope_id": scope_id,
        "sender_wxid": str(data.get("sender_wxid") or ""),
        "sender_name": str(data.get("sender_name") or ""),
        "msg_type": str(data.get("msg_type") or "text"),
        "content": str(data.get("content") or ""),
        "raw_payload": str(data.get("raw_payload") or "{}"),
        "media_meta_json": media_meta_json,
        "quote_uid": str(data.get("quote_uid") or ""),
        "ts_ms": ts_ms,
        "parse_version": int(data.get("parse_version") or 1),
        "identity_version": version_num,
        "source_local_id": str(data.get("source_local_id") or ""),
        "created_at": str(data.get("created_at") or default_created_at),
    }
    return tuple(values[name] for name in MESSAGE_COLUMNS), None


def _record_conflict(report, *, msg_uid, existing_scope_id, new_scope_id, row):
    """记一条身份冲突明细（上限 MAX_DETAILS，超出只计数）。"""
    report.conflict += 1
    if len(report.conflicts) < MAX_DETAILS:
        report.conflicts.append(
            {
                "msg_uid": msg_uid,
                "existing_group_scope_id": int(existing_scope_id),
                "new_group_scope_id": int(new_scope_id),
                "source_local_id": str(row.get("source_local_id") or ""),
                "ts_ms": int(row.get("ts_ms") or 0),
                "action": "stopped_auto_merge",
            }
        )


def _ingest_one(world, row, report, stamp):
    """处理单行：duplicate / conflict / insert(failed)。"""
    # 失败明细里的 msg_uid 只做「能取就取」：取不到也不影响判定，报告不该因为记日志而再抛。
    try:
        row_uid = str(_as_mapping(row or {}).get("msg_uid") or "")
    except Exception:
        row_uid = ""
    values, error = _prepare(row, stamp)
    if error is not None:
        reason, detail = error
        report.failed += 1
        if len(report.failures) < MAX_DETAILS:
            report.failures.append(
                {
                    "msg_uid": row_uid,
                    "reason": reason,
                    "detail": detail,
                }
            )
        return
    data = dict(zip(MESSAGE_COLUMNS, values))
    msg_uid = data["msg_uid"]
    new_scope = data["group_scope_id"]

    existing = world.execute(
        "SELECT group_scope_id FROM messages WHERE msg_uid = ?", (msg_uid,)
    ).fetchone()
    if existing is not None:
        existing_scope = int(existing[0])
        if existing_scope == new_scope:
            # 同一条消息重放：幂等的正常表现，不写任何东西。
            report.duplicate += 1
            return
        # §5.3.1-2：同一身份落到不同群 -> 停止自动合并，不覆盖、不发 outbox。
        _record_conflict(
            report,
            msg_uid=msg_uid,
            existing_scope_id=existing_scope,
            new_scope_id=new_scope,
            row=data,
        )
        return

    # messages 与 outbox 必须同事务（§7.1），单行再用 savepoint 兜住「写了一半」的情况。
    world.execute("SAVEPOINT wxbot_ingest_row")
    try:
        world.execute(INSERT_MESSAGES_SQL, values)
        world.execute(INSERT_OUTBOX_SQL, ("message", msg_uid, "upsert", 1, stamp))
        world.execute("RELEASE wxbot_ingest_row")
        report.inserted += 1
    except Exception as exc:
        world.execute("ROLLBACK TO wxbot_ingest_row")
        world.execute("RELEASE wxbot_ingest_row")
        report.failed += 1
        if len(report.failures) < MAX_DETAILS:
            report.failures.append(
                {
                    "msg_uid": msg_uid,
                    "reason": REASON_INSERT,
                    "detail": type(exc).__name__ + ": " + str(exc),
                }
            )


def ingest_messages(world, rows, *, now_ms=None) -> IngestReport:
    """把一批已归一化的消息写进 world.db（幂等）。

    幂等语义：同一批跑第二次 -> inserted=0、duplicate=N（不产生重复消息、不产生重复 outbox 事件）。
    事务边界：整批一个事务（调用方若已开事务则用 savepoint 收口，SQLite 不支持嵌套 BEGIN）。
    失败语义：单行写库失败只回滚该行（savepoint）并计入 failed；异常从 _prepare 之外冒出时
              整批回滚并向上抛（宁可整批重来，也不要留下「业务数据写了、outbox 没写」的状态）。
    不做：不发送、不判断业务优先级、不动 index.db。
    """
    if world is None:
        raise ValueError("ingest_messages 需要 world 连接")
    report = IngestReport()
    stamp = _now_iso(now_ms)
    own_tx = not world.in_transaction
    if own_tx:
        world.execute("BEGIN IMMEDIATE")
    else:
        world.execute("SAVEPOINT wxbot_ingest")
    try:
        for row in rows or ():
            _ingest_one(world, row, report, stamp)
        if own_tx:
            world.execute("COMMIT")
        else:
            world.execute("RELEASE wxbot_ingest")
    except Exception:
        if own_tx:
            if world.in_transaction:
                world.execute("ROLLBACK")
        else:
            world.execute("ROLLBACK TO wxbot_ingest")
            world.execute("RELEASE wxbot_ingest")
        raise
    return report
