"""Audited retirement of one selected group knowledge record. No physical removal."""

from __future__ import annotations

import json
from . import audit, draft_policy as policy, proposals, repo
from .draft_policy import DraftError, digest

MARKER = "studio_archive_v1"
PREFIX = "studio-archive:v1:"
ACTION = "archive_object"


def managed(p):
    return str(p.get("idempotency_key", "")).startswith(PREFIX) or (
        isinstance(p.get("diff"), dict) and MARKER in p["diff"]
    )


def _rows(conn, query, *args):
    return [list(row) for row in conn.execute(query, args)]


def inspect(conn, account, group, oid, *, skip=None, state="active", for_index=False):
    """Bind the exact object, identity and direct dependencies, never a fuzzy name or search query."""
    policy._authorize(conn, account, group)
    if type(oid) is not int or not 0 < oid < 2**53:
        raise DraftError("请选择有效的知识条目")
    current = conn.execute(
        "SELECT object_type,version FROM objects WHERE id=? AND scope_id=? AND status=?",
        (oid, group, state),
    ).fetchone()
    if not current or current[0] not in policy.TITLES:
        raise DraftError(
            "只允许操作当前群的静态知识。请检查所选条目和归档状态。", "scope_denied"
        )
    kind, version = current
    obj = repo.get_object(conn, oid, allow_archived=state == "archived")
    if not obj or not obj.get("object_id"):
        raise DraftError("知识内容无法核对，请检查原条目。", "draft_changed")
    # An archive is never a tree operation. A newly linked child invalidates an older approval.
    if (
        kind == "work"
        # After restoration its chapters may already be back. Only the work
        # itself is indexed here. Archival decisions still require an empty work.
        and not (for_index and state == "active")
        and conn.execute(
            """SELECT 1 FROM chapters c JOIN objects o ON o.id=c.object_id
           WHERE c.work_object_id=? AND o.status='active' LIMIT 1""",
            (oid,),
        ).fetchone()
    ):
        raise DraftError(
            "这部作品还有在用章节。请单独核对章节，不能连带归档。", "active_children"
        )
    parent = []
    if kind == "chapter":
        parent = _rows(
            conn,
            # Restoring a previously empty work advances its version. A child can then be
            # restored only to the same visible work, with the original content and identity.
            """SELECT w.* FROM works w JOIN objects o ON o.id=w.object_id
            WHERE o.id=? AND o.scope_id=? AND o.object_type='work'
            AND o.status IN ('active', ?)""",
            obj["work_object_id"],
            group,
            # Only removal of an already archived chapter's index may lag behind
            # the parent archive. An actual restoration requires an active parent.
            state if for_index else "active",
        )
        if not parent:
            raise DraftError("所属作品已归档或不可见，请先核对作品。", "draft_changed")
    if conn.execute(
        "SELECT 1 FROM proposals WHERE target_object_id=? AND review_status='pending' AND id IS NOT ? LIMIT 1",
        (oid, skip),
    ).fetchone():
        raise DraftError("此条目还有待审提案，请先核对已有提案。", "duplicate_pending")
    identities = _rows(
        conn,
        """SELECT a.account_id,a.subject_wxid,g.wx_group_id FROM accounts a,groups g
          WHERE a.scope_id=? AND g.scope_id=?""",
        account,
        group,
    )
    aliases = _rows(
        conn,
        "SELECT id,alias,scope_id,match_mode,version FROM aliases WHERE target_object_id=? ORDER BY id",
        oid,
    )
    links = _rows(
        conn,
        "SELECT id,src_object_id,dst_object_id,relation,note,confidence FROM links WHERE src_object_id=? OR dst_object_id=? ORDER BY id",
        oid,
        oid,
    )
    sources = _rows(
        conn,
        """SELECT s.msg_uid,s.source_role,s.source_order,s.sharing_approved
        FROM object_sources s JOIN messages m ON m.msg_uid=s.msg_uid
        WHERE s.object_id=? AND m.group_scope_id=? ORDER BY s.msg_uid,s.source_role""",
        oid,
        group,
    )
    body = dict(
        conn.execute(
            f"SELECT * FROM {repo.SUBTYPE_TABLES[kind]} WHERE object_id=?", (oid,)
        ).fetchone()
    )
    stamp = digest([identities, body, parent, aliases, links, sources])
    impact = dict(
        aliases=len(aliases), links=len(links), sources=len({s[0] for s in sources})
    )
    return dict(
        account=account,
        group=group,
        target=oid,
        kind=kind,
        base_version=version,
        title=body[policy.TITLES[kind]],
        impact=impact,
        archive_stamp=stamp,
    )


def check(conn, request, *, skip=None, state="active", offset=0, for_index=False):
    fresh = inspect(
        conn,
        request.get("account"),
        request.get("group"),
        request.get("target"),
        skip=skip,
        state=state,
        for_index=for_index,
    )
    fresh["base_version"] -= offset
    if any(request.get(k) != v for k, v in fresh.items()):
        raise DraftError("知识、版本或关联范围已变化，请重新核对。", "draft_changed")
    return fresh


def _metadata(item, run, reason):
    return {
        k: item[k]
        for k in (
            "account",
            "group",
            "target",
            "kind",
            "base_version",
            "title",
            "impact",
            "archive_stamp",
        )
    } | dict(run=run, reason_hash=digest(reason))


def key(item, run):
    return PREFIX + digest(_metadata(item, run, item["reason"]))


def submit(conn, scope, item, run):
    """Operator-only submission. Existing proposals carry an empty archive payload."""
    if (
        item.get("action") != ACTION
        or item.get("group") != scope.group_scope_id
        or item.get("account") != scope.account_scope_id
        or item.get("evidence") != []
        or item.get("payload") != {}
    ):
        raise DraftError("归档申请与当前范围不符。", "scope_denied")
    policy.validate_binding(conn, item["group"], run)
    reason = item.get("reason")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or reason != reason.strip()
        or len(reason) > proposals.RATIONALE_MAX_CHARS
    ):
        raise DraftError("请明确说明归档原因。")
    fresh = check(conn, item)
    proposal = proposals.create(
        conn,
        action_type=ACTION,
        target_object_id=fresh["target"],
        base_version=fresh["base_version"],
        payload={},
        rationale=reason,
        evidence_msg_uids=[],
        run_id=run,
        idempotency_key=key(item, run),
        allowed_actions=(ACTION,),
    )
    if not proposal.created:
        raise DraftError("已有相同归档申请，请核对原提案。", "duplicate_pending")
    diff = proposals.get(conn, proposal.id)["diff"]
    diff[MARKER] = _metadata(fresh, run, reason)
    conn.execute(
        "UPDATE proposals SET diff_json=? WHERE id=?",
        (json.dumps(diff, ensure_ascii=False), proposal.id),
    )
    return proposal.id


def verify(conn, p, *, state="active", offset=0, for_index=False):
    """In the approval transaction, bind the reason, action, group and exact affected object."""
    meta = p["diff"].get(MARKER) if isinstance(p.get("diff"), dict) else None
    if (
        not isinstance(meta, dict)
        or PREFIX + digest(meta) != p.get("idempotency_key")
        or p.get("action_type") != ACTION
        or p.get("payload") != {}
        or meta.get("target") != p.get("target_object_id")
        or meta.get("base_version") != p.get("base_version")
        or meta.get("run") != p.get("run_id")
        or meta.get("reason_hash") != digest(p.get("rationale"))
        or conn.execute(
            "SELECT 1 FROM proposal_evidence WHERE proposal_id=?", (p["id"],)
        ).fetchone()
    ):
        raise DraftError("归档申请的核对信息无效，请重新准备。", "draft_changed")
    policy.validate_binding(conn, meta["group"], p["run_id"])
    return check(
        conn, meta, skip=p["id"], state=state, offset=offset, for_index=for_index
    )


def _audits(conn, proposal, item, restored):
    logs = conn.execute(
        "SELECT * FROM audit_logs WHERE proposal_id=? ORDER BY id", (proposal["id"],)
    ).fetchall()
    if len(logs) != 1 + int(restored):
        raise DraftError("归档审核记录不完整。", "draft_changed")
    base = item["base_version"]
    fields = dict(
        conn.execute(
            f"SELECT * FROM {repo.SUBTYPE_TABLES[item['kind']]} WHERE object_id=?",
            (item["target"],),
        ).fetchone()
    )
    if conn.execute(
        "SELECT 1 FROM audit_logs WHERE reverted_from=? AND proposal_id IS NOT ?",
        (logs[0]["id"], proposal["id"]),
    ).fetchone():
        raise DraftError("该归档审计已有其他撤销记录。", "draft_changed")
    for n, row in enumerate(logs):
        for before, field in ((True, "before_json"), (False, "after_json")):
            try:
                snapshot = json.loads(row[field])
            except (ValueError, TypeError, RecursionError):
                snapshot = None
            expected = "active" if before == (n == 0) else "archived"
            if (
                not isinstance(snapshot, dict)
                or snapshot.get("status") != expected
                or snapshot.get("version") != base + n + int(not before)
                or (
                    n == 0
                    and (
                        snapshot.get("id") != item["target"]
                        or snapshot.get("scope_id") != item["group"]
                        or snapshot.get("object_type") != item["kind"]
                        or snapshot.get("fields") != fields
                    )
                )
            ):
                raise DraftError("归档审计快照与实际条目不符。", "draft_changed")
        if (
            row["actor_type"] not in ("owner", "admin")
            or row["target_object_id"] != item["target"]
            or row["from_version"] != base + n
            or row["to_version"] != base + n + 1
            or row["action"] != ("restore_object" if n else ACTION)
            or row["reverted_from"] != (logs[0]["id"] if n else None)
            or (not n and row["actor_id"] != proposal["reviewed_by"])
        ):
            raise DraftError("归档审计链与提案不一致，请重新核对。", "draft_changed")
    return logs[0]["id"]


def verify_archived_index(conn, proposal):
    """Check the two audited snapshots, including the one before withdrawal."""
    item = verify(conn, proposal, state="archived", offset=1, for_index=True)
    _audits(conn, proposal, item, False)


def restored_object(conn, proposal):
    if not managed(proposal) or proposal["review_status"] != "reverted":
        raise DraftError("未找到已恢复的归档记录。", "draft_changed")
    item = verify(conn, proposal, offset=2, for_index=True)
    _audits(conn, proposal, item, True)
    return repo.get_object(conn, item["target"])


def restore(conn, pid, oid, version, *, actor_type, actor_id, allowed_scope_ids):
    """Explicit reversal of this exact approved action, with a new version and compensating audit."""
    if (
        actor_type not in ("owner", "admin")
        or not actor_id
        or any(type(v) is not int or not 0 < v < 2**53 for v in (pid, oid, version))
    ):
        raise DraftError("请由管理员确认归档记录和当前版本。", "scope_denied")
    with repo.transaction(conn):
        p = proposals.get(conn, pid)
        if (
            not p
            or p["review_status"] != "approved"
            or not managed(p)
            or p["target_object_id"] != oid
            or p["base_version"] + 1 != version
        ):
            raise DraftError("提案状态、目标或版本已变化。", "draft_changed")
        item = verify(conn, p, state="archived", offset=1)
        if item["group"] not in allowed_scope_ids:
            raise DraftError("不在当前管理范围。", "scope_denied")
        original = _audits(conn, p, item, False)
        new = repo._restore_archive(conn, oid, version)
        audit.append(
            conn,
            target_object_id=oid,
            action="restore_object",
            from_version=version,
            to_version=new,
            actor_type=actor_type,
            actor_id=actor_id,
            proposal_id=pid,
            reverted_from=original,
            before=dict(status="archived", version=version),
            after=dict(status="active", version=new),
        )
        if (
            conn.execute(
                "UPDATE proposals SET review_status='reverted' WHERE id=? AND review_status='approved'",
                (pid,),
            ).rowcount
            != 1
        ):
            raise DraftError("归档申请状态已改变。", "draft_changed")
        return new
