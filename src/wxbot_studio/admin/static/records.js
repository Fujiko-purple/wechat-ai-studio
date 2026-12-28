// records.js · 数据驱动的字段模板 / 通用记录 / 分类合并拆分管理台页面（零构建，无外部依赖）
(function () {
  "use strict";
  var state = {
    account: null, room: null, groups: [], catalog: null, currentTab: "records",
    currentRecord: null, createTemplateId: null, templateId: null, templateHead: 0,
    templateToken: null, templatePreviewText: null, templateDraft: null, templateDraftInvalid: false, templateBaselineFields: [],
    mergeTarget: null, mergeSources: {}, mergeToken: null, mergePreviewText: null, mergeBinding: null, mergeDirty: false, mergeDraft: null,
    splitSource: null, splitToken: null, splitPreviewSource: null, splitPreviewNew: null, splitBinding: null, splitDirty: false, splitSourceDraft: null, splitNewDrafts: null,
    upgrade: null, upgradeToken: null, upgradeKey: null, upgradePreview: null
  };
  // 范围代次 + 请求/编辑代次守卫：异步成功、失败、finally 都先核对自己是否仍属当前范围与最新请求。
  var scopeGen = 0, serial = 0;
  var latest = {};   // 读取/预览通道：只采纳最新一次请求的结果
  var running = {};  // 写入通道：同一范围内防双击，并绑定当前请求
  var edits = { template: 0, merge: 0, split: 0, record: 0, upgrade: 0 }; // 各编辑面板的编辑代次，任何输入/选项变化都会递增
  function issue(channel) { var tok = { gen: scopeGen, id: ++serial }; latest[channel] = tok; return tok; }
  function current(channel, tok) { return !!tok && tok.gen === scopeGen && latest[channel] === tok; }
  function cancel(channel) { latest[channel] = null; }
  // 记录编辑器的任何 DOM 修改都递增编辑代次，并使在途预览失效；不得清除在途写入的 single-flight 令牌。
  function recordEdited() {
    edits.record += 1; cancel("recordPreview");
    var box = $("record-preview-result"); if (box) { box.hidden = true; box.innerHTML = ""; }
  }
  function acquire(channel) {
    var cur = running[channel];
    if (cur && cur.gen === scopeGen) return null;
    var tok = { gen: scopeGen, id: ++serial }; running[channel] = tok; latest[channel] = tok; return tok;
  }
  function holds(channel, tok) { return !!tok && running[channel] === tok && tok.gen === scopeGen; }
  function release(channel, tok) { if (running[channel] === tok) running[channel] = null; }
  function forget(channel) { running[channel] = null; latest[channel] = null; }
  function $(id) { return document.getElementById(id); }
  function esc(value) {
    return String(value == null ? "" : value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function pretty(value) { return JSON.stringify(value, null, 2); }
  function fmt(value) {
    if (value === null || value === undefined) return "—";
    if (typeof value === "boolean") return value ? "是" : "否";
    if (Array.isArray(value)) return value.length ? value.map(fmt).join("、") : "（空列表）";
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }
  function flash(kind, html) {
    var box = $("records-flash");
    if (!box) return;
    box.className = "callout records-flash " + (kind === "error" ? "callout-error" : kind === "success" ? "callout-success" : "notice");
    box.innerHTML = html;
    box.hidden = false;
  }
  function clearFlash() { var box = $("records-flash"); if (box) { box.hidden = true; box.innerHTML = ""; } }
  function errorText(err) {
    if (err && err.payload && typeof err.payload === "object") return err.payload.error || err.payload.message || err.message;
    return (err && err.message) || String(err);
  }
  async function post(action, body, withScope, scope) {
    var payload = Object.assign({}, body || {});
    var bound = scope || state;
    if (withScope !== false && bound.account != null) {
      if (!("account" in payload)) payload.account = bound.account;
      if (!("room" in payload)) payload.room = bound.room;
    }
    return window.AdminUI.api("/api/records/" + action, { method: "POST", json: payload });
  }
  async function call(action, body, withScope, ok) {
    try { return await post(action, body, withScope); }
    catch (err) {
      if (!ok || ok()) flash("error", "<b>操作未完成</b> " + esc(errorText(err)));
      throw err;
    }
  }
  function activeTemplates() {
    return ((state.catalog || {}).templates || []).filter(function (t) { return t.status === "active" && t.definition; });
  }
  function activeClasses() {
    return ((state.catalog || {}).classes || []).filter(function (c) { return c.status === "active" && c.definition; });
  }
  function classById(id) {
    return ((state.catalog || {}).classes || []).filter(function (c) { return Number(c.class_id) === Number(id); })[0] || null;
  }
  function templateById(id) {
    return ((state.catalog || {}).templates || []).filter(function (t) { return Number(t.template_id) === Number(id); })[0] || null;
  }

  // ── 作用域与加载 ─────────────────────────────────────────────
  function fillScope() {
    var select = $("records-scope");
    if (!select) return;
    select.innerHTML = "";
    (state.groups || []).forEach(function (g) {
      var opt = document.createElement("option");
      opt.value = g.account + "/" + g.room;
      opt.textContent = (g.name || "群 " + g.room) + " · " + (g.owner || "账号 " + g.account);
      opt.title = opt.textContent;
      if (Number(g.account) === Number(state.account) && Number(g.room) === Number(state.room)) opt.selected = true;
      select.appendChild(opt);
    });
    var label = (state.groups || []).filter(function (g) { return Number(g.account) === Number(state.account) && Number(g.room) === Number(state.room); })[0];
    var note = $("scope-label");
    select.title = label ? (label.name || "群 " + label.room) + " · " + (label.owner || "账号 " + label.account) : "请选择账号与群";
    if (note) {
      note.innerHTML = label ? "<small>" + esc(label.owner || "当前账号") + "</small><b>" + esc(label.name) + "</b>" : "未选择";
      note.title = label ? (label.owner || "当前账号") + " · " + label.name : "请选择账号与群";
    }
    if ($("mobile-group")) $("mobile-group").textContent = label ? label.name : "";
    select.disabled = !(state.groups || []).length;
  }
  function applyCatalog(cat) {
    state.catalog = cat;
    state.groups = cat.groups || [];
    state.account = cat.account_scope_id;
    state.room = cat.group_scope_id;
    if (state.account != null) {
      try { localStorage.setItem("studio.scope", state.account + "/" + state.room); } catch (e) {}
      window.AdminUI.setScope?.(state.account, state.room);
    }
    fillScope();
    renderAll();
  }
  async function loadCatalogFrom(account, room) {
    var tok = issue("catalog");
    try {
      var cat = await post("catalog", { account: account, room: room }, false);
      if (!current("catalog", tok)) return false;
      applyCatalog(cat);
      return true;
    } catch (err) {
      if (!current("catalog", tok)) return false;
      flash("error", "<b>切换失败</b> " + esc(errorText(err)));
      return false;
    }
  }
  // 范围切换：递增范围代次，作废所有在途请求与旧范围预览/选中/编辑稿，再加载新范围。
  function resetWorkspaceForScope() {
    scopeGen += 1; running = {}; latest = {};
    edits.template += 1; edits.merge += 1; edits.split += 1; edits.record += 1; edits.upgrade += 1;
    state.catalog = null; state.currentRecord = null; state.createTemplateId = null;
    state.templateId = null; state.templateHead = 0; state.templateToken = null; state.templatePreviewText = null; state.templateDraft = null; state.templateDraftInvalid = false; state.templateBaselineFields = [];
    state.mergeTarget = null; state.mergeSources = {}; state.mergeToken = null; state.mergePreviewText = null; state.mergeBinding = null; state.mergeDirty = false; state.mergeDraft = null;
    state.splitSource = null; state.splitToken = null; state.splitPreviewSource = null; state.splitPreviewNew = null; state.splitBinding = null; state.splitDirty = false; state.splitSourceDraft = null; state.splitNewDrafts = null;
    state.upgrade = null; state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null;
    $("record-detail").innerHTML = "<div class=records-empty><p>已切换账号与群，请选择记录。</p></div>";
    ["record-list", "template-list", "pending-list", "template-history", "class-history", "merge-sources"].forEach(function (id) { var el = $(id); if (el) el.innerHTML = ""; });
    ["template-definition", "template-rationale", "merge-definition", "merge-rationale", "split-source-definition", "split-new-definitions", "split-rationale"].forEach(function (id) { var el = $(id); if (el) el.value = ""; });
    ["merge-target", "split-source", "history-class"].forEach(function (id) { var el = $(id); if (el) el.innerHTML = ""; });
    if ($("split-source-status")) $("split-source-status").value = "retired";
    var pbox = $("template-preview-result"); if (pbox) { pbox.hidden = true; pbox.innerHTML = ""; }
    var mbox = $("merge-result"); if (mbox) { mbox.hidden = true; mbox.innerHTML = ""; }
    var sbox = $("split-result"); if (sbox) { sbox.hidden = true; sbox.innerHTML = ""; }
    ["template-submit", "merge-submit", "split-submit"].forEach(function (id) { var b = $(id); if (b) b.disabled = true; });
    ["template-retire", "template-history-btn"].forEach(function (id) { var b = $(id); if (b) b.hidden = true; });
    if ($("template-editor-title")) $("template-editor-title").textContent = "模板编辑";
    if ($("template-meta")) $("template-meta").textContent = "";
    if (typeof renderTemplateBuilder === "function") { renderTemplateBuilder(); updateTemplateRemovalWarning(); }
    if (typeof renderMergeBuilder === "function") renderMergeBuilder();
    if (typeof renderSplitBuilders === "function") renderSplitBuilders();
    clearFlash();
  }
  async function boot() {
    var tok = issue("catalog");
    try {
      var saved = null;
      var params = new URLSearchParams(location.search);
      var initial = $("records-app").dataset.initialRecord || params.get("record_id");
      var explicit = params.has("account") || params.has("room");
      function valid(key) {
        return params.getAll(key).length === 1 && /^[1-9][0-9]*$/.test(params.get(key))
          && Number.isSafeInteger(Number(params.get(key)));
      }
      if ((explicit && (!valid("account") || !valid("room"))) ||
          (params.has("record_id") && !valid("record_id")) ||
          (initial && (!Number.isSafeInteger(Number(initial)) || Number(initial) < 1))) {
        throw new Error("链接中的账号、群或记录无效，请从知识库重新打开。");
      }
      try { saved = localStorage.getItem("studio.scope") || localStorage.getItem("wxbot.records.scope"); } catch (e) {}
      if (explicit) saved = params.get("account") + "/" + params.get("room");
      var cat = null;
      if (saved && saved.indexOf("/") > 0) {
        var parts = saved.split("/");
        try { cat = await post("catalog", { account: Number(parts[0]), room: Number(parts[1]) }, false); }
        catch (e) { if (explicit || initial) throw e; cat = null; }
        if (!current("catalog", tok)) return;
        if (explicit && (!cat || cat.account_scope_id !== Number(parts[0]) || cat.group_scope_id !== Number(parts[1])))
          throw new Error("该群不可用，请核对账号与群的授权。");
      }
      if (!cat) {
        cat = await post("catalog", {}, false);
        if (!current("catalog", tok)) return;
      }
      applyCatalog(cat);
      if (initial) openRecord(Number(initial));
    } catch (err) {
      if (current("catalog", tok)) {
        $("record-list").innerHTML = "<div class='records-empty records-wait'><a class='text-link' href='/records'>返回记录列表</a> · <a class='text-link' href='/views'>从知识库重新选择</a></div>";
        flash("error", "<b>页面读取失败</b> " + esc(errorText(err)));
      }
    }
  }
  async function refreshCatalogQuiet() {
    if (state.account == null) return;
    var tok = issue("quiet"); var gen = scopeGen; var account = state.account, room = state.room;
    try {
      var cat = await post("catalog", { account: account, room: room }, false);
      if (!current("quiet", tok) || gen !== scopeGen) return;
      state.catalog = cat; state.groups = cat.groups || [];
      renderRecords(); renderTemplatesList(); renderClasses(true); renderPending();
      // 安静刷新改变分类头版本/目标、撤销目标或来源时，旧预览不再对应当前编辑器；保留编辑稿，但撤销可提交绑定。
      var activeNow = activeClasses();
      var activeIds = activeNow.map(function (c) { return Number(c.class_id); });
      var mergeTargetNow = Number($("merge-target").value);
      var checkedSourcesNow = Array.prototype.slice.call(document.querySelectorAll("[data-merge-source]:checked")).map(function (el) { return Number(el.value); });
      var mergeTargetUsable = activeIds.indexOf(mergeTargetNow) >= 0;
      var mergeSourcesUsable = checkedSourcesNow.every(function (id) { return activeIds.indexOf(id) >= 0; });
      if (state.mergeToken && state.mergeBinding && (!sameMergeContext({ key: state.mergeBinding.key }) || !mergeTargetUsable || !mergeSourcesUsable)) { edits.merge += 1; clearMergePreview(); }
      if (state.splitToken && state.splitBinding && !sameSplitContext({ key: state.splitBinding.key })) { edits.split += 1; clearSplitPreview(); }
      if (state.upgrade && state.upgradeToken) {
        var upgradeHeadNow = templateById(state.upgrade.templateId);
        if (!upgradeHeadNow || upgradeHeadNow.status !== "active" || Number(upgradeHeadNow.head_version) !== Number(state.upgrade.targetVersion)) {
          state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null; edits.upgrade += 1; cancel("upgradePreview");
          var ub = $("record-upgrade-submit-btn"); if (ub) ub.disabled = true; var upb = $("record-upgrade-preview-result"); if (upb) upb.hidden = true;
        }
      }
    } catch (e) { /* 保留当前可读内容，错误已在主操作中显示 */ }
  }

  // ── 标签页 ──────────────────────────────────────────────────
  function switchTab(tab) {
    state.currentTab = tab;
    Array.prototype.forEach.call(document.querySelectorAll(".records-tab"), function (btn) {
      var on = btn.dataset.tab === tab;
      btn.classList.toggle("is-active", on); btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    Array.prototype.forEach.call(document.querySelectorAll(".records-panel"), function (panel) {
      panel.hidden = panel.id !== "panel-" + tab;
    });
  }

  // ── 通用字段控件 ─────────────────────────────────────────────
  function scalarControl(type, constraints, value, attr) {
    var c = constraints || {};
    var v = value === null || value === undefined ? "" : value;
    if (type === "text") {
      var maxLen = c.max_len || 2000;
      return "<textarea rows=2 maxlength=" + Number(maxLen) + " " + attr + ">" + esc(v) + "</textarea>";
    }
    if (type === "number") {
      return "<input type=number step=any " + attr + " value=\"" + esc(v) + "\" placeholder=\"数值\">";
    }
    if (type === "boolean") {
      return "<select " + attr + "><option value=''>请选择</option><option value=true" + (v === true || v === "true" ? " selected" : "") + ">是</option><option value=false" + (v === false || v === "false" ? " selected" : "") + ">否</option></select>";
    }
    if (type === "datetime") {
      return "<input type=text " + attr + " value=\"" + esc(v) + "\" placeholder=\"2026-12-21T10:00:00+08:00\" maxlength=64>";
    }
    if (type === "enum") {
      var opts = "<option value=''>请选择</option>";
      (c.values || []).forEach(function (item) {
        opts += "<option value=\"" + esc(item) + "\"" + (String(v) === String(item) ? " selected" : "") + ">" + esc(item) + "</option>";
      });
      if (v !== "" && !(c.values || []).some(function (item) { return String(item) === String(v); })) {
        opts = "<option value=\"" + esc(v) + "\" selected>当前值（不在新枚举中）" + esc(v) + "</option>" + opts;
      }
      return "<select " + attr + ">" + opts + "</select>";
    }
    if (type === "object_ref") {
      var kinds = c.kinds || [];
      var choices = ((state.catalog || {}).reference_options || []).filter(function (o) { return !kinds.length || kinds.indexOf(o.kind) >= 0; });
      var html = "<option value=''>不引用对象</option>";
      var matched = false;
      choices.forEach(function (o) {
        var sel = String(o.id) === String(v) ? " selected" : "";
        if (sel) matched = true;
        html += "<option value=" + Number(o.id) + sel + ">" + esc(o.kind_label) + " · " + esc(o.label) + "（v" + esc(o.version == null ? "?" : o.version) + "）</option>";
      });
      if (v !== "" && !matched) {
        html = "<option value=\"" + esc(v) + "\" selected>#" + esc(v) + "（当前引用，可能已失效/归档）</option>" + html;
      }
      return "<select " + attr + ">" + html + "</select>";
    }
    return "<input type=text " + attr + " value=\"" + esc(v) + "\">";
  }
  function constraintHint(field) {
    var c = field.constraints || {};
    if (field.type === "list") {
      var extra = [];
      if (c.item_type === "text") extra.push("每项 " + (c.min_len || 0) + "–" + c.max_len + " 字");
      if (c.item_type === "number") extra.push("每项 " + (c.min == null ? "−∞" : c.min) + "–" + (c.max == null ? "+∞" : c.max));
      if (c.item_type === "enum") extra.push("可选：" + (c.values || []).join(" / "));
      if (c.item_type === "object_ref") extra.push("可引用类型：" + (c.kinds || []).join(" / "));
      return "最多 " + c.max_items + " 项；元素类型 " + c.item_type + (extra.length ? "（" + extra.join("；") + "）" : "");
    }
    if (field.type === "text") return "文本 " + (c.min_len || 0) + "–" + c.max_len + " 字";
    if (field.type === "number") return "数值 " + (c.min == null ? "无下限" : c.min) + " 至 " + (c.max == null ? "无上限" : c.max);
    if (field.type === "enum") return "可选值：" + (c.values || []).join(" / ");
    if (field.type === "object_ref") return "可引用对象类型：" + (c.kinds || []).join(" / ");
    if (field.type === "datetime") return "ISO8601 日期时间文本";
    if (field.type === "boolean") return "布尔值";
    return "";
  }
  function listRowHtml(field, value) {
    var c = field.constraints || {};
    return "<div class=record-list-row data-list-item>" + scalarControl(c.item_type, c, value, "data-list-item-value") +
      "<button type=button class='btn btn-quiet' data-list-remove aria-label='移除这一项' title='移除这一项'>×</button></div>";
  }
  function fieldGroup(field, value) {
    var c = field.constraints || {};
    var control;
    if (field.type === "list") {
      var items = Array.isArray(value) ? value : [];
      control = "<div class=record-list-input data-list-field='" + esc(field.name) + "' data-item-type='" + esc(c.item_type) + "'>" +
        items.map(function (item) { return listRowHtml(field, item); }).join("") +
        "<button type=button class='btn' data-list-add>+ 添加一项</button></div>";
    } else {
      control = scalarControl(field.type, c, value, "data-value-field='" + esc(field.name) + "'");
    }
    return "<div class=record-field data-record-field='" + esc(field.name) + "'>" +
      "<label>" + esc(field.label) + " <code>" + esc(field.name) + "</code> <span class=records-type-chip>" + esc(field.type) + "</span>" +
      (field.required ? " <em class=records-required>必填</em>" : "") + "</label>" + control +
      "<small>" + esc(constraintHint(field)) + "</small></div>";
  }
  function recordFieldsHtml(definition, values) {
    return (definition.fields || []).map(function (f) { return fieldGroup(f, values ? values[f.name] : undefined); }).join("");
  }
  function readScalar(control, type) {
    if (!control) return undefined;
    var raw = control.value;
    if (type === "boolean") return raw === "" ? undefined : raw === "true";
    if (type === "number") {
      if (raw === "" || raw === null) return undefined;
      var num = Number(raw);
      if (!isFinite(num)) throw new Error("请输入有效数值");
      return num;
    }
    if (type === "object_ref") return raw === "" ? undefined : Number(raw);
    if (type === "text") return raw;
    return raw === "" ? undefined : String(raw).trim();
  }
  function collectValues(form, definition, previous) {
    var prev = previous || {};
    var out = {};
    (definition.fields || []).forEach(function (field) {
      var v;
      if (field.type === "list") {
        var wrap = form.querySelector("[data-list-field='" + field.name + "']");
        var arr = [];
        if (wrap) {
          Array.prototype.forEach.call(wrap.querySelectorAll("[data-list-item]"), function (row) {
            var got = readScalar(row.querySelector("[data-list-item-value]"), field.constraints.item_type);
            if (got !== undefined) arr.push(got);
          });
        }
        if (arr.length > 0 || Object.prototype.hasOwnProperty.call(prev, field.name) || field.required) out[field.name] = arr;
      } else {
        var ctl = form.querySelector("[data-value-field='" + field.name + "']");
        v = readScalar(ctl, field.type);
        if (v === undefined) { if (field.required) out[field.name] = ""; return; }
        if (field.type === "text" && v === "" && !field.required && !Object.prototype.hasOwnProperty.call(prev, field.name)) return;
        out[field.name] = v;
      }
    });
    return out;
  }

  // ── 记录列表与详情 ───────────────────────────────────────────
  function recordMatches(row) {
    var q = ($("record-search") && $("record-search").value || "").trim().toLowerCase();
    var status = $("record-status-filter") ? $("record-status-filter").value : "";
    if (status && row.status !== status) return false;
    if (!q) return true;
    return [row.title, row.summary, row.template_name, JSON.stringify(row.values || {})].join(" ").toLowerCase().indexOf(q) >= 0;
  }
  function renderRecords() {
    var box = $("record-list");
    if (!box) return;
    var cat = state.catalog || {};
    if (!cat.schema_ready) { box.innerHTML = "<p class='notice'>世界库尚未升级字段模板/通用记录结构（v8），当前页面只读。</p>"; return; }
    var rows = (cat.records || []).filter(recordMatches);
    var newBtn = $("record-new");
    if (newBtn) newBtn.disabled = !activeTemplates().length;
    if (!rows.length) {
      if (!(cat.records || []).length && !activeTemplates().length) {
        box.innerHTML = "<div class='records-empty records-first'><p>还没有通用记录</p>" +
          "<p>先用模板定义要填写的字段。模板通过审核后，就可以添加记录。</p>" +
          "<button class='btn btn-primary' type='button' data-first-template>创建字段模板</button></div>";
      } else {
        box.innerHTML = "<div class=records-empty><p>" + ((cat.records || []).length ? "没有符合筛选条件的记录。" : "还没有通用记录。") + "</p></div>";
      }
      return;
    }
    box.innerHTML = rows.map(function (row) {
      var selected = state.currentRecord && Number(state.currentRecord.object.id) === Number(row.id);
      var chips = (row.fields || []).slice(0, 3).map(function (f) { return "<span class=records-chip><b>" + esc(f.label) + "</b> " + esc(fmt(f.value)) + "</span>"; }).join("");
      var warn = row.template_error ? "<p class='notice'>模板/值异常 · 只读</p>" : (row.warnings && row.warnings.length ? "<p class='muted'>" + esc(row.warnings[0]) + "</p>" : "");
      return "<button type=button class='records-row" + (selected ? " is-selected" : "") + "' data-record-id=" + Number(row.id) + " aria-pressed=" + (selected ? "true" : "false") + ">" +
        "<span class=records-row-head><strong>" + esc(row.title) + "</strong><span class='records-badge " + (row.status === "active" ? "is-active" : "is-archived") + "'>" + (row.status === "active" ? "有效" : "已归档") + "</span></span>" +
        "<span class=records-row-meta>" + esc(row.template_name) + " v" + esc(row.template_version) + " · 对象 v" + esc(row.version) + (row.read_only ? " · 只读" : "") + (row.upgrade_available ? " <span class=records-upgrade-badge>· 可升级模板</span>" : "") + "</span>" +
        (chips ? "<span class=records-chips>" + chips + "</span>" : "") + warn + "</button>";
    }).join("");
  }
  function renderRecordCreate() {
    var templates = activeTemplates();
    if (!templates.length) { flash("error", "当前账号和群没有启用中的字段模板；请先到“字段模板”新建并发布一个模板。"); return; }
    recordEdited(); discardUpgradeDraft();
    state.currentRecord = null;
    state.createTemplateId = state.createTemplateId && templates.some(function (t) { return Number(t.template_id) === Number(state.createTemplateId); }) ? state.createTemplateId : templates[0].template_id;
    renderRecordCreateForm();
    renderRecords();
  }
  function renderRecordCreateForm() {
    var templates = activeTemplates();
    var tpl = templates.filter(function (t) { return Number(t.template_id) === Number(state.createTemplateId); })[0] || templates[0];
    if (!tpl) return;
    state.createTemplateId = tpl.template_id;
    var options = templates.map(function (t) { return "<option value=" + Number(t.template_id) + (Number(t.template_id) === Number(tpl.template_id) ? " selected" : "") + ">#" + Number(t.template_id) + " · " + esc(t.definition.name) + " · v" + Number(t.head_version) + "</option>"; }).join("");
    $("record-detail").innerHTML = "<div class='records-detail-body'><h3>新建通用记录提案</h3>" +
      "<div class=records-inline><label for=record-template-select>字段模板</label><select id=record-template-select>" + options + "</select><span class=muted>绑定发布时的模板版本；记录创建后模板再改版也不会静默改动它。</span></div>" +
      "<form id=record-editor-form class=records-form autocomplete=off>" +
      "<div class=record-field><label for=record-title>标题 <em class=records-required>必填</em></label><input id=record-title type=text maxlength=200 placeholder='例如：12月20日研发交接记录'></div>" +
      "<div class=record-field><label for=record-summary>摘要（可为空，最多 2000 字）</label><textarea id=record-summary rows=2 maxlength=2000></textarea></div>" +
      "<div id=record-fields>" + recordFieldsHtml(tpl.definition, {}) + "</div>" +
      "<div class=record-field><label for=record-rationale>提案理由</label><input id=record-rationale type=text maxlength=500 placeholder='为什么录入这条记录、对应哪些群聊证据'></div>" +
      "<div class=record-field><label for=record-evidence>证据消息 UID（可选，逗号或换行分隔，最多 8 条）</label><input id=record-evidence type=text placeholder='合成测试可留空'></div>" +
      "<div class=records-actions><button type=button class='btn' id=record-preview-btn>预览校验</button><button type=button class='btn btn-primary' id=record-submit-btn>提交创建提案</button></div>" +
      "<div id=record-preview-result class=records-preview hidden></div></form></div>";
  }
  function renderRecordDetail(info) {
    var obj = info.object, tpl = info.template || {}, rec = info.record || {};
    var warnings = info.warnings || [];
    var html = "<div class=records-detail-body><div class=records-detail-head><h3>" + esc(rec.title || "（无标题记录）") + "</h3><span class='records-badge " + (obj.status === "active" ? "is-active" : "is-archived") + "'>" + (obj.status === "active" ? "有效" : "已归档") + "</span></div>" +
      "<p class=records-row-meta>记录 #" + Number(obj.id) + " · 对象 v" + Number(obj.version) + " · 模板 " + esc(tpl.name || ("#" + (rec.template_id || "?"))) + " v" + esc(rec.template_version) + "（模板状态 " + esc(tpl.status || "unknown") + "，当前 head v" + esc(tpl.head_version == null ? "?" : tpl.head_version) + "）</p>";
    if (warnings.length) html += "<div class='callout notice' role=alert><b>只读提示</b><ul>" + warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul></div>";
    if (tpl.definition && info.fields && info.fields.length) {
      html += "<table class='records-table records-fields-table'><thead><tr><th>字段</th><th>类型</th><th>值</th></tr></thead><tbody>" +
        info.fields.map(function (f) { return "<tr><td><b>" + esc(f.label) + "</b> <code>" + esc(f.name) + "</code></td><td>" + esc(f.type) + "</td><td>" + esc(fmt(f.value)) + "</td></tr>"; }).join("") + "</tbody></table>";
      if (rec.summary) html += "<p class=records-summary>" + esc(rec.summary) + "</p>";
    } else {
      html += "<div class='callout notice'>此记录绑定的模板版本不可用或字段值损坏，不能按正常字段渲染；以下仅展示已存原始值供人工核对，不做编辑。</div>" +
        "<pre class=records-code>" + esc(pretty(info.values_raw != null ? info.values_raw : info.values)) + "</pre>";
    }
    if (!info.read_only && tpl.definition && obj.status === "active") {
      html += "<details class=records-edit-details open><summary>编辑这条记录（生成受审提案）</summary><form id=record-editor-form class=records-form autocomplete=off>" +
        "<div class=record-field><label for=record-title>标题</label><input id=record-title type=text maxlength=200 value=\"" + esc(rec.title || "") + "\"></div>" +
        "<div class=record-field><label for=record-summary>摘要</label><textarea id=record-summary rows=2 maxlength=2000>" + esc(rec.summary || "") + "</textarea></div>" +
        "<div id=record-fields>" + recordFieldsHtml(tpl.definition, info.values || {}) + "</div>" +
        "<div class=record-field><label for=record-rationale>提案理由</label><input id=record-rationale type=text maxlength=500 placeholder='为什么修改这些字段'></div>" +
        "<div class=record-field><label for=record-evidence>证据消息 UID（可选，逗号或换行分隔）</label><input id=record-evidence type=text></div>" +
        "<div class=records-actions><button type=button class='btn' id=record-preview-btn>预览校验</button><button type=button class='btn btn-primary' id=record-submit-btn>提交更新提案</button><button type=button class='btn btn-danger' id=record-archive-btn>归档记录提案</button></div>" +
        "<div id=record-preview-result class=records-preview hidden></div></form></details>";
    } else if (info.read_only) {
      html += "<p class=notice>当前记录只读（已归档或模板/值异常），历史与原文保留可查，不会按猜测编辑。</p>";
    }
    html += upgradeEntryHtml(info, info.template || {});
    var history = info.history || [];
    html += "<h4>版本与审核历史</h4>";
    if (!history.length) html += "<p class=muted>尚无人工审批落地记录。</p>";
    else html += "<div class='records-history'>" + history.map(function (h) {
      var labels = { create_object: "创建", update_object: "修改", archive_object: "归档" };
      var changes = (h.changes || []).map(function (c) { return "<li>" + esc(c.field) + "：" + esc(fmt(c.from)) + " → " + esc(fmt(c.to)) + "</li>"; }).join("");
      return "<div class=records-history-row><b>" + esc(labels[h.action] || h.action) + "</b> · 提案 #" + esc(h.proposal_id) + " · " + esc(h.actor_id || h.actor_type) + " · " + esc(h.created_at) +
        " · v" + esc(h.from_version == null ? "—" : h.from_version) + " → v" + esc(h.to_version) + (changes ? "<ul>" + changes + "</ul>" : "") + "</div>";
    }).join("") + "</div>";
    html += "</div>";
    $("record-detail").innerHTML = html;
  }
  async function openRecord(id) {
    var tok = issue("recordOpen"), editAt = edits.record, upgradeAt = edits.upgrade;
    function ok() { return current("recordOpen", tok) && edits.record === editAt && edits.upgrade === upgradeAt; }
    try {
      var info = await call("record_get", { record_id: Number(id) }, true, ok);
      if (!ok()) return;
      state.currentRecord = info;
      state.createTemplateId = null;
      discardUpgradeDraft();
      history.replaceState(null, "", "/records?account=" + state.account + "&room=" + state.room + "&record_id=" + Number(id));
      renderRecords(); renderRecordDetail(info);
      recordEdited();
    } catch (err) { /* 已按范围/请求/编辑代次决定是否提示 */ }
  }
  function parseEvidence(text) {
    return String(text || "").split(/[\s,，]+/).map(function (s) { return s.trim(); }).filter(Boolean);
  }
  function currentEditorContext(mode) {
    if (mode === "create") {
      var tpl = templateById(state.createTemplateId);
      var form = $("record-editor-form");
      if (!tpl || !form) throw new Error("请选择启用中的字段模板");
      var previous = {};
      var values;
      try { values = collectValues(form, tpl.definition, previous); } catch (e) { throw e; }
      return { template: tpl, title: $("record-title").value, summary: $("record-summary").value, values: values, rationale: $("record-rationale").value, evidence: parseEvidence($("record-evidence").value) };
    }
    var info = state.currentRecord;
    if (!info) throw new Error("还没有选择记录");
    var f = $("record-editor-form");
    if (!f) throw new Error("当前记录没有可编辑表单");
    var newValues;
    try { newValues = collectValues(f, info.template.definition, info.values || {}); } catch (e2) { throw e2; }
    var changed = {};
    var title = $("record-title").value;
    var summary = $("record-summary").value;
    if (title !== (info.record.title || "")) changed.title = title;
    if (summary !== (info.record.summary || "")) changed.summary = summary;
    if (JSON.stringify(newValues) !== JSON.stringify(info.values || {})) changed.values = newValues;
    return { info: info, fields: changed, rationale: $("record-rationale").value, evidence: parseEvidence($("record-evidence").value) };
  }
  function previewHtml(result) {
    return "<b>预览通过</b><pre class=records-code>" + esc(pretty(result)) + "</pre>";
  }
  function recordEditorPayload(mode) {
    if (mode === "edit") {
      var c = currentEditorContext("edit");
      return { action: "record_update_preview", submitAction: "record_update_submit", payload: { record_id: c.info.object.id, expected_version: c.info.object.version, fields: c.fields }, submit: { record_id: c.info.object.id, expected_version: c.info.object.version, fields: c.fields, rationale: c.rationale, evidence_msg_uids: c.evidence } };
    }
    var cr = currentEditorContext("create");
    return { action: "record_create_preview", submitAction: "record_create_submit", payload: { template_id: cr.template.template_id, template_version: cr.template.head_version, title: cr.title, summary: cr.summary, values: cr.values }, submit: { template_id: cr.template.template_id, template_version: cr.template.head_version, title: cr.title, summary: cr.summary, values: cr.values, rationale: cr.rationale, evidence_msg_uids: cr.evidence } };
  }
  function recordSnapshotKey(mode) {
    try {
      var snap = recordEditorPayload(mode);
      return JSON.stringify({ mode: mode, payload: snap.payload, submit: snap.submit });
    } catch (e) { return null; }
  }
  async function recordPreview() {
    var box = $("record-preview-result");
    var tok = issue("recordPreview"), gen = scopeGen, editAt = edits.record;
    var ok = function () { return current("recordPreview", tok) && gen === scopeGen && edits.record === editAt; };
    try {
      var mode = state.currentRecord ? "edit" : "create";
      var snap = recordEditorPayload(mode);
      if (mode === "edit" && !Object.keys(snap.payload.fields).length) { flash("info", "没有检测到字段变化。"); return; }
      var key = JSON.stringify({ mode: mode, payload: snap.payload, submit: snap.submit });
      ok = function () { return current("recordPreview", tok) && gen === scopeGen && edits.record === editAt && recordSnapshotKey(mode) === key; };
      var res = await call(snap.action, snap.payload, true, ok);
      if (!ok()) return;
      if (box) { box.hidden = false; box.innerHTML = previewHtml(res); }
      clearFlash();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>校验未通过</b> " + esc(err.message)); }
  }
  async function recordSubmit() {
    var tok = acquire("recordSubmit"); if (!tok) return;
    var gen = scopeGen, editAt = edits.record;
    var ok = function () { return holds("recordSubmit", tok) && gen === scopeGen && edits.record === editAt; };
    try {
      var mode = state.currentRecord ? "edit" : "create";
      var snap = recordEditorPayload(mode);
      if (mode === "edit" && !Object.keys(snap.payload.fields).length) { flash("info", "没有检测到字段变化。"); return; }
      if (!String(snap.submit.rationale || "").trim()) { flash("error", "请填写提案理由。"); return; }
      var key = JSON.stringify({ mode: mode, payload: snap.payload, submit: snap.submit });
      function active() { return holds("recordSubmit", tok) && gen === scopeGen; }
      // 请求发出前必须仍是同一编辑代次/同一稿；写请求一经发出，其成功或失败属于该发送快照，不能再被后续编辑改写成另一稿的结果。
      ok = function () { return active() && edits.record === editAt && recordSnapshotKey(mode) === key; };
      await call(snap.action, snap.payload, true, ok);
      if (!ok()) return;
      var res = await call(snap.submitAction, snap.submit, true, ok);
      if (!active()) return;
      var still = ok();
      if (still) {
        flash("success", "<b>已生成待审提案</b> #" + Number(res.proposal_id) + "（" + (res.created === false ? "幂等命中已有提案" : "新建") + "），请到 <a class=text-link href='/inbox/" + Number(res.proposal_id) + "'>收件箱 #" + Number(res.proposal_id) + " 人工审核</a>。");
      } else {
        flash("success", "<b>已生成待审提案</b> #" + Number(res.proposal_id) + "（" + (res.created === false ? "幂等命中已有提案" : "新建") + "，按发送时的稿提交）；当前编辑内容已变化，所改内容尚未提交，请核对后另行提交。");
      }
      await refreshCatalogQuiet();
    } catch (err) { if (ok() && err && err.message && !(err.payload)) flash("error", "<b>提交未完成</b> " + esc(err.message)); }
    finally { release("recordSubmit", tok); }
  }
  async function recordArchive() {
    var tok = acquire("recordArchive"); if (!tok) return;
    var gen = scopeGen, editAt = edits.record;
    var ok = function () { return holds("recordArchive", tok) && gen === scopeGen && edits.record === editAt; };
    try {
      if (!state.currentRecord) return;
      var info = state.currentRecord;
      var rationale = $("record-rationale") ? $("record-rationale").value : "";
      var evidence = parseEvidence($("record-evidence") ? $("record-evidence").value : "");
      if (!rationale.trim()) { flash("error", "归档前请填写提案理由。"); return; }
      if (!window.confirm("提交归档提案？批准后对象标记为已归档并保留全部历史，不物理删除。")) return;
      var recordId = info.object.id, version = info.object.version;
      var editorKey = recordSnapshotKey("edit");
      var key = JSON.stringify({ record: recordId, version: version, rationale: rationale, evidence: evidence, editor: editorKey });
      function active() { return holds("recordArchive", tok) && gen === scopeGen; }
      ok = function () {
        if (!active() || edits.record !== editAt || !state.currentRecord) return false;
        if (state.currentRecord.object.id !== recordId || state.currentRecord.object.version !== version) return false;
        return JSON.stringify({ record: recordId, version: version, rationale: $("record-rationale") ? $("record-rationale").value : "", evidence: parseEvidence($("record-evidence") ? $("record-evidence").value : ""), editor: recordSnapshotKey("edit") }) === key;
      };
      await call("record_archive_preview", { record_id: recordId, expected_version: version }, true, ok);
      if (!ok()) return;
      var res = await call("record_archive_submit", { record_id: recordId, expected_version: version, rationale: rationale, evidence_msg_uids: evidence }, true, ok);
      if (!active()) return;
      var still = ok();
      if (still) {
        flash("success", "<b>已生成归档提案</b> #" + Number(res.proposal_id) + "，请到 <a class=text-link href='/inbox/" + Number(res.proposal_id) + "'>收件箱 #" + Number(res.proposal_id) + " 人工审核</a>。");
      } else {
        flash("success", "<b>已生成归档提案</b> #" + Number(res.proposal_id) + "（按发送时的记录与理由提交）；当前编辑内容已变化，所改内容尚未提交。");
      }
      await refreshCatalogQuiet();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>归档未完成</b> " + esc(err.message)); }
    finally { release("recordArchive", tok); }
  }

  // ── 记录模板受审升级（record_get.template.upgrade_available）──────
  function discardUpgradeDraft() {
    state.upgrade = null; state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null;
    edits.upgrade += 1; cancel("upgradePreview");
  }
  function upgradeEntryHtml(info, tpl) {
    if (!info || !tpl || tpl.upgrade_available !== true || info.read_only || !info.object || info.object.status !== "active" || !tpl.definition) return "";
    var fromVersion = Number(info.record.template_version); var head = Number(tpl.head_version);
    if (!(head > fromVersion)) return "";
    return "<div id=record-upgrade-slot class=records-upgrade-slot><h4>模板升级（受审）</h4><p class=records-row-meta>当前记录绑定模板 v" + esc(fromVersion) + "；同一模板已有启用的 head v" + esc(head) + "。可显式填写新版本字段并提交升级提案，批准前记录仍按 v" + esc(fromVersion) + " 解释。</p><button type=button class=\"btn\" id=\"record-upgrade-start\">升级到模板 v" + esc(head) + "…</button></div>";
  }
  function upgradeTargetFor(info) {
    if (!info || !info.template || info.template.upgrade_available !== true || info.read_only || !info.object || info.object.status !== "active") return null;
    if (!info.record) return null;
    var tpl = templateById(info.record.template_id);
    if (!tpl || !tpl.definition || tpl.status !== "active" || Number(tpl.head_version) !== Number(info.template.head_version)) return null;
    if (!(Number(tpl.head_version) > Number(info.record.template_version))) return null;
    return tpl;
  }
  function openRecordUpgradeForm() {
    var info = state.currentRecord; var tpl = upgradeTargetFor(info);
    if (!tpl) { flash("error", "<b>无法打开升级表单</b> 模板或记录版本信息已变化，请重新打开记录后再试。"); return; }
    if ($("record-upgrade-form")) return;
    discardUpgradeDraft();
    var targetDef = clonePlain(tpl.definition); var oldValues = info.values || {}; var initial = {};
    (targetDef.fields || []).forEach(function (f) { if (Object.prototype.hasOwnProperty.call(oldValues, f.name)) initial[f.name] = clonePlain(oldValues[f.name]); });
    state.upgrade = { info: info, recordId: Number(info.object.id), baseVersion: Number(info.object.version), targetVersion: Number(info.template.head_version), templateId: Number(info.record.template_id), fromVersion: Number(info.record.template_version), targetDefinition: targetDef, initialValues: initial };
    var oldDef = (info.template && info.template.definition) || {}; var targetNames = (targetDef.fields || []).map(function (f) { return f.name; });
    var removed = (oldDef.fields || []).map(function (f) { return f.name; }).filter(function (name) { return targetNames.indexOf(name) < 0; });
    var removedHtml = removed.length ? "<div id=record-upgrade-removed-warning class=\"callout notice records-field-warning\" role=alert><b>注意：新版本移除了旧字段</b> " + esc(removed.join("、")) + "。升级不会把这些旧值带入新版本；旧值不会被删除或改写，仍保留在原记录历史与升级前审计快照中，可回查。</div>" : "";
    var slot = $("record-upgrade-slot"); if (!slot) return;
    slot.innerHTML = "<div id=record-upgrade-form class=records-upgrade-form>" +
      "<h4>升级记录 #" + esc(state.upgrade.recordId) + "：模板 v" + esc(state.upgrade.fromVersion) + " → v" + esc(state.upgrade.targetVersion) + " · " + esc(tpl.definition.name || tpl.name || "") + "</h4>" +
      "<p class=records-row-meta>目标为当前启用模板 head v" + esc(state.upgrade.targetVersion) + "；本次只生成待审提案，批准前正式记录、绑定 v" + esc(state.upgrade.fromVersion) + " 与历史都不会改变。</p>" + removedHtml +
      "<form id=upgrade-editor-form class=records-form autocomplete=off>" +
      "<div class=record-field><label for=upgrade-title>标题（将随升级更新）</label><input id=upgrade-title type=text maxlength=200 value=\"" + esc(info.record.title || "") + "\"></div>" +
      "<div class=record-field><label for=upgrade-summary>摘要（将随升级更新）</label><textarea id=upgrade-summary rows=2 maxlength=2000>" + esc(info.record.summary || "") + "</textarea></div>" +
      "<div id=upgrade-fields>" + recordFieldsHtml(targetDef, initial) + "</div>" +
      "<div class=record-field><label for=upgrade-rationale>升级理由</label><input id=upgrade-rationale type=text maxlength=500 placeholder=\"为什么升级到该模板版本、新增必填值依据\"></div>" +
      "<div class=record-field><label for=upgrade-evidence>证据消息 UID（可选，逗号或换行分隔，最多 8 条）</label><input id=upgrade-evidence type=text placeholder=\"合成测试可留空\"></div>" +
      "<div class=records-actions><button type=button class=\"btn\" id=record-upgrade-preview-btn>预览升级影响</button><button type=button class=\"btn btn-primary\" id=record-upgrade-submit-btn disabled>提交升级提案</button></div>" +
      "<div id=record-upgrade-preview-result class=\"records-preview records-upgrade-preview\" hidden></div></form></div>";
  }
  function currentUpgradePayload() {
    var up = state.upgrade; if (!up) throw new Error("请先打开升级表单。");
    var form = $("upgrade-editor-form"); if (!form) throw new Error("升级表单已关闭，请重新打开。");
    var info = state.currentRecord; if (!info || !info.object || Number(info.object.id) !== Number(up.recordId)) throw new Error("当前记录已变化，请重新打开升级表单。");
    var title = $("upgrade-title"), summary = $("upgrade-summary"), evidence = $("upgrade-evidence");
    if (!title || !summary || !evidence) throw new Error("升级表单不完整，请重新打开。");
    var values = collectValues(form, up.targetDefinition, up.initialValues || {});
    return { record_id: Number(up.recordId), expected_version: Number(up.baseVersion), target_template_version: Number(up.targetVersion), title: title.value, summary: summary.value, values: values, evidence_msg_uids: parseEvidence(evidence.value) };
  }
  function recordUpgradeEdited(contentChanged) {
    if (!state.upgrade) return;
    edits.upgrade += 1;
    if (!contentChanged) return;
    state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null; cancel("upgradePreview");
    var btn = $("record-upgrade-submit-btn"); if (btn) btn.disabled = true;
    var box = $("record-upgrade-preview-result"); if (box) { box.hidden = true; }
  }
  function upgradeValueLabel(status) { return { added: "新增", removed: "移除", changed: "修改", unchanged: "未变" }[status] || status || ""; }
  function upgradePreviewHtml(res) {
    var tpl = res.template || {}; var changes = res.template_changes || {};
    var html = "<b>升级预览通过：模板 v" + esc(tpl.from_version) + " → v" + esc(tpl.to_version) + "，记录版本 v" + esc(res.expected_version) + " → v" + esc(res.to_version) + "</b>";
    html += "<p>批准前正式记录仍保持原绑定；旧模板版本、旧值与升级前审计快照保留可回查。</p>";
    if (res.warnings && res.warnings.length) html += "<div role=alert><b>升级差异与历史保留提示</b><ul>" + res.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul></div>";
    var removed = changes.removed_fields || []; var added = changes.added_fields || []; var altered = changes.changed_fields || [];
    if (removed.length || added.length || altered.length) html += "<p><b>模板字段变化</b>：" + (added.length ? "新增 " + esc(added.join("、")) + "；" : "") + (removed.length ? "移除旧字段 " + esc(removed.join("、")) + "（旧值不会带入新版本，历史仍保留）；" : "") + (altered.length ? "标签/类型/约束变化 " + esc(altered.join("、")) : "") + "</p>";
    var valueChanges = (res.value_changes || []).filter(function (c) { return c.status !== "unchanged"; });
    if (valueChanges.length) html += "<h5>字段值变化</h5><ul>" + valueChanges.map(function (c) { return "<li>" + esc(c.label || c.field) + " <code>" + esc(c.field) + "</code> · " + esc(upgradeValueLabel(c.status)) + "：" + esc(fmt(c.from)) + " → " + esc(fmt(c.to)) + "</li>"; }).join("") + "</ul>";
    var src = res.sources || {}; var provided = Array.isArray(src.provided) ? src.provided : [];
    html += "<p class=muted>随提案提交的来源 " + provided.length + " 条" + (src.restricted_existing ? "；另有 " + Number(src.restricted_existing) + " 条既有来源受限，仅计数不展示原文" : "") + "。服务端校验和已绑定当前版本与内容。</p>";
    html += "<details><summary>查看完整升级预览 JSON</summary><pre class=records-code>" + esc(pretty(res)) + "</pre></details>";
    return html;
  }
  async function recordUpgradePreview() {
    var up = state.upgrade; if (!up) return;
    var gen = scopeGen, editAt = edits.upgrade;
    var payload;
    try { payload = currentUpgradePayload(); } catch (err) { flash("error", "<b>升级预览未开始</b> " + esc(err && err.message || String(err))); return; }
    var key = JSON.stringify(payload);
    var tok = issue("upgradePreview");
    state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null;
    var submitBtn = $("record-upgrade-submit-btn"); if (submitBtn) submitBtn.disabled = true;
    var pbox = $("record-upgrade-preview-result"); if (pbox) pbox.hidden = true;
    var ok = function () { return current("upgradePreview", tok) && gen === scopeGen && state.upgrade === up && edits.upgrade === editAt; };
    try {
      var res = await call("record_upgrade_preview", payload, true, ok);
      if (!ok()) return;
      var b = res && res.binding;
      if (!b || typeof res.preview_checksum !== "string" || !res.preview_checksum || Number(b.record_id) !== payload.record_id || Number(b.from_template_version) !== up.fromVersion || Number(b.to_template_version) !== payload.target_template_version || Number(b.template_id) !== up.templateId || Number(res.expected_version) !== payload.expected_version) { flash("error", "<b>升级预览响应无效</b> 与当前记录或模板版本不一致，请重新打开记录后再试。"); return; }
      if (JSON.stringify(currentUpgradePayload()) !== key) return;
      state.upgradeToken = res.preview_checksum; state.upgradeKey = key; state.upgradePreview = res;
      pbox = $("record-upgrade-preview-result"); if (pbox) { pbox.hidden = false; pbox.innerHTML = upgradePreviewHtml(res); }
      submitBtn = $("record-upgrade-submit-btn"); if (submitBtn) submitBtn.disabled = false;
      clearFlash();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>升级预览未完成</b> " + esc(err.message)); }
  }
  async function recordUpgradeSubmit() {
    var tok = acquire("upgradeSubmit"); if (!tok) return;
    var up = state.upgrade, gen = scopeGen, editAt = edits.upgrade;
    var ok = function () { return holds("upgradeSubmit", tok) && gen === scopeGen && state.upgrade === up && edits.upgrade === editAt && !!state.upgradeToken; };
    try {
      if (!up) throw new Error("请先打开升级表单。");
      var payload = currentUpgradePayload(); var key = JSON.stringify(payload);
      var token = state.upgradeToken;
      if (!token || state.upgradeKey !== key) { flash("error", "<b>尚未预览当前升级内容</b> 请先预览升级影响；提交必须与当前记录版本、目标模板版本、填写值和证据的预览校验和一致。"); return; }
      var rationale = $("upgrade-rationale") ? $("upgrade-rationale").value : "";
      if (!String(rationale || "").trim()) { flash("error", "请填写升级理由。"); return; }
      var submitted = Object.assign({}, payload, { rationale: rationale, preview_checksum: token });
      function active() { return holds("upgradeSubmit", tok) && gen === scopeGen && state.upgrade === up; }
      function unchanged() { return active() && edits.upgrade === editAt && state.upgradeToken === token && JSON.stringify(currentUpgradePayload()) === key; }
      ok = unchanged;
      var res = await call("record_upgrade_submit", submitted, true, ok);
      if (!active()) return;
      var still = ok();
      if (still || state.upgradeToken === token) {
        state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null;
        var sb = $("record-upgrade-submit-btn"); if (sb) sb.disabled = true; var pb = $("record-upgrade-preview-result"); if (pb) pb.hidden = true;
      }
      var created = res && res.created === false; var pid = Number(res && res.proposal_id);
      if (still) {
        flash("success", "<b>已生成升级模板提案</b> #" + pid + (created ? "（幂等命中已有提案）" : "") + "，请到 <a class=text-link href='/inbox/" + pid + "'>收件箱 #" + pid + " 人工审核</a>。批准前原模板绑定、旧值与历史保持不变。");
      } else {
        flash("success", "<b>已生成升级模板提案</b> #" + pid + (created ? "（幂等命中已有提案）" : "") + "（按发送时的记录与填写值提交）；当前编辑内容已变化，所改内容尚未提交。");
      }
      await refreshCatalogQuiet();
    } catch (err) {
      if (ok()) {
        if (err && err.payload) {
          // 服务端拒绝（版本冲突/预览过期等）：保留全部输入，撤销旧校验和，必须重新预览。
          state.upgradeToken = null; state.upgradeKey = null; state.upgradePreview = null;
          var b = $("record-upgrade-submit-btn"); if (b) b.disabled = true; var box = $("record-upgrade-preview-result"); if (box) box.hidden = true;
        } else if (err && err.message) flash("error", "<b>升级未完成</b> " + esc(err.message));
      }
    } finally { release("upgradeSubmit", tok); }
  }

  // ── 字段模板 ─────────────────────────────────────────────────
  function exampleTemplate() {
    return { schema_version: 1, name: "研发交接记录", description: "用于记录发布交接的结构化内容", fields: [
      { name: "owner", label: "负责人", type: "text", required: true, constraints: { min_len: 1, max_len: 50 } },
      { name: "release_at", label: "发布时间", type: "datetime", required: true, constraints: {} },
      { name: "verified", label: "已核对", type: "boolean", required: true, constraints: {} },
      { name: "status", label: "状态", type: "enum", required: true, constraints: { values: ["草案", "已核对", "已发布"] } },
      { name: "handover", label: "关联词条", type: "object_ref", required: false, constraints: { kinds: ["entity"] } },
      { name: "checklist", label: "检查项", type: "list", required: false, constraints: { item_type: "text", max_items: 5, max_len: 40 } }
    ] };
  }
  // ── 模板普通编辑控件（数据驱动，JSON 仅高级入口）──────────────
  var TEMPLATE_FIELD_TYPES = ["text", "number", "boolean", "datetime", "enum", "object_ref", "list"];
  var TEMPLATE_SCALAR_TYPES = ["text", "number", "boolean", "datetime", "enum", "object_ref"];
  var TEMPLATE_OBJECT_KINDS = ["member", "work", "chapter", "entity", "meme", "episode", "record"];
  var TEMPLATE_CONSTRAINT_KEYS = ["min_len", "max_len", "min", "max", "values", "kinds", "item_type", "max_items"];
  function clonePlain(value) { return JSON.parse(JSON.stringify(value)); }
  function loadTemplateDraft(definition, baselineNames) {
    state.templateDraft = definition && typeof definition === "object" && !Array.isArray(definition) ? clonePlain(definition) : null;
    state.templateDraftInvalid = false;
    state.templateBaselineFields = (baselineNames || []).slice();
    renderTemplateBuilder(); updateTemplateRemovalWarning();
  }
  function syncTemplateDraftFromJson(text) {
    if (!$("template-builder")) return;
    var parsed = null;
    try { parsed = JSON.parse(text); } catch (e) { parsed = null; }
    var valid = parsed && typeof parsed === "object" && !Array.isArray(parsed);
    state.templateDraft = valid ? parsed : null; state.templateDraftInvalid = !valid;
    renderTemplateBuilder();
  }
  function templateFieldTypes(current) { var list = TEMPLATE_FIELD_TYPES.slice(); if (current && list.indexOf(current) < 0) list.push(current); return list; }
  function templateObjectKinds(current) { var list = TEMPLATE_OBJECT_KINDS.slice(); (Array.isArray(current) ? current : []).forEach(function (k) { if (list.indexOf(k) < 0) list.push(k); }); return list; }
  function templateScalarConstraintsHtml(type, c) {
    c = c || {};
    if (type === "text") {
      return "<div class=records-constraint-grid><label>最少字数<input type=number min=0 step=1 data-tc=\"min_len\" value=\"" + esc(c.min_len == null ? "" : c.min_len) + "\" placeholder=\"默认 0\"></label><label>最多字数<input type=number min=1 step=1 data-tc=\"max_len\" value=\"" + esc(c.max_len == null ? "" : c.max_len) + "\" placeholder=\"默认 2000\"></label></div>";
    }
    if (type === "number") {
      return "<div class=records-constraint-grid><label>最小值<input type=number step=any data-tc=\"min\" value=\"" + esc(c.min == null ? "" : c.min) + "\" placeholder=\"无下限\"></label><label>最大值<input type=number step=any data-tc=\"max\" value=\"" + esc(c.max == null ? "" : c.max) + "\" placeholder=\"无上限\"></label></div>";
    }
    if (type === "enum") {
      var values = Array.isArray(c.values) ? c.values : [];
      return "<div class=records-constraint-grid><label class=records-constraint-wide>可选值（每行一个）<textarea rows=3 data-tc=\"values\" placeholder=\"每行一个枚举值\">" + esc(values.join("\n")) + "</textarea></label></div>";
    }
    if (type === "object_ref") {
      var chosen = Array.isArray(c.kinds) ? c.kinds : TEMPLATE_OBJECT_KINDS.slice();
      return "<div class=records-constraint-grid><div class=records-constraint-wide><span class=muted>可引用的对象类型</span><div class=records-kind-checks>" + templateObjectKinds(chosen).map(function (k) {
        return "<label><input type=checkbox data-tc-kind value=\"" + esc(k) + "\"" + (chosen.indexOf(k) >= 0 ? " checked" : "") + "> " + esc(k) + "</label>";
      }).join("") + "</div></div></div>";
    }
    return "";
  }
  function templateFieldConstraintsHtml(field) {
    var type = typeof field.type === "string" ? field.type : "text";
    var c = field.constraints && typeof field.constraints === "object" && !Array.isArray(field.constraints) ? field.constraints : {};
    if (type === "list") {
      var it = typeof c.item_type === "string" ? c.item_type : "text";
      var itemTypes = TEMPLATE_SCALAR_TYPES.slice(); if (itemTypes.indexOf(it) < 0) itemTypes.push(it);
      return "<div class=records-constraint-grid><label>列表元素类型<select data-tc=\"item_type\">" + itemTypes.map(function (t) { return "<option value=\"" + esc(t) + "\"" + (t === it ? " selected" : "") + ">" + esc(t) + "</option>"; }).join("") + "</select></label><label>最多项数<input type=number min=1 max=100 step=1 data-tc=\"max_items\" value=\"" + esc(c.max_items == null ? 20 : c.max_items) + "\"></label></div>" + templateScalarConstraintsHtml(it, c);
    }
    return templateScalarConstraintsHtml(type, c);
  }
  function templateFieldHtml(field, index) {
    var f = field && typeof field === "object" && !Array.isArray(field) ? field : {};
    var type = typeof f.type === "string" ? f.type : "text";
    return "<div class=\"records-template-field\" data-template-field data-template-field-index=\"" + index + "\">" +
      "<div class=records-template-field-head><strong>字段 " + (index + 1) + "</strong><span class=records-template-field-controls>" +
      "<button type=button class=\"btn btn-quiet\" data-template-field-move=\"up\" aria-label=\"上移字段\">↑</button><button type=button class=\"btn btn-quiet\" data-template-field-move=\"down\" aria-label=\"下移字段\">↓</button><button type=button class=\"btn btn-quiet\" data-template-field-remove>删除字段</button></span></div>" +
      "<div class=records-form-grid><label>字段名（小写字母、数字、下划线）</label><input type=text data-tf-prop=\"name\" maxlength=40 value=\"" + esc(f.name == null ? "" : f.name) + "\">" +
      "<label>显示标签</label><input type=text data-tf-prop=\"label\" maxlength=80 value=\"" + esc(f.label == null ? "" : f.label) + "\">" +
      "<label>数据类型</label><select data-tf-prop=\"type\">" + templateFieldTypes(type).map(function (t) { return "<option value=\"" + esc(t) + "\"" + (t === type ? " selected" : "") + ">" + esc(t) + "</option>"; }).join("") + "</select>" +
      "<label class=records-check-inline><input type=checkbox data-tf-prop=\"required\"" + (f.required === true ? " checked" : "") + "> 必填</label></div>" +
      templateFieldConstraintsHtml(f) +
      "</div>";
  }
  function renderTemplateBuilder() {
    var root = $("template-builder"), fieldsBox = $("template-builder-fields");
    if (!root || !fieldsBox) return;
    var raw = state.templateDraft;
    var nameInput = $("template-name-input"), descInput = $("template-description-input"), note = $("template-builder-note");
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      if (nameInput) nameInput.value = ""; if (descInput) descInput.value = "";
      fieldsBox.innerHTML = state.templateDraftInvalid ? "<p class=notice>高级 JSON 当前不是有效对象；普通控件已暂停，修正 JSON 后会自动恢复。</p>" : "<p class=muted>选择已有模板或“新建模板”后，可在这里用普通控件编辑字段；高级 JSON 仍然保留。</p>";
      if (note) note.textContent = "";
      updateTemplateRemovalWarning();
      return;
    }
    if (nameInput) nameInput.value = raw.name == null ? "" : String(raw.name);
    if (descInput) descInput.value = raw.description == null ? "" : String(raw.description);
    var fields = Array.isArray(raw.fields) ? raw.fields : [];
    fieldsBox.innerHTML = fields.map(function (f, i) { return templateFieldHtml(f, i); }).join("") || "<p class=muted>还没有字段，请点击“添加字段”。</p>";
    if (note) note.textContent = fields.length ? "" : "模板至少需要一个字段才能预览发布。";
    updateTemplateRemovalWarning();
  }
  function updateTemplateRemovalWarning() {
    var box = $("template-field-warning"); if (!box) return;
    var raw = state.templateDraft;
    if (!raw || typeof raw !== "object") { box.hidden = true; box.textContent = ""; return; }
    var current = (Array.isArray(raw.fields) ? raw.fields : []).map(function (f) { return f && f.name; }).filter(function (n) { return typeof n === "string" && n; });
    var removed = (state.templateBaselineFields || []).filter(function (name) { return current.indexOf(name) < 0; });
    if (!removed.length) { box.hidden = true; box.textContent = ""; return; }
    box.hidden = false;
    box.textContent = "注意：此版本将移除旧字段：" + removed.join("、") + "。旧记录不会被删改，仍绑定原模板版本并保留这些历史值；升级旧记录时需另行预览确认，旧值仍保留在历史审计快照中。";
  }
  function templateBuilderEdited(rerender) {
    if (!state.templateDraft) return;
    $("template-definition").value = pretty(state.templateDraft);
    edits.template += 1; clearTemplatePreview();
    var box = $("template-preview-result"); if (box) box.hidden = true;
    updateTemplateRemovalWarning();
    if (rerender) renderTemplateBuilder();
  }
  function templateFieldCard(target) { return target && target.closest ? target.closest("[data-template-field]") : null; }
  function templateFieldIndex(card) { return card ? Number(card.getAttribute("data-template-field-index")) : -1; }
  function applyTemplateConstraintEdit(field, target, card) {
    if (!field.constraints || typeof field.constraints !== "object" || Array.isArray(field.constraints)) field.constraints = {};
    var c = field.constraints, tc = target.getAttribute("data-tc");
    if (target.hasAttribute("data-tc-kind")) {
      var checkedKinds = Array.prototype.slice.call(card.querySelectorAll("[data-tc-kind]:checked")).map(function (el) { return el.value; });
      var previousKinds = Array.isArray(c.kinds) ? c.kinds.slice() : TEMPLATE_OBJECT_KINDS.slice(); var orderedKinds = [];
      previousKinds.forEach(function (k) { if (checkedKinds.indexOf(k) >= 0 && orderedKinds.indexOf(k) < 0) orderedKinds.push(k); });
      checkedKinds.forEach(function (k) { if (orderedKinds.indexOf(k) < 0) orderedKinds.push(k); });
      c.kinds = orderedKinds;
      return;
    }
    if (tc === "values") { c.values = String(target.value || "").split(/\r?\n/).map(function (s) { return s.trim(); }).filter(Boolean); return; }
    if (tc === "item_type") {
      ["min_len", "max_len", "min", "max", "values", "kinds"].forEach(function (k) { delete c[k]; });
      c.item_type = target.value;
      return;
    }
    if (["min_len", "max_len", "min", "max", "max_items"].indexOf(tc) >= 0) {
      var rawValue = String(target.value == null ? "" : target.value).trim();
      if (rawValue === "") delete c[tc];
      else { var num = Number(rawValue); if (isFinite(num)) c[tc] = num; }
    }
  }
  function handleTemplateBuilderEdit(target) {
    var raw = state.templateDraft; if (!raw || typeof raw !== "object") return;
    if (target.id === "template-name-input") { raw.name = target.value; templateBuilderEdited(false); return; }
    if (target.id === "template-description-input") { raw.description = target.value; templateBuilderEdited(false); return; }
    var card = templateFieldCard(target); if (!card) return;
    var index = templateFieldIndex(card); if (!(index >= 0) || !Array.isArray(raw.fields) || !raw.fields[index]) return;
    var field = raw.fields[index];
    var prop = target.getAttribute("data-tf-prop");
    if (prop === "name" || prop === "label") { field[prop] = target.value; templateBuilderEdited(false); return; }
    if (prop === "required") { field.required = !!target.checked; templateBuilderEdited(false); return; }
    if (prop === "type") {
      field.type = target.value;
      var old = field.constraints && typeof field.constraints === "object" && !Array.isArray(field.constraints) ? field.constraints : {}; var kept = {};
      Object.keys(old).forEach(function (k) { if (TEMPLATE_CONSTRAINT_KEYS.indexOf(k) < 0) kept[k] = old[k]; });
      field.constraints = kept;
      templateBuilderEdited(true); return;
    }
    if (target.hasAttribute("data-tc") || target.hasAttribute("data-tc-kind")) {
      applyTemplateConstraintEdit(field, target, card);
      var rerender = target.getAttribute("data-tc") === "item_type";
      templateBuilderEdited(rerender); return;
    }
  }
  function addTemplateField() {
    var raw = state.templateDraft; if (!raw || typeof raw !== "object") return;
    if (!Array.isArray(raw.fields)) raw.fields = [];
    var used = {}; raw.fields.forEach(function (f) { if (f && typeof f.name === "string") used[f.name] = true; });
    var n = 1; while (used["field_" + n]) n += 1;
    raw.fields.push({ name: "field_" + n, label: "新字段 " + n, type: "text", required: false, constraints: {} });
    templateBuilderEdited(true);
  }
  function removeTemplateField(index) {
    var raw = state.templateDraft; if (!raw || !Array.isArray(raw.fields) || !(index >= 0) || index >= raw.fields.length) return;
    raw.fields.splice(index, 1); templateBuilderEdited(true);
  }
  function moveOrRemoveTplField(target, action) { var card = templateFieldCard(target); if (!card) return; var index = templateFieldIndex(card); if (action === "remove") removeTemplateField(index); else moveTemplateField(index, action === "up" ? -1 : 1); }
  function moveTemplateField(index, delta) {
    var raw = state.templateDraft; if (!raw || !Array.isArray(raw.fields)) return; var to = index + delta; if (to < 0 || to >= raw.fields.length) return;
    var tmp = raw.fields[index]; raw.fields[index] = raw.fields[to]; raw.fields[to] = tmp; templateBuilderEdited(true);
  }

  function renderTemplatesList() {
    var box = $("template-list");
    if (!box) return;
    var templates = ((state.catalog || {}).templates || []);
    if (!((state.catalog || {}).schema_ready)) { box.innerHTML = "<p class=notice>世界库尚未升级到 v8。</p>"; return; }
    if (!templates.length) { box.innerHTML = "<div class=records-empty><p>还没有字段模板。</p><p class=muted>模板属于当前账号和群：定义字段后发布 v1，再由管理员在收件箱批准。</p></div>"; return; }
    box.innerHTML = templates.map(function (t) {
      var active = Number(t.template_id) === Number(state.templateId);
      var usage = t.usage || {};
      var total = Object.keys(usage).reduce(function (n, k) { return n + Number(usage[k]); }, 0);
      return "<button type=button class='records-row" + (active ? " is-selected" : "") + "' data-template-id=" + Number(t.template_id) + " aria-pressed=" + (active ? "true" : "false") + ">" +
        "<span class=records-row-head><strong>#" + Number(t.template_id) + " · " + esc(t.definition ? t.definition.name : "（定义损坏）") + "</strong><span class='records-badge " + (t.status === "active" ? "is-active" : "is-archived") + "'>" + (t.status === "active" ? "启用中" : "已停用") + "</span></span>" +
        "<span class=records-row-meta>head v" + Number(t.head_version) + " · 绑定记录 " + total + " 条" + ((t.definition && t.definition.description) ? " · " + esc(t.definition.description) : "") + "</span></button>";
    }).join("");
  }
  function clearTemplatePreview() {
    state.templateToken = null; state.templatePreviewText = null;
    cancel("templatePreview");
    var btn = $("template-submit"); if (btn) btn.disabled = true;
  }
  function selectTemplate(id) {
    var t = templateById(id);
    if (!t) return;
    edits.template += 1;
    forget("templatePreview"); forget("templateRetire"); forget("templateRestore"); clearTemplatePreview();
    state.templateId = t.template_id; state.templateHead = Number(t.head_version);
    $("template-editor-title").textContent = "编辑字段模板 #" + t.template_id + " · head v" + t.head_version;
    $("template-meta").textContent = "状态 " + (t.status === "active" ? "启用中" : "已停用") + "；当前版本只读，编辑并发布只会新建 v" + (Number(t.head_version) + 1) + "，旧记录不动。";
    $("template-definition").value = t.definition ? pretty(t.definition) : "";
    loadTemplateDraft(t.definition || null, ((t.definition || {}).fields || []).map(function (f) { return f && f.name; }).filter(Boolean));
    $("template-preview-result").hidden = true;
    $("template-submit").disabled = true; $("template-retire").hidden = t.status !== "active"; $("template-history-btn").hidden = false;
    renderTemplatesList(); loadTemplateHistory(t.template_id);
  }
  function newTemplate() {
    edits.template += 1;
    forget("templatePreview"); forget("templateRetire"); forget("templateRestore"); clearTemplatePreview();
    state.templateId = null; state.templateHead = 0;
    $("template-editor-title").textContent = "新建字段模板";
    $("template-meta").textContent = "尚未发布；提交后生成待审提案，管理员批准后才会得到稳定 template_id 与 v1。";
    var example = exampleTemplate();
    $("template-definition").value = pretty(example);
    loadTemplateDraft(example, []);
    $("template-preview-result").hidden = true; $("template-submit").disabled = true;
    $("template-retire").hidden = true; $("template-history-btn").hidden = true;
    $("template-history").innerHTML = "<p class=muted>新模板还没有历史版本。</p>";
    renderTemplatesList();
  }
  async function previewTemplate() {
    var text = $("template-definition").value;
    var def;
    try { def = JSON.parse(text); } catch (e) { flash("error", "<b>预览未通过</b> " + esc("模板定义不是有效 JSON：" + e.message)); return; }
    var tok = issue("templatePreview"), gen = scopeGen, editAt = edits.template, tid = state.templateId, head = state.templateHead;
    // 重新预览期间不沿用上一次的 token，避免新请求未返回时提交旧预览。
    state.templateToken = null; state.templatePreviewText = null; $("template-submit").disabled = true; $("template-preview-result").hidden = true;
    var body = { definition: def, expected_head: head };
    if (tid != null) body.template_id = tid;
    function ok() { return current("templatePreview", tok) && gen === scopeGen && edits.template === editAt && state.templateId === tid && state.templateHead === head && $("template-definition").value === text; }
    try {
      var res = await call("template_preview", body, true, ok);
      if (!ok()) return;
      state.templateToken = res.preview_token; state.templatePreviewText = text;
      var box = $("template-preview-result"); box.hidden = false;
      box.innerHTML = "<b>预览通过 · 待发布 v" + (head + 1) + "</b><p>模板：" + esc(res.definition.name) + " · 变动 " + res.changes.length + " 项 · 现有记录 " + res.impact.records_total + " 条保持原绑定版本（自动迁移 " + res.impact.auto_migrated_records + " 条）。</p>" +
        (res.warnings && res.warnings.length ? "<ul>" + res.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>" : "") +
        "<details><summary>查看完整预览</summary><pre class=records-code>" + esc(pretty(res)) + "</pre></details>";
      $("template-submit").disabled = false; clearFlash();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>预览未通过</b> " + esc(err.message)); }
  }
  async function submitTemplate() {
    var tok = acquire("templateSubmit"); if (!tok) return;
    var gen = scopeGen, editAt = edits.template;
    var ok = function () { return holds("templateSubmit", tok) && gen === scopeGen && edits.template === editAt; };
    try {
      var text = $("template-definition").value;
      if (!state.templateToken || state.templatePreviewText !== text) { flash("error", "模板定义或版本已变化，请先点“预览发布影响”，核对后再提交。"); return; }
      var def;
      try { def = JSON.parse(text); } catch (e) { flash("error", "<b>提交未完成</b> " + esc("模板定义不是有效 JSON：" + e.message)); return; }
      var tid = state.templateId, head = state.templateHead, token = state.templateToken;
      var body = { definition: def, expected_head: head, preview_token: token, rationale: $("template-rationale").value };
      if (tid != null) body.template_id = tid;
      function active() { return holds("templateSubmit", tok) && gen === scopeGen; }
      ok = function () { return active() && edits.template === editAt && state.templateId === tid && state.templateHead === head && state.templateToken === token && $("template-definition").value === text; };
      var res = await call("template_submit", body, true, ok);
      if (!active()) return;
      var resTid = res.preview && res.preview.template_id;
      var still = ok();
      var sent = "<b>已生成模板提案</b> #" + res.proposal_id + (res.created === false ? "（幂等命中已有提案）" : "") + "，请到 <a class=text-link href='/inbox/" + res.proposal_id + "'>收件箱 #" + res.proposal_id + " 人工审核</a>。";
      if (still) { flash("success", sent); resetTemplatePreview(); }
      else {
        // 写已按发送时快照成功；不得清掉用户后来已经通过的新预览，也不得把编辑稿退回到旧稿。
        if (state.templateToken === token) resetTemplatePreview();
        flash("success", "<b>已生成模板提案</b> #" + res.proposal_id + "（按发送时的模板稿提交）；当前编辑内容已变化，所改内容尚未提交。");
      }
      await refreshCatalogQuiet();
      if (!active() || !still || edits.template !== editAt || state.templateId !== tid || state.templateHead !== head) return;
      if (resTid != null) { state.templateHead = res.preview.expected_head || state.templateHead; }
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>提交未完成</b> " + esc(err.message)); }
    finally { release("templateSubmit", tok); }
  }
  function resetTemplatePreview() { clearTemplatePreview(); var box = $("template-preview-result"); if (box) box.hidden = true; }
  async function retireTemplate() {
    var tok = acquire("templateRetire"); if (!tok) return;
    var gen = scopeGen, editAt = edits.template;
    var ok = function () { return holds("templateRetire", tok) && gen === scopeGen && edits.template === editAt; };
    try {
      if (state.templateId == null) return;
      if (!window.confirm("提交停用字段模板 #" + state.templateId + " 的提案？停用只阻止新建记录，历史记录不删除。")) return;
      var tid = state.templateId, head = state.templateHead;
      var body = { template_id: tid, expected_head: head, reason: $("template-rationale").value };
      function active() { return holds("templateRetire", tok) && gen === scopeGen; }
      ok = function () { return active() && edits.template === editAt && state.templateId === tid && state.templateHead === head; };
      var pre = await call("template_retire_preview", body, true, ok);
      if (!ok()) return;
      var res = await call("template_retire_submit", Object.assign({}, body, { expected_head: pre.expected_head, preview_token: pre.preview_token, rationale: body.reason }), true, ok);
      if (!active()) return;
      var still = ok();
      if (still) flash("success", "<b>已生成停用模板提案</b> #" + res.proposal_id + "，请到 <a class=text-link href='/inbox/" + res.proposal_id + "'>收件箱 #" + res.proposal_id + " 人工审核</a>。");
      else flash("success", "<b>已生成停用模板提案</b> #" + res.proposal_id + "（按发送时的模板与理由提交）；当前编辑内容已变化，所改内容尚未提交。");
      await refreshCatalogQuiet();
      if (!active() || !still || edits.template !== editAt || state.templateId !== tid) return;
      resetTemplatePreview();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>停用未完成</b> " + esc(err.message)); }
    finally { release("templateRetire", tok); }
  }
  async function loadTemplateHistory(id) {
    var wanted = Number(id), tok = issue("templateHistory"), gen = scopeGen, editAt = edits.template;
    // 同一模板被重选也会推进编辑/选择代次，旧请求不能因 tid 仍相同而重新占位。
    function ok() { return current("templateHistory", tok) && gen === scopeGen && edits.template === editAt && state.templateId != null && Number(state.templateId) === wanted; }
    try {
      var res = await call("template_history", { template_id: wanted }, true, ok);
      if (!ok()) return;
      var box = $("template-history");
      var head = Number(res.template.head_version);
      box.innerHTML = (res.history || []).map(function (h) {
        var canRestore = Number(h.version) !== head && h.definition;
        return "<div class=records-history-row><b>v" + Number(h.version) + "</b> · " + esc(h.action) + " · " + (h.status === "active" ? "启用" : "已停用") + " · " + esc(h.actor || "") + " · " + esc(h.created_at) +
          "<div class=muted>" + esc((h.definition && h.definition.name) || "定义损坏") + (h.reason ? " · " + esc(h.reason) : "") + "</div>" +
          (canRestore ? "<button type=button class='btn btn-quiet' data-restore-template='" + Number(id) + "' data-source-version='" + Number(h.version) + "'>回退到此版本（发布新版本）</button>" : "") + "</div>";
      }).join("") || "<p class=muted>没有历史版本。</p>";
    } catch (err) { /* call 已按当前范围/选中模板守卫提示 */ }
  }
  async function restoreTemplate(id, sourceVersion) {
    var tok = acquire("templateRestore"); if (!tok) return;
    var gen = scopeGen, editAt = edits.template;
    var ok = function () { return holds("templateRestore", tok) && gen === scopeGen && edits.template === editAt; };
    try {
      var tid = Number(id), src = Number(sourceVersion);
      if (state.templateId == null || Number(state.templateId) !== tid) return;
      if (!window.confirm("回退模板 #" + tid + " 到历史 v" + src + "？会新建一个正式版本，旧记录不受影响。")) return;
      var head = state.templateHead;
      var body = { template_id: tid, source_version: src, expected_head: head };
      function active() { return holds("templateRestore", tok) && gen === scopeGen; }
      ok = function () { return active() && edits.template === editAt && state.templateId != null && Number(state.templateId) === tid && state.templateHead === head; };
      var pre = await call("template_restore_preview", body, true, ok);
      if (!ok()) return;
      var res = await call("template_restore_submit", Object.assign({}, body, { preview_token: pre.preview_token, rationale: $("template-rationale").value || ("管理员回退到历史版本 v" + src) }), true, ok);
      if (!active()) return;
      var still = ok();
      if (still) flash("success", "<b>已生成模板回退提案</b> #" + res.proposal_id + "，请到 <a class=text-link href='/inbox/" + res.proposal_id + "'>收件箱 #" + res.proposal_id + " 人工审核</a>。");
      else flash("success", "<b>已生成模板回退提案</b> #" + res.proposal_id + "（按发送时的请求提交）；当前编辑内容已变化，所改内容尚未提交。");
      await refreshCatalogQuiet();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>回退未完成</b> " + esc(err.message)); }
    finally { release("templateRestore", tok); }
  }

  // ── 分类合并 / 拆分 ──────────────────────────────────────────
  function clearMergePreview() {
    state.mergeToken = null; state.mergePreviewText = null; state.mergeBinding = null; cancel("mergePreview");
    var b = $("merge-submit"); if (b) b.disabled = true;
    var box = $("merge-result"); if (box) { box.hidden = true; box.innerHTML = ""; }
  }
  function clearSplitPreview() {
    state.splitToken = null; state.splitPreviewSource = null; state.splitPreviewNew = null; state.splitBinding = null; cancel("splitPreview");
    var b = $("split-submit"); if (b) b.disabled = true;
    var box = $("split-result"); if (box) { box.hidden = true; box.innerHTML = ""; }
  }
  function optionLabel(c, kind) {
    var def = c && c.definition;
    return "#" + Number(c && c.class_id) + " · " + esc(def ? def.name : "定义损坏") + " · v" + esc(c && c.head_version != null ? c.head_version : "?") + (kind || "");
  }
  // ── 分类定义普通编辑控件（合并目标 / 拆分源 / 拆分新类）────────
  var CLASS_MATCH_KINDS = ["member", "work", "chapter", "entity", "meme", "episode", "record"];
  var CLASS_MATCH_LINES = ["domains", "categories", "any", "all", "none"];
  function linesValue(value) { return Array.isArray(value) ? value.map(function (x) { return x == null ? "" : String(x); }).join("\n") : ""; }
  function readLines(value) { return String(value == null ? "" : value).split(/\r?\n/).map(function (s) { return s.trim(); }).filter(Boolean); }
  function classExamplesEditable(raw, key) {
    var arr = Array.isArray(raw[key]) ? raw[key] : [];
    return arr.every(function (item) { return typeof item === "string" || (item && typeof item === "object" && !Array.isArray(item) && (item.kind === "question" || Object.prototype.hasOwnProperty.call(item, "question"))); });
  }
  function classExamplesText(raw, key) {
    var arr = Array.isArray(raw[key]) ? raw[key] : [];
    return arr.map(function (item) { if (typeof item === "string") return item; if (item && typeof item === "object" && item.kind !== "object_ref") return item.text != null ? String(item.text) : (item.question != null ? String(item.question) : ""); return ""; }).filter(Boolean).join("\n");
  }
  function classExamplesControl(raw, key, label, prefix) {
    var arr = Array.isArray(raw[key]) ? raw[key] : [];
    var controlId = prefix + "-" + key; var aria = label + "（每行一个，含对象引用示例时只读保留）";
    if (!classExamplesEditable(raw, key)) {
      return "<div class=records-constraint-wide><label for=\"" + controlId + "\">" + esc(label) + "（含对象引用固定项，只读保留）</label><textarea id=\"" + controlId + "\" aria-label=\"" + esc(aria) + "\" disabled data-class-prop=\"" + key + "\" rows=2>" + esc(classExamplesText(raw, key)) + "</textarea><p class=records-readonly-json>已原样保留 " + arr.length + " 项对象引用固定示例，不会因编辑其他控件而丢失；如需修改请用高级 JSON。</p></div>";
    }
    return "<div class=records-constraint-wide><label for=\"" + controlId + "\">" + esc(label) + "（每行一个）</label><textarea id=\"" + controlId + "\" aria-label=\"" + esc(aria) + "\" data-class-prop=\"" + key + "\" rows=2>" + esc(classExamplesText(raw, key)) + "</textarea></div>";
  }
  var CLASS_KIND_LABELS = { member: "成员", work: "作品", chapter: "章节", entity: "实体", meme: "梗", episode: "话题", record: "通用记录" };
  var CLASS_MATCH_LABELS = { domains: "限定领域", categories: "限定分类", any: "任一关键词命中", all: "全部关键词命中", none: "排除关键词" };
  function classKindLabel(kind) { return CLASS_KIND_LABELS[kind] || kind; }
  function referenceOptions() {
    var list = (state.catalog || {}).reference_options; if (!Array.isArray(list)) return [];
    return list.filter(function (o) { return o && typeof o === "object" && o.id != null && isFinite(Number(o.id)); });
  }
  function referenceOptionById(id) {
    var wanted = Number(id); if (!isFinite(wanted)) return null;
    var list = referenceOptions(); for (var i = 0; i < list.length; i += 1) { if (Number(list[i].id) === wanted) return list[i]; }
    return null;
  }
  function referenceOptionDisplay(o) {
    return (o.kind_label || classKindLabel(o.kind)) + " · " + (o.label == null ? "（无标题）" : String(o.label)) + "（v" + (o.version == null ? "?" : o.version) + "）";
  }
  function classRefRowsHtml(match, key, prefix) {
    if (key === "include") {
      var refs = Array.isArray(match.include_refs) ? match.include_refs : [];
      if (!refs.length) return "<li class=muted>还没有直接纳入的固定对象；请按类型和名称选择后添加。</li>";
      return refs.map(function (item, i) {
        var isRef = item && typeof item === "object" && !Array.isArray(item);
        var oid = isRef && item.object_id != null && isFinite(Number(item.object_id)) ? Number(item.object_id) : NaN;
        var version = isRef && item.version != null ? item.version : null;
        var opt = referenceOptionById(oid);
        var text, extra = "", nameForAria = "原引用（当前不可见）";
        if (opt) {
          nameForAria = (opt.kind_label || classKindLabel(opt.kind)) + " " + opt.label;
          text = esc(opt.kind_label || classKindLabel(opt.kind)) + " · " + esc(opt.label) + " · 固定 v" + esc(version == null ? "?" : version);
          if (version == null || Number(opt.version) !== Number(version)) extra = " <span class=records-ref-note role=status>当前可见版本 v" + esc(opt.version) + "；保留原绑定，未自动更换版本</span>";
        } else {
          text = "原引用（当前不可见） · 固定 v" + esc(version == null ? "?" : version) + " · 保留原值，未更换版本";
        }
        return "<li class=records-ref-item data-class-ref-item=\"include\" data-ref-index=\"" + i + "\"><span>" + text + "</span>" + extra + "<button type=button class=\"btn btn-quiet\" data-class-ref-remove=\"include\" data-ref-index=\"" + i + "\" aria-label=\"移除直接纳入对象：" + esc(nameForAria) + "\">移除</button></li>";
      }).join("");
    }
    var ids = Array.isArray(match.exclude_ids) ? match.exclude_ids : [];
    if (!ids.length) return "<li class=muted>还没有直接排除的对象；请按类型和名称选择后添加。</li>";
    return ids.map(function (value, i) {
      var id = Number(value); var opt = isFinite(id) ? referenceOptionById(id) : null;
      var text = opt ? esc(opt.kind_label || classKindLabel(opt.kind)) + " · " + esc(opt.label) : "原排除项（当前不可见） · 已保留原值";
      var ariaName = opt ? (opt.kind_label || classKindLabel(opt.kind)) + " " + opt.label : "原排除项（当前不可见）";
      return "<li class=records-ref-item data-class-ref-item=\"exclude\" data-ref-index=\"" + i + "\"><span>" + text + "</span><button type=button class=\"btn btn-quiet\" data-class-ref-remove=\"exclude\" data-ref-index=\"" + i + "\" aria-label=\"移除直接排除对象：" + esc(ariaName) + "\">移除</button></li>";
    }).join("");
  }
  function classRefPickerHtml(raw, match, key, prefix, title, addLabel) {
    var options = referenceOptions(); var kinds = []; var counts = {};
    options.forEach(function (o) { var kind = String(o.kind || ""); if (!Object.prototype.hasOwnProperty.call(counts, kind)) { counts[kind] = 0; kinds.push(kind); } counts[kind] += 1; });
    var kindId = prefix + "-ref-" + key + "-kind", selectId = prefix + "-ref-" + key + "-select";
    var kindHtml = "<option value=\"\">全部类型</option>" + kinds.map(function (kind) {
      return "<option value=\"" + esc(kind) + "\">" + esc(classKindLabel(kind)) + "（" + counts[kind] + "）</option>";
    }).join("");
    var placeholder = key === "include" ? "请选择要纳入的对象" : "请选择要排除的对象";
    var optionHtml = "<option value=\"\">" + placeholder + "</option>" + options.map(function (o) {
      return "<option value=\"" + Number(o.id) + "\">" + esc(referenceOptionDisplay(o)) + "</option>";
    }).join("");
    var actionWord = key === "include" ? "添加为直接纳入" : "添加为直接排除";
    return "<fieldset class=records-ref-fieldset data-class-ref-picker=\"" + key + "\"><legend>" + esc(title) + "</legend>" +
      "<div class=records-form-grid>" +
      "<label for=\"" + kindId + "\">" + esc(title) + "：按类型筛选</label><select id=\"" + kindId + "\" aria-label=\"" + esc(title + "：按对象类型筛选") + "\" data-ref-kind=\"" + key + "\">" + kindHtml + "</select>" +
      "<label for=\"" + selectId + "\">按名称选择</label><select id=\"" + selectId + "\" aria-label=\"" + esc(title + "：按名称选择对象") + "\" data-ref-select=\"" + key + "\">" + optionHtml + "</select>" +
      "<span></span><button type=button class=\"btn\" data-ref-add=\"" + key + "\" aria-label=\"" + esc(actionWord) + "\">" + esc(addLabel) + "</button>" +
      "</div><ul class=records-ref-list aria-label=\"" + esc(title) + "清单\">" + classRefRowsHtml(match, key, prefix) + "</ul></fieldset>";
  }
  function classBuilderHtml(raw, prefix) {
    raw = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}; prefix = prefix || "class";
    var match = raw.match && typeof raw.match === "object" && !Array.isArray(raw.match) ? raw.match : {};
    var kinds = Array.isArray(match.kinds) ? match.kinds : [];
    var kindList = CLASS_MATCH_KINDS.slice(); kinds.forEach(function (k) { if (kindList.indexOf(k) < 0) kindList.push(k); });
    function fid(name) { return prefix + "-" + name; }
    var html = "<div class=records-form-grid>" +
      "<label for=\"" + fid("name") + "\">分类名称</label><input id=\"" + fid("name") + "\" aria-label=\"分类名称\" type=text data-class-prop=\"name\" maxlength=48 value=\"" + esc(raw.name == null ? "" : raw.name) + "\">" +
      "<label for=\"" + fid("definition") + "\">用途说明</label><textarea id=\"" + fid("definition") + "\" aria-label=\"分类用途说明\" data-class-prop=\"definition\" rows=2 maxlength=500>" + esc(raw.definition == null ? "" : raw.definition) + "</textarea>" +
      "<label for=\"" + fid("aliases") + "\">分类别称（每行一个）</label><textarea id=\"" + fid("aliases") + "\" aria-label=\"分类别称（每行一个）\" data-class-prop=\"aliases\" rows=2>" + esc(linesValue(raw.aliases)) + "</textarea>" +
      "<label for=\"" + fid("include_when") + "\">纳入边界</label><textarea id=\"" + fid("include_when") + "\" aria-label=\"纳入边界\" data-class-prop=\"include_when\" rows=2>" + esc(raw.include_when == null ? "" : raw.include_when) + "</textarea>" +
      "<label for=\"" + fid("exclude_when") + "\">排除边界</label><textarea id=\"" + fid("exclude_when") + "\" aria-label=\"排除边界\" data-class-prop=\"exclude_when\" rows=2>" + esc(raw.exclude_when == null ? "" : raw.exclude_when) + "</textarea>" +
      "<label for=\"" + fid("retrieval_terms") + "\">补查词（每行一个）</label><textarea id=\"" + fid("retrieval_terms") + "\" aria-label=\"补查词（每行一个）\" data-class-prop=\"retrieval_terms\" rows=2>" + esc(linesValue(raw.retrieval_terms)) + "</textarea>" +
      "</div><div class=records-constraint-grid>" + classExamplesControl(raw, "positive_examples", "正例问句", prefix) + classExamplesControl(raw, "negative_examples", "反例问句", prefix) + "</div>" +
      "<div class=records-constraint-wide><strong id=\"" + fid("match-kinds-title") + "\">可匹配的对象类型</strong><div class=records-kind-checks role=group aria-labelledby=\"" + fid("match-kinds-title") + "\"><span class=muted>可匹配的对象类型：</span>" + kindList.map(function (k) {
        var cid = fid("kind-" + k); var cn = classKindLabel(k);
        return "<label for=\"" + esc(cid) + "\"><input id=\"" + esc(cid) + "\" aria-label=\"可匹配的对象类型：" + esc(cn) + "\" type=checkbox data-class-kind value=\"" + esc(k) + "\"" + (kinds.indexOf(k) >= 0 ? " checked" : "") + "> " + esc(cn) + "</label>";
      }).join("") + "</div></div>" +
      "<div class=records-constraint-grid>" + CLASS_MATCH_LINES.map(function (key) {
        var mid = fid("match-" + key); var cnLabel = CLASS_MATCH_LABELS[key] || key;
        return "<div class=records-constraint-wide><label for=\"" + mid + "\">" + esc(cnLabel) + "（每行一个关键词）</label><textarea id=\"" + mid + "\" aria-label=\"" + esc(cnLabel) + "（每行一个关键词）\" data-class-match=\"" + key + "\" rows=2>" + esc(linesValue(match[key])) + "</textarea></div>";
      }).join("") + "</div>" +
      classRefPickerHtml(raw, match, "include", prefix, "直接纳入的对象（固定版本）", "添加到直接纳入") +
      classRefPickerHtml(raw, match, "exclude", prefix, "直接排除的对象", "添加到直接排除") +
      "<details class=\"records-advanced records-inline-advanced\"><summary>高级兼容：按编号直接编辑排除对象</summary><label for=\"" + fid("exclude-raw") + "\">直接排除对象编号（逗号分隔；普通操作请用上方按类型和名称选择）</label><input id=\"" + fid("exclude-raw") + "\" aria-label=\"高级兼容：直接排除对象编号（逗号分隔）\" type=text data-class-match=\"exclude_ids\" value=\"" + esc(Array.isArray(match.exclude_ids) ? match.exclude_ids.join(", ") : "") + "\"></details>";
    return html;
  }

  function renderMergeBuilder() {
    var root = $("merge-builder"); if (!root) return;
    if (state.mergeDraft === undefined) { root.innerHTML = "<p class=notice>高级合并定义 JSON 当前无效；普通控件已暂停，修正 JSON 后会自动恢复。</p>"; return; }
    root.innerHTML = classBuilderHtml(state.mergeDraft, "merge-controls");
  }
  function renderSplitSourceBuilder() {
    var root = $("split-source-builder"); if (!root) return;
    if (state.splitSourceDraft === undefined) { root.innerHTML = "<p class=notice>高级拆分源定义 JSON 当前无效；普通控件已暂停，修正 JSON 后会自动恢复。</p>"; return; }
    root.innerHTML = classBuilderHtml(state.splitSourceDraft, "split-source-controls");
  }
  function renderSplitNewBuilders() {
    var box = $("split-new-builders"); if (!box) return;
    if (state.splitNewDrafts === undefined) { box.innerHTML = "<p class=notice>高级新分类数组 JSON 当前无效；普通控件已暂停，修正 JSON 后会自动恢复。</p>"; return; }
    var arr = Array.isArray(state.splitNewDrafts) ? state.splitNewDrafts : [];
    box.innerHTML = arr.map(function (raw, i) {
      return "<section class=\"records-class-draft\" data-split-new-index=\"" + i + "\"><div class=records-class-draft-head><strong>新分类 " + (i + 1) + "</strong><button type=button class=\"btn btn-quiet\" data-split-class-remove" + (arr.length <= 1 ? " disabled" : "") + ">删除此新分类</button></div><div data-class-builder=\"split-new\" data-class-index=\"" + i + "\">" + classBuilderHtml(raw, "split-new-controls-" + i) + "</div></section>";
    }).join("") || "<p class=muted>还没有新分类；请点击“新增拆分分类”。</p>";
  }
  function renderSplitBuilders() { renderSplitSourceBuilder(); renderSplitNewBuilders(); }
  function classDraftForRoot(root) {
    var kind = root.getAttribute("data-class-builder");
    if (kind === "merge") { if (!state.mergeDraft || typeof state.mergeDraft !== "object" || Array.isArray(state.mergeDraft)) { if (state.mergeDraft === null) state.mergeDraft = {}; } return state.mergeDraft || null; }
    if (kind === "split-source") { if (!state.splitSourceDraft || typeof state.splitSourceDraft !== "object" || Array.isArray(state.splitSourceDraft)) { if (state.splitSourceDraft === null) state.splitSourceDraft = {}; } return state.splitSourceDraft || null; }
    if (kind === "split-new") {
      var index = Number(root.getAttribute("data-class-index")); if (!Array.isArray(state.splitNewDrafts) || !(index >= 0) || index >= state.splitNewDrafts.length) return null;
      if (!state.splitNewDrafts[index] || typeof state.splitNewDrafts[index] !== "object" || Array.isArray(state.splitNewDrafts[index])) state.splitNewDrafts[index] = {};
      return state.splitNewDrafts[index];
    }
    return null;
  }
  function classBuilderEdited(root) {
    var kind = root.getAttribute("data-class-builder");
    if (kind === "merge") { $("merge-definition").value = pretty(state.mergeDraft); edits.merge += 1; state.mergeDirty = true; clearMergePreview(); return; }
    if (kind === "split-source") { $("split-source-definition").value = pretty(state.splitSourceDraft); edits.split += 1; state.splitDirty = true; clearSplitPreview(); return; }
    if (kind === "split-new") { $("split-new-definitions").value = pretty(state.splitNewDrafts); edits.split += 1; state.splitDirty = true; clearSplitPreview(); }
  }
  function handleClassBuilderEdit(target) {
    var root = target && target.closest ? target.closest("[data-class-builder]") : null; if (!root) return;
    if (target.disabled) return;
    var raw = classDraftForRoot(root); if (!raw) return;
    if (target.hasAttribute("data-ref-kind")) { refreshClassRefChoices(root, target.getAttribute("data-ref-kind")); return; }
    if (target.hasAttribute("data-ref-select")) return;
    var prop = target.getAttribute("data-class-prop");
    if (prop) {
      if (prop === "aliases" || prop === "retrieval_terms" || prop === "positive_examples" || prop === "negative_examples") raw[prop] = readLines(target.value);
      else raw[prop] = target.value;
      classBuilderEdited(root); return;
    }
    if (target.hasAttribute("data-class-kind")) {
      if (!raw.match || typeof raw.match !== "object" || Array.isArray(raw.match)) raw.match = {};
      var checkedClassKinds = Array.prototype.slice.call(root.querySelectorAll("[data-class-kind]:checked")).map(function (el) { return el.value; });
      var oldClassKinds = Array.isArray(raw.match.kinds) ? raw.match.kinds.slice() : []; var orderedClassKinds = [];
      oldClassKinds.forEach(function (k) { if (checkedClassKinds.indexOf(k) >= 0 && orderedClassKinds.indexOf(k) < 0) orderedClassKinds.push(k); });
      checkedClassKinds.forEach(function (k) { if (orderedClassKinds.indexOf(k) < 0) orderedClassKinds.push(k); });
      raw.match.kinds = orderedClassKinds;
      classBuilderEdited(root); return;
    }
    var matchKey = target.getAttribute("data-class-match");
    if (matchKey) {
      if (!raw.match || typeof raw.match !== "object" || Array.isArray(raw.match)) raw.match = {};
      if (matchKey === "exclude_ids") raw.match.exclude_ids = String(target.value || "").split(/[\s,，]+/).map(function (s) { return Number(s); }).filter(function (n) { return Number.isInteger(n) && n > 0; });
      else raw.match[matchKey] = readLines(target.value);
      classBuilderEdited(root);
    }
  }
  function rerenderClassBuilder(root) {
    var kind = root.getAttribute("data-class-builder"); var prefix = kind === "merge" ? "merge-controls" : kind === "split-source" ? "split-source-controls" : "split-new-controls-" + root.getAttribute("data-class-index");
    var raw = classDraftForRoot(root); if (!raw) return;
    root.innerHTML = classBuilderHtml(raw, prefix);
  }
  function refreshClassRefChoices(root, key) {
    var kindSel = root.querySelector('[data-ref-kind="' + key + '"]'); var nameSel = root.querySelector('[data-ref-select="' + key + '"]');
    if (!kindSel || !nameSel) return;
    var kind = kindSel.value; var placeholder = key === "include" ? "请选择要纳入的对象" : "请选择要排除的对象";
    var list = referenceOptions().filter(function (o) { return !kind || String(o.kind) === String(kind); });
    nameSel.innerHTML = "<option value=\"\">" + placeholder + "</option>" + list.map(function (o) { return "<option value=\"" + Number(o.id) + "\">" + esc(referenceOptionDisplay(o)) + "</option>"; }).join("");
  }
  function addClassReference(target) {
    var root = target && target.closest ? target.closest("[data-class-builder]") : null; if (!root) return;
    var raw = classDraftForRoot(root); if (!raw) return;
    var key = target.getAttribute("data-ref-add"); if (key !== "include" && key !== "exclude") return;
    var nameSel = root.querySelector('[data-ref-select="' + key + '"]'); if (!nameSel || !nameSel.value) return;
    var opt = referenceOptionById(nameSel.value); if (!opt) return;
    if (!raw.match || typeof raw.match !== "object" || Array.isArray(raw.match)) raw.match = {};
    var match = raw.match; var id = Number(opt.id);
    if (key === "include") {
      if (match.include_refs != null && !Array.isArray(match.include_refs)) return;
      var refs = Array.isArray(match.include_refs) ? match.include_refs : [];
      var version = Number(opt.version); if (!isFinite(version)) return;
      var exists = refs.some(function (ref) { return ref && typeof ref === "object" && Number(ref.object_id) === id && Number(ref.version) === version; });
      if (!exists) refs.push({ object_id: id, version: version });
      match.include_refs = refs;
    } else {
      if (match.exclude_ids != null && !Array.isArray(match.exclude_ids)) return;
      var ids = Array.isArray(match.exclude_ids) ? match.exclude_ids : [];
      var already = ids.some(function (value) { return isFinite(Number(value)) && Number(value) === id; });
      if (!already) ids.push(id);
      match.exclude_ids = ids;
    }
    classBuilderEdited(root); rerenderClassBuilder(root);
  }
  function removeClassReference(target) {
    var root = target && target.closest ? target.closest("[data-class-builder]") : null; if (!root) return;
    var raw = classDraftForRoot(root); if (!raw || !raw.match || typeof raw.match !== "object") return;
    var key = target.getAttribute("data-class-ref-remove"); var index = Number(target.getAttribute("data-ref-index"));
    var arr = key === "include" ? raw.match.include_refs : key === "exclude" ? raw.match.exclude_ids : null;
    if (!Array.isArray(arr) || !isFinite(index) || index < 0 || index >= arr.length) return;
    arr.splice(index, 1); classBuilderEdited(root); rerenderClassBuilder(root);
  }

  function syncMergeDraftFromJson(text) {
    if (!$("merge-builder")) return;
    if (!String(text || "").trim()) { state.mergeDraft = null; renderMergeBuilder(); return; }
    var parsed; try { parsed = JSON.parse(text); } catch (e) { state.mergeDraft = undefined; renderMergeBuilder(); return; }
    state.mergeDraft = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : undefined;
    renderMergeBuilder();
  }
  function syncSplitSourceDraftFromJson(text) {
    if (!$("split-source-builder")) return;
    if (!String(text || "").trim()) { state.splitSourceDraft = null; renderSplitSourceBuilder(); return; }
    var parsed; try { parsed = JSON.parse(text); } catch (e) { state.splitSourceDraft = undefined; renderSplitSourceBuilder(); return; }
    state.splitSourceDraft = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : undefined;
    renderSplitSourceBuilder();
  }
  function syncSplitNewDraftsFromJson(text) {
    if (!$("split-new-builders")) return;
    if (!String(text || "").trim()) { state.splitNewDrafts = null; renderSplitNewBuilders(); return; }
    var parsed; try { parsed = JSON.parse(text); } catch (e) { state.splitNewDrafts = undefined; renderSplitNewBuilders(); return; }
    state.splitNewDrafts = Array.isArray(parsed) ? parsed : undefined;
    renderSplitNewBuilders();
  }
  function newSplitClassDraft() {
    return { schema_version: 1, name: "新分类", aliases: [], definition: "", include_when: "", exclude_when: "", positive_examples: [], negative_examples: [], retrieval_terms: [], match: { kinds: [], domains: [], categories: [], any: [], all: [], none: [], include_refs: [], exclude_ids: [] } };
  }
  function addSplitClass() {
    if (!Array.isArray(state.splitNewDrafts) || state.splitNewDrafts.length >= 8) return;
    var n = state.splitNewDrafts.length + 1; var raw = newSplitClassDraft(); raw.name = "新分类" + n;
    state.splitNewDrafts.push(raw); $("split-new-definitions").value = pretty(state.splitNewDrafts); edits.split += 1; state.splitDirty = true; clearSplitPreview(); renderSplitNewBuilders();
  }
  function removeSplitClass(index) {
    if (!Array.isArray(state.splitNewDrafts) || state.splitNewDrafts.length <= 1 || !(index >= 0) || index >= state.splitNewDrafts.length) return;
    state.splitNewDrafts.splice(index, 1); $("split-new-definitions").value = pretty(state.splitNewDrafts); edits.split += 1; state.splitDirty = true; clearSplitPreview(); renderSplitNewBuilders();
  }

  function renderClasses(keepInputs) {
    var active = activeClasses();
    var targetSel = $("merge-target"), splitSel = $("split-source"), histSel = $("history-class");
    if (!targetSel) return;
    var all = (state.catalog || {}).classes || [];
    var keepMerge = keepInputs && state.mergeDirty, keepSplit = keepInputs && state.splitDirty;
    if (!all.length) {
      // 安静刷新遇到空目录时，只撤销没有编辑内容的空闲选择；正在编辑的上下文连同选中项原样保留，绝不自动改绑另一个对象。
      if (!keepMerge) { targetSel.innerHTML = ""; $("merge-sources").innerHTML = ""; $("merge-result").hidden = true; }
      if (!keepSplit) { splitSel.innerHTML = ""; $("split-result").hidden = true; }
      histSel.innerHTML = "";
      $("merge-preview").disabled = true; $("split-preview").disabled = true;
      return;
    }
    function isActive(id) { return active.some(function (c) { return Number(c.class_id) === Number(id); }); }
    var currentTarget;
    if (keepMerge && state.mergeTarget != null) {
      currentTarget = state.mergeTarget;
    } else {
      currentTarget = isActive(state.mergeTarget) ? state.mergeTarget : (active[0] ? active[0].class_id : null);
      state.mergeTarget = currentTarget;
    }
    var targetChoices = active.slice();
    if (keepMerge && currentTarget != null && !isActive(currentTarget)) {
      var original = classById(currentTarget);
      targetChoices.push(original || { class_id: currentTarget, definition: { name: "原合并目标（当前不可用）" }, head_version: "?" });
    }
    targetSel.innerHTML = targetChoices.map(function (c) {
      return "<option value=" + Number(c.class_id) + (Number(c.class_id) === Number(currentTarget) ? " selected" : "") + ">" + optionLabel(c, isActive(c.class_id) ? "" : " · 当前编辑稿已停用") + "</option>";
    }).join("");
    targetSel.disabled = active.length < 2;
    var sourcesHtml;
    if (keepMerge) {
      // 保留来源勾选（含已撤销来源）供用户看清并自行修改；不再把勾选状态丢掉。
      var parts = active.filter(function (c) { return Number(c.class_id) !== Number(currentTarget); }).map(function (c) {
        return "<label class=records-check><input type=checkbox data-merge-source value=" + Number(c.class_id) + (state.mergeSources[c.class_id] ? " checked" : "") + "> " + optionLabel(c, "") + "</label>";
      });
      Object.keys(state.mergeSources).forEach(function (key) {
        var id = Number(key);
        if (!state.mergeSources[key] || id === Number(currentTarget) || isActive(id)) return;
        var old = classById(id);
        parts.push("<label class=records-check><input type=checkbox data-merge-source value=" + id + " checked> " + optionLabel(old || { class_id: id, definition: { name: "原合并来源（当前不可用）" } }, " · 当前编辑稿已停用") + "</label>");
      });
      sourcesHtml = parts.join("");
    } else {
      sourcesHtml = active.filter(function (c) { return Number(c.class_id) !== Number(currentTarget); }).map(function (c) {
        var checked = state.mergeSources[c.class_id] ? " checked" : "";
        return "<label class=records-check><input type=checkbox data-merge-source value=" + Number(c.class_id) + checked + "> " + optionLabel(c, "") + "</label>";
      }).join("");
    }
    $("merge-sources").innerHTML = sourcesHtml || "<p class=muted>至少需要两个启用中的分类。</p>";
    if (!keepInputs) {
      if (!(splitSel.options.length && active.some(function (c) { return Number(c.class_id) === Number(splitSel.value); }))) {
        splitSel.innerHTML = active.map(function (c) { return "<option value=" + Number(c.class_id) + ">" + optionLabel(c, "") + "</option>"; }).join("");
      }
      histSel.innerHTML = all.map(function (c) { return "<option value=" + Number(c.class_id) + ">#" + Number(c.class_id) + " · " + esc(c.definition ? c.definition.name : "定义损坏") + " · " + (c.status === "active" ? "启用" : "已停用") + " · v" + Number(c.head_version) + "</option>"; }).join("");
      if (!state.splitSource || !active.some(function (c) { return Number(c.class_id) === Number(state.splitSource); })) state.splitSource = active[0] ? active[0].class_id : null;
      if (state.splitSource != null) { splitSel.value = String(state.splitSource); prefillSplit(); }
    }
    var anyActive = active.length > 0;
    $("merge-preview").disabled = active.length < 2 || (keepMerge && currentTarget != null && !isActive(currentTarget));
    $("split-preview").disabled = !anyActive;
  }
  function prefillSplit() {
    var c = classById(state.splitSource);
    if (!c || !c.definition) return;
    $("split-source-definition").value = pretty(c.definition);
    var copy = JSON.parse(JSON.stringify(c.definition));
    copy.name = (copy.name || "分类") + "（新）";
    $("split-new-definitions").value = pretty([copy]);
    state.splitSourceDraft = clonePlain(c.definition); state.splitNewDrafts = [clonePlain(copy)];
    renderSplitBuilders();
    clearSplitPreview();
    var box = $("split-result"); if (box) box.hidden = true;
  }
  function mergeContext() {
    var target = Number($("merge-target").value);
    if (!target) throw new Error("请选择目标分类");
    var sources = Array.prototype.slice.call(document.querySelectorAll("[data-merge-source]:checked")).map(function (el) { return Number(el.value); });
    if (!sources.length) throw new Error("请至少勾选一个要并入的来源分类");
    var expected = {};
    [target].concat(sources).forEach(function (id) { var c = classById(id); if (c) expected[id] = Number(c.head_version); });
    var text = $("merge-definition").value, raw = text.trim(), definition;
    if (raw) { try { definition = JSON.parse(raw); } catch (e) { throw new Error("合并后的目标定义不是有效 JSON：" + e.message); } }
    return { target: target, sources: sources, expected: expected, text: text, definition: definition, key: JSON.stringify({ target: target, sources: sources, expected: expected, text: text }) };
  }
  function sameMergeContext(ctx) {
    try {
      var now = mergeContext(); if (now.key !== ctx.key) return false;
      var ids = activeClasses().map(function (c) { return Number(c.class_id); });
      if (ids.indexOf(Number(now.target)) < 0) return false;
      return now.sources.every(function (id) { return ids.indexOf(Number(id)) >= 0; });
    } catch (e) { return false; }
  }
  async function previewMerge() {
    var ctx;
    try { ctx = mergeContext(); } catch (e) { flash("error", "<b>合并预览未完成</b> " + esc(e.message)); return; }
    var tok = issue("mergePreview"), gen = scopeGen, editAt = edits.merge;
    function ok() { return current("mergePreview", tok) && gen === scopeGen && edits.merge === editAt && sameMergeContext(ctx); }
    try {
      var body = { target_class_id: ctx.target, source_class_ids: ctx.sources, expected_heads: ctx.expected };
      if (ctx.definition !== undefined) body.definition = ctx.definition;
      var res = await call("classification_merge_preview", body, true, ok);
      if (!ok()) return;
      $("merge-definition").value = pretty(res.definition);
      state.mergeDraft = clonePlain(res.definition); renderMergeBuilder();
      state.mergeToken = res.preview_token; state.mergePreviewText = $("merge-definition").value;
      var after = mergeContext();
      state.mergeBinding = { key: after.key, token: res.preview_token, origin: res.definition_origin };
      var box = $("merge-result"); box.hidden = false;
      box.innerHTML = "<b>合并预览" + (res.definition_origin === "suggested" ? "（定义仅为建议稿，请核对/编辑后重新预览）" : "") + "</b>" +
        "<p>目标分类 #" + res.target_class_id + "：当前命中 " + res.impact.target.before.count + " 项 → 新定义命中 " + res.impact.target.after.count + " 项；来源 " + res.source_class_ids.map(function (id) { return "#" + id; }).join("、") + " 将追加停用版本。知识对象不会自动移动（0 项）。</p>" +
        (res.warnings && res.warnings.length ? "<ul>" + res.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>" : "") +
        (res.unverified && res.unverified.length ? "<details><summary>未验证与边界</summary><ul>" + res.unverified.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul></details>" : "") +
        "<details><summary>查看完整预览与血缘计划</summary><pre class=records-code>" + esc(pretty(res)) + "</pre></details>";
      $("merge-submit").disabled = res.definition_origin === "suggested";
      clearFlash();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>合并预览未完成</b> " + esc(err.message)); }
  }
  async function submitMerge() {
    var tok = acquire("mergeSubmit"); if (!tok) return;
    var gen = scopeGen, editAt = edits.merge;
    var ok = function () { return holds("mergeSubmit", tok) && gen === scopeGen && edits.merge === editAt; };
    try {
      var ctx; try { ctx = mergeContext(); } catch (e) { flash("error", "合并定义或分类版本已变化，请先重新预览合并影响。"); return; }
      var binding = state.mergeBinding;
      if (!state.mergeToken || !binding || binding.token !== state.mergeToken || state.mergePreviewText !== ctx.text || binding.key !== ctx.key) { flash("error", "合并定义或分类版本已变化，请先重新预览合并影响。"); return; }
      if (binding.origin === "suggested") { flash("error", "当前合并预览仍是建议稿，请核对或编辑定义并重新预览后再提交。"); return; }
      var token = state.mergeToken;
      var body = { target_class_id: ctx.target, source_class_ids: ctx.sources, expected_heads: ctx.expected, definition: ctx.definition, preview_token: token, rationale: $("merge-rationale").value };
      function active() { return holds("mergeSubmit", tok) && gen === scopeGen; }
      ok = function () { return active() && edits.merge === editAt && state.mergeToken === token && sameMergeContext(ctx); };
      var res = await call("classification_merge_submit", body, true, ok);
      if (!active()) return;
      var still = ok();
      if (still) {
        flash("success", "<b>已生成分类合并提案</b> #" + res.proposal_id + "，请到 <a class=text-link href='/inbox/" + res.proposal_id + "'>收件箱 #" + res.proposal_id + " 人工审核</a>。");
        clearMergePreview();
      } else {
        flash("success", "<b>已生成分类合并提案</b> #" + res.proposal_id + "（按发送时的合并稿提交）；当前编辑内容已变化，所改内容尚未提交。");
      }
      await refreshCatalogQuiet();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>合并提交未完成</b> " + esc(err.message)); }
    finally { release("mergeSubmit", tok); }
  }
  function splitContext() {
    var sid = Number($("split-source").value); if (!sid) throw new Error("请选择源分类");
    var c = classById(sid); if (!c) throw new Error("源分类已不存在，请刷新");
    var sourceText = $("split-source-definition").value, newText = $("split-new-definitions").value, sourceDef, newDefs;
    try { sourceDef = JSON.parse(sourceText); } catch (e) { throw new Error("拆分后的源定义不是有效 JSON：" + e.message); }
    try { newDefs = JSON.parse(newText); } catch (e2) { throw new Error("新分类定义不是有效 JSON：" + e2.message); }
    var status = $("split-source-status").value, head = Number(c.head_version);
    return { sid: sid, head: head, status: status, sourceDef: sourceDef, newDefs: newDefs, sourceText: sourceText, newText: newText, key: JSON.stringify({ sid: sid, head: head, status: status, sourceText: sourceText, newText: newText }) };
  }
  function sameSplitContext(ctx) {
    try {
      var now = splitContext(); if (now.key !== ctx.key) return false;
      var c = classById(now.sid); return !!c && c.status === "active";
    } catch (e) { return false; }
  }
  async function previewSplit() {
    var ctx; try { ctx = splitContext(); } catch (e) { flash("error", "<b>拆分预览未完成</b> " + esc(e.message)); return; }
    var tok = issue("splitPreview"), gen = scopeGen, editAt = edits.split;
    function ok() { return current("splitPreview", tok) && gen === scopeGen && edits.split === editAt && sameSplitContext(ctx); }
    try {
      var res = await call("classification_split_preview", { source_class_id: ctx.sid, expected_head: ctx.head, source_status: ctx.status, source_definition: ctx.sourceDef, new_definitions: ctx.newDefs }, true, ok);
      if (!ok()) return;
      $("split-source-definition").value = pretty(res.source_definition);
      $("split-new-definitions").value = pretty(res.new_definitions);
      state.splitSourceDraft = clonePlain(res.source_definition); state.splitNewDrafts = clonePlain(res.new_definitions); renderSplitBuilders();
      state.splitToken = res.preview_token; state.splitPreviewSource = $("split-source-definition").value; state.splitPreviewNew = $("split-new-definitions").value;
      var after = splitContext(); state.splitBinding = { key: after.key, token: res.preview_token };
      var box = $("split-result"); box.hidden = false;
      box.innerHTML = "<b>拆分预览</b><p>源分类 #" + res.source_class_id + "：当前命中 " + res.impact.source.before.count + " 项 → 拆分后的源定义命中 " + res.impact.source.after.count + " 项；源分类" + (res.source_status === "active" ? "保持启用" : "停用") + "。将新建 " + res.new_definitions.length + " 个稳定分类编号：" + res.new_definitions.map(function (d, i) { return esc(d.name) + "（预计命中 " + res.impact.new_classes[i].matched.count + " 项）"; }).join("、") + "。知识对象不自动移动。</p>" +
        (res.warnings && res.warnings.length ? "<ul>" + res.warnings.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>" : "") +
        "<details><summary>查看完整预览与血缘计划</summary><pre class=records-code>" + esc(pretty(res)) + "</pre></details>";
      $("split-submit").disabled = false; clearFlash();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>拆分预览未完成</b> " + esc(err.message)); }
  }
  async function submitSplit() {
    var tok = acquire("splitSubmit"); if (!tok) return;
    var gen = scopeGen, editAt = edits.split;
    var ok = function () { return holds("splitSubmit", tok) && gen === scopeGen && edits.split === editAt; };
    try {
      var ctx; try { ctx = splitContext(); } catch (e) { flash("error", "拆分定义或分类版本已变化，请先重新预览拆分影响。"); return; }
      var binding = state.splitBinding, token = state.splitToken;
      if (!token || !binding || binding.token !== token || state.splitPreviewSource !== ctx.sourceText || state.splitPreviewNew !== ctx.newText || binding.key !== ctx.key) { flash("error", "拆分定义或分类版本已变化，请先重新预览拆分影响。"); return; }
      var body = { source_class_id: ctx.sid, expected_head: ctx.head, source_status: ctx.status, source_definition: ctx.sourceDef, new_definitions: ctx.newDefs, preview_token: token, rationale: $("split-rationale").value };
      function active() { return holds("splitSubmit", tok) && gen === scopeGen; }
      ok = function () { return active() && edits.split === editAt && state.splitToken === token && sameSplitContext(ctx); };
      var res = await call("classification_split_submit", body, true, ok);
      if (!active()) return;
      var still = ok();
      if (still) {
        flash("success", "<b>已生成分类拆分提案</b> #" + res.proposal_id + "，请到 <a class=text-link href='/inbox/" + res.proposal_id + "'>收件箱 #" + res.proposal_id + " 人工审核</a>。");
        clearSplitPreview();
      } else {
        flash("success", "<b>已生成分类拆分提案</b> #" + res.proposal_id + "（按发送时的拆分稿提交）；当前编辑内容已变化，所改内容尚未提交。");
      }
      await refreshCatalogQuiet();
    } catch (err) { if (ok() && err && err.message && !err.payload) flash("error", "<b>拆分提交未完成</b> " + esc(err.message)); }
    finally { release("splitSubmit", tok); }
  }
  async function loadClassHistory() {
    var cid = Number($("history-class").value); if (!cid) return;
    var tok = issue("classHistory"), gen = scopeGen;
    function ok() { return current("classHistory", tok) && gen === scopeGen && Number($("history-class").value) === cid; }
    try {
      var res = await call("classification_history", { class_id: cid }, true, ok);
      if (!ok()) return;
      var box = $("class-history");
      var html = "<p><b>" + esc(res.class.definition ? res.class.definition.name : "（定义损坏）") + "</b> · 当前 head v" + Number(res.class.head_version) + " · " + esc(res.class.status) + "</p>" +
        (res.history || []).map(function (h) { return "<div class=records-history-row><b>v" + Number(h.version) + "</b> · " + esc(h.action) + " · " + (h.status === "active" ? "启用" : "已停用") + " · " + esc(h.actor || "") + " · " + esc(h.created_at) + "<div class=muted>" + esc((h.definition && h.definition.name) || "定义损坏") + (h.reason ? " · " + esc(h.reason) : "") + "</div></div>"; }).join("") +
        "<h4>血缘记录</h4>" + ((res.lineage || []).length ? "<ul>" + res.lineage.map(function (l) { return "<li>" + esc(l.operation) + " · " + esc(l.role) + " · 来源 #" + Number(l.source_class_id) + " v" + Number(l.source_version) + " → 目标 #" + Number(l.target_class_id) + " v" + Number(l.target_version) + " · 提案 #" + Number(l.proposal_id) + "</li>"; }).join("") + "</ul>" : "<p class=muted>没有合并/拆分血缘。</p>");
      box.innerHTML = html;
    } catch (err) { /* call 已按守卫提示 */ }
  }
  function renderPending() {
    var box = $("pending-list");
    if (!box) return;
    var pending = (state.catalog || {}).pending || [];
    var link = $("records-pending-link"); if (link) link.textContent = "待审提案（" + pending.length + "）";
    if (!pending.length) { box.innerHTML = "<p class=muted>当前账号/群没有模板、记录或分类结构相关的待审提案。</p>"; return; }
    box.innerHTML = pending.map(function (p) {
      return "<div class=records-history-row><a class=text-link href='/inbox/" + Number(p.id) + "'>#" + Number(p.id) + " " + esc(p.action_label) + "</a> · " + esc(p.status_label) + " · " + esc(p.created_at) + "</div>";
    }).join("");
  }
  function renderAll() {
    var cat = state.catalog || {};
    $("records-schema-state").textContent = cat.schema_ready ? "" : "请检查授权与数据库版本";
    renderRecords(); renderTemplatesList(); renderClasses(false); renderPending();
    renderTemplateBuilder(); updateTemplateRemovalWarning(); renderMergeBuilder(); renderSplitBuilders();
    $("record-new").disabled = !cat.schema_ready || !activeTemplates().length;
  }

  // ── 事件绑定 ─────────────────────────────────────────────────
  document.addEventListener("click", function (ev) {
    var t = ev.target.closest ? ev.target.closest("button, [data-record-id], [data-template-id], [data-list-add], [data-list-remove], [data-restore-template]") : null;
    if (!t) return;
    if (t.classList.contains("records-tab")) { switchTab(t.dataset.tab); return; }
    if (t.id === "record-new") { renderRecordCreate(); return; }
    if (t.id === "template-new" || t.hasAttribute("data-first-template")) { switchTab("templates"); newTemplate(); return; }
    if (t.id === "template-preview") { previewTemplate(); return; }
    if (t.id === "template-submit") { submitTemplate(); return; }
    if (t.id === "template-retire") { retireTemplate(); return; }
    if (t.id === "template-history-btn") { if (state.templateId != null) loadTemplateHistory(state.templateId); return; }
    if (t.id === "template-add-field") { addTemplateField(); return; }
    if (t.hasAttribute("data-template-field-remove")) { moveOrRemoveTplField(t, "remove"); return; }
    if (t.hasAttribute("data-template-field-move")) { moveOrRemoveTplField(t, t.getAttribute("data-template-field-move")); return; }
    if (t.hasAttribute("data-ref-add")) { addClassReference(t); return; }
    if (t.hasAttribute("data-class-ref-remove")) { removeClassReference(t); return; }
    if (t.id === "split-add-class") { addSplitClass(); return; }
    if (t.hasAttribute("data-split-class-remove")) { var splitSec = t.closest("[data-split-new-index]"); if (splitSec) removeSplitClass(Number(splitSec.getAttribute("data-split-new-index"))); return; }
    if (t.id === "record-upgrade-start") { openRecordUpgradeForm(); return; }
    if (t.id === "record-upgrade-preview-btn") { recordUpgradePreview(); return; }
    if (t.id === "record-upgrade-submit-btn") { recordUpgradeSubmit(); return; }
    if (t.hasAttribute("data-record-id")) { openRecord(Number(t.getAttribute("data-record-id"))); return; }
    if (t.hasAttribute("data-template-id")) { switchTab("templates"); selectTemplate(Number(t.getAttribute("data-template-id"))); return; }
    if (t.hasAttribute("data-restore-template")) { restoreTemplate(Number(t.getAttribute("data-restore-template")), Number(t.getAttribute("data-source-version"))); return; }
    if (t.hasAttribute("data-list-add")) {
      var wrap = t.closest("[data-list-field]"); var name = wrap.getAttribute("data-list-field");
      var inUpgrade = t.closest("#upgrade-editor-form");
      var tpl = inUpgrade ? ((state.upgrade || {}).targetDefinition || {}) : (state.currentRecord ? (state.currentRecord.template || {}).definition : (templateById(state.createTemplateId) || {}).definition);
      var field = tpl && (tpl.fields || []).filter(function (f) { return f.name === name; })[0];
      if (field) { t.insertAdjacentHTML("beforebegin", listRowHtml(field, undefined)); if (inUpgrade) recordUpgradeEdited(true); else recordEdited(); }
      return;
    }
    if (t.hasAttribute("data-list-remove")) {
      var row = t.closest("[data-list-item]");
      if (row) { var upgradingRow = t.closest("#upgrade-editor-form"); row.remove(); if (upgradingRow) recordUpgradeEdited(true); else recordEdited(); }
      return;
    }
    if (t.id === "record-preview-btn") { recordPreview(); return; }
    if (t.id === "record-submit-btn") { recordSubmit(); return; }
    if (t.id === "record-archive-btn") { recordArchive(); return; }
    if (t.id === "merge-preview") { previewMerge(); return; }
    if (t.id === "merge-submit") { submitMerge(); return; }
    if (t.id === "split-preview") { previewSplit(); return; }
    if (t.id === "split-submit") { submitSplit(); return; }
    if (t.id === "class-history-btn") { loadClassHistory(); return; }
  });
  document.addEventListener("change", function (ev) {
    var t = ev.target;
    if (t.id === "records-scope") {
      var p = t.value.split("/"); state.account = Number(p[0]); state.room = Number(p[1]);
      history.replaceState(null, "", "/records?account=" + state.account + "&room=" + state.room);
      window.AdminUI.setScope?.(state.account, state.room);
      fillScope();
      resetWorkspaceForScope();
      loadCatalogFrom(state.account, state.room);
      return;
    }
    if (t.closest && t.closest("#record-editor-form")) { recordEdited(); return; }
    if (t.closest && t.closest("#upgrade-editor-form")) { recordUpgradeEdited(t.id !== "upgrade-rationale"); return; }
    if (t.id === "record-template-select") { recordEdited(); state.createTemplateId = Number(t.value); renderRecordCreateForm(); return; }
    if (t.id === "record-status-filter") { renderRecords(); return; }
    if (t.closest && t.closest("#template-builder")) { if (t.tagName === "SELECT" || t.type === "checkbox") handleTemplateBuilderEdit(t); return; }
    if (t.closest && t.closest("[data-class-builder]")) { if (t.type === "checkbox" || t.tagName === "SELECT") handleClassBuilderEdit(t); return; }
    if (t.id === "history-class") { cancel("classHistory"); var classBox = $("class-history"); if (classBox) classBox.innerHTML = ""; return; }
    if (t.hasAttribute && t.hasAttribute("data-merge-source")) { edits.merge += 1; state.mergeDirty = true; state.mergeSources[t.value] = t.checked; clearMergePreview(); return; }
    if (t.id === "merge-target") { edits.merge += 1; state.mergeDirty = true; state.mergeTarget = Number(t.value); clearMergePreview(); $("merge-definition").value = ""; state.mergeDraft = null; renderClasses(true); renderMergeBuilder(); return; }
    if (t.id === "split-source") { edits.split += 1; state.splitDirty = true; state.splitSource = Number(t.value); prefillSplit(); return; }
    if (t.id === "split-source-status") { edits.split += 1; state.splitDirty = true; clearSplitPreview(); return; }
  });
  document.addEventListener("input", function (ev) {
    var t = ev.target;
    if (t.id === "record-search") { renderRecords(); return; }
    if (t.closest && t.closest("#record-editor-form")) { recordEdited(); return; }
    if (t.closest && t.closest("#upgrade-editor-form")) { if (t.type !== "checkbox" && t.tagName !== "SELECT") recordUpgradeEdited(t.id !== "upgrade-rationale"); return; }
    if (t.closest && t.closest("#template-builder")) { if (t.tagName !== "SELECT" && t.type !== "checkbox") handleTemplateBuilderEdit(t); return; }
    if (t.closest && t.closest("[data-class-builder]")) { if (t.type !== "checkbox" && t.tagName !== "SELECT") handleClassBuilderEdit(t); return; }
    if (t.id === "template-definition") { edits.template += 1; clearTemplatePreview(); var box = $("template-preview-result"); if (box) box.hidden = true; syncTemplateDraftFromJson(t.value); return; }
    if (t.id === "template-rationale") { edits.template += 1; return; }
    if (t.id === "merge-definition") { edits.merge += 1; state.mergeDirty = true; clearMergePreview(); syncMergeDraftFromJson(t.value); return; }
    if (t.id === "merge-rationale") { edits.merge += 1; state.mergeDirty = true; return; }
    if (t.id === "split-source-definition") { edits.split += 1; state.splitDirty = true; clearSplitPreview(); syncSplitSourceDraftFromJson(t.value); return; }
    if (t.id === "split-new-definitions") { edits.split += 1; state.splitDirty = true; clearSplitPreview(); syncSplitNewDraftsFromJson(t.value); return; }
    if (t.id === "split-rationale") { edits.split += 1; state.splitDirty = true; return; }
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
})();
