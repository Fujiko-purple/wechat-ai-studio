"""ontology.classification_registry · 正式分类版本、发布预览/提案、审批落地与作用域快照。

权威只存在 world：semantic_classes / semantic_class_versions / classification_settings。
工作区视图和模型草案不能成为运行时后备。这里不调用模型、不写 audit_logs/outbox，
分类版本表本身就是审计历史。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Iterable

from ..storage.schema_world import utc_now_iso
from . import classification_rules as rules
from . import repo, semantic_membership

PUBLISH_ACTION = "publish_classification"
RETIRE_ACTION = "retire_classification"
MERGE_ACTION = "merge_classification"
SPLIT_ACTION = "split_classification"
CLASSIFICATION_ACTIONS = (PUBLISH_ACTION, RETIRE_ACTION, MERGE_ACTION, SPLIT_ACTION)
STRUCTURE_ACTIONS = (MERGE_ACTION, SPLIT_ACTION)
_PREVIEW_SECRET = secrets.token_bytes(32)
TOKEN_TTL_SECONDS = 900
PREVIEW_VERSION = "classification-preview-v1"


class ClassificationError(ValueError):
    def __init__(self, message: str, *, code: str = "schema_invalid", status: int = 422, detail: Any = None):
        self.code = code
        self.status = int(status)
        self.detail = detail or {}
        super().__init__(message)


class _Conflict(ClassificationError):
    def __init__(self, message, code="version_conflict", detail=None):
        super().__init__(message, code=code, status=409, detail=detail)


@dataclass
class ClassificationApproval:
    outcome: str
    code: str = ""
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def storage_ms(value: Any) -> int | None:
    """把库内带时区的 ISO 时间转为毫秒；无法证明时点返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return int(stamp.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _cutoff_iso(as_of_ms: int) -> str:
    return datetime.fromtimestamp(int(as_of_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _loads(value: Any, fallback: Any = None):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


def _int(value: Any, where: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ClassificationError(where + "必须是整数", detail={"field": where})
    if minimum is not None and value < minimum:
        raise ClassificationError(where + "不能小于 " + str(minimum), detail={"field": where})
    return int(value)


def tables_ready(conn) -> bool:
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except (sqlite3.Error, AttributeError, TypeError):
        return False
    return {"semantic_classes", "semantic_class_versions", "classification_settings"} <= names


def _require_schema(conn) -> None:
    if not tables_ready(conn):
        raise ClassificationError("分类功能尚未安装；普通检索不受影响，升级前不会自动建表。",
                                  code="classification_unavailable", status=503)


def _binding(conn, account_scope_id: int, group_scope_id: int, *, require_active: bool = True) -> dict[str, Any]:
    account = _int(account_scope_id, "account_scope_id", minimum=1)
    group = _int(group_scope_id, "group_scope_id", minimum=1)
    row = conn.execute(
        """SELECT a.account_id,a.subject_wxid,a.display_name,a.enabled AS account_enabled,
                  g.wx_group_id,g.name AS group_name,g.enabled AS group_enabled,
                  ag.state AS relation_state
             FROM accounts a JOIN groups g ON g.scope_id=? JOIN account_groups ag
               ON ag.account_scope_id=a.scope_id AND ag.group_scope_id=g.scope_id
            WHERE a.scope_id=?""",
        (group, account),
    ).fetchone()
    if row is None:
        raise ClassificationError("账号与群的授权关系不存在", code="scope_denied", status=403)
    item = dict(row)
    if require_active and (not int(item["account_enabled"]) or not int(item["group_enabled"])
                           or item["relation_state"] != "active"):
        raise ClassificationError("账号或群当前不可用", code="scope_denied", status=403)
    return item


def scope_visible_ids(conn, scope_set) -> frozenset[int]:
    return frozenset(int(x) for x in scope_set.readable_ids())


# ── 正式读取 ───────────────────────────────────────────────────────────────

def _settings(conn, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    row = conn.execute(
        """SELECT epoch,enabled,actor,reason,created_at,class_id,class_version,proposal_id
             FROM classification_settings WHERE account_scope_id=? AND group_scope_id=?
            ORDER BY epoch DESC LIMIT 1""",
        (account_scope_id, group_scope_id),
    ).fetchone()
    if row is None:
        return {"epoch": 0, "enabled": False, "actor": "", "reason": "", "created_at": "",
                "class_id": None, "class_version": None, "proposal_id": None}
    out = dict(row)
    out["enabled"] = bool(out["enabled"])
    return out


def settings_state(conn, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    return _settings(conn, account_scope_id, group_scope_id)


def _version_row(conn, class_id: int, version: int) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT class_id,version,definition_json,status,action,previous_version,actor,
                  created_at,reason,proposal_id,restore_from_version
             FROM semantic_class_versions WHERE class_id=? AND version=?""",
        (class_id, version),
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    try:
        item["definition"] = rules.normalize_definition(_loads(item.pop("definition_json")))
    except (ClassificationError, ValueError) as exc:
        item["definition"] = None
        item["definition_error"] = str(exc)
    return item


def _class_head(conn, class_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT class_id,account_scope_id,group_scope_id,head_version,created_at,updated_at"
        " FROM semantic_classes WHERE class_id=?", (class_id,),
    ).fetchone()
    return None if row is None else dict(row)


def _scoped_class(conn, class_id: int, account_scope_id: int, group_scope_id: int) -> dict[str, Any] | None:
    row = _class_head(conn, class_id)
    if row is None or int(row["account_scope_id"]) != int(account_scope_id) \
            or int(row["group_scope_id"]) != int(group_scope_id):
        return None
    return row


def list_classes(conn, account_scope_id: int, group_scope_id: int, *, include_retired: bool = True) -> list[dict[str, Any]]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    rows = conn.execute(
        "SELECT class_id,head_version,created_at,updated_at FROM semantic_classes"
        " WHERE account_scope_id=? AND group_scope_id=? ORDER BY class_id",
        (account_scope_id, group_scope_id),
    ).fetchall()
    out = []
    for row in rows:
        head = dict(row)
        version = _version_row(conn, int(head["class_id"]), int(head["head_version"]))
        if version is None:
            continue
        if version["status"] == "retired" and not include_retired:
            continue
        out.append({**head, "version": version, "status": version["status"],
                    "definition": version["definition"]})
    return out


def get_class(conn, class_id: int, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    row = _scoped_class(conn, int(class_id), account_scope_id, group_scope_id)
    if row is None:
        raise ClassificationError("当前账号和群中没有这个分类。", code="not_found", status=404)
    version = _version_row(conn, int(class_id), int(row["head_version"]))
    return {**row, "version": version, "status": version["status"] if version else "unknown",
            "definition": version["definition"] if version else None}


def _lineage_for_class(conn, class_id: int) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT id,proposal_id,operation,source_class_id,source_version,role,target_class_id,target_version,created_at"
            " FROM classification_lineage WHERE source_class_id=? OR target_class_id=? ORDER BY id",
            (int(class_id), int(class_id)),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def history(conn, class_id: int, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    head = get_class(conn, class_id, account_scope_id, group_scope_id)
    rows = conn.execute(
        "SELECT version FROM semantic_class_versions WHERE class_id=? ORDER BY version DESC",
        (int(class_id),),
    ).fetchall()
    return {"class": head, "history": [_version_row(conn, int(class_id), int(r[0])) for r in rows],
            "lineage": _lineage_for_class(conn, int(class_id))}


def _snapshot_unavailable(reason: str, *, mode: str, as_of_ms: int | None = None,
                          schema_ready: bool = False, detail: str = "") -> dict[str, Any]:
    out = {"available": False, "schema_ready": schema_ready, "reason": reason, "enabled": False,
           "epoch": 0, "classes": [], "fingerprint": "unavailable", "mode": mode,
           "as_of_ms": as_of_ms, "object_knowledge": "current" if mode == "current" else "as_of_filtered_current_state",
           "history_complete": False if mode == "as_of" else None}
    if detail:
        out["detail"] = detail
    return out


def runtime_snapshot(conn, account_scope_id: int, group_scope_id: int) -> dict[str, Any]:
    """读取本轮不可变分类快照。缺表/不支持时返回 available=False，不写库。"""
    if not tables_ready(conn):
        return {"available": False, "schema_ready": False, "reason": "classification_schema_missing",
                "enabled": False, "epoch": 0, "classes": [], "account_scope_id": account_scope_id,
                "group_scope_id": group_scope_id, "fingerprint": "unavailable", "mode": "current",
                "as_of_ms": None, "object_knowledge": "current"}
    try:
        binding = _binding(conn, account_scope_id, group_scope_id, require_active=True)
        settings = _settings(conn, account_scope_id, group_scope_id)
        classes = []
        if settings["enabled"]:
            for item in list_classes(conn, account_scope_id, group_scope_id):
                if item["status"] == "active" and item["definition"] is not None:
                    classes.append({"class_id": int(item["class_id"]), "version": int(item["head_version"]),
                                    "definition": item["definition"]})
    except ClassificationError as exc:
        if exc.code == "scope_denied":
            raise
        return {"available": False, "schema_ready": True, "reason": exc.code, "enabled": False,
                "epoch": 0, "classes": [], "account_scope_id": account_scope_id,
                "group_scope_id": group_scope_id, "fingerprint": "unavailable", "mode": "current",
                "as_of_ms": None, "object_knowledge": "current"}
    except sqlite3.Error as exc:
        return {"available": False, "schema_ready": False, "reason": "classification_storage_error",
                "detail": type(exc).__name__, "enabled": False, "epoch": 0, "classes": [],
                "account_scope_id": account_scope_id, "group_scope_id": group_scope_id,
                "fingerprint": "unavailable", "mode": "current", "as_of_ms": None,
                "object_knowledge": "current"}
    payload = [int(account_scope_id), int(group_scope_id), int(settings["epoch"]), bool(settings["enabled"]),
               [[c["class_id"], c["version"], rules.definition_digest(c["definition"])] for c in classes]]
    fingerprint = hashlib.sha256(_dumps(payload).encode()).hexdigest()
    return {
        "available": True, "schema_ready": True, "account_scope_id": int(account_scope_id),
        "group_scope_id": int(group_scope_id), "epoch": int(settings["epoch"]),
        "enabled": bool(settings["enabled"]), "classes": classes, "fingerprint": fingerprint,
        "binding": {k: binding[k] for k in ("account_id", "wx_group_id", "relation_state")},
        "mode": "current", "as_of_ms": None, "object_knowledge": "current",
    }


def runtime_snapshot_as_of(conn, account_scope_id: int, group_scope_id: int,
                           as_of_ms: Any) -> dict[str, Any]:
    """按服务端截止时点回看正式发布的分类版本与开关（只读正式表，不读工作稿）。

    时点证明只覆盖正式分类发布历史；知识对象元数据仍取当前 world，并须另行按
    created_at/updated_at/别名/父项/来源不晚于 cutoff 以证明未被截止后改动。
    """
    if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms <= 0:
        return _snapshot_unavailable("invalid_as_of", mode="as_of", as_of_ms=None)
    if not tables_ready(conn):
        return _snapshot_unavailable("classification_schema_missing", mode="as_of", as_of_ms=as_of_ms)
    try:
        binding = _binding(conn, account_scope_id, group_scope_id, require_active=True)
        settings_rows = conn.execute(
            "SELECT epoch,enabled,created_at FROM classification_settings"
            " WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC",
            (int(account_scope_id), int(group_scope_id)),
        ).fetchall()
        known_settings = None
        for row in settings_rows:
            stamp = storage_ms(row["created_at"])
            if stamp is not None and stamp <= as_of_ms:
                known_settings = dict(row); break
        epoch = int(known_settings["epoch"]) if known_settings is not None else 0
        enabled = bool(known_settings["enabled"]) if known_settings is not None else False
        classes: list[dict[str, Any]] = []
        if enabled:
            latest: dict[int, dict[str, Any]] = {}
            rows = conn.execute(
                "SELECT v.class_id,v.version,v.definition_json,v.status,v.created_at"
                " FROM semantic_class_versions v JOIN semantic_classes c ON c.class_id=v.class_id"
                " WHERE c.account_scope_id=? AND c.group_scope_id=? ORDER BY v.class_id,v.version",
                (int(account_scope_id), int(group_scope_id)),
            ).fetchall()
            for row in rows:
                stamp = storage_ms(row["created_at"])
                if stamp is None or stamp > as_of_ms:
                    continue
                cid = int(row["class_id"]); ver = int(row["version"])
                if cid not in latest or ver > latest[cid]["version"]:
                    latest[cid] = {"version": ver, "status": str(row["status"]),
                                   "definition_json": str(row["definition_json"])}
            for cid in sorted(latest):
                item = latest[cid]
                if item["status"] != "active":
                    continue
                try:
                    definition = rules.normalize_definition(_loads(item["definition_json"]))
                except (ClassificationError, ValueError):
                    continue
                classes.append({"class_id": cid, "version": item["version"], "definition": definition})
    except ClassificationError as exc:
        if exc.code == "scope_denied":
            raise
        return _snapshot_unavailable(exc.code, mode="as_of", as_of_ms=as_of_ms, schema_ready=True)
    except sqlite3.Error as exc:
        return _snapshot_unavailable("classification_storage_error", mode="as_of", as_of_ms=as_of_ms,
                                     detail=type(exc).__name__)
    payload = [int(account_scope_id), int(group_scope_id), epoch, enabled,
               [[c["class_id"], c["version"], rules.definition_digest(c["definition"])] for c in classes],
               "as_of", int(as_of_ms)]
    fingerprint = hashlib.sha256(_dumps(payload).encode()).hexdigest()
    return {
        "available": True, "schema_ready": True, "account_scope_id": int(account_scope_id),
        "group_scope_id": int(group_scope_id), "epoch": epoch, "enabled": enabled,
        "classes": classes, "fingerprint": fingerprint, "mode": "as_of",
        "as_of_ms": int(as_of_ms), "object_knowledge": "as_of_filtered_current_state",
        "history_complete": False,
        "limitations": ["classification_versions_from_formal_publication_history",
                        "object_metadata_current_state_filtered_by_timestamps_not_full_history"],
        "binding": {k: binding[k] for k in ("account_id", "wx_group_id", "relation_state")},
    }


def snapshot_for_turn(conn, account_scope_id: int | None, group_scope_id: int | None, *,
                      mode: str = "current", as_of_ms: int | None = None) -> dict[str, Any]:
    if mode not in ("current", "as_of"):
        return _snapshot_unavailable("invalid_classification_mode", mode="current")
    if account_scope_id is None or group_scope_id is None:
        return _snapshot_unavailable("missing_scope", mode=mode, as_of_ms=as_of_ms if mode == "as_of" else None)
    if mode == "as_of":
        try:
            return runtime_snapshot_as_of(conn, int(account_scope_id), int(group_scope_id), as_of_ms)
        except ClassificationError as exc:
            return _snapshot_unavailable(exc.code, mode="as_of", as_of_ms=as_of_ms, schema_ready=True)
    try:
        return runtime_snapshot(conn, int(account_scope_id), int(group_scope_id))
    except ClassificationError as exc:
        # 授权不可验证不降级为普通读取（调用方已有 ScopeResolver 保护；这里只交回明确原因）。
        return {"available": False, "schema_ready": True, "reason": exc.code, "enabled": False,
                "epoch": 0, "classes": [], "fingerprint": "unavailable", "mode": "current",
                "as_of_ms": None, "object_knowledge": "current"}


# ── 候选元数据（标题/别名/摘要素材，不读取章节长文） ────────────────────────

def candidate_metadata(conn, scope_set, *, limit: int = 5000,
                       kinds: Iterable[str] | None = None) -> tuple[list[dict[str, Any]], bool]:
    ids = sorted(int(x) for x in scope_set.readable_ids())
    if not ids:
        return [], False
    marks = ",".join("?" for _ in ids)
    cap = max(1, int(limit))
    kind_list = list(kinds) if kinds is not None else list(rules.KNOWN_KINDS)
    kind_list = [k for k in kind_list if k in {"member", "work", "chapter", "entity", "meme", "episode", "record"}]
    kind_sql = ""
    args: list[Any] = list(ids)
    if kinds is not None:
        if not kind_list:
            return [], False
        kind_sql = " AND o.object_type IN (" + ",".join("?" for _ in kind_list) + ")"
        args.extend(kind_list)
    sql = (
        "SELECT o.id,o.object_type AS kind,o.scope_id,o.version,o.updated_at,"
        "COALESCE(w.title,c.title,m.display_name,e.canonical_name,k.term,ep.topic_title,rec.title,'') AS title,"
        "COALESCE(e.entity_type,w.work_type,parent_work.work_type,'') AS category,"
        "COALESCE(e.domain,k.domain,'') AS domain,"
        "CASE WHEN o.object_type='record' THEN rec.summary || ' ' || CASE WHEN json_valid(rec.values_json) "
        "THEN COALESCE((SELECT group_concat(CAST(j.value AS TEXT),' ') FROM json_each(rec.values_json) j),'') ELSE '' END "
        "ELSE COALESCE(w.overview,w.worldview_summary,c.chapter_summary,e.summary,k.meaning,"
        "m.profile_summary,ep.summary,'') END AS summary,"
        "c.work_object_id AS parent_id,"
        "CASE WHEN o.object_type='chapter' THEN po.status ELSE 'active' END AS parent_status "
        "FROM objects o "
        "LEFT JOIN works w ON w.object_id=o.id AND w.scope_id=o.scope_id "
        "LEFT JOIN chapters c ON c.object_id=o.id AND c.scope_id=o.scope_id "
        "LEFT JOIN works parent_work ON parent_work.object_id=c.work_object_id AND parent_work.scope_id=o.scope_id "
        "LEFT JOIN objects po ON po.id=c.work_object_id AND po.scope_id=o.scope_id "
        "LEFT JOIN entities e ON e.object_id=o.id AND e.scope_id=o.scope_id "
        "LEFT JOIN memes k ON k.object_id=o.id AND k.scope_id=o.scope_id "
        "LEFT JOIN members m ON m.object_id=o.id AND m.scope_id=o.scope_id "
        "LEFT JOIN episodes ep ON ep.object_id=o.id AND ep.group_scope_id=o.scope_id "
        "LEFT JOIN records rec ON rec.object_id=o.id AND rec.scope_id=o.scope_id "
        "WHERE o.status='active' AND o.scope_id IN (" + marks + ")" + kind_sql +
        " AND (o.object_type!='chapter' OR po.status='active') "
        " AND (o.object_type!='episode' OR ep.object_id IS NOT NULL) "
        "ORDER BY o.id LIMIT ?"
    )
    args.append(cap + 1)
    rows = conn.execute(sql, args).fetchall()
    truncated = len(rows) > cap
    rows = rows[:cap]
    out = [dict(r) for r in rows]
    if out:
        oid_marks = ",".join("?" for _ in out)
        # 别名和目标对象是两个独立作用域：只取本次可读集合内的别名，别群私有称呼不参与本群分类匹配。
        alias_scope_marks = ",".join("?" for _ in ids)
        alias_rows = conn.execute(
            "SELECT target_object_id,alias FROM aliases WHERE target_object_id IN (" + oid_marks
            + ") AND scope_id IN (" + alias_scope_marks + ") ORDER BY id",
            [int(r["id"]) for r in out] + list(ids),
        ).fetchall()
        aliases: dict[int, list[str]] = {}
        for alias in alias_rows:
            aliases.setdefault(int(alias[0]), []).append(str(alias[1]))
        for row in out:
            row["aliases"] = aliases.get(int(row["id"]), [])
            for key in ("title", "category", "domain", "summary"):
                row[key] = str(row.get(key) or "")[:500]
            row["id"] = int(row["id"]); row["scope_id"] = int(row["scope_id"])
            row["version"] = int(row["version"])
    return out, truncated



def targeted_candidate_metadata(conn, scope_set, *, limit: int = 96, kinds: Iterable[str] | None = None,
                                object_ids: Iterable[Any] = (), terms: Iterable[Any] = (),
                                as_of_ms: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    """两阶段有界分类元数据池：先从显式引用/短字段与别名词面选 ID，再按 ID 读取元数据。

    不按全库 ID 前缀截取，也不对大字段做逐行多次打分；词面发现只触及标题/短摘要/别名，
    按词权重顺序逐词 LIMIT，命中足够 ID 即停。as_of 给定 on 时只保留对象/父项/别名/来源
    均可证明不晚于截止时点的行（Python 解析多格式 ISO 毫秒比较，不做字符串时间比较）。
    """
    ids = sorted(int(x) for x in scope_set.readable_ids())
    if not ids:
        return [], False
    cap = max(1, int(limit))
    kind_list = list(kinds) if kinds is not None else list(rules.KNOWN_KINDS)
    kind_list = [k for k in kind_list if k in {"member", "work", "chapter", "entity", "meme", "episode", "record"}]
    if kinds is not None and not kind_list:
        return [], False
    cutoff_ms: int | None = None
    if as_of_ms is not None:
        if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms <= 0:
            raise ValueError("as_of_ms 必须是正整数毫秒")
        cutoff_ms = int(as_of_ms)
    explicit: list[int] = []
    seen_explicit: set[int] = set()
    for value in object_ids or ():
        if isinstance(value, bool):
            continue
        try:
            oid = int(value)
        except (TypeError, ValueError):
            continue
        if oid <= 0 or oid in seen_explicit:
            continue
        seen_explicit.add(oid); explicit.append(oid)
    truncated = len(explicit) > cap
    selected: list[int] = explicit[:cap]
    selected_set: set[int] = set(selected)
    term_map: dict[str, int] = {}
    for item in terms or ():
        weight = 1
        if isinstance(item, (tuple, list)) and len(item) == 2:
            item, raw_weight = item
            try:
                weight = max(1, min(100, int(raw_weight)))
            except (TypeError, ValueError):
                weight = 1
        if not isinstance(item, str):
            continue
        text = item.strip().lower()
        if not text or len(text) > 60:
            continue
        term_map[text] = max(term_map.get(text, 0), weight)
    normalized_terms = sorted(term_map.items(), key=lambda kv: (-kv[1], kv[0]))[:16]
    marks = ",".join("?" for _ in ids)
    kind_clause = ""
    if kind_list:
        kind_clause = " AND o.object_type IN (" + ",".join("?" for _ in kind_list) + ")"
    epoch = "2440587.5 + (? / 86400000.0)"
    time_obj = (" AND julianday(o.created_at)<= " + epoch + " AND julianday(o.updated_at)<= " + epoch) if cutoff_ms is not None else ""
    time_alias = (" AND julianday(a.created_at)<= " + epoch + " AND julianday(a.updated_at)<= " + epoch) if cutoff_ms is not None else ""
    time_parent = (" AND (o.object_type!='chapter' OR (julianday(po.created_at)<= " + epoch
                   + " AND julianday(po.updated_at)<= " + epoch + "))") if cutoff_ms is not None else ""
    light_title = "COALESCE(w.title,c.title,m.display_name,e.canonical_name,k.term,rec.title,'')"
    light_summary = ("CASE WHEN o.object_type='record' THEN COALESCE(rec.summary,'') "
                     "ELSE COALESCE(w.overview,w.worldview_summary,c.chapter_summary,e.summary,k.meaning,m.profile_summary,'') END")
    light_from = ("FROM objects o "
                  "LEFT JOIN works w ON w.object_id=o.id AND w.scope_id=o.scope_id "
                  "LEFT JOIN chapters c ON c.object_id=o.id AND c.scope_id=o.scope_id "
                  "LEFT JOIN objects po ON po.id=c.work_object_id AND po.scope_id=o.scope_id "
                  "LEFT JOIN entities e ON e.object_id=o.id AND e.scope_id=o.scope_id "
                  "LEFT JOIN memes k ON k.object_id=o.id AND k.scope_id=o.scope_id "
                  "LEFT JOIN members m ON m.object_id=o.id AND m.scope_id=o.scope_id "
                  "LEFT JOIN records rec ON rec.object_id=o.id AND rec.scope_id=o.scope_id ")
    name_base = ["o.status='active'", "o.scope_id IN (" + marks + ")"]
    name_params_base: list[Any] = list(ids)
    if kind_list:
        name_params_base.extend(kind_list)
    if cutoff_ms is not None:
        name_params_base.extend([cutoff_ms, cutoff_ms])
    alias_base = ["a.scope_id IN (" + marks + ")", "o.status='active'", "o.scope_id IN (" + marks + ")"]
    alias_params_base: list[Any] = list(ids) + list(ids)
    if kind_list:
        alias_params_base.extend(kind_list)
    if cutoff_ms is not None:
        alias_params_base.extend([cutoff_ms, cutoff_ms, cutoff_ms, cutoff_ms])
    parent_params_tail = [cutoff_ms, cutoff_ms] if cutoff_ms is not None else []
    if normalized_terms:
        where_name = " AND ".join(name_base) + kind_clause + time_obj + time_parent
        name_sql = ("SELECT o.id AS id " + light_from + " WHERE " + where_name
                    + " AND (instr(lower(" + light_title + "), ?)>0 OR instr(lower(" + light_summary + "), ?)>0)"
                    + " ORDER BY o.id LIMIT ?")
        where_alias = " AND ".join(alias_base) + kind_clause + time_alias + time_obj + time_parent
        alias_sql = ("SELECT a.target_object_id AS id FROM aliases a JOIN objects o"
                     " ON o.id=a.target_object_id "
                     "LEFT JOIN chapters c ON c.object_id=o.id AND c.scope_id=o.scope_id "
                     "LEFT JOIN objects po ON po.id=c.work_object_id AND po.scope_id=o.scope_id "
                     "WHERE " + where_alias + " AND instr(lower(a.alias), ?)>0 ORDER BY a.id LIMIT ?")
        for term, _weight in normalized_terms:
            need = cap + 1 - len(selected)
            if need <= 0:
                break
            rows = conn.execute(name_sql, name_params_base + parent_params_tail + [term, term, need]).fetchall()
            for row in rows:
                oid = int(row[0])
                if oid in selected_set:
                    continue
                selected.append(oid); selected_set.add(oid)
                if len(selected) > cap:
                    truncated = True; break
            if len(selected) > cap:
                break
            need = cap + 1 - len(selected)
            if need <= 0:
                break
            rows = conn.execute(alias_sql, alias_params_base + parent_params_tail + [term, need]).fetchall()
            for row in rows:
                oid = int(row[0])
                if oid in selected_set:
                    continue
                selected.append(oid); selected_set.add(oid)
                if len(selected) > cap:
                    truncated = True; break
            if len(selected) > cap:
                break
    if len(selected) > cap:
        selected = selected[:cap]; truncated = True
    if not selected:
        return [], truncated

    title_expr = "COALESCE(w.title,c.title,m.display_name,e.canonical_name,k.term,ep.topic_title,rec.title,'')"
    category_expr = "COALESCE(e.entity_type,w.work_type,parent_work.work_type,'')"
    domain_expr = "COALESCE(e.domain,k.domain,'')"
    summary_expr = ("CASE WHEN o.object_type='record' THEN rec.summary || ' ' || CASE WHEN json_valid(rec.values_json) "
                    "THEN COALESCE((SELECT group_concat(CAST(j.value AS TEXT),' ') FROM json_each(rec.values_json) j),' ') ELSE '' END "
                    "ELSE COALESCE(w.overview,w.worldview_summary,c.chapter_summary,e.summary,k.meaning,"
                    "m.profile_summary,ep.summary,'') END")
    marks_s = ",".join("?" for _ in selected)
    full_from = ("FROM objects o "
                 "LEFT JOIN works w ON w.object_id=o.id AND w.scope_id=o.scope_id "
                 "LEFT JOIN chapters c ON c.object_id=o.id AND c.scope_id=o.scope_id "
                 "LEFT JOIN works parent_work ON parent_work.object_id=c.work_object_id AND parent_work.scope_id=o.scope_id "
                 "LEFT JOIN objects po ON po.id=c.work_object_id AND po.scope_id=o.scope_id "
                 "LEFT JOIN entities e ON e.object_id=o.id AND e.scope_id=o.scope_id "
                 "LEFT JOIN memes k ON k.object_id=o.id AND k.scope_id=o.scope_id "
                 "LEFT JOIN members m ON m.object_id=o.id AND m.scope_id=o.scope_id "
                 "LEFT JOIN episodes ep ON ep.object_id=o.id AND ep.group_scope_id=o.scope_id "
                 "LEFT JOIN records rec ON rec.object_id=o.id AND rec.scope_id=o.scope_id ")
    full_sql = ("SELECT o.id AS id,o.object_type AS kind,o.scope_id AS scope_id,o.version AS version,"
                + "o.created_at AS _created_at,o.updated_at AS updated_at," + title_expr + " AS title,"
                + category_expr + " AS category," + domain_expr + " AS domain," + summary_expr + " AS summary,"
                + "c.work_object_id AS parent_id,"
                + "CASE WHEN o.object_type='chapter' THEN po.status ELSE 'active' END AS parent_status "
                + full_from + "WHERE o.id IN (" + marks_s + ") AND o.status='active' AND o.scope_id IN (" + marks + ")"
                + kind_clause + " AND (o.object_type!='chapter' OR po.status='active')"
                + " AND (o.object_type!='episode' OR ep.object_id IS NOT NULL)")
    full_params: list[Any] = list(selected) + list(ids) + (list(kind_list) if kind_list else [])
    raw_by_id = {int(r["id"]): dict(r) for r in conn.execute(full_sql, full_params).fetchall()}
    alias_rows = conn.execute(
        "SELECT target_object_id,alias,created_at,updated_at FROM aliases"
        " WHERE target_object_id IN (" + marks_s + ") AND scope_id IN (" + marks + ") ORDER BY id",
        list(selected) + list(ids),
    ).fetchall()
    aliases: dict[int, list[str]] = {}
    for row in alias_rows:
        if cutoff_ms is not None:
            created = storage_ms(row["created_at"]); updated = storage_ms(row["updated_at"])
            if created is None or updated is None or created > cutoff_ms or updated > cutoff_ms:
                continue
        aliases.setdefault(int(row["target_object_id"]), []).append(str(row["alias"]))
    if cutoff_ms is not None:
        source_bad: set[int] = set()
        for row in conn.execute(
            "SELECT os.object_id,os.created_at,os.approved_at,msg.created_at AS msg_created,msg.ts_ms AS msg_ts"
            " FROM object_sources os LEFT JOIN messages msg ON msg.msg_uid=os.msg_uid"
            " WHERE os.object_id IN (" + marks_s + ")", list(selected),
        ).fetchall():
            created = storage_ms(row["created_at"])
            approved = row["approved_at"]
            approved_ms = storage_ms(approved) if approved not in (None, "") else 0
            msg_created = storage_ms(row["msg_created"])
            msg_ts = row["msg_ts"]
            if (created is None or created > cutoff_ms or approved_ms is None or approved_ms > cutoff_ms
                    or msg_created is None or msg_created > cutoff_ms
                    or not isinstance(msg_ts, int) or msg_ts > cutoff_ms):
                source_bad.add(int(row["object_id"]))
        chosen_rows: list[dict[str, Any]] = []
        for oid in selected:
            raw = raw_by_id.get(oid)
            if raw is None:
                continue
            created = storage_ms(raw.get("_created_at")); updated = storage_ms(raw.get("updated_at"))
            if created is None or updated is None or created > cutoff_ms or updated > cutoff_ms:
                continue
            if raw.get("kind") == "chapter":
                parent_id = raw.get("parent_id")
                if parent_id is None:
                    continue
                prow = conn.execute("SELECT status,scope_id,created_at,updated_at FROM objects WHERE id=?", (int(parent_id),)).fetchone()
                if prow is None or prow["status"] != "active" or int(prow["scope_id"]) not in ids:
                    continue
                pc = storage_ms(prow["created_at"]); pu = storage_ms(prow["updated_at"])
                if pc is None or pu is None or pc > cutoff_ms or pu > cutoff_ms:
                    continue
            if oid in source_bad:
                continue
            chosen_rows.append(raw)
    else:
        chosen_rows = [raw_by_id[oid] for oid in selected if oid in raw_by_id]
    out: list[dict[str, Any]] = []
    for raw in chosen_rows:
        oid = int(raw["id"])
        raw.pop("_created_at", None)
        raw["aliases"] = aliases.get(oid, [])
        for key in ("title", "category", "domain", "summary"):
            raw[key] = str(raw.get(key) or "")[:500]
        raw["id"] = oid; raw["scope_id"] = int(raw["scope_id"]); raw["version"] = int(raw["version"])
        out.append(raw)
    return out, truncated




def _sign(fingerprint: str) -> str:
    return hmac.digest(_PREVIEW_SECRET, fingerprint.encode("utf-8"), "sha256").hex()


def _retrieval_review(definition: dict[str, Any], impact: dict[str, Any]) -> dict[str, Any]:
    return {
        "executed": True,
        "mode": "deterministic_candidate_match",
        "definition_digest": rules.definition_digest(definition),
        "matched_digest": impact["matched_digest"],
        "eligible": impact["total"],
        "by_kind": dict(impact["by_kind"]),
        "sample": list(impact["sample"][:5]),
        "model_run": False,
    }


def _review_checks(raw: Any, *, required: bool) -> dict[str, Any] | None:
    if raw is None:
        if required:
            raise ClassificationError("批准前需要核对一组用途正例与反例，并运行一次当前版本的检索预览。",
                                      code="review_required", status=422)
        return None
    if not isinstance(raw, Mapping) or raw.get("confirmed") is not True:
        raise ClassificationError("请先确认已核对用途正例和反例。", code="review_required", status=422)
    pos = raw.get("positive_example")
    neg = raw.get("negative_example")
    if not isinstance(pos, str) or not 1 <= len(pos.strip()) <= 500:
        raise ClassificationError("请填写 1 到 500 字的用途正例。", code="review_required", status=422)
    if not isinstance(neg, str) or not 1 <= len(neg.strip()) <= 500:
        raise ClassificationError("请填写 1 到 500 字的用途反例。", code="review_required", status=422)
    if rules.key_text(pos) == rules.key_text(neg):
        raise ClassificationError("正例与反例不能相同。", code="review_required", status=422)
    return {"confirmed": True, "positive_example": pos.strip(), "negative_example": neg.strip()}


def _checked_review(conn, definition, account, group, target, **kwargs):
    try:
        return semantic_membership.validate(conn, definition, account, group, target, **kwargs)
    except ValueError as exc:
        raise _Conflict(str(exc), code="semantic_evidence_changed") from None


def _preview_core(conn, scope_set, account_scope_id: int, group_scope_id: int, definition: dict[str, Any], *,
                  target_class_id: int | None, expected_head: int, action: str = PUBLISH_ACTION,
                  restore_from_version: int | None = None, source: Any = None,
                  review: Any = None, require_review: bool = False) -> dict[str, Any]:
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    current = None
    current_head = 0
    if target_class_id is not None:
        target_class_id = _int(target_class_id, "target_class_id", minimum=1)
        current = _scoped_class(conn, target_class_id, account_scope_id, group_scope_id)
        if current is None:
            raise ClassificationError("当前账号和群中没有这个分类。", code="not_found", status=404)
        current_head = int(current["head_version"])
    else:
        target_class_id = None
    if expected_head != current_head:
        raise _Conflict("分类版本已变化：预览基于 v" + str(expected_head) + "，当前 v" + str(current_head),
                        detail={"expected_head": expected_head, "current_head": current_head})
    current_version = _version_row(conn, target_class_id, current_head) if target_class_id is not None else None
    old_def = current_version["definition"] if current_version else None
    source_version = None
    if restore_from_version is not None:
        restore_from_version = _int(restore_from_version, "restore_from_version", minimum=1)
        if target_class_id is None:
            raise ClassificationError("新分类没有可恢复的历史版本。", code="schema_invalid")
        source_version = _version_row(conn, target_class_id, restore_from_version)
        if source_version is None or source_version["definition"] is None:
            raise ClassificationError("要恢复的历史版本不存在或定义损坏。", code="not_found", status=404)
        if rules.canonical_json(definition) != rules.canonical_json(source_version["definition"]):
            raise ClassificationError("恢复必须使用所选的原始历史定义，不能偷偷改写。", code="restore_mismatch")
    semantic = _checked_review(conn, definition, account_scope_id, group_scope_id, target_class_id,
                               old=old_def) if action == PUBLISH_ACTION else None
    candidates, truncated = candidate_metadata(conn, scope_set)
    if truncated and definition.get("semantic"):
        # A later pinned object may lie beyond the generic preview's 5,000-row sample.
        # Use the same safe upper bound as the library and fail closed on a partial set.
        limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(scope_set.readable_ids())
        candidates, truncated = candidate_metadata(conn, scope_set, limit=limit)
        if truncated:
            raise _Conflict("知识目录未完整核对，暂不能确认逐条归类。")
    verdict = semantic_membership.evaluate(conn, scope_set, definition, candidates)
    matched = verdict["matched"]
    # 手选引用指向非补查类型时明确放在未支持项，不悄悄当成证据。
    ref_ids = {int(r["object_id"]) for r in definition["match"]["include_refs"]}
    runtime_ref_ids = {int(m["object_id"]) for m in matched}
    unsupported = list(verdict["unsupported_matches"])
    for item in candidates:
        if int(item["id"]) in ref_ids and int(item["id"]) not in runtime_ref_ids \
                and item["kind"] not in rules.RUNTIME_KINDS:
            unsupported.append({"object_id": int(item["id"]), "version": int(item["version"]),
                                "kind": item["kind"], "title": item["title"][:120],
                                "reason": "unsupported_runtime_kind_ref"})
    matched.sort(key=lambda x: (x["kind"], x["object_id"]))
    old_ids: set[int] = set()
    if old_def is not None and action == PUBLISH_ACTION:
        old_ids = {int(m["object_id"]) for m in semantic_membership.evaluate(
            conn, scope_set, old_def, candidates)["matched"]}
    new_ids = {int(m["object_id"]) for m in matched}
    by_kind: dict[str, int] = {}
    for item in matched:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
    digest_payload = [[m["object_id"], m["version"], m["kind"], m["reason"]] for m in matched]
    matched_digest = hashlib.sha256(_dumps(digest_payload).encode()).hexdigest()
    impact = {
        "total": len(matched), "added": len(new_ids - old_ids), "removed": len(old_ids - new_ids),
        "retained": len(new_ids & old_ids), "by_kind": by_kind, "sample": matched[:20],
        "stale_refs": verdict["stale_refs"], "unsupported_matches": unsupported,
        "truncated": truncated, "matched_digest": matched_digest,
        "candidate_limit": 5000,
        "runtime_kinds": list(rules.RUNTIME_KINDS),
    }
    unverified: list[str] = []
    warnings: list[str] = []
    if definition.get("semantic"):
        unverified.append("按条目版本归类。新增和改版知识需另行核对，未读条目不会自动纳入。")
    elif not rules.positive_rule(definition["match"]) and not definition["match"]["include_refs"]:
        unverified.append("没有可执行的纳入条件：只能作为草案，不能自动匹配任何知识。")
    elif not rules.positive_rule(definition["match"]):
        unverified.append("目前只靠手选引用，不会随新知识自动泛化。")
    if not definition["positive_examples"] or not definition["negative_examples"]:
        unverified.append("尚未同时给出用途正例与反例，语义边界可能不稳定。")
    unverified.append("尚未运行实际模型的回答质量对照；结构检索预览不等于回答质量通过。")
    if verdict["stale_refs"]:
        warnings.append("有 " + str(len(verdict["stale_refs"])) + " 个手选引用失效，需要在发布前重新核对。")
    if unsupported:
        warnings.append("有 " + str(len(unsupported)) + " 个命中属于成员动态/事件等暂不补查类型，只列出边界、不会进入运行时辅助。")
    checks = _review_checks(review, required=require_review)
    review_record = None
    if checks is not None:
        review_record = {**checks, "retrieval_preview": _retrieval_review(definition, impact),
                         "unverified": list(unverified)}
    token_payload = {
        "v": PREVIEW_VERSION, "action": action, "account": account_scope_id, "group": group_scope_id,
        "target": target_class_id, "expected_head": expected_head, "restore_from": restore_from_version,
        "definition": rules.definition_digest(definition), "matched": matched_digest,
        "source": source if isinstance(source, (dict, list, str, type(None))) else str(source),
    }
    fingerprint = hashlib.sha256(_dumps(token_payload).encode()).hexdigest()
    now = int(time.time())
    expires = now + TOKEN_TTL_SECONDS
    preview = {
        "ok": True, "action": action, "account_scope_id": account_scope_id,
        "group_scope_id": group_scope_id, "target_class_id": target_class_id,
        "expected_head": expected_head, "current_head": current_head,
        "definition": definition, "definition_digest": token_payload["definition"],
        "changes": rules.diff_definitions(old_def, definition),
        "impact": impact, "unverified": unverified, "warnings": warnings,
        "source": source, "restore_from_version": restore_from_version,
        "review_checks": review_record, "review_required": require_review,
        "preview_token": str(expires) + "." + _sign(fingerprint),
        "expires_at": expires, "expires_in": TOKEN_TTL_SECONDS,
        "token_fingerprint": fingerprint,
    }
    if semantic is not None:
        preview["semantic_review"] = semantic
        if any(link["stale"] for link in semantic["connections"]):
            warnings.append("关联分类已修改或停用。请复核失效联系，确认后再更新目标版本。")
    return preview


def publication_preview(conn, scope_set, *, account_scope_id: int, group_scope_id: int, definition: Any,
                        target_class_id: int | None = None, expected_head: int = 0,
                        source: Any = None, review: Any = None) -> dict[str, Any]:
    _require_schema(conn)
    normalized = rules.normalize_definition(definition)
    expected_head = _int(expected_head, "expected_head", minimum=0)
    result = _preview_core(conn, scope_set, account_scope_id, group_scope_id, normalized,
                           target_class_id=target_class_id, expected_head=expected_head,
                           action=PUBLISH_ACTION, source=source, review=review, require_review=False)
    # 预览阶段先展示结构检查结果；正式提交时由服务端重新核对并绑定审查快照。
    result["structural_review"] = _retrieval_review(normalized, result["impact"])
    return result


def retire_preview(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                   class_id: int, expected_head: int, reason: str = "") -> dict[str, Any]:
    _require_schema(conn)
    current = get_class(conn, class_id, account_scope_id, group_scope_id)
    if current["definition"] is None:
        raise ClassificationError("分类定义损坏，不能停用。", code="definition_corrupt", status=503)
    if current["status"] == "retired":
        raise _Conflict("分类已经停用。", code="already_retired")
    preview = _preview_core(conn, scope_set, account_scope_id, group_scope_id, current["definition"],
                            target_class_id=int(class_id), expected_head=int(expected_head),
                            action=RETIRE_ACTION, source=None)
    preview["status_change"] = {"from": current["status"], "to": "retired"}
    return preview


def restore_preview(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                    class_id: int, source_version: int, expected_head: int) -> dict[str, Any]:
    _require_schema(conn)
    current = get_class(conn, class_id, account_scope_id, group_scope_id)
    history_rows = history(conn, class_id, account_scope_id, group_scope_id)["history"]
    source = next((h for h in history_rows if int(h["version"]) == int(source_version)), None)
    if source is None or source["definition"] is None:
        raise ClassificationError("要恢复的历史版本不存在或定义损坏。", code="not_found", status=404)
    preview = _preview_core(conn, scope_set, account_scope_id, group_scope_id, source["definition"],
                            target_class_id=int(class_id), expected_head=int(expected_head),
                            action=PUBLISH_ACTION, restore_from_version=int(source_version),
                            source={"restore_from_version": int(source_version)})
    preview["status_change"] = {"from": current["status"], "to": "active"}
    preview["restore_from_version"] = int(source_version)
    return preview


def _verify_preview_token(preview: dict[str, Any], token: Any, now: int | None = None) -> None:
    if not isinstance(token, str) or len(token) > 120 or "." not in token:
        raise _Conflict("请先预览当前规则与影响。", code="preview_required")
    stamp, _, signature = token.partition(".")
    if not stamp.isdigit() or (now if now is not None else int(time.time())) > int(stamp):
        raise _Conflict("预审凭据已过期，请重新预览。", code="preview_expired")
    if not hmac.compare_digest(signature, _sign(preview["token_fingerprint"])):
        raise _Conflict("规则、分类版本或当前影响已变化，请重新预览。", code="preview_stale")


def _existing_or_create(conn, *, key: str, compare: dict[str, Any], action: str, rationale: str,
                        payload: dict[str, Any], diff: dict[str, Any], run_id: str | None = None) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT id,action_type,payload_json,review_status FROM proposals WHERE idempotency_key=?", (key,),
    ).fetchone()
    if existing is not None:
        old = _loads(existing["payload_json"], {})
        comparable = {k: old.get(k) for k in compare}
        if str(existing["action_type"]) != action or comparable != compare:
            raise _Conflict("同一幂等键对应了不同的分类内容，拒绝覆盖。", code="idempotency_conflict")
        return {"ok": True, "created": False, "proposal_id": int(existing["id"]),
                "review_status": str(existing["review_status"])}
    if run_id is not None:
        if conn.execute("SELECT 1 FROM curator_runs WHERE run_id=?", (run_id,)).fetchone() is None:
            raise ClassificationError("来源任务不存在。", code="not_found", status=404)
    now = utc_now_iso()
    with repo.transaction(conn):
        # 写锁内再查一次，避免并发重复。
        again = conn.execute("SELECT id,review_status FROM proposals WHERE idempotency_key=?", (key,)).fetchone()
        if again is not None:
            return {"ok": True, "created": False, "proposal_id": int(again["id"]),
                    "review_status": str(again["review_status"])}
        cur = conn.execute(
            "INSERT INTO proposals(run_id,action_type,target_object_id,base_version,idempotency_key,"
            "payload_json,diff_json,rationale,review_status,created_at) VALUES(?,?,NULL,?,?,?,?,?,?,?)",
            (run_id, action, int(payload["expected_head"]), key, _dumps(payload), _dumps(diff),
             str(rationale or "")[:2000], "pending", now),
        )
        return {"ok": True, "created": True, "proposal_id": int(cur.lastrowid), "review_status": "pending"}


def _key(action: str, account: int, group: int, target: int | None, expected: int,
         definition: Mapping[str, Any], restore_from: int | None) -> str:
    raw = _dumps({"v": 1, "action": action, "account": account, "group": group,
                  "target": target, "head": expected, "restore": restore_from,
                  "definition": rules.definition_digest(definition)})
    return "classification:" + hashlib.sha256(raw.encode()).hexdigest()


def submit_publish(conn, scope_set, *, account_scope_id: int, group_scope_id: int, definition: Any,
                   target_class_id: int | None, expected_head: int, preview_token: Any,
                   actor_id: str = "", rationale: str = "", source: Any = None,
                   review: Any = None, restore_from_version: int | None = None,
                   run_id: str | None = None) -> dict[str, Any]:
    _require_schema(conn)
    normalized = rules.normalize_definition(definition)
    expected_head = _int(expected_head, "expected_head", minimum=0)
    preview = _preview_core(conn, scope_set, account_scope_id, group_scope_id, normalized,
                            target_class_id=target_class_id, expected_head=expected_head,
                            action=PUBLISH_ACTION, restore_from_version=restore_from_version,
                            source=source, review=review, require_review=True)
    _verify_preview_token(preview, preview_token)
    action = PUBLISH_ACTION
    key = _key(action, account_scope_id, group_scope_id,
               preview["target_class_id"], expected_head, normalized, restore_from_version)
    payload = {
        "action": action, "account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id),
        "target_class_id": preview["target_class_id"], "expected_head": expected_head,
        "definition": normalized, "definition_digest": preview["definition_digest"],
        "restore_from_version": restore_from_version, "source": source,
        "impact": preview["impact"], "review_checks": preview["review_checks"],
    }
    diff = {"action": action, "target_class_id": preview["target_class_id"],
            "base_version": expected_head, "changes": preview["changes"], "impact": preview["impact"]}
    compare = {"target_class_id": preview["target_class_id"], "expected_head": expected_head,
               "definition_digest": preview["definition_digest"], "restore_from_version": restore_from_version}
    result = _existing_or_create(conn, key=key, compare=compare, action=action, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "account_scope_id": account_scope_id,
                   "group_scope_id": group_scope_id, "preview": preview})
    return result


def submit_retire(conn, scope_set, *, account_scope_id: int, group_scope_id: int, class_id: int,
                  expected_head: int, preview_token: Any, actor_id: str = "", rationale: str = "",
                  run_id: str | None = None) -> dict[str, Any]:
    preview = retire_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                             class_id=class_id, expected_head=expected_head, reason=rationale)
    _verify_preview_token(preview, preview_token)
    action = RETIRE_ACTION
    normalized = preview["definition"]
    key = _key(action, account_scope_id, group_scope_id, int(class_id), expected_head, normalized, None)
    payload = {"action": action, "account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id),
               "target_class_id": int(class_id), "expected_head": int(expected_head),
               "definition": normalized, "definition_digest": preview["definition_digest"],
               "impact": preview["impact"], "review_checks": None, "reason": str(rationale or "")[:2000]}
    diff = {"action": action, "target_class_id": int(class_id), "base_version": int(expected_head),
            "changes": [{"field": "status", "from": "active", "to": "retired"}], "impact": preview["impact"]}
    compare = {"target_class_id": int(class_id), "expected_head": int(expected_head),
               "definition_digest": preview["definition_digest"]}
    result = _existing_or_create(conn, key=key, compare=compare, action=action, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "account_scope_id": account_scope_id,
                   "group_scope_id": group_scope_id, "preview": preview})
    return result


def submit_restore(conn, scope_set, *, account_scope_id: int, group_scope_id: int, class_id: int,
                   source_version: int, expected_head: int, preview_token: Any, actor_id: str = "",
                   rationale: str = "", review: Any = None, run_id: str | None = None) -> dict[str, Any]:
    preview = restore_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                              class_id=class_id, source_version=source_version, expected_head=expected_head)
    normalized = preview["definition"]
    checked = _preview_core(conn, scope_set, account_scope_id, group_scope_id, normalized,
                            target_class_id=int(class_id), expected_head=int(expected_head),
                            action=PUBLISH_ACTION, restore_from_version=int(source_version),
                            source={"restore_from_version": int(source_version)}, review=review,
                            require_review=True)
    _verify_preview_token(preview, preview_token)
    action = PUBLISH_ACTION
    key = _key(action, account_scope_id, group_scope_id, int(class_id), int(expected_head), normalized,
               int(source_version))
    payload = {"action": action, "account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id),
               "target_class_id": int(class_id), "expected_head": int(expected_head),
               "definition": normalized, "definition_digest": preview["definition_digest"],
               "restore_from_version": int(source_version), "source": {"restore_from_version": int(source_version)},
               "impact": checked["impact"], "review_checks": checked["review_checks"]}
    diff = {"action": action, "target_class_id": int(class_id), "base_version": int(expected_head),
            "changes": preview["changes"] + [{"field": "status", "from": preview["status_change"]["from"], "to": "active"}],
            "impact": checked["impact"]}
    compare = {"target_class_id": int(class_id), "expected_head": int(expected_head),
               "definition_digest": preview["definition_digest"], "restore_from_version": int(source_version)}
    result = _existing_or_create(conn, key=key, compare=compare, action=action, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "account_scope_id": account_scope_id,
                   "group_scope_id": group_scope_id, "preview": checked})
    return result


# ── 分类合并 / 拆分：统一预览、受审提案、人工审批与血缘 ─────────────────────


def _heads(raw: Any, class_ids: list[int]) -> dict[int, int]:
    if not isinstance(raw, Mapping):
        raise ClassificationError("expected_heads 必须是 {class_id: 版本} 对象。", detail={"field": "expected_heads"})
    known = set(class_ids)
    out: dict[int, int] = {}
    for key, value in raw.items():
        if isinstance(key, bool):
            raise ClassificationError("expected_heads 的分类编号无效。", detail={"field": "expected_heads"})
        cid = key
        if isinstance(key, str):
            text = key.strip()
            if not text.lstrip("+-").isdigit():
                raise ClassificationError("expected_heads 的分类编号无效：" + repr(key), detail={"field": "expected_heads"})
            cid = int(text)
        if isinstance(cid, bool) or not isinstance(cid, int) or cid < 1 or cid not in known:
            raise ClassificationError("expected_heads 含有不参与本次操作的分类：" + repr(key), detail={"field": "expected_heads"})
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ClassificationError("分类版本基线必须是 >=1 的整数。", detail={"field": "expected_heads"})
        out[int(cid)] = int(value)
    missing = [cid for cid in class_ids if cid not in out]
    if missing:
        raise ClassificationError("expected_heads 缺少这些分类的当前版本：" + ", ".join(str(x) for x in missing),
                                  code="expected_head_required", detail={"missing": missing})
    return out


def _match_summary(conn, scope_set, definition: Mapping[str, Any], candidates: list[dict[str, Any]], truncated: bool) -> dict[str, Any]:
    verdict = semantic_membership.evaluate(conn, scope_set, definition, candidates)
    matched = verdict["matched"]
    by_kind: dict[str, int] = {}
    for item in matched:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
    digest_payload = [[m["object_id"], m["version"], m["kind"], m["reason"]] for m in matched]
    return {
        "count": len(matched), "by_kind": by_kind, "sample": matched[:8],
        "stale_refs": verdict["stale_refs"], "unsupported_matches": verdict["unsupported_matches"],
        "truncated": bool(truncated),
        "matched_digest": hashlib.sha256(_dumps(digest_payload).encode()).hexdigest(),
    }


def _attach_structure_token(preview: dict[str, Any], token_payload: dict[str, Any]) -> dict[str, Any]:
    fingerprint = hashlib.sha256(_dumps(token_payload).encode()).hexdigest()
    now = int(time.time())
    expires = now + TOKEN_TTL_SECONDS
    preview["token_fingerprint"] = fingerprint
    preview["preview_token"] = str(expires) + "." + _sign(fingerprint)
    preview["expires_at"] = expires
    preview["expires_in"] = TOKEN_TTL_SECONDS
    return preview


def suggest_merge_definition(target_definition: Mapping[str, Any], source_definitions: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """只生成可编辑建议：保留目标定义，继承来源类的别称与补查词，不合并规则或知识。"""
    merged = _loads(_dumps(rules.normalize_definition(target_definition)))
    for key in ("aliases", "retrieval_terms"):
        for source in source_definitions:
            source_def = rules.normalize_definition(source)
            for value in source_def.get(key) or []:
                if len(merged[key]) >= 24:
                    break
                if value not in merged[key]:
                    merged[key].append(value)
    return rules.normalize_definition(merged)


def _structure_class_view(conn, class_id: int, account: int, group: int, role: str) -> tuple[dict[str, Any], dict[str, Any]]:
    head = _scoped_class(conn, int(class_id), account, group)
    if head is None:
        raise ClassificationError("当前账号和群中没有这个分类。", code="not_found", status=404)
    current = _version_row(conn, int(class_id), int(head["head_version"]))
    if current is None or current["definition"] is None:
        raise ClassificationError("分类定义损坏，不能参与结构调整。", code="definition_corrupt", status=503)
    view = {"class_id": int(class_id), "head_version": int(head["head_version"]), "role": role,
            "status": current["status"], "name": current["definition"]["name"],
            "definition": current["definition"]}
    return head, view


def merge_preview(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                  target_class_id: int, source_class_ids: Any, expected_heads: Any,
                  definition: Any = None, source: Any = None) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    target = _int(target_class_id, "target_class_id", minimum=1)
    if not isinstance(source_class_ids, (list, tuple)) or not 1 <= len(source_class_ids) <= 20:
        raise ClassificationError("source_class_ids 必须是 1 到 20 个分类编号的数组。", detail={"field": "source_class_ids"})
    sources: list[int] = []
    for item in source_class_ids:
        cid = _int(item, "source_class_ids 的元素", minimum=1)
        if cid == target:
            raise ClassificationError("合并目标不能同时是来源分类。", detail={"field": "source_class_ids"})
        if cid not in sources:
            sources.append(cid)
    heads = _heads(expected_heads, [target, *sources])
    target_head, target_view = _structure_class_view(conn, target, account_scope_id, group_scope_id, "target")
    if target_view["status"] != "active":
        raise _Conflict("目标分类已停用，不能作为保留类合并。", code="target_retired")
    if int(target_head["head_version"]) != heads[target]:
        raise _Conflict("分类版本已变化：目标 v" + str(heads[target]) + "，当前 v" + str(target_head["head_version"]),
                        detail={"class_id": target, "expected_head": heads[target], "current_head": int(target_head["head_version"])})
    source_views = []
    source_defs = []
    for sid in sources:
        shead, sview = _structure_class_view(conn, sid, account_scope_id, group_scope_id, "source")
        if int(shead["head_version"]) != heads[sid]:
            raise _Conflict("分类版本已变化：来源分类 #" + str(sid) + " 基于 v" + str(heads[sid]) + "，当前 v" + str(shead["head_version"]),
                            detail={"class_id": sid, "expected_head": heads[sid], "current_head": int(shead["head_version"])})
        if sview["status"] != "active":
            raise _Conflict("来源分类 #" + str(sid) + " 已停用，不能再次合并。", code="source_retired")
        source_views.append(sview)
        source_defs.append(sview["definition"])
    suggestion = None
    if definition is None:
        suggestion = suggest_merge_definition(target_view["definition"], source_defs)
        normalized = suggestion
        origin = "suggested"
    else:
        normalized = rules.normalize_definition(definition)
        origin = "admin"
    candidates, truncated = candidate_metadata(conn, scope_set)
    _checked_review(conn, normalized, account_scope_id, group_scope_id, target,
                    old=target_view["definition"], retiring=sources)
    target_before = _match_summary(conn, scope_set, target_view["definition"], candidates, truncated)
    target_after = _match_summary(conn, scope_set, normalized, candidates, truncated)
    source_impacts = []
    for sview in source_views:
        before = _match_summary(conn, scope_set, sview["definition"], candidates, truncated)
        source_impacts.append({"class_id": sview["class_id"], "head_version": sview["head_version"],
                               "before": before, "after": {"count": 0, "matched_digest": hashlib.sha256(b"[]").hexdigest()},
                               "status_to": "retired"})
    impact = {
        "operation": "merge", "runtime_kinds": list(rules.RUNTIME_KINDS),
        "candidate_limit": 5000, "candidates_truncated": truncated,
        "target": {"class_id": target, "before": target_before, "after": target_after},
        "sources": source_impacts,
        "knowledge_objects_changed": 0, "members_moved": 0, "aliases_moved": 0,
        "manual_ref_effect": [m for m in target_after["sample"] if m.get("reason") == "manual_ref"],
    }
    unverified = [
        "合并只保留目标分类并停用来源分类，不自动移动、合并或重写任何知识对象/成员/原文。",
        "目标定义由管理员确认；建议只继承来源类的别称和补查词，不自动合并匹配规则。",
        "尚未运行真实模型的回答质量对照；以上仅是当前可见候选元数据的确定性规则预览。",
    ]
    if not rules.positive_rule(normalized["match"]) and not normalized["match"]["include_refs"]:
        unverified.append("目标定义没有可执行的自动纳入条件，只能依靠手选引用或人工维护。")
    warnings: list[str] = []
    if origin == "suggested":
        warnings.append("当前目标定义是建议稿：请管理员核对或编辑后再提交。")
    if target_after["stale_refs"]:
        warnings.append("目标定义有 " + str(len(target_after["stale_refs"])) + " 个手选引用失效，发布前需重新核对。")
    if target_after["truncated"]:
        warnings.append("候选元数据超出 5000 条上限，影响预览可能不完整。")
    changes = rules.diff_definitions(target_view["definition"], normalized)
    status_changes = [{"class_id": target, "from": "active", "to": "active", "new_version": heads[target] + 1},
                      *[{"class_id": sid, "from": "active", "to": "retired", "new_version": heads[sid] + 1} for sid in sources]]
    lineage_plan = [{"operation": "merge", "source_class_id": sid, "source_version": heads[sid],
                     "role": "merged_into", "target_class_id": target, "target_version": heads[target] + 1}
                    for sid in sources]
    preview = {
        "ok": True, "operation": "merge", "action": MERGE_ACTION,
        "account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id),
        "target_class_id": target, "source_class_ids": sources, "expected_heads": heads,
        "classes": [target_view, *source_views],
        "definition": normalized, "definition_digest": rules.definition_digest(normalized),
        "definition_origin": origin, "suggested_definition": suggestion,
        "changes": changes, "status_changes": status_changes, "lineage_plan": lineage_plan,
        "impact": impact, "unverified": unverified, "warnings": warnings, "source": source,
    }
    token_payload = {
        "v": "classification-merge-preview-v1", "action": MERGE_ACTION,
        "account": int(account_scope_id), "group": int(group_scope_id), "target": target,
        "sources": sources, "heads": [[cid, heads[cid]] for cid in [target, *sources]],
        "definition": preview["definition_digest"],
        "current": [[c["class_id"], rules.definition_digest(c["definition"])] for c in preview["classes"]],
    }
    return _attach_structure_token(preview, token_payload)


def _structure_payload_common(preview: dict[str, Any], operation: str) -> dict[str, Any]:
    return {
        "action": MERGE_ACTION if operation == "merge" else SPLIT_ACTION, "operation": operation,
        "account_scope_id": int(preview["account_scope_id"]), "group_scope_id": int(preview["group_scope_id"]),
        "expected_heads": {str(k): int(v) for k, v in preview["expected_heads"].items()},
        "impact": preview["impact"], "unverified": preview["unverified"],
        "source": preview.get("source"),
    }


def submit_merge(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                 target_class_id: int, source_class_ids: Any, expected_heads: Any,
                 definition: Any, preview_token: Any, actor_id: str = "", rationale: str = "",
                 source: Any = None, review: Any = None, run_id: str | None = None) -> dict[str, Any]:
    if definition is None:
        raise ClassificationError("合并提交前必须由管理员确认合并后的目标定义。", code="definition_required")
    preview = merge_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                            target_class_id=target_class_id, source_class_ids=source_class_ids,
                            expected_heads=expected_heads, definition=definition, source=source)
    _verify_preview_token(preview, preview_token)
    normalized = preview["definition"]
    heads = preview["expected_heads"]
    key_raw = _dumps({"v": 1, "action": MERGE_ACTION, "account": account_scope_id, "group": group_scope_id,
                      "target": preview["target_class_id"], "sources": preview["source_class_ids"],
                      "heads": [[cid, heads[cid]] for cid in [preview["target_class_id"], *preview["source_class_ids"]]],
                      "definition": preview["definition_digest"]})
    key = "classification-structure:" + hashlib.sha256(key_raw.encode()).hexdigest()
    payload = _structure_payload_common(preview, "merge")
    payload.update({"target_class_id": preview["target_class_id"], "source_class_ids": preview["source_class_ids"],
                    "expected_head": heads[preview["target_class_id"]],
                    "definition": normalized, "definition_digest": preview["definition_digest"]})
    if isinstance(review, Mapping):
        payload["review"] = dict(review)
    diff = {"action": MERGE_ACTION, "operation": "merge", "target_class_id": preview["target_class_id"],
            "base_version": heads[preview["target_class_id"]], "changes": preview["changes"],
            "status_changes": preview["status_changes"], "lineage_plan": preview["lineage_plan"],
            "impact": preview["impact"]}
    compare = {"target_class_id": preview["target_class_id"], "source_class_ids": preview["source_class_ids"],
               "expected_heads": payload["expected_heads"], "definition_digest": preview["definition_digest"]}
    result = _existing_or_create(conn, key=key, compare=compare, action=MERGE_ACTION, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "operation": "merge", "account_scope_id": int(account_scope_id),
                   "group_scope_id": int(group_scope_id), "preview": preview})
    return result


def split_preview(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                  source_class_id: int, expected_head: int, source_status: str = "retired",
                  source_definition: Any = None, new_definitions: Any = None,
                  expected_heads: Any = None, source: Any = None) -> dict[str, Any]:
    _require_schema(conn)
    _binding(conn, account_scope_id, group_scope_id, require_active=False)
    sid = _int(source_class_id, "source_class_id", minimum=1)
    if isinstance(expected_head, bool) or not isinstance(expected_head, int) or expected_head < 1:
        raise ClassificationError("expected_head 必须是 >=1 的整数。", detail={"field": "expected_head"})
    if source_status not in ("active", "retired"):
        raise ClassificationError("source_status 只允许 active 或 retired。", detail={"field": "source_status"})
    if not isinstance(new_definitions, (list, tuple)) or not 1 <= len(new_definitions) <= 8:
        raise ClassificationError("new_definitions 必须是 1 到 8 个新分类定义的数组。", detail={"field": "new_definitions"})
    normalized_new: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, raw in enumerate(new_definitions):
        try:
            item = rules.normalize_definition(raw)
        except Exception as exc:
            raise ClassificationError("new_definitions[" + str(index) + "]：" + str(exc), detail={"index": index}) from exc
        name_key = rules.key_text(item["name"])
        if name_key in names:
            raise ClassificationError("拆分出的新分类名称不能重复：" + item["name"], detail={"field": "new_definitions"})
        names.add(name_key)
        normalized_new.append(item)
    shead, sview = _structure_class_view(conn, sid, account_scope_id, group_scope_id, "source")
    if sview["status"] != "active":
        raise _Conflict("源分类已停用，不能拆分。", code="source_retired")
    if int(shead["head_version"]) != int(expected_head):
        raise _Conflict("分类版本已变化：源分类基于 v" + str(expected_head) + "，当前 v" + str(shead["head_version"]),
                        detail={"class_id": sid, "expected_head": int(expected_head), "current_head": int(shead["head_version"])})
    if expected_heads is not None:
        heads = _heads(expected_heads, [sid])
        if heads[sid] != int(expected_head):
            raise ClassificationError("expected_heads 与 expected_head 不一致。", detail={"field": "expected_heads"})
    if source_definition is None:
        normalized_source = sview["definition"]
        origin = "source_current"
    else:
        normalized_source = rules.normalize_definition(source_definition)
        origin = "admin"
    candidates, truncated = candidate_metadata(conn, scope_set)
    _checked_review(conn, normalized_source, account_scope_id, group_scope_id, sid, old=sview["definition"])
    for item in normalized_new:
        _checked_review(conn, item, account_scope_id, group_scope_id, None,
                        retiring=[sid] if source_status=="retired" else [])
    before = _match_summary(conn, scope_set, sview["definition"], candidates, truncated)
    after = _match_summary(conn, scope_set, normalized_source, candidates, truncated)
    new_impacts = []
    unverified = [
        "拆分只新增分类版本与血缘，不自动搬运或重写任何知识对象、原文、成员或引用。",
        "新分类的定义由管理员确认；旧版的显式手选引用仍按原版本保留，失效时需重新核对。",
        "尚未运行真实模型的回答质量对照；以上仅是当前可见候选元数据的确定性规则预览。",
    ]
    warnings: list[str] = []
    if origin == "source_current":
        warnings.append("源分类沿用了旧定义；如希望拆分后收窄范围，请管理员编辑源定义后再提交。")
    if after["stale_refs"]:
        warnings.append("源分类新版本有 " + str(len(after["stale_refs"])) + " 个手选引用失效，发布前需重新核对。")
    for index, item in enumerate(normalized_new):
        impact = _match_summary(conn, scope_set, item, candidates, truncated)
        new_impacts.append({"index": index, "name": item["name"], "matched": impact})
        if impact["stale_refs"]:
            warnings.append("新分类[" + str(index) + "] 有 " + str(len(impact["stale_refs"])) + " 个手选引用失效。")
    if truncated:
        warnings.append("候选元数据超出 5000 条上限，影响预览可能不完整。")
    impact_obj = {
        "operation": "split", "runtime_kinds": list(rules.RUNTIME_KINDS),
        "candidate_limit": 5000, "candidates_truncated": truncated,
        "source": {"class_id": sid, "status_to": source_status, "before": before, "after": after},
        "new_classes": new_impacts,
        "knowledge_objects_changed": 0, "members_moved": 0, "aliases_moved": 0,
    }
    lineage_plan = [{"operation": "split", "source_class_id": sid, "source_version": int(expected_head),
                     "role": "split_into", "target_index": index, "target_version": 1}
                    for index in range(len(normalized_new))]
    preview = {
        "ok": True, "operation": "split", "action": SPLIT_ACTION,
        "account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id),
        "source_class_id": sid, "expected_head": int(expected_head),
        "expected_heads": {str(sid): int(expected_head)},
        "classes": [sview], "source_status": source_status,
        "source_definition": normalized_source, "source_definition_digest": rules.definition_digest(normalized_source),
        "source_definition_origin": origin,
        "new_definitions": normalized_new, "new_definition_digests": [rules.definition_digest(x) for x in normalized_new],
        "changes": rules.diff_definitions(sview["definition"], normalized_source),
        "status_changes": [{"class_id": sid, "from": "active", "to": source_status, "new_version": int(expected_head) + 1}],
        "lineage_plan": lineage_plan, "impact": impact_obj,
        "unverified": unverified, "warnings": warnings, "source": source,
    }
    token_payload = {
        "v": "classification-split-preview-v1", "action": SPLIT_ACTION,
        "account": int(account_scope_id), "group": int(group_scope_id), "source": sid,
        "head": int(expected_head), "status": source_status,
        "source_def": rules.definition_digest(normalized_source),
        "new_defs": preview["new_definition_digests"],
        "current_def": rules.definition_digest(sview["definition"]),
    }
    return _attach_structure_token(preview, token_payload)


def submit_split(conn, scope_set, *, account_scope_id: int, group_scope_id: int,
                 source_class_id: int, expected_head: int, source_status: str,
                 source_definition: Any, new_definitions: Any, preview_token: Any,
                 actor_id: str = "", rationale: str = "", source: Any = None,
                 review: Any = None, run_id: str | None = None) -> dict[str, Any]:
    if source_definition is None:
        raise ClassificationError("拆分提交前必须由管理员确认拆分后的源分类定义。", code="definition_required")
    if new_definitions is None:
        raise ClassificationError("拆分提交前必须给出新分类定义。", code="definition_required")
    preview = split_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                            source_class_id=source_class_id, expected_head=int(expected_head),
                            source_status=source_status, source_definition=source_definition,
                            new_definitions=new_definitions, source=source)
    _verify_preview_token(preview, preview_token)
    key_raw = _dumps({"v": 1, "action": SPLIT_ACTION, "account": account_scope_id, "group": group_scope_id,
                      "source": preview["source_class_id"], "head": preview["expected_head"],
                      "status": preview["source_status"], "source_def": preview["source_definition_digest"],
                      "new_defs": preview["new_definition_digests"]})
    key = "classification-structure:" + hashlib.sha256(key_raw.encode()).hexdigest()
    payload = _structure_payload_common(preview, "split")
    payload.update({
        "source_class_id": preview["source_class_id"], "expected_head": preview["expected_head"],
        "source_status": preview["source_status"], "source_definition": preview["source_definition"],
        "source_definition_digest": preview["source_definition_digest"],
        "new_definitions": preview["new_definitions"], "new_definition_digests": preview["new_definition_digests"],
    })
    if isinstance(review, Mapping):
        payload["review"] = dict(review)
    diff = {"action": SPLIT_ACTION, "operation": "split", "source_class_id": preview["source_class_id"],
            "base_version": preview["expected_head"], "changes": preview["changes"],
            "status_changes": preview["status_changes"], "lineage_plan": preview["lineage_plan"],
            "impact": preview["impact"]}
    compare = {"source_class_id": preview["source_class_id"], "expected_head": preview["expected_head"],
               "source_status": preview["source_status"],
               "source_definition_digest": preview["source_definition_digest"],
               "new_definition_digests": preview["new_definition_digests"]}
    result = _existing_or_create(conn, key=key, compare=compare, action=SPLIT_ACTION, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "operation": "split", "account_scope_id": int(account_scope_id),
                   "group_scope_id": int(group_scope_id), "preview": preview})
    return result


def propose_merge(conn, scope_set, *, account_scope_id: int, group_scope_id: int, target_class_id: int,
                  source_class_ids: Any, expected_heads: Any, definition: Any = None,
                  rationale: str = "", run_id: str | None = None, actor_id: str = "curator") -> dict[str, Any]:
    """Agent 侧合并草案：只创建 pending 提案，不能批准；仍校验当前版本。"""
    preview = merge_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                            target_class_id=target_class_id, source_class_ids=source_class_ids,
                            expected_heads=expected_heads, definition=definition,
                            source={"actor": actor_id})
    normalized = preview["definition"]
    heads = preview["expected_heads"]
    key_raw = _dumps({"v": 1, "action": MERGE_ACTION, "account": account_scope_id, "group": group_scope_id,
                      "target": preview["target_class_id"], "sources": preview["source_class_ids"],
                      "heads": [[cid, heads[cid]] for cid in [preview["target_class_id"], *preview["source_class_ids"]]],
                      "definition": preview["definition_digest"]})
    key = "classification-structure:" + hashlib.sha256(key_raw.encode()).hexdigest()
    payload = _structure_payload_common(preview, "merge")
    payload.update({"target_class_id": preview["target_class_id"], "source_class_ids": preview["source_class_ids"],
                    "expected_head": heads[preview["target_class_id"]],
                    "definition": normalized, "definition_digest": preview["definition_digest"]})
    diff = {"action": MERGE_ACTION, "operation": "merge", "target_class_id": preview["target_class_id"],
            "base_version": heads[preview["target_class_id"]], "changes": preview["changes"],
            "status_changes": preview["status_changes"], "lineage_plan": preview["lineage_plan"],
            "impact": preview["impact"]}
    compare = {"target_class_id": preview["target_class_id"], "source_class_ids": preview["source_class_ids"],
               "expected_heads": payload["expected_heads"], "definition_digest": preview["definition_digest"]}
    result = _existing_or_create(conn, key=key, compare=compare, action=MERGE_ACTION, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "operation": "merge", "account_scope_id": int(account_scope_id),
                   "group_scope_id": int(group_scope_id), "preview": preview})
    return result


def propose_split(conn, scope_set, *, account_scope_id: int, group_scope_id: int, source_class_id: int,
                  expected_head: int, source_status: str, source_definition: Any, new_definitions: Any,
                  rationale: str = "", run_id: str | None = None, actor_id: str = "curator") -> dict[str, Any]:
    """Agent 侧拆分草案：只创建 pending 提案，不能批准；仍校验当前版本。"""
    preview = split_preview(conn, scope_set, account_scope_id=account_scope_id, group_scope_id=group_scope_id,
                            source_class_id=source_class_id, expected_head=expected_head,
                            source_status=source_status, source_definition=source_definition,
                            new_definitions=new_definitions, source={"actor": actor_id})
    key_raw = _dumps({"v": 1, "action": SPLIT_ACTION, "account": account_scope_id, "group": group_scope_id,
                      "source": preview["source_class_id"], "head": preview["expected_head"],
                      "status": preview["source_status"], "source_def": preview["source_definition_digest"],
                      "new_defs": preview["new_definition_digests"]})
    key = "classification-structure:" + hashlib.sha256(key_raw.encode()).hexdigest()
    payload = _structure_payload_common(preview, "split")
    payload.update({"source_class_id": preview["source_class_id"], "expected_head": preview["expected_head"],
                    "source_status": preview["source_status"], "source_definition": preview["source_definition"],
                    "source_definition_digest": preview["source_definition_digest"],
                    "new_definitions": preview["new_definitions"],
                    "new_definition_digests": preview["new_definition_digests"]})
    diff = {"action": SPLIT_ACTION, "operation": "split", "source_class_id": preview["source_class_id"],
            "base_version": preview["expected_head"], "changes": preview["changes"],
            "status_changes": preview["status_changes"], "lineage_plan": preview["lineage_plan"],
            "impact": preview["impact"]}
    compare = {"source_class_id": preview["source_class_id"], "expected_head": preview["expected_head"],
               "source_status": preview["source_status"],
               "source_definition_digest": preview["source_definition_digest"],
               "new_definition_digests": preview["new_definition_digests"]}
    result = _existing_or_create(conn, key=key, compare=compare, action=SPLIT_ACTION, rationale=rationale,
                                 payload=payload, diff=diff, run_id=run_id)
    result.update({"kind": "classification", "operation": "split", "account_scope_id": int(account_scope_id),
                   "group_scope_id": int(group_scope_id), "preview": preview})
    return result


def _approve_merge_tx(conn, pid: int, payload: dict[str, Any], acct: int, group: int,
                      actor_type: str, actor_id: str, note: str) -> ClassificationApproval:
    target = _int(payload.get("target_class_id"), "target_class_id", minimum=1)
    raw_sources = payload.get("source_class_ids")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise _Conflict("合并提案缺少来源分类。", code="schema_invalid")
    sources = [_int(x, "source_class_ids", minimum=1) for x in raw_sources]
    if len(set(sources)) != len(sources) or target in sources:
        raise _Conflict("合并提案的来源分类无效或重复。", code="schema_invalid")
    heads = _heads(payload.get("expected_heads"), [target, *sources])
    definition = rules.normalize_definition(payload.get("definition"))
    if payload.get("definition_digest") is not None and rules.definition_digest(definition) != payload.get("definition_digest"):
        raise _Conflict("合并目标定义与提案摘要不一致，请重新预览。", code="preview_stale")
    roles: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}
    for cid, role in [(target, "target"), *[(s, "source") for s in sources]]:
        head = _scoped_class(conn, cid, acct, group)
        if head is None:
            raise _Conflict("分类 #" + str(cid) + " 不存在或不在当前账号群。", code="not_found")
        if int(head["head_version"]) != heads[cid]:
            raise _Conflict("分类版本已变化：分类 #" + str(cid) + " 提案基于 v" + str(heads[cid]) + "，当前 v" + str(head["head_version"]),
                            code="version_conflict", detail={"class_id": cid, "expected_head": heads[cid],
                                                             "current_head": int(head["head_version"])})
        version = _version_row(conn, cid, heads[cid])
        if version is None or version["definition"] is None:
            raise _Conflict("分类 #" + str(cid) + " 当前定义损坏，不能合并。", code="definition_corrupt")
        if version["status"] != "active":
            raise _Conflict("分类 #" + str(cid) + " 已停用，不能参与合并。", code="source_retired" if role == "source" else "target_retired")
        roles[cid] = (head, version)
    now = utc_now_iso()
    worker = str(actor_id or actor_type)
    proposal_row = conn.execute("SELECT rationale FROM proposals WHERE id=?", (int(pid),)).fetchone()
    full_reason = str(proposal_row[0] if proposal_row is not None else note or "")[:2000]
    target_version = heads[target] + 1
    conn.execute("UPDATE semantic_classes SET head_version=?,updated_at=? WHERE class_id=?",
                 (target_version, now, target))
    conn.execute(
        "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,previous_version,"
        "actor,created_at,reason,proposal_id,restore_from_version) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
        (target, target_version, _dumps(definition), "active", "merge", heads[target], worker, now, full_reason, int(pid)),
    )
    for sid in sources:
        _shead, old = roles[sid]
        source_version = heads[sid] + 1
        conn.execute("UPDATE semantic_classes SET head_version=?,updated_at=? WHERE class_id=?",
                     (source_version, now, sid))
        conn.execute(
            "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,previous_version,"
            "actor,created_at,reason,proposal_id,restore_from_version) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (sid, source_version, _dumps(old["definition"]), "retired", "merge", heads[sid], worker, now,
             full_reason, int(pid)),
        )
        conn.execute(
            "INSERT INTO classification_lineage(proposal_id,operation,source_class_id,source_version,role,"
            "target_class_id,target_version,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (int(pid), "merge", sid, heads[sid], "merged_into", target, target_version, now),
        )
    epoch = _bump_epoch(conn, acct, group, actor=worker, reason="merge_classification",
                        class_id=target, class_version=target_version, proposal_id=int(pid))
    if not _mark(conn, int(pid), "approved", actor_type, actor_id, note):
        raise _Conflict("提案在审批过程中被其他事务改动。", code="not_pending")
    return ClassificationApproval("success", "", "分类已合并", {
        "resource_type": "classification", "operation": "merge", "class_id": target,
        "version": target_version, "status": "active", "merged_class_ids": sources,
        "class_id_is_target": True, "epoch": epoch["epoch"], "enabled": epoch["enabled"],
        "account_scope_id": acct, "group_scope_id": group,
        "lineage": [{"source_class_id": s, "source_version": heads[s], "target_class_id": target,
                     "target_version": target_version, "role": "merged_into"} for s in sources],
    })


def _approve_split_tx(conn, pid: int, payload: dict[str, Any], acct: int, group: int,
                      actor_type: str, actor_id: str, note: str) -> ClassificationApproval:
    source = _int(payload.get("source_class_id"), "source_class_id", minimum=1)
    expected = payload.get("expected_head")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
        raise _Conflict("拆分提案的源版本无效。", code="schema_invalid")
    source_status = payload.get("source_status")
    if source_status not in ("active", "retired"):
        raise _Conflict("拆分提案的源状态无效。", code="schema_invalid")
    raw_new = payload.get("new_definitions")
    if not isinstance(raw_new, list) or not 1 <= len(raw_new) <= 8:
        raise _Conflict("拆分提案缺少新分类定义。", code="schema_invalid")
    new_defs = [rules.normalize_definition(x) for x in raw_new]
    names: set[str] = set()
    for item in new_defs:
        keyname = rules.key_text(item["name"])
        if keyname in names:
            raise _Conflict("拆分提案的新分类名称重复。", code="schema_invalid")
        names.add(keyname)
    source_def = rules.normalize_definition(payload.get("source_definition"))
    if payload.get("source_definition_digest") is not None and rules.definition_digest(source_def) != payload.get("source_definition_digest"):
        raise _Conflict("拆分后的源定义与提案摘要不一致，请重新预览。", code="preview_stale")
    head = _scoped_class(conn, source, acct, group)
    if head is None:
        raise _Conflict("源分类不存在或不在当前账号群。", code="not_found")
    if int(head["head_version"]) != expected:
        raise _Conflict("分类版本已变化：源分类提案基于 v" + str(expected) + "，当前 v" + str(head["head_version"]),
                        code="version_conflict", detail={"class_id": source, "expected_head": expected,
                                                         "current_head": int(head["head_version"])})
    current = _version_row(conn, source, expected)
    if current is None or current["definition"] is None:
        raise _Conflict("源分类当前定义损坏，不能拆分。", code="definition_corrupt")
    if current["status"] != "active":
        raise _Conflict("源分类已停用，不能拆分。", code="source_retired")
    now = utc_now_iso()
    worker = str(actor_id or actor_type)
    proposal_row = conn.execute("SELECT rationale FROM proposals WHERE id=?", (int(pid),)).fetchone()
    full_reason = str(proposal_row[0] if proposal_row is not None else note or "")[:2000]
    source_version = expected + 1
    conn.execute("UPDATE semantic_classes SET head_version=?,updated_at=? WHERE class_id=?",
                 (source_version, now, source))
    conn.execute(
        "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,previous_version,"
        "actor,created_at,reason,proposal_id,restore_from_version) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
        (source, source_version, _dumps(source_def), source_status, "split", expected, worker, now, full_reason, int(pid)),
    )
    created_classes = []
    for item in new_defs:
        cur = conn.execute(
            "INSERT INTO semantic_classes(account_scope_id,group_scope_id,head_version,created_at,updated_at)"
            " VALUES(?,?,?,?,?)", (acct, group, 1, now, now))
        new_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,previous_version,"
            "actor,created_at,reason,proposal_id,restore_from_version) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (new_id, 1, _dumps(item), "active", "split", None, worker, now, full_reason, int(pid)),
        )
        conn.execute(
            "INSERT INTO classification_lineage(proposal_id,operation,source_class_id,source_version,role,"
            "target_class_id,target_version,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (int(pid), "split", source, expected, "split_into", new_id, 1, now),
        )
        created_classes.append({"class_id": new_id, "version": 1, "status": "active", "name": item["name"]})
    epoch = _bump_epoch(conn, acct, group, actor=worker, reason="split_classification",
                        class_id=source, class_version=source_version, proposal_id=int(pid))
    if not _mark(conn, int(pid), "approved", actor_type, actor_id, note):
        raise _Conflict("提案在审批过程中被其他事务改动。", code="not_pending")
    return ClassificationApproval("success", "", "分类已拆分", {
        "resource_type": "classification", "operation": "split", "class_id": source,
        "version": source_version, "status": source_status, "new_classes": created_classes,
        "source_version": expected, "epoch": epoch["epoch"], "enabled": epoch["enabled"],
        "account_scope_id": acct, "group_scope_id": group,
        "lineage": [{"source_class_id": source, "source_version": expected, "target_class_id": c["class_id"],
                     "target_version": 1, "role": "split_into"} for c in created_classes],
    })


# ── 人工审批落地 ───────────────────────────────────────────────────────────

def _mark(conn, proposal_id: int, status: str, actor_type: str, actor_id: str, note: str) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET review_status=?,reviewed_by=?,reviewed_at=?,review_note=?"
        " WHERE id=? AND review_status='pending'",
        (status, str(actor_id or actor_type), utc_now_iso(), str(note or "")[:500], int(proposal_id)),
    )
    return cur.rowcount == 1


def _bump_epoch(conn, account: int, group: int, *, actor: str, reason: str,
                class_id: int, class_version: int, proposal_id: int) -> dict[str, Any]:
    old = _settings(conn, account, group)
    epoch = int(old["epoch"]) + 1
    conn.execute(
        "INSERT INTO classification_settings(account_scope_id,group_scope_id,epoch,enabled,actor,reason,"
        "created_at,class_id,class_version,proposal_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (account, group, epoch, int(bool(old["enabled"])), actor, str(reason or "")[:500],
         utc_now_iso(), class_id, class_version, proposal_id),
    )
    return {"epoch": epoch, "enabled": bool(old["enabled"])}


def set_settings(conn, *, account_scope_id: int, group_scope_id: int, enabled: bool,
                 expected_epoch: int, actor_id: str = "", reason: str = "") -> dict[str, Any]:
    _require_schema(conn)
    if not isinstance(enabled, bool):
        raise ClassificationError("enabled 必须是布尔值。", code="schema_invalid")
    expected_epoch = _int(expected_epoch, "expected_epoch", minimum=0)
    _binding(conn, account_scope_id, group_scope_id, require_active=True)
    with repo.transaction(conn):
        old = _settings(conn, account_scope_id, group_scope_id)
        if int(old["epoch"]) != expected_epoch:
            raise _Conflict("分类辅助设置已经被更新，请刷新后再试。",
                            code="settings_conflict", detail={"current_epoch": int(old["epoch"])})
        epoch = expected_epoch + 1
        conn.execute(
            "INSERT INTO classification_settings(account_scope_id,group_scope_id,epoch,enabled,actor,reason,"
            "created_at,class_id,class_version,proposal_id) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
            (account_scope_id, group_scope_id, epoch, int(enabled), str(actor_id or "admin")[:200],
             str(reason or "")[:500], utc_now_iso()),
        )
    return {"ok": True, "epoch": epoch, "enabled": enabled}


def _proposal_payload(proposal: Mapping[str, Any]) -> dict[str, Any]:
    payload = proposal.get("payload")
    if not isinstance(payload, dict):
        payload = _loads(proposal.get("payload_json"), {})
    return payload if isinstance(payload, dict) else {}


def approve_proposal(conn, proposal: Mapping[str, Any], *, allowed_scope_ids=None,
                     actor_type: str = "owner", actor_id: str = "", note: str = "") -> ClassificationApproval:
    pid = int(proposal["id"])
    action = str(proposal.get("action_type") or "")
    payload = _proposal_payload(proposal)
    acct = payload.get("account_scope_id"); group = payload.get("group_scope_id")
    if isinstance(acct, bool) or not isinstance(acct, int) or isinstance(group, bool) or not isinstance(group, int):
        return ClassificationApproval("failed", "schema_invalid", "分类提案缺少有效的账号或群范围")
    allowed = None if allowed_scope_ids is None else {int(x) for x in allowed_scope_ids}
    if allowed is not None and (acct not in allowed or group not in allowed):
        return ClassificationApproval("failed", "scope_denied", "目标账号或群不在当前管理范围内")
    try:
        _binding(conn, acct, group, require_active=False)
    except ClassificationError as exc:
        return ClassificationApproval("failed", exc.code, str(exc))
    # 先快速核对版本；真正的复核在同一写事务里重做一次。
    try:
        with repo.transaction(conn):
            fresh = conn.execute("SELECT action_type,review_status FROM proposals WHERE id=?", (pid,)).fetchone()
            if fresh is None or str(fresh["review_status"]) != "pending" or str(fresh["action_type"]) != action:
                raise _Conflict("提案状态已经变化。", code="not_pending")
            if action == MERGE_ACTION:
                return _approve_merge_tx(conn, pid, payload, acct, group, actor_type, actor_id, note)
            if action == SPLIT_ACTION:
                return _approve_split_tx(conn, pid, payload, acct, group, actor_type, actor_id, note)
            definition = rules.normalize_definition(payload.get("definition"))
            target = payload.get("target_class_id")
            expected = payload.get("expected_head")
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                raise _Conflict("分类提案基线无效。", code="schema_invalid")
            restore_from = payload.get("restore_from_version")
            if action == PUBLISH_ACTION:
                if target is not None:
                    target = _int(target, "target_class_id", minimum=1)
                    head = _scoped_class(conn, target, acct, group)
                    if head is None:
                        raise _Conflict("目标分类不存在或不在本范围。", code="not_found")
                    if int(head["head_version"]) != expected:
                        raise _Conflict("分类版本已变化：提案基于 v" + str(expected) + "，当前 v" + str(head["head_version"]),
                                        code="version_conflict",
                                        detail={"expected_head": expected, "current_head": int(head["head_version"])})
                elif expected != 0:
                    raise _Conflict("新分类的基线版本必须为 v0。", code="invalid_base_version")
                if restore_from is not None:
                    if target is None:
                        raise _Conflict("新分类不能恢复历史版本。", code="schema_invalid")
                    restore_from = _int(restore_from, "restore_from_version", minimum=1)
                    old = _version_row(conn, target, restore_from)
                    if old is None or old["definition"] is None:
                        raise _Conflict("历史版本不存在。", code="not_found")
                    if rules.canonical_json(old["definition"]) != rules.canonical_json(definition):
                        raise _Conflict("恢复定义与历史版本不一致。", code="restore_mismatch")
                scope_set = repo.sp.resolve_scope_set(repo.global_scope_id(conn), acct, group)
                # 提交与批准之间当前匹配集合/手选版本若变化，必须重新预览。
                fresh_preview = _preview_core(conn, scope_set, acct, group, definition,
                                              target_class_id=target, expected_head=expected,
                                              action=PUBLISH_ACTION if target is not None else PUBLISH_ACTION,
                                              restore_from_version=restore_from)
                review_record = payload.get("review_checks") if isinstance(payload.get("review_checks"), dict) else {}
                saved_preview = review_record.get("retrieval_preview") if isinstance(review_record.get("retrieval_preview"), dict) else {}
                if review_record.get("confirmed") is not True or saved_preview.get("matched_digest") != fresh_preview["impact"]["matched_digest"] \
                        or saved_preview.get("definition_digest") != fresh_preview["definition_digest"]:
                    raise _Conflict("批准前的影响或规则已经变化，需重新预览后再提交。", code="preview_stale")
                now = utc_now_iso()
                if target is None:
                    cur = conn.execute(
                        "INSERT INTO semantic_classes(account_scope_id,group_scope_id,head_version,created_at,updated_at)"
                        " VALUES(?,?,?,?,?)", (acct, group, 1, now, now))
                    class_id = int(cur.lastrowid); version = 1; prev = None; version_action = "publish"
                else:
                    class_id = int(target); version = expected + 1; prev = expected
                    version_action = "restore" if restore_from is not None else "publish"
                    conn.execute("UPDATE semantic_classes SET head_version=?,updated_at=? WHERE class_id=?",
                                 (version, now, class_id))
                conn.execute(
                    "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,"
                    "previous_version,actor,created_at,reason,proposal_id,restore_from_version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (class_id, version, _dumps(definition), "active", version_action, prev,
                     str(actor_id or actor_type), now, str(proposal.get("rationale") or note or "")[:2000],
                     pid, restore_from),
                )
                epoch = _bump_epoch(conn, acct, group, actor=str(actor_id or actor_type), reason="publish_classification",
                                    class_id=class_id, class_version=version, proposal_id=pid)
                if not _mark(conn, pid, "approved", actor_type, actor_id, note):
                    raise _Conflict("提案在审批过程中被其他事务改动。", code="not_pending")
                return ClassificationApproval("success", "", "分类已发布", {
                    "resource_type": "classification", "class_id": class_id, "version": version,
                    "status": "active", "epoch": epoch["epoch"], "enabled": epoch["enabled"],
                    "account_scope_id": acct, "group_scope_id": group,
                })
            if action == RETIRE_ACTION:
                if target is None:
                    return ClassificationApproval("failed", "schema_invalid", "停用需要目标分类")
                class_id = _int(target, "target_class_id", minimum=1)
                head = _scoped_class(conn, class_id, acct, group)
                if head is None:
                    raise _Conflict("目标分类不存在或不在本范围。", code="not_found")
                if int(head["head_version"]) != expected:
                    raise _Conflict("分类版本已变化，请重新预览。", code="version_conflict",
                                    detail={"expected_head": expected, "current_head": int(head["head_version"])})
                current = _version_row(conn, class_id, expected)
                if current is None or current["definition"] is None:
                    raise _Conflict("当前分类定义损坏，不能停用。", code="definition_corrupt")
                if current["status"] == "retired":
                    raise _Conflict("分类已经停用。", code="already_retired")
                scope_set = repo.sp.resolve_scope_set(repo.global_scope_id(conn), acct, group)
                fresh = _preview_core(conn, scope_set, acct, group, current["definition"],
                                      target_class_id=class_id, expected_head=expected, action=RETIRE_ACTION)
                saved = payload.get("impact") if isinstance(payload.get("impact"), dict) else {}
                if saved.get("matched_digest") != fresh["impact"]["matched_digest"]:
                    raise _Conflict("停用前的影响已经变化，请重新预览。", code="preview_stale")
                now = utc_now_iso(); version = expected + 1
                conn.execute("UPDATE semantic_classes SET head_version=?,updated_at=? WHERE class_id=?",
                             (version, now, class_id))
                conn.execute(
                    "INSERT INTO semantic_class_versions(class_id,version,definition_json,status,action,"
                    "previous_version,actor,created_at,reason,proposal_id,restore_from_version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                    (class_id, version, _dumps(current["definition"]), "retired", "retire", expected,
                     str(actor_id or actor_type), now, str(proposal.get("rationale") or note or "")[:2000], pid),
                )
                epoch = _bump_epoch(conn, acct, group, actor=str(actor_id or actor_type), reason="retire_classification",
                                    class_id=class_id, class_version=version, proposal_id=pid)
                if not _mark(conn, pid, "approved", actor_type, actor_id, note):
                    raise _Conflict("提案在审批过程中被其他事务改动。", code="not_pending")
                return ClassificationApproval("success", "", "分类已停用", {
                    "resource_type": "classification", "class_id": class_id, "version": version,
                    "status": "retired", "epoch": epoch["epoch"], "enabled": epoch["enabled"],
                    "account_scope_id": acct, "group_scope_id": group,
                })
            if action == MERGE_ACTION:
                return _approve_merge_tx(conn, pid, payload, acct, group, actor_type, actor_id, note)
            if action == SPLIT_ACTION:
                return _approve_split_tx(conn, pid, payload, acct, group, actor_type, actor_id, note)
            return ClassificationApproval("failed", "payload_action_mismatch", "未知分类动作")
    except _Conflict as exc:
        # 仅把仍然 pending 的提案标成 conflict；不改变版本/开关。
        try:
            _mark(conn, pid, "conflict", actor_type, actor_id, str(exc))
        except sqlite3.Error:
            pass
        return ClassificationApproval("conflict", exc.code, str(exc), dict(exc.detail))
    except ClassificationError as exc:
        return ClassificationApproval("failed", exc.code, str(exc), dict(exc.detail))
    except (repo.RepositoryError, ValueError, sqlite3.Error) as exc:
        return ClassificationApproval("failed", getattr(exc, "code", "apply_failed"), str(exc))


def pending_for_scope(conn, account_scope_id: int, group_scope_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,action_type,payload_json,review_status,created_at,review_note,base_version"
        " FROM proposals WHERE action_type IN (?,?,?,?) AND review_status IN ('pending','conflict')"
        " ORDER BY id DESC", (PUBLISH_ACTION, RETIRE_ACTION, MERGE_ACTION, SPLIT_ACTION),
    ).fetchall()
    out = []
    for row in rows:
        payload = _loads(row["payload_json"], {})
        if payload.get("account_scope_id") == account_scope_id and payload.get("group_scope_id") == group_scope_id:
            item = dict(row)
            item["payload"] = payload
            out.append(item)
    return out
