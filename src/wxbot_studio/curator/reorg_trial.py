"""curator.reorg_trial · 工作区的隔离同题前后对照（不调用模型、不改正式库）。

把工作区草案应用到一个临时 SQLite 副本，并在同一份副本索引上执行与审批后相同的
`reorg_index.sync_changeset`；同一批问题分别在改动前/后运行普通本地检索 `run_recall`，
只统计重组后有效目标对象是否进入候选。它是本地检索对照，不是回答正确率或收益保证。

结果明确保留：benefited / mixed / regressed / no_benefit / not_scored / failed。
临时 world/index 只在系统临时目录内的独立目录中创建，退出时由 TemporaryDirectory 清理。
"""
from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..context.grounding import resolve_scopes
from ..ontology import repo, reorganization as rz
from ..search.engine import RecallRequest, run_recall
from ..search.plan import SearchPlan
from ..storage import db
from . import reorg_index

MAX_QUESTIONS = 12
MAX_QUESTION_CHARS = 1000
MAX_TARGETS = 64
METHOD = ("在独立临时 world/index 副本上试应用同一重组计划并同步派生索引；同一问题分别在改动前、后运行普通本地检索，"
          "只比较重组后仍有效的目标对象是否进入召回候选，不验证回答质量或事实正确性。")


class TrialInputError(ValueError):
    """调用方给出的同题问题/目标无效。"""


class _TrialUnavailable(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def normalize_questions(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise TrialInputError("同题试查的 questions 必须是字符串数组。")
    if len(value) > MAX_QUESTIONS:
        raise TrialInputError("同题试查最多支持 12 个不同问题。")
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            raise TrialInputError("每个试查问题都必须是字符串。")
        question = raw.strip()
        if not question:
            raise TrialInputError("试查问题不能为空。")
        if len(question) > MAX_QUESTION_CHARS:
            raise TrialInputError("单个试查问题不能超过 1000 字。")
        if question in seen:
            raise TrialInputError("试查问题不能重复。")
        seen.add(question)
        out.append(question)
    return out


def _summary(cases: list[dict]) -> dict:
    counts = {"improved": 0, "regressed": 0, "mixed": 0, "unchanged": 0}
    for case in cases:
        key = str(case.get("change") or "unchanged")
        if key in counts:
            counts[key] += 1
    return {"scored": len(cases), **counts}


def _base(status: str, *, executed: bool, passed, reason: str | None = None,
          reason_code: str | None = None, questions: list[str] | None = None,
          targets: list[int] | None = None, cases: list[dict] | None = None) -> dict:
    cases = list(cases or [])
    return {
        "status": status, "executed": bool(executed), "passed": passed,
        "reason": reason, "reason_code": reason_code, "method": METHOD,
        "questions": list(questions or []), "target_object_ids": list(targets or []),
        "summary": _summary(cases), "cases": cases,
        "before": None, "after": None,
    }


def not_scored(*, questions=None, targets=None, reason_code: str = "no_questions",
               reason: str = "未提供同题问题，未评分。") -> dict:
    return _base("not_scored", executed=False, passed=None, reason=reason,
                 reason_code=reason_code, questions=questions, targets=targets)


def failed(*, reason_code: str = "trial_failed", reason: str = "隔离同题试查未完成，请稍后重试。",
           questions=None, targets=None) -> dict:
    return _base("failed", executed=True, passed=None, reason=reason,
                 reason_code=reason_code, questions=questions, targets=targets)


def _object_ids(candidates) -> list[int]:
    ids: set[int] = set()
    for candidate in candidates:
        raw = getattr(candidate, "object_id", None)
        if raw is not None and str(raw).isdigit():
            ids.add(int(raw))
        prov = getattr(candidate, "provenance", None) or {}
        if prov.get("parent_type") == "object" and str(prov.get("parent_id", "")).isdigit():
            ids.add(int(prov["parent_id"]))
    return sorted(ids)


def _recall(world, index, scope_set, question: str) -> list[int]:
    plan = SearchPlan(intent="local", standalone_query=question)
    result = run_recall(RecallRequest(plan, scope_set, int(scope_set.group_scope_id)), world=world, index=index)
    notes = result.notes or {}
    if notes.get("fatal") or notes.get("channel_error") or notes.get("source_check_error"):
        raise _TrialUnavailable("trial_retrieval_failed", "本地检索通道异常，试查未评分。")
    return _object_ids(result.candidates)


def _existing_ref_ids(value, out: set[int]) -> None:
    """只收集计划中作为业务对象引用的既有 id；忽略版本号、数值字段等。"""
    if isinstance(value, dict):
        if "object_id" in value and not isinstance(value.get("ref"), str):
            raw = value.get("object_id")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                out.add(raw)
        # field_resolutions.value 等用户文本/数字不当作对象引用。
        for key, item in value.items():
            if key in ("value", "summary", "reason", "rationale"):
                continue
            if isinstance(item, (dict, list, tuple)):
                _existing_ref_ids(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                _existing_ref_ids(item, out)


def _check_existing_index(world, index, normalized_plan: dict, scope_set) -> None:
    ids: set[int] = set()
    _existing_ref_ids(normalized_plan.get("operations") or [], ids)
    visible = set(int(x) for x in scope_set.readable_ids())
    for oid in sorted(ids):
        obj = repo.get_object(world, oid, allow_archived=True)
        if obj is None:
            raise _TrialUnavailable("trial_target_missing", "试查目标已不存在，请重新预览。")
        if int(obj["scope_id"]) not in visible:
            raise _TrialUnavailable("trial_scope_denied", "试查目标不在当前账号与群可见范围，未评分。")
        if str(obj["status"]) == "archived":
            continue
        rows = index.execute(
            "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(oid),),
        ).fetchall()
        versions = {int(row[0]) for row in rows}
        if not versions:
            raise _TrialUnavailable("trial_index_unavailable", "试查目标在索引中缺失，请先重建索引再试查。")
        if versions != {int(obj["version"])}:
            raise _TrialUnavailable("trial_index_stale", "试查目标的索引版本与权威库不一致，未评分。")


def _target_ids(world, changeset_id: int, normalized_plan: dict, scope_set) -> list[int]:
    candidates: set[int] = set()
    rows = world.execute(
        "SELECT object_id FROM reorg_changeset_objects WHERE changeset_id=?", (int(changeset_id),),
    ).fetchall()
    candidates.update(int(row[0]) for row in rows)
    for op in normalized_plan.get("operations") or []:
        if op.get("type") == "merge":
            for ref in [op.get("retain")] + list(op.get("absorb") or []):
                if isinstance(ref, dict) and isinstance(ref.get("object_id"), int):
                    candidates.add(int(ref["object_id"]))
        elif op.get("type") == "split":
            ref = op.get("source")
            if isinstance(ref, dict) and isinstance(ref.get("object_id"), int):
                candidates.add(int(ref["object_id"]))
    targets: list[int] = []
    visible = set(int(x) for x in scope_set.readable_ids())
    for oid in sorted(candidates):
        obj = repo.get_object(world, oid, allow_archived=True)
        if (obj is not None and str(obj["status"]) != "archived"
                and int(obj["scope_id"]) in visible):
            targets.append(oid)
    return targets


def run_trial(world, index, scope_set, plan, *, questions=None, target_object_ids=None,
              temp_root=None) -> dict:
    """在独立临时副本执行同题试查。输入问题无效抛 TrialInputError；运行失败返回 failed。"""
    return _run_trial(world, index, scope_set, plan, questions=questions,
                      target_object_ids=target_object_ids, temp_root=temp_root, task_snapshot=False)


def run_task_trial(world, index, scope_set, plan, *, questions):
    """Use the pending transaction only for the task's isolated draft handoff."""
    if world is None or not world.in_transaction:
        return run_trial(world, index, scope_set, plan, questions=questions)
    return _run_trial(world, index, scope_set, plan, questions=questions, task_snapshot=True)


def _run_trial(world, index, scope_set, plan, *, questions, task_snapshot, target_object_ids=None,
               temp_root=None) -> dict:
    """Only task handoff may serialize the exact world transaction into its trial copy."""
    qs = normalize_questions(questions)
    explicit_targets: list[int] | None = None
    if target_object_ids is not None:
        if not isinstance(target_object_ids, (list, tuple)):
            raise TrialInputError("target_object_ids 必须是整数数组。")
        vals: list[int] = []
        for raw in target_object_ids:
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                raise TrialInputError("target_object_ids 只能包含正整数对象编号。")
            if raw not in vals:
                vals.append(raw)
        if len(vals) > MAX_TARGETS:
            raise TrialInputError("target_object_ids 最多 64 个对象。")
        explicit_targets = vals
    if not qs:
        return not_scored(targets=explicit_targets or [])
    if world is None or index is None:
        return failed(reason_code="trial_index_unavailable", reason="缺少知识库或检索索引，未评分。", questions=qs)
    # SQLite backup 在外层写事务中可能等待该事务释放而永远不返回；明确拒绝，绝不阻塞请求。
    if index.in_transaction or (world.in_transaction and not task_snapshot):
        return failed(reason_code="trial_transaction_open",
                      reason="试查必须在事务外运行，当前连接有未提交事务，未评分。", questions=qs)
    try:
        pv = rz.preview(world, scope_set, plan)
    except rz.ReorgError:
        raise
    if not pv.get("ready"):
        return failed(reason_code="unresolved_conflicts", reason="计划仍有未解决冲突，不能试查。", questions=qs)
    normalized = pv["plan"]
    try:
        with tempfile.TemporaryDirectory(prefix="reorg-trial-", dir=temp_root) as td:
            root = Path(td)
            world_path = root / "world.db"
            pending = world.in_transaction
            if pending:
                # Never open a second authority connection: it cannot see pending writes.
                # This file already IS the disposable trial DB. No second backup is needed.
                try:
                    world_path.write_bytes(world.serialize())
                except (sqlite3.Error, OSError, ValueError, AttributeError, MemoryError):
                    return failed(reason_code="trial_snapshot_unavailable",
                                  reason="无法建立当前事务的完整试查快照，请重新准备工作稿。", questions=qs)
            with closing(db.connect(world_path)) as wcopy, closing(db.connect(root / "index.db")) as icopy:
                if not pending:
                    world.backup(wcopy)
                index.backup(icopy)
                # 在真正用于试应用/评分的副本上重新解析授权，不能沿用可能过期的 ScopeSet。
                resolved = resolve_scopes(
                    wcopy,
                    account_scope_id=int(scope_set.account_scope_id),
                    group_scope_id=int(scope_set.group_scope_id),
                )
                if not resolved.allowed or resolved.scope_set != scope_set:
                    raise _TrialUnavailable("trial_scope_denied", "当前账号或群授权已变化，未评分。")
                auth_scope = resolved.scope_set
                _check_existing_index(wcopy, icopy, normalized, auth_scope)
                before = {q: _recall(wcopy, icopy, auth_scope, q) for q in qs}
                applied = rz.apply(wcopy, {"plan": normalized}, actor_type="admin", actor_id="reorg-trial")
                if applied.outcome != "success":
                    raise _TrialUnavailable("trial_apply_failed", "隔离副本试应用未成功，未评分。")
                csid = int(applied.detail["changeset_id"])
                try:
                    reorg_index.sync_changeset(wcopy, icopy, csid)
                except reorg_index.ReorgIndexError as exc:
                    raise _TrialUnavailable(
                        "trial_index_sync_failed", "隔离副本的索引同步未成功，未评分。"
                    ) from exc
                after = {q: _recall(wcopy, icopy, auth_scope, q) for q in qs}
                allowed_targets = _target_ids(wcopy, csid, normalized, auth_scope)
                if explicit_targets is None:
                    targets = allowed_targets
                else:
                    unrelated = sorted(set(explicit_targets) - set(allowed_targets))
                    if unrelated:
                        raise TrialInputError(
                            "target_object_ids 必须属于本次变更后的有效目标且在当前账号与群范围内："
                            + ",".join(str(x) for x in unrelated)
                        )
                    targets = list(explicit_targets)
    except _TrialUnavailable as exc:
        return failed(reason_code=exc.code, reason=str(exc), questions=qs, targets=explicit_targets)
    except TrialInputError:
        raise
    except rz.ReorgError:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return failed(reason_code="trial_failed", reason="无法构建完整的隔离同题对照，请检查临时库与索引后重试。",
                      questions=qs, targets=explicit_targets)
    cases: list[dict] = []
    for q in qs:
        b_ids, a_ids = before[q], after[q]
        b_target = [oid for oid in targets if oid in b_ids]
        a_target = [oid for oid in targets if oid in a_ids]
        gained = sorted(set(a_target) - set(b_target))
        lost = sorted(set(b_target) - set(a_target))
        if gained and not lost:
            change = "improved"
        elif lost and not gained:
            change = "regressed"
        elif gained and lost:
            change = "mixed"
        else:
            change = "unchanged"
        cases.append({
            "question": q, "change": change,
            "before_object_ids": b_ids, "after_object_ids": a_ids,
            "target_before": b_target, "target_after": a_target,
            "gained_targets": gained, "lost_targets": lost,
        })
    summary = _summary(cases)
    if summary["improved"] and not (summary["regressed"] or summary["mixed"]):
        status = "benefited"
    elif summary["improved"] or summary["mixed"]:
        status = "mixed"
    elif summary["regressed"]:
        status = "regressed"
    else:
        status = "no_benefit"
    if not targets:
        # 没有可评分目标时不能把“都没选中”误报为无收益。
        return not_scored(questions=qs, targets=[], reason_code="no_scoring_targets",
                          reason="没有可评分的重组后目标对象，未评分。")
    reason = {
        "benefited": "至少一题新选中了目标对象，且没有题目丢失原已选中的目标。",
        "mixed": "既有题目改善，也有题目退步或得失并存，请人工核对。",
        "regressed": "有题目丢失了原先选中的目标对象，请人工核对。",
        "no_benefit": "已执行同题前后对照，但目标对象入选情况没有改善。",
    }[status]
    return _base(status, executed=True, passed=status == "benefited", reason=reason,
                 reason_code={"benefited": "target_gain", "mixed": "mixed", "regressed": "target_loss",
                              "no_benefit": "no_target_gain"}[status],
                 questions=qs, targets=targets, cases=cases)


__all__ = ["run_trial", "run_task_trial", "normalize_questions", "not_scored", "failed", "TrialInputError",
           "METHOD", "MAX_QUESTIONS", "MAX_QUESTION_CHARS", "MAX_TARGETS"]
