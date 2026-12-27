"""Opt-in independent receiving and bounded, permanently non-sending rehearsal."""

from contextlib import closing
from dataclasses import replace
from threading import Event, Lock, Thread
import json
import os
import sqlite3
import uuid

from ..access import channel_feed
from ..access.tail import Discontinuity
from ..core import events
from ..core.config import deep_merge
from ..core.logging import public_text, credentials
from ..curator import shadow
from ..llm.providers import OpenAICompatClient
from ..pipeline.turn import TurnDeps
from ..search.syncer import IndexSyncer
from ..storage import db, worklog
from ..storage.jobs import current_ms
from . import inbox, queue, worker, delivery


def _row(world, target):
    row = world.execute("SELECT * FROM channel_sessions WHERE group_scope_id=?", (target.room,)).fetchone()
    if row and (row["account_scope_id"] != target.account or row["binding"] != target.signature):
        raise inbox.Stale("本群接入绑定已改变，需要先核对已有进度。")
    return dict(row) if row else None


def _retire(world, room, now, reason):
    world.execute("""UPDATE runtime_receipts SET status='unknown',updated_ms=? WHERE status='attempting'
        AND turn_id IN (SELECT id FROM runtime_turns WHERE group_scope_id=? AND status='delivering')""",(now,room))
    world.execute("""UPDATE runtime_turns SET status=CASE WHEN status='delivering' THEN 'held' ELSE 'skipped' END,
        reason=?,lease_token='',lease_until_ms=0,updated_ms=?
        WHERE group_scope_id=? AND status IN ('pending','running','delivering')""",(reason,now,room))


def status(cfg, account, room):
    keys = credentials(cfg)
    with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
        target = inbox.Binding.select(world,account,room)
        if not worklog.exists(world,"channel_sessions"):
            raise ValueError("请先备份并升级 Studio 数据结构。")
        existing = world.execute("SELECT * FROM channel_sessions WHERE group_scope_id=?",(room,)).fetchone()
        if existing and existing["account_scope_id"]!=account:
            raise inbox.Stale("本群已有另一个账号的接收进度，需要先完成账号交接。")
        session=dict(existing) if existing else {}
        if session and session["binding"]!=target.signature:
            session.update(mode="stopped",state="binding_changed",note="账号名称或群授权版本已变化，请重新核对绑定后续接。")
        cursor = world.execute("SELECT * FROM runtime_channels WHERE group_scope_id=?",(room,)).fetchone()
        source = dict(ready=False,total=0,read=cursor["cursor_seq"] if cursor else 0)
        try:
            feed = channel_feed.LocalFeed(channel_feed.location(cfg),room,target.group_key,target.owner_key)
            with feed.snapshot() as conn:
                source.update(ready=True,total=conn.execute("SELECT count(*) FROM events WHERE stream=?",(feed.stream,)).fetchone()[0],
                    read=conn.execute("SELECT count(*) FROM events WHERE stream=? AND seq<=?",(feed.stream,source["read"])).fetchone()[0])
        except (OSError,ValueError,sqlite3.Error):
            pass
        counts = dict(world.execute("SELECT status,count(*) FROM runtime_turns WHERE group_scope_id=? AND account_scope_id=? GROUP BY status",(room,account)))
        turns = []
        for row in world.execute("""SELECT t.*,m.content,p.parts_json FROM runtime_turns t JOIN messages m ON m.msg_uid=t.msg_uid
            LEFT JOIN runtime_payloads p ON p.turn_id=t.id WHERE t.group_scope_id=? AND t.account_scope_id=? ORDER BY t.id DESC LIMIT 30""",(room,account)):
            parts = json.loads(row["parts_json"]) if row["parts_json"] else []
            receipts = [dict(number=r[0],kind=r[1],status=r[2]) for r in world.execute(
                "SELECT part_no,kind,status FROM runtime_receipts WHERE turn_id=? ORDER BY part_no",(row["id"],))]
            turns.append({**{k:row[k] for k in ("id","status","reason","updated_ms","created_ms","trace_id")},
                "question":public_text(row["content"],keys)[:500],
                "reply":public_text("\n".join(p["content"] for p in parts if p["kind"]=="text"),keys)[:3000],"parts":receipts,
                "can_resume":row["status"]=="held" and len(receipts)<len(parts) and all(p["status"]=="simulated" for p in receipts)})
        return dict(mode=session.get("mode","stopped"),revision=session.get("revision",0),state=session.get("state","stopped"),
            note=session.get("note", "独立收件箱尚未启用。未连接微信采集端。"),source=source,counts={k:counts.get(k,0) for k in ("pending","held","simulated","failed")},
            calls=session.get("calls",0),limit=session.get("model_limit",0),expires_ms=session.get("expires_ms",0),turns=turns)


def configure(cfg, account, room, revision, *, mode, minutes=15, limit=4, fault="normal", now=None):
    now = current_ms() if now is None else now
    if cfg.get("bot.shadow_mode") is not True or cfg.get("bot.send_enabled") is not False:
        raise ValueError("独立接入控制台只接受明确禁发配置。")
    if (mode not in ("stopped","receive","rehearse") or type(revision) is not int
            or type(minutes) is not int or not 1<=minutes<=120 or type(limit) is not int or not 1<=limit<=20
            or fault not in ("normal","ack_lost","timeout","decline")):
        raise ValueError("请选择有效的运行方式、时长和调用上限。")
    with closing(db.connect(cfg.path("paths.world_db"))) as world:
        target = inbox.Binding.select(world,account,room)
        prior = _row(world,target)
        if (prior or {}).get("revision",0) != revision:
            raise inbox.Stale("接入设置已变化，请刷新。")
        if mode != "stopped":
            path = channel_feed.location(cfg)
            channel_feed.initialize(path,target.owner_key,target.group_key)
            feed = channel_feed.LocalFeed(path,room,target.group_key,target.owner_key)
            inbox.begin(world,target,feed,now=now)
        with inbox.atomic(world):
            target.check(world)
            actual = _row(world,target)
            if (actual or {}).get("revision",0) != revision:
                raise inbox.Stale("接入设置已变化，请刷新。")
            _retire(world,room,now,"channel_mode_changed")
            world.execute("""INSERT INTO channel_sessions(group_scope_id,account_scope_id,binding,revision,mode,state,note,
                fault,model_limit,calls,expires_ms,started_ms,updated_ms) VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?)
                ON CONFLICT(group_scope_id) DO UPDATE SET revision=excluded.revision,mode=excluded.mode,state=excluded.state,
                note=excluded.note,fault=excluded.fault,
                model_limit=CASE WHEN excluded.mode='stopped' THEN channel_sessions.model_limit ELSE excluded.model_limit END,
                calls=CASE WHEN excluded.mode='stopped' THEN channel_sessions.calls ELSE 0 END,expires_ms=excluded.expires_ms,
                started_ms=CASE WHEN excluded.mode='stopped' THEN channel_sessions.started_ms ELSE excluded.started_ms END,
                updated_ms=excluded.updated_ms,owner='',lease_until_ms=0""",
                (room,account,target.signature,revision+1,mode,mode,
                 "已停止，历史进度保留。" if mode=="stopped" else "等待上游事件，仅本机接收或模拟，未连接微信采集端。",
                 fault,limit,now+minutes*60000,now,now))
    return status(cfg,account,room)


def ingest(cfg, account, room, items):
    with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
        target = inbox.Binding.select(world,account,room)
        session = _row(world,target)
        if not session or session["mode"] == "stopped":
            raise inbox.Stale("请先明确启用本群独立接收。")
        # Reject known identities with changed content before they enter the durable feed.
        for item in items if isinstance(items,list) else []:
            data = channel_feed.normalized(item,owner=target.owner_key,group_key=target.group_key,
                room=target.room,stream="preview")
            inbox._verify_local_id(world,room,data)
        return channel_feed.append(channel_feed.location(cfg),target.owner_key,target.group_key,room,items)


def recover(cfg, account, room, turn_id, expected_update, *, abandon=False, resume=False, now=None):
    if type(turn_id) is not int or type(expected_update) is not int:
        raise ValueError("请选择有效的待核对记录。")
    with closing(db.connect(cfg.path("paths.world_db"))) as world:
        target = inbox.Binding.select(world,account,room)
        now=current_ms() if now is None else now
        if abandon:
            queue.abandon(world,target,turn_id,now=now,expected_update=expected_update)
        elif resume:
            delivery.resume(world,target,turn_id,expected_update,now)
        else:
            delivery.recover(world,target,turn_id,expected_update,now)
    return status(cfg,account,room)


def rebind(cfg,account,room,revision,now=None):
    from ..access.tail import Mark
    now=current_ms() if now is None else now
    with closing(db.connect(cfg.path("paths.world_db"))) as world:
        target=inbox.Binding.select(world,account,room)
        feed=channel_feed.LocalFeed(channel_feed.location(cfg),room,target.group_key,target.owner_key)
        prior=world.execute("SELECT * FROM runtime_channels WHERE group_scope_id=?",(room,)).fetchone()
        if not prior or prior["account_scope_id"]!=account or prior["stream_id"]!=feed.stream_id:
            raise inbox.Stale("来源或账号主体已改变，不能沿用旧进度。")
        feed.page(Mark(prior["cursor_seq"],prior["cursor_key"]),Mark(prior["baseline_seq"],prior["baseline_key"]),limit=1)
        with inbox.atomic(world):
            target.check(world)
            current=world.execute("SELECT * FROM channel_sessions WHERE group_scope_id=?",(room,)).fetchone()
            if not current or current["revision"]!=revision or current["account_scope_id"]!=account:
                raise inbox.Stale("本群接入控制已改变。")
            _retire(world,room,now,"binding_reviewed")
            changed=world.execute("UPDATE runtime_channels SET binding=?,updated_ms=? WHERE group_scope_id=? AND cursor_seq=? AND cursor_key=?",
                (target.signature,now,room,prior["cursor_seq"],prior["cursor_key"])).rowcount
            if changed!=1:
                raise inbox.Stale("来源进度发生变化，请重新核对。")
            world.execute("UPDATE channel_sessions SET binding=?,revision=revision+1,mode='stopped',state='stopped',note='绑定已重新核对，旧游标保留，可重新开始接收。',owner='',lease_until_ms=0,updated_ms=? WHERE group_scope_id=?",
                (target.signature,now,room))
    return status(cfg,account,room)


class Controller:
    def __init__(self,cfg,log):
        self.cfg,self.log=cfg,log
        self.stop_event=Event()
        self.lock=Lock()
        self.thread=None
        self.owner=uuid.uuid4().hex
        self.inherited={}
        path=cfg.path("paths.world_db")
        if path and path.is_file():
            with closing(db.connect(path,readonly=True)) as world:
                if worklog.exists(world,"channel_sessions"):
                    self.inherited=dict(world.execute("SELECT group_scope_id,revision FROM channel_sessions WHERE mode='rehearse'"))

    def start(self):
        with self.lock:
            if self.thread is None:
                self.thread=Thread(target=self._loop,name="studio-independent-channel",daemon=False)
                self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()

    def _end(self,world,expected,now,note):
        # Invalid authorization is itself a reason to stop this old session.
        # Do not re-resolve that binding, or stop a newer administrator session.
        with inbox.atomic(world):
            row=world.execute("SELECT * FROM channel_sessions WHERE group_scope_id=?",(expected["group_scope_id"],)).fetchone()
            if (row and all(row[k]==expected[k] for k in ("revision","binding","account_scope_id"))
                    and (row["owner"] in ("",self.owner) or row["lease_until_ms"]<=now)):
                _retire(world,row["group_scope_id"],now,"channel_stopped")
                world.execute("UPDATE channel_sessions SET mode='stopped',state='stopped',note=?,revision=revision+1,updated_ms=?,owner='',lease_until_ms=0 WHERE group_scope_id=?",(note,now,row["group_scope_id"]))

    def _check_active(self,world,target,current,clock):
        if self.stop_event.is_set():
            raise inbox.Stale("服务正在停止。")
        target.check(world)
        actual=_row(world,target)
        if (not actual or actual["revision"]!=current["revision"] or actual["mode"]!=current["mode"]
                or actual["mode"]=="stopped" or actual["owner"]!=self.owner or clock()>=actual["expires_ms"]):
            raise inbox.Stale("本次接入已停止、改变或过期。")

    def tick(self, *, call=None, now=None):
        clock=current_ms if now is None else lambda:now
        path=self.cfg.path("paths.world_db")
        if not path or not path.is_file():
            return 0
        processed=0
        with closing(db.connect(path)) as world:
            if not worklog.exists(world,"channel_sessions"):
                return 0
            rows=world.execute("SELECT * FROM channel_sessions WHERE mode<>'stopped' ORDER BY group_scope_id").fetchall()
            for row in rows:
                if self.stop_event.is_set():
                    break
                target=None
                try:
                    target=inbox.Binding.select(world,row["account_scope_id"],row["group_scope_id"])
                    with inbox.atomic(world):
                        current=_row(world,target)
                        if not current or current["revision"]!=row["revision"] or current["mode"]=="stopped":
                            continue
                        if current["owner"] not in ("",self.owner) and current["lease_until_ms"]>clock():
                            continue
                        if (current["mode"]=="rehearse" and (current["owner"] not in ("",self.owner)
                                or self.inherited.get(target.room)==current["revision"])):
                            _retire(world,target.room,clock(),"interrupted_session")
                            world.execute("UPDATE channel_sessions SET mode='stopped',state='interrupted',note='上次试答进程中断，请核对后重新开始。',revision=revision+1,owner='',lease_until_ms=0 WHERE group_scope_id=?",(target.room,))
                            continue
                        world.execute("UPDATE channel_sessions SET owner=?,lease_until_ms=?,state=mode,updated_ms=? WHERE group_scope_id=?",
                            (self.owner,clock()+300000,clock(),target.room))
                    if clock()>=current["expires_ms"]:
                        self._end(world,current,clock(),"本次运行时长已结束。")
                        continue
                    feed=channel_feed.LocalFeed(channel_feed.location(self.cfg),target.room,target.group_key,target.owner_key)
                    counts,_=inbox.poll(world,target,feed,now=clock(),limit=100,enqueue=current["mode"]=="rehearse",
                        guard=lambda:self._check_active(world,target,current,clock))
                    processed+=counts["received"]
                    with closing(db.connect(self.cfg.path("paths.index_db"))) as ix:
                        sync=IndexSyncer(world,ix,batch_size=1000)
                        synced=sync.run_once()
                        if synced["dead_letters"] or synced["skipped"] or sync.last_deferred:
                            raise ValueError("检索同步未完成，先停止试答。")
                        if current["mode"]=="rehearse":
                            self._answer(world,ix,target,current,clock,call)
                    head=queue._queue_head(world,target.room)
                    state="held" if head and head["status"]=="held" else "waiting"
                    world.execute("UPDATE channel_sessions SET state=?,note=?,updated_ms=? WHERE group_scope_id=? AND owner=? AND revision=?",
                        (state,"有回执需要核对。" if state=="held" else "接收进度已保存，等待新的上游事件。",clock(),target.room,self.owner,current["revision"]))
                except (Discontinuity,inbox.Stale,ValueError,OSError,sqlite3.Error):
                    self._end(world,row,clock(),"来源、授权或存储发生变化，已停止；请核对后恢复。")
                    events.emit("独立接入","本群接入暂不可继续，请到接入与恢复核对。",level="WARNING")
        return processed

    def _answer(self,world,index,target,current,clock,test_call):
        def check():
            self._check_active(world,target,current,clock)
        with closing(OpenAICompatClient()) as client:
            def bounded(request):
                check()
                if not test_call and (request.purpose not in ("router","reply") or request.spec.base_url.rstrip('/')!=shadow.ENDPOINT
                        or request.spec.model_id not in (shadow.MODEL,"deepseek-v4.1-flash")
                        or not os.environ.get("STUDIO_EVAL_KEY")
                        or {"tools","functions","tool_choice","function_call"} & (set(request.extra)|set(request.spec.extra))):
                    raise ValueError("试答只允许指定的本机 DeepSeek 通道。")
                with inbox.atomic(world):
                    check()
                    actual=_row(world,target)
                    if actual["calls"]>=actual["model_limit"]:
                        raise inbox.Stale("已达到本次模型调用上限。")
                    world.execute("UPDATE channel_sessions SET calls=calls+1,state=?,note=?,updated_ms=? WHERE group_scope_id=?",
                        ("planning" if request.purpose=="router" else "replying",
                         "正在进行本机禁发规划。" if request.purpose=="router" else "正在生成预演回复，不会发送。",clock(),target.room))
                if test_call:
                    return test_call(request)
                messages=tuple(dict(m,content=public_text(str(m["content"]),credentials(self.cfg))) for m in request.messages)
                spec=replace(request.spec,model_id=shadow.MODEL,api_key="",api_key_env="STUDIO_EVAL_KEY")
                return client.complete(replace(request,spec=spec,messages=messages))
            cfg=replace(self.cfg,raw=deep_merge(self.cfg.raw,{"web_search":{"enabled":False}}))
            outcome=worker.run_next(target,TurnDeps(world=world,index=index,cfg=cfg,call=bounded,
                account_scope_id=target.account,persist_trace=True,runtime=self.log,guard=check,web_search=False),clock=clock,
                receipt=delivery.SimulatedPeer(world,clock,current["fault"]),guard=check)
            actual=_row(world,target)
            if actual and actual["calls"]>=actual["model_limit"]:
                self._end(world,current,clock(),"本次模型调用额度已用完；已有回执仍可核对。")
            return outcome

    def _loop(self):
        with events.bind(self.log):
            try:
                while not self.stop_event.is_set():
                    try:
                        self.tick()
                    except Exception:
                        events.emit("独立接入","运行器遇到异常，保留进度等待重试。",level="WARNING")
                    self.stop_event.wait(2)
            finally:
                with closing(db.connect(self.cfg.path("paths.world_db"))) as world:
                    if worklog.exists(world,"channel_sessions"):
                        for row in world.execute("SELECT * FROM channel_sessions WHERE owner=?",(self.owner,)).fetchall():
                            try:
                                self._end(world,row,current_ms(),"服务已停止，接收位置保留，重新开始即可续接。")
                            except (ValueError,sqlite3.Error):
                                pass
