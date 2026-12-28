// The live atlas never loads demo data. Scope, selection and draft identity are checked server-side.
(() => {
  "use strict";
  const by = id => document.getElementById(id);
  const $ = id => by("al-" + id);
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const search = by("atlas-search");
  const params = new URLSearchParams(location.search);
  const themeColors = [
    ["#6354d5","#efedff","stack"], ["#188370","#def6f1","book"],
    ["#b5671c","#fff0dc","spark"], ["#4270c9","#e8f1ff","layers"],
    ["#ab5088","#fae9f7","file"], ["#317e9f","#e1f4fa","calendar"],
    ["#657c36","#ecf4dc","stack"], ["#ba574c","#ffebe8","layers"],
    ["#8660b1","#f1e8fa","file"], ["#596887","#e7edfa","stack"]
  ];
  let draftGroups=[], coverageSerial=0;
  let accounts = [], group, views = [], data, paint, serial = 0, timer;
  let selection = params.has("batch")?{batch:params.get("batch")}:params.has("run") || params.has("class")
    ? {run:params.get("run"),class:/^\d+$/.test(params.get("class") || "") ? Number(params.get("class")) : -1}
    : {key:params.get("view") || ""};
  let phase = "current", page = 1, focus = null, topic = "", lens = "all", returnPage = 1;
  const lenses={all:"全部",linked:"有直接关联",overlap:"跨主题",sourced:"有原话",missing:"缺原话"};
  function showLenses(snapshot) {
    const row=$("lenses");
    row.replaceChildren();
    row.hidden=!!focus || !snapshot.structure;
    if(row.hidden) return;
    for (const [key,label] of Object.entries(lenses)) {
      const button=document.createElement("button");
      const count=snapshot.structure.counts[key];
      button.type="button";
      button.dataset.lens=key;
      button.textContent=label+" "+count;
      button.setAttribute("aria-pressed", String(key===lens));
      button.disabled=!count && key!==lens;
      row.append(button);
    }
  }
  const scopeKey = g => g.account + "/" + g.room;
  const isDraft = () => Object.hasOwn(selection,"run") || Object.hasOwn(selection,"batch");

  // A document restored without the back/forward cache must re-read the authorized map.
  // Keep navigation only, never the query, source text, topic titles or result rows.
  function savePosition(selected) {
    if (!group || !data || by("layout").inert) return;
    const searching=!!search.value.trim();
    const position = {
      scope:scopeKey(group), view:JSON.stringify(selection), phase, lens, topic,
      page:searching ? 1 : page, focus:searching ? null : focus,
      returnPage:searching ? 1 : returnPage, selected:searching ? null : selected
    };
    try { history.replaceState({...history.state,atlas:position},""); } catch {}
  }

  function restorePosition() {
    const saved=history.state?.atlas;
    if (saved?.scope!==scopeKey(group) || saved.view!==JSON.stringify(selection)) return false;
    if (!Object.hasOwn(lenses,saved.lens) || typeof saved.topic!=="string" || saved.topic.length>200 ||
        !["current","before","added","removed","kept"].includes(saved.phase) ||
        ![saved.page,saved.returnPage,saved.focus ?? 1].every(n=>Number.isSafeInteger(n) && n>0)) return false;
    ({phase,lens,topic,page,focus,returnPage}=saved);
    return saved;
  }

  const remember = window.watchKnowledge({
    scope:()=>group, read:g=>read("views/revision",{account:g.account, room:g.room}),
    update:()=>load(true,true), fail:err=>{ if ([401,403].includes(err.status)) fail(err); }
  });

  async function read(path, body) {
    const response = await fetch("/api/" + path, {
      method:"POST", cache:"no-store",
      headers:{"Content-Type":"application/json","x-csrf-token":token},
      body:JSON.stringify(body)
    });
    const result = await response.json().catch(()=>({}));
    if (!response.ok) {
      const err = new Error(typeof result.error === "string" ? result.error : "读取失败，请刷新重试。");
      err.status = response.status;
      throw err;
    }
    return result;
  }

  async function loadCoverage() {
    const id = ++coverageSerial;
    if (!group) { $("coverage").hidden = true; return; }
    const scope = {account:group.account, room:group.room};
    $("coverage").hidden = false;
    $("coverage-status").textContent = "正在读取分类试分进度…";
    $("coverage-refresh").disabled = true;
    $("coverage-govern").href = "/govern?" + new URLSearchParams(scope);
    try {
      const result = await read("govern/catalog_coverage", scope);
      if (id !== coverageSerial || !group || scope.account !== group.account || scope.room !== group.room) return;
      $("coverage-status").textContent = `已试分 ${result.reviewed} / ${result.total} 条 · 尚未试分 ${result.pending} 条 · 有分歧 ${result.disputed} 条`;
    } catch (err) {
      if (id !== coverageSerial) return;
      if ([401,403].includes(err.status)) { fail(err); return; }
      $("coverage-status").textContent = "暂时无法读取进度，请点击更新进度重试。";
    } finally {
      if (id === coverageSerial) $("coverage-refresh").disabled = false;
    }
  }

  function clear(message, loading=false) {
    data = null;
    pending(false);
    if (!group) $("coverage").hidden = true;
    paint(null);
    $("window").hidden = by("layout").hidden = true;
    $("latest").hidden = true;
    $("task").hidden = true;
    $("switch").hidden = !loading;
    $("switch").disabled = loading;
    $("switch").querySelector("span").textContent = loading ? "正在读取范围…" : "";
    $("switch").setAttribute("aria-expanded","false");
    $("note").hidden = true;
    $("note").textContent = "";
    $("phases").replaceChildren();
    $("lenses").replaceChildren();
    $("range").textContent="";
    $("state").textContent = message;
    $("state").hidden = false;
    by("stats").replaceChildren();
    by("atlas-flag").textContent = loading ? "加载中" : "暂无数据";
  }

  function pending(value) {
    by("layout").inert = value;
    $("window").inert = value;
    by("layout").setAttribute("aria-busy",String(value));
  }

  function fail(error) {
    clear(error.status === 403 ? "没有当前范围的访问权限，请重新选择账号与群。" :
      (error.status ? error.message : "页面暂时无法读取数据，请重试。"));
    if ([401,403].includes(error.status)) {
      ++serial;
      clearTimeout(timer);
      $("view").replaceChildren();
      $("view").disabled = true;
      $("group").replaceChildren();
      $("group").disabled = true;
      group = null;
      ++coverageSerial;
      $("coverage").hidden = true;
      $("coverage-status").textContent = "";
      $("coverage-govern").removeAttribute("href");
      $("task").removeAttribute("href");
      by("atlas-return").href="/views";
      draftGroups = [];
      views = [];
      search.value = "";
    }
  }

  function chooseView() {
    const options = views.map(v=>new Option(v.name+" · v"+v.version,v.key));
    const value=selection.batch?"batch/"+selection.batch:isDraft()?"draft/"+selection.run+"/"+selection.class:selection.key;
    let found=false;
    for (const g of draftGroups) {
      if (!g.cards.length) continue;
      const groupOptions=document.createElement("optgroup");
      groupOptions.label=(g.discovery?"试分 · ":"规则草稿 · ")+new Date(g.at).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"});
      if(g.cards.length>1 && !g.unavailable) {
        const key="batch/"+g.id;
        if(key===value) found=true;
        groupOptions.append(new Option("整批 · "+g.cards.length+" 个主题",key));
      }
      g.cards.forEach(c=>{
        const key="draft/"+g.id+"/"+c.number;
        if(key===value) found=true;
        groupOptions.append(new Option(c.name+" · "+c.count+" 条",key));
      });
      options.push(groupOptions);
    }
    if (isDraft()&&!found) options.unshift(new Option("管家建议 · 尚未保存",value));
    $("view").replaceChildren(...options);
    $("view").disabled = !options.length;
    if (!isDraft() && !selection.key && views.length) selection.key = views[0].key;
    $("view").value = value||selection.key||"";
    $("switch").hidden = !options.length;
    $("switch").disabled = false;
    $("switch").querySelector("span").textContent = $("group").selectedOptions[0].textContent+
      " · "+($("view").selectedOptions[0]?.textContent || "");
    const scope={account:group.account,room:group.room};
    const ref=selection.batch?{ideas:1,focus:selection.batch}:isDraft()?selection:{view:selection.key||""};
    by("atlas-return").href="/views?"+new URLSearchParams({...scope,...ref});
    $("latest").hidden = isDraft() || !draftGroups.some(g=>!g.unavailable && g.cards.length);
    $("task").hidden = !isDraft();
    $("task").href = "/govern?" + new URLSearchParams({...scope,run:selection.batch || selection.run || ""});
  }

  function resetNavigation() {
    page = 1;
    returnPage = 1;
    phase = "current";
    lens = "all";
    focus = null;
    topic = "";
    search.value = "";
    const suffix = "?"+new URLSearchParams({account:group.account,room:group.room,
      ...(isDraft()?selection:{view:selection.key||""})});
    history.replaceState(null,"","/views/map"+suffix+location.hash);
  }

  function comparison(snapshot) {
    $("phases").replaceChildren();
    const notes = [];
    const trial=draftGroups.find(g=>g.id===selection.batch)?.discovery;
    if(snapshot.batch) {
      if(trial) {
        const missing=trial.total-trial.assigned;
        notes.push(`本次核对 ${trial.total} 条，${trial.assigned} 条有共同归属，${missing} 条未归入草案。${trial.disagree} 条有分歧，可能保留部分归属。`);
      } else notes.push(`本次整理 ${snapshot.batch.themes} 个主题，${snapshot.batch.overlap} 条跨主题。`);
    }
    if (snapshot.draft) {
      const selected=$("view").selectedOptions[0];
      if(selected?.textContent==="管家建议 · 尚未保存") selected.textContent="草案 · "+snapshot.name;
      notes.push("主题为草案，直接关系来自现有记录。");
    }
    if (snapshot.comparison) {
      const labels = {current:snapshot.draft?"拟归入":"当前",before:"重组前",added:"新增",removed:"移出",kept:"保留"};
      const sources = snapshot.basis.map(v=>v.name+" v"+v.version+(v.archived?"（停用）":""));
      notes.push(sources.length ? "重组前按 "+sources.join("、")+(sources.length>1?" 的并集":"")+" 计算。" :
        "这是新增主题，没有原视图。");
      notes.push("两侧均用当前可见资料重算，移出不会删除知识。");
      for (const [key,label] of Object.entries(labels)) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label+" "+snapshot.counts[key];
        button.dataset.phase = key;
        button.setAttribute("aria-pressed", String(key === phase));
        $("phases").append(button);
      }
    }
    if (snapshot.comparison && phase==="added") notes.push("新增指新纳入本视图，不代表新建了知识。");
    if (snapshot.relationLimit) notes.push("仅统计前 "+snapshot.relationLimit+" 条关联。");
    if (focus) {
      const {within,neighbors}=snapshot.focus;
      notes.push("筛选范围内 "+within+" 条，范围外 "+(neighbors-within)+" 条。范围外条目不计入视图。");
    }
    if (snapshot.otherThemes) notes.push("只标注前 8 个其他视图，可在上方切换查看。");
    $("note").hidden = !notes.length;
    $("note").textContent = notes.join(" ");
  }

  async function load(refresh=false,changed=false,restore=false) {
    if (!group) return;
    clearTimeout(timer);
    const id = ++serial;
    // Filter and page within the same room without tearing down the visual.
    // Room changes explicitly clear the old snapshot before starting a read.
    if (!data) clear("正在读取地图…",true);
    else pending(true);
    let restored;
    try {
      const scope = {account:group.account, room:group.room};
      if (refresh) {
        const [result, drafts] = await Promise.all([read("views/catalog", {...scope,watch:true}),read("views/suggestions",{...scope,focus:selection.batch||selection.run||""})]);
        if (id !== serial) return;
        remember(result.revision);
        views = result.views.filter(v=>!v.archived);
        draftGroups=drafts.groups;
        if (changed && selection.key && !views.some(v=>v.key===selection.key)) {
          selection = {key:""};
          resetNavigation();
        }
        chooseView();
        if (restore) restored=restorePosition();
      }
      const snapshot = await read("views/map",{...scope,...selection,phase,page,query:search.value.trim(),focus,topic,lens});
      if (id !== serial) return;
      if (snapshot.empty) return clear("暂无已启用的视图，请回到知识库新建或恢复一个视图。");
      by("atlas-flag").textContent = snapshot.draft ? "草案预览" : "已保存视图";
      chooseView();
      comparison(snapshot);
      data = snapshot;
      page = data.page;
      showLenses(data);
      if (!data.items.length) {
        paint(null);
        by("layout").hidden = true;
        $("window").hidden = !(topic || lens!=="all" || search.value.trim());
        $("pager").hidden = true;
        $("reset").hidden = false;
        $("reset").textContent = "清除筛选";
        $("range").textContent = "暂无匹配知识";
        $("state").hidden = false;
        by("stats").replaceChildren();
        $("state").textContent = search.value.trim() ? "所选范围内没有匹配的知识，请更换关键词。" :
          "这个范围里还没有可展示的知识。";
        return;
      }
      $("window").hidden = by("layout").hidden = false;
      $("state").hidden = true;
      $("range").textContent = focus ? "「"+data.items[0].title+"」的直接关联 · 共 "+data.items[0].degree+" 条" :
        (data.structure ? "" : "共 "+data.total+" 条知识　·　本页展示 "+data.items.length+" 条");
      $("reset").hidden = !focus && !topic && lens==="all" && !search.value.trim();
      $("reset").textContent = focus ? "返回原范围" : "清除筛选";
      $("page").textContent = page+" / "+data.pages;
      $("prev").disabled = page===1;
      $("next").disabled = page===data.pages;
      $("pager").hidden = data.pages<=1;
      [...data.topics, ...(data.catalog || [])].forEach((topic,n)=>{
        const slot=/^t\d+$/.test(topic.id) ? Number(topic.id.slice(1)) : topic.id === "unclassified" ? 9 : 8;
        [topic.color, topic.tint, topic.icon] = themeColors[slot % themeColors.length];
      });
      data.items[0].focus = true;
      paint(data,changed,restored?.selected);
    } catch (err) {
      if (id!==serial) return;
      if (restored && [400,404].includes(err.status)) {
        resetNavigation();
        return load();
      }
      if (changed && err.status===404 && (focus || topic)) {
        focus = null; topic = ""; page = 1; lens = "all";
        return load(true);
      }
      fail(err);
    } finally {
      if (id===serial) pending(false);
    }
  }

  async function start() {
    const id = ++serial;
    ++coverageSerial;
    clear("正在核对访问范围…",true);
    $("coverage").hidden = false;
    $("coverage-refresh").disabled = true;
    $("coverage-status").textContent = "正在核对访问范围…";
    try {
      const result = await read("studio/groups",{});
      if (id !== serial) return;
      accounts = result.groups;
      if (!accounts.length) return clear("没有已启用且已关联的账号与群。");
      let saved;
      try { saved = localStorage.getItem("studio.scope"); } catch {}
      const pinned=params.has("account") || params.has("room");
      group = pinned?accounts.find(g=>String(g.account)===params.get("account") && String(g.room)===params.get("room")):
        accounts.find(g=>scopeKey(g)===saved) || accounts[0];
      if (!group) {clear("此链接的账号或群不可用，请返回知识库重新选择。");return;}
      $("group").replaceChildren(...accounts.map(g=>new Option((g.owner || "账号")+" · "+g.name,scopeKey(g))));
      $("group").value = scopeKey(group);
      $("group").disabled = false;
      loadCoverage();
      await load(true,false,true);
    } catch (err) { if (id === serial) fail(err); }
  }

  window.atlasLive = {
    start(render, selectedId) {
      paint = render;
      $("switch").onclick=()=>{
        const expanded=$("switch").getAttribute("aria-expanded")==="true";
        $("switch").setAttribute("aria-expanded",String(!expanded));
      };
      window.addEventListener("pageshow",event=>{if(event.persisted && group) loadCoverage();});
      window.addEventListener("pagehide",()=>savePosition(selectedId()));
      $("group").onchange = ()=>{
        clear("正在核对访问范围…",true);
        group = accounts.find(g=>scopeKey(g)===$("group").value);
        remember(null);
        selection = {key:""};
        $("view").replaceChildren();
        $("view").disabled = true;
        try { localStorage.setItem("studio.scope", scopeKey(group)); } catch {}
        resetNavigation();
        loadCoverage();
        load(true);
      };
      $("view").onchange = ()=>{
        const value=$("view").value;
        $("switch").setAttribute("aria-expanded","false");
        const parts=value.split("/");
        selection = parts[0]==="batch" ? {batch:parts[1]} : parts[0]==="draft" ? {run:parts[1],class:Number(parts[2])}:{key:value};
        resetNavigation();
        chooseView();
        load();
      };
      $("latest").onclick = ()=>{
        const latest = draftGroups.find(g=>!g.unavailable && g.cards.length);
        if (!latest) return;
        $("switch").setAttribute("aria-expanded","false");
        selection = latest.cards.length > 1 ? {batch:latest.id} : {run:latest.id,class:latest.cards[0].number};
        resetNavigation();
        chooseView();
        load();
      };
      $("coverage-refresh").onclick = loadCoverage;
      $("refresh").onclick = ()=>group ? load(true) : start();
      $("phases").onclick = event=>{
        const option = event.target.closest("[data-phase]");
        if (!option) return;
        phase = option.dataset.phase;
        lens = "all";
        focus = null;
        topic = "";
        page = 1;
        load();
      };
      $("prev").onclick = ()=>{if (data && page>1) {page--; load();}};
      $("next").onclick = ()=>{if (data && page<data.pages) {page++; load();}};
      $("reset").onclick = ()=>{
        if (focus) {
          focus=null;
          page=returnPage;
        }
        else { topic=""; lens="all"; search.value=""; page=1; }
        load();
      };
      $("lenses").onclick=event=>{
        const key=event.target.closest("[data-lens]")?.dataset.lens;
        if(!key || key===lens) return;
        lens=key;
        page=1;
        focus=null;
        load();
      };
      search.oninput = event=>{
        if (event.isComposing) return;
        ++serial;
        page = 1;
        focus = null;
        clearTimeout(timer);
        timer = setTimeout(()=>load($("view").disabled), 300);
      };
      search.onkeydown = event=>{
        if (event.isComposing) return;
        if (event.key === "Enter") {event.preventDefault(); load($("view").disabled);}
      };
      start();
    },
    focus(id) {
      if(!focus) returnPage=page;
      focus = id === focus ? null : id;
      page = focus ? 1 : returnPage;
      load();
    },
    focused: () => focus,
    filter(key) {
      topic = key;
      focus = null;
      page = 1;
      load();
    },
  };
})();
