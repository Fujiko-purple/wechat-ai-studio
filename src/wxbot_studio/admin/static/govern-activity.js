// Only public activity summaries are loaded while following. Tool payloads require a separate click.
(() => {
  "use strict";

  const hiddenKey = /password|passwd|secret|credential|authorization|cookie|api[_-]?key|(?:access|refresh)[_-]?token|^token$|(?:system|raw)[_-]?prompt|^prompt$|thought|thinking|reasoning|^_reading_state$|^_source_(?:reading_)?state$|^reading_checkpoint$|^catalog_source_grant$/i;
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
    let count = 0, painted = "", frame = 0, generation = 0;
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
      <div class="ga-heading"><b>执行轨迹</b><span class="ga-count"></span></div>
      <button type="button" class="ga-follow" aria-pressed="false"></button>
    </div>
    <div id="gov-steps">
      <div class="ga-coverage" aria-label="材料阅读进度" hidden></div>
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
    const pin = one("follow"), list = one("events");
    const body = host.querySelector("#gov-steps");
    function reset() {
      generation++;
      cancelAnimationFrame(frame);
      clearInterval(clockTimer);
      clockTimer = count = unread = 0;
      run = null;
      filter = "all";
      for (const b of host.querySelectorAll("[data-filter]")) b.setAttribute("aria-pressed", b.dataset.filter===filter);
      follow = scrolling = false;
      painted = "";
      identity.clear();
      one("coverage").replaceChildren();
      one("coverage").currentMarkup = "";
      one("coverage").hidden = true;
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
    function expand() {
      // The parent task has the only overall disclosure. Do not nest another
      // closed "execution record" panel inside it.
      body.hidden = false;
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
    const fieldLabels = {content:"正文",detail:"详情",summary:"摘要",overview:"概览",chapter_summary:"章节摘要",worldview_summary:"世界观",definition:"定义",values:"记录字段",title:"标题",name:"名称",canonical_name:"名称",term:"名称",meaning:"含义",origin_summary:"来历",usage_context:"用法",status:"状态",aliases:"别名"};
    const materialKinds = {object:"知识",classification:"分类",field_template:"模板",record:"记录"};
    const knownNumber = value => Number.isFinite(value) && value >= 0;
    function readingHtml(progress) {
      const candidates = progress?.objects || progress?.items;
      const objects = Array.isArray(candidates) ? candidates : [];
      const invalidated = progress?.valid===false || ["invalidated","stale","revoked"].includes(progress?.status) || objects.some(object=>["invalidated","stale","revoked"].includes(object.status));
      if (!objects.length && !invalidated) return "";
      const complete = progress.complete_objects ?? progress.complete;
      const total = progress.total_objects ?? progress.total;
      const countText = invalidated ? "有材料失效，需重新核对" : knownNumber(complete) && knownNumber(total)
        ? `${num(complete)} / ${num(total)} 份已读完` : `${num(objects.length)} 份材料`;
      return `<details class="ga-reading" data-coverage-key="reading" data-invalid="${invalidated}"><summary>${icon("book")}<b>材料阅读</b><span>${countText}${knownNumber(progress.pending_pages) && progress.pending_pages>0?` · 待接收 ${num(progress.pending_pages)} 页`:""}</span>${icon("next")}</summary>
        ${invalidated && !objects.length?"<p>材料范围或权限已变化，旧材料和覆盖不能继续使用，请重新核对。</p>":""}
        ${knownNumber(progress.pending_pages) && progress.pending_pages>0?`<p>待模型接收 ${num(progress.pending_pages)} 页，尚未计入已读。</p>`:""}
        <p class="ga-reading-note">已读完不等于已整理、核对正确或已发布。</p>
        <ul>${objects.map(object=>{
          const invalid = ["invalidated","stale","revoked"].includes(object.status);
          const complete = object.complete===true && !invalid;
          const status = invalid ? "已失效，需重读" : complete ? "已读完" : "尚未读完";
          const title = `${materialKinds[object.kind] || "材料"} #${object.id} · ${object.name || "未命名"}`;
          const hasSize = knownNumber(object.covered_chars) && knownNumber(object.total_chars);
          const size = hasSize ? `${num(object.covered_chars)} / ${num(object.total_chars)} 字` : "";
          const fields = Array.isArray(object.fields) ? object.fields : [];
          return `<li><div><b>${safe(title)}</b><small>${object.version?`v${num(object.version)} · `:""}${object.read_only?"只读材料 · ":""}${status}</small></div>
            ${hasSize && object.total_chars>0?`<progress aria-label="${safe(title)}阅读进度" value="${invalid?0:Math.min(object.covered_chars,object.total_chars)}" max="${object.total_chars}"></progress>`:""}
            ${size?`<small>${size}${invalid?" · 旧覆盖不可继续使用":""}</small>`:""}
            ${fields.length?`<details class="ga-fields" data-coverage-key="${safe(`fields:${object.kind}:${object.id}`)}"><summary>各字段进度</summary><ul>${fields.map(field=>`<li><span>${safe(fieldLabels[field.field] || field.field)}</span><span>${knownNumber(field.read_chars)?num(field.read_chars):"—"} / ${knownNumber(field.length)?num(field.length):"—"} 字 · ${invalid?"需重读":field.complete===true?"已读完":"待继续"}</span>${!invalid && field.complete!==true && knownNumber(field.next_offset)?`<small>下一段从第 ${num(field.next_offset+1)} 字继续</small>`:""}</li>`).join("")}</ul></details>`:""}</li>`;
        }).join("")}</ul></details>`;
    }
    function sourceHtml(progress) {
      if (!progress || !knownNumber(progress.discovered)) return "";
      const read = progress.read ?? progress.read_messages;
      const partial = progress.partial ?? progress.partial_messages;
      const invalid = progress.valid===false || ["invalidated","stale","revoked"].includes(progress.status);
      const readable = progress.readable;
      const countText = invalid ? "范围已失效，需重新核对" : knownNumber(read) && knownNumber(readable)
        ? `${num(read)} / ${num(readable)} 条已读完` : `已发现 ${num(progress.discovered)} 条`;
      const excluded = progress.excluded || {};
      const exclusions = [["robot","机器人消息"],["empty","空内容"],["redacted","含隐藏内容"]]
        .filter(([key])=>knownNumber(excluded[key]) && excluded[key]>0)
        .map(([key,label])=>`${label} ${num(excluded[key])} 条`).join("、");
      return `<details class="ga-source-progress" data-coverage-key="sources" data-invalid="${invalid}"><summary>${icon("lineage")}<b>关联来源</b><span>${countText}${knownNumber(progress.pending_pages) && progress.pending_pages>0?` · 待接收 ${num(progress.pending_pages)} 页`:""}</span>${icon("next")}</summary>
        ${knownNumber(progress.pending_pages) && progress.pending_pages>0?`<p>待模型接收 ${num(progress.pending_pages)} 页，尚未计入已读。</p>`:""}
        <dl><dt>已发现</dt><dd>${num(progress.discovered)} 条</dd>
          ${knownNumber(read)?`<dt>已完整读取</dt><dd>${num(read)} 条</dd>`:""}
          ${knownNumber(partial)?`<dt>部分已读</dt><dd>${num(partial)} 条</dd>`:""}
          ${knownNumber(progress.remaining)?`<dt>尚未读完</dt><dd>${num(progress.remaining)} 条</dd>`:""}
          ${knownNumber(progress.processed)?`<dt>已作为建议依据</dt><dd>${num(progress.processed)} 条</dd>`:""}
          ${knownNumber(progress.read_chars) && knownNumber(progress.total_chars)?`<dt>原文字数</dt><dd>${num(progress.read_chars)} / ${num(progress.total_chars)} 字</dd>`:""}
        </dl>${exclusions?`<p>本次不读取：${safe(exclusions)}。</p>`:""}
        <p>${invalid?"当前范围或原文有变化，不能沿用旧阅读进度。":progress.more?"在本次已确认范围内继续翻页；未读完的长消息仍计入剩余。":"本次范围没有待续读页；是否形成建议与正式发布另行核对。"}</p></details>`;
    }
    function renderCoverage(reading,sources) {
      const box=one("coverage");
      const markup=readingHtml(reading)+sourceHtml(sources);
      box.hidden=!markup;
      if(box.currentMarkup===markup)return;
      const opened = new Set([...box.querySelectorAll("details[open]")].map(node=>node.dataset.coverageKey).filter(Boolean));
      replaceMarkup(box,markup);
      for(const node of box.querySelectorAll("details")) if(opened.has(node.dataset.coverageKey)) node.open=true;
    }
    function sourceFragments(rows) {
      if(!Array.isArray(rows))return null;
      const material=rows.filter(row=>typeof row?.text==="string" && knownNumber(row.offset) && knownNumber(row.end));
      if(!material.length)return null;
      const section=document.createElement("div");
      section.className="ga-source-fragments";
      for(const row of material) {
        const article=document.createElement("article");
        const title=document.createElement("b");
        title.textContent=visible([row.ref || row.uid || "原话片段",row.sender || row.speaker || "",`第 ${num(row.offset+1)}–${num(row.end)} 字`,knownNumber(row.length)?`共 ${num(row.length)} 字`:""].filter(Boolean).join(" · "));
        const text=document.createElement("p");text.textContent=visible(row.text);
        article.append(title,text);section.append(article);
      }
      return section;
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
        const offset=output.start ?? output.offset;
        if (Number.isFinite(offset) && output.field) lines.push(["原段位置",(fieldLabels[output.field] || output.field)+" · 第 "+num(offset+1)+"–"+num(output.end)+" 字，共 "+num(output.length)+" 字"]);
        if (output.material) {
          lines.push(["阅读材料",[materialKinds[output.material.kind] || "知识", "#"+output.material.id, output.material.name, "v"+output.material.version, output.material.read_only?"只读材料":""].filter(Boolean).join(" · ")]);
        }
        if (knownNumber(output.page)) lines.push(["当前页面",`第 ${num(output.page)} 页${knownNumber(output.pages)?` / 共 ${num(output.pages)} 页`:""}${output.more===true?" · 还有后页":""}`]);
        if (knownNumber(output.next_offset)) lines.push(["续读位置",`从第 ${num(output.next_offset+1)} 字继续；完整度以累计核对为准`]);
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
          const ticket = generation;
          try {
            const data = await material(id,event.seq,row.ref);
            if (generation!==ticket || run?.id!==id || !button.isConnected) return;
            if (data.ref!==row.ref || typeof data.text!=="string") throw new Error();
            excerpt.textContent = visible(data.text || "（空消息）") + (data.redacted?"\n部分敏感内容已隐藏。":"");
          } catch (err) {
            if (generation!==ticket || run?.id!==id || !button.isConnected || onError(err)) return;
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
        const id=row?.id ?? row?.object_id;
        const name=row?.name || row?.title || row?.definition?.name;
        if (!Number.isSafeInteger(id) || !name) continue;
        const li = document.createElement("li");
        const title = document.createElement("b");
        title.textContent = visible("#"+id+"  "+name);
        li.append(title);
        const source = ({missing:"来源待核",indirect:"相关线索",direct:"直接原话"})[row.source] || row.source;
        const fields = [row.domain,row.category,source,row.version && "v"+row.version].filter(Boolean);
        if (fields.length) {
          const meta = document.createElement("small");
          meta.textContent = visible(fields.join(" · "));
          li.append(meta);
        }
        if (row.excerpt || row.summary) {
          const detail = document.createElement("p");
          detail.textContent = visible(row.excerpt || row.summary);
          li.append(detail);
        }
        list.append(li);
      }
      return list.childElementCount ? list : null;
    }

    async function detailsFor(button,event,target) {
      const id = run.id, ticket = generation;
      button.disabled = true;
      button.textContent = "正在读取…";
      try {
        const data = await load(id,event.seq);
        if (generation!==ticket || !button.isConnected || run?.id!==id) return;
        if (data.event?.seq!==event.seq) throw new Error();
        const facts = contextLines(event,data);
        const pieces = facts ? [facts] : [];
        if (event.has_materials && Array.isArray(data.output?.messages)) {
          pieces.push(materialsFor(id,event,data.output.messages));
        } else {
          const fragments=sourceFragments(data.output?.messages);
          if(fragments)pieces.push(fragments);
        }
        const coverage=readingHtml(data.output?.reading_progress)+sourceHtml(data.output?.source_progress);
        if(coverage) {
          const view=document.createElement("div");view.className="ga-coverage ga-result-coverage";
          view.innerHTML=coverage;pieces.push(view);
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
        const resultData = data.output?.data || data.output;
        const table = resultData?.found || resultData?.items || resultData?.matched || resultData?.records || resultData?.classes || resultData?.templates;
        if (Array.isArray(table)) {
          const result = resultsFor(table);
          if (result) pieces.push(result);
        }
        const technical = document.createElement("details");
        technical.className = "ga-technical";
        const technicalTitle = document.createElement("summary");
        technicalTitle.textContent = "技术详情 · 参数与原始结果";
        technical.append(technicalTitle);
        for (const [field,name] of [["input",event.kind==="tool"?"输入参数":"输入"],["output","输出"]]) {
          if (data[field]==null) continue;
          const section = document.createElement("div");
          const label = document.createElement("b");
          const code = document.createElement("pre");
          label.textContent = name;
          code.textContent = format(data[field]);
          section.append(label,code);
          technical.append(section);
        }
        if (!pieces.length && event.summary) {
          const summary = document.createElement("p");
          summary.textContent = visible(event.summary);
          pieces.push(summary);
        }
        if (technical.childElementCount>1) pieces.push(technical);
        target.replaceChildren(...pieces);
        if (!pieces.length) target.append("未记录输入或输出。");
        if (data.truncated) target.append("内容较长，当前仅显示已保存的部分。");
        target.hidden = false;
        button.textContent = "收起详情";
        button.setAttribute("aria-expanded","true");
        button.onclick = ()=>{
          target.hidden = !target.hidden;
          button.textContent = target.hidden ? "查看详情" : "收起详情";
          button.setAttribute("aria-expanded",!target.hidden);
        };
      } catch (err) {
        if (generation!==ticket || !button.isConnected || run?.id!==id || onError(err)) return;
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
      element.hidden = !matches(event);
      element.dataset.kind = event.kind || "past";
      const state = statusOf(event,run);
      element.dataset.status = state;
      const signature = JSON.stringify([event,state]);
      if (identity.get(element)===signature) return;
      identity.set(element,signature);
      const opened = element.querySelector("button[aria-expanded=true]") || element.querySelector("button:disabled");
      const title = event.label || labels[event.kind] || "已记录步骤";
      const subject = event.subject || event.target_label || "";
      const meta = [time(event.at),timer(event),usage(event.usage)].filter(Boolean).join(" · ");
      const publicPurpose = event.intent || (event.kind==="model" ? event.summary : "");
      const summary = event.summary && event.summary!==publicPurpose ? event.summary : "";
      element.innerHTML = `<div class="ga-event-line">
        ${icon(types[event.kind] || "clock")}
        <span class="ga-event-heading"><b>${safe(event.kind==="model"?"任务进展":title)}</b>${subject?`<span>${safe(subject)}</span>`:""}</span>
        ${state==="ok" || state==="past"?"":badge(state)}
        ${event.has_detail?'<button type="button" class="ga-detail-toggle" aria-expanded="false">查看详情</button>':""}
      </div>
      ${publicPurpose?`<p class="ga-intent">${safe(publicPurpose)}</p>`:""}
      ${summary?`<p class="ga-summary">${safe(summary)}</p>`:""}
      <div class="ga-event-meta">${event.tool?`<code>${safe(event.tool)}</code>`:""}${event.kind==="model" && event.model?`<span>${safe(event.model)}${event.provider?` · ${safe(event.provider)}`:""}</span>`:""}${event.requested_by==="policy"?"<span>按本次设置执行</span>":""}${meta?`<small>${meta}</small>`:""}</div>
      ${event.has_detail?'<div class="ga-payload" hidden></div>':""}`;
      const button = element.querySelector(".ga-detail-toggle");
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
        if (time) values.push((active?"当前 ":"")+(kind==="model"?"模型 ":"工具 ")+time);
      }
      return values.length?values:[timer(main)];
    }

    function renderRound(parent,row) {
      let node = parent.querySelector(`[data-round="${row.seq}"]`);
      if (!node) {
        node=document.createElement("section");
        node.className="ga-round";
        node.dataset.round=row.seq;
        parent.append(node);
      }
      node.hidden=!row.events.some(matches);
      if (node.hidden) return;
      // Preserve event order. Only consecutive tool events share a disclosure;
      // model attempts, recovery and errors never get moved across a tool call.
      for(let i=0;i<row.events.length;) {
        const event=row.events[i];
        if(event.kind!=="tool") {
          renderEvent(node,event);
          i++;
          continue;
        }
        const tools=[];
        while(i<row.events.length && row.events[i].kind==="tool") tools.push(row.events[i++]);
        const main=tools.findLast(e=>["running","error","stopped"].includes(statusOf(e,run))) || tools.at(-1);
        const state=statusOf(main,run);
        const group=disclosure(node,"t"+tools[0].seq,"ga-tool-group",true);
        group.hidden=!tools.some(matches);
        const names=[...new Set(tools.map(e=>e.label).filter(Boolean))];
        const label=names.length===1?names[0]:names.slice(0,2).join("、")+(names.length>2?"等":"");
        const duration=roundDurations(tools,main).filter(Boolean).join(" · ");
        replaceMarkup(group.firstElementChild,`${icon("next")}<span class="ga-tool-title">工具调用 <b>×${num(tools.length)}</b></span><span class="ga-tool-purpose">${safe(label)}</span>${["running","error","stopped"].includes(state)?badge(state):""}${duration?`<small>${duration}</small>`:""}`);
        for(const tool of tools) renderEvent(group.lastElementChild,tool);
      }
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
        expand();
      }
      if (!fresh && wasRunning && !active && next.status==="completed" && follow && filter==="all" &&
          !host.contains(document.activeElement)) {
        // Leave the results in view without closing a step the operator is reading.
        follow=false;
      }
      renderCoverage(run.reading_progress,run.source_progress);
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
      one("count").textContent = stats.join(" · ");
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
