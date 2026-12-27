"""tools.build_eval_set · 从 v3 真实历史里抽取评测集（母文档 §18.3）。

用法：
    python tools/build_eval_set.py [--limit 50] [--out data/eval/questions.json]

做法（只读 v3，不改它）：
  1 找出群里 @ 到机器人的用户消息（真实提问）
  2 取它之后 120 秒内机器人的回复作为**参考回答**（v3 基线）
  3 取之前最多 6 条同群消息作为上下文（复现「他/刚才」这类回指）
  4 去重、过滤过短/过长/纯媒体，落成 JSON

为什么不用人造题：人造题测不出「回指、群梗、群友作品」这些真痛点（§0.1）。
注意：参考回答是 v3 的产物，不是标准答案；评测里只作为对照基线（§18.4）。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_V3 = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"
BOT_NAMES = ("示例助手",)

#: 太短的问题没有信息量，太长的多半是粘贴。
MIN_CHARS = 4
MAX_CHARS = 500
REPLY_WINDOW_MS = 120_000
CONTEXT_SIZE = 6


def _is_mention(content: str) -> bool:
    return any(name in content for name in BOT_NAMES)


def _media_only(content: str) -> bool:
    body = re.sub(r"\[(图片|表情|视频|语音|文件|动画表情|链接)\]", "", content or "")
    return not re.search(r"[\w\u4e00-\u9fff]", body)


def build(v3_path: Path, *, limit: int) -> dict:
    uri = "file:" + str(v3_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = 1")
    try:
        rows = conn.execute(
            "SELECT group_id, uid, ts, sender, speaker, content, is_own FROM messages ORDER BY group_id, ts, uid"
        ).fetchall()
    finally:
        conn.close()

    by_group: dict[str, list[tuple]] = {}
    for row in rows:
        by_group.setdefault(row[0], []).append(row)

    items: list[dict] = []
    skipped = {"no_reply": 0, "too_short": 0, "too_long": 0, "media": 0, "duplicate": 0}
    seen: set[str] = set()

    for group_id, group_rows in by_group.items():
        for idx, row in enumerate(group_rows):
            _gid, uid, ts, sender, speaker, content, is_own = row
            if is_own or not content or not _is_mention(content):
                continue
            text = content.strip()
            if _media_only(text):
                skipped["media"] += 1
                continue
            if len(text) < MIN_CHARS:
                skipped["too_short"] += 1
                continue
            if len(text) > MAX_CHARS:
                skipped["too_long"] += 1
                continue

            reply = None
            for follow in group_rows[idx + 1 : idx + 8]:
                if follow[3] == sender:
                    continue
                if int(follow[6]) != 1:          # 只认机器人自己的回复
                    continue
                if (follow[2] - ts) > REPLY_WINDOW_MS // 1000:
                    break
                reply = follow
                break
            if reply is None:
                skipped["no_reply"] += 1
                continue

            digest = hashlib.sha256((group_id + "|" + text).encode("utf-8")).hexdigest()[:16]
            if digest in seen:
                skipped["duplicate"] += 1
                continue
            seen.add(digest)

            context = [
                {"uid": one[1], "ts": one[2], "speaker": one[4] or one[3], "content": one[5], "is_own": int(one[6])}
                for one in group_rows[max(0, idx - CONTEXT_SIZE) : idx]
            ]
            items.append(
                {
                    "id": "q" + digest[:8],
                    "group_id": group_id,
                    "source_uid": uid,
                    "ts": ts,
                    "question": text,
                    "asker": speaker or sender,
                    "context": context,
                    "reference_answer": (reply[5] or "").strip(),
                    "reference_uid": reply[1],
                }
            )

    # 均匀取样，覆盖整个时间跨度（不只看最近）
    items.sort(key=lambda item: item["ts"])
    if limit and len(items) > limit:
        step = len(items) / float(limit)
        items = [items[int(i * step)] for i in range(limit)]

    return {
        "source": str(v3_path),
        "total_scanned": len(rows),
        "groups": len(by_group),
        "candidates": len(items),
        "skipped": skipped,
        "items": items,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从 v3 真实历史抽取 50 题评测集")
    ap.add_argument("--v3", default=str(DEFAULT_V3))
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--out", default=str(ROOT / "data" / "eval" / "questions.json"))
    args = ap.parse_args(argv)

    v3_path = Path(args.v3)
    if not v3_path.is_file():
        print(f"v3 库不存在：{v3_path}", file=sys.stderr)
        return 2

    report = build(v3_path, limit=args.limit)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {k: v for k, v in report.items() if k != "items"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"已写入：{out_path}（{report['candidates']} 题）")
    if report["candidates"] == 0:
        print("没有抽到题目：检查 BOT_NAMES 是否与实际群里的叫法一致", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
