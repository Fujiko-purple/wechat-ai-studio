"""A confirmed per-group calendar for member notes. It never runs the curator loop."""

from __future__ import annotations
from contextlib import closing
from datetime import datetime, timedelta
import json
import re
import time
import sqlite3

from .inbox import Binding, Stale
from ..access.wechat_io import V3MessageSource, V3_COLUMNS, map_v3_row
from ..core import events
from ..curator import activity, manifest, prompt_rules, summary, workspace
from ..curator.manifest import Problem, MODEL
from ..curator import model_routes, native_tools
from ..storage import db, worklog
from ..storage.jobs import current_ms


# Per-member run limits are independent of the manual curator's depth settings.
# Plans signed before budgets were explicit retain their original token ceilings.
_DAILY_BUDGET = dict(calls=12, seconds=120, total_seconds=600, tokens=None, total_tokens=None)
_LEGACY_BUDGET = dict(calls=12, seconds=120, total_seconds=600, tokens=100_000, total_tokens=240_000)


def active(conn, bucket):
    if not worklog.exists(conn, "studio_daily_plans"):
        return None
    row = conn.execute(
        "SELECT * FROM studio_daily_plans WHERE bucket=? ORDER BY revision DESC LIMIT 1",
        (bucket,),
    ).fetchone()
    return dict(row, config=json.loads(row["config"])) if row else None


def schedules(path):
    """No work database is created during startup or an idle tick."""
    with worklog.open_work(path) as log:
        if not worklog.exists(log, "studio_daily_plans"):
            return []
        return [
            active(log, row[0])
            for row in log.execute(
                """SELECT p.bucket FROM studio_daily_plans p WHERE enabled=1 AND
               revision=(SELECT max(revision) FROM studio_daily_plans WHERE bucket=p.bucket)
               ORDER BY saved_ms"""
            )
        ]


def _date(now, tz):
    return datetime.fromtimestamp(now / 1000, tz)


def _first(now, tz, at):
    local = _date(now, tz)
    day = local.date()
    if local.strftime("%H:%M") >= at:
        day += timedelta(days=1)
    return (day - timedelta(days=1)).isoformat()


def due(plan, tz, now):
    local = _date(now, tz)
    day = (local.date() - timedelta(days=1)).isoformat()
    if (
        plan["enabled"]
        and plan["saved_ms"] <= now
        and day >= plan["config"]["first"]
        and local.strftime("%H:%M") >= plan["config"]["at"]
    ):
        return day
    return ""


def _authority(service, world, scope, people, ids, *, budget=None):
    target = Binding.select(world, scope.account_scope_id, scope.group_scope_id)
    if not ids or any(oid not in people for oid in ids):
        raise Problem("所选成员不再能以本人身份核对，请重新选择。", 409)
    stat = service.world_path.stat()
    spec = dict(mode=summary.MODE, model=MODEL,model_label=manifest.LABELS[MODEL])
    model_routes.bind_day(service,world,scope,spec)
    text = prompt_rules.attach(service, world, scope, spec)
    # A restored or swapped database must be enrolled separately, even with identical integer IDs.
    proof = worklog.digest(
        [
            "member-calendar-1" if budget is None else ["member-calendar-2", budget],
            stat.st_dev,
            stat.st_ino,
            target.signature,
            str(service.tz),
            spec.get("model_routes") or MODEL,
            summary.VERSION,
            [people[oid] for oid in ids],
            text,
        ]
    )
    return proof, prompt_rules.preview(spec, text).get("account_rule"),spec


def plan_for(service, world, scope, body, now):
    ids = body.get("members")
    at = body.get("at")
    maximum = body.get("calls")
    if not isinstance(at, str) or not re.fullmatch(
        r"([01][0-9]|2[0-3]):[0-5][0-9]", at
    ):
        raise Problem("请选择本地执行时刻。")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 200
        or any(type(key) is not int or not 0 < key < 2**63 for key in ids)
        or len(ids) != len(set(ids))
    ):
        raise Problem("请选择能核对身份的成员，每位只选一次。")
    if type(maximum) is not int or not 2 <= maximum <= 500:
        raise Problem("每天的请求上限应在 2 到 500 之间。")
    ids = sorted(ids)
    people = manifest.member_actors(world, scope)
    budget = _DAILY_BUDGET.copy()
    proof, rule, route = _authority(service, world, scope, people, ids, budget=budget)
    config = dict(
        at=at,
        calls=maximum,
        first=_first(now, service.tz, at),
        members=ids,
        proof=proof,
        budget=budget,
        **({"model_routes":route["model_routes"],"model_label":route["model_label"]} if route.get("model_routes") else {}),
    )
    report = dict(
        at=at,
        first=config["first"],
        timezone=str(service.tz),
        calls=maximum,
        budget=budget,
        people=[
            dict(member=k, name=activity.safe_text(people[k]["name"])[:80]) for k in ids
        ],
        rule=rule,
        model=route["model_label"],
    )
    return config, report


def allowed(service, world, scope, plan):
    config = plan["config"]
    if "budget" in config and not isinstance(config["budget"], dict):
        raise Problem("日程用量设置无效，请重新确认日程。", 409)
    current, _, _ = _authority(
        service,
        world,
        scope,
        manifest.member_actors(world, scope),
        config["members"],
        budget=config.get("budget"),
    )
    if current != plan["config"]["proof"]:
        raise Problem("库文件、身份、时区、模型、用量设置或近况规则有变动，请重新确认日程。", 409)


def _compare(log, bucket, revision, enabled=True):
    old = active(log, bucket)
    if (old["revision"] if old else 0) != revision or (
        enabled and (not old or not old["enabled"])
    ):
        raise Problem("日程已经改变，请重新查看。", 409)
    return old


def save(service, scope, bucket, revision, now, config=None):
    """Cancel only scheduled work when withdrawing consent. Manual jobs are independent."""
    with worklog.open_work(service.world_path, write=True) as log:
        old = _compare(log, bucket, revision, enabled=config is None)
        log.execute(
            """UPDATE jobs SET status='cancelled',lease=0,result=json_set(result,'$.summary',?)
               WHERE bucket=? AND status IN ('queued','running')
               AND id IN (SELECT job FROM studio_daily_runs WHERE bucket=? AND state='started')""",
            ("日程已更改，停止后续请求。", bucket, bucket),
        )
        log.execute(
            "INSERT INTO studio_daily_plans VALUES(?,?,?,?,?,?,?)",
            (
                bucket,
                revision + 1,
                int(config is not None),
                scope.account_scope_id,
                scope.group_scope_id,
                worklog.encode(config if config is not None else old["config"]),
                now,
            ),
        )
    events.emit(
        "成员动态",
        "已设置定时整理" if config else "已暂停定时整理",
        account=scope.account_scope_id,
        room=scope.group_scope_id,
        metrics={"版本": revision + 1},
    )
    return revision + 1


def _outcomes(service, bucket, day=None):
    with worklog.open_work(service.world_path) as log:
        if not worklog.exists(log, "studio_daily_runs"):
            return []
        sql = """SELECT r.*, j.status,j.lease,json_extract(j.result,'$.usage.calls') AS calls,
                      json_extract(j.result,'$.summary') AS summary
               FROM studio_daily_runs r LEFT JOIN jobs j ON j.bucket=r.bucket AND j.id=r.job
               WHERE r.bucket=?"""
        rows = log.execute(
            sql
            + (" AND r.day=?" if day else "")
            + " ORDER BY r.created_ms DESC,r.member"
            + ("" if day else " LIMIT 50"),
            (bucket, day) if day else (bucket,),
        )
        result = []
        for r in rows:
            state = r["state"]
            if state == "started":
                state = r["status"] or "failed"
                if state in workspace.LIVE and (r["lease"] or 0) <= time.time():
                    state = "interrupted"
            result.append(
                dict(
                    day=r["day"],
                    member=r["member"],
                    state=state,
                    job=r["job"],
                    count=r["counted"],
                    revision=r["revision"],
                    reserved=r["reserved"],
                    calls=r["calls"] if r["job"] else 0,
                    summary=activity.safe_text(r["summary"] or "")[:190],
                )
            )
        return result


def pending_source(service, world, scope, day):
    """No result may imply a complete day while the configured raw source has newer facts."""
    origin = service.cfg.path("v3.db_path")
    if not origin:
        return 0
    if not origin.is_file() or origin.samefile(service.world_path):
        return None
    room = scope.group_scope_id
    target = Binding.select(world, scope.account_scope_id, room)
    left, right = summary._window(day, service.tz, current_ms())
    existing = {
        r[0]
        for r in world.execute(
            "SELECT msg_uid FROM messages WHERE group_scope_id=? AND ts_ms>=? AND ts_ms<?",
            (room, left, right),
        )
    }
    try:
        with V3MessageSource(origin) as source:
            rows = source.conn.execute(
                "SELECT "
                + ",".join(V3_COLUMNS)
                + " FROM messages WHERE group_id=? AND ts>=? AND ts<?",
                (target.group_key, left // 1000, right // 1000),
            )
            return sum(
                map_v3_row(r, group_scope_id=room)["msg_uid"] not in existing
                for r in rows
            )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
        return None


def status(service, world, scope, bucket, now):
    with worklog.open_work(service.world_path) as log:
        plan = active(log, bucket)
    people = manifest.member_actors(world, scope)
    subjects = [
        dict(member=k, name=activity.safe_text(v["name"])[:80])
        for k, v in people.items()
    ]
    issue = ""
    if plan and plan["enabled"]:
        try:
            allowed(service, world, scope, plan)
        except (Problem, Stale) as exc:
            issue = str(exc)
    local = _date(now, service.tz)
    recent = world.execute(
        "SELECT max(ts_ms) FROM messages WHERE group_scope_id=? AND ts_ms<=?",
        (scope.group_scope_id, now),
    ).fetchone()[0]
    previous = (local.date() - timedelta(days=1)).isoformat()
    pending = pending_source(service, world, scope, previous)
    display = {k: v for k, v in plan["config"].items() if k not in ("proof","model_routes")} if plan else {}
    if plan and "budget" not in display:
        display["budget"] = _LEGACY_BUDGET.copy()
    return dict(
        pending=pending,
        previous=previous,
        enabled=bool(plan and plan["enabled"]),
        revision=plan["revision"] if plan else 0,
        plan=display,
        issue=issue,
        people=subjects,
        history=_outcomes(service, bucket),
        today=local.date().isoformat(),
        timezone=str(service.tz),
        recent=recent,
        due=due(plan, service.tz, now) if plan and not issue else "",
        available=model_routes.local_ready(service) or "member" in model_routes.available(service,world,scope),
    )


def _register(log, plan, day, member, state, *, job="", reserve=0, count=0, now):
    bucket = plan["bucket"]
    current = _compare(log, bucket, plan["revision"])
    took = log.execute(
        "SELECT coalesce(sum(reserved),0) FROM studio_daily_runs WHERE bucket=? AND day=?",
        (bucket, day),
    ).fetchone()[0]
    if took + reserve > current["config"]["calls"]:
        raise Problem("本日预留请求已达到上限。", 409)
    log.execute(
        """INSERT INTO studio_daily_runs(bucket,day,member,revision,job,state,reserved,counted,created_ms)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (bucket, day, member, plan["revision"], job, state, reserve, count, now),
    )


def _mark(service, plan, day, member, state, now, **more):
    with worklog.open_work(service.world_path, write=True) as log:
        if log.execute(
            "SELECT 1 FROM studio_daily_runs WHERE bucket=? AND day=? AND member=?",
            (plan["bucket"], day, member),
        ).fetchone():
            return
        _register(log, plan, day, member, state, now=now, **more)


def _prepare(service, world, scope, plan, day, member, now, *, local_limits):
    bucket = plan["bucket"]
    try:
        spec, batches = summary._prepare(
            service, world, scope, bucket, day, member, now
        )
    except Problem as exc:
        if exc.status == 403:
            raise
        _mark(service, plan, day, member, "needs_review", now)
        return None
    if not batches:
        _mark(service, plan, day, member, "empty", now)
        return None
    model_routes.bind_day(service,world,scope,spec)
    model_routes.same(plan["config"],spec)
    text = prompt_rules.attach(service, world, scope, spec)
    past = summary._latest(service.log, bucket, day).get(member)
    if past:
        row = service.log.get(bucket, past["id"])
        record = summary.daily_result(service, world, bucket, scope, row)
        if not record["stale"]:
            _mark(
                service,
                plan,
                day,
                member,
                "existing",
                now,
                job=past["id"],
                count=spec["selected"],
            )
            return None
    spec["budget"] = plan["config"].get("budget", _LEGACY_BUDGET).copy()
    cost = min(spec["budget"]["calls"],(len(batches)+1)*model_routes.attempts(spec))
    with worklog.open_work(service.world_path) as log:
        total = log.execute(
            "SELECT coalesce(sum(reserved),0) FROM studio_daily_runs WHERE bucket=? AND day=?",
            (bucket, day),
        ).fetchone()[0]
    if total + cost > plan["config"]["calls"]:
        _mark(service, plan, day, member, "budget", now, count=spec["selected"])
        return None
    spec["scheduled"] = plan["revision"]
    spec["task"] = spec["task"].replace("试算 ", "定时整理 ", 1)
    spec["budget"]["calls"] = cost
    if not service.llm and spec["model"] == MODEL:
        spec["budget"].update(local_limits())
    job = "gov_" + worklog.digest(["daily-1", bucket, day, member])[:32]
    if not service.log.create(
        bucket,
        job,
        spec,
        on_create=lambda log: _register(
            log,
            plan,
            day,
            member,
            "started",
            job=job,
            reserve=cost,
            count=spec["selected"],
            now=now,
        ),
    ):
        return None
    return job, prompt_rules.runtime(spec, text), batches


def tick(service, plan, *, clock=current_ms, stopping=lambda: False):
    """Execute one due plan. A concurrent manual task delays scheduling, never gets cancelled."""
    now = clock()
    day = due(plan, service.tz, now)
    if not day or stopping() or not (model_routes.local_ready(service) or plan["config"].get("model_routes")):
        return
    bucket = plan["bucket"]
    done = {r["member"] for r in _outcomes(service, bucket, day)}
    todo = [m for m in plan["config"]["members"] if m not in done]
    limits = None

    def local_limits():
        # Only probe a due, authorized run. Share this snapshot across members in this tick.
        nonlocal limits
        if limits is None:
            limits = native_tools.limits(service.cfg)
        return limits

    for member in todo:
        if stopping() or due(plan, service.tz, clock()) != day:
            return
        with worklog.open_work(service.world_path) as log:
            _compare(log, bucket, plan["revision"])
            if log.execute(
                "SELECT 1 FROM jobs WHERE bucket=? AND status IN ('running','queued') AND lease>?",
                (bucket, time.time()),
            ).fetchone():
                return
        with closing(db.connect(service.world_path, readonly=True)) as world:
            world.execute("BEGIN")
            scope = manifest.authorize(world, plan["account"], plan["room"])
            if workspace.binding(world, scope) != bucket:
                raise Problem("群身份已变，请核对。", 403)
            allowed(service, world, scope, plan)
            if pending_source(service, world, scope, day) != 0:
                return
            work = _prepare(service, world, scope, plan, day, member, now, local_limits=local_limits)
        if not work:
            continue
        job, spec, batches = work

        def verify():
            if stopping() or due(plan, service.tz, clock()) != day:
                raise Problem("服务退出或核对日期发生变化，已停止执行。", 409)
            with worklog.open_work(service.world_path) as log:
                _compare(log, bucket, plan["revision"])
            with closing(db.connect(service.world_path, readonly=True)) as world:
                allowed(service, world, scope, plan)
                if pending_source(service, world, scope, day) != 0:
                    raise Problem("本日来源有新发言尚未补入，已停止。", 409)

        with events.bind(account=plan["account"], room=plan["room"], run=job):
            events.emit(
                "成员动态",
                "开始按日核对",
                metrics={"日期": day, "条数": spec["selected"]},
            )
            summary.run(service, bucket, scope, spec, batches, job, guard=verify)
            row = service.log.get(bucket, job)
            events.emit(
                "成员动态",
                "定时核对结束",
                metrics={"状态": row["status"], "请求": row["usage"]["calls"]},
            )
