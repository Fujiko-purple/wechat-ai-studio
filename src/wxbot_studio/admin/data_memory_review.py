"""记忆工作稿只读预览/再核对与人工单项送审（不注册路由、不改正式 schema、不自动批准）。

只按服务端账号群读取 pending_review 记忆工作稿，核对可靠事件、当前上下文和严格来源，
再复用 curator.drafts.prepare/recheck 与 trials.compare 做受限隔离正反例试查；不调用模型。
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
import hashlib
import hmac
import json
import sqlite3

from ..core.logging import redact_contacts
from ..curator import drafts as curator_drafts
from ..curator import manifest, trials
from ..ontology import draft_policy
from ..ontology import repo
from ..runtime import memory_drafts
from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso

TOKEN_PREFIX = "mrv1:"
TOKEN_HEX = frozenset("0123456789abcdef")
SCORED_TRIAL_STATUSES = frozenset({"ok", "warning"})
SUBMISSION_VERSION = "memory-review-submission-v1"
RUN_PREFIX = "memreview-run:"
SOURCE_FIELDS = frozenset({"uid", "sender_wxid", "sender_name", "ts_ms", "quote", "content_digest"})
ITEM_FIELDS = frozenset(memory_drafts.REVIEW_FIELDS) | {"sources"}
TRIAL_CASE_KEYS = (
    "text", "positive", "before", "after", "before_recalled", "after_recalled",
    "before_evidence", "after_evidence", "before_name_filter", "after_name_filter",
    "material_changed", "change", "note",
)


class MemoryReviewError(ValueError):
    """预览、再核对或人工送审的稳定拒绝原因；消息只含公开说明，不含路径、SQL、凭据或原始正文。"""

    def __init__(self, message, code="review_invalid", status=422):
        super().__init__(message)
        self.code = code
        self.status = status


def _fail(message, code, status=422):
    raise MemoryReviewError(message, code, status)


def _token_format_ok(value):
    if (not isinstance(value, str) or not value.startswith(TOKEN_PREFIX)
            or len(value) != len(TOKEN_PREFIX) + 64):
        return False
    return all(char in TOKEN_HEX for char in value[len(TOKEN_PREFIX):])


def _digest(value):
    try:
        return draft_policy.digest(value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        _fail("工作稿或来源内容无法形成稳定绑定。", "draft_invalid")


def _clean_name(value):
    return redact_contacts(str(value or ""))[:80]


def _scope(world, account, room):
    if type(account) is not int or account <= 0 or type(room) is not int or room <= 0:
        _fail("账号或群编号无效。", "scope_denied", 403)
    try:
        return manifest.authorize(world, account, room)
    except manifest.Problem as exc:
        raise MemoryReviewError("当前账号群未获准读取该记忆工作稿。", "scope_denied", 403) from exc


def _load_draft(world, account, room, draft_id, *, require_pending=True):
    if (not isinstance(draft_id, str) or not draft_id.strip() or len(draft_id) > 200
            or "\x00" in draft_id):
        _fail("请选择有效的记忆工作稿。", "draft_missing", 404)
    try:
        draft = memory_drafts.read_draft(world, account, room, draft_id)
    except ValueError as exc:
        raise MemoryReviewError("工作稿不存在或不属于当前账号群。", "draft_missing", 404) from exc
    except (sqlite3.Error, OSError) as exc:
        raise MemoryReviewError("记忆工作稿暂时无法读取。", "unavailable", 503) from exc
    if draft.get("account_scope_id") != account or draft.get("group_scope_id") != room:
        _fail("工作稿不存在或不属于当前账号群。", "draft_missing", 404)
    if require_pending and draft.get("status") != "pending_review":
        _fail("这份记忆工作稿已不是当前账号群的待审稿。", "draft_not_pending", 409)
    content = draft.get("content")
    if (not isinstance(content, dict) or content.get("format") != memory_drafts.DRAFT_FORMAT
            or content.get("requires_human") is not True
            or content.get("auto_governance") is not False or content.get("scope") != "room_only"
            or not isinstance(content.get("items"), list)):
        _fail("记忆工作稿格式或审阅状态无效，请重新整理。", "draft_invalid")
    if require_pending and content.get("status") != "pending_review":
        _fail("这份记忆工作稿已不是待审稿。", "draft_not_pending", 409)
    if type(draft.get("revision")) is not int or draft["revision"] < 0:
        _fail("记忆工作稿修订无效。", "draft_invalid")
    return draft, content


def _validate_event(world, draft, content, account, room):
    event = content.get("event")
    if not isinstance(event, dict):
        _fail("工作稿缺少绑定成功事件。", "event_invalid", 409)
    try:
        verified = memory_drafts.verify_confirmed(world, draft.get("turn_id"))
    except (sqlite3.Error, OSError) as exc:
        raise MemoryReviewError("可靠事件暂时无法复核。", "unavailable", 503) from exc
    if not verified.get("ok"):
        _fail("工作稿对应的成功事件已失效，请重新整理。", "event_invalid", 409)
    live = verified["event"]
    if (live != event or draft.get("event_id") != live["event_id"]
            or draft.get("turn_id") != live["turn_id"]
            or live.get("account_scope_id") != account or live.get("group_scope_id") != room):
        _fail("工作稿事件与当前可靠确认不一致，请重新整理。", "event_invalid", 409)
    return live


def _context_for(world, account, room, event, content):
    params = content.get("params")
    if not isinstance(params, dict):
        _fail("工作稿提示参数无效。", "draft_invalid")
    limit = params.get("context_messages")
    if type(limit) is not int or not 1 <= limit <= 50:
        _fail("工作稿上下文条数无效。", "draft_invalid")
    try:
        turn = world.execute("SELECT msg_uid,account_scope_id,group_scope_id FROM runtime_turns WHERE id=?",
                             (event["turn_id"],)).fetchone()
        trigger = (world.execute("SELECT rowid AS position,ts_ms FROM messages WHERE msg_uid=? AND group_scope_id=?",
                                  (turn["msg_uid"], room)).fetchone() if turn is not None else None)
        rows = (world.execute("""SELECT msg_uid,sender_wxid,sender_name,content,ts_ms,rowid AS position
            FROM messages WHERE group_scope_id=? AND (ts_ms<? OR (ts_ms=? AND rowid<=?))
            ORDER BY ts_ms DESC,rowid DESC LIMIT ?""",
            (room, trigger["ts_ms"], trigger["ts_ms"], trigger["position"], limit)).fetchall()
            if trigger is not None else [])
        bots = {row[0] for row in world.execute("SELECT subject_wxid FROM accounts WHERE subject_wxid<>''")}
    except (sqlite3.Error, KeyError, TypeError) as exc:
        raise MemoryReviewError("本次上下文暂时无法复核。", "unavailable", 503) from exc
    if (turn is None or turn["account_scope_id"] != account or turn["group_scope_id"] != room
            or trigger is None or not rows):
        _fail("本次事件的上下文已失效。", "event_invalid", 409)
    materials = []
    for row in reversed(rows):
        sender = row["sender_wxid"] or ""
        text = str(row["content"] or "")
        materials.append({
            "ref": row["msg_uid"], "sender_wxid": sender,
            "sender_name": _clean_name(row["sender_name"] or "群成员"), "content": text,
            "ts_ms": row["ts_ms"], "position": row["position"],
            "robot": (not sender) or sender in bots,
            "digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        })
    trigger_info = {"msg_uid": turn["msg_uid"], "position": int(trigger["position"]),
                    "ts_ms": int(trigger["ts_ms"])}
    before_ms = trigger_info["ts_ms"] + 1
    if before_ms <= 0:
        _fail("本次事件的时间边界无效。", "event_invalid", 409)
    context_digest = _digest([[item["ref"], item["ts_ms"], item["position"], item["sender_wxid"],
                               item["sender_name"], item["digest"]] for item in materials])
    return {item["ref"]: item for item in materials}, bots, trigger_info, before_ms, context_digest


def _validate_sources(world, room, candidate, raw_item, allowed, bots, trigger):
    if not isinstance(raw_item, dict) or set(raw_item) != ITEM_FIELDS:
        _fail("工作稿条目结构无效。", "draft_invalid")
    if set(candidate) != set(memory_drafts.REVIEW_FIELDS):
        _fail("工作稿审阅字段无效。", "draft_invalid")
    sources = raw_item.get("sources")
    evidence = candidate.get("evidence")
    if (not isinstance(sources, list) or not 1 <= len(sources) <= memory_drafts.MAX_EVIDENCE
            or not isinstance(evidence, list) or not evidence
            or any(not isinstance(uid, str) or not uid for uid in evidence)
            or len(set(evidence)) != len(evidence)):
        _fail("工作稿证据清单无效。", "evidence_mismatch")
    validated, source_uids = [], []
    for source in sources:
        if not isinstance(source, dict) or set(source) != SOURCE_FIELDS:
            _fail("工作稿来源结构无效。", "source_invalid")
        uid = source.get("uid")
        if not isinstance(uid, str) or not uid or uid in source_uids:
            _fail("工作稿来源标识无效。", "source_invalid")
        source_uids.append(uid)
        try:
            row = world.execute("""SELECT msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,
                rowid AS position FROM messages WHERE msg_uid=?""", (uid,)).fetchone()
        except sqlite3.Error as exc:
            raise MemoryReviewError("来源原消息暂时无法复核。", "unavailable", 503) from exc
        if row is None:
            _fail("来源原消息不存在，请重新整理。", "source_missing")
        if row["group_scope_id"] != room:
            _fail("来源原消息不在当前群范围。", "source_scope")
        material = allowed.get(uid)
        if material is None:
            if (row["ts_ms"] > trigger["ts_ms"]
                    or (row["ts_ms"] == trigger["ts_ms"] and row["position"] > trigger["position"])):
                _fail("来源原消息位于本次可靠事件之后，不能作为证据。", "source_later")
            _fail("来源原消息不在本次上下文范围内，请重新整理。", "source_not_in_context")
        content = str(row["content"] or "")
        stored_sender = source.get("sender_wxid")
        stored_name = source.get("sender_name")
        stored_ts = source.get("ts_ms")
        stored_digest = source.get("content_digest")
        quote = source.get("quote")
        if (not isinstance(stored_sender, str) or not stored_sender or stored_sender in bots
                or material["robot"] or not row["sender_wxid"] or row["sender_wxid"] in bots):
            _fail("机器人或匿名发言不能作为记忆证据。", "source_bot")
        if stored_sender != row["sender_wxid"] or not isinstance(stored_name, str) or stored_name != _clean_name(row["sender_name"]):
            _fail("来源原消息发送人已变化，请重新整理。", "source_sender_changed")
        if type(stored_ts) is not int or stored_ts != row["ts_ms"]:
            _fail("来源原消息时点已变化，请重新整理。", "source_time_changed")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if not isinstance(stored_digest, str) or stored_digest != digest:
            _fail("来源原消息摘要已变化，请重新整理。", "source_digest_changed")
        if (not isinstance(quote, str) or not quote or len(quote) > 500 or quote not in content):
            _fail("来源原话引文已失效，请重新整理。", "source_quote_changed")
        validated.append(deepcopy(source))
    if set(evidence) != set(source_uids):
        _fail("条目证据引用与来源原消息不一致。", "evidence_mismatch")
    return validated


def _binding_base_from(draft, content, scope, account, room, event, trigger, before_ms,
                       context_digest, prepared, raw_item, sources, item_index):
    sources_digest = [[s["uid"], s["sender_wxid"], s["sender_name"], s["ts_ms"], s["quote"],
                       s["content_digest"]] for s in sources]
    return {
        "version": "memory-review-preview-v2",
        "scope": {"account": account, "room": room, "global": scope.global_scope_id,
                  "account_scope": scope.account_scope_id, "group_scope": scope.group_scope_id,
                  "owner": draft.get("owner"), "audience": draft.get("audience")},
        "draft": {"id": draft["id"], "event_id": draft.get("event_id"), "turn_id": draft.get("turn_id"),
                  "revision": draft["revision"], "status": draft["status"],
                  "updated_ms": draft.get("updated_ms"), "content_digest": _digest(content)},
        "event": {"event_id": event["event_id"], "digest": _digest(event)},
        "context": {"before_ms": before_ms, "trigger": trigger, "digest": context_digest},
        "item": {"index": item_index, "raw_digest": _digest(raw_item),
                 "fingerprint": prepared["fingerprint"], "action": prepared["action"],
                 "kind": prepared["kind"], "target": prepared["target"],
                 "base_version": prepared["base_version"], "payload_digest": _digest(prepared["payload"]),
                 "dependencies": prepared.get("dependencies", {}),
                 "evidence": list(prepared["evidence"]), "source_hashes": prepared["source_hashes"],
                 "questions_digest": _digest([prepared["positives"], prepared["negatives"]]),
                 "reason": prepared["reason"], "sources_digest": _digest(sources_digest)},
    }


def _trial_display(report):
    cases = report.get("cases") if isinstance(report, dict) else None
    safe_cases = []
    if isinstance(cases, list):
        for case in cases:
            if isinstance(case, dict):
                safe_cases.append({key: deepcopy(case[key]) for key in TRIAL_CASE_KEYS if key in case})
    return {
        "status": report.get("status", "unavailable") if isinstance(report, dict) else "unavailable",
        "summary": report.get("summary", "") if isinstance(report, dict) else "",
        "method": report.get("method", "") if isinstance(report, dict) else "",
        "before_ms": report.get("before_ms") if isinstance(report, dict) else None,
        "locate_literal": report.get("locate_literal", False) if isinstance(report, dict) else False,
        "cases": safe_cases,
    }


def _trial_candidate(report):
    view = _trial_display(report)
    if isinstance(report, dict):
        for key in ("fingerprint", "questions_hash"):
            if key in report:
                view[key] = deepcopy(report[key])
    return view


def _trial_readiness(view):
    status = view.get("status") if isinstance(view, dict) else "unavailable"
    if not isinstance(status, str):
        status = "unavailable"
    if status in SCORED_TRIAL_STATUSES:
        return True, ""
    summary = view.get("summary") if isinstance(view, dict) else ""
    if not isinstance(summary, str):
        summary = ""
    reason = f"隔离试查未评分（状态：{status}），不能作为已核对送审依据，本次仅可查看。"
    if summary:
        reason += summary
    return False, reason


def _build_bound(world, index, account, room, draft_id, item_index):
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id)
    event = _validate_event(world, draft, content, account, room)
    allowed, bots, trigger, before_ms, context_digest = _context_for(world, account, room, event, content)
    try:
        candidates = memory_drafts.review_candidates(content)
    except (ValueError, TypeError) as exc:
        raise MemoryReviewError("记忆工作稿条目格式无效。", "draft_invalid") from exc
    if type(item_index) is not int or not 0 <= item_index < len(candidates):
        _fail("请选择本份记忆工作稿中的有效条目。", "item_index_invalid", 404)
    items = content.get("items")
    if not isinstance(items, list) or len(items) != len(candidates):
        _fail("记忆工作稿条目数量不一致。", "draft_invalid")
    raw_item = items[item_index]
    candidate_raw = candidates[item_index]
    sources = _validate_sources(world, room, candidate_raw, raw_item, allowed, bots, trigger)
    prepare_raw = {key: deepcopy(candidate_raw[key]) for key in memory_drafts.REVIEW_FIELDS}
    try:
        prepared = curator_drafts.prepare(world, scope, prepare_raw, allowed_uids=set(allowed))
        curator_drafts.recheck(world, scope, prepared)
    except draft_policy.DraftError as exc:
        raise MemoryReviewError("该条目未通过现有治理草案规则：" + str(exc),
                                "draft_rejected", 422) from exc
    except (sqlite3.Error, OSError) as exc:
        raise MemoryReviewError("治理草案规则暂时无法核对。", "unavailable", 503) from exc
    try:
        trial_report = trials.compare(world, index, scope, prepared, before_ms=before_ms)
    except (sqlite3.Error, OSError):
        trial_report = {"status": "unavailable", "summary": "隔离试查暂时不可用，本次未评分。",
                        "cases": [], "method": ""}
    if not isinstance(trial_report, dict):
        trial_report = {"status": "unavailable", "summary": "隔离试查未返回有效结果。",
                        "cases": [], "method": ""}
    trial_view = _trial_display(trial_report)
    review_ready, review_reason = _trial_readiness(trial_view)
    base_binding = _binding_base_from(draft, content, scope, account, room, event, trigger,
                                      before_ms, context_digest, prepared, raw_item, sources, item_index)
    binding = {**base_binding, "trial": trial_view}
    base_binding_digest = _digest(base_binding)
    binding_digest = _digest(binding)
    token = TOKEN_PREFIX + binding_digest
    draft_meta = {
        "id": draft["id"], "event_id": draft.get("event_id"), "turn_id": draft.get("turn_id"),
        "revision": draft["revision"], "status": draft["status"],
        "created_ms": draft.get("created_ms"), "updated_ms": draft.get("updated_ms"),
    }
    source_display = [{
        "uid": source["uid"], "sender": source["sender_name"], "ts_ms": source["ts_ms"],
        "quote": source["quote"], "content_digest": source["content_digest"],
    } for source in sources]
    display = {
        "scope": {"account": account, "room": room},
        "draft": dict(draft_meta),
        "item": {
            "index": item_index, "total": len(candidates), "action": prepared["action"],
            "kind": prepared["kind"], "target": prepared["target"], "title": prepared["title"],
            "before": deepcopy(prepared.get("before")), "after": deepcopy(prepared.get("after")),
            "reason": prepared["reason"], "evidence": list(prepared["evidence"]),
            "positives": list(prepared["positives"]), "negatives": list(prepared["negatives"]),
            "sources": source_display,
        },
        "trial": deepcopy(trial_view),
    }
    candidate = deepcopy(prepared)
    candidate["sources"] = deepcopy(sources)
    candidate["trial"] = _trial_candidate(trial_report)
    candidate["preview_token"] = token
    candidate["review_ready"] = review_ready
    candidate["review_reason"] = review_reason
    return {
        "status": "ok", "scope": {"account": account, "room": room},
        "draft": draft_meta, "item": {"index": item_index, "total": len(candidates)},
        "display": display, "trial": deepcopy(trial_view), "candidate": candidate,
        "preview_token": token, "base_binding_digest": base_binding_digest,
        "binding_digest": binding_digest,
        "review_ready": review_ready, "review_reason": review_reason,
        "notice": ("只读治理预览，已做隔离正反例试查；未送审、未批准、未写入正式库或工作库。"
                   if review_ready else
                   "隔离试查未评分，本次仅可查看，不能作为已核对送审依据；未送审、未批准、未写入正式库或工作库。"),
    }


def _preflight_bound(world, account, room, draft_id, item_index):
    """锁内 prepare 之前的轻量重验：授权、当前稿、可靠事件、上下文与来源；不触碰历史提案。"""
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id)
    event = _validate_event(world, draft, content, account, room)
    allowed, bots, trigger, before_ms, context_digest = _context_for(world, account, room, event, content)
    try:
        candidates = memory_drafts.review_candidates(content)
    except (ValueError, TypeError) as exc:
        raise MemoryReviewError("记忆工作稿条目格式无效。", "draft_invalid") from exc
    if type(item_index) is not int or not 0 <= item_index < len(candidates):
        _fail("请选择本份记忆工作稿中的有效条目。", "item_index_invalid", 404)
    items = content.get("items")
    if not isinstance(items, list) or len(items) != len(candidates):
        _fail("记忆工作稿条目数量不一致。", "draft_invalid")
    raw_item = items[item_index]
    candidate_raw = candidates[item_index]
    sources = _validate_sources(world, room, candidate_raw, raw_item, allowed, bots, trigger)
    range_start_ms = min((item["ts_ms"] for item in allowed.values()), default=trigger["ts_ms"])
    return {
        "scope": scope, "draft": draft, "content": content, "event": event,
        "allowed": allowed, "bots": bots, "trigger": trigger, "before_ms": before_ms,
        "context_digest": context_digest, "candidates": candidates,
        "item_index": item_index, "raw_item": raw_item, "candidate_raw": candidate_raw,
        "sources": sources, "range_start_ms": int(range_start_ms),
        "range_end_ms": int(before_ms),
    }


def _finish_prepared_bound(world, pre_state):
    """在预检之后调用既有 curator.drafts.prepare/recheck；冲突会在此暴露，供调用方先识别已有结果。"""
    scope, allowed = pre_state["scope"], pre_state["allowed"]
    candidate_raw = pre_state["candidate_raw"]
    prepare_raw = {key: deepcopy(candidate_raw[key]) for key in memory_drafts.REVIEW_FIELDS}
    try:
        prepared = curator_drafts.prepare(world, scope, prepare_raw, allowed_uids=set(allowed))
        curator_drafts.recheck(world, scope, prepared)
    except draft_policy.DraftError as exc:
        raise MemoryReviewError("该条目未通过现有治理草案规则：" + str(exc),
                                "draft_rejected", 422) from exc
    except (sqlite3.Error, OSError) as exc:
        raise MemoryReviewError("治理草案规则暂时无法核对。", "unavailable", 503) from exc
    state = dict(pre_state)
    state["prepared"] = prepared
    return state


def _prepare_bound(world, account, room, draft_id, item_index):
    """短事务内也可用的轻量重验：不跑备份、试查或模型；只读取工作稿和权威行。"""
    return _finish_prepared_bound(world, _preflight_bound(world, account, room, draft_id, item_index))


def preview(world, index, account, room, draft_id, item_index=0):
    """只读预览一份属于当前账号群 pending_review 记忆工作稿的单个条目；不调用模型、不写任何库。"""
    return _build_bound(world, index, account, room, draft_id, item_index)


def recheck(world, index, account, room, draft_id, item_index, preview_token):
    """按服务端当前世界库、工作库和隔离试查重新派生候选，并核对预览绑定令牌；不接收前端草案。"""
    if not _token_format_ok(preview_token):
        _fail("请先完成只读预览，再提交服务端核对。", "preview_token_invalid", 422)
    fresh = _build_bound(world, index, account, room, draft_id, item_index)
    try:
        same = hmac.compare_digest(preview_token.encode("ascii"), fresh["preview_token"].encode("ascii"))
    except (TypeError, UnicodeError):
        _fail("预览令牌格式无效，请重新预览。", "preview_token_invalid", 422)
    if not same:
        _fail("预览后工作稿、条目、证据、上下文或目标版本已变化，请重新预览。", "preview_stale", 409)
    if not fresh["review_ready"]:
        _fail(fresh["review_reason"] or "隔离试查未评分，不能作为已核对送审依据。",
              "trial_unavailable", 503)
    return {
        **fresh, "rechecked": True,
        "notice": "已按当前世界库、工作库与隔离试查重新核对；未送审、未批准、未写入正式库或工作库。",
    }


def _world_path(world):
    try:
        for row in world.execute("PRAGMA database_list"):
            if row[1] == "main":
                return row[2] or None
    except sqlite3.Error:
        return None
    return None


def _submission_run_id(account, room, draft, item_index):
    return RUN_PREFIX + _digest(["memory-review-submit-run-v1", account, room,
                                 draft.get("owner"), draft.get("audience"), draft["id"],
                                 draft["revision"], item_index])[:40]


def _translate_submission_error(exc):
    if isinstance(exc, MemoryReviewError) and exc.code == "draft_rejected":
        cause = exc.__cause__
        if (isinstance(cause, draft_policy.DraftError)
                and getattr(cause, "code", "") in ("duplicate_pending", "pending_name",
                                                     "already_reviewed", "no_change")):
            return MemoryReviewError(
                "已有相同内容但不同证据或来源的待审提案，不能误关联为本次提交；请先核对既有提案。",
                "proposal_conflict", 409)
    return exc


def _manual_steps(pid=None, item_index=0):
    if pid is None:
        detail = f"已确认记忆工作稿第 {item_index + 1} 项，正在创建待审提案。"
    else:
        detail = f"已确认记忆工作稿第 {item_index + 1} 项并创建待审提案 #{pid}，未自动批准。"
    return [{"phase": "tool_call", "tool_name": "记忆工作稿人工确认",
             "result_summary": detail, "ok": True, "code": "ok", "elapsed_ms": 0, "tokens": 0}]


def _manual_summary(pid=None, item_index=0):
    text = "人工确认记忆工作稿单项送审；仅创建待审提案与手工整理记录，不自动批准、不写正式对象。"
    if pid is not None:
        text += f" 提案 #{pid}。"
    return text


def _insert_manual_run(world, run_id, state, room):
    draft = state["draft"]
    task = (f"人工确认记忆工作稿 {draft['id']} 修订 {draft['revision']} "
            f"第 {state['item_index'] + 1} 项送审")
    now = utc_now_iso()
    world.execute("""INSERT INTO curator_runs
        (run_id,trigger,scope_id,time_range_json,charter_version,model_info_json,task_description,
         steps_json,usage_json,summary,status,created_at,started_at,finished_at)
        VALUES(?,'manual',?,?,?,?,?,?,?,?,?,?,?,?)""",
        (run_id, room,
         _json({"start_ts_ms": state["range_start_ms"], "end_ts_ms": state["range_end_ms"]}),
         memory_drafts.DRAFT_FORMAT,
         _json({"provider": "studio-govern", "model_id": "human-confirm"}),
         task, _json(_manual_steps(None, state["item_index"])),
         _json({"total_tokens": 0, "calls": 0, "steps": 1}),
         _manual_summary(None, state["item_index"]),
         "completed", now, now, now))


@contextmanager
def _lock_work(world_path):
    """仅以 BEGIN IMMEDIATE 锁住私有工作库防并发覆盖，不执行 DDL、不改任何行。"""
    path = worklog.location(world_path)
    root = Path(world_path).resolve().parent
    if (not path.is_file() or path.is_symlink() or path.resolve().parent != root
            or path.stat().st_nlink != 1
            or "wechat-ai-bot-v3" in (part.casefold() for part in path.resolve().parts)):
        raise ValueError("需要独立的 Studio 工作库。")
    with closing(db.connect(path)) as guard:
        guard.execute("BEGIN IMMEDIATE")
        try:
            yield guard
        finally:
            if guard.in_transaction:
                guard.rollback()


def _submission_meta(state, fresh, account, room, run_id):
    scope, draft, content, prepared = state["scope"], state["draft"], state["content"], state["prepared"]
    return {
        "version": SUBMISSION_VERSION, "run_id": run_id,
        "scope": {"account": account, "room": room, "global": scope.global_scope_id,
                  "account_scope": scope.account_scope_id, "group_scope": scope.group_scope_id},
        "owner": draft.get("owner"), "audience": draft.get("audience"),
        "draft": {"id": draft["id"], "event_id": draft.get("event_id"),
                  "turn_id": draft.get("turn_id"), "revision": draft["revision"],
                  "content_digest": _digest(content)},
        "item": {"index": state["item_index"], "total": len(state["candidates"]),
                 "raw_digest": _digest(state["raw_item"]),
                 "fingerprint": prepared["fingerprint"], "action": prepared["action"],
                 "kind": prepared["kind"], "target": prepared["target"],
                 "base_version": prepared["base_version"],
                 "evidence": list(prepared["evidence"]),
                 "source_hashes": prepared["source_hashes"]},
        "preview": {"base_binding_digest": fresh["base_binding_digest"],
                    "binding_digest": fresh["binding_digest"]},
    }


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _meta_identity_ok(meta, scope, draft, account, room, run_id, item_index):
    if not isinstance(meta, dict) or meta.get("version") != SUBMISSION_VERSION:
        return False
    if meta.get("run_id") != run_id:
        return False
    scope_meta = meta.get("scope")
    if not isinstance(scope_meta, dict):
        return False
    if (scope_meta.get("account") != account or scope_meta.get("room") != room
            or scope_meta.get("global") != scope.global_scope_id
            or scope_meta.get("account_scope") != scope.account_scope_id
            or scope_meta.get("group_scope") != scope.group_scope_id):
        return False
    if meta.get("owner") != draft.get("owner") or meta.get("audience") != draft.get("audience"):
        return False
    draft_meta = meta.get("draft")
    item_meta = meta.get("item")
    if not isinstance(draft_meta, dict) or not isinstance(item_meta, dict):
        return False
    if (draft_meta.get("id") != draft.get("id") or draft_meta.get("event_id") != draft.get("event_id")
            or draft_meta.get("turn_id") != draft.get("turn_id")
            or draft_meta.get("revision") != draft.get("revision")):
        return False
    return type(item_meta.get("index")) is int and item_meta.get("index") == item_index


def _meta_current_ok(meta, content, item_index):
    draft_meta = meta.get("draft") if isinstance(meta, dict) else None
    item_meta = meta.get("item") if isinstance(meta, dict) else None
    if not isinstance(draft_meta, dict) or not isinstance(item_meta, dict):
        return False
    if draft_meta.get("content_digest") != _digest(content):
        return False
    items = content.get("items")
    if not isinstance(items, list) or not 0 <= item_index < len(items):
        return False
    raw_item = items[item_index]
    if not isinstance(raw_item, dict) or item_meta.get("raw_digest") != _digest(raw_item):
        return False
    total = item_meta.get("total")
    return total is None or total == len(items)


def _meta_token_ok(meta, preview_token):
    preview = meta.get("preview") if isinstance(meta, dict) else None
    if not isinstance(preview, dict) or not _token_format_ok(preview_token):
        return False
    base_digest, binding_digest = preview.get("base_binding_digest"), preview.get("binding_digest")
    for value in (base_digest, binding_digest):
        if (not isinstance(value, str) or len(value) != 64
                or any(char not in TOKEN_HEX for char in value)):
            return False
    expected = TOKEN_PREFIX + binding_digest
    try:
        return hmac.compare_digest(preview_token.encode("ascii"), expected.encode("ascii"))
    except (TypeError, UnicodeError):
        return False


def _meta_proposal_ok(meta, row):
    proposal = meta.get("proposal") if isinstance(meta, dict) else None
    if not isinstance(proposal, dict):
        return False
    return (proposal.get("id") == row["id"]
            and meta.get("run_id") == row["run_id"]
            and proposal.get("idempotency_key") == row["idempotency_key"]
            and proposal.get("action_type") == row["action_type"]
            and proposal.get("target_object_id") == row["target_object_id"]
            and proposal.get("base_version") == row["base_version"])


def _lookup_submission(world, scope, draft, content, account, room, run_id, item_index,
                       preview_token=None):
    rows = world.execute("""SELECT id,run_id,action_type,target_object_id,base_version,
        idempotency_key,review_status,reviewed_by,reviewed_at,review_note,diff_json
        FROM proposals WHERE run_id=? ORDER BY id""", (run_id,)).fetchall()
    if not rows:
        return "none", None, None
    stale = False
    for row in rows:
        try:
            diff = json.loads(row["diff_json"] or "{}")
        except (TypeError, ValueError):
            continue
        meta = diff.get("memory_review_submission") if isinstance(diff, dict) else None
        if not _meta_identity_ok(meta, scope, draft, account, room, run_id, item_index):
            continue
        if not _meta_proposal_ok(meta, row):
            continue
        if not _meta_current_ok(meta, content, item_index):
            stale = True
            continue
        if preview_token is not None and not _meta_token_ok(meta, preview_token):
            stale = True
            continue
        return "found", row, meta
    if stale:
        return "stale", None, None
    return "conflict", None, None


def _submission_view(row, draft, content, item_index, run_id, account, room, *, created, meta):
    total = len(content.get("items") or [])
    binding = meta.get("preview", {}).get("binding_digest", "") if isinstance(meta, dict) else ""
    return {
        "status": "ok", "scope": {"account": account, "room": room},
        "draft": {"id": draft["id"], "event_id": draft.get("event_id"),
                  "turn_id": draft.get("turn_id"), "revision": draft["revision"],
                  "status": draft["status"]},
        "item": {"index": item_index, "total": total}, "run_id": run_id,
        "proposal_id": row["id"], "review_status": row["review_status"],
        "created": created, "duplicate": not created, "binding_digest": binding,
        "notice": ("已创建待审提案与手工整理记录；未自动批准，未写正式对象。" if created else
                   "已按原绑定返回既有提案；审批结果以 world 当前状态为准，本次未新增写入。"),
    }


def _item_submission_status(world, scope, draft, content, account, room, item_index):
    items = content.get("items")
    if type(item_index) is not int or not isinstance(items, list) or not 0 <= item_index < len(items):
        _fail("请选择本份记忆工作稿中的有效条目。", "item_index_invalid", 404)
    run_id = _submission_run_id(account, room, draft, item_index)
    state, row, meta = _lookup_submission(world, scope, draft, content, account, room,
                                          run_id, item_index, None)
    bound = state == "found" and row is not None
    return {
        "status": "ok", "scope": {"account": account, "room": room},
        "draft": {"id": draft["id"], "event_id": draft.get("event_id"),
                  "turn_id": draft.get("turn_id"), "revision": draft["revision"],
                  "status": draft["status"]},
        "item": {"index": item_index, "total": len(items)}, "run_id": run_id,
        "bound": bound, "proposal_id": row["id"] if bound else None,
        "review_status": row["review_status"] if bound else None,
        "reviewed_by": row["reviewed_by"] if bound else "",
        "reviewed_at": row["reviewed_at"] if bound else None,
        "review_note": row["review_note"] if bound else "",
        "approved": bool(bound and row["review_status"] == "approved"),
        "draft_status": draft["status"], "draft_content_status": content.get("status"),
    }


def submission_status(world, account, room, draft_id, item_index=0):
    """只读查询单项在 world 中的提案/审批状态；不把多稿整稿标为已审，也不写工作库。"""
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id, require_pending=False)
    return _item_submission_status(world, scope, draft, content, account, room, item_index)


def draft_submissions(world, account, room, draft_id):
    """只读按项汇总当前工作稿的 world 审批状态；工作稿行本身始终保持 pending_review 语义。"""
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id, require_pending=False)
    items = content.get("items")
    states = [_item_submission_status(world, scope, draft, content, account, room, index)
              for index in range(len(items))]
    return {
        "status": "ok", "scope": {"account": account, "room": room},
        "draft": {"id": draft["id"], "event_id": draft.get("event_id"),
                  "turn_id": draft.get("turn_id"), "revision": draft["revision"],
                  "status": draft["status"], "content_status": content.get("status")},
        "items": states,
        "submitted_count": sum(1 for item in states if item["bound"]),
        "pending_count": sum(1 for item in states if item["review_status"] == "pending"),
        "approved_count": sum(1 for item in states if item["approved"]),
    }


def _recover_exact_submission(world, account, room, draft_id, item_index, run_id, preview_token):
    """外层重验遇到历史冲突时，只复用当前授权/稿件/token 与实际提案完全一致的同一提交。"""
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id)
    items = content.get("items")
    if (type(item_index) is not int or not isinstance(items, list)
            or not 0 <= item_index < len(items)):
        _fail("请选择本份记忆工作稿中的有效条目。", "item_index_invalid", 404)
    if _submission_run_id(account, room, draft, item_index) != run_id:
        _fail("工作稿修订或条目已变化，请重新预览后提交。", "preview_stale", 409)
    state, row, meta = _lookup_submission(world, scope, draft, content, account, room,
                                          run_id, item_index, preview_token)
    if state == "found":
        return _submission_view(row, draft, content, item_index, run_id, account, room,
                                created=False, meta=meta)
    if state == "stale":
        _fail("预览后工作稿、来源、上下文或目标版本已变化，请重新预览。", "preview_stale", 409)
    if state == "conflict":
        _fail("该条目已有无法精确对应的其他提案，未关联为本次提交。", "proposal_conflict", 409)
    return None


def submit(world, index, account, room, draft_id, item_index, preview_token, *, confirm=False):
    """人工确认一项记忆工作稿并送审；写外试查，短事务仅建有稳定绑定的待审提案与手工记录。"""
    if confirm is not True:
        _fail("请明确确认本次记忆工作稿单项送审。", "confirm_required", 400)
    if not _token_format_ok(preview_token):
        _fail("请先完成只读预览，再提交人工确认。", "preview_token_invalid", 422)
    try:
        if world.in_transaction:
            _fail("请先结束外部写事务；隔离试查必须在写事务外完成。", "transaction_active", 409)
    except sqlite3.Error as exc:
        raise MemoryReviewError("世界库暂时无法核对事务状态。", "unavailable", 503) from exc
    scope = _scope(world, account, room)
    draft, content = _load_draft(world, account, room, draft_id)
    items = content.get("items")
    if (type(item_index) is not int or not isinstance(items, list)
            or not 0 <= item_index < len(items)):
        _fail("请选择本份记忆工作稿中的有效条目。", "item_index_invalid", 404)
    run_id = _submission_run_id(account, room, draft, item_index)
    found, row, meta = _lookup_submission(world, scope, draft, content, account, room,
                                          run_id, item_index, preview_token)
    if found == "found":
        return _submission_view(row, draft, content, item_index, run_id, account, room,
                                created=False, meta=meta)
    if found == "stale":
        _fail("预览后工作稿、来源、上下文或目标版本已变化，请重新预览。", "preview_stale", 409)
    if found == "conflict":
        _fail("该条目已有无法精确对应的其他提案，未关联为本次提交。", "proposal_conflict", 409)
    try:
        fresh = recheck(world, index, account, room, draft_id, item_index, preview_token)
    except MemoryReviewError as exc:
        translated = _translate_submission_error(exc)
        if translated is not exc:
            recovered = _recover_exact_submission(world, account, room, draft_id, item_index,
                                                  run_id, preview_token)
            if recovered is not None:
                return recovered
            raise translated from exc
        raise
    if not fresh.get("review_ready"):
        _fail("隔离试查未评分，不能作为已核对送审依据。", "trial_unavailable", 503)
    world_path = _world_path(world)
    if not world_path:
        _fail("人工送审需要可持久化的工作库路径。", "unavailable", 503)
    try:
        with _lock_work(world_path):
            with repo.transaction(world):
                try:
                    pre_state = _preflight_bound(world, account, room, draft_id, item_index)
                except MemoryReviewError as exc:
                    translated = _translate_submission_error(exc)
                    if translated is exc:
                        raise
                    raise translated from exc
                if _submission_run_id(account, room, pre_state["draft"], item_index) != run_id:
                    _fail("工作稿修订或条目已变化，请重新预览后提交。", "preview_stale", 409)
                pre_scope, pre_draft, pre_content = (pre_state["scope"], pre_state["draft"],
                                                      pre_state["content"])
                raced, raced_row, raced_meta = _lookup_submission(
                    world, pre_scope, pre_draft, pre_content, account, room,
                    run_id, item_index, preview_token)
                if raced == "found":
                    return _submission_view(raced_row, pre_draft, pre_content, item_index,
                                            run_id, account, room, created=False, meta=raced_meta)
                if raced == "stale":
                    _fail("预览后工作稿、来源、上下文或目标版本已变化，请重新预览。",
                          "preview_stale", 409)
                if raced == "conflict":
                    _fail("该条目已有无法精确对应的其他提案，未关联为本次提交。",
                          "proposal_conflict", 409)
                try:
                    state = _finish_prepared_bound(world, pre_state)
                except MemoryReviewError as exc:
                    translated = _translate_submission_error(exc)
                    if translated is exc:
                        raise
                    raise translated from exc
                inside_base = _digest(_binding_base_from(
                    state["draft"], state["content"], state["scope"], account, room,
                    state["event"], state["trigger"], state["before_ms"], state["context_digest"],
                    state["prepared"], state["raw_item"], state["sources"], item_index))
                if inside_base != fresh.get("base_binding_digest"):
                    _fail("预览后工作稿、来源、事件、上下文或目标版本已变化，请重新预览。",
                          "preview_stale", 409)
                inner_scope, inner_draft, inner_content = state["scope"], state["draft"], state["content"]
                again, existing_row, existing_meta = _lookup_submission(
                    world, inner_scope, inner_draft, inner_content, account, room,
                    run_id, item_index, preview_token)
                if again == "found":
                    return _submission_view(existing_row, inner_draft, inner_content, item_index,
                                            run_id, account, room, created=False, meta=existing_meta)
                if again == "stale":
                    _fail("预览后工作稿、来源、上下文或目标版本已变化，请重新预览。",
                          "preview_stale", 409)
                if again == "conflict":
                    _fail("该条目已有无法精确对应的其他提案，未关联为本次提交。",
                          "proposal_conflict", 409)
                _insert_manual_run(world, run_id, state, room)
                submit_draft = deepcopy(state["prepared"])
                submit_draft["trial"] = deepcopy(fresh["candidate"]["trial"])
                try:
                    pid = curator_drafts.submit(world, inner_scope, submit_draft, run_id=run_id)
                except draft_policy.DraftError as exc:
                    if exc.code in ("duplicate_pending", "pending_name", "already_reviewed", "no_change"):
                        raise MemoryReviewError(
                            "已有相同内容但不同证据或来源的待审提案，不能误关联为本次提交；请先核对既有提案。",
                            "proposal_conflict", 409) from exc
                    raise MemoryReviewError("治理草案未能提交：" + str(exc), "draft_rejected", 422) from exc
                actual = world.execute("""SELECT id,run_id,action_type,target_object_id,base_version,
                    idempotency_key,review_status,reviewed_by,reviewed_at,review_note,diff_json
                    FROM proposals WHERE id=?""", (pid,)).fetchone()
                expected_key = draft_policy.key(draft_policy.guard(state["prepared"]))
                if (actual is None or actual["run_id"] != run_id
                        or actual["idempotency_key"] != expected_key
                        or actual["action_type"] != state["prepared"]["action"]
                        or actual["target_object_id"] != state["prepared"]["target"]
                        or actual["base_version"] != state["prepared"]["base_version"]
                        or actual["review_status"] != "pending"):
                    raise MemoryReviewError(
                        "已有相同内容但不同证据或来源的待审提案，不能误关联为本次提交；请先核对既有提案。",
                        "proposal_conflict", 409)
                try:
                    diff = json.loads(actual["diff_json"] or "{}")
                except (TypeError, ValueError) as exc:
                    raise MemoryReviewError("提案审阅记录格式异常，未完成绑定。", "unavailable", 503) from exc
                if not isinstance(diff, dict):
                    raise MemoryReviewError("提案审阅记录格式异常，未完成绑定。", "unavailable", 503)
                meta = _submission_meta(state, fresh, account, room, run_id)
                meta["proposal"] = {"id": pid, "idempotency_key": actual["idempotency_key"],
                                    "action_type": actual["action_type"],
                                    "target_object_id": actual["target_object_id"],
                                    "base_version": actual["base_version"]}
                diff["memory_review_submission"] = meta
                world.execute("UPDATE proposals SET diff_json=? WHERE id=? AND run_id=?",
                              (_json(diff), pid, run_id))
                world.execute("UPDATE curator_runs SET steps_json=?, summary=? WHERE run_id=?",
                              (_json(_manual_steps(pid, item_index)),
                               _manual_summary(pid, item_index), run_id))
                return _submission_view(actual, inner_draft, inner_content, item_index,
                                        run_id, account, room, created=True, meta=meta)
    except MemoryReviewError:
        raise
    except sqlite3.Error as exc:
        raise MemoryReviewError("人工送审未能原子写入，已整体回滚。", "unavailable", 503) from exc
    except (OSError, ValueError) as exc:
        raise MemoryReviewError("工作库暂时无法锁定或写入，未创建提案。", "unavailable", 503) from exc


__all__ = [
    "MemoryReviewError", "preview", "recheck", "submit", "submission_status", "draft_submissions",
]
