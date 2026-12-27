"""Apply an operator's group rule and retire pending work in one transaction."""

from ..ontology import room_policy
from ..storage import worklog
from ..storage.schema_world import utc_now_iso
from .inbox import Binding, Stale, atomic


def save(world, account, room, value, basis, *, now):
    value = room_policy.validate(value)
    with atomic(world):
        Binding.select(world, account, room)
        before, settings, current = room_policy.read(world, room)
        if current != basis:
            raise Stale("本群设置已更新，请重新打开回复规则。")
        if settings.get("reply_policy") == value:
            return dict(value=value, basis=current, retired=0)
        settings["reply_policy"] = value
        if before["paused"] and not value["paused"]:
            settings["reply_resume_after_ms"] = now
        history = settings.get("reply_policy_history", [])
        if not isinstance(history, list):
            raise Stale("本群设置历史格式异常，请先核对。")
        settings["reply_policy_history"] = [*history[-19:],
            dict(at=utc_now_iso(), account=account, before=before, after=value)]
        world.execute(
            "UPDATE groups SET settings_json=?,updated_at=? WHERE scope_id=?",
            (worklog.encode(settings), utc_now_iso(), room),
        )
        retired = 0
        if world.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_turns'").fetchone():
            # A started segment needs receipt review. A generation result can be discarded.
            world.execute(
                """UPDATE runtime_receipts SET status='unknown',updated_ms=?
                   WHERE status='attempting' AND turn_id IN
                   (SELECT id FROM runtime_turns WHERE group_scope_id=? AND status='delivering')""",
                (now, room),
            )
            retired = world.execute(
                """UPDATE runtime_turns SET
                   status=CASE WHEN status='delivering' THEN 'held' ELSE 'skipped' END,
                   reason='room_policy_changed',lease_token='',lease_until_ms=0,updated_ms=?
                   WHERE group_scope_id=? AND status IN ('pending','running','delivering')""",
                (now, room),
            ).rowcount
    return dict(value=value, basis=worklog.digest(settings), retired=retired)
