"use strict";
// R6/F07 内部功能页记忆工作稿逐项预览与人工送审行为回归：在最小模拟 DOM 中运行真实 admin/static/internal.js。
// 只合成替身；不连接服务、真实库、浏览器或外网。AdminUI.api 由可控延迟的 Promise 替身驱动。
// 用法：node tests/admin/memory_review_ui.js [--list] [场景名...]

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..", "..");
const STATIC_DIR = path.join(ROOT, "src", "wxbot_studio", "admin", "static");
const SOURCE = fs.readFileSync(path.join(STATIC_DIR, "internal.js"), "utf8");
const TEMPLATE_TEXT = fs.readFileSync(path.join(ROOT, "src", "wxbot_studio", "admin", "templates", "internal.html"), "utf8");

function templateContent() {
  const open = "{% block content %}";
  const close = "{% endblock %}";
  const start = TEMPLATE_TEXT.indexOf(open);
  const end = TEMPLATE_TEXT.indexOf(close, start + open.length);
  if (start < 0 || end < 0) throw new Error("internal.html 缺少 content 区块");
  return TEMPLATE_TEXT.slice(start + open.length, end).replace(/\{\{[^}]*\}\}/g, "v-test").replace(/\{%[^%]*%\}/g, "");
}
// base.html 提供的外壳控件（仅测试脚本读取的节点）。
const CHROME_HTML = '<div id="harness-chrome"><select id="scope"></select><span id="group-name"></span><span id="owner"></span><span id="mobile-group"></span></div>';
const PAGE_HTML = CHROME_HTML + templateContent();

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
// ───────────────────────── 行为场景基础 ─────────────────────────
FakeElement.prototype.reset = function () {
  for (const el of descendants(this)) {
    if (el.tagName === "INPUT") { el._value = undefined; el._checked = undefined; el.removeAttribute("checked"); }
    else if (el.tagName === "TEXTAREA") { el._value = undefined; }
    else if (el.tagName === "SELECT") { el._unmatched = false; for (const o of el.options) o._selected = false; }
  }
};
const NOW = 1_765_000_000_000;
const TOKEN0 = "mrv1:" + "a".repeat(64);
const TOKEN1 = "mrv1:" + "b".repeat(64);
const TOKEN2 = "mrv1:" + "c".repeat(64);
const TOKEN3 = "mrv1:" + "d".repeat(64);
const SCOPE_A = { account: 1, owner: "示例助手测试账号甲", room: 11, name: "合成测试群甲一" };
const SCOPE_B = { account: 2, owner: "测试账号乙", room: 22, name: "合成测试群乙一" };

function makeStorage(initial) {
  const map = new Map(Object.entries(initial || {}));
  return { getItem(k) { return map.has(String(k)) ? map.get(String(k)) : null; }, setItem(k, v) { map.set(String(k), String(v)); }, removeItem(k) { map.delete(String(k)); }, clear() { map.clear(); } };
}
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
      resolve(value) { if (rec.settled) throw new Error("替身重复 resolve：" + url); rec.settled = true; resolveFn(value); },
      reject(err) { if (rec.settled) throw new Error("替身重复 reject：" + url); rec.settled = true; rejectFn(err); },
    };
    calls.push(rec);
    return promise;
  }
  return { api, calls };
}
function httpError(status, payload) { const err = new Error("HTTP " + status); err.status = status; err.payload = payload || {}; return err; }
async function flush(rounds) { const n = rounds || 12; for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); }
function callsBy(scene, action) { return scene.calls.filter(c => c.path === "/api/internal/" + action); }
function pendingBy(scene, action) { return callsBy(scene, action).filter(c => !c.settled); }
function pendingOne(scene, action) {
  const list = pendingBy(scene, action);
  if (list.length !== 1) throw new AssertionFailure("期望恰有 1 个在途 /api/internal/" + action + "，实际 " + list.length + "；全部调用：" + fmt(scene.calls.map(c => ({ path: c.path, settled: c.settled, body: c.body }))));
  return list[0];
}
function click(el) { if (!el) throw new AssertionFailure("要点击的元素不存在"); return el.dispatchEvent({ type: "click", bubbles: true, cancelable: true }); }
function setInput(el, value) { if (!el) throw new AssertionFailure("要编辑的元素不存在"); el.value = String(value); el.dispatchEvent({ type: "input", bubbles: true }); }
function setSelect(el, value) { if (!el) throw new AssertionFailure("要切换的控件不存在"); el.value = String(value); el.dispatchEvent({ type: "change", bubbles: true }); }
function setChecked(el, value) { if (!el) throw new AssertionFailure("缺少复选框"); el.checked = !!value; el.dispatchEvent({ type: "change", bubbles: true }); }
function submitForm(form) {
  if (!form) throw new AssertionFailure("缺少要提交的表单");
  const ev = { type: "submit", bubbles: true, cancelable: true, defaultPrevented: false, target: form, preventDefault() { this.defaultPrevented = true; } };
  form.dispatchEvent(ev);
}
function supersedeReason(scene) {
  const form = scene.doc.querySelector("form[data-memory-supersede]");
  assert(form, "缺少覆盖表单 form[data-memory-supersede]");
  const reason = form.querySelector("[data-supersede-reason]");
  assert(reason, "缺少覆盖原因输入");
  return reason;
}
function byId(scene, id) { const el = scene.doc.getElementById(id); assert(el, "缺少元素 #" + id); return el; }
function textOf(scene, id) { return byId(scene, id).textContent; }
function countCalls(scene, action) { return callsBy(scene, action).length; }

// ───────────────────────── 合成服务端回执夹具（与 data_internal 安全投影同形） ─────────────────────────
function policyValue() {
  return { enabled: false, rooms: [], per_turn: 2, daily: 20, timeout_ms: 5000, cache_minutes: 15, max_query_chars: 40, allowed_topics: [], denied_terms: [], expires_at: 0 };
}
function policyPayload(scope) {
  return { scope: { account: scope.account, room: scope.room }, notice: "公开搜索策略默认关闭。",
    policy: { version: 0, epoch: 0, enabled: false, expired: false, today: {}, defaults: policyValue(), value: policyValue(), authorized_rooms: [{ id: scope.room, name: scope.name }], authorized_room_ids: [scope.room] } };
}
function modelPayload(scope) {
  return { scope: { account: scope.account, room: scope.room }, notice: "模型联网兜底默认关闭。",
    model: { version: 0, epoch: 0, enabled: false, value: { enabled: false, total_timeout_ms: 15000, members: [] },
      known_service_names: ["svc-api"], service_details: [{ name: "svc-api", enabled: true, models: ["api-model"] }], notice: "" } };
}
function workerView(overrides) {
  return Object.assign({ available: true, running: true, warning: "", errors: 0, cycles: 3, processed: 2, reconcile: { status: "ok", scanned: 5, recorded: 1, queued: 2 } }, overrides || {});
}
function memoryPayload(scope, overrides) {
  overrides = overrides || {};
  const worker = workerView(overrides.worker || {});
  const memory = {
    status: Object.assign({ revision: 1, enabled: true, paused: false, configured: true, rules: "从可靠成功回执提炼可复用知识",
      params: { temperature: 0.2, max_output_tokens: 800, context_messages: 12, max_items: 4, max_evidence: 3, judge_prompt: "", draft_prompt: "" },
      chains: { judge: [{ provider: "svc-api", model: "api-model", timeout_ms: 20000 }], draft: [{ provider: "svc-api", model: "api-model", timeout_ms: 20000 }] },
      signature: "sig-synthetic-1", counts: { failed: 1 }, draft_count: 1, pending_review: 1 }, overrides.status || {}),
    jobs: overrides.jobs || [{ event_id: "mse_event_a_1", turn_id: 100, status: "failed", reason: "synthetic_failure", attempts: 1, last_error: "synthetic_error", draft_id: "", created_ms: NOW - 3000, updated_ms: NOW - 2000 }],
    drafts: overrides.drafts || [{ id: "mdr_a_draft", event_id: "mse_event_a_1", turn_id: 100, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 2500, updated_ms: NOW - 1500, item_count: 2 }],
    events: overrides.events || [{ event_id: "mse_event_a_1", turn_id: 100, completed_ms: NOW - 4000, version: 1, part_count: 1, trace_id: "trace-synthetic", created_ms: NOW - 4000 }],
    audit: overrides.audit || [{ id: 1, at_ms: NOW - 1000, action: "draft_superseded", subject: "mdr_a_draft", detail: { reason: "合成审计" } }],
    coverage: overrides.coverage || { account_scope_id: scope.account, group_scope_id: scope.room, total_confirmed: 1, covered: 1, statuses: { failed: 1 }, drafts: { mse_event_a_1: "pending_review" } },
    service_details: overrides.service_details || [{ name: "svc-api", enabled: true, models: ["api-model"] }],
    known_service_names: overrides.known_service_names || ["svc-api"],
    worker,
    model_runtime: Object.assign({ adapter_connected: worker.available === true && worker.running === true, measured_probe: false,
      label: "后台记忆工作者按已配置模型链运行；重试只重新入队，不会立即调用模型。", worker }, overrides.model_runtime || {}),
  };
  return { scope: { account: scope.account, room: scope.room }, memory };
}
function linkedItem(index, over) {
  return Object.assign({ index, submitted: false, proposal_id: null, review_status: null, approved: false, reviewed_at: null, review_note: "", review_url: null }, over || {});
}
function reviewSource(sender, quote, ts) { return { sender_name: sender, quote, ts_ms: ts }; }
function previewSource(sender, quote, ts) { return { sender, quote, ts_ms: ts }; }
function draftItem0() {
  return { action: "create_object", kind: "meme", target: null, fields: { term: "小林整理群精华", meaning: "每周三负责整理群精华" },
    evidence: ["uid-1"], reason: "群内有明确约定，日后可复用。", positives: ["小林整理群精华", "每周三负责整理群精华"], negatives: ["火星天气怎么样"],
    sources: [reviewSource("小A", "小林每周三负责整理群精华，资料放到群公告里。", NOW - 1000)] };
}
function draftItem1() {
  return { action: "create_object", kind: "meme", target: null, fields: { term: "周三资料群公告", meaning: "资料放群公告" },
    evidence: ["uid-2"], reason: "固定资料位置。", positives: ["周三资料群公告"], negatives: ["火星天气怎么样"],
    sources: [reviewSource("小B", "群公告写明：每周三负责整理群精华，资料放群公告。", NOW - 800)] };
}
function memoryDraftPayload(overrides) {
  overrides = overrides || {};
  const base = {
    draft: { id: "mdr_a_draft", revision: 1, status: "pending_review", created_ms: NOW - 2500, updated_ms: NOW - 1500 },
    content: { format: "memory-review-draft-v1", status: "pending_review", scope: "room_only", requires_human: true, auto_governance: false,
      items: [draftItem0(), draftItem1()] },
    review_items: [draftItem0(), draftItem1()],
    items: [linkedItem(0), linkedItem(1, { submitted: true, proposal_id: 42, review_status: "pending", review_url: "/inbox/42" })],
    notice: "只读工作稿，逐项关联状态以 world 当前审批结果为准；查看不会送审；逐项预览、明确确认才生成待审提案，批准另在收件箱进行。",
    submitted_count: 1, pending_count: 1, approved_count: 0,
  };
  return Object.assign(base, overrides);
}
function previewItem(over) {
  return Object.assign({ index: 0, total: 2, action: "create_object", kind: "meme", target: null, title: "小林整理群精华",
    before: {}, after: { term: "小林整理群精华", meaning: "每周三负责整理群精华" }, reason: "群内有明确约定，日后可复用。",
    positives: ["小林整理群精华", "每周三负责整理群精华"], negatives: ["火星天气怎么样"],
    sources: [previewSource("小A", "小林每周三负责整理群精华，资料放到群公告里。", NOW - 1000)] }, over || {});
}
function trialUnavailable() { return { status: "unavailable", summary: "隔离试查暂时不可用，本次未评分。", method: "", before_ms: NOW, cases: [] }; }
function trialOk() {
  return { status: "ok", summary: "隔离试查完成：2 个正例均新增命中，1 个反例未误入。", method: "isolated_copy_trial", before_ms: NOW,
    cases: [
      { text: "小林整理群精华", positive: true, before: false, after: true, change: "新增命中", note: "正例改善" },
      { text: "每周三负责整理群精华", positive: true, before: false, after: true, change: "新增命中", note: "" },
      { text: "火星天气怎么样", positive: false, before: false, after: false, change: "无变化", note: "反例未误入" },
    ] };
}
function previewPayload(overrides) {
  overrides = overrides || {};
  const ready = overrides.review_ready === undefined ? true : overrides.review_ready;
  const trial = overrides.trial || (ready ? trialOk() : trialUnavailable());
  const item = overrides.item || previewItem();
  const token = overrides.preview_token || (ready ? TOKEN0 : TOKEN1);
  const base = {
    status: "ok", scope: { account: 1, room: 11 }, draft: { id: "mdr_a_draft", revision: 1, status: "pending_review" },
    display: { scope: { account: 1, room: 11 }, draft: { id: "mdr_a_draft", revision: 1, status: "pending_review" }, item, trial },
    item, trial, review_ready: ready,
    review_reason: ready ? "" : "隔离试查未评分（状态：unavailable），不能作为已核对送审依据，本次仅可查看。隔离试查暂时不可用，本次未评分。",
    preview_token: token,
    notice: ready ? "只读治理预览，已做隔离正反例试查；未送审、未批准、未写入正式库或工作库。" : "隔离试查未评分，本次仅可查看，不能作为已核对送审依据；未送审、未批准、未写入正式库或工作库。",
  };
  return Object.assign(base, overrides, { trial, item });
}
function submitPayload(overrides) {
  overrides = overrides || {};
  const base = {
    status: "ok", scope: { account: 1, room: 11 }, draft: { id: "mdr_a_draft", revision: 1, status: "pending_review" },
    item: { index: 0, total: 2 }, proposal_id: 77, review_status: "pending", approved: false,
    created: true, duplicate: false, review_url: "/inbox/77",
    items: [
      linkedItem(0, { submitted: true, proposal_id: 77, review_status: "pending", review_url: "/inbox/77" }),
      linkedItem(1, { submitted: true, proposal_id: 42, review_status: "pending", review_url: "/inbox/42" }),
    ],
    submitted_count: 2, pending_count: 2, approved_count: 0,
    notice: "已生成待审提案，等待人工在收件箱核对批准；未写入正式对象。",
  };
  return Object.assign(base, overrides);
}
function approvedReplayPayload() {
  return submitPayload({ proposal_id: 77, review_status: "approved", approved: true, created: false, duplicate: true, review_url: "/inbox/77",
    items: [linkedItem(0, { submitted: true, proposal_id: 77, review_status: "approved", approved: true, reviewed_at: "2026-12-21T01:00:00Z", review_note: "人工核对后批准", review_url: "/inbox/77" }),
      linkedItem(1, { submitted: true, proposal_id: 42, review_status: "pending", review_url: "/inbox/42" })],
    submitted_count: 2, pending_count: 1, approved_count: 1,
    notice: "该条已有对应提案，未重复创建；审批结果由收件箱人工操作决定。" });
}

function createInternalScene(options) {
  options = options || {};
  const doc = new FakeDocument(PAGE_HTML); doc.readyState = "complete";
  const { api, calls } = makeApi();
  const storage = makeStorage({});
  const confirms = [], replaced = [], scopeCalls = [], toasts = [];
  let confirmResult = options.confirm === undefined ? true : options.confirm;
  const AdminUI = { api, setScope(account, room) { scopeCalls.push({ account, room }); } };
  const window = { AdminUI, confirm(question) { confirms.push(String(question)); return typeof confirmResult === "function" ? !!confirmResult(question) : !!confirmResult; } };
  const StudioConsole = {
    $: sel => doc.querySelector(sel),
    $$: sel => doc.querySelectorAll(sel),
    esc: value => String(value == null ? "" : value).replace(/[&<>"']/g, s => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[s])),
    date: value => { if (value == null || value === "") return "时间未记录"; const d = new Date(value); if (Number.isNaN(+d)) return "时间未记录"; return d.toLocaleString("sv-SE", { timeZone: "Asia/Shanghai", hour12: false }).slice(0, 19); },
    toast(message) { const el = doc.querySelector(".console-toast"); toasts.push(String(message)); if (el) { el.textContent = String(message); el.hidden = false; } },
  };
  window.StudioConsole = StudioConsole;
  const sandbox = { window, AdminUI, StudioConsole, document: doc, localStorage: storage, location: { search: options.search || "" },
    history: { replaceState(_state, _title, url) { replaced.push(url); } }, confirm: window.confirm, console, setTimeout: () => 0, clearTimeout: () => {}, setImmediate, URLSearchParams, Promise };
  const context = vm.createContext(sandbox);
  vm.runInContext(SOURCE, context, { filename: "internal.js" });
  return { doc, calls, storage, confirms, replaced, scopeCalls, toasts, window, context,
    setConfirm(fn) { confirmResult = fn; }, scopes: [] };
}

async function resolveScopeViews(scene, scope, options) {
  options = options || {};
  pendingOne(scene, "policy_view").resolve(options.policy || policyPayload(scope));
  pendingOne(scene, "model_view").resolve(options.model || modelPayload(scope));
  const memory = typeof options.memory === "function" ? options.memory(scope) : (options.memory || memoryPayload(scope));
  pendingOne(scene, "memory_view").resolve(memory);
  await flush();
}
async function bootScene(options) {
  options = options || {};
  const scene = createInternalScene(options);
  await flush(2);
  const scopes = options.scopes || [SCOPE_A, SCOPE_B];
  scene.scopes = scopes;
  const progs = pendingBy(scene, "programs_view");
  if (progs.length) progs[0].resolve({ programs: [], isolation: { blocked: true, can_run_temp_script: false, verdict: "blocked", blocker_code: "isolation_unverified", statement: "当前环境阻塞，不执行任意临时脚本。", checks: [], platform: "test", probed_at: "" }, note: "" });
  pendingOne(scene, "open").resolve({ scopes });
  await flush();
  if (scopes.length) await resolveScopeViews(scene, scopes[0], options);
  return scene;
}
async function openReader(scene, draftId, payload) {
  const btn = scene.doc.querySelector('[data-memory-draft-view="' + draftId + '"]');
  assert(btn, "缺少只读查看按钮：" + draftId);
  click(btn);
  const req = pendingOne(scene, "memory_draft");
  const cur = scene.scopeCalls.length ? scene.scopeCalls[scene.scopeCalls.length - 1] : scene.scopes[0];
  eq(JSON.stringify(req.body), JSON.stringify({ account: cur.account, room: cur.room, draft_id: draftId }), "只读查看只传账号、群与稿件 ID");
  req.resolve(payload || memoryDraftPayload());
  await flush();
  return req;
}
async function requestPreview(scene, itemIndex, payload) {
  const btn = scene.doc.querySelector('[data-memory-review-item="' + itemIndex + '"]');
  assert(btn, "缺少逐项预览按钮 item=" + itemIndex + "；条目区=" + String(byId(scene, "memory-draft-items").innerHTML).slice(0, 700));
  click(btn);
  const req = pendingOne(scene, "memory_review_preview");
  if (payload) req.resolve(payload);
  await flush();
  return req;
}

const scenarios = {};
function scenario(name, fn) { scenarios[name] = fn; }


scenario("runtime_note_reports_actual_worker_state_and_separate_usage", async () => {
  const running = await bootScene({ memory: (scope) => memoryPayload(scope, { worker: workerView({ running: true, warning: "", errors: 0, cycles: 3, processed: 2 }) }) });
  assert(!byId(running, "internal-work").hidden, "页面应加载完成");
  const note = textOf(running, "memory-runtime-note");
  includes(note, "后台记忆工作者：运行中", "说明实际运行中");
  includes(textOf(running, "memory-worker-state"), "后台运行中", "徽标显示实际运行中");
  includes(note, "独立用量说明", "单独说明用量口径");
  includes(note, "不会直接调用模型", "说明本页操作不直接调模型");
  includes(note, "不估算、不补零", "不虚构用量计数");
  includes(note, "未做实测", "连通性实测与启停分开");
  includes(note, "已处理 2 条", "显示有限诊断计数");
  for (const stale of ["待后台适配", "尚未接入", "当前管理台不调用真实模型", "调用适配器待后台接入"]) excludes(note, stale, "运行说明不得保留失实旧文案");
  includes(textOf(running, "memory-state"), "已启用", "设置启用状态仍正常显示");

  const stopped = await bootScene({ memory: (scope) => memoryPayload(scope, { worker: workerView({ running: false, warning: "memory_worker_cycle_failed", errors: 2, cycles: 5, processed: 4, reconcile: { status: "ok", scanned: 5, recorded: 1, queued: 2 } }) }) });
  const stoppedNote = textOf(stopped, "memory-runtime-note");
  includes(stoppedNote, "已提供但当前未运行", "可用但未运行要如实显示");
  includes(textOf(stopped, "memory-worker-state"), "后台未运行", "徽标提示未运行");
  includes(stoppedNote, "警告 memory_worker_cycle_failed", "显示有限诊断警告代码");
  includes(stoppedNote, "累计错误 2 次", "显示错误计数");
  includes(stoppedNote, "已循环 5 次", "显示循环计数");
  includes(stoppedNote, "已处理 4 条", "显示处理计数");
  includes(stoppedNote, "启动/周期补偿扫描", "显示补偿扫描诊断");
  includes(stoppedNote, "已扫 5", "显示扫描数");
  includes(stoppedNote, "已记录 1", "显示记录数");
  includes(stoppedNote, "已入队 2", "显示入队数");
  includes(stoppedNote, "独立用量说明", "未运行时仍有独立用量说明");
  excludes(stoppedNote, "后台记忆工作者：运行中", "未运行不得显示运行中");

  const missing = await bootScene({ memory: (scope) => { const p = memoryPayload(scope); delete p.memory.worker; return p; } });
  const missingNote = textOf(missing, "memory-runtime-note");
  includes(missingNote, "后台记忆工作者：状态未返回", "缺少 worker 时不得推断运行中");
  includes(textOf(missing, "memory-worker-state"), "后台状态未返回", "徽标不猜测");
  includes(missingNote, "独立用量说明", "仍独立说明用量");
  assert(missingNote.indexOf("后台记忆工作者：运行中") < 0, "缺状态不得声称运行中");

  const unavailable = await bootScene({ memory: (scope) => memoryPayload(scope, { worker: { available: false, running: false, warning: "worker_unavailable", errors: 0, cycles: 0, processed: 0, reconcile: {} }, model_runtime: { adapter_connected: true, measured_probe: false } }) });
  const unavailableNote = textOf(unavailable, "memory-runtime-note");
  includes(unavailableNote, "当前进程未提供（不可用）", "不可用要明确提示");
  includes(textOf(unavailable, "memory-worker-state"), "后台未提供", "徽标显示未提供");
  excludes(unavailableNote, "后台记忆工作者：运行中", "不可用不得显示运行中");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("preview_escapes_server_text_and_does_not_inject_markup", async () => {
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft", memoryDraftPayload({ notice: "提示 <img src=x onerror=alert(1)> 仍按文本显示" }));
  includes(textOf(scene, "memory-draft-notice"), "<img src=x onerror=alert(1)>", "服务端提示按字面显示");
  eq(byId(scene, "memory-draft-notice").querySelectorAll("img").length, 0, "不注入服务端提示中的标签");
  await requestPreview(scene, 0, null);
  const evil = previewPayload({ item: previewItem({ title: "<script>alert(1)</script>", reason: "理由 <b>粗体</b>", sources: [previewSource("<i>小A</i>", "<img src=x onerror=alert(1)>", NOW)] }) });
  pendingOne(scene, "memory_review_preview").resolve(evil);
  await flush();
  const result = byId(scene, "memory-review-result");
  eq(result.querySelectorAll("script, img, i, b").length, 0, "预览内容只以转义文本显示，不创建服务端文本中的元素");
  includes(result.textContent, "<script>alert(1)</script>", "标题按字面显示");
  includes(result.textContent, "<img src=x onerror=alert(1)>", "来源摘录按字面显示");
  includes(textOf(scene, "memory-review-heading"), "<script>alert(1)</script>", "标题区以 textContent 展示原文");
  includes(textOf(scene, "memory-review-confirm-text"), "<script>alert(1)</script>", "确认文案同样按文本展示");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("superseded_corrupt_or_missing_items_never_fake_links_and_save_supersede_close_reader", async () => {
  const sw = await bootScene({ memory: (scope) => memoryPayload(scope, { drafts: [{ id: "mdr_old", event_id: "mse_event_a_1", turn_id: 100, revision: 1, status: "superseded", supersedes: "", reason: "人工覆盖", created_ms: NOW - 9000, updated_ms: NOW - 100, item_count: 2 }] }) });
  await openReader(sw, "mdr_old", memoryDraftPayload({ draft: { id: "mdr_old", revision: 1, status: "superseded", created_ms: NOW - 9000, updated_ms: NOW - 100 }, submitted_count: 0, pending_count: 0, approved_count: 0, items: [linkedItem(0), linkedItem(1)],
    content: { format: "memory-review-draft-v1", status: "superseded", scope: "room_only", requires_human: true, auto_governance: false, superseded_reason: "人工覆盖", items: [draftItem0(), draftItem1()] } }));
  eq(byId(sw, "memory-draft-reader").hidden, false, "已覆盖工作稿仍可只读查看");
  includes(textOf(sw, "memory-draft-notice"), "查看不会送审", "只读说明保留");
  includes(textOf(sw, "memory-draft-items"), "不是待人工核对状态", "明确已覆盖稿不能预览送审");
  const pv = sw.doc.querySelector('[data-memory-review-item="0"]');
  assert(pv && pv.disabled === true, "已覆盖稿逐项预览按钮禁用");
  click(pv);
  await flush(2);
  eq(countCalls(sw, "memory_review_preview"), 0, "已覆盖稿点击不发起预览");
  includes(textOf(sw, "memory-draft-meta"), "状态：已覆盖", "状态如实显示已覆盖");

  const bad = await bootScene();
  click(bad.doc.querySelector('[data-memory-draft-view="mdr_a_draft"]'));
  await flush(2);
  pendingOne(bad, "memory_draft").reject(httpError(409, { error: "工作稿内容损坏，无法核对关联状态。", code: "draft_invalid" }));
  await flush();
  includes(textOf(bad, "memory-error"), "工作稿内容损坏，无法核对关联状态。", "损坏稿显示服务端错误");
  eq(textOf(bad, "memory-draft-pre"), "读取失败。", "只读区不显示坏数据");
  eq(byId(bad, "memory-draft-items").querySelectorAll("[data-memory-review-item]").length, 0, "损坏稿不生成预览按钮");
  includes(textOf(bad, "memory-draft-items"), "未取得逐项关联状态", "明确未取得关联状态");
  eq(byId(bad, "memory-review-panel").hidden, true, "损坏稿不打开预览");
  eq(byId(bad, "memory-draft-meta").textContent, "", "损坏稿不显示关联统计");

  const none = await bootScene();
  await openReader(none, "mdr_a_draft", memoryDraftPayload({ items: [], submitted_count: 0, pending_count: 0, approved_count: 0 }));
  includes(textOf(none, "memory-draft-items"), "服务端未返回逐项关联状态", "没有逐项结果时如实提示");
  eq(byId(none, "memory-draft-items").querySelectorAll("[data-memory-review-item]").length, 0, "没有逐项关联结果时不提供送审入口");
  includes(textOf(none, "memory-draft-meta"), "已关联提案 0 条", "计数取服务端返回的 0");

  const m = await bootScene();
  await openReader(m, "mdr_a_draft");
  await requestPreview(m, 0, null);
  const oldPrev = pendingOne(m, "memory_review_preview");
  submitForm(byId(m, "memory-form"));
  await flush(3);
  const saveReq = pendingOne(m, "memory_save");
  saveReq.resolve({ memory: memoryPayload(SCOPE_A).memory, notice: "已保存。" });
  await flush();
  eq(byId(m, "memory-draft-reader").hidden, true, "保存设置后关闭旧只读稿与旧预览");
  oldPrev.resolve(previewPayload());
  await flush();
  eq(byId(m, "memory-review-panel").hidden, true, "保存后迟到旧预览不污染");
  eq(byId(m, "memory-draft-reader").hidden, true, "保存后迟到旧预览不重开只读稿");

  await openReader(m, "mdr_a_draft");
  const form = m.doc.querySelector("form[data-memory-supersede]");
  assert(form, "缺少覆盖表单");
  const rta = form.querySelector("[data-supersede-reason]");
  setInput(rta, "人工核对后覆盖：合成原因");
  await requestPreview(m, 0, null);
  pendingOne(m, "memory_review_preview").resolve(previewPayload());
  await flush();
  submitForm(form);
  await flush(3);
  const supReq = pendingOne(m, "memory_supersede");
  eq(supReq.body.reason, "人工核对后覆盖：合成原因", "覆盖原因照常发送");
  supReq.resolve({ superseded: true, memory: memoryPayload(SCOPE_A).memory, notice: "原稿已覆盖。" });
  await flush();
  eq(byId(m, "memory-draft-reader").hidden, true, "覆盖成功后关闭旧只读稿与旧预览");
  includes(textOf(m, "memory-message"), "原稿已覆盖", "覆盖成功提示保留");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("close_reload_and_edit_block_late_preview_and_submit_results", async () => {
  const e = await bootScene();
  await openReader(e, "mdr_a_draft");
  await requestPreview(e, 0, null);
  const pendingPrev = pendingOne(e, "memory_review_preview");
  click(byId(e, "memory-draft-close"));
  await flush(2);
  eq(byId(e, "memory-draft-reader").hidden, true, "关闭只读稿隐藏");
  eq(byId(e, "memory-review-panel").hidden, true, "关闭时清空预览面板");
  eq(textOf(e, "memory-draft-pre"), "", "关闭时清空原始数据");
  eq(byId(e, "memory-draft-items").querySelectorAll("[data-memory-review-item]").length, 0, "关闭时清空条目");
  pendingPrev.resolve(previewPayload());
  await flush();
  eq(byId(e, "memory-review-panel").hidden, true, "关闭后迟到预览不重现");
  eq(byId(e, "memory-draft-reader").hidden, true, "关闭后迟到预览不重开只读稿");
  eq(textOf(e, "memory-review-result"), "", "关闭后迟到预览不写入结果");

  await openReader(e, "mdr_a_draft");
  await requestPreview(e, 0, null);
  pendingOne(e, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(e, "memory-review-confirm"), true);
  click(byId(e, "memory-review-submit"));
  await flush(2);
  const lateOk = pendingOne(e, "memory_review_submit");
  click(byId(e, "memory-draft-close"));
  await flush(2);
  const m0 = textOf(e, "memory-message");
  const t0 = e.toasts.length;
  lateOk.resolve(submitPayload());
  await flush();
  eq(textOf(e, "memory-message"), m0, "关闭后迟到成功不改消息");
  eq(e.toasts.length, t0, "关闭后迟到成功不弹 toast");
  eq(byId(e, "memory-draft-reader").hidden, true, "关闭后迟到成功不重开只读稿");
  eq(textOf(e, "memory-review-outcome"), "", "关闭后迟到成功不写结果");

  await openReader(e, "mdr_a_draft");
  await requestPreview(e, 0, null);
  pendingOne(e, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(e, "memory-review-confirm"), true);
  click(byId(e, "memory-review-submit"));
  await flush(2);
  const lateBad = pendingOne(e, "memory_review_submit");
  click(byId(e, "memory-draft-close"));
  await flush(2);
  lateBad.reject(httpError(409, { error: "预览后工作稿、证据、上下文或目标版本已变化，请重新预览。", code: "preview_stale" }));
  await flush();
  eq(textOf(e, "memory-error"), "", "关闭后迟到冲突不写错误提示");
  eq(textOf(e, "memory-review-outcome"), "", "关闭后迟到冲突不写结果");

  await openReader(e, "mdr_a_draft");
  await requestPreview(e, 0, null);
  const lateOnReload = pendingOne(e, "memory_review_preview");
  click(byId(e, "memory-reload"));
  await flush(3);
  pendingOne(e, "memory_view").resolve(memoryPayload(SCOPE_A, { status: { rules: "服务端重新读取的规则" } }));
  await flush();
  eq(byId(e, "memory-draft-reader").hidden, true, "重载关闭旧只读稿");
  eq(byId(e, "memory-review-panel").hidden, true, "重载清空旧预览");
  eq(byId(e, "memory-rules").value, "服务端重新读取的规则", "重载读取服务端最新设置");
  lateOnReload.resolve(previewPayload());
  await flush();
  eq(byId(e, "memory-review-panel").hidden, true, "重载后迟到预览不打开面板");
  eq(textOf(e, "memory-review-result"), "", "重载后迟到预览内容不显示");
  eq(byId(e, "memory-draft-reader").hidden, true, "重载后迟到预览不重开只读稿");

  const f = await bootScene();
  await openReader(f, "mdr_a_draft");
  await requestPreview(f, 0, null);
  const lateOnEdit = pendingOne(f, "memory_review_preview");
  setInput(byId(f, "memory-rules"), "编辑时旧预览还在途，输入必须保留");
  lateOnEdit.resolve(previewPayload());
  await flush();
  eq(byId(f, "memory-review-panel").hidden, true, "编辑后迟到预览不打开面板");
  eq(textOf(f, "memory-review-result"), "", "编辑后迟到预览不写入 ");
  eq(byId(f, "memory-rules").value, "编辑时旧预览还在途，输入必须保留", "编辑后迟到预览不清空用户输入");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("scope_switch_and_draft_switch_block_late_preview_and_submit", async () => {
  const a = await bootScene();
  await openReader(a, "mdr_a_draft");
  await requestPreview(a, 0, null);
  const latePreview = pendingOne(a, "memory_review_preview");
  setSelect(byId(a, "scope"), "1");
  await flush(3);
  await resolveScopeViews(a, SCOPE_B, { memory: (scope) => memoryPayload(scope, { jobs: [], events: [], audit: [], drafts: [{ id: "mdr_b_draft", event_id: "mse_b", turn_id: 200, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 100, updated_ms: NOW - 100, item_count: 1 }], status: { revision: 2, enabled: true, paused: false, configured: true }, coverage: { total_confirmed: 2, covered: 2 } }) });
  eq(a.scopeCalls[a.scopeCalls.length - 1].room, 22, "已切换到群 B");
  eq(byId(a, "memory-draft-reader").hidden, true, "切群关闭旧只读稿");
  eq(byId(a, "memory-review-panel").hidden, true, "切群隐藏旧预览");
  latePreview.resolve(previewPayload());
  await flush();
  eq(byId(a, "memory-review-result").textContent, "", "旧群迟到预览不写入新群");
  eq(byId(a, "memory-review-panel").hidden, true, "旧群迟到预览不打开面板");
  eq(byId(a, "memory-draft-title").textContent, "只读工作稿与证据来源", "旧群标题不残留");
  includes(textOf(a, "memory-drafts"), "mdr_b_draft", "列表显示新群稿件");
  eq(textOf(a, "memory-draft-items"), "", "旧群条目不残留");

  const b = await bootScene();
  await openReader(b, "mdr_a_draft");
  await requestPreview(b, 0, null);
  pendingOne(b, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(b, "memory-review-confirm"), true);
  click(byId(b, "memory-review-submit"));
  await flush(2);
  const lateSubmit = pendingOne(b, "memory_review_submit");
  setSelect(byId(b, "scope"), "1");
  await flush(3);
  await resolveScopeViews(b, SCOPE_B, { memory: (scope) => memoryPayload(scope, { jobs: [], events: [], audit: [], drafts: [], status: { revision: 2, enabled: true, paused: false, configured: true }, coverage: { total_confirmed: 0, covered: 0 } }) });
  const beforeMsg = textOf(b, "memory-message");
  const beforeOutcome = textOf(b, "memory-review-outcome");
  const beforeToasts = b.toasts.length;
  lateSubmit.resolve(submitPayload());
  await flush();
  eq(textOf(b, "memory-message"), beforeMsg, "切群后旧群送审迟到成功不改消息");
  eq(b.toasts.length, beforeToasts, "切群后旧群迟到成功不弹 toast");
  eq(textOf(b, "memory-review-outcome"), beforeOutcome, "迟到成功不写入结果区");
  eq(byId(b, "memory-review-panel").hidden, true, "迟到成功不打开旧预览面板");
  eq(byId(b, "memory-draft-reader").hidden, true, "迟到成功不重新打开只读稿");
  includes(textOf(b, "memory-drafts"), "尚无记忆工作稿", "新群列表未受影响");
  eq(textOf(b, "memory-message"), "", "新群不显示旧群成功提示");

  const twoDrafts = [
    { id: "mdr_a_draft", event_id: "mse_event_a_1", turn_id: 100, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 2500, updated_ms: NOW - 1500, item_count: 2 },
    { id: "mdr_a_second", event_id: "mse_event_a_2", turn_id: 101, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 500, updated_ms: NOW - 400, item_count: 2 },
  ];
  const c = await bootScene({ memory: (scope) => memoryPayload(scope, { drafts: twoDrafts }) });
  await openReader(c, "mdr_a_draft");
  await requestPreview(c, 0, null);
  const oldPreview = pendingOne(c, "memory_review_preview");
  await openReader(c, "mdr_a_second", memoryDraftPayload({ draft: { id: "mdr_a_second", revision: 1, status: "pending_review", created_ms: NOW - 500, updated_ms: NOW - 400 } }));
  oldPreview.resolve(previewPayload());
  await flush();
  eq(byId(c, "memory-review-panel").hidden, true, "换稿后旧稿迟到预览不打开面板");
  eq(byId(c, "memory-review-result").textContent, "", "换稿后旧稿迟到预览不写入");
  includes(textOf(c, "memory-draft-title"), "mdr_a_second", "仍显示新稿标题");
  eq(countCalls(c, "memory_review_preview"), 1, "换稿后不自动重发旧稿预览");
  await requestPreview(c, 0, null);
  const secondPreview = pendingOne(c, "memory_review_preview");
  eq(JSON.stringify(secondPreview.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_second", item_index: 0 }), "新稿预览携带新稿 ID 与条目");
  secondPreview.resolve(previewPayload({ preview_token: TOKEN2, draft: { id: "mdr_a_second", revision: 1, status: "pending_review" } }));
  await flush();
  setChecked(byId(c, "memory-review-confirm"), true);
  click(byId(c, "memory-review-submit"));
  await flush(2);
  const oldSubmit = pendingOne(c, "memory_review_submit");
  eq(oldSubmit.body.draft_id, "mdr_a_second", "送审绑定新稿 ID");
  await openReader(c, "mdr_a_draft");
  eq(byId(c, "memory-review-panel").hidden, true, "再次换稿隐藏旧稿送审预览");
  eq(byId(c, "memory-review-confirm").checked, false, "换稿清空旧确认");
  const errBefore = textOf(c, "memory-error");
  oldSubmit.reject(httpError(409, { error: "预览后工作稿、证据、上下文或目标版本已变化，请重新预览。", code: "preview_stale" }));
  await flush();
  eq(textOf(c, "memory-error"), errBefore, "换稿后旧稿迟到冲突不写错误提示");
  eq(textOf(c, "memory-review-outcome"), "", "迟到冲突不写结果区");
  eq(byId(c, "memory-review-panel").hidden, true, "迟到冲突不重开面板");
  includes(textOf(c, "memory-draft-title"), "mdr_a_draft", "标题保持刚打开的稿件");
  eq(textOf(c, "memory-message"), "", "迟到冲突不产生成功消息");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("edits_invalidate_preview_and_nonconflict_failure_keeps_confirm_for_retry", async () => {
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload());
  await flush();
  setInput(byId(scene, "memory-rules"), "编辑中的新规则");
  eq(byId(scene, "memory-review-panel").hidden, true, "编辑设置后旧预览面板隐藏");
  eq(byId(scene, "memory-review-result").textContent, "", "编辑后清空旧预览内容");
  eq(byId(scene, "memory-review-confirm").checked, false, "编辑后清空旧确认");
  eq(byId(scene, "memory-review-submit").disabled, true, "编辑后不能续用旧预览送审");
  eq(byId(scene, "memory-rules").value, "编辑中的新规则", "编辑内容保留");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload());
  await flush();
  const reason = supersedeReason(scene);
  setInput(reason, "正在填写的覆盖原因");
  eq(byId(scene, "memory-review-panel").hidden, true, "编辑覆盖原因后旧预览失效");
  eq(reason.value, "正在填写的覆盖原因", "覆盖原因输入保留");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload({ preview_token: TOKEN2 }));
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  pendingOne(scene, "memory_review_submit").reject(httpError(503, { error: "内部功能暂时无法处理，请稍后重试。", code: "internal_error" }));
  await flush();
  includes(textOf(scene, "memory-error"), "送审未完成", "非冲突失败给出提示");
  includes(textOf(scene, "memory-error"), "已保留当前输入与本次预览", "失败保留输入和预览");
  includes(textOf(scene, "memory-review-outcome"), "送审未完成", "结果区提示失败");
  eq(byId(scene, "memory-review-confirm").checked, true, "非冲突失败保留已勾选的确认输入");
  eq(byId(scene, "memory-review-submit").disabled, false, "非冲突失败后可用同一预览重试");
  includes(textOf(scene, "memory-review-result"), "变更内容", "失败不清空预览内容");
  eq(byId(scene, "memory-rules").value, "编辑中的新规则", "失败保留设置编辑");
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  const retry = pendingOne(scene, "memory_review_submit");
  eq(retry.body.preview_token, TOKEN2, "重试仍使用同一预览 token（由服务端幂等核对）");
  retry.resolve(submitPayload());
  await flush();
  includes(textOf(scene, "memory-review-outcome"), "已生成待审提案 #77", "重试成功按服务端结果展示");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("submit_conflict_discards_stale_preview_keeps_inputs_and_requires_repreview", async () => {
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  setInput(byId(scene, "memory-rules"), "用户正在编辑的新规则，不得被冲突清空");
  const reason = supersedeReason(scene);
  setInput(reason, "用户尚未保存的覆盖原因");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  const req = pendingOne(scene, "memory_review_submit");
  req.reject(httpError(409, { error: "预览后工作稿、证据、上下文或目标版本已变化，请重新预览。", code: "preview_stale" }));
  await flush();
  includes(textOf(scene, "memory-error"), "预览后工作稿、证据、上下文或目标版本已变化，请重新预览。", "显示服务端冲突说明");
  includes(textOf(scene, "memory-error"), "重新核验", "要求重新核验");
  includes(textOf(scene, "memory-error"), "已保留当前输入", "冲突说明保留输入");
  const outcome = textOf(scene, "memory-review-outcome");
  includes(outcome, "本次预览已失效，请重新核验后再送审", "冲突面板说明预览失效");
  includes(outcome, "已保留当前表单输入与已读取的条目列表", "面板说明保留输入");
  eq(byId(scene, "memory-review-actions").hidden, true, "冲突后隐藏旧确认区");
  eq(byId(scene, "memory-review-confirm").checked, false, "冲突后清空旧确认勾选");
  eq(byId(scene, "memory-review-submit").disabled, true, "冲突后旧预览不能送审");
  eq(byId(scene, "memory-rules").value, "用户正在编辑的新规则，不得被冲突清空", "冲突保留正在编辑的设置");
  eq(reason.value, "用户尚未保存的覆盖原因", "冲突保留正在编辑的覆盖原因");
  eq(byId(scene, "memory-draft-reader").hidden, false, "冲突保留只读稿与条目列表");
  includes(textOf(scene, "memory-draft-items"), "第 1 条", "条目列表仍在");
  eq(countCalls(scene, "memory_review_submit"), 1, "旧 token 冲突后不自动重试");
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  eq(countCalls(scene, "memory_review_submit"), 1, "失效预览不能再次送审");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload({ preview_token: TOKEN2 }));
  await flush();
  eq(byId(scene, "memory-review-confirm").checked, false, "重新核验后确认项重新开始未勾选");
  setChecked(byId(scene, "memory-review-confirm"), true);
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  const again = pendingOne(scene, "memory_review_submit");
  eq(JSON.stringify(again.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_draft", item_index: 0, preview_token: TOKEN2, confirm: true }), "重新核验后送审使用新预览 token");
  again.resolve(submitPayload());
  await flush();
  includes(textOf(scene, "memory-review-outcome"), "已生成待审提案 #77", "重新核验后可成功送审");
  eq(byId(scene, "memory-rules").value, "用户正在编辑的新规则，不得被冲突清空", "成功送审后仍保留未保存的设置编辑");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("unscored_trial_blocks_submit_shows_reason_and_warning_is_scored", async () => {
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  await requestPreview(scene, 0, null);
  const unscored = previewPayload({ review_ready: false, preview_token: TOKEN1, trial: trialUnavailable(),
    review_reason: "隔离试查未评分（状态：unavailable），不能作为已核对送审依据，本次仅可查看。隔离试查暂时不可用，本次未评分。",
    notice: "隔离试查未评分，本次仅可查看，不能作为已核对送审依据；未送审、未批准、未写入正式库或工作库。" });
  pendingOne(scene, "memory_review_preview").resolve(unscored);
  await flush();
  const res = textOf(scene, "memory-review-result");
  includes(res, "未评分原因：", "展示未评分原因标题");
  includes(res, "不能作为已核对送审依据", "展示服务端未评分说明");
  includes(res, "隔离试查暂时不可用，本次未评分", "展示试查摘要");
  includes(res, "未评分（试查不可用）", "试查状态显示未评分");
  includes(textOf(scene, "memory-review-ready"), "未评分", "标签显示未评分仅可查看");
  includes(res, "仅可查看", "明确仅可查看");
  eq(byId(scene, "memory-review-actions").hidden, true, "未评分隐藏确认送审区");
  const confirm = byId(scene, "memory-review-confirm");
  const submit = byId(scene, "memory-review-submit");
  eq(confirm.disabled, true, "未评分不可勾选确认");
  eq(submit.disabled, true, "未评分送审禁用");
  confirm.checked = true;
  click(submit);
  await flush(2);
  eq(countCalls(scene, "memory_review_submit"), 0, "未评分即使伪造勾选也不得送审");
  await requestPreview(scene, 0, null);
  const warn = previewPayload({ preview_token: TOKEN2, trial: Object.assign(trialOk(), { status: "warning", summary: "隔离试查完成但有提示。" }) });
  pendingOne(scene, "memory_review_preview").resolve(warn);
  await flush();
  includes(textOf(scene, "memory-review-ready"), "已核验", "warning 状态属于已评分可确认");
  includes(textOf(scene, "memory-review-result"), "已评分（有提示）", "显示 warning 状态");
  eq(byId(scene, "memory-review-actions").hidden, false, "已评分显示确认区");
  eq(byId(scene, "memory-review-confirm").disabled, false, "已评分可勾逐项确认");
  eq(byId(scene, "memory-review-confirm").checked, false, "新预览重新开始未勾选");
  eq(countCalls(scene, "memory_review_submit"), 0, "未评分期间没有产生送审请求");
});

scenario("duplicate_approved_replay_and_untrusted_links_never_claim_client_approval", async () => {
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  pendingOne(scene, "memory_review_submit").resolve(approvedReplayPayload());
  await flush();
  const outcome = textOf(scene, "memory-review-outcome");
  for (const part of ["该条已有关联提案 #77（本次未重复创建）", "当前审批状态：已批准", "该提案已由人工在收件箱批准；本页没有执行批准", "到收件箱人工核对提案 #77"]) includes(outcome, part, "重复送审回执：" + part);
  includes(textOf(scene, "memory-message"), "未重复创建", "消息说明未重复创建");
  includes(textOf(scene, "memory-message"), "已批准", "状态取服务端结果");
  const approvedRow = byId(scene, "memory-draft-items").querySelector('[data-draft-item-index="0"]');
  includes(approvedRow.textContent, "已批准", "条目列表按服务端结果更新为已批准");
  includes(approvedRow.textContent, "人工核对后批准", "展示服务端人工备注");
  includes(textOf(scene, "memory-draft-meta"), "已批准 1 条", "已批准计数取服务端");
  eq(countCalls(scene, "memory_review_submit"), 1, "重复回执后不自动再次提交");
  eq(descendants(scene.doc.body).filter(el => el.tagName === "BUTTON" && el.textContent.indexOf("批准") >= 0).length, 0, "页面始终没有直接批准按钮");

  const scene2 = await bootScene();
  await openReader(scene2, "mdr_a_draft");
  await requestPreview(scene2, 0, null);
  pendingOne(scene2, "memory_review_preview").resolve(previewPayload({ preview_token: TOKEN3 }));
  await flush();
  setChecked(byId(scene2, "memory-review-confirm"), true);
  click(byId(scene2, "memory-review-submit"));
  await flush(2);
  pendingOne(scene2, "memory_review_submit").resolve(submitPayload({ review_url: "javascript:alert(1)",
    items: [linkedItem(0, { submitted: true, proposal_id: 77, review_status: "pending", review_url: "https://evil.invalid/inbox/77" }),
      linkedItem(1, { submitted: true, proposal_id: 42, review_status: "pending", review_url: "javascript:alert(1)" })] }));
  await flush();
  eq(byId(scene2, "memory-review-outcome").querySelectorAll("a").length, 0, "非 /inbox/<数字> 的 review_url 不渲染成链接");
  includes(textOf(scene2, "memory-review-outcome"), "服务端未返回可用的收件箱链接", "缺失安全链接时如实提示");
  eq(byId(scene2, "memory-draft-items").querySelectorAll("a.internal-inbox-link").length, 0, "逐项结果中的不可信链接同样不渲染");
  excludes(textOf(scene2, "memory-draft-items") + textOf(scene2, "memory-review-outcome"), "javascript:alert", "不把脚本 URL 写入可点击文本或属性");
});


// ───────────────────────── 场景运行器 ─────────────────────────
scenario("readonly_click_preview_confirm_and_submit_use_server_item_status_and_links", async () => {
  const scene = await bootScene();
  assert(scene.doc.querySelector('[data-memory-draft-view="mdr_a_draft"]'), "工作稿列表保留只读查看按钮");
  includes(textOf(scene, "memory-drafts"), "只读查看草稿与证据", "保留原按钮文字");
  includes(textOf(scene, "memory-counts"), "已确认覆盖 1 / 1 轮", "覆盖统计保留");
  includes(textOf(scene, "memory-channel-hint"), "两阶段模型链仅可选择已登记且启用的服务", "设置表单仍渲染");
  await openReader(scene, "mdr_a_draft", memoryDraftPayload());
  eq(countCalls(scene, "memory_review_preview"), 0, "只读查看不发起预览");
  eq(countCalls(scene, "memory_review_submit"), 0, "只读查看不送审");
  eq(byId(scene, "memory-draft-reader").hidden, false, "只读查看区打开");
  eq(textOf(scene, "memory-draft-title"), "只读工作稿与证据来源 · mdr_a_draft", "只读标题保留");
  const notice = textOf(scene, "memory-draft-notice");
  for (const part of ["逐项关联状态以 world 当前审批结果为准", "查看不会送审", "逐项预览、明确确认才生成待审提案", "批准另在收件箱进行"]) includes(notice, part, "只读说明取服务端口径：" + part);
  includes(textOf(scene, "memory-draft-pre"), "小林整理群精华", "只读原始数据仍可查看");
  const meta = textOf(scene, "memory-draft-meta");
  for (const part of ["状态：待人工核对", "修订 1", "已关联提案 1 条", "待审批 1 条", "已批准 0 条"]) includes(meta, part, "稿件关联统计取服务端结果：" + part);
  const items = byId(scene, "memory-draft-items");
  assert(items.querySelector('[data-memory-review-item="0"]'), "条目 0 可逐项预览");
  assert(items.querySelector('[data-memory-review-item="1"]'), "条目 1 可逐项预览");
  const first = items.querySelector('[data-draft-item-index="0"]');
  const second = items.querySelector('[data-draft-item-index="1"]');
  includes(first.textContent, "未送审", "未关联条目显示未送审");
  eq(first.querySelectorAll("a").length, 0, "未送审条目不得显示收件箱链接");
  includes(second.textContent, "待审批", "已送审条目取服务端状态");
  includes(second.textContent, "提案 #42", "显示服务端提案编号");
  const link42 = second.querySelector("a.internal-inbox-link");
  assert(link42, "已送审条目显示服务端收件箱链接");
  eq(link42.getAttribute("href"), "/inbox/42", "收件箱链接取自服务端路径");
  includes(link42.textContent, "到收件箱人工核对", "链接明确为人工核对入口");
  eq(byId(scene, "memory-review-panel").hidden, true, "未选择条目前不显示预览");
  eq(descendants(scene.doc.body).filter(el => el.tagName === "BUTTON" && el.textContent.indexOf("批准") >= 0).length, 0, "本页不提供任何批准按钮");

  const preq = await requestPreview(scene, 0, null);
  eq(JSON.stringify(preq.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_draft", item_index: 0 }), "预览只传账号群稿件和条目序号，不传草案");
  includes(textOf(scene, "memory-review-result"), "正在核验", "请求在途显示核验中");
  eq(byId(scene, "memory-review-submit").disabled, true, "核验完成前不能送审");
  click(scene.doc.querySelector('[data-memory-review-item="0"]'));
  await flush(2);
  eq(countCalls(scene, "memory_review_preview"), 1, "预览在途不重复请求");
  preq.resolve(previewPayload());
  await flush();
  includes(textOf(scene, "memory-review-heading"), "逐项预览 · 第 1/2 条 · 小林整理群精华", "预览标题条目与序号来自服务端");
  includes(textOf(scene, "memory-review-ready"), "已核验", "已评分显示可逐项确认");
  const res = textOf(scene, "memory-review-result");
  for (const part of ["变更内容", "新建知识对象", "梗/用语", "变更前", "变更后", "小林整理群精华", "每周三负责整理群精华", "拟写理由", "群内有明确约定，日后可复用。", "来源摘录（1）", "小林每周三负责整理群精华，资料放到群公告里。", "小A", "拟议正反例", "正例", "反例", "隔离试查 · 正反例结果（不调用模型）", "已评分（通过）", "2 个正例均新增命中", "变更前：未命中", "变更后：命中", "新增命中", "正例改善", "反例未误入", "只读治理预览"]) includes(res, part, "预览应展示：" + part);
  eq(byId(scene, "memory-review-panel").hidden, false, "预览面板打开");
  const confirm = byId(scene, "memory-review-confirm");
  const submit = byId(scene, "memory-review-submit");
  eq(confirm.checked, false, "逐项确认默认不勾选");
  eq(submit.disabled, true, "未逐项确认不能送审");
  includes(textOf(scene, "memory-review-confirm-text"), "第 1/2 条「小林整理群精华」", "确认文案标明仅此一条");
  includes(textOf(scene, "memory-review-confirm-text"), "批准另在收件箱人工进行", "确认文案说明批准在收件箱");
  click(submit);
  await flush(2);
  eq(countCalls(scene, "memory_review_submit"), 0, "未勾选确认不能送审");
  setChecked(confirm, true);
  eq(submit.disabled, false, "勾选明确逐项确认后可送审");
  click(submit);
  click(submit);
  await flush(2);
  const sreq = pendingOne(scene, "memory_review_submit");
  eq(countCalls(scene, "memory_review_submit"), 1, "双击送审只发一次请求");
  eq(JSON.stringify(sreq.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_draft", item_index: 0, preview_token: TOKEN0, confirm: true }), "送审只传账号群、稿件、条目、原预览 token 与 confirm=true，不传草案");
  for (const banned of ["draft", "candidate", "content", "raw", "fields", "items"]) assert(!(banned in sreq.body), "送审载荷不得包含 " + banned);
  eq(submit.disabled, true, "送审在途禁用按钮防重");
  eq(confirm.disabled, true, "送审在途冻结确认控件");
  eq(scene.doc.querySelector('[data-memory-review-item="1"]').disabled, true, "送审在途禁用其他条目预览");
  sreq.resolve(submitPayload());
  await flush();
  const outcome = textOf(scene, "memory-review-outcome");
  for (const part of ["已生成待审提案 #77", "当前审批状态：待审批", "到收件箱人工核对提案 #77", "本页不提供直接批准", "已生成待审提案，等待人工在收件箱核对批准"]) includes(outcome, part, "送审成功回执：" + part);
  const link77 = byId(scene, "memory-review-outcome").querySelector("a.internal-inbox-link");
  assert(link77, "送审后提供收件箱人工链接");
  eq(link77.getAttribute("href"), "/inbox/77", "送审收件箱链接取自服务端 review_url");
  const msg = textOf(scene, "memory-message");
  includes(msg, "已生成待审提案 #77", "成功提示含服务端提案编号");
  includes(msg, "当前审批状态：待审批", "成功提示不冒充已批准");
  includes(scene.toasts[scene.toasts.length - 1], "已生成待审提案", "toast 提示人工核对");
  includes(textOf(scene, "memory-draft-meta"), "已关联提案 2 条", "逐项关联统计取送审响应的服务端结果");
  includes(textOf(scene, "memory-draft-meta"), "待审批 2 条", "待审批计数取服务端");
  const after0 = byId(scene, "memory-draft-items").querySelector('[data-draft-item-index="0"]');
  includes(after0.textContent, "待审批", "条目 0 关联状态更新为服务端结果");
  includes(after0.textContent, "提案 #77", "条目 0 显示新提案编号");
  eq(after0.querySelector("a.internal-inbox-link").getAttribute("href"), "/inbox/77", "更新后的链接来自服务端逐项结果");
  eq(byId(scene, "memory-review-actions").hidden, true, "本次送审后隐藏重复确认区");
  eq(confirm.checked, false, "送审成功后清空确认勾选");
  eq(submit.disabled, true, "送审成功后不可重复点击");
  click(submit);
  await flush(2);
  eq(countCalls(scene, "memory_review_submit"), 1, "成功后再次点击不重复提交");
  eq(countCalls(scene, "memory_retry"), 0, "全程未调用重试或其他写操作");
});


scenario("auth_loss_on_memory_view_clears_visible_draft_review_and_sensitive_lists", async () => {
  for (const status of [401, 403]) {
    const scene = await bootScene();
    await openReader(scene, "mdr_a_draft");
    await requestPreview(scene, 0, null);
    pendingOne(scene, "memory_review_preview").resolve(previewPayload());
    await flush();
    setChecked(byId(scene, "memory-review-confirm"), true);
    includes(textOf(scene, "memory-events"), "mse_event_a_1", "前置事件列表可见");
    includes(textOf(scene, "memory-jobs"), "mse_event_a_1", "前置任务列表可见");
    includes(textOf(scene, "memory-drafts"), "mdr_a_draft", "前置工作稿列表可见");
    includes(textOf(scene, "memory-audit"), "draft_superseded", "前置审计列表可见");
    includes(textOf(scene, "memory-draft-pre"), "小林每周三负责整理群精华，资料放到群公告里。", "前置只读原稿含原话");
    includes(textOf(scene, "memory-review-result"), "小林每周三负责整理群精华，资料放到群公告里。", "前置预览含原话");
    eq(byId(scene, "memory-review-submit").disabled, false, "前置确认后可送审");
    click(byId(scene, "memory-reload"));
    await flush(3);
    pendingOne(scene, "memory_view").reject(httpError(status, { error: "当前会话无权读取该记忆内容，请重新授权。", code: status === 401 ? "unauthenticated" : "scope_denied" }));
    await flush();
    const err = textOf(scene, "memory-error");
    includes(err, "当前会话无权读取该记忆内容，请重新授权。", "显示服务端授权错误 " + status);
    includes(err, "已清除本页显示的稿件、核对内容与原话列表", "提示已清除敏感显示 " + status);
    eq(byId(scene, "memory-draft-reader").hidden, true, "清空当前稿只读区 " + status);
    eq(textOf(scene, "memory-draft-pre"), "", "清空只读原始数据 " + status);
    eq(textOf(scene, "memory-review-result"), "", "清空核对内容 " + status);
    eq(textOf(scene, "memory-review-outcome"), "", "清空核对结果 " + status);
    eq(byId(scene, "memory-review-panel").hidden, true, "隐藏核对面板 " + status);
    eq(byId(scene, "memory-review-actions").hidden, true, "隐藏确认按钮区 " + status);
    const confirm = byId(scene, "memory-review-confirm"), submit = byId(scene, "memory-review-submit");
    eq(confirm.checked, false, "清空确认勾选 " + status);
    eq(confirm.disabled, true, "确认复选框不可用 " + status);
    eq(submit.disabled, true, "送审按钮不可用 " + status);
    eq(byId(scene, "memory-draft-items").querySelectorAll("[data-memory-review-item]").length, 0, "清空逐项预览入口 " + status);
    for (const id of ["memory-events", "memory-jobs", "memory-drafts", "memory-audit"]) eq(textOf(scene, id).trim(), "", "清空敏感列表 " + id + " " + status);
    eq(textOf(scene, "memory-counts"), "", "清空覆盖计数 " + status);
    excludes(textOf(scene, "memory-meta"), "revision", "清空状态元信息 " + status);
    includes(textOf(scene, "memory-draft-notice") + textOf(scene, "memory-draft-title"), "只读工作稿", "只读区标题复位为通用占位");
    excludes(textOf(scene, "memory-draft-notice"), "小林整理群精华", "占位不含原话 " + status);
    click(submit);
    await flush(2);
    eq(countCalls(scene, "memory_review_submit"), 0, "撤权后不保留可用的送审入口 " + status);
    eq(countCalls(scene, "memory_retry"), 0, "无权后不自动重试 " + status);
    assert(!scene.toasts.some(t => t.indexOf("待审提案") >= 0 || t.indexOf("已批准") >= 0), "无权不上报成功 " + status);
  }
});


scenario("auth_loss_on_draft_read_clears_current_draft_review_token_and_sensitive_lists", async () => {
  for (const status of [403, 401]) {
    const twoDrafts = [
      { id: "mdr_a_draft", event_id: "mse_event_a_1", turn_id: 100, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 2500, updated_ms: NOW - 1500, item_count: 2 },
      { id: "mdr_a_second", event_id: "mse_event_a_2", turn_id: 101, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 500, updated_ms: NOW - 400, item_count: 2 },
    ];
    const scene = await bootScene({ memory: (scope) => memoryPayload(scope, { drafts: twoDrafts }) });
    await openReader(scene, "mdr_a_draft");
    await requestPreview(scene, 0, null);
    pendingOne(scene, "memory_review_preview").resolve(previewPayload());
    await flush();
    setChecked(byId(scene, "memory-review-confirm"), true);
    click(scene.doc.querySelector('[data-memory-draft-view="mdr_a_second"]'));
    await flush(2);
    const req = pendingBy(scene, "memory_draft")[0];
    assert(req, "换稿读取请求应在途");
    req.reject(httpError(status, { error: "当前会话无权读取该工作稿。", code: "scope_denied" }));
    await flush();
    const err = textOf(scene, "memory-error");
    includes(err, "当前会话无权读取该工作稿。", "显示服务端授权错误 " + status);
    includes(err, "已清除本页显示的稿件、核对内容与原话列表", "提示已清除敏感显示 " + status);
    eq(byId(scene, "memory-draft-reader").hidden, true, "无权后隐藏当前稿只读区 " + status);
    eq(textOf(scene, "memory-draft-pre"), "", "清空只读原稿数据 " + status);
    eq(textOf(scene, "memory-draft-items").trim(), "", "清空当前稿条目区 " + status);
    eq(textOf(scene, "memory-draft-meta").trim(), "", "清空当前稿关联统计 " + status);
    eq(byId(scene, "memory-review-panel").hidden, true, "清空核对面板 " + status);
    eq(textOf(scene, "memory-review-result"), "", "清空核对内容 " + status);
    eq(textOf(scene, "memory-review-outcome"), "", "清空核对结果 " + status);
    eq(byId(scene, "memory-review-actions").hidden, true, "隐藏确认按钮区 " + status);
    eq(byId(scene, "memory-review-confirm").checked, false, "清空确认勾选 " + status);
    eq(byId(scene, "memory-review-submit").disabled, true, "送审不可用 " + status);
    for (const id of ["memory-events", "memory-jobs", "memory-drafts", "memory-audit"]) eq(textOf(scene, id).trim(), "", "清空敏感列表 " + id + " " + status);
    eq(textOf(scene, "memory-counts"), "", "清空覆盖计数 " + status);
    excludes(textOf(scene, "memory-meta"), "revision", "清空状态元信息 " + status);
    includes(textOf(scene, "memory-draft-title"), "只读工作稿与证据来源", "标题复位为通用占位");
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    eq(countCalls(scene, "memory_review_submit"), 0, "无权后不保留可送审状态 " + status);
  }
});


scenario("auth_loss_on_preview_clears_quotes_token_and_confirm_but_keeps_memory_form_inputs", async () => {
  for (const status of [403, 401]) {
    const scene = await bootScene();
    await openReader(scene, "mdr_a_draft");
    setInput(byId(scene, "memory-rules"), "未保存的记忆规则输入必须保留");
    includes(textOf(scene, "memory-draft-pre"), "小林每周三负责整理群精华，资料放到群公告里。", "前置只读稿含原话");
    await requestPreview(scene, 0, null);
    pendingOne(scene, "memory_review_preview").reject(httpError(status, { error: "当前会话无权核对该记忆条目。", code: "scope_denied" }));
    await flush();
    const err = textOf(scene, "memory-error");
    includes(err, "当前会话无权核对该记忆条目。", "显示服务端授权错误 " + status);
    includes(err, "已清除本页显示的稿件、核对内容与原话列表", "提示已清除敏感显示 " + status);
    eq(byId(scene, "memory-draft-reader").hidden, true, "无权后隐藏只读稿 " + status);
    eq(textOf(scene, "memory-draft-pre"), "", "清空可见原话原文 " + status);
    eq(textOf(scene, "memory-draft-items").trim(), "", "清空逐项核对入口 " + status);
    eq(byId(scene, "memory-review-panel").hidden, true, "隐藏预览面板 " + status);
    eq(textOf(scene, "memory-review-result"), "", "清空预览内容与原话 " + status);
    eq(textOf(scene, "memory-review-outcome"), "", "清空核对结果 " + status);
    eq(byId(scene, "memory-review-actions").hidden, true, "隐藏确认送审区 " + status);
    eq(byId(scene, "memory-review-confirm").checked, false, "清空确认勾选 " + status);
    eq(byId(scene, "memory-review-confirm").disabled, true, "确认复选框不可用 " + status);
    eq(byId(scene, "memory-review-submit").disabled, true, "送审按钮不可用 " + status);
    eq(byId(scene, "memory-draft-items").querySelectorAll("[data-memory-review-item]").length, 0, "不再保留预览入口 " + status);
    for (const id of ["memory-events", "memory-jobs", "memory-drafts", "memory-audit"]) eq(textOf(scene, id).trim(), "", "清空敏感列表 " + id + " " + status);
    eq(textOf(scene, "memory-counts"), "", "清空覆盖计数 " + status);
    excludes(textOf(scene, "memory-meta"), "revision", "清空状态元信息 " + status);
    eq(byId(scene, "memory-rules").value, "未保存的记忆规则输入必须保留", "授权失败保留未保存设置表单输入 " + status);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    eq(countCalls(scene, "memory_review_submit"), 0, "无有效 token 不发送送审 " + status);
    assert(!scene.toasts.some(t => t.indexOf("待审提案") >= 0), "授权失败无成功 toast " + status);
  }
});


scenario("auth_loss_on_submit_clears_visible_quotes_token_confirm_and_lists_keeps_inputs", async () => {
  for (const status of [403, 401]) {
    const scene = await bootScene();
    await openReader(scene, "mdr_a_draft");
    setInput(byId(scene, "memory-rules"), "送审被拒绝时仍未保存的规则输入");
    await requestPreview(scene, 0, null);
    pendingOne(scene, "memory_review_preview").resolve(previewPayload());
    await flush();
    includes(textOf(scene, "memory-review-result"), "小林每周三负责整理群精华，资料放到群公告里。", "前置预览可见原话");
    setChecked(byId(scene, "memory-review-confirm"), true);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    pendingOne(scene, "memory_review_submit").reject(httpError(status, { error: "当前会话无权送审该记忆条目。", code: "scope_denied" }));
    await flush();
    const err = textOf(scene, "memory-error");
    includes(err, "当前会话无权送审该记忆条目。", "显示服务端授权错误 " + status);
    includes(err, "已清除本页显示的稿件、核对内容与原话列表", "提示已清除敏感显示 " + status);
    eq(byId(scene, "memory-draft-reader").hidden, true, "无权后隐藏只读稿 " + status);
    eq(textOf(scene, "memory-draft-pre"), "", "清空可见原话原文 " + status);
    eq(textOf(scene, "memory-draft-items").trim(), "", "清空当前稿条目与预览入口 " + status);
    eq(textOf(scene, "memory-draft-meta").trim(), "", "清空稿件关联统计 " + status);
    eq(byId(scene, "memory-review-panel").hidden, true, "隐藏预览面板 " + status);
    eq(textOf(scene, "memory-review-result"), "", "清空含原话的核对内容 " + status);
    eq(textOf(scene, "memory-review-outcome"), "", "清空核对结果 " + status);
    eq(byId(scene, "memory-review-actions").hidden, true, "隐藏确认送审区 " + status);
    eq(byId(scene, "memory-review-confirm").checked, false, "清空确认勾选 " + status);
    eq(byId(scene, "memory-review-confirm").disabled, true, "确认复选框不可用 " + status);
    eq(byId(scene, "memory-review-submit").disabled, true, "送审按钮不可用 " + status);
    for (const id of ["memory-events", "memory-jobs", "memory-drafts", "memory-audit"]) eq(textOf(scene, id).trim(), "", "清空敏感列表 " + id + " " + status);
    eq(textOf(scene, "memory-counts"), "", "清空覆盖计数 " + status);
    excludes(textOf(scene, "memory-meta"), "revision", "清空状态元信息 " + status);
    eq(byId(scene, "memory-rules").value, "送审被拒绝时仍未保存的规则输入", "授权失败保留未保存设置表单输入 " + status);
    eq(textOf(scene, "memory-message"), "", "授权失败不显示送审成功消息 " + status);
    assert(!scene.toasts.some(t => t.indexOf("待审提案") >= 0), "授权失败无成功 toast " + status);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    eq(countCalls(scene, "memory_review_submit"), 1, "授权失败后旧 token 与确认按钮不能再次送审 " + status);
  }
});


scenario("late_auth_failure_from_old_scope_preview_keeps_new_scope_content", async () => {
  const bDraft = { id: "mdr_b_draft", event_id: "mse_b_event", turn_id: 200, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 100, updated_ms: NOW - 100, item_count: 2 };
  const bMemory = (scope) => memoryPayload(scope, {
    drafts: [bDraft],
    jobs: [{ event_id: "mse_b_event", turn_id: 200, status: "queued", reason: "", attempts: 1, last_error: "", draft_id: "", created_ms: NOW, updated_ms: NOW }],
    events: [{ event_id: "mse_b_event", turn_id: 200, completed_ms: NOW, version: 1, part_count: 1, trace_id: "trace-b", created_ms: NOW }],
    audit: [{ id: 2, at_ms: NOW, action: "draft_superseded", subject: "mdr_b_draft", detail: { reason: "B" } }],
  });
  const bPreview = previewPayload({ scope: { account: 2, room: 22 }, draft: { id: "mdr_b_draft", revision: 1, status: "pending_review" }, preview_token: TOKEN2 });
  const bRead = memoryDraftPayload({ draft: { id: "mdr_b_draft", revision: 1, status: "pending_review", created_ms: NOW - 100, updated_ms: NOW - 100 } });
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  await requestPreview(scene, 0, null);
  const oldPreview = pendingOne(scene, "memory_review_preview");
  setSelect(byId(scene, "scope"), "1");
  await flush(3);
  await resolveScopeViews(scene, SCOPE_B, { memory: bMemory });
  await openReader(scene, "mdr_b_draft", bRead);
  click(scene.doc.querySelector('[data-memory-review-item="0"]'));
  await flush(2);
  const bReq = pendingBy(scene, "memory_review_preview").find(c => c.body.account === 2);
  assert(bReq, "新范围预览请求应在途");
  bReq.resolve(bPreview);
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  const beforeMsg = textOf(scene, "memory-message"), beforeErr = textOf(scene, "memory-error"), beforeToasts = scene.toasts.length;
  oldPreview.reject(httpError(403, { error: "旧范围的请求无权访问。", code: "scope_denied" }));
  await flush();
  eq(byId(scene, "memory-draft-reader").hidden, false, "迟到旧范围 403 不清新范围只读稿");
  includes(textOf(scene, "memory-draft-title"), "mdr_b_draft", "新范围稿标题保留");
  includes(textOf(scene, "memory-draft-pre"), "小林每周三负责整理群精华，资料放到群公告里。", "新范围只读原话保留");
  includes(textOf(scene, "memory-review-result"), "变更内容", "新范围核对内容保留");
  eq(byId(scene, "memory-review-confirm").checked, true, "新范围确认勾选保留");
  eq(byId(scene, "memory-review-submit").disabled, false, "新范围有效确认与 token 仍可送审");
  eq(textOf(scene, "memory-error"), beforeErr, "旧范围迟到 403 不写授权错误");
  eq(textOf(scene, "memory-message"), beforeMsg, "旧范围迟到 403 不改消息");
  eq(scene.toasts.length, beforeToasts, "旧范围迟到 403 不弹提示");
  includes(textOf(scene, "memory-drafts"), "mdr_b_draft", "新范围列表保留");
  includes(textOf(scene, "memory-events"), "mse_b_event", "新范围事件列表保留");
  includes(textOf(scene, "memory-meta"), "revision", "新范围元信息保留");
  includes(textOf(scene, "memory-counts"), "已确认覆盖", "新范围覆盖统计保留");
});


scenario("late_auth_failure_from_old_scope_submit_or_load_keeps_new_scope_content", async () => {
  const bDraft = { id: "mdr_b_draft", event_id: "mse_b_event", turn_id: 200, revision: 1, status: "pending_review", supersedes: "", reason: "", created_ms: NOW - 100, updated_ms: NOW - 100, item_count: 2 };
  const bMemory = (scope) => memoryPayload(scope, {
    drafts: [bDraft],
    jobs: [{ event_id: "mse_b_event", turn_id: 200, status: "queued", reason: "", attempts: 1, last_error: "", draft_id: "", created_ms: NOW, updated_ms: NOW }],
    events: [{ event_id: "mse_b_event", turn_id: 200, completed_ms: NOW, version: 1, part_count: 1, trace_id: "trace-b", created_ms: NOW }],
    audit: [{ id: 2, at_ms: NOW, action: "draft_superseded", subject: "mdr_b_draft", detail: { reason: "B" } }],
  });
  const bPreview = previewPayload({ scope: { account: 2, room: 22 }, draft: { id: "mdr_b_draft", revision: 1, status: "pending_review" }, preview_token: TOKEN2 });
  const bRead = memoryDraftPayload({ draft: { id: "mdr_b_draft", revision: 1, status: "pending_review", created_ms: NOW - 100, updated_ms: NOW - 100 } });
  const scene = await bootScene();
  await openReader(scene, "mdr_a_draft");
  await requestPreview(scene, 0, null);
  pendingOne(scene, "memory_review_preview").resolve(previewPayload());
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  const oldSubmit = pendingOne(scene, "memory_review_submit");
  setSelect(byId(scene, "scope"), "1");
  await flush(3);
  await resolveScopeViews(scene, SCOPE_B, { memory: bMemory });
  await openReader(scene, "mdr_b_draft", bRead);
  click(scene.doc.querySelector('[data-memory-review-item="0"]'));
  await flush(2);
  const bPreviewReq = pendingBy(scene, "memory_review_preview").find(c => c.body.account === 2);
  assert(bPreviewReq, "新范围预览请求应在途");
  bPreviewReq.resolve(bPreview);
  await flush();
  setChecked(byId(scene, "memory-review-confirm"), true);
  const beforeMsg = textOf(scene, "memory-message"), beforeErr = textOf(scene, "memory-error"), beforeToasts = scene.toasts.length;
  oldSubmit.reject(httpError(401, { error: "旧范围会话已失效。", code: "unauthenticated" }));
  await flush();
  eq(byId(scene, "memory-draft-reader").hidden, false, "迟到旧范围送审 401 不清新范围只读稿");
  includes(textOf(scene, "memory-draft-title"), "mdr_b_draft", "新范围稿标题保留");
  includes(textOf(scene, "memory-draft-pre"), "小林每周三负责整理群精华，资料放到群公告里。", "新范围原话保留");
  includes(textOf(scene, "memory-review-result"), "变更内容", "新范围核对内容保留");
  eq(byId(scene, "memory-review-confirm").checked, true, "新范围确认勾选保留");
  eq(byId(scene, "memory-review-submit").disabled, false, "新范围送审按钮仍可用");
  eq(textOf(scene, "memory-error"), beforeErr, "迟到旧范围送审 401 不写错误");
  eq(textOf(scene, "memory-message"), beforeMsg, "迟到旧范围送审 401 不改消息");
  eq(scene.toasts.length, beforeToasts, "迟到旧范围送审 401 不弹提示");
  includes(textOf(scene, "memory-drafts"), "mdr_b_draft", "新范围列表保留");
  includes(textOf(scene, "memory-events"), "mse_b_event", "新范围事件列表保留");
  click(byId(scene, "memory-review-submit"));
  await flush(2);
  const bSubmit = pendingOne(scene, "memory_review_submit");
  eq(JSON.stringify(bSubmit.body), JSON.stringify({ account: 2, room: 22, draft_id: "mdr_b_draft", item_index: 0, preview_token: TOKEN2, confirm: true }), "新范围仍使用自己的有效 token 送审");
  bSubmit.resolve(submitPayload({ scope: { account: 2, room: 22 }, draft: { id: "mdr_b_draft", revision: 1, status: "pending_review" }, proposal_id: 88, review_url: "/inbox/88", items: [linkedItem(0, { submitted: true, proposal_id: 88, review_status: "pending", review_url: "/inbox/88" })] }));
  await flush();
  includes(textOf(scene, "memory-review-outcome"), "已生成待审提案 #88", "新范围送审成功未被旧 401 污染");

  const second = await bootScene();
  click(byId(second, "memory-reload"));
  await flush(3);
  setSelect(byId(second, "scope"), "1");
  await flush(3);
  const oldLoad = pendingBy(second, "memory_view").find(c => c.body.account === 1);
  const newLoad = pendingBy(second, "memory_view").find(c => c.body.account === 2);
  assert(oldLoad && newLoad, "切群前后两个 memory_view 请求都在途");
  newLoad.resolve(bMemory(SCOPE_B));
  await flush();
  oldLoad.reject(httpError(403, { error: "旧范围读取无权。", code: "scope_denied" }));
  await flush();
  eq(textOf(second, "memory-error"), "", "迟到旧范围读取 403 不写错误");
  includes(textOf(second, "memory-drafts"), "mdr_b_draft", "迟到旧范围读取 403 不清新范围工作稿列表");
  includes(textOf(second, "memory-events"), "mse_b_event", "迟到旧范围读取 403 不清新范围事件列表");
  includes(textOf(second, "memory-counts"), "已确认覆盖", "迟到旧范围读取 403 不清新范围覆盖统计");
  includes(textOf(second, "memory-meta"), "revision", "迟到旧范围读取 403 不清新范围元信息");
});


scenario("preview_receipt_with_mismatched_context_is_not_adopted", async () => {
  const foreignItem = previewItem({ title: "FOREIGN_TITLE", sources: [previewSource("外部来源", "FOREIGN_QUOTE 不应显示", NOW)] });
  const variants = [
    { label: "错账号", over: { scope: { account: 2, room: 11 } } },
    { label: "错群", over: { scope: { account: 1, room: 22 } } },
    { label: "错稿", over: { draft: { id: "mdr_other", revision: 1, status: "pending_review" } } },
    { label: "错项", over: { item: Object.assign({}, foreignItem, { index: 1 }) } },
  ];
  for (const v of variants) {
    const scene = await bootScene();
    await openReader(scene, "mdr_a_draft");
    await requestPreview(scene, 0, null);
    const payload = previewPayload(Object.assign({ preview_token: TOKEN2, item: foreignItem, trial: Object.assign(trialOk(), { summary: "FOREIGN_TRIAL_SUMMARY" }) }, v.over));
    pendingOne(scene, "memory_review_preview").resolve(payload);
    await flush();
    const result = textOf(scene, "memory-review-result");
    includes(result, "上下文不一致", v.label + "：预览失败应说明上下文不一致");
    includes(result, "未采用", v.label + "：预览失败应说明未采用回执");
    excludes(result, "FOREIGN_QUOTE", v.label + "：不得显示错回执的原话");
    excludes(result, "FOREIGN_TITLE", v.label + "：不得显示错回执标题");
    excludes(result, "FOREIGN_TRIAL_SUMMARY", v.label + "：不得显示错回执试查结果");
    excludes(result, "变更内容", v.label + "：不得渲染错回执的变更");
    eq(byId(scene, "memory-review-panel").hidden, false, v.label + "：应显示校验失败提示");
    eq(byId(scene, "memory-review-actions").hidden, true, v.label + "：不展开确认送审区");
    eq(byId(scene, "memory-review-confirm").disabled, true, v.label + "：确认复选框禁用");
    eq(byId(scene, "memory-review-confirm").checked, false, v.label + "：确认未勾选");
    eq(byId(scene, "memory-review-submit").disabled, true, v.label + "：送审按钮禁用");
    includes(textOf(scene, "memory-error"), "未采用", v.label + "：错误区说明未采用");
    eq(byId(scene, "memory-draft-reader").hidden, false, v.label + "：非授权失败仍保留当前稿");
    includes(textOf(scene, "memory-draft-title"), "mdr_a_draft", v.label + "：当前稿 ID 未被替换");
    includes(textOf(scene, "memory-draft-pre"), "小林整理群精华", v.label + "：当前稿原文仍在");
    includes(textOf(scene, "memory-drafts"), "mdr_a_draft", v.label + "：列表未受影响");
    byId(scene, "memory-review-confirm").checked = true;
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    eq(countCalls(scene, "memory_review_submit"), 0, v.label + "：错回执 token 不得可用于送审");
    click(scene.doc.querySelector('[data-memory-review-item="0"]'));
    await flush(2);
    const again = pendingOne(scene, "memory_review_preview");
    eq(JSON.stringify(again.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_draft", item_index: 0 }), v.label + "：重新预览仍请求当前账号群稿件条目");
    again.resolve(previewPayload({ preview_token: TOKEN3 }));
    await flush();
    setChecked(byId(scene, "memory-review-confirm"), true);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    const okReq = pendingOne(scene, "memory_review_submit");
    eq(okReq.body.preview_token, TOKEN3, v.label + "：只使用重新核验后的新 token");
    okReq.resolve(submitPayload());
    await flush();
    includes(textOf(scene, "memory-review-outcome"), "已生成待审提案 #77", v.label + "：重新核验后正常回执可送审");
  }
});


scenario("submit_receipt_with_mismatched_context_is_not_adopted", async () => {
  const variants = [
    { label: "错账号", over: { scope: { account: 2, room: 11 } } },
    { label: "错群", over: { scope: { account: 1, room: 22 } } },
    { label: "错稿", over: { draft: { id: "mdr_other", revision: 1, status: "pending_review" } } },
    { label: "错项", over: { item: { index: 1, total: 2 } } },
  ];
  for (let i = 0; i < variants.length; i++) {
    const v = variants[i], pid = 90 + i;
    const scene = await bootScene();
    await openReader(scene, "mdr_a_draft");
    await requestPreview(scene, 0, null);
    pendingOne(scene, "memory_review_preview").resolve(previewPayload());
    await flush();
    const metaBefore = textOf(scene, "memory-draft-meta");
    const item0Before = byId(scene, "memory-draft-items").querySelector('[data-draft-item-index="0"]').textContent;
    const totalBefore = byId(scene, "memory-draft-items").querySelectorAll("[data-draft-item-index]").length;
    const toastsBefore = scene.toasts.length;
    setChecked(byId(scene, "memory-review-confirm"), true);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    const req = pendingOne(scene, "memory_review_submit");
    const foreign = submitPayload(Object.assign({
      proposal_id: pid, review_url: "/inbox/" + pid, review_status: "approved", approved: true, created: false, duplicate: true,
      submitted_count: 5, pending_count: 4, approved_count: 3, notice: "FOREIGN_NOTICE 不应采用",
      items: [
        linkedItem(0, { submitted: true, proposal_id: pid, review_status: "approved", approved: true, review_note: "FOREIGN_NOTE 不应采用", review_url: "/inbox/" + pid }),
        linkedItem(1, { submitted: false, proposal_id: null, review_status: null, approved: false, review_note: "", review_url: null }),
      ],
    }, v.over));
    req.resolve(foreign);
    await flush();
    const outcome = textOf(scene, "memory-review-outcome");
    includes(outcome, "未采用该回执", v.label + "：送审结果区说明拒绝采用");
    includes(outcome, "未变更任何关联状态", v.label + "：说明未变更状态");
    excludes(outcome, "FOREIGN", v.label + "：结果区不含错回执文本");
    excludes(outcome, "已批准", v.label + "：不得采用错回执审批状态");
    excludes(outcome, "已生成待审提案", v.label + "：不得展示成功");
    eq(byId(scene, "memory-review-outcome").querySelectorAll("a").length, 0, v.label + "：不生成错回执收件箱链接");
    includes(textOf(scene, "memory-error"), "未采用该回执", v.label + "：错误区说明拒绝");
    includes(textOf(scene, "memory-error"), "未变更任何关联状态", v.label + "：错误区说明状态未变");
    eq(textOf(scene, "memory-message"), "", v.label + "：无成功消息");
    eq(scene.toasts.length, toastsBefore, v.label + "：无成功 toast");
    eq(textOf(scene, "memory-draft-title"), "只读工作稿与证据来源 · mdr_a_draft", v.label + "：当前稿标题未变");
    eq(textOf(scene, "memory-draft-meta"), metaBefore, v.label + "：稿件关联统计未被错回执改写");
    const itemsNow = byId(scene, "memory-draft-items");
    eq(itemsNow.querySelectorAll("[data-draft-item-index]").length, totalBefore, v.label + "：条目数未变");
    eq(itemsNow.querySelector('[data-draft-item-index="0"]').textContent, item0Before, v.label + "：条目 0 状态未被错回执改写");
    const link1 = itemsNow.querySelector('[data-draft-item-index="1"]').querySelector("a.internal-inbox-link");
    assert(link1, v.label + "：原有条目收件箱链接仍保留");
    eq(link1.getAttribute("href"), "/inbox/42", v.label + "：原有条目链接未被错回执替换");
    excludes(textOf(scene, "memory-draft-pre") + itemsNow.textContent, "FOREIGN", v.label + "：错回执备注未进入当前稿");
    includes(textOf(scene, "memory-review-result"), "变更内容", v.label + "：失败保留本次预览内容");
    eq(byId(scene, "memory-review-confirm").checked, true, v.label + "：失败保留确认勾选");
    eq(byId(scene, "memory-review-submit").disabled, false, v.label + "：可核对后重试或重新预览");
    click(scene.doc.querySelector('[data-memory-review-item="0"]'));
    await flush(2);
    const again = pendingOne(scene, "memory_review_preview");
    eq(JSON.stringify(again.body), JSON.stringify({ account: 1, room: 11, draft_id: "mdr_a_draft", item_index: 0 }), v.label + "：当前稿 id 与 item.index 未被错回执替换");
    again.resolve(previewPayload({ preview_token: TOKEN3 }));
    await flush();
    setChecked(byId(scene, "memory-review-confirm"), true);
    click(byId(scene, "memory-review-submit"));
    await flush(2);
    const next = pendingOne(scene, "memory_review_submit");
    eq(next.body.preview_token, TOKEN3, v.label + "：重新核验后只使用新 token");
    eq(next.body.draft_id, "mdr_a_draft", v.label + "：重新送审仍绑定当前稿");
    next.resolve(submitPayload());
    await flush();
    includes(textOf(scene, "memory-review-outcome"), "已生成待审提案 #77", v.label + "：正常回执仍可送审");
  }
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
