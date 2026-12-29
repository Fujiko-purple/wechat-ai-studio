/* Process console. Keep one bounded tail. Filtering never reconnects or drops hidden rows. */
(() => {
  "use strict";
  const {$,$$,esc,num,icon,request,toast}=StudioConsole;
  const box=$("#live-lines"),source=$("#log-source"),scope=$("#log-scope"),input=$("#log-query");
  const toggle=$("#toggle-live"),followButton=$("#follow"),jump=$("#jump-live");
  const clock=new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai",dateStyle:"short",timeStyle:"medium",hour12:false});
  const detail=StudioConsole.dialog($("#log-detail"));
  const flow=r=>r.run||r.trace||r.operation||"";
  let only="",selectedRow,knownScopes,unfilteredPoint,around;
  const flowKey=r=>JSON.stringify([groupKey(r),r.run?"run":r.trace?"trace":"operation",flow(r)]);
  const groups=new Map(),accounts=new Map(),cache=new Map();
  let live=true,follow=true,stream,retry,watch,filterTimer,exclude=0,unread=0,leaving=false,loading=false;
  let level="all",term="",pattern,meta,rows=[],shown=[],lastAt=0,cursor="",startClock=0;
  const groupKey=r=>r.room?String(r.account)+"/"+r.room:r.account?String(r.account):"";
  function groupName(r) {
    return r.room ? (groups.get(groupKey(r)) || "群 "+r.room) :
      r.account ? (accounts.get(r.account)||"账号 "+r.account) : "";
  }
  function line(r) {
    const stats=Object.entries(r.metrics).map(([k,v])=>k+" "+v).join("  ");
    return [r.at,"["+r.level+"]",r.source,groupName(r),r.message,stats,flow(r)].filter(Boolean).join(" ");
  }
  function inScope(r) {
    if (r.seq<=exclude || only && only!==flowKey(r) || source.value&&r.source!==source.value ||
        scope.value&&scope.value!==groupKey(r)) return false;
    return !term || (line(r)+" "+groupKey(r)).toLowerCase().includes(term);
  }
  function matches(r) {
    return (level==="all" || (level==="issues" ? r.level!=="INFO" : r.level==="ERROR")) && inScope(r);
  }
  const narrowed=()=>Boolean(only||source.value||scope.value||term||level!=="all");
  function mark(value) {
    const text=String(value);
    if (!pattern) return esc(text);
    return text.split(pattern).map((p,i)=>i%2?"<mark>"+esc(p)+"</mark>":esc(p)).join("");
  }
  function showDetails(r) {
    if (!r) return;
    selectedRow=r;
    const dest=link(r);
    const fields=[["时间",r.at+"."+String(r.ts%1000).padStart(3,"0")],["范围",groupName(r) || "当前进程"],
      [r.run?"任务编号":r.trace?"回复编号":"操作编号",flow(r)], ...Object.entries(r.metrics)];
    detail.show(r.source+" · "+r.level+"  #"+r.seq,
      `<h3>${esc(r.message)}</h3><dl class="log-info">${fields.filter(([,v])=>v).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`,
      `<button id="copy-current" class="btn">复制此行</button>
       ${narrowed()?'<button id="show-around" class="btn">查看前后日志</button>':""}
       ${dest?`<a class="btn" href="${esc(dest[0])}" target="_blank" rel="noopener">${dest[1]} ${icon("external")}</a>`:""}
       ${flow(r)?'<button class="btn-primary" id="filter-current">只看这次过程</button>':""}`);
  }
  detail.footer.addEventListener("click",e=>{
    const r=selectedRow;
    if(e.target.closest("#copy-current")) {detail.element.close(); copy(line(r));}
    if(e.target.closest("#show-around")) {
      detail.element.close();
      if(!cache.has(r.seq)) {toast("该行已移出缓冲，请重新筛选。");return;}
      around={level,only,source:source.value,scope:scope.value,term:input.value,seq:r.seq,follow,point:readingPoint(),unfilteredPoint};
      setFollow(false);
      leaveFlow();source.value=input.value="";level="all";
      filters(true);
      const row=box.querySelector('[data-seq="'+r.seq+'"]');
      if(row) {
        row.classList.add("log-located");
        box.scrollTop+=row.getBoundingClientRect().top-box.getBoundingClientRect().top-box.clientHeight/2;
      }
      $("#surrounding span").textContent="已定位 "+r.at.slice(11)+" · "+r.source;
      $("#surrounding").hidden=false;
    }
    if(e.target.closest("#filter-current")) {
      detail.element.close();
      only=flowKey(r);
      $("#only-flow span").textContent=(r.run?"管家任务":r.trace?"群回复":"本次操作")+" · "+flow(r);
      $("#only-flow").hidden=false;
      source.value=scope.value=input.value="";
      level="all";filters();
    }
  });
  function leaveFlow() {only=""; $("#only-flow").hidden=true;}
  $("#end-flow").onclick=()=>{leaveFlow(); filters();};
  function leaveAround() {
    around=null; $("#surrounding").hidden=true;
    box.querySelector(".log-located")?.classList.remove("log-located");
  }
  $("#restore-filter").onclick=()=>{
    if(!around) return;
    const prior=around;
    only=prior.only; $("#only-flow").hidden=!only;
    source.value=prior.source;scope.value=prior.scope;level=prior.level;input.value=prior.term;
    if(source.value!==prior.source || scope.value!==prior.scope) {
      notify("原筛选范围已经变化，请重新选择。");
    }
    setFollow(false);
    filters();
    unfilteredPoint=prior.unfilteredPoint;
    restorePoint(prior.point);setFollow(prior.follow);
  };

  function link(r) {
    const q="?account="+r.account+"&room="+r.room;
    if (r.run && r.room) {
      const job="/govern"+q+"&run="+encodeURIComponent(r.run);
      return Number.isSafeInteger(r.step) && r.step>0 ?
        [job+"&step="+r.step,"定位第 "+r.step+" 步"] : [job,"查看任务"];
    }
    if (r.trace && r.room && r.metrics["追踪"]==="已保存")
      return ["/context/"+encodeURIComponent(r.trace)+q,"查看本轮上下文"];
    if (r.source==="巡检" && r.level!=="INFO") return ["/ops#checks","查看巡检明细"];
    return null;
  }
  function lineHtml(r,prev) {
    const group=groupName(r),dest=link(r),level=r.level.toLowerCase();
    const day=r.at.slice(0,10);
    const tags=Object.entries(r.metrics).map(([k,v])=>`<small>${mark(k)}<b>${mark(v)}</b></small>`).join("");
    return (prev?.at.slice(0,10)===day?"":`<div class="log-day">${day}</div>`)+`<div class="log-entry ${level}${around?.seq===r.seq?" log-located":""}" data-seq="${r.seq}">
      <time title="${r.at} · #${r.seq}">${r.at.slice(11)}</time>
      <span class="log-level">${r.level==="WARNING"?"WARN":r.level}</span>
      <button class="log-origin" aria-pressed="${source.value===r.source}" title="筛选来源 · ${esc(r.source)}" data-source="${esc(r.source)}">${mark(r.source)}</button>
      <div class="log-text"><button class="log-message" data-detail title="查看这一步的详情">${group?`<span class="log-group">${mark(group)}</span>`:""}${mark(r.message)}</button>
        ${tags?`<span class="log-metrics">${tags}</span>`:""}</div>
      <div class="line-options">${dest?`<a title="${dest[1]}" aria-label="${dest[1]}" href="${esc(dest[0])}" target="_blank" rel="noopener">${icon("external")}</a>`:""}
        <button aria-label="复制此行" title="复制此行" data-copy>${icon("copy")}</button></div>
    </div>`;
  }
  function syncSources() {
    const names=new Set(rows.map(r=>r.source));
    if(source.value) names.add(source.value);
    const values=[...names].sort((a,b)=>a.localeCompare(b,"zh"));
    if(values.join("\n")===source.dataset.options) return;
    source.dataset.options=values.join("\n");
    const active=source.value;
    source.length=1;
    values.forEach(name=>source.add(new Option(name,name)));
    source.value=active;
  }
  function setFollow(value) {
    follow=value;
    if(follow) {
      unread=0;
      unfilteredPoint=null;
      box.scrollTop=box.scrollHeight;
    }
    followButton.setAttribute("aria-pressed",String(follow));
    $("#jump-live span").textContent=unread?"有 "+num(unread)+" 条新日志":"回到最新";
    jump.hidden=follow||!shown.length;
  }
  function summary() {
    let issues=0,errors=0;
    for(const r of rows) {
      if(r.level==="INFO" || !inScope(r)) continue;
      issues++;
      if(r.level==="ERROR") errors++;
    }
    $("#issue-count").textContent=num(issues);
    $("#error-count").textContent=num(errors);
    $("#reset-filters").disabled=!narrowed();
    $("#counts").textContent="显示 "+num(shown.length)+" 行 · 缓冲 "+num(meta?.count||0)+" / "+num(meta?.capacity||2000);
    $("#restore-lines").hidden=!exclude;
    $("#earlier").hidden=!!exclude || !meta || rows.length>=meta.count;
    $("#copy-shown").disabled=$("#export-shown").disabled=!shown.length;
    $("#clear-shown").disabled=!rows.length||exclude===rows.at(-1)?.seq;
    const empty=$("#stream-empty");
    empty.hidden=!!shown.length;
    const filtered=only||source.value||scope.value||term||level!=="all";
    empty.querySelector("strong").textContent=filtered?"没有符合条件的日志":"等待新日志";
    empty.querySelector("p").textContent=filtered?"可调整来源或关键词。":exclude?"清屏未删除记录，可恢复当前缓冲。":"点击「巡检」查看本机检查过程。";
    $("#show-all").hidden=!filtered;
  }
  // Anchor on the first visible sequence, not the scroll height. A refreshed
  // buffer can prepend earlier messages and evict older ones at the same time.
  function readingPoint() {
    if(follow || !shown.length) return null;
    const top=box.getBoundingClientRect().top;
    const lines=box.querySelectorAll(".log-entry");
    let lo=0,hi=lines.length;
    while(lo<hi) {
      const m=(lo+hi)>>1;
      if(lines[m].getBoundingClientRect().bottom<=top) lo=m+1;
      else hi=m;
    }
    return lines[lo] && {seq:shown[lo].seq, offset:lines[lo].getBoundingClientRect().top-top};
  }
  function restorePoint(point) {
    if(!point || !shown.length) return;
    const row=shown.find(r=>r.seq>=point.seq);
    if(!row) {box.scrollTop=box.scrollHeight;return;}
    const line=box.querySelector('[data-seq="'+row.seq+'"]');
    const offset=row.seq===point.seq ? point.offset : 0;
    box.scrollTop+=line.getBoundingClientRect().top-box.getBoundingClientRect().top-offset;
  }
  function render(point=readingPoint()) {
    shown=rows.filter(matches);
    box.innerHTML=shown.map((r,i)=>lineHtml(r,shown[i-1])).join("");
    unread=0;
    summary(); restorePoint(point); setFollow(follow);
  }
  function notify(text) {
    $("#stream-note span").textContent=text;
    $("#stream-note").hidden=false;
  }
  function commit(data,replace=false) {
    const reset=data.reset || (meta && meta.instance!==data.instance);
    if(replace && !reset && cursor===data.cursor && rows.length===data.items.length) return;
    if (reset) {
      exclude=0;unfilteredPoint=null;leaveFlow();leaveAround();
      if (detail.element.open) detail.element.close();
      notify("Studio 进程已重新启动，正在显示新进程的记录。");
    } else if(data.missed) notify("早期日志已移出服务端缓冲，缺少 "+num(data.missed)+" 行。");
    if(replace||reset) {cache.clear(); rows=[];}
    const batch=[];
    startClock=data.started;
    meta=data;cursor=data.cursor;
    $("#process-name").textContent="Studio · PID "+data.pid;
    timeLabel();
    for (const item of data.items) {
      if (cache.has(item.seq)) continue;
      item.at=clock.format(new Date(item.ts));
      cache.set(item.seq,item);
      rows.push(item);batch.push(item);
    }
    if (replace||reset) {syncSources();return render(reset ? null : readingPoint());}
    const expired=rows.length-data.capacity;
    const point=expired>0 ? readingPoint() : null;
    if(expired>0) {
      rows.splice(0,expired).forEach(r=>cache.delete(r.seq));
      while(shown.length && !cache.has(shown[0].seq)) {
        if(box.firstElementChild?.classList.contains("log-day")) box.firstElementChild.remove();
        box.firstElementChild?.remove();
        shown.shift();
      }
      if(around && !cache.has(around.seq)) {
        $("#surrounding span").textContent="定位的日志已移出缓冲";
      }
      if(shown.length && box.firstElementChild?.classList.contains("log-entry"))
        box.insertAdjacentHTML("afterbegin",`<div class="log-day">${shown[0].at.slice(0,10)}</div>`);
    }
    syncSources();
    const selected=batch.filter(matches);
    let html="";
    for (const r of selected) {
      html+=lineHtml(r,shown.at(-1));
      shown.push(r);
    }
    if(html) box.insertAdjacentHTML("beforeend",html);
    if(!follow) unread+=selected.length;
    summary(); restorePoint(point); setFollow(follow);
  }

  function timeLabel() {
    if(!startClock) return;
    const s=Math.max(0,Math.floor((Date.now()-startClock)/1000));
    $("#connected-since").textContent="已运行 "+(s>=3600?Math.floor(s/3600)+" 时 ":"")+
      (s>=60?Math.floor(s/60)%60+" 分 ":"")+s%60+" 秒";
  }
  function status(state,label) {
    $(".stream-status").dataset.state=state;
    $("#connection").textContent=label;
  }
  function stop() {
    clearTimeout(retry); clearInterval(watch);
    if(stream) stream.close();
    stream=null;
  }
  function active() { return live && !leaving && !document.hidden; }
  function connect() {
    stop();
    if(!active()||loading) return;
    if (!window.EventSource) {
      status("offline","浏览器不支持实时推送");
      loadTail(); return;
    }
    status("pending",cursor?"正在续接":"正在连接");
    const s=stream=new EventSource("/api/logs/stream"+(cursor?"?after="+encodeURIComponent(cursor):""));
    const received=()=>{
      lastAt=Date.now(); status("open","已连接 · 实时");
    };
    lastAt=Date.now();
    s.onmessage=e=>{
      if(s!==stream)return;
      try{commit(JSON.parse(e.data));received();}
      catch{stop();status("offline","数据异常，正在重连");retry=setTimeout(connect,2400);}
    };
    s.addEventListener("heartbeat",()=>{ if(s===stream)received(); });
    s.onerror=()=>{
      if(s!==stream)return;
      status("offline","连接中断，正在重连");
      if(s.readyState===EventSource.CLOSED) {
        stop();
        retry=setTimeout(connect,3600);
      }
    };
    watch=setInterval(()=>{if(Date.now()-lastAt>32000)connect();},5000);
  }
  async function loadTail() {
    if(loading) return;
    loading=true;
    $("#reload-logs").disabled=$("#earlier").disabled=true;
    stop();
    status("pending","刷新中");
    try {
      const data=await AdminUI.api("/api/logs?limit=2000");
      commit(data,true);
      if(!live) status("pending","已暂停");
      else if(!window.EventSource) status("pending","仅手动刷新");
    } catch(err) {
      status("offline","读取失败");
      notify("读取本机日志失败，请检查管理台连接或刷新页面。");
      if(window.EventSource&&active())retry=setTimeout(connect,2500);
      return;
    } finally {
      loading=false;
      $("#reload-logs").disabled=$("#earlier").disabled=false;
    }
    if(window.EventSource&&active())connect();
  }
  async function scopeLabels() {
    try {
      const result=await request("/api/studio/groups",{});
      const options=JSON.stringify(result.groups.map(g=>[groupKey(g),g.owner,g.name]));
      scope.disabled=false;
      if(knownScopes===options) return;
      knownScopes=options;
      accounts.clear();groups.clear();
      const before=scope.value;
      scope.length=1;
      for (const g of result.groups) {
        accounts.set(g.account,g.owner||"账号 "+g.account);
        groups.set(groupKey(g),g.name||"群 "+g.room);
        scope.add(new Option((g.owner||"账号 "+g.account)+" · "+(g.name||"群 "+g.room),groupKey(g)));
      }
      scope.value=groups.has(before)?before:"";
      if(rows.length) render();
    } catch {scope.disabled=true;}
  }
  function filters(keepAround=false) {
    if(around && keepAround!==true)leaveAround();
    clearTimeout(filterTimer);
    $$("[data-level]").forEach(v=>v.setAttribute("aria-pressed",String(v.dataset.level===level)));
    term=input.value.trim().toLowerCase();
    pattern=term?new RegExp("("+term.replace(/[.*+?^${}()|[\]\\]/g,"\\$&")+")","iu"):null;
    if(narrowed()) {
      unfilteredPoint ??= readingPoint();
      render();
    } else {
      render(unfilteredPoint || readingPoint());
      unfilteredPoint=null;
    }
  }
  async function copy(text) {
    try {await navigator.clipboard.writeText(text);toast("已复制日志");}
    catch {toast("无法访问剪贴板，可选中内容复制或导出文本。");}
  }
  toggle.onclick=()=>{
    live=!live;
    toggle.setAttribute("aria-pressed",String(live));
    toggle.lastElementChild.textContent=live?"暂停":"继续";
    toggle.title=live?"暂停接收日志，恢复时从上次位置补齐":"继续接收日志";
    if(live) connect();
    else { stop(); status("pending","已暂停"); }
  };
  $("#check-now").onclick=async e=>{
    const btn=e.currentTarget;
    btn.disabled=true;
    try {
      const result=await request("/api/logs/check",{});
      const info=result.verified_fts?" · 已比对 "+result.verified_fts+" 张全文表":"";
      const label=!result.ok?"巡检发现问题":result.warning_count?"巡检有 "+result.warning_count+" 条提醒":"巡检通过";
      toast(label+info+" · "+num(result.duration_ms)+" ms"+(!live?"，继续接收后可查看":""));
    } catch(err) {toast(err.message);}
    finally {btn.disabled=false;}
  };
  $("#levels").onclick=e=>{
    const btn=e.target.closest("button");
    if(btn) { level=btn.dataset.level; filters(); }
  };
  input.oninput=e=>{clearTimeout(filterTimer);if(!e.isComposing)filterTimer=setTimeout(filters,120);};
  input.onkeydown=e=>{if(!e.isComposing && e.key==="Enter")filters();};
  source.onchange=scope.onchange=filters;
  $("#show-all").onclick=$("#reset-filters").onclick=()=>{leaveFlow();source.value=scope.value=input.value="";level="all";filters();};
  $("#dismiss-note").onclick=()=>{$("#stream-note").hidden=true;};
  $("#reload-logs").onclick=$("#earlier").onclick=loadTail;
  $("#clear-shown").onclick=()=>{leaveAround();exclude=rows.at(-1)?.seq||0;render();};
  $("#restore-lines").onclick=()=>{exclude=0;render();};
  $("#copy-shown").onclick=()=>copy(shown.map(line).join("\n"));
  $("#export-shown").onclick=()=>{
    const link=document.createElement("a");
    const url=URL.createObjectURL(new Blob(["\ufeff",shown.map(line).join("\r\n")],{type:"text/plain;charset=utf-8"}));
    link.href=url; link.download="studio-"+clock.format(new Date()).replace(/[^\d]/g,"")+".log";
    link.click(); setTimeout(()=>URL.revokeObjectURL(url),4000);
  };
  box.onclick=e=>{
    const row=e.target.closest("[data-seq]");
    if(row && e.target.closest("[data-detail],time,.log-metrics,.log-level")) showDetails(cache.get(Number(row.dataset.seq)));
    const src=e.target.closest("[data-source]");
    if(src) {source.value=source.value===src.dataset.source?"":src.dataset.source; filters();}
    const btn=e.target.closest("[data-copy]");
    if(btn) {const r=cache.get(Number(btn.closest("[data-seq]").dataset.seq));if(r)copy(line(r));}
  };
  followButton.onclick=()=>setFollow(!follow);
  jump.onclick=()=>setFollow(true);
  box.addEventListener("scroll",()=>{
    const gap=box.scrollHeight-box.scrollTop-box.clientHeight;
    if(follow && gap>28) setFollow(false);
    else if(!follow && gap<3 && box.scrollTop>0 && unread) setFollow(true);
  },{passive:true});
  document.addEventListener("visibilitychange",()=>{if(active())connect();else stop();});
  window.addEventListener("pagehide",()=>{leaving=true; stop();});
  window.addEventListener("pageshow",e=>{if(e.persisted){leaving=false;connect();scopeLabels();}});
  setInterval(timeLabel,1000);
  scopeLabels();connect();
})();
