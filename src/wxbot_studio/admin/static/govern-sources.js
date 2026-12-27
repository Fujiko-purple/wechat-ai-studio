"use strict";
// User picks the source and any surrounding text separately. Looking at a result never starts a model.
window.createGovSources=({api,esc,num,date,dialog,valid,revoked,message,prepare})=>{
  const area=()=>document.getElementById("gov-modal-content");
  const part=i=>i.parts>1?" · 第 "+i.part+"/"+i.parts+" 段":"";
  const labels=i=>`${esc(i.sender)} · ${esc(date(i.ts))} · ${num(i.chars)} 字${part(i)}`;
  const preview=messages=>messages?.length?`<section class="gsrc-preview"><b>本次发送的群聊片段 · ${num(messages.length)} 条</b>
    ${messages.map(i=>`<details ${i.primary?"open":""}><summary>${i.primary?"拟补来源":"仅作背景"} · ${esc(i.speaker)} · ${labels(i)}</summary><p>${esc(i.text)}</p></details>`).join("")}
    </section>`:"";
  const report=v=>v?`<div class="gsrc-check">
    <b>知识原句 · v${Number(v.version)} · 第 ${num(v.position)} 字</b><p>${esc(v.claim)}</p>
    <b>原话引文 · ${esc(v.ref)}</b><p>${esc(v.quote)}</p>
    <small>${esc(v.summary)}。核验只覆盖上述原句和已选材料。</small></div>`:"";

  function open(oid,ai,groupName) {
    const ticket=dialog("查找群聊原话","<p>正在本机按名称查找…</p>");
    const host=area();
    let version=0,last,scroll=0;
    const current=()=>valid(ticket);
    const h=(i)=>`<div class="gsrc-title"><small>${esc(groupName)} · 仅本地查看</small>
      <b>${esc(i.name)||"未命名"} <small>#${Number(i.id)} · v${Number(i.version)}</small></b></div>`;
    const tag=i=>i.protected?"含隐藏内容":i.linked?"已关联":"";
    const excerpt=(i,q)=>{
      const at=q?i.text.indexOf(q):-1;
      if(at<0)return esc(i.text);
      return esc(i.text.slice(0,at))+"<mark>"+esc(q)+"</mark>"+esc(i.text.slice(at+q.length));
    };
    function list(r) {
      const soft=r.match==="terms",origin=r.match==="origin";
      const fields={meaning:"含义",origin_summary:"来历",usage_context:"用法",summary:"摘要",detail:"详情",content:"正文",
        chapter_summary:"章节摘要",overview:"概览",worldview_summary:"世界观"};
      const mode=r.linked?"linked":r.match;
      return `${h(r.object)}
        <div class="gcmp-filter">${Object.entries({origin:"追溯出处",literal:"连续原词",terms:"相关词",linked:"已关联"}).map(([k,t])=>`<button data-match="${k}" aria-pressed="${k===mode}">${t}</button>`).join("")}</div>
        <form class="gsrc-query" ${origin?"hidden":""}><input type="search" aria-label="原话关键词" value="${esc(r.query)}" placeholder="${r.linked?"留空查看已关联的原话":"输入两字以上的原词或短句"}" maxlength="100" minlength="2" ${r.linked?"":"required"}>
          <button type="submit" class="btn btn-primary">查找</button></form>
        <div class="gsrc-terms" ${origin?"hidden":""}>${r.suggestions.map((s,i)=>`<button data-term="${i}">${esc(s)}</button>`).join("")}</div>
        <small>${origin?"按名称和别名找到 "+num(r.checked)+" 条，按正文重合排序，同分优先早期消息。"+(r.candidate_cap?"仅核对最早 2,400 条。":"")+(r.sampled?"长文取首、中、尾各一段。":""):soft?"取全文索引前 80 条线索，回到群消息校验后，按词语重合找到 "+num(r.checked||0)+" 条。":"按消息时间从新到旧。"} 仅列本群非机器人文字消息，命中不代表支持知识。</small>
        ${r.items.map((i,k)=>`<button class="gsrc-hit" data-hit="${k}">
          <small>${labels(i)} ${tag(i)?`<em>${tag(i)}</em>`:""}</small>
          <span>${excerpt(i,soft?"":r.query)}</span>${origin?`<small>${i.common>=2?`与${esc(fields[i.field]||"正文")}连续重合 ${num(i.common)} 字`:"仅有名称线索"}</small>`:""}<strong>查看前后文 ›</strong></button>`).join("")||
          `<div class="gsrc-empty"><p>没有找到匹配的群友原话。</p><small>${soft?"试试缩短关键词，或改用原句直接查消息。":"可换用别名、正文里的短句，或试试相关词。"}</small></div>`}
        ${r.more||r.page>1?`<div class="gcmp-nav">
          <button class="btn" data-move="-1" ${r.page<=1?"disabled":""}>上一页</button>
          <small>第 ${num(r.page)} 页</small><button class="btn" data-move="1" ${r.more?"":"disabled"}>下一页</button></div>`:""}`;
    }
    const neighbors=(rows,offset)=>rows.map((i,k)=>`<label class="gsrc-near">
      <input type="checkbox" data-near="${offset+k}" ${i.protected?"disabled":""}><span>
      <small>${labels(i)} ${tag(i)}</small>${esc(i.text)}</span></label>`).join("");
    function detail(r){
      const p=r.match;
      return `<button class="text-link" data-return>‹ 返回查找结果</button>${h(r.object)}
        <small>前后半小时内各取至多 3 条群友文字消息。勾选的邻近消息仅作背景，长段会在确认前显示完整内容。</small>
        ${neighbors(r.before,0)}
        <div class="gsrc-focus"><b>${p.linked?"已有关联":"待核对原话"}</b>
          <small>${labels(p)}</small><p tabindex="0">${esc(p.text)}</p>
          ${p.parts>1?`<div class="gcmp-nav"><button class="btn" data-part="-1" ${p.part===1?"disabled":""}>上一段</button>
          <small>${p.part} / ${p.parts}</small><button class="btn" data-part="1" ${p.part===p.parts?"disabled":""}>下一段</button></div>`:""}</div>
        ${neighbors(r.after,r.before.length)}
        <div class="gcmp-footer"><small role="status" data-count></small>
          <button data-pick class="btn btn-primary">准备核对来源</button></div>
        <small>${p.protected?"该片段含隐藏内容，不能交给模型。":p.linked?"已经关联过这条消息，无需再补。":ai?"确认后才请求模型。只允许为这条知识补充所选来源。":"未配置模型，可先在本机查看原文。"}</small>`;
    }
    function bind(r,mark) {
      const panel=host.querySelector(".gsrc");
      const active=()=>current()&&mark===version;
      const details=typeof r.match==="object";
      const selection=()=>{
        const others=[...r.before,...r.after];
        return [r.match,...[...panel.querySelectorAll("[data-near]:checked")].map(b=>others[Number(b.dataset.near)])];
      };
      const sync=()=>{
        const picks=selection(),size=picks.reduce((sum,i)=>sum+i.chars,0),over=size>12000;
        panel.querySelector("[data-count]").textContent=over?"超过 12,000 字，请减少背景":"来源 1 条 · 背景 "+(picks.length-1)+" 条 · "+num(size)+" 字";
        panel.querySelector("[data-pick]").disabled=over||!ai||r.match.linked||r.match.protected;
      };
      if(details){panel.onchange=sync;sync();}
      else panel.querySelector("form").onsubmit=e=>{
        e.preventDefault();
        if(active()) load({query:panel.querySelector("input").value.trim(),match:r.match,linked:r.linked});
      };
      panel.onclick=e=>{
        const b=e.target.closest("button");
        if (!b||b.disabled||!active())return;
        const d=b.dataset;
        if ("match" in d) {
          if(d.match==="origin")load({match:"origin"});
          else if(d.match==="linked")load({linked:true});
          else if(d.match==="terms")load({match:"terms",query:r.suggestions.includes(r.query)||!r.query?r.suggestion:r.query});
          else load({});
        } else if ("term" in d) load({query:r.suggestions[Number(d.term)],match:r.match,linked:r.linked});
        else if ("move" in d) load({query:r.query,linked:r.linked,match:r.match,page:r.page+Number(d.move)});
        else if ("hit" in d) {
          scroll=host.scrollTop;
          load({ref:r.items[Number(d.hit)].ref});
        } else if("part" in d)load({ref:r.match.ref,part:r.match.part+Number(d.part)});
        else if ("return" in d) load(last,scroll);
        else if ("pick" in d)prepare(r.object,selection());
      };
    }
    async function load(params,at=0) {
      const mark=++version;
      host.setAttribute("aria-busy","true");
      try{
        const r=await api("sources",{object:oid,...params});
        if (!current()||mark!==version)return;
        if (!params.ref)last=params;
        host.innerHTML=`<div class="gsrc">${params.ref?detail(r):list(r)}</div>`;
        bind(r,mark);
        host.scrollTop=at;
      }catch(err){
        if (!current()||mark!==version||revoked(err))return;
        host.innerHTML=`<p>${esc(message(err))}</p><button class="text-link">重新查找</button>`;
        host.querySelector("button").onclick=()=>load({});
      }finally{
        if (current()&&mark===version)host.removeAttribute("aria-busy");
      }
    }
    load({match:"origin"});
  }
  return {open,preview,report};
};
