(() => {
  "use strict";
  const {$,$$,esc,num,date,request,field,dialog}=StudioConsole;
  const modal=dialog($("#ch-review")),picker=$("#scope");
  const api=(action,body={})=>request("/api/channels/"+action,body);
  const states={stopped:"已停止",receive:"正在接收",rehearse:"正在禁发试答",starting:"正在准备",running:"运行中",planning:"正在规划",replying:"正在生成",interrupted:"上次中断",binding_changed:"绑定需要重新核对",waiting:"等待新事件",failed:"接入未完成",held:"等待核对",expired:"本次已结束",paused:"已暂停"};
  const turnStates={pending:"待处理",running:"正在生成",delivering:"正在模拟投递",held:"待核对回执",simulated:"已模拟 · 未发送",completed:"已完成",failed:"未完成",cancelled:"已放弃",skipped:"已跳过",abandoned:"已放弃余段"};
  const partStates={pending:"待处理",attempting:"处理中",unknown:"回执未知",simulated:"已模拟",confirmed:"已确认",acknowledged:"已确认",sent:"已有回执",failed:"未完成",cancelled:"已放弃",abandoned:"已放弃",declined:"已拒绝"};
  const reasons={unknown_receipt:"模拟端回执不明，请先核对，避免重复处理。",interrupted_delivery:"分段处理曾中断，请核对已有回执。",mixed_receipts:"本轮部分分段仍待核对。",room_paused:"本群已暂停。",expired_between_parts:"本轮在分段间超过有效时间。"};
  const faults={normal:"正常回执",ack_lost:"模拟成功但回执丢失",decline:"模拟明确拒绝",timeout:"模拟超时、结果未知"};
  let groups=[],group=null,snapshot=null,busy=false,generation=0,reading=false,timer=null,stopped=false,lastRecords="";
  const target=()=>({account:group.account,room:group.room});
  const chosenMode=()=>$("#ch-form").elements.mode.value;
  const showError=e=>field($("#ch-alert"),e?.message||"");
  function controls(){
    const active=snapshot&&snapshot.mode!=="stopped",changed=snapshot?.state==="binding_changed";
    $("#ch-fields").disabled=busy||!snapshot||active||changed;
    $("#ch-start").hidden=Boolean(active||changed);$("#ch-start").disabled=busy||!snapshot||changed;
    $("#ch-stop").hidden=!active;$("#ch-stop").disabled=busy||!snapshot;
    $("#ch-rebind").hidden=!changed;$("#ch-rebind").disabled=busy;
    $("#ch-refresh").disabled=busy;picker.disabled=busy||groups.length<2;
    $$("#ch-turns [data-action]").forEach(b=>b.disabled=busy);
  }
  function modeChanged(){
    const ai=chosenMode()==="rehearse";$("#ch-ai-options").hidden=!ai;
    $("#ch-start").textContent=ai?"开始禁发试答":"开始只接收";
  }
  function records(rows){
    const fingerprint=JSON.stringify([target(),rows]);
    if(fingerprint===lastRecords)return;
    lastRecords=fingerprint;
    $("#ch-count").textContent=rows.length?`${num(rows.length)} 条`:"";
    $("#ch-empty").hidden=rows.length>0;
    const open=new Set($$("#ch-turns details[open]").map(d=>d.dataset.turn));
    $("#ch-turns").innerHTML=rows.map(r=>`<article class="ch-turn"><header><span class="ch-badge ${r.status==="held"?"held":r.status==="failed"?"failed":""}">${esc(turnStates[r.status]||r.status)}</span><time>${esc(date(r.created_ms||r.updated_ms))}</time></header>
      <p class="ch-question">${esc(r.question||"本轮没有可展示的提问")}</p>
      ${r.reason?`<p class="ch-reason">${esc(reasons[r.reason]||r.reason)}</p>`:""}
      ${r.reply?`<details data-turn="${esc(r.id)}" ${open.has(String(r.id))?"open":""}><summary class="text-link">查看本机生成的回答</summary><div class="ch-reply">${esc(r.reply)}</div></details>`:""}
      ${(r.parts||[]).length?`<div class="ch-parts">${r.parts.map(p=>`<span>第 ${num(p.number)} 段 · ${esc({text:"文字",image:"图片",sticker:"表情"}[p.kind]||p.kind)} · ${esc(partStates[p.status]||p.status)}</span>`).join("")}</div>`:""}
      <div class="ch-turn-actions">${r.status==="held"?`<button class="btn" data-action="recover" data-turn="${esc(r.id)}">核对模拟回执</button><button class="btn" data-action="abandon" data-turn="${esc(r.id)}">放弃本轮余段</button>`:""}
      ${r.can_resume?`<button class="btn" data-action="resume" data-turn="${esc(r.id)}">继续未尝试的分段</button>`:""}
      ${r.trace_id?`<a class="text-link" href="/context/${encodeURIComponent(r.trace_id)}?${new URLSearchParams(target())}">查看回复上下文</a>`:""}</div></article>`).join("");
  }
  function paint(s){
    snapshot=s;
    $("#ch-state").textContent=states[s.state]||states[s.mode]||"等待状态";
    $("#ch-note").textContent=s.note||"";
    $("#ch-until").textContent=s.mode!=="stopped"&&s.expires_ms?`预计结束 ${date(s.expires_ms)}`:"";
    $("#ch-source-state").textContent=s.source?.ready?"本机接入已就绪，等待上游事件；尚未连接微信采集端。":"等待上游事件，尚未连接微信采集端。";
    $("#ch-total").textContent=num(s.source?.total);$("#ch-read").textContent=num(s.source?.read);
    for(const key of ["pending","held","simulated","failed"])$("#ch-"+key).textContent=num(s.counts?.[key]);
    $("#ch-calls").textContent=`本次模型调用 ${num(s.calls)} 次${s.mode==="rehearse"?` / 上限 ${num(s.limit)} 次`:""}`;
    records(s.turns||[]);controls();
  }
  function schedule(){clearTimeout(timer);if(!stopped)timer=setTimeout(refresh,3000);}
  async function refresh(){
    if(!group||busy||reading||document.hidden||modal.element.open){schedule();return;}
    const current=generation,body=target();reading=true;
    try{const s=await api("status",body);if(current===generation){paint(s);showError(null);}}
    catch(e){if(current===generation)showError(e);}
    finally{reading=false;schedule();}
  }
  function confirm(action,body,title,description){
    const current=generation,scopeName=group.owner+" · "+group.name;
    modal.show(title,`<div class="ch-scope">本次范围<b>${esc(scopeName)}</b></div><p class="ch-confirm-note">${description}</p>`,
      '<button class="btn" data-close>取消</button><button class="btn-primary" id="ch-confirm">确认'+({start:"开始",stop:"停止",recover:"核对",abandon:"放弃",rebind:"核对绑定",resume:"继续模拟"}[action]||"操作")+'</button>');
    $("#ch-confirm").onclick=async()=>{
      if(busy||current!==generation)return;busy=true;controls();$("#ch-confirm").disabled=true;
      try{const s=await api(action,{...body,confirm:true});if(current!==generation)return;modal.element.close();paint(s);showError(null);}
      catch(e){if(current===generation)field(modal.notice,e.message+" 如状态已变化，请关闭此窗口并刷新后重新核对。");}
      finally{busy=false;if(current===generation){controls();$("#ch-confirm")?.removeAttribute("disabled");}schedule();}
    };
  }
  $("#ch-form").onsubmit=e=>{
    e.preventDefault();if(!snapshot||busy)return;
    const mode=chosenMode(),minutes=Number($("#ch-minutes").value),limit=Number($("#ch-limit").value),fault=mode==="rehearse"?$("#ch-fault").value:"normal";
    confirm("start",{...target(),revision:snapshot.revision,mode,minutes,limit,fault},mode==="receive"?"开始接收本群新事件":"开始本群禁发试答",
      `持续 ${num(minutes)} 分钟。${mode==="receive"?"仅保存接收到的事件，不调用模型。":`仅调用本机 DeepSeek 4.1 Flash，沿用当前账号已应用提示词，最多 ${num(limit)} 次；${esc(faults[fault])}。`}所有结果只保存在本机，不向群里发送。`);
  };
  $("#ch-form").onchange=modeChanged;
  $("#ch-stop").onclick=()=>{if(snapshot&&!busy)confirm("stop",{...target(),revision:snapshot.revision},"停止本群接入","停止继续接收和生成。已保存的记录仍可查看，待核对回执保留供后续处理。");};
  $("#ch-rebind").onclick=()=>{if(snapshot&&!busy)confirm("rebind",{...target(),revision:snapshot.revision},"重新核对本群接入绑定","适用于同一账号和同一群的授权或名称变化。重新核对后保留原来的读取进度，不会改成另一个账号。核对完成后仍需手动开始接入。");};
  $("#ch-turns").onclick=e=>{
    const button=e.target.closest("[data-action]");if(!button||busy)return;
    const row=(snapshot?.turns||[]).find(r=>String(r.id)===button.dataset.turn);if(!row)return;
    const action=button.dataset.action;
    const title={recover:"核对这轮模拟回执",abandon:"放弃这轮剩余分段",resume:"继续尚未尝试的分段"}[action];
    const note={recover:"只核对本机模拟端已知的回执，确认前不会直接重发。",abandon:"保留已有处理记录，放弃这轮尚未完成的余段。",resume:"只处理尚未尝试的剩余分段，已成功的分段不会重复。本次仍只在本机模拟，不向群里发送。若有未知回执，须先核对并取得有效证明。"}[action];
    confirm(action,{...target(),turn_id:row.id,expected_update:row.updated_ms},title,`${note}<br>本轮提问：${esc((row.question||"未记录提问").slice(0,180))}`);
  };
  async function choose(){
    generation++;clearTimeout(timer);group=groups[Number(picker.value)];snapshot=null;lastRecords="";modal.element.close();
    if(!group)return;showError(null);$("#group-name").textContent=$("#mobile-group").textContent=group.name;$("#owner").textContent=group.owner;
    $("#ch-room").textContent=group.owner+" · "+group.name;AdminUI.setScope(group.account,group.room);
    const query=new URLSearchParams(target());history.replaceState(null,"","/channels?"+query);
    $$(".room-tabs a").forEach(a=>{const u=new URL(a.href);a.href=u.pathname+"?"+query+u.hash;});
    $("#ch-archive").href="/rooms?"+query+"#messages";$("#ch-turns").replaceChildren();$("#ch-empty").hidden=false;
    $("#ch-state").textContent="正在读取…";$("#ch-note").textContent="";$("#ch-until").textContent="";
    $("#ch-source-state").textContent="正在读取本群来源…";
    for(const id of ["total","read","pending","held","simulated","failed"])$("#ch-"+id).textContent="—";
    $("#ch-calls").textContent="";$("#ch-count").textContent="";controls();await refresh();
  }
  picker.onchange=choose;$("#ch-refresh").onclick=refresh;
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});
  window.addEventListener("pagehide",()=>{stopped=true;clearTimeout(timer);});
  window.addEventListener("pageshow",()=>{stopped=false;if(group)refresh();});
  api("open").then(result=>{
    groups=result.groups;if(!groups.length){$("#ch-loading").textContent="没有已启用且授权的群，请先核对账号与群关联。";return;}
    picker.innerHTML=groups.map((g,i)=>`<option value="${i}">${esc(g.owner)} · ${esc(g.name)}</option>`).join("");
    const params=new URLSearchParams(location.search),chosen=groups.findIndex(g=>g.account===Number(params.get("account"))&&g.room===Number(params.get("room")));
    picker.value=String(Math.max(0,chosen));$("#ch-loading").hidden=true;$("#channel-work").hidden=false;$("h1").textContent="接入与恢复";
    modeChanged();return choose();
  }).catch(e=>{$("#ch-loading").hidden=true;showError(e);});
})();
