"""Replay one genuinely unseen group call through an independent feed in a disposable copy."""

import argparse
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tools")]
from run_admin import _find_text_copy, _configured_gateway
from wxbot_studio.core.config import load_config, deep_merge
from wxbot_studio.storage import db, schema_world
from wxbot_studio.access.wechat_io import map_v3_row
from wxbot_studio.runtime import inbox, isolated, channels
from wxbot_studio.llm.providers import OpenAICompatClient, build_payload

MODEL="cn:deepseek-v4.1-flash"
ENDPOINT="http://127.0.0.1:7863/v1"


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--account",type=int,required=True)
    parser.add_argument("--room",type=int,required=True)
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--configured-gateway",action="store_true")
    args=parser.parse_args()
    cfg=load_config()
    index,_=_find_text_copy(cfg.path("paths.world_db"))
    with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world, closing(db.connect(cfg.path("v3.db_path"),readonly=True)) as source:
        target=inbox.Binding.select(world,args.account,args.room)
        chosen=None
        for row in source.execute("SELECT rowid AS source_seq,* FROM messages WHERE group_id=? AND is_own=0 ORDER BY rowid DESC LIMIT 2000",(target.group_key,)):
            if target.name not in row["content"] or not row["sender"] or row["sender"]==target.owner_key:
                continue
            mapped=map_v3_row(row,group_scope_id=target.room)
            if mapped["msg_type"]=="text" and not world.execute("SELECT 1 FROM messages WHERE msg_uid=?",(mapped["msg_uid"],)).fetchone():
                chosen=dict(row)
                break
        if chosen is None:
            print(json.dumps(dict(skipped="没有尚未归档的真实新呼叫；不制造消息代替。"),ensure_ascii=False))
            return 0
        previous=[dict(r) for r in source.execute("SELECT * FROM messages WHERE group_id=? AND rowid<? ORDER BY rowid DESC LIMIT 100",(target.group_key,chosen["source_seq"]))][::-1]
    if not args.live:
        print(json.dumps(dict(ready=True,preceding=len(previous),requests=0),ensure_ascii=False))
        return 0
    if not args.configured_gateway or not _configured_gateway(cfg):
        raise ValueError("请显式使用已配置的本机DeepSeek网关。")
    provider=dict(name="wb2",provider="wb2",base_url=ENDPOINT,model_id=MODEL,api_key_env="STUDIO_EVAL_KEY",
                  context_window=1000000,max_output_tokens=2048,timeout_s=120,extra={"thinking":{"type":"disabled"}})
    calls=tokens=0
    with tempfile.TemporaryDirectory(prefix="studio-channel-replay-") as tmp:
        folder=Path(tmp)
        isolated.copy_database(cfg.path("paths.world_db"),folder/"world.db")
        isolated.copy_database(index,folder/"index.db")
        test_cfg=replace(cfg,raw=deep_merge(cfg.raw,dict(paths=dict(world_db=str(folder/"world.db"),index_db=str(folder/"index.db"),incoming_db=str(folder/"incoming.db")),
            llm=dict(providers=[provider],failover_order=["wb2"]),web_search=dict(enabled=False),
            router=dict(max_input_tokens=None,max_output_tokens=2048),bot=dict(shadow_mode=True,send_enabled=False))))
        with closing(db.connect(folder/"world.db")) as w:
            schema_world.init(w)
        now=map_v3_row(chosen,group_scope_id=target.room)["ts_ms"]
        control=channels.Controller(test_cfg,None)
        def event(row):
            item=map_v3_row(row,group_scope_id=target.room)
            return dict(id=row["uid"],sender=item["sender_wxid"],name=item["sender_name"],timestamp_ms=item["ts_ms"],
                content=item["content"],kind=item["msg_type"],own=item["sender_wxid"]==target.owner_key)
        channels.configure(test_cfg,args.account,args.room,0,mode="receive",now=now)
        accepted=[event(r) for r in previous if r["sender"]]
        if accepted:
            channels.ingest(test_cfg,args.account,args.room,accepted)
            control.tick(now=now)
        before=channels.status(test_cfg,args.account,args.room)
        channels.configure(test_cfg,args.account,args.room,before["revision"],mode="rehearse",limit=4,fault="ack_lost",now=now)
        channels.ingest(test_cfg,args.account,args.room,[event(chosen)])
        with closing(OpenAICompatClient()) as client:
            def bounded(request):
                nonlocal calls,tokens
                if calls>=4 or request.spec.base_url!=ENDPOINT or request.spec.model_id!=MODEL:
                    raise ValueError("模型或调用次数超出本次回放范围。")
                payload=build_payload(request)
                if {"tools","functions","function_call","tool_choice"}&set(payload):
                    raise ValueError("回放不允许模型工具。")
                calls+=1
                result=client.complete(request)
                tokens+=result.usage.total_tokens or 0
                return result
            control.tick(call=bounded,now=now)
        result=channels.status(test_cfg,args.account,args.room)
        held=result["turns"][0]
        if held["status"]!="held":
            raise ValueError("本次没有进入预期的模拟回执核对状态。")
        recovered=channels.recover(test_cfg,args.account,args.room,held["id"],held["updated_ms"])
        final=recovered["turns"][0]
        complete=final["status"]=="simulated"
        if not complete:
            recovered=channels.recover(test_cfg,args.account,args.room,final["id"],final["updated_ms"],abandon=True)
        print(json.dumps(dict(real_question=True,preceding=len(accepted),calls=calls,tokens=tokens,
            status_after_missing_ack=held["status"],after_recovery=final["status"],
            remaining_closed=not complete,parts=len(final["parts"]),sent=0),ensure_ascii=False))
        control.close()
    return 0


if __name__=="__main__":
    raise SystemExit(main())
