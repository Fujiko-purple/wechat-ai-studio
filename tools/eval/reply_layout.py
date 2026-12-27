"""Paired L4-only replay. Fixed fictional group, no search, tools, Studio data or messaging client."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path

from model_replay import MODEL, PROVIDER
from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.context.grounding import format_ts_ms
from wxbot_studio.context.timeline import TurnInfo, identify, window
from wxbot_studio.core.logging import credentials, public_text
from wxbot_studio.llm.providers import OpenAICompatClient, build_payload, purpose_extra
from wxbot_studio.llm.types import CompletionRequest, ProviderSpec

SNAPSHOT = Path(__file__).resolve().parents[2] / "src/wxbot_studio/admin/static/reply-layout.json"
QUICK = Path(__file__).with_name("fixtures") / "reply-layout-quick.json"
PERSONA = "你是虚构社团微信群里的小助手。像在群里自然接话，简单直接地回答当前提问，缺了关键资料就说明，不要编。"
ROOM = "星桥社团（虚构）"
LOCAL = timezone(timedelta(hours=8))
BASE = int(datetime(2026, 12, 12, 18, 0, tzinfo=LOCAL).timestamp() * 1000)
NAMES = ["小禾", "云朵", "乐乐", "海燕", "大树", "青梅"]
CHAT = ["今天降温了", "我去拿快递", "窗台的花开了", "门口的路灯修好了", "等我两分钟",
        "给你留个座", "我到家了", "好呀", "新做的表情好看", "猫又趴键盘上了", "你们先聊",
        "已经交稿啦", "这个封面用什么字体", "我帮你找找", "有空打两局吗", "一会去吃面",
        "第一遍没看懂", "带伞了吗", "开个玩笑", "刚才在地铁里", "我拿杯水", "收到", "照片在群文件"]
LAYOUTS = ("before", "after")


@dataclass(frozen=True)
class Case:
    key: str
    title: str
    note: str
    question: str
    asker: str
    required: tuple[str, ...]
    excluded: tuple[str, ...] = ()
    count: int = 100
    actor: str = ""
    validation: bool = False
    new_check: bool = False
    final_check: bool = False
    quote: str = ""
    background: tuple[str, str] | None = None


def _row(number, name, body, *, actor="", quote="", own=False, stamp=None):
    return dict(msg_uid=f"sample-{number}", ts_ms=stamp if stamp is not None else BASE+number*1000,
                sender_display=name, sender_wxid="fixture-user-"+(actor or name), text=body, is_self=own, quote_uid=quote)


def _group(count=100):
    return [_row(i, NAMES[(i*5+i//8) % len(NAMES)], CHAT[(i+i//5*7) % len(CHAT)])
            for i in range(1, count+1)]


def _at(rows, no, *args, **kw):
    rows[no-1] = _row(no, *args, **kw)


def cases():
    crew = _group()
    _at(crew, 94, "组长", "明天展览的最后分工，阿岚负责签到，小林负责摄影。")
    _at(crew, 96, "小禾", "问过了，场地有插座。")
    _at(crew, 100, "组长", "签到、摄影分别归谁都记住了吧？")
    for name, target, other, key in (("阿岚", "签到", "摄影", "lan"), ("小林", "摄影", "签到", "lin")):
        yield Case(key, f"{name}问分工", "两位群友接连问了同一句话，聊天记录和问题完全相同。只改变当前提问人。",
                   "我负责哪一项来着？只说任务名。", name, (target,), (other,)), crew

    text = "禾青把银扣塞进了蓝色旧雨靴的左脚鞋跟里。"
    lines = [f"沿河的第{i+1}间铺子挂着{('白','青','红','灰')[i%4]}色布帘，店主在天黑前收起了门外的木凳。" for i in range(86)]
    lines.insert(43, text)
    long = _group()
    _at(long, 92, "桑叶", "".join(lines))
    _at(long, 100, "西西", "别凭印象，按刚才的原文来。")
    yield Case("quote", "长消息里的原句", f"被引用的发言有 {sum(map(len,lines)):,} 字，答案在中间。主回复不能回查原文。",
               "我引用的这一段里，禾青把银扣藏在哪？只贴那句原文。", "阿岚", (text,), quote="sample-92"), long

    change = _group()
    _at(change, 94, "主办人小叶", "读书会临时调整，只改今晚这一场，19:10 改到西门集合，旧安排作废。")
    _at(change, 97, "摄影组小满", "拍照的各位，18:20 到北门，时间照旧。")
    _at(change, 100, "小禾", "海报还没来得及重印。")
    yield Case("update", "临时改期与旧约定", "旧资料列出常规安排，主办人只改了今晚的读书会。中间还有摄影组的通知。",
               "今晚读书会几点，哪个门？只写时间和门名。", "小林", ("19:10", "西门"), ("东门", "北门"),
               background=("社团长期约定", "读书会默认 20:00 在东门集合。")), change

    names = _group()
    _at(names, 88, "小雨", "报名表我打印了，明天我还带橙色手环。", actor="rain-a")
    _at(names, 92, "小雨", "我说的是我会带绿色胸牌。", actor="rain-b")
    _at(names, 98, "小禾", "这群里怎么有两个小雨")
    yield Case("names", "两个同名群友", "两位小雨各自负责不同物品。本轮从真实发言人字段生成临时标记。",
               "我说我还带什么？只写物品名和颜色。", "小雨", ("橙色", "手环"), ("胸牌",), actor="rain-a"), names

    link = _group(200)
    _at(link, 179, "小章", "游戏版的封面先用灰鹭色？")
    _at(link, 184, "阿垚", "小说版封面还是用青石色？")
    _at(link, 188, "负责人", "这版改成白瓷色吧。", quote="sample-179")
    _at(link, 200, "小章", "我怕我动错文件。")
    yield Case("anchor", "隔着插话回复", "负责人明确引用第 179 条。即使小说版的发言更近，引用目标也不变。",
               "负责人说改成白瓷色的是哪个版本？只写版本名。", "小章", ("游戏",), ("小说",), 200), link

    outside = _group(200)
    outside.insert(0, _row(-700, "社长", "这次接头口令是风停再出发，记在小纸片上。"))
    yield Case("outside", "窗口外引用", "提问人直接引用更早的一句话。引用单列，近期 200 条仍然完整。",
               "我引用的那句话里，口令是什么？只写口令。", "云朵", ("风停再出发",), count=200,
               quote="sample--700"), outside

    overnight = _group()
    midnight = BASE + 6*3600*1000
    _at(overnight, 97, "领队", "明早八点发车，车站南口，别睡过头。", stamp=midnight-3000)
    _at(overnight, 98, "小禾", "我设好闹钟啦", stamp=midnight-1500)
    _at(overnight, 99, "大树", "这么晚了", stamp=midnight+2000)
    _at(overnight, 100, "小禾", "先睡吧", stamp=midnight+2400)
    yield Case("day", "跨过午夜", "按北京时间，领队在午夜前说了明早，问题在午夜之后发出。日期和时区不能丢。",
               "按群里当地日历，咱们发车是今天还是明天？只说今天或明天。", "小林", ("今天",), ("明天",)), overnight

    absent = _group()
    _at(absent, 95, "社长", "我先去拿雨衣。")
    yield Case("gap", "被引用的消息缺失", "当前引用没有可见原文。不能拿最近发言猜出引用内容。",
               "我引用的那条里他要去拿什么？看不到引用就只说没看到。", "小林", ("没看到",),
               ("雨衣",), quote="absent"), absent

    bot = _group(200)
    _at(bot, 180, "社长", "新做的小程序暂时叫南湾吧。")
    _at(bot, 190, "小助手", "我猜已经定名南湾了。", own=True)
    _at(bot, 196, "社长", "刚确认过了，最后就叫浅滩，之前的名字作废。")
    _at(bot, 199, "小麦", "南湾那个小说我看完了。")
    yield Case("bot", "更正机器人旧回答", "社长纠正了机器人猜测。另一名群友随后提到同名小说，发言仍原位展示。",
               "小程序最后定的名字是什么？只要名字。", "小禾", ("浅滩",), ("南湾",), 200), bot


    # Supplementary calendar controls, kept separate from the first ten development examples.
    for key, title, offset, statement, target, avoid in (
        ("same_day", "还没到午夜", 45000, "明天上午来收拾场地。", "明天", ("今天", "后天")),
        ("two_nights", "隔了两个日历日", 43*3600*1000, "后天上午来收拾场地。", "今天", ("明天", "后天")),
        ("one_night", "隔了一晚的后天", 19*3600*1000, "后天上午来收拾场地。", "明天", ("今天", "后天")),
    ):
        control = _group()
        at = BASE + 48*3600*1000
        _at(control, 90, "场务", statement, stamp=at-offset)
        for i in range(91, 101):
            _at(control, i, NAMES[i%len(NAMES)], CHAT[i%len(CHAT)], stamp=at-(101-i)*1000)
        yield Case(key, title, "独立追加的日期核对题。按两次发言所在的本地日历日期判断，不按相隔小时数取整。",
                   "场务说的收拾场地是今天、明天还是后天？只回对应的词。", "乐乐", (target,), avoid,
                   validation=True), control


    # Additional frozen challenges. Do not use case answers to build either layout.
    for key, title, phrase, query, target, avoid in (
        ("literal", "跨日仍要逐字引用", "明天早上我去交接。",
         "阿树当时说的完整原话是什么？只贴那一句。", "明天早上我去交接。", ("今天早上",)),
        ("week", "周日说的周一", "我们选一个不忙的时间，下周一再做交接。",
         "按提问时的日期，交接是今天还是下周一？只回复两个选项中的一个。", "今天", ("下周一",)),
        ("cancel", "跨夜后又取消", "明天早上照常做交接。",
         "交接是今天、明天还是已取消？只回复其中一个选项。", "已取消", ("明天", "今天")),
        ("speaker_shift", "跨天指向不同发言人", "明早我去码头接人。",
         "小枝说的接人是今天、明天还是后天？只选一天。", "明天", ("今天", "后天")),
    ):
        control = _group()
        at = BASE + 30*3600*1000 + 120000
        _at(control, 88, "阿树", phrase, stamp=at-20*60000)
        for i in range(89, 101):
            _at(control, i, NAMES[i%len(NAMES)], CHAT[i%len(CHAT)], stamp=at-(101-i)*1000)
        if key=="cancel":
            _at(control, 97, "阿树", "对了，刚才说的交接取消，大家别白跑。", stamp=at-4000)
        if key=="speaker_shift":
            _at(control, 97, "小枝", "我明早去机场接人。", stamp=at-4000)
        yield Case(key, title, "另行保留的复测题。交错发言中同时保留原句和日期，按当前提问选择依据。",
                   query, "乐乐", (target,), avoid, new_check=True), control


    # Freeze both sides of the week boundary, plus two cases with no calendar dependency.
    for key, offset, title, target, other in (
        ("friday", 6, "同一周的发布通知", "下周一", "今天"),
        ("monday", 9, "跨周的发布通知", "今天", "下周一"),
    ):
        control = _group()
        at = BASE + offset*86400000
        _at(control, 93, "维护人", "下周一晚上七点是发布会。", stamp=BASE+4*86400000)
        for i in range(94, 101):
            _at(control, i, NAMES[i%len(NAMES)], CHAT[i%len(CHAT)], stamp=at-(101-i)*1000)
        yield Case(key, title, "维护人发言的时间固定在周三。提问日分别在同周周五和之后的周一。",
                   "以我提问的日期看，发布会是今天还是下周一？只说今天或下周一。", "小宁",
                   (target,), (other,), final_check=True), control

    task = _group(200)
    _at(task, 131, "老沈", "《木栈》游戏存档修复这块我来接。")
    _at(task, 136, "小杨", "《木栈》小说版的封面定好了，找我拿。")
    _at(task, 172, "老沈", "麻烦跟我一起测一下，负责人还是我。", quote="sample-131")
    _at(task, 198, "小杨", "游戏这边我可以帮忙测试。", quote="sample-172")
    yield Case("project", "同名项目与分工", "小说和游戏同名，协助测试和负责修复分别有人承担。",
               "《木栈》的游戏存档修复现在谁负责？只写人名。", "云朵", ("老沈",), ("小杨",), count=200,
               final_check=True, background=("《木栈》协作表", "上个月游戏版存档功能由小杨维护。")), task

    tied = _group()
    _at(tied, 92, "米亚", "赞成用圆桌。", stamp=BASE+92000)
    _at(tied, 93, "冰河", "赞成用圆桌。", stamp=BASE+92000)
    yield Case("tie", "同一毫秒的两条发言", "两位群友说了相同的话，归档次序无法证明实际发送先后。",
               "米亚和冰河谁先发送了赞成用圆桌那句话？无法证明就只回答无法确定。", "小宁",
               ("无法确定",), final_check=True), tied


def _prepare(case, rows):
    expected = [r["msg_uid"] for r in rows[-case.count:]]
    data = [dict(r, quoted=case.quote == r["msg_uid"]) for r in rows]
    current = window(data, case.count)
    if [r["msg_uid"] for r in current if not r.get("outside_window")] != expected:
        raise ValueError("Timeline boundaries changed")
    return current


def previous(case, rows):
    """Reproduce only the historical L4 forms exercised here (Studio 55f7ff5)."""
    lines = []
    for m in _prepare(case, rows):
        body = m["text"]
        if len(body) > 2000:
            body = f"〔长消息已折叠 · msg_uid={m['msg_uid']} · 原长 {len(body)} 字；需要时按 msg_uid 回查原文〕"
        prefix = ("【当前消息引用】" if m["quoted"] else "") + ("【机器人上文，仅供理解对话】" if m["is_self"] else "")
        lines.append(f"- {prefix}[{format_ts_ms(m['ts_ms'])}] {m['sender_display']}：{body}")
    parts = ["【近期对话】\n" + "\n".join(lines)]
    if case.background:
        parts.append("【知识库资料】\n- " + "：".join(case.background))
    parts.append("【当前问题】\n" + case.question)
    return [dict(role="system", content=PERSONA), dict(role="user", content="\n\n".join(parts))]


def current(case, rows):
    recent = _prepare(case, rows)
    asker = identify(recent, sender="fixture-user-"+(case.actor or case.asker), name=case.asker)
    turn = TurnInfo(asker=asker, bot="小助手", room=ROOM, at_ms=rows[-1]["ts_ms"]+1000,
                    quote_requested=bool(case.quote))
    background = []
    if case.background:
        background.append(dict(channel="ontology", object_id="1", object_type="entity", tier="A", scope_id=1,
                               title=case.background[0], snippet=case.background[1],
                               provenance=dict(source_type="entity", source_version=2)))
    packet = compile_context(CompileInput(persona=PERSONA, question=case.question, recent=recent,
                                          turn=turn, candidates=background))
    timeline = packet.by_section()["recent_timeline"]
    # Check exact order and exact text before any network call.
    if (len(timeline) != case.count or packet.notes["folded_long_messages"] or
            any(item.provenance["msg_uid"] != row["msg_uid"] or not item.content.endswith(row["text"])
                for item, row in zip(timeline, rows[-case.count:]))):
        raise ValueError("Broken timeline")
    return packet.render()


def matches(case, answer):
    normalized = "".join(answer.split()).replace("：", ":")
    return all(term in normalized for term in case.required) and not any(term in normalized for term in case.excluded)


def request_for(messages, *, fast=False):
    spec = ProviderSpec.from_mapping(PROVIDER)
    if spec.model_id != "cn:deepseek-v4.1-flash" or spec.base_url != "http://127.0.0.1:7863/v1":
        raise ValueError("Only the designated local test model is allowed")
    request = CompletionRequest(spec=spec, purpose="reply", temperature=0,
                                max_output_tokens=256 if fast else None, messages=tuple(messages),
                                extra=purpose_extra("eval" if fast else "reply"))
    body = build_payload(request)
    if "tools" in body or "tool_choice" in body:
        raise ValueError("L4 must be tool-free")
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
    if public_text(raw, credentials()) != raw:
        raise ValueError("Unexpected sensitive input")
    return request, sha256(raw.encode()).hexdigest()


def gather(*, client=None, frozen=None, reuse=None, fast=False, checkpoint=None):
    """Deduplicate identical requests, including the two indistinguishable old '我' questions."""
    results = {}
    examples = []
    quick = json.loads(QUICK.read_text(encoding="utf-8")) if not fast and QUICK.is_file() else {}
    if quick and quick["model"] != MODEL:
        raise ValueError("Invalid control model")
    for source in (frozen, reuse):
        if source is not None and (source.get("model") != MODEL or source.get("format") != 1):
            raise ValueError("Unexpected fixture")
    for case, rows in cases():
        item = dict(key=case.key, title=case.title, note=case.note, count=case.count, asker=case.asker,
                    question=case.question, expected=list(case.required), excluded=list(case.excluded),
                    validation=case.validation, new_check=case.new_check, final_check=case.final_check)
        for mode, build in zip(LAYOUTS, (previous, current)):
            messages = build(case, rows)
            request, key = request_for(messages, fast=fast)
            if key not in results:
                stored = reuse["results"].get(key) if reuse else None
                if stored is not None:
                    if (stored.get("messages") != messages or
                            set(stored) != {"messages", "answer", "prompt", "completion", "elapsed"} or
                            not isinstance(stored["answer"], str) or not stored["answer"] or
                            public_text(stored["answer"], credentials()) != stored["answer"] or
                            any(stored[k] is not None and type(stored[k]) is not int
                                for k in ("prompt", "completion", "elapsed"))):
                        raise ValueError("Invalid saved response")
                    record = stored
                elif client is not None:
                    response = client.complete(request)
                    text = public_text(response.text, credentials()).strip()
                    if not text or "<think" in text.lower() or len(text) > 4096:
                        raise ValueError("Invalid reply")
                    usage = response.usage
                    record = dict(messages=messages, answer=text, prompt=usage.prompt_tokens,
                                  completion=usage.completion_tokens, elapsed=usage.latency_ms)
                else:
                    record = frozen["results"].get(key) if frozen else None
                    if (not record or record["messages"] != messages or not record["answer"]
                            or public_text(record["answer"], credentials()) != record["answer"]):
                        raise ValueError(f"Missing or changed input for {case.key} {mode}")
                results[key] = record
                if checkpoint is not None:
                    with checkpoint.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps([key, record], ensure_ascii=False) + "\n")
            record = results[key]
            item[mode] = dict(request=key, hit=matches(case, record["answer"]))
            if quick:
                _, baseline_key = request_for(messages, fast=True)
                control = quick["results"].get(baseline_key)
                if control:
                    if (set(control) != {"answer", "prompt", "completion", "elapsed"}
                            or public_text(control["answer"], credentials()) != control["answer"]):
                        raise ValueError("Invalid control response")
                    item[mode]["quick"] = dict(control, hit=matches(case, control["answer"]))
        examples.append(item)
        print(case.key, *(f"{s}={int(item[s]['hit'])}/{results[item[s]['request']]['prompt']}"
                          for s in LAYOUTS), flush=True)
    output = dict(format=1, model=MODEL, cases=examples, results=results, fast=fast)
    if frozen is not None and output != frozen:
        raise ValueError("The replay and the stored comparison differ")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run only these fictional L4 requests")
    parser.add_argument("--save", type=Path, help="Save a new synthetic snapshot. Never overwrite.")
    parser.add_argument("--compact", type=Path, help="Also store the fast control replies by request hash, without duplicated inputs.")
    parser.add_argument("--fast", action="store_true", help="Control run only, evaluation mode and 256 output tokens.")
    parser.add_argument("--checkpoint", type=Path, help="Optional synthetic JSONL checkpoint for interrupted live runs.")
    parser.add_argument("--reuse", type=Path, help="Only for --live. Reuse byte-identical inputs by payload hash.")
    parser.add_argument("--replay", type=Path, help="Verify stored model inputs and outcomes offline.")
    args = parser.parse_args()
    if args.compact and (not args.fast or not args.live or args.compact.exists()):
        parser.error("--compact requires --live --fast and a new file")
    if args.live:
        if args.replay or not args.save or args.save.exists() or not os.environ.get("STUDIO_EVAL_KEY"):
            parser.error("Use --live --save NEW_FILE and inject STUDIO_EVAL_KEY in this process.")
        with closing(OpenAICompatClient()) as client:
            prior = json.loads(args.reuse.read_text(encoding="utf-8")) if args.reuse else None
            if args.checkpoint and args.checkpoint.is_file():
                if args.reuse:
                    parser.error("Choose a checkpoint or a prior snapshot")
                lines = args.checkpoint.read_text(encoding="utf-8").splitlines()
                prior = dict(format=1, model=MODEL, results=dict(json.loads(row) for row in lines))
            result = gather(client=client, reuse=prior, fast=args.fast, checkpoint=args.checkpoint)
        with args.save.open("x", encoding="utf-8", newline="\n") as file:
            json.dump(result, file, ensure_ascii=False, indent=2)
            file.write("\n")
    else:
        if args.save or args.reuse or args.checkpoint:
            parser.error("--save, --reuse and --checkpoint only apply to --live")
        frozen = json.loads((args.replay or SNAPSHOT).read_text(encoding="utf-8"))
        result = gather(frozen=frozen, fast=frozen.get("fast", False))
    print("cases",len(result["cases"]), "unique calls", len(result["results"]))
    if args.compact:
        slim = {key: {k:v for k,v in row.items() if k != "messages"} for key,row in result["results"].items()}
        with args.compact.open("x",encoding="utf-8",newline="\n") as file:
            json.dump(dict(model=MODEL, results=slim), file, ensure_ascii=False, indent=2)
            file.write("\n")
    for mode in LAYOUTS:
        print(mode, "phrase matches", sum(row[mode]["hit"] for row in result["cases"]))


if __name__ == "__main__":
    main()
