"""Run the normal AI pipeline for an eligible message. Rehearsal passes only hashes to an in-memory peer."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from . import queue, media_intake, delivery
from .inbox import Stale
from ..core import events
from ..core.config import deep_merge
from ..pipeline.turn import TurnRequest, run_turn
from ..pipeline.trace import refresh
from ..pipeline import game_reply
from ..context import sticker_selection
from ..ontology import media_assets
import sqlite3
from .games import service as games
from ..storage.jobs import current_ms


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str = ""
    trace_id: str = ""
    result: object = field(default=None, repr=False)
    parts: int = 0


def _simulate(key, number, count):
    return key, "simulated"


def rehearse(
    world,
    task,
    parts,
    trace,
    *,
    clock=current_ms,
    receipt=_simulate,
    guard=None,
    lease_ms=180000,
    validate_part=None,
    start_index=1,
):
    state = "skipped"
    for n in range(start_index, len(parts) + 1):
        if guard:
            guard()
        key = queue.reserve(
            world, task, clock(), trace=trace, parts=parts, index=n, lease_ms=lease_ms
        )
        if key is None:
            return "skipped" if n == 1 else "held"
        try:
            if validate_part:
                validate_part(parts[n - 1])
            # No address, message or account is available to the rehearsal peer.
            received, outcome = receipt(key, n, len(parts))
        except Exception:
            received, outcome = None, "unknown"
        if outcome not in ("simulated", "declined"):
            outcome = "unknown"
        state = queue.settle(world, task, clock(), key=received, outcome=outcome)
        events.emit(
            "回复预演",
            "分段已模拟确认"
            if state in ("delivering", "simulated")
            else "分段需要核对",
            level="INFO" if state in ("delivering", "simulated") else "WARNING",
            trace=trace,
            metrics={"序号": f"{n}/{len(parts)}", "实发": 0},
        )
        if state != "delivering":
            break
    return state


def _shadow_deps(target, deps, names):
    cfg = deps.cfg
    if (
        cfg.get("bot.shadow_mode") is not True
        or cfg.get("bot.send_enabled") is not False
        or deps.account_scope_id not in (None, target.account)
    ):
        raise Stale("影子任务只接受当前账号和明确禁发的配置。")
    actual = list(names or (target.name,))
    if not all(isinstance(s, str) and s.strip() for s in actual):
        raise ValueError("请提供有效的群内称呼。")
    cfg = replace(
        cfg,
        raw=deep_merge(
            cfg.raw, dict(bot=dict(reply_names=actual, require_mention=True))
        ),
    )
    return replace(deps, cfg=cfg, account_scope_id=target.account)


def run_next(
    target,
    deps,
    *,
    clock=current_ms,
    names=(),
    max_age_ms=120000,
    lease_ms=180000,
    max_attempts=2,
    guard=None,
    receipt=_simulate,
    compose=None,
):
    """Run at most one turn. Idle, held, stale and failed are distinct outcomes."""
    worker = _shadow_deps(target, deps, names)
    with events.bind(worker.runtime, account=target.account, room=target.room):
        if guard:
            guard()
        world = worker.world
        task = queue.claim(
            world,
            target,
            now=clock(),
            max_age_ms=max_age_ms,
            lease_ms=lease_ms,
            max_attempts=max_attempts,
            guard=guard,
        )
        if task is None:
            head = queue._queue_head(world, target.room)
            if head and head["status"] == "held":
                return Outcome("held", head["reason"], head["trace_id"])
            return Outcome("idle")
        trace = ""
        def check_active():
            if guard:
                guard()
            if deps.guard:
                deps.guard()
            queue.load(world, task, clock())

        worker = replace(worker, guard=check_active)
        try:
            msg = queue.load(world, task, clock())
            events.emit("回复预演", "开始处理群内呼叫", metrics={"尝试": task.attempt})
            check_active()
            try:
                intake = media_intake.sync(worker.cfg, world, target.account, target.room,
                    limit=10, priority_uid=msg["msg_uid"], now_ms=clock())
            except (ValueError, OSError, sqlite3.Error):
                intake = {"status": "unavailable"}
            check_active()
            game = games.for_message(worker.cfg, world, msg, now_ms=clock())
            result = (game_reply.render(msg, game, worker, clock()) if game["handled"] else
                      run_turn(TurnRequest(msg, now_ms=msg["ts_ms"]), deps=worker))
            result.notes["media_intake"] = {k: intake[k] for k in ("status", "bound", "waiting", "failed") if k in intake}
            trace = result.trace.trace_id
            if guard:
                guard()
            if result.status != "replied" or not result.would_send:
                retry = (
                    result.reason_code
                    in {"provider_unavailable", "no_provider_available"}
                    and task.attempt < max_attempts
                    and clock() + 1000 < task.deadline
                )
                status = (
                    "pending"
                    if retry
                    else "skipped"
                    if result.status == "skipped"
                    else "failed"
                )
                queue.finish(
                    world,
                    task,
                    clock(),
                    status,
                    result.reason_code,
                    trace,
                    retry_ms=1000 if retry else 0,
                )
                if retry:
                    events.emit(
                        "回复预演",
                        "暂时无法完成，将在期限内重试",
                        level="WARNING",
                        trace=trace,
                    )
                return Outcome(status, result.reason_code, trace, result)
            parts = (
                tuple(compose(result))
                if compose
                else tuple(
                    queue.Part("text", text) for text in result.would_send_segments
                )
            )
            selected_media = {}
            if not compose and result.sticker:
                selection = sticker_selection.resolve(world, target.account, target.room, msg,
                    result.sticker["prepared"], result.sticker["choice"], now_ms=clock())
                if selection["status"] == "selected":
                    selected_media = dict(selection, kind="sticker")
                    parts += (queue.Part("sticker", selection["asset_id"]),)
                else:
                    result.notes["sticker"]["status"] = selection["status"]
            elif not compose and game.get("media_asset"):
                selected_media = dict(game["media_asset"], asset_id=game["media_asset"]["id"])
                try:
                    row = media_assets.asset(world, target.account, selected_media["asset_id"], enabled=True)
                    if row["version"] != selected_media["version"] or row["kind"] != selected_media["kind"]:
                        raise ValueError("changed")
                    parts += (queue.Part(row["kind"], row["id"]),)
                except ValueError:
                    selected_media = {}
                    result.notes["tarot_media"]["status"] = "changed"
            if (
                not parts
                or len(parts) > 32
                or any(not isinstance(p, queue.Part) for p in parts)
            ):
                raise ValueError("回复预演分段无效。")
        except Stale:
            raise
        except Exception:
            queue.finish(world, task, clock(), "failed", "generation_failed", trace)
            events.emit(
                "回复预演", "生成中断，已阻止本次分段", level="ERROR", trace=trace
            )
            return Outcome("failed", "generation_failed", trace)
        def validate_part(part):
            # reserve has already revalidated the lease and moved it to delivering.
            if guard:
                guard()
            if deps.guard:
                deps.guard()
            if part.kind == "text" or compose:
                return
            row = media_assets.asset(world, target.account, part.content, enabled=True)
            if row["version"] != selected_media.get("version") or row["kind"] != part.kind:
                raise ValueError("素材已变更")
            if result.sticker:
                check = sticker_selection.resolve(world, target.account, target.room, msg,
                    result.sticker["prepared"], result.sticker["choice"], now_ms=clock())
                if check["status"] != "selected":
                    raise ValueError("表情选择已失效")

        delivery.remember(world, task, parts, trace, clock())
        status = rehearse(
            world,
            task,
            parts,
            trace,
            clock=clock,
            receipt=receipt,
            guard=guard,
            lease_ms=lease_ms,
            validate_part=validate_part,
        )
        if status == "simulated" and result.sticker and selected_media:
            try:
                saved = sticker_selection.commit_simulation(world, target.account, target.room, msg,
                    result.sticker["prepared"], result.sticker["choice"], now_ms=clock())
                result.notes["sticker"]["status"] = saved["status"]
            except (ValueError, sqlite3.Error):
                result.notes["sticker"]["status"] = "record_failed"
        elif status == "simulated" and selected_media:
            result.notes["tarot_media"]["status"] = "simulated"
        elif selected_media:
            result.notes["sticker" if result.sticker else "tarot_media"]["status"] = status
        if deps.persist_trace:
            try:
                refresh(world, result.trace)
            except sqlite3.Error:
                result.notes["delivery_recording"] = "unavailable"
        return Outcome(
            status,
            result.reason_code if status == "simulated" else status,
            trace,
            result,
            len(parts),
        )
