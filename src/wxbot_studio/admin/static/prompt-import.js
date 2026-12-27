/* Compare incoming private material locally. No preview action calls a model or changes the live profile. */
window.showPromptImport=function(context){
  "use strict";
  const {record,data,value,fieldName,titles,modal,apply}=context;
  const {$,esc,num,date,icon}=StudioConsole;
  const byKey=new Map(record.originals.map(v=>[v.key,v]));
  const adapted=record.suggested.filter(x=>data.setup.sections.some(r=>r.key===x.key));
  const unused=record.originals.filter(r=>!adapted.some(v=>v.refs.includes(r.key)));
  const chosen=new Set(adapted.filter(s=>!value[s.key]).map(s=>s.key));
  const notes={
    summary_sys:"原版的摘要压缩规则。单独保留，近期群聊仍按发言顺序进入主回复。",
    memory_close_sys:"旧版已停用这套结算规则。收录偏好来自记忆标准，审批与写入由系统处理。",
    get_hot_topics:"热榜工具的旧说明。此工具当前未挂接，不自动开通外部请求。"
  };
  const description=source=>`<div class="incoming-source"><b>${esc(source.title)}</b><small>${esc(source.source)} · ${num(Array.from(source.text).length)} 字</small></div><pre>${esc(source.text)}</pre>`;
  const entries=[...adapted,...unused.map(v=>({key:v.key,kept:true,refs:[v.key]}))];
  let current=entries.find(v=>v.key===fieldName)||entries[0];
  let showCurrent=false;
  const title=x=>x.kept?byKey.get(x.key).title:titles[x.key];
  modal.show("v3 提示词迁移稿",`
    <p class="incoming-lead">${esc(data.accounts.find(a=>a.id===data.account).name)}　·　${record.originals.length} 份原文　·　${adapted.length} 段可载入　·　${date(data.incoming.created)}</p>
    <p>默认勾选未自定义的段落。载入只更新编辑区，模型设置保持不变。</p>
    <div class="incoming-layout">
      <aside><div class="incoming-list"></div>
        <div class="incoming-tools"><button class="text-link" data-which="empty">只补空白</button><button class="text-link" data-which="none">清空勾选</button></div>
      </aside>
      <div class="incoming-work"></div>
    </div>`,`<small id="import-feedback" aria-live="polite"></small>
      <button class="btn" data-close>取消</button>
      <button class="btn-primary" id="use-import"></button>`);
  modal.element.classList.add("incoming-dialog");
  modal.element.addEventListener("close",()=>{
    modal.element.classList.remove("incoming-dialog");
    if(!modal.element.open)modal.body.replaceChildren();
  },{once:true});
  const list=$(".incoming-list"),work=$(".incoming-work");
  function status(){
    const n=adapted.filter(x=>chosen.has(x.key)&&value[x.key]&&value[x.key]!==x.text).length;
    $("#import-feedback").textContent=n?`将替换编辑区里 ${n} 段已有内容`:"不会应用到群聊";
    $("#use-import").disabled=!chosen.size;
    $("#use-import").textContent=`载入 ${chosen.size} 段到编辑区`;
  }
  function paint(){
    list.innerHTML=entries.map((x,i)=>`${i===adapted.length?'<h4>仅保留原件</h4>':""}
      <div class="incoming-row ${x===current?"picked":""}">
        ${x.kept?icon("file"):`<input type="checkbox" data-check="${i}" aria-label="载入${esc(title(x))}" ${chosen.has(x.key)?"checked":""}>`}
        <button type="button" data-idx="${i}" aria-pressed="${x===current}">${esc(title(x))}${!x.kept&&value[x.key]?`<small>${x.text===value[x.key]?"已相同":"已有内容"}</small>`:""}</button></div>`).join("");
    const original=current.refs.map(k=>byKey.get(k)).filter(Boolean);
    const existing=current.kept?"":(value[current.key]||data.setup[current.key]||"");
    work.innerHTML=`<div class="incoming-main-head"><h3>${esc(title(current))}</h3>
      ${current.kept?"":`<button class="text-link" id="import-toggle">${showCurrent?"对照 v3 原文":"对照当前编辑区"}</button>`}</div>
      <p>${esc(current.note||notes[current.key]||"旧版文本留作核对，不会直接注入。")}</p>
      <div class="incoming-side ${current.kept?"single":""}">
        <section><h4>${showCurrent?"当前编辑区":"v3 原文"}</h4>
          <div>${showCurrent?`<pre>${esc(existing)||"本段沿用程序规则，没有额外提示词。"}</pre>`:original.map(description).join("")}</div></section>
        ${current.kept?"":`<section><h4>Studio 适配稿</h4><div><pre>${esc(current.text)}</pre></div></section>`}
      </div>`;
    if($("#import-toggle"))$("#import-toggle").onclick=()=>{showCurrent=!showCurrent;paint();};
    status();
  }
  list.onchange=e=>{
    const x=entries[e.target.dataset.check];
    if(x&&!x.kept){
      if(e.target.checked)chosen.add(x.key);else chosen.delete(x.key);
      status();
    }
  };
  list.onclick=e=>{
    const target=e.target.closest("[data-idx]");
    if(!target)return;
    current=entries[+target.dataset.idx];
    showCurrent=false;paint();list.querySelector(`[data-idx="${target.dataset.idx}"]`)?.focus({preventScroll:true});
    if(list.getBoundingClientRect().width>work.getBoundingClientRect().width*.8)work.scrollIntoView({block:"nearest"});
  };
  $(".incoming-tools").onclick=e=>{
    const which=e.target.dataset.which;
    if(!which)return;
    chosen.clear();
    if(which==="empty")adapted.filter(x=>!value[x.key]).forEach(x=>chosen.add(x.key));
    paint();
  };
  $("#use-import").onclick=()=>{
    const items=adapted.filter(r=>chosen.has(r.key));
    if(items.length)apply(Object.fromEntries(items.map(r=>[r.key,r.text])),chosen.has(current.key)?current.key:items[0].key);
  };
  paint();
};
