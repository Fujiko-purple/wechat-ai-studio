"""curator.reorganization_store · 治理工作区的可丢弃草案/待审/已应用变更集读写。

权威状态在 world.reorg_changesets 与 proposals；这里只提供本地工作区的保存、修改、
试查、提交、放弃和查询便利，不直接改正式对象，也不自动批准。
"""
from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any, Mapping

from ..ontology import proposals, repo, reorganization as rz
from ..storage.schema_world import utc_now_iso
from . import reorg_index


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _loads(text: Any, fallback: Any):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return fallback


def _row_summary(row: Mapping[str, Any], *, world=None, world_path: str | None = None, index=None,
                 index_path=None, index_open_error=None, sync=None) -> dict[str, Any]:
    preview = _loads(row.get("preview_json"), {})
    summary = preview.get("summary") if isinstance(preview, dict) else {}
    out = {
        "id": int(row["id"]), "changeset_id": int(row["id"]),
        "action_type": str(row["action_type"]), "status": str(row["status"]),
        "revision": int(row["revision"]), "title": str(row.get("title") or ""),
        "proposal_id": row.get("proposal_id"), "source_changeset_id": row.get("source_changeset_id"),
        "plan_digest": row.get("plan_digest"), "summary": summary or {},
        "created_by": row.get("created_by") or "", "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"), "submitted_at": row.get("submitted_at"),
        "applied_at": row.get("applied_at"), "reverted_at": row.get("reverted_at"),
    }
    if sync is None:
        sync = reorg_index.describe_sync(row, world=world, world_path=world_path, index=index,
                                         index_path=index_path, index_open_error=index_open_error)
    out["sync"] = sync
    out["sync_status"] = sync["status"]
    return out


def _load_in_scope(conn, scope_set, changeset_id: int) -> tuple[dict[str, Any], int, int]:
    rz._require_installed(conn)
    cid = rz._pos_int(changeset_id, "changeset_id")
    row = rz._load_changeset(conn, cid)
    if row is None:
        raise rz.ReorgError("变更集不存在：" + str(cid), code="not_found", status=404)
    account, group = rz._scope_checked(conn, scope_set, int(row["account_scope_id"]), int(row["group_scope_id"]))
    return row, account, group


def save_draft(conn, scope_set, plan, *, draft_id: int | None = None, expected_revision: int | None = None,
               actor_id: str = "", actor_type: str = "admin", trial=None) -> dict[str, Any]:
    """生成/修改工作区草案。允许保存尚未解决冲突的草稿；提交另走 submit_draft。"""
    rz._require_installed(conn)
    normalized = rz._normalize_plan(conn, plan)
    account, group = rz._scope_checked(conn, scope_set, int(normalized["account_scope_id"]), int(normalized["group_scope_id"]))
    preview = rz.preview(conn, scope_set, normalized, trial=trial)
    pd = rz.plan_digest(normalized)
    try:
        preview_json = _dumps(preview)
    except (TypeError, ValueError) as exc:
        raise rz.ReorgError("预览/试验结果无法序列化为 JSON：" + str(exc), code="trial_result_not_json") from exc
    now = utc_now_iso()
    with repo.transaction(conn):
        if draft_id is None:
            cur = conn.execute(
                "INSERT INTO reorg_changesets(account_scope_id,group_scope_id,action_type,status,revision,title,"
                "rationale,plan_json,plan_digest,preview_json,preview_digest,base_state_json,base_state_digest,"
                "source_changeset_id,created_by,created_at,updated_at) VALUES(?,?,?,'draft',1,?,?,?,?,?,?,?,?,?,?,?,?)",
                (account, group, normalized["action_type"], normalized.get("title", ""), normalized.get("rationale", ""),
                 _dumps(normalized), pd, preview_json, preview.get("preview_digest"),
                 _dumps({"state_digest": preview.get("state_digest"), "plan_digest": pd}),
                 preview.get("state_digest"),
                 int(normalized["target_changeset_id"]) if normalized["action_type"] == rz.REVERT_ACTION else None,
                 str(actor_id or actor_type), now, now),
            )
            new_id = int(cur.lastrowid)
            return {"created": True, "draft_id": new_id, "changeset_id": new_id, "revision": 1,
                    "status": "draft", "preview": preview, "plan_digest": pd}
        row, _a, _g = _load_in_scope(conn, scope_set, int(draft_id))
        if row["status"] != "draft":
            raise rz.ReorgError("只有 draft 状态工作稿可修改（当前：" + str(row["status"]) + "）", code="not_draft", status=409)
        if expected_revision is None or not rz._is_int(expected_revision):
            raise rz.ReorgError("修改工作稿必须给出 expected_revision", code="revision_required", status=409)
        if int(expected_revision) != int(row["revision"]):
            raise rz.ReorgError("工作稿已被其他修改更新，请刷新后再试", code="revision_conflict", status=409,
                                 detail={"current_revision": int(row["revision"])})
        if row["action_type"] != normalized["action_type"]:
            raise rz.ReorgError("不能把工作稿在不同动作类型间改写；请新建草稿", code="action_mismatch")
        rev = int(row["revision"]) + 1
        conn.execute(
            "UPDATE reorg_changesets SET revision=?,title=?,rationale=?,plan_json=?,plan_digest=?,"
            "preview_json=?,preview_digest=?,base_state_json=?,base_state_digest=?,updated_at=? "
            "WHERE id=? AND status='draft' AND revision=?",
            (rev, normalized.get("title", ""), normalized.get("rationale", ""), _dumps(normalized), pd,
             preview_json, preview.get("preview_digest"),
             _dumps({"state_digest": preview.get("state_digest"), "plan_digest": pd}),
             preview.get("state_digest"), now, int(draft_id), int(row["revision"])),
        )
        return {"created": False, "draft_id": int(draft_id), "changeset_id": int(draft_id), "revision": rev,
                "status": "draft", "preview": preview, "plan_digest": pd}


def get_changeset(conn, scope_set, changeset_id: int, *, index_path=None) -> dict[str, Any]:
    row, _a, _g = _load_in_scope(conn, scope_set, changeset_id)
    out = dict(row)
    out["plan"] = _loads(row.get("plan_json"), {})
    out["preview"] = _loads(row.get("preview_json"), {})
    out["conflict"] = _loads(row.get("conflict_json"), {})
    out["result"] = _loads(row.get("result_json"), {})
    world_path = reorg_index.database_path(conn)
    sync = reorg_index.describe_sync(row, world=conn, world_path=world_path, index_path=index_path)
    # summary.sync 与顶层 sync 必须来自同一次索引核对，避免展示/判断不一致。
    out["summary"] = _row_summary(row, sync=sync)
    out["sync"] = sync
    out["sync_status"] = sync["status"]
    return out


def list_changesets(conn, scope_set, account_scope_id: int, group_scope_id: int, *,
                    status: str | None = None, limit: int = 50, index_path=None) -> list[dict[str, Any]]:
    rz._require_installed(conn)
    account, group = rz._scope_checked(conn, scope_set, account_scope_id, group_scope_id)
    if not rz._is_int(limit) or not 1 <= int(limit) <= 200:
        raise rz.ReorgError("limit 必须在 1..200", code="invalid_limit")
    sql = "SELECT * FROM reorg_changesets WHERE account_scope_id=? AND group_scope_id=?"
    params: list[Any] = [account, group]
    if status is not None:
        if status not in rz.STATUSES:
            raise rz.ReorgError("未知变更集状态：" + repr(status), code="invalid_status")
        sql += " AND status=?"; params.append(status)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"; params.append(int(limit))
    world_path = reorg_index.database_path(conn)
    index_conn = None
    index_open_error = None
    if index_path is not None:
        index_conn, index_open_error = reorg_index.open_readonly_index(index_path, world_path=world_path)
    try:
        return [_row_summary(dict(r), world=conn, world_path=world_path, index=index_conn,
                             index_path=index_path, index_open_error=index_open_error)
                for r in conn.execute(sql, params).fetchall()]
    finally:
        if index_conn is not None:
            try:
                index_conn.close()
            except Exception:
                pass


def abandon_draft(conn, scope_set, changeset_id: int, *, expected_revision: int, actor_id: str = "") -> dict[str, Any]:
    rz._require_installed(conn)
    with repo.transaction(conn):
        row, _a, _g = _load_in_scope(conn, scope_set, changeset_id)
        if row["status"] != "draft":
            raise rz.ReorgError("只有 draft 状态工作稿可放弃（当前：" + str(row["status"]) + "）；待审提案请走拒绝流程", code="not_draft", status=409)
        if not rz._is_int(expected_revision) or int(expected_revision) != int(row["revision"]):
            raise rz.ReorgError("工作稿版本已变化，请刷新后再放弃", code="revision_conflict", status=409)
        now = utc_now_iso()
        conn.execute("UPDATE reorg_changesets SET status='abandoned', revision=revision+1, updated_at=? WHERE id=? AND status='draft' AND revision=?",
                     (now, int(changeset_id), int(expected_revision)))
        return {"ok": True, "changeset_id": int(changeset_id), "status": "abandoned", "revision": int(expected_revision) + 1}


def _consumed_submission(conn, row, changeset_id: int, expected_revision, *, read_terminal=False) -> dict[str, Any] | None:
    """若该草稿已由 submit_draft 为同一修订原子消费，返回幂等重试结果；手工放弃或标记失配的不算。"""
    item = dict(row)
    if str(item.get("status")) != "abandoned" or not rz._is_int(expected_revision):
        return None
    result = _loads(item.get("result_json"), {})
    if not isinstance(result, dict):
        return None
    pid, cid = result.get("submitted_proposal_id"), result.get("submitted_changeset_id")
    if not rz._is_int(pid) or not rz._is_int(cid):
        return None
    from_rev = result.get("submitted_from_revision")
    if from_rev is not None and (not rz._is_int(from_rev) or int(from_rev) != int(expected_revision)):
        return None
    if int(item.get("revision") or 0) != int(expected_revision) + 1:
        return None
    if int(item.get("id") or 0) != int(changeset_id):
        return None
    try:
        acct, group = int(item["account_scope_id"]), int(item["group_scope_id"])
    except (KeyError, TypeError, ValueError):
        return None
    pid, cid = int(pid), int(cid)
    proposal = conn.execute(
        "SELECT id,review_status,action_type,payload_json FROM proposals WHERE id=?", (pid,),
    ).fetchone()
    cs = conn.execute("SELECT * FROM reorg_changesets WHERE id=?", (cid,)).fetchone()
    if proposal is None or cs is None:
        return None
    proposal, cs = dict(proposal), dict(cs)
    # 回执指向的提案与变更集必须属于同一草稿账号/群，且相互绑定到同一计划。
    if int(cs.get("account_scope_id") or 0) != acct or int(cs.get("group_scope_id") or 0) != group:
        return None
    if cs.get("proposal_id") is None or int(cs["proposal_id"]) != pid:
        return None
    allowed_statuses = ("pending", "applied", "reverted", "rejected", "conflict") if read_terminal else ("pending", "applied", "reverted")
    if str(cs.get("status") or "") not in allowed_statuses:
        return None
    payload = _loads(proposal.get("payload_json"), {})
    if not isinstance(payload, dict):
        return None
    try:
        p_acct = int(payload["account_scope_id"])
        p_group = int(payload["group_scope_id"])
        p_cid = int(payload["changeset_id"])
    except (KeyError, TypeError, ValueError):
        return None
    if (p_acct, p_group, p_cid) != (acct, group, cid):
        return None
    action = str(item.get("action_type") or "")
    if str(cs.get("action_type") or "") != action or str(proposal.get("action_type") or "") != action:
        return None
    plan_digest = str(cs.get("plan_digest") or "")
    if not plan_digest or str(payload.get("plan_digest") or "") != plan_digest:
        return None
    if str(item.get("plan_digest") or "") != plan_digest:
        return None
    marker_digest = result.get("submitted_plan_digest")
    if marker_digest is not None and str(marker_digest) != plan_digest:
        return None
    saved_plan = _loads(item.get("plan_json"), {})
    if not isinstance(saved_plan, dict):
        return None
    try:
        if str(rz.plan_digest(saved_plan)) != plan_digest:
            return None
    except Exception:
        return None
    preview = _loads(cs.get("preview_json"), {})
    if not isinstance(preview, dict):
        preview = {}
    if preview and str(preview.get("plan_digest") or "") != plan_digest:
        return None
    plan_digest = str(cs.get("plan_digest") or preview.get("plan_digest") or "")
    state_digest = preview.get("state_digest") or cs.get("base_state_digest")
    return {
        "created": False, "proposal_id": pid, "changeset_id": cid,
        "review_status": str(proposal["review_status"]), "preview": preview,
        "plan_digest": plan_digest, "state_digest": state_digest,
        "preview_digest": cs.get("preview_digest"),
        "already_submitted": True, "idempotent": True,
        "draft_id": int(changeset_id), "draft_status": "abandoned",
    }


def task_handoff_status(conn, scope_set, draft_id: int) -> dict[str, Any]:
    """Resolve a task's saved draft to its exact submitted authority, without writing."""
    row, account, group = _load_in_scope(conn, scope_set, draft_id)
    result = {"draft_id": int(row["id"]), "draft_revision": int(row["revision"]),
              "revision": int(row["revision"]), "status": str(row["status"]),
              "href": f"/reorganize?account={account}&room={group}&draft={row['id']}"}
    marker = _loads(row.get("result_json"), None)
    if marker is None or not isinstance(marker, dict):
        raise rz.ReorgError("工作稿的提交关联记录不可读，请人工核对。", code="handoff_corrupt", status=409)
    if not any(key in marker for key in ("submitted_changeset_id", "submitted_proposal_id", "submitted_from_revision")):
        return result
    submitted = _consumed_submission(conn, row, int(row["id"]), int(row["revision"]) - 1, read_terminal=True)
    if submitted is None:
        raise rz.ReorgError("工作稿与正式重组提交的关联已失效，请人工核对。", code="handoff_corrupt", status=409)
    current, _, _ = _load_in_scope(conn, scope_set, submitted["changeset_id"])
    result.update(changeset_id=int(current["id"]), proposal_id=int(submitted["proposal_id"]),
                  review_status=submitted["review_status"], status=str(current["status"]),
                  revision=int(current["revision"]), draft_href=result["href"],
                  href=f"/reorganize?account={account}&room={group}&draft={current['id']}",
                  proposal_href=f"/inbox/{submitted['proposal_id']}")
    return result


def submit_draft(conn, scope_set, changeset_id: int, *, expected_revision: int, actor_id: str = "",
                 rationale: str | None = None, trial=None) -> dict[str, Any]:
    """将已保存且 ready 的工作稿送审；试查在写事务外，写事务内重验并原子创建提案+消费草稿。

    - 试查期间草稿被改稿、放弃、换内容或授权/预览基线失效：拒绝，且不创建任何提案/变更集；
    - 提案创建与草稿标记 abandoned 在同一事务内，任何一步失败整体回滚；
    - 同一修订的重复重试（含并发败者）幂等返回已建提案，不重复试查或写入。
    """
    rz._require_installed(conn)
    row, _account, _group = _load_in_scope(conn, scope_set, changeset_id)
    cid = int(row["id"])
    if row["status"] != "draft":
        replay = _consumed_submission(conn, row, cid, expected_revision)
        if replay is not None:
            return replay
        raise rz.ReorgError("只有 draft 状态工作稿可送审（当前：" + str(row["status"]) + "）", code="not_draft", status=409)
    if not rz._is_int(expected_revision) or int(expected_revision) != int(row["revision"]):
        raise rz.ReorgError("工作稿版本已变化，请刷新后重新预览送审", code="revision_conflict", status=409)
    expected_revision = int(expected_revision)
    original_plan_text = row["plan_json"] if row["plan_json"] is not None else ""
    plan = _loads(original_plan_text, {})
    if not isinstance(plan, dict):
        raise rz.ReorgError("工作稿计划不是有效对象，不能送审", code="invalid_plan", status=400)
    content_fields = ("plan_json", "plan_digest", "title", "rationale", "action_type",
                      "account_scope_id", "group_scope_id", "preview_json", "preview_digest")
    original_content = tuple(row.get(key) for key in content_fields)
    # 1) 提交说明只能与保存草稿一致，不能借 rationale 参数改写计划内容/摘要。
    if rationale is not None:
        try:
            requested_rationale = rz._clean_text(rationale, "rationale", rz.MAX_RATIONALE)
        except Exception as exc:
            raise rz.ReorgError("送审说明格式无效", code="rationale_conflict", status=409) from exc
        if requested_rationale != str(plan.get("rationale") or ""):
            raise rz.ReorgError("送审说明不能改写已保存草稿的计划内容；请先保存草稿修订",
                                code="rationale_conflict", status=409)
    # 2) 以保存时 ready 的摘要为基线；不能只比较送审内部两次重算是否彼此相同。
    saved_preview = _loads(row.get("preview_json"), {})
    if not isinstance(saved_preview, dict):
        saved_preview = {}
    saved_pd = str(row.get("plan_digest") or "")
    saved_state = str(row.get("base_state_digest") or "")
    saved_pxd = str(row.get("preview_digest") or "")
    if saved_preview.get("ready") is not True:
        raise rz.ReorgError("保存的草稿预览尚未就绪，不能送审", code="unresolved_conflicts",
                            detail={"conflicts": saved_preview.get("conflicts") or saved_preview.get("blocking") or []})
    if not (saved_pd and saved_state and saved_pxd
            and str(saved_preview.get("plan_digest") or "") == saved_pd
            and str(saved_preview.get("state_digest") or "") == saved_state
            and str(saved_preview.get("preview_digest") or "") == saved_pxd):
        raise rz.ReorgError("草稿保存的预览摘要不完整或不一致，请重新预览保存后再送审", code="preview_stale", status=409)
    try:
        signed_plan_digest = str(rz.plan_digest(plan))
    except Exception as exc:
        raise rz.ReorgError("草稿保存的计划摘要无效，请重新保存后再送审", code="preview_stale", status=409) from exc
    if signed_plan_digest != saved_pd:
        raise rz.ReorgError("工作稿内容与其保存的计划摘要不一致，请重新保存后再送审", code="draft_changed", status=409)
    # 3) 只读预览与实际试查都在写事务之外；此时不持有草稿写锁，也不写 world。
    public = rz.preview(conn, scope_set, plan)
    if not public["ready"]:
        raise rz.ReorgError("变更集存在未解决冲突，不能送审", code="unresolved_conflicts",
                            detail={"conflicts": public["conflicts"]})
    if (str(public.get("plan_digest") or "") != saved_pd
            or str(public.get("state_digest") or "") != saved_state
            or str(public.get("preview_digest") or "") != saved_pxd):
        raise rz.ReorgError("保存草稿后知识库基线已变化，请重新预览保存后再送审", code="preview_stale", status=409)
    trial_result = rz._invoke_trial(trial, public["plan"], copy.deepcopy(public))
    public["trial"] = trial_result
    public["draft"]["trial_status"] = trial_result.get("status")
    public["draft"]["trial"] = copy.deepcopy(trial_result)
    expected_trial = copy.deepcopy(trial_result)

    def replay_trial(_normalized, _core):
        # rz.submit 在写事务内只复用事务外已完成的试查结果，绝不在事务内重跑试查/备份。
        return copy.deepcopy(expected_trial)

    try:
        with repo.transaction(conn):
            fresh_row, _a, _g = _load_in_scope(conn, scope_set, cid)
            if fresh_row["status"] != "draft":
                replay = _consumed_submission(conn, fresh_row, cid, expected_revision)
                if replay is not None:
                    return replay
                raise rz.ReorgError("工作稿已被并发处理（当前：" + str(fresh_row["status"]) + "），未送审",
                                    code="not_draft", status=409)
            if int(fresh_row["revision"]) != expected_revision:
                raise rz.ReorgError("工作稿版本已变化，请刷新后重新预览送审", code="revision_conflict", status=409)
            if tuple(fresh_row.get(key) for key in content_fields) != original_content:
                raise rz.ReorgError("工作稿内容在试查期间发生变化，请重新预览送审", code="draft_changed", status=409)
            fresh_public = rz.preview(conn, scope_set, plan)
            if not fresh_public["ready"]:
                raise rz.ReorgError("变更集存在未解决冲突，不能送审", code="unresolved_conflicts",
                                    detail={"conflicts": fresh_public["conflicts"]})
            if (str(fresh_public.get("plan_digest") or "") != saved_pd
                    or str(fresh_public.get("state_digest") or "") != saved_state
                    or str(fresh_public.get("preview_digest") or "") != saved_pxd):
                raise rz.ReorgError("预览基线在试查期间已变化，请重新预览后再送审", code="preview_stale", status=409)
            submitted = rz.submit(conn, scope_set, plan, actor_id=actor_id, rationale=None, trial=replay_trial)
            submitted_preview = submitted.get("preview") if isinstance(submitted.get("preview"), dict) else {}
            got_pd = str(submitted.get("plan_digest") or submitted_preview.get("plan_digest") or "")
            got_state = str(submitted.get("state_digest") or submitted_preview.get("state_digest") or "")
            got_pxd = str(submitted.get("preview_digest") or submitted_preview.get("preview_digest") or "")
            if (got_pd, got_state, got_pxd) != (saved_pd, saved_state, saved_pxd):
                raise rz.ReorgError("送审生成的计划摘要与保存草稿基线不一致，已回滚", code="preview_stale", status=409)
            now = utc_now_iso()
            cur = conn.execute(
                "UPDATE reorg_changesets SET status='abandoned', revision=revision+1, updated_at=?, "
                "result_json=json_set(CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END, "
                "'$.submitted_changeset_id', ?, '$.submitted_proposal_id', ?, '$.submitted_from_revision', ?, "
                "'$.submitted_plan_digest', ?, '$.submitted_at', ?) "
                "WHERE id=? AND status='draft' AND revision=?",
                (now, int(submitted["changeset_id"]), int(submitted["proposal_id"]), expected_revision,
                 saved_pd, now, cid, expected_revision),
            )
            if cur.rowcount != 1:
                raise rz.ReorgError("工作稿在送审期间已变化，未能原子消费；未创建新提案",
                                    code="revision_conflict", status=409)
            return dict(submitted, draft_id=cid, draft_status="abandoned")
    except rz.ReorgError:
        raise
    except sqlite3.Error as exc:
        raise rz.ReorgError("送审或消费草稿失败，未创建新提案：" + str(exc), code="submit_failed", status=503) from exc


__all__ = ["save_draft", "get_changeset", "list_changesets", "abandon_draft", "submit_draft", "task_handoff_status"]
