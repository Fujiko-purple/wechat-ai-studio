"""curator.record_tools · 治理 Agent 的字段模板与通用记录工具。

只读当前账号/群的正式模板、记录，或把草案保存为 pending 类型化提案；
不批准、不直接写正式对象、不执行 DDL，也不能指定作用域或绕过版本基线。
"""
from __future__ import annotations

from typing import Any

from ..ontology import classification_registry as registry
from ..ontology import field_templates as ft
from ..ontology import proposals as proposals_mod
from ..ontology import records as records_mod
from ..ontology import classification_rules as rules

TOOL_SPECS = (
    {
        "name": "read_field_templates",
        "description": "只读本账号/群已发布的字段模板（稳定 template_id、版本、状态、定义、绑定记录数）。",
        "parameters": (
            {"name": "template_id", "type": "integer", "required": False},
            {"name": "include_retired", "type": "boolean", "required": False},
        ),
    },
    {
        "name": "read_records",
        "description": "只读本账号/群可见的通用记录（标题、摘要、按绑定模板版本的值、告警）；不跨账号/群。",
        "parameters": (
            {"name": "record_id", "type": "integer", "required": False},
            {"name": "template_id", "type": "integer", "required": False},
            {"name": "limit", "type": "integer", "required": False},
        ),
    },
    {
        "name": "propose_field_template",
        "description": "提出字段模板草案（仅保存 pending 提案供人工预览审批，不发布、不执行 DDL）。新模板不带 template_id；修订必须给 template_id 与所观察的 observed_version。",
        "parameters": (
            {"name": "definition", "type": "object", "required": True},
            {"name": "template_id", "type": "integer", "required": False},
            {"name": "observed_version", "type": "integer", "required": False},
            {"name": "rationale", "type": "string", "required": True},
            {"name": "evidence_msg_uids", "type": "array", "required": False},
        ),
    },
    {
        "name": "suggest_field_template_change",
        "description": "提出停用字段模板或回退到某个历史版本的 pending 提案（不批准、不执行）。",
        "parameters": (
            {"name": "mode", "type": "string", "required": True},
            {"name": "template_id", "type": "integer", "required": True},
            {"name": "observed_version", "type": "integer", "required": True},
            {"name": "restore_from_version", "type": "integer", "required": False},
            {"name": "rationale", "type": "string", "required": True},
        ),
    },
    {
        "name": "propose_record",
        "description": "提出通用记录新建/修改/归档草案，仅保存 pending 提案。新建须给准确 template_id/template_version/title/summary/values；修改/归档只需 record_id，版本由服务端读取。",
        "parameters": (
            {"name": "mode", "type": "string", "required": True},
            {"name": "template_id", "type": "integer", "required": False},
            {"name": "template_version", "type": "integer", "required": False},
            {"name": "record_id", "type": "integer", "required": False},
            {"name": "title", "type": "string", "required": False},
            {"name": "summary", "type": "string", "required": False},
            {"name": "values", "type": "object", "required": False},
            {"name": "rationale", "type": "string", "required": True},
            {"name": "evidence_msg_uids", "type": "array", "required": False},
        ),
    },
    {
        "name": "propose_classification_merge",
        "description": "提出分类合并草案（一个逻辑操作覆盖多个类，仅 pending）：保留目标类并调整定义，来源类随后追加停用版本与血缘；不自动移动知识。",
        "parameters": (
            {"name": "target_class_id", "type": "integer", "required": True},
            {"name": "source_class_ids", "type": "array", "required": True},
            {"name": "expected_heads", "type": "object", "required": True},
            {"name": "definition", "type": "object", "required": False},
            {"name": "rationale", "type": "string", "required": True},
        ),
    },
    {
        "name": "propose_classification_split",
        "description": "提出分类拆分草案（仅 pending）：源类追加新版本（active 或 retired），每个新类获得新的稳定 class_id 并记录血缘；不自动移动知识。",
        "parameters": (
            {"name": "source_class_id", "type": "integer", "required": True},
            {"name": "observed_version", "type": "integer", "required": True},
            {"name": "source_status", "type": "string", "required": True},
            {"name": "source_definition", "type": "object", "required": True},
            {"name": "new_definitions", "type": "array", "required": True},
            {"name": "rationale", "type": "string", "required": True},
        ),
    },
)
TOOL_NAMES = tuple(spec["name"] for spec in TOOL_SPECS)
_SPECS = {spec["name"]: spec for spec in TOOL_SPECS}


def _ok(data): return {"ok": True, "data": data}
def _err(code, message): return {"ok": False, "code": code, "message": message}


def _int_arg(args: dict[str, Any], name: str, *, required: bool = False, minimum: int = 1) -> int:
    value = args.get(name)
    if value is None:
        if required:
            raise ValueError(name + " 必填")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(name + " 必须是 >= " + str(minimum) + " 的整数")
    return int(value)


def _unknown(args: dict[str, Any], spec: dict[str, Any]):
    allowed = {p["name"] for p in spec["parameters"]}
    extra = sorted(set(args) - allowed)
    if extra:
        raise ValueError("不认识的参数：" + ", ".join(extra))


def _rationale(args: dict[str, Any]) -> str:
    value = args.get("rationale")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("rationale 必须是非空文本")
    return value.strip()[:2000]


def _evidence(conn, scope_set, raw, *, strict_limit: bool = False) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise ValueError("evidence_msg_uids 必须是字符串数组")
    if strict_limit:
        uids = []
        for value in raw:
            uid = value.strip()
            if uid in uids:
                continue
            if len(uids) >= proposals_mod.MAX_EVIDENCE:
                raise ValueError("evidence_msg_uids 最多允许 8 条不同的证据消息")
            uids.append(uid)
    else:
        uids = []
        for uid in raw[:proposals_mod.MAX_EVIDENCE]:
            if uid not in uids:
                uids.append(uid)
    out = []
    for uid in uids:
        row = conn.execute("SELECT group_scope_id FROM messages WHERE msg_uid=?", (uid,)).fetchone()
        if row is None or int(row[0]) != int(scope_set.group_scope_id):
            raise LookupError("evidence_missing")
        out.append(uid)
    return out


def _read_templates(conn, scope, args):
    include = args.get("include_retired", True)
    if not isinstance(include, bool):
        raise ValueError("include_retired 必须是布尔值")
    templates = ft.list_templates(conn, scope.account_scope_id, scope.group_scope_id, include_retired=include)
    tid = _int_arg(args, "template_id")
    if tid is not None:
        templates = [t for t in templates if int(t["template_id"]) == tid]
        if not templates:
            raise LookupError("not_found")
    return [{"template_id": t["template_id"], "head_version": t["head_version"], "status": t["status"],
             "definition": t["definition"], "usage": t["usage"], "updated_at": t["updated_at"]} for t in templates]


def _read_records(conn, scope, args):
    rid = _int_arg(args, "record_id")
    tid = _int_arg(args, "template_id")
    limit = _int_arg(args, "limit", minimum=1) or 20
    limit = min(limit, 50)
    acct, group = int(scope.account_scope_id), int(scope.group_scope_id)
    sql = ("SELECT o.id FROM objects o JOIN records r ON r.object_id=o.id JOIN field_templates t ON t.template_id=r.template_id "
           "WHERE o.object_type='record' AND o.scope_id=? AND t.account_scope_id=? AND t.group_scope_id=?")
    params: list[Any] = [group, acct, group]
    if rid is not None:
        sql += " AND o.id=?"; params.append(rid)
    if tid is not None:
        sql += " AND r.template_id=?"; params.append(tid)
    sql += " ORDER BY o.updated_at DESC, o.id DESC LIMIT ?"; params.append(limit)
    out = []
    for row in conn.execute(sql, params).fetchall():
        info = records_mod.describe_record(conn, int(row[0]))
        obj = info["object"]; rec = info.get("record") or {}; tp = info.get("template") or {}
        out.append({"record_id": int(obj["id"]), "version": int(obj["version"]), "status": obj["status"],
                    "title": rec.get("title"), "summary": rec.get("summary"),
                    "template_id": rec.get("template_id"), "template_version": rec.get("template_version"),
                    "template_name": tp.get("name"), "template_status": tp.get("status"),
                    "values": info.get("values"), "read_only": bool(info.get("read_only")),
                    "warnings": list(info.get("warnings") or [])})
    if rid is not None and not out:
        raise LookupError("not_found")
    return out


def call_tool(conn, name: str, arguments: dict[str, Any], *, scope_set, run_id: str | None = None) -> dict[str, Any]:
    if scope_set is None:
        return _err("scope_denied", "调用方未绑定账号和群范围。")
    if name not in _SPECS:
        return _err("unknown_tool", "未知记录/模板工具：" + repr(name))
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _err("invalid_arguments", "arguments 必须是对象")
    args = dict(arguments)
    spec = _SPECS[name]
    acct, group = int(scope_set.account_scope_id), int(scope_set.group_scope_id)
    try:
        _unknown(args, spec)
        if not ft.tables_ready(conn):
            return _err("template_unavailable", "当前世界库尚未安装字段模板/通用记录结构（需 world v8）。")
        if name == "read_field_templates":
            return _ok({"account_scope_id": acct, "group_scope_id": group, "templates": _read_templates(conn, scope_set, args)})
        if name == "read_records":
            return _ok({"account_scope_id": acct, "group_scope_id": group, "records": _read_records(conn, scope_set, args)})
        if name == "propose_field_template":
            rationale = _rationale(args)
            evidence = _evidence(conn, scope_set, args.get("evidence_msg_uids"), strict_limit=True)
            if "definition" not in args:
                raise ValueError("definition 必填")
            tid = _int_arg(args, "template_id")
            observed = args.get("observed_version")
            if tid is not None:
                if type(observed) is not int or observed < 1:
                    raise ValueError("修订已有模板必须给 observed_version（正整数）")
                head = ft.get_template(conn, tid, acct, group)
                if int(head["head_version"]) != observed:
                    return _err("version_conflict", "模板版本已变化，请先重新读取当前定义")
                if head["status"] == "retired":
                    return _err("expected_retired", "模板已停用，请改用 suggest_field_template_change 的 restore 模式")
                res = ft.propose_publish(conn, account_scope_id=acct, group_scope_id=group, definition=args["definition"],
                                         template_id=tid, expected_head=observed, rationale=rationale, run_id=run_id,
                                         actor_id="curator", evidence_msg_uids=evidence)
            else:
                if observed not in (None, 0):
                    raise ValueError("新模板不能指定 observed_version")
                res = ft.propose_publish(conn, account_scope_id=acct, group_scope_id=group, definition=args["definition"],
                                         template_id=None, expected_head=0, rationale=rationale, run_id=run_id,
                                         actor_id="curator", evidence_msg_uids=evidence)
            return _ok({"proposal_id": res["proposal_id"], "created": res["created"], "review_status": res["review_status"],
                        "kind": "field_template", "notice": "已保存为待审模板提案；未发布，须管理员在收件箱批准。"})
        if name == "suggest_field_template_change":
            rationale = _rationale(args)
            mode = args.get("mode")
            if mode not in ("retire", "restore"):
                raise ValueError("mode 只允许 retire 或 restore")
            tid = _int_arg(args, "template_id", required=True)
            observed = _int_arg(args, "observed_version", required=True)
            head = ft.get_template(conn, tid, acct, group)
            if int(head["head_version"]) != observed:
                return _err("version_conflict", "模板版本已变化，请重新读取")
            if mode == "retire":
                if args.get("restore_from_version") is not None:
                    raise ValueError("retire 不接受 restore_from_version")
                if head["status"] != "active":
                    return _err("already_retired", "模板已经停用")
                res = ft.propose_retire(conn, account_scope_id=acct, group_scope_id=group, template_id=tid,
                                        expected_head=observed, rationale=rationale, run_id=run_id, actor_id="curator")
            else:
                src = _int_arg(args, "restore_from_version", required=True)
                res = ft.propose_restore(conn, account_scope_id=acct, group_scope_id=group, template_id=tid,
                                         source_version=src, expected_head=observed, rationale=rationale,
                                         run_id=run_id, actor_id="curator")
            return _ok({"proposal_id": res["proposal_id"], "created": res["created"], "review_status": res["review_status"],
                        "kind": "field_template", "notice": "已保存为待审模板变更提案；未停用/回退，须管理员人工批准。"})
        if name == "propose_record":
            rationale = _rationale(args)
            evidence = _evidence(conn, scope_set, args.get("evidence_msg_uids"))
            mode = args.get("mode")
            if mode == "create":
                for key in ("template_id", "template_version", "title", "summary", "values"):
                    if key not in args:
                        raise ValueError("创建记录缺少必填参数：" + key)
                res = records_mod.submit_create(conn, scope_set, account_scope_id=acct, group_scope_id=group,
                                                template_id=_int_arg(args, "template_id", required=True),
                                                template_version=_int_arg(args, "template_version", required=True),
                                                title=args["title"], summary=args["summary"], values=args["values"],
                                                rationale=rationale, evidence_msg_uids=evidence, run_id=run_id,
                                                actor_id="curator")
            elif mode == "update":
                rid = _int_arg(args, "record_id", required=True)
                fields = {}
                for key in ("title", "summary", "values"):
                    if key in args: fields[key] = args[key]
                if not fields:
                    raise ValueError("update 至少给 title/summary/values 之一")
                current = records_mod._record_in_scope(conn, rid, acct, group)
                res = records_mod.submit_update(conn, scope_set, account_scope_id=acct, group_scope_id=group,
                                                record_id=rid, expected_version=int(current["object"]["version"]),
                                                fields=fields, rationale=rationale, evidence_msg_uids=evidence,
                                                run_id=run_id, actor_id="curator")
            elif mode == "archive":
                rid = _int_arg(args, "record_id", required=True)
                current = records_mod._record_in_scope(conn, rid, acct, group)
                res = records_mod.submit_archive(conn, scope_set, account_scope_id=acct, group_scope_id=group,
                                                 record_id=rid, expected_version=int(current["object"]["version"]),
                                                 rationale=rationale, evidence_msg_uids=evidence, run_id=run_id,
                                                 actor_id="curator")
            else:
                raise ValueError("mode 只允许 create / update / archive")
            return _ok({"proposal_id": res["proposal_id"], "created": res["created"], "review_status": res["review_status"],
                        "kind": "record", "record_action": res.get("record_action"),
                        "notice": "已保存为待审记录提案；未写入正式记录，须管理员在收件箱批准。"})
        if name == "propose_classification_merge":
            rationale = _rationale(args)
            heads = args.get("expected_heads")
            if isinstance(heads, dict):
                heads = {k: v for k, v in heads.items()}
            if not isinstance(heads, dict):
                raise ValueError("expected_heads 必须是 {class_id: version} 对象")
            res = registry.propose_merge(conn, scope_set, account_scope_id=acct, group_scope_id=group,
                                         target_class_id=_int_arg(args, "target_class_id", required=True),
                                         source_class_ids=args.get("source_class_ids"),
                                         expected_heads=heads, definition=args.get("definition"),
                                         rationale=rationale, run_id=run_id, actor_id="curator")
            p = res.get("preview") or {}
            return _ok({"proposal_id": res["proposal_id"], "created": res["created"], "review_status": res["review_status"],
                        "kind": "classification", "operation": "merge",
                        "definition_origin": p.get("definition_origin"), "warnings": p.get("warnings", []),
                        "notice": "已保存为待审合并提案；未改动分类/知识，须管理员核对定义、影响后人工批准。"})
        if name == "propose_classification_split":
            rationale = _rationale(args)
            res = registry.propose_split(conn, scope_set, account_scope_id=acct, group_scope_id=group,
                                         source_class_id=_int_arg(args, "source_class_id", required=True),
                                         expected_head=_int_arg(args, "observed_version", required=True),
                                         source_status=str(args.get("source_status") or ""),
                                         source_definition=args.get("source_definition"),
                                         new_definitions=args.get("new_definitions"),
                                         rationale=rationale, run_id=run_id, actor_id="curator")
            p = res.get("preview") or {}
            return _ok({"proposal_id": res["proposal_id"], "created": res["created"], "review_status": res["review_status"],
                        "kind": "classification", "operation": "split",
                        "warnings": p.get("warnings", []),
                        "notice": "已保存为待审拆分提案；未改动分类/知识，须管理员核对定义、影响后人工批准。"})
        return _err("unknown_tool", "未知记录/模板工具：" + repr(name))
    except LookupError as exc:
        code = str(exc) if str(exc) in ("not_found", "evidence_missing") else "not_found"
        message = "当前账号/群没有这个对象。" if code == "not_found" else "证据消息不存在或不属于本群。"
        return _err(code, message)
    except ft.TemplateError as exc:
        return _err(exc.code, str(exc))
    except records_mod.RecordError as exc:
        return _err(exc.code, str(exc))
    except registry.ClassificationError as exc:
        return _err(exc.code, str(exc))
    except rules.ClassificationError as exc:
        return _err(exc.code, str(exc))
    except (ValueError, TypeError) as exc:
        return _err("invalid_arguments", str(exc)[:300])
