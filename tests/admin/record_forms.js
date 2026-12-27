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


// ───────────────────────── 页面夹具与普通表单场景 ─────────────────────────
const oldLine = fs.readFileSync(path.join(__dirname, "editor_races.js"), "utf8").split("\n").find(x => x.startsWith("const RECORDS_HTML"));
const BASE_RECORDS_HTML = JSON.parse(oldLine.slice(oldLine.indexOf("=") + 1).trim().replace(/;$/, ""));
const FORMS_HTML = BASE_RECORDS_HTML
  .replace('<div id="template-meta"></div>', '<div id="template-meta"></div><div id="template-builder" class="records-builder"><label>模板名称<input id="template-name-input" type="text"></label><label>模板说明<textarea id="template-description-input"></textarea></label><div class="records-builder-head"><h4>字段控件</h4><button type="button" id="template-add-field">添加字段</button></div><div id="template-builder-fields"></div><div id="template-field-warning" role="alert" hidden></div><div id="template-builder-note" class="muted"></div></div>')
  .replace('<textarea id="template-definition" spellcheck="false" rows="18"></textarea>', '<details id="template-json-advanced"><summary>高级：直接编辑模板 JSON</summary><textarea id="template-definition" spellcheck="false" rows="18"></textarea></details>')
  .replace('<div id="merge-sources"></div><textarea id="merge-definition"></textarea>', '<div id="merge-sources"></div><div id="merge-builder" data-class-builder="merge" class="records-class-builder"></div><details id="merge-json-advanced"><summary>高级：合并定义 JSON</summary><textarea id="merge-definition"></textarea></details>')
  .replace('<textarea id="split-source-definition"></textarea><textarea id="split-new-definitions"></textarea>', '<div id="split-source-builder" data-class-builder="split-source" class="records-class-builder"></div><div id="split-new-builders"></div><button type="button" id="split-add-class">新增拆分分类</button><details id="split-json-advanced"><summary>高级：拆分定义 JSON</summary><textarea id="split-source-definition"></textarea><textarea id="split-new-definitions"></textarea></details>');

const R_GROUPS_UP = [
  { account: 1, owner: "甲账号", room: 11, name: "甲群" },
  { account: 2, owner: "乙账号", room: 22, name: "乙群" },
];
function tplDefAll(name) {
  return { schema_version: 1, name: name || "交接全类型模板", description: "原说明", fields: [
    { name: "owner", label: "负责人", type: "text", required: true, constraints: { min_len: 1, max_len: 30 } },
    { name: "score", label: "评分", type: "number", required: false, constraints: { min: 0, max: 100 } },
    { name: "approved", label: "已核对", type: "boolean", required: false, constraints: {} },
    { name: "at", label: "时间", type: "datetime", required: false, constraints: {} },
    { name: "status", label: "状态", type: "enum", required: true, constraints: { values: ["草案", "已核对"] } },
    { name: "ref", label: "引用", type: "object_ref", required: false, constraints: { kinds: ["entity", "record"] } },
    { name: "checks", label: "检查项", type: "list", required: false, constraints: { item_type: "text", max_items: 5, max_len: 40, min_len: 1 } }
  ] };
}
function tplV1() { return { schema_version: 1, name: "研发交接记录", description: "记录研发交接与回滚", fields: [
  { name: "owner", label: "负责人", type: "text", required: true, constraints: { min_len: 1, max_len: 30 } },
  { name: "status", label: "状态", type: "enum", required: true, constraints: { values: ["草案", "已核对"] } },
  { name: "legacy", label: "旧流程", type: "text", required: false, constraints: { min_len: 0, max_len: 30 } }
] }; }
function tplV2() { return { schema_version: 1, name: "研发交接记录", description: "记录研发交接与回滚", fields: [
  { name: "owner", label: "负责人", type: "text", required: true, constraints: { min_len: 1, max_len: 20 } },
  { name: "status", label: "状态", type: "enum", required: true, constraints: { values: ["草案", "已核对", "已发布"] } },
  { name: "approval_code", label: "发布审批号", type: "text", required: true, constraints: { min_len: 2, max_len: 20 } },
  { name: "reviewer", label: "复核人", type: "text", required: false, constraints: { min_len: 0, max_len: 30 } },
  { name: "ticket", label: "工单号", type: "text", required: false, constraints: { min_len: 0, max_len: 30 } }
] }; }
function tplRow(id, name, head, definition) { return { template_id: id, name, head_version: head, status: "active", definition, usage: {} }; }
function clsDefF(name, term) { return { schema_version: 1, name, aliases: [name + "别称"], definition: name + "的用途说明", include_when: "", exclude_when: "", positive_examples: [], negative_examples: [], retrieval_terms: [term || name], match: { kinds: ["entity"], domains: [], categories: [], any: [name], all: [], none: [], include_refs: [], exclude_ids: [] } }; }
function clsRowF(id, name, head) { return { class_id: id, name, head_version: head || 1, status: "active", definition: clsDefF(name) }; }
function catalogF(parts) { return Object.assign({ schema_ready: true, account_scope_id: 1, group_scope_id: 11, groups: R_GROUPS_UP, templates: [], records: [], classes: [], pending: [], reference_options: [], warnings: [] }, parts); }
const DEF_ALL = tplDefAll();
const CAT_FORMS = catalogF({ templates: [tplRow(7, "交接全类型模板", 1, DEF_ALL)], classes: [clsRowF(201, "交接类", 2), clsRowF(202, "回滚类", 1)] });
const CAT_UP = catalogF({ templates: [tplRow(7, "研发交接记录", 2, tplV2())], classes: [clsRowF(201, "交接类", 2)] });

function createFormsScene(options) {
  options = options || {};
  const doc = new FakeDocument(FORMS_HTML); doc.readyState = "complete";
  const { api, calls } = makeApi(); const storage = makeStorage(options.storage);
  const confirms = []; const replaced = [];
  const window = { AdminUI: { api }, confirm(question) { confirms.push(question); return true; } };
  const sandbox = { window, document: doc, localStorage: storage, location: { search: options.search || "" },
    history: { replaceState(state, title, url) { replaced.push(url); } }, confirm: window.confirm, console, setTimeout, clearTimeout, setImmediate, URLSearchParams, Promise };
  const context = vm.createContext(sandbox);
  vm.runInContext(SOURCES.records, context, { filename: "records.js" });
  return { doc, calls, storage, confirms, replaced, window, context };
}
async function formsBoot(cat) { const scene = createFormsScene(); pendingOne(scene, "/api/records/catalog").resolve(cat || CAT_FORMS); await flush(); return scene; }
function formsSelectTemplate(scene, id, definition, history) {
  const row = scene.doc.querySelector('[data-template-id="' + id + '"]'); assert(row, "找不到模板行 " + id);
  click(row); const req = pendingOne(scene, "/api/records/template_history");
  req.resolve(history || { template: { head_version: 1 }, history: [{ version: 1, action: "publish", status: "active", actor: "admin", created_at: "2026-12-20T00:00:00Z", definition: definition || tplDefAll() }] });
  return flush();
}
function pretty(value) { return JSON.stringify(value, null, 2); }
function jsonAt(scene, id) { return JSON.parse(scene.doc.getElementById(id).value); }
function recordsSnapshot(scene) {
  const g = id => scene.doc.getElementById(id);
  return { scope: g("records-scope").value, note: g("records-scope-note").textContent, list: g("record-list").textContent, detail: g("record-detail").textContent.slice(0, 500), flashHidden: g("records-flash").hidden, flash: g("records-flash").textContent, mergeResultHidden: g("merge-result").hidden, mergeSubmitDisabled: g("merge-submit").disabled, splitResultHidden: g("split-result").hidden, splitSubmitDisabled: g("split-submit").disabled };
}
function snapFlash(scene) { const f = scene.doc.getElementById("records-flash"); return { hidden: f.hidden, text: f.textContent }; }
function fieldRoot(scene, index) { const roots = scene.doc.getElementById("template-builder-fields").querySelectorAll("[data-template-field]"); return roots[index]; }
function q(scope, sel) { const el = scope.querySelector(sel); assert(el, "缺少元素 " + sel + "；现有 HTML：" + String(scope.innerHTML || scope.textContent || "").slice(0, 1600)); return el; }

const scenarios = {};
function scenario(name, fn) { scenarios[name] = fn; }

scenario("template_builder_renders_data_driven_controls_for_all_registered_types", async () => {
  const scene = await formsBoot();
  await formsSelectTemplate(scene, 7, DEF_ALL);
  const root = scene.doc.getElementById("template-builder"); assert(root, "模板编辑器缺少普通控件容器 #template-builder");
  eq(scene.doc.getElementById("template-name-input").value, "交接全类型模板", "普通模板名称输入框载入当前模板名");
  eq(scene.doc.getElementById("template-description-input").value, "原说明", "普通模板说明载入当前说明");
  const roots = scene.doc.getElementById("template-builder-fields").querySelectorAll("[data-template-field]");
  eq(roots.length, 7, "数据定义中的 7 个字段应各自生成普通控件卡片");
  const names = roots.map(r => q(r, '[data-tf-prop="name"]').value);
  deepEq(names, ["owner", "score", "approved", "at", "status", "ref", "checks"], "字段控件按定义顺序展示真实字段名");
  deepEq(roots.map(r => q(r, '[data-tf-prop="type"]').value), ["text", "number", "boolean", "datetime", "enum", "object_ref", "list"], "每类字段类型由定义渲染为下拉选中");
  eq(q(roots[0], '[data-tf-prop="label"]').value, "负责人", "标签输入框"); eq(q(roots[0], '[data-tf-prop="required"]').checked, true, "必填复选框");
  eq(q(roots[1], '[data-tf-prop="required"]').checked, false, "非必填复选框");
  eq(q(roots[0], '[data-tc="max_len"]').value, "30", "文本 max_len 约束控件"); eq(q(roots[0], '[data-tc="min_len"]').value, "1", "文本 min_len 约束控件");
  eq(q(roots[1], '[data-tc="max"]').value, "100", "数值 max 约束控件"); eq(q(roots[1], '[data-tc="min"]').value, "0", "数值 min 约束控件");
  includes(q(roots[4], '[data-tc="values"]').value, "草案", "枚举可选值数据控件"); includes(q(roots[4], '[data-tc="values"]').value, "已核对", "枚举全部值展示");
  deepEq(roots[5].querySelectorAll("[data-tc-kind]:checked").map(x => x.value), ["entity", "record"], "对象引用可选类型复选框反映当前约束");
  eq(q(roots[6], '[data-tc="item_type"]').value, "text", "列表 item_type 控件"); eq(q(roots[6], '[data-tc="max_items"]').value, "5", "列表 max_items 控件"); eq(q(roots[6], '[data-tc="max_len"]').value, "40", "列表元素 max_len 控件");
});

scenario("template_builder_edits_known_fields_roundtrip_unknown_keys_both_directions", async () => {
  const raw = tplDefAll("带未知键模板");
  raw.x_vendor = { policy: "保留未知顶层", nested: [1, 2] };
  raw.fields[0].ui_hint = "保留未知字段键";
  raw.fields[0].constraints.x_custom_constraint = { keep: true };
  raw.fields[4].x_enum_note = { keep: "enum" };
  const scene = await formsBoot(catalogF({ templates: [tplRow(7, "带未知键模板", 1, raw)] }));
  await formsSelectTemplate(scene, 7, raw);
  eq(jsonAt(scene, "template-definition").x_vendor.policy, "保留未知顶层", "载入时未知顶层键在 JSON 中保留");
  setInput(scene.doc.getElementById("template-name-input"), "普通控件改名");
  let out = jsonAt(scene, "template-definition");
  eq(out.name, "普通控件改名", "普通名称控件修改同步回模板 JSON"); eq(out.x_vendor.nested[1], 2, "改名称不得丢未知顶层键");
  let r0 = fieldRoot(scene, 0);
  setInput(q(r0, '[data-tf-prop="label"]'), "主要负责人");
  out = jsonAt(scene, "template-definition"); eq(out.fields[0].label, "主要负责人", "标签控件同步到约束字段"); eq(out.fields[0].ui_hint, "保留未知字段键", "改标签不得丢字段上的未知键"); eq(out.fields[0].constraints.x_custom_constraint.keep, true, "改标签不得丢未知约束键");
  const reqBox = q(r0, '[data-tf-prop="required"]'); reqBox.checked = false; reqBox.dispatchEvent({ type: "change", bubbles: true });
  out = jsonAt(scene, "template-definition"); eq(out.fields[0].required, false, "必填复选框修改同步"); eq(out.fields[0].ui_hint, "保留未知字段键", "改必填仍保留未知字段键");
  setInput(q(r0, '[data-tc="max_len"]'), "64");
  out = jsonAt(scene, "template-definition"); eq(out.fields[0].constraints.max_len, 64, "文本约束控件按数字同步"); eq(out.fields[0].constraints.x_custom_constraint.keep, true, "改约束数值不得丢未知约束键");
  let r4 = fieldRoot(scene, 4);
  setInput(q(r4, '[data-tc="values"]'), "草案\n已核对\n已发布\n含,逗号的值");
  out = jsonAt(scene, "template-definition"); deepEq(out.fields[4].constraints.values, ["草案", "已核对", "已发布", "含,逗号的值"], "枚举普通多行控件按行更新值"); eq(out.fields[4].x_enum_note.keep, "enum", "改枚举不得丢字段未知键");
  let r5 = fieldRoot(scene, 5);
  const recBox = r5.querySelector('[data-tc-kind][value="record"]'); recBox.checked = false; recBox.dispatchEvent({ type: "change", bubbles: true });
  out = jsonAt(scene, "template-definition"); deepEq(out.fields[5].constraints.kinds, ["entity"], "对象引用类型复选框更改同步");
  const entBox = r5.querySelector('[data-tc-kind][value="meme"]'); entBox.checked = true; entBox.dispatchEvent({ type: "change", bubbles: true });
  out = jsonAt(scene, "template-definition"); deepEq(out.fields[5].constraints.kinds, ["entity", "meme"], "可多选引用类型且保持勾选顺序");
  let r1 = fieldRoot(scene, 1);
  setInput(q(r1, '[data-tc="min"]'), "-2.5"); setInput(q(r1, '[data-tc="max"]'), "8");
  out = jsonAt(scene, "template-definition"); eq(out.fields[1].constraints.min, -2.5, "数值最小值支持小数"); eq(out.fields[1].constraints.max, 8, "数值最大值");
  // 高级 JSON → 普通控件：修改 JSON 中的已知与未知键后，普通控件应重新反映已知值且保留未知键。
  const fromJson = JSON.parse(JSON.stringify(out)); fromJson.name = "高级JSON改名"; fromJson.description = "高级改说明"; fromJson.x_new_from_json = { later: "keep" }; fromJson.fields[0].label = "JSON标签"; fromJson.fields[0].x_added = "新未知";
  setInput(scene.doc.getElementById("template-definition"), JSON.stringify(fromJson, null, 2));
  eq(scene.doc.getElementById("template-name-input").value, "高级JSON改名", "高级 JSON 修改模板名后普通控件同步");
  eq(scene.doc.getElementById("template-description-input").value, "高级改说明", "高级 JSON 修改说明后普通控件同步");
  r0 = fieldRoot(scene, 0); eq(q(r0, '[data-tf-prop="label"]').value, "JSON标签", "高级 JSON 修改字段标签后普通控件同步"); eq(q(r0, '[data-tf-prop="required"]').checked, false, "高级 JSON 保留必填状态");
  setInput(q(r0, '[data-tf-prop="label"]'), "控件再次改标签");
  out = jsonAt(scene, "template-definition"); eq(out.fields[0].label, "控件再次改标签", "切回普通控件编辑后 JSON 同步"); eq(out.x_new_from_json.later, "keep", "JSON 新增的未知顶层键经普通控件编辑不丢"); eq(out.fields[0].x_added, "新未知", "JSON 新增的未知字段键经普通控件编辑不丢"); eq(out.x_vendor.policy, "保留未知顶层", "原未知键也仍保留");
});

scenario("template_builder_type_changes_drive_list_and_ref_constraints", async () => {
  const raw = tplDefAll("约束编辑模板");
  raw.fields[1].constraints.x_future_constraint = { keep: 9 };
  const scene = await formsBoot(catalogF({ templates: [tplRow(7, "约束编辑模板", 1, raw)] })); await formsSelectTemplate(scene, 7, raw);
  let r1 = fieldRoot(scene, 1);
  const typeSel = q(r1, '[data-tf-prop="type"]');
  setSelect(typeSel, "list");
  let out = jsonAt(scene, "template-definition");
  eq(out.fields[1].type, "list", "类型下拉切换到 list 同步到定义");
  eq(out.fields[1].constraints.x_future_constraint.keep, 9, "切换字段类型不得丢未知约束键");
  eq(Object.prototype.hasOwnProperty.call(out.fields[1].constraints, "min"), false, "切为 list 后不再保留原数值专用 min 约束");
  r1 = fieldRoot(scene, 1);
  const itemSel = q(r1, '[data-tc="item_type"]'); eq(itemSel.value, "text", "list 默认普通控件元素类型 text");
  eq(q(r1, '[data-tc="max_items"]').value, "20", "未显式给 max_items 时展示注册默认 20");
  setSelect(itemSel, "enum");
  r1 = fieldRoot(scene, 1);
  const enumVals = q(r1, '[data-tc="values"]');
  setInput(enumVals, "低\n中\n高");
  setInput(q(r1, '[data-tc="max_items"]'), "8");
  out = jsonAt(scene, "template-definition");
  eq(out.fields[1].constraints.item_type, "enum", "list 元素类型选项同步");
  deepEq(out.fields[1].constraints.values, ["低", "中", "高"], "list 枚举元素值由普通控件同步");
  eq(out.fields[1].constraints.max_items, 8, "list max_items 数值同步");
  eq(out.fields[1].constraints.x_future_constraint.keep, 9, "编辑列表约束仍保留未知约束键");
  // object_ref 普通控件选择类型，选未知/附加种类也不会凭空丢弃其余已选值。
  let r5 = fieldRoot(scene, 5);
  const workBox = r5.querySelector('[data-tc-kind][value="work"]'); workBox.checked = true; workBox.dispatchEvent({ type: "change", bubbles: true });
  out = jsonAt(scene, "template-definition"); deepEq(out.fields[5].constraints.kinds, ["entity", "record", "work"], "对象引用复选框发布新增勾选");
});

scenario("template_builder_removing_old_field_warns_history_retained_and_add_field_adds_controls", async () => {
  const oldCat = catalogF({ templates: [tplRow(7, "研发交接记录", 1, tplV1())] });
  const scene = await formsBoot(oldCat); await formsSelectTemplate(scene, 7, tplV1());
  let warning = scene.doc.getElementById("template-field-warning"); assert(warning, "应有旧字段移除警示区域");
  eq(warning.hidden, true, "未移除旧字段时无警示");
  let r2 = fieldRoot(scene, 2); assert(r2, "应有第三个字段 legacy");
  eq(q(r2, '[data-tf-prop="name"]').value, "legacy", "第三个字段为旧字段 legacy");
  click(q(r2, "[data-template-field-remove]"));
  let out = jsonAt(scene, "template-definition");
  deepEq(out.fields.map(f => f.name), ["owner", "status"], "移除旧字段实时同步到模板定义");
  eq(scene.doc.getElementById("template-builder-fields").querySelectorAll("[data-template-field]").length, 2, "移除后字段控件剩两个");
  warning = scene.doc.getElementById("template-field-warning");
  eq(warning.hidden, false, "移除旧版本字段后必须立刻显示明确警示");
  for (const marker of ["legacy", "旧字段", "旧记录", "保留", "原"]) assert(warning.textContent.indexOf(marker) >= 0, "旧字段移除警示应说明 " + marker + "；实际=" + warning.textContent);
  includes(warning.textContent, "原模板版本", "警示解释旧记录仍按原模板版本保留旧值");
  click(scene.doc.getElementById("template-add-field"));
  eq(scene.doc.getElementById("template-builder-fields").querySelectorAll("[data-template-field]").length, 3, "添加字段生成新的普通控件卡片");
  out = jsonAt(scene, "template-definition"); eq(out.fields.length, 3, "添加字段实时同步到定义");
  assert(/^[a-z][a-z0-9_]*$/.test(out.fields[2].name), "新字段自动生成注册格式的字段名：" + out.fields[2].name);
  eq(warning.hidden, false, "新增字段不消除仍存在的旧字段移除警示");
  let rnew = fieldRoot(scene, 2);
  setInput(q(rnew, '[data-tf-prop="name"]'), "added_check"); setInput(q(rnew, '[data-tf-prop="label"]'), "新增核对项");
  setSelect(q(rnew, '[data-tf-prop="type"]'), "enum"); rnew = fieldRoot(scene, 2);
  setInput(q(rnew, '[data-tc="values"]'), "是\n否");
  out = jsonAt(scene, "template-definition"); eq(out.fields[2].name, "added_check", "新字段名称可编辑"); eq(out.fields[2].label, "新增核对项", "新字段标签可编辑"); eq(out.fields[2].type, "enum", "新字段类型可切换"); deepEq(out.fields[2].constraints.values, ["是", "否"], "新字段约束由控件更新");
  click(scene.doc.getElementById("template-preview"));
  const req = pendingOne(scene, "/api/records/template_preview");
  deepEq(req.body.definition.fields.map(f => f.name), ["owner", "status", "added_check"], "预览发送普通控件当前的字段列表");
  req.resolve({ preview_token: "tok-removed", definition: req.body.definition, changes: [{ field: "fields.legacy" }], warnings: ["新版本移除了字段：legacy；旧记录仍按旧版本保留这些值。"], impact: { records_total: 3, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  const box = scene.doc.getElementById("template-preview-result");
  eq(box.hidden, false, "预览结果展示"); includes(box.textContent, "移除了字段", "预览显示服务端旧字段移除警告"); includes(box.textContent, "旧记录仍按旧版本保留", "预览明确旧记录历史值保留");
  includes(warning.textContent, "legacy", "普通控件警示在预览后仍可见");
  // 只从高级 JSON 删旧字段也会触发同样的显式警示。
  const raw2 = tplV1(); raw2.fields = raw2.fields.filter(f => f.name !== "legacy");
  const scene2 = await formsBoot(oldCat); await formsSelectTemplate(scene2, 7, tplV1());
  setInput(scene2.doc.getElementById("template-definition"), JSON.stringify(raw2, null, 2));
  const warn2 = scene2.doc.getElementById("template-field-warning");
  eq(warn2.hidden, false, "高级 JSON 删除旧字段后普通控件警示同步出现"); includes(warn2.textContent, "legacy", "高级 JSON 删除旧字段警示点名 legacy"); includes(warn2.textContent, "原模板版本", "仍说明旧记录按原版本保留");
});

scenario("template_builder_edits_invalidate_preview_and_feed_submit_race_guards", async () => {
  const scene = await formsBoot(); await formsSelectTemplate(scene, 7, tplDefAll());
  const name = scene.doc.getElementById("template-name-input");
  setInput(name, "预览前普通改名A");
  click(scene.doc.getElementById("template-preview"));
  const first = pendingOne(scene, "/api/records/template_preview");
  eq(first.body.definition.name, "预览前普通改名A", "预览请求读取普通控件同步的定义"); eq(first.body.expected_head, 1, "预览绑定原 head 1"); eq(first.body.template_id, 7, "预览绑定模板 id");
  let r0 = fieldRoot(scene, 0); setInput(q(r0, '[data-tf-prop="label"]'), "预览在途改标签B");
  first.resolve({ preview_token: "tok-A-old", definition: tplDefAll("预览前普通改名A"), changes: [], warnings: [], impact: { records_total: 0, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush();
  eq(scene.doc.getElementById("template-preview-result").hidden, true, "普通控件在途编辑后旧预览结果不得显示"); eq(scene.doc.getElementById("template-submit").disabled, true, "旧预览不得启用提交");
  click(scene.doc.getElementById("template-preview")); const second = pendingOne(scene, "/api/records/template_preview");
  eq(JSON.stringify(second.body.definition), JSON.stringify(jsonAt(scene, "template-definition")), "重新预览发送当前控件完整定义"); eq(second.body.definition.name, "预览前普通改名A", "保留已改名称"); eq(second.body.definition.fields[0].label, "预览在途改标签B", "携带在途修改后的标签 B");
  second.resolve({ preview_token: "tok-B", definition: second.body.definition, changes: [], warnings: [], impact: { records_total: 0, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 });
  await flush(); eq(scene.doc.getElementById("template-submit").disabled, false, "当前控件定义的新预览通过可提交");
  setInput(q(fieldRoot(scene, 0), '[data-tf-prop="label"]'), "预览后继续改C");
  eq(scene.doc.getElementById("template-preview-result").hidden, true, "预览后普通控件编辑会隐藏旧预览"); eq(scene.doc.getElementById("template-submit").disabled, true, "预览后继续编辑不得提交旧定义");
  click(scene.doc.getElementById("template-submit")); await flush(3); eq(callsTo(scene, "/api/records/template_submit").length, 0, "强制点击也不能提交与当前控件不一致的旧预览");
  click(scene.doc.getElementById("template-preview")); const third = pendingOne(scene, "/api/records/template_preview"); eq(third.body.definition.fields[0].label, "预览后继续改C", "第三次预览包含 C");
  third.resolve({ preview_token: "tok-C", definition: third.body.definition, changes: [], warnings: [], impact: { records_total: 0, auto_migrated_records: 0 }, expected_head: 2, template_id: 7 }); await flush();
  const submit = scene.doc.getElementById("template-submit"); click(submit); click(submit); await flush(2);
  const writes = callsTo(scene, "/api/records/template_submit"); eq(writes.length, 1, "普通控件表单上双击提交仍只发一次"); eq(writes[0].body.definition.fields[0].label, "预览后继续改C", "提交使用 C 定义"); eq(writes[0].body.preview_token, "tok-C", "提交使用 C 的 token");
  const w = pendingOne(scene, "/api/records/template_submit"); w.resolve({ proposal_id: 301, created: true, preview: { template_id: 7, expected_head: 2 } }); await flush(3);
  const qlist = pendingCalls(scene, "/api/records/catalog"); for (const c of qlist) c.resolve(CAT_FORMS); await flush();
  includes(scene.doc.getElementById("records-flash").textContent, "301", "提交成功回执普通控件构造的提案");
});

scenario("merge_builder_renders_data_controls_and_edits_preserve_unknown_fields", async () => {
  const scene = await formsBoot();
  const root = scene.doc.getElementById("merge-builder"); assert(root, "缺少合并定义普通控件 #merge-builder");
  const raw = clsDefF("合并后目标", "合并");
  raw.x_future = { keep: [1, 2] }; raw.aliases = ["交接", "handover"]; raw.positive_examples = [{ kind: "object_ref", object_id: 44, version: 2 }]; raw.negative_examples = ["反例一", "反例二"];
  raw.match.x_future_match = { nested: "keep" }; raw.match.kinds = ["entity", "record"]; raw.match.any = ["交接", "回滚"]; raw.match.exclude_ids = [12, 13];
  const textarea = scene.doc.getElementById("merge-definition");
  setInput(textarea, pretty(raw));
  eq(q(root, '[data-class-prop="name"]').value, "合并后目标", "普通分类名称控件由 JSON 载入");
  eq(q(root, '[data-class-prop="definition"]').value, "合并后目标的用途说明", "用途说明控件");
  includes(q(root, '[data-class-prop="aliases"]').value, "handover", "别称列表显示在普通控件");
  deepEq(root.querySelectorAll("[data-class-kind]:checked").map(x => x.value), ["entity", "record"], "匹配类型复选框反映 match.kinds");
  setInput(q(root, '[data-class-prop="name"]'), "普通控件改名合并稿");
  let out = jsonAt(scene, "merge-definition"); eq(out.name, "普通控件改名合并稿", "分类名称控件同步回 JSON"); eq(out.x_future.keep[1], 2, "改分类名不得丢未知顶层字段");
  setInput(q(root, '[data-class-prop="aliases"]'), "交接\nhandover\n新别名");
  out = jsonAt(scene, "merge-definition"); deepEq(out.aliases, ["交接", "handover", "新别名"], "别称普通多行控件同步为数组"); eq(out.x_future.keep[0], 1, "改别称保留未知顶层");
  const locked = q(root, '[data-class-prop="positive_examples"]'); eq(locked.disabled, true, "含对象引用固定项的正例不强行用文本普通控件改写");
  setInput(q(root, '[data-class-prop="negative_examples"]'), "改后反例一\n改后反例二");
  out = jsonAt(scene, "merge-definition"); deepEq(out.negative_examples, ["改后反例一", "改后反例二"], "文本反例可由普通多行控件编辑"); deepEq(out.positive_examples, [{ kind: "object_ref", object_id: 44, version: 2 }], "对象引用正例原样保留不得丢");
  const entity = root.querySelector('[data-class-kind][value="entity"]'); entity.checked = false; entity.dispatchEvent({ type: "change", bubbles: true });
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.kinds, ["record"], "匹配类型取消勾选同步"); eq(out.match.x_future_match.nested, "keep", "改 match 不得丢未知 match 键");
  setInput(q(root, '[data-class-match="any"]'), "交接\n合并关键词");
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.any, ["交接", "合并关键词"], "match.any 关键词由普通文本域同步"); eq(out.match.x_future_match.nested, "keep", "改 any 仍保留未知 match 键"); eq(out.x_future.keep[0], 1, "也保留未知顶层");
  setInput(q(root, '[data-class-match="exclude_ids"]'), "5, 6，8");
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.exclude_ids, [5, 6, 8], "排除编号普通控件解析为整数数组");
  eq(out.schema_version, 1, "schema_version 在普通编辑中保留"); eq(out.definition, raw.definition, "未改的用途说明保留"); eq(out.retrieval_terms[0], raw.retrieval_terms[0], "未改的补查词保留");
  // 普通控件编辑后预览请求应携带同一份定义，且能继续走原有竞态防护。
  const sourceBox = scene.doc.querySelector('[data-merge-source][value="202"]'); sourceBox.checked = true; sourceBox.dispatchEvent({ type: "change", bubbles: true });
  click(scene.doc.getElementById("merge-preview"));
  const req = pendingOne(scene, "/api/records/classification_merge_preview");
  eq(JSON.stringify(req.body.definition), JSON.stringify(out), "合并预览携带普通控件生成的定义");
  req.resolve({ definition: out, preview_token: "tok-M-form", definition_origin: "edited", target_class_id: 201, source_class_ids: [202], impact: { target: { before: { count: 1 }, after: { count: 2 } }, source: [], new_classes: [] }, warnings: [], unverified: [] }); await flush();
  eq(recordsSnapshot(scene).mergeResultHidden, false, "预览结果显示"); eq(recordsSnapshot(scene).mergeSubmitDisabled, false, "预览后可提交");
  setInput(q(root, '[data-class-prop="name"]'), "预览之后又改的合并名");
  eq(recordsSnapshot(scene).mergeResultHidden, true, "普通控件再编辑隐藏旧合并预览"); eq(recordsSnapshot(scene).mergeSubmitDisabled, true, "普通控件再编辑后旧预览 token 不得提交");
});

scenario("split_builders_render_edit_add_remove_and_preserve_unknown_fields", async () => {
  const scene = await formsBoot();
  const srcRoot = scene.doc.getElementById("split-source-builder"); const newRoots = scene.doc.getElementById("split-new-builders");
  assert(srcRoot && newRoots, "缺少拆分普通控件容器");
  eq(q(srcRoot, '[data-class-prop="name"]').value, "交接类", "拆分源普通控件预填当前源分类名");
  eq(newRoots.querySelectorAll("[data-split-new-index]").length, 1, "默认预填一个新分类普通控件");
  eq(q(newRoots.querySelector('[data-split-new-index="0"]'), '[data-class-prop="name"]').value, "交接类（新）", "新分类默认名由源定义派生");
  const srcRaw = clsDefF("交接类", "交接"); srcRaw.x_source_future = { keep: "源未知" }; srcRaw.aliases = ["交班"];
  const new1 = clsDefF("新类甲", "甲"); new1.x_new_unknown = { keep: "甲未知" }; const new2 = clsDefF("新类乙", "乙"); new2.match.x_extra = { keep: "乙match" };
  setInput(scene.doc.getElementById("split-source-definition"), pretty(srcRaw));
  eq(q(srcRoot, '[data-class-prop="name"]').value, "交接类", "高级 JSON 修改源后普通源控件同步");
  const srcName = q(srcRoot, '[data-class-prop="definition"]'); eq(srcName.value, "交接类的用途说明", "源用途说明控件反映 JSON");
  setInput(q(srcRoot, '[data-class-prop="include_when"]'), "普通控件写入纳入边界");
  let sourceOut = jsonAt(scene, "split-source-definition"); eq(sourceOut.include_when, "普通控件写入纳入边界", "源纳入边界控件同步到 JSON"); eq(sourceOut.x_source_future.keep, "源未知", "修改源定义控件保留未知顶层键");
  setInput(scene.doc.getElementById("split-new-definitions"), JSON.stringify([new1, new2], null, 2));
  eq(newRoots.querySelectorAll("[data-split-new-index]").length, 2, "高级 JSON 数组修改后普通控件同步为两项");
  eq(q(newRoots.querySelector('[data-split-new-index="1"]'), '[data-class-prop="name"]').value, "新类乙", "第二新分类控件反映 JSON 名称");
  let second = newRoots.querySelector('[data-split-new-index="1"]');
  setInput(q(second, '[data-class-prop="name"]'), "普通改名的第二新类");
  let arr = jsonAt(scene, "split-new-definitions"); eq(arr[1].name, "普通改名的第二新类", "修改第二新分类名称同步回数组 JSON"); eq(arr[1].match.x_extra.keep, "乙match", "保留该新分类 match 未知键"); eq(arr[0].x_new_unknown.keep, "甲未知", "其他新分类未知键不受影响");
  const kindsBox = second.querySelector('[data-class-kind][value="meme"]'); kindsBox.checked = true; kindsBox.dispatchEvent({ type: "change", bubbles: true });
  arr = jsonAt(scene, "split-new-definitions"); includes(arr[1].match.kinds.join(","), "meme", "新分类 match.kinds 普通复选框同步"); eq(arr[1].match.x_extra.keep, "乙match", "改 match 仍保留新分类未知 match 键");
  click(scene.doc.getElementById("split-add-class"));
  eq(newRoots.querySelectorAll("[data-split-new-index]").length, 3, "新增拆分分类增加普通控件卡片"); arr = jsonAt(scene, "split-new-definitions"); eq(arr.length, 3, "新增拆分分类同步到新定义数组"); eq(typeof arr[2].name, "string", "新增项包含名称");
  let third = newRoots.querySelector('[data-split-new-index="2"]'); setInput(q(third, '[data-class-prop="name"]'), "第三新分类");
  arr = jsonAt(scene, "split-new-definitions"); eq(arr[2].name, "第三新分类", "新增项可由普通控件命名"); eq(arr[0].name, "新类甲", "旧项不受新增影响");
  click(q(third, "[data-split-class-remove]")); eq(newRoots.querySelectorAll("[data-split-new-index]").length, 2, "删除拆分新分类减少卡片"); arr = jsonAt(scene, "split-new-definitions"); deepEq(arr.map(x => x.name), ["新类甲", "普通改名的第二新类"], "删除第三项后 JSON 保留前两项");
  click(q(newRoots.querySelector('[data-split-new-index="1"]'), "[data-split-class-remove]"));
  const remaining = scene.doc.getElementById("split-new-definitions").value;
  eq(newRoots.querySelectorAll("[data-split-new-index]").length, 1, "删到只剩一个新分类");
  click(q(newRoots.querySelector('[data-split-new-index="0"]'), "[data-split-class-remove]"));
  eq(scene.doc.getElementById("split-new-definitions").value, remaining, "至少保留一个新分类；只剩一项时强制点击也不能删空");
  eq(jsonAt(scene, "split-new-definitions").length, 1, "仍保留一个有效新分类定义");
  includes(q(srcRoot, '[data-class-prop="positive_examples"]').value, "", "普通控件空反例区可编辑");
  setSelect(scene.doc.getElementById("split-source-status"), "retired");
  click(scene.doc.getElementById("split-preview"));
  const req = pendingOne(scene, "/api/records/classification_split_preview");
  deepEq(req.body.new_definitions, arr.slice(0, 1), "拆分预览携带普通控件当前只保留的一项新分类定义");
  eq(req.body.source_definition.include_when, "普通控件写入纳入边界", "拆分预览携带普通控件修改后的源定义"); eq(req.body.source_definition.x_source_future.keep, "源未知", "拆分预览源定义保留未知键");
});

// ───────────────────────── 记录模板升级普通表单 ─────────────────────────
function recordRowUp(id, title, tv) { return { id, version: 3, status: "active", created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-20T00:00:00Z", title, summary: "旧摘要", template_id: 7, template_version: tv, template_name: "研发交接记录", template_status: "active", upgrade_available: tv < 2, template_error: null, read_only: false, warnings: tv < 2 ? ["模板已有更新版本；本记录继续按绑定的 v1 解释。"] : [], fields: [], values: {} }; }
const CAT_UP_LIST = catalogF({ templates: [tplRow(7, "研发交接记录", 2, tplV2())], records: [recordRowUp(101, "旧交接记录", 1)], classes: [clsRowF(201, "交接类", 2)] });
const CAT_B_UP = catalogF({ account_scope_id: 2, group_scope_id: 22, templates: [tplRow(9, "乙模板", 1, tplDefAll("乙模板"))], records: [], classes: [clsRowF(301, "乙类", 1)] });
function recordInfoUp(opts) {
  opts = opts || {}; const available = opts.available !== false; const tv = opts.templateVersion || 1; const head = opts.head || 2;
  const values = { owner: "张三", status: "已核对", legacy: "旧流程内容" };
  return {
    object: { id: 101, object_type: "record", scope_id: 11, status: "active", version: opts.version || 3, created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-20T00:00:00Z" },
    record: { object_id: 101, title: "旧交接记录", summary: "旧摘要", template_id: 7, template_version: tv, values },
    template: { template_id: 7, version: tv, head_version: head, status: opts.templateStatus || "active", name: "研发交接记录", description: "记录研发交接与回滚", definition: tplV1(), is_current: tv === head, upgrade_available: available, account_scope_id: 1, group_scope_id: 11 },
    values, fields: [ { name: "owner", label: "负责人", type: "text", required: true, value: "张三" }, { name: "status", label: "状态", type: "enum", required: true, value: "已核对" }, { name: "legacy", label: "旧流程", type: "text", required: false, value: "旧流程内容" } ],
    read_only: false, warnings: available ? ["模板已有更新版本；本记录继续按绑定的 v1 解释。"] : [], history: []
  };
}
function upgradePreviewFixture(token, extra) {
  return Object.assign({ ok: true, action: "record_upgrade", record_action: "upgrade", record_id: 101, scope_id: 11, account_scope_id: 1, group_scope_id: 11, expected_version: 3, to_version: 4, binding: { record_id: 101, account_scope_id: 1, group_scope_id: 11, template_id: 7, from_template_version: 1, to_template_version: 2 }, template: { template_id: 7, from_version: 1, to_version: 2, version: 2, name: "研发交接记录", description: "记录研发交接与回滚", definition: tplV2(), status: "active", target_is_head: true }, fields: { title: "旧交接记录", summary: "旧摘要", values: { owner: "张三", status: "已核对", approval_code: "REL-001" } }, changes: [{ field: "template_version", from: 1, to: 2, status: "changed" }, { field: "values.approval_code", label: "发布审批号", from: null, to: "REL-001", status: "added" }, { field: "values.legacy", label: "旧流程", from: "旧流程内容", to: null, status: "removed" }], value_changes: [{ field: "owner", label: "负责人", type: "text", status: "unchanged", from: "张三", to: "张三" }, { field: "approval_code", label: "发布审批号", type: "text", status: "added", from: null, to: "REL-001" }, { field: "legacy", label: "旧流程", type: "text", status: "removed", from: "旧流程内容", to: null }], template_changes: { from_version: 1, to_version: 2, added_fields: ["approval_code", "reviewer", "ticket"], removed_fields: ["legacy"], changed_fields: ["owner", "status"] }, warnings: ["升级后记录绑定模板 v2；原绑定 v1、旧值与历史审计保留可回查。", "新版本移除了旧字段：legacy；旧值不会被带入新版本，原值仍保留在升级前审计快照中。"], sources: { provided: [{ msg_uid: "u1", excerpt: "上线交接逐项核对" }], existing: [], restricted_existing: 0 }, preview_checksum: token, preview_token: token }, extra || {});
}
async function openRecordF(scene, id, info) {
  const row = scene.doc.querySelector('[data-record-id="' + id + '"]'); assert(row, "找不到记录行 " + id); click(row);
  const req = pendingOne(scene, "/api/records/record_get"); eq(req.body.record_id, id, "读取记录 " + id); req.resolve(info); await flush();
}
async function bootUpgrade(opts) {
  const scene = await formsBoot(CAT_UP_LIST); await openRecordF(scene, 101, recordInfoUp(opts)); return scene;
}
function startUpgrade(scene) { const btn = scene.doc.getElementById("record-upgrade-start"); assert(btn, "缺少升级入口按钮 #record-upgrade-start"); click(btn); }
function upForm(scene) { const f = scene.doc.getElementById("upgrade-editor-form"); assert(f, "缺少升级普通表单 #upgrade-editor-form"); return f; }
async function prepareUpgradePreview(scene, token, fillFirst) {
  startUpgrade(scene); let form = upForm(scene);
  setInput(scene.doc.getElementById("upgrade-title"), "旧交接记录"); setInput(scene.doc.getElementById("upgrade-summary"), "旧摘要");
  setInput(q(form, '[data-value-field="approval_code"]'), "REL-001");
  setInput(scene.doc.getElementById("upgrade-rationale"), "升级到模板 v2 补审批号"); setInput(scene.doc.getElementById("upgrade-evidence"), "u1");
  if (typeof fillFirst === "function") fillFirst(scene);
  click(scene.doc.getElementById("record-upgrade-preview-btn"));
  const req = pendingOne(scene, "/api/records/record_upgrade_preview");
  return req;
}

scenario("record_upgrade_available_flag_drives_entry_and_old_record_stays_readable", async () => {
  const scene = await bootUpgrade({ available: true });
  const btn = scene.doc.getElementById("record-upgrade-start"); assert(btn, "upgrade_available=true 时应提供升级入口"); includes(btn.textContent, "2", "升级入口说明目标模板 head v2");
  const oldForm = scene.doc.getElementById("record-editor-form"); assert(oldForm, "旧记录仍保留原有普通编辑表单，不因可升级而只读或消失");
  eq(scene.doc.getElementById("record-title").value, "旧交接记录", "旧记录标题可编辑"); eq(q(oldForm, '[data-value-field="legacy"]').value, "旧流程内容", "旧模板字段 legacy 仍按绑定 v1 展示可编辑");
  const scene2 = await formsBoot(CAT_UP_LIST); await openRecordF(scene2, 101, recordInfoUp({ available: false, templateVersion: 2, head: 2, version: 4 }));
  eq(scene2.doc.getElementById("record-upgrade-start"), null, "upgrade_available=false 时不显示升级入口");
  const form2 = scene2.doc.getElementById("record-editor-form"); assert(form2, "当前版本记录仍可普通编辑"); eq(q(form2, '[data-value-field="owner"]').value, "张三", "当前模板字段正常展示");
});

scenario("record_upgrade_form_prefills_target_head_controls_and_explicit_removed_warning", async () => {
  const scene = await bootUpgrade({ available: true }); startUpgrade(scene);
  const form = upForm(scene);
  eq(scene.doc.getElementById("upgrade-title").value, "旧交接记录", "升级表单标题预填原题"); eq(scene.doc.getElementById("upgrade-summary").value, "旧摘要", "升级表单摘要预填旧摘要");
  includes(scene.doc.getElementById("record-upgrade-slot").textContent, "v1", "说明原绑定版本 v1"); includes(scene.doc.getElementById("record-upgrade-slot").textContent, "v2", "说明目标版本 v2");
  eq(q(form, '[data-value-field="owner"]').value, "张三", "同名目标字段 owner 预填旧值");
  eq(q(form, '[data-value-field="status"]').value, "已核对", "枚举目标字段保留旧值"); eq(q(form, '[data-value-field="status"]').options.length, 4, "目标模板新枚举值完整渲染（含请选择）");
  const codeCtl = q(form, '[data-value-field="approval_code"]'); eq(codeCtl.value, "", "新增必填字段 approval_code 空待填"); eq(codeCtl.tagName, "TEXTAREA", "文本字段用普通多行输入控件");
  eq(q(form, '[data-value-field="reviewer"]').value, "", "新增可选字段 reviewer 空待填"); eq(q(form, '[data-value-field="ticket"]').value, "", "新增可选字段 ticket 空待填");
  eq(form.querySelector('[data-value-field="legacy"]'), null, "新模板已移除字段 legacy 不出现在目标稿输入控件");
  const warn = scene.doc.getElementById("record-upgrade-removed-warning"); assert(warn, "应有旧字段移除警示"); eq(warn.hidden, false, "移除旧字段的警示可见");
  for (const marker of ["legacy", "旧字段", "旧值", "保留", "审计"]) assert(warn.textContent.indexOf(marker) >= 0, "升级移除警示应包含 " + marker + "；实际=" + warn.textContent);
  eq(q(scene.doc.getElementById("record-editor-form"), '[data-value-field="legacy"]').value, "旧流程内容", "打开升级表单不得改动旧记录普通编辑区及其旧值");
});

const CHECK1 = "a".repeat(64), CHECK2 = "b".repeat(64), CHECK3 = "c".repeat(64);

scenario("record_upgrade_preview_and_submit_payloads_display_differences_and_acknowledge", async () => {
  const scene = await bootUpgrade({ available: true });
  const req = await prepareUpgradePreview(scene, CHECK1);
  const body = JSON.parse(JSON.stringify(req.body));
  deepEq(body, { account: 1, room: 11, record_id: 101, expected_version: 3, target_template_version: 2, title: "旧交接记录", summary: "旧摘要", values: { owner: "张三", status: "已核对", approval_code: "REL-001" }, evidence_msg_uids: ["u1"] }, "升级预览请求绑定当前记录版本、目标 head 版本、普通控件收集的完整目标值及证据");
  req.resolve(upgradePreviewFixture(CHECK1)); await flush();
  const pbox = scene.doc.getElementById("record-upgrade-preview-result");
  eq(pbox.hidden, false, "升级预览成功后显示结果");
  for (const marker of ["升级预览", "v1", "v2", "legacy", "旧值不会被带入", "原值仍保留", "发布审批号", "REL-001"]) assert(pbox.textContent.indexOf(marker) >= 0, "升级预览应展示 " + marker + "；实际=" + pbox.textContent.slice(0, 1200));
  const submitBtn = scene.doc.getElementById("record-upgrade-submit-btn"); eq(submitBtn.disabled, false, "有效预览后可提交升级提案");
  click(submitBtn); click(submitBtn); await flush(2);
  const writes = callsTo(scene, "/api/records/record_upgrade_submit"); eq(writes.length, 1, "双击升级提交只发出一次请求");
  const wbody = JSON.parse(JSON.stringify(writes[0].body));
  deepEq(wbody, { account: 1, room: 11, record_id: 101, expected_version: 3, target_template_version: 2, title: "旧交接记录", summary: "旧摘要", values: { owner: "张三", status: "已核对", approval_code: "REL-001" }, evidence_msg_uids: ["u1"], rationale: "升级到模板 v2 补审批号", preview_checksum: CHECK1 }, "升级提交携带同一目标快照、理由与预览校验和");
  const writeReq = pendingOne(scene, "/api/records/record_upgrade_submit");
  writeReq.resolve({ ok: true, kind: "record", proposal_id: 141, created: true, review_status: "pending", record_action: "upgrade", preview: { preview_checksum: CHECK1 } }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog"); quiet.resolve(CAT_UP_LIST); await flush();
  let snap = snapFlash(scene); eq(snap.hidden, false, "升级送审成功显示回执"); includes(snap.text, "141", "回执包含待审提案编号"); includes(snap.text, "升级", "回执说明是升级模板提案");
  eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "已消费的预览校验和不能再次提交");
  eq(q(upForm(scene), '[data-value-field="approval_code"]').value, "REL-001", "提交成功保留当前填写以核对");
  eq(callsTo(scene, "/api/records/record_upgrade_submit").length, 1, "成功回执后不自动重发写入");
  eq(scene.doc.getElementById("record-title").value, "旧交接记录", "原记录普通编辑表单未被升级预览/提交覆盖");
});

scenario("record_upgrade_submit_conflict_keeps_all_inputs_and_allows_fresh_preview", async () => {
  const scene = await bootUpgrade({ available: true });
  let req = await prepareUpgradePreview(scene, CHECK1, function (s) { setInput(q(upForm(s), '[data-value-field="reviewer"]'), "复核甲"); });
  const form = upForm(scene); const code = q(form, '[data-value-field="approval_code"]'); const reviewer = q(form, '[data-value-field="reviewer"]');
  eq(reviewer.value, "复核甲", "复核人已在预览前填写");
  req.resolve(upgradePreviewFixture(CHECK1)); await flush();
  click(scene.doc.getElementById("record-upgrade-submit-btn"));
  const write = pendingOne(scene, "/api/records/record_upgrade_submit");
  write.reject(httpError(409, { error: "升级预览校验和已失效（内容、记录版本或模板版本已变化），请重新预览。", code: "preview_stale" })); await flush(3);
  let snap = snapFlash(scene);
  eq(scene.doc.getElementById("upgrade-title").value, "旧交接记录", "冲突后标题输入保留"); eq(scene.doc.getElementById("upgrade-summary").value, "旧摘要", "冲突后摘要输入保留");
  eq(code.value, "REL-001", "冲突后发表审批号输入完整保留"); eq(reviewer.value, "复核甲", "冲突后复核人输入完整保留");
  eq(scene.doc.getElementById("upgrade-rationale").value, "升级到模板 v2 补审批号", "冲突后升级理由保留"); eq(scene.doc.getElementById("upgrade-evidence").value, "u1", "冲突后证据输入保留");
  includes(snap.text, "升级预览校验和已失效", "显示服务端冲突/过期原因"); excludes(snap.text, "已生成升级模板提案", "冲突不得提示已生成提案");
  eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "提交冲突后旧预览校验和作废，必须重新预览"); eq(scene.doc.getElementById("record-upgrade-preview-result").hidden, true, "已失效的旧升级预览不可继续展示为有效");
  eq(callsTo(scene, "/api/records/record_upgrade_submit").length, 1, "冲突后不得自动重发");
  click(scene.doc.getElementById("record-upgrade-preview-btn"));
  req = pendingOne(scene, "/api/records/record_upgrade_preview");
  eq(JSON.stringify(req.body.values), JSON.stringify({ owner: "张三", status: "已核对", approval_code: "REL-001", reviewer: "复核甲" }), "重新预览携带保留并补齐后的最新值");
  eq(req.body.title, "旧交接记录", "重新预览保留标题"); eq(req.body.summary, "旧摘要", "重新预览保留摘要"); deepEq(req.body.evidence_msg_uids, ["u1"], "重新预览保留证据");
  req.resolve(upgradePreviewFixture(CHECK2)); await flush();
  eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, false, "重新预览成功后恢复可提交");
  click(scene.doc.getElementById("record-upgrade-submit-btn")); const second = pendingOne(scene, "/api/records/record_upgrade_submit");
  eq(second.body.preview_checksum, CHECK2, "重试提交使用新预览校验和"); eq(second.body.rationale, "升级到模板 v2 补审批号", "重试仍携带原理由"); eq(q(upForm(scene), '[data-value-field="approval_code"]').value, "REL-001", "重试值仍完整");
});

scenario("record_upgrade_preview_error_keeps_inputs_and_edit_during_flight_cancels_stale_result", async () => {
  const scene = await bootUpgrade({ available: true }); startUpgrade(scene);
  const form = upForm(scene); const code = q(form, '[data-value-field="approval_code"]');
  setInput(scene.doc.getElementById("upgrade-rationale"), "保留理由甲"); setInput(scene.doc.getElementById("upgrade-evidence"), "u1");
  setInput(code, "REL-001");
  click(scene.doc.getElementById("record-upgrade-preview-btn"));
  let req = pendingOne(scene, "/api/records/record_upgrade_preview");
  // 必填缺失等 422 服务端拒绝：保留全部输入并提示原因，不可启用提交。
  req.reject(httpError(422, { error: "缺少必填字段：发布审批号（approval_code）", code: "missing_required_value" })); await flush(3);
  let snap = snapFlash(scene); includes(snap.text, "缺少必填字段", "预览校验失败显示服务端原因"); eq(code.value, "REL-001", "预览失败保留目标值输入"); eq(scene.doc.getElementById("upgrade-rationale").value, "保留理由甲", "预览失败保留理由"); eq(scene.doc.getElementById("upgrade-evidence").value, "u1", "预览失败保留证据");
  eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "预览失败不可提交"); eq(scene.doc.getElementById("record-upgrade-preview-result").hidden, true, "预览失败不显示有效预览");
  click(scene.doc.getElementById("record-upgrade-preview-btn")); req = pendingOne(scene, "/api/records/record_upgrade_preview");
  // A→B→A：文本回到同样也要作废旧响应。
  setInput(code, "REL-002"); setInput(code, "REL-001");
  req.resolve(upgradePreviewFixture(CHECK1)); await flush(3);
  snap = snapFlash(scene); eq(code.value, "REL-001", "A→B→A 后输入值保留");
  eq(scene.doc.getElementById("record-upgrade-preview-result").hidden, true, "编辑代次变化后迟到的升级预览结果不得显示"); eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "A→B→A 后不得复用旧预览提交");
  click(scene.doc.getElementById("record-upgrade-submit-btn")); await flush(3); eq(callsTo(scene, "/api/records/record_upgrade_submit").length, 0, "无当前有效预览时强制提交不得发写请求");
  click(scene.doc.getElementById("record-upgrade-preview-btn")); req = pendingOne(scene, "/api/records/record_upgrade_preview");
  eq(req.body.values.approval_code, "REL-001", "新预览发送当前 A 值");
  req.resolve(upgradePreviewFixture(CHECK2)); await flush(); eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, false, "当前新预览通过后可提交");
  setInput(code, "REL-888"); click(scene.doc.getElementById("record-upgrade-preview-btn")); req = pendingOne(scene, "/api/records/record_upgrade_preview");
  setInput(code, "REL-999"); req.reject(new Error("net-upgrade-old-A")); await flush(3);
  snap = snapFlash(scene); eq(code.value, "REL-999", "旧预览在途继续编辑 B 保留");
  excludes(snap.text, "net-upgrade-old-A", "旧升级预览的迟到网络失败不得显示在新编辑下"); excludes(snap.text, "升级预览未完成", "过期预览失败不得触发外层提示");
  eq(scene.doc.getElementById("record-upgrade-preview-result").hidden, true, "迟到失败不显示预览"); eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "仍不可提交");
});

scenario("record_upgrade_double_click_single_write_and_scope_switch_blocks_late_success", async () => {
  const scene = await bootUpgrade({ available: true });
  const req = await prepareUpgradePreview(scene, CHECK1); req.resolve(upgradePreviewFixture(CHECK1)); await flush();
  const submitBtn = scene.doc.getElementById("record-upgrade-submit-btn"); eq(submitBtn.disabled, false, "预览后提交按钮可用");
  click(submitBtn); click(submitBtn); await flush(2);
  const writes = callsTo(scene, "/api/records/record_upgrade_submit"); eq(writes.length, 1, "连点升级提交只发出一次写请求");
  const oldWrite = pendingOne(scene, "/api/records/record_upgrade_submit");
  // 写请求在途时切换账号/群：旧范围成功响应不得污染新范围界面或触发新范围刷新。
  setSelect(scene.doc.getElementById("records-scope"), "2/22"); await flush(2);
  const catB = pendingOne(scene, "/api/records/catalog"); catB.resolve(CAT_B_UP); await flush();
  let snap = recordsSnapshot(scene); eq(snap.scope, "2/22", "切换到乙群"); includes(snap.note, "乙账号", "范围提示为乙群"); eq(scene.doc.getElementById("record-upgrade-form"), null, "切群后旧范围升级表单清空"); eq(scene.doc.getElementById("upgrade-title"), null, "旧升级输入不残留");
  const catalogBefore = callsTo(scene, "/api/records/catalog").length;
  oldWrite.resolve({ ok: true, kind: "record", proposal_id: 142, created: true, review_status: "pending", record_action: "upgrade", preview: { preview_checksum: CHECK1 } }); await flush(5);
  snap = recordsSnapshot(scene); eq(snap.scope, "2/22", "迟到升级成功不改范围"); excludes(snap.flash, "142", "甲群迟到升级提案编号不得显示在乙群"); excludes(snap.detail, "旧交接记录", "旧范围详情/升级表单不得回填乙群"); eq(snap.flashHidden, true, "乙群不显示甲群迟到成功回执");
  eq(callsTo(scene, "/api/records/catalog").length, catalogBefore, "迟到写成功不得触发乙群目录刷新请求"); eq(callsTo(scene, "/api/records/record_upgrade_submit").length, 1, "切群后也没有重发旧写");
});

scenario("record_upgrade_submit_success_during_new_edit_keeps_new_input_and_acknowledges", async () => {
  const scene = await bootUpgrade({ available: true });
  const req = await prepareUpgradePreview(scene, CHECK1); req.resolve(upgradePreviewFixture(CHECK1)); await flush();
  click(scene.doc.getElementById("record-upgrade-submit-btn"));
  const write = pendingOne(scene, "/api/records/record_upgrade_submit"); eq(write.body.values.approval_code, "REL-001", "写请求基于发送稿 REL-001");
  const form = upForm(scene); const code = q(form, '[data-value-field="approval_code"]'); const reviewer = q(form, '[data-value-field="reviewer"]');
  setInput(code, "REL-NEW"); setInput(reviewer, "新复核人");
  write.resolve({ ok: true, kind: "record", proposal_id: 143, created: true, review_status: "pending", record_action: "upgrade", preview: { preview_checksum: CHECK1 } }); await flush(3);
  const quiet = pendingOne(scene, "/api/records/catalog"); quiet.resolve(CAT_UP_LIST); await flush(3);
  const snap = snapFlash(scene);
  eq(code.value, "REL-NEW", "写成功不得覆盖在途继续编辑的 approval_code"); eq(reviewer.value, "新复核人", "新复核人输入保留"); eq(scene.doc.getElementById("upgrade-rationale").value, "升级到模板 v2 补审批号", "理由保留");
  includes(snap.text, "已生成升级模板提案", "旧快照确实送审成功须如实回执"); includes(snap.text, "143", "成功回执包含提案编号"); includes(snap.text, "当前编辑内容已变化", "说明当前新输入未包含在已提交快照中");
  excludes(snap.text, "已生成待审提案", "不得把升级提案误报成普通新建提案");
  eq(scene.doc.getElementById("record-upgrade-submit-btn").disabled, true, "消费后的旧预览不再可提交，新输入需另行预览"); eq(callsTo(scene, "/api/records/record_upgrade_submit").length, 1, "写成功不自动重发");
});

// ───────────────────────── R3 引用选择器返修场景 ─────────────────────────
const REF_OPTIONS = [
  { id: 10, kind: "member", kind_label: "成员", label: "张三", version: 4, scope_id: 1 },
  { id: 20, kind: "entity", kind_label: "实体", label: "交接规范", version: 7, scope_id: 1 },
  { id: 21, kind: "entity", kind_label: "实体", label: "回滚手册", version: 2, scope_id: 11 },
  { id: 30, kind: "work", kind_label: "作品", label: "研发手册", version: 3, scope_id: 11 },
  { id: 40, kind: "chapter", kind_label: "章节", label: "发布章节", version: 5, scope_id: 11 },
  { id: 50, kind: "meme", kind_label: "梗", label: "交接暗号", version: 1, scope_id: 11 },
  { id: 60, kind: "episode", kind_label: "话题", label: "上线交接话题", version: 6, scope_id: 11 },
  { id: 70, kind: "entity", kind_label: "实体", label: "账号级回滚词条", version: 1, scope_id: 1 },
  { id: 71, kind: "entity", kind_label: "实体", label: "同名的另一个实体", version: 9, scope_id: 11 },
  { id: 101, kind: "record", kind_label: "通用记录", label: "本账号记录", version: 3, scope_id: 11 },
];
const CAT_CHOICES = catalogF({ templates: [tplRow(7, "交接全类型模板", 1, DEF_ALL)], classes: [clsRowF(201, "交接类", 2), clsRowF(202, "回滚类", 1)], reference_options: REF_OPTIONS });
function refOptionTexts(sel) { return sel.options.map(o => o.textContent); }

scenario("class_builder_reference_pickers_choose_by_type_and_name_and_bind_versions", async () => {
  const scene = await formsBoot(CAT_CHOICES);
  const root = scene.doc.getElementById("merge-builder"); assert(root, "缺少合并定义普通控件");
  const raw = clsDefF("引用选择合并稿", "选择"); raw.match.x_future_match = { keep: 1 };
  setInput(scene.doc.getElementById("merge-definition"), pretty(raw));
  const kindSel = q(root, '[data-ref-kind="include"]'); assert(kindSel, "应提供按对象类型筛选的普通选择控件");
  const typeTexts = refOptionTexts(kindSel).join("|");
  for (const label of ["全部类型", "成员", "实体", "作品", "章节", "梗", "话题", "通用记录"]) assert(typeTexts.indexOf(label) >= 0, "引用类型选择应显示中文类型 " + label + "；实际=" + typeTexts);
  let nameSel = q(root, '[data-ref-select="include"]'); eq(nameSel.value, "", "对象名称下拉默认未选择，不替用户暗选");
  const allTexts = refOptionTexts(nameSel).join("|");
  for (const marker of ["成员 · 张三（v4）", "实体 · 交接规范（v7）", "作品 · 研发手册（v3）", "通用记录 · 本账号记录（v3）"]) assert(allTexts.indexOf(marker) >= 0, "按类型和名称展示可选对象及版本 " + marker + "；实际=" + allTexts);
  setSelect(kindSel, "entity");
  nameSel = q(root, '[data-ref-select="include"]');
  deepEq(Array.prototype.slice.call(nameSel.options).map(o => o.value).filter(Boolean), ["20", "21", "70", "71"], "类型切换只保留该类型的对象候选");
  const entityTexts = refOptionTexts(nameSel).join("|"); excludes(entityTexts, "张三", "选实体类型时不应混入成员"); includes(entityTexts, "同名的另一个实体", "同名不同编号的对象仍可按名称区分");
  setSelect(nameSel, "21"); click(q(root, '[data-ref-add="include"]'));
  let out = jsonAt(scene, "merge-definition");
  deepEq(out.match.include_refs, [{ object_id: 21, version: 2 }], "普通选择回滚手册后自动绑定当前对象版本 v2（只写 object_id/version）");
  eq(out.match.x_future_match.keep, 1, "添加引用不得丢未知 match 字段"); eq(out.name, "引用选择合并稿", "其余分类定义保持");
  let rows = root.querySelectorAll('[data-class-ref-item="include"]'); eq(rows.length, 1, "已纳入对象显示为一行直接关联");
  for (const marker of ["实体", "回滚手册", "v2"]) includes(rows[0].textContent, marker, "直接纳入行显示类型、名称与绑定版本 " + marker);
  // 排除对象：同样按类型与名称选择，不要求用户手写编号。
  const kindEx = q(root, '[data-ref-kind="exclude"]'); assert(kindEx, "排除对象也应提供类型筛选");
  setSelect(kindEx, "record"); let nameEx = q(root, '[data-ref-select="exclude"]');
  deepEq(Array.prototype.slice.call(nameEx.options).map(o => o.value).filter(Boolean), ["101"], "排除对象按类型筛选出通用记录");
  includes(refOptionTexts(nameEx).join("|"), "通用记录 · 本账号记录（v3）", "排除候选也按类型与名称显示");
  setSelect(nameEx, "101"); click(q(root, '[data-ref-add="exclude"]'));
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.exclude_ids, [101], "普通选择排除对象后只保存对象编号");
  rows = root.querySelectorAll('[data-class-ref-item="exclude"]'); eq(rows.length, 1, "已排除对象显示为一行直接关联"); includes(rows[0].textContent, "通用记录", "排除行显示类型"); includes(rows[0].textContent, "本账号记录", "排除行显示名称");
  // 移除与去重都走普通按钮；残留未知字段不受影响。
  click(q(root, '[data-class-ref-remove="include"]')); out = jsonAt(scene, "merge-definition"); deepEq(out.match.include_refs, [], "移除按钮取消直接纳入"); eq(root.querySelectorAll('[data-class-ref-item="include"]').length, 0, "纳入列表清空");
  deepEq(out.match.exclude_ids, [101], "移除纳入不影响排除列表"); eq(out.match.x_future_match.keep, 1, "移除引用不丢未知 match 字段");
  click(q(root, '[data-class-ref-remove="exclude"]')); out = jsonAt(scene, "merge-definition"); deepEq(out.match.exclude_ids, [], "移除按钮取消直接排除");
  // 重复添加相同对象不生成重复项。
  setSelect(q(root, '[data-ref-kind="include"]'), "entity"); setSelect(q(root, '[data-ref-select="include"]'), "21"); click(q(root, '[data-ref-add="include"]')); click(q(root, '[data-ref-add="include"]'));
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.include_refs, [{ object_id: 21, version: 2 }], "相同对象与版本重复添加保持幂等不重复");
});

scenario("class_builder_preserves_unknown_invisible_and_old_version_references", async () => {
  const scene = await formsBoot(CAT_CHOICES);
  const root = scene.doc.getElementById("merge-builder");
  const raw = clsDefF("保留旧引用测试", "旧引用"); raw.match.x_extra = { keep: true };
  raw.match.include_refs = [ { object_id: 21, version: 1, x_keep_ref: "纳入未知键" }, { object_id: 20, version: 7, kind: "object_ref", x_extra: "允许的类型提示也保留" }, { object_id: 999, version: 8, x_hidden: "不可见旧引用也保留" } ];
  raw.match.exclude_ids = [10, 777];
  setInput(scene.doc.getElementById("merge-definition"), pretty(raw));
  let text = root.textContent;
  for (const marker of ["回滚手册", "固定 v1", "未自动", "交接规范", "原引用（当前不可见）", "固定 v8", "张三", "成员", "原排除项（当前不可见）"]) assert(text.indexOf(marker) >= 0, "旧引用展示应包含 " + marker + "；实际=" + text.slice(-1200));
  excludes(text, "绝密", "不可见旧引用不展示受限详情名称"); excludes(text, "#999", "普通列表不把内部编号当作主要名称");
  eq(JSON.stringify(jsonAt(scene, "merge-definition").match.include_refs), JSON.stringify(raw.match.include_refs), "仅渲染载入不得改写旧引用（含未知键、旧版本、不可见项）");
  setInput(q(root, '[data-class-prop="name"]'), "编辑其他字段后的名称");
  let out = jsonAt(scene, "merge-definition"); eq(out.name, "编辑其他字段后的名称", "分类其他字段可编辑");
  eq(JSON.stringify(out.match.include_refs), JSON.stringify(raw.match.include_refs), "改分类名后旧 include_refs 原样保留，不默换版本也不删未知项");
  deepEq(out.match.exclude_ids, [10, 777], "改分类名后旧 exclude_ids 原样保留");
  // 编辑不可见旧引用之外的可选值，旧版本仍必须原样保留。
  setSelect(q(root, '[data-ref-kind="include"]'), "entity"); setSelect(q(root, '[data-ref-select="include"]'), "21"); click(q(root, '[data-ref-add="include"]'));
  out = jsonAt(scene, "merge-definition");
  eq(out.match.include_refs.length, 4, "显式新增当前可见对象作为新条目");
  eq(JSON.stringify(out.match.include_refs.slice(0, 3)), JSON.stringify(raw.match.include_refs), "新增不得改动既有旧版本/不可见/带未知键引用");
  deepEq(out.match.include_refs[3], { object_id: 21, version: 2 }, "新增条目绑定当前可见版本 v2，而不是替换旧的 v1");
  text = root.textContent; includes(text, "固定 v1", "旧的 v1 仍显示"); includes(text, "原引用（当前不可见）", "不可见旧项仍保留"); excludes(text, "绝密", "仍不泄露不可见名称");
  // 排除列表：重复旧编号不重复；按可见类型/名称新增另一项并完整保留旧值。
  setSelect(q(root, '[data-ref-kind="exclude"]'), "member"); setSelect(q(root, '[data-ref-select="exclude"]'), "10"); click(q(root, '[data-ref-add="exclude"]'));
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.exclude_ids, [10, 777], "排除列表重复添加已存在编号保持幂等；旧不可见项不被替换");
  setSelect(q(root, '[data-ref-kind="exclude"]'), "work"); setSelect(q(root, '[data-ref-select="exclude"]'), "30"); click(q(root, '[data-ref-add="exclude"]'));
  out = jsonAt(scene, "merge-definition"); deepEq(out.match.exclude_ids, [10, 777, 30], "新增可见排除对象追加到旧列表之后"); eq(out.match.x_extra.keep, true, "引用编辑保留未知 match 字段");
  text = root.textContent; includes(text, "作品 · 研发手册", "新增排除项显示中文类型和名称"); includes(text, "原排除项（当前不可见）", "不可见旧排除项仍保留");
});

scenario("record_detail_title_input_preserves_spaces_and_quotes", async () => {
  const scene = await formsBoot(CAT_UP_LIST); const info = recordInfoUp({ available: false, templateVersion: 2, head: 2, version: 4 });
  info.record.title = "旧 交接 记录 带空格"; info.object.title = info.record.title;
  await openRecordF(scene, 101, info);
  let title = scene.doc.getElementById("record-title"); assert(title, "记录详情应有普通标题输入");
  eq(title.value, "旧 交接 记录 带空格", "record-title 的 value 必须加引号，带空格的标题不得被截断成第一段");
  const scene2 = await formsBoot(CAT_UP_LIST); const info2 = recordInfoUp({ available: false, templateVersion: 2, head: 2, version: 4 });
  info2.record.title = "带 \"引号\" 的 交接 标题";
  await openRecordF(scene2, 101, info2);
  eq(scene2.doc.getElementById("record-title").value, "带 \"引号\" 的 交接 标题", "带引号与空格的标题也完整保留并正确转义");
});

scenario("class_builder_fields_have_accessible_chinese_labels_not_code_primary", async () => {
  const scene = await formsBoot(CAT_CHOICES); const root = scene.doc.getElementById("merge-builder");
  setInput(scene.doc.getElementById("merge-definition"), pretty(clsDefF("可访问标签测试", "标签")));
  const labelTexts = root.querySelectorAll("label,legend,strong").map(l => l.textContent.trim());
  for (const marker of ["分类名称", "用途说明", "别称", "纳入边界", "排除边界", "正例问句", "反例问句", "补查词", "可匹配的对象类型", "限定领域", "限定分类", "任一关键词命中", "全部关键词命中", "排除关键词", "直接纳入的对象", "直接排除的对象"]) assert(labelTexts.some(t => t.indexOf(marker) >= 0), "应使用中文主标签 " + marker + "；实际标签=" + JSON.stringify(labelTexts));
  for (const code of ["match.any", "match.all", "match.kinds", "match.domains", "match.categories", "match.none", "include_refs", "exclude_ids"]) excludes(labelTexts.join("|"), code, "可见标签不得用内部代码 " + code + " 当主标签");
  const controls = root.querySelectorAll("input,textarea,select,button");
  for (const c of controls) {
    let accessible = c.getAttribute("aria-label") || "";
    if (!accessible && c.id) { const label = root.querySelector('label[for="' + c.id + '"]'); if (label) accessible = label.textContent; }
    if (!accessible && c.tagName === "BUTTON") accessible = c.textContent;
    assert(accessible && accessible.trim().length > 0, "分类项控件必须有可访问名称：" + c.tagName + " " + JSON.stringify(Object.fromEntries(c.attrs)));
    assert(/[\u4e00-\u9fff]/.test(accessible), "可访问名称应为中文而非裸代码：" + accessible);
  }
  const dedup = new Set(); for (const c of controls) { if (c.id) { assert(!dedup.has(c.id), "控件 id 不得重复：" + c.id); dedup.add(c.id); } }
});

scenario("split_class_reference_pickers_bind_versions_and_keep_headers_and_unknown_fields", async () => {
  const scene = await formsBoot(CAT_CHOICES);
  const srcRoot = scene.doc.getElementById("split-source-builder"); const newRoots = scene.doc.getElementById("split-new-builders");
  const section = newRoots.querySelector('[data-split-new-index="0"]'); assert(section, "默认新分类卡片");
  const arr0 = jsonAt(scene, "split-new-definitions"); arr0[0].x_split_unknown = { keep: "新分类未知键" };
  setInput(scene.doc.getElementById("split-new-definitions"), pretty(arr0));
  let builder = q(section, '[data-class-builder="split-new"]');
  setSelect(q(builder, '[data-ref-kind="include"]'), "chapter");
  const chapterChoices = q(builder, '[data-ref-select="include"]'); deepEq(Array.prototype.slice.call(chapterChoices.options).map(o => o.value).filter(Boolean), ["40"], "拆分新分类按类型筛选章节候选");
  includes(chapterChoices.options[1].textContent, "章节 · 发布章节（v5）", "拆分类候选同样按中文类型名称与版本显示");
  setSelect(chapterChoices, "40"); click(q(builder, '[data-ref-add="include"]'));
  let arr = jsonAt(scene, "split-new-definitions");
  deepEq(arr[0].match.include_refs, [{ object_id: 40, version: 5 }], "拆分新分类的普通选择自动绑定章节当前版本 v5");
  eq(arr[0].x_split_unknown.keep, "新分类未知键", "拆分新分类加引用保留未知键");
  eq(section.querySelectorAll("[data-split-class-remove]").length, 1, "新分类增改引用后删除按钮和标题仍在（不得整段重绘丢掉）"); includes(section.textContent, "新分类 1", "新分类标题仍在");
  builder = q(section, '[data-class-builder="split-new"]');
  includes(q(builder, '[data-class-ref-item="include"]').textContent, "发布章节", "拆分新分类直接纳入行显示章节名称");
  setSelect(q(builder, '[data-ref-kind="exclude"]'), "record"); setSelect(q(builder, '[data-ref-select="exclude"]'), "101"); click(q(builder, '[data-ref-add="exclude"]'));
  arr = jsonAt(scene, "split-new-definitions"); deepEq(arr[0].match.exclude_ids, [101], "拆分新分类的普通排除选择保存编号");
  eq(section.querySelectorAll("[data-split-class-remove]").length, 1, "再添加排除后删除按钮仍在");
  includes(q(section, '[data-class-ref-item="exclude"]').textContent, "本账号记录", "拆分新分类排除行显示对象名称");
  // 拆分源定义也使用同一按类型/名称选择器，且只改自己的定义。
  setSelect(q(srcRoot, '[data-ref-kind="include"]'), "work");
  const workChoices = q(srcRoot, '[data-ref-select="include"]'); deepEq(Array.prototype.slice.call(workChoices.options).map(o => o.value).filter(Boolean), ["30"], "拆分源定义按类型筛选作品候选");
  setSelect(workChoices, "30"); click(q(srcRoot, '[data-ref-add="include"]'));
  const srcOut = jsonAt(scene, "split-source-definition"); deepEq(srcOut.match.include_refs, [{ object_id: 30, version: 3 }], "拆分源直接纳入选择自动绑定作品版本 v3");
  arr = jsonAt(scene, "split-new-definitions"); deepEq(arr[0].match.include_refs, [{ object_id: 40, version: 5 }], "编辑拆分源引用不影响新分类的定义");
  click(q(srcRoot, '[data-class-ref-remove="include"]')); eq(jsonAt(scene, "split-source-definition").match.include_refs.length, 0, "拆分源移除引用同步；普通移除可用");
  click(q(builder, '[data-class-ref-remove="include"]')); click(q(builder, '[data-class-ref-remove="exclude"]'));
  arr = jsonAt(scene, "split-new-definitions"); deepEq(arr[0].match.include_refs, [], "拆分新分类移除纳入引用同步"); deepEq(arr[0].match.exclude_ids, [], "拆分新分类移除排除引用同步"); eq(arr[0].x_split_unknown.keep, "新分类未知键", "移除引用仍保留未知键");
});

// ───────────────────────── 场景运行器 ─────────────────────────
async function main() {
  const requested = process.argv.slice(2);
  if (requested.length === 1 && requested[0] === "--list") { for (const name of Object.keys(scenarios)) console.log(name); return; }
  const names = requested.length ? requested : Object.keys(scenarios); let failed = 0;
  for (const name of names) {
    if (!scenarios[name]) { console.error("未知场景：" + name); process.exitCode = 2; return; }
    try { await scenarios[name](); console.log("ok - " + name); }
    catch (err) { failed++; console.log("not ok - " + name); const lines = err && err.stack ? String(err.stack).split("\n") : [String(err)]; console.log(lines.slice(0, err instanceof AssertionFailure ? 4 : 10).map(x => "    " + x).join("\n")); }
  }
  if (failed) { console.log(failed + " failed, " + (names.length - failed) + " passed"); process.exitCode = 1; } else console.log(names.length + " passed, 0 failed");
}
process.on("unhandledRejection", err => { console.error("unhandledRejection: " + (err && err.stack || err)); process.exitCode = 1; });
main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
