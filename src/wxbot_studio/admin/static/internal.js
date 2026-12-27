/* W8 内部功能页：零构建、原生控件。所有服务端/模型/导入文本仅以 textContent 或转义后进入 DOM。 */
(function () {
  "use strict";
  const { $, $$, esc, date, toast } = StudioConsole;
  const scopeSelect = $("#scope");
  const state = {
    gen: 0, scopes: [], scope: null, scopeIndex: 0,
    policy: null, model: null, memory: null, programs: null,
    dirty: { policy: false, model: false, memory: false },
    tokens: { policy: 0, model: 0, memory: 0, draft: 0, review: 0, reviewSubmit: 0, programs: 0, programRun: 0 },
    modelRowSeq: 0, busy: {},
    draft: null, draftItems: [], reviewItems: [],
    draftCounts: { submitted_count: null, pending_count: null, approved_count: null },
    review: null,
  };
  const protocolLabels = {
    "": "未选择协议",
    openai_chat_web_search_options: "openai_chat_web_search_options（Chat Completions）",
    openai_responses_web_search: "openai_responses_web_search（Responses）",
  };
  const capabilityLabels = {
    unknown: "unknown · 未知（未探测）",
    supported: "supported · 声明支持（未实测）",
    unsupported: "unsupported · 声明不支持（未实测）",
  };
  const statusLabels = {
    queued: "已入队", running: "运行中", completed: "已完成", no_draft: "未生成稿件",
    failed: "失败", cancelled: "已取消", obsolete: "已失效", superseded: "已覆盖",
    pending_review: "待人工核对", no_job: "未建任务", pending: "待处理",
    succeeded: "成功", timed_out: "超时", invalid_input: "输入无效", output_too_large: "输出超限", not_found: "未找到程序",
  };
  const retryable = new Set(["failed", "obsolete", "cancelled"]);
  const reviewStatusLabels = { pending: "待审批", approved: "已批准", rejected: "已驳回", conflict: "有冲突", reverted: "已撤销" };
  const reviewActionLabels = { create_object: "新建知识对象", update_object: "更新知识对象", add_source: "补充来源证据", add_alias: "添加别名" };
  const reviewKindLabels = { entity: "实体", meme: "梗/用语", work: "作品", chapter: "章节" };
  const trialStatusLabels = { ok: "已评分（通过）", warning: "已评分（有提示）", unavailable: "未评分（试查不可用）" };
  const draftStatusLabels = { pending_review: "待人工核对", superseded: "已覆盖" };

  function api(action, body) {
    return AdminUI.api("/api/internal/" + encodeURIComponent(action), { method: "POST", json: body });
  }
  function errText(error) {
    if (error && error.payload && typeof error.payload.error === "string") return error.payload.error;
    if (error && error.status === 403) return "当前会话无权执行该操作，请刷新页面后重试。";
    if (error && error.name === "TypeError") return "无法连接 Studio 服务，请检查服务是否仍在运行。";
    return (error && error.message) || "操作未完成，请稍后重试。";
  }
  function live(text) { const el = $("#internal-live"); if (el) el.textContent = text || ""; }
  function message(id, text) {
    const el = $("#" + id); if (!el) return;
    el.textContent = text || ""; el.hidden = !text;
    if (text) live(text);
  }
  function fail(id, text) { message(id, text); }
  function clearSection(name) {
    message(name + "-message", ""); message(name + "-error", "");
    if (name === "programs") message("programs-error", "");
  }
  function scopeBody(extra) {
    return Object.assign({ account: state.scope.account, room: state.scope.room }, extra || {});
  }
  function scopeKey() { return state.scope ? state.scope.account + "/" + state.scope.room : ""; }
  function isCurrent(gen, ticket, key, bucket) {
    return gen === state.gen && key === scopeKey() && state.tokens[bucket] === ticket;
  }
  function setDisabled(el, disabled) { if (el) el.disabled = !!disabled; }
  function setBusy(name, value) {
    state.busy[name] = !!value;
    const buttons = {
      policy: ["#policy-save", "#policy-reload", "#policy-revoke"],
      model: ["#model-save", "#model-reload", "#model-add-member"],
      memory: ["#memory-save", "#memory-reload", "#memory-add-judge", "#memory-add-draft"],
    }[name] || [];
    buttons.forEach(sel => setDisabled($(sel), value));
    if (name === "program") setDisabled($("#program-run"), value);
  }
  function markDirty(name) {
    if (!state.scope) return;
    state.dirty[name] = true;
    if (name === "model") refreshModelCapabilityButtons();
    if (name === "memory") { invalidateReview(); syncMemoryButtons(); }
  }
  function clearStatus(id, text, cls) {
    const el = $("#" + id); if (!el) return;
    el.textContent = text; el.className = "console-small " + (cls || "");
  }

  // ── 账号/群范围：切换时更换 generation，清空旧表单、结果、确认与草稿查看器 ──
  function resetVisibleForScope() {
    ["policy", "model", "memory"].forEach(clearSection);
    clearSection("programs");
    $("#internal-error").hidden = true;
    $("#policy-form").reset();
    $("#model-form").reset();
    $("#memory-form").reset();
    $("#program-form").reset();
    ["#policy-rooms", "#model-members", "#memory-judge-chain", "#memory-draft-chain",
     "#memory-events", "#memory-jobs", "#memory-drafts", "#memory-audit", "#program-result",
     "#memory-draft-items", "#memory-review-result"].forEach(sel => {
      const el = $(sel); if (el) el.replaceChildren();
    });
    $("#policy-rooms").innerHTML = '<span class="internal-muted">读取中…</span>';
    $("#model-members").innerHTML = "";
    closeDraftReader();
    resetMemoryRuntimeNote();
    $("#program-input").value = "";
    $("#program-confirm").checked = false;
    $("#program-result").hidden = true;
    if (state.programSelected && $("#program-select")) {
      const hit = Array.from($("#program-select").options).some(o => o.value === state.programSelected);
      if (hit) $("#program-select").value = state.programSelected;
      state.programSelected = $("#program-select").value || state.programSelected;
      updateProgramSummary();
    }
    state.policy = null; state.model = null; state.memory = null;
    state.dirty = { policy: false, model: false, memory: false };
    state.busy = {};
    setBusy("policy", false); setBusy("model", false); setBusy("memory", false); setBusy("program", false);
    const run = $("#program-run"); if (run) { run.textContent = "运行注册程序"; run.disabled = false; }
    syncMemoryButtons();
  }
  function clearProgramResult() {
    const el = $("#program-result"); if (!el) return;
    el.hidden = true; el.replaceChildren();
  }
  async function chooseScope(index) {
    const item = state.scopes[index]; if (!item) return;
    state.scopeIndex = index; state.scope = item; state.gen += 1;
    Object.keys(state.tokens).forEach(k => { state.tokens[k] += 1; });
    resetVisibleForScope();
    AdminUI.setScope(item.account, item.room);
    $("#group-name").textContent = item.name;
    $("#owner").textContent = "当前账号 · " + item.owner;
    $("#mobile-group").textContent = item.name;
    $("#internal-scope-name").textContent = item.owner + " / " + item.name;
    $("#internal-scope-meta").textContent = "账号 #" + item.account + " · 群 #" + item.room + "（owner / audience 由服务端推导）";
    const query = new URLSearchParams({ account: String(item.account), room: String(item.room) });
    history.replaceState(null, "", "/internal?" + query.toString());
    $("#internal-work").hidden = true;
    $("#internal-loading").hidden = false;
    $("#internal-loading").textContent = "正在读取当前范围的内部功能设置…";
    const gen = state.gen;
    await Promise.all([loadPolicy(), loadModel(), loadMemory()]);
    if (gen !== state.gen) return;
    $("#internal-loading").hidden = true;
    $("#internal-work").hidden = false;
  }
  function hasDirty() { return state.dirty.policy || state.dirty.model || state.dirty.memory; }

  // ── W6 公开搜索策略 ──
  async function loadPolicy() {
    if (!state.scope) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.policy;
    clearSection("policy");
    try {
      const data = await api("policy_view", scopeBody());
      if (!isCurrent(gen, ticket, key, "policy")) return;
      state.policy = data.policy; state.dirty.policy = false;
      renderPolicy();
    } catch (error) {
      if (!isCurrent(gen, ticket, key, "policy")) return;
      fail("policy-error", "公开搜索策略读取失败：" + errText(error));
    }
  }
  function policyStatus(p) {
    if (p.expired) return ["已过期（不生效）", "warn"];
    if (p.enabled) return ["已启用", "good"];
    return [p.version === 0 ? "默认关闭" : "已关闭", "info"];
  }
  function renderPolicy() {
    const p = state.policy; if (!p) return;
    const v = p.value || p.defaults;
    const st = policyStatus(p);
    clearStatus("policy-state", st[0], st[1]);
    const today = p.today || {};
    const used = Object.keys(today).map(id => (id + "：" + today[id])).join(" · ");
    $("#policy-meta").textContent = "version " + p.version + " · epoch " + p.epoch + (used ? " · 今日计数 " + used : "");
    $("#policy-enabled").checked = !!v.enabled;
    $("#policy-topics").value = (v.allowed_topics || []).join("\n");
    $("#policy-denied").value = (v.denied_terms || []).join("\n");
    $("#policy-per-turn").value = v.per_turn;
    $("#policy-daily").value = v.daily;
    $("#policy-timeout").value = v.timeout_ms;
    $("#policy-cache").value = v.cache_minutes;
    $("#policy-max-chars").value = v.max_query_chars;
    $("#policy-expires").value = v.expires_at;
    const rooms = p.authorized_rooms || [];
    const selected = new Set((v.rooms || []).map(Number));
    const html = rooms.length ? rooms.map(r =>
      '<label for="policy-room-' + r.id + '"><input type="checkbox" id="policy-room-' + r.id +
      '" name="policy-room" value="' + r.id + '"' + (selected.has(Number(r.id)) ? " checked" : "") +
      '> <span>' + esc(r.name) + '</span> <small>#' + r.id + '</small></label>'
    ).join("") : '<span class="internal-muted">当前账号没有已授权且启用的群，无法启用公开搜索策略。</span>';
    $("#policy-rooms").innerHTML = html;
    const authorized = new Set(rooms.map(r => Number(r.id)));
    const stale = (v.rooms || []).filter(id => !authorized.has(Number(id)));
    $("#policy-today").textContent = (stale.length ? "注意：已保存策略含 " + stale.length + " 个当前未授权/停用的群，保存时会重新校验；" : "") +
      "授权群仅列出当前账号可用的群；今日计数来自服务端。";
    $("#policy-confirm").checked = false;
    state.dirty.policy = false;
  }
  function readIntField(id, label) {
    const raw = String($("#" + id).value || "").trim();
    if (!/^-?\d+$/.test(raw)) throw new Error(label + "必须是整数。");
    const value = Number(raw);
    if (!Number.isSafeInteger(value)) throw new Error(label + "超出整数范围。");
    return value;
  }
  function linesOf(id) {
    return String($("#" + id).value || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  }
  function collectPolicy() {
    const value = {
      enabled: $("#policy-enabled").checked,
      rooms: $$('#policy-rooms input[name="policy-room"]:checked').map(el => Number(el.value)),
      per_turn: readIntField("policy-per-turn", "每轮最多"),
      daily: readIntField("policy-daily", "每日最多"),
      timeout_ms: readIntField("policy-timeout", "单次总时限"),
      cache_minutes: readIntField("policy-cache", "缓存分钟"),
      max_query_chars: readIntField("policy-max-chars", "查询最大字数"),
      allowed_topics: linesOf("policy-topics"),
      denied_terms: linesOf("policy-denied"),
      expires_at: readIntField("policy-expires", "有效期"),
    };
    return { value, version: state.policy.version };
  }
  async function policySave(event) {
    event.preventDefault();
    if (!state.policy || state.busy.policy) return;
    clearSection("policy");
    if (!$("#policy-confirm").checked) {
      return fail("policy-error", "请先勾选确认复选框，明确按当前授权群与限制保存公开搜索策略。");
    }
    let body;
    try { body = collectPolicy(); }
    catch (error) { return fail("policy-error", error.message + " 已保留当前输入。"); }
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.policy;
    setBusy("policy", true);
    try {
      const data = await api("policy_save", scopeBody(Object.assign(body, { confirm: true })));
      if (!isCurrent(gen, ticket, key, "policy")) return;
      state.policy = data.policy; state.dirty.policy = false; renderPolicy();
      message("policy-message", data.notice || "已保存。"); toast("公开搜索策略已保存。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      const suffix = error && error.status === 409 ? " 已保留当前输入；请核对最新版本后，再决定是否重新读取并放弃编辑。" : " 已保留当前输入。";
      fail("policy-error", errText(error) + suffix);
    } finally { if (gen === state.gen) setBusy("policy", false); }
  }
  async function policyRevoke() {
    if (!state.policy || state.busy.policy) return;
    clearSection("policy");
    if (!window.confirm("确认撤销该账号的整个公开搜索策略？撤销会立即关闭策略、递增版本并清理相关缓存。")) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.policy;
    setBusy("policy", true);
    try {
      const data = await api("policy_revoke", scopeBody({ version: state.policy.version, target_room: null, confirm: true }));
      if (!isCurrent(gen, ticket, key, "policy")) return;
      state.policy = data.policy; state.dirty.policy = false; renderPolicy();
      message("policy-message", data.notice || "已撤销。"); toast("公开搜索策略已撤销。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      const suffix = error && error.status === 409 ? " 已保留当前输入；请核对最新版本后重新读取。" : "";
      fail("policy-error", errText(error) + suffix);
    } finally { if (gen === state.gen) setBusy("policy", false); }
  }
  async function policyReload() {
    if (!state.scope) return;
    if (state.dirty.policy && !window.confirm("公开搜索策略有未保存修改，确认放弃并重新读取？")) return;
    await loadPolicy();
  }

  // ── W6 模型联网兜底 ──
  async function loadModel() {
    if (!state.scope) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.model;
    clearSection("model");
    try {
      const data = await api("model_view", scopeBody());
      if (!isCurrent(gen, ticket, key, "model")) return;
      state.model = data.model; state.dirty.model = false;
      renderModel();
    } catch (error) {
      if (!isCurrent(gen, ticket, key, "model")) return;
      fail("model-error", "模型联网兜底读取失败：" + errText(error));
    }
  }
  function modelServiceHint() {
    const m = state.model; if (!m) return;
    const details = m.service_details || [];
    const known = m.known_service_names || [];
    const disabled = details.filter(x => !x.enabled).map(x => x.name);
    if (!known.length) {
      $("#model-services-hint").textContent = "当前没有已登记且启用的模型服务；成员保存会被服务端拒绝。请先在模型设置登记并启用服务。" + (disabled.length ? " 已停用：" + disabled.join("、") : "");
    } else {
      $("#model-services-hint").textContent = "可引用的已登记服务：" + known.join("、") + (disabled.length ? "（已停用、不可选：" + disabled.join("、") + "）" : "") + "。服务地址与密钥仅由服务端保存，绝不下发。";
    }
  }
  function optionsHtml(entries, selected) {
    return entries.map(([value, label]) => '<option value="' + esc(value) + '"' + (String(selected) === String(value) ? " selected" : "") + ">" + esc(label) + "</option>").join("");
  }
  function serviceOptions(current) {
    const m = state.model || {};
    const known = m.known_service_names || [];
    const entries = known.map(name => [name, name]);
    if (current && !known.includes(current)) entries.unshift([current, current + "（未登记/未启用，保存会被拒绝）"]);
    if (!current) entries.unshift(["", known.length ? "请选择已登记服务" : "未登记可用服务"]);
    return optionsHtml(entries, current || "");
  }
  function protocolOptions(current) {
    return optionsHtml(["", "openai_chat_web_search_options", "openai_responses_web_search"].map(v => [v, protocolLabels[v]]), current || "");
  }
  function capabilityOptions(current) {
    return optionsHtml(Object.keys(capabilityLabels).map(v => [v, capabilityLabels[v]]), current || "unknown");
  }
  function modelMemberHtml(row, index) {
    const uid = ++state.modelRowSeq;
    const prefix = "model-m-" + uid + "-";
    return '<div class="internal-member" data-model-row="' + uid + '">' +
      '<div class="internal-member-head"><strong>成员 ' + (index + 1) + '</strong><small>实测：未探测 · 能力仅来自配置声明</small>' +
      '<button type="button" class="btn" data-remove-model>移除此成员</button></div>' +
      '<div class="internal-grid">' +
      '<label for="' + prefix + 'name">成员名称（唯一）<input id="' + prefix + 'name" data-field="name" maxlength="40" autocomplete="off" value="' + esc(row.name || "") + '"></label>' +
      '<label for="' + prefix + 'service">已登记服务名<select id="' + prefix + 'service" data-field="service">' + serviceOptions(row.service || "") + '</select></label>' +
      '<label for="' + prefix + 'model">模型 ID<input id="' + prefix + 'model" data-field="model" maxlength="180" autocomplete="off" value="' + esc(row.model || "") + '"></label>' +
      '<label for="' + prefix + 'protocol">联网协议<select id="' + prefix + 'protocol" data-field="protocol">' + protocolOptions(row.protocol || "") + '</select></label>' +
      '<label for="' + prefix + 'capability">配置能力记录<select id="' + prefix + 'capability" data-field="capability">' + capabilityOptions(row.capability || "unknown") + '</select></label>' +
      '<label for="' + prefix + 'timeout">单成员超时（秒）<input type="number" id="' + prefix + 'timeout" data-field="timeout" min="1" max="120" step="1" inputmode="numeric" value="' + esc(row.timeout == null ? 20 : row.timeout) + '"></label>' +
      '</div><div class="internal-actions"><button type="button" class="btn" data-model-capability>仅记录该成员能力</button><span class="internal-hint">不发送网络请求；仅写回上述协议与能力声明。</span></div></div>';
  }
  function renderModel() {
    const m = state.model; if (!m) return;
    clearStatus("model-state", m.enabled ? "已启用" : (m.version === 0 ? "默认关闭" : "已关闭"), m.enabled ? "good" : "info");
    $("#model-meta").textContent = "version " + m.version + " · epoch " + m.epoch;
    const v = m.value || m.defaults;
    $("#model-enabled").checked = !!v.enabled;
    $("#model-total").value = v.total_timeout_ms;
    modelServiceHint();
    state.modelRowSeq += 1;
    $("#model-members").innerHTML = (v.members || []).map((row, i) => modelMemberHtml(row, i)).join("") ||
      '<div class="internal-member-empty">尚未配置模型成员。可点击下方按钮添加；启用前至少需要一个成员。</div>';
    state.dirty.model = false;
    refreshModelCapabilityButtons();
  }
  function modelRows() { return $$("#model-members .internal-member"); }
  function renumberModelRows() {
    modelRows().forEach((row, index) => { const label = row.querySelector(".internal-member-head strong"); if (label) label.textContent = "成员 " + (index + 1); });
  }
  function refreshModelCapabilityButtons() {
    if (!state.model) return;
    const saved = new Set(((state.model.value || {}).members || []).map(m => m.name));
    $$("#model-members [data-model-capability]").forEach(btn => {
      const row = btn.closest(".internal-member");
      const name = row ? String((row.querySelector('[data-field="name"]') || {}).value || "").trim() : "";
      const ok = !state.dirty.model && saved.has(name);
      btn.disabled = !ok;
      btn.title = ok ? "仅将当前协议与能力声明写回该已保存成员，不发起探测。" : "请先保存整表，且成员名称需与已保存成员一致；存在未保存修改时不可单独写回。";
    });
  }
  function addModelMember() {
    if (!state.model) return;
    if (modelRows().length >= 6) { fail("model-error", "最多配置 6 个模型成员。"); return; }
    const empty = $("#model-members .internal-member-empty");
    if (empty) empty.remove();
    const known = state.model.known_service_names || [];
    const row = { name: "", service: known[0] || "", model: "", protocol: "", capability: "unknown", timeout: 20 };
    const holder = document.createElement("div");
    holder.innerHTML = modelMemberHtml(row, modelRows().length);
    const el = holder.firstElementChild;
    $("#model-members").appendChild(el);
    state.dirty.model = true; refreshModelCapabilityButtons();
    const first = el.querySelector("input,select"); if (first) first.focus();
  }
  function collectModel() {
    const members = modelRows().map(row => {
      const get = field => row.querySelector('[data-field="' + field + '"]');
      const timeoutRaw = String((get("timeout") || {}).value || "").trim();
      if (!/^\d+$/.test(timeoutRaw)) throw new Error("单成员超时必须是整数秒。");
      return {
        name: String((get("name") || {}).value || ""),
        service: String((get("service") || {}).value || ""),
        model: String((get("model") || {}).value || ""),
        protocol: String((get("protocol") || {}).value || ""),
        capability: String((get("capability") || {}).value || "unknown"),
        timeout: Number(timeoutRaw),
      };
    });
    return { enabled: $("#model-enabled").checked, members, total_timeout_ms: readIntField("model-total", "整条兜底链总时限") };
  }
  async function modelSave(event) {
    event.preventDefault();
    if (!state.model || state.busy.model) return;
    clearSection("model");
    let value;
    try { value = collectModel(); } catch (error) { return fail("model-error", error.message + " 已保留当前输入。"); }
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.model;
    setBusy("model", true);
    try {
      const data = await api("model_save", scopeBody({ version: state.model.version, value, confirm: true }));
      if (!isCurrent(gen, ticket, key, "model")) return;
      state.model = data.model; state.dirty.model = false; renderModel();
      message("model-message", data.notice || "已保存。"); toast("模型联网兜底配置已保存。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      const suffix = error && error.status === 409 ? " 已保留当前输入；请核对最新版本后决定是否重新读取。" : " 已保留当前输入。";
      fail("model-error", errText(error) + suffix);
    } finally { if (gen === state.gen) setBusy("model", false); }
  }
  async function modelSetCapability(button) {
    if (!state.model || state.busy.model || state.dirty.model) return;
    const row = button.closest(".internal-member"); if (!row) return;
    const get = field => row.querySelector('[data-field="' + field + '"]');
    const name = String((get("name") || {}).value || "").trim();
    const capability = String((get("capability") || {}).value || "unknown");
    const protocol = String((get("protocol") || {}).value || "");
    clearSection("model");
    if (!name) return fail("model-error", "请填写成员名称。");
    if (!window.confirm("仅记录成员「" + name + "」的协议与能力声明？不会发送任何网络探测请求。")) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.model;
    setBusy("model", true);
    try {
      const data = await api("model_set_capability", scopeBody({ version: state.model.version, name, capability, protocol, confirm: true }));
      if (!isCurrent(gen, ticket, key, "model")) return;
      state.model = data.model; state.dirty.model = false; renderModel();
      message("model-message", data.notice || "能力声明已记录。"); toast("能力声明已记录，未进行实测。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      fail("model-error", errText(error) + " 已保留当前表单输入。");
    } finally { if (gen === state.gen) setBusy("model", false); }
  }
  async function modelReload() {
    if (state.dirty.model && !window.confirm("模型联网兜底有未保存修改，确认放弃并重新读取？")) return;
    await loadModel();
  }

  // ── W7 记忆工作稿：只读查看、逐项预览/再核对与显式单项送审（不提供直接批准） ──
  function safeNonNegInt(value) { return Number.isSafeInteger(value) && value >= 0 ? value : null; }
  function safeInboxUrl(value) { return typeof value === "string" && /^\/inbox\/[0-9]+$/.test(value) ? value : null; }
  function displayValue(value) {
    if (value === null || value === undefined) return "（空）";
    if (typeof value === "string") return value;
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    try { return JSON.stringify(value); } catch (error) { return String(value); }
  }
  function fieldsBlock(value, emptyText) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return '<p class="internal-hint">' + esc(emptyText) + '</p>';
    const keys = Object.keys(value);
    if (!keys.length) return '<p class="internal-hint">' + esc(emptyText) + '</p>';
    return '<dl class="internal-diff">' + keys.map(key => '<dt>' + esc(key) + '</dt><dd>' + esc(displayValue(value[key])) + '</dd>').join("") + '</dl>';
  }
  function listBlock(values, emptyText) {
    const rows = Array.isArray(values) ? values : [];
    if (!rows.length) return '<p class="internal-hint">' + esc(emptyText) + '</p>';
    return '<ul class="internal-review-list">' + rows.map(value => '<li>' + esc(displayValue(value)) + '</li>').join("") + '</ul>';
  }
  function draftStatusText(status) { return draftStatusLabels[status] || (typeof status === "string" && status ? status : "状态未返回"); }
  function reviewStatusText(status) { return reviewStatusLabels[status] || (typeof status === "string" && status ? status : "待核对"); }
  function trialStatusText(status) { return trialStatusLabels[status] || (typeof status === "string" && status ? status : "未返回状态"); }
  function countsFrom(data) {
    return {
      submitted_count: safeNonNegInt(data && data.submitted_count),
      pending_count: safeNonNegInt(data && data.pending_count),
      approved_count: safeNonNegInt(data && data.approved_count),
    };
  }
  function isAuthLoss(error) {
    return !!(error && (error.status === 401 || error.status === 403));
  }
  function sameReceiptScope(raw) {
    return !!(state.scope && raw && typeof raw === "object"
      && raw.account === state.scope.account && raw.room === state.scope.room);
  }
  function previewReceiptMatches(data, draftId, itemIndex) {
    if (!data || typeof data !== "object" || !sameReceiptScope(data.scope)) return false;
    if (!data.draft || typeof data.draft !== "object" || data.draft.id !== draftId) return false;
    if (!data.item || typeof data.item !== "object" || data.item.index !== itemIndex) return false;
    return true;
  }
  function submitReceiptMatches(data, review) {
    if (!data || typeof data !== "object" || !review || !state.scope || !state.draft) return false;
    if (review.draftId !== state.draft.id || !sameReceiptScope(data.scope)) return false;
    if (!data.draft || typeof data.draft !== "object" || data.draft.id !== review.draftId) return false;
    if (!data.item || typeof data.item !== "object" || data.item.index !== review.itemIndex) return false;
    return true;
  }
  function resetMemoryRuntimeNote() {
    const badge = $("#memory-worker-state");
    if (badge) { badge.textContent = "后台状态读取中"; badge.className = "console-small"; }
    const note = $("#memory-runtime-note");
    if (note) {
      note.className = "callout internal-callout internal-worker-note";
      note.innerHTML = '<strong>后台记忆工作者：正在读取实际启停与有限诊断…</strong> 读取后显示 worker 状态与独立用量口径，不猜测运行或零用量。';
    }
  }
  function clearReviewPanel() {
    const result = $("#memory-review-result"); if (result) result.replaceChildren();
    const outcome = $("#memory-review-outcome"); if (outcome) { outcome.hidden = true; outcome.replaceChildren(); }
    const actions = $("#memory-review-actions"); if (actions) actions.hidden = true;
    const checkbox = $("#memory-review-confirm"); if (checkbox) checkbox.checked = false;
    const ready = $("#memory-review-ready"); if (ready) { ready.hidden = true; ready.textContent = ""; }
    const panel = $("#memory-review-panel"); if (panel) panel.hidden = true;
    const heading = $("#memory-review-heading"); if (heading) heading.textContent = "逐项预览与核对";
  }
  function closeDraftReader() {
    state.tokens.draft += 1; state.tokens.review += 1; state.tokens.reviewSubmit += 1;
    state.draft = null; state.draftItems = []; state.reviewItems = [];
    state.draftCounts = { submitted_count: null, pending_count: null, approved_count: null };
    state.review = null;
    state.busy.preview = false; state.busy.submit = false;
    const reader = $("#memory-draft-reader"); if (reader) reader.hidden = true;
    const pre = $("#memory-draft-pre"); if (pre) pre.textContent = "";
    const items = $("#memory-draft-items"); if (items) items.replaceChildren();
    const meta = $("#memory-draft-meta"); if (meta) meta.textContent = "";
    const title = $("#memory-draft-title"); if (title) title.textContent = "只读工作稿与证据来源";
    const notice = $("#memory-draft-notice"); if (notice) notice.textContent = "只读工作稿，逐项关联状态以服务端审批结果为准；查看不会送审。";
    clearReviewPanel();
    syncReviewButtons();
  }
  function clearMemoryAfterAuthLoss() {
    closeDraftReader();
    state.memory = null;
    ["memory-events", "memory-jobs", "memory-drafts", "memory-audit", "memory-counts", "memory-meta", "memory-state"].forEach(id => {
      const el = $("#" + id); if (el) el.replaceChildren();
    });
    const stateEl = $("#memory-state"); if (stateEl) stateEl.className = "console-small";
  }
  function invalidateReview() {
    state.tokens.review += 1; state.tokens.reviewSubmit += 1;
    state.review = null;
    state.busy.preview = false; state.busy.submit = false;
    clearReviewPanel();
    syncReviewButtons();
  }
  function syncReviewButtons() {
    const pendingDraft = !!(state.draft && state.draft.status === "pending_review");
    const previewBusy = !!state.busy.preview, submitBusy = !!state.busy.submit;
    const items = $("#memory-draft-items");
    if (items) items.querySelectorAll("[data-memory-review-item]").forEach(btn => { btn.disabled = !pendingDraft || previewBusy || submitBusy; });
    const r = state.review;
    const active = !!(pendingDraft && r && r.ready === true && r.submitted !== true && !previewBusy && !submitBusy);
    const checkbox = $("#memory-review-confirm"), submit = $("#memory-review-submit");
    if (checkbox) checkbox.disabled = !active;
    if (submit) submit.disabled = !(active && checkbox && checkbox.checked === true);
    const hint = $("#memory-review-hint");
    if (hint) {
      if (r && r.submitted === true) hint.textContent = "本次已提交；后续以服务端逐项关联状态与收件箱人工审批结果为准。";
      else if (submitBusy) hint.textContent = "正在送审，请稍候…";
      else if (previewBusy) hint.textContent = "正在核验该条…";
      else if (r && r.ready !== true) hint.textContent = "隔离试查未评分，仅可查看，不能送审。";
      else if (r && r.ready === true && !(checkbox && checkbox.checked)) hint.textContent = "请先逐项核对上述预览并勾选确认，按钮才可用。";
      else if (r && r.ready === true) hint.textContent = "仅将本项生成待审提案，不直接批准，也不写正式对象。";
      else hint.textContent = "";
    }
  }
  // ── W7 回复后的记忆工作稿 ──
  async function loadMemory() {
    if (!state.scope) return;
    closeDraftReader();
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.memory;
    clearSection("memory");
    try {
      const data = await api("memory_view", scopeBody());
      if (!isCurrent(gen, ticket, key, "memory")) return;
      state.memory = data.memory; state.dirty.memory = false;
      renderMemory();
    } catch (error) {
      if (!isCurrent(gen, ticket, key, "memory")) return;
      if (isAuthLoss(error)) {
        clearMemoryAfterAuthLoss();
        fail("memory-error", "记忆工作稿读取失败：" + errText(error) + " 已清除本页显示的稿件、核对内容与原话列表。");
        return;
      }
      const badge = $("#memory-worker-state"); if (badge) { badge.textContent = "后台状态未取得"; badge.className = "console-small bad"; }
      const note = $("#memory-runtime-note"); if (note) note.textContent = "后台记忆工作者状态读取失败：不能据此判断是否在运行，也不能视为没有模型调用或用量。";
      fail("memory-error", "记忆工作稿读取失败：" + errText(error));
    }
  }
  function memoryChainRows(stage) { return $$("#memory-" + stage + "-chain .internal-member"); }
  function memoryChainRowHtml(stage, row, index, known, details) {
    const uid = ++state.modelRowSeq;
    const prefix = "memory-" + stage + "-" + uid + "-";
    const provider = row.provider || "";
    const knownList = known || [];
    const entries = knownList.map(name => [name, name]);
    if (provider && !knownList.includes(provider)) entries.unshift([provider, provider + "（未登记/未启用，仅显示；保存会被拒绝）"]);
    if (!provider) entries.unshift(["", knownList.length ? "请选择已登记服务" : "未登记可用服务"]);
    const suggestions = [];
    (details || []).forEach(item => { if (item.name === provider && item.enabled) (item.models || []).forEach(m => suggestions.push(m)); });
    return '<div class="internal-member" data-memory-row="' + uid + '">' +
      '<div class="internal-member-head"><strong>' + esc(stage) + ' 位置 ' + (index + 1) + '</strong><small>连通性未实测 · 仅配置声明，由后台工作者按实际状态执行</small>' +
      '<button type="button" class="btn" data-remove-memory="' + stage + '">移除此位置</button></div>' +
      '<div class="internal-grid">' +
      '<label for="' + prefix + 'provider">模型服务（已登记）<select id="' + prefix + 'provider" data-field="provider">' + optionsHtml(entries, provider) + '</select></label>' +
      '<label for="' + prefix + 'model">模型 ID<input id="' + prefix + 'model" data-field="model" maxlength="160" autocomplete="off" value="' + esc(row.model || "") + '"' + (suggestions.length ? ' title="可参考已登记服务的模型 ID：' + esc(suggestions.join("、")) + '"' : "") + '></label>' +
      '<label for="' + prefix + 'timeout">单次超时（毫秒，100–600000）<input type="number" id="' + prefix + 'timeout" data-field="timeout_ms" min="100" max="600000" step="100" inputmode="numeric" value="' + esc(row.timeout_ms == null ? 30000 : row.timeout_ms) + '"></label>' +
      '</div></div>';
  }
  function memoryChainDefaults(known, details) {
    let provider = known.length ? known[0] : "";
    let model = "";
    if (provider) {
      const item = (details || []).find(x => x.name === provider);
      if (item && item.models && item.models.length) model = item.models[0];
    }
    return { provider, model, timeout_ms: 30000 };
  }
  function renderMemoryHeader() {
    const m = state.memory; if (!m) return;
    const st = m.status || {};
    const label = !st.enabled ? (st.configured ? "已关闭" : "默认关闭") : (st.paused ? "已暂停" : "已启用");
    const cls = !st.enabled ? "info" : (st.paused ? "warn" : "good");
    clearStatus("memory-state", label, cls);
    const counts = st.counts || {};
    const countText = Object.keys(counts).map(k => (statusLabels[k] || k) + " " + counts[k]).join(" · ");
    $("#memory-meta").textContent = "revision " + st.revision + " · 待审稿 " + (st.pending_review || 0) + (countText ? " · " + countText : "");
    renderMemoryRuntimeNote();
  }
  function renderMemoryRuntimeNote() {
    const m = state.memory; const note = $("#memory-runtime-note"); if (!note || !m) return;
    const w = m.worker && typeof m.worker === "object" ? m.worker : null;
    const rt = m.model_runtime && typeof m.model_runtime === "object" ? m.model_runtime : {};
    let badgeText = "后台状态未返回", badgeCls = "warn";
    if (w) { if (w.available !== true) { badgeText = "后台未提供"; badgeCls = "bad"; } else if (w.running === true) { badgeText = "后台运行中"; badgeCls = "good"; } else { badgeText = "后台未运行"; badgeCls = "warn"; } }
    const badge = $("#memory-worker-state");
    if (badge) { badge.textContent = badgeText; badge.className = "console-small " + badgeCls; }
    const parts = [];
    if (!w) parts.push('<p><strong>后台记忆工作者：状态未返回。</strong> 不能据此声称后台正在运行，也不能视为没有模型调用或用量。</p>');
    else if (w.available !== true) parts.push('<p><strong>后台记忆工作者：当前进程未提供（不可用）。</strong> 未运行时队列不会自动消费；本页的读取、预览与送审也不会直接调用模型。</p>');
    else if (w.running === true) parts.push('<p><strong>后台记忆工作者：运行中。</strong> 正按本群已保存并启用的模型链在后台消费记忆队列；这里仅显示实际启停，不代表已做模型连通性实测。</p>');
    else parts.push('<p><strong>后台记忆工作者：已提供但当前未运行。</strong> 队列不会因此自动执行；可能尚未启动后台任务或已关闭。已保存设置与任务记录仍可查看。</p>');
    if (w) {
      const diag = [];
      if (typeof w.warning === "string" && w.warning) diag.push("警告 " + w.warning);
      const errs = safeNonNegInt(w.errors), cycles = safeNonNegInt(w.cycles), processed = safeNonNegInt(w.processed);
      if (errs != null) diag.push("累计错误 " + errs + " 次");
      if (cycles != null) diag.push("已循环 " + cycles + " 次");
      if (processed != null) diag.push("已处理 " + processed + " 条");
      if (diag.length) parts.push('<p class="internal-hint">后台有限诊断：' + esc(diag.join(" · ")) + "。</p>");
      const rec = w.reconcile && typeof w.reconcile === "object" ? w.reconcile : null;
      if (rec) {
        const rp = [];
        if (typeof rec.status === "string" && rec.status) rp.push("状态 " + rec.status);
        if (typeof rec.reason === "string" && rec.reason) rp.push("原因 " + rec.reason);
        const labels = { scanned: "已扫", recorded: "已记录", queued: "已入队" };
        ["scanned", "recorded", "queued"].forEach(k => { const v = safeNonNegInt(rec[k]); if (v != null) rp.push(labels[k] + " " + v); });
        if (rp.length) parts.push('<p class="internal-hint">启动/周期补偿扫描：' + esc(rp.join(" · ")) + "。</p>");
      }
    }
    const measured = rt.measured_probe === true;
    parts.push('<p class="internal-usage-note"><strong>独立用量说明：</strong>本页的读取、预览核验、单项送审和重试入队都不会直接调用模型；预览只做隔离试查。模型调用与 token 用量仅由后台工作者实际消费时按已配置模型链产生，本页不估算、不补零。连通性实测：' + (measured ? "已标记实测" : "未做实测") + "（与后台启停分开显示，互不代替）。</p>");
    note.className = "callout internal-callout internal-worker-note" + (badgeCls === "good" ? " is-running" : "");
    note.innerHTML = parts.join("");
  }
  function syncMemoryButtons() {
    const st = state.memory && state.memory.status || {};
    const locked = !!state.dirty.memory || !!state.busy.memory;
    setDisabled($("#memory-pause"), !st.enabled || !!st.paused || locked);
    setDisabled($("#memory-resume"), !st.enabled || !st.paused || locked);
    setBusy("memory", !!state.busy.memory);
    if (state.dirty.memory && state.memory && state.memory.status && state.memory.status.enabled) {
      $("#memory-channel-hint").textContent = "模型链只可选择已登记且启用的服务。有未保存修改时暂停/恢复不可用；请先保存或重新读取。";
    }
  }
  function renderMemoryForm() {
    const m = state.memory; if (!m) return;
    const st = m.status || {};
    const p = st.params || {};
    const known = m.known_service_names || [];
    $("#memory-enabled").checked = !!st.enabled;
    $("#memory-rules").value = st.rules || "";
    $("#memory-temperature").value = p.temperature;
    $("#memory-max-output").value = p.max_output_tokens;
    $("#memory-context").value = p.context_messages;
    $("#memory-max-items").value = p.max_items;
    $("#memory-max-evidence").value = p.max_evidence;
    $("#memory-judge-prompt").value = p.judge_prompt || "";
    $("#memory-draft-prompt").value = p.draft_prompt || "";
    let chains = st.chains || {};
    if (!st.configured) {
      const defaults = { judge: [memoryChainDefaults(known, m.service_details)], draft: [memoryChainDefaults(known, m.service_details)] };
      chains = defaults;
      $("#memory-channel-hint").textContent = known.length
        ? "本群默认关闭。编辑区已预选首个已登记服务名作为起点，模型 ID 与超时可修改；保存设置前请核对，尚未提交任何配置。"
        : "本群默认关闭。当前账号没有已登记且启用的模型服务，无法保存可执行的模型链；请先在“模型设置”登记或启用服务。仍可查看事件、任务和草稿。";
    } else {
      $("#memory-channel-hint").textContent = known.length
        ? "两阶段模型链仅可选择已登记且启用的服务；模型 ID 与超时按 W7 normalize 校验。已有链中的未登记服务会标出，保存前需更正。"
        : "当前账号没有已登记且启用的模型服务；如已有链引用未登记服务，保存会被服务端拒绝。";
    }
    ["judge", "draft"].forEach(stage => {
      const rows = Array.isArray(chains[stage]) ? chains[stage] : [];
      $("#memory-" + stage + "-chain").innerHTML = rows.map((row, i) => memoryChainRowHtml(stage, row, i, known, m.service_details)).join("") ||
        '<div class="internal-member-empty">' + stage + ' 阶段至少需要一个模型位置。</div>';
    });
    state.dirty.memory = false;
    syncMemoryButtons();
  }
  function memoryListEmpty(text) { return '<div class="internal-empty">' + esc(text) + '</div>'; }
  function renderMemoryLists() {
    const m = state.memory; if (!m) return;
    const st = m.status || {};
    $("#memory-counts").textContent = "已确认覆盖 " + (m.coverage && m.coverage.covered != null ? m.coverage.covered : 0) + " / " + (m.coverage && m.coverage.total_confirmed != null ? m.coverage.total_confirmed : 0) + " 轮";
    const events = m.events || [];
    $("#memory-events").innerHTML = events.length ? events.map(e =>
      '<article class="internal-item"><div class="internal-item-head"><span class="internal-tag info">事件</span><code>' + esc(e.event_id) + '</code></div>' +
      '<p>轮次 #' + esc(e.turn_id) + ' · 版本 ' + esc(e.version) + ' · 已确认分段 ' + esc(e.part_count) + ' · 完成 ' + esc(date(e.completed_ms)) + '</p>' +
      '<small>记录于 ' + esc(e.created_ms ? date(new Date(Number(e.created_ms)).toISOString()) : "—") + (e.trace_id ? ' · trace ' + esc(e.trace_id) : "") + '</small></article>'
    ).join("") : memoryListEmpty("尚无可靠成功回执事件。默认关闭或仅部分确认时不会产生事件。");
    const jobs = m.jobs || [];
    const canRetryState = !!st.enabled && !st.paused;
    $("#memory-jobs").innerHTML = jobs.length ? jobs.map(j => {
      const cls = j.status === "failed" ? "bad" : j.status === "completed" ? "good" : j.status === "queued" || j.status === "running" ? "info" : "warn";
      const retry = retryable.has(j.status) && canRetryState ? '<button type="button" class="btn" data-memory-retry="' + esc(j.event_id) + '">重试（仅入队）</button>' : "";
      return '<article class="internal-item"><div class="internal-item-head"><span class="internal-tag ' + cls + '">' + esc(statusLabels[j.status] || j.status) + '</span><code>' + esc(j.event_id) + '</code></div>' +
        '<p>轮次 #' + esc(j.turn_id) + ' · 尝试 ' + esc(j.attempts) + ' 次 · 原因 ' + esc(j.reason || "—") + (j.draft_id ? ' · 稿件 ' + esc(j.draft_id) : "") + '</p>' +
        (j.last_error ? '<p>最近错误：' + esc(j.last_error) + '</p>' : "") +
        '<div class="internal-item-head">' + retry + '</div></article>';
    }).join("") : memoryListEmpty("尚无记忆任务。只有完整 confirmed 回执且功能开启后才会入队。");
    const drafts = m.drafts || [];
    $("#memory-drafts").innerHTML = drafts.length ? drafts.map((d, i) => {
      const cls = d.status === "pending_review" ? "warn" : "bad";
      const reasonId = "memory-supersede-reason-" + i;
      return '<article class="internal-item"><div class="internal-item-head"><span class="internal-tag ' + cls + '">' + esc(statusLabels[d.status] || d.status) + '</span><code>' + esc(d.id) + '</code><span class="internal-muted">' + esc(d.item_count) + ' 个候选</span></div>' +
        '<p>事件 ' + esc(d.event_id) + ' · 轮次 #' + esc(d.turn_id) + ' · 修订 ' + esc(d.revision) + ' · 更新 ' + esc(date(new Date(Number(d.updated_ms)).toISOString())) + (d.reason ? ' · 原因 ' + esc(d.reason) : "") + '</p>' +
        '<div class="internal-actions"><button type="button" class="btn" data-memory-draft-view="' + esc(d.id) + '">只读查看草稿与证据</button></div>' +
        (d.status === "pending_review" ? '<details class="internal-supersede"><summary>覆盖此工作稿（人工置为 superseded）</summary><form data-memory-supersede="' + esc(d.id) + '"><label for="' + reasonId + '">覆盖原因（1–500 字，必填）</label><textarea id="' + reasonId + '" data-supersede-reason rows="2" maxlength="500" required></textarea><button type="submit" class="btn internal-danger">确认覆盖，保留原稿</button></form></details>' : "") +
        '</article>';
    }).join("") : memoryListEmpty("尚无记忆工作稿。逐项预览并明确确认只会生成待审提案，不会直接写正式 objects。");
    const audit = m.audit || [];
    $("#memory-audit").innerHTML = audit.length ? audit.map(a =>
      '<div class="internal-item"><div class="internal-item-head"><span class="internal-tag">' + esc(a.action) + '</span><code>' + esc(a.subject) + '</code><small>' + esc(date(new Date(Number(a.at_ms)).toISOString())) + '</small></div>' +
      (a.detail && Object.keys(a.detail).length ? '<pre>' + esc(JSON.stringify(a.detail, null, 2)) + '</pre>' : "") + '</div>'
    ).join("") : memoryListEmpty("尚无审计记录。");
  }
  function renderMemory() {
    if (!state.memory) return;
    renderMemoryHeader();
    renderMemoryForm();
    renderMemoryLists();
  }
  function collectMemory() {
    const st = state.memory.status || {};
    const temperatureRaw = String($("#memory-temperature").value || "").trim();
    const temperature = Number(temperatureRaw);
    if (!temperatureRaw || !Number.isFinite(temperature) || temperature < 0 || temperature > 2) throw new Error("温度必须是 0 到 2 的数值。");
    const params = {
      temperature,
      max_output_tokens: readIntField("memory-max-output", "最大输出 tokens"),
      context_messages: readIntField("memory-context", "上下文消息数"),
      max_items: readIntField("memory-max-items", "最多候选"),
      max_evidence: readIntField("memory-max-evidence", "每条最多证据"),
      judge_prompt: String($("#memory-judge-prompt").value || ""),
      draft_prompt: String($("#memory-draft-prompt").value || ""),
    };
    const chains = { judge: [], draft: [] };
    ["judge", "draft"].forEach(stage => {
      memoryChainRows(stage).forEach(row => {
        const get = field => row.querySelector('[data-field="' + field + '"]');
        const timeoutRaw = String((get("timeout_ms") || {}).value || "").trim();
        if (!/^\d+$/.test(timeoutRaw)) throw new Error(stage + " 阶段的超时必须是整数毫秒。");
        chains[stage].push({
          provider: String((get("provider") || {}).value || ""),
          model: String((get("model") || {}).value || ""),
          timeout_ms: Number(timeoutRaw),
        });
      });
    });
    return {
      revision: st.revision,
      enabled: $("#memory-enabled").checked,
      paused: !!st.paused,
      rules: String($("#memory-rules").value || ""),
      params, chains,
    };
  }
  function addMemoryRow(stage) {
    if (!state.memory || state.busy.memory) return;
    if (memoryChainRows(stage).length >= 5) { fail("memory-error", stage + " 阶段最多 5 个模型位置。"); return; }
    const holder = $("#memory-" + stage + "-chain");
    const empty = holder.querySelector(".internal-member-empty"); if (empty) empty.remove();
    const known = state.memory.known_service_names || [];
    const row = memoryChainDefaults(known, state.memory.service_details);
    const wrap = document.createElement("div");
    wrap.innerHTML = memoryChainRowHtml(stage, row, memoryChainRows(stage).length, known, state.memory.service_details);
    const el = wrap.firstElementChild; holder.appendChild(el);
    markDirty("memory");
    const first = el.querySelector("input,select"); if (first) first.focus();
  }
  function renumberMemoryRows(stage) {
    memoryChainRows(stage).forEach((row, index) => {
      const label = row.querySelector(".internal-member-head strong"); if (label) label.textContent = stage + " 位置 " + (index + 1);
    });
  }
  async function memorySave(event) {
    event.preventDefault();
    if (!state.memory || state.busy.memory) return;
    clearSection("memory");
    let body;
    try { body = collectMemory(); } catch (error) { return fail("memory-error", error.message + " 已保留当前输入。"); }
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.memory;
    setBusy("memory", true);
    try {
      const data = await api("memory_save", scopeBody(Object.assign(body, { confirm: true })));
      if (!isCurrent(gen, ticket, key, "memory")) return;
      state.memory = data.memory; state.dirty.memory = false; closeDraftReader(); renderMemory();
      message("memory-message", data.notice || "已保存。"); toast(data.changed ? "本群记忆工作稿设置已保存。" : "设置未变化。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      if (isAuthLoss(error)) {
        if (state.tokens.memory !== ticket) return;
        clearMemoryAfterAuthLoss();
        fail("memory-error", errText(error) + " 已清除本页显示的稿件、核对内容与原话列表；未保存的表单输入已保留。");
        return;
      }
      const suffix = error && error.status === 409 ? " 已保留当前输入；请核对最新设置后再决定是否重新读取。" : " 已保留当前输入。";
      fail("memory-error", errText(error) + suffix);
    } finally { if (gen === state.gen) { setBusy("memory", false); syncMemoryButtons(); } }
  }
  async function memoryPause(paused) {
    if (!state.memory || state.busy.memory || state.dirty.memory) return;
    clearSection("memory");
    if (!window.confirm(paused ? "确认暂停本群后续记忆任务？已入队任务保留，暂停期间重试不可用。" : "确认恢复本群记忆任务处理？是否及何时执行由后台记忆工作者的实际运行状态决定；本次点击不直接调用模型。")) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.memory;
    state.busy.memory = true; syncMemoryButtons();
    try {
      const data = await api("memory_set_paused", scopeBody({ paused, confirm: true }));
      if (!isCurrent(gen, ticket, key, "memory")) return;
      state.memory = data.memory; invalidateReview(); renderMemoryHeader(); renderMemoryLists(); syncMemoryButtons();
      message("memory-message", data.notice || "已更新暂停状态。"); toast(paused ? "已暂停；已入队任务保留。" : "已恢复；是否执行由后台工作者实际状态决定。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      if (isAuthLoss(error)) {
        if (state.tokens.memory !== ticket) return;
        clearMemoryAfterAuthLoss();
        fail("memory-error", errText(error) + " 已清除本页显示的稿件、核对内容与原话列表；已保留当前表单输入。");
        return;
      }
      fail("memory-error", errText(error) + " 已保留当前表单输入。");
    } finally { if (gen === state.gen) { state.busy.memory = false; syncMemoryButtons(); } }
  }
  async function memoryRetry(eventId, button) {
    if (!state.memory || state.busy.memory) return;
    clearSection("memory");
    if (!window.confirm("确认重试该记忆任务？只会重新入队；是否执行及是否生成工作稿由后台记忆工作者按当前配置与实际运行状态决定。")) return;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.memory;
    setDisabled(button, true);
    try {
      const data = await api("memory_retry", scopeBody({ event_id: eventId, confirm: true }));
      if (!isCurrent(gen, ticket, key, "memory")) return;
      state.memory = data.memory; invalidateReview(); renderMemoryHeader(); renderMemoryLists(); syncMemoryButtons();
      message("memory-message", data.notice || "已重新入队；本次点击不直接调用模型，由后台工作者按实际状态处理。"); toast("已重新入队；本次点击不直接调用模型。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      if (isAuthLoss(error)) {
        if (state.tokens.memory !== ticket) return;
        clearMemoryAfterAuthLoss();
        fail("memory-error", errText(error) + " 已清除本页显示的稿件、核对内容与原话列表；已保留当前表单输入。");
        return;
      }
      fail("memory-error", errText(error) + " 表单输入已保留。");
      if (button) setDisabled(button, false);
    }
  }
  async function memorySupersede(form) {
    if (!state.memory || state.busy.memory) return;
    clearSection("memory");
    const draftId = form.getAttribute("data-memory-supersede") || "";
    const reasonEl = form.querySelector("[data-supersede-reason]");
    const reason = reasonEl ? String(reasonEl.value || "").trim() : "";
    if (!reason) { if (reasonEl) reasonEl.focus(); return fail("memory-error", "请填写覆盖原因后再确认。"); }
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.memory;
    const button = form.querySelector('button[type="submit"]'); setDisabled(button, true);
    try {
      const data = await api("memory_supersede", scopeBody({ draft_id: draftId, reason, confirm: true }));
      if (!isCurrent(gen, ticket, key, "memory")) return;
      state.memory = data.memory; closeDraftReader(); renderMemoryHeader(); renderMemoryLists(); syncMemoryButtons();
      message("memory-message", data.notice || "原稿已覆盖。"); toast("工作稿已标记为 superseded，原稿保留。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey()) return;
      if (isAuthLoss(error)) {
        if (state.tokens.memory !== ticket) return;
        clearMemoryAfterAuthLoss();
        fail("memory-error", errText(error) + " 已清除本页显示的稿件、核对内容与原话列表；已保留当前输入。");
        return;
      }
      fail("memory-error", errText(error) + " 已保留当前输入。");
      setDisabled(button, false);
    }
  }
  function itemLabelFromReview(item, index) {
    if (!item || typeof item !== "object") return "条目 " + (index + 1);
    const action = reviewActionLabels[item.action] || (typeof item.action === "string" && item.action ? item.action : "条目");
    const kind = reviewKindLabels[item.kind] || (typeof item.kind === "string" ? item.kind : "");
    const fields = item.fields && typeof item.fields === "object" && !Array.isArray(item.fields) ? item.fields : {};
    const values = Object.keys(fields).slice(0, 2).map(key => displayValue(fields[key])).filter(value => value && value !== "（空）");
    return action + (kind ? "（" + kind + "）" : "") + (values.length ? "：" + values.join(" / ") : "");
  }
  function renderDraftMeta() {
    const d = state.draft; const meta = $("#memory-draft-meta"); if (!d || !meta) return;
    const c = state.draftCounts || {};
    const parts = ["状态：" + draftStatusText(d.status), "修订 " + d.revision];
    if (c.submitted_count != null) parts.push("已关联提案 " + c.submitted_count + " 条");
    if (c.pending_count != null) parts.push("待审批 " + c.pending_count + " 条");
    if (c.approved_count != null) parts.push("已批准 " + c.approved_count + " 条");
    if (Array.isArray(state.draftItems) && state.draftItems.length) parts.push("共 " + state.draftItems.length + " 条");
    meta.textContent = parts.join(" · ");
  }
  function renderDraftItems() {
    const holder = $("#memory-draft-items"); if (!holder) return;
    const items = Array.isArray(state.draftItems) ? state.draftItems : [];
    if (!items.length) {
      holder.innerHTML = '<div class="internal-empty">服务端未返回逐项关联状态；不推断任何条目已送审或已批准，也不提供逐项送审入口。只读原始数据仍可在下方查看。</div>';
      syncReviewButtons();
      return;
    }
    const pendingDraft = !!(state.draft && state.draft.status === "pending_review");
    const reviewItems = Array.isArray(state.reviewItems) ? state.reviewItems : [];
    const head = pendingDraft ? "" : '<p class="internal-hint">当前工作稿不是待人工核对状态，仅可查看；不能预览或送审。</p>';
    const html = items.map((row, position) => {
      const safe = row && typeof row === "object" ? row : {};
      const linked = safe.submitted === true;
      const idx = safeNonNegInt(safe.index) != null ? safe.index : position;
      const status = linked && typeof safe.review_status === "string" ? safe.review_status : "";
      const statusText = linked ? reviewStatusText(status) : "未送审";
      const cls = !linked ? "info" : status === "approved" ? "good" : status === "pending" ? "warn" : "bad";
      const url = linked ? safeInboxUrl(safe.review_url) : null;
      const label = itemLabelFromReview(reviewItems[idx], idx);
      let card = '<article class="internal-item internal-draft-item" data-draft-item-index="' + idx + '">';
      card += '<div class="internal-item-head"><span class="internal-tag ' + cls + '">' + esc(statusText) + '</span><strong>' + esc("第 " + (idx + 1) + " 条 · " + label) + "</strong></div>";
      if (linked) {
        const meta = [];
        if (safeNonNegInt(safe.proposal_id) != null) meta.push("提案 #" + safe.proposal_id);
        if (typeof safe.reviewed_at === "string" && safe.reviewed_at) meta.push("审批时间 " + safe.reviewed_at);
        if (typeof safe.review_note === "string" && safe.review_note) meta.push("人工备注：" + safe.review_note);
        if (meta.length) card += "<small>" + esc(meta.join(" · ")) + "</small>";
        if (url) card += '<div class="internal-item-head"><a class="internal-inbox-link" href="' + esc(url) + '">到收件箱人工核对提案 #' + esc(String(safeNonNegInt(safe.proposal_id) != null ? safe.proposal_id : url.slice(7))) + "</a></div>";
        else card += '<p class="internal-hint">服务端未返回可用收件箱链接；关联状态以收件箱实际记录为准。</p>';
      }
      card += '<div class="internal-actions"><button type="button" class="btn" data-memory-review-item="' + idx + '">预览并核对此条</button></div></article>';
      return card;
    }).join("");
    holder.innerHTML = head + html;
    syncReviewButtons();
  }
  function renderPreviewFailure(text) {
    const panel = $("#memory-review-panel"); if (panel) panel.hidden = false;
    const result = $("#memory-review-result");
    if (result) result.innerHTML = '<div class="callout callout-error internal-review-conflict" role="alert">' + esc(text) + "</div>";
    const outcome = $("#memory-review-outcome"); if (outcome) { outcome.hidden = true; outcome.replaceChildren(); }
    const actions = $("#memory-review-actions"); if (actions) actions.hidden = true;
    const checkbox = $("#memory-review-confirm"); if (checkbox) checkbox.checked = false;
    const ready = $("#memory-review-ready"); if (ready) { ready.hidden = false; ready.textContent = "未完成核验"; ready.className = "internal-tag bad"; }
    syncReviewButtons();
  }
  function reviewCasesHtml(cases) {
    if (!Array.isArray(cases) || !cases.length) return '<p class="internal-hint">本次隔离试查未返回逐题正反例结果。</p>';
    return '<ul class="internal-trial-cases">' + cases.map(raw => {
      const c = raw && typeof raw === "object" ? raw : {};
      const positive = c.positive === true;
      const change = typeof c.change === "string" && c.change ? " · " + esc(c.change) : "";
      const note = typeof c.note === "string" && c.note ? " · " + esc(c.note) : "";
      return '<li class="internal-trial-case"><span class="internal-tag ' + (positive ? "good" : "warn") + '">' + (positive ? "正例" : "反例") + '</span> <span class="internal-trial-text">' + esc(typeof c.text === "string" ? c.text : "") + "</span><br><small>变更前：" + (c.before === true ? "命中" : "未命中") + " → 变更后：" + (c.after === true ? "命中" : "未命中") + change + note + "</small></li>";
    }).join("") + "</ul>";
  }
  function renderReviewPreview(data, requestedIndex) {
    const item = data && data.item && typeof data.item === "object" ? data.item : {};
    const trial = data && data.trial && typeof data.trial === "object" ? data.trial : {};
    const ready = !!(data && data.review_ready === true);
    const idx = safeNonNegInt(item.index) != null ? item.index : requestedIndex;
    const total = safeNonNegInt(item.total) != null && item.total > 0 ? item.total : (Array.isArray(state.draftItems) ? state.draftItems.length : 0);
    const title = typeof item.title === "string" ? item.title : "";
    const actionText = reviewActionLabels[item.action] || (typeof item.action === "string" && item.action ? item.action : "未返回操作类型");
    const kindText = reviewKindLabels[item.kind] || (typeof item.kind === "string" ? item.kind : "");
    const sources = Array.isArray(item.sources) ? item.sources : [];
    const heading = "第 " + (idx + 1) + (total ? "/" + total : "") + " 条" + (title ? " · " + title : "");
    const nameEl = $("#memory-review-heading"); if (nameEl) nameEl.textContent = "逐项预览 · " + heading;
    const tag = $("#memory-review-ready");
    if (tag) { tag.hidden = false; tag.textContent = ready ? "已核验 · 可逐项确认送审" : "未评分 · 仅可查看"; tag.className = "internal-tag " + (ready ? "good" : "warn"); }
    let html = "<h4>变更内容</h4>";
    html += '<p class="internal-review-line"><strong>操作：</strong>' + esc(actionText) + (kindText ? " · " + esc(kindText) : "") + (safeNonNegInt(item.target) != null ? " · 目标对象 #" + item.target : "") + "</p>";
    if (title) html += '<p class="internal-review-line"><strong>标题：</strong>' + esc(title) + "</p>";
    html += '<div class="internal-review-diff"><div><h5>变更前</h5>' + fieldsBlock(item.before, "（无旧值，新建）") + '</div><div><h5>变更后</h5>' + fieldsBlock(item.after, "（无新值）") + "</div></div>";
    html += '<p class="internal-review-line"><strong>拟写理由：</strong>' + esc(typeof item.reason === "string" && item.reason ? item.reason : "（未返回理由）") + "</p>";
    html += "<h4>来源摘录（" + sources.length + "）</h4>";
    if (!sources.length) html += '<p class="internal-hint">未返回来源摘录；没有来源摘录不应视为已核对来源。</p>';
    else html += sources.map(src => {
      const s = src && typeof src === "object" ? src : {};
      const sender = typeof s.sender === "string" && s.sender ? s.sender : (typeof s.sender_name === "string" && s.sender_name ? s.sender_name : "来源未具名");
      const quote = typeof s.quote === "string" ? s.quote : "";
      const when = safeNonNegInt(s.ts_ms) != null ? " · 原消息时间 " + esc(date(new Date(s.ts_ms))) : "";
      return '<blockquote class="internal-source"><p>“' + esc(quote || "（空摘录）") + '”</p><footer>— ' + esc(sender) + when + "</footer></blockquote>";
    }).join("");
    html += "<h4>拟议正反例（供隔离试查）</h4>";
    html += '<div class="internal-review-examples"><div><strong>正例</strong>' + listBlock(item.positives, "（未提供正例）") + '</div><div><strong>反例</strong>' + listBlock(item.negatives, "（未提供反例）") + "</div></div>";
    html += "<h4>隔离试查 · 正反例结果（不调用模型）</h4>";
    const tStatus = typeof trial.status === "string" ? trial.status : "unavailable";
    const tCls = tStatus === "ok" ? "good" : tStatus === "warning" ? "warn" : "bad";
    html += '<p class="internal-review-line"><span class="internal-tag ' + tCls + '">' + esc(trialStatusText(tStatus)) + "</span>" + (typeof trial.summary === "string" && trial.summary ? " " + esc(trial.summary) : "") + "</p>";
    if (safeNonNegInt(trial.before_ms) != null) html += '<p class="internal-hint">试查时间窗截止：' + esc(date(new Date(trial.before_ms))) + "</p>";
    if (typeof trial.method === "string" && trial.method) html += '<p class="internal-hint">试查方法：' + esc(trial.method) + "</p>";
    html += reviewCasesHtml(trial.cases);
    if (!ready) {
      const reason = typeof data.review_reason === "string" && data.review_reason ? data.review_reason : ((typeof trial.summary === "string" && trial.summary) || "隔离试查未评分。");
      html += '<div class="callout internal-unscored" role="status"><strong>未评分原因：</strong>' + esc(reason) + "<br>本次仅可查看，不能勾选确认或送审；请按未评分原因处理后重新预览。</div>";
    } else if (typeof data.review_reason === "string" && data.review_reason) {
      html += '<p class="internal-hint">' + esc(data.review_reason) + "</p>";
    }
    if (typeof data.notice === "string" && data.notice) html += '<p class="internal-hint">' + esc(data.notice) + "</p>";
    const result = $("#memory-review-result"); if (result) result.innerHTML = html;
    const outcome = $("#memory-review-outcome"); if (outcome) { outcome.hidden = true; outcome.replaceChildren(); }
    const confirmText = $("#memory-review-confirm-text");
    if (confirmText) confirmText.textContent = "我已逐项核对第 " + (idx + 1) + (total ? "/" + total : "") + " 条" + (title ? "「" + title + "」" : "") + "的变更、来源摘录与正反例试查结果，确认仅将本项送审生成待审提案；批准另在收件箱人工进行。";
    const checkbox = $("#memory-review-confirm"); if (checkbox) checkbox.checked = false;
    const actions = $("#memory-review-actions"); if (actions) actions.hidden = !ready;
    const panel = $("#memory-review-panel"); if (panel) panel.hidden = false;
    syncReviewButtons();
  }
  function showSubmitFailure(message) {
    const outcome = $("#memory-review-outcome");
    if (outcome) { outcome.hidden = false; outcome.innerHTML = '<div class="callout callout-error internal-review-failure" role="alert"><strong>送审未完成。</strong> ' + esc(message) + "</div>"; }
    fail("memory-error", "送审未完成：" + message);
  }
  function applySubmitConflict(error) {
    const message = errText(error);
    invalidateReview();
    const panel = $("#memory-review-panel"); if (panel) panel.hidden = false;
    const outcome = $("#memory-review-outcome");
    if (outcome) {
      outcome.hidden = false;
      outcome.innerHTML = '<div class="callout callout-error internal-review-conflict" role="alert"><strong>本次预览已失效，请重新核验后再送审。</strong><p>' + esc(message) + '</p><p class="internal-hint">工作稿、证据、上下文或目标状态已变化；已保留当前表单输入与已读取的条目列表，请重新点击“预览并核对此条”，核对新结果并再次确认。</p></div>';
    }
    const ready = $("#memory-review-ready"); if (ready) { ready.hidden = false; ready.textContent = "预览已失效 · 需重新核验"; ready.className = "internal-tag bad"; }
    const heading = $("#memory-review-heading"); if (heading) heading.textContent = "逐项预览与核对 · 需重新核验";
    fail("memory-error", message + " 本次预览已失效，已保留当前输入；请重新核验该条后再送审。");
    syncReviewButtons();
  }
  function applySubmitSuccess(data) {
    const r = state.review; if (!r || !state.draft) return false;
    if (!submitReceiptMatches(data, r)) {
      showSubmitFailure("送审回执上下文不一致，未采用该回执；未变更任何关联状态，已保留本次预览。");
      return false;
    }
    const pid = data.proposal_id;
    const created = data.created === true, duplicate = data.duplicate === true;
    const status = typeof data.review_status === "string" ? data.review_status : "";
    const approved = data.approved === true || status === "approved";
    const url = safeInboxUrl(data.review_url);
    r.submitted = true;
    if (data.draft && typeof data.draft === "object") {
      if (safeNonNegInt(data.draft.revision) != null) state.draft.revision = data.draft.revision;
      if (typeof data.draft.status === "string" && data.draft.status) state.draft.status = data.draft.status;
    }
    if (Array.isArray(data.items)) state.draftItems = data.items;
    const counts = countsFrom(data);
    if (counts.submitted_count != null) state.draftCounts.submitted_count = counts.submitted_count;
    if (counts.pending_count != null) state.draftCounts.pending_count = counts.pending_count;
    if (counts.approved_count != null) state.draftCounts.approved_count = counts.approved_count;
    const checkbox = $("#memory-review-confirm"); if (checkbox) checkbox.checked = false;
    const actions = $("#memory-review-actions"); if (actions) actions.hidden = true;
    renderDraftMeta();
    renderDraftItems();
    const headline = created ? "已生成待审提案 #" + pid : (duplicate ? "该条已有关联提案 #" + pid + "（本次未重复创建）" : "送审结果已返回：提案 #" + pid);
    const stateText = approved ? "已批准" : reviewStatusText(status);
    const outcome = $("#memory-review-outcome");
    const notice = typeof data.notice === "string" ? data.notice : "";
    const linkHtml = url ? '<p><a class="internal-inbox-link" href="' + esc(url) + '">到收件箱人工核对提案 #' + esc(String(pid)) + "</a></p>" : '<p class="internal-hint">服务端未返回可用的收件箱链接；请到收件箱按实际记录核对，不在此推断结果。</p>';
    const tailHtml = approved ? "该提案已由人工在收件箱批准；本页没有执行批准。" : "仅生成待审提案，需由人工在收件箱另行批准；本页不提供直接批准。";
    if (outcome) {
      outcome.hidden = false;
      outcome.innerHTML = '<div class="internal-review-outcome-box" role="status"><p><strong>' + esc(headline) + "</strong> · 当前审批状态：" + esc(stateText) + "</p>" + linkHtml + '<p class="internal-hint">' + esc(tailHtml) + "</p>" + (notice ? '<p class="internal-hint">' + esc(notice) + "</p>" : "") + "</div>";
    }
    const summary = created ? "已生成待审提案 #" + pid : (duplicate ? "服务端确认该条已关联提案 #" + pid + "（未重复创建）" : "送审结果已返回：提案 #" + pid);
    message("memory-message", summary + "；当前审批状态：" + stateText + "。");
    toast(created ? "已生成待审提案，请到收件箱人工核对。" : (duplicate ? "该条已有关联提案，未重复创建。" : "送审结果已返回。"));
    syncReviewButtons();
    return true;
  }
  async function memoryReviewPreview(index) {
    if (!state.scope || !state.draft || state.busy.preview || state.busy.submit) return;
    if (!Number.isSafeInteger(index) || index < 0) return;
    if (state.draft.status !== "pending_review") { fail("memory-error", "当前工作稿不是待人工核对状态，不能预览或送审。"); return; }
    clearSection("memory");
    const draftId = state.draft.id;
    invalidateReview();
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.review;
    state.busy.preview = true;
    const panel = $("#memory-review-panel"); if (panel) panel.hidden = false;
    const result = $("#memory-review-result");
    if (result) result.innerHTML = '<p class="internal-hint">正在核验第 ' + (index + 1) + " 条…</p>";
    const ready = $("#memory-review-ready"); if (ready) { ready.hidden = false; ready.textContent = "正在核验"; ready.className = "internal-tag info"; }
    syncReviewButtons();
    try {
      const data = await api("memory_review_preview", scopeBody({ draft_id: draftId, item_index: index }));
      if (gen !== state.gen || key !== scopeKey() || state.tokens.review !== ticket || !state.draft || state.draft.id !== draftId) return;
      const token = data && typeof data.preview_token === "string" ? data.preview_token : "";
      if (!data || data.status !== "ok" || !/^mrv1:[0-9a-f]{64}$/.test(token)) {
        state.review = null;
        renderPreviewFailure("预览回执不完整，未据此开放送审；已保留当前输入，请重新核验该条。");
        fail("memory-error", "预览回执不完整，未开放送审；请重新核验该条。");
        return;
      }
      if (!previewReceiptMatches(data, draftId, index)) {
        state.review = null;
        renderPreviewFailure("预览回执上下文不一致，未采用该回执；未据此开放送审或变更当前稿，请基于当前范围重新核验该条。");
        fail("memory-error", "未采用预览回执：上下文不一致，未开放送审；请重新核验该条。");
        return;
      }
      state.review = { draftId, itemIndex: index, token, ready: data.review_ready === true, submitted: false };
      renderReviewPreview(data, index);
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey() || state.tokens.review !== ticket) return;
      if (isAuthLoss(error)) {
        clearMemoryAfterAuthLoss();
        fail("memory-error", "预览未完成：" + errText(error) + " 已清除本页显示的稿件、核对内容与原话列表。");
        return;
      }
      state.review = null;
      const text = "预览未完成：" + errText(error) + (error && error.status === 409 ? " 工作稿或来源可能已变化，请重新读取后再核验。" : " 已保留当前表单输入，可重新核验该条。");
      renderPreviewFailure(text);
      fail("memory-error", text);
    } finally {
      if (gen === state.gen && state.tokens.review === ticket) { state.busy.preview = false; syncReviewButtons(); }
    }
  }
  async function memoryReviewSubmit() {
    if (!state.scope || !state.draft || state.busy.preview || state.busy.submit) return;
    const r = state.review;
    const checkbox = $("#memory-review-confirm");
    if (!r || r.ready !== true || r.submitted === true || r.draftId !== state.draft.id) return;
    if (!checkbox || checkbox.checked !== true) return;
    if (state.draft.status !== "pending_review") return;
    clearSection("memory");
    const draftId = r.draftId, itemIndex = r.itemIndex, token = r.token;
    const gen = state.gen, key = scopeKey(), ticket = ++state.tokens.reviewSubmit;
    state.busy.submit = true;
    syncReviewButtons();
    try {
      const data = await api("memory_review_submit", scopeBody({ draft_id: draftId, item_index: itemIndex, preview_token: token, confirm: true }));
      if (gen !== state.gen || key !== scopeKey() || state.tokens.reviewSubmit !== ticket || state.review !== r) return;
      const pid = data && data.proposal_id;
      if (!data || data.status !== "ok" || !Number.isSafeInteger(pid) || pid <= 0 || typeof data.review_status !== "string" || !data.review_status) {
        showSubmitFailure("送审回执不完整，未据此更新任何关联状态；请重新读取工作稿核对。");
        return;
      }
      if (!submitReceiptMatches(data, r)) {
        showSubmitFailure("送审回执上下文不一致，未采用该回执；未变更任何关联状态，已保留本次预览。");
        return;
      }
      applySubmitSuccess(data);
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey() || state.tokens.reviewSubmit !== ticket || state.review !== r) return;
      if (isAuthLoss(error)) {
        clearMemoryAfterAuthLoss();
        fail("memory-error", "送审未完成：" + errText(error) + " 已清除本页显示的稿件、核对内容与原话列表。");
        return;
      }
      if (error && error.status === 409) { applySubmitConflict(error); return; }
      showSubmitFailure(errText(error) + " 已保留当前输入与本次预览，可核对后重试或重新预览。");
    } finally {
      if (gen === state.gen && state.tokens.reviewSubmit === ticket) { state.busy.submit = false; syncReviewButtons(); }
    }
  }
  async function memoryDraftView(draftId) {
    if (!state.scope) return;
    clearSection("memory");
    invalidateReview();
    state.tokens.draft += 1;
    const ticket = state.tokens.draft;
    const gen = state.gen, key = scopeKey();
    state.draft = null; state.draftItems = []; state.reviewItems = [];
    state.draftCounts = { submitted_count: null, pending_count: null, approved_count: null };
    const reader = $("#memory-draft-reader"); reader.hidden = false;
    $("#memory-draft-title").textContent = "只读工作稿与证据来源 · " + draftId;
    $("#memory-draft-notice").textContent = "正在读取只读工作稿…";
    $("#memory-draft-meta").textContent = "";
    $("#memory-draft-items").innerHTML = '<div class="internal-empty">正在读取条目关联状态…</div>';
    $("#memory-draft-pre").textContent = "正在读取只读工作稿…";
    try {
      const data = await api("memory_draft", scopeBody({ draft_id: draftId }));
      if (gen !== state.gen || key !== scopeKey() || state.tokens.draft !== ticket) return;
      if (!data || typeof data !== "object") throw new Error("只读工作稿回执不完整。");
      const d = data.draft && typeof data.draft === "object" ? data.draft : {};
      state.draft = {
        id: typeof d.id === "string" && d.id ? d.id : draftId,
        revision: safeNonNegInt(d.revision) != null ? d.revision : 0,
        status: typeof d.status === "string" ? d.status : "",
        created_ms: safeNonNegInt(d.created_ms), updated_ms: safeNonNegInt(d.updated_ms),
      };
      state.draftItems = Array.isArray(data.items) ? data.items : [];
      state.reviewItems = Array.isArray(data.review_items) ? data.review_items : [];
      state.draftCounts = countsFrom(data);
      $("#memory-draft-notice").textContent = typeof data.notice === "string" && data.notice ? data.notice : "只读工作稿；查看不会送审。";
      const payload = { draft: data.draft, content: data.content, review_items: data.review_items };
      $("#memory-draft-pre").textContent = JSON.stringify(payload, null, 2);
      renderDraftMeta();
      renderDraftItems();
      syncReviewButtons();
      live("已打开只读工作稿 " + draftId + "。");
    } catch (error) {
      if (gen !== state.gen || key !== scopeKey() || state.tokens.draft !== ticket) return;
      if (isAuthLoss(error)) {
        clearMemoryAfterAuthLoss();
        fail("memory-error", errText(error) + " 已清除本页显示的稿件、核对内容与原话列表。");
        return;
      }
      state.draft = null; state.draftItems = []; state.reviewItems = [];
      state.draftCounts = { submitted_count: null, pending_count: null, approved_count: null };
      $("#memory-draft-notice").textContent = "读取失败，未显示任何关联状态。";
      $("#memory-draft-meta").textContent = "";
      $("#memory-draft-items").innerHTML = '<div class="internal-empty">未取得逐项关联状态；请重新读取后再核对。</div>';
      $("#memory-draft-pre").textContent = "读取失败。";
      clearReviewPanel();
      syncReviewButtons();
      fail("memory-error", errText(error));
    }
  }
  async function memoryReload() {
    if (state.dirty.memory && !window.confirm("记忆工作稿有未保存修改，确认放弃并重新读取？")) return;
    await loadMemory();
  }

  // ── W4 注册分析程序 / 隔离探测 ──
  async function loadPrograms(showNotice) {
    const ticket = ++state.tokens.programs;
    clearSection("programs");
    try {
      const data = await api("programs_view", {});
      if (ticket !== state.tokens.programs) return;
      state.programs = data;
      renderPrograms();
      if (showNotice) message("programs-message", "已重新读取注册表与隔离探测；未执行任何程序。");
    } catch (error) {
      if (ticket !== state.tokens.programs) return;
      fail("programs-error", "注册分析程序读取失败：" + errText(error));
    }
  }
  function renderPrograms() {
    const data = state.programs; if (!data) return;
    const programs = data.programs || [];
    $("#programs-list").innerHTML = programs.length ? programs.map(p =>
      '<article class="internal-program"><h4>' + esc(p.title || p.name) + '</h4>' +
      '<code>' + esc(p.name) + ' @ ' + esc(p.version) + '</code>' +
      '<p>' + esc(p.description) + '</p>' +
      '<div class="internal-item-head"><span class="internal-tag info">只读</span><span class="internal-tag">副作用 ' + esc(p.side_effects || "none") + '</span></div>' +
      '<small>读取字段：' + esc((p.read_scope || []).join("、")) + '</small>' +
      '<small>限制：超时 ' + esc((p.limits || {}).timeout_seconds) + ' 秒 · 输入 ' + esc((p.limits || {}).max_input_bytes) + ' B · 输出 ' + esc((p.limits || {}).max_output_bytes) + ' B · stdio ' + esc((p.limits || {}).max_stdio_bytes) + ' B · 产物 ' + esc((p.limits || {}).max_artifacts) + ' 个/' + esc((p.limits || {}).max_artifact_bytes) + ' B</small>' +
      '<details><summary>输入 / 输出 JSON Schema</summary><p><strong>input_schema</strong></p><pre>' + esc(JSON.stringify(p.input_schema || {}, null, 2)) + '</pre><p><strong>output_schema</strong></p><pre>' + esc(JSON.stringify(p.output_schema || {}, null, 2)) + '</pre></details>' +
      '</article>'
    ).join("") : '<div class="internal-empty">注册表未返回程序。</div>';
    const select = $("#program-select");
    select.innerHTML = programs.map(p => '<option value="' + esc(p.name) + "@" + esc(p.version) + '">' + esc(p.name) + ' @ ' + esc(p.version) + ' — ' + esc(p.title || "") + '</option>').join("");
    if (programs.length) {
      // 保留已选程序（同名同版本时）；首次默认选择第一个仅用于展示，不运行。
      const current = state.programSelected;
      const hit = programs.find(p => p.name + "@" + p.version === current);
      if (hit) select.value = current;
      state.programSelected = select.value;
    }
    updateProgramSummary();
    renderIsolation(data.isolation || {});
  }
  function selectedProgram() {
    const select = $("#program-select"); const programs = (state.programs && state.programs.programs) || [];
    return programs.find(p => p.name + "@" + p.version === select.value) || null;
  }
  function updateProgramSummary() {
    const p = selectedProgram();
    if (!p) { $("#program-summary").textContent = "未选择程序"; return; }
    $("#program-summary").innerHTML = '<strong>' + esc(p.name) + ' @ ' + esc(p.version) + '</strong><br>读取字段：' + esc((p.read_scope || []).join("、")) +
      '<br><span class="internal-muted">输入/输出 schema 与限制见上方程序卡片。仅受信任内置程序；不执行任意代码。</span>';
    $("#program-hint").textContent = "当前程序：" + p.name + "。输入来自操作者显式提交；禁止路径、URL、命令、凭据类字段；输入/输出/时间/产物上限与 stdout/stderr 脱敏由执行器强制。请勿粘贴密钥或真实私密聊天。";
  }
  function renderIsolation(report) {
    const blocked = report.blocked !== false && report.can_run_temp_script !== true;
    $("#isolation-statement").textContent = report.statement || (blocked ? "当前环境阻塞，不执行任意临时脚本。" : "本页不提供临时脚本执行入口。");
    $("#isolation-meta").textContent = "平台 " + (report.platform || "未知") + " · verdict " + (report.verdict || "blocked") +
      " · can_run_temp_script " + String(!!report.can_run_temp_script) + " · blocker_code " + (report.blocker_code || "isolation_unverified") +
      " · 验证后端 " + (report.verified_backend || "无") + " · 探测时间 " + (report.probed_at || "—");
    const checks = report.checks || [];
    $("#isolation-checks").innerHTML = checks.length ? checks.map(c =>
      '<div class="internal-check"><strong>' + esc(c.name) + '</strong><code>' + esc(c.status) + ' · 充分隔离=' + (c.sufficient ? "是" : "否") + '</code><p>' + esc(c.detail || "") + '</p></div>'
    ).join("") : '<div class="internal-empty">探测没有返回检查项；仍不提供任意临时脚本执行。</div>';
  }
  function renderProgramResult(response) {
    const r = response && response.result || {};
    const box = $("#program-result"); box.hidden = false;
    const cls = r.ok ? "good" : "bad";
    const stdout = typeof r.stdout === "string" ? r.stdout : "";
    const stderr = typeof r.stderr === "string" ? r.stderr : "";
    const err = r.error || {};
    box.innerHTML = '<div class="internal-result-row"><h4>运行结果</h4><span class="internal-tag ' + cls + '">' + esc(statusLabels[r.status] || r.status || "未知") + ' · ' + esc(r.status || "") + '</span>' +
      '<span class="internal-muted">' + (r.ok ? "执行成功" : "未成功 / 已拒绝") + '</span></div>' +
      '<div class="internal-result-row"><span>程序 <code>' + esc(r.program) + ' @ ' + esc(r.version) + '</code></span><span>call_id <code>' + esc(r.call_id) + '</code></span><span>退出码 ' + esc(r.exit_code == null ? "—" : r.exit_code) + '</span><span>耗时 ' + esc(r.duration_ms) + ' ms</span><span>工作区已清理 ' + (r.workspace_cleaned ? "是" : "否") + '</span></div>' +
      (r.ok ? "" : '<p class="internal-error">失败状态：' + esc(r.error_code || r.status || "unknown") + ' · ' + esc(err.message || r.message || "程序未成功执行") + '</p>') +
      '<p class="internal-hint">开始 ' + esc(r.started_at || "—") + " · 结束 " + esc(r.finished_at || "—") + " · 审计记录 " + esc(response.ledger_count) + " 条（仅本次内存账本）</p>" +
      '<h4>结构化输出</h4><pre id="program-output"></pre>' +
      '<h4>stdout' + (r.stdout_truncated ? '（已截断）' : '') + '</h4><pre id="program-stdout"></pre><p class="internal-muted">记录字节数 ' + esc(r.stdout_bytes) + '</p>' +
      '<h4>stderr' + (r.stderr_truncated ? '（已截断）' : '') + '</h4><pre id="program-stderr"></pre><p class="internal-muted">记录字节数 ' + esc(r.stderr_bytes) + '</p>' +
      '<h4>产物</h4><div class="internal-hint" id="program-artifacts"></div>' +
      '<p class="internal-hint">' + esc(response.notice || "") + '</p>';
    $("#program-output").textContent = r.ok ? JSON.stringify(r.output, null, 2) : "（未成功，无结构化输出）";
    $("#program-stdout").textContent = stdout || "（空）";
    $("#program-stderr").textContent = stderr || "（空）";
    const artifacts = r.artifacts || [];
    $("#program-artifacts").textContent = artifacts.length ? artifacts.map(a => a.name + " · " + a.media_type + " · " + a.size_bytes + " B · " + a.sha256).join("\n") : "（无产物；临时目录已清理）";
  }
  async function programRun(event) {
    event.preventDefault();
    if (state.busy.program) return;
    clearSection("programs"); clearProgramResult();
    const p = selectedProgram(); if (!p) return fail("programs-error", "请选择已注册的分析程序。");
    if (!$("#program-confirm").checked) return fail("programs-error", "请先勾选确认：输入为合成或已脱敏的只读数据。");
    let input;
    try { input = JSON.parse(String($("#program-input").value || "")); }
    catch (error) { return fail("programs-error", "输入不是合法 JSON：" + (error && error.message ? error.message : "解析失败") + "。输入已保留。"); }
    const gen = state.gen, ticket = ++state.tokens.programRun;
    state.busy.program = true; setBusy("program", true);
    const btn = $("#program-run"); const oldText = btn ? btn.textContent : "";
    if (btn) btn.textContent = "运行中…";
    try {
      const data = await api("program_run", { program: p.name, version: p.version, input, confirm: true });
      if (gen !== state.gen || ticket !== state.tokens.programRun) return;
      renderProgramResult(data);
      message("programs-message", "程序运行已结束；结果仅供合成/只读分析，未写正式库。");
    } catch (error) {
      if (gen !== state.gen || ticket !== state.tokens.programRun) return;
      fail("programs-error", errText(error) + " 输入已保留。");
    } finally {
      state.busy.program = false;
      if (btn) { btn.disabled = false; btn.textContent = oldText || "运行注册程序"; }
    }
  }

  // ── 事件绑定 ──
  function bindEvents() {
    $("#policy-form").addEventListener("submit", policySave);
    $("#policy-form").addEventListener("input", () => markDirty("policy"));
    $("#policy-form").addEventListener("change", () => markDirty("policy"));
    $("#policy-reload").addEventListener("click", policyReload);
    $("#policy-revoke").addEventListener("click", policyRevoke);

    $("#model-form").addEventListener("submit", modelSave);
    $("#model-form").addEventListener("input", () => markDirty("model"));
    $("#model-form").addEventListener("change", () => markDirty("model"));
    $("#model-add-member").addEventListener("click", () => { if (state.model) { clearSection("model"); addModelMember(); } });
    $("#model-members").addEventListener("click", event => {
      if (event.target.closest("[data-remove-model]")) {
        const row = event.target.closest(".internal-member"); if (row) { row.remove(); renumberModelRows(); markDirty("model"); }
      } else if (event.target.closest("[data-model-capability]")) { modelSetCapability(event.target.closest("[data-model-capability]")); }
    });
    $("#model-reload").addEventListener("click", modelReload);

    $("#memory-form").addEventListener("submit", memorySave);
    $("#memory-form").addEventListener("input", () => markDirty("memory"));
    $("#memory-form").addEventListener("change", () => markDirty("memory"));
    $("#memory-reload").addEventListener("click", memoryReload);
    $("#memory-pause").addEventListener("click", () => memoryPause(true));
    $("#memory-resume").addEventListener("click", () => memoryPause(false));
    $("#memory-add-judge").addEventListener("click", () => addMemoryRow("judge"));
    $("#memory-add-draft").addEventListener("click", () => addMemoryRow("draft"));
    $("#memory-form").addEventListener("click", event => {
      const remove = event.target.closest("[data-remove-memory]");
      if (!remove) return;
      const stage = remove.getAttribute("data-remove-memory");
      const row = remove.closest(".internal-member");
      if (row) { row.remove(); renumberMemoryRows(stage); markDirty("memory"); }
    });
    $("#memory-jobs").addEventListener("click", event => {
      const btn = event.target.closest("[data-memory-retry]"); if (!btn) return;
      memoryRetry(btn.getAttribute("data-memory-retry") || "", btn);
    });
    $("#memory-drafts").addEventListener("click", event => {
      const btn = event.target.closest("[data-memory-draft-view]"); if (!btn) return;
      memoryDraftView(btn.getAttribute("data-memory-draft-view") || "");
    });
    $("#memory-drafts").addEventListener("submit", event => {
      const form = event.target.closest("form[data-memory-supersede]"); if (!form) return;
      event.preventDefault(); memorySupersede(form);
    });
    $("#memory-drafts").addEventListener("input", event => {
      if (event.target.closest("form[data-memory-supersede]")) invalidateReview();
    });
    $("#memory-draft-close").addEventListener("click", () => { closeDraftReader(); });
    $("#memory-review-confirm").addEventListener("change", () => { syncReviewButtons(); });
    $("#memory-review-submit").addEventListener("click", () => { memoryReviewSubmit(); });
    $("#memory-draft-items").addEventListener("click", event => {
      const btn = event.target.closest("[data-memory-review-item]"); if (!btn) return;
      const raw = btn.getAttribute("data-memory-review-item") || "";
      if (!/^\d+$/.test(raw)) return;
      memoryReviewPreview(Number(raw));
    });

    $("#program-form").addEventListener("submit", programRun);
    $("#program-select").addEventListener("change", () => {
      state.programSelected = $("#program-select").value; $("#program-confirm").checked = false; clearProgramResult(); updateProgramSummary();
    });
    $("#program-input").addEventListener("input", () => { $("#program-confirm").checked = false; clearProgramResult(); });
    $("#program-clear").addEventListener("click", () => {
      $("#program-input").value = ""; $("#program-confirm").checked = false; clearProgramResult(); clearSection("programs");
      state.tokens.programRun += 1;
    });
    $("#programs-reload").addEventListener("click", () => { clearProgramResult(); loadPrograms(true); });
    $("#internal-refresh").addEventListener("click", () => {
      if (hasDirty() && !window.confirm("有未保存的修改，确认放弃并重新读取当前范围？")) return;
      state.tokens.programRun += 1; clearProgramResult(); $("#program-input").value = ""; $("#program-confirm").checked = false;
      chooseScope(state.scopeIndex);
    });
    if (scopeSelect) {
      scopeSelect.addEventListener("change", () => {
        const next = Number(scopeSelect.value);
        if (!state.scopes[next]) { scopeSelect.value = String(state.scopeIndex); return; }
        if (hasDirty() && !window.confirm("当前有未保存的内部功能设置。切换账号/群会清空旧表单、旧结果和旧确认，确认切换？")) {
          scopeSelect.value = String(state.scopeIndex); return;
        }
        chooseScope(next);
      });
    }
  }

  async function boot() {
    bindEvents();
    loadPrograms(false);
    try {
      const data = await api("open", {});
      state.scopes = data.scopes || [];
      if (!state.scopes.length) {
        $("#internal-loading").textContent = "当前没有已授权且启用的账号与群。";
        return;
      }
      const q = new URLSearchParams(location.search);
      const qa = Number(q.get("account")), qr = Number(q.get("room"));
      let index = state.scopes.findIndex(s => s.account === qa && s.room === qr);
      if (index < 0) index = 0;
      if (scopeSelect) {
        scopeSelect.innerHTML = state.scopes.map((s, i) => '<option value="' + i + '">' + esc(s.owner) + " · " + esc(s.name) + "</option>").join("");
        scopeSelect.value = String(index);
        scopeSelect.disabled = state.scopes.length < 2;
      }
      await chooseScope(index);
    } catch (error) {
      $("#internal-loading").hidden = true; $("#internal-work").hidden = true;
      fail("internal-error", "内部功能页初始化失败：" + errText(error));
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
