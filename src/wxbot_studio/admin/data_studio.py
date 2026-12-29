"""Read-only Studio workbench. Never replay history using today's material as old evidence."""
from __future__ import annotations

from ..core.message_text import visible as message_view

import os
import math
import sqlite3
import time
from datetime import date
from contextlib import closing
from typing import Any

from ..context.grounding import CHAPTER_RE, L0Input, parse_chapter_order, read_turn_window, resolve_scopes
from ..context.timeline import window
from ..context.router import route
from ..core import events
from ..core.logging import credentials, public_text, redact_contacts
from ..llm.providers import OpenAICompatClient
from ..pipeline.gate import detect_mention
from ..pipeline.trials import measured_trial as _lab_call
from ..storage import worklog
from ..curator import view_store, view_trials, views
from ..curator.manifest import Problem
from ..curator.workspace import Journal, binding
from ..search.plan import SearchNeed, SearchPlan
from .data import db_path, open_readonly
from .data_bookshelf import passage_href
from .data_traces import duration_seconds, parse_trace_json, reply_block, stage_total_ms


class StudioError(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


LAB_WINDOWS = (0, 10, 24, 100, 150, 200)


def recorded_window(packet):
    """Do not infer a configured window from the number of messages that happened to exist."""
    notes = packet.get("notes") if isinstance(packet, dict) else None
    count = notes.get("recent_configured") if isinstance(notes, dict) else None
    return count if type(count) is int and count and count in LAB_WINDOWS else None


KINDS = {"member": "成员", "entity": "词条", "chapter": "章节", "work": "作品",
         "meme": "群梗", "episode": "事件", "message": "群聊"}
DETAILS = {
    "member": "SELECT display_name, profile_summary FROM members",
    "entity": "SELECT canonical_name, summary || char(10) || detail FROM entities",
    "chapter": "SELECT title, content FROM chapters",
    "work": "SELECT title, overview || char(10) || worldview_summary FROM works",
    "meme": "SELECT term, meaning FROM memes",
    "episode": "SELECT topic_title, summary FROM episodes",
}
TRACE_COLUMNS = (
    "t.trace_id, t.status, t.started_at, t.finished_at, m.sender_name, m.content, m.ts_ms, m.msg_uid,"
    "CASE WHEN json_valid(t.trace_json) THEN json_extract(t.trace_json, '$.timings') END AS durations"
)
TRACE_FROM = """
    FROM turn_traces t LEFT JOIN messages m
      ON m.msg_uid = t.trigger_msg_uid AND m.group_scope_id = t.group_scope_id
    WHERE t.account_scope_id = ? AND t.group_scope_id = ?
"""


TRACE_SQL = "SELECT " + TRACE_COLUMNS + ",t.trace_json,m.sender_wxid,m.quote_uid " + TRACE_FROM


def groups(world):
    return [dict(row) for row in world.execute("""
        SELECT a.scope_id account, g.scope_id room, g.name, a.display_name owner
        FROM account_groups ag JOIN groups g ON g.scope_id = ag.group_scope_id
        JOIN accounts a ON a.scope_id = ag.account_scope_id
        WHERE ag.state = 'active' AND g.enabled = 1 AND a.enabled = 1 ORDER BY a.scope_id, g.scope_id
    """)]


def overview(world, scope):
    ids = tuple(scope.readable_ids())
    counts = dict(world.execute("""
        SELECT object_type, count(*) FROM objects
        WHERE scope_id IN (?,?,?) AND status='active' GROUP BY object_type""", ids))
    total, last = world.execute("SELECT count(*), max(ts_ms) FROM messages WHERE group_scope_id=?",
                                (scope.group_scope_id,)).fetchone()
    # The chart ends on the last archived day, even when the isolated copy is old.
    end = ((last or int(time.time()*1000)) + 28800000) // 86400000
    freq = dict(world.execute("""
        SELECT (ts_ms+28800000)/86400000 day, count(*) FROM messages
        WHERE group_scope_id=? AND ts_ms>=? GROUP BY day""",
        (scope.group_scope_id, (end - 13) * 86400000 - 28800000)))
    activity = [{"day": d * 86400000, "count": freq.get(d, 0)} for d in range(end - 13, end + 1)]
    suggestions = [row[0] for row in world.execute("""
        SELECT w.title FROM works w JOIN objects o ON w.object_id=o.id
        JOIN chapters c ON c.work_object_id=w.object_id JOIN objects co ON co.id=c.object_id
        WHERE o.scope_id IN (?,?,?) AND o.status='active' AND co.status='active' AND co.scope_id IN (?,?,?)
        AND length(trim(w.title)) BETWEEN 2 AND 20 GROUP BY w.object_id
        ORDER BY count(*) DESC, w.object_id LIMIT 3""", (*ids, *ids))]
    return dict(messages=total, last=last, knowledge=sum(counts.values()), counts=counts,
                activity=activity, suggestions=suggestions)


def _home(world, scope, cfg):
    """A small read-only projection for the selected group, never a global inbox snapshot."""
    room, account = scope.group_scope_id, scope.account_scope_id
    secrets = credentials(cfg)

    def label(raw, size):
        text = " ".join(redact_contacts(public_text(raw, secrets)).split())
        return text[:size] + ("…" if len(text) > size else "")

    owner = world.execute("SELECT subject_wxid FROM accounts WHERE scope_id=?", (account,)).fetchone()[0]
    now = int(time.time() * 1000)
    midnight = (now + 28800000) // 86400000 * 86400000 - 28800000
    messages, speakers = world.execute("""
        SELECT count(*), count(DISTINCT CASE WHEN sender_wxid<>? THEN nullif(sender_wxid, '') END)
        FROM messages WHERE group_scope_id=? AND ts_ms BETWEEN ? AND ?
    """, (owner, room, midnight, now)).fetchone()
    latest = [
        dict(at=at, sender=label(name, 32) or "未记录昵称", own=bool(owner and sender == owner),
             text=label(message_view(body).text, 100) or "〔非文字消息〕")
        for at, name, sender, body in world.execute("""
            SELECT ts_ms, sender_name, sender_wxid, content FROM messages
            WHERE group_scope_id=? ORDER BY ts_ms DESC, rowid DESC LIMIT 5
        """, (room,))
    ]
    # Only expose counts. A target or explicit group must establish scope.
    # A shared target or an unrelated job cannot grant visibility to the proposal.
    pending = world.execute("""
        WITH items AS (
          SELECT o.scope_id AS target, r.scope_id AS origin, p.target_object_id,
                 CASE WHEN json_valid(p.payload_json) THEN p.payload_json ELSE '{}' END AS body
          FROM proposals p
          LEFT JOIN objects o ON o.id=p.target_object_id
          LEFT JOIN curator_runs r ON r.run_id=p.run_id
          WHERE p.review_status IN ('pending','conflict')
        )
        SELECT count(*) FROM items
        WHERE (target_object_id IS NULL OR target=:room)
          AND (origin IS NULL OR origin=:room)
          AND coalesce(target, json_extract(body,'$.group_scope_id'), json_extract(body,'$.scope_id'))=:room
          AND coalesce(json_extract(body,'$.account_scope_id'),:account)=:account
          AND coalesce(json_extract(body,'$.group_scope_id'),:room)=:room
          AND coalesce(json_extract(body,'$.scope_id'),:room)=:room
    """, dict(account=account, room=room)).fetchone()[0]
    try:
        recent = Journal(db_path(cfg, "paths.world_db")).history_page(binding(world, scope), limit=1)["runs"]
        task = (dict(id=recent[0]["id"], title=label(recent[0]["task"], 72),
                     status=recent[0]["status"]) if recent else None)
    except (Problem, OSError, sqlite3.Error, ValueError):
        task = None
    return dict(today=messages, speakers=speakers, pending=pending, latest=latest, task=task)


def _trace_header(row):
    timings, _ = parse_trace_json(row["durations"])
    elapsed = stage_total_ms({"timings": timings})
    return dict(id=row["trace_id"], date=row["started_at"], status=row["status"],
                sender=row["sender_name"] or "发言人未记录", question=message_view(row["content"]).text[:180],
                seconds=elapsed/1000 if elapsed>0 and math.isfinite(elapsed) else duration_seconds(row["started_at"], row["finished_at"]))


def records(world, scope, query="", page=1, *, day="", status="", path=None):
    params = (scope.account_scope_id, scope.group_scope_id)
    where = ""
    if query:
        where = " AND (instr(m.content,?)>0 OR instr(m.sender_name,?)>0 OR instr(t.trace_id,?)>0)"
        params += (query, query, query)
    if not isinstance(day,str) or not isinstance(status,str):
        raise StudioError("日期或状态无效。")
    if status:
        if status not in ("completed", "started", "cancelled", "failed"):
            raise StudioError("请选择有效的回复状态。")
        where += " AND t.status=?"
        params += (status,)
    if day:
        try:
            date_str = date.fromisoformat(day).isoformat()
        except ValueError:
            raise StudioError("请选择有效的回复日期。") from None
        where += " AND date(t.started_at,'+8 hours')=?"
        params += (date_str,)
    total = world.execute("SELECT count(*) " + TRACE_FROM + where, params).fetchone()[0]
    page = min(page, max(1, (total+19)//20))
    rows = world.execute("SELECT " + TRACE_COLUMNS + TRACE_FROM + where +
                         " ORDER BY t.started_at DESC, t.trace_id LIMIT 20 OFFSET ?", (*params, (page-1)*20))
    records = [_trace_header(row) for row in rows]
    if path and records:
        try:
            owner, audience = worklog.identity(world, *params[:2])
            ids = [item["id"] for item in records]
            with worklog.open_work(path) as log:
                if worklog.exists(log, "studio_contexts"):
                    found = log.execute(
                        "SELECT trace_id FROM studio_contexts WHERE owner=? AND audience=? AND expires>? "
                        "AND trace_id IN (" + ",".join("?" for _ in ids) + ")",
                        (owner,audience,int(time.time()),*ids))
                    visible = {r[0] for r in found}
                    for item in records:
                        item["captured"] = item["id"] in visible
        except (ValueError, OSError, sqlite3.Error):
            pass
    return dict(total=total, page=page, records=records)


def _current(world, scope, ref, before, trigger):
    # A chunk number can be reused on rebuild. A historical chunk number is not a source ID.
    if ref.startswith("msg:"):
        uid = ref[4:]
        if not before or uid == trigger:
            return None
        row = world.execute("SELECT sender_name,content,ts_ms FROM messages "
                            "WHERE msg_uid=? AND group_scope_id=? AND ts_ms<?",
                            (uid, scope.group_scope_id, before)).fetchone()
        if row:
            return dict(kind="群聊", title=row[0] or "群成员", text=row[1][:4000], ts=row[2],
                        truncated=len(row[1]) > 4000)
    parts = ref.split(":")
    if len(parts) != 3 or parts[0] != "object" or parts[1] not in DETAILS or not parts[2].isdecimal():
        return None
    _, kind, oid = parts
    row = world.execute("SELECT version FROM objects WHERE id=? AND object_type=? "
                        "AND status='active' AND scope_id IN (?,?,?)", (oid, kind, *scope.readable_ids())).fetchone()
    if not row:
        return None
    if kind == "chapter" and not world.execute(
        "SELECT 1 FROM chapters c JOIN objects o ON c.work_object_id=o.id WHERE c.object_id=? "
        "AND o.status='active' AND o.scope_id IN (?,?,?)", (oid, *scope.readable_ids())).fetchone():
        return None
    if kind == "episode" and not world.execute(
        "SELECT 1 FROM episodes WHERE object_id=? AND group_scope_id=? AND end_ts_ms<?",
        (oid, scope.group_scope_id, before)).fetchone():
        return None
    content = world.execute(DETAILS[kind] + " WHERE object_id=?", (oid,)).fetchone()
    if content:
        text = (content[1] or "").strip()
        return dict(kind=KINDS[kind], title=content[0], text=text[:4000], version=row[0],
                    object=int(oid), truncated=len(text)>4000)
    return None


def _trace(world, scope, key):
    row = world.execute(TRACE_SQL + " AND t.trace_id=?",
                        (scope.account_scope_id, scope.group_scope_id, key)).fetchone()
    if not row:
        raise StudioError("当前群没有这条记录", 404)
    return row


def detail(world, scope, key, cfg=None):
    row = _trace(world, scope, key)
    trace, err = parse_trace_json(row["trace_json"])
    recall = trace.get("recall") if isinstance(trace.get("recall"), dict) else {}
    packet = trace.get("packet") if isinstance(trace.get("packet"), dict) else {}
    refs = recall.get("top_identities")
    sources = []
    for ref in (refs[:8] if isinstance(refs, list) else []):
        if isinstance(ref, str):
            sources.append(_current(world, scope, ref, row["ts_ms"], row["msg_uid"]))
    reply, expires, summary = reply_block(trace)["text"], None, {}
    if cfg is not None:
        from . import model_records as mr

        ledger = [mr.ledger_row(r,credentials(cfg)) for r in world.execute(
            "SELECT * FROM usage_logs WHERE trace_id=? ORDER BY id",(key,))]
        calls = mr.turn_calls(trace, credentials(cfg), ledger)
        summary = mr.metrics([a for c in calls for a in c["attempts"]])
        try:
            owner, audience = worklog.identity(world, scope.account_scope_id, scope.group_scope_id)
            private = worklog.read_context(db_path(cfg,"paths.world_db"), key, owner, audience)
            if private and mr.obj(private.get("content")).get("version") == 1:
                final = private["content"].get("final")
                if isinstance(final,str) and final:
                    reply, expires = final[:48000], private["expires"]
        except (ValueError, OSError, sqlite3.Error, RecursionError):
            pass
    return dict(_trace_header(row), question=message_view(row["content"]).text, reply=public_text(reply,credentials(cfg)),
                expires=expires, summary=summary, recent_window=recorded_window(packet),
                count=recall.get("count"), size=packet.get("chars"), items=packet.get("items"),
                sections=packet.get("sections") or {}, sources=sources, invalid=bool(err))


def _catalogue(world, scope, *, query="", object_id=None, lineage=False):
    """查目录名和别名。群内查询同时校验对象、父作品、别名各自的可见范围。"""
    visible = tuple(scope.readable_ids()) if scope else (None, None, None)
    params = {"all": int(scope is None), "one": visible[0], "two": visible[1], "three": visible[2],
              "room": scope.group_scope_id if scope else None, "query": query, "object_id": object_id}
    # This is the operator directory, never an automatic shortcut in the group AI.
    match = CHAPTER_RE.search(query)
    title = query[:match.start()].strip().strip("《》").strip() if match else ""
    params["work"] = title
    params["chapter"] = (parse_chapter_order(query)
                         if match and match.end() == len(query) and len(match[1]) <= 8 else None)
    # 只有全库来源追溯允许按模板记录标题定位。普通目录和群工作区沿用原查询。
    record_title = ""
    if scope is None and lineage:
        record_title = """(SELECT r.title FROM records r
                            WHERE r.object_id=o.id AND r.scope_id=o.scope_id),"""
    rows = world.execute(f"""
        WITH catalogue AS (
            SELECT o.id, o.object_type, o.scope_id, o.version, c.work_object_id AS parent,
                   c.order_no, parent.title AS book,
                   COALESCE(w.title, c.title, m.display_name, e.canonical_name, k.term, ep.topic_title, {record_title} '') AS name
            FROM objects o
            LEFT JOIN works w ON w.object_id=o.id
            LEFT JOIN chapters c ON c.object_id=o.id
            LEFT JOIN works parent ON parent.object_id=c.work_object_id
            LEFT JOIN objects po ON po.id=parent.object_id
            LEFT JOIN members m ON m.object_id=o.id
            LEFT JOIN entities e ON e.object_id=o.id
            LEFT JOIN memes k ON k.object_id=o.id
            LEFT JOIN episodes ep ON ep.object_id=o.id
            WHERE o.status='active' AND (:object_id IS NULL OR o.id=:object_id)
              AND (:all OR o.scope_id IN (:one,:two,:three))
              AND (o.object_type!='chapter' OR
                   (po.status='active' AND (:all OR po.scope_id IN (:one,:two,:three))))
              AND (o.object_type!='episode' OR :all OR ep.group_scope_id=:room)
        )
        SELECT z.* FROM catalogue z
        WHERE :object_id IS NOT NULL OR (
          z.object_type='chapter' AND z.order_no=:chapter
          AND (:work='' OR instr(lower(z.book),lower(:work))>0 OR EXISTS (
            SELECT 1 FROM aliases work_alias WHERE work_alias.target_object_id=z.parent
            AND (:all OR work_alias.scope_id IN (:one,:two,:three))
            AND lower(work_alias.alias)=lower(:work)))) OR instr(lower(z.name),lower(:query))>0 OR EXISTS (
            SELECT 1 FROM aliases a WHERE a.target_object_id=z.id
            AND (:all OR a.scope_id IN (:one,:two,:three))
            AND instr(lower(a.alias),lower(:query))>0)
        ORDER BY CASE WHEN z.object_type='chapter' AND z.order_no=:chapter AND lower(z.book)=lower(:work) THEN 1 ELSE 0 END DESC,
                 (lower(z.name)=lower(:query)) DESC, (instr(lower(z.name),lower(:query))=1) DESC,
                 length(z.name), z.id LIMIT 8
    """, params)
    return [dict(row) for row in rows]


def lookup(world, scope, payload):
    text = payload.get("query")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 100:
        raise StudioError("请填写 1 到 100 字的名称")
    results = []
    lineage = scope is None and payload.get("source") == "lineage"
    for row in _catalogue(world, scope, query=text.strip(), lineage=lineage):
        kind, oid = row["object_type"], row["id"]
        name = row["name"] or "未命名"
        if kind == "chapter":
            name = f"《{row['book']}》{name}"
        label = "通用记录" if lineage and kind == "record" else KINDS.get(kind, "知识")
        results.append(dict(id=oid, name=name[:160], kind=label,
                            work=oid if kind == "work" else row["parent"]))
    return {"items": results}


def _prefill(world, scope, payload):
    oid = payload.get("object")
    if type(oid) is not int or not 0 < oid < 2**63:
        raise StudioError("无效的知识编号")
    rows = _catalogue(world, scope, object_id=oid)
    if not rows:
        raise StudioError("当前群无法试查这条知识。可以切换到有权访问的群。", 404)
    row = rows[0]
    text = row["name"]
    if row["object_type"] == "chapter":
        order = row["order_no"]
        text = (f"《{row['book']}》第{int(order)}章" if float(order).is_integer()
                else f"《{row['book']}》{text}")
    return {"text": text[:2000], "version": row["version"]}


def _local_plan(world, scope, text):
    """目录精确查找，仅用于人工本地试查。群聊入口仍由 L1 判断语义。"""
    name, order = text, None
    chapter = CHAPTER_RE.search(text)
    if chapter and chapter.end() == len(text) and chapter.start() and len(chapter[1]) <= 8:
        name, order = text[:chapter.start()].strip(), parse_chapter_order(text)
    if name.startswith("《") and name.endswith("》"):
        name = name[1:-1].strip()
    filters = {}
    # 只有完整目录名命中才增加结构化条件。保留原问题的全文检索。
    for field, lookup in (
        ("work_title", "works x JOIN objects o ON x.object_id=o.id WHERE x.title=?"),
        ("entity_name", "entities x JOIN objects o ON x.object_id=o.id WHERE x.canonical_name=?"),
        ("member_name", "members x JOIN objects o ON x.object_id=o.id WHERE x.display_name=?"),
    ):
        if field != "work_title" and name != text:
            continue
        if world.execute("SELECT 1 FROM " + lookup + " AND o.status='active' AND o.scope_id IN (?,?,?)",
                         (name, *scope.readable_ids())).fetchone():
            filters[field] = name
    if "work_title" in filters and order is not None:
        filters["chapter_order"] = order
    return SearchPlan(intent="local", standalone_query=text, filters=filters)


def _ai_plan(text: str, world_path, owner, audience):
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise StudioError("本次启动未配置模型密钥，请使用本地检索。")
    provider = dict(provider="studio-lab", base_url="http://127.0.0.1:7863/v1",
                    model_id="cn:deepseek-v4.1-flash", api_key_env="STUDIO_EVAL_KEY",
                    context_window=1000000, max_output_tokens=1024, timeout_s=60)
    with closing(OpenAICompatClient()) as client:
        result = route(L0Input(question=text), cfg={"llm": {"providers": [provider]},
                                                   "router": {"max_output_tokens": 1024}},
                       call=_lab_call(client, world_path, owner, audience))
    return result.plan, result.reason_code if result.degraded else ""


def experiment(world, index, scope, account, payload, log, *, zone="Asia/Shanghai", original=None,
               messages_only=False, cue="", exclusion=None):
    compare = payload.get("compare_views", False)
    if type(compare) is not bool:
        raise StudioError("分类对照选项无效")
    text = payload.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
        raise StudioError("请填写 1 到 2,000 字的试查问题")
    text = text.strip()
    recent_count = payload.get("recent", 0)
    if type(recent_count) is not int or recent_count not in LAB_WINDOWS:
        raise StudioError("请选择支持的近期消息条数")
    before, trigger = int(time.time()*1000), ""
    if not isinstance(payload.get("trace", ""), str):
        raise StudioError("记录编号无效")
    if messages_only and (original is None or compare):
        raise StudioError("仅当时群聊需要已核对的本群原消息。")
    if exclusion is not None and (original is None or compare or cue or (messages_only and exclusion)):
        raise StudioError("排除范围只能用于本机原题的独立对照。")
    if original is not None:
        if (payload.get("trace") or payload.get("ai") is not False or original["group_scope_id"] != scope.group_scope_id
                or message_view(original["content"]).text.strip() != text or not world.in_transaction):
            raise StudioError("历史原题只能按原文在本机复查。")
        before, trigger = original["ts_ms"], original["msg_uid"]
    elif payload.get("trace"):
        row = _trace(world, scope, payload["trace"])
        if not row["msg_uid"] or not row["ts_ms"]:
            raise StudioError("原消息缺少时间，无法按当时的截止点试查")
        before, trigger = row["ts_ms"], row["msg_uid"]
    started = time.monotonic()
    events.emit("检索实验", "开始试查 · " + ("AI 规划" if payload.get("ai") is True else "本地检索"),
                metrics={"问题字数": len(text), "近期上限": recent_count, "分类对照": "开" if compare else "关"})
    if payload.get("ai") is True:
        owner, audience = worklog.identity(world, scope.account_scope_id, scope.group_scope_id)
        path = world.execute("PRAGMA database_list").fetchone()[2]
        plan, degraded = _ai_plan(text, path, owner, audience)
    elif exclusion is not None:
        # 同一次实验三组都固定为同一项原题。只允许来自本轮原话的名称，不改写时间线和问题。
        query, _ = detect_mention(text, (account.get("display_name") or "",))
        if not query or exclusion not in query:
            raise StudioError("请从当前提问中原样摘取要排除的名称。")
        need = SearchNeed(key="original", subject="", question=query,
                          sources=("message", "work", "entity", "chapter"),
                          exclude_collections=(exclusion,) if exclusion else ())
        plan = SearchPlan(intent="manual_comparison", standalone_query=query, needs=(need,))
        degraded = ""
    else:
        query = (cue + " " + text) if cue else text
        plan = (SearchPlan(intent="past_messages", standalone_query=query) if messages_only
                else _local_plan(world, scope, query))
        degraded = ""
    # 模型返回后再固定两份读快照，重新验证账号和群，原检索与对照复用同一批候选。
    if not world.in_transaction:  # Local-only checks may already hold the authorized source snapshot.
        world.execute("BEGIN")
    if not index.in_transaction:
        index.execute("BEGIN")
    check = resolve_scopes(world, account_scope_id=scope.account_scope_id, group_scope_id=scope.group_scope_id)
    if not check.allowed or check.scope_set != scope or check.account["subject_wxid"] != account["subject_wxid"]:
        raise StudioError("账号或群的授权已变化，请刷新后再试。", 403)
    anchor = original if original is not None else (_trace(world, scope, payload["trace"]) if trigger else None)
    if anchor and (anchor["msg_uid"], anchor["ts_ms"]) != (trigger, before):
        raise StudioError("原消息的截止点已变化，请刷新后再试。", 409)
    # 规划通道仍只接收输入框问题。上下文、引用和显示名均在本机、同一读快照中生成。
    rows, _, turn = read_turn_window(
        world, check, recent_limit=recent_count, before_ms=before, trigger_msg_uid=trigger, zone=zone,
        sender_wxid=anchor["sender_wxid"] if anchor else "",
        sender_name=anchor["sender_name"] if anchor else "试查提问人",
        quote_uid=anchor["quote_uid"] if anchor and recent_count else "",
    )
    timeline = window(rows, recent_count)
    events.emit("检索", "规划降级，按原问题检索" if degraded else "按群权限检索候选",
                level="WARNING" if degraded else "INFO", metrics={"近期":min(recent_count, len(timeline)), "需求":len(plan.needs or [])})
    batches = view_trials.collect(world, index, scope, plan, before, trigger,
                                  locate_literal=payload.get("ai") is not True and exclusion is None,
                                  messages_only=messages_only, question=text, recent=timeline)
    if exclusion:
        diagnostic = batches[0][2].notes
        if diagnostic.get("collection_check_error"):
            raise StudioError("无法核对当前目录，请稍后再试。", 409)
        if not diagnostic.get("collection_applied"):
            raise StudioError("这个名称在本群没有唯一对应的作品或领域，请检查原名和别名。")
    args = (world, index, scope, text, plan, timeline, batches)
    base = view_trials.compile_trial(*args, turn=turn)
    common = dict(text=text, plan=plan.intent, before=before, degraded=bool(degraded),
                  ai=payload.get("ai") is True, web=plan.need_web,
                  queries=[req.plan.standalone_query for _, req, _ in batches])
    result = _report(base, common, started, scope)
    events.emit("编排", "本地资料编排完成", level="WARNING" if result["errors"] else "INFO", metrics={
        "候选":len(result["cards"]), "入选":result["selected"], "上下文字数":len(result["context"]),
        "耗时":events.elapsed(started)})
    if not compare:
        return result
    comparison = dict(views=[], error="", assisted=None, added=0, removed=0, changed=False,
                      focused=None, focus_added=0, focus_removed=0, focus_changed=False)
    result["comparison"] = comparison
    if not batches:
        return result
    if base.failed or degraded:
        comparison["error"] = "规划或检索出现降级，本次不比较。"
        return result

    def compare_to_base(other, group, prefix=""):
        added = set(other.included) - set(base.included)
        removed = set(base.included) - set(other.included)
        variant = _report(other, common, started, scope)
        for trial, report, diff, label in ((base, result, removed, "removed"), (other, variant, added, "added")):
            for identity, card in zip(trial.included, report["cards"]):
                if identity in diff:
                    card[prefix + "delta"] = label
        comparison[group] = variant
        comparison[prefix + "added"] = len(added)
        comparison[prefix + "removed"] = len(removed)
        comparison[prefix + "changed"] = base.included != other.included

    if plan.needs:
        compare_to_base(view_trials.compile_trial(*args, focus=True, turn=turn), "focused", "focus_")
    try:
        definitions = view_store.active_definitions(log, binding(world, scope))
        topics = view_trials.for_batches(world, scope, definitions, batches)
        if topics:
            compare_to_base(view_trials.compile_trial(*args, topics=topics, turn=turn), "assisted")
            comparison["views"] = [t.summary() for t in topics]
    except (Problem, views.ViewError, OSError, sqlite3.Error):
        comparison["error"] = "请检查本群视图规则和工作库是否可读。"
    events.emit("检索实验", "选材与分类对照完成" if not comparison["error"] else "分类对照不可用",
                level="WARNING" if comparison["error"] else "INFO",
                metrics={"视图":len(comparison["views"]), "新入选":comparison.get("added"),
                         "移出":comparison.get("removed"), "共耗时":events.elapsed(started)})
    return result


def _report(trial, common, started, scope):
    raw, picked, packet, matches = trial.raw, trial.picked, trial.packet, trial.matches
    included = trial.included
    ordered = [*included, *(identity for identity in raw if identity not in included)]
    selected_by_id = {c.identity: c for c in picked}
    merged = packet.notes.get("passage_duplicates", {})
    cards = []
    for identity in ordered:
        c = selected_by_id.get(identity, raw[identity])
        prov = c.provenance
        kind = "群聊" if c.msg_uid else KINDS.get(c.object_type, "章节" if prov.get("work_title") else "知识片段")
        if prov.get("snippet_source") == "chapters.content":
            kind = "章节原文节选"
        elif c.object_type == "chapter":
            kind = "章节资料"
        elif c.object_type == "work":
            kind = "作品概览"
        origin = ("本群" if c.scope_id == scope.group_scope_id else
                  "当前账号" if c.scope_id == scope.account_scope_id else "共享")
        decision = ("已选入" if identity in included else
                    "同一原文已合并" if identity in merged else
                    "近期已有" if c.msg_uid in packet.notes["history_already_recent"] else
                    "仅定位到名称或未满足条件" if identity not in selected_by_id and c.tier == "A" else
                    "未通过选材" if identity not in selected_by_id else "超过上下文条数")
        oid = c.object_id or (prov.get("parent_id") if prov.get("parent_type") == "object" else None)
        via = {"ontology":"对象匹配","fts":"全文检索","episode":"事件检索",
               "vector":"向量检索"}.get(c.channel.value, "本地检索")
        if prov.get("chapter_match"):
            via += " · " + ("跨章线索补查" if prov["chapter_match"] == "linked" else "原文场景补入")
        if prov.get("literal"):
            via += " · 原字段定位"
            if prov.get("repeated_in_field"):
                via += "（同字段多处出现）"
        if prov.get("view_alias"):
            via = "分类辅助 · 别名补查"
        elif prov.get("view_rank"):
            via += " · 分类排序"
        reader = None
        if prov.get("snippet_source") == "chapters.content" and str(oid).isdecimal():
            reader = passage_href(prov.get("work_object_id"), int(oid), prov.get("hit_start", prov.get("span_start")),
                                  prov.get("hit_length",len(c.snippet)), prov.get("source_version"))
        cards.append(dict(kind=kind, title=c.title or kind, body=c.snippet, status=decision, reader=reader,
                          object=int(oid) if str(oid).isdecimal() else None,
                          ts=prov.get("ts_ms"), origin=origin, matches=matches[identity],
                          revision=prov.get("source_version") if prov.get("source_type") else None,
                          updated=prov.get("source_updated_ms"), shared=bool(prov.get("recent_sources")), via=via))
    literals = [c for c in raw.values() if c.provenance.get("literal")]
    return dict(common, missing=packet.notes.get("missing_need_positions", []),
                missing_originals=len(packet.notes.get("missing_originals", ())),
                background=packet.notes.get("background_kept", 0),
                shared=packet.notes.get("shared_recent_sources", 0),
                revised_later=packet.notes.get("revisions_after_question", 0),
                literal_sources=len(literals),
                literal_kept=any(merged.get(c.identity, c.identity) in included for c in literals),
                errors=["部分检索通道不可用"] if trial.failed else [], cards=cards, selected=len(included),
                recent=packet.notes["recent_kept"], outside_quotes=packet.notes["outside_quotes"],
                long_messages=packet.notes["long_messages_preserved"], quote_status=packet.notes["quote_status"],
                context=packet.render()[-1]["content"],
                elapsed=round((time.monotonic()-started)*1000))


def directory(cfg, payload):
    """管理员全库目录单独入口。工作区缺少群编号时不能降级到全库。"""
    if "room" in payload or "account" in payload:
        raise StudioError("群内查找需使用工作区入口")
    with open_readonly(db_path(cfg, "paths.world_db")) as world:
        return lookup(world, None, payload)


def dispatch(cfg, action: str, payload: dict[str, Any]):
    with open_readonly(db_path(cfg, "paths.world_db")) as world:
        if action == "groups":
            return {"groups": groups(world), "ai": bool(os.environ.get("STUDIO_EVAL_KEY"))}
        a, g = payload.get("account"), payload.get("room")
        if not all(type(k) is int and 0 < k < 2**63 for k in (a, g)):
            raise StudioError("请选择账号和群")
        resolution = resolve_scopes(world, account_scope_id=a, group_scope_id=g)
        if not resolution.allowed:
            raise StudioError("当前账号无权查看这个群", 403)
        scope = resolution.scope_set
        if action == "lookup":
            return lookup(world, scope, payload)
        if action == "prefill":
            return _prefill(world, scope, payload)
        if action == "overview":
            result = {**overview(world, scope), **records(world, scope)}
            if payload.get("include_home") is True:
                result["home"] = _home(world, scope, cfg)
            return result
        if action == "records":
            page = payload.get("page", 1)
            if type(page) is not int or not 1 <= page <= 1000000:
                raise StudioError("无效页码")
            return records(world, scope, str(payload.get("query") or "")[:150], page,
                           day=payload.get("day",""), status=payload.get("status",""),
                           path=db_path(cfg,"paths.world_db"))
        if action == "record":
            return detail(world, scope, str(payload.get("id", "")), cfg)
        if action == "experiment":
            with events.bind(account=a,room=g), open_readonly(db_path(cfg, "paths.index_db")) as index:
                return experiment(world, index, scope, resolution.account, payload,
                                  Journal(db_path(cfg, "paths.world_db")), zone=cfg.get("app.timezone", "Asia/Shanghai"))
        raise StudioError("未知操作", 404)
