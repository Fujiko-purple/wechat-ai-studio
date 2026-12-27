"""ontology.timed_evidence - read-only time-bounded evidence adapter for constrained classification."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from . import scope_policy
from .members import nickname_key

MAX_EVIDENCE = 6
MAX_CONTENT_CHARS = 500
FINGERPRINT_VERSION = "timed-evidence-v1"

__all__ = ["MAX_EVIDENCE", "MAX_CONTENT_CHARS", "collect_timed_evidence", "revalidate_timed_evidence"]


def _reject(reason: str) -> dict[str, Any]:
    return {"ok": False, "supported": True, "reason": str(reason), "evidence": [],
            "metadata": None, "fingerprint": None}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _storage_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return int(stamp.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _digest(namespace: str, value: str) -> str:
    return hashlib.sha256((namespace + "\0" + str(value)).encode("utf-8")).hexdigest()


def _fingerprint(basis: Mapping[str, Any]) -> str:
    raw = json.dumps(basis, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _binding_state(conn: Any, scope_set: Any) -> tuple[dict[str, Any] | None, str]:
    """Directly verify current account/group enabled, account_groups active and version."""
    try:
        global_id = int(scope_set.global_scope_id)
        account_id = int(scope_set.account_scope_id)
        group_id = int(scope_set.group_scope_id)
        readable = {int(x) for x in scope_set.readable_ids()}
    except (AttributeError, TypeError, ValueError):
        return None, "scope_denied"
    if global_id <= 0 or account_id <= 0 or group_id <= 0:
        return None, "scope_denied"
    if not {global_id, account_id, group_id} <= readable:
        return None, "scope_denied"
    global_row = conn.execute("SELECT id FROM scopes WHERE id=? AND scope_type='global'", (global_id,)).fetchone()
    if global_row is None:
        return None, "scope_denied"
    row = conn.execute(
        "SELECT a.enabled AS account_enabled,g.enabled AS group_enabled,ag.state AS relation_state,"
        " ag.version AS relation_version,ag.updated_at AS relation_updated_at"
        " FROM accounts a JOIN groups g ON g.scope_id=?"
        " JOIN account_groups ag ON ag.account_scope_id=a.scope_id AND ag.group_scope_id=g.scope_id"
        " WHERE a.scope_id=? AND a.scope_type='account' AND g.scope_type='group'",
        (group_id, account_id),
    ).fetchone()
    if row is None:
        return None, "scope_denied"
    if not int(row["account_enabled"]):
        return None, "account_disabled"
    if not int(row["group_enabled"]):
        return None, "group_disabled"
    if str(row["relation_state"]) != "active":
        return None, "account_group_inactive"
    version = row["relation_version"]
    if not _is_int(version) or int(version) < 1:
        return None, "account_group_inactive"
    return {"global_scope_id": global_id, "account_scope_id": account_id, "group_scope_id": group_id,
            "readable": readable, "relation_version": int(version),
            "relation_updated_at": row["relation_updated_at"]}, ""


def _binding_basis(binding: Mapping[str, Any]) -> dict[str, Any]:
    return {"global_scope_id": binding["global_scope_id"], "account_scope_id": binding["account_scope_id"],
            "group_scope_id": binding["group_scope_id"], "relation_version": binding["relation_version"]}


def _fetch_contents(conn: Any, uids: list[str]) -> dict[str, str] | None:
    if not uids:
        return {}
    marks = ",".join("?" for _ in uids)
    rows = conn.execute("SELECT msg_uid,content FROM messages WHERE msg_uid IN (" + marks + ")", uids).fetchall()
    return {str(row["msg_uid"]): row["content"] for row in rows}


def _success(kind: str, scope_name: str, obj: Mapping[str, Any], metadata: dict[str, Any],
             evidence: list[dict[str, Any]], window: dict[str, Any], basis: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "supported": True, "kind": kind,
            "object": {"id": int(obj["id"]), "kind": kind, "version": int(obj["version"]),
                       "scope_id": int(obj["scope_id"]), "scope": scope_name},
            "metadata": metadata, "evidence": evidence, "window": window,
            "limits": {"max_evidence": MAX_EVIDENCE, "returned": len(evidence),
                       "max_content_chars": MAX_CONTENT_CHARS},
            "fingerprint": _fingerprint(basis)}


def collect_timed_evidence(conn: Any, scope_set: Any, *, object_id: int, version: int,
                           time_from_ms: int, time_to_ms: int, before_ms: int,
                           known_as_of_ms: int | None = None) -> dict[str, Any]:
    """Read-only: bounded metadata, original utterances with timestamps, or safe rejection."""
    if not _is_int(object_id) or object_id <= 0 or not _is_int(version) or version <= 0:
        return _reject("invalid_arguments")
    if not _is_int(time_from_ms) or not _is_int(time_to_ms) or not _is_int(before_ms):
        return _reject("invalid_arguments")
    if time_from_ms < 0 or time_to_ms < time_from_ms or before_ms <= time_from_ms:
        return _reject("invalid_window")
    if known_as_of_ms is not None and (not _is_int(known_as_of_ms) or known_as_of_ms <= 0):
        return _reject("invalid_known_as_of")
    window = {"time_from_ms": int(time_from_ms), "time_to_ms": int(time_to_ms),
              "before_ms": int(before_ms),
              "known_as_of_ms": None if known_as_of_ms is None else int(known_as_of_ms),
              "interval": "closed", "before": "exclusive"}
    try:
        binding, error = _binding_state(conn, scope_set)
        if binding is None:
            return _reject(error or "scope_denied")
        if known_as_of_ms is not None:
            relation_updated = _storage_ms(binding["relation_updated_at"])
            if relation_updated is None or relation_updated > known_as_of_ms:
                return _reject("binding_not_known_as_of")
        row = conn.execute(
            "SELECT id,object_type,scope_id,status,version,created_at,updated_at FROM objects WHERE id=?",
            (int(object_id),),
        ).fetchone()
        if row is None:
            return _reject("object_missing")
        kind = str(row["object_type"])
        scope_id = int(row["scope_id"])
        if kind == "episode":
            if scope_id != binding["group_scope_id"] or scope_id not in binding["readable"]:
                return _reject("scope_denied")
        elif kind == "member":
            if scope_id != binding["global_scope_id"] or scope_id not in binding["readable"]:
                return _reject("scope_denied")
        else:
            return _reject("unsupported_kind")
        if str(row["status"]) != "active":
            return _reject("object_not_active")
        if int(row["version"]) != int(version):
            return _reject("version_mismatch")
        created_ms = _storage_ms(row["created_at"])
        updated_ms = _storage_ms(row["updated_at"])
        if known_as_of_ms is not None:
            if created_ms is None or updated_ms is None or created_ms > known_as_of_ms or updated_ms > known_as_of_ms:
                return _reject("not_known_as_of")
        obj = {"id": int(row["id"]), "version": int(row["version"]), "scope_id": scope_id,
               "created_ms": created_ms, "updated_ms": updated_ms}
        if kind == "episode":
            return _collect_episode(conn, binding, obj, window)
        return _collect_member(conn, binding, obj, window)
    except Exception:
        return _reject("storage_unavailable")


def _collect_episode(conn: Any, binding: Mapping[str, Any], obj: Mapping[str, Any],
                     window: Mapping[str, Any]) -> dict[str, Any]:
    oid = int(obj["id"])
    group = int(binding["group_scope_id"])
    known = window["known_as_of_ms"]
    ep = conn.execute(
        "SELECT group_scope_id,start_ts_ms,end_ts_ms,topic_title,summary FROM episodes WHERE object_id=?",
        (oid,),
    ).fetchone()
    if ep is None:
        return _reject("object_missing")
    if int(ep["group_scope_id"]) != group:
        return _reject("scope_denied")
    start = int(ep["start_ts_ms"])
    end = int(ep["end_ts_ms"])
    tf = int(window["time_from_ms"])
    tt = int(window["time_to_ms"])
    before = int(window["before_ms"])
    if start > end or start < tf or end > tt or not (end < before):
        return _reject("episode_outside_window")
    rows = conn.execute(
        "SELECT os.msg_uid,os.source_order,os.sharing_approved,os.approved_at,"
        " os.created_at AS source_created_at,msg.group_scope_id AS msg_group,"
        " msg.sender_wxid AS sender_wxid,msg.ts_ms AS msg_ts,msg.created_at AS msg_created_at"
        " FROM object_sources os LEFT JOIN messages msg ON msg.msg_uid=os.msg_uid"
        " WHERE os.object_id=? AND os.source_role='episode_msg'"
        " ORDER BY msg.ts_ms ASC,os.msg_uid ASC LIMIT ?",
        (oid, MAX_EVIDENCE + 1),
    ).fetchall()
    if not rows:
        return _reject("no_verifiable_evidence")
    if len(rows) > MAX_EVIDENCE:
        return _reject("evidence_limit_exceeded")
    checked: list[dict[str, Any]] = []
    for row in rows:
        uid = str(row["msg_uid"])
        if (row["msg_group"] is None or row["sender_wxid"] is None
                or row["msg_ts"] is None or row["msg_created_at"] is None):
            return _reject("episode_source_unverified")
        msg_group = int(row["msg_group"])
        ts = row["msg_ts"]
        if msg_group != group or not _is_int(ts):
            return _reject("episode_source_unverified")
        if int(ts) < start or int(ts) > end or int(ts) < tf or int(ts) > tt or not (int(ts) < before):
            return _reject("episode_source_unverified")
        if not scope_policy.check_source("group", group, msg_group, bool(row["sharing_approved"]), ()):
            return _reject("episode_source_unverified")
        source_created = _storage_ms(row["source_created_at"])
        msg_created = _storage_ms(row["msg_created_at"])
        if source_created is None or msg_created is None:
            return _reject("episode_source_unverified")
        approved_ms = None
        if row["approved_at"] not in (None, ""):
            approved_ms = _storage_ms(row["approved_at"])
            if approved_ms is None:
                return _reject("episode_source_unverified")
        if known is not None:
            if (source_created > known or msg_created > known or int(ts) > known
                    or (approved_ms is not None and approved_ms > known)):
                return _reject("episode_summary_not_known_as_of")
        checked.append({"uid": uid, "sender": str(row["sender_wxid"]), "ts": int(ts),
                        "source_created": source_created, "msg_created": msg_created,
                        "approved": approved_ms, "order": int(row["source_order"]),
                        "sharing": int(row["sharing_approved"])})
    contents = _fetch_contents(conn, [item["uid"] for item in checked])
    if contents is None:
        return _reject("episode_source_unverified")
    evidence: list[dict[str, Any]] = []
    evidence_basis: list[dict[str, Any]] = []
    for item in checked:
        content = contents.get(item["uid"])
        if not isinstance(content, str):
            return _reject("episode_source_unverified")
        evidence.append({"role": "episode_msg", "ts_ms": item["ts"],
                         "text": content[:MAX_CONTENT_CHARS]})
        evidence_basis.append({"role": "episode_msg", "ts_ms": item["ts"],
                               "uid_digest": _digest("msg-uid", item["uid"]),
                               "speaker_digest": _digest("speaker", item["sender"]),
                               "content_digest": _digest("content", content),
                               "message_created_ms": item["msg_created"],
                               "source_created_ms": item["source_created"],
                               "source_approved_ms": item["approved"],
                               "source_order": item["order"],
                               "sharing_approved": item["sharing"]})
    full_title = str(ep["topic_title"] or "")
    full_summary = str(ep["summary"] or "")
    updated_at = None
    if obj["updated_ms"] is not None:
        updated_at = datetime.fromtimestamp(obj["updated_ms"] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    metadata = {"id": oid, "kind": "episode", "scope_id": int(obj["scope_id"]),
                "version": int(obj["version"]), "title": full_title[:MAX_CONTENT_CHARS],
                "summary": full_summary[:MAX_CONTENT_CHARS], "category": "", "domain": "",
                "aliases": [], "parent_id": None, "parent_status": "active", "updated_at": updated_at}
    basis = {"v": FINGERPRINT_VERSION, "kind": "episode",
             "object": {"id": oid, "version": int(obj["version"]), "scope_id": int(obj["scope_id"])},
             "binding": _binding_basis(binding),
             "object_created_ms": obj["created_ms"], "object_updated_ms": obj["updated_ms"],
             "episode": {"start_ts_ms": start, "end_ts_ms": end,
                         "title_digest": _digest("episode-title", full_title),
                         "summary_digest": _digest("episode-summary", full_summary)},
             "window": dict(window), "evidence": evidence_basis}
    return _success("episode", "group", obj, metadata, evidence, dict(window), basis)

def _collect_member(conn: Any, binding: Mapping[str, Any], obj: Mapping[str, Any],
                    window: Mapping[str, Any]) -> dict[str, Any]:
    oid = int(obj["id"])
    global_id = int(binding["global_scope_id"])
    group = int(binding["group_scope_id"])
    known = window["known_as_of_ms"]
    mem = conn.execute("SELECT scope_id,scope_type,wxid,display_name FROM members WHERE object_id=?", (oid,)).fetchone()
    if mem is None:
        return _reject("object_missing")
    if int(mem["scope_id"]) != global_id or str(mem["scope_type"]) != "global":
        return _reject("scope_denied")
    wxid = mem["wxid"]
    if not isinstance(wxid, str) or not wxid.strip():
        return _reject("member_identity_unverified")
    wxid = wxid.strip()
    if nickname_key(wxid, mem["display_name"]):
        return _reject("member_identity_unverified")
    gm = conn.execute(
        "SELECT active,version,updated_at FROM group_members WHERE group_scope_id=? AND member_object_id=?",
        (group, oid),
    ).fetchone()
    if gm is None:
        return _reject("member_not_in_group")
    if int(gm["active"]) != 1:
        return _reject("group_member_inactive")
    gm_updated = _storage_ms(gm["updated_at"])
    if known is not None and (gm_updated is None or gm_updated > known):
        return _reject("binding_not_known_as_of")
    tf = int(window["time_from_ms"])
    tt = int(window["time_to_ms"])
    before = int(window["before_ms"])
    rows = conn.execute(
        "SELECT os.msg_uid,os.source_order,os.sharing_approved,os.approved_at,"
        " os.created_at AS source_created_at,msg.group_scope_id AS msg_group,"
        " msg.sender_wxid AS sender_wxid,msg.ts_ms AS msg_ts,msg.created_at AS msg_created_at"
        " FROM object_sources os JOIN messages msg ON msg.msg_uid=os.msg_uid"
        " WHERE os.object_id=? AND os.source_role='member_evidence'"
        " AND msg.group_scope_id=? AND msg.sender_wxid=?"
        " AND msg.ts_ms>=? AND msg.ts_ms<=? AND msg.ts_ms<?"
        " AND os.sharing_approved=1 AND os.approved_at IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM accounts a WHERE a.subject_wxid=msg.sender_wxid AND a.subject_wxid<>'')"
        " ORDER BY msg.ts_ms ASC,os.msg_uid ASC LIMIT ?",
        (oid, group, wxid, tf, tt, before, MAX_EVIDENCE + 1),
    ).fetchall()
    if not rows:
        return _reject("no_verifiable_evidence")
    if len(rows) > MAX_EVIDENCE:
        return _reject("evidence_limit_exceeded")
    future_skipped = 0
    valid: list[dict[str, Any]] = []
    for row in rows:
        source_created = _storage_ms(row["source_created_at"])
        approved_ms = _storage_ms(row["approved_at"])
        msg_created = _storage_ms(row["msg_created_at"])
        ts = row["msg_ts"]
        if source_created is None or approved_ms is None or msg_created is None or not _is_int(ts):
            if known is not None:
                future_skipped += 1
            continue
        if known is not None and (source_created > known or approved_ms > known
                                  or msg_created > known or int(ts) > known):
            future_skipped += 1
            continue
        if not scope_policy.check_source("global", global_id, int(row["msg_group"]),
                                         bool(row["sharing_approved"]), ()):
            continue
        valid.append({"uid": str(row["msg_uid"]), "sender": str(row["sender_wxid"]),
                      "ts": int(ts), "source_created": source_created, "msg_created": msg_created,
                      "approved": approved_ms, "order": int(row["source_order"]),
                      "sharing": int(row["sharing_approved"])})
    if not valid:
        if known is not None and future_skipped > 0:
            return _reject("source_not_known_as_of")
        return _reject("no_verifiable_evidence")
    contents = _fetch_contents(conn, [item["uid"] for item in valid])
    if contents is None:
        return _reject("no_verifiable_evidence")
    evidence: list[dict[str, Any]] = []
    evidence_basis: list[dict[str, Any]] = []
    for item in valid:
        content = contents.get(item["uid"])
        if not isinstance(content, str):
            return _reject("no_verifiable_evidence")
        evidence.append({"role": "member_evidence", "ts_ms": item["ts"],
                         "text": content[:MAX_CONTENT_CHARS]})
        evidence_basis.append({"role": "member_evidence", "ts_ms": item["ts"],
                               "uid_digest": _digest("msg-uid", item["uid"]),
                               "speaker_digest": _digest("speaker", item["sender"]),
                               "content_digest": _digest("content", content),
                               "message_created_ms": item["msg_created"],
                               "source_created_ms": item["source_created"],
                               "source_approved_ms": item["approved"],
                               "source_order": item["order"],
                               "sharing_approved": item["sharing"]})
    updated_at = None
    if obj["updated_ms"] is not None:
        updated_at = datetime.fromtimestamp(obj["updated_ms"] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary = " ".join(item["text"] for item in evidence)[:MAX_CONTENT_CHARS]
    metadata = {"id": oid, "kind": "member", "scope_id": int(obj["scope_id"]),
                "version": int(obj["version"]), "title": "", "summary": summary,
                "category": "", "domain": "", "aliases": [], "parent_id": None,
                "parent_status": "active", "updated_at": updated_at}
    basis = {"v": FINGERPRINT_VERSION, "kind": "member",
             "object": {"id": oid, "version": int(obj["version"]), "scope_id": int(obj["scope_id"])},
             "binding": _binding_basis(binding),
             "object_created_ms": obj["created_ms"], "object_updated_ms": obj["updated_ms"],
             "member": {"wxid_digest": _digest("member-wxid", wxid),
                        "group_member_version": int(gm["version"]),
                        "group_member_active": int(gm["active"]),
                        "group_member_updated_ms": gm_updated},
             "window": dict(window), "evidence": evidence_basis}
    return _success("member", "global", obj, metadata, evidence, dict(window), basis)


def revalidate_timed_evidence(conn: Any, scope_set: Any, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute the same bounded projection and compare its irreversible fingerprint."""
    if not isinstance(snapshot, Mapping) or snapshot.get("ok") is not True:
        return {"ok": False, "reason": "invalid_snapshot", "fingerprint": None}
    try:
        obj = snapshot["object"]
        win = snapshot["window"]
        oid = int(obj["id"]); ver = int(obj["version"])
        tf = int(win["time_from_ms"]); tt = int(win["time_to_ms"]); before = int(win["before_ms"])
        known = win.get("known_as_of_ms")
        if known is not None:
            known = int(known)
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "reason": "invalid_snapshot", "fingerprint": None}
    fresh = collect_timed_evidence(conn, scope_set, object_id=oid, version=ver,
                                   time_from_ms=tf, time_to_ms=tt, before_ms=before,
                                   known_as_of_ms=known)
    if not fresh.get("ok"):
        return {"ok": False, "reason": "fingerprint_invalidated",
                "cause": fresh.get("reason"), "fingerprint": None}
    if not isinstance(snapshot.get("fingerprint"), str) or fresh.get("fingerprint") != snapshot.get("fingerprint"):
        return {"ok": False, "reason": "fingerprint_mismatch", "fingerprint": None}
    return {"ok": True, "reason": "current", "fingerprint": fresh["fingerprint"]}