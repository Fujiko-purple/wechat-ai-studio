"""Authenticated Studio operations timeline and usage, from the same bounded projection."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from heapq import heappush, heappushpop
import time
from urllib.parse import quote

from ..core.logging import credentials, public_text
from ..curator.manifest import authorize
from ..curator.workspace import binding
from ..storage import worklog
from . import model_records as mr
from .data import db_path, open_readonly
from .data_studio import StudioError, groups

TZ = timezone(timedelta(hours=8))
PAGE_SIZE = 30
KINDS = dict(
    turn="群回复",
    govern="知识管家",
    summary="成员动态",
    memo="滚动备忘",
    trial="人设试聊",
    lab="检索实验",
    rehearsal="群聊预演",
    profile="账号设置",
    audit="知识变更",
    task="后台任务",
    other="其他调用",
)
STATES = {
    "ok": "completed",
    "done": "completed",
    "completed": "completed",
    "failed": "failed",
    "error": "failed",
    "cancelled": "cancelled",
    "partial": "partial",
    "running": "running",
    "pending": "running",
    "queued": "running",
    "started": "running",
    "interrupted": "partial",
    "invalid": "failed",
    "skipped": "skipped",
}
_ACTIONS = dict(draft="保存账号草稿", activate="应用账号配置", reset="恢复启动配置")
_TASKS = dict(
    episode_build="整理话题",
    summary_roll="更新摘要",
    curator_daily="定期整理",
    media_decode="解读媒体",
    wiki_export="导出知识",
)


def _clock(raw):
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        local = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(TZ)
        return local.isoformat(timespec="seconds")
    except (ValueError, TypeError, AttributeError, OverflowError):
        return ""


def _elapsed(start, end):
    a, b = _clock(start), _clock(end)
    if not a or not b or b < a:
        return None
    return int(
        (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() * 1000
    )


def _state(value):
    return STATES.get(value, "unknown") if isinstance(value, str) else "unknown"


def _context(address, account, room):
    return f"/context/{quote(address, safe='')}?account={account}&room={room}"


def _entry(
    kind,
    uid,
    at,
    state,
    account,
    room,
    title,
    *,
    detail="",
    rows=(),
    elapsed=None,
    href="",
    tools=None,
):
    return dict(
        kind=kind,
        id=uid,
        at=_clock(at),
        status=_state(state),
        account=account,
        room=room,
        title=title,
        detail=detail,
        rows=rows,
        elapsed=elapsed,
        href=href,
        tools=tools,
    )


def _turns(world, pairs, keys, query):
    # The timestamp on a trace is the time of the entire turn. Filter before reading
    # potentially large JSON. Always recheck the actual (account,group) pair below.
    filters, args = [], []
    if query.account:
        filters.append("account_scope_id=?")
        args.append(query.account)
    if query.room:
        filters.append("group_scope_id=?")
        args.append(query.room)
    if query.start:
        filters.append("date(started_at,'+8 hours') >= ?")
        args.append(query.start)
    if query.end:
        filters.append("date(started_at,'+8 hours') <= ?")
        args.append(query.end)
    if not query.usage and query.status:
        filters.append("status=?")
        args.append("started" if query.status == "running" else query.status)
    if query.usage and query.purpose in ("trial", "lab", "summary", "govern", "rehearsal", "memo"):
        # These requests have no native turn stage. An explicit ledger link still counts.
        filters.append(
            "trace_id IN (SELECT trace_id FROM usage_logs WHERE trace_id IS NOT NULL)"
        )
    where = " WHERE " + " AND ".join(filters) if filters else ""
    ledger = defaultdict(list)
    if world.execute(
        "SELECT 1 FROM usage_logs WHERE trace_id IS NOT NULL LIMIT 1"
    ).fetchone():
        for item in world.execute(
            "SELECT * FROM usage_logs WHERE trace_id IN (SELECT trace_id FROM turn_traces"
            + where
            + ") ORDER BY id",
            args,
        ):
            ledger[item["trace_id"]].append(mr.ledger_row(item, keys))
    for r in world.execute(
        "SELECT trace_id,account_scope_id,group_scope_id,status,trace_json,"
        "started_at,finished_at FROM turn_traces" + where + " ORDER BY rowid DESC",
        args,
    ):
        a, g = r["account_scope_id"], r["group_scope_id"]
        if (a, g) not in pairs:
            continue
        uid = r["trace_id"]
        raw = mr.parse(r["trace_json"])
        calls = mr.turn_calls(raw, keys, ledger.get(uid, ()))
        rows = [attempt for c in calls for attempt in c["attempts"]]
        notes = mr.obj(raw.get("notes"))
        degraded = mr.obj(notes.get("l1")).get("degraded")
        times = [mr.count(v) for v in mr.obj(raw.get("timings")).values()]
        elapsed = (
            sum(x or 0 for x in times)
            if any(times)
            else _elapsed(r["started_at"], r["finished_at"])
        )
        reason = mr.label(raw.get("reason_code"), keys)
        flags = []
        if degraded:
            flags.append("规划已降级")
        if r["status"] == "completed" and any(v["status"] == "failed" for v in rows):
            flags.append("发生过失败尝试")
        title = {
            "completed": "生成群回复",
            "cancelled": "跳过群回复",
            "failed": "群回复失败",
        }.get(r["status"], "处理群回复")
        if not raw:
            flags.append("原始追踪缺失或不可读")
        if reason and reason not in ("reply_ok", "replied", "ok"):
            flags.append(reason)
        yield _entry(
            "turn",
            uid,
            r["started_at"],
            r["status"],
            a,
            g,
            title,
            detail=" · ".join(flags),
            rows=rows,
            elapsed=elapsed,
            href=_context(uid, a, g),
            tools=mr.count(mr.obj(notes.get("web")).get("calls")),
        )


def _govern_rows(job, spec, result, keys):
    ev = mr.items(result.get("events"))
    kind = "summary" if spec.get("mode") == "member_day" else "govern"
    model = mr.label(spec.get("model"), keys)
    rows = []
    for event in ev:
        if event.get("kind") != "model":
            continue
        state = _state(event.get("status"))
        if state == "running" and job["status"] not in ("queued", "running"):
            state = "unknown"
        raw = dict(
            model=mr.label(event.get("model"),keys) or model,
            provider=mr.label(event.get("provider"),keys) or "studio-govern",
            elapsed_ms=event.get("elapsed_ms"),
            usage=mr.obj(event.get("usage")),
        )
        row = mr.record(kind, raw, keys, source="event", state=state)
        row.update(at=_clock(event.get("at")), seq=mr.count(event.get("seq")))
        rows.append(row)
    u = mr.obj(result.get("usage"))
    n = mr.count(u.get("calls")) or 0
    if n > len(rows):
        # Some pre-journal runs have only a batch total. Never split it across invented calls.
        diff = n - len(rows)
        tokens = mr.count(u.get("tokens"))
        if tokens is not None:
            tokens -= sum(r["total"] or 0 for r in rows)
        raw = dict(
            model=model,
            usage=dict(
                tokens=tokens if tokens and tokens > 0 else None,
                estimated=u.get("estimated"),
            ),
        )
        rows.append(
            mr.record(kind, raw, keys, source="summary", state="unknown", calls=diff)
        )
    return kind, rows


def _jobs(log, buckets, seen, keys):
    if not worklog.exists(log, "jobs"):
        return
    for bucket, (a, g) in buckets.items():
        for job in log.execute(
            "SELECT * FROM jobs WHERE bucket=? ORDER BY created_at DESC", (bucket,)
        ):
            uid = job["id"]
            seen.add(uid)
            spec, result = mr.parse(job["spec"]), mr.parse(job["result"])
            status = job["status"]
            if status in ("queued", "running") and job["lease"] <= int(time.time()):
                status = "partial" if result.get("finished_batches") else "failed"
            kind, rows = _govern_rows(dict(job, status=status), spec, result, keys)
            events = mr.items(result.get("events"))
            title = (
                "整理成员动态"
                if kind == "summary"
                else "本地知识体检"
                if spec.get("model") == "local"
                else "整理现有知识"
                if spec.get("mode") == "catalog"
                else "整理群消息"
            )
            detail = (
                public_text(spec.get("task"), keys)[:160]
                if isinstance(spec.get("task"), str)
                else ""
            )
            if status == "failed" and job["status"] in ("queued", "running"):
                detail = "任务中断，租约已到期"
            count = sum(e.get("kind") == "tool" for e in events) if events else None
            yield _entry(
                kind,
                uid,
                job["created_at"],
                status,
                a,
                g,
                title,
                detail=detail,
                href=f"/govern?account={a}&room={g}&run={quote(uid, safe='')}",
                rows=rows,
                tools=count,
            )


def _formal(world, rooms, owners, seen, ledger, keys, all_accounts):
    single = {g: aa[0] if len(aa) == 1 else None for g, aa in rooms.items()}
    for r in world.execute(
        "SELECT run_id,scope_id,usage_json,model_info_json,created_at,started_at,finished_at,status "
        "FROM curator_runs"
    ):
        uid, scope = r["run_id"], r["scope_id"]
        if uid in seen:
            continue
        if scope in rooms:
            a, g = single[scope], scope
        elif scope in owners:
            a, g = scope, None
        elif (
            all_accounts
            and world.execute(
                "SELECT 1 FROM scopes WHERE id=? AND scope_type='global'", (scope,)
            ).fetchone()
        ):
            a = g = None
        else:
            continue
        u, model = mr.parse(r["usage_json"]), mr.parse(r["model_info_json"])
        rows = list(ledger.get(("run", uid), ()))
        n = mr.count(u.get("llm_calls")) or 0
        if n > len(rows) or (not rows and mr.usage(u)["total"]):
            usage = mr.usage(u)
            if rows:
                usage = dict(
                    total=max(
                        0,
                        (usage["total"] or 0) - sum(row["total"] or 0 for row in rows),
                    )
                    or None,
                    estimated=usage["estimated"],
                )
            elif not usage["total"]:
                usage = {}
            rows.append(
                mr.record(
                    "govern",
                    dict(model, usage=usage),
                    keys,
                    source="summary",
                    calls=max(n - len(rows), 1),
                    state="unknown",
                )
            )
        yield _entry(
            "govern",
            uid,
            r["started_at"] or r["created_at"],
            r["status"],
            a,
            g,
            "历史整理任务",
            rows=rows,
            elapsed=mr.count(u.get("elapsed_ms")),
            tools=mr.count(u.get("tool_calls")),
            href="/curator-runs/" + quote(uid, safe=""),
        )


def _private(log, owners, audiences, keys, *, usage_only):
    for a, owner in owners.items():
        if not usage_only and worklog.exists(log, "studio_profiles"):
            for r in log.execute(
                "SELECT revision,created_at,action FROM studio_profiles WHERE owner=?",
                (owner,),
            ):
                yield _entry(
                    "profile",
                    f"v{r[0]}",
                    r[1],
                    "completed",
                    a,
                    None,
                    _ACTIONS.get(r[2], "账号设置"),
                    href=f"/assistant?account={a}#persona",
                )
        if worklog.exists(log, "studio_trials"):
            for r in log.execute(
                "SELECT id, created_at,state,meta FROM studio_trials WHERE owner=?",
                (owner,),
            ):
                meta = mr.parse(r[3])
                lab = meta.get("purpose") in ("lab","rehearsal","memo")
                g = (
                    audiences.get(meta.get("audience"))
                    if lab and isinstance(meta.get("audience"), str)
                    else None
                )
                if lab and not g:
                    continue
                kind = meta["purpose"] if lab else "trial"
                state = _state(r[2])
                if (
                    state == "running"
                    and _clock(r[1])
                    < (datetime.now(TZ) - timedelta(minutes=10)).isoformat()
                ):
                    state = "unknown"
                row = mr.record(kind, meta, keys, source="trial", state=state)
                href = (
                    f"/rooms/memo?account={a}&room={g}" if kind=="memo" else
                    f"/rehearsal?account={a}&room={g}" if kind=="rehearsal" else
                    f"/studio?account={a}&room={g}#lab"
                    if lab
                    else f"/assistant?account={a}#persona"
                )
                yield _entry(
                    kind,
                    r[0],
                    r[1],
                    state,
                    a,
                    g,
                    KINDS[kind],
                    rows=[row],
                    elapsed=row["elapsed"],
                    detail=mr.label(meta.get("reason"), keys),
                    href=href,
                )


def _system(world, keys, rooms, owners):
    for r in world.execute(
        "SELECT id,updated_at,status,job_type,attempts FROM background_jobs"
    ):
        yield _entry(
            "task",
            str(r[0]),
            r[1],
            r[2],
            None,
            None,
            _TASKS.get(r[3], "后台任务"),
            detail=f"已尝试 {r[4]} 次",
            href="/ops",
        )
    for r in world.execute(
        "SELECT a.id,a.created_at,a.target_object_id,a.action,a.to_version,o.scope_id,s.scope_type "
        "FROM audit_logs a JOIN objects o ON o.id=a.target_object_id JOIN scopes s ON o.scope_id=s.id "
        "WHERE a.actor_type!='migration'"
    ):
        scope = r["scope_id"]
        if not (scope in rooms or scope in owners or r["scope_type"] == "global"):
            continue
        g = scope if scope in rooms else None
        a = (
            scope
            if scope in owners
            else (rooms[g][0] if g and len(rooms[g]) == 1 else None)
        )
        yield _entry(
            "audit",
            str(r[0]),
            r[1],
            "completed",
            a,
            g,
            "知识变更 · " + mr.label(r[3], keys),
            detail=f"对象 #{r[2]} · v{r[4]}",
            href=f"/lineage/{r[2]}",
        )


def _entries(world, log, groups_list, accounts, query, keys):
    owners = {a["id"]: worklog.identity(world, a["id"]) for a in accounts}
    rooms = defaultdict(list)
    pairs = set()
    buckets = {}
    audiences = {}
    for row in groups_list:
        a, g = row["account"], row["room"]
        rooms[g].append(a)
        pairs.add((a, g))
        if (not query.account or query.account == a) and (
            not query.room or g == query.room
        ):
            buckets[binding(world, authorize(world, a, g))] = (a, g)
            audiences[worklog.identity(world, a, g)[1]] = g
    ledger = defaultdict(list)
    for item in world.execute(
        "SELECT * FROM usage_logs WHERE trace_id IS NULL ORDER BY id"
    ):
        run = item["curator_run_id"]
        if run:
            ledger[("run", run)].append(mr.ledger_row(item, keys, kind="govern"))
        elif not query.account and not query.room:
            yield _entry(
                "other",
                str(item["id"]),
                item["created_at"],
                "unknown",
                None,
                None,
                "独立用量记录",
                rows=[mr.ledger_row(item, keys)],
            )
    seen = set()
    if query.kind in ("", "turn"):
        yield from _turns(world, pairs, keys, query)
    if query.kind in ("", "govern", "summary"):
        if not query.usage or query.purpose in ("", "govern", "summary"):
            yield from _jobs(log, buckets, seen, keys)
        yield from _formal(world, rooms, owners, seen, ledger, keys, not query.account)
    if query.kind in ("", "trial", "profile", "lab", "rehearsal", "memo"):
        yield from _private(log, owners, audiences, keys, usage_only=query.usage)
    if not query.usage and query.kind in ("", "task", "audit"):
        yield from _system(world, keys, rooms, owners)


def _day(value):
    if not value:
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise StudioError("请选择有效的日期。") from None


class Query:
    def __init__(self, args):
        self.usage = args.get("mode") == "usage"
        if args.get("mode") not in ("logs", "usage") or set(args) - {
            "mode",
            "page",
            "account",
            "room",
            "start",
            "end",
            "purpose",
            "model",
            "provider",
            "kind",
            "status",
            "search",
            "order",
        }:
            raise StudioError("视图或筛选项无效。")
        self.page = args.get("page", 1)
        self.account = args.get("account")
        self.room = args.get("room")
        if type(self.page) is not int or not 1 <= self.page <= 100000:
            raise StudioError("页码无效。")
        if any(
            k is not None and (type(k) is not int or not 0 < k < 2**63)
            for k in (self.account, self.room)
        ):
            raise StudioError("范围无效。")
        self.start, self.end = _day(args.get("start")), _day(args.get("end"))
        if self.start and self.end and self.start > self.end:
            raise StudioError("结束日期不能早于开始日期。")
        for key, choices in [
            ("kind", KINDS),
            ("purpose", mr.PURPOSES),
            ("status", set(STATES.values()) | {"unknown"}),
            ("model", None),
            ("provider", None),
            ("search", None),
            ("order", {"time", "total", "elapsed"}),
        ]:
            value = args.get(key, "")
            if (
                not isinstance(value, str)
                or len(value) > 200
                or (value and choices and value not in choices)
            ):
                raise StudioError("筛选条件无效。")
            setattr(self, key, value.strip())
        self.search = self.search.casefold()

    def applies(self, event):
        if (
            self.account
            and event["account"] != self.account
            or self.room
            and event["room"] != self.room
        ):
            return False
        if self.kind and event["kind"] != self.kind:
            return False
        if self.search:
            text = " ".join(
                [event["title"], event["detail"], event["id"], KINDS[event["kind"]]]
                + [r[k] for r in event["rows"] for k in ("model", "provider", "reason")]
            )
            if self.search not in text.casefold():
                return False
        return True

    def date_ok(self, at):
        return not (
            self.start
            and at[:10] < self.start
            or self.end
            and (not at or at[:10] > self.end)
        )

    def select(self, event, models, providers):
        if not self.applies(event):
            return
        if self.usage:
            for i, row in enumerate(event["rows"]):
                if not row["calls"] or self.purpose and row["purpose"] != self.purpose:
                    continue
                at = row.get("at") or event["at"]
                if not self.date_ok(at):
                    continue
                if row["model"]:
                    models.add(row["model"])
                if row["provider"]:
                    providers.add(row["provider"])
                if self.provider and self.provider != row["provider"]:
                    continue
                if (
                    self.model
                    and self.model != row["model"]
                    or self.status
                    and row["status"] != self.status
                ):
                    continue
                yield dict(
                    event,
                    rows=[row],
                    at=at,
                    task_status=event["status"],
                    status=row["status"],
                    elapsed=row["elapsed"],
                    position=i + 1,
                )
        else:
            if (
                not self.date_ok(event["at"])
                or self.status
                and event["status"] != self.status
            ):
                return
            yield event


def _totals(counter):
    d = dict.fromkeys(mr.metrics([]), 0)
    d.update(counter)
    return d


class Collection:
    def __init__(self, query):
        self.query = query
        self.models = set()
        self.providers = set()
        self.totals = Counter()
        self.by_day = defaultdict(Counter)
        self.purposes = defaultdict(Counter)
        self.services = defaultdict(Counter)
        self.status = Counter()
        self.kinds = Counter()
        self.found = 0
        self.first = self.last = ""
        self.heap = []

    def add(self, event):
        for item in self.query.select(event, self.models, self.providers):
            self.found += 1
            m = mr.metrics(item["rows"])
            self.totals.update(m)
            self.status[item["status"]] += 1
            self.kinds[item["kind"]] += 1
            day = item["at"][:10]
            if day:
                self.first = min(self.first or day, day)
                self.last = max(self.last, day)
                self.by_day[day].update(m)
            if self.query.usage:
                row = item["rows"][0]
                self.purposes[row["purpose"]].update(m)
                self.services[(row["model"], row["provider"])].update(m)
            item["totals"] = m
            order = self.query.order
            weight = (
                m["total"] + m["estimated"]
                if order == "total"
                else item["elapsed"]
                if order == "elapsed"
                else 0
            )
            entry = (
                weight if weight is not None else -1,
                item["at"],
                -self.found,
                item,
            )
            if len(self.heap) < self.query.page * PAGE_SIZE:
                heappush(self.heap, entry)
            else:
                heappushpop(self.heap, entry)

    def result(self):
        page = min(self.query.page, max(1, (self.found - 1) // PAGE_SIZE + 1))
        rows = [
            v[-1] for v in sorted(self.heap, reverse=True)[(page - 1) * PAGE_SIZE :]
        ]
        services = [
            dict(model=model, provider=provider, **_totals(v))
            for (model, provider), v in self.services.items()
        ]
        purposes = [dict(purpose=k, **_totals(v)) for k, v in self.purposes.items()]
        return dict(
            rows=rows,
            found=self.found,
            page=page,
            page_size=PAGE_SIZE,
            models=sorted(self.models),
            providers=sorted(self.providers),
            summary=_totals(self.totals),
            status=self.status,
            kinds=self.kinds,
            first=self.first,
            last=self.last,
            days=[dict(day=d, **_totals(self.by_day[d])) for d in sorted(self.by_day)],
            services=sorted(services, key=lambda r: -r["total"]),
            purposes=sorted(purposes, key=lambda r: -r["total"]),
        )


def activity(cfg, args):
    query = Query(args)
    keys = credentials(cfg)
    path = db_path(cfg, "paths.world_db")
    result = Collection(query)
    with open_readonly(path) as world, worklog.open_work(path) as log:
        world.execute("BEGIN")
        pairs = groups(world)
        accounts = [
            dict(id=r[0], name=public_text(r[1], keys) or f"账号 {r[0]}")
            for r in world.execute(
                "SELECT scope_id,display_name FROM accounts WHERE enabled=1 ORDER BY scope_id"
            )
        ]
        if query.account and not any(a["id"] == query.account for a in accounts):
            raise StudioError("无法查看这个账号。", 403)
        if query.room and not any(
            g["account"] == query.account and g["room"] == query.room for g in pairs
        ):
            raise StudioError("该账号与群的授权已变化，请重新选择。", 403)
        for item in _entries(world, log, pairs, accounts, query, keys):
            result.add(item)
    return dict(
        **result.result(),
        accounts=accounts,
        groups=[
            dict(
                account=g["account"], room=g["room"], name=public_text(g["name"], keys)
            )
            for g in pairs
        ],
        today=datetime.now(TZ).date().isoformat(),
        timezone="Asia/Shanghai",
    )
