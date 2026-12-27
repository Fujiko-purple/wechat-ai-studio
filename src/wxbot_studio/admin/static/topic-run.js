// The signed preview is the only authority for a manual gateway request.
(() => {
  "use strict";
  window.topicRun=({env,api,esc,num,icon,fail,adjusted})=>{
    const dialog=document.getElementById("sg-dialog");
    const $=key=>dialog.querySelector("#sg-"+key);
    let editing=false,basis="";
    let ticket=0, pending=false, body, preview, original, pool, pairs;
    const error=text=>{ $("problem").textContent=text; $("problem").hidden=!text; };
    const gate=()=> {
      const {group,model}=env();
      if (!group||!model) throw Error("当前服务未启用模型。可继续查看已有草稿，运行新任务需要启用本机网关。");
      return {account:group.account,room:group.room,model:model.id,mode:"catalog"};
    };
    const post=(action,data)=>AdminUI.api("/api/govern/"+action,{method:"POST",json:data});
    function close() {
      ticket++;
      editing=false;basis="";
      $("cancel").textContent="取消";
      if (dialog.open) dialog.close();
      body=preview=original=pool=pairs=null;
      pending=false;
      $("content").inert=$("extra").inert=false;
      $("content").replaceChildren();$("extra").replaceChildren();
    }
    function present(name) {
      close();error("");
      $("title").textContent=name;
      $("go").disabled=$("cancel").disabled=$("back").disabled=false;
      $("back").hidden=true;
      $("go").hidden=true;
      $("content").innerHTML='<p class="empty">正在核对当前范围…</p>';
      dialog.showModal();
    }
    function warn(err) {
      if (!$("form") && !$("extra").children.length && !$("choices")) $("content").replaceChildren();
      if (err.status===401||err.status===403) {close();fail(err);return;}
      error(err.payload?.error || (err.status?"暂时无法读取，请重新预览。":err.message));
    }
    function form(old) {
      const {catalog,group,model}=env();
      const fields=[["domains","领域"],["categories","分类"],["kinds","条目类型"]];
      const sections=fields.map(([k,title])=>{
        const entries=Object.entries(k==="kinds"?catalog.kinds:catalog.facets[k]||{});
        if(!entries.length)return "";
        return `<fieldset><legend>${title}</legend>
          <div>${entries.map(([key,n])=>`<label><input type="checkbox" name="${k}" value="${esc(key)}" ${old?.match[k]?.includes(key)?"checked":""}><span>${k==="kinds"?esc(n):esc(key)+" · "+num(n)}</span></label>`).join("")}</div></fieldset>`;
      }).join("");
      return `<form id="sg-form">
        <p class="sg-tip">${esc(group.name)} · ${basis?"保留此前的主题和逐条判断，只核对范围内新出现的资料。原资料有改动时，请重新试分。":"先按原有归属选择材料。管家只看内容，自主归纳可供查找的主题。"}</p>
        <label>待整理的资料<select id="sg-source">
          ${old?'<option value="reuse">沿用上次筛选条件，按当前内容重新取数</option>':""}
          <option value="fields">选择原有领域、分类或条目类型</option>
          ${catalog.views.filter(v=>!v.archived).map(v=>`<option value="saved/${esc(v.key)}">从视图选取 · ${esc(v.name)}</option>`).join("")}
        </select></label>
        <div id="sg-scope-fields" ${old?"hidden":""}>${sections}
        <small>同栏任选，跨栏同时满足。仅整理静态知识，跳过成员及聊天事件。</small></div>
        ${basis?`<p class="sg-tip">也可扩展选材范围，须包含原有全部资料。若需合并、拆分或改名，请用「调整建议」。</p>`:`<label>我的建议 <small>可选 · 只用于本次对照</small>
          <textarea id="sg-notes" rows="3" maxlength="600" placeholder="例如，希望从不同问法都能找到同一个对象。对名称相近但用途不同的条目，请保留区别。">${esc(old?.guidance)}</textarea></label>
        <p class="sg-tip">先独立归纳，再对照建议。最终每条另开上下文复查。下一步可留出几对条目检验结果。</p>`}
        ${!model?'<p class="callout">未启用本机模型。当前可阅读历史试分与复核结果。</p>':""}
      </form>`;
    }
    function open(old=null,base="") {
      present(base?"沿用主题检查新增资料":old?"调整建议并重新试分":"按内容试分");
      basis=base;
      original=old;
      $("content").innerHTML=form(old);
      $("form").onsubmit=e=>{e.preventDefault();};
      $("source").onchange=()=>{ $("scope-fields").hidden=$("source").value!=="fields"; };
      $("go").hidden=false;
      $("go").disabled=!env().model;
      $("go").textContent="预览资料";
      $("go").onclick=()=>working(select);
      $("cancel").focus();
    }
    async function working(fn){
      if(pending)return;
      const now=ticket;
      pending=true;
      error("");
      const title=$("go").textContent;
      $("go").disabled=$("back").disabled=$("cancel").disabled=true;
      $("go").textContent="核对中…";
      $("content").inert=$("extra").inert=true;
      try {await fn(now);}
      catch(err){if(now===ticket)warn(err);}
      finally {
        if(now===ticket) {
          pending=false;
          $("content").inert=$("extra").inert=false;
          $("back").disabled=$("cancel").disabled=false;
          if($("go").textContent==="核对中…") {$("go").textContent=title;$("go").disabled=false;}
        }
      }
    }
    async function select(now){
      const request=gate();
      const source=$("source").value;
      let match;
      if(source==="reuse") match=original.match;
      else if(source==="fields"){
        const form=new FormData($("form"));
        match=Object.fromEntries(["domains","categories","kinds"].map(k=>[k,form.getAll(k)]));
        if(!Object.values(match).some(a=>a.length))throw Error("请至少选择一项范围。");
      } else {
        const entry=await api("read",{key:source.slice(6)});
        if(now!==ticket)return;
        if(entry.filtered||entry.archived)throw Error("部分知识已不可见，请重新选择范围。");
        match=entry.definition.match;
      }
      body={...request,discover:{match,...(basis?{basis}:{guidance:$("notes").value.trim()}),pairs:[]}};
      pairs=(source==="reuse"&&original?.pairs)||[];
      preview=await post("preview",body);
      if(now!==ticket)return;
      pool=preview.discovery.rows;
      $("form").hidden=true;
      $("back").hidden=false;
      $("back").onclick=()=>{
        $("extra").replaceChildren();
        error("");$("form").hidden=false;
        $("go").hidden=false; $("go").textContent="预览资料"; $("go").disabled=$("back").disabled=false;
        $("go").onclick=()=>working(select);
        $("back").hidden=true;
      };
      if(preview.discovery.basis && !preview.discovery.calls) {
        $("extra").innerHTML=`<h3>没有待试分的新增资料</h3>
          <p>已核对 ${num(pool.length)} 条，版本和此前一致。未调用模型。可返回修改选材范围。</p>`;
        $("go").hidden=true;
        return;
      }
      showPreview(false);
    }
    function pairEditor() {
      const lookup=new Map(pool.map(r=>[r.id,r.title]));
      const opts=pool.map(r=>`<option value="${r.id}">${esc(r.title)} · #${r.id}</option>`).join("");
      return `<details class="sg-pick-pairs" ${pairs.length?"open":""}><summary>留出对照 · ${num(pairs.length)} 对</summary>
        <p>可选。预期不会交给模型。复核后，程序按实际归属检查。</p>
        <div>${pairs.map((p,i)=>`<div class="sg-pair"><span>${esc(lookup.get(p.left)||"已移出范围")} 与 ${esc(lookup.get(p.right)||"已移出范围")}</span>${p.same?"应同组":"应分开"}<button class="text-link" data-del="${i}">移除</button></div>`).join("")}</div>
        ${pairs.length>=12?"":`<div class="sg-pair-controls">
          <select id="sg-left" aria-label="第一条知识">${opts}</select>
          <select id="sg-right" aria-label="第二条知识">${opts}</select>
          <select id="sg-same" aria-label="预期关系"><option value="same">应同组</option><option value="apart">应分开</option></select>
          <button class="btn" id="sg-add">添加</button>
        </div>`}
      </details>`;
    }
    function showPreview(audit){
      const d=audit?preview.audit:preview.discovery;
      const label=preview.model_label;
      const title=audit?`${esc(d.criteria.name)} · 规则草稿 · 第 ${num(d.page)} 组`:`共 ${num(pool.length)} 条 · 预计最多 ${num(d.calls)} 次常规调用，另预留两次纠错`;
      const method=d.basis?.fill?`保留 ${num(d.basis.reused)} 条原判断。只对两轮都未归入的 ${num(d.basis.pending.length)} 条资料寻找新主题，原有分歧留给人工核对。`:d.basis?`本机已复核先前 ${num(d.basis.reused)} 条，仅向模型发送以下 ${num(d.basis.pending.length)} 条新资料和原有边界。模型可保留分歧或不归入，不能新增主题。`:d.surveys?`将全部资料分为 ${num(d.surveys)} 组独立归纳，再合并为一套主题。含逐项复核共 ${num(d.sections)} 段，全部通过后才有草稿。单段最多 ${num(preview.budget.calls)} 次，全程最多 ${num(preview.budget.total_tokens)} token。`:
        `从其中 ${num(d.sample||0)} 条归纳主题，再逐条试分。`;
      const help=audit?esc(d.criteria.description):`${method} 跳过 ${num(d.skipped)} 条成员或事件。${d.guidance?"<br>建议　"+esc(d.guidance):""}`;
      const rows=audit?d.rows.map(r=>r.item):d.basis?pool.filter(r=>d.basis.pending.includes(r.id)):pool;
      const prior=d.basis?`<details><summary>原有边界 · ${num(d.basis.topics.length)} 个主题</summary>
        <div class="sg-excerpts">${d.basis.topics.map(t=>`<article><b>${esc(t.name)}</b><p>纳入　${esc(t.scope)}</p><p>排除　${esc(t.avoid)}</p></article>`).join("")}</div></details>`:"";
      $("extra").innerHTML=`<h3>${title}</h3><p>${help}</p>${prior}
        <details><summary>核对将发给模型的 ${num(rows.length)} 条资料</summary><div class="sg-excerpts">
          ${rows.map(r=>`<article><b>${esc(r.title)}</b> ${esc(r.book)}<p>${esc(r.text||"未登记正文")}</p></article>`).join("")}</div>
        </details>
        ${audit?"":'<div id="sg-pick"></div>'}
        ${preview.account_rule?`<p class="sg-tip">上方建议含账号规则 v${num(preview.account_rule.revision)}。只在自主归纳后的建议对照中使用。</p>`:""}
        <p class="sg-tip">${esc(preview.warnings.join(" "))}</p>
        <label class="sg-consent"><input type="checkbox" id="sg-allow">同意本次将以上资料交给 ${esc(label)}，结果保存在本机</label>`;
      const refresh=()=>{
        $("go").disabled=true;$("allow").checked=false;
        if(audit)return;
        $("pick").innerHTML=pairEditor();
        if($("right"))$("right").selectedIndex=1;
      };
      refresh();
      if(!audit)$("pick").onclick=e=>{
        error("");
        const del=e.target.closest("[data-del]");
        if(del) pairs=pairs.filter((_,i)=>i!==Number(del.dataset.del));
        else if(e.target.id==="sg-add") {
          const left=Number($("left").value),right=Number($("right").value);
          if(left===right||pairs.some(p=>[p.left,p.right].includes(left)&&[p.left,p.right].includes(right))){
            error("请选择两条不同、尚未对照的知识。");return;
          }
          pairs=[...pairs,{left,right,same:$("same").value==="same"}];
        } else return;
        refresh();
        const section=$("pick").querySelector("details");section.open=true;
      };
      $("go").textContent=audit?"开始抽查":d.basis?.fill?"试补主题":d.basis?"仅试分新增资料":"开始试分";
      $("go").hidden=false;
      $("allow").onchange=()=>{$("go").disabled=!$("allow").checked;};
      $("go").onclick=()=>working(async now=>{
        if(!$("allow").checked||!preview||env().group.account!==body.account||env().group.room!==body.room)return;
        if(!audit && JSON.stringify(pairs)!==JSON.stringify(body.discover.pairs)){
          const updated={...body,discover:{...body.discover,pairs}};
          const next=await post("preview",updated);
          if(ticket!==now)return;
          if(JSON.stringify(next.discovery.rows)!==JSON.stringify(pool)||JSON.stringify(next.discovery.basis)!==JSON.stringify(preview.discovery.basis))throw Error("知识已有变化，请返回重新预览。");
          body=updated;preview=next;
        }
        const result=await post("start",{...body,token:preview.token,consent:true});
        if(ticket===now)location.assign("/govern?"+new URLSearchParams({account:body.account,room:body.room,run:result.id}));
      });
    }
    function fill(old,run) {
      present("为未归入项补充主题");
      return working(async now=>{
        body={...gate(),discover:{match:old.match,basis:run,fill:true,pairs:old.pairs||[]}};
        const result=await post("preview",body);
        if(now!==ticket)return;
        preview=result;
        pool=result.discovery.rows;
        pairs=body.discover.pairs;
        $("content").replaceChildren();
        showPreview(false);
      });
    }
    function probe(run) {
      present("用这批主题试问");
      $("content").innerHTML=`<form id="sg-form">
        <p class="sg-tip">先按原问题检索，再由模型决定是否借助本批主题补查。可以使用实际遇到的短问，不会向群发送回复。</p>
        <label>试问<input id="sg-question" type="text" maxlength="180" autocomplete="off" required placeholder="想查到什么资料？"></label>
        <label>提问前的语境 <small>可选 · 只使用此处填写的内容</small>
          <textarea id="sg-context" maxlength="600" rows="3" placeholder="可按原顺序补充相关上文，帮助理解代词和简称。"></textarea></label>
        <small>仅检查静态知识。请先移除个人标识和联系方式。</small>
        ${!env().model?'<p class="callout">当前进程没有启用本机模型。</p>':""}
      </form>`;
      const reset=()=>{
        $("extra").replaceChildren();error("");
        $("form").hidden=false;
        $("back").hidden=true;
        $("go").hidden=false;
        $("go").disabled=!env().model;
        $("go").textContent="核对范围";
        $("go").onclick=()=>working(submit);
        $("question").focus();
      };
      const submit=async now=>{
        if(!$("question").value.trim())throw Error("请填写要测试的问题。");
        body={...gate(),probe_topics:{run,question:$("question").value.trim(),context:$("context").value.trim()}};
        const pre=await post("preview",body);
        if(now!==ticket)return;
        $("form").hidden=true;
        $("extra").innerHTML=`<h3>${esc(pre.probe.ask.question)}</h3>
          ${pre.probe.ask.context?`<p class="sg-tip">${esc(pre.probe.ask.context)}</p>`:""}
          <p>初查范围 · ${num(pre.probe.count)} 条静态知识</p>
          <p>补查方向 · ${num(pre.probe.topics.length)} 个未保存主题</p>
          <div>${pre.probe.topics.map(n=>`<span class="sg-label">${esc(n)}</span>`).join("")}</div>
          <p class="sg-tip">${esc(pre.warnings.join(" "))}</p>
          <label class="sg-consent"><input type="checkbox" id="sg-allow">同意本次交给 ${esc(pre.model_label)}，至多 ${num(pre.budget.calls)} 次调用</label>`;
        $("back").hidden=false;
        $("back").onclick=reset;
        $("go").textContent="开始试问";
        $("go").disabled=true;
        $("allow").onchange=()=>{$("go").disabled=!$("allow").checked;};
        $("go").onclick=()=>working(async id=>{
          if(!$("allow").checked||env().group.account!==body.account||env().group.room!==body.room)return;
          const result=await post("start",{...body,token:pre.token,consent:true});
          if(id===ticket) location.assign("/govern?"+new URLSearchParams({account:body.account,room:body.room,run:result.id}));
        });
      };
      $("form").onsubmit=e=>{e.preventDefault();if(!pending&&env().model)working(submit);};
      reset();
    }
    async function revise(card, focus, existing) {
      if(!card || dialog.open) return;
      present("调整「"+card.name+"」的条目");
      const now=ticket;
      let report;
      try { report=(await api("comparison",{run:card.run})).report; }
      catch(err) {if(now===ticket)warn(err);return;}
      if(now!==ticket)return;
      const issue=r=>r.disputed.includes(card.name);
      const original=new Set(report.rows.filter(r=>r.accepted.includes(card.name)).map(r=>r.id));
      const initial=new Set(existing||original);
      const selected=new Set(initial);
      const changed=id=>original.has(id)!==selected.has(id);
      const rank=r=>r.id===focus?-1:issue(r)?0:original.has(r.id)?1:!r.accepted.length?2:3;
      const ordered=[...report.rows].sort((a,b)=>rank(a)-rank(b));
      $("content").innerHTML=`<p class="sg-tip">${esc(card.description)}</p>
        <p class="sg-tip">勾选要保留的条目。这里只调整一份视图，其他主题的归属和原始判断都会保留。</p>
        <div class="sg-revise-filter"><input id="sg-find" type="search" aria-label="查找条目或依据" placeholder="查找条目或依据" autocomplete="off">
          <select id="sg-filter-type" aria-label="按归属筛选">
            <option value="all">整批 · ${num(ordered.length)}</option>
            <option value="disputed">本主题分歧 · ${num(ordered.filter(issue).length)}</option>
            <option value="kept">已选中</option><option value="other">未选中</option>
            <option value="changed">已调整</option>
          </select></div>
        <div id="sg-choices" tabindex="0" aria-label="本批知识条目"></div>
        <div class="sg-tally"><span id="sg-tally" role="status"></span>
          <button type="button" class="text-link" id="sg-undo">还原管家建议</button></div>`;
      const tally=()=>{
        const added=[...selected].filter(id=>!original.has(id)).length;
        const removed=original.size+added-selected.size;
        editing=ordered.some(r=>initial.has(r.id)!==selected.has(r.id));
        $("go").disabled=!selected.size||!editing;
        $("undo").disabled=!(added+removed);
        $("cancel").textContent=editing?"放弃调整":"取消";
        $("tally").textContent=selected.size?`已选 ${num(selected.size)} 条 · 补选 ${num(added)} 条 · 移出 ${num(removed)} 条`:"请至少保留一条知识";
      };
      function list() {
        const q=$("find").value.trim().toLocaleLowerCase(),filter=$("filter-type").value;
        const matches=ordered.filter(r=>{
          if(filter==="disputed"&&!issue(r)||filter==="kept"&&!selected.has(r.id)||
             filter==="other"&&selected.has(r.id)||filter==="changed"&&!changed(r.id))return false;
          return !q||[r.title,r.proposed.quote,r.review.quote,r.proposed.why,r.review.why,...r.accepted,...r.disputed]
            .some(v=>v?.toLocaleLowerCase().includes(q));
        });
        $("choices").innerHTML=matches.map(r=>{
          const line=issue(r)?"本主题有分歧":original.has(r.id)?"管家建议保留":r.accepted.length?"已归入其他主题":"暂未归入";
          const proof=v=>`<span>${v.topics.includes(card.name)?"支持归入":"未选此主题"} · ${esc(v.why)}</span>`;
          return `<div class="sg-choice ${focus===r.id?"sg-highlight":""}">
            <label><input type="checkbox" data-id="${r.id}" ${selected.has(r.id)?"checked":""}>
              <span>${esc(r.title)} <small class="${issue(r)?"sg-warn":""}">${line}</small></span></label>
            <p>${esc(r.proposed.quote||r.review.quote||"暂无原文片段")}</p>
            <details><summary>查看两次判断</summary>${proof(r.proposed)}${proof(r.review)}
              <a href="/wiki/${r.id}" class="text-link" target="_blank" rel="noopener">核对原条目 ${icon("arrow")}</a></details>
          </div>`;
        }).join("")||'<p class="empty">没有符合筛选条件的知识。</p>';
        tally();
      }
      $("choices").onchange=e=>{
        if(!e.target.matches("input[data-id]"))return;
        const id=Number(e.target.dataset.id);
        e.target.checked?selected.add(id):selected.delete(id);
        if(["kept","other","changed"].includes($("filter-type").value))list();
        else tally();
      };
      $("undo").onclick=()=>{selected.clear();for(const id of original)selected.add(id);list();};
      $("filter-type").onchange=$("find").oninput=()=>{list();$("choices").scrollTop=0;};
      $("go").textContent="预览调整";
      $("go").hidden=false;
      $("go").onclick=()=>working(async id=>{
        const result=await api("preview",{run:card.run,class:card.number,members:[...selected]});
        if(ticket!==id)return;
        close();
        adjusted(card,result);
      });
      list();
      $("find").focus({preventScroll:true});
      dialog.scrollTop=0;
    }
    function audit(run,number,page) {
      present("独立抽查分类");
      return working(async now=>{
        body={...gate(),audit_view:{run,class:number,page}};
        const result=await post("preview",body);
        if(ticket!==now)return;
        preview=result;
        $("content").replaceChildren();
        showPreview(true);
      });
    }
    dialog.oncancel=e=>{e.preventDefault();if(!pending)close();};
    $("cancel").onclick=close;
    return {open,audit,probe,revise,fill,close,busy:()=>dialog.open||pending};
  };
})();
