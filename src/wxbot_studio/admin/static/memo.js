(() => {
  'use strict';
  const {$,$$,esc,num,date,request,field,dialog,toast}=StudioConsole;
  const scope=$('#scope'), popup=dialog($('#memo-dialog'));
  let catalog,group,state,draft=null,version=null,busy=false,dirty=false,serial=0;
  const target=()=>({account:group.account,room:group.room});
  const api=(action,body={})=>request('/api/memo/'+action,{...target(),...body});
  const counts=()=>$('#memo-chars').textContent=num($('#memo-text').value.length)+' / 24,000 字';
  function disable(value){
    busy=value;scope.disabled=value||catalog.groups.length<2;
    $$('#memo-work button,#memo-work input,#memo-work select,#memo-work textarea').forEach(b=>b.disabled=value);
    if(!value){$('#memo-since').disabled=Boolean(state?.value.count);$('#memo-text').disabled=Boolean(version);}
  }
  async function run(action){
    if(busy)return;
    const token=serial;disable(true);field($('#memo-alert'),'');
    try{await action();}catch(e){if(token===serial)field($('#memo-alert'),e.message);}
    finally{if(token===serial)disable(false);}
  }
  function render(){
    const current=state.value, shown=draft||version||current;
    $('#memo-title').textContent=draft?'待应用草稿':version?'历史版本 '+version.revision:'当前备忘';
    $('#memo-state').textContent=draft?(draft.displayStatus==='outdated'?'已有新版本，请重新核对':draft.status==='completed'?'模型已生成，待核对':'可手工整理'):
      version?'查看历史':!current.revision?'尚未建立':current.enabled?'用于回复':'已暂停';
    $('#memo-context').textContent=draft?`本次 ${num(draft.selected)} 条原话 · 应用后覆盖 ${num(draft.count)} 条 · 当前保留最近 ${draft.keep} 条原序聊天`:
      `版本 ${current.revision} · 已覆盖 ${num(shown.count)} 条${shown.through?' · 至 '+date(shown.through[0]):''}`;
    $('#memo-text').value=shown.text;$('#memo-text').disabled=Boolean(version);counts();dirty=false;
    $('#memo-source').hidden=!draft;
    $('#memo-quotes').innerHTML=draft?draft.sources.map(s=>`<article><b>${esc(s.by)}</b><small>${date(s.at)}</small><p>${esc(s.text)}</p></article>`).join('')||'<p>当前没有新增窗口外消息，可直接修订备忘。</p>':'';
    $('#memo-generate').hidden=!draft||!draft.selected||draft.displayStatus==='outdated';
    $('#memo-save').hidden=draft?.displayStatus==='outdated';
    $('#memo-current').hidden=!draft&&!version;
    $('#memo-pause').hidden=Boolean(draft||version)||!current.revision;
    $('#memo-pause').textContent=current.enabled?'暂停用于回复':'启用当前备忘';
    $('#memo-save').textContent=version?'恢复该版本':draft?'核对并应用草稿':'保存并用于回复';
    $('#memo-ai').disabled=draft?.status==='running';
  }
  async function load(){
    state=await api('status');draft=version=null;
    $('#memo-stale').hidden=!state.changed;
    $('#memo-prepare').textContent=state.changed?'重新核对原话':'查看下一段原话';
    $('#memo-trigger').value=state.options.trigger;$('#memo-batch').value=state.options.batch;
    $('#memo-auto-state').textContent=state.options.automatic?'自动草稿已开启':'自动草稿已关闭';
    $('#memo-auto').textContent=state.options.automatic?'暂停自动生成':'开启自动生成草稿';
    $('#memo-auto-model').value=state.options.mode||'account';
    $('#memo-since').disabled=state.value.count>0;
    $('#memo-overview').textContent=group.name+' · 更早的背景与后续约定';
    $('#memo-range').textContent=state.changed?'覆盖内容发生变化，请核对已有原话。':
      `最近 ${state.keep} 条继续保留原序。窗口外待整理 ${num(state.pending)} 条。${state.pending>=state.options.trigger?'已达到提醒水位。':''}`;
    $('#memo-drafts').innerHTML=state.drafts.map(d=>`<button class="memo-record" data-draft="${esc(d.id)}">${date(d.created_ms)}<small>${({running:'正在生成',completed:'已生成',failed:'生成失败',draft:'待整理',applied:'已应用 · 版本 '+d.applied_revision,outdated:'已有新版本，请重新核对'})[d.status]||'草稿'}</small></button>`).join('')||'<small>还没有草稿</small>';
    $('#memo-history').innerHTML=[...state.value.history].reverse().map(v=>`<button class="memo-record" data-version="${v.revision}">版本 ${v.revision}<small>${date(v.updated_ms)} · ${num(v.count)} 条原话</small></button>`).join('')||'<small>保存后可以在这里查看历史版本</small>';
    $('#memo-model option[value=local]').disabled=!state.local;
    $('#memo-auto-model option[value=local]').disabled=!state.local;
    $('#memo-prompts').href='/assistant?account='+group.account+'#persona/memo_guidance';
    $('#memo-loading').hidden=true;$('#memo-work').hidden=false;render();
  }
  function confirm(title,text,action){
    popup.show(title,`<p>${esc(text)}</p>`,'<button class="btn" data-close>取消</button><button id="memo-confirm" class="btn-primary">确认</button>');
    $('#memo-confirm').onclick=()=>{popup.element.close();run(action);};
  }
  function discard(){return !dirty||window.confirm('这份编辑尚未保存，确定离开当前内容？');}
  $('#memo-text').oninput=()=>{dirty=true;counts();};
  $('#memo-refresh').onclick=()=>{if(discard())run(load);};
  $('#memo-current').onclick=()=>{if(discard()){draft=version=null;render();}};
  $('#memo-prepare').onclick=()=>{
    if(!discard())return;
    const prepare=async()=>{
      const since=$('#memo-since').value;
      const body={size:Number($('#memo-batch').value),start_ms:since?Date.parse(since+'T00:00:00+08:00'):0};
      if(state.changed)body.confirm=true;
      draft=await api(state.changed?'rebuild':'prepare',body);
      version=null;render();$('#memo-source').open=true;
    };
    if(state.changed)confirm('重新核对原话','从原范围开头重建一份草稿，应用后将按新范围提供备忘。',prepare);
    else run(prepare);
  };
  $('#memo-options').onsubmit=e=>{e.preventDefault();run(async()=>{
    const values={trigger:Number($('#memo-trigger').value),batch:Number($('#memo-batch').value)};
    await api('options',values);Object.assign(state.options,values);toast('整理偏好已保存');
  });};
  $('#memo-auto').onclick=()=>{
    if(!discard())return;
    const enabled=!state.options.automatic,mode=$('#memo-auto-model').value;
    confirm(enabled?'开启自动备忘草稿':'暂停自动草稿',enabled?
      `当前群达到已保存的 ${state.options.trigger} 条水位时，将自动向所选模型提交最多 ${state.options.batch} 条窗口外原话及旧备忘。每份草稿应用后才继续下一批。`:
      '停止后续自动生成。已有草稿可以继续核对。',async()=>{
        await api('automatic',{enabled,mode,confirm:true});await load();
      });
  };
  $('#memo-ai').onclick=()=>{
    if(!discard())return;
    const mode=$('#memo-model').value;
    confirm('生成备忘草稿',`将本次 ${draft.selected} 条原话与旧备忘交给${mode==='local'?'本机 DeepSeek 4.1 Flash':'账号的备忘模型链'}。生成结果供你核对后应用。`,async()=>{
      $('#memo-state').textContent='正在生成…';
      draft=await api('generate',{id:draft.id,mode,confirm:true});render();
    });
  };
  $('#memo-save').onclick=()=>{
    const text=$('#memo-text').value;
    if(!version&&!text.trim()){field($('#memo-alert'),'请填写备忘正文；需要停用可点击“暂停用于回复”。');return;}
    confirm(version?'恢复历史备忘':'应用本群备忘',version?'将历史内容保存为一个新版本，并重新核对其原话。':'这份内容将作为本账号在当前群的更早背景。请核对人物、时间、更正和覆盖范围。',async()=>{
      if(version)await api('restore',{basis:state.basis,revision:version.revision,confirm:true});
      else if(draft)await api('apply',{id:draft.id,text,confirm:true});
      else await api('edit',{basis:state.basis,text,enabled:true,confirm:true});
      dirty=false;await load();toast('备忘版本已保存');
    });
  };
  $('#memo-pause').onclick=()=>{if(!discard())return;confirm(state.value.enabled?'暂停备忘':'启用备忘','此操作作用于当前已保存版本，历史记录继续保留。',async()=>{
    await api('edit',{basis:state.basis,text:state.value.text,enabled:!state.value.enabled,confirm:true});await load();
  });};
  $('#memo-drafts').onclick=e=>{
    const b=e.target.closest('[data-draft]');
    if(!b||!discard())return;
    const entry=state.drafts.find(d=>d.id===b.dataset.draft);
    if(entry.status==='applied'){
      draft=null;version=state.value.history.find(v=>v.revision===entry.applied_revision)||null;
      render();
      if(!version&&entry.applied_revision!==state.value.revision)toast('该版本已超出历史保留范围，已显示当前备忘');
    }else run(async()=>{draft={...await api('draft',{id:b.dataset.draft}),displayStatus:entry.status};version=null;render();});
  };
  $('#memo-history').onclick=e=>{const b=e.target.closest('[data-version]');if(b&&discard()){version=state.value.history.find(v=>v.revision===Number(b.dataset.version));draft=null;render();}};
  async function choose(){
    group=catalog.groups[Number(scope.value)];serial++;dirty=false;
    $('#group-name').textContent=$('#mobile-group').textContent=group.name;$('#owner').textContent=group.owner;
    AdminUI.setScope(group.account,group.room);
    const qs=new URLSearchParams(target()).toString();history.replaceState(null,'','/rooms/memo?'+qs);
    $$('.room-tabs a').forEach(a=>{const u=new URL(a.href);a.href=u.pathname+'?'+qs+u.hash;});
    $('#memo-work').hidden=true;$('#memo-loading').hidden=false;await run(load);
  }
  scope.onchange=()=>{if(discard())choose();else scope.value=String(catalog.groups.indexOf(group));};
  window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
  async function open(){
    catalog=await request('/api/memo/open',{});
    if(!catalog.groups.length){$('#memo-loading').textContent='当前没有可用的群。';return;}
    scope.innerHTML=catalog.groups.map((g,i)=>`<option value="${i}">${esc(g.owner)} · ${esc(g.name)}</option>`).join('');
    const p=new URLSearchParams(location.search), n=catalog.groups.findIndex(g=>g.account===Number(p.get('account'))&&g.room===Number(p.get('room')));
    scope.value=String(Math.max(n,0));await choose();
  }
  open().catch(e=>{field($('#memo-alert'),e.message);$('#memo-loading').hidden=true;});
})();
