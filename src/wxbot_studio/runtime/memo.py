"""Prepare and generate source-bound rolling memo drafts. Only an operator applies them."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
import json
import os
import time
import uuid

from ..core import events
from ..core.logging import credentials, public_text, redact_contacts
from ..context.timeline import display
from ..curator import memo, manifest, model_routes
from ..llm.failover import FailoverChain
from ..llm.types import CompletionRequest, ProviderSpec
from ..llm import routing
from ..ontology import conversation_memo as store
from ..pipeline import preferences
from ..storage import db, worklog
from ..storage.jobs import current_ms


def _clean(cfg, text):
    return redact_contacts(public_text(text, credentials(cfg)))


def _models(cfg, world, account, room, mode):
    if mode == 'local':
        spec = ProviderSpec(name='studio-memo', model_id=manifest.MODEL,
            base_url='http://127.0.0.1:7863/v1', api_key_env='STUDIO_EVAL_KEY',
            context_window=1000000, max_output_tokens=4096, timeout_s=90)
        return [dict(provider=spec.name, model=spec.model_id, timeout=90)], [(spec, 'off')]
    if mode != 'account':
        raise ValueError('请选择账号备忘模型链或本机 DeepSeek。')
    service = SimpleNamespace(cfg=cfg, world_path=cfg.path('paths.world_db'))
    scope = SimpleNamespace(account_scope_id=account, group_scope_id=room)
    public, choices = model_routes._read(service, world, scope, ('memo',), runtime=True)
    if not choices.get('memo'):
        raise ValueError('请先在模型设置中应用滚动备忘模型链。')
    return public['memo'], choices['memo']


def _window(cfg, world, account, room):
    settings = preferences.resolve(cfg, world, account, room)
    value = settings['value'] if settings else {}
    keep = value.get('reply_recent') or cfg.get('context.recent_message_count', 100)
    return int(keep), value.get('memo_guidance', '')


def prepare(cfg, world, account, room, **kwargs):
    owned = not world.in_transaction
    if owned:
        world.execute('BEGIN')
    try:
        return _prepare(cfg, world, account, room, **kwargs)
    finally:
        if owned:
            world.rollback()


def _prepare(cfg, world, account, room, *, size=100, start_ms=0, now=None, rebuild=False):
    if type(size) is not int or not 1 <= size <= 200:
        raise ValueError('每次整理 1 至 200 条原话。')
    if type(start_ms) is not int or start_ms < 0:
        raise ValueError('整理起始时间无效。')
    now = current_ms() if now is None else now
    value, _ = store.current(world, account, room)
    if not rebuild:
        store.verify(world, room, value)
    keep, guidance = _window(cfg, world, account, room)
    if not 1 <= keep <= 200:
        raise ValueError('请先核对主回复连续群聊条数。')
    cutoff = world.execute('SELECT ts_ms,rowid FROM messages WHERE group_scope_id=? '
        'AND ts_ms<? ORDER BY ts_ms DESC,rowid DESC LIMIT 1 OFFSET ?',
        (room, now, keep-1)).fetchone()
    start = value['start_ms'] if value['count'] else start_ms
    previous = [start, 0] if rebuild else value['through'] or [start, 0]
    params = (room, start, previous[0], previous[0], previous[1])
    base = ' FROM messages WHERE group_scope_id=? AND ts_ms>=? AND (ts_ms>? OR (ts_ms=? AND rowid>?))'
    if cutoff is None:
        rows, pending = [], 0
    else:
        base += ' AND (ts_ms<? OR (ts_ms=? AND rowid<?))'
        params += (cutoff[0], cutoff[0], cutoff[1])
        pending = world.execute('SELECT count(*)'+base, params).fetchone()[0]
        rows = list(world.execute('SELECT '+store.COLUMNS+base+' ORDER BY ts_ms,rowid LIMIT ?', params+(size,)))
    end = [rows[-1]['ts_ms'], rows[-1]['position']] if rows else value['through']
    digest, count = store.source_digest(world, room, start, end)
    sources = [dict(by=display(r['sender_name'], '群成员'), at=r['ts_ms'],
                    text=_clean(cfg, r['content'])) for r in rows]
    previous_text = '' if rebuild else _clean(cfg, value['text'])
    return dict(basis=store.basis(value), text=previous_text, previous=previous_text,
                start_ms=start, through=end, digest=digest, count=count, keep=keep,
                selected=len(rows), pending=pending, sources=sources, guidance=guidance,
                created_ms=now, status='draft')


def status(cfg, world, account, room):
    value, settings = store.current(world, account, room)
    changed = False
    try:
        preview = prepare(cfg, world, account, room, size=1)
        pending, keep = preview['pending'], preview['keep']
    except worklog.Conflict:
        changed, pending, keep = True, None, _window(cfg, world, account, room)[0]
    owner, audience = worklog.identity(world, account, room)
    applied = {r['id']:r['revision'] for r in value.get('applied_drafts',[])}
    with worklog.open_work(cfg.path('paths.world_db')) as log:
        rows = [] if not worklog.exists(log, 'studio_memo_drafts') else log.execute(
            'SELECT id,created_ms,body FROM studio_memo_drafts WHERE owner=? AND audience=? '
            'ORDER BY created_ms DESC,id DESC LIMIT 10', (owner,audience))
        drafts = []
        for row in rows:
            content = json.loads(row[2])
            item = dict(id=row[0],created_ms=row[1],status=content.get('status','draft'))
            if item['id'] in applied:
                item.update(status='applied',applied_revision=applied[item['id']])
            elif content.get('basis') != store.basis(value):
                item['status'] = 'outdated'
            drafts.append(item)
    options = settings.get('rolling_memo_options', {}).get(str(account), dict(trigger=48, batch=100))
    return dict(value=value, basis=store.basis(value), pending=pending, keep=keep,
                changed=changed, drafts=drafts, local=bool(os.environ.get('STUDIO_EVAL_KEY')),
                options=options)


def create_draft(cfg, world, account, room, **kwargs):
    body = prepare(cfg, world, account, room, **kwargs)
    owner, audience = worklog.identity(world, account, room)
    uid = 'memo_'+uuid.uuid4().hex
    with worklog.open_work(cfg.path('paths.world_db'), write=True) as log:
        log.execute('INSERT INTO studio_memo_drafts VALUES(?,?,?,?,?)',
                    (uid, owner, audience, body['created_ms'], worklog.encode(body)))
    return dict(id=uid, **body)


def read_draft(cfg, world, account, room, uid):
    if not isinstance(uid,str) or not uid.startswith('memo_') or len(uid) != 37:
        raise ValueError('请选择本群备忘草稿。')
    owner, audience = worklog.identity(world, account, room)
    with worklog.open_work(cfg.path('paths.world_db')) as log:
        row = log.execute('SELECT body FROM studio_memo_drafts WHERE id=? AND owner=? AND audience=?',
                          (uid,owner,audience)).fetchone() if worklog.exists(log,'studio_memo_drafts') else None
    if not row:
        raise worklog.Conflict('草稿不属于当前账号与群，或已不可用。')
    return json.loads(row[0])


def _save_draft(cfg, world, account, room, uid, body, expected):
    owner, audience = worklog.identity(world, account, room)
    with worklog.open_work(cfg.path('paths.world_db'), write=True) as log:
        cursor = log.execute('UPDATE studio_memo_drafts SET body=? WHERE id=? AND owner=? AND audience=? AND body=?',
            (worklog.encode(body),uid,owner,audience,worklog.encode(expected)))
        if cursor.rowcount != 1:
            raise worklog.Conflict('草稿已发生变化，请重新载入。')


def generate(cfg, world, account, room, uid, *, mode, client_factory=None, check_active=None):
    saved = read_draft(cfg, world, account, room, uid)
    if saved['status'] == 'running':
        raise worklog.Conflict('这份草稿已在生成，请等待本次结果。')
    if not saved['selected']:
        raise ValueError('目前没有窗口外新消息，可以直接编辑已有备忘。')
    if mode == 'local' and not client_factory and not os.environ.get('STUDIO_EVAL_KEY'):
        raise ValueError('本次服务尚未配置本机 DeepSeek 通道。')
    routes, choices = _models(cfg, world, account, room, mode)
    def guard():
        if check_active:
            check_active()
        current, _ = store.current(world, account, room)
        if saved['basis'] != store.basis(current):
            raise worklog.Conflict('备忘已被编辑，请重新准备草稿。')
        store.verify(world, room, saved)
        if _models(cfg, world, account, room, mode)[0] != routes:
            raise worklog.Conflict('模型设置已更新，请重新生成。')
        if _window(cfg, world, account, room) != (saved['keep'],saved['guidance']):
            raise worklog.Conflict('群聊窗口或整理提示词已更新，请重新准备草稿。')
    guard()
    active = dict(saved, status='running')
    _save_draft(cfg, world, account, room, uid, active, saved)
    specs, efforts = {}, {}
    for i, (spec, effort) in enumerate(choices):
        name = f'memo-{i+1}-{spec.name}'
        specs[name] = replace(spec, name=name)
        efforts[name] = effort
    def rebuild(request, spec):
        guard()
        return routing.requested_effort(replace(request, spec=spec, timeout_s=None), efforts[spec.name])
    chain = FailoverChain(specs, list(specs), client_factory=client_factory, rebuild=rebuild)
    messages = (dict(role='system',content=memo.prompt(saved['guidance'])),
                dict(role='user',content=worklog.encode(dict(previous=saved['previous'], messages=saved['sources']))))
    request = CompletionRequest(spec=next(iter(specs.values())), purpose='memo', messages=messages, temperature=0.2)
    trial_id = 'memo_trial_'+uuid.uuid4().hex
    owner, audience = worklog.identity(world,account,room)
    meta = dict(purpose='memo', stage='memo', room=room, audience=audience, messages=saved['selected'], attempts=[])
    worklog.trial(cfg.path('paths.world_db'),owner,trial_id,'running',meta)
    started = time.monotonic()
    state = 'failed'
    result_body = dict(saved,status='failed')
    events.emit('滚动备忘','开始整理窗口外群聊',account=account,room=room,metrics={'原话':saved['selected']})
    try:
        result = chain.complete(request)
        guard()
        text = _clean(cfg,result.text).strip()
        if not text or len(text) > store.MAX_TEXT or result.truncated_by_model:
            raise ValueError('模型返回的备忘为空或过长，请调整后重试。')
        state='completed'
        result_body = dict(saved,text=text,status='completed',generated_ms=current_ms())
    finally:
        meta['attempts'] = chain.attempts_trace()
        meta['usage'] = {}
        for key in ('prompt_tokens','completion_tokens','total_tokens'):
            reported = [a.get('usage',{}).get(key) for a in meta['attempts']]
            values = [n for n in reported if type(n) is int and n >= 0]
            meta['usage'][key] = sum(values) if values else None
        meta['usage_unknown'] = any(not a.get('usage') for a in meta['attempts'])
        meta['elapsed_ms'] = round((time.monotonic()-started)*1000)
        result_body['usage'] = meta['usage']
        result_body['trial'] = trial_id
        _save_draft(cfg,world,account,room,uid,result_body,active)
        worklog.trial(cfg.path('paths.world_db'),owner,trial_id,state,meta)
        events.emit('滚动备忘','草稿已生成' if state=='completed' else '本次整理未完成',
                    account=account,room=room,metrics={'耗时':meta['elapsed_ms']})
    return dict(id=uid,**result_body)


def apply_draft(cfg, world, account, room, uid, text, *, now=None):
    draft = read_draft(cfg,world,account,room,uid)
    if draft['status']=='running':
        raise worklog.Conflict('请等待模型生成结束再应用。')
    return store.apply(world,account,room,draft['basis'],draft,text,
                       enabled=True, now=current_ms() if now is None else now, draft_id=uid)


def save_options(world,account,room,trigger,batch):
    if type(trigger) is not int or not 1 <= trigger <= 10000 or type(batch) is not int or not 1 <= batch <= 200:
        raise ValueError('提醒水位应为 1 至 10000 条，每次整理 1 至 200 条。')
    world.execute('BEGIN IMMEDIATE')
    try:
        _,settings=store.current(world,account,room)
        options = settings.setdefault('rolling_memo_options',{}).setdefault(str(account),{})
        options.update(trigger=trigger,batch=batch)
        world.execute('UPDATE groups SET settings_json=? WHERE scope_id=?',(worklog.encode(settings),room))
        world.commit()
    except BaseException:
        world.rollback()
        raise


def automatic(world,account,room,enabled,mode):
    if type(enabled) is not bool or mode not in ('account','local'):
        raise ValueError('请明确自动整理状态和模型。')
    world.execute('BEGIN IMMEDIATE')
    try:
        _,settings=store.current(world,account,room)
        options=settings.setdefault('rolling_memo_options',{}).setdefault(str(account),dict(trigger=48,batch=100))
        options.update(automatic=enabled,mode=mode)
        world.execute('UPDATE groups SET settings_json=? WHERE scope_id=?',(worklog.encode(settings),room))
        world.commit()
    except BaseException:
        world.rollback()
        raise


def tick(cfg,account,room,*,now=None,stopping=lambda:False,client_factory=None):
    """A deterministic claim survives restarts. The operator decides whether to retry failures."""
    path=cfg.path('paths.world_db')
    with closing(db.connect(path,readonly=True)) as world:
        _,settings=store.current(world,account,room)
        options=settings.get('rolling_memo_options',{}).get(str(account),{})
        if not options.get('automatic') or stopping():
            return dict(status='disabled')
        body=prepare(cfg,world,account,room,size=options['batch'],now=now)
        if body['pending'] < options['trigger'] or not body['selected']:
            return dict(status='below_threshold')
        owner,audience=worklog.identity(world,account,room)
        uid='memo_'+worklog.digest([audience,body['basis'],body['digest']])[:32]
        with worklog.open_work(path,write=True) as log:
            # Serialize the scan and claim across Studio processes.
            for row in log.execute('SELECT body FROM studio_memo_drafts WHERE owner=? AND audience=?',(owner,audience)):
                if json.loads(row[0]).get('basis') == body['basis']:
                    return dict(status='awaiting_review')
            changed=log.execute('INSERT OR IGNORE INTO studio_memo_drafts VALUES(?,?,?,?,?)',
                (uid,owner,audience,body['created_ms'],worklog.encode(body))).rowcount
            if not changed:
                return dict(status='awaiting_review')
        def guard():
            if stopping():
                raise worklog.Conflict('自动整理已停止。')
            _,latest=store.current(world,account,room)
            if latest.get('rolling_memo_options',{}).get(str(account)) != options:
                raise worklog.Conflict('自动整理设置已变化。')
        result=generate(cfg,world,account,room,uid,mode=options['mode'],
                        client_factory=client_factory,check_active=guard)
        return dict(status=result['status'],id=uid,usage=result['usage'])
