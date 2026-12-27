(() => {
  "use strict";
  const {$,$$,esc,icon,num,date,request,field,dialog} = StudioConsole;
  const popup=dialog($("#ro-dialog")), origin=$("#ro-origin"), scope=$("#scope"), list=$("#ro-list");
  const tags={verified:"可核对本人",nickname:"仅昵称",unlinked:"未关联",unknown:"未记录身份",self:"机器人"};
  const badge=r=>`<span class="ro-badge b${parseInt(r.actor?.[0]||"0",16)%5}" aria-hidden="true">${r.tag==="self"?icon("bot"):esc(Array.from(r.name||r.sender||"?")[0])}</span>`;
  const target=()=>({account:group.account,room:group.room});
  const api=(name,params={})=>request("/api/rooms/"+name,{...target(),source:origin.value,...params});
  const qs=()=>new URLSearchParams(target()).toString();
  const isMembers=()=>location.hash==="#members";
  const blank=()=>({query:"",actor:"",day:""});
  let group,catalog,roster=[],page=null,active,params=blank(),back=null,run=0,pick=0,reading=0,selected="";
  const alert=msg=>field($("#room-note"),msg);
  const empty=s=>`<div class="ro-empty">${esc(s)}</div>`;
  const personLabel=p=>[p.name,tags[p.tag],p.shared?(p.member?"成员 "+p.member:"同名 · "+num(p.count)+" 条"):""].filter(Boolean).join(" · ");
  const excerpt=r=>`${r.start?"…":""}${esc(r.text)}${r.end<r.size?'… <span>展开</span>':""}`;
  const ordinal=t=>t?date(t).slice(0,10):"";
  function route(){
    const part=isMembers()?"members":"messages";
    history.replaceState(null,"","/rooms?"+qs()+(origin.value==="recent"?"&source=recent":"")+"#"+part);
    for (const a of $$(".room-tabs a")){
      const u=new URL(a.href);
      a.href=u.pathname+"?"+qs()+(u.pathname==="/rooms"&&origin.value==="recent"?"&source=recent":"")+u.hash;
      if(a.dataset.rooms===part)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");
    }
    if(AdminUI.offlineGovern)$("#ro-govern").href="/govern?"+qs();
    else $("#ro-delta").hidden=origin.value!=="recent";
    $("#ro-chat").hidden=isMembers();
    $("#ro-members").hidden=!isMembers();
    document.title=(isMembers()?"群成员":"群消息")+AdminUI.titleSuffix;
  }
  function invalidate(){
    run++;pick++;reading++;
    if(popup.element.open)popup.element.close();
    alert("");
  }
  function assignFilters(values){
    $("#ro-text").value=values.query||"";
    $("#ro-who").value=values.actor||"";
    $("#ro-day").value=values.day||"";
    const extra=Boolean(values.actor||values.day);
    $("#ro-more").innerHTML=icon("filter")+(extra?"已筛选":"筛选");
  }
  function describe(){
    const count=roster.filter(p=>p.tag==="verified").length;
    const source=origin.value==="archive"?"Studio 存档":"当前只读消息源";
    $("#room-description").textContent=isMembers()?
      `${source} · ${num(roster.length)} 组发言记录 · ${num(count)} 位可按本人核对。显示名相同的记录分别保留。`:
      `${source}${page?.latest?" · 最近一条 "+date(page.latest):""}。${origin.value==="archive"?"从群友的原话可以进入检索试查。":"这里只读取消息，不会写回 Studio。"}`;
  }
  function identityHint(m){
    const person=roster.find(p=>p.actor===m.actor);
    if(!person?.shared)return tags[m.tag];
    return person.member?"同名 · 编号 "+person.member:"同名 · "+tags[m.tag];
  }
  function row(m,i,focus){
    const label=identityHint(m);
    return `<article class="ro-line ${m.tag==="self"?"own":""} ${m.ref===focus?"focused":""}">
      ${badge(m)}<div class="ro-text"><header>
      ${m.actor?`<button class="ro-by" data-person="${i}" title="查看发言者">${esc(m.sender)}</button>`:`<b>${esc(m.sender)}</b>`}
      ${m.tag!=="verified"||label!==tags[m.tag]?`<small class="${label.startsWith("同名")?"ro-shared":""}">${esc(label)}</small>`:""}<time>${date(m.at).slice(11)}</time></header>
      <button class="ro-message" data-read="${i}">${excerpt(m)}</button></div>
      <button class="quiet" data-read="${i}" aria-label="查看第 ${i+1} 条消息">${icon("next")}</button>
    </article>`;
  }
  function draw(prefer="bottom"){
    let day="";
    list.innerHTML=page.rows.map((r,i)=>{
      const stamp=ordinal(r.at),label=day===stamp?"":`<div class="ro-date">${stamp}</div>`;
      day=stamp;
      return label+row(r,i,active.direction==="around"&&active.anchor);
    }).join("")||empty(AdminUI.offlineGovern?"这个范围内没有消息。可以清除筛选或切换群。":"这个范围内没有消息。可以清除筛选或切换消息来源。");
    $("#ro-older").disabled=!page.older||!page.rows.length;
    $("#ro-newer").disabled=!page.newer||!page.rows.length;
    $("#ro-back").hidden=!back;
    $("#ro-range").textContent=page.rows.length?
      `${date(page.rows[0].at).slice(5,16)} – ${date(page.rows.at(-1).at).slice(5,16)}`:"未找到发言";
    $("#ro-hint").textContent=active.direction==="around"?"已定位原话，前后发言按时间排列":
      `本页 ${num(page.rows.length)} 条 · ${active.query||active.actor||active.day?"已筛选":"按发言顺序排列"}`;
    describe();
    const scroller=$("#ro-scroll"),focus=list.querySelector(".focused");
    scroller.scrollTop=focus?scroller.scrollTop+focus.getBoundingClientRect().top-scroller.getBoundingClientRect().top-(scroller.clientHeight-focus.offsetHeight)/2:
      prefer==="top"?0:scroller.scrollHeight;
  }
  async function messages(filter=blank(),prefer,scroll){
    const id=++run;
    active=filter;
    alert("");
    $("#ro-older").disabled=$("#ro-newer").disabled=true;
    $("#ro-range").textContent="读取中…";
    list.replaceChildren();
    try{
      const result=await api("messages",filter);
      if(id!==run)return;
      page=result;
      draw(prefer);
      if(Number.isFinite(scroll))$("#ro-scroll").scrollTop=scroll;
    }catch(e){
      if(id!==run)return;
      $("#ro-range").textContent="暂不可用";
      alert(e.message);
    }
  }
  function reset(filter=blank()){
    back=null;params=filter;
    assignFilters(filter);
    messages(filter);
  }
  function around(ref){
    if(!isMembers()&&!back)back={active,params,scroll:$("#ro-scroll").scrollTop};
    if(isMembers()){
      back=null;
      history.replaceState(null,"","#messages");
      route();
    }
    params=blank();assignFilters(params);
    messages({...params,anchor:ref,direction:"around"});
  }
  function byAuthor(actor){
    if(isMembers()){history.replaceState(null,"","#messages");route();}
    reset({...blank(),actor});
  }
  async function detail(item){
    const ticket=++reading;
    const valid=()=>ticket===reading&&popup.element.open;
    popup.show("发言详情",`<h3>${esc(item.sender)}</h3><small>${date(item.at)}　${esc(identityHint(item))}</small>
      <div class="ro-detail"></div><button class="text-link" id="ro-rest" hidden></button>`,
      `${item.actor?'<button class="btn" id="ro-only">只看此人</button>':""}
      ${item.discussion?`<a class="btn" href="/studio?${qs()}#lab/history/${esc(item.discussion)}">用原话试查 ${icon("next")}</a>`:""}
      <button id="ro-near" class="btn-primary">看前后发言</button>`);
    $("#ro-near").onclick=()=>{popup.element.close();around(item.ref);};
    if(item.actor)$("#ro-only").onclick=()=>{popup.element.close();byAuthor(item.actor);};
    const body=popup.body.querySelector(".ro-detail"),rest=$("#ro-rest");
    let offset=0;
    const show=r=>{
      body.append(document.createTextNode(r.text));offset=r.end;
      rest.hidden=r.end>=r.size;
      rest.textContent=`继续阅读 · 剩余 ${num(r.size-r.end)} 字`;
    };
    async function more(){
      rest.disabled=true;
      field(popup.notice,"");
      try{
        const r=await api("detail",{ref:item.ref,offset});
        if(valid())show(r);
      }catch(e){if(valid())field(popup.notice,e.message);}
      finally{if(valid())rest.disabled=false;}
    }
    rest.onclick=more;
    if(item.start||item.end<item.size)await more();else show(item);
  }
  function people(){
    const match=$("#ro-person").value.trim().toLowerCase(), tag=$("#ro-status").value;
    const rows=roster.filter(p=>(!tag||(tag==="verified"?p.tag==="verified":p.tag!=="verified"&&p.tag!=="self"))
      && [p.name,...p.aliases].some(s=>s.toLowerCase().includes(match)));
    if($("#ro-sort").value==="count")rows.sort((a,b)=>b.count-a.count);
    if(!rows.some(p=>p.actor===selected))selected=rows[0]?.actor||"";
    $("#ro-people").innerHTML=rows.map(p=>`<button data-actor="${esc(p.actor)}" aria-pressed="${p.actor===selected}">
      ${badge(p)}<span><b>${esc(p.name)}</b><small>${tags[p.tag]}${p.shared?p.member?" · 编号 "+p.member:" · 同名":""} · ${num(p.count)} 条</small></span>${icon("next")}</button>`).join("")||empty("没有相符的成员");
    if(rows.length)person(selected);
    else{pick++;$("#ro-person-info").innerHTML=empty("请调整昵称或身份筛选。");}
  }
  async function person(actor,go=false){
    const id=++pick;
    selected=actor;
    $$("#ro-people button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.actor===actor)));
    const host=$("#ro-person-info");
    if(!actor){
      host.innerHTML=empty("这部分原记录未提供发言者标识，无法归属到具体成员。");
      return;
    }
    host.innerHTML=empty("正在核对本群记录…");
    try{
      const res=await api("member",{actor});
      if(id!==pick)return;
      const p=res.info;
      const day=ordinal(p.last);
      const known=p.tag==="verified";
      const profiles=[["本群近况",p.recent],["本群资料",p.local],["成员全局资料",p.profile]];
      host.innerHTML=`<div class="ro-person-heading">${badge(p)}<div><h3>${esc(p.name)}
        <small class="${known?"checked":""}">${tags[p.tag]}${p.member?" · 编号 "+num(p.member):""}</small></h3>
        <small>发言 ${num(p.count)} 条${p.last?" · 最近 "+date(p.last):""}</small></div></div>
        ${p.aliases.length?`<p class="ro-tagline">其他显示名　${esc(p.aliases.join("、"))}</p>`:""}
        ${p.shared?'<p class="ro-caution">相同显示名曾对应不同记录。这里只列出同一发言标识下的记录。</p>':""}
        ${!known&&p.tag!=="self"?'<p class="ro-caution">还没有可靠的本人关联。可查看这些原话，暂不按本人生成近况。</p>':""}
        <div class="ro-actions"><button class="btn-primary" id="person-lines">查看发言</button>
        ${known?`<a class="btn" href="/govern?${qs()}&memberDay=${origin.value==="archive"?day:"latest"}&focusMember=${p.member}">核对存档近况</a>`:""}</div>
        ${profiles.filter(r=>r[1]).map(([title,text])=>`<details><summary>${title}</summary><p>${esc(text)}</p></details>`).join("")}
        <h4>最近发言</h4>${res.messages.map((m,i)=>`<button class="ro-quote" data-near="${i}"><time>${date(m.at)}</time>${excerpt(m)}</button>`).join("")||empty("这个来源中还没有发言。")}`;
      $("#person-lines").onclick=()=>byAuthor(actor);
      host.querySelectorAll("[data-near]").forEach(b=>b.onclick=()=>detail(res.messages[Number(b.dataset.near)]));
      host.scrollTop=0;
      if(go&&$("#room-work").clientWidth<=625)host.scrollIntoView({block:"start"});
    }catch(e){if(id===pick)host.innerHTML=empty(e.message);}
  }
  function openPerson(actor){
    selected=actor;
    $("#ro-status").value=$("#ro-person").value="";
    history.replaceState(null,"","#members");
    route();describe();people();
    const b=$("#ro-people [aria-pressed=true]");
    if(b)b.scrollIntoView({block:"nearest"});
    if($("#room-work").clientWidth<=625)$("#ro-person-info").scrollIntoView({block:"start"});
  }
  async function refresh(reuse=false){
    invalidate();
    group=catalog.groups[Number(scope.value)];
    if(!group)return;
    const id=run;
    $("#room-title").textContent=$("#group-name").textContent=$("#mobile-group").textContent=group.name;
    $("#owner").textContent=group.owner;
    AdminUI.setScope(group.account,group.room);
    try{localStorage.setItem("studio.scope",group.account+"/"+group.room);}catch{}
    $("#ro-list").innerHTML=$("#ro-person-info").innerHTML=empty("正在核对群记录…");
    $("#ro-range").textContent=$("#ro-hint").textContent="";
    $("#ro-people").replaceChildren();
    $("#ro-who").innerHTML='<option value="">全部发言者</option>';
    $("#ro-older").disabled=$("#ro-newer").disabled=true;
    $("#ro-back").hidden=true;
    $("#ro-filter").inert=true;
    page=back=null;
    roster=[];
    if(!reuse){
      selected="";params=blank();
      $("#ro-status").value=$("#ro-person").value="";
      assignFilters(params);
    }
    route();describe();
    if(!AdminUI.offlineGovern){
      const policyGroup=group;
      $("#ro-policy").textContent="回复规则";
      api("policy").then(result=>{
        if(group===policyGroup)$("#ro-policy").textContent=result.value.paused?"回复规则 · 已暂停":"回复规则";
      }).catch(()=>{});
    }
    try{
      const info=await api("members");
      if(id!==run)return;
      roster=info.rows;
      for(const p of roster.filter(r=>r.actor)) $("#ro-who").add(new Option(personLabel(p),p.actor));
      $("#ro-filter").inert=false;
      describe();
      if(isMembers())people();
      else{assignFilters(params);await messages(params);}
    }catch(e){
      if(id!==run)return;
      $("#ro-list").innerHTML=$("#ro-person-info").innerHTML=empty("没有读取到成员记录。");
      alert(e.message);
    }
  }
  async function compare(){
    const token=++reading,valid=()=>token===reading&&popup.element.open;
    popup.show("核对新增消息","<p>正在比对本群消息的来源和内容，检查同一时刻和后来补到的发言。此步只读。</p>");
    try{
      const p=await api("compare");
      if(!valid())return;
      if(!p.count){
        popup.show("本群存档已齐全",`<p>核对了 ${num(p.checked)} 条来源记录，没有需要补入的新消息。</p>`,
          '<button class="btn" data-close>关闭</button>');
        return;
      }
      popup.show("核对本群增量",`<h3>${esc(group.name)} · 可补入 ${num(p.count)} 条</h3>
        <p>已核对 ${num(p.checked)} 条。待补消息的发言时间从 ${date(p.earliest)} 到 ${date(p.latest)}。其中 ${num(p.late)} 条不晚于现有存档的最后一条。</p>
        <p class="ro-caution">包括这个群所有未存档的原始消息，和当前筛选无关。本次确认后新到的消息留到下次核对。</p>
        <p>会先新建成套备份，预计占用 ${(p.backup/1048576).toFixed(1)} MiB，再写入 Studio 并更新当前全文副本。已有备份不变。不会改动来源、代替群友回答、调用模型或发布知识。</p>
        <label class="ro-approve"><input id="ro-consent" type="checkbox">确认补入以上 ${num(p.count)} 条原始消息，供后续查询和整理。</label>`,
        '<button class="btn" data-close>暂不补入</button><button class="btn-primary" id="ro-append" disabled>备份并补入</button>');
      const confirm=$("#ro-append");
      $("#ro-consent").onchange=e=>confirm.disabled=!e.target.checked;
      confirm.onclick=async()=>{
        if(!valid()||!$("#ro-consent").checked)return;
        const stopClose=e=>e.preventDefault();
        popup.element.addEventListener("cancel",stopClose);
        popup.element.querySelectorAll("button,input").forEach(b=>b.disabled=true);
        popup.body.innerHTML="<p>正在重新核对原话、备份并补入。完成后会检查全文副本，请留在本页。</p>";
        try{
          const result=await api("append",{limit:p.limit,ticket:p.ticket,confirm:true});
          if(!valid())return;
          popup.show("已补入 Studio 存档",`<h3>新增 ${num(result.inserted)} 条原始消息</h3>
            <p>${result.ready?"当前全文副本已对齐。现在可以在存档中定位消息。":"存档已更新，索引尚未核对成功。请从当前存档重建全文副本，无需重新补入。"}</p>
            <p>本机成套备份 · ${esc(result.backup)}</p>`,
            '<button class="btn" data-close>关闭</button><button class="btn-primary" id="ro-open-archive">查看存档</button>');
          $("#ro-open-archive").onclick=()=>{popup.element.close();origin.value="archive";refresh();};
        }catch(e){
          if(valid())popup.show("需要重新核对",`<p>${esc(e.message)}</p><p>先看存档及运行日志。若连接中断，请重新核对差异，避免直接重复提交。</p>`,'<button class="btn" data-close>关闭</button>');
        }finally{
          popup.element.removeEventListener("cancel",stopClose);
          popup.element.querySelector(".console-dialog-head button").disabled=false;
        }
      };
    }catch(e){if(valid())field(popup.notice,e.message);}
  }
  if(!AdminUI.offlineGovern)$("#ro-delta").onclick=compare;
  if(!AdminUI.offlineGovern)$("#ro-policy").onclick=async()=>{
    const token=++reading, valid=()=>token===reading&&popup.element.open;
    popup.show("本群回复规则", "<p>正在读取当前设置…</p>");
    try {
      const saved=await api("policy");
      if(!valid())return;
      const v=saved.value;
      popup.show("本群回复规则", `<form id="ro-policy-form" class="ro-policy-form">
        <p>${esc(group.name)}${saved.shadow?" · 当前处于禁发预演":""}</p>
        <label class="ro-policy-toggle"><input id="rp-paused" type="checkbox" ${v.paused?"checked":""}>暂停本群自动回复</label>
        <small>暂停后继续接收群消息。恢复时从新的呼叫开始处理。</small>
        <label for="rp-names">群里怎么称呼机器人</label>
        <textarea id="rp-names" rows="3" maxlength="600" placeholder="${esc(saved.name)}">${esc(v.names.join("\n"))}</textarea>
        <small>每行一个称呼，留空沿用账号名称。称呼和 @ 可以触发回复。</small>
        <label for="rp-mode">何时回应</label>
        <select id="rp-mode"><option value="mention">被叫到时回应</option><option value="all">回应每条可处理的文字消息</option></select>
        <label for="rp-gap">两次回复至少间隔多少秒</label>
        <input id="rp-gap" type="number" min="0" max="3600" step="1" value="${v.cooldown_seconds}" required>
        <small>0 表示连续处理。间隔内的呼叫保留为聊天背景。</small>
        <p class="ro-caution">保存后立即应用到本群。正在排队或生成的旧任务会结束，已有分段的任务保留回执供核对。</p>
      </form>`, '<button class="btn" data-close>取消</button><button class="btn-primary" type="submit" form="ro-policy-form">保存规则</button>');
      $("#rp-mode").value=v.require_mention?"mention":"all";
      $("#ro-policy-form").onsubmit=async e=>{
        e.preventDefault();
        const value={paused:$("#rp-paused").checked, names:$("#rp-names").value.split(/\n/).map(s=>s.trim()).filter(Boolean),
          require_mention:$("#rp-mode").value==="mention", cooldown_seconds:Number($("#rp-gap").value)};
        const button=popup.footer.querySelector('[type="submit"]');
        button.disabled=true;field(popup.notice,"");
        try {
          const result=await api("save_policy",{value,basis:saved.basis,confirm:true});
          if(!valid())return;
          $("#ro-policy").textContent=result.value.paused?"回复规则 · 已暂停":"回复规则";
          popup.show("本群规则已保存", `<p>${result.value.paused?"本群自动回复已暂停。":"本群将按新的呼叫方式处理消息。"}</p>
            ${result.retired?`<p>已结束 ${num(result.retired)} 个旧任务，可在运行记录中查看。</p>`:""}`, '<button class="btn-primary" data-close>完成</button>');
        }catch(error){if(valid()){field(popup.notice,error.message);button.disabled=false;}}
      };
    }catch(error){if(valid())field(popup.notice,error.message);}
  };
  function filterOpen(open){
    $("#ro-filter").classList.toggle("open",open);
    $("#ro-more").setAttribute("aria-expanded",String(open));
  }
  $("#ro-more").onclick=()=>filterOpen(!$("#ro-filter").classList.contains("open"));
  $("#ro-filter").onsubmit=e=>{
    filterOpen(false);
    e.preventDefault();
    reset({day:$("#ro-day").value,actor:$("#ro-who").value,query:$("#ro-text").value.trim()});
  };
  $("#ro-filter").onreset=e=>{e.preventDefault();filterOpen(false);reset();};
  $("#ro-latest").onclick=()=>reset();
  $("#ro-back").onclick=()=>{
    if(!back)return;
    const saved=back;back=null;
    params=saved.params;assignFilters(params);messages(saved.active,null,saved.scroll);
  };
  $("#ro-older").onclick=()=>messages({...params,direction:"older",anchor:page.rows[0].ref});
  $("#ro-newer").onclick=()=>messages({...params,direction:"newer",anchor:page.rows.at(-1).ref},"top");
  list.onclick=e=>{
    const b=e.target.closest("button");
    if(!b||!page)return;
    if(b.dataset.person)openPerson(page.rows[Number(b.dataset.person)].actor);
    if(b.dataset.read)detail(page.rows[Number(b.dataset.read)]);
  };
  $("#ro-people").onclick=e=>{
    const b=e.target.closest("[data-actor]");
    if(b)person(b.dataset.actor,true);
  };
  $("#ro-person").oninput=people;
  $("#ro-status").onchange=$("#ro-sort").onchange=people;
  scope.onchange=origin.onchange=()=>refresh();
  $("#ro-reload").onclick=()=>refresh(true);
  window.addEventListener("hashchange",()=>{if(group)refresh(true);});
  async function open(update=false){
    catalog=await request("/api/rooms/open",{});
    if(!catalog.groups.length){
      const panel=$("#archive-sync");
      if(panel)panel.open=true;
      $("#room-work").hidden=true;
      $("#room-loading").hidden=false;
      scope.replaceChildren();
      scope.disabled=true;
      group=null;
      $("#group-name").textContent="暂无群聊";
      $("#room-loading").textContent=panel?"本地还没有存档。请在上方选择一个群同步历史。":"当前没有可用的群。";
      return;
    }
    const query=new URLSearchParams(location.search);
    let saved;
    try{saved=localStorage.getItem("studio.scope");}catch{}
    scope.innerHTML=catalog.groups.map((p,i)=>`<option value="${i}">${esc(p.owner)} · ${esc(p.name)}</option>`).join("");
    const exact=query.has("account")||query.has("room");
    const at=catalog.groups.findIndex(p=>exact?p.account===Number(query.get("account"))&&p.room===Number(query.get("room")):p.account+"/"+p.room===saved);
    scope.value=String(Math.max(0,at));
    scope.disabled=catalog.groups.length<2;
    // Refresh the picker without closing a detail dialog or resetting a reader's filters.
    if(update&&group&&at>=0)return;
    if(!AdminUI.offlineGovern){
      $("#ro-origin option[value=recent]").disabled=!catalog.recent;
      if(catalog.recent&&at>=0&&query.get("source")==="recent")origin.value="recent";
    }
    $("#room-loading").hidden=true;
    $("#room-work").hidden=false;
    await refresh();
    if(exact&&at<0)alert("原账号或群不可用，已切回可用群的 Studio 存档。");
  }
  const opened=open().catch(e=>{$("#room-loading").hidden=true;alert(e.message);});
  if(AdminUI.offlineGovern&&$("#archive-sync")){
    window.mountArchiveSync(async changed=>{
      await opened;
      const previous=group;
      await open(true);
      const scroll=$("#ro-scroll");
      if(changed&&previous&&previous===group&&changed.account===group.account&&changed.room===group.room&&
          page&&!isMembers()&&!active.direction&&!active.query&&!active.actor&&!active.day&&
          !document.querySelector("dialog[open]")&&scroll.scrollHeight-scroll.clientHeight-scroll.scrollTop<8)
        await refresh(true);
    },async(account,room)=>{
      await opened;
      const i=catalog?.groups.findIndex(p=>p.account===account&&p.room===room)??-1;
      if(i<0)throw new Error("当前存档中没有找到这个群，请刷新页面后核对。");
      scope.value=String(i);
      history.replaceState(null,"","#messages");
      $("#archive-sync").open=false;
      await refresh();
      $("#ro-scroll").focus({preventScroll:true});
    });
  }
})();
