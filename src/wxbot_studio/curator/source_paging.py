"""Read linked messages inside one explicitly confirmed, immutable task range.

Discovering a source never marks it read. Only complete public observations may
be accepted; only a fully read message may become a task's direct evidence.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import re

from ..core.message_text import visible as message_view
from ..ontology.draft_policy import digest
from . import activity, charter
from .manifest import COLUMNS, Piece, Problem, authorize, source, source_stamp
from .workspace import binding, dumps

VERSION = 1
MAX_RESULT_CHARS = 6000
INSTRUCTIONS = """read_sources {} 按需读取本次已确认关联来源范围中的原话，默认不读完全部。
可选 object_id 只看范围内某个知识的来源，limit 1–16，chars 100–4000；用返回的 next 接 cursor 继续，同一筛选的续页不需重新批准。换 object_id 时从第一页开始。
messages 内 offset/end/length 是原文字符位置，长文必须继续后续片段；已发现、部分读、完整读和已处理不同。
只有系统实际交付并累计读完的消息才会进入可用直接证据，片段、摘要或被隐藏内容不能冒充完整原话。来源变化或撤权会使旧页失效，不要自己改游标或声称已经读完。"""


@contextmanager
def _read(world):
    own = not world.in_transaction
    if own:
        world.execute("BEGIN")
    try:
        yield
    finally:
        if own:
            world.rollback()


def _parameters(spec):
    obj, end = spec.get("object"), spec.get("end")
    if obj is not None and (type(obj) is not int or not 0 < obj < 2**63):
        raise Problem("来源范围的知识编号无效。")
    if type(end) is not int or not 0 < end <= 2**62:
        raise Problem("来源范围必须使用已确认的固定截止时间。")
    return obj, end


def _snapshot(world, scope, obj, end):
    current = authorize(world, scope.account_scope_id, scope.group_scope_id)
    if current != scope:
        raise Problem("账号或群的可读范围已经改变。", 403)
    room = scope.group_scope_id
    links = {}
    object_versions = {}
    for row in world.execute(
        "SELECT os.msg_uid,o.id,o.version,o.object_type,os.source_role,os.sharing_approved,"
        "os.created_at,ch.work_object_id,parent.version FROM object_sources os "
        "JOIN objects o ON o.id=os.object_id JOIN messages m ON m.msg_uid=os.msg_uid "
        "LEFT JOIN chapters ch ON ch.object_id=o.id LEFT JOIN objects parent ON parent.id=ch.work_object_id "
        "WHERE o.scope_id=? AND o.status='active' AND m.group_scope_id=? AND m.ts_ms<? "
        "AND (? IS NULL OR o.id=?) AND (o.object_type!='chapter' OR "
        "(parent.scope_id=o.scope_id AND parent.status='active')) "
        "ORDER BY m.ts_ms DESC,m.msg_uid,o.id,os.source_role,os.created_at",
        (room, room, end, obj, obj),
    ):
        uid, oid, version, kind, role, shared, created, parent, parent_version = row
        links.setdefault(uid, []).append([oid, version, kind, role, shared, created, parent, parent_version])
        object_versions[oid] = version
    if obj is not None:
        row = world.execute("SELECT version,object_type,status,scope_id FROM objects WHERE id=?", (obj,)).fetchone()
        if row is None or row[2] != "active" or row[3] != room:
            raise Problem("指定知识已失效或不属于本群，无法继续读取来源。", 403)
        object_versions[obj] = row[0]
    items, excluded = [], Counter()
    for row in world.execute(
        "SELECT " + COLUMNS + " FROM messages m JOIN json_each(?) picked ON picked.value=m.msg_uid "
        "WHERE m.group_scope_id=? AND m.ts_ms<? ORDER BY m.ts_ms DESC,m.msg_uid",
        (dumps(list(links)), room, end),
    ):
        if row["msg_uid"] not in links:
            continue
        text = message_view(row["content"]).text
        public_fields = [text, row["sender_name"] or "", row["msg_uid"], row["quote_uid"] or ""]
        reason = ("robot" if row["robot"] else "empty" if not text.strip() else
                  "redacted" if any(activity.safe_text(t) != t for t in public_fields) else "")
        if reason:
            excluded[reason] += 1
        items.append(dict(uid=row["msg_uid"], stamp=source_stamp(row), ts=row["ts_ms"],
                          length=len(text), objects=sorted({x[0] for x in links[row["msg_uid"]]}),
                          excluded=reason))
    identity = binding(world, scope)
    fingerprint = digest([VERSION, identity, obj, end, items, sorted(object_versions.items()), links])
    grant = dict(version=VERSION, account=scope.account_scope_id, room=room, object=obj, end=end,
                 binding=identity, signature=fingerprint, total=len(items),
                 readable=sum(not i["excluded"] for i in items),
                 total_chars=sum(i["length"] for i in items if not i["excluded"]),
                 excluded={k: excluded[k] for k in ("robot", "empty", "redacted")})
    return grant, items


def prepare(world, scope, spec):
    """Capture the range for a NEW explicit confirmation; never upgrade an old grant."""
    if spec.get("mode") != "catalog" or spec.get("catalog_sources") is not True:
        raise Problem("请先明确允许读取本次知识范围内的关联原话。", 403)
    obj, end = _parameters(spec)
    with _read(world):
        return _snapshot(world, scope, obj, end)[0]


class SourceReader:
    def __init__(self, world, scope, grant, state=None):
        self.world, self.scope, self.grant = world, scope, deepcopy(grant)
        self._reads, self._processed, self._pending = {}, set(), {}
        self._items = self.verify()
        if state is not None:
            self._restore(state)

    def verify(self):
        grant = self.grant
        if (not isinstance(grant, dict) or grant.get("version") != VERSION
                or grant.get("account") != self.scope.account_scope_id
                or grant.get("room") != self.scope.group_scope_id):
            raise Problem("来源范围不属于当前任务，请重新确认。", 403)
        obj, end = _parameters(grant)
        with _read(self.world):
            current, items = _snapshot(self.world, self.scope, obj, end)
        if grant.get("binding") != current["binding"]:
            raise Problem("来源范围的账号或群身份已经改变。", 403)
        if current != grant:
            raise Problem("关联原话、来源关系或知识版本已变化，旧分页失效，请重新预览。", 409)
        return items

    def _restore(self, state):
        from .reading_coverage import coverage_status
        if (not isinstance(state, dict) or state.get("version") != VERSION
                or state.get("snapshot") != self.grant["signature"]
                or set(state) - {"version", "snapshot", "reads", "processed"}):
            raise Problem("来源阅读断点与当前已确认范围不一致。", 409)
        lookup = {i["uid"]: i for i in self._items if not i["excluded"]}
        reads, processed = state.get("reads", {}), state.get("processed", [])
        if not isinstance(reads, dict) or not isinstance(processed, list):
            raise Problem("来源阅读断点格式无效。", 409)
        for uid, record in reads.items():
            item = lookup.get(uid)
            if (item is None or not isinstance(record, dict) or set(record) != {"stamp", "intervals"}
                    or record.get("stamp") != item["stamp"] or not isinstance(record.get("intervals"), list)):
                raise Problem("来源阅读断点已经失效。", 409)
            intervals = record["intervals"]
            if any(not isinstance(v, list) or len(v) != 2 or any(type(n) is not int for n in v)
                   or not 0 <= v[0] < v[1] <= item["length"] for v in intervals):
                raise Problem("来源阅读断点包含无效字符范围。", 409)
            self._reads[uid] = deepcopy(record)
        if any(not isinstance(uid, str) or uid not in self._reads
               or not coverage_status(lookup[uid]["length"], self._reads[uid]["intervals"])["complete"]
               for uid in processed):
            raise Problem("不能把未完整阅读的来源计作已处理。", 409)
        self._processed = set(processed)

    def export(self):
        return dict(version=VERSION, snapshot=self.grant["signature"],
                    reads=deepcopy(self._reads), processed=sorted(self._processed))

    def status(self):
        from .reading_coverage import coverage_status
        items = self.verify()
        eligible = [i for i in items if not i["excluded"]]
        summaries = [coverage_status(i["length"], self._reads.get(i["uid"], {}).get("intervals", []))
                     for i in eligible]
        read = sum(bool(s["complete"]) for s in summaries)
        partial = sum(bool(s["read_chars"]) and not s["complete"] for s in summaries)
        resume = next((self._cursor(digest([None]), pos, s["next_offset"])
                       for pos, s in enumerate(summaries) if not s["complete"]), None)
        return dict(snapshot=self.grant["signature"], discovered=self.grant["total"],
                    readable=self.grant["readable"], excluded=deepcopy(self.grant["excluded"]),
                    read=read, partial=partial, read_chars=sum(s["read_chars"] for s in summaries),
                    total_chars=self.grant["total_chars"], remaining=self.grant["readable"] - read,
                    processed=len(self._processed), more=read < self.grant["readable"], status="valid",
                    next=resume, fragments=sum(len(v["intervals"]) for v in self._reads.values()))

    def _cursor(self, query, index, offset):
        return f"s1:{self.grant['signature']}:{query}:{index}:{offset}"

    def read(self, args):
        with _read(self.world):
            return self._page(args)

    def _page(self, args):
        if not isinstance(args, dict) or set(args) - {"cursor", "object_id", "limit", "chars"}:
            raise Problem("来源读取仅接受cursor、object_id、limit和chars。")
        obj, limit, chars = args.get("object_id"), args.get("limit", 8), args.get("chars", 3600)
        if (obj is not None and (type(obj) is not int or obj <= 0)) or type(limit) is not int or not 1 <= limit <= 16:
            raise Problem("请核对知识编号及每页来源数（1–16）。")
        if type(chars) is not int or not 100 <= chars <= 4000:
            raise Problem("每页原文预算须为100–4000字符。")
        items = self.verify()
        if obj is not None:
            candidate = self.world.execute(
                "SELECT o.id FROM objects o LEFT JOIN chapters c ON c.object_id=o.id "
                "LEFT JOIN objects parent ON parent.id=c.work_object_id WHERE o.id=? "
                "AND o.scope_id=? AND o.status='active' AND (o.object_type!='chapter' OR "
                "(parent.scope_id=o.scope_id AND parent.status='active'))",
                (obj, self.scope.group_scope_id),
            ).fetchone()
            if candidate is None or self.grant["object"] not in (None, obj):
                raise Problem("该知识不在本次已确认的关联来源范围。", 403)
        selected = [i for i in items if not i["excluded"] and (obj is None or obj in i["objects"])]
        query = digest([obj])
        index = offset = 0
        cursor = args.get("cursor")
        if cursor is not None:
            if not isinstance(cursor, str) or not re.fullmatch(r"s1:[a-f0-9]{64}:[a-f0-9]{64}:\d{1,10}:\d{1,10}", cursor):
                raise Problem("来源游标格式无效，请使用上次返回的next。")
            _, signature, old_query, pos, start = cursor.split(":")
            if signature != self.grant["signature"] or old_query != query:
                raise Problem("来源游标不属于当前范围或筛选条件。", 409)
            index, offset = int(pos), int(start)
            if index >= len(selected) or not 0 <= offset < selected[index]["length"]:
                raise Problem("来源游标位置已失效。", 409)
        messages, used = [], 0
        start_index, start_offset = index, offset
        while index < len(selected) and len(messages) < limit and used < chars:
            item = selected[index]
            row = source(self.world, self.scope.group_scope_id, item["uid"])
            if row is None or source_stamp(row) != item["stamp"]:
                raise Problem("来源在读取期间已变化，请重新预览。", 409)
            text = message_view(row["content"]).text
            available = min(item["length"] - offset, chars - used)
            fragment = dict(uid=item["uid"], stamp=item["stamp"], offset=offset,
                            end=offset + available, length=item["length"], text=text[offset:offset + available],
                            sender=activity.safe_text(row["sender_name"] or "群成员")[:80], ts=row["ts_ms"],
                            quote=row["quote_uid"], objects=item["objects"][:8], object_count=len(item["objects"]))
            while available > 0 and len(charter.escape_delimiters(dumps(messages + [fragment]))) > MAX_RESULT_CHARS - 1000:
                available //= 2
                fragment.update(end=offset + available, text=text[offset:offset + available])
            if not available:
                if not messages:
                    raise Problem("来源标识或页信息过长，无法完整返回，请先人工核对。", 409)
                break
            messages.append(fragment)
            used += available
            offset += available
            if offset == item["length"]:
                index += 1
                offset = 0
        more = index < len(selected)
        output = dict(snapshot=self.grant["signature"], object_id=obj, total=len(selected),
                      messages=messages, more=more, next=self._cursor(query, index, offset) if more else None,
                      position=dict(index=start_index, offset=start_offset), truncated=False)
        output["receipt"] = digest(output)
        if activity.public(output) != output or len(charter.escape_delimiters(dumps(output))) > MAX_RESULT_CHARS:
            raise Problem("来源页无法完整交付，请缩小单页预算。", 409)
        self._pending[output["receipt"]] = deepcopy(output)
        return output

    def accept(self, outcome):
        """Called only after the exact observation was placed in model-visible context."""
        from .reading_coverage import merge_intervals
        self.verify()
        receipt = outcome.get("receipt") if isinstance(outcome, dict) else None
        if not receipt or self._pending.get(receipt) != outcome:
            raise Problem("来源页尚未完整交付，不能登记已读。", 409)
        for part in outcome["messages"]:
            record = self._reads.setdefault(part["uid"], dict(stamp=part["stamp"], intervals=[]))
            record["intervals"] = merge_intervals(record["intervals"], part["offset"], part["end"])
        return self.status()

    def completed_parts(self, uids=None):
        if uids is not None and (not isinstance(uids, (list, tuple, set)) or any(not isinstance(u, str) for u in uids)):
            raise Problem("请提供有效的完整来源编号名单。")
        with _read(self.world):
            return self._completed_parts(uids)

    def _completed_parts(self, uids=None):
        from .reading_coverage import coverage_status
        items = self.verify()
        result = []
        for item in items:
            if item["excluded"] or (uids is not None and item["uid"] not in uids):
                continue
            record = self._reads.get(item["uid"])
            if not record or not coverage_status(item["length"], record["intervals"])["complete"]:
                continue
            row = source(self.world, self.scope.group_scope_id, item["uid"])
            if row is None or source_stamp(row) != item["stamp"]:
                raise Problem("完整原话的版本已经变化。", 409)
            result.append(Piece(item["uid"], item["stamp"], 0, 1, message_view(row["content"]).text,
                                (row["sender_name"] or "群成员")[:80], row["ts_ms"], row["quote_uid"], False))
        return result

    def mark_processed(self, uids):
        """Server-only: a completed governance step is distinct from a tool read."""
        if not isinstance(uids, (list, tuple, set)) or any(not isinstance(u, str) for u in uids):
            raise Problem("来源处理回执无效。", 409)
        complete = {p.uid for p in self.completed_parts()}
        if not set(uids) <= complete:
            raise Problem("不能把未完整阅读的来源计作已处理。", 409)
        self._processed.update(uids)
        return self.status()
