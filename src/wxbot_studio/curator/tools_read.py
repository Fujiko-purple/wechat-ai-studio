"""curator.tools_read · Curator 只读工具（契约：docs/contracts/governance.md §5）。

状态：W7 实现（纯只读，一个字节都不落库）。

职责：
- 提供母文档 §13.3 的 6 个只读工具：list_chat_episodes / read_messages /
  inspect_ontology_catalog / get_object_detail / detect_long_posts / find_ontology_gaps
- TOOL_SPECS：给 Curator 主循环直接喂模型的自解释工具声明（参数名与实现逐一对齐）
- call_tool：统一入口，负责拒未知工具、拒坏参数、拒 scope 参数（§13.2 红线）

统一返回形状（契约 §5，六个工具与 call_tool 完全一致）：
- 成功：{"ok": True, "data": {...}, "truncated": bool}
- 失败：{"ok": False, "code": str, "message": str}

不做：
- 不写任何表：本模块没有 INSERT / UPDATE / DELETE，也没有事务
- 不接受任意 SQL / 任意文件路径 / 任意 Python 代码：参数只有整数、字符串、字符串数组
- 不接受模型指定 scope：scope_set 由调用方在构造时绑定（§13.2 / §13.3）；
  模型传 scope / scope_id / scope_set 一律 scope_not_allowed

失败语义（六个工具都一样，写进各自 docstring）：
- 数据/权限类失败（不存在、越界、已归档）→ 返回 {"ok": False, "code": ..., "message": ...}，不抛异常
- 参数本身非法（类型错、越界、空数组）→ 抛 ValueError；call_tool 会先转成 invalid_arguments，
  所以模型侧永远看不到异常

分页与截断（契约 §5）：
- 列表工具统一 limit（默认 20、上限 100）；请求超过上限时按上限取，并 truncated=True
- 文本工具统一 max_chars（默认 2000、上限 8000），逐条给 truncated_chars
- 计数与分页分开给：先给 count（本页条数）与 total（命中总数），再给 truncated

契约：docs/contracts/governance.md §5；母文档 §13.2 / §13.3 / §13.4；docs/contracts/scope-policy.md
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

import json

from ..ontology import repo as ontology_repo
from ..ontology.relation_changes import parse_note
from ..ontology import scope_policy as sp
from ..storage.jobs import ms_to_iso

#: 列表工具默认条数（契约 §5：默认 20）。
DEFAULT_LIMIT = 20
#: 列表工具单次上限（契约 §5：上限 100）；超过按上限取并置 truncated=True。
MAX_LIMIT = 100
#: 文本工具默认截断（字符）。
DEFAULT_MAX_CHARS = 2000
#: 文本工具单次上限（字符）；防止模型一次把整段 transcript 拉满上下文。
MAX_MAX_CHARS = 8000
#: read_messages 单次最多接受的 msg_uid 个数；超出部分进 data.dropped，不静默丢。
MAX_MSG_UIDS = 50
#: detect_long_posts 的默认「长文」门槛（字符）。
DEFAULT_MIN_LONG_CHARS = 800
#: detect_long_posts 允许的最大门槛。
MAX_MIN_LONG_CHARS = 200000
#: 对象详情里长文本字段（overview / summary / transcript 等）的截断长度。
DETAIL_TEXT_CHARS = 1000
#: 长文/来源摘录的预览长度。
PREVIEW_CHARS = 160

#: 治理缺口的四类（契约 §5：无来源 / 无别名 / 0 章作品 / 待澄清）。
GAP_CATEGORIES = ("no_sources", "no_aliases", "work_without_chapters", "needs_review")

#: 标题/名称列的兜底表达式：按 object_type 取子表里最像「名字」的那一列。
_LABEL_SQL = (
    "COALESCE(w.title, e.canonical_name, m.term, mb.display_name, rec.title, '')"
)

#: 作用域字段：模型一旦传入即 scope_not_allowed（§13.2「工具按当前 scope 绑定」）。
#: 除了契约点名的三个，顺带拦住各种 *_scope_id 变体，避免绕道。
FORBIDDEN_ARGUMENT_KEYS = frozenset({
    "scope", "scope_id", "scope_set", "scope_ids",
    "global_scope_id", "account_scope_id", "group_scope_id", "readable_scope_ids",
})


# ---------------------------------------------------------------- 返回与入参小工具


def _ok(data, *, truncated=False):
    """成功形状：data 原样回传，truncated 表示「还有更多，被 limit/max_chars 截掉了」。"""
    return {"ok": True, "data": data, "truncated": bool(truncated)}


def _err(code, message):
    """失败形状：code 是稳定字符串（可直接写进 Trace/提案的 rationale），message 给人看。"""
    return {"ok": False, "code": str(code), "message": str(message)}


def _readable_ids(scope_set):
    """取本次请求的可读作用域 id（升序去重的 list）。scope_set 必须由服务端绑定，模型无权扩张。

    scope_set 为 None / 不是 ScopeSet → ValueError（编程错误，不该出现在模型路径上）。
    返回 list 而不是 tuple：本模块内部大量 "[" + ids + "]" 拼参数，list 能少一次转换。
    """
    if scope_set is None:
        raise ValueError("scope_set 必须由调用方绑定（§13.2：模型不能指定 scope）")
    resolver = getattr(scope_set, "readable_ids", None)
    if not callable(resolver):
        raise ValueError("scope_set 必须是 ontology.scope_policy.ScopeSet")
    ids = sorted({int(value) for value in resolver()})
    if not ids:
        raise ValueError("scope_set 的可读集合为空，拒绝执行")
    return ids


def _in(ids):
    """生成 "?, ?, ?" 占位符，供 IN 子句使用（ids 由代码给出，绝不来自模型）。"""
    return "(" + ", ".join(["?"] * len(ids)) + ")"


def _clamp_limit(limit, *, default=DEFAULT_LIMIT):
    """校验并收敛 limit，返回 (实际生效值, 是否被上限截断)。

    limit 为 None → 用默认值；非整数 / bool / < 1 → ValueError；> MAX_LIMIT → 收到 MAX_LIMIT 并标记截断。
    """
    if limit is None:
        return default, False
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit 必须是整数")
    if limit < 1:
        raise ValueError("limit 必须 >= 1")
    if limit > MAX_LIMIT:
        return MAX_LIMIT, True
    return limit, False


def _clamp_max_chars(max_chars):
    """校验并收敛 max_chars，返回 (实际生效值, 是否被上限截断)。"""
    if max_chars is None:
        return DEFAULT_MAX_CHARS, False
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError("max_chars 必须是整数")
    if max_chars < 1:
        raise ValueError("max_chars 必须 >= 1")
    if max_chars > MAX_MAX_CHARS:
        return MAX_MAX_CHARS, True
    return max_chars, False


def _positive_int(value, name):
    """校验正整数标量（object_id 等）。bool 不是整数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(name + " 必须是整数")
    if value < 1:
        raise ValueError(name + " 必须 >= 1")
    return value


def _non_negative_int(value, name):
    """校验非负整数标量（offset 等）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(name + " 必须是整数")
    if value < 0:
        raise ValueError(name + " 不能为负")
    return value


def _time_window(start_ts_ms, end_ts_ms):
    """校验毫秒时间窗，返回 {"start_ts_ms", "end_ts_ms"}（None 表示不限）。

    时间口径：整数毫秒（与 messages.ts_ms / episodes.*_ts_ms 一致），不是本地时间字符串。
    """
    window = {}
    for name, value in (("start_ts_ms", start_ts_ms), ("end_ts_ms", end_ts_ms)):
        if value is None:
            window[name] = None
            continue
        window[name] = _non_negative_int(value, name)
    if (window["start_ts_ms"] is not None and window["end_ts_ms"] is not None
            and window["start_ts_ms"] > window["end_ts_ms"]):
        raise ValueError("start_ts_ms 不能大于 end_ts_ms")
    return window


def _truncate(text, max_chars):
    """把文本截到 max_chars，返回 (文本, 是否被截断)。None 视为空串。"""
    value = "" if text is None else str(text)
    if len(value) <= max_chars:
        return value, False
    return value[:max_chars], True


def _iso(ts_ms):
    """毫秒时间戳 → UTC ISO；None 原样返回（不猜、不用本地时间）。"""
    if ts_ms is None:
        return None
    return ms_to_iso(int(ts_ms))


def _json_dict(raw):
    """把库里的 JSON 文本读成 dict；坏 JSON 当空 dict（只读工具不为脏数据报错）。"""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _label_row(row):
    """把 (id, object_type, scope_id, status, label) 组装成缺口条目。"""
    return {
        "object_id": int(row["id"]),
        "object_type": str(row["object_type"]),
        "scope_id": int(row["scope_id"]),
        "status": str(row["status"]),
        "label": str(row["label"] or ""),
    }

# ---------------------------------------------------------------- ① list_chat_episodes


def list_chat_episodes(conn, *, scope_set, start_ts_ms=None, end_ts_ms=None, limit=DEFAULT_LIMIT):
    """列出当前作用域内已封口的话题段（episode），按起始时间倒序。

    参数：
    - start_ts_ms / end_ts_ms：可选的毫秒时间窗，语义是「与窗口有交集」；
      给了 start 就只要 end_ts_ms >= start 的段，给了 end 就只要 start_ts_ms <= end 的段。
    - limit：默认 20、上限 100；超过上限按 100 取并置 truncated=True。

    作用域：episode 的对象 scope 与 group_scope_id 都必须落在 scope_set 的可读集合内（§9.2-6、
    §3.5 check_readable 口径）；已归档的 episode 不返回（§9.2-8）。两道都查是刻意的：
    若库里出现 scope 与 group_scope_id 不一致的脏行，宁可查不到，也不把别的群的 transcript 交出去。

    失败时返回什么：
    - 永远返回 dict；没有 episode 不是错误，返回 data.total=0 并在 data.note 里说明「尚无 episode」
    - 参数非法（limit 类型错、时间窗倒挂）→ ValueError（call_tool 已先拦成 invalid_arguments）
    """
    ids = _readable_ids(scope_set)
    limit_value, capped = _clamp_limit(limit)
    window = _time_window(start_ts_ms, end_ts_ms)
    ph = _in(ids)

    where = ["o.scope_id IN " + ph, "e.group_scope_id IN " + ph, "o.status = ?"]
    args = list(ids) + list(ids) + [sp.ACTIVE]
    if window["start_ts_ms"] is not None:
        where.append("e.end_ts_ms >= ?")
        args.append(window["start_ts_ms"])
    if window["end_ts_ms"] is not None:
        where.append("e.start_ts_ms <= ?")
        args.append(window["end_ts_ms"])
    where_sql = " AND ".join(where)

    total = int(conn.execute(
        "SELECT COUNT(*) FROM episodes e JOIN objects o ON o.id = e.object_id WHERE " + where_sql,
        tuple(args),
    ).fetchone()[0])

    rows = conn.execute(
        "SELECT e.object_id, e.group_scope_id, e.start_ts_ms, e.end_ts_ms, e.topic_title,"
        " e.summary, length(e.transcript) AS transcript_chars,"
        " substr(e.transcript, 1, ?) AS transcript_preview, o.version, o.updated_at"
        " FROM episodes e JOIN objects o ON o.id = e.object_id"
        " WHERE " + where_sql +
        " ORDER BY e.start_ts_ms DESC, e.object_id DESC LIMIT ?",
        tuple([PREVIEW_CHARS] + args + [limit_value]),
    ).fetchall()

    episodes = []
    for row in rows:
        episodes.append({
            "object_id": int(row["object_id"]),
            "group_scope_id": int(row["group_scope_id"]),
            "start_ts_ms": int(row["start_ts_ms"]),
            "start_at": _iso(row["start_ts_ms"]),
            "end_ts_ms": int(row["end_ts_ms"]),
            "end_at": _iso(row["end_ts_ms"]),
            "topic_title": str(row["topic_title"] or ""),
            "summary": str(row["summary"] or ""),
            "transcript_chars": int(row["transcript_chars"] or 0),
            "transcript_preview": str(row["transcript_preview"] or ""),
            "version": int(row["version"]),
            "updated_at": str(row["updated_at"]),
        })

    note = ""
    if total == 0:
        note = "尚无 episode：当前作用域内没有已封口的话题段（episodes 表为空），需先跑 episode_build 任务"
    data = {
        "episodes": episodes,
        "count": len(episodes),
        "total": total,
        "limit": limit_value,
        "window": {
            "start_ts_ms": window["start_ts_ms"],
            "start_at": _iso(window["start_ts_ms"]),
            "end_ts_ms": window["end_ts_ms"],
            "end_at": _iso(window["end_ts_ms"]),
        },
        "note": note,
    }
    return _ok(data, truncated=capped or total > len(episodes))


# ---------------------------------------------------------------- ② read_messages


def _normalize_uids(msg_uids):
    """校验 msg_uids：必须是字符串数组，去重保序；空、非字符串、超长一律 ValueError。"""
    if isinstance(msg_uids, (str, bytes)) or not isinstance(msg_uids, (list, tuple)):
        raise ValueError("msg_uids 必须是字符串数组")
    out = []
    seen = set()
    for raw in msg_uids:
        if not isinstance(raw, str):
            raise ValueError("msg_uids 的每一项都必须是字符串")
        uid = raw.strip()
        if not uid:
            raise ValueError("msg_uids 里不允许空字符串")
        if len(uid) > 200:
            raise ValueError("msg_uid 长度不得超过 200 字符")
        if uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    if not out:
        raise ValueError("msg_uids 不能为空")
    return out


def read_messages(conn, *, scope_set, msg_uids, max_chars=DEFAULT_MAX_CHARS):
    """按 msg_uid 精确读取群消息原文，返回顺序与入参一致。

    参数：
    - msg_uids：字符串数组，去重后最多 50 个；超出的部分进 data.dropped（reason=over_limit），
      并置 truncated=True——不静默丢。
    - max_chars：逐条截断长度，默认 2000、上限 8000；每条给 char_count（原始长度）与 truncated_chars。

    作用域：messages.group_scope_id 必须在 scope_set 的可读集合内。不可见的 uid **逐条列出**在
    data.missing 里（reason=scope_not_visible），库里没有的列 reason=not_found；两者都不静默跳过。

    不返回 raw_payload（原始报文可能极大且是外部不可信数据，模型不需要）。

    失败时返回什么：
    - 永远返回 dict；读不到任何消息也是成功（data.messages 为空 + missing 非空）
    - 参数非法（msg_uids 不是数组/为空、max_chars 类型错）→ ValueError
    """
    ids = _readable_ids(scope_set)
    readable = frozenset(ids)
    uids = _normalize_uids(msg_uids)
    max_chars_value, chars_capped = _clamp_max_chars(max_chars)

    dropped_uids = uids[MAX_MSG_UIDS:]
    wanted = uids[:MAX_MSG_UIDS]

    rows = conn.execute(
        "SELECT msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, content,"
        " quote_uid, ts_ms, media_meta_json, source_local_id"
        " FROM messages WHERE msg_uid IN " + _in(wanted),
        tuple(wanted),
    ).fetchall()
    by_uid = {str(row["msg_uid"]): row for row in rows}

    messages = []
    missing = []
    any_truncated = False
    for uid in wanted:
        row = by_uid.get(uid)
        if row is None:
            missing.append({"msg_uid": uid, "reason": "not_found"})
            continue
        group_scope_id = int(row["group_scope_id"])
        if group_scope_id not in readable:
            missing.append({
                "msg_uid": uid,
                "reason": "scope_not_visible",
                "message": "该消息属于本次请求不可见的作用域（§13.2：工具按当前 scope 绑定）",
            })
            continue
        content, cut = _truncate(row["content"], max_chars_value)
        any_truncated = any_truncated or cut
        media_meta = _json_dict(row["media_meta_json"])
        messages.append({
            "msg_uid": uid,
            "group_scope_id": group_scope_id,
            "sender_wxid": str(row["sender_wxid"] or ""),
            "sender_name": str(row["sender_name"] or ""),
            "msg_type": str(row["msg_type"] or ""),
            "ts_ms": int(row["ts_ms"]),
            "ts_at": _iso(row["ts_ms"]),
            "char_count": len(str(row["content"] or "")),
            "content": content,
            "truncated_chars": bool(cut),
            "quote_uid": str(row["quote_uid"] or ""),
            "source_local_id": str(row["source_local_id"] or ""),
            "has_media": bool(media_meta),
        })

    data = {
        "messages": messages,
        "count": len(messages),
        "missing": missing,
        "missing_count": len(missing),
        "dropped": [{"msg_uid": uid, "reason": "over_limit"} for uid in dropped_uids],
        "max_chars": max_chars_value,
        "max_chars_capped": bool(chars_capped),
        "truncated_chars": bool(any_truncated),
        "max_msg_uids": MAX_MSG_UIDS,
    }
    return _ok(data, truncated=bool(dropped_uids))


# ---------------------------------------------------------------- ③ inspect_ontology_catalog


def _covered_objects(conn, table, column, ids):
    """统计「本作用域内 active 对象里，有多少个在 table.column 上有行」。

    table/column 由本模块的常量写死（object_sources.object_id / aliases.target_object_id），
    绝不来自模型输入，所以不存在 SQL 注入面。
    """
    sql = ("SELECT COUNT(DISTINCT x." + column + ") FROM " + table + " x"
           " JOIN objects o ON o.id = x." + column +
           " WHERE o.scope_id IN " + _in(ids) + " AND o.status = ?")
    return int(conn.execute(sql, tuple(ids) + (sp.ACTIVE,)).fetchone()[0])


def _proposal_scope_id(row, target_scopes):
    """一条提案「落在哪个 scope」：有目标对象看对象，create_object 看 payload.scope_id。

    解析不出来返回 None（调用方一律视为不可见——宁可少列一条，也不越界展示）。
    """
    target_id = row["target_object_id"]
    if target_id is not None:
        return target_scopes.get(int(target_id))
    payload = _json_dict(row["payload_json"])
    scope_id = payload.get("scope_id")
    if isinstance(scope_id, bool) or not isinstance(scope_id, int):
        return None
    return int(scope_id)


def inspect_ontology_catalog(conn, *, scope_set, limit=DEFAULT_LIMIT):
    """本体目录概览：各类型计数 + 别名/来源覆盖率 + 群消息量 + 最近提案。

    用途：Curator 动手整理前的「先看全貌」——哪些类型已有多少对象、证据覆盖率多差、
    最近的提案排队情况，避免重复造对象或重复提同样的提案。

    参数：
    - limit：最近提案条目数，默认 20、上限 100（计数类字段不受 limit 影响）。

    作用域：对象/别名/来源/章节/关系/消息/episode 全部按 scope_set 过滤；已归档对象不进计数
    （§9.2-8：归档对象不参与普通检索）。提案按目标对象的 scope 过滤，create_object 提案按其
    payload.scope_id 过滤；解析不出 scope 的提案不展示。proposals.review_status 的计数是**全库口径**
    （表里没有 scope 列），data.proposals.note 里写明，只作排队压力参考。

    性能：默认 limit 下在真实库（1,096 对象 / 91,019 消息）单次调用 < 50ms，
    测试 tests/curator/test_tools_read.py 用同规模临时库断言。

    失败时返回什么：
    - 永远返回 dict；空库也返回全 0 计数（不是错误）
    - 参数非法（limit 类型错）→ ValueError
    """
    ids = _readable_ids(scope_set)
    readable = frozenset(ids)
    limit_value, limit_capped = _clamp_limit(limit)
    ph = _in(ids)

    # 1) 各类型计数（含归档拆分：治理时要知道「有多少只是被归档了」）。
    by_type = {}
    for name in ontology_repo.OBJECT_TYPES:
        by_type[name] = {"active": 0, "archived": 0, "total": 0}
    active_total = 0
    archived_total = 0
    rows = conn.execute(
        "SELECT object_type, status, COUNT(*) AS n FROM objects"
        " WHERE scope_id IN " + ph + " GROUP BY object_type, status",
        tuple(ids),
    ).fetchall()
    for row in rows:
        object_type = str(row["object_type"])
        status = str(row["status"])
        count = int(row["n"])
        bucket = by_type.setdefault(object_type, {"active": 0, "archived": 0, "total": 0})
        bucket[status] = bucket.get(status, 0) + count
        bucket["total"] += count
        if status == sp.ACTIVE:
            active_total += count
        else:
            archived_total += count

    # 2) 覆盖率：active 对象里有多少条有来源、有别名（没有来源 = 无法追溯证据）。
    with_source = _covered_objects(conn, "object_sources", "object_id", ids)
    with_alias = _covered_objects(conn, "aliases", "target_object_id", ids)

    def _rate(part, whole):
        return round(float(part) / float(whole), 4) if whole else 0.0

    # 3) 子表总量（只统计可见作用域内 active 对象的行）。
    alias_total = int(conn.execute(
        "SELECT COUNT(*) FROM aliases a JOIN objects o ON o.id = a.target_object_id"
        " WHERE o.scope_id IN " + ph + " AND o.status = ?", tuple(ids) + (sp.ACTIVE,),
    ).fetchone()[0])
    source_total = int(conn.execute(
        "SELECT COUNT(*) FROM object_sources s JOIN objects o ON o.id = s.object_id"
        " WHERE o.scope_id IN " + ph + " AND o.status = ?", tuple(ids) + (sp.ACTIVE,),
    ).fetchone()[0])
    chapter_total = int(conn.execute(
        "SELECT COUNT(*) FROM chapters c JOIN objects o ON o.id = c.object_id"
        " WHERE o.scope_id IN " + ph + " AND o.status = ?", tuple(ids) + (sp.ACTIVE,),
    ).fetchone()[0])
    link_total = int(conn.execute(
        "SELECT COUNT(*) FROM links l"
        " JOIN objects s ON s.id = l.src_object_id JOIN objects d ON d.id = l.dst_object_id"
        " WHERE s.scope_id IN " + ph + " AND d.scope_id IN " + ph,
        tuple(ids) + tuple(ids),
    ).fetchone()[0])

    # 4) episode 与消息量（模型据此决定要不要读原文）。
    episode_total = int(conn.execute(
        "SELECT COUNT(*) FROM episodes e JOIN objects o ON o.id = e.object_id"
        " WHERE o.scope_id IN " + ph + " AND e.group_scope_id IN " + ph + " AND o.status = ?",
        tuple(ids) + tuple(ids) + (sp.ACTIVE,),
    ).fetchone()[0])
    message_counts = {}
    for row in conn.execute(
        "SELECT group_scope_id, COUNT(*) AS n FROM messages WHERE group_scope_id IN " + ph +
        " GROUP BY group_scope_id",
        tuple(ids),
    ).fetchall():
        message_counts[int(row["group_scope_id"])] = int(row["n"])
    groups = []
    for row in conn.execute(
        "SELECT scope_id, wx_group_id, name, enabled FROM groups WHERE scope_id IN " + ph +
        " ORDER BY scope_id",
        tuple(ids),
    ).fetchall():
        scope_id = int(row["scope_id"])
        groups.append({
            "group_scope_id": scope_id,
            "wx_group_id": str(row["wx_group_id"]),
            "name": str(row["name"] or ""),
            "enabled": bool(row["enabled"]),
            "message_count": message_counts.get(scope_id, 0),
        })

    # 5) 最近提案：先按 id 倒序取一个窗口，再按 scope 过滤（proposals 本身没有 scope 列）。
    proposal_window = min(limit_value * 4, 200)
    proposal_rows = conn.execute(
        "SELECT id, action_type, review_status, target_object_id, base_version, created_at,"
        " reviewed_at, substr(rationale, 1, ?) AS rationale, payload_json"
        " FROM proposals ORDER BY id DESC LIMIT ?",
        (PREVIEW_CHARS, proposal_window),
    ).fetchall()
    target_ids = [int(row["target_object_id"]) for row in proposal_rows if row["target_object_id"] is not None]
    target_scopes = {}
    if target_ids:
        for row in conn.execute(
            "SELECT id, scope_id FROM objects WHERE id IN " + _in(target_ids), tuple(target_ids)
        ).fetchall():
            target_scopes[int(row["id"])] = int(row["scope_id"])

    recent_proposals = []
    for row in proposal_rows:
        scope_id = _proposal_scope_id(row, target_scopes)
        if scope_id is None or scope_id not in readable:
            continue
        recent_proposals.append({
            "proposal_id": int(row["id"]),
            "action_type": str(row["action_type"]),
            "review_status": str(row["review_status"]),
            "target_object_id": None if row["target_object_id"] is None else int(row["target_object_id"]),
            "base_version": None if row["base_version"] is None else int(row["base_version"]),
            "scope_id": scope_id,
            "rationale": str(row["rationale"] or ""),
            "created_at": str(row["created_at"]),
            "reviewed_at": None if row["reviewed_at"] is None else str(row["reviewed_at"]),
        })
        if len(recent_proposals) >= limit_value:
            break
    proposals_truncated = len(recent_proposals) >= limit_value and len(proposal_rows) >= proposal_window

    status_counts = {}
    for row in conn.execute(
        "SELECT review_status, COUNT(*) AS n FROM proposals GROUP BY review_status"
    ).fetchall():
        status_counts[str(row["review_status"])] = int(row["n"])

    data = {
        "readable_scope_ids": list(ids),
        "objects": {
            "total": active_total + archived_total,
            "active": active_total,
            "archived": archived_total,
            "by_type": by_type,
        },
        "coverage": {
            "active_objects": active_total,
            "with_source": with_source,
            "without_source": max(0, active_total - with_source),
            "source_rate": _rate(with_source, active_total),
            "with_alias": with_alias,
            "without_alias": max(0, active_total - with_alias),
            "alias_rate": _rate(with_alias, active_total),
        },
        "rows": {
            "aliases": alias_total,
            "object_sources": source_total,
            "chapters": chapter_total,
            "links": link_total,
            "episodes": episode_total,
        },
        "groups": groups,
        "messages": {
            "total": sum(message_counts.values()),
            "by_group_scope_id": {str(key): value for key, value in sorted(message_counts.items())},
        },
        "proposals": {
            "recent": recent_proposals,
            "count": len(recent_proposals),
            "status_counts_global": status_counts,
            "note": "status_counts_global 是全库口径（proposals 无 scope 列），仅作排队压力参考；recent 只列本作用域可见的提案",
        },
        "limits": {"limit": limit_value, "max_limit": MAX_LIMIT},
    }
    return _ok(data, truncated=limit_capped or proposals_truncated)


# ---------------------------------------------------------------- ④ get_object_detail

#: 对象详情里需要按 DETAIL_TEXT_CHARS 截断的长文本字段（子表列名）。
DETAIL_TEXT_FIELDS = frozenset({
    "overview", "worldview_summary", "summary", "detail", "meaning", "usage_context",
    "origin_summary", "profile_summary", "chapter_summary", "content", "transcript",
    "group_profile_summary", "recent_status", "group_nickname", "note",
})

#: 对象详情里每个子列表（别名/来源/关系/章节/群成员）最多返回多少条。
DETAIL_LIST_LIMIT = 20


def _labels_for(conn, object_ids, readable_ids):
    """批量取对象的「名字」与类型（用于关系两端），只取可读作用域内的行。"""
    if not object_ids:
        return {}
    sql = ("SELECT o.id, o.object_type, " + _LABEL_SQL + " AS label"
           " FROM objects o"
           " LEFT JOIN works w ON w.object_id = o.id"
           " LEFT JOIN entities e ON e.object_id = o.id"
           " LEFT JOIN memes m ON m.object_id = o.id"
           " LEFT JOIN members mb ON mb.object_id = o.id"
           " LEFT JOIN records rec ON rec.object_id = o.id"
           " WHERE o.id IN " + _in(object_ids) + " AND o.scope_id IN " + _in(readable_ids))
    rows = conn.execute(sql, tuple(object_ids) + tuple(readable_ids)).fetchall()
    return {
        int(row["id"]): {"object_type": str(row["object_type"]), "label": str(row["label"] or "")}
        for row in rows
    }


def get_object_detail(conn, *, scope_set, object_id):
    """读一个对象的完整档案：对象 + 子表字段 + 来源 + 别名 + 关系 + 版本。

    参数：
    - object_id：正整数。

    作用域：走 ontology.repo.get_object，也就是 scope_policy.check_readable 的同一套判定
    （scope 不在可读集合内 → scope_denied；已归档 → object_archived）。子表关联行同样过滤：
    别名按自身 scope、来源按消息的 group_scope_id、关系按两端对象 scope、章节按对象 scope、
    群成员资料按 group_scope_id。任何一条越界的关联都不会出现在结果里。

    返回要点：object（身份 + version）、fields（子表业务字段，长文本按 DETAIL_TEXT_CHARS 截断）、
    aliases / sources / links（各带 total 与最多 DETAIL_LIST_LIMIT 条 items，被截断时 truncated=True）、
    related（work→章节、chapter→所属作品、member→群内资料、episode→时间窗）。

    失败时返回什么：
    - 对象不存在 → {"ok": False, "code": "not_found", "message": ...}
    - 越界 → {"ok": False, "code": "scope_denied", "message": ...}
    - 已归档 → {"ok": False, "code": "object_archived", "message": ...}
    - object_id 类型错（非整数 / bool / < 1）→ ValueError
    """
    ids = _readable_ids(scope_set)
    oid = _positive_int(object_id, "object_id")

    try:
        obj = ontology_repo.get_object(conn, oid, scope_set=scope_set)
    except ontology_repo.ScopeDenied as exc:
        code = "scope_denied" if exc.code == "scope_not_visible" else exc.code
        return _err(code, exc.message + "（object_id=" + str(oid) + "）")
    except ontology_repo.RepositoryError as exc:
        return _err(exc.code, exc.message)
    if obj is None:
        return _err("not_found", "对象不存在：object_id=" + str(oid))

    base_keys = ("id", "object_type", "scope_id", "status", "version", "created_at", "updated_at")
    object_row = {key: obj.get(key) for key in base_keys}
    object_row["id"] = int(object_row["id"])
    object_row["scope_id"] = int(object_row["scope_id"])
    object_row["version"] = int(object_row["version"])

    fields = {}
    truncated_chars = False
    for key, value in obj.items():
        if key in base_keys or key == "object_id":
            continue
        if key in DETAIL_TEXT_FIELDS and isinstance(value, str):
            value, cut = _truncate(value, DETAIL_TEXT_CHARS)
            truncated_chars = truncated_chars or cut
        fields[key] = value

    # 别名：别名自身 scope 必须在可读集合内（check_alias 的可见侧）。
    alias_total = int(conn.execute(
        "SELECT COUNT(*) FROM aliases WHERE target_object_id = ? AND scope_id IN " + _in(ids),
        tuple([oid] + ids),
    ).fetchone()[0])
    alias_rows = conn.execute(
        "SELECT id, alias, scope_id, match_mode, version, created_at FROM aliases"
        " WHERE target_object_id = ? AND scope_id IN " + _in(ids) +
        " ORDER BY id LIMIT ?",
        tuple([oid] + ids + [DETAIL_LIST_LIMIT]),
    ).fetchall()
    aliases = [
        {"alias_id": int(row["id"]), "alias": str(row["alias"]), "scope_id": int(row["scope_id"]),
         "match_mode": str(row["match_mode"]), "version": int(row["version"]),
         "created_at": str(row["created_at"])}
        for row in alias_rows
    ]

    # 来源：只列消息在可读群作用域内的来源（check_source 的可见侧）。
    source_total = int(conn.execute(
        "SELECT COUNT(*) FROM object_sources s JOIN messages m ON m.msg_uid = s.msg_uid"
        " WHERE s.object_id = ? AND m.group_scope_id IN " + _in(ids),
        tuple([oid] + ids),
    ).fetchone()[0])
    source_rows = conn.execute(
        "SELECT s.msg_uid, s.source_role, s.source_order, s.sharing_approved,"
        " m.group_scope_id, m.sender_name, m.ts_ms, length(m.content) AS char_count,"
        " substr(m.content, 1, ?) AS excerpt"
        " FROM object_sources s JOIN messages m ON m.msg_uid = s.msg_uid"
        " WHERE s.object_id = ? AND m.group_scope_id IN " + _in(ids) +
        " ORDER BY s.source_role, s.source_order, s.msg_uid LIMIT ?",
        tuple([PREVIEW_CHARS, oid] + ids + [DETAIL_LIST_LIMIT]),
    ).fetchall()
    sources = [
        {"msg_uid": str(row["msg_uid"]), "source_role": str(row["source_role"]),
         "source_order": int(row["source_order"]), "sharing_approved": bool(row["sharing_approved"]),
         "group_scope_id": int(row["group_scope_id"]), "sender_name": str(row["sender_name"] or ""),
         "ts_ms": int(row["ts_ms"]), "ts_at": _iso(row["ts_ms"]),
         "char_count": int(row["char_count"] or 0), "excerpt": message_view(row["excerpt"]).text}
        for row in source_rows
    ]

    # 关系：两端对象都必须在可读集合内（check_link 的可见侧）。
    link_total = int(conn.execute(
        "SELECT COUNT(*) FROM links l"
        " JOIN objects s ON s.id = l.src_object_id JOIN objects d ON d.id = l.dst_object_id"
        " WHERE (l.src_object_id = ? OR l.dst_object_id = ?)"
        " AND s.scope_id IN " + _in(ids) + " AND d.scope_id IN " + _in(ids),
        tuple([oid, oid] + ids + ids),
    ).fetchone()[0])
    link_rows = conn.execute(
        "SELECT l.id, l.src_object_id, l.dst_object_id, l.relation, l.note, l.confidence, l.created_at"
        " FROM links l"
        " JOIN objects s ON s.id = l.src_object_id JOIN objects d ON d.id = l.dst_object_id"
        " WHERE (l.src_object_id = ? OR l.dst_object_id = ?)"
        " AND s.scope_id IN " + _in(ids) + " AND d.scope_id IN " + _in(ids) +
        " ORDER BY l.id LIMIT ?",
        tuple([oid, oid] + ids + ids + [DETAIL_LIST_LIMIT]),
    ).fetchall()
    counterpart_ids = sorted({
        int(row["dst_object_id"]) if int(row["src_object_id"]) == oid else int(row["src_object_id"])
        for row in link_rows
    })
    counterpart_labels = _labels_for(conn, counterpart_ids, ids)
    links = []
    for row in link_rows:
        src_id = int(row["src_object_id"])
        dst_id = int(row["dst_object_id"])
        other_id = dst_id if src_id == oid else src_id
        info = counterpart_labels.get(other_id, {})
        decoded = parse_note(row["note"])
        note, note_cut = _truncate(decoded["note"], PREVIEW_CHARS)
        truncated_chars = truncated_chars or note_cut
        links.append({
            "link_id": int(row["id"]),
            "direction": "out" if src_id == oid else "in",
            "relation": str(row["relation"]),
            "src_object_id": src_id,
            "dst_object_id": dst_id,
            "other_object_id": other_id,
            "other_object_type": info.get("object_type"),
            "other_label": info.get("label", ""),
            "note": note,
            **({"predicate": decoded["predicate"]} if decoded["predicate"] else {}),
            "confidence": float(row["confidence"]),
            "created_at": str(row["created_at"]),
        })

    related = {}
    object_type = str(object_row["object_type"])
    if object_type == "work":
        chapter_total = int(conn.execute(
            "SELECT COUNT(*) FROM chapters c JOIN objects o ON o.id = c.object_id"
            " WHERE c.work_object_id = ? AND o.scope_id IN " + _in(ids),
            tuple([oid] + ids),
        ).fetchone()[0])
        chapter_rows = conn.execute(
            "SELECT c.object_id, c.order_no, c.title, c.char_count, o.status, o.version"
            " FROM chapters c JOIN objects o ON o.id = c.object_id"
            " WHERE c.work_object_id = ? AND o.scope_id IN " + _in(ids) +
            " ORDER BY c.order_no, c.object_id LIMIT ?",
            tuple([oid] + ids + [DETAIL_LIST_LIMIT]),
        ).fetchall()
        related["chapters"] = {
            "total": chapter_total,
            "items": [
                {"object_id": int(row["object_id"]), "order_no": float(row["order_no"]),
                 "title": _truncate(row["title"], PREVIEW_CHARS)[0],
                 "char_count": int(row["char_count"] or 0), "status": str(row["status"]),
                 "version": int(row["version"])}
                for row in chapter_rows
            ],
            "truncated": chapter_total > len(chapter_rows),
        }
    elif object_type == "chapter":
        work_id = fields.get("work_object_id")
        related["work"] = None
        if work_id is not None:
            work_row = conn.execute(
                "SELECT w.object_id, w.title, o.status, o.version FROM works w"
                " JOIN objects o ON o.id = w.object_id"
                " WHERE w.object_id = ? AND o.scope_id IN " + _in(ids),
                tuple([int(work_id)] + ids),
            ).fetchone()
            if work_row is not None:
                related["work"] = {
                    "object_id": int(work_row["object_id"]),
                    "title": _truncate(work_row["title"], PREVIEW_CHARS)[0],
                    "status": str(work_row["status"]),
                    "version": int(work_row["version"]),
                }
    elif object_type == "member":
        member_total = int(conn.execute(
            "SELECT COUNT(*) FROM group_members WHERE member_object_id = ? AND group_scope_id IN " + _in(ids),
            tuple([oid] + ids),
        ).fetchone()[0])
        member_rows = conn.execute(
            "SELECT group_scope_id, group_nickname, recent_status, active, version, updated_at"
            " FROM group_members WHERE member_object_id = ? AND group_scope_id IN " + _in(ids) +
            " ORDER BY group_scope_id LIMIT ?",
            tuple([oid] + ids + [DETAIL_LIST_LIMIT]),
        ).fetchall()
        related["group_members"] = {
            "total": member_total,
            "items": [
                {"group_scope_id": int(row["group_scope_id"]),
                 "group_nickname": _truncate(row["group_nickname"], PREVIEW_CHARS)[0],
                 "recent_status": _truncate(row["recent_status"], PREVIEW_CHARS)[0],
                 "active": bool(row["active"]), "version": int(row["version"]),
                 "updated_at": str(row["updated_at"])}
                for row in member_rows
            ],
            "truncated": member_total > len(member_rows),
        }
    elif object_type == "episode":
        related["window"] = {
            "start_ts_ms": fields.get("start_ts_ms"),
            "start_at": _iso(fields.get("start_ts_ms")),
            "end_ts_ms": fields.get("end_ts_ms"),
            "end_at": _iso(fields.get("end_ts_ms")),
            "group_scope_id": fields.get("group_scope_id"),
        }

    def _list_truncated(section):
        return bool(section.get("truncated")) if isinstance(section, dict) else False

    truncated = (
        alias_total > len(aliases)
        or source_total > len(sources)
        or link_total > len(links)
        or _list_truncated(related.get("chapters"))
        or _list_truncated(related.get("group_members"))
    )

    data = {
        "object": object_row,
        "fields": fields,
        "aliases": {"total": alias_total, "items": aliases, "truncated": alias_total > len(aliases)},
        "sources": {"total": source_total, "items": sources, "truncated": source_total > len(sources)},
        "links": {"total": link_total, "items": links, "truncated": link_total > len(links)},
        "related": related,
        "truncated_chars": bool(truncated_chars),
        "limits": {"list_limit": DETAIL_LIST_LIMIT, "detail_text_chars": DETAIL_TEXT_CHARS},
    }
    return _ok(data, truncated=truncated)


# ---------------------------------------------------------------- ⑤ detect_long_posts


def detect_long_posts(conn, *, scope_set, start_ts_ms=None, end_ts_ms=None,
                      min_chars=DEFAULT_MIN_LONG_CHARS, limit=DEFAULT_LIMIT):
    """在时间范围内找出「疑似该拆成作品/章节」的长消息，按字符数降序。

    参数：
    - start_ts_ms / end_ts_ms：可选的毫秒时间窗（左闭右闭，都含端点）；
    - min_chars：长文门槛，默认 800、上限 200000；
    - limit：默认 20、上限 100；超限按上限取并置 truncated=True。

    作用域：只看 messages.group_scope_id 在 scope_set 可读集合内的消息，别的群一条都不读。

    不返回完整正文，只返回前 PREVIEW_CHARS 字预览 + char_count；要原文请用 read_messages 按 msg_uid 取。

    成本：length(content) 没有索引，且「按字符数降序」必须把命中集合全部算一遍长度，
    所以真实库（9 万条）上一次调用约 85–140ms（按时间窗大小浮动）。为了不做第二次扫描，
    本工具**不做全量计数**，只用 limit+1 判断是否还有更多（truncated=True 即还有）。

    失败时返回什么：
    - 永远返回 dict；没有长消息返回空列表（不是错误）
    - 参数非法（min_chars/limit 类型错、时间窗倒挂）→ ValueError
    """
    ids = _readable_ids(scope_set)
    limit_value, limit_capped = _clamp_limit(limit)
    window = _time_window(start_ts_ms, end_ts_ms)
    if isinstance(min_chars, bool) or not isinstance(min_chars, int):
        raise ValueError("min_chars 必须是整数")
    if min_chars < 1:
        raise ValueError("min_chars 必须 >= 1")
    if min_chars > MAX_MIN_LONG_CHARS:
        raise ValueError("min_chars 不得超过 " + str(MAX_MIN_LONG_CHARS))

    where = ["group_scope_id IN " + _in(ids), "length(content) >= ?"]
    args = list(ids) + [int(min_chars)]
    if window["start_ts_ms"] is not None:
        where.append("ts_ms >= ?")
        args.append(window["start_ts_ms"])
    if window["end_ts_ms"] is not None:
        where.append("ts_ms <= ?")
        args.append(window["end_ts_ms"])

    rows = conn.execute(
        "SELECT msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, ts_ms,"
        " length(content) AS char_count, substr(content, 1, ?) AS preview"
        " FROM messages WHERE " + " AND ".join(where) +
        " ORDER BY char_count DESC, ts_ms DESC LIMIT ?",
        tuple([PREVIEW_CHARS] + args + [limit_value + 1]),
    ).fetchall()

    more = len(rows) > limit_value
    rows = rows[:limit_value]
    posts = [
        {"msg_uid": str(row["msg_uid"]), "group_scope_id": int(row["group_scope_id"]),
         "sender_wxid": str(row["sender_wxid"] or ""), "sender_name": str(row["sender_name"] or ""),
         "msg_type": str(row["msg_type"] or ""), "ts_ms": int(row["ts_ms"]),
         "ts_at": _iso(row["ts_ms"]), "char_count": int(row["char_count"] or 0),
         "preview": str(row["preview"] or "")}
        for row in rows
    ]

    data = {
        "posts": posts,
        "count": len(posts),
        "limit": limit_value,
        "min_chars": int(min_chars),
        "window": {
            "start_ts_ms": window["start_ts_ms"],
            "start_at": _iso(window["start_ts_ms"]),
            "end_ts_ms": window["end_ts_ms"],
            "end_at": _iso(window["end_ts_ms"]),
        },
        "count_exact": None,
        "note": "按字符数降序只取前 limit 条；truncated=True 表示还有更多命中。"
                "全量计数需要再扫一遍 content（无长度索引），故 count_exact 恒为 None：需要更全的清单请缩小时间窗或调大 limit。",
    }
    return _ok(data, truncated=more or limit_capped)


# ---------------------------------------------------------------- ⑥ find_ontology_gaps


def _status_counts(rows):
    """把 "SELECT status, COUNT(*)" 的两行折成 (active, archived)。"""
    active = archived = 0
    for row in rows:
        if str(row["status"]) == sp.ACTIVE:
            active = int(row["n"])
        else:
            archived = int(row["n"])
    return active, archived


def _gap_section(active, archived, items, offset):
    """组装一个缺口类别的统一小节（计数 + 本页条目 + 下一页偏移）。

    count 是 active 口径（可被提案修改的对象数），archived_excluded 单独给，
    total_all_status = count + archived_excluded，便于和真实库对账（如 116 部 0 章作品 = 112 + 4）。
    """
    # 注意：判断「还有没有下一页」要看 offset + 本页条数，而不是直接比 count ——
    # 翻到最后一页时 count 仍然大于本页条数，但那不是「还有更多」。
    more = int(offset) + len(items) < int(active)
    return {
        "count": int(active),
        "archived_excluded": int(archived),
        "total_all_status": int(active) + int(archived),
        "items": items,
        "truncated": more,
        "next_offset": (int(offset) + len(items)) if more else None,
    }


def find_ontology_gaps(conn, *, scope_set, limit=DEFAULT_LIMIT, offset=0, category=None):
    """列出可见作用域内的本体治理缺口，按类别给「计数 + 分页条目」。

    四类缺口（契约 §5）：
    - no_sources：active 对象里没有任何 object_sources 行 → 无法追溯证据；
    - no_aliases：active 对象里没有任何别名 → 群里换个叫法就召不回；
    - work_without_chapters：active 作品一章都没有 → 作品壳子（真实库 112 active + 4 archived = 116）；
    - needs_review：migration_map 里 status=needs_review 的迁移条目（遗留待人工澄清，真实库 276 条）。

    参数：
    - limit：每类返回条数，默认 20、上限 100；超过按上限取并置 truncated=True；
    - offset：每类统一的翻页偏移（同一 offset 应用到所有被返回的类别）；
    - category：只查某一类（None = 四类都查）。

    计数口径：
    - items 只列 active 对象：archived 对象不能再被提案修改（repo 对归档对象一律拒绝），
      列出来只会让模型白跑一轮；但 archived 的数量放在 archived_excluded 里，
      与 total_all_status 一起保证「116 部作品 0 章」这种对账数字不丢；
    - total 是各类 count 之和，同一对象可能同时落在多个类别里（不去重）。

    作用域：对象类缺口按 objects.scope_id ∈ scope_set 过滤（check_readable 的 scope 口径）。
    needs_review 来自 migration_map，这张表**没有 scope 列**（v3 迁移台账，target_id 全为 NULL），
    因此按 Global 台账处理：只有 scope_set 里含真实的 Global Scope（scopes.scope_type = global）时才返回；
    结果里 scope 标注为 "global_ledger"（此时 archived_excluded 恒为 0，本类不区分归档）。

    性能：默认 limit 下在真实库（1,096 对象 / 91,019 消息 / 276 needs_review）单次调用 < 50ms，
    测试用同规模临时库断言。COUNT 走 objects 的 scope 索引，分页条目只取 limit 行。

    失败时返回什么：
    - 永远返回 dict；没有缺口时 count=0、items=[]（不是错误）
    - 参数非法（limit/offset 类型错、category 不在四类里）→ ValueError
    """
    ids = _readable_ids(scope_set)
    limit_value, limit_capped = _clamp_limit(limit)
    offset_value = _non_negative_int(offset, "offset")
    if category is not None:
        if not isinstance(category, str) or category not in GAP_CATEGORIES:
            raise ValueError("category 只允许 " + " / ".join(GAP_CATEGORIES) + " 或 None")
    selected = list(GAP_CATEGORIES) if category is None else [category]
    ph = _in(ids)

    page_sql = ("SELECT o.id, o.object_type, o.scope_id, o.status, " + _LABEL_SQL + " AS label"
                " FROM objects o"
                " LEFT JOIN works w ON w.object_id = o.id"
                " LEFT JOIN entities e ON e.object_id = o.id"
                " LEFT JOIN memes m ON m.object_id = o.id"
                " LEFT JOIN members mb ON mb.object_id = o.id"
                " LEFT JOIN records rec ON rec.object_id = o.id"
                " WHERE o.status = ? AND o.scope_id IN " + ph)
    count_sql = "SELECT o.status, COUNT(*) AS n FROM objects o WHERE o.scope_id IN " + ph
    page_args = tuple([sp.ACTIVE] + ids + [limit_value, offset_value])

    categories = {}

    if "no_sources" in selected:
        exists = " NOT EXISTS (SELECT 1 FROM object_sources s WHERE s.object_id = o.id)"
        active, archived = _status_counts(conn.execute(
            count_sql + " AND" + exists + " GROUP BY o.status", tuple(ids),
        ).fetchall())
        rows = conn.execute(
            page_sql + " AND" + exists + " ORDER BY o.id LIMIT ? OFFSET ?", page_args,
        ).fetchall()
        categories["no_sources"] = _gap_section(active, archived, [_label_row(row) for row in rows], offset_value)

    if "no_aliases" in selected:
        exists = " NOT EXISTS (SELECT 1 FROM aliases a WHERE a.target_object_id = o.id)"
        active, archived = _status_counts(conn.execute(
            count_sql + " AND" + exists + " GROUP BY o.status", tuple(ids),
        ).fetchall())
        rows = conn.execute(
            page_sql + " AND" + exists + " ORDER BY o.id LIMIT ? OFFSET ?", page_args,
        ).fetchall()
        categories["no_aliases"] = _gap_section(active, archived, [_label_row(row) for row in rows], offset_value)

    if "work_without_chapters" in selected:
        active, archived = _status_counts(conn.execute(
            "SELECT o.status, COUNT(*) AS n FROM works w JOIN objects o ON o.id = w.object_id"
            " WHERE o.scope_id IN " + ph +
            " AND NOT EXISTS (SELECT 1 FROM chapters c WHERE c.work_object_id = w.object_id)"
            " GROUP BY o.status",
            tuple(ids),
        ).fetchall())
        rows = conn.execute(
            "SELECT w.object_id AS id, 'work' AS object_type, o.scope_id, o.status,"
            " COALESCE(w.title, '') AS label, w.work_type"
            " FROM works w JOIN objects o ON o.id = w.object_id"
            " WHERE o.status = ? AND o.scope_id IN " + ph +
            " AND NOT EXISTS (SELECT 1 FROM chapters c WHERE c.work_object_id = w.object_id)"
            " ORDER BY w.object_id LIMIT ? OFFSET ?",
            page_args,
        ).fetchall()
        items = []
        for row in rows:
            item = _label_row(row)
            item["work_type"] = str(row["work_type"] or "")
            items.append(item)
        categories["work_without_chapters"] = _gap_section(active, archived, items, offset_value)

    if "needs_review" in selected:
        # migration_map 是 Global 台账：只有 scope_set 里含**真实的** Global Scope 才返回。
        # 不能拿 scope_set.global_scope_id 自证——它就在可读集合里，那样判断永远为真。
        global_row = conn.execute(
            "SELECT id FROM scopes WHERE scope_type = ?", (sp.GLOBAL,),
        ).fetchone()
        ledger_visible = global_row is not None and int(global_row[0]) in frozenset(ids)
        if ledger_visible:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM migration_map WHERE status = ?", ("needs_review",),
            ).fetchone()[0])
            rows = conn.execute(
                "SELECT source_system, source_table, source_pk, target_type, note, migrated_at"
                " FROM migration_map WHERE status = ?"
                " ORDER BY source_system, source_table, source_pk LIMIT ? OFFSET ?",
                ("needs_review", limit_value, offset_value),
            ).fetchall()
            items = [
                {"source_system": str(row["source_system"]), "source_table": str(row["source_table"]),
                 "source_pk": str(row["source_pk"]), "target_type": str(row["target_type"]),
                 "note": _truncate(row["note"], PREVIEW_CHARS)[0],
                 "migrated_at": str(row["migrated_at"])}
                for row in rows
            ]
            section = _gap_section(total, 0, items, offset_value)
            section["scope"] = "global_ledger"
            categories["needs_review"] = section
        else:
            categories["needs_review"] = {
                "count": 0, "archived_excluded": 0, "total_all_status": 0, "items": [],
                "truncated": False, "next_offset": None, "scope": "global_ledger",
                "note": "migration_map 没有 scope 列；scope_set 未包含 Global Scope，故不返回迁移台账",
            }

    data = {
        "categories": categories,
        "counts": {name: section["count"] for name, section in categories.items()},
        "total": sum(section["count"] for section in categories.values()),
        "limit": limit_value,
        "offset": offset_value,
        "note": ("items 只含 active 对象（归档对象不可再提案）；archived_excluded 是对账户数。"
                 "total 是各类计数之和，未跨类别去重。"),
    }
    return _ok(data, truncated=limit_capped or any(section["truncated"] for section in categories.values()))


# ---------------------------------------------------------------- TOOL_SPECS（喂模型）


def _param(type_name, required, description):
    """一条参数声明。description 与 说明 同值：前者可直接映射成 OpenAI schema，后者给中文可读性。"""
    return {"type": type_name, "required": bool(required), "description": description, "说明": description}


#: 给 Curator 主循环直接喂模型的工具声明：list[dict]，每项 {name, description, parameters}。
#: parameters 的键名与对应函数的参数名逐字一致（测试会用 inspect.signature 对齐），
#: 且**永远不出现 scope / scope_id / scope_set**——scope 由调用方绑定（§13.2）。
TOOL_SPECS = [
    {
        "name": "list_chat_episodes",
        "description": "列出当前群已封口的话题段（episode），按开始时间倒序，可限定时间窗。"
                       "想在读原文之前先看「这段时间聊了哪几个话题」时用它；没有 episode 时返回空列表并提示需要先跑 episode_build。",
        "parameters": {
            "start_ts_ms": _param("integer", False,
                                  "时间窗起点的毫秒时间戳（UTC，整数）；与 episode 时间区间有交集即命中。不传表示不限。"),
            "end_ts_ms": _param("integer", False,
                                "时间窗终点的毫秒时间戳（UTC，整数）。不传表示不限。"),
            "limit": _param("integer", False, "最多返回几条，默认 20，上限 100；超过上限按 100 取并标记 truncated。"),
        },
    },
    {
        "name": "read_messages",
        "description": "按 msg_uid 精确读取群消息原文（逐条按 max_chars 截断）。用于核对提案证据、引用群友原话；"
                       "不可见或已不存在的 uid 会逐条列在 missing，绝不静默丢弃。",
        "parameters": {
            "msg_uids": _param("array", True,
                               "要读的消息 uid 数组（字符串，去重后最多 50 个）。uid 来自 list_chat_episodes / "
                               "detect_long_posts / 对象来源列表。"),
            "max_chars": _param("integer", False, "每条正文最多保留多少字符，默认 2000，上限 8000；每条会给 truncated_chars。"),
        },
    },
    {
        "name": "inspect_ontology_catalog",
        "description": "查看本体目录全景：各类型对象计数、别名/来源覆盖率、群消息量、最近提案。"
                       "整理前先调它，判断该新建对象还是补证据，避免重复造对象。",
        "parameters": {
            "limit": _param("integer", False, "「最近提案」最多返回几条，默认 20，上限 100；其余计数不受 limit 影响。"),
        },
    },
    {
        "name": "get_object_detail",
        "description": "读一个对象的完整档案（子表字段 + 来源 + 别名 + 关系 + 版本）。"
                       "要判断某个对象是否已存在、证据是否齐全、要不要提更新或归档提案时用它。",
        "parameters": {
            "object_id": _param("integer", True, "对象 id（整数，即 objects.id）。"),
        },
    },
    {
        "name": "detect_long_posts",
        "description": "在时间范围内找出疑似该拆成作品/章节的长消息（按字符数降序，只给预览）。"
                       "发现「一段长文没有被结构化」时用它挑目标，再用 read_messages 读原文。",
        "parameters": {
            "start_ts_ms": _param("integer", False, "时间窗起点的毫秒时间戳（UTC，整数）。不传表示不限。"),
            "end_ts_ms": _param("integer", False, "时间窗终点的毫秒时间戳（UTC，整数）。不传表示不限。"),
            "min_chars": _param("integer", False, "长文门槛（字符数），默认 800；短于它的消息不返回。"),
            "limit": _param("integer", False, "最多返回几条，默认 20，上限 100。"),
        },
    },
    {
        "name": "find_ontology_gaps",
        "description": "列出治理缺口：无来源、无别名、有作品但 0 章、迁移待澄清（needs_review）；每类带计数与分页条目。"
                       "每轮整理开始时先用它挑优先级最高的目标，再用 get_object_detail 看细节。",
        "parameters": {
            "limit": _param("integer", False, "每类最多返回几条，默认 20，上限 100。"),
            "offset": _param("integer", False, "每类的翻页偏移，默认 0；用于接着上一页往下看。"),
            "category": _param("string", False,
                               "只查某一类缺口：no_sources / no_aliases / work_without_chapters / needs_review；不传表示四类都查。"),
        },
    },
]

#: 工具名元组（稳定顺序，便于主循环拼提示词与日志）。
TOOL_NAMES = tuple(spec["name"] for spec in TOOL_SPECS)

#: 工具名 → 实现函数。
TOOL_FUNCTIONS = {
    "list_chat_episodes": list_chat_episodes,
    "read_messages": read_messages,
    "inspect_ontology_catalog": inspect_ontology_catalog,
    "get_object_detail": get_object_detail,
    "detect_long_posts": detect_long_posts,
    "find_ontology_gaps": find_ontology_gaps,
}

_TOOL_INDEX = {spec["name"]: spec for spec in TOOL_SPECS}


# ---------------------------------------------------------------- call_tool（统一入口）


def _find_forbidden_key(value, prefix=""):
    """递归查找参数里的作用域字段，返回命中路径（如 "scope_id" 或 "filters.scope_id"）或 None。"""
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).strip().lower()
            if name in FORBIDDEN_ARGUMENT_KEYS:
                return prefix + str(key)
            found = _find_forbidden_key(item, prefix + str(key) + ".")
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _find_forbidden_key(item, prefix + str(index) + ".")
            if found is not None:
                return found
    return None


def _type_problem(value, type_name):
    """按 TOOL_SPECS 声明的类型校验一个参数值；通过返回空串，否则返回中文问题描述。"""
    if type_name == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return "必须是整数"
    elif type_name == "string":
        if not isinstance(value, str):
            return "必须是字符串"
    elif type_name == "array":
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            return "必须是数组"
    else:
        return "声明了本模块不支持的类型 " + str(type_name) + "（实现缺陷）"
    return ""


def call_tool(conn, name, arguments, *, scope_set):
    """统一入口：校验后把调用转发给对应只读工具。

    三步校验（契约 §5 + §13.2 红线）：
    1. 未知工具名 → {"ok": False, "code": "unknown_tool"}（message 里列出可用工具）；
    2. 参数缺失 / 类型错 / 多出未声明参数 → {"ok": False, "code": "invalid_arguments", "message": ...}；
    3. 参数里出现 scope / scope_id / scope_set（含 *_scope_id 变体、嵌套 dict 里的键）
       → {"ok": False, "code": "scope_not_allowed"}——scope 只能由调用方绑定，模型无权指定或扩张。

    通过校验后转发给实现函数，原样返回其 {"ok": True, ...} / {"ok": False, ...} 结果；
    实现层抛出的参数类异常（ValueError / TypeError）在这里折成 invalid_arguments，
    所以主循环拿到的永远是契约形状，不会看到异常栈。

    失败时返回什么：见上面三个 code；不会抛出异常（除非 conn 本身不可用）。
    """
    if not isinstance(name, str) or name not in _TOOL_INDEX:
        return _err("unknown_tool",
                    "未知工具：" + repr(name) + "；可用工具：" + ", ".join(TOOL_NAMES))
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _err("invalid_arguments", "arguments 必须是 JSON 对象（dict），实际 " + type(arguments).__name__)

    forbidden = _find_forbidden_key(arguments)
    if forbidden is not None:
        return _err("scope_not_allowed",
                    "参数里不允许出现作用域字段 " + forbidden +
                    "：scope 由服务端在构造工具时就绑定，模型不能指定也不能扩张（§13.2 / §13.3）")

    params = _TOOL_INDEX[name]["parameters"]
    unknown = sorted(str(key) for key in arguments if key not in params)
    if unknown:
        allowed = ", ".join(params) if params else "无参数"
        return _err("invalid_arguments",
                    "工具 " + name + " 不认识这些参数：" + ", ".join(unknown) + "；只接受：" + allowed)
    missing = [key for key, spec in params.items() if spec["required"] and key not in arguments]
    if missing:
        return _err("invalid_arguments", "工具 " + name + " 缺少必填参数：" + ", ".join(missing))
    for key, value in arguments.items():
        problem = _type_problem(value, params[key]["type"])
        if problem:
            return _err("invalid_arguments",
                        "参数 " + key + " " + problem + "（声明类型 " + params[key]["type"] + "）")

    try:
        return TOOL_FUNCTIONS[name](conn, scope_set=scope_set, **arguments)
    except (ValueError, TypeError) as exc:
        return _err("invalid_arguments", "参数不合法：" + str(exc))

