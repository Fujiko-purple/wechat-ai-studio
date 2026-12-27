"""Resolve one approved change against its audit snapshot and the current authority."""

from __future__ import annotations

from dataclasses import dataclass
import json

from . import archival, draft_policy as policy, proposals, repo


class Unverified(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Change:
    proposal: dict
    obj: dict
    evidence: dict
    seq: int


def _landing(world, proposal, meta):
    audits = world.execute(
        "SELECT * FROM audit_logs WHERE proposal_id=? LIMIT 2", (proposal["id"],)
    ).fetchall()
    if len(audits) != 1:
        raise Unverified("unsupported", "无法通过唯一的审批记录定位实际写入的知识。")
    audit = audits[0]
    oid, version = audit["target_object_id"], audit["to_version"]
    base, target = proposal["base_version"], proposal["target_object_id"]
    kind, action, payload = meta["kind"], proposal["action_type"], proposal["payload"]
    created = action == "create_object"
    if not (
        audit["actor_type"] in ("owner", "admin")
        and audit["action"] == action
        and audit["actor_id"] == proposal["reviewed_by"]
        and audit["from_version"] == base
        and version == (base or 0) + 1
        and audit["reverted_from"] is None
        and (
            target is None and base is None
            if created
            else oid == target and base is not None
        )
        and not world.execute(
            "SELECT 1 FROM audit_logs WHERE reverted_from=?", (audit["id"],)
        ).fetchone()
    ):
        raise Unverified("stale", "审批记录、写入目标或版本已变化，请核对修订历史。")
    archived = action == "archive_object"
    obj = repo.get_object(world, oid, allow_archived=archived)
    after = json.loads(audit["after_json"])
    if not (
        obj
        and obj["scope_id"] == meta["group"]
        and obj["object_type"] == kind
        and obj["version"] == version == after["version"]
        and after["id"] == oid
        and after["scope_id"] == meta["group"]
        and after["object_type"] == kind
        and after["status"] == obj["status"] == ("archived" if archived else "active")
        and after["fields"]["object_id"] == oid
        and after["fields"]
        == dict(
            world.execute(
                f"SELECT * FROM {repo.SUBTYPE_TABLES[kind]} WHERE object_id=?", (oid,)
            ).fetchone()
        )
    ):
        raise Unverified(
            "stale", "知识已归档、改版或内容与审批记录不一致，无法验证原版本。"
        )
    if archived:
        return oid, obj
    trial_hash = after.get("changes", {}).get("trial_digest")
    diff = proposal["diff"]
    if trial_hash and trial_hash != policy.digest(
        [diff.get("queries"), diff.get("trial")]
    ):
        raise Unverified("unsupported", "送审时的试查记录与审批时不一致。")
    previous = json.loads(audit["before_json"]) if not created else {}
    old = (
        {k: previous["fields"][k] for k in payload.get("fields", {})}
        if not created
        else {}
    )
    if meta["exact"] != policy.digest([old, payload]) or any(
        obj[k] != v for k, v in payload.get("fields", {}).items()
    ):
        raise Unverified("stale", "原提案内容与审批记录不一致，无法复测。")
    if (
        action == "add_alias"
        and not world.execute(
            "SELECT 1 FROM aliases WHERE scope_id=? AND target_object_id=? AND alias=? AND match_mode='exact'",
            (meta["group"], oid, payload["alias"]),
        ).fetchone()
    ):
        raise Unverified("stale", "批准的别名已变化，无法验证当时的提案。")
    for relation, (parent, expected) in meta["dependencies"].items():
        if (
            relation == "author"
            and not world.execute(
                "SELECT 1 FROM group_members WHERE group_scope_id=? AND member_object_id=? AND active=1",
                (meta["group"], parent),
            ).fetchone()
        ):
            raise Unverified("stale", "作者与本群的关联已变化。")
        dep = repo.get_object(world, parent)
        if (
            not dep
            or dep["scope_id"]
            not in (meta["group"], meta["account"], repo.global_scope_id(world))
            or dep["version"] != expected
            or obj[relation + "_object_id"] != parent
        ):
            raise Unverified("stale", "关联知识的版本或归属已变化，请重新核对。")
    return oid, obj


def _sources(world, pid, meta, oid):
    rows = world.execute(
        "SELECT pe.msg_uid, pe.evidence_role, pe.excerpt, "
        "EXISTS(SELECT 1 FROM object_sources os WHERE os.object_id=? AND os.msg_uid=pe.msg_uid) AS linked "
        "FROM proposal_evidence pe WHERE pe.proposal_id=?",
        (oid, pid),
    ).fetchall()
    original = policy._evidence(world, meta["group"], [r["msg_uid"] for r in rows])
    hashes = {r["msg_uid"]: policy.digest(dict(r, robot=0)) for r in original}
    excerpts = {
        r["msg_uid"]: r["content"][: proposals.EXCERPT_MAX_CHARS] for r in original
    }
    if hashes != meta["source_hashes"] or any(
        not r["linked"]
        or r["evidence_role"] != "support"
        or excerpts[r["msg_uid"]] != r["excerpt"]
        for r in rows
    ):
        raise Unverified("stale", "直接证据缺失、变更或没有关联到目标，未执行复测。")
    return {r["msg_uid"]: r["ts_ms"] for r in original}


def _resolve(world, pid):
    if type(pid) is not int or not 0 < pid < 2**63:
        raise Unverified("unsupported", "提案编号无效。")
    proposal = proposals.get(world, pid)
    if proposal and proposal["review_status"]=="reverted" and archival.managed(proposal):
        obj=archival.restored_object(world,proposal)
        return _event(world,proposal,obj,{},False)
    if (
        not proposal
        or proposal["review_status"] != "approved"
        or not proposal["reviewed_at"]
    ):
        raise Unverified("unsupported", "请先核对提案是否已经批准。")
    action = proposal["action_type"]
    target = proposal["target_object_id"]
    archived = action == "archive_object"
    if archived:
        if archival.managed(proposal):
            archival.verify_archived_index(world, proposal)
        # A single archived object may be removed from the derived index, never from world.
        obj = repo.get_object(world, target, allow_archived=True)
        meta = {"group": obj["scope_id"], "kind": obj["object_type"]}
    else:
        meta = proposal["diff"].get(policy.MARKER)
        if (
            action not in policy.ACTIONS
            or not isinstance(meta, dict)
            or policy.key(meta) != proposal["idempotency_key"]
        ):
            raise Unverified(
                "unsupported", "缺少手工整理的核对记录，不能验证本次提案。"
            )
        policy._authorize(world, meta["account"], meta["group"])
        policy.validate_binding(world, meta["group"], proposal["run_id"])
        policy.verify_review(world, meta, proposal["diff"].get("trial"), action)
        fingerprint = policy.fingerprint(
            meta["group"],
            meta["kind"],
            action,
            target,
            proposal["base_version"],
            proposal["payload"],
        )
        if fingerprint != meta["fingerprint"]:
            raise Unverified("stale", "原变更标识不一致，请核对提案。")
    oid, obj = _landing(world, proposal, meta)
    evidence = {} if archived else _sources(world, pid, meta, oid)
    return _event(world,proposal,obj,evidence,archived)


def _event(world,proposal,obj,evidence,archived):
    oid=obj["id"]
    event = world.execute(
        "SELECT seq, event_type, aggregate_version FROM outbox_events "
        "WHERE aggregate_type='object' AND aggregate_id=? ORDER BY seq DESC LIMIT 1",
        (str(oid),),
    ).fetchone()
    if not event or tuple(event)[1:] != (
        "archive" if archived else "upsert",
        obj["version"],
    ):
        raise Unverified("unavailable", "未找到与审批版本对应的最新同步通知。")
    if world.execute(
        "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL AND "
        "(seq=? OR (aggregate_type='object' AND aggregate_id=?))",
        (event[0], str(oid)),
    ).fetchone():
        raise Unverified("unavailable", "这条知识尚有同步异常，请先查看运行状态。")
    return Change(proposal, obj, evidence, event[0])


def resolve(world, proposal_id):
    """Read only. Never infer a newly created object ID from its title."""
    try:
        return _resolve(world, proposal_id)
    except Unverified:
        raise
    except (policy.DraftError, repo.RepositoryError) as exc:
        raise Unverified(
            "stale", "授权、目标、来源或关联知识已变化，请重新核对。"
        ) from exc
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise Unverified("unsupported", "原审批记录不完整，无法可靠核对。") from exc
