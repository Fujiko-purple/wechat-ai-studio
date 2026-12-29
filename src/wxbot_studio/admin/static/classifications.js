// 分类发布管理台（纯静态 ES2020）。所有服务端文本都先经 esc 转义；预览凭据只保留在内存。
(() => {
  "use strict";

  const root = document.getElementById("classification-workspace");
  const toggle = document.getElementById("classification-toggle");
  const scopeSelect = document.getElementById("scope");
  if (!root || !toggle || !scopeSelect || !window.AdminUI) return;

  const KINDS = [
    { value: "entity", label: "entity 词条" },
    { value: "meme", label: "meme 群梗" },
    { value: "work", label: "work 作品" },
    { value: "chapter", label: "chapter 章节" },
    { value: "record", label: "record 通用记录" }
  ];
  const KIND_LABELS = {
    entity: "entity 词条", meme: "meme 群梗", work: "work 作品", chapter: "chapter 章节",
    member: "member 成员动态", episode: "episode 话题", record: "record 通用记录"
  };
  // 引用选择器只展示当前账号与群目录返回的对象；中文类型名优先取服务端 kind_label。
  const REF_KIND_FALLBACK = {
    entity: "实体", meme: "梗", work: "作品", chapter: "章节", record: "通用记录",
    member: "成员", episode: "话题"
  };
  const REF_LIMIT = 500;
  const TOP_KEYS = new Set([
    "schema_version", "name", "aliases", "definition", "include_when", "exclude_when",
    "positive_examples", "negative_examples", "retrieval_terms", "match", "semantic", "connections"
  ]);
  const MATCH_KEYS = new Set([
    "kinds", "domains", "categories", "any", "all", "none", "include_refs", "exclude_ids"
  ]);
  const FIELD_LABELS = {
    name: "名称", aliases: "别称", definition: "用途", include_when: "纳入边界",
    exclude_when: "排除边界", positive_examples: "用途正例", negative_examples: "用途反例",
    retrieval_terms: "补查词", match: "匹配条件", semantic: "逐条判断", connections: "分类联系"
  };
  const ACTION_LABELS = { publish: "发布", restore: "恢复", retire: "停用", merge: "合并", split: "拆分" };
  const REVIEW_LABELS = { pending: "待审核", approved: "已批准", rejected: "已拒绝", conflict: "需重新核对", reverted: "已撤销" };

  const byId = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[ch]);
  const isObj = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const list = value => Array.isArray(value) ? value : [];
  function asInt(value) {
    if (typeof value === "number") return Number.isSafeInteger(value) ? value : null;
    if (typeof value === "string" && /^\d+$/.test(value.trim())) {
      const n = Number(value.trim());
      return Number.isSafeInteger(n) ? n : null;
    }
    return null;
  }
  const asPos = value => { const n = asInt(value); return n !== null && n >= 1 ? n : null; };
  const asNonNeg = value => { const n = asInt(value); return n !== null && n >= 0 ? n : null; };
  const num = value => { const n = asInt(value); return n !== null ? n.toLocaleString("zh-CN") : "—"; };
  const kindLabel = kind => KIND_LABELS[String(kind || "")] || String(kind || "未知类型");
  const statusLabel = status => status === "active" ? "用于回答" : status === "retired" ? "已停用" : String(status || "状态未知");
  const actionLabel = action => ACTION_LABELS[String(action || "")] || String(action || "未记录");
  const pendingActionLabel = action => action === "publish_classification" ? "发布 / 修订分类" : action === "retire_classification" ? "停用分类" : String(action || "分类提案");
  const reviewStatusLabel = status => REVIEW_LABELS[String(status || "")] || String(status || "待审核");

  let timeFmt = null;
  try {
    timeFmt = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  } catch (_) { timeFmt = null; }
  function fmtTime(value) {
    if (!value) return "—";
    const date = new Date(String(value));
    if (Number.isNaN(date.getTime())) return String(value);
    try { return timeFmt ? timeFmt.format(date) : date.toLocaleString("zh-CN"); } catch (_) { return String(value); }
  }

  let ticketCounter = 0;
  let opCounter = 0;
  let historyCounter = 0;
  let retireCounter = 0;

  function freshReview() { return { positive: "", negative: "", confirmed: false, rationale: "" }; }
  function freshEditor() {
    return { mode: "new", targetClassId: null, expectedHead: 0, draftId: null, advancedLoaded: false,
      original: {}, links: [], lockedExamples: {} };
  }
  function freshReferences() { return { seq: 0, status: "idle", options: [], error: "" }; }
  function blankState(open) {
    return {
      open: !!open, ticket: 0, opSeq: 0, group: null, catalog: null, schemaReady: false,
      catalogBusy: false, settingsBusy: false, historySeq: 0, history: null,
      editor: freshEditor(), preview: null, previewBusy: false, submitBusy: false, repreviewBusy: false,
      previewKind: null, failedPreview: null, restoreIntent: null, review: freshReview(), notice: null, retire: null,
      refs: freshReferences()
    };
  }
  let state = blankState(false);
  const stale = (at, op) => at !== state.ticket || !state.open || (op !== undefined && op !== state.opSeq);

  function apiError(err) {
    const payload = err && err.payload;
    if (isObj(payload) && typeof payload.error === "string" && payload.error.trim()) return payload.error.trim();
    if (typeof payload === "string" && payload.trim() && payload.length < 300) return payload.trim();
    if (err && err.name === "TypeError") return "暂时无法连接管理台，请检查本机服务后重试。";
    return "操作未完成，请稍后重试。";
  }
  function denyScope(error) {
    if (!state.group || ![401,403].includes(error.status)) return false;
    const { account, room } = state.group;
    scopeSelect.dispatchEvent(new CustomEvent("views:denied", { detail: { account, room, error } }));
    return true;
  }
  function api(name, body) {
    if (!state.group) {
      const missing = new Error("scope missing");
      missing.payload = { error: "尚未选定当前账号与群，请重新读取范围。" };
      return Promise.reject(missing);
    }
    const owner = state;
    return AdminUI.api("/api/views/" + name, {
      method: "POST",
      json: Object.assign({}, body || {}, { account: state.group.account, room: state.group.room })
    }).catch(error => {
      if (state === owner) denyScope(error);
      throw error;
    });
  }

  function showError(message) {
    const el = byId("cls-error");
    if (!el) return;
    el.textContent = String(message || "");
    el.hidden = !el.textContent;
  }
  function clearError() {
    const el = byId("cls-error");
    if (el) { el.hidden = true; el.textContent = ""; }
  }
  function showFormError(message) {
    const el = byId("cls-form-error");
    if (!el) return;
    el.textContent = String(message || "");
    el.hidden = !el.textContent;
  }
  function clearFormError() {
    const el = byId("cls-form-error");
    if (el) { el.hidden = true; el.textContent = ""; }
  }
  function showPreviewError(message) {
    const el = byId("cls-preview-error");
    if (!el) return;
    el.classList.add("callout", "callout-error");
    el.textContent = String(message || "");
    el.hidden = !el.textContent;
    if (!el.hidden) { try { el.focus({ preventScroll: true }); } catch (_) {} }
  }
  function clearPreviewError() {
    const el = byId("cls-preview-error");
    if (el) { el.hidden = true; el.textContent = ""; el.classList.remove("callout", "callout-error"); }
  }
  function reveal(el) {
    if (el && typeof el.scrollIntoView === "function") {
      try { el.scrollIntoView({ block: "nearest" }); } catch (_) {}
    }
  }
  function focusEl(el) {
    if (!el) return;
    try { el.focus({ preventScroll: true }); } catch (_) {}
  }

  function renderNotice() {
    const el = byId("cls-notice");
    if (!el) return;
    const notice = state.notice;
    if (!notice) { el.hidden = true; el.replaceChildren(); return; }
    let html = "";
    if (notice.type === "text") {
      html = `<p>${esc(notice.text)}</p>`;
    } else if (notice.type === "proposal") {
      const pid = asPos(notice.proposalId);
      const status = typeof notice.reviewStatus === "string" && notice.reviewStatus ? notice.reviewStatus : "pending";
      const link = pid !== null ? `<a class="text-link" href="/inbox/${pid}">前往审核页查看提案 #${pid}</a>` : "";
      const createdText = notice.created === false ? "同一内容此前已有提案，未重复创建。" : "";
      if (status === "pending") {
        let main = "发布提案已提交审核，分类变更尚未生效。只有管理员在审核页人工批准后才会生效。";
        if (notice.kind === "retire") main = "停用提案已提交审核，分类尚未停用。只有管理员在审核页人工批准后才会停用；停用不会删除知识、原文或历史版本。";
        if (notice.kind === "restore") main = "恢复提案已提交审核，分类尚未恢复。只有管理员在审核页人工批准后才生效；旧版本不会被覆盖。";
        html = `<p><b>${esc(main)}</b>${createdText ? " " + esc(createdText) : ""}</p>${link}`;
      } else {
        html = `<p><b>提案当前状态：${esc(reviewStatusLabel(status))}。</b>${createdText ? " " + esc(createdText) : ""}</p>${link}`;
      }
    }
    el.innerHTML = html;
    el.hidden = !html;
  }
  function focusNotice() {
    const el = byId("cls-notice");
    if (!el || el.hidden) return;
    focusEl(el);
    reveal(el);
  }
  function showProposalNotice(kind, result) {
    const pid = asPos(result && result.proposal_id);
    if (pid === null) {
      showError("服务端未返回有效的提案编号，请刷新后在待审核提案中核对，先不要重复提交。");
      return false;
    }
    clearError();
    state.notice = {
      type: "proposal", kind, proposalId: pid, created: result.created !== false,
      reviewStatus: typeof result.review_status === "string" && result.review_status ? result.review_status : "pending"
    };
    renderNotice();
    focusNotice();
    return true;
  }

  function skeletonHTML() {
    return `
    <div class="cls-shell">
      <h2 id="cls-page-title" class="cls-sr-only" tabindex="-1">分类发布工作区</h2>
      <div id="cls-error" class="callout callout-error cls-alert" role="alert" aria-live="assertive" hidden></div>
      <div id="cls-notice" class="cls-notice" role="status" aria-live="polite" tabindex="-1" hidden></div>
      <div id="cls-boot" class="panel cls-boot" role="status" aria-live="polite">
        <p class="cls-loading">正在读取当前账号与群的分类…</p>
      </div>
      <div id="cls-content" hidden>
        <div class="cls-shell">
          <section class="panel cls-scope" id="cls-scope-card" aria-labelledby="cls-scope-title">
            <div class="cls-card-head">
              <div>
                <h2 id="cls-scope-title">范围设置</h2>
                <p class="cls-hint">设置只属于当前账号与群；不会跨群生效。</p>
              </div>
            </div>
            <div id="cls-scope-body"></div>
          </section>

          <section class="panel" id="cls-classes-card" aria-labelledby="cls-classes-title">
            <div class="cls-card-head">
              <div>
                <h2 id="cls-classes-title">正式分类</h2>
                <p class="cls-hint">正式定义按版本保存。active（用于回答）表示可被后续回复规划按需选用；retired（已停用）表示后续不再使用，但历史和原文都保留。</p>
              </div>
              <span id="cls-class-count" class="cls-count"></span>
            </div>
            <div id="cls-capability"></div>
            <div id="cls-classes"></div>
          </section>

          <section class="panel" id="cls-pending-card" aria-labelledby="cls-pending-title">
            <div class="cls-card-head">
              <div>
                <h2 id="cls-pending-title">待审核提案</h2>
                <p class="cls-hint">提交只产生待审核提案；只有管理员在审核页人工批准后才生效。</p>
              </div>
              <span id="cls-pending-count" class="cls-count"></span>
            </div>
            <div id="cls-pending"></div>
          </section>

          <section class="panel" id="cls-drafts-card" aria-labelledby="cls-drafts-title">
            <div class="cls-card-head">
              <div>
                <h2 id="cls-drafts-title">管家草案</h2>
                <p class="cls-hint">草案只存在工作区，不是正式分类，尚未进入群回复。点“载入/预览”不会直接发布。</p>
              </div>
              <span id="cls-draft-count" class="cls-count"></span>
            </div>
            <div id="cls-drafts"></div>
          </section>

          <section class="panel" id="cls-history-card" aria-labelledby="cls-history-title" aria-describedby="cls-history-note" hidden>
            <div id="cls-history"></div>
          </section>

          <section class="panel" id="cls-form-card" aria-labelledby="cls-form-title">
            <div class="cls-card-head">
              <div>
                <h2 id="cls-form-title">新建分类</h2>
                <p id="cls-form-subtitle" class="cls-hint">用通俗语言说明用途和边界，再用有限条件限定匹配面。预览和提交都不会直接发布。</p>
              </div>
              <button type="button" class="btn" id="cls-editor-reset" data-cls-action="reset-editor">清空并新建</button>
            </div>
            <div id="cls-form-error" class="callout callout-error" role="alert" aria-live="assertive" hidden></div>
            <form id="cls-editor-form" novalidate autocomplete="off">
              <fieldset id="cls-editor-fields" class="cls-fields">
                <legend class="cls-sr-only">分类定义（v1）</legend>
                <div class="cls-field cls-span-2">
                  <label for="cls-f-name">名称 <span class="cls-req">（普通表单必填，最多 48 字）</span></label>
                  <input id="cls-f-name" name="name" type="text" maxlength="48" autocomplete="off" placeholder="例如：游戏机制与版本讨论">
                </div>
                <div class="cls-field">
                  <label for="cls-f-aliases">别称</label>
                  <textarea id="cls-f-aliases" name="aliases" rows="2" placeholder="每行一个，或用逗号分隔"></textarea>
                  <small>最多 24 项、每项最多 80 字。</small>
                </div>
                <div class="cls-field">
                  <label for="cls-f-terms">补查词</label>
                  <textarea id="cls-f-terms" name="retrieval_terms" rows="2" placeholder="每行一个，或用逗号分隔"></textarea>
                  <small>最多 24 项、每项最多 80 字；只是补查线索，不是权限。</small>
                </div>
                <div class="cls-field cls-span-2">
                  <label for="cls-f-definition">用途（一句话说明这组内容用于回答什么问题） <span class="cls-req">（普通表单必填，最多 500 字）</span></label>
                  <textarea id="cls-f-definition" name="definition" rows="3" maxlength="500" placeholder="说明它帮助回答哪类问题，而不是只写“相关资料”"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-include">纳入边界</label>
                  <textarea id="cls-f-include" name="include_when" rows="2" maxlength="1000" placeholder="哪些内容应纳入，最多 1000 字"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-exclude">排除边界</label>
                  <textarea id="cls-f-exclude" name="exclude_when" rows="2" maxlength="1000" placeholder="哪些相近内容不应纳入，最多 1000 字"></textarea>
                </div>
                <div class="cls-span-2" id="cls-decisions" hidden></div>
                <div class="cls-field cls-span-2" id="cls-links"></div>
                <fieldset class="cls-field cls-span-2 cls-kinds">
                  <legend>匹配记录类型（match.kinds）</legend>
                  <div class="cls-checks">
                    <label class="cls-check-option" for="cls-kind-entity"><input type="checkbox" id="cls-kind-entity" name="kinds" value="entity"><span>entity 词条</span></label>
                    <label class="cls-check-option" for="cls-kind-meme"><input type="checkbox" id="cls-kind-meme" name="kinds" value="meme"><span>meme 群梗</span></label>
                    <label class="cls-check-option" for="cls-kind-work"><input type="checkbox" id="cls-kind-work" name="kinds" value="work"><span>work 作品</span></label>
                    <label class="cls-check-option" for="cls-kind-chapter"><input type="checkbox" id="cls-kind-chapter" name="kinds" value="chapter"><span>chapter 章节</span></label>
                    <label class="cls-check-option" for="cls-kind-record"><input type="checkbox" id="cls-kind-record" name="kinds" value="record"><span>record 通用记录</span></label>
                  </div>
                  <small>静态五类（entity 词条、meme 群梗、work 作品、chapter 章节、record 通用记录）可由规则按类型自动匹配。成员动态（member）与话题（episode）不参与静态规则的自动匹配，只能在下方“手选引用”中精确手选对象与版本；运行时只在有明确时窗、经同群来源与身份核验时使用带时间的原话，不能借成员画像代替原话证据。</small>
                </fieldset>
                <div class="cls-field">
                  <label for="cls-f-domains">领域（match.domains）</label>
                  <textarea id="cls-f-domains" name="domains" rows="2" placeholder="逗号或换行分隔；需与已有领域元数据相符"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-categories">分类（match.categories）</label>
                  <textarea id="cls-f-categories" name="categories" rows="2" placeholder="逗号或换行分隔；需与已有分类元数据相符"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-any">任一关键词（match.any）</label>
                  <textarea id="cls-f-any" name="any" rows="2" placeholder="逗号或换行分隔；标题/别名/摘要中包含任一即可"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-all">全部关键词（match.all）</label>
                  <textarea id="cls-f-all" name="all" rows="2" placeholder="逗号或换行分隔；需要全部包含"></textarea>
                </div>
                <div class="cls-field">
                  <label for="cls-f-none">排除关键词（match.none）</label>
                  <textarea id="cls-f-none" name="none" rows="2" placeholder="逗号或换行分隔；包含任一即不自动纳入"></textarea>
                </div>
                <div class="cls-field cls-span-2 cls-ref-area" id="cls-ref-area">
                  <p id="cls-ref-catalog-status" class="cls-ref-status" role="status" aria-live="polite"></p>
                  <p id="cls-ref-override-hint" class="cls-hint cls-ref-override-hint" hidden>高级 JSON 当前已填写并覆盖普通表单：普通字段修改不会生效；按类型或名称的引用选择与移除会直接更新这份 JSON，并保留未识别字段。清空高级 JSON 可改用普通表单整体编辑。</p>
                  <fieldset class="cls-field cls-span-2 cls-ref-picker" data-cls-ref-picker="include">
                    <legend>直接纳入的对象（手选引用，固定版本）</legend>
                    <p class="cls-hint">从当前账号与群可见的对象中按类型和名称选择，添加时绑定该对象当前的版本；已选项显示在下方，可逐项移除。</p>
                    <div class="cls-ref-controls">
                      <div class="cls-field">
                        <label for="cls-ref-include-kind">纳入：按类型筛选</label>
                        <select id="cls-ref-include-kind" data-cls-ref-kind="include"><option value="">正在读取对象目录…</option></select>
                      </div>
                      <div class="cls-field">
                        <label for="cls-ref-include-select">纳入：按名称选择</label>
                        <select id="cls-ref-include-select" data-cls-ref-select="include"><option value="">请选择要纳入的对象</option></select>
                      </div>
                      <button type="button" class="btn" id="cls-ref-include-add" data-cls-action="ref-add" data-ref-key="include" disabled>添加到直接纳入</button>
                    </div>
                    <p class="cls-ref-note" id="cls-ref-include-note" role="status" aria-live="polite"></p>
                    <ul class="cls-ref-list" id="cls-ref-include-list" aria-label="直接纳入对象清单"></ul>
                  </fieldset>
                  <fieldset class="cls-field cls-span-2 cls-ref-picker" data-cls-ref-picker="exclude">
                    <legend>直接排除的对象（手选排除，优先于纳入）</legend>
                    <p class="cls-hint">从当前账号与群可见的对象中按类型和名称选择；排除优先于纳入，已排除项显示在下方，可逐项移除。</p>
                    <div class="cls-ref-controls">
                      <div class="cls-field">
                        <label for="cls-ref-exclude-kind">排除：按类型筛选</label>
                        <select id="cls-ref-exclude-kind" data-cls-ref-kind="exclude"><option value="">正在读取对象目录…</option></select>
                      </div>
                      <div class="cls-field">
                        <label for="cls-ref-exclude-select">排除：按名称选择</label>
                        <select id="cls-ref-exclude-select" data-cls-ref-select="exclude"><option value="">请选择要排除的对象</option></select>
                      </div>
                      <button type="button" class="btn" id="cls-ref-exclude-add" data-cls-action="ref-add" data-ref-key="exclude" disabled>添加到直接排除</button>
                    </div>
                    <p class="cls-ref-note" id="cls-ref-exclude-note" role="status" aria-live="polite"></p>
                    <ul class="cls-ref-list" id="cls-ref-exclude-list" aria-label="直接排除对象清单"></ul>
                  </fieldset>
                  <details class="cls-field cls-span-2 cls-advanced cls-ref-advanced" id="cls-refs-advanced">
                    <summary id="cls-refs-advanced-summary">高级：按编号手填手选引用与排除项（可选）</summary>
                    <p class="cls-hint">普通操作请用上方按类型和名称选择。这里保留原有手输入口：每行 object_id:version（如 42:3）；对象版本变化后该引用会失效，需要重新核对，不会自动更换版本。</p>
                    <div class="cls-ref-raw-grid">
                      <div class="cls-field">
                        <label for="cls-f-refs">手选引用（match.include_refs）</label>
                        <textarea id="cls-f-refs" name="include_refs" rows="2" placeholder="每行 object_id:version，例如 42:3"></textarea>
                        <small>最多 500 项；对象版本变化后该引用会失效，需要重新核对。</small>
                      </div>
                      <div class="cls-field">
                        <label for="cls-f-exclude-ids">排除知识编号（match.exclude_ids）</label>
                        <textarea id="cls-f-exclude-ids" name="exclude_ids" rows="2" placeholder="逗号或换行分隔正整数，例如 12, 34"></textarea>
                        <small>最多 500 个；排除优先于纳入。</small>
                      </div>
                    </div>
                  </details>
                </div>
                <div class="cls-field">
                  <label for="cls-f-positive">应命中的问题</label>
                  <textarea id="cls-f-positive" name="positive_examples" rows="2" placeholder="每行一个应命中这组内容的问法，最多 12 行"></textarea>
                  <small>每行最多 500 字，最多 12 条。</small>
                </div>
                <div class="cls-field">
                  <label for="cls-f-negative">应排除的问题</label>
                  <textarea id="cls-f-negative" name="negative_examples" rows="2" placeholder="每行一个不应命中的问法，最多 12 行"></textarea>
                  <small>每行最多 500 字，最多 12 条。</small>
                </div>
                <div class="cls-field cls-span-2">
                  <label for="cls-f-rationale">提交理由（可选，供审核参考）</label>
                  <textarea id="cls-f-rationale" name="rationale" rows="2" maxlength="2000" placeholder="为什么新增或修订这个分类，最多 2000 字"></textarea>
                </div>
                <details class="cls-advanced cls-span-2" id="cls-advanced">
                  <summary>高级 JSON 覆盖（可选）</summary>
                  <p class="cls-hint">仅在需要直接提供完整 ClassificationDefinitionV1 对象时填写。非空时覆盖上方结构化字段；必须是合法的 JSON 对象。非法内容会就地报错并保留输入，不会提交。</p>
                  <label for="cls-f-json">完整定义 JSON</label>
                  <textarea id="cls-f-json" name="advanced_json" rows="10" spellcheck="false" autocomplete="off" placeholder='{"schema_version":1,"name":"…","definition":"…","match":{…}}'></textarea>
                </details>
              </fieldset>
              <div class="cls-form-actions">
                <p class="cls-hint">“预览”只读取当前库并核对规则与影响，不会发布或改变回答；正式生效须在审核页人工批准。</p>
                <button type="submit" class="btn btn-primary" id="cls-publish-preview">预览规则与影响</button>
              </div>
            </form>
          </section>

          <section class="panel cls-preview" id="cls-preview-card" aria-labelledby="cls-preview-title" tabindex="-1" hidden></section>

          <dialog id="cls-retire-dialog" class="cls-dialog" aria-labelledby="cls-retire-title"></dialog>
        </div>
      </div>
    </div>`;
  }

  function attachRetireDialog(dlg) {
    if (!dlg) return;
    dlg.addEventListener("cancel", event => {
      if (state.retire && state.retire.submitting) { event.preventDefault(); return; }
      retireCounter++;
      state.retire = null;
    });
    dlg.addEventListener("close", () => {
      retireCounter++;
      state.retire = null;
    });
  }

  function mountSkeleton() {
    root.innerHTML = skeletonHTML();
    attachRetireDialog(byId("cls-retire-dialog"));
  }

  function closeAnyRetireDialog() {
    const current = state.retire;
    if (current) current.seq = ++retireCounter;
    const dlg = byId("cls-retire-dialog");
    state.retire = null;
    if (dlg && dlg.open) { try { dlg.close(); } catch (_) {} }
  }

  function showFatal(message) {
    const boot = byId("cls-boot");
    const content = byId("cls-content");
    root.removeAttribute("aria-busy");
    if (content) content.hidden = true;
    if (boot) {
      boot.hidden = false;
      boot.innerHTML = `<div class="callout callout-error" role="alert">${esc(message)}</div>
        <p class="cls-boot-retry"><button type="button" class="btn" data-cls-action="reload-scope">重新读取账号与群</button></p>`;
    }
  }

  function setWorkspaceMode(open) {
    document.getElementById("views").classList.toggle("classification-mode", open);
    root.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  }

  function openWorkspace() {
    if (state.open) return;
    state = blankState(true);
    state.ticket = ++ticketCounter;
    state.opSeq = ++opCounter;
    setWorkspaceMode(true);
    mountSkeleton();
    root.setAttribute("aria-busy", "true");
    const title = byId("cls-page-title");
    focusEl(title);
    reloadCurrentScope();
  }

  function closeWorkspace() {
    if (!state.open) return;
    closeAnyRetireDialog();
    state.ticket = ++ticketCounter;
    state.opSeq = ++opCounter;
    historyCounter++;
    retireCounter++;
    state = blankState(false);
    setWorkspaceMode(false);
    root.innerHTML = "";
    root.removeAttribute("aria-busy");
    focusEl(toggle);
  }

  // Never apply the index of a previously fetched options list to a new list.
  // views.js owns the selection. Every API request reauthorizes these exact IDs.
  function selectedScope() {
    const account = asPos(scopeSelect.dataset.account);
    const room = asPos(scopeSelect.dataset.room);
    if (scopeSelect.disabled || account === null || room === null) return null;
    return { account, room, name: byId("group-name").textContent, owner: byId("owner").textContent };
  }

  async function reloadCurrentScope() {
    if (!state.open) return;
    closeAnyRetireDialog();
    historyCounter++;
    retireCounter++;
    const at = ++ticketCounter;
    const op = ++opCounter;
    state = blankState(true);
    state.ticket = at;
    state.opSeq = op;
    mountSkeleton();
    root.setAttribute("aria-busy", "true");
    focusEl(byId("cls-page-title"));
    state.group = selectedScope();
    if (!state.group) {
      closeWorkspace();
      return;
    }
    state.catalogBusy = true;
    let catalogData;
    try {
      catalogData = await api("classification_catalog", {});
    } catch (err) {
      if (stale(at, op)) return;
      state.catalogBusy = false;
      showFatal("无法读取分类列表：" + apiError(err) + " 普通检索与群回复不受影响，可稍后重试。");
      return;
    }
    if (stale(at, op)) return;
    state.catalogBusy = false;
    applyCatalog(catalogData);
    const boot = byId("cls-boot");
    const content = byId("cls-content");
    root.removeAttribute("aria-busy");
    if (boot) boot.hidden = true;
    if (content) content.hidden = false;
    state.editor = freshEditor();
    state.review = freshReview();
    applyEditorChrome();
    renderCatalogSections();
    clearReferenceNotes();
    renderReferencePickers();
    renderNotice();
    applyBusyState();
    loadReferenceOptions();
  }

  function applyCatalog(data) {
    state.catalog = isObj(data) ? data : {};
    state.schemaReady = state.catalog.schema_ready === true;
    if (!state.schemaReady) {
      state.preview = null; state.previewBusy = false; state.submitBusy = false;
      state.failedPreview = null; state.restoreIntent = null; state.previewKind = null;
      hidePreviewCard();
    }
  }
  function catalogClasses() {
    return state.catalog ? list(state.catalog.classes).filter(isObj) : [];
  }
  function catalogDrafts() {
    return state.catalog ? list(state.catalog.drafts).filter(isObj) : [];
  }
  function catalogPending() {
    return state.catalog ? list(state.catalog.pending).filter(isObj) : [];
  }
  function findClass(classId) {
    const id = asPos(classId);
    if (id === null) return null;
    return catalogClasses().find(item => asPos(item.class_id) === id) || null;
  }
  function classDisplayName(cls, fallback) {
    if (cls && isObj(cls.definition) && typeof cls.definition.name === "string" && cls.definition.name) return cls.definition.name;
    return fallback || "";
  }
  function runtimeKindValues() {
    const raw = state.catalog && Array.isArray(state.catalog.runtime_kinds) ? state.catalog.runtime_kinds.filter(v => typeof v === "string") : [];
    const ordered = [];
    for (const k of KINDS) if (raw.includes(k.value)) ordered.push(k.value);
    for (const k of raw) if (!ordered.includes(k)) ordered.push(k);
    return ordered.length ? ordered : KINDS.map(k => k.value);
  }
  function unsupportedRuntimeKinds() {
    if (state.catalog && Array.isArray(state.catalog.unsupported_runtime_kinds)) return state.catalog.unsupported_runtime_kinds.filter(v => typeof v === "string");
    return ["member", "episode"];
  }

  function renderScopeCard() {
    const host = byId("cls-scope-body");
    if (!host) return;
    if (!state.group) { host.replaceChildren(); return; }
    const scopeText = esc(state.group.owner) + " · " + esc(state.group.name);
    if (!state.schemaReady) {
      host.innerHTML = `
        <div class="cls-scope-line"><p><b>当前范围：</b>${scopeText}</p><span class="cls-badge cls-status-muted">功能尚未安装</span></div>
        <p class="cls-hint">分类辅助与范围开关暂不可用；普通检索保持原路径。</p>`;
      return;
    }
    const settings = state.catalog && isObj(state.catalog.settings) ? state.catalog.settings : {};
    const enabled = settings.enabled === true;
    const epoch = asNonNeg(settings.epoch) ?? 0;
    const busy = !!(state.settingsBusy || state.catalogBusy);
    const buttonClass = enabled ? "btn cls-btn-warn" : "btn btn-primary";
    const buttonLabel = enabled ? "暂停本群分类辅助" : "开启本群分类辅助";
    host.innerHTML = `
      <div class="cls-scope-line">
        <div>
          <p><b>当前范围：</b>${scopeText}</p>
          <p class="cls-hint">范围设置 epoch：<b>${esc(epoch)}</b>。仅影响当前账号与群，分类辅助默认关闭。</p>
        </div>
        <span class="cls-badge ${enabled ? "cls-status-active" : "cls-status-muted"}">${enabled ? "本群分类辅助已开启" : "本群分类辅助已暂停"}</span>
      </div>
      <div class="cls-scope-actions">
        <button type="button" class="${buttonClass}" id="cls-settings-toggle" data-cls-action="toggle-settings" ${busy ? "disabled" : ""}>${buttonLabel}</button>
        <button type="button" class="btn" id="cls-refresh-list" data-cls-action="refresh-catalog" ${busy ? "disabled" : ""}>刷新列表</button>
        <span class="cls-hint" id="cls-settings-status" role="status" aria-live="polite">${state.settingsBusy ? "正在更新范围设置…" : ""}</span>
      </div>
      <p class="cls-hint">暂停只停止后续回复使用分类辅助：不会撤销已发布分类，也不会删除知识、原文或历史版本。开启后，回复规划可在需要时选用本群已发布且启用的分类；是否选用仍由每轮规划决定，普通检索始终保留。</p>`;
  }

  function matchSummaryHTML(rawMatch) {
    const match = isObj(rawMatch) ? rawMatch : {};
    const rows = [];
    function stringItems(value) {
      return list(value).filter(v => typeof v === "string" && v.trim()).map(v => v.trim());
    }
    const kinds = stringItems(match.kinds);
    if (kinds.length) rows.push(["记录类型", kinds.map(kindLabel).join("、")]);
    const labels = [["domains", "领域"], ["categories", "分类"], ["any", "任一关键词"], ["all", "全部关键词"], ["none", "排除关键词"]];
    for (const pair of labels) {
      const values = stringItems(match[pair[0]]);
      if (values.length) rows.push([pair[1], values.join("、")]);
    }
    const refs = list(match.include_refs).filter(isObj).map(ref => `${asPos(ref.object_id) ?? "?"}:${asPos(ref.version) ?? "?"}`);
    if (refs.length) rows.push(["手选引用", `${refs.length} 项（${refs.slice(0, 8).join("、")}${refs.length > 8 ? " …" : ""}）`]);
    const excluded = list(match.exclude_ids).map(asPos).filter(v => v !== null);
    if (excluded.length) rows.push(["排除知识编号", `${excluded.length} 个（${excluded.slice(0, 12).join("、")}${excluded.length > 12 ? " …" : ""}）`]);
   if (!rows.length) return '<span class="cls-muted">未设置匹配条件</span>';
    return '<dl class="cls-rule-list">' + rows.map(row => `<div><dt>${esc(row[0])}</dt><dd>${esc(row[1])}</dd></div>`).join("") + "</dl>";
  }

  function summaryHTML(definition, compact) {
    if (!isObj(definition)) return '<p class="cls-warning">分类定义暂时不可读取。</p>';
    const name = typeof definition.name === "string" ? definition.name : "";
    const purpose = typeof definition.definition === "string" ? definition.definition : "";
    const include = typeof definition.include_when === "string" ? definition.include_when : "";
    const exclude = typeof definition.exclude_when === "string" ? definition.exclude_when : "";
    const aliases = list(definition.aliases).filter(v => typeof v === "string" && v.trim());
    const parts = [];
    parts.push(`<div><dt>名称</dt><dd>${esc(name || "未填写（名称不是身份）")}</dd></div>`);
    if (!compact) parts.push(`<div><dt>用途</dt><dd>${esc(purpose || "未填写")}</dd></div>`);
    if (aliases.length) parts.push(`<div><dt>别称</dt><dd>${esc(aliases.join("、"))}</dd></div>`);
    parts.push(`<div><dt>纳入边界</dt><dd>${esc(include || "未填写")}</dd></div>`);
    parts.push(`<div><dt>排除边界</dt><dd>${esc(exclude || "未填写")}</dd></div>`);
    if (!definition.semantic) parts.push(`<div><dt>匹配条件</dt><dd>${matchSummaryHTML(definition.match)}</dd></div>`);
    return '<dl class="cls-summary-list">' + parts.join("") + "</dl>" + (compact ? "" : classificationExtras.summary(definition));
  }

  function renderCapabilityHTML() {
    if (!state.schemaReady) return '<div class="callout cls-schema-missing" role="status"><strong>分类功能尚未安装，普通检索保持原路径。</strong></div>';
    const supported = runtimeKindValues().map(kindLabel).join("、");
    const unsupported = unsupportedRuntimeKinds().map(kindLabel).join("、");
    return `<div class="cls-capability" role="note">
      <p><b>静态规则自动匹配范围（静态五类）：</b>${esc(supported)}。</p>
      <p class="cls-hint">${unsupported ? esc(unsupported) + " 静态预览不纳入，也不能借成员画像代替原话证据；仅可在分类“手选引用”中按对象与固定版本精确手选，运行时仍须明确时窗、同群来源与身份核验的原话，且不绕过权限或父项可见性。" : "其他未列出的记录类型静态预览不纳入；仅可按对象精确手选，运行时仍须明确时窗、同群来源与身份核验，不能借画像绕过限制。"} 预览中的当前命中数量只表示静态规则匹配结果，不代表固定成员名单，也不保证每轮都被选用。</p>
    </div>`;
  }

  function pendingForClass(cls) {
    const cid = asPos(cls.class_id);
    const head = asNonNeg(cls.head_version);
    if (cid === null) return [];
    return catalogPending().filter(p => {
      const payload = isObj(p.payload) ? p.payload : {};
      return asPos(payload.target_class_id) === cid && p.action_type === "publish_classification" &&
        (payload.expected_head === undefined || payload.expected_head === null || asInt(payload.expected_head) === head);
    });
  }
  function retirePendingForClass(cls) {
    const cid = asPos(cls.class_id);
    if (cid === null) return [];
    return catalogPending().filter(p => {
      const payload = isObj(p.payload) ? p.payload : {};
      return p.action_type === "retire_classification" && asPos(payload.target_class_id) === cid;
    });
  }

  function renderPending() {
    const host = byId("cls-pending");
    const countEl = byId("cls-pending-count");
    if (!host) return;
    if (!state.schemaReady) { host.replaceChildren(); if (countEl) countEl.textContent = ""; return; }
    const pending = catalogPending();
    if (countEl) countEl.textContent = pending.length ? `${pending.length} 条` : "";
    if (!pending.length) {
      host.innerHTML = '<p class="cls-empty">当前没有待审核的分类提案。提交后须在审核页经人工批准才会生效。</p>';
      return;
    }
    host.innerHTML = '<ul class="cls-pending-list">' + pending.map(item => {
      const pid = asPos(item.id);
      const payload = isObj(item.payload) ? item.payload : {};
      const targetId = asPos(payload.target_class_id);
      const cls = targetId !== null ? findClass(targetId) : null;
      const name = (isObj(payload.definition) && typeof payload.definition.name === "string" && payload.definition.name) || classDisplayName(cls, targetId !== null ? "分类 #" + targetId : "新分类");
      const base = asNonNeg(item.base_version !== undefined && item.base_version !== null ? item.base_version : payload.expected_head);
      const status = typeof item.review_status === "string" ? item.review_status : "pending";
      const statusBadge = status === "pending" ? "待审核" : status === "conflict" ? "需重新核对" : reviewStatusLabel(status);
      const link = pid !== null ? `<a class="text-link" href="/inbox/${pid}">前往审核提案 #${pid}</a>` : '<span class="cls-muted">提案编号缺失</span>';
      return `<li class="cls-pending-item">
        <div class="cls-pending-main">
          <span class="cls-badge ${status === "pending" ? "cls-badge-wait" : "cls-badge-conflict"}">${esc(statusBadge)}</span>
          <b>${esc(name)}</b>
          <span class="cls-muted">· ${esc(pendingActionLabel(item.action_type))}</span>
          <small>${targetId !== null ? "目标分类 #" + targetId : "新分类"}${base !== null ? " · 基线 v" + base : ""}</small>
        </div>
        <p class="cls-hint">尚未生效，批准前不影响群回复。${status === "conflict" ? "提案可能已过期或冲突，请进入审核页查看并重新核对。" : "是否批准由审核人单独决定。"}</p>
        ${link}
      </li>`;
    }).join("") + "</ul>";
  }

  function renderClasses() {
    const host = byId("cls-classes");
    const countEl = byId("cls-class-count");
    const cap = byId("cls-capability");
    if (!host) return;
    if (cap) cap.innerHTML = renderCapabilityHTML();
    if (countEl) countEl.textContent = "";
    if (!state.schemaReady) {
      host.innerHTML = '<p class="cls-empty">分类功能尚未安装，暂无正式分类可显示。普通检索保持原路径。</p>';
      return;
    }
    const classes = catalogClasses();
    if (countEl) countEl.textContent = classes.length ? `共 ${classes.length} 个` : "";
    if (!classes.length) {
      host.innerHTML = '<p class="cls-empty">本群还没有正式分类。可以新建分类，或从下方管家草案载入后预览送审。</p>';
      return;
    }
    host.innerHTML = '<div class="cls-class-grid">' + classes.map(cls => {
      const cid = asPos(cls.class_id);
      const head = asNonNeg(cls.head_version);
      const status = typeof cls.status === "string" ? cls.status : "unknown";
      const def = isObj(cls.definition) ? cls.definition : null;
      const name = classDisplayName(cls, "（未命名分类）");
      const purpose = def && typeof def.definition === "string" && def.definition ? def.definition : "未填写用途说明";
      const updated = (cls.version && isObj(cls.version) && cls.version.created_at) || cls.updated_at;
      const pendingRev = pendingForClass(cls);
      const retirePending = retirePendingForClass(cls);
      const statusClass = status === "active" ? "cls-status-active" : "cls-status-retired";
      const active = status === "active" && def !== null;
      let hints = "";
      if (pendingRev.length) {
        hints += pendingRev.map(p => {
          const pid = asPos(p.id);
          return `<span class="cls-revision-hint">当前 v${esc(head ?? "?")} 使用中 · 修订待审核${pid !== null ? "（提案 #" + esc(pid) + "）" : ""}，批准前仍按当前版本。</span>`;
        }).join("");
      }
      if (retirePending.length) {
        hints += retirePending.map(p => {
          const pid = asPos(p.id);
          return `<span class="cls-revision-hint cls-revision-retire">当前仍为 v${esc(head ?? "?")} · 停用提案${pid !== null ? " #" + esc(pid) + " " : ""}待审核，尚未停用。</span>`;
        }).join("");
      }
      const actions = [];
      if (cid !== null && active) actions.push(`<button type="button" class="btn" data-cls-action="revise" data-class-id="${cid}">修订</button>`);
      if (cid !== null && status === "active") actions.push(`<button type="button" class="btn cls-btn-warn" data-cls-action="retire-open" data-class-id="${cid}">停用</button>`);
      if (cid !== null) actions.push(`<button type="button" class="btn" data-cls-action="history" data-class-id="${cid}">历史</button>`);
      const details = def ? `<details class="cls-class-details"><summary>查看边界与规则摘要</summary>${summaryHTML(def, false)}</details>` : '<p class="cls-warning">当前定义不可读取，只能查看历史版本；不能直接修订或发布。</p>';
      const paused = status === "active" && state.catalog && isObj(state.catalog.settings) && state.catalog.settings.enabled !== true;
      return `<article class="cls-class-card" data-class-card="${cid ?? ""}">
        <div class="cls-class-top">
          <div class="cls-class-title"><h3>${esc(name)}</h3>${cid !== null ? `<code class="cls-id">分类 #${cid}</code>` : ""}</div>
          <span class="cls-badge ${statusClass}">${esc(statusLabel(status))}</span>
        </div>
        <p class="cls-purpose">${esc(purpose)}</p>
        <div class="cls-class-meta">
          <span>当前版本：<b>v${esc(head ?? "—")}</b></span>
          <span>最近更新：<time>${esc(fmtTime(updated))}</time></span>
        </div>
        ${paused ? '<p class="cls-hint cls-paused">本群分类辅助已暂停：分类仍可修订或停用，但后续回复暂不使用。</p>' : ""}
        ${status === "retired" ? '<p class="cls-hint">已停用：后续回复不再使用这个分类；原知识和历史版本均保留。打开“历史”可选择“恢复此版本”。</p>' : ""}
        ${hints}
        ${details}
        <div class="cls-card-actions">${actions.join("")}</div>
      </article>`;
    }).join("") + "</div>";
  }

  function draftKindLabel(kind) {
    return kind === "publish" ? "发布草案" : kind === "retire" ? "停用建议" : kind === "restore" ? "恢复建议" : "未知草案";
  }
  function renderDrafts() {
    const host = byId("cls-drafts");
    const countEl = byId("cls-draft-count");
    if (!host) return;
    if (countEl) countEl.textContent = "";
    if (!state.schemaReady) { host.replaceChildren(); return; }
    const drafts = catalogDrafts();
    if (countEl) countEl.textContent = drafts.length ? `共 ${drafts.length} 份` : "";
    if (!drafts.length) {
      host.innerHTML = '<p class="cls-empty">当前范围内没有管家的分类草案。草案只保存在工作区，不会被当作正式规则。</p>';
      return;
    }
    host.innerHTML = '<div class="cls-draft-list">' + drafts.map((draft, index) => {
      const kind = typeof draft.kind === "string" ? draft.kind : "";
      const targetId = asPos(draft.target_class_id);
      const cls = targetId !== null ? findClass(targetId) : null;
      const def = isObj(draft.definition) ? draft.definition : null;
      const name = (def && typeof def.name === "string" && def.name) || classDisplayName(cls, targetId !== null ? "分类 #" + targetId : "未命名草案");
      const base = asNonNeg(draft.base_version);
      const restoreFrom = asPos(draft.restore_from_version);
      const rationale = typeof draft.rationale === "string" && draft.rationale ? draft.rationale : "未填写理由";
      const kindClass = kind === "publish" ? "cls-badge-draft" : kind === "retire" ? "cls-badge-warn" : "cls-badge-restore";
      const hasDef = def !== null;
      let actionButtons = "";
      if (kind === "publish") {
        actionButtons = `<button type="button" class="btn btn-primary" data-cls-action="draft-preview" data-draft-index="${index}" ${hasDef ? "" : "disabled"}>载入/预览</button>
          <button type="button" class="btn" data-cls-action="draft-load" data-draft-index="${index}" ${hasDef ? "" : "disabled"}>仅载入表单</button>`;
      } else if (kind === "retire" || kind === "restore") {
        actionButtons = `<button type="button" class="btn btn-primary" data-cls-action="draft-preview" data-draft-index="${index}">载入/预览</button>`;
      }
      const purpose = def && typeof def.definition === "string" && def.definition ? def.definition : "草案没有可展示的用途说明。";
      let meta = "";
      if (kind === "restore" && restoreFrom !== null) meta = `从历史 v${restoreFrom} 恢复到分类 #${targetId ?? "?"} · 提案基线 v${base ?? "?"}`;
      else if (targetId !== null) meta = `修订分类 #${targetId} · 草案基于 v${base ?? "?"}`;
      else meta = `新分类 · 草案基于 v0`;
      return `<article class="cls-draft-card">
        <div class="cls-draft-head">
          <span class="cls-badge ${kindClass}">${esc(draftKindLabel(kind))}</span>
          <b>${esc(name)}</b>
          <time class="cls-draft-time">${esc(fmtTime(draft.created_at))}</time>
        </div>
        <p class="cls-draft-meta">${esc(meta)}</p>
        <p class="cls-purpose">${esc(purpose)}</p>
        <p class="cls-hint"><b>草案理由：</b>${esc(rationale)}</p>
        ${kind === "publish" && !hasDef ? '<p class="cls-warning">草案定义不可读取，不能载入或预览。</p>' : ""}
        ${kind === "restore" && restoreFrom === null ? '<p class="cls-warning">草案缺少恢复来源版本，暂不能预览。</p>' : ""}
        ${kind && kind !== "publish" && kind !== "retire" && kind !== "restore" ? '<p class="cls-warning">此草案类型暂不支持在页面处理。</p>' : ""}
        <div class="cls-card-actions">${actionButtons}</div>
      </article>`;
    }).join("") + "</div>";
  }

  function renderCatalogSections() {
    renderScopeCard();
    renderPending();
    renderClasses();
    renderDrafts();
    const ready = state.schemaReady;
    const pendingCard = byId("cls-pending-card");
    const formCard = byId("cls-form-card");
    const draftsCard = byId("cls-drafts-card");
    const historyCard = byId("cls-history-card");
    if (pendingCard) pendingCard.hidden = !ready;
    if (formCard) formCard.hidden = !ready;
    if (draftsCard) draftsCard.hidden = !ready;
    if (historyCard) historyCard.hidden = !ready || !state.history;
  }
  function hidePreviewCard() {
    const el = byId("cls-preview-card");
    if (!el) return;
    el.hidden = true;
    el.innerHTML = "";
    el.setAttribute("aria-busy", "false");
  }
  function setPreviewCardBusy(busy) {
    const el = byId("cls-preview-card");
    if (el) el.setAttribute("aria-busy", String(!!busy));
  }
  function renderPreviewLoading(title, text) {
    const card = byId("cls-preview-card");
    if (!card) return;
    card.hidden = false;
    card.setAttribute("aria-busy", "true");
    card.innerHTML = `<h2 id="cls-preview-title">${esc(title)}</h2><p class="cls-loading cls-preview-loading" role="status" aria-live="polite">${esc(text || "正在计算规则与当前影响…")}</p>`;
    reveal(card);
  }
  function renderPreviewFailure(title, message, kind) {
    state.failedPreview = { kind: kind || state.previewKind || "publish" };
    state.preview = null;
    state.previewKind = null;
    state.previewBusy = false;
    const card = byId("cls-preview-card");
    if (!card) return;
    card.hidden = false;
    card.setAttribute("aria-busy", "false");
    card.innerHTML = `
      <h2 id="cls-preview-title">${esc(title)}</h2>
      <div class="callout callout-error" role="alert" aria-live="assertive">${esc(message)}</div>
      <p class="cls-hint">已保留你填写的内容，尚未提交。请核对当前分类版本与影响后重新预览。</p>
      <div class="cls-preview-actions"><button type="button" class="btn btn-primary" data-cls-action="repreview">重新预览</button></div>`;
    reveal(card);
  }

  function changeLabel(field) { return FIELD_LABELS[field] || field || "未命名字段"; }
  function fieldValueText(field, value) {
    if (value === undefined || value === null) return "未设置";
    if (field === "connections") return list(value).map(classificationExtras.connectionText).join("\n") || "无联系";
    if (field === "semantic") return classificationExtras.counts(list(value.decisions));
    if (field === "positive_examples" || field === "negative_examples") {
      if (!Array.isArray(value)) return typeof value === "string" ? value : JSON.stringify(value, null, 2);
      if (!value.length) return "（空）";
      return value.map(exampleText).join("\n");
    }
    if (Array.isArray(value)) {
      if (!value.length) return "（空）";
      return value.map(item => typeof item === "string" ? item : JSON.stringify(item)).join("、");
    }
    if (typeof value === "object") return JSON.stringify(value, null, 2);
    const text = String(value);
    return text ? text : "（空）";
  }
  function exampleText(item) {
    if (typeof item === "string") return item;
    if (isObj(item)) {
      if (item.kind === "object_ref") return `对象引用 #${item.object_id ?? "?"} · v${item.version ?? "?"}`;
      if (typeof item.text === "string") return item.text;
      if (typeof item.question === "string") return item.question;
    }
    return JSON.stringify(item);
  }
  function changesHTML(data) {
    const changes = list(data.changes).filter(isObj);
    if (!changes.length) return '<p class="cls-empty-inline">与当前版本相比，没有规则字段差异。</p>';
    return '<div class="cls-diff-list">' + changes.map(change => {
      const field = typeof change.field === "string" ? change.field : "";
      return `<div class="cls-diff">
        <div class="cls-diff-head"><b>${esc(changeLabel(field))}</b></div>
        <div class="cls-diff-cols">
          <div><span class="cls-diff-tag">原值</span><pre>${esc(fieldValueText(field, change.from))}</pre></div>
          <div><span class="cls-diff-tag cls-diff-new">新值</span><pre>${esc(fieldValueText(field, change.to))}</pre></div>
        </div>
      </div>`;
    }).join("") + "</div>";
  }
  function stateChangeText(kind, data) {
    const sc = isObj(data.status_change) ? data.status_change : null;
    if (kind === "retire") {
      const from = sc ? statusLabel(sc.from) : "用于回答";
      const to = sc ? statusLabel(sc.to) : "已停用";
      return `<p class="cls-status-change"><b>状态变化：</b>${esc(from)} → ${esc(to)}。停用不会删除知识、原文、历史版本或审核记录。</p>`;
    }
    if (kind === "restore") {
      const from = sc ? statusLabel(sc.from) : "当前状态";
      const to = sc ? statusLabel(sc.to) : "用于回答";
      const src = asPos(data.restore_from_version);
      return `<p class="cls-status-change"><b>恢复预览：</b>${esc(from)} → ${esc(to)}${src !== null ? "，恢复到历史 v" + src : ""}。恢复会作为一次新的发布提案，旧版本与原文不会被覆盖。</p>`;
    }
    return "";
  }
  function kindCountRows(byKind) {
    const counts = isObj(byKind) ? byKind : {};
    const seen = new Set();
    const rows = [];
    for (const kind of runtimeKindValues()) {
      const n = asNonNeg(counts[kind]) ?? 0;
      rows.push([kind, n]);
      seen.add(kind);
    }
    for (const key of Object.keys(counts)) {
      if (seen.has(key)) continue;
      const n = asNonNeg(counts[key]);
      if (n !== null) rows.push([key, n]);
    }
    return rows;
  }
  function samplesHTML(impact) {
    const samples = list(impact.sample).filter(isObj);
    const total = asNonNeg(impact.total);
    if (!samples.length) return '<p class="cls-empty-inline">当前没有命中样本。</p>';
    const groups = new Map();
    for (const sample of samples) {
      const kind = typeof sample.kind === "string" && sample.kind ? sample.kind : "unknown";
      if (!groups.has(kind)) groups.set(kind, []);
      groups.get(kind).push(sample);
    }
    const order = runtimeKindValues().slice();
    for (const key of groups.keys()) if (!order.includes(key)) order.push(key);
    const reasonText = reason => reason === "manual_ref" ? "手选引用" : reason === "rule_match" ? "规则匹配" : (reason ? String(reason) : "");
    let html = '<div class="cls-samples">';
    for (const kind of order) {
      const items = groups.get(kind);
      if (!items) continue;
      html += `<section class="cls-sample-group" aria-label="${esc(kindLabel(kind))} 命中样本">
        <h4>${esc(kindLabel(kind))} <small>样本 ${items.length} 条</small></h4>
        <ul class="cls-sample-list">` + items.map(item => `
          <li>
            <span class="cls-sample-title">${esc(typeof item.title === "string" && item.title ? item.title : "（无标题）")}</span>
            <small>对象 #${esc(asPos(item.object_id) ?? "—")} · v${esc(asNonNeg(item.version) ?? "—")}${typeof item.reason === "string" && item.reason ? " · " + esc(reasonText(item.reason)) : ""}</small>
          </li>`).join("") + "</ul></section>";
    }
    html += "</div>";
    if (samples.length < (total ?? samples.length) || impact.truncated === true) {
      html += `<p class="cls-hint">这里只列出服务端返回的 ${samples.length} 条样本${total !== null ? "（当前共 " + total + " 项影响）" : ""}，不等同于全部成员；规则会持续作用于后续已批准知识。</p>`;
    }
    return html;
  }
  function flagsHTML(impact) {
    const stale = list(impact.stale_refs).filter(isObj);
    const unsupported = list(impact.unsupported_matches).filter(isObj);
    const staleLabel = reason => reason === "version_changed" ? "对象版本已变化，需要重新核对" : reason === "missing_or_not_visible" ? "对象不存在或当前不可见，需要重新核对" : (reason ? String(reason) + "，需要重新核对" : "需要重新核对");
    const unsupportedLabel = reason => reason === "unsupported_runtime_kind"
      ? "静态预览不纳入自动匹配；精确手选仍须明确时窗、同群来源与身份核验原话，不能借画像代替"
      : reason === "unsupported_runtime_kind_ref"
        ? "静态预览不纳入该精确手选引用；运行时仍须明确时窗、同群来源与身份核验原话，不能借画像代替"
        : (reason ? String(reason) : "静态预览不纳入");
    let html = `<div class="cls-impact-flags">
      <p><b>失效手选引用（stale_refs）：</b><span class="cls-num ${stale.length ? "cls-num-warn" : ""}">${stale.length}</span> 个</p>
      <p><b>静态预览未纳入的命中（unsupported）：</b><span class="cls-num ${unsupported.length ? "cls-num-warn" : ""}">${unsupported.length}</span> 个</p>
    </div>`;
    if (stale.length) {
      html += `<details class="cls-flag-details" open><summary>查看失效手选引用（${stale.length}）</summary><ul>` + stale.map(item => `
        <li>对象 #${esc(asPos(item.object_id) ?? "—")} · 预期 v${esc(asPos(item.version) ?? "—")}${asPos(item.current_version) !== null ? " · 当前 v" + esc(item.current_version) : ""} · ${esc(staleLabel(item.reason))}</li>`).join("") + "</ul></details>";
    }
    if (unsupported.length) {
      html += `<details class="cls-flag-details" open><summary>查看静态预览未纳入的命中（${unsupported.length}）</summary><ul>` + unsupported.map(item => `
        <li>${esc(typeof item.title === "string" && item.title ? item.title : "（无标题）")} · 对象 #${esc(asPos(item.object_id) ?? "—")} · v${esc(asNonNeg(item.version) ?? "—")} · ${esc(kindLabel(item.kind))} · ${esc(unsupportedLabel(item.reason))}</li>`).join("") + "</ul><p class=\"cls-hint\">这些记录不进入静态规则自动匹配或静态预览计数；成员动态与话题仅可精确手选，运行时仍须明确时窗、同群来源与身份核验原话，不能借成员画像代替原话证据，也不绕过权限或父项可见性核验。</p></details>";
    }
    return html;
  }
  function bulletListHTML(items, cls) {
    const strings = list(items).map(item => typeof item === "string" ? item : String(item ?? "")).filter(Boolean);
    if (!strings.length) return "";
    return `<ul class="${cls}">` + strings.map(text => `<li>${esc(text)}</li>`).join("") + "</ul>";
  }
  function previewDetailsHTML(data, kind) {
    const impact = isObj(data.impact) ? data.impact : {};
    const def = isObj(data.definition) ? data.definition : {};
    const total = asNonNeg(impact.total) ?? 0;
    const added = asNonNeg(impact.added);
    const removed = asNonNeg(impact.removed);
    const unverified = list(data.unverified).filter(item => item !== null && item !== undefined && String(item));
    const warnings = list(data.warnings).filter(item => item !== null && item !== undefined && String(item));
    const kindRows = kindCountRows(impact.by_kind).map(row => `<span class="cls-count-chip">${esc(kindLabel(row[0]))} <b>${esc(row[1])}</b></span>`).join("");
    const unvHTML = bulletListHTML(unverified, "cls-warning-list");
    const warnHTML = bulletListHTML(warnings, "cls-warning-list");
    return `
      <section class="cls-preview-section" aria-label="用途与范围">
        <h3>用途与范围</h3>
        <p class="cls-preview-purpose">${esc(typeof def.definition === "string" && def.definition ? def.definition : "未填写用途说明")}</p>
        ${summaryHTML(def, true)}
        ${classificationExtras.review(data)}
        <p class="cls-hint">${def.semantic
          ? "仅纳入已核对的知识版本。新知识或内容改版后，请交给知识管家重新核对。"
          : "分类规则帮助检索候选证据。符合规则的新增知识也可能被选中。"}</p>
      </section>
      <section class="cls-preview-section" aria-label="规则差异">
        <h3>规则差异（与当前版本对比）</h3>
        ${stateChangeText(kind, data)}
        ${changesHTML(data)}
      </section>
      <section class="cls-preview-section" aria-label="当前影响">
        <h3>当前影响</h3>
        <div class="cls-metrics">
          <div class="cls-metric"><small>当前影响总数</small><b>${esc(total)}</b></div>
          ${added !== null ? `<div class="cls-metric"><small>新增（相对当前版本）</small><b>${esc(added)}</b></div>` : ""}
          ${removed !== null ? `<div class="cls-metric"><small>移出（相对当前版本）</small><b>${esc(removed)}</b></div>` : ""}
        </div>
        <div class="cls-kind-counts" aria-label="按记录类型统计">${kindRows}</div>
        <h4 class="cls-subhead">按记录类型的代表样本</h4>
        ${samplesHTML(impact)}
        ${flagsHTML(impact)}
        ${impact.truncated === true ? '<p class="cls-warning">候选读取达到上限，当前影响可能不完整；请缩小规则范围或分次核对。</p>' : ""}
      </section>
      <section class="cls-preview-section" aria-label="未验证项">
        <h3>未验证项（unverified）</h3>
        ${unvHTML || '<p class="cls-hint">服务端未列出额外未验证项；结构预览不等同于回答质量已通过。</p>'}
      </section>
      <section class="cls-preview-section" aria-label="注意事项">
        <h3>注意事项（warnings）</h3>
        ${warnHTML || '<p class="cls-hint">服务端未返回额外警告。</p>'}
      </section>`;
  }

  function ensureDetails(fieldId) {
    if (fieldId === "cls-f-json") {
      const details = byId("cls-advanced");
      if (details) details.open = true;
    }
  }
  function showEditorInputError(err) {
    showFormError(err.message || String(err));
    ensureDetails(err.fieldId || "");
    const field = err.fieldId ? byId(err.fieldId) : null;
    if (field && !field.disabled) focusEl(field);
  }
  function formFailure(message, fieldId) {
    const err = new Error(message);
    err.formError = true;
    err.fieldId = fieldId || "";
    return err;
  }
  function splitLoose(text) {
    return String(text ?? "").split(/[\n,，]+/).map(value => value.trim()).filter(Boolean);
  }
  function linesOf(text) {
    return String(text ?? "").split(/\r?\n/).map(value => value.trim()).filter(Boolean);
  }
  function parseRefsText(text) {
    const lines = String(text ?? "").split(/\r?\n/);
    const refs = [];
    const seen = new Set();
    for (let index = 0; index < lines.length; index++) {
      const line = lines[index].trim();
      if (!line) continue;
      const match = line.match(/^([1-9]\d*)\s*[:：]\s*([1-9]\d*)$/);
      if (!match) throw formFailure(`手选引用第 ${index + 1} 行格式应为 object_id:version（正整数，例如 42:3）。已保留全部输入。`, "cls-f-refs");
      const objectId = Number(match[1]);
      const version = Number(match[2]);
      if (!Number.isSafeInteger(objectId) || !Number.isSafeInteger(version)) throw formFailure("手选引用的 object_id 或 version 超出可表示范围。已保留全部输入。", "cls-f-refs");
      const key = objectId + ":" + version;
      if (seen.has(key)) continue;
      if (refs.length >= 500) throw formFailure("手选引用最多 500 项，已保留全部输入。", "cls-f-refs");
      seen.add(key);
      refs.push({ object_id: objectId, version });
    }
    return refs;
  }
  function parseIdsText(text) {
    const parts = String(text ?? "").split(/[\s,，]+/).filter(Boolean);
    const out = [];
    const seen = new Set();
    for (const part of parts) {
      if (!/^[1-9]\d*$/.test(part)) {
        const shown = part.length > 30 ? part.slice(0, 30) + "…" : part;
        throw formFailure(`排除知识编号“${shown}”不是正整数；请用逗号或换行分隔，例如 12, 34。已保留全部输入。`, "cls-f-exclude-ids");
      }
      const value = Number(part);
      if (!Number.isSafeInteger(value)) throw formFailure("排除知识编号超出可表示范围。已保留全部输入。", "cls-f-exclude-ids");
      if (seen.has(value)) continue;
      if (out.length >= 500) throw formFailure("排除知识编号最多 500 个，已保留全部输入。", "cls-f-exclude-ids");
      seen.add(value);
      out.push(value);
    }
    return out;
  }
  function questionExamples(fieldLabel, raw, fieldId) {
    const lines = linesOf(raw);
    if (lines.length > 12) throw formFailure(fieldLabel + "最多 12 条，每行一个问句。已保留全部输入。", fieldId);
    for (let index = 0; index < lines.length; index++) {
      if (lines[index].length > 500) throw formFailure(`${fieldLabel}第 ${index + 1} 行超过 500 字。已保留全部输入。`, fieldId);
    }
    return lines.map(text => ({ kind: "question", text }));
  }
  function inputValue(id) {
    const el = byId(id);
    return el && typeof el.value === "string" ? el.value : "";
  }
  // ── 普通引用选择：复用 /api/records/catalog 返回的同范围 reference_options ──
  function refKindLabel(kind) {
    const key = String(kind || "");
    return REF_KIND_FALLBACK[key] || kindLabel(key);
  }
  function referenceOptions() {
    const raw = state.refs && Array.isArray(state.refs.options) ? state.refs.options : [];
    return raw.filter(item => isObj(item) && asPos(item.id) !== null && asPos(item.version) !== null);
  }
  function referenceKindText(opt) {
    const server = opt && typeof opt.kind_label === "string" ? opt.kind_label.trim() : "";
    return server || refKindLabel(opt && opt.kind);
  }
  function referenceOptionById(id) {
    const wanted = asPos(id);
    if (wanted === null) return null;
    for (const opt of referenceOptions()) if (asPos(opt.id) === wanted) return opt;
    return null;
  }
  function referenceOptionName(opt) {
    const label = typeof opt.label === "string" && opt.label.trim() ? opt.label.trim() : "（无标题）";
    return referenceKindText(opt) + " " + label;
  }
  function referenceOptionDisplay(opt) {
    const label = typeof opt.label === "string" && opt.label.trim() ? opt.label.trim() : "（无标题）";
    return referenceKindText(opt) + " · " + label + "（v" + (asPos(opt.version) ?? "?") + "）";
  }
  function rawRefLines(text) {
    return String(text ?? "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  }
  function parseRefLine(line) {
    const match = String(line || "").trim().match(/^([1-9]\d*)\s*[:：]\s*([1-9]\d*)$/);
    if (!match) return null;
    const objectId = Number(match[1]);
    const version = Number(match[2]);
    if (!Number.isSafeInteger(objectId) || !Number.isSafeInteger(version)) return null;
    return { object_id: objectId, version };
  }
  function rawExcludeTokens(text) {
    return String(text ?? "").split(/[\s,，]+/).filter(Boolean);
  }
  function referenceListKey(key) { return key === "exclude" ? "exclude" : "include"; }
  function referenceRawId(key) { return key === "exclude" ? "cls-f-exclude-ids" : "cls-f-refs"; }
  function jsonOverrideActive() { return inputValue("cls-f-json").trim() !== ""; }
  function jsonOverrideModel() {
    const text = inputValue("cls-f-json").trim();
    if (!text) return { active: false, valid: true, raw: null, error: "" };
    let parsed;
    try { parsed = JSON.parse(text); }
    catch (err) { return { active: true, valid: false, raw: null, error: "高级 JSON 当前无法解析，请先修正或清空后再按名称修改引用。" }; }
    if (!isObj(parsed)) return { active: true, valid: false, raw: null, error: "高级 JSON 必须是完整的分类定义对象，不能是数组、字符串、数字或 null。" };
    return { active: true, valid: true, raw: parsed, error: "" };
  }
  function setReferenceNote(key, text, warn) {
    const el = byId("cls-ref-" + referenceListKey(key) + "-note");
    if (!el) return;
    el.textContent = String(text || "");
    el.classList.toggle("cls-ref-note-warn", !!warn);
  }
  function clearReferenceNotes() {
    setReferenceNote("include", "", false);
    setReferenceNote("exclude", "", false);
  }
  async function loadReferenceOptions() {
    if (!state.open || !state.schemaReady || !state.group) return;
    const owner = state;
    const at = state.ticket;
    const refs = state.refs;
    const seq = ++refs.seq;
    const account = asPos(state.group.account);
    const room = asPos(state.group.room);
    if (account === null || room === null) return;
    refs.options = [];
    refs.status = "loading";
    refs.error = "";
    renderReferencePickers();
    let data;
    try {
      data = await AdminUI.api("/api/records/catalog", { method: "POST", json: { account, room } });
    } catch (err) {
      if (state !== owner || !state.open || state.ticket !== at || state.refs !== refs || refs.seq !== seq) return;
      if (denyScope(err)) return;
      refs.options = [];
      refs.status = "error";
      refs.error = apiError(err);
      renderReferencePickers();
      return;
    }
    if (state !== owner || !state.open || state.ticket !== at || state.refs !== refs || refs.seq !== seq) return;
    if (!isObj(data) || !Array.isArray(data.reference_options)) {
      refs.options = [];
      refs.status = "error";
      refs.error = "对象目录响应格式无效，已忽略。";
      renderReferencePickers();
      return;
    }
    const returnedAccount = asPos(data.account_scope_id);
    const returnedRoom = asPos(data.group_scope_id);
    if (returnedAccount === null || returnedRoom === null || returnedAccount !== account || returnedRoom !== room) {
      refs.options = [];
      refs.status = "error";
      refs.error = "返回的对象目录不属于当前账号与群，已忽略。";
      renderReferencePickers();
      return;
    }
    const options = [];
    const seen = new Set();
    for (const raw of data.reference_options) {
      if (!isObj(raw)) continue;
      const id = asPos(raw.id);
      const version = asPos(raw.version);
      if (id === null || version === null || seen.has(id)) continue;
      // reference_options 已由服务端按当前账号、群及可读的 global/account 共享范围过滤；
      // 这里不再以 group_scope_id 二次筛掉合法共享对象，只保留下方统一的身份字段校验。
      if (raw.scope_id !== undefined && raw.scope_id !== null && asPos(raw.scope_id) === null) continue;
      const kind = typeof raw.kind === "string" ? raw.kind : "";
      const label = typeof raw.label === "string" && raw.label.trim() ? raw.label.trim() : "（无标题）";
      const kindLabelRaw = typeof raw.kind_label === "string" && raw.kind_label.trim() ? raw.kind_label.trim() : refKindLabel(kind);
      options.push({ id, version, kind, label, kind_label: kindLabelRaw });
      seen.add(id);
    }
    refs.status = "ready";
    refs.error = "";
    refs.options = options;
    renderReferencePickers();
    classificationExtras.decisions();
  }

  function renderReferenceCatalogStatus() {
    const el = byId("cls-ref-catalog-status");
    if (!el) return;
    const refs = state.refs || {};
    const ready = refs.status === "ready";
    let text = "";
    if (refs.status === "loading") text = "正在读取当前账号与群可选择的对象目录…";
    else if (refs.status === "error") {
      text = "读取可选对象目录失败：" + (refs.error || "请稍后重试。") + " 已保留当前填写内容；可点上方“刷新列表”重试，或用下方高级入口手填引用或编号。";
    } else if (ready) {
      const count = referenceOptions().length;
      text = count
        ? "可选对象 " + count + " 个（仅当前账号与群内可见对象）；按类型和名称选择后绑定当前版本。"
        : "当前账号与群没有可选择的对象；仍可用下方高级入口手填引用或编号，或点上方“刷新列表”重试。";
    }
    el.textContent = text;
    el.hidden = !text;
    el.classList.toggle("cls-ref-status-error", refs.status === "error");
  }
  function referenceSelectPlaceholder(key) {
    return key === "exclude" ? "请选择要排除的对象" : "请选择要纳入的对象";
  }
  function renderReferenceNameSelect(key) {
    const safe = referenceListKey(key);
    const kindSel = byId("cls-ref-" + safe + "-kind");
    const nameSel = byId("cls-ref-" + safe + "-select");
    if (!nameSel) return;
    const ready = !!(state.refs && state.refs.status === "ready");
    const kind = kindSel ? kindSel.value : "";
    const filtered = ready ? referenceOptions().filter(opt => !kind || String(opt.kind) === kind) : [];
    const previous = nameSel.value || "";
    nameSel.innerHTML = `<option value="">${esc(referenceSelectPlaceholder(safe))}</option>` + filtered.map(opt =>
      `<option value="${esc(asPos(opt.id))}">${esc(referenceOptionDisplay(opt))}</option>`).join("");
    nameSel.value = filtered.some(opt => String(asPos(opt.id)) === previous) ? previous : "";
  }
  function renderReferenceSelects() {
    const ready = !!(state.refs && state.refs.status === "ready");
    const options = ready ? referenceOptions() : [];
    const kinds = [];
    const counts = {};
    options.forEach(opt => {
      const kind = String(opt.kind || "");
      if (!Object.prototype.hasOwnProperty.call(counts, kind)) { counts[kind] = 0; kinds.push(kind); }
      counts[kind] += 1;
    });
    for (const key of ["include", "exclude"]) {
      const kindSel = byId("cls-ref-" + key + "-kind");
      const nameSel = byId("cls-ref-" + key + "-select");
      if (!kindSel || !nameSel) continue;
      const previousKind = kindSel.value || "";
      kindSel.innerHTML = `<option value="">全部类型</option>` + kinds.map(kind =>
        `<option value="${esc(kind)}">${esc(refKindLabel(kind))}（${counts[kind]}）</option>`).join("");
      kindSel.value = kinds.includes(previousKind) ? previousKind : "";
      renderReferenceNameSelect(key);
    }
  }
  function syncReferenceControls() {
    const override = jsonOverrideActive();
    const ready = !!(state.refs && state.refs.status === "ready" && referenceOptions().length);
    const locked = !state.open || !state.schemaReady || !!state.submitBusy;
    const hint = byId("cls-ref-override-hint");
    if (hint) hint.hidden = !override;
    for (const key of ["include", "exclude"]) {
      const kindSel = byId("cls-ref-" + key + "-kind");
      const nameSel = byId("cls-ref-" + key + "-select");
      const addBtn = byId("cls-ref-" + key + "-add");
      if (kindSel) kindSel.disabled = locked || !ready;
      if (nameSel) nameSel.disabled = locked || !ready;
      if (addBtn) addBtn.disabled = locked || !ready || !nameSel || !nameSel.value;
    }
    for (const btn of Array.from(root.querySelectorAll('button[data-cls-action="ref-remove"]'))) btn.disabled = locked;
  }
  function renderReferencePickers() {
    renderReferenceCatalogStatus();
    renderReferenceSelects();
    renderReferenceLists();
  }

  function shortRefValue(value) {
    let text = "";
    try { text = typeof value === "string" ? value : JSON.stringify(value); }
    catch (_) { text = String(value); }
    text = String(text === undefined ? "" : text).replace(/\s+/g, " ").trim();
    return text.length > 80 ? text.slice(0, 79) + "…" : text;
  }
  function refRemoveButton(key, index, ariaName) {
    const safe = referenceListKey(key);
    return `<button type="button" class="btn cls-ref-remove" id="cls-ref-${safe}-remove-${index}" data-cls-action="ref-remove" data-ref-key="${safe}" data-ref-index="${index}" aria-label="移除${esc(ariaName)}">移除</button>`;
  }
  function includeRowHTML(parsed, index, extraKeys, rawValue) {
    if (!parsed) {
      return `<li class="cls-ref-item cls-ref-item-unknown" data-ref-item="include" data-ref-index="${index}">` +
        `<span class="cls-ref-text">未识别的引用“${esc(shortRefValue(rawValue))}” · 保留原值</span>` +
        refRemoveButton("include", index, "未识别的引用第 " + (index + 1) + " 项") + `</li>`;
    }
    const oid = parsed.object_id, version = parsed.version;
    const ready = !!(state.refs && state.refs.status === "ready");
    const opt = ready ? referenceOptionById(oid) : null;
    let text = "", ariaName = "原引用", extra = "";
    if (opt) {
      ariaName = referenceOptionName(opt);
      text = esc(referenceKindText(opt)) + " · " + esc(opt.label) + " · 固定 v" + esc(version);
      if (asPos(opt.version) !== version) {
        extra += ` <span class="cls-ref-note" role="status">当前可见版本 v${esc(asPos(opt.version))}；保留原绑定，未自动更换版本</span>`;
      }
    } else if (ready) {
      ariaName = "原引用（当前不可见）";
      text = "原引用（当前不可见） · 固定 v" + esc(version) + " · 保留原值，未更换版本";
    } else {
      text = "原引用 · 固定 v" + esc(version);
    }
    if (extraKeys && extraKeys.length) {
      extra += ` <span class="cls-ref-note cls-ref-note-extra">保留原有附加字段：${esc(extraKeys.join("、"))}</span>`;
    }
    return `<li class="cls-ref-item" data-ref-item="include" data-ref-index="${index}">` +
      `<span class="cls-ref-text">${text}${extra}</span>` + refRemoveButton("include", index, "直接纳入对象：" + ariaName) + `</li>`;
  }
  function excludeRowHTML(id, index, rawValue) {
    if (id === null) {
      return `<li class="cls-ref-item cls-ref-item-unknown" data-ref-item="exclude" data-ref-index="${index}">` +
        `<span class="cls-ref-text">未识别的排除编号“${esc(shortRefValue(rawValue))}” · 保留原值</span>` +
        refRemoveButton("exclude", index, "未识别的排除编号第 " + (index + 1) + " 项") + `</li>`;
    }
    const ready = !!(state.refs && state.refs.status === "ready");
    const opt = ready ? referenceOptionById(id) : null;
    let text = "", ariaName = "原排除项";
    if (opt) {
      ariaName = referenceOptionName(opt);
      text = esc(referenceKindText(opt)) + " · " + esc(opt.label);
    } else if (ready) {
      ariaName = "原排除项（当前不可见）";
      text = "原排除项（当前不可见） · 已保留原值";
    } else {
      text = "原排除项 · 已保留原值";
    }
    return `<li class="cls-ref-item" data-ref-item="exclude" data-ref-index="${index}">` +
      `<span class="cls-ref-text">${text}</span>` + refRemoveButton("exclude", index, "直接排除对象：" + ariaName) + `</li>`;
  }

  function referenceEmptyText(key) {
    return key === "exclude"
      ? "还没有直接排除的对象；请按类型和名称选择后添加。"
      : "还没有直接纳入的固定对象；请按类型和名称选择后添加。";
  }
  function referenceListHTML(key) {
    const safe = referenceListKey(key);
    const model = jsonOverrideModel();
    if (model.active) {
      if (!model.valid) return `<li class="cls-ref-empty">${esc(model.error)}</li>`;
      const match = isObj(model.raw.match) ? model.raw.match : null;
      const field = safe === "include" ? "include_refs" : "exclude_ids";
      const rawValue = match ? match[field] : undefined;
      if (rawValue !== undefined && rawValue !== null && !Array.isArray(rawValue)) {
        return `<li class="cls-ref-empty">高级 JSON 中的 match.${field} 不是数组，已保留原值；请先在 JSON 中修正后再修改清单。</li>`;
      }
      const items = Array.isArray(rawValue) ? rawValue : [];
      if (!items.length) return `<li class="cls-ref-empty">${esc(referenceEmptyText(safe))}</li>`;
      return items.map((item, index) => {
        if (safe === "include") {
          const parsed = isObj(item) && asPos(item.object_id) !== null && asPos(item.version) !== null
            ? { object_id: asPos(item.object_id), version: asPos(item.version) } : null;
          const extraKeys = parsed ? Object.keys(item).filter(name => name !== "object_id" && name !== "version") : [];
          return includeRowHTML(parsed, index, extraKeys, item);
        }
        return excludeRowHTML(asPos(item), index, item);
      }).join("");
    }
    if (safe === "include") {
      const lines = rawRefLines(inputValue("cls-f-refs"));
      if (!lines.length) return `<li class="cls-ref-empty">${esc(referenceEmptyText(safe))}</li>`;
      return lines.map((line, index) => includeRowHTML(parseRefLine(line), index, [], line)).join("");
    }
    const tokens = rawExcludeTokens(inputValue("cls-f-exclude-ids"));
    if (!tokens.length) return `<li class="cls-ref-empty">${esc(referenceEmptyText(safe))}</li>`;
    return tokens.map((token, index) => {
      let id = null;
      if (/^[1-9]\d*$/.test(token)) { const n = Number(token); if (Number.isSafeInteger(n)) id = n; }
      return excludeRowHTML(id, index, token);
    }).join("");
  }
  function renderReferenceLists() {
    for (const key of ["include", "exclude"]) {
      const host = byId("cls-ref-" + key + "-list");
      if (host) host.innerHTML = referenceListHTML(key);
    }
    syncReferenceControls();
  }
  function refreshReferenceLists() { renderReferenceLists(); }

  function syncReferenceTextareasFromOverride(raw) {
    const match = isObj(raw.match) ? raw.match : {};
    const dummy = { advanced: false };
    if (Array.isArray(match.include_refs)) setFieldValue("cls-f-refs", refsToField(match.include_refs, dummy));
    if (Array.isArray(match.exclude_ids)) setFieldValue("cls-f-exclude-ids", idsToField(match.exclude_ids, dummy));
  }
  function appendOverrideReference(safe, id, version, opt) {
    const model = jsonOverrideModel();
    if (!model.valid) return { changed: false, text: model.error };
    const raw = model.raw;
    if (raw.match === undefined || raw.match === null) raw.match = {};
    if (!isObj(raw.match)) return { changed: false, text: "高级 JSON 中的 match 不是对象，无法修改引用；已保留原输入。" };
    const match = raw.match;
    const field = safe === "include" ? "include_refs" : "exclude_ids";
    let arr = match[field];
    if (arr === undefined || arr === null) { arr = []; match[field] = arr; }
    if (!Array.isArray(arr)) return { changed: false, text: "高级 JSON 中的 match." + field + " 不是数组，无法修改引用；已保留原输入。" };
    if (safe === "include") {
      let existing = null;
      for (const item of arr) { if (isObj(item) && asPos(item.object_id) === id) { existing = item; break; } }
      if (existing) {
        return { changed: false, text: existing.version === version
          ? "“" + referenceOptionName(opt) + "”已在直接纳入清单中（固定 v" + version + "），未重复添加。"
          : "“" + referenceOptionName(opt) + "”已按固定 v" + existing.version + " 纳入；未自动更换为当前 v" + version + "，如需变更请先移除原引用再重新添加。" };
      }
      if (arr.length >= REF_LIMIT) return { changed: false, text: "手选引用最多 500 项，未添加新的对象。已保留全部输入。" };
      arr.push({ object_id: id, version });
    } else {
      if (arr.some(item => asPos(item) === id)) return { changed: false, text: "“" + referenceOptionName(opt) + "”已在直接排除清单中，未重复添加。" };
      if (arr.length >= REF_LIMIT) return { changed: false, text: "排除知识编号最多 500 个，未添加新的对象。已保留全部输入。" };
      arr.push(id);
    }
    setFieldValue("cls-f-json", JSON.stringify(raw, null, 2));
    syncReferenceTextareasFromOverride(raw);
    return { changed: true, text: "" };
  }
  function addReference(key) {
    const safe = referenceListKey(key);
    if (!state.open || !state.schemaReady || state.submitBusy) return;
    if (!state.refs || state.refs.status !== "ready") {
      setReferenceNote(safe, "对象目录尚未就绪；请稍候，或用下方高级入口手填引用或编号。", true);
      return;
    }
    const nameSel = byId("cls-ref-" + safe + "-select");
    const opt = nameSel && nameSel.value ? referenceOptionById(nameSel.value) : null;
    if (!opt) {
      setReferenceNote(safe, "请先按类型和名称选择要" + (safe === "exclude" ? "排除" : "纳入") + "的对象。", true);
      return;
    }
    const id = asPos(opt.id), version = asPos(opt.version);
    if (id === null || version === null) {
      setReferenceNote(safe, "这个对象缺少有效编号或版本，暂时不能添加；请刷新对象目录后重试。", true);
      return;
    }
    if (jsonOverrideActive()) {
      const result = appendOverrideReference(safe, id, version, opt);
      if (!result.changed) { setReferenceNote(safe, result.text, true); ensureDetails("cls-f-json"); return; }
    } else if (safe === "include") {
      const lines = rawRefLines(inputValue("cls-f-refs"));
      let existing = null;
      for (const line of lines) { const parsed = parseRefLine(line); if (parsed && parsed.object_id === id) { existing = parsed; break; } }
      if (existing) {
        setReferenceNote(safe, existing.version === version
          ? "“" + referenceOptionName(opt) + "”已在直接纳入清单中（固定 v" + version + "），未重复添加。"
          : "“" + referenceOptionName(opt) + "”已按固定 v" + existing.version + " 纳入；未自动更换为当前 v" + version + "，如需变更请先移除原引用再重新添加。", false);
        return;
      }
      if (lines.length >= REF_LIMIT) { showFormError("手选引用最多 500 项，未添加新的对象。已保留全部输入。"); return; }
      lines.push(id + ":" + version);
      setFieldValue("cls-f-refs", lines.join("\n"));
    } else {
      const tokens = rawExcludeTokens(inputValue("cls-f-exclude-ids"));
      const exists = tokens.some(token => /^[1-9]\d*$/.test(token) && Number.isSafeInteger(Number(token)) && Number(token) === id);
      if (exists) { setReferenceNote(safe, "“" + referenceOptionName(opt) + "”已在直接排除清单中，未重复添加。", false); return; }
      if (tokens.length >= REF_LIMIT) { showFormError("排除知识编号最多 500 个，未添加新的对象。已保留全部输入。"); return; }
      tokens.push(String(id));
      setFieldValue("cls-f-exclude-ids", tokens.join(", "));
    }
    if (nameSel) nameSel.value = "";
    setReferenceNote(safe, (safe === "exclude" ? "已添加直接排除：" : "已添加直接纳入：") + referenceOptionName(opt)
      + (safe === "include" ? " · 固定 v" + version : "") + "。", false);
    renderReferenceLists();
    handleEditorMutation();
    syncReferenceControls();
  }
  function referenceFocusAfterRemove(key, index) {
    const safe = referenceListKey(key);
    const host = byId("cls-ref-" + safe + "-list");
    const buttons = host ? Array.from(host.querySelectorAll('button[data-cls-action="ref-remove"]')) : [];
    for (const at of [index - 1, index, 0]) {
      const candidate = at >= 0 && at < buttons.length ? buttons[at] : null;
      if (candidate && !candidate.disabled) { focusEl(candidate); return; }
    }
    for (const id of ["cls-ref-" + safe + "-select", "cls-ref-" + safe + "-kind"]) {
      const control = byId(id);
      if (control && !control.disabled) { focusEl(control); return; }
    }
    const summary = byId("cls-refs-advanced-summary");
    if (summary) focusEl(summary);
  }
  function removeReference(key, index) {
    const safe = referenceListKey(key);
    const at = asInt(index);
    if (!state.open || !state.schemaReady || state.submitBusy || at === null || at < 0) return;
    if (jsonOverrideActive()) {
      const model = jsonOverrideModel();
      if (!model.valid) { setReferenceNote(safe, model.error, true); return; }
      const raw = model.raw;
      if (!isObj(raw.match)) { setReferenceNote(safe, "高级 JSON 中的 match 不是对象，无法修改引用；已保留原输入。", true); return; }
      const field = safe === "include" ? "include_refs" : "exclude_ids";
      const arr = raw.match[field];
      if (!Array.isArray(arr)) { setReferenceNote(safe, "高级 JSON 中的 match." + field + " 不是数组，无法修改引用；已保留原输入。", true); return; }
      if (at >= arr.length) return;
      arr.splice(at, 1);
      setFieldValue("cls-f-json", JSON.stringify(raw, null, 2));
      syncReferenceTextareasFromOverride(raw);
    } else if (safe === "include") {
      const lines = rawRefLines(inputValue("cls-f-refs"));
      if (at >= lines.length) return;
      lines.splice(at, 1);
      setFieldValue("cls-f-refs", lines.join("\n"));
    } else {
      const tokens = rawExcludeTokens(inputValue("cls-f-exclude-ids"));
      if (at >= tokens.length) return;
      tokens.splice(at, 1);
      setFieldValue("cls-f-exclude-ids", tokens.join(", "));
    }
    handleEditorMutation();
    clearReferenceNotes();
    renderReferencePickers();
    setReferenceNote(safe, safe === "exclude"
      ? "已移除所选的排除项；其余内容保持不变。"
      : "已移除所选的纳入对象；其余引用与固定版本保持不变。", false);
    referenceFocusAfterRemove(safe, at);
  }
  // Semantic decisions belong to the reviewed definition. Only links have editable form state.
  const classificationExtras = (() => {
    const labels = { include: "纳入", exclude: "排除", defer: "待核对" };
    const active = () => !!(state.editor.original.semantic || state.editor.original.connections || state.editor.links.length);
    const counts = rows => Object.keys(labels).map(key =>
      `${labels[key]} ${rows.filter(r => r?.verdict === key).length}`).join(" · ");
    const idOf = item => asPos(item?.class_id);
    const versionOf = item => asPos(item?.head_version);
    const available = cls => cls?.status === "active" && isObj(cls.definition) && idOf(cls) && versionOf(cls) &&
      (cls.account_scope_id == null || asPos(cls.account_scope_id) === state.group?.account) &&
      (cls.group_scope_id == null || asPos(cls.group_scope_id) === state.group?.room);
    const targets = () => catalogClasses().filter(c => available(c) && idOf(c) !== state.editor.targetClassId);
    const value = row => `${idOf(row)}:${asPos(row.version)}`;
    function current(link) {
      const cls = findClass(link.class_id);
      return available(cls) && versionOf(cls) === asPos(link.version) && !link.stale ? cls : null;
    }
    function outdated() {
      if (state.editor.mode !== "revise") return false;
      const cls = findClass(state.editor.targetClassId);
      return !!((active() || cls?.definition?.semantic || cls?.definition?.connections) &&
        (!available(cls) || versionOf(cls) !== state.editor.expectedHead));
    }
    function connectionText(row) {
      const cls = current(row);
      return `${row.predicate} → ${cls ? classDisplayName(cls) : "目标版本待复核"} v${row.version} · ${row.reason}`;
    }
    function connectionsHTML(rows, source) {
      if (!rows.length) return "";
      return `<div class="ce-list"><b>${esc(source || "本分类")} 的联系 · ${rows.length}</b>${rows.map(row => {
        const cls = current(row);
        return `<div class="ce-association"><span>${esc(row.predicate)} →</span>
          <b>${esc(cls ? row.name || classDisplayName(cls) : "目标版本待复核")}</b>
          <small>v${esc(row.version)}</small><p>${esc(row.reason)}</p></div>`;
      }).join("")}</div>`;
    }
    function decisionHTML(rows, open) {
      if (!rows.length) return "";
      const known = new Map(referenceOptions().map(opt => [opt.id, opt]));
      return `<details class="ce-decisions" ${open ? "open" : ""}>
        <summary>逐条判断 <span>${esc(counts(rows))}</span></summary>
        <ul tabindex="0" aria-label="分类判断清单">${rows.map(row => {
          const obj = known.get(row.object_id);
          const changed = row.stale === true || (row.stale === undefined && obj && obj.version !== row.version);
          const title = changed ? "原版本待复核" : row.title || obj?.label || "知识";
          const verdict = Object.prototype.hasOwnProperty.call(labels, row.verdict) ? row.verdict : "defer";
          return `<li><span class="ce-verdict ce-${verdict}">${labels[verdict]}</span><div>
            <b>${esc(title)}</b> <small>#${esc(row.object_id)} · v${esc(row.version)}</small>
            <p>${esc(row.reason)}</p>
            ${row.quote && !changed ? `<blockquote>${esc(row.quote)}</blockquote>` : ""}</div></li>`;
        }).join("")}</ul></details>`;
    }
    const summary = def => decisionHTML(list(def.semantic?.decisions), false) + connectionsHTML(list(def.connections), def.name);
    function review(data) {
      const rows = data.semantic_review;
      if (!rows) return summary(data.definition || {});
      return decisionHTML(list(rows.decisions), true) + connectionsHTML(list(rows.connections), data.definition?.name);
    }
    function decisions() {
      const host = byId("cls-decisions");
      if (!host) return;
      const raw = state.editor.original.semantic;
      host.hidden = !raw;
      const expanded = host.querySelector("details")?.open ?? true;
      host.innerHTML = raw ? decisionHTML(list(raw.decisions), expanded) +
        '<p class="cls-hint">改名和编辑说明会保留这些判断。调整归属请到知识管家重新核对。</p>' : "";
    }
    function linkRow(row, index, choices) {
      const options = choices.filter(cls => !state.editor.links.some((other, i) => i !== index && idOf(other) === idOf(cls)));
      const stale = idOf(row) && !current(row);
      const prefix = `cls-link-${index}`;
      return `<div class="ce-row" data-link-index="${index}">
        <label>关联到<select data-link-field="target" name="target" id="${prefix}-target">
          <option value="">选择同群正式分类</option>
          ${stale ? `<option value="${value(row)}" selected>原目标 · v${esc(row.version)}（待复核）</option>` : ""}
          ${options.map(cls => `<option value="${idOf(cls)}:${versionOf(cls)}" ${!stale && idOf(row) === idOf(cls) ? "selected" : ""}>
            ${esc(classDisplayName(cls))} · v${versionOf(cls)}</option>`).join("")}
        </select></label>
        <label>关系名称<input type="text" name="predicate" data-link-field="predicate" id="${prefix}-predicate"
          placeholder="如 改编自" maxlength="24" value="${esc(row.predicate)}"></label>
        <button type="button" class="btn" data-cls-action="link-remove" aria-label="解除第 ${index + 1} 条联系">解除</button>
        ${stale ? '<p class="cls-warning">目标版本已失效。请选择当前版本重新核对，或解除联系。</p>' : ""}
        <label class="ce-reason">联系理由<textarea rows="2" name="reason" data-link-field="reason" id="${prefix}-reason"
          maxlength="250" placeholder="两项分类为什么有关？">${esc(row.reason)}</textarea></label>
      </div>`;
    }
    function links() {
      const host = byId("cls-links");
      if (!host) return;
      const choices = targets(), rows = state.editor.links;
      const free = rows.every(idOf) && choices.some(cls => !rows.some(link => idOf(link) === idOf(cls)));
      host.innerHTML = `<div class="ce-header"><b>分类联系${rows.length ? ` · ${rows.length}` : ""}</b>
        <button type="button" class="btn" data-cls-action="link-add"
        ${!free || rows.length >= 24 || jsonOverrideActive() ? "disabled" : ""}>＋ 添加联系</button></div>
        ${jsonOverrideActive() ? '<p class="cls-hint">当前以高级 JSON 的联系为准，清空后可用表单编辑。</p>' :
        rows.map((row, i) => linkRow(row, i, choices)).join("") ||
        `<p class="cls-hint">${free ? "可选。仅说明分类之间的联系，不会合并成员。" : "本群暂无其他生效分类可关联。"}</p>`}`;
    }
    function render() {
      const locked = !!state.editor.original.semantic;
      for (const id of ["cls-kind-entity","cls-f-domains","cls-f-categories","cls-f-any","cls-f-all","cls-f-none","cls-ref-area"]) {
        const area = byId(id)?.closest(".cls-field");
        if (area) area.hidden = locked;
      }
      byId("cls-advanced").hidden = locked && !state.editor.advancedLoaded;
      for (const key of ["positive", "negative"]) byId("cls-f-" + key).readOnly = !!state.editor.lockedExamples[key];
      decisions();
      links();
    }
    function click(button) {
      if (state.submitBusy || jsonOverrideActive()) return;
      const rows = state.editor.links;
      let index;
      if (button.dataset.clsAction === "link-add") {
        if (rows.length >= 24) return;
        index = rows.push({ class_id: null, version: null, predicate: "", reason: "" }) - 1;
      } else {
        index = Number(button.closest("[data-link-index]").dataset.linkIndex);
        rows.splice(index, 1);
      }
      handleEditorMutation();
      links();
      focusEl(byId(`cls-link-${Math.min(index, rows.length - 1)}-target`) || byId("cls-links").querySelector("button"));
    }
    function change(control) {
      if (state.submitBusy || jsonOverrideActive()) return;
      const i = Number(control.closest("[data-link-index]").dataset.linkIndex);
      const row = state.editor.links[i], key = control.dataset.linkField;
      if (key === "target") {
        const [cid, version] = control.value.split(":");
        row.class_id = asPos(cid);
        row.version = asPos(version);
        links();
        focusEl(byId(`cls-link-${i}-target`));
      } else if (key === "predicate" || key === "reason") row[key] = control.value;
      handleEditorMutation();
    }
    function validate(rows, advanced = false) {
      const seen = new Set();
      return rows.map((row, i) => {
        const fail = (msg, part) => { throw formFailure(msg, advanced ? "cls-f-json" : `cls-link-${i}-${part}`); };
        if (!isObj(row) || !idOf(row) || idOf(row) === state.editor.targetClassId || seen.has(idOf(row)))
          fail("请选择本群其他生效分类，同一个分类只需关联一次。", "target");
        seen.add(idOf(row));
        if (!current(row)) fail("目标版本已失效，请选择当前版本或解除这条联系。", "target");
        const predicate = String(row.predicate || "").trim(), reason = String(row.reason || "").trim();
        if (!predicate) fail("请写明两个分类之间的关系。", "predicate");
        if (!reason) fail("请填写这条联系的理由。", "reason");
        return { ...row, predicate, reason };
      });
    }
    function checkHead() {
      if (outdated()) throw formFailure("当前分类已变化。请从列表重新选择修订，核对新版判断与联系。", "cls-f-name");
    }
    function validateOverride(parsed) {
      checkHead();
      const original = state.editor.original;
      if (JSON.stringify(parsed.semantic) !== JSON.stringify(original.semantic) ||
          (original.connections?.length && !Array.isArray(parsed.connections)))
        throw formFailure("请保留原逐条判断和分类联系。调整归属请到知识管家核对。", "cls-f-json");
      if (Array.isArray(parsed.connections)) validate(parsed.connections, true);
      return parsed;
    }
    function assemble(def) {
      checkHead();
      const { original, links } = state.editor;
      if (original.semantic) Object.assign(def, {semantic: original.semantic, match: original.match});
      if (links.length || original.connections) def.connections = validate(links);
      for (const [key, id] of [["aliases","cls-f-aliases"],["retrieval_terms","cls-f-terms"]]) {
        if (active() && Array.isArray(original[key]) && inputValue(id) === original[key].join("\n")) def[key] = original[key];
      }
      return def;
    }
    function fillExamples(raw, flag) {
      for (const key of ["positive", "negative"]) {
        const rows = raw[key + "_examples"];
        if (active() && list(rows).some(ex => ex?.kind === "object_ref")) {
          state.editor.lockedExamples[key] = rows;
          setFieldValue("cls-f-" + key, rows.map(exampleText).join("\n"));
        } else setFieldValue("cls-f-" + key, examplesToField(rows, flag));
      }
    }
    return { active, assemble, click, change, connectionText, counts, decisions, fillExamples,
      links, outdated, render, review, summary, validateOverride };
  })();

  function assembleDefinition() {
    const jsonText = inputValue("cls-f-json").trim();
    if (jsonText) {
      let parsed;
      try { parsed = JSON.parse(jsonText); }
      catch (err) {
        throw formFailure("高级 JSON 解析失败：" + (err && err.message ? err.message : "语法错误") + "。已保留全部输入，请修改后再预览。", "cls-f-json");
      }
      if (!isObj(parsed)) throw formFailure("高级 JSON 必须是完整的分类定义对象，不能是数组、字符串、数字或 null。已保留全部输入。", "cls-f-json");
      return classificationExtras.validateOverride(parsed);
    }
    const name = inputValue("cls-f-name").trim();
    if (!name) throw formFailure("请填写分类名称（或填写高级 JSON 提供完整定义）。", "cls-f-name");
    const definition = inputValue("cls-f-definition").trim();
    if (!definition) throw formFailure("请填写分类用途（或填写高级 JSON 提供完整定义）。", "cls-f-definition");
    const positive = state.editor.lockedExamples.positive || questionExamples("用途正例问句", inputValue("cls-f-positive"), "cls-f-positive");
    const negative = state.editor.lockedExamples.negative || questionExamples("用途反例问句", inputValue("cls-f-negative"), "cls-f-negative");
    const includeRefs = parseRefsText(inputValue("cls-f-refs"));
    const excludeIds = parseIdsText(inputValue("cls-f-exclude-ids"));
    const kinds = [];
    for (const kind of KINDS) {
      const checkbox = byId("cls-kind-" + kind.value);
      if (checkbox && checkbox.checked) kinds.push(kind.value);
    }
    return classificationExtras.assemble({
      schema_version: 1,
      name,
      aliases: splitLoose(inputValue("cls-f-aliases")),
      definition,
      include_when: inputValue("cls-f-include").trim(),
      exclude_when: inputValue("cls-f-exclude").trim(),
      retrieval_terms: splitLoose(inputValue("cls-f-terms")),
      positive_examples: positive,
      negative_examples: negative,
      match: {
        kinds,
        domains: splitLoose(inputValue("cls-f-domains")),
        categories: splitLoose(inputValue("cls-f-categories")),
        any: splitLoose(inputValue("cls-f-any")),
        all: splitLoose(inputValue("cls-f-all")),
        none: splitLoose(inputValue("cls-f-none")),
        include_refs: includeRefs,
        exclude_ids: excludeIds
      }
    });
  }

  function setFieldValue(id, value) {
    const el = byId(id);
    if (el) el.value = typeof value === "string" ? value : "";
  }
  function listToField(value, flag, splitter) {
    if (value === undefined || value === null) return "";
    if (!Array.isArray(value) || value.some(item => typeof item !== "string")) { flag.advanced = true; }
    return Array.isArray(value) ? value.filter(item => typeof item === "string").join(splitter) : "";
  }
  function refsToField(value, flag) {
    if (value === undefined || value === null) return "";
    if (!Array.isArray(value)) { flag.advanced = true; return ""; }
    const lines = [];
    for (const item of value) {
      if (!isObj(item) || asPos(item.object_id) === null || asPos(item.version) === null) { flag.advanced = true; continue; }
      lines.push(asPos(item.object_id) + ":" + asPos(item.version));
    }
    return lines.join("\n");
  }
  function idsToField(value, flag) {
    if (value === undefined || value === null) return "";
    if (!Array.isArray(value)) { flag.advanced = true; return ""; }
    const out = [];
    for (const item of value) {
      if (asPos(item) === null) { flag.advanced = true; continue; }
      out.push(String(asPos(item)));
    }
    return out.join(", ");
  }
  function examplesToField(value, flag) {
    if (value === undefined || value === null) return "";
    if (!Array.isArray(value)) { flag.advanced = true; return ""; }
    const out = [];
    for (const item of value) {
      if (typeof item === "string") { out.push(item); continue; }
      if (isObj(item) && item.kind === "question" && typeof item.text === "string" && Object.keys(item).every(key => ["kind", "text"].includes(key))) { out.push(item.text); continue; }
      flag.advanced = true;
    }
    return out.join("\n");
  }
  function fillEditorFromRaw(raw) {
    const flag = { advanced: false };
    const readText = key => {
      if (raw[key] === undefined || raw[key] === null) return "";
      if (typeof raw[key] !== "string") { flag.advanced = true; return ""; }
      return raw[key];
    };
    if (raw.schema_version !== undefined && raw.schema_version !== 1) flag.advanced = true;
    for (const key of Object.keys(raw)) if (!TOP_KEYS.has(key)) flag.advanced = true;
    setFieldValue("cls-f-name", readText("name"));
    setFieldValue("cls-f-aliases", listToField(raw.aliases, flag, "\n"));
    setFieldValue("cls-f-terms", listToField(raw.retrieval_terms, flag, "\n"));
    setFieldValue("cls-f-definition", readText("definition"));
    setFieldValue("cls-f-include", readText("include_when"));
    setFieldValue("cls-f-exclude", readText("exclude_when"));
    classificationExtras.fillExamples(raw, flag);
    const match = raw.match;
    const matchObj = isObj(match) ? match : {};
    if (match !== undefined && match !== null && !isObj(match)) flag.advanced = true;
    for (const key of Object.keys(matchObj)) if (!MATCH_KEYS.has(key)) flag.advanced = true;
    const kinds = Array.isArray(matchObj.kinds) ? matchObj.kinds : [];
    if (matchObj.kinds !== undefined && !Array.isArray(matchObj.kinds)) flag.advanced = true;
    for (const kind of KINDS) {
      const checkbox = byId("cls-kind-" + kind.value);
      if (checkbox) checkbox.checked = kinds.includes(kind.value);
    }
    for (const kind of kinds) if (!KINDS.some(item => item.value === kind)) flag.advanced = true;
    setFieldValue("cls-f-domains", listToField(matchObj.domains, flag, "\n"));
    setFieldValue("cls-f-categories", listToField(matchObj.categories, flag, "\n"));
    setFieldValue("cls-f-any", listToField(matchObj.any, flag, "\n"));
    setFieldValue("cls-f-all", listToField(matchObj.all, flag, "\n"));
    setFieldValue("cls-f-none", listToField(matchObj.none, flag, "\n"));
    setFieldValue("cls-f-refs", refsToField(matchObj.include_refs, flag));
    setFieldValue("cls-f-exclude-ids", idsToField(matchObj.exclude_ids, flag));
    if (flag.advanced) {
      setFieldValue("cls-f-json", JSON.stringify(raw, null, 2));
      const advanced = byId("cls-advanced");
      if (advanced) advanced.open = true;
    }
    state.editor.advancedLoaded = flag.advanced;
  }

  function applyEditorChrome() {
    const e = state.editor;
    classificationExtras.render();
    const title = byId("cls-form-title");
    const subtitle = byId("cls-form-subtitle");
    const previewButton = byId("cls-publish-preview");
    if (title) title.textContent = e.mode === "revise" ? `修订分类 #${asPos(e.targetClassId) ?? "?"}` : "新建分类";
    if (subtitle) {
      let text = e.mode === "revise"
        ? `基于当前 v${asNonNeg(e.expectedHead) ?? 0} 修订；不会直接生效，须预览、提交并等待审核批准。`
        : "填写用途、边界与有限规则。预览和提交都只形成待审核提案，不会直接发布。";
      if (e.draftId) text += " 来源：管家草案 " + e.draftId + "。";
      if (e.advancedLoaded) text += " 原定义含结构化表单未覆盖的字段或对象引用示例，已写入高级 JSON；此时以上字段修改不会生效，除非清空高级 JSON。";
      subtitle.textContent = text;
    }
    if (previewButton) previewButton.textContent = e.mode === "revise" ? "预览修订影响" : "预览规则与影响";
  }

  function clearEditorPreview() {
    state.opSeq++;
    state.previewBusy = false;
    state.preview = null;
    state.previewKind = null;
    state.failedPreview = null;
    state.restoreIntent = null;
    state.review = freshReview();
    hidePreviewCard();
    clearPreviewError();
    clearFormError();
    applyBusyState();
  }

  function resetEditorToNew(byUser) {
    if (!state.open) return;
    if (state.submitBusy) return;
    if (byUser) {
      const form = byId("cls-editor-form");
      let hasInput = false;
      if (form) {
        for (const el of Array.from(form.elements)) {
          if (!el || !el.name) continue;
          if (el.type === "checkbox") { if (el.checked) hasInput = true; }
          else if (el.value && el.value.trim()) hasInput = true;
        }
      }
      if (hasInput && typeof window.confirm === "function") {
        const ok = window.confirm("清空当前表单并改为新建分类？尚未提交的输入将丢失，已提交的提案不受影响。");
        if (!ok) return;
      }
    }
    state.opSeq++;
    state.previewBusy = false;
    state.preview = null;
    state.previewKind = null;
    state.failedPreview = null;
    state.restoreIntent = null;
    state.review = freshReview();
    state.editor = freshEditor();
    const form = byId("cls-editor-form");
    if (form) form.reset();
    const adv = byId("cls-advanced");
    if (adv) adv.open = false;
    const refsAdv = byId("cls-refs-advanced");
    if (refsAdv) refsAdv.open = false;
    hidePreviewCard();
    clearFormError();
    clearError();
    clearReferenceNotes();
    renderReferencePickers();
    applyEditorChrome();
    applyBusyState();
  }

  function loadEditorFromDefinition(raw, meta) {
    if (!state.open || state.submitBusy) return false;
    if (!isObj(raw)) { showError("该定义不是有效对象，无法载入表单；请查看版本历史或让管家重新生成。"); return false; }
    state.opSeq++;
    state.previewBusy = false;
    state.preview = null;
    state.previewKind = null;
    state.failedPreview = null;
    state.restoreIntent = null;
    state.review = freshReview();
    state.editor = {
      ...freshEditor(), original: raw, links: list(raw.connections).map(link => ({ ...link })),
      mode: meta.mode === "revise" ? "revise" : "new",
      targetClassId: meta.mode === "revise" ? asPos(meta.targetClassId) : null,
      expectedHead: asNonNeg(meta.expectedHead) ?? 0,
      draftId: typeof meta.draftId === "string" && meta.draftId ? meta.draftId : null,
      advancedLoaded: false
    };
    const form = byId("cls-editor-form");
    if (form) form.reset();
    const adv = byId("cls-advanced");
    if (adv) adv.open = false;
    fillEditorFromRaw(raw);
    setFieldValue("cls-f-rationale", typeof meta.rationale === "string" ? meta.rationale : "");
    const refsAdv = byId("cls-refs-advanced");
    if (refsAdv) refsAdv.open = false;
    hidePreviewCard();
    clearFormError();
    clearError();
    clearReferenceNotes();
    renderReferencePickers();
    applyEditorChrome();
    applyBusyState();
    reveal(byId("cls-form-card"));
    focusEl(byId("cls-f-name"));
    return true;
  }

  function reviseClass(classId) {
    if (!state.open || !state.schemaReady || state.previewBusy || state.submitBusy || state.repreviewBusy) return;
    const cls = findClass(classId);
    if (!cls) { showError("没有找到这个正式分类，可能已被刷新或不在当前范围。"); return; }
    if (cls.status !== "active") { showError("只有“用于回答”的分类可以修订；已停用分类请打开历史，恢复某个版本后再核对。"); return; }
    if (!isObj(cls.definition)) { showError("当前分类定义不可读取，不能直接修订；请查看历史版本或让管家重新整理。"); return; }
    loadEditorFromDefinition(cls.definition, {
      mode: "revise", targetClassId: cls.class_id, expectedHead: cls.head_version,
      draftId: null, rationale: ""
    });
  }

  function loadDraftToEditor(draft) {
    if (!draft || !isObj(draft) || draft.kind !== "publish") return false;
    if (!isObj(draft.definition)) { showError("这份发布草案没有可读取的定义，请让管家重新生成。"); return false; }
    const targetId = asPos(draft.target_class_id);
    const revise = targetId !== null;
    return loadEditorFromDefinition(draft.definition, {
      mode: revise ? "revise" : "new", targetClassId: targetId,
      expectedHead: revise ? (asNonNeg(draft.base_version) ?? 0) : 0,
      draftId: typeof draft.draft_id === "string" ? draft.draft_id : null,
      rationale: typeof draft.rationale === "string" ? draft.rationale : ""
    });
  }

  function applyBusyState() {
    const submit = !!state.submitBusy;
    const previewBusy = !!state.previewBusy;
    const blocked = submit || previewBusy || !!state.repreviewBusy || !!state.catalogBusy;
    const fields = byId("cls-editor-fields");
    if (fields) fields.disabled = submit;
    const formCard = byId("cls-form-card");
    if (formCard) formCard.setAttribute("aria-busy", String(previewBusy || submit));
    const previewButton = byId("cls-publish-preview");
    if (previewButton) {
      previewButton.disabled = blocked || !state.schemaReady;
      previewButton.textContent = previewBusy ? "正在预览…" : state.repreviewBusy ? "正在核对…" : state.editor.mode === "revise" ? "预览修订影响" : "预览规则与影响";
      previewButton.setAttribute("aria-busy", String(previewBusy));
    }
    const resetButton = byId("cls-editor-reset");
    if (resetButton) resetButton.disabled = blocked;
    const scopeCard = byId("cls-scope-card");
    if (scopeCard) scopeCard.setAttribute("aria-busy", String(!!(state.settingsBusy || state.catalogBusy)));
    const settingsButton = byId("cls-settings-toggle");
    if (settingsButton) settingsButton.disabled = !!(state.settingsBusy || state.catalogBusy);
    const refreshButton = byId("cls-refresh-list");
    if (refreshButton) refreshButton.disabled = !!(state.settingsBusy || state.catalogBusy || previewBusy || submit || state.repreviewBusy);
    const settingsStatus = byId("cls-settings-status");
    if (settingsStatus) settingsStatus.textContent = state.settingsBusy ? "正在更新范围设置…" : "";
    syncPreviewControls();
  }

  function normalizeCompare(text) {
    try { return String(text).normalize("NFKC").toLowerCase().replace(/\s+/g, " ").trim(); }
    catch (_) { return String(text).trim().toLowerCase(); }
  }
  function reviewBlockReason() {
    const preview = state.preview;
    if (!preview) return "请先预览后再提交。";
    if (preview.invalid || !preview.token) return "当前预览凭据已失效，请先点击“重新预览”。";
    const positive = String(state.review.positive || "").trim();
    const negative = String(state.review.negative || "").trim();
    if (!positive || !negative) return "请填写已核对的用途正例问句和反例问句，两项都需要非空。";
    if (normalizeCompare(positive) === normalizeCompare(negative)) return "正例与反例不能相同。";
    if (state.review.confirmed !== true) return "请先勾选确认：已核对当前规则、影响与未验证项。";
    return "";
  }
  function canSubmitPreview() {
    return !!state.preview && !state.previewBusy && !state.submitBusy && !state.repreviewBusy &&
      !state.catalogBusy && !state.preview.invalid && !!state.preview.token && reviewBlockReason() === "";
  }
  function syncPreviewControls() {
    const preview = state.preview;
    const submitButton = byId("cls-preview-submit");
    if (!preview) {
      if (submitButton) { submitButton.disabled = true; submitButton.textContent = "提交审核"; }
      return;
    }
    const busy = !!state.submitBusy;
    const invalid = !!preview.invalid || !preview.token;
    for (const id of ["cls-review-positive", "cls-review-negative", "cls-review-rationale"]) {
      const input = byId(id);
      if (input) input.disabled = busy;
    }
    const checkbox = byId("cls-review-confirm");
    if (checkbox) {
      checkbox.disabled = busy || invalid;
      checkbox.checked = !invalid && state.review.confirmed === true;
    }
    if (submitButton) {
      submitButton.disabled = !canSubmitPreview();
      submitButton.textContent = busy ? "正在提交审核…" : preview.kind === "restore" ? "提交恢复审核" : "提交发布审核";
      submitButton.setAttribute("aria-busy", String(busy));
    }
    const again = byId("cls-preview-repreview");
    if (again) again.disabled = busy || !!state.previewBusy || !!state.repreviewBusy || !!state.catalogBusy;
    const hint = byId("cls-submit-hint");
    if (hint) {
      if (busy) hint.textContent = "正在提交审核，请勿重复操作…";
      else if (invalid) hint.textContent = "当前预览凭据已失效，请先点击“重新预览”后再提交。";
      else {
        const reason = reviewBlockReason();
        hint.textContent = reason || "信息已核对完整，可提交审核；提交后仍须在审核页人工批准，尚未发布。";
      }
    }
    const card = byId("cls-preview-card");
    if (card) card.setAttribute("aria-busy", String(busy || !!state.previewBusy || !!state.repreviewBusy));
  }

  function renderPreviewSuccess() {
    const preview = state.preview;
    const card = byId("cls-preview-card");
    if (!preview || !card) return;
    const data = isObj(preview.data) ? preview.data : {};
    const def = isObj(data.definition) ? data.definition : {};
    const name = typeof def.name === "string" && def.name ? def.name : preview.kind === "restore" ? "分类 #" + (preview.classId ?? "?") : "未命名分类";
    let title = "";
    let lead = "";
    let extra = "";
    let checkboxText = "我已核对上述规则差异、当前影响与未验证项，并确认用途正例与反例；同意提交审核（不会立即发布，须人工批准）。";
    if (preview.kind === "restore") {
      const sourceVersion = asPos(preview.sourceVersion) ?? asPos(data.restore_from_version);
      title = "恢复预览 · " + name;
      lead = `将把分类 #${preview.classId} 恢复到历史 v${sourceVersion ?? "?"} 的原始定义。提交后形成新的发布提案，须审核批准；旧版本不会被覆盖，原知识不会删除。`;
      checkboxText = "我已核对恢复后的用途正例、反例、规则差异与当前影响；确认提交恢复审核（须人工批准）。";
      extra = `<div class="cls-field"><label for="cls-review-rationale">恢复理由（可选，供审核参考）</label><textarea id="cls-review-rationale" rows="2" maxlength="2000" placeholder="说明为什么恢复这个历史版本" ${state.submitBusy ? "disabled" : ""}>${esc(state.review.rationale)}</textarea></div>`;
    } else {
      const revise = preview.targetClassId !== null && preview.targetClassId !== undefined;
      title = (revise ? "修订预览 · " : "发布预览 · ") + name;
      lead = revise
        ? `目标分类 #${preview.targetClassId}，基于当前 v${preview.expectedHead} 修订。提交只形成待审核提案，当前版本在批准前继续生效。`
        : "新分类，基线版本 v0。提交只形成待审核提案，批准前不会进入群回复。";
      if (preview.draftId) lead += ` 来源：管家草案 ${preview.draftId}（不会覆盖草案记录）。`;
      if (preview.rationale) lead += ` 提交理由：${preview.rationale}`;
    }
    card.hidden = false;
    card.innerHTML = `
      <h2 id="cls-preview-title">${esc(title)}</h2>
      <p class="cls-preview-lead">${esc(lead)}</p>
      ${previewDetailsHTML(data, preview.kind)}
      <section class="cls-confirm" aria-labelledby="cls-confirm-title">
        <h3 id="cls-confirm-title">人工确认并提交审核</h3>
        <p class="cls-hint">请填写一组已人工核对的用途正例和反例。这里只确认语义边界与当前预览，不运行真实模型，也不代表回答质量已经通过。提交后仅进入审核页等待人工批准。</p>
        <div class="cls-confirm-grid">
          ${extra}
          <div class="cls-field">
            <label for="cls-review-positive">已核对的用途正例问句（应命中）</label>
            <textarea id="cls-review-positive" rows="2" maxlength="500" placeholder="例如：这个群平时怎么称呼这类内容？" autocomplete="off" ${state.submitBusy ? "disabled" : ""}>${esc(state.review.positive)}</textarea>
          </div>
          <div class="cls-field">
            <label for="cls-review-negative">已核对的用途反例问句（不应命中）</label>
            <textarea id="cls-review-negative" rows="2" maxlength="500" placeholder="例如：一个字面相近但用途不同的问题" autocomplete="off" ${state.submitBusy ? "disabled" : ""}>${esc(state.review.negative)}</textarea>
          </div>
        </div>
        <label class="cls-check" for="cls-review-confirm">
          <input type="checkbox" id="cls-review-confirm" ${state.review.confirmed ? "checked" : ""}>
          <span>${esc(checkboxText)}</span>
        </label>
        <div class="cls-preview-actions">
          <button type="button" class="btn" id="cls-preview-repreview" data-cls-action="repreview">重新预览</button>
          <button type="button" class="btn btn-primary" id="cls-preview-submit" data-cls-action="submit-preview" disabled aria-busy="false">${preview.kind === "restore" ? "提交恢复审核" : "提交发布审核"}</button>
        </div>
        <p id="cls-submit-hint" class="cls-hint cls-submit-hint" role="status" aria-live="polite"></p>
        <p id="cls-preview-error" role="alert" aria-live="assertive" tabindex="-1" hidden></p>
      </section>`;
    card.setAttribute("aria-busy", "false");
    syncPreviewControls();
    reveal(card);
  }

  async function runPublishPreview(options) {
    if (!state.open || !state.schemaReady || state.submitBusy || state.previewBusy || state.repreviewBusy || state.catalogBusy) return;
    let definition;
    try { definition = assembleDefinition(); }
    catch (err) {
      if (err && err.formError) { showEditorInputError(err); return; }
      throw err;
    }
    clearFormError();
    clearError();
    const mode = state.editor.mode === "revise" ? "revise" : "new";
    const targetId = mode === "revise" ? asPos(state.editor.targetClassId) : null;
    if (mode === "revise" && targetId === null) { showFormError("修订目标无效，请从正式分类重新点击“修订”。"); return; }
    let expectedHead = 0;
    if (mode === "revise") {
      expectedHead = asNonNeg(state.editor.expectedHead);
      if (expectedHead === null) { showFormError("修订基线版本无效，请重新载入表单后再预览。"); return; }
    }
    const draftId = typeof state.editor.draftId === "string" && state.editor.draftId ? state.editor.draftId : null;
    const rationale = inputValue("cls-f-rationale").trim();
    const previousSame = !!(state.preview && state.preview.kind === "publish") || !!(state.failedPreview && state.failedPreview.kind === "publish");
    const keepReview = options && options.keepReview === true ? true : previousSame;
    state.review = keepReview ? { ...state.review, confirmed: false } : freshReview();
    const at = state.ticket;
    const op = ++state.opSeq;
    state.previewBusy = true;
    state.previewKind = "publish";
    state.preview = null;
    state.failedPreview = null;
    state.restoreIntent = null;
    const body = { definition, expected_head: expectedHead };
    if (mode === "revise") body.target_class_id = targetId;
    if (draftId) body.draft_id = draftId;
    renderPreviewLoading(mode === "revise" ? "修订预览" : "发布预览", "正在核对规则差异、当前影响与版本…");
    applyBusyState();
    try {
      const data = await api("classification_preview", body);
      if (stale(at, op)) return;
      if (!isObj(data) || typeof data.preview_token !== "string" || !data.preview_token) {
        const bad = new Error("bad preview");
        bad.payload = { error: "服务端未返回预览凭据，请核对后重试。" };
        throw bad;
      }
      state.previewBusy = false;
      state.preview = {
        kind: "publish", data, token: data.preview_token, definition, targetClassId: targetId,
        expectedHead, draftId, rationale, invalid: false, error: ""
      };
      state.failedPreview = null;
      renderPreviewSuccess();
      applyBusyState();
    } catch (err) {
      if (stale(at, op)) return;
      state.previewBusy = false;
      renderPreviewFailure(mode === "revise" ? "修订预览未生成" : "发布预览未生成", apiError(err), "publish");
      applyBusyState();
    }
  }

  async function runRestorePreview(intent) {
    if (!state.open || !state.schemaReady || state.submitBusy || state.previewBusy || state.repreviewBusy || state.catalogBusy) return;
    const classId = asPos(intent && intent.classId);
    const sourceVersion = asPos(intent && intent.sourceVersion);
    if (classId === null || sourceVersion === null) { showError("恢复参数无效，请从分类历史中重新选择版本。"); return; }
    const cls = findClass(classId);
    let expectedHead = cls ? asNonNeg(cls.head_version) : asNonNeg(intent && intent.expectedHead);
    if (expectedHead === null) { showError("无法确认分类当前版本，请先点“刷新列表”后重试。"); return; }
    const previousSame = !!(state.preview && state.preview.kind === "restore") || !!(state.failedPreview && state.failedPreview.kind === "restore");
    const keepReview = intent && intent.keepReview === true ? true : (intent && intent.keepReview === false ? false : previousSame);
    state.review = keepReview ? { ...state.review, confirmed: false } : freshReview();
    const at = state.ticket;
    const op = ++state.opSeq;
    state.previewBusy = true;
    state.previewKind = "restore";
    state.preview = null;
    state.failedPreview = null;
    state.restoreIntent = {
      classId, sourceVersion,
      draftId: typeof (intent && intent.draftId) === "string" && intent.draftId ? intent.draftId : null
    };
    clearError();
    renderPreviewLoading("恢复预览", `正在读取历史 v${sourceVersion} 的定义，并核对当前规则差异与影响…`);
    applyBusyState();
    try {
      const data = await api("classification_restore_preview", {
        class_id: classId, source_version: sourceVersion, expected_head: expectedHead
      });
      if (stale(at, op)) return;
      if (!isObj(data) || typeof data.preview_token !== "string" || !data.preview_token || !isObj(data.definition)) {
        const bad = new Error("bad restore preview");
        bad.payload = { error: "服务端未返回可用的恢复预览凭据，请重试。" };
        throw bad;
      }
      state.previewBusy = false;
      state.preview = {
        kind: "restore", data, token: data.preview_token, definition: data.definition,
        classId, sourceVersion, draftId: state.restoreIntent ? state.restoreIntent.draftId : null,
        expectedHead, invalid: false, error: ""
      };
      state.failedPreview = null;
      renderPreviewSuccess();
      applyBusyState();
    } catch (err) {
      if (stale(at, op)) return;
      state.previewBusy = false;
      renderPreviewFailure("恢复预览未生成", apiError(err), "restore");
      applyBusyState();
    }
  }

  async function refreshCatalog() {
    if (!state.open || !state.group) return { ok: false, message: "尚未选定当前账号与群。" };
    if (state.catalogBusy) return { ok: false, message: "分类列表正在刷新，请稍候。" };
    const at = state.ticket;
    const op = ++state.opSeq;
    state.catalogBusy = true;
    for (const id of ["cls-classes-card", "cls-pending-card", "cls-drafts-card"]) {
      const card = byId(id);
      if (card) card.setAttribute("aria-busy", "true");
    }
    applyBusyState();
    try {
      const data = await api("classification_catalog", {});
      if (stale(at, op)) return { ok: false, stale: true, message: "操作已取消。" };
      state.catalogBusy = false;
      applyCatalog(data);
      renderScopeCard();
      renderPending();
      renderClasses();
      renderDrafts();
      const historyCard = byId("cls-history-card");
      if (historyCard) historyCard.hidden = !state.schemaReady || !state.history;
      if (state.schemaReady && state.editor.mode === "revise" && !state.submitBusy) {
        const editedClass = findClass(state.editor.targetClassId);
        const freshHead = editedClass ? asNonNeg(editedClass.head_version) : null;
        if (freshHead !== null && !classificationExtras.outdated()) state.editor.expectedHead = freshHead;
      }
      classificationExtras.render();
      applyBusyState();
      return { ok: true };
    } catch (err) {
      if (stale(at, op)) return { ok: false, stale: true, message: "操作已取消。" };
      state.catalogBusy = false;
      applyBusyState();
      return { ok: false, message: apiError(err) };
    } finally {
      if (at === state.ticket) {
        for (const id of ["cls-classes-card", "cls-pending-card", "cls-drafts-card"]) {
          const card = byId(id);
          if (card) card.setAttribute("aria-busy", "false");
        }
      }
    }
  }

  async function manualRefresh() {
    if (!state.open || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy || state.settingsBusy) return;
    const at = state.ticket;
    const result = await refreshCatalog();
    if (!state.open || state.ticket !== at) return;
    if (result.ok) {
      clearError();
      if (classificationExtras.active()) handleEditorMutation();
      state.notice = { type: "text", text: "已刷新当前账号与群的正式分类、待审核提案与管家草案。" };
      renderNotice();
    } else if (!result.stale) {
      showError("刷新分类列表失败：" + result.message + " 当前显示的列表可能已过期，请稍后重试。");
    }
    if (!result.stale) await loadReferenceOptions();
  }

  async function reproviewCurrent() {
    if (!state.open || !state.schemaReady || state.submitBusy || state.previewBusy || state.repreviewBusy || state.catalogBusy) return;
    const kind = (state.preview && state.preview.kind) || (state.failedPreview && state.failedPreview.kind);
    if (!kind) return;
    const at = state.ticket;
    state.repreviewBusy = true;
    state.review = { ...state.review, confirmed: false };
    if (state.preview) state.preview = { ...state.preview, invalid: true, token: null };
    renderPreviewLoading(kind === "restore" ? "恢复预览" : state.editor.mode === "revise" ? "修订预览" : "发布预览", "正在刷新最新版本并重新计算预览…");
    applyBusyState();
    const refreshed = await refreshCatalog();
    if (at !== state.ticket || !state.open) return;
    if (!refreshed.ok) {
      state.repreviewBusy = false;
      renderPreviewFailure(kind === "restore" ? "恢复预览未生成" : "发布预览未生成", "刷新最新分类版本失败：" + refreshed.message + " 已保留填写内容，尚未提交。", kind);
      applyBusyState();
      return;
    }
    state.repreviewBusy = false;
    if (kind === "publish") {
      if (state.editor.mode === "revise") {
        const cls = findClass(state.editor.targetClassId);
        if (!cls) {
          renderPreviewFailure("发布预览未生成", "目标分类已不在当前账号与群的正式列表中，无法重新预览。已保留填写内容，尚未提交。", "publish");
          applyBusyState();
          return;
        }
        if (cls.status !== "active") {
          renderPreviewFailure("发布预览未生成", "目标分类当前不是“用于回答”状态；请先查看历史并恢复，或改为新建分类。已保留填写内容，尚未提交。", "publish");
          applyBusyState();
          return;
        }
        if (classificationExtras.outdated()) {
          clearEditorPreview();
          showFormError("当前分类已变化。请从列表重新选择修订，核对新版判断与联系。");
          focusEl(byId("cls-f-name"));
          return;
        }
        state.editor.expectedHead = asNonNeg(cls.head_version) ?? state.editor.expectedHead;
        applyEditorChrome();
      }
      await runPublishPreview({ keepReview: true });
    } else {
      const intent = state.restoreIntent;
      if (!intent) { showError("恢复来源已失效，请重新打开历史版本。"); return; }
      const cls = findClass(intent.classId);
      if (!cls) {
        renderPreviewFailure("恢复预览未生成", "目标分类已不在当前账号与群的正式列表中，无法重新预览。已保留已填写的确认内容。", "restore");
        applyBusyState();
        return;
      }
      await runRestorePreview({ ...intent, expectedHead: asNonNeg(cls.head_version), keepReview: true });
    }
    applyBusyState();
  }

  function handleEditorMutation() {
    if (!state.open || state.submitBusy) return;
    const publishFlow = !!(state.preview && state.preview.kind === "publish") ||
      !!(state.failedPreview && state.failedPreview.kind === "publish") ||
      !!(state.previewBusy && state.previewKind === "publish");
    if (!publishFlow) return;
    if (state.previewBusy) {
      state.opSeq++;
      state.previewBusy = false;
    }
    state.preview = null;
    state.previewKind = null;
    state.failedPreview = null;
    state.review = freshReview();
    hidePreviewCard();
    applyBusyState();
  }

  function buildSubmitRequest(preview) {
    const review = {
      confirmed: true,
      positive_example: String(state.review.positive || "").trim(),
      negative_example: String(state.review.negative || "").trim()
    };
    if (preview.kind === "publish") {
      const body = {
        definition: preview.definition,
        expected_head: preview.expectedHead,
        preview_token: preview.token,
        rationale: typeof preview.rationale === "string" ? preview.rationale : "",
        review
      };
      if (preview.targetClassId !== null && preview.targetClassId !== undefined) body.target_class_id = preview.targetClassId;
      if (preview.draftId) body.draft_id = preview.draftId;
      return { name: "classification_submit", body };
    }
    const body = {
      class_id: preview.classId,
      source_version: preview.sourceVersion,
      expected_head: preview.expectedHead,
      definition: preview.definition,
      preview_token: preview.token,
      rationale: String(state.review.rationale || "").trim(),
      review
    };
    if (preview.draftId) {
      body.draft_id = preview.draftId;
      return { name: "classification_submit", body };
    }
    return { name: "classification_restore_submit", body };
  }

  async function submitCurrentPreview() {
    if (!canSubmitPreview()) { syncPreviewControls(); return; }
    const preview = state.preview;
    const kind = preview.kind;
    const request = buildSubmitRequest(preview);
    const at = state.ticket;
    const op = ++state.opSeq;
    state.submitBusy = true;
    clearPreviewError();
    applyBusyState();
    let result;
    try {
      result = await api(request.name, request.body);
      if (stale(at, op)) return;
      if (!isObj(result) || asPos(result.proposal_id) === null) {
        const bad = new Error("bad proposal");
        bad.payload = { error: "服务端未返回有效的提案编号，请刷新后在待审核列表核对，先不要重复提交。" };
        throw bad;
      }
    } catch (err) {
      if (stale(at, op)) return;
      state.submitBusy = false;
      if (state.preview) {
        state.preview.invalid = true;
        state.preview.token = null;
        state.preview.error = apiError(err);
      }
      state.review = { ...state.review, confirmed: false };
      applyBusyState();
      const detail = apiError(err);
      const reason = err && (err.status === 409 || err.status === 422) ? "分类版本、当前影响或确认信息未通过复核" : "提交未完成";
      showPreviewError(reason + "：" + detail + " 已保留全部填写内容和正反例输入；当前预览凭据已失效，请点击“重新预览”后再提交。");
      return;
    }
    state.submitBusy = false;
    state.previewBusy = false;
    state.repreviewBusy = false;
    state.preview = null;
    state.previewKind = null;
    state.failedPreview = null;
    state.restoreIntent = null;
    state.review = freshReview();
    hidePreviewCard();
    if (kind === "publish") {
      state.editor = freshEditor();
      const form = byId("cls-editor-form");
      if (form) form.reset();
      const advanced = byId("cls-advanced");
      if (advanced) advanced.open = false;
      const refsAdv = byId("cls-refs-advanced");
      if (refsAdv) refsAdv.open = false;
      clearFormError();
      clearReferenceNotes();
      renderReferencePickers();
      applyEditorChrome();
    }
    applyBusyState();
    showProposalNotice(kind, result);
    const refreshed = await refreshCatalog();
    if (!state.open) return;
    if (!refreshed.ok && !refreshed.stale) {
      showError("提案已提交审核，但分类列表刷新失败：" + refreshed.message + " 请稍后点“刷新列表”核对待审核提案，不要重复提交。");
    }
  }

  async function toggleSettings() {
    if (!state.open || !state.schemaReady || state.settingsBusy || state.catalogBusy || !state.group) return;
    const settings = state.catalog && isObj(state.catalog.settings) ? state.catalog.settings : {};
    const enabled = settings.enabled === true;
    const desired = !enabled;
    const epoch = asNonNeg(settings.epoch) ?? 0;
    const prompt = desired
      ? "确认开启本群分类辅助？\n\n开启后，后续回复的规划可以按需选用本群已发布且启用的分类作为辅助检索线索；普通检索保持原样，主回复仍不挂工具。\n\n只影响当前账号与群。"
      : "确认暂停本群分类辅助？\n\n暂停后，后续回复不再使用分类辅助，普通检索保持原样。不会撤销或删除任何已发布分类、历史版本或知识原文。\n\n只影响当前账号与群。";
    if (typeof window.confirm === "function" && !window.confirm(prompt)) return;
    const at = state.ticket;
    state.settingsBusy = true;
    clearError();
    applyBusyState();
    let result;
    try {
      result = await api("classification_settings", {
        enabled: desired, expected_epoch: epoch,
        reason: desired ? "管理员在分类发布页开启本群分类辅助" : "管理员在分类发布页暂停本群分类辅助"
      });
    } catch (err) {
      if (at !== state.ticket || !state.open) return;
      state.settingsBusy = false;
      applyBusyState();
      showError("范围设置更新失败：" + apiError(err) + " 已发布分类和历史不受影响；请点“刷新列表”核对最新设置后再试。");
      return;
    }
    if (at !== state.ticket || !state.open) return;
    state.settingsBusy = false;
    const nextEnabled = isObj(result) && typeof result.enabled === "boolean" ? result.enabled : desired;
    const nextEpoch = isObj(result) ? (asNonNeg(result.epoch) ?? epoch + 1) : epoch + 1;
    if (!isObj(state.catalog)) state.catalog = {};
    state.catalog.settings = { ...(isObj(state.catalog.settings) ? state.catalog.settings : {}), epoch: nextEpoch, enabled: nextEnabled };
    clearError();
    state.notice = {
      type: "text",
      text: nextEnabled
        ? `本群分类辅助已开启（设置 epoch ${nextEpoch}）。后续回复可按需选用本群已发布分类；普通检索保持原样。`
        : `本群分类辅助已暂停（设置 epoch ${nextEpoch}）。已发布分类、历史版本和知识原文均未撤销或删除；普通检索保持原样。`
    };
    renderNotice();
    focusNotice();
    renderScopeCard();
    renderClasses();
    applyBusyState();
  }

  function retireClassName(obj) {
    return obj && typeof obj.name === "string" && obj.name ? obj.name : "分类 #" + (obj ? obj.classId : "?");
  }

  function renderRetireDialog(focusId) {
    const obj = state.retire;
    const dialog = byId("cls-retire-dialog");
    if (!obj || !dialog) return;
    const title = "停用预览 · " + retireClassName(obj);
    let html = "";
    if (obj.busy) {
      dialog.setAttribute("aria-busy", "true");
      html = `
        <div class="cls-dialog-head"><h2 id="cls-retire-title" tabindex="-1">${esc(title)}</h2></div>
        <div class="cls-dialog-body">
          <p class="cls-loading" role="status" aria-live="polite">正在核对当前规则与影响，生成停用预览…</p>
          <p class="cls-hint"><strong>停用不会删除知识。</strong>预览不会停用分类；提交后仍须在审核页人工批准。</p>
        </div>
        <div class="cls-dialog-actions"><button type="button" class="btn" data-cls-action="retire-cancel">取消</button></div>`;
    } else if (obj.stage === "reason") {
      dialog.setAttribute("aria-busy", "false");
      html = `
        <div class="cls-dialog-head"><h2 id="cls-retire-title" tabindex="-1">修改停用理由 · ${esc(retireClassName(obj))}</h2></div>
        <div class="cls-dialog-body">
          <p class="cls-retire-note"><strong>停用不会删除知识。</strong>停用后不再从后续回答使用这个分类，但不会删除知识、原文、历史版本或审核记录。提交后只是待审核提案，批准前仍按当前版本生效。</p>
          ${obj.error ? `<div class="callout callout-error" role="alert">${esc(obj.error)}</div>` : ""}
          <form id="cls-retire-form" novalidate autocomplete="off">
            <div class="cls-field">
              <label for="cls-retire-reason-input">停用理由（可选，最多 2000 字；理由变化须重新生成预览）</label>
              <textarea id="cls-retire-reason-input" rows="4" maxlength="2000" placeholder="说明为什么申请停用这个分类">${esc(obj.reason || "")}</textarea>
            </div>
            <div class="cls-dialog-actions">
              <button type="button" class="btn" data-cls-action="retire-cancel">取消</button>
              <button type="submit" class="btn btn-primary">生成停用预览</button>
            </div>
          </form>
        </div>`;
    } else if (obj.data) {
      dialog.setAttribute("aria-busy", String(!!obj.submitting));
      const disabled = obj.submitting ? "disabled" : "";
      const submitDisabled = obj.submitting || obj.invalid || !obj.data.preview_token ? "disabled" : "";
      html = `
        <div class="cls-dialog-head">
          <h2 id="cls-retire-title" tabindex="-1">${esc(title)}</h2>
          <button type="button" class="quiet cls-dialog-x" aria-label="关闭停用预览" data-cls-action="retire-cancel" ${disabled}>×</button>
        </div>
        <div class="cls-dialog-body">
          <p class="cls-retire-note"><strong>停用不会删除知识。</strong>不会删除知识、原文、历史版本或审核记录。提交后只创建待审核提案；只有管理员在审核页人工批准后才会停用，批准前分类仍按当前版本生效。</p>
          <p class="cls-retire-reason"><b>停用理由：</b>${esc(obj.reason || "未填写")} <button type="button" class="text-link cls-inline-btn" data-cls-action="retire-edit-reason" ${disabled}>修改理由并重新预览</button></p>
          ${previewDetailsHTML(obj.data, "retire")}
          <p class="cls-hint">停用申请只需核对当前影响并提交审核，不需要填写用途正反例。提交后不会立即停用。</p>
          <div id="cls-retire-error" class="callout callout-error" role="alert" aria-live="assertive" tabindex="-1" ${obj.error ? "" : "hidden"}>${esc(obj.error || "")}</div>
        </div>
        <div class="cls-dialog-actions">
          <button type="button" class="btn" data-cls-action="retire-cancel" ${disabled}>取消</button>
          <button type="button" class="btn" data-cls-action="retire-repreview" ${disabled}>重新预览</button>
          <button type="button" class="btn btn-primary" data-cls-action="retire-submit" ${submitDisabled} aria-busy="${obj.submitting ? "true" : "false"}">${obj.submitting ? "正在提交审核…" : "提交停用审核"}</button>
        </div>`;
    } else {
      dialog.setAttribute("aria-busy", "false");
      html = `
        <div class="cls-dialog-head"><h2 id="cls-retire-title" tabindex="-1">停用预览未生成 · ${esc(retireClassName(obj))}</h2></div>
        <div class="cls-dialog-body">
          <div id="cls-retire-error" class="callout callout-error" role="alert" aria-live="assertive" tabindex="-1">${esc(obj.error || "暂时无法生成停用预览，请重试。")}</div>
          <p class="cls-hint">停用不会删除知识；已保留停用理由，可重新预览。重新预览会先核对最新分类版本与当前影响。</p>
        </div>
        <div class="cls-dialog-actions">
          <button type="button" class="btn" data-cls-action="retire-cancel">取消</button>
          <button type="button" class="btn btn-primary" data-cls-action="retire-repreview">重新预览</button>
        </div>`;
    }
    dialog.innerHTML = html;
    if (dialog.open) {
      let focusTarget = focusId ? byId(focusId) : null;
      if (!focusTarget) focusTarget = byId("cls-retire-title");
      focusEl(focusTarget);
    }
  }

  async function retirePreviewFor(obj) {
    if (!state.retire || state.retire !== obj || !state.open) return;
    const at = state.ticket;
    const seq = ++retireCounter;
    obj.seq = seq;
    obj.stage = "preview";
    obj.busy = true;
    obj.submitting = false;
    obj.invalid = false;
    obj.error = "";
    obj.data = null;
    renderRetireDialog("cls-retire-title");
    try {
      const data = await api("classification_retire_preview", {
        class_id: obj.classId, expected_head: obj.expectedHead, reason: obj.reason || ""
      });
      if (at !== state.ticket || state.retire !== obj || obj.seq !== seq || !state.open) return;
      if (!isObj(data) || typeof data.preview_token !== "string" || !data.preview_token) {
        const bad = new Error("bad retire preview");
        bad.payload = { error: "服务端未返回停用预览凭据，请重试。" };
        throw bad;
      }
      obj.busy = false;
      obj.data = data;
      obj.error = "";
      renderRetireDialog("cls-retire-title");
    } catch (err) {
      if (at !== state.ticket || state.retire !== obj || obj.seq !== seq || !state.open) return;
      obj.busy = false;
      obj.data = null;
      obj.error = apiError(err);
      renderRetireDialog("cls-retire-title");
    }
  }

  function openRetireDialog(options) {
    if (!state.open || !state.schemaReady || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const opts = options || {};
    const classId = asPos(opts.classId);
    const expectedHead = asNonNeg(opts.expectedHead);
    if (classId === null || expectedHead === null) { showError("停用参数无效，请刷新分类列表后重试。"); return; }
    const dialog = byId("cls-retire-dialog");
    if (!dialog) return;
    const obj = {
      classId, expectedHead,
      name: typeof opts.name === "string" && opts.name ? opts.name : "分类 #" + classId,
      reason: typeof opts.reason === "string" ? opts.reason : "",
      draftId: typeof opts.draftId === "string" && opts.draftId ? opts.draftId : null,
      stage: "preview", data: null, busy: true, submitting: false, error: "", invalid: false,
      seq: ++retireCounter
    };
    state.retire = obj;
    renderRetireDialog("cls-retire-title");
    if (!dialog.open) { try { dialog.showModal(); } catch (_) {} }
    focusEl(byId("cls-retire-title"));
    retirePreviewFor(obj);
  }

  function openRetireForClass(classId) {
    if (!state.open || !state.schemaReady || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const cls = findClass(classId);
    if (!cls) { showError("没有找到这个分类，可能已刷新或不在当前范围。"); return; }
    if (cls.status !== "active") { showError("这个分类已经停用，无需重复提交停用申请；可在历史中恢复版本。"); return; }
    openRetireDialog({
      classId: asPos(cls.class_id), expectedHead: asNonNeg(cls.head_version) ?? 0,
      name: classDisplayName(cls, "分类 #" + (asPos(cls.class_id) ?? "?")), reason: "", draftId: null
    });
  }

  function closeRetireDialog() {
    const obj = state.retire;
    if (obj) obj.seq = ++retireCounter;
    state.retire = null;
    const dialog = byId("cls-retire-dialog");
    if (dialog && dialog.open) { try { dialog.close(); } catch (_) {} }
  }

  async function retireRepreviewFor(obj) {
    if (!obj || state.retire !== obj || obj.busy || obj.submitting) return;
    const at = state.ticket;
    const seq = ++retireCounter;
    obj.seq = seq;
    obj.busy = true;
    obj.error = "";
    obj.invalid = false;
    obj.data = null;
    renderRetireDialog("cls-retire-title");
    const refreshed = await refreshCatalog();
    if (at !== state.ticket || state.retire !== obj || obj.seq !== seq || !state.open) return;
    if (!refreshed.ok) {
      obj.busy = false;
      obj.error = "刷新当前分类版本失败：" + refreshed.message + " 已保留停用理由，请稍后重新预览。";
      renderRetireDialog("cls-retire-title");
      return;
    }
    const cls = findClass(obj.classId);
    if (!cls) {
      obj.busy = false; obj.invalid = true; obj.data = null;
      obj.error = "目标分类已不在当前账号与群的正式列表中，无法重新预览停用影响。已保留停用理由。";
      renderRetireDialog("cls-retire-title");
      return;
    }
    if (cls.status !== "active") {
      obj.busy = false; obj.invalid = true; obj.data = null;
      obj.error = "这个分类当前已不是“用于回答”状态，无需再提交停用申请。已保留停用理由。";
      renderRetireDialog("cls-retire-title");
      return;
    }
    obj.expectedHead = asNonNeg(cls.head_version) ?? obj.expectedHead;
    await retirePreviewFor(obj);
  }

  async function submitRetire() {
    const obj = state.retire;
    if (!obj || obj.busy || obj.submitting || obj.invalid || !obj.data || typeof obj.data.preview_token !== "string") return;
    const at = state.ticket;
    const seq = obj.seq;
    obj.submitting = true;
    obj.error = "";
    renderRetireDialog("cls-retire-title");
    let result;
    try {
      const token = obj.data.preview_token;
      const request = obj.draftId
        ? { name: "classification_submit", body: { draft_id: obj.draftId, preview_token: token, rationale: obj.reason || "" } }
        : { name: "classification_retire_submit", body: { class_id: obj.classId, expected_head: obj.expectedHead, preview_token: token, rationale: obj.reason || "" } };
      result = await api(request.name, request.body);
      if (at !== state.ticket || state.retire !== obj || obj.seq !== seq || !state.open) return;
      if (!isObj(result) || asPos(result.proposal_id) === null) {
        const bad = new Error("bad proposal");
        bad.payload = { error: "服务端未返回有效的提案编号，请刷新后在待审核列表核对，先不要重复提交。" };
        throw bad;
      }
    } catch (err) {
      if (at !== state.ticket || state.retire !== obj || obj.seq !== seq || !state.open) return;
      obj.submitting = false;
      obj.invalid = true;
      if (obj.data) obj.data.preview_token = null;
      obj.error = "停用提案提交未完成：" + apiError(err) + " 已保留停用理由与当前预览；预览凭据已失效，请点击“重新预览”后再提交。";
      renderRetireDialog("cls-retire-error");
      return;
    }
    obj.submitting = false;
    obj.data = null;
    closeRetireDialog();
    showProposalNotice("retire", result);
    const refreshed = await refreshCatalog();
    if (!state.open) return;
    if (!refreshed.ok && !refreshed.stale) {
      showError("停用提案已提交审核，但分类列表刷新失败：" + refreshed.message + " 请稍后点“刷新列表”核对待审核提案，不要重复提交。");
    }
  }

  async function loadHistory(classId) {
    if (!state.open || !state.schemaReady || !state.group || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const id = asPos(classId);
    if (id === null) return;
    const at = state.ticket;
    const seq = ++historyCounter;
    const entry = { classId: id, seq, loading: true, data: null, error: "" };
    state.history = entry;
    const card = byId("cls-history-card");
    if (card) card.hidden = false;
    renderHistory();
    try {
      const data = await api("classification_history", { class_id: id });
      if (at !== state.ticket || seq !== historyCounter || state.history !== entry || !state.open) return;
      if (!isObj(data) || !isObj(data.class)) {
        const bad = new Error("bad history");
        bad.payload = { error: "服务端未返回可用的版本历史，请稍后重试。" };
        throw bad;
      }
      entry.loading = false;
      entry.data = data;
      entry.error = "";
      renderHistory();
    } catch (err) {
      if (at !== state.ticket || seq !== historyCounter || state.history !== entry || !state.open) return;
      entry.loading = false;
      entry.data = null;
      entry.error = apiError(err);
      renderHistory();
    }
  }

  function closeHistory() {
    historyCounter++;
    state.history = null;
    renderHistory();
  }

  function renderHistory() {
    const card = byId("cls-history-card");
    const host = byId("cls-history");
    if (!card || !host) return;
    const entry = state.history;
    if (!entry) { card.hidden = true; card.setAttribute("aria-busy", "false"); host.replaceChildren(); return; }
    card.hidden = !state.schemaReady;
    if (!state.schemaReady) { host.replaceChildren(); return; }
    if (entry.loading) {
      card.setAttribute("aria-busy", "true");
      host.innerHTML = `<div class="cls-card-head"><h2 id="cls-history-title">版本历史</h2></div><p class="cls-loading" role="status" aria-live="polite">正在读取分类 #${entry.classId} 的历史版本…</p>`;
      return;
    }
    card.setAttribute("aria-busy", "false");
    if (entry.error) {
      host.innerHTML = `
        <div class="cls-card-head"><h2 id="cls-history-title">版本历史 · 分类 #${entry.classId}</h2><button type="button" class="btn" data-cls-action="close-history">关闭历史</button></div>
        <div class="callout callout-error" role="alert" aria-live="assertive">${esc(entry.error)}</div>
        <div class="cls-card-actions"><button type="button" class="btn btn-primary" data-cls-action="history" data-class-id="${entry.classId}">重新读取历史</button></div>`;
      return;
    }
    const history = entry.data || {};
    const cls = isObj(history.class) ? history.class : {};
    const cid = asPos(cls.class_id) ?? entry.classId;
    const headVersion = asNonNeg(cls.head_version);
    const headStatus = typeof cls.status === "string" ? cls.status : "";
    const name = classDisplayName(cls, "分类 #" + cid);
    const rows = list(history.history).filter(isObj);
    let body = "";
    if (!rows.length) body = '<p class="cls-empty">暂无已记录的版本。</p>';
    else {
      body = '<ol class="cls-history-list">' + rows.map(row => {
        const version = asPos(row.version);
        const status = typeof row.status === "string" ? row.status : "";
        const action = typeof row.action === "string" ? row.action : "";
        const isHead = version !== null && headVersion !== null && version === headVersion;
        const canRestore = version !== null && isObj(row.definition) && cid !== null &&
          (headStatus === "retired" || (headVersion !== null && version !== headVersion));
        const actor = typeof row.actor === "string" && row.actor ? row.actor : "未记录";
        const reason = typeof row.reason === "string" && row.reason ? row.reason : "未记录";
        const proposalId = asPos(row.proposal_id);
        const prior = asPos(row.previous_version);
        const fromVersion = asPos(row.restore_from_version);
        const defHTML = isObj(row.definition) ? summaryHTML(row.definition, false) : '<p class="cls-warning">此版本定义不可读取。</p>';
        return `<li class="cls-history-item">
          <div class="cls-history-top">
            <b class="cls-version">v${esc(version ?? "?")}</b>
            <span class="cls-badge ${status === "active" ? "cls-status-active" : "cls-status-retired"}">${esc(statusLabel(status))}</span>
            <span class="cls-history-action">动作：${esc(actionLabel(action))}</span>
            ${isHead ? '<span class="cls-badge cls-badge-current">当前头版本</span>' : ""}
            <time>${esc(fmtTime(row.created_at))}</time>
          </div>
          <dl class="cls-history-meta">
            <div><dt>操作者</dt><dd>${esc(actor)}</dd></div>
            <div><dt>原因</dt><dd>${esc(reason)}</dd></div>
            ${prior !== null ? `<div><dt>上一版本</dt><dd>v${prior}</dd></div>` : ""}
            ${fromVersion !== null ? `<div><dt>恢复来源</dt><dd>v${fromVersion}</dd></div>` : ""}
            ${proposalId !== null ? `<div><dt>审核提案</dt><dd><a class="text-link" href="/inbox/${proposalId}">提案 #${proposalId}</a></dd></div>` : ""}
          </dl>
          <details class="cls-history-definition"><summary>查看此版本的定义、边界与规则</summary>${defHTML}</details>
          <div class="cls-card-actions">
            ${canRestore ? `<button type="button" class="btn" data-cls-action="restore" data-class-id="${cid}" data-version="${version}">恢复此版本</button><span class="cls-hint">恢复须先预览并填写人工确认，提交后仍待审核批准。</span>` : (headStatus === "active" && isHead ? '<span class="cls-hint">当前正在使用的版本。</span>' : (isObj(row.definition) ? "" : '<span class="cls-hint">定义损坏，不能恢复。</span>'))}
          </div>
        </li>`;
      }).join("") + "</ol>";
    }
    host.innerHTML = `
      <div class="cls-card-head">
        <div>
          <h2 id="cls-history-title">版本历史 · ${esc(name)} <small>分类 #${cid}</small></h2>
          <p id="cls-history-note" class="cls-hint">每次发布、修订、停用或恢复都追加一条版本记录，不覆盖旧历史。恢复任意可用版本都会作为新的发布提案，须经人工审核批准；不会删除原文或旧版本。</p>
        </div>
        <button type="button" class="btn" data-cls-action="close-history">关闭历史</button>
      </div>${body}`;
  }

  function startRestoreFromHistory(classId, version) {
    if (!state.open || !state.schemaReady || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const cid = asPos(classId);
    const sourceVersion = asPos(version);
    if (cid === null || sourceVersion === null) return;
    const cls = findClass(cid);
    let expectedHead = cls ? asNonNeg(cls.head_version) : null;
    if (expectedHead === null && state.history && isObj(state.history.data) && isObj(state.history.data.class)) {
      expectedHead = asNonNeg(state.history.data.class.head_version);
    }
    if (expectedHead === null) { showError("无法确认分类当前版本，请先重新读取历史。"); return; }
    runRestorePreview({ classId: cid, sourceVersion, expectedHead, draftId: null });
  }

  function draftAt(index) {
    const drafts = catalogDrafts();
    const i = asInt(index);
    return i !== null && i >= 0 && i < drafts.length ? drafts[i] : null;
  }
  async function handleDraftPreview(index) {
    if (!state.open || !state.schemaReady || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const draft = draftAt(index);
    if (!draft) { showError("没有找到这份草案，可能已刷新，请重试。"); return; }
    const draftId = typeof draft.draft_id === "string" && draft.draft_id ? draft.draft_id : null;
    if (draft.kind === "publish") {
      if (!loadDraftToEditor(draft)) return;
      await runPublishPreview();
      return;
    }
    if (draft.kind === "retire") {
      const targetId = asPos(draft.target_class_id);
      if (targetId === null) { showError("停用草案缺少目标分类，不能载入预览。"); return; }
      const cls = findClass(targetId);
      const expectedHead = asNonNeg(draft.base_version) ?? (cls ? asNonNeg(cls.head_version) : null);
      if (expectedHead === null) { showError("停用草案缺少有效基线版本，请让管家重新生成。"); return; }
      if (cls && cls.status !== "active") { showError("目标分类当前已经停用，无需再申请停用。"); return; }
      openRetireDialog({
        classId: targetId, expectedHead,
        name: (isObj(draft.definition) && typeof draft.definition.name === "string" && draft.definition.name) || classDisplayName(cls, "分类 #" + targetId),
        reason: typeof draft.rationale === "string" ? draft.rationale : "", draftId
      });
      return;
    }
    if (draft.kind === "restore") {
      const targetId = asPos(draft.target_class_id);
      const sourceVersion = asPos(draft.restore_from_version);
      if (targetId === null || sourceVersion === null) { showError("恢复草案缺少目标分类或来源版本，请让管家重新生成。"); return; }
      state.review = freshReview();
      await runRestorePreview({
        classId: targetId, sourceVersion, draftId,
        expectedHead: asNonNeg(draft.base_version) ?? undefined
      });
      return;
    }
    showError("这份草案的类型暂不支持在页面中预览。");
  }
  function handleDraftLoad(index) {
    if (!state.open || state.schemaReady === false || state.previewBusy || state.submitBusy || state.repreviewBusy || state.catalogBusy) return;
    const draft = draftAt(index);
    if (!draft || draft.kind !== "publish") return;
    loadDraftToEditor(draft);
  }

  function onRootClick(event) {
    const rawTarget = event.target;
    const target = rawTarget && rawTarget.nodeType === 1 ? rawTarget : rawTarget && rawTarget.parentElement;
    const button = target && typeof target.closest === "function" ? target.closest("button[data-cls-action]") : null;
    if (!button || button.disabled || !root.contains(button)) return;
    const action = button.dataset.clsAction;
    if (action === "link-add" || action === "link-remove") { classificationExtras.click(button); return; }
    if (action === "retire-cancel") { closeRetireDialog(); return; }
    if (action === "retire-edit-reason") {
      const obj = state.retire;
      if (!obj || obj.busy || obj.submitting) return;
      obj.seq = ++retireCounter;
      obj.stage = "reason"; obj.data = null; obj.busy = false; obj.invalid = false; obj.error = "";
      renderRetireDialog("cls-retire-reason-input");
      return;
    }
    if (action === "retire-repreview") { retireRepreviewFor(state.retire); return; }
    if (action === "retire-submit") { submitRetire(); return; }
    if (action === "reload-scope") { reloadCurrentScope(); return; }
    if (action === "refresh-catalog") { manualRefresh(); return; }
    if (action === "toggle-settings") { toggleSettings(); return; }
    if (action === "revise") { reviseClass(asPos(button.dataset.classId)); return; }
    if (action === "retire-open") { openRetireForClass(asPos(button.dataset.classId)); return; }
    if (action === "history") { loadHistory(asPos(button.dataset.classId)); return; }
    if (action === "close-history") { closeHistory(); return; }
    if (action === "restore") { startRestoreFromHistory(asPos(button.dataset.classId), asPos(button.dataset.version)); return; }
    if (action === "draft-preview") { handleDraftPreview(asInt(button.dataset.draftIndex)); return; }
    if (action === "draft-load") { handleDraftLoad(asInt(button.dataset.draftIndex)); return; }
    if (action === "ref-add") { addReference(button.dataset.refKey); return; }
    if (action === "ref-remove") { removeReference(button.dataset.refKey, asInt(button.dataset.refIndex)); return; }
    if (action === "reset-editor") { resetEditorToNew(true); return; }
    if (action === "repreview") { reproviewCurrent(); return; }
    if (action === "submit-preview") { submitCurrentPreview(); return; }
  }

  function onRootInput(event) {
    const target = event.target;
    if (!target || target.nodeType !== 1) return;
    if (target.dataset.linkField && target.tagName !== "SELECT") { classificationExtras.change(target); return; }
    if (target.id === "cls-review-positive") { state.review.positive = target.value; syncPreviewControls(); return; }
    if (target.id === "cls-review-negative") { state.review.negative = target.value; syncPreviewControls(); return; }
    if (target.id === "cls-review-rationale") { state.review.rationale = target.value; return; }
    if (target.id === "cls-retire-reason-input" && state.retire) { state.retire.reason = target.value; return; }
    if (target.matches && target.matches("select[data-cls-ref-kind],select[data-cls-ref-select]")) return;
    if (target.id === "cls-f-refs" || target.id === "cls-f-exclude-ids" || target.id === "cls-f-json") {
      handleEditorMutation();
      if (target.id === "cls-f-json") classificationExtras.links();
      renderReferencePickers();
      return;
    }
    if (target.closest && target.closest("#cls-editor-form")) handleEditorMutation();
  }
  function onRootChange(event) {
    const target = event.target;
    if (!target || target.nodeType !== 1) return;
    if (target.dataset.linkField) { classificationExtras.change(target); return; }
    if (target.id === "cls-review-confirm") {
      if (state.preview && !state.preview.invalid && !state.previewBusy && !state.submitBusy) {
        state.review.confirmed = target.checked === true;
        syncPreviewControls();
      }
      return;
    }
    if (target.id === "cls-retire-reason-input" && state.retire) { state.retire.reason = target.value; return; }
    if (target.matches && target.matches("select[data-cls-ref-kind]")) {
      const key = referenceListKey(target.dataset.clsRefKind);
      renderReferenceNameSelect(key);
      setReferenceNote(key, "", false);
      syncReferenceControls();
      return;
    }
    if (target.matches && target.matches("select[data-cls-ref-select]")) {
      const key = referenceListKey(target.dataset.clsRefSelect);
      setReferenceNote(key, "", false);
      syncReferenceControls();
      return;
    }
    if (target.closest && target.closest("#cls-editor-form")) handleEditorMutation();
  }
  function onRootSubmit(event) {
    const form = event.target;
    if (!form || !form.id) return;
    if (form.id === "cls-editor-form") { event.preventDefault(); if (!state.submitBusy) runPublishPreview(); return; }
    if (form.id === "cls-retire-form") {
      event.preventDefault();
      const obj = state.retire;
      if (!obj || obj.busy || obj.submitting) return;
      const reasonInput = byId("cls-retire-reason-input");
      if (reasonInput) obj.reason = reasonInput.value;
      retirePreviewFor(obj);
    }
  }

  function init() {
    toggle.addEventListener("click", () => {
      if (state.open) closeWorkspace();
      else openWorkspace();
    });
    let launch = new URLSearchParams(location.search).get("classifications") === "1";
    function scopeChanged() {
      toggle.disabled = !selectedScope();
      if (toggle.disabled) return closeWorkspace();
      if (state.open) reloadCurrentScope();
      else if (launch) openWorkspace();
      launch = false;
    }
    scopeSelect.addEventListener("views:scope", scopeChanged);
    scopeChanged();
    root.addEventListener("click", onRootClick);
    root.addEventListener("input", onRootInput);
    root.addEventListener("change", onRootChange);
    root.addEventListener("submit", onRootSubmit);
  }
  init();
})();
