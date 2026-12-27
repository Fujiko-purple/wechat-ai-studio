// Explicit selection is the only way to request an archive. This screen has no approval action.
(() => {
  "use strict";
  window.createGovernArchive=({api,env,esc,num,icon,dialog,closeDialog,navigate,revoked,message,valid,prepareSearch,date})=>{
    const id=k=>document.getElementById("gov-"+k);
    function effect(it) {
      const v=it.impact;
      const more=it.view_count>it.views.length?" 等 "+num(it.view_count)+" 个视图":"";
      return `<div class="ga-impact">
        <span>别名 ${num(v.aliases)}</span><span>关联 ${num(v.links)}</span><span>本群原话 ${num(v.sources)}</span>
        ${it.trial_count?`<p>${num(it.trial_count)} 次内容试分引用这个版本，归档后须按当前资料重新核对。</p>`:""}
        <p>${it.views.length?"影响当前视图　"+esc(it.views.join("、"))+more:"当前没有匹配的已保存视图"}</p>
      </div>`;
    }
    const find=k=>document.getElementById("ga-"+k);
    function open(initial,lead=null,showHistory=false) {
      const {group,options}=env(),chosen=new Map();
      const model=group.model_stages?.includes("archive")?group.account_model:options.models.find(m=>m.id!=="local"&&m.id!=="account");
      let reason=lead?.detail||"",mode="local";
      const state=[{query:"",page:1},{query:"",page:1}];
      const explain=(err)=>{
        if(revoked(err))return;
        id("modal-error").hidden=false;
        id("modal-error").textContent=err?.payload?.error||err.message||message(err);
      };
      function select(target,past=false){
        let search=0,timer;
        const list=state[Number(past)];
        const ticket=dialog("归档知识",`<div class="ga">
          <div class="ga-modes" role="group" aria-label="归档操作">
            <button type="button" aria-pressed="${!past}" id="ga-pick">申请归档</button>
            <button type="button" aria-pressed="${past}" id="ga-history">已归档</button>
          </div>
          <p class="ga-guide">${esc(group.name)} · ${past?"打开原审核记录后可以核对并撤销归档。":"只撤下选定知识。保留群聊原话、来源和历史。每条须另行送审和批准。"}</p>
          ${model&&!initial&&!past?`<button type="button" id="ga-propose" class="text-link">不确定该撤下哪些？让管家先查找 ${icon("next")}</button>`:""}
          <label for="ga-query">${past?"查找已归档知识":"选择条目 <small>最多 8 条</small>"}</label>
          <div class="ga-search">${icon("search")}<input id="ga-query" type="search" autocomplete="off" value="${esc(list.query)}" maxlength="100" placeholder="按名称、别名或编号查找"></div>
          <div id="ga-list" class="${past?"ga-past-items":""}"></div>
          <div class="ga-pages"><small id="ga-count" role="status"></small><div id="ga-pages"></div></div>
          ${past?`<div class="ga-footer">
            <a class="text-link" href="/inbox?view=handled" target="_blank" rel="noopener">查看全部审核记录</a>
            <button type="button" class="btn" id="ga-refresh">刷新</button>
            <button type="button" class="btn" data-close>关闭</button>
          </div>`:`<div id="ga-selected"></div>
          <label for="ga-note">归档原因</label>
          <textarea id="ga-note" maxlength="500" rows="2" placeholder="例如，旧版资料已被新版替代，仍需保留原始记录。">${esc(reason)}</textarea>
          <label for="ga-mode">准备方式</label>
          <select id="ga-mode"><option value="local">按我选定的清单准备 · 仅本机</option>
          ${model?`<option value="${esc(model.id)}">先请管家评估 · ${esc(model.label)}</option>`:""}</select>
          <small>${model?"选择管家评估时，管家可以建议保留、归档或交由你判断。只会为建议归档的条目准备申请。":"当前未启用模型。仅在本机准备申请，不会直接修改知识。"}</small>
          <div class="ga-footer"><button type="button" class="btn" data-close>取消</button><button type="button" class="btn btn-primary" id="ga-check" disabled>查看影响 ${icon("next")}</button></div>`}
          </div>`,"",null);
        find("history").onclick=()=>{if(!past)select(null,true);};
        find("pick").onclick=()=>{if(past)select(null);};
        const ready=()=>{find("check").disabled=chosen.size===0||!reason.trim();};
        const draw=()=>{
          find("selected").innerHTML=[...chosen].map(([i,r])=>`<button type="button" data-drop="${i}" aria-label="移除 ${esc(r.title)} #${i}">${esc(r.title)} · #${i} ${icon("close")}</button>`).join("");
          for(const box of find("list").querySelectorAll("input")) {
            box.checked=chosen.has(Number(box.dataset.choice));
            box.disabled=!box.checked&&chosen.size>=8;
          }
          ready();
        };
        async function load(single,page=list.page) {
          if(!valid(ticket))return;
          clearTimeout(timer);
          const key=++search;
          id("modal-error").hidden=true;
          find("pages").replaceChildren();
          find("count").textContent="";
          find("list").scrollTop=0;
          find("list").innerHTML='<small>正在核对当前群的知识…</small>';
          try{
            const d=await api(past?"archive_history":"archive_targets",single?{target:single}:{query:list.query,page});
            if(!valid(ticket)||key!==search)return;
            if(page>1&&!d.items.length)return load(null,1);
            list.page=page;
            if(page>1||d.more) {
              find("pages").innerHTML=`<button type="button" class="text-link" id="ga-prev" ${page===1?"disabled":""}>上一页</button>
                <button type="button" class="text-link" id="ga-next" ${!d.more?"disabled":""}>下一页</button>`;
              find("prev").onclick=()=>load(null,page-1);
              find("next").onclick=()=>load(null,page+1);
            }
            find("count").textContent="第 "+num(page)+" 页 · "+(past?"本页 "+num(d.items.length)+" 条":"共 "+num(d.total)+" 条");
            if(past) {
              find("list").innerHTML=d.items.map(r=>`<a target="_blank" rel="noopener" href="/inbox/${r.proposal}?view=handled">
                <span>${esc(r.title)||"无标题知识"}<small>${esc(r.kind)} · #${r.id} · v${r.version} · ${esc(date(r.reviewed))}</small></span>
                <span>查看记录 ${icon("arrow")}</span></a>`).join("")||
                `<div class="ga-none">${list.query?"没有匹配的已归档知识。":"本账号在当前群还没有可核对的归档记录。"}<small>早期记录或核对未通过的条目可在全部审核记录中查找。</small></div>`;
              return;
            }
            if(single&&lead&&lead.archive_candidate.version!==d.items[0]?.version)throw Error("原线索的版本已改变，请重新查找核对。");
            if(single&&d.items.length===1)chosen.set(d.items[0].id,d.items[0]);
            find("list").innerHTML=d.items.map(r=>`<label><input type="checkbox" data-choice="${r.id}">
              <span>${esc(r.title)} <small>${esc(r.kind)} · #${r.id} · v${r.version} ${esc(r.scope)}</small></span></label>`).join("")||"<small>没有匹配的本群知识。</small>";
            find("list").onchange=e=>{
              const row=d.items.find(v=>v.id===Number(e.target.dataset.choice));
              if(!row)return;
              if(e.target.checked&&chosen.size<8)chosen.set(row.id,row);
              else chosen.delete(row.id);
              draw();
            };
            draw();
          }catch(err){if(valid(ticket)&&key===search){find("list").replaceChildren();explain(err);}}
        }
        find("query").oninput=e=>{
          ++search;list.query=e.target.value;list.page=1;clearTimeout(timer);
          find("list").replaceChildren();find("count").textContent="";find("pages").replaceChildren();
          timer=setTimeout(()=>load(null),170);
        };
        if(past) {
          find("refresh").onclick=()=>load(null);
          load(null);
          find("query").focus();
          return;
        }
        if(find("propose")) find("propose").onclick=()=>{closeDialog();prepareSearch(list.query.trim());};
        find("mode").value=mode;
        find("mode").onchange=e=>{mode=e.target.value;};
        find("note").oninput=e=>{reason=e.target.value;ready();};
        find("selected").onclick=e=>{
          const b=e.target.closest("[data-drop]");
          if(b){chosen.delete(Number(b.dataset.drop));draw();}
        };
        find("check").onclick=async()=>{
          if(!chosen.size||!reason.trim()||!valid(ticket))return;
          const request={task:reason.trim(),archive_ids:[...chosen.keys()],mode:"catalog",model:mode};
          try{
            find("check").disabled=true;
            id("modal-error").hidden=true;
            const result=await api("preview",request);
            if(!valid(ticket))return;
            if(reason.trim()!==request.task||mode!==request.model||JSON.stringify([...chosen.keys()])!==JSON.stringify(request.archive_ids))return ready();
            if(result.archive.some(r=>chosen.get(r.id)?.version!==r.version)) {
              chosen.clear();draw();load(null);
              throw Error("版本发生变化，请重新勾选。");
            }
            confirm(request,result);
          }catch(err){if(valid(ticket)){ready();explain(err);}}
        };
        load(target);
        draw();
        find(target?"note":"query").focus();
      }
      function confirm(request,summary){
        const ai=request.model!=="local";
        const ticket=dialog("核对归档影响",`<div class="ga">
          <p class="ga-guide">${esc(group.name)} · ${num(summary.archive.length)} 条知识</p>
          ${summary.archive.map(v=>`<article class="ga-entry"><b>${esc(v.title)}</b>
            <small>${esc(v.kind)} · #${v.id} · v${v.version}</small>${effect(v)}
            <details><summary>核对内容节选</summary><p>${esc(v.excerpt)}${v.clipped?"…":""}</p></details>
            <a class="text-link" href="/wiki/${v.id}" target="_blank" rel="noopener">查看知识 ${icon("arrow")}</a></article>`).join("")}
          <p>原因　${esc(request.task)}</p>
          ${summary.account_rule?`<details class="gov-rule"><summary>随任务提交 · 归档评估 v${num(summary.account_rule.revision)}</summary><p>${esc(summary.account_rule.text)}</p></details>`:""}
          <p class="gov-tip">${esc(summary.warnings.join(" "))}</p>
          <button type="button" class="text-link" id="ga-edit">返回调整清单</button>
          <label class="ga-confirm"><input type="checkbox" id="gov-consent">${ai?"我同意本次将上述节选与理由交给 "+esc(summary.model_label)+" 评估，最多 "+num(summary.budget.calls)+" 次请求。":"清单已核对，仅准备本机申请。"}</label>
          </div>`,ai?"请管家评估":"准备归档申请",async()=>{
          if(!valid(ticket)||!id("consent").checked)return;
          const result=await api("start",{...request,consent:true,token:summary.token});
          if(valid(ticket)){closeDialog();navigate(result.id);}
        });
        find("edit").onclick=()=>select(null);
        id("ok").disabled=true;
        id("consent").onchange=()=>{id("ok").disabled=!id("consent").checked;};
      }
      select(initial,showHistory);
    }
    return {open,effect};
  };
})();
