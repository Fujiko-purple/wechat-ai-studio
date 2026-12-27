"""admin.data_records · 字段模板与通用记录的只读查询层（不写库、不拼用户输入）。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..curator import views as view_rules
from ..ontology import classification_registry, field_templates as ft, proposals, records
from .data_inbox import ACTION_LABELS, OBJECT_TYPE_LABELS, REVIEW_STATUS_LABELS
from .data_studio import groups as authorized_groups


def _loads(raw: Any, fallback: Any):
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def catalog(conn: sqlite3.Connection, scope: Any) -> dict[str, Any]:
    acct, group = int(scope.account_scope_id), int(scope.group_scope_id)
    result: dict[str, Any] = {
        "account_scope_id": acct, "group_scope_id": group, "groups": authorized_groups(conn),
        "schema_ready": ft.tables_ready(conn), "templates": [], "records": [], "classes": [],
        "pending": [], "reference_options": [], "warnings": [],
    }
    if not result["schema_ready"]:
        result["warnings"].append("当前世界库尚未升级到字段模板/通用记录结构（需要 world v8）；页面只读，不能提交。")
        return result
    result["templates"] = ft.list_templates(conn, acct, group)
    # 选择当前账号/群可用的引用对象（只读、活跃、已验证可见；仅沿用原可读范围，不扩张权限）。
    # version 供分类 include_refs 等普通选择器自动绑定对象版本；记录只属于当前账号/群的模板。
    readable = sorted(int(x) for x in scope.readable_ids())
    if readable:
        ph = ",".join("?" for _ in readable)
        sql = (
            "SELECT o.id,o.object_type AS kind,o.scope_id,o.version,COALESCE(w.title,c.title,m.display_name,e.canonical_name,"
            "k.term,ep.topic_title,r.title,'') AS label FROM objects o "
            "LEFT JOIN works w ON w.object_id=o.id LEFT JOIN chapters c ON c.object_id=o.id "
            "LEFT JOIN members m ON m.object_id=o.id LEFT JOIN entities e ON e.object_id=o.id "
            "LEFT JOIN memes k ON k.object_id=o.id LEFT JOIN episodes ep ON ep.object_id=o.id "
            "LEFT JOIN records r ON r.object_id=o.id "
            "LEFT JOIN field_templates rt ON rt.template_id=r.template_id "
            "WHERE o.status='active' AND o.scope_id IN (" + ph + ") "
            "AND (o.object_type!='record' OR (r.object_id IS NOT NULL AND rt.account_scope_id=? AND rt.group_scope_id=?)) "
            "AND (o.object_type!='chapter' OR EXISTS (SELECT 1 FROM works pw JOIN objects po ON po.id=pw.object_id "
            "WHERE pw.object_id=c.work_object_id AND po.object_type='work' AND po.status='active' AND po.scope_id=o.scope_id)) "
            "ORDER BY o.object_type,o.id LIMIT 800"
        )
        for row in conn.execute(sql, [*readable, acct, group]).fetchall():
            item = dict(row)
            item["version"] = int(item["version"])
            item["label"] = (item.get("label") or "（无标题）")[:80]
            item["kind_label"] = OBJECT_TYPE_LABELS.get(item["kind"], item["kind"])
            result["reference_options"].append(item)
    # 记录列表：只列本账号模板且本群 scope 的记录（含已归档，明确状态）。
    rows = conn.execute(
        "SELECT o.id FROM objects o JOIN records r ON r.object_id=o.id "
        "JOIN field_templates t ON t.template_id=r.template_id "
        "WHERE o.object_type='record' AND o.scope_id=? AND t.account_scope_id=? AND t.group_scope_id=? "
        "ORDER BY o.updated_at DESC,o.id DESC LIMIT 500",
        (group, acct, group),
    ).fetchall()
    for row in rows:
        try:
            info = records.describe_record(conn, int(row["id"]))
        except records.RecordError:
            continue
        obj = info["object"]; tpl = info.get("template") or {}
        fields = info.get("fields") or []
        result["records"].append({
            "id": int(obj["id"]), "version": int(obj["version"]), "status": str(obj["status"]),
            "created_at": obj.get("created_at"), "updated_at": obj.get("updated_at"),
            "title": (info.get("record") or {}).get("title") or "（无标题记录）",
            "summary": (info.get("record") or {}).get("summary") or "",
            "template_id": (info.get("record") or {}).get("template_id", tpl.get("template_id")),
            "template_version": (info.get("record") or {}).get("template_version", tpl.get("template_version")),
            "template_name": tpl.get("name") or "未知模板",
            "template_status": tpl.get("status") or "unknown",
            "upgrade_available": bool(tpl.get("upgrade_available")),
            "template_error": info.get("template_error"),
            "read_only": bool(info.get("read_only")), "warnings": list(info.get("warnings") or []),
            "fields": [{"name": f["name"], "label": f["label"], "type": f["type"],
                        "required": f["required"], "value": f.get("value")} for f in fields],
            "values": info.get("values"),
        })
    try:
        result["classes"] = classification_registry.list_classes(conn, acct, group)
    except Exception:
        result["classes"] = []
    try:
        pending = proposals.list_pending(conn, scope_set=scope, limit=60)
    except Exception:
        pending = []
    for item in pending:
        action = item.get("action_type")
        payload = item.get("payload") or {}
        pending_fields = payload.get("fields") if isinstance(payload, dict) else None
        is_record_upgrade = (action == "update_object" and isinstance(pending_fields, dict)
                             and isinstance(pending_fields.get("record_upgrade"), dict))
        relevant = (action in ("publish_field_template", "retire_field_template",
                               "merge_classification", "split_classification")
                    or (action == "create_object" and isinstance(payload, dict) and payload.get("object_type") == "record")
                    or is_record_upgrade)
        if not relevant:
            continue
        result["pending"].append({
            "id": int(item["id"]), "action_type": action,
            "action_label": "升级记录模板" if is_record_upgrade else ACTION_LABELS.get(action, action),
            "record_upgrade": bool(is_record_upgrade),
            "status": item.get("review_status"), "status_label": REVIEW_STATUS_LABELS.get(item.get("review_status"), item.get("review_status")),
            "created_at": item.get("created_at"),
        })
    return result


def ensure_record_scope(conn: sqlite3.Connection, scope: Any, record_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT o.id,o.object_type,o.scope_id AS object_scope,t.account_scope_id,t.group_scope_id "
        "FROM objects o JOIN records r ON r.object_id=o.id JOIN field_templates t ON t.template_id=r.template_id "
        "WHERE o.id=?", (int(record_id),),
    ).fetchone()
    if row is None or str(row["object_type"]) != "record" or int(row["object_scope"]) != int(scope.group_scope_id) \
            or int(row["account_scope_id"]) != int(scope.account_scope_id) or int(row["group_scope_id"]) != int(scope.group_scope_id):
        raise records.RecordError("当前账号和群中没有这条通用记录。", code="record_not_found", status=404)
    return dict(row)


def _history(conn: sqlite3.Connection, record_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,proposal_id,actor_type,actor_id,action,from_version,to_version,before_json,after_json,created_at "
        "FROM audit_logs WHERE target_object_id=? ORDER BY id DESC LIMIT 50", (int(record_id),),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        before = _loads(item.pop("before_json", "{}"), {})
        after = _loads(item.pop("after_json", "{}"), {})
        bf = before.get("fields") if isinstance(before, dict) and isinstance(before.get("fields"), dict) else {}
        af = after.get("fields") if isinstance(after, dict) and isinstance(after.get("fields"), dict) else {}
        changes = []
        for key in ("title", "summary", "values", "template_id", "template_version"):
            if key in af or key in bf:
                changes.append({"field": key, "from": bf.get(key), "to": af.get(key)})
        item["before"] = before; item["after"] = after; item["changes"] = changes
        out.append(item)
    return out


def record_detail(conn: sqlite3.Connection, scope: Any, record_id: int) -> dict[str, Any]:
    ensure_record_scope(conn, scope, record_id)
    info = records.describe_record(conn, int(record_id))
    info["history"] = _history(conn, int(record_id))
    return info


def class_history(conn: sqlite3.Connection, scope: Any, class_id: int) -> dict[str, Any]:
    return classification_registry.history(conn, int(class_id), int(scope.account_scope_id), int(scope.group_scope_id))


def template_history(conn: sqlite3.Connection, scope: Any, template_id: int) -> dict[str, Any]:
    return ft.history(conn, int(template_id), int(scope.account_scope_id), int(scope.group_scope_id))
