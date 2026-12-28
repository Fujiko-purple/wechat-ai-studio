(() => {
  "use strict";
  const {$,$$,esc,num,date,request,field,dialog,toast}=StudioConsole;
  const modal=dialog($("#daily-dialog")), select=$("#scope"), form=$("#daily-form");
  const labels={completed:"已核对",existing:"已有工作稿",running:"执行中",queued:"等待中",failed:"失败",cancelled:"已停止",partial:"部分完成",empty:"存档无发言",budget:"剩余额度不足",interrupted:"中断",needs_review:"需手动核对"};
  const target=()=>({account:group.account,room:group.room});
  const api=(action,body={})=>request("/api/daily/"+action,{...target(),...body});
  let catalog,group,state,locked=false,revision=0;
  const chosen=()=>$$('#daily-people input:checked').map(el=>Number(el.value));
  function update(){
    const n=chosen().length;
    $("#daily-enable").disabled=!state?.available||!state.running||!n;
    $("#daily-all").textContent=n===state.people.length?"取消全选":"全选";
  }
  async function run(fn){
    if(locked)return;
    locked=true;
    select.disabled=form.inert=modal.footer.inert=true;
    $("#daily-refresh").disabled=true;
    field($("#daily-alert"),"");field(modal.notice,"");
    try{await fn();}catch(e){field(modal.element.open?modal.notice:$("#daily-alert"),e.message);}
    finally{locked=false;form.inert=modal.footer.inert=false;select.disabled=catalog.groups.length<2;$("#daily-refresh").disabled=false;}
  }
  async function load(reset=false){
    const result=await api("status");
    const changed=state&&result.revision!==state.revision;
    const keep=reset||!state?result.plan.members||[]:chosen();
    state=result;
    if(reset){
      revision=state.revision;
      $("#daily-at").value=state.plan.at||"03:00";
      $("#daily-calls").value=state.plan.calls||16;
    }
    if(changed&&!reset)field($("#daily-alert"),"日程已在其他窗口更新，请刷新页面后核对新版。");
    $("#daily-loading").hidden=true;$("#daily-work").hidden=false;
    $("#daily-title").textContent=group.name+" · "+(state.enabled?state.issue?"需重新核对":"已启用":"未启用");
    const usage=state.plan.budget?.total_tokens===null?"累计用量仅统计":"沿用原日程用量上限";
    $("#daily-state").textContent=state.enabled?`每天 ${state.plan.at} · ${state.plan.members.length} 位成员 · 最多 ${state.plan.calls} 次模型请求 · ${usage} · ${state.timezone}`:
      "选择核对范围和预算。确认后仅在服务运行期间执行。";
    const warn=[state.warning,state.issue,!state.available?"本次未配置模型，仍可查看历史。":!state.running?"日程执行服务未启动。":"",
      state.pending===null?"无法确认前一天的消息是否齐全。":state.pending?`${state.previous} 有 ${num(state.pending)} 条来源消息尚未存档。补齐前不会开始这一天的定时整理。`:""].filter(Boolean);
    $("#daily-health").hidden=!warn.length;
    $("#daily-health").innerHTML=warn.map(esc).join(" ")+(state.pending?`<a class="text-link" href="/rooms?${qs()}&source=recent#messages">核对增量</a>`:"");
    $("#daily-people").innerHTML=state.people.map(m=>`<label class="daily-person"><input type="checkbox" value="${m.member}" ${keep.includes(m.member)?"checked":""}>${esc(m.name)}<small>编号 ${num(m.member)}</small></label>`).join("")||"<small>本群没有可核对本人身份的成员。</small>";
    $("#daily-provider").textContent="仅使用指定成员的存档。每人先提取，再独立核验。预算按含备用的最多请求数预留。"+(state.enabled&&state.plan.model_label?" 当前日程使用 "+state.plan.model_label:"");
    $("#daily-pause").hidden=!state.enabled;
    $("#daily-from").textContent=state.recent?"本群存档更新至 "+date(state.recent):"尚无本群存档。";
    $("#daily-history").innerHTML=state.history.map(r=>{
      const name=state.people.find(p=>p.member===r.member)?.name||"历史成员";
      return `<article><div><time>${esc(r.day)} · 编号 ${num(r.member)}</time><b>${esc(name)} · ${esc(labels[r.state]||"需核对")}</b>
      ${r.summary?`<p>${esc(r.summary)}</p>`:""}<small>日程 v${num(r.revision)}${r.job?" · 请求 "+num(r.calls)+" 次"+(r.reserved?" · 预留 "+num(r.reserved)+" 次":""):""}</small></div>
      ${r.job?`<a class="btn" href="/govern?${qs()}&run=${encodeURIComponent(r.job)}">执行详情</a>`:""}</article>`;
    }).join("")||'<div class="empty-state">暂无定时记录。可以先手动核对一天，查看本人引文和更正。</div>';
    update();
  }
  const qs=()=>new URLSearchParams(target()).toString();
  function choose(){
    group=catalog.groups[Number(select.value)];
    AdminUI.setScope(group.account,group.room);
    try{localStorage.setItem("studio.scope",group.account+"/"+group.room);}catch{}
    $("#owner").textContent=group.owner;
    $("#mobile-group").textContent=$("#group-name").textContent=group.name;
    history.replaceState(null,"","/rooms/daily?"+qs());
    for(const link of $$(".room-tabs a")){
      const u=new URL(link.href);link.href=u.pathname+"?"+qs()+u.hash;
    }
    $("#daily-rule").href="/assistant?account="+group.account+"#persona/member_guidance";
    $("#daily-single").href="/govern?"+qs()+"&memberDay=latest";
    $("#daily-work").hidden=true;
    state=null;
    run(()=>load(true));
  }
  form.onsubmit=e=>{
    e.preventDefault();
    run(async()=>{
      const body={revision,members:chosen(),at:$("#daily-at").value,calls:Number($("#daily-calls").value)};
      const p=await api("preview",body);
      modal.show("确认每日整理",`<h3>${esc(p.account)} · ${esc(p.room)}</h3>
       <p>每天 ${esc(p.at)} 核对前一天。第一次整理 ${esc(p.first)} 的发言。每日最多 ${p.calls} 次请求。错过整天不自动补跑。</p>
       ${p.budget?.total_tokens===null?`<p>每人最多 ${num(p.budget.calls)} 次请求，所有成员共用每日次数。累计 token 仅统计，不设上限。</p>`:""}
       <p>${p.people.map(m=>esc(m.name)+"（"+num(m.member)+"）").join("、")}</p>
       ${p.rule?`<details><summary>当前成员近况指引</summary><p>${esc(p.rule.text)}</p></details>`:""}
       <label class="daily-check"><input type="checkbox" id="daily-consent">确认每天将这些成员的本人发言交给 ${esc(p.model)} 处理，产生模型用量。工作稿只供核查，不会自动写入正式知识。</label>`,
       '<button class="btn" data-close>返回修改</button><button id="daily-confirm" class="btn-primary" disabled>启用日程</button>');
      $("#daily-consent").onchange=e=>$("#daily-confirm").disabled=!e.target.checked;
      $("#daily-confirm").onclick=()=>run(async()=>{
        await api("enable",{...body,ticket:p.ticket,confirm:true});modal.element.close();await load(true);toast("日程已更新");
      });
    });
  };
  $("#daily-pause").onclick=()=>{
    modal.show("暂停每日动态",`<p>暂停 ${esc(group.name)} 的定时任务。已发出的请求可能计费。手动整理和已有工作稿保留。</p>`,
      '<button class="btn" data-close>取消</button><button class="btn-primary" id="pause-now">确认暂停</button>');
    $("#pause-now").onclick=()=>run(async()=>{
      await api("pause",{revision,confirm:true});modal.element.close();await load(true);toast("已暂停");
    });
  };
  $("#daily-people").onchange=update;
  $("#daily-all").onclick=()=>{
    const all=chosen().length!==state.people.length;
    $$("#daily-people input").forEach(i=>i.checked=all);update();
  };
  $("#daily-refresh").onclick=()=>run(()=>load(false));
  select.onchange=choose;
  (async()=>{
    catalog=await request("/api/daily/open",{});
    if(!catalog.groups.length){$("#daily-loading").textContent="还没有可用的群。";return;}
    const q=new URLSearchParams(location.search);
    const found=catalog.groups.findIndex(r=>r.account===Number(q.get("account"))&&r.room===Number(q.get("room")));
    select.innerHTML=catalog.groups.map((r,i)=>`<option value="${i}">${esc(r.owner)} · ${esc(r.name)}</option>`).join("");
    select.value=String(Math.max(0,found));
    choose();
  })().catch(e=>field($("#daily-alert"),e.message));
})();
