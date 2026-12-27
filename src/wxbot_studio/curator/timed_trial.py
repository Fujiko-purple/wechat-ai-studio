"""R5 治理时效只读试查适配器。

独立只读：把模型受限参数与服务端已核材料转换为 longitudinal.MemberRecord /
trial_member_claim 的时效试查结果；不接主循环、不写库、不输出标识或材料原文。

最小签名：
    call_tool(world, arguments, *, scope_set, object_versions, batch, server_range) -> dict

服务端输入：
- world：只读 SQLite 连接（仅执行 SELECT）。
- scope_set：服务端解析的 ScopeSet（global/account/group）。
- object_versions：{object_id: 已查阅版本}；仅已在此映射中的已见 member/episode 可用。
- batch：{"m1": manifest.Piece, ...} 已核批次；被引用的每片都重新对真实消息重核
  （uid、stamp、同群、文本切片、发言身份、引用与机器人标记），并比对来源身份与版本。
- server_range：{"time_from_ms","time_to_ms","before_ms","known_as_of_ms"} 为服务端
  任务时窗上限与权威已知截止；模型窗口与 known_as_of 不得超出。

模型 arguments 仅允许五键：object、window、evidence、counterexamples、claim_kind。
- object：已见 member/episode 整数对象 id；
- window：{"time_from_ms","time_to_ms","before_ms","valid_at_ms"[,"known_as_of_ms"]}；
- evidence：1 至 20 个本批 mN 正例标签；counterexamples：0 至 40 个本批 mN 反例标签；
- claim_kind：event | time_bound_dynamic；permanent/trait/profile/durable/stable 拒绝。

语义：
- 证据核验复用 ontology.timed_evidence.collect_timed_evidence：成员须精确本人 wxid、
  已审批来源、同一群；话题须显式区间与真实 episode_msg 来源；区分有效时刻 valid_at_ms
  与已知时间 known_as_of_ms。
- 仅把可证原话构造为 kind="event" 的 MemberRecord（发生时刻取消息 ts_ms）。不读取
  recent_status/profile 文本，不凭近期文本推断持续期。只有话题在 episodes 表中有
  明确有限 [start_ts_ms,end_ts_ms) 时才构造 time_bound_dynamic 记录；无有限区间拒绝。
- 同群同人的后续引用（quote_uid 指向本批已核正例且时间更晚）不是正式撤回或更正：
  仅当显式列入 counterexamples 时标记“关联反例待核对”并保守否决本次试查；绝不构造
  MemberCorrection，也不伪称 retracted/superseded。真实来源被正式修改或撤销后旧指纹
  失效（revalidate_timed_evidence 失败），旧批次片段因身份/版本/stamp 不匹配被拒。
- 输出白名单：ok、allowed、code、message、object_kind、claim_kind、persistent_allowed、
  time_bound、identity_checked、time_checked、validity、evidence_summary。不含对象、
  成员、消息或记录标识，不含 wxid、身份摘要、原话或工作稿原文，不写库。
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from ..core import message_text
from ..ontology import timed_evidence
from . import longitudinal, manifest

TOOL_NAME = "trial_timed_claim"
CLAIM_KINDS = ("event", "time_bound_dynamic")
PERMANENT_KINDS = frozenset({"permanent", "trait", "profile", "durable", "stable"})
ARGUMENT_KEYS = frozenset({"object", "window", "evidence", "counterexamples", "claim_kind"})
WINDOW_KEYS = frozenset({"time_from_ms", "time_to_ms", "before_ms", "valid_at_ms", "known_as_of_ms"})
SERVER_RANGE_KEYS = frozenset({"time_from_ms", "time_to_ms", "before_ms", "known_as_of_ms"})
MAX_EVIDENCE_LABELS = 20
MAX_COUNTEREXAMPLE_LABELS = 40
_MAX_MS = 2**63
_LABEL_RE = re.compile(r"m[1-9][0-9]{0,2}")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,79}")

def _is_int(value: Any) -> bool:
    return type(value) is int


def _safe_code(value: Any, default: str = "trial_unavailable") -> str:
    return value if isinstance(value, str) and _CODE_RE.fullmatch(value) else default


def _reject(code: Any, message: str | None = None, **extra: Any) -> dict[str, Any]:
    out = {
        "ok": False,
        "allowed": False,
        "code": _safe_code(code),
        "message": message or "时效试查请求未通过校验，已安全拒绝。",
        "persistent_allowed": False,
        "time_bound": True,
    }
    out.update(extra)
    return out


def _opaque(namespace: str, *parts: Any) -> str:
    raw = "\0".join([namespace, *[str(part) for part in parts]])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _identity_digest(kind: str, group: int, obj: int, wxid: str = "") -> str:
    return "tid:" + _opaque("timed-trial-identity", kind, group, obj, wxid)


def _record_id(group: int, obj: int, subject_kind: str, role: str, uid: str) -> str:
    return "r_" + _opaque("timed-trial-record", group, obj, subject_kind, role, uid)[:32]


def _source_ref(uid: str) -> str:
    return "s_" + _opaque("timed-trial-source", uid)[:24]


def _iso_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return int(stamp.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _parse_server_range(value: Any) -> dict[str, int] | None:
    if not isinstance(value, Mapping) or set(value.keys()) != SERVER_RANGE_KEYS:
        return None
    parsed: dict[str, int] = {}
    for key in SERVER_RANGE_KEYS:
        item = value[key]
        if not _is_int(item) or item < 0 or item >= _MAX_MS:
            return None
        parsed[key] = item
    if parsed["time_to_ms"] < parsed["time_from_ms"] or parsed["before_ms"] <= parsed["time_from_ms"]:
        return None
    return parsed


def _parse_window(value: Any, server: Mapping[str, int]) -> tuple[dict[str, int] | None, str]:
    required = {"time_from_ms", "time_to_ms", "before_ms", "valid_at_ms"}
    if not isinstance(value, Mapping) or not required <= set(value.keys()) or set(value.keys()) - WINDOW_KEYS:
        return None, "invalid_window"
    for key in required:
        item = value[key]
        if not _is_int(item) or item < 0 or item >= _MAX_MS:
            return None, "invalid_window"
    known = value.get("known_as_of_ms", server["known_as_of_ms"])
    if not _is_int(known) or known < 0 or known >= _MAX_MS:
        return None, "invalid_window"
    tf, tt, before, valid_at = (value["time_from_ms"], value["time_to_ms"], value["before_ms"], value["valid_at_ms"])
    if tt < tf or before <= tf or not (tf <= valid_at < before):
        return None, "invalid_window"
    if tf < server["time_from_ms"] or tt > server["time_to_ms"] or before > server["before_ms"]:
        return None, "window_exceeds_server_range"
    if known > server["known_as_of_ms"]:
        return None, "known_as_of_exceeds_server_range"
    return {"time_from_ms": tf, "time_to_ms": tt, "before_ms": before, "valid_at_ms": valid_at,
            "known_as_of_ms": known}, ""

def _parse_labels(value: Any, *, minimum: int, maximum: int) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or not minimum <= len(value) <= maximum:
        return None
    parsed: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _LABEL_RE.fullmatch(item) or item in parsed:
            return None
        parsed.append(item)
    return parsed


def _piece_field(piece: Any, name: str) -> Any:
    if isinstance(piece, Mapping):
        return piece.get(name)
    return getattr(piece, name, None)


def _verify_piece(world: Any, group: int, piece: Any) -> dict[str, Any] | None:
    uid = _piece_field(piece, "uid")
    stamp = _piece_field(piece, "stamp")
    part = _piece_field(piece, "part")
    parts = _piece_field(piece, "parts")
    text = _piece_field(piece, "text")
    sender = _piece_field(piece, "sender")
    ts = _piece_field(piece, "ts")
    quote = _piece_field(piece, "quote")
    robot = _piece_field(piece, "robot")
    if (not isinstance(uid, str) or not 1 <= len(uid) <= 200 or "\x00" in uid
            or not isinstance(stamp, str) or not stamp
            or not _is_int(part) or not _is_int(parts) or parts < 1 or part < 0 or part >= parts
            or not isinstance(text, str) or not isinstance(sender, str)
            or not _is_int(ts) or not 0 <= ts < _MAX_MS
            or not isinstance(quote, str) or type(robot) is not bool):
        return None
    try:
        row = manifest.source(world, group, uid)
        if row is None or int(row["group_scope_id"]) != group:
            return None
        if manifest.source_stamp(row) != stamp or int(row["ts_ms"]) != ts:
            return None
        if str(row["quote_uid"] or "") != quote or bool(row["robot"]) != robot:
            return None
        if (str(row["sender_name"] or "群成员")[:80]) != sender:
            return None
        raw = message_text.visible(row["content"]).text
        if parts != manifest.part_count(len(raw)):
            return None
        if raw[part * manifest.BATCH_CHARS:(part + 1) * manifest.BATCH_CHARS] != text:
            return None
        created_row = world.execute(
            "SELECT created_at FROM messages WHERE msg_uid=? AND group_scope_id=?", (uid, group)
        ).fetchone()
        if created_row is None:
            return None
        created = _iso_ms(created_row["created_at"])
        if created is None:
            return None
        return {
            "uid": uid, "raw": raw, "ts": ts, "stamp": stamp,
            "sender_wxid": str(row["sender_wxid"] or ""),
            "quote_uid": str(row["quote_uid"] or ""),
            "robot": bool(row["robot"]), "msg_created_ms": created,
        }
    except Exception:
        return None

_ROLE_BY_KIND = {"member": "member_evidence", "episode": "episode_msg"}


def _evidence_proof(world: Any, *, group: int, obj: int, object_kind: str,
                    entries: Any, info: Mapping[str, Any], member_wxid: str | None,
                    known_as_of: int) -> dict[str, Any] | None:
    """把已核 mN 片段绑定到对象真实来源（uid、来源角色、审批、身份、存储时间）。"""
    role = _ROLE_BY_KIND.get(object_kind)
    if role is None or not isinstance(entries, (list, tuple)):
        return None
    if object_kind == "member" and (not isinstance(member_wxid, str) or not member_wxid):
        return None
    sql = (
        "SELECT os.sharing_approved AS sharing_approved, os.approved_at AS approved_at, "
        "os.created_at AS source_created_at, msg.msg_uid AS msg_uid, msg.content AS content, "
        "msg.ts_ms AS ts_ms, msg.group_scope_id AS group_scope_id, msg.sender_wxid AS sender_wxid, "
        "msg.created_at AS msg_created_at FROM object_sources os "
        "JOIN messages msg ON msg.msg_uid=os.msg_uid "
        "WHERE os.object_id=? AND os.msg_uid=? AND os.source_role=?"
    )
    try:
        row = world.execute(sql, (obj, info["uid"], role)).fetchone()
        if row is None:
            return None
        if str(row["msg_uid"]) != info["uid"] or int(row["group_scope_id"]) != group:
            return None
        if int(row["ts_ms"]) != info["ts"]:
            return None
        raw = str(row["content"] or "")
        text = raw[:timed_evidence.MAX_CONTENT_CHARS]
        if info["raw"][:timed_evidence.MAX_CONTENT_CHARS] != text:
            return None
        matched = any(
            isinstance(entry, Mapping) and entry.get("role") == role
            and entry.get("ts_ms") == info["ts"] and entry.get("text") == text
            for entry in entries
        )
        if not matched:
            return None
        msg_created = _iso_ms(row["msg_created_at"])
        source_created = _iso_ms(row["source_created_at"])
        if msg_created is None or source_created is None:
            return None
        if object_kind == "member":
            if str(row["sender_wxid"] or "") != member_wxid or info["robot"]:
                return None
            approved = _iso_ms(row["approved_at"])
            if int(row["sharing_approved"]) != 1 or approved is None:
                return None
        else:
            approved_raw = row["approved_at"]
            approved = _iso_ms(approved_raw) if approved_raw not in (None, "") else None
            if approved_raw not in (None, "") and approved is None:
                return None
        recorded = max(info["ts"], msg_created, source_created, approved or 0)
        if recorded > known_as_of:
            return None
        return {
            "uid": info["uid"], "ts": info["ts"], "text": text, "role": role,
            "msg_created_ms": msg_created, "source_created_ms": source_created,
            "approved_ms": approved, "recorded_at": recorded,
            "record_id": _record_id(group, obj, object_kind, role, info["uid"]),
            "source_ref": _source_ref(info["uid"]),
        }
    except Exception:
        return None

def _followup_association(info: Mapping[str, Any], *, group: int, object_kind: str,
                          member_wxid: str | None, proofs_by_uid: Mapping[str, Mapping[str, Any]],
                          server: Mapping[str, int], known_as_of: int) -> dict[str, str] | None:
    """同群同人真实后续引用只作为补充/待核对反例；绝不据此构造撤回或更正。"""
    if object_kind != "member" or not isinstance(member_wxid, str) or not member_wxid:
        return None
    if info["robot"] or info["sender_wxid"] != member_wxid:
        return None
    quote = info["quote_uid"]
    if not isinstance(quote, str) or not quote:
        return None
    target = proofs_by_uid.get(quote)
    if target is None or info["ts"] <= target["ts"]:
        return None
    ts = info["ts"]
    if ts < server["time_from_ms"] or ts > server["time_to_ms"] or ts >= server["before_ms"]:
        return None
    known_time = max(ts, int(info["msg_created_ms"]))
    return {"status": "pending_review" if known_time <= known_as_of else "not_known_as_of"}


def _event_record(proof: Mapping[str, Any], *, group: int, obj: int, identity: str) -> Any:
    return longitudinal.MemberRecord(
        record_id=proof["record_id"], group_id=group, member_id=obj, identity_digest=identity,
        kind="event", summary=proof["text"], occurred_at_ms=proof["ts"],
        recorded_at_ms=proof["recorded_at"], source_refs=(proof["source_ref"],),
    )


def _topic_dynamic_record(proofs: list[Mapping[str, Any]], *, world: Any, group: int, obj: int,
                          identity: str, window: Mapping[str, int]) -> Any | None:
    try:
        ep = world.execute("SELECT start_ts_ms,end_ts_ms FROM episodes WHERE object_id=?", (obj,)).fetchone()
        objrow = world.execute("SELECT created_at,updated_at FROM objects WHERE id=?", (obj,)).fetchone()
    except Exception:
        return None
    if ep is None or objrow is None:
        return None
    start, end = ep["start_ts_ms"], ep["end_ts_ms"]
    if not _is_int(start) or not _is_int(end) or start < 0 or end <= start:
        return None
    created, updated = _iso_ms(objrow["created_at"]), _iso_ms(objrow["updated_at"])
    if created is None or updated is None:
        return None
    recorded = max([start, created, updated, *[int(proof["recorded_at"]) for proof in proofs]])
    if recorded > window["known_as_of_ms"]:
        return None
    record_id = "r_" + _opaque("timed-trial-topic-interval", group, obj, start, end)[:32]
    source_ref = "s_" + _opaque("timed-trial-topic-source", group, obj, start, end)[:24]
    return longitudinal.MemberRecord(
        record_id=record_id, group_id=group, member_id=obj, identity_digest=identity,
        kind="dynamic", summary="话题在显式有限区间内的已核原话", occurred_at_ms=start,
        recorded_at_ms=recorded, valid_from_ms=start, valid_to_ms=end, source_refs=(source_ref,),
    )

_TRIAL_MESSAGES = {
    "ok": "正反例均通过同群同身份、已知截止与有限时效核验。",
    "evidence_guard_rejected": "至少一条正例不满足同群同身份、已知截止、有限有效期或记录类型约束。",
    "counterexample_matched": "至少一条反例在当前身份与时间边界下仍有效，不能据此作分类辅助。",
    "permanent_fact_forbidden": "成员动态或事件只能支持时间受限的表达，不能提案为永久特质或人物画像。",
    "unknown_record": "证据或反例引用了不存在的成员记录，不能确认边界。",
}


def _safe_validity(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    mode = value.get("mode")
    valid_from, valid_until = value.get("valid_from_ms"), value.get("valid_until_ms")
    if mode not in ("occurrence", "time_bound"):
        return None
    if not _is_int(valid_from) or not _is_int(valid_until) or valid_from < 0 or valid_until <= valid_from:
        return None
    return {"mode": mode, "valid_from_ms": valid_from, "valid_until_ms": valid_until}


def _summarize_trial(trial: Mapping[str, Any], *, submitted: int,
                     associated: list[dict[str, str]]) -> dict[str, Any]:
    rejected = [
        {"reason": _safe_code(row.get("reason"), "rejected")}
        for row in (trial.get("rejected_evidence") or []) if isinstance(row, Mapping)
    ]
    counterexamples = []
    for row in (trial.get("counterexample_results") or []):
        if not isinstance(row, Mapping):
            continue
        reason = row.get("reason")
        counterexamples.append({
            "excluded": bool(row.get("excluded")),
            "reason": None if reason is None else _safe_code(reason, "unknown"),
        })
    supporting = trial.get("supporting_ids")
    return {
        "submitted": submitted,
        "supported": len(supporting) if isinstance(supporting, (list, tuple)) else 0,
        "rejected": rejected,
        "counterexamples": counterexamples,
        "associated_counterexamples": [
            {"status": _safe_code(item.get("status"), "unknown"), "reason": "same_person_followup_reference"}
            for item in associated
        ],
    }


def _trial_output(trial: Mapping[str, Any], *, object_kind: str, claim_kind: str,
                  submitted: int, associated: list[dict[str, str]], veto_pending: bool) -> dict[str, Any]:
    code = _safe_code(trial.get("code"))
    allowed = trial.get("allowed") is True
    summary = _summarize_trial(trial, submitted=submitted, associated=associated)
    if veto_pending and allowed:
        return {
            "ok": True, "allowed": False, "code": "counterexample_pending_review",
            "message": "关联反例待核对：同人后续引用只是补充线索，不能证明原记录失效或更正；本次试查保守否决。",
            "object_kind": object_kind, "claim_kind": claim_kind,
            "persistent_allowed": False, "time_bound": True,
            "identity_checked": True, "time_checked": True,
            "validity": None, "evidence_summary": summary,
        }
    return {
        "ok": True, "allowed": allowed, "code": code,
        "message": _TRIAL_MESSAGES.get(code, "时效试查未通过核验。"),
        "object_kind": object_kind, "claim_kind": claim_kind,
        "persistent_allowed": False, "time_bound": True,
        "identity_checked": True, "time_checked": True,
        "validity": _safe_validity(trial.get("validity")) if allowed else None,
        "evidence_summary": summary,
    }

_CLAIM_LABELS = {
    ("member", "event"): "成员本人在有限时段内的原话事件",
    ("member", "time_bound_dynamic"): "成员在有限时段内的状态",
    ("episode", "event"): "话题在显式区间内的原话事件",
    ("episode", "time_bound_dynamic"): "话题在显式有限区间内的状态",
}


def _validate_request(arguments: Any, server: Mapping[str, int]) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(arguments, Mapping):
        return None, "invalid_arguments"
    keys = set(arguments.keys())
    if not {"object", "window", "evidence", "claim_kind"} <= keys or keys - ARGUMENT_KEYS:
        return None, "invalid_arguments"
    obj = arguments["object"]
    if not _is_int(obj) or not 0 < obj < _MAX_MS:
        return None, "invalid_object"
    kind = arguments["claim_kind"]
    if not isinstance(kind, str) or (kind not in CLAIM_KINDS and kind not in PERMANENT_KINDS):
        return None, "invalid_claim_kind"
    if kind in PERMANENT_KINDS:
        return {"claim_kind": kind}, "permanent_fact_forbidden"
    window, error = _parse_window(arguments["window"], server)
    if window is None:
        return None, error
    evidence = _parse_labels(arguments["evidence"], minimum=1, maximum=MAX_EVIDENCE_LABELS)
    if evidence is None:
        return None, "invalid_evidence"
    counter = arguments.get("counterexamples", [])
    counterexamples = _parse_labels(counter, minimum=0, maximum=MAX_COUNTEREXAMPLE_LABELS)
    if counterexamples is None or set(evidence) & set(counterexamples):
        return None, "invalid_counterexamples"
    return {"obj": obj, "kind": kind, "window": window, "evidence": evidence,
            "counterexamples": counterexamples}, ""


def _resolve_version(object_versions: Any, obj: int) -> tuple[int | None, str]:
    if not isinstance(object_versions, Mapping):
        return None, "invalid_object_version"
    found = False
    version = None
    for key, value in object_versions.items():
        if type(key) is int and key == obj:
            found, version = True, value
            break
    if not found:
        return None, "object_not_seen"
    if not _is_int(version) or not 0 < version < _MAX_MS:
        return None, "invalid_object_version"
    return int(version), ""

def _load_context(world: Any, *, scope_set: Any, group: int, obj: int, version: int,
                  window: Mapping[str, int]) -> tuple[dict[str, Any] | None, str]:
    collected = timed_evidence.collect_timed_evidence(
        world, scope_set, object_id=obj, version=version,
        time_from_ms=window["time_from_ms"], time_to_ms=window["time_to_ms"],
        before_ms=window["before_ms"], known_as_of_ms=window["known_as_of_ms"],
    )
    if not isinstance(collected, Mapping) or collected.get("ok") is not True:
        reason = collected.get("reason") if isinstance(collected, Mapping) else None
        return None, _safe_code(reason, "evidence_unavailable")
    object_kind = collected.get("kind")
    if object_kind not in ("member", "episode"):
        return None, "unsupported_kind"
    member_wxid: str | None = None
    if object_kind == "member":
        try:
            mrow = world.execute("SELECT wxid FROM members WHERE object_id=?", (obj,)).fetchone()
            raw_wxid = mrow["wxid"] if mrow is not None else None
        except Exception:
            return None, "evidence_unavailable"
        if not isinstance(raw_wxid, str) or not raw_wxid.strip():
            return None, "evidence_unverified"
        member_wxid = raw_wxid.strip()
    entries = collected.get("evidence")
    if not isinstance(entries, (list, tuple)):
        return None, "evidence_unavailable"
    return {
        "object_kind": object_kind, "member_wxid": member_wxid,
        "identity": _identity_digest(object_kind, group, obj, member_wxid or ""),
        "entries": entries,
    }, ""

def _bind_proofs(world: Any, *, group: int, obj: int, context: Mapping[str, Any],
                 known_as_of: int, server: Mapping[str, int], request: Mapping[str, Any],
                 verified: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    object_kind = context["object_kind"]
    member_wxid = context["member_wxid"]
    entries = context["entries"]
    proofs: dict[str, dict[str, Any]] = {}
    for label in request["evidence"]:
        proof = _evidence_proof(
            world, group=group, obj=obj, object_kind=object_kind, entries=entries,
            info=verified[label], member_wxid=member_wxid, known_as_of=known_as_of,
        )
        if proof is None:
            return None, "evidence_unverified"
        proofs[label] = proof
    proofs_by_uid = {proof["uid"]: proof for proof in proofs.values()}
    counter_proofs: dict[str, dict[str, Any]] = {}
    associated: list[dict[str, str]] = []
    pending_veto = False
    for label in request["counterexamples"]:
        info = verified[label]
        proof = _evidence_proof(
            world, group=group, obj=obj, object_kind=object_kind, entries=entries,
            info=info, member_wxid=member_wxid, known_as_of=known_as_of,
        )
        if proof is not None:
            counter_proofs[label] = proof
        assoc = _followup_association(
            info, group=group, object_kind=object_kind, member_wxid=member_wxid,
            proofs_by_uid=proofs_by_uid, server=server, known_as_of=known_as_of,
        )
        if assoc is not None:
            associated.append(assoc)
            if assoc["status"] == "pending_review":
                pending_veto = True
        if proof is None and assoc is None:
            return None, "counterexample_unverified"
    return {"proofs": proofs, "counter_proofs": counter_proofs,
            "associated": associated, "pending_veto": pending_veto}, ""

def _trial_inputs(world: Any, *, group: int, obj: int, context: Mapping[str, Any],
                  bound: Mapping[str, Any], kind: str, request: Mapping[str, Any],
                  window: Mapping[str, int]) -> tuple[list[Any] | None, list[str] | None, list[str] | None, str]:
    object_kind, identity = context["object_kind"], context["identity"]
    proofs, counter_proofs = bound["proofs"], bound["counter_proofs"]
    if object_kind == "episode" and kind == "time_bound_dynamic":
        if counter_proofs:
            return None, None, None, "invalid_counterexamples"
        dynamic = _topic_dynamic_record(
            list(proofs.values()), world=world, group=group, obj=obj,
            identity=identity, window=window,
        )
        if dynamic is None:
            return None, None, None, "invalid_topic_interval"
        return [dynamic], [dynamic.record_id], [], ""
    records_by_id: dict[str, Any] = {}

    def ensure(proof: Mapping[str, Any]) -> str:
        rid = proof["record_id"]
        if rid not in records_by_id:
            records_by_id[rid] = _event_record(proof, group=group, obj=obj, identity=identity)
        return rid

    evidence_ids = list(dict.fromkeys(ensure(proofs[label]) for label in request["evidence"]))
    counter_ids = list(dict.fromkeys(
        ensure(counter_proofs[label]) for label in request["counterexamples"] if label in counter_proofs
    ))
    return list(records_by_id.values()), evidence_ids, counter_ids, ""

def call_tool(world: Any, arguments: Any, *, scope_set: Any, object_versions: Any,
              batch: Any, server_range: Any) -> dict[str, Any]:
    try:
        return _call(
            world, arguments, scope_set=scope_set, object_versions=object_versions,
            batch=batch, server_range=server_range,
        )
    except longitudinal.LongitudinalError as exc:
        return _reject(exc.code, "时效试查记录不符合约束，已安全拒绝。")
    except Exception:
        return _reject("trial_unavailable", "时效试查暂不可用，请稍后重试。")

def _call(world, arguments, *, scope_set, object_versions, batch, server_range):
    server = _parse_server_range(server_range)
    if server is None:
        return _reject("invalid_server_range", "服务端时效范围无效，未执行试查。")
    request, error = _validate_request(arguments, server)
    if error:
        extra = {}
        if isinstance(request, Mapping) and isinstance(request.get("claim_kind"), str):
            extra["claim_kind"] = request["claim_kind"]
        return _reject(error, **extra)
    obj, kind, window = request["obj"], request["kind"], request["window"]
    version, error = _resolve_version(object_versions, obj)
    if error:
        return _reject(error)
    if not isinstance(batch, Mapping):
        return _reject("invalid_batch")
    for label in request["evidence"]:
        if label not in batch:
            return _reject("evidence_not_in_batch")
    for label in request["counterexamples"]:
        if label not in batch:
            return _reject("counterexample_not_in_batch")
    group = getattr(scope_set, "group_scope_id", None)
    if not _is_int(group) or not 0 < group < _MAX_MS:
        return _reject("scope_denied")
    referenced = list(dict.fromkeys([*request["evidence"], *request["counterexamples"]]))
    verified = {}
    for label in referenced:
        info = _verify_piece(world, group, batch[label])
        if info is None:
            return _reject("batch_unverified", "批次片段与真实消息身份、内容或版本不符，未执行试查。")
        verified[label] = info
    context, error = _load_context(
        world, scope_set=scope_set, group=group, obj=obj, version=version, window=window,
    )
    if error:
        return _reject(error, "时效证据未通过身份、来源、版本、时点或范围核验。")
    bound, error = _bind_proofs(
        world, group=group, obj=obj, context=context, known_as_of=window["known_as_of_ms"],
        server=server, request=request, verified=verified,
    )
    if error:
        if error == "evidence_unverified":
            return _reject(error, "正例标签未通过真实来源身份、审批、版本或时点核验。")
        return _reject(error, "反例标签既非已核证据也不是同群同人的真实后续引用。")
    records, evidence_ids, counter_ids, error = _trial_inputs(
        world, group=group, obj=obj, context=context, bound=bound, kind=kind,
        request=request, window=window,
    )
    if error:
        return _reject(error)
    object_kind = context["object_kind"]
    claim_label = _CLAIM_LABELS[(object_kind, kind)]
    trial = longitudinal.trial_member_claim(
        records, (), group_id=group, member_id=obj, identity_digest=context["identity"],
        valid_at_ms=window["valid_at_ms"], known_as_of_ms=window["known_as_of_ms"],
        claim_label=claim_label, requested_claim_kind=kind,
        evidence_ids=evidence_ids, counterexample_ids=counter_ids,
    )
    if not isinstance(trial, Mapping):
        return _reject("trial_unavailable")
    return _trial_output(
        trial, object_kind=object_kind, claim_kind=kind, submitted=len(evidence_ids),
        associated=bound["associated"], veto_pending=bool(bound["pending_veto"]),
    )
