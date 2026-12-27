"""从已授权的群内原消息选题。后文单独查看，始终不进入复测输入。"""

from __future__ import annotations

from ..core.message_text import visible as message_view

from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..context.grounding import read_turn_window, resolve_scopes
from ..core.logging import credentials, public_text
from ..pipeline import preferences, turn
from ..pipeline.gate import detect_mention, is_media_only
from ..curator.discussions import LocalReview
from ..curator import ordered_sources
from ..ontology.draft_policy import DraftError
from ..curator.inventory import Inventory
from ..curator.manifest import Problem
from ..curator.workspace import Journal
from ..storage import worklog
from .data import db_path, open_readonly
from .data_studio import KINDS, StudioError, experiment

PAGE = 24
FIELDS = {
    "catalogue": {"query", "target"},
    "series": {"target"},
    "replay-series": {"target", "version", "recent", "ref", "window"},
    "test-order": {"target", "version", "number"},
    "find": {"query", "sender", "day", "page", "target", "match"},
    "open": {"ref", "recent"},
    "later": {"ref"},
    "windows": {"ref", "recent", "window"},
    "topic-runs": {"focus", "before"},
    # mode 可选：缺省兼容旧的当前草案实验；current/as_of 只读已发布正式分类。
    # 截止时点只取服务端原消息 ts_ms，不接受客户端传入 as_of_ms 或时间字段。
    "topic-preview": {"ref", "recent", "window", "run", "mode"},
    "topic-compare": {"ref", "recent", "window", "run", "mode", "ticket", "confirm"},
    "replay": {"ref", "recent", "window", "cue", "exclude"},
}
REF = re.compile(r"history-([1-9][0-9]{0,14})-([0-9a-f]{64})")
COLUMNS = (
    "msg_uid,ts_ms,group_scope_id,sender_wxid,sender_name,msg_type,content,quote_uid"
)
STRENGTH = {"name": 1, "overlap": 2, "linked": 3}
IDENTIFIERS = re.compile(r"(?i)(?:wxid_[a-z0-9_-]+|[a-z0-9_-]+@chatroom)")


def public(value, keys):
    return IDENTIFIERS.sub("〔已隐藏〕", public_text(value, keys))


def _phrase(body, key, limit):
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise StudioError("筛选文字或长度无效。")
    return value.strip()


def _number(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise StudioError("请重新选择本群或知识。")
    return value


def is_history(ref):
    return isinstance(ref, str) and bool(REF.fullmatch(ref))


def reference(scope, row):
    # 定位凭据不携带群友标识、消息 UID 或原话。消息、引用或提问人被替换会使旧题失效。
    fingerprint = worklog.digest(
        [
            scope.account_scope_id,
            scope.group_scope_id,
            *(row[k] for k in COLUMNS.split(",")),
        ]
    )
    return f"history-{row['ts_ms']}-{fingerprint}"


def original(world, scope, ref):
    match = REF.fullmatch(ref) if isinstance(ref, str) else None
    if not match:
        return None
    for row in world.execute(
        "SELECT " + COLUMNS + " FROM messages WHERE group_scope_id=? AND ts_ms=?",
        (scope.group_scope_id, int(match[1])),
    ):
        if (
            reference(scope, row) == ref
            and row["msg_type"] == "text"
            and message_view(row["content"]).spoken
        ):
            return row
    return None


def _speaker(row, subject, keys):
    own = bool(subject) and row["sender_wxid"] == subject
    return {
        "self": own,
        "sender": public(
            row["sender_name"] or ("机器人" if own else "未记录昵称"), keys
        )[:100],
    }


def _card(scope, row, subject, keys, *, limit=180, query="", via=""):
    view = message_view(row["content"])
    body = public(view.text, keys)
    speaker = _speaker(row, subject, keys)
    start = max(0, body.find(query) - 30) if query and len(body) > limit else 0
    text = (
        ("…" if start else "")
        + body[start : start + limit]
        + ("…" if start + limit < len(body) else "")
    )
    return dict(
        **speaker,
        at=row["ts_ms"],
        text=text or "〔非文字消息〕",
        via=via,
        ref=reference(scope, row)
        if not speaker["self"] and view.spoken and row["msg_type"] == "text"
        else None,
    )


def _catalogue(world, scope, payload, keys):
    q = _phrase(payload, "query", 100).casefold()
    review = LocalReview(Inventory(world, scope))
    target = _number(payload["target"]) if "target" in payload else None
    totals = {}
    children = set()
    for oid, item in review.objects.items():
        root = item["parent"] or oid
        if item["parent"]:
            children.add(root)
        totals[root] = totals.get(root, 0) + review.lengths.get(oid, 0)
    items = []
    for oid, item in review.objects.items():
        if target is not None and oid != target:
            continue
        if item["parent"] and not q and not target:
            continue
        name = item["name"].strip()
        names = [name, *review.inv.aliases.get(oid, ())]
        if q and not any(q in n.casefold() for n in names):
            continue
        if item["parent"]:
            name = "《" + review.objects[item["parent"]]["name"] + "》" + name
        size = totals.get(oid, review.lengths.get(oid, 0))
        items.append(
            dict(
                id=oid,
                ordered=oid in children,
                name=public(name, keys)[:150] or "未命名",
                kind=KINDS.get(item["kind"], "知识"),
                chars=size,
                linked=oid in review.inv.direct,
                aliases=len(review.inv.aliases.get(oid, ())),
            )
        )
    items.sort(key=lambda r: (r["name"].casefold() != q, -r["chars"], r["id"]))
    return dict(items=items[:16], total=len(items), inventory=review.overview())


def _find(world, scope, subject, payload, keys, zone):
    query, sender, day = (
        _phrase(payload, *pair)
        for pair in (("query", 100), ("sender", 80), ("day", 10))
    )
    target = payload.get("target")
    match = payload.get("match", "all")
    if match not in ("all", "overlap", "name", "linked", "prior") or (
        target is None and match != "all"
    ):
        raise StudioError("请先指定要核对的知识。")
    page = _number(payload.get("page", 1))
    if page > 100000:
        raise StudioError("页码无效。")
    sql = (
        "SELECT "
        + COLUMNS
        + " FROM messages WHERE group_scope_id=? AND ts_ms>0 AND ts_ms<1000000000000000 "
        "AND content<>'' AND (?='' OR sender_wxid<>?)"
    )
    args = [scope.group_scope_id, subject, subject]
    if day:
        try:
            picked = date.fromisoformat(day)
            if picked.isoformat() != day:
                raise ValueError
            tz = ZoneInfo(zone)
            bounds = [
                int(
                    datetime.combine(
                        picked + timedelta(days=n), time.min, tzinfo=tz
                    ).timestamp()
                    * 1000
                )
                for n in (0, 1)
            ]
        except (OSError, OverflowError, ValueError, ZoneInfoNotFoundError):
            raise StudioError("日期或时区无效。") from None
        sql += " AND ts_ms>=? AND ts_ms<?"
        args.extend(bounds)
    sql += " AND msg_type='text'"
    if sender:
        sql += " AND instr(lower(sender_name),lower(?))>0"
        args.append(sender)
    if query:
        sql += " AND (instr(lower(content),lower(?))>0 OR instr(content,'<appmsg')>0)"
        args.append(query)
    sql += " ORDER BY ts_ms DESC,rowid DESC"
    review = None
    if target is not None:
        review = LocalReview(Inventory(world, scope), target=_number(target))
    clues = dict(review.followups(subject)) if match == "prior" else None
    rows = []
    matched = 0
    for row in world.execute(sql, args):
        visible = message_view(row["content"])
        if (
            not visible.spoken
            or query
            and query.casefold() not in public(visible.text, keys).casefold()
        ):
            continue
        via = ""
        if clues is not None:
            if row["msg_uid"] not in clues:
                continue
            via = "prior"
        elif review:
            matches = review.match(row["msg_uid"], row["content"])
            if not matches or (match != "all" and match not in matches.values()):
                continue
            via = max(matches.values(), key=STRENGTH.get)
        matched += 1
        if matched <= (page - 1) * PAGE:
            continue
        card = _card(scope, row, subject, keys, query=query, via=via)
        if clues is not None:
            card["lead"] = clues[row["msg_uid"]]
        rows.append(card)
        if len(rows) > PAGE:
            break
    return dict(
        rows=rows[:PAGE],
        page=page,
        more=len(rows) > PAGE,
        target=public(review.objects[target]["name"], keys)[:120] if review else "",
    )


def _before(world, resolution, anchor, recent, zone, keys):
    if type(recent) is not int or recent not in (100, 150, 200):
        raise StudioError("请选择连续 100、150 或 200 条。")
    scope = resolution.scope_set
    rows, _, _ = read_turn_window(
        world,
        resolution,
        recent_limit=recent,
        before_ms=anchor["ts_ms"],
        trigger_msg_uid=anchor["msg_uid"],
        quote_uid=anchor["quote_uid"],
        sender_name=anchor["sender_name"],
        sender_wxid=anchor["sender_wxid"],
        zone=zone,
    )
    fingerprint = worklog.digest([reference(scope, anchor), recent, rows])
    by_id = {
        r["msg_uid"]: r
        for r in world.execute(
            "SELECT "
            + COLUMNS
            + " FROM messages WHERE group_scope_id=? AND ts_ms<? AND msg_uid IN (SELECT value FROM json_each(?))",
            (
                scope.group_scope_id,
                anchor["ts_ms"],
                worklog.encode([r["msg_uid"] for r in rows]),
            ),
        )
    }
    shown = []
    for row in rows:
        original_row = by_id.get(row["msg_uid"])
        if original_row is None:
            raise StudioError("原始消息已变化，请重新打开。", 409)
        card = _card(
            scope,
            original_row,
            resolution.account.get("subject_wxid") or "",
            keys,
            limit=10000,
        )
        card.update(
            quoted=bool(row.get("quoted")), outside=bool(row.get("outside_window"))
        )
        shown.append(card)
    return fingerprint, shown, [row["msg_uid"] for row in rows]


def _windows(cfg, world, index, resolution, anchor, recent, uids, raw):
    scope = resolution.scope_set
    account, room = scope.account_scope_id, scope.group_scope_id
    notes = {}
    profile = preferences.safe_resolve(cfg, world, account, room, notes)
    if notes.get("profile", {}).get("status") == "unavailable":
        raise StudioError("当前账号设置暂时无法核对。请刷新后重试。", 409)
    active = profile["config"] if profile else cfg
    question = detect_mention(raw, (resolution.account.get("display_name") or "",))[
        0
    ].strip()
    if not question or is_media_only(question):
        raise StudioError("这条消息没有可用于复核的文字。")
    reply, planner, summary = turn.preview_timeline(
        turn.TurnDeps(world=world, index=index, cfg=active),
        dict(anchor),
        question,
        account_scope_id=account,
        group_scope_id=room,
        reply_count=recent,
    )
    if reply != uids:
        raise StudioError("两个窗口中的原话无法对齐，请重新选择。", 409)
    # 返回页面中原有发言的位置，不能用额外的标识或文字扩展可见范围。
    return dict(
        included=[n for n, uid in enumerate(uids) if uid in planner],
        extra=len(planner.difference(uids)),
        **summary,
    )


def _result(report, keys):
    # 只返回管理台已有的可见节选与编排结果。工作库和候选标识不随正文外传。
    cards = [
        dict(
            title=public(c["title"], keys),
            body=public(c["body"], keys),
            status=c["status"],
            kind=c["kind"],
            reader=c["reader"],
            via=c["via"],
            object=c["object"],
            at=c["ts"],
        )
        for c in report["cards"]
    ]
    return dict(
        context=public(report["context"], keys),
        cards=cards,
        errors=report["errors"],
        selected=report["selected"],
        recent=report["recent"],
        elapsed=report["elapsed"],
        revised=report["revised_later"],
    )


def _series(inv, work):
    runs = ordered_sources.review(inv, work)
    result = []
    for rows in runs[:10]:
        public_rows = []
        for r in rows[:300]:
            msg = r["source"]
            stored = r["stored"]
            public_rows.append(
                dict(
                    ref=reference(inv.scope, msg),
                    order=r["order"],
                    at=msg["ts_ms"],
                    size=len(msg["content"]),
                    status=r["status"],
                    label=ordered_sources.LABELS[r["status"]],
                    repeated=r["repeated"],
                    eligible=r["eligible"],
                    object=stored["object_id"] if stored else None,
                    stored_size=len(stored["content"]) if stored else 0,
                )
            )
        result.append(
            dict(
                version=ordered_sources.stamp(inv, work, rows),
                rows=public_rows,
                count=len(rows),
                begin=rows[0]["source"]["ts_ms"],
                end=rows[-1]["source"]["ts_ms"],
            )
        )
    return dict(runs=result, total=len(runs))


def _dispatch(cfg, action, payload):
    if action not in FIELDS or set(payload) - {"account", "room"} - FIELDS[action]:
        raise StudioError("不支持的群聊回放参数。")
    a, g = (_number(payload.get(k)) for k in ("account", "room"))
    path = db_path(cfg, "paths.world_db")
    zone = cfg.get("app.timezone", "Asia/Shanghai")
    keys = credentials(cfg)
    with open_readonly(path) as world:
        world.execute("BEGIN")
        resolution = resolve_scopes(world, account_scope_id=a, group_scope_id=g)
        if not resolution.allowed:
            raise StudioError("当前账号无权查看这个群。", 403)
        scope = resolution.scope_set
        subject = resolution.account.get("subject_wxid") or ""
        if action in ("series", "test-order", "replay-series"):
            work = _number(payload.get("target"))
            inv = Inventory(world, scope)
            if action == "series":
                return _series(inv, work)
            version = payload.get("version")
            if not isinstance(version, str) or not re.fullmatch(
                "[0-9a-f]{64}", version
            ):
                raise StudioError("请先核对本批原帖。")
            with open_readonly(db_path(cfg, "paths.index_db")) as index:
                if action == "replay-series":

                    def choose(row):
                        view = message_view(row["content"])
                        if (
                            not view.spoken
                            or len(view.text) > 2000
                            or public(view.text, keys) != view.text
                            or is_media_only(view.text)
                        ):
                            return ""
                        return detect_mention(
                            view.text, (resolution.account.get("display_name") or "",)
                        )[0].strip()

                    focus = None
                    recent = payload.get("recent", 100)
                    if "ref" in payload or "window" in payload:
                        focus = original(world, scope, payload.get("ref"))
                        if not focus or subject and focus["sender_wxid"] == subject:
                            raise StudioError("原始发言不可见或有变动。", 404)
                        before, _, _ = _before(
                            world, resolution, focus, recent, zone, keys
                        )
                        if before != payload.get("window"):
                            raise StudioError("当时的前文已变化，请重新核对。", 409)
                    result, samples = ordered_sources.replay(
                        inv, index, work, version, recent, choose, selected=focus
                    )
                    for result_row, (sample, _) in zip(result["rows"], samples):
                        if focus is not None:
                            for step in ("base", "gap", "clean"):
                                report = result_row[step]
                                report["passages"] = [
                                    public(t, keys) for t in report["passages"]
                                ]
                        result_row["post"] = _card(
                            scope, sample, subject, keys, limit=180
                        )
                    return result
                return ordered_sources.compare(
                    inv, index, work, version, _number(payload.get("number"))
                )
        if action == "topic-runs":
            from . import data_topic_turn
            return data_topic_turn.batches(path, world, scope, payload, keys)
        if action == "catalogue":
            return _catalogue(world, scope, payload, keys)
        if action == "find":
            return _find(world, scope, subject, payload, keys, zone)
        anchor = original(world, scope, payload.get("ref"))
        if not anchor or subject and anchor["sender_wxid"] == subject:
            raise StudioError("本群原话已变化或不可用，请重新选择。", 404)
        if action == "later":
            rows = world.execute(
                "SELECT "
                + COLUMNS
                + " FROM messages WHERE group_scope_id=? AND ts_ms>? ORDER BY ts_ms,rowid LIMIT ?",
                (g, anchor["ts_ms"], PAGE),
            )
            return dict(
                rows=[_card(scope, row, subject, keys, limit=10000) for row in rows]
            )
        recent = payload.get("recent", 100)
        fingerprint, shown, uids = _before(
            world, resolution, anchor, recent, zone, keys
        )
        raw = message_view(anchor["content"]).text
        blocked = len(raw) > 2000 or public(raw, keys) != raw
        if action == "open":
            return dict(
                question=_card(scope, anchor, subject, keys, limit=10000),
                rows=shown,
                window=fingerprint,
                recent=recent,
                blocked=blocked,
                same=max(
                    0,
                    world.execute(
                        "SELECT count(*) FROM messages WHERE group_scope_id=? AND ts_ms=?",
                        (g, anchor["ts_ms"]),
                    ).fetchone()[0]
                    - 1,
                ),
            )
        if blocked:
            raise StudioError("原话过长或有隐藏内容，只能人工核对。")
        if fingerprint != payload.get("window"):
            raise StudioError("前文有变动，请重新打开后复测。", 409)
        cue = _phrase(payload, "cue", 60)
        exclude = _phrase(payload, "exclude", 128)
        if exclude and (cue or not exclude.isprintable() or exclude not in raw):
            raise StudioError("排除时请单独使用当前提问中出现的名称。")
        if cue and (
            len(cue) < 2 or not any(cue in r["text"] and not r["self"] for r in shown)
        ):
            raise StudioError("线索必须是已显示的前文中一段连续的群友原话。")
        with open_readonly(db_path(cfg, "paths.index_db")) as index:
            index.execute("BEGIN")
            if action in ("topic-preview","topic-compare"):
                from . import data_topic_turn
                return data_topic_turn.compare(cfg, world, index, scope, anchor, action, payload, keys)
            if action == "windows":
                return _windows(
                    cfg, world, index, resolution, anchor, recent, uids, raw
                )
            log = Journal(path)
            options = dict(recent=recent, text=raw, ai=False, compare_views=False)

            def run(*, prior=False, phrase="", omit=False):
                report = experiment(
                    world,
                    index,
                    scope,
                    resolution.account,
                    options,
                    log,
                    zone=zone,
                    original=anchor,
                    messages_only=prior,
                    cue=phrase,
                    exclusion=(exclude if omit else "") if exclude else None,
                )
                return _result(report, keys)

            excluded = run(omit=True) if exclude else None
            return dict(
                past=run(prior=True),
                current=run(),
                assisted=run(phrase=cue) if cue else None,
                excluded=excluded,
                exclude=exclude,
                cue=cue,
            )


def dispatch(cfg, action, payload):
    try:
        return _dispatch(cfg, action, payload)
    except DraftError:
        raise StudioError("原文、编号或来源未通过核对，不能试补。", 409) from None
    except Problem as err:
        raise StudioError(str(err), err.status) from None
