// 回到真实讨论。后续消息通过单独入口读取，不能成为问题或补查词。
(() => {
  "use strict";
  const {esc, icon, request, num, date} = StudioConsole;
  const reason = {prior:"前文有线索",linked:"已关联原话",overlap:"正文重合",name:"提及名称"};
  const modes = {current:"加上当前知识",past:"只查当时群聊",assisted:"带上文线索",excluded:"排除指定范围"};
  const time = ms => esc(date(ms).slice(5,16));
  const empty = text => `<div class="dh-empty">${esc(text)}</div>`;
  const toggle = (key,label,on) => `<button type="button" data-dh="${key}" aria-pressed="${on}">${label}</button>`;
  const selectable = ref => ref ? `<button class="link dh-here" data-ref="${esc(ref)}">选这句</button>`:"";
  function diffLabel(value) {
    return value ? `<span class="dh-via">${esc(reason[value])}</span>` : "";
  }
  function line(row) {
    const body = row.text.length > 285 ?
      `<details><summary>${esc(row.text.slice(0,90))}…  展开</summary><div>${esc(row.text)}</div></details>` :
      `<div>${esc(row.text)}</div>`;
    return `<div class="dh-row${row.self?" dh-self":""}${row.quoted?" dh-quote":""}">
      <header><b>${esc(row.sender)}</b>${row.self?"<small>机器人</small>":""}
      ${row.quoted?`<small>${row.outside?"窗口外引用":"原话引用"}</small>`:""}
      <time>${time(row.at)}</time>${selectable(row.ref)}</header>${body}</div>`;
  }
  function open(root,room,initial,preset="") {
    const batch=/^gov_[a-f0-9]{32}$/.test(preset)?preset:"";
    const scope={account:room.account,room:room.room};
    const api=(action,params={})=>request("/api/discussions/"+action,{...scope,...params});
    const el=s=>root.querySelector(s);
    let words=[],wordsOpen=false;
    let current, items=[], runs=[], basket, mode="current", scene="earlier", later, windowSize=100;
    let target=null, q="", actor="", chosenDay="", via="all", page=1;
    let listSeq=0, focusSeq=0, topicSeq=0, previousRun=null;
    const valid=(seq,n)=>root.isConnected && seq===n;
    root.innerHTML=`
      <header class="dh-path"><a href="#lab" class="link">${icon("back")}返回试查</a>
        <span>查看和本地试查不调用模型。${window.StudioTopicTurn?"回答对照需另行确认，始终不发群消息。":""}</span><button class="link" data-dh="cases">本群复测题 ${icon("arrow")}</button>
      </header>
      ${batch?`<div class="tt-info">${icon("lab")} 已指定分类草稿 ${esc(batch.slice(4,12))}。选一句群友原话，点“对照回答”核对范围。</div>`:""}
      <div class="dh-grid">
        <section class="panel dh-list" aria-label="从群聊找原题">
          <div class="dh-title"><h2>找一段讨论</h2><button class="link" data-dh="reset">重置</button></div>
          <details class="dh-topics">
            <summary>按知识找讨论</summary>
            <form id="dh-topic-form" autocomplete="off">
              <input type="search" placeholder="知识名称或别名" aria-label="知识名称或别名" maxlength="100">
              <button class="btn">查找</button>
            </form>
            <div id="dh-inventory"></div><div id="dh-topics"></div>
          </details>
          <div id="dh-focus"></div>
          <form id="dh-search" autocomplete="off">
            <div class="dh-search-line"><input type="search" placeholder="搜原话或前文关键词" aria-label="群聊关键词" maxlength="100" name="words">
              <button class="btn-primary">搜索</button></div>
            <div class="dh-search-line">
              <input type="search" name="speaker" placeholder="发言昵称" aria-label="发言昵称" maxlength="80">
              <input type="date" name="on" aria-label="讨论日期">
            </div>
          </form>
          <div id="dh-results" aria-live="polite"></div>
        </section>
        <div class="dh-body">
          <div id="dh-message" class="notice" role="alert" hidden></div>
          <section class="panel dh-panel" id="dh-main"></section>
        </div>
      </div>`;
    const form=el("#dh-search"), topics=el(".dh-topics"), main=el("#dh-main");
    function notify(text="") {
      el("#dh-message").textContent=text;
      el("#dh-message").hidden=!text;
    }
    function idle() {
      current=basket=later=null;
      main.innerHTML=`<div class="dh-intro">
        ${icon("records")}<h2>选一句群里的原话</h2>
        <p>“那后来呢”也能当题。找到书名、某次争论或某位群友的发言，再到前后对话里选真正要检验的一句。</p>
        <ol><li>按原顺序回看提问前 100 到 200 条发言</li>
          <li>比较只查原话和加入当前知识的结果</li>
          <li>单独查看后来的追问、更正或回应</li></ol></div>`;
    }

    async function alignment() {
      if(!target?.ordered)return;
      const seq=++focusSeq, chosen=target;
      runs=[];current=basket=later=previousRun=null;
      notify();highlight();
      main.innerHTML=empty("对齐按顺序发布的长帖和当前目录…");
      try {
        const data=await api("series",{target:chosen.id});
        if(!valid(seq,focusSeq)||chosen!==target)return;
        runs=data.runs;
        const title=`<div class="dh-title"><h2>对齐原帖和目录</h2><button class="link" data-dh="prior">找没点名的接话</button></div>
          <p class="dh-note">${esc(chosen.name)} · 同一账户连续发送的编号长文。对齐结果只用于核对，发帖人不一定是作者。</p>`;
        if(!runs.length) {
          main.innerHTML=title+empty("还没找到能用多条原文核对的有序长帖。可以从名称或已关联原话找线索。");return;
        }
        main.innerHTML=`${title}<div class="dh-runs">${runs.map((run,i)=>{
          const counts=new Map();
          for(const row of run.rows)counts.set(row.label,(counts.get(row.label)||0)+1);
          const gaps=run.rows.filter(r=>r.eligible);
          return `<section class="dh-run"><header><h3>${esc(date(run.begin).slice(0,16))} 起</h3><small>${num(run.count)} 条</small></header>
            <div class="dh-counts">${[...counts].map(([label,n])=>`<span>${esc(label)} <b>${num(n)}</b></span>`).join("")}</div>
            ${run.count>run.rows.length?`<p class="dh-note">只展示和统计前 ${run.rows.length} 条。</p>`:""}
            ${gaps.map(g=>`<div class="dh-gap">
              <div class="dh-title"><b>目录没有序号 ${num(g.order)}</b><span>原帖 ${num(g.size)} 字</span></div>
              <p>左右两条与现有材料相符。可把整条原文临时放进副本，试查能否找回，并检查会不会干扰相邻条目。</p>
              <div class="dh-row-actions"><button class="btn-primary" data-pilot="${i}" data-no="${g.order}">在副本试补</button><button class="btn" data-review-gap="${i}" data-no="${g.order}">管家核对缺项</button><button class="link" data-ref="${esc(g.ref)}">看原帖</button></div>
              <div class="dh-check" aria-live="polite"></div></div>`).join("")}
            <div class="dh-live-check">
              <div class="dh-title"><h3>发完这批原帖后，群友怎么说？</h3></div>
              <p>默认抽看同一发帖人之后 20 分钟内的发言，一次最多 24 条。也可以从左侧或后文另选任意一条更晚的群友发言，比较整理前后选中了哪些原文。</p>
              <div class="dh-row-actions">
              <label>前文 <select aria-label="这批发言的前文条数">${[100,150,200].map(n=>`<option value="${n}" ${n===windowSize?"selected":""}>${n} 条</option>`).join("")}</select></label>
              <button class="btn" data-rerun-series="${i}">用群友原话复测</button></div>
              <div class="dh-ser-results" aria-live="polite"></div>
            </div>
            <details class="dh-bin" ${i===0?"open":""}>
              <summary>逐项核对原帖</summary>
              <div class="dh-bin-list">${run.rows.map(r=>`<div class="dh-bin-row">
                <span><b>${num(r.order)}</b>${esc(r.label)}${r.repeated?" · 重复 "+num(r.repeated)+" 字":""}
                  <small>原帖 ${num(r.size)} 字${r.object?" · 当前 "+num(r.stored_size)+" 字":""}</small></span>
                <div>${r.object?`<a href="/wiki/${Number(r.object)}" target="_blank" rel="noopener">资料</a>`:""}
                <button class="link" data-ref="${esc(r.ref)}">原帖</button></div>
              </div>`).join("")}</div>
            </details></section>`;
        }).join("")}</div>
        <p class="dh-note">重复字数取自忽略排版空白和全半角后的整段比较。不同版本需逐条核对。不会改动目录、创建提案或自动批准。${data.total>runs.length?"只展示依据最多的前十批。":""}</p>`;
        if(matchMedia("(max-width:900px)").matches)main.scrollIntoView({block:"start"});
      } catch(e) { if(valid(seq,focusSeq)){idle();notify(e.message);} }
    }
    async function checkSeries(button) {
      const seq=focusSeq, chosen=target,run=runs[+button.dataset.rerunSeries];
      const box=button.closest(".dh-live-check"),select=box.querySelector("select"),area=box.querySelector(".dh-ser-results");
      const recent=Number(select.value);
      const states=[["base","当前知识"],["gap","仅试补"],["clean","再去重"]];
      if(!run||!chosen)return;
      select.disabled=button.disabled=true;
      area.innerHTML=empty("正在内存中重放，结束后自动释放副本…");
      try {
        const data=await api("replay-series",{target:chosen.id,version:run.version,recent});
        if(!valid(seq,focusSeq)||chosen!==target)return;
        const change=k=>data.rows.filter(r=>r[k].changed).length;
        const full=data.rows.filter(r=>r.inside===data.posts).length;
        const maximum=Math.max(...data.rows.map(r=>r.chars));
        area.innerHTML=`<div class="dh-series-summary">
          <b>${data.rows.length} 条实际发言 · 每次回看 ${recent} 条</b>
          <p>${full} 条发言的前文包含全部 ${data.posts} 条原帖。最长前文 ${num(maximum)} 字。</p>
          <p>试补 ${data.missing} 项后，${change("gap")} 条发言的选材有变。再用整条原帖替换 ${data.cleaned} 项重复正文，另有 ${change("clean")} 条的选材与上一步不同。</p>
          <small>只比较实际入选资料，不给回答打分。下方序号只列本组的额外原文，不含前文中已有的长帖。当前知识可能晚于提问。</small>
          </div>
          <div class="dh-series-items">${data.rows.map((r,i)=>`
            <details class="dh-natural"><summary>
              <span><small>${i+1}　${time(r.post.at)} · 前文有 ${r.inside} 条原帖</small>
              <b>${esc(r.post.text)}</b></span>${r.clean.changed||r.gap.changed?'<span class="dh-via">选材变化</span>':""}</summary>
              <div class="dh-methods">${states.map(([key,title])=>`<div><b>${title}</b>
                <span>${r[key].orders.length?"序号 "+r[key].orders.join("、"):"未另选本组原文"}</span>
                <small>共选入 ${r[key].selected} 项${r[key].changed?" · 有变动":""}</small></div>`).join("")}</div>
              <button class="link" data-ref="${esc(r.post.ref)}" data-size="${recent}">查看当时对话 ${icon("arrow")}</button>
            </details>`).join("")}</div>`;
      } catch(e) {if(valid(seq,focusSeq))area.textContent=e.message;}
      finally {if(button.isConnected)select.disabled=button.disabled=false;}
    }
    async function reviewGap(button) {
      const seq=focusSeq, chosen=target, run=runs[Number(button.dataset.reviewGap)];
      if(!chosen||!run)return;
      const dialog=document.createElement("dialog");
      dialog.className="dh-inspect-gap";
      dialog.setAttribute("aria-label","由管家核对缺项");
      dialog.innerHTML='<h2>核对目录缺项</h2><p>正在核对原帖与相邻资料…</p><button type="button" class="btn">取消</button>';
      dialog.querySelector("button").onclick=()=>dialog.close();
      dialog.onclose=()=>dialog.remove();
      root.append(dialog);
      dialog.showModal();
      try {
        const {models}=await request("/api/govern/options",{});
        if(!dialog.open||!valid(seq,focusSeq))return;
        const model=models.find(m=>m.id==="cn:deepseek-v4.1-flash");
        if(!model)throw Error("本次启动未配置本机网关。可先选择「在副本试补」做本地试查。");
        const args={...scope,mode:"range",model:model.id,sequence:{work:chosen.id,order:Number(button.dataset.no),version:run.version}};
        const pre=await request("/api/govern/preview",args);
        if(!dialog.open||!valid(seq,focusSeq)||chosen!==target)return;
        dialog.innerHTML=`<h2>核对目录序号 ${num(args.sequence.order)}</h2>
          <p><b>${esc(pre.sequence.collection)}</b> · 最多 ${num(pre.budget.calls)} 次模型调用</p>
          <p>管家检查原文衔接，选择问法在副本中试查。仅当证据支持时生成一份工作草稿。</p>
          ${pre.sequence.posts.map((p,i)=>`<details><summary>序号 ${num(p.order)} · ${i===1?"候选原文":"相邻背景"} · ${num(Array.from(p.text).length)} 字</summary>
            <div>${esc(p.text)}</div></details>`).join("")}
          <p>${esc(pre.warnings.join(" "))}</p>
          <label><input type="checkbox">同意本次通过本机反代交给 ${esc(model.label)} 核对，记录保存在本机</label>
          <p role="alert" hidden></p>
          <footer><button class="btn" type="button">取消</button><button class="btn-primary" type="button" disabled>开始核对</button></footer>`;
        const [cancel,start]=dialog.querySelectorAll("button"),consent=dialog.querySelector("input");
        cancel.onclick=()=>dialog.close();
        consent.onchange=()=>{start.disabled=!consent.checked;};
        start.onclick=async()=>{
          if(!consent.checked||start.disabled||!valid(seq,focusSeq)||chosen!==target)return;
          consent.disabled=start.disabled=cancel.disabled=true;
          dialog.oncancel=e=>e.preventDefault();
          try {
            const job=await request("/api/govern/start",{...args,consent:true,token:pre.token});
            if (dialog.open && valid(seq,focusSeq)) location.assign("/govern?"+new URLSearchParams({...scope,run:job.id}));
          } catch(err) {
            dialog.oncancel=null;
            const problem=dialog.querySelector("[role=alert]");
            problem.hidden=cancel.disabled=false;
            problem.textContent=err.message;
          }
        };
      } catch(err) {
        if(dialog.open)dialog.querySelector("p").textContent=err.message;
      }
    }

    async function pilot(button) {
      const seq=focusSeq, chosen=target, run=runs[+button.dataset.pilot];
      if(!chosen||!run)return;
      const result=button.closest(".dh-gap").querySelector(".dh-check");
      button.disabled=true;
      result.textContent="正在核对原文、目录和两侧条目…";
      try {
        const trial=await api("test-order",{target:chosen.id,number:+button.dataset.no,version:run.version});
        if(!valid(seq,focusSeq)||chosen!==target)return;
        const expected=trial.tests.filter(t=>t.positive),other=trial.tests.filter(t=>!t.positive);
        const score=(rows,key)=>rows.filter(t=>t[key]).length+" / "+rows.length;
        result.innerHTML=`<strong>仅在副本中试查完毕</strong>
          <p>用本条原文定位，入选从 ${score(expected,"before")} 变为 ${score(expected,"after")}。用相邻两条反查，误入 ${score(other,"after")}。</p>
          <small>检查的是能否找到该条原文，不计作真实群友问答成绩。副本已释放。</small>`;
      } catch(e) { if(valid(seq,focusSeq))result.textContent=e.message; }
      finally {if(button.isConnected)button.disabled=false;}
    }

    function selection() {
      el("#dh-focus").innerHTML=target?`<div class="dh-chip"><b>${esc(target.name)}</b><button class="link" data-dh="clear">取消限定</button></div>
        <label class="dh-match">查找依据<select aria-label="查找依据">
          ${Object.entries({all:"全部线索",...reason}).map(([id,t])=>`<option value="${id}" ${id===via?"selected":""}>${t}</option>`).join("")}</select></label>
        ${target.ordered?' <button class="btn dh-align" data-dh="align">对齐编号原帖与目录</button>':""}
        <a class="link dh-govern" href="/govern?account=${scope.account}&amp;room=${scope.room}&amp;object=${target.id}" target="_blank" rel="noopener">在知识管家里核对 ${icon("arrow")}</a>
        <p class="dh-note">${via==="prior"?"前 100 条中出现过相关线索，仅供找接话。机器人提过或间隔较久，都可能已换话题。":"名称、正文重合仅供定位，不代表作者或已确认的来源。"}</p>`:"";
    }
    async function catalogue(value) {
      const seq=++topicSeq;
      el("#dh-topics").innerHTML=empty("读取可见知识…");
      try {
        const info=await api("catalogue",{query:value});
        if(!valid(seq,topicSeq))return;
        items=info.items;
        const inv=info.inventory;
        el("#dh-inventory").innerHTML=`<p class="dh-note">本群 ${num(inv.total)} 条知识 · ${num(inv.directly_linked)} 条已关联原话。${inv.same_fields?"有 "+num(inv.same_fields)+" 组字段重复待核对。":""}
          ${info.total>items.length?"仅显示前 "+items.length+" 项，可按名称查找。":""}</p>`;
        el("#dh-topics").innerHTML=items.map((v,i)=>`<button class="dh-hit" data-target="${i}"><b>${esc(v.name)}</b>
          <small>${esc(v.kind)} · ${num(v.chars)} 字${v.linked?" · 已有关联":""}</small></button>`).join("")||empty("没有相符的知识。");
      } catch(e) { if(valid(seq,topicSeq))el("#dh-topics").innerHTML=empty(e.message); }
    }
    function lead(r) {
      const v=r.lead;
      if(!v)return "";
      const gap=v.elapsed>=3600000?`间隔 ${Math.floor(v.elapsed/3600000)} 小时`:v.elapsed>=60000?`间隔 ${Math.floor(v.elapsed/60000)} 分钟`:"不足一分钟";
      return `<small>${v.bot?"机器人":"群友"} · 往前 ${v.distance} 条 · ${gap}</small>`;
    }
    function highlight() {
      root.querySelectorAll("[data-found]").forEach(b=>b.setAttribute("aria-pressed",String(current?.question.ref===b.dataset.found)));
    }
    async function find() {
      const seq=++listSeq, container=el("#dh-results");
      container.innerHTML=empty(target?"核对本群原话和知识片段…":"查找中…");
      try {
        const data=await api("find",{page,query:q,sender:actor,day:chosenDay,match:via,target:target?.id??null});
        if(!valid(seq,listSeq))return;
        container.innerHTML=`<div class="dh-pager"><small>第 ${num(page)} 页 · 由近到远</small>
          <button class="link" data-dh="prev" ${page===1?"disabled":""}>上一页</button>
          <button class="link" data-dh="next" ${data.more?"":"disabled"}>下一页</button></div>
          <div class="dh-hits">${data.rows.map(r=>`<button class="dh-hit" data-found="${esc(r.ref)}">
            <span><b>${esc(r.sender)}</b><time>${time(r.at)}</time></span>
            <span>${diffLabel(r.via)}${esc(r.text)}</span>${lead(r)}</button>`).join("")||empty("没有找到群友发言。可以换个关键词或清除筛选。")}</div>`;
        highlight();
      } catch(e) { if(valid(seq,listSeq))container.innerHTML=empty(e.message); }
    }

    function drawWindows() {
      const area=el("#dh-windows");
      if(!area||!current)return;
      const data=current.coverage;
      if(!data) {
        area.innerHTML=`<button class="link" data-dh="windows" ${current.loading?"disabled":""}>${current.loading?"正在核对前文…":"对照规划范围"}</button>
          <small>按当前规划设置模拟，不调用模型</small>`;
        return;
      }
      const listed=new Set(data.included), posts=data.numbered_posts;
      const missing=current.rows.length-listed.size;
      const marks=current.rows.map((_,i)=>listed.has(i));
      const changes=marks.flatMap((v,i)=>i&&v!==marks[i-1]?[i]:[]);
      const notes=["按当前首选配置模拟，未调用模型。只比较原话位置，不含目录和粗查节选。"];
      if(current.rows.some(r=>r.outside))notes.push("包含窗口外的直接引用。");
      if(data.extra)notes.push(`规划另有 ${num(data.extra)} 条在本页前文之外。`);
      if(!data.model_configured)notes.push("缺少可用的模型配置，无法核对实际容量。");
      if(data.overflow)notes.push("当前输入超过规划容量，不能按此结果直接请求。");
      if(data.coarse_limited)notes.push("粗查没有完整执行。");
      area.innerHTML=`<div class="dh-window-key">
          <span><i></i>规划也包含 ${num(listed.size)} 条</span>
          <span><i></i>未进规划原话 ${num(missing)} 条</span>
          ${changes.length?'<button class="link" data-dh="boundary">定位交界</button>':""}
          <button class="link" data-dh="hide-windows">收起对照</button>
        </div>
        <div class="dh-window-bar" aria-hidden="true">${marks.map(mark=>`<i class="${mark?"shared":""}"></i>`).join("")}</div>
        ${posts?`<div class="dh-window-posts">连续编号长帖 <b>${num(posts.reply)}</b> 条，规划原话包含 <b>${num(posts.planner)}</b> 条。${posts.hinted?"已附范围提示。":"余量不足，未附范围提示。"}</div>`:""}
        <small>${esc(notes.join(""))}规划另含 ${num(data.clues)} 条粗查线索。</small>`;
      const rows=el(".dh-thread").querySelectorAll(".dh-row");
      rows.forEach((node,i)=>{
        node.classList.add(marks[i]?"dh-shared":"dh-unshared");
        const tag=document.createElement("small");
        tag.className="dh-stage";
        tag.textContent=marks[i]?"规划也包含":"未进规划原话";
        node.querySelector("header b").after(tag);
      });
      const jump=el('[data-dh="boundary"]');
      if(jump) {
        let change=changes.length;
        jump.onclick=()=>{
          change=(change+changes.length-1)%changes.length;
          const row=rows[changes[change]],box=el(".dh-thread");
          box.scrollTop+=row.getBoundingClientRect().top-box.getBoundingClientRect().top-box.clientHeight/3;
        };
      }
    }

    async function windows() {
      const item=current;
      if(!item||item.loading||item.blocked)return;
      item.loading=true;notify();drawWindows();
      try {
        const data=await api("windows",{ref:item.question.ref,recent:item.recent,window:item.window});
        if(!root.isConnected||current!==item)return;
        item.coverage=data;
        updateChecks();
      } catch(e) {if(root.isConnected&&current===item)notify(e.message);}
      finally {
        item.loading=false;
        if(root.isConnected&&current===item)drawWindows();
      }
    }

    function updateChecks() {
      const facts=el(".dh-facts");
      if(!facts)return;
      const value=el("#dh-facts input").value;
      facts.outerHTML=checkWords();
      const next=el(".dh-facts");
      next.ontoggle=()=>{if(next.isConnected)wordsOpen=next.open;};
      el("#dh-facts input").value=value;
    }

    function checkWords() {
      const cut=current.rows.some(r=>r.text.length>=10000)||later?.some(r=>r.text.length>=10000);
      let reply=[];
      if(later)for(const r of later) {
        if(!r.self)break;
        reply.push(r);
      }
      function cell(lines,term,unknown) {
        if(!lines)return `<small>${unknown}</small>`;
        const hits=lines.filter(r=>r.text.includes(term));
        if(!hits.length)return `<span>未见</span>`;
        return `<details><summary>${hits.length} 条提到</summary>${hits.map(r=>{
          const pos=r.text.indexOf(term);
          return `<p><small>${esc(r.label)}</small>${pos>32?"…":""}${esc(r.text.slice(Math.max(0,pos-32),pos))}<mark>${esc(term)}</mark>${esc(r.text.slice(pos+term.length,pos+term.length+38))}${pos+term.length+38<r.text.length?"…":""}</p>`;
        }).join("")}</details>`;
      }
      const texts=rows=>rows.map(r=>({label:(r.self?"机器人":r.sender)+" · "+date(r.at).slice(5,16),text:r.text}));
      const before=texts(current.rows);
      const planned=current.coverage?.included.map(i=>before[i]);
      const picked=trial=>trial?.cards.filter(r=>r.status==="已选入").map(r=>({label:r.title,text:r.body}));
      const selected=picked(basket?.current), excluded=picked(basket?.excluded);
      const afterReply=reply.length?texts(reply):null;
      return `<details class="dh-facts" ${wordsOpen?"open":""}>
        <summary>核对回答有没有漏掉线索</summary>
        <form id="dh-facts" autocomplete="off">
          <input name="verify" type="text" value="${esc(words.join("，"))}" maxlength="150" placeholder="名字或原文短语，用逗号分开" aria-label="核对词">
          <button class="btn">核对</button>
        </form>
        <small>只在本页逐字查找，核对词不会加进提问或检索。提到这个词不一定答对，换了说法也可能答对。</small>
        ${words.map(term=>`<div class="dh-fact"><b>${esc(term)}</b>
          <div><span>原序前文</span>${cell(before,term,"")}</div>
          ${planned?`<div><span>其中规划原话</span>${cell(planned,term,"")}</div>`:""}
          <div><span>额外选材</span>${cell(selected,term,"先点本地试查")}</div>
          ${excluded?`<div><span>排除后选材</span>${cell(excluded,term,"")}</div>`:""}
          <div><span>紧随的机器人发言</span>${cell(afterReply,term,later?"未见紧随发言":"先打开后续讨论")}</div>
        </div>`).join("")}
        ${words.length?`<small>额外选材取自“加上当前知识”，不含手工补查。后文只看紧接着的连续机器人发言，遇到群友插话即停。仅供核对，不能确定回复归属。${cut?"有长文仅显示节选，未见不代表完整原文没有。":""}</small>`:""}
      </details>`;
    }

    function compareOne() {
      if (current.blocked||!target?.ordered) return "";
      const past=runs.map((r,index)=>({...r,index})).filter(r=>r.end<current.question.at);
      if(!past.length)return "";
      const chooser=past.length>1?`<label>原帖批次 <select>${past.map(r=>`<option value="${r.index}">${esc(date(r.begin))}</option>`).join("")}</select></label>`:"";
      return `<details class="dh-one"><summary>整理后，这句会查到什么？</summary>
        <p class="dh-note">以提问前的原帖在副本中试补和去重。只比较这一句，不要把今天的资料当成当时已经有的内容。</p>
        <div class="dh-row-actions">${chooser}<button class="btn" data-one="${past[0].index}">比较实际入选原文</button></div>
        <div class="dh-single-results" aria-live="polite"></div></details>`;
    }
    async function checkOne(button) {
      const seq=focusSeq, chosen=target, detail=button.closest(".dh-one"),select=detail.querySelector("select");
      const run=runs[+(select?.value??button.dataset.one)],box=detail.querySelector(".dh-single-results");
      if(!chosen||!run||!current)return;
      const requestData={target:chosen.id,version:run.version,ref:current.question.ref,window:current.window,recent:windowSize};
      const list=arr=>`<ol>${arr.map(t=>`<li>${esc(t)}</li>`).join("")}</ol>`;
      // 按出现次数取差集。不同位置同文的两项不能抵消三个副本。
      const difference=(items,against)=>{
        const rest=against.slice();
        return items.filter(t=>{const i=rest.indexOf(t);if(i<0)return true;rest.splice(i,1);return false;});
      };
      function compare(x,y,label) {
        const a=x.passages,b=y.passages;
        const lost=difference(a,b),added=difference(b,a);
        const both=lost.length+added.length;
        const note=both?`少了 ${lost.length} 段，多了 ${added.length} 段`:y.changed?"顺序或来源有变化":"入选内容相同";
        return `<details class="dh-difference" ${both?"open":""}><summary>${label} · ${note}</summary>
          ${lost.length?"<b>不再入选</b>"+list(lost):""}${added.length?"<b>新增入选</b>"+list(added):""}
          ${both?"":`<p>两侧均选入 ${b.length} 段。组别差异按编排后的实际文字比较。</p>`}</details>`;
      }
      try {
        button.disabled=true;if(select)select.disabled=true;
        box.innerHTML=empty("用这句原话在副本中核对…");
        const data=await api("replay-series",requestData);
        if(!valid(seq,focusSeq)||chosen!==target||!box.isConnected)return;
        const {base,gap,clean}=data.rows[0];
        box.innerHTML=`${compare(base,gap,"试补缺项")}${compare(gap,clean,"再处理重复正文")}
          <details class="dh-difference"><summary>整理后全部额外材料 · ${clean.passages.length} 段</summary>${list(clean.passages)}</details>`;
      } catch(e){if(valid(seq,focusSeq))box.textContent=e.message;}
      finally{button.disabled=false;if(select)select.disabled=false;}
    }
    function setupReplay() {
      const form=el("#dh-replay");
      if(!form)return;
      const omit=current.method==="exclude",input=form.elements.cue;
      form.elements.methodName.value=omit?"exclude":"cue";
      input.value=current.draft||"";input.required=omit;input.maxLength=omit?128:60;
      input.placeholder=omit?"从当前问题摘取作品或领域原名":"从前文摘取 2 到 60 字，如书名";
      el("#dh-replay label span").textContent=omit?"问题中的名称":"上文线索（可选）";
      for(const field of form.elements)field.disabled=Boolean(current.running);
    }

    function show() {
      const r=current.question, actual=current.rows.filter(v=>!v.outside).length;
      main.innerHTML=`
        ${previousRun?`<button class="link dh-return" data-dh="restore">${icon("back")}回到本批对照</button>`:""}
        <div class="dh-question">
          <header><b>${esc(r.sender)}</b><time>${esc(date(r.at))}</time>
            <button class="link" data-dh="save">标记复测</button>
            ${!current.blocked&&window.StudioTopicTurn?`<button type="button" class="dh-answers" data-dh="answers" data-question="${esc(r.ref)}">${current.tt?.wait?"对照进行中":current.tt?.result?"看对照回答":"对照回答"}</button>`:""}</header>
          <div>${esc(r.text)}</div>
        </div>
        ${compareOne()}${checkWords()}
        <div class="dh-controls">
          <div class="layout-switch">${[["earlier","提问前文"],["result","检索对照"],["later","后续讨论"]].map(([id,t])=>toggle(id,t,scene===id)).join("")}</div>
          <label>前文<select id="dh-window">${[100,150,200].map(n=>`<option value="${n}" ${n===windowSize?"selected":""}>${n} 条</option>`).join("")}</select></label>
        </div>
        <div id="dh-pane"></div>
        <div class="dh-replay">
          ${current.blocked?`<p class="notice">原话过长或已脱敏，仅供人工核对。</p>`:`
          <form id="dh-replay" autocomplete="off">
            <label class="dh-choice">对照方式<select name="methodName" aria-label="对照方式">
              <option value="cue">补充线索</option><option value="exclude">排除范围</option></select></label>
            <label><span>上文线索（可选）</span><input name="cue" type="search"></label>
            <button class="btn-primary">${basket?"重新试查":"本地试查"}</button>
          </form>`}
          <small>实际前文 ${num(actual)} 条。${current.same?"另有 "+num(current.same)+" 条同刻消息未纳入。":""}只做本地文字检索，补查和排除都仅用于本次对照。</small>
        </div>`;
      setupReplay();
      const facts=el(".dh-facts");
      facts.ontoggle=()=>{if(facts.isConnected)wordsOpen=facts.open;};
      if(scene==="earlier") {
        el("#dh-pane").innerHTML=`${current.blocked||!current.rows.length?"":'<div id="dh-windows" aria-live="polite"></div>'}<div class="dh-thread" tabindex="0" aria-label="提问前的原序群聊">${current.rows.map(line).join("")||empty("这句之前没有更早的消息。")}<div class="dh-divider">到这里为止</div></div>`;
        drawWindows();
        const box=el(".dh-thread");box.scrollTop=box.scrollHeight;
      } else if(scene==="later") {
        el("#dh-pane").innerHTML=`<p class="dh-hint">后文只用于理解这句在问什么，不会进入检索。可以改选其中一句继续回放。</p>
          <div class="dh-thread" tabindex="0" aria-label="提问之后的讨论">${later?later.map(line).join("")||empty("之后没有更多记录。"):empty("读取后续讨论…")}</div>`;
      } else result();
      highlight();
    }

    function result() {
      const area=el("#dh-pane");
      if(!basket) {
        area.innerHTML=empty("点击下方“本地试查”，用同一句原话比较当时的群聊和今天的资料。");
        return;
      }
      const active=basket[mode], selected=active.cards.filter(c=>c.status==="已选入");
      const label = mode==="past"?"只使用严格早于这句的本群原消息，未检索今天的知识。":
        (mode==="assisted"?"额外查询词为“"+esc(basket.cue)+"”。":
          mode==="excluded"?"排除直接归在“"+esc(basket.exclude)+"”下的知识。仅提到该名称的其他资料仍可入选。":
          basket.excluded?"同一原题，未排除任何范围。":"")+"原话仍截止在提问前。知识使用当前版本，可能包含后来才知道的内容。";
      function card(c) {
        const reader=c.reader&&c.reader.startsWith("/bookshelf/")?`<a href="${esc(c.reader)}" target="_blank" rel="noopener">阅读原段</a>`:"";
        return `<details class="dh-evidence"><summary>${esc(c.title)}<small>${esc(c.kind)} · ${esc(c.status)}</small></summary>
          <p>${esc(c.body)}</p><small>${esc(c.via)}${c.at?" · "+time(c.at):""}</small>
          ${c.object?`<div class="object-links">${reader}<a href="/wiki/${Number(c.object)}">查看知识</a><a href="/lineage/${Number(c.object)}">核对来源</a></div>`:""}</details>`;
      }
      area.innerHTML=`<div class="dh-trials">${Object.keys(modes).filter(k=>basket[k]).map(k=>`<button data-mode="${k}" aria-pressed="${k===mode}">${modes[k]}
        <small>${num(basket[k].selected)} 条入选 · ${num(basket[k].cards.length)} 候选</small></button>`).join("")}</div>
        <p class="dh-hint">${label}${active.revised?` 其中 ${num(active.revised)} 项在提问后修订。`:""}</p>
        <div class="dh-results-body">
          ${active.errors.length?`<p class="notice">${esc(active.errors.join(" "))}</p>`:""}
          ${selected.map(card).join("")||empty("没有另选材料。看看连续群聊里是否已有依据。")}
          ${active.cards.length>selected.length?`<details class="dh-more"><summary>落选或重复 · ${num(active.cards.length-selected.length)} 条</summary>${active.cards.filter(c=>c.status!=="已选入").map(card).join("")}</details>`:""}
          <details class="dh-more"><summary>检查实际编排 · 前文 ${num(active.recent)} 条</summary><pre>${esc(active.context)}</pre></details>
        </div>`;
    }
    async function select(ref) {
      const seq=++focusSeq;
      current=basket=later=null;scene="earlier";notify();highlight();
      main.innerHTML=empty("正在按提问时刻读取前文…");
      try {
        const data=await api("open",{ref,recent:windowSize});
        if(!valid(seq,focusSeq))return;
        current=data;
        show();
        if(matchMedia("(max-width:900px)").matches)main.scrollIntoView({block:"start"});
      } catch(e) { if(valid(seq,focusSeq)){idle();notify(e.message);} }
    }
    async function after() {
      const seq=focusSeq;
      if(later)return;
      try {
        const data=await api("later",{ref:current.question.ref});
        if(!valid(seq,focusSeq))return;
        later=data.rows;
        if(scene==="later")show();
      } catch(e) {if(valid(seq,focusSeq)){scene="earlier";show();notify(e.message);}}
    }
    async function run() {
      if(!current||current.running)return;
      const seq=++focusSeq, item=current;
      const form=el("#dh-replay");
      const method=form.elements.methodName.value, entry=form.elements.cue.value.trim();
      const choice=method==="exclude"?{exclude:entry}:{cue:entry};
      item.running=true;item.draft=entry;
      setupReplay();notify();
      try {
        const data=await api("replay",{ref:current.question.ref,window:current.window,recent:windowSize,...choice});
        if(!valid(seq,focusSeq))return;
        basket=data;mode=data.excluded?"excluded":data.assisted?"assisted":"current";scene="result";show();
        if(matchMedia("(max-width:900px)").matches)main.scrollIntoView({block:"start"});
      } catch(e) {
        if(valid(seq,focusSeq)){basket=null;mode="current";show();notify(e.message);}
      } finally {
        item.running=false;
        if(root.isConnected&&current===item)setupReplay();
      }
    }
    function search(p=1) {
      page=p;q=form.elements.words.value.trim();actor=form.elements.speaker.value.trim();chosenDay=form.elements.on.value;
      find();
    }
    topics.ontoggle=()=>{if(topics.open&&!items.length)catalogue(el("#dh-topic-form input").value);};
    root.onsubmit=e=>{
      e.stopPropagation();e.preventDefault();
      if(e.target===form)search();
      else if(e.target.id==="dh-topic-form")catalogue(el("#dh-topic-form input").value.trim());
      else if(e.target.id==="dh-replay")run();
      else if(e.target.id==="dh-facts") {
        words=[...new Set(e.target.elements.verify.value.split(/[,，、]/).map(t=>t.trim()).filter(Boolean))];
        wordsOpen=true;
        updateChecks();
        el("#dh-facts input").focus({preventScroll:true});
      }
    };
    root.oninput=e=>{
      if(current&&e.target.closest("#dh-replay")&&e.target.name==="cue")current.draft=e.target.value;
    };
    root.onchange=e=>{
      if(current&&e.target.name==="methodName") {
        current.method=e.target.value;current.draft="";
        setupReplay();
        el("#dh-replay input").focus({preventScroll:true});
      }
      if(e.target.closest(".dh-one"))e.target.closest(".dh-one").querySelector(".dh-single-results").replaceChildren();
      if(e.target.closest(".dh-live-check"))e.target.closest(".dh-live-check").querySelector(".dh-ser-results").replaceChildren();
      if(e.target.id==="dh-window"&&current){windowSize=+e.target.value;select(current.question.ref);}
      if(e.target.closest(".dh-match")){via=e.target.value;selection();search();}
    };
    root.onclick=e=>{
      const button=e.target.closest("button");
      if(!button)return;
      e.stopPropagation();
      const d=button.dataset;
      if(d.dh==="restore"&&previousRun) {
        ++focusSeq;notify();current=basket=later=null;
        main.replaceChildren(previousRun);previousRun=null;highlight();return;
      }
      if(d.rerunSeries!=null){checkSeries(button);return;}
      if(d.found||d.ref){
        if(d.size)windowSize=+d.size;
        if(el(".dh-runs")) {
          previousRun=document.createDocumentFragment();
          previousRun.append(...main.childNodes);
          for(const b of previousRun.querySelectorAll("button,select"))b.disabled=false;
        }
        select(d.found||d.ref);return;
      }
      if(d.one!=null){checkOne(button);return;}
      if(d.reviewGap!=null){reviewGap(button);return;}
      if(d.pilot!=null){pilot(button);return;}
      if(d.dh==="align"){alignment();return;}
      if(d.dh==="prior"){via="prior";selection();search();el(".dh-list").scrollIntoView({block:"start"});return;}
      if(d.target!=null) {
        words=[];wordsOpen=false;runs=[];previousRun=null;target=items[+d.target];via="all";topics.open=false;focusSeq++;notify();idle();selection();search();return;
      }
      if(d.mode){mode=d.mode;result();return;}
      if(d.dh==="clear"||d.dh==="reset") {
        words=[];wordsOpen=false;runs=[];target=previousRun=null;via="all";topics.open=false;focusSeq++;idle();
        if(d.dh==="reset"){form.reset();el("#dh-topic-form").reset();items=[];topicSeq++;focusSeq++;idle();notify();}
        selection();search();return;
      }
      if(d.dh==="prev"&&page>1)search(page-1);
      if(d.dh==="next")search(page+1);
      if(d.dh==="cases")StudioCases.list(scope);
      if(!current)return;
      if(d.dh==="save")StudioCases.open(scope,current.question.ref);
      if(d.dh==="answers")StudioTopicTurn.open(root,room,current,api,batch);
      if(d.dh==="windows")windows();
      if(d.dh==="hide-windows") {
        current.coverage=null;
        el(".dh-thread").querySelectorAll(".dh-stage").forEach(t=>t.remove());
        el(".dh-thread").querySelectorAll(".dh-row").forEach(r=>r.classList.remove("dh-shared","dh-unshared"));
        drawWindows();updateChecks();
        el('[data-dh="windows"]').focus({preventScroll:true});
      }
      if(["earlier","later","result"].includes(d.dh)) {
        scene=d.dh;notify();show();if(scene==="later")after();
      }
    };
    idle();
    if(initial&&initial.startsWith("history-"))select(initial);
    if(/^knowledge-[1-9][0-9]*$/.test(initial)) {
      const seq=++topicSeq;
      return api("catalogue",{target:Number(initial.slice(10))}).then(data=>{
        if(!valid(seq,topicSeq))return;
        if(!data.items.length){notify("该条知识不在当前可见范围。");return find();}
        target=data.items[0];selection();find();if(target.ordered)return alignment();
      }).catch(e=>{if(valid(seq,topicSeq))notify(e.message);});
    }
    return find();
  }
  window.StudioDiscussions={open};
})();
