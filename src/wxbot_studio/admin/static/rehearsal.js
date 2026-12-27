(() => {
  "use strict";
  const {$, $$, esc, num, ms, date, request, field, dialog} = StudioConsole;
  const modal = dialog($("#watch-review"));
  const api = (action, body = {}) => request("/api/rehearsal/" + action, body);
  const phases = {preparing:"准备独立副本",catching_up:"核对历史消息",watching:"正在观察",
    planning:"正在规划",replying:"正在试答",finished:"预演结束",stopping:"正在停止",
    cancelled:"已停止",failed:"预演中断"};
  const scope = $("#scope");
  const ai = $("#watch-ai");
  const timeOf = n => date(n).slice(11);
  let catalog, group, snapshot, timer, sequence=0, busy=false, lastContent="";
  const target=()=>({account:group.account,room:group.room});
  const plan=()=>({...target(),minutes:Number($("#minutes").value),
    turns:ai.checked?Number($("#turns").value):0,profile:ai.checked&&$("#profile").value==="active"});
  const message=error=>field($("#watch-alert"),error?.message||"");
  function enable(){
    const locked=busy||Boolean(snapshot?.active||snapshot?.busy||catalog?.warning);
    $("#select-plan").disabled=locked;
    $("#watch-preview").disabled=locked;
    $("#watch-preview").hidden=Boolean(snapshot?.active);
    $("#watch-stop").hidden=!snapshot?.active;
    $("#watch-settings").textContent=snapshot?.active?"本次预演":"预演设置";
    $("#watch-stop").disabled=busy||snapshot?.phase==="stopping";
    $("#watch-refresh").disabled=busy;
    scope.disabled=busy||catalog.groups.length<2;
  }
  function estimate(){
    $("#ai-plan").hidden=!ai.checked;
    $("#estimate").textContent=`先规划再试答，最多调用 ${Number($("#turns").value)*2} 次模型。`;
  }
  function showRecords(s){
    const rows=s.records||[];
    const fingerprint=JSON.stringify([s.key,rows.length,s.phase]);
    if(lastContent===fingerprint)return;
    lastContent=fingerprint;
    $("#record-total").textContent=rows.length?`· ${rows.length} 轮`:"";
    $("#watch-records").innerHTML=rows.map(r=>`<article>
      <small>${esc(timeOf(r.time))}　${r.status==="simulated"?"已试答 · 未发送":"未完成"}</small>
      <p>${esc(r.question||"本轮没有可展示的提问")}</p>
      <p class="draft-answer">${esc(r.answer||"未取得可用回复，请查看运行日志。")}</p>
      <small>连续上文 ${num(r.recent)} 条 · ${num(r.calls)} 次调用 · ${ms(r.elapsed)} · ${num(r.parts)} 段${r.web?" · 本轮请求了搜索，预演中未执行":""}</small>
      ${r.media?.images||r.media?.sticker==="simulated"||r.media?.tarot==="simulated"?
        `<small>附图理解 ${num(r.media?.images)} 张${r.media?.sticker==="simulated"?" · 已模拟附表情":""}${r.media?.tarot==="simulated"?" · 已模拟附塔罗牌面":""} · 均未发送</small>`:""}
    </article>`).join("");
    $("#watch-empty").hidden=rows.length>0;
    const [title,copy]=!s.key?["先试着观察一个群","选择「只观察」检查消息能否同步。想看机器人会怎样回答，可以选择「观察并试答」。"]:
      s.phase==="failed"?["本次未取得试答",s.note]:
      !s.turns?(s.active?["只记录呼叫次数","本次没有启用模型。新消息和呼叫次数会显示在上方。"]:["上一次只观察了消息","已停止观察。选择「观察并试答」可以在下一次看到模拟回答。"]):
      s.active?["等待新呼叫","有人在群里叫到机器人时，这里会显示提问和试答。回复不会发到群里。"]:
      s.attempted?["本次内容已清除","试答正文只临时保留，可从用量明细核对模型请求。"]:
      ["没有可显示的试答","观察期间没有完成一轮试答。可以调整时长再试。"];
    $("#empty-head").textContent=title;
    $("#empty-copy").textContent=copy;
  }
  function paint(s){
    const changed=s.key!==snapshot?.key;
    snapshot=s;
    if(s.key&&changed){
      ai.checked=Boolean(s.turns)&&(catalog.model_ready||s.active);
      $('input[value="off"]').checked=!ai.checked;
      $("#minutes").value=String(s.minutes);
      $("#turns").value=String(s.turns||1);
      $("#profile").value=s.profile?"active":"default";
      estimate();
    }
    enable();
    field($("#watch-warning"),s.busy?"另一个群正在预演。切回该群可查看进度或停止。":catalog.warning);
    $(".watch-status").dataset.state=s.phase==="failed"?"bad":s.active?"busy":s.phase==="finished"?"ok":"";
    $("#phase").textContent=phases[s.phase]||"未开始";
    $("#watch-hint").textContent=s.phase==="stopping"?(s.inflight?"等待当前调用返回，不再开始下一步。":"正在清理临时副本。"):
      s.active?s.until?`预计 ${timeOf(s.until)} 前结束${s.turns?"，达到轮数会提前停止":""}`:
      "正在核对存档，准备时间不计入观察时长。":s.note||"确认范围后，系统会创建临时副本。";
    for(const [id,key] of Object.entries({arrived:"received",queued:"queued",answered:"simulated",requests:"calls"})){
      $("#"+id).textContent=num(s[key]);
    }
    const details=s.key?[`已核对 ${num(s.scanned)} 条`,`补齐历史 ${num(s.backfill)} 条`,
      s.heartbeat?`上次同步 ${timeOf(s.heartbeat)}`:"",s.failures?`未完成 ${s.failures} 轮`:"",
      s.calls?`${num(s.tokens)} token${s.unreported?"（部分待核对）":""}`:"",
      s.calls?`连续上文最多 ${s.window} 条`:""].filter(Boolean):[];
    field($("#watch-foot"),details.join("　·　"));
    $("#watch-boundary").textContent=s.active?"离开本页会继续观察。停止后自动清理本次临时副本。":"准备时核对已有消息。历史提问只作背景。";
    showRecords(s);
    clearTimeout(timer);
    if(s.active||s.busy)timer=setTimeout(refresh,2200);
    else if(s.records?.length) timer=setTimeout(refresh,Math.max(2000,Math.min(60000,s.ended+1800000-Date.now()+100)));
  }
  async function refresh(){
    clearTimeout(timer);
    if(busy||!group)return;
    const id=++sequence;
    try{
      const s=await api("status",target());
      if(id!==sequence)return;
      message();
      paint(s);
    }catch(error){
      if(id!==sequence)return;
      message(error);
      $("#phase").textContent="状态待核对";
      $("#watch-preview").disabled=true;
      if(!error.status||error.status>=500)timer=setTimeout(refresh,6000);
    }
  }
  function choose(){
    group=catalog.groups[Number(scope.value)];
    $("#group-name").textContent=$("#room-title").textContent=group.name;
    $("#owner").textContent=group.owner;
    $("#mobile-group").textContent=group.name;
    AdminUI.setScope(group.account,group.room);
    const q=new URLSearchParams(target());
    history.replaceState(null,"","/rehearsal?"+q);
    for (const link of $$(".room-tabs a")) {
      const url=new URL(link.href);
      url.search=q.toString();
      link.href=url.pathname+url.search+url.hash;
    }
    $("#cost-link").href="/usage?"+q+"&purpose=rehearsal";
    $("#watch-records").replaceChildren();
    snapshot=null;
    lastContent="";
    paint({active:false});
    $("#watch-preview").disabled=true;
    $("#phase").textContent="正在核对";
    refresh();
  }
  async function action(fn){
    if(busy)return;
    busy=true;++sequence;clearTimeout(timer);message();enable();
    field(modal.notice,"");
    modal.footer.inert=true;
    try{await fn();}
    catch(error){
      if(modal.element.open)field(modal.notice,error.message);
      else message(error);
    }finally{
      busy=false;modal.footer.inert=false;enable();
      if(snapshot?.active||snapshot?.busy)timer=setTimeout(refresh,2200);
    }
  }
  $("#watch-preview").onclick=()=>action(async()=>{
    const body=plan(), p=await api("preview",body);
    const label=p.turns?"开始试答":"开始观察";
    const copy=p.turns?`<p>仅对新呼叫试答，最多 ${p.turns} 轮、${p.calls} 次模型请求。每轮会使用关联知识和最多 ${p.window} 条连续上文。</p>
      <p>提示词采用${p.profile?p.revision?"账号版本 v"+p.revision:"账号启动设置":"通用试答人设"}。不会执行公开搜索或向微信发送。</p>
      <label><input type="checkbox" id="watch-consent">确认将以上范围内的材料通过本机反代交给 DeepSeek 4.1 Flash 处理并产生用量。</label>`:
      "<p>只在本机核对消息、统计呼叫，不调用模型。所有回复都不会发到群里。</p>";
    modal.show("核对预演范围",`<h3>${esc(p.name)}</h3><p>${esc(p.owner)} · 观察 ${p.minutes} 分钟</p>
      ${copy}<p>离开页面会继续执行，可随时回来停止。结束后清理数据库副本。</p>`,
      `<button class="btn" data-close>返回修改</button><button class="btn-primary" id="begin-watch" ${p.turns?"disabled":""}>${label}</button>`);
    const go=$("#begin-watch");
    if(p.turns) $("#watch-consent").onchange=e=>go.disabled=!e.target.checked;
    go.onclick=()=>action(async()=>{
      const s=await api("start",{...body,confirm:true,ticket:p.ticket});
      modal.element.close();paint(s);
    });
  });
  $("#watch-stop").onclick=()=>action(async()=>paint(await api("stop",{...target(),key:snapshot.key})));
  $("#watch-refresh").onclick=refresh;
  $("#select-plan").onchange=estimate;
  scope.onchange=choose;
  async function openPage(){
    catalog=await api("open");
    if(!catalog.groups.length){
      $("#watch-loading").textContent="当前没有启用且已授权的群。";
      return;
    }
    const query=new URLSearchParams(location.search);
    const index=catalog.groups.findIndex(r=>r.account===Number(query.get("account"))&&r.room===Number(query.get("room")));
    const running=catalog.groups.findIndex(r=>r.account===catalog.focus?.account&&r.room===catalog.focus?.room);
    scope.innerHTML=catalog.groups.map((r,i)=>`<option value="${i}">${esc(r.owner)} · ${esc(r.name)}${i===running&&catalog.focus.active?" 〔观察中〕":""}</option>`).join("");
    scope.value=String(index>=0?index:Math.max(0,running));
    $("#minutes").innerHTML=catalog.minutes.map(v=>`<option value="${v}">${v} 分钟</option>`).join("");
    $("#minutes").value="15";
    $("#turns").innerHTML=catalog.limits.filter(v=>v>0).map(v=>`<option value="${v}">${v} 轮</option>`).join("");
    ai.disabled=!catalog.model_ready;
    if(ai.disabled)$("#model-help").textContent="本次启动未配置模型，还可以只观察。";
    $("#watch-loading").hidden=true;
    $("#rehearsal").hidden=false;
    choose();
  }
  openPage().catch(e=>{$("#watch-loading").hidden=true;message(e);});
})();
