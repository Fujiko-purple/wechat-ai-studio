/* Public search has its own activation, quota and credential version. Never include it in a prompt draft. */
window.PublicSearch=function(context) {
  "use strict";
  const {$,esc,num,ms,request,icon,toast}=StudioConsole;
  const {current,modal,run,render}=context;
  const panel=$("#chains");
  const copy=x=>JSON.parse(JSON.stringify(x));
  const cancel='<button class="btn" data-close>取消</button>';
  const vendor=k=>state.vendors.find(s=>s.id===k);
  const group=k=>state.rooms.find(s=>s.id===k);
  const addr=()=>({account,version:state.version});
  const api=(action,body)=>request("/api/public-search/"+action,body);
  const dirty=()=>Boolean(state&&JSON.stringify(value)!==JSON.stringify(state.value));
  const label={rate:"服务限流",http_error:"服务异常",response_size:"结果过长",ok:"命中",cache:"缓存命中",empty:"没有资料",
    timeout:"超时",auth:"认证失败",daily_limit:"今日额度已用完",error:"请求失败",changed:"授权或配置已变化",missing_key:"未配密钥"};
  let state,value,account;
  function reset(data){
    if(account!==data.account||!dirty()||!state){
      account=data.account;
      state=data.search;
      value=state&&copy(state.value);
    }
  }
  function action(id,name,off=false,aria=""){
    return `<button type="button" class="model-link" data-search="${id}" ${off?"disabled":""} ${aria?`aria-label="${esc(aria)}"`:""}>${name}</button>`;
  }
  const numInput=(k,v,min,max,name)=>`<input type="number" step="1" min="${min}" max="${max}" required data-search-field="${k}" inputmode="numeric" value="${esc(v)}" aria-label="${esc(name)}">`;
  function chain(){
    return value.chain.map((s,i)=>{
      const m=vendor(s.provider);
      return `<div class="public-row" data-order="${i}">
        <strong>${i?"备用 "+i:"首选"}</strong>
        <select data-search-field="provider" aria-label="第 ${i+1} 家搜索供应商">${state.vendors.map(v=>`<option value="${v.id}" ${s.provider===v.id?"selected":""}>${v.title}</option>`).join("")}</select>
        <label><span>超时</span> ${numInput("timeout",s.timeout,1,60,m.title+" 超时秒数")} 秒</label>
        <small class="console-small ${m.auth?"good":"warn"}">${m.auth?"已配 Key":"缺 Key"}</small>
        <div class="model-tools">${action("up",icon("up"),!i,m.title+" 上移")}${action("down",icon("down"),i===value.chain.length-1,m.title+" 下移")}${action("remove","移除",false,m.title+" 移出搜索顺序")}</div>
      </div>`;
    }).join("")||'<p>尚未选择供应商。可以先在下方添加密钥。</p>';
  }
  function rooms(){
    return state.rooms.map(r=>{
      const selected=value.groups.find(g=>g.room===r.id);
      return `<div class="public-scope" data-room="${r.id}">
        <label><input type="checkbox" data-search-field="group" ${selected?"checked":""}> ${esc(r.name)}<small>今日 ${num(r.today)} 次</small></label>
        ${selected?`<textarea data-search-field="terms" rows="3" maxlength="36500" spellcheck="false" placeholder="每行一个完整的公开查询词" aria-label="${esc(r.name)} 公开查询词">${esc(selected.queries.join("\n"))}</textarea>`:""}
      </div>`;
    }).join("")||"<p>此账号没有已关联群。</p>";
  }
  function view(){
    if(!state)return '<div class="notice-bar">当前进程未加载独立的搜索设置。</div>';
    const changed=dirty();
    return `<section class="settings-panel public-search">
      <header><h3>${icon("search")}联网搜索 <span class="console-small ${state.value.enabled?"good":""}">${state.value.enabled?"已启用":"已关闭"}</span></h3>
        <div class="public-actions">${action("refresh","重新读取")}<button class="btn-primary" id="public-save" data-search="save" ${changed?"":"disabled"}>检查并保存</button></div></header>
      <p>搜索设置 v${state.version} · 独立保存。群聊由规划模型决定何时查，主回复只读结果。试聊和群聊预演不联网。</p>
      <label class="public-enable"><input type="checkbox" data-search-field="enabled" ${value.enabled?"checked":""}>允许为已授权群查询公开资料 <small id="public-pending">${changed?"尚未保存":""}</small></label>
      <h4>搜索顺序</h4>
      ${chain()}
      <div class="public-actions">${value.chain.length<state.vendors.length?action("add","＋ 添加供应商"):""}<small>超时、限流或没有可用资料才换下一家。全部失败就保留缺口。</small></div>
      <p><a href="#persona/search_guidance" class="text-link">编辑公开搜索提示词 →</a></p>
    </section>
    <section class="settings-panel public-search">
      <h3>${icon("shield")}供应商密钥</h3>
      <p>每家密钥只发往对应的固定 API。替换、清除单独生效。页面不会显示密钥内容。</p>
      ${state.vendors.map(s=>`<div class="public-key" data-key="${s.id}"><div><b>${s.title}</b><code>${esc(s.address)}</code></div>
        <span class="console-small ${s.auth?"good":"warn"}">${s.auth?"已配置":"未配置"}</span>
        <div class="model-tools">${action("key",s.auth?"替换":"配置",!state.can_save_keys,s.title+" "+(s.auth?"替换密钥":"配置密钥"))}
          ${s.auth?action("clear","清除",false,s.title+" 清除密钥"):""}</div></div>`).join("")}
      ${current().data.incoming?action("previous","查看 v3 迁入顺序"):""}
    </section>
    <section class="settings-panel public-search">
      <h3>${icon("group")}群授权与用量</h3>
      <p>只查询下方批准的完整公开词。不给搜索供应商传人设、私稿或整段聊天。命中缓存不消耗日额度，换供应商仍计一次查询。</p>
      <div class="public-limits">
        <label>每轮最多查询${numInput("per_turn",value.per_turn,1,6,"每轮最多查询次数")}<small>1 到 6 次</small></label>
        <label>每群每天上限${numInput("daily",value.daily,0,10000,"每群每天查询上限")}<small>0 表示不限</small></label>
        <label>缓存时间（分钟）${numInput("cache_minutes",value.cache_minutes,0,1440,"缓存分钟数")}<small>0 表示关闭缓存</small></label>
      </div>${rooms()}
      <div class="public-actions public-bottom"><button class="btn" data-search="trial" ${!state.value.enabled||changed?"disabled":""}>试查已批准的词</button>
        <button class="btn-primary" data-search="save" ${changed?"":"disabled"}>核对搜索设置</button></div>
    </section>`;
  }
  function update(){
    panel.querySelectorAll('[data-search="save"]').forEach(b=>b.disabled=!dirty());
    const trial=panel.querySelector('[data-search="trial"]');
    if(trial)trial.disabled=!state.value.enabled||dirty();
    $("#public-pending").textContent=dirty()?"尚未保存":"";
  }
  function changed(e){
    const k=e.target.dataset.searchField;
    if(!k)return;
    const t=e.target,n=+t.closest("[data-order]")?.dataset.order,room=+t.closest("[data-room]")?.dataset.room;
    const text=t.value;
    if(t.type==="checkbox"){
      if(k==="enabled")value.enabled=t.checked;
      else{
        value.groups=value.groups.filter(g=>g.room!==room);
        if(t.checked)value.groups.push({room,queries:[]});
        render();return;
      }
    }else if(k==="provider"){
      const other=value.chain.findIndex(x=>x.provider===text);
      if(other>=0)[value.chain[other],value.chain[n]]=[value.chain[n],value.chain[other]];
      else value.chain[n]={provider:text,timeout:vendor(text).timeout};
      render();return;
    }else if(k==="terms"){
      value.groups.find(g=>g.room===room).queries=text.split("\n");
    }else{
      const val=text===""?null:Number(text);
      if(k==="timeout")value.chain[n].timeout=val;else value[k]=val;
    }
    update();
  }
  panel.addEventListener("input",changed);
  function compose(){
    const v=copy(value);
    v.groups=v.groups.filter(g=>group(g.room)).map(g=>({...g,queries:g.queries.map(q=>q.trim()).filter(Boolean)}));
    return v;
  }
  function replace(next,keep=false){
    state=next;
    current().data.search=state;
    if(!keep)value=copy(state.value);
    if(modal.element.open)modal.element.close();
    render();
  }
  async function review(){
    const draft={...addr(),value:compose()};
    const check=await api("review",draft);
    const v=check.value;
    modal.show("核对搜索设置",`<p><b>${v.enabled?"启用联网搜索":"关闭联网搜索"}</b> · ${esc(current().data.accounts.find(a=>a.id===account).name)}</p>
      <p>${v.chain.map(s=>vendor(s.provider).title+" "+num(s.timeout)+" 秒").join(" → ")||"未选择供应商"}</p>
      <p>每轮最多 ${v.per_turn} 次，每群每天 ${v.daily?num(v.daily)+" 次":"不限次数"}，${v.cache_minutes?"缓存 "+num(v.cache_minutes)+" 分钟":"不缓存"}。</p>
      ${v.groups.map(g=>`<h3>${esc(group(g.room).name)} · ${g.queries.length} 个词</h3><pre>${esc(g.queries.join("\n"))}</pre>`).join("")}
      <p>${v.enabled?"以上完整词可能按顺序发给所选搜索服务，消耗供应商额度。确认前请检查是否含私人内容。":"保存后不会发起新的群查询，已登记密钥会保留。"}不影响线上 v3。</p>`,
      cancel+'<button class="btn-primary" id="public-apply">确认保存搜索设置</button>');
    $("#public-apply").onclick=()=>run(async()=>{
      replace(await api("save",{...draft,ticket:check.ticket,confirm:true}));
      toast("搜索设置已保存");
    });
  }
  function credential(m,clear){
    modal.show((clear?"清除":"配置")+" "+m.title+" 密钥", `<p>${esc(m.address)}</p>
      ${clear?"<p>只清除当前 Studio 账号的这份密钥，v3 仍保留自己的配置。</p>":
      '<label class="model-entry">新 API Key<input type="password" autocomplete="new-password" id="public-key" maxlength="4096"></label>'}
      <p>此项单独保存。搜索顺序和群范围的未保存编辑会保留。</p>`,
      cancel+`<button class="btn-primary" id="public-key-apply">确认${clear?"清除":"保存"}密钥</button>`);
    const input=$("#public-key");
    if(input){
      modal.element.addEventListener("close",()=>{input.value="";},{once:true});
      input.focus();
    }
    $("#public-key-apply").onclick=()=>run(async()=>{
      const text=input?.value?.trim()||"";
      if(input)input.value="";
      replace(await api("credential",{...addr(),provider:m.id,confirm:true,text,clear}),true);
      toast("密钥已"+(clear?"清除":"保存"));
    });
  }
  function trial(){
    const terms=state.value.groups.flatMap(g=>g.queries.map(query=>({room:g.room,query})));
    modal.show("选择已批准的查询",`<p>仅验证完整公开词的查询路径。不会发消息到群，也不请求 AI。</p>
      <label class="model-entry">群与查询词<select id="public-query">${terms.map((s,i)=>`<option value="${i}">${esc(group(s.room)?.name)} · ${esc(s.query)}</option>`).join("")}</select></label>`,
      cancel+'<button class="btn-primary" id="public-query-review">核对请求</button>');
    $("#public-query-review").onclick=()=>run(async()=>{
      const form={...addr(),...terms[+$("#public-query").value]};
      const check=await api("check",form);
      modal.show("确认试查一次",`<p>将查询词 <b>${esc(check.query)}</b> 按 ${check.providers.map(esc).join(" → ")} 尝试。缓存未命中时会发往外部并消耗额度。</p>`,
        cancel+'<button class="btn-primary" id="public-test">确认查询</button>');
      $("#public-test").onclick=()=>run(async()=>{
        const out=await api("test",{...form,ticket:check.ticket,confirm:true});
        if(!modal.element.open)return;
        modal.show("试查结果",`<h3>${esc(label[out.attempt.status]||"未完成")} · ${num(out.rows.length)} 条</h3>
          ${out.attempt.vendors.map(v=>`<p>${esc(v.provider)} · ${esc(label[v.status]||v.status)} · ${ms(v.elapsed_ms)}</p>`).join("")}
          ${out.rows.map(r=>`<h3>${esc(r.title)}</h3><p>${esc(r.snippet)}</p><small>${esc(r.url)}</small>`).join("")}`,
          '<button class="btn-primary" data-close>完成</button>');
        state=await api("open",{account});
        current().data.search=state;render();
      });
    });
  }
  async function previous(){
    const bundle=await request("/api/assistant/imported",{account,number:current().data.incoming.revision});
    const v=bundle.previous_search;
    modal.show("v3 的搜索顺序",`<p>${v.order.map(k=>esc(vendor(k)?.title||"模型链")).join(" → ")}。迁入不会自动启用外部请求。</p>
      ${v.models.length?`<h3>原有搜索模型备选</h3>${v.models.map((m,i)=>`<p>${i+1}. ${esc(m.service)} / ${esc(m.model)}</p>`).join("")}
      <p>原搜索模型超时 ${num(v.model_timeout)} 秒。这里只保留原配置供核对。当前搜索只按上方的独立 API 顺序执行。</p>`:""}`,
      '<button class="btn" data-close>关闭</button>');
  }
  panel.addEventListener("click",e=>{
    const el=e.target.closest("[data-search]");
    if(!el||el.disabled)return;
    const id=el.dataset.search;
    if(id==="save")return run(review);
    if(id==="key"||id==="clear")return credential(vendor(el.closest("[data-key]").dataset.key),id==="clear");
    if(id==="trial")return trial();
    if(id==="previous")return run(previous);
    if(id==="refresh"){
      const reload=()=>run(async()=>{replace(await api("open",{account}));toast("已读取搜索设置");});
      if(!dirty())return reload();
      modal.show("重新读取搜索设置","<p>将放弃未保存的搜索编辑。提示词与模型设置不变。</p>",
        cancel+'<button class="btn-primary" id="public-reload">放弃编辑并读取</button>');
      $("#public-reload").onclick=reload;
      return;
    }
    const i=+el.closest("[data-order]")?.dataset.order;
    if(id==="add"){
      const next=state.vendors.find(m=>!value.chain.some(s=>s.provider===m.id));
      if(next)value.chain.push({provider:next.id,timeout:next.timeout});
    }
    if(id==="remove")value.chain.splice(i,1);
    if(id==="up"||id==="down"){
      const j=i+(id==="up"?-1:1);
      [value.chain[i],value.chain[j]]=[value.chain[j],value.chain[i]];
    }
    render();
  });
  return {reset,view,dirty};
};
