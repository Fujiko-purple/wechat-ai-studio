// admin.js · 零构建管理台的前端薄层（无框架、无 CDN）
// 公共导航、快捷查找、带 CSRF 的请求和表格排序。

(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  // 写接口一律带 X-CSRF-Token（与 Cookie 双提交，见 admin/security.py）。
  async function api(path, options) {
    var opts = options || {};
    var headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
    var method = (opts.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD") {
      headers["X-CSRF-Token"] = csrfToken();
      if (opts.json !== undefined) {
        headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(opts.json);
      }
    }
    var response = await fetch(path, {
      method: method,
      headers: headers,
      body: opts.body,
      credentials: "same-origin"
    });
    var type = response.headers.get("content-type") || "";
    var payload = type.indexOf("application/json") >= 0
      ? await response.json()
      : await response.text();
    if (!response.ok) {
      var err = new Error("HTTP " + response.status);
      err.status = response.status;
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  // 点表头按列排序（纯文本 + 数字感知；不引第三方）。
  function sortableTables(root) {
    (root || document).querySelectorAll("table[data-sortable]").forEach(function (table) {
      Array.prototype.forEach.call(table.querySelectorAll("thead th"), function (th, index) {
        th.tabIndex = 0;
        th.addEventListener("keydown", function (event) {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            th.click();
          }
        });
        th.addEventListener("click", function () {
          var tbody = table.tBodies[0];
          if (!tbody) return;
          var rows = Array.prototype.slice.call(tbody.rows);
          var ascending = th.dataset.order !== "asc";
          rows.sort(function (a, b) {
            var left = (a.cells[index] || {}).textContent || "";
            var right = (b.cells[index] || {}).textContent || "";
            var ln = parseFloat(left.replace(/[^0-9.\-]/g, ""));
            var rn = parseFloat(right.replace(/[^0-9.\-]/g, ""));
            var result = (!isNaN(ln) && !isNaN(rn))
              ? ln - rn
              : left.trim().localeCompare(right.trim(), "zh-CN");
            return ascending ? result : -result;
          });
          rows.forEach(function (row) { tbody.appendChild(row); });
          Array.prototype.forEach.call(table.querySelectorAll("thead th"), function (other) {
            delete other.dataset.order;
            other.removeAttribute("aria-sort");
          });
          th.dataset.order = ascending ? "asc" : "desc";
          th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
        });
      });
    });
  }

  const one = selector => document.querySelector(selector);
  const sidebar = one("#sidebar");
  const menu = one("#menu-toggle");
  const guide = one("#guide");
  const jump = one("#jump");
  const input = one("#jump-field");
  const results = one("#jump-results");
  const links = one("#jump-links");
  const workspace = document.body.classList.contains("workspace") || !!one("#viewer:not([data-example]), #scope, #records-app, #reorg-page");
  const narrow = matchMedia("(max-width: 1080px)");
  const collapse = one("#collapse-nav");
  const frame = one(".frame");
  let scope = null;
  let selected = 0;
  let sequence = 0;
  let timer;

  function drawer(open) {
    if (!sidebar) return;
    const wasOpen = document.body.classList.contains("drawer");
    document.body.classList.toggle("drawer", open);
    menu.setAttribute("aria-expanded", String(open));
    one("#veil").hidden = !open;
    frame.inert = open;
    if (open) (sidebar.querySelector("[aria-current]") || sidebar.querySelector("a")).focus();
    else if (wasOpen && narrow.matches) menu.focus();
  }

  function compact(value) {
    document.body.classList.toggle("compact", value);
    collapse.setAttribute("aria-expanded", String(!value));
    collapse.title = value ? "展开侧栏" : "收起侧栏";
    collapse.setAttribute("aria-label", collapse.title);
    try { localStorage.setItem("studio.compact", value ? "1" : "0"); } catch {}
  }

  function setScope(account, room) {
    scope = (Number.isSafeInteger(account) && account > 0 && Number.isSafeInteger(room) && room > 0)
      ? {account, room} : null;
    // A different tab can change the last-used room. Keep links attached to
    // the room the operator actually sees, including links opened in new tabs.
    const accountKey = Number.isSafeInteger(account) && account > 0 ? "?account=" + account : "";
    const groupKey = scope ? accountKey + "&room=" + room : "";
    for (const a of document.querySelectorAll("a.nav-link,a.brand,a[data-scope-link]")) {
      if (a.hasAttribute("data-scope-link")) {
        const u=new URL(a.href);
        u.searchParams.delete("account");
        u.searchParams.delete("room");
        if (scope) {
          u.searchParams.set("account",account);
          u.searchParams.set("room",room);
        }
        a.href=u.pathname+u.search+u.hash;
        continue;
      }
      if (["/studio","/rooms","/views","/records","/reorganize","/govern","/originals"].includes(a.pathname)) {
        a.setAttribute("href", a.pathname + groupKey + a.hash);
      } else if (a.pathname === "/media" || a.pathname === "/assistant") {
        a.setAttribute("href", a.pathname + accountKey + a.hash);
      }
    }
    if (jump.open) jump.close();
    clearSearch();
  }

  function clearSearch() {
    ++sequence;
    clearTimeout(timer);
    input.value = "";
    results.replaceChildren();
    links.replaceChildren();
  }

  function highlight(index, scroll) {
    const items = jump.querySelectorAll(".jump-option");
    if (!items.length) return;
    selected = (index + items.length) % items.length;
    items.forEach((item, i) => item.classList.toggle("selected", i === selected));
    if (scroll) items[selected].scrollIntoView({block:"nearest"});
  }

  function caption(parent, text) {
    const el = document.createElement("small");
    el.textContent = text;
    parent.append(el);
  }

  function option(parent, href, label, hint, symbol) {
    const el = document.createElement("a");
    el.className = "jump-option";
    el.href = href;
    const name = document.createElement("span");
    name.textContent = label;
    el.append(symbol.cloneNode(true), name);
    caption(el, hint);
    el.addEventListener("click", () => jump.close());
    el.addEventListener("pointermove", () => {
      const index = [...jump.querySelectorAll(".jump-option")].indexOf(el);
      if (index !== selected) highlight(index, false);
    });
    parent.append(el);
  }

  const terms = {
    "上下文":"回复记录 语境 提问 原文 追踪 历史",
    "最近消息":"群聊管理 群友 新消息 观察 同步",
    "运行日志":"执行记录 实时 控制台 终端 错误 异常 失败 日志",
    "用量统计":"token 模型消耗 请求数 统计",
    "模型与搜索":"模型调用链 备用 故障切换 服务商 provider 模型 公开搜索 规划 主回复",
    "人设与提示词":"提示 人设 角色 prompt 账号设置 留存 诊断 试聊",
    "管家整理":"知识管家 治理 新任务 agent 管家",
    "知识库":"地图 动态视图 分类 主题"
  };
  function find() {
    const ticket = ++sequence;
    clearTimeout(timer);
    const text = input.value.trim();
    results.replaceChildren();
    links.replaceChildren();
    const pages = [...document.querySelectorAll("a[data-nav-page]")].filter(a => {
      const title=a.textContent.trim();
      return (title+" "+(terms[title]||"")).toLowerCase().includes(text.toLowerCase());
    });
    if (pages.length) caption(links, "前往页面");
    pages.forEach(a => option(links, a.href, a.textContent.trim(), "", a.querySelector("svg")));
    highlight(0, false);
    if (!text) return;
    if (workspace && !scope) return caption(results, "请先选择账号和群");
    caption(results, "查找中…");
    timer = setTimeout(async () => {
      try {
        const data = await api(workspace ? "/api/studio/lookup" : "/api/directory", {
          method:"POST", json:{query:text, ...(workspace ? scope : {})}
        });
        if (ticket !== sequence || !jump.open) return;
        results.replaceChildren();
        caption(results, data.items.length ? "相关知识" : "未找到匹配的知识，试试别名或更短的关键词");
        for (const item of data.items) {
          const url = item.work ? "/bookshelf/" + item.work + (item.id !== item.work ? "?chapter=" + item.id : "") : "/wiki/" + item.id;
          const symbol = one(item.work ? '.nav-link[href="/views"] svg' : '.nav-link[href="/wiki"] svg');
          option(results, url, item.name, item.kind, symbol || one(".jump-input svg"));
        }
        highlight(0, false);
      } catch (error) {
        if (ticket !== sequence) return;
        results.replaceChildren();
        caption(results, error.payload?.error || "暂时无法查找，请刷新后重试");
      }
    }, 145);
  }

  function openJump() {
    drawer(false);
    jump.showModal();
    find();
    input.focus();
  }

  // Set the rail and hash route before first paint. Only geometry is saved,
  // never a group name, message or search string.
  function restoreNavigation() {
    if (!sidebar) return;
    const nav = sidebar.querySelector(".app-nav");
    let offset = 0;
    try {
      compact(localStorage.getItem("studio.compact") === "1");
      offset = Number(sessionStorage.getItem("studio.navScroll")) || 0;
    } catch {}
    const tab = location.hash.slice(1).split("/")[0];
    const attr = location.pathname === "/studio" ? "view" :
      location.pathname === "/assistant" ? "profile" : null;
    if (attr && attr==="view") {
      const links = [...nav.querySelectorAll("[data-" + attr + "]")];
      const current = links.find(a => a.dataset[attr] === tab) || links[0];
      if (current) {
        for (const link of links) {
          link.classList.toggle("is-active", link === current);
          if (link === current) link.setAttribute("aria-current", "page");
          else link.removeAttribute("aria-current");
        }
        one(".app-header h1").textContent = current.getAttribute("aria-label");
      }
    }
    if (nav.clientHeight) nav.scrollTop = offset;
    const remember = () => {
      if (nav.clientHeight) {
        try { sessionStorage.setItem("studio.navScroll", String(nav.scrollTop)); } catch {}
      }
    };
    window.addEventListener("pagehide", remember);
    nav.addEventListener("click", remember);
  }

  function prepare() {
    sortableTables(document);
    function revealSection() {
      if (location.hash === "#glossary" && one("#glossary")) one("#glossary").open = true;
    }
    revealSection();
    window.addEventListener("hashchange", revealSection);
    if (!sidebar) return;
    const revealActive = () => {
      const nav = sidebar.querySelector(".app-nav");
      const current = nav.querySelector("[aria-current]");
      if (!current || !nav.clientHeight) return;
      const a=current.getBoundingClientRect(), b=nav.getBoundingClientRect();
      // Only adjust the menu. scrollIntoView can also move the page being read.
      if (a.bottom > b.bottom) nav.scrollTop += a.bottom - b.bottom;
      else if (a.top < b.top) nav.scrollTop += a.top - b.top;
    };
    const revealRoomTab = () => {
      const tabs = one(".room-tabs"), active = tabs?.querySelector('[aria-current="page"]');
      if (active && tabs.scrollWidth > tabs.clientWidth) {
        const box=active.getBoundingClientRect(), frame=tabs.getBoundingClientRect();
        if(box.right>frame.right||box.left<frame.left) tabs.scrollLeft += box.left-frame.left-12;
      }
    };
    revealRoomTab();
    window.addEventListener("resize", revealRoomTab);
    revealActive();
    window.addEventListener("hashchange", revealActive);
    window.addEventListener("resize", revealActive);
    collapse.onclick = () => {compact(!document.body.classList.contains("compact"));revealActive();};
    menu.onclick = () => drawer(true);
    one("#veil").onclick = () => drawer(false);
    sidebar.onclick = e => {
      // The records and reorganization pickers live in the main form.
      // Release the mobile drawer's inert state before moving focus there.
      const label = e.target.closest("label.room[for]");
      if (e.target.closest("a") || label) drawer(false);
      if (label) document.getElementById(label.htmlFor)?.focus();
    };
    narrow.addEventListener("change", () => drawer(false));
    one("#skip").onclick = e => { e.preventDefault(); one("#content").focus(); };
    one("#help-toggle").onclick = () => guide.showModal();
    one("#jump-toggle").onclick = openJump;
    const settings=one("#console-settings");
    one("#open-settings").onclick=()=>{drawer(false);settings.showModal();};
    const tools=one("#kb-tools");
    if(tools){
      document.addEventListener("click",e=>{if(!tools.contains(e.target)||e.target.closest("a"))tools.open=false;});
      tools.addEventListener("keydown",e=>{
        if(e.key==="Escape"){tools.open=false;tools.querySelector("summary").focus();}
      });
    }
    function activateSection(){
      let link;
      if(location.pathname==="/rooms"){
        link=one(location.hash==="#members"?'[data-nav-page="members"]':'[data-nav-page="rooms"]');
      } else if(location.pathname==="/studio"){
        const page=location.hash.slice(1).split("/")[0];
        link=one('[data-nav-page="'+(page==="lab"?"views":page==="records"?"records":"home")+'"]');
      }
      if(!link)return;
      for(const a of sidebar.querySelectorAll(".app-nav a")){
        a.classList.toggle("is-active",a===link);
        if(a===link)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");
      }
    }
    activateSection();
    window.addEventListener("hashchange",activateSection);
    for (const dlg of [guide, jump, settings]) {
      dlg.addEventListener("click", event => {
        if (event.target.closest("[data-dismiss],a")) dlg.close();
        if (event.target !== dlg) return;
        const r = dlg.getBoundingClientRect();
        if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) dlg.close();
      });
    }
    jump.addEventListener("close", clearSearch);
    input.addEventListener("input", find);
    input.addEventListener("keydown", e => {
      if (e.isComposing) return;
      if(e.key==="Escape"){e.preventDefault();jump.close();return;}
      if (["ArrowDown","ArrowUp","Enter"].includes(e.key)) e.preventDefault();
      if (e.key === "ArrowDown") highlight(selected + 1, true);
      if (e.key === "ArrowUp") highlight(selected - 1, true);
      if (e.key === "Enter") jump.querySelector(".selected")?.click();
    });
    document.addEventListener("keydown", e => {
      if (e.isComposing || e.defaultPrevented || one("dialog[open]")) return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openJump();
      } else if (e.key === "Escape" && !one("#veil").hidden) {
        e.preventDefault();
        drawer(false);
      }
    }, true);
  }
  const offlineGovern = document.body.dataset.offlineGovern === "true";
  const titleSuffix = offlineGovern ? " · 离线治理 · AI Studio" : " · 示例助手 Studio";
  window.AdminUI = {api, csrfToken, sortableTables, drawer, setScope, offlineGovern, titleSuffix};
  restoreNavigation();
  document.addEventListener("DOMContentLoaded", prepare);
})();
