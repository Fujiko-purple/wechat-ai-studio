"""本地章节原话抽查。只输出汇总，不联网、不生成题库或正文文件。"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.context.grounding import resolve_scopes
from wxbot_studio.core.config import load_config
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage.db import connect


def sample(world, index, scope, work_id):
    """默认按可见正文总长度选择一部作品，按章长比例采样固定窗口。"""
    ids = tuple(scope.readable_ids())
    visible = """
        FROM chapters ch JOIN objects o ON o.id=ch.object_id
        JOIN works w ON w.object_id=ch.work_object_id JOIN objects p ON p.id=w.object_id
        WHERE p.status='active' AND o.status='active'
        AND p.scope_id IN (?,?,?) AND o.scope_id IN (?,?,?)
    """
    if work_id is None:
        row = world.execute("SELECT w.object_id " + visible +
                            " GROUP BY w.object_id ORDER BY sum(length(ch.content)) DESC, w.object_id LIMIT 1",
                            (*ids, *ids)).fetchone()
        if not row:
            raise SystemExit("未找到可抽查的作品")
        work_id = row[0]
    chapters = world.execute("SELECT ch.object_id, ch.content " + visible +
                             " AND w.object_id=? ORDER BY ch.order_no, ch.object_id",
                             (*ids, *ids, work_id)).fetchall()
    if not chapters:
        raise SystemExit("未找到可抽查的作品")
    stats = Counter(chapters=len(chapters), characters=sum(len(body) for _, body in chapters))
    before = int(time.time() * 1000)
    for oid, body in chapters:
        for pct in (15, 50, 85):
            start = len(body) * pct // 100
            quote = body[start:start+20]
            if len(quote.strip()) < 15 or sum(b.count(quote) for _, b in chapters) != 1:
                stats["skipped"] += 1
                continue
            stats["total"] += 1
            plan = SearchPlan(intent="local", standalone_query=quote)
            request = RecallRequest(plan, scope, scope.group_scope_id, before_ms=before)
            result = run_recall(request, world=world, index=index)
            packet = compile_context(CompileInput(question=quote, plan=plan, scope_set=scope,
                                                  candidates=result.candidates))
            # 只看与目标章节对应的材料。问题本身和引用了同样句子的群聊不算命中。
            hits = [c for c in result.candidates if str(c.provenance.get("parent_id")) == str(oid)]
            verified = [c for c in hits if c.provenance.get("snippet_source") == "chapters.content"]
            excerpts = [item.content for item in packet.items
                        if str(item.provenance.get("parent_id")) == str(oid)
                        and item.provenance.get("snippet_source") == "chapters.content"]
            stats["chapter_recalled"] += bool(hits)
            stats["verified_excerpt"] += bool(verified)
            stats["quote_in_candidates"] += any(quote in c.snippet for c in verified)
            stats["quote_in_context"] += any(quote in s for s in excerpts)
            stats["trimmed_quote_in_context"] += any(quote.strip() in s for s in excerpts)
            stats["errors"] += bool(result.notes.get("channel_error") or result.notes.get("source_check_error"))
    return dict(stats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=int, required=True, help="账号作用域编号")
    parser.add_argument("--group", type=int, required=True, help="群作用域编号")
    parser.add_argument("--work", type=int, help="指定作品对象编号，默认选可见正文最长的作品")
    args = parser.parse_args()
    cfg = load_config()
    with closing(connect(cfg.path("paths.world_db"), readonly=True)) as world, \
            closing(connect(cfg.path("paths.index_db"), readonly=True)) as index:
        resolved = resolve_scopes(world, account_scope_id=args.account, group_scope_id=args.group)
        if not resolved.allowed:
            raise SystemExit("未授权的账号或群")
        print(json.dumps(sample(world, index, resolved.scope_set, args.work), sort_keys=True))


if __name__ == "__main__":
    main()
