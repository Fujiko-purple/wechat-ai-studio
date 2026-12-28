// One selection shared by all three modes. The live page and isolated demo have different data providers.
(() => {
  "use strict";
  const live = window.atlasLive;
  let {topics=[],items=[],links=[],layout={dynamic:true}} = window.atlasDemo || {};
  let snapshot;
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, s=>({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  })[s]);
  const icon = id => `<svg class="icon" aria-hidden="true"><use href="#${esc(id)}"/></svg>`;
  const entry = key => items.find(item=>item.id===key);
  const theme = key => topics.find(t=>t.id===key) || snapshot?.catalog?.find(t=>t.id===key);
  const mode = () => ({ "#topics":"topics", "#flow":"flow", "#map":"map" })[location.hash] || (live ? "topics" : "map");
  let selected=items.find(i=>i.focus) || items[0], filter="", isolated=false, cleanup=null;
  const compact = matchMedia("(max-width:1039px)");
  function summary() {
    if (!live) return `${topics.length} 个主题<span>·</span>${items.length} 条知识<span>·</span>${links.length} 条关系`;
    if (snapshot?.focus) return `共 ${snapshot.focus.neighbors} 条关联知识`;
    const pairs=snapshot?.structure?.pairs;
    return `${snapshot?.total || 0} 条知识<span>·</span>${snapshot?.catalog?.filter(t=>t.count && t.id!=="unclassified").length || 0} 个主题`+
      (pairs!=null?`<span>·</span>范围内 ${pairs} 对直接关联`:"");
  }
  function nearby(item) {
    return links.filter(l=>l.from===item.id || l.to===item.id).map(l=>({
      ...l, target:entry(l.from===item.id?l.to:l.from), inverse:l.to===item.id
    }));
  }
  function colorize(root) {
    root.querySelectorAll("[data-tone]").forEach(el=>{
      const t=theme(el.dataset.tone);
      el.style.setProperty("--hue",t.color);
      el.style.setProperty("--pale",t.tint);
    });
  }
  function themeLabel(key) {
    const t=theme(key);
    if (live && !snapshot.catalog?.some(row=>row.id===key)) return `<span class="tag" data-tone="${esc(key)}">${esc(t.name)}</span>`;
    return `<button class="tag" data-topic="${esc(key)}" data-tone="${esc(key)}">${icon(t.icon)}${esc(t.name)}</button>`;
  }
  function details() {
    const item=selected, edges=nearby(item), t=theme(item.topics[0]);
    const neighborCount = new Set(edges.map(edge=>edge.target.id)).size;
    const waiting=item.status==="待核实" || item.status==="暂无来源", revised=item.status==="已修订";
    $("detail").innerHTML=`
      <button id="mini-info" aria-expanded="false" aria-controls="full-info">
        <span data-tone="${t.id}" class="mini-mark">${icon(t.icon)}</span>
        <b>${esc(item.title)}</b><span>${live ? item.degree : edges.length} 条关系</span>
        <strong>详情 ${icon("down")}</strong>
      </button>
      <div id="full-info">
        <div class="side-header"><span>知识详情</span>
          ${item.change ? `<b class="al-delta" data-change="${esc(item.change)}">${esc(item.change)}</b>` : ""}
          <span class="status ${waiting?"waiting":revised?"revised":""}">${icon(waiting?"warning":revised?"clock":"check")}${esc(item.status)}</span>
        </div>
        <h2>${esc(item.title)}</h2>
        ${live && item.parent ? `<p class="al-row-parent">所属资料 · <a href="${esc(item.parent.href)}">${esc(item.parent.title)}</a></p>` : ""}
        ${live?`<small>${esc(item.kind)} · ${esc(item.version)}</small>`:""}
        <p class="sum">${esc(item.summary || "尚无摘要")}</p>
        ${live ? `<div class="al-actions"><a href="${esc(item.href)}">查看完整内容 ${icon("arrow")}</a><a href="/govern?${esc(new URLSearchParams({...snapshot.scope,object:item.oid}))}">交给知识管家 ${icon("arrow")}</a></div>` : ""}
        <div class="tags" aria-label="所属主题">${item.topics.map(themeLabel).join("")}</div>
        <div class="block"${live && mode()==="map"?" hidden":""}>
          <h3>${live?"关联的知识":"直接关联"} <small>${live ? `本页 ${neighborCount} / 共 ${item.degree} 条` : edges.length}</small></h3>
          ${live && item.within && !live.focused() && item.degree>neighborCount?`<button type="button" data-focus class="al-link">查看可见的 ${item.degree} 条关联</button>`:""}
          ${edges.map(l=>`<button class="link-row" data-choose="${l.target.id}" data-tone="${l.target.topics[0]}">
              <span class="edge-label ${l.type==="past"?"old":""}">${l.inverse?"← ":""}${esc(l.label)}${l.inverse?"":" →"}</span>
              <i></i><span>${esc(l.target.title)}${live && l.target.parent ? `<small class="al-row-parent">${esc(l.target.parent.title)}</small>` : ""}</span>${icon("next")}
            </button>`).join("") || (live ? "<p>本页暂无关联条目，可展开全部关联或交给管家核对。</p>" : "<p>暂无直接关系</p>")}
        </div>
        <div class="block">
          <h3>${live?"本群来源原话":"来源原话"} <small>${item.sourceTotal ?? item.sources.length}</small></h3>
          ${item.sourceTotal>item.sources.length?`<p>仅展示最近 ${item.sources.length} 条。</p>`:""}
          ${live && !item.sources.length?"<p>暂无可见的直接原话，不能据此判断内容真假。</p>":""}
          ${[...item.sources].reverse().map(s=>`<div class="source">
            <div><b>${esc(s.by)}</b><span>${esc(s.date)}</span><span class="${s.state==="已更正"?"old":""}">${esc(s.state)}</span></div>
            <p>${esc(s.text)}</p></div>`).join("")}
        </div>
        ${live && mode()==="topics" ? `<a class="open-flow" href="#map">${icon("constellation")}查看知识关联 ${icon("arrow")}</a>`:""}
        <a class="open-flow" href="#flow">${icon("trace")}${live?"查看来源依据":"查看整理脉络"} ${icon("arrow")}</a>
      </div>`;
    colorize($("detail"));
    $("detail").scrollTop=0;
    $("mini-info").onclick=()=>{
      const open=$("detail").classList.toggle("expanded");
      $("mini-info").setAttribute("aria-expanded",String(open));
    };
  }
  function render() {
    if (cleanup) cleanup();
    cleanup=null;
    const name=mode(), flow=name==="flow";
    document.body.dataset.mode=name;
    document.querySelectorAll("#modes a").forEach(a=>{
      if (a.dataset.mode===name) a.setAttribute("aria-current","page");
      else a.removeAttribute("aria-current");
    });
    if (!selected) return;
    $("stats").innerHTML=summary();
    const filterTopics = live ? (snapshot?.catalog || []).filter(t=>t.count) : topics;
    $("filters").innerHTML=[{id:"",name:"全部主题"},...filterTopics].map(t=>`
        <button aria-pressed="${filter===t.id}" data-topic="${t.id}" ${t.id?'data-tone="'+t.id+'"':''}>
          ${t.id?"<i></i>":""}${esc(t.name)}</button>`).join("");
    colorize($("filters"));
    $("filters").closest(".tools").hidden = !!live && name === "topics";
    $("isolate").hidden=name!=="map";
    if (live) {
      const active = live.focused() === selected.oid;
      $("isolate").setAttribute("aria-pressed",String(active));
      $("isolate").hidden = name!=="map" || (!active && (!selected.within || !selected.degree || selected.degree>nearby(selected).length));
      $("isolate").textContent = active?"退出聚焦":"聚焦直接关联";
    } else $("isolate").setAttribute("aria-pressed",String(isolated));
    $("detail").hidden=flow;
    $("detail").classList.remove("expanded");
    if(!flow) details();
    const draw=$("drawing");
    draw.replaceChildren();
    const renderMode={map:window.renderAtlasMap,topics:window.renderAtlasTopics,flow:window.renderAtlasFlow}[name];
    cleanup=renderMode(draw, {topics,items,links,filter,selected,isolated,esc,icon,choose,setFilter,layout,
      live:!!live,draft:snapshot?.draft,snapshot,focus:live?.focus, jump:(id,name)=>{
        if(!entry(id)) return;
        selected=entry(id);
        location.hash=name;
      }}) || null;
    if(live) colorize(draw);
    $("notice").textContent=[filter?theme(filter).name:"全部主题",selected.title,selected.summary].join("，");
  }
  function choose(id) {
    if(!entry(id)) return;
    const keyboard=document.activeElement?.matches(":focus-visible");
    selected=entry(id);
    if(!live && filter && !selected.topics.includes(filter)) filter="";
    closeSearch();
    if(!live) $("atlas-search").value="";
    render();
    if(compact.matches && mode()!=="flow" && !(live && mode()==="map")) {
      $("detail").classList.add("expanded");
      $("mini-info").setAttribute("aria-expanded","true");
    }
    if(keyboard || document.activeElement===search) {
      const focus=compact.matches && mode()!=="flow" ? $("mini-info") :
        $("drawing").querySelector('[aria-pressed="true"], [aria-current="true"]') || $("modes").querySelector('[aria-current]');
      focus?.focus({preventScroll:true});
    }
  }
  function setFilter(key, itemId) {
    if(key && !theme(key)) return;
    if (live) {
      const topic = snapshot?.catalog?.find(t=>t.id===key);
      if (key && !topic) return;
      live.filter(topic?.key || "");
      return;
    }
    filter=key;
    if(entry(itemId)) selected=entry(itemId);
    isolated=false;
    if(key && !selected.topics.includes(key)) selected=items.find(i=>i.topics.includes(key));
    render();
    $("filters").querySelector('[aria-pressed=true]').focus({preventScroll:true});
    if(compact.matches) $("stage").scrollIntoView({block:"start",behavior:"instant"});
  }
  $("filters").onclick=e=>{
    const target=e.target.closest("button[data-topic]");
    if(target) setFilter(target.dataset.topic);
  };
  $("detail").onclick=e=>{
    const b=e.target.closest("button");
    if(live && b?.hasAttribute("data-focus")) live.focus(selected.oid);
    if(b?.dataset.choose) choose(b.dataset.choose);
    if(b?.dataset.topic) setFilter(b.dataset.topic);
  };
  $("isolate").onclick=()=>{ if(live){live.focus(selected.oid);return;} isolated=!isolated; if(isolated) filter=""; render(); };
  const search=$("atlas-search"), results=$("matches");
  function closeSearch() {
    search.setAttribute("aria-expanded","false");
    results.hidden=true;
  }
  function find() {
    const q=search.value.trim().toLowerCase();
    if(!q) return closeSearch();
    const hits=items.filter(i=>[i.title,i.kind,i.summary,...i.topics.map(k=>theme(k).name),
        ...i.sources.flatMap(s=>[s.text,s.by])].some(s=>s.toLowerCase().includes(q)));
    hits.sort((a,b)=>Number(b.title.includes(q))-Number(a.title.includes(q)));
    results.innerHTML=hits.map(i=>`<button data-choose="${i.id}" data-tone="${i.topics[0]}"><i></i>
        ${esc(i.title)}<small>${esc(i.kind)}</small></button>`).join("") || "<p>示例里没有找到相关知识</p>";
    colorize(results);
    results.hidden=false;
    search.setAttribute("aria-expanded","true");
  }
  if (!live) search.addEventListener("input",find);
  if (!live) search.addEventListener("focus",find);
  results.onclick=e=>{const hit=e.target.closest("button"); if(hit) choose(hit.dataset.choose);};
  document.addEventListener("click",e=>{ if(!e.target.closest(".finder")) closeSearch(); });
  document.addEventListener("focusin",e=>{if(!e.target.closest(".finder")) closeSearch();});
  document.addEventListener("keydown",e=>{
    if(e.isComposing || e.ctrlKey || e.altKey || e.metaKey) return;
    if(e.key==="/" && e.target!==search) { e.preventDefault(); search.focus(); }
    if(e.key==="Escape"){
      if(!results.hidden) { search.focus(); closeSearch(); }
      else if($("detail").classList.contains("expanded")) $("mini-info").click();
      else if(filter || isolated) setFilter("");
    }
    if(results.hidden || !e.target.closest(".finder")) return;
    if(e.key==="Enter" && e.target===search) { e.preventDefault(); results.querySelector("button")?.click(); }
    if(e.key==="ArrowDown" || e.key==="ArrowUp"){
      e.preventDefault();
      const entries=[search,...results.querySelectorAll("button")];
      entries[(entries.indexOf(e.target)+(e.key==="ArrowDown"?1:-1)+entries.length)%entries.length].focus();
    }
  });
  window.addEventListener("hashchange",()=>{
    isolated=false;
    render();
    if (live && compact.matches && selected) $("stage").scrollIntoView({block:"start"});
    else window.scrollTo(0,0);
  });
  compact.addEventListener("change",render);
  if (!live) return render();
  live.start((data,changed,restoredId)=>{
    const keep = changed ? selected?.id : restoredId;
    snapshot=data;
    items=data?.items || [];
    topics=data?.topics || [];
    links=data?.links || [];
    selected=entry(keep) || items[0];
    filter=data?.activeTopic || "";
    isolated=false;
    if (!selected) {
      $("detail").classList.remove("expanded");
      for(const id of ["drawing","detail","filters","matches","notice"]) $(id).replaceChildren();
    }
    render();
  },()=>selected?.id);
})();
