"""tools.eval_report · 把影子跑结果压成一张可读的表（母文档 §18.1/§18.4）。

用法：
    python tools/eval_report.py [--in data/smoke-report.json] [--md data/eval-summary.md]

输出：
  1 每轮状态与原因码分布（「为什么没回」比「回了多少」更能说明问题）
  2 分项计时均值（gate/l0/l1/l2/l3/l4/post）
  3 回复长度与分段数分布
  4 与 v3 基线的差异（v3 的数字是抓取的既有事实，口径不同处会标注）

不做：不做质量打分。自动打分需要人设评审或 LLM 评审，属于 M2 的事；这篇只给可核对的数字。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: v3 基线（来自对 wechat-ai-bot-v3 的既有统计，见 docs/architecture/00-baseline-notes.md）
V3_BASELINE = {
    "messages": 90890,
    "prompt_chars_p50": 73555,
    "prompt_chars_p90": 129843,
    "prompt_chars_max": 234592,
    "candidates_after_filter": 1009,
    "candidates_before_filter": 5938,
    "reduction_ratio": "17%",
}


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * pct))
    return ordered[index]


def summarise(results: list[dict]) -> dict:
    latencies = [r["elapsed_ms"] for r in results if isinstance(r.get("elapsed_ms"), int)]
    replies = [len(r.get("reply") or "") for r in results]
    segments = [len(r.get("segments") or ()) for r in results]
    stage_totals: dict[str, list[int]] = {}
    for result in results:
        for stage, value in (result.get("timings") or {}).items():
            if isinstance(value, int | float):
                stage_totals.setdefault(stage, []).append(int(value))
    return {
        "items": len(results),
        "status": {
            key: sum(1 for r in results if r.get("status") == key)
            for key in ("replied", "skipped", "error")
        },
        "reasons": {
            code: sum(1 for r in results if r.get("reason_code") == code)
            for code in sorted({r.get("reason_code") or "" for r in results})
        },
        "latency_ms": {
            "p50": _percentile(latencies, 0.5),
            "p90": _percentile(latencies, 0.9),
            "max": max(latencies) if latencies else None,
        },
        "reply_chars": {
            "avg": round(statistics.fmean(replies), 1) if replies else None,
            "max": max(replies) if replies else None,
        },
        "segments": {
            "avg": round(statistics.fmean(segments), 2) if segments else None,
            "max": max(segments) if segments else None,
        },
        "stage_avg_ms": {
            stage: round(statistics.fmean(values), 1) for stage, values in sorted(stage_totals.items())
        },
    }


def render_markdown(summary: dict, model: str) -> str:
    lines = ["## 影子跑结果", "", f"模型：**{model}**｜样本：{summary['items']} 轮", ""]
    status = summary["status"]
    lines += [
        "| 状态 | 轮数 | 含义 |",
        "|---|---|---|",
        f"| replied | {status['replied']} | 真的产出了回复 |",
        f"| skipped | {status['skipped']} | 按规则不该回（准入/作用域） |",
        f"| error | {status['error']} | 该回但没成功 |",
        "",
    ]
    if summary["reasons"]:
        lines += ["| 原因码 | 轮数 |", "|---|---|"]
        lines += [f"| `{code or '(空)'}` | {count} |" for code, count in summary["reasons"].items()]
        lines += [""]
    latency = summary["latency_ms"]
    lines += [
        "| 指标 | 本系统 | v3 基线 |",
        "|---|---|---|",
        f"| 延迟 p50 | {latency['p50']} ms | 未采到（v3 没记分位） |",
        f"| 延迟 p90 | {latency['p90']} ms | — |",
        f"| 延迟 max | {latency['max']} ms | — |",
        "",
    ]
    if summary["stage_avg_ms"]:
        lines += ["分项计时（均值 ms）：" + "、".join(f"{k}={v}" for k, v in summary["stage_avg_ms"].items()), ""]
    reply = summary["reply_chars"]
    lines += [
        f"回复长度：平均 {reply['avg']} 字，最长 {reply['max']} 字；"
        f"分段数平均 {summary['segments']['avg']}，最多 {summary['segments']['max']} 段。",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="影子跑结果汇总")
    ap.add_argument("--in", dest="source", default=str(ROOT / "data" / "smoke-report.json"))
    ap.add_argument("--md", default="")
    args = ap.parse_args(argv)

    path = Path(args.source)
    if not path.is_file():
        print(f"找不到影子跑报告：{path}（先跑 tools/smoke_shadow.py）", file=sys.stderr)
        return 2
    payload = json.loads(path.read_text(encoding="utf-8"))
    results = payload.get("results", [])
    model = payload.get("summary", {}).get("model", "unknown")
    summary = summarise(results)
    summary["v3_baseline"] = V3_BASELINE
    markdown = render_markdown(summary, model)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print()
    print(markdown)
    if args.md:
        out = Path(args.md)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
        print(f"已写入：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
