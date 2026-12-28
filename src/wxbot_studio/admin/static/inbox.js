// 审核页仅在确认后提交。单条与批量共用一个原生对话框，写入仍由服务端审批。
(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  // 单条操作用原始十进制 URL。批量回执和恢复协议使用 JSON 数字，必须可精确往返。
  const validId = value => typeof value === "string" && /^[1-9]\d{0,18}$/.test(value)
    && BigInt(value) <= 9223372036854775807n;
  const safeId = value => validId(value) && Number.isSafeInteger(Number(value));
  // 对齐首尾相同的部分，长文先显示改动附近；折叠区始终保留完整正文。
  function compare(panel) {
    const parts = [panel.querySelector(".review-before"), panel.querySelector(".review-after")];
    const texts = parts.map(p => Array.from((p.querySelector("details .review-text")
      || p.querySelector(".review-text")).textContent));
    const [oldText, newText] = texts;
    let left = 0;
    let right = 0;
    const size = Math.min(oldText.length, newText.length);
    while (left < size && oldText[left] === newText[left]) left++;
    if (left === size && oldText.length === newText.length) return;
    while (right < size - left && oldText.at(-1 - right) === newText.at(-1 - right)) right++;
    parts.forEach((p, index) => {
      const text = texts[index];
      const shortened = Boolean(p.querySelector("details"));
      const from = shortened ? Math.max(0, left - 50) : 0;
      const end = text.length - right;
      const to = shortened ? Math.min(end, left + 130) : end;
      const after = shortened ? Math.min(end + 50, text.length) : text.length;
      const highlight = document.createElement("mark");
      highlight.textContent = text.slice(left, to).join("") + (to < end ? "…" : "");
      p.querySelector(".review-text").replaceChildren(
        (from ? "…" : "") + text.slice(from, left).join(""),
        highlight, text.slice(end, after).join("") + (after < text.length ? "…" : "")
      );
    });
  }
  document.querySelectorAll(".review-change").forEach(compare);

  const sync = byId("review-sync");
  sync?.addEventListener("click", async () => {
    const notice = byId("review-sync-result");
    sync.disabled = true;
    notice.textContent = "正在核对来源和批准版本…";
    try {
      const result = await window.AdminUI.api("/inbox/" + sync.dataset.proposal + "/sync", {
        method: "POST", json: {confirm: true}
      });
      if (!result?.ok) throw new Error();
      location.reload();
    } catch (error) {
      notice.textContent = error?.payload?.message || "同步未确认，请刷新后核对。";
      sync.disabled = false;
    }
  });

  const dialog = byId("review-confirm");

  const approve = byId("inbox-approve");
  const reject = byId("inbox-reject");
  const restore = byId("inbox-restore");
  const batch = byId("inbox-approve-selected");
  const selectAll = byId("inbox-select-all");
  const boxes = Array.from(document.querySelectorAll('input[name="proposal"]'));
  const status = byId("inbox-action-status");
  const submit = byId("review-submit");
  const cancel = byId("review-cancel");
  const note = byId("review-note");
  let action;
  let busy = false;

  // 列表可能没有可操作项。查看、筛选与编号直达无需审批权限。
  const back = byId("review-back");
  if (back) back.hash = "proposal-" + back.dataset.focusId;
  const search = byId("inbox-filter");
  const visible = box => !box.disabled && !box.closest("tr").hidden;
  if (search) {
    const list = document.querySelector(".review-list");
    const rows = [...list.querySelectorAll("tbody tr")];
    const result = byId("inbox-matches");
    const open = byId("inbox-find").querySelector("button");
    const direct = () => /^#[1-9]\d{0,18}$/.test(search.value.trim());
    function filter() {
      const term = search.value.trim().toLowerCase();
      const byNumber = direct();
      let count = 0;
      for (const row of rows) {
        const match = byNumber ? row.querySelector(".review-subject").id === "proposal-" + term.slice(1)
          : row.textContent.toLowerCase().includes(term);
        row.hidden = !match;
        if (match) count++;
        else {
          const box = row.querySelector("input");
          if (box) box.checked = false;
        }
      }
      result.hidden = !term;
      result.textContent = byNumber ? "按回车可直接打开提案 " + term
        : count ? "本页匹配 " + count + " 条" : "本页没有匹配项，试试其他关键词或编号。";
      open.hidden = !byNumber;
      updateBatch();
    }
    search.addEventListener("input", filter);
    byId("inbox-find").addEventListener("submit", event => {
      event.preventDefault();
      if (direct()) {
        const id = search.value.trim().slice(1);
        if (!validId(id)) {
          result.textContent = "编号超出范围，请核对后再试。";
          return;
        }
        location.assign("/inbox/" + id + "?page=" + list.dataset.page + "&view=" + list.dataset.view);
      } else {
        const shown = rows.filter(row => !row.hidden);
        if (shown.length === 1) shown[0].querySelector(".review-subject").focus();
      }
    });
    for (const row of rows) {
      row.addEventListener("click", event => {
        if (event.target.closest("input,button,a,label") || window.getSelection()?.toString()) return;
        row.querySelector(".review-subject").click();
      });
    }
    if (search.value) filter();
  }
  if (!dialog) return;

  function updateBatch() {
    if (!batch) return;
    const available = boxes.filter(visible);
    const regular = available.filter(b => b.dataset.archive !== "true");
    const checked = regular.filter(b => b.checked).length;
    const archived = available.filter(b => b.checked && b.dataset.archive === "true").length;
    selectAll.checked = checked > 0 && checked === regular.length;
    selectAll.indeterminate = checked > 0 && checked < regular.length;
    selectAll.disabled = !regular.length;
    byId("inbox-selected-count").textContent = "已选 " + (checked+archived) + " 条" +
      (archived ? "，含归档 " + archived + " 条" : "");
    batch.disabled = (checked+archived) === 0;
  }

  if (batch) {
    selectAll.addEventListener("change", () => {
      for (const box of boxes) {
        if (visible(box) && box.dataset.archive !== "true") box.checked = selectAll.checked;
      }
      updateBatch();
    });
    boxes.forEach(b => b.addEventListener("change", updateBatch));
    updateBatch();
  }

  function confirmAction(kind, button) {
    if (busy || button.disabled) return;
    const many = kind === "batch";
    const decline = kind === "reject";
    const selected = many ? boxes.filter(b => b.checked && visible(b)) : [button];
    if (!selected.length) return;
    const ids = selected.map(b => many ? b.value : b.dataset.proposal);
    const undo = kind === "restore";
    const target = button.dataset.target, version = button.dataset.version;
    const blocked = !ids.every(validId) ? "提案编号无效，请刷新后核对。" :
      many && !ids.every(safeId) ? "所选提案含超出安全整数范围的编号。整批未提交，请打开详情逐条审核。" :
      undo && ![ids[0], target, version].every(safeId) ? "提案编号、知识编号或版本超出可恢复范围，未提交撤销。" : "";
    const withdrawals=selected.filter(b=>b.dataset.archive==="true").length;
    const archive=withdrawals===ids.length;
    const verb = decline ? "拒绝" : undo?"撤销归档":archive?"批准归档":"批准";
    note.hidden = undo || Boolean(blocked);
    byId("review-confirm").querySelector('label[for="review-note"]').hidden = note.hidden;
    byId("review-question").textContent = blocked ? "无法提交" : "确认" + verb + "这 " + ids.length + " 条提案？";
    byId("review-impact").textContent = blocked || (undo ?
      "恢复原条目并新增一个版本，保留归档和恢复记录。恢复后请核对索引。":
      many && withdrawals ? "其中 "+withdrawals+" 条知识将归档并退出常规检索。保留群聊原话和历史。各项独立生效，请核对以下范围。":
      archive?"本条将退出常规检索。原消息、出处与审计记录保留，可从这里恢复。":decline
      ? "只记录拒绝决定，保留现有知识。"
      : many ? "逐条写入以下范围。某项失败时，其他已批准项仍会生效。"
        : "将改动写入以下范围。请先核对证据和目标内容。");
    const items = byId("review-items");
    items.replaceChildren();
    for (const item of selected) {
      const li = document.createElement("li");
      li.textContent = many ? item.dataset.description : button.closest(".review-actions").dataset.description;
      items.append(li);
    }
    note.value = "";
    status.textContent = "";
    submit.textContent = "确认" + verb;
    submit.disabled = Boolean(blocked);
    action = blocked ? null : {ids, kind, target, version};
    dialog.showModal();
  }

  function renderBatch(data) {
    const panel = byId("inbox-batch-result");
    const {success, failed, conflict} = data.counts;
    const head = document.createElement("div");
    head.className = "review-feedback" + (failed || conflict ? " review-warning" : "");
    head.textContent = "批准 " + success + " 条 · 冲突 " + conflict + " 条 · 失败 " + failed + " 条";
    const refresh = document.createElement("a");
    refresh.href = location.pathname + location.search;
    refresh.textContent = "刷新列表";
    head.append(refresh);
    const list = document.createElement("ul");
    for (const item of data.items) {
      const li = document.createElement("li");
      const link = document.createElement("a");
      link.href = "/inbox/" + item.proposal_id;
      link.textContent = "提案 #" + item.proposal_id;
      li.append(link, "　" + (item.text || item.message || "结果未记录"));
      list.append(li);
      const box = boxes.find(b => b.value === String(item.proposal_id));
      if (!box) continue;
      box.checked = false;
      if (item.outcome === "success" || item.outcome === "conflict") {
        box.disabled = true;
        const badge = box.closest("tr").querySelector(".review-status");
        const ok = item.outcome === "success";
        badge.textContent = ok ? "已批准" : "冲突";
        badge.className = "review-status " + (ok ? "tag-approved" : "tag-conflict");
      }
    }
    panel.replaceChildren(head, list);
    if (data.dropped) panel.append("另有 " + data.dropped + " 条未处理。");
    updateBatch();
    panel.focus();
  }

  async function commit() {
    if (!action || busy) return;
    busy = true;
    cancel.disabled = submit.disabled = note.disabled = true;
    status.textContent = "正在提交…";
    const many = action.kind === "batch";
    const body = action.kind==="restore"?
      {confirm:true,target:Number(action.target),version:Number(action.version)}:
      {note: note.value.trim()};
    if (many) body.proposal_ids = action.ids.map(Number);
    const path = many ? "/inbox/approve" : "/inbox/" + action.ids[0] + "/" + action.kind;
    try {
      const result = await window.AdminUI.api(path, {method:"POST", json:body});
      if (many) {
        if (!result.counts || !Array.isArray(result.items)) throw new Error();
        dialog.close();
        renderBatch(result);
      } else {
        if (!result.redirect?.startsWith("/inbox")) throw new Error();
        if(action.kind==="approve"&&approve?.dataset.archive==="true"&&result.ok){
          location.reload();
          return;
        }
        const target = new URL(result.redirect, location.origin);
        if (action.kind==="approve" && result.ok) target.searchParams.set("reviewed",action.ids[0]);
        const back = new URL(byId("review-back").href);
        back.searchParams.forEach((value, key) => target.searchParams.set(key, value));
        window.location.assign(target);
        return;
      }
    } catch (err) {
      status.textContent = err?.payload?.message || "提交结果无法确认，请刷新核对状态后再试。";
    }
    busy = false;
    cancel.disabled = submit.disabled = note.disabled = false;
  }

  restore?.addEventListener("click",()=>confirmAction("restore",restore));
  approve?.addEventListener("click", () => confirmAction("approve", approve));
  reject?.addEventListener("click", () => confirmAction("reject", reject));
  batch?.addEventListener("click", () => confirmAction("batch", batch));
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", e => { if (busy) e.preventDefault(); });
  submit.addEventListener("click", commit);
  // 浏览器后退时不能沿用审批前的可操作状态。
  window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
})();
