"""核对有序长帖与当前目录。只发现可复查的差异，不认定作者、合并对象或写入正式库。"""

from __future__ import annotations

from collections import Counter, defaultdict

from ..core.message_text import visible
from ..context.numbered import MAX_PAUSE_MS, MIN_POST, order_number
from ..ontology.members import nickname_key
from ..ontology.draft_policy import digest
from ..ontology import draft_policy
from . import drafts, trials
from .discussions import _compact, _excerpts
from .manifest import Problem

MATCHED = frozenset(("exact", "format", "repeat", "revision"))
LABELS = {
    "exact": "原文相同",
    "format": "排版差异",
    "repeat": "相邻片段重复",
    "revision": "另有差异",
    "missing": "目录缺项",
    "archived": "已有停用记录",
    "uncertain": "需要核对",
    "conflict": "序号有冲突",
}


def repeated_chars(source, stored):
    """只有逐一去掉完整的相邻重复区间后与整份对照文字相等，才统计重复字符。"""
    i = j = 0
    surplus = len(stored) - len(source)
    if surplus <= 0:
        return 0
    skips = 0
    while i < len(source):
        if j >= len(stored):
            return 0
        if source[i] == stored[j]:
            i += 1
            j += 1
            continue
        if skips >= 64:
            return 0
        resume = stored.find(source[i : i + 48], j + 1, j + min(j, surplus) + 49)
        if (
            resume < 0
            or resume - j > j
            or stored[j:resume] != stored[2 * j - resume : j]
        ):
            return 0
        j = resume
        skips += 1
    if j < len(stored) and (
        len(stored) - j > j or stored[j:] != stored[2 * j - len(stored) : j]
    ):
        return 0
    return surplus


def classify(body, stored):
    if body == stored:
        return "exact", 0
    left, right = _compact(body), _compact(stored)
    if not left or not right:
        return "uncertain", 0
    if left == right:
        return "format", 0
    # 一小段相同可能是引文、题记或同系列作品。分散的多处相同也只用于排查。
    samples = set(_excerpts(left))
    if len(samples) < 3 or sum(s in right for s in samples) * 2 < len(samples):
        return "uncertain", 0
    repeated = repeated_chars(left, right)
    return ("repeat", repeated) if repeated else ("revision", 0)


def _streams(world, room):
    # 这是结构核对，不按问号、关键词或主题猜测群友问题。没有稳定身份的转贴不能自动串在一起。
    seen = {}
    for row in world.execute(
        """SELECT m.msg_uid,m.ts_ms,m.group_scope_id,m.sender_wxid,m.sender_name,m.msg_type,m.content,m.quote_uid
           FROM messages m WHERE m.group_scope_id=? AND m.msg_type='text' AND m.ts_ms>0
           AND m.sender_wxid<>'' AND length(m.content)>=?
           AND NOT EXISTS (SELECT 1 FROM accounts a JOIN account_groups ag ON a.scope_id=ag.account_scope_id
                           WHERE ag.group_scope_id=m.group_scope_id AND m.sender_wxid=a.subject_wxid)
           ORDER BY m.ts_ms,m.rowid""",
        (room, MIN_POST),
    ):
        who = row["sender_wxid"]
        if (
            nickname_key(who, row["sender_name"])
            or visible(row["content"]).kind != "plain"
        ):
            continue
        number = order_number(row["content"])
        if number is None or not 1 <= number <= 1000000:
            continue
        run = seen.setdefault(who, [])
        if run and (
            not 0 < row["ts_ms"] - run[-1][1]["ts_ms"] <= MAX_PAUSE_MS
            or number <= run[-1][0]
        ):
            if len(run) >= 2:
                yield run
            seen[who] = run = []
        run.append((number, row))
    yield from (run for run in seen.values() if len(run) >= 2)


def review(inv, work):
    if (
        type(work) is not int
        or work not in inv.rows
        or inv.rows[work]["kind"] != "work"
        or inv.rows[work]["scope_id"] != inv.scope.group_scope_id
    ):
        raise Problem("只可核对本群可见的有序知识。", 404)
    world = inv.world
    room = inv.scope.group_scope_id
    active = defaultdict(list)
    retired = set()
    for row in world.execute(
        """SELECT c.object_id,c.order_no,c.content,o.version,o.status
        FROM chapters c JOIN objects o ON c.object_id=o.id
        WHERE c.work_object_id=? AND c.scope_id=? AND o.scope_id=? ORDER BY c.order_no,c.object_id""",
        (work, room, room),
    ):
        if row["status"] != "active":
            retired.add(row["order_no"])
        elif row["object_id"] in inv.rows:
            active[row["order_no"]].append(row)
    if not active:
        return []
    reports = []
    for posts in _streams(world, room):
        rows = []
        for n, msg in posts:
            docs = active.get(n, ())
            single = docs[0] if len(docs) == 1 else None
            if single:
                status, repeated = classify(msg["content"], single["content"])
            elif docs:
                status, repeated = "conflict", 0
            else:
                status, repeated = ("archived" if n in retired else "missing"), 0
            rows.append(
                dict(
                    order=n,
                    source=msg,
                    stored=single,
                    status=status,
                    repeated=repeated,
                    eligible=False,
                )
            )
        strong = {r["order"] for r in rows if r["status"] in MATCHED}
        if len(strong) < 2 or len(strong) * 2 < len(rows):
            continue
        reports.append(rows)
    # 同一候选序号有多份长帖时不替管理员选择版本。已有目录只看，不提供覆盖动作。
    missing = Counter(
        row["order"] for rows in reports for row in rows if row["status"] == "missing"
    )
    for rows in reports:
        strong = {r["order"] for r in rows if r["status"] in MATCHED}
        for row in rows:
            n = row["order"]
            if (
                row["status"] != "missing"
                or not {n - 1, n + 1} <= strong
                or missing[n] != 1
            ):
                continue
            # 其它序号或其它组卷下已经有这份正文，要先核对身份，不从缺号直接推断应当新增。
            other = world.execute(
                "SELECT content FROM chapters WHERE scope_id=?", (room,)
            )
            row["eligible"] = not any(
                classify(row["source"]["content"], doc[0])[0] in MATCHED
                for doc in other
            )
    return sorted(
        reports,
        key=lambda r: (
            -sum(item["status"] in MATCHED for item in r),
            -r[-1]["source"]["ts_ms"],
        ),
    )


def stamp(inv, work, rows):
    return digest(
        [
            inv.binding,
            work,
            inv.rows[work]["version"],
            [
                [
                    r["order"],
                    digest(dict(r["source"])),
                    digest(dict(r["stored"])) if r["stored"] else None,
                    r["status"],
                    r["eligible"],
                ]
                for r in rows
            ],
        ]
    )


def proposal(inv, work, rows, number):
    """只在原库重新核对过的连续编号两侧有依据时组装隔离试验。"""
    by_number = {r["order"]: r for r in rows}
    if type(number) is not int or not by_number.get(number, {}).get("eligible"):
        raise Problem("缺少两侧依据、存在其他版本或原条目仍在，不能试补。", 409)
    post = by_number[number]["source"]

    def sample(order, part):
        text = by_number[order]["source"]["content"]
        start = len(text) * part // 4
        return text[start : start + 36].strip()

    return drafts.prepare(
        inv.world,
        inv.scope,
        dict(
            kind="chapter",
            action="create_object",
            fields=dict(
                title=f"第 {number:02d} 章",
                content=post["content"],
                work_object_id=work,
                order_no=number,
            ),
            evidence=[post["msg_uid"]],
            reason="在连续发出的有序原帖中核对目录缺项。作者、标题和所属版本待人工确认。",
            positives=[sample(number, 1), sample(number, 2)],
            negatives=[sample(number - 1, 2), sample(number + 1, 2)],
        ),
        allowed_uids={post["msg_uid"]},
    )


def compare(inv, index, work, version, number):
    for rows in review(inv, work):
        if stamp(inv, work, rows) != version:
            continue
        draft = proposal(inv, work, rows, number)
        check = trials.compare(
            inv.world,
            index,
            inv.scope,
            draft,
            before_ms=rows[-1]["source"]["ts_ms"] + 1,
        )
        if check["status"] == "unavailable":
            raise Problem("未能核实来源或索引，无法试补。", 409)
        return dict(
            status=check["status"],
            summary=check["summary"],
            tests=[
                {
                    k: row[k]
                    for k in (
                        "positive",
                        "before",
                        "after",
                        "before_evidence",
                        "after_evidence",
                    )
                }
                for row in check["cases"]
            ],
        )
    raise Problem("原帖或知识版本已变化，请重新核对。", 409)


def replay(inv, index, work, version, recent, choose, *, selected=None):
    """只核对选中批次的实际发言，不保存模型输入或回写正文。"""
    rows = next((r for r in review(inv, work) if stamp(inv, work, r) == version), None)
    if not rows:
        raise Problem("原帖或知识版本已变化，请重新核对。", 409)
    if len(rows) > 300 or type(recent) is not int or recent not in (100, 150, 200):
        raise Problem("请检查批次大小及前文条数。")
    last = rows[-1]["source"]
    room = inv.scope.group_scope_id
    if selected is not None:
        if selected["ts_ms"] <= last["ts_ms"] or selected["group_scope_id"] != room:
            raise Problem("这句话早于原帖整理完成，不能提前使用后面的原帖。", 409)
        candidates = [selected]
    else:
        candidates = inv.world.execute(
            "SELECT * FROM messages WHERE group_scope_id=? AND sender_wxid=? AND ts_ms>? AND ts_ms<=? "
            "AND msg_type='text' ORDER BY ts_ms,rowid",
            (room, last["sender_wxid"], last["ts_ms"], last["ts_ms"] + 20 * 60 * 1000),
        )
    samples = []
    for m in candidates:
        text = choose(m)
        if text:
            samples.append((m, text))
        if len(samples) == 24:
            break
    if not samples:
        raise Problem(
            "原话过长、已脱敏或不可用于复测。"
            if selected is not None
            else "本次抽样没有找到适合的发言。可以改选后来的任意群友原话。"
        )
    missing = []
    cleaned = []
    for r in rows:
        if r["eligible"]:
            missing.append(proposal(inv, work, rows, r["order"]))
        if r["status"] == "repeat":
            # 只在副本中试用完整原帖，绝不用推算出来的区间去截断或拼接正式原文。
            cleaned.append(
                draft_policy.change(
                    inv.world,
                    inv.scope.account_scope_id,
                    room,
                    action="update_object",
                    kind="chapter",
                    target=r["stored"]["object_id"],
                    fields={"content": r["source"]["content"]},
                    evidence=[r["source"]["msg_uid"]],
                )
            )
    edits = {"gap": missing, "clean": cleaned}
    try:
        results = trials.replay_changes(
            inv.world,
            index,
            inv.scope,
            edits,
            [r["source"] for r in rows],
            samples,
            work,
            recent,
            show_material=selected is not None,
        )
    except (trials._Unavailable, ValueError, RuntimeError, KeyError):
        raise Problem(
            "无法核实原帖、权限或全文索引。本次未生成复测结果。", 409
        ) from None
    return dict(
        posts=len(rows),
        missing=len(missing),
        cleaned=len(cleaned),
        window=recent,
        rows=results,
    ), samples
