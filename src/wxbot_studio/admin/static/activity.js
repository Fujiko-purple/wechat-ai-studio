(() => {
  "use strict";
  const {$, $$, esc, icon, num, ms, date, request, field, toast, dialog} = StudioConsole;
  const dlg = dialog($("#activity-dialog"));
  const mode = $("#activity-view").dataset.mode, usage = mode === "usage";
  const kind = {turn:"群回复",govern:"知识管家",summary:"成员动态",memo:"滚动备忘",trial:"人设试聊",lab:"检索实验",rehearsal:"群聊预演",profile:"账号设置",audit:"知识变更",task:"后台任务",other:"其他调用"};
  const purpose = {...kind,router:"检索规划",reply:"主回复"};
  const icons = {turn:"records",govern:"bot",summary:"group",memo:"records",trial:"persona",lab:"lab",rehearsal:"activity",profile:"models",audit:"stack",task:"activity",other:"trace"};
  const states = {completed:"已完成",failed:"失败",unknown:"状态未知",running:"进行中",partial:"部分完成",cancelled:"已取消",skipped:"未发送"};
  const tones = {completed:"good",failed:"bad",running:"info",partial:"warn"};
  const origin = {ledger:"用量表",trace:"单轮追踪",legacy:"历史追踪",event:"管家步骤",trial:"试验记录",summary:"历史汇总"};
  const labels = {turn:"查看上下文",govern:"查看任务",summary:"查看任务",memo:"查看滚动备忘",trial:"人设设置",lab:"打开检索实验室",rehearsal:"打开群聊预演",profile:"查看设置",audit:"来源追溯",task:"运行状态"};
  const relatedPath = $("#related").getAttribute("href");
  const params = new URLSearchParams(location.search);
  const badge = key => `<span class="console-small ${tones[key] || ""}">${states[key]||states.unknown}</span>`;
  const fraction = (part,total) => total ? (part*100/total).toFixed(1)+"%" : "—";
  const names = (r) => [r.model||"模型未记录",r.provider].filter(Boolean).join(" · ");
  function jumpToStep(item,row) {
    return item.href?.startsWith("/govern?") && row?.source==="event" && Number.isSafeInteger(row.seq) && row.seq>0 ?
      `<a class="text-link" href="${esc(item.href)}&amp;step=${row.seq}">定位第 ${row.seq} 步 ${icon("arrow")}</a>` : "";
  }
  function endpoint(r) {
    if (!r.href) return "";
    const row=usage?r.rows[0]:null;
    const stage=r.kind==="turn" && ["router","reply"].includes(row?.purpose)?"#"+row.purpose:"";
    return jumpToStep(r,row) || `<a class="text-link" href="${esc(r.href)}${stage}">${labels[r.kind]||"查看详情"} ${icon("arrow")}</a>`;
  }
  const scope = $("#activity-scope");
  const filter = $("#activity-filter");
  const period = $("#period");
  const search = $("#activity-search");
  const order = $("#order");
  const stateFilter = $("#state-filter");
  const modelFilter = $("#model-filter");
  const failedOnly = $("#failed-only");
  const traceSupport = $("#activity-view").hasAttribute("data-traces");
  const addDays = (d,n) => new Date(Date.parse(d+"T00:00:00Z")+n*86400000).toISOString().slice(0,10);
  const groupKey = o => o.account + (o.room ? "."+o.room : "");
  let scopeValue = params.get("account") ? groupKey({account:params.get("account"),room:params.get("room")}) : "";
  let model = params.get("model") || "",provider = params.get("provider") || "";
  let page = Math.max(1, Number(params.get("page"))||1), sequence = 0;
  let measure = "total", grouping = "purposes", data, latest, inflight = false, timer;

  function resetControls() {
    clearTimeout(timer);
    scopeValue = model = provider = "";
    if (modelFilter) modelFilter.open=false;
    period.value = "all";
    stateFilter.value = "";
    $("#kind") ? $("#kind").value="" : $("#purpose").value="";
    order.value = "time";
    search.value = "";
    $("#start").value = $("#end").value = "";
    load(1);
  }

  function query() {
    const [account,room] = scopeValue.split(".").map(Number);
    const today = data?.today || new Date().toLocaleDateString("sv-SE",{timeZone:"Asia/Shanghai"});
    const payload = {mode, page, status:stateFilter.value, order:order.value, search:search.value.trim()};
    if (account) payload.account=account;
    if (room) payload.room=room;
    if (usage) Object.assign(payload,{model,provider,purpose:$("#purpose").value});
    else payload.kind=$("#kind").value;
    $("#custom-dates").hidden = period.value !== "custom";
    if (period.value === "custom") {
      payload.start=$("#start").value;
      payload.end=$("#end").value;
    } else if (period.value !== "all") {
      payload.end=today;
      payload.start=period.value==="today" ? today : addDays(today,1-Number(period.value));
    }
    return payload;
  }

  function controls() {
    const a = latest.account, g = latest.room;
    const options = data.accounts.map(item=>{
      const rooms=data.groups.filter(gr=>gr.account===item.id);
      return `<optgroup label="${esc(item.name)}"><option value="${item.id}">${esc(item.name)} · 全账号</option>
        ${rooms.map(gr=>`<option value="${groupKey(gr)}">${esc(gr.name)}</option>`).join("")}</optgroup>`;
    });
    scope.innerHTML = '<option value="">所有账号与群</option>'+options.join("");
    scope.value=scopeValue;
    const label = scope.selectedOptions[0]?.textContent || "所有账号与群";
    $("#scope-label").textContent = $("#mobile-group").textContent = label;
    if (usage) {
      const models = [...new Set([...data.models,model].filter(Boolean))];
      $("#model").innerHTML = '<option value="">所有模型</option>'+models.map(m=>`<option value="${esc(m)}">${esc(m)}</option>`).join("");
      $("#model").value=model;
      const providers = [...new Set([...data.providers,provider].filter(Boolean))];
      $("#provider").innerHTML = '<option value="">所有服务</option>'+providers.map(m=>`<option value="${esc(m)}">${esc(m)}</option>`).join("");
      $("#provider").value=provider;
      const caption=[model,provider].filter(Boolean).join(" · ") || "模型与服务";
      modelFilter.querySelector("summary span").textContent=caption;
      modelFilter.querySelector("summary").title=caption;
      modelFilter.classList.toggle("filtered",Boolean(model||provider));
      $("#reset-model").disabled=!model&&!provider;
    }
    const shared = new URLSearchParams();
    if (a) shared.set("account",a);
    if (g) shared.set("room",g);
    if (period.value!=="all") shared.set("period",period.value);
    if (period.value==="custom") {
      if (latest.start) shared.set("start",latest.start);
      if (latest.end) shared.set("end",latest.end);
    }
    const target = relatedPath;
    $("#related").href=target+(shared.size?"?"+shared:"");
    for (const key of ["kind","status","purpose","model","provider","order","page"]) {
      if (latest[key] && !["time",1].includes(latest[key])) shared.set(key,latest[key]);
    }
    // Free text may be sensitive. Do not persist it in the address bar.
    history.replaceState(null,"",location.pathname+(shared.size?"?"+shared:""));
  }

  function scopeName(r) {
    const account = data.accounts.find(v=>v.id===r.account);
    const group = data.groups.find(v=>v.room===r.room && (!r.account || v.account===r.account));
    return [account?.name,group?.name].filter(Boolean).join(" / ") || "全库";
  }

  function totals() {
    const s=data.summary;
    const span=data.first ? data.first + (data.first===data.last?"":" 至 "+data.last) : "暂无记录";
    $("#activity-since").textContent=span + " · "+date(Date.now()).slice(11)+" 更新";
    const tile = (name,number,desc,symbol,tone="")=>`<div class="activity-metric ${tone}">
      <small>${icon(symbol)}${name}</small><strong>${number}</strong><span>${desc}</span></div>`;
    const info = usage ? [
      tile("已报告 token",s.measured ? num(s.total):"—",s.unsplit ? num(s.unsplit)+" 未拆分输入输出" : "不含估算与未报告","usage","accent"),
      tile("输入 token",s.measured && s.unsplit < s.total ? num(s.input):"—","占已报告用量 "+fraction(s.input,s.total),"enter"),
      tile("输出 token",s.measured && s.unsplit < s.total ? num(s.output):"—","占已报告用量 "+fraction(s.output,s.total),"spark"),
      tile("模型请求",num(s.calls),s.failed?num(s.failed)+" 次失败":"仅统计实际尝试","models",s.failed?"has-failures":"")
    ] : [
      tile("运行记录",num(data.found),num(data.kinds.turn||0)+" 轮群回复","logs","accent"),
      tile("已完成",num(data.status.completed||0),num(data.status.running||0)+" 项进行中","check"),
      tile("失败",num(data.status.failed||0),num(data.status.partial||0)+" 项部分完成","warning",data.status.failed?"attention":""),
      tile("模型请求",num(s.calls),s.measured?num(s.total)+" 已报告 token":"暂无已报告用量","usage")
    ];
    $("#numbers").innerHTML=`<div class="metric-line console-card">${info.join("")}</div>`+
      (s.estimated||s.unknown?`<p class="metric-note">另有 ${[s.estimated?num(s.estimated)+" 估算 token":"",s.unknown?num(s.unknown)+" 次用量未知":""].filter(Boolean).join(" 和 ")}，未算入已报告用量。</p>`:"");
    if (usage) {
      $(".usage-distribution").hidden = data.found===0;
      if (data.found) draw();
    }
  }

  function series() {
    const days = data.days;
    if (!days.length) return [];
    const range = (Date.parse(data.last)-Date.parse(data.first))/86400000;
    const unit = range < 32 ? 10 : range < 730 ? 7 : 4;
    const bins = new Map();
    for (const row of days) {
      const k=row.day.slice(0,unit);
      if (!bins.has(k)) bins.set(k,{date:k,calls:0,input:0,output:0,unsplit:0,total:0});
      const bin=bins.get(k);
      for (const field of ["calls","input","output","unsplit","total"]) bin[field]+=row[field];
    }
    const result=[];
    for (let at=data.first;at<=data.last && result.length<36;) {
      const key=at.slice(0,unit);
      result.push(bins.get(key)||{date:key,calls:0,input:0,output:0,unsplit:0,total:0});
      if (key===data.last.slice(0,unit)) break;
      if (unit===10) at=addDays(at,1);
      else if (unit===7) at=addDays(key+"-01",32).slice(0,7)+"-01";
      else at=(Number(key)+1)+"-01-01";
    }
    return result;
  }

  function draw() {
    const bins=series();
    const calls=measure==="calls", peak=Math.max(0,...bins.map(row=>row[measure])), max=Math.max(1,peak);
    $("#chart-heading").textContent=(calls?"调用":"用量")+({4:"年度",7:"月度"}[bins[0]?.date.length]||"")+"趋势";
    $("#breakdown-heading").textContent=calls?"调用分布":"用量分布";
    const colors={input:"var(--usage-blue)",output:"var(--usage-green)",unsplit:"var(--usage-grey)",calls:"var(--usage-blue)"};
    const bars=bins.map((row,i)=>{
      let end=100;
      const rects=(calls?["calls"]:["input","output","unsplit"]).map(k=>{
        const h=row[k]*100/max;
        end-=h;
        return `<rect x="0" width="100" y="${end}" height="${h}" fill="${colors[k]}"/>`;
      }).join("");
      const desc=`${row.date} · ${num(row.calls)} 次 · ${num(row.total)} 已报告 token`;
      const tick = i%Math.ceil(bins.length/6)===0 || bins.length<=7;
      return `<button class="chart-bar" aria-label="${desc}" data-start="${row.date}" title="${desc}" data-desc="${desc}">
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">${rects}</svg>
        <small>${tick?row.date.length===4?row.date:row.date.slice(5):""}</small></button>`;
    });
    const tip=!bins.length?"时间未记录":!peak&&!calls?"暂无已报告用量，可切换到调用次数":
      "最高 "+num(peak)+(calls?" 次":" token")+" · 点柱形筛选明细";
    $("#usage-chart").innerHTML=`<small class="chart-tip">${tip}</small><div class="chart-bars">${bars.join("")}</div>`;
    $("#legend").innerHTML=calls ? '<small>每次实际模型请求计一次</small>' :
      '<span>输入</span><span>输出</span>'+(data.summary.unsplit?'<span>未拆分</span>':"");
    const entries=[...data[grouping]].sort((a,b)=>b[measure]-a[measure]);
    $("#breakdown").innerHTML=entries.map((entry,i)=>{
      const label = entry.purpose ? purpose[entry.purpose] : names(entry);
      return `<button data-segment="${i}" ${!entry.purpose&&!entry.model?"disabled":""}>
        <span title="${esc(label)}">${esc(label)}</span>
        <b>${num(entry[measure])}</b><progress max="${data.summary[measure]||1}" value="${entry[measure]}"></progress>
        <small>${fraction(entry[measure],data.summary[measure])}</small>
      </button>`;
    }).join("");
    $$("[data-segment]").forEach((el,i)=>el.onclick=()=>{
      const entry=entries[i];
      if (entry.purpose) $("#purpose").value=entry.purpose;
      else {model=entry.model; provider=entry.provider;}
      load(1);
    });
    $$(".chart-bar").forEach(el=>{
      el.onfocus=el.onmouseenter=()=>$(".chart-tip").textContent=el.dataset.desc;
      el.onblur=el.onmouseleave=()=>$(".chart-tip").textContent=tip;
      el.onclick=()=>{
        const d=el.dataset.start;
        period.value="custom";
        $("#start").value=d.length===10?d:d.length===7?d+"-01":d+"-01-01";
        $("#end").value=d.length===10?d:d.length===7?addDays(addDays(d+"-01",32).slice(0,7)+"-01",-1):d+"-12-31";
        // A chart bin must narrow the current range, including partial months.
        if (latest.start && $("#start").value < latest.start) $("#start").value=latest.start;
        if (latest.end && $("#end").value > latest.end) $("#end").value=latest.end;
        load(1);
      };
    });
  }

  function showRecord(i) {
    const item=data.rows[i];
    const s=item.totals;
    const panel=item.rows.map((row,j)=>`<div class="attempt-entry">
        <div><b>${row.calls>1 ? num(row.calls)+" 次合计" : "第 "+(item.position||j+1)+" 项"} · ${purpose[row.purpose]}</b> ${badge(row.status)}</div>
        <div>${esc(names(row))}</div>
        <small>${origin[row.source]} · ${ms(row.elapsed)}${row.reason ? " · "+esc(row.reason) : ""}${row.seq ? " · 步骤 "+row.seq : ""}</small>
        <small>${!row.calls ? "已跳过，不计入调用" : row.total==null ? "用量未报告" :
          `输入 ${num(row.input)} · 输出 ${num(row.output)} · ${row.estimated?"估算":"合计"} ${num(row.total)} token`}</small>
        ${usage?"":jumpToStep(item,row)}
      </div>`).join("");
    const summary=item.rows.some(r=>r.source==="summary");
    const trace=traceSupport && item.kind==="turn" && item.href?.startsWith("/context/") &&
      ![".",".."].includes(item.id) && item.id && !/[\\/]/.test(item.id)
      ? `<a class="text-link" href="/traces/${encodeURIComponent(item.id)}">调用追踪 ${icon("arrow")}</a>`:"";
    dlg.show(item.title, `<p>${esc(scopeName(item))}　·　${date(item.at)}</p>
      <p><span class="mono">${esc(item.id)}</span>　${badge(item.task_status||item.status)} ${usage?"任务状态":""}</p>
      ${item.detail?`<p class="task-text">${esc(item.detail)}</p>`:""}
      ${summary?'<p class="notice-bar">这条记录仅保存了任务合计，无法核对每次调用的状态与用量。</p>':""}
      ${panel ? `<h3>${usage?"调用信息":"模型调用"} · ${s.calls} 次${s.skipped?" · 跳过 "+s.skipped+" 项":""}</h3>${panel}` :
         '<p class="task-text">这项操作没有模型调用记录。</p>'}`,
      '<button class="btn" data-close>关闭</button>'+trace+endpoint(item));
  }

  function rowLink(r,i) {
    const clock=date(r.at);
    return `<article class="event-row${r.status==="failed"?" call-failed":""}">
      <span class="event-icon">${icon(icons[r.kind]||"file")}</span>
      <div class="event-main">
        <button data-show="${i}">${esc(r.title)} ${badge(r.status)}</button>
        <small>${esc(scopeName(r))}${r.detail?" · "+esc(r.detail):""}</small>
      </div>
      <div class="event-info"><time>${clock}</time><small>${[
        r.totals.calls?num(r.totals.calls)+" 次模型":"",
        r.tools?num(r.tools)+" 次工具":"",
        r.totals.measured?num(r.totals.total)+" token":"",
        r.elapsed!=null?ms(r.elapsed):""
      ].filter(Boolean).join(" · ")||kind[r.kind]}</small></div>
      <div>${endpoint(r)||`<button class="text-link" data-show="${i}">查看详情</button>`}</div>
    </article>`;
  }

  function useRow(r,i) {
    const m=r.rows[0];
    const summary=m.source==="summary";
    return `<button class="usage-row${m.status==="failed"?" call-failed":""}" data-show="${i}">
      <span class="use-name"><strong>${purpose[m.purpose]}</strong>
        <small title="${esc(scopeName(r))}">${esc(scopeName(r))}</small></span>
      <span class="use-model"><strong title="${esc(m.model)}">${esc(m.model)||"未记录模型"}</strong>
        <small title="${esc(m.provider)||origin[m.source]} · ${date(r.at)}">${esc(m.provider)||origin[m.source]} · ${date(r.at)}</small></span>
      <span class="token-line"><small>输入 / 输出</small>${num(m.input)} / ${num(m.output)}</span>
      <span class="bill-total">${m.estimated?"约 ":""}${num(m.total)}
        <small>${summary?num(m.calls)+" 次合计":m.total==null?"用量未知":"token"}</small></span>
      <span class="use-state">${summary?'<span class="console-small info">历史汇总</span>':badge(m.status)}
        <small>${m.elapsed!=null?ms(m.elapsed):""}</small></span>${icon("next")}
    </button>`;
  }

  function rows() {
    failedOnly.setAttribute("aria-pressed",String(latest.status==="failed"));
    failedOnly.textContent=latest.status==="failed"?"取消只看失败":"只看失败";
    $("#result-count").textContent="· "+num(data.found)+" 条";
    $("#activity-list").hidden=false;
    const header=`<div class="usage-row table-labels"><span>用途 / 范围</span><span>模型 / 时间</span><span>输入 / 输出</span><span>用量</span><span>状态</span></div>`;
    $("#records-body").innerHTML=data.found ?
      ((usage?header:"")+data.rows.map(usage?useRow:rowLink).join("")) :
      `<div class="console-blank">${icon(usage?"usage":"logs")}<h3>当前条件下没有${usage?"模型用量":"运行记录"}</h3>
        <p>可调整时间或切换到其他账号。仅显示 Studio 已记录的活动。</p><button class="btn" id="view-all">查看全部记录</button></div>`;
    if ($("#view-all")) $("#view-all").onclick=resetControls;
    const pages=Math.ceil(data.found/data.page_size);
    $("#pages").hidden=pages<=1;
    $("#pages").innerHTML=`<button class="btn" data-page="${data.page-1}" ${data.page<=1?"disabled":""}>上一页</button>
      <small>第 ${data.page} / ${pages} 页</small>
      <button class="btn" data-page="${data.page+1}" ${data.page>=pages?"disabled":""}>下一页</button>`;
  }

  async function load(n,auto=false) {
    const version=++sequence;
    page=n;
    inflight=true;
    $("#sync").disabled=true;
    const q=query();
    const sameScope = latest && latest.account===q.account && latest.room===q.room;
    if (latest && !sameScope) {
      data=latest=null;
      $("#numbers").replaceChildren();
      $("#records-body").replaceChildren();
      if (usage) $(".usage-distribution").hidden=true;
      $("#activity-list").hidden=true;
      $("#activity-since").textContent="正在读取所选范围…";
    }
    field($("#activity-error"),"");
    try {
      const result=await request("/api/activity",q);
      if (sequence!==version) return;
      data=result;page=result.page;
      latest={...q,page};
      controls();
      totals();
      rows();
    } catch (error) {
      if (sequence!==version) return;
      const keep = sameScope && data && (!error.status || error.status>=500) &&
        JSON.stringify(q)===JSON.stringify(latest);
      if (!keep) {
        data=latest=null;
        $("#numbers").replaceChildren();
        $("#records-body").replaceChildren();
        if (usage) $(".usage-distribution").hidden=true;
        $("#activity-list").hidden=true;
        $("#activity-since").textContent="本次未能更新";
      }
      field($("#activity-error"),error.message+(keep?" 仍显示上次结果。":"")+(auto?" 自动刷新已暂停。":""));
      if ($("#auto-sync")) $("#auto-sync").checked=false;
    } finally {
      if (version===sequence) {$("#activity-view").removeAttribute("data-initial");$("#sync").disabled=false;inflight=false;}
    }
  }
  $("#records-body").onclick=e=>{
    const el=e.target.closest("[data-show]");
    if (el) showRecord(Number(el.dataset.show));
  };
  $("#pages").onclick=e=>{
    const el=e.target.closest("[data-page]");
    if (!el || el.disabled) return;
    load(Number(el.dataset.page)).then(()=>$("#activity-list").scrollIntoView({block:"start"}));
  };
  function bindSwitch(selector,fn) {
    $$(selector).forEach(el=>el.onclick=()=>{
      $$(selector).forEach(other=>other.setAttribute("aria-pressed",String(el===other)));
      fn(el);
      draw();
    });
  }
  bindSwitch("[data-by]",el=>grouping=el.dataset.by);
  bindSwitch("[data-measure]",el=>measure=el.dataset.measure);
  filter.onchange=e=>{
    if (e.target===search) return;
    if (e.target===scope) scopeValue=scope.value;
    if (e.target.id==="model") {model=e.target.value;provider="";}
    if (e.target.id==="provider") provider=e.target.value;
    if (e.target===period && period.value==="custom") {
      $("#custom-dates").hidden=false;
      $("#start").focus();
      return;
    }
    load(1);
  };
  filter.onsubmit=e=>{e.preventDefault(); clearTimeout(timer);load(1);};
  filter.onreset=e=>{e.preventDefault();resetControls();};
  order.onchange=()=>load(1);
  failedOnly.onclick=()=>{
    stateFilter.value=stateFilter.value==="failed"?"":"failed";
    load(1);
  };
  if (modelFilter) {
    $("#reset-model").onclick=()=>{
      model=provider="";
      modelFilter.open=false;
      load(1);
    };
    document.addEventListener("click",event=>{
      if(!modelFilter.contains(event.target)) modelFilter.open=false;
    });
    modelFilter.addEventListener("keydown",event=>{
      if(event.key==="Escape") {
        modelFilter.open=false;
        modelFilter.querySelector("summary").focus();
      }
    });
  }
  search.oninput=e=>{clearTimeout(timer);if(!e.isComposing)timer=setTimeout(()=>load(1),330);};
  $("#sync").onclick=()=>load(page).then(()=>{if($("#activity-error").hidden)toast("记录已刷新");});
  if (!usage) {
    setInterval(()=>{
      if ($("#auto-sync").checked && !document.hidden && !$("dialog[open]") && !inflight &&
          !filter.contains(document.activeElement)) load(page,true);
    },15000);
  }
  const set=(el,k)=>{if(el && [...el.options].some(o=>o.value===params.get(k))) el.value=params.get(k);};
  set(period,"period");set($("#purpose"),"purpose");set($("#kind"),"kind");set(stateFilter,"status");set(order,"order");
  $("#start").value=params.get("start")||"";$("#end").value=params.get("end")||"";
  load(page);
})();
