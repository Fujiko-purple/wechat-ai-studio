(() => {
  "use strict";
  const {$,$$,esc,num,date,request,field,toast,dialog}=StudioConsole;
  const popup=dialog($("#games-dialog")),scope=$("#scope"),mode=$("#games-mode");
  const showExamples=document.body.dataset.showExamples==="true";
  let catalog,group,live,records,mappings={},generation=0,dirty=false,busy=false;
  const target=()=>({account:group.account,room:group.room});
  const api=(action,extra={})=>request("/api/games/"+action,{...target(),...extra});
  const empty=text=>`<p class="games-empty">${esc(text)}</p>`;
  const error=text=>field($("#games-error"),text);
  const clone=value=>JSON.parse(JSON.stringify(value));
  const faceKey=card=>{const item=catalog.cards.find(c=>c.name===card?.name);return item?item.id+(card.reversed?"-rev":"-up"):"";};
  function image(card){
    const uid=live.config.tarot_assets[faceKey(card)];
    return uid?`<img class="tarot-image" loading="lazy" src="/api/media/${group.account}/${encodeURIComponent(uid)}/image" alt="${esc(card.name)}${card.reversed?"逆位":"正位"}牌面">`:"";
  }
  function imageErrors(){ $$(".tarot-image").forEach(img=>img.onerror=()=>{img.hidden=true;}); }
  function settings(){
    $("#games-inherit").checked=live.stored.inherit;
    $("#games-enabled").checked=live.config.enabled&&live.config.features.tarot;
    $("#games-expressive").checked=live.config.expressive;
    mappings=clone(live.config.tarot_assets);
    $("#games-overrides").disabled=live.stored.inherit;
    $("#games-origin").textContent=live.origin+` · ${live.config.enabled&&live.config.features.tarot?"塔罗已启用":"塔罗已停用"}`;
    $("#games-subtitle").textContent=group.name+" · 每位成员每天一张塔罗牌";
  }
  function render(practice){
    const usage=records.usage.tarot;
    $("#games-counts").textContent=`今天 ${num(usage.today)} 次 · 近7天 ${num(usage.week)} 次 · 当前显示最近 ${num(records.history.length)} 条`;
    $("#games-history").innerHTML=records.history.map(r=>`<article><b>${esc(r.name)}</b><small> · ${r.at?date(r.at):esc(r.day||"历史记录")}</small>${image(r.card)}<p>${esc(r.text)}</p></article>`).join("")||empty("这个范围内尚无抽牌记录。");
    if($("#games-feed"))$("#games-feed").innerHTML=(practice?.feed||[]).map(r=>`<article><small>${esc(r.actor)} · ${r.at?date(r.at):"历史抽牌"}</small><p>${esc(r.text)}</p></article>`).join("")||empty("选择一个虚拟角色开始试抽。");
    imageErrors();
  }
  async function refresh(){
    const id=++generation; error("");
    try{
      const [runtime,chosen,practice]=await Promise.all([api("status",{mode:"runtime"}),api("status",{mode:showExamples?mode.value:"runtime"}),showExamples?api("status",{mode:"practice"}):Promise.resolve(null)]);
      if(id!==generation)return;
      if(!dirty){live=runtime;settings();}
      records=chosen;render(practice);
    }catch(e){if(id===generation)error(e.message);}
  }
  $("#games-inherit").onchange=()=>{$("#games-overrides").disabled=$("#games-inherit").checked;dirty=true;};
  $("#games-settings").oninput=()=>{dirty=true;};
  $("#games-settings").onsubmit=async event=>{
    event.preventDefault();const id=generation,form=event.target;
    const config={enabled:$("#games-enabled").checked,features:{tarot:true},inherit:$("#games-inherit").checked,expressive:$("#games-expressive").checked,tarot_assets:mappings};
    form.inert=true;
    try{await api("save",{revision:live.revision,config,confirm:true});if(id===generation){dirty=false;await refresh();toast("本群塔罗设置已保存。");}}
    catch(e){if(id===generation)error(e.message);}finally{form.inert=false;}
  };
  if($("#games-play"))$("#games-play").onsubmit=async event=>{
    event.preventDefault();if(busy)return;busy=true;event.target.inert=true;const id=generation;
    try{
      const r=await api("play",{player:$("#games-player").value,command:"抽塔罗",event:crypto.randomUUID()});
      if(id!==generation)return;
      $("#games-result").innerHTML=`${r.card?image(r.card):""}<b>${esc(r.card?.name||"当天牌义")}${r.card?(r.card.reversed?" · 逆位":" · 正位"):""}</b><p>${esc(r.text)}</p>${r.repeated?"<small>沿用这个角色今天抽到的牌。</small>":""}`;
      imageErrors();await refresh();
    }catch(e){if(id===generation)error(e.message);}finally{busy=false;event.target.inert=false;}
  };
  function mapper(host,value){
    const owner=group;let options=[],selected=String(catalog.cards[0].id),lookup=0;
    host.innerHTML=`<div class="tarot-mapper"><label>选择牌面<select data-card>${catalog.cards.map(c=>`<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select></label><div class="tarot-search"><input data-query maxlength="80" placeholder="按素材名称查找" aria-label="查找牌面素材"><button type="button" class="btn" data-search>查找</button></div><small data-hint></small><div class="tarot-map-faces">${["up","rev"].map(k=>`<label>${k==="up"?"正位":"逆位"}<select data-face="${k}"></select><span data-preview="${k}"></span></label>`).join("")}</div><a class="text-link" href="/media?account=${group.account}">打开本账号素材库</a></div>`;
    function draw(){
      for(const direction of ["up","rev"]){
        const key=selected+"-"+direction,uid=value[key]||"",select=host.querySelector(`[data-face=${direction}]`);
        select.innerHTML='<option value="">仅显示文字牌义</option>'+options.map(o=>`<option value="${esc(o.id)}">${esc(o.name)}</option>`).join("")+(uid&&!options.some(o=>o.id===uid)?`<option value="${esc(uid)}">已保存素材（当前结果外）</option>`:"");
        select.value=uid;
        host.querySelector(`[data-preview=${direction}]`).innerHTML=uid?`<img class="tarot-image" src="/api/media/${owner.account}/${encodeURIComponent(uid)}/image" alt="已选择的牌面">`:"";
        select.onchange=()=>{if(select.value)value[key]=select.value;else delete value[key];draw();};
      }
      imageErrors();
    }
    host.querySelector('[data-card]').onchange=e=>{selected=e.target.value;draw();};
    async function search(){const id=++lookup;try{const r=await api("assets",{query:host.querySelector('[data-query]').value});if(id!==lookup||owner!==group||!popup.element.open)return;options=r.items;host.querySelector('[data-hint]').textContent=r.more?"已显示前200项，可缩小搜索范围。":"仅可选择本账号已启用的素材。";draw();}catch(e){if(owner===group)field(popup.notice,e.message);}}
    host.querySelector('[data-search]').onclick=search;draw();search();
  }
  $("#games-assets").onclick=()=>{
    const value=clone(mappings);popup.show("本群塔罗牌面",'<div id="tarot-map-editor"></div>','<button class="btn" data-close>取消</button><button class="btn-primary" id="tarot-map-keep">保留选择</button>');
    mapper($("#tarot-map-editor"),value);$("#tarot-map-keep").onclick=()=>{mappings=value;dirty=true;popup.element.close();toast("牌面选择已填写，保存本群设置后生效。");};
  };
  $("#games-defaults").onclick=()=>{
    const value=clone(live.defaults),version=live.policy_revision,owner=group;
    const rooms=catalog.groups.filter(r=>r.account===owner.account);
    popup.show("账号默认塔罗规则",`<form class="tarot-defaults" id="tarot-defaults-form"><p>${esc(owner.owner)}的所有继承群使用这份规则，本群单独设置优先。</p><label>名单方式<select id="td-mode"><option value="allowlist">按允许名单开放</option><option value="denylist">按停用名单限制</option></select></label><label class="games-switch"><input id="td-new" type="checkbox" ${value.new_default?"checked":""}>名单外与以后新增群默认启用</label><div class="tarot-default-groups">${rooms.map(r=>`<label>${esc(r.name)}<select data-room="${r.room}"><option value="default">随默认状态</option><option value="allow">明确允许</option><option value="deny">明确停用</option></select></label>`).join("")}</div><label class="games-switch"><input id="td-expressive" type="checkbox" ${value.expressive?"checked":""}>默认按人设解读牌义</label><details><summary>默认牌面图片</summary><div id="td-mapper"></div></details></form>`,'<button class="btn" data-close>取消</button><button class="btn-primary" type="submit" form="tarot-defaults-form">保存账号规则</button>');
    $("#td-mode").value=value.mode;
    $("#td-mode").onchange=e=>{$("#td-new").checked=e.target.value==="denylist";};
    $$('[data-room]').forEach(select=>select.value=value.allow.includes(Number(select.dataset.room))?"allow":value.deny.includes(Number(select.dataset.room))?"deny":"default");
    mapper($("#td-mapper"),value.tarot_assets);
    $("#tarot-defaults-form").onsubmit=async e=>{
      e.preventDefault();if(owner!==group)return;
      value.features={tarot:true};value.mode=$("#td-mode").value;value.new_default=$("#td-new").checked;value.expressive=$("#td-expressive").checked;
      value.allow=[];value.deny=[];$$('[data-room]').forEach(select=>{if(select.value!=="default")value[select.value].push(Number(select.dataset.room));});
      e.target.inert=true;
      try{await api("save_defaults",{revision:version,value,confirm:true});if(owner===group){popup.element.close();await refresh();toast("账号默认规则已保存。");}}
      catch(error_){if(owner===group)field(popup.notice,error_.message);}finally{e.target.inert=false;}
    };
  };
  function choose(){
    if(dirty&&group&&!window.confirm("本群设置尚未保存。确认切换并放弃这些修改？")){scope.value=String(catalog.groups.indexOf(group));return;}
    dirty=false;group=catalog.groups[Number(scope.value)];if(!group)return;popup.element.close();$("#games-result")?.replaceChildren();
    AdminUI.setScope(group.account,group.room);$("#group-name").textContent=$("#mobile-group").textContent=group.name;$("#owner").textContent=group.owner;
    const query=new URLSearchParams(target());history.replaceState(null,"","/rooms/games?"+query);$$(".room-tabs a").forEach(a=>{const u=new URL(a.href);a.href=u.pathname+"?"+query+u.hash;});refresh();
  }
  scope.onchange=choose;mode.onchange=refresh;$("#games-refresh").onclick=refresh;
  request("/api/games/open",{}).then(result=>{
    catalog=result;if(!catalog.groups.length){$("#games-loading").textContent="当前没有可管理的群。";return;}
    const query=new URLSearchParams(location.search);
    scope.innerHTML=catalog.groups.map((r,i)=>`<option value="${i}">${esc(r.owner)} · ${esc(r.name)}</option>`).join("");
    const found=catalog.groups.findIndex(r=>r.account===Number(query.get("account"))&&r.room===Number(query.get("room")));scope.value=String(Math.max(0,found));scope.disabled=catalog.groups.length<2;
    if($("#games-player"))$("#games-player").innerHTML=Object.entries(catalog.players).map(([key,name])=>`<option value="${key}">${esc(name)}</option>`).join("");
    $("#games-loading").hidden=true;$("#games-work").hidden=false;choose();
  }).catch(e=>{$("#games-loading").hidden=true;error(e.message);});
})();
