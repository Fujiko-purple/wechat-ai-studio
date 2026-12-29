"use strict";
const $ = selector => document.querySelector(selector);
const content = $("#content");
const offlineGovern = AdminUI.offlineGovern;
const consoleReady = offlineGovern || !!document.querySelector('[data-profile="persona"]');
const showExamples = document.body.dataset.showExamples === "true";
const icon = id => `<svg aria-hidden="true" class="icon"><use href="#${id}"/></svg>`;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const num = n => Number.isFinite(n) ? n.toLocaleString("zh-CN") : "—";
const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", month:"2-digit", day:"2-digit",
  hour:"2-digit", minute:"2-digit", hour12:false});
function when(value) {
  const d = new Date(value);
  return value && Number.isFinite(+d) ? clock.format(d) : "未记录";
}
const day = t => new Date(t).toISOString().slice(5,10).replace("-", "/");
const pages = {home:"工作台", records:"上下文", lab:"检索实验室"};
const kinds = {chapter:"章节", member:"成员", entity:"词条", work:"作品", meme:"群梗", episode:"事件", record:"通用记录"};
const colors = ["#3475ea","#20a791","#eca34e","#83b5fa","#d67c9f","#9685d7","#61738d"];
const empty = text => `<p class="empty">${esc(text)}</p>`;
const statusBadge = status => {
  const label = {completed:"已生成",failed:"失败",running:"进行中",started:"进行中",cancelled:"已跳过",skipped:"已跳过",blocked:"已拦截"}[status];
  return `<span class="badge ${status==="completed" ? "positive" : status==="failed" ? "record-failed" : ""}">${esc(label || status)}</span>`;
};
const traceHref = id => "#records/" + encodeURIComponent(id);
const initial = row => `<span class="avatar">${esc(Array.from(row.sender)[0])}</span>`;
const short = (s, limit) => s.length > limit ? s.slice(0, limit) + "…" : s;
let groups = [], group, available = false, overview, generation = 0;
let query = "", recordDay = "", recordStatus = "", page = 1, record, draft = "", anchor, result, recent = 0, tab = "selected";
let current = "home", pending, listScroll = 0;
let compareViews = false, variant = "base";

async function api(action, body = {}) {
  const resp = await fetch("/api/studio/" + action, {
    method:"POST", headers:{"Content-Type":"application/json", "x-csrf-token":$('meta[name="csrf-token"]').content},
    body:JSON.stringify({account:group?.account, room:group?.room, ...body}), cache:"no-store"
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || (resp.status === 403 ? "会话已过期，请刷新页面。" : "读取失败，请稍后再试。"));
  return data;
}

function barChart(rows) {
  const max = Math.max(1, ...rows.map(d => d.count));
  const unit = 10 ** Math.floor(Math.log10(max));
  const top = Math.ceil(max / unit) * unit;
  return `<svg class="chart" viewBox="0 0 532 156" role="img" aria-label="归档消息趋势">
    ${[0,1,2].map(i=>`<text x="36" y="${16+i*54}" text-anchor="end">${num(top*(2-i)/2)}</text>
      <path d="M46 ${12+i*54}H530" stroke="#e5e7ef" stroke-dasharray="4 4"/>`).join("")}
    ${rows.map(({day:t,count},i)=>{
      const x = 64 + 34 * i, h = count ? Math.max(2, count / top * 108) : 0;
      return `<g><title>${day(t)}　${num(count)} 条</title>
        <rect x="${x-10}" y="${120-h}" width="20" height="${h}" rx="4" fill="${count===max?"#2563eb":"#91b9f6"}"/>
        ${i%2===0 && i<12 || i===13 ? `<text x="${x}" y="145" text-anchor="middle">${day(t)}</text>` : ""}</g>`;
    }).join("")}</svg>`;
}

function distribution(o) {
  let offset = 0;
  const list = Object.entries(o.counts).sort((a,b)=>b[1]-a[1]);
  const arcs = list.map(([,count],i)=>{
    const size = 100*count/o.knowledge;
    const arc = `<circle cx="80" cy="80" r="65" pathLength="100" stroke="${colors[i%colors.length]}" stroke-width="17" fill="none"
      stroke-dasharray="${size - Math.min(size*.12,.55)} 100" stroke-dashoffset="${-offset}" transform="rotate(-90 80 80)"/>`;
    offset += size;
    return arc;
  });
  return `<div class="distribution">
    <div class="ring"><svg aria-hidden="true" viewBox="0 0 160 160">${arcs.join("")}</svg>
      <div><strong>${num(o.knowledge)}</strong><small>知识条目</small></div>
    </div><div class="legend">${list.map(([key,n],i)=>`<div><svg width="9" height="9"><circle cx="4.5" cy="4.5" r="4.5" fill="${colors[i%colors.length]}"/></svg>
      ${esc(kinds[key] || key)} <b>${num(n)}</b></div>`).join("")}</div></div>`;
}

function suggestions() {
  if (!overview.suggestions.length) return "";
  return `<div class="suggest"><small>试试搜索</small>${overview.suggestions.map((s,i)=>
    `<button type="button" data-suggest="${i}" title="${esc(s)}">${esc(short(s, 11))}</button>`).join("")}</div>`;
}
function searchBox(lab=false) {
  return `<form id="experiment" class="searchbox">
    ${icon("search")}<input id="question" type="text" autocomplete="off" maxlength="2000" required aria-label="试查问题"
      placeholder="输入作品、人物或群友说过的话…" value="${lab ? esc(draft) : ""}">
    <button class="primary">${lab?"开始试查":"试查"} ${icon("arrow")}</button>
    </form>`;
}
function homeActivity(data,qs,knowledge) {
  if(!data) return "";
  const rooms="/rooms"+qs, views="/views"+qs;
  const cards=[
    ["records","今日消息",data.today,"条",rooms+"#messages","按北京时间统计今天已归档的消息"],
    ["group","今日发言人数",data.speakers,"人",rooms+"#members","按发言账号去重，不含当前机器人和身份未知的发言"],
    ["stack","可见知识",knowledge,"条",views,"本群可见的知识，含共享内容"],
    ["inbox","本群待审核",data.pending,"项","/inbox","本群范围内的待审和冲突提案，打开全部待审核"]
  ];
  const shortcuts=[
    ["group","查看群成员",rooms+"#members"],["lineage","知识地图","/views/map"+qs],
    ["logs","运行日志","/logs"],["book","原始资料","/originals"],
  ];
  const latest=data.task;
  const taskState={completed:"已完成",running:"进行中",queued:"排队中",failed:"失败",partial:"部分完成",cancelled:"已停止"};
  const taskLink="/govern"+qs+(latest?"&amp;run="+encodeURIComponent(latest.id):"");
  return `<div class="home-numbers">${cards.map(([glyph,title,value,unit,href,hint])=>
    `<a class="panel" href="${href}" title="${hint}"><span>${icon(glyph)} ${title}${icon("next")}</span>
      <strong${glyph==="inbox" && value?' class="home-pending"':""}>${num(value)}</strong> <small>${unit}</small></a>`).join("")}</div>
    <div class="home-overview">
      <section class="panel home-messages">
        <div class="heading"><h2>最近消息</h2><a class="link" href="${rooms}#messages">全部消息 ${icon("arrow")}</a></div>
        ${data.latest.map(item=>`<div class="home-line${item.own?" own":""}">
          <b>${esc(item.sender)}</b><time>${when(item.at)}</time><span>${esc(item.text)}</span></div>`).join("") || empty("本群暂无归档消息")}
      </section>
      <div class="home-side">
        <section class="panel home-actions">
          <div class="heading"><h2>知识整理</h2><a class="link" href="/inbox">查看全部审核 ${icon("arrow")}</a></div>
          <a class="home-review" href="/inbox" title="进入全部账号和群的待审核列表">${icon("inbox")}
            <span>${data.pending?"本群有 "+num(data.pending)+" 项待你核对":"本群暂无待审核的知识"}</span>${icon("next")}</a>
          <a class="home-recent" href="${taskLink}" title="${latest?"查看最近一次整理任务":"新建整理任务"}">${icon("bot")}
            <span>${esc(latest?.title || "新建整理任务")}</span>
            ${latest?`<small>${esc(taskState[latest.status] || "查看任务")}</small>`:icon("next")}</a>
        </section>
        <section class="panel home-quick"><h2>常用功能</h2>
          <div>${shortcuts.map(([glyph,title,href])=>`<a class="btn" href="${href}">${icon(glyph)}${title}</a>`).join("")}</div>
        </section>
      </div>
    </div>`;
}

function home(o) {
  const qs = "?account=" + group.account + "&amp;room=" + group.room;
  return `<div class="studio-home"><div class="home-heading">
      <div><h2>${esc(group.name)}</h2><small>${esc(group.owner)} · ${o.last ? "最近消息 "+when(o.last) : "暂无群消息"}</small></div>
      <div class="toolbar">
        <button type="button" class="btn" id="home-refresh">${icon("refresh")}刷新</button>
        ${o.home?"":`<a class="btn" href="/rooms${qs}">${icon("records")} 查看群聊</a>
        <a class="btn" href="/views${qs}">${icon("stack")} 知识库</a>`}
        <a class="btn btn-primary" href="/govern${qs}">${icon("bot")} 整理本群知识</a>
      </div></div>
    ${homeActivity(o.home,qs,o.knowledge)}
    <div class="home-search">${searchBox()}${suggestions()}</div>
    <div class="stats">
      <section class="panel"><div class="heading"><h2>群聊消息</h2><small>${o.last ? day(o.activity[0].day)+" – "+day(o.activity.at(-1).day)+" · 14 天" : "暂无归档"}</small></div>
      <div class="metric">${num(o.messages)} <small>条已归档</small></div>
      ${o.messages ? barChart(o.activity) : empty("当前群还没有消息")}</section>
      <section class="panel"><div class="heading"><h2>知识分布</h2><small>含可见的共享知识</small></div>
      ${o.knowledge ? distribution(o) : empty("还没有可见知识")}</section>
    </div>
    <section class="panel latest">
      <div class="heading"><h2>最近回复 <small>${num(o.total)} 条记录</small></h2><a class="link" href="#records">回复与上下文 ${icon("arrow")}</a></div>
      ${o.records.length ? o.records.slice(0,5).map(r=>`<a class="row" href="${traceHref(r.id)}">
        ${initial(r)}<b>${esc(r.sender)}</b><span class="summary">${esc(r.question || "当时未记录提问")}</span>
        ${statusBadge(r.status)}<time>${when(r.date)}</time>${icon("next")}</a>`).join("") : empty("本群暂无回复记录，可先试查知识")}
    </section></div>`;
}

function historyPanel(row) {
  const exposed = !row.expires || row.expires * 1000 > Date.now();
  const usage = row.summary;
  const summary = usage?.calls || usage?.skipped ? [
    num(usage.calls)+" 次模型请求",
    usage.measured ? "已上报 "+num(usage.total)+" Token" : "",
    usage.estimated ? "估算 "+num(usage.estimated)+" Token" : "",
    usage.unknown ? num(usage.unknown)+" 次用量未知" : "",
    usage.skipped ? "跳过 "+num(usage.skipped)+" 次" : ""
  ].filter(Boolean).join(" · ") : "未记录模型调用明细";
  const sections = {persona:"人设与约束", background:"相关背景", episodes:"历史情景", outside_quote:"窗口外直接引用", recent_timeline:"近期消息", ontology_assets:"知识与历史消息", web_evidence:"网页材料", turn_info:"本轮消息信息"};
  return `<div class="heading record-time">
      ${current==="records"?"":"<h2>当时记录</h2>"}
      <span><b>${esc(row.sender)}</b>　${when(row.date)}${row.seconds!=null?"　·　"+row.seconds.toFixed(1)+" 秒":""}</span>
      ${statusBadge(row.status)}
    </div>
    ${current==="records"?"<h3>触发消息</h3>":""}
    <div class="prompt">${esc(row.question || "当时未记录提问")}</div>
    <h3>回复正文</h3>
    ${row.reply && exposed ? `<div class="prose" data-expires="${row.expires || 0}">${esc(row.reply)}</div>` : "<p class='muted'>当前没有可查看的回复正文</p>"}
    ${consoleReady?`<div class="context-entry"><span>${summary}</span>
      <div class="toolbar">${window.StudioCases && row.question ? `<button class="text-link" data-check-trace="${esc(row.id)}">标记复测</button>` : ""}
      <a class="btn btn-primary" href="/context/${encodeURIComponent(row.id)}?account=${group.account}&amp;room=${group.room}">查看本轮上下文 ${icon("arrow")}</a></div></div>`:""}
    <h3>检索摘要</h3>
    ${row.invalid ? "<p>原记录无法解析</p>" : `<p>候选 ${num(row.count)} 条　 ·　上下文 ${num(row.items)} 项，${num(row.size)} 字</p>
    <div class="tags">${Object.entries(row.sections).map(([k,v])=>`<span>${esc(sections[k] || k)} ${num(v)} 字</span>`).join("")}</div>`}`;
}
function detail(row) {
  const unavailable = row.sources.filter(s=>!s).length;
  return `<div class="heading"><a class="link back-records" href="#records">← 返回列表</a>
    <span class="record-heading">${icon("records")} 回复详情</span>
    <button class="btn" id="rerun" ${row.question?"":"disabled"}>用当前知识试查 ${icon("arrow")}</button></div>
    ${historyPanel(row)}
    <h3>候选对应的现有资料</h3>
    ${row.sources.length ? '<p class="muted">最多列出 8 条候选，当前内容可能与当时不同。</p>':""}
    ${unavailable ? `<p class="muted">${unavailable} 条候选无法可靠定位</p>` : ""}
    ${row.sources.length ? row.sources.filter(Boolean).map(s=> `<details><summary><span class="badge">${esc(s.kind)}</span>
      ${esc(s.title)} <small>${s.ts?when(s.ts):"现版本 "+num(s.version)}</small></summary>
      <div class="prose">${esc(s.text || "未保存正文")}${s.truncated?"…（仅显示前 4,000 字）":""}</div>${objectLinks(s.object)}</details>`).join("") : empty("没有可追溯的候选标识") }`;
}
function records(data, row) {
  return `<div class="split ${row && location.hash.startsWith("#records/")?"opened":""}">
    <section class="panel records">
      <div class="heading"><h2>回复与上下文</h2><small>${num(data.total)} 条</small></div>
      <form id="record-filter">${icon("search")}<input type="search" autocomplete="off" aria-label="筛选回复记录" placeholder="发言人、提问或编号" maxlength="150" value="${esc(query)}"><button>搜索</button></form>
      ${consoleReady?`      <div class="record-filters">
        <select id="record-status" aria-label="筛选回复状态">${Object.entries({"":"全部状态",completed:"已生成",failed:"失败",cancelled:"已跳过",started:"进行中"}).map(([k,v])=>`<option value="${k}" ${k===recordStatus?"selected":""}>${v}</option>`).join("")}</select>
        <input type="date" id="record-day" aria-label="筛选回复日期" value="${esc(recordDay)}">
      </div>
      ${query||recordDay||recordStatus?'<button class="text-link record-reset" id="record-reset">清除筛选</button>':""}
      ${showExamples?`<div class="record-demo"><a class="text-link" href="/examples/context#packet">${icon("lab")} 开发示例</a><small>虚构群 · 只读</small></div>`:""}`:""}
      <div id="rows">${data.records.map(r=>`<a class="record ${r.id===row?.id?"active":""}" href="${traceHref(r.id)}"${r.id===row?.id?' aria-current="true"':""}>
        <div>${initial(r)}<b>${esc(r.sender)}</b><time>${when(r.date)}</time></div><p>${esc(r.question || "未记录提问")}</p>
        <span class="record-info">${statusBadge(r.status)}<small>${r.captured?"有诊断正文":"上下文摘要"}${r.seconds!=null?" · "+r.seconds.toFixed(1)+" 秒":""}</small></span></a>`).join("") || empty("没有匹配记录")}</div>
      ${data.total>20 ? `<div class="pages"><button data-page="-1" ${page===1?"disabled":""}>上一页</button>${page} / ${Math.ceil(data.total/20)}<button data-page="1" ${page*20>=data.total?"disabled":""}>下一页</button></div>`:""}
    </section>
    <section class="panel detail">${row ? detail(row) : empty("从左侧选择一条记录，查看当时的依据")}</section>
  </div>`;
}

function lab() {
  return `<section class="panel tools">
    <div class="heading lab-head"><h2>${anchor?"用当前知识试查":"试查问题"}</h2>
    <div class="toolbar">${window.StudioDiscussions?`<a class="link" href="#lab/history">${icon("records")}从群聊找原题</a>`:""}${showExamples?`<a class="link" href="#lab/quality">${icon("lab")}开发示例 · 回答对照</a><a class="link" href="#lab/layout">${icon("layers")}开发示例 · 主回复对照</a>`:""}${window.StudioCases?`<button class="link" id="case-list">${icon("lab")}本群复测题</button>`:""}
    ${anchor?'<button class="link" id="clear-anchor">退出历史对照</button>':""}</div></div>
    ${anchor?.question.length>2000?'<p class="notice">原提问超过 2,000 字，请从当时记录中选取要试查的内容。</p>':""}
    ${searchBox(true)}
    <div class="options">
      ${offlineGovern?"":`<label>检索方式 <select id="mode"><option value="local">本地检索</option><option value="ai" ${available?"":"disabled"}>AI 规划${available?"":"（未配置）"}</option></select></label>`}
      <label>附带近期消息 <select id="recent">${[0,10,24,100,150,200].map(n=>`<option ${recent===n?"selected":""} value="${n}">${n ? n+" 条" : "不附带"}</option>`).join("")}</select></label>
      <label class="view-opt-in"><input id="compare-views" type="checkbox" ${compareViews?"checked":""} aria-describedby="view-hint">选材与分类对照</label>
      <small>只预览上下文，不生成或发送回复</small>
    </div>
    <p id="view-hint" class="muted" ${compareViews?"":"hidden"}>对照使用同一份检索计划，只在本机比较，不增加模型调用。${offlineGovern?"":"按问题选材需要 AI 规划。"}</p>
    <p class="muted" id="local-hint">可直接查完整书名、成员名、词条名，或输入「书名 第三章」。${offlineGovern?"":"自然语言拆问可手动切换 AI 规划。"}</p>
    ${offlineGovern?"":'<p class="notice" id="disclosure" hidden>本机网关只将输入框中的问题转发给 DeepSeek 4.1 Flash 做规划。近期消息、视图和检索结果均留在本机。</p>'}
    ${anchor?`<p class="note">群聊截止到原提问之前，资料使用当前版本。${anchor.recent_window?"当轮窗口为 "+num(anchor.recent_window)+" 条。":"没有可沿用的窗口记录，试查预选 100 条。"}调整条数或问题不会改变截止时间。</p>`:suggestions()}
  </section>
  <div class="${anchor?"compare":""}">
    ${anchor?`<section class="panel">${historyPanel(anchor)}<a class="link" href="${traceHref(anchor.id)}">返回回复记录 ${icon("arrow")}</a></section>`:""}
    <section class="panel results" id="results" aria-live="polite">${result ? report() : empty("输入问题后试查，可在这里核对候选和上下文。")}</section>
  </div>`;
}
function resetComparison() {
  compareViews = false;
  variant = "base";
}
function comparisonGroups() {
  const c = result.comparison;
  const groups = [{id:"base",name:"原检索",data:result}];
  if (c?.focused) groups.push({id:"focused",name:"按问题选材",data:c.focused,delta:"focus_delta",
    added:c.focus_added,removed:c.focus_removed,changed:c.focus_changed});
  if (c?.assisted && !c.error && c.views?.length) groups.push({id:"assisted",name:"分类辅助",data:c.assisted,
    delta:"delta",added:c.added,removed:c.removed,changed:c.changed});
  return groups;
}
function matchedViews(views) {
  const first = esc(short(views[0].name,24));
  return `<details id="view-matches">
    <summary>分类辅助匹配「${first}」${views.length>1?"等 "+num(views.length)+" 个视图":""} · 查看依据</summary>
    ${views.map(v=>`<div class="view-hit">
      <div><a href="/views?account=${group.account}&amp;room=${group.room}&amp;view=${esc(encodeURIComponent(v.key))}" class="text-link" title="查看当前视图">${esc(v.name)}</a>
        <small>v${num(v.version)} · 可辅助查找 ${num(v.total)} 条知识</small></div>
      <small>匹配词　${esc(v.terms.join("、") || "未记录")}</small>
    </div>`).join("")}
  </details>`;
}
function materialChanges(group) {
  if (!group.delta) return "";
  if (!group.added && !group.removed) {
    return `<div class="view-note">${group.changed?"与原检索入选材料相同，顺序有变化。":"与原检索的入选材料和顺序相同。"}</div>`;
  }
  // Attach removals to the comparison that caused them, never to baseline cards.
  const excerpts = (data,delta,label) => data.cards.filter(card=>card[group.delta]===delta).map(card=>
    `<div class="view-hit"><div><span class="badge ${delta==="added"?"view-add":"view-remove"}">${label}</span>
      <b>${esc(card.title)}</b><small>${esc(card.kind)}${card.ts?" · "+when(card.ts):""}</small></div>
      <div class="prose">${esc(card.body)}</div>${objectLinks(card.object,card.reader)}</div>`).join("");
  return `<details id="view-deltas"><summary>对比原检索 · 新增 ${num(group.added)} 条，移出 ${num(group.removed)} 条 · 查看原文</summary>
    ${excerpts(group.data,"added","新增")}${excerpts(result,"removed","移出")}</details>`;
}
function viewComparison(availableGroups, group) {
  const c = result.comparison;
  if (!c) return "";
  const focus = !!c.focused;
  const assist = availableGroups.some(g=>g.id==="assisted");
  const alternatives = availableGroups.length > 1;
  if (!alternatives && !result.queries.length) {
    return '<p class="note">本次规划没有本地检索需求，只有原检索结果。</p>';
  }
  if (!alternatives && c.error && (result.degraded || result.errors.length)) {
    return `<p class="note">${esc(c.error)} 已保留原检索结果。</p>`;
  }
  let note = "";
  if (group.id==="focused") {
    note = "分别核对每个问题的主体和细节，指定单章时核对章序。请留意措辞不同的更正是否被移出。";
  } else if (group.id==="assisted") {
    note = "只用匹配视图调整排序或补查别名，不叠加按问题选材。";
  } else if (alternatives) {
    note = "当前显示原检索。其他组分别与原检索比较。";
  }
  const unavailable = [];
  if (!focus && !offlineGovern) {
    unavailable.push(result.ai ? "本次 AI 规划未提供可用于选材的本地需求。" : "按问题选材仅适用于有本地需求的 AI 规划。");
  }
  if (c.error) unavailable.push("分类辅助不可用。"+esc(c.error));
  else if (!assist) unavailable.push('未匹配到可辅助检索的主题视图。<a class="text-link" href="/views">查看本群视图</a>');
  return `<section class="view-comparison" aria-label="选材与分类对照结果">
    ${alternatives?`<div class="view-variants" role="group" aria-label="切换本次检索结果">
      ${availableGroups.map(g=>`<button type="button" data-variant="${g.id}" aria-pressed="${g===group}">
        <b>${g.name}</b><span>入选 ${num(g.data.selected)} 条</span><span>上下文 ${num(Array.from(g.data.context).length)} 字</span>
      </button>`).join("")}</div>`:""}
    ${note?`<div class="view-note">${note}</div>`:""}
    ${materialChanges(group)}
    ${assist && group.id!=="focused"?matchedViews(c.views):""}
    ${unavailable.length?`<div class="view-note">${unavailable.join(" ")}</div>`:""}
  </section>`;
}
function report() {
  const availableGroups = comparisonGroups();
  const active = availableGroups.find(g=>g.id===variant) || availableGroups[0];
  const r = active.data;
  const selected = r.cards.filter(c=>c.status==="已选入");
  const cards = tab==="all" ? r.cards : selected;
  const chars = selected.reduce((sum,c)=>sum + Array.from(c.body).length,0);
  const count = group => tab==="all" ? group.data.cards.length : group.data.selected;
  const other = availableGroups.find(group=>group!==active && count(group));
  const noMaterials = other
    ? `这组没有${tab==="all"?"候选":"入选材料"}。可切换到「${other.name}」查看 ${num(count(other))} 条。`
    : r.cards.length ? "本次没有额外入选材料，请查看全部候选和近期消息。" : "未找到候选。可以换用原话、书名或人物别名试查。";
  return `<div class="heading"><h2>本次试查</h2><small>${r.ai?"AI 规划":"本地检索"} · ${num(r.elapsed)} ms</small></div>
    <p class="prose">${esc(r.text)}</p>
    ${r.degraded ? '<p class="notice">模型规划失败，已回退为本地检索。</p>' : ""}
    ${r.web ? '<p class="notice">规划需要网络资料，实验室未执行联网搜索。</p>' : ""}
    ${r.missing.length ? '<p class="notice">有群内问题未找到足够材料，请检查上下文中的资料缺口。</p>':""}
    ${r.missing_originals?'<p class="notice">部分问题只查到背景资料，缺少对应的群聊原话或章节原文。</p>':""}
    ${r.revised_later?`<p class="notice">有 ${num(r.revised_later)} 项资料在提问后修订，不能据此还原当时的内容。</p>`:""}
    ${r.shared?`<p class="note">其中 ${num(r.shared)} 项与近期对话同源，不重复计算为独立佐证。</p>`:""}
    ${r.literal_sources?`<p class="${r.literal_sources>1?"notice":"note"}">在已召回材料的 ${num(r.literal_sources)} 个来源中找到整段原句。${r.literal_sources>1?"不同来源含相同文字，请核对说话人、作品或版本。":""}${r.literal_kept?"已保留定位片段。":"定位片段未进入本轮材料。"}</p>`:""}
    ${r.errors.map(msg=>`<p class="notice">${esc(msg)}</p>`).join("")}
    <div class="tags"><small>检索词</small>${r.queries.map((q,i)=>`<span>${r.queries.length>1?(i+1)+" · ":""}${esc(q)}</span>`).join("") ||
      (r.plan==="clarify"?"需要澄清问题":"规划未请求本地材料")}</div>
    ${viewComparison(availableGroups, active)}
    <p class="muted">${result.comparison?"入选片段 "+num(chars)+" 字　·　":""}连续群聊 ${num(r.recent)} 条${r.outside_quotes?"，另附窗口外直接引用 1 条":""}${r.long_messages?"，完整长消息 "+num(r.long_messages)+" 条":""}　·　上下文预览 ${num(Array.from(r.context).length)} 字</p>
    <div class="tabs">${[["selected","入选材料 "+num(r.selected)],["all","全部候选 "+num(r.cards.length)],["context","上下文预览"]].map(([key,label])=>
       `<button aria-pressed="${key===tab}" data-tab="${key}">${label}</button>`).join("")}</div>
    ${tab==="context"?`<div class="prose preview">${esc(r.context)}</div>` :
      cards.map(c=>`<details class="card"><summary>
        <div class="heading"><b>${esc(c.title)}</b><span class="view-badges">${active.delta && c[active.delta]==="added" ? '<span class="badge view-add">相比原检索新增</span>' : ""}<span class="badge ${c.status==="已选入"?"positive":""}">${esc(c.status)}</span></span></div>
        <small>${esc(c.origin)} · ${esc(c.kind)} · ${esc(c.via)}${c.revision?" · 库内修订 v"+num(c.revision):""}${c.shared?" · 与近期同源":""}${c.ts?" · "+when(c.ts):""}${r.queries.length>1&&c.matches?.length?" · 检索词 "+esc(c.matches.join("、")):""}<span class="expand">展开片段</span></small>
        <div class="excerpt">${esc(short(c.body,120))}</div></summary><div class="prose">${esc(c.body)}</div>${c.updated?`<p class="muted">库内修订时间 ${esc(new Date(c.updated).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}))}，不代表内容的生效时间。</p>`:""}${objectLinks(c.object,c.reader)}</details>`).join("") ||
      empty(noMaterials)}`;
}

function navigate(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}
function showError(el, err) {
  el.innerHTML = `<div role="alert" class="notice">${esc(err.message)} <button id="retry">重新加载</button></div>`;
}
async function run() {
  const text = $("#question").value.trim();
  if (!text) return $("#question").focus();
  const ai = !offlineGovern && $("#mode")?.value === "ai";
  draft = text;
  if (current !== "lab") {
    pending = true;
    anchor = result = null;
    resetComparison();
    recent = 0;
    return navigate("#lab");
  }
  if ($("#experiment button").disabled) return;
  const ticket = ++generation;
  result = null;
  variant = "base";
  const button = $("#experiment button");
  button.disabled = true;
  $("#results").innerHTML = empty(ai ? "正在规划检索…" : "正在本地检索…");
  try {
    const request = {text, ai, recent, trace:anchor?.id || ""};
    if (compareViews) request.compare_views = true;
    const data = await api("experiment", request);
    if (ticket !== generation) return;
    result = data;
    tab = "selected";
    $("#results").innerHTML = report();
  } catch (err) {
    if (ticket === generation) showError($("#results"), err);
  } finally {
    if (ticket === generation) button.disabled = false;
  }
}

function objectLinks(oid, reader) {
  if (!Number.isSafeInteger(oid) || oid <= 0) return "";
  const passage = typeof reader==="string" && reader.startsWith("/bookshelf/") ?
    `<a href="${esc(reader)}" target="_blank" rel="noopener">阅读命中原段</a>` : "";
  return `<div class="object-links">${passage}<a href="/wiki/${oid}">查看知识</a><a href="/lineage/${oid}">追溯来源</a>${window.StudioDiscussions?`<a href="#lab/history/knowledge-${oid}">找相关讨论</a>`:""}</div>`;
}

function updateNav() {
  const library = document.querySelector('.app-nav [data-nav-page="views"]');
  if(library) {
    library.classList.toggle("is-active", current==="lab");
    if(current==="lab")library.setAttribute("aria-current","page");
    else library.removeAttribute("aria-current");
  }
  document.querySelectorAll("[data-view]").forEach(a => {
    const active = a.dataset.view === current;
    a.classList.toggle("is-active", active);
    if (active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
}

function noGroups() {
  if (offlineGovern) {
    content.innerHTML = empty("存档里还没有可用的群。") +
      '<div class="toolbar"><a class="btn btn-primary" href="/rooms">查看群聊与同步来源</a></div>';
    return;
  }
  content.innerHTML = empty("没有已启用且已关联的群，请检查账号和群的关联设置。")+
    '<div class="toolbar"><a class="link" href="/rooms">查看群聊与存档</a><a class="link" href="/assistant">管理账号设置</a></div>'+
    (showExamples?'<div class="toolbar"><a class="link" href="#lab/quality">开发示例 · 回答对照</a><a class="link" href="#lab/layout">开发示例 · 主回复对照</a></div>':"");
}

async function render() {
  window.StudioTopicTurn?.reset();
  const [key, id, object, preset] = location.hash.slice(1).split("/");
  if (!showExamples && key === "lab" && (id === "layout" || id === "quality")) {
    history.replaceState(null, "", "#lab/history");
    return render();
  }
  const layout = key==="lab" && id==="layout";
  const study = key==="lab" && id==="quality";
  const discussions = key==="lab" && id==="history" && !!window.StudioDiscussions;
  const ticket = ++generation;
  current = Object.hasOwn(pages, key) ? key : "home";
  AdminUI.drawer(false);
  if ($("#rows")) listScroll = $("#rows").scrollTop;
  updateNav();
  $("h1").textContent = layout ? "主回复对照" : study ? "同题回答对照" : discussions ? "群聊原题" : pages[current];
  document.title = $("h1").textContent + AdminUI.titleSuffix;
  window.scrollTo(0,0);
  if (!group && !layout && !study) {
    content.inert = false;
    content.removeAttribute("aria-busy");
    return noGroups();
  }
  // Keep the last successful frame during same-group requests; switching
  // accounts clears it immediately in choose(). Do not expose stale actions.
  content.inert = true;
  content.setAttribute("aria-busy", "true");
  try {
    if (discussions) {
      const root = document.createElement("section");
      root.className="discussions";
      content.replaceChildren(root);
      content.inert=false;
      await StudioDiscussions.open(root,group,object?decodeURIComponent(object):"",offlineGovern?"":preset||"");
      return;
    }
    if (layout || study) {
      const root = document.createElement("section");
      root.className=study ? "reply-layout study" : "reply-layout";
      content.replaceChildren(root);
      content.inert=false;
      if (study) await AnswerStudy.open(root, object, preset);
      else await ReplyLayout.open(root, object);
      return;
    }
    if (current==="records") {
      record = null;
      const [list,chosen] = await Promise.all([api("records",{query,page,day:recordDay,status:recordStatus}),
        id?api("record",{id:decodeURIComponent(id)}):null]);
      if (ticket!==generation) return;
      page=list.page;
      const first=!id && list.records.length && !window.matchMedia("(max-width:850px)").matches;
      const row=first ? await api("record",{id:list.records[0].id}) : chosen;
      if (ticket!==generation) return;
      record = row;
      content.innerHTML = records(list, row);
      $("#rows").scrollTop = listScroll;
    } else {
      const prefill = current==="lab" && id==="object";
      if (current==="lab" && id==="trace") {
        pending=false;
        resetComparison();
        result=null;
        const previous=await api("record",{id:decodeURIComponent(object||"")});
        if (ticket!==generation) return;
        anchor=previous;
        draft=previous.question.length<=2000 ? previous.question : "";
        recent=previous.recent_window||100;
        history.replaceState(null,"","#lab");
      }
      if (prefill) {
        pending = false;
        resetComparison();
        draft = "";
        anchor = result = null;
        recent = 0;
        const seed = await api("prefill", {object:Number(object)});
        if (ticket!==generation) return;
        draft = seed.text;
        history.replaceState(null,"","#lab");
      }
      const o = await api("overview",current==="home"?{include_home:true}:{});
      if (ticket!==generation) return;
      overview = o;
      content.innerHTML = current==="home"?home(o):lab();
      content.inert=false;
      if (prefill) $("#question").focus();
      if (current==="lab" && pending) {
        pending = false;
        content.removeAttribute("aria-busy");
        await run();
      }
    }
  } catch (err) {
    if (ticket===generation) {
      showError(content,err);
      if (current==="records") content.insertAdjacentHTML("beforeend", '<a href="#records" class="back-link">返回回复列表</a>');
      if (current==="lab" && id==="object") content.insertAdjacentHTML("beforeend", '<a href="#lab" class="back-link">自行输入问题</a>');
    }
  } finally {
    if (ticket === generation) {
      content.inert = false;
      content.removeAttribute("aria-busy");
    }
  }
}

function choose(i) {
  window.StudioCases?.close();
  group = groups[i];
  history.replaceState(null,"","/studio?account="+group.account+"&room="+group.room+location.hash);
  AdminUI.setScope(group.account, group.room);
  $("#scope").value = String(i);
  $("#owner").textContent = group.owner || "当前账号";
  $("#mobile-group").textContent = $("#group-name").textContent = group.name;
  try { localStorage.setItem("studio.scope", group.account+"/"+group.room); } catch {}
  pending = false;
  resetComparison();
  overview = record = anchor = result = null;
  draft = query = recordDay = recordStatus = "";
  recent = listScroll = 0;
  page = 1;
  content.innerHTML = '<div class="studio-start" role="status">正在读取本群存档…</div>';
  render();
}
async function start() {
  try {
    const data = await api("groups");
    groups = data.groups;
    available = !offlineGovern && data.ai;
    if (!groups.length) {
      $("#group-name").textContent = "未选择";
      return render();
    }
    const select = $("#scope");
    groups.forEach((g,i)=>select.add(new Option((g.owner || "账号") + " · " + g.name, i)));
    select.disabled = false;
    let saved;
    try { saved = localStorage.getItem("studio.scope"); } catch {}
    const params = new URLSearchParams(location.search);
    const account = Number(params.get("account")), room = Number(params.get("room"));
    const scoped = params.has("account") || params.has("room");
    const position = groups.findIndex(g=>scoped ? g.account===account && g.room===room : g.account+"/"+g.room===saved);
    if (scoped && position < 0) {
      history.replaceState(null,"","/studio#records");
      choose(0);
      return;
    }
    choose(Math.max(0,position));
  } catch (err) { showError(content,err); }
}

function refreshExpiredReply() {
  for (const item of [record,anchor]) {
    if (item?.expires && item.expires*1000 <= Date.now()) item.reply="";
  }
  for (const el of document.querySelectorAll(".prose[data-expires]")) {
    if (Number(el.dataset.expires) && Number(el.dataset.expires)*1000<=Date.now()) {
      el.textContent="本轮回复正文已到期。";
      el.removeAttribute("data-expires");
    }
  }
}
document.addEventListener("visibilitychange",refreshExpiredReply);
window.addEventListener("pageshow",refreshExpiredReply);
setInterval(refreshExpiredReply,30000);
window.addEventListener("hashchange", render);
$("#scope").onchange = e => {
  if (!location.hash.startsWith("#lab/object/")) history.replaceState(null,"","#"+current);
  choose(Number(e.target.value));
};
content.onchange = e => {
  if (["record-status","record-day"].includes(e.target.id)) {
    recordDay=$("#record-day").value;
    recordStatus=$("#record-status").value;
    $("#record-filter").requestSubmit();
    return;
  }
  if (e.target.id==="compare-views") {
    compareViews = e.target.checked;
    $("#view-hint").hidden = !compareViews;
  }
  if (e.target.id==="mode") {
    $("#disclosure").hidden = e.target.value!=="ai";
    $("#local-hint").hidden = e.target.value==="ai";
  }
  if (e.target.id==="recent") recent = Number(e.target.value);
};
content.oninput = e => {
  if (current==="lab" && e.target.id==="question") draft = e.target.value;
};
content.onsubmit = e => {
  e.preventDefault();
  if (e.target.id==="experiment") run();
  if (e.target.id==="record-filter") {
    query = $("#record-filter input").value.trim();
    page = 1;
    $("#rows").scrollTop = 0;
    navigate("#records");
  }
};
content.onclick = e => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.id==="retry") location.reload();
  if (b.id==="home-refresh" && current==="home") {
    const text=$("#question").value, target=group;
    const pendingRefresh=render(), ticket=generation;
    pendingRefresh.then(()=>{
      if(ticket===generation && group===target && current==="home" && $("#question")) $("#question").value=text;
    });
    return;
  }
  if (b.dataset.checkTrace) StudioCases.open(group,b.dataset.checkTrace);
  if (b.id==="case-list") StudioCases.list(group);
  if (b.id==="record-reset") {
    query=recordDay=recordStatus="";
    page=1;
    navigate("#records");
  }
  if (b.dataset.suggest!=null) {
    $("#question").value = overview.suggestions[Number(b.dataset.suggest)];
    if ($("#mode")?.value==="ai" || $("#experiment button").disabled) {
      draft = $("#question").value;
      $("#question").focus();
    } else run();
  }
  if (b.dataset.tab || b.dataset.variant) {
    const open = $("#view-matches")?.open;
    const changes = $("#view-deltas")?.open;
    if (b.dataset.tab) tab = b.dataset.tab;
    else variant = b.dataset.variant;
    $("#results").innerHTML = report();
    if (open && $("#view-matches")) $("#view-matches").open = true;
    if (changes && b.dataset.tab && $("#view-deltas")) $("#view-deltas").open = true;
    const focus = b.dataset.tab ? '[data-tab="'+tab+'"]' : '[data-variant="'+b.dataset.variant+'"]';
    $(focus)?.focus({preventScroll:true});
  }
  if (b.dataset.page) {
    page += Number(b.dataset.page);
    $("#rows").scrollTop = 0;
    navigate("#records");
  }
  if (b.id==="rerun") {
    resetComparison();
    anchor = record;
    draft = record.question;
    recent = record.recent_window || 100;
    result = null;
    pending = record.question.length<=2000;
    if (!pending) draft = "";
    navigate("#lab");
  }
  if (b.id==="clear-anchor") {
    resetComparison();
    anchor = result = null;
    draft = "";
    recent = 0;
    render();
  }
};
document.addEventListener("keydown", e => {
  if (e.defaultPrevented || e.isComposing || $("dialog[open]")) return;
  if (e.key==="Escape" && current==="records" && record) navigate("#records");
  if (e.key==="/" && $("#question") && !e.target.closest("input,select,textarea")) {
    e.preventDefault();
    $("#question").focus();
  }
});
start();
