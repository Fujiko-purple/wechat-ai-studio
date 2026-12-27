"""Preview append-only source import. Applying requires the exact reviewed plan digest."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT / "src"))
from wxbot_studio.core.config import load_config
from wxbot_studio.runtime import archive_import, identity_import
from wxbot_studio.admin import data_media
from wxbot_studio.storage import db
from contextlib import closing


def main(argv=None):
    parser=argparse.ArgumentParser(description="核对全部原始消息和旧知识原件，默认仅预览")
    parser.add_argument("--config")
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--identities",action="store_true",help="仅核对/补入原注册表明确的账号和群关系，不创建运行通道")
    parser.add_argument("--expect",default="")
    args=parser.parse_args(argv)
    if args.apply and not args.expect:
        parser.error("--apply 需要 --expect 和预览给出的计划摘要")
    cfg=load_config(args.config)
    try:
        legacy = cfg.base_dir.parent / "wechat-ai-bot-v3"
        if args.identities:
            if args.apply:
                result=identity_import.apply(legacy,cfg.path("paths.world_db"),args.expect)
            else:
                plan=identity_import.inspect(legacy,cfg.path("paths.world_db"))
                result=dict(plan.report,expected=plan.expected,dry_run=True)
        elif args.apply:
            result=archive_import.apply(cfg.path("v3.db_path"),cfg.path("paths.world_db"),args.expect)
        else:
            plan=archive_import.inspect(cfg.path("v3.db_path"),cfg.path("paths.world_db"))
            result=dict(plan.report,expected=plan.expected,dry_run=True)
            result["identities"]=identity_import.inspect(legacy,cfg.path("paths.world_db")).report
            material=[]
            with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
                for owner, name in world.execute("SELECT scope_id,display_name FROM accounts WHERE enabled=1"):
                    for source in ("account","previous","shared"):
                        rows,missing=data_media.legacy(cfg,world,owner,source)
                        material.append(dict(account=owner,name=name,source=source,files=len(rows),missing=missing,
                                             bytes=sum(r["size"] for r in rows)))
            result["plaintext_material_manifests"]=material
        print(json.dumps(result,ensure_ascii=True,indent=2))
        return 0 if result.get("can_apply",True) else 1
    except (archive_import.ImportConflict,OSError,sqlite3.Error,ValueError,TypeError,KeyError):
        print(json.dumps(dict(error="导入未完成。请检查独立来源、目标结构、身份冲突及计划是否仍有效。"),ensure_ascii=True),file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
