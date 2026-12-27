"""手动管家的只读草案与显式送审入口。模型没有 submit 工具。"""

from __future__ import annotations

import json

from ..ontology import draft_policy as policy
from ..ontology import proposals, repo
from ..ontology.draft_policy import DraftError

_RAW_KEYS = frozenset({"action", "kind", "target", "fields", "evidence", "reason", "positives", "negatives"})


def _questions(raw):
    reason = raw.get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= proposals.RATIONALE_MAX_CHARS:
        raise DraftError("请说明建议的用途、证据与已有知识的差异")
    queries, seen = {}, set()
    for key, minimum in (("positives", 2), ("negatives", 1)):
        texts = raw.get(key)
        if not isinstance(texts, list) or len(texts) < minimum:
            raise DraftError("每项建议须有两种正例问法和至少一个反例")
        queries[key] = []
        if len(texts) + len(seen) > 12:
            raise DraftError("试查题合计不得超过 12 条")
        for text in texts:
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
                raise DraftError("每个问法须为 1 到 2,000 字的文本")
            normalized = policy.normalize(text).strip("？?。！! ")
            if not normalized or normalized in seen:
                raise DraftError("请提供不同的问法，正例不能与反例相同")
            seen.add(normalized)
            queries[key].append(text.strip())
    return {"reason": reason.strip(), **queries}


def _source_fact(world, group, uid):
    row = world.execute(
        "SELECT sender_wxid,content FROM messages WHERE msg_uid=? AND group_scope_id=?", (uid, group)
    ).fetchone()
    return (row[0], policy.normalize(row[1])) if row else None


def _history(world, draft, *, submit=False):
    """比较正式库历史。换任务、改理由、调换字段次序均不能绕过重复检测。"""
    group, target, kind = draft["group"], draft["target"], draft["kind"]
    rows = world.execute(
        "SELECT id, action_type, review_status, base_version, payload_json FROM proposals "
        "WHERE target_object_id IS ? AND action_type=? ORDER BY id DESC",
        (target, draft["action"]),
    )
    if draft["action"] == "add_alias":
        # 同一群的另一条建议尚未获批时，也不能把同一个别名同时送给两个目标。
        alias = policy.alias_key(draft["payload"]["alias"])
        other = world.execute(
            """
            SELECT id,json_extract(payload_json,'$.alias') FROM proposals
            WHERE action_type='add_alias' AND review_status='pending' AND target_object_id IS NOT ?
            AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.scope_id')=? ELSE 0 END
        """,
            (target, group),
        )
        for pid, text in other:
            if policy.alias_key(text) == alias:
                raise DraftError(f"待审提案 #{pid} 已将这个别名指向其他知识", "pending_name")
    prior = []
    rejected = set()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("fields", {}), dict):
            continue
        created = row["action_type"] == "create_object"
        if created and (payload.get("scope_id") != group or payload.get("object_type") != kind):
            continue
        status, pid = row["review_status"], row["id"]
        base = row["base_version"]
        if row["action_type"] == "add_alias" and status == "pending":
            # 老工具可能未记录 base_version，不能越过待审建议再次送审。
            if (
                payload.get("scope_id") == group
                and base != draft["base_version"]
                and policy.alias_key(payload.get("alias")) == policy.alias_key(draft["payload"]["alias"])
            ):
                raise DraftError(f"待审提案 #{pid} 已涉及这个别名，请先核对版本", "pending_name")
        same = policy.fingerprint(group, kind, row["action_type"], target, base, payload)
        if same != draft["fingerprint"]:
            if (
                created
                and status == "pending"
                and policy.same_name(kind, payload["fields"], draft["payload"]["fields"])
            ):
                raise DraftError(f"已有同名待审提案 #{pid}，请先核对", "pending_name")
            continue
        if status == "pending":
            if submit:
                return pid
            raise DraftError(f"已有相同的待审提案 #{pid}，无需重复提交", "duplicate_pending")
        prior.append({"id": pid, "status": status})
        if status in {"rejected", "reverted", "approved"}:
            rejected.update(
                r[0]
                for r in world.execute("SELECT msg_uid FROM proposal_evidence WHERE proposal_id=?", (pid,))
            )
    if prior:
        # 一个发言人复制同一原话不会把已拒绝提案变成新的意见。
        known = {_source_fact(world, group, uid) for uid in rejected}
        novel = set(draft["evidence"]) - rejected
        if not any(_source_fact(world, group, uid) not in known for uid in novel):
            raise DraftError(f"旧提案 #{prior[0]['id']} 已处理，没有新的独立证据", "already_reviewed")
    return prior[:5]


def prepare(world, scope, raw, *, allowed_uids):
    """验证并规范化单项草案。不调用任何写入函数，允许使用只读 world.db。"""
    if not isinstance(raw, dict) or set(raw) - _RAW_KEYS:
        raise DraftError("建议含未授权字段，不可指定作用域、版本或审批状态")
    if not isinstance(allowed_uids, (set, frozenset, list, tuple, dict)):
        raise DraftError("未提供本次消息清单", "evidence_denied")
    evidence = raw.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(u, str) and u in allowed_uids for u in evidence):
        raise DraftError("证据必须来自本次可见的消息清单", "evidence_denied")
    draft = policy.change(
        world,
        scope.account_scope_id,
        scope.group_scope_id,
        action=raw.get("action"),
        kind=raw.get("kind"),
        target=raw.get("target"),
        fields=raw.get("fields", {}),
        evidence=evidence,
    )
    draft.update(_questions(raw))
    draft["previous"] = _history(world, draft)
    return draft


def recheck(world, scope, draft):
    """实验前与送审前均复核原文指纹、目标版本、依赖对象和原始范围。"""
    fresh = policy.reconstruct(
        world,
        scope.account_scope_id,
        scope.group_scope_id,
        draft["action"],
        draft["kind"],
        draft["target"],
        draft["payload"],
        draft["evidence"],
    )
    if any(fresh[k] != draft.get(k) for k in fresh):
        raise DraftError("原文、目标版本或草案发生变化，请重新整理", "draft_changed")
    if "review_guard" in draft:
        fresh["review_guard"] = draft["review_guard"]
        policy.verify_review(world, policy.guard(fresh), draft.get("trial"), fresh["action"])
    return fresh


def submit(world, scope, draft, *, run_id):
    """由操作者选择送审。可嵌套在创建关联 curator_runs 的同一事务中。"""
    with repo.transaction(world):
        policy.validate_binding(world, scope.group_scope_id, run_id)
        fresh = recheck(world, scope, draft)
        questions = _questions(draft)
        prior = _history(world, fresh, submit=True)
        if isinstance(prior, int):
            return prior
        meta = policy.guard(fresh)
        try:
            result = proposals.create(
                world,
                action_type=fresh["action"],
                target_object_id=fresh["target"],
                base_version=fresh["base_version"],
                payload=fresh["payload"],
                rationale=questions["reason"],
                evidence_msg_uids=fresh["evidence"],
                run_id=run_id,
                idempotency_key=policy.key(meta),
                allowed_actions=policy.ACTIONS,
            )
        except proposals.ProposalError as exc:
            raise DraftError(str(exc), exc.code) from exc
        if not result.created:
            raise DraftError(f"已有提案 #{result.id}，请核对审核记录", "already_reviewed")
        # 仍遵守 proposals.create 的 payload 协议。核对依据放到 diff 的扩展区。
        diff = json.loads(
            world.execute("SELECT diff_json FROM proposals WHERE id=?", (result.id,)).fetchone()[0]
        )
        diff[policy.MARKER] = meta
        diff["prior_decisions"] = prior
        trial = draft.get("trial")
        if isinstance(trial, dict) and trial.get("fingerprint", fresh["fingerprint"]) == fresh["fingerprint"]:
            diff["trial"] = trial
        diff["queries"] = {k: questions[k] for k in ("positives", "negatives")}
        world.execute(
            "UPDATE proposals SET diff_json=? WHERE id=?", (json.dumps(diff, ensure_ascii=False), result.id)
        )
        return result.id
