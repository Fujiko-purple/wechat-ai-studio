"""tools.smoke_shadow · 影子跑（一段真实历史 → 影子回复 → 不发送）。

用法：
    python tools/smoke_shadow.py --limit 5                 # 用评测集前 5 题，走真实模型
    python tools/smoke_shadow.py --limit 5 --fake          # 同上，但用本地假模型（无网关也能跑通链路）
    python tools/smoke_shadow.py --eval data/eval/questions.json --out data/smoke-report.json

安全：**绝不发送**。本工具没有任何发送调用点，也调不到发送实现（仓库里不存在）。
诚实：报告里会标明这一轮用的是真模型还是假模型；不要把假模型的输出当效果评估。

前置：world.db 里得先有群作用域与消息（跑 tools/migrate_from_v3.py），否则准入/L0 会拿不到上下文。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _load_items(path: Path, limit: int) -> list[dict]:
    report = json.loads(path.read_text(encoding="utf-8"))
    items = report.get("items", [])
    return items[:limit] if limit else items


class FakeCall:
    """本地假模型：证明「链路通」用，输出不含任何真实语义。"""

    def __init__(self) -> None:
        self.calls = 0
        self.last_request = None

    def __call__(self, request):
        from wxbot_studio.llm.types import CompletionResult, Usage

        self.calls += 1
        self.last_request = request
        return CompletionResult(
            text="（影子假回复）我看到了这条消息，真模型未启用。",
            usage=Usage(provider="fake", model_id="fake", prompt_tokens=None, completion_tokens=None),
            spec=request.spec,
        )

    def complete(self, request):
        return self(request)


def _build_deps(cfg, world, index, *, fake: bool):
    from wxbot_studio.pipeline import turn as turnmod

    embedder = None
    try:
        from wxbot_studio.search.embedder import load_embedder

        embedder = load_embedder(cfg.path("paths.model_dir"))
    except Exception as exc:
        print(f"[warn] 嵌入模型不可用，向量通道将为空：{exc}", file=sys.stderr)

    if fake:
        call = FakeCall()
    else:
        from wxbot_studio.llm.failover import FailoverChain
        from wxbot_studio.llm.types import ProviderSpec

        specs = {}
        for raw in cfg.get("llm.providers") or []:
            spec = ProviderSpec.from_mapping(raw)
            specs[spec.name] = spec
        order = list(cfg.get("llm.failover_order") or list(specs))
        call = FailoverChain(specs, order)

    kwargs = {"world": world, "index": index, "cfg": cfg, "call": call}
    if embedder is not None:
        kwargs["embedder"] = embedder
    # 影子跑要把每一轮的 trace 落库：这是「为什么这么回」的唯一证据链（§16.1）
    kwargs["persist_trace"] = True
    try:
        deps = turnmod.TurnDeps(**kwargs)
    except TypeError:
        # 编排层没接受 persist_trace 就退回最小构造，不因为观测能力缺失而跑不起来
        kwargs.pop("persist_trace", None)
        deps = turnmod.TurnDeps(**kwargs)
    return deps, call


def _resolve_msg_uid(world, item: dict) -> tuple[str, str]:
    """把评测集里的 v3 uid 换成 world.db 里的真实 msg_uid。

    为什么必须换：评测集来自 v3，它的 uid 是 `m:<群>:<ts>:<发送者>:<hash>`；
    迁移后权威库里 `messages.msg_uid` 是 `h1:<哈希>`，v3 的那个 uid 只存在 `source_local_id` 列里。
    用错 uid 的后果不是报错，而是**Trace 静默落不了库**（persist 要求触发消息真实存在）——
    影子跑 50 轮、turn_traces 却是 0，就是这么来的。

    返回 (msg_uid, 解析方式)：resolved_by_source_local_id / direct / not_in_world。
    """
    raw = str(item.get("source_uid") or item.get("id") or "")
    if not raw:
        return "", "missing_source_uid"
    for column, tag in (("source_local_id", "resolved_by_source_local_id"), ("msg_uid", "direct")):
        try:
            row = world.execute(
                f"SELECT msg_uid FROM messages WHERE {column} = ? LIMIT 1", (raw,)
            ).fetchone()
        except Exception:
            row = None
        if row:
            return str(row[0]), tag
    return raw, "not_in_world"


def _to_message(item: dict, *, group_scope_id: int, msg_uid: str) -> dict:
    return {
        "msg_uid": msg_uid,
        "content": item.get("question", ""),
        "is_own": 0,
        "group_scope_id": int(group_scope_id),
        "sender_name": item.get("asker", ""),
        "speaker": item.get("asker", ""),
        "ts_ms": int(item.get("ts", 0)) * 1000,
        "msg_type": "text",
    }

def _count_traces(world) -> int | None:
    """落库后的 trace 条数（判「Trace 到底有没有写进去」）。"""
    try:
        return int(world.execute("SELECT COUNT(*) FROM turn_traces").fetchone()[0])
    except Exception:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="影子跑：真实历史 → 影子回复（不发群）")
    ap.add_argument("--eval", default=str(ROOT / "data" / "eval" / "questions.json"))
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--fake", action="store_true", help="用本地假模型（不调网关）")
    ap.add_argument("--out", default=str(ROOT / "data" / "smoke-report.json"))
    args = ap.parse_args(argv)

    from wxbot_studio.core.config import load_config
    from wxbot_studio.pipeline import turn as turnmod
    from wxbot_studio.storage import db as dbmod

    cfg = load_config()
    eval_path = Path(args.eval)
    if not eval_path.is_file():
        print(f"评测集不存在：{eval_path}（先跑 tools/build_eval_set.py）", file=sys.stderr)
        return 2
    items = _load_items(eval_path, args.limit)
    if not items:
        print("评测集是空的", file=sys.stderr)
        return 2

    world_path = cfg.path("paths.world_db")
    index_path = cfg.path("paths.index_db")
    world = dbmod.connect(world_path, readonly=False)  # TurnTrace 要落库
    index = dbmod.connect(index_path, readonly=True)
    results: list[dict] = []

    try:
        deps, call = _build_deps(cfg, world, index, fake=args.fake)

        # 群作用域：按 v3 的 group_id 找已迁移的 groups 行
        scope_rows = {
            str(row[0]): int(row[1])
            for row in world.execute("SELECT wx_group_id, scope_id FROM groups").fetchall()
        }
        if not scope_rows:
            print("world.db 里没有群作用域——先跑 tools/migrate_from_v3.py", file=sys.stderr)
            return 2

        for pos, item in enumerate(items, 1):
            group_scope_id = scope_rows.get(str(item.get("group_id")))
            if group_scope_id is None:
                results.append({"id": item.get("id"), "status": "error", "reason_code": "group_not_migrated"})
                continue
            msg_uid, uid_source = _resolve_msg_uid(world, item)
            message = _to_message(item, group_scope_id=group_scope_id, msg_uid=msg_uid)
            started = time.time()
            try:
                request = turnmod.TurnRequest(
                    message=message,
                    is_group=True,
                    recent_uids=frozenset(),
                    now_ms=int(message["ts_ms"]),
                )
                outcome = turnmod.run_turn(request, deps=deps)
                elapsed = int((time.time() - started) * 1000)
                reply = getattr(outcome, "reply", None)
                results.append(
                    {
                        "id": item.get("id"),
                        "status": getattr(outcome, "status", "unknown"),
                        "reason_code": getattr(outcome, "reason_code", ""),
                        "elapsed_ms": elapsed,
                        "reply": getattr(reply, "text", "") if reply is not None else "",
                        "segments": list(getattr(reply, "segments", ())) if reply is not None else [],
                        "question": item.get("question", ""),
                        "reference_answer": item.get("reference_answer", ""),
                        "usage": getattr(outcome, "usage", {}) if isinstance(getattr(outcome, "usage", {}), dict) else {},
                        "timings": getattr(outcome, "timings", {}),
                        # 召回规模是判断「检索有没有真的起作用」的第一手信息
                        "msg_uid": msg_uid,
                        "msg_uid_source": uid_source,
                        "trace_persisted": _count_traces(world),
                        "candidates": getattr(outcome, "candidates", None),
                        "recall": (getattr(outcome, "trace", None) and getattr(outcome.trace, "recall_summary", None)) or {},
                    }
                )
            except Exception as exc:
                elapsed = int((time.time() - started) * 1000)
                results.append(
                    {
                        "id": item.get("id"),
                        "status": "error",
                        "reason_code": type(exc).__name__,
                        "error": str(exc)[:300],
                        "elapsed_ms": elapsed,
                        "traceback": traceback.format_exc()[-800:],
                    }
                )
            print(f"[{pos}/{len(items)}] {results[-1]['status']:<8} {results[-1]['reason_code']:<24} {results[-1]['elapsed_ms']}ms", flush=True)
    finally:
        index.close()
        world.close()

    latencies = sorted(r["elapsed_ms"] for r in results if r.get("elapsed_ms"))
    summary = {
        "eval": str(eval_path),
        "model": "fake" if args.fake else "real",
        "items": len(results),
        "status_counts": {
            key: sum(1 for r in results if r["status"] == key)
            for key in sorted({r["status"] for r in results})
        },
        "reason_counts": {
            key: sum(1 for r in results if r["reason_code"] == key)
            for key in sorted({r["reason_code"] for r in results})
        },
        "latency_ms": {
            "p50": int(statistics.median(latencies)) if latencies else None,
            "p90": latencies[int(len(latencies) * 0.9)] if latencies else None,
            "max": max(latencies) if latencies else None,
        },
        "reply_chars": {
            "avg": round(statistics.fmean([len(r.get("reply", "")) for r in results]), 1),
            "max": max((len(r.get("reply", "")) for r in results), default=0),
        },
        "sent": 0,
        "note": "本工具没有任何发送调用点；sent 恒为 0",
    }
    payload = {"summary": summary, "results": results}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    print(f"报告已写入：{out_path}")
    return 0 if summary["status_counts"].get("error", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())