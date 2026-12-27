"use strict";
// R3/F05-F06 编辑器竞态行为回归：在最小模拟 DOM 中运行真实 records.js / reorg.js。
// 不依赖浏览器、外网或真实库；AdminUI.api 由场景延迟可控的 Promise 替身驱动。
// 用法：node tests/admin/editor_races.js [场景名...]

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..", "..");
const STATIC_DIR = path.join(ROOT, "src", "wxbot_studio", "admin", "static");
const SOURCES = {
  reorg: fs.readFileSync(path.join(STATIC_DIR, "reorg.js"), "utf8"),
  records: fs.readFileSync(path.join(STATIC_DIR, "records.js"), "utf8"),
};

// ───────────────────────── 最小 DOM ─────────────────────────
const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);

class AssertionFailure extends Error {}
function fmt(value) {
  if (typeof value === "string") return JSON.stringify(value);
  try { return JSON.stringify(value); } catch (e) { return String(value); }
}
function assert(cond, msg) { if (!cond) throw new AssertionFailure(msg || "assertion failed"); }
function eq(actual, expected, msg) {
  if (actual !== expected) throw new AssertionFailure((msg || "值不相等") + "\n     expected: " + fmt(expected) + "\n     actual:   " + fmt(actual));
}
function canon(value) {
  if (Array.isArray(value)) return value.map(canon);
  if (value && typeof value === "object") { const out = {}; Object.keys(value).sort().forEach(k => { out[k] = canon(value[k]); }); return out; }
  return value;
}
function deepEq(actual, expected, msg) {
  const a = JSON.stringify(canon(actual)), e = JSON.stringify(canon(expected));
  if (a !== e) throw new AssertionFailure((msg || "结构不相等") + "\n     expected: " + JSON.stringify(expected) + "\n     actual:   " + JSON.stringify(actual));
}
function includes(haystack, needle, msg) {
  if (String(haystack).indexOf(needle) < 0) throw new AssertionFailure((msg || "文本缺失") + "：未找到 " + fmt(needle) + "\n     actual: " + fmt(String(haystack).slice(0, 900)));
}
function excludes(haystack, needle, msg) {
  if (String(haystack).indexOf(needle) >= 0) throw new AssertionFailure((msg || "不应出现") + "：出现 " + fmt(needle) + "\n     actual: " + fmt(String(haystack).slice(0, 900)));
}

function decodeEntities(text) {
  return String(text).replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&nbsp;/g, " ").replace(/&amp;/g, "&");
}
function encodeText(text) { return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
function camelToKebab(name) { return String(name).replace(/[A-Z]/g, m => "-" + m.toLowerCase()); }

function parseAttrs(text) {
  const out = [];
  const re = /([^\s=\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
  let m;
  while ((m = re.exec(text))) {
    const val = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : null;
    out.push([m[1], val]);
  }
  return out;
}

function parseHtml(doc, html) {
  const roots = [];
  const stack = [];
  const top = () => (stack.length ? stack[stack.length - 1] : null);
  let i = 0;
  const len = html.length;
  while (i < len) {
    if (html.startsWith("<!--", i)) { const end = html.indexOf("-->", i + 3); i = end < 0 ? len : end + 3; continue; }
    if (html[i] === "<" && (html[i + 1] === "!" || html[i + 1] === "?")) { const end = html.indexOf(">", i); i = end < 0 ? len : end + 1; continue; }
    if (html[i] === "<" && html[i + 1] === "/") {
      const end = html.indexOf(">", i); const name = html.slice(i + 2, end < 0 ? len : end).trim().toLowerCase(); i = end < 0 ? len : end + 1;
      for (let k = stack.length - 1; k >= 0; k--) { if (stack[k].tagName.toLowerCase() === name) { stack.length = k; break; } }
      continue;
    }
    if (html[i] === "<") {
      let j = i + 1, quote = null;
      while (j < len) { const ch = html[j]; if (quote) { if (ch === quote) quote = null; } else if (ch === '"' || ch === "'") { quote = ch; } else if (ch === ">") { break; } j++; }
      const rawInside = html.slice(i + 1, j).trim(); i = j + 1;
      const selfClose = /\/$/.test(rawInside); const inside = selfClose ? rawInside.slice(0, -1).trim() : rawInside;
      const m = /^([a-zA-Z][\w-]*)([\s\S]*)$/.exec(inside); if (!m) continue;
      const tag = m[1].toLowerCase(); const el = doc.createElement(tag);
      for (const [k, v] of parseAttrs(m[2])) el.setAttribute(k, v === null ? "" : decodeEntities(v));
      const parent = top();
      if (parent) parent.appendChild(el); else roots.push(el);
      if (!selfClose && !VOID_TAGS.has(tag)) stack.push(el);
      continue;
    }
    let next = html.indexOf("<", i); if (next < 0) next = len;
    const text = html.slice(i, next);
    if (text) { const parent = top(); if (parent) parent.appendChild(doc.createTextNode(decodeEntities(text))); else if (text.trim()) roots.push(doc.createTextNode(decodeEntities(text))); }
    i = next;
  }
  return roots;
}

function matchesSimple(el, selector) {
  let rest = selector.trim();
  if (!rest) return false;
  const tagMatch = /^([a-zA-Z][\w-]*)/.exec(rest);
  if (tagMatch) { if (el.tagName.toLowerCase() !== tagMatch[1].toLowerCase()) return false; rest = rest.slice(tagMatch[0].length); }
  while (rest.length) {
    if (rest[0] === "#") { const m = /^#([\w-]+)/.exec(rest); if (!m || el.getAttribute("id") !== m[1]) return false; rest = rest.slice(m[0].length); }
    else if (rest[0] === ".") { const m = /^\.([\w-]+)/.exec(rest); if (!m || !el.classList.contains(m[1])) return false; rest = rest.slice(m[0].length); }
    else if (rest[0] === "[") {
      const end = rest.indexOf("]"); if (end < 0) return false;
      const inside = rest.slice(1, end).trim();
      const m = /^([\w-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\]]*)))?$/.exec(inside); if (!m) return false;
      const name = m[1].toLowerCase();
      const val = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4].trim() : undefined;
      if (!el.hasAttribute(name)) return false;
      if (val !== undefined && el.getAttribute(name) !== String(val)) return false;
      rest = rest.slice(end + 1);
    }
    else if (rest.startsWith(":checked")) { if (!el.checked) return false; rest = rest.slice(8); }
    else return false;
  }
  return true;
}
function matchesSelector(el, selector) {
  return String(selector).split(",").some(part => matchesSimple(el, part));
}
function descendants(root) {
  const out = [];
  (function walk(node) { for (const child of node.childNodes) { if (child.nodeType === 1) { out.push(child); walk(child); } } })(root);
  return out;
}

class FakeText {
  constructor(doc, text) { this.ownerDocument = doc; this.nodeType = 3; this._text = String(text); this.parentNode = null; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
}

class FakeElement {
  constructor(doc, tag) {
    this.ownerDocument = doc; this.tagName = String(tag).toUpperCase(); this.nodeType = 1;
    this.attrs = new Map(); this.childNodes = []; this.parentNode = null; this.listeners = {};
    this._rawHtml = undefined; this._value = undefined; this._selected = false; this._checked = undefined; this._unmatched = false;
    this.onclick = null; this.onchange = null; this.oninput = null;
    const self = this;
    this.classList = {
      add(...names) { const set = new Set((self.getAttribute("class") || "").split(/\s+/).filter(Boolean)); names.forEach(n => set.add(n)); self.setAttribute("class", Array.from(set).join(" ")); },
      remove(...names) { const set = new Set((self.getAttribute("class") || "").split(/\s+/).filter(Boolean)); names.forEach(n => set.delete(n)); self.setAttribute("class", Array.from(set).join(" ")); },
      toggle(name, force) { const has = this.contains(name); const on = force === undefined ? !has : !!force; if (on) this.add(name); else this.remove(name); return on; },
      contains(name) { return (self.getAttribute("class") || "").split(/\s+/).includes(name); },
    };
    this.dataset = new Proxy({}, {
      get(_t, key) { if (typeof key !== "string") return undefined; const a = self.getAttribute("data-" + camelToKebab(key)); return a === null ? undefined : a; },
      set(_t, key, val) { self.setAttribute("data-" + camelToKebab(key), String(val)); return true; },
      deleteProperty(_t, key) { self.removeAttribute("data-" + camelToKebab(key)); return true; },
      has(_t, key) { return self.hasAttribute("data-" + camelToKebab(key)); },
    });
  }
  get id() { return this.getAttribute("id") || ""; }
  set id(v) { this.setAttribute("id", v); }
  get className() { return this.getAttribute("class") || ""; }
  set className(v) { this.setAttribute("class", v); }
  get type() { return this.getAttribute("type") || ""; }
  set type(v) { this.setAttribute("type", v); }
  get href() { return this.getAttribute("href") || ""; }
  set href(v) { this.setAttribute("href", v); }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(v) { if (v) this.setAttribute("hidden", ""); else this.removeAttribute("hidden"); }
  get disabled() { return this.hasAttribute("disabled"); }
  set disabled(v) { if (v) this.setAttribute("disabled", ""); else this.removeAttribute("disabled"); }
  get checked() { if (this.tagName !== "INPUT") return undefined; return this._checked !== undefined ? this._checked : this.hasAttribute("checked"); }
  set checked(v) { this._checked = !!v; if (this._checked) this.attrs.set("checked", ""); else this.attrs.delete("checked"); }
  get selected() { return this._selected; }
  set selected(v) { this._selected = !!v; }
  get options() { return this.childNodes.filter(n => n.nodeType === 1 && n.tagName === "OPTION"); }
  get value() {
    if (this.tagName === "SELECT") {
      if (this._unmatched) return "";
      const opts = this.options;
      let sel = opts.find(o => o._selected === true);
      if (!sel) sel = opts[0];
      return sel ? sel.value : "";
    }
    if (this.tagName === "OPTION") { const v = this.getAttribute("value"); return v === null ? this.textContent : v; }
    if (this.tagName === "TEXTAREA") return this._value !== undefined ? this._value : this.textContent;
    return this._value !== undefined ? this._value : (this.getAttribute("value") || "");
  }
  set value(v) {
    if (this.tagName === "SELECT") {
      const opts = this.options; let hit = false;
      for (const o of opts) { if (o.value === String(v)) { o._selected = true; hit = true; } else { o._selected = false; } }
      this._unmatched = !hit;
      return;
    }
    if (this.tagName === "OPTION") { this.setAttribute("value", String(v)); return; }
    this._value = String(v);
  }
  getAttribute(name) { const v = this.attrs.get(String(name).toLowerCase()); return v === undefined ? null : v; }
  setAttribute(name, value) {
    name = String(name).toLowerCase(); const text = String(value);
    this.attrs.set(name, text);
    if (name === "checked") this._checked = true;
    if (name === "selected") this._selected = true;
  }
  removeAttribute(name) { name = String(name).toLowerCase(); this.attrs.delete(name); if (name === "checked") this._checked = false; if (name === "selected") this._selected = false; }
  hasAttribute(name) { return this.attrs.has(String(name).toLowerCase()); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(""); }
  set textContent(v) { this.replaceChildren(); this._rawHtml = undefined; if (String(v) !== "") this.appendChild(new FakeText(this.ownerDocument, String(v))); }
  get innerHTML() {
    if (this._rawHtml !== undefined) return this._rawHtml;
    return this.childNodes.map(n => n.nodeType === 3 ? encodeText(n.textContent) : n.outerHTML).join("");
  }
  set innerHTML(html) {
    for (const c of this.childNodes) if (c.nodeType === 1) c.parentNode = null;
    this.childNodes = [];
    const nodes = parseHtml(this.ownerDocument, String(html));
    for (const node of nodes) { node.parentNode = this; this.childNodes.push(node); }
    this._rawHtml = String(html);
  }
  get outerHTML() { return "<" + this.tagName.toLowerCase() + ">" + this.innerHTML + "</" + this.tagName.toLowerCase() + ">"; }
  appendChild(node) {
    if (!(node instanceof FakeElement) && !(node instanceof FakeText)) node = new FakeText(this.ownerDocument, String(node));
    if (node.parentNode && node.parentNode.childNodes) { const idx = node.parentNode.childNodes.indexOf(node); if (idx >= 0) node.parentNode.childNodes.splice(idx, 1); }
    node.parentNode = this; this.childNodes.push(node); this._rawHtml = undefined;
    if (this.tagName === "SELECT" && node.tagName === "OPTION") this._unmatched = false;
    return node;
  }
  append(...nodes) { for (const node of nodes) this.appendChild(node); }
  remove() { if (this.parentNode && this.parentNode.childNodes) { const idx = this.parentNode.childNodes.indexOf(this); if (idx >= 0) this.parentNode.childNodes.splice(idx, 1); } this.parentNode = null; }
  replaceChildren(...nodes) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = []; this._rawHtml = undefined; this._unmatched = false;
    for (const node of nodes) this.appendChild(node);
  }
  insertAdjacentHTML(position, html) {
    const nodes = parseHtml(this.ownerDocument, String(html));
    if (position === "beforebegin" && this.parentNode) {
      const idx = this.parentNode.childNodes.indexOf(this);
      for (const node of nodes) { node.parentNode = this.parentNode; this.parentNode.childNodes.splice(idx, 0, node); }
      this.parentNode._rawHtml = undefined;
      return;
    }
    for (const node of nodes) this.appendChild(node);
  }
  add(node) { this.appendChild(node); }
  matches(sel) { return matchesSelector(this, sel); }
  closest(sel) { let node = this; while (node && node.nodeType === 1) { if (node.matches(sel)) return node; node = node.parentNode; } return null; }
  querySelectorAll(sel) { return descendants(this).filter(el => matchesSelector(el, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) { const arr = this.listeners[type] || []; const i = arr.indexOf(fn); if (i >= 0) arr.splice(i, 1); }
  setAttributeNS(_ns, name, value) { this.setAttribute(name, value); }
  focus() {}
  blur() {}
  scrollIntoView() {}
  dispatchEvent(ev) {
    if (!ev.target) ev.target = this;
    let node = this;
    while (node) {
      ev.currentTarget = node;
      const prop = node["on" + ev.type];
      if (typeof prop === "function") prop.call(node, ev);
      if (node.listeners && node.listeners[ev.type]) { for (const fn of node.listeners[ev.type].slice()) fn.call(node, ev); }
      if (ev.cancelBubble || ev.bubbles === false) break;
      if (node.parentNode) node = node.parentNode;
      else if (node.ownerDocument && node !== node.ownerDocument) node = node.ownerDocument;
      else break;
    }
    return !ev.defaultPrevented;
  }
}

class FakeDocument {
  constructor(html) {
    this.nodeType = 9; this.listeners = {}; this.readyState = "complete";
    this.body = this.createElement("body");
    this.body.parentNode = this;
    for (const node of parseHtml(this, html)) { node.parentNode = this.body; this.body.childNodes.push(node); }
    this.body._rawHtml = html;
  }
  createElement(tag) { return new FakeElement(this, tag); }
  createTextNode(text) { return new FakeText(this, text); }
  getElementById(id) { return descendants(this.body).find(el => el.getAttribute("id") === String(id)) || null; }
  querySelectorAll(sel) { return descendants(this.body).filter(el => matchesSelector(el, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) { const arr = this.listeners[type] || []; const i = arr.indexOf(fn); if (i >= 0) arr.splice(i, 1); }
  dispatchEvent(ev) {
    ev.currentTarget = this;
    if (this.listeners && this.listeners[ev.type]) { for (const fn of this.listeners[ev.type].slice()) fn.call(this, ev); }
    return !ev.defaultPrevented;
  }
}

// ───────────────────────── 场景基础 ─────────────────────────
function makeStorage(initial) { const map = new Map(Object.entries(initial || {})); return { getItem(k) { return map.has(String(k)) ? map.get(String(k)) : null; }, setItem(k, v) { map.set(String(k), String(v)); }, removeItem(k) { map.delete(String(k)); }, clear() { map.clear(); }, dump() { return Object.fromEntries(map); } }; }

function makeApi() {
  const calls = [];
  function api(url, opts) {
    opts = opts || {};
    let resolveFn, rejectFn;
    const promise = new Promise((resolve, reject) => { resolveFn = resolve; rejectFn = reject; });
    const rec = {
      path: url, method: opts.method || "GET",
      body: opts.json === undefined ? undefined : JSON.parse(JSON.stringify(opts.json)),
      settled: false,
      resolve(value) { if (rec.settled) throw new Error("测试替身重复 resolve：" + url); rec.settled = true; resolveFn(value); },
      reject(err) { if (rec.settled) throw new Error("测试替身重复 reject：" + url); rec.settled = true; rejectFn(err); },
    };
    calls.push(rec);
    return promise;
  }
  return { api, calls };
}
function httpError(status, payload) {
  const err = new Error("HTTP " + status); err.status = status; err.payload = payload || {}; return err;
}
async function flush(rounds) {
  const n = rounds || 10;
  for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve));
}
function pendingCalls(scene, suffix) { return scene.calls.filter(c => !c.settled && c.path.endsWith(suffix)); }
function pendingOne(scene, suffix) {
  const list = pendingCalls(scene, suffix);
  if (list.length !== 1) throw new AssertionFailure("期望恰有 1 个在途请求 " + suffix + "，实际 " + list.length + "；全部调用：" + fmt(scene.calls.map(c => ({ path: c.path, settled: c.settled, body: c.body }))));
  return list[0];
}
function pendingLast(scene, suffix) {
  const list = pendingCalls(scene, suffix);
  if (!list.length) throw new AssertionFailure("没有在途请求 " + suffix + "；全部调用：" + fmt(scene.calls.map(c => ({ path: c.path, settled: c.settled, body: c.body }))));
  return list[list.length - 1];
}
function callsTo(scene, suffix) { return scene.calls.filter(c => c.path.endsWith(suffix)); }
function click(el) { if (!el) throw new AssertionFailure("要点击的元素不存在"); el.dispatchEvent({ type: "click", bubbles: true, cancelable: true }); }
function setInput(el, value) { if (!el) throw new AssertionFailure("要编辑的元素不存在"); el.value = String(value); el.dispatchEvent({ type: "input", bubbles: true }); }
function setSelect(el, value) { if (!el) throw new AssertionFailure("要切换的控件不存在"); el.value = String(value); el.dispatchEvent({ type: "change", bubbles: true }); }
function findButtonByText(root, text) {
  const list = descendants(root).filter(el => el.tagName === "BUTTON" && el.textContent.indexOf(text) >= 0);
  if (!list.length) throw new AssertionFailure("找不到按钮：" + text + "；现有按钮：" + fmt(descendants(root).filter(el => el.tagName === "BUTTON").map(b => ({ text: b.textContent, attrs: Object.fromEntries(b.attrs) }))));
  return list[0];
}

// ───────────────────────── 静态页面夹具 ─────────────────────────
const REORG_HTML = "<div id=\"reorg-page\" class=\"reorg-page\">\n  <button class=\"btn\" type=\"button\" id=\"reorg-refresh\">刷新变更集</button>\n  <div class=\"panel reorg-scope\"><label for=\"reorg-scope\">账号与群</label><select id=\"reorg-scope\" aria-label=\"选择账号与群\"></select><small id=\"reorg-scope-note\"></small></div>\n  <div id=\"reorg-error\" class=\"callout callout-error\" role=\"alert\" hidden></div>\n  <div id=\"reorg-status\" role=\"status\" aria-live=\"polite\"></div>\n  <section class=\"panel\"><h2>变更集计划</h2><input type=\"hidden\" id=\"reorg-draft-id\"><input type=\"hidden\" id=\"reorg-revision\">\n    <textarea id=\"reorg-plan\" spellcheck=\"false\" rows=\"20\"></textarea>\n    <div class=\"reorg-actions\"><button class=\"btn\" type=\"button\" id=\"reorg-preview\">预览影响</button><button class=\"btn\" type=\"button\" id=\"reorg-save\">保存草稿</button><button class=\"btn btn-primary\" type=\"button\" id=\"reorg-submit\" disabled>送交审核</button><button class=\"btn\" type=\"button\" id=\"reorg-abandon\" hidden>放弃草稿</button></div>\n    <pre id=\"reorg-preview-out\" class=\"reorg-pre\" tabindex=\"0\"></pre></section>\n  <section class=\"panel\"><h2>本范围变更集</h2><div id=\"reorg-list\"><p class=\"empty\">正在加载…</p></div></section>\n</div>";
const RECORDS_HTML = "<div class=\"records-app\" id=\"records-app\" data-initial-record=\"\">\n  <h2>字段与记录 <small id=\"scope-label\">正在加载账号与群…</small></h2>\n  <div class=\"records-scopebar\"><label for=\"records-scope\">账号与群</label><select id=\"records-scope\" aria-label=\"账号与群\" disabled></select><span id=\"records-schema-state\"></span><a href=\"/inbox?view=pending\" id=\"records-pending-link\">待审提案</a></div>\n  <div id=\"records-flash\" class=\"callout records-flash\" role=\"status\" aria-live=\"polite\" hidden></div>\n  <div class=\"records-tabs\" role=\"tablist\">\n    <button type=\"button\" role=\"tab\" class=\"records-tab is-active\" data-tab=\"records\" aria-selected=\"true\">通用记录</button>\n    <button type=\"button\" role=\"tab\" class=\"records-tab\" data-tab=\"templates\" aria-selected=\"false\">字段模板</button>\n    <button type=\"button\" role=\"tab\" class=\"records-tab\" data-tab=\"classes\" aria-selected=\"false\">分类合并与拆分</button>\n    <button type=\"button\" role=\"tab\" class=\"records-tab\" data-tab=\"pending\" aria-selected=\"false\">待审提案</button>\n  </div>\n  <section class=\"records-panel\" id=\"panel-records\" role=\"tabpanel\">\n    <input id=\"record-search\" type=\"search\"><select id=\"record-status-filter\"><option value=\"\">全部状态</option><option value=\"active\">有效</option><option value=\"archived\">已归档</option></select>\n    <button type=\"button\" class=\"btn btn-primary\" id=\"record-new\" disabled>新建记录提案</button>\n    <div id=\"record-list\"></div><div id=\"record-detail\"></div>\n  </section>\n  <section class=\"records-panel\" id=\"panel-templates\" role=\"tabpanel\" hidden>\n    <button type=\"button\" id=\"template-new\">新建模板提案</button><div id=\"template-list\"></div>\n    <div id=\"template-editor\"><h3 id=\"template-editor-title\">模板编辑</h3><div id=\"template-meta\"></div>\n      <textarea id=\"template-definition\" spellcheck=\"false\" rows=\"18\"></textarea>\n      <input id=\"template-rationale\" type=\"text\" maxlength=\"500\">\n      <button type=\"button\" id=\"template-preview\">预览发布影响</button><button type=\"button\" id=\"template-submit\" disabled>提交发布提案</button><button type=\"button\" id=\"template-retire\" hidden>停用模板</button><button type=\"button\" id=\"template-history-btn\" hidden>刷新历史</button>\n      <div id=\"template-preview-result\" hidden></div><div id=\"template-history\"></div>\n    </div>\n  </section>\n  <section class=\"records-panel\" id=\"panel-classes\" role=\"tabpanel\" hidden>\n    <div class=\"pane\"><select id=\"merge-target\"></select><div id=\"merge-sources\"></div><textarea id=\"merge-definition\"></textarea><input id=\"merge-rationale\" type=\"text\">\n      <button type=\"button\" id=\"merge-preview\">预览合并影响</button><button type=\"button\" id=\"merge-submit\" disabled>提交合并提案</button><div id=\"merge-result\" hidden></div></div>\n    <div class=\"pane\"><select id=\"split-source\"></select><select id=\"split-source-status\"><option value=\"retired\">停用</option><option value=\"active\">保持启用</option></select>\n      <textarea id=\"split-source-definition\"></textarea><textarea id=\"split-new-definitions\"></textarea><input id=\"split-rationale\" type=\"text\">\n      <button type=\"button\" id=\"split-preview\">预览拆分影响</button><button type=\"button\" id=\"split-submit\" disabled>提交拆分提案</button><div id=\"split-result\" hidden></div></div>\n    <div><select id=\"history-class\"></select><button type=\"button\" id=\"class-history-btn\">查看历史</button></div><div id=\"class-history\"></div>\n  </section>\n  <section class=\"records-panel\" id=\"panel-pending\" role=\"tabpanel\" hidden><div id=\"pending-list\"></div></section>\n</div>";

function createReorgScene(options) {
  options = options || {};
  const doc = new FakeDocument(REORG_HTML);
  doc.readyState = "complete";
  const { api, calls } = makeApi();
  const storage = makeStorage(options.storage);
  const confirms = [];
  const confirmAnswer = { value: true };
  const window = { AdminUI: { api }, confirm(question) { confirms.push(question); return options.confirm ? options.confirm(question) : confirmAnswer.value; } };
  class Option {
    constructor(text, value) {
      const el = doc.createElement("option");
      el.textContent = text === undefined ? "" : String(text);
      el.value = value === undefined ? (text === undefined ? "" : String(text)) : String(value);
      return el;
    }
  }
  const sandbox = {
    window, AdminUI: window.AdminUI, document: doc, localStorage: storage, Option, location: { search: "" }, history: { replaceState() {} },
    confirm: window.confirm, console, setTimeout, clearTimeout, setImmediate, URLSearchParams, Promise,
  };
  const context = vm.createContext(sandbox);
  vm.runInContext(SOURCES.reorg, context, { filename: "reorg.js" });
  return { kind: "reorg", doc, calls, storage, confirms, confirmAnswer, window, context };
}

function createRecordsScene(options) {
  options = options || {};
  const doc = new FakeDocument(RECORDS_HTML);
  doc.readyState = "complete";
  const { api, calls } = makeApi();
  const storage = makeStorage(options.storage);
  const confirms = []; const replaced = [];
  const window = { AdminUI: { api }, confirm(question) { confirms.push(question); return true; } };
  const sandbox = {
    window, document: doc, localStorage: storage, location: { search: options.search || "" },
    history: { replaceState(state, title, url) { replaced.push(url); } },
    confirm: window.confirm, console, setTimeout, clearTimeout, setImmediate, URLSearchParams, Promise,
  };
  const context = vm.createContext(sandbox);
  vm.runInContext(SOURCES.records, context, { filename: "records.js" });
  return { kind: "records", doc, calls, storage, confirms, replaced, window, context };
}

function reorgSnapshot(scene) {
  const g = id => scene.doc.getElementById(id);
  return {
    scope: g("reorg-scope").value, plan: g("reorg-plan").value, draft: g("reorg-draft-id").value, rev: g("reorg-revision").value,
    out: g("reorg-preview-out").textContent, outHidden: g("reorg-preview-out").hidden, outStale: g("reorg-preview-out").dataset.stale || "", status: g("reorg-status").textContent,
    errorHidden: g("reorg-error").hidden, error: g("reorg-error").textContent,
    submitDisabled: g("reorg-submit").disabled, abandonHidden: g("reorg-abandon").hidden, listText: g("reorg-list").textContent,
  };
}
function recordsSnapshot(scene) {
  const g = id => scene.doc.getElementById(id);
  const flash = g("records-flash");
  return {
    scope: g("records-scope").value, note: g("scope-label").textContent, list: g("record-list").textContent,
    detail: g("record-detail").textContent.slice(0, 300), flashHidden: flash.hidden, flash: flash.textContent,
    templateDefinition: g("template-definition").value, templatePreviewHidden: g("template-preview-result").hidden,
    templateSubmitDisabled: g("template-submit").disabled, templateHistory: g("template-history").textContent,
    mergeDefinition: g("merge-definition").value, mergeSubmitDisabled: g("merge-submit").disabled, mergeResultHidden: g("merge-result").hidden,
    splitSourceDefinition: g("split-source-definition").value, splitNewDefinitions: g("split-new-definitions").value,
    splitSubmitDisabled: g("split-submit").disabled, splitResultHidden: g("split-result").hidden,
  };
}

// ───────────────────────── 场景 ─────────────────────────
const scenarios = {};
function scenario(name, fn) { scenarios[name] = fn; }

// ───────────── 重组工作区（reorg.js）─────────────
const R_GROUPS = [
  { account: 1, owner: "甲账号", room: 11, name: "甲群" },
  { account: 2, owner: "乙账号", room: 22, name: "乙群" },
];
const PLAN_A = { schema_version: 1, title: "已保存草稿A", operations: [{ op_id: "m1", type: "merge" }] };
const PLAN_B = { schema_version: 1, title: "编辑后的B", operations: [{ op_id: "m2", type: "merge" }] };
const PLAN_C = { schema_version: 1, title: "继续编辑的C", operations: [{ op_id: "m3", type: "merge" }] };
function pretty(value) { return JSON.stringify(value, null, 2); }
function previewOk(tag, extra) { return Object.assign({ ready: true, conflicts: [], state_digest: "state-" + tag, preview_digest: "pv-" + tag }, extra || {}); }
function draftPayload(id, revision, plan, preview, extra) {
  return Object.assign({ id, changeset_id: id, account_scope_id: id === 22 ? 2 : 1, group_scope_id: id === 22 ? 22 : 11, status: "draft", revision, plan: JSON.parse(JSON.stringify(plan)), preview: preview || previewOk("d" + revision), title: plan.title || "" }, extra || {});
}
async function reorgBootA(items) {
  const scene = createReorgScene();
  pendingOne(scene, "/api/reorg/options").resolve({ groups: R_GROUPS });
  await flush();
  pendingOne(scene, "/api/reorg/list").resolve({ items: items === undefined ? [{ id: 11, status: "draft", revision: 1, title: "甲草稿" }] : items, schema_ready: true });
  await flush();
  return scene;
}
async function reorgLoadDraft(scene, id, payload) {
  const button = scene.doc.querySelector('[data-load="' + id + '"]');
  assert(button, "列表中没有载入按钮 data-load=" + id + "；list=" + fmt(reorgSnapshot(scene).listText));
  click(button);
  const req = pendingOne(scene, "/api/reorg/get");
  eq(req.body.changeset_id, id, "载入草稿请求的 changeset_id");
  req.resolve(payload);
  await flush();
}
function reorgCalls(scene, suffix) { return callsTo(scene, "/api/reorg/" + suffix).map(c => ({ body: c.body, settled: c.settled })); }

scenario("reorg_preview_unsaved_edit_never_submits_saved_old_draft", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  let snap = reorgSnapshot(scene);
  eq(snap.draft, "11", "载入后 draft_id"); eq(snap.rev, "1", "载入后 revision");
  eq(snap.submitDisabled, false, "载入已通过预览的已保存草稿后可以送审");

  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  eq(reorgSnapshot(scene).submitDisabled, true, "编辑为 B 后必须先预览/保存");
  click(scene.doc.getElementById("reorg-preview"));
  const pReq = pendingOne(scene, "/api/reorg/preview");
  deepEq(pReq.body.plan, PLAN_B, "预览请求必须携带当前编辑器内容 B");
  pReq.resolve(previewOk("B-live"));
  await flush();
  snap = reorgSnapshot(scene);
  click(scene.doc.getElementById("reorg-submit"));
  await flush(3);
  const submits = reorgCalls(scene, "submit_draft");
  assert(submits.length === 0, "预览 B 后当前内容尚未保存为该草稿修订，送审不得提交旧的已保存草稿 A\n     emitted submit_draft: " + fmt(submits) + "\n     snapshot: " + fmt(snap));
  eq(reorgSnapshot(scene).plan, pretty(PLAN_B), "送审被阻止后输入 B 仍保留");

  click(scene.doc.getElementById("reorg-save"));
  const sReq = pendingOne(scene, "/api/reorg/save");
  deepEq(sReq.body.plan, PLAN_B, "保存请求必须包含当前内容 B");
  eq(sReq.body.draft_id, 11, "保存请求 draft_id"); eq(sReq.body.expected_revision, 1, "保存请求 expected_revision");
  sReq.resolve({ created: false, draft_id: 11, changeset_id: 11, revision: 2, status: "draft", preview: previewOk("B-rev2"), plan_digest: "pd-B" });
  await flush();
  const listReq = pendingOne(scene, "/api/reorg/list");
  listReq.resolve({ items: [{ id: 11, status: "draft", revision: 2, title: "B" }], schema_ready: true });
  await flush();
  snap = reorgSnapshot(scene);
  eq(snap.draft, "11", "保存后 draft_id"); eq(snap.rev, "2", "保存后 revision"); eq(snap.submitDisabled, false, "B 保存为该草稿修订且服务端预览通过后可送审");

  click(scene.doc.getElementById("reorg-submit"));
  const subReq = pendingOne(scene, "/api/reorg/submit_draft");
  deepEq(subReq.body, { account: 1, room: 11, draft_id: 11, expected_revision: 2 }, "送审必须绑定刚保存的修订 rev2（其内容为 B）");
  subReq.resolve({ created: true, proposal_id: 51, changeset_id: 51, review_status: "pending" });
  await flush();
  const after = pendingCalls(scene, "/api/reorg/list");
  for (const r of after) r.resolve({ items: [], schema_ready: true });
  await flush();
  snap = reorgSnapshot(scene);
  includes(snap.status, "51", "送审成功后状态应显示提案编号");
  eq(snap.draft, "", "送审成功后草稿 ID 清空"); eq(snap.rev, "", "送审成功后 revision 清空");
  eq(snap.submitDisabled, true, "送审成功后送审按钮不可再用");
});

scenario("reorg_late_loadDraft_after_scope_switch_preserves_new_scope", async () => {
  const scene = await reorgBootA();
  click(scene.doc.querySelector('[data-load="11"]'));
  const oldGet = pendingOne(scene, "/api/reorg/get");
  setSelect(scene.doc.getElementById("reorg-scope"), "1");
  await flush(2);
  const listB = pendingOne(scene, "/api/reorg/list");
  deepEq({ account: listB.body.account, room: listB.body.room }, { account: 2, room: 22 }, "切到乙群后的列表请求范围");
  listB.resolve({ items: [{ id: 22, status: "draft", revision: 4, title: "乙草稿" }], schema_ready: true });
  await flush();
  oldGet.resolve(draftPayload(11, 1, PLAN_A, previewOk("A1")));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.scope, "1", "当前仍选择乙群");
  eq(snap.plan, "", "旧范围迟到的载入响应不得把计划写进乙群");
  eq(snap.draft, "", "旧范围迟到的载入响应不得写入 draft_id");
  eq(snap.rev, "", "旧范围迟到的载入响应不得写入 revision");
  eq(snap.status, "", "旧范围迟到的载入响应不得改写状态提示");
  includes(snap.listText, "乙草稿", "列表仍应是乙群的"); excludes(snap.listText, "甲草稿", "不得混入甲群草稿");
  assert(snap.errorHidden, "不应显示旧范围错误：" + fmt(snap.error));
});

scenario("reorg_stale_preview_failure_and_finally_do_not_pollute_new_scope", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-preview"));
  const oldPreview = pendingOne(scene, "/api/reorg/preview");
  // 切到乙群，并加载/预览乙群自己的草稿（在途）。
  setSelect(scene.doc.getElementById("reorg-scope"), "1");
  await flush(2);
  pendingOne(scene, "/api/reorg/list").resolve({ items: [{ id: 22, status: "draft", revision: 4, title: "乙草稿" }], schema_ready: true });
  await flush();
  await reorgLoadDraft(scene, 22, draftPayload(22, 4, PLAN_B, previewOk("B4")));
  click(scene.doc.getElementById("reorg-preview"));
  const newPreview = pendingCalls(scene, "/api/reorg/preview").find(c => c.body.account === 2);
  assert(newPreview, "切到乙群后应发出乙群的预览请求");
  eq(reorgSnapshot(scene).submitDisabled, true, "新范围自己的预览在途时送审应禁用");
  oldPreview.reject(httpError(409, { error: "甲范围旧预览冲突", code: "conflict" }));
  await flush();
  let snap = reorgSnapshot(scene);
  assert(snap.errorHidden, "旧范围的迟到失败不得显示到新范围\n     error=" + fmt(snap.error) + "\n     snapshot=" + fmt(snap));
  eq(snap.error, "", "旧范围错误文本不应写入新范围");
  eq(snap.submitDisabled, true, "旧请求的 finally 不得清除新范围在途请求的 busy 状态");
  eq(snap.draft, "22", "乙群草稿 ID 保持不变"); eq(snap.rev, "4", "乙群修订保持不变");
  newPreview.resolve(previewOk("B4-live"));
  await flush();
  snap = reorgSnapshot(scene);
  includes(snap.status, "预览通过", "当前范围自己的预览成功后才提示通过");
  eq(snap.submitDisabled, false, "当前范围预览成功后可以送审");
  assert(snap.errorHidden, "新范围应无错误");
});

scenario("reorg_late_save_response_after_scope_switch_does_not_overwrite_new_draft", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-save"));
  const oldSave = pendingOne(scene, "/api/reorg/save");
  deepEq(oldSave.body.plan, PLAN_B, "旧范围保存请求内容为 B");
  setSelect(scene.doc.getElementById("reorg-scope"), "1");
  await flush(2);
  pendingOne(scene, "/api/reorg/list").resolve({ items: [{ id: 22, status: "draft", revision: 4, title: "乙草稿" }], schema_ready: true });
  await flush();
  await reorgLoadDraft(scene, 22, draftPayload(22, 4, PLAN_B, previewOk("B4")));
  const before = reorgSnapshot(scene);
  const listCountBefore = callsTo(scene, "/api/reorg/list").length;
  oldSave.resolve({ created: false, draft_id: 11, changeset_id: 11, revision: 2, status: "draft", preview: previewOk("A2"), plan_digest: "pd-B" });
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.draft, "22", "旧范围保存响应迟到后不得改写当前 draft_id");
  eq(snap.rev, "4", "旧范围保存响应迟到后不得改写当前 revision");
  eq(snap.plan, before.plan, "当前编辑内容保持不变");
  eq(snap.status, before.status, "旧范围保存响应的反馈不得显示在当前范围");
  eq(snap.submitDisabled, false, "当前乙群草稿仍处于可送审状态");
  eq(callsTo(scene, "/api/reorg/list").length, listCountBefore, "过期保存响应不应触发当前范围的列表刷新请求");
});

scenario("reorg_edit_during_preview_discards_late_result", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  const outBefore = reorgSnapshot(scene).out;
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-preview"));
  const previewReq = pendingOne(scene, "/api/reorg/preview");
  deepEq(previewReq.body.plan, PLAN_B, "预览请求发出的是 B");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  previewReq.resolve(previewOk("B-late"));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "预览在途时继续编辑的 C 不得被覆盖");
  eq(snap.out, outBefore, "基于 B 的迟到预览结果不得显示在当前内容 C 下");
  excludes(snap.status, "预览通过", "内容已变时不得提示预览通过");
  eq(snap.submitDisabled, true, "内容已变后不得启用送审");
  click(scene.doc.getElementById("reorg-submit"));
  await flush(3);
  const submits = reorgCalls(scene, "submit_draft");
  assert(submits.length === 0, "预览后继续编辑，送审不得发出旧内容请求\n     emitted: " + fmt(submits) + "\n     snapshot: " + fmt(reorgSnapshot(scene)));
});

scenario("reorg_save_conflict_after_preview_preserves_input_and_blocks_old_A", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-preview"));
  pendingOne(scene, "/api/reorg/preview").resolve(previewOk("B-live"));
  await flush();
  click(scene.doc.getElementById("reorg-save"));
  const saveReq = pendingOne(scene, "/api/reorg/save");
  deepEq(saveReq.body, { account: 1, room: 11, plan: PLAN_B, draft_id: 11, expected_revision: 1 }, "保存冲突前请求绑定草稿 A 的修订 1 与当前内容 B");
  saveReq.reject(httpError(409, { error: "工作稿已被其他修改更新，请刷新后再试", code: "revision_conflict", detail: { current_revision: 2 } }));
  await flush();
  let snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_B), "保存冲突后用户输入 B 必须保留");
  assert(!snap.errorHidden, "保存冲突应显示错误提示");
  includes(snap.error, "工作稿已被其他修改更新", "应显示服务端冲突原因");
  eq(snap.draft, "11", "冲突后仍指向原草稿"); eq(snap.rev, "1", "冲突后仍为已知修订");
  eq(snap.submitDisabled, true, "保存冲突后不得用旧预览/旧草稿启用送审");
  click(scene.doc.getElementById("reorg-submit"));
  await flush(3);
  const submits = reorgCalls(scene, "submit_draft");
  assert(submits.length === 0, "保存冲突后不得送审旧草稿 A\n     emitted: " + fmt(submits) + "\n     snapshot: " + fmt(reorgSnapshot(scene)));
  eq(reorgSnapshot(scene).plan, pretty(PLAN_B), "尝试送审后输入仍保留");
});

scenario("reorg_save_response_lost_then_retry_conflict_preserves_input", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-save"));
  const first = pendingOne(scene, "/api/reorg/save");
  first.reject(new Error("Failed to fetch"));
  await flush();
  let snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_B), "保存响应丢失后输入 B 仍保留");
  assert(!snap.errorHidden, "保存响应丢失应提示错误");
  includes(snap.error, "Failed to fetch", "显示网络错误信息");
  eq(snap.draft, "11", "响应丢失后客户端仍只知旧修订"); eq(snap.rev, "1", "响应丢失后修订未确认");
  eq(snap.submitDisabled, true, "响应丢失后不得启用送审");
  click(scene.doc.getElementById("reorg-save"));
  const second = pendingOne(scene, "/api/reorg/save");
  deepEq(second.body, { account: 1, room: 11, plan: PLAN_B, draft_id: 11, expected_revision: 1 }, "响应丢失后的重试仍携带 B，并诚实使用旧修订 1");
  second.reject(httpError(409, { error: "工作稿已被其他修改更新，请刷新后再试", code: "revision_conflict", detail: { current_revision: 2 } }));
  await flush();
  snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_B), "重试遇到修订冲突后输入 B 仍完整保留");
  includes(snap.error, "工作稿已被其他修改更新", "应显示修订冲突而不是误报已保存");
  excludes(snap.status, "已保存草稿", "冲突时状态不得显示已保存");
  eq(snap.draft, "11", "冲突后 draft_id 不变"); eq(snap.rev, "1", "冲突后 revision 不变");
  eq(reorgCalls(scene, "save").length, 2, "两次保存尝试各发出一次请求");
  assert(reorgCalls(scene, "submit_draft").length === 0, "响应丢失/冲突过程中不得送审旧稿");
});

scenario("reorg_double_click_submit_sends_single_request", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  const button = scene.doc.getElementById("reorg-submit");
  click(button); click(button);
  await flush(2);
  const submits = reorgCalls(scene, "submit_draft");
  eq(submits.length, 1, "双击送审只能发出一次 submit_draft；实际=" + fmt(submits));
  deepEq(submits[0].body, { account: 1, room: 11, draft_id: 11, expected_revision: 1 }, "唯一的送审请求参数");
  const req = pendingOne(scene, "/api/reorg/submit_draft");
  req.resolve({ created: true, proposal_id: 61, changeset_id: 61, review_status: "pending" });
  await flush();
  for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [], schema_ready: true });
  await flush();
  const snap = reorgSnapshot(scene);
  includes(snap.status, "61", "送审成功提示提案编号");
  eq(snap.draft, "", "送审成功后清空 draft_id"); eq(snap.rev, "", "送审成功后清空 revision");
  eq(snap.submitDisabled, true, "送审成功后禁用送审");
});

scenario("reorg_double_click_save_sends_single_request", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  const save = scene.doc.getElementById("reorg-save");
  click(save); click(save);
  await flush(2);
  const saves = reorgCalls(scene, "save");
  eq(saves.length, 1, "双击保存只能发出一次 save；实际=" + fmt(saves));
  const req = pendingOne(scene, "/api/reorg/save");
  req.resolve({ created: false, draft_id: 11, changeset_id: 11, revision: 2, status: "draft", preview: previewOk("B-rev2") });
  await flush();
  for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [{ id: 11, status: "draft", revision: 2, title: "B" }], schema_ready: true });
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.rev, "2", "保存完成后修订为 2"); eq(snap.plan, pretty(PLAN_B), "输入保持 B"); eq(snap.submitDisabled, false, "保存并预览通过后可送审一次");
});

scenario("reorg_submit_conflict_keeps_draft_and_input", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-submit"));
  const req = pendingOne(scene, "/api/reorg/submit_draft");
  req.reject(httpError(409, { error: "工作稿版本已变化，请刷新后重新预览送审", code: "revision_conflict" }));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_A), "送审冲突后编辑器内容保留");
  eq(snap.draft, "11", "送审冲突后 draft_id 保留，便于用户重试或刷新"); eq(snap.rev, "1", "冲突后 revision 未变");
  assert(!snap.errorHidden, "送审冲突应显示错误");
  includes(snap.error, "工作稿版本已变化", "显示服务端冲突原因");
  excludes(snap.status, "已送审", "冲突时不得提示已送审");
  eq(snap.submitDisabled, true, "冲突后输入保留，但原预览失效，重新核对保存后才可送审");
  includes(snap.status, "送审未完成", "失败不残留正在送审状态");
});

// ───────────── 重组工作区：编辑代次补强（审核再审） ─────────────
async function settleReorgLists(scene, items) {
  await flush(2);
  for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: items || [], schema_ready: true });
  await flush();
}

scenario("reorg_loadDraft_in_flight_typing_preserves_input", async () => {
  const scene = await reorgBootA();
  click(scene.doc.querySelector('[data-load="11"]'));
  const req = pendingOne(scene, "/api/reorg/get");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.resolve(draftPayload(11, 1, PLAN_A, previewOk("A1")));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "载入在途时继续输入的内容不得被迟到的载入响应覆盖");
  eq(snap.draft, "", "被编辑代次淘汰的载入响应不得关联旧草稿"); eq(snap.rev, "", "被编辑代次淘汰的载入响应不得写入旧修订");
  excludes(snap.status, "已载入草稿", "迟到载入响应不得把状态改写为已载入");
  eq(snap.out, "", "迟到载入响应不得把旧草稿预览写入当前编辑");
  eq(snap.submitDisabled, true, "新输入尚未保存/预览，不得送审");
});

scenario("reorg_loadDraft_late_failure_after_edit_not_shown", async () => {
  const scene = await reorgBootA();
  click(scene.doc.querySelector('[data-load="11"]'));
  const req = pendingOne(scene, "/api/reorg/get");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.reject(httpError(404, { error: "旧载入错误-不应显示", code: "not_found" }));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "载入迟到失败后继续输入的 C 仍保留");
  assert(snap.errorHidden, "编辑内容已变化后，旧载入失败不得写入错误提示\n     error=" + fmt(snap.error));
  excludes(snap.error + " " + snap.status, "旧载入错误-不应显示", "旧载入错误文本不得显示");
  eq(snap.submitDisabled, true, "未保存的新输入不得送审");
});

scenario("reorg_abandon_in_flight_typing_preserves_input_and_marks_draft_consumed", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-abandon"));
  const abandon = pendingOne(scene, "/api/reorg/abandon");
  deepEq({ draft_id: abandon.body.draft_id, expected_revision: abandon.body.expected_revision }, { draft_id: 11, expected_revision: 1 }, "放弃请求绑定草稿修订");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  abandon.resolve({ ok: true, changeset_id: 11, status: "abandoned", revision: 2 });
  await settleReorgLists(scene, []);
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "放弃在途时继续输入的 C 不得被成功响应清空");
  eq(snap.draft, "", "放弃成功后必须识别原草稿修订已消耗并清空 draft_id");
  eq(snap.rev, "", "放弃成功后必须清空 revision");
  eq(snap.abandonHidden, true, "放弃成功后隐藏放弃按钮"); eq(snap.submitDisabled, true, "保留的新输入尚未保存，不得送审");
  includes(snap.status, "草稿已放弃", "仍应反馈草稿已放弃");
});

scenario("reorg_abandon_late_failure_after_edit_not_shown", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-abandon"));
  const req = pendingOne(scene, "/api/reorg/abandon");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.reject(httpError(409, { error: "旧放弃冲突-不应显示", code: "revision_conflict" }));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "放弃迟到失败后新输入 C 保留");
  assert(snap.errorHidden, "放弃迟到失败不得写入错误提示\n     error=" + fmt(snap.error));
  excludes(snap.error + " " + snap.status, "旧放弃冲突-不应显示", "旧放弃错误文本不得显示");
  eq(snap.draft, "11", "放弃失败后仍指向原草稿"); eq(snap.rev, "1", "放弃失败后仍为原修订");
});

scenario("reorg_preview_late_failure_after_edit_does_not_pollute_new_edit", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-preview"));
  const req = pendingOne(scene, "/api/reorg/preview");
  deepEq(req.body.plan, PLAN_B, "预览请求发出 B");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.reject(httpError(409, { error: "旧预览失败-不应显示", code: "conflict" }));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "预览迟到失败后继续输入的 C 保留");
  assert(snap.errorHidden, "预览迟到失败不得污染新编辑的错误区\n     error=" + fmt(snap.error));
  excludes(snap.error + " " + snap.status, "旧预览失败-不应显示", "旧预览错误文本不得显示");
  eq(snap.submitDisabled, true, "当前 C 尚未预览/保存，不得送审");
});

scenario("reorg_submit_late_failure_after_edit_does_not_pollute_new_edit", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-submit"));
  const req = pendingOne(scene, "/api/reorg/submit_draft");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.reject(httpError(409, { error: "旧送审冲突-不应显示", code: "revision_conflict" }));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "送审迟到失败后新输入 C 保留");
  assert(snap.errorHidden, "送审迟到失败不得污染新编辑的错误区\n     error=" + fmt(snap.error));
  excludes(snap.error + " " + snap.status, "旧送审冲突-不应显示", "旧送审错误文本不得显示");
  excludes(snap.status, "已送审", "失败时不得提示已送审");
  eq(snap.draft, "11", "送审失败后草稿仍存在"); eq(snap.rev, "1", "送审失败后修订未变");
  eq(snap.submitDisabled, true, "当前新输入 C 不得直接送审旧修订");
});

scenario("reorg_A_B_A_same_text_preview_requires_fresh_edit_generation", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  const outLoaded = reorgSnapshot(scene).out;
  click(scene.doc.getElementById("reorg-preview"));
  const req = pendingOne(scene, "/api/reorg/preview");
  deepEq(req.body.plan, PLAN_A, "预览请求发出已载入的 A");
  // 同一文本 A→B→A：文本回到原样，但编辑代次已改变。
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_A));
  eq(reorgSnapshot(scene).plan, pretty(PLAN_A), "A→B→A 后文本恢复为 A");
  eq(reorgSnapshot(scene).submitDisabled, true, "编辑代次改变后，不能复用旧的已载入预览启用送审");
  req.resolve(previewOk("A-late"));
  await flush();
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_A), "文本 A 保留");
  eq(snap.out, outLoaded, "A→B→A 后迟到的同文本预览结果仍属旧编辑代次，不得覆盖预览输出");
  excludes(snap.status, "预览通过", "旧编辑代次的预览响应不得提示预览通过");
  eq(snap.submitDisabled, true, "旧编辑代次的预览响应不得启用送审");
  // 重新预览当前代次后恢复可送审。
  click(scene.doc.getElementById("reorg-preview"));
  const fresh = pendingOne(scene, "/api/reorg/preview");
  fresh.resolve(previewOk("A-fresh"));
  await flush();
  eq(reorgSnapshot(scene).submitDisabled, false, "重新预览当前代次通过后可以送审");
});

scenario("reorg_submit_success_during_new_edit_clears_consumed_revision_keeps_input", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  click(scene.doc.getElementById("reorg-submit"));
  const req = pendingOne(scene, "/api/reorg/submit_draft");
  deepEq({ draft_id: req.body.draft_id, expected_revision: req.body.expected_revision }, { draft_id: 11, expected_revision: 1 }, "送审请求绑定草稿 A 修订 1");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.resolve({ created: true, proposal_id: 77, changeset_id: 77, review_status: "pending" });
  await settleReorgLists(scene, []);
  let snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "送审在途时继续输入的 C 不得被成功响应覆盖");
  eq(snap.draft, "", "送审成功后必须识别旧修订已被消耗并清空 draft_id");
  eq(snap.rev, "", "送审成功后必须清空 revision");
  eq(snap.abandonHidden, true, "送审成功后隐藏放弃按钮");
  eq(snap.submitDisabled, true, "消耗后的新输入 C 不得复用旧修订送审");
  includes(snap.status, "77", "送审成功反馈应包含提案编号");
  // 新输入若保存，必须是新草稿，不能带已被消耗的旧 draft_id/revision。
  click(scene.doc.getElementById("reorg-save"));
  const save = pendingOne(scene, "/api/reorg/save");
  deepEq(save.body.plan, PLAN_C, "后续保存的是新输入 C");
  eq(Object.prototype.hasOwnProperty.call(save.body, "draft_id"), false, "旧修订已消耗，新保存不得复用 draft_id");
  eq(Object.prototype.hasOwnProperty.call(save.body, "expected_revision"), false, "旧修订已消耗，新保存不得复用 expected_revision");
  save.resolve({ created: true, draft_id: 88, changeset_id: 88, revision: 1, status: "draft", preview: previewOk("C1") });
  await settleReorgLists(scene, [{ id: 88, status: "draft", revision: 1, title: "C" }]);
  snap = reorgSnapshot(scene);
  eq(snap.draft, "88", "新草稿编号 88"); eq(snap.rev, "1", "新草稿修订 1");
});

scenario("reorg_save_success_during_new_edit_records_new_revision_keeps_input", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  const outLoaded = reorgSnapshot(scene).out;
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-save"));
  const req = pendingOne(scene, "/api/reorg/save");
  deepEq(req.body.plan, PLAN_B, "保存请求发出 B");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.resolve({ created: false, draft_id: 11, changeset_id: 11, revision: 2, status: "draft", preview: previewOk("B2") });
  await settleReorgLists(scene, [{ id: 11, status: "draft", revision: 2, title: "B" }]);
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "保存在途时继续输入的 C 保留");
  eq(snap.draft, "11", "保存成功应记录服务端返回的草稿编号"); eq(snap.rev, "2", "保存成功应识别服务端新修订 2");
  eq(snap.out, outLoaded, "保存响应属于旧输入 B，不得覆盖当前输入 C 的预览输出");
  excludes(snap.status, "预览通过", "当前输入已变，不得提示保存稿可直接送审");
  eq(snap.submitDisabled, true, "当前 C 尚未重新预览，不得送审");
});

scenario("reorg_save_success_after_A_B_A_requires_fresh_preview", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-save"));
  const req = pendingOne(scene, "/api/reorg/save");
  deepEq(req.body.plan, PLAN_B, "保存请求发出 B");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  req.resolve({ created: false, draft_id: 11, changeset_id: 11, revision: 2, status: "draft", preview: previewOk("B2") });
  await settleReorgLists(scene, [{ id: 11, status: "draft", revision: 2, title: "B" }]);
  let snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_B), "A→B→A 后文本 B 保留");
  eq(snap.draft, "11", "写成功仍须识别服务端新草稿编号"); eq(snap.rev, "2", "写成功仍须识别服务端新修订 2");
  eq(snap.submitDisabled, true, "保存请求后发生 A→B→A 编辑，旧编辑代次的预览不得启用送审");
  excludes(snap.status, "预览通过", "旧编辑代次的保存预览不得提示预览通过");
  click(scene.doc.getElementById("reorg-preview"));
  const fresh = pendingOne(scene, "/api/reorg/preview");
  deepEq(fresh.body.plan, PLAN_B, "重新预览当前文本 B");
  fresh.resolve(previewOk("B2-fresh"));
  await flush();
  snap = reorgSnapshot(scene);
  eq(snap.submitDisabled, false, "重新预览当前编辑代次通过后可送审");
  click(scene.doc.getElementById("reorg-submit"));
  const sub = pendingOne(scene, "/api/reorg/submit_draft");
  deepEq({ draft_id: sub.body.draft_id, expected_revision: sub.body.expected_revision }, { draft_id: 11, expected_revision: 2 }, "送审使用保存后的新修订 2");
  sub.resolve({ created: true, proposal_id: 78, changeset_id: 78, review_status: "pending" });
  await settleReorgLists(scene, []);
  includes(reorgSnapshot(scene).status, "78", "送审成功反馈提案编号");
});

// ───────────── 记录/模板/分类编辑（records.js）─────────────
const R2_GROUPS = [
  { account: 1, owner: "甲账号", room: 11, name: "甲群" },
  { account: 2, owner: "乙账号", room: 22, name: "乙群" },
];
const TS = "2026-12-20T00:00:00Z";
function tplDef(name) {
  return { schema_version: 1, name, description: "交接记录模板", fields: [
    { name: "owner", label: "负责人", type: "text", required: true, constraints: { min_len: 1, max_len: 30 } },
  ] };
}
function tplFixture(id, name, head) {
  return { template_id: id, name, head_version: head || 1, status: "active", definition: tplDef(name), usage: {} };
}
function classDef(name, term) {
  return { schema_version: 1, name, aliases: [], definition: name + "的边界", include_when: "", exclude_when: "", positive_examples: [], negative_examples: [], retrieval_terms: [term || name], match: { kinds: ["entity"], domains: [], categories: [], any: [term || name], all: [], none: [], include_refs: [], exclude_ids: [] } };
}
function clsFixture(id, name, head) {
  return { class_id: id, name, head_version: head || 1, status: "active", definition: classDef(name) };
}
function rowFixture(id, title, options) {
  options = options || {};
  return {
    id, title, summary: "原摘要", status: options.status || "active", version: options.version || 3,
    template_id: options.templateId || 7, template_version: options.templateVersion || 1,
    template_name: options.templateName || "交接模板", read_only: false, template_error: null, warnings: [],
    fields: [{ name: "owner", label: "负责人", type: "text", required: true, constraints: { max_len: 30 }, value: options.owner || "甲" }],
    values: { owner: options.owner || "甲" },
  };
}
function catalogFixture(parts) {
  return Object.assign({ schema_ready: true, account_scope_id: 1, group_scope_id: 11, groups: R2_GROUPS, templates: [], records: [], classes: [], pending: [], reference_options: [], warnings: [] }, parts);
}
const CAT_A = catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: [tplFixture(7, "交接模板"), tplFixture(8, "复盘模板")], records: [rowFixture(101, "甲记录一"), rowFixture(102, "甲记录二", { owner: "乙" })], classes: [clsFixture(201, "交接类", 2), clsFixture(202, "回滚类", 1)] });
const CAT_A_NEW = catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: [tplFixture(7, "交接模板新", 2), tplFixture(8, "复盘模板")], records: [rowFixture(101, "甲A新目录记录")], classes: [clsFixture(201, "交接类新", 3), clsFixture(202, "回滚类", 1)] });
const CAT_A_QUIET = catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: [tplFixture(7, "交接模板")], records: [rowFixture(104, "A迟到安静刷新记录")], classes: [clsFixture(201, "交接类", 2), clsFixture(202, "回滚类", 1)] });
const CAT_B = catalogFixture({ account_scope_id: 2, group_scope_id: 22, templates: [tplFixture(9, "乙模板")], records: [rowFixture(301, "乙记录一", { templateId: 9, templateName: "乙模板", version: 5 })], classes: [clsFixture(203, "乙类", 1)] });
function recordInfo(id, title, options) {
  options = options || {};
  const definition = tplDef(options.templateName || "交接模板");
  return {
    object: { id, object_type: "record", scope_id: options.room || 11, status: "active", version: options.version || 3, created_at: TS, updated_at: TS },
    record: { object_id: id, title: title || "原题", summary: "原摘要", template_id: options.templateId || 7, template_version: 1, values: { owner: "甲" } },
    template: { template_id: options.templateId || 7, head_version: 1, status: "active", version: 1, name: options.templateName || "交接模板", description: "交接记录模板", definition, is_current: true },
    values: { owner: "甲" },
    fields: [{ name: "owner", label: "负责人", type: "text", required: true, constraints: { max_len: 30 }, value: "甲" }],
    read_only: false, warnings: [], history: [],
  };
}

async function recordsBootA(cat) {
  const scene = createRecordsScene();
  pendingOne(scene, "/api/records/catalog").resolve(cat || CAT_A);
  await flush();
  return scene;
}
async function recordsSwitchToB(scene, cat) {
  setSelect(scene.doc.getElementById("records-scope"), "2/22");
  await flush(2);
  const req = pendingOne(scene, "/api/records/catalog");
  deepEq({ account: req.body.account, room: req.body.room }, { account: 2, room: 22 }, "切到乙群时 catalog 请求范围");
  req.resolve(cat || CAT_B);
  await flush();
}
async function recordsOpenRecord(scene, id, info) {
  const row = scene.doc.querySelector('[data-record-id="' + id + '"]');
  assert(row, "记录列表没有 data-record-id=" + id);
  click(row);
  const req = pendingOne(scene, "/api/records/record_get");
  eq(req.body.record_id, id, "record_get 请求的记录编号");
  req.resolve(info);
  await flush();
}
async function recordsSelectTemplate(scene, id, definition, history) {
  const row = scene.doc.querySelector('[data-template-id="' + id + '"]');
  assert(row, "模板列表没有 data-template-id=" + id);
  click(row);
  const req = pendingOne(scene, "/api/records/template_history");
  eq(req.body.template_id, id, "模板历史请求的模板编号");
  req.resolve(history || { template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: definition || tplDef("模板") }] });
  await flush();
}
function recordsCalls(scene, suffix) { return callsTo(scene, "/api/records/" + suffix).map(c => ({ body: c.body, settled: c.settled })); }

scenario("records_scope_A_B_A_out_of_order_never_shows_stale_catalog", async () => {
  const scene = await recordsBootA();
  let snap = recordsSnapshot(scene);
  eq(snap.scope, "1/11", "初始范围选择"); includes(snap.note, "甲账号", "初始范围提示"); includes(snap.list, "甲记录一", "初始记录列表");
  // A → B → A → B → A 连续切换，所有目录响应都未返回。
  setSelect(scene.doc.getElementById("records-scope"), "2/22"); await flush(2);
  const reqB1 = pendingOne(scene, "/api/records/catalog");
  setSelect(scene.doc.getElementById("records-scope"), "1/11"); await flush(2);
  const reqA2 = pendingLast(scene, "/api/records/catalog");
  setSelect(scene.doc.getElementById("records-scope"), "2/22"); await flush(2);
  const reqB2 = pendingLast(scene, "/api/records/catalog");
  setSelect(scene.doc.getElementById("records-scope"), "1/11"); await flush(2);
  const reqA3 = pendingLast(scene, "/api/records/catalog");
  eq(reqA3.body.account, 1, "最后在途目录请求是甲群 A3");
  reqA3.resolve(CAT_A_NEW); await flush();
  snap = recordsSnapshot(scene);
  includes(snap.list, "甲A新目录记录", "最新 A3 响应先到应显示新目录");
  eq(snap.scope, "1/11", "范围仍为甲群");
  // 更早的同范围 A2 请求迟到，必须按请求代次丢弃。
  reqA2.resolve(CAT_A); await flush();
  snap = recordsSnapshot(scene);
  includes(snap.list, "甲A新目录记录", "旧 A2 响应迟到不得覆盖最新 A3 目录");
  excludes(snap.list, "甲记录二", "旧 A2 的过时记录不得重现");
  eq(snap.scope, "1/11", "迟到 A2 后范围仍为甲群"); includes(snap.note, "甲账号", "迟到 A2 后范围提示仍为甲群");
  // B 群请求迟到。
  reqB1.resolve(CAT_B); reqB2.resolve(CAT_B); await flush();
  snap = recordsSnapshot(scene);
  eq(snap.scope, "1/11", "迟到的乙群目录不得把选择改回乙群");
  includes(snap.note, "甲账号", "迟到的乙群目录不得改范围提示");
  includes(snap.list, "甲A新目录记录", "迟到的乙群目录不得替换甲群列表");
  excludes(snap.list, "乙记录一", "乙群记录不应出现在甲群");
  // 迟到的失败也不应污染当前范围。
  setSelect(scene.doc.getElementById("records-scope"), "2/22"); await flush(2);
  const reqB3 = pendingLast(scene, "/api/records/catalog");
  setSelect(scene.doc.getElementById("records-scope"), "1/11"); await flush(2);
  const reqA4 = pendingLast(scene, "/api/records/catalog");
  reqA4.resolve(CAT_A_NEW); await flush();
  reqB3.reject(httpError(503, { error: "乙库暂时不可用", code: "unavailable" }));
  await flush();
  snap = recordsSnapshot(scene);
  assert(snap.flashHidden || snap.flash.indexOf("乙库暂时不可用") < 0, "旧范围请求迟到的失败不得显示在当前范围\n     flashHidden=" + snap.flashHidden + " flash=" + fmt(snap.flash));
  eq(snap.scope, "1/11", "迟到失败后范围仍为甲群"); includes(snap.list, "甲A新目录记录", "迟到失败后列表仍为甲群新目录");
});

scenario("records_record_get_late_success_and_failure_ignored_after_scope_switch", async () => {
  const scene = await recordsBootA();
  click(scene.doc.querySelector('[data-record-id="101"]'));
  const oldGet = pendingOne(scene, "/api/records/record_get");
  eq(oldGet.body.record_id, 101, "点击甲记录一发出 record_get 101");
  await recordsSwitchToB(scene);
  let snap = recordsSnapshot(scene);
  includes(snap.list, "乙记录一", "切到乙群后的列表");
  oldGet.resolve(recordInfo(101, "甲群旧记录原题"));
  await flush();
  snap = recordsSnapshot(scene);
  excludes(snap.detail, "甲群旧记录原题", "旧范围迟到的 record_get 成功响应不得渲染进当前详情");
  excludes(snap.detail, "编辑这条记录", "旧范围记录不得被当作当前可编辑记录");
  eq(snap.scope, "2/22", "迟到记录成功后仍在乙群"); includes(snap.list, "乙记录一", "乙群列表未被旧记录覆盖");
  deepEq(scene.replaced, ["/records?account=2&room=22"], "仅切群更新地址，迟到记录不能污染地址栏");
  // 乙群发起读取后在途，切回甲群，迟到的失败也不得在当前范围弹出。
  click(scene.doc.querySelector('[data-record-id="301"]'));
  const getB = pendingOne(scene, "/api/records/record_get");
  eq(getB.body.room, 22, "乙群记录读取使用乙群范围");
  setSelect(scene.doc.getElementById("records-scope"), "1/11"); await flush(2);
  const catA = pendingOne(scene, "/api/records/catalog");
  deepEq({ account: catA.body.account, room: catA.body.room }, { account: 1, room: 11 }, "切回甲群的 catalog 请求");
  catA.resolve(CAT_A_NEW); await flush();
  getB.reject(httpError(404, { error: "乙群旧读取已无权访问", code: "record_not_found" }));
  await flush();
  snap = recordsSnapshot(scene);
  assert(snap.flashHidden || snap.flash.indexOf("乙群旧读取已无权访问") < 0, "旧范围 record_get 迟到的失败不得显示在当前范围\n     flashHidden=" + snap.flashHidden + " flash=" + fmt(snap.flash));
  includes(snap.list, "甲A新目录记录", "切回甲群后列表正常");
  excludes(snap.detail, "乙记录一", "乙群记录详情不得残留");
  deepEq(scene.replaced, ["/records?account=2&room=22", "/records?account=1&room=11"], "过期 record_get 不得改写地址栏");
});

scenario("records_record_open_rapid_clicks_only_latest_selection_applies", async () => {
  const scene = await recordsBootA();
  click(scene.doc.querySelector('[data-record-id="101"]'));
  const get1 = pendingOne(scene, "/api/records/record_get");
  click(scene.doc.querySelector('[data-record-id="102"]'));
  const get2 = pendingLast(scene, "/api/records/record_get");
  eq(get1.body.record_id, 101, "第一次点击读取 101"); eq(get2.body.record_id, 102, "第二次点击读取 102");
  get2.resolve(recordInfo(102, "记录二已选中"));
  await flush();
  includes(recordsSnapshot(scene).detail, "记录二已选中", "后点击的记录二先返回应展示");
  get1.resolve(recordInfo(101, "记录一迟到旧题"));
  await flush();
  const snap = recordsSnapshot(scene);
  includes(snap.detail, "记录二已选中", "先点击的记录一迟到不能覆盖记录二详情");
  excludes(snap.detail, "记录一迟到旧题", "旧记录详情不得显示");
  deepEq(scene.replaced, ["/records?account=1&room=11&record_id=102"], "地址栏只应由最后选中的记录更新");
});

scenario("records_template_preview_edit_during_flight_preserves_edit_and_blocks_submit", async () => {
  const scene = await recordsBootA();
  const edit1 = tplDef("模板编辑稿1"); const edit2 = tplDef("模板编辑稿2"); const edit3 = tplDef("模板编辑稿3");
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  setInput(scene.doc.getElementById("template-definition"), pretty(edit1));
  click(scene.doc.getElementById("template-preview"));
  const prev = pendingOne(scene, "/api/records/template_preview");
  deepEq(prev.body.definition, edit1, "模板预览请求发出编辑稿1");
  eq(prev.body.expected_head, 1, "模板预览请求的 expected_head");
  eq(prev.body.template_id, 7, "模板预览请求的 template_id");
  setInput(scene.doc.getElementById("template-definition"), pretty(edit2));
  prev.resolve({ preview_token: "tok-old", definition: edit1, changes: [{ field: "name" }], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.templateDefinition, pretty(edit2), "预览在途时继续编辑的模板定义必须保留");
  eq(snap.templateSubmitDisabled, true, "基于旧稿1的迟到预览不得启用提交（当前是稿2）");
  eq(snap.templatePreviewHidden, true, "迟到预览结果不应显示为当前稿2的预览");
  click(scene.doc.getElementById("template-submit"));
  await flush(3);
  eq(callsTo(scene, "/api/records/template_submit").length, 0, "预览后继续编辑不得提交（哪怕请求被强制触发）");
  // 迟到失败也不能把旧错误显示为当前稿3的校验结果。
  click(scene.doc.getElementById("template-preview"));
  const prev2 = pendingLast(scene, "/api/records/template_preview");
  deepEq(prev2.body.definition, edit2, "第二次预览请求发出编辑稿2");
  setInput(scene.doc.getElementById("template-definition"), pretty(edit3));
  prev2.reject(httpError(409, { error: "模板预览已过期-旧稿2", code: "preview_stale" }));
  await flush();
  snap = recordsSnapshot(scene);
  eq(snap.templateDefinition, pretty(edit3), "迟到失败后编辑稿3保留");
  eq(snap.templateSubmitDisabled, true, "迟到失败后仍不得提交");
  excludes(snap.flash, "模板预览已过期-旧稿2", "旧稿2的迟到失败不应显示在当前稿3下");
  excludes(snap.flash, "操作未完成", "过期请求的失败不应触发通用错误提示");
});

scenario("records_template_submit_double_click_and_late_response_after_scope_switch", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  click(scene.doc.getElementById("template-preview"));
  pendingOne(scene, "/api/records/template_preview").resolve({ preview_token: "tok-T1", definition: tplDef("交接模板"), changes: [{}], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  eq(recordsSnapshot(scene).templateSubmitDisabled, false, "预览成功后模板提交按钮可用");
  const submitBtn = scene.doc.getElementById("template-submit");
  click(submitBtn); click(submitBtn);
  await flush(2);
  const submits = recordsCalls(scene, "template_submit");
  eq(submits.length, 1, "双击模板提交只能发出一次请求；实际=" + fmt(submits));
  const submitReq = pendingOne(scene, "/api/records/template_submit");
  eq(submitReq.body.preview_token, "tok-T1", "模板提交携带预览 token");
  eq(submitReq.body.template_id, 7, "模板提交 template_id"); eq(submitReq.body.expected_head, 1, "模板提交 expected_head");
  // 写请求在途时切换范围。
  await recordsSwitchToB(scene);
  const snapB = recordsSnapshot(scene);
  eq(snapB.scope, "2/22", "已切到乙群");
  includes(snapB.list, "乙记录一", "乙群列表加载完成");
  eq(snapB.templateDefinition, "", "切群后不应保留甲群模板编辑稿");
  eq(snapB.templateSubmitDisabled, true, "切群后旧的模板预览/提交状态应取消");
  eq(snapB.templatePreviewHidden, true, "切群后旧模板预览框应隐藏");
  const catalogCountBefore = callsTo(scene, "/api/records/catalog").length;
  submitReq.resolve({ proposal_id: 71, created: true, preview: { template_id: 7, expected_head: 2 } });
  await flush(3);
  const snapAfter = recordsSnapshot(scene);
  excludes(snapAfter.flash, "71", "甲群迟到模板提交成功反馈不得显示在乙群");
  excludes(snapAfter.flash, "已生成模板提案", "迟到的成功提示不得写入乙群");
  eq(callsTo(scene, "/api/records/catalog").length, catalogCountBefore, "迟到的甲群写响应不应触发乙群目录刷新");
  eq(snapAfter.templateDefinition, "", "乙群模板编辑区保持清空");
  eq(snapAfter.scope, "2/22", "仍在乙群"); includes(snapAfter.list, "乙记录一", "乙群列表保持");
});

scenario("records_merge_preview_edit_during_flight_preserves_input_and_blocks_submit", async () => {
  const scene = await recordsBootA();
  const edit1 = classDef("用户编辑合并稿1"); const edit2 = classDef("预览在途继续编辑合并稿2"); const norm = classDef("服务端规范化合并稿");
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]');
  assert(sourceBox, "合并来源复选框中应有分类 202");
  sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  setInput(scene.doc.getElementById("merge-definition"), pretty(edit1));
  click(scene.doc.getElementById("merge-preview"));
  const req = pendingOne(scene, "/api/records/classification_merge_preview");
  eq(req.body.target_class_id, 201, "合并目标分类"); deepEq(req.body.source_class_ids, [202], "合并来源分类"); deepEq(req.body.expected_heads, { "201": 2, "202": 1 }, "合并期望头版本"); deepEq(req.body.definition, edit1, "合并预览携带用户编辑稿1");
  setInput(scene.doc.getElementById("merge-definition"), pretty(edit2));
  req.resolve({ definition: norm, preview_token: "tok-M-old", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, pretty(edit2), "合并预览在途时继续编辑的定义必须保留");
  eq(snap.mergeSubmitDisabled, true, "基于旧稿1的迟到合并预览不得启用提交");
  eq(snap.mergeResultHidden, true, "迟到合并预览结果不得显示为当前稿2的预览");
  click(scene.doc.getElementById("merge-submit"));
  await flush(3);
  eq(callsTo(scene, "/api/records/classification_merge_submit").length, 0, "合并预览后继续编辑不得提交（即使强制点击）");
});

scenario("records_merge_context_change_during_flight_discards_late_preview", async () => {
  const scene = await recordsBootA();
  const edit1 = classDef("修改来源前的合并稿"); const norm = classDef("旧上下文服务端规范化");
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]');
  sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  setInput(scene.doc.getElementById("merge-definition"), pretty(edit1));
  click(scene.doc.getElementById("merge-preview"));
  const req = pendingOne(scene, "/api/records/classification_merge_preview");
  // 预览在途时切换目标分类，原上下文失效。
  setSelect(scene.doc.getElementById("merge-target"), "202");
  await flush(2);
  req.resolve({ definition: norm, preview_token: "tok-M-stale", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  const snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, "", "旧目标上下文的迟到预览不得把定义写回已切换的编辑器");
  eq(snap.mergeSubmitDisabled, true, "旧目标上下文的预览不得启用提交");
  eq(snap.mergeResultHidden, true, "旧目标上下文的预览结果不得显示");
});

scenario("records_split_preview_edit_during_flight_preserves_inputs_and_blocks_submit", async () => {
  const scene = await recordsBootA();
  const userSource = classDef("用户编辑的源定义稿"); const userNew1 = [classDef("用户新类稿1")]; const userNew2 = [classDef("预览在途继续编辑新类稿2")];
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  setInput(scene.doc.getElementById("split-source-definition"), pretty(userSource));
  setInput(scene.doc.getElementById("split-new-definitions"), pretty(userNew1));
  click(scene.doc.getElementById("split-preview"));
  const req = pendingOne(scene, "/api/records/classification_split_preview");
  eq(req.body.source_class_id, 201, "拆分源分类"); eq(req.body.expected_head, 2, "拆分期望源版本"); eq(req.body.source_status, "retired", "拆分源状态");
  deepEq(req.body.source_definition, userSource, "拆分预览携带用户源定义"); deepEq(req.body.new_definitions, userNew1, "拆分预览携带用户新类定义稿1");
  setInput(scene.doc.getElementById("split-new-definitions"), pretty(userNew2));
  req.resolve({ preview_token: "tok-S-old", source_class_id: 201, source_status: "retired", source_definition: classDef("服务端规范化源定义"), new_definitions: [classDef("服务端规范化新类")], impact: { source: { before: { count: 2 }, after: { count: 1 } }, new_classes: [{ matched: { count: 1 } }] }, warnings: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.splitSourceDefinition, pretty(userSource), "迟到的拆分预览不得覆盖用户编辑的源定义");
  eq(snap.splitNewDefinitions, pretty(userNew2), "拆分预览在途时继续编辑的新类定义稿2必须保留");
  eq(snap.splitSubmitDisabled, true, "基于旧稿的迟到拆分预览不得启用提交");
  eq(snap.splitResultHidden, true, "迟到拆分预览结果不得显示为当前稿的预览");
  click(scene.doc.getElementById("split-submit"));
  await flush(3);
  eq(callsTo(scene, "/api/records/classification_split_submit").length, 0, "拆分预览后继续编辑不得提交（即使强制点击）");
});

scenario("records_record_submit_scope_switch_before_preview_returns_blocks_write", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  assert(title && rationale, "记录详情表单应包含标题/理由控件");
  title.value = "提交前修改标题"; rationale.value = "更新标题原因";
  click(scene.doc.getElementById("record-submit-btn"));
  const prev = pendingOne(scene, "/api/records/record_update_preview");
  deepEq(prev.body.fields, { title: "提交前修改标题" }, "记录更新预览携带修改后的字段");
  eq(prev.body.record_id, 101, "记录更新预览 record_id"); eq(prev.body.expected_version, 3, "记录更新预览 expected_version");
  // 预览在途时切到乙群；甲群的提交流程不得继续向乙群发写请求。
  await recordsSwitchToB(scene);
  prev.resolve({ ready: true, changes: [] });
  await flush(3);
  const submits = recordsCalls(scene, "record_update_submit");
  assert(submits.length === 0, "切换范围后，甲群记录提交的后续写请求不得发出\n     emitted: " + fmt(submits) + "\n     snapshot: " + fmt(recordsSnapshot(scene)));
  let snap = recordsSnapshot(scene);
  excludes(snap.flash, "已生成待审提案", "不得在乙群提示甲群记录已成提案");
  excludes(snap.detail, "编辑这条记录", "乙群详情不得残留甲群可编辑表单");
  includes(snap.list, "乙记录一", "乙群列表保持");
});

scenario("records_record_submit_edit_during_preview_does_not_submit_stale_content", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  title.value = "第一次修改"; rationale.value = "理由一";
  click(scene.doc.getElementById("record-submit-btn"));
  const prev = pendingOne(scene, "/api/records/record_update_preview");
  deepEq(prev.body.fields, { title: "第一次修改" }, "预览请求基于第一次修改");
  // 预览在途时继续编辑标题。
  title.value = "第二次修改"; title.dispatchEvent({ type: "input", bubbles: true });
  prev.resolve({ ready: true, changes: [] });
  await flush(3);
  const submits = recordsCalls(scene, "record_update_submit");
  assert(submits.length === 0, "编辑内容在预览在途时已改变，不得提交旧的第一次修改\n     emitted: " + fmt(submits));
  const snap = recordsSnapshot(scene);
  eq(scene.doc.getElementById("record-title").value, "第二次修改", "第二次修改必须保留");
  eq(scene.doc.getElementById("record-rationale").value, "理由一", "提案理由保留");
  excludes(snap.flash, "已生成待审提案", "未提交成功不得显示成功反馈");
});

scenario("records_record_submit_double_click_sends_single_write", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  scene.doc.getElementById("record-title").value = "双击提交修改";
  scene.doc.getElementById("record-rationale").value = "双击理由";
  click(scene.doc.getElementById("record-submit-btn")); click(scene.doc.getElementById("record-submit-btn"));
  await flush(2);
  const previews = callsTo(scene, "/api/records/record_update_preview");
  eq(previews.length, 1, "双击记录提交只应启动一次预览/提交流程；实际请求数=" + previews.length + " bodies=" + fmt(previews.map(p => p.body)));
  previews[0].resolve({ ready: true, changes: [] });
  await flush(3);
  const submitReq = pendingOne(scene, "/api/records/record_update_submit");
  deepEq(submitReq.body, { account: 1, room: 11, record_id: 101, expected_version: 3, fields: { title: "双击提交修改" }, rationale: "双击理由", evidence_msg_uids: [] }, "唯一的记录更新提交请求");
  submitReq.resolve({ proposal_id: 91, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingCalls(scene, "/api/records/catalog");
  for (const r of quiet) r.resolve(CAT_A);
  await flush();
  eq(callsTo(scene, "/api/records/record_update_submit").length, 1, "双击后只应有一次 record_update_submit");
  const snap = recordsSnapshot(scene);
  includes(snap.flash, "已生成待审提案", "提交成功应有反馈"); includes(snap.flash, "91", "反馈包含提案编号");
});

scenario("records_record_submit_conflict_keeps_form_input", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  scene.doc.getElementById("record-title").value = "冲突修改标题";
  scene.doc.getElementById("record-rationale").value = "冲突理由";
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] });
  await flush(3);
  const submitReq = pendingOne(scene, "/api/records/record_update_submit");
  submitReq.reject(httpError(409, { error: "记录已被其他提案更新，请刷新后再试", code: "version_conflict" }));
  await flush();
  const snap = recordsSnapshot(scene);
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  assert(title && rationale, "提交冲突后编辑表单必须仍存在");
  eq(title.value, "冲突修改标题", "提交冲突后标题输入必须保留");
  eq(rationale.value, "冲突理由", "提交冲突后提案理由必须保留");
  assert(!snap.flashHidden, "提交冲突应显示错误提示"); includes(snap.flash, "记录已被其他提案更新", "显示服务端冲突原因");
  excludes(snap.flash, "已生成待审提案", "冲突时不得提示已生成提案");
  eq(callsTo(scene, "/api/records/record_update_submit").length, 1, "冲突后不得自动重发写请求");
});

scenario("records_template_history_late_old_selection_and_error_ignored", async () => {
  const scene = await recordsBootA();
  const def7 = tplDef("交接模板"); const def8 = tplDef("复盘模板");
  click(scene.doc.querySelector('[data-template-id="7"]'));
  const h1 = pendingOne(scene, "/api/records/template_history");
  click(scene.doc.querySelector('[data-template-id="8"]'));
  const h2 = pendingLast(scene, "/api/records/template_history");
  eq(h1.body.template_id, 7, "第一次历史请求模板7"); eq(h2.body.template_id, 8, "第二次历史请求模板8");
  h2.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: def8 }] });
  await flush();
  includes(recordsSnapshot(scene).templateHistory, "复盘模板", "后选模板8的历史先返回应显示");
  eq(recordsSnapshot(scene).templateDefinition, pretty(def8), "编辑区显示模板8定义");
  h1.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: def7 }] });
  await flush();
  let snap = recordsSnapshot(scene);
  includes(snap.templateHistory, "复盘模板", "模板7的迟到历史不得覆盖模板8的历史");
  excludes(snap.templateHistory, "交接模板", "旧模板历史不得出现在当前模板8下");
  // 再选一次，旧请求迟到失败也不得显示为当前模板的错误。
  click(scene.doc.querySelector('[data-template-id="7"]'));
  const h3 = pendingLast(scene, "/api/records/template_history");
  click(scene.doc.querySelector('[data-template-id="8"]'));
  const h4 = pendingLast(scene, "/api/records/template_history");
  h4.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: def8 }] });
  await flush();
  h3.reject(httpError(404, { error: "模板7历史旧错误", code: "not_found" }));
  await flush();
  snap = recordsSnapshot(scene);
  excludes(snap.flash, "模板7历史旧错误", "旧模板历史迟到的失败不得显示");
  eq(snap.templateDefinition, pretty(def8), "当前仍是模板8定义");
});

scenario("records_class_history_late_response_for_old_selection_ignored", async () => {
  const scene = await recordsBootA();
  const histSel = scene.doc.getElementById("history-class");
  setSelect(histSel, "202");
  click(scene.doc.getElementById("class-history-btn"));
  const oldReq = pendingOne(scene, "/api/records/classification_history");
  eq(oldReq.body.class_id, 202, "先查询回滚类历史");
  setSelect(histSel, "201");
  click(scene.doc.getElementById("class-history-btn"));
  const newReq = pendingLast(scene, "/api/records/classification_history");
  eq(newReq.body.class_id, 201, "后查询交接类历史");
  newReq.resolve({ "class": { class_id: 201, status: "active", head_version: 2, definition: classDef("交接类") }, history: [{ version: 2, action: "publish", status: "active", actor: "admin", created_at: TS, definition: classDef("交接类") }], lineage: [] });
  await flush();
  includes(scene.doc.getElementById("class-history").textContent, "交接类", "当前选中分类历史显示");
  oldReq.resolve({ "class": { class_id: 202, status: "active", head_version: 1, definition: classDef("回滚类") }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: classDef("回滚类") }], lineage: [] });
  await flush();
  const text = scene.doc.getElementById("class-history").textContent;
  includes(text, "交接类", "回滚类旧历史迟到不得覆盖当前交接类历史");
  excludes(text, "回滚类", "旧分类历史不得出现在当前分类下");
});

scenario("records_quiet_refresh_late_after_scope_switch_does_not_overwrite_new_catalog", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  scene.doc.getElementById("record-title").value = "触发写后安静刷新的标题";
  scene.doc.getElementById("record-rationale").value = "安静刷新理由";
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] });
  await flush(3);
  const submitReq = pendingOne(scene, "/api/records/record_update_submit");
  submitReq.resolve({ proposal_id: 92, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  deepEq({ account: quiet.body.account, room: quiet.body.room }, { account: 1, room: 11 }, "写后安静刷新请求携带甲群 scope");
  // 安静刷新在途时切换到乙群并完成乙群目录加载（此时有两个 catalog 在途，需按范围取乙群请求）。
  setSelect(scene.doc.getElementById("records-scope"), "2/22"); await flush(2);
  const reqB = pendingLast(scene, "/api/records/catalog");
  deepEq({ account: reqB.body.account, room: reqB.body.room }, { account: 2, room: 22 }, "切到乙群的 catalog 请求范围");
  eq(quiet.settled, false, "甲群安静刷新请求仍在途，用于复现迟到响应");
  reqB.resolve(CAT_B); await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.scope, "2/22", "当前为乙群"); includes(snap.list, "乙记录一", "乙群目录已加载");
  quiet.resolve(CAT_A_QUIET);
  await flush();
  snap = recordsSnapshot(scene);
  eq(snap.scope, "2/22", "甲群安静刷新迟到后仍为乙群");
  includes(snap.note, "乙账号", "范围提示仍为乙群");
  includes(snap.list, "乙记录一", "乙群列表不得被甲群安静刷新响应覆盖");
  excludes(snap.list, "A迟到安静刷新记录", "甲群安静刷新迟到响应不得渲染到乙群");
});

scenario("records_template_submit_conflict_keeps_input_and_preview", async () => {
  const scene = await recordsBootA();
  const edit1 = tplDef("待提交的模板编辑稿");
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  setInput(scene.doc.getElementById("template-definition"), pretty(edit1));
  click(scene.doc.getElementById("template-preview"));
  pendingOne(scene, "/api/records/template_preview").resolve({ preview_token: "tok-edit1", definition: edit1, changes: [{}], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  click(scene.doc.getElementById("template-submit"));
  const submitReq = pendingOne(scene, "/api/records/template_submit");
  deepEq(submitReq.body.definition, edit1, "模板提交携带预览过的编辑稿");
  submitReq.reject(httpError(409, { error: "模板定义已被他人更新，请先重新预览", code: "preview_stale" }));
  await flush();
  const snap = recordsSnapshot(scene);
  eq(snap.templateDefinition, pretty(edit1), "模板提交冲突后编辑稿必须完整保留");
  includes(snap.flash, "模板定义已被他人更新", "显示服务端冲突原因");
  excludes(snap.flash, "已生成模板提案", "冲突时不得提示已生成提案");
  eq(callsTo(scene, "/api/records/template_submit").length, 1, "冲突后不得自动重发");
});

scenario("reorg_blank_scope_clears_state_disables_ops_and_ignores_late_responses", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.getElementById("reorg-preview"));
  const oldPreview = pendingOne(scene, "/api/reorg/preview");
  click(scene.doc.getElementById("reorg-refresh"));
  const oldList = pendingOne(scene, "/api/reorg/list");
  const listsBefore = callsTo(scene, "/api/reorg/list").length;
  setSelect(scene.doc.getElementById("reorg-scope"), "");
  await flush(3);
  let snap = reorgSnapshot(scene);
  eq(snap.scope, "", "空选择不得被 Number('') 误判为第一个群");
  eq(callsTo(scene, "/api/reorg/list").length, listsBefore, "空选择后不得发出任何列表请求（更不得加载首群）");
  eq(snap.plan, "", "空选择必须清掉旧计划"); eq(snap.draft, "", "空选择必须清掉旧草稿"); eq(snap.rev, "", "空选择必须清掉旧修订");
  eq(snap.out, "", "空选择必须清掉旧预览"); eq(snap.listText, "", "空选择必须清掉旧列表"); eq(snap.status, "", "空选择清空状态提示"); assert(snap.errorHidden, "空选择不应显示旧错误");
  eq(snap.submitDisabled, true, "空选择不得送审"); eq(snap.abandonHidden, true, "空选择隐藏放弃");
  eq(scene.doc.getElementById("reorg-preview").disabled, true, "空选择禁用预览按钮");
  eq(scene.doc.getElementById("reorg-save").disabled, true, "空选择禁用保存按钮");
  oldPreview.resolve(previewOk("A-late-blank")); oldList.resolve({ items: [{ id: 11, status: "draft", revision: 1, title: "甲旧草稿" }], schema_ready: true });
  await flush(3);
  snap = reorgSnapshot(scene);
  eq(snap.plan, "", "空选择后旧预览成功不得恢复计划"); eq(snap.draft, "", "空选择后旧响应不得恢复草稿"); eq(snap.out, "", "空选择后旧响应不得恢复预览"); eq(snap.listText, "", "空选择后旧列表响应不得恢复列表");
  eq(snap.status, "", "旧响应不得写入状态"); assert(snap.errorHidden, "旧响应不得写错误"); eq(snap.submitDisabled, true, "仍不可送审");
  const totalBefore = scene.calls.length;
  click(scene.doc.getElementById("reorg-preview")); click(scene.doc.getElementById("reorg-save")); click(scene.doc.getElementById("reorg-submit"));
  await flush(3);
  eq(scene.calls.length, totalBefore, "空选择时强制点击预览/保存/送审均不得发出 API 请求");
});

scenario("records_retire_preview_edit_during_flight_does_not_submit_old_snapshot", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const def = scene.doc.getElementById("template-definition");
  setInput(def, pretty(tplDef("停用请求前稿A")));
  click(scene.doc.getElementById("template-retire"));
  const preview = pendingOne(scene, "/api/records/template_retire_preview");
  eq(preview.body.template_id, 7, "停用预览绑定当前模板");
  setInput(def, pretty(tplDef("停用预览在途继续编辑B")));
  preview.resolve({ expected_head: 2, preview_token: "tok-retire-old", warnings: [] });
  await flush(5);
  eq(callsTo(scene, "/api/records/template_retire_submit").length, 0, "停用预览在途编辑后不得继续发出停用写请求");
  eq(def.value, pretty(tplDef("停用预览在途继续编辑B")), "编辑 B 保留");
  excludes(recordsSnapshot(scene).flash, "已生成停用模板提案", "不得提示旧快照停用提案已生成");
});

scenario("records_retire_late_network_error_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const def = scene.doc.getElementById("template-definition");
  setInput(def, pretty(tplDef("停用网络失败前A")));
  click(scene.doc.getElementById("template-retire"));
  const preview = pendingOne(scene, "/api/records/template_retire_preview");
  setInput(def, pretty(tplDef("停用失败后继续编辑B")));
  preview.reject(new Error("retire-network-old-A"));
  await flush(5);
  const snap = recordsSnapshot(scene);
  eq(def.value, pretty(tplDef("停用失败后继续编辑B")), "编辑 B 保留");
  excludes(snap.flash, "retire-network-old-A", "旧停用快照的迟到网络失败不得显示在新编辑下");
  excludes(snap.flash, "停用未完成", "旧停用失败不得触发外层错误提示");
});

scenario("records_restore_preview_edit_during_flight_does_not_submit_old_snapshot", async () => {
  const scene = await recordsBootA();
  const hist = { template: { head_version: 2 }, history: [
    { version: 2, action: "publish", status: "active", actor: "admin", created_at: TS, definition: tplDef("交接模板") },
    { version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: tplDef("旧交接模板") } ] };
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"), hist);
  const restoreBtn = scene.doc.querySelector('[data-restore-template="7"][data-source-version="1"]');
  assert(restoreBtn, "历史列表应提供回退到 v1 的按钮");
  const def = scene.doc.getElementById("template-definition");
  setInput(def, pretty(tplDef("回退流程前编辑A")));
  click(restoreBtn);
  const preview = pendingOne(scene, "/api/records/template_restore_preview");
  eq(preview.body.template_id, 7, "回退预览绑定模板 7");
  setInput(def, pretty(tplDef("回退预览在途继续编辑B")));
  preview.resolve({ preview_token: "tok-restore-old", expected_head: 2 });
  await flush(5);
  eq(callsTo(scene, "/api/records/template_restore_submit").length, 0, "回退预览在途编辑后不得继续发出回退写请求");
  eq(def.value, pretty(tplDef("回退预览在途继续编辑B")), "编辑 B 保留");
  excludes(recordsSnapshot(scene).flash, "已生成模板回退提案", "不得提示旧快照回退提案已生成");
});

scenario("records_template_submit_success_edit_during_quiet_refresh_does_not_rebind_templateHead", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const def = scene.doc.getElementById("template-definition");
  setInput(def, pretty(tplDef("待提交模板稿A")));
  click(scene.doc.getElementById("template-preview"));
  pendingOne(scene, "/api/records/template_preview").resolve({ preview_token: "tok-T-old", definition: tplDef("待提交模板稿A"), changes: [{}], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  click(scene.doc.getElementById("template-submit"));
  const submitReq = pendingOne(scene, "/api/records/template_submit");
  submitReq.resolve({ proposal_id: 81, created: true, preview: { template_id: 7, expected_head: 2 } });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  setInput(def, pretty(tplDef("提交响应等待刷新时继续编辑B")));
  quiet.resolve(CAT_A);
  await flush(5);
  let snap = recordsSnapshot(scene);
  eq(snap.templateDefinition, pretty(tplDef("提交响应等待刷新时继续编辑B")), "旧提交响应的续步不得覆盖刷新期间的编辑 B");
  eq(snap.templateSubmitDisabled, true, "新编辑尚未预览不得直接提交");
  click(scene.doc.getElementById("template-preview"));
  const next = pendingOne(scene, "/api/records/template_preview");
  deepEq(next.body.definition, tplDef("提交响应等待刷新时继续编辑B"), "新预览携带编辑 B");
  eq(next.body.expected_head, 1, "编辑代次已变，旧提交的续步不得把 templateHead 改成 2");
});

scenario("records_template_submit_success_during_new_edit_keeps_new_preview_and_acknowledges", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const def = scene.doc.getElementById("template-definition");
  const editA = tplDef("已发送模板稿A"); const editB = tplDef("发送后在途新编辑B");
  setInput(def, pretty(editA));
  click(scene.doc.getElementById("template-preview"));
  pendingOne(scene, "/api/records/template_preview").resolve({ preview_token: "tok-A", definition: editA, changes: [{}], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  click(scene.doc.getElementById("template-submit"));
  const oldWrite = pendingOne(scene, "/api/records/template_submit");
  eq(oldWrite.body.preview_token, "tok-A", "旧写在途请求 token A");
  setInput(def, pretty(editB));
  click(scene.doc.getElementById("template-preview"));
  const newPreview = pendingOne(scene, "/api/records/template_preview");
  eq(JSON.stringify(newPreview.body.definition), JSON.stringify(editB), "新预览请求携带 B");
  newPreview.resolve({ preview_token: "tok-B-new", definition: editB, changes: [{}], warnings: [], impact: { records_total: 2, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  eq(recordsSnapshot(scene).templateSubmitDisabled, false, "B 的新预览已通过可提交");
  oldWrite.resolve({ proposal_id: 72, created: true, preview: { template_id: 7, expected_head: 2 } });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  quiet.resolve(CAT_A);
  await flush(5);
  let snap = recordsSnapshot(scene);
  includes(snap.flash, "72", "旧快照写入成功后仍须如实告知提案编号，不能静默丢失成功");
  includes(snap.flash, "已生成模板提案", "旧快照写入成功反馈");
  includes(snap.flash, "已变化", "并说明当前编辑已不同于发送时快照");
  eq(snap.templateDefinition, pretty(editB), "新的编辑 B 必须保留");
  eq(snap.templatePreviewHidden, false, "旧提交成功不得清掉 B 已通过的新预览");
  eq(snap.templateSubmitDisabled, false, "B 的新预览仍可提交");
  click(scene.doc.getElementById("template-submit"));
  const nextWrite = pendingOne(scene, "/api/records/template_submit");
  eq(nextWrite.body.preview_token, "tok-B-new", "旧写完成后再次提交必须使用 B 自己的新预览 token");
  deepEq(nextWrite.body.definition, editB, "再次提交的是当前编辑 B");
  eq(nextWrite.body.expected_head, 1, "旧写结果不得把仍在用的 templateHead 改写为 2");
});

scenario("records_record_preview_late_network_error_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title");
  setInput(title, "第一次修改");
  click(scene.doc.getElementById("record-preview-btn"));
  const preview = pendingOne(scene, "/api/records/record_update_preview");
  deepEq(preview.body.fields, { title: "第一次修改" }, "预览请求为第一次修改");
  setInput(title, "预览在途继续修改的B");
  preview.reject(new Error("net-preview-old-A"));
  await flush(3);
  const snap = recordsSnapshot(scene);
  eq(title.value, "预览在途继续修改的B", "新编辑 B 保留");
  excludes(snap.flash, "net-preview-old-A", "旧预览的网络失败不得显示在编辑代次已变的界面");
  excludes(snap.flash, "校验未通过", "外层 catch 不得给过期预览报错");
  eq(snap.flashHidden, true, "没有当前错误时 flash 应保持隐藏");
});

scenario("records_record_submit_late_network_error_during_preview_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  setInput(title, "第一次修改"); setInput(rationale, "提交理由");
  click(scene.doc.getElementById("record-submit-btn"));
  const preview = pendingOne(scene, "/api/records/record_update_preview");
  setInput(title, "提交预览在途继续修改的B");
  preview.reject(new Error("net-submit-preview-old-A"));
  await flush(3);
  const snap = recordsSnapshot(scene);
  eq(title.value, "提交预览在途继续修改的B", "新编辑 B 保留"); eq(rationale.value, "提交理由", "理由保留");
  eq(callsTo(scene, "/api/records/record_update_submit").length, 0, "预览失败不得写");
  excludes(snap.flash, "net-submit-preview-old-A", "旧快照预览的网络失败不得污染新编辑");
  excludes(snap.flash, "提交未完成", "外层 catch 不得显示过期提交错误");
  eq(snap.flashHidden, true, "无当前错误时保持隐藏");
});

scenario("records_record_submit_late_network_error_during_write_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  setInput(title, "第一次修改"); setInput(rationale, "提交理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] });
  await flush(3);
  const write = pendingOne(scene, "/api/records/record_update_submit");
  setInput(title, "写入在途继续修改的B");
  write.reject(new Error("net-record-write-old-A"));
  await flush(3);
  const snap = recordsSnapshot(scene);
  eq(title.value, "写入在途继续修改的B", "写失败后新编辑 B 保留"); eq(rationale.value, "提交理由", "理由保留");
  excludes(snap.flash, "net-record-write-old-A", "旧快照写入的网络失败不得显示为当前 B 的错误");
  excludes(snap.flash, "提交未完成", "外层 catch 不得给过期写入报错");
  excludes(snap.flash, "已生成待审提案", "失败不得提示成功");
  eq(callsTo(scene, "/api/records/record_update_submit").length, 1, "失败不自动重发");
  eq(snap.flashHidden, true, "无当前错误时保持隐藏");
});

scenario("records_record_submit_success_during_new_edit_keeps_input_and_acknowledges", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  setInput(title, "将发送的修改稿A"); setInput(rationale, "提交理由A");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] });
  await flush(3);
  const write = pendingOne(scene, "/api/records/record_update_submit");
  eq(JSON.stringify(write.body.fields), JSON.stringify({ title: "将发送的修改稿A" }), "写请求基于发送时的稿 A");
  eq(write.body.rationale, "提交理由A", "写请求理由为发送时的 A");
  setInput(title, "写入在途继续编辑的B");
  write.resolve({ proposal_id: 93, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  quiet.resolve(CAT_A_NEW);
  await flush(3);
  let snap = recordsSnapshot(scene);
  eq(title.value, "写入在途继续编辑的B", "成功响应不得把新编辑 B 覆盖为已提交稿 A");
  eq(rationale.value, "提交理由A", "当前理由输入保留");
  includes(snap.flash, "已生成待审提案", "旧快照确已写入成功，须如实反馈"); includes(snap.flash, "93", "成功反馈包含提案编号");
  includes(snap.flash, "当前编辑内容", "成功反馈说明发送时的稿与当前编辑不同");
  eq(callsTo(scene, "/api/records/record_update_submit").length, 1, "写入期间继续编辑不得自动重发");
});

scenario("records_record_archive_late_network_error_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  setInput(rationale, "归档理由");
  click(scene.doc.getElementById("record-archive-btn"));
  const preview = pendingOne(scene, "/api/records/record_archive_preview");
  setInput(title, "归档预览在途继续编辑不归档此稿");
  preview.reject(new Error("net-archive-old-A"));
  await flush(3);
  const snap = recordsSnapshot(scene);
  eq(title.value, "归档预览在途继续编辑不归档此稿", "新编辑保留"); eq(rationale.value, "归档理由", "归档理由输入保留");
  eq(callsTo(scene, "/api/records/record_archive_submit").length, 0, "编辑代次改变后不得继续发送归档写请求");
  excludes(snap.flash, "net-archive-old-A", "旧归档快照的网络失败不得显示在新编辑下");
  excludes(snap.flash, "归档未完成", "外层 catch 不得报过期归档错误");
  eq(snap.flashHidden, true, "无当前错误时保持隐藏");
});

scenario("records_open_record_in_flight_typing_preserves_edit_and_stays_on_original", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题一"));
  const title = scene.doc.getElementById("record-title");
  setInput(title, "先修改但未提交");
  deepEq(scene.replaced, ["/records?account=1&room=11&record_id=101"], "首次打开只更新一次地址栏");
  click(scene.doc.querySelector('[data-record-id="102"]'));
  const req = pendingOne(scene, "/api/records/record_get");
  eq(req.body.record_id, 102, "点击记录二发出读取 102");
  setInput(title, "载入二返回前继续写字");
  req.resolve(recordInfo(102, "记录二迟到标题"));
  await flush(3);
  eq(title.value, "载入二返回前继续写字", "在途编辑不得被迟到的 record_get 响应覆盖");
  let snap = recordsSnapshot(scene);
  includes(snap.detail, "原题一", "仍停留在原记录一的表单"); excludes(snap.detail, "记录二迟到标题", "迟到载入不得把详情切到记录二");
  deepEq(scene.replaced, ["/records?account=1&room=11&record_id=101"], "被编辑代次淘汰的载入响应不得更新地址栏");
  eq(title.value, "载入二返回前继续写字", "输入仍在");
});

scenario("records_open_record_late_network_error_after_edit_not_shown", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题一"));
  const title = scene.doc.getElementById("record-title");
  click(scene.doc.querySelector('[data-record-id="102"]'));
  const req = pendingOne(scene, "/api/records/record_get");
  setInput(title, "打开二在途继续写的输入");
  req.reject(new Error("net-open-old-A"));
  await flush(3);
  const snap = recordsSnapshot(scene);
  eq(title.value, "打开二在途继续写的输入", "旧打开失败不得清掉当前编辑");
  includes(snap.detail, "原题一", "仍留在原记录一");
  excludes(snap.flash, "net-open-old-A", "旧记录的迟到读取网络失败不得显示为当前编辑错误");
  excludes(snap.flash, "请求失败", "不得触发通用读取失败提示");
  eq(snap.flashHidden, true, "flash 保持隐藏");
});

scenario("records_record_list_add_then_remove_during_preview_is_new_edit_generation", async () => {
  const scene = await recordsBootA();
  const info = recordInfo(101, "原题");
  const field = { name: "scores", label: "评分项", type: "list", required: false, constraints: { item_type: "number", max_items: 5 } };
  info.template.definition.fields.push(field);
  info.values = { owner: "甲", scores: [1] }; info.record.values = info.values; info.fields.push({ name: "scores", label: "评分项", type: "number", value: [1] });
  await recordsOpenRecord(scene, 101, info);
  const form = scene.doc.getElementById("record-editor-form");
  const title = scene.doc.getElementById("record-title");
  setInput(title, "列表编辑发生前的修改");
  eq(scene.doc.getElementById("record-preview-result").hidden, true, "初始预览框隐藏");
  click(scene.doc.getElementById("record-preview-btn"));
  const preview = pendingOne(scene, "/api/records/record_update_preview");
  const add = form.querySelector("[data-list-add]"); assert(add, "数字列表应有添加按钮");
  click(add);
  let rows = form.querySelectorAll("[data-list-item]");
  eq(rows.length, 2, "点击添加后出现第二行");
  const newInput = rows[1].querySelector("[data-list-item-value]"); assert(newInput, "新行有输入框");
  click(rows[1].querySelector("[data-list-remove]"));
  rows = form.querySelectorAll("[data-list-item]"); eq(rows.length, 1, "删除新空行后回到一行");
  eq(title.value, "列表编辑发生前的修改", "标题输入保留");
  preview.resolve({ ready: true, changes: [] });
  await flush(3);
  eq(scene.doc.getElementById("record-preview-result").hidden, true, "列表增删即使数值回到原样也改变了编辑代次，旧预览响应不得显示");
  eq(callsTo(scene, "/api/records/record_update_submit").length, 0, "旧预览不得直接写");
});

scenario("records_merge_edit_after_preview_hides_stale_result_and_requires_new_preview", async () => {
  const scene = await recordsBootA();
  const edit1 = classDef("用户合并编辑稿1"); const norm = classDef("服务端规范化稿"); const edit2 = classDef("后续编辑稿2");
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const def = scene.doc.getElementById("merge-definition");
  setInput(def, pretty(edit1));
  click(scene.doc.getElementById("merge-preview"));
  const req = pendingOne(scene, "/api/records/classification_merge_preview");
  deepEq(req.body.definition, edit1, "合并预览携带用户稿");
  req.resolve({ definition: norm, preview_token: "tok-M1", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.mergeResultHidden, false, "预览成功后显示结果"); eq(snap.mergeSubmitDisabled, false, "预览成功后允许提交");
  const normText = def.value;
  setInput(def, pretty(edit2));
  snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, pretty(edit2), "新编辑保留");
  eq(snap.mergeResultHidden, true, "合并定义一编辑，旧预览结果必须隐藏，不能继续展示为当前稿的预览");
  eq(snap.mergeSubmitDisabled, true, "旧预览 token 失效");
  setInput(def, normText);
  snap = recordsSnapshot(scene);
  eq(snap.mergeResultHidden, true, "A→B→A 回到已规范化文本也不得复用旧预览结果");
  eq(snap.mergeSubmitDisabled, true, "A→B→A 必须重新预览");
  click(scene.doc.getElementById("merge-submit"));
  await flush(3);
  eq(callsTo(scene, "/api/records/classification_merge_submit").length, 0, "无新预览时不得合并提交");
});

scenario("records_split_edit_after_preview_hides_stale_result_and_requires_new_preview", async () => {
  const scene = await recordsBootA();
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  const newDefs = scene.doc.getElementById("split-new-definitions");
  const edit1 = [classDef("拆分新类稿A")]; const edit2 = [classDef("拆分后续编辑稿B")];
  setInput(newDefs, pretty(edit1));
  click(scene.doc.getElementById("split-preview"));
  const req = pendingOne(scene, "/api/records/classification_split_preview");
  deepEq(req.body.new_definitions, edit1, "拆分预览携带新类稿 A");
  const normSource = classDef("服务端规范化源稿"); const normNew = [classDef("服务端规范化新类")];
  req.resolve({ preview_token: "tok-S1", source_class_id: 201, source_status: "retired", source_definition: normSource, new_definitions: normNew, impact: { source: { before: { count: 2 }, after: { count: 1 } }, new_classes: [{ matched: { count: 1 } }] }, warnings: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.splitResultHidden, false, "拆分预览成功后显示结果"); eq(snap.splitSubmitDisabled, false, "成功后允许提交");
  const normNewText = newDefs.value;
  setInput(newDefs, pretty(edit2));
  snap = recordsSnapshot(scene);
  eq(snap.splitNewDefinitions, pretty(edit2), "新编辑保留");
  eq(snap.splitResultHidden, true, "拆分定义一编辑，旧预览结果必须隐藏");
  eq(snap.splitSubmitDisabled, true, "旧拆分预览 token 失效");
  setInput(newDefs, normNewText);
  snap = recordsSnapshot(scene);
  eq(snap.splitResultHidden, true, "回到旧文本也不得显示旧拆分预览"); eq(snap.splitSubmitDisabled, true, "回到旧文本也必须重新预览");
  click(scene.doc.getElementById("split-submit"));
  await flush(3);
  eq(callsTo(scene, "/api/records/classification_split_submit").length, 0, "无新预览时不得拆分提交");
});

scenario("records_quiet_refresh_redraw_preserves_inflight_edits_across_panels", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const title = scene.doc.getElementById("record-title"); const rationale = scene.doc.getElementById("record-rationale");
  setInput(title, "写后刷新期间保留的记录修改"); setInput(rationale, "写后刷新理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] });
  await flush(3);
  pendingOne(scene, "/api/records/record_update_submit").resolve({ proposal_id: 111, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const tplEdit = tplDef("安静刷新在途继续编辑的模板稿");
  setInput(scene.doc.getElementById("template-definition"), pretty(tplEdit));
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); assert(sourceBox, "合并来源复选框 202");
  sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const mergeEdit = classDef("安静刷新在途继续编辑的合并稿");
  setInput(scene.doc.getElementById("merge-definition"), pretty(mergeEdit));
  setSelect(scene.doc.getElementById("split-source"), "202");
  const splitSourceText = scene.doc.getElementById("split-source-definition").value;
  const splitEdit = [classDef("安静刷新在途继续编辑的拆分新类")];
  setInput(scene.doc.getElementById("split-new-definitions"), pretty(splitEdit));
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  deepEq(JSON.parse(JSON.stringify(scene.storage.dump())), { "studio.scope": "1/11" }, "仅保存范围选择，不把编辑稿写进存储");
  quiet.resolve(CAT_A_NEW);
  await flush(5);
  const snap = recordsSnapshot(scene);
  eq(title.value, "写后刷新期间保留的记录修改", "安静刷新重绘不得覆盖记录编辑");
  eq(rationale.value, "写后刷新理由", "记录理由输入保留");
  eq(snap.templateDefinition, pretty(tplEdit), "安静刷新重绘模板列表不得覆盖模板编辑稿");
  eq(snap.templatePreviewHidden, true, "模板旧预览仍隐藏");
  eq(snap.mergeDefinition, pretty(mergeEdit), "renderClasses(true) 重绘不得覆盖合并定义稿");
  eq(snap.splitSourceDefinition, splitSourceText, "renderClasses(true) 不得重新预填拆分源定义而覆盖当前稿");
  eq(snap.splitNewDefinitions, pretty(splitEdit), "renderClasses(true) 不得覆盖拆分新类编辑稿");
  const refreshedSource = scene.doc.querySelector('[data-merge-source][value="202"]');
  assert(refreshedSource, "重绘后仍有来源 202 复选框");
  eq(refreshedSource.checked, true, "重绘合并来源必须保留勾选状态");
  eq(scene.doc.getElementById("merge-target").value, "201", "重绘后合并目标保持 201");
  eq(scene.doc.getElementById("split-source").value, "202", "重绘后拆分源保持 202");
  eq(scene.doc.getElementById("split-source-status").value, "retired", "重绘后拆分源状态保持");
  eq(snap.mergeSubmitDisabled, true, "重绘后合并旧预览仍不可提交");
  eq(snap.splitSubmitDisabled, true, "重绘后拆分旧预览仍不可提交");
  includes(snap.list, "甲A新目录记录", "安静刷新仍应更新目录列表");
  eq(snap.scope, "1/11", "范围不变");
});

scenario("records_merge_submit_success_during_new_edit_keeps_new_preview_and_acknowledges", async () => {
  const scene = await recordsBootA();
  const edit1 = classDef("合并写稿1"); const norm1 = classDef("规范化合并稿1"); const edit2 = classDef("合并写后的新编辑稿2"); const norm2 = classDef("规范化新稿2");
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const def = scene.doc.getElementById("merge-definition");
  const preview1 = { definition: norm1, preview_token: "tok-M1", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] };
  setInput(def, pretty(edit1)); click(scene.doc.getElementById("merge-preview")); pendingOne(scene, "/api/records/classification_merge_preview").resolve(preview1); await flush();
  click(scene.doc.getElementById("merge-submit"));
  const oldWrite = pendingOne(scene, "/api/records/classification_merge_submit");
  eq(oldWrite.body.preview_token, "tok-M1", "旧合并写绑定预览 token M1");
  setInput(def, pretty(edit2));
  click(scene.doc.getElementById("merge-preview"));
  const newPreviewReq = pendingOne(scene, "/api/records/classification_merge_preview");
  deepEq(newPreviewReq.body.definition, edit2, "写请求在途时的新预览携带编辑稿2");
  newPreviewReq.resolve({ definition: norm2, preview_token: "tok-M2", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 4 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, pretty(norm2), "新预览规范化稿2"); eq(snap.mergeResultHidden, false, "新预览结果可见"); eq(snap.mergeSubmitDisabled, false, "新预览允许提交");
  oldWrite.resolve({ proposal_id: 95, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog"); quiet.resolve(CAT_A); await flush(5);
  snap = recordsSnapshot(scene);
  includes(snap.flash, "已生成分类合并提案", "旧写成功须如实反馈"); includes(snap.flash, "95", "反馈提案编号"); includes(snap.flash, "已变化", "说明当前稿不同于发送时稿");
  eq(snap.mergeDefinition, pretty(norm2), "旧写成功不得清掉或覆盖新编辑稿2");
  eq(snap.mergeResultHidden, false, "旧写成功不得隐藏稿2的新预览结果");
  eq(snap.mergeSubmitDisabled, false, "旧写成功不得使稿2的新预览失效");
  click(scene.doc.getElementById("merge-submit"));
  const next = pendingOne(scene, "/api/records/classification_merge_submit");
  eq(next.body.preview_token, "tok-M2", "旧写完成后新提交必须用新预览 token M2");
  deepEq(next.body.definition, norm2, "新提交携带规范化稿2");
});

scenario("records_retire_submit_success_during_new_edit_keeps_edit_and_acknowledges", async () => {
  const scene = await recordsBootA();
  await recordsSelectTemplate(scene, 7, tplDef("交接模板"));
  const def = scene.doc.getElementById("template-definition");
  setInput(def, pretty(tplDef("停用发送稿A")));
  setInput(scene.doc.getElementById("template-rationale"), "停用理由A");
  click(scene.doc.getElementById("template-retire"));
  pendingOne(scene, "/api/records/template_retire_preview").resolve({ expected_head: 2, preview_token: "tok-ret-A", warnings: [] });
  await flush(3);
  const write = pendingOne(scene, "/api/records/template_retire_submit");
  eq(write.body.preview_token, "tok-ret-A", "停用写请求使用预览 token");
  eq(write.body.rationale, "停用理由A", "停用写请求使用点击时的理由");
  setInput(def, pretty(tplDef("停用写请求在途继续编辑B")));
  write.resolve({ proposal_id: 96, created: true, review_status: "pending" });
  await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog"); quiet.resolve(CAT_A); await flush(5);
  const snap = recordsSnapshot(scene);
  eq(snap.templateDefinition, pretty(tplDef("停用写请求在途继续编辑B")), "停用写成功不得覆盖在途新编辑 B");
  includes(snap.flash, "已生成停用模板提案", "旧停用写成功须反馈"); includes(snap.flash, "96", "反馈提案编号"); includes(snap.flash, "已变化", "说明当前稿已变化");
  eq(callsTo(scene, "/api/records/template_retire_submit").length, 1, "只发一次停用写请求");
});

scenario("records_quiet_refresh_class_head_changes_invalidate_old_merge_and_split_bindings", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const mdef = scene.doc.getElementById("merge-definition");
  setInput(mdef, pretty(classDef("有旧预览的合并稿")));
  click(scene.doc.getElementById("merge-preview"));
  pendingOne(scene, "/api/records/classification_merge_preview").resolve({ definition: classDef("服务端合并规范稿"), preview_token: "tok-M-old", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  const sdefs = scene.doc.getElementById("split-new-definitions");
  setInput(sdefs, pretty([classDef("有旧预览的拆分新类")]));
  click(scene.doc.getElementById("split-preview"));
  pendingOne(scene, "/api/records/classification_split_preview").resolve({ preview_token: "tok-S-old", source_class_id: 201, source_status: "retired", source_definition: classDef("服务端拆分源规范稿"), new_definitions: [classDef("服务端拆分新类规范稿")], impact: { source: { before: { count: 2 }, after: { count: 1 } }, new_classes: [{ matched: { count: 1 } }] }, warnings: [] });
  await flush();
  let snap = recordsSnapshot(scene);
  eq(snap.mergeResultHidden, false, "安静刷新前合并预览有效"); eq(snap.mergeSubmitDisabled, false, "安静刷新前合并可提交");
  eq(snap.splitResultHidden, false, "安静刷新前拆分预览有效"); eq(snap.splitSubmitDisabled, false, "安静刷新前拆分可提交");
  const mergedText = snap.mergeDefinition; const splitSrcText = snap.splitSourceDefinition; const splitNewText = snap.splitNewDefinitions;
  setInput(scene.doc.getElementById("record-title"), "触发写后安静刷新的记录标题"); setInput(scene.doc.getElementById("record-rationale"), "触发安静刷新理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] }); await flush(3);
  pendingOne(scene, "/api/records/record_update_submit").resolve({ proposal_id: 112, created: true, review_status: "pending" }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  quiet.resolve(CAT_A_NEW); await flush(5);
  snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, mergedText, "分类头版本变化不得覆盖用户合并定义稿");
  eq(snap.splitSourceDefinition, splitSrcText, "分类头版本变化不得覆盖用户拆分源稿"); eq(snap.splitNewDefinitions, splitNewText, "分类头版本变化不得覆盖用户拆分新类稿");
  eq(snap.mergeResultHidden, true, "合并目标类 head 从 v2 变 v3 后旧合并预览必须隐藏"); eq(snap.mergeSubmitDisabled, true, "旧合并预览 token 不得再用于提交");
  eq(snap.splitResultHidden, true, "拆分源类 head 从 v2 变 v3 后旧拆分预览必须隐藏"); eq(snap.splitSubmitDisabled, true, "旧拆分预览 token 不得再用于提交");
  const mergeWritesBefore = callsTo(scene, "/api/records/classification_merge_submit").length; const splitWritesBefore = callsTo(scene, "/api/records/classification_split_submit").length;
  click(scene.doc.getElementById("merge-submit")); click(scene.doc.getElementById("split-submit")); await flush(3);
  eq(callsTo(scene, "/api/records/classification_merge_submit").length, mergeWritesBefore, "旧合并预览失效后强制点击也不得写");
  eq(callsTo(scene, "/api/records/classification_split_submit").length, splitWritesBefore, "旧拆分预览失效后强制点击也不得写");
});

scenario("reorg_edit_explicitly_invalidates_old_preview_output_until_fresh_preview", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  let snap = reorgSnapshot(scene);
  assert(snap.out.length > 0, "载入草稿有预览输出"); eq(snap.outHidden, false, "有效预览输出可见");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_B), "编辑 B 保留"); eq(snap.submitDisabled, true, "旧预览不可用于新稿送审");
  eq(snap.outHidden, true, "一旦编辑，旧预览内容必须隐藏作废，不能继续当成当前稿的预览展示");
  eq(snap.outStale, "true", "输出节点必须显式标记为已失效");
  includes(snap.status, "失效", "状态区明确告知旧预览已失效，需要重新预览");
  click(scene.doc.getElementById("reorg-preview"));
  const req = pendingOne(scene, "/api/reorg/preview"); deepEq(req.body.plan, PLAN_B, "预览请求为当前 B");
  eq(reorgSnapshot(scene).outHidden, true, "新预览返回前旧内容仍不得显示");
  req.resolve(previewOk("B-live")); await flush();
  snap = reorgSnapshot(scene);
  eq(snap.outHidden, false, "新的当前稿预览返回后才重新显示输出"); eq(snap.outStale, "", "新预览清除失效标记");
  includes(snap.status, "尚未保存", "新预览明确尚未绑定已保存草稿修订");
});

scenario("reorg_edit_invalidates_preview_after_A_B_A_without_accepting_late_old_result", async () => {
  const scene = await reorgBootA();
  await reorgLoadDraft(scene, 11, draftPayload(11, 1, PLAN_A, previewOk("A1")));
  const oldOut = reorgSnapshot(scene).out;
  click(scene.doc.getElementById("reorg-preview"));
  const req = pendingOne(scene, "/api/reorg/preview");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  let mid = reorgSnapshot(scene); eq(mid.outHidden, true, "B 阶段旧预览隐藏作废"); eq(mid.outStale, "true", "B 阶段显式标记旧预览失效");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_A));
  let snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_A), "A→B→A 文本恢复");
  eq(snap.outHidden, true, "A→B→A 后旧预览仍作废，不能因文本相同恢复"); eq(snap.outStale, "true", "A→B→A 后仍为失效标记");
  eq(snap.submitDisabled, true, "A→B→A 后不得直接送审");
  req.resolve(previewOk("A-late")); await flush();
  snap = reorgSnapshot(scene);
  eq(snap.out, oldOut, "迟到响应不得把旧输出内容改写为当前预览"); eq(snap.outHidden, true, "迟到响应后输出仍隐藏作废");
  eq(snap.submitDisabled, true, "迟到响应不得启用送审"); excludes(snap.status, "预览通过", "迟到预览不得提示通过");
  click(scene.doc.getElementById("reorg-preview")); const fresh = pendingOne(scene, "/api/reorg/preview"); fresh.resolve(previewOk("A-fresh")); await flush();
  eq(reorgSnapshot(scene).outHidden, false, "重新预览当前代次成功才显示"); eq(reorgSnapshot(scene).outStale, "", "重新预览清除失效标记");
});

scenario("reorg_list_failures_do_not_pollute_new_or_unsaved_edit_prompts", async () => {
  const scene = await reorgBootA();
  click(scene.doc.getElementById("reorg-refresh"));
  const cleanList = pendingOne(scene, "/api/reorg/list");
  cleanList.reject(httpError(503, { error: "列表暂时不可用-正常应提示", code: "unavailable" }));
  await flush();
  let snap = reorgSnapshot(scene);
  assert(!snap.errorHidden, "无编辑时列表失败应正常提示"); includes(snap.error, "列表暂时不可用-正常应提示", "显示列表失败原因");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  snap = reorgSnapshot(scene);
  assert(snap.errorHidden, "开始编辑新输入后旧列表错误必须清除");
  click(scene.doc.getElementById("reorg-refresh"));
  const inFlight = pendingOne(scene, "/api/reorg/list");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  inFlight.reject(httpError(503, { error: "列表在途编辑后的旧失败-不应显示", code: "unavailable" }));
  await flush();
  snap = reorgSnapshot(scene);
  assert(snap.errorHidden, "列表请求发出后编辑代次已变，迟到的列表失败不得污染新输入");
  eq(snap.error, "", "错误区不得写入旧列表失败"); eq(snap.plan, pretty(PLAN_C), "新输入 C 保留");
  excludes(snap.status, "旧失败", "状态提示也不得写入旧列表失败");
  click(scene.doc.getElementById("reorg-refresh"));
  const dirtyList = pendingOne(scene, "/api/reorg/list");
  dirtyList.reject(httpError(503, { error: "未保存新稿上的列表失败-不应显示", code: "unavailable" }));
  await flush();
  snap = reorgSnapshot(scene);
  assert(snap.errorHidden, "当前有未保存新稿时，列表失败不得覆盖编辑提示");
  eq(snap.error, "", "错误区保持空"); eq(snap.plan, pretty(PLAN_C), "新稿输入仍在");
  includes(snap.status, "失效", "当前输入自己的旧预览失效提示仍在");
});

scenario("reorg_compensate_late_failure_after_edit_does_not_pollute_new_input", async () => {
  const scene = await reorgBootA([{ id: 31, status: "applied", revision: 3, title: "已应用变更", proposal_id: 41 }]);
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  const comp = scene.doc.querySelector('[data-comp="31"]'); assert(comp, "已应用变更集应有补偿按钮");
  click(comp);
  const req = pendingOne(scene, "/api/reorg/compensate");
  eq(req.body.changeset_id, 31, "补偿请求指向已应用变更集 31");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.reject(httpError(409, { error: "旧补偿失败-不应显示", code: "revision_conflict" }));
  await flush(3);
  const snap = reorgSnapshot(scene);
  eq(snap.plan, pretty(PLAN_C), "补偿在途继续编辑的 C 保留");
  assert(snap.errorHidden, "补偿迟到失败不得写入新输入的错误区");
  excludes(snap.error, "旧补偿失败-不应显示", "旧补偿错误文本不得显示");
  excludes(snap.status, "旧补偿失败-不应显示", "状态提示不得出现旧补偿错误");
  eq(snap.plan, pretty(PLAN_C), "输入 C 未被覆盖");
});

scenario("reorg_compensate_success_during_new_edit_keeps_input_and_acknowledges_proposal", async () => {
  const scene = await reorgBootA([{ id: 31, status: "applied", revision: 3, title: "已应用变更", proposal_id: 41 }]);
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_B));
  click(scene.doc.querySelector('[data-comp="31"]'));
  const req = pendingOne(scene, "/api/reorg/compensate");
  setInput(scene.doc.getElementById("reorg-plan"), pretty(PLAN_C));
  req.resolve({ proposal_id: 88, changeset_id: 31, status: "pending_review" });
  await flush(3);
  const listReq = pendingOne(scene, "/api/reorg/list");
  eq(reorgSnapshot(scene).plan, pretty(PLAN_C), "补偿成功不得覆盖在途新输入 C");
  includes(reorgSnapshot(scene).status, "88", "补偿成功应如实反馈已生成提案编号 88");
  includes(reorgSnapshot(scene).status, "已保留", "并说明当前新输入已保留而非已提交");
  listReq.reject(httpError(503, { error: "补偿后的列表刷新失败-不应覆盖提示", code: "unavailable" }));
  await flush(3);
  const snap = reorgSnapshot(scene);
  assert(snap.errorHidden, "写后列表刷新失败不得污染当前输入提示");
  eq(snap.plan, pretty(PLAN_C), "输入 C 仍保留"); includes(snap.status, "88", "仍保留补偿成功反馈");
});

scenario("records_class_history_same_value_ABA_change_invalidates_old_request", async () => {
  const scene = await recordsBootA();
  const histSel = scene.doc.getElementById("history-class"); const box = scene.doc.getElementById("class-history");
  setSelect(histSel, "202"); click(scene.doc.getElementById("class-history-btn"));
  const oldReq = pendingOne(scene, "/api/records/classification_history"); eq(oldReq.body.class_id, 202, "请求 202 历史");
  setSelect(histSel, "201"); setSelect(histSel, "202");
  eq(box.textContent, "", "改变历史分类选择即清空旧展示，不能把旧分类历史说成新选择");
  oldReq.resolve({ "class": { class_id: 202, status: "active", head_version: 1, definition: classDef("回滚类") }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: classDef("回滚类"), reason: "旧请求迟到响应" }], lineage: [] });
  await flush();
  excludes(box.textContent, "旧请求迟到响应", "下拉离开再回到同值 202 改变了选择代次，旧请求响应必须拒绝");
  excludes(box.textContent, "回滚类", "旧历史不得渲染在当前空历史区");
  click(scene.doc.getElementById("class-history-btn"));
  const fresh = pendingOne(scene, "/api/records/classification_history"); eq(fresh.body.class_id, 202, "重新查询仍为当前选择 202");
  fresh.resolve({ "class": { class_id: 202, status: "active", head_version: 1, definition: classDef("回滚类") }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: classDef("回滚类"), reason: "新请求有效响应" }], lineage: [] });
  await flush();
  includes(box.textContent, "新请求有效响应", "新请求响应可显示"); excludes(box.textContent, "旧请求迟到响应", "旧响应仍不得出现");
});

scenario("records_template_history_same_template_reselect_rejects_old_request", async () => {
  const scene = await recordsBootA();
  const row = scene.doc.querySelector('[data-template-id="7"]'); assert(row, "模板7行");
  click(row); const oldReq = pendingOne(scene, "/api/records/template_history");
  click(row); const newReq = pendingLast(scene, "/api/records/template_history");
  eq(callsTo(scene, "/api/records/template_history").length, 2, "同一模板重选也发出新的历史请求");
  eq(oldReq.body.template_id, 7, "旧请求模板7"); eq(newReq.body.template_id, 7, "新请求仍模板7");
  newReq.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: tplDef("重选后的新历史") , reason: "重选新响应" }] });
  await flush();
  includes(recordsSnapshot(scene).templateHistory, "重选新响应", "最新同模板请求响应显示");
  oldReq.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: tplDef("旧历史响应不该覆盖"), reason: "同模板旧请求迟到" }] });
  await flush();
  let snap = recordsSnapshot(scene);
  excludes(snap.templateHistory, "同模板旧请求迟到", "同一模板重选改变请求代次，旧响应不得覆盖新历史");
  includes(snap.templateHistory, "重选新响应", "新历史保留");
  // 旧请求迟到失败也不能显示。
  click(row); const staleReq = pendingOne(scene, "/api/records/template_history");
  click(row); const latestReq = pendingLast(scene, "/api/records/template_history");
  latestReq.resolve({ template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: TS, definition: tplDef("重选后的新历史"), reason: "再次重选新响应" }] }); await flush();
  staleReq.reject(httpError(503, { error: "同模板旧历史网络失败", code: "unavailable" })); await flush();
  snap = recordsSnapshot(scene);
  excludes(snap.flash, "同模板旧历史网络失败", "同模板旧历史迟到失败不得显示");
  includes(snap.templateHistory, "再次重选新响应", "最新历史显示");
});

scenario("records_quiet_refresh_revoked_merge_target_preserves_editing_context", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const mdef = scene.doc.getElementById("merge-definition");
  setInput(mdef, pretty(classDef("针对交接类201的合并编辑稿")));
  click(scene.doc.getElementById("merge-preview"));
  pendingOne(scene, "/api/records/classification_merge_preview").resolve({ definition: classDef("服务端规范化201合并稿"), preview_token: "tok-M-old201", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  await flush();
  let snap = recordsSnapshot(scene); const editingDefinition = snap.mergeDefinition;
  eq(snap.mergeSubmitDisabled, false, "刷新前 201 预览有效可提交");
  setInput(scene.doc.getElementById("record-title"), "触发安静刷新"); setInput(scene.doc.getElementById("record-rationale"), "刷新理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] }); await flush(3);
  pendingOne(scene, "/api/records/record_update_submit").resolve({ proposal_id: 113, created: true, review_status: "pending" }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  const retired201 = clsFixture(201, "交接类旧", 3); retired201.status = "retired";
  const changed = catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: CAT_A.templates, records: CAT_A.records, classes: [retired201, clsFixture(202, "回滚类", 1), clsFixture(203, "新目标类", 1)] });
  quiet.resolve(changed); await flush(5);
  snap = recordsSnapshot(scene);
  eq(scene.doc.getElementById("merge-target").value, "201", "安静刷新发现原目标 201 已停用，不得把正在编辑的合并对象自动重置/改绑成活跃的 202 或 203");
  includes(scene.doc.getElementById("merge-target").textContent, "交接类旧", "保留下来的合并目标仍是原 201 的上下文");
  eq(snap.mergeDefinition, editingDefinition, "原合并编辑稿不得被清空或替换");
  const refreshedSource = scene.doc.querySelector('[data-merge-source][value="202"]'); assert(refreshedSource, "仍列出来源202以保持当前上下文");
  eq(refreshedSource.checked, true, "来源202勾选保留");
  eq(snap.mergeResultHidden, true, "目标 201 已停用/头版本变了，旧预览必须隐藏作废，不能错绑到新目标或新 head");
  eq(snap.mergeSubmitDisabled, true, "旧预览 token 不得再提交");
  const writesBefore = callsTo(scene, "/api/records/classification_merge_submit").length;
  click(scene.doc.getElementById("merge-submit")); await flush(3);
  eq(callsTo(scene, "/api/records/classification_merge_submit").length, writesBefore, "强点提交也不得用旧预览或自动改绑的新目标写入");
  eq(scene.doc.getElementById("merge-target").value, "201", "尝试后仍保留原编辑对象 201");
});

scenario("records_quiet_refresh_empty_class_catalog_preserves_merge_and_split_drafts", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const mdef = scene.doc.getElementById("merge-definition");
  const mergeDraft = classDef("空目录刷新期间仍保留的合并稿"); setInput(mdef, pretty(mergeDraft));
  setSelect(scene.doc.getElementById("split-source"), "202");
  const splitSrcBefore = scene.doc.getElementById("split-source-definition").value;
  const splitNewBefore = scene.doc.getElementById("split-new-definitions").value;
  setInput(scene.doc.getElementById("split-new-definitions"), pretty([classDef("空目录刷新仍保留的拆分新类")]));
  const splitNew = scene.doc.getElementById("split-new-definitions").value;
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  setInput(scene.doc.getElementById("record-title"), "触发空目录安静刷新"); setInput(scene.doc.getElementById("record-rationale"), "刷新理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] }); await flush(3);
  pendingOne(scene, "/api/records/record_update_submit").resolve({ proposal_id: 114, created: true, review_status: "pending" }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  const empty = catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: CAT_A.templates, records: CAT_A.records, classes: [] });
  quiet.resolve(empty); await flush(5);
  let snap = recordsSnapshot(scene);
  eq(scene.doc.getElementById("merge-target").value, "201", "空分类目录刷新不得把正在编辑的合并目标重置为空");
  eq(snap.mergeDefinition, pretty(mergeDraft), "空目录刷新不得清掉合并编辑稿");
  const keptSource = scene.doc.querySelector('[data-merge-source][value="202"]'); assert(keptSource, "空目录刷新也应保留正在编辑的来源 202 选中上下文"); eq(keptSource.checked, true, "来源202仍勾选");
  eq(scene.doc.getElementById("split-source").value, "202", "空目录刷新不得重置当前拆分源 202");
  eq(snap.splitSourceDefinition, splitSrcBefore, "空目录刷新不得覆盖拆分源定义稿");
  eq(snap.splitNewDefinitions, splitNew, "空目录刷新不得覆盖拆分新类稿");
  eq(scene.doc.getElementById("split-source-status").value, "retired", "空目录刷新保留源状态选择");
  eq(scene.doc.getElementById("merge-preview").disabled, true, "无可用分类时禁用合并预览"); eq(scene.doc.getElementById("split-preview").disabled, true, "无可用分类时禁用拆分预览");
  eq(snap.mergeSubmitDisabled, true, "无可用分类时旧合并预览不可提交"); eq(snap.splitSubmitDisabled, true, "无可用分类时旧拆分预览不可提交");
  eq(scene.doc.getElementById("record-title").value, "触发空目录安静刷新", "记录编辑不受空分类目录刷新影响");
  eq(scene.doc.getElementById("record-rationale").value, "刷新理由", "记录理由保留");
});

scenario("records_quiet_refresh_revoked_target_rejects_inflight_merge_and_split_previews", async () => {
  const scene = await recordsBootA();
  await recordsOpenRecord(scene, 101, recordInfo(101, "原题"));
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  const mdef = scene.doc.getElementById("merge-definition");
  const draftBefore = pretty(classDef("目标撤销前发出的合并预览请求稿"));
  setInput(mdef, draftBefore);
  click(scene.doc.getElementById("merge-preview"));
  const pendingMerge = pendingOne(scene, "/api/records/classification_merge_preview");
  setSelect(scene.doc.getElementById("split-source"), "202");
  const splitSrcBefore = scene.doc.getElementById("split-source-definition").value;
  const splitNewBefore = scene.doc.getElementById("split-new-definitions").value;
  click(scene.doc.getElementById("split-preview"));
  const pendingSplit = pendingOne(scene, "/api/records/classification_split_preview");
  deepEq(pendingSplit.body.new_definitions, JSON.parse(splitNewBefore), "拆分请求携带当时预填的新类稿");
  setInput(scene.doc.getElementById("record-title"), "触发刷新撤销对象"); setInput(scene.doc.getElementById("record-rationale"), "刷新理由");
  click(scene.doc.getElementById("record-submit-btn"));
  pendingOne(scene, "/api/records/record_update_preview").resolve({ ready: true, changes: [] }); await flush(3);
  pendingOne(scene, "/api/records/record_update_submit").resolve({ proposal_id: 115, created: true, review_status: "pending" }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog");
  const revoked201 = clsFixture(201, "交接类旧", 2); revoked201.status = "retired";
  const revoked202 = clsFixture(202, "回滚类旧", 1); revoked202.status = "retired";
  quiet.resolve(catalogFixture({ account_scope_id: 1, group_scope_id: 11, templates: CAT_A.templates, records: CAT_A.records, classes: [revoked201, revoked202, clsFixture(203, "新目标类", 1)] }));
  await flush(5);
  let snap = recordsSnapshot(scene);
  eq(scene.doc.getElementById("merge-target").value, "201", "撤销后仍保留合并目标 201 的编辑上下文（即使 head 未变）");
  eq(snap.mergeDefinition, draftBefore, "合并稿保持用户文本，不被迟到响应写为规范化稿");
  eq(scene.doc.getElementById("split-source").value, "202", "撤销后仍保留拆分源 202 的编辑上下文");
  eq(snap.splitSourceDefinition, splitSrcBefore, "拆分源稿保留"); eq(snap.splitNewDefinitions, splitNewBefore, "拆分新类稿保留");
  // 目标/来源已撤权的在途预览即使服务端成功返回，也不得被当前界面接受。
  pendingMerge.resolve({ definition: classDef("迟到合并预览规范化稿"), preview_token: "tok-M-late-revoked", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 2 }, after: { count: 3 } }, source: [], new_classes: [] }, warnings: [], unverified: [] });
  pendingSplit.resolve({ preview_token: "tok-S-late-revoked", source_class_id: 202, source_status: "retired", source_definition: classDef("迟到拆分预览规范化源稿"), new_definitions: [classDef("迟到拆分预览规范化新类")], impact: { source: { before: { count: 1 }, after: { count: 1 } }, new_classes: [{ matched: { count: 0 } }] }, warnings: [] });
  await flush(5);
  snap = recordsSnapshot(scene);
  eq(snap.mergeDefinition, draftBefore, "已撤权目标的迟到合并预览不得写入用户编辑器");
  eq(snap.mergeResultHidden, true, "旧合并预览结果不得显示"); eq(snap.mergeSubmitDisabled, true, "旧合并预览 token 不得启用提交");
  eq(snap.splitSourceDefinition, splitSrcBefore, "已撤权源的迟到拆分预览不得覆盖源稿"); eq(snap.splitNewDefinitions, splitNewBefore, "不得覆盖新类稿");
  eq(snap.splitResultHidden, true, "旧拆分预览结果不得显示"); eq(snap.splitSubmitDisabled, true, "旧拆分 token 不得启用提交");
  click(scene.doc.getElementById("merge-submit")); click(scene.doc.getElementById("split-submit")); await flush(3);
  eq(callsTo(scene, "/api/records/classification_merge_submit").length, 0, "不得用迟到合并预览提交");
  eq(callsTo(scene, "/api/records/classification_split_submit").length, 0, "不得用迟到拆分预览提交");
});

// SCENARIOS_MARKER

async function main() {
  const requested = process.argv.slice(2);
  if (requested.length === 1 && requested[0] === "--list") { for (const name of Object.keys(scenarios)) console.log(name); return; }
  const names = requested.length ? requested : Object.keys(scenarios);
  let failed = 0;
  for (const name of names) {
    if (!scenarios[name]) { console.error("未知场景：" + name); process.exitCode = 2; return; }
    try { await scenarios[name](); console.log("ok - " + name); }
    catch (err) {
      failed++;
      console.log("not ok - " + name);
      const lines = err && err.stack ? String(err.stack).split("\n") : [String(err)];
      const keep = err instanceof AssertionFailure ? lines.slice(0, 4) : lines.slice(0, 10);
      console.log(keep.map(line => "    " + line).join("\n"));
    }
  }
  if (failed) { console.log(failed + " failed, " + (names.length - failed) + " passed"); process.exitCode = 1; }
  else console.log(names.length + " passed, 0 failed");
}
process.on("unhandledRejection", err => { console.error("unhandledRejection: " + (err && err.stack || err)); process.exitCode = 1; });
main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
