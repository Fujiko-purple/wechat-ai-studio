(() => {
  "use strict";
  const {$,$$,esc,num,date,request,field}=StudioConsole;
  const picker=$("#scope"),panels=$("#or-panels"),detail=$("#or-detail");
  let groups=[],group=null,page=1,pages=1,rows=[],current=null,generation=0,detailSerial=0,loading=false;
  const target=()=>({account:group.account,room:group.room});
  const api=(action,body={})=>request("/api/originals/"+action,body);
  const query=()=>$("#or-query").value.trim();
  const category=()=>$("#or-category").value;
  const relation=r=>({unmapped:"未建立治理关联",target_missing:"原关联条目不可用",source_changed:"原库有新版本",same_source:"与迁入时原文一致"}[r.mapping_difference]||
    (r.target_object_id?"已有知识关联":"待核对关联"));
  function tags(r){return `<div class="or-tags"><span>${esc(r.category||"原库未分类")}</span>${r.enabled===false||r.enabled===0?'<span class="warn">原库已停用</span>':""}<span class="${r.mapping_difference==="source_changed"?"warn":""}">${esc(relation(r))}</span></div>`;}
  // Scope and document identifiers can be bookmarked. Keep the operator's
  // search and private category names out of URLs and access logs.
  function URLstate(){
    const params=new URLSearchParams(target());
    if(!query()&&!category()&&page>1)params.set("page",page);
    if(current!==null)params.set("id",current);
    history.replaceState(null,"","/originals?"+params);
  }
  function list(){
    $("#or-list").innerHTML=rows.map(r=>`<button class="or-row" data-id="${esc(r.id)}" aria-current="${String(r.id)===String(current)}"><h3>${esc(r.title||"未命名原件")}</h3>${tags(r)}<p>${esc(r.excerpt||"没有正文节选，打开查看原件信息。")}</p><small>原库编号 ${esc(r.source_pk)} · 第 ${num(r.revision)} 版</small></button>`).join("")||'<div class="or-empty"><h3>没有匹配的原始资料</h3><p>可以调整搜索词和原分类；尚未迁入的资料不会用示例填充。</p></div>';
    $("#or-page").textContent=`${page} / ${pages}`;$("#or-prev").disabled=loading||page<=1;$("#or-next").disabled=loading||page>=pages;
  }
  async function open(id,{navigate=false}={}){
    id=Number(id);if(!Number.isSafeInteger(id)||id<=0)return;
    const requestScope=generation,serial=++detailSerial;
    current=id;
    for (const row of $$("#or-list [data-id]")) row.setAttribute("aria-current",String(row.dataset.id===String(id)));
    URLstate();
    panels.classList.add("open");
    detail.innerHTML='<p role="status">正在读取完整原文…</p>';
    if(navigate)requestAnimationFrame(()=>{
      if(requestScope!==generation||serial!==detailSerial)return;
      detail.closest(".or-detail-panel").scrollIntoView({block:"start"});
      if(matchMedia("(max-width:800px)").matches)$("#or-back").focus({preventScroll:true});
    });
    try{
      const r=await api("detail",{...target(),id});if(requestScope!==generation||serial!==detailSerial)return;
      detail.innerHTML=`<h2>${esc(r.title||"未命名原件")}</h2>${tags(r)}<div class="or-meta"><span>第 ${num(r.revision)} 版</span><span>记录于 ${esc(date(r.observed_at))}</span></div>
        <p class="or-detail-note">${r.mapping_difference==="source_changed"?"原库内容已有更新，对应的治理知识不会被自动覆盖。请核对差异后再决定如何整理。":"此处保留原件供核对。正式知识的整理与发布状态请在关联条目或治理任务中查看。"}</p>
        <div class="or-links">${r.target_object_id?`<a class="btn" href="/wiki/${encodeURIComponent(r.target_object_id)}">查看关联知识</a>`:""}<a class="text-link" href="/govern?${new URLSearchParams(target())}">打开本群知识管家</a></div>
        <div class="or-meta"><span id="or-source"></span><span id="or-tags"></span></div><pre class="or-content" id="or-content"></pre>`;
      $("#or-source").textContent=r.source?"原来源 · "+(typeof r.source==="string"?r.source:JSON.stringify(r.source)):"";
      $("#or-tags").textContent=r.tags?"原标签 · "+(Array.isArray(r.tags)?r.tags.join("、"):String(r.tags)):"";
      $("#or-content").textContent=r.content||"原件没有正文。";
    }catch(e){
      if(requestScope!==generation||serial!==detailSerial)return;
      if([401,403].includes(e.status)){clearPanels();$("#or-total").textContent="资料不可用";field($("#or-alert"),e.message);return;}
      detail.replaceChildren();
      const p=document.createElement("p");p.setAttribute("role","alert");p.textContent=e.message;detail.append(p);
    }
  }
  async function load(wanted=null){
    if(!group)return;const scopeToken=++generation;detailSerial++;loading=true;field($("#or-alert"),"");
    $("#or-list").setAttribute("aria-busy","true");
    const selection=category();$("#or-clear").hidden=!query()&&!selection;
    try{
      const data=await api("list",{...target(),query:query(),category:selection,page});if(scopeToken!==generation)return;
      rows=data.rows;page=data.page;pages=data.pages;current=null;
      if(page>pages){page=pages;await load(wanted);return;}
      const choices=[...new Set([...(data.categories||[]),...(selection?[selection]:[])])];
      $("#or-category").innerHTML='<option value="">全部原分类</option>'+choices.map(c=>`<option value="${esc(c)}">${esc(c||"原库未分类")}</option>`).join("");$("#or-category").value=selection;
      $("#or-total").textContent=`当前范围 ${num(data.total)} 份原件`;
      const report=data.report||{};$("#or-report").textContent=Number.isFinite(report.messages_inserted)?`最近补入 ${num(report.messages_inserted)} 条原话`:"";
      loading=false;list();URLstate();panels.hidden=false;
      $("#or-list").scrollTop=0;
      detail.innerHTML='<div class="or-empty"><h3>选择一份原始资料</h3><p>查看原文与现有知识的关联。</p></div>';panels.classList.remove("open");
      if(wanted!==null&&wanted!=="")await open(wanted,{navigate:true});
      else if(rows.length&&!matchMedia("(max-width:800px)").matches)await open(rows[0].id);
    }catch(e){
      if(scopeToken!==generation)return;
      if([401,403,404].includes(e.status))clearPanels();
      if(panels.hidden)$("#or-total").textContent="暂时无法读取资料";
      field($("#or-alert"),e.message+(panels.hidden?"":" 保留上次结果，请重试。"));
    }finally{
      if(scopeToken===generation){loading=false;$("#or-list").removeAttribute("aria-busy");}
    }
  }
  function clearPanels(){
    rows=[];current=null;detail.replaceChildren();$("#or-list").replaceChildren();
    $("#or-total").textContent="正在读取资料…";$("#or-report").textContent="";
    panels.hidden=true;panels.classList.remove("open");
  }
  async function choose(first=false){
    generation++;detailSerial++;group=groups[Number(picker.value)];if(!group)return;
    $("#owner").textContent=group.owner;$("#group-name").textContent=$("#mobile-group").textContent=group.name;AdminUI.setScope(group.account,group.room);
    picker.disabled=groups.length<2;$("#or-govern").href="/govern?"+new URLSearchParams(target());$("#or-views").href="/views?"+new URLSearchParams(target());
    const params=first?new URLSearchParams(location.search):new URLSearchParams(),requested=Number(params.get("page"));page=Number.isSafeInteger(requested)&&requested>0?requested:1;
    $("#or-query").value=params.get("query")||"";const old=params.get("category")||"";$("#or-category").innerHTML='<option value="">全部原分类</option>'+(old?`<option value="${esc(old)}">${esc(old)}</option>`:"");$("#or-category").value=old;
    clearPanels();
    field($("#or-alert"),"");
    AdminUI.drawer(false);
    try {localStorage.setItem("studio.scope",group.account+"/"+group.room);} catch {}
    if(!first)URLstate();
    await load(params.get("id"));
  }
  picker.onchange=()=>choose();$("#or-search").onsubmit=e=>{e.preventDefault();page=1;load();};
  $("#or-category").onchange=()=>{page=1;load();};$("#or-clear").onclick=()=>{$("#or-query").value="";$("#or-category").value="";page=1;load();};
  $("#or-list").onclick=e=>{const b=e.target.closest("[data-id]");if(b&&!loading){const row=rows.find(r=>String(r.id)===b.dataset.id);if(row)open(row.id,{navigate:true});}};
  $("#or-prev").onclick=()=>{if(!loading&&page>1){page--;load();}};$("#or-next").onclick=()=>{if(!loading&&page<pages){page++;load();}};
  $("#or-back").onclick=()=>{const selected=current;panels.classList.remove("open");current=null;detailSerial++;URLstate();
    const row=$$("#or-list [data-id]").find(b=>b.dataset.id===String(selected));
    if(row){row.setAttribute("aria-current","false");row.scrollIntoView({block:"nearest"});row.focus({preventScroll:true});}
  };
  api("open").then(data=>{groups=data.groups;if(!groups.length){$("#or-total").textContent="没有已授权的账号与群。";return;}
    picker.innerHTML=groups.map((g,i)=>`<option value="${i}">${esc(g.owner)} · ${esc(g.name)}</option>`).join("");
    const q=new URLSearchParams(location.search), pinned=q.has("account")||q.has("room");
    let saved;
    try {saved=localStorage.getItem("studio.scope");}catch{}
    const i=groups.findIndex(g=>pinned ? String(g.account)===q.get("account")&&String(g.room)===q.get("room") : g.account+"/"+g.room===saved);
    if(pinned&&i<0){
      picker.value="";picker.disabled=false;$("#or-total").textContent="请重新选择账号与群";
      field($("#or-alert"),"此链接的账号或群不可用。");return;
    }
    picker.value=String(Math.max(0,i));$("h1").textContent="原始资料";return choose(true);
  }).catch(e=>field($("#or-alert"),e.message));
})();
