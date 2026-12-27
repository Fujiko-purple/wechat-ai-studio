"""R7 · 阶段参数普通控件专项：只验证参数编辑/继承回读，不触发能力探测或网络。"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT / "tests", ROOT / "tests" / "pipeline", ROOT / "tests" / "llm"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_admin_app import _fixture, NOW, db  # noqa: E402


PARAM_UI_HARNESS = r'''
(async () => {
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8");
function fail(message) { console.error("PARAM UI ASSERT FAILED: " + message); process.exit(1); }
function assert(ok, message) { if (!ok) fail(message); }
function eq(actual, expected, message) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    fail(message + "\n  actual=" + JSON.stringify(actual) + "\n  expect=" + JSON.stringify(expected));
  }
}
function makeEl(selector) {
  return {
    selector, listeners: {}, innerHTML: "", textContent: "", hidden: false, dataset: {}, style: {},
    disabled: false,
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    querySelector() { return null; }, querySelectorAll() { return []; }, contains() { return false; },
    dispatch(type, event) { for (const fn of this.listeners[type] || []) fn(event); },
  };
}
const panel = makeEl("#chains");
const quick = makeEl("#prompt-model");
const requests = [];
async function request(url, data) {
  requests.push({url, data: JSON.parse(JSON.stringify(data))});
  throw new Error("参数编辑不得发起请求：" + url);
}
const esc = value => String(value ?? "").replace(/[&<>"']/g, s => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[s]));
const num = v => Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—";
const icon = () => "";
const $ = selector => selector === "#chains" ? panel : selector === "#prompt-model" ? quick : null;
const $$ = () => [];
const modal = {shows: [], body: {}, footer: {}, notice: {}, element: {open: false, close() { this.open = false; }}};
const StudioConsole = {$ , $$, esc, icon, num, ms: v => String(v) + " ms", date: () => "", request,
  toast: () => {}, field: () => {}, dialog: () => modal};
const sandbox = {console, setTimeout, clearTimeout, Promise, JSON, Number, Array, Object, Set, Map, Math, String, Date};
sandbox.window = sandbox; sandbox.globalThis = sandbox;
sandbox.location = {hash: "#models/reply"};
sandbox.document = {activeElement: null, querySelector() { return null; }, querySelectorAll() { return []; }};
sandbox.StudioConsole = StudioConsole;
sandbox.PublicSearch = () => ({reset() {}, view: () => "", dirty: false});
sandbox.ModelServices = () => ({view: () => "", editor() {}, handle() { throw new Error("unexpected services.handle"); }, list() {}, probe() { throw new Error("不得自动探测"); }});

const roleKeys = [
  ["router", "检索与工具规划", "guidance", true],
  ["reply", "主回复", "persona", true],
  ["curator", "知识管家", "memory_guidance", false],
  ["classify", "动态分类", "classification_guidance", false],
  ["screen", "收录筛查", "memory_guidance", false],
  ["archive", "归档评估", "archive_guidance", false],
  ["member", "成员动态", "member_guidance", false],
  ["memo", "滚动备忘", "memo_guidance", false],
];
const roles = roleKeys.map(([key, title, prompt, chat]) => ({key, title, prompt, chat, help: "说明"}));
const legacy = {provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default"};
const alpha = {name: "alpha", model: "a", ids: ["a"], local: false, managed: false, auth: true,
  window: 10000, output: 800, timeout: 60, streaming: true,
  use_streaming: true, connect_timeout_s: 1.5, first_response_timeout_s: 2.5, stall_timeout_s: 3.5};
const beta = {name: "beta", model: "b", ids: ["b"], local: false, managed: false, auth: true,
  window: 70000, output: 1000, timeout: 30, streaming: false,
  use_streaming: false, connect_timeout_s: null, first_response_timeout_s: null, stall_timeout_s: null};
const setup = {roles, models: [alpha, beta], registry: [], links: {}, model_limit: 10,
  fixed_model: "cn:deepseek-v4.1-flash", task_routing: true, encrypted_keys: true};
for (const r of roles) setup[r.key] = [];
setup.reply = [{...legacy}];
setup.router = [{...legacy}];
const state = {
  account: 3, fieldName: "persona", value: {links: {}},
  data: {account: 3, setup, latest: {revision: 0, value: {}}, active: {revision: 0, value: {}},
    accounts: [{id: 3, name: "测试账号", rooms: []}]},
};
for (const r of roles) state.value[r.key] = [];
const context = {current: () => state, status: () => {}, modal, run: async fn => { await fn(); }, reload: async () => {}};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[2]});
assert(typeof sandbox.ModelSettings === "function", "window.ModelSettings 必须导出");
const api = sandbox.ModelSettings(context);

// A. 八个阶段的首选和备用都渲染可编辑控件，并明确显示服务默认/继承值。
for (const r of roles) state.value[r.key] = [{...legacy}, {...legacy, timeout: 12}];
for (const r of roles) {
  sandbox.location.hash = "#models/" + r.key;
  api.render();
  const html = panel.innerHTML;
  const marker = 'data-task="' + r.key + '"';
  const start = html.indexOf(marker);
  assert(start !== -1, "阶段 " + r.key + " 未渲染");
  let end = html.indexOf('data-task="', start + marker.length);
  if (end === -1) end = html.length;
  const segment = html.slice(start, end);
  for (const slot of ["use_streaming", "connect_timeout_s", "first_response_timeout_s", "stall_timeout_s"]) {
    const count = segment.split('data-slot="' + slot + '"').length - 1;
    assert(count === 2, r.key + " 的首选和备用都应各有参数控件 " + slot + "，实际 " + count);
  }
  assert(segment.split('step="any"').length - 1 === 6, r.key + " 三项分维时限都应允许小数");
  assert(/step="1"[^>]*data-slot="timeout"/.test(segment), r.key + " 的单次总限 timeout 仍为整数输入");
  assert(segment.includes("沿用服务默认（开启）"), r.key + " 应显示流式继承自服务默认开启");
  assert(segment.includes("关闭"), r.key + " 应提供显式关闭流式选项");
  assert(segment.includes('placeholder="继承 1.5 秒"'), r.key + " 应显示连接超时继承值");
  assert(segment.includes('placeholder="继承 2.5 秒"'), r.key + " 应显示首响应继承值");
  assert(segment.includes('placeholder="继承 3.5 秒"'), r.key + " 应显示停滞继承值");
  assert(segment.includes("继承") && segment.includes("总限"), r.key + " 应明确说明继承与总限关系");
}

// B. 空草稿编辑会落到具体行；三态布尔、十进制分维时限与清空继承按位置生效。
function control(k, slot, value, type, pos) {
  return {
    type: type || "number", value: String(value), dataset: {slot},
    closest(sel) {
      if (sel === "[data-task]") return {dataset: {task: k}};
      if (sel === "[data-pos]") return {dataset: {pos: String(pos || 0)}};
      if (sel === ".model-stage") return {querySelector() { return null; }};
      return null;
    },
  };
}
state.value.reply = [];
sandbox.location.hash = "#models/reply";
api.render();
panel.dispatch("change", {type: "change", target: control("reply", "use_streaming", "1", "select-one", 0)});
assert(state.value.reply.length === 1, "编辑后应写入具体阶段行");
assert(state.value.reply[0].use_streaming === true, "流式开启应为布尔 true");
for (const [slot, text, expect] of [["connect_timeout_s", "0.5", 0.5], ["first_response_timeout_s", "1.25", 1.25], ["stall_timeout_s", "2.75", 2.75]]) {
  panel.dispatch("input", {type: "input", target: control("reply", slot, text, "number", 0)});
  assert(state.value.reply[0][slot] === expect, slot + " 应保存十进制数字 " + expect);
}
panel.dispatch("input", {type: "input", target: control("reply", "stall_timeout_s", "", "number", 0)});
assert(!("stall_timeout_s" in state.value.reply[0]), "清空分维时限应删除显式字段以继承");
panel.dispatch("input", {type: "input", target: control("reply", "stall_timeout_s", "2.75", "number", 0)});
panel.dispatch("change", {type: "change", target: control("reply", "use_streaming", "0", "select-one", 0)});
assert(state.value.reply[0].use_streaming === false, "显式关闭流式应为布尔 false");
panel.dispatch("change", {type: "change", target: control("reply", "use_streaming", "", "select-one", 0)});
assert(!("use_streaming" in state.value.reply[0]), "选沿用服务默认应删除显式流式字段");
panel.dispatch("change", {type: "change", target: control("reply", "use_streaming", "1", "select-one", 0)});
const expectedChoice = {provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default",
  use_streaming: true, connect_timeout_s: 0.5, first_response_timeout_s: 1.25, stall_timeout_s: 2.75};
eq(state.value.reply[0], expectedChoice, "阶段行编辑与规范字段顺序");

// C. 备用位置独立编辑，不改动首选；清空仍删除该位置字段。
state.value.curator = [{...legacy}, {...legacy, timeout: 12}];
sandbox.location.hash = "#models/curator";
api.render();
panel.dispatch("change", {type: "change", target: control("curator", "use_streaming", "0", "select-one", 1)});
assert(state.value.curator[1].use_streaming === false, "备用流式关闭应为布尔 false");
assert(!("use_streaming" in state.value.curator[0]), "编辑备用不得改动首选流式");
panel.dispatch("input", {type: "input", target: control("curator", "connect_timeout_s", "0.75", "number", 1)});
assert(state.value.curator[1].connect_timeout_s === 0.75, "备用小数超时应保存");
assert(!("connect_timeout_s" in state.value.curator[0]), "编辑备用超时不得改动首选");
panel.dispatch("input", {type: "input", target: control("curator", "connect_timeout_s", "", "number", 1)});
assert(!("connect_timeout_s" in state.value.curator[1]), "清空备用分维时限应恢复继承");
assert(requests.length === 0, "渲染和编辑参数不得自动请求或探测");

// D. 保存态回读：显式值和三态可重新渲染、可读成摘要；缺省行明确显示沿用/继承。
const saved = {provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default",
  use_streaming: false, connect_timeout_s: 0.5, first_response_timeout_s: 1.25, stall_timeout_s: 2.75};
state.value.reply = [{...saved}];
sandbox.location.hash = "#models/reply";
api.render();
const savedHtml = panel.innerHTML;
assert(savedHtml.includes('value="0.5"') && savedHtml.includes('value="1.25"') && savedHtml.includes('value="2.75"'), "保存的分维时限应回填控件");
assert(/<option value="0" selected>关闭<\/option>/.test(savedHtml), "保存的显式关闭流式应回读为选中关闭");
const shown = api.describe("reply", state.value, state.data.setup);
assert(shown.includes("流式 关闭"), "摘要应回读显式流式关闭");
assert(shown.includes("连接 0.5 秒"), "摘要应回读显式连接时限");
assert(shown.includes("首响应 1.25 秒"), "摘要应回读显式首响应时限");
assert(shown.includes("停滞 2.75 秒"), "摘要应回读显式停滞时限");
state.value.reply = [{...legacy}];
const inherited = api.describe("reply", state.value, state.data.setup);
assert(inherited.includes("流式 沿用（开启）"), "摘要应标明流式沿用值");
assert(inherited.includes("连接 继承（1.5 秒）"), "摘要应标明连接继承值");
assert(inherited.includes("首响应 继承（2.5 秒）"), "摘要应标明首响应继承值");
assert(inherited.includes("停滞 继承（3.5 秒）"), "摘要应标明停滞继承值");
assert(requests.length === 0, "回读不得自动探测或发起网络请求");
console.log("PARAM_UI_OK");
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
'''


CAPABILITY_UI_HARNESS = r'''
(async () => {
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8");
function fail(message) { console.error("CAPABILITY UI ASSERT FAILED: " + message); process.exit(1); }
function assert(ok, message) { if (!ok) fail(message); }
function eq(actual, expected, message) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    fail(message + " actual=" + JSON.stringify(actual) + " expect=" + JSON.stringify(expected));
  }
}
const flush = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 4; i++) await flush(); }
function makeEl(selector) {
  return {
    selector, listeners: {}, innerHTML: "", textContent: "", hidden: false, dataset: {}, style: {},
    disabled: false,
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    querySelector() { return null; }, querySelectorAll() { return []; }, contains() { return false; },
    dispatch(type, event) { for (const fn of this.listeners[type] || []) fn(event); },
  };
}
const panel = makeEl("#chains");
const quick = makeEl("#prompt-model");
const requests = [];
const queue = [];
function later() {
  let resolve, reject;
  const promise = new Promise((ok, no) => { resolve = ok; reject = no; });
  return {promise, resolve, reject};
}
async function request(url, data) {
  requests.push({url, data: JSON.parse(JSON.stringify(data))});
  if (!queue.length) throw new Error("unexpected request " + url);
  const next = queue.shift();
  if (next.url && next.url !== url) throw new Error("expected " + next.url + " but got " + url);
  if (next.error) throw new Error(next.error);
  if (next.deferred) return JSON.parse(JSON.stringify(await next.deferred.promise));
  return JSON.parse(JSON.stringify(next.value));
}
const count = url => requests.filter(item => item.url === url).length;
const declaredView = {
  service: "alpha", model_id: "a", config_version: "0", config_fingerprint: "fp-declared",
  matched: false, observed_at: null,
  features: {
    streaming: {status: "declared", declared: true, source: "declared", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    stream_usage: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    tools: {status: "declared", declared: false, source: "declared", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
  },
};
const declaredBetaView = {
  service: "beta", model_id: "b", config_version: "0", config_fingerprint: "fp-beta",
  matched: false, observed_at: null,
  features: {
    streaming: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    stream_usage: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    tools: {status: "declared", declared: false, source: "declared", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
  },
};
const declaredBetaManagedView = Object.assign({}, declaredBetaView, {config_version: "2", config_fingerprint: "fp-beta-2"});
const measuredView = {
  service: "alpha", model_id: "a", config_version: "0", config_fingerprint: "fp-declared",
  matched: true, observed_at: "2026-12-20T12:00:00.000Z",
  features: {
    streaming: {status: "supported", declared: true, source: "measured", probe_status: "supported", detail: {reason: "stream_completed_with_content"}, elapsed_ms: 12, timings: {}},
    stream_usage: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    tools: {status: "probe_failed", declared: false, source: "measured", probe_status: "probe_failed", detail: {reason: "probe_call_failed"}, elapsed_ms: 5, timings: {}},
  },
};
const lateView = Object.assign({}, measuredView, {observed_at: "LATE_CAP_SENTINEL"});
const unsupportedView = {
  service: "beta", model_id: "b", config_version: "2", config_fingerprint: "fp-beta-2",
  matched: true, observed_at: "2026-12-20T13:00:00.000Z",
  features: {
    streaming: {status: "unsupported", declared: true, source: "measured", probe_status: "unsupported", detail: {reason: "non_stream_response"}, elapsed_ms: 9, timings: {}},
    stream_usage: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
    tools: {status: "unknown", declared: null, source: "unknown", probe_status: null, detail: {}, elapsed_ms: null, timings: {}},
  },
};
const modal = {
  shows: [],
  body: {
    innerHTML: "", checked: ["streaming", "stream_usage", "tools"],
    querySelectorAll(selector) {
      if (selector === "input[data-cap-feature]:checked") return this.checked.map(value => ({value}));
      return [];
    },
  },
  footer: {innerHTML: "", inert: false, onclick: null},
  notice: {textContent: ""},
  element: {open: false, showModal() { this.open = true; }, close() { this.open = false; }},
  show(title, html, controls) {
    this.shows.push({title, html, controls: controls || ""});
    this.body.innerHTML = html;
    this.footer.innerHTML = controls || "";
    this.footer.onclick = null;
    this.element.open = true;
  },
};
const esc = value => String(value ?? "").replace(/[&<>"']/g, s => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[s]));
const num = v => Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—";
const icon = () => "";
const $ = selector => selector === "#chains" ? panel : selector === "#prompt-model" ? quick : null;
const $$ = () => [];
const toasts = [];
const StudioConsole = {
  $, $$, esc, icon, num, ms: v => String(v) + " ms", date: value => value || "",
  request, toast: message => toasts.push(message), field: (el, text) => { if (el) el.textContent = text || ""; }, dialog: () => modal,
};
const sandbox = {console, setTimeout, clearTimeout, Promise, JSON, Number, Array, Object, Set, Map, Math, String, Date};
sandbox.window = sandbox; sandbox.globalThis = sandbox;
sandbox.location = {hash: "#models/reply"};
sandbox.document = {activeElement: null, querySelector() { return null; }, querySelectorAll() { return []; }};
sandbox.StudioConsole = StudioConsole;
sandbox.PublicSearch = () => ({reset() {}, view: () => "", dirty: false});
sandbox.ModelServices = () => ({view: () => "", editor() {}, handle() { throw new Error("unexpected services.handle"); }, list() {}, probe() { throw new Error("不得自动调用旧探测"); }});

const roleKeys = [
  ["router", "检索与工具规划", "guidance", true],
  ["reply", "主回复", "persona", true],
  ["curator", "知识管家", "memory_guidance", false],
  ["classify", "动态分类", "classification_guidance", false],
  ["screen", "收录筛查", "memory_guidance", false],
  ["archive", "归档评估", "archive_guidance", false],
  ["member", "成员动态", "member_guidance", false],
  ["memo", "滚动备忘", "memo_guidance", false],
];
const roles = roleKeys.map(([key, title, prompt, chat]) => ({key, title, prompt, chat, help: "说明"}));
const legacy = {provider: "alpha", model: "a", timeout: 60, window: 10000, output: 800, effort: "default"};
const alpha = {name: "alpha", model: "a", ids: ["a"], local: false, managed: false, auth: true, window: 10000, output: 800, timeout: 60, streaming: true, use_streaming: true, connect_timeout_s: 1.5};
const beta = {name: "beta", model: "b", ids: ["b"], local: false, managed: false, auth: true, window: 70000, output: 1000, timeout: 30, streaming: false, use_streaming: false};
const setupA = {roles, models: [alpha, beta], registry: [], links: {}, model_limit: 10, fixed_model: "cn:deepseek-v4.1-flash", task_routing: true, encrypted_keys: true};
for (const r of roles) setupA[r.key] = [];
setupA.reply = [{...legacy}]; setupA.router = [{...legacy}];
const dataA = {account: 3, setup: setupA, latest: {revision: 0, value: {}}, active: {revision: 0, value: {}}, accounts: [{id: 3, name: "账号甲", rooms: []}, {id: 4, name: "账号乙", rooms: []}]};
const setupB = Object.assign({}, setupA, {models: [beta, alpha], registry: [{name: "beta", version: 2}]});
const dataB = Object.assign({}, dataA, {account: 4, setup: setupB});
const state = {account: 3, fieldName: "persona", value: {links: {}}, data: dataA};
for (const r of roles) state.value[r.key] = [];
const context = {current: () => state, status: () => {}, modal, run: async fn => { await fn(); }, reload: async () => {}};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[2]});
const api = sandbox.ModelSettings(context);
api.reset(state.data);
const control = (k, slot, value, type, pos) => ({
  type: type || "number", value: String(value), dataset: {slot},
  closest(sel) {
    if (sel === "[data-task]") return {dataset: {task: k}};
    if (sel === "[data-pos]") return {dataset: {pos: String(pos || 0)}};
    if (sel === ".model-stage") return {querySelector() { return null; }};
    return null;
  },
});
function clickCapability(k, pos) {
  const el = {disabled: false, dataset: {m: "capability"}, closest(sel) {
    if (sel === "button[data-m]") return el;
    if (sel === "[data-task]") return {dataset: {task: k}};
    if (sel === "[data-pos]") return {dataset: {pos: String(pos || 0)}};
    return null;
  }};
  panel.dispatch("click", {target: el});
}
function footerTarget(kind) {
  return {closest(sel) {
    if (kind === "probe" && sel === "[data-cap-probe]") return {};
    if (kind === "cancel" && sel === "[data-close]") return {};
    return null;
  }};
}
async function footerClick(kind) {
  assert(typeof modal.footer.onclick === "function", "弹窗底栏缺少按钮处理器");
  return await modal.footer.onclick({target: footerTarget(kind)});
}

// 初始两行：首选和备用。能力按钮必须位于各自位置；渲染、打开、取消都不自动调用 probe。
state.value.reply = [{...legacy}, {...legacy, timeout: 40}];
api.render();
assert(panel.innerHTML.includes('data-m="capability"'), "缺少每行能力状态入口");
assert((panel.innerHTML.match(/data-m="capability"/g) || []).length >= 2, "首选和备用模型行都应提供能力状态入口");
const initialRequests = requests.length;

// A. 双击能力入口只发一次只读视图；读响应前编辑本行参数，迟到响应必须作废。
let lateRead = later();
queue.push({url: "/api/services/capabilities", deferred: lateRead});
clickCapability("reply", 0);
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 1, "双击能力入口不得重复读取");
assert(count("/api/services/probe") === 0, "读取能力状态不得自动探测");
const first = requests.at(-1);
eq(Object.keys(first.data).sort(), ["account", "choice", "confirm", "name", "version"], "能力视图只发送白名单字段");
assert(first.data.account === 3 && first.data.name === "alpha" && first.data.version === 0 && first.data.confirm === true);
eq(first.data.choice, legacy, "能力视图必须绑定当前行完整 choice");
assert(!JSON.stringify(first.data).includes("base_url") && !JSON.stringify(first.data).includes("api_key"), "前端不得发送地址或密钥");
panel.dispatch("input", {type: "input", target: control("reply", "connect_timeout_s", "3.5", "number", 0)});
assert(state.value.reply[0].connect_timeout_s === 3.5, "编辑参数应落到当前行");
lateRead.resolve({view: lateView, managed: false});
await settle();
assert(!modal.body.innerHTML.includes("LATE_CAP_SENTINEL"), "编辑参数后迟到响应不得更新新行");
assert(count("/api/services/probe") === 0, "迟到只读响应不得触发 probe");
assert(!modal.element.open, "编辑后应关闭旧能力弹窗");

// B. 新参数下重新查看：只读弹窗显示声明/未知/未探测，取消为零 probe 请求。
queue.push({url: "/api/services/capabilities", value: {view: declaredView, managed: false}});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 2);
assert(requests.at(-1).data.choice.connect_timeout_s === 3.5, "新能力查询必须携带编辑后的参数");
const declaredHtml = modal.shows.at(-1).html;
for (const text of ["已声明支持", "已声明不支持", "未声明", "未探测", "实测时间"]) assert(declaredHtml.includes(text), "声明视图缺少 " + text);
assert(!declaredHtml.includes("实测支持") && !declaredHtml.includes("实测不支持") && !declaredHtml.includes("本次探测失败"), "声明不得显示成实测结论");
assert(modal.footer.innerHTML.includes("data-cap-probe") && modal.body.innerHTML.includes("data-cap-feature"), "弹窗缺少探测确认或项目选择");
await footerClick("cancel");
await settle();
assert(modal.element.open === false, "取消应关闭确认弹窗");
assert(count("/api/services/probe") === 0, "取消确认必须零 probe 请求");

// C. 换服务期间的旧响应不得污染 beta 行；新请求绑定 beta。
state.value.reply = [{...legacy}];
api.render();
let lateService = later();
queue.push({url: "/api/services/capabilities", deferred: lateService});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 3);
panel.dispatch("change", {type: "change", target: control("reply", "provider", "beta", "select-one", 0)});
assert(state.value.reply[0].provider === "beta" && state.value.reply[0].model === "b", "切换服务应更新具体行");
lateService.resolve({view: lateView, managed: false});
await settle();
assert(state.value.reply[0].provider === "beta" && state.value.reply[0].model === "b", "旧响应不得改回新行服务");
assert(!modal.body.innerHTML.includes("LATE_CAP_SENTINEL"), "换服务后旧响应不得更新新行");
assert(count("/api/services/probe") === 0);
queue.push({url: "/api/services/capabilities", value: {view: declaredBetaView, managed: false}});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 4);
assert(requests.at(-1).data.name === "beta" && requests.at(-1).data.choice.provider === "beta" && requests.at(-1).data.choice.model === "b", "新服务请求必须绑定 beta");
await footerClick("cancel");

// D. 切账号期间的旧响应不得更新新账号行；新账号绑定 registry 版本。
let lateAccount = later();
queue.push({url: "/api/services/capabilities", deferred: lateAccount});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 5);
api.reset(dataB);
state.account = 4; state.data = dataB; state.value = {links: {}};
for (const r of roles) state.value[r.key] = [];
state.value.reply = [{provider: "beta", model: "b", timeout: 30, window: 70000, output: 1000, effort: "default"}];
api.render();
lateAccount.resolve({view: lateView, managed: false});
await settle();
assert(!modal.body.innerHTML.includes("LATE_CAP_SENTINEL"), "切账号后旧响应不得更新新行");
assert(count("/api/services/capabilities") === 5, "旧响应不得触发任何请求");
queue.push({url: "/api/services/capabilities", value: {view: declaredBetaManagedView, managed: true}});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 6);
assert(requests.at(-1).data.account === 4 && requests.at(-1).data.name === "beta" && requests.at(-1).data.version === 2, "新账号请求应绑定其服务版本");
await footerClick("cancel");

// E. 双击确认只发一次 probe；探测中编辑参数后迟到结果被丢弃，不重试。
queue.push({url: "/api/services/capabilities", value: {view: declaredBetaManagedView, managed: true}});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 7);
modal.body.checked = ["streaming", "tools"];
let lateProbe = later();
queue.push({url: "/api/services/probe", deferred: lateProbe});
const pendingOne = footerClick("probe");
const pendingTwo = footerClick("probe");
await settle();
assert(count("/api/services/probe") === 1, "双击确认探测只能发出一个请求");
const probeReq = requests.at(-1);
eq(Object.keys(probeReq.data).sort(), ["account", "choice", "confirm", "features", "name", "version"], "探测只发送白名单字段");
assert(probeReq.data.account === 4 && probeReq.data.name === "beta" && probeReq.data.version === 2 && probeReq.data.confirm === true);
eq(probeReq.data.features, ["streaming", "tools"], "探测项目取用户勾选并过滤白名单");
eq(probeReq.data.choice.provider, "beta");
assert(!JSON.stringify(probeReq.data).includes("base_url") && !JSON.stringify(probeReq.data).includes("api_key"), "探测请求不得携带地址或密钥");
panel.dispatch("input", {type: "input", target: control("reply", "connect_timeout_s", "4.5", "number", 0)});
assert(state.value.reply[0].connect_timeout_s === 4.5);
lateProbe.resolve({recorded: true, view: lateView});
await Promise.all([pendingOne, pendingTwo]);
await settle();
assert(!modal.body.innerHTML.includes("LATE_CAP_SENTINEL"), "探测中编辑参数后迟到实测不得更新新行");
assert(count("/api/services/probe") === 1, "迟到探测结果不得自动重试");
assert(modal.element.open === false, "参数变化后旧探测弹窗应关闭");

// F. 不支持与失败分开显示：实测不支持不得写成探测失败，也不能混成支持。
queue.push({url: "/api/services/capabilities", value: {view: declaredBetaManagedView, managed: true}});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 8);
modal.body.checked = ["streaming"];
queue.push({url: "/api/services/probe", value: {view: unsupportedView, recorded: true}});
await footerClick("probe");
await settle();
assert(count("/api/services/probe") === 2);
const unsupportedHtml = modal.body.innerHTML;
assert(unsupportedHtml.includes("实测不支持"), "不支持状态应明确显示");
assert(unsupportedHtml.includes("已声明支持"), "实测后仍应保留原声明");
assert(unsupportedHtml.includes("未探测"), "未选项目仍显示未探测");
assert(!unsupportedHtml.includes("实测支持") && !unsupportedHtml.includes("本次探测失败"), "不支持不得混成支持或探测失败");
await footerClick("cancel");

// G. 取消未返回的能力读取：零 probe，迟到只读响应不得重新弹窗或更新。
const showsBeforeCancel = modal.shows.length;
let cancelledRead = later();
queue.push({url: "/api/services/capabilities", deferred: cancelledRead});
clickCapability("reply", 0);
await settle();
assert(count("/api/services/capabilities") === 9);
await footerClick("cancel");
assert(modal.element.open === false);
cancelledRead.resolve({view: lateView, managed: false});
await settle();
assert(modal.shows.length === showsBeforeCancel + 1, "取消后迟到只读响应不得重新弹窗");
assert(!modal.body.innerHTML.includes("LATE_CAP_SENTINEL"), "取消后迟到只读响应不得更新内容");
assert(count("/api/services/probe") === 2, "取消不得产生 probe 请求");
assert(queue.length === 0, "进入队列的模拟响应应全部被预期请求消费");
assert(requests.length === initialRequests + 11, "仅显式点击产生只读视图和确认后的 probe");
console.log("CAPABILITY_UI_GUARD_OK");
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
'''


class StageProbeUiGuardTest(unittest.TestCase):
    def test_capability_view_confirmation_double_click_cancel_and_late_responses(self):
        node = shutil.which("node")
        if not node:
            self.fail("需要 Node.js 执行实际 model-settings.js 能力状态与确认行为测试")
        with tempfile.TemporaryDirectory(prefix="wxbot-capability-ui-") as tmp:
            script = Path(tmp) / "check_capability_ui.js"
            script.write_text(CAPABILITY_UI_HARNESS, encoding="utf-8")
            proc = subprocess.run(
                [
                    node,
                    str(script),
                    str(ROOT / "src" / "wxbot_studio" / "admin" / "static" / "model-settings.js"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=40,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("CAPABILITY_UI_GUARD_OK", proc.stdout)



class StageParamUiTest(unittest.TestCase):
    def test_model_page_js_edits_only_param_controls_without_network(self):
        node = shutil.which("node")
        if not node:
            self.fail("需要 Node.js 执行实际 model-settings.js 参数行为测试")
        with tempfile.TemporaryDirectory(prefix="wxbot-stage-param-ui-") as tmp:
            script = Path(tmp) / "check_stage_params.js"
            script.write_text(PARAM_UI_HARNESS, encoding="utf-8")
            proc = subprocess.run(
                [
                    node,
                    str(script),
                    str(ROOT / "src" / "wxbot_studio" / "admin" / "static" / "model-settings.js"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=40,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("PARAM_UI_OK", proc.stdout)


class StageParamReadbackTest(unittest.TestCase):
    def setUp(self):
        self.path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.cfg.raw.update(
            dict(
                bot={"persona": "测试机器人。"},
                llm={
                    "providers": [
                        dict(
                            provider="alpha",
                            model_id="a",
                            context_window=10000,
                            base_url="http://127.0.0.1:18123/v1",
                            api_key="SECRET_SENTINEL",
                            max_output_tokens=800,
                            supports_streaming=True,
                            use_streaming=True,
                            connect_timeout_s=1.5,
                            first_response_timeout_s=2.5,
                            stall_timeout_s=3.5,
                        ),
                        dict(
                            provider="beta",
                            model_id="b",
                            context_window=70000,
                            max_output_tokens=1000,
                            timeout_s=30,
                        ),
                    ]
                },
            )
        )
        world = self.path / "world.db"
        with closing(db.connect(world)) as conn:
            conn.execute(
                "INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at) VALUES(3,2,?)",
                (NOW,),
            )
        self.headers = {
            "origin": base,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"',
                self.client.get("/assistant").text,
            )[1],
        }

    def test_open_reads_back_service_defaults_for_new_parameters_without_keys(self):
        response = self.client.post("/api/assistant/open", headers=self.headers, json={"account": 3})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        models = {m["name"]: m for m in body["setup"]["models"]}
        alpha, beta = models["alpha"], models["beta"]
        self.assertIs(alpha["streaming"], True)
        self.assertIs(alpha["use_streaming"], True)
        self.assertEqual(alpha["connect_timeout_s"], 1.5)
        self.assertEqual(alpha["first_response_timeout_s"], 2.5)
        self.assertEqual(alpha["stall_timeout_s"], 3.5)
        self.assertIs(beta["use_streaming"], False)
        self.assertIsNone(beta["connect_timeout_s"])
        self.assertIsNone(beta["first_response_timeout_s"])
        self.assertIsNone(beta["stall_timeout_s"])
        self.assertEqual(beta["timeout"], 30)
        self.assertNotIn("SECRET_SENTINEL", response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
