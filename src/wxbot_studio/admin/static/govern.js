// Manual governance. Only explicit confirmation can start a run or send a draft for review.
(() => {
  "use strict";
  const el = id => document.getElementById(id);
  const $ = id => el("gov-" + id);
  const root = el("govern");
  const api = (action, body = {}) => AdminUI.api("/api/govern/" + action, {
    method: "POST", json: action === "options" && !Object.keys(body).length ? {} : {...body, ...scope()}
  });
  const scope = () => ({account:group.account, room:group.room});
  const keyOf = g => g.account + "/" + g.room;
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
  const icon = id => `<svg aria-hidden="true" class="icon"><use href="#${id}"/></svg>`;
  const num = n => Number.isFinite(n) ? n.toLocaleString("zh-CN") : "—";
  const link = id => "/govern?" + (id ? "run=" + encodeURIComponent(id) + "&" : "") +
    "account=" + group.account + "&room=" + group.room;
  const states = {queued:"排队中", running:"进行中", completed:"已完成", failed:"失败", cancelled:"已停止", partial:"部分完成"};
  const actions = {archive_object:"归档", create_object:"新增", update_object:"修改", add_source:"补充来源", add_alias:"添加别名"};
  const labels = {alias:"别名", match_mode:"匹配方式", title:"标题", term:"名称", meaning:"含义", usage_context:"使用场合", origin_summary:"由来",
    domain:"领域", work_type:"作品类型", overview:"作品概览", worldview_summary:"世界观", content:"正文",
    chapter_summary:"章节摘要", work_object_id:"所属作品", order_no:"章序", canonical_name:"名称",
    entity_type:"类型", summary:"摘要", detail:"详情", display_name:"成员", profile_summary:"成员摘要",
    source_role:"来源用途", msg_uid:"原消息编号", char_count:"字数", author_object_id:"作者", topic_title:"主题"};
  const examples = {
    audit:"检查现有知识的来源缺口，区分缺少直接引用和需要进一步核实的条目，列出优先核对的内容。",
    check:"查找群友明确更正过的说法，对照旧知识和原话，只对证据充分的更正给出最小修改建议，并试查常见问法和反例。",
    probe:"试查我引用的这条知识。先核对原文或正文片段，设计两种自然问法和一个相似但不相关的反例，实际运行检索。逐题说明是否选中目标、入选片段是否足以回答。发现问题时说明缺失的证据或误入原因，暂不修改知识。",
    class:"帮我整理【填写主题】相关的已有知识。如果有两个相近的视图，先比较它们的规则和覆盖范围，再设计一个新视图。说明哪些内容会新增或移出，选择合适的布局和分组，用正反例检查。"
  };
  const isActive = run => ["queued","running"].includes(run?.status);
  const acceptance=window.createGovernAcceptance?.({$,esc,num});
  const stateLabel=run=>acceptance?.badge(run)||states[run.status]||run.status;
  const stateColor=run=>(run.acceptance_state||run.acceptance_result?.status)==="unmet"?"unmet":run.status;
  const status = run => `<span class="gov-status" data-state="${esc(stateColor(run))}">${esc(stateLabel(run))}</span>`;
  const message = err => typeof err.payload?.error === "string" ? err.payload.error : "暂时无法连接管家，请刷新核对任务状态。";
  const dateRange = r => r.from_date === r.to_date ? r.from_date : r.from_date + " 至 " + r.to_date;
  let options, group, job, reference, poll, stamp = 0, historyTicket = 0, modalTicket = 0, detailSeq = 0;
  let executionViewKey = "", composerFolded=false;
  // 程序回执只附属于当前活动任务详情。游标加载的响应只合并回执，不替换 job。
  let programReceiptState = null, programReceiptRun = null, programReceiptSeq = 0;
  let resuming = false, recovering = false;
  let operatorSamples = [];
  let clock, confirmed, busy = false, selected, opener, modified = false;
  // Text is kept only in this page, scoped to the selected account, group and parent.
  const unsent = new Map();
  // Model-provided display text belongs only to the current task and expires even
  // when polling has stopped. Never save it in a follow-up or browser storage.
  const thoughtTimers=new Map();
  function clearThoughts(){
    for(const timer of thoughtTimers.values())clearTimeout(timer);
    thoughtTimers.clear();
    for(const event of job?.events||[])delete event.thought;
    root.querySelectorAll(".ga-thought").forEach(node=>node.remove());
  }
  window.addEventListener("pagehide",clearThoughts);
  function prepareThoughts(next,requested){
    const deadlines=new Map();
    for(const event of next.events||[]){
      const ttl=event.thought_ttl_ms;
      delete event.thought_ttl_ms;
      if(!event.thought)continue;
      if(event.kind!=="model" || typeof event.thought!=="string" || !Number.isFinite(ttl) ||
          requested+ttl<=Date.now() || !Number.isSafeInteger(event.seq)){
        delete event.thought;
        continue;
      }
      deadlines.set(event.seq,requested+Math.min(ttl,600000));
    }
    return ()=>{
      for(const timer of thoughtTimers.values())clearTimeout(timer);
      thoughtTimers.clear();
      for(const event of next.events||[]){
        const deadline=deadlines.get(event.seq);
        if(deadline)thoughtTimers.set(event.seq,setTimeout(()=>{
          if(job!==next)return;
          delete event.thought;
          thoughtTimers.delete(event.seq);
          root.querySelectorAll(`.ga-thought[data-thought-seq="${event.seq}"]`).forEach(node=>node.remove());
        },Math.max(0,deadline-Date.now())));
      }
    };
  }
  const formKey = () => keyOf(group) + "/" + (job?.id || "new");
  const activity = window.createGovernActivity({
    host:$("activity"), esc, icon, num, timezone:()=>options.timezone,
    load:(id,seq)=>api("event",{id,seq}), material:(id,seq,ref)=>api("material",{id,seq,ref}), onError:revoked
  });
  const conversation=window.createGovernConversation?.({root,api,esc,icon,num,link,revoked,states,stateLabel,stateColor,
    visible:activity.visible,locate:seq=>activity.locate(seq),adjustment:activity.adjustment,
    rejected:activity.rejected,pairedValidation:activity.pairedValidation,refusalHint:activity.refusalHint,
    openIssues:activity.openIssues,detailsFor:activity.detailsFor,thoughtLine:activity.thoughtLine});
  const picker=window.createGovernModelPicker?.({$,esc,icon,num,revoked,
    readGateway:()=>api("options",{refresh_gateway:true})});
  const modelFields=()=>picker?.fields() || {model:$("model").value};
  const canUseModel=r=>picker?.available(r) ?? options.models.some(m=>m.id===r.model);
  const modelLabel=r=>picker?.describe(r) ?? r.model_label;
  // Preserve an explicit choice through shortcuts that prepare a fresh task.
  function preferredAI() {
    const current=picker?.active();
    if (current && current.id!=="local") return modelFields();
    const first=options.models.find(m=>m.id!=="local");
    if (first) return picker?.fields(first,"default") || {model:first.id};
  }
  function activateAI(selection) {
    if (picker) picker.restore(selection);
    else $("model").value=selection.model;
  }
  const outcomes=window.createGovernOutcomes?.({host:$("outcome-index"),esc,icon,num});
  const archive=window.createGovernArchive({api,env:()=>({options,group}),dialog,closeDialog,navigate,esc,num,icon,revoked,message,prepareSearch:prepareArchiveSearch,date,valid:t=>t===modalTicket});
  for(const b of [$("archive"),$("archive-small")]) b.onclick=()=>archive.open();
  const memberDay=window.createMemberDay({api,dialog,closeDialog,navigate,esc,num,date,revoked,message,batchPlan,valid:t=>modalTicket===t});
  const comparison=window.createGovComparison({api,esc,num,dialog,message,revoked,
    valid:t=>modalTicket===t,prepare:prepareComparison});
  const sources=window.createGovSources({api,esc,num,date,dialog,message,revoked,
    valid:t=>modalTicket===t,prepare:prepareSource});
  const workbench=window.createGovernWorkbench?.({host:$("work-items"),api,env:()=>({group,job,stamp}),dialog,
    valid:t=>modalTicket===t,revoked,message,refresh:loadJob,esc,date});
  function date(value) {
    const d = new Date(value);
    return value && Number.isFinite(+d) ? clock.format(d) : "—";
  }

  function alert(text = "", action = "") {
    $("alert").hidden = !text;
    $("alert").textContent = text;
    if (!action) return;
    const b = document.createElement("button");
    b.textContent = action === "reload" ? "刷新页面" : "重新读取";
    b.onclick = () => action === "reload" ? location.reload() : loadJob(job.id);
    $("alert").append(b);
  }
  function revoked(err) {
    if (![401,403].includes(err.status)) return false;
    clearThoughts();
    stamp++;
    historyTicket++;
    clearTimeout(poll);
    activity.reset();
    conversation?.reset(true);
    workbench?.reset();
    outcomes?.reset();
    closeDialog();
    $("modal-content").replaceChildren();
    $("modal-actions").replaceChildren();
    unsent.clear();
    operatorSamples = [];
    group = job = reference = selected = null;
    AdminUI.setScope(null,null);
    detailSeq++; resetProgramReceiptsState();
    root.replaceChildren();
    const box = document.createElement("div");
    box.className = "callout callout-error";
    box.textContent = "当前访问权限已变化，请刷新后重新选择账号和群。";
    const reload = document.createElement("a");
    reload.href = "/govern";
    reload.className = "text-link";
    reload.textContent = "刷新页面";
    box.append(reload);
    root.replaceWith(box);
    el("scope").disabled = true;
    return true;
  }

  // A dialog is bound to the current screen and the exact preview payload.
  function closeDialog() {
    modalTicket++;
    confirmed = null;
    if ($("dialog").open) $("dialog").close();
    $("modal-content").replaceChildren();
    $("modal-actions").replaceChildren();
    $("modal-error").textContent = "";
    $("modal-error").hidden = true;
  }
  function dialog(title, html, label, confirm) {
    const key = ++modalTicket;
    $("modal-title").textContent = title;
    $("modal-content").removeAttribute("aria-busy");
    $("modal-content").innerHTML = html;
    $("modal-error").hidden = true;
    $("modal-actions").innerHTML = label ? `<button class="btn" data-close>取消</button>
      <button id="gov-ok" class="btn btn-primary">${esc(label)}</button>` : "";
    confirmed = confirm;
    if (!$("dialog").open) $("dialog").showModal();
    $("modal-content").scrollTop = 0;
    return key;
  }
  function setBusy(value) {
    busy = value;
    for (const b of $("dialog").querySelectorAll("button,input")) b.disabled = value;
    $("dialog").setAttribute("aria-busy", value);
    if (!value && $("consent")) $("ok").disabled = !$("consent").checked;
  }
  $("dialog").addEventListener("cancel", e => {
    e.preventDefault();
    if (!busy) closeDialog();
  });
  $("dialog").onclick = async e => {
    const b = e.target.closest("button");
    if (busy || !b) return;
    if (b.hasAttribute("data-close")) return closeDialog();
    if (b.id !== "gov-ok" || !confirmed || b.disabled) return;
    const key = modalTicket;
    const title = b.textContent;
    b.textContent = "提交中…";
    setBusy(true);
    try {
      await confirmed();
    } catch (err) {
      if (key !== modalTicket || revoked(err)) return;
      $("modal-error").textContent = message(err);
      $("modal-error").hidden = false;
      // A lost response is not permission to repeat a write.
      confirmed = null;
      b.hidden = true;
      refreshHistory();
    } finally {
      if ($("dialog")) {
        setBusy(false);
        b.textContent = title;
      }
    }
  };

  function showPrepared(r) {
    const pane=$("prepared");
    const picked=r?.exploration;
    const greeting=$("welcome");
    greeting.querySelector("h2").textContent=picked?(picked.kind==="relation"?"发现知识关系":"逐条核对分类"):"今天想整理什么？";
    greeting.querySelector("p").textContent=picked?"从所选资料出发，可查阅本群其他可见知识。不会读取群聊原话。":"先预览资料范围，确认后再开始。";
    greeting.querySelector(".gov-picks")?.remove();
    if(picked && r.items?.length){
      const holder=document.createElement("div");
      holder.className="gov-picks";
      holder.innerHTML=r.items.map(row=>`<span title="${esc(row.title)}">#${row.id}　${esc(row.title)}</span>`).join("");
      greeting.append(holder);
    }
    const special=!!(r?.source_refs || r?.compare_ids);
    root.classList.toggle("gov-scoped",special);
    pane.hidden=!special || !!job;
    if (!job && !$("editor").hidden) {
      $("welcome").hidden=special;
      $("name").textContent=r?.source_refs?"核对来源":r?.compare_ids?"知识比对":"新任务";
    }
    if(pane.hidden) return pane.replaceChildren();
    const source=!!r.source_refs;
    pane.innerHTML=`<div class="gov-between"><h3>${source?"本次选中的原话":"本次比对的知识"}</h3>
      <button class="text-link" ${source?`data-source="${Number(r.id)}"`:"data-overlaps"}>重新选择</button></div>
      <small>${source?"只发送下面选中的片段。其他群聊不会交给模型。":"仅查阅可见知识，不会读取群聊原文或自动合并。"}</small>
      ${(r.rows||[]).map(row=>`<article><b>${esc(row.title)}</b><small>${esc(row.detail)}</small></article>`).join("")}`;
  }
  function updateReference(r) {
    const oldSelection=reference?.exploration;
    reference = r;
    $("ref").classList.toggle("gov-pick-clear",Boolean(r?.exploration));
    showPrepared(r);
    if(oldSelection&&!r?.exploration&&!job)$("composer-title").hidden=true;
    if(r?.exploration&&!job){
      $("composer-title").hidden=false;
      $("composer-title").textContent=r.title;
    }
    $("window").disabled = Boolean(r?.compare_ids || r?.source_refs || r?.exploration);
    if (picker) picker.restrictAI($("window").disabled);
    else $("model").disabled = $("window").disabled;
    $("to").disabled = Boolean(r?.source_refs);
    $("batches").disabled = !!r?.source_refs || $("window").value==="catalog" || recovering;
    if (r?.compare_ids || r?.source_refs) $("probe").checked=$("semantic").checked=false;
    $("ref").hidden = !r;
    $("ref").innerHTML = r ? `<button type="button" id="gov-remove" title="${r.exploration?"移除所选知识和预填任务":"移除引用"}">
      ${icon("book")}<span>${esc(r.exploration?"清除选择":r.title || "知识 #" + r.id + " · 预览时核对")}</span>${icon("close")}</button>` : "";
    if (r?.id && !r.source_refs && !recovering && !resuming && job?.mode!=="member_day") {
      $("ref").insertAdjacentHTML("beforeend",`<button type="button" data-source="${Number(r.id)}">${icon("lineage")} 查找原话</button>`);
    }
    $("window").querySelector('[value="incremental"]').disabled = !!r;
    $("add").disabled = $("window").value === "incremental" || !!r?.source_refs || !!r?.exploration;
    $("add").title = r ? "更换引用" : "引用知识";
    $("add").setAttribute("aria-label",$("add").title);
    hint();
  }

  function findReference() {
    const token = dialog("引用当前群可见的知识", `<input id="gov-query" type="search" maxlength="100" aria-label="搜索知识名称或别名" placeholder="输入名称或别名" autocomplete="off">
      <div id="gov-choices" aria-live="polite"><small>仅核对选定条目请使用日期范围，不占用全群增量进度。</small></div>`);
    const input = $("query"), choices = $("choices");
    input.focus();
    let timer, ticket = 0;
    input.oninput = () => {
      clearTimeout(timer);
      const mark = ++ticket;
      const query = input.value.trim();
      choices.textContent = query ? "查找中…" : "";
      if (!query) return;
      timer = setTimeout(async () => {
        if (token !== modalTicket) return;
        try {
          const data = await AdminUI.api("/api/studio/lookup", {method:"POST", json:{...scope(), query}});
          if (token !== modalTicket || ticket !== mark) return;
          choices.textContent = data.items.length ? "" : "找不到匹配条目，可以换个名称。";
          for (const item of data.items) {
            const button = document.createElement("button");
            button.innerHTML = `<small>${esc(item.kind)} · #${num(item.id)}</small>${esc(item.name)}`;
            button.onclick = () => {
              modified = true;
              updateReference({id:item.id, title:item.name});
              closeDialog();
              $("task").focus();
            };
            choices.append(button);
          }
        } catch (err) {
          if (token === modalTicket && ticket === mark && !revoked(err)) choices.textContent = message(err);
        }
      }, 200);
    };
  }

  function pickSamples() {
    const token = dialog("指定分类样本", `<p>选几条必须归入或排除的知识。每组最多 8 条。只有自动规则符合全部指定样本，管家才能提出分类草案。</p>
      <div id="gov-examples">
        <div class="v-samples"></div>
        <input id="gov-query" type="search" aria-label="查找分类样本" placeholder="查名称、正文关键词或别名" maxlength="80" autocomplete="off">
        <small role="status"></small><div class="v-sample-search"></div>
      </div>`, "使用这些样本", () => {
        operatorSamples = read.items();
        modified = true;
        closeDialog();
        hint();
        $("boundary").focus();
      });
    const request = async (action, body) => {
      if (modalTicket!==token) return {total:0,items:[]};
      return AdminUI.api("/api/views/"+action,{method:"POST", json:{...scope(),...body}});
    };
    const read=window.viewChecks.editor($("examples"),{tests:operatorSamples},request,()=>{},revoked);
    $("query").focus();
  }

  function samplesSummary(rows) {
    if (!rows?.length) return "";
    return `<details class="gov-sample-summary" open><summary>你指定的分类样本 · ${num(rows.length)} 条</summary>
      ${rows.map(r=>`<div><b>${r.expected?"应归入":"应排除"}</b>
      <span>${esc(r.title)}${r.book?" · "+esc(r.book):""}</span><small>#${Number(r.id)} · v${num(r.version)}</small></div>`).join("")}</details>`;
  }

  function hint() {
    picker?.sync();
    const incremental = $("window").value === "incremental";
    const local = $("model").value === "local";
    if (!recovering && !resuming) {
      $("task").placeholder = local ? "输入体检备注…" :
        job ? "继续提问，或补充整理要求…" : "输入整理目标，或从下方选择任务…";
      const replyLabel = $("composer-title").querySelector("label");
      if (replyLabel) {
        replyLabel.textContent = local ? "输入体检备注…" : "继续这项任务，补充要求…";
        replyLabel.nextElementSibling.textContent = local ? "本机处理，不调用模型" : "沿用上轮摘要，范围需重新确认";
      }
    }
    conversation?.syncComposer();
    $("depth-field").hidden = local;
    $("limit-field").hidden = $("token-limit").disabled = local;
    $("probe-field").hidden = local || Boolean(reference?.compare_ids || reference?.exploration) || $("window").value!=="catalog" || (!reference && !$("probe").checked);
    $("semantic-field").hidden = $("probe-field").hidden || !$("probe").checked;
    $("contrast-field").hidden = $("semantic-field").hidden || !$("semantic").checked;
    $("fixed-field").hidden = $("contexts").hidden = $("contrast-field").hidden || !$("contrast").checked;
    $("check-field").hidden = local || $("window").value==="catalog";
    $("screen-field").hidden = $("check-field").hidden || !!reference || !options.screening;
    $("boundary").hidden = !options.operator_samples || local || $("window").value!=="catalog" || Boolean(reference?.compare_ids || reference?.source_refs || reference?.exploration) || $("probe").checked;
    $("boundary").disabled = recovering;
    $("boundary").querySelector("span").textContent = operatorSamples.length ? "分类样本 · "+num(operatorSamples.length) : "指定分类样本";
    if ($("catalog-sources-field")) {
      $("catalog-sources-field").hidden = local || $("window").value!=="catalog" || Boolean(reference?.compare_ids || reference?.source_refs || reference?.exploration) || $("probe").checked;
      $("options-summary").textContent = [local?"":$("depth").value==="extended"?"扩展预算":"标准预算", $("window").value!=="catalog"?$("batches").value+" 批":"", !$("catalog-sources-field").hidden && $("catalog-sources").checked?"核对关联原话":"", !$("check-field").hidden && $("verify").checked?"逐份核验":""].filter(Boolean).join(" · ");
    }
    if (recovering) {
      $("hint").textContent = "沿用原任务、模型、范围与批次数，仅可调整本次预算。";
      return;
    }
    if (resuming) {
      $("hint").textContent = "仅补查该任务尚未处理的消息。更改任务内容请用补充指令。";
      return;
    }
    if (reference?.source_refs) {
      $("hint").textContent = "仅发送已选原话与背景，核对通过后可提议补充来源。不处理整天消息。";
      return;
    }
    if (reference?.compare_ids) {
      $("hint").textContent = "将逐项核对选中的知识和共同来源，仅记录建议。移除名单可更换范围。";
      return;
    }
    const bits = [local ? "本机体检不调用模型，输入内容仅作备注。" : "预览后再确认，草案需另行送审。"];
    if ($("window").value==="catalog") bits.push($("catalog-sources")?.checked && !$("catalog-sources-field")?.hidden ? "可按需核对已授权的关联原话。" : "只读已有知识。");
    if (!$("probe-field").hidden && $("probe").checked && !reference) bits.push("请引用要核对的词条、群梗、作品或章节。");
    else if (reference && $("window").value !== "catalog") bits.push("专项核对不占用增量，移除引用可选增量。");
    if (incremental) bits.push(group.since ? "按已完成批次排除已处理消息。" : "请先指定首次增量起点。", "引用知识请切换日期范围。");
    if (options.models.length === 1) bits.push("AI 模型未配置。");
    else if (local) bits.push("要按指令整理，请切换模型。");
    if ($("model").value==="account") bits.push("按账号设置分阶段调用，下一步核对每个模型和备用顺序。");
    $("hint").textContent = bits.join(" ");
  }
  function range(mode, from, to) {
    $("window").value = mode;
    const incremental = mode === "incremental";
    $("batches").closest("label").hidden = mode==="catalog";
    $("batches").disabled = mode==="catalog" || !!reference?.source_refs || recovering;
    $("dates").hidden = !incremental && mode !== "range";
    $("from").disabled = !!reference?.source_refs || (incremental && !!group.since);
    $("from").value = incremental ? (group.since || from || "") : from || options.today;
    $("to").value = to || options.today;
    if (["today", "last"].includes(mode)) {
      $("to").value = $("from").value = mode === "last" ? group.last_day : options.today;
    }
    $("from").max = $("to").max = options.today;
    $("from").min = "1970-01-01";
    $("add").disabled = incremental || !!reference?.source_refs || !!reference?.exploration;
    $("add").title = incremental ? "增量整理覆盖全群，选定引用请切换为日期范围" : reference ? "更换引用" : "引用知识";
    hint();
  }

  function memo() {
    if (modified && group && !$("editor").hidden && !recovering && !resuming) {
      unsent.set(formKey(), {samples:operatorSamples, task:$("task").value, ref:reference, ...modelFields(), depth:$("depth").value, verify:$("verify").checked,screen:$("screen").checked, probe:$("probe").checked, semantic:$("semantic").checked,contrast:$("contrast").checked, fixed:$("fixed").value, contexts:[$("positive").value,$("negative").value],
        acceptance:acceptance?.values(), tokenLimit:$("token-limit").value, catalogSources:$("catalog-sources")?.checked || false,
        range:$("window").value, from:$("from").value, to:$("to").value, batches:$("batches").value});
    }
  }
  function editor(r, {retry = false, recover = false, object = null, quiet = false} = {}) {
    const previous = object || retry || recover ? null : unsent.get(formKey());
    if ((recover || retry) && !canUseModel(r)) {
      return alert("原任务使用的模型当前不可用，请检查模型配置。");
    }
    operatorSamples = previous?.samples || (object ? [] : r?.operator_samples || []);
    recovering = recover;
    resuming = retry && r?.mode === "range" && !r.source_refs?.length && Boolean(r.remaining);
    const locked = recovering || resuming;
    acceptance?.restore(options.acceptance_types,previous?.acceptance??(retry||recover?r?.acceptance:undefined),locked);
    for (const field of ["window","model","from","to","batches","add"]) $(field).disabled = false;
    $("task").readOnly = false;
    modified = !!previous;
    $("editor").hidden = false;
    $("editor").classList.toggle("gov-reply-editor",quiet);
    $("options").open=false;
    $("follow").hidden = true;
    update("follow","");
    $("back").hidden = !r;
    $("composer-title").hidden = !r;
    if (r) $("composer-title").textContent = recovering ? "从第 "+num(r.recovery.batch)+" 批断点继续" :
      resuming ? "补跑未完成部分" : retry ? "重新整理" : "在本次整理的基础上继续";
    if (quiet) {
      $("composer-title").innerHTML='<label id="gov-continue" for="gov-task"></label><small></small>';
    }
    $("task").value = previous?.task ?? (retry || recover ? r.task : "");
    const defaultModel=group.model_stages?.includes("curator") ? "account" :
      options.models.find(m=>m.id!=="local" && m.id!=="account")?.id || "local";
    const model = previous?.model || r?.model || defaultModel;
    if (picker) picker.restore(previous || r,defaultModel);
    else $("model").value = options.models.some(m=>m.id===model) ? model : "local";
    $("depth").value = previous?.depth || r?.depth || "standard";
    // Past fixed budgets used numeric per-batch limits. Never carry those over as a user choice.
    $("token-limit").value = previous?.tokenLimit ?? (r?.budget?.tokens===null ? r.budget.total_tokens ?? "" : "");
    $("verify").checked = previous?.verify ?? r?.verify_drafts ?? false;
    $("screen").checked = previous?.screen ?? (r ? !!r.screen : true);
    $("screen").disabled = locked;
    $("verify").disabled = recovering;
    if ($("catalog-sources")) {$("catalog-sources").checked=previous?.catalogSources ?? ((retry||recover) && !!r?.catalog_sources);$("catalog-sources").disabled=locked;}
    $("probe").checked = previous?.probe ?? ((recover || retry) && !!r?.test_target);
    $("probe").disabled = recovering;
    $("semantic").checked = previous?.semantic ?? ((recover || retry) && !!r?.semantic);
    $("semantic").disabled = recovering;
    $("contrast").checked = previous?.contrast ?? ((recover || retry) && !!r?.contrast);
    $("contrast").disabled = recovering;
    $("fixed").value=previous?.fixed ?? ((recover||retry) && r?.contrast_question || "");
    $("fixed").disabled=recovering;
    const pair=previous?.contexts ?? ((recover||retry) && r?.contrast_contexts || []);
    $("contexts").open=pair.some(Boolean);
    ["positive","negative"].forEach((id,i)=>{$(id).value=pair[i]||"";$(id).disabled=recovering;});
    $("batches").value = previous?.batches || r?.batches || Math.min(3, options.max_batches);
    const ref = object ? {id:object} : previous ? previous.ref :
      (retry || recover) && r?.exploration ? {exploration:r.exploration,title:"沿用所选知识"} :
      (retry || recover) && r?.source_refs?.length ? sourceRef(r.object,r.object_title,r.source_refs) :
      (retry || recover) && r?.compare_ids?.length ? comparisonRef(r.comparison.items) : r?.object ? {id:r.object,title:r.object_title} : null;
    updateReference(ref);
    if (r?.mode==="member_day") {
      $("composer-title").textContent = "核对单日工作稿 · 需另行确认当天群聊范围";
      $("task").value=previous?.task || "请用本人当天的原话和同日上下文复核近况工作稿。优先查找误归属、转述、玩笑与后续更正，记录待核对事项，不改长期画像。";
      range("range",r.from_date,r.to_date);
      for (const field of ["window","from","to","add","remove"]) if ($(field)) $(field).disabled=true;
    } else {
      range(previous?.range || r?.mode || "catalog", previous?.from || r?.from_date, previous?.to || r?.to_date);
    }
    if (locked) {
      $("task").readOnly = true;
      for (const field of ["window","model","from","to","add"]) $(field).disabled = true;
      picker?.sync();
      $("batches").disabled = recovering;
      if ($("remove")) $("remove").disabled = true;
    }
    const label = recovering ? "预览恢复" : resuming ? "预览补跑" : "预览范围";
    $("preview").setAttribute("aria-label", label);
    $("preview").title = label + " · Ctrl / ⌘ + Enter";
    $("preview").innerHTML = `<span>${label}</span>${icon("arrow")}`;
    $("preview").disabled = false;
    if (r && !quiet) {
      $("options").open = locked;
      $(locked ? "depth" : "task").focus({preventScroll:true});
    }
  }

  function batchPlan(p) {
    if (!p.batch_plan?.length) return "";
    return `<details class="gc-breakdown"><summary>共 ${num(p.selected_parts)} 段，查看 ${num(p.batch_plan.length)} 批的范围</summary>
      ${p.batch_plan.map((b,i)=>`<div><b>第 ${i+1} 批 · ${num(b.messages)} 条 · ${num(b.chars)} 字</b>
       <small>${esc(date(b.first))} 至 ${esc(date(b.last))}</small>
       ${b.split.map(s=>`<small>长消息第 ${num(s.part)} / ${num(s.total)} 段</small>`).join("")}</div>`).join("")}
      </details>`;
  }
  function sourcePreview(data) {
    if (!data?.messages) return "";
    const paging = data.paging === true;
    const omitted = typeof data.excluded === "object" ? Object.values(data.excluded).reduce((a,b)=>a+(Number(b)||0),0) : Number(data.excluded)||0;
    const title = paging ? `本次固定范围 · ${num(data.readable)} 条可读来源` : `本次授权核对的关联原话 · ${num(data.selected)} 条`;
    const note = paging
      ? `共发现 ${num(data.total)} 条关联原话，${num(omitted)} 条未纳入可读范围。下方仅预览前 ${num(data.messages.length)} 段；确认后 Agent 可在这个固定范围内按需续页，不会直接把全部原话放入上下文。`
      : `已检查 ${num(data.scanned)} 条来源，${num(omitted)} 条未纳入${data.more?"，仍有更多来源未扫描":""}。仅上方展示的原话用于本次任务。`;
    return `<details class="gw-section" open><summary>${title}</summary><p>${note}</p>${data.messages.map(row=>`<blockquote><p>${esc(row.text||row.content||"")}</p><footer>${esc(row.sender||row.sender_name||"")} · ${esc(date(row.ts||row.ts_ms))}${paging && row.end<row.length?` · 预览至第 ${num(row.end)} 字 / ${num(row.length)} 字`:""}</footer></blockquote>`).join("")}</details>`;
  }
  function capacityPreview(p) {
    const capacity = value => Number.isSafeInteger(value) && value>0 ? num(value)+" token" : "随服务默认";
    const limits = row => !row.window && !row.output ? "单次上下文与最大输出随服务默认" :
      "单次上下文 "+capacity(row.window)+" · 最大输出 "+capacity(row.output);
    const stages = {curator:"知识整理",screen:"初筛",classify:"分类",member:"成员近况",archive:"归档"};
    const rows = Object.entries(p.model_routes || {}).flatMap(([stage,chain]) =>
      chain.map((row,i)=>`<small>${esc(stages[stage] || stage)} · ${i?"备用 "+num(i):"首选"}
        ${esc(row.provider)} / ${esc(row.model)}<br>${limits(row)}</small>`));
    if (!rows.length) return `<small>${limits(p.budget)}</small>`;
    if (rows.length===1) return rows[0];
    return `<details><summary>各阶段模型窗口与输出 · ${num(rows.length)} 项</summary>${rows.join("")}</details>`;
  }
  async function preview(e) {
    e.preventDefault();
    if ($("preview").disabled) return;
    if (picker?.missing()) return alert("此前选择的模型或档位已不可用，请重新选择。");
    $("options").open=false;
    const mode = ["incremental","catalog"].includes($("window").value) ? $("window").value : "range";
    const catalogue = mode==="catalog";
    if (reference && mode==="incremental") return alert("指定知识只做专项核对，请使用日期范围或移除引用。");
    const request = {
      task:$("task").value.trim(), mode, start:$("from").value, end:$("to").value, ...modelFields(),
      batches:catalogue?1:Number($("batches").value), object:reference?.id ?? null, parent:job?.id || "", resume:resuming,
      compare_ids:reference?.compare_ids || [],source_refs:reference?.source_refs || [],
      contrast_question:$("fixed-field").hidden?"":$("fixed").value.trim(),
      contrast:!$("contrast-field").hidden && $("contrast").checked,
      semantic:!$("semantic-field").hidden && $("semantic").checked,
      test_target:!$("probe-field").hidden && $("probe").checked,
      verify_drafts:!$("check-field").hidden && $("verify").checked,
      screen:!$("screen-field").hidden && $("screen").checked,
      catalog_sources:catalogue && !$("catalog-sources-field")?.hidden && !!$("catalog-sources")?.checked,
      catalog_source_paging:catalogue && !$("catalog-sources-field")?.hidden && !!$("catalog-sources")?.checked && (!recovering || !!job?.catalog_source_paging),
      recover:recovering, depth:$("model").value==="local" ? "standard" : $("depth").value
    };
    if(reference?.exploration)request.exploration=reference.exploration;
    const targets=acceptance?.values();
    if(targets!==undefined){
      if(!Object.keys(targets).length&&$("goal-mode").value==="manual"){
        acceptance.focus();
        return alert("请为至少一项成果填写数量，或选择不设目标。");
      }
      request.acceptance=targets;
    }
    if (request.model==="local" && (reference?.compare_ids || reference?.source_refs)) return alert("该任务需要选择 AI 模型。");
    if (request.model!=="local" && $("token-limit").value) {
      request.token_limit = Number($("token-limit").value);
    }
    if (!$("boundary").hidden && operatorSamples.length) {
      request.view_checks = {
        positive:operatorSamples.filter(r=>r.expected).map(r=>r.id),
        negative:operatorSamples.filter(r=>!r.expected).map(r=>r.id)
      };
    }
    if (request.contrast) {
      const pair=[$("positive").value.trim(),$("negative").value.trim()];
      if(pair.some(Boolean)) {
        if(!request.contrast_question || !pair.every(Boolean)) {
          $("contexts").open=true;
          alert("指定测试上文时，请同时填写追问和两段上文。");
          return $(!request.contrast_question?"fixed":pair[0]?"negative":"positive").focus();
        }
        request.contrast_contexts=pair;
      }
    }
    if (!request.task) return $("task").focus();
    if (request.test_target && !reference) return findReference();
    if (request.task===examples.probe && (request.model==="local" || !reference)) {
      return alert("试查知识需要已配置的 AI 模型，并引用要测试的知识。");
    }
    if (request.task.includes("【填写主题】")) {
      $("task").focus();
      return alert("请把【填写主题】改成你想整理的内容。");
    }
    if (!catalogue && request.start > request.end) return alert("起始日期不能晚于结束日期。");
    const key = stamp, mark = dialog("预览整理范围", "<p>正在本机核对群聊范围和待处理消息…</p>");
    alert();
    try {
      const p = await api("preview", request);
      if (key !== stamp || mark !== modalTicket) return;
      if (picker && !picker.matches(request,p)) {
        closeDialog();
        return alert("模型或推理强度与预览不一致。请刷新并重新选择。");
      }
      picker?.observe(p.gateway_capabilities);
      if (request.token_limit && p.budget?.total_tokens!==request.token_limit) {
        closeDialog();
        return alert("未能确认填写的累计上限，任务未启动。请刷新后重新预览。");
      }
      if (request.view_checks && (p.operator_samples?.length!==operatorSamples.length ||
          operatorSamples.some(x=>!p.operator_samples.some(v=>v.id===x.id && v.expected===x.expected)))) {
        closeDialog();
        return alert("当前服务没有确认指定样本，任务未启动。请刷新后重新预览。");
      }
      if (request.view_checks && operatorSamples.some(x=>x.version && p.operator_samples.find(v=>v.id===x.id)?.version!==x.version)) {
        closeDialog();
        return alert("所选样本版本已变化。请移除变更的条目，重新查阅后再指定。");
      }
      if(targets&&Object.entries(targets).some(([k,v])=>p.acceptance?.[k]!==v)){
        closeDialog();
        return alert("服务未确认指定的验收目标，请刷新后重新预览。");
      }
      if (request.exploration && (!p.exploration ||
          request.exploration.items.length!==p.exploration.items?.length ||
          request.exploration.items.some(({id,version},i)=>id!==p.exploration.items[i]?.id || version!==p.exploration.items[i]?.version) ||
          request.exploration.class_id!==(p.exploration.topic?.class_id??null) ||
          request.exploration.class_version!==(p.exploration.topic?.version??null))) {
        closeDialog();
        return alert("服务未确认所选知识和分类版本。请重新选择，任务未启动。");
      }
      const ai=request.model!=="local", unavailable=!!p.acceptance_preview?.blocked?.length;
      const blocked=unavailable || (ai && !catalogue && !p.selected);
      const instructions = [
        p.messages ? "核对通过后可提议补来源，送审和批准需单独操作。" :
          catalogue ? "" : "模型可以查阅本批消息和本群可见知识。草案送审后仍需人工批准。",
        request.parent ? "跟进还会使用上次的任务说明、结果和草案摘要、分类定义。" : "",
        request.recover ? "恢复会重新核对断点内的工具结果，输入变化时需重新整理。" : ""
      ].join("");
      const warnings = (p.warnings || []).map(w=>esc(w)).join(" ");
      const budget = p.budget;
      const token = dialog(recovering?"确认从断点继续":"确认整理范围", `<dl>
        <dt>账号与群</dt><dd>${esc(group.owner)} · ${esc(group.name)}</dd>
        ${p.messages?`<dt>消息范围</dt><dd>仅选中的 ${num(p.selected)} 条消息片段</dd>`:catalogue?`<dt>知识范围</dt><dd>可见知识 ${num(p.knowledge)} 条</dd>`:`<dt>整理时段</dt><dd>${esc(dateRange(p))}（含首尾）</dd>`}
        ${p.object_title?`<dt>引用知识</dt><dd>${esc(p.object_title)}</dd>`:""}
        ${p.exploration?.topic?`<dt>指定分类</dt><dd>${esc(p.exploration.topic.name)} · v${p.exploration.topic.version}</dd>`:""}
        ${p.exploration?.items.length?`<dt>重点核对</dt><dd>${p.exploration.items.map(row=>esc(row.title)+" · v"+row.version).join("、")}</dd>`:""}
        ${p.contrast?`<dt>同句追问</dt><dd>${esc(p.contrast_question || "交给管家拟写")}</dd>`:""}
        ${p.contrast_contexts?.length?`<dt>应关联的上文</dt><dd>${esc(p.contrast_contexts[0])}</dd><dt>不关联的上文</dt><dd>${esc(p.contrast_contexts[1])}</dd>`:""}
        <dt>执行方式</dt><dd>${esc(modelLabel(p))}${p.screen?" · 先筛查长期价值":""}${p.verify_drafts?" · 逐份核验证据":""}${p.test_target?" · 试查引用知识":""}${p.semantic?" · 语义选材对照":""}${p.contrast?" · 同句换语境":""}
          ${p.gateway_capabilities && picker?`<br><small>${esc(picker.status(p.gateway_capabilities.gateway))}</small>`:""}</dd>
        ${recovering?`<dt>恢复位置</dt><dd>第 ${num(job.recovery.batch)} 批 · 第 ${num(job.recovery.round)} 轮</dd>`:""}
        ${ai && budget?`<dt>分析预算</dt><dd class="gov-limits">${p.depth==="extended"?"扩展":"标准"} · 每批最多 ${num(budget.calls)} 次模型调用
          <small>每批最多 ${num(budget.seconds)} 秒 · 全程最多 ${num(budget.total_seconds)} 秒</small>
          <small>${activity.tokenPolicy(budget)}${budget.total_tokens?"。每次请求结束后核算，最后一次可能超出上限。":""}</small>
          ${capacityPreview(p)}</dd>`:""}
        ${catalogue||p.messages?"":`<dt>范围内消息</dt><dd>${num(p.total)} 条，其中待处理 ${num(p.eligible)} 条</dd>
        <dt>本次选中</dt><dd><b>${num(p.selected)} 条</b> · ${num(p.batches)} 批</dd>
        <dt>预计未覆盖</dt><dd>${num(p.remaining)} 条</dd>`}
      </dl>
      ${p.account_rule?`<details class="gov-rule"><summary>随任务提交 · ${esc(p.account_rule.title)} v${num(p.account_rule.revision)}</summary><p>${esc(p.account_rule.text)}</p></details>`:""}
      ${acceptance?.preview(p,recovering||resuming)||""}
      ${samplesSummary(p.operator_samples)}
      ${comparison.summary(p.comparison)}
      ${p.messages?sources.preview(p.messages):batchPlan(p)}
      ${sourcePreview(p.catalog_sources)}
      ${catalogue||p.messages?"":"<small>每批最多 40 条、约 12,000 字，单独分析。只保留完整批次的结果。</small>"}
      ${warnings?`<p class="gov-tip ${p.remaining?"caution":""}">${warnings}</p>`:""}
      ${unavailable?"":blocked?'<p class="gov-tip caution">没有可分析的消息，请更换日期或选择本地体检。</p>'
        :ai?`${instructions ? `<p>${instructions}</p>` : ""}
        <label class="gov-consent"><input type="checkbox" id="gov-consent"><span>我同意本次将任务、${catalogue?(request.catalog_sources?(request.catalog_source_paging?"本次固定范围内按需读取的关联原话和":"已关联原话和"):""):"选中群消息和"}相关知识片段${p.operator_samples?.length?"及我指定的分类样本和预期":""}${p.contrast?"（含追问、测试上文和对照候选）":p.semantic?"（含试查问题和对照候选）":""}发给 ${esc(modelLabel(p))}${p.comparison||p.messages?"。":"，也可按需发送本群已启用视图的名称、规则与历史版本。"}</span></label>`
        :'<p>只在本机保存体检记录，不发送给模型，不修改正式知识。</p>'}`,
        blocked ? "" : recovering ? "确认恢复" : ai ? "开始整理" : "开始体检", async () => {
          if (ai && !$("consent").checked) return;
          const response = await api("start", {...request,token:p.token,consent:ai});
          if (key !== stamp || token !== modalTicket) return;
          unsent.delete(formKey());
          modified = false;
          closeDialog();
          conversation?.retain(job);
          navigate(response.id);
        });
      if($("edit-goals"))$("edit-goals").onclick=()=>{
        closeDialog();
        acceptance.restore(options.acceptance_types,p.acceptance);
        modified=true;
        acceptance.focus();
      };
      if ($("consent")) {
        $("ok").disabled = true;
        $("consent").onchange = () => { $("ok").disabled = !$("consent").checked; };
      }
    } catch (err) {
      if (mark !== modalTicket || revoked(err)) return;
      if (err.status===409 && picker?.active()?.gateway) picker.active().validUntil=0;
      closeDialog();
      alert(message(err));
    }
  }

  function trialLabel(d) {
    if (d.action==="archive_object") return d.archive_stale?"需重新核对":"未送审";
    if (d.trial?.support && d.trial.support.status !== "ok") {
      return d.trial.support.status === "unavailable" ? "证据未能核验" : "证据需复核";
    }
    return ({ok:"试查有改善",warning:"试查需复核",unavailable:"暂未验证"})[d.trial?.status] || "暂未验证";
  }
  function trial(t) {
    if (!t) return '<p class="gov-tip caution">尚无试查记录。</p>';
    const support=t.support;
    return `<p class="gov-tip ${t.status==="ok"?"":"caution"}">${esc(t.summary)}</p>
      ${(t.cases || []).map(q=>`<div class="gov-case">
        <small>${q.positive?"正例 · 应入选":"反例 · 不应入选"}</small>
        <p>${esc(q.text)}</p>
        <small>原库${q.before?"入选":"未入选"} → 草案${q.after?"入选":"未入选"}
          <b class="${q.positive===q.after?"gov-ok":"gov-warn"}">${esc(q.change)}${q.material_changed && q.before && q.after?" · 内容有变":""}</b></small>
        ${q.note?`<small>${esc(q.note)}</small>`:""}
      </div>`).join("")}
      <small>${esc(t.method)}</small>
      ${support?`<h3>证据能否回答</h3><p class="gov-tip ${support.status==="ok"?"":"caution"}">${esc(support.summary)}</p>
        ${support.review?`<p>${esc(support.review)}</p>`:""}
        ${(support.cases||[]).map(q=>`<div class="gov-case"><p>${esc(q.text)}</p>
          <small>${q.positive?"正例":"反例"} · ${esc(q.verdict)}</small></div>`).join("")}
        <small>${esc(support.method)}</small>`:""}
      ${t.whole?`<h3>完整原文对照</h3><small>${esc(t.whole.summary)}</small>
        ${(t.whole.cases||[]).map(x=>`<div class="gov-case"><p>${esc(x.text)}</p><small>${esc(x.verdict)}</small></div>`).join("")}`:""}`;
  }
  function discarded(list) {
    if (!list?.length) return "";
    return `<div class="gov-discarded"><h3>已放弃的试查 <small>${num(list.length)} 条 · 仅供复盘</small></h3>
      ${list.map((item,i)=>`<details id="gov-archived-${i}" ${$("archived-"+i)?.open?"open":""}>
        <summary>${esc(item.title)}<small>${num(item.trial?.cases?.length || 0)} 题</small></summary>
        <div><p>${item.correction?"更正原因":"放弃原因"}　${esc(item.reason || "未单独记录")}</p>
          ${item.correction?`<div class="gov-replaced">${evidence(item.prior_evidence||[],"早先草案的依据")}${evidence(item.correction,"第 "+num(item.corrected_in)+" 批的更正")}</div>`:""}
          ${item.change?`<details><summary>当时拟议的内容</summary><dl>${Object.entries(item.change).map(([k,v])=>`<dt>${esc(labels[k] || k)}</dt><dd>${value(v)}</dd>`).join("")}</dl></details>`:""}
          ${trial(item.trial)}</div>
      </details>`).join("")}</div>`;
  }
  function classTest(test) {
    if (!test) return "";
    return `<h3>独立问法检查</h3>
      <small>只核对分类边界，未评估知识检索效果。</small>
      <p class="gov-tip">${esc(test.summary)}</p>
      ${(test.cases || []).map(q=>`<div class="gov-case">
        <small>${q.expected?"正例 · 应纳入":"反例 · 应排除"}</small>
        <p>${esc(q.text)}</p>
        <small>实际${q.actual?"纳入":"排除"}
          <b class="${q.expected===q.actual?"gov-ok":"gov-warn"}">${q.expected===q.actual?"符合预期":"需复核"}</b>
        </small>
      </div>`).join("")}`;
  }
  function ruleTest(test) {
    const title = "<h3>目录条目实测</h3>";
    if (!test) return title + '<p class="gov-tip">本次没有用具体条目检验规则</p>';
    const cases = test.tests || [];
    return `${title}${test.retested?"<small>已按最终分类条件复核样本。</small>":""}
      ${!test.stats?.operator?'<small>样本由管家选择。请额外核对任务中要求排除的内容。</small>':""}
      <p class="gov-tip ${cases.some(t=>t.passed===false)?"caution":""}">${esc(test.summary)}</p>
      ${cases.map(item=>{
        const verdict = item.actual ? item.expected ? "命中" : "误收" : item.expected ? "漏收" : "正确排除";
        const correct = item.expected === item.actual;
        const name = esc(item.title || "未命名知识");
        const target = Number.isSafeInteger(item.id) && item.id>0 ?
          `<a class="text-link" href="/wiki/${item.id}">${name}</a>` : name;
        return `<div class="gov-case gov-rule">
          <div class="gov-between">${target}<span class="badge ${correct?"positive":"gov-warn"}">${verdict}</span></div>
          <small>${item.operator?"你指定 · ":"管家选取 · "}${item.expected?"应纳入":"应排除"} · 规则${item.rule_match?"命中":"未命中"} · 实际${item.actual?"纳入":"排除"}</small>
          ${item.manual?'<small class="gov-warn">手动例外，需单独核对规则的适用范围。</small>':""}
        </div>`;
      }).join("")}`;
  }
  function value(v) {
    const text = typeof v === "object" && v !== null ? JSON.stringify(v,null,2) : String(v ?? "");
    if (text.length > 280) return `<details><summary>${esc(text.slice(0,85))}… 展开 ${num(text.length)} 字</summary>${esc(text)}</details>`;
    return esc(text) || "（空）";
  }
  function evidence(items,caption="引用的原消息") {
    return `<h3>${esc(caption)} <small>${num(items.length)} 条</small></h3>
      ${items.map(i=>`<blockquote><small title="${esc(i.uid)}">${esc(i.sender || "未记录发言人")}${i.ts?" · "+esc(date(i.ts)):""}</small>${esc(i.text || "未能回读消息内容")}</blockquote>`).join("")}`;
  }
  function inspectDraft(d) {
    const isSent = Number.isSafeInteger(d.proposal_id);
    const stale = d.archive_stale || job.source_stale || d.evidence?.some(item=>item.stale);
    const allowed = ["completed","partial"].includes(job.status) && !stale;
    const fields = d.action === "add_source" ? "<dt>拟补充的来源</dt><dd>将下方原消息关联为这条知识的依据。</dd>" :
      Object.entries(d.after || {}).map(([key,v])=>`<dt>${esc(labels[key] || key)}</dt>
      ${Object.hasOwn(d.before || {},key)?`<dd class="old-value">原内容　${value(d.before[key])}</dd>`:""}
      <dd>${key==="match_mode" && v==="exact"?"精确匹配":value(v)}</dd>`).join("");
    return `<div class="gov-side-body">
      <h3>${esc(d.title)}</h3>
      <small>${esc(actions[d.action])} · ${esc(group.name)}${d.base_version ? " · 依据 v"+num(d.base_version) : ""}</small>
      <dl>${fields}</dl>
      <h3>建议理由</h3><p>${esc(d.reason)}</p>
      ${d.action==="archive_object"?`<h3>归档影响</h3>${archive.effect(d)}
        <p class="gov-tip caution">批准后退出有效知识。原始群聊与历史保留，相关内容仍可能来自其他资料。</p>
        <details><summary>查看节选</summary><p>${esc(d.excerpt)}</p></details>`:`
      ${sources.report(d.source_check)}
      ${evidence(d.evidence || [])}
      <h3>检索对照</h3>${trial(d.trial)}`}
      ${d.target?`<a class="text-link" href="/wiki/${Number(d.target)}">查看当前知识 ${icon("arrow")}</a>`:""}
      </div>
      <div class="gov-review">
        ${isSent ? `<a class="btn btn-primary" href="/inbox/${d.proposal_id}">查看提案 #${d.proposal_id} ${icon("arrow")}</a>`
          :allowed ? '<small>送审不会修改正式知识。</small><button class="btn btn-primary" id="gov-submit">送待审核</button>'
          :`<small>${d.archive_stale?"知识、关联或待审状态已变化，请重新核对。":stale?"原话已变化，请重新整理。":isActive(job)?"任务结束后可送审":"此任务的草案仅供查看"}</small>`}
      </div>`;
  }
  function inspectClass(c) {
    const section = (title,list) => list?.length ? `<h3>${title}</h3><ul>${list.map(s=>`<li>${esc(s)}</li>`).join("")}</ul>` : "";
    return `<div class="gov-side-body">
      <h3>${esc(c.name)}</h3><p>${esc(c.definition)}</p>
      ${section("纳入条件",c.include)}${section("排除条件",c.exclude)}
      ${section("正例",c.examples)}${section("反例",c.counterexamples)}
      ${classTest(c.test)}
      ${ruleTest(c.rule_test)}
      ${c.evidence?.length ? evidence(c.evidence) : ""}
      ${c.view?`<h3>展示建议</h3><p>${esc(({cards:"卡片",list:"列表",timeline:"时间线"})[c.view.layout])} · 当时匹配 ${num(c.matches)} 条知识</p>`:""}
      ${c.based_on?.length ? `<h3>复用的视图</h3><small>按整理时的知识，分别与各视图比较。</small>
        ${c.based_on.map(v=>`<div class="gov-origin-view">
          <div><a class="text-link" href="/views?view=${esc(encodeURIComponent(v.key))}" title="查看当前视图">${esc(v.name)}</a>
            <small>v${num(v.version)} · 匹配 ${num(v.matches)} 条</small></div>
          <div><span>草案新增 ${num(v.added)} 条</span><span>移出 ${num(v.removed)} 条</span></div>
        </div>`).join("")}` : ""}
      <p class="gov-tip">保存后可用于浏览、地图和试查，不会自动发布知识或改变群聊检索。</p>
    </div>
    <div class="gov-review">${["completed","partial"].includes(job.status) ? `
      <a class="btn" href="/views/map?${esc(new URLSearchParams({account:group.account,room:group.room,run:job.id,class:selected.index}).toString())}">${icon("lineage")} 地图对照</a>
      <a class="btn btn-primary" href="/views?${esc(new URLSearchParams({account:group.account,room:group.room,run:job.id,class:selected.index}).toString())}">预览知识视图 ${icon("arrow")}</a>`
      :"<small>完成整理后可预览知识视图</small>"}</div>`;
  }

  function inspect(type, index, from, refresh = false) {
    const d = job?.[type]?.[index];
    if (!d) return closeInspector();
    const key = JSON.stringify([d.action,d.target,d.title,d.reason,d.name,d.definition,d.view]);
    if (refresh && key!==selected.key) {
      closeInspector();
      alert("后续核对改变了草案列表，请重新选择。");
      return;
    }
    selected = {type,index,key};
    if (from) opener = from;
    const previousTop = root.querySelector(".gov-side-body")?.scrollTop || 0;
    const aside = $("inspector");
    update("inspector",`<div class="gov-between"><h2>${type==="classes"?"分类草案":"知识草案"}</h2>
      <button id="gov-unselect" class="quiet" aria-label="关闭草案详情">${icon("close")}</button></div>
      ${type==="classes"?inspectClass(d):inspectDraft(d)}`);
    aside.hidden = false;
    root.classList.add("open");
    root.querySelectorAll(".gov-card").forEach(b=>b.setAttribute("aria-pressed",
      b.dataset.type===type && Number(b.dataset.index)===index));
    if (!refresh) aside.focus();
    else root.querySelector(".gov-side-body").scrollTop = previousTop;
  }
  function closeInspector() {
    root.classList.remove("open");
    $("inspector").hidden = true;
    update("inspector","");
    root.querySelectorAll(".gov-card").forEach(b=>b.setAttribute("aria-pressed","false"));
    selected = null;
    if (opener?.isConnected) opener.focus({preventScroll:true});
    opener = null;
  }
  function submit() {
    const draft = job.drafts[selected.index];
    const key = stamp;
    const token = dialog("送到待审核？", `<dl><dt>知识</dt><dd>${esc(draft.title)}</dd>
      <dt>写入范围</dt><dd>${esc(group.name)}</dd><dt>建议</dt><dd>${esc(actions[draft.action])}</dd></dl>
      ${job.status==="partial"?`<p class="gov-tip caution">上次只完成部分批次，后面的原话可能更正早先说法。请先核对剩余任务和原始证据，补跑不会自动撤下其他任务的草案。</p>`:""}
      ${draft.trial?.support && draft.trial.support.status!=="ok"?`<p class="gov-tip caution">${esc(draft.trial.support.summary)}</p>`:""}
      ${draft.action==="archive_object"?archive.effect(draft):draft.trial?.status==="ok"?"":`<p class="gov-tip caution">${esc(draft.trial?.summary || "尚无检索对照，请谨慎核对。")}</p>`}
      <p>只提交这条草案。正式知识需在待审核页面另行批准。</p>`, "确认送审", async () => {
        const data = await api("submit", {id:job.id, index:draft.index});
        if (stamp !== key || modalTicket !== token) return;
        draft.proposal_id = data.proposal_id;
        closeDialog();
        renderResult();
        $("inspector").focus({preventScroll:true});
        $("live").textContent = "已送审，可查看提案。";
        refreshHistory();
      });
  }

  function cards(type, list, reviewState="") {
    if (!list?.length) return "";
    const classification = type==="classes";
    const change = draft => {
      const after=draft.after || {};
      const summary=after.summary || after.meaning || after.overview || draft.reason;
      return typeof summary==="string" ? esc(summary) : "";
    };
    return `<div class="gov-cards"><header><h3>${classification?"分类草案":"知识草案"} <small>${num(list.length)} 条</small></h3>${reviewState}</header>
      ${list.map((d,i)=>`<button class="gov-card" type="button" data-type="${type}" data-index="${i}" aria-pressed="false">
          <span class="badge">${classification?"试分":esc(actions[d.action])}</span>
          <div><b>${esc(classification?d.name:d.title)}</b>
          ${classification?"":`<span class="gov-change">${change(d)}</span>`}
          <small>${classification && d.view ? "匹配 "+num(d.matches)+" 条知识" :d.action==="archive_object"?"版本 "+num(d.base_version):num(d.evidence?.length)+" 条依据"} · ${classification?"预览视图":d.proposal_id?"提案 #"+num(d.proposal_id):trialLabel(d)}</small></div>
          ${classification?"":`<span class="gov-card-link">${d.proposal_id?"查看详情":d.evidence?.length?"核对原话":"核对详情"}</span>`}
          ${icon("next")}</button>`).join("")}</div>`;
  }
  // Keep open activities and the reader's scroll position intact across polls.
  function update(id,html) {
    const node = $(id);
    if (node.markup===html) return;
    node.markup = html;
    node.innerHTML = html;
  }
  function recoveryBanner(point) {
    if (!point) return "";
    return `<section class="gov-recovery">
      ${icon("clock")}<div>
        <b>可从第 ${num(point.batch)} 批 · 第 ${num(point.round)} 轮继续</b>
        <p>${esc(point.reason)}</p>
        <small>待复核 · ${num(point.tools)} 次工具调用　${num(point.drafts)} 份知识草案　${num(point.classes)} 份分类草案</small>
      </div>
    </section>`;
  }

  function experiment(t) {
    if (!t?.cases?.length) return "";
    const state = (q, side) => {
      const row=q[side];
      if (!row) return "";
      if (side==="semantic" && row.status!=="ok") return '<b class="gov-warn">未评分</b>';
      if (side==="assisted" && !q.triggered) return "视图未触发";
      const label=row.selected?(q.positive?"命中":"误入"):(row.recalled?"召回后未选":"未召回");
      return `<b class="${q.positive===row.selected?"gov-ok":"gov-warn"}">${label}</b>`;
    };
    const picks = (row,label) => {
      if (!row || !Array.isArray(row.first) || !row.first.length) return "";
      const links = row.first.filter(o=>Number.isSafeInteger(o.id) && o.id>0).map(o=>
        `<a href="/wiki/${o.id}">${esc(o.title)}</a>`).join("");
      return `<details class="gov-picks"><summary>${label}选了 ${num(row.selected_count)} 条知识</summary>
        <small>${row.first.length < row.selected_count ? "列出前 "+num(row.first.length)+" 条" : "当时选入的知识"}</small><div>${links}</div>
        ${row.excerpt?`<small>目标入选节选 · v${num(t.version)}</small><div class="gov-quote">${esc(row.excerpt)}</div>`:""}
        </details>`;
    };
    const semantic = q => {
      const s = q.semantic;
      if (!s) return "";
      const views = (s.views || []).map(v=>esc(v.name)+" v"+num(v.version)).join("、");
      const coverage = s.catalogue?.limited ? `<small>从 ${num(s.catalogue.eligible)} 个可用视图中，按本题挑选了 ${num(s.catalogue.shown)} 个交给模型。未入选的视图仍可手动查阅。</small>` : "";
      const kept=Number.isInteger(s.extra_kept)?"，最终采用 "+num(s.extra_kept)+" 个":"";
      const supplement = views ? `<small>尝试补查　${views} · 新增 ${num(s.extra || 0)} 个片段${kept}</small>` : "";
      if (s.status!=="ok") return `<div class="gov-sem-result"><small class="gov-warn">语义对照未评分 · ${esc(s.error)}</small>${coverage}${supplement}</div>`;
      const label = {use:s.selected?"模型采用目标材料":"模型采用了其他材料",
        partial:s.selected?"目标只提供部分依据":"其他材料仅提供部分依据",
        gap:"未找到回答依据", clarify:"需要澄清", skip:"无需知识"}[s.action];
      return `<div class="gov-sem-result"><small>语义对照　${state(q,"semantic")}　${esc(label || "")}</small>${coverage}${supplement}
        ${s.first_pass?`<small>补查前${s.first_pass.selected?"已入选":"未入选"} · 补查后${s.selected?"入选":"未入选"}</small>`:""}
        ${picks(s,"语义筛选")}</div>`;
    };
    const compared = t.cases.filter(q=>q.semantic?.status==="ok");
    const probed=compared.filter(q=>q.semantic.views?.length && Number.isInteger(q.semantic.extra_kept));
    const unused=probed.filter(q=>q.semantic.extra_kept===0);
    const followups=probed.length?`另有 ${num(probed.length)} 题按分类补查，其中 ${num(unused.length)} 题未采用新增片段。`:"";
    const pair=t.cases.filter(q=>q.context);
    const verdict=pair.length===2 && pair.every(q=>q.semantic?.status==="ok")?
      pair.every(q=>q.positive===q.semantic.selected)?"同句换语境符合预期":"同句换语境需复查":"同句换语境未完全评分";
    const contrast=pair.length?`<div class="gov-pair"><b>${esc(verdict)}</b><p>“${esc(pair[0].text)}”</p>
      ${pair.map(q=>`<article><small>${q.positive?"预期关联":"预期不关联"} · ${state(q,"semantic")}</small><span>${esc(q.context)}</span></article>`).join("")}
      <small>${pair[0].supplied?"上文由管理员提供。":"上文由管家模拟。"}原检索只使用追问，语义对照还会根据上文查找、筛选知识。</small></div>`:"";
    const summary = t.cases.some(q=>q.semantic) ? `<p class="gov-sem-note">语义对照已评分 ${num(compared.length)} 题 · 正例漏选 ${num(compared.filter(q=>q.positive && !q.semantic.selected).length)} 题 · 反例误入 ${num(compared.filter(q=>!q.positive && q.semantic.selected).length)} 题。${followups}仅供比较，未更改群聊检索。</p>` : "";
    return `${contrast}${summary}<details><summary>查看 ${num(t.cases.length)} 个问法${t.view?" · "+esc(t.view):""}</summary>
      ${t.cases.map(q=>`<div class="gov-case"><small>${q.positive?"正例":"反例"}</small>${q.context?`<small>${q.supplied?"指定上文":"模拟上文"} · ${esc(q.context)}</small>`:""}<p>${esc(q.text)}</p>
        <small>原检索 ${state(q,"baseline")} ${q.assisted?" · 视图辅助 "+state(q,"assisted"):""}</small>
        ${q.baseline.literal_sources>1?`<small class="gov-warn">候选中有 ${num(q.baseline.literal_sources)} 个来源包含完整引文，请核对出处。</small>`:""}
        ${picks(q.baseline,"原检索")}${q.triggered?picks(q.assisted,"视图辅助"):""}${semantic(q)}</div>`).join("")}
      <small>${esc(t.method)}</small></details>`;
  }
  function auditReport(f) {
    const a=f.view_audit;
    const captions={extra:"可能误收",missing:"可能漏收",unsure:"依据不足",agree:"意见一致"};
    const row = x=>`<article class="gov-audit-row">
      <div><b>${captions[x.outcome]}</b><a href="/wiki/${Number(x.id)}" class="text-link">${esc(x.item.title)}</a></div>
      <small>${x.actual?"当时已归入":"当时未归入"} · #${Number(x.id)} · v${num(x.version)}${x.item.book?" · "+esc(x.item.book):""}</small>
      <p>${esc(x.reason)}</p>
      <details><summary>核对当时的节选</summary><p>${esc(x.item.text||"无正文节选")}</p></details>
    </article>`;
    const issues=a.rows.filter(x=>x.outcome!=="agree"), ok=a.rows.filter(x=>x.outcome==="agree");
    return `<section class="gov-audit"><h3>${esc(a.criteria.name)} · ${a.page?"草稿 · 第 "+num(a.page)+" 组":"v"+num(a.version)}</h3>
      <small>抽查时的资料与规则。模型只看到了主题说明和资料节选，未看到原先是否归入。请核对原文后再判断。</small>
      ${issues.map(row).join("")}
      ${ok.length?`<details><summary>意见一致 · ${num(ok.length)} 条</summary>${ok.map(row).join("")}</details>`:""}
    </section>`;
  }

  function auditFollowup() {
    const report=job.findings.find(x=>x.view_audit)?.view_audit;
    if (!report || !$("editor").hidden) return;
    const rows=report.rows.filter(x=>x.outcome==="missing" || x.outcome==="extra");
    if (!rows.length) return;
    const overwrite=unsent.has(formKey());
    dialog("选择要采用的判断",`<p>勾选你已核实的分歧，作为下一次整理的指定样本。不会保存视图或调用模型。</p>
      ${overwrite?'<p class="gov-tip caution">这会替换本任务尚未发送的补充指令和样本。</p>':""}
      <div id="gov-audit-picks">${rows.map((r,i)=>`<label><input type="checkbox" value="${i}"><span>
      <b>${r.pick==="in"?"应归入":"应排除"} · ${esc(r.item.title)}</b> <small>#${Number(r.id)} · v${num(r.version)}</small>
      <small>${esc(r.item.text||"无正文节选")}</small>
      <small>模型意见　${esc(r.reason)}</small></span></label>`).join("")}</div>`,
      "准备整理任务",()=>{
        const chosen=selectedRows();
        if (!chosen.length) return;
        unsent.delete(formKey());
        closeDialog();
        editor(job);
        operatorSamples=chosen.map(r=>({id:r.id,title:r.item.title,expected:r.pick==="in",version:r.version,book:r.item.book}));
        $("task").value="请重新核对「"+report.criteria.name+"」的规则和收录范围。参照我已核实的分类样本，检查可能的漏收和误收，提出可持续匹配的新视图并试算。不要手选凑分。";
        modified=true;
        hint();
        $("task").focus();
      });
    const selectedRows=()=>Array.from($("audit-picks").querySelectorAll("input:checked"),el=>rows[Number(el.value)]);
    $("ok").disabled=true;
    $("audit-picks").onchange=()=>{
      const chosen=selectedRows();
      const overflow=["in","out"].some(p=>chosen.filter(r=>r.pick===p).length>8);
      $("ok").disabled=overflow || !chosen.length;
      $("modal-error").hidden=!overflow;
      $("modal-error").textContent=overflow?"每组最多采用 8 条。":"";
    };
  }

  async function resumeTopics(){
    if (!job?.discover || isActive(job) || $("dialog").open) return;
    const key=stamp, id=job.id;
    const request={mode:"catalog",model:job.model,resume_trial:id};
    if (job.target_id) request.target_id=job.target_id;
    if (job.effort && (job.target_id || job.model!=="account")) request.effort=job.effort;
    const pending=dialog("核对上次试分","<p>正在检查当时的资料和步骤…</p>","",null);
    try {
      const pre=await api("preview",request);
      if (key!==stamp || modalTicket!==pending || job?.id!==id)return;
      if (picker && !picker.matches(request,pre)) {
        closeDialog();
        return alert("模型或推理强度已变化，请重新选择。");
      }
      const trial=pre.discovery;
      const ticket=dialog("从上次试分继续",`<p>${esc(group.name)} · ${num(trial.rows.length)} 条资料</p>
        <p>有 ${num(trial.rechecked)} 步可在本机重新验证。预计还需最多 ${num(trial.calls)} 次常规调用，另预留两次格式纠错。</p>
        ${trial.basis?`<p>保留 ${num(trial.basis.reused)} 条原判断，仅继续核对 ${num(trial.basis.pending.length)} 条${trial.basis.fill?"未归入项":"新增资料"}。</p>`:""}
        <details><summary>核对原范围和建议</summary><p>${esc(trial.guidance||"未填写分类建议")}</p>
        ${trial.rows.map(r=>`<p><b>${esc(r.title)}</b> ${esc(r.book)}<br>${esc(r.text)}</p>`).join("")}</details>
        <p>材料、主题或结果核对不符时停止。旧记录保留，续跑结果单独记录。</p>
        <label class="gov-consent"><input id="gov-consent" type="checkbox">同意仅将未完成步骤需要的材料和主题发给 ${esc(modelLabel(pre))}</label>`,
        "继续试分",async()=>{
          if (!$("consent").checked || key!==stamp || job?.id!==id)return;
          const result=await api("start",{...request,consent:true,token:pre.token});
          if(key!==stamp||modalTicket!==ticket)return;
          closeDialog();navigate(result.id);
        });
      $("ok").disabled=true;
      $("consent").onchange=()=>{ $("ok").disabled=!$("consent").checked; };
    } catch(err) {
      if(key!==stamp||modalTicket!==pending||revoked(err))return;
      closeDialog();alert(message(err));
    }
  }
  function probeReport(p) {
    const status={use:"有可用材料",gap:"未找到依据",partial:"只支持部分内容",clarify:"需消除歧义",skip:"语境已足够"};
    const rows=(records,expanded)=>records.map(z=>`<details class="gov-probe-row" ${expanded?"open":""}>
        <summary>${esc(z.title)} ${z.extra?'<b>分类补回</b>':z.title_match?'<b>标题定位</b>':""}</summary>
        <p>${esc(z.snippet)}${z.clipped?"…":""}</p><a class="text-link" href="/wiki/${Number(z.id)}">核对知识 ${icon("arrow")}</a>
      </details>`).join("");
    return `<div class="gov-finding">
      <h3>${esc(p.question)}</h3>${p.context?`<p>上文　${esc(p.context)}</p>`:""}
      <p>初查判断　${status[p.first]}${p.extra?" → "+status[p.after]:""}</p>
      <p>${p.selected.length?"补查方向　"+p.selected.map(esc).join("、"):"模型没有请求分类补查。"}</p>
      <h3>实际入选 · ${num(p.evidence.length)} 个片段</h3>
      ${rows(p.evidence,true)||'<small>没有片段进入最终选材。</small>'}
      <details class="gov-probe-raw"><summary>查看初查候选 · ${num(p.original.length)} 个</summary>${rows(p.original,false)}</details>
      ${p.supplements?.length?`<details class="gov-probe-raw"><summary>查看分类补查候选 · ${num(p.supplements.length)} 个</summary>${rows(p.supplements,false)}</details>`:""}
      <small>这里只显示节选。片段可能属于同一条知识。本次只检查选材，未生成回复。请结合完整资料判断是否可用。</small></div>`;
  }

  function topicSummary(r) {
    const report=r.findings?.find(f=>f.discovery)?.discovery;
    if(r.status!=="completed" || !Array.isArray(report?.rows)) return "";
    const rows=report.rows;
    const assigned=rows.filter(row=>row.accepted?.length);
    const disputed=rows.filter(row=>row.disputed?.length);
    const retained=disputed.filter(row=>row.accepted?.length);
    const checks=report.checks || [];
    const passed=checks.filter(test=>test.outcome==="passed").length;
    const unsure=checks.filter(test=>test.outcome==="unsure").length;
    return `<div class="gov-topic-summary">
      <span>核对 <b>${num(rows.length)}</b> 条知识</span>
      <span><b>${num(assigned.length)}</b> 条归入 <b>${num(r.classes?.length || 0)}</b> 个主题</span>
      <span><b>${num(rows.length-assigned.length)}</b> 条暂未归类</span>
      ${disputed.length?`<small>${num(disputed.length)} 条有分歧${retained.length?"，其中 "+num(retained.length)+" 条保留了双方都认可的归属":""}。</small>`:""}
      ${checks.length?`<small>留出对照 ${num(checks.length)} 对　符合预期 ${num(passed)}　不符 ${num(checks.length-passed-unsure)}　无法判定 ${num(unsure)}</small>`:""}
    </div>${r.summary?`<details class="gov-comparison-note"><summary>查看方案对照</summary><p>${esc(r.summary)}</p></details>`:""}`;
  }

  function pendingTopics(r, resultPath) {
    const report=r.findings?.find(f=>f.discovery)?.discovery;
    if (!Array.isArray(report?.rows)) return "";
    const review=report.rows.filter(row=>row.disputed?.length || !row.accepted?.length);
    if(!review.length) return "";
    const check=row=>`<li>
      <div><b>${esc(row.title)}</b>
        <small>${row.accepted?.length?"保留 · "+esc(row.accepted.join("、")):"暂不归类"}</small>
        ${row.disputed?.length?`<small>有分歧 · ${esc(row.disputed.join("、"))}</small>`:""}
      </div>
      ${Number.isSafeInteger(row.id)?`<button type="button" class="text-link" data-source="${row.id}">查找原话</button>`:""}
    </li>`;
    return `<details class="gov-unresolved" ${review.length<=3?"open":""}>
      <summary>需要核对的归属 · ${num(review.length)} 条</summary>
      <ul>${review.slice(0,6).map(check).join("")}</ul>
      <a class="text-link" href="${esc(resultPath+"&compare=1")}">${review.length>6?"查看全部分歧和依据":"对照初判与复核"} ${icon("arrow")}</a>
    </details>`;
  }

  function findings(r) {
    const rows = (r.findings || []).filter((f,i)=>!f.discovery && (i < r.inventory_count || f.experiment || f.detail!==r.summary));
    const lead=f=>{
      const item=f.archive_candidate;
      if(!item)return "";
      if(item.stale)return '<p class="gov-tip">版本、影响或待审状态已变，请重新核对。</p>';
      return `<p><a href="/wiki/${item.id}" class="text-link">查看条目 #${item.id} · v${item.version}</a>
        ${r.status==="completed"?`<button type="button" class="btn" data-archive-lead="${item.id}">核对归档影响</button>`:""}</p>`;
    };
    const card = f => f.topic_probe?probeReport(f.topic_probe):f.view_audit?auditReport(f):`<div class="gov-finding"><b>${esc(f.title)}</b><p>${esc(f.detail)}</p>${lead(f)}${experiment(f.experiment)}${sources.report(f.source_check)}${comparison.summary(f.comparison,r.comparison_stale)}${(f.objects || []).map(o=>`<p><a class="text-link" href="/wiki/${Number(o.id)}">${esc(o.title)} · ${num(o.links)} 条关联</a> <button class="text-link" data-source="${Number(o.id)}">查找原话</button></p>`).join("")}</div>`;
    const count = Math.min(r.inventory_count || 0,rows.length);
    const browse='<button class="text-link" data-overlaps>查看当前重复与同源线索</button>';
    if (r.model==="local") return rows.map(card).join("")+(count?browse:"");
    // Validation notes already have a chronological place in the conversation.
    // Preserve them here for results-only readers, separate from governance outputs.
    const notes=[];
    const findings=rows.slice(count).filter(f=>{
      if(!f.title?.endsWith("未执行") || Object.keys(f).some(k=>k!=="title" && k!=="detail"))return true;
      notes.push(f);
      return false;
    });
    return findings.map(card).join("") +
      (notes.length?`<details class="gov-inventory"><summary>未执行的请求 · ${num(notes.length)} 条</summary>${notes.map(card).join("")}</details>`:"") +
      (count?`<details class="gov-inventory">
      <summary>知识库盘点与来源缺口 · ${num(count)} 项</summary>${rows.slice(0,count).map(card).join("")}${browse}</details>`:"");
  }

  // ── 程序回执（仅 detail.program_receipts）：独立分页状态，安全的 textContent 渲染 ─────────────
  function newProgramReceiptState(jobId, scopeKey){ return {jobId, scopeKey, present:false, available:false, error:null, items:[], total:0, limit:null, truncated:false, nextBefore:null, skipped:0, firstSkipped:0, olderSkipped:0, partial:false, olderPartial:false, loading:false, loadError:""}; }
  function programReceiptKey(item){ const base = item && typeof item === "object" ? String(item.op_key == null ? "" : item.op_key) + "\u0000" + String(item.attempt == null ? "" : item.attempt) : ""; return base === "\u0000" ? JSON.stringify(item) : base; }
  function dedupeReceiptItems(list){ const seen = new Set(), out = []; (Array.isArray(list) ? list : []).forEach(item => { if (!item || typeof item !== "object") return; const key = programReceiptKey(item); if (seen.has(key)) return; seen.add(key); out.push(item); }); return out; }
  function mergeFreshReceiptItems(incoming, oldItems){ const fresh = dedupeReceiptItems(incoming), seen = new Set(fresh.map(programReceiptKey)); return fresh.concat((Array.isArray(oldItems) ? oldItems : []).filter(item => { const key = programReceiptKey(item); if (seen.has(key)) return false; seen.add(key); return true; })); }
  function appendOlderReceiptItems(oldItems, incoming){ const out = Array.isArray(oldItems) ? oldItems.slice() : [], seen = new Set(out.map(programReceiptKey)); (Array.isArray(incoming) ? incoming : []).forEach(item => { if (!item || typeof item !== "object") return; const key = programReceiptKey(item); if (seen.has(key)) return; seen.add(key); out.push(item); }); return out; }
  function receiptCount(value){ const n = Number(value); return Number.isFinite(n) && n >= 0 ? Math.trunc(n) : 0; }
  function clearProgramReceiptsDom(){ const node = $("program-receipts"); if (!node) return; node.replaceChildren(); node.hidden = true; }
  function resetProgramReceiptsState(){ programReceiptSeq++; programReceiptRun = null; programReceiptState = null; clearProgramReceiptsDom(); }
  function acceptProgramReceiptsFromDetail(detail){
    if (!group) { resetProgramReceiptsState(); return; }
    const id = detail && detail.id != null ? String(detail.id) : "", skey = keyOf(group), previous = programReceiptState, same = !!(previous && previous.jobId === id && previous.scopeKey === skey);
    programReceiptSeq++;
    if (programReceiptRun) { programReceiptRun = null; if (previous) previous.loading = false; }
    const state = same ? previous : newProgramReceiptState(id, skey); programReceiptState = state; state.loading = false; state.loadError = "";
    if (!detail || !Object.prototype.hasOwnProperty.call(detail, "program_receipts") || detail.program_receipts === undefined || detail.program_receipts === null) { state.present = false; state.available = false; state.error = null; state.items = []; state.total = 0; state.limit = null; state.truncated = false; state.nextBefore = null; state.skipped = 0; state.firstSkipped = 0; state.olderSkipped = 0; state.partial = false; state.olderPartial = false; return; }
    state.present = true; const page = detail.program_receipts;
    if (!page || typeof page !== "object" || page.available !== true) {
      state.available = false; state.error = page && typeof page.error === "string" ? page.error : "receipt_unavailable"; state.items = []; state.total = 0; state.limit = page && Number.isFinite(Number(page.limit)) ? Number(page.limit) : null; state.truncated = false; state.nextBefore = null; state.skipped = receiptCount(page && page.skipped); state.firstSkipped = state.skipped; state.olderSkipped = 0; state.partial = !!(page && page.partial); state.olderPartial = false; return;
    }
    const incoming = Array.isArray(page.items) ? page.items : []; state.available = true; state.error = null;
    state.items = same ? mergeFreshReceiptItems(incoming, previous.items) : dedupeReceiptItems(incoming);
    state.total = Number.isFinite(Number(page.total)) ? Math.max(0, Math.trunc(Number(page.total))) : state.items.length;
    state.limit = Number.isFinite(Number(page.limit)) ? Number(page.limit) : null; state.truncated = !!page.truncated; state.nextBefore = page.next_before !== null && page.next_before !== undefined ? page.next_before : null;
    const firstSkipped = receiptCount(page.skipped); if (!same) { state.olderSkipped = 0; state.olderPartial = false; } state.firstSkipped = firstSkipped; state.skipped = firstSkipped + state.olderSkipped; state.partial = !!page.partial || state.olderPartial; state.loadError = "";
  }
  async function loadOlderProgramReceipts(){
    const state = programReceiptState, targetId = state && state.jobId, cursor = state ? state.nextBefore : null;
    if (!state || !state.present || !state.available || cursor === null || programReceiptRun) return;
    if (!job || String(job.id) !== targetId || state.scopeKey !== keyOf(group)) return;
    const capturedStamp = stamp, capturedScope = keyOf(group), seq = ++programReceiptSeq, run = {seq, targetId, cursor, scopeKey:capturedScope}; programReceiptRun = run; state.loading = true; state.loadError = ""; renderProgramReceipts();
    try {
      // 只重取同一 detail 的较旧回执页：范围和任务由当前上下文确定，游标完全取服务端 next_before。
      const next = await api("detail", {id:targetId, program_before:cursor});
      if (programReceiptRun !== run || seq !== programReceiptSeq || capturedStamp !== stamp || capturedScope !== keyOf(group) || programReceiptState !== state || !job || String(job.id) !== targetId) return;
      if (!next || typeof next !== "object" || String(next.id) !== targetId) throw new Error("加载到的回执不属于当前任务，已忽略。");
      const page = next.program_receipts; state.loading = false; programReceiptRun = null;
      if (!page || typeof page !== "object") { state.loadError = "服务端没有返回更早的程序回执，请稍后重试。"; renderProgramReceipts(); return; }
      if (page.available !== true) { state.loadError = page.error === "receipt_store_absent" ? "更早的程序回执存储不存在，无法继续加载。" : "更早的程序回执暂时无法读取，请稍后重试。"; renderProgramReceipts(); return; }
      const incoming = Array.isArray(page.items) ? page.items : [], previousCursor = state.nextBefore;
      state.items = appendOlderReceiptItems(state.items, incoming);
      state.total = Number.isFinite(Number(page.total)) ? Math.max(state.items.length, Math.trunc(Number(page.total))) : Math.max(state.items.length, state.total);
      if (Number.isFinite(Number(page.limit))) state.limit = Number(page.limit);
      state.truncated = !!page.truncated; state.nextBefore = page.next_before !== null && page.next_before !== undefined ? page.next_before : null;
      const skip = receiptCount(page.skipped); state.olderSkipped += skip; state.skipped = state.firstSkipped + state.olderSkipped; if (page.partial) state.olderPartial = true; state.partial = !!state.partial || !!page.partial;
      if (state.nextBefore !== null && String(state.nextBefore) === String(previousCursor)) { state.loadError = "更早回执的游标没有前进，已停止继续加载；请稍后刷新任务重试。"; state.nextBefore = null; }
      // 故意不使用 next 的其他字段：分页响应绝不能替换 job、任务状态、摘要或正在查看的其他详情。
      renderProgramReceipts();
    } catch (err) {
      if (programReceiptRun !== run || seq !== programReceiptSeq || capturedStamp !== stamp || capturedScope !== keyOf(group) || programReceiptState !== state) return;
      if (revoked(err)) return;
      programReceiptRun = null; state.loading = false; state.loadError = "加载更早的程序回执未完成：" + message(err) + " 当前任务详情不受影响，请稍后重试。"; renderProgramReceipts();
    }
  }

  const GOV_RECEIPT_PROGRAMS = {"content.fingerprint":"内容指纹", "duplicates.analyze":"重复分析", "longtext.align":"长文对齐", "provenance.reconcile":"来源对账", "rules.trial":"规则试查", "changeset.verify":"变更检查", "retrieval.compare":"检索对照"};
  const GOV_RECEIPT_STATES = {started:"已开始", completed:"已完成", failed:"失败", cancelled:"已取消"};
  const GOV_RECEIPT_ERRORS = {program_error:"程序执行失败", timeout:"程序执行超时", cancelled:"执行已取消", revoked:"访问权限已变化", worker_bootstrap_error:"程序启动失败"};
  const GOV_RECEIPT_PARAMS = {normalization:"文本归一方式", similarity_threshold:"相似度阈值", max_pairs:"最多比较对数", unit:"对齐单位", ignore_whitespace:"忽略空白", k:"前列结果数"};
  const GOV_RECEIPT_NORMALIZATIONS = {exact:"精确匹配", trim:"去除首尾空白", collapse_whitespace:"合并连续空白", nfkc_collapse:"统一字符形式并合并空白", raw:"原文"};
  const GOV_RECEIPT_UNITS = {line:"按行", paragraph:"按段落"};
  function receiptEl(tag, className, text){ const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined && text !== null) node.textContent = String(text); return node; }
  function receiptText(value, fallback){ return typeof value === "string" && value.trim() ? value : (fallback || ""); }
  function receiptParamValue(key, value){
    if (key === "normalization") return (GOV_RECEIPT_NORMALIZATIONS[String(value)] || "按服务端规则") + "（" + String(value) + "）";
    if (key === "unit") return (GOV_RECEIPT_UNITS[String(value)] || "按服务端单位") + "（" + String(value) + "）";
    if (typeof value === "boolean") return value ? "是（true）" : "否（false）";
    if (typeof value === "number") return String(value);
    if (typeof value === "string") return value;
    if (value === null || value === undefined) return "未设置";
    try { return JSON.stringify(value); } catch { return String(value); }
  }
  function receiptAppendParamList(parent, label, params){
    const wrap = receiptEl("div", "gov-receipt-params"); wrap.append(receiptEl("span", "gov-receipt-field-label", label));
    const keys = params && typeof params === "object" && !Array.isArray(params) ? Object.keys(params) : [];
    if (!keys.length) { wrap.append(receiptEl("span", "gov-receipt-muted", "未公开参数（没有可公开参数或已省略）。")); parent.append(wrap); return; }
    keys.forEach(key => wrap.append(receiptEl("span", "gov-receipt-param", (GOV_RECEIPT_PARAMS[key] || "公开参数") + "（" + key + "）：" + receiptParamValue(key, params[key])))); parent.append(wrap);
  }
  function receiptOutputSummary(output){
    if (!output || typeof output !== "object") return "";
    const summary = output.summary && typeof output.summary === "object" ? output.summary : null; if (!summary) return "";
    const count = key => Number.isFinite(Number(summary[key])) ? Number(summary[key]) : null;
    if (count("item_count") !== null) {
      const bits = ["条目 " + count("item_count")];
      if (count("duplicate_group_count") !== null) bits.push("重复组 " + count("duplicate_group_count"));
      if (count("exact_group_count") !== null) bits.push("精确重复组 " + count("exact_group_count"));
      if (count("unique_content_count") !== null) bits.push("唯一内容 " + count("unique_content_count"));
      if (count("candidate_pair_count") !== null) bits.push("候选对 " + count("candidate_pair_count"));
      if (count("returned_pair_count") !== null) bits.push("已返回对 " + count("returned_pair_count"));
      if (count("shared_source_group_count") !== null) bits.push("共享来源组 " + count("shared_source_group_count"));
      return "输出摘要：" + bits.join(" · ") + "。";
    }
    if (Number.isFinite(Number(output.matched_units))) return "输出摘要：匹配单元 " + output.matched_units + " / 左侧 " + (output.left_units == null ? "—" : output.left_units) + " / 右侧 " + (output.right_units == null ? "—" : output.right_units) + "。";
    return "";
  }

  function renderReceiptArtifacts(card, item){
    const block = receiptEl("section", "gov-receipt-artifacts"); block.append(receiptEl("h5", "", "产物"));
    const list = Array.isArray(item.artifacts) ? item.artifacts.filter(a => a && typeof a === "object") : [];
    if (!list.length) { block.append(receiptEl("p", "gov-receipt-muted", item.state === "failed" || item.state === "cancelled" || item.state === "started" ? "未生成可公开产物。" : "未记录可公开产物。")); }
    else list.forEach(art => {
      const row = receiptEl("div", "gov-receipt-artifact"); row.dataset.receiptArtifact = "";
      row.append(receiptEl("strong", "gov-receipt-artifact-name", receiptText(art.name, "未命名产物")));
      if (typeof art.media_type === "string" && art.media_type) row.append(receiptEl("span", "gov-receipt-media", art.media_type));
      if (Number.isFinite(Number(art.size_bytes))) row.append(receiptEl("span", "gov-receipt-size", num(Number(art.size_bytes)) + " 字节"));
      if (typeof art.sha256 === "string" && art.sha256) { const digest = receiptEl("code", "gov-receipt-sha", art.sha256); digest.dataset.receiptArtifactSha = ""; row.append(digest); }
      block.append(row);
    });
    if (item.artifacts_truncated === true) block.append(receiptEl("p", "gov-receipt-note warn", "仅显示前 " + list.length + " 个产物，其余产物已省略。"));
    card.append(block);
  }
  function renderReceiptOutput(card, item){
    const block = receiptEl("section", "gov-receipt-output-block"); block.append(receiptEl("h5", "", "输出"));
    const meta = [];
    if (Number.isFinite(Number(item.output_chars))) meta.push("原始输出 " + num(Number(item.output_chars)) + " 字符");
    if (Number.isFinite(Number(item.output_bytes))) meta.push(num(Number(item.output_bytes)) + " 字节");
    if (typeof item.output_sha256 === "string" && item.output_sha256) meta.push("摘要 " + item.output_sha256);
    if (item.output_truncated === true) {
      block.append(receiptEl("p", "gov-receipt-note warn", "输出过长，已省略原始正文；仅保留长度与摘要。"));
      if (typeof item.output_preview === "string" && item.output_preview.trim()) block.append(receiptEl("p", "gov-receipt-preview", item.output_preview));
      if (meta.length) block.append(receiptEl("p", "gov-receipt-output-meta", meta.join(" · ")));
    } else if (item.output && typeof item.output === "object") {
      const summarized = receiptOutputSummary(item.output); if (summarized) block.append(receiptEl("p", "gov-receipt-output-summary", summarized));
      const details = receiptEl("details", "gov-receipt-fold"); details.dataset.receiptOutput = "";
      const chars = Number.isFinite(Number(item.output_chars)) ? Number(item.output_chars) : 0;
      details.append(receiptEl("summary", "", "查看结构化输出（" + num(chars) + " 字符）"));
      let pretty = ""; try { pretty = JSON.stringify(item.output, null, 2); } catch { pretty = String(item.output); }
      details.append(receiptEl("pre", "gov-receipt-pre", pretty)); block.append(details);
      if (meta.length) block.append(receiptEl("p", "gov-receipt-output-meta", meta.join(" · ")));
    } else {
      const message = item.state === "started" ? "输出尚未生成。" : (item.state === "failed" || item.state === "cancelled" ? "没有可用输出。" : "输出不可用或未公开，仅保留记录元数据。");
      block.append(receiptEl("p", "gov-receipt-muted", message)); if (meta.length) block.append(receiptEl("p", "gov-receipt-output-meta", meta.join(" · ")));
    }
    card.append(block);
  }

  function receiptPickMapped(obj, keys){ const out = {}; if (!obj || typeof obj !== "object") return out; keys.forEach(key => { if (Object.prototype.hasOwnProperty.call(obj, key)) out[key] = obj[key]; }); return out; }
  function receiptPublicSnapshot(item){
    const snapshot = receiptPickMapped(item, ["op_key","attempt","state","program","program_version","purpose","input_refs","started_at","updated_at","finished_at","error_code","output","output_preview","output_truncated","output_chars","output_bytes","output_sha256","artifacts_truncated"]);
    const pub = item.public_args && typeof item.public_args === "object" ? receiptPickMapped(item.public_args, ["schema","program","program_version","params","input_sha256","materials_sha256","ref_count","op_key","analysis"]) : {}; if (pub.params && typeof pub.params === "object") pub.params = receiptPickMapped(pub.params, ["normalization","similarity_threshold","max_pairs","unit","ignore_whitespace","k"]); if (pub.analysis) pub.analysis = receiptPickMapped(pub.analysis,["label_source","limitations"]); snapshot.public_args = pub;
    snapshot.artifacts = (Array.isArray(item.artifacts) ? item.artifacts : []).filter(a => a && typeof a === "object").map(a => receiptPickMapped(a, ["name","media_type","sha256","size_bytes"])); return snapshot;
  }
  function renderReceiptCard(item, index){
    const card = receiptEl("article", "gov-receipt"); card.dataset.programReceipt = String(index); card.dataset.receiptState = String(item.state || ""); if (item.op_key != null) card.dataset.receiptKey = String(item.op_key);
    const rawPurpose = receiptText(item.purpose, "公开目的未记录或不可用。");
    if (rawPurpose.length > 160) {
      const fold = receiptEl("details", "gov-receipt-purpose gov-receipt-long"); fold.dataset.receiptPurposeFold = "";
      fold.append(receiptEl("summary", "", "公开目的：" + rawPurpose.slice(0, 72) + "…（展开 " + rawPurpose.length + " 字）"));
      const full = receiptEl("p", "gov-receipt-purpose-full", rawPurpose); full.dataset.receiptPurpose = ""; fold.append(full); card.append(fold);
    } else { const purpose = receiptEl("h4", "gov-receipt-purpose", rawPurpose); purpose.dataset.receiptPurpose = ""; card.append(purpose); }
    const top = receiptEl("div", "gov-receipt-head"); const badge = receiptEl("span", "gov-receipt-state", GOV_RECEIPT_STATES[item.state] || "状态未知"); badge.dataset.receiptStateLabel = ""; top.append(badge);
    const attempt = Number.isFinite(Number(item.attempt)) ? Number(item.attempt) : null; top.append(receiptEl("span", "gov-receipt-attempt", attempt && attempt > 0 ? "第 " + attempt + " 次尝试" : "尝试序号未记录")); card.append(top);
    const facts = receiptEl("dl", "gov-receipt-facts");
    const fact = (label, value) => { const row = receiptEl("div", "gov-receipt-fact"); row.append(receiptEl("dt", "", label)); const dd = receiptEl("dd", ""); if (value && typeof value === "object" && value.nodeType === 1) dd.append(value); else dd.textContent = String(value == null ? "—" : value); row.append(dd); facts.append(row); };
    const program = receiptText(item.program, "未知程序"), version = receiptText(item.program_version, "未记录");
    fact("程序版本", (GOV_RECEIPT_PROGRAMS[program] || "未登记程序") + "（" + program + "） · 版本 " + version);
    if (typeof item.error_code === "string" && item.error_code) fact("失败", (GOV_RECEIPT_ERRORS[item.error_code] || (item.state === "cancelled" ? "执行已取消" : "执行失败")) + "（" + item.error_code + "）");
    const timeFact = (label, key, value) => { if (typeof value !== "string" || !value) { fact(label, "未记录"); return; } const time = receiptEl("time", "gov-receipt-time", value); time.dataset.receiptTime = key; time.setAttribute("datetime", value); fact(label, time); };
    timeFact("开始时间", "started", item.started_at); timeFact("结束时间", "finished", item.finished_at); if (item.updated_at && item.updated_at !== item.finished_at) timeFact("最后更新", "updated", item.updated_at);
    const refs = Array.isArray(item.input_refs) ? item.input_refs.filter(x => typeof x === "string" || typeof x === "number").map(String) : []; const refWrap = receiptEl("span", "gov-receipt-refs"); if (refs.length) refs.forEach(ref => refWrap.append(receiptEl("span", "gov-receipt-ref", ref))); else refWrap.textContent = "未公开材料标签（无或已省略）。"; fact("材料标签", refWrap);
    const publicArgs = item.public_args && typeof item.public_args === "object" ? item.public_args : null; receiptAppendParamList(facts, "公开参数", publicArgs ? publicArgs.params : null);
    if (publicArgs?.analysis && typeof publicArgs.analysis === "object") {
      const analysis = publicArgs.analysis;
      fact("判断依据", {server_baseline:"服务端已核对基线",operator:"人工指定样本",model_proposed:"模型拟定样本，不能作为独立质量验收",mixed:"混合样本，需逐项核对来源"}[analysis.label_source] || "未说明标签来源");
      if (typeof analysis.limitations === "string") fact("适用限制", analysis.limitations);
      else if (Array.isArray(analysis.limitations)) fact("适用限制", analysis.limitations.filter(v=>typeof v==="string").join("；"));
    }
    card.append(facts);
    renderReceiptOutput(card, item); renderReceiptArtifacts(card, item);
    const raw = receiptEl("details", "gov-receipt-raw"); raw.dataset.receiptRaw = ""; raw.append(receiptEl("summary", "", "高级：查看此回执的公开 JSON")); let pretty = ""; try { pretty = JSON.stringify(receiptPublicSnapshot(item), null, 2); } catch { pretty = "{}"; } raw.append(receiptEl("pre", "gov-receipt-pre", pretty)); card.append(raw);
    return card;
  }

  function renderProgramReceipts(){
    const node = $("program-receipts"); if (!node) return; const state = programReceiptState;
    if (!state || !state.present || !group || state.scopeKey !== keyOf(group)) { node.replaceChildren(); node.hidden = true; return; }
    node.replaceChildren(); node.hidden = false;
    node.dataset.empty = String(state.error==="receipt_store_absent" ||
      (state.available && !state.items.length && !state.total && !state.partial && !state.skipped && !state.truncated && !state.loadError));
    const head = receiptEl("div", "gov-receipts-head"); head.append(receiptEl("h3", "", "程序回执")); if (state.available) { const counts = receiptEl("span", "gov-receipts-count", "共 " + num(state.total) + " 条 · 已显示 " + num(state.items.length) + " 条"); counts.dataset.receiptCount = ""; head.append(counts); }
    node.append(head);
    const footerText = "仅展示公开审计元数据、公开参数与产物摘要；不提供下载、任意文件路径、原始材料正文或完整内部输出。";
    if (!state.available) {
      let text = "程序回执当前不可用；仅显示任务原有详情。";
      if (state.error === "receipt_store_absent") text = "本次没有程序回执记录，不影响查看工具调用。";
      else if (state.error === "receipt_store_unreadable") text = "程序回执暂时无法读取；任务详情与其他结果仍可正常查看，请稍后刷新任务重试。";
      const note = receiptEl("p", "gov-receipts-note" + (state.error === "receipt_store_absent" ? "" : " warn"), text); note.dataset.receiptsNotice = state.error || "unavailable"; node.append(note, receiptEl("p", "gov-receipts-scope-note", footerText)); return;
    }
    if (state.skipped > 0) node.append(receiptEl("p", "gov-receipts-note warn", "有 " + num(state.skipped) + " 条回执记录损坏或不可读，已跳过；部分记录可能不完整，仅展示可用内容。"));
    else if (state.partial) node.append(receiptEl("p", "gov-receipts-note warn", "部分回执的公开元数据或产物信息不完整，仅展示可用内容。"));
    if (!state.items.length) node.append(receiptEl("p", "gov-receipts-empty", "当前没有可公开的程序回执记录。"));
    else state.items.forEach((item, index) => node.append(renderReceiptCard(item, index)));
    if (state.loadError) { const err = receiptEl("p", "gov-receipts-note warn", state.loadError); err.setAttribute("role", "alert"); err.dataset.receiptsLoadError = ""; node.append(err); }
    if (state.nextBefore !== null) {
      const remaining = Math.max(0, state.total - state.items.length); const button = receiptEl("button", "btn gov-receipts-more", state.loading ? "正在加载更早记录…" : (remaining > 0 ? "加载更早记录（剩余 " + num(remaining) + " 条）" : "加载更早记录")); button.type = "button"; button.dataset.receiptsMore = ""; button.disabled = !!state.loading; button.onclick = () => loadOlderProgramReceipts(); node.append(button);
    } else if (state.items.length) node.append(receiptEl("p", "gov-receipts-end", "已显示全部可读取的程序回执。"));
    node.append(receiptEl("p", "gov-receipts-scope-note", footerText));
  }

  function catalogReadingMeter(r) {
    const reading=r.reading_progress, sources=r.source_progress;
    const validCount=value=>Number.isSafeInteger(value) && value>=0;
    const invalid=value=>value?.valid===false || ["invalidated","stale","revoked"].includes(value?.status);
    const read=reading?.complete_objects ?? reading?.complete;
    const total=reading?.total_objects ?? reading?.total;
    const sourceRead=sources?.read ?? sources?.read_messages;
    const material=invalid(reading) ? "<span>材料需重新核对</span>" : validCount(read) && validCount(total) && total>0
      ? `<span>已读材料 <b>${num(read)} / ${num(total)}</b> 份</span>` : "<span>材料按需读取</span>";
    const source=invalid(sources) ? "<span>来源需重新核对</span>" : validCount(sourceRead) && validCount(sources?.readable)
      ? `<span>已读来源 <b>${num(sourceRead)} / ${num(sources.readable)}</b> 条</span>` : "<span>来源按需读取</span>";
    return material+source;
  }

  function renderResult() {
    const r = job, live = isActive(r), local = r.model === "local";
    const executionKey=stamp+"/"+keyOf(group)+"/"+r.id;
    if (executionViewKey!==executionKey) {
      executionViewKey=executionKey;
      if ($("execution")) $("execution").open=live;
    }
    const latest = r.events?.at(-1) || r.steps?.at(-1);
    const parts = [modelLabel(r),r.screen?"先筛查长期价值":"", r.source_refs?.length?"仅选中原话":r.mode==="catalog"?(r.catalog_sources?"现有知识与关联原话":"仅现有知识"):dateRange(r), r.mode==="incremental"?"增量":"", r.object_title];
    const batches = r.batch_count ? `<span>完成 <b>${num(r.finished_batches)} / ${num(r.batch_count)}</b> 批</span>` : "";
    const count = r.remaining > 0 ? `<span>未覆盖 <b>${num(r.remaining)}</b> 条</span>` : "";
    const day = r.mode==="member_day";
    const name = r.archive_ids ? "归档知识" : r.probe_topics ? "分类试问" : r.sequence ? "核对目录缺项" : r.discover ? "按内容试分" : r.audit_view ? "分类抽查" : day ? "成员近况" : r.source_refs?.length ? "核对来源" : r.compare_ids?.length ? "知识比对" : r.recover ? "断点恢复" : r.parent ? "跟进任务" : "整理任务";
    $("result").hidden = false;
    conversation?.render(r);
    const heading = String(r.task || "").trim().split(/\n|(?<=[。！？])/u)[0];
    $("name").textContent = heading || name;
    $("name").title = heading ? name+" · "+heading : name;
    if (conversation) $("metadata").textContent=[date(r.created_at),group.name,...parts].filter(Boolean).join(" · ");
    update("request",esc(r.task));
    update("outcome",`<h3>${day?"单日试算":r.archive_ids?local?"本机申请":"管家评估":local?"本地体检":"知识管家"}</h3>${status(r)}<small>${esc(date(r.created_at))}</small>${r.account_rule?`<small>${esc(r.account_rule.title)} · v${num(r.account_rule.revision)}</small>`:""}`);
    update("meter",`${r.mode==="catalog" && r.catalog_source_paging===true?catalogReadingMeter(r):r.source_refs?.length?`<span>核对进度 <b>${num(r.processed_parts)} / ${num(r.selected_parts)}</b> 段</span>`:r.mode==="catalog"?`<span>可见知识 <b>${num(r.knowledge)}</b> 条</span>`:`<span>范围内 <b>${num(r.total)}</b> 条</span>
       <span>选中 <b>${num(r.selected)}</b> 条</span><span>${local?"本地盘点":"完整检查"} <b>${num(r.processed)}</b> 条</span>${count}${batches}
       ${r.selected_parts?`<span>本次进度 <b>${num(r.processed_parts)} / ${num(r.selected_parts)}</b> 段</span>`:""}`}
       ${r.usage?.calls?`<span>模型 ${num(r.usage.calls)} 次 · ${r.usage.estimated?"约 ":""}${num(r.usage.tokens)} token</span>`:""}
       ${r.usage?.unknown_calls?`<span>另有 ${num(r.usage.unknown_calls)} 次用量未知</span>`:""}
       ${!local && r.budget?.tokens===null && r.budget.total_tokens?`<span>累计上限 ${num(r.budget.total_tokens)} token</span>`:""}
       ${!local && r.depth?`<span>${r.depth==="extended"?"扩展":"标准"}预算</span>`:""}`);
    activity.render(r);
    renderProgramReceipts();
    workbench?.render(r);
    if ($("execution-summary")) {
      const steps=r.events?.length || r.steps?.length || 0;
      const tools=r.events?.filter(e=>e.kind==="tool").length || 0;
      $("execution-summary").textContent=tools?num(tools)+" 次工具调用":num(steps)+" 步";
    }
    const unsupported = r.test_target && !live && (r.findings || []).some(f=>f.experiment?.status==="unavailable");
    const summary = live ? latest?.label || "正在准备本次任务…" : r.summary || "没有保存任务摘要";
    const submitted=r.drafts.filter(d=>Number.isSafeInteger(d.proposal_id) && d.proposal_id>0);
    const sent=submitted.length;
    const reviewLink=sent===1?`<a class="text-link" href="/inbox/${submitted[0].proposal_id}" target="_blank" rel="noopener">查看提案 #${submitted[0].proposal_id} ${icon("arrow")}</a>`
      :sent?`<a class="text-link" href="/inbox">查看审核进度 ${icon("arrow")}</a>`:"";
    const reviewState=!live && r.drafts.length
      ? `<div class="gov-review-state">${sent?"已送审 "+num(sent)+" 份":"尚未送审"} ${reviewLink}</div>`:"";
    const headline=topicSummary(r) || (r.status==="completed" && conversation
      ? conversation.summary(summary)
      : `<p class="${live?"gov-working":r.status==="failed"?"gov-failure":""}">${esc(summary)}</p>`);
    const statement=r.acceptance_result?.status==="unmet"?
      `<details><summary>查看模型总结（以实际成果为准）</summary>${headline}</details>`:headline;
    update("conclusion",`${acceptance?.result(r)||""}${statement}
      ${r.sequence?`<p class="gov-tip${r.source_stale?" caution":""}">${r.source_stale?"原帖或相邻目录发生了变化，需重新对齐。":"仅核对选中原帖与相邻两段。作者和版本需人工确认，不记入增量。"}</p>`:""}
      ${r.source_refs?.length?`<p class="gov-tip${r.source_stale?" caution":""}">${r.source_stale?"引用、目标或所选背景已变化，请重新查找。":"本次仅核对 "+num(r.source_refs.length)+" 条所选消息片段，未检查整天消息。"} </p>`:""}
      ${r.samples_stale?'<p class="gov-tip caution">指定样本已变化，请重新选择并预览。当前任务不能用于生成新版视图。</p>':samplesSummary(r.operator_samples)}
      ${r.batch_plan?.some(b=>b.split?.length)?batchPlan(r):""}
      ${unsupported?'<p class="gov-tip caution">试查未能评分。请先核对报告中的正文和索引状态，暂时无法判断检索效果。</p>':""}
      ${!live && !r.events?.length && r.steps?.length?'<p class="gov-tip">这项旧任务只保存了步骤摘要，无法补看工具原始输出或恢复断点。重新整理会创建新任务。</p>':""}
      ${r.recovery?recoveryBanner(r.recovery):""}
      ${r.continued_by?`<a class="gov-successor" data-run="${esc(r.continued_by)}" href="${esc(link(r.continued_by))}">断点已转到续跑任务，查看进度和结果 ${icon("next")}</a>`:""}
      ${!live && !day && !r.source_refs?.length && !r.continued_by && !local && r.remaining?`<p class="gov-tip caution">仍有 ${num(r.remaining)} 条未完整处理。${r.mode==="incremental"?"补跑会排除已完成的分段。":"补跑只检查当前任务中未完成的分段，不影响全群增量。"}</p>`:""}`);
    const resultPath="/views?"+new URLSearchParams({account:group.account,room:group.room,ideas:1,focus:r.id});
    const mapPath="/views/map?"+new URLSearchParams({account:group.account,room:group.room,
      ...(r.classes?.length>1?{batch:r.id}:{run:r.id,class:0})});
    const topics=!live && r.classes?.length ? `<div class="gov-topic-actions">
      ${["completed","partial"].includes(r.status)?`<a class="btn btn-primary" href="${esc(mapPath)}#topics">${icon("lineage")} 查看本次知识地图</a>`:""}
      ${r.discover && r.status==="completed"?`<a class="text-link" href="${esc(resultPath)}&amp;compare=1">逐条核对分组 ${icon("arrow")}</a>`:""}
      <a class="text-link" href="${esc(resultPath)}">在知识库查看本次主题 ${icon("arrow")}</a>
      <small>${r.discover?"只展示两次判断共同支持的归属。":""}查看草案不会发布。</small></div>` : "";
    update("outputs",`${memberDay.result(r)}${cards("drafts",r.drafts,reviewState)}${topics}${pendingTopics(r,resultPath)}${cards("classes",r.classes)}
      ${discarded(r.discarded)}
      ${findings(r)}`);
    outcomes?.render(r);
    if (selected) inspect(selected.type,selected.index,null,true);
    conversation?.afterRender(r);
    $("live").textContent = stateLabel(r) + (latest?.label?" · "+latest.label:"");
    if (!$("editor").hidden) return;
    $("follow").hidden = false;
    if (live) {
      update("follow",'<small>离开页面后任务仍会继续。</small><button class="btn" id="gov-stop">请求停止</button>');
    } else if (r.archive_ids) {
      update("follow",`<small>申请只会在单独送审和批准后生效。</small><a class="btn" href="/inbox">查看待审核 ${icon("arrow")}</a>`);
    } else if (r.probe_topics) {
      const back="/views?"+new URLSearchParams({account:group.account,room:group.room,ideas:1,focus:r.probe_topics.run});
      const map="/views/map?"+new URLSearchParams({account:group.account,room:group.room,batch:r.probe_topics.run});
      update("follow",`<small>没有修改分类或知识。</small>
        <a class="btn" href="${esc(map)}#topics">本批地图</a><a class="btn" href="${esc(back)}">返回本批主题 ${icon("arrow")}</a>`);
    } else if (r.sequence) {
      update("follow",`<small>请对照群聊原文后再决定是否送审。</small><a class="btn" href="/studio#lab/history">返回群友原话</a>`);
    } else if (r.discover) {
      const ok=r.findings.some(f=>f.discovery);
      if(ok && r.classes?.length && r.status==="completed" && conversation && !composerFolded) {
        editor(r,{quiet:true});
        return;
      }
      const canResume=!ok&&!r.continued_by&&r.events?.some(e=>["checkpoint","model"].includes(e.kind)&&e.status==="ok")&&canUseModel(r);
      update("follow",`<small>${ok?"复核分歧尚未纳入，不改动原知识。":r.continued_by?"已有完成的续跑任务。":"试分未完成，可重新选择范围。"}</small>
        ${canResume?'<button class="btn" id="gov-resume-trial">继续试分</button>':""}
        ${ok && r.status==="completed"?'<button class="btn" id="gov-continue">补充指令</button>':""}
        <a class="btn btn-primary" href="${ok?resultPath+"&compare=1":"/views?ideas=1"}">${ok?"逐条核对分组":"回到管家试分"} ${icon("arrow")}</a>`);
    } else if (r.audit_view) {
      const differs=r.findings.some(x=>x.view_audit?.rows.some(i=>["missing","extra"].includes(i.outcome)));
      const enabled=canUseModel(r);
      update("follow",`
        <a class="btn" href="/views?${r.audit_view.run?"ideas=1&focus="+encodeURIComponent(r.audit_view.run):"view="+encodeURIComponent(r.audit_view.key)}">${r.audit_view.run?"返回试分":"返回视图"}</a>
        ${differs && enabled?'<button class="btn btn-primary" id="gov-adopt">用分歧准备新任务</button>':""}
        <button class="btn" id="gov-continue">补充指令</button>`);
    } else if (r.source_refs?.length) {
      update("follow",`<small>仅核对来源 · 不记入增量进度</small>
        <button class="btn" data-source="${Number(r.object)}">重新查找</button>
        ${!r.source_stale && r.recovery?`<button class="btn btn-primary" id="gov-recover">从断点继续</button>`:""}`);
    } else if (day) {
      const handoff = r.status==="completed" && r.daily && !r.daily.stale;
      update("follow",`<small>单日工作稿 · 未更新正式知识</small>
        <button class="btn" id="gov-day-open">按日查看</button>
        ${handoff?`<button class="btn btn-primary" id="gov-continue">${icon("bot")} 交给管家复查</button>`:""}`);
    } else {
      const retry = !local && !r.continued_by && (r.remaining || ["failed","cancelled"].includes(r.status));
      if (conversation && !composerFolded && r.status==="completed" && !r.continued_by && !r.recovery && !retry) {
        editor(r,{quiet:true});
        return;
      }
      const continueText = unsent.has(formKey()) ? "继续编辑" : "补充指令";
      update("follow",`<small>${r.recovery?"恢复会重新核对已保存的断点。":"继续核对需重新确认范围。"}</small>
        ${retry ? `<button class="btn" id="gov-again">${r.remaining?"补跑未完成部分":"重新整理"}</button>` : ""}
        <button class="btn ${r.recovery || r.work_items?.some(i=>!i.receipt)?"":"btn-primary"}" id="gov-continue">${icon("records")} ${continueText}</button>
        ${r.recovery ? `<button class="btn btn-primary" id="gov-recover">${icon("arrow")} 从断点继续</button>` : ""}`);
    }
  }

  async function loadJob(id) {
    const key = stamp, sequence = ++detailSeq;
    clearTimeout(poll);
    try {
      const requested=Date.now();
      const next = await api("detail",{id,show_thought:true});
      if (key !== stamp || sequence !== detailSeq || next.id !== id) return;
      const schedule=prepareThoughts(next,requested);
      const initial = !job;
      const changed = JSON.stringify(next) !== JSON.stringify(job);
      for(const event of job?.events||[])delete event.thought;
      job = next;
      schedule();
      acceptProgramReceiptsFromDetail(next);
      alert();
      if (changed) renderResult(); else renderProgramReceipts();
      if(initial) {
        const url=new URLSearchParams(location.search);
        if (url.get("run")===id && url.has("step") && !activity.locate(Number(url.get("step"))))
          alert("这项任务未保存所选步骤。可以查看已有的执行记录和摘要。");
      }
      if (isActive(job)) poll = setTimeout(()=>loadJob(id), document.hidden ? 4500 : 1200);
      else {
        refreshHistory();
        if (job.mode==="incremental" && job.model!=="local") updateOrigin();
      }
    } catch (err) {
      if (key !== stamp || sequence !== detailSeq) return;
      if (revoked(err)) return;
      alert(message(err), job ? "retry" : "reload");
    }
  }
  async function updateOrigin() {
    const key = keyOf(group);
    try {
      const fresh = await api("options");
      const current = fresh.groups.find(g=>keyOf(g)===key);
      if (current && key===keyOf(group)) group.since = current.since;
    } catch { /* The server validates the increment start again on preview. */ }
  }
  function sourceRef(id,title,source_refs) {
    return {id,source_refs,title:"核对原话 · "+title+" · "+num(source_refs.length)+" 段"};
  }
  function prepareSource(item,picks) {
    const model=preferredAI();
    if (!model || !picks.length) return;
    const open=()=>{
      if (!job) modified=false;
      unsent.delete(keyOf(group)+"/new");
      navigate("");
      activateAI(model);
      $("batches").value="1";
      $("verify").checked=false;
      updateReference({...sourceRef(item.id,item.name,picks.map(i=>i.ref)),
        rows:picks.map((i,k)=>({title:(k?"背景":"拟补来源")+" · "+i.sender+" · "+date(i.ts),
          detail:i.text.length>160?i.text.slice(0,160)+"…":i.text}))});
      const days=picks.map(i=>i.day).sort();
      range("range",days[0],days.at(-1));
      $("task").value="请独立核对原话和知识，留意后续更正。依据充分时只补来源，否则记录原因。";
      modified=true;
      $("task").focus();
    };
    if (job?unsent.get(keyOf(group)+"/new"):modified && $("task").value.trim()) {
      dialog("准备核对来源？","<p>将替换当前未发送的任务说明、引用和分类样本。预览时可查看即将发送的消息。</p>","替换并准备",open);
    } else open();
  }
  function comparisonRef(items) {
    return {title:"比对 "+items.length+" 条 · "+items.map(i=>i.name+" #"+i.id).join("、"),compare_ids:items.map(i=>i.id),
      rows:items.map(i=>({title:(i.name||"未命名")+" #"+i.id+" · v"+i.version,
        detail:[i.book,i.domain,i.author,i.local?"本群":"共享",i.sources?"关联 "+i.sources+" 条消息":"暂无直接来源"].filter(Boolean).join(" · ")}))};
  }
  const comparisonTask="请核对各条目的核心含义、适用范围和问法。区分名称相同、同一对象和知识重复，列出能相互补充的内容、分歧和有待核对的原话。只记录意见。";
  async function loadComparison(params) {
    const prior=stamp;
    const raw=params.get("compare").split(",");
    const ids=raw.map(Number);
    const model=preferredAI();
    if(!model) return alert("比对需要手动启用本机模型。");
    if (Number(params.get("account"))!==group.account || Number(params.get("room"))!==group.room ||
        ids.length<2||ids.length>8||new Set(ids).size!==ids.length||
        raw.some((v,i)=>!/^\d+$/.test(v)||!Number.isSafeInteger(ids[i])||ids[i]<1)) {
      return alert("比对名单无效，请回到试分处重新选择。");
    }
    try {
      // Opening a comparison link must not contact a gateway, even for metadata.
      const pre=await api("options",{prepare_comparison:ids});
      if (stamp!==prior||job||modified||$("task").value.trim()) return;
      activateAI(model);
      updateReference(comparisonRef(pre.comparison.items));
      range("catalog");
      $("task").value=comparisonTask;
      modified=true;
      $("task").focus();
    }catch(err){if(stamp===prior&&!revoked(err))alert(message(err));}
  }
  function prepareComparison(items) {
    const model=preferredAI();
    if (!model || items.length<2 || items.length>8) return;
    const open=()=>{
      if (!job) modified=false;
      unsent.delete(keyOf(group)+"/new");
      navigate("");
      activateAI(model);
      updateReference(comparisonRef(items));
      range("catalog");
      $("task").value=comparisonTask;
      modified=true;
      $("task").focus();
    };
    if (job?unsent.get(keyOf(group)+"/new"):modified && ($("task").value.trim() || reference || operatorSamples.length)) {
      dialog("准备比对任务？","<p>将替换当前未发送的任务说明、引用和分类样本，仍会先预览范围。</p>","替换并准备",open);
    } else open();
  }
  async function coverage() {
    const key = stamp;
    const ticket = dialog("增量进度", "<p>正在按当前消息版本核对已完成的批次…</p>");
    try {
      const fresh = await api("coverage");
      if (stamp !== key || modalTicket !== ticket) return;
      group.since = fresh.since;
      options.today = fresh.today;
      const when = new Intl.DateTimeFormat("zh-CN",{timeZone:options.timezone,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});
      const prepare = (mode,from,to) => {
        if (key!==stamp || ticket!==modalTicket) return;
        const open = () => {
          if (!job) modified=false;
          unsent.delete(keyOf(group)+"/new");
          navigate("");
          updateReference(null);
          $("probe").checked=$("semantic").checked=$("verify").checked=false;
          const model=preferredAI();
          if (model) activateAI(model);
          $("task").value=mode==="range"?
            "复查这一天的群聊，核对原话与已有知识。先列出重复、冲突和需要更正的内容，只对有明确证据的变更给出草案。":
            "整理本次新增和变更的消息。先查现有知识和来源，区分更正、重复和仍待确认的说法，给出可追溯的整理建议并试查。";
          range(mode,from,to);
          if (!from) $("from").value="";
          modified=true;
          if (!model) alert("本次只能在本地体检，不会记录增量进度。");
          $(from?"task":"from").focus();
        };
        const existing=job?unsent.get(keyOf(group)+"/new"):null;
        if (existing || (!job && modified && ($("task").value.trim() || reference || operatorSamples.length))) {
          dialog("准备新任务？","<p>新任务会替换本群尚未发送的任务说明和引用。不会立即调用模型。</p>","替换并准备",open);
        } else open();
      };
      window.renderGovCoverage($("modal-content"),fresh,{esc,num,date:v=>when.format(v),group,prepare});
    } catch(err) {
      if (stamp === key && ticket===modalTicket && !revoked(err)) $("modal-content").textContent=message(err);
    }
  }

  function stop() {
    const key = stamp;
    const token = dialog("停止本次整理？",
      "<p>已完成的批次会保留。管家将停止后续处理，不会把当前未完成批次计入进度。</p>", "确认停止", async () => {
        await api("cancel",{id:job.id});
        if (token !== modalTicket || stamp !== key) return;
        closeDialog();
        stamp++;
        loadJob(job.id);
      });
  }

  async function refreshHistory() {
    const key = ++historyTicket;
    const list = $("runs");
    try {
      const {runs} = await api("history");
      if (key !== historyTicket) return;
      const id = new URLSearchParams(location.search).get("run");
      const scroll = list.scrollTop;
      update("runs", runs.map(row=>`<a data-state="${esc(stateColor(row))}" href="${esc(link(row.id))}" data-run="${esc(row.id)}" ${row.id===id?'aria-current="page"':""}>
        <b>${esc(row.task)}</b><small>${status(row)} ${esc(date(row.created_at))}</small></a>`).join("") ||
        "<small>还没有任务。开始整理后可在这里查看进度。</small>");
      conversation?.filterRecent();
      list.scrollTop = scroll;
    } catch (err) {
      if (key === historyTicket && !revoked(err)) {
        if (list.markup) alert("任务列表更新失败，保留上次结果。请点击列表旁的刷新。");
        else list.textContent = message(err);
      }
    }
  }
  function showList(open) {
    root.classList.toggle("show-list",open);
    $("list").setAttribute("aria-expanded",open);
  }
  function navigate(id) {
    const target = link(id);
    if (location.pathname + location.search !== target) history.pushState(null,"",target);
    renderPage();
  }
  function renderPage() {
    if (!group) return;
    memo();
    stamp++;
    detailSeq++; resetProgramReceiptsState();
    workbench?.reset();
    outcomes?.reset();
    conversation?.reset();
    composerFolded=false;
    clearTimeout(poll);
    closeDialog();
    closeInspector();
    showList(false);
    clearThoughts();
    job = null;
    executionViewKey = "";
    recovering = resuming = modified = false;
    $("result").hidden = $("welcome").hidden = $("editor").hidden = $("follow").hidden = true;
    activity.reset();
    for (const name of ["request","outcome","meter","conclusion","outputs","follow"]) update(name,"");
    $("stream").scrollTop = 0;
    $("live").textContent = "";
    $("task").value = "";
    $("composer-title").replaceChildren();
    updateReference(null);
    alert();
    const params = new URLSearchParams(location.search);
    const id = params.get("run");
    refreshHistory();
    if (id) {
      $("name").textContent = "正在读取任务…";
      loadJob(id);
    } else {
      $("name").textContent = "新任务";
      $("welcome").hidden = false;
      const oid = Number(params.get("object"));
      editor(null,{object:Number.isSafeInteger(oid) && oid > 0 ? oid : null});
      if (params.get("intent")==="archives" && Number(params.get("room"))===group.room &&
          Number(params.get("account"))===group.account) {
        archive.open(null,null,true);
      } else if (params.get("intent")==="archive" && Number(params.get("room"))===group.room) {
        const item=Number(params.get("item"));
        if(Number.isSafeInteger(item)&&item>0)archive.open(item);
        else alert("请从知识条目重新进入归档。");
      } else if (params.has("compare") && !modified && !reference) {
        loadComparison(params);
      } else if (params.get("intent")==="classes" && !modified && !reference) {
        prepareClassCheck(params);
      } else if (["organize","relate"].includes(params.get("intent")) && !modified && !reference) {
        prepareExploration(params);
      } else if (params.get("intent")==="source" && reference?.id && !modified) {
        sources.open(reference.id,options.models.some(m=>m.id!=="local"),group.name);
      } else if (params.get("intent")==="probe" && !modified) {
        chooseProbe();
      } else if (params.get("intent")==="view" && !modified) {
        chooseViewTask();
      }
    }
  }

  async function prepareExploration(params) {
    const ids=params.has("ids")?params.get("ids").split(",").map(Number):[];
    const class_id=params.has("cid")?Number(params.get("cid")):null;
    if (Number(params.get("account"))!==group.account || Number(params.get("room"))!==group.room ||
        (class_id!==null && (params.get("intent")!=="organize" || !Number.isSafeInteger(class_id) || class_id<=0)) ||
        !ids.every(id=>Number.isSafeInteger(id)&&id>0) || new Set(ids).size!==ids.length || ids.length>8)
      return alert("请从本群知识库重新选择要整理的资料。");
    const ticket=stamp;
    const current=()=>ticket===stamp && !modified && !job && !reference && !$("task").value;
    try {
      const data=await AdminUI.api("/api/views/exploration",{method:"POST",json:{...scope(),ids,class_id}});
      if(current())fillExploration(params.get("intent"),data);
    } catch(err) {
      if(current()&&!revoked(err))alert("所选资料已变化或不可见，请回知识库重新选择。");
    }
  }
  function fillExploration(intent, {items=[],topic=null}={}) {
    const model=preferredAI(), relation=intent==="relate";
    if(!model)return alert("请先为知识管家配置模型。");
    const anchor=items.map(row=>"#"+row.id).join("、");
    const title=relation?"发现关系":topic?"补充归类":"语义归类";
    const pick=items.length?"完整阅读 "+anchor+"。":"";
    const task=relation?
      (pick||"请从本群现有知识中自行挑选一个主题。")+
      "从正文出发，探索其他条目，核对已登记的联系。找出一条值得补充的直接关系，说明方向、依据与不确定之处，准备关系建议。":
      (topic?"核对正式分类 #"+topic.class_id+" 的边界。"+(pick||"从这个分类的待复核和新条目中挑选一组，完整阅读。")+
        "只修订这个分类，保留其他判断。":
        (pick||"请从本群现有知识中自行挑选一组有联系的内容。")+
        "查阅已有正式分类，按知识的主要含义和用途决定新建还是补充，准备一份语义归类工作稿。")+
      "逐条说明纳入、排除或暂缓的理由，引用原句。遇到只提及相关词的条目，结合上下文判断。";
    activateAI(model);
    $("probe").checked=$("semantic").checked=$("contrast").checked=$("screen").checked=false;
    if($("catalog-sources"))$("catalog-sources").checked=false;
    operatorSamples=[];
    $("depth").value="extended";
    acceptance?.restore(options.acceptance_types,relation?{relation:1}:{semantic:1});
    if(items.length||topic){
      const exploration={kind:relation?"relation":"semantic",items:items.map(({id,version})=>({id,version})),
        class_id:topic?.class_id??null,class_version:topic?.version??null};
      updateReference({exploration,items,title:[title,topic?.name,items.length?"已选 "+items.length+" 条":"自动挑选"].filter(Boolean).join(" · ")});
    }
    $("task").value=task+"证据不足请说明缺口。只准备工作稿，不送审。";
    range("catalog");
    modified=true;
    hint();
    $("task").focus();
  }
  async function prepareClassCheck(params) {
    // Resolve titles only in the authorized scope. Never copy URL text into the task.
    const ids=["left","right"].map(k=>Number(params.get(k)));
    if (Number(params.get("account"))!==group.account || Number(params.get("room"))!==group.room ||
        !ids.every(id=>Number.isSafeInteger(id)&&id>0) || ids[0]===ids[1])
      return alert("请从本群知识库重新选择两个正式分类。");
    const ticket=stamp;
    const current=()=>ticket===stamp && !modified && !reference && !job && !$("task").value;
    try {
      const catalog=await AdminUI.api("/api/views/classification_catalog",{method:"POST",json:scope()});
      if(!current())return;
      const pair=ids.map(id=>catalog.classes.find(c=>c.class_id===id && c.status==="active"));
      if(!pair.every(Boolean))return alert("分类已停用或不在本群，请重新选择。");
      const model=$("model").value!=="local";
      $("probe").checked=$("semantic").checked=$("contrast").checked=false;
      if($("catalog-sources"))$("catalog-sources").checked=false;
      const titles=pair.map(c=>"「"+c.definition.name+"」").join(" 与 ");
      $("composer-title").hidden=false;
      $("composer-title").textContent="核对分类 · "+titles;
      $("task").value="请先读取正式分类 #"+ids[0]+" 和 #"+ids[1]+"，再对比共同条目和各自独有的条目。举例说明哪些归类合理、哪些可能放错了。只给建议，证据不足的请标出。";
      range("catalog");
      modified=true;
      hint();
      $("task").focus();
      if(!model)alert("已准备核对说明。调用分类工具需要配置管家模型。");
    } catch {
      if(current())alert("无法核对当前分类，请回知识库重选。");
    }
  }
  function chooseProbe() {
    $("task").value = examples.probe;
    const model = preferredAI();
    if (model) activateAI(model);
    $("probe").checked = true;
    $("semantic").checked = $("contrast").checked = false;
    $("fixed").value=$("positive").value=$("negative").value="";
    $("contexts").open=false;
    range("catalog");
    modified = true;
    $("task").focus();
    if (!model) return alert("试查知识需要配置 AI 模型。可先到检索实验室做本地试查。");
    if (!reference) findReference();
  }
  function prepareArchiveSearch(query) {
    const model=preferredAI();
    if(!model)return alert("当前未启用管家模型，可直接选择条目核对。");
    const prepare=()=>{
      if(!job)modified=false;
      unsent.delete(keyOf(group)+"/new");
      navigate("");
      activateAI(model);
      $("probe").checked=false;
      range("catalog");
      const target=query||"【填写主题】";
      const prefix="请查找";
      $("task").value=prefix+target+"中值得撤下的过期或重复资料，逐项查看原有内容和关联。只列出有依据的归档线索，保留有独立用途的资料。";
      modified=true;
      $("task").focus();
      $("task").setSelectionRange(prefix.length,prefix.length+target.length);
    };
    if(job?unsent.get(keyOf(group)+"/new"):modified&&($("task").value.trim()||reference||operatorSamples.length)) {
      return dialog("准备清理调查？","<p>会替换尚未发送的新任务草稿。只准备查找说明，不会自动运行。</p>","替换并准备",prepare);
    }
    prepare();
  }
  function chooseViewTask() {
    $("probe").checked = false;
    $("task").value = examples.class;
    const model = preferredAI();
    if (model) activateAI(model);
    range("catalog");
    modified = true;
    const index = $("task").value.indexOf("【填写主题】");
    $("task").focus();
    $("task").setSelectionRange(index,index+6);
    if (!model) alert("需要配置 AI 模型才能由管家提出视图。也可在知识库直接创建。");
  }
  function loadModels() {
    if (!options.startupModels) options.startupModels=options.models;
    const [first,...others]=options.startupModels;
    const stages=group.model_stages||[];
    options.models=stages.length?[first,group.account_model,...others]:options.startupModels;
    if(!stages.includes("curator")&&stages.length&&others.length)options.models=[first,...others,group.account_model];
    if (picker) options.models=picker.load(options.models,group);
    $("model").replaceChildren(...options.models.map(m=>new Option(m.label,m.id)));
  }
  if (picker && $("model-settings") && window.BroadcastChannel) {
    // The other tab sends only an invalidation signal. Read choices again through the scope gate.
    const catalog=new BroadcastChannel("studio-govern-registry");
    let refresh=0;
    catalog.onmessage=async event=>{
      if (!group || event.data?.account!==group.account) return;
      const turn=++refresh;
      try {
        const fresh=await api("options");
        if (turn!==refresh || !group) return;
        if (!fresh.groups.some(row=>keyOf(row)===keyOf(group))) return revoked({status:403});
        const selection=modelFields();
        for (const entry of options.groups) {
          const updated=fresh.groups.find(row=>keyOf(row)===keyOf(entry));
          entry.model_choices=updated?.model_choices || [];
          entry.account_model=updated?.account_model;
          entry.model_stages=updated?.model_stages;
        }
        options.startupModels=fresh.models;
        loadModels();
        picker.restrictAI(!!(reference?.compare_ids || reference?.source_refs || reference?.exploration));
        picker.restore(selection);
        if (!$("editor").hidden) {
          hint();
          if (!picker.available(selection)) {
            alert("此前选择的模型或档位已停用，请重新选择。");
            if (recovering || resuming) $("preview").disabled=true;
          }
        }
      } catch(err) {
        if (group && turn===refresh && !revoked(err)) alert("模型列表更新失败，请刷新后再选择。");
      }
    };
  }
  function choose(i, restore=false) {
    if (group) {
      memo();
      modified = false;
    }
    group = options.groups[i];
    if (!restore) history.pushState(null,"",link());
    loadModels();
    $("runs").replaceChildren();
    $("runs").markup = "";
    conversation?.filterRecent("all");
    el("scope").value = String(i);
    el("owner").textContent = group.owner || "当前账号";
    el("group-name").textContent = el("mobile-group").textContent = $("room").textContent = group.name;
    try { localStorage.setItem("studio.scope",keyOf(group)); } catch {}
    AdminUI.setScope(group.account, group.room);
    const last = $("window").querySelector('[value="last"]');
    last.hidden = last.disabled = !group.last_day;
    last.textContent = group.last_day ? "最近归档日 " + group.last_day.slice(5) : "最近归档日";
    renderPage();
  }
  function restorePage() {
    if (!options?.groups?.length || !el("govern")) return;
    const params = new URLSearchParams(location.search);
    let saved;
    try { saved = localStorage.getItem("studio.scope"); } catch {}
    const specified = params.has("account") || params.has("room");
    // A group article can supply just its room. Accept an unambiguous room
    // or its current account, never an arbitrary first account on that room.
    const matches = options.groups.filter(g=>
      (!params.has("account") || String(g.account)===params.get("account")) &&
      (!params.has("room") || String(g.room)===params.get("room")));
    const match = options.groups.indexOf(matches.find(g=>keyOf(g)===saved) ||
      (matches.length===1 ? matches[0] : undefined));
    const invalid = specified && match < 0;
    const index = Math.max(0,match);
    const target = options.groups[index];
    if (invalid || !params.has("account") || !params.has("room")) {
      // Older unscoped bookmarks still work. Pin the selected room before
      // leaving this entry so Back never picks up another tab's selection.
      const query = invalid ? new URLSearchParams() : params;
      query.set("account",target.account);
      query.set("room",target.room);
      history.replaceState(null,"","/govern?"+query);
    }
    if (group === target) renderPage();
    else choose(index,true);
    if (invalid) alert("原账号或群不可用，已取消引用。请重新选择范围。");
    else if (specified && params.has("memberDay") && !params.has("run")) {
      const chosen=params.get("memberDay");
      const day=/^\d{4}-\d\d-\d\d$/.test(chosen)&&chosen<=options.today?chosen:(group.last_day||options.today);
      memberDay.open(group,day,options.today,Number(params.get("focusMember"))||0);
    }
  }
  async function start() {
    try {
      options = await api("options");
      if (!options.groups.length) {
        el("group-name").textContent = "未选择";
        $("runs").replaceChildren();
        return alert("没有已授权的群，请先检查账号与群的关联。");
      }
      clock = new Intl.DateTimeFormat("zh-CN",{timeZone:options.timezone, month:"2-digit",day:"2-digit",
        hour:"2-digit", minute:"2-digit", hour12:false});
      options.groups.forEach((g,i)=>el("scope").add(new Option((g.owner || "当前账号")+" · "+g.name, i)));

      $("batches").max = options.max_batches;
      if (options.depth_calls) {
        for (const item of $("depth").options) {
          const calls=options.depth_calls[item.value];
          if (Number.isSafeInteger(calls) && calls>0)
            item.textContent=(item.value==="extended"?"扩展":"标准")+" · 每批最多 "+num(calls)+" 次";
        }
      }
      $("zone").textContent = options.timezone;
      restorePage();
      for (const b of [el("scope"),$("sync"),$("reset"),$("new"),$("coverage"),$("overlaps"),$("archive"),$("archive-small"),$("progress-small"),$("day"),$("day-small"),$("search-history")]) b.disabled = false;
    } catch (err) {
      if (!revoked(err)) alert(message(err), "reload");
    }
  }

  root.onclick = e => {
    if (busy || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    const b = e.target.closest("button,a");
    if (!b || b.disabled) return;
    if (b.dataset.run) {
      e.preventDefault();
      navigate(b.dataset.run);
    }
    if (b.dataset.archiveLead && job?.status==="completed") {
      const oid=Number(b.dataset.archiveLead);
      const f=job.findings.find(row=>row.archive_candidate?.id===oid);
      if(f&&!f.archive_candidate.stale)archive.open(oid,f);
      return;
    }
    if (b.dataset.source) {
      return sources.open(Number(b.dataset.source),options.models.some(m=>m.id!=="local"),group.name);
    }
    if (b.id==="gov-overlaps" || b.hasAttribute("data-overlaps")) {
      return comparison.open(options.models.some(m=>m.id!=="local"));
    }
    if (b.dataset.prompt && reference?.source_refs) {
      return alert("正在核对选中的原话。请先移除引用，再切换任务。");
    }
    if (b.dataset.prompt && reference?.compare_ids) {
      return alert("已选择多条知识比对。请先移除比对名单，再切换任务。");
    }
    if (b.dataset.prompt==="class") return chooseViewTask();
    if (["organize","relate"].includes(b.dataset.prompt)) {
      if(reference)return alert("请先移除当前引用，或从知识库选择要整理的条目。");
      if(modified && $("task").value.trim() && !window.confirm("将替换当前输入的整理要求，继续吗？"))return;
      return fillExploration(b.dataset.prompt);
    }
    if (b.dataset.prompt==="probe") return chooseProbe();
    if (b.dataset.prompt) {
      $("probe").checked = false;
      $("task").value = examples[b.dataset.prompt];
      if (b.dataset.prompt==="check" && $("window").value==="catalog") range(group.last_day?"last":"today");
      modified = true;
      const model = preferredAI();
      if (b.dataset.prompt === "audit") $("model").value = "local";
      else if (model) activateAI(model);
      else alert("本次仅能在本机盘点。生成知识与分类草案需要先配置 AI 模型。");
      hint();
      $("task").focus();
    }
    if (b.dataset.type) inspect(b.dataset.type, Number(b.dataset.index), b);
    switch (b.id) {
      case "gov-resume-trial": resumeTopics();break;
      case "gov-boundary": pickSamples(); break;
      case "gov-list": showList(true); break;
      case "gov-hide-list": showList(false); break;
      case "gov-new":
      case "gov-reset":
        if (!job && !$("editor").hidden) {
          if ($("task").value.trim() || reference || operatorSamples.length) {
            dialog("新建任务？", "<p>将清空当前未发送的任务说明、引用和分类样本。</p>", "新建任务", () => {
              unsent.delete(formKey());
              modified = false;
              navigate("");
            });
            break;
          }
        }
        navigate("");
        break;
      case "gov-search-history": {
        const token=dialog("本群全部任务","");
        window.browseGovHistory({api,host:$("modal-content"),valid:()=>token===modalTicket,
          esc,num,date,status,navigate,link,message,revoked});
        break;
      }
      case "gov-day":
      case "gov-day-small":
      case "gov-day-open":
        memberDay.open(group,b.id==="gov-day-open"?job.from_date:(group.last_day||options.today),options.today);
        break;
      case "gov-coverage":
      case "gov-progress-small": coverage(); break;
      case "gov-sync": refreshHistory(); break;
      case "gov-add": findReference(); break;
      case "gov-remove": {
        if(reference?.exploration){
          if($("task").value.trim()&&!window.confirm("清除当前选择和输入的任务说明？"))return;
          $("task").value="";
          acceptance?.restore(options.acceptance_types);
        }
        const narrowed=!!reference?.source_refs;
        modified=true; updateReference(null);
        if(narrowed){range("catalog");$("task").value="";}
        break;
      }
      case "gov-unselect": closeInspector(); break;
      case "gov-submit": submit(); break;
      case "gov-stop": stop(); break;
      case "gov-adopt": auditFollowup(); break;
      case "gov-continue":
      case "gov-again":
      case "gov-recover":
        closeInspector();
        conversation?.showPane("chat");
        if (b.id==="gov-continue" && composerFolded && job.mode!=="member_day") {
          composerFolded=false;
          editor(job,{quiet:true});
          $("task").focus({preventScroll:true});
        } else editor(job, {retry:b.id==="gov-again", recover:b.id==="gov-recover"});
        break;
      case "gov-back":
        memo();
        composerFolded=true;
        $("composer-title").replaceChildren();
        $("editor").hidden = true;
        renderResult();
        break;
    }
  };
  $("editor").onsubmit = preview;
  $("editor").oninput = () => { modified = true; hint(); };
  $("model").onchange = hint;
  $("probe").onchange = $("semantic").onchange = $("contrast").onchange = hint;
  $("window").onchange = e => {
    range(e.target.value);
    if (!$("dates").hidden) conversation?.editDates();
  };
  $("task").onkeydown = e => {
    if ((e.metaKey || e.ctrlKey) && e.key==="Enter" && !e.isComposing) {
      e.preventDefault();
      $("editor").requestSubmit();
    }
  };
  el("scope").onchange = e => {
    if (!busy) {
      choose(Number(e.target.value));
      AdminUI.drawer(false);
    }
  };
  document.addEventListener("keydown", e => {
    if (e.key!=="Escape" || e.defaultPrevented || e.isComposing || document.querySelector("dialog[open]")) return;
    if (selected) closeInspector();
    else showList(false);
  });
  window.addEventListener("popstate",restorePage);
  window.addEventListener("pageshow", e => {
    if (!e.persisted || !group) return;
    // Recheck access and the selected task, but never replay a submission or
    // revive an old confirmation. Unsent text remains in this document only.
    if ($("dialog").open && !busy) closeDialog();
    refreshHistory();
    if (job && !busy) loadJob(job.id);
  });
  start();
})();
