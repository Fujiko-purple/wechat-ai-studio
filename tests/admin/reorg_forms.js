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


// ───────────────────────── 普通合并夹具与场景 ─────────────────────────
const oldReorgLine = fs.readFileSync(path.join(__dirname, "editor_races.js"), "utf8").split("\n").find(x => x.startsWith("const REORG_HTML"));
const BASE_REORG_HTML = JSON.parse(oldReorgLine.slice(oldReorgLine.indexOf("=") + 1).trim().replace(/;$/, ""));
const ORDINARY_HTML = [
  '<section id="reorg-ordinary-merge" class="reorg-ordinary" aria-labelledby="reorg-ordinary-title">',
  '<div class="reorg-ordinary-head"><div><h3 id="reorg-ordinary-title">普通合并（单组同类型）</h3><p class="muted">按对象类型和名称选择保留对象与并入对象；界面绑定当前对象版本并生成下方现有计划交预览、保存和送审。受限、截断、空壳或不兼容对象不可选。</p></div><button type="button" class="btn" id="reorg-ordinary-reset">新建/清空普通合并</button></div>',
  '<div id="reorg-ordinary-guard" class="callout notice reorg-ordinary-guard" role="status" hidden></div>',
  '<div class="reorg-ordinary-search"><div><label for="reorg-object-query">按名称查找可合并对象</label><input id="reorg-object-query" type="search" maxlength="40" placeholder="输入名称或短摘要"></div><div><label for="reorg-object-type">对象类型</label><select id="reorg-object-type"><option value="">全部可合并类型</option></select></div><button type="button" class="btn" id="reorg-object-search">查找对象</button></div>',
  '<div id="reorg-object-list-status" role="status" aria-live="polite"></div><div id="reorg-object-list" class="reorg-object-list" role="list" aria-label="可合并对象候选"></div><div class="reorg-pager"><button type="button" class="btn" id="reorg-object-prev" disabled>上一页</button><span id="reorg-object-page"></span><button type="button" class="btn" id="reorg-object-next" disabled>下一页</button></div>',
  '<div id="reorg-ordinary-error" class="callout callout-error" role="alert" hidden></div>',
  '<div class="reorg-merge-selection"><div><h4>保留对象</h4><div id="reorg-merge-retain" aria-live="polite">尚未选择保留对象。</div></div><div><h4>并入对象（同类）</h4><div id="reorg-merge-absorb-list" aria-live="polite">尚未选择并入对象。</div></div></div>',
  '<div class="reorg-merge-details"><h4>业务字段差异</h4><div id="reorg-merge-fields"></div><h4>来源去向</h4><div id="reorg-merge-sources"></div><h4>别名去向</h4><div id="reorg-merge-aliases"></div><h4>关系去向</h4><div id="reorg-merge-links"></div><h4>子项去向</h4><div id="reorg-merge-children"></div></div>',
  '</section>'
].join("");
const SPLIT_ORDINARY_HTML = [
  '<section id="reorg-ordinary-split" class="reorg-ordinary reorg-ordinary-split" aria-labelledby="reorg-split-title">',
  '<div class="reorg-ordinary-head"><div><h3 id="reorg-split-title">普通拆分（单组同类）</h3><p class="muted">按名称选择完整可拆来源，编辑多个同类型新部分的字段，并各自勾选本群原消息整条或片段。首版支持实体、梗、话题、作品与章节等常规对象；成员不推定身份，通用记录当前不支持，均明确标注不可用。</p></div><button type="button" class="btn" id="reorg-split-reset">新建/清空普通拆分</button></div>',
  '<div id="reorg-split-guard" class="callout notice reorg-ordinary-guard" role="status" hidden></div>',
  '<div class="reorg-ordinary-search"><div class="reorg-field"><label for="reorg-split-query">按名称查找可拆来源</label><input id="reorg-split-query" type="search" maxlength="100" placeholder="输入名称或短摘要" autocomplete="off"></div><div class="reorg-field"><label for="reorg-split-type">来源类型</label><select id="reorg-split-type"><option value="">全部可拆类型</option></select></div><button type="button" class="btn" id="reorg-split-search">查找可拆来源</button></div>',
  '<div id="reorg-split-list-status" class="muted" role="status" aria-live="polite"></div><div id="reorg-split-list" class="reorg-object-list" role="list" aria-label="可拆来源候选"></div><div class="reorg-pager"><button type="button" class="btn" id="reorg-split-prev" disabled>上一页</button><span id="reorg-split-page" role="status"></span><button type="button" class="btn" id="reorg-split-next" disabled>下一页</button></div>',
  '<div id="reorg-split-error" class="callout callout-error" role="alert" hidden></div>',
  '<div id="reorg-split-source" class="reorg-selected-box" aria-live="polite">尚未选择拆分来源。</div>',
  '<div id="reorg-split-editor" class="reorg-split-editor" hidden><div class="reorg-split-source-action"><div><label for="reorg-split-source-action">原对象去向</label><select id="reorg-split-source-action" disabled><option value="archive">归档原对象（可把原对象重定向到主部分）</option><option value="retain">保留原对象（可编辑残余字段）</option></select></div><div><label for="reorg-split-primary-part">主部分（归档时原对象重定向目标）</label><select id="reorg-split-primary-part" disabled></select></div></div>',
  '<div id="reorg-split-source-fields-wrap" hidden><h4>保留源对象的残余字段</h4><div id="reorg-split-source-fields" class="records-form-grid"></div></div>',
  '<div class="reorg-builder-head"><h4>拆出的新部分（同类型）</h4><button type="button" class="btn" id="reorg-split-add-part">添加部分</button></div><div id="reorg-split-parts" class="records-builder-fields"></div>',
  '<h4>可见别名分配</h4><div id="reorg-split-aliases" class="reorg-diff-list"></div><h4>可见关系分配</h4><div id="reorg-split-links" class="reorg-diff-list"></div><h4>子项分配</h4><div id="reorg-split-children" class="reorg-diff-list"></div></div>',
  '</section>'
].join("");
const TRIAL_UI_HTML = [
  '<section id="reorg-trial" class="reorg-trial" aria-labelledby="reorg-trial-title">',
  '<h3 id="reorg-trial-title">同题试查（本地对象入选对照）</h3>',
  '<p id="reorg-trial-method" class="muted">说明：试查只在隔离临时副本上运行普通本地检索，比较重组后仍有效的本地目标对象是否进入候选。它仅反映本地对象入选情况，不是模型评分，也不代表回答质量或收益保证。</p>',
  '<label for="reorg-trial-questions">试查问题（每行一个，最多12条，每条最多1000字）</label>',
  '<textarea id="reorg-trial-questions" rows="4" spellcheck="false" aria-describedby="reorg-trial-method reorg-trial-help"></textarea>',
  '<div class="reorg-trial-actions"><button type="button" class="btn" id="reorg-trial-run">运行同题试查</button><span id="reorg-trial-status" class="muted" role="status" aria-live="polite"></span></div>',
  '<small id="reorg-trial-help">评估目标由服务端根据当前计划自动推导，无需手写对象编号；试查不会修改正式知识库或索引。</small>',
  '<div id="reorg-trial-error" class="callout callout-error" role="alert" hidden></div>',
  '<section id="reorg-trial-result" class="reorg-trial-result" aria-live="polite" hidden></section>',
  '</section>'
].join("");
const REORG_FORMS_HTML = (BASE_REORG_HTML.replace('<h2>变更集计划</h2>', ORDINARY_HTML + '<details id="reorg-advanced-json" class="reorg-advanced"><summary>高级：直接编辑重组计划 JSON</summary><h2>变更集计划</h2>') + SPLIT_ORDINARY_HTML).replace('<pre id="reorg-preview-out" class="reorg-pre" tabindex="0"></pre>', '<section id="reorg-preview-summary" class="reorg-receipt" aria-label="预览与回执中文摘要" aria-live="polite" hidden></section><details id="reorg-raw-details" class="reorg-advanced reorg-raw-receipt" hidden><summary>高级：查看预览/回执原始 JSON</summary><pre id="reorg-preview-out" class="reorg-pre" tabindex="0" aria-label="原始预览或回执 JSON"></pre></details>').replace('<section id="reorg-preview-summary"', TRIAL_UI_HTML + '<section id="reorg-preview-summary"');
const GROUPS_F = [{ account: 1, owner: "甲账号", room: 11, name: "甲群" }, { account: 2, owner: "乙账号", room: 22, name: "乙群" }];
const SELECTOR_F = { list_action: "objects", detail_action: "object_detail", page_size_default: 2, page_size_max: 5, query_max_chars: 40, selectable_types: ["entity", "work", "chapter", "record"], type_labels: { entity: "知识实体", work: "知识作品", chapter: "知识章节", record: "通用记录" } };
function listItemF(id, kind, title, version, extra) { const labels = { entity: "实体", work: "作品", chapter: "章节", record: "通用记录" }; return Object.assign({ object_id: id, object_type: kind, type_label: labels[kind] || kind, version, status: "active", title, subtitle: title + "摘要", created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-20T00:00:00Z", selectable: true, reorganizable: { merge: true, split: true }, incomplete: false, incomplete_reasons: [], counts: { sources: 1, aliases: 1, links: 1, children: 0 } }, extra || {}); }
function objectsPage(items, extra) { return Object.assign({ ok: true, account_scope_id: 1, group_scope_id: 11, items, total: items.length, page: 1, page_size: 2, pages: 1, more: false, next_page: null, query: null, object_type: null, selectable_types: SELECTOR_F.selectable_types, limits: { max_page_size: 5, max_query_chars: 40 } }, extra || {}); }
function fieldItem(name, label, value, kind, immutable) { return { name, label, value, kind: kind || "text", immutable: !!immutable }; }
function entityDetailF(id, title, over) { const fields = { canonical_name: title, entity_type: "procedure", domain: "研发", summary: title + "摘要", detail: title + "详情" }; const items = [fieldItem("canonical_name", "名称", fields.canonical_name), fieldItem("entity_type", "实体类型", fields.entity_type), fieldItem("domain", "领域", fields.domain), fieldItem("summary", "摘要", fields.summary), fieldItem("detail", "详情", fields.detail)]; return Object.assign({ ok: true, account_scope_id: 1, group_scope_id: 11, object: { object_id: id, object_type: "entity", type_label: "实体", status: "active", version: 4, scope_id: 11, title, subtitle: title + "摘要", selectable: true, fields, field_items: items, sources: [], aliases: [], links: [], children: [], parent: null, counts: { sources: 0, aliases: 0, links: 0, children: 0 }, truncated: { sources: false, aliases: false, links: false, children: false }, incomplete: false, incomplete_reasons: [], blocked_operations: [], reorganizable: { merge: true, split: true } } }, over || {}); }
function createFormsReorg(options) {
  options = options || {}; const doc = new FakeDocument(REORG_FORMS_HTML); doc.readyState = "complete"; const { api, calls } = makeApi(); const storage = makeStorage(options.storage); const confirms = []; const answer = { value: options.confirm === undefined ? true : options.confirm };
  const window = { AdminUI: { api }, confirm(q) { confirms.push(q); return typeof answer.value === "function" ? answer.value(q) : answer.value; } };
  class Option { constructor(text, value) { const el = doc.createElement("option"); el.textContent = text === undefined ? "" : String(text); el.value = value === undefined ? (text === undefined ? "" : String(text)) : String(value); return el; } }
  const sandbox = { window, AdminUI: window.AdminUI, document: doc, localStorage: storage, Option, location: { search: options.search || "" }, history: { replaceState() {} }, confirm: window.confirm, console, setTimeout, clearTimeout, setImmediate, URLSearchParams, Promise };
  const context = vm.createContext(sandbox); vm.runInContext(SOURCES.reorg, context, { filename: "reorg.js" });
  return { doc, calls, storage, confirms, answer, window, context };
}
async function bootForms(options) {
  options = options || {}; const scene = createFormsReorg(options);
  pendingOne(scene, "/api/reorg/options").resolve({ groups: options.groups || GROUPS_F, selector: options.selector === undefined ? SELECTOR_F : options.selector }); await flush(3);
  // 初始化范围后应同时刷新本范围变更集与可合并对象第一页；若分两步发出则在清掉列表后等对象请求。
  let listReq = pendingCalls(scene, "/api/reorg/list").slice(-1)[0];
  if (!listReq) throw new AssertionFailure("切换范围后没有 /api/reorg/list 请求；calls=" + fmt(scene.calls.map(c => c.path)));
  listReq.resolve({ items: options.listItems || [], schema_ready: true }); await flush(3);
  const objReq = pendingCalls(scene, "/api/reorg/objects"); if (!objReq.length) throw new AssertionFailure("选择器初始没有请求 /api/reorg/objects；calls=" + fmt(scene.calls.map(c => c.path)));
  objReq[objReq.length - 1].resolve(options.objects || objectsPage([])); await flush(3);
  return scene;
}
function q(scope, sel) { const el = scope.querySelector(sel); assert(el, "缺少元素 " + sel + "；HTML=" + String(scope.innerHTML || scope.textContent || "").slice(0, 1800)); return el; }
function mergePlan(scene) { return JSON.parse(scene.doc.getElementById("reorg-plan").value); }
function ordinaryErr(scene) { const e = scene.doc.getElementById("reorg-ordinary-error"); return { hidden: e.hidden, text: e.textContent }; }
async function chooseCandidate(scene, id, action) { const card = q(scene.doc, '[data-merge-candidate="' + id + '"]'); const btn = q(card, '[data-merge-action="' + action + '"]'); click(btn); }

const scenarios = {};
function scenario(name, fn) { scenarios[name] = fn; }

scenario("task_entry_loads_exact_scope_and_draft_without_writes_and_returns_to_origin", async () => {
  const scene = await bootForms({search: "?account=2&room=22&draft=81&task=job_origin", storage: {"studio.scope": "1/11"}});
  const req = pendingOne(scene, "/api/reorg/get");
  deepEq(req.body, {account: 2, room: 22, changeset_id: 81}, "链接覆盖记忆范围并加载准确草稿");
  req.resolve({id:81, revision:3, status:"draft", plan:{schema_version:1, account_scope_id:2, group_scope_id:22, title:"原任务稿", operations:[]}, preview:{ready:true}}); await flush();
  eq(scene.doc.getElementById("reorg-draft-id").value, "81");
  eq(scene.doc.getElementById("reorg-revision").value, "3");
  eq(scene.doc.getElementById("reorg-return-task").getAttribute("href"), "/govern?account=2&room=22&run=job_origin");
  eq(scene.doc.getElementById("reorg-task-builders").open, false, "任务稿优先核对，普通新建编辑器可展开");
  assert(scene.doc.getElementById("reorg-task-builders").querySelector("#reorg-ordinary-merge"), "原普通编辑器保留");
  for (const action of ["save", "submit", "preview", "trial"]) eq(callsTo(scene, "/api/reorg/" + action).length, 0, "定位不执行" + action);
});

scenario("task_entry_rejects_invalid_or_unauthorized_scope_without_fallback", async () => {
  for (const search of ["?account=9&room=99&draft=81", "?account=2&draft=81", "?account=2&room=22&draft=0"]) {
    const scene = createFormsReorg({search});
    pendingOne(scene, "/api/reorg/options").resolve({groups:GROUPS_F, selector:SELECTOR_F}); await flush();
    eq(callsTo(scene, "/api/reorg/get").length, 0); eq(callsTo(scene, "/api/reorg/list").length, 0);
    eq(scene.doc.getElementById("reorg-scope").value, "");
    includes(scene.doc.getElementById("reorg-error").textContent, "工作稿链接");
  }
});

scenario("task_entry_scope_switch_and_wrong_response_never_load_another_draft", async () => {
  const scene = await bootForms({search:"?account=1&room=11&draft=81"});
  const req = pendingOne(scene, "/api/reorg/get");
  setSelect(scene.doc.getElementById("reorg-scope"), "1");
  req.resolve({id:81, revision:1, status:"draft", plan:{account_scope_id:1, group_scope_id:11}, preview:{ready:true}}); await flush();
  eq(scene.doc.getElementById("reorg-draft-id").value, "", "旧响应不污染新范围");
  const other = await bootForms({search:"?account=1&room=11&draft=81"});
  pendingOne(other, "/api/reorg/get").resolve({id:82, revision:1, status:"draft", plan:{account_scope_id:2, group_scope_id:22}, preview:{ready:true}}); await flush();
  eq(other.doc.getElementById("reorg-draft-id").value, "");
  includes(other.doc.getElementById("reorg-error").textContent, "不符");
});

scenario("task_entry_A_B_A_during_initial_list_does_not_reapply_entry", async () => {
  const scene = createFormsReorg({search:"?account=1&room=11&draft=81"});
  pendingOne(scene, "/api/reorg/options").resolve({groups:GROUPS_F, selector:SELECTOR_F}); await flush();
  const initial = pendingOne(scene, "/api/reorg/list");
  setSelect(scene.doc.getElementById("reorg-scope"), "1");
  setSelect(scene.doc.getElementById("reorg-scope"), "0");
  initial.resolve({items:[]}); await flush();
  eq(callsTo(scene, "/api/reorg/get").length, 0, "同范围不同代次不载入旧入口");
});

scenario("merge_discovery_uses_dynamic_selector_types_bounds_and_pagination", async () => {
  const sel = Object.assign({}, SELECTOR_F, { page_size_default: 2, page_size_max: 3, query_max_chars: 17, type_labels: { entity: "知识实体", work: "知识作品", chapter: "知识章节", record: "通用记录" } });
  const page1 = objectsPage([listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7)], { total: 3, pages: 2, more: true, next_page: 2 });
  const item3 = listItemF(103, "entity", "发布流程", 2);
  const scene = createFormsReorg();
  pendingOne(scene, "/api/reorg/options").resolve({ groups: GROUPS_F, selector: sel }); await flush(3);
  const typeSel = scene.doc.getElementById("reorg-object-type");
  deepEq(Array.prototype.slice.call(typeSel.options).map(o => o.value), ["", "entity", "work", "chapter", "record"], "类型筛选只使用服务端 selector.selectable_types");
  includes(Array.prototype.slice.call(typeSel.options).map(o => o.textContent).join("|"), "知识实体", "类型选项使用服务端 type_labels 中文标签");
  eq(scene.doc.getElementById("reorg-object-query").maxLength, 17, "查询框长度上限采用 selector.query_max_chars");
  let listReq = pendingOne(scene, "/api/reorg/list"); let objectsReq = pendingOne(scene, "/api/reorg/objects");
  deepEq({ account: objectsReq.body.account, room: objectsReq.body.room, page: objectsReq.body.page, page_size: objectsReq.body.page_size }, { account: 1, room: 11, page: 1, page_size: 2 }, "首屏 objects 请求携带当前范围及服务端默认页大小");
  eq(objectsReq.body.query, undefined, "空名称查询不发送无意义条件"); eq(objectsReq.body.object_type, undefined, "全部类型不发送类型条件");
  objectsReq.resolve(page1); listReq.resolve({ items: [], schema_ready: true }); await flush(3);
  let cards = scene.doc.getElementById("reorg-object-list").querySelectorAll("[data-merge-candidate]");
  deepEq(cards.map(c => c.getAttribute("data-merge-candidate")), ["101", "102"], "按服务端顺序列当前页对象");
  includes(cards[0].textContent, "研发交接记录", "按名称显示保留候选"); includes(cards[0].textContent, "v4", "候选显示准确版本"); includes(cards[0].textContent, "知识实体", "候选类型优先使用服务端标签");
  includes(scene.doc.getElementById("reorg-object-page").textContent, "第 1 / 2 页", "分页文本显示页数"); includes(scene.doc.getElementById("reorg-object-list-status").textContent, "共 3", "状态显示总数");
  eq(scene.doc.getElementById("reorg-object-prev").disabled, true, "第一页禁用上一页"); eq(scene.doc.getElementById("reorg-object-next").disabled, false, "还有下一页启用下一页");
  click(scene.doc.getElementById("reorg-object-next"));
  const p2 = pendingOne(scene, "/api/reorg/objects"); eq(p2.body.page, 2, "下一页按服务端 next_page 请求第 2 页"); eq(p2.body.page_size, 2, "翻页沿用 selector 默认页大小");
  p2.resolve(objectsPage([item3], { page: 2, total: 3, pages: 2, more: false, next_page: null })); await flush();
  cards = scene.doc.getElementById("reorg-object-list").querySelectorAll("[data-merge-candidate]"); deepEq(cards.map(c => c.getAttribute("data-merge-candidate")), ["103"], "第二页只列该页对象"); eq(scene.doc.getElementById("reorg-object-next").disabled, true, "末页禁用下一页"); eq(scene.doc.getElementById("reorg-object-prev").disabled, false, "非首页启用上一页");
  click(scene.doc.getElementById("reorg-object-prev")); const back = pendingOne(scene, "/api/reorg/objects"); eq(back.body.page, 1, "上一页请求 page=1"); back.resolve(page1); await flush();
  setInput(scene.doc.getElementById("reorg-object-query"), "交接"); setSelect(scene.doc.getElementById("reorg-object-type"), "entity"); click(scene.doc.getElementById("reorg-object-search"));
  const searched = pendingOne(scene, "/api/reorg/objects"); deepEq({ query: searched.body.query, object_type: searched.body.object_type, page: searched.body.page, page_size: searched.body.page_size, account: searched.body.account, room: searched.body.room }, { query: "交接", object_type: "entity", page: 1, page_size: 2, account: 1, room: 11 }, "查询按名称与类型并回到第一页，仍带当前范围");
  searched.resolve(objectsPage([listItemF(101, "entity", "研发交接记录", 4)], { query: "交接", object_type: "entity" })); await flush();
  eq(scene.doc.getElementById("reorg-object-list").querySelectorAll("[data-merge-candidate]").length, 1, "按名称查询结果正确展示");
});

function richRetainF() { const d = entityDetailF(101, "研发交接记录", {}); const o = d.object; o.version = 4; o.fields = { canonical_name: "研发交接记录", entity_type: "procedure", domain: "研发", summary: "旧摘要", detail: "旧详情" }; o.field_items = [fieldItem("canonical_name", "名称", "研发交接记录"), fieldItem("entity_type", "实体类型", "procedure"), fieldItem("domain", "领域", "研发"), fieldItem("summary", "摘要", "旧摘要"), fieldItem("detail", "详情", "旧详情")]; o.sources = [{ msg_uid: "m1", source_role: "evidence", source_order: 2, sender_name: "甲", content: "保留来源原文" }]; o.aliases = [{ alias_id: 11, alias: "发版交接", scope_id: 11, scope_type: "group", scope_label: "本群", match_mode: "exact", version: 1 }]; o.links = [{ link_id: 31, direction: "out", relation: "related_to", other_object_id: 103, other_object_type: "entity", other_type_label: "实体", other_title: "发布流程", other_version: 2, note: "", confidence: 1 }, { link_id: 33, direction: "out", relation: "mentions", other_object_id: 102, other_object_type: "entity", other_type_label: "实体", other_title: "研发交接清单", other_version: 7, note: "", confidence: 1 }]; o.counts = { sources: 1, aliases: 1, links: 2, children: 0 }; return d; }
function richAbsorbF() { const d = entityDetailF(102, "研发交接清单", {}); const o = d.object; o.version = 7; o.fields = { canonical_name: "研发交接清单", entity_type: "procedure", domain: "研发", summary: "新摘要", detail: "补充详情" }; o.field_items = [fieldItem("canonical_name", "名称", "研发交接清单"), fieldItem("entity_type", "实体类型", "procedure"), fieldItem("domain", "领域", "研发"), fieldItem("summary", "摘要", "新摘要"), fieldItem("detail", "详情", "补充详情")]; o.sources = [{ msg_uid: "m1", source_role: "evidence", source_order: 5, sender_name: "乙", content: "并入来源原文" }, { msg_uid: "m2", source_role: "origin", source_order: 1, sender_name: "甲", content: "独有来源原文" }]; o.aliases = [{ alias_id: 21, alias: "上线交接", scope_id: 11, scope_type: "group", scope_label: "本群", match_mode: "exact", version: 1 }, { alias_id: 22, alias: "发版交接", scope_id: 11, scope_type: "group", scope_label: "本群", match_mode: "exact", version: 1 }]; o.links = [{ link_id: 33, direction: "in", relation: "mentions", other_object_id: 101, other_object_type: "entity", other_type_label: "实体", other_title: "研发交接记录", other_version: 4, note: "", confidence: 1 }, { link_id: 32, direction: "out", relation: "related_to", other_object_id: 103, other_object_type: "entity", other_type_label: "实体", other_title: "发布流程", other_version: 2, note: "", confidence: 1 }, { link_id: 34, direction: "out", relation: "mentions", other_object_id: 103, other_object_type: "entity", other_type_label: "实体", other_title: "发布流程", other_version: 2, note: "", confidence: 1 }]; o.counts = { sources: 2, aliases: 2, links: 3, children: 0 }; return d; }
async function pickRichMerge(scene) {
  await chooseCandidate(scene, 101, "retain");
  const r1 = pendingOne(scene, "/api/reorg/object_detail"); deepEq(r1.body, { account: 1, room: 11, object_id: 101 }, "选择保留对象前核实对象详情");
  r1.resolve(richRetainF()); await flush();
  includes(scene.doc.getElementById("reorg-merge-retain").textContent, "研发交接记录", "保留对象按名称显示"); includes(scene.doc.getElementById("reorg-merge-retain").textContent, "v4", "保留对象显示准确版本");
  await chooseCandidate(scene, 102, "absorb");
  const r2 = pendingOne(scene, "/api/reorg/object_detail"); deepEq(r2.body, { account: 1, room: 11, object_id: 102 }, "选择并入对象前核实对象详情");
  r2.resolve(richAbsorbF()); await flush();
}

scenario("merge_select_retain_and_absorb_by_name_binds_versions_and_displays_differences", async () => {
  const items = [listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7), listItemF(103, "entity", "发布流程", 2)];
  const scene = await bootForms({ objects: objectsPage(items, { total: 3 }) });
  const cards = scene.doc.getElementById("reorg-object-list").querySelectorAll("[data-merge-candidate]");
  eq(cards.length, 3, "候选列表展示三个可合并对象"); includes(cards[0].textContent, "研发交接记录", "按名称选择保留对象，无需手写编号"); includes(cards[0].textContent, "知识实体", "候选使用服务端类型标签"); includes(cards[0].textContent, "可合并", "展示服务端可合并能力");
  // 未选保留对象前，并入按钮应禁用并给出提示；强制点击不发详情请求。
  const absorbBtn = q(cards[0], '[data-merge-action="absorb"]'); eq(absorbBtn.disabled, true, "未选保留对象时并入按钮禁用"); includes(cards[0].textContent, "请先选择保留对象", "禁用原因可见");
  const before = scene.calls.length; click(absorbBtn); await flush(2); eq(scene.calls.length, before, "禁用按钮强制点击也不发详情请求");
  await pickRichMerge(scene);
  const absorbSel = scene.doc.getElementById("reorg-merge-absorb-list").querySelectorAll('[data-merge-selected="absorb"]'); eq(absorbSel.length, 1, "并入对象列表展示已选一个对象"); includes(absorbSel[0].textContent, "研发交接清单", "并入对象按名称显示"); includes(absorbSel[0].textContent, "v7", "并入对象显示详情绑定版本");
  const plan = mergePlan(scene); eq(plan.schema_version, 1, "生成 schema_version=1 的现有 plan"); eq(plan.action_type, "apply_reorganization", "生成现有 apply 风格计划"); eq((plan.account_scope_id, plan.group_scope_id), (1, 11), "计划绑定当前账号与群"); eq(plan.operations.length, 1, "首批只生成单组操作");
  const op = plan.operations[0]; eq(op.type, "merge", "单操作为 merge"); eq(op.op_id, "merge-1", "稳定 op_id");
  deepEq(op.retain, { object_id: 101, expected_version: 4 }, "保留对象绑定详情对象编号与准确版本 v4"); deepEq(op.absorb, [{ object_id: 102, expected_version: 7 }], "并入对象绑定详情对象编号与准确版本 v7");
  const fmap = Object.fromEntries(op.field_resolutions.map(r => [r.field, r]));
  deepEq(fmap.canonical_name, { field: "canonical_name", strategy: "retain" }, "默认业务字段冲突显式选择保留对象值"); deepEq(fmap.summary, { field: "summary", strategy: "retain" }, "摘要差异可普通选择"); deepEq(fmap.detail, { field: "detail", strategy: "retain" }, "详情文本差异可普通选择");
  eq(Object.keys(fmap).length, 3, "相同字段 entity_type/domain 不生成多余字段解决项");
  const fieldText = scene.doc.getElementById("reorg-merge-fields").textContent;
  for (const marker of ["名称", "摘要", "详情", "研发交接记录", "研发交接清单", "旧摘要", "新摘要", "旧详情", "补充详情"]) includes(fieldText, marker, "字段差异展示 " + marker);
  const sourceText = scene.doc.getElementById("reorg-merge-sources").textContent;
  for (const marker of ["证据来源", "保留来源原文", "并入来源原文", "独有来源原文"]) includes(sourceText, marker, "来源去向以中文展示 " + marker); for (const banned of ["m1", "m2", "msg_uid", "source_role", "evidence", "origin"]) excludes(sourceText, banned, "普通来源去向不显示内部消息编号/代码：" + banned);
  const aliasText = scene.doc.getElementById("reorg-merge-aliases").textContent; includes(aliasText, "上线交接", "别名去向展示独有别名"); includes(aliasText, "发版交接", "别名去向展示冲突别名");
  const linkText = scene.doc.getElementById("reorg-merge-links").textContent; for (const marker of ["相关", "提及", "发布流程"]) includes(linkText, marker, "关系去向以中文展示 " + marker); for (const banned of ["related_to", "mentions", "#31", "#32", "#33", "#34", "link_id"]) excludes(linkText, banned, "普通关系去向不显示内部代码/编号：" + banned);
  includes(scene.doc.getElementById("reorg-merge-children").textContent, "没有", "子项去向区解释无子项");
  // 由界面选择生成的默认去向也显式绑定到现有 plan；没有冲突的来源不写无效 resolution。
  deepEq(op.source_resolutions, [{ msg_uid: "m1", source_role: "evidence", strategy: "keep_target" }], "同键不同元数据来源提供保留对象/并入/去重选择并默认保守保留目标");
  const amap = Object.fromEntries(op.alias_resolutions.map(r => [r.alias_id, r])); deepEq(amap[21], { alias_id: 21, action: "move" }, "无冲突别名自动迁移目标"); deepEq(amap[22], { alias_id: 22, action: "dedupe" }, "冲突别名默认按同别名去重选择");
  const lmap = Object.fromEntries(op.link_resolutions.map(r => [r.link_id, r])); deepEq(lmap[32], { link_id: 32, action: "dedupe" }, "重定向后与保留下已有关系重复默认去重"); deepEq(lmap[33], { link_id: 33, action: "drop" }, "保留与并入之间的自环关系默认丢弃"); deepEq(lmap[34], { link_id: 34, action: "redirect" }, "无冲突关系自动重定向到保留对象");
});

scenario("merge_choices_update_plan_and_full_preview_save_submit_flow", async () => {
  const items = [listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7)];
  const scene = await bootForms({ objects: objectsPage(items) }); await pickRichMerge(scene);
  setSelect(q(scene.doc, '[data-merge-field-choice="canonical_name"]'), "choose:102");
  setSelect(q(scene.doc, '[data-merge-field-choice="summary"]'), "append");
  setSelect(q(scene.doc, '[data-merge-field-choice="detail"]'), "choose:102");
  let op = mergePlan(scene).operations[0];
  let fmap = Object.fromEntries(op.field_resolutions.map(r => [r.field, r]));
  deepEq(fmap.canonical_name, { field: "canonical_name", strategy: "choose", source_ref: { object_id: 102 } }, "普通选择采用并入对象名称"); deepEq(fmap.summary, { field: "summary", strategy: "append" }, "文本摘要可选拼接；拼接顺序由服务端保留对象在前");
  deepEq(fmap.detail, { field: "detail", strategy: "choose", source_ref: { object_id: 102 } }, "详情选择采用并入对象值");
  setSelect(q(scene.doc, '[data-merge-source-choice="0"]'), "keep_source");
  setSelect(q(scene.doc, '[data-merge-alias-choice="22"]'), "drop");
  setSelect(q(scene.doc, '[data-merge-link-choice="32"]'), "drop");
  setSelect(q(scene.doc, '[data-merge-link-choice="34"]'), "keep");
  op = mergePlan(scene).operations[0];
  deepEq(op.source_resolutions, [{ msg_uid: "m1", source_role: "evidence", strategy: "keep_source" }], "来源冲突普通选择可改为采用并入对象元数据");
  deepEq(op.alias_resolutions.map(r => r.action), ["move", "drop"], "冲突别名普通选择可改为丢弃");
  const links = Object.fromEntries(op.link_resolutions.map(r => [r.link_id, r.action])); eq(links[32], "drop", "关系选择改为丢弃"); eq(links[34], "keep", "关系选择可保留（提示归档来源）"); eq(links[33], "drop", "其余关系去向保持");
  const statusText = scene.doc.getElementById("reorg-status").textContent; includes(statusText, "重新预览", "选择变化使旧预览失效并提示重新预览");
  click(scene.doc.getElementById("reorg-preview"));
  const previewReq = pendingOne(scene, "/api/reorg/preview"); deepEq(previewReq.body.plan, mergePlan(scene), "普通合并预览提交界面生成且绑定版本的现有 plan"); eq(previewReq.body.account, 1, "预览带当前账号"); eq(previewReq.body.room, 11, "预览带当前群");
  previewReq.resolve({ ok: true, ready: true, plan_digest: "pd", conflicts: [], warnings: [], summary: { fields_resolved: 3, sources_conflict_unresolved: 0 } }); await flush(3);
  includes(scene.doc.getElementById("reorg-status").textContent, "尚未保存为该草稿修订", "预览通过但尚非已保存草稿修订，提示先保存"); eq(scene.doc.getElementById("reorg-submit").disabled, true, "尚未保存为草稿修订不得直接送审");
  click(scene.doc.getElementById("reorg-save"));
  const saveReq = pendingOne(scene, "/api/reorg/save"); deepEq(saveReq.body.plan, mergePlan(scene), "保存草稿发送同一普通合并 plan");
  saveReq.resolve({ created: true, draft_id: 71, changeset_id: 71, revision: 1, status: "draft", preview: { ok: true, ready: true, conflicts: [], summary: {} }, plan_digest: "pd" }); await flush(3);
  const listRefresh = pendingOne(scene, "/api/reorg/list"); listRefresh.resolve({ items: [{ id: 71, status: "draft", revision: 1, title: "合并草稿" }], schema_ready: true }); await flush();
  eq(scene.doc.getElementById("reorg-draft-id").value, "71", "保存成功绑定草稿编号"); eq(scene.doc.getElementById("reorg-submit").disabled, false, "保存修订且服务端预览通过后可送审");
  click(scene.doc.getElementById("reorg-submit")); const submitReq = pendingOne(scene, "/api/reorg/submit_draft"); deepEq(submitReq.body, { account: 1, room: 11, draft_id: 71, expected_revision: 1 }, "普通合并最终通过原有送审提交已保存草稿修订");
  submitReq.resolve({ created: true, proposal_id: 91, changeset_id: 91, review_status: "pending" }); await flush(3);
  const afterList = pendingCalls(scene, "/api/reorg/list"); for (const req of afterList) req.resolve({ items: [], schema_ready: true }); await flush();
  includes(scene.doc.getElementById("reorg-status").textContent, "91", "送审成功回执提案号"); eq(mergePlan(scene).operations[0].retain.expected_version, 4, "发送的送审草稿绑定原对象版本 4");
});

scenario("merge_incomplete_capability_blocked_and_incompatible_items_disabled_or_rejected", async () => {
  const sel = Object.assign({}, SELECTOR_F, { page_size_default: 10, page_size_max: 20 });
  const badIncomplete = listItemF(102, "entity", "截断对象", 2, { incomplete: true, incomplete_reasons: ["field_truncated:detail"], reorganizable: { merge: false, split: false } });
  const noCapability = listItemF(103, "entity", "无同类对象", 2, { reorganizable: { merge: false, split: true } });
  const items = [listItemF(101, "entity", "可保留对象", 4), badIncomplete, noCapability, listItemF(104, "work", "作品不能并入", 3), listItemF(105, "entity", "可并入对象", 7), listItemF(107, "entity", "详情变截断对象", 2)];
  const scene = await bootForms({ selector: sel, objects: objectsPage(items, { total: items.length }) });
  const card = id => q(scene.doc, '[data-merge-candidate="' + id + '"]');
  for (const action of ["retain", "absorb"]) { eq(q(card(102), '[data-merge-action="' + action + '"]').disabled, true, "截断对象 " + action + " 禁用"); eq(q(card(103), '[data-merge-action="' + action + '"]').disabled, true, "服务端标记不可合并时 " + action + " 禁用"); }
  includes(card(102).textContent, "截断", "截断卡片提示中文原因"); includes(card(103).textContent, "不可合并", "能力不足卡片提示原因"); includes(card(102).textContent, "信息不完整", "明确信息不完整不可操作");
  const callCount = scene.calls.length; click(q(card(102), '[data-merge-action="retain"]')); click(q(card(103), '[data-merge-action="retain"]')); await flush(2); eq(scene.calls.length, callCount, "禁用候选强制点击不得请求详情"); eq(scene.doc.getElementById("reorg-merge-retain").textContent.indexOf("尚未选择"), 0, "禁用候选不会被选为保留对象");
  await chooseCandidate(scene, 101, "retain"); const d101 = pendingOne(scene, "/api/reorg/object_detail"); eq(d101.body.object_id, 101, "选择完整可合并对象 101 核实详情"); d101.resolve(entityDetailF(101, "可保留对象", { object: Object.assign(entityDetailF(101, "可保留对象").object, { version: 4 }) })); await flush();
  includes(scene.doc.getElementById("reorg-merge-retain").textContent, "可保留对象", "完整保留对象选中");
  const workCard = card(104); eq(q(workCard, '[data-merge-action="absorb"]').disabled, true, "与保留对象类型不同的候选禁用并入"); includes(workCard.textContent, "类型", "类型不兼容提示可见");
  eq(q(card(101), '[data-merge-action="absorb"]').disabled, true, "同一对象不可作为自己的并入对象"); eq(q(card(102), '[data-merge-action="absorb"]').disabled, true, "不完整候选仍禁用并入");
  const beforeBad = scene.calls.length; click(q(card(104), '[data-merge-action="absorb"]')); await flush(2); eq(scene.calls.length, beforeBad, "类型不兼容禁用按钮强制点击也不核实详情");
  // 列表看似完整，但详情返回 incomplete：必须拒绝，提示中文原因，不能选入计划。
  await chooseCandidate(scene, 107, "absorb"); const badReq = pendingOne(scene, "/api/reorg/object_detail"); const bad = entityDetailF(107, "详情变截断对象"); bad.object.version = 2; bad.object.incomplete = true; bad.object.incomplete_reasons = ["field_truncated:detail", "restricted_sources_omitted"]; bad.object.blocked_operations = ["merge", "split"]; bad.object.reorganizable = { merge: false, split: false }; badReq.resolve(bad); await flush();
  let err = ordinaryErr(scene); eq(err.hidden, false, "详情揭示截断时普通合并内联报错提示"); for (const marker of ["截断", "不完整", "不可合并"]) includes(err.text, marker, "详情拒绝原因包含 " + marker);
  eq(scene.doc.getElementById("reorg-merge-absorb-list").querySelectorAll('[data-merge-selected="absorb"]').length, 0, "被拒绝的不完整详情不得进入并入列表"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "未完成选择不得生成带不完整对象的计划");
  // 合法并入对象仍可正常选择；详情版本覆盖陈旧列表版本（7→8）并准确进入 plan。
  await chooseCandidate(scene, 105, "absorb"); const okReq = pendingOne(scene, "/api/reorg/object_detail"); const good = entityDetailF(105, "可并入对象"); good.object.version = 8; okReq.resolve(good); await flush();
  err = ordinaryErr(scene); eq(err.hidden, true, "成功选择后清掉旧内联错误"); const op = mergePlan(scene).operations[0]; deepEq(op.absorb, [{ object_id: 105, expected_version: 8 }], "计划绑定 object_detail 返回的准确当前版本 8，而非陈旧列表版本 7");
});

scenario("merge_incompatible_chapter_parent_is_rejected_without_adding_or_overwriting_plan", async () => {
  const sel = Object.assign({}, SELECTOR_F, { page_size_default: 10, selectable_types: ["chapter"], type_labels: { chapter: "知识章节" } });
  const items = [listItemF(201, "chapter", "第一章", 3), listItemF(202, "chapter", "别作品章", 5)];
  const scene = await bootForms({ selector: sel, objects: objectsPage(items, { total: 2 }) });
  function chapterDetail(id, title, workId, ver) { const d = entityDetailF(id, title); d.object.object_type = "chapter"; d.object.type_label = "章节"; d.object.version = ver; d.object.fields = { work_object_id: workId, order_no: 1, title, content: "同一正文", chapter_summary: "同一摘要", char_count: 4 }; d.object.field_items = [fieldItem("work_object_id", "所属作品", workId, "ref", true), fieldItem("order_no", "章序", 1, "number"), fieldItem("title", "标题", title), fieldItem("content", "正文", "同一正文"), fieldItem("chapter_summary", "章节摘要", "同一摘要"), fieldItem("char_count", "字数", 4, "integer"), fieldItem("template_id", "模板编号", 0, "integer", true)]; return d; }
  await chooseCandidate(scene, 201, "retain"); pendingOne(scene, "/api/reorg/object_detail").resolve(chapterDetail(201, "第一章", 301, 3)); await flush();
  await chooseCandidate(scene, 202, "absorb"); pendingOne(scene, "/api/reorg/object_detail").resolve(chapterDetail(202, "别作品章", 302, 5)); await flush();
  const err = ordinaryErr(scene); eq(err.hidden, false, "属于不同父作品的章节合并不兼容应提示"); for (const marker of ["不同", "作品", "不能"]) includes(err.text, marker, "不兼容原因说明 " + marker);
  eq(scene.doc.getElementById("reorg-merge-absorb-list").querySelectorAll('[data-merge-selected="absorb"]').length, 0, "不兼容章节不得加入并入列表"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "不兼容对象不得生成普通合并 plan");
});

scenario("merge_scope_switch_isolates_late_object_lists_queries_and_details", async () => {
  const scene = createFormsReorg(); pendingOne(scene, "/api/reorg/options").resolve({ groups: GROUPS_F, selector: SELECTOR_F }); await flush(3);
  const callsToRoom = room => scene.calls.filter(c => c.settled === false && (c.path.endsWith("/api/reorg/objects") || c.path.endsWith("/api/reorg/list")) && c.body && c.body.room === room);
  const aList = pendingOne(scene, "/api/reorg/list"); const aObj = pendingOne(scene, "/api/reorg/objects"); deepEq({ room: aObj.body.room, page: aObj.body.page, page_size: aObj.body.page_size }, { room: 11, page: 1, page_size: 2 }, "甲群初始查询绑定默认页大小");
  setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(3);
  const allObj = () => scene.calls.filter(c => c.path.endsWith("/api/reorg/objects")); const allList = () => scene.calls.filter(c => c.path.endsWith("/api/reorg/list"));
  const bObj = allObj().find(c => c.body.room === 22 && !c.settled); const bList = allList().find(c => c.body.room === 22 && !c.settled); assert(bObj && bList, "切换乙群应重新发本范围 list 与 objects 请求");
  aObj.resolve(objectsPage([listItemF(101, "entity", "甲群旧范围候选", 4)])); aList.resolve({ items: [], schema_ready: true }); await flush(2);
  excludes(scene.doc.getElementById("reorg-object-list").textContent, "甲群旧范围候选", "切群后旧范围甲群列表迟到的成功响应必须忽略");
  bObj.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [listItemF(301, "entity", "乙群当前候选", 6)], total: 1, page: 1, page_size: 2, pages: 1, more: false, next_page: null, selectable_types: ["entity"], limits: { max_page_size: 5, max_query_chars: 40 } }); bList.resolve({ items: [], schema_ready: true }); await flush(2);
  let text = scene.doc.getElementById("reorg-object-list").textContent; includes(text, "乙群当前候选", "乙群对象显示"); excludes(text, "甲群旧范围候选", "甲群迟到对象不得污染乙群");
  // 同一范围查询请求代次：旧查询迟到不能覆盖新查询结果。
  setInput(scene.doc.getElementById("reorg-object-query"), "旧词"); click(scene.doc.getElementById("reorg-object-search")); const qOld = pendingOne(scene, "/api/reorg/objects"); eq(qOld.body.room, 22, "旧查询仍属乙群");
  setInput(scene.doc.getElementById("reorg-object-query"), "新词"); click(scene.doc.getElementById("reorg-object-search")); const qNew = pendingLast(scene, "/api/reorg/objects"); eq(qNew.body.query, "新词", "新查询携带新词");
  qNew.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [listItemF(302, "entity", "乙群新词候选", 3)], total: 1, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush(); includes(scene.doc.getElementById("reorg-object-list").textContent, "乙群新词候选", "新查询结果显示");
  qOld.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [listItemF(303, "entity", "乙群旧词迟到候选", 1)], total: 1, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush(); text = scene.doc.getElementById("reorg-object-list").textContent; includes(text, "乙群新词候选", "旧查询迟到不得覆盖新查询"); excludes(text, "乙群旧词迟到候选", "旧查询迟到结果不得显示");
  // 乙群对象的详情请求在途时切回甲群：迟到详情不得写进甲群普通编辑器/计划。
  await chooseCandidate(scene, 302, "retain"); const bDetail = pendingOne(scene, "/api/reorg/object_detail"); eq(bDetail.body.room, 22, "乙群对象详情请求带乙群范围");
  setSelect(scene.doc.getElementById("reorg-scope"), "0"); await flush(3);
  const aObj2 = allObj().find(c => c.body.room === 11 && !c.settled); assert(aObj2, "切回甲群重新请求 objects"); aObj2.resolve(objectsPage([listItemF(101, "entity", "甲群当前候选", 9)])); await flush(); includes(scene.doc.getElementById("reorg-object-list").textContent, "甲群当前候选", "切回甲群显示甲群候选");
  bDetail.resolve(entityDetailF(302, "乙群迟到详情", { account_scope_id: 2, group_scope_id: 22, object: Object.assign(entityDetailF(302, "乙群迟到详情").object, { version: 3 }) })); await flush();
  eq(scene.doc.getElementById("reorg-merge-retain").textContent.trim(), "尚未选择保留对象。", "迟到详情不得把乙群对象设为甲群保留对象"); excludes(scene.doc.getElementById("reorg-merge-retain").textContent, "乙群迟到详情", "不泄露旧群对象"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "迟到详情不得生成甲群计划");
  excludes(scene.doc.getElementById("reorg-object-list").textContent, "乙群", "甲群候选仍只显示甲群对象"); eq(ordinaryErr(scene).hidden, true, "被代次淘汰的旧详情不得写错误提示");
});

scenario("merge_inflight_choice_edit_preserves_choices_and_late_preview_does_not_overwrite", async () => {
  const items = [listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7), listItemF(103, "entity", "发布流程", 2)];
  const sel = Object.assign({}, SELECTOR_F, { page_size_default: 10 });
  const scene = await bootForms({ selector: sel, objects: objectsPage(items, { total: 3 }) }); await pickRichMerge(scene);
  setSelect(q(scene.doc, '[data-merge-field-choice="canonical_name"]'), "choose:102");
  setSelect(q(scene.doc, '[data-merge-field-choice="summary"]'), "append");
  setSelect(q(scene.doc, '[data-merge-alias-choice="22"]'), "drop");
  // 添加第二个并入对象的详情在途时，继续修改已有字段/别名选择；响应到达后选择不丢且新对象可用。
  await chooseCandidate(scene, 103, "absorb"); const late = pendingOne(scene, "/api/reorg/object_detail"); eq(late.body.object_id, 103, "请求第二个并入对象详情");
  setSelect(q(scene.doc, '[data-merge-field-choice="canonical_name"]'), "append");
  setSelect(q(scene.doc, '[data-merge-alias-choice="22"]'), "dedupe");
  setSelect(q(scene.doc, '[data-merge-field-choice="detail"]'), "choose:102");
  let op = mergePlan(scene).operations[0]; eq(op.absorb.length, 1, "详情在途时仍只保留原有并入对象 102");
  const d103 = entityDetailF(103, "发布流程"); d103.object.version = 2; late.resolve(d103); await flush();
  const chosen = scene.doc.getElementById("reorg-merge-absorb-list").querySelectorAll('[data-merge-selected="absorb"]').map(x => x.getAttribute("data-object-id")); deepEq(chosen, ["102", "103"], "迟到的详情按其请求代次合并为新并入对象，不清空旧选择");
  op = mergePlan(scene).operations[0]; deepEq(op.absorb, [{ object_id: 102, expected_version: 7 }, { object_id: 103, expected_version: 2 }], "每个并入对象各自绑定详情版本");
  let fmap = Object.fromEntries(op.field_resolutions.map(r => [r.field, r])); eq(fmap.canonical_name.strategy, "append", "详情在途把字段改为拼接的选择保留"); eq(fmap.detail.strategy, "choose", "已选采用并入对象值的字段选择保留"); eq(fmap.detail.source_ref.object_id, 102, "来源绑定保持用户选择的对象");
  eq(Object.fromEntries(op.alias_resolutions.map(r => [r.alias_id, r.action]))[22], "dedupe", "详情在途对旧别名冲突的选择保留，不被重算为默认");
  // 预览在途修改普通选择：旧预览响应必须失效，不能写入旧 plan 的预览结果。
  click(scene.doc.getElementById("reorg-preview")); const oldPreview = pendingOne(scene, "/api/reorg/preview"); deepEq(oldPreview.body.plan, mergePlan(scene), "预览请求绑定当时的普通 plan");
  setSelect(q(scene.doc, '[data-merge-field-choice="canonical_name"]'), "choose:103");
  let editedPlan = mergePlan(scene); fmap = Object.fromEntries(editedPlan.operations[0].field_resolutions.map(r => [r.field, r])); deepEq(fmap.canonical_name.source_ref, { object_id: 103 }, "编辑后 plan 改选并入对象 103");
  oldPreview.resolve({ ok: true, ready: true, plan_digest: "old", conflicts: [], warnings: [], summary: {} }); await flush();
  eq(scene.doc.getElementById("reorg-preview-out").hidden, true, "在途修改后旧预览成功结果不得显示"); excludes(scene.doc.getElementById("reorg-status").textContent, "可以保存草稿或送审", "旧预览不得授权旧内容送审");
  click(scene.doc.getElementById("reorg-preview")); const badPreview = pendingOne(scene, "/api/reorg/preview"); setSelect(q(scene.doc, '[data-merge-field-choice="summary"]'), "retain"); badPreview.reject(httpError(409, { error: "旧稿预览冲突-不应显示", code: "conflict" })); await flush(3);
  eq(scene.doc.getElementById("reorg-error").hidden, true, "普通编辑代次已变，旧预览迟到失败不得写入全局错误"); excludes(scene.doc.getElementById("reorg-error").textContent, "旧稿预览冲突-不应显示", "旧错误文本不得显示"); eq(scene.doc.getElementById("reorg-preview-out").hidden, true, "旧预览失败后输出仍作废");
  eq(mergePlan(scene).operations[0].field_resolutions.filter(r => r.field === "summary")[0].strategy, "retain", "在途编辑后的最新 plan 保留");
});

scenario("merge_external_advanced_plan_is_preserved_until_explicit_confirmed_reset", async () => {
  const scene = await bootForms({ objects: objectsPage([listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7)], { total: 2 }) });
  const advanced = JSON.stringify({ schema_version: 1, action_type: "apply_reorganization", account_scope_id: 1, group_scope_id: 11, title: "高级复合计划", rationale: "保留高级输入", operations: [{ op_id: "m1", type: "merge", retain: { object_id: 888, expected_version: 1 }, absorb: [{ object_id: 889, expected_version: 2 }] }, { op_id: "s1", type: "split", source: { object_id: 890, expected_version: 1 }, parts: [] }] }, null, 2);
  // 详情在途时用户手改高级 JSON：迟到响应绝不能把复合计划/新输入覆盖。
  await chooseCandidate(scene, 101, "retain"); const detailReq = pendingOne(scene, "/api/reorg/object_detail");
  setInput(scene.doc.getElementById("reorg-plan"), advanced);
  let guard = scene.doc.getElementById("reorg-ordinary-guard"); eq(guard.hidden, false, "高级区含独立/复合计划时显示明确保留提示"); for (const marker of ["高级", "保留", "不会覆盖"]) includes(guard.textContent, marker, "保留提示应说明 " + marker);
  eq(scene.doc.getElementById("reorg-plan").value, advanced, "高级输入保持原样"); eq(scene.doc.getElementById("reorg-merge-retain").textContent.trim(), "尚未选择保留对象。", "高级输入出现后普通选择不得由迟到详情写回");
  detailReq.resolve(entityDetailF(101, "研发交接记录")); await flush(); eq(scene.doc.getElementById("reorg-plan").value, advanced, "在途详情迟到不得覆盖用户随后输入的高级复合计划"); eq(scene.doc.getElementById("reorg-merge-retain").textContent.trim(), "尚未选择保留对象。", "迟到详情不得改动普通选择状态");
  let callN = scene.calls.length; await chooseCandidate(scene, 102, "absorb"); await flush(2); eq(scene.calls.length, callN, "外部高级计划受保护时普通操作禁用，不发起详情/覆盖请求");
  scene.answer.value = false; click(scene.doc.getElementById("reorg-ordinary-reset")); await flush(2); eq(scene.confirms.length, 1, "重置前必须明确确认替换高级内容"); eq(scene.doc.getElementById("reorg-plan").value, advanced, "未确认时高级复合计划保持"); eq(scene.doc.getElementById("reorg-ordinary-guard").hidden, false, "未确认后保留保护提示");
  scene.answer.value = true; click(scene.doc.getElementById("reorg-ordinary-reset")); await flush(2); eq(scene.confirms.length, 2, "确认后才替换"); eq(scene.doc.getElementById("reorg-plan").value, "", "确认重置清空旧高级计划并恢复普通合并"); eq(scene.doc.getElementById("reorg-ordinary-guard").hidden, true, "普通模式隐藏高级保留提示"); eq(scene.doc.getElementById("reorg-preview-out").hidden, true, "替换计划同时作废旧预览");
  await chooseCandidate(scene, 101, "retain"); const freshReq = pendingOne(scene, "/api/reorg/object_detail"); eq(freshReq.body.object_id, 101, "明确重置后普通选择重新可用"); freshReq.resolve(entityDetailF(101, "研发交接记录")); await flush(); includes(scene.doc.getElementById("reorg-merge-retain").textContent, "研发交接记录", "重新选择正常生效");
});

scenario("merge_loaded_old_complex_draft_is_not_silently_overwritten", async () => {
  const oldPlan = { schema_version: 1, account_scope_id: 1, group_scope_id: 11, title: "旧复合草稿", rationale: "旧稿保留", operations: [{ op_id: "m1", type: "merge", retain: { object_id: 701, expected_version: 2 }, absorb: [{ object_id: 702, expected_version: 1 }] }, { op_id: "s1", type: "split", source: { object_id: 703, expected_version: 1 }, parts: [] }] };
  const scene = await bootForms({ objects: objectsPage([listItemF(101, "entity", "研发交接记录", 4)], { total: 1 }), listItems: [{ id: 51, status: "draft", revision: 2, title: "旧复合草稿" }] });
  click(scene.doc.querySelector('[data-load="51"]')); const getReq = pendingOne(scene, "/api/reorg/get"); eq(getReq.body.changeset_id, 51, "载入旧草稿绑定变更集 51"); getReq.resolve({ id: 51, changeset_id: 51, status: "draft", revision: 2, plan: oldPlan, preview: { ready: false, conflicts: [] } }); await flush(3);
  eq(scene.doc.getElementById("reorg-plan").value, JSON.stringify(oldPlan, null, 2), "旧高级草稿计划原样载入，不被普通表单覆盖");
  const guard = scene.doc.getElementById("reorg-ordinary-guard"); eq(guard.hidden, false, "旧稿载入后显示保护提示，不静默改写"); includes(guard.textContent, "高级", "说明高级/旧稿已保留"); includes(guard.textContent, "不会覆盖", "明确不会覆盖");
  eq(scene.doc.getElementById("reorg-merge-retain").textContent.trim(), "尚未选择保留对象。", "旧稿不自动映射/重置普通选择");
  scene.answer.value = false; click(scene.doc.getElementById("reorg-ordinary-reset")); await flush(2); eq(scene.doc.getElementById("reorg-plan").value, JSON.stringify(oldPlan, null, 2), "用户不确认时旧复合草稿保留");
  click(q(scene.doc, '[data-merge-candidate="101"]') && q(q(scene.doc, '[data-merge-candidate="101"]'), '[data-merge-action="retain"]')); await flush(2); eq(scene.doc.getElementById("reorg-plan").value, JSON.stringify(oldPlan, null, 2), "旧稿保护期间点击普通选择不会修改旧 plan");
  const sguard = scene.doc.getElementById("reorg-split-guard"); eq(sguard.hidden, false, "旧复合草稿载入后普通拆分同样显示保护提示"); for (const marker of ["保留", "不会覆盖"]) includes(sguard.textContent, marker, "拆分旧稿保护说明 " + marker);
  setInput(scene.doc.getElementById("reorg-split-query"), "旧稿期间"); click(scene.doc.getElementById("reorg-split-search")); const sr = pendingOne(scene, "/api/reorg/objects"); sr.resolve(objectsPage([listItemF(301, "entity", "旧稿期间的来源", 5)], { query: "旧稿期间" })); await flush(3);
  const spick = q(q(scene.doc, '[data-split-candidate="301"]'), "[data-split-pick]"); eq(spick.disabled, true, "旧稿/复合计划保护期间拆分来源禁用"); includes(q(scene.doc, '[data-split-candidate="301"]').textContent, "不会覆盖", "拆分候选说明旧稿不会覆盖"); const callCount = scene.calls.length; click(spick); await flush(2); eq(scene.calls.length, callCount, "保护期间强制点击拆分不得请求详情"); eq(scene.doc.getElementById("reorg-plan").value, JSON.stringify(oldPlan, null, 2), "拆分控件不得静默替换旧复合稿");
});

scenario("merge_without_server_selector_capability_disables_without_hardcoded_requests", async () => {
  const scene = createFormsReorg(); pendingOne(scene, "/api/reorg/options").resolve({ groups: GROUPS_F, selector: null }); await flush(3);
  pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); await flush(3);
  eq(scene.calls.filter(c => c.path.endsWith("/api/reorg/objects")).length, 0, "服务端未返回 selector 能力时不得硬编码猜测 objects 请求");
  eq(scene.calls.filter(c => c.path.endsWith("/api/reorg/object_detail")).length, 0, "也不得发 object_detail 请求");
  eq(scene.doc.getElementById("reorg-object-search").disabled, true, "无服务端能力时查找按钮禁用"); eq(scene.doc.getElementById("reorg-object-query").disabled, true, "查询输入禁用"); eq(scene.doc.getElementById("reorg-object-type").disabled, true, "类型选择禁用");
  includes(scene.doc.getElementById("reorg-object-list-status").textContent + scene.doc.getElementById("reorg-ordinary-guard").textContent, "服务端", "提示缺少服务端对象选择能力，不使用硬编码伪造");
});

// ── 普通拆分（单组同类标量对象）辅助 ──
function splitErr(scene) { const e = scene.doc.getElementById("reorg-split-error"); return { hidden: e.hidden, text: e.textContent }; }
function splitPartEl(scene, index) { return q(scene.doc.getElementById("reorg-split-parts"), '[data-split-part-index="' + index + '"]'); }
async function searchSplit(scene, query, items, extra) {
  if (query !== null) setInput(scene.doc.getElementById("reorg-split-query"), query);
  click(scene.doc.getElementById("reorg-split-search")); const req = pendingOne(scene, "/api/reorg/objects"); eq(req.body.room, 11, "拆分查找带当前群"); if (query) eq(req.body.query, query, "拆分按名称查询");
  req.resolve(Object.assign(objectsPage(items, { query: query || null, page: 1, page_size: 2 }), extra || {})); await flush(3);
}
async function pickSplitSource(scene, id, detail) {
  const card = q(scene.doc, '[data-split-candidate="' + id + '"]'); click(q(card, "[data-split-pick]"));
  const req = pendingOne(scene, "/api/reorg/object_detail"); eq(req.body.object_id, id, "选择拆分来源前核实对象详情"); req.resolve(detail); await flush(3);
}
function splitEntitySourceF() {
  const d = entityDetailF(301, "发布交接", {}); const o = d.object; o.version = 5;
  o.fields = { canonical_name: "发布交接", entity_type: "procedure", domain: "研发", summary: "混合摘要", detail: "混合详情" };
  o.field_items = [fieldItem("canonical_name", "名称", "发布交接"), fieldItem("entity_type", "实体类型", "procedure"), fieldItem("domain", "领域", "研发"), fieldItem("summary", "摘要", "混合摘要"), fieldItem("detail", "详情", "混合详情")];
  o.sources = [ { msg_uid: "m_cn", source_role: "evidence", source_order: 0, ts_ms: 1000, sender_name: "甲", msg_type: "text", content: "发布前核对交接清单，确认排班", content_length: 14, content_truncated: false }, { msg_uid: "m_emoji", source_role: "origin", source_order: 1, ts_ms: 1001, sender_name: "乙", msg_type: "text", content: "甲乙😀丙丁", content_length: 5, content_truncated: false }, { msg_uid: "m_tail", source_role: "evidence", source_order: 2, ts_ms: 1002, sender_name: "甲", msg_type: "text", content: "A😀", content_length: 2, content_truncated: false } ];
  o.aliases = [ { alias_id: 71, alias: "发布交接总览", scope_id: 11, scope_type: "group", scope_label: "本群", match_mode: "exact", version: 1 } ];
  o.links = [ { link_id: 91, direction: "out", relation: "related_to", other_object_id: 402, other_object_type: "entity", other_type_label: "实体", other_title: "发布流程", other_version: 2, note: "", confidence: 1 } ];
  o.children = []; o.counts = { sources: 3, aliases: 1, links: 1, children: 0 }; o.reorganizable = { merge: true, split: true }; return d;
}
function checkSplitMsg(scene, partIndex, msgIndex, checked) { const cb = q(splitPartEl(scene, partIndex), '[data-split-msg-check][data-msg-index="' + msgIndex + '"]'); cb.checked = !!checked; cb.dispatchEvent({ type: "change", bubbles: true }); }
function setSplitMode(scene, partIndex, msgIndex, mode) { setSelect(q(splitPartEl(scene, partIndex), '[data-split-msg-mode][data-msg-index="' + msgIndex + '"]'), mode); }
function setSplitRange(scene, partIndex, msgIndex, what, value) { setInput(q(splitPartEl(scene, partIndex), '[data-split-range-' + what + '][data-msg-index="' + msgIndex + '"]'), value); }
async function buildEntitySplitPlan(scene) {
  await searchSplit(scene, "发布", [listItemF(301, "entity", "发布交接", 5), listItemF(302, "record", "记录不可普通拆", 2, { reorganizable: { merge: true, split: true } }), listItemF(303, "work", "作品可拆", 3), listItemF(304, "entity", "无来源对象", 1, { reorganizable: { merge: true, split: false } })]);
  await pickSplitSource(scene, 301, splitEntitySourceF());
  let p0 = splitPartEl(scene, 0);
  eq(q(p0, '[data-split-part-field="canonical_name"]').value, "发布交接", "拆出部分默认继承来源字段便于编辑");
  eq(scene.doc.getElementById("reorg-split-parts").querySelectorAll("[data-split-part-index]").length, 2, "选择来源后默认生成两个同类型部分编辑器");
  setInput(q(p0, '[data-split-part-field="canonical_name"]'), "交接清单（拆分）"); setInput(q(p0, '[data-split-part-field="summary"]'), "清单摘要");
  let p1 = splitPartEl(scene, 1); setInput(q(p1, '[data-split-part-field="canonical_name"]'), "交接排班（拆分）"); setInput(q(p1, '[data-split-part-field="summary"]'), "排班摘要");
  eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "部分尚未选原消息时不得生成不完整 plan");
  checkSplitMsg(scene, 0, 0, true); await flush();
  checkSplitMsg(scene, 0, 1, true); await flush(); setSplitMode(scene, 0, 1, "range"); await flush();
  p0 = splitPartEl(scene, 0); eq(q(p0, '[data-split-char-count="1"]').textContent.trim(), "5", "中文+非BMP消息按后端Python字符数显示 5（不是 JS UTF-16 长度 6）");
  setSplitRange(scene, 0, 1, "start", "2"); setSplitRange(scene, 0, 1, "end", "4");
  checkSplitMsg(scene, 1, 1, true); await flush();
  p1 = splitPartEl(scene, 1); eq(q(p1, '[data-split-char-count="2"]').textContent.trim(), "2", "末尾非BMP短消息按Python字符数显示 2（不是 JS 3）");
  checkSplitMsg(scene, 1, 2, true); await flush();
  return { source: splitEntitySourceF() };
}

scenario("split_discovery_reuses_dynamic_objects_and_marks_unsupported_or_incomplete_unavailable", async () => {
  const scene = await bootForms({ objects: objectsPage([]) });
  const typeOpts = Array.prototype.slice.call(scene.doc.getElementById("reorg-split-type").options).map(o => [o.value, o.textContent]);
  deepEq(typeOpts, [["", "全部可拆类型"], ["entity", "知识实体"], ["work", "知识作品"], ["chapter", "知识章节"], ["record", "通用记录"]], "拆分类型筛选复用服务端 selector 类型与标签");
  const items = [listItemF(301, "entity", "完整实体来源", 5), listItemF(302, "record", "记录不可普通拆", 2, { reorganizable: { merge: true, split: true } }), listItemF(303, "work", "作品可拆", 3), listItemF(304, "entity", "无可定位原文", 1, { reorganizable: { merge: true, split: false } }), listItemF(305, "entity", "截断来源", 2, { incomplete: true, incomplete_reasons: ["source_content_truncated"], reorganizable: { merge: false, split: false } })];
  const sel = Object.assign({}, SELECTOR_F, { page_size_default: 5 }); const scene2 = await bootForms({ selector: sel, objects: objectsPage([], { total: 0 }) });
  await searchSplit(scene2, "可", items, { total: items.length, page_size: 5 });
  const card = id => q(scene2.doc, '[data-split-candidate="' + id + '"]');
  eq(q(card(301), "[data-split-pick]").disabled, false, "完整可拆实体可按名称选为来源"); eq(q(card(303), "[data-split-pick]").disabled, false, "引擎支持的标量作品也可普通拆分");
  eq(q(card(302), "[data-split-pick]").disabled, true, "通用记录当前普通拆分不支持，明确禁用"); for (const marker of ["通用记录", "不支持"]) includes(card(302).textContent, marker, "记录不可用原因包含 " + marker);
  eq(q(card(304), "[data-split-pick]").disabled, true, "服务端 split=false 禁用"); includes(card(304).textContent, "不可拆分", "无原文能力提示");
  eq(q(card(305), "[data-split-pick]").disabled, true, "截断来源禁用"); for (const marker of ["截断", "不完整"]) includes(card(305).textContent, marker, "截断提示 " + marker);
  const before = scene2.calls.length; click(q(card(302), "[data-split-pick]")); click(q(card(304), "[data-split-pick]")); click(q(card(305), "[data-split-pick]")); await flush(2); eq(scene2.calls.length, before, "禁用或不支持的来源强制点击不得请求详情/生成选择");
  includes(scene2.doc.getElementById("reorg-split-title").textContent + scene2.doc.querySelector(".reorg-ordinary-split").textContent, "成员不推定身份", "页面明确说明成员身份不推断");
});

scenario("split_entity_parts_fields_python_ranges_generate_versioned_normalized_plan", async () => {
  const scene = await bootForms({ objects: objectsPage([]) });
  await buildEntitySplitPlan(scene);
  let err = splitErr(scene); eq(err.hidden, true, "两部分的字段与来源范围完整后无校验错误");
  let plan = mergePlan(scene); eq(plan.schema_version, 1, "生成 schema_version=1 的现有计划"); eq(plan.account_scope_id, 1, "拆分计划绑定账号"); eq(plan.group_scope_id, 11, "拆分计划绑定群"); eq(plan.operations.length, 1, "只生成单组普通拆分操作");
  let op = plan.operations[0]; eq(op.type, "split", "类型为 split"); eq(op.op_id, "split-1", "稳定单操作编号"); deepEq(op.source, { object_id: 301, expected_version: 5 }, "拆分源绑定详情对象编号及准确版本 v5"); eq(op.source_action, "archive", "普通拆分默认明确归档原对象"); eq(op.primary_part, "part-1", "归档时指定第一个部分为主部分"); eq(op.redirect_source, true, "归档时显式保留原对象重定向");
  eq(op.parts.length, 2, "生成两个新部分"); deepEq(op.parts.map(p => [p.temp_id, p.object_type]), [["part-1", "entity"], ["part-2", "entity"]], "部分均为与来源同类的稳定临时键");
  for (const banned of ["Python", "非BMP", "part-1", "part-2", "related_to", "canonical_name", "evidence", "$part", "move:", "redirect:"]) excludes(scene.doc.getElementById("reorg-split-editor").textContent, banned, "普通拆分界面不显示技术词/内部代码/临时键：" + banned);
  deepEq(op.parts[0].fields, { canonical_name: "交接清单（拆分）", entity_type: "procedure", domain: "研发", summary: "清单摘要", detail: "混合详情" }, "部分1字段由普通控件编辑并保留同类常规字段"); deepEq(op.parts[1].fields, { canonical_name: "交接排班（拆分）", entity_type: "procedure", domain: "研发", summary: "排班摘要", detail: "混合详情" }, "部分2独立编辑字段");
  deepEq(op.parts[0].source_refs, [{ msg_uid: "m_cn", source_role: "evidence", range: [0, 14], attach: true }, { msg_uid: "m_emoji", source_role: "origin", range: [2, 4], attach: true }], "部分1可同时选整条 m_cn 与按 Python 字符位置的片段 m_emoji[2:4]（含非BMP正确计 1）");
  deepEq(op.parts[1].source_refs, [{ msg_uid: "m_emoji", source_role: "origin", range: [0, 5], attach: true }, { msg_uid: "m_tail", source_role: "evidence", range: [0, 2], attach: true }], "部分2独立勾选同一消息并整条结尾非BMP范围按 Python len=2");
  deepEq(Object.fromEntries(op.alias_resolutions.map(r => [r.alias_id, r])), { 71: { alias_id: 71, action: "move", to: "$part-1" } }, "可见别名默认分配给主部分，普通用户无需编号");
  deepEq(Object.fromEntries(op.link_resolutions.map(r => [r.link_id, r])), { 91: { link_id: 91, action: "redirect", to: "$part-1" } }, "可见关系默认重定向到主部分");
  // 非 BMP 片段越界按后端 Python 字符数拒绝，而不是 JS UTF-16 长度。
  setSplitRange(scene, 0, 1, "end", "6"); await flush();
  err = splitErr(scene); eq(err.hidden, false, "结束位置 6 超过按字符计的正文长度 5 时应报错"); includes(err.text, "5", "错误说明消息总字数为5"); includes(err.text, "字符", "错误用普通中文说明按字符位置"); for (const banned of ["Python", "非BMP", "len", "后端"]) excludes(err.text, banned, "普通错误文案不暴露技术词：" + banned); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "无效片段不得保留旧有效计划，防止预览陈旧内容");
  setSplitRange(scene, 0, 1, "end", "4"); await flush(); err = splitErr(scene); eq(err.hidden, true, "改回合法片段后错误清除"); plan = mergePlan(scene); eq(plan.operations[0].parts[0].source_refs[1].range.join(","), "2,4", "合法片段恢复生成正确范围");
});

scenario("split_parts_aliases_links_add_remove_and_retain_source_residual_fields", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); await buildEntitySplitPlan(scene);
  let op = mergePlan(scene).operations[0];
  setSelect(scene.doc.getElementById("reorg-split-aliases").querySelector('[data-split-alias-choice="71"]'), "move:part-2");
  eq(mergePlan(scene).operations[0].alias_resolutions[0].to, "$part-2", "可见别名可普通选择分配给第二个部分");
  const linkSel = scene.doc.getElementById("reorg-split-links").querySelector('[data-split-link-choice="91"]');
  setSelect(linkSel, "drop"); op = mergePlan(scene).operations[0]; deepEq(op.link_resolutions, [{ link_id: 91, action: "drop" }], "可见关系可选择丢弃");
  setSelect(scene.doc.getElementById("reorg-split-links").querySelector('[data-split-link-choice="91"]'), "keep"); eq(mergePlan(scene).operations[0].link_resolutions[0].action, "keep", "可见关系可选择保留在归档来源（会有警告）");
  // 添加第三部分：新部分没有来源前不生成不完整计划；分配原消息后可进入计划。
  click(scene.doc.getElementById("reorg-split-add-part")); await flush();
  eq(scene.doc.getElementById("reorg-split-parts").querySelectorAll("[data-split-part-index]").length, 3, "添加部分生成第三个同类部分编辑器");
  let p2 = splitPartEl(scene, 2); eq(q(p2, '[data-split-part-field="canonical_name"]').value, "发布交接", "新增部分同样继承来源字段初始值"); eq(p2.getAttribute("data-temp-id"), "part-3", "新部分内部使用稳定唯一临时键 part-3"); excludes(p2.textContent, "part-3", "普通部分界面不显示临时键/内部编号");
  eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "新部分尚未勾选原消息时清除旧有效计划，不发送陈旧 plan"); includes(splitErr(scene).text, "原消息", "提示每个部分必须至少选原消息");
  setInput(q(p2, '[data-split-part-field="canonical_name"]'), "交接通知（拆分）"); setInput(q(p2, '[data-split-part-field="summary"]'), "通知摘要"); checkSplitMsg(scene, 2, 2, true); await flush();
  op = mergePlan(scene).operations[0]; eq(op.parts.length, 3, "三个部分全部有字段和原消息后生成计划"); eq(op.parts[2].temp_id, "part-3", "第三部分临时键稳定"); deepEq(op.parts[2].source_refs, [{ msg_uid: "m_tail", source_role: "evidence", range: [0, 2], attach: true }], "第三部分独立绑定所选原消息范围"); eq(op.alias_resolutions[0].to, "$part-2", "新增部分不清掉既有别名分配"); eq(op.link_resolutions[0].action, "keep", "新增部分不清掉既有关系去向");
  click(q(splitPartEl(scene, 2), "[data-split-remove-part]")); await flush();
  eq(scene.doc.getElementById("reorg-split-parts").querySelectorAll("[data-split-part-index]").length, 2, "移除第三部分后剩两个");
  eq(mergePlan(scene).operations[0].parts.length, 2, "移除部分同步收缩计划"); excludes(JSON.stringify(mergePlan(scene)), "part-3", "被移除部分不得残留在计划/去向引用");
  // 原对象改为保留：出现残余字段编辑区，计划不带 primary/重定向，并包含 source_fields。
  setSelect(scene.doc.getElementById("reorg-split-source-action"), "retain"); await flush();
  let opR = mergePlan(scene).operations[0]; eq(opR.source_action, "retain", "普通控件可选保留原对象"); eq(opR.redirect_source, false, "保留源对象时不得重定向"); eq(Object.prototype.hasOwnProperty.call(opR, "primary_part"), false, "保留源对象计划不指主部分重定向");
  eq(scene.doc.getElementById("reorg-split-source-fields-wrap").hidden, false, "保留来源时显示残余字段编辑区"); eq(scene.doc.getElementById("reorg-split-primary-part").disabled, true, "保留模式禁用主部分选择");
  const sum = q(scene.doc.getElementById("reorg-split-source-fields"), '[data-split-source-field="summary"]'); eq(sum.value, "混合摘要", "残余字段初始显示来源当前摘要"); setInput(sum, "保留的残余摘要"); await flush();
  opR = mergePlan(scene).operations[0]; eq(opR.source_fields.summary, "保留的残余摘要", "保留源对象残余字段由普通控件同步到 source_fields"); eq(opR.source_fields.canonical_name, "发布交接", "未改残余字段原值保留"); eq(Object.prototype.hasOwnProperty.call(opR.source_fields, "detail"), true, "可更新残余普通字段完整携带");
  includes(scene.doc.getElementById("reorg-status").textContent, "重新预览", "修改普通拆分选择后使旧预览失效并提示重新预览");
});

function splitWorkSourceF() {
  const d = entityDetailF(501, "交付作品", {}); const o = d.object; o.object_type = "work"; o.type_label = "作品"; o.version = 3;
  o.fields = { title: "交付作品", work_type: "novel", overview: "交付总览", worldview_summary: "世界设定" };
  o.field_items = [fieldItem("title", "标题", "交付作品"), fieldItem("work_type", "作品类型", "novel"), fieldItem("overview", "概述", "交付总览"), fieldItem("worldview_summary", "世界观摘要", "世界设定")];
  o.sources = [{ msg_uid: "mw", source_role: "origin", source_order: 0, ts_ms: 1000, sender_name: "甲", msg_type: "text", content: "作品原文", content_length: 4, content_truncated: false }];
  o.aliases = []; o.links = []; o.children = [ { object_id: 511, object_type: "chapter", type_label: "章节", version: 2, title: "第一章", order_no: 1, chapter_summary: "开篇", char_count: 12 }, { object_id: 512, object_type: "chapter", type_label: "章节", version: 4, title: "第二章", order_no: 2, chapter_summary: "发展", char_count: 15 } ];
  o.counts = { sources: 1, aliases: 0, links: 0, children: 2 }; o.reorganizable = { merge: true, split: true }; return d;
}
scenario("split_work_parts_allocate_visible_children_and_retain_or_archive_source", async () => {
  const scene = await bootForms({ objects: objectsPage([]) });
  await searchSplit(scene, "交付", [listItemF(501, "work", "交付作品", 3)]); await pickSplitSource(scene, 501, splitWorkSourceF());
  let p0 = splitPartEl(scene, 0), p1 = splitPartEl(scene, 1);
  eq(q(p0, '[data-split-part-field="title"]').value, "交付作品", "作品各部分继承来源标题可编辑");
  setInput(q(p0, '[data-split-part-field="title"]'), "交付作品·上"); setInput(q(p1, '[data-split-part-field="title"]'), "交付作品·下");
  checkSplitMsg(scene, 0, 0, true); await flush(); checkSplitMsg(scene, 1, 0, true); await flush();
  let op = mergePlan(scene).operations[0]; eq(op.parts.length, 2, "作品拆成两个同类新作品"); deepEq(op.parts.map(p => p.object_type), ["work", "work"], "新部分与来源同为 work");
  deepEq(op.child_resolutions, [{ child_object_id: 511, action: "move", to: "$part-1" }, { child_object_id: 512, action: "move", to: "$part-1" }], "归档作品时可见章节默认迁到主部分并绑定临时键");
  const childText = scene.doc.getElementById("reorg-split-children").textContent; includes(childText, "第一章", "子项显示章节名称"); includes(childText, "第二章", "显示全部可见章节"); includes(childText, "v2", "显示章节准确版本");
  setSelect(scene.doc.getElementById("reorg-split-children").querySelector('[data-split-child-choice="512"]'), "move:part-2");
  op = mergePlan(scene).operations[0]; deepEq(op.child_resolutions, [{ child_object_id: 511, action: "move", to: "$part-1" }, { child_object_id: 512, action: "move", to: "$part-2" }], "子项可普通分配给第二部分");
  setSelect(scene.doc.getElementById("reorg-split-source-action"), "retain"); await flush();
  op = mergePlan(scene).operations[0]; eq(op.source_action, "retain", "作品来源可保留"); deepEq(op.child_resolutions, [{ child_object_id: 511, action: "move", to: "$part-1" }, { child_object_id: 512, action: "move", to: "$part-2" }], "切到保留源时既有显式子项分配保留");
  const childSel = scene.doc.getElementById("reorg-split-children").querySelector('[data-split-child-choice="511"]');
  eq(Array.prototype.slice.call(childSel.options).some(o => o.value === "keep"), true, "保留源对象时子项可选留在原作品下"); setSelect(childSel, "keep"); await flush();
  op = mergePlan(scene).operations[0]; deepEq(op.child_resolutions, [{ child_object_id: 511, action: "keep" }, { child_object_id: 512, action: "move", to: "$part-2" }], "保留源时子项可保持原父作品（keep 不带 to）");
});

scenario("split_detail_unavailable_or_incomplete_is_rejected_with_report", async () => {
  const scene = await bootForms({ objects: objectsPage([]) });
  await searchSplit(scene, "变", [listItemF(306, "entity", "详情不可拆对象", 2, { reorganizable: { merge: true, split: true } })]);
  const card = q(scene.doc, '[data-split-candidate="306"]'); click(q(card, "[data-split-pick]")); const req = pendingOne(scene, "/api/reorg/object_detail");
  const bad = entityDetailF(306, "详情不可拆对象"); bad.object.version = 2; bad.object.incomplete = true; bad.object.incomplete_reasons = ["source_content_truncated", "restricted_sources_omitted"]; bad.object.blocked_operations = ["merge", "split"]; bad.object.reorganizable = { merge: false, split: false }; req.resolve(bad); await flush();
  const err = splitErr(scene); eq(err.hidden, false, "列表看似可拆但详情不完整/受限时内联报错"); for (const marker of ["不完整", "截断", "不可拆"]) includes(err.text, marker, "详情拒绝说明 " + marker);
  eq(scene.doc.getElementById("reorg-split-source").textContent.trim(), "尚未选择拆分来源。", "被拒绝来源不得设为拆分源"); eq(scene.doc.getElementById("reorg-split-editor").hidden, true, "无来源不展示部分编辑"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "无有效来源不得生成计划");
});

scenario("split_plan_preview_save_submit_reuses_chain_and_inflight_edit_invalidates", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); await buildEntitySplitPlan(scene);
  const plannedBefore = mergePlan(scene); eq(plannedBefore.operations[0].parts[0].fields.summary, "清单摘要", "初始普通拆分计划摘要来自部分1字段");
  click(scene.doc.getElementById("reorg-preview")); const oldPreview = pendingOne(scene, "/api/reorg/preview"); deepEq(oldPreview.body.plan, mergePlan(scene), "拆分预览提交当前普通控件生成的现有 plan"); eq(oldPreview.body.room, 11, "拆分预览带当前群");
  setInput(q(splitPartEl(scene, 0), '[data-split-part-field="summary"]'), "预览在途改为新摘要"); await flush();
  let edited = mergePlan(scene); eq(edited.operations[0].parts[0].fields.summary, "预览在途改为新摘要", "普通拆分在途编辑立即更新 split plan"); excludes(JSON.stringify(edited), "清单摘要", "旧字段值不得残留在新计划");
  oldPreview.resolve({ ok: true, ready: true, plan_digest: "split-old", conflicts: [], warnings: [], summary: {} }); await flush();
  eq(scene.doc.getElementById("reorg-preview-out").hidden, true, "拆分编辑后旧预览成功响应不得显示"); eq(scene.doc.getElementById("reorg-submit").disabled, true, "旧拆分预览禁止送审");
  click(scene.doc.getElementById("reorg-preview")); const preview = pendingOne(scene, "/api/reorg/preview"); deepEq(preview.body.plan, mergePlan(scene), "重新预览携带最新拆分 plan"); deepEq(preview.body.plan, edited, "请求绑定当前编辑代次计划");
  preview.resolve({ ok: true, ready: true, plan_digest: "split-new", conflicts: [], warnings: [], summary: { provenance_ranges: 4 } }); await flush(3);
  includes(scene.doc.getElementById("reorg-status").textContent, "尚未保存为该草稿修订", "有效拆分预览提示先保存草稿"); eq(scene.doc.getElementById("reorg-submit").disabled, true, "仅预览尚未保存不可送审");
  click(scene.doc.getElementById("reorg-save")); const save = pendingOne(scene, "/api/reorg/save"); deepEq(save.body.plan, edited, "拆分保存草稿复用现有 /save 并发送当前规范化 plan");
  save.resolve({ created: true, draft_id: 81, changeset_id: 81, revision: 1, status: "draft", preview: { ok: true, ready: true, conflicts: [], summary: {} }, plan_digest: "split-new" }); await flush(3);
  const listReq = pendingOne(scene, "/api/reorg/list"); listReq.resolve({ items: [{ id: 81, status: "draft", revision: 1, title: "拆分草稿" }], schema_ready: true }); await flush();
  eq(scene.doc.getElementById("reorg-draft-id").value, "81", "拆分草稿保存绑定编号"); eq(scene.doc.getElementById("reorg-submit").disabled, false, "保存后已保存修订可送审");
  click(scene.doc.getElementById("reorg-submit")); const submit = pendingOne(scene, "/api/reorg/submit_draft"); deepEq(submit.body, { account: 1, room: 11, draft_id: 81, expected_revision: 1 }, "普通拆分最终复用送审草稿请求");
  submit.resolve({ created: true, proposal_id: 191, changeset_id: 191, review_status: "pending" }); await flush(3); const lists = pendingCalls(scene, "/api/reorg/list"); for (const x of lists) x.resolve({ items: [], schema_ready: true }); await flush();
  includes(scene.doc.getElementById("reorg-status").textContent, "191", "拆分送审成功回执提案号"); eq(mergePlan(scene).operations[0].parts[0].fields.summary, "预览在途改为新摘要", "送审草稿保持用户编辑后的最新 plan");
});

scenario("split_cannot_overwrite_merge_plan_or_external_input_without_confirmation", async () => {
  const mergeItems = [listItemF(101, "entity", "研发交接记录", 4), listItemF(102, "entity", "研发交接清单", 7)];
  const scene = await bootForms({ objects: objectsPage(mergeItems, { total: 2 }) }); await pickRichMerge(scene);
  const mergePlanText = scene.doc.getElementById("reorg-plan").value; assert(mergePlanText.indexOf("merge-1") >= 0, "前置已生成普通合并计划");
  await searchSplit(scene, "发布", [listItemF(301, "entity", "发布交接", 5)]);
  let pick = q(q(scene.doc, '[data-split-candidate="301"]'), "[data-split-pick]"); eq(pick.disabled, true, "已有普通合并计划时拆分来源按钮禁用，不能静默替换"); const cardText = q(scene.doc, '[data-split-candidate="301"]').textContent; for (const marker of ["合并", "不会覆盖"]) includes(cardText, marker, "拆分候选禁用原因说明 " + marker);
  const callsBefore = scene.calls.length; click(pick); await flush(2); eq(scene.calls.length, callsBefore, "普通合并保护下强制点击拆分不请求详情"); eq(scene.doc.getElementById("reorg-plan").value, mergePlanText, "合并计划原样保留");
  scene.answer.value = false; click(scene.doc.getElementById("reorg-split-reset")); await flush(2); eq(scene.confirms.length, 1, "拆分重置需确认替换已有普通合并"); eq(scene.doc.getElementById("reorg-plan").value, mergePlanText, "未确认时保留合并计划");
  scene.answer.value = true; click(scene.doc.getElementById("reorg-split-reset")); await flush(3); eq(scene.confirms.length, 2, "确认后清空合并并切到普通拆分"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "确认重置清空合并计划"); eq(scene.doc.getElementById("reorg-split-guard").hidden, true, "重置后拆分不再被合并计划阻塞");
  pick = q(q(scene.doc, '[data-split-candidate="301"]'), "[data-split-pick]"); eq(pick.disabled, false, "确认重置后可按名称选择拆分来源"); click(pick); const detail = pendingOne(scene, "/api/reorg/object_detail"); eq(detail.body.object_id, 301, "重置后拆分详情请求使用当前范围"); detail.resolve(splitEntitySourceF()); await flush();
  eq(scene.doc.getElementById("reorg-split-editor").hidden, false, "拆分来源详情核实后显示普通拆分编辑器");
  // 手改高级计划后，普通拆分不能覆盖，必须在明确确认重置后恢复。
  const external = JSON.stringify({ schema_version: 1, action_type: "apply_reorganization", account_scope_id: 1, group_scope_id: 11, title: "外部复合", rationale: "保留", operations: [{ op_id: "m1", type: "merge", retain: { object_id: 800, expected_version: 1 }, absorb: [{ object_id: 801, expected_version: 1 }] }] }, null, 2);
  setInput(scene.doc.getElementById("reorg-plan"), external);
  let guard = scene.doc.getElementById("reorg-split-guard"); eq(guard.hidden, false, "普通拆分遇到外部高级内容时显示保留提示"); for (const marker of ["保留", "不会覆盖"]) includes(guard.textContent, marker, "拆分保留提示包含 " + marker); eq(scene.doc.getElementById("reorg-plan").value, external, "外部高级输入原样保留");
  const partBefore = q(splitPartEl(scene, 0), '[data-split-part-field="canonical_name"]'); eq(partBefore.disabled, true, "外部高级内容存在时拆分部分控件禁用");
  scene.answer.value = false; click(scene.doc.getElementById("reorg-split-reset")); await flush(2); eq(scene.doc.getElementById("reorg-plan").value, external, "缺少确认时不得覆盖外部计划");
  scene.answer.value = true; click(scene.doc.getElementById("reorg-split-reset")); await flush(3); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "明确确认后才清空外部高级计划"); eq(scene.doc.getElementById("reorg-split-guard").hidden, true, "拆分保护提示解除"); eq(scene.doc.getElementById("reorg-split-source").textContent.trim(), "尚未选择拆分来源。", "重置同时清空拆分选择");
});

scenario("split_scope_switch_isolates_late_split_queries_candidates_and_details", async () => {
  const scene = await bootForms({ objects: objectsPage([]) });
  setInput(scene.doc.getElementById("reorg-split-query"), "甲群旧词"); click(scene.doc.getElementById("reorg-split-search")); const oldReq = pendingOne(scene, "/api/reorg/objects"); eq(oldReq.body.room, 11, "甲群拆分查询");
  setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(3); const listB = pendingOne(scene, "/api/reorg/list"); listB.resolve({ items: [], schema_ready: true }); const autoB = pendingLast(scene, "/api/reorg/objects"); autoB.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [], total: 0, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush();
  eq(scene.calls.filter(c => c.path.endsWith("/api/reorg/objects") && c.body.room === 22).length, 1, "切群只沿用既有合并列表自动刷新，拆分查询须由用户点击才发请求"); eq(scene.doc.getElementById("reorg-split-list").textContent.trim(), "", "切群后拆分候选区清空，不自动发拆分搜索");
  setInput(scene.doc.getElementById("reorg-split-query"), "乙群新词"); click(scene.doc.getElementById("reorg-split-search")); const newReq = pendingLast(scene, "/api/reorg/objects"); eq(newReq.body.room, 22, "乙群拆分查询带新范围");
  newReq.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [listItemF(601, "entity", "乙群可拆来源", 3)], total: 1, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush();
  includes(scene.doc.getElementById("reorg-split-list").textContent, "乙群可拆来源", "乙群拆分候选显示"); oldReq.resolve({ ok: true, account_scope_id: 1, group_scope_id: 11, items: [listItemF(401, "entity", "甲群迟到候选", 2)], total: 1, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush();
  let text = scene.doc.getElementById("reorg-split-list").textContent; includes(text, "乙群可拆来源", "旧拆分查询迟到不覆盖新结果"); excludes(text, "甲群迟到候选", "甲群迟到候选不得出现在乙群");
  click(q(q(scene.doc, '[data-split-candidate="601"]'), "[data-split-pick]")); const detailB = pendingOne(scene, "/api/reorg/object_detail"); eq(detailB.body.room, 22, "乙群来源详情请求带乙群范围");
  setSelect(scene.doc.getElementById("reorg-scope"), "0"); await flush(3); const listA = pendingOne(scene, "/api/reorg/list"); listA.resolve({ items: [], schema_ready: true }); const autoA = pendingLast(scene, "/api/reorg/objects"); autoA.resolve({ ok: true, account_scope_id: 1, group_scope_id: 11, items: [], total: 0, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush();
  detailB.resolve(entityDetailF(601, "乙群迟到来源", { account_scope_id: 2, group_scope_id: 22, object: Object.assign(entityDetailF(601, "乙群迟到来源").object, { version: 3 }) })); await flush();
  eq(scene.doc.getElementById("reorg-split-source").textContent.trim(), "尚未选择拆分来源。", "切回甲群后乙群迟到详情不得设为拆分来源"); eq(scene.doc.getElementById("reorg-split-editor").hidden, true, "不显示旧群来源的部分编辑"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "迟到详情不得生成甲群拆分计划"); excludes(scene.doc.getElementById("reorg-split-source").textContent, "乙群迟到来源", "不泄露/回填旧群对象信息");
});

// ── 普通中文回执摘要辅助 ──
function receiptSummary(scene) { return scene.doc.getElementById("reorg-preview-summary"); }
function receiptRaw(scene) { return scene.doc.getElementById("reorg-preview-out"); }
function receiptRawDetails(scene) { return scene.doc.getElementById("reorg-raw-details"); }
function simplePlanText(title) { return JSON.stringify({ schema_version: 1, action_type: "apply_reorganization", account_scope_id: 1, group_scope_id: 11, title: title || "交接整理", rationale: "合成预览", operations: [] }, null, 2); }
function richPreviewReceiptF() { return { ok: true, schema_version: 1, action_type: "apply_reorganization", account_scope_id: 1, group_scope_id: 11, plan_digest: "digest-secret-do-not-summarize", state_digest: "state-secret", preview_digest: "preview-secret", ready: true,
  summary: { operations: 2, objects: 3, objects_created: 1, objects_updated: 1, objects_archived: 1, objects_restored: 0, fields_resolved: 2, field_conflicts_unresolved: 0, sources_moved: 1, sources_deduped: 1, sources_conflict_unresolved: 0, aliases: 2, links: 2, hierarchy: 1, redirects: 1, provenance_ranges: 0, blocking_conflicts: 0 },
  warnings: [ "别名 '交接旧称' 保留在归档来源 #101，不会参与有效对象匹配", "关系 #33 按显式决定保留，可能仍指向已归档来源" ], conflicts: [],
  impact: { objects: [ { object_id: null, temp_id: "part-1", object_type: "entity", operation: "create", before_status: null, after_status: "active", fields_changed: [] }, { object_id: 101, temp_id: null, object_type: "entity", operation: "update", before_status: "active", after_status: "active", fields_changed: ["canonical_name"] }, { object_id: 102, temp_id: null, object_type: "entity", operation: "archive", before_status: "active", after_status: "archived", fields_changed: [] } ],
    fields: [], sources: [ { action: "move", status: "resolved", msg_uid: "m_move", source_role: "evidence", from: { object_id: 102 }, to: { object_id: 101 } }, { action: "dedupe", status: "resolved", msg_uid: "m_dup", source_role: "origin", from: { object_id: 102 }, to: { object_id: 101 } }, { action: "conflict_resolved", status: "resolved", msg_uid: "m_fixed", source_role: "evidence", from: { object_id: 102 }, to: { object_id: 101 }, resolution: "keep_source" } ],
    aliases: [ { alias_id: 11, alias: "发布交接", action: "move", status: "resolved", from: { object_id: 102 }, to: { object_id: 101 } }, { alias_id: 12, alias: "重复别名", action: "dedupe", status: "resolved", from: { object_id: 102 }, to: { object_id: 101 } } ],
    links: [ { link_id: 31, relation: "related_to", action: "redirect", status: "resolved", src: { object_id: 102 }, dst: { object_id: 200 }, after: { src: { object_id: 101 }, dst: { object_id: 200 } } }, { link_id: 32, relation: "mentions", action: "drop", status: "resolved", src: { object_id: 102 }, dst: { object_id: 101 } } ],
    hierarchy: [ { object_id: 501, kind: "chapter_parent", action: "move", status: "resolved", before_parent: { object_id: 102 }, after_parent: { object_id: 101 } } ], redirects: [ { source: { object_id: 102 }, before_target: null, after_target: { object_id: 101 }, action: "add" } ], provenance_ranges: [] },
  draft: { operations: 2, title: "交接整理" }, trial: { status: "not_requested", passed: null, note: "本批不展示试查" } }; }

scenario("preview_receipt_is_plain_chinese_summary_with_collapsed_complete_raw_json", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("交接整理"); setInput(scene.doc.getElementById("reorg-plan"), planText);
  click(scene.doc.getElementById("reorg-preview")); const req = pendingOne(scene, "/api/reorg/preview"); const resp = richPreviewReceiptF(); req.resolve(resp); await flush(3);
  const box = receiptSummary(scene); eq(box.hidden, false, "预览成功后显示普通中文摘要"); eq(box.dataset.receiptKind, "preview", "摘要标明预览回执"); eq(box.dataset.receiptState, "ready", "摘要标明预览通过"); includes(box.textContent, "预览通过", "主标题为普通中文");
  const count = key => q(box, '[data-receipt-count="' + key + '"]').textContent;
  for (const word of ["创建", "归档", "改动"]) includes(count("objects_created") + count("objects_archived") + count("objects_updated"), word, "计数包含 " + word);
  includes(count("objects_created"), "1", "创建对象数取 summary.objects_created"); includes(count("objects_archived"), "1", "归档对象数取 summary.objects_archived"); includes(count("objects_updated"), "1", "改动对象数取 summary.objects_updated");
  const txt = box.textContent;
  for (const heading of ["来源去向", "别名去向", "关系去向", "章节归属", "提醒"]) includes(txt, heading, "摘要分区 " + heading);
  for (const marker of ["迁入", "去重", "冲突已解决", "发布交接", "重复别名", "重定向", "丢弃", "章节", "移至", "交接旧称", "不参与有效匹配", "有一条关系", "已归档来源"]) includes(txt, marker, "中文去向/提醒摘要包含 " + marker);
  for (const banned of ["Python len", "非BMP", "related_to", "mentions", "evidence", "origin", "part-1", "#101", "#33", "link_id", "alias_id", "object_id", "action_type", "resolution"]) excludes(txt, banned, "普通摘要不显示技术词/内部编号/代码：" + banned);
  for (const marker of ["来源去向", "别名去向", "关系去向", "重定向去向"]) includes(txt, marker, "去向展示 " + marker);
  const rawDetails = receiptRawDetails(scene), raw = receiptRaw(scene); eq(rawDetails.hidden, false, "原始输出所在高级详情仅在有效回执时显示"); eq(rawDetails.open, false, "原始 JSON 高级详情默认折叠"); eq(raw.hidden, false, "原 reorg-preview-out 保留完整输出"); deepEq(JSON.parse(raw.textContent), resp, "折叠详情保存完整原始回执 JSON（包括摘要未展示的 digest/trial 等）");
  includes(raw.textContent, "digest-secret-do-not-summarize", "原始高级详情保留未列入普通摘要的技术字段");
  // 当前编辑同时作废普通摘要与原始输出，输入不被改写。
  const edited = planText + " "; setInput(scene.doc.getElementById("reorg-plan"), edited); await flush();
  eq(box.hidden, true, "当前编辑后普通摘要立即隐藏作废"); eq(box.textContent.trim(), "", "作废时清空普通摘要，避免陈旧摘要误导"); eq(rawDetails.hidden, true, "当前编辑后原始 JSON 高级详情同时隐藏"); eq(raw.hidden, true, "原输出同时隐藏作废"); eq(raw.dataset.stale, "true", "原输出标记为过期，不能作为有效回执展示"); eq(scene.doc.getElementById("reorg-plan").value, edited, "编辑输入完整保留");
});

scenario("blocked_preview_summary_lists_actionable_conflicts_and_escapes_server_text", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("冲突稿"); setInput(scene.doc.getElementById("reorg-plan"), planText);
  click(scene.doc.getElementById("reorg-preview")); const req = pendingOne(scene, "/api/reorg/preview");
  const resp = { ok: true, ready: false, summary: { objects_created: 0, objects_archived: 0, objects_updated: 0, fields_resolved: 0, sources_moved: 0, sources_deduped: 0, aliases: 0, links: 0, hierarchy: 0, blocking_conflicts: 3 }, warnings: [ "<img src=x onerror=alert(1)> 服务端提醒文字" ],
    conflicts: [ { code: "field_conflict", message: "<b>字段 canonical_name 冲突；请选择 retain/source/append</b>", field: "canonical_name" }, { code: "link_unresolved", message: "关系 #31 涉及被吸收对象；请显式选择 redirect/drop/dedupe/keep", link_id: 31 }, { code: "future_blocker", message: "<img src=y onerror=alert(2)> 新阻塞说明", secret: "do-not-show" } ],
    impact: { objects: [], fields: [], sources: [], aliases: [], links: [], hierarchy: [], redirects: [], provenance_ranges: [] } }; req.resolve(resp); await flush(3);
  const box = receiptSummary(scene), txt = box.textContent; eq(box.hidden, false, "预览未通过也显示中文摘要"); eq(box.dataset.receiptKind, "preview", "阻塞回执仍是预览摘要"); eq(box.dataset.receiptState, "blocked", "明确标示未通过/有阻塞"); includes(txt, "预览未通过", "主标题清楚说明未通过"); includes(txt, "需要先处理", "冲突区有可操作引导");
  const section = q(box, '[data-receipt-section="conflicts"]'); assert(section, "存在阻塞项分区"); const titles = section.querySelectorAll("[data-conflict-title]"); eq(titles.length, 3, "每条服务端冲突都有中文主提示");
  for (const t of titles) excludes(t.textContent, "_", "冲突主标题不暴露内部代码：" + t.textContent);
  includes(titles[0].textContent, "字段", "字段冲突中文标签"); includes(titles[0].textContent, "保留", "字段冲突告诉可保留策略"); includes(titles[0].textContent, "拼接", "字段冲突告诉可采用/拼接策略");
  includes(titles[1].textContent, "关系", "关系未决中文标签"); for (const label of ["重定向", "去重", "丢弃", "保留"]) includes(titles[1].textContent, label, "关系冲突可操作选项 " + label);
  const serverNotes = section.querySelectorAll("[data-server-message]"); eq(serverNotes.length, 3, "服务端说明以安全文本显示为次级详情"); includes(serverNotes[0].textContent, "<b>字段 canonical_name 冲突", "服务端字段原始文本按字面展示"); includes(serverNotes[2].textContent, "<img src=y onerror=alert(2)> 新阻塞说明", "服务端未知冲突文本按字面展示");
  eq(box.querySelector("img"), null, "服务端 HTML 标签不得成为真实元素"); eq(box.querySelector("b"), null, "服务端粗体标签不得注入摘要"); eq(box.querySelector("script"), null, "摘要内无脚本元素"); includes(txt, "<img src=x onerror=alert(1)> 服务端提醒文字", "提醒按字面安全显示，不执行标记"); excludes(txt, "do-not-show", "非白名单字段不进入普通摘要");
  eq(scene.doc.getElementById("reorg-plan").value, planText, "预览冲突不覆盖、不丢失当前输入"); eq(scene.doc.getElementById("reorg-error").hidden, true, "冲突是普通可处理回执，不伪装成请求错误"); eq(scene.doc.getElementById("reorg-submit").disabled, true, "存在阻塞不得送审");
  eq(receiptRawDetails(scene).hidden, false, "阻塞回执也可在折叠高级详情查看原始 JSON"); deepEq(JSON.parse(receiptRaw(scene).textContent), resp, "阻塞回执原始 JSON 完整保留");
  const edited = planText + "\n"; setInput(scene.doc.getElementById("reorg-plan"), edited); await flush(); eq(box.hidden, true, "冲突后继续编辑同样作废旧普通摘要"); eq(receiptRawDetails(scene).hidden, true, "继续编辑同样作废旧原始输出"); eq(scene.doc.getElementById("reorg-plan").value, edited, "继续编辑内容不丢失");
});

scenario("save_and_submit_receipts_show_chinese_summary_review_link_and_full_raw", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("保存送审稿"); setInput(scene.doc.getElementById("reorg-plan"), planText);
  click(scene.doc.getElementById("reorg-preview")); pendingOne(scene, "/api/reorg/preview").resolve({ ok: true, ready: true, summary: { objects_created: 0, objects_archived: 0, objects_updated: 0 }, warnings: [], conflicts: [], impact: {} }); await flush(3);
  click(scene.doc.getElementById("reorg-save")); const saveReq = pendingOne(scene, "/api/reorg/save"); const savePreview = { ready: true, summary: { objects_created: 1, objects_archived: 1, objects_updated: 0, objects_restored: 0, fields_resolved: 1, sources_moved: 1, sources_deduped: 0, aliases: 1, links: 0, hierarchy: 0, redirects: 0, blocking_conflicts: 0 }, warnings: [ "别名去向已按显式选择处理" ], conflicts: [], impact: { objects: [ { temp_id: "part-1", object_type: "entity", operation: "create" }, { object_id: 102, object_type: "entity", operation: "archive" } ], sources: [ { action: "move", status: "resolved", source_role: "evidence", to: { temp_id: "part-1" } } ], aliases: [ { alias: "新别名", action: "create", status: "resolved", to: { temp_id: "part-1" } } ], links: [], hierarchy: [], redirects: [] } };
  const saveResp = { created: true, draft_id: 88, changeset_id: 88, revision: 1, status: "draft", plan_digest: "save-plan-digest", preview: savePreview }; saveReq.resolve(saveResp); await flush(3); const saveList = pendingOne(scene, "/api/reorg/list"); saveList.resolve({ items: [], schema_ready: true }); await flush();
  let box = receiptSummary(scene), txt = box.textContent; eq(box.hidden, false, "保存草稿成功显示普通中文摘要"); eq(box.dataset.receiptKind, "save", "摘要标明保存回执"); eq(box.dataset.receiptState, "ready", "保存回执保留预览就绪状态"); includes(txt, "草稿已保存", "保存回执标题为中文"); includes(txt, "别名去向已按显式选择处理", "保存回执安全显示服务端提醒"); includes(txt, "创建", "保存回执仍展示创建数"); includes(txt, "归档", "保存回执仍展示归档数"); includes(txt, "改动", "保存回执仍展示改动数"); includes(txt, "来源去向", "保存回执展示来源去向"); includes(txt, "别名去向", "保存回执展示别名去向"); excludes(txt, "part-1", "保存回执不暴露临时内部键");
  eq(box.querySelector("[data-review-link]"), null, "保存草稿尚未生成审核入口，不伪造审核链接"); deepEq(JSON.parse(receiptRaw(scene).textContent), saveResp, "保存回执原始详情保留完整保存响应（draft_id/revision/preview 等）");
  click(scene.doc.getElementById("reorg-submit")); const submitReq = pendingOne(scene, "/api/reorg/submit_draft"); const submitPreview = { ready: true, summary: { objects_created: 2, objects_archived: 1, objects_updated: 3, objects_restored: 0, fields_resolved: 2, sources_moved: 1, sources_deduped: 1, aliases: 2, links: 2, hierarchy: 1, redirects: 1, blocking_conflicts: 0 }, warnings: [ "<b>提交后提醒</b>" ], conflicts: [], impact: { objects: [ { temp_id: "part-1", object_type: "entity", operation: "create" }, { temp_id: "part-2", object_type: "entity", operation: "create" }, { object_id: 102, object_type: "entity", operation: "archive" } ], sources: [], aliases: [], links: [], hierarchy: [], redirects: [] } };
  const submitResp = { created: true, proposal_id: 291, changeset_id: 291, review_status: "pending", plan_digest: "submit-plan-digest", state_digest: "submit-state", preview_digest: "submit-preview", preview: submitPreview }; submitReq.resolve(submitResp); await flush(3); for (const x of pendingCalls(scene, "/api/reorg/list")) x.resolve({ items: [], schema_ready: true }); await flush();
  box = receiptSummary(scene); txt = box.textContent; eq(box.hidden, false, "送审回执重绘普通中文摘要"); eq(box.dataset.receiptKind, "submit", "摘要标明送审回执"); eq(box.dataset.receiptState, "ready", "送审回执标明校验通过状态"); for (const marker of ["已送审", "等待人工审核", "创建", "归档", "改动"]) includes(txt, marker, "送审中文摘要包含 " + marker); includes(txt, "<b>提交后提醒</b>", "送审提醒按字面安全显示"); eq(box.querySelector("b"), null, "送审服务端标签不成为真实元素");
  const link = q(box, "[data-review-link]"); assert(link, "送审回执提供审核链接"); eq(link.tagName, "A", "审核入口是可点击链接"); eq(link.getAttribute("href"), "/inbox/291", "审核链接指向该提案的审核/结果页"); includes(link.textContent, "查看审核", "链接有可操作中文标签"); includes(link.textContent, "291", "链接显示提案编号供人工核对");
  for (const banned of ["review_status", "pending", "proposal_id", "part-1", "plan_digest", "preview_digest"]) excludes(txt, banned, "送审普通摘要不显示内部字段名/代码/临时键：" + banned); deepEq(JSON.parse(receiptRaw(scene).textContent), submitResp, "送审原始详情保留完整回执（proposal_id/review_status/preview 等）"); includes(receiptRaw(scene).textContent, "submit-plan-digest", "原始详情含技术摘要字段，与普通摘要分离");
  eq(receiptRawDetails(scene).open, false, "送审后原始 JSON 仍默认折叠"); eq(scene.doc.getElementById("reorg-status").textContent.indexOf("291") >= 0, true, "原状态行保留提案号回执");
});

scenario("scope_switch_invalidates_preview_summary_and_raw_and_ignores_late_receipt", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("切群前"));
  click(scene.doc.getElementById("reorg-preview")); const old = pendingOne(scene, "/api/reorg/preview"); setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(3);
  const lb = pendingOne(scene, "/api/reorg/list"); lb.resolve({ items: [], schema_ready: true }); const ob = pendingLast(scene, "/api/reorg/objects"); if (ob) ob.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [], total: 0, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush();
  const box = receiptSummary(scene); eq(box.hidden, true, "换群立即隐藏普通摘要"); eq(box.textContent.trim(), "", "换群清空旧群摘要文本"); eq(receiptRawDetails(scene).hidden, true, "换群立即隐藏原始 JSON 详情"); eq(receiptRaw(scene).hidden, true, "换群作废旧群原始输出"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "换群后旧群计划不再显示");
  old.resolve(richPreviewReceiptF()); await flush(3); eq(box.hidden, true, "旧群迟到预览成功不得重显普通摘要"); eq(box.textContent.trim(), "", "旧群迟到回执不写入新群摘要"); eq(receiptRaw(scene).hidden, true, "旧群迟到回执不得重显原始 JSON"); eq(scene.doc.getElementById("reorg-plan").value.trim(), "", "新群空编辑器不被旧群回执污染");
});

scenario("preview_error_copy_is_plain_chinese_safe_and_keeps_input", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("错误文案稿"); setInput(scene.doc.getElementById("reorg-plan"), planText);
  click(scene.doc.getElementById("reorg-preview")); const req = pendingOne(scene, "/api/reorg/preview");
  req.reject(httpError(400, { error: "字段 canonical_name 与 alias_id=7 冲突：请显式选择 redirect/drop/dedupe/keep 或 retain/source/append <img src=x onerror=alert(1)>", code: "invalid_resolution" })); await flush(3);
  const err = scene.doc.getElementById("reorg-error"); eq(err.hidden, false, "预览接口拒绝时显示可操作错误文案"); const txt = err.textContent;
  for (const marker of ["「名称」字段", "所选别名", "重定向、丢弃、去重或保留", "保留、采用或拼接"]) includes(txt, marker, "错误文案中文可操作标签 " + marker);
  for (const banned of ["canonical_name", "alias_id=7", "redirect/drop/dedupe/keep", "retain/source/append", "invalid_resolution"]) excludes(txt, banned, "普通错误文案不暴露内部字段名/编号/代码：" + banned);
  includes(txt, "<img src=x onerror=alert(1)>", "服务端错误文本按字面安全显示"); eq(err.querySelector("img"), null, "错误文案不执行/注入服务端 HTML");
  eq(scene.doc.getElementById("reorg-plan").value, planText, "预览失败不清空或改写当前输入"); eq(receiptSummary(scene).hidden, true, "请求级错误不伪造回执摘要"); eq(receiptRaw(scene).hidden, true, "请求级错误不伪造原始回执");
});

// ── 普通重组列表同步状态辅助 ──
const SYNC_LABELS_F = { pending: "等待同步", syncing: "同步中", synced: "已同步", stale: "索引需重新同步", failed: "同步失败", not_applicable: "无需同步" };
function syncViewF(status, over) { const base = { status, label: SYNC_LABELS_F[status] || status, attempts: status === "pending" ? 0 : 1, started_at: null, finished_at: null, updated_at: null, error: null, result: null, in_sync: status === "synced" ? true : (status === "stale" || status === "failed" ? false : null), index_checked: status !== "pending" && status !== "syncing", index_available: true, worklog_available: true, retryable: ["pending", "failed", "stale"].includes(status) }; return Object.assign(base, over || {}); }
function syncItemF(id, title, worldStatus, status, over) { over = over || {}; const view = over.sync || syncViewF(status, over.view); return { id, changeset_id: id, title, status: worldStatus, revision: over.revision || 2, proposal_id: over.proposal_id === undefined ? 900 + id : over.proposal_id, action_type: over.action_type || (worldStatus === "reverted" ? "revert_reorganization" : "apply_reorganization"), summary: {}, sync_status: view.status, sync: view }; }
function syncStatusRespF(id, worldStatus, status, viewOver, extra) { const view = syncViewF(status, viewOver); return Object.assign({ ok: true, changeset_id: id, account_scope_id: 1, group_scope_id: 11, proposal_id: 900 + id, world_status: worldStatus, sync_status: status, retryable: view.retryable, sync: view }, extra || {}); }
function retrySuccessRespF(id, attempts) { const view = syncViewF("synced", { attempts }); return { ok: true, changeset_id: id, status: "applied", objects: [], purged: [], indexed: [], chunks_total: 1, deleted_total: 0, sync: view, sync_status: "synced" }; }
function syncCard(scene, id) { return q(scene.doc, '[data-changeset-id="' + id + '"]'); }
function syncBadge(scene, id) { return q(syncCard(scene, id), "[data-sync-label]").textContent; }
function syncHint(scene, id) { return q(syncCard(scene, id), "[data-sync-hint]").textContent; }

scenario("sync_list_separates_formal_outcome_from_index_state_and_only_retryable_offers_retry", async () => {
  const items = [
    syncItemF(101, "已同步应用", "applied", "synced"),
    syncItemF(102, "等待写入索引", "applied", "pending"),
    syncItemF(103, "索引正在同步", "applied", "syncing"),
    syncItemF(104, "索引落后", "applied", "stale", { view: { error: { code: "index_stale", message: "检索索引与已应用知识不一致，请重新同步。" }, index_available: true } }),
    syncItemF(105, "索引写入失败", "applied", "failed", { view: { attempts: 2, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" }, index_available: true } }),
    syncItemF(106, "同步中不可重试", "applied", "failed", { view: { retryable: false, error: { code: "sync_in_progress", message: "索引正在同步，请稍后刷新状态。" } } }),
    syncItemF(107, "补偿后已同步", "reverted", "synced"),
    syncItemF(108, "补偿后索引失败", "reverted", "failed", { view: { attempts: 1, error: { code: "index_unavailable", message: "检索索引不存在或无法打开，请先初始化或重建索引。" }, index_available: false } }),
    syncItemF(109, "尚未应用的草稿", "draft", "not_applicable", { proposal_id: null }),
    syncItemF(110, "待审核提案", "pending", "not_applicable")
  ];
  const scene = await bootForms({ listItems: items });
  const formal = id => q(syncCard(scene, id), "[data-formal-status]").textContent;
  for (const id of [101, 102, 103, 104, 105, 106]) { eq(syncCard(scene, id).getAttribute("data-world-status"), "applied", "正式已应用 id=" + id); includes(formal(id), "正式已应用", "正式结果独立标明已应用"); }
  includes(formal(107), "正式已补偿", "已补偿撤销的正式结果独立标明"); includes(formal(108), "正式已补偿", "补偿后索引失败仍正式已补偿"); includes(formal(109), "草稿", "草稿用中文正式阶段"); includes(formal(110), "待人工审核", "待审核用中文正式阶段");
  const pairs = { 101: ["synced", "已同步"], 102: ["pending", "等待同步"], 103: ["syncing", "同步中"], 104: ["stale", "需重新同步"], 105: ["failed", "同步失败"], 107: ["synced", "已同步"], 108: ["failed", "同步失败"] };
  for (const id of Object.keys(pairs)) { const box = q(syncCard(scene, id), "[data-sync-box]"); eq(box.dataset.syncStatus, pairs[id][0], "索引状态取服务端 sync.status：" + id); includes(syncBadge(scene, id), pairs[id][1], "索引用独立中文标签：" + id); }
  includes(q(syncCard(scene, 109), "[data-sync-box]").textContent, "尚未应用", "草稿不冒称索引已同步"); for (const id of [109, 110]) eq(syncCard(scene, id).querySelector("[data-retry-sync]"), null, "未应用到正式知识的对象不显示索引重试");
  for (const id of [102, 104, 105, 108]) assert(q(syncCard(scene, id), '[data-retry-sync="' + id + '"]'), "服务端 sync.retryable=true 才显示重试同步 id=" + id);
  for (const id of [101, 103, 106, 107]) eq(syncCard(scene, id).querySelector("[data-retry-sync]"), null, "非 retryable 不显示重试按钮 id=" + id);
  includes(syncHint(scene, 101), "一致", "已同步提示无需操作"); includes(syncHint(scene, 102), "等待", "等待同步提示将写入索引"); includes(syncHint(scene, 103), "正在", "同步中提示稍后刷新而非自动轮询"); includes(syncHint(scene, 104), "落后", "索引落后提示需重新同步");
  const failedText = syncCard(scene, 105).textContent; includes(failedText, "正式已应用", "索引失败卡片仍明确正式结果已应用"); for (const marker of ["索引", "重试同步"]) includes(syncHint(scene, 105), marker, "失败提示可行操作 " + marker); for (const banned of ["审批失败", "批准失败", "审核未通过", "审批未通过"]) excludes(failedText, banned, "不把索引问题报为审批失败：" + banned);
  includes(syncHint(scene, 108), "初始化", "索引缺失时提示初始化或重建后重试"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "2", "失败卡片展示服务端已尝试次数");
  eq(scene.calls.filter(c => c.path.endsWith("/retry_sync") || c.path.endsWith("/sync_status")).length, 0, "仅展示列表不自动轮询或自动重试");
  // 总刷新真实重取 /api/reorg/list；服务端状态变化后卡片随之更新，不改当前编辑输入。
  setInput(scene.doc.getElementById("reorg-plan"), "{\"current\":\"编辑保留\"}"); click(scene.doc.getElementById("reorg-refresh")); const refresh = pendingOne(scene, "/api/reorg/list"); deepEq(refresh.body, { account: 1, room: 11 }, "总刷新重取当前范围真实列表");
  refresh.resolve({ items: [ syncItemF(105, "索引写入失败", "applied", "synced", { view: { attempts: 3 } }), syncItemF(107, "补偿后已同步", "reverted", "synced") ], schema_ready: true }); await flush(3);
  eq(syncCard(scene, 105).querySelector("[data-retry-sync]"), null, "列表重取为已同步后移除重试按钮"); includes(syncBadge(scene, 105), "已同步", "总刷新按真实 list 返回更新索引状态"); includes(q(syncCard(scene, 105), "[data-formal-status]").textContent, "正式已应用", "刷新后正式状态仍独立保留"); eq(scene.doc.getElementById("reorg-plan").value, "{\"current\":\"编辑保留\"}", "刷新列表不清空或覆盖当前编辑输入"); excludes(scene.doc.getElementById("reorg-plan").value, "已同步", "索引状态不写入计划");
});

scenario("sync_retry_double_click_sends_once_reads_back_status_and_preserves_new_edit", async () => {
  const scene = await bootForms({ listItems: [ syncItemF(105, "索引写入失败", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }) ] });
  click(q(syncCard(scene, 105), '[data-retry-sync="105"]')); const retryReq = pendingOne(scene, "/api/reorg/retry_sync"); deepEq(retryReq.body, { account: 1, room: 11, changeset_id: 105 }, "手动重试只提交当前范围与变更集编号");
  let btn = q(syncCard(scene, 105), '[data-retry-sync="105"]'); eq(btn.disabled, true, "重试已发出时按钮立即禁用防双击"); includes(btn.textContent, "正在重试", "按钮反馈正在重试同步"); click(btn); click(q(syncCard(scene, 105), '[data-retry-sync="105"]')); await flush(3);
  eq(callsTo(scene, "/api/reorg/retry_sync").length, 1, "双击或多次点击重试只发送一次 retry_sync"); eq(pendingCalls(scene, "/api/reorg/retry_sync").length, 1, "仍然只有那一个在途重试请求");
  // 重试在途时用户继续编辑：旧编辑输入与状态提示不得被索引回执覆盖。
  setInput(scene.doc.getElementById("reorg-plan"), "{\"current\":\"重试在途的新编辑\"}"); await flush(); const editStatus = scene.doc.getElementById("reorg-status").textContent; includes(editStatus, "编辑内容已变化", "编辑后旧预览提示来自当前编辑");
  retryReq.resolve(retrySuccessRespF(105, 2)); await flush(3);
  const statusReq = pendingOne(scene, "/api/reorg/sync_status"); deepEq(statusReq.body, { account: 1, room: 11, changeset_id: 105 }, "重试成功后从真实 sync_status 重新读取权威状态");
  eq(q(syncCard(scene, 105), "[data-sync-box]").dataset.syncStatus, "failed", "同步状态重取完成前不乐观伪称已同步"); includes(syncBadge(scene, 105), "同步失败", "未取回前保留真实旧状态");
  statusReq.resolve(syncStatusRespF(105, "applied", "synced", { attempts: 2 })); await flush(3);
  eq(syncCard(scene, 105).getAttribute("data-world-status"), "applied", "重试只补索引，不改变正式已应用事实"); includes(q(syncCard(scene, 105), "[data-formal-status]").textContent, "正式已应用", "正式结果保持已应用"); eq(q(syncCard(scene, 105), "[data-sync-box]").dataset.syncStatus, "synced", "按 sync_status 回执更新为已同步"); includes(syncBadge(scene, 105), "已同步", "索引标签来自服务端真实状态"); eq(syncCard(scene, 105).querySelector("[data-retry-sync]"), null, "已同步后不再显示重试按钮"); includes(syncHint(scene, 105), "一致", "已同步给出明确完成提示"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "2", "尝试次数以重取回执为准");
  eq(scene.doc.getElementById("reorg-plan").value, "{\"current\":\"重试在途的新编辑\"}", "索引重试全程不覆盖用户当前编辑输入"); eq(scene.doc.getElementById("reorg-status").textContent, editStatus, "重试在途期间不覆盖用户编辑产生的状态提示"); eq(scene.doc.getElementById("reorg-error").hidden, true, "索引同步成功不伪造审批/编辑器错误");
  eq(callsTo(scene, "/api/reorg/retry_sync").length, 1, "全过程只手动重试一次"); eq(callsTo(scene, "/api/reorg/sync_status").length, 1, "只做一次 sync_status 回读，不自动轮询"); eq(callsTo(scene, "/api/reorg/list").length, 1, "重试不重复刷新整张列表也不重复审批"); eq(scene.calls.filter(c => /approve|submit_draft|\/preview|\/save|compensate|abandon|\/api\/reorg\/get/.test(c.path)).length, 0, "重试不调用审批、提交、预览、保存、补偿或载入");
});

scenario("sync_retry_failure_is_index_only_with_actionable_hint_and_manual_refresh_reads_real_status", async () => {
  const scene = await bootForms({ listItems: [ syncItemF(105, "索引写入失败", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }) ] });
  click(q(syncCard(scene, 105), '[data-retry-sync="105"]')); const retryReq = pendingOne(scene, "/api/reorg/retry_sync");
  const failView = syncViewF("failed", { attempts: 2, retryable: true, index_available: false, error: { code: "index_unavailable", message: "检索索引不存在或无法打开，请先初始化或重建索引。" } });
  retryReq.reject(httpError(503, { ok: false, error: "检索索引不存在或无法打开，请先初始化或重建索引。", code: "index_unavailable", changeset_id: 105, world_status: "applied", sync_status: "failed", retryable: true, sync: failView })); await flush(3);
  const firstStatus = pendingOne(scene, "/api/reorg/sync_status"); deepEq(firstStatus.body, { account: 1, room: 11, changeset_id: 105 }, "重试失败后仍回读真实 sync_status，不臆测结果"); includes(syncHint(scene, 105), "索引", "失败时立即显示索引失败提示");
  firstStatus.resolve(syncStatusRespF(105, "applied", "failed", { attempts: 2, retryable: true, index_available: false, error: { code: "index_unavailable", message: "检索索引不存在或无法打开，请先初始化或重建索引。" } })); await flush(3);
  const card = syncCard(scene, 105), txt = card.textContent, hint = syncHint(scene, 105); includes(q(card, "[data-formal-status]").textContent, "正式已应用", "索引失败不改写正式已应用事实"); eq(card.getAttribute("data-world-status"), "applied", "正式状态仍为 applied"); includes(txt, "同步失败", "索引失败独立展示"); for (const marker of ["正式结果已生效", "索引", "初始化", "重建", "重试同步"]) includes(hint, marker, "索引失败可行提示包含 " + marker); for (const banned of ["审批失败", "批准失败", "审核未通过", "审批未通过"]) excludes(txt, banned, "索引问题绝不报为审批失败：" + banned);
  eq(scene.doc.getElementById("reorg-error").hidden, true, "索引失败用卡片内提示，不写入全局审批/请求错误"); eq(q(card, "[data-sync-attempts]").textContent.includes("2"), true, "失败后尝试次数来自真实回执"); eq(q(card, '[data-retry-sync="105"]').disabled, false, "retryable=true 时失败后仍可手动重试");
  const beforeRefresh = callsTo(scene, "/api/reorg/sync_status").length; click(q(card, '[data-sync-refresh="105"]')); const again = q(syncCard(scene, 105), '[data-sync-refresh="105"]'); eq(again.disabled, true, "刷新状态请求在途时禁用重复点击"); click(again); await flush(3); eq(callsTo(scene, "/api/reorg/sync_status").length, beforeRefresh + 1, "手动刷新状态只发一次真实 sync_status 请求");
  const secondStatus = pendingLast(scene, "/api/reorg/sync_status"); deepEq(secondStatus.body, { account: 1, room: 11, changeset_id: 105 }, "刷新同步状态只读当前范围对象");
  // 即使之前重试失败，外部修复后真实状态可独立变为 synced；不重复审批。
  secondStatus.resolve(syncStatusRespF(105, "applied", "synced", { attempts: 3 })); await flush(3);
  includes(syncBadge(scene, 105), "已同步", "刷新后按真实状态显示已同步"); eq(syncCard(scene, 105).querySelector("[data-retry-sync]"), null, "真实已同步后隐藏重试按钮"); includes(q(syncCard(scene, 105), "[data-formal-status]").textContent, "正式已应用", "刷新后正式已应用事实不变"); eq(scene.doc.getElementById("reorg-error").hidden, true, "整个失败/刷新链不报审批失败");
  eq(callsTo(scene, "/api/reorg/retry_sync").length, 1, "手动刷新不会自动再触发重试"); eq(callsTo(scene, "/api/reorg/sync_status").length, 2, "失败回读一次加手动刷新一次，无轮询"); eq(scene.calls.filter(c => /approve|submit_draft|\/preview|\/save|compensate|abandon|\/api\/reorg\/get/.test(c.path)).length, 0, "同步失败与重试全程不重复审批或重放业务动作");
});

scenario("sync_A_B_A_ignores_late_retry_success_failure_and_refresh_while_new_scope_survives", async () => {
  const aItems = () => [ syncItemF(104, "甲群待重同步", "applied", "stale", { view: { error: { code: "index_stale", message: "检索索引与已应用知识不一致，请重新同步。" } } }), syncItemF(105, "甲群失败同步", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }) ];
  const scene = await bootForms({ listItems: aItems() });
  click(q(syncCard(scene, 104), '[data-retry-sync="104"]')); const oldRetry = pendingOne(scene, "/api/reorg/retry_sync"); eq(oldRetry.body.room, 11, "甲群第一次重试");
  click(q(syncCard(scene, 105), '[data-sync-refresh="105"]')); const oldRefresh = pendingOne(scene, "/api/reorg/sync_status"); eq(oldRefresh.body.room, 11, "甲群第一次状态刷新");
  setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(3); const listB = pendingOne(scene, "/api/reorg/list"); listB.resolve({ items: [ syncItemF(205, "乙群等待同步", "applied", "pending") ], schema_ready: true }); const objB = pendingOne(scene, "/api/reorg/objects"); objB.resolve(Object.assign(objectsPage([]), { account_scope_id: 2, group_scope_id: 22 })); await flush(3);
  let listText = scene.doc.getElementById("reorg-list").textContent; includes(listText, "乙群等待同步", "切到乙群展示乙群列表"); excludes(listText, "甲群失败同步", "乙群不泄露甲群卡片"); eq(scene.doc.querySelector('[data-changeset-id="104"]'), null, "甲群旧卡片均已清空"); assert(q(syncCard(scene, 205), '[data-retry-sync="205"]'), "乙群按自己的 retryable 显示重试");
  // A → B → A：同范围重新进入仍须新代次，旧 A 的两个迟到响应都不能生效。
  setSelect(scene.doc.getElementById("reorg-scope"), "0"); await flush(3); const listA2 = pendingOne(scene, "/api/reorg/list"); const objA2 = pendingOne(scene, "/api/reorg/objects"); listA2.resolve({ items: aItems(), schema_ready: true }); objA2.resolve(objectsPage([])); await flush(3);
  click(q(syncCard(scene, 104), '[data-retry-sync="104"]')); click(q(syncCard(scene, 105), '[data-sync-refresh="105"]'));
  const retryCalls = pendingCalls(scene, "/api/reorg/retry_sync"); eq(retryCalls.length, 2, "旧甲群与重新进入甲群各有一个在途重试"); const newRetry = retryCalls[retryCalls.length - 1]; const statusCalls = pendingCalls(scene, "/api/reorg/sync_status"); eq(statusCalls.length, 2, "旧甲群与重新进入甲群各有一个在途状态刷新"); const newRefresh = statusCalls[statusCalls.length - 1];
  setInput(scene.doc.getElementById("reorg-plan"), "{\"current\":\"甲群重新进入后的编辑\"}"); await flush(); const editStatus = scene.doc.getElementById("reorg-status").textContent;
  // 旧 A 的成功重试迟到：不得更新新 A，也不得再发一次 sync_status。
  oldRetry.resolve(retrySuccessRespF(104, 9)); await flush(4); eq(callsTo(scene, "/api/reorg/sync_status").length, 2, "旧范围迟到成功不得派生新状态刷新请求"); eq(q(syncCard(scene, 104), "[data-sync-box]").dataset.syncStatus, "stale", "迟到成功不得把新范围卡片改为 synced"); includes(syncBadge(scene, 104), "需重新同步", "新范围仍保留真实 stale 状态"); eq(q(syncCard(scene, 104), '[data-retry-sync="104"]').disabled, true, "新范围自己的重试仍在途并保持防重");
  // 旧 A 的刷新故障迟到：不得写全局错误，不得把新范围 attempts/retryable 改旧。
  const staleFail = syncViewF("failed", { attempts: 99, retryable: false, error: { code: "index_unavailable", message: "旧甲群迟到故障" } }); oldRefresh.reject(httpError(503, { ok: false, error: "旧甲群迟到故障", code: "index_unavailable", changeset_id: 105, world_status: "applied", sync_status: "failed", retryable: false, sync: staleFail })); await flush(4);
  eq(scene.doc.getElementById("reorg-error").hidden, true, "旧范围迟到刷新故障不得写入全局错误"); eq(scene.doc.getElementById("reorg-plan").value, "{\"current\":\"甲群重新进入后的编辑\"}", "迟到故障不触碰旧编辑输入"); eq(syncCard(scene, 105).getAttribute("data-sync-status") || q(syncCard(scene, 105), "[data-sync-box]").dataset.syncStatus, "failed", "新范围卡片仍是自己的 failed 状态"); eq(q(syncCard(scene, 105), "[data-sync-attempts]").textContent.includes("99"), false, "旧范围 attempts=99 不得污染新范围"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "1", "新范围仍显示自己的 attempts=1");
  // 新 A 的刷新成功生效；旧 B 从未返回的状态不得泄露。
  newRefresh.resolve(syncStatusRespF(105, "applied", "synced", { attempts: 3 })); await flush(4); includes(syncBadge(scene, 105), "已同步", "新范围自己的 sync_status 回读生效"); eq(syncCard(scene, 105).querySelector("[data-retry-sync]"), null, "新范围已同步后隐藏重试"); includes(scene.doc.getElementById("reorg-list").textContent, "甲群失败同步", "当前仍是甲群列表"); excludes(scene.doc.getElementById("reorg-list").textContent, "乙群等待同步", "乙群卡片不得回来");
  // 新 A 的重试失败迟到并回读，仍只更新当前卡片；继续保护编辑提示。
  const newFail = syncViewF("failed", { attempts: 5, retryable: true, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } }); newRetry.reject(httpError(503, { ok: false, error: "索引同步失败，可稍后重试。", code: "index_failed", changeset_id: 104, world_status: "applied", sync_status: "failed", retryable: true, sync: newFail })); await flush(4); const finalStatus = pendingOne(scene, "/api/reorg/sync_status"); eq(finalStatus.body.changeset_id, 104, "当前重试失败后回读的仍是当前范围的 104"); finalStatus.resolve(syncStatusRespF(104, "applied", "failed", { attempts: 5, retryable: true, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } })); await flush(4);
  includes(syncBadge(scene, 104), "同步失败", "当前范围重试失败被真实回读确认"); includes(syncHint(scene, 104), "索引", "失败卡片展示可行索引提示"); includes(q(syncCard(scene, 104), "[data-formal-status]").textContent, "正式已应用", "失败仍不改正式已应用"); eq(scene.doc.getElementById("reorg-error").hidden, true, "当前索引失败也不写全局审批错误"); eq(scene.doc.getElementById("reorg-plan").value, "{\"current\":\"甲群重新进入后的编辑\"}", "整个 A→B→A 同步事件不覆盖旧编辑输入"); eq(scene.doc.getElementById("reorg-status").textContent, editStatus, "旧编辑状态提示不被同步回执覆盖");
  eq(callsTo(scene, "/api/reorg/retry_sync").length, 2, "旧 A 一次新 A 一次，各范围均无重复请求"); eq(callsTo(scene, "/api/reorg/sync_status").length, 3, "旧刷新作废 + 新刷新 + 新失败回读，共三次且无额外轮询"); eq(scene.calls.filter(c => /approve|submit_draft|\/preview|\/save|compensate|abandon|\/api\/reorg\/get/.test(c.path)).length, 0, "跨范围同步重试全程不调用审批或业务重放接口");
});

scenario("sync_older_list_arriving_after_newer_single_status_keeps_newer_row_and_refreshes_others", async () => {
  const scene = await bootForms({ listItems: [ syncItemF(104, "资料甲", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }), syncItemF(105, "资料乙", "applied", "pending") ] });
  // 旧列表先发起（快照中甲仍为正式已应用/索引失败）；随后对甲单项回读更晚发起并得到已补偿/已同步的新状态。
  click(scene.doc.getElementById("reorg-refresh")); const olderList = pendingOne(scene, "/api/reorg/list"); eq(olderList.body.room, 11, "旧列表请求属于当前甲群");
  click(q(syncCard(scene, 104), '[data-sync-refresh="104"]')); const newerSingle = pendingOne(scene, "/api/reorg/sync_status"); eq(newerSingle.body.changeset_id, 104, "较新的单项状态回读针对甲");
  newerSingle.resolve(syncStatusRespF(104, "reverted", "synced", { attempts: 2 })); await flush(3);
  eq(syncCard(scene, 104).getAttribute("data-world-status"), "reverted", "较新单项回读先将甲更新为已补偿"); includes(q(syncCard(scene, 104), "[data-formal-status]").textContent, "正式已补偿", "甲正式状态为已补偿"); includes(syncBadge(scene, 104), "已同步", "甲索引状态为已同步"); includes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "2", "甲次数来自较新回读"); eq(syncCard(scene, 104).querySelector("[data-retry-sync]"), null, "甲已同步无重试按钮");
  // 较早发起的列表迟到：甲这一行必须保留较新单项结果，但乙/丙等其他行仍须刷新。
  olderList.resolve({ items: [ syncItemF(104, "资料甲", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }), syncItemF(105, "资料乙（列表刷新）", "applied", "synced", { view: { attempts: 4 } }), syncItemF(106, "资料丙（列表新增行）", "applied", "synced", { view: { attempts: 3 } }) ], schema_ready: true }); await flush(4);
  eq(syncCard(scene, 104).getAttribute("data-world-status"), "reverted", "迟到旧列表不得把甲正式状态从已补偿改回已应用"); includes(q(syncCard(scene, 104), "[data-formal-status]").textContent, "正式已补偿", "旧列表不覆盖甲正式标签"); includes(syncBadge(scene, 104), "已同步", "旧列表失败状态不得覆盖甲较新已同步"); includes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "2", "旧列表 attempts=1 不得覆盖甲较新 attempts=2"); excludes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "1", "甲不保留旧次数"); eq(syncCard(scene, 104).querySelector("[data-retry-sync]"), null, "旧列表 retryable=true 不得给甲重新长出重试按钮");
  includes(q(syncCard(scene, 105), "[data-sync-label]").textContent, "已同步", "其他行乙按旧列表中的较新结果刷新为已同步"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "4", "其他行乙次数来自列表"); includes(syncCard(scene, 105).textContent, "资料乙（列表刷新）", "其他行标题正常刷新"); includes(syncCard(scene, 106).textContent, "资料丙（列表新增行）", "列表新增行正常显示"); includes(syncBadge(scene, 106), "已同步", "新增行索引状态正确");
  eq(callsTo(scene, "/api/reorg/sync_status").length, 1, "仅一次手动单项回读，无自动轮询"); eq(callsTo(scene, "/api/reorg/retry_sync").length, 0, "该场景不调用重试");
});

scenario("sync_older_single_status_finishing_after_newer_list_keeps_list_state_and_cleans_inflight", async () => {
  const scene = await bootForms({ listItems: [ syncItemF(104, "资料甲", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }), syncItemF(105, "资料乙", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }) ] });
  // 先发起两项较旧单项回读，再发起更晚的整表刷新；整表先返回新状态，旧单项随后才迟到（成功与故障两种）。
  click(q(syncCard(scene, 104), '[data-sync-refresh="104"]')); const oldSingle104 = pendingOne(scene, "/api/reorg/sync_status"); eq(oldSingle104.body.changeset_id, 104, "旧单项回读甲先发起");
  click(q(syncCard(scene, 105), '[data-sync-refresh="105"]')); const singleCalls = pendingCalls(scene, "/api/reorg/sync_status"); eq(singleCalls.length, 2, "甲与乙各有一个旧单项回读"); const oldSingle105 = singleCalls[1]; eq(oldSingle105.body.changeset_id, 105, "旧单项回读乙先发起");
  click(scene.doc.getElementById("reorg-refresh")); const newerList = pendingOne(scene, "/api/reorg/list");
  newerList.resolve({ items: [ syncItemF(104, "资料甲", "reverted", "synced", { view: { attempts: 4 } }), syncItemF(105, "资料乙", "applied", "synced", { view: { attempts: 3 } }) ], schema_ready: true }); await flush(4);
  eq(syncCard(scene, 104).getAttribute("data-world-status"), "reverted", "较新列表先把甲更新为已补偿"); includes(syncBadge(scene, 104), "已同步", "较新列表把甲更新为已同步"); includes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "4", "甲次数来自较新列表"); includes(syncBadge(scene, 105), "已同步", "较新列表把乙更新为已同步"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "3", "乙次数来自较新列表");
  eq(q(syncCard(scene, 104), '[data-sync-refresh="104"]').disabled, true, "较新列表到达时旧单项刷新仍在途，按钮保持禁用"); eq(q(syncCard(scene, 105), '[data-sync-refresh="105"]').disabled, true, "乙旧单项仍在途");
  // 旧单项迟到的成功状态（applied/failed/attempts=1）绝不能覆盖较新列表 reverted/synced/attempts=4。
  oldSingle104.resolve(syncStatusRespF(104, "applied", "failed", { attempts: 1, retryable: true, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } })); await flush(4);
  eq(syncCard(scene, 104).getAttribute("data-world-status"), "reverted", "迟到旧单项成功不得把甲正式状态改回 applied"); includes(q(syncCard(scene, 104), "[data-formal-status]").textContent, "正式已补偿", "甲仍为较新列表的正式已补偿"); includes(syncBadge(scene, 104), "已同步", "迟到旧失败不得覆盖较新已同步"); includes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "4", "甲 attempts 保持较新列表值"); excludes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "1", "旧 attempts 不显示"); eq(syncCard(scene, 104).querySelector("[data-retry-sync]"), null, "旧失败 retryable=true 不得在较新已同步之后显示重试"); eq(q(syncCard(scene, 104), '[data-sync-refresh="104"]').disabled, false, "迟到旧单项结束后必须清理甲在途刷新状态");
  // 旧单项迟到的故障也不得写回卡片提示或全局错误，且必须清理乙的在途状态。
  oldSingle105.reject(httpError(503, { ok: false, error: "旧单项回读故障-不应显示", code: "index_unavailable", changeset_id: 105, world_status: "applied", sync_status: "failed", retryable: true, sync: syncViewF("failed", { attempts: 99, retryable: true, error: { code: "index_unavailable", message: "旧单项回读故障-不应显示" } }) })); await flush(4);
  eq(syncCard(scene, 105).getAttribute("data-world-status"), "applied", "迟到旧单项故障不改变乙正式已应用"); includes(syncBadge(scene, 105), "已同步", "迟到旧故障不覆盖乙已同步"); includes(q(syncCard(scene, 105), "[data-sync-attempts]").textContent, "3", "乙 attempts 保持较新列表的3"); excludes(syncCard(scene, 105).textContent, "99", "旧故障 attempts=99 不写入"); excludes(syncCard(scene, 105).textContent, "旧单项回读故障", "旧故障提示不写入已更新的乙卡片"); eq(scene.doc.getElementById("reorg-error").hidden, true, "旧单项迟到故障不写全局错误"); eq(q(syncCard(scene, 105), '[data-sync-refresh="105"]').disabled, false, "迟到旧单项故障结束后必须清理乙在途刷新状态");
  // 在途表确实已清空：可立即再手动刷新甲，新请求按服务端最新状态更新。
  click(q(syncCard(scene, 104), '[data-sync-refresh="104"]')); const fresh = pendingOne(scene, "/api/reorg/sync_status"); eq(fresh.body.changeset_id, 104, "旧请求清理后可再次手动刷新甲"); eq(fresh.body.room, 11, "新刷新仍属当前范围"); fresh.resolve(syncStatusRespF(104, "reverted", "synced", { attempts: 5 })); await flush(4); includes(q(syncCard(scene, 104), "[data-sync-attempts]").textContent, "5", "新发起的较新回读正常更新甲");
  eq(callsTo(scene, "/api/reorg/sync_status").length, 3, "两次旧单项 + 一次新手动刷新，无额外自动轮询"); eq(callsTo(scene, "/api/reorg/retry_sync").length, 0, "本场景不调用重试"); eq(callsTo(scene, "/api/reorg/list").length, 2, "只发送初始列表与一次手动整表刷新");
});

scenario("sync_retry_synced_but_readback_fails_shows_refresh_required_and_never_claims_completion", async () => {
  const scene = await bootForms({ listItems: [ syncItemF(105, "资料甲", "applied", "failed", { view: { attempts: 1, error: { code: "index_failed", message: "索引同步失败，可稍后重试。" } } }) ] });
  click(q(syncCard(scene, 105), '[data-retry-sync="105"]')); const retryReq = pendingOne(scene, "/api/reorg/retry_sync");
  retryReq.resolve(retrySuccessRespF(105, 2)); await flush(3); const verifyReq = pendingOne(scene, "/api/reorg/sync_status"); deepEq(verifyReq.body, { account: 1, room: 11, changeset_id: 105 }, "重试成功回执后必须单独回读核对真实同步状态");
  eq(q(syncCard(scene, 105), "[data-sync-box]").dataset.syncStatus, "failed", "核对完成前不把重试回执的 synced 当作已核实结果");
  verifyReq.reject(httpError(503, { ok: false, error: "同步状态暂时无法核对，请稍后刷新。", code: "index_unavailable", changeset_id: 105 })); await flush(4);
  const card = syncCard(scene, 105), box = q(card, "[data-sync-box]"), badge = syncBadge(scene, 105), hint = syncHint(scene, 105), statusText = scene.doc.getElementById("reorg-status").textContent;
  eq(card.getAttribute("data-world-status"), "applied", "核对失败不改变正式已应用事实"); includes(q(card, "[data-formal-status]").textContent, "正式已应用", "正式标签仍为已应用");
  excludes(box.dataset.syncStatus, "synced", "核对失败不得把索引状态记为 synced"); eq(box.dataset.syncStatus, "unknown", "核对失败显式进入待核对/待刷新状态"); includes(badge, "状态待刷新", "索引徽签显示状态待刷新而不是已同步"); excludes(badge, "已同步", "不得用 retry 的 provisional 冒充已核实成功"); for (const marker of ["刷新同步状态", "回读未完成"]) includes(hint, marker, "待刷新提示引导重新手动核对：" + marker); excludes(hint, "与检索索引一致", "核对失败不能宣称索引一致");
  eq(card.querySelector("[data-retry-sync]"), null, "provisional synced 不得重新启用重试"); eq(q(card, '[data-sync-refresh="105"]').disabled, false, "finally 清理在途后允许手动刷新核对");
  for (const forbidden of ["索引同步完成", "正式结果与检索索引一致"]) excludes(statusText, forbidden, "finally/全局状态禁止在核对失败时显示同步完成：" + forbidden); includes(statusText, "待刷新", "全局状态明确提示同步状态待刷新"); excludes(statusText, "同步完成", "全局状态不得含同步完成结论"); eq(scene.doc.getElementById("reorg-error").hidden, true, "核对失败用状态提示而非审批/编辑器错误");
  eq(callsTo(scene, "/api/reorg/retry_sync").length, 1, "仅一次服务端允许的手动重试"); eq(callsTo(scene, "/api/reorg/sync_status").length, 1, "核对只尝试一次，禁止自动轮询"); eq(callsTo(scene, "/api/reorg/list").length, 1, "不偷偷用列表或审批替代核对");
  // 之后显式手动刷新核对成功，才允许展示已同步。
  click(q(syncCard(scene, 105), '[data-sync-refresh="105"]')); const recover = pendingOne(scene, "/api/reorg/sync_status"); recover.resolve(syncStatusRespF(105, "applied", "synced", { attempts: 2 })); await flush(4);
  includes(syncBadge(scene, 105), "已同步", "用户手动重新核对成功后才显示已同步"); includes(syncHint(scene, 105), "一致", "已核实回执可提示一致"); eq(syncCard(scene, 105).querySelector("[data-retry-sync]"), null, "已核实同步无重试按钮"); eq(callsTo(scene, "/api/reorg/sync_status").length, 2, "仅失败核对一次加用户手动核对一次，无后台轮询");
});

// ── 同题试查辅助 ──
function trialCaseF(question, change, beforeTargets, afterTargets, beforeAll, afterAll) { const gained = afterTargets.filter(x => !beforeTargets.includes(x)); const lost = beforeTargets.filter(x => !afterTargets.includes(x)); return { question, change, before_object_ids: beforeAll || beforeTargets.slice(), after_object_ids: afterAll || afterTargets.slice(), target_before: beforeTargets.slice(), target_after: afterTargets.slice(), gained_targets: gained, lost_targets: lost }; }
function trialResultF(status, over) {
  over = over || {}; let cases;
  if (over.cases) cases = over.cases;
  else if (status === "benefited") cases = [ trialCaseF("交接流程怎么走", "improved", [], [301], [401, 402], [401, 402, 301]) ];
  else if (status === "no_benefit") cases = [ trialCaseF("交接流程怎么走", "unchanged", [301], [301], [301, 402], [301, 403]) ];
  else if (status === "mixed") cases = [ trialCaseF("第一问：知识怎么查", "improved", [], [301], [401, 402], [401, 402, 301]), trialCaseF("第二问：交接怎么查", "regressed", [302], [], [302, 404], [404]), trialCaseF("第三问：排班怎么查", "mixed", [303], [301], [303, 405], [301, 405]) ];
  else if (status === "regressed") cases = [ trialCaseF("交接排班怎么查", "regressed", [301], [], [301, 402], [402]) ];
  else cases = [];
  const questions = over.questions || (cases.length ? cases.map(c => c.question) : ["交接流程怎么走"]);
  const counted = { improved: 0, regressed: 0, mixed: 0, unchanged: 0 }; cases.forEach(c => { if (Object.prototype.hasOwnProperty.call(counted, c.change)) counted[c.change] += 1; });
  const targets = over.target_object_ids || Array.from(new Set(cases.reduce((all, c) => all.concat(c.target_before, c.target_after), [])));
  const executed = status !== "not_scored";
  const passed = ["benefited", "no_benefit", "mixed", "regressed"].includes(status) ? status === "benefited" : null;
  const reasons = { benefited: "至少一题新选中了目标对象，且没有题目丢失原已选中的目标。", no_benefit: "已执行同题前后对照，但目标对象入选情况没有改善。", mixed: "既有题目改善，也有题目退步或得失并存，请人工核对。", regressed: "有题目丢失了原先选中的目标对象，请人工核对。", failed: "隔离副本索引同步未成功，未评分。", not_scored: "没有可评分的重组后目标对象，未评分。" };
  const codes = { benefited: "target_gain", no_benefit: "no_target_gain", mixed: "mixed", regressed: "target_loss", failed: "trial_index_sync_failed", not_scored: "no_scoring_targets" };
  const base = { status, executed, passed, reason: reasons[status], reason_code: codes[status], method: "在独立临时 world/index 副本上试应用同一重组计划并同步派生索引；同一问题分别在改动前、后运行普通本地检索，只比较重组后仍有效的目标对象是否进入召回候选，不验证回答质量或事实正确性。", questions: questions.slice(), target_object_ids: targets.slice(), summary: { scored: cases.length, ...counted }, cases, before: null, after: null };
  const extra = Object.assign({}, over); delete extra.cases; delete extra.questions; delete extra.target_object_ids; return Object.assign(base, extra);
}
function trialInputEl(scene) { return scene.doc.getElementById("reorg-trial-questions"); }
function trialRunEl(scene) { return scene.doc.getElementById("reorg-trial-run"); }
function trialResultEl(scene) { return scene.doc.getElementById("reorg-trial-result"); }
function trialErrEl(scene) { return scene.doc.getElementById("reorg-trial-error"); }
function trialStatusText(scene) { return scene.doc.getElementById("reorg-trial-status").textContent; }
async function runExplicitTrial(scene, questions, result) { setInput(trialInputEl(scene), questions); click(trialRunEl(scene)); const req = pendingOne(scene, "/api/reorg/trial"); if (result) { req.resolve(result); await flush(4); } return req; }

scenario("trial_explicit_button_validates_question_lines_and_posts_current_plan_scope_without_targets", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("试查计划"); setInput(scene.doc.getElementById("reorg-plan"), planText);
  const ta = trialInputEl(scene), run = trialRunEl(scene), err = trialErrEl(scene);
  click(run); await flush(2); eq(err.hidden, false, "未输入问题点显式按钮给出内联校验"); includes(err.textContent, "至少", "提示至少输入一个试查问题"); includes(err.textContent, "每行", "提示每行一个问题的格式"); eq(callsTo(scene, "/api/reorg/trial").length, 0, "空问题不得 POST trial");
  setInput(ta, Array.from({ length: 13 }, (_, i) => "问题" + (i + 1)).join("\n")); click(run); await flush(2); eq(err.hidden, false, "超过12条内联拒绝"); includes(err.textContent, "12", "错误说明最多12条"); eq(callsTo(scene, "/api/reorg/trial").length, 0, "超过条数上限不发请求");
  setInput(ta, "正常问题\n" + "字".repeat(1001)); click(run); await flush(2); eq(err.hidden, false, "单条超1000字内联拒绝"); includes(err.textContent, "1000", "错误说明单条上限1000字"); includes(err.textContent, "第 2 条", "指出超限的是第几条"); eq(callsTo(scene, "/api/reorg/trial").length, 0, "超长问题不发请求");
  setInput(ta, "重复问题\n另一个问题\n  重复问题  "); click(run); await flush(2); eq(err.hidden, false, "去空白后重复问题内联拒绝"); includes(err.textContent, "重复", "提示试查问题不能重复"); eq(callsTo(scene, "/api/reorg/trial").length, 0, "重复问题不发请求");
  // 恰好1000字（按字符计）应允许；空行忽略、首尾空白归一。
  const longQ = "字".repeat(1000); const expected = ["交接流程怎么走", "含表情😀的问题", longQ]; setInput(ta, "\n  交接流程怎么走  \n\n含表情😀的问题\n" + longQ + "\n");
  click(run); const req = pendingOne(scene, "/api/reorg/trial"); deepEq(req.body, { account: 1, room: 11, plan: JSON.parse(planText), questions: expected }, "显式 POST trial 只传当前范围、当前计划和逐行问题，评估目标由服务端推导"); eq(Object.prototype.hasOwnProperty.call(req.body, "target_object_ids"), false, "不手写/提交评估目标编号"); eq(Object.prototype.hasOwnProperty.call(req.body, "targets"), false, "不发送 targets 字段"); includes(req.body.questions[1], "😀", "非 ASCII 问题原样传递"); eq(Array.from(req.body.questions[2]).length, 1000, "边界1000字问题可发送（按字符计数）"); eq(err.hidden, true, "开始有效请求时清除旧校验错误"); eq(run.disabled, true, "试查在途按钮禁用"); includes(run.textContent, "正在", "按钮反馈正在试查");
  click(run); await flush(3); eq(callsTo(scene, "/api/reorg/trial").length, 1, "试查按钮双击/重复触发只发一次 POST trial");
  const benefited = trialResultF("benefited", { questions: expected, cases: [ trialCaseF(expected[0], "improved", [], [301], [401, 402], [401, 402, 301]), trialCaseF(expected[1], "unchanged", [], [], [403, 404], [403, 404]), trialCaseF(expected[2], "unchanged", [], [], [405], [405]) ] }); req.resolve(benefited); await flush(4);
  const box = trialResultEl(scene); eq(box.hidden, false, "显式试查成功显示结果区"); eq(box.dataset.trialStatus, "benefited", "结果区按服务端 status 标记 benefited"); includes(box.textContent, "有收益", "benefited 显示为有收益"); includes(box.textContent, "不是模型评分", "解释仅本地对象入选不是模型评分"); eq(run.disabled, false, "完成后按钮恢复可用"); includes(run.textContent, "运行同题试查", "按钮恢复普通中文标签"); eq(scene.doc.getElementById("reorg-plan").value, planText, "试查不改写当前计划输入"); eq(callsTo(scene, "/api/reorg/trial").length, 1, "一次显式点击只请求一次，不自动轮询或自动重试");
});

scenario("trial_status_matrix_shows_all_six_outcomes_with_per_question_before_after_changes", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("状态矩阵")); setInput(trialInputEl(scene), "第一问\n第二问\n第三问");
  const expectedLabels = { benefited: ["有收益", "目标对象入选改善"], no_benefit: ["未见收益", "没有改善"], mixed: ["结果混合"], regressed: ["有退步"], failed: ["试查未完成", "未评分"], not_scored: ["未评分"] };
  for (const status of ["benefited", "no_benefit", "mixed", "regressed", "failed", "not_scored"]) {
    const result = trialResultF(status); const beforeCalls = callsTo(scene, "/api/reorg/trial").length; click(trialRunEl(scene)); const req = pendingOne(scene, "/api/reorg/trial"); eq(callsTo(scene, "/api/reorg/trial").length, beforeCalls + 1, "每种状态都由用户显式点击触发：" + status); req.resolve(result); await flush(4);
    const box = trialResultEl(scene), txt = box.textContent; eq(box.hidden, false, status + " 结果显示"); eq(box.dataset.trialStatus, status, "data-trial-status 保留服务端 status：" + status); for (const marker of expectedLabels[status]) includes(txt, marker, status + " 中文标签包含 " + marker); includes(txt, "不是模型评分", status + " 始终解释不是模型评分"); includes(txt, "本地", status + " 解释仅本地对象入选"); includes(txt, "隔离", status + " 说明隔离副本试查");
    if (["benefited", "no_benefit", "mixed", "regressed"].includes(status)) {
      const rows = box.querySelectorAll("[data-trial-case]"); eq(rows.length, result.cases.length, status + " 列出每题前后对照");
      result.cases.forEach((c, i) => { const row = rows[i]; includes(row.textContent, c.question, status + " 第" + (i + 1) + "题回显问题原文"); includes(row.textContent, "试查前", "列出试查前命中"); includes(row.textContent, "试查后", "列出试查后命中"); eq(row.dataset.trialChange, c.change, "每题 data-trial-change 取服务端 change"); eq(row.dataset.trialBeforeHits, String(c.target_before.length), "试查前目标命中数"); eq(row.dataset.trialAfterHits, String(c.target_after.length), "试查后目标命中数"); eq(row.dataset.trialGained, String(c.gained_targets.length), "新增命中数"); eq(row.dataset.trialLost, String(c.lost_targets.length), "丢失命中数"); eq(row.dataset.trialBeforeCandidates, String(c.before_object_ids.length), "试查前候选总数"); eq(row.dataset.trialAfterCandidates, String(c.after_object_ids.length), "试查后候选总数"); const changeLabels = { improved: "有改善", regressed: "有退步", mixed: "有得有失", unchanged: "没有变化" }; includes(row.textContent, changeLabels[c.change], "每题变化中文标签"); });
    } else { eq(box.querySelectorAll("[data-trial-case]").length, 0, status + " 不伪造逐题计分"); includes(txt, result.reason, status + " 安全显示服务端原因"); }
  }
  excludes(trialResultEl(scene).textContent, "模型评分较高", "未把本地检索对照标成模型得分"); eq(callsTo(scene, "/api/reorg/trial").length, 6, "矩阵六次显式点击恰好六次请求，无后台轮询");
});

scenario("trial_success_binds_plan_and_questions_save_and_submit_carry_verified_questions_and_echo_actual_server_trial", async () => {
  const scene = await bootForms({ objects: objectsPage([]) }); const planText = simplePlanText("试查携带稿"); setInput(scene.doc.getElementById("reorg-plan"), planText); const qs = ["交接流程怎么走", "交接排班怎么查"];
  await runExplicitTrial(scene, qs.join("\n"), trialResultF("benefited", { questions: qs, cases: [trialCaseF(qs[0], "improved", [], [301], [401, 402], [401, 402, 301]), trialCaseF(qs[1], "unchanged", [302], [302], [302, 403], [302, 403])] })); eq(trialResultEl(scene).dataset.trialStatus, "benefited", "前置：显式试查成功并绑定当前稿");
  click(scene.doc.getElementById("reorg-save")); const saveReq = pendingOne(scene, "/api/reorg/save"); deepEq(saveReq.body, { account: 1, room: 11, plan: JSON.parse(planText), questions: qs }, "有已核实试查时保存草稿携带当前计划、范围和已核实的问题指令，不手填目标"); eq(Object.prototype.hasOwnProperty.call(saveReq.body, "target_object_ids"), false, "保存不携带评估目标编号");
  // 服务端保存时实际重跑：回显实际 no_benefit，而不是照抄本地 benefited。
  const actualSaved = trialResultF("no_benefit", { questions: qs, cases: [trialCaseF(qs[0], "unchanged", [301], [301], [301, 401], [301, 401]), trialCaseF(qs[1], "unchanged", [302], [302], [302, 402], [302, 403])] });
  const savedPreview = { ok: true, ready: true, summary: { objects_created: 1, objects_archived: 0, objects_updated: 0 }, warnings: [], conflicts: [], impact: {}, trial: actualSaved };
  saveReq.resolve({ created: true, draft_id: 88, changeset_id: 88, revision: 1, status: "draft", plan_digest: "save-pd", preview: savedPreview }); await flush(4); pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); await flush(3);
  const receipt = receiptSummary(scene); eq(receipt.hidden, false, "保存草稿回执可见"); const trialBlock = q(receipt, "[data-trial-result]"); eq(trialBlock.dataset.trialStatus, "no_benefit", "保存回执回显服务端实际 trial 状态 no_benefit，而非本地旧 benefited"); includes(trialBlock.textContent, "未见收益", "回执按实际 trial 显示未见收益"); includes(trialBlock.textContent, qs[0], "回执列出服务端实际试查问题"); includes(trialBlock.textContent, "试查前", "回执列出实际逐题前后命中"); includes(trialBlock.textContent, "不是模型评分", "回执保留本地对象入选说明"); deepEq(JSON.parse(receiptRaw(scene).textContent).preview.trial, actualSaved, "原始保存回执保留完整实际 trial"); excludes(trialBlock.textContent, "有收益：目标对象入选改善", "回执不把旧本地 benefited 当服务端实际结果");
  eq(trialResultEl(scene).dataset.trialStatus, "no_benefit", "独立试查区同步回显服务端保存时的实际结果"); includes(trialStatusText(scene), "服务端实际", "试查状态标明来自服务端实际回显");
  // 实际 no_benefit 仍是有执行、有计分的试查，问题绑定持续到送审；送审载荷带 questions。
  eq(scene.doc.getElementById("reorg-submit").disabled, false, "保存回执 ready 且绑定当前稿后允许送审"); click(scene.doc.getElementById("reorg-submit")); const submitReq = pendingOne(scene, "/api/reorg/submit_draft"); deepEq(submitReq.body, { account: 1, room: 11, draft_id: 88, expected_revision: 1, questions: qs }, "送审允许并实际携带已核实的问题指令，无目标编号"); eq(Object.prototype.hasOwnProperty.call(submitReq.body, "target_object_ids"), false, "送审不携带评估目标编号");
  const actualSubmitted = trialResultF("mixed", { questions: qs, cases: [trialCaseF(qs[0], "improved", [], [301], [401, 402], [401, 402, 301]), trialCaseF(qs[1], "regressed", [302], [], [302, 404], [404])] });
  const submitResp = { created: true, proposal_id: 295, changeset_id: 295, review_status: "pending", preview: { ready: true, summary: { objects_created: 1, objects_archived: 0, objects_updated: 1 }, warnings: [], conflicts: [], impact: {}, trial: actualSubmitted } }; submitReq.resolve(submitResp); await flush(4); for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [], schema_ready: true }); await flush(3);
  const submitReceipt = receiptSummary(scene); eq(submitReceipt.dataset.receiptKind, "submit", "送审回执重绘"); const submitTrial = q(submitReceipt, "[data-trial-result]"); eq(submitTrial.dataset.trialStatus, "mixed", "送审回执回显服务端实际 trial 状态 mixed"); includes(submitTrial.textContent, "结果混合", "送审回执显示结果混合中文标签"); for (const marker of ["有改善", "有退步", "试查前", "试查后", "不是模型评分"]) includes(submitTrial.textContent, marker, "送审实际试查回显包含 " + marker); deepEq(JSON.parse(receiptRaw(scene).textContent).preview.trial, actualSubmitted, "送审原始回执保留实际 trial 全量");
  eq(trialResultEl(scene).dataset.trialStatus, "mixed", "独立试查区回显送审时实际服务端结果"); includes(trialStatusText(scene), "送审", "独立区标明结果已随送审回显且绑定结束");
  // 送审后原稿已消费：再次保存不得复用旧试查指令。无试查必须保持旧载荷。
  click(scene.doc.getElementById("reorg-save")); const again = pendingOne(scene, "/api/reorg/save"); eq(Object.prototype.hasOwnProperty.call(again.body, "questions"), false, "送审后新建草稿不得错交旧试查问题"); eq(Object.prototype.hasOwnProperty.call(again.body, "trial"), false, "无有效绑定不带 trial 指令对象"); deepEq(Object.keys(again.body).sort(), ["account", "plan", "room"], "无试查保存载荷保持旧形状"); again.resolve({ created: true, draft_id: 89, changeset_id: 89, revision: 1, status: "draft", preview: { ready: true, summary: {}, warnings: [], conflicts: [], impact: {}, trial: { status: "not_run", executed: false, passed: null, reason: "not_requested" } } }); await flush(4); pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); await flush();
  eq(callsTo(scene, "/api/reorg/trial").length, 1, "只有最初一次显式试查；保存/送审由后端 hooks 回显，不额外轮询"); eq(callsTo(scene, "/api/reorg/save").length, 2, "保存回执携带一次，送审后新建保存保持无试查"); eq(callsTo(scene, "/api/reorg/preview").length, 0, "本流程未额外调用普通预览");
});

function minimalSaveResp(id, previewOver) { return Object.assign({ created: true, draft_id: id, changeset_id: id, revision: 1, status: "draft", preview: Object.assign({ ok: true, ready: true, summary: {}, warnings: [], conflicts: [], impact: {} }, previewOver || {}) }); }
async function assertSaveHasNoTrial(scene, id, over) { click(scene.doc.getElementById("reorg-save")); const req = pendingOne(scene, "/api/reorg/save"); eq(Object.prototype.hasOwnProperty.call(req.body, "questions"), false, "失效后的保存不得携带旧试查问题"); eq(Object.prototype.hasOwnProperty.call(req.body, "target_object_ids"), false, "保存始终不携带目标编号"); req.resolve(minimalSaveResp(id, over)); await flush(4); for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [], schema_ready: true }); await flush(3); return req; }
scenario("trial_verified_binding_invalidates_immediately_on_plan_edit_question_edit_scope_switch_and_conflict", async () => {
  // 1) 改稿：文本变化立即清除结果与绑定。
  let scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("修改前")); await runExplicitTrial(scene, "第一问", trialResultF("benefited")); eq(trialResultEl(scene).dataset.trialStatus, "benefited", "改稿前已有成功试查");
  setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("修改后")); await flush(); eq(trialResultEl(scene).hidden, true, "改稿立即隐藏旧试查结果"); eq(trialResultEl(scene).textContent.trim(), "", "改稿清空旧结果文本"); includes(trialStatusText(scene), "失效", "改稿提示原试查失效"); includes(trialStatusText(scene), "重新", "提示需要重新试查"); let req = await assertSaveHasNoTrial(scene, 311); deepEq(req.body.plan, JSON.parse(simplePlanText("修改后")), "保存的是新稿且不带旧试查");
  // 2) 改题：问题输入变化立即失效，不改动计划。
  scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("题目绑定")); await runExplicitTrial(scene, "原问题", trialResultF("benefited", { questions: ["原问题"], cases: [trialCaseF("原问题", "improved", [], [301], [301], [301, 302])] })); eq(trialResultEl(scene).hidden, false, "改题前有成功试查");
  setInput(trialInputEl(scene), "原问题\n新的追问"); await flush(); eq(trialResultEl(scene).hidden, true, "改题立即隐藏旧试查结果"); includes(trialStatusText(scene), "问题", "提示问题已修改"); includes(trialStatusText(scene), "失效", "提示旧试查失效"); req = await assertSaveHasNoTrial(scene, 312); deepEq(req.body.questions, undefined, "改题后保存不携带旧问题指令"); eq(scene.doc.getElementById("reorg-plan").value, simplePlanText("题目绑定"), "改题失效不篡改计划输入");
  // 3) 换群：清空旧群结果与问题输入，不能带到新范围。
  scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("甲群稿")); await runExplicitTrial(scene, "甲群问题", trialResultF("benefited")); eq(trialResultEl(scene).hidden, false, "换群前甲群有试查结果");
  setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(4); let lb = pendingOne(scene, "/api/reorg/list"); lb.resolve({ items: [], schema_ready: true }); let ob = pendingOne(scene, "/api/reorg/objects"); ob.resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [], total: 0, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush(4);
  eq(trialResultEl(scene).hidden, true, "换群清空旧群试查结果"); eq(trialInputEl(scene).value, "", "换群清空旧群问题输入，避免误交"); eq(trialErrEl(scene).hidden, true, "换群清掉旧校验错误"); excludes(trialStatusText(scene), "已绑定", "换群不沿用旧群已绑定结论"); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("乙群新稿")); req = await assertSaveHasNoTrial(scene, 313); deepEq({ account: req.body.account, room: req.body.room }, { account: 2, room: 22 }, "换群后保存属于新范围且不带旧范围试查");
  // 4) 预览返回冲突：未改稿也立刻让旧的已核实试查失效，保存不再携带。
  scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("冲突失效稿")); await runExplicitTrial(scene, "冲突前问题", trialResultF("benefited")); eq(trialResultEl(scene).dataset.trialStatus, "benefited", "冲突前绑定有效");
  click(scene.doc.getElementById("reorg-preview")); const pv = pendingOne(scene, "/api/reorg/preview"); pv.resolve({ ok: true, ready: false, summary: { objects_created: 0, objects_archived: 0, objects_updated: 0, blocking_conflicts: 1 }, warnings: [], conflicts: [{ code: "field_conflict", message: "字段冲突，需要先处理" }], impact: {} }); await flush(4);
  eq(trialResultEl(scene).hidden, true, "预览出现冲突立即隐藏旧试查结果"); includes(trialStatusText(scene), "冲突", "提示因冲突而失效"); includes(trialStatusText(scene), "重新", "提示处理冲突后重跑试查"); req = await assertSaveHasNoTrial(scene, 314, { ready: false, conflicts: [{ code: "field_conflict", message: "草稿预览仍有冲突" }] }); eq(Object.prototype.hasOwnProperty.call(req.body, "questions"), false, "冲突后保存不携带先前已验证问题");
});

scenario("trial_double_click_and_late_success_or_failure_after_plan_question_or_scope_change_are_ignored", async () => {
  // a) 双击防重；在途改稿后旧成功回执不得重显或重新绑定。
  let scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("迟到成功前稿")); setInput(trialInputEl(scene), "迟早成功的问题"); const run = trialRunEl(scene); click(run); click(run); await flush(2); eq(callsTo(scene, "/api/reorg/trial").length, 1, "双击只发一次显式 trial 请求"); const lateSuccess = pendingOne(scene, "/api/reorg/trial"); eq(run.disabled, true, "在途时按钮禁用");
  setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("改稿后的新计划")); await flush(); eq(run.disabled, false, "改稿使在途旧试查失效并恢复按钮"); includes(trialStatusText(scene), "失效", "改稿提示旧试查失效"); lateSuccess.resolve(trialResultF("benefited")); await flush(4); eq(trialResultEl(scene).hidden, true, "改稿后的迟到试查成功不得显示结果"); eq(trialResultEl(scene).textContent.trim(), "", "迟到成功不写旧结果"); includes(trialStatusText(scene), "失效", "迟到成功不覆盖失效提示"); await assertSaveHasNoTrial(scene, 321);
  // b) 在途改题后迟到故障不得写错误、不得覆盖提示或绑定。
  scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("迟到故障稿")); setInput(trialInputEl(scene), "原来的问题"); click(trialRunEl(scene)); const lateFailure = pendingOne(scene, "/api/reorg/trial"); setInput(trialInputEl(scene), "改过的问题"); await flush(); const afterQuestionEdit = trialStatusText(scene); includes(afterQuestionEdit, "失效", "改题后进入失效状态"); lateFailure.reject(httpError(503, { error: "旧试查迟到故障-不应显示", code: "trial_failed" })); await flush(4); eq(trialResultEl(scene).hidden, true, "迟到故障不显示旧结果"); eq(trialErrEl(scene).hidden, true, "改题后迟到试查故障不写内联错误"); eq(trialStatusText(scene), afterQuestionEdit, "迟到故障不覆盖改题失效提示"); eq(scene.doc.getElementById("reorg-error").hidden, true, "迟到试查故障不写全局错误"); eq(scene.doc.getElementById("reorg-plan").value, simplePlanText("迟到故障稿"), "迟到故障保留当前计划输入"); eq(trialInputEl(scene).value, "改过的问题", "迟到故障保留当前问题输入"); await assertSaveHasNoTrial(scene, 322);
  // c) A→B→A 后旧 A 请求才成功：新 A 不显示/不绑定旧结果，保存仍无试查。
  scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("甲群原稿")); setInput(trialInputEl(scene), "甲群原问题"); click(trialRunEl(scene)); const oldA = pendingOne(scene, "/api/reorg/trial"); eq(oldA.body.room, 11, "旧请求属于甲群");
  setSelect(scene.doc.getElementById("reorg-scope"), "1"); await flush(4); pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); pendingOne(scene, "/api/reorg/objects").resolve({ ok: true, account_scope_id: 2, group_scope_id: 22, items: [], total: 0, page: 1, page_size: 2, pages: 1, more: false, next_page: null }); await flush(4); eq(trialInputEl(scene).value, "", "切到乙群清空甲群问题");
  setSelect(scene.doc.getElementById("reorg-scope"), "0"); await flush(4); pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); pendingOne(scene, "/api/reorg/objects").resolve(objectsPage([])); await flush(4); eq(trialInputEl(scene).value, "", "A→B→A 后旧 A 问题输入不复活"); eq(trialResultEl(scene).hidden, true, "A→B→A 后无旧结果"); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("甲群重新进入的新稿")); click(scene.doc.getElementById("reorg-save")); const saveA = pendingOne(scene, "/api/reorg/save"); eq(Object.prototype.hasOwnProperty.call(saveA.body, "questions"), false, "A→B→A 新稿保存不带旧 A 试查"); eq(saveA.body.room, 11, "保存回到甲群范围");
  oldA.resolve(trialResultF("benefited")); await flush(4); eq(trialResultEl(scene).hidden, true, "旧 A 迟到成功不得在重新进入甲群后显示或绑定"); eq(trialInputEl(scene).value, "", "旧 A 迟到成功不得回填问题"); excludes(trialResultEl(scene).textContent, "有收益", "旧 A 迟到成功不得显示旧群收益结论"); saveA.resolve(minimalSaveResp(323)); await flush(4); for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [], schema_ready: true }); await flush(3); eq(callsTo(scene, "/api/reorg/trial").length, 1, "整个迟到守卫只发最初一次显式试查，无自动重试或轮询");
});

scenario("trial_failed_and_not_scored_are_visible_but_do_not_authorize_carry", async () => {
  for (const status of ["failed", "not_scored"]) {
    const scene = await bootForms({ objects: objectsPage([]) }); setInput(scene.doc.getElementById("reorg-plan"), simplePlanText("未核实-" + status)); const req = await runExplicitTrial(scene, "未完成的问题", trialResultF(status)); const box = trialResultEl(scene); eq(box.hidden, false, status + " 也显示真实结果"); eq(box.dataset.trialStatus, status, "未被当作成功计分状态：" + status); includes(box.textContent, status === "failed" ? "试查未完成" : "未评分", "未核实结果给对应中文标签"); eq(trialStatusText(scene).includes("不会") || trialStatusText(scene).includes("不"), true, "状态明确问题不会自动随保存送审携带");
    click(scene.doc.getElementById("reorg-save")); const save = pendingOne(scene, "/api/reorg/save"); eq(Object.prototype.hasOwnProperty.call(save.body, "questions"), false, status + " 不得绑定/携带问题指令"); eq(Object.prototype.hasOwnProperty.call(save.body, "target_object_ids"), false, "未核实结果不携带目标"); save.resolve(minimalSaveResp(status === "failed" ? 331 : 332, { trial: trialResultF("not_run") })); await flush(4); pendingOne(scene, "/api/reorg/list").resolve({ items: [], schema_ready: true }); await flush(3);
  }
});

scenario("trial_loaded_saved_draft_restores_verified_questions_and_carries_them_to_submit", async () => {
  const scene = await bootForms({ listItems: [{ id: 51, status: "draft", revision: 2, title: "已保存试查稿" }], objects: objectsPage([]) });
  click(scene.doc.querySelector('[data-load="51"]')); const getReq = pendingOne(scene, "/api/reorg/get"); const qs = ["草稿问题一", "草稿问题二"]; const serverTrial = trialResultF("benefited", { questions: qs, cases: [trialCaseF(qs[0], "improved", [], [301], [401], [401, 301]), trialCaseF(qs[1], "unchanged", [302], [302], [302], [302])] });
  getReq.resolve({ id: 51, changeset_id: 51, status: "draft", revision: 2, plan: JSON.parse(simplePlanText("已保存试查稿")), preview: { ok: true, ready: true, summary: { objects_created: 1, objects_archived: 0, objects_updated: 0 }, warnings: [], conflicts: [], impact: {}, trial: serverTrial } }); await flush(4);
  eq(trialInputEl(scene).value, qs.join("\n"), "载入草稿恢复服务端保存的已核实问题文本"); eq(trialResultEl(scene).hidden, false, "载入草稿显示实际服务端 trial"); eq(trialResultEl(scene).dataset.trialStatus, "benefited", "恢复的试查状态取草稿实际回执"); includes(trialResultEl(scene).textContent, qs[0], "恢复结果列出保存时的问题"); includes(trialResultEl(scene).textContent, "不是模型评分", "恢复结果保留本地对象入选说明");
  const draftReceipt = receiptSummary(scene); eq(draftReceipt.dataset.receiptKind, "draft", "载入回执为草稿预览摘要"); eq(q(draftReceipt, "[data-trial-result]").dataset.trialStatus, "benefited", "草稿回执同时回显实际 trial"); includes(trialStatusText(scene), "恢复", "独立试查区提示已恢复绑定");
  eq(scene.doc.getElementById("reorg-submit").disabled, false, "已保存且预览通过的草稿可送审"); click(scene.doc.getElementById("reorg-submit")); const sub = pendingOne(scene, "/api/reorg/submit_draft"); deepEq(sub.body, { account: 1, room: 11, draft_id: 51, expected_revision: 2, questions: qs }, "载入草稿后送审携带恢复的已核实问题指令");
  sub.resolve({ created: true, proposal_id: 296, changeset_id: 296, review_status: "pending", preview: { ready: true, summary: {}, warnings: [], conflicts: [], impact: {}, trial: serverTrial } }); await flush(4); for (const r of pendingCalls(scene, "/api/reorg/list")) r.resolve({ items: [], schema_ready: true }); await flush(3); eq(q(receiptSummary(scene), "[data-trial-result]").dataset.trialStatus, "benefited", "送审回显实际 trial"); eq(callsTo(scene, "/api/reorg/trial").length, 0, "恢复已保存草稿试查不自动重新 POST trial");
});

// ───────────────────────── 场景运行器 ─────────────────────────
async function main() {
  const requested = process.argv.slice(2);
  if (requested.length === 1 && requested[0] === "--list") { for (const name of Object.keys(scenarios)) console.log(name); return; }
  const names = requested.length ? requested : Object.keys(scenarios); let failed = 0;
  for (const name of names) {
    if (!scenarios[name]) { console.error("未知场景：" + name); process.exitCode = 2; return; }
    try { await scenarios[name](); console.log("ok - " + name); }
    catch (err) { failed++; console.log("not ok - " + name); const lines = err && err.stack ? String(err.stack).split("\n") : [String(err)]; console.log(lines.slice(0, err instanceof AssertionFailure ? 5 : 10).map(x => "    " + x).join("\n")); }
  }
  if (failed) { console.log(failed + " failed, " + (names.length - failed) + " passed"); process.exitCode = 1; } else console.log(names.length + " passed, 0 failed");
}
process.on("unhandledRejection", err => { console.error("unhandledRejection: " + (err && err.stack || err)); process.exitCode = 1; });
main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
