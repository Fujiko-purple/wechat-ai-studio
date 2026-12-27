"""Group conversation notes, edited and applied by the operator."""
import sqlite3
from fastapi import APIRouter,Request
from fastapi.responses import HTMLResponse,JSONResponse
from ...curator.manifest import Problem
from ...storage.worklog import Conflict
from ...llm.types import LLMError
from ..data_studio import StudioError
from ..data_memo import dispatch

router=APIRouter()

@router.get('/rooms/memo',response_class=HTMLResponse)
def page(request:Request):
    state=request.app.state
    return state.templates.TemplateResponse(request,'memo.html',state.context(request,scoped=True),
                                             headers={'Cache-Control':'no-store'})

@router.post('/api/memo/{action}')
def handle(request:Request,action:str,payload:dict):
    code=200
    try:
        body=dispatch(request.app.state.cfg,action,payload)
    except (StudioError,Problem) as exc:
        body,code={'error':str(exc)},exc.status
    except Conflict as exc:
        body,code={'error':str(exc)},409
    except ValueError as exc:
        body,code={'error':str(exc)},400
    except (sqlite3.Error,OSError,RuntimeError,TypeError,KeyError,LLMError):
        body,code={'error':'本次备忘操作未完成，请检查运行记录或重新载入。'},503
    return JSONResponse(body,status_code=code,headers={'Cache-Control':'no-store'})
