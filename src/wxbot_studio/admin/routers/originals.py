"""Read imported originals alongside, never in place of, curated knowledge."""

from contextlib import closing
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from ...curator.manifest import authorize, Problem
from ...runtime import archive_import
from ...ontology import original_knowledge
from ...storage import db
from ...core.logging import public_text, credentials
from ..data_studio import groups

router=APIRouter()


@router.get("/originals",response_class=HTMLResponse)
def page(request:Request):
    state=request.app.state
    return state.templates.TemplateResponse(request,"originals.html",state.context(request,scoped=True),headers={"Cache-Control":"no-store"})


@router.post("/api/originals/{action}")
def api(request:Request,action:str,payload:dict):
    cfg=request.app.state.cfg
    try:
        fields={"open":set(),"list":{"account","room","query","category","page"},"detail":{"account","room","id"}}
        if action not in fields or set(payload)-fields[action]:
            raise ValueError("操作或查询字段无效。")
        with closing(db.connect(cfg.path("paths.world_db"),readonly=True)) as world:
            world.execute("BEGIN")
            if action=="open":
                result=dict(groups=groups(world))
            else:
                scope=authorize(world,payload.get("account"),payload.get("room"))
                ids=tuple(scope.readable_ids())
                if action=="list":
                    page=payload.get("page",1)
                    result=archive_import.query(world,ids,query=payload.get("query",""),category=payload.get("category",""),page=page)
                    where,args,joins=original_knowledge._scope(ids)
                    categories=[r[0] for r in world.execute(
                        "SELECT DISTINCT k.category FROM legacy_knowledge_snapshots k"+joins+" WHERE "+where+
                        " AND k.present=1 AND k.revision=(SELECT max(v.revision) FROM legacy_knowledge_snapshots v WHERE v.source_system=k.source_system AND v.source_pk=k.source_pk) ORDER BY k.category",args)]
                    result.update(page=page,pages=max(1,(result["total"]+39)//40),
                                  categories=categories,report={})
                else:
                    result=archive_import.record(world,ids,payload.get("id"))
                    if not result:
                        return JSONResponse({"error":"此原件不存在或当前范围不可见。"},status_code=404)
        keys=credentials(cfg)
        def clean(value):
            if isinstance(value,dict):
                return {k:clean(v) for k,v in value.items() if k not in ("raw_json","source_origin")}
            if isinstance(value,list):
                return [clean(v) for v in value]
            return public_text(value,keys) if isinstance(value,str) else value
        return JSONResponse(clean(result),headers={"Cache-Control":"no-store"})
    except Problem as exc:
        return JSONResponse({"error":str(exc)},status_code=exc.status)
    except (ValueError,TypeError) as exc:
        return JSONResponse({"error":str(exc)},status_code=400)
    except (OSError,sqlite3.Error):
        return JSONResponse({"error":"原始资料暂不可读，请核对导入进度和结构版本。"},status_code=503)
