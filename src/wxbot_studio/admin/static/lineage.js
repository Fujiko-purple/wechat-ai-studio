// 仅使用管理台目录的只读 POST。来源列表的证据筛选和页码用于返回，查询文本留在当前页。
(() => {
  "use strict";

  const form = document.getElementById("lineage-find");
  const query = document.getElementById("lineage-query");
  const results = document.getElementById("lineage-results");
  const options = document.getElementById("lineage-options");
  const notice = document.getElementById("lineage-notice");
  let ticket = 0, timer, selected = -1;

  function reset(message = "") {
    clearTimeout(timer);
    ticket++;
    options.replaceChildren();
    selected = -1;
    notice.textContent = message;
    results.hidden = !message;
    query.setAttribute("aria-expanded", String(!results.hidden));
    query.removeAttribute("aria-activedescendant");
  }

  function url(id) {
    return "/lineage/" + id + "?evidence=" + form.dataset.evidence + "&page=" + form.dataset.page;
  }

  function highlight(index) {
    const links = [...options.children];
    if (!links.length) return;
    selected = (index + links.length) % links.length;
    links.forEach((link, i) => link.setAttribute("aria-selected", String(i === selected)));
    query.setAttribute("aria-activedescendant", links[selected].id);
    links[selected].scrollIntoView({block: "nearest"});
  }

  async function lookup(text, request) {
    try {
      const data = await window.AdminUI.api("/api/directory", {method: "POST", json: {query: text, source: "lineage"}});
      if (request !== ticket) return;
      for (const item of data.items) {
        if (!Number.isSafeInteger(item.id) || item.id <= 0) continue;
        const link = document.createElement("a");
        link.id = "lineage-option-" + item.id;
        link.href = url(item.id);
        link.setAttribute("role", "option");
        link.tabIndex = -1;
        const meta = document.createElement("small");
        meta.textContent = item.kind + " · #" + item.id;
        const title = document.createElement("span");
        title.textContent = item.name;
        link.append(title, meta);
        options.append(link);
      }
      notice.textContent = options.children.length
        ? "在用知识 · 最多显示 8 条，按 ↑ ↓ 选择，回车打开"
        : "未匹配到在用知识。已归档知识可输入 #知识编号直达。";
      highlight(0);
    } catch {
      if (request === ticket) reset("目录暂时不可用，请重试。");
    }
  }

  function search(immediate) {
    const text = query.value.trim();
    if (!text) return reset(immediate ? "输入在用知识名称或 #知识编号。" : "");
    if (text.startsWith("#")) {
      const id = text.slice(1);
      if (!/^[1-9]\d{0,18}$/.test(id) || BigInt(id) > 9223372036854775807n) {
        return reset("请输入有效的知识编号，例如 #123。");
      }
      if (immediate) location.assign(url(id));
      else reset("按回车直接查看知识 #" + id + " 的来源，含归档条目。");
      return;
    }
    reset("正在查找…");
    const request = ticket;
    timer = setTimeout(() => lookup(text, request), immediate ? 0 : 220);
  }

  query.addEventListener("input", event => event.isComposing ? reset() : search(false));
  query.addEventListener("compositionend", () => search(false));
  query.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Enter" && selected >= 0) {
      event.preventDefault();
      options.children[selected].click();
    }
    if (event.key === "Escape" && !results.hidden) {
      event.preventDefault();
      reset();
    }
    if ((event.key === "ArrowDown" || event.key === "ArrowUp") && options.children.length) {
      event.preventDefault();
      highlight(selected + (event.key === "ArrowDown" ? 1 : -1));
    }
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    search(true);
    query.focus();
  });
  document.addEventListener("pointerdown", event => { if (!form.contains(event.target)) reset(); });
  document.addEventListener("focusin", event => { if (!form.contains(event.target)) reset(); });
})();
