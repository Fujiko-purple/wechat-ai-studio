"""Read-only local check of message boundaries and order. Never emits chat text, IDs or names."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.context.grounding import read_turn_window, resolve_scopes
from wxbot_studio.context.timeline import window
from wxbot_studio.core.message_text import visible
from wxbot_studio.storage.db import connect


def measure(path, *, samples=45, account=None, room=None):
    if type(samples) is not int or samples < 1:
        raise ValueError("抽样点数需为正整数。")
    totals = Counter()
    timings = []
    with closing(connect(path, readonly=True)) as w:
        w.execute("PRAGMA query_only=ON")
        w.execute("BEGIN")
        if account is None and room is None:
            pair = w.execute(
                "SELECT ag.account_scope_id,ag.group_scope_id FROM account_groups ag "
                "JOIN accounts a ON ag.account_scope_id=a.scope_id JOIN groups g ON ag.group_scope_id=g.scope_id "
                "WHERE ag.state='active' AND g.enabled=1 AND a.enabled=1 "
                "ORDER BY (SELECT count(*) FROM messages WHERE group_scope_id=g.scope_id) DESC,1,2 LIMIT 1"
            ).fetchone()
            if not pair:
                raise ValueError("没有可用的群。")
            account, room = pair
        if type(account) is not int or type(room) is not int:
            raise ValueError("需同时指定账号和群。")
        scope = resolve_scopes(w, account_scope_id=account, group_scope_id=room)
        if not scope.allowed:
            raise ValueError("账号和群不可用。")
        size = w.execute("SELECT count(*) FROM messages WHERE group_scope_id=?", (room,)).fetchone()[0]
        if not size:
            raise ValueError("所选群里没有可抽样的消息。")
        samples = min(samples, size)
        points = [1+round((size-1)*i/samples) for i in range(1, samples+1)] if size > samples else list(range(1, size+1))
        anchors = w.execute(
            "SELECT msg_uid,ts_ms,quote_uid,sender_wxid,sender_name FROM ("
            "SELECT msg_uid,ts_ms,quote_uid,sender_wxid,sender_name, "
            "row_number() OVER (ORDER BY ts_ms,rowid) AS pos FROM messages WHERE group_scope_id=?"
            ") WHERE pos IN (SELECT value FROM json_each(?)) ORDER BY pos", (room, json.dumps(points)))
        for uid, stamp, quote, actor, name in anchors:
            totals["anchors"] += 1
            expected = w.execute(
                "SELECT msg_uid,content FROM messages WHERE group_scope_id=? AND ts_ms<? AND msg_uid<>? "
                "ORDER BY ts_ms DESC,rowid DESC LIMIT 200", (room, stamp, uid)).fetchall()[::-1]
            for n in (100, 150, 200):
                start = time.perf_counter()
                rows, _, info = read_turn_window(w, scope, sender_wxid=actor, sender_name=name,
                    before_ms=stamp, trigger_msg_uid=uid, quote_uid=quote, recent_limit=n, preceding_limit=4)
                packet = compile_context(CompileInput(turn=info, recent=window(rows,n), question="本地核对"))
                packet.render()
                timings.append((time.perf_counter()-start)*1000)
                observed = packet.by_section()["recent_timeline"]
                suffix = expected[-n:]
                if ([i.provenance["msg_uid"] for i in observed] != [r[0] for r in suffix]
                        or any(i.provenance["ts_ms"] >= stamp for i in observed)
                        or any(not i.content.endswith(visible(row[1]).text) for i, row in zip(observed,suffix) if row[1].strip())
                        or packet.notes["folded_long_messages"]):
                    raise ValueError("时间线顺序、原文或可见范围校验失败。")
                totals["windows"] += 1
                totals["lines"] += len(observed)
                totals["stored_chars"] += sum(len(r[1]) for r in suffix)
                totals["display_chars"] += sum(len(visible(r[1]).text) for r in suffix)
                totals["projected"] += sum(visible(r[1]).kind != "plain" for r in suffix)
                totals["long"] += packet.notes["long_messages_preserved"]
                totals["equal_adjacent"] += packet.notes["simultaneous_neighbors"]
                totals["extra_quotes"] += packet.notes["outside_quotes"]
                totals["nickname_only"] += packet.notes["nickname_only_rows"]
                if any(i.provenance["is_asker"] and i.provenance["nickname_only"] for i in observed):
                    raise ValueError("仅昵称的发言被误标为提问人。")
        if w.total_changes or totals["anchors"] != samples:
            raise ValueError("抽样次数或只读验证失败。")
    return dict(messages=size, **totals, median_ms=round(statistics.median(timings),2),
                p95_ms=round(sorted(timings)[(len(timings)*95+99)//100-1],2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--world", type=Path, required=True, help="Studio world.db, opened read-only")
    parser.add_argument("--account", type=int)
    parser.add_argument("--room", type=int, help="Omit both scopes to check the largest authorized group.")
    parser.add_argument("--samples", type=int, default=45)
    args = parser.parse_args()
    print(json.dumps(measure(args.world, samples=args.samples, account=args.account, room=args.room)))
