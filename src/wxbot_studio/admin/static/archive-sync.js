// Discovery is read-only. Only a chosen source group may start a page loop.
window.mountArchiveSync = function (refreshRooms, viewRoom) {
  "use strict";
  const {$, esc, num, date, request, field} = StudioConsole;
  const summary = $("#as-summary"), list = $("#as-groups"), find = $("#as-find");
  const error = $("#as-error"), stop = $("#as-stop"), reload = $("#as-reload");
  const progress = $("#as-progress"), result = $("#as-result");
  const api = (action, body = {}) => request("/api/archive-sync/" + action, body);
  const action = {new:"同步历史", ready:"同步历史", partial:"继续同步", synced:"检查新增"};
  let groups = [], groupCount = 0, current = null, timer, loading = false;

  function describe(source) {
    $("#as-source").textContent = source.kind === "alpha" ? "本机读取服务" : "已授权的本地存档";
    $("#as-client").textContent = {running:"微信正在运行",stopped:"微信未运行"}[source.client] || "微信状态未知";
    const name = source.login_name ? "「" + source.login_name + "」" : "";
    const hint = {
      matched: "最近登录" + name + "与来源账号一致，无法确认当前在线。",
      recent: "最近登录" + name + "与来源账号一致，当前仅核对存档。",
      other: "最近登录与来源账号不同。请按下方来源账号核对群聊。",
    };
    $("#as-login").textContent = hint[source.login] || "无法确认微信登录账号，仍可按授权范围查看存档。";
    $("#as-login").classList.toggle("as-warn", source.login === "other");
  }

  function coverage(group) {
    if (!group.local_count) return "暂无本地消息";
    const start = date(group.first_ms).slice(0,10), end = date(group.last_ms).slice(0,10);
    const range = group.first_ms != null && group.last_ms != null ?
      " · " + start + (start === end ? "" : " 至 " + end) : "";
    return "本地 " + num(group.local_count) + " 条" + range;
  }

  function draw() {
    const query = find.value.trim().toLowerCase();
    list.innerHTML = groups.map((g, i) => {
      if (!(g.group_name + " " + g.account_name).toLowerCase().includes(query)) return "";
      const label = Object.hasOwn(action, g.state) ? action[g.state] : "";
      const when = g.synced_at ? " · 上次同步 " + date(g.synced_at).slice(5,16) : "";
      const disabled = current || loading ? "disabled" : "";
      return `<div class="as-row" data-index="${i}">
        <div><strong>${esc(g.group_name)}</strong> <small>${esc(g.account_name)}</small>
          <div class="as-info">${coverage(g)}${when}</div>
          ${g.reason || !label ? `<div class="as-warn">${esc(g.reason || "请核对群绑定")}</div>` : ""}
        </div>
        <div class="as-actions">
          ${g.room && g.account && label ? '<button class="text-link" data-archive>查看存档</button>' : ""}
          ${label ? `<button class="btn" data-sync ${disabled}>${label}</button>` : ""}
          ${g.state==="synced" ? `<button class="text-link" data-watch ${disabled}>每分钟同步</button>` : ""}
        </div>
      </div>`;
    }).join("");
    field($("#as-none"), list.children.length ? "" : query ? "没有匹配的群。" : "来源中没有可读取的群。");
  }

  function controls() {
    reload.disabled = Boolean(current || loading);
    list.querySelectorAll("[data-sync],[data-watch]").forEach(b => b.disabled = reload.disabled);
    stop.hidden = !current;
    stop.disabled = Boolean(current?.cancelled);
    stop.textContent = current?.cancelled ? "正在停止…" : "停止";
    if (current) {
      summary.textContent = (current.watch ? "每分钟同步 · 离开本页即停" : "同步中") + " · " + current.group.group_name;
    } else if (!loading) {
      summary.textContent = !groups.length && !error.hidden ? "来源不可用 · 查看详情" :
        "发现 " + num(groupCount) + " 个群 · 共 " + num(groups.length) + " 项";
    }
    const panel = $("#archive-sync");
    panel.classList.toggle("as-active", Boolean(current));
    panel.classList.toggle("as-problem", !error.hidden);
    panel.querySelector("summary").title = summary.textContent;
  }

  async function discover() {
    loading = true;
    controls();
    field(error, "");
    try {
      const source = await api("status");
      describe(source);
      groups = source.groups;
      groupCount = source.group_count;
      find.hidden = groups.length < 6;
      if (find.hidden) find.value = "";
      draw();
      return true;
    } catch (e) {
      groups = [];
      find.hidden = $("#as-none").hidden = true;
      list.replaceChildren();
      $("#as-source").textContent = "暂时无法读取来源";
      $("#as-client").textContent = $("#as-login").textContent = "";
      field(error, e.message);
      return false;
    } finally {
      loading = false;
      controls();
    }
  }

  function note(job, message) {
    progress.textContent = job.group.group_name + " · " + message;
    result.hidden = false;
  }

  function finish(job) {
    clearTimeout(timer);
    if (current !== job) return;
    current = null;
    controls();
  }

  async function run(job) {
    job.waiting = false;
    let added = 0, duplicates = 0, page, failure;
    field(error, "");
    note(job, job.watch ? "自动检查中，离开本页即停…" : "正在核对消息…");
    try {
      do {
        const previous = page?.cursor;
        page = await api("sync", {id:job.group.id});
        if (current !== job) return;
        if (page.more && previous != null && page.cursor <= previous)
          throw new Error("同步进度没有前进，请重新核对来源。");
        added += page.added;
        duplicates += page.duplicates;
        note(job, `新增 ${num(added)} 条 · 已有 ${num(duplicates)} 条`);
      } while (page.more && !job.cancelled);
    } catch (e) {
      failure = e.message;
    }
    // A page may have committed even if its HTTP response did not arrive.
    if (current !== job) return;
    const available = await discover();
    if (current !== job) return;
    try { await refreshRooms(added ? page : null); }
    catch { failure ||= "本地群列表更新失败，请刷新页面后核对存档。"; }
    if (current !== job) return;
    const updated = groups.find(g => g.id === job.group.id);
    const totals = `新增 ${num(added)} 条 · 已有 ${num(duplicates)} 条`;
    const title = failure ? "同步中断" : job.cancelled ? "已停止" : "本轮完成";
    const pending = page?.index_pending ? " · 全文索引待更新，请再次检查" : "";
    note(job, title + " · " + totals + pending);
    if (failure) field(error, failure);
    if (!job.watch || job.cancelled || failure || !available || updated?.state !== "synced" ||
        updated.account !== page.account || updated.room !== page.room) {
      if (job.watch && !job.cancelled && !failure && available)
        field(error, "账号、群或进度已变更，自动同步已停止。请重新核对。");
      finish(job);
      return;
    }
    note(job, totals + pending + " · 每分钟检查，离开本页即停");
    job.waiting = true;
    timer = setTimeout(() => { if (current === job) run(job); }, 60000);
  }

  stop.onclick = () => {
    if (!current) return;
    current.cancelled = true;
    if (current.waiting) {
      note(current, "已停止自动同步。");
      finish(current);
    } else {
      note(current, "当前批次处理完后停止。");
      controls();
    }
  };
  list.onclick = async event => {
    const button = event.target.closest("button");
    if (!button || button.disabled) return;
    const group = groups[Number(button.closest(".as-row").dataset.index)];
    if (button.hasAttribute("data-archive")) {
      try { await viewRoom(group.account, group.room); }
      catch (e) { field(error, e.message); }
      return;
    }
    if (loading || current) return;
    current = {group, watch:button.hasAttribute("data-watch")};
    controls();
    run(current);
  };
  window.addEventListener("pagehide", () => {
    if (current) {
      note(current, "已离开本页，同步停止。");
      finish(current);
    }
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted && !loading && !current) discover();
  });
  find.oninput = draw;
  reload.onclick = () => {
    if (loading || current) return;
    result.hidden = true;
    discover();
  };
  discover();
};
