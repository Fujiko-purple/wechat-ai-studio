"""Independent feed management using the console's normal scope and CSRF checks."""

from contextlib import closing
import os
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from ...runtime import channels
from ...runtime.inbox import Stale
from ...access.tail import Discontinuity
from ...storage import db
from ..data_studio import groups

router=APIRouter()


@router.get("/channels",response_class=HTMLResponse)
def page(request:Request):
    state=request.app.state
    return state.templates.TemplateResponse(request,"channels.html",state.context(request,scoped=True),headers={"Cache-Control":"no-store"})


@router.post("/api/channels/{action}")
def api(request:Request,action:str,payload:dict):
    cfg=request.app.state.cfg
    try:
        common={"account","room"}
        fields={"open":set(),"status":common,"start":common|{"revision","mode","minutes","limit","fault","confirm"},
            "stop":common|{"revision","confirm"},"recover":common|{"turn_id","expected_update","confirm"},
            "abandon":common|{"turn_id","expected_update","confirm"},"ingest":common|{"events"}}
        fields.update(resume=common|{"turn_id","expected_update","confirm"},rebind=common|{"revision","confirm"})
        if action not in fields or set(payload)-fields[action]:
            raise ValueError("操作或参数无效。")
        if action=="open":
            with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
                result=dict(groups=groups(world))
        elif action=="status":
            result=channels.status(cfg,**payload)
        elif action=="ingest":
            result=channels.ingest(cfg,payload.get("account"),payload.get("room"),payload.get("events"))
        else:
            if payload.get("confirm") is not True:
                return JSONResponse({"error":"请确认当前账号和群及操作范围。"},status_code=403)
            args={k:v for k,v in payload.items() if k!="confirm"}
            if action in ("start","stop"):
                if action=="stop":
                    args["mode"]="stopped"
                elif args.get("mode")=="rehearse" and not os.environ.get("STUDIO_EVAL_KEY"):
                    raise ValueError("本次未配置指定 DeepSeek 模型，仍可只接收。")
                result=channels.configure(cfg,**args)
            elif action=="rebind":
                result=channels.rebind(cfg,**args)
            else:
                result=channels.recover(cfg,**args,abandon=action=="abandon",resume=action=="resume")
        return JSONResponse(result,headers={"Cache-Control":"no-store"})
    except (Stale,Discontinuity) as exc:
        return JSONResponse({"error":str(exc)},status_code=409)
    except (ValueError,TypeError) as exc:
        return JSONResponse({"error":str(exc)},status_code=400)
    except (OSError,sqlite3.Error):
        return JSONResponse({"error":"接入数据暂不可读取，请核对独立库与结构版本。"},status_code=503)
