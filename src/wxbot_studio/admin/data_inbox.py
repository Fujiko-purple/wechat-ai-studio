"""admin.data_inbox · 收件箱页的只读查询层（待审提案 / 详情 / 证据 / diff）。

状态：W8 实现（w8-inbox）。

职责：
- 给 `GET /inbox` 与 `GET /inbox/{id}` 提供**参数化**查询，路由与模板只消费 dict
- 列表：动作类型、目标（对象名 / id 或「新建」）、创建时间、来源 curator_run、证据条数、冲突标记
- 详情：头信息 + payload（中文表格）+ 服务端算好的 diff + 证据（含消息时间/发言人）+ 冲突判定
- `all_scope_ids()`：本机管理员 = 库里全部 scope，**显式列表**交给 `ontology.approval`（不传 None）

不做：
- 不写任何库：本模块只有 SELECT；审批落地的写入由 `ontology.approval` 负责（路由调用）
- 不在 SQL 里拼用户输入：所有值都是绑定参数
- 不把 SQL 交给 router / 模板；不做鉴权（由 `admin/security.py` 的中间件负责）

契约：母文档 §14.1；docs/contracts/governance.md §2–§3
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..curator import manifest, recheck, workspace
from ..ontology import proposals, relation_changes, semantic_membership
from .data import _count, _rows, db_path, open_readonly

#: 列表每页条数（母文档 §14.1：待审提案一屏能看完；翻页用 ?page=）。
PAGE_SIZE = 20

#: 默认显示待审和冲突，已处理保留只读查阅入口。
REVIEW_STATUSES: tuple[str, ...] = ("pending", "conflict")
REVIEW_VIEWS = {
    "open": REVIEW_STATUSES,
    "pending": ("pending",),
    "conflict": ("conflict",),
    "handled": ("approved", "rejected", "reverted"),
}

#: 十个 action_type 的中文名（DDL 的闭集，页面只说人话，键仍打到页面上）。
ACTION_LABELS: dict[str, str] = {
    "create_object": "新建对象",
    "update_object": "修改对象",
    "archive_object": "归档对象",
    "add_alias": "添加别名",
    "remove_alias": "删除别名",
    "add_link": "添加关系",
    "remove_link": "删除关系",
    "add_source": "添加来源",
    "merge_chapters": "合并章节",
    "reorder_chapters": "调整章节顺序",
    "publish_classification": "发布分类",
    "retire_classification": "停用分类",
    "merge_classification": "合并分类",
    "split_classification": "拆分分类",
    "publish_field_template": "发布字段模板",
    "retire_field_template": "停用字段模板",
    "apply_reorganization": "应用知识重组",
    "revert_reorganization": "补偿撤销重组",
}
CLASSIFICATION_ACTIONS = frozenset({
    "publish_classification", "retire_classification",
    "merge_classification", "split_classification",
})
STRUCTURE_ACTIONS = frozenset({"merge_classification", "split_classification"})
TEMPLATE_ACTIONS = frozenset({"publish_field_template", "retire_field_template"})
RELATION_ACTIONS = {"add": "添加关系", "edit": "修订关系", "remove": "移除关系"}
RELATIONS = {"appears_in": "出现于", "related_to": "关联", "origin_of": "来源",
             "belongs_to": "属于", "mentions": "提及"}

#: object_type 的中文名（objects DDL 的闭集）。
OBJECT_TYPE_LABELS: dict[str, str] = {
    "member": "成员",
    "work": "作品",
    "chapter": "章节",
    "entity": "实体",
    "meme": "梗",
    "episode": "话题",
    "record": "通用记录",
}

#: review_status 的中文名。
REVIEW_STATUS_LABELS: dict[str, str] = {
    "pending": "待审",
    "conflict": "冲突",
    "approved": "已批准",
    "rejected": "已拒绝",
    "reverted": "已回滚",
}

#: 证据角色的中文名（proposal_evidence.evidence_role 默认 support）。
EVIDENCE_ROLE_LABELS: dict[str, str] = {
    "support": "支持",
    "contradict": "反驳",
    "context": "背景",
}

#: 常见字段的中文名（payload.fields / diff.changes 里的键；认不出就原样显示）。
FIELD_LABELS: dict[str, str] = {
    "title": "标题",
    "work_type": "作品类型",
    "author_object_id": "作者对象 ID",
    "overview": "概览",
    "worldview_summary": "世界观摘要",
    "content": "正文",
    "char_count": "字数",
    "chapter_summary": "章节摘要",
    "order_no": "序号",
    "work_object_id": "所属作品 ID",
    "canonical_name": "名称",
    "entity_type": "实体类型",
    "domain": "领域",
    "summary": "摘要",
    "detail": "详情",
    "term": "术语",
    "meaning": "释义",
    "usage_context": "使用场景",
    "origin_summary": "来源说明",
    "display_name": "显示名",
    "wxid": "微信号",
    "profile_summary": "画像",
    "topic_title": "话题标题",
    "transcript": "对话记录",
    "start_ts_ms": "开始时间",
    "end_ts_ms": "结束时间",
    "status": "状态",
    "template_id": "字段模板 ID",
    "template_version": "字段模板版本",
    "values": "字段值",
    "expected_heads": "各分类基线版本",
    "target_class_id": "目标分类 ID",
    "source_class_ids": "来源分类 ID",
    "source_class_id": "源分类 ID",
    "source_status": "拆分后源分类状态",
    "source_definition": "拆分后的源定义",
    "new_definitions": "新分类定义",
}

#: payload 顶层键的中文名（create/update 之外的九种动作）。
PAYLOAD_KEY_LABELS: dict[str, str] = {
    "object_type": "对象类型",
    "scope_id": "作用域",
    "alias": "别名",
    "match_mode": "匹配方式",
    "alias_id": "别名 ID",
    "dst_object_id": "目标对象 ID",
    "relation": "关系",
    "link_id": "关系 ID",
    "msg_uid": "消息 UID",
    "source_role": "来源角色",
    "chapter_ids": "章节 ID 列表",
    "target_chapter_id": "目标章节 ID",
    "orders": "新章节顺序",
    "note": "备注",
    "account_scope_id": "账号范围",
    "group_scope_id": "群范围",
    "expected_head": "预期版本",
    "restore_from_version": "恢复来源版本",
    "definition_digest": "定义摘要",
    "template_id": "字段模板 ID",
    "action": "动作",
    "operation": "结构操作",
}

#: 对象子表名（白名单常量，不来自任何输入）。用于读 update_object 的旧值。
SUBTYPE_TABLES: dict[str, str] = {
    "member": "members",
    "work": "works",
    "chapter": "chapters",
    "entity": "entities",
    "meme": "memes",
    "episode": "episodes",
    "record": "records",
}

#: 需要 base_version 的动作（与 ontology.approval.VERSIONED_ACTIONS 同口径）。
VERSIONED_ACTIONS: frozenset[str] = frozenset({"update_object", "archive_object"})


# ── 小工具（只做显示归一，不碰业务语义）───────────────────────────────────
def _display(value: Any, *, empty: str = "—", none_as: str | None = None) -> str:
    """把任意 payload/diff 值折成页面文字：None 走 none_as，复合类型折成紧凑 JSON。"""
    if value is None:
        return none_as if none_as is not None else empty
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    text = str(value)
    return text if text.strip() else empty


def _as_int(value: Any) -> int | None:
    """宽松解析整数；解析不了返回 None（页面据此降级，不抛 422）。"""
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _iso_from_ms(value: Any) -> str:
    """messages.ts_ms（epoch 毫秒）-> UTC ISO；模板用 `| ts` 转本地时间。"""
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        return ""
    try:
        return datetime.fromtimestamp(milliseconds / 1000.0, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _loads(text: Any) -> dict[str, Any]:
    """解析 payload_json / diff_json；坏 JSON 折成空 dict（页面不白屏）。"""
    if isinstance(text, dict):
        return text
    try:
        parsed = json.loads(str(text or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def action_label(action_type: Any) -> str:
    """动作类型的中文名；未知值原样返回（不隐藏异常数据）。"""
    text = str(action_type or "")
    return ACTION_LABELS.get(text, text)


def object_type_label(object_type: Any) -> str:
    """对象类型的中文名。"""
    text = str(object_type or "")
    return OBJECT_TYPE_LABELS.get(text, text)


def _field_label(name: Any) -> str:
    """字段键 -> 中文名；认不出返回空串（模板只显示键）。"""
    return FIELD_LABELS.get(str(name or ""), "")


def _conflict_line(base_version: Any, current_version: Any, note: Any = "") -> str:
    """冲突的一句话：优先用版本号算出来，算不出才退回 review_note。"""
    base = _as_int(base_version)
    current = _as_int(current_version)
    if base is not None and current is not None:
        return "版本冲突：基于 v" + str(base) + "，当前 v" + str(current)
    text = str(note or "").strip()
    return text or "版本冲突（库里读不到当前版本）"


# ── 作用域 ────────────────────────────────────────────────────────────────
#: scopes 只有 scope_type/scope_key，人类可读的名字在 groups / accounts 里。
_SCOPE_SQL = """
SELECT s.id          AS id,
       s.scope_type  AS scope_type,
       s.scope_key   AS scope_key,
       COALESCE(g.name, a.display_name, '') AS name
  FROM scopes s
  LEFT JOIN groups   g ON g.scope_id = s.id
  LEFT JOIN accounts a ON a.scope_id = s.id
 ORDER BY s.id
"""


def _scope_row_label(row: dict[str, Any]) -> str:
    """作用域展示名：群用 groups.name，账号用 display_name，Global 就叫 Global。"""
    scope_type = str(row.get("scope_type") or "")
    name = str(row.get("name") or "").strip()
    key = str(row.get("scope_key") or "").strip()
    if scope_type == "global":
        return "全局共享"
    if name:
        return name
    if key:
        return key
    return scope_type + " #" + str(row.get("id"))


def scope_map(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """scope_id -> {id, scope_type, scope_key, label}；缺表时返回空 dict。"""
    out: dict[int, dict[str, Any]] = {}
    for row in _rows(conn, _SCOPE_SQL):
        scope_id = _as_int(row.get("id"))
        if scope_id is None:
            continue
        out[scope_id] = {
            "id": scope_id,
            "scope_type": str(row.get("scope_type") or ""),
            "scope_key": str(row.get("scope_key") or ""),
            "label": _scope_row_label(row),
        }
    return out


def all_scope_ids(conn: sqlite3.Connection) -> list[int]:
    """库里全部 scope id（本机管理员口径）。显式列表交给 approval，绝不传 None。"""
    return [int(row["id"]) for row in _rows(conn, "SELECT id FROM scopes ORDER BY id")]


# ── 列表页 ────────────────────────────────────────────────────────────────
#: 目标对象的展示名：按 object_type 落在各自的子表上（列名各不相同，用 COALESCE 取一个）。
_TARGET_JOINS = """
  LEFT JOIN works    tw ON tw.object_id = p.target_object_id
  LEFT JOIN chapters tc ON tc.object_id = p.target_object_id
  LEFT JOIN entities te ON te.object_id = p.target_object_id
  LEFT JOIN memes    tm ON tm.object_id = p.target_object_id
  LEFT JOIN members  tb ON tb.object_id = p.target_object_id
  LEFT JOIN episodes tp ON tp.object_id = p.target_object_id
  LEFT JOIN records tr ON tr.object_id = p.target_object_id
"""

_TARGET_NAME_EXPR = (
    "COALESCE(tw.title, tc.title, te.canonical_name, tm.term, tb.display_name, tp.topic_title, tr.title, '')"
)

#: `create_object` 没有目标对象，object_type 只存在 payload 里；json_valid 兜住坏 JSON。
_CREATE_TYPE_EXPR = (
    "CASE WHEN json_valid(p.payload_json)"
    " THEN json_extract(p.payload_json, '$.object_type') ELSE NULL END"
)

_LIST_SQL = """
SELECT p.id                         AS id,
       p.action_type                AS action_type,
       p.target_object_id           AS target_object_id,
       p.base_version               AS base_version,
       p.review_status              AS review_status,
       p.created_at                 AS created_at,
       p.run_id                     AS run_id,
       p.review_note                AS review_note,
       substr(p.rationale, 1, 100) AS rationale_preview,
       p.idempotency_key LIKE 'relation-change:v1:%' AS managed_relation,
       CASE WHEN json_valid(p.diff_json) THEN json_extract(p.diff_json, '$.relation_change.mode') END AS relation_mode,
       CASE WHEN json_valid(p.diff_json) THEN json_array_length(p.diff_json, '$.relation_change.quotes') END AS quote_count,
       CASE WHEN json_valid(p.diff_json) THEN json_extract(p.diff_json, '$.relation_change.target.version') END AS link_version,
       link_target.version AS link_current,
       ag.state AS link_access, ra.enabled AS link_account, rg.enabled AS link_group,
       CASE WHEN json_valid(p.payload_json) THEN json_array_length(p.payload_json,'$.definition.semantic.decisions') END AS decision_count,
       CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.group_scope_id') END AS classification_group_scope_id,
       CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.target_class_id') END AS classification_class_id,
       CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.source_class_id') END AS classification_source_class_id,
       CASE WHEN json_valid(p.payload_json)
            THEN COALESCE(json_extract(p.payload_json, '$.definition.name'),
                          json_extract(p.payload_json, '$.source_definition.name')) END AS classification_name,
       sc.head_version AS class_current_version,
       CASE WHEN json_valid(p.payload_json)
            THEN json_extract(p.payload_json, '$.template_id') END AS field_template_id,
       ft.head_version AS template_current_version,
       CASE WHEN json_valid(p.payload_json)
            THEN json_extract(p.payload_json, '$.scope_id') END AS create_scope_id,
       CASE WHEN json_valid(p.payload_json) THEN substr(COALESCE(
            json_extract(p.payload_json, '$.fields.title'),
            json_extract(p.payload_json, '$.fields.display_name'),
            json_extract(p.payload_json, '$.fields.canonical_name'),
            json_extract(p.payload_json, '$.fields.term'),
            json_extract(p.payload_json, '$.fields.topic_title'),
            json_extract(p.payload_json, '$.definition.name')), 1, 150) END AS create_name,
       o.object_type                AS target_type,
       o.status                     AS target_status,
       o.version                    AS current_version,
       o.scope_id                   AS target_scope_id,
       """ + _TARGET_NAME_EXPR + """ AS target_name,
       """ + _CREATE_TYPE_EXPR + """  AS create_object_type,
       CASE WHEN json_valid(p.payload_json) AND json_type(p.payload_json, '$.fields.record_upgrade') = 'object'
            THEN 1 ELSE 0 END AS is_record_upgrade,
       CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.fields.record_upgrade.from_template_version') END AS upgrade_from_version,
       CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.fields.record_upgrade.to_template_version') END AS upgrade_to_version,
       tr.template_version AS record_template_version,
       rt.head_version AS record_template_head,
       rtv.status AS record_template_head_status,
       (SELECT COUNT(*) FROM proposal_evidence pe WHERE pe.proposal_id = p.id) AS evidence_count
  FROM proposals p
  LEFT JOIN objects o ON o.id = p.target_object_id
  LEFT JOIN semantic_classes sc ON sc.class_id = CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.target_class_id') END
  LEFT JOIN objects link_target ON link_target.scope_id=o.scope_id AND link_target.id =
       CASE WHEN json_valid(p.diff_json) THEN json_extract(p.diff_json,'$.relation_change.target.id') END
  LEFT JOIN account_groups ag ON ag.group_scope_id=o.scope_id AND ag.group_scope_id =
       CASE WHEN json_valid(p.diff_json) THEN json_extract(p.diff_json,'$.relation_change.group') END
       AND ag.account_scope_id=CASE WHEN json_valid(p.diff_json) THEN json_extract(p.diff_json,'$.relation_change.account') END
  LEFT JOIN accounts ra ON ra.scope_id=ag.account_scope_id
  LEFT JOIN groups rg ON rg.scope_id=ag.group_scope_id
  LEFT JOIN field_templates ft ON ft.template_id = CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.template_id') END
""" + _TARGET_JOINS + """
  LEFT JOIN field_templates rt ON rt.template_id = tr.template_id
  LEFT JOIN field_template_versions rtv ON rtv.template_id = tr.template_id AND rtv.version = rt.head_version
 WHERE p.review_status IN (SELECT value FROM json_each(?))
 ORDER BY CASE p.review_status WHEN 'conflict' THEN 0 ELSE 1 END,
          COALESCE(p.reviewed_at, p.created_at) DESC,
          p.id DESC
 LIMIT ? OFFSET ?
"""

_PENDING_TOTAL_SQL = "SELECT COUNT(*) FROM proposals WHERE review_status IN ('pending', 'conflict')"

_STATUS_COUNT_SQL = """
SELECT review_status AS status, COUNT(*) AS n
  FROM proposals
 GROUP BY review_status
"""

_LATEST_RUN_SQL = """
SELECT run_id, trigger, scope_id, status, created_at, finished_at, summary
  FROM curator_runs
 ORDER BY created_at DESC, run_id DESC
 LIMIT 1
"""


def _decorate_row(row: dict[str, Any]) -> dict[str, Any]:
    """列表一行：把动作/目标/冲突翻成人话，模板只负责排版。"""
    action = str(row.get("action_type") or "")
    status = str(row.get("review_status") or "")
    target_id = _as_int(row.get("target_object_id"))
    target_name = str(row.get("target_name") or "").strip()
    create_type = str(row.get("create_object_type") or "").strip()

    row["action_label"] = ACTION_LABELS.get(action, action)
    row["status_label"] = REVIEW_STATUS_LABELS.get(status, status)
    classification = action in CLASSIFICATION_ACTIONS
    if classification:
        row["target_display"] = str(row.get("create_name") or row.get("classification_name") or "未命名分类")
        if action == "merge_classification":
            row["target_hint"] = "合并分类 · 目标 #" + str(row.get("classification_class_id") or "")
        elif action == "split_classification":
            row["target_hint"] = "拆分分类 · 源 #" + str(row.get("classification_source_class_id") or "")
        else:
            row["target_hint"] = "用于回答的分类" + ((" · #" + str(row.get("classification_class_id"))) if row.get("classification_class_id") else " · 新分类")
        row["scope_id"] = _as_int(row.get("classification_group_scope_id"))
        row["conflict_line"] = ""
        current = row.get("class_current_version")
        if status == "conflict" or (status == "pending" and current is not None and action != "split_classification" and row.get("base_version") != current):
            row["conflict_line"] = _conflict_line(row.get("base_version"), current, row.get("review_note"))
        row["evidence_count"] = int(row.get("evidence_count") or 0)
        return row
    if action in TEMPLATE_ACTIONS:
        row["target_display"] = str(row.get("classification_name") or row.get("create_name") or "字段模板")
        tid = _as_int(row.get("field_template_id"))
        row["target_hint"] = "字段模板" + ((" · #" + str(tid)) if tid is not None else " · 新模板")
        row["scope_id"] = _as_int(row.get("classification_group_scope_id"))
        row["conflict_line"] = ""
        current = row.get("template_current_version")
        if status == "conflict" or (status == "pending" and current is not None and row.get("base_version") != current):
            row["conflict_line"] = _conflict_line(row.get("base_version"), current, row.get("review_note"))
        row["evidence_count"] = int(row.get("evidence_count") or 0)
        return row
    if target_id is None:
        label = "新建"
        if create_type:
            label = "新建 " + object_type_label(create_type)
        row["target_display"] = str(row.get("create_name") or "").strip() or label
        row["target_hint"] = object_type_label(create_type) if create_type else ""
    else:
        row["target_display"] = target_name or "（无标题对象）"
        row["target_hint"] = object_type_label(row.get("target_type"))
    row["evidence_count"] = int(row.get("evidence_count") or 0)
    row["conflict_line"] = ""
    row["scope_id"] = _as_int(row.get("target_scope_id") if target_id else row.get("create_scope_id"))
    is_upgrade = bool(row.get("is_record_upgrade"))
    upgrade_mismatch = False
    if is_upgrade:
        row["action_label"] = "升级记录模板"
        up_from, up_to = _as_int(row.get("upgrade_from_version")), _as_int(row.get("upgrade_to_version"))
        row["target_hint"] = "通用记录 · 模板 v" + str(up_from if up_from is not None else "?") + " → v" + str(up_to if up_to is not None else "?")
        upgrade_mismatch = (
            _as_int(row.get("record_template_version")) != up_from
            or _as_int(row.get("record_template_head")) != up_to
            or str(row.get("record_template_head_status") or "") != "active"
        )
    template_conflict = is_upgrade and (upgrade_mismatch or (status == "conflict" and "模板" in str(row.get("review_note") or "")))
    if template_conflict:
        if _as_int(row.get("record_template_version")) != _as_int(row.get("upgrade_from_version")):
            line = "记录的模板绑定已变化：提案基于 v" + str(row.get("upgrade_from_version")) + "，当前绑定 v" + str(row.get("record_template_version"))
        else:
            line = "模板版本已变化：提案目标 v" + str(row.get("upgrade_to_version")) + "，当前 head v" + str(row.get("record_template_head"))
            if str(row.get("record_template_head_status") or "") != "active":
                line += "（已停用）"
        if status == "conflict" and row.get("review_note"):
            line += "；" + str(row.get("review_note"))[:160]
        row["conflict_line"] = line
    elif status == "conflict" or (
        status == "pending" and action in VERSIONED_ACTIONS and target_id
        and row.get("base_version") != row.get("current_version")
    ):
        row["conflict_line"] = _conflict_line(
            row.get("base_version"), row.get("current_version"), row.get("review_note")
        )
    return row


def _relation_review(conn, proposal):
    """Read historical evidence only within the original, still-authorized account and group."""
    try:
        change = proposal["diff"][relation_changes.MARKER]
        scope = manifest.authorize(conn, change["account"], change["group"])
        if not relation_changes.visible_to(conn, scope, proposal):
            return None, "关系提案与当前授权不匹配"
        source, target = change["source"], change["target"]
        if source["id"] != proposal["target_object_id"]:
            return None, "关系方向与原提案不符"
        versions = dict(conn.execute(
            "SELECT id, version FROM objects WHERE scope_id=? AND id IN (?,?)",
            (scope.group_scope_id, source["id"], target["id"]),
        ))
        if len(versions) != 2:
            return None, "关系两端不在同一授权群"
        warning, impact = "", {}
        if proposal["review_status"] == "pending":
            if any(versions[head["id"]] != head["version"] for head in (source, target)):
                warning = "关系两端的知识版本已变化，请重新核对"
            else:
                try:
                    impact = relation_changes.review(conn, scope, proposal).get("impact", {})
                except relation_changes.RelationError as exc:
                    if exc.status == 403:
                        return None, "无权读取这份关系建议"
                    warning = "关系或依据已变化，请重新核对"

        def display(side):
            if not side:
                return None
            base = RELATIONS.get(side["relation"], side["relation"])
            return dict(label=side.get("predicate") or base, base=base, note=side.get("note") or "")
        return dict(
            action_label=RELATION_ACTIONS[change["mode"]], source=source, target=target, impact=impact,
            title=source["name"]+" → "+target["name"], before=display(change["before"]), after=display(change["after"]),
            quotes=[dict(q, field_label=_field_label(q["field"]),
                         name=source["name"] if q["object_id"] == source["id"] else target["name"])
                    for q in change["quotes"]],
        ), warning
    except (manifest.Problem, KeyError, ValueError, TypeError, RecursionError):
        return None, "关系提案不可用，请重新检查授权与范围"


def list_pending(
    conn: sqlite3.Connection, page: int = 1, page_size: int = PAGE_SIZE, *, view: str = "open"
) -> list[dict[str, Any]]:
    """读取一页提案。默认待处理视图优先显示已标记冲突。"""
    size = max(1, int(page_size))
    number = max(1, int(page or 1))
    statuses = REVIEW_VIEWS.get(view, REVIEW_STATUSES)
    rows = _rows(conn, _LIST_SQL, (json.dumps(statuses), size, (number - 1) * size))
    result = [_decorate_row(dict(row)) for row in rows]
    for row in result:
        if row["managed_relation"]:
            # Never expose stored endpoint names, predicate, excerpts or reasons in a list projection.
            row.update(action_label=RELATION_ACTIONS.get(row["relation_mode"], "关系变更"),
                       target_hint="知识关系", rationale_preview="")
            if not (row["link_access"] == "active" and row["link_account"] and row["link_group"] and row["link_current"]):
                row.update(target_display="关系提案不可用", target_hint="", rationale_preview="", target_name="")
                row["conflict_line"] = "关系与当前范围不符，请重新核对"
            elif row["review_status"] == "pending" and row["link_current"] != row["link_version"]:
                row["conflict_line"] = "目标知识版本已变化，请重新核对"
        elif row["decision_count"]:
            row["target_hint"] = f"语义归类 · {row['decision_count']} 条判断"
    return result


def pending_total(conn: sqlite3.Connection) -> int:
    return _count(conn, _PENDING_TOTAL_SQL) or 0


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """待审 / 冲突各多少条（缺表时全 0，页面照样能开）。"""
    counts = dict.fromkeys(REVIEW_STATUS_LABELS, 0)
    for row in _rows(conn, _STATUS_COUNT_SQL):
        key = str(row.get("status") or "")
        if key in counts:
            counts[key] = int(row.get("n") or 0)
    views = {key: sum(counts[status] for status in statuses) for key, statuses in REVIEW_VIEWS.items()}
    return {**views, "total": views["open"]}


def latest_curator_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """空态要指路：最近一次 Curator 运行是什么、什么时候、什么结果。"""
    rows = _rows(conn, _LATEST_RUN_SQL)
    if not rows:
        return None
    row = dict(rows[0])
    row["scope_id"] = _as_int(row.get("scope_id"))
    return row


def inbox(cfg: Any, page: int = 1, page_size: int = PAGE_SIZE, *, view: str = "open") -> dict[str, Any]:
    """列表页全部数据。库缺失抛 AdminDataError，由路由转成页面提示。"""
    path = db_path(cfg, "paths.world_db")
    size = max(1, int(page_size))
    with open_readonly(path) as conn:
        counts = status_counts(conn)
        view = view if view in REVIEW_VIEWS else "open"
        total = counts[view]
        pages = max(1, (total + size - 1) // size)
        number = min(max(1, int(page or 1)), pages)
        rows = list_pending(conn, page=number, page_size=size, view=view)
        scopes = scope_map(conn)
        for row in rows:
            row["scope_label"] = scopes.get(row["scope_id"], {}).get("label") or "范围未记录"
            row["selectable"] = row["review_status"] == "pending" and not row["conflict_line"]
        run = latest_curator_run(conn)
    return {
        "path": str(path),
        "rows": rows,
        "total": total,
        "counts": counts,
        "view": view,
        "page": number,
        "pages": pages,
        "page_size": size,
        "scopes": scopes,
        "latest_run": run,
    }


# ── 详情页 ────────────────────────────────────────────────────────────────
_DETAIL_SQL = """
SELECT p.id                AS id,
       p.run_id            AS run_id,
       p.action_type       AS action_type,
       p.target_object_id  AS target_object_id,
       p.base_version      AS base_version,
       p.idempotency_key   AS idempotency_key,
       p.payload_json      AS payload_json,
       p.diff_json         AS diff_json,
       p.rationale         AS rationale,
       p.review_status     AS review_status,
       p.reviewed_by       AS reviewed_by,
       p.review_note       AS review_note,
       p.created_at        AS created_at,
       p.reviewed_at       AS reviewed_at,
       o.object_type       AS target_type,
       o.status            AS target_status,
       o.version           AS current_version,
       o.scope_id          AS target_scope_id,
       """ + _TARGET_NAME_EXPR + """ AS target_name,
       """ + _CREATE_TYPE_EXPR + """  AS create_object_type
  FROM proposals p
  LEFT JOIN objects o ON o.id = p.target_object_id
""" + _TARGET_JOINS + """
 WHERE p.id = ?
"""

#: 证据一律 JOIN messages 拿时间与发言人；消息行不该被删（FK RESTRICT），LEFT JOIN 只是兜底。
_EVIDENCE_SQL = """
SELECT pe.msg_uid        AS msg_uid,
       pe.evidence_role  AS evidence_role,
       pe.excerpt        AS excerpt,
       pe.source_order   AS source_order,
       m.sender_name     AS sender_name,
       m.sender_wxid     AS sender_wxid,
       m.ts_ms           AS ts_ms,
       m.group_scope_id  AS group_scope_id
  FROM proposal_evidence pe
  LEFT JOIN messages m ON m.msg_uid = pe.msg_uid
 WHERE pe.proposal_id = ?
 ORDER BY pe.source_order, pe.msg_uid
"""

_RUN_ONE_SQL = """
SELECT run_id, trigger, scope_id, status, created_at, finished_at, summary
  FROM curator_runs
 WHERE run_id = ?
"""


def _object_fields(
    conn: sqlite3.Connection, object_id: Any, object_type: Any
) -> dict[str, Any]:
    """读对象子表的旧值（update_object 的 diff 缺失时用来算「旧值→新值」）。"""
    table = SUBTYPE_TABLES.get(str(object_type or ""))
    oid = _as_int(object_id)
    if table is None or oid is None:
        return {}
    rows = _rows(conn, "SELECT * FROM " + table + " WHERE object_id = ?", (oid,))
    return dict(rows[0]) if rows else {}


def list_evidence(
    conn: sqlite3.Connection,
    proposal_id: int,
    scopes: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """提案证据：msg_uid / 角色 / 摘要 + 那条消息的时间与发言人（JOIN messages）。"""
    scope_table = scopes or {}
    out: list[dict[str, Any]] = []
    for row in _rows(conn, _EVIDENCE_SQL, (int(proposal_id),)):
        item = dict(row)
        role = str(item.get("evidence_role") or "")
        excerpt = str(item.get("excerpt") or "")
        group_id = _as_int(item.get("group_scope_id"))
        item["role_label"] = EVIDENCE_ROLE_LABELS.get(role, role)
        item["excerpt_text"] = excerpt
        item["excerpt_length"] = len(excerpt)
        item["sent_at"] = _iso_from_ms(item.get("ts_ms"))
        item["sender_display"] = str(item.get("sender_name") or "").strip() or "（无昵称）"
        wxid = str(item.get("sender_wxid") or "").strip()
        # 真实数据里 sender_wxid 有时就是昵称：一样就不重复显示，省得页面上出现两个同名。
        item["show_wxid"] = wxid if (wxid and wxid != item["sender_display"]) else ""
        item["group_id"] = group_id
        item["group_label"] = (
            (scope_table.get(group_id) or {}).get("label") or ""
        ) if group_id is not None else ""
        item["missing"] = item.get("ts_ms") is None and not item.get("sender_name")
        out.append(item)
    return out


def _payload_view(
    action_type: str,
    payload: dict[str, Any],
    diff: dict[str, Any],
    scopes: dict[int, dict[str, Any]],
    target_fields: dict[str, Any],
    upgrade_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把 payload / diff 折成「中文表格」需要的样子（页面里不再写任何字段名判断）。"""
    upgrade_context = upgrade_context or {}
    view: dict[str, Any] = {
        "kind": "other",
        "object_type": "",
        "object_type_label": "",
        "scope_id": None,
        "scope_label": "",
        "fields": [],
        "changes": [],
        "extras": [],
        "source": "payload",
    }
    changes = diff.get("changes") if isinstance(diff.get("changes"), list) else []
    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}

    if relation_changes.MARKER in diff:
        view.update(kind="relation", source="diff")
        return view

    if action_type in CLASSIFICATION_ACTIONS:
        view["kind"] = "classification"
        definition = payload.get("definition") if isinstance(payload.get("definition"), dict) else {}
        scope_id = _as_int(payload.get("group_scope_id"))
        if scope_id is not None:
            view["scope_id"] = scope_id
            view["scope_label"] = (scopes.get(scope_id) or {}).get("label") or ""
        if action_type == "merge_classification":
            heads = payload.get("expected_heads") if isinstance(payload.get("expected_heads"), dict) else {}
            source_ids = payload.get("source_class_ids") if isinstance(payload.get("source_class_ids"), list) else []
            target_id = payload.get("target_class_id")
            view["fields"] = [
                {"key": "target", "label": "保留的目标分类", "value": "分类 #" + str(target_id) + " · 基线 v" + str(payload.get("expected_head"))},
                {"key": "sources", "label": "并入的来源分类", "value": _display(["#" + str(sid) + " · 基线 v" + str(heads.get(str(sid), heads.get(sid, "?"))) for sid in source_ids])},
                {"key": "definition", "label": "合并后的目标定义（管理员确认）", "value": _display(definition)},
                {"key": "changes", "label": "目标定义差异", "value": _display(changes) if changes else "无字段差异"},
                {"key": "status_changes", "label": "版本与状态变化", "value": _display(diff.get("status_changes") or [])},
                {"key": "lineage", "label": "将记录的血缘", "value": _display(diff.get("lineage_plan") or [])},
            ]
            return view
        if action_type == "split_classification":
            source_id = payload.get("source_class_id")
            source_def = payload.get("source_definition") if isinstance(payload.get("source_definition"), dict) else {}
            view["fields"] = [
                {"key": "source", "label": "拆分来源分类", "value": "分类 #" + str(source_id) + " · 基线 v" + str(payload.get("expected_head"))},
                {"key": "source_status", "label": "拆分后源分类状态", "value": "保持启用" if payload.get("source_status") == "active" else "停用，保留历史"},
                {"key": "source_definition", "label": "拆分后的源分类定义", "value": _display(source_def)},
                {"key": "new_definitions", "label": "拆分出的新分类定义", "value": _display(payload.get("new_definitions") or [])},
                {"key": "changes", "label": "源定义差异", "value": _display(changes) if changes else "无字段差异"},
                {"key": "lineage", "label": "将记录的血缘", "value": _display(diff.get("lineage_plan") or [])},
            ]
            return view
        view["fields"] = [
            {"key": "name", "label": "分类名称", "value": _display(definition.get("name"))},
            {"key": "definition", "label": "用途", "value": _display(definition.get("definition"))},
            {"key": "aliases", "label": "别称", "value": _display(definition.get("aliases") or [])},
            {"key": "include_when", "label": "纳入边界", "value": _display(definition.get("include_when"))},
            {"key": "exclude_when", "label": "排除边界", "value": _display(definition.get("exclude_when"))},
            {"key": "retrieval_terms", "label": "补查词", "value": _display(definition.get("retrieval_terms") or [])},
            {"key": "match", "label": "匹配条件（仅用于找候选）", "value": _display(definition.get("match") or {})},
            {"key": "positive_examples", "label": "用途正例", "value": _display(definition.get("positive_examples") or [])},
            {"key": "negative_examples", "label": "用途反例", "value": _display(definition.get("negative_examples") or [])},
        ]
        return view

    if action_type in TEMPLATE_ACTIONS:
        view["kind"] = "template"
        definition = payload.get("definition") if isinstance(payload.get("definition"), dict) else {}
        scope_id = _as_int(payload.get("group_scope_id"))
        if scope_id is not None:
            view["scope_id"] = scope_id
            view["scope_label"] = (scopes.get(scope_id) or {}).get("label") or ""
        template_id = _as_int(payload.get("template_id"))
        view["fields"] = [
            {"key": "template_id", "label": "字段模板", "value": ("#" + str(template_id)) if template_id is not None else "新模板"},
            {"key": "name", "label": "模板名称", "value": _display(definition.get("name"))},
            {"key": "description", "label": "用途说明", "value": _display(definition.get("description"))},
            {"key": "fields", "label": "字段定义（不可变版本）", "value": _display(definition.get("fields") or [])},
            {"key": "expected_head", "label": "版本基线", "value": "v" + str(payload.get("expected_head"))},
            {"key": "changes", "label": "与上一版本的差异", "value": _display(changes) if changes else "无字段差异"},
        ]
        if action_type == "retire_field_template":
            view["fields"] = [
                {"key": "template_id", "label": "字段模板", "value": "#" + str(template_id)},
                {"key": "name", "label": "模板名称", "value": _display(definition.get("name"))},
                {"key": "expected_head", "label": "当前版本", "value": "v" + str(payload.get("expected_head"))},
                {"key": "effect", "label": "停用后果", "value": "阻止新建该模板记录；历史记录继续按绑定版本可读，不删除。"},
            ]
        return view

    if action_type == "create_object":
        view["kind"] = "create"
        object_type = str(payload.get("object_type") or "")
        view["object_type"] = object_type
        view["object_type_label"] = object_type_label(object_type)
        scope_id = _as_int(payload.get("scope_id"))
        if scope_id is not None:
            view["scope_id"] = scope_id
            view["scope_label"] = (scopes.get(scope_id) or {}).get("label") or ""
        view["fields"] = [
            {"key": key, "label": _field_label(key), "value": _display(fields[key])}
            for key in sorted(fields)
        ]
        return view

    upgrade = fields.get("record_upgrade") if isinstance(fields, dict) else None
    if action_type == "update_object" and isinstance(upgrade, dict):
        # record 模板升级：沿用 update_object，但审核页显式展示模板版本与逐值差异。
        view["kind"] = "record_upgrade"
        view["object_type"] = "record"
        view["object_type_label"] = object_type_label("record")
        view["source"] = "diff"
        up_from = _as_int(upgrade.get("from_template_version"))
        up_to = _as_int(upgrade.get("to_template_version"))
        up_tid = _as_int(upgrade.get("template_id"))
        up_rid = _as_int(upgrade.get("record_id"))
        view["record_upgrade"] = {
            "record_id": up_rid, "template_id": up_tid,
            "from_template_version": up_from, "to_template_version": up_to,
            "account_scope_id": _as_int(upgrade.get("account_scope_id")),
            "group_scope_id": _as_int(upgrade.get("group_scope_id")),
        }
        view["fields"] = [
            {"key": "record", "label": "记录", "value": "#" + str(up_rid) + " · " + _display(target_fields.get("title"))},
            {"key": "template", "label": "字段模板", "value": "#" + str(up_tid) + " · v" + str(up_from) + " → v" + str(up_to)},
        ]
        out_changes = [{"field": "template_version", "label": "模板版本",
                        "old": _display(up_from), "new": _display(up_to)}]
        old_values: dict[str, Any] = {}
        new_values: dict[str, Any] = {}
        for change in changes:
            if not isinstance(change, dict):
                continue
            name = str(change.get("field"))
            if name == "record_upgrade":
                continue
            if name == "values":
                if isinstance(change.get("from"), dict):
                    old_values = change["from"]
                if isinstance(change.get("to"), dict):
                    new_values = change["to"]
                continue
            if name in ("title", "summary"):
                out_changes.append({"field": name, "label": _field_label(name) or name,
                                    "old": _display(change.get("from"), none_as="（原无）"),
                                    "new": _display(change.get("to"), none_as="（清空）")})
        target_labels = upgrade_context.get("target_labels") or {}
        source_labels = upgrade_context.get("source_labels") or {}
        ordered = list(target_labels.keys()) + [k for k in new_values if k not in target_labels] \
            + [k for k in old_values if k not in target_labels and k not in new_values]
        seen: set[str] = set()
        for name in ordered:
            if name in seen:
                continue
            seen.add(name)
            old_present, new_present = name in old_values, name in new_values
            old, new = old_values.get(name), new_values.get(name)
            if (not old_present and not new_present) or (old_present and new_present and old == new):
                continue
            label = target_labels.get(name) or source_labels.get(name) or name
            out_changes.append({"field": "values." + name, "label": label,
                                "old": _display(old if old_present else None, none_as="（原无）"),
                                "new": _display(new if new_present else None, none_as="（清空）")})
        view["changes"] = out_changes
        view["extras"] = [
            {"key": "record_id", "label": "记录", "value": "#" + str(up_rid)},
            {"key": "template_id", "label": "字段模板", "value": "#" + str(up_tid)},
            {"key": "from_template_version", "label": "原绑定版本", "value": "v" + str(up_from)},
            {"key": "to_template_version", "label": "目标有效版本", "value": "v" + str(up_to)},
            {"key": "group_scope_id", "label": "群作用域", "value": "#" + str(_as_int(upgrade.get("group_scope_id")))},
        ]
        return view


    if changes:
        view["kind"] = "update" if action_type == "update_object" else "other"
        view["source"] = "diff"
        view["changes"] = [
            {
                "field": str(change.get("field")),
                "label": _field_label(change.get("field")),
                "old": _display(change.get("from"), none_as="（原无）"),
                "new": _display(change.get("to"), none_as="（清空）"),
            }
            for change in changes
            if isinstance(change, dict)
        ]
    elif action_type == "update_object":
        view["kind"] = "update"
        view["source"] = "current"
        view["changes"] = [
            {
                "field": key,
                "label": _field_label(key),
                "old": _display(target_fields.get(key), none_as="（当前无值）"),
                "new": _display(fields.get(key), none_as="（清空）"),
            }
            for key in sorted(fields)
        ]

    extras: list[dict[str, Any]] = []
    for key in sorted(payload):
        if key in ("fields", "object_type", "scope_id"):
            continue
        value = payload[key]
        extras.append({
            "key": key,
            "label": PAYLOAD_KEY_LABELS.get(key, key),
            "value": _display(value),
        })
    view["extras"] = extras
    return view


def _target_view(row: dict[str, Any], scopes: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    """目标对象（create_object 没有目标，返回 None）。"""
    object_id = _as_int(row.get("target_object_id"))
    if object_id is None:
        return None
    scope_id = _as_int(row.get("target_scope_id"))
    object_type = str(row.get("target_type") or "")
    return {
        "object_id": object_id,
        "object_type": object_type,
        "type_label": object_type_label(object_type),
        "name": str(row.get("target_name") or "").strip(),
        "status": str(row.get("target_status") or ""),
        "version": _as_int(row.get("current_version")),
        "scope_id": scope_id,
        "scope_label": (scopes.get(scope_id) or {}).get("label") or "" if scope_id else "",
    }


def _work_session(conn, path, run_id, pid, diff, payload):
    """Link to the original activity only while this proposal belongs to that authorised workspace."""
    meta = diff.get("manual_draft_v1") or diff.get("studio_archive_v1")
    if not run_id.startswith("gov_"):
        return None
    if not isinstance(meta, dict):
        meta = diff.get("relation_change") or dict(account=payload.get("account_scope_id"), group=payload.get("group_scope_id"))
    try:
        scope = manifest.authorize(conn, meta.get("account"), meta.get("group"))
        job = workspace.Journal(path).get(workspace.binding(conn, scope), run_id)
        if not (any(d.get("proposal_id") == pid for d in job["drafts"]) or
                any(receipt.get("proposal_id") == pid for receipt in job.get("work_receipts", {}).values())):
            return None
        return dict(account=scope.account_scope_id, room=scope.group_scope_id, partial=job["status"] == "partial")
    except (manifest.Problem, sqlite3.Error, OSError, ValueError, TypeError, AttributeError, KeyError):
        # A historical export may not have a private working log. The formal review remains legible.
        return None


def _archived_parent(conn, chapter_id):
    """Display a path to the exact parent approval. Restore checks the live state again."""
    row = conn.execute(
        """SELECT parent.id,
            CASE WHEN COUNT(p.id)=1 THEN MAX(p.id) END AS proposal
        FROM chapters c JOIN objects child ON child.id=c.object_id
        JOIN objects parent ON parent.id=c.work_object_id AND parent.scope_id=child.scope_id
        LEFT JOIN proposals p ON p.target_object_id=parent.id AND p.review_status='approved'
            AND p.action_type='archive_object' AND p.base_version=parent.version-1
        WHERE child.id=? AND child.object_type='chapter' AND parent.object_type='work'
            AND parent.status='archived' GROUP BY parent.id""",
        (chapter_id,),
    ).fetchone()
    return dict(row) if row else None


def detail(cfg: Any, proposal_id: int) -> dict[str, Any] | None:
    """单条提案的全部展示数据；提案不存在返回 None（路由转 404）。"""
    path = db_path(cfg, "paths.world_db")
    pid = int(proposal_id)
    with open_readonly(path) as conn:
        conn.execute("BEGIN")
        rows = _rows(conn, _DETAIL_SQL, (pid,))
        if not rows:
            return None
        row = dict(rows[0])
        payload = _loads(row.get("payload_json"))
        diff = _loads(row.get("diff_json"))
        scopes = scope_map(conn)
        target = _target_view(row, scopes)
        action = str(row.get("action_type") or "")
        status = str(row.get("review_status") or "")
        classification_view = semantic_review = relation = None
        extra_conflict = ""
        if relation_changes.managed(dict(row, diff=diff, payload=payload)):
            relation, extra_conflict = _relation_review(conn, proposals.get(conn, pid))
            if not relation:
                return None
        class_current = None
        template_current = None
        structure_mismatch_line = ""
        upgrade_binding = None
        if action == "update_object" and isinstance(payload, dict):
            _up_fields = payload.get("fields")
            if isinstance(_up_fields, dict) and isinstance(_up_fields.get("record_upgrade"), dict):
                upgrade_binding = _up_fields["record_upgrade"]
        if action in CLASSIFICATION_ACTIONS:
            acct_arg = _as_int(payload.get("account_scope_id"))
            group_arg = _as_int(payload.get("group_scope_id"))
            operation = str(payload.get("operation") or ("merge" if action == "merge_classification" else "split" if action == "split_classification" else action))
            if action in STRUCTURE_ACTIONS:
                raw_heads = payload.get("expected_heads") if isinstance(payload.get("expected_heads"), dict) else {}
                if action == "merge_classification":
                    involved = [_as_int(payload.get("target_class_id"))] + [_as_int(x) for x in (payload.get("source_class_ids") or [])]
                else:
                    involved = [_as_int(payload.get("source_class_id"))]
                classes = []
                for cid in involved:
                    if cid is None:
                        continue
                    crow = None
                    try:
                        crow = conn.execute("SELECT head_version FROM semantic_classes WHERE class_id=? AND account_scope_id=? AND group_scope_id=?", (cid, acct_arg, group_arg)).fetchone()
                    except sqlite3.Error:
                        crow = None
                    cur = _as_int(crow[0]) if crow is not None else None
                    exp = _as_int(raw_heads.get(str(cid), raw_heads.get(cid)))
                    if exp is None and cid == (involved[0] if involved else None):
                        exp = _as_int(payload.get("expected_head"))
                    classes.append({"class_id": cid, "current_head": cur, "expected_head": exp})
                    if exp is not None and cur is not None and exp != cur and not structure_mismatch_line:
                        structure_mismatch_line = "分类 #" + str(cid) + " 版本已变化：提案基于 v" + str(exp) + "，当前 v" + str(cur)
                if classes:
                    first = classes[0]
                    class_current = first.get("current_head")
                classification_view = {
                    "operation": operation, "classes": classes,
                    "class_id": involved[0] if involved else None,
                    "account_scope_id": acct_arg, "group_scope_id": group_arg,
                    "current_head": class_current, "expected_head": _as_int(payload.get("expected_head")),
                    "definition": payload.get("definition") if isinstance(payload.get("definition"), dict) else (payload.get("source_definition") if isinstance(payload.get("source_definition"), dict) else {}),
                    "source_definition": payload.get("source_definition") if isinstance(payload.get("source_definition"), dict) else {},
                    "new_definitions": payload.get("new_definitions") if isinstance(payload.get("new_definitions"), list) else [],
                    "source_status": payload.get("source_status"),
                    "impact": payload.get("impact") if isinstance(payload.get("impact"), dict) else {},
                    "unverified": payload.get("unverified") if isinstance(payload.get("unverified"), list) else [],
                    "lineage_plan": diff.get("lineage_plan") if isinstance(diff.get("lineage_plan"), list) else [],
                    "source": payload.get("source"),
                }
            else:
                cid = _as_int(payload.get("target_class_id"))
                if cid is not None:
                    try:
                        crow = conn.execute("SELECT head_version FROM semantic_classes WHERE class_id=? AND account_scope_id=? AND group_scope_id=?", (cid, acct_arg, group_arg)).fetchone()
                        class_current = _as_int(crow[0]) if crow is not None else None
                    except sqlite3.Error:
                        class_current = None
                classification_view = {
                    "class_id": cid, "account_scope_id": acct_arg,
                    "group_scope_id": group_arg,
                    "current_head": class_current, "expected_head": _as_int(payload.get("expected_head")),
                    "restore_from_version": _as_int(payload.get("restore_from_version")),
                    "definition": payload.get("definition") if isinstance(payload.get("definition"), dict) else {},
                    "impact": payload.get("impact") if isinstance(payload.get("impact"), dict) else {},
                    "review_checks": payload.get("review_checks") if isinstance(payload.get("review_checks"), dict) else None,
                    "source": payload.get("source"),
                }
            definition = payload.get("definition")
            changes = diff.get("changes") if isinstance(diff.get("changes"), list) else []
            previous = next((item.get("from") for item in changes
                             if isinstance(item, dict) and item.get("field") == "connections"), None)
            if isinstance(definition, dict) and (definition.get("semantic") or definition.get("connections") or previous):
                try:
                    manifest.authorize(conn, payload.get("account_scope_id"), payload.get("group_scope_id"))
                    semantic_review = semantic_membership.review(conn, definition, acct_arg, group_arg)
                    for decision in semantic_review["decisions"]:
                        decision["field_label"] = _field_label(decision["field"])
                    if previous:
                        # A removed connection is absent from the proposed definition. Resolve
                        # its previous title under the same scope and exact class version.
                        old_links = semantic_membership.review(
                            conn, dict(definition, connections=previous), acct_arg, group_arg
                        )["connections"]
                        active = {link["class_id"] for link in semantic_review["connections"]}
                        semantic_review["removed"] = [link for link in old_links if link["class_id"] not in active]
                except manifest.Problem:
                    return None
                except (KeyError, TypeError, ValueError, RecursionError):
                    extra_conflict = "无法核实语义归类依据，请重新整理"
        if action in TEMPLATE_ACTIONS:
            tid = _as_int(payload.get("template_id"))
            if tid is not None:
                try:
                    trow = conn.execute("SELECT head_version FROM field_templates WHERE template_id=? AND account_scope_id=? AND group_scope_id=?", (tid, _as_int(payload.get("account_scope_id")), _as_int(payload.get("group_scope_id")))).fetchone()
                    template_current = _as_int(trow[0]) if trow is not None else None
                except sqlite3.Error:
                    template_current = None
        archive=diff.get("studio_archive_v1") if action=="archive_object" else None
        if not isinstance(archive,dict) or not isinstance(archive.get("impact"),dict):
            archive=None
        retest = recheck.approved(conn, cfg, pid) if status == "approved" or (archive and status=="reverted") else None
        parent = (
            _archived_parent(conn, target["object_id"])
            if archive and status == "approved" and target
            and target["object_type"] == "chapter" and target["status"] == "archived"
            and retest["status"] not in ("stale", "unsupported")
            else None
        )
        target_fields = _object_fields(
            conn, row.get("target_object_id"), row.get("target_type")
        )
        upgrade_conflict_line = ""
        upgrade_context: dict[str, Any] = {"target_labels": {}, "source_labels": {}}
        if upgrade_binding is not None:
            up_tid = _as_int(upgrade_binding.get("template_id"))
            up_to = _as_int(upgrade_binding.get("to_template_version"))
            up_from = _as_int(upgrade_binding.get("from_template_version"))
            up_head = None
            up_head_status = "unknown"
            try:
                trow = conn.execute("SELECT head_version FROM field_templates WHERE template_id=?", (up_tid,)).fetchone() if up_tid is not None else None
                up_head = _as_int(trow[0]) if trow is not None else None
                hrow = conn.execute("SELECT status FROM field_template_versions WHERE template_id=? AND version=?", (up_tid, up_head)).fetchone() if (up_tid is not None and up_head is not None) else None
                up_head_status = str(hrow[0]) if hrow is not None else "unknown"
                def _labels_for(version):
                    labels: dict[str, str] = {}
                    if up_tid is None or version is None:
                        return labels
                    rr = conn.execute("SELECT definition_json FROM field_template_versions WHERE template_id=? AND version=?", (up_tid, version)).fetchone()
                    if rr is not None:
                        dd = _loads(rr[0])
                        raw_fields = dd.get("fields") if isinstance(dd, dict) else None
                        if isinstance(raw_fields, list):
                            for f in raw_fields:
                                if isinstance(f, dict) and isinstance(f.get("name"), str):
                                    labels[f["name"]] = str(f.get("label") or f["name"])
                    return labels
                upgrade_context = {"target_labels": _labels_for(up_to), "source_labels": _labels_for(up_from)}
            except (sqlite3.Error, TypeError, ValueError, KeyError):
                pass
            bound_ver = _as_int(target_fields.get("template_version"))
            if bound_ver != up_from:
                upgrade_conflict_line = "记录的模板绑定已变化：提案基于 v" + str(up_from) + "，当前绑定 v" + str(bound_ver)
            elif up_head != up_to or up_head_status != "active":
                upgrade_conflict_line = "模板版本已变化：提案目标 v" + str(up_to) + "，当前 head v" + str(up_head)
                if up_head_status != "active":
                    upgrade_conflict_line += "（已停用）"
        evidence = list_evidence(conn, pid, scopes)
        if relation or semantic_review:
            group_id = target["scope_id"] if relation else group_arg
            if any(ev["group_id"] != group_id for ev in evidence):
                return None
        run = None
        run_id = str(row.get("run_id") or "").strip()
        activity = _work_session(conn, path, run_id, pid, diff, payload)
        if run_id:
            run_rows = _rows(conn, _RUN_ONE_SQL, (run_id,))
            if run_rows:
                run = dict(run_rows[0])
                run["scope_id"] = _as_int(run.get("scope_id"))
                run["scope_label"] = (
                    (scopes.get(run["scope_id"]) or {}).get("label") or ""
                ) if run["scope_id"] else ""

    base_version = _as_int(row.get("base_version"))
    current_version = _as_int(row.get("current_version"))
    marked = status == "conflict"
    if action in CLASSIFICATION_ACTIONS:
        current_version = class_current if class_current is not None else current_version
    elif action in TEMPLATE_ACTIONS:
        current_version = template_current if template_current is not None else current_version
    template_mismatch = bool(upgrade_binding is not None and upgrade_conflict_line)
    mismatch = (
        (action in VERSIONED_ACTIONS and target is not None and base_version != current_version)
        or (action in CLASSIFICATION_ACTIONS and (bool(structure_mismatch_line) or (class_current is not None and base_version != class_current)))
        or (action in TEMPLATE_ACTIONS and template_current is not None and base_version != template_current)
        or template_mismatch or bool(extra_conflict)
    )
    conflict = None
    if marked or (status == "pending" and mismatch):
        if action in CLASSIFICATION_ACTIONS:
            conflict_current = class_current if not structure_mismatch_line else next((c.get("current_head") for c in (classification_view or {}).get("classes", []) if c.get("expected_head") != c.get("current_head")), class_current)
        elif action in TEMPLATE_ACTIONS:
            conflict_current = template_current
        else:
            conflict_current = current_version
        conflict_line = extra_conflict or structure_mismatch_line or _conflict_line(base_version, conflict_current, row.get("review_note"))
        if template_mismatch:
            conflict_line = upgrade_conflict_line
            if marked and row.get("review_note"):
                conflict_line += "；" + str(row.get("review_note"))[:160]
        conflict = {
            "base_version": base_version,
            "current_version": conflict_current,
            "marked": marked,
            "note": str(row.get("review_note") or "").strip(),
            "line": conflict_line,
        }

    view = _payload_view(action, payload, diff, scopes, target_fields, upgrade_context)
    if semantic_review and semantic_review["decisions"]:
        view["fields"] = [f for f in view["fields"] if f["key"] != "match" and f["value"] not in ("[]", "—")]
    if conflict and view["source"] == "diff":
        for item in view["changes"]:
            if item["field"] in target_fields:
                item["current"] = _display(target_fields[item["field"]], none_as="（当前无值）")
    scope_id = view.get("scope_id")
    if scope_id is None and target is not None:
        scope_id = target.get("scope_id")
        view["scope_id"] = scope_id
        view["scope_label"] = target.get("scope_label") or ""

    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    name = (target or {}).get("name") or next((
        str(fields[key]) for key in ("title", "canonical_name", "display_name", "term", "topic_title")
        if fields.get(key)
    ), "") or ((classification_view or {}).get("definition") or {}).get("name", "") or (
        str((payload.get("definition") or {}).get("name", "")) if action in TEMPLATE_ACTIONS else ""
    )
    return {
        "path": str(path),
        "proposal": {
            "name": relation["title"] if relation else name,
            "id": _as_int(row.get("id")),
            "action_type": action,
            "action_label": relation["action_label"] if relation else (
                "升级记录模板" if upgrade_binding is not None else ACTION_LABELS.get(action, action)
            ),
            "review_status": status,
            "status_label": REVIEW_STATUS_LABELS.get(status, status),
            "base_version": base_version,
            "created_at": str(row.get("created_at") or ""),
            "reviewed_at": str(row.get("reviewed_at") or ""),
            "reviewed_by": str(row.get("reviewed_by") or ""),
            "review_note": str(row.get("review_note") or ""),
            "rationale": str(row.get("rationale") or ""),
            "idempotency_key": str(row.get("idempotency_key") or ""),
            "run_id": run_id,
            "pending": status == "pending",
        },
        "target": target,
        "conflict": conflict,
        "payload": view,
        "semantic_review": semantic_review,
        "relation": relation,
        "classification": classification_view,
        "manual_draft": isinstance(diff.get("manual_draft_v1"), dict),
        "archive": dict(
            impact=archive["impact"],
            parent=parent,
            restorable=bool(
                status == "approved" and target and not parent and target["status"] == "archived"
                and base_version and current_version == base_version + 1
                and retest and retest["status"] not in ("stale", "unsupported")
            ),
        ) if archive else None,
        "activity": activity,
        "trial": diff.get("trial") if isinstance(diff.get("trial"), dict) else None,
        "recheck": retest,
        "evidence": evidence,
        "run": run,
    }


__all__ = [
    "ACTION_LABELS",
    "EVIDENCE_ROLE_LABELS",
    "FIELD_LABELS",
    "OBJECT_TYPE_LABELS",
    "PAGE_SIZE",
    "PAYLOAD_KEY_LABELS",
    "REVIEW_STATUSES",
    "REVIEW_STATUS_LABELS",
    "SUBTYPE_TABLES",
    "VERSIONED_ACTIONS",
    "action_label",
    "all_scope_ids",
    "detail",
    "inbox",
    "latest_curator_run",
    "list_evidence",
    "list_pending",
    "object_type_label",
    "pending_total",
    "scope_map",
    "status_counts",
]
