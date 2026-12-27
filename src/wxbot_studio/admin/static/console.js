// Data from models, imported traces and settings always enters the DOM as text.
(() => {
  "use strict";
  const $ = selector => document.querySelector(selector);
  const $$ = selector => Array.from(document.querySelectorAll(selector));
  const esc = value => String(value ?? "").replace(/[&<>"']/g, s => (
    {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[s]));
  const icon = id => `<svg class="icon" aria-hidden="true"><use href="#${id}"/></svg>`;
  const num = v => Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—";
  const ms = v => !Number.isFinite(v) ? "—" : v < 1000 ? v + " ms" : (v / 1000).toFixed(v < 10000 ? 2 : 1) + " 秒";
  const date = value => {
    if (value == null || value === "") return "时间未记录";
    const d = new Date(value);
    if (Number.isNaN(+d)) return "时间未记录";
    return d.toLocaleString("sv-SE", {timeZone:"Asia/Shanghai",hour12:false}).slice(0,19);
  };
  const request = (url, json) => AdminUI.api(url, {method:"POST", json}).catch(e => {
    const msg = e.status === 403 ? "当前会话已失效，请刷新页面后重试。" :
      typeof e.payload?.error === "string" ? e.payload.error : "连接失败，请核对 Studio 服务后重试。";
    e.message = msg;
    throw e;
  });
  let toastTimer;
  function toast(message) {
    const el = $(".console-toast");
    if (!el) return;
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.hidden = true, 3200);
  }
  function field(el, text) {
    el.textContent = text || "";
    el.hidden = !text;
  }
  function dialog(element) {
    const body = element.querySelector(".console-dialog-body");
    const footer = element.querySelector(".console-dialog-footer");
    const notice = element.querySelector(".dialog-feedback");
    const title = element.querySelector("h2");
    element.addEventListener("click", event => {
      if (event.target.closest("[data-close]")) element.close();
    });
    const show = (heading, html, controls = "") => {
      title.textContent = heading;
      body.innerHTML = html;
      body.scrollTop = 0;
      field(notice, "");
      footer.innerHTML = controls;
      footer.hidden = !controls;
      if (!element.open) element.showModal();
      else element.querySelector("[data-close]")?.focus({preventScroll:true});
    };
    return {show, body, notice, footer, element};
  }
  window.StudioConsole = {$, $$, esc, icon, num, ms, date, request, toast, field, dialog};
})();
