"""A persistent, isolated Studio practice room. All initial content is fictional.

Only a new room with --live or --reply-demo may request the model. Reopening never
replays a task. Never load the normal Studio config, database or index.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "src")]

from governance import sample, seed_projects, VIEW_REQUEST
from three_days import seed, REQUEST, STAMP, DAY
from model_replay import PROVIDER
from build_text_index import build
from run_admin import _ask_gateway_key
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.admin.security import AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.curator import manual
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db, schema_world

SCOPE = {"account": 2, "room": 3}
PREFIX = "practice-"
ACCOUNT = "studio-fictional-room"
ROOM = "星桥创作社"
WORLD = "world.db"
JOURNAL = "world.db.govern.db"
INDEX = "index.db"


def _seed(w, ix):
    """Only called on the fresh temporary synthetic evaluation fixture."""
    stamp = schema_world.utc_now_iso()
    w.execute(
        "UPDATE accounts SET account_id=?,display_name='演练账号' WHERE scope_id=2",
        (ACCOUNT,),
    )
    w.execute(
        "UPDATE groups SET name=?,wx_group_id='practice-room' WHERE scope_id=3", (ROOM,)
    )
    w.execute("UPDATE groups SET name='隔离检查群' WHERE scope_id=4")
    w.execute(
        "UPDATE messages SET content='读书会那天我会晚到一刻钟。' WHERE msg_uid='empty'"
    )
    w.execute("UPDATE messages SET sender_name='岚' WHERE sender_wxid='a'")
    w.execute("UPDATE messages SET sender_name='安' WHERE sender_wxid='b'")
    w.execute("DELETE FROM curator_runs WHERE charter_version='test'")
    seed(w, ix)
    project, lag, term, spec, party, _ = seed_projects(w)
    people = {}
    for wxid, name, profile in (
        ("a", "岚", "写作和关卡设计，在整理港口故事。"),
        ("b", "安", "参与社团读书会与原型测试。"),
        ("c", "乐", "喜欢种植，最近在记录阳台的茉莉。"),
    ):
        oid = repo.create_object(
            w, "member", 1, dict(wxid=wxid, display_name=name, profile_summary=profile)
        )
        people[wxid] = oid
        w.execute(
            "INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,updated_at) VALUES(3,?,?,?)",
            (oid, name, stamp),
        )

    def add(kind, **fields):
        return repo.create_object(w, kind, 3, fields)

    test = add(
        "entity",
        canonical_name="雾汀内测",
        entity_type="测试反馈",
        domain="雾汀",
        summary="游戏开发小组测试双人模式时，两人同时进门，二号控制器会持续震动三秒。",
    )
    patch = add(
        "entity",
        canonical_name="门槛触发器",
        entity_type="原型排错",
        domain="雾汀",
        summary="雾汀游戏开发的双人联调中，门槛触发器会重复发送开门事件。",
    )
    garden = add(
        "entity",
        canonical_name="木棉手记",
        entity_type="观察记录",
        domain="阳台",
        summary="阳台小组的茉莉换盆第二天，叶尖变黄，边缘卷曲。",
    )
    boat = add(
        "work",
        title="雾港来信",
        author_object_id=people["a"],
        overview="未寄出的信随一条旧船，逆着潮水回到雾港。",
    )
    echo = add(
        "work",
        title="海图边缘",
        author_object_id=people["b"],
        overview="从高处重新绘制一张群岛地图的旅行札记。",
    )

    def chapter(parent, name, n, content):
        return add(
            "chapter",
            title=name,
            order_no=n,
            work_object_id=parent,
            content=content,
            char_count=len(content),
        )

    first = chapter(
        boat,
        "旧码头",
        1,
        "钟声停了，风才从旧码头吹进来。岑舟拣起一张被潮水泡软的废票，背面写着三个字，等我回。",
    )
    second = chapter(
        boat,
        "回声",
        2,
        "海面还没亮，岸边的渔民已经开始点名。岑舟把回信缝进灰帆下摆。太阳升起时，只有那条船向着雾里去。",
    )
    other = chapter(
        echo,
        "回声",
        1,
        "从山顶上看，海水从两座岛之间穿过去，像一条细细的白线。我们把这个位置标成回声。",
    )
    ferry = add(
        "entity",
        canonical_name="岑舟",
        entity_type="角色",
        domain="雾港来信",
        summary="雾港来信中的船员，没能在开船前赶上邮差。",
    )

    def evidence(uid, sender, body, *objects):
        offset = w.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        w.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at) VALUES(?,3,?,?,?,?,?)",
            (
                uid,
                sender,
                {"a": "岚", "b": "安", "c": "乐"}[sender],
                body,
                STAMP - 2 * DAY + offset * 60000,
                stamp,
            ),
        )
        for oid in objects:
            w.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence',?)",
                (oid, uid, stamp),
            )

    evidence(
        "coop",
        "b",
        "今天雾汀内测，双人同时进门会让二号控制器连续震动三秒。门槛触发器会重复发开门事件。",
        test,
        patch,
    )
    evidence("garden", "c", "茉莉换盆后第二天叶尖变黄了，边缘也开始打卷。", garden)
    evidence("book", "a", "我的新故事叫《雾港来信》，船员岑舟错过了邮差。", boat, ferry)
    evidence("draft1", "a", "第一章《旧码头》，岑舟在票背看到了等我回三个字。", first)
    evidence(
        "draft2",
        "a",
        "《雾港来信》第二章《回声》原句，岑舟把回信缝进灰帆下摆。",
        second,
    )
    evidence(
        "island",
        "b",
        "我的《海图边缘》是旅行札记，第一章写的是群岛之间叫回声的地方。",
        echo,
        other,
    )
    evidence("prototype", "a", "风廊是我们正在做的解谜原型。", project)
    evidence("feedback", "b", "风廊内测发现跳跃输入偶尔有延迟。")
    evidence("queue", "a", "渡口每轮待测关卡排队，大家就叫排船。", term)
    evidence("design", "a", "我把《渡口关卡设计》的第二关结构草案写好了。", spec)
    for left, relation, right in (
        (test, "related_to", patch),
        (lag, "belongs_to", project),
        (term, "belongs_to", spec),
        (ferry, "appears_in", first),
        (ferry, "appears_in", second),
        (boat, "related_to", echo),
        (test, "related_to", lag),
        (spec, "mentions", term),
        (people["b"], "mentions", test),
    ):
        w.execute(
            "INSERT INTO links(src_object_id,relation,dst_object_id,created_at) VALUES(?,?,?,?)",
            (left, relation, right, stamp),
        )
    return dict(
        project=project,
        lag=lag,
        term=term,
        spec=spec,
        party=party,
        test=test,
        patch=patch,
        garden=garden,
    )


def _views(cfg, ids):
    def save(
        name,
        desc,
        terms,
        positive,
        negative,
        *,
        key="",
        version=0,
        group="domain",
        layout="cards",
    ):
        data = dict(
            SCOPE,
            key=key,
            version=version,
            definition=dict(
                name=name,
                description=desc,
                match={"any": terms},
                group_by=group,
                layout=layout,
                fields=["summary", "category", "domain", "sources"],
            ),
            checks=dict(positive=positive, negative=negative),
        )
        preview = dispatch(cfg, "preview", data)
        return dispatch(cfg, "save", dict(data, token=preview["token"]))["key"]

    good = [ids[k] for k in ("project", "lag", "term", "spec", "test", "patch")]
    bad = [ids["party"], ids["garden"]]
    key = save("开发资料", "早期只收风廊和渡口。", ["风廊", "渡口"], good[:4], bad)
    save(
        "开发资料",
        "从原型到反馈和设计文稿，排除普通玩家邀约。",
        ["游戏开发"],
        good,
        bad,
        key=key,
        version=1,
    )
    save(
        "协作模式排错",
        "双人联调的手柄与控制器异常。",
        ["雾汀"],
        [ids["test"], ids["patch"]],
        bad,
        layout="list",
    )
    save(
        "园艺观察",
        "阳台小组的换盆与养护记录。",
        ["木棉手记"],
        [ids["garden"]],
        [ids["test"]],
        layout="timeline",
    )
    save(
        "海港故事与手稿",
        "两部作品、章节与角色，关注同名的回声。",
        ["雾港来信", "海图边缘", "旧码头", "回声", "岑舟"],
        [],
        [ids["test"]],
        group="kind",
    )
    return key


def _config(folder, port):
    return Config(
        raw={
            "app": dict(
                environment="practice", name="Studio 演练库", timezone="Asia/Shanghai"
            ),
            "admin": dict(host="127.0.0.1", port=port),
            "llm": dict(providers=[dict(PROVIDER)]),
            "bot": dict(shadow_mode=True, send_enabled=False, reply_names=["小助手"],
                        require_mention=True, persona="你是星桥创作社的小助手。用简洁的中文作答，引用作品时区分原文和推测。"),
            "router": dict(max_output_tokens=1024, recent_message_count=24),
            "context": dict(recent_message_count=5),
            "paths": dict(
                world_db=str(folder / WORLD),
                index_db=str(folder / INDEX),
                backup_dir=str(folder / "backups"),
            ),
        },
        sources=(),
        base_dir=folder,
    )


def _root(parent):
    parent = Path(parent).absolute()
    if (
        parent.resolve() != parent
        or "wechat-ai-bot-v3" in (s.casefold() for s in parent.parts)
        or any(s in str(parent) for s in ("#", "?", "%"))
    ):
        raise ValueError("演练目录不正确。")
    return parent


def reopen(parent, name, port=8893):
    parent = _root(parent)
    if not re.fullmatch("practice-[a-z0-9_]{8}", name):
        raise ValueError("请填演练库的目录名，不能指定文件或其他路径。")
    folder = parent / name
    if folder.resolve() != folder:
        raise ValueError("不能通过目录链接打开演练。")
    for filename in (WORLD, JOURNAL, INDEX):
        path = folder / filename
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("找不到独立的演练文件。")
    with closing(db.connect(folder / WORLD, readonly=True)) as w:
        if not w.execute(
            "SELECT 1 FROM accounts a JOIN account_groups ag ON ag.account_scope_id=a.scope_id "
            "JOIN groups g ON g.scope_id=ag.group_scope_id WHERE a.scope_id=2 AND g.scope_id=3 AND "
            "a.account_id=? AND g.wx_group_id='practice-room'",
            (ACCOUNT,),
        ).fetchone():
            raise ValueError("这份数据不属于演练库。")
    return _config(folder, port)


def _task(m, req, label):
    preview = m.request("preview", req)
    job = m.request("start", dict(req, token=preview["token"], consent=True))
    result = m.request("detail", dict(SCOPE, **job))
    info = dict(
        name=label,
        id=result["id"],
        state=result["status"],
        events=len(result["events"]),
        drafts=len(result["drafts"]),
        classes=len(result["classes"]),
        usage=result["usage"],
    )
    print(json.dumps(info, ensure_ascii=False), flush=True)
    return info


def _requests(test):
    return (
        (
            "试查同一句追问",
            dict(
                VIEW_REQUEST,
                object=test,
                test_target=True,
                semantic=True,
                contrast=True,
                contrast_question="那具体是什么反应？",
                contrast_contexts=[
                    "刚才说的双人联调，二号手柄出了毛病。",
                    "午饭换了家面馆，大家对新口味的评价呢？",
                ],
                task="试查雾汀内测的控制器反馈。比较同一个追问在双人联调和午饭闲聊中的不同含义。第二个正例直接问雾汀内测两人同时进门的反馈。核对原段、最终入选和误入。",
            ),
        ),
        (
            "三天后的更正",
            dict(
                REQUEST,
                depth="extended",
                verify_drafts=True,
                task="核对三天的周四读书会集合口令。发现确认的长期口令时，查旧库并提一份本群梗草案，验证问法和相近反例。后续出现撤销时，调用 supersede 撤下本任务的旧草案，给出当前有效的唯一约定。区分普通灯具闲聊。",
            ),
        ),
        (
            "重组为测试反馈主题",
            dict(
                VIEW_REQUEST,
                depth="extended",
                task="在已有开发资料中找出跨项目的内测与排错记录，组织成一个新的「联调与反馈」主题。比较已有的开发资料和协作模式排错视图，试算条件，正例包括风廊跳跃延迟、雾汀内测和门槛触发器，反例包括普通玩家邀约、没有反馈的设计文稿及游戏原型本身。给出按领域分组的可复用视图草案。",
            ),
        ),
    )


def _pinned(ids):
    original = _requests(ids["test"])[2][1]
    return dict(
        original,
        view_checks=dict(
            positive=[ids[k] for k in ("lag", "test", "patch")],
            negative=[ids[k] for k in ("project", "term", "spec", "party")],
        ),
    )


def latest(parent, port):
    """Reopen the latest practice, or make a local one on first use. No live option."""
    parent = _root(parent)
    rooms = [
        entry
        for entry in parent.glob("practice-*")
        if re.fullmatch(r"practice-[a-z0-9_]{8}", entry.name)
    ]
    if not rooms:
        return prepare(parent, port)
    name = max(rooms, key=lambda entry: entry.lstat().st_mtime_ns).name
    return reopen(parent, name, port)


def _reply_seed(world):
    """Add the fictional trigger before indexing. Never open an existing room here."""
    message = dict(
        msg_uid="demo-reply", ts_ms=STAMP + 5 * DAY, group_scope_id=3,
        sender_wxid="b", sender_name="安", msg_type="text", is_own=0,
        content="@小助手 《雾港来信》第二章《回声》里，岑舟把回信放在哪里？引用原句。",
    )
    world.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at) "
        "VALUES(:msg_uid,:group_scope_id,:sender_wxid,:sender_name,:content,:ts_ms,:created_at)",
        dict(message, created_at=schema_world.utc_now_iso()),
    )
    return message


def _reply_example(cfg, message):
    """Exactly one two-stage shadow turn in the never-served temporary fixture."""
    from wxbot_studio.admin.data_context import inspect
    from wxbot_studio.llm.providers import OpenAICompatClient
    from wxbot_studio.pipeline import preferences
    from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn
    from wxbot_studio.storage import worklog

    path=cfg.path("paths.world_db")
    if (path.parent.name!="room" or not path.parent.parent.name.startswith(".practice-")
            or cfg.get("llm.providers")!=[PROVIDER] or not cfg.flag("bot.shadow_mode") or cfg.flag("bot.send_enabled")):
        raise ValueError("只允许在尚未开放的全新演练库生成回复样例。")
    with (closing(db.connect(path)) as w, closing(db.connect(cfg.path("paths.index_db"),readonly=True)) as ix,
          closing(OpenAICompatClient()) as client):
        owner=worklog.identity(w,2)
        worklog.save(path,owner,0,"activate",dict(preferences.DEFAULTS,capture=1),"practice")
        result=run_turn(TurnRequest(message=message,now_ms=message["ts_ms"]),deps=TurnDeps(
            cfg=cfg,world=w,index=ix,account_scope_id=2,call=client,persist_trace=True))
    snapshot=inspect(cfg,dict(SCOPE,id=result.trace.trace_id))
    if (result.status!="replied" or snapshot["totals"]["calls"]!=2 or snapshot["visibility"]!="captured"
            or not snapshot["calls"][-1]["no_tools"]):
        raise ValueError("演练回复未通过检查，请核对本机模型服务。")
    print(json.dumps(dict(trace=snapshot["id"], calls=snapshot["totals"]["calls"],
                          tokens=snapshot["totals"]["total"]),ensure_ascii=False),flush=True)


def prepare(parent, port=8893, *, live=False, reply_demo=False):
    if (live or reply_demo) and not os.environ.get("STUDIO_EVAL_KEY"):
        raise ValueError("模型演练需要当前进程提供网关密钥。")
    parent = _root(parent)
    parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".practice-", dir=parent) as tmp:
        stage = Path(tmp) / "room"
        stage.mkdir()
        folder = parent / Path(tmp).name[1:]
        if folder.exists():
            raise ValueError("演练目录已存在。")
        with (
            sample() as (source, w),
            closing(db.connect(source.path("paths.index_db"))) as ix,
            closing(db.connect(stage / WORLD)) as dest,
        ):
            ids = _seed(w, ix)
            if reply_demo:
                question = _reply_seed(w)
            w.backup(dest)
        candidate = Path(build(stage)["candidate"])
        candidate.rename(stage / INDEX)
        candidate.parent.rmdir()
        cfg = _config(stage, port)
        theme = _views(cfg, ids)
        _task(
            manual.Manual(cfg, spawn=lambda fn: fn()),
            dict(
                VIEW_REQUEST, model="local", task="盘点演练资料中的同名章节和共同来源。"
            ),
            "本地盘点",
        )
        # No HTTP server runs while the fixed synthetic calls are in flight.
        if live:
            print("仅为新建的虚构演练库运行 DeepSeek 4.1 Flash。", flush=True)
            m = manual.Manual(cfg, spawn=lambda fn: fn())
            for label, req in _requests(ids["test"]):
                _task(m, req, label)
            _task(m, _pinned(ids), "固定样本复测")
        if reply_demo:
            _reply_example(cfg, question)
        stage.rename(folder)
    cfg = reopen(parent, folder.name, port)
    print(
        json.dumps(dict(practice=folder.name, view=theme), ensure_ascii=False),
        flush=True,
    )
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="本机独立演练群。不会启动微信或加载 Studio 真实配置。"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--new", action="store_true", help="新建虚构群、原话、主题与本地体检"
    )
    mode.add_argument(
        "--open", metavar="NAME", help="继续已有演练，仅填 practice- 开头的目录名"
    )
    mode.add_argument(
        "--latest",
        action="store_true",
        help="打开最近的演练目录，首次使用只创建本地资料",
    )
    parser.add_argument("--port", default=8893, type=int)
    parser.add_argument(
        "--live", action="store_true", help="只在新库运行四项真实模型演练，产生网关用量"
    )
    parser.add_argument("--reply-demo", action="store_true",
                        help="另为新建的虚构群生成一轮影子回复，调用两次本机模型，样例正文保留 1 天")
    parser.add_argument("--ask-key", action="store_true", help="在本机隐藏输入网关密钥")
    parser.add_argument("--prepare-only", action="store_true", help="准备或核对后退出")
    args = parser.parse_args(argv)
    if (args.live or args.reply_demo) and not args.new:
        parser.error("不能自动重跑已有演练。")
    if not 1024 <= args.port <= 65535:
        parser.error("请输入可用端口号。")
    if args.ask_key:
        _ask_gateway_key()
    parent = ROOT / "data"
    try:
        if args.latest:
            cfg = latest(parent, args.port)
        elif args.new:
            cfg = prepare(parent, args.port, live=args.live, reply_demo=args.reply_demo)
        else:
            cfg = reopen(parent, args.open, args.port)
        policy = AdminSecurityPolicy.from_config(cfg)
        app = create_app(cfg, policy=policy)
        if app.state.router_errors:
            raise ValueError("管理台路由未能就绪。")
    except (sqlite3.Error, OSError, ValueError, manual.Problem) as exc:
        print(
            "演练未能启动。",
            str(exc)
            if isinstance(exc, (ValueError, manual.Problem))
            else type(exc).__name__,
            file=sys.stderr,
        )
        return 1
    if args.prepare_only:
        return 0
    from wxbot_studio.admin.app import serve

    print(
        f"虚构演练库 {cfg.base_dir.name}  http://127.0.0.1:{args.port}/govern",
        flush=True,
    )
    serve(app, host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
