// The selection belongs to this dialog, under one account and group. Nothing is sent on selection.
"use strict";
window.createGovComparison = ({api, esc, num, dialog, message, revoked, valid, prepare}) => {
  const types={entity:"词条",meme:"群梗",work:"作品",chapter:"章节",episode:"话题",member:"成员"};
  const short = i => [types[i.kind]||i.kind,i.book?(i.book+" #"+i.work_id):"",i.domain,i.author,
    i.order!=null?"第 "+i.order+" 项":"",i.local?"":"共享"].filter(Boolean).join(" · ");
  const identity = i => `<a class="text-link" target="_blank" rel="noopener" href="/wiki/${Number(i.id)}">${esc(i.name)||"未命名"} <small>#${Number(i.id)} · v${Number(i.version)}</small></a>`;
  const stats = g => `关联 ${num(g.unique_sources)} 条不同消息 · 其中 ${num(g.shared_sources)} 条由多项共用`;
  const row = i => `<div>${identity(i)}<small>${esc(short(i))} · 关联 ${num(i.sources)} 条消息
    <a class="text-link" href="/lineage/${Number(i.id)}" target="_blank" rel="noopener">溯源</a>
    ${i.local && ["chapter","work","meme","entity"].includes(i.kind)?`<a class="text-link" href="/govern?intent=source&amp;object=${Number(i.id)}" target="_blank" rel="noopener">查找原话</a>`:""}</small></div>`;
  const summary = (data,stale=false) => data ? `<section class="gcmp-list">
    ${stale?'<p class="gov-tip caution">知识、版本或来源有变化。此处保留当时的比对，链接打开当前资料。</p>':""}
    ${(data.signals||[]).map(s=>`<strong>${esc(s.label)} · ${s.ids.map(id=>"#"+Number(id)).join("、")}</strong><br>`).join("")}
    <b>${stats(data)}</b><small>仅统计本群可见的关联。尚未核实原话是否支持条目。</small>
    ${data.items.map(i=>`<div class="gcmp-row">${row(i)}</div>`).join("")}</section>` : "";

  function open(ai) {
    const ticket=dialog("核对重复与同源线索","<p>正在本机核对可见知识和出处…</p>");
    const host=document.getElementById("gov-modal-content");
    const selected=new Map();
    const labels={all:"全部",body:"正文相同",source:"共用原话",name:"名称相同"};
    let version=0, criterion="all", page=1, key="", subpage=1;
    const current=()=>valid(ticket);
    const dataForPage=()=> key ? {criterion,page:subpage,key} : {criterion,page};
    const navigation = r => r.pages<2?"":`<div class="gcmp-nav">
      <button class="btn" data-move="-1" ${r.page===1?"disabled":""}>上一页</button>
      <span>第 ${num(r.page)} / ${num(r.pages)} 页</span>
      <button class="btn" data-move="1" ${r.more?"":"disabled"}>下一页</button></div>`;
    const badge=g=>`<b>${esc(g.label)} · ${num(g.count)} 条</b>${g.different_contexts?"<em>归属有差异</em>":""}`;
    const list = r => `<div class="gcmp-filter">${Object.entries(labels).map(([id,v])=>`<button type="button" data-criterion="${id}" aria-pressed="${id===criterion}">${v} ${num(id==="all"?Object.values(r.counts).reduce((a,b)=>a+b,0):r.counts[id])}</button>`).join("")}</div>
      <small>${num(r.total)} 组线索涉及 ${num(r.entries)} 条知识，同一项可在多组出现。选择一组逐项核对。</small>
      ${r.groups.map(g=>`<button class="gcmp-card" data-key="${esc(g.key)}">${badge(g)}
        ${g.items.map(i=>`<span>${esc(i.name)||"未命名"} <small>${esc(short(i))}</small></span>`).join("")}
        <small>${stats(g)} <strong>查看 ›</strong></small></button>`).join("")||"<p>当前范围未找到这类线索。</p>"}
      ${navigation(r)}<details><summary>这些线索怎么算？</summary><p>仅查当前群可见的有效知识。名称按大小写、全半角与空白规范化。正文比较完整的静态内容，统一全半角和空白，至少 16 字。共用原话按本群关联的消息编号去重，同一消息的不同用途只计一次。这里没有读取聊天原文，也不会自动合并。</p></details>`;
    const groupDetail = r => {
      const g=r.groups[0];
      if (g.count===2 && !selected.size) g.items.forEach(i=>selected.set(i.id,i));
      return `<button class="text-link" data-return>‹ 返回线索</button>
        <div class="gcmp-list">${badge(g)}<small>${stats(g)}。同一条消息可以包含多个不同主题。</small>
        ${g.items.map(i=>`<div class="gcmp-row">
          <input type="checkbox" data-id="${Number(i.id)}" aria-label="选择 ${esc(i.name)} #${Number(i.id)}" ${selected.has(i.id)?"checked":""}>${row(i)}</div>`).join("")}</div>
        ${navigation(r)}<div class="gcmp-footer">
        <small role="status" data-count></small><button type="button" data-prepare class="btn btn-primary">交给管家比对</button></div>
        <small>${ai?"选 2–8 条，可跨页勾选。先填写任务，确认后才调用模型。不会合并或删除。":"当前未配置 AI，可打开知识和来源自行核对。"}</small>`;
    };
    async function show() {
      const mark=++version;
      host.setAttribute("aria-busy","true");
      try {
        const r=await api("overlaps",dataForPage());
        if (!current() || mark!==version) return;
        host.innerHTML=`<div class="gcmp">${key?groupDetail(r):list(r)}</div>`;
        const sync=()=>{
          host.querySelector("[data-count]").textContent="已选 "+selected.size+" / 8 条";
          host.querySelector("[data-prepare]").disabled=!ai || selected.size<2;
          for (const b of host.querySelectorAll("[data-id]")) b.disabled=selected.size>=8 && !b.checked;
        };
        if (key) sync();
        host.querySelector(".gcmp").onchange=e=>{
          if (!current() || mark!==version || !e.target.dataset.id) return;
          const i=r.groups[0].items.find(i=>i.id===Number(e.target.dataset.id));
          if (!i) return;
          if (e.target.checked && selected.size<8) selected.set(i.id,i);
          else selected.delete(i.id);
          sync();
        };
        host.querySelector(".gcmp").onclick=e=>{
          const b=e.target.closest("button");
          if (!b || b.disabled || !current() || mark!==version) return;
          const d=b.dataset;
          if (d.criterion) {criterion=d.criterion;page=1;}
          else if (d.key) {key=d.key; subpage=1;selected.clear();}
          else if ("return" in d) {key="";selected.clear();}
          else if (d.move) {if (key) subpage+=Number(d.move);else page+=Number(d.move);}
          else if ("prepare" in d) return prepare([...selected.values()]);
          else return;
          show();
        };
      } catch(err) {
        if (!current() || mark!==version || revoked(err)) return;
        host.innerHTML=`<p>${esc(message(err))}</p><button class="text-link">重新读取线索</button>`;
        host.querySelector("button").onclick=()=>{key="";page=1;selected.clear();show();};
      } finally {
        if (current() && mark===version) {
          host.removeAttribute("aria-busy");
          host.scrollTop=0;
        }
      }
    }
    show();
  }
  return {open,summary};
};
