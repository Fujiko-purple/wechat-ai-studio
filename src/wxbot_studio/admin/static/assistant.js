(() => {
  "use strict";
  const {$, $$, esc, icon, num, ms, date, request, toast, field, dialog} = StudioConsole;
  const modal = dialog($("#settings-dialog"));
  const api = (action, data) => request("/api/assistant/" + action, data);
  const cancel = '<button class="btn" data-close>取消</button>';
  const titles = {persona:"主回复人设", guidance:"检索偏好", router:"检索规划", reply:"主回复", reply_recent:"主回复连续群聊", capture:"上下文留存"};
  const actions = {draft:"草稿", activate:"已应用", reset:"恢复启动配置", startup:"启动配置"};
  const clone = v => JSON.parse(JSON.stringify(v));
  const sameField = (a,b,k) => a.links?.[k]===b.links?.[k] && (
    a[k]===b[k] || (Array.isArray(a[k])&&JSON.stringify(a[k])===JSON.stringify(b[k]))
  );
  const identical = (a,b) => Object.keys(titles).every(k => sameField(a,b,k));
  let data, value, account, fieldName = "persona", busy = false, findIndex = -1;
  const dirty = () => data && value && !identical(value, data.latest.value);
  const effective = (v,k) => v[k].length ? v[k] : data.setup[k];
  const base = () => ({account:data.account, revision:data.latest.revision, basis:data.basis, value});
  const editor = $("#prompt-editor");
  const section=()=>data.setup.sections.find(s=>s.key===fieldName);
  const isPrompt=k=>data.setup.sections.some(s=>s.key===k);
  const ruleSteps={
    memo_guidance:["保留最近一段连续群聊","结合旧备忘整理窗口外发言","核对并应用备忘草稿"],
    memory_guidance:["按原序筛查群消息","结合收录标准调查与查重","用原话独立核对草案"],
    classification_guidance:["先独立归纳，不附建议","加入账号偏好和本次建议","换序复核，保留分歧"],
    member_guidance:["按成员和日期取本人原话","依据偏好提取有用近况","独立核对更正和归属"],
    archive_guidance:["你先勾选并确认名单","管家按规则逐条给意见","由你送审并决定是否归档"]
  };
  const pending=k=>!sameField(value,data.latest.value,k)?"未保存":!sameField(value,data.active.value,k)?"草稿":"";
  const heading={reply:"主回复",router:"检索规划",curator:"治理任务",memo:"滚动备忘"};
  const labelRow=(row)=>`<button type="button" data-prompt="${row.key}" aria-pressed="${row.key===fieldName}">
    <span>${esc(row.title)}</span><small></small></button>`;
  function navigation(){
    const sections=data.setup.sections;
    const groups=[...new Set(sections.map(r=>r.group))];
    $("#prompt-total").textContent=num(sections.length)+" 段";
    $("#prompt-menu").innerHTML=groups.map(g=>`<div><h4>${esc(g)}</h4>
      ${sections.filter(r=>r.group===g).map(labelRow).join("")}</div>`).join("");
    $("#prompt-jump").innerHTML=groups.map(g=>`<optgroup label="${esc(g)}">${sections.filter(r=>r.group===g).map(r=>
      `<option value="${r.key}" data-title="${esc(r.title)}">${esc(r.title)}</option>`).join("")}</optgroup>`).join("");
  }
  function choosePrompt(key) {
    if(!data||!isPrompt(key))return;
    fieldName=key;
    history.replaceState(null,"","/assistant?account="+data.account+"#persona"+(key==="persona"?"":"/"+key));
    prompt();
  }
  function fieldFromLink(){
    const key=location.hash.split("/")[1]||"persona";
    return isPrompt(key)?key:"persona";
  }

  async function run(action) {
    if (busy) return;
    busy = true;
    field($("#form-alert"), "");
    field(modal.notice, "");
    const area = modal.element.open ? modal.element : $("#settings");
    area.setAttribute("aria-busy","true");
    // Freeze the reviewed form while a request is in flight. A long model call only locks its own dialog.
    $("#settings").inert = true;
    $("#account-select").disabled = true;
    modal.footer.inert = true;
    try { await action(); }
    catch (e) {
      if (e.status === 409) $("#stale").hidden = false;
      if (modal.element.open) field(modal.notice, e.message);
      else if (!data) field($("#profile-wait"), e.message);
      else {
        field($("#form-alert"), e.message);
        $("#form-alert").scrollIntoView({block:"nearest"});
      }
    } finally {
      $("#settings").inert = false;
      $("#account-select").disabled = !data || data.accounts.length < 2;
      modal.footer.inert = false;
      area.removeAttribute("aria-busy");
      busy = false;
    }
  }

  const isModels=()=>location.hash.split("/")[0]==="#models";
  const chooser=ModelSettings({
    current:()=>({data,value,fieldName}),run,modal,status,pending,
    reload:async()=>{
      const latest = await api("open",{account:data.account});
      if(latest.latest.revision!==data.latest.revision){
        $("#stale").hidden=false;
        throw new Error("服务已更新，账号配置也有更新，请核对最新版本。");
      }
      data=latest;
      render();
    }
  });

  function route() {
    const models = isModels();
    $("#settings").classList.toggle("search-open",location.hash==="#models/search");
    const active = models ? "models" : "persona";
    $$("[data-profile]").forEach(a => {
      const yes = a.dataset.profile === active;
      a.classList.toggle("is-active", yes);
      if (yes) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    $(".app-header h1").textContent = models ? "模型与搜索" : "人设与提示词";
    document.title = $(".app-header h1").textContent + " · 示例助手 Studio";
    $("#profile-editor").hidden = $("#prompt-library").hidden = models;
    $("#test-pane").hidden = models || !$("#profile-layout").classList.contains("with-preview");
    $("#profile-layout").classList.toggle("has-prompts",!models);
    if(!models&&data){
      fieldName=fieldFromLink();
      prompt();
    }
    $("#chains").hidden=!models;
    $("#import-banner").hidden=models||!data?.incoming;
    $$(".keep-panel").forEach(el=>el.hidden=models);
    if(models&&data) chooser.render();
    AdminUI.drawer(false);
    window.scrollTo(0,0);
    if(data) locateSetting();
  }

  function locateSetting(){
    const direct=location.hash==="#persona/retention"?$("#keep"):
      location.hash==="#persona/recent"?$("#reply-window"):null;
    if(direct){
      direct.scrollIntoView({block:"center"});
      direct.focus({preventScroll:true});
      return;
    }
    if(!isModels())return;
    const key=location.hash.split("/")[1];
    if(!data.setup.roles.some(r=>r.key===key))return;
    const row=$("#task-"+key);
    if(row&&row.getBoundingClientRect().top>window.innerHeight/2)row.scrollIntoView({block:"start"});
  }

  function status() {
    const newer = data.latest.revision > data.active.revision;
    $$("#prompt-menu [data-prompt]").forEach(b=>{
      const note=pending(b.dataset.prompt);
      b.querySelector("small").textContent=note||(value[b.dataset.prompt]?"自定义":"");
      b.classList.toggle("changed",Boolean(note));
    });
    $$("#prompt-jump option").forEach(opt=>{
      const note=pending(opt.value);
      const label=opt.dataset.title+(note?" · "+note:"");
      if(opt.textContent!==label)opt.textContent=label;
    });
    $$("#settings [data-stage-state]").forEach(el=>{
      el.textContent=pending(el.dataset.stageState);
    });
    const active = data.active;
    const changes = Object.keys(titles).filter(k=>pending(k)==="未保存");
    const badge = changes.length ? changes.length+" 项未保存" : data.latest.invalid ? "版本不可用" : newer ? "草稿 v" + data.latest.revision : "当前生效";
    $("#account-title").innerHTML = esc(account.name) + ` <span class="console-small ${changes.length || data.latest.invalid ? "warn" : newer ? "info" : "good"}">${badge}</span>`;
    const version = active.invalid ? "原配置失效 · 使用启动配置" : active.revision ? "生效版本 v" + active.revision : "使用启动配置";
    const scope = account.rooms.length ? `影响此账号的 ${account.rooms.length} 个群` : "尚未关联群";
    $("#revision").textContent = [scope, version, newer ? "草稿尚未应用" : ""].filter(Boolean).join(" · ");
    $("#account-title span").title=changes.map(k=>titles[k]).join("、");
    $("#draft").disabled = !changes.length;
    $("#review").disabled = !newer && !active.invalid && identical(value, active.value);
    $("#undo").disabled = identical(value, active.value);
    $("#reset").disabled = !active.invalid && !newer && ["startup","reset"].includes(active.action);
    const n=value.reply_recent||data.setup.reply_recent;
    $("#window-help").textContent = `按发言顺序保留最近 ${num(n)} 条。可核实的窗口外直接引用另附，不挤占条数。此项不改变检索规划和诊断留存。`;
    $("#keep-help").textContent = value.capture ?
      `已选择留存 ${value.capture} 天，每个账号最多 100 轮。正文可能包括人设和群消息，仅保存在本机工作库。缩短时限或关闭会清理相应记录。` :
      "只记录阶段、耗时和用量。开启正文留存后，可在回复记录里查看脱敏的请求和输出。";
  }

  function editorInfo() {
    const isDefault=!value[fieldName];
    $("#inherited").textContent = !isDefault ? "自定义" :
      fieldName === "persona" && data.setup.masked ? "默认人设已隐藏部分内容" :
      fieldName === "persona" && data.setup.source === "file" ? "沿用本机人设文件" :
      data.setup[fieldName]?"沿用启动配置":"默认 · 未补充";
    $("#inherit").disabled=isDefault&&editor.value===data.setup[fieldName];
    $("#fill-prompt").hidden=fieldName==="persona"&&Boolean(editor.value);
    const size=Array.from(editor.value).length,limit=section().limit;
    editor.setAttribute("aria-invalid",String(!isDefault&&size>limit));
    $("#word-count").classList.toggle("over-limit",!isDefault&&size>limit);
    $("#word-count").textContent = size>limit&&!isDefault?`已超出 ${num(size-limit)} 字`:`${num(size)} / ${num(limit)} 字`;
  }

  function prompt() {
    const row=section(),govern=row.stage==="curator"||row.stage==="memo",router=row.stage==="router";
    $$("[data-prompt]").forEach(el => el.setAttribute("aria-pressed",String(el.dataset.prompt === fieldName)));
    $("#prompt-jump").value=fieldName;
    $("#prompt-title").textContent=row.title;
    $("#prompt-location").textContent=heading[row.stage]+" · "+row.position;
    $("#try-toggle span").textContent=govern?"规则预览":router?"模拟规划":"模拟对话";
    $("#prompt-desc").textContent=row.help;
    editor.setAttribute("aria-label",row.title);
    editor.placeholder="留空沿用默认行为。\n\n例如，"+row.example;
    editor.maxLength=row.limit*2;
    editor.value = effective(value,fieldName);
    editor.scrollTop = 0;
    const fixed=router?data.setup.protocol:data.setup.fixed[govern?fieldName:"persona"];
    $("#policy").open=false;
    $("#policy summary").textContent=router?"查看固定的检索协议":govern?"查看本阶段的固定规则":"查看固定的回复规则";
    $("#policy pre").textContent=fixed;
    $("#simulate-chat").hidden=govern;
    $("#simulate-rule").hidden=!govern;
    if(govern){
      $("#rule-about").textContent="应用后，从下一次对应任务的预览开始使用。正在执行的任务沿用原规则。";
      $("#rule-steps").innerHTML=ruleSteps[fieldName].map((step,n)=>`<li class="${n===1?"current":""}">${step}</li>`).join("");
      const query=new URLSearchParams({account:data.account});
      if(account.rooms.length===1)query.set("room",account.rooms[0].id);
      $("#rule-link").href=(fieldName==="classification_guidance"?"/views?ideas=1&":fieldName==="memo_guidance"?"/rooms/memo?":"/govern?")+query;
      $("#rule-link").firstChild.textContent=fieldName==="classification_guidance"?"去管家试分 ":fieldName==="memo_guidance"?"去滚动备忘 ":"去知识管家 ";
    }else{
      $("#simulate-chat .panel-title h3").innerHTML=icon("records")+(router?"模拟规划":"模拟对话");
      $("#simulate-chat p").textContent=router?"只用这里填写的内容，查看是否需要查库或搜索。试规划不执行任何查询。":"只用这里填写的内容，不读取群记录。先在本地查看模型将收到的消息。";
      $("#preview").innerHTML=icon("lab")+(router?"预览规划输入":"预览上下文");
      $("#channel").textContent=data.can_trial?"预览后可用 DeepSeek 4.1 Flash "+(router?"试规划一次":"试聊一次"):"可本地预览。本次未启用模型试算。";
    }
    showFind(false);
    $("#prompt-find").value="";
    $("#find-count").textContent="";
    findIndex=-1;
    editorInfo();
    chooser.inline();
  }

  function render() {
    $("#account-select").innerHTML = data.accounts.map(a => `<option value="${a.id}">${esc(a.name)} · ${a.rooms.length} 个群</option>`).join("");
    $("#account-select").value = data.account;
    $("#account-label").textContent = $("#mobile-group").textContent = account.name;
    $("#account-scope").textContent = data.accounts.length > 1 ? "切换设置账号" : "当前账号";
    $("#keep").value = value.capture;
    $("#reply-window").value = value.reply_recent;
    $("#reply-window option").textContent = "沿用启动配置 · "+num(data.setup.reply_recent)+" 条";
    $("#channel").textContent = data.can_trial ? "预览后可用 DeepSeek 4.1 Flash 试聊一次" : "可本地预览。本次未启用试聊，启动时可另行输入网关密钥。";
    $("#profile-wait").hidden = true;
    $("#settings").hidden = false;
    $("#import-banner").hidden=isModels()||!data?.incoming;
    field($("#form-alert"), data.latest.invalid || data.active.invalid ?
      "原配置中的服务或字段已不可用。当前使用启动配置，请检查后重新应用。" : "");
    navigation();
    status();
    prompt();
    if (isModels()) chooser.render();
  }

  async function open(id, carry) {
    const result = await api("open",id ? {account:id} : {});
    if (!result.accounts.length) {
      field($("#profile-wait"), "还没有启用的账号。请先核对 Studio 的账号数据。");
      $("#settings").hidden = true;
      data = null;
      return;
    }
    if (data?.account !== result.account) {
      $("#asker").value = $("#question").value = $("#simulate").value = "";
    }
    if(!result.setup.roles) throw new Error("这台管理台仍在运行旧版本。请使用新版 Studio 服务后刷新。");
    chooser.reset(result);
    data = result;
    data.setup.roles.forEach(r=>{titles[r.key]=r.title+"模型";});
    data.setup.sections.forEach(s=>{titles[s.key]=s.title;});
    fieldName=fieldFromLink();
    account = data.accounts.find(a=>a.id === data.account);
    value = clone(carry || data.latest.value);
    $("#stale").hidden = true;
    render();
    history.replaceState(null, "", "/assistant?account="+data.account+(location.hash||"#persona"));
    AdminUI.setScope(data.account,null);
  }

  function diff(before, after) {
    const a = Array.from(before), b = Array.from(after);
    let first = 0, tail = 0;
    while (first < a.length && a[first] === b[first]) first++;
    while (tail < Math.min(a.length, b.length)-first && a.at(-1-tail) === b.at(-1-tail)) tail++;
    if (first===a.length && first===b.length) return '<small>本次只更改继承方式，当前文本相同。</small>';
    const text = (v,title) => {
      const end = v.length-tail;
      const section = (i,j) => esc(v.slice(i,j).join(""));
      return `<section><small>${title}</small><pre>${first>100?"…":""}${section(Math.max(0,first-100),first)}<mark>${section(first,end)}</mark>${section(end,end+100)}${tail>100?"…":""}</pre></section>`;
    };
    return `<div class="pair-diff">${text(a,"当前生效")}${text(b,"将要应用")}</div>`;
  }

  function describe(v,setup=data.setup) {
    return Object.keys(titles).map(k => {
      if (k==="reply_recent") {
        return `<details><summary>${titles[k]}${!v[k]?" · 沿用启动配置":""}</summary><pre class="preview-text">最近 ${num(v[k]||setup[k])} 条，按群聊原始顺序</pre></details>`;
      }
      const label = k==="capture" ? v[k] ? "留存 "+v[k]+" 天" : "仅摘要" :
        setup.roles.some(r=>r.key===k) ? chooser.describe(k,v,setup) : v[k] || setup[k];
      return `<details><summary>${titles[k]}${k!=="capture" && !v[k].length&&!v.links?.[k]?" · 沿用启动配置":""}</summary><pre class="preview-text">${esc(label) || "未填写"}</pre></details>`;
    }).join("");
  }

  async function review(mode) {
    const payload = {...base(), mode};
    const result = await api("review",payload);
    const reset = mode === "reset";
    const rooms = result.account.rooms.map(a=>a.name).join("、");
    const active = data.active.value;
    const lines = result.changes.map(c=> {
      const compare = isPrompt(c.key) ?
        diff(effective(active,c.key),effective(result.value,c.key)) : "";
      return `<div class="compare-line"><strong>${esc(c.title)}</strong><span>${esc(c.before)}</span>${icon("arrow")}<span>${esc(c.after)}</span></div>${compare}`;
    }).join("");
    const privacy = result.clears ? "本次会立即清理超出新期限的正文。恢复旧设置也无法找回已清理的内容。" :
      result.value.capture > active.capture ? "启用后，群消息和人设等脱敏正文会留在本机工作库，最多保存 100 轮。" : "";
    modal.show(reset?"恢复启动配置":"确认应用到此账号", `
      <p><b>${esc(account.name)}</b> · ${rooms ? "影响 " + esc(rooms) : "当前暂无关联群"}。从下一轮 Studio 群回复或下一次相应管家任务开始生效。线上 v3 不变。</p>
      ${lines||"<p>与生效配置相同。本次将结束当前草稿，原稿仍可在版本记录中查看。</p>"}
      ${privacy?`<div class="notice-bar">${privacy}</div>`:""}
      ${reset && dirty() ? '<p>恢复后会放弃当前未保存的修改。</p>' : ""}`,
      cancel + `<button id="commit" class="btn-primary">${reset?"确认恢复":"确认应用"}</button>`);
    $("#commit").onclick = () => run(async()=>{
      const saved = await api("apply",{...payload,ticket:result.ticket,confirm:true});
      modal.element.close();
      await open(data.account);
      toast("已应用 v"+saved.revision);
    });
  }

  function loadValue(v) {
    value = clone(v);
    render();
    modal.element.close();
    toast("已载入编辑区，检查并应用后才会生效");
  }

  function historyList() {
    modal.show("版本记录",`<p>${esc(account.name)} · 选择任一版本查看，载入编辑区后可另存或重新应用。</p>
      <div id="versions">${data.history.map(v=>`<button class="version-row" data-version="${v.revision}">
        <b>v${v.revision}</b><span>${actions[v.action]} ${v.revision===data.active.revision?'<small class="console-small good">生效中</small>':""}</span>
        <small>${date(v.at)}</small>${icon("next")}</button>`).join("") ||
        '<p class="console-blank">尚无历史版本，当前使用启动配置。</p>'}</div>`,
      data.more ? '<button class="btn" id="earlier">更早版本</button>' : "");
    $("#versions").onclick = e => {
      const number = Number(e.target.closest("[data-version]")?.dataset.version);
      if (!number) return;
      run(async()=>{
        const item = await api("version",{account:data.account,number});
        modal.show("版本 v"+number+" · "+actions[item.action],
          `<p>${esc(account.name)} · ${date(item.at)}</p>` +
          (item.invalid ? '<div class="notice-bar">这个版本的字段或模型已不可用。</div>' : describe(item.value)) +
          (dirty()?'<p class="notice-bar">载入后会替换当前未保存的修改。</p>':""),
          '<button id="back-history" class="btn">返回列表</button>' +
          (item.invalid?"":(!isModels()?`<button id="load-section" class="btn">仅载入${esc(titles[fieldName])}</button>`:"")+
            '<button id="load-version" class="btn-primary">载入全部设置</button>'));
        $("#back-history").onclick = historyList;
        if ($("#load-version")) $("#load-version").onclick = () => loadValue(item.value);
        if ($("#load-section")) $("#load-section").onclick=()=>loadValue({...value,[fieldName]:item.value[fieldName]});
      });
    };
    if ($("#earlier")) $("#earlier").onclick = () => run(async()=>{
      const before = data.history.at(-1).revision;
      const next = await api("history",{account:data.account,before});
      data.history.push(...next.history);
      data.more = next.more;
      historyList();
      $(`[data-version="${before}"]`).scrollIntoView({block:"start"});
    });
  }

  async function preview() {
    const plan=section().stage==="router";
    const payload = {...base(), stage:plan?"router":"reply", question:$("#question").value, recent:$("#simulate").value, asker:$("#asker").value};
    const out = await api("preview",payload);
    const messages = list => list.map(m => `<div class="preview-output">
        <small>${m.role==="system"?"系统提示":"用户消息"} · ${num(Array.from(m.content).length)} 字</small>
        <pre class="preview-text">${esc(m.content)}</pre></div>`).join("");
    const name=plan?"试规划":"试聊";
    const primary=plan?"规划":"主回复";
    const can=data.can_trial&&!(plan&&out.over);
    const dataNote=plan?"只发送下面的规划消息，查看本地查询与联网建议。不会实际查库、联网或生成群回复。":"只会发送下面的主回复消息，不调用检索和工具。";
    modal.show("本地预览 · "+primary,`<p>使用你填写的模拟数据。${dataNote}</p>
      ${plan?"":`<details><summary>查看检索规划输入 · 上文 ${out.recent} / ${out.lines} 条</summary>${messages(out.router)}</details>`}
      ${out.over ? '<div class="notice-bar">检索规划输入可能超过允许的窗口，请检查检索偏好或问题长度。</div>' : ""}
      <h3>${primary}将收到 · 上文 ${num(plan?out.recent:out.reply_recent)} / ${num(out.lines)} 条</h3>
      ${!plan&&out.reply_recent<out.lines?`<p>按本次配置，仅附带末尾连续的 ${num(out.reply_limit)} 条。</p>`:""}
      ${messages(out[out.stage])}
      ${can?`<label class="confirm-read"><input type="checkbox" id="agree"><span>确认将以上${primary}消息经本机网关发给 DeepSeek 4.1 Flash，消耗一次模型调用。请先确认没有私人内容。</span></label>`:""}`,
      '<button class="btn" data-close>返回编辑</button>' + (can ?
      `<button class="btn-primary" disabled id="send-trial">${name}一次</button>` : '<small>当前仅可预览</small>'));
    if (!can) return;
    $("#agree").onchange = () => $("#send-trial").disabled = !$("#agree").checked;
    $("#send-trial").onclick = () => run(async()=>{
      const send = $("#send-trial");
      send.disabled = true;
      send.textContent = "正在生成…";
      $("#agree").disabled = true;
      try {
        const res = await api("trial",{...payload,ticket:out.ticket,confirm:true});
          if (!modal.element.open) {toast(name+"已完成，用量已记录");return;}
        const u = res.usage;
        const description=plan?res.valid?`<h3>${res.local.length?"计划查找 "+num(res.local.length)+" 项群内资料":"不需要群内查询"}</h3>
          <p>${res.web?"建议使用公开搜索":"没有要求公开搜索"} · 本次只做规划，没有执行。</p>
          ${res.local.map(q=>`<pre class="preview-text">${esc(q)}</pre>`).join("")}`:'<p class="notice-bar">模型返回的规划格式无效，未执行后续操作。</p>':"";
        const output=`<pre class="preview-text" id="preview-reply">${esc(res.text)}</pre>`;
        modal.show(name+"结果",`<p>DeepSeek 4.1 Flash · ${ms(res.elapsed)} · ${num(u.total_tokens)} token</p>
          <h3>${esc(payload.question)}</h3>${description}${plan?`<details><summary>查看规划原文</summary>${output}</details>`:output}
          <small>本次没有发到群聊。工作记录仅保存调用状态和用量。</small>`, '<button class="btn-primary" data-close>返回编辑</button>');
      } finally {
        send.textContent = "已提交";
      }
    });
  }

  function confirmReplace(title, go, description="未保存的编辑会被替换。") {
    if (!dirty()&&!chooser.searchDirty()) return go();
    modal.show(title, `<p>${esc(description)}</p>`,cancel+'<button class="btn-primary" id="discard">放弃修改并继续</button>');
    $("#discard").onclick = () => {modal.element.close();go();};
  }

  $("#account-select").onchange = event => {
    const id = Number(event.target.value);
    event.target.value = data.account;
    confirmReplace("切换账号",()=>run(()=>open(id)));
  };
  $("#prompt-menu").onclick=e=>{
    const button=e.target.closest("[data-prompt]");
    if(button)choosePrompt(button.dataset.prompt);
  };
  $("#prompt-jump").onchange=e=>choosePrompt(e.target.value);
  function togglePreview(visible) {
    $("#profile-layout").classList.toggle("with-preview",visible);
    $("#test-pane").hidden=!visible;
    $("#try-toggle").setAttribute("aria-expanded",String(visible));
    if(visible){
      $("#test-pane").scrollIntoView({block:"nearest"});
      $("#try-close").focus({preventScroll:true});
    }else{
      $("#try-toggle").focus();
    }
  }
  $("#try-toggle").onclick=()=>togglePreview($("#test-pane").hidden);
  $("#try-close").onclick=()=>togglePreview(false);
  $("#fill-prompt").onclick=()=>{
    const set=()=>{
      value[fieldName]=section().example;
      prompt();status();editor.focus();
    };
    if(!editor.value)return set();
    modal.show("使用模板起草",`<p>将替换当前这段文字，其他设置保持不变。检查并应用后才会生效。</p><pre class="preview-text">${esc(section().example)}</pre>`,
      cancel+'<button class="btn-primary" id="replace-example">替换本段</button>');
    $("#replace-example").onclick=()=>{modal.element.close();set();};
  };
  $("#rule-preview").onclick=()=>run(async()=>{
    const out=await api("rule",{...base(),section:fieldName});
    modal.show(titles[fieldName]+" · 本地预览",`<p>显示这一段在对应任务里的位置，实际原文、名单和工具由你启动任务时决定。</p>
      ${out.parts.map((p,n)=>`<details ${n===(fieldName==="classification_guidance"?1:0)?"open":""}><summary>${esc(p.title)}</summary>
      <pre class="preview-text">${esc(p.text)}</pre></details>`).join("")}`,
      '<button class="btn" data-close>返回编辑</button>');
  });
  $("#see-import").onclick=()=>run(async()=>{
    const record=await api("imported",{account:data.account,number:data.incoming.revision});
    showPromptImport({record,data,value,fieldName,titles,modal,apply:(incoming,focus)=>{
      fieldName=focus;
      history.replaceState(null,"","/assistant?account="+data.account+"#persona/"+focus);
      loadValue({...value,...incoming});
    }});
  });
  $("#mobile-v3-map").onclick=$("#v3-map").onclick=()=>{
    const entries=[
      ["人设","主回复人设"],["系统附加","回复提醒 · 放在系统消息，保留群友原话末位"],
      ["表情标签","文字表情 · 图片素材与选择规则在「图片与表情」中设置"],
      ["检索规划","检索偏好"],["工具规划","公开搜索 · 与检索同一轮决定，主回复不使用工具"],
      ["记忆标准","收录标准 · 仅供管家整理，不在每次回复后自动写入"],
      ["群成员动态","成员近况 · 选择具体成员和日期后提取并复核"],
      ["摘要压缩","滚动备忘 · 整理连续窗口之外的发言，最近群聊仍按原顺序保留"]
    ];
    modal.show("对照 v3 提示词",`<p>这些设置仅作用于 Studio。各账号单独保存。</p>
      <dl class="prompt-crosswalk">${entries.map(([k,v])=>`<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>
      <p>管家另外提供分类建议与归档评估。固定格式、可用工具和审核权限由程序控制。</p>`,
      '<button class="btn" data-close>知道了</button>');
  };
  editor.addEventListener("input", () => {
    value[fieldName] = editor.value;
    findIndex = -1;
    $("#find-count").textContent = "";
    editorInfo();
    status();
  });
  editor.onblur = () => {
    if (!editor.value.trim()) {
      value[fieldName] = "";
      editor.value = data.setup[fieldName];
      editorInfo();
      status();
    }
  };
  $("#inherit").onclick = () => {value[fieldName]="";prompt();status();};
  function showFind(visible){
    $("#find-bar").hidden=!visible;
    $("#find-open").setAttribute("aria-expanded",String(visible));
    if(visible){
      const selected=editor.value.slice(editor.selectionStart,editor.selectionEnd);
      if(selected&&!selected.includes("\n")&&selected.length<=100){
        $("#prompt-find").value=selected;
        findIndex=-1;
        $("#find-count").textContent="";
      }
      $("#prompt-find").focus();
      $("#prompt-find").select();
    }
  }
  $("#find-open").onclick = () => showFind($("#find-bar").hidden);
  $("#find-close").onclick = () => {showFind(false);editor.focus();};
  function findMatch(direction) {
    const term = $("#prompt-find").value;
    if (!term) return;
    const positions = [];
    let offset = 0;
    while ((offset = editor.value.indexOf(term,offset)) >= 0) {
      positions.push(offset);
      offset += term.length;
    }
    if (!positions.length) { $("#find-count").textContent = "未找到"; return; }
    if(findIndex<0&&direction<0)findIndex=0;
    findIndex = (findIndex + direction + positions.length) % positions.length;
    const start = positions[findIndex];
    $("#find-count").textContent = (findIndex+1) + " / " + positions.length;
    editor.focus({preventScroll:true});
    editor.setSelectionRange(start,start+term.length);
    editor.blur();
    editor.focus();
  }
  $("#find-next").onclick=()=>findMatch(1);
  $("#find-prev").onclick=()=>findMatch(-1);
  $("#prompt-find").oninput = () => {findIndex=-1; $("#find-count").textContent="";};
  $("#profile-editor").onkeydown = e => {
    if(e.isComposing)return;
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="f"&&e.target===editor){
      e.preventDefault();showFind(true);return;
    }
    if($("#find-bar").hidden)return;
    if(e.key==="Escape"){
      e.preventDefault();$("#find-close").click();
    }else if(e.key==="F3"||e.key==="Enter"&&e.target===$("#prompt-find")){
      e.preventDefault();findMatch(e.shiftKey?-1:1);
    }
  };
  $("#reply-window").onchange = event => {value.reply_recent = Number(event.target.value);status();};
  $("#keep").onchange = event => {value.capture = Number(event.target.value);status();};
  $("#past").onclick = historyList;
  $("#undo").onclick = () => confirmReplace("重新载入生效版本",()=>loadValue(data.active.value));
  $("#reset").onclick = () => run(()=>review("reset"));
  $("#review").onclick = () => run(()=>review("activate"));
  $("#draft").onclick = () => run(async()=>{
    const saved = await api("draft",base());
    await open(data.account);
    toast("草稿 v"+saved.revision+" 已保存，生效版本未变化");
  });
  $("#rebase").onclick = () => run(async()=>{
    const fresh = await api("open",{account:data.account});
    const staleNames = fresh.setup.roles.some(r=>value[r.key].some(x=>!fresh.setup.models.some(m=>m.name===(x.provider||x))));
    modal.show("核对最新版本", `<p>最新版本 v${fresh.latest.revision} · ${actions[fresh.latest.action]}。下面是最新保存的设置，当前输入尚未保存。</p>`+
      describe(fresh.latest.value,fresh.setup) +
      (staleNames?'<p>有服务已被移除，请先手动保留您的提示词后重新加载。</p>':""),
      cancel+'<button class="btn" id="use-latest">载入最新设置</button>'+
      (staleNames?"":'<button class="btn-primary" id="keep-local">保留我的输入</button>'));
    const refresh = v => {data=fresh; account=data.accounts.find(a=>a.id===data.account);$("#stale").hidden=true;value=clone(v);modal.element.close();render();};
    $("#use-latest").onclick = () => refresh(fresh.latest.value);
    if ($("#keep-local")) $("#keep-local").onclick = () => refresh(value);
  });
  if ($("#example")) $("#example").onclick = () => {
    const fill = () => {
      $("#asker").value = "阿岚";
      $("#simulate").value = "小禾：周末展览分好工啦，阿岚签到，小林摄影。\n小林：海报先放我这吧。\n我：需要自带笔吗？\n小禾：现场有的。";
      $("#question").value = fieldName==="search_guidance"?"这周末这个展览的最新开放时间在哪里能查到？":"我负责哪一项来着？";
    };
    if ($("#asker").value || $("#simulate").value || $("#question").value) {
      modal.show("填入示例","<p>将替换已填写的模拟上文和当前问题。人设保持不变。</p>",cancel+'<button class="btn-primary" id="fill">填入</button>');
      $("#fill").onclick = () => {fill();modal.element.close();};
    } else fill();
  };
  $("#preview").onclick = () => {
    if (!$("#question").value.trim()) {$("#question").focus();toast("请先填写试聊问题");return;}
    run(preview);
  };
  window.addEventListener("hashchange",route);
  window.addEventListener("beforeunload",e=>{
    if (dirty()||chooser.searchDirty()) {e.preventDefault(); e.returnValue = "";}
  });
  document.addEventListener("keydown",e=>{
    if (e.isComposing || $("dialog[open]")) return;
    if ((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="s" && data) {
      e.preventDefault();$(location.hash==="#models/search"?"#public-save":"#draft")?.click();
    }
  });
  route();
  const id = Number(new URLSearchParams(location.search).get("account"));
  run(()=>open(id)).then(()=>{if(data)locateSetting();});
})();
