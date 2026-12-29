"""curator.classification_tools · 治理 Agent 的分类只读与草案工具。

工具只读本账号/群的正式分类，或保存工作稿；不发布、不审批、不打开辅助开关。
草案存于私有工作库（与视图同一文件），不是 world 的正式定义。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ..ontology import classification_registry as registry
from ..ontology import classification_rules as rules
from ..storage.schema_world import utc_now_iso
from .workspace import Journal

_DRAFT_SCHEMA = """
CREATE TABLE IF NOT EXISTS classification_drafts (
    draft_id TEXT PRIMARY KEY,
    bucket TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('publish','retire','restore')),
    target_class_id INTEGER,
    observed_version INTEGER,
    base_version INTEGER NOT NULL DEFAULT 0,
    definition_json TEXT NOT NULL DEFAULT '',
    restore_from_version INTEGER,
    rationale TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

TOOL_SPECS = (
    {
        "name": "read_classifications",
        "description": "只读本账号/群已发布的正式分类（定义、版本、状态、历史）；不含其他群，也不读取工作区草案。",
        "parameters": (
            {"name": "class_id", "type": "integer", "required": False},
            {"name": "include_retired", "type": "boolean", "required": False},
        ),
    },
    {
        "name": "propose_classification",
        "description": "提出新分类或修订草案，保存为工作稿供管理员预览；不正式发布。修订须给目标与所观察的版本。",
        "parameters": (
            {"name": "definition", "type": "object", "required": True},
            {"name": "target_class_id", "type": "integer", "required": False},
            {"name": "observed_version", "type": "integer", "required": False},
            {"name": "rationale", "type": "string", "required": True},
            {"name": "evidence_msg_uids", "type": "array", "required": False},
        ),
    },
    {
        "name": "suggest_classification_change",
        "description": "提出停用某分类或恢复到某个历史版本的草案/理由；只保存工作稿，停用/恢复仍由管理员预览审批。",
        "parameters": (
            {"name": "mode", "type": "string", "required": True},
            {"name": "class_id", "type": "integer", "required": True},
            {"name": "observed_version", "type": "integer", "required": True},
            {"name": "rationale", "type": "string", "required": True},
            {"name": "restore_from_version", "type": "integer", "required": False},
        ),
    },
)
TOOL_NAMES = tuple(spec["name"] for spec in TOOL_SPECS)


def _bucket(scope_set) -> str:
    return "classification:" + str(int(scope_set.account_scope_id)) + ":" + str(int(scope_set.group_scope_id))


def _ok(data): return {"ok": True, "data": data}
def _err(code, message): return {"ok": False, "code": code, "message": message}


def _open(conn):
    row = conn.execute("PRAGMA database_list").fetchone()
    path = str(row[2] or "") if row is not None else ""
    if not path:
        return None, path
    return Journal(path), path


def _ensure_drafts(log) -> None:
    with log.open(create=True, write=True) as conn:
        conn.execute(_DRAFT_SCHEMA)


def _draft(row) -> dict[str, Any]:
    item = dict(row)
    try:
        item["definition"] = json.loads(item.pop("definition_json") or "null")
    except ValueError:
        item["definition"] = None
    try:
        item["evidence_msg_uids"] = json.loads(item.pop("evidence_json") or "[]")
    except ValueError:
        item["evidence_msg_uids"] = []
    return item


def list_drafts(world_path: str, scope_set) -> list[dict[str, Any]]:
    log = Journal(world_path)
    if not log.path.is_file():
        return []
    with log.open() as conn:
        if conn is None:
            return []
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='classification_drafts'").fetchone()
        if not exists:
            return []
        rows = conn.execute("SELECT * FROM classification_drafts WHERE bucket=? ORDER BY created_at DESC, draft_id DESC",
                            (_bucket(scope_set),)).fetchall()
        return [_draft(r) for r in rows]


def get_draft(world_path: str, scope_set, draft_id: str) -> dict[str, Any] | None:
    if not isinstance(draft_id, str) or not 1 <= len(draft_id) <= 80:
        return None
    log = Journal(world_path)
    if not log.path.is_file():
        return None
    with log.open() as conn:
        if conn is None:
            return None
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='classification_drafts'").fetchone()
        if not exists:
            return None
        row = conn.execute("SELECT * FROM classification_drafts WHERE bucket=? AND draft_id=?",
                           (_bucket(scope_set), draft_id)).fetchone()
        return _draft(row) if row is not None else None


def _save_draft(conn, *, scope_set, run_id: str, kind: str, target_class_id: int | None,
                observed_version: int | None, base_version: int, definition: dict[str, Any] | None,
                restore_from_version: int | None, rationale: str, evidence: list[str]) -> dict[str, Any]:
    log, path = _open(conn)
    if log is None:
        raise RuntimeError("当前连接没有可保存草案的工作库文件")
    _ensure_drafts(log)
    bucket = _bucket(scope_set)
    ident = rules.definition_digest(definition) if definition is not None else ""
    seed = json.dumps([bucket, run_id, kind, target_class_id, observed_version, restore_from_version,
                       rationale, ident], ensure_ascii=False, separators=(",", ":"))
    draft_id = "cd_" + hashlib.sha256(seed.encode()).hexdigest()[:24]
    now = utc_now_iso()
    with log.open(write=True) as wl:
        existing = wl.execute("SELECT * FROM classification_drafts WHERE bucket=? AND draft_id=?",
                              (bucket, draft_id)).fetchone()
        if existing is not None:
            return _draft(existing)
        wl.execute(
            "INSERT INTO classification_drafts(draft_id,bucket,run_id,kind,target_class_id,observed_version,"
            "base_version,definition_json,restore_from_version,rationale,evidence_json,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, bucket, str(run_id or ""), kind, target_class_id, observed_version, base_version,
             json.dumps(definition, ensure_ascii=False, sort_keys=True) if definition is not None else "",
             restore_from_version, rationale[:2000], json.dumps(evidence, ensure_ascii=False), "draft", now, now),
        )
        row = wl.execute("SELECT * FROM classification_drafts WHERE draft_id=?", (draft_id,)).fetchone()
        return _draft(row)


def call_tool(conn, name: str, arguments: dict[str, Any], *, scope_set, run_id: str | None = None) -> dict[str, Any]:
    if scope_set is None:
        return _err("scope_denied", "调用方未绑定账号和群范围。")
    acct, group = int(scope_set.account_scope_id), int(scope_set.group_scope_id)
    try:
        if name == "read_classifications":
            args = arguments or {}
            unknown = set(args) - {"class_id", "include_retired"}
            if unknown:
                return _err("invalid_arguments", "不认识的参数：" + ", ".join(sorted(unknown)))
            if not registry.tables_ready(conn):
                return _err("classification_unavailable", "当前世界库尚未安装分类发布结构。")
            try:
                include_retired = args.get("include_retired", True)
                if not isinstance(include_retired, bool):
                    return _err("invalid_arguments", "include_retired 必须是布尔值")
                classes = registry.list_classes(conn, acct, group, include_retired=include_retired)
                if args.get("class_id") is not None:
                    cid = args["class_id"]
                    if type(cid) is not int or cid < 1:
                        return _err("invalid_arguments", "class_id 必须是正整数")
                    classes = [c for c in classes if c["class_id"] == cid]
                    if not classes:
                        return _err("not_found", "本账号和群中没有这个分类。")
                return _ok({"account_scope_id": acct, "group_scope_id": group,
                            "classes": [{"class_id": c["class_id"], "version": c["head_version"],
                                         "status": c["status"], "definition": c["definition"],
                                         "updated_at": c["updated_at"]} for c in classes]})
            except registry.ClassificationError as exc:
                return _err(exc.code, str(exc))

        if name == "propose_classification":
            args = arguments or {}
            unknown = set(args) - {"definition", "target_class_id", "observed_version", "rationale", "evidence_msg_uids"}
            if unknown:
                return _err("invalid_arguments", "不认识的参数：" + ", ".join(sorted(unknown)))
            if "definition" not in args or not isinstance(args.get("rationale"), str) or not args["rationale"].strip():
                return _err("invalid_arguments", "需要 definition 与非空 rationale")
            if not registry.tables_ready(conn):
                return _err("classification_unavailable", "当前世界库尚未安装分类发布结构。")
            try:
                definition = rules.normalize_definition(args["definition"])
            except rules.ClassificationError as exc:
                return _err(exc.code, str(exc))
            target = args.get("target_class_id")
            observed = args.get("observed_version")
            if target is not None:
                if type(target) is not int or target < 1:
                    return _err("invalid_arguments", "target_class_id 必须是正整数")
                if type(observed) is not int or observed < 1:
                    return _err("invalid_arguments", "修订必须提供所观察到的 observed_version")
                try:
                    head = registry.get_class(conn, target, acct, group)
                except registry.ClassificationError as exc:
                    return _err(exc.code, str(exc))
                if head["head_version"] != observed:
                    return _err("version_conflict", "分类版本已变化，请先重新读取当前定义")
                if head["status"] != "active":
                    return _err("conflict", "请先恢复已停用的分类，或改为新建分类")
                base = observed
            else:
                if observed not in (None, 0):
                    return _err("invalid_arguments", "新分类不能指定 observed_version")
                target = None; base = 0
            previous = head["definition"] if target is not None else {}
            if any(definition.get(key) != (previous or {}).get(key) for key in ("semantic", "connections")):
                return _err("invalid_arguments", "逐条判断与分类联系须在知识管家中完整核对，不能用规则草案改写。")
            evidence_raw = args.get("evidence_msg_uids", [])
            if not isinstance(evidence_raw, list) or any(not isinstance(x, str) for x in evidence_raw):
                return _err("invalid_arguments", "evidence_msg_uids 必须是字符串数组")
            evidence = []
            for uid in evidence_raw[:8]:
                row = conn.execute("SELECT group_scope_id FROM messages WHERE msg_uid=?", (uid,)).fetchone()
                if row is None or int(row[0]) != group:
                    return _err("evidence_missing", "证据消息不存在或不属于本群。")
                if uid not in evidence: evidence.append(uid)
            draft = _save_draft(conn, scope_set=scope_set, run_id=str(run_id or ""), kind="publish",
                                target_class_id=target, observed_version=observed, base_version=base,
                                definition=definition, restore_from_version=None,
                                rationale=args["rationale"].strip(), evidence=evidence)
            return _ok({"draft_id": draft["draft_id"], "kind": "publish", "status": "draft",
                        "target_class_id": target, "base_version": base,
                        "definition_digest": rules.definition_digest(definition),
                        "notice": "已保存为工作稿，尚未提交或发布；请由管理员在分类发布预览中核对。"})

        if name == "suggest_classification_change":
            args = arguments or {}
            unknown = set(args) - {"mode", "class_id", "observed_version", "rationale", "restore_from_version"}
            if unknown:
                return _err("invalid_arguments", "不认识的参数：" + ", ".join(sorted(unknown)))
            if not registry.tables_ready(conn):
                return _err("classification_unavailable", "当前世界库尚未安装分类发布结构。")
            mode = args.get("mode")
            if mode not in ("retire", "restore"):
                return _err("invalid_arguments", "mode 只允许 retire 或 restore")
            cid, observed = args.get("class_id"), args.get("observed_version")
            if type(cid) is not int or cid < 1 or type(observed) is not int or observed < 1:
                return _err("invalid_arguments", "需要 class_id 与 observed_version 正整数")
            if not isinstance(args.get("rationale"), str) or not args["rationale"].strip():
                return _err("invalid_arguments", "需要非空 rationale")
            try:
                head = registry.get_class(conn, cid, acct, group)
            except registry.ClassificationError as exc:
                return _err(exc.code, str(exc))
            if head["head_version"] != observed:
                return _err("version_conflict", "分类版本已变化，请重新读取")
            restore_from = args.get("restore_from_version")
            if mode == "retire":
                if restore_from is not None:
                    return _err("invalid_arguments", "停用建议不接受 restore_from_version")
                if head["status"] != "active":
                    return _err("conflict", "分类已经停用")
                definition = head["definition"]
            else:
                if type(restore_from) is not int or restore_from < 1 or restore_from > observed:
                    return _err("invalid_arguments", "恢复建议需要有效 restore_from_version")
                old = registry.history(conn, cid, acct, group)["history"]
                source = next((h for h in old if h["version"] == restore_from), None)
                if source is None or source.get("definition") is None:
                    return _err("not_found", "历史版本不存在或定义损坏")
                if head["status"] == "active":
                    return _err("conflict", "当前分类仍在生效；恢复只用于已停用分类")
                definition = source["definition"]
            draft = _save_draft(conn, scope_set=scope_set, run_id=str(run_id or ""), kind=mode,
                                target_class_id=cid, observed_version=observed, base_version=observed,
                                definition=definition, restore_from_version=restore_from,
                                rationale=args["rationale"].strip(), evidence=[])
            return _ok({"draft_id": draft["draft_id"], "kind": mode, "status": "draft",
                        "class_id": cid, "base_version": observed, "restore_from_version": restore_from,
                        "notice": "已保存为建议工作稿，未停用或恢复；请由管理员预览并审批。"})
        return _err("unknown_tool", "未知分类工具：" + repr(name))
    except (ValueError, TypeError, RuntimeError) as exc:
        return _err("invalid_arguments", str(exc)[:300])
