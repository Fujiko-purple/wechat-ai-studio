// 知识重组工作区。只调用本机 /api/reorg；所有服务端文本以 textContent 展示。
(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const esc = value => String(value == null ? "" : value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const clonePlain = value => JSON.parse(JSON.stringify(value));
  const page = byId("reorg-page");
  if (!page || !window.AdminUI) return;
  const entryParams = new URLSearchParams(typeof location === "object" ? location.search : "");
  const entryPresent = ["account", "room", "draft"].some(key => entryParams.has(key));
  const entryId = key => { const value = entryParams.get(key) || ""; return /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : null; };
  const entry = entryPresent ? {account: entryId("account"), room: entryId("room"), draft: entryId("draft")} : null;
  const returnTask = entryParams.get("task") || "";
  let returnLink = null;
  if (entry && entry.account && entry.room && /^[A-Za-z0-9_-]{1,80}$/.test(returnTask)) {
    returnLink = document.createElement("a"); returnLink.id = "reorg-return-task"; returnLink.className = "text-link";
    returnLink.textContent = "返回原治理任务";
    returnLink.setAttribute("href", "/govern?" + new URLSearchParams({account: String(entry.account), room: String(entry.room), run: returnTask}));
    (byId("reorg-scope").parentNode || page).append(returnLink);
  }
  const els = {scope: byId("reorg-scope"), plan: byId("reorg-plan"), draft: byId("reorg-draft-id"), rev: byId("reorg-revision"), out: byId("reorg-preview-out"), summary: byId("reorg-preview-summary"), rawDetails: byId("reorg-raw-details"), list: byId("reorg-list"), error: byId("reorg-error"), status: byId("reorg-status"), submit: byId("reorg-submit"), abandon: byId("reorg-abandon"), preview: byId("reorg-preview")};
  let scopes = [], current = null, busy = false;
  let scopeGen = 0, activeOp = 0, opSeq = 0, listSeq = 0, editGen = 0;
  // 普通合并：动态选择器能力、已核实对象详情、显式差异/去向选择；与同一计划文本/编辑代次绑定。
  let serverSelector = null, mergeState = null, mergeListSeq = 0, mergeDetailSeq = 0;
  let splitState = null, splitListSeq = 0, splitDetailSeq = 0;
  // 普通重组列表同步状态：仅手动重试/刷新，按范围代次与每项在途表防重、防迟到。
  let listItems = [], syncRetryEntries = new Map(), syncRefreshEntries = new Map();
  // 同范围所有列表/单项读共享单调发起序号；按项记录已经采用的最新读，早发起晚到达的旧快照不得覆盖较新结果。
  let syncReadSerial = 0, syncItemReads = new Map();
  // 同题试查：显式手动请求；成功计分结果绑定当前范围/稿/问题，只允许保存或送审携带同一组已核实指令。
  let trialEpoch = 0, trialTokenSeq = 0, trialRunning = null, trialBinding = null, trialResult = null, trialResultSource = "";
  // 普通拆分首批支持引擎可创建、字段为标量的同类对象；成员不推定身份，通用记录需模板字段值重建，不纳入普通拆分。
  const SPLIT_SUPPORTED_TYPES = ["entity", "meme", "episode", "work", "chapter"];
  const SPLIT_FIELD_LABELS = { canonical_name: "名称", entity_type: "实体类型", domain: "领域", summary: "摘要", detail: "详情", term: "词条", meaning: "含义", usage_context: "使用语境", origin_summary: "来源概述", title: "标题", work_type: "作品类型", overview: "概述", worldview_summary: "世界观摘要", author_object_id: "作者对象编号", start_ts_ms: "开始时间（毫秒）", end_ts_ms: "结束时间（毫秒）", transcript: "记录原文", topic_title: "话题标题", work_object_id: "所属作品", order_no: "章序", content: "正文", chapter_summary: "章节摘要", topic: "话题" };
  const SPLIT_LONG_FIELDS = new Set(["summary","detail","meaning","usage_context","origin_summary","overview","worldview_summary","transcript","content","chapter_summary"]);
  const TRIAL_STATUS_LABELS = { benefited: "有收益：目标对象入选改善", no_benefit: "未见收益：目标对象入选没有改善", mixed: "结果混合：有改善也有退步或得失并存", regressed: "有退步：丢失了原已命中的目标对象", failed: "试查未完成：本次未评分，详细原因见下", not_scored: "未评分：缺少可评分的目标对象或问题" };
  const TRIAL_CHANGE_LABELS = { improved: "有改善", regressed: "有退步", mixed: "有得有失", unchanged: "没有变化" };
  const TRIAL_SCORED_STATUSES = new Set(["benefited", "no_benefit", "mixed", "regressed"]);
  const TRIAL_RECOGNIZED_STATUSES = new Set(["benefited", "no_benefit", "mixed", "regressed", "failed", "not_scored"]);
  const mergeReasonLabels = {
    restricted_sources_omitted: "部分来源属于受限范围，已省略", restricted_aliases_omitted: "部分别称属于受限范围，已省略",
    restricted_relations_omitted: "部分关系属于受限范围，已省略", restricted_children_omitted: "部分子项属于受限范围，已省略",
    sources_truncated: "来源数量超过展示上限，已截断", aliases_truncated: "别称数量超过展示上限，已截断",
    links_truncated: "关系数量超过展示上限，已截断", children_truncated: "子项数量超过展示上限，已截断",
    source_content_truncated: "来源正文超长被截断，信息不完整", author_reference_restricted: "作者引用受限，信息不完整",
    record_reference_restricted: "通用记录含受限对象引用，信息不完整", record_template_unreadable: "通用记录模板不可读，信息不完整",
    record_values_invalid: "通用记录字段值损坏，信息不完整", record_values_unrecognized_fields: "通用记录含未识别字段，信息不完整",
    record_values_missing_required: "通用记录缺少必填值，信息不完整", record_template_structure_unrecognized: "通用记录模板结构无法识别，信息不完整"
  };
  const mergeSourceRoleLabels = { chapter_part: "章节片段", origin: "来源", evidence: "证据", episode_msg: "话题消息", member_evidence: "成员证据" };
  const mergeRelationLabels = { appears_in: "出现于", related_to: "相关", origin_of: "源自", belongs_to: "属于", mentions: "提及" };
  const mergeSourceStrategies = { keep_target: "保留保留对象已有的来源元数据", keep_source: "采用并入对象的来源元数据", dedupe: "去重，只保留保留对象已有记录" };
  const mergeAliasLabels = { move: "迁移到保留对象", dedupe: "与保留对象同名别名去重", drop: "丢弃此别名", keep: "随归档并入对象保留（不参与有效匹配）" };
  const mergeLinkLabels = { redirect: "重定向到保留对象", dedupe: "重定向后与已有关系去重", drop: "丢弃这条关系", keep: "保留在归档并入对象上（会提示）" };
  const mergeChildLabels = { move: "移到保留作品下", keep: "保留原父作品下（会产生冲突）" };
  const splitAliasLabels = { move: "分配给所选部分", dedupe: "与所选部分已有同名别名去重", drop: "丢弃此别名", keep: "保留在原来源对象" };
  const splitLinkLabels = { redirect: "重定向到所选部分", dedupe: "重定向后与已有关系去重", drop: "丢弃这条关系", keep: "保留在原来源对象" };
  const splitChildLabels = { move: "移动到所选新作品", keep: "留在原作品下" };
  // 送审绑定三件事：当前编辑内容（canonical key）、已保存草稿修订、针对同一内容且 ready 的预览。
  let saved = {key: null, draftId: "", revision: ""};
  let preview = null;
  const setStatus = text => { els.status.textContent = text || ""; };
  const setError = text => { els.error.hidden = !text; els.error.textContent = text || ""; };
  function scopeValue(){ const raw=els.scope.value; if(raw===null||raw===undefined||String(raw).trim()==="") return null; const i=Number(raw); return Number.isInteger(i)&&i>=0&&i<scopes.length?scopes[i]:null; }
  function canonical(value) {
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
    if (value && typeof value === "object") return "{" + Object.keys(value).sort().map(k => JSON.stringify(k) + ":" + canonical(value[k])).join(",") + "}";
    return JSON.stringify(value);
  }
  function planKey(text) { try { return canonical(JSON.parse(text)); } catch { return null; } }
  function savedMatchesDraft(){ return !!els.draft.value && saved.key !== null && saved.draftId === els.draft.value && saved.revision === els.rev.value; }
  function editorDirty(){
    const key = planKey(els.plan.value);
    if (!els.draft.value) return key !== null && els.plan.value.trim() !== "";
    return !savedMatchesDraft() || saved.key === null || key !== saved.key;
  }
  // ── 预览/保存/送审回执：只从白名单构造普通中文摘要；所有服务端文本走 textContent ──
  const receiptTypeLabels = { entity: "知识实体", meme: "梗", episode: "话题", work: "作品", chapter: "章节", record: "通用记录", member: "成员" };
  const receiptObjectOpLabels = { create: "新建", create_then_archive: "新建后归档", update: "改动", update_relations: "调整关联", archive: "归档", restore: "恢复" };
  const receiptFieldLabels = Object.assign({}, SPLIT_FIELD_LABELS, { template_id: "模板编号", template_version: "模板版本", values: "记录值", work_object_type: "作品类型" });
  const receiptConflictLabels = {
    active_child_under_archived_parent: "章节仍挂在将归档的作品下；请把章节移到保留的作品后再预览",
    alias_conflict: "别名与已有名称冲突；请在别名去向选择去重、丢弃或保留",
    alias_unresolved: "归档来源的别名尚未安排；请为每个别名选择分配目标或处理方式",
    author_not_group_member: "选定的作者不是本群有效成员，请改选本群作者或调整作者字段",
    child_parent_unresolved: "并入作品的章节尚未安排去向；请为每个子项选择移到哪个新作品或保留",
    child_would_be_orphaned: "并入作品将归档但章节仍留在其下；请把子项移到保留对象，或保留原作品",
    duplicate_absorb: "同一对象被重复列入并入清单；请移除重复项",
    field_append_type: "该字段不是文本，不能拼接；请改为保留一方或采用另一方",
    field_conflict: "业务字段值不一致；请选择保留哪一方、采用并入值或拼接文本",
    hierarchy_cycle: "父子归属形成循环；请调整章节或作品归属",
    invalid_ref: "计划引用了不存在的对象或部分；请重新选择后再试",
    invalid_resolution: "某项去向选择不适用于当前数据；请重新选择有效的处理方式",
    invalid_target_type: "目标对象类型不符合要求；请改选兼容的对象",
    invalid_temp_ref: "计划引用了无法使用的拆分部分；请检查拆出的部分后重试",
    link_duplicate: "关系重定向后与已有关系重复；请回到关系去向选择去重或丢弃",
    link_self: "新对象不能与自己建立关系；请删除这条自建关系",
    link_self_redirect: "关系重定向后两端成为同一个对象；请选择丢弃或去重",
    link_unresolved: "关系去向尚未决定；请回到关系去向选择重定向、去重、丢弃或保留",
    object_archived: "对象已归档，不能作为当前操作目标；请重新选择有效对象",
    object_changed_after_apply: "对象在应用后已变化，无法继续本次操作；请重新预览确认",
    object_missing: "计划引用的对象不存在；请重新选择对象",
    object_missing_after_apply: "应用后对象已不存在，无法继续本次操作；请重新核对",
    redirect_cycle: "重定向形成循环；请调整或取消其中一条重定向",
    relation_added_after_apply: "应用后新增了相关关系，原补偿或撤销不再适用；请重新预览并调整",
    relation_changed_after_apply: "应用后关系已变化，原补偿或撤销不再适用；请重新预览并调整",
    scope_mismatch: "有对象不属于当前账号与群范围；请切回正确范围",
    snapshot_invalid: "当前数据快照无法核对；请刷新范围后重新预览",
    source_conflict: "同一消息来源在目标对象已有不同信息；请在来源去向选择保留哪方、采用移入记录或去重",
    source_range_required: "拆分对象缺少原文范围；请为每个部分勾选至少一条本群原消息",
    source_role_collision: "更换来源角色后与已有角色碰撞；请选择其他来源角色或保留方式",
    version_conflict: "对象版本已变化；请重新选择最新对象并生成计划"
  };
  function uiEl(tag, className, text){ const el = document.createElement(tag); if (className) el.className = className; if (text !== undefined && text !== null) el.textContent = String(text); return el; }
  function uiAppendAll(parent, items){ (items || []).forEach(item => { if (item !== null && item !== undefined) parent.append(item); }); return parent; }
  function receiptCount(summary, key){ const n = Number(summary && summary[key]); return Number.isFinite(n) && n >= 0 ? Math.trunc(n) : 0; }
  function receiptRefKey(ref){ if (!ref || typeof ref !== "object") return ""; if (ref.temp_id !== undefined && ref.temp_id !== null) return "temp:" + String(ref.temp_id); if (ref.object_id !== undefined && ref.object_id !== null) return "id:" + String(ref.object_id); if (ref.ref !== undefined && ref.ref !== null) return "temp:" + String(ref.ref); return ""; }
  function receiptRefLabel(map, ref){ return map.get(receiptRefKey(ref)) || "相关对象"; }
  function receiptObjectLabels(impact){ const map = new Map(); let created = 0; const list = impact && Array.isArray(impact.objects) ? impact.objects : []; list.forEach(item => { if (!item || typeof item !== "object") return; const type = receiptTypeLabels[item.object_type] || "对象"; let label; if (item.temp_id !== undefined && item.temp_id !== null) { created += 1; label = (item.operation === "create_then_archive" ? "新建后归档" : "新建") + type + (created > 1 ? " " + created : ""); } else { const op = receiptObjectOpLabels[item.operation] || "调整"; label = op + type; } if (item.object_id !== undefined && item.object_id !== null) map.set("id:" + String(item.object_id), label); if (item.temp_id !== undefined && item.temp_id !== null) map.set("temp:" + String(item.temp_id), label); }); return map; }
  function receiptWarningText(raw){
    if (raw && typeof raw === "object") return typeof raw.message === "string" ? receiptWarningText(raw.message) : "有一条服务端提醒，请查看高级原始详情。";
    let text = String(raw == null ? "" : raw);
    text = text.replace(/^别名 '([^']*)' 保留在归档来源 #\d+，不会参与有效对象匹配$/, "别名「$1」保留在已归档来源上，不参与有效匹配。");
    text = text.replace(/^别名 '([^']*)' 显式保留在归档来源 #\d+$/, "别名「$1」保留在已归档来源上，不参与有效匹配。");
    text = text.replace(/^关系 #\d+ 按显式决定保留，可能仍指向已归档来源$/, "有一条关系按显式决定保留，可能仍指向已归档来源。");
    text = text.replace(/^关系 #\d+ 显式保留在归档拆分源上$/, "有一条关系按显式决定保留在已归档的拆分来源上。");
    return text;
  }
  function plainOperationMessage(raw){
    let text = receiptWarningText(raw == null ? "" : raw);
    text = text.replace(/字段 ([A-Za-z_]+)/g, (m, name) => "「" + (receiptFieldLabels[name] || "相关字段") + "」字段");
    text = text.replace(/alias_id=\d+/g, "所选别名").replace(/link_id=\d+/g, "所选关系").replace(/child_object_id=\d+/g, "所选章节").replace(/object_id=\d+/g, "所选对象").replace(/temp_id=[^\s,，;；)]+/g, "所选部分").replace(/field=[A-Za-z_]+/g, "所选字段");
    text = text.replace(/关系 #\d+/g, "该关系").replace(/别名 '[^']*'/g, "该别名").replace(/消息 [^\s(（]+[\(（](?:evidence|origin|chapter_part|episode_msg|member_evidence)[\)）]/g, "来源消息");
    text = text.replace(/redirect\/drop\/dedupe\/keep/g, "重定向、丢弃、去重或保留").replace(/retain\/source\/append/g, "保留、采用或拼接").replace(/keep_target\/keep_source/g, "保留目标或采用移入来源");
    text = text.replace(/invalid_resolution/g, "去向选择无效").replace(/invalid_plan/g, "计划格式无效").replace(/scope_denied/g, "超出当前范围").replace(/invalid_range/g, "范围无效").replace(/source_range_required/g, "缺少原文范围");
    return text;
  }
  function receiptSection(box, key, title, rows, emptyText){
    const section = uiEl("section", "reorg-receipt-section"); section.dataset.receiptSection = key;
    section.append(uiEl("h4", "", title));
    if (!rows.length) { if (emptyText) section.append(uiEl("p", "muted", emptyText)); }
    else { const ul = uiEl("ul", "reorg-receipt-list"); rows.forEach(row => { const li = uiEl("li", "", null); if (row && typeof row === "object" && row.node) li.append(row.node); else li.textContent = String(row); ul.append(li); }); section.append(ul); }
    box.append(section); return section;
  }
  function clearReceiptSummary(){ const box = els.summary; if (!box) return; box.hidden = true; box.textContent = ""; delete box.dataset.receiptKind; delete box.dataset.receiptState; }
  function receiptData(kind, receipt){ if (!receipt || typeof receipt !== "object") return {}; if (kind === "preview" || kind === "draft") return receipt; return receipt.preview && typeof receipt.preview === "object" ? receipt.preview : receipt; }
  function renderReceipt(kind, receipt){
    const box = els.summary; if (!box) return; box.replaceChildren();
    const data = receiptData(kind, receipt); const summary = data.summary && typeof data.summary === "object" ? data.summary : null;
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    const conflicts = Array.isArray(data.conflicts) ? data.conflicts : (Array.isArray(data.blocking) ? data.blocking : []);
    const impact = data.impact && typeof data.impact === "object" ? data.impact : {};
    const ready = typeof data.ready === "boolean" ? data.ready : (kind === "submit" ? conflicts.length === 0 : false);
    const createdFalse = receipt && receipt.created === false;
    const proposal = receipt && receipt.proposal_id !== undefined && receipt.proposal_id !== null ? receipt.proposal_id : (data.proposal_id !== undefined && data.proposal_id !== null ? data.proposal_id : null);
    box.dataset.receiptKind = kind; box.dataset.receiptState = ready ? "ready" : "blocked";
    let headline, lead, badge;
    if (kind === "submit") { const review = receipt && typeof receipt.review_status === "string" ? receipt.review_status : (typeof data.review_status === "string" ? data.review_status : "pending"); if (!createdFalse) { headline = "已送审，等待人工审核"; lead = "已创建待审核提案，正式对象尚未修改；请到审核页等待人工复核。"; badge = "待人工审核"; } else if (review === "approved" || review === "applied") { headline = "该草稿对应的提案已通过审核"; lead = "此前已成功送审并已有审核结果，本次是同一提交的回执，没有重复创建提案。"; badge = "已通过审核"; } else if (review === "rejected" || review === "refused") { headline = "该草稿对应的提案未通过审核"; lead = "此前已成功送审并已有审核结果，本次是同一提交回执，没有重复创建提案。"; badge = "未通过审核"; } else if (review === "pending") { headline = "已存在待审核提案，未重复送审"; lead = "该草稿此前已成功送审，本次是同一提交的回执；没有重复创建提案，正式对象尚未修改。"; badge = "待人工审核"; } else { headline = "该草稿已有送审回执，未重复创建提案"; lead = "这是同一提交的回执，没有重复创建提案，正式对象尚未修改。"; badge = "已有送审回执"; } }
    else if (kind === "save") { headline = createdFalse ? "草稿修订已保存" : "草稿已保存"; lead = ready ? "草稿已保存且本次预览通过；核对后可送交人工审核。" : "草稿已保存，但预览仍有需要处理的阻塞项；可继续调整后重新预览、保存。"; badge = ready ? "预览通过" : "需要处理"; }
    else if (kind === "draft") { headline = ready ? "已载入草稿的预览通过" : "已载入草稿的预览仍有阻塞项"; lead = ready ? "这是已保存草稿的预览摘要，可按页面提示继续编辑或送审。" : "这是已保存草稿的预览摘要；请处理阻塞项后重新预览保存。"; badge = ready ? "预览通过" : "需要处理"; }
    else { headline = ready ? "预览通过" : "预览未通过：存在阻塞项"; lead = ready ? "未发现阻塞项，当前计划可按页面提示保存草稿或送审。" : "当前计划有需要先处理的阻塞项；请按下列中文提示调整，当前输入会保留。"; badge = ready ? "预览通过" : "需要处理"; }
    const head = uiEl("div", "reorg-receipt-head"); head.append(uiEl("h3", "", headline)); head.append(uiEl("span", "reorg-receipt-badge", badge)); box.append(head);
    box.append(uiEl("p", "reorg-receipt-lead", lead));
    if (proposal !== null && String(proposal).trim() !== "") {
      const row = uiEl("p", "reorg-receipt-review", "审核入口："); const link = uiEl("a", "text-link", "查看审核提案 #" + String(proposal) + " 与结果"); link.setAttribute("href", "/inbox/" + encodeURIComponent(String(proposal))); link.dataset.reviewLink = String(proposal); row.append(link); box.append(row);
    }
    if (summary) {
      const counts = [
        ["objects_created", "创建对象", "个"], ["objects_archived", "归档对象", "个"], ["objects_updated", "改动对象", "个"],
        ["objects_restored", "恢复对象", "个"], ["fields_resolved", "已处理字段差异", "项"], ["sources_moved", "迁入来源", "条"], ["sources_deduped", "去重来源", "条"],
        ["aliases", "别名变动", "项"], ["links", "关系变动", "条"], ["hierarchy", "调整子项归属", "项"], ["redirects", "设置重定向", "项"], ["provenance_ranges", "记录原文范围", "条"],
        ["field_conflicts_unresolved", "未解决字段冲突", "项"], ["sources_conflict_unresolved", "未解决来源冲突", "条"], ["classification_refs_needing_review", "需复核分类引用", "项"], ["blocking_conflicts", "阻塞项", "项"]
      ].filter(entry => entry[0] === "objects_created" || entry[0] === "objects_archived" || entry[0] === "objects_updated" || (summary[entry[0]] !== undefined && receiptCount(summary, entry[0]) > 0));
      const section = uiEl("section", "reorg-receipt-section reorg-receipt-counts"); section.dataset.receiptSection = "counts"; section.append(uiEl("h4", "", "将发生的变化"));
      counts.forEach(entry => { const n = receiptCount(summary, entry[0]); const card = uiEl("div", "reorg-receipt-count", entry[1] + " " + n + " " + entry[2]); card.dataset.receiptCount = entry[0]; section.append(card); });
      box.append(section);
    }
    const labels = receiptObjectLabels(impact);
    const objectRows = (Array.isArray(impact.objects) ? impact.objects : []).filter(o => o && typeof o === "object").map(o => { const type = receiptTypeLabels[o.object_type] || "对象"; const op = receiptObjectOpLabels[o.operation] || "调整"; const changed = Array.isArray(o.fields_changed) ? o.fields_changed.map(name => receiptFieldLabels[name] || "相关字段") : []; return op + type + (changed.length ? "（调整：" + Array.from(new Set(changed)).join("、") + "）" : ""); });
    if (objectRows.length) receiptSection(box, "objects", "对象变动", objectRows);
    const sourceActions = { move: "已迁入目标对象", dedupe: "重复来源已去重", conflict: "来源信息有冲突，待选择处理方式", attach_range: "原文范围已附加到新对象", keep: "保留在原对象" };
    const sourceRows = (Array.isArray(impact.sources) ? impact.sources : []).filter(s => s && typeof s === "object").map(s => { const role = mergeSourceRoleLabels[s.source_role] || "来源消息"; let action; if (s.action === "conflict_resolved") { action = ({ keep_target: "冲突已解决：保留目标原有来源信息", keep_source: "冲突已解决：采用迁入来源的元数据", dedupe: "冲突已解决：重复来源去重", move_role: "冲突已解决：改用其他来源角色保留" })[s.resolution] || "冲突已解决"; } else action = sourceActions[s.action] || "来源信息已处理"; if (s.status === "unresolved") action += "（尚未解决）"; const dest = s.to ? " · 去向：" + receiptRefLabel(labels, s.to) : ""; return role + "：" + action + dest; });
    if (sourceRows.length) receiptSection(box, "sources", "来源去向", sourceRows);
    const rangeRows = (Array.isArray(impact.provenance_ranges) ? impact.provenance_ranges : []).filter(r => r && typeof r === "object").map(r => { const dest = r.part ? " · 去向：" + receiptRefLabel(labels, r.part) : ""; const excerpt = r.excerpt_preview === undefined || r.excerpt_preview === null ? "" : String(r.excerpt_preview); return "原文摘录「" + excerpt + "」" + (r.status === "planned" ? " · 计划记录为来源范围" : "") + dest; });
    if (rangeRows.length) receiptSection(box, "provenance", "原文范围去向", rangeRows);
    const aliasActions = { create: "已新建", move: "已迁往目标对象", dedupe: "与目标同名别名去重", drop: "已丢弃", keep: "保留在原对象", keep_source_archived: "保留在已归档来源上（不参与有效匹配）", needs_review: "与已有别名冲突，待核对" };
    const aliasRows = (Array.isArray(impact.aliases) ? impact.aliases : []).filter(a => a && typeof a === "object").map(a => { const name = a.alias === undefined || a.alias === null || a.alias === "" ? "未命名别名" : String(a.alias); let action = aliasActions[a.action] || "别名信息已处理"; if (a.status === "unresolved") action += "（尚未解决）"; const dest = a.to && (a.action === "create" || a.action === "move" || a.action === "dedupe") ? " · 去向：" + receiptRefLabel(labels, a.to) : ""; return "别名「" + name + "」：" + action + dest; });
    if (aliasRows.length) receiptSection(box, "aliases", "别名去向", aliasRows, "本次没有别名变化。");
    const linkActions = { redirect: "已重定向", dedupe: "重复关系已去重", drop: "已丢弃", keep: "保留在原归档来源上", create: "已新建", needs_review: "去向尚未决定，待核对" };
    const linkRows = (Array.isArray(impact.links) ? impact.links : []).filter(l => l && typeof l === "object").map(l => { const relation = mergeRelationLabels[l.relation] || "关联关系"; let action = linkActions[l.action] || "关系信息已处理"; if (l.status === "unresolved") action += "（尚未解决）"; const srcRef = (l.after && l.after.src) || l.src, dstRef = (l.after && l.after.dst) || l.dst; if ((l.action === "redirect" || l.action === "create" || l.action === "keep") && srcRef && dstRef) action += "：" + receiptRefLabel(labels, srcRef) + " → " + receiptRefLabel(labels, dstRef); return "关系「" + relation + "」：" + action; });
    if (linkRows.length) receiptSection(box, "links", "关系去向", linkRows, "本次没有关系变化。");
    const hierarchyActions = { move: "移至", keep: "留在原作品下", needs_review: "归属尚未决定，待核对" };
    const hierarchyRows = (Array.isArray(impact.hierarchy) ? impact.hierarchy : []).filter(h => h && typeof h === "object").map(h => { let action = hierarchyActions[h.action] || "章节归属已处理"; if (h.status === "unresolved") action += "（尚未解决）"; if (h.action === "move" && h.after_parent) action += receiptRefLabel(labels, h.after_parent); return "章节：" + action; });
    if (hierarchyRows.length) receiptSection(box, "hierarchy", "章节归属去向", hierarchyRows, "本次没有章节归属变化。");
    const redirectActions = { add: "旧入口将重定向到", update: "重定向目标改为", remove: "取消原重定向", keep: "重定向保持不变" };
    const redirectRows = (Array.isArray(impact.redirects) ? impact.redirects : []).filter(r => r && typeof r === "object").map(r => { let action = redirectActions[r.action] || "重定向信息已处理"; if ((r.action === "add" || r.action === "update" || r.action === "keep") && r.after_target) action += receiptRefLabel(labels, r.after_target); return "原对象入口：" + action; });
    if (redirectRows.length) receiptSection(box, "redirects", "重定向去向", redirectRows, "本次没有重定向变化。");
    if (warnings.length) receiptSection(box, "warnings", "提醒（不阻塞，可继续核对）", warnings.map(w => receiptWarningText(w)));
    if (conflicts.length || !ready) {
      const section = uiEl("section", "reorg-receipt-section reorg-receipt-conflicts"); section.dataset.receiptSection = "conflicts"; section.append(uiEl("h4", "", "需要先处理的阻塞项" + (conflicts.length ? "（" + conflicts.length + " 项）" : "")));
      if (!conflicts.length) section.append(uiEl("p", "muted", "预览尚未就绪，请核对计划后重试；当前输入已保留。"));
      conflicts.forEach(item => { const c = item && typeof item === "object" ? item : { message: String(item == null ? "" : item) }; const code = c.code === undefined || c.code === null ? "" : String(c.code); const li = uiEl("li", "reorg-receipt-conflict"); li.dataset.conflictCode = code; const conflictTitle = uiEl("strong", "", receiptConflictLabels[code] || "需要处理的阻塞项，请查看服务端说明并调整计划"); conflictTitle.dataset.conflictTitle = ""; li.append(conflictTitle); if (typeof c.message === "string" && c.message.trim()) { const note = uiEl("p", "reorg-receipt-server-note", c.message); note.dataset.serverMessage = ""; li.append(note); } section.append(li); });
      box.append(section);
    }
    const actualTrial = data.trial && typeof data.trial === "object" ? data.trial : null;
    if (actualTrial && isRecognizedTrialStatus(actualTrial.status)) { const trialView = document.createElement("section"); const sourceByKind = { save:"保存草稿时服务端实际试查", submit:"送审时服务端实际试查", draft:"已保存草稿携带的服务端实际试查", preview:"预览时的服务端试查" }; renderTrialInto(trialView, actualTrial, {bound:false, sourceLabel:sourceByKind[kind] || "服务端实际试查", includeRaw:false}); box.append(trialView); }
    box.hidden = false;
  }
  function showPreviewOutput(text){
    els.out.textContent = text; els.out.hidden = false; delete els.out.dataset.stale;
    if (els.rawDetails) { els.rawDetails.hidden = false; els.rawDetails.open = false; }
  }
  function showReceipt(kind, receipt){ renderReceipt(kind, receipt); showPreviewOutput(JSON.stringify(receipt, null, 2)); }
  function clearPreviewOutput(){
    clearReceiptSummary(); els.out.textContent = ""; els.out.hidden = true; delete els.out.dataset.stale;
    if (els.rawDetails) { els.rawDetails.hidden = true; els.rawDetails.open = false; }
    invalidateTrialBinding("edit");
  }
  function invalidatePreviewOutput(){
    preview = null; clearReceiptSummary(); els.out.hidden = true; els.out.dataset.stale = "true";
    if (els.rawDetails) { els.rawDetails.hidden = true; els.rawDetails.open = false; }
    invalidateTrialBinding("edit");
  }
  function canSubmitNow() {
    if (busy || !savedMatchesDraft()) return false;
    const key = planKey(els.plan.value);
    if (key === null || saved.key !== key) return false;
    return !!(preview && preview.ready && preview.key === key && preview.editGen === editGen && preview.draftId === els.draft.value && preview.revision === els.rev.value);
  }
  function update(){
    const chosen = !!scopeValue(); const save = byId("reorg-save");
    els.submit.disabled = !canSubmitNow();
    if (els.preview) els.preview.disabled = busy || !chosen;
    if (save) save.disabled = busy || !chosen;
    if (els.abandon) els.abandon.disabled = busy || !chosen;
    els.preview?.setAttribute("aria-busy", busy ? "true" : "false");
    updateTrialControls();
  }
  function beginOp(){ const tok = ++opSeq; activeOp = tok; return tok; }
  function isActive(tok, gen){ return tok === activeOp && gen === scopeGen; }
  function resetForScope(){
    current = null; busy = false; activeOp = 0; editGen++; saved = {key: null, draftId: "", revision: ""}; preview = null;
    els.draft.value = ""; els.rev.value = ""; els.plan.value = ""; clearPreviewOutput(); els.abandon.hidden = true;
    listItems = []; syncRetryEntries.clear(); syncRefreshEntries.clear(); syncReadSerial = 0; syncItemReads.clear();
    setError(""); setStatus(""); resetTrialWorkspace(); resetMergeWorkspace();
    const builders = byId("reorg-task-builders"); if (builders) builders.open = true;
  }
  function compactTaskBuilders(){
    let details = byId("reorg-task-builders");
    if (!details) {
      const merge = byId("reorg-ordinary-merge"), split = byId("reorg-ordinary-split");
      if (!merge || !split || !merge.parentNode) return;
      const parent = merge.parentNode;
      details = document.createElement("details"); details.id = "reorg-task-builders"; details.className = "reorg-advanced";
      const summary = document.createElement("summary"); summary.textContent = "另建合并或拆分（展开普通编辑器）";
      details.append(summary, merge, split); parent.append(details);
    }
    details.open = false;
  }
  function msg(e){ const raw = typeof e?.payload?.error === "string" ? e.payload.error : (e?.message || "请求失败，请稍后重试。"); return plainOperationMessage(raw); }
  async function refreshList(gen, s) {
    if (!s) { listSeq++; listItems = []; els.list.replaceChildren(); return; }
    const seq = ++listSeq, readSerial = ++syncReadSerial, editAt = editGen, editingAtStart = editorDirty();
    try {
      const data = await AdminUI.api("/api/reorg/list", {method:"POST", json:{account:s.account, room:s.room}});
      if (gen !== scopeGen || seq !== listSeq) return;
      renderList(data.items || [], gen, readSerial);
    } catch (e) {
      if (gen !== scopeGen || seq !== listSeq) return;
      // 列表失败只属于发起它的编辑代次；新输入在途或仍有未保存草稿时不得占据编辑器的错误提示。
      if (editGen !== editAt || editingAtStart || editorDirty()) return;
      setError(msg(e));
    }
  }
  async function reload(){ const gen = scopeGen; const s = scopeValue(); if (!s) return; await refreshList(gen, s); }
  async function loadOptions(){
    const data = await AdminUI.api("/api/reorg/options", {method:"POST", json:{}});
    scopes = data.groups || [];
    serverSelector = data && data.selector && typeof data.selector === "object" ? data.selector : null;
    setupMergeSelectorOptions();
    els.scope.replaceChildren(new Option("请选择账号与群", ""));
    scopes.forEach((s, i) => els.scope.add(new Option((s.owner || "账号") + " · " + s.name, i)));
    if (!scopes.length) { setError("没有已启用的账号与群授权。"); update(); return; }
    if (entry) {
      const i = scopes.findIndex(s => Number(s.account) === entry.account && Number(s.room) === entry.room);
      if (!entry.account || !entry.room || (entryParams.has("draft") && !entry.draft) || i < 0) {
        els.scope.value = ""; setError("工作稿链接的账号、群或草稿无效，或授权已失效；请选择有权使用的范围。"); update(); return;
      }
      els.scope.value = String(i);
      const expectedGen = scopeGen + 1;
      await switchScope();
      // A→B→A is still a different visit: never load an old entry after a user's switch.
      if (entry.draft && scopeGen === expectedGen) await loadDraft(entry.draft);
      return;
    }
    let remembered = ""; try { remembered = localStorage.getItem("studio.scope") || ""; } catch {}
    let i = scopes.findIndex(s => s.account + "/" + s.room === remembered); if (i < 0) i = 0;
    els.scope.value = String(i);
    await switchScope();
  }
  async function switchScope(){
    const gen = ++scopeGen;
    resetForScope();
    const s = scopeValue();
    const label = byId("scope-label"), mobile = byId("mobile-group");
    if (label) {
      label.innerHTML = s ? "<small>" + esc(s.owner || "当前账号") + "</small><b>" + esc(s.name) + "</b>" : "请选择账号与群";
      label.title = s ? (s.owner || "当前账号") + " · " + s.name : "请选择账号与群";
    }
    if (mobile) mobile.textContent = s ? s.name : "";
    AdminUI.setScope?.(s?.account, s?.room);
    els.list.replaceChildren();
    update();
    if (!s) { listSeq++; return; }
    if (ordinaryMergeAvailable()) loadMergeObjects(1);
    await refreshList(gen, s);
  }
  const reorgWorldLabels = { draft: "草稿（尚未提交）", pending: "待人工审核（尚未应用）", applied: "正式已应用", reverted: "正式已补偿（原应用已撤销）", conflict: "存在冲突（待处理）", rejected: "审核未通过（未应用）", abandoned: "已放弃（未应用）" };
  const reorgSyncLabels = { pending: "等待同步", syncing: "同步中", synced: "已同步", stale: "需重新同步", failed: "同步失败", not_applicable: "无需同步" };
  const reorgSyncErrorHints = {
    index_unavailable: "检索索引缺失、路径不可用或无法打开。请初始化或重建独立检索索引后再重试同步。",
    index_not_independent: "正式知识库与检索索引不能指向同一文件。请修正索引路径配置后重试同步。",
    index_stale: "检索索引落后于正式知识。请点击“重试同步”重建索引。",
    sync_interrupted: "上一次索引同步没有正常结束。可点击“重试同步”重新开始。",
    index_verification_failed: "索引写入后核对不一致。可点击“重试同步”再次重建。",
    index_failed: "本次写入检索索引未成功。请检查索引是否可写或已损坏，然后点击“重试同步”。",
    worklog_unavailable: "同步记录暂时不可用。可稍后点击“重试同步”或“刷新同步状态”。",
    sync_receipt_failed: "索引可能已重建但同步回执未保存。可点击“重试同步”核对并补记。",
    sync_lease_lost: "同步任务被另一尝试接管。请点击“刷新同步状态”查看最新结果，不要重复提交。",
    sync_in_progress: "已有索引同步正在进行。请稍后点击“刷新同步状态”，不要重复提交。",
    index_unverified: "暂时无法核对索引是否一致。请点击“刷新同步状态”重新核对。",
    reorg_index_failed: "检索索引同步未成功。请检查索引状态后按提示重试。"
  };
  function isSyncEligibleWorld(status){ return status === "applied" || status === "reverted"; }
  function reorgSyncLabel(status){ return reorgSyncLabels[status] || "状态待刷新"; }
  function syncErrorHint(sync, status, eligible){
    if (!eligible) return "尚未应用到正式知识，索引无需同步。";
    if (!sync) return "尚未取得索引同步状态，请点击“刷新同步状态”从服务器重新核对。";
    const err = sync.error && typeof sync.error === "object" ? sync.error : {};
    const code = typeof err.code === "string" ? err.code : "";
    const server = typeof err.message === "string" && err.message.trim() ? plainOperationMessage(err.message) : "";
    if (status === "synced") return "正式结果与检索索引一致，无需操作。";
    if (status === "pending") return "正式结果已生效，正在等待写入检索索引。" + (sync.retryable === true ? "可点击“重试同步”立即处理。" : "请稍后点击“刷新同步状态”。");
    if (status === "syncing") return "正式结果已生效，索引正在同步。请稍后点击“刷新同步状态”查看结果，不会自动轮询。";
    if (status === "stale") return "正式结果已生效，但检索索引落后或缺失，需要重新同步。" + (sync.retryable === true ? "请点击“重试同步”。" : "请点击“刷新同步状态”核对。");
    if (status === "failed") {
      if (code === "sync_in_progress" || code === "sync_lease_lost") return "正式结果已生效，索引同步状态刚刚变化。" + (reorgSyncErrorHints[code]);
      const advice = reorgSyncErrorHints[code] || (server && server !== "请求失败，请稍后重试。" ? server : "检索索引暂时无法同步。请检查索引后点击“重试同步”。");
      return "正式结果已生效，仅检索索引同步失败，与人工审核结果无关。" + advice + (sync.retryable === true ? "" : " 当前状态不可重试，请先刷新同步状态。");
    }
    return "正式结果不受索引状态影响。请点击“刷新同步状态”从服务器重新获取索引状态。";
  }
  function syncAttemptsLabel(sync, status){ if (!sync) return "尚未取得同步记录"; const attempts = Number.isFinite(Number(sync.attempts)) ? Math.max(0, Math.trunc(Number(sync.attempts))) : 0; return attempts > 0 ? "已尝试同步 " + attempts + " 次" : "尚未尝试同步"; }
  function renderSyncBox(card, item, id){
    const world = String(item.status || ""); const eligible = isSyncEligibleWorld(world);
    const sync = item.sync && typeof item.sync === "object" ? item.sync : null;
    const status = sync ? String(sync.status || item.sync_status || "") : (eligible ? String(item.sync_status || "") : "not_applicable");
    const box = document.createElement("div"); box.className = "reorg-sync"; box.dataset.syncBox = ""; box.dataset.syncStatus = status || "unknown";
    const head = document.createElement("div"); head.className = "reorg-sync-head"; head.append(document.createTextNode("索引同步状态：")); const label = document.createElement("span"); label.className = "reorg-sync-badge"; label.dataset.syncLabel = ""; label.textContent = reorgSyncLabel(status); head.append(label); box.append(head);
    const hint = document.createElement("p"); hint.className = "reorg-sync-hint"; hint.dataset.syncHint = ""; hint.textContent = syncErrorHint(sync, status, eligible) + (item._syncNotice ? " " + String(item._syncNotice) : ""); box.append(hint);
    const attempts = document.createElement("p"); attempts.className = "reorg-sync-attempts"; attempts.dataset.syncAttempts = ""; attempts.textContent = eligible ? syncAttemptsLabel(sync, status) : "尚未应用，不需要写入检索索引。"; box.append(attempts);
    if (eligible) {
      const retryPending = syncRetryEntries.has(id), refreshPending = syncRefreshEntries.has(id); const actions = document.createElement("div"); actions.className = "reorg-sync-actions";
      if (sync && sync.retryable === true) { const retry = document.createElement("button"); retry.type = "button"; retry.className = "btn"; retry.dataset.retrySync = String(id); retry.disabled = retryPending || refreshPending; retry.textContent = retryPending ? "正在重试同步…" : (refreshPending ? "正在刷新状态…" : "重试同步"); actions.append(retry); }
      const refresh = document.createElement("button"); refresh.type = "button"; refresh.className = "btn btn-quiet"; refresh.dataset.syncRefresh = String(id); refresh.disabled = retryPending || refreshPending; refresh.textContent = refreshPending ? "正在刷新状态…" : (retryPending ? "正在重试同步…" : "刷新同步状态"); actions.append(refresh); box.append(actions);
    }
    card.append(box);
  }
  function renderListCards(){
    els.list.replaceChildren();
    if(!listItems.length){ const p=document.createElement("p");p.className="empty";p.textContent="还没有重组变更集。";els.list.append(p);return; }
    listItems.forEach(item=>{
      const id = Number(item.id); const card=document.createElement("article"); card.className="reorg-card"; card.dataset.changesetId=String(id); card.dataset.worldStatus=String(item.status || "");
      const h=document.createElement("h3"); h.textContent="#"+item.id+" · "+(item.title||"未命名变更集"); card.append(h);
      const formal=document.createElement("p"); formal.className="reorg-card-status"; formal.dataset.formalStatus=""; formal.textContent=(reorgWorldLabels[item.status] || "状态处理中")+" · 修订 "+item.revision+(item.proposal_id?" · 提案 #"+item.proposal_id:""); card.append(formal);
      renderSyncBox(card, item, id);
      const row=document.createElement("div");row.className="reorg-actions";
      if(item.status==="draft"){const b=document.createElement("button");b.type="button";b.className="btn";b.dataset.load=String(item.id);b.textContent="载入编辑";row.append(b);}
      if(item.proposal_id){const a=document.createElement("a");a.className="text-link";a.setAttribute("href","/inbox/"+item.proposal_id);a.textContent="查看审核/结果";row.append(a);}
      if(item.status==="applied"){const b=document.createElement("button");b.type="button";b.className="btn";b.dataset.comp=String(item.id);b.textContent="生成补偿提案";row.append(b);}
      card.append(row);els.list.append(card);
    });
  }
  function normalizeSyncItem(item, gen, readSerial){ const copy = Object.assign({}, item); if (!(copy.sync && typeof copy.sync === "object")) { const top = extractSyncView(copy); if (top) copy.sync = top; } syncItemReads.set(Number(copy.id), {gen, serial:readSerial}); return copy; }
  function renderList(items, gen, readSerial){
    const incoming = Array.isArray(items) ? items.filter(item => item && typeof item === "object") : []; const previous = new Map(listItems.map(item => [Number(item.id), item])); const ids = new Set();
    listItems = incoming.map(item => {
      const id = Number(item.id); ids.add(id); const stamp = syncItemReads.get(id);
      // 本次列表较晚发起但未必比单项回读新：较新的单项结果优先保留该行；其余行仍采用本列表快照。
      if (stamp && stamp.gen === gen && stamp.serial > readSerial) { const newer = previous.get(id); if (newer) return newer; }
      return normalizeSyncItem(item, gen, readSerial);
    });
    for (const key of Array.from(syncItemReads.keys())) { if (!ids.has(key)) syncItemReads.delete(key); }
    renderListCards();
  }
  function extractSyncView(obj){ if (!obj || typeof obj !== "object") return null; if (obj.sync && typeof obj.sync === "object") return Object.assign({}, obj.sync); if (typeof obj.sync_status === "string") return { status:obj.sync_status, label:obj.label, attempts:obj.attempts, retryable:obj.retryable === true, error:obj.error && typeof obj.error === "object" ? obj.error : (obj.code ? {code:obj.code, message:typeof obj.error === "string" ? obj.error : ""} : null), in_sync:obj.in_sync, index_checked:obj.index_checked, index_available:obj.index_available, worklog_available:obj.worklog_available }; return null; }
  function syncReadIsCurrentOrNewer(id, gen, serial){ const stamp = syncItemReads.get(id); return !stamp || stamp.gen !== gen || serial >= stamp.serial; }
  function applySyncOverride(id, view, gen, worldStatus, readSerial){ if (gen !== scopeGen || !view || !Number.isFinite(readSerial)) return false; const item = listItems.find(x => Number(x.id) === Number(id)); if (!item) return false; const stamp = syncItemReads.get(id); if (stamp && stamp.gen === gen && stamp.serial > readSerial) return false; item.sync = Object.assign({}, view); item.sync_status = String(view.status || ""); if (typeof worldStatus === "string" && worldStatus) item.status = worldStatus; syncItemReads.set(id, {gen, serial:readSerial}); renderListCards(); return true; }
  function markSyncUnverified(id, gen, serial, note, provisional){ if (gen !== scopeGen || !syncReadIsCurrentOrNewer(id, gen, serial)) return false; const item = listItems.find(x => Number(x.id) === Number(id)); if (!item) return false; item.sync = {status:"unknown", label:"状态待刷新", retryable:false, error:null, attempts:provisional ? provisional.attempts : undefined}; item.sync_status = "unknown"; item._syncNotice = note; syncItemReads.set(id, {gen, serial}); renderListCards(); return true; }
  function attachSyncNoticeIfCurrent(id, gen, serial, note){ if (gen !== scopeGen || !syncReadIsCurrentOrNewer(id, gen, serial)) return false; const item = listItems.find(x => Number(x.id) === Number(id)); if (!item) return false; item._syncNotice = note; syncItemReads.set(id, {gen, serial}); renderListCards(); return true; }
  async function retryChangesetSync(id){
    if (!Number.isInteger(id) || syncRetryEntries.has(id) || syncRefreshEntries.has(id)) return; const s = scopeValue(); if (!s) return;
    const itemBefore = listItems.find(x => Number(x.id) === id);
    // 请求发出前再次按服务端当前回执校验：非正式已应用/已补偿，或不是 retryable===true，一律不发 retry_sync。
    if (!itemBefore || !isSyncEligibleWorld(itemBefore.status) || !itemBefore.sync || itemBefore.sync.retryable !== true) return;
    const gen = scopeGen, editAt = editGen, editingAtStart = editorDirty(); const retrySerial = ++syncReadSerial; const entry = {id, gen, serial:retrySerial}; syncRetryEntries.set(id, entry); delete itemBefore._syncNotice; renderListCards();
    if (editGen === editAt && !editingAtStart) setStatus("正在重试索引同步；正式结果不受影响。");
    let provisional = null, provisionalApplied = false, actionFailed = false, readbackSucceeded = false, readbackSerial = 0, finalView = null;
    try {
      const r = await AdminUI.api("/api/reorg/retry_sync", {method:"POST", json:{account:s.account, room:s.room, changeset_id:id}});
      if (gen !== scopeGen || syncRetryEntries.get(id) !== entry) return;
      if (!r || typeof r !== "object" || Number(r.changeset_id) !== id) throw new Error("重试回执与当前变更集不一致，已忽略。");
      provisional = extractSyncView(r);
    } catch (e) {
      if (gen !== scopeGen || syncRetryEntries.get(id) !== entry) return; actionFailed = true;
      const payload = e && e.payload && typeof e.payload === "object" ? e.payload : null; const view = extractSyncView(payload);
      if (view && (payload.changeset_id == null || Number(payload.changeset_id) === id)) { provisional = view; provisionalApplied = applySyncOverride(id, view, gen, payload.world_status, retrySerial); }
    }
    // 每次重试后都另起一个真实、单调递增的 sync_status 核对读；重试回执中的 synced 只是 provisional，不能自行宣告核实成功。
    readbackSerial = ++syncReadSerial;
    try {
      const st = await AdminUI.api("/api/reorg/sync_status", {method:"POST", json:{account:s.account, room:s.room, changeset_id:id}});
      if (gen !== scopeGen || syncRetryEntries.get(id) !== entry) return;
      if (!st || typeof st !== "object" || Number(st.changeset_id) !== id || (st.account_scope_id != null && Number(st.account_scope_id) !== Number(s.account)) || (st.group_scope_id != null && Number(st.group_scope_id) !== Number(s.room))) throw new Error("同步状态回执范围不一致，已忽略。");
      const view = extractSyncView(st); if (!view) throw new Error("同步状态回执缺少可展示状态。");
      readbackSucceeded = true; finalView = view; const applied = applySyncOverride(id, view, gen, st.world_status, readbackSerial); const itemNow = listItems.find(x => Number(x.id) === id); if (applied && itemNow) delete itemNow._syncNotice;
    } catch (e2) {
      if (gen !== scopeGen || syncRetryEntries.get(id) !== entry) return;
      const unverifiedNote = "状态回读未完成，索引同步状态待刷新。请稍后点击“刷新同步状态”重新核对；正式结果不受影响。";
      if (provisional && provisional.status === "synced") {
        // 重试响应即使声称 synced，只要后续核对失败，就只能标为未核实/待刷新；绝不能保留 provisional 作为已同步证据。
        markSyncUnverified(id, gen, readbackSerial, unverifiedNote, provisional);
      } else if (provisional && provisionalApplied) {
        attachSyncNoticeIfCurrent(id, gen, retrySerial, "状态回读未完成，可稍后点击“刷新同步状态”；正式结果不受影响。");
      } else {
        attachSyncNoticeIfCurrent(id, gen, readbackSerial, unverifiedNote);
      }
    } finally {
      if (gen === scopeGen && syncRetryEntries.get(id) === entry) {
        syncRetryEntries.delete(id); renderListCards();
        if (editGen === editAt && !editorDirty()) {
          const done = listItems.find(x => Number(x.id) === id); const stampNow = syncItemReads.get(id);
          // 只有本次核对成功，或被更晚发起且已返回的独立读确认，才可显示完成；provisional 从不作为确认依据。
          const newerVerified = !readbackSucceeded && !!stampNow && stampNow.gen === gen && stampNow.serial > readbackSerial;
          if (done && done.sync && done.sync.status === "synced" && ((readbackSucceeded && finalView && finalView.status === "synced") || newerVerified)) setStatus("索引同步完成：正式结果与检索索引一致。");
          else if (readbackSucceeded && finalView) setStatus("已重新读取索引同步状态，请查看列表确认。");
          else setStatus("索引同步状态待刷新：尚未核实最新状态，正式结果不受影响，请稍后点击“刷新同步状态”核对。");
        }
      }
    }
  }
  async function refreshSyncStatus(id){
    if (!Number.isInteger(id) || syncRetryEntries.has(id) || syncRefreshEntries.has(id)) return; const s = scopeValue(); if (!s) return;
    const gen = scopeGen, editAt = editGen, editingAtStart = editorDirty(); const readSerial = ++syncReadSerial; const entry = {id, gen, serial:readSerial}; syncRefreshEntries.set(id, entry); const currentItem = listItems.find(x => Number(x.id) === id); if (currentItem) delete currentItem._syncNotice; renderListCards();
    if (editGen === editAt && !editingAtStart) setStatus("正在刷新索引同步状态…");
    let refreshed = false, failureText = "";
    try {
      const st = await AdminUI.api("/api/reorg/sync_status", {method:"POST", json:{account:s.account, room:s.room, changeset_id:id}});
      if (gen !== scopeGen || syncRefreshEntries.get(id) !== entry) return;
      if (!st || typeof st !== "object" || Number(st.changeset_id) !== id || (st.account_scope_id != null && Number(st.account_scope_id) !== Number(s.account)) || (st.group_scope_id != null && Number(st.group_scope_id) !== Number(s.room))) throw new Error("同步状态回执范围不一致，已忽略。");
      const view = extractSyncView(st); if (!view) throw new Error("同步状态回执缺少可展示状态。"); const applied = applySyncOverride(id, view, gen, st.world_status, readSerial); refreshed = true; const itemNow = listItems.find(x => Number(x.id) === id); if (applied && itemNow) delete itemNow._syncNotice;
    } catch (e) {
      if (gen !== scopeGen || syncRefreshEntries.get(id) !== entry) return; const payload = e && e.payload && typeof e.payload === "object" ? e.payload : null; const view = extractSyncView(payload);
      if (view && (payload.changeset_id == null || Number(payload.changeset_id) === id)) { applySyncOverride(id, view, gen, payload.world_status, readSerial); }
      failureText = payload && typeof payload.error === "string" ? plainOperationMessage(payload.error) : "同步状态刷新请求未完成。"; attachSyncNoticeIfCurrent(id, gen, readSerial, "状态刷新未完成：" + failureText + " 正式结果不受影响，请稍后重试。");
    } finally {
      if (gen === scopeGen && syncRefreshEntries.get(id) === entry) { syncRefreshEntries.delete(id); renderListCards(); if (editGen === editAt && !editorDirty()) setStatus(refreshed ? "已重新读取索引同步状态，请查看列表。" : "索引同步状态刷新未完成；正式结果不受影响，请稍后重试。"); }
    }
  }

  // ── 同题试查：显式手动运行；计分成功才绑定当前稿，保存/送审仅携带已核实问题 ────────────────
  function isRecognizedTrialStatus(status){ return TRIAL_RECOGNIZED_STATUSES.has(String(status == null ? "" : status)); }
  function isTrialScoredResult(result){ return !!(result && typeof result === "object" && TRIAL_SCORED_STATUSES.has(String(result.status)) && result.executed !== false); }
  function trialList(value){ return Array.isArray(value) ? value : []; }
  function trialQuestionsEqual(a, b){ return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => String(v) === String(b[i])); }
  function renderTrialInto(container, result, opts){
    opts = opts || {}; if (!container) return; container.replaceChildren(); container.className = "reorg-trial-result"; container.dataset.trialResult = ""; container.dataset.trialStatus = String(result.status || "unknown"); container.dataset.trialSource = String(opts.source || "explicit"); container.hidden = false;
    const head = uiEl("div", "reorg-trial-head"); head.append(uiEl("strong", "", "服务端试查结果")); head.append(uiEl("span", "reorg-trial-badge", TRIAL_STATUS_LABELS[result.status] || "试查状态待确认")); container.append(head);
    if (opts.sourceLabel) container.append(uiEl("p", "reorg-trial-source muted", "数据来源：" + String(opts.sourceLabel)));
    if (typeof result.reason === "string" && result.reason.trim()) { const reason = uiEl("p", "reorg-trial-reason", result.reason); reason.dataset.trialReason = ""; container.append(reason); }
    const summary = result.summary && typeof result.summary === "object" ? result.summary : null;
    if (summary && isTrialScoredResult(result)) { const count = key => { const n = Number(summary[key]); return Number.isFinite(n) && n >= 0 ? Math.trunc(n) : 0; }; const stats = uiEl("p", "reorg-trial-summary", "题目统计：有改善 " + count("improved") + " 题 · 没有变化 " + count("unchanged") + " 题 · 有得有失 " + count("mixed") + " 题 · 有退步 " + count("regressed") + " 题。"); stats.dataset.trialSummary = ""; container.append(stats); }
    const cases = trialList(result.cases).filter(c => c && typeof c === "object");
    if (cases.length) {
      const list = uiEl("div", "reorg-trial-cases");
      cases.forEach((c, index) => {
        const beforeTargets = trialList(c.target_before), afterTargets = trialList(c.target_after), beforeAll = trialList(c.before_object_ids), afterAll = trialList(c.after_object_ids), gained = trialList(c.gained_targets), lost = trialList(c.lost_targets); const change = String(c.change || "unchanged");
        const row = uiEl("article", "reorg-trial-case"); row.dataset.trialCase = String(index); row.dataset.trialChange = change; row.dataset.trialBeforeHits = String(beforeTargets.length); row.dataset.trialAfterHits = String(afterTargets.length); row.dataset.trialGained = String(gained.length); row.dataset.trialLost = String(lost.length); row.dataset.trialBeforeCandidates = String(beforeAll.length); row.dataset.trialAfterCandidates = String(afterAll.length);
        row.append(uiEl("h4", "", c.question == null ? "（未提供问题文本）" : String(c.question)));
        row.append(uiEl("p", "reorg-trial-change", "变化：" + (TRIAL_CHANGE_LABELS[change] || "结果待核对")));
        row.append(uiEl("p", "reorg-trial-hits", "目标对象入选：试查前 " + beforeTargets.length + " 个 → 试查后 " + afterTargets.length + " 个；新增命中 " + gained.length + " 个，丢失 " + lost.length + " 个。"));
        row.append(uiEl("p", "reorg-trial-candidates", "本地召回候选对象：试查前 " + beforeAll.length + " 个 → 试查后 " + afterAll.length + " 个。"));
        list.append(row);
      });
      container.append(list);
    } else if (isTrialScoredResult(result)) { container.append(uiEl("p", "muted", "服务端未返回逐题前后对照明细，可查看高级原始结果。")); }
    container.append(uiEl("p", "reorg-trial-meaning", "说明：以上仅为隔离副本中普通本地检索的对象入选对照，只比较重组后仍有效的本地目标对象是否进入候选；这是本地对象入选结果，不是模型评分，也不代表回答质量或收益保证。"));
    if (opts.includeRaw) { const details = uiEl("details", "reorg-advanced reorg-trial-raw"); details.append(uiEl("summary", "", "高级：查看本次试查原始 JSON")); const pre = uiEl("pre", "reorg-pre", JSON.stringify(result, null, 2)); pre.dataset.trialRaw = ""; details.append(pre); container.append(details); }
  }
  function setTrialError(text){ const el = byId("reorg-trial-error"); if (!el) return; el.hidden = !text; el.textContent = text || ""; }
  function setTrialStatus(text){ const el = byId("reorg-trial-status"); if (el) el.textContent = text || ""; }
  function clearTrialResultView(){ const root = byId("reorg-trial-result"); if (!root) return; root.hidden = true; root.textContent = ""; delete root.dataset.trialStatus; delete root.dataset.trialSource; }
  function updateTrialControls(){ const btn = byId("reorg-trial-run"); if (!btn) return; btn.disabled = !!trialRunning || busy || !scopeValue(); btn.textContent = trialRunning ? "正在试查…" : "运行同题试查"; btn.setAttribute("aria-busy", trialRunning ? "true" : "false"); }
  function resetTrialWorkspace(){ trialEpoch++; trialRunning = null; trialBinding = null; trialResult = null; trialResultSource = ""; const qEl = byId("reorg-trial-questions"); if (qEl) qEl.value = ""; clearTrialResultView(); setTrialError(""); setTrialStatus(""); updateTrialControls(); }
  function invalidateTrialBinding(reason){
    const had = !!(trialBinding || trialResult || trialRunning); trialEpoch++; trialRunning = null; trialBinding = null; trialResult = null; trialResultSource = ""; clearTrialResultView(); setTrialError("");
    if (reason === "questions") { if (had) setTrialStatus("试查问题已修改，原试查结果已失效；请重新运行同题试查。"); }
    else if (reason === "edit") { if (had) setTrialStatus("当前稿已修改，原试查结果已失效；请重新运行同题试查。"); }
    else if (reason === "conflicts") { if (had) setTrialStatus("当前计划存在冲突，原试查结果已失效；请先处理冲突后重新试查。"); }
    else if (reason === "rerun") { setTrialStatus("正在准备新的同题试查…"); }
    else if (reason === "draft") { if (had) setTrialStatus("当前稿已切换，原试查结果已失效；请重新运行同题试查。"); }
    else if (reason === "submitted") { setTrialStatus("原试查绑定已随送审结束；如新建草稿请重新试查。"); }
    else if (had) setTrialStatus("原试查结果已失效，请重新运行同题试查。");
    updateTrialControls();
  }
  function parseTrialQuestions(){
    const el = byId("reorg-trial-questions"); const raw = el ? String(el.value || "") : ""; const questions = raw.split(/\r?\n/).map(line => line.trim()).filter(line => line.length > 0);
    if (!questions.length) return {error:"请输入至少一个试查问题（每行一个）。"};
    if (questions.length > 12) return {error:"同题试查最多支持 12 条问题，当前 " + questions.length + " 条；请删减后再试。"};
    for (let i = 0; i < questions.length; i += 1) { if (pyLen(questions[i]) > 1000) return {error:"第 " + (i + 1) + " 条试查问题超过 1000 字，请缩短后再试。"}; }
    const seen = new Map(); for (let i = 0; i < questions.length; i += 1) { if (seen.has(questions[i])) return {error:"试查问题不能重复：第 " + (i + 1) + " 条与第 " + (seen.get(questions[i]) + 1) + " 条相同，请合并后再试。"}; seen.set(questions[i], i); }
    return {questions};
  }
  function currentTrialQuestionsForCarry(){
    if (!trialBinding || trialBinding.gen !== scopeGen || trialBinding.editGen !== editGen) return null; const text = els.plan.value; if (text !== trialBinding.planText || planKey(text) !== trialBinding.planKey) return null; if (!isTrialScoredResult(trialBinding.result)) return null;
    const parsed = parseTrialQuestions(); if (parsed.error || !trialQuestionsEqual(parsed.questions, trialBinding.questions)) return null; return trialBinding.questions.slice();
  }
  async function doTrial(){
    if (trialRunning || busy) return; setTrialError(""); const parsed = parseTrialQuestions(); if (parsed.error) { setTrialError(parsed.error); return; }
    let plan; try { plan = JSON.parse(els.plan.value); } catch { setTrialError("当前计划不是有效 JSON，无法试查；输入已保留。"); return; } const s = scopeValue(); if (!s) { setTrialError("请先选择账号与群。"); return; }
    invalidateTrialBinding("rerun"); const gen = scopeGen, editAt = editGen, sentText = els.plan.value, sentKey = planKey(sentText), epoch = trialEpoch, sentQuestions = parsed.questions.slice(); const token = ++trialTokenSeq; const run = {token, gen, editAt, epoch, sentText, sentKey, questions:sentQuestions}; trialRunning = run; setTrialError(""); setTrialStatus("正在运行同题试查…"); updateTrialControls();
    try {
      // 显式 POST /api/reorg/trial：仅账号/群、当前计划和逐行问题；评估目标完全由服务端推导，不传任何对象编号。
      const r = await AdminUI.api("/api/reorg/trial", {method:"POST", json:{account:s.account, room:s.room, plan, questions:sentQuestions}});
      if (trialRunning !== run || gen !== scopeGen || epoch !== trialEpoch || editAt !== editGen || els.plan.value !== sentText) return;
      const nowQuestions = parseTrialQuestions(); if (nowQuestions.error || !trialQuestionsEqual(nowQuestions.questions, sentQuestions)) return;
      if (!r || typeof r !== "object" || typeof r.status !== "string") throw new Error("试查回执格式无效，请稍后重试。");
      trialRunning = null; const boundEpoch = ++trialEpoch; trialResult = r; trialResultSource = "explicit"; const root = byId("reorg-trial-result");
      if (isTrialScoredResult(r)) {
        const actualQuestions = Array.isArray(r.questions) && r.questions.length ? r.questions.map(String) : sentQuestions.slice(); trialBinding = {questions:actualQuestions, gen, editGen:editAt, planText:sentText, planKey:sentKey, epoch:boundEpoch, result:r};
        renderTrialInto(root, r, {source:"explicit", sourceLabel:"显式同题试查（已绑定当前稿与问题）", includeRaw:true}); setTrialStatus("试查完成并已绑定当前稿；保存或送审时会携带这组问题，并回显服务端实际试查结果。");
      } else {
        trialBinding = null; renderTrialInto(root, r, {source:"explicit", sourceLabel:"显式同题试查（未完成计分，不会自动携带）", includeRaw:true}); setTrialStatus(r.status === "failed" ? "试查未完成；这组问题不会随保存或送审携带，请按原因处理后重试。" : "本次未评分；这组问题不会随保存或送审携带，请调整计划或问题后重试。");
      }
      updateTrialControls();
    } catch (e) {
      if (trialRunning !== run || gen !== scopeGen || epoch !== trialEpoch || editAt !== editGen || els.plan.value !== sentText) return; trialRunning = null; trialBinding = null; trialResult = null; trialResultSource = ""; clearTrialResultView(); setTrialError("同题试查未完成：" + msg(e) + " 当前输入已保留。"); setTrialStatus(""); updateTrialControls();
    } finally { if (trialRunning === run) { trialRunning = null; updateTrialControls(); } }
  }
  function reconcileTrialAfterServerSave(actual, sentBinding, sentEpoch, sentQuestions){
    if (!sentBinding || trialBinding !== sentBinding || trialEpoch !== sentEpoch || !sentBinding.questions) return;
    const root = byId("reorg-trial-result");
    if (!actual || typeof actual !== "object" || !isRecognizedTrialStatus(actual.status)) {
      trialEpoch++; trialBinding = null; trialResult = null; trialResultSource = ""; clearTrialResultView(); setTrialStatus("保存回执未包含可核对的实际试查结果，原问题绑定已失效；请在送审前重新运行同题试查。"); updateTrialControls(); return;
    }
    if (isTrialScoredResult(actual)) {
      const actualQuestions = Array.isArray(actual.questions) && actual.questions.length ? actual.questions.map(String) : sentQuestions.slice();
      trialBinding = {questions:actualQuestions, gen:scopeGen, editGen:editGen, planText:els.plan.value, planKey:planKey(els.plan.value), epoch:trialEpoch, result:actual}; trialResult = actual; trialResultSource = "server-save";
      renderTrialInto(root, actual, {source:"server-save", sourceLabel:"服务端实际试查（保存草稿回显，问题仍绑定当前稿）", includeRaw:false});
      setTrialStatus("服务端实际试查结果如上；这组问题仍绑定当前稿，可在送审时携带。"); updateTrialControls(); return;
    }
    trialEpoch++; trialBinding = null; trialResult = actual; trialResultSource = "server-save";
    renderTrialInto(root, actual, {source:"server-save", sourceLabel:"服务端实际试查（保存草稿回显，未完成计分或未核实，不再携带）", includeRaw:false});
    setTrialStatus("服务端实际试查未完成或未计分；原问题绑定已失效，不会继续随送审携带，请处理后重新试查。"); updateTrialControls();
  }
  function finishTrialAfterSubmit(actual, sentBinding, sentEpoch, sentQuestions){
    if (!sentBinding) return; const stillCurrent = trialBinding === sentBinding && trialEpoch === sentEpoch; trialEpoch++; trialRunning = null; trialBinding = null;
    if (stillCurrent) {
      const root = byId("reorg-trial-result");
      if (actual && typeof actual === "object" && isRecognizedTrialStatus(actual.status)) { trialResult = actual; trialResultSource = "server-submit"; renderTrialInto(root, actual, {source:"server-submit", sourceLabel:"送审时服务端实际试查（已随送审回显，问题绑定结束）", includeRaw:false}); setTrialStatus("以上为送审回显的服务端实际试查结果；绑定已随送审结束，如新建草稿请重新试查。"); }
      else { trialResult = null; trialResultSource = ""; clearTrialResultView(); setTrialStatus("送审回执未包含可展示的实际试查结果；如新建草稿请重新试查。"); }
    }
    updateTrialControls();
  }
  function restoreTrialFromDraftPreview(actual, planText){
    if (!actual || typeof actual !== "object" || !isRecognizedTrialStatus(actual.status)) return; const root = byId("reorg-trial-result"); const qEl = byId("reorg-trial-questions"); const questions = Array.isArray(actual.questions) ? actual.questions.filter(q => typeof q === "string" && q.trim()) : [];
    if (isTrialScoredResult(actual) && questions.length) {
      if (qEl) qEl.value = questions.join("\n"); const epoch = ++trialEpoch; trialBinding = {questions:questions.slice(), gen:scopeGen, editGen:editGen, planText:planText, planKey:planKey(planText), epoch, result:actual}; trialResult = actual; trialResultSource = "server-draft";
      renderTrialInto(root, actual, {source:"server-draft", sourceLabel:"已保存草稿携带的服务端实际试查（已恢复当前稿绑定）", includeRaw:false}); setTrialStatus("已恢复草稿保存的实际试查结果与问题；送审时可携带这组已核实问题。");
    } else {
      if (qEl && questions.length) qEl.value = questions.join("\n"); trialBinding = null; trialResult = actual; trialResultSource = "server-draft";
      renderTrialInto(root, actual, {source:"server-draft", sourceLabel:"已保存草稿携带的服务端实际试查（未完成计分或未核实，不会自动携带）", includeRaw:false}); setTrialStatus("草稿保存的试查未完成或未计分，不会自动随送审携带；请重新试查。");
    }
    updateTrialControls();
  }
  async function loadDraft(id){
    if (busy) return;
    const s = scopeValue(); if (!s) return;
    setError(""); const gen = scopeGen, tok = beginOp(), editAt = editGen; busy = true; setStatus("正在载入草稿 #" + id + "…"); update();
    try {
      const d = await AdminUI.api("/api/reorg/get", {method:"POST", json:{account:s.account, room:s.room, changeset_id:Number(id)}});
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt) { setStatus("载入结果到达时编辑内容已变化，已保留当前输入；草稿未关联，请核对后保存。"); return; }
      if (!d || Number(d.id) !== Number(id) || !d.plan ||
          Number(d.plan.account_scope_id === undefined ? d.account_scope_id : d.plan.account_scope_id) !== Number(s.account) ||
          Number(d.plan.group_scope_id === undefined ? d.group_scope_id : d.plan.group_scope_id) !== Number(s.room) ||
          (d.account_scope_id !== undefined && Number(d.account_scope_id) !== Number(s.account)) ||
          (d.group_scope_id !== undefined && Number(d.group_scope_id) !== Number(s.room))) {
        setError("返回的工作稿与当前账号、群或指定编号不符，已忽略。"); return;
      }
      if (d.status !== "draft") { setError("只有草稿可编辑。"); return; }
      current = d;
      const text = JSON.stringify(d.plan, null, 2);
      els.plan.value = text; els.draft.value = String(d.id); els.rev.value = String(d.revision); resetTrialWorkspace(); if (d.preview && typeof d.preview === "object") showReceipt("draft", d.preview);
      saved = {key: planKey(text), draftId: String(d.id), revision: String(d.revision)};
      adoptExternalMergePlan();
      preview = d.preview ? {key: saved.key, draftId: saved.draftId, revision: saved.revision, editGen: editAt, ready: !!d.preview.ready, data: d.preview} : null;
      if (d.preview && d.preview.ready) restoreTrialFromDraftPreview(d.preview.trial, text);
      els.abandon.hidden = false;
      if (entry && Number(id) === entry.draft && Number(s.account) === entry.account && Number(s.room) === entry.room) compactTaskBuilders();
      setStatus("已载入草稿 #" + d.id + " · 修订 " + d.revision);
    } catch (e) {
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt) { setStatus("载入请求未应用；当前编辑内容已保留。"); return; }
      setError(msg(e));
    }
    finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  async function doPreview(){
    if (busy) return;
    setError("");
    let plan; try { plan = JSON.parse(els.plan.value); } catch { setError("计划不是有效 JSON，输入已保留。"); return; }
    const s = scopeValue(); if (!s) { setError("请选择账号与群。"); return; }
    const gen = scopeGen, tok = beginOp(), editAt = editGen;
    const sentText = els.plan.value, sentKey = planKey(sentText), draftAt = els.draft.value, revAt = els.rev.value;
    busy = true; setStatus("正在预览当前内容…"); update();
    try {
      const p = await AdminUI.api("/api/reorg/preview", {method:"POST", json:{account:s.account, room:s.room, plan}});
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt || els.plan.value !== sentText || els.draft.value !== draftAt || els.rev.value !== revAt) {
        setStatus("编辑内容已在预览期间变化，本次预览结果已忽略；请重新预览。");
        return;
      }
      showReceipt("preview", p);
      noteMergePreviewConflicts(p);
      if (!p || p.ready === false || (Array.isArray(p.conflicts) && p.conflicts.length > 0)) invalidateTrialBinding("conflicts");
      preview = {key: sentKey, draftId: draftAt, revision: revAt, editGen: editAt, ready: !!p.ready, data: p};
      if (p.ready) {
        const bound = savedMatchesDraft() && saved.key === sentKey && preview.draftId === els.draft.value && preview.revision === els.rev.value;
        setStatus(bound ? "预览通过，可以保存草稿或送审。" : "预览通过；当前内容尚未保存为该草稿修订，请先保存草稿再送审。");
      } else setStatus("仍有冲突/未解决项，请按预览逐项处理。");
    } catch (e) {
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt || els.plan.value !== sentText || els.draft.value !== draftAt || els.rev.value !== revAt) {
        setStatus("编辑内容已在预览期间变化，本次预览结果已忽略；请重新预览。");
        return;
      }
      if (preview && preview.key === sentKey && preview.draftId === draftAt && preview.revision === revAt) preview = null;
      setError(msg(e));
    } finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  async function doSave(){
    if (busy) return;
    setError("");
    let plan; try { plan = JSON.parse(els.plan.value); } catch { setError("计划不是有效 JSON，输入已保留。"); return; }
    const s = scopeValue(); if (!s) { setError("请选择账号与群。"); return; }
    const gen = scopeGen, tok = beginOp(), editAt = editGen;
    const sentText = els.plan.value, sentKey = planKey(sentText), draftAt = els.draft.value, revAt = els.rev.value;
    const carryQuestions = currentTrialQuestionsForCarry(); const sentTrialBinding = carryQuestions ? trialBinding : null, sentTrialEpoch = trialEpoch;
    const body = {plan}; if (draftAt) { body.draft_id = Number(draftAt); body.expected_revision = Number(revAt); } if (carryQuestions) body.questions = carryQuestions.slice();
    busy = true; setStatus("正在保存草稿…"); update();
    try {
      const r = await AdminUI.api("/api/reorg/save", {method:"POST", json:{account:s.account, room:s.room, ...body}});
      if (!isActive(tok, gen)) return;
      const newDraft = String(r.draft_id != null ? r.draft_id : (r.changeset_id != null ? r.changeset_id : draftAt));
      const newRev = String(r.revision != null ? r.revision : (Number(revAt) + 1));
      els.draft.value = newDraft; els.rev.value = newRev; els.abandon.hidden = false; current = null;
      saved = {key: sentKey, draftId: newDraft, revision: newRev};
      if (editGen === editAt && els.plan.value === sentText) {
        preview = {key: sentKey, draftId: newDraft, revision: newRev, editGen: editAt, ready: !!(r.preview && r.preview.ready), data: r.preview};
        showReceipt("save", r);
        const savedPreview = r.preview && typeof r.preview === "object" ? r.preview : null; const savedHasConflict = !!(savedPreview && (savedPreview.ready === false || (Array.isArray(savedPreview.conflicts) && savedPreview.conflicts.length > 0)));
        if (savedHasConflict) invalidateTrialBinding("conflicts");
        else if (sentTrialBinding) reconcileTrialAfterServerSave(savedPreview ? savedPreview.trial : null, sentTrialBinding, sentTrialEpoch, carryQuestions);
        setStatus(r.preview && r.preview.ready ? "已保存草稿 #" + newDraft + " · 修订 " + newRev + "；预览通过。" : "已保存草稿 #" + newDraft + " · 修订 " + newRev + "；预览仍有冲突/未解决项，请逐项处理。");
      } else {
        preview = null;
        setStatus("已保存草稿 #" + newDraft + " · 修订 " + newRev + "；当前输入已变化，请重新预览/保存后再送审。");
      }
      await refreshList(gen, s);
    } catch (e) {
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt || els.plan.value !== sentText || els.draft.value !== draftAt || els.rev.value !== revAt) {
        setStatus("当前编辑内容已在保存期间变化，旧保存请求的失败提示已忽略；请重新保存/预览。");
        return;
      }
      setError(msg(e));
    }
    finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  async function doSubmit(){
    if (busy) return;
    if (!els.draft.value) { setError("请先保存草稿。"); return; }
    if (!canSubmitNow()) {
      const key = planKey(els.plan.value);
      if (key === null) setError("计划不是有效 JSON，输入已保留，无法送审。");
      else if (!savedMatchesDraft() || saved.key !== key) setError("当前编辑内容尚未保存为该草稿修订，不能送审旧的已保存版本；输入已保留，请先保存草稿。");
      else setError("当前内容尚未通过有效预览（或预览仍有冲突/已过期），请先预览通过后再送审。");
      return;
    }
    const s = scopeValue(); if (!s) { setError("请选择账号与群。"); return; }
    const gen = scopeGen, tok = beginOp(), editAt = editGen; const draftId = els.draft.value, rev = els.rev.value, sentText = els.plan.value;
    const carryQuestions = currentTrialQuestionsForCarry(); const sentTrialBinding = carryQuestions ? trialBinding : null, sentTrialEpoch = trialEpoch; const submitPayload = {account:s.account, room:s.room, draft_id:Number(draftId), expected_revision:Number(rev)}; if (carryQuestions) submitPayload.questions = carryQuestions.slice();
    busy = true; setError(""); setStatus("正在送审草稿…"); update();
    try {
      const r = await AdminUI.api("/api/reorg/submit_draft", {method:"POST", json:submitPayload});
      if (!isActive(tok, gen)) return;
      const edited = editGen !== editAt || els.plan.value !== sentText;
      saved = {key: null, draftId: "", revision: ""}; preview = null; current = null;
      els.draft.value = ""; els.rev.value = ""; els.abandon.hidden = true;
      if (!edited) {
        showReceipt("submit", r);
        setStatus((r.created === false ? "该草稿已经送审，命中已有待审提案 #" : "已送审，等待人工审核，提案 #") + r.proposal_id + "；正式对象尚未修改。");
        if (sentTrialBinding) finishTrialAfterSubmit(r.preview ? r.preview.trial : null, sentTrialBinding, sentTrialEpoch, carryQuestions);
      } else {
        setStatus((r.created === false ? "幂等命中已有待审提案 #" : "已送审，待审核提案 #") + r.proposal_id + "；提交的是发送时的草稿修订，当前编辑内容已变化且尚未保存。");
      }
      await refreshList(gen, s);
    } catch (e) {
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt || els.plan.value !== sentText || els.draft.value !== draftId || els.rev.value !== rev) {
        setStatus("当前编辑内容已在送审期间变化，旧送审结果未应用到新输入；请核对后重新保存/送审。");
        return;
      }
      setError(msg(e));
      setStatus("送审未完成，当前草稿与输入已保留；请按提示重新核对。");
      if (e && e.status === 409) preview = null;
    }
    finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  async function doAbandon(){
    if (busy) return;
    if (!els.draft.value) return;
    if (!window.confirm("放弃这份草稿？已保存的计划将标记 abandoned，正式对象不变。")) return;
    const s = scopeValue(); if (!s) return;
    const gen = scopeGen, tok = beginOp(), editAt = editGen; const draftId = els.draft.value, rev = els.rev.value;
    busy = true; update();
    try {
      await AdminUI.api("/api/reorg/abandon", {method:"POST", json:{account:s.account, room:s.room, draft_id:Number(draftId), expected_revision:Number(rev)}});
      if (!isActive(tok, gen)) return;
      const edited = editGen !== editAt;
      current = null; saved = {key: null, draftId: "", revision: ""}; preview = null;
      els.draft.value = ""; els.rev.value = ""; clearPreviewOutput(); els.abandon.hidden = true;
      if (!edited) { els.plan.value = ""; clearOrdinaryAfterPlanCleared(); setStatus("草稿已放弃。"); }
      else setStatus("草稿已放弃；当前编辑内容已保留但尚未保存为新草稿。");
      await refreshList(gen, s);
    } catch (e) {
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt) { setStatus("放弃请求未应用；当前编辑内容已保留。"); return; }
      setError(msg(e));
    }
    finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  async function doCompensate(id){
    if (busy) return;
    if (!window.confirm("为变更集 #" + id + " 生成补偿提案？需人工在审核页批准后才恢复。")) return;
    const s = scopeValue(); if (!s) return;
    const gen = scopeGen, tok = beginOp(), editAt = editGen; setError(""); busy = true; update();
    try {
      const r = await AdminUI.api("/api/reorg/compensate", {method:"POST", json:{account:s.account, room:s.room, changeset_id:Number(id), rationale:"管理台发起补偿撤销"}});
      if (!isActive(tok, gen)) return;
      if (editGen !== editAt) setStatus("已生成补偿提案 #" + r.proposal_id + "；当前输入已保留，未被提交。请到审核页批准。");
      else setStatus("已生成补偿提案 #" + r.proposal_id + "，请到审核页批准。");
      await refreshList(gen, s);
    } catch (e) {
      if (!isActive(tok, gen)) return;
      // 编辑代次已变：这是针对旧输入的补偿结果，不写入新输入的提示区。
      if (editGen === editAt) setError(msg(e));
    }
    finally { if (isActive(tok, gen)) { busy = false; update(); } }
  }
  // ── 普通合并（单组同类型）：只调用服务端下发的只读选择能力 ────────────
  function mergeRoot(){ return byId("reorg-ordinary-merge"); }
  function mergeSelectorReady(){
    const sel = serverSelector, root = mergeRoot();
    if (!root || !sel || typeof sel !== "object") return null;
    if (typeof sel.list_action !== "string" || !sel.list_action || typeof sel.detail_action !== "string" || !sel.detail_action) return null;
    if (!Array.isArray(sel.selectable_types) || !sel.selectable_types.length) return null;
    return sel;
  }
  function ordinaryMergeAvailable(){ return !!(mergeRoot() && mergeSelectorReady()); }
  function newMergeChoices(){ return {fields:{}, sources:{}, aliases:{}, links:{}, children:{}}; }
  function freshMergeState(){
    const sel = serverSelector || {}; const ps = Number(sel.page_size_default);
    return {items:[], total:0, page:1, pages:1, more:false, nextPage:null, loaded:false, loading:false, pageSize:Number.isInteger(ps)&&ps>0?ps:20,
      retain:null, absorbs:[], choices:newMergeChoices(), generatedText:null, ownsKey:null, owner:null, external:false, hints:{sources:[],links:[]}};
  }
  function ordinaryActiveMode(){
    const state = mergeState; if (!state) return null;
    if (state.generatedText && state.owner) return state.owner;
    if (state.generatedText) return "merge";
    if (state.retain || state.absorbs.length) return "merge";
    if (splitState && splitState.source) return "split";
    return null;
  }
  function ordinaryModeLockReason(mode){
    const state = mergeState; if (!state) return "";
    if (state.external) return "高级计划已保留，普通合并或拆分不会覆盖它。要重新选择，请先重置计划。";
    const active = ordinaryActiveMode(); if (!active || active === mode) return "";
    return mode === "split" ? "当前合并选择已保留，拆分不会覆盖它。要改做拆分，请点“新建拆分”。" : "当前拆分选择已保留，合并不会覆盖它。要改做合并，请点“新建合并”。";
  }
  function setSharedGeneratedPlan(text, mode){
    const state = mergeState; if (!state) return;
    state.generatedText = text; state.ownsKey = planKey(text); state.owner = text ? mode : null; state.external = false;
  }
  function clearSharedGeneratedPlan(){ const state = mergeState; if (!state) return; state.generatedText = null; state.ownsKey = null; state.owner = null; state.external = false; }
  function resetMergeWorkspace(){
    mergeListSeq += 1; mergeDetailSeq += 1; mergeState = freshMergeState(); resetSplitWorkspace();
    const root = mergeRoot(); if (!root) return;
    const query = byId("reorg-object-query"), type = byId("reorg-object-type"), search = byId("reorg-object-search");
    if (query) query.value = "";
    if (type && type.options.length) type.value = "";
    const list = byId("reorg-object-list"); if (list) list.replaceChildren();
    const status = byId("reorg-object-list-status"); if (status) status.textContent = "";
    const page = byId("reorg-object-page"); if (page) page.textContent = "";
    ["reorg-object-prev", "reorg-object-next"].forEach(id => { const b = byId(id); if (b) b.disabled = true; });
    setMergeInlineError("");
    renderMergeSelection(); renderMergeDetails(); updateMergeGuard(); updateOrdinaryControls();
    if (search) search.disabled = !mergeSelectorReady();
    if (!mergeSelectorReady()) setListStatus("服务端未提供对象选择能力，普通合并不可用；仍可使用高级 JSON。");
  }
  function setupMergeSelectorOptions(){
    const root = mergeRoot(); if (!root) return;
    const type = byId("reorg-object-type"), query = byId("reorg-object-query"), search = byId("reorg-object-search");
    const sel = mergeSelectorReady();
    if (type) {
      type.replaceChildren(new Option("全部可合并类型", ""));
      if (sel) (sel.type_labels && typeof sel.type_labels === "object" ? sel.selectable_types : []).forEach(kind => { if (typeof kind === "string") type.add(new Option(String((sel.type_labels && sel.type_labels[kind]) || kind), kind)); });
      type.disabled = !sel;
    }
    if (query) { const max = sel ? Number(sel.query_max_chars) : NaN; query.maxLength = Number.isInteger(max) && max > 0 ? max : 100; query.disabled = !sel; }
    if (search) search.disabled = !sel;
    const status = byId("reorg-object-list-status");
    if (status) status.textContent = sel ? "" : "服务端未提供对象选择能力，普通合并不可用；仍可使用高级 JSON。";
    if (!sel) { const reset = byId("reorg-ordinary-reset"); if (reset) reset.disabled = false; }
    const reset = byId("reorg-ordinary-reset"); if (reset) reset.disabled = false;
    setupSplitSelectorOptions();
  }
  function mergeTypeLabel(kind, fallback){ const labels = serverSelector && serverSelector.type_labels; return labels && typeof labels === "object" && labels[kind] ? String(labels[kind]) : (fallback || kind || ""); }
  function mergeReasonText(code){
    const text = String(code == null ? "" : code);
    if (text.indexOf("field_truncated:") === 0) return "字段内容超过展示上限被截断，信息不完整";
    if (text.indexOf("record_value_invalid:") === 0) return "通用记录字段值无效，信息不完整";
    return mergeReasonLabels[text] || "部分材料受限或不可安全展示";
  }
  function setListStatus(text){ const el = byId("reorg-object-list-status"); if (el) el.textContent = text || ""; }
  function setMergeInlineError(text){ const el = byId("reorg-ordinary-error"); if (!el) return; el.hidden = !text; el.textContent = text || ""; }
  function updateMergeGuard(){
    const box = byId("reorg-ordinary-guard"); const state = mergeState; if (!box) return;
    const text = els.plan.value;
    const external = !!(state && state.external); const modeLock = external ? "" : ordinaryModeLockReason("merge");
    box.hidden = !external && !modeLock;
    if (external) box.textContent = "高级计划已保留，合并不会覆盖它。可以在下方继续编辑，或点“新建合并”确认替换。";
    else box.textContent = modeLock || "";
  }
  function updateOrdinaryControls(){
    const sel = mergeSelectorReady(); const root = mergeRoot(); if (!root) return;
    const search = byId("reorg-object-search"), query = byId("reorg-object-query"), type = byId("reorg-object-type");
    if (search) search.disabled = !sel; if (query) query.disabled = !sel; if (type) type.disabled = !sel;
    const locked = !sel || !mergeState || mergeState.external || !!ordinaryModeLockReason("merge");
    if (locked) { const list = byId("reorg-object-list"); if (list) list.querySelectorAll("[data-merge-action]").forEach(b => { b.disabled = true; }); }
  }
  function mergeIntrinsicReasons(item){
    const state = mergeState, reasons = [];
    if (!item || typeof item !== "object") return ["对象数据无效"];
    const modeLock = ordinaryModeLockReason("merge"); if (modeLock) reasons.push(modeLock);
    const detailReasons = (Array.isArray(item.incomplete_reasons) ? item.incomplete_reasons : []).slice();
    if (item.incomplete === true || detailReasons.length) reasons.push("信息不完整：" + Array.from(new Set(detailReasons.length ? detailReasons.map(mergeReasonText) : ["受限或截断材料"])).join("；"));
    if (item.selectable !== true) reasons.push("当前对象不可选");
    if (!item.reorganizable || item.reorganizable.merge !== true) reasons.push("当前不可合并（服务端能力不可用）");
    return reasons;
  }
  function mergeCandidateReasons(item, action){
    const state = mergeState; if (!item || typeof item !== "object") return ["对象数据无效"];
    const intrinsic = mergeIntrinsicReasons(item), reasons = intrinsic.slice();
    if (action === "retain") {
      if (state.retain && Number(state.retain.object_id) === Number(item.object_id)) reasons.push("已是保留对象");
      if (state.absorbs.some(x => Number(x.object_id) === Number(item.object_id))) reasons.push("已选为并入对象，请先移除再更换保留对象");
    } else if (action === "absorb") {
      if (!state.retain) reasons.push("请先选择保留对象");
      else {
        if (Number(state.retain.object_id) === Number(item.object_id)) reasons.push("已是保留对象");
        else if (state.retain.object_type !== item.object_type) reasons.push("与保留对象类型不同，不能作为并入对象");
        else if (state.absorbs.some(x => Number(x.object_id) === Number(item.object_id))) reasons.push("已加入并入对象");
      }
    } else reasons.push("未知普通合并操作");
    return reasons;
  }
  function mergeActionPrerequisiteReasons(item, action){ const intrinsic = mergeIntrinsicReasons(item); return mergeCandidateReasons(item, action).filter(x => intrinsic.indexOf(x) < 0); }
  function renderMergeObjects(){
    const state = mergeState, box = byId("reorg-object-list"); if (!state || !box) return;
    box.setAttribute("aria-busy",String(state.loading === true));
    if (!state.items.length) {
      box.innerHTML = !state.loading && state.loaded ? "<p class=muted>没有符合条件的知识，请调整名称或类型后重试。</p>" : "";
      return;
    }
    box.innerHTML = state.items.map(item => {
      const id = Number(item.object_id); const typeLabel = mergeTypeLabel(item.object_type, item.type_label);
      const isRetain = state.retain && Number(state.retain.object_id) === id; const isAbsorb = state.absorbs.some(x => Number(x.object_id) === id);
      const intrinsic = mergeIntrinsicReasons(item), retainReasons = mergeCandidateReasons(item, "retain"), absorbReasons = mergeCandidateReasons(item, "absorb");
      const reasons = Array.from(new Set(intrinsic.concat(mergeActionPrerequisiteReasons(item, "retain"), mergeActionPrerequisiteReasons(item, "absorb"))));
      const counts = item.counts || {};
      return "<article class=\"reorg-object-card" + (isRetain || isAbsorb ? " is-selected" : "") + "\" role=listitem data-merge-candidate=\"" + id + "\" data-object-kind=\"" + esc(item.object_type) + "\" data-object-version=\"" + esc(item.version) + "\">" +
        "<div class=reorg-object-card-head><strong>" + esc(item.title || "（无标题对象）") + "</strong><span class=\"reorg-object-badge\">" + esc(typeLabel) + "</span><span class=\"reorg-object-badge\">v" + esc(item.version) + "</span>" +
        (intrinsic.length ? "<span class=\"reorg-object-badge\">不可选</span>" : "<span class=\"reorg-object-badge\">可合并</span>") + "</div>" +
        (item.subtitle ? "<p>" + esc(item.subtitle) + "</p>" : "") +
        "<p>来源 " + esc(counts.sources == null ? 0 : counts.sources) + " · 别名 " + esc(counts.aliases == null ? 0 : counts.aliases) + " · 关系 " + esc(counts.links == null ? 0 : counts.links) + " · 子项 " + esc(counts.children == null ? 0 : counts.children) + "</p>" +
        (reasons.length ? "<p class=\"" + (reasons.length === 1 && reasons[0] === "请先选择保留对象" ? "reorg-prerequisite" : "reorg-object-warning") + "\">" + esc(reasons.join("；")) + "</p>" : "") +
        "<div class=reorg-object-actions><button type=button class=\"btn\" data-merge-action=\"retain\" data-object-id=\"" + id + "\" data-object-version=\"" + esc(item.version) + "\"" + (retainReasons.length ? " disabled" : "") + ">" + (isRetain ? "当前保留对象" : "设为保留对象") + "</button>" +
        "<button type=button class=\"btn\" data-merge-action=\"absorb\" data-object-id=\"" + id + "\" data-object-version=\"" + esc(item.version) + "\"" + (absorbReasons.length ? " disabled" : "") + ">" + (isAbsorb ? "已加入并入对象" : "设为并入对象") + "</button></div></article>";
    }).join("");
  }
  function renderMergePager(){
    const state = mergeState; if (!state) return;
    const page = byId("reorg-object-page"), prev = byId("reorg-object-prev"), next = byId("reorg-object-next");
    if (page) page.textContent = state.loaded ? "第 " + state.page + " / " + state.pages + " 页" : "";
    if (prev) prev.disabled = !state.loaded || state.page <= 1 || state.loading;
    if (next) next.disabled = !state.loaded || !state.more || state.nextPage == null || state.loading;
  }
  async function loadMergeObjects(page){
    const state = mergeState, sel = mergeSelectorReady(), s = scopeValue(); if (!state || !sel || !s) return;
    const gen = scopeGen, seq = ++mergeListSeq; const pageNo = Number(page) || 1;
    const queryEl = byId("reorg-object-query"), typeEl = byId("reorg-object-type");
    const query = queryEl ? String(queryEl.value || "").trim() : "", kind = typeEl ? String(typeEl.value || "") : "";
    const ps = Number(sel.page_size_default); const pageSize = Number.isInteger(ps) && ps > 0 ? ps : state.pageSize;
    const body = {account:s.account, room:s.room, page:pageNo, page_size:pageSize}; if (query) body.query = query; if (kind) body.object_type = kind;
    state.loading = true; state.page = pageNo; setMergeInlineError(""); setListStatus("正在查找可合并对象…"); renderMergeObjects(); renderMergePager(); updateOrdinaryControls();
    try {
      const data = await AdminUI.api("/api/reorg/" + sel.list_action, {method:"POST", json:body});
      if (seq !== mergeListSeq || gen !== scopeGen || state !== mergeState) return;
      if (!data || typeof data !== "object" || (data.account_scope_id != null && Number(data.account_scope_id) !== Number(s.account)) || (data.group_scope_id != null && Number(data.group_scope_id) !== Number(s.room))) throw new Error("对象列表范围与当前账号/群不一致，已忽略。");
      if (state.external) { state.loading = false; renderMergeObjects(); renderMergePager(); updateOrdinaryControls(); return; }
      state.items = Array.isArray(data.items) ? data.items.slice() : [];
      state.total = Number(data.total == null ? state.items.length : data.total);
      state.page = Number(data.page == null ? pageNo : data.page); state.pages = Math.max(1, Number(data.pages == null ? 1 : data.pages));
      state.more = !!data.more; state.nextPage = data.next_page == null ? null : Number(data.next_page); state.loaded = true; state.loading = false;
      setListStatus("共 " + state.total + " 个可合并对象");
      renderMergeObjects(); renderMergePager(); updateOrdinaryControls();
    } catch (e) {
      if (seq !== mergeListSeq || gen !== scopeGen || state !== mergeState) return;
      state.loading = false; renderMergeObjects(); renderMergePager(); if (state.external) { updateOrdinaryControls(); return; } setListStatus("对象查询未完成，请稍后重试。"); setMergeInlineError(msg(e)); updateOrdinaryControls();
    }
  }

  function mergeDetailProblem(obj){
    if (!obj || typeof obj !== "object") return "对象详情无效，未选择。";
    if (obj.status !== "active") return "对象已归档或当前不可用，未选择。";
    if (obj.selectable !== true) return "当前对象不可选，未选择。";
    if (obj.incomplete === true || (Array.isArray(obj.incomplete_reasons) && obj.incomplete_reasons.length)) {
      const list = (Array.isArray(obj.incomplete_reasons) ? obj.incomplete_reasons : []).map(mergeReasonText);
      return "对象信息不完整（" + (list.join("；") || "材料受限或截断") + "），当前不可合并；未选择。";
    }
    if (Array.isArray(obj.blocked_operations) && obj.blocked_operations.indexOf("merge") >= 0) return "服务端当前阻止对该对象执行合并；未选择。";
    if (!obj.reorganizable || obj.reorganizable.merge !== true) return "服务端能力标记该对象当前不可合并；未选择。";
    return "";
  }
  function mergeCompatibilityProblem(retain, cand){
    if (!retain || !cand) return "缺少保留对象或候选对象。";
    if (retain.object_type !== cand.object_type) return "与保留对象类型不同，不能合并。";
    const rf = retain.fields || {}, cf = cand.fields || {};
    if (retain.object_type === "record" && (Number(rf.template_id) !== Number(cf.template_id) || Number(rf.template_version) !== Number(cf.template_version))) return "通用记录绑定的字段模板或版本不同，不能直接合并。";
    if (retain.object_type === "chapter" && Number(rf.work_object_id) !== Number(cf.work_object_id)) return "章节属于不同的父作品，不能直接合并。";
    if (retain.object_type === "record" && canonical(retain.values || {}) !== canonical(cand.values || {})) return "通用记录的业务字段值不同；普通合并不直接改写字段值，不能合并。";
    return "";
  }
  async function chooseMergeCandidate(id, action){
    const state = mergeState, sel = mergeSelectorReady(), s = scopeValue(); if (!state || !sel || !s || !mergeRoot()) return;
    const mergeLock = ordinaryModeLockReason("merge"); if (mergeLock) { setMergeInlineError(mergeLock); return; }
    const item = state.items.find(x => Number(x.object_id) === Number(id)); if (!item) return;
    const blocked = mergeCandidateReasons(item, action); if (blocked.length) { setMergeInlineError(blocked.join("；")); return; }
    const gen = scopeGen, seq = ++mergeDetailSeq; setMergeInlineError(""); setListStatus(action === "retain" ? "正在核实保留对象详情…" : "正在核实并入对象详情…");
    try {
      const res = await AdminUI.api("/api/reorg/" + sel.detail_action, {method:"POST", json:{account:s.account, room:s.room, object_id:Number(id)}});
      if (seq !== mergeDetailSeq || gen !== scopeGen || state !== mergeState) return;
      if (state.external) return;
      const laterMergeLock = ordinaryModeLockReason("merge"); if (laterMergeLock) { setMergeInlineError(laterMergeLock); return; }
      if (!res || typeof res !== "object" || Number(res.account_scope_id) !== Number(s.account) || Number(res.group_scope_id) !== Number(s.room)) { setMergeInlineError("对象详情不属于当前账号与群，已忽略；未选择。"); setListStatus("对象详情未通过范围核实，未选择。"); return; }
      const obj = res.object;
      if (!obj || Number(obj.object_id) !== Number(id)) { setMergeInlineError("对象详情与所选候选不一致，未选择。"); return; }
      let problem = mergeDetailProblem(obj); if (problem) { setMergeInlineError(problem); setListStatus("对象详情未通过核实，未选择。"); return; }
      if (action === "absorb") {
        if (!state.retain) { setMergeInlineError("请先选择保留对象。"); return; }
        problem = mergeCompatibilityProblem(state.retain, obj); if (problem) { setMergeInlineError(problem + " 未加入并入对象。"); setListStatus("并入对象与保留对象不兼容，未选择。"); return; }
        const copy = clonePlain(obj); const at = state.absorbs.findIndex(x => Number(x.object_id) === Number(id));
        if (at >= 0) state.absorbs[at] = copy; else state.absorbs.push(copy);
        setListStatus("已核实并入对象「" + String(obj.title || "") + "」当前版本 v" + obj.version + "，已加入并入列表。");
      } else {
        const same = state.retain && Number(state.retain.object_id) === Number(id); const copy = clonePlain(obj);
        if (same) {
          state.retain = copy;
          const removed = state.absorbs.filter(a => !!mergeCompatibilityProblem(copy, a));
          if (removed.length) { state.absorbs = state.absorbs.filter(a => !mergeCompatibilityProblem(copy, a)); setListStatus("保留对象详情已更新；不兼容的并入对象已移除，请重新选择。"); }
          else setListStatus("已刷新保留对象「" + String(obj.title || "") + "」当前版本 v" + obj.version + "，原并入选择保留。");
        } else {
          state.retain = copy; state.absorbs = []; state.choices = newMergeChoices();
          setListStatus("已核实并选择保留对象「" + String(obj.title || "") + "」当前版本 v" + obj.version + "；请选择一个或多个同类型对象并入。");
        }
      }
      setMergeInlineError(""); ordinarySelectionChanged(action === "retain" && state.absorbs.length === 0 ? "已绑定保留对象当前版本；请选择同类型并入对象，生成计划后预览。" : "普通合并选择已绑定对象版本并更新计划，请重新预览影响。");
    } catch (e) {
      if (seq !== mergeDetailSeq || gen !== scopeGen || state !== mergeState || state.external) return;
      setMergeInlineError("对象详情核实失败：" + msg(e)); setListStatus("对象详情核实失败，未选择。");
    }
  }

  function mergeFieldItems(detail){ return detail && Array.isArray(detail.field_items) ? detail.field_items : []; }
  function mergeValueKey(v){ if (v === undefined) return "__undefined__"; try { return JSON.stringify(v); } catch (e) { return String(v); } }
  function mergeValuesEqual(a, b){ return (a === undefined && b === undefined) || mergeValueKey(a) === mergeValueKey(b); }
  function mergeDisplay(value){ if (value === undefined || value === null) return "（空）"; if (typeof value === "string") return value; if (typeof value === "boolean") return value ? "是" : "否"; if (typeof value === "object") { try { return JSON.stringify(value); } catch (e) { return String(value); } } return String(value); }
  function mergeFieldFor(detail, name){ return mergeFieldItems(detail).find(f => f && f.name === name) || null; }
  function mergeLinkEndpoints(detail, link){ const oid = Number(detail.object_id), other = Number(link.other_object_id); return String(link.direction) === "in" ? {src:other, dst:oid} : {src:oid, dst:other}; }
  // 从已核实详情推导业务字段、来源、别名、关系、子项的可选去向；保留已有显式选择。
  function getMergeModel(){
    const state = mergeState, retain = state.retain; if (!retain) return {fields:[], sources:[], aliases:[], links:[], children:[]};
    const absorbIds = new Set(state.absorbs.map(a => Number(a.object_id)));
    const fields = [];
    const fieldNames = [], seenFields = new Set();
    [retain].concat(state.absorbs).forEach(detail => mergeFieldItems(detail).forEach(item => {
      if (!item || typeof item.name !== "string" || !item.name || item.immutable === true || item.name === "char_count" || seenFields.has(item.name)) return;
      seenFields.add(item.name); fieldNames.push(item.name);
    }));
    fieldNames.forEach(name => {
      const retainedItem = mergeFieldFor(retain, name); const anyItem = retainedItem || state.absorbs.map(a => mergeFieldFor(a, name)).find(Boolean); if (!anyItem) return;
      const incoming = state.absorbs.map(a => { const got = mergeFieldFor(a, name); return {object_id:Number(a.object_id), title:String(a.title || ""), value:got ? got.value : undefined}; });
      const retainedValue = retainedItem ? retainedItem.value : undefined;
      const values = [retainedValue].concat(incoming.map(x => x.value));
      if (values.every(v => mergeValuesEqual(v, values[0]))) return;
      const canAppend = values.every(v => typeof v === "string");
      const allowed = ["retain"].concat(incoming.map(x => "choose:" + x.object_id)); if (canAppend) allowed.push("append");
      let choice = state.choices.fields[name]; if (allowed.indexOf(choice) < 0) choice = "retain"; state.choices.fields[name] = choice;
      fields.push({name, label:anyItem.label || name, kind:anyItem.kind || "text", retained:retainedValue, incoming, allowed, choice, canAppend});
    });
    fields.sort((a, b) => a.name < b.name ? -1 : (a.name > b.name ? 1 : 0));
    const sources = []; const targetSources = Array.isArray(retain.sources) ? retain.sources : []; const sourceHints = Array.isArray(state.hints.sources) ? state.hints.sources : [];
    state.absorbs.forEach(a => { (Array.isArray(a.sources) ? a.sources : []).forEach(src => {
      const key = String(src.msg_uid == null ? "" : src.msg_uid) + "\u001f" + String(src.source_role == null ? "evidence" : src.source_role);
      const same = targetSources.find(t => String(t.msg_uid) === String(src.msg_uid) && String(t.source_role) === String(src.source_role));
      const knownOrderDiff = !!same && Number(same.source_order || 0) !== Number(src.source_order || 0);
      const hinted = sourceHints.indexOf(key) >= 0; const conflict = !!same && (knownOrderDiff || hinted);
      const allowed = ["keep_target", "keep_source", "dedupe"];
      let choice = conflict ? state.choices.sources[key] : ""; if (conflict && allowed.indexOf(choice) < 0) { choice = knownOrderDiff ? "keep_target" : ""; state.choices.sources[key] = choice; }
      if (!conflict) delete state.choices.sources[key];
      sources.push({key, msg_uid:String(src.msg_uid == null ? "" : src.msg_uid), source_role:String(src.source_role == null ? "evidence" : src.source_role), from_id:Number(a.object_id), from_title:String(a.title || ""), content:String(src.content || ""), sender:String(src.sender_name || ""), source_order:src.source_order, conflict, sameKey:!!same, knownOrderDiff, hinted, allowed, choice});
    }); });
    const aliases = []; const simAliases = (Array.isArray(retain.aliases) ? retain.aliases : []).map(x => ({scope_id:Number(x.scope_id), alias:String(x.alias)}));
    state.absorbs.forEach(a => { (Array.isArray(a.aliases) ? a.aliases : []).forEach(al => {
      const collision = simAliases.find(t => Number(t.scope_id) === Number(al.scope_id) && String(t.alias) === String(al.alias)) || null;
      const allowed = collision ? ["dedupe", "drop", "keep"] : ["move", "drop", "keep"]; const key = String(al.alias_id);
      let choice = state.choices.aliases[key]; if (allowed.indexOf(choice) < 0) choice = collision ? "dedupe" : "move"; state.choices.aliases[key] = choice;
      if (!collision && choice === "move") simAliases.push({scope_id:Number(al.scope_id), alias:String(al.alias)});
      aliases.push({alias_id:Number(al.alias_id), alias:String(al.alias), scope_id:Number(al.scope_id), from_id:Number(a.object_id), from_title:String(a.title || ""), collision:!!collision, allowed, choice});
    }); });
    aliases.sort((a, b) => a.alias_id - b.alias_id);
    const links = []; const retainLinks = (Array.isArray(retain.links) ? retain.links : []).map(l => { const ep = mergeLinkEndpoints(retain, l); return {link_id:Number(l.link_id), src:ep.src, dst:ep.dst, rel:String(l.relation)}; }); const seenLinks = new Set();
    state.absorbs.forEach(a => { (Array.isArray(a.links) ? a.links : []).forEach(l => {
      const lid = Number(l.link_id); if (!Number.isInteger(lid) || seenLinks.has(lid)) return; seenLinks.add(lid);
      const ep = mergeLinkEndpoints(a, l); const newSrc = absorbIds.has(Number(ep.src)) ? Number(retain.object_id) : Number(ep.src); const newDst = absorbIds.has(Number(ep.dst)) ? Number(retain.object_id) : Number(ep.dst);
      const self = newSrc === newDst; const collision = !self ? retainLinks.find(t => t.src === newSrc && t.dst === newDst && t.rel === String(l.relation)) || null : null;
      const allowed = self ? ["drop", "keep"] : (collision ? ["dedupe", "drop", "keep"] : ["redirect", "drop", "keep"]);
      const key = String(lid); let choice = state.choices.links[key]; if (allowed.indexOf(choice) < 0) choice = self ? "drop" : (collision ? "dedupe" : "redirect"); state.choices.links[key] = choice;
      if (!self && choice === "redirect") retainLinks.push({link_id:lid, src:newSrc, dst:newDst, rel:String(l.relation)});
      links.push({link_id:lid, relation:String(l.relation || ""), relationLabel:mergeRelationLabels[l.relation] || String(l.relation || ""), from_id:Number(a.object_id), from_title:String(a.title || ""), direction:String(l.direction || "out"), other_id:Number(l.other_object_id), other_title:String(l.other_title || ""), other_type:mergeTypeLabel(l.other_object_type, l.other_type_label || ""), src:ep.src, dst:ep.dst, newSrc, newDst, self, collisionId:collision ? collision.link_id : null, allowed, choice});
    }); });
    links.sort((a, b) => a.link_id - b.link_id);
    const children = [];
    state.absorbs.forEach(a => { (Array.isArray(a.children) ? a.children : []).forEach(ch => {
      const cid = Number(ch.object_id); if (!Number.isInteger(cid)) return; const allowed = ["move", "keep"]; let choice = state.choices.children[String(cid)]; if (allowed.indexOf(choice) < 0) choice = "move"; state.choices.children[String(cid)] = choice;
      children.push({child_object_id:cid, title:String(ch.title || "章节"), type_label:mergeTypeLabel("chapter", ch.type_label || "章节"), version:Number(ch.version || 1), from_id:Number(a.object_id), from_title:String(a.title || ""), allowed, choice});
    }); });
    return {fields, sources, aliases, links, children};
  }
  function buildOrdinaryMergePlan(){
    const state = mergeState, s = scopeValue(); if (!state || !state.retain || !state.absorbs.length || !s) return null;
    const model = getMergeModel();
    const fieldRes = model.fields.map(row => { let r = {field:row.name, strategy:row.choice}; if (String(row.choice).indexOf("choose:") === 0) r = {field:row.name, strategy:"choose", source_ref:{object_id:Number(String(row.choice).slice(7))}}; return r; });
    const sourceRes = model.sources.filter(r => r.conflict && r.allowed.indexOf(r.choice) >= 0).map(r => ({msg_uid:r.msg_uid, source_role:r.source_role, strategy:r.choice}));
    const aliasRes = model.aliases.map(r => ({alias_id:r.alias_id, action:r.choice}));
    const linkRes = model.links.map(r => ({link_id:r.link_id, action:r.choice}));
    const childRes = model.children.map(r => ({child_object_id:r.child_object_id, action:r.choice}));
    const title = ("普通合并：" + String(state.retain.title || "") + " ← " + state.absorbs.map(a => String(a.title || "")).join("、")).slice(0, 200);
    const rationale = ("普通合并同类型对象：保留「" + String(state.retain.title || "") + "」，并入「" + state.absorbs.map(a => String(a.title || "")).join("」「") + "」。字段、来源、别名、关系与子项去向由普通控件显式选择。").slice(0, 2000);
    return {schema_version:1, action_type:"apply_reorganization", account_scope_id:Number(s.account), group_scope_id:Number(s.room), title, rationale, operations:[{
      op_id:"merge-1", type:"merge", retain:{object_id:Number(state.retain.object_id), expected_version:Number(state.retain.version)},
      absorb:state.absorbs.map(a => ({object_id:Number(a.object_id), expected_version:Number(a.version)})),
      field_resolutions:fieldRes, source_resolutions:sourceRes, alias_resolutions:aliasRes, link_resolutions:linkRes, child_resolutions:childRes, redirect:true
    }]};
  }
  function ordinarySelectionChanged(message){
    const state = mergeState; if (!state) return;
    renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); renderMergePager(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
    const lock = ordinaryModeLockReason("merge"); if (lock) { setMergeInlineError(lock); return; }
    if (!state.retain || !state.absorbs.length) {
      if (state.generatedText && els.plan.value === state.generatedText) { els.plan.value = ""; clearSharedGeneratedPlan(); editGen++; setError(""); invalidatePreviewOutput(); update(); }
      if (message) setStatus(message); return;
    }
    const plan = buildOrdinaryMergePlan(); if (!plan) return; const text = JSON.stringify(plan, null, 2);
    if (els.plan.value.trim() && els.plan.value !== state.generatedText) { state.external = true; updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange(); return; }
    els.plan.value = text; setSharedGeneratedPlan(text, "merge");
    editGen++; setError(""); invalidatePreviewOutput(); setStatus(message || "普通合并选择已更新，请重新预览影响。"); update(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
  }

  function renderMergeSelection(){
    const state = mergeState, retainBox = byId("reorg-merge-retain"), absorbBox = byId("reorg-merge-absorb-list"); if (!state) return;
    if (retainBox) {
      if (!state.retain) retainBox.textContent = "尚未选择保留对象。";
      else { const r = state.retain; retainBox.innerHTML = "<div class=reorg-selected-item data-merge-selected=\"retain\" data-object-id=\"" + Number(r.object_id) + "\"><span><strong>" + esc(r.title || "（无标题对象）") + "</strong> · " + esc(mergeTypeLabel(r.object_type, r.type_label)) + " · v" + esc(r.version) + "</span></div>"; }
    }
    if (absorbBox) {
      if (!state.absorbs.length) absorbBox.textContent = "尚未选择并入对象。";
      else absorbBox.innerHTML = state.absorbs.map(a => "<div class=reorg-selected-item data-merge-selected=\"absorb\" data-object-id=\"" + Number(a.object_id) + "\"><span><strong>" + esc(a.title || "（无标题对象）") + "</strong> · " + esc(mergeTypeLabel(a.object_type, a.type_label)) + " · v" + esc(a.version) + "</span><button type=button class=\"btn btn-quiet\" data-merge-remove-absorb=\"" + Number(a.object_id) + "\"" + ((state.external || !!ordinaryModeLockReason("merge")) ? " disabled" : "") + " aria-label=\"移除并入对象：" + esc(a.title || "") + "\">移除</button></div>").join("");
    }
  }
  function mergeChoiceOptions(allowed, current, labels){
    return allowed.map(value => "<option value=\"" + esc(value) + "\"" + (value === current ? " selected" : "") + ">" + esc(labels && labels[value] ? labels[value] : value) + "</option>").join("");
  }
  function renderMergeDetails(){
    const state = mergeState; if (!state) return;
    const boxes = {fields:byId("reorg-merge-fields"), sources:byId("reorg-merge-sources"), aliases:byId("reorg-merge-aliases"), links:byId("reorg-merge-links"), children:byId("reorg-merge-children")};
    const lock = (state.external || !!ordinaryModeLockReason("merge")) ? " disabled" : "";
    if (!state.retain || !state.absorbs.length) {
      const text = !state.retain ? "请先选择保留对象，再选择同类型并入对象。" : "请选择一个或多个同类型并入对象以查看字段、来源、别名、关系和子项去向。";
      Object.keys(boxes).forEach(k => { if (boxes[k]) boxes[k].innerHTML = "<p class=muted>" + esc(text) + "</p>"; }); return;
    }
    const model = getMergeModel();
    if (boxes.fields) {
      boxes.fields.innerHTML = model.fields.length ? model.fields.map(row => {
        let opts = "<option value=\"retain\"" + (row.choice === "retain" ? " selected" : "") + ">保留保留对象的值</option>";
        row.incoming.forEach(inc => { const val = "choose:" + inc.object_id; opts += "<option value=\"" + esc(val) + "\"" + (row.choice === val ? " selected" : "") + ">采用并入对象「" + esc(inc.title) + "」的值</option>"; });
        if (row.allowed.indexOf("append") >= 0) opts += "<option value=\"append\"" + (row.choice === "append" ? " selected" : "") + ">拼接文本：保留对象在前，换行分隔</option>";
        return "<div class=reorg-diff-row data-merge-field-row=\"" + esc(row.name) + "\">" +
          "<div class=reorg-diff-row-head><strong>" + esc(row.label) + "</strong><span class=muted>字段类型：" + esc(({text:"文本",number:"数字",integer:"整数",ref:"对象引用",boolean:"是/否",list:"列表"})[row.kind] || "字段") + "</span></div>" +
          "<div class=reorg-diff-values><div class=reorg-diff-value data-merge-field-retain><b>保留对象「" + esc(state.retain.title || "") + "」</b>" + esc(mergeDisplay(row.retained)) + "</div>" +
          row.incoming.map(inc => "<div class=reorg-diff-value data-merge-field-incoming data-object-id=\"" + Number(inc.object_id) + "\"><b>并入对象「" + esc(inc.title) + "」</b>" + esc(mergeDisplay(inc.value)) + "</div>").join("") + "</div>" +
          "<label for=\"reorg-merge-field-choice-" + esc(row.name) + "\">处理字段差异：" + esc(row.label) + "</label><select id=\"reorg-merge-field-choice-" + esc(row.name) + "\" data-merge-field-choice=\"" + esc(row.name) + "\" aria-label=\"处理字段差异：" + esc(row.label) + "\"" + lock + ">" + opts + "</select></div>";
      }).join("") : "<p class=muted>保留对象与并入对象的可合并业务字段值一致，没有待处理字段差异。</p>";
    }
    if (boxes.sources) {
      boxes.sources.innerHTML = model.sources.length ? model.sources.map((row, idx) => {
        const target = (state.retain.sources || []).find(t => String(t.msg_uid) === row.msg_uid && String(t.source_role) === row.source_role);
        let html = "<div class=reorg-diff-row data-merge-source-row=\"" + idx + "\" data-msg-uid=\"" + esc(row.msg_uid) + "\" data-source-role=\"" + esc(row.source_role) + "\"><div class=reorg-diff-row-head><strong>" + esc((mergeSourceRoleLabels[row.source_role] || "来源消息") + "来源") + "</strong><span class=muted>来自并入对象「" + esc(row.from_title) + "」</span></div>" +
          "<div class=reorg-diff-values><div class=reorg-diff-value><b>并入来源正文</b>" + esc(row.content || "（空）") + "</div>" + (target ? "<div class=reorg-diff-value><b>保留对象已有同键来源</b>" + esc(String(target.content || "（空）")) + "</div>" : "") + "</div>";
        if (row.conflict) {
          const selId = "reorg-merge-source-choice-" + idx; let opts = row.choice ? "" : "<option value=\"\">请选择处理方式</option>"; opts += mergeChoiceOptions(row.allowed, row.choice, mergeSourceStrategies);
          html += "<p class=reorg-diff-note>同一消息与角色在保留对象中已有元数据不同的来源；请明确保留哪方或去重。</p><label for=\"" + selId + "\">处理来源冲突：" + esc((mergeSourceRoleLabels[row.source_role] || "来源消息") + "来源") + "</label><select id=\"" + selId + "\" data-merge-source-choice=\"" + idx + "\" aria-label=\"处理来源冲突：" + esc((mergeSourceRoleLabels[row.source_role] || "来源消息") + "来源") + "\"" + lock + ">" + opts + "</select>";
        } else html += "<p class=reorg-diff-note>" + (row.sameKey ? "与保留对象已有同键来源；元数据一致时自动去重，若元数据不同会在预览中提示选择。" : "没有同键冲突，将自动迁入保留对象。") + "</p>";
        return html + "</div>";
      }).join("") : "<p class=muted>并入对象没有可见来源需要迁移。</p>";
    }
    if (boxes.aliases) {
      boxes.aliases.innerHTML = model.aliases.length ? model.aliases.map(row => {
        const selId = "reorg-merge-alias-choice-" + row.alias_id;
        return "<div class=reorg-diff-row data-merge-alias-row=\"" + row.alias_id + "\"><div class=reorg-diff-row-head><strong>别名「" + esc(row.alias) + "」</strong><span class=muted>来自并入对象「" + esc(row.from_title) + "」" + (row.collision ? " · 与保留对象已有别名冲突" : "") + "</span></div>" +
          "<label for=\"" + selId + "\">处理别名去向：" + esc(row.alias) + "</label><select id=\"" + selId + "\" data-merge-alias-choice=\"" + row.alias_id + "\" aria-label=\"处理别名去向：" + esc(row.alias) + "\"" + lock + ">" + mergeChoiceOptions(row.allowed, row.choice, mergeAliasLabels) + "</select></div>";
      }).join("") : "<p class=muted>并入对象没有可见别名需要迁移或去重。</p>";
    }
    if (boxes.links) {
      boxes.links.innerHTML = model.links.length ? model.links.map(row => {
        const selId = "reorg-merge-link-choice-" + row.link_id; let note = row.self ? "重定向后两端都会成为保留对象，不能直接重定向；默认丢弃，也可保留在归档来源。" : (row.collisionId != null ? "重定向后与保留对象已有关系重复，请去重或丢弃。" : "另一对象：" + (row.other_title || "（无标题）") + (row.other_type ? "（" + row.other_type + "）" : "") + "；默认重定向到保留对象。");
        return "<div class=reorg-diff-row data-merge-link-row=\"" + row.link_id + "\"><div class=reorg-diff-row-head><strong>关系「" + esc(row.relationLabel) + "」</strong><span class=muted>来自并入对象「" + esc(row.from_title) + "」 → " + esc(row.other_title || "") + "</span></div><p class=reorg-diff-note>" + esc(note) + "</p>" +
          "<label for=\"" + selId + "\">处理关系去向：" + esc(row.relationLabel) + "</label><select id=\"" + selId + "\" data-merge-link-choice=\"" + row.link_id + "\" aria-label=\"处理关系去向：" + esc(row.relationLabel) + "\"" + lock + ">" + mergeChoiceOptions(row.allowed, row.choice, mergeLinkLabels) + "</select></div>";
      }).join("") : "<p class=muted>并入对象没有可见关系需要重定向或丢弃。</p>";
    }
    if (boxes.children) {
      boxes.children.innerHTML = model.children.length ? model.children.map(row => {
        const selId = "reorg-merge-child-choice-" + row.child_object_id;
        return "<div class=reorg-diff-row data-merge-child-row=\"" + row.child_object_id + "\"><div class=reorg-diff-row-head><strong>" + esc(row.type_label) + "「" + esc(row.title) + "」</strong><span class=muted>v" + esc(row.version) + " · 原父作品「" + esc(row.from_title) + "」将归档</span></div>" +
          "<label for=\"" + selId + "\">处理子项去向：" + esc(row.title) + "</label><select id=\"" + selId + "\" data-merge-child-choice=\"" + row.child_object_id + "\" aria-label=\"处理子项去向：" + esc(row.title) + "\"" + lock + ">" + mergeChoiceOptions(row.allowed, row.choice, mergeChildLabels) + "</select></div>";
      }).join("") : "<p class=muted>并入对象没有需要迁移的子项（仅作品合并会迁移章节）。</p>";
    }
  }

  function removeMergeAbsorb(id){
    const state = mergeState; if (!state || state.external) return; const at = state.absorbs.findIndex(a => Number(a.object_id) === Number(id)); if (at < 0) return;
    const removed = state.absorbs[at]; state.absorbs.splice(at, 1); setMergeInlineError("");
    ordinarySelectionChanged("已移除并入对象「" + String(removed.title || "") + "」，普通合并计划已更新，请重新预览影响。");
  }
  function handleMergeDetailChange(target){
    const state = mergeState; if (!state || state.external || !target) return;
    const field = target.getAttribute("data-merge-field-choice");
    if (field != null) { state.choices.fields[field] = target.value; ordinarySelectionChanged("字段处理方式已更新，请重新预览影响。"); return; }
    const source = target.getAttribute("data-merge-source-choice");
    if (source != null) { const rows = getMergeModel().sources; const row = rows[Number(source)]; if (!row) return; state.choices.sources[row.key] = target.value; ordinarySelectionChanged("来源去向已更新，请重新预览影响。"); return; }
    const alias = target.getAttribute("data-merge-alias-choice");
    if (alias != null) { state.choices.aliases[String(alias)] = target.value; ordinarySelectionChanged("别名去向已更新，请重新预览影响。"); return; }
    const link = target.getAttribute("data-merge-link-choice");
    if (link != null) { state.choices.links[String(link)] = target.value; ordinarySelectionChanged("关系去向已更新，请重新预览影响。"); return; }
    const child = target.getAttribute("data-merge-child-choice");
    if (child != null) { state.choices.children[String(child)] = target.value; ordinarySelectionChanged("子项去向已更新，请重新预览影响。"); }
  }
  function syncMergeLockFromTextInput(){
    const state = mergeState; if (!state || !mergeRoot()) return;
    const text = els.plan.value;
    if (!text.trim()) {
      mergeDetailSeq++; state.retain = null; state.absorbs = []; state.choices = newMergeChoices(); state.hints = {sources:[],links:[]}; clearSharedGeneratedPlan();
      clearSplitSelectionState(); setMergeInlineError(""); renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); renderMergePager(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange(); return;
    }
    if (state.generatedText !== null && text === state.generatedText) { state.external = false; renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange(); return; }
    state.external = true; mergeDetailSeq++; splitDetailSeq++; setMergeInlineError("");
    renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
  }
  function adoptExternalMergePlan(){
    const state = mergeState; if (!state) return; mergeDetailSeq++; splitDetailSeq++;
    state.retain = null; state.absorbs = []; state.choices = newMergeChoices(); state.hints = {sources:[],links:[]}; clearSharedGeneratedPlan(); state.external = !!els.plan.value.trim();
    clearSplitSelectionState(); renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); renderMergePager(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
  }
  function clearOrdinaryAfterPlanCleared(){
    const state = mergeState; if (!state) return; mergeDetailSeq++; splitDetailSeq++;
    state.retain = null; state.absorbs = []; state.choices = newMergeChoices(); state.hints = {sources:[],links:[]}; clearSharedGeneratedPlan();
    clearSplitSelectionState(); setMergeInlineError(""); renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); renderMergePager(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
  }
  function resetOrdinaryMergeExplicit(){
    const state = mergeState; if (!state) return; const text = els.plan.value;
    if (text.trim() && !window.confirm("确认清空当前计划和选择？未保存的编辑将丢失，已保存的工作稿不受影响。")) return;
    const hadText = text.trim().length > 0; mergeDetailSeq++; splitDetailSeq++;
    state.retain = null; state.absorbs = []; state.choices = newMergeChoices(); state.hints = {sources:[],links:[]}; clearSharedGeneratedPlan();
    clearSplitSelectionState();
    if (hadText) { els.plan.value = ""; editGen++; setError(""); invalidatePreviewOutput(); setStatus("已清空原计划内容并恢复普通编辑，请按名称重新选择对象生成新计划。"); update(); }
    else setStatus("普通合并/拆分选择已清空。");
    setMergeInlineError(""); renderMergeSelection(); renderMergeDetails(); renderMergeObjects(); renderMergePager(); updateMergeGuard(); updateOrdinaryControls(); refreshSplitAfterStateChange();
  }
  function noteMergePreviewConflicts(previewResult){
    const state = mergeState; if (!state || !state.retain || !previewResult || !Array.isArray(previewResult.conflicts)) return;
    let changed = false; const hints = state.hints && Array.isArray(state.hints.sources) ? state.hints.sources : [];
    previewResult.conflicts.forEach(item => {
      if (item && item.code === "source_conflict" && typeof item.msg_uid === "string" && typeof item.source_role === "string") {
        const key = item.msg_uid + "\u001f" + item.source_role; if (hints.indexOf(key) < 0) { hints.push(key); changed = true; }
      }
    });
    if (changed) { state.hints.sources = hints; renderMergeDetails(); }
  }

  // ── 普通拆分（单组同类标量对象）：复用 objects/object_detail 与共享计划代次 ──
  function splitRoot(){ return byId("reorg-ordinary-split"); }
  function freshSplitState(){ const sel = serverSelector || {}; const ps = Number(sel.page_size_default); return {items:[], total:0, page:1, pages:1, more:false, nextPage:null, loaded:false, loading:false, pageSize:Number.isInteger(ps)&&ps>0?ps:20, source:null, sourceAction:"archive", sourceFields:{}, primaryPart:null, parts:[], tempSeq:0, aliasChoices:{}, linkChoices:{}, childChoices:{}}; }
  function resetSplitWorkspace(){
    splitListSeq += 1; splitDetailSeq += 1; splitState = freshSplitState();
    const root = splitRoot(); if (!root) return;
    const query = byId("reorg-split-query"), type = byId("reorg-split-type"), list = byId("reorg-split-list"), status = byId("reorg-split-list-status"), page = byId("reorg-split-page");
    if (query) query.value = ""; if (type && type.options.length) type.value = ""; if (list) list.replaceChildren(); if (status) status.textContent = ""; if (page) page.textContent = "";
    ["reorg-split-prev", "reorg-split-next"].forEach(id => { const b = byId(id); if (b) b.disabled = true; });
    setSplitInlineError(""); renderSplitSource(); renderSplitEditor(); updateSplitGuard(); updateSplitControls();
    if (!splitSelectorReady()) setSplitListStatus("服务端未提供对象选择能力，普通拆分不可用；仍可使用高级 JSON。");
  }
  function splitSelectorReady(){ return mergeSelectorReady(); }
  function setSplitListStatus(text){ const el = byId("reorg-split-list-status"); if (el) el.textContent = text || ""; }
  function setSplitInlineError(text){ const el = byId("reorg-split-error"); if (!el) return; el.hidden = !text; el.textContent = text || ""; }
  function setupSplitSelectorOptions(){
    const root = splitRoot(); if (!root) return; const sel = splitSelectorReady();
    const type = byId("reorg-split-type"), query = byId("reorg-split-query"), search = byId("reorg-split-search");
    if (type) { type.replaceChildren(new Option("全部可拆类型", "")); if (sel) sel.selectable_types.forEach(kind => { if (typeof kind === "string") type.add(new Option(String((sel.type_labels && sel.type_labels[kind]) || kind), kind)); }); type.disabled = !sel; }
    if (query) { const max = sel ? Number(sel.query_max_chars) : NaN; query.maxLength = Number.isInteger(max) && max > 0 ? max : 100; query.disabled = !sel; }
    if (search) search.disabled = !sel;
    if (!sel) setSplitListStatus("服务端未提供对象选择能力，普通拆分不可用；仍可使用高级 JSON。");
  }
  function splitSupportedKind(kind){ return SPLIT_SUPPORTED_TYPES.indexOf(String(kind)) >= 0; }
  function splitUnsupportedMessage(kind){ if (kind === "member") return "成员对象不能通过拆分推定身份，普通拆分不可用。"; if (kind === "record") return "通用记录需要模板字段值重建，当前普通拆分不支持；请用高级 JSON 或人工流程。"; return "该对象类型当前普通拆分不支持，请使用高级 JSON 或人工流程。"; }
  function splitIntrinsicCandidateReasons(item){
    const reasons = []; if (!item || typeof item !== "object") return ["对象数据无效"];
    const lock = ordinaryModeLockReason("split"); if (lock) reasons.push(lock);
    const rawReasons = Array.isArray(item.incomplete_reasons) ? item.incomplete_reasons.slice() : [];
    if (item.incomplete === true || rawReasons.length) reasons.push("信息不完整：" + Array.from(new Set(rawReasons.length ? rawReasons.map(mergeReasonText) : ["受限或截断来源材料"])).join("；"));
    if (item.selectable !== true) reasons.push("当前对象不可选");
    if (!item.reorganizable || item.reorganizable.split !== true) reasons.push("当前不可拆分（服务端能力不可用：缺少可定位原文或材料受限）");
    if (!splitSupportedKind(item.object_type)) reasons.push(splitUnsupportedMessage(item.object_type));
    return reasons;
  }
  function splitCandidateReasons(item){ const reasons = splitIntrinsicCandidateReasons(item); if (splitState && splitState.source) reasons.push("已选择拆分来源；更换来源请先点击“新建拆分”并确认重置"); return Array.from(new Set(reasons)); }
  function renderSplitObjects(){
    const state = splitState, box = byId("reorg-split-list"); if (!state || !box) return;
    if (!state.items.length) { box.innerHTML = state.loading ? "<p class=muted>正在查找可拆来源…</p>" : (state.loaded ? "<p class=muted>没有符合条件的可拆来源；请调整名称或类型后重试。</p>" : ""); return; }
    box.innerHTML = state.items.map(item => {
      const id = Number(item.object_id); const reasons = splitCandidateReasons(item); const chosen = state.source && Number(state.source.object_id) === id;
      const label = mergeTypeLabel(item.object_type, item.type_label); const counts = item.counts || {};
      return "<article class=\"reorg-object-card" + (chosen ? " is-selected" : "") + "\" role=listitem data-split-candidate=\"" + id + "\" data-object-kind=\"" + esc(item.object_type) + "\" data-object-version=\"" + esc(item.version) + "\"><div class=reorg-object-card-head><strong>" + esc(item.title || "（无标题对象）") + "</strong><span class=\"reorg-object-badge\">" + esc(label) + "</span><span class=\"reorg-object-badge\">v" + esc(item.version) + "</span><span class=\"reorg-object-badge\">" + (splitIntrinsicCandidateReasons(item).length ? "不可拆分" : "可拆分") + "</span></div>" +
        (item.subtitle ? "<p>" + esc(item.subtitle) + "</p>" : "") + "<p>原文/来源 " + esc(counts.sources == null ? 0 : counts.sources) + " · 别名 " + esc(counts.aliases == null ? 0 : counts.aliases) + " · 关系 " + esc(counts.links == null ? 0 : counts.links) + " · 子项 " + esc(counts.children == null ? 0 : counts.children) + "</p>" +
        (reasons.length ? "<p class=reorg-object-warning role=status>" + esc(reasons.join("；")) + "</p>" : "") + "<div class=reorg-object-actions><button type=button class=\"btn\" data-split-pick=\"" + id + "\" data-object-id=\"" + id + "\" data-object-version=\"" + esc(item.version) + "\"" + (reasons.length ? " disabled" : "") + ">" + (chosen ? "当前拆分来源" : "设为拆分来源") + "</button></div></article>";
    }).join("");
  }
  function renderSplitPager(){
    const state = splitState; if (!state) return; const page = byId("reorg-split-page"), prev = byId("reorg-split-prev"), next = byId("reorg-split-next");
    if (page) page.textContent = state.loaded ? "第 " + state.page + " / " + state.pages + " 页" : ""; if (prev) prev.disabled = !state.loaded || state.page <= 1 || state.loading; if (next) next.disabled = !state.loaded || !state.more || state.nextPage == null || state.loading;
  }
  async function loadSplitObjects(page){
    const state = splitState, sel = splitSelectorReady(), s = scopeValue(); if (!state || !sel || !s) return;
    const gen = scopeGen, seq = ++splitListSeq; const pageNo = Number(page) || 1; const queryEl = byId("reorg-split-query"), typeEl = byId("reorg-split-type");
    const query = queryEl ? String(queryEl.value || "").trim() : "", kind = typeEl ? String(typeEl.value || "") : ""; const ps = Number(sel.page_size_default); const pageSize = Number.isInteger(ps) && ps > 0 ? ps : state.pageSize;
    const body = {account:s.account, room:s.room, page:pageNo, page_size:pageSize}; if (query) body.query = query; if (kind) body.object_type = kind;
    state.loading = true; state.page = pageNo; setSplitInlineError(""); setSplitListStatus("正在查找可拆来源…"); renderSplitObjects(); renderSplitPager();
    try {
      const data = await AdminUI.api("/api/reorg/" + sel.list_action, {method:"POST", json:body});
      if (seq !== splitListSeq || gen !== scopeGen || state !== splitState) return;
      if (!data || typeof data !== "object" || (data.account_scope_id != null && Number(data.account_scope_id) !== Number(s.account)) || (data.group_scope_id != null && Number(data.group_scope_id) !== Number(s.room))) throw new Error("对象列表范围与当前账号/群不一致，已忽略。");
      state.items = Array.isArray(data.items) ? data.items.slice() : []; state.total = Number(data.total == null ? state.items.length : data.total); state.page = Number(data.page == null ? pageNo : data.page); state.pages = Math.max(1, Number(data.pages == null ? 1 : data.pages)); state.more = !!data.more; state.nextPage = data.next_page == null ? null : Number(data.next_page); state.loaded = true; state.loading = false;
      setSplitListStatus("共 " + state.total + " 个可拆来源候选"); renderSplitObjects(); renderSplitPager();
    } catch (e) { if (seq !== splitListSeq || gen !== scopeGen || state !== splitState) return; state.loading = false; renderSplitPager(); setSplitListStatus("拆分来源查询未完成，请稍后重试。"); setSplitInlineError(msg(e)); }
  }

  function pyLen(text){ return Array.from(String(text == null ? "" : text)).length; }
  function splitRequiredNames(kind){ return ({entity:["canonical_name","entity_type"], meme:["term"], work:["title"], chapter:["work_object_id","content"], episode:["start_ts_ms","end_ts_ms","transcript"]})[kind] || []; }
  function splitFieldDefs(source, forPart){
    if (!source) return [];
    return mergeFieldItems(source).filter(item => { if (!item || typeof item.name !== "string" || !item.name || item.name === "char_count") return false; if (item.kind === "list") return false; if (item.value !== null && typeof item.value === "object") return false; if (typeof item.value === "boolean") return false; if (!forPart && item.immutable === true) return false; if (forPart && item.immutable === true && !(source.object_type === "chapter" && item.name === "work_object_id")) return false; return true; });
  }
  function splitInitialValue(value){ if (value === undefined || value === null) return ""; if (typeof value === "object") return value.object_id != null ? String(value.object_id) : ""; return String(value); }
  function splitFieldLabel(def){ return SPLIT_FIELD_LABELS[def.name] || def.label || def.name; }
  function splitFieldIsNumeric(def){ return def && (def.kind === "number" || def.kind === "integer" || def.kind === "ref"); }
  function splitFieldHtml(def, attrName, value, idPrefix, disabled, required){
    const id = idPrefix + "-" + def.name; const label = splitFieldLabel(def); const leaf = required.indexOf(def.name) >= 0 ? " *" : "";
    const attrs = "id=\"" + esc(id) + "\" " + attrName + "=\"" + esc(def.name) + "\" aria-label=\"" + esc(label) + "\"" + (disabled ? " disabled" : "") + (def.immutable ? " readonly" : "");
    const body = SPLIT_LONG_FIELDS.has(def.name) ? "<textarea rows=2 " + attrs + ">" + esc(value) + "</textarea>" : "<input " + attrs + " type=\"" + (splitFieldIsNumeric(def) ? "number" : "text") + "\"" + (def.kind === "number" ? " step=\"any\"" : (splitFieldIsNumeric(def) ? " step=\"1\"" : "")) + " value=\"" + esc(value) + "\">";
    return "<div class=\"" + (SPLIT_LONG_FIELDS.has(def.name) ? "reorg-split-wide" : "") + "\"><label for=\"" + esc(id) + "\">" + esc(label) + leaf + "</label>" + body + "</div>";
  }
  function makeSplitPartState(){
    const state = splitState, source = state.source; state.tempSeq += 1; const part = {tempId:"part-" + state.tempSeq, fields:{}, msgs:{}};
    splitFieldDefs(source, true).forEach(def => { part.fields[def.name] = splitInitialValue(def.value); });
    (Array.isArray(source.sources) ? source.sources : []).forEach((msg, idx) => { part.msgs[String(idx)] = {checked:false, mode:"full", start:"0", end:String(pyLen(msg.content))}; });
    return part;
  }
  function renderSplitSource(){
    const state = splitState, box = byId("reorg-split-source"); if (!state || !box) return;
    if (!state.source) { box.textContent = "尚未选择拆分来源。"; return; }
    const src = state.source; box.innerHTML = "<div class=reorg-selected-item data-split-source-selected data-object-id=\"" + Number(src.object_id) + "\"><span><strong>" + esc(src.title || "（无标题对象）") + "</strong> · " + esc(mergeTypeLabel(src.object_type, src.type_label)) + " · v" + esc(src.version) + "</span><span class=muted>来源对象编号与版本已由详情核实并锁定</span></div>";
  }
  function renderSplitPartsHtml(lock){
    const state = splitState, source = state.source; const disabled = lock ? " disabled" : ""; const defs = splitFieldDefs(source, true); const required = splitRequiredNames(source.object_type); const typeLabel = mergeTypeLabel(source.object_type, source.type_label);
    return state.parts.map((part, pi) => {
      let fieldsHtml = defs.map(def => splitFieldHtml(def, "data-split-part-field", part.fields[def.name] == null ? "" : part.fields[def.name], "reorg-split-" + part.tempId, !!lock, required)).join("");
      if (!fieldsHtml) fieldsHtml = "<p class=muted>该类型没有可普通编辑的字段。</p>";
      const msgsHtml = (Array.isArray(source.sources) ? source.sources : []).map((msg, mi) => {
        const choice = part.msgs[String(mi)] || {checked:false, mode:"full", start:"0", end:String(pyLen(msg.content))}; const total = pyLen(msg.content); const cbId = "reorg-split-" + part.tempId + "-msg-" + mi; const modeId = cbId + "-mode"; const startId = cbId + "-start"; const endId = cbId + "-end";
        return "<div class=reorg-split-msg data-split-msg=\"" + mi + "\" data-msg-uid=\"" + esc(msg.msg_uid) + "\"><label class=reorg-split-msg-check for=\"" + cbId + "\"><input id=\"" + cbId + "\" type=checkbox data-split-msg-check data-msg-index=\"" + mi + "\"" + (choice.checked ? " checked" : "") + disabled + "> 选择原消息 " + (mi + 1) + " · " + esc(mergeSourceRoleLabels[msg.source_role] || "来源消息") + (msg.sender_name ? " · " + esc(msg.sender_name) : "") + "</label>" +
          "<div class=reorg-split-msg-content>" + esc(msg.content == null ? "" : String(msg.content)) + "</div><div class=reorg-split-msg-controls><div><label for=\"" + modeId + "\">原消息 " + (mi + 1) + " 的范围</label><select id=\"" + modeId + "\" data-split-msg-mode data-msg-index=\"" + mi + "\"" + disabled + "><option value=\"full\"" + (choice.mode === "full" ? " selected" : "") + ">整条原文</option><option value=\"range\"" + (choice.mode === "range" ? " selected" : "") + ">片段（指定字符位置）</option></select></div>" +
          "<div class=reorg-split-range><label for=\"" + startId + "\">起始位置（含）<input id=\"" + startId + "\" type=number min=0 step=1 data-split-range-start data-msg-index=\"" + mi + "\" value=\"" + esc(choice.start) + "\"" + disabled + "></label><label for=\"" + endId + "\">结束位置（不含）<input id=\"" + endId + "\" type=number min=0 step=1 data-split-range-end data-msg-index=\"" + mi + "\" value=\"" + esc(choice.end) + "\"" + disabled + "></label></div>" +
          "<div class=reorg-split-char-note>该消息共 <b data-split-char-count=\"" + mi + "\">" + total + "</b> 个字符（汉字、表情等都按一个字符计数；片段从位置 0 开始，结束位置不含）</div></div></div>";
      }).join("");
      return "<section class=reorg-split-part data-split-part-index=\"" + pi + "\" data-temp-id=\"" + esc(part.tempId) + "\" aria-label=\"拆分部分 " + (pi + 1) + "\"><div class=reorg-split-part-head><h5>部分 " + (pi + 1) + " <span class=muted>将新建为" + esc(typeLabel) + "</span></h5><button type=button class=\"btn btn-quiet\" data-split-remove-part=\"" + pi + "\"" + ((state.parts.length <= 1 || lock) ? " disabled" : "") + ">移除部分</button></div>" +
        "<div class=reorg-split-part-fields>" + fieldsHtml + "</div><div class=reorg-split-msgs><h6>原文/来源：从本群可见原消息勾选整条或片段（每个部分至少一条）</h6>" + (msgsHtml || "<p class=muted>来源没有可定位的可见原消息。</p>") + "</div></section>";
    }).join("");
  }
  function splitPartLabel(part, index){ const source = splitState.source; const key = ({entity:"canonical_name",meme:"term",work:"title",chapter:"title",episode:"topic_title"})[source.object_type] || "title"; const title = part.fields[key] || "（未填写名称）"; return "部分 " + (index + 1) + "「" + title + "」"; }
  function reconcileSplitChoices(){
    const state = splitState; if (!state || !state.source || !state.parts.length) return {aliases:[], links:[], children:[]};
    const source = state.source, temps = state.parts.map(p => p.tempId), first = temps[0];
    if (state.sourceAction === "archive") { if (temps.indexOf(state.primaryPart) < 0) state.primaryPart = first; } else state.primaryPart = null;
    const aliases = (Array.isArray(source.aliases) ? source.aliases : []).map(al => { const key = String(al.alias_id); const allowed = temps.map(t => "move:" + t).concat(["drop", "keep"]); const fallback = state.sourceAction === "retain" ? "keep" : "move:" + first; if (allowed.indexOf(state.aliasChoices[key]) < 0) state.aliasChoices[key] = fallback; return {alias_id:Number(al.alias_id), alias:String(al.alias || ""), scope_id:Number(al.scope_id), scope_label:String(al.scope_label || "本群"), allowed, choice:state.aliasChoices[key]}; });
    const links = (Array.isArray(source.links) ? source.links : []).map(l => { const key = String(l.link_id); const allowed = temps.map(t => "redirect:" + t).concat(["drop", "keep"]); const selfLink = Number(l.other_object_id) === Number(source.object_id); const fallback = state.sourceAction === "retain" ? "keep" : (selfLink ? "drop" : "redirect:" + first); if (allowed.indexOf(state.linkChoices[key]) < 0) state.linkChoices[key] = fallback; return {link_id:Number(l.link_id), relation:String(l.relation || ""), relation_label:l.predicate || mergeRelationLabels[l.relation] || String(l.relation || ""), other_title:String(l.other_title || ""), direction:String(l.direction || "out"), selfLink, allowed, choice:state.linkChoices[key]}; });
    const children = source.object_type === "work" ? (Array.isArray(source.children) ? source.children : []).map(ch => { const key = String(ch.object_id); const allowed = temps.map(t => "move:" + t).concat(state.sourceAction === "retain" ? ["keep"] : []); const fallback = state.sourceAction === "retain" ? "keep" : "move:" + first; if (allowed.indexOf(state.childChoices[key]) < 0) state.childChoices[key] = fallback; return {child_object_id:Number(ch.object_id), title:String(ch.title || "章节"), version:Number(ch.version || 1), allowed, choice:state.childChoices[key]}; }) : [];
    return {aliases, links, children, temps};
  }
  function splitOptionText(value){
    const state = splitState; const sep = value.indexOf(":"); const verb = sep >= 0 ? value.slice(0, sep) : value; const temp = sep >= 0 ? value.slice(sep + 1) : ""; const idx = state.parts.findIndex(p => p.tempId === temp); const partName = idx >= 0 ? splitPartLabel(state.parts[idx], idx) : "所选部分";
    if (verb === "move") return "分配给 " + partName; if (verb === "redirect") return "重定向到 " + partName; if (verb === "dedupe") return "与 " + partName + " 去重"; return splitAliasLabels[value] || splitLinkLabels[value] || splitChildLabels[value] || "按所选方式处理";
  }
  function splitChoiceOptions(allowed, current){ return allowed.map(value => "<option value=\"" + esc(value) + "\"" + (value === current ? " selected" : "") + ">" + esc(splitOptionText(value)) + "</option>").join(""); }
  function renderSplitEditor(){
    const state = splitState, editor = byId("reorg-split-editor"); if (!state || !editor) return;
    if (!state.source) { editor.hidden = true; editor.classList.remove("is-locked"); return; }
    editor.hidden = false; const lock = ordinaryModeLockReason("split"); const disabled = lock ? " disabled" : ""; const source = state.source; const model = reconcileSplitChoices();
    editor.classList.toggle("is-locked", !!lock);
    const actionEl = byId("reorg-split-source-action"); if (actionEl) { actionEl.disabled = !!lock; actionEl.value = state.sourceAction; }
    const primaryEl = byId("reorg-split-primary-part"); if (primaryEl) { primaryEl.replaceChildren(); state.parts.forEach((p, i) => primaryEl.add(new Option(splitPartLabel(p, i), p.tempId))); primaryEl.disabled = !!lock || state.sourceAction !== "archive"; primaryEl.value = state.primaryPart || (state.parts[0] ? state.parts[0].tempId : ""); }
    const wrap = byId("reorg-split-source-fields-wrap"); if (wrap) wrap.hidden = state.sourceAction !== "retain"; const sourceFieldsEl = byId("reorg-split-source-fields");
    if (sourceFieldsEl) sourceFieldsEl.innerHTML = splitFieldDefs(source, false).map(def => splitFieldHtml(def, "data-split-source-field", state.sourceFields[def.name] == null ? "" : state.sourceFields[def.name], "reorg-split-source", !!lock, [])).join("") || "<p class=muted>该类型没有可编辑的残余额外字段。</p>";
    const partsEl = byId("reorg-split-parts"); if (partsEl) partsEl.innerHTML = renderSplitPartsHtml(lock);
    const aliasEl = byId("reorg-split-aliases"); if (aliasEl) aliasEl.innerHTML = model.aliases.length ? model.aliases.map(row => "<div class=reorg-diff-row data-split-alias-row=\"" + row.alias_id + "\"><div class=reorg-diff-row-head><strong>别名「" + esc(row.alias) + "」</strong><span class=muted>可见于" + esc(row.scope_label) + " · 原属于拆分来源</span></div><label for=\"reorg-split-alias-choice-" + row.alias_id + "\">分配可见别名：" + esc(row.alias) + "</label><select id=\"reorg-split-alias-choice-" + row.alias_id + "\" data-split-alias-choice=\"" + row.alias_id + "\" aria-label=\"分配别名 " + esc(row.alias) + "\"" + disabled + ">" + splitChoiceOptions(row.allowed, row.choice) + "</select></div>").join("") : "<p class=muted>来源没有可见别名需要分配。</p>";
    const linkEl = byId("reorg-split-links"); if (linkEl) linkEl.innerHTML = model.links.length ? model.links.map(row => "<div class=reorg-diff-row data-split-link-row=\"" + row.link_id + "\"><div class=reorg-diff-row-head><strong>关系「" + esc(row.relation_label) + "」</strong><span class=muted>" + (row.direction === "in" ? "来自" : "指向") + "「" + esc(row.other_title) + "」" + (row.selfLink ? " · 原本指向自己" : "") + "</span></div><label for=\"reorg-split-link-choice-" + row.link_id + "\">分配可见关系：" + esc(row.relation_label) + "</label><select id=\"reorg-split-link-choice-" + row.link_id + "\" data-split-link-choice=\"" + row.link_id + "\" aria-label=\"分配关系 " + esc(row.relation_label) + "\"" + disabled + ">" + splitChoiceOptions(row.allowed, row.choice) + "</select></div>").join("") : "<p class=muted>来源没有可见关系需要分配。</p>";
    const childEl = byId("reorg-split-children"); if (childEl) childEl.innerHTML = model.children.length ? model.children.map(row => "<div class=reorg-diff-row data-split-child-row=\"" + row.child_object_id + "\"><div class=reorg-diff-row-head><strong>章节「" + esc(row.title) + "」</strong><span class=muted>v" + esc(row.version) + " · 原属于拆分来源作品</span></div><label for=\"reorg-split-child-choice-" + row.child_object_id + "\">分配子项：" + esc(row.title) + "</label><select id=\"reorg-split-child-choice-" + row.child_object_id + "\" data-split-child-choice=\"" + row.child_object_id + "\" aria-label=\"分配子项 " + esc(row.title) + "\"" + disabled + ">" + splitChoiceOptions(row.allowed, row.choice) + "</select></div>").join("") : "<p class=muted>来源没有可见子项需要分配" + (source.object_type === "work" ? "。" : "（只有作品类型可能包含章节子项）。") + "</p>";
    updateSplitControls();
  }
  function updateSplitGuard(){
    const box = byId("reorg-split-guard"); if (!box) return;
    if (mergeState && mergeState.external) { box.hidden = false; box.textContent = "高级计划已保留，拆分不会覆盖它。可以在下方继续编辑，或点“新建拆分”确认替换。"; return; }
    const lock = ordinaryModeLockReason("split"); box.hidden = !lock; box.textContent = lock || "";
  }
  function updateSplitControls(){
    const sel = splitSelectorReady(), state = splitState, root = splitRoot(); if (!root || !state) return;
    const search = byId("reorg-split-search"), query = byId("reorg-split-query"), type = byId("reorg-split-type"); if (search) search.disabled = !sel; if (query) query.disabled = !sel; if (type) type.disabled = !sel;
    const add = byId("reorg-split-add-part"); if (add) add.disabled = !sel || !state.source || state.parts.length >= 32 || !!ordinaryModeLockReason("split");
  }
  function refreshSplitAfterStateChange(){ updateSplitGuard(); renderSplitSource(); renderSplitEditor(); renderSplitObjects(); renderSplitPager(); updateSplitControls(); }
  function clearSplitSelectionState(){
    splitDetailSeq += 1; const state = splitState; if (!state) return; state.source = null; state.sourceAction = "archive"; state.sourceFields = {}; state.primaryPart = null; state.parts = []; state.tempSeq = 0; state.aliasChoices = {}; state.linkChoices = {}; state.childChoices = {}; setSplitInlineError("");
  }

  function splitDetailProblem(obj){
    if (!obj || typeof obj !== "object") return "对象详情无效，未选择。";
    if (obj.status !== "active") return "对象已归档或当前不可用，未选择。";
    if (obj.selectable !== true) return "当前对象不可选，未选择。";
    if (obj.incomplete === true || (Array.isArray(obj.incomplete_reasons) && obj.incomplete_reasons.length)) { const list = (Array.isArray(obj.incomplete_reasons) ? obj.incomplete_reasons : []).map(mergeReasonText); return "对象信息不完整（" + (list.join("；") || "来源受限或截断") + "），当前不可拆分；未选择。"; }
    if (Array.isArray(obj.blocked_operations) && obj.blocked_operations.indexOf("split") >= 0) return "服务端当前阻止对该对象执行拆分；未选择。";
    if (!obj.reorganizable || obj.reorganizable.split !== true) return "服务端能力标记当前不可拆分（缺少可定位原文或材料不完整）；未选择。";
    if (!splitSupportedKind(obj.object_type)) return splitUnsupportedMessage(obj.object_type) + " 未选择。";
    const usable = (Array.isArray(obj.sources) ? obj.sources : []).some(src => src && !src.content_truncated && String(src.content || "").length > 0);
    if (!usable) return "拆分来源没有可见、未截断的本群原消息可定位；不可拆分，未选择。";
    return "";
  }
  async function pickSplitSource(id){
    const state = splitState, sel = splitSelectorReady(), s = scopeValue(); if (!state || !sel || !s || !splitRoot()) return;
    const lock = ordinaryModeLockReason("split"); if (lock) { setSplitInlineError(lock); return; }
    if (state.source) { setSplitInlineError("已选择拆分来源；如需更换，请先点击“新建拆分”并确认重置。"); return; }
    const item = state.items.find(x => Number(x.object_id) === Number(id)); if (!item) return;
    const blocked = splitCandidateReasons(item); if (blocked.length) { setSplitInlineError(blocked.join("；")); return; }
    const gen = scopeGen, seq = ++splitDetailSeq; setSplitInlineError(""); setSplitListStatus("正在核实拆分来源详情、版本与原文范围…");
    try {
      const res = await AdminUI.api("/api/reorg/" + sel.detail_action, {method:"POST", json:{account:s.account, room:s.room, object_id:Number(id)}});
      if (seq !== splitDetailSeq || gen !== scopeGen || state !== splitState) return;
      if (!res || typeof res !== "object" || Number(res.account_scope_id) !== Number(s.account) || Number(res.group_scope_id) !== Number(s.room)) { setSplitInlineError("对象详情不属于当前账号与群，已忽略；未选择。"); setSplitListStatus("对象详情未通过范围核实，未选择。"); return; }
      const obj = res.object; if (!obj || Number(obj.object_id) !== Number(id)) { setSplitInlineError("对象详情与所选候选不一致，未选择。"); return; }
      const problem = splitDetailProblem(obj); if (problem) { setSplitInlineError(problem); setSplitListStatus("对象详情未通过核实，未作为拆分来源。"); return; }
      const laterLock = ordinaryModeLockReason("split"); if (laterLock) { setSplitInlineError(laterLock); return; }
      const copy = clonePlain(obj); state.source = copy; state.sourceAction = "archive"; state.sourceFields = {}; state.primaryPart = null; state.parts = []; state.tempSeq = 0; state.aliasChoices = {}; state.linkChoices = {}; state.childChoices = {};
      splitFieldDefs(copy, false).forEach(def => { state.sourceFields[def.name] = splitInitialValue(copy.fields && Object.prototype.hasOwnProperty.call(copy.fields, def.name) ? copy.fields[def.name] : def.value); });
      state.parts.push(makeSplitPartState()); state.parts.push(makeSplitPartState());
      setSplitInlineError(""); renderSplitSource(); renderSplitEditor(); renderSplitObjects(); renderSplitPager(); renderMergeObjects(); updateSplitGuard(); updateSplitControls(); updateMergeGuard(); updateOrdinaryControls();
      writeSplitPlanFromState("已绑定拆分来源当前版本 v" + copy.version + "；请编辑各部分字段，并各自勾选本群原消息的整条或片段后生成计划。");
    } catch (e) { if (seq !== splitDetailSeq || gen !== scopeGen || state !== splitState || (mergeState && mergeState.external)) return; setSplitInlineError("拆分来源详情核实失败：" + msg(e)); setSplitListStatus("来源详情核实失败，未选择。"); }
  }
  function splitFieldOutput(def, raw){
    const label = splitFieldLabel(def); const text = raw === undefined || raw === null ? "" : String(raw);
    if (splitFieldIsNumeric(def)) { if (!text.trim()) return {error:label + " 需要填写数字"}; const num = Number(text); if (!Number.isFinite(num)) return {error:label + " 不是有效数字"}; if ((def.kind === "integer" || def.kind === "ref") && !Number.isInteger(num)) return {error:label + " 必须是整数"}; return {value:num}; }
    return {value:text};
  }
  function splitPartFieldsOutput(part, pi){
    const source = splitState.source; const defs = splitFieldDefs(source, true); const required = splitRequiredNames(source.object_type); const out = {};
    for (const def of defs) {
      const raw = part.fields[def.name]; const isRequired = required.indexOf(def.name) >= 0; const text = raw === undefined || raw === null ? "" : String(raw);
      if (!text.trim()) { if (isRequired) return {error:"部分 " + (pi + 1) + " 的必填字段「" + splitFieldLabel(def) + "」不能为空。"}; continue; }
      const parsed = splitFieldOutput(def, raw); if (parsed.error) return {error:"部分 " + (pi + 1) + "：" + parsed.error}; out[def.name] = parsed.value;
    }
    for (const name of required) { if (!Object.prototype.hasOwnProperty.call(out, name)) return {error:"部分 " + (pi + 1) + " 缺少必填的" + (SPLIT_FIELD_LABELS[name] || "字段") + "。"}; }
    return {fields:out};
  }
  function splitSourceFieldsOutput(){
    const state = splitState, source = state.source, out = {}; const defs = splitFieldDefs(source, false);
    for (const def of defs) { const raw = state.sourceFields[def.name]; const text = raw === undefined || raw === null ? "" : String(raw); if (!text.trim()) { if (def.kind !== "text" && splitFieldIsNumeric(def)) { if (text !== "") return {error:"残余字段「" + splitFieldLabel(def) + "」不是有效数字"}; } continue; } const parsed = splitFieldOutput(def, raw); if (parsed.error) return {error:"残余字段：" + parsed.error}; out[def.name] = parsed.value; }
    return {fields:out};
  }
  function buildSplitPlan(){
    const state = splitState, source = state.source, s = scopeValue(); if (!source || !s) return {error:"请先选择拆分来源。"}; if (!state.parts.length) return {error:"至少需要一个拆出的新部分。"};
    const model = reconcileSplitChoices(); const parts = [];
    for (let pi = 0; pi < state.parts.length; pi += 1) {
      const part = state.parts[pi]; const fieldsRes = splitPartFieldsOutput(part, pi); if (fieldsRes.error) return {error:fieldsRes.error};
      const refs = []; const sourceMessages = Array.isArray(source.sources) ? source.sources : [];
      for (let mi = 0; mi < sourceMessages.length; mi += 1) {
        const msg = sourceMessages[mi], choice = part.msgs[String(mi)]; if (!choice || !choice.checked) continue;
        const content = String(msg.content == null ? "" : msg.content); const total = pyLen(content); if (!content) return {error:"部分 " + (pi + 1) + " 选择的原消息 " + (mi + 1) + " 没有可定位原文。"};
        let start = 0, end = total; if (choice.mode === "range") { const rawS = String(choice.start == null ? "" : choice.start).trim(), rawE = String(choice.end == null ? "" : choice.end).trim(); const validInt = /^\d+$/.test(rawS) && /^\d+$/.test(rawE); const st = Number(rawS), en = Number(rawE); if (!validInt || !Number.isInteger(st) || !Number.isInteger(en) || st < 0 || st >= en || en > total) return {error:"部分 " + (pi + 1) + " 的原消息 " + (mi + 1) + " 片段范围无效：起始和结束都必须是整数，起始至少为 0、小于结束，结束不能超过本消息 " + total + " 个字符（汉字、表情等均按一个字符计）。当前起始「" + rawS + "」、结束「" + rawE + "」。"}; start = st; end = en; }
        refs.push({msg_uid:String(msg.msg_uid), source_role:String(msg.source_role || "evidence"), range:[start, end], attach:true});
      }
      if (!refs.length) return {error:"部分 " + (pi + 1) + " 至少勾选一条本群原消息作为原文/来源。"};
      parts.push({temp_id:part.tempId, object_type:source.object_type, fields:fieldsRes.fields, source_refs:refs, aliases:[], links:[], reason:"普通拆分部分 " + (pi + 1)});
    }
    const aliasRes = model.aliases.map(row => { const choice = row.choice; if (choice.indexOf("move:") === 0) return {alias_id:row.alias_id, action:"move", to:"$" + choice.slice(5)}; return {alias_id:row.alias_id, action:choice}; });
    const linkRes = model.links.map(row => { const choice = row.choice; if (choice.indexOf("redirect:") === 0) return {link_id:row.link_id, action:"redirect", to:"$" + choice.slice(9)}; return {link_id:row.link_id, action:choice}; });
    const childRes = model.children.map(row => { const choice = row.choice; if (choice.indexOf("move:") === 0) return {child_object_id:row.child_object_id, action:"move", to:"$" + choice.slice(5)}; return {child_object_id:row.child_object_id, action:"keep"}; });
    const op = {op_id:"split-1", type:"split", source:{object_id:Number(source.object_id), expected_version:Number(source.version)}, source_action:state.sourceAction};
    if (state.sourceAction === "archive") { op.primary_part = state.primaryPart || state.parts[0].tempId; op.redirect_source = true; } else { const sf = splitSourceFieldsOutput(); if (sf.error) return {error:sf.error}; op.redirect_source = false; op.source_fields = sf.fields; }
    op.parts = parts; op.alias_resolutions = aliasRes; op.link_resolutions = linkRes; op.child_resolutions = childRes; op.reason = "普通拆分：由界面绑定来源当前版本、部分字段、原消息范围与去向生成";
    const key = ({entity:"canonical_name",meme:"term",work:"title",chapter:"title",episode:"topic_title"})[source.object_type] || "title";
    const partNames = state.parts.map((p, i) => String(p.fields[key] || ("部分 " + (i + 1))));
    const title = ("普通拆分：" + String(source.title || "") + " → " + partNames.join("、")).slice(0, 200);
    const rationale = ("普通拆分来源「" + String(source.title || "") + "」为多个同类部分；字段、每个部分的原消息整条或片段（按字符位置记录原文范围）、可见别名/关系/子项去向由普通控件显式选择。").slice(0, 2000);
    return {plan:{schema_version:1, action_type:"apply_reorganization", account_scope_id:Number(s.account), group_scope_id:Number(s.room), title, rationale, operations:[op]}};
  }
  function writeSplitPlanFromState(message){
    const state = splitState, shared = mergeState; if (!state || !shared || !state.source) return;
    const lock = ordinaryModeLockReason("split"); if (lock) { setSplitInlineError(lock); updateSplitGuard(); updateSplitControls(); return; }
    const built = buildSplitPlan();
    if (built.error) {
      setSplitInlineError(built.error);
      if (shared.generatedText && shared.owner === "split" && els.plan.value === shared.generatedText) { els.plan.value = ""; clearSharedGeneratedPlan(); editGen++; setError(""); invalidatePreviewOutput(); setStatus("普通拆分当前不完整或无效，原计划已失效：" + built.error); update(); }
      updateSplitGuard(); updateSplitControls(); return;
    }
    setSplitInlineError(""); const text = JSON.stringify(built.plan, null, 2);
    if (els.plan.value.trim() && els.plan.value !== shared.generatedText) { shared.external = true; updateSplitGuard(); updateSplitControls(); renderMergeObjects(); updateMergeGuard(); updateOrdinaryControls(); return; }
    els.plan.value = text; setSharedGeneratedPlan(text, "split");
    editGen++; setError(""); invalidatePreviewOutput(); setStatus(message || "普通拆分选择已更新，请重新预览影响。"); update(); updateSplitGuard(); updateSplitControls(); renderMergeObjects(); updateMergeGuard(); updateOrdinaryControls();
  }
  function splitSelectionChanged(message){ if (!splitState) return; refreshSplitAfterStateChange(); writeSplitPlanFromState(message); }

  els.scope.onchange = async () => {
    const s = scopeValue();
    try { localStorage.setItem("studio.scope", s ? s.account + "/" + s.room : ""); } catch {}
    if (typeof history === "object") {
      history.replaceState(null, "", s ? "/reorganize?account=" + s.account + "&room=" + s.room : "/reorganize");
    }
    if (returnLink) returnLink.hidden = !s || s.account !== entry.account || s.room !== entry.room;
    await switchScope();
  };
  [["reorg-object-query", "reorg-object-search"], ["reorg-split-query", "reorg-split-search"]].forEach(([input, button]) => {
    byId(input)?.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        byId(button).click();
      }
    });
  });
  els.preview.onclick = doPreview; byId("reorg-save").onclick = doSave; els.submit.onclick = doSubmit; els.abandon.onclick = doAbandon; byId("reorg-refresh").onclick = reload;
  els.list.addEventListener("click", e => { const t = e.target; if (!t || !t.closest) return; const retry = t.closest("[data-retry-sync]"); if (retry) { if (!retry.disabled) retryChangesetSync(Number(retry.getAttribute("data-retry-sync"))); return; } const syncRefresh = t.closest("[data-sync-refresh]"); if (syncRefresh) { if (!syncRefresh.disabled) refreshSyncStatus(Number(syncRefresh.getAttribute("data-sync-refresh"))); return; } const b = t.closest("button"); if (!b || busy) return; if (b.dataset.load) loadDraft(b.dataset.load); else if (b.dataset.comp) doCompensate(Number(b.dataset.comp)); });
  const mergeRootEl = mergeRoot();
  if (mergeRootEl) {
    mergeRootEl.addEventListener("click", e => {
      const b = e.target && e.target.closest ? e.target.closest("[data-merge-action],[data-merge-remove-absorb]") : null; if (!b || b.disabled) return; if (!ordinaryMergeAvailable() || !mergeState) return;
      if (b.hasAttribute("data-merge-action")) chooseMergeCandidate(Number(b.getAttribute("data-object-id")), b.getAttribute("data-merge-action"));
      else if (b.hasAttribute("data-merge-remove-absorb")) removeMergeAbsorb(Number(b.getAttribute("data-merge-remove-absorb")));
    });
    mergeRootEl.addEventListener("change", e => { handleMergeDetailChange(e.target); });
    const resetMergeBtn = byId("reorg-ordinary-reset"); if (resetMergeBtn) resetMergeBtn.onclick = resetOrdinaryMergeExplicit;
    const searchMergeBtn = byId("reorg-object-search"); if (searchMergeBtn) searchMergeBtn.onclick = () => { if (!ordinaryMergeAvailable()) return; setMergeInlineError(""); loadMergeObjects(1); };
    const prevMergeBtn = byId("reorg-object-prev"); if (prevMergeBtn) prevMergeBtn.onclick = () => { if (mergeState && mergeState.loaded && mergeState.page > 1) loadMergeObjects(mergeState.page - 1); };
    const nextMergeBtn = byId("reorg-object-next"); if (nextMergeBtn) nextMergeBtn.onclick = () => { if (mergeState && mergeState.loaded && mergeState.more && mergeState.nextPage != null) loadMergeObjects(mergeState.nextPage); };
  }
  function handleSplitChange(target){
    const state = splitState; if (!state || !state.source || ordinaryModeLockReason("split") || !target) return;
    if (target.id === "reorg-split-source-action") { state.sourceAction = target.value; renderSplitEditor(); writeSplitPlanFromState("原对象去向已改为" + (state.sourceAction === "retain" ? "保留来源对象" : "归档来源对象") + "，请重新预览影响。"); return; }
    if (target.id === "reorg-split-primary-part") { state.primaryPart = target.value; writeSplitPlanFromState("主部分/原对象重定向目标已更新，请重新预览影响。"); return; }
    const partEl = target.closest ? target.closest("[data-split-part-index]") : null; const pi = partEl ? Number(partEl.getAttribute("data-split-part-index")) : -1;
    if (pi >= 0 && state.parts[pi]) {
      const part = state.parts[pi]; const miRaw = target.getAttribute("data-msg-index");
      if (target.hasAttribute("data-split-msg-check") && miRaw != null) { const mi = Number(miRaw); if (part.msgs[String(mi)]) { part.msgs[String(mi)].checked = !!target.checked; renderSplitEditor(); writeSplitPlanFromState("部分 " + (pi + 1) + " 的原消息选择已更新，请重新预览影响。"); } return; }
      if (target.hasAttribute("data-split-msg-mode") && miRaw != null) { const mi = Number(miRaw); if (part.msgs[String(mi)]) { part.msgs[String(mi)].mode = target.value === "range" ? "range" : "full"; renderSplitEditor(); writeSplitPlanFromState("原消息范围模式已更新为" + (part.msgs[String(mi)].mode === "range" ? "片段" : "整条") + "，请重新预览影响。"); } return; }
    }
    const aliasId = target.getAttribute("data-split-alias-choice"); if (aliasId != null) { state.aliasChoices[String(aliasId)] = target.value; writeSplitPlanFromState("可见别名分配已更新，请重新预览影响。"); return; }
    const linkId = target.getAttribute("data-split-link-choice"); if (linkId != null) { state.linkChoices[String(linkId)] = target.value; writeSplitPlanFromState("可见关系分配已更新，请重新预览影响。"); return; }
    const childId = target.getAttribute("data-split-child-choice"); if (childId != null) { state.childChoices[String(childId)] = target.value; writeSplitPlanFromState("子项分配已更新，请重新预览影响。"); }
  }
  function handleSplitInput(target){
    const state = splitState; if (!state || !state.source || ordinaryModeLockReason("split") || !target) return;
    const partEl = target.closest ? target.closest("[data-split-part-index]") : null; const pi = partEl ? Number(partEl.getAttribute("data-split-part-index")) : -1; const part = pi >= 0 ? state.parts[pi] : null;
    if (part && target.hasAttribute("data-split-part-field")) { const name = target.getAttribute("data-split-part-field"); part.fields[name] = target.value; writeSplitPlanFromState("部分 " + (pi + 1) + " 的字段「" + (SPLIT_FIELD_LABELS[name] || name) + "」已更新，请重新预览影响。"); return; }
    if (target.hasAttribute("data-split-source-field")) { const name = target.getAttribute("data-split-source-field"); state.sourceFields[name] = target.value; writeSplitPlanFromState("保留源对象的残余字段「" + (SPLIT_FIELD_LABELS[name] || name) + "」已更新，请重新预览影响。"); return; }
    if (part) { const miRaw = target.getAttribute("data-msg-index"); const mi = Number(miRaw); const choice = miRaw != null ? part.msgs[String(mi)] : null; if (choice && target.hasAttribute("data-split-range-start")) { choice.start = target.value; writeSplitPlanFromState("原消息片段起始位置已更新，请重新预览影响。"); return; } if (choice && target.hasAttribute("data-split-range-end")) { choice.end = target.value; writeSplitPlanFromState("原消息片段结束位置已更新，请重新预览影响。"); return; } }
  }
  const splitRootEl = splitRoot();
  if (splitRootEl) {
    splitRootEl.addEventListener("click", e => {
      const t = e.target; if (!t || !t.closest) return; const lock = ordinaryModeLockReason("split"); if (lock || !splitState || !splitSelectorReady()) return;
      const pick = t.closest("[data-split-pick]"); if (pick) { if (!pick.disabled) pickSplitSource(Number(pick.getAttribute("data-split-pick"))); return; }
      const addBtn = t.closest("#reorg-split-add-part"); if (addBtn) { if (addBtn.disabled || !splitState.source || splitState.parts.length >= 32) return; splitState.parts.push(makeSplitPartState()); splitSelectionChanged("已添加新部分，请填写字段并勾选其原消息。"); return; }
      const rm = t.closest("[data-split-remove-part]"); if (rm) { if (rm.disabled || !splitState.source || splitState.parts.length <= 1) return; const at = Number(rm.getAttribute("data-split-remove-part")); if (!Number.isInteger(at) || at < 0 || at >= splitState.parts.length) return; splitState.parts.splice(at, 1); splitSelectionChanged("已移除部分，普通拆分计划已更新，请重新预览影响。"); }
    });
    splitRootEl.addEventListener("change", e => { handleSplitChange(e.target); });
    splitRootEl.addEventListener("input", e => { handleSplitInput(e.target); });
    const resetSplitBtn = byId("reorg-split-reset"); if (resetSplitBtn) resetSplitBtn.onclick = resetOrdinaryMergeExplicit;
    const searchSplitBtn = byId("reorg-split-search"); if (searchSplitBtn) searchSplitBtn.onclick = () => { if (!splitSelectorReady()) return; setSplitInlineError(""); loadSplitObjects(1); };
    const prevSplitBtn = byId("reorg-split-prev"); if (prevSplitBtn) prevSplitBtn.onclick = () => { if (splitState && splitState.loaded && splitState.page > 1) loadSplitObjects(splitState.page - 1); };
    const nextSplitBtn = byId("reorg-split-next"); if (nextSplitBtn) nextSplitBtn.onclick = () => { if (splitState && splitState.loaded && splitState.more && splitState.nextPage != null) loadSplitObjects(splitState.nextPage); };
  }
  const trialQuestionsInput = byId("reorg-trial-questions"); if (trialQuestionsInput) trialQuestionsInput.addEventListener("input", () => { setTrialError(""); invalidateTrialBinding("questions"); });
  const trialRunButton = byId("reorg-trial-run"); if (trialRunButton) trialRunButton.onclick = doTrial;
  els.plan.addEventListener("input", () => {
    editGen++; setError(""); invalidatePreviewOutput();
    syncMergeLockFromTextInput();
    setStatus("编辑内容已变化，原预览已失效，请重新预览。"); update();
  });
  update(); loadOptions().catch(e => { setError(msg(e)); update(); });
})();
