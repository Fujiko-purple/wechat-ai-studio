"""One-shot, aggregate-only replay of a newly arrived group tail. No listener, sender or publication."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time as day_time, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]
from build_text_index import verify_snapshot
from run_admin import _configured_gateway, _find_text_copy

from wxbot_studio.access.ingest import ingest_messages
from wxbot_studio.access.wechat_io import V3MessageSource, map_v3_row
from wxbot_studio.core.config import load_config, deep_merge
from wxbot_studio.curator import manifest, runner, workspace
from wxbot_studio.curator.shadow import ENDPOINT, MODEL, PERSONA, Loopback, Refused
from wxbot_studio.curator.manual import Manual
from wxbot_studio.llm.providers import OpenAICompatClient
from wxbot_studio.pipeline import gate
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn
from wxbot_studio.search import indexer
from wxbot_studio.runtime.isolated import copy_database as _backup
from wxbot_studio.storage import db

MAX_ROWS = 10000
TASK = (
    "按原顺序核对本批新增群消息，先查旧知识，再判断是否有值得以后查回的稳定内容、作品原文或明确更正。"
    "不要把机器人回答、转发、一次性请求、猜测、已经过期的约定当成新事实。显示名不证明作者身份。"
    "没有可靠增量可以不建草稿。若有，引用直接依据，查重并用不同自然问法核对。"
    "旧领域和标签仅作线索，不因为名字相同就合并。不要提交或发布。"
)


@dataclass
class Snapshot:
    cfg: object
    scope: object
    rows: list
    stats: dict
    aliases: tuple
    room_key: str
    owner_key: str


def _period(cfg, day, before=None):
    tz = ZoneInfo(cfg.get("app.timezone", "Asia/Shanghai") or "Asia/Shanghai")

    def midnight(d):
        return int(datetime.combine(d, day_time.min, tzinfo=tz).timestamp() * 1000)

    start = midnight(day)
    end = min(midnight(day + timedelta(days=1)), int(time.time() * 1000))
    if before is not None:
        if before.tzinfo is not None:
            raise Refused("截止时刻需使用配置时区的本地时间。")
        end = min(end, int(datetime.combine(day, before, tzinfo=tz).timestamp() * 1000))
    if end <= start:
        raise Refused("不能抽取未来日期。")
    return start, end


def _tail(world, cfg, scope, begin, end):
    account, room = scope.account_scope_id, scope.group_scope_id
    name, owner = world.execute(
        "SELECT display_name,subject_wxid FROM accounts WHERE scope_id=?", (account,)
    ).fetchone()
    group = world.execute(
        "SELECT wx_group_id FROM groups WHERE scope_id=?", (room,)
    ).fetchone()[0]
    last = world.execute(
        "SELECT max(ts_ms) FROM messages WHERE group_scope_id=?", (room,)
    ).fetchone()[0]
    if not all((owner, name, group, last)) or int(last) >= end:
        raise Refused("该群尚无可核对的存档起点，或指定日期未超出原存档。")
    path = cfg.path("v3.db_path")
    if not path or not path.is_file() or path.samefile(cfg.path("paths.world_db")):
        raise Refused("需要与 Studio 独立的只读消息源。")
    fresh = []
    with V3MessageSource(path) as feed:
        if (
            feed.readonly_report.get("uri_mode") != "ro"
            or feed.readonly_report.get("query_only") != 1
        ):
            raise Refused("消息源必须只读。")
        feed.conn.execute("BEGIN")
        reached = False
        for chunk in feed.iter_since(last // 1000, group_id=group, after_uid=""):
            for row in chunk:
                if row["group_id"] != group or bool(row["is_own"]) != (
                    row["sender"] == owner
                ):
                    raise Refused("群或当前账号的身份不一致，已停止。")
                if int(row["ts"]) * 1000 >= end + 1000:
                    reached = True
                    break
                # On a replay, a late sync may have an early speech time but was not yet in the feed.
                if int(row["created_at"] or 0) * 1000 >= end:
                    continue
                item = map_v3_row(row, group_scope_id=room)
                if item["ts_ms"] < last or item["ts_ms"] >= end:
                    continue
                if any(
                    note.startswith("uid_group_mismatch:")
                    for note in item["identity_notes"]
                ):
                    raise Refused("消息标识与群范围不符。")
                if (
                    item["ts_ms"] == last
                    and world.execute(
                        "SELECT 1 FROM messages WHERE msg_uid=? AND group_scope_id=?",
                        (item["msg_uid"], room),
                    ).fetchone()
                ):
                    continue
                fresh.append(dict(item, is_own=int(row["is_own"])))
                if len(fresh) > MAX_ROWS:
                    raise Refused("本次增量过多，未截断资料，需先核对存档进度。")
            if reached:
                break
        if feed.conn.total_changes:
            raise Refused("消息源必须保持只读。")
    fresh.sort(key=lambda msg: msg["ts_ms"])
    return fresh, (name,), group, owner


def _index_new(archive, index, fresh):
    # Both connections point to files created in this invocation's private temporary directory.
    with closing(db.connect(archive)) as world, closing(db.connect(index)) as ix:
        outcome = ingest_messages(world, fresh)
        if outcome.inserted != len(fresh) or outcome.conflict or outcome.failed:
            raise Refused("临时重放发生身份冲突、重复或未完全入库，未调用模型。")
        high = world.execute(
            "SELECT coalesce(max(seq),0) FROM outbox_events"
        ).fetchone()[0]
        ix.execute("BEGIN")
        for r in fresh:
            result = indexer.upsert_message_doc(
                ix,
                **{k: r[k] for k in ("msg_uid", "group_scope_id", "ts_ms", "content")},
            )
            if result != "inserted":
                raise Refused("消息与检索副本已有重复，终止试验。")
        ix.execute("UPDATE index_meta SET value=? WHERE key='synced_seq'", (str(high),))
        ix.commit()
    verify_snapshot(archive, index)


@contextmanager
def snapshot(cfg, account, room, day, *, text_copy=None, before=None):
    begin, end = _period(cfg, day, before)
    source = cfg.path("paths.world_db")
    with closing(db.connect(source, readonly=True)) as original:
        scope = manifest.authorize(original, account, room)
        binding = workspace.binding(original, scope)
    if text_copy is None:
        text_copy, _ = _find_text_copy(source)
    else:
        verify_snapshot(source, text_copy)
    with tempfile.TemporaryDirectory(prefix="studio-shadow-") as tmp:
        folder = Path(tmp).resolve()
        archive, index = folder / "world.db", folder / "index.db"
        _backup(source, archive)
        _backup(text_copy, index)
        with closing(db.connect(archive, readonly=True)) as world:
            current = manifest.authorize(world, account, room)
            if workspace.binding(world, current) != binding:
                raise Refused("准备快照时范围发生变化。")
            fresh, names, group, owner = _tail(world, cfg, current, begin, end)
        if not fresh:
            raise Refused("该范围内没有新增消息，未调用模型。")
        _index_new(archive, index, fresh)
        picked = [r for r in fresh if r["ts_ms"] >= begin]
        if not picked:
            raise Refused("指定日期没有新增消息。")
        cfg = replace(
            cfg,
            raw=deep_merge(
                cfg.raw,
                dict(
                    paths=dict(world_db=str(archive), index_db=str(index)),
                    bot=dict(shadow_mode=True, send_enabled=False),
                    web_search=dict(enabled=False),
                ),
            ),
        )
        stats = dict(
            new=len(fresh),
            in_day=len(picked),
            own=sum(r["is_own"] for r in picked),
            human=sum(not r["is_own"] for r in picked),
            triggered=len(triggers(picked, names)),
            media=sum(r["msg_type"] != "text" for r in picked),
            source_writes=0,
        )
        yield Snapshot(cfg, current, picked, stats, names, group, owner)


def triggers(items, names):
    return [
        r
        for r in items
        if gate.evaluate_incoming(
            r, reply_names=names, require_mention=True
        ).should_reply
    ]


def replay(shot, gatekeeper, count, window=100):
    selected = triggers(shot.rows, shot.aliases)[-count:] if count else []
    if not selected:
        raise Refused("没有新增的自然触发消息。")
    config = {
        "llm": {
            "providers": [
                dict(
                    provider="local-eval",
                    base_url=ENDPOINT,
                    model_id=MODEL,
                    api_key_env="STUDIO_EVAL_KEY",
                    context_window=1000000,
                    max_output_tokens=1400,
                    timeout_s=75,
                )
            ]
        },
        "router": {"max_output_tokens": 1024, "recent_message_count": 24},
        "context": {"recent_message_count": window},
        "reply": {"temperature": 0},
        "bot": dict(
            shadow_mode=True,
            send_enabled=False,
            require_mention=True,
            reply_names=list(shot.aliases),
        ),
        "web_search": {"enabled": False},
    }
    with (
        closing(db.connect(shot.cfg.path("paths.world_db"), readonly=True)) as w,
        closing(db.connect(shot.cfg.path("paths.index_db"), readonly=True)) as ix,
    ):
        deps = TurnDeps(
            world=w,
            index=ix,
            cfg=config,
            account_scope_id=shot.scope.account_scope_id,
            call=gatekeeper.complete,
            persona=PERSONA,
            persist_trace=False,
            web_search=None,
        )
        for msg in selected:
            before = msg["ts_ms"]
            expected = [
                r[0]
                for r in w.execute(
                    """SELECT msg_uid FROM messages
                WHERE group_scope_id=? AND ts_ms<? ORDER BY ts_ms DESC,rowid DESC LIMIT ?""",
                    (shot.scope.group_scope_id, before, window),
                )
            ][::-1]
            start = len(gatekeeper.calls)
            result = run_turn(TurnRequest(message=msg, now_ms=before), deps=deps)
            calls = gatekeeper.calls[start:]
            sections = result.packet.by_section() if result.packet else {}
            trail = sections.get("recent_timeline", [])
            recent = [r.provenance.get("msg_uid") for r in trail]
            uids = (
                {
                    r.provenance.get("msg_uid")
                    for r in result.packet.items
                    if r.provenance.get("msg_uid")
                }
                if result.packet
                else set()
            )
            for uid in uids:
                if not w.execute(
                    "SELECT 1 FROM messages WHERE msg_uid=? AND group_scope_id=? AND ts_ms<?",
                    (uid, shot.scope.group_scope_id, before),
                ).fetchone():
                    raise Refused("结果包含同刻、未来或跨群原话。")
            yield dict(
                status=result.status,
                route=result.plan.route if result.plan else "none",
                web_requested=bool(result.plan and result.plan.need_web),
                calls=calls,
                timeline=len(recent),
                expected=len(expected),
                ordered=expected == recent,
                decision=(
                    result.trace.notes.get("recall", {}).get("decision")
                    if result.trace
                    else None
                ),
                needs=len(result.plan.needs or []) if result.plan else 0,
                candidates=result.candidates,
                additional=sum(
                    len(v) for k, v in sections.items() if k == "ontology_assets"
                ),
                reply_chars=len(result.reply.text) if result.reply else 0,
                sent=0,
                source_writes=w.total_changes + ix.total_changes,
            )
        if w.total_changes or ix.total_changes:
            raise Refused("回放只允许只读查询。")


def govern(shot, gatekeeper, day, *, max_jobs=4, batches=4, screen=False):
    account, room = shot.scope.account_scope_id, shot.scope.group_scope_id
    visit = Manual(shot.cfg, llm=runner._provider(gatekeeper), spawn=lambda fn: fn())
    args = dict(
        account=account,
        room=room,
        mode="range",
        task=TASK,
        model=MODEL,
        depth="extended",
        batches=batches,
        start=day.isoformat(),
        end=day.isoformat(),
        verify_drafts=True,
        screen=screen,
    )
    for _ in range(max_jobs):
        pre = visit.request("preview", args)
        if not pre["selected"]:
            return
        run = visit.request("start", dict(args, token=pre["token"], consent=True))
        row = visit.request("detail", dict(account=account, room=room, id=run["id"]))
        actions = Counter(
            e["tool"] for e in row["events"] if e.get("tool") and e["status"] == "ok"
        )
        decisions = Counter()
        for finding in row["findings"]:
            decisions.update(finding.get("screen", {}))
        yield dict(
            status=row["status"],
            screening=dict(decisions),
            withheld=sum("withheld" in f for f in row["findings"]),
            selected=pre["selected"],
            processed=row["processed"],
            remaining=row["remaining"],
            batches=row["finished_batches"],
            usage=row["usage"],
            drafts=len(row["drafts"]),
            classes=len(row["classes"]),
            discarded=len(row["discarded"]),
            actions=dict(actions),
            errors=sum(e["status"] == "error" for e in row["events"]),
            checkpoint=bool(row["recovery"]),
        )
        if (
            row["status"] != "partial"
            or not row["remaining"]
            or not row["processed_parts"]
            or row.get("recovery")
        ):
            return
        args.update(parent=run["id"], resume=True)


def _emit(event, values):
    print(json.dumps(dict(event=event, **values), ensure_ascii=False), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--room", type=int, required=True)
    p.add_argument("--day", type=date.fromisoformat, required=True)
    p.add_argument(
        "--before",
        type=day_time.fromisoformat,
        help="当日截止时间（不含），按配置时区。",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="同意本次向指定本机反代提交所选资料。默认只核对增量。",
    )
    p.add_argument("--configured-gateway", action="store_true")
    p.add_argument(
        "--turns",
        type=int,
        default=0,
        choices=range(0, 11),
        help="最近自然触发轮次。不会发往群聊。",
    )
    p.add_argument("--window", type=int, default=100, choices=(100, 150, 200))
    p.add_argument(
        "--govern",
        action="store_true",
        help="在临时副本整理该日期的全部消息（含原存档同日内容）。",
    )
    p.add_argument("--max-jobs", type=int, default=4, choices=range(1, 9))
    p.add_argument(
        "--screen",
        action="store_true",
        help="群消息治理先做语义筛查，长期草案先核对直接证据。",
    )
    args = p.parse_args(argv)
    if args.screen and not args.govern:
        p.error("--screen 只能用于明确启用的群消息治理。")
    if bool(args.turns or args.govern) != args.live or (
        args.configured_gateway and not args.live
    ):
        p.error("模型试验须同时指定 --live 和 --turns 或 --govern。")
    try:
        cfg = load_config()
        if args.live and args.configured_gateway and not _configured_gateway(cfg):
            raise Refused("请核对 Studio 本机网关配置。")
        if args.live and not os.environ.get("STUDIO_EVAL_KEY"):
            raise Refused("尚未配置本机网关。")
        failed = False
        with snapshot(
            cfg, args.account, args.room, args.day, before=args.before
        ) as shot:
            _emit("static_check", shot.stats)
            if args.live:
                with closing(
                    OpenAICompatClient(
                        client=httpx.Client(trust_env=False, follow_redirects=False)
                    )
                ) as client:
                    pinned = Loopback(client, shot, cfg)
                    if args.turns:
                        for result in replay(shot, pinned, args.turns, args.window):
                            _emit("turn", result)
                            failed |= (
                                result["status"] != "replied"
                                or not result["ordered"]
                                or result["calls"] != ["router", "reply"]
                                or not result["reply_chars"]
                            )
                    if args.govern:
                        done = False
                        for result in govern(
                            shot,
                            pinned,
                            args.day,
                            max_jobs=args.max_jobs,
                            screen=args.screen,
                        ):
                            _emit("catalogue_review", result)
                            done = (
                                result["status"] == "completed"
                                and not result["remaining"]
                            )
                        failed |= not done
        print("临时副本已清除。没有发送群消息，没有提交正式提案。")
        return 1 if failed else 0
    except Refused as exc:
        print(str(exc), file=sys.stderr)
    except Exception as exc:
        # Errors from identities, file systems and providers can contain identifiers or secrets.
        print(
            "未完成临时回放，未发送群消息。请检查范围、配置、快照和本机服务。",
            type(exc).__name__,
            file=sys.stderr,
        )
    return 2


if __name__ == "__main__":
    sys.exit(main())
