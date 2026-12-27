"""Durable local-only peer and reviewed receipt recovery. No transport addresses."""

import json
import secrets
from ..storage import worklog
from ..ontology import room_policy, media_assets
from .inbox import atomic, Stale


def remember(world, task, parts, trace, now):
    if not worklog.exists(world, "runtime_payloads"):
        return
    values=[]
    for p in parts:
        value=dict(kind=p.kind,content=p.content)
        if p.kind!="text":
            row=world.execute("SELECT version FROM media_assets WHERE id=? AND account_scope_id=?",(p.content,task.target.account)).fetchone()
            value["version"]=row[0] if row else None
        values.append(value)
    encoded = worklog.encode(values)
    with atomic(world):
        row = world.execute("SELECT trace_id,parts_json FROM runtime_payloads WHERE turn_id=?", (task.id,)).fetchone()
        if row and tuple(row) != (trace,encoded):
            raise Stale("已有预演分段，不能替换后继续投递。")
        world.execute("INSERT OR IGNORE INTO runtime_payloads VALUES(?,?,?,?,?,?)",
            (task.id,trace,encoded,now,task.target.signature,room_policy.read(world,task.target.room)[2]))


class SimulatedPeer:
    def __init__(self, world, clock, fault="normal"):
        if fault not in ("normal", "ack_lost", "decline", "timeout"):
            raise ValueError("未知模拟故障。")
        self.world, self.clock, self.fault = world, clock, fault

    def __call__(self, key, number, total):
        if self.fault == "timeout" and number == 1:
            return None, "unknown"
        with atomic(self.world):
            row = self.world.execute("SELECT content_digest FROM runtime_receipts WHERE delivery_key=? AND status='attempting'", (key,)).fetchone()
            if not row:
                raise Stale("分段凭据已失效。")
            outcome = "declined" if self.fault == "decline" and number == 1 else "simulated"
            saved = self.world.execute("SELECT content_digest,outcome FROM simulated_peer_receipts WHERE delivery_key=?", (key,)).fetchone()
            if saved and saved[0] != row[0]:
                raise Stale("模拟凭据对应不同分段。")
            self.world.execute("INSERT OR IGNORE INTO simulated_peer_receipts VALUES(?,?,?,?)", (key,row[0],outcome,self.clock()))
            outcome = saved[1] if saved else outcome
        return (None,"unknown") if self.fault == "ack_lost" and number == 1 else (key,outcome)


def recover(world, target, turn_id, expected_update, now):
    with atomic(world):
        target.channel(world)
        turn = world.execute("SELECT * FROM runtime_turns WHERE id=? AND account_scope_id=? AND group_scope_id=?",
                             (turn_id,target.account,target.room)).fetchone()
        if not turn or turn["updated_ms"] != expected_update or turn["status"] != "held":
            raise Stale("待核对任务已改变，请刷新。")
        saved = world.execute("SELECT * FROM runtime_payloads WHERE turn_id=?", (turn_id,)).fetchone()
        if not saved or saved["trace_id"] != turn["trace_id"]:
            raise Stale("未保存可验证的预演分段，请保留现场或放弃余段。")
        parts = json.loads(saved["parts_json"])
        recovered = 0
        rows = world.execute("SELECT * FROM runtime_receipts WHERE turn_id=? ORDER BY part_no",(turn_id,)).fetchall()
        for row in rows:
            if not 1 <= row["part_no"] <= len(parts):
                raise Stale("分段与保存的计划不符。")
            part = parts[row["part_no"]-1]
            if worklog.digest([part["kind"],part["content"]]) != row["content_digest"]:
                raise Stale("预演计划发生变化，不能恢复。")
            if row["status"] not in ("unknown","attempting"):
                continue
            proof = world.execute("SELECT * FROM simulated_peer_receipts WHERE delivery_key=?",(row["delivery_key"],)).fetchone()
            if proof and proof["content_digest"] == row["content_digest"]:
                world.execute("UPDATE runtime_receipts SET status=?,updated_ms=? WHERE delivery_key=?",(proof["outcome"],now,row["delivery_key"]))
                recovered += 1
        final = [r[0] for r in world.execute("SELECT status FROM runtime_receipts WHERE turn_id=? ORDER BY part_no",(turn_id,))]
        complete = len(final) == len(parts) == turn["part_count"] and all(s=="simulated" for s in final)
        reason = "recovered_simulated_receipts" if complete else "partial_or_unknown_receipts"
        world.execute("UPDATE runtime_turns SET status=?,reason=?,updated_ms=?,lease_token='',lease_until_ms=0 WHERE id=?",
                      ("simulated" if complete else "held",reason,now,turn_id))
        return dict(recovered=recovered,status="simulated" if complete else "held",reason=reason)


def _notify_confirmed(world, turn_id, now):
    """成功事件钩子只观察已提交的 confirmed 状态；记忆工作稿故障不影响投递回执落账。"""
    from . import memory_drafts
    try:
        return memory_drafts.on_delivery_confirmed(world, turn_id, now)
    except Exception:
        return None


def settle(world, task, now, *, key, outcome):
    """真实运输回执的落账入口；仅当队列判定本轮所有分段确认完成时发出成功事件。"""
    from . import queue
    state = queue.settle(world, task, now, key=key, outcome=outcome)
    if state == "confirmed":
        _notify_confirmed(world, task.id, now)
    return state


def confirm(world, task, now, *, key):
    """真实运输端明确确认一个分段；最后一段完成后才触发记忆工作稿，模拟回执不经过此入口。"""
    return settle(world, task, now, key=key, outcome="confirmed")


def resume(world, target, turn_id, expected_update, now):
    """Continue only unattempted parts of the exact, still-valid prepared reply."""
    from . import queue, worker
    with atomic(world):
        target.channel(world)
        turn=world.execute("SELECT * FROM runtime_turns WHERE id=? AND account_scope_id=? AND group_scope_id=?",
                           (turn_id,target.account,target.room)).fetchone()
        saved=world.execute("SELECT * FROM runtime_payloads WHERE turn_id=?",(turn_id,)).fetchone()
        if (not turn or not saved or turn["status"]!="held" or turn["updated_ms"]!=expected_update
                or saved["binding"]!=target.signature or saved["trace_id"]!=turn["trace_id"]
                or now<saved["created_ms"] or now>saved["created_ms"]+15*60000):
            raise Stale("分段已过期、绑定变化或任务已改变，不能继续。")
        head=queue._queue_head(world,target.room)
        if not head or head["id"]!=turn_id:
            raise Stale("需先核对本群更早的任务。")
        if room_policy.read(world,target.room)[2]!=saved["policy_basis"] or room_policy.effective(world,target.room)["paused"]:
            raise Stale("本群规则已变化，不能继续旧回复。")
        records=json.loads(saved["parts_json"])
        prior=world.execute("SELECT * FROM runtime_receipts WHERE turn_id=? ORDER BY part_no",(turn_id,)).fetchall()
        if len(prior)>=len(records):
            raise Stale("没有尚未尝试的分段。")
        for number,row in enumerate(prior,1):
            part=records[number-1]
            proof=world.execute("SELECT * FROM simulated_peer_receipts WHERE delivery_key=?",(row["delivery_key"],)).fetchone()
            if (row["part_no"]!=number or row["status"]!="simulated" or not proof or proof["outcome"]!="simulated"
                    or proof["content_digest"]!=row["content_digest"]
                    or worklog.digest([part["kind"],part["content"]])!=row["content_digest"]):
                raise Stale("已有分段尚未取得成功模拟证据，请先核对回执。")
        def validate(part):
            target.check(world)
            if room_policy.read(world,target.room)[2]!=saved["policy_basis"]:
                raise Stale("本群规则已变化。")
            if part.kind!="text":
                expected=next(p for p in records if p["kind"]==part.kind and p["content"]==part.content)
                asset=media_assets.asset(world,target.account,part.content,enabled=True)
                if asset["version"]!=expected.get("version") or asset["kind"]!=part.kind:
                    raise Stale("原素材已变化，不能继续旧分段。")
        parts=tuple(queue.Part(p["kind"],p["content"]) for p in records)
        for part in parts[len(prior):]:
            validate(part)
        token=secrets.token_hex(16)
        task=queue.Lease(target,turn_id,token,turn["attempts"],turn["msg_uid"],now+120000)
        world.execute("UPDATE runtime_turns SET status=?,lease_token=?,lease_until_ms=?,updated_ms=?,part_count=? WHERE id=?",
            ("delivering" if prior else "running",token,now+180000,now,len(parts),turn_id))
    return worker.rehearse(world,task,parts,turn["trace_id"],clock=lambda:now,
        receipt=SimulatedPeer(world,lambda:now),validate_part=validate,start_index=len(prior)+1)
