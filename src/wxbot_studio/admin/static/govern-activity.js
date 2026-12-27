// Only public activity summaries are loaded while following. Tool payloads require a separate click.
(() => {
  "use strict";

  const hiddenKey = /password|passwd|secret|credential|authorization|cookie|api[_-]?key|(?:access|refresh)[_-]?token|^token$|(?:system|raw)[_-]?prompt|^prompt$|thought|thinking|reasoning/i;
  function visible(text) {
    return String(text ?? "")
      .replace(/<(think|thinking|reasoning)\b[^>]*>[\s\S]*?(?:<\/\1>|$)/gi, "（已隐藏）")
      .replace(/(?:Bearer\s+[\w./+=-]+|\bsk-[a-z0-9_.-]{6,}|(?:password|api[_-]?key|access[_-]?token|cookie)\s*[:=]\s*[^,;\s]+)/gi, "（凭据已隐藏）");
  }
  function format(value) {
    if (typeof value === "string") return visible(value);
    return JSON.stringify(value, (key, v) => hiddenKey.test(key) ? undefined :
      typeof v === "string" ? visible(v) : v, 2);
  }

  const statuses = {running:"执行中",ok:"完成",error:"出错",stopped:"已停止",past:"已记录"};
  const labels = {context:"上下文",model:"模型",tool:"工具",checkpoint:"进度",finish:"结束",notice:"提示"};
  const types = {context:"layers",model:"bot",tool:"trace",checkpoint:"check",finish:"check",notice:"help"};
  const live = run => ["queued","running"].includes(run.status);
  function elapsed(ms) {
    if (!Number.isFinite(ms) || ms < 0) return "";
    if (ms < 1000) return Math.floor(ms) + " ms";
    if (ms < 60000) return (ms/1000).toFixed(1) + " 秒";
    return Math.floor(ms/60000)+" 分 "+Math.floor(ms%60000/1000)+" 秒";
  }
  function statusOf(event, run) {
    return event.status==="running" && !live(run) ? "stopped" : event.status;
  }
  function rowsFor(run) {
    // Older runs retained just label and detail. Keep their supplied text without guessing tools or payloads.
    if (run.events?.length) return run.events;
    let batch = 0, round = 0;
    return (run.steps || []).map((s,i)=>{
      const match = /^第\s*(\d+)\s*批\s*·\s*(.+)$/.exec(s.label);
      const current = match ? Number(match[1]) : 0;
      if (current !== batch) round = 0;
      batch = current;
      const call = /^第\s*(\d+)\s*次模型调用/.exec(s.detail);
      if (call) round = Number(call[1]);
      return {seq:i+1, batch, round, label:match?.[2] || s.label, summary:s.detail, status:"past"};
    });
  }
  function groupRows(events) {
    const groups = [];
    for (const event of events) {
      const batch = event.batch || 0;
      const round = event.round || 0;
      if (groups.at(-1)?.batch!==batch) groups.push({batch,rows:[],seq:event.seq});
      const group = groups.at(-1);
      if (!round || group.rows.at(-1)?.round!==round) group.rows.push({round,events:[],seq:event.seq});
      group.rows.at(-1).events.push(event);
    }
    return groups;
  }
  function replaceMarkup(node, markup) {
    if (node.currentMarkup === markup) return;
    node.innerHTML = node.currentMarkup = markup;
  }
  function disclosure(parent, key, kind, expanded) {
    let details = parent.lastElementChild;
    if (!details || details.dataset.key !== key) {
      details = parent.querySelector(`[data-key="${key}"]`);
    }
    if (!details) {
      details = document.createElement("details");
      details.dataset.key = key;
      details.className = kind;
      details.open = expanded;
      details.append(document.createElement("summary"), document.createElement("div"));
      parent.append(details);
    }
    return details;
  }

  window.createGovernActivity = ({host,esc,icon,num,load,material,onError,timezone}) => {
    const safe = value => esc(visible(value));
    let filter = "all";
    let run, clock, clockTimer = 0, scrolling = false, follow = false, unread = 0;
    let count = 0, painted = "", frame = 0;
    const identity = new Map();
    const badge = state => `<span class="ga-state ga-${esc(state)}">${esc(statuses[state] || "已记录")}</span>`;
    function time(value) {
      const d = new Date(value);
      if (!value || !Number.isFinite(+d)) return "";
      clock ||= new Intl.DateTimeFormat("zh-CN", {timeZone:timezone(),hour12:false,
        hour:"2-digit",minute:"2-digit",second:"2-digit"});
      return clock.format(d);
    }
    function timer(event) {
      if (statusOf(event,run)==="running" && Number.isFinite(Date.parse(event.at))) {
        return `<time data-started="${Date.parse(event.at)}"></time>`;
      }
      return elapsed(event.elapsed_ms);
    }
    function tick() {
      for (const cell of host.querySelectorAll("[data-started]")) {
        cell.textContent = elapsed(Math.max(0,Date.now()-Number(cell.dataset.started)));
      }
    }

    host.innerHTML = `<div class="ga-header">
      <button type="button" class="ga-toggle" aria-controls="gov-steps" aria-expanded="false">
        ${icon("down")}<b>执行记录</b><span></span>
      </button>
      <button type="button" class="ga-follow" aria-pressed="false"></button>
    </div>
    <div id="gov-steps" hidden>
      <div class="ga-plan" hidden></div>
      <div class="ga-controls" role="group" aria-label="筛选执行记录">
        <button type="button" data-filter="all" aria-pressed="true">全部</button>
        <button type="button" data-filter="tool" aria-pressed="false">工具调用</button>
        <button type="button" data-filter="error" aria-pressed="false">异常与停止</button>
        <span class="ga-progress"></span>
      </div>
      <div class="ga-empty" hidden></div>
      <div class="ga-events" tabindex="0" aria-label="按批次与轮次查看执行记录"></div>
      <div class="ga-budget"></div>
    </div>`;
    const one = name => host.querySelector(".ga-"+name);
    const toggle = one("toggle"), pin = one("follow"), list = one("events");
    const body = host.querySelector("#gov-steps");
    function reset() {
      cancelAnimationFrame(frame);
      clearInterval(clockTimer);
      clockTimer = count = unread = 0;
      run = null;
      filter = "all";
      for (const b of host.querySelectorAll("[data-filter]")) b.setAttribute("aria-pressed", b.dataset.filter===filter);
      follow = scrolling = false;
      painted = "";
      identity.clear();
      list.replaceChildren();
      host.hidden = true;
    }
    function tracking() {
      pin.hidden = !live(run) && !unread;
      pin.setAttribute("aria-pressed",follow);
      const title = follow ? "跟随中" : unread ? `${num(unread)} 条新活动` : "回到最新";
      pin.title = follow ? "暂停跟随" : "跟随最新活动";
      replaceMarkup(pin, `${icon(follow ? "activity" : "down")}${title}`);
    }
    function pause() {
      if (!run || !follow) return;
      cancelAnimationFrame(frame);
      follow = scrolling = false;
      tracking();
    }
    function bottom() {
      if (body.hidden || !follow) return;
      cancelAnimationFrame(frame);
      scrolling = true;
      frame = requestAnimationFrame(()=>{
        list.scrollTop = list.scrollHeight;
        scrolling = false;
      });
    }
    function expand(open) {
      body.hidden = !open;
      toggle.setAttribute("aria-expanded",open);
      if (!open) pause();
    }
    function resume() {
      if (filter!=="all") selectFilter("all");
      expand(true);
      const last = list.lastElementChild;
      if (last) last.open = true;
      follow = true;
      unread = 0;
      tracking();
      bottom();
    }
    toggle.onclick = () => expand(body.hidden);
    pin.onclick = () => follow ? pause() : resume();
    list.addEventListener("scroll",()=>{
      if (!scrolling && list.scrollHeight-list.scrollTop-list.clientHeight > 30) pause();
    });
    list.addEventListener("wheel",e=>{if (e.deltaY<0) pause();},{passive:true});
    list.addEventListener("touchstart",pause,{passive:true});
    list.addEventListener("click",e=>{if(e.target.closest("summary,button")) pause();});

    function selectFilter(value) {
      if (!run) return;
      pause();
      filter = value;
      for (const b of host.querySelectorAll("[data-filter]")) b.setAttribute("aria-pressed", b.dataset.filter===filter);
      painted = "";
      render(run);
      list.scrollTop = 0;
    }
    for (const b of host.querySelectorAll("[data-filter]")) b.onclick = () => selectFilter(b.dataset.filter);
    function matches(event) {
      if (filter==="tool") return event.kind==="tool" || (event.kind==="checkpoint" && event.label.startsWith("重验"));
      if (filter==="error") return ["error","stopped"].includes(statusOf(event,run));
      return true;
    }
    function usage(u) {
      if (!u) return "";
      if (u.estimated) return Number.isFinite(u.total) ? "合计约 "+num(u.total)+" token" : "";
      return [u.input>0 && "输入 "+num(u.input),
        u.output>0 && "输出 "+num(u.output),
        Number.isFinite(u.total) && "合计 "+(u.estimated?"约 ":"")+num(u.total)+" token"].filter(Boolean).join(" · ");
    }
    function contextLines(event,data) {
      const input = data.input || {}, output = data.output || {};
      const lines = [];
      if (event.kind==="model") {
        if (Number.isFinite(input.messages)) lines.push(["实际送入",num(input.messages)+" 条 · "+num(input.input_chars)+" 字"]);
        if (Number.isFinite(input.batch_call)) lines.push(["本批用量","第 "+num(input.batch_call)+" 次模型调用，剩余 "+num(input.calls_left)+" 次"]);
        if (Number.isFinite(input.batch_tokens_left)) lines.push(["调用前余量",num(input.batch_tokens_left)+" token（本批） · "+num(input.task_tokens_left)+" token（本次）"]);
        if (input.compacted) lines.push(["历史处理","前 "+num(input.compacted)+" 次工具结果已压缩"]);
        if (input.model) lines.push(["实际模型",input.model]);
        if (input.materials?.question) {
          lines.push(["本题",input.materials.question]);
          if(input.materials.simulated_context) lines.push(["测试上文",input.materials.simulated_context]);
          if(input.materials.catalogue?.limited) lines.push(["可用视图",num(input.materials.catalogue.eligible)+" 个，本题初选 "+num(input.materials.catalogue.shown)+" 个"]);
        }
        if(input.source?.quote) lines.push(["知识原句",input.source.claim],["原话引文",input.source.quote]);
        if (input.support) lines.push(["检查范围","仅问题和入选的目标材料节选，未给正反例标签"]);
        if (input.classification) lines.push(["检查范围","仅分类定义与独立问法"]);
      }
      if (event.kind==="context") {
        if (input.reference) lines.push(["指定知识",input.reference]);
        if (input.parent) lines.push(["跟进范围","沿用上次任务摘要"]);
        if (Number.isFinite(output.catalogue?.total)) lines.push(["知识目录",num(output.catalogue.total)+" 条可见知识"]);
        if (Array.isArray(output.messages)) {
          const chars = output.messages.reduce((sum,m)=>sum+(Number.isFinite(m.chars)?m.chars:0),0);
          lines.push(["群聊材料",num(output.messages.length)+" 个片段 · "+num(chars)+" 字"]);
        }
        if (Number.isFinite(output.previous_batches)) lines.push(["前序材料",num(output.previous_batches)+" 条摘要 · "+num(output.existing_drafts)+" 份草案"]);
        if (output.tools && typeof output.tools==="object") lines.push(["可用工具",Object.values(output.tools).join("、")]);
      }
      if (event.kind==="tool" || event.kind==="checkpoint") {
        if (input.query) lines.push(["查询",input.query]);
        if (input.ids) lines.push(["核对编号",input.ids.join?.("、") || String(input.ids)]);
        if (Number.isFinite(output.total)) lines.push(["匹配",num(output.total)+(output.groups?" 组":" 条")]);
        if (Number.isFinite(output.unique_sources)) lines.push(["关联消息","共 "+num(output.unique_sources)+" 条不同消息"]);
        if (Number.isInteger(output.selection?.extra_kept)) {
          lines.push(["分类补查","新增 "+num(output.selection.extra)+" 个片段，最终采用 "+num(output.selection.extra_kept)+" 个"]);
        }
        if (output.trial?.summary) lines.push(["检索试查",output.trial.summary]);
        if (output.test?.summary) lines.push(["问法检查",output.test.summary]);
        if (output.rule_test?.summary) lines.push(["规则实测",output.rule_test.summary]);
        if (Number.isFinite(output.start) && output.field) lines.push(["原段位置",output.field+" · 第 "+num(output.start+1)+"–"+num(output.end)+" 字，共 "+num(output.length)+" 字"]);
        if (output.refused) lines.push(["未执行",output.refused]);
      }
      if (!lines.length) return null;
      const facts = document.createElement("dl");
      for (const [label,value] of lines) {
        const term = document.createElement("dt"), description = document.createElement("dd");
        term.textContent = label;
        description.textContent = visible(value);
        facts.append(term,description);
      }
      return facts;
    }
    function materialsFor(id, event, messages) {
      const box = document.createElement("div");
      box.className = "ga-materials";
      const intro = document.createElement("small");
      intro.textContent = "点击编号按当时版本回读原话。";
      box.append(intro);
      for (const row of messages) {
        const button = document.createElement("button");
        button.type = "button";
        button.setAttribute("aria-expanded","false");
        const part = row.parts>1 ? " · 分段 "+row.part+"/"+row.parts : "";
        button.textContent = visible([row.ref, row.sender || "群成员", row.speaker_role, time(row.time),num(row.chars)+" 字"].filter(Boolean).join(" · ")+part);
        const excerpt = document.createElement("p");
        excerpt.hidden = true;
        button.onclick = async () => {
          if (!excerpt.hidden) {
            excerpt.hidden = true;
            excerpt.replaceChildren();
            button.setAttribute("aria-expanded","false");
            return;
          }
          button.disabled = true;
          try {
            const data = await material(id,event.seq,row.ref);
            if (run?.id!==id || !button.isConnected) return;
            if (data.ref!==row.ref || typeof data.text!=="string") throw new Error();
            excerpt.textContent = visible(data.text || "（空消息）") + (data.redacted?"\n部分敏感内容已隐藏。":"");
          } catch (err) {
            if (run?.id!==id || !button.isConnected || onError(err)) return;
            excerpt.textContent = visible(err.payload?.error || "原话暂时无法核对，请稍后重试。");
          } finally {
            button.disabled = false;
          }
          excerpt.hidden = false;
          button.setAttribute("aria-expanded","true");
        };
        box.append(button,excerpt);
      }
      return box;
    }

    function resultsFor(rows) {
      const list = document.createElement("ul");
      list.className = "ga-results";
      for (const row of rows) {
        if (!Number.isSafeInteger(row?.id) || !row.name) continue;
        const li = document.createElement("li");
        const title = document.createElement("b");
        title.textContent = visible("#"+row.id+"  "+row.name);
        li.append(title);
        const source = ({missing:"来源待核",indirect:"相关线索",direct:"直接原话"})[row.source] || row.source;
        const fields = [row.domain,row.category,source,row.version && "v"+row.version].filter(Boolean);
        if (fields.length) {
          const meta = document.createElement("small");
          meta.textContent = visible(fields.join(" · "));
          li.append(meta);
        }
        if (row.excerpt) {
          const detail = document.createElement("p");
          detail.textContent = visible(row.excerpt);
          li.append(detail);
        }
        list.append(li);
      }
      return list.childElementCount ? list : null;
    }

    async function detailsFor(button,event,target) {
      const id = run.id;
      button.disabled = true;
      button.textContent = "正在读取…";
      try {
        const data = await load(id,event.seq);
        if (!button.isConnected || run?.id!==id) return;
        if (data.event?.seq!==event.seq) throw new Error();
        const facts = contextLines(event,data);
        const pieces = facts ? [facts] : [];
        if (event.has_materials && Array.isArray(data.output?.messages)) {
          pieces.push(materialsFor(id,event,data.output.messages));
        }
        if (typeof data.output?.text==="string" && data.output?.field) {
          const paragraph=document.createElement("pre");
          paragraph.textContent=visible(data.output.text);
          pieces.push(paragraph);
          if (typeof data.reader==="string" && data.reader.startsWith("/bookshelf/")) {
            const link = document.createElement("a");
            link.href = data.reader;
            link.target = "_blank";
            link.rel = "noopener";
            link.className = "text-link";
            link.textContent = "在原文中打开定位";
            pieces.push(link);
          }
        }
        const table = data.output?.found || data.output?.items || data.output?.matched;
        if (Array.isArray(table)) {
          const result = resultsFor(table);
          if (result) pieces.push(result);
        }
        for (const [field,name] of [["input",event.kind==="tool"?"输入参数":"输入"],["output","输出"]]) {
          if (data[field]==null) continue;
          const section = document.createElement("div");
          const label = document.createElement("b");
          const code = document.createElement("pre");
          label.textContent = name;
          code.textContent = format(data[field]);
          section.append(label,code);
          pieces.push(section);
        }
        target.replaceChildren(...pieces);
        if (!pieces.length) target.append("未记录输入或输出。");
        if (data.truncated) target.append("内容较长，当前仅显示已保存的部分。");
        target.hidden = false;
        button.textContent = "收起详情";
        button.setAttribute("aria-expanded","true");
        button.onclick = ()=>{
          target.hidden = !target.hidden;
          button.textContent = target.hidden ? "查看输入和输出" : "收起详情";
          button.setAttribute("aria-expanded",!target.hidden);
        };
      } catch (err) {
        if (!button.isConnected || run?.id!==id || onError(err)) return;
        button.textContent = "读取失败，点击重试";
      } finally {
        button.disabled = false;
      }
    }
    function renderEvent(parent,event) {
      let element = parent.querySelector(`[data-event="${event.seq}"]`);
      if (!element) {
        element = document.createElement("div");
        element.className = "ga-activity";
        element.dataset.event = event.seq;
        parent.append(element);
      }
      const state = statusOf(event,run);
      const signature = JSON.stringify([event,state]);
      if (identity.get(element)===signature) return;
      identity.set(element,signature);
      const opened = element.querySelector("button[aria-expanded=true]") || element.querySelector("button:disabled");
      const duration = timer(event);
      const meta = [time(event.at),duration,usage(event.usage)].filter(Boolean).join(" · ");
      element.innerHTML = `<div class="ga-event-line">
        ${icon(types[event.kind] || "clock")}<b>${safe(labels[event.kind] || "步骤")} · ${safe(event.label)}</b>
        ${event.tool?`<code>${safe(event.tool)}</code>`:""}${event.requested_by==="policy"?"<small>按本次设置执行</small>":""}${badge(state)}
      </div>
      ${meta?`<small>${meta}</small>`:""}
      ${event.intent?`<p><b>目的</b> ${safe(event.intent)}</p>`:""}
      ${event.summary?`<p>${event.kind==="model"?"<b>公开说明</b> ":""}${safe(event.summary)}</p>`:""}
      ${event.has_detail?'<button type="button" aria-expanded="false">查看输入和输出</button><div class="ga-payload" hidden></div>':""}`;
      const button = element.querySelector("button");
      if (button) {
        const target = element.querySelector(".ga-payload");
        button.onclick = ()=>detailsFor(button,event,target);
        if (opened) detailsFor(button,event,target);
      }
    }

    function roundDurations(events,main) {
      if(events.length===1) return [timer(main)];
      // A finishing note takes nearly zero time and is not the duration of its round.
      // Tool and model spans may overlap. Report each kind separately.
      const values=[];
      for (const kind of ["model","tool"]) {
        const parts=events.filter(e=>e.kind===kind);
        if(!parts.length)continue;
        const active=parts.find(e=>statusOf(e,run)==="running");
        const known=parts.filter(e=>Number.isFinite(e.elapsed_ms));
        const time=active?timer(active):known.length===parts.length?elapsed(known.reduce((sum,e)=>sum+e.elapsed_ms,0)):"";
        if (time) values.push((kind==="model"?"模型 ":"工具 ")+time);
      }
      return values.length?values:[timer(main)];
    }

    function renderRound(parent,row) {
      const node = disclosure(parent,"r"+row.seq,"ga-round",false);
      const events = row.events;
      node.hidden = !events.some(matches);
      if (node.hidden) return;
      const main = events.findLast(e=>e.status==="error" || e.status==="running") ||
        events.findLast(e=>e.tool) || events.at(-1);
      const state = statusOf(main,run);
      const title = main.label || labels[main.kind];
      const purpose = state==="running" ? (main.intent || main.summary || "") : (main.summary || main.intent || "");
      const tokens = events.reduce((sum,e)=>sum+(e.usage?.total || 0),0);
      const durations = roundDurations(events, main).filter(Boolean);
      const header = node.firstElementChild;
      replaceMarkup(header,`<span class="ga-node ga-${esc(state)}">${icon(state==="error"?"warning":types[main.kind] || "clock")}</span>
        <span class="ga-what">
          <span>${row.round?`<small>第 ${num(row.round)} 轮</small>`:""}<b>${safe(title)}</b>${main.tool?`<code>${safe(main.tool)}</code>`:""}</span>
          ${purpose?`<small>${safe(purpose)}</small>`:""}
        </span>
        <span class="ga-how">${state==="past"?"":badge(state)}${durations.map(time=>`<small>${time}</small>`).join("")}
          ${tokens?`<small>${events.some(e=>e.usage?.estimated)?"约 ":""}${num(tokens)} token</small>`:""}</span>${icon("next")}`);
      for (const event of events) renderEvent(node.lastElementChild,event);
    }

    function renderBatch(group,last) {
      const node = disclosure(list,"b"+group.seq,"ga-batch",last);
      node.hidden = !group.rows.some(row=>row.events.some(matches));
      if (node.hidden) return;
      if (filter !== "all" && node.appliedFilter !== filter) node.open = true;
      node.appliedFilter = filter;
      const rounds = group.rows.filter(row=>row.round).length;
      const events = group.rows.flatMap(row=>row.events);
      const errors = events.filter(e=>e.status==="error").length;
      const total = events.reduce((sum,e)=>sum+(e.usage?.total || 0),0);
      const approx = events.some(e=>e.usage?.estimated);
      const stats = [rounds && num(rounds)+" 轮", num(events.length)+" 步", total && (approx?"约 ":"")+num(total)+" token"].filter(Boolean).join(" · ");
      replaceMarkup(node.firstElementChild, `${icon("next")}<b>${group.batch?"第 "+num(group.batch)+" 批":"任务概况"}</b>
        <small>${stats}</small>${errors?`<span class="ga-state ga-error">${num(errors)} 次异常</span>`:""}`);
      for (const row of group.rows) renderRound(node.lastElementChild,row);
    }

    function render(next) {
      const wasRunning = run && live(run);
      const fresh = next.id !== run?.id;
      if (fresh) reset();
      run = next;
      const events = rowsFor(run);
      const active = live(run);
      if (!events.length) {
        host.hidden = true;
        return;
      }
      const initial = host.hidden;
      host.hidden = false;
      if (initial) {
        follow = active;
        expand(active || run.status==="failed");
      }
      if (!fresh && wasRunning && !active && next.status==="completed" && follow && filter==="all" &&
          !host.contains(document.activeElement)) {
        // Leave the results in view without closing a step the operator is reading.
        follow=false;
        expand(false);
      }
      const signature = JSON.stringify([events,run.status,filter]);
      if (signature===painted) return;
      painted = signature;
      const oldTop = list.scrollTop;
      const groups = groupRows(events);
      const changes = Math.max(0,events.length - count);
      if (!initial && !follow) unread += changes;
      count = events.length;
      for (const [i,group] of groups.entries()) renderBatch(group,i===groups.length-1);
      const tools = events.filter(e=>e.kind==="tool").length;
      const errors = events.filter(e=>e.status==="error").length;
      const stats = [num(count)+" 步", tools && num(tools)+" 次工具",errors && num(errors)+" 次异常"].filter(Boolean);
      toggle.querySelector("span").textContent = stats.join(" · ");
      const found = events.filter(matches).length;
      one("empty").hidden = found>0;
      one("empty").textContent = filter==="error" ? "目前没有异常或停止的步骤。" : "没有相符的记录。";
      list.hidden = !found;
      const plan = events.findLast(e=>e.plan?.steps?.length)?.plan;
      one("plan").hidden = !plan;
      if (plan) replaceMarkup(one("plan"),`<b>${active?"当前计划":"最近一次计划"}</b><ol>
        ${plan.steps.map((step,i)=>`<li${i+1===plan.current?' aria-current="step"':""}>${safe(step)}</li>`).join("")}</ol>`);
      const budget = run.budget;
      const current = events.at(-1)?.batch;
      const singleDay = run.mode==="member_day";
      const calls = events.filter(e=>(singleDay || e.batch===current) && e.kind==="model").length;
      one("progress").textContent = filter!=="all" ? "匹配 "+num(found)+" 步" :
        (singleDay ? "本次调用 "+num(calls)+" / "+num(run.batch_count+1) :
         budget && current && run.model!=="local" ? "本批调用 "+num(calls)+" / "+num(budget.calls) : "");
      one("budget").textContent = singleDay && budget
        ? `单日试算 · 提取和独立核验合计最多 ${num(run.batch_count+1)} 次请求 / ${num(budget.tokens)} token / ${num(budget.seconds)} 秒。`
        : budget && run.model!=="local"
        ? `预算 · 每批 ${num(budget.calls)} 次模型调用 / ${num(budget.tokens)} token / ${num(budget.seconds)} 秒，本次合计最多 ${num(budget.total_tokens)} token / ${num(budget.total_seconds)} 秒。`
        : !run.events?.length ? "历史记录仅保留执行摘要。" : "";
      tracking();
      if (follow) bottom();
      else list.scrollTop = oldTop;
      clearInterval(clockTimer);
      tick();
      if (active) clockTimer = setInterval(tick,1000);
    }
    // Only real saved events are addressable. Legacy summaries have no stable event IDs.
    function locate(seq) {
      if (!Number.isSafeInteger(seq) || seq<1 || !run?.events?.some(e=>e.seq===seq)) return false;
      pause();
      if (filter!=="all") selectFilter("all");
      const target=list.querySelector(`[data-event="${seq}"]`);
      if (!target) return false;
      expand(true);
      for(let node=target.parentElement;node && node!==list;node=node.parentElement) {
        if(node.tagName==="DETAILS") node.open=true;
      }
      list.querySelector(".ga-located")?.classList.remove("ga-located");
      target.classList.add("ga-located");
      target.tabIndex=-1;
      target.setAttribute("aria-label","第 "+seq+" 步");
      frame=requestAnimationFrame(()=>{
        if(!target.isConnected || host.hidden)return;
        target.focus({preventScroll:true});
        target.scrollIntoView({block:"center",inline:"nearest"});
      });
      return true;
    }
    return {render,reset,locate};
  };
})();
