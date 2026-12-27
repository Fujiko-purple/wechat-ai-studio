"""Operator API for current, editable and historical group conversation notes."""
from contextlib import closing
import os
from ..core import events
from ..ontology import conversation_memo as store
from ..runtime import memo
from ..storage import db
from ..storage.jobs import current_ms
from .data_studio import groups, StudioError

_COMMON={'account','room'}
_FIELDS=dict(open=set(),status=_COMMON,prepare=_COMMON|{'size','start_ms'},
             rebuild=_COMMON|{'size','start_ms','confirm'},
             draft=_COMMON|{'id'},generate=_COMMON|{'id','mode','confirm'},
             apply=_COMMON|{'id','text','confirm'},edit=_COMMON|{'basis','text','enabled','confirm'},
             restore=_COMMON|{'basis','revision','confirm'},options=_COMMON|{'trigger','batch'},
             automatic=_COMMON|{'enabled','mode','confirm'})


def dispatch(cfg,action,body):
    if action not in _FIELDS or set(body)!=_FIELDS[action]:
        raise StudioError('不支持的备忘操作或参数。')
    path=cfg.path('paths.world_db')
    if not path or not path.is_file() or 'wechat-ai-bot-v3' in (v.casefold() for v in path.resolve().parts):
        raise StudioError('请选择独立的 Studio 存档。',409)
    write=action in {'apply','edit','restore','options','automatic'}
    with closing(db.connect(path,readonly=not write)) as world:
        if action=='open':
            return dict(groups=groups(world))
        account,room=body['account'],body['room']
        value,_=store.current(world,account,room)
        if action in {'generate','apply','edit','restore','rebuild','automatic'} and body['confirm'] is not True:
            raise StudioError('请确认本次备忘操作。')
        if action=='status':
            return memo.status(cfg,world,account,room)
        if action=='prepare':
            return memo.create_draft(cfg,world,account,room,size=body['size'],start_ms=body['start_ms'])
        if action=='rebuild':
            return memo.create_draft(cfg,world,account,room,size=body['size'],start_ms=body['start_ms'],rebuild=True)
        if action=='draft':
            return dict(id=body['id'],**memo.read_draft(cfg,world,account,room,body['id']))
        if action=='generate':
            return memo.generate(cfg,world,account,room,body['id'],mode=body['mode'])
        if action=='automatic':
            if body['enabled']:
                memo._models(cfg,world,account,room,body['mode'])
                if body['mode']=='local' and not os.environ.get('STUDIO_EVAL_KEY'):
                    raise StudioError('请先配置本机 DeepSeek 通道。')
            memo.automatic(world,account,room,body['enabled'],body['mode'])
            return dict(saved=True)
        if action=='apply':
            result=memo.apply_draft(cfg,world,account,room,body['id'],body['text'])
        elif action=='options':
            memo.save_options(world,account,room,body['trigger'],body['batch'])
            return dict(saved=True)
        else:
            chosen=value
            if action=='restore':
                if type(body['revision']) is not int:
                    raise StudioError('请选择有效的备忘版本。')
                chosen=next((r for r in value['history'] if r['revision']==body['revision']),None)
                if chosen is None:
                    raise StudioError('这个历史版本已不可用。',404)
            result=store.apply(world,account,room,body['basis'],chosen,
                chosen['text'] if action=='restore' else body['text'],
                enabled=chosen['enabled'] if action=='restore' else body['enabled'],now=current_ms())
        events.emit('滚动备忘','管理员已应用备忘版本',account=account,room=room,
                    metrics={'版本':result['revision'],'覆盖消息':result['count']})
        return dict(value=result,basis=store.basis(result))
