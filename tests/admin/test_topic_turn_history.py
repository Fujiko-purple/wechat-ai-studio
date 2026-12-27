"""R2/C21 历史分类试算页面行为回归（真实 topic-turn.js + 最小模拟 DOM，不连接网络/浏览器）。

验证三种模式、知识时间与限制文字、as_of/current 预览确认与实际调用载荷、不支持时禁用运行，
以及旧草案三组对照（含 preset 直达）仍可用。JS 夹具运行在 Node 临时目录，不写仓库文件。
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "topic-turn.js"
NODE = shutil.which("node")

SCENARIOS = [
    "as_of_mode_preview_confirm_and_result_labels",
    "current_mode_preview_bounds_classes_and_labels_result",
    "unsupported_formal_preview_disables_run",
    "draft_three_arm_flow_and_preset_compat",
    "formal_compare_error_returns_to_modes_and_does_not_mix_draft",
]

HARNESS = r'''
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const SOURCE = fs.readFileSync(process.env.TOPIC_TURN_JS, "utf8");

const VOID = new Set(["area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"]);
function decode(text) {
  return String(text).replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'").replace(/&nbsp;/g, " ").replace(/&amp;/g, "&");
}
function matchesSimple(el, part) {
  let rest = String(part).trim();
  const tag = rest.match(/^([a-zA-Z][a-zA-Z0-9-]*)/);
  if (tag) { if (el.tagName.toLowerCase() !== tag[1].toLowerCase()) return false; rest = rest.slice(tag[0].length); }
  const tokens = rest.match(/(#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[^\]]+\])/g) || [];
  if (tokens.join("") !== rest) return false;
  for (const token of tokens) {
    if (token[0] === "#") { if (el.attrs.get("id") !== token.slice(1)) return false; }
    else if (token[0] === ".") { if (!el.classList.contains(token.slice(1))) return false; }
    else {
      const inside = token.slice(1, -1).trim();
      const m = inside.match(/^([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s]+)))?$/);
      if (!m) return false;
      const name = m[1];
      const wanted = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : null;
      if (!el.attrs.has(name)) return false;
      if (wanted !== null && el.attrs.get(name) !== wanted) return false;
    }
  }
  return true;
}
function matches(el, selector) {
  const parts = String(selector).trim().split(/\s+/);
  if (!matchesSimple(el, parts[parts.length - 1])) return false;
  let node = el.parentNode, i = parts.length - 2;
  while (node && i >= 0) { if (matchesSimple(node, parts[i])) i--; node = node.parentNode; }
  return i < 0;
}
class Elem {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.attrs = new Map(); this.children = []; this.parentNode = null; this._text = "";
    this.onclick = null; this.onchange = null; this.hidden = false; this.disabled = false;
    this.checked = false; this.value = ""; this.open = false; this.scrollTop = 0; this._listeners = {};
    const self = this;
    this.classList = {
      add(...names) { const set = new Set(self.className.split(/\s+/).filter(Boolean)); names.forEach(n => set.add(n)); self.className = [...set].join(" "); },
      remove(...names) { const set = new Set(self.className.split(/\s+/).filter(Boolean)); names.forEach(n => set.delete(n)); self.className = [...set].join(" "); },
      contains(name) { return self.className.split(/\s+/).includes(name); },
      toggle(name, force) { const has = this.contains(name); const on = force === undefined ? !has : Boolean(force); if (on) this.add(name); else this.remove(name); return on; },
    };
  }
  get className() { return this.attrs.get("class") || ""; }
  set className(v) { this.attrs.set("class", String(v)); }
  get dataset() { const out = {}; for (const [k, v] of this.attrs) { if (k.startsWith("data-")) out[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = v; } return out; }
  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  set innerHTML(html) { this.children = []; this._text = ""; parseInto(this, String(html)); }
  get innerHTML() { return this._text + this.children.map(c => c.innerHTML).join(""); }
  get textContent() { let out = this._text; for (const c of this.children) out += c.textContent; return out; }
  set textContent(v) { this.children = []; this._text = String(v ?? ""); }
  replaceChildren() { this.children = []; this._text = ""; }
  append(...nodes) { for (const n of nodes) { if (n && n.parentNode !== undefined) { n.parentNode = this; this.children.push(n); } else if (n != null) this._text += String(n); } }
  addEventListener(type, fn) { (this._listeners[type] ||= []).push(fn); }
  dispatch(type, event = {}) {
    for (const fn of this._listeners[type] || []) fn(event);
    if (type === "click" && typeof this.onclick === "function") this.onclick(event);
    if (type === "change" && typeof this.onchange === "function") this.onchange(event);
  }
  closest(selector) { let n = this; while (n) { if (matches(n, selector)) return n; n = n.parentNode; } return null; }
  querySelectorAll(selector) { const out = []; const visit = node => { for (const c of node.children) { if (matches(c, selector)) out.push(c); visit(c); } }; visit(this); return out; }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  focus() {}
  scrollIntoView() {}
  showModal() { this.open = true; }
  close() { if (this.open) { this.open = false; this.dispatch("close"); } }
}
function parseInto(root, html) {
  const stack = [root];
  let i = 0;
  while (i < html.length) {
    if (html.startsWith("<!--", i)) { const end = html.indexOf("-->", i + 4); i = end < 0 ? html.length : end + 3; continue; }
    if (html[i] === "<") {
      let j = i + 1, quote = null;
      while (j < html.length) { const ch = html[j]; if (quote) { if (ch === quote) quote = null; } else if (ch === '"' || ch === "'") quote = ch; else if (ch === ">") break; j++; }
      let raw = html.slice(i + 1, j).trim(); i = j + 1;
      if (raw.startsWith("!")) continue;
      if (raw.startsWith("/")) {
        const name = raw.slice(1).trim().toLowerCase();
        for (let k = stack.length - 1; k > 0; k--) if (stack[k].tagName.toLowerCase() === name) { stack.length = k; break; }
        continue;
      }
      const selfClose = /\/$/.test(raw); if (selfClose) raw = raw.slice(0, -1).trim();
      const sp = raw.search(/\s/); const name = (sp < 0 ? raw : raw.slice(0, sp)).toLowerCase(); const attrText = sp < 0 ? "" : raw.slice(sp + 1);
      const el = new Elem(name);
      const re = /([^\s=\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g; let m;
      while ((m = re.exec(attrText))) { const val = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : ""; el.attrs.set(m[1], decode(val)); }
      if (el.attrs.has("disabled")) el.disabled = true;
      if (el.attrs.has("hidden")) el.hidden = true;
      if (el.attrs.has("checked")) el.checked = true;
      const parent = stack[stack.length - 1]; el.parentNode = parent; parent.children.push(el);
      if (!selfClose && !VOID.has(name)) stack.push(el);
    } else {
      let j = html.indexOf("<", i); if (j < 0) j = html.length;
      const text = html.slice(i, j); if (text) stack[stack.length - 1]._text += decode(text);
      i = j;
    }
  }
}
function makeDialog(element) {
  const body = element.querySelector(".console-dialog-body");
  const footer = element.querySelector(".console-dialog-footer");
  const notice = element.querySelector(".dialog-feedback");
  const title = element.querySelector("h2");
  element.addEventListener("click", event => { const hit = event.target && event.target.closest && event.target.closest("[data-close]"); if (hit) element.close(); });
  const show = (heading, html, controls = "") => {
    title.textContent = heading; body.innerHTML = html; body.scrollTop = 0;
    field(notice, ""); footer.innerHTML = controls; footer.hidden = !controls;
    if (!element.open) element.showModal();
  };
  return { show, body, notice, footer, element };
}
function field(el, text) { el.textContent = text || ""; el.hidden = !text; }
const StudioConsole = {
  esc: v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])),
  icon: id => '<svg class="icon" aria-hidden="true"><use href="#' + id + '"/></svg>',
  num: v => Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—",
  date: v => v == null || v === "" ? "时间未记录" : new Date(v).toLocaleString("sv-SE", { timeZone: "Asia/Shanghai", hour12: false }).slice(0, 19),
  field, dialog: makeDialog,
};
const dialogEl = new Elem("dialog"); dialogEl.attrs.set("id", "topic-answers");
dialogEl.innerHTML = '<div class="console-dialog-head"><h2 id="topic-answers-title">对照回答</h2><button class="quiet" data-close aria-label="关闭">x</button></div><div class="console-dialog-body"></div><div class="dialog-feedback" hidden></div><div class="console-dialog-footer"></div>';
const document = { getElementById: id => id === "topic-answers" ? dialogEl : null, createElement: tag => new Elem(tag) };
const window = {};
vm.runInNewContext(SOURCE, { window, document, StudioConsole, console, URLSearchParams, encodeURIComponent });
const TT = window.StudioTopicTurn;

function flush() { return new Promise(resolve => setImmediate(() => setImmediate(() => setImmediate(resolve)))); }
function visible() { return dialogEl.querySelector(".console-dialog-head").textContent + "\n" + dialogEl.querySelector(".console-dialog-body").textContent + "\n" + dialogEl.querySelector(".console-dialog-footer").textContent; }
function bodyEl() { return dialogEl.querySelector(".console-dialog-body"); }
function footerEl() { return dialogEl.querySelector(".console-dialog-footer"); }
function has(text, needle, label) { assert.ok(String(text).includes(needle), (label || "页面") + "缺少 " + JSON.stringify(needle) + "\n实际: " + String(text).slice(0, 1800)); }
function lacks(text, needle, label) { assert.ok(!String(text).includes(needle), (label || "页面") + "不应包含 " + JSON.stringify(needle)); }
function question(ref, text) { return { question: { ref, sender: "小A", text: text || "有哪些未关单的迭代？", at: 1796691600001 }, window: "win-1", recent: 100, blocked: false }; }
function harnessRoot(item) { const badge = { dataset: { question: item.question.ref }, textContent: "对照回答" }; const root = { isConnected: true, querySelector: s => s === "[data-dh=answers]" ? badge : null, badge }; return root; }
function makeApi(handler) { const calls = []; async function api(action, args) { calls.push({ action, args: JSON.parse(JSON.stringify(args)) }); return await handler(action, args); } return { api, calls }; }
function checkRunFlow() {
  const box = dialogEl.querySelector(".tt-agree input"); assert.ok(box, "缺少确认复选框");
  const run = dialogEl.querySelector('[data-tt="run"]'); assert.ok(run, "缺少运行按钮"); assert.strictEqual(run.disabled, true, "未勾选前应禁用");
  box.checked = true; box.dispatch("change"); assert.strictEqual(run.disabled, false, "勾选后应启用"); run.dispatch("click");
}

const ASOF_KNOWLEDGE = {
  mode: "as_of", label: "当时已发布的分类 · 当前普通知识",
  statement: "仅正式分类的版本与辅助开关按服务端原消息时间截止回看：只使用当时已发布且当时有效的分类，提问后才发布的分类、样例与修订不进入分类目录。普通知识、来源和回答仍取当前库（只按时间戳排除截止后才出现或被改动的对象元数据），不是完整历史知识快照；不能据此宣称整体“当时可知”，回答也不等于当时实际回复。",
  limitations: ["仅分类版本与辅助开关按截止时点回看", "普通知识为当前库按时间戳过滤，不是完整历史知识快照", "回答由当前模型现在生成，不等于当时实际回复"],
  as_of_ms: 1796691600001, object_knowledge: "as_of_filtered_current_state", history_complete: false, supported: true, reason: "", reason_text: "",
};
const ASOF_PREVIEW = {
  mode: "as_of", supported: true, ready: true, model: "DeepSeek 4.1 Flash", timeline: 12, quoted: 1, preview_chars: 321, available: 8,
  topics: ["星港历史交接类"], classes: [{ class_id: 31, version: 1, name: "星港历史交接类" }],
  available_classes: 1, classes_truncated: false, catalog_limits: { initial: 6, max: 12 }, epoch: 5, enabled: true,
  snapshot_fingerprint: "fp-asof", max_calls: 3, ticket: "ticket-asof", knowledge: ASOF_KNOWLEDGE,
};
const ASOF_RESULT = {
  mode: "as_of", knowledge: ASOF_KNOWLEDGE, answer: "@b 根据本轮核对材料回答。",
  evidence: [
    { no: 1, title: "星港上线核对表", text: "发布前逐项核对回滚步骤并签字，上线前核对交接清单并签字。", object: 31, via_classification: true, classification_only: false, classification_refs: [{ class_id: 31, version: 1 }] },
    { no: 2, title: "星港未来排班表", text: "截止后才登记的排班与回滚步骤，未来补充条目只存在于当前库。", object: 32, via_classification: false, classification_only: false, classification_refs: [] },
  ],
  queries: ["星港上线核对 回滚步骤"], timeline: 12, quoted: 1, local: 1, web: false, web_calls: 0, route: "l1_router",
  requests: [{ mode: "as_of", stage: "plan", purpose: "router", tokens: 92, status: "completed" }, { mode: "as_of", stage: "reply", purpose: "reply", tokens: 92, status: "completed" }],
  calls: 2, max_calls: 3,
  classification: {
    status: "auxiliary_found", mode: "as_of", knowledge_mode: "as_of", as_of_ms: 1796691600001, history_mode_supported: true,
    object_knowledge: "as_of_filtered_current_state", history_complete: false, epoch: 5, enabled: true, model_calls: 1, continuations: 0,
    aux_added: 1, aux_used: true, lookups: 1, metadata_checked: 2,
    offered: [{ class_id: 31, version: 1, name: "星港历史交接类" }], selected: [{ class_id: 31, version: 1, need: "n1" }],
    invalid_refs: [{ need: "n1", class_id: 31, version: 2, reason: "version_mismatch" }], reasons: [], withdrawn: false,
  },
};

async function as_of_mode_preview_confirm_and_result_labels() {
  const item = question("history-asof");
  const root = harnessRoot(item);
  let compared = false;
  const { api, calls } = makeApi((action, args) => {
    if (action === "topic-preview") return ASOF_PREVIEW;
    if (action === "topic-compare") { compared = true; return ASOF_RESULT; }
    throw new Error("unexpected action " + action);
  });
  TT.open(root, { account: 2, room: 3 }, item, api);
  await flush();
  let page = visible();
  has(page, "当前草案实验", "方式选择"); has(page, "用当前知识回答旧问", "方式选择"); has(page, "截止原消息的历史正式分类", "方式选择");
  has(page, "普通知识仍取当前库", "方式选择"); has(page, "不代表当时可知", "方式选择");
  assert.strictEqual(calls.length, 0, "只打开方式选择不应调用接口");
  dialogEl.querySelector('[data-tt-mode="as_of"]').dispatch("click");
  await flush();
  assert.strictEqual(calls.length, 1);
  assert.deepStrictEqual(calls[0], { action: "topic-preview", args: { ref: "history-asof", window: "win-1", recent: 100, mode: "as_of" } });
  page = visible();
  has(page, "当时已发布的分类 · 当前普通知识", "as_of 预览"); has(page, "仅正式分类", "as_of 预览"); has(page, "不是完整历史知识快照", "as_of 预览");
  has(page, "普通知识、来源和回答仍取当前库", "as_of 预览"); has(page, "分类截止", "as_of 预览");
  has(page, "正式快照共 1 个可用类", "as_of 预览"); has(page, "星港历史交接类 · v1", "as_of 预览");
  has(page, "知识时间与限制", "as_of 预览"); has(page, "最多 3 次", "as_of 预览");
  checkRunFlow();
  await flush();
  assert.strictEqual(compared, true, "勾选确认后应提交对照");
  assert.strictEqual(calls.length, 2);
  assert.deepStrictEqual(calls[1], { action: "topic-compare", args: { ref: "history-asof", window: "win-1", recent: 100, mode: "as_of", ticket: "ticket-asof", confirm: true } });
  assert.ok(!("run" in calls[1].args), "正式模式不得携带草案 run");
  page = visible();
  has(page, "历史正式分类试算回答", "as_of 结果"); has(page, "当时已发布的分类 · 当前普通知识", "as_of 结果");
  has(page, "不是完整历史知识快照", "as_of 结果");
  has(page, "实际 2 次调用", "as_of 结果"); has(page, "上限 3 次", "as_of 结果"); has(page, "根据本轮核对材料回答", "as_of 结果");
  has(page, "提供规划：星港历史交接类 · v1", "as_of 结果"); has(page, "规划选择：星港历史交接类 · v1", "as_of 结果");
  has(page, "分类辅助新增 1 条候选", "as_of 结果"); has(page, "上线前核对交接清单并签字", "as_of 结果");
  has(page, "含分类辅助", "as_of 结果"); has(page, "未采纳的分类引用", "as_of 结果"); has(page, "版本不符", "as_of 结果");
  has(page, "不能据此宣称整体当时可知", "as_of 结果"); lacks(page, "星港未来排班类 · v", "结果提供/选择类名");
  assert.strictEqual(root.badge.textContent, "看对照回答");
}

async function current_mode_preview_bounds_classes_and_labels_result() {
  const item = question("history-current");
  const root = harnessRoot(item);
  const classes = [
    { class_id: 31, version: 2, name: "星港现代修订类" }, { class_id: 32, version: 1, name: "星港未来排班类" },
    { class_id: 33, version: 1, name: "扩展类一" }, { class_id: 34, version: 1, name: "扩展类二" },
    { class_id: 35, version: 1, name: "扩展类三" }, { class_id: 36, version: 1, name: "扩展类四" },
  ];
  const knowledge = {
    mode: "current", label: "用当前知识回答旧问",
    statement: "用今天的正式分类与当前知识回答旧问题：分类目录取当前已发布版本，知识、来源与回答均取当前状态，可能包含提问后才出现的分类、样例、修订与资料。这不代表当时可知，也不等于当时实际回复。",
    limitations: ["分类目录是当前已发布版本，不是提问当时", "知识为当前库，可能含提问后才有的分类、样例与资料", "回答由当前模型现在生成，不是历史回复记录"],
    as_of_ms: null, object_knowledge: "current", history_complete: null, supported: true, reason: "", reason_text: "",
  };
  let compared = false;
  const { api, calls } = makeApi((action, args) => {
    if (action === "topic-preview") return {
      mode: "current", supported: true, ready: true, model: "DeepSeek 4.1 Flash", timeline: 12, quoted: 0, preview_chars: 200, available: 8,
      topics: classes.map(c => c.name), classes, available_classes: 8, classes_truncated: true, catalog_limits: { initial: 6, max: 12 },
      epoch: 6, enabled: true, snapshot_fingerprint: "fp-current", max_calls: 3, ticket: "ticket-current", knowledge,
    };
    if (action === "topic-compare") {
      compared = true;
      return {
        mode: "current", knowledge, answer: "@b 根据本轮核对材料回答。",
        evidence: [{ no: 1, title: "星港未来排班表", text: "截止后才登记的排班与回滚步骤，未来补充条目只存在于当前库。", object: 32, via_classification: true, classification_only: false, classification_refs: [{ class_id: 31, version: 2 }, { class_id: 32, version: 1 }] }],
        queries: ["星港上线核对 回滚步骤"], timeline: 12, quoted: 0, local: 1, web: false, web_calls: 0, route: "l1_router",
        requests: [{ mode: "current", stage: "plan", tokens: 92 }, { mode: "current", stage: "reply", tokens: 92 }], calls: 2, max_calls: 3,
        classification: {
          status: "auxiliary_found", mode: "current", knowledge_mode: "current", as_of_ms: null, history_mode_supported: null, object_knowledge: "current", history_complete: null,
          epoch: 6, enabled: true, model_calls: 1, continuations: 0, aux_added: 1, aux_used: true, lookups: 2, metadata_checked: 2,
          offered: [{ class_id: 31, version: 2, name: "星港现代修订类" }, { class_id: 32, version: 1, name: "星港未来排班类" }],
          selected: [{ class_id: 31, version: 2, need: "n1" }, { class_id: 32, version: 1, need: "n1" }], invalid_refs: [], reasons: [], withdrawn: false,
        },
      };
    }
    throw new Error("unexpected " + action);
  });
  TT.open(root, { account: 2, room: 3 }, item, api);
  await flush();
  dialogEl.querySelector('[data-tt-mode="current"]').dispatch("click");
  await flush();
  assert.deepStrictEqual(calls[0], { action: "topic-preview", args: { ref: "history-current", window: "win-1", recent: 100, mode: "current" } });
  let page = visible();
  has(page, "当前正式分类试算", "current 预览"); has(page, "用当前知识回答旧问", "current 预览");
  has(page, "可能包含提问后才出现的分类、样例、修订与资料", "current 预览"); has(page, "这不代表当时可知", "current 预览");
  has(page, "正式快照共 8 个可用类", "current 预览"); has(page, "这里最多列出 6 项（已截取）", "current 预览");
  has(page, "规划首轮最多提供 6 个目录项", "current 预览"); has(page, "合计最多 12 项", "current 预览");
  lacks(page, "扩展类五", "预览截断列表");
  assert.strictEqual(calls.length, 1, "预览不应提前调用对照");
  checkRunFlow();
  await flush();
  assert.strictEqual(compared, true);
  assert.deepStrictEqual(calls[1].args, { ref: "history-current", window: "win-1", recent: 100, mode: "current", ticket: "ticket-current", confirm: true });
  page = visible();
  has(page, "当前知识试算回答", "current 结果"); has(page, "用当前知识回答旧问", "current 结果");
  has(page, "这是用当前正式分类与当前知识回答旧问题，不代表当时可知", "current 结果");
  has(page, "未来补充条目只存在于当前库", "current 结果"); has(page, "普通与分类同源", "current 结果");
  has(page, "提供规划：星港现代修订类 · v2、星港未来排班类 · v1", "current 结果");
  has(page, "规划选择：星港现代修订类 · v2", "current 结果"); has(page, "实际 2 次调用", "current 结果"); has(page, "上限 3 次", "current 结果");
}

async function unsupported_formal_preview_disables_run() {
  const item = question("history-unsupported");
  const root = harnessRoot(item);
  let compares = 0;
  const { api, calls } = makeApi(action => {
    if (action === "topic-preview") return {
      mode: "as_of", supported: false, ready: false, model: "DeepSeek 4.1 Flash", timeline: 12, quoted: 0, preview_chars: 100, available: 3,
      topics: [], classes: [], available_classes: 0, classes_truncated: false, catalog_limits: { initial: 6, max: 12 },
      epoch: null, enabled: null, snapshot_fingerprint: null, max_calls: 3, ticket: null,
      knowledge: { mode: "as_of", label: "当时已发布的分类 · 当前普通知识", statement: ASOF_KNOWLEDGE.statement, limitations: ASOF_KNOWLEDGE.limitations, as_of_ms: 1796691600001, supported: false, reason: "classification_schema_missing", reason_text: "当前库尚未安装正式分类结构，正式分类试算不可用；不会用当前草案或当前正式知识冒充。" },
    };
    if (action === "topic-compare") { compares++; throw new Error("不应调用"); }
    throw new Error("unexpected " + action);
  });
  TT.open(root, { account: 2, room: 3 }, item, api);
  await flush();
  dialogEl.querySelector('[data-tt-mode="as_of"]').dispatch("click");
  await flush();
  assert.strictEqual(calls.length, 1);
  const page = visible();
  has(page, "当前库尚未安装正式分类结构", "不支持提示"); has(page, "不可用", "不支持提示"); has(page, "不会改用当前草案", "不支持提示");
  lacks(page, "开始试算", "不支持时不得出现运行按钮");
  assert.strictEqual(dialogEl.querySelector('[data-tt="run"]'), null);
  assert.strictEqual(dialogEl.querySelector(".tt-agree input"), null);
  dialogEl.querySelector('[data-tt="back"]').dispatch("click");
  await flush();
  has(visible(), "选择试算方式", "返回方式选择"); assert.strictEqual(compares, 0);
}

function draftPreview() {
  return {
    mode: "draft", supported: true, ready: true, model: "DeepSeek 4.1 Flash", timeline: 12, quoted: 0, preview_chars: 180, available: 5,
    topics: ["开发中项目"], preview_chars: 180, ticket: "ticket-draft", max_calls: 5,
    knowledge: { mode: "draft", label: "当前草案实验（当前知识）", statement: "使用今天保存的管家分类草稿和当前知识做三组同题对照（原检索、参考目录、按主题补查）。草稿尚未发布为正式分类，不代表原消息当时可知或历史正式分类。", limitations: ["分类来自未发布的管家草稿", "知识为当前库，可能含提问后才有的内容"] },
  };
}
function draftResult() {
  const ev = n => ({ no: n, title: "开发中项目资料" + n, text: "开发记录正文" + n, object: n, via_topic: n === 2 });
  return {
    mode: "draft", max_calls: 5, calls: 4,
    knowledge: draftPreview().knowledge,
    requests: [{ mode: "base", stage: "plan", tokens: 10 }, { mode: "base", stage: "reply", tokens: 10 }, { mode: "catalog", stage: "plan", tokens: 10 }, { mode: "supplement", stage: "reply", tokens: 10 }],
    directions: [{ name: "开发中项目", query: "开发记录" }], unavailable: "",
    arms: {
      base: { answer: "原检索回答", reused: null, local: 1, assets: 1, added: [], lost: [], evidence: [ev(1)], queries: ["查询甲"], timeline: 12, web: false, extra: 0, reranked: 0, used: 0 },
      catalog: { answer: "原检索回答", reused: "base", local: 1, assets: 1, added: [], lost: [], evidence: [ev(1)], queries: ["查询甲"], timeline: 12, web: false, extra: 0, reranked: 0, used: 0 },
      supplement: { answer: "补查回答", reused: null, local: 1, assets: 2, added: [2], lost: [], evidence: [ev(1), ev(2)], queries: ["查询乙"], timeline: 12, web: false, extra: 1, reranked: 0, used: 1 },
    },
  };
}

async function draft_three_arm_flow_and_preset_compat() {
  const item = question("history-draft");
  const root = harnessRoot(item);
  let scope = "picker";
  const { api, calls } = makeApi(action => {
    if (action === "topic-runs") { scope = "runs"; return { items: [{ run: "gov_run1", at: 1796691600000, titles: ["开发中项目"], count: 1, entries: 2 }], next: "" }; }
    if (action === "topic-preview") return draftPreview();
    if (action === "topic-compare") return draftResult();
    throw new Error("unexpected " + action);
  });
  TT.open(root, { account: 2, room: 3 }, item, api);
  await flush();
  has(visible(), "当前草案实验（当前知识）", "方式选择"); has(visible(), "用今天保存的管家分类草稿", "方式选择");
  dialogEl.querySelector('[data-tt-mode="draft"]').dispatch("click");
  await flush();
  assert.strictEqual(calls[0].action, "topic-runs");
  has(visible(), "选择一批分类草稿", "草稿列表"); has(visible(), "当前草案实验（当前知识）", "草稿列表"); has(visible(), "开发中项目", "草稿列表");
  dialogEl.querySelector("[data-test-batch]").dispatch("click");
  await flush();
  assert.strictEqual(calls[1].action, "topic-preview");
  assert.deepStrictEqual(calls[1].args, { ref: "history-draft", window: "win-1", recent: 100, run: "gov_run1" });
  assert.ok(!("mode" in calls[1].args), "旧草案请求保持原形状");
  has(visible(), "同一句话，三种取材方式 · 当前草案实验（当前知识）", "草案预览");
  has(visible(), "当前草案实验（当前知识）", "草案预览"); has(visible(), "草稿尚未发布为正式分类", "草案预览");
  has(visible(), "最多 5 次", "草案预览调用上限"); has(visible(), "开发中项目", "草案预览");
  checkRunFlow();
  await flush();
  assert.strictEqual(calls[2].action, "topic-compare");
  assert.deepStrictEqual(calls[2].args, { ref: "history-draft", window: "win-1", recent: 100, run: "gov_run1", ticket: "ticket-draft", confirm: true });
  assert.ok(!("mode" in calls[2].args), "旧草案对照请求保持原形状");
  const page = visible();
  has(page, "当前草案实验（当前知识）", "草案结果"); has(page, "原检索", "草案结果"); has(page, "参考目录", "草案结果"); has(page, "按主题补查", "草案结果");
  has(page, "原检索回答", "草案结果"); has(page, "补查回答", "草案结果"); has(page, "实际 4 次调用", "草案结果"); has(page, "上限 5 次", "草案结果");
  has(page, "主题内新增 1 段候选", "草案结果"); has(page, "开发记录正文2", "草案结果");
  // Legacy preset from the discussions page still opens the draft preview directly, without a mode picker.
  const item2 = question("history-draft-preset");
  const second = makeApi(action => { if (action === "topic-preview") return draftPreview(); if (action === "topic-compare") return draftResult(); throw new Error("unexpected " + action); });
  TT.open(harnessRoot(item2), { account: 2, room: 3 }, item2, second.api, "gov_run1");
  await flush();
  assert.strictEqual(second.calls.length, 1);
  assert.strictEqual(second.calls[0].action, "topic-preview");
  assert.deepStrictEqual(second.calls[0].args, { ref: "history-draft-preset", window: "win-1", recent: 100, run: "gov_run1" });
  has(visible(), "同一句话，三种取材方式 · 当前草案实验（当前知识）", "preset 直达预览");
}

async function formal_compare_error_returns_to_modes_and_does_not_mix_draft() {
  const item = question("history-error");
  const root = harnessRoot(item);
  const { api, calls } = makeApi(action => {
    if (action === "topic-preview") return { ...ASOF_PREVIEW, ticket: "ticket-asof" };
    if (action === "topic-compare") { const e = new Error("原话、连续前文、正式分类快照或知识库已变化，请重新打开预览。"); throw e; }
    throw new Error("unexpected " + action);
  });
  TT.open(root, { account: 2, room: 3 }, item, api);
  await flush();
  dialogEl.querySelector('[data-tt-mode="as_of"]').dispatch("click");
  await flush();
  checkRunFlow();
  await flush();
  const page = visible();
  has(page, "这次未能对照", "错误"); has(page, "正式分类快照或知识库已变化", "错误");
  dialogEl.querySelector('[data-tt="back"]').dispatch("click");
  await flush();
  has(visible(), "选择试算方式", "错误后返回方式选择");
  assert.strictEqual(calls.filter(c => c.action === "topic-runs").length, 0, "正式模式错误后不得回到草案列表");
}

const scenarios = {
  as_of_mode_preview_confirm_and_result_labels,
  current_mode_preview_bounds_classes_and_labels_result,
  unsupported_formal_preview_disables_run,
  draft_three_arm_flow_and_preset_compat,
  formal_compare_error_returns_to_modes_and_does_not_mix_draft,
};
(async () => {
  const name = process.argv[2];
  if (!name || !scenarios[name]) { console.error("unknown scenario", name); process.exit(2); }
  try { await scenarios[name](); console.log("ok - " + name); }
  catch (err) { console.error(err && err.stack || err); process.exit(1); }
})();
'''


class TopicTurnHistoryPage(unittest.TestCase):
    maxDiff = None

    def test_runner_available_and_topic_turn_js_syntax(self):
        self.assertTrue(NODE, "需要 Node.js 运行真实前端脚本行为回归")
        self.assertTrue(SOURCE.is_file())
        check = subprocess.run([NODE, "--check", str(SOURCE)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(check.returncode, 0, check.stderr)
        for name in SCENARIOS:
            self.assertIn(name + ",", HARNESS)

    def _run(self, name):
        if not NODE:
            self.skipTest("需要 Node.js")
        with tempfile.TemporaryDirectory(prefix="topic-turn-js-") as tmp:
            harness = Path(tmp) / "harness.js"
            harness.write_text(HARNESS, encoding="utf-8")
            env = {**os.environ, "TOPIC_TURN_JS": str(SOURCE)}
            proc = subprocess.run([NODE, str(harness), name], cwd=str(ROOT), env=env,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        output = "--- stdout ---\n" + (proc.stdout or "") + "\n--- stderr ---\n" + (proc.stderr or "")
        self.assertEqual(proc.returncode, 0, "场景 " + name + " 未通过\n" + output)
        self.assertIn("ok - " + name, proc.stdout or "", output)


def _bind(name):
    def test(self):
        self._run(name)
    test.__name__ = "test_" + name
    return test


for _name in SCENARIOS:
    setattr(TopicTurnHistoryPage, "test_" + _name, _bind(_name))


if __name__ == "__main__":
    unittest.main()
