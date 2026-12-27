"""Submit a normal producer's explicit local event envelope; never connects to WeChat."""

import argparse
import json
import sys
from pathlib import Path
from contextlib import closing

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from wxbot_studio.core.config import load_config
from wxbot_studio.storage import db
from wxbot_studio.runtime import channels, inbox
from wxbot_studio.access import channel_feed


def main():
    parser=argparse.ArgumentParser(description="将已正常取得的消息提交到 Studio 独立收件箱，不发送微信。")
    parser.add_argument("--account",type=int,required=True)
    parser.add_argument("--room",type=int,required=True)
    parser.add_argument("--file",type=Path,required=True)
    parser.add_argument("--apply",action="store_true",help="提交到已由管理员启用的本群收件箱；默认只校验。")
    args=parser.parse_args()
    try:
        if not args.file.is_file() or args.file.stat().st_size>8*1024**2:
            raise ValueError("请选择至多8 MiB的事件清单。")
        value=json.loads(args.file.read_text(encoding="utf-8-sig"))
        if not isinstance(value,dict) or set(value)!={"version","account_subject","group_id","events"} or value["version"]!=1:
            raise ValueError("需要版本1的账号、群和事件清单。")
        cfg=load_config()
        with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
            target=inbox.Binding.select(world,args.account,args.room)
            if (value["account_subject"],value["group_id"])!=(target.owner_key,target.group_key):
                raise ValueError("清单账号主体或群与所选范围不符。")
            items=value["events"]
            if not isinstance(items,list) or not 1<=len(items)<=100:
                raise ValueError("一批需要1至100条事件。")
            for item in items:
                mapped=channel_feed.normalized(item,owner=target.owner_key,group_key=target.group_key,room=target.room,stream="preview")
                inbox._verify_local_id(world,target.room,mapped)
        result=channels.ingest(cfg,args.account,args.room,items) if args.apply else dict(checked=len(items),submitted=0)
        print(json.dumps(result,ensure_ascii=False))
        return 0
    except (OSError,ValueError) as exc:
        print(str(exc),file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
