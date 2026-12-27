// Finished drafts live beside operator views, never in the active catalogue.
(() => {
  "use strict";
  window.suggestionGallery = ({host, env, api, esc, num, icon, fail, adjusted}) => {
    let serial=0, sheet, current, report, state, query, tab, filter, chosen, caption;
    const ui = window.topicRun({env,api,esc,num,icon,fail,adjusted});
    const time = value => {
      const stamp = new Date(value);
      return Number.isFinite(stamp.getTime()) ? env().clock.format(stamp).replace(/^\d{4}\D/,"") : "";
    };
    function params(fields) {
      const {account,room}=env().group;
      return new URLSearchParams({account,room,...fields}).toString();
    }
    const job = id => "/govern?" + params({run:id});
    const href = (c, map=false) => "/views"+ (map?"/map":"")+"?" + params({run:c.run,class:c.number});
    const url = (extra={}) => "/views?"+params({ideas:1,...(state?.before?{before:state.before}:{}),...extra});
    const title = g => g.discovery?.sources.length ? g.discovery.sources.join("、") :
      (g.cards[0]?.name || "按内容试分") + (g.cards.length>1 ? " 等" : "");
    function dispose() {
      ++serial;
      sheet=current=report=state=null;
      host.hidden=true;
      host.replaceChildren();
      ui.close();
    }
    function link(id) {
      return `<a class="text-link" href="${job(id)}">执行记录 ${icon("arrow")}</a>`;
    }
    function rail() {
      const list=sheet.groups.map(g=>{
        const d=g.discovery, name=title(g);
        const n=g.cards.reduce((n,c)=>n+(c.audits||[]).reduce((s,r)=>s+r.counts.extra+r.counts.missing+r.counts.unsure,0),0);
        return `<a class="sg-run" href="${url({focus:g.id})}" data-pick="${esc(g.id)}" ${current===g?'aria-current="true"':""}>
          <span><b>${d?.basis?.fill?"补充主题":d?.basis?"沿用主题":d?"按内容试分":"规则草稿"}</b>${time(g.at)}</span>
          <strong title="${esc(name)}">${esc(name)}</strong>
          <small>${num(g.cards.length)} 个主题 ${d?"· "+num(d.total)+" 条资料":""}
            ${d?.disagree||d?.empty?`<em>${num(d.disagree+d.empty)} 条待核对</em>`:n?`<em>抽查有分歧</em>`:""}</small>
        </a>`;
      }).join("");
      return `<aside class="sg-rail panel" aria-label="试分记录">
        <div class="sg-heading"><h3>试分记录</h3><button class="quiet" data-action="refresh" aria-label="刷新试分记录" title="刷新">${icon("refresh")}</button></div>
        <div class="sg-runs">${list}</div>
        ${sheet.next||state.before?`<div class="sg-paging">${state.before?`<a href="/views?${params({ideas:1})}">回到最新</a>`:""}
          ${sheet.next?`<a href="${url({before:sheet.next})}">更早记录</a>`:""}</div>`:""}
        <a class="text-link sg-history" href="/govern?${params({})}">全部整理任务 ${icon("next")}</a>
      </aside>`;
    }
    function auditInfo(c) {
      const checks=c.tests||{}, list=c.audits||[];
      const signals=[];
      if (checks.checked) signals.push(`<span class="${checks.passed<checks.checked?"sg-warn":""}">生成时样本 ${num(checks.passed)} / ${num(checks.checked)} 符合</span>`);
      if (checks.operator) signals.push(`<span>指定 ${num(checks.operator_passed)} / ${num(checks.operator)}</span>`);
      if (c.older_audits) signals.push('<span>有旧版抽查</span>');
      if (!signals.length&&!list.length) return "";
      const seen={extra:"疑似误收",missing:"疑似漏收",unsure:"待核对"};
      return `<div class="sg-audit">${signals.join(" ")}
        ${list.map(x=>{
          const total=Object.values(x.counts).reduce((a,b)=>a+b,0);
          return `<a class="${x.examples.length?"sg-warn":"text-link"}" href="${job(x.job)}">抽查第 ${num(x.page)} 组 · ${num(total)} 条
            ${x.examples.length?x.examples.map(i=>esc(seen[i.outcome])+"「"+esc(i.title)+"」").join("、"):"意见一致"} ${icon("arrow")}</a>`;
        }).join("")}
        </div>`;
    }
    function topic(c,i) {
      const tags=c.samples.map(z=>`<a href="/wiki/${Number(z.id)}" title="查看知识 · ${esc(z.title)}">${esc(z.title)}</a>`).join("");
      const checked=new Set((c.audits||[]).map(a=>a.page));
      let page=1;
      while(checked.has(page)) page++;
      const mayCheck=c.automatic && (!checked.size||page<=c.audits[0].pages);
      const button=mayCheck?`<button class="text-link" data-audit="${i}" data-page="${page}">${checked.size?"抽查下一组":"独立抽查"}</button>`:"";
      const peek=current.outdated ? "" : c.method==="discovery" ? `<button class="text-link" data-members="${i}">查看依据</button>
          <button class="text-link" data-edit-members="${i}">调整条目</button>` : button;
      return `<article class="sg-card sg-color-${i%10}">
        <header><span class="sg-index">${String(i+1).padStart(2,"0")}</span>
          <h3><a href="${href(c)}">${esc(c.name)}</a></h3><b>${num(c.count)} <small>条</small></b></header>
        <p title="${esc(c.description)}">${esc(c.description||"按当前可见范围匹配")}</p>
        <div class="sg-tags">${tags||"当前没有匹配条目"}</div>
        ${c.initial!=null && c.initial!==c.count?`<small>生成时 ${num(c.initial)} 条 · 现有 ${num(c.count)} 条</small>`:""}
        ${auditInfo(c)}
        <footer>${peek}<a class="text-link" href="${href(c,true)}">${icon("lineage")} 地图</a>
          <a class="sg-save" href="${href(c)}">核对与保存 ${icon("next")}</a></footer>
      </article>`;
    }
    function top() {
      const g=current,d=g.discovery,carry=d?.basis;
      const total=g.cards.reduce((n,c)=>n+c.count,0);
      const subtitle=d?`按当时版本记录归属。新增资料可再次试分。${d.multiple?"其中 "+num(d.multiple)+" 条同时归入多个主题。":""}`:
        "按当前可见知识重算。保存视图后，符合规则的新知识会自动加入。";
      const tabs = d && !g.outdated ? `<div class="sg-switch" role="group" aria-label="查看方式">
        <button data-mode="topics" aria-pressed="${tab==="topics"}">主题 ${num(g.cards.length)}</button>
        <button data-mode="flow" aria-pressed="${tab==="flow"}">重组去向</button>
        <button data-mode="compare" aria-pressed="${tab==="compare"}">逐条对照</button>
        <button data-mode="review" aria-pressed="${tab==="review"}">待核对 ${num(d.disagree+d.empty)}</button>
        </div>` : "";
      const checkCount=d&&!g.outdated?Object.values(d.checks).reduce((a,b)=>a+b,0):0;
      const heading=d?.sources.length>3 ? d.sources.slice(0,2).join("、")+` 等 ${d.sources.length} 个范围` : title(g);
      return `<div class="sg-overview panel">
        <div class="sg-heading"><div class="sg-caption"><span>${d?"试分材料":"规则试算"}</span>${time(g.at)} ${g.status==="partial"?"· 部分完成":""}</div><div class="sg-links">
          ${g.cards.length>1&&!g.unavailable?`<a class="text-link" href="/views/map?${params({batch:g.id})}#topics">${icon("lineage")} 整批地图</a>`:""}
          ${!AdminUI.offlineGovern&&g.cards.length&&!g.unavailable&&!g.outdated&&g.status==="completed"?`<a class="text-link" href="/studio?${params({})}#lab/history/topics/${encodeURIComponent(g.id)}">用群聊原题对照回答 ${icon("arrow")}</a>`:""}
          ${link(g.id)}</div></div>
        <div class="sg-heading sg-title"><h2 title="${esc(title(g))}">${esc(heading)}</h2>
          <div class="sg-links">${g.cards.length&&!g.unavailable?`<button class="btn" data-action="probe">${icon("lab")} 检索试问</button>`:""}
          ${d&&!g.outdated&&g.cards.length&&!g.unavailable?'<button class="btn" data-action="extend">沿用主题</button>':""}
          ${g.outdated?'<button class="btn" data-action="reselect">按当前资料重选</button>':d?'<button class="btn" data-action="revisit">'+icon("spark")+' 调整建议</button>':""}</div></div>
        ${d?`<div class="sg-summary">
          <span>已核对 <b>${num(d.total)}</b> 条</span><span><b>${num(d.assigned)}</b> 条有归属</span>
          <span class="${d.disagree?"sg-warn":""}"><b>${num(d.disagree)}</b> 条存在分歧</span>
          ${checkCount?`<button class="text-link" data-mode="checks">留出对照 ${num(d.checks.passed||0)}/${num(checkCount)} 对符合 ${icon("next")}</button>`:""}
          </div>`:""}
        ${g.outdated?`<p class="sg-warn">有 ${num(g.outdated)} 条原资料已变更或不可见。数字为当时的结果，完整对照已暂停。重新试分需再次预览。</p>`:""}
        ${d&&!g.outdated&&total?`<div class="sg-bar" aria-label="按归属次数分布">${g.cards.map((c,i)=>`<button class="sg-color-${i%10}" data-share="${Number(c.count)}" data-members="${i}" aria-label="${esc(c.name)} · ${num(c.count)} 条" title="${esc(c.name)} · ${num(c.count)} 条"></button>`).join("")}</div>`:""}
        ${carry&&!g.outdated?`<div class="sg-increment">
          <a href="${url({focus:carry.run})}">沿用上次 ${num(carry.reused)} 条</a>
          <button class="text-link" data-increment="new">${carry.fill?"重新核对":"本次新增"} ${num(carry.added)} 条 ${icon("next")}</button>
          ${carry.added_themes?.length?`<span>新主题　${esc(carry.added_themes.join("、"))}</span>`:""}
          ${carry.unassigned?`<button class="text-link sg-warn" data-increment="pending">其中 ${num(carry.unassigned)} 条待定</button>`:""}
          </div>`:""}
        ${d?.empty && !g.outdated && g.cards.length && !g.unavailable?`<div class="sg-fill">
            <span>${num(d.empty)} 条两次都没有归属</span>
            ${g.child?`<a class="text-link" href="${url({focus:g.child})}">查看补充结果 ${icon("next")}</a>`:""}
            <button class="text-link" data-action="fill">${g.child?"再次试补":"补充主题"} ${icon("spark")}</button>
          </div>`:""}
        <small>${subtitle}${g.unavailable?" 有 "+num(g.unavailable)+" 份草稿的材料已变化。":""}</small>
      </div>
      ${g.probes?.length?`<details class="sg-trials"><summary>近期检索试问 · ${num(g.probes.length)} 组</summary>
        ${g.probes.map(t=>`<a href="${job(t.id)}"><span>${esc(t.question)}${t.contextual?" · 含上文":""}</span>
          <small>${t.stale?"旧版结果":"入选 "+num(t.kept)+" 个片段 · 来自补查 "+num(t.used)+" 个"}</small>${icon("next")}</a>
          ${t.previous?.length?`<details class="sg-old-probes"><summary>同题同上文 · 另有 ${num(t.previous.length)} 次试问</summary>
            ${t.previous.map((id,i)=>`<a href="${job(id)}">此前第 ${num(i+1)} 次 · ${esc(id.slice(4,12))} ${icon("arrow")}</a>`).join("")}</details>`:""}`).join("")}</details>`:""}
      <div class="sg-sub">${tabs||(g.outdated?"<h3>仍可预览的主题</h3>":"<h3>当前规则草稿</h3>")}
        ${tab==="topics"?`<label class="sg-search">${icon("search")}<input id="sg-filter" type="search" value="${esc(query)}" aria-label="在本次主题中查找" placeholder="筛选本次主题"></label>`:""}
      </div>`;
    }

    function badges(words) {
      return words?.length ? words.map(name=>`<span class="sg-label">${esc(name)}</span>`).join("") : '<span class="sg-none">暂未归入</span>';
    }
    const initialLabel=()=>report.basis?.fill?"补充后试分":report.basis?"沿用主题":"自主试分";
    function receipt(r) {
      const item=(title,x)=>`<div><b>${title}</b>${badges(x.topics)}
        <p>${esc(x.why)}</p>${x.quote?`<q>${esc(x.quote)}</q>`:""}</div>`;
      const changed=report.contrast.affected_ids.includes(r.id);
      return `<details class="sg-row">
        <summary>
          <span><b>${esc(r.title)}</b>${report.basis?.new_ids.includes(r.id)?`<small>${report.basis.fill?"重新核对":"本次新增"}</small>`:""}${changed?'<small>同组关系变化</small>':""}</span>
          <span>${badges(r.initial.topics)}</span>
          ${report.guided?`<span>${badges(r.proposed.topics)}</span>`:""}
          <span>${badges(r.accepted)}${r.disputed.length?'<small class="sg-warn">有分歧</small>':""}</span>
          ${icon("down")}
        </summary>
        <div class="sg-proof">
          ${report.guided?item("自主试分",r.initial):""}
          ${item(report.guided?"参照建议":initialLabel(),r.proposed)}
          ${item("独立复核",r.review)}
          ${r.disputed.length?`<p class="sg-warn">未采纳的分歧归属 · ${esc(r.disputed.join("、"))}</p>`:""}
          ${current.cards.map((c,i)=>r.disputed.includes(c.name)?`<button class="text-link sg-adjust" data-edit-members="${i}" data-at="${Number(r.id)}">调整「${esc(c.name)}」中的条目 ${icon("next")}</button>`:"").join("")}
          <a class="text-link" href="/wiki/${Number(r.id)}">查看原条目 · v${num(r.version)} ${icon("arrow")}</a>
        </div></details>`;
    }
    function pairReport() {
      if (!report.checks?.length) return "";
      const rows=new Map(report.rows.map(r=>[r.id,r.title]));
      const label={same:"同组",apart:"分开",uncertain:"未定",passed:"符合",failed:"不符",unsure:"待核对"};
      return `<details class="sg-pairs" ${filter==="pairs"?"open":""}><summary>核对留出的 ${num(report.checks.length)} 对条目</summary>
        <p>预期只由程序核对，模型在试分时看不到。有共同归属即同组，缺少依据时保留未定。</p>
        ${report.checks.map(t=>`<div><b>${esc(rows.get(t.left))} × ${esc(rows.get(t.right))}</b>
          <span>预期${t.same?"同组":"分开"}</span><span>自主${label[t.initial]}</span>
          <span>复核后${label[t.final]}</span><strong class="${t.outcome==="passed"?"sg-ok":"sg-warn"}">${label[t.outcome]}</strong></div>`).join("")}
      </details>`;
    }
    function compare() {
      const d=report.contrast;
      const cloud = (title,v)=>`<div><h4>${title}</h4><div>${v.topics.map(t=>`<span class="sg-label" title="${esc(t.scope+" · "+t.avoid)}">${esc(t.name)}</span>`).join("")}</div>
        <small>${esc(v.note)}</small></div>`;
      return `<section class="sg-comparison panel ${report.guided?"":"sg-two"}">
        ${report.guided?`<div class="sg-delta"><b>参照建议前后</b>
          <span>${num(d.together)} 对新归到一起</span><span>${num(d.apart)} 对被分开</span>
          <button class="text-link" data-affected>查看涉及的 ${num(d.affected)} 条</button></div>
          <p class="sg-advice">${esc(caption)}</p>
          <small>按是否同组比较两版试分。${num(d.labels)} 条的主题名称或组合不同，单纯改名不计入分合。模型每次判断也可能不同。</small>`:""}
        <details class="sg-pairs"><summary>查看主题边界与模型说明</summary>
          <p>这里保留模型的提议。实际归属以逐项核对结果为准。</p>
          <div class="sg-schemes">${cloud(report.basis?.fill?"补充后的边界":report.basis?"沿用边界":"自主归纳",report.neutral)}${report.guided?cloud("参照建议",report.scheme):""}</div>
        </details>
        ${pairReport()}
        <div class="sg-list-head">
          <label class="sg-search">${icon("search")}<input type="search" id="sg-filter" aria-label="查找条目或主题" value="${esc(query)}" placeholder="查找条目或主题"></label>
          <select id="sg-sort" aria-label="筛选试分结果">
            ${[["all","全部条目"],["issues","有分歧或无归属"],["affected","同组关系变化"],["multiple","跨主题归属"],...(report.basis?[["new",report.basis.fill?"本次重新核对":"本次新增"],["pending",report.basis.fill?"重查后仍待定":"新增且待定"]]:[]),...current.cards.map((c,i)=>["topic-"+i,c.name])].map(([v,s])=>`<option value="${v}" ${v===filter?"selected":""}>${esc(s)}</option>`).join("")}
          </select><small id="sg-count" role="status"></small>
        </div><div class="sg-head"><b>条目 · 展开看依据</b><b>${initialLabel()}</b>${report.guided?"<b>参照建议</b>":""}<b>复核后保留</b><span></span></div>
        <div id="sg-rows"></div></section>`;
    }
    function listing() {
      const target=host.querySelector("#sg-rows");
      if (!target) return;
      const key=query.toLocaleLowerCase().trim();
      const includes=values=>values.some(x=>String(x).toLocaleLowerCase().includes(key));
      if (tab==="topics") {
        target.innerHTML=current.cards.map((c,i)=>includes([c.name,c.description,...c.labels,...c.samples.map(v=>v.title)]) ? topic(c,i):"").join("")
          || '<div class="empty">没有符合条件的主题。仍可在逐条对照中检查待定资料。</div>';
        return;
      }
      const rows=report.rows.filter(r=>{
        if (!includes([r.title,...r.initial.topics,...r.proposed.topics,...r.accepted,...r.disputed])) return false;
        if (filter==="new"||filter==="pending") return report.basis?.new_ids.includes(r.id)&&(filter==="new"||!r.accepted.length);
        if (filter==="issues") return r.disputed.length||!r.accepted.length;
        if (filter==="affected") return report.contrast.affected_ids.includes(r.id);
        if (filter==="multiple") return r.accepted.length>1;
        if (filter.startsWith("topic-")) return r.accepted.includes(current.cards[Number(filter.slice(6))]?.name);
        return true;
      });
      host.querySelector("#sg-count").textContent=num(rows.length)+" 条";
      target.innerHTML=rows.map(receipt).join("")||'<div class="empty">当前筛选下没有条目。</div>';
    }
    function content() {
      const pane=host.querySelector("#sg-main");
      if (!pane || !current) return;
      pane.innerHTML=top() + (tab==="topics" ? '<div class="sg-cards" id="sg-rows"></div>' :
        report? (tab==="flow"?`<section class="tf-panel panel ${report.guided?"":"sg-two"}" id="sg-flow"></section>`:compare()):'<div class="panel empty" role="status">正在核对当时的资料…</div>');
      pane.classList.toggle("sg-carried",!!report?.basis);
      pane.classList.toggle("sg-filled",!!report?.basis?.fill);
      if (tab==="flow" && report) window.topicFlow({
        root:pane.querySelector("#sg-flow"),esc,num,icon,report,receipt,paramsFor:params,
        replace:extra=>history.replaceState(null,"",url({focus:current.id,...extra}))
      });
      pane.querySelectorAll("[data-share]").forEach(b=>{ b.style.flexGrow=b.dataset.share; });
      listing();
    }
    function render() {
      host.innerHTML=`<div class="sg-header"><p>${sheet.groups.length?"本页 "+num(sheet.groups.length)+" 次整理 · "+num(sheet.count)+" 份分类草稿":"暂无试分结果"}
        <span>仅供核对，保存视图后才会出现在常用列表。</span></p>
        <button class="btn btn-primary" data-action="create">${icon("spark")} 按内容试分</button></div>
        ${sheet.unavailable?`<p class="sg-warn">有 ${num(sheet.unavailable)} 份草稿依赖的资料已变化，请重新整理。</p>`:""}
        ${current?`<div class="sg-frame">${rail()}<section id="sg-main"></section></div>`:
          '<section class="panel empty">选定已有资料，管家会先归纳主题，再逐项核对归属。也可以从<a class="text-link" href="/govern?intent=view">管家任务</a>提出规则草稿。</section>'}`;
      content();
    }
    async function loadReport() {
      if (report || !current?.discovery) return;
      const token=serial, group=current;
      const detail=await api("comparison",{run:group.id});
      if (serial!==token || current!==group) return;
      report=detail.report; caption=detail.options.guidance; chosen=detail.options;
    }
    async function mode(next, select) {
      if (!current?.discovery) return;
      query="";
      filter=select|| (next==="review"?"issues":next==="checks"?"pairs":"all");
      tab=next==="checks"?"compare":next;
      content();
      if (tab!=="topics") {
        try { await loadReport(); }
        catch(err) { tab="topics";content();throw err; }
        if (!host.hidden && report) {
          content();
          if (tab==="flow") focusFlow();
        }
      }
    }
    function focusFlow() {
      const control=host.querySelector(".sg-switch");
      if (control && control.getBoundingClientRect().top>135) control.scrollIntoView({block:"start"});
    }
    async function show(params, refreshing=false) {
      const ticket=++serial;
      host.hidden=false;
      const before=params.get("before")||"";
      if (!refreshing) {
        host.innerHTML='<p class="panel empty" role="status">正在读取分类草稿…</p>';
        tab="topics";query="";filter="all";
      }
      const anchor=params.get("focus")||"";
      const data=await api("suggestions",{before,focus:anchor});
      if (serial!==ticket) return;
      const old=current?.id;
      state={before:data.before};sheet=data;report=chosen=null;
      current=sheet.groups.find(g=>g.id===anchor) || sheet.groups[0];
      if (old!==current?.id) {tab="topics";query="";filter="all";}
      if (current?.outdated) {tab="topics";filter="all";query="";}
      else if (current?.discovery && params.has("flow")) tab="flow";
      else if (!refreshing && current?.discovery && params.get("compare")==="1") tab="compare";
      if (tab!=="topics") {
        try {await loadReport();} catch(err) {tab="topics";fail(err);}
      }
      if (serial!==ticket) return;
      if (!refreshing && report?.basis && tab==="compare" && ["new","pending"].includes(params.get("added"))) filter=params.get("added");
      render();
      if (!refreshing && tab==="flow") focusFlow();
      const selected=host.querySelector('.sg-run[aria-current="true"]');
      if(selected) {
        const list=selected.parentElement;
        list.scrollLeft=selected.offsetLeft-list.offsetLeft-4;
        if(selected.offsetTop>list.clientHeight) list.scrollTop=selected.offsetTop-list.offsetTop-4;
      }
    }
    host.addEventListener("input",e=>{
      if (e.target.id==="sg-filter") {query=e.target.value;listing();}
    });
    host.addEventListener("change",e=>{
      if (e.target.id!=="sg-sort") return;
      filter=e.target.value;tab=filter==="issues"?"review":"compare";
      history.replaceState(null,"",url({focus:current.id,compare:1,...(["new","pending"].includes(filter)?{added:filter}:{})}));
      listing();
      host.querySelectorAll("[data-mode]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.mode===tab)));
    });
    host.addEventListener("click", async e=>{
      const b=e.target.closest("a,button");
      if (!b || b.disabled || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      const d=b.dataset;
      if(b.hasAttribute("data-mode") || b.hasAttribute("data-members")) {
        const extra=d.mode==="topics"?{}:d.mode==="flow"?{flow:"domain"}:{compare:"1"};
        history.replaceState(null,"",url({focus:current.id,...extra}));
      }
      try {
        if (d.pick) {
          e.preventDefault();
          const dest=sheet.groups.find(g=>g.id===d.pick);
          if (dest) {
            ++serial;current=dest;query="";filter="all";tab="topics";report=chosen=null;
            history.replaceState(null,"",url({focus:current.id}));
            const scroller=host.querySelector(".sg-runs");
            const {scrollLeft,scrollTop}=scroller;
            render();
            host.querySelector(".sg-runs").scrollTo(scrollLeft,scrollTop);
            host.querySelector('[aria-current="true"]')?.focus({preventScroll:true});
          }
        } else if (d.mode) await mode(d.mode);
        else if (d.editMembers!=null) await ui.revise(current.cards[Number(d.editMembers)],Number(d.at));
        else if (d.members!=null) await mode("compare","topic-"+d.members);
        else if (d.increment){
          history.replaceState(null,"",url({focus:current.id,compare:1,added:d.increment}));
          await mode("compare",d.increment);
        }
        else if (d.affected!=null) await mode("compare","affected");
        else if (d.audit!=null) await ui.audit(current.id,current.cards[Number(d.audit)].number,Number(d.page));
        else if (d.action==="refresh") await show(new URLSearchParams(location.search),true);
        else if (d.action==="create") ui.open();
        else if (d.action==="probe" && current) ui.probe(current.id);
        else if (d.action==="reselect") ui.open(current.reselect||null);
        else if (d.action==="revisit"||d.action==="extend"||d.action==="fill") {
          const selected=current;
          await loadReport();
          if(chosen&&current===selected) {
            if(d.action==="fill") await ui.fill(chosen,selected.id);
            else ui.open(chosen,d.action==="extend"?selected.id:"");
          }
        }
      } catch(err) { fail(err); }
    });
    return {show,dispose,busy:()=>ui.busy(),revise:ui.revise};
  };
})();
