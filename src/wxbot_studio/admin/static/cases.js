/* Operator labels stay out of the search input. Shared by reply details and the lab. */
(() => {
  "use strict";
  const {$,esc,icon,request,dialog,field,date,num}=StudioConsole;
  const d=dialog($("#case-dialog"));
  const reasons={missed:"没查到",irrelevant:"选错资料",gap:"缺少资料",reply:"回复没用好",baseline:"保留作对照"};
  let group, ticket=0, page=1, archived=false, item, choices=[], rows=[],busy=false;
  const controls='<button class="btn" data-cases>本群复测题</button>';
  const foot=(row)=>`<span>${row.revision?"第 "+row.revision+" 版":"新题目"}</span>`;
  const goLab=t=>`/studio?account=${group.account}&amp;room=${group.room}#lab/${t.startsWith("history-")?"history":"trace"}/${encodeURIComponent(t)}`;
  const label=t=>`<div class="test-name"><b>${esc(t.name)}</b><small>${esc(t.kind||"")} ${t.version?"· v"+t.version:""}</small></div>`;
  function start(scope) {
    group={account:scope.account,room:scope.room};
    archived=false;page=1;
  }
  function close() {
    ++ticket;
    if(d.element.open) d.element.close();
    item=null;rows=choices=[];busy=false;
    d.element.removeAttribute("aria-busy");
    d.body.replaceChildren();
    d.footer.replaceChildren();
  }
  d.element.addEventListener("close",()=>{if(!d.element.open)close();});
  async function perform(action,value,success,loading=true) {
    const seq=++ticket;
    if(loading)d.show("本群复测题","<p>正在读取本群资料…</p>");
    busy=true;
    d.element.setAttribute("aria-busy","true");
    field(d.notice,action==="archive"?"正在归档…":"");
    try {
      const data=await request("/api/cases/"+action,{...group,...value});
      if(seq===ticket && d.element.open)success(data);
    } catch(err) {
      if(seq===ticket && d.element.open) {
        if(loading)d.show("本群复测题","<p>未取得完整的复测资料。</p>",controls);
        if(action==="search")$("#test-options").replaceChildren();
        field(d.notice,err.message);
      }
    } finally {
      if(seq===ticket) {busy=false; d.element.removeAttribute("aria-busy");}
    }
  }
  function list() {
    perform("list",{page,archived},data=>{
      rows=data.rows;
      const docs=rows.map((r,i)=>`<div class="test-row">
        <div class="test-line"><small>${esc(reasons[r.reason])} · ${r.targets?"标记 "+r.targets+" 项":"仅供人工核对"} · ${date(r.updated)}</small>
        <div class="toolbar">${!r.stale?`<button class="text-link" data-open-test="${i}">${archived?"查看与恢复":"编辑"}</button>`:""}
          ${!archived?`<button class="text-link" data-archive="${i}">归档</button>`:""}</div></div>
        <div class="test-line"><b>${esc(r.stale?"原消息已变化或不可见，暂停复测。":r.question)}</b>
        ${!archived&&!r.stale?`<button class="btn" data-run-test="${i}">本地复测 ${icon("arrow")}</button>`:""}</div>
        </div>`).join("");
      d.show("本群复测题",`<div class="test-line">
        <p>按原问题的时间查群消息，知识使用当前版本。</p><button class="text-link" data-archived>${archived?"返回使用中":"查看归档"}</button></div>
        ${docs||`<div class="empty-state">${archived?"没有已归档的题目。":"从群聊中挑一句原话，或打开回复记录，点击“标记复测”。整理知识后再核对入选资料。"}</div>`}`,
        `<a class="text-link" href="/studio?account=${group.account}&amp;room=${group.room}#lab/history" data-close>从群聊找原题</a>
        <a class="text-link" href="/studio?account=${group.account}&amp;room=${group.room}#records" data-close>打开回复记录</a><small>只在本机检索，不调用模型。</small>
        ${page>1?'<button class="btn" data-move="-1">上一页</button>':""}${data.more?'<button class="btn" data-move="1">下一页</button>':""}`);
    });
  }
  function targets() {
    $("#test-targets").innerHTML=item.targets.map((t,i)=>`<div class="test-row">
      <div class="test-line">${label(t)}<div class="toolbar">
        <select aria-label="第 ${i+1} 项预期" data-want="${i}" ${t.unavailable?"disabled":""}>
          <option value="yes" ${t.want?"selected":""}>应选入</option><option value="no" ${!t.want?"selected":""}>不应选入</option>
        </select>
        <button class="quiet" data-remove-test="${i}" aria-label="移除第 ${i+1} 项">${icon("close")}</button></div>
      </div>${t.changed?`<p class="test-warn">${t.unavailable?"此项已不可用，请移除或换一个目标。":"标记时为 v"+t.previous+"，请核实当前版本后再保存。"}</p>`:""}</div>`).join("")||
      '<p class="test-hint">未标记条目时只保留问题，需人工核对结果。</p>';
  }
  function form() {
    choices=[];
    d.show(item.archived?"恢复复测题":item.revision?"编辑复测题":"标记复测",
      `<div class="test-question">${esc(item.question)}${item.long?"…":""}<small>${date(item.before)} · 仅引用原消息</small></div>
      <div class="test-line test-why"><label for="test-reason">要复核什么</label>
        <select id="test-reason">${Object.entries(reasons).map(([k,v])=>`<option value="${k}" ${item.reason===k?"selected":""}>${v}</option>`).join("")}</select></div>
      <h3>预期进入资料区的知识</h3>
      <p class="test-hint">按具体条目判断，作品与章节分开。最多标记 8 项。复测完成后才用这些标记核对结果。</p>
      <div id="test-targets"></div>
      <form id="test-search"><input type="search" maxlength="100" aria-label="查找复测目标" placeholder="输入名称、别名或《书名》第二章" required autocomplete="off"><button class="btn">查找</button></form>
      <div id="test-options" aria-live="polite"></div>
      <p class="test-hint">只把编号、版本、校验值和人工标记保存在本机。不会修改知识或训练模型。</p>`,
      `${controls}<small>${foot(item)}</small><button class="btn-primary" data-save-test>${item.archived?"按当前版本恢复":"保存复测题"}</button>`);
    targets();
    if(item.fresh)field(d.notice,"已归档的题目关联旧版原话，请按当前提问重新标记。");
    if(item.long||item.redacted)field(d.notice,"原提问过长或包含脱敏内容。可留作人工核对，不会自动截短复测。");
    $("#test-search").onsubmit=e=>{
      e.preventDefault();
      const query=$("#test-search input").value.trim();
      if(!query||busy)return;
      $("#test-options").textContent="查找中…";
      perform("search",{query},r=>{
        choices=r.items;
        $("#test-options").innerHTML=choices.map((t,i)=>`<div class="test-line">${label(t)}<div class="toolbar">
         <button class="text-link" data-add-test="${i}" data-expected="yes">应选入</button>
         <button class="text-link" data-add-test="${i}" data-expected="no">不应选入</button></div></div>`).join("")||'<p>没有找到本群可见的条目。</p>';
      },false);
    };
  }
  function open(trace,object) {
    perform("open",{trace,object},data=>{
      item=data;
      if(item.focus&&!item.targets.some(t=>t.id===item.focus.id)&&item.targets.length<8)
        item.targets.push({...item.focus,want:true});
      form();
      if(object&&!item.targets.some(t=>t.id===object)) field(d.notice,"这条资料已不可用或达到了标记上限，请手动核对。");
    });
  }
  function save() {
    if(item.targets.some(t=>t.unavailable))return field(d.notice,"请先移除已不可用的条目。");
    const {trace,origin,revision}=item;
    perform("save",{trace,origin,revision,reason:$("#test-reason").value,
      targets:item.targets.map(({id,stamp,want})=>({id,stamp,want}))},data=>{
      item=data;archived=false;page=1;
      d.show("复测题已保存",`<div class="test-question">${esc(item.question)}</div>
      <p>第 ${item.revision} 版 · ${item.targets.length} 项知识标记。现在可以核对本地检索结果，或在下次整理知识后再试。</p>`,
      `${controls}${!item.long&&!item.redacted?'<button class="btn-primary" data-run-one>本地复测</button>':""}`);
    },false);
  }
  function run({trace,revision}) {
    perform("run",{trace,revision},report=>{
      item=report.case;
      function column(title,v) {
        const state=v.incomplete?"检索未完成，暂不判断":v.matched==null?"待人工核对":v.matched?"符合标记":"有差异";
        return `<section class="test-result"><div class="test-line"><b>${title}</b><strong class="${v.matched===false?"test-bad":v.matched?"test-good":""}">${state}</strong></div>
          <small>${num(v.candidates)} 条候选 · ${num(v.count)} 条入选</small>
          ${v.checks.map((c,i)=>`<div class="test-line">${label(item.targets[i])}<div>
           <small>${item.targets[i].want?"应选入":"不应选入"}</small>　<b class="${v.incomplete?"":c.met?"test-good":"test-bad"}">${c.selected?"已选入":c.found?"命中未选":"未命中"}</b></div></div>`).join("")}</section>`;
      }
      d.show("本地复测结果",`<div class="test-question">${esc(item.question)}<small>${date(item.before)} 之前的本群消息 · 连续 ${report.recent} / ${report.recent_limit} 条${report.outside_quotes?"，另附窗口外引用 1 条":""}</small></div>
        ${column("本地检索",report.base)}${report.assisted?column("分类辅助 · "+esc(report.views.join("、")),report.assisted):
          `<p>${esc(report.error||"未匹配辅助视图，没有额外对照组。")}</p>`}
        <p class="test-hint">按具体条目核对入选结果，未调用 AI 规划或主回复。需要查看材料时，可带着原问题去实验室试查。</p>`,
        `${controls}<button class="btn" data-edit-one>编辑标记</button>
        <a href="${goLab(item.trace)}" class="btn-primary" data-close>去实验室试查 ${icon("arrow")}</a>`);
    });
  }
  d.element.onchange=e=>{
    if(e.target.dataset.want!=null)item.targets[e.target.dataset.want].want=e.target.value==="yes";
  };
  d.element.onclick=e=>{
    const b=e.target.closest("button");
    if(!b||busy||!d.element.open)return;
    const a=b.dataset;
    if(a.cases!=null)list();
    if(a.archived!=null){page=1;archived=!archived;list();}
    if(a.move) {page+=Number(a.move);list();}
    if(a.openTest!=null)open(rows[a.openTest].trace);
    if(a.editOne!=null)open(item.trace);
    if(a.runTest!=null)run(rows[a.runTest]);
    if(a.runOne!=null)run(item);
    if(a.addTest!=null) {
      const t=choices[a.addTest];
      const ix=item.targets.findIndex(v=>v.id===t.id);
      if(ix<0 && item.targets.length>=8) return field(d.notice,"最多添加 8 项。");
      item.targets[ix<0?item.targets.length:ix]={...t,want:a.expected==="yes"};
      targets();field(d.notice,"");
      $("#test-options").replaceChildren();
      $("#test-search input").select();
    }
    if(a.removeTest!=null){item.targets.splice(Number(a.removeTest),1); targets();field(d.notice,"");}
    if(a.saveTest!=null)save();
    if(a.archive!=null){
      const {trace,revision}=rows[a.archive];
      perform("archive",{trace,revision},()=>{if(rows.length===1&&page>1)page--;list();},false);
    }
  };
  window.StudioCases={
    open(scope,trace,object){start(scope);open(trace,object);},
    list(scope){start(scope);list();},close
  };
})();
