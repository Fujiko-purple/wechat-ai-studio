// The service supplies the catalogue, labels, fields, rows and display rules.
// Names and content are data only. Layouts are implemented here, never downloaded.
(() => {
  "use strict";
  const id = key => document.getElementById(key);
  const $ = key => id("v-" + key);
  const app = id("views");
  const esc = text => String(text ?? "").replace(/[<>"'&]/g,ch=>({
    "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;", "&":"&amp;"
  })[ch]);
  const num = n => Number.isFinite(n) ? n.toLocaleString("zh-CN") : "—";
  const icon = key => `<svg class="icon" aria-hidden="true"><use href="#${key}"/></svg>`;
  const symbols = {cards:"home",list:"menu",timeline:"clock"};
  const keyOf = group => group.account + "/" + group.room;
  const scopedUrl = (url, params = {}) => url + "?" + new URLSearchParams({
    account:group.account, room:group.room, ...params
  });
  const path = key => scopedUrl("/views", key ? {view:key} : {});
  const api = (name, body = {}) => AdminUI.api("/api/views/" + name, {method:"POST",
    json:{...body,account:group.account,room:group.room}});
  const message = err => typeof err.payload?.error==="string" ? err.payload.error : "暂时无法连接，请刷新核对当前版本后再试。";
  const label = (options,key) => Object.hasOwn(options,key) ? options[key] : key;
  const options = (map,select) => Object.entries(map).map(([key,name])=>
    `<option value="${esc(key)}" ${key===select?"selected":""}>${esc(name)}</option>`).join("");

  let auditModel, trialModel, canAudit=false;
  let groups, group, catalog, clock, current, shown, edit, altLayout = "", dirty = false;
  let serial = 0, timer, modalAction, sending = false, currentPath;
  const library = window.createLibrary({api,esc,num,icon,scopedUrl,safeTarget,fail,error,
    scope:()=>({account:group.account,room:group.room}),
    open:key=>leave(()=>navigate(path(key))), revision:value=>remember(value)});
  const ideas = window.suggestionGallery({
    host:$("ideas"),adjusted:showAdjusted,env:()=>({group,catalog,model:auditModel,clock}),api,esc,num,icon,
    fail:err=>[401,403].includes(err.status)?fail(err):error(message(err))
  });
  const remember = window.watchKnowledge({
    scope:()=>group, read:()=>api("revision"),
    update:async revision=>{
      if (!catalog || sending || ideas.busy() || $("dialog").open || $("results").hasAttribute("aria-busy")) return;
      if (edit) {
        if (edit.snapshot) {
          edit.snapshot=null;
          updateButtons();
        }
        $("state").hidden=false;
        window.viewChecks.report($("verification"),null,esc);
        $("state").textContent="知识或视图已有更新，已保留编辑内容。请重新预览后再保存。";
        remember(revision);
        return;
      }
      const ticket = serial;
      const refreshed = await api("catalog",{watch:true});
      if (ticket!==serial || edit || sending || $("dialog").open) return;
      if (library.active()) {
        catalog=refreshed;
        catalogueNav();
        await library.refresh();
        return;
      }
      if (!$("ideas").hidden) {
        if (ideas.busy()) return;
        catalog=refreshed; catalogueNav(); ideaHeading();
        await ideas.show(new URLSearchParams(location.search),true);
        if (ticket===serial) remember(catalog.revision);
        return;
      }
      const selected = current;
      if (!selected) {
        if (!$("tools").hidden || $("results").textContent.includes("正在")) return;
        catalog=refreshed; catalogueNav(); remember(catalog.revision);
        openPage();
        return;
      }
      const historyVersion = selected.version!==selected.latest || !$("editor").hidden;
      const result = await api("read",{key:selected.key, version:historyVersion?selected.version:undefined,
        query:$("q").value,page:shown?.page || 1});
      if (ticket!==serial || selected!==current || edit || sending || $("dialog").open) return;
      catalog=refreshed;
      current=shown=result;
      catalogueNav();
      content();
      if (historyVersion && !$("editor").hidden) revisions();
      remember(catalog.revision);
      $("success").hidden=false;
      $("success").textContent="知识与视图已更新，已按当前条件重新匹配。";
    },
    fail:err=>{
      if ([401,403].includes(err.status)) fail(err);
      else error("自动刷新未完成，当前内容可能已经变化。");
    }
  });
  function error(text="") {
    $("alert").hidden = !text;
    $("alert").textContent = text;
  }
  function reset() {
    ++serial;
    library.hide();
    ideas.dispose();
    pendingView(false);
    $("space").hidden=false;
    clearTimeout(timer);
    current = shown = edit = null;
    altLayout = "";
    dirty = false;
    $("q").value = "";
    $("key").value = "";
    $("current").textContent = "选择视图";
    $("map").href = "/views/map";
    $("map").hidden = true;
    $("version").textContent = "";
    $("description").textContent = "";
    $("log").hidden = $("audit").hidden = true;
    $("more").open = false;
    $("success").hidden = true;
    $("success").textContent = "";
    $("tools").hidden = $("state").hidden = true;
    $("state").replaceChildren();
    window.viewChecks.report($("verification"), null, esc);
    $("results").innerHTML = '<p class="empty">正在读取视图…</p>';
    $("results").removeAttribute("aria-busy");
    hideSide();
    error();
  }
  // A native change can be cancelled by an unsaved-edit prompt. Publish the
  // committed account + room only, including history navigation and revocation.
  function publishScope() {
    const select = id("scope");
    select.dataset.account = group?.account ?? "";
    select.dataset.room = group?.room ?? "";
    select.dispatchEvent(new Event("views:scope"));
  }
  id("scope").addEventListener("views:denied", e=>{
    if (group && keyOf(group)===keyOf(e.detail)) fail(e.detail.error);
  });
  function fail(err) {
    if ([401,403].includes(err.status)) {
      reset();
      $("dialog").close();
      $("key").replaceChildren();
      $("tabs").replaceChildren();
      $("results").replaceChildren();
      id("scope").disabled = $("key").disabled = $("new").disabled = true;
      group = catalog = null;
      AdminUI.setScope(null,null);
      publishScope();
    } else if (!shown) {
      $("results").innerHTML = '<p class="empty">请重新选择视图，或检查当前账号与群。</p>';
    }
    error(message(err));
  }
  function confirm(title,html,button,fn) {
    $("title").textContent = title;
    $("prompt").innerHTML = html;
    $("error").textContent = "";
    $("error").hidden = true;
    $("confirm").textContent = button;
    $("confirm").disabled = false;
    modalAction = fn;
    $("dialog").showModal();
  }
  $("dialog").oncancel = e => { if (sending) e.preventDefault(); };
  $("cancel").onclick = () => $("dialog").close();
  $("confirm").onclick = async () => {
    if (sending || !modalAction) return;
    const task = modalAction;
    modalAction = null;
    sending = $("confirm").disabled = $("cancel").disabled = true;
    try {
      await task();
      $("dialog").close();
    } catch (err) {
      if ([401,403].includes(err.status)) fail(err);
      else {
        $("error").hidden = false;
        $("error").textContent = message(err);
      }
    } finally {
      sending = $("cancel").disabled = false;
      $("confirm").disabled = !modalAction && $("dialog").open;
    }
  };
  // A queued close event from the last prompt may arrive after the next one opens.
  $("dialog").onclose = () => { if (!$("dialog").open) modalAction = null; };
  function leave(fn) {
    if (sending) return;
    if (!dirty) return fn();
    confirm("放弃未保存的规则？","<p>已保存的视图和知识条目不会改变。</p>","放弃修改",fn);
  }
  function navigate(href,replace=false) {
    if (replace) history.replaceState(null,"",href);
    else if (location.pathname + location.search !== href) history.pushState(null,"",href);
    openPage();
  }

  function catalogueNav() {
    const live = catalog.views.filter(v=>!v.archived);
    const archived = catalog.views.filter(v=>v.archived);
    const select = $("key");
    select.replaceChildren(new Option("选择视图", ""));
    select.options[0].disabled = true;
    select.append(new Option("全部知识", ":all"));
    select.append(new Option("管家试分", ":ideas"));
    for (const [title, views] of [["使用中",live],["已停用",archived]]) {
      if (!views.length) continue;
      const list = document.createElement("optgroup");
      list.label = title;
      views.forEach(v=>list.append(new Option(v.name,v.key)));
      select.append(list);
    }
    select.disabled = false;
    $("tabs").hidden = false;
    $("tabs").innerHTML = `<a href="${esc(path())}" data-library-home>全部知识</a>` + live.map(v=>`<a href="${esc(path(v.key))}" data-switch="${esc(v.key)}" title="${esc(v.name)}">
      <span>${esc(v.name)}</span></a>`).join("") +
      `<a href="${esc(scopedUrl("/views",{ideas:1}))}" data-ideas>${icon("spark")}<span>管家试分</span></a>`;
    $("new").disabled = false;
  }
  function markTab(key) {
    const strip = $("tabs");
    for (const a of strip.querySelectorAll("a")) {
      const item = a.hasAttribute("data-ideas") ? ":ideas" : a.dataset.switch;
      if (key && item===key) a.setAttribute("aria-current","page");
      else a.removeAttribute("aria-current");
    }
    // Scroll only the horizontal strip, leaving the reader's place untouched.
    const active = strip.querySelector("[aria-current]");
    if (!active) return;
    const item = active.getBoundingClientRect(), bounds = strip.getBoundingClientRect();
    if (item.right > bounds.right) strip.scrollLeft += item.right - bounds.right;
    else if (item.left < bounds.left) strip.scrollLeft += item.left - bounds.left;
  }
  function ideaHeading() {
    $("space").hidden=true;
    $("key").value=":ideas";
    $("current").textContent="管家试分";
    $("map").hidden=false;
    $("map").target="_self";
    $("map").href=scopedUrl("/views/map");
    $("map").innerHTML=icon("lineage")+" 知识地图";
    markTab(":ideas");
    document.title="管家试分"+AdminUI.titleSuffix;
  }
  function heading() {
    const key = edit ? edit.key : current?.key;
    const name = shown?.definition.name || (edit ? "新建视图" : "选择视图");
    $("key").value = key || "";
    $("current").textContent = name;
    $("version").textContent = edit && shown?.token ? "预览" : current ?
      "v" + current.version + (current.archived ? " · 已停用" : "") : "";
    $("description").textContent = shown?.definition.description || "";
    document.title = name + AdminUI.titleSuffix;
    markTab(key);
  }
  function followLabel(source, head) {
    return head ? "跟随已发布分类「"+head.name+"」v"+head.version : "跟随已发布分类 #"+source.class_id;
  }
  function safeTarget(row) {
    if (Number.isSafeInteger(row.id) && row.id > 0 && row.href === "/records?record_id=" + row.id) {
      return esc(scopedUrl("/records",{record_id:row.id}));
    }
    return /^\/(?:wiki\/[1-9]\d*|bookshelf\/[1-9]\d*(?:\?chapter=[1-9]\d*)?)$/.test(row.href)
      ? row.href : "/wiki/" + Number(row.id);
  }
  function art(n) {
    return `<svg viewBox="0 0 280 136" class="v-art hue-${n%7}" aria-hidden="true" preserveAspectRatio="xMidYMid slice">
      <use href="#vista-${n%5}"/></svg>`;
  }
  const nameOf = row => esc(row.title || "未命名");
  const reason = row => row.reason && row.reason!=="符合视图条件" ?
    `<small class="v-reason" title="${esc(row.reason)}">${esc(row.reason)}</small>` : "";
  function field(row,key) {
    const v = row.values?.[key];
    return v !== "" && v != null ? String(v) : "—";
  }
  function groupRows(rows,layout,fields) {
    if (layout==="list") {
      return `<div class="v-table"><table><thead><tr><th>名称</th>${fields.map(f=>`<th data-column="${esc(f)}">${esc(label(catalog.fields,f))}</th>`).join("")}</tr></thead>
        <tbody>${rows.map(row=>`<tr><th scope="row"><a href="${safeTarget(row)}">${nameOf(row)}</a>${reason(row)}</th>
          ${fields.map(f=>`<td data-column="${esc(f)}" data-caption="${esc(label(catalog.fields,f))}"><span title="${esc(field(row,f))}">${esc(field(row,f))}</span></td>`).join("")}</tr>`).join("")}
        </tbody></table></div>`;
    }
    const gallery = layout==="cards";
    return `<div class="${gallery?"v-grid":"v-timeline"}">${rows.map(row=>`<a class="v-item" href="${safeTarget(row)}">
      ${gallery?art(Number(row.id)):""}
      <div><b title="${nameOf(row)}">${nameOf(row)}</b>
        <dl>${fields.map(f=>`<div><dt>${esc(label(catalog.fields,f))}</dt>
          <dd title="${esc(field(row,f))}">${esc(field(row,f))}</dd></div>`).join("")}</dl>
        ${reason(row)}</div></a>`).join("")}</div>`;
  }
  function content() {
    if (!shown) return;
    const {definition:def,total,page,pages} = shown;
    const layout = altLayout || def.layout;
    $("tools").hidden = false;
    $("log").hidden = !!edit || !current;
    $("settings").hidden = !!edit || !current || current.archived || current.latest!==current.version;
    if ($("audit")) $("audit").hidden = !canAudit || $("settings").hidden || !["kinds","any","all","none","domains","categories"].some(k=>def.match[k]?.length);
    $("count").textContent = [num(total)+" 条", def.group_by!=="none" && label(catalog.groups,def.group_by),
      label(catalog.sorts,def.sort), altLayout && def.layout!==layout && "临时布局"].filter(Boolean).join(" · ");
    $("clear").hidden = !$("q").value;
    $("layout").innerHTML = Object.entries(catalog.layouts).map(([k,name])=>
      `<button data-layout="${esc(k)}" aria-pressed="${layout===k}" aria-label="${esc(name)}" title="${esc(name)}">${icon(symbols[k]||"stack")}</button>`).join("");
    const pager = pages>1 ? `<div class="pagination"><button class="btn" data-page="${page-1}" ${page===1?"disabled":""}>上一页</button>
      <span>第 ${num(page)} / ${num(pages)} 页</span><button class="btn" data-page="${page+1}" ${page===pages?"disabled":""}>下一页</button></div>` : "";
    $("results").innerHTML = shown.groups.map(g=>`<section class="v-group">
      ${g.name?`<h3>${esc(g.name)} <small>本页 ${num(g.rows.length)} 条</small></h3>`:""}
      ${groupRows(g.rows,layout,def.fields)}</section>`).join("") + pager ||
      `<div class="empty-state">${icon("search")}<h3>当前范围没有匹配内容</h3>
         ${$("q").value?"可清空搜索，查看本视图的其他内容。":"可以检查筛选条件，或查看全部可见知识。"}</div>`;
    const old = current && current.latest!==current.version;
    const params = new URLSearchParams(location.search);
    const proposal = edit && params.has("run") && params.has("class");
    const snapshotList = !def.membership_source && def.match.include?.length && !["kinds","any","all","none","domains","categories"].some(k=>def.match[k]?.length);
    $("map").hidden = !proposal && (!!edit || !current || current.archived || !!old);
    $("map").target = proposal ? "_blank" : "_self";
    $("map").rel = "noopener";
    $("map").href = proposal ? "/views/map?" + new URLSearchParams({account:group.account, room:group.room,run:params.get("run"),class:params.get("class")}) :
      (current ? "/views/map?" + new URLSearchParams({account:group.account,room:group.room,view:current.key}) : "/views/map");
    $("map").innerHTML = icon("lineage") + (proposal ? " 原建议地图对照" : " 知识地图");
    const revised=edit?.snapshot?.adjustment;
    const notice=revised?`和管家建议相比，补选 ${num(revised.added)} 条，移出 ${num(revised.removed)} 条。原建议会保留。`:"";
    $("state").innerHTML = edit && shown.token ?
      `<small>${notice|| (edit.snapshot?(snapshotList?"按清单归入。新增资料需重新试分或修改清单。":"当前预览只反映视图规则，不会修改知识。"):"规则已修改，当前内容仍为上次预览。")}</small>
       ${revised?'<button class="text-link" data-act="reselect">调整条目</button>':""}
       <div class="v-preview-controls"><button class="text-link" data-act="rules">返回编辑</button>
       ${edit.snapshot?'<button class="btn btn-primary" data-act="save">保存视图</button>':""}</div>` :
      current && (current.archived || old) ?
        `<span>${old?"正在查看 v"+current.version+" 的规则":"此视图已停用"} · 条目按当前知识计算</span>
         <button class="text-link" data-act="restore">${old?"恢复此版本":"恢复视图"}</button>` : "";
    if (def.membership_source) {
      const note = document.createElement("small");
      note.textContent = followLabel(def.membership_source, shown.follow_head);
      $("state").prepend(note);
    }
    if (current?.filtered && !edit) $("state").insertAdjacentHTML("beforeend", "<small>已隐藏不可见或已归档的指定条目，请核对规则后再保存。</small>");
    $("state").hidden = !$("state").textContent.trim();
    window.viewChecks.report($("verification"), edit && !edit.snapshot ? null : shown, esc);
    heading();
  }
  function hideSide() {
    $("space").classList.remove("with-side","show-side");
    $("editor").hidden = true;
    $("side").replaceChildren();
  }
  function side(title,html,isForm=false) {
    $("space").classList.add("with-side","show-side");
    $("editor").hidden = false;
    $("editor-heading").textContent = title;
    $("actions").hidden = !isForm;
    $("side").innerHTML = html;
    $("side").scrollTop = 0;
  }
  function revisions() {
    side("历史版本", `<p class="muted">这里保留的是视图规则。查看旧版时，条目仍按当前知识与账号权限计算。</p>
      <div class="v-revisions">${current.revisions.map(r=>`<button data-version="${r.version}" aria-pressed="${r.version===current.version}">
        <b>v${r.version} ${r.version===current.latest?"· 当前":""} ${r.archived?"· 已停用":""}</b>
        <small>${r.at?esc(clock.format(new Date(r.at))):"初始版本"}</small> ${icon("next")}</button>`).join("")}</div>
      <div class="v-history-actions">
      ${current.archived || current.version!==current.latest?'<button class="btn btn-primary" data-act="restore">预览并恢复</button>':""}
      <button class="btn" data-act="copy">以此为基础新建</button>
      ${!current.archived && current.latest===current.version ? '<button class="text-link v-risk" data-act="archive">停用视图</button>':""}
      </div>`);
  }

  function chips(name,choices,values) {
    const checked = values || [];
    return [...new Set([...checked,...Object.keys(choices)])].map(key=>
      `<label><input type="checkbox" name="${name}" value="${esc(key)}" ${checked.includes(key)?"checked":""}><span>${esc(label(choices,key))}</span></label>`
    ).join("");
  }
  function buildForm(def={}) {
    const match = def.match || {};
    const types = chips("kinds",catalog.kinds,match.kinds);
    const columns = chips("fields",catalog.fields,def.fields || Object.keys(catalog.fields).slice(0,3));
    const terms = [["any","包含任一词"],["all","同时包含"],["none","排除这些词"]];
    const facets = [["domains","限定领域"],["categories","限定分类"]].map(([name,title])=>{
      const entries=Object.entries(catalog.facets?.[name]||{});
      const list=Object.fromEntries(entries.map(([key,count])=>[key,key+" · "+num(count)]));
      const selected=match[name]||[];
      if(!entries.length&&!selected.length)return "";
      return `<details ${selected.length?"open":""}><summary>${title}<span>${selected.length?" · "+selected.length+" 项":""}</span></summary>
        <div class="v-options v-facets">${chips(name,list,selected)}</div></details>`;
    }).join("");
    return `<form id="v-definition" autocomplete="off">
      <label>视图名称<input name="name" required maxlength="48" value="${esc(def.name)}" placeholder="输入名称"></label>
      <label>说明 <small>选填</small><textarea name="description" rows="2" maxlength="500" placeholder="用于查看哪些知识？">${esc(def.description)}</textarea></label>
      ${def.membership_source?`<label>条目来源<select name="membership">
        <option value="follow">${esc(followLabel(def.membership_source, shown?.follow_head))}</option>
        <option value="rule">解除跟随，使用独立规则</option>
      </select><small>跟随时，分类更新会同步到视图。解除后请核对原有筛选规则，再预览并保存。</small></label>`:""}
      <fieldset id="v-filters" ${def.membership_source?"hidden disabled":""}><legend>筛选范围</legend>
        ${facets?`<small>按条目登记的归属筛选。同一栏勾选多项时，符合其中一项即可。不同栏需同时满足。</small>${facets}`:""}
        <p>正文与名称 <small>每行一个词，可匹配名称、内容、别名等。留空不限。</small></p>
        ${terms.map(([k,text])=>`<label>${text}<textarea name="${k}" rows="2" maxlength="2000">${esc((match[k] || []).join("\n"))}</textarea></label>`).join("")}
        <details ${match.kinds?.length?"open":""}><summary>限定记录类型</summary>
          <div class="v-options">${types}</div>
        </details>
        <details ${match.include?.length || match.exclude?.length?"open":""}><summary>指定知识编号</summary>
          <small>用逗号分隔。手动加入与规则结果合并，只填加入项则只取这些条目。排除项优先。</small>
          <label>手动加入<input name="include" value="${esc((match.include || []).join(", "))}"></label>
          <label>始终排除<input name="exclude" value="${esc((match.exclude || []).join(", "))}"></label>
        </details>
      </fieldset>
      <fieldset id="v-sample-editor"><legend>复查样本 <small>选填</small></legend>
        <small>用应归入、应排除的知识检验规则。每组最多 8 条，不会改变归类结果。</small>
        <div class="v-samples"></div>
        <label>在本群可见知识中查找<input type="search" maxlength="80" placeholder="输入名称、别名或内容" autocomplete="off"></label>
        <small role="status"></small>
        <div class="v-sample-search"></div>
      </fieldset>
      <fieldset><legend>展示方式</legend>
        <label>布局<select name="layout">${options(catalog.layouts,def.layout)}</select></label>
        <label>分组<select name="group_by">${options(catalog.groups,def.group_by)}</select></label>
        <label>排列<select name="sort">${options(catalog.sorts,def.sort)}</select></label>
        <p>展示字段 <small>任选 1 至 5 项</small></p>
        <div class="v-options">${columns}</div>
      </fieldset></form>`;
  }
  function changeInfo(data) {
    return `共 ${num(data.total)} 条 · 新增 ${num(data.added)} 条，移出 ${num(data.removed)} 条`;
  }
  function updateButtons() {
    const ready = !!edit?.snapshot;
    $("save").disabled = !ready;
    $("save").textContent = edit.restore ? "恢复视图" : "保存视图";
    $("validated").textContent = ready ? changeInfo(edit.snapshot) : "预览后可保存，仅影响视图。";
    const checked = $("definition").querySelectorAll('input[name="fields"]:checked').length;
    for (const field of $("definition").querySelectorAll('input[name="fields"]')) {
      field.disabled = !field.checked && checked >= 5;
    }
  }
  function editRules({key="",version=0,definition={},restore=false,snapshot=null,filtered=current?.filtered,verification=snapshot?.verification || current?.verification}={}) {
    ++serial;
    $("log").hidden = $("audit").hidden = true;
    clearTimeout(timer);
    $("results").removeAttribute("aria-busy");
    edit = {key,version,restore,snapshot,filtered,unavailable:verification?.missing || 0,
      source:definition.membership_source, originalMatch:definition.match};
    dirty = false;
    side(restore?"恢复视图":key?"编辑规则":"新建视图",
      `<div id="v-form-alert" role="alert" hidden></div>
        ${filtered?'<p class="notice">部分指定条目已不可见，不会写入新版本。若筛选条件留空，将包含所有可见知识。请核对后再预览。</p>':""}
        ${key?'<button class="text-link v-copy" data-act="copy">以此为基础新建</button>':'<a class="text-link v-copy" href="'+esc(scopedUrl("/govern",{intent:"view"}))+'">让管家提议视图 '+icon("arrow")+'</a>'}
        ${buildForm(definition)}`,true);
    $("definition").onsubmit = e=>{ e.preventDefault(); preview(); };
    $("definition").oninput = () => {
      if (edit.source) {
        const follow = $("definition").elements.namedItem("membership").value === "follow";
        $("filters").hidden = $("filters").disabled = follow;
      }
      for (const list of $("definition").querySelectorAll(".v-facets")) {
        const n = list.querySelectorAll(":checked").length;
        list.parentElement.querySelector("summary span").textContent = n ? " · "+n+" 项" : "";
      }
      ++serial;
      $("results").removeAttribute("aria-busy");
      dirty = true;
      edit.snapshot = null;
      edit.restore = false;
      window.viewChecks.report($("verification"),null,esc);
      $("form-alert").hidden = true;
      if (shown?.token) {
        $("state").hidden = false;
        $("state").innerHTML = '<small>规则已修改，当前内容仍为上次预览。</small>';
      }
      updateButtons();
    };
    edit.checks = window.viewChecks.editor($("sample-editor"),verification,api,()=>$("definition").oninput(),fail);
    updateButtons();
    if (shown) content();
    else {
      $("tools").hidden = $("state").hidden = true;
      $("results").innerHTML = `<div class="v-hint">${art(4)}<h2>让知识按你的规则归集</h2>
        <p>设置筛选条件和展示方式后，在这里预览实际条目。以后符合条件的知识也会自动出现在视图中。</p></div>`;
      heading();
    }
    if (!restore && !snapshot) $("definition").elements.namedItem("name").focus();
  }
  function formMatch(data) {
    const match = {kinds:data.getAll("kinds")};
    for(const key of ["domains","categories"]){
      const picks=data.getAll(key);
      if(picks.length>24)throw Error("每组最多选择 24 项。");
      if(picks.length)match[key]=picks;
    }
    for (const key of ["any","all","none"]) {
      const terms = data.get(key).split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
      if (terms.length > 24 || terms.some(word=>Array.from(word).length>80)) throw Error("每组最多 24 个词，每个词最多 80 字。");
      match[key] = [...new Set(terms)];
    }
    for (const key of ["include","exclude"]) {
      const ids = data.get(key).split(/[,\s，、]+/).filter(Boolean);
      if (ids.length>500 || ids.some(v=>!/^[1-9]\d*$/.test(v)||!Number.isSafeInteger(Number(v)))) throw Error("每组最多加入 500 个正整数知识编号。");
      match[key] = [...new Set(ids.map(Number))];
    }
    return match;
  }
  function formValue() {
    const data = new FormData($("definition"));
    // A linked layout retains its independent filters as a dormant draft.
    const source = data.get("membership")==="follow" ? edit.source : null;
    const match = source ? edit.originalMatch : formMatch(data);
    const fields = data.getAll("fields");
    if (!fields.length || fields.length>5) throw Error("请选择 1 至 5 个展示字段。");
    return {name:data.get("name").trim(),description:data.get("description").trim(),match,fields,
      group_by:data.get("group_by"),layout:data.get("layout"),sort:data.get("sort"),
      ...(source ? {membership_source:source} : {})};
  }
  function formError(text) {
    if (!$("form-alert")) return error(text);
    $("form-alert").hidden = false;
    $("form-alert").textContent = text;
    $("side").scrollTop = 0;
  }
  async function preview() {
    if (!$("definition").reportValidity()) return;
    let definition;
    try { definition = formValue(); } catch (err) { return formError(err.message); }
    const request = ++serial;
    clearTimeout(timer);
    $("save").disabled = true;
    $("form-alert").hidden = true;
    $("validated").textContent = "正在核对视图范围…";
    $("results").setAttribute("aria-busy","true");
    try {
      const result = await api("preview",{key:edit.key,definition,checks:edit.checks()});
      if (request!==serial) return;
      if (edit.key && edit.version !== result.latest) {
        edit.snapshot = null;
        return formError("此视图在编辑期间已被更新。请关闭设置并刷新后再试。");
      }
      $("q").value = altLayout = "";
      shown = edit.snapshot = result;
      content();
      if (matchMedia("(max-width:960px)").matches) {
        $("space").classList.remove("show-side");
        $("pane").scrollIntoView({block:"start"});
      }
    } catch (err) {
      if (request!==serial) return;
      if ([401,403].includes(err.status)) return fail(err);
      edit.snapshot = null;
      formError(message(err));
    } finally {
      if (request===serial && edit) {
        $("results").removeAttribute("aria-busy");
        updateButtons();
      }
    }
  }
  function save() {
    const data = edit?.snapshot;
    if (!data?.token) return;
    const title = edit.restore ? "恢复这个版本的规则？" : "保存这个视图？";
    confirm(title,`<p><b>${esc(data.definition.name)}</b> · ${esc(group.name)}</p>
      <p>${changeInfo(data)}</p>
      ${data.definition.membership_source?`<p>${esc(followLabel(data.definition.membership_source,data.follow_head))}</p>`:
        edit.source?'<p class="notice">保存后将解除分类跟随，改用独立规则。</p>':""}
      ${data.verification?`<p>将保留 ${data.verification.tests.length} 条复查样本。${esc(window.viewChecks.summary(data.verification))}</p>`:""}
      ${edit.unavailable?`<p class="notice">有 ${edit.unavailable} 条旧样本不可用，不会写入新版本。</p>`:""}
      ${edit.filtered?"<p class='notice'>不可见或已归档的条目编号将从新规则中移除。</p>":""}
      <small>仅保存当前账号和群的视图规则。临时搜索与布局不会写入，原有知识保持不变。${edit.key?"将新增一个版本，可从历史版本中恢复。":""}</small>`,
      edit.restore?"确认恢复":"确认保存", async ()=>{
        const result = await api("save",{key:edit.key, version:edit.version, definition:data.definition, checks:data.verification?.checks || {}, token:data.token});
        await reload(result.key, "视图已保存 · v" + result.version);
      });
  }
  function archive() {
    const {key, latest} = current;
    confirm("停用此视图？", `<p>「${esc(current.definition.name)}」将从当前群的常用视图中移除，所有知识保持不变。可从视图选择器中的「已停用」恢复。</p>`,
      "确认停用", async ()=>{
        await api("archive",{key,version:latest});
        await reload(key, "此视图已停用，可通过历史版本恢复。");
      });
  }

  async function search(page=1,scroll=false) {
    if (!shown) return;
    if (edit && !edit.snapshot) return formError("请先预览当前规则，再搜索预览结果。");
    const request = ++serial;
    clearTimeout(timer);
    error();
    $("results").setAttribute("aria-busy","true");
    const params = {page,query:$("q").value};
    try {
      const result = edit ?
        await api("preview",{...params,key:edit.key,definition:edit.snapshot.definition,checks:edit.snapshot.verification?.checks || {}}) :
        await api("read",{...params,key:current.key,version:current.version});
      if (request!==serial) return;
      shown = result;
      content();
      if (scroll) $("tools").scrollIntoView({block:"start"});
    } catch(err) {
      if (request===serial) fail(err);
    } finally {
      if (request===serial) $("results").removeAttribute("aria-busy");
    }
  }
  async function read(key,version) {
    const request = ++serial;
    clearTimeout(timer);
    error();
    try {
      const data = await api("read",{key,version});
      if (request!==serial) return;
      shown = current = data;
      $("q").value = altLayout = "";
      content();
      if (version) {
        revisions();
        $("space").classList.remove("show-side");
      }
    } catch(err) {
      if (request===serial) fail(err);
    }
  }
  function copy() {
    let base = shown?.definition || current?.definition;
    if (edit) {
      try { base = formValue(); } catch(err) { return formError(err.message); }
    }
    if (!base) return;
    const returnKey = current?.key;
    const definition = {...base,name:Array.from(base.name).slice(0,44).join("")+" 副本"};
    const filtered = current?.filtered, verification = shown?.verification;
    current = shown = null;
    $("q").value = altLayout = "";
    editRules({definition,filtered,verification});
    edit.returnKey = returnKey;
    dirty = true;
  }
  function showAdjusted(card,result) {
    const target="/views?"+new URLSearchParams({account:group.account,room:group.room,run:card.run,class:card.number});
    if (target!==location.pathname+location.search) history.pushState(null,"",target);
    reset();
    currentPath=target;
    shown=result;
    editRules({definition:result.definition,snapshot:result});
    edit.origin=card;
    edit.returnPath="/views?"+new URLSearchParams({account:group.account,room:group.room,ideas:1,focus:card.run});
    dirty=true;
    if (matchMedia("(max-width:960px)").matches) $("space").classList.remove("show-side");
    $("pane").scrollIntoView({block:"start"});
  }
  function pendingView(busy) {
    // Keep the previous table at its original height until its replacement is
    // available. Only the view picker stays interactive during a switch.
    $("space").inert = busy;
    $("more").inert = busy;
    $("map").inert = busy;
    if (busy) $("results").setAttribute("aria-busy","true");
    else $("results").removeAttribute("aria-busy");
  }
  async function switchTable(key) {
    const request = ++serial;
    clearTimeout(timer);
    pendingView(true);
    markTab(key);
    error();
    try {
      const data = await api("read",{key});
      if (request!==serial) return;
      currentPath=location.pathname+location.search;
      current=shown=data;
      $("q").value=altLayout="";
      $("success").hidden=true;
      content();
    } catch (err) {
      if (request!==serial) return;
      if ([401,403,404].includes(err.status)) reset();
      else {
        history.replaceState(null,"",currentPath);
        heading();
      }
      fail(err);
    } finally {
      if (request===serial) pendingView(false);
    }
  }
  function openPage() {
    if (!group || !catalog) return;
    const params = new URLSearchParams(location.search);
    const draftLink = ["focus","before","flow","compare"].some(k=>params.has(k));
    const key = params.get("view");
    if (current && !edit && $("editor").hidden && $("ideas").hidden &&
        !params.has("new") && !params.has("ideas") && !params.has("run") &&
        !draftLink && key && !app.classList.contains("classification-mode")) {
      return switchTable(key);
    }
    reset();
    currentPath = location.pathname + location.search;
    if (params.get("new")==="1") return editRules();
    if (params.get("ideas")==="1" || (!params.has("view") && !params.has("run") && draftLink)) {
      ideaHeading();
      const ticket=serial;
      return ideas.show(params).catch(err=>{
        if(ticket!==serial)return;
        $("ideas").replaceChildren();
        fail(err);
      });
    }
    if (params.has("run")) {
      const request = ++serial;
      const run = params.get("run");
      if (!run || !/^\d+$/.test(params.get("class") || "")) return fail({payload:{error:"缺少有效的管家任务或分类草案编号。"}});
      api("preview",{run,class:Number(params.get("class"))}).then(result=>{
        if (request!==serial) return;
        shown = result;
        editRules({definition:result.definition,snapshot:result});
        edit.returnPath="/views?"+new URLSearchParams({account:group.account,room:group.room,ideas:"1",focus:run});
        if (matchMedia("(max-width:960px)").matches) $("space").classList.remove("show-side");
      }).catch(err=>{if(request===serial)fail(err);});
      return;
    }
    if (key) return read(key);
    library.show(params);
  }
  async function reload(key,note) {
    const request = ++serial;
    const data = await api("catalog",{watch:true});
    if (request!==serial) return;
    remember(data.revision);
    catalog = data;
    catalogueNav();
    navigate(path(key),true);
    $("success").textContent = note;
    $("success").hidden = false;
  }
  async function choose(i,first=false) {
    reset();
    remember(null);
    group = groups[i];
    auditModel=group.model_stages?.includes("classify")?group.account_model:trialModel;
    catalog = null;
    id("scope").value = String(i);
    id("owner").textContent = group.owner || "当前账号";
    id("group-name").textContent = id("mobile-group").textContent = group.name;
    AdminUI.setScope(group.account,group.room);
    publishScope();
    $("originals").href=scopedUrl("/originals");
    $("more").querySelector('a[href^="/govern"]').href=scopedUrl("/govern",{intent:"view"});
    try { localStorage.setItem("studio.scope",keyOf(group)); } catch {}
    $("tabs").replaceChildren();
    $("key").replaceChildren();
    $("key").disabled = $("new").disabled = true;
    document.title = "知识视图" + AdminUI.titleSuffix;
    const params = new URLSearchParams(location.search);
    if (!first) history.replaceState(null,"",path());
    else if (!params.has("account")) {
      params.set("account",group.account);
      params.set("room",group.room);
      history.replaceState(null,"","/views?"+params+location.hash);
    }
    const request = serial;
    try {
      const data = await api("catalog",{watch:true});
      if (request!==serial) return;
      remember(data.revision);
      catalog = data;
      catalogueNav();
      openPage();
    } catch(err) {
      if (request===serial) fail(err);
    }
  }
  async function start() {
    try {
      const data = await AdminUI.api("/api/govern/options",{method:"POST",json:{}});
      groups = data.groups;
      canAudit = data.audit_view===true;
      trialModel = data.models.find(m=>m.id!=="local");
      if (!groups.length) {
        id("group-name").textContent = "未选择";
        $("results").innerHTML = '<p class="empty">请先检查账号与群的关联。</p>';
        return;
      }
      clock = new Intl.DateTimeFormat("zh-CN",{timeZone:data.timezone,year:"numeric",month:"2-digit",day:"2-digit",
        hour:"2-digit",minute:"2-digit",hour12:false});
      groups.forEach((g,i)=>id("scope").add(new Option((g.owner || "当前账号")+" · "+g.name,i)));
      id("scope").disabled = false;
      let saved;
      try { saved = localStorage.getItem("studio.scope"); } catch {}
      const params=new URLSearchParams(location.search);
      if(params.has("account") || params.has("room")){
        const match=groups.findIndex(g=>String(g.account)===params.get("account") && String(g.room)===params.get("room"));
        if(match<0) {
          id("scope").value="";
          $("results").replaceChildren();
          error("此链接的账号或群不可用，请重新选择。");
          return;
        }
        return choose(match,true);
      }
      await choose(Math.max(0,groups.findIndex(g=>keyOf(g)===saved)),true);
    } catch(err) { fail(err); }
  }

  id("scope").onchange = e=>{
    const i = Number(e.target.value);
    e.target.value = group?String(groups.indexOf(group)):"";
    leave(()=>{AdminUI.drawer(false);choose(i);});
  };
  $("key").onchange = e=>{
    const key = e.target.value;
    e.target.value = edit?.key ?? current?.key ?? "";
    leave(()=>navigate(key===":ideas"?scopedUrl("/views",{ideas:1}):path(key===":all"?"":key)));
  };
  $("search").onsubmit = e=>{ e.preventDefault(); search(); };
  $("q").oninput = e=>{
    if (e.isComposing) return;
    ++serial;
    clearTimeout(timer);
    timer = setTimeout(()=>search(),280);
  };
  $("clear").onclick = ()=>{ $("q").value="";search(); };
  $("new").onclick = ()=>leave(()=>navigate(scopedUrl("/views",{new:1})));
  if ($("audit")) $("audit").onclick = async () => {
    if (sending || !current || edit || $("dialog").open) return;
    if (!auditModel) return error("抽查需要配置模型。重启时可用 --ask-key 输入本机网关密钥。");
    const selected=current, ticket=serial;
    const body={account:group.account,room:group.room,mode:"catalog",model:auditModel.id,
      audit_view:{key:current.key,version:current.version}};
    const submit = (name, fields={}) => AdminUI.api("/api/govern/"+name,{method:"POST",json:{...body,...fields}});
    $("audit").disabled=true;
    error();
    try {
      const p=await submit("preview");
      if(ticket!==serial || selected!==current || edit || $("dialog").open) return;
      const audit=p.audit, inside=audit.rows.filter(r=>r.actual).length;
      const items=audit.rows.map(r=>`<article><b>${esc(r.item.title)}</b>
        <small>${[r.item.kind,r.item.category,r.item.domain,r.item.book].filter(Boolean).map(esc).join(" · ")}</small>
        <div>${esc(r.item.text||"无正文节选")}</div></article>`).join("");
      confirm("抽查分类边界",`<p><b>${esc(audit.criteria.name)}</b> · v${num(audit.version)} · ${esc(group.name)}</p>
        <p>${esc(audit.criteria.description||"未填说明，只按视图名称判断。")}</p>
        <p>从 ${num(audit.total)} 条可抽查资料中选取近期更新的 ${num(audit.rows.length)} 条。视图内 ${num(inside)} 条，视图外 ${num(audit.rows.length-inside)} 条。</p>
        <small>按完整视图抽取，跳过固定样本、手选条目、成员及聊天事件。不使用搜索框筛选。</small>
        <details class="v-audit-items"><summary>查看将发送的 ${num(audit.rows.length)} 条资料</summary>${items}</details>
        <p>${esc(p.warnings.join(" "))}</p>
        <label class="v-audit-consent"><input type="checkbox" id="v-audit-consent">
        <span>同意将上述内容交给 ${esc(p.model_label)} 抽查，最多 ${num(p.budget.calls)} 次请求</span></label>`,"开始抽查", async ()=>{
          if (!$("audit-consent").checked || current!==selected) return;
          const result=await submit("start",{token:p.token,consent:true});
          location.assign("/govern?account="+body.account+"&room="+body.room+"&run="+encodeURIComponent(result.id));
        });
      $("confirm").disabled=true;
      $("audit-consent").onchange = e=>{ $("confirm").disabled=sending||!e.target.checked; };
    } catch(err) {
      if(ticket===serial && selected===current) fail(err);
    } finally {
      $("audit").disabled=false;
    }
  };
  $("settings").onclick = ()=>editRules({key:current.key,version:current.latest,definition:current.definition});
  $("log").onclick = revisions;
  $("preview").onclick = preview;
  $("save").onclick = save;
  function close() {
    if (edit) leave(()=>navigate(edit.returnPath || path(edit.returnKey || current?.key),true));
    else hideSide();
  }
  $("close").onclick = close;
  app.addEventListener("click",e=>{
    const b = e.target.closest("button,a");
    if (!b || b.disabled || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (b.hasAttribute("data-library-home")) {
      e.preventDefault();
      leave(()=>navigate(path()));
      return;
    }
    if (b.hasAttribute("data-ideas")) {
      e.preventDefault();
      leave(()=>navigate(scopedUrl("/views",{ideas:1})));
    }
    if (b.dataset.switch) {
      e.preventDefault();
      leave(()=>navigate(path(b.dataset.switch)));
    }
    if (b.dataset.layout) {
      altLayout = b.dataset.layout;
      content();
    }
    if (b.dataset.page) search(Number(b.dataset.page),true);
    if (b.dataset.version) read(current.key,Number(b.dataset.version));
    switch (b.dataset.act) {
      case "create": navigate(scopedUrl("/views",{new:1}));break;
      case "save": save();break;
      case "reselect":
        if (edit?.origin&&edit.snapshot?.adjustment) ideas.revise(edit.origin,0,edit.snapshot.definition.match.include);
        break;
      case "rules": $("space").classList.add("show-side");break;
      case "archive": archive();break;
      case "copy": copy();break;
      case "restore":
        editRules({key:current.key,version:current.latest,definition:current.definition,restore:true});
        if (!current.filtered) preview();
        break;
    }
  });
  document.addEventListener("click",e=>{
    if (!e.target.closest("#v-more") || e.target.closest("a,button")) $("more").open=false;
  });
  document.addEventListener("keydown",e=>{
    if (e.defaultPrevented || e.isComposing || document.querySelector("dialog[open]")) return;
    if (e.key==="Escape" && $("more").open) {
      $("more").open=false;
      $("more").querySelector("summary").focus();
      return;
    }
    if (app.classList.contains("classification-mode")) return;
    if (e.key==="Escape" && !$("editor").hidden) close();
    if (e.key==="/" && !$("tools").hidden && !e.target.closest("input,textarea,select")) {
      e.preventDefault();
      $("more").open=false;
      $("q").focus();
    }
  });
  window.addEventListener("beforeunload",e=>{
    if (dirty && !sending) { e.preventDefault(); e.returnValue=""; }
  });
  window.addEventListener("popstate",()=>{
    if (location.pathname+location.search===currentPath && !$("space").inert) return;
    const restorePage=()=>{
      const params=new URLSearchParams(location.search);
      if (groups && !id("scope").disabled && (params.has("account") || params.has("room")) &&
          (!group || String(group.account)!==params.get("account") || String(group.room)!==params.get("room"))) {
        const i=groups.findIndex(g=>String(g.account)===params.get("account") && String(g.room)===params.get("room"));
        if (i>=0) return choose(i,true);
        reset();
        group=catalog=null;
        id("scope").value="";
        id("owner").textContent="";
        id("group-name").textContent=id("mobile-group").textContent="选择范围";
        AdminUI.setScope(null,null);
        publishScope();
        $("tabs").replaceChildren();
        $("key").replaceChildren();
        $("key").disabled=$("new").disabled=true;
        $("results").replaceChildren();
        return error("此链接的账号或群不可用，请重新选择。");
      }
      openPage();
    };
    if (!dirty && !sending) return restorePage();
    const next = location.pathname + location.search;
    history.pushState(null,"",currentPath);
    if (!$("dialog").open) leave(()=>{dirty=false;history.replaceState(null,"",next);restorePage();});
  });
  // The shared revision watcher revalidates a restored page. Reloading the
  // document would discard the user's unsaved editor and scroll position.
  start();
})();
