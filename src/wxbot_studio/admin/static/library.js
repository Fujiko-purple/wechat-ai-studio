// Search and reader navigation stay in this tab. Only opaque paths go in browser history.
(() => {
  "use strict";
  const root = document.querySelector("[data-library]");
  if (!root) return;
  const one = selector => root.querySelector(selector);
  const list = one("[data-search]");
  const originalTitle = document.title;
  const formData = () => Object.fromEntries(new FormData(one("[data-search]")));
  let timer, revision = 0, font = 1, reading = false;
  let lastList, anchor, listScroll = 0;
  let depth = 0;
  const where = location.pathname;
  const parse = html => new DOMParser().parseFromString(html, "text/html");

  function display() {
    const focus = one("[data-focus]");
    document.body.classList.toggle("library-reading", !!focus && reading);
    if (focus) {
      focus.setAttribute("aria-pressed", reading);
      focus.textContent = reading ? "退出专注" : "专注阅读";
      one(".library-text").dataset.size = String(font);
      one('[data-font="-1"]').disabled = font === 0;
      one('[data-font="1"]').disabled = font === 3;
    }
  }

  async function search(page = "1", turnPage = false) {
    clearTimeout(timer);
    const id = ++revision;
    const form = one("[data-search]");
    const results = one("[data-results]");
    const focusedSort = document.activeElement === one("[data-sort]");
    const status = one("[data-error]");
    const params = {...formData(), page, sort: one("[data-sort]")?.value ?? form.elements.sort.value};
    status.hidden = true;
    results.setAttribute("aria-busy", "true");
    try {
      const html = await window.AdminUI.api(form.dataset.search, {method:"POST", json:params});
      if (id !== revision) return;
      const doc = parse(html);
      const replacement = doc.querySelector("[data-results]");
      if (!replacement) throw Error();
      results.replaceWith(replacement);
      display();
      if (turnPage) {
        form.scrollIntoView({block:"start"});
        one("[data-results] a")?.focus({preventScroll:true});
      }
      if (focusedSort) one("[data-sort]")?.focus({preventScroll:true});
    } catch {
      if (id !== revision) return;
      results.removeAttribute("aria-busy");
      status.hidden = false;
      status.textContent = "搜索失败，仍显示上一次结果。请重试或刷新页面。";
    }
  }

  // Keep the last list in memory while reading, so back restores filters, scroll and focus.
  async function open(url, push, targetDepth) {
    clearTimeout(timer);
    const id = ++revision;
    if (targetDepth === 0 && lastList) {
      root.replaceChildren(lastList);
      lastList = null;
      document.title = originalTitle;
      depth = 0;
      reading = false;
      display();
      window.scrollTo(0, listScroll);
      anchor?.focus({preventScroll:true});
      return;
    }
    try {
      const html = await window.AdminUI.api(url);
      if (id !== revision) return;
      const doc = parse(html);
      const detail = doc.querySelector("[data-library]");
      if (!detail || detail.dataset.library !== root.dataset.library) throw Error();
      if (list && !depth) {
        listScroll = window.scrollY;
        lastList = document.createDocumentFragment();
        lastList.append(...root.childNodes);
      }
      if (push) history.pushState({depth:targetDepth}, "", url);
      depth = targetDepth;
      root.replaceChildren(...detail.childNodes);
      document.title = doc.title;
      display();
      const chapter = one('.library-chapters [aria-current="page"]');
      if (chapter) chapter.parentElement.scrollTop = chapter.offsetTop - chapter.parentElement.offsetTop - 90;
      if (one("#passage")) one("#passage").scrollIntoView({block:"center"});
      else window.scrollTo(0, 0);
      document.querySelector("#content")?.focus({preventScroll:true});
    } catch {
      if (id === revision) location.assign(url);
    }
  }

  root.addEventListener("submit", e => {
    if (!e.target.matches("[data-search]")) return;
    e.preventDefault();
    search();
  });
  root.addEventListener("input", e => {
    if (!e.target.matches('[name="q"]') || e.isComposing) return;
    clearTimeout(timer);
    timer = setTimeout(search, 250);
  });
  root.addEventListener("change", e => {
    if (e.target.matches("select")) search();
  });
  root.addEventListener("click", e => {
    const b = e.target.closest("button,a");
    if (!b || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
    if (b.matches("[data-open]")) {
      if (one('[aria-busy="true"]')) return;
      e.preventDefault();
      if (depth === 0) anchor = b;
      open(b.href, true, depth + 1);
    }
    if (b.matches("[data-back]") && lastList && depth > 0) {
      e.preventDefault();
      history.go(-depth);
    }
    if (b.hasAttribute("data-kind")) {
      const kind = b.dataset.kind;
      for (const facet of root.querySelectorAll("[data-kind]")) facet.setAttribute("aria-pressed", facet === b);
      one('[name="kind"]').value = kind;
      root.querySelectorAll('[data-legacy]').forEach(input=>input.remove());
      const category = one('select[name="category"]');
      category.value = "";
      category.hidden = category.disabled = !["", "entity", "meme"].includes(kind);
      search();
    }
    if (b.dataset.page) search(b.dataset.page, true);
    if (b.dataset.font) {
      font = Math.max(0, Math.min(3, font + Number(b.dataset.font)));
      display();
    }
    if (b.matches("[data-focus]")) {
      reading = !reading;
      display();
    }
    if (b.matches("[data-toc]")) {
      b.setAttribute("aria-expanded", one(".library-reader").classList.toggle("show-toc"));
      one('.library-chapters [aria-current="page"]')?.scrollIntoView({block:"nearest"});
    }
  });
  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey ||
        document.querySelector("dialog[open]") || e.target.closest("input,textarea,select,[contenteditable=true]")) return;
    if (e.key === "/" && one('[name="q"]')) {
      e.preventDefault();
      one('[name="q"]').focus();
    }
    if (e.key === "Escape" && reading) {
      reading = false;
      display();
    }
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      const link = one(e.key === "ArrowLeft" ? '[rel="prev"]' : '[rel="next"]');
      if (link) {
        e.preventDefault();
        link.click();
      }
    }
  });
  window.addEventListener("popstate", event => {
    if (!event.state?.depth && !lastList && location.pathname === where && list) return;
    open(location.href, false, event.state?.depth || 0);
  });
  display();
})();
