// A confirmed comparison lives only in this question's page state. No automatic model calls.
(() => {
  "use strict";
  const {esc, icon, num, date, field, dialog} = StudioConsole;
  const ui=dialog(document.getElementById("topic-answers"));
  const names={base:"原检索",catalog:"参考目录",supplement:"按主题补查"};
  const explain={
    base:"沿用原来的检索规划",
    catalog:"规划可参考本批主题，照常查库",
    supplement:"沿用第二组规划，执行选定的补查"
  };
  // Each trial mode states its own knowledge time. They must never be presented as interchangeable.
  const modes={
    draft:{label:"当前草案实验（当前知识）",hint:"用今天保存的管家分类草稿做三组同题对照；知识取当前库，草稿未发布，不代表当时可知。"},
    current:{label:"用当前知识回答旧问",hint:"正式分类与知识都取当前状态，可能含提问后才出现的分类、样例和资料；不代表当时可知。"},
    as_of:{label:"截止原消息的历史正式分类",hint:"仅分类版本与辅助开关按服务端原消息时间回看当时已发布版本；普通知识仍取当前库，不是完整历史快照。"}
  };
  let serial=0;
  const valid=n=>n===serial && ui.element.open;
  const tell=text=>field(ui.notice,text);
  const button=(key,text)=>`<button class="btn" type="button" data-tt="${key}">${text}</button>`;
  const back=button("back","另选一批");
  const close='<button class="btn" type="button" data-close>关闭</button>';
  const find=action=>ui.element.querySelector(`[data-tt="${action}"]`);
  const title=r=>r.titles.join("、")+(r.count>2?" 等":"");
  function question(item) {
    return `<div class="tt-question"><small>${esc(item.question.sender)} · ${esc(date(item.question.at))}</small>
      <b>${esc(item.question.text)}</b></div>`;
  }
  // Knowledge time and limits are rendered as visible page text, not only in a tooltip.
  function knowledgeBox(k){
    if(!k)return "";
    const limits=(k.limitations||[]).map(x=>`<li>${esc(x)}</li>`).join("");
    const cutoff=k.mode==="as_of"&&k.as_of_ms?`<small>分类截止：服务端原消息时间 ${esc(date(k.as_of_ms))}</small>`:"";
    return `<div class="tt-knowledge tt-knowledge-${esc(k.mode||"draft")}" data-knowledge-mode="${esc(k.mode||"draft")}">
      <b>${esc(k.label||modes[k.mode||"draft"].label)}</b>${cutoff}
      <p>${esc(k.statement||modes[k.mode||"draft"].hint)}</p>
      ${limits?`<details class="tt-more tt-limits"><summary>知识时间与限制</summary><ul>${limits}</ul></details>`:""}
    </div>`;
  }

  function reset() {
    serial++;
    ui.element.close();
    ui.element.classList.remove("tt-wide");
    ui.body.replaceChildren();
    ui.footer.replaceChildren();
    tell("");
  }
  function open(root,room,item,api,preset=""){
    if(item.blocked || !root.isConnected) return;
    const current=()=>root.isConnected;
    const scope=new URLSearchParams({account:room.account, room:room.room});
    const link=run=>"/views?"+scope+"&ideas=1&focus="+encodeURIComponent(run);
    // Legacy draft requests keep {run}; formal requests send only mode and never a draft run.
    const params=(run,mode="draft")=>({ref:item.question.ref,window:item.window,recent:item.recent,...(mode==="draft"?{run}:{mode})});
    const badge=()=>{
      const target=root.querySelector("[data-dh=answers]");
      if(target && target.dataset.question===item.question.ref){
        target.textContent=item.tt?.wait?"对照进行中":item.tt?.result?"看对照回答":"对照回答";
      }
    };
    function start(titleText,body,buttons,wide=false){
      ui.element.classList.toggle("tt-wide",wide);
      ui.show(titleText,body,buttons);
      return ++serial;
    }
    function fail(why,mode="draft"){
      if(!current())return;
      start("这次未能对照",question(item)+`<p>${esc(why)}</p>`,back+close);
      find("back").onclick=()=>mode==="draft"?choose():pickModes();
    }
    function pickModes(){
      if(!current())return;
      start("选择试算方式",question(item)+`
        <p class="tt-muted">先明确这次拿什么知识回答旧问题。三种方式的时间含义不同，结果不能互相冒充。</p>
        <div class="tt-modes">
          ${Object.keys(modes).map(k=>`<button type="button" class="tt-mode" data-tt-mode="${k}">
            <b>${esc(modes[k].label)}</b><small>${esc(modes[k].hint)}</small></button>`).join("")}
        </div>`,close);
      for(const b of ui.body.querySelectorAll("[data-tt-mode]")){
        b.onclick=()=>b.dataset.ttMode==="draft"?choose():previewMode(b.dataset.ttMode);
      }
    }
    async function choose(before="",focus=""){
      if(!current())return;
      const n=start("选择一批分类草稿",question(item)+`<p class="tt-info">正在读取本群草稿…</p>`+knowledgeBox({mode:"draft",label:modes.draft.label,statement:modes.draft.hint,limitations:[]}),close);
      try {
        const data=await api("topic-runs",{before,focus});
        if(!valid(n)||!current())return;
        const buttons=`<a class="link" href="/views?${scope}&ideas=1" target="_blank" rel="noopener">查看管家试分 ${icon("arrow")}</a>
          ${before||focus?button("first","回到最近"):""}${data.next?button("next","更早的草稿"):""}${button("back","另选方式")}${close}`;
        const rows=data.items.map((it,i)=>`<button type="button" class="tt-task" data-test-batch="${i}">
          <span><strong>${esc(title(it))}</strong><small>${esc(date(it.at))} · ${num(it.count)} 个主题${it.entries?" · "+num(it.entries)+" 条资料":""} · ${esc(it.run.slice(4,12))}</small></span>
          ${icon("next")}</button>`).join("");
        start("选择一批分类草稿",question(item)+`<p>用同一句话比较普通检索和分类辅助。选择后先看范围，不会立即调用模型。</p>`+knowledgeBox({mode:"draft",label:modes.draft.label,statement:modes.draft.hint,limitations:[]})+`
          <div class="tt-tasks">${rows||"<p>这一页没有可用的分类草稿。可以查看更早的记录，或先请管家按内容试分。</p>"}</div>`,buttons);
        for(const row of ui.body.querySelectorAll("[data-test-batch]")){
          row.onclick=()=>preview(data.items[Number(row.dataset.testBatch)].run);
        }
        if(find("next"))find("next").onclick=()=>choose(data.next);
        if(find("first"))find("first").onclick=()=>choose();
        if(find("back"))find("back").onclick=()=>pickModes();
      }catch(e){if(valid(n))fail(e.message,"draft");}
    }
    const agree=(model,formal)=>`<label class="tt-agree"><input type="checkbox" autocomplete="off">
      <span>同意这次将所选原话、连续前文、说话人线索、${formal?"本轮已发布正式分类目录":"候选目录"}和检索到的片段经本机反代提交给 ${esc(model)}。资料中仍可能有昵称、专名${formal?"或当前知识中的提问后内容":""}。</span>
    </label>`;
    async function loadPreview(mode,run){
      if(!current())return;
      const n=start(mode==="draft"?"对照回答":(mode==="as_of"?"历史正式分类试算":"当前正式分类试算"),question(item)+`<p class="tt-info">正在核对原话、前文、${mode==="draft"?"分类草稿":"正式分类版本"}与知识时间…</p>`,close);
      try{
        const check=await api("topic-preview",params(run,mode));
        if(!valid(n)||!current())return;
        if(mode==="draft")showDraftPreview(check,run); else showFormalPreview(check,mode);
      }catch(e){if(valid(n))fail(e.message,mode);}
    }
    const preview=run=>loadPreview("draft",run);
    const previewMode=mode=>loadPreview(mode);

    function showDraftPreview(check,run){
      start("对照回答",question(item)+`
        <div class="tt-intro"><b>同一句话，三种取材方式 · 当前草案实验（当前知识）</b>
          <ol>${Object.keys(names).map(k=>`<li><b>${names[k]}</b>${explain[k]}</li>`).join("")}</ol>
          <p>共用同一份连续群聊和测试人设。主回复只接收文字，不执行工具、网页搜索或群聊发送。相同输入共用一次回复。</p>
        </div>
        <div class="tt-scope"><div><b>${num(check.timeline)} 条</b><small>提问前文 · 约 ${num(check.preview_chars)} 字${check.quoted?" + 窗口外引用":""}</small></div>
          <div><b>${num(check.topics.length)} 个草案主题</b><small>当前可查知识 ${num(check.available)} 条</small></div>
          <div><b>最多 ${num(check.max_calls)} 次</b><small>两次规划及不同的回复</small></div></div>
        <details class="tt-more"><summary>核对本批主题 · ${esc(run.slice(4,12))}</summary>
          <div class="tt-tags">${check.topics.map(t=>`<span>${esc(t)}</span>`).join("")}</div>
          <a class="link" target="_blank" rel="noopener" href="${link(run)}">查看分类草稿 ${icon("arrow")}</a></details>
        ${knowledgeBox(check.knowledge)}
        <p class="tt-muted">使用今天的知识，可能含提问后才知道的内容。试算按用量计费，本机只记调用用量与状态。不会保存问题或回答副本；不联网搜索、不发送群消息。</p>
        ${check.ready?agree(check.model,false):'<p class="notice">本次启动没有配置试验模型。可先查看原话和做本地试查。</p>'}
        `,button("back","另选一批")+(check.ready?'<button type="button" class="btn-primary" data-tt="run" disabled>开始对照</button>':close));
      find("back").onclick=()=>choose("",run);
      if(check.ready){
        const box=ui.body.querySelector(".tt-agree input");
        const runBtn=find("run");
        box.onchange=()=>{runBtn.disabled=!box.checked;};
        runBtn.onclick=()=>{
          if(!box.checked||item.tt?.wait||!current()||!ui.element.open)return;
          runBtn.disabled=true;
          compare(run,check.ticket,"draft");
        };
      }
    }

    function showFormalPreview(check,mode){
      const k=check.knowledge||{};
      const heading=mode==="as_of"?"历史正式分类试算":"当前正式分类试算";
      if(!check.supported){
        start(heading,question(item)+knowledgeBox(k)+`<p class="notice">${esc(k.reason_text||"此模式在当前入口不受支持，未执行。")}</p>`+`<p class="tt-muted">不会改用当前草案或其他知识时间冒充这次选择。</p>`,button("back","另选方式")+close);
        find("back").onclick=()=>pickModes();
        return;
      }
      const classes=check.classes||[];
      const tags=classes.map(c=>`<span>${esc(c.name)} · v${num(c.version)}</span>`).join("");
      const total=check.available_classes??classes.length;
      const caps=check.catalog_limits||{initial:6,max:12};
      start(heading,question(item)+knowledgeBox(k)+`
        <div class="tt-scope"><div><b>${num(check.timeline)} 条</b><small>提问前文 · 约 ${num(check.preview_chars)} 字${check.quoted?" + 窗口外引用":""}</small></div>
          <div><b>${num(total)} 个可用类</b><small>当前可查知识 ${num(check.available)} 条</small></div>
          <div><b>最多 ${num(check.max_calls)} 次</b><small>规划、至多一次补目录及主回复</small></div></div>
        <details class="tt-more"><summary>${mode==="as_of"?"截止时点已发布":"当前已发布"}的分类快照 · 这里最多列出 ${num(classes.length)} 项${check.classes_truncated?"（已截取）":""}</summary>
          <div class="tt-tags">${tags||"<span>没有启用且已发布的分类</span>"}</div>
          <p class="tt-muted">正式快照共 ${num(total)} 个可用类，页面只列最多 ${num(caps.initial)} 项。规划首轮最多提供 ${num(caps.initial)} 个目录项；首轮可请求一次补目录，合计最多 ${num(caps.max)} 项。实际提供、选择与是否采用以试算结果为准。</p></details>
        <p class="tt-muted">${mode==="as_of"?"只有分类版本与辅助开关按截止时点回看；普通知识、来源和回答仍取当前库，可能含提问后内容，不是完整历史知识快照。":"正式分类与知识都取当前状态，可能含提问后才出现的分类、样例与资料，不代表当时可知。"}试算按用量计费，本机只记调用用量与状态，不保存问题或回答副本；不联网搜索、不发送群消息。</p>
        ${check.ready?agree(check.model,true):'<p class="notice">本次启动没有配置试验模型，暂时不能运行。</p>'}
        `,button("back","另选方式")+(check.ready?'<button type="button" class="btn-primary" data-tt="run" disabled>开始试算</button>':close));
      find("back").onclick=()=>pickModes();
      if(check.ready){
        const box=ui.body.querySelector(".tt-agree input");
        const runBtn=find("run");
        box.onchange=()=>{runBtn.disabled=!box.checked;};
        runBtn.onclick=()=>{
          if(!box.checked||item.tt?.wait||!current()||!ui.element.open)return;
          runBtn.disabled=true;
          compare(undefined,check.ticket,mode);
        };
      }
    }

    function waiting(mode="draft"){
      return start("正在对照回答",question(item)+`<p class="tt-info">${icon("lab")} ${esc(modes[mode].label)} · 正在规划、检索并试算回复…</p>
        <p>本次不会向群里发言。可以收起后在本题重新打开。换题、换群或刷新会失去本次结果，已经提交的调用仍会执行。</p>`,
        '<button class="btn" type="button" data-close>收起</button>');
    }
    async function compare(run,ticket,mode="draft"){
      const job=item.tt={run:mode==="draft"?run:undefined,mode,wait:true};
      badge();job.panel=waiting(mode);
      try{
        job.result=await api("topic-compare",{...params(run,mode),ticket,confirm:true});
      }catch(e){job.error=e.message;}
      job.wait=false;
      if(!current())return;
      badge();
      if(ui.element.open&&job.panel===serial){
        if(job.result){(job.result.mode||job.mode)==="draft"?render(job):renderFormal(job);}
        else fail(job.error,job.mode);
      }
    }
    function render(job) {
      const {arms,requests,directions,unavailable,knowledge}=job.result;
      const selected=Object.keys(arms);
      const panels=selected.map(k=>{
        const a=arms[k];
        const text=a.reused?`<p class="tt-reused">与「${names[a.reused]}」输入相同，沿用该回答。</p>`:`<div class="tt-answer">${esc(a.answer)}</div>`;
        return `<article><h3>${names[k]}</h3><small>${explain[k]}</small>${text}
          <div class="tt-stats"><span>群内查询 ${num(a.local)}</span><span>入选 ${num(a.assets)} 段</span>
            ${k==="base"?"":`<span>新增 ${num(a.added.length)} · 移出 ${num(a.lost.length)}</span>`}
          </div>
          ${a.web?'<small class="tt-caution">规划建议搜索，试验未联网</small>':""}
        </article>`;
      }).join("");
      const c=arms.supplement;
      const status=unavailable?"补查未能核对。"+unavailable:
        !directions.length?"这次规划没有要求按主题补查。":
        !c.extra&&!c.reranked?"已按主题核对，没有带来新片段或改变原候选的排序。":
        `主题内新增 ${num(c.extra)} 段候选，原候选中 ${num(c.reranked)} 段重新排序。最终新入选 ${num(c.used)} 段补查材料。`;
      const count=requests.reduce((n,r)=>n+(r.tokens||0),0);
      const foot=`<small>实际 ${requests.length} 次调用 · ${requests.some(t=>t.tokens==null)?"部分用量未返回":num(count)+" token"} · 上限 ${num(job.result.max_calls||5)} 次</small>`+button("materials","核对材料")+back+close;
      start("对照回答",question(item)+`
        ${knowledgeBox(knowledge)}
        <p class="tt-muted">同一份连续前文 · ${num(arms.base.timeline)} 条。当前草案实验：分类来自未发布的管家草稿，知识取当前库，不代表当时可知。未发送群消息、未联网搜索。第一次和第二次分别规划，只有后两组共用同一份规划。</p>
        <div class="tt-answers">${panels}</div>
        <div class="tt-explanation"><b>${esc(status)}</b>
          ${directions.map(d=>`<p>${esc(d.name)}　·　${esc(d.query)}</p>`).join("")}</div>
        <h3 tabindex="-1" id="tt-heading">核对入选材料</h3>
        <div class="tt-switch" role="group" aria-label="材料所属回答">${selected.map(k=>`<button type="button" data-arm="${k}">${names[k]}</button>`).join("")}</div>
        <div id="tt-evidence"></div>
        <details class="tt-more"><summary>实际调用与用量</summary>${requests.map(r=>`<p>${names[r.mode]} · ${r.stage==="plan"?"规划":"主回复"}　${num(r.tokens)} token</p>`).join("")}</details>
        <p class="tt-muted">结果仅在当前题目停留期间可用。无论哪组写得更长，都请对照原文判断是否切题、有没有张冠李戴。</p>
      `,foot,true);
      find("back").onclick=()=>choose("",job.run);
      find("materials").onclick=()=>{
        const target=ui.body.querySelector("#tt-heading");
        target.scrollIntoView({block:"start"});
        target.focus({preventScroll:true});
      };
      function evidence(k) {
        const arm=arms[k], prev=k==="catalog"?arms.base:arms.catalog;
        const row=(r,badgeText)=>`<details class="tt-card"><summary>${badgeText?`<em>${badgeText}</em>`:""}${esc(r.title)}<small>材料 ${num(r.no)}${r.via_topic?" · 经主题补查":""}</small></summary>
            <div>${esc(r.text)}</div>${r.object?`<a class="link" href="/wiki/${Number(r.object)}" target="_blank" rel="noopener">核对原条目 ${icon("arrow")}</a>`:""}</details>`;
        const gone=prev.evidence.filter(r=>arm.lost.includes(r.no));
        const kept=arm.evidence.filter(r=>!arm.added.includes(r.no));
        const entered=arm.evidence.filter(r=>arm.added.includes(r.no));
        const list=gone.map(r=>row(r,"移出")).join("");
        ui.body.querySelector("#tt-evidence").innerHTML=`
          <p class="tt-muted">${k==="base"?"普通规划":k==="catalog"?"与原检索比较":"与只参考目录比较"}。${arm.queries.length?"实际群内查询如下。":"没有群内查询。"}</p>
          ${arm.queries.map(q=>`<p class="tt-query">${esc(q)}</p>`).join("")}
          ${entered.map(r=>row(r,"新增")).join("")}${list}
          ${kept.length?`<details class="tt-more" ${!entered.length&&!gone.length?"open":""}><summary>${k==="base"?"全部入选":"两边都入选"} · ${num(kept.length)} 段</summary>${kept.map(r=>row(r,"")).join("")}</details>`:""}
          ${!arm.evidence.length?"<p>这组没有额外入选的知识或旧消息。</p>":""}`;
        for(const b of ui.body.querySelectorAll("[data-arm]"))b.setAttribute("aria-pressed",String(b.dataset.arm===k));
      }
      ui.body.querySelectorAll("[data-arm]").forEach(b=>b.onclick=()=>evidence(b.dataset.arm));
      evidence(c?"supplement":"catalog");
    }

    function formalEvidence(r){
      if(!r.evidence.length)return "<p>这轮没有入选的知识或旧消息。</p>";
      return r.evidence.map(e=>{
        const badge=e.classification_only?"分类辅助":e.via_classification?"普通与分类同源":"";
        const note=e.classification_only?" · 仅分类辅助":e.via_classification?" · 含分类辅助":"";
        return `<details class="tt-card"><summary>${badge?`<em>${badge}</em>`:""}${esc(e.title)}<small>材料 ${num(e.no)}${note}</small></summary>
          <div>${esc(e.text)}</div>${e.object?`<a class="link" href="/wiki/${Number(e.object)}" target="_blank" rel="noopener">核对原条目 ${icon("arrow")}</a>`:""}</details>`;
      }).join("");
    }
    function renderFormal(job){
      const r=job.result,k=r.knowledge||{},c=r.classification||{},mode=r.mode||job.mode;
      const offered=c.offered||[],selected=c.selected||[];
      const nameOf=x=>`${esc(x.name||("类 "+x.class_id))} · v${num(x.version)}`;
      let status;
      if(c.withdrawn)status="分类辅助在发出前已撤回："+(c.withdraw_reason||"快照或材料失效")+"；只保留普通材料，未把分类材料当作依据。";
      else if(!offered.length)status=mode==="as_of"?"该截止时点没有提供给规划的已发布分类，本轮没有分类辅助。":"当前没有提供给规划的已发布分类，本轮没有分类辅助。";
      else if(!c.aux_used)status="规划看到了正式分类目录；本轮没有新增采用的分类补查材料。";
      else status=`规划选择了 ${num(selected.length)} 项分类，分类辅助新增 ${num(c.aux_added||0)} 条候选；是否入选见下方材料。`;
      const classLines=offered.length?`<p>提供规划：${offered.map(nameOf).join("、")}</p>`:"";
      const selectedLines=selected.length?`<p>规划选择：${selected.map(s=>{const o=offered.find(x=>x.class_id===s.class_id&&x.version===s.version);return esc(o?o.name:("类 "+s.class_id))+" · v"+num(s.version);}).join("、")}</p>`:"";
      const invalid=(c.invalid_refs||[]).length?`<p class="tt-caution">规划中未采纳的分类引用 ${num(c.invalid_refs.length)} 项（不在本轮展示目录、版本不符或未发布）。</p>`:"";
      const codeNames={version_mismatch:"版本不符",invalid_class_ref:"非本轮快照类",class_not_offered:"未展示给规划"};
      const invalidDetail=(c.invalid_refs||[]).map(x=>`类 ${esc(String(x.class_id))} · v${esc(String(x.version))}（${esc(codeNames[x.reason]||x.reason||"未采纳")}）`).join("、");
      const diagnostics=(c.reasons||[]).filter(x=>x&&x!=="no_class_entries").length?`<details class="tt-more"><summary>分类诊断</summary><p>${esc((c.reasons||[]).join("、"))}</p></details>`:"";
      const stats=`<span>群内查询 ${num(r.local)}</span><span>入选 ${num(r.evidence.length)} 段</span><span>分类辅助 ${c.aux_used?"已采用":"未新增"}</span>${r.web?'<span class="tt-caution">规划建议搜索，试算未联网</span>':""}`;
      const count=r.requests.reduce((n,x)=>n+(x.tokens||0),0);
      const foot=`<small>实际 ${num(r.calls??r.requests.length)} 次调用 · ${r.requests.some(t=>t.tokens==null)?"部分用量未返回":num(count)+" token"} · 上限 ${num(r.max_calls)} 次</small>`+button("materials","核对材料")+button("back","另选方式")+close;
      const heading=mode==="as_of"?"历史正式分类试算回答":"当前知识试算回答";
      start(heading,question(item)+knowledgeBox(k)+`
        <p class="tt-muted">同一份连续前文 · ${num(r.timeline)} 条。${mode==="as_of"?"仅分类按服务端原消息时间回看；普通知识仍取当前库，可能含提问后内容。":"正式分类与知识均取当前状态，可能含提问后内容。"}未发送群消息、未联网搜索。</p>
        <div class="tt-answers"><article><h3>${esc(k.label||modes[mode].label)}</h3><small>${mode==="as_of"?"当时已发布的分类 · 当前普通知识":"当前正式分类 · 当前知识"}</small>
          <div class="tt-answer">${esc(r.answer||"")}</div><div class="tt-stats">${stats}</div></article></div>
        <div class="tt-explanation"><b>${esc(status)}</b>${classLines}${selectedLines}${invalid}${invalidDetail?`<p class="tt-muted">未采纳：${invalidDetail}</p>`:""}${diagnostics}
          ${(r.queries||[]).map(q=>`<p class="tt-query">${esc(q)}</p>`).join("")}</div>
        <h3 tabindex="-1" id="tt-heading">核对入选材料</h3>
        <div id="tt-evidence">${formalEvidence(r)}</div>
        <details class="tt-more"><summary>实际调用与用量</summary>${r.requests.map(x=>`<p>${x.stage==="plan"?"规划":"主回复"}　${x.tokens==null?"用量未返回":num(x.tokens)+" token"}</p>`).join("")}</details>
        <p class="tt-muted">结果仅在当前题目停留期间可用。${mode==="as_of"?"只按截止时点回看正式分类后现在生成，不是历史回复记录，也不能据此宣称整体当时可知；普通知识仍来自当前库。":"这是用当前正式分类与当前知识回答旧问题，不代表当时可知，也不等于当时实际回复。"}</p>
      `,foot,true);
      find("back").onclick=()=>pickModes();
      find("materials").onclick=()=>{
        const target=ui.body.querySelector("#tt-heading");
        target.scrollIntoView({block:"start"});
        target.focus({preventScroll:true});
      };
    }
    if(item.tt?.wait){item.tt.panel=waiting(item.tt.mode||"draft");return;}
    if(item.tt?.result){const previous=item.tt.result.mode||item.tt.mode||"draft";if(previous==="draft")render(item.tt);else renderFormal(item.tt);return;}
    if(item.tt?.error)return fail(item.tt.error,item.tt.mode||"draft");
    if(preset)return preview(preset);
    pickModes();
  }
  ui.element.addEventListener("close",()=>{if(!ui.element.open)reset();});
  window.StudioTopicTurn={open,reset};
})();
