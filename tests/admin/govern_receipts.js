"use strict";
// R5 程序回执 UI 真实脚本行为回归：在最小模拟 DOM 中执行实际 govern.js，不连服务或真实库。
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const ROOT = path.resolve(__dirname, "..", "..");
const STATIC_DIR = path.join(ROOT, "src", "wxbot_studio", "admin", "static");
const TEMPLATE = path.join(ROOT, "src", "wxbot_studio", "admin", "templates", "govern.html");
const REORG_HARNESS = path.join(__dirname, "reorg_forms.js");
const MARKER = "// ───────────────────────── 普通合并夹具与场景";
const rawHarness = fs.readFileSync(REORG_HARNESS, "utf8");
if (rawHarness.indexOf(MARKER) < 0) throw new Error("无法定位通用 DOM 前缀");
const PREFIX = rawHarness.slice(0, rawHarness.indexOf(MARKER)) + "\n;globalThis.__GOV_TEST__={FakeDocument,FakeElement,FakeText,descendants,AssertionFailure};";
const loader = vm.createContext({require, __dirname: __dirname, __filename: REORG_HARNESS, module: {exports: {}}, exports: {}, console, process, setTimeout, clearTimeout, setImmediate});
vm.runInContext(PREFIX, loader, {filename: "reused-fake-dom.js"});
const H = loader.__GOV_TEST__;
const {FakeDocument, AssertionFailure} = H;
const probeDoc = new FakeDocument("<div></div>");
const elementProto = Object.getPrototypeOf(probeDoc.body);
elementProto.showModal = function(){ this.open = true; this.setAttribute("open", ""); };
elementProto.close = function(){ this.open = false; this.removeAttribute("open"); };
elementProto.setSelectionRange = function(){};
elementProto.scrollIntoView = function(){};
elementProto.replaceWith = function(node){ const parent = this.parentNode; if (!parent || !parent.childNodes) return; const index = parent.childNodes.indexOf(this); if (index < 0) return; this.parentNode = null; node.parentNode = parent; parent.childNodes.splice(index, 1, node); };
elementProto.requestSubmit = function(){ if (typeof this.onsubmit === "function") this.onsubmit({preventDefault(){}}); };

function fmt(value) { if (typeof value === "string") return JSON.stringify(value); return String(value); }
function assert(cond, msg) { if (!cond) throw new AssertionFailure(msg || "assertion failed"); }
function canonTest(value){ if(Array.isArray(value))return value.map(canonTest); if(value&&typeof value==="object"){const out={};Object.keys(value).sort().forEach(k=>{out[k]=canonTest(value[k]);});return out;} return value; }
function eq(actual, expected, msg) { if (actual !== expected) throw new AssertionFailure((msg || "值不相等") + "\n     expected: " + JSON.stringify(expected) + "\n     actual:   " + JSON.stringify(actual)); }
function deepEq(actual, expected, msg) { const a=JSON.stringify(canonTest(actual)), e=JSON.stringify(canonTest(expected)); if(a!==e) throw new AssertionFailure((msg || "结构不相等") + "\n     expected: " + JSON.stringify(expected) + "\n     actual:   " + JSON.stringify(actual)); }
function includes(haystack, needle, msg) { if (String(haystack).indexOf(needle) < 0) throw new AssertionFailure((msg || "文本缺失") + "：未找到 " + JSON.stringify(needle) + "\n     actual: " + String(haystack).slice(0, 900)); }
function excludes(haystack, needle, msg) { if (String(haystack).indexOf(needle) >= 0) throw new AssertionFailure((msg || "不应出现") + "：出现 " + JSON.stringify(needle) + "\n     actual: " + String(haystack).slice(0, 800)); }
function flush(rounds) { const n = rounds || 8; return (async () => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); })(); }
function storageMap() { const map = new Map(); return {getItem(k){return map.has(String(k))?map.get(String(k)):null;}, setItem(k,v){map.set(String(k),String(v));}, removeItem(k){map.delete(String(k));}, clear(){map.clear();}}; }
class Option { constructor(text, value) { const el = probeDoc.createElement("option"); el.textContent = text === undefined ? "" : String(text); el.value = value === undefined ? (text === undefined ? "" : String(text)) : String(value); return el; } }
function makeTimers(){ let seq = 0; const list = []; return { list, setTimeout(fn, ms){ const id=++seq; list.push({id, ms, fn, cleared:false, ran:false}); return id; }, clearTimeout(id){ const t=list.find(x=>x.id===id); if(t)t.cleared=true; }, take(predicate){ const t=list.find(x=>predicate(x)&&!x.cleared&&!x.ran); if(t)t.ran=true; return t || null; }, }; }
const template = fs.readFileSync(TEMPLATE, "utf8");
const blockMatch = template.match(/\{% block content %\}([\s\S]*?)\{% endblock %\}/);
if (!blockMatch) throw new Error("没有 govern content block");
const CLEAN_TEMPLATE = blockMatch[1].replace(/\{\{[\s\S]*?\}\}/g, "").replace(/\{%[\s\S]*?%/g, "");
const SHELL = "<div id=shell><select id=scope aria-label=scope></select><span id=owner></span><span id=group-name></span><span id=mobile-group></span></div>";
const GOV_HTML = SHELL + CLEAN_TEMPLATE;
const GOVERN_SOURCE = fs.readFileSync(path.join(STATIC_DIR, "govern.js"), "utf8");
const GOV_SCOPE = {account:1, room:11};
const GOV_OPTIONS = { timezone:"Asia/Shanghai", today:"2026-12-21", max_batches:3, screening:false, operator_samples:false, models:[{id:"local",label:"本机体检"},{id:"m1",label:"知识管家"}], groups:[{account:1,room:11,name:"测试群",owner:"测试账号",last_day:null,since:null,model_stages:[]}] };
function apiCalls(scene, action) { return scene.calls.filter(c => c.action === action); }
function pendingCalls(scene, action) { return scene.calls.filter(c => c.action === action && !c.settled); }
function pendingOne(scene, action) { const xs = pendingCalls(scene, action); if (xs.length !== 1) throw new AssertionFailure("期望恰有一个在途 " + action + "，实际 " + xs.length + "；calls=" + JSON.stringify(scene.calls.map(c => ({action:c.action, settled:c.settled, body:c.body})))); return xs[0]; }
function pendingLast(scene, action) { const xs = pendingCalls(scene, action); if (!xs.length) throw new AssertionFailure("没有在途 " + action); return xs[xs.length - 1]; }
function httpError(status, payload) { const err = new Error("HTTP " + status); err.status = status; err.payload = payload || {}; return err; }
function click(el) { if (!el) throw new AssertionFailure("要点击的元素不存在"); const ev = {type:"click", bubbles:true, cancelable:true, defaultPrevented:false, preventDefault(){this.defaultPrevented=true;}}; el.dispatchEvent(ev); }
function setSelect(el, value) { if (!el) throw new AssertionFailure("要切换的控件不存在"); el.value = String(value); el.dispatchEvent({type:"change", bubbles:true, target:el}); }

function createGovern(options) {
  options = options || {}; const doc = new FakeDocument(GOV_HTML); const timers = makeTimers(); const calls = []; const storage = storageMap();
  const admin = { calls, scopes: [], setScope(a,r){ this.scopes.push([a,r]); }, drawer(){}, api(url, opts){ opts=opts||{}; let resolveFn, rejectFn; const promise=new Promise((resolve,reject)=>{resolveFn=resolve;rejectFn=reject;}); const action=String(url).split("/").pop(); const rec={path:url,action,method:opts.method||"GET",body:opts.json===undefined?undefined:JSON.parse(JSON.stringify(opts.json)),settled:false}; rec.resolve=(value)=>{if(rec.settled)throw new Error("重复 resolve "+url);rec.settled=true;resolveFn(value);}; rec.reject=(err)=>{if(rec.settled)throw new Error("重复 reject "+url);rec.settled=true;rejectFn(err);}; calls.push(rec); return promise; } };
  const location = {pathname:"/govern", search: options.search === undefined ? "?run=JOB1" : options.search, reloaded:false, reload(){this.reloaded=true;}};
  function setLocation(url){ if(typeof url!=="string"||!url.startsWith("/govern"))return; const q=url.indexOf("?"); location.pathname=q<0?url:url.slice(0,q); location.search=q<0?"":url.slice(q); }
  const history = {replaceState(_s,_t,url){setLocation(url);}, pushState(_s,_t,url){setLocation(url);}};
  const activityLog = {renders:0,resets:0};
  const windowObj = { document:doc, location, history, localStorage:storage, console, Option, Intl, URLSearchParams, setTimeout:timers.setTimeout, clearTimeout:timers.clearTimeout, AdminUI:admin, addEventListener(){}, removeEventListener(){}, createGovernActivity(){ return {render(){activityLog.renders+=1;}, reset(){activityLog.resets+=1;}, locate(){return null;}}; }, createGovernArchive(){return {open(){}};}, createMemberDay(){return {open(){}, result(){return "";}};}, createGovComparison(){return {open(){}, summary(){return "";}};}, createGovSources(){return {open(){}, report(){return "";}};}, browseGovHistory(){}, renderGovCoverage(){}, viewChecks:{editor(){return {items(){return [];}};}} };
  windowObj.window = windowObj;
  const sandbox = windowObj; const context = vm.createContext(sandbox); vm.runInContext(GOVERN_SOURCE, context, {filename:"govern.js"});
  return {doc, calls, timers, storage, admin, location, history, activityLog, window:windowObj, context};
}

function jobF(receipts, over) { return Object.assign({ id:"JOB1", status:"completed", task:"核对合成任务", created_at:"2026-12-21T01:00:00Z", model:"local", model_label:"本机体检", mode:"catalog", total:0, selected:0, processed:0, drafts:[], findings:[], classes:[], events:[], steps:[], discarded:[], operator_samples:[], program_receipts:receipts }, over || {}); }
function pageF(items, over) { return Object.assign({ available:true, error:null, items:items||[], limit:10, total:items?items.length:0, truncated:false, next_before:null, skipped:0, partial:false }, over || {}); }
async function bootGovern(detail, options) {
  options = options || {}; const scene = createGovern(options); const opt = pendingOne(scene, "options"); eq(JSON.stringify(opt.body), "{}", "options 请求不带范围"); opt.resolve(options.serverOptions || GOV_OPTIONS); await flush(8);
  const hist = pendingOne(scene, "history"); const det = pendingOne(scene, "detail"); eq(det.body.id, detail.id, "初始 detail 请求当前任务"); eq(det.body.account, 1, "初始 detail 带当前账号"); eq(det.body.room, 11, "初始 detail 带当前群"); eq(Object.prototype.hasOwnProperty.call(det.body, "program_before"), false, "初始详情不传游标");
  hist.resolve({runs: options.runs || []}); det.resolve(detail); await flush(10); for (const r of pendingCalls(scene, "history")) r.resolve({runs: options.runs || []}); await flush(5);
  return scene;
}

const scenarios = {};
function scenario(name, fn) { scenarios[name] = fn; }

function q(scope, sel){ const node = scope.querySelector(sel); assert(node, "缺少元素 " + sel + "；text=" + String(scope.textContent).slice(0,800)); return node; }
function all(scope, sel){ return scope.querySelectorAll(sel); }
function hexF(index){ return Number(index).toString(16).padStart(64, "0"); }
function receiptF(index, over) {
  const hex = hexF(index), sha = "sha256:" + hex, opKey = "content.fingerprint@1.0.0:" + sha;
  const params = {normalization:"exact"};
  const output = {normalization:"exact",items:[{id:"m3",chars:8,normalized_chars:8,content_sha256:sha,raw_sha256:sha}],duplicate_groups:[],summary:{item_count:1,duplicate_group_count:0,unique_content_count:1}};
  const base = { op_key:opKey, attempt:1, state:"completed", program:"content.fingerprint", program_version:"1.0.0", purpose:"公开目的：核对第 " + index + " 条原话指纹", input_refs:["m3"], public_args:{schema:"w4.program_input_public.v1",program:"content.fingerprint",program_version:"1.0.0",params:params,input_sha256:sha,materials_sha256:sha,ref_count:1,op_key:opKey}, started_at:"2026-12-21T01:00:00Z", updated_at:"2026-12-21T01:00:02Z", finished_at:"2026-12-21T01:00:02Z", error_code:null, output:output, output_preview:null, output_truncated:false, output_chars:321, output_bytes:321, output_sha256:sha, artifacts:[], artifacts_truncated:false };
  return Object.assign(base, over || {});
}

scenario("receipts_detail_renders_public_metadata_safely_without_links_or_paths", async () => {
  const shaA = "sha256:" + hexF(1), shaB = "sha256:" + hexF(2);
  const purposeA = "公开目的：<img src=x onerror=alert(1)> 核对 <b>原话</b>";
  const paramsDuplicates = {similarity_threshold:0.82, max_pairs:20};
  const outputDuplicates = {threshold:0.82,exact_groups:[],near_pairs:[],shared_source_groups:[],truncated:false,summary:{item_count:2,exact_group_count:0,candidate_pair_count:0,returned_pair_count:0,shared_source_group_count:0}};
  const artifacts = [ {name:"核对报告.txt",media_type:"text/plain",sha256:shaA,size_bytes:2048,path:"C:\\secret\\report.txt",url:"https://evil.invalid/download/report.txt",download:"inline"}, {name:"<img src=x>.txt",media_type:"text/plain",sha256:shaB,size_bytes:12,relative_path:"../../secret/raw.txt"} ];
  const itemA = receiptF(1, { purpose:purposeA, program:"duplicates.analyze", program_version:"2.3.4", attempt:2, input_refs:["m3","m4"], public_args:{schema:"w4.program_input_public.v1",program:"duplicates.analyze",program_version:"2.3.4",params:paramsDuplicates,input_sha256:shaA,materials_sha256:shaA,ref_count:2,op_key:"duplicates.analyze@2.3.4:sha256:" + hexF(1)}, started_at:"2026-12-21T01:00:00Z", updated_at:"2026-12-21T01:00:03Z", finished_at:"2026-12-21T01:00:03Z", output:outputDuplicates, output_chars:4321, output_bytes:4567, output_sha256:shaB, artifacts:artifacts, artifacts_truncated:false, raw_input:"SECRET_RAW_INPUT", relative_path:"/home/Example/private.db", audit_json:"SECRET_AUDIT" });
  const longPurpose = "公开目的：" + "很长的公开说明。".repeat(55);
  const itemB = receiptF(2, { purpose:longPurpose });
  const scene = await bootGovern(jobF(pageF([itemA,itemB], {total:2,limit:10})));
  const box = q(scene.doc, "#gov-program-receipts");
  eq(box.hidden, false, "govern 详情呈现程序回执区");
  assert(box.closest("#gov-result"), "程序回执位于当前任务详情中，而非其他页面");
  eq(scene.doc.getElementById("gov-result").hidden, false, "详情主体仍正常可见");
  includes(scene.doc.getElementById("gov-request").textContent, "核对合成任务", "原任务说明不被回执替换");
  includes(scene.doc.getElementById("gov-outcome").textContent, "已完成", "原任务正式状态仍正常显示");
  const cards = all(box, "[data-program-receipt]"); eq(cards.length, 2, "展示服务端该任务的两条公开回执");
  const a = cards[0], b = cards[1], ta = a.textContent, tb = b.textContent;
  includes(ta, "公开目的：<img src=x onerror=alert(1)> 核对 <b>原话</b>", "公开目的按字面安全显示");
  includes(ta, "重复分析", "程序以中文标签显示"); includes(ta, "2.3.4", "显示程序版本 2.3.4");
  includes(ta, "已完成", "显示回执状态"); includes(ta, "第 2 次尝试", "显示尝试序号");
  includes(ta, "m3", "显示材料标签 m3"); includes(ta, "m4", "显示材料标签 m4");
  for (const marker of ["相似度阈值", "similarity_threshold", "0.82", "最多比较对数", "max_pairs", "20"]) includes(ta, marker, "公开参数显示 " + marker);
  for (const marker of ["开始时间", "结束时间", "2026-12-21T01:00:00Z", "2026-12-21T01:00:03Z"]) includes(ta, marker, "显示执行时间字段 " + marker);
  includes(ta, "核对报告.txt", "显示产物名"); includes(ta, "text/plain", "显示产物媒体类型"); includes(ta, "2,048 字节", "产物大小以字节显示"); includes(ta, shaA, "显示产物摘要 sha256"); includes(ta, "<img src=x>.txt", "恶意产物名按字面显示"); includes(ta, "12 字节", "第二产物大小显示");
  eq(box.querySelector("img"), null, "服务端文本不得注入 img 元素"); eq(box.querySelector("b"), null, "服务端文本不得注入 b 元素"); eq(box.querySelector("a"), null, "回执区不得渲染下载/任意外链"); eq(box.querySelector("[href]"), null, "回执区不存在任意链接"); eq(box.querySelector("[download]"), null, "回执区无下载属性");
  for (const secret of ["SECRET_RAW_INPUT", "SECRET_AUDIT", "C:\\secret", "/home/Example", "https://evil.invalid", "../../secret"]) excludes(box.innerHTML, secret, "未公开字段/路径/任意 URL 不得进入 DOM：" + secret);
  const outDetails = q(a, "details[data-receipt-output]"); eq(!!outDetails.open, false, "结构化输出默认折叠"); const outPre = q(outDetails, "pre"); includes(outPre.textContent, "near_pairs", "折叠输出保留结构化内容"); includes(outPre.textContent, "0.82", "折叠输出保留参数相关数据");
  const purposeDetails = q(b, "details[data-receipt-purpose-fold]"); eq(!!purposeDetails.open, false, "长公开目的默认折叠"); includes(purposeDetails.textContent, longPurpose, "展开后可见完整长目的"); assert(q(purposeDetails, "summary").textContent.length < longPurpose.length, "折叠摘要不直接铺满长文"); includes(tb, "展开", "长文入口有明确展开提示");
  const rawDetails = all(a, "details[data-receipt-raw]"); assert(rawDetails.length >= 1, "高级公开 JSON 以折叠详情提供审计"); for (const d of rawDetails) eq(!!d.open, false, "原始 JSON 详情默认折叠");
  includes(box.textContent, "不提供下载", "界面明确说明仅展示公开元数据、不提供产物下载或材料原文");
});

scenario("receipts_paginate_with_server_next_before_dedupe_and_keep_active_job_state", async () => {
  const r1 = receiptF(1), r2 = receiptF(2), r3 = receiptF(3), r4 = receiptF(4), r5 = receiptF(5);
  const scene = await bootGovern(jobF(pageF([r1,r2], {total:5,limit:2,truncated:true,next_before:150})));
  const box = q(scene.doc, "#gov-program-receipts");
  eq(all(box, "[data-program-receipt]").length, 2, "首屏只显示 detail 返回的第一页回执");
  includes(box.textContent, "共 5 条", "显示服务端 total 总数"); includes(box.textContent, "已显示 2 条", "显示已累计显示数量");
  let more = q(box, "[data-receipts-more]"); includes(more.textContent, "加载更早记录", "有 next_before 时提供加载更早按钮"); includes(more.textContent, "剩余 3 条", "按钮说明尚未加载数量");
  click(more); const req1 = pendingOne(scene, "detail"); deepEq(req1.body, {account:1,room:11,id:"JOB1",program_before:150}, "加载更早记录只重取 detail 并带同范围/任务/服务端游标，不手写 bucket"); eq(Object.prototype.hasOwnProperty.call(req1.body, "program_limit"), false, "不擅自定义页大小，沿用服务端回执 limit");
  more = q(box, "[data-receipts-more]"); eq(more.disabled, true, "加载更早按钮在途立即禁用"); includes(more.textContent, "正在加载", "按钮反馈正在加载"); click(more); click(q(box, "[data-receipts-more]")); await flush(3); eq(pendingCalls(scene, "detail").length, 1, "双击/重复点击只发一次更早记录请求"); eq(apiCalls(scene, "detail").length, 2, "初始一次 + 手动加载一次，无自动分页");
  // 返回的详情故意带着陈旧的整个任务镜头；前端只能追加回执，绝不能把 active job 整体替换成这份旧详情。
  const staleWholeJob = jobF(pageF([r2,r3,r4], {total:5,limit:2,truncated:true,next_before:90}), {task:"分页响应里的陈旧任务标题", status:"failed", summary:"旧分页不应覆盖活动任务", drafts:[{title:"不应出现"}]});
  req1.resolve(staleWholeJob); await flush(5);
  let cards = all(box, "[data-program-receipt]"); eq(cards.length, 4, "第二页追加新回执并对跨页重复项去重");
  let text = box.textContent; includes(text, r1.purpose, "最新首条仍在最前"); includes(text, r2.purpose, "重复边界回执保留原位置"); includes(text, r3.purpose, "第二页较早回执显示"); includes(text, r4.purpose, "第二页更多较早回执显示");
  eq(all(box, "[data-program-receipt]").filter(c => c.textContent.indexOf(r2.purpose) >= 0).length, 1, "重复 op_key/attempt 的回执只显示一次"); eq(cards[0].textContent.indexOf(r1.purpose) >= 0, true, "回执保持服务端从新到旧次序：r1 首条"); eq(cards[1].textContent.indexOf(r2.purpose) >= 0, true, "回执保持服务端从新到旧次序：r2 次条"); eq(cards[2].textContent.indexOf(r3.purpose) >= 0, true, "回执保持服务端从新到旧次序：r3 第三条"); eq(cards[3].textContent.indexOf(r4.purpose) >= 0, true, "回执保持服务端从新到旧次序：r4 第四条");
  includes(scene.doc.getElementById("gov-request").textContent, "核对合成任务", "加载更早回执不得替换当前任务说明"); excludes(scene.doc.getElementById("gov-request").textContent, "陈旧任务标题", "分页响应里的旧任务标题不写入活动任务状态"); includes(scene.doc.getElementById("gov-outcome").textContent, "已完成", "活动任务正式状态仍为已完成"); excludes(scene.doc.getElementById("gov-outcome").textContent, "失败", "旧分页响应 failed 状态不得覆盖当前详情"); excludes(scene.doc.getElementById("gov-outputs").textContent, "不应出现", "旧分页响应草案不得替换当前输出"); eq(scene.activityLog.renders, 1, "加载更早只更新回执区，不整页重绘活动任务状态");
  more = q(box, "[data-receipts-more]"); eq(more.disabled, false, "成功后按钮恢复可用"); includes(more.textContent, "剩余 1 条", "剩余数量按服务端 total 与实际去重已显示数量计算");
  click(more); const req2 = pendingOne(scene, "detail"); deepEq(req2.body.program_before, 90, "第二次使用服务端返回的新 next_before 游标"); eq(req2.body.id, "JOB1", "第二页仍请求当前任务"); eq(req2.body.room, 11, "第二页仍属当前范围");
  req2.resolve(jobF(pageF([r5], {total:5,limit:2,truncated:false,next_before:null}))); await flush(5);
  cards = all(box, "[data-program-receipt]"); eq(cards.length, 5, "末页追加后显示全部 5 条回执"); eq(box.querySelector("[data-receipts-more]"), null, "next_before 为空/未截断时不再显示加载按钮"); includes(box.textContent, "已显示全部可读取的程序回执", "全部加载后给明确结束提示"); eq(all(box, "[data-program-receipt]").filter(c => c.textContent.indexOf(r2.purpose) >= 0).length, 1, "跨页重复项最终仍只出现一次");
  eq(apiCalls(scene, "detail").length, 3, "三次 detail：首屏 + 两次用户显式加载；无轮询/预取"); eq(scene.timers.list.filter(t => t.ms === 1200 && !t.cleared).length, 0, "已完成任务不启动后台轮询");
});

scenario("receipts_show_truncation_skipped_partial_unavailable_and_old_task_states_explicitly", async () => {
  const digest = "sha256:" + hexF(9);
  const arts = Array.from({length:8}, (_,i)=>({name:"artifact-" + i + ".txt",media_type:"text/plain",sha256:"sha256:" + hexF(30+i),size_bytes:100+i}));
  const truncated = receiptF(10, {purpose:"公开目的：超长输出与产物", output:null, output_preview:"输出超过详情展示上限，正文已省略；仅保留长度与摘要。", output_truncated:true, output_chars:24000, output_bytes:30000, output_sha256:digest, artifacts:arts, artifacts_truncated:true});
  const failed = receiptF(11, {purpose:"公开目的：程序执行失败", state:"failed", attempt:2, error_code:"program_error", finished_at:null, output:null, output_preview:null, output_truncated:false, output_chars:null, output_bytes:null, output_sha256:null, artifacts:[], artifacts_truncated:false});
  const started = receiptF(12, {purpose:"公开目的：已开始的回执", state:"started", attempt:1, finished_at:null, output:null, output_preview:null, output_truncated:false, output_chars:null, output_bytes:null, output_sha256:null, artifacts:[], artifacts_truncated:false});
  const cancelled = receiptF(13, {purpose:"公开目的：已取消的回执", state:"cancelled", attempt:3, error_code:"cancelled_by_user", finished_at:"2026-12-21T01:00:09Z", output:null, output_preview:null, output_truncated:false, output_chars:null, output_bytes:null, output_sha256:null, artifacts:[], artifacts_truncated:false});
  let scene = await bootGovern(jobF(pageF([truncated,failed,started,cancelled], {total:8,limit:4,skipped:2,partial:true,truncated:false,next_before:null})));
  let box = q(scene.doc, "#gov-program-receipts"); let text = box.textContent, cards = all(box, "[data-program-receipt]"); eq(cards.length, 4, "可读取的回执仍展示，跳过损坏记录不阻塞详情");
  for (const marker of ["跳过", "2", "损坏", "部分", "不完整", "仅展示可用内容"]) includes(text, marker, "省略/损坏汇总提示包含 " + marker);
  let t = cards[0].textContent; for (const marker of ["输出过长", "输出超过详情展示上限", "已省略", "24,000 字符", "30,000 字节", digest, "artifact-7.txt", "省略"]) includes(t, marker, "截断输出/产物明确展示 " + marker);
  eq(all(cards[0], "[data-receipt-artifact]").length, 8, "只展示服务端公开的 8 个产物元数据"); eq(all(cards[0], "a").length, 0, "截断产物仍不提供下载链接");
  t = cards[1].textContent; for (const marker of ["失败", "程序执行失败", "program_error", "第 2 次尝试", "没有可用输出", "未生成"]) includes(t, marker, "失败回执展示状态/失败信息/无输出：" + marker);
  includes(cards[2].textContent, "已开始", "started 状态有中文标签"); includes(cards[2].textContent, "输出尚未生成", "started 明确暂无输出"); includes(cards[3].textContent, "已取消", "cancelled 状态有中文标签"); includes(cards[3].textContent, "没有可用输出", "cancelled 明确无可用输出");
  for (const marker of ["原始材料", "下载", "仅展示公开"]) includes(text, marker, "界面明确说明公开范围/不提供下载：" + marker);
  eq(scene.doc.getElementById("gov-result").hidden, false, "部分回执损坏仍是可读任务详情");

  scene = await bootGovern(jobF({available:false,error:"receipt_store_absent",items:[],limit:10,total:0,truncated:false,next_before:null,skipped:0,partial:false}, {task:"多年前的旧任务仍可查看"}));
  box = q(scene.doc, "#gov-program-receipts"); text = box.textContent; excludes(text, "旧任务", "没有回执表不能推断任务年龄"); eq(box.dataset.empty, "true", "在主视图收起空回执"); includes(text, "没有程序回执", "说明没有程序回执"); includes(text, "不影响", "明确不影响原任务详情"); includes(scene.doc.getElementById("gov-request").textContent, "多年前的旧任务仍可查看", "旧任务原详情仍可读"); eq(scene.doc.getElementById("gov-outcome").hidden, false, "旧任务正式状态区仍显示"); eq(box.querySelector("[data-receipts-more]"), null, "无表不回退成分页按钮"); eq(scene.doc.getElementById("gov-alert").hidden, true, "旧任务无回执不写全局错误");

  scene = await bootGovern(jobF({available:false,error:"receipt_store_unreadable",items:[],limit:10,total:0,truncated:false,next_before:null,skipped:0,partial:true}, {task:"回执暂不可读但仍可看任务"}));
  box = q(scene.doc, "#gov-program-receipts"); text = box.textContent; for (const marker of ["暂时无法读取", "回执", "任务详情", "仍可正常查看"]) includes(text, marker, "回执不可用明确解释 " + marker); includes(scene.doc.getElementById("gov-request").textContent, "回执暂不可读但仍可看任务", "回执不可用不吞任务详情"); eq(scene.doc.getElementById("gov-alert").hidden, true, "回执不可用不替换为全局错误"); eq(scene.timers.list.filter(t => t.ms === 1200 && !t.cleared).length, 0, "不可用时不新增回执轮询");

  scene = await bootGovern(jobF(undefined, {task:"无 program_receipts 字段的旧响应"}));
  box = q(scene.doc, "#gov-program-receipts"); eq(box.hidden, true, "详情完全没有 program_receipts 时安静隐藏回执区"); eq(box.textContent, "", "不渲染伪造回执"); includes(scene.doc.getElementById("gov-request").textContent, "无 program_receipts 字段的旧响应", "缺少回执字段不影响原详情");
});

const GOV_OPTIONS_TWO = JSON.parse(JSON.stringify(GOV_OPTIONS));
GOV_OPTIONS_TWO.groups.push({account:2,room:22,name:"乙群",owner:"乙账号",last_day:null,since:null,model_stages:[]});

scenario("receipts_late_pagination_after_group_switch_cannot_leak_or_replace_new_task", async () => {
  const a1 = receiptF(1,{purpose:"甲群回执一"}), a2 = receiptF(2,{purpose:"甲群回执二"}), b1 = receiptF(20,{purpose:"乙群任务真实回执"});
  const scene = await bootGovern(jobF(pageF([a1,a2], {total:5,limit:2,truncated:true,next_before:150})), {serverOptions:GOV_OPTIONS_TWO});
  let box = q(scene.doc, "#gov-program-receipts"); click(q(box, "[data-receipts-more]")); const oldMore = pendingOne(scene, "detail"); eq(oldMore.body.program_before,150,"甲群加载更早请求已发出");
  setSelect(scene.doc.getElementById("scope"), "1"); await flush(8); deepEq(scene.admin.scopes.slice(-1)[0], [2,22], "切到乙群并通知 AdminUI 当前范围"); eq(scene.doc.getElementById("gov-result").hidden, true, "切群立即隐藏旧群任务详情"); eq(box.hidden, true, "切群立即隐藏/清空旧群程序回执区"); eq(box.textContent, "", "旧群回执文本立即清空"); includes(scene.doc.getElementById("gov-name").textContent, "新任务", "切群不沿用旧群任务名");
  const histB = pendingOne(scene, "history"); histB.resolve({runs:[{id:"JOB2",task:"乙群任务",status:"completed",created_at:"2026-12-21T02:00:00Z"}]}); await flush(5);
  click(q(scene.doc.getElementById("gov-runs"), 'a[data-run="JOB2"]')); await flush(5); const detB = pendingLast(scene, "detail"); deepEq({id:detB.body.id,account:detB.body.account,room:detB.body.room}, {id:"JOB2",account:2,room:22}, "切群后新任务详情属于乙群"); for (const r of pendingCalls(scene, "history")) r.resolve({runs:[]}); detB.resolve(jobF(pageF([b1], {total:1,limit:10}), {id:"JOB2",task:"乙群任务"})); await flush(10); for (const r of pendingCalls(scene, "history")) r.resolve({runs:[]}); await flush(4);
  includes(q(scene.doc, "#gov-program-receipts").textContent, "乙群任务真实回执", "乙群新任务显示自己的回执"); excludes(q(scene.doc, "#gov-program-receipts").textContent, "甲群回执", "乙群不显示甲群回执");
  oldMore.resolve(jobF(pageF([receiptF(3,{purpose:"迟到的甲群旧回执"})], {total:5,limit:2,truncated:true,next_before:90}), {id:"JOB1",task:"旧甲群陈旧标题",status:"failed"})); await flush(8);
  const nowBox = q(scene.doc, "#gov-program-receipts"); eq(all(nowBox,"[data-program-receipt]").length, 1, "甲群迟到分页响应不得追加到乙群活动任务"); excludes(nowBox.textContent, "迟到的甲群旧回执", "迟到旧群回执不泄露到当前群"); includes(scene.doc.getElementById("gov-request").textContent, "乙群任务", "乙群活动任务标题不被旧群响应替换"); excludes(scene.doc.getElementById("gov-request").textContent, "陈旧标题", "旧群陈旧详情不覆盖新任务状态"); eq(apiCalls(scene,"detail").length, 3, "初始甲群 + 新乙群详情 + 旧甲群在途分页共三次请求，迟到响应未派生额外请求"); eq(nowBox.querySelector("[data-receipts-more]"), null, "乙群新任务仅一条无更多按钮，不被甲群 next_before 污染");
});

scenario("receipts_late_pagination_after_same_group_task_switch_cannot_overwrite_new_task", async () => {
  const a1 = receiptF(1, {purpose:"任务一回执一"});
  const a2 = receiptF(2, {purpose:"任务一回执二"});
  const b1 = receiptF(20, {purpose:"任务二真实回执"});
  const runs = [{id:"JOB1",task:"任务一",status:"completed",created_at:"2026-12-21T01:00:00Z"},{id:"JOB2",task:"任务二",status:"completed",created_at:"2026-12-21T02:00:00Z"}];
  const scene = await bootGovern(jobF(pageF([a1,a2], {total:5,limit:2,truncated:true,next_before:150})), {runs});
  let box = q(scene.doc, "#gov-program-receipts");
  click(q(box, "[data-receipts-more]"));
  const oldMore = pendingOne(scene, "detail");
  eq(oldMore.body.id, "JOB1", "任务一更早回执请求在途");
  click(q(scene.doc.getElementById("gov-runs"), 'a[data-run="JOB2"]'));
  await flush(5);
  const det2 = pendingLast(scene, "detail");
  deepEq({id:det2.body.id,account:det2.body.account,room:det2.body.room}, {id:"JOB2",account:1,room:11}, "同群切到任务二只请求任务二详情");
  for (const r of pendingCalls(scene, "history")) r.resolve({runs});
  det2.resolve(jobF(pageF([b1], {total:1,limit:10}), {id:"JOB2",task:"任务二"}));
  await flush(10);
  for (const r of pendingCalls(scene, "history")) r.resolve({runs});
  await flush(4);
  box = q(scene.doc, "#gov-program-receipts");
  includes(box.textContent, "任务二真实回执", "任务二显示自己的回执");
  excludes(box.textContent, "任务一回执", "任务二不显示任务一回执");
  oldMore.resolve(jobF(pageF([receiptF(3, {purpose:"任务一迟到旧回执"})], {total:5,limit:2,truncated:true,next_before:90}), {id:"JOB1",task:"任务一陈旧标题",status:"failed"}));
  await flush(8);
  eq(all(box, "[data-program-receipt]").length, 1, "任务一迟到分页不得混入任务二回执");
  excludes(box.textContent, "任务一迟到旧回执", "迟到旧任务回执不泄露");
  includes(scene.doc.getElementById("gov-request").textContent, "任务二", "当前任务二标题保持");
  excludes(scene.doc.getElementById("gov-request").textContent, "陈旧标题", "旧任务分页响应不改写任务二详情");
  eq(box.querySelector("[data-receipts-more]"), null, "任务二无更多回执，不被任务一游标误显示按钮");
  eq(apiCalls(scene, "detail").length, 3, "初始任务一 + 任务二 + 旧任务一在途分页；无额外请求");
});

scenario("receipts_late_older_page_after_newer_same_task_reload_is_ignored_and_new_cursor_works", async () => {
  const r1 = receiptF(1), r2 = receiptF(2), fresh = receiptF(30, {purpose:"刷新后最新回执"}), r3 = receiptF(3), r4 = receiptF(4);
  const active = jobF(pageF([r1,r2], {total:5,limit:2,truncated:true,next_before:150}), {status:"running", summary:"任务仍在运行"});
  const scene = await bootGovern(active);
  let box = q(scene.doc, "#gov-program-receipts");
  click(q(box, "[data-receipts-more]"));
  const oldMore = pendingOne(scene, "detail");
  eq(oldMore.body.program_before, 150, "旧游标 150 的分页请求在途");
  const poll = scene.timers.take(t => t.ms === 1200 && !t.cleared);
  assert(poll, "活动任务沿用原有轮询定时器，本任务未新增回执轮询");
  poll.fn();
  await flush(6);
  const refreshReq = pendingLast(scene, "detail");
  deepEq(refreshReq.body, {account:1,room:11,id:"JOB1",show_thought:true}, "当前任务请求临时说明，不带旧 program_before");
  eq(oldMore.body.program_before, 150, "重载前发出的更早回执请求保持旧游标不变");
  const refreshed = jobF(pageF([fresh,r1], {total:5,limit:2,truncated:true,next_before:220}), {status:"completed", summary:"刷新后的正式摘要", task:"核对合成任务"});
  refreshReq.resolve(refreshed);
  await flush(10);
  for (const h of pendingCalls(scene, "history")) h.resolve({runs:[]});
  await flush(5);
  box = q(scene.doc, "#gov-program-receipts");
  let cards = all(box, "[data-program-receipt]");
  eq(cards.length, 3, "同任务重载以新首屏更新，同时保留之前已显示的更旧已加载回执并去重");
  includes(cards[0].textContent, "刷新后最新回执", "新首屏最新回执排最前");
  includes(cards[1].textContent, r1.purpose, "新旧首屏重复项去重保留一次");
  includes(cards[2].textContent, r2.purpose, "旧已加载的更旧回执保留");
  let more = q(box, "[data-receipts-more]");
  eq(more.disabled, false, "重载使旧分页在途失效并恢复新按钮可用");
  excludes(more.textContent, "150", "重载后的按钮不再沿用旧游标数字");
  // 旧 150 游标的迟到成功响应：即使它包含看似更早的 r3/r4，也不得混入已经重载的新代次。
  oldMore.resolve(jobF(pageF([r3,r4], {total:5,limit:2,truncated:true,next_before:90}), {id:"JOB1",task:"分页响应中的旧任务标题",status:"failed",summary:"旧分页不应覆盖重载详情"}));
  await flush(8);
  cards = all(box, "[data-program-receipt]");
  eq(cards.length, 3, "重载后迟到旧分页响应必须忽略，不得追加");
  excludes(box.textContent, r3.purpose, "旧游标迟到回执不显示");
  excludes(box.textContent, r4.purpose, "旧游标迟到回执第二条不显示");
  includes(box.textContent, "刷新后最新回执", "重载结果仍保留");
  includes(scene.doc.getElementById("gov-conclusion").textContent, "刷新后的正式摘要", "重载后的任务摘要保持在活动详情"); excludes(scene.doc.getElementById("gov-conclusion").textContent, "旧分页不应覆盖重载详情", "旧分页内容不改任务详情摘要");
  more = q(box, "[data-receipts-more]");
  includes(more.textContent, "剩余 2 条", "已显示 3 条/共 5 条，剩余 2 条；旧响应未改写新游标上下文");
  // 用新游标显式加载，验证恢复了正常分页；不使用自动轮询/自动补取。
  click(more);
  const nextReq = pendingOne(scene, "detail");
  deepEq(nextReq.body, {account:1,room:11,id:"JOB1",program_before:220}, "重载后下一次加载使用新游标 220");
  nextReq.resolve(jobF(pageF([r3,r4], {total:5,limit:2,truncated:false,next_before:null}), {id:"JOB1",summary:"刷新后的正式摘要"}));
  await flush(8);
  cards = all(box, "[data-program-receipt]");
  eq(cards.length, 5, "新游标加载后最终五条完整且唯一");
  eq(new Set(cards.map(c => c.textContent)).size, 5, "五条回执内容互不重复");
  eq(box.querySelector("[data-receipts-more]"), null, "新游标末页后按钮消失");
  eq(apiCalls(scene, "detail").length, 4, "初始详情 + 既有轮询重载 + 旧游标迟到 + 新游标加载，共四次且无新增轮询");
  eq(scene.timers.list.filter(t => t.ms === 1200 && !t.cleared && !t.ran).length, 0, "刷新确认任务完成后不再挂新的轮询定时器");
});

scenario("receipts_identical_same_task_reload_still_invalidates_inflight_older_page_and_restores_button", async () => {
  const r1 = receiptF(1), r2 = receiptF(2);
  const active = jobF(pageF([r1,r2], {total:5,limit:2,truncated:true,next_before:150}), {status:"running", summary:"任务仍在运行"});
  const scene = await bootGovern(active);
  let box = q(scene.doc, "#gov-program-receipts");
  click(q(box, "[data-receipts-more]"));
  const oldMore = pendingOne(scene, "detail");
  const poll = scene.timers.take(t => t.ms === 1200 && !t.cleared);
  assert(poll, "活动任务原有轮询存在");
  poll.fn();
  await flush(6);
  const refreshReq = pendingLast(scene, "detail");
  deepEq(refreshReq.body, {account:1,room:11,id:"JOB1",show_thought:true}, "同一任务重载再次取详情首屏和可用说明");
  refreshReq.resolve(JSON.parse(JSON.stringify(active)));
  await flush(10);
  box = q(scene.doc, "#gov-program-receipts");
  let more = q(box, "[data-receipts-more]");
  eq(more.disabled, false, "即使详情内容与上次完全相同，重载也必须使旧分页失效并恢复按钮");
  includes(more.textContent, "加载更早记录", "恢复可操作的加载文案");
  excludes(more.textContent, "正在加载", "不残留旧分页加载中状态");
  oldMore.resolve(jobF(pageF([receiptF(3,{purpose:"相同重载后迟到的旧回执"})], {total:5,limit:2,truncated:true,next_before:90})));
  await flush(8);
  eq(all(box, "[data-program-receipt]").length, 2, "相同重载后旧游标迟到响应仍被忽略");
  excludes(box.textContent, "相同重载后迟到的旧回执", "旧回执不显示");
  click(q(box, "[data-receipts-more]"));
  const again = pendingLast(scene, "detail");
  eq(again.body.program_before, 150, "重载清理后用户可重新用服务器游标加载");
  again.resolve(jobF(pageF([receiptF(3)], {total:5,limit:2,truncated:false,next_before:null}), {status:"completed"}));
  await flush(8);
  eq(all(box, "[data-program-receipt]").length, 3, "重新发起的加载正常追加");
});

scenario("receipts_current_older_page_401_or_403_revokes_and_clears_detail", async () => {
  for (const status of [401, 403]) {
    const scene = await bootGovern(jobF(pageF([receiptF(1),receiptF(2)], {total:5,limit:2,truncated:true,next_before:150})));
    const box = q(scene.doc, "#gov-program-receipts");
    click(q(box, "[data-receipts-more]"));
    const req = pendingOne(scene, "detail");
    req.reject(httpError(status, {error:"当前会话无权继续读取回执-" + status, code:"scope_denied"}));
    await flush(10);
    assert(scene.doc.getElementById("govern") === null, status + " 当前分页请求撤权后真实 revoked 应移除原任务详情根节点");
    const notice = q(scene.doc, ".callout.callout-error");
    includes(notice.textContent, "当前访问权限已变化", status + " 当前分页请求应走统一撤权提示");
    includes(notice.textContent, "刷新页面", "撤权提示提供重新加载入口");
    eq(scene.doc.getElementById("scope").disabled, true, "撤权后范围选择禁用");
    assert(scene.doc.getElementById("gov-program-receipts") === null, "撤权后旧任务详情/回执不得继续保留在页面");
    excludes(scene.doc.body.textContent, "加载更早的程序回执未完成", "401/403 不得被当普通分页错误留在旧详情");
    eq(apiCalls(scene, "detail").length, 2, "撤权后不自动重试或轮询");
  }
});

scenario("receipts_stale_older_page_403_after_newer_reload_is_ignored_without_revoking_current_detail", async () => {
  const active = jobF(pageF([receiptF(1),receiptF(2)], {total:5,limit:2,truncated:true,next_before:150}), {status:"running", summary:"重载前仍在运行"});
  const scene = await bootGovern(active);
  let box = q(scene.doc, "#gov-program-receipts");
  click(q(box, "[data-receipts-more]"));
  const oldMore = pendingOne(scene, "detail");
  const poll = scene.timers.take(t => t.ms === 1200 && !t.cleared);
  assert(poll, "活动任务既有轮询存在");
  poll.fn(); await flush(6);
  const refresh = pendingLast(scene, "detail");
  refresh.resolve(jobF(pageF([receiptF(30,{purpose:"重载后的新回执"})], {total:1,limit:10,truncated:false,next_before:null}), {status:"completed", summary:"重载后的新详情摘要"}));
  await flush(10); for (const h of pendingCalls(scene,"history")) h.resolve({runs:[]}); await flush(4);
  eq(q(scene.doc, "#gov-program-receipts").querySelector("[data-receipts-more]"), null, "重载后新首屏只有一条无更多");
  const beforeCalls = scene.calls.length;
  oldMore.reject(httpError(403, {error:"旧游标请求已无权限-不应撤权", code:"scope_denied"}));
  await flush(10);
  assert(scene.doc.getElementById("govern") !== null, "已失效旧分页请求的 403 不得触发当前会话撤权");
  eq(scene.doc.getElementById("scope").disabled, false, "当前范围选择仍可用");
  excludes(scene.doc.body.textContent, "当前访问权限已变化", "不显示撤权提示");
  excludes(scene.doc.body.textContent, "旧游标请求已无权限", "旧分页错误不写入当前界面");
  box = q(scene.doc, "#gov-program-receipts");
  includes(box.textContent, "重载后的新回执", "重载后的当前回执保持");
  includes(scene.doc.getElementById("gov-conclusion").textContent, "重载后的新详情摘要", "重载后的详情保持");
  eq(scene.calls.length, beforeCalls, "迟到旧错误不触发额外请求或轮询");
});

scenario("detail_stale_rejection_after_newer_load_does_not_revoke_or_pollute_current_task", async () => {
  const cases = [
    {name:"401", err: httpError(401, {error:"旧详情请求无权限-不应撤权", code:"scope_denied"})},
    {name:"403", err: httpError(403, {error:"旧详情请求被拒绝-不应撤权", code:"scope_denied"})},
    {name:"500", err: httpError(500, {error:"旧详情请求失败-不应显示", code:"temporary_error"})}
  ];
  for (const c of cases) {
    const scene = await bootGovern(jobF(pageF([receiptF(1)]), {status:"running", summary:"初始运行摘要"}));
    const poll = scene.timers.take(t => t.ms === 1200 && !t.cleared);
    assert(poll, c.name + "：活动任务有既有轮询定时器");
    poll.fn(); await flush(5);
    const oldLoad = pendingLast(scene, "detail");
    poll.fn(); await flush(5);
    const two = pendingCalls(scene, "detail");
    eq(two.length, 2, c.name + "：同时有两个同 stamp 的重载详情请求在途");
    const newLoad = two[1];
    newLoad.resolve(jobF(pageF([receiptF(50,{purpose:"新详情回执"})]), {status:"completed", task:"新详情标题", summary:"新详情摘要"}));
    await flush(10);
    for (const h of pendingCalls(scene, "history")) h.resolve({runs:[]});
    await flush(4);
    includes(scene.doc.getElementById("gov-request").textContent, "新详情标题", c.name + "：较新详情先成功生效");
    const before = scene.calls.length;
    oldLoad.reject(c.err);
    await flush(10);
    assert(scene.doc.getElementById("govern") !== null, c.name + "：失效旧详情请求错误不得撤权清除较新详情");
    eq(scene.doc.getElementById("scope").disabled, false, c.name + "：范围选择仍可用");
    excludes(scene.doc.body.textContent, "当前访问权限已变化", c.name + "：不得显示撤权提示");
    eq(scene.doc.getElementById("gov-alert").hidden, true, c.name + "：旧失败不得显示在当前详情告警");
    includes(scene.doc.getElementById("gov-request").textContent, "新详情标题", c.name + "：新详情标题不被污染");
    includes(scene.doc.getElementById("gov-conclusion").textContent, "新详情摘要", c.name + "：新详情摘要保持");
    includes(q(scene.doc, "#gov-program-receipts").textContent, "新详情回执", c.name + "：新详情回执仍显示");
    excludes(scene.doc.body.textContent, "旧详情请求", c.name + "：旧错误文本不出现在当前界面");
    eq(scene.calls.length, before, c.name + "：旧错误不触发新请求或回退");
  }
});

scenario("detail_current_request_403_still_revokes_and_clears_active_task", async () => {
  const scene = await bootGovern(jobF(pageF([receiptF(1)]), {status:"running", summary:"当前运行摘要"}));
  const poll = scene.timers.take(t => t.ms === 1200 && !t.cleared);
  assert(poll, "活动任务有既有轮询定时器");
  poll.fn(); await flush(5);
  const current = pendingOne(scene, "detail");
  current.reject(httpError(403, {error:"当前任务读取被拒绝", code:"scope_denied"}));
  await flush(10);
  assert(scene.doc.getElementById("govern") === null, "当前详情请求 403 仍必须走 revoked 清除");
  includes(q(scene.doc, ".callout.callout-error").textContent, "当前访问权限已变化", "当前详情 403 显示撤权提示");
  eq(scene.doc.getElementById("scope").disabled, true, "当前详情 403 禁用范围选择");
  excludes(scene.doc.body.textContent, "当前运行摘要", "撤权后当前任务详情不得残留");
});

scenario("receipts_stale_older_page_403_after_group_switch_is_ignored_without_revoking_new_scope", async () => {
  const scene = await bootGovern(jobF(pageF([receiptF(1),receiptF(2)], {total:5,limit:2,truncated:true,next_before:150})), {serverOptions:GOV_OPTIONS_TWO});
  click(q(q(scene.doc, "#gov-program-receipts"), "[data-receipts-more]"));
  const oldMore = pendingOne(scene, "detail");
  setSelect(scene.doc.getElementById("scope"), "1");
  await flush(8);
  excludes(scene.doc.body.textContent, "甲群回执", "切群后旧群回执已清除");
  const before = scene.calls.length;
  oldMore.reject(httpError(403, {error:"旧群分页请求已无权限-不应撤权", code:"scope_denied"}));
  await flush(10);
  assert(scene.doc.getElementById("govern") !== null, "旧范围迟到 403 不得撤权清除新范围页面");
  eq(scene.doc.getElementById("scope").disabled, false, "新范围选择保持可用");
  excludes(scene.doc.body.textContent, "当前访问权限已变化", "旧范围错误不显示撤权提示");
  excludes(scene.doc.body.textContent, "旧群分页请求已无权限", "旧范围错误不写入当前界面");
  includes(scene.doc.getElementById("gov-name").textContent, "新任务", "当前乙群新任务界面保持");
  deepEq(scene.admin.scopes.slice(-1)[0], [2,22], "当前管理范围仍为乙群");
  eq(scene.calls.length, before, "迟到旧范围错误不触发额外请求");
});

scenario("execution_opens_once_for_active_task_and_respects_manual_fold", async()=>{
  const active=jobF(pageF([]),{status:"queued",summary:"任务排队中"});
  const scene=await bootGovern(active), execution=q(scene.doc,"#gov-execution");
  eq(execution.open,true,"首次进入排队任务自动显示执行过程");
  execution.open=false;
  for(const status of ["running","completed"]){
    const poll=scene.timers.take(t=>t.ms===1200 && !t.cleared);assert(poll,"活动任务继续沿用轮询");poll.fn();await flush(4);
    pendingOne(scene,"detail").resolve({...active,status,summary:"本次"+status});await flush(8);
    for(const h of pendingCalls(scene,"history"))h.resolve({runs:[]});await flush(3);
    eq(execution.open,false,"同任务刷新或完成不强行展开用户已收起的过程");
  }
});

scenario("completion_preserves_open_execution_and_historical_entry_starts_folded", async()=>{
  const history=[{id:"JOB2",task:"另一已完成任务",status:"completed",created_at:"2026-12-21T02:00:00Z"}];
  const active=jobF(pageF([]),{status:"running",summary:"进行中"});
  const scene=await bootGovern(active,{runs:history}), execution=q(scene.doc,"#gov-execution");
  eq(execution.open,true,"运行任务自动展开");
  const poll=scene.timers.take(t=>t.ms===1200 && !t.cleared);poll.fn();await flush(4);
  pendingOne(scene,"detail").resolve({...active,status:"completed",summary:"完成结果仍可访问"});await flush(8);
  for(const h of pendingCalls(scene,"history"))h.resolve({runs:history});await flush(4);
  eq(execution.open,true,"同任务完成不强行收起已打开过程");
  includes(q(scene.doc,"#gov-conclusion").textContent,"完成结果仍可访问","完成路径保留");
  click(q(q(scene.doc,"#gov-runs"),'a[data-run="JOB2"]'));await flush(4);
  pendingLast(scene,"detail").resolve(jobF(pageF([]),{id:"JOB2",task:"另一已完成任务"}));await flush(8);
  for(const h of pendingCalls(scene,"history"))h.resolve({runs:history});await flush(3);
  eq(execution.open,false,"进入另一已完成历史任务默认收起");
});

scenario("paged_catalog_meter_uses_server_read_counts_without_incremental_zeroes", async()=>{
  const scene=await bootGovern(jobF(pageF([]),{model:"m1",mode:"catalog",catalog_sources:true,catalog_source_paging:true,selected:0,processed:0,
    reading_progress:{complete_objects:2,total_objects:5},source_progress:{read:3,readable:9}}));
  const meter=q(scene.doc,"#gov-meter").textContent;
  includes(meter,"已读材料 2 / 5 份","材料完整数来自server DTO");includes(meter,"已读来源 3 / 9 条","来源完整数来自server DTO");
  excludes(meter,"完整检查","按需来源任务不借用群增量完整检查字段");excludes(meter,"选中","不显示虚假的选中0");
});

scenario("pending_reading_meter_and_legacy_range_keep_distinct_meanings", async()=>{
  const scene=await bootGovern(jobF(pageF([]),{model:"m1",mode:"catalog",catalog_sources:true,catalog_source_paging:true}));
  includes(q(scene.doc,"#gov-meter").textContent,"按需读取","尚无阅读进度时不虚构0/0完整度");
  const legacy=await bootGovern(jobF(pageF([]),{model:"m1",mode:"range",total:10,selected:7,processed:4}));
  const meter=q(legacy.doc,"#gov-meter").textContent;includes(meter,"选中 7 条","旧range选中字段保留");includes(meter,"完整检查 4 条","旧range检查字段保留");
});

// SCENARIOS_INSERT
async function main() {
  const requested = process.argv.slice(2);
  if (requested.length === 1 && requested[0] === "--list") { for (const name of Object.keys(scenarios)) console.log(name); return; }
  const names = requested.length ? requested : Object.keys(scenarios); let failed = 0;
  for (const name of names) { if (!scenarios[name]) { console.log("not ok - unknown " + name); failed += 1; continue; } try { await scenarios[name](); console.log("ok - " + name); } catch (err) { failed += 1; console.log("not ok - " + name); const lines = err && err.stack ? String(err.stack).split("\n") : [String(err)]; console.log(lines.slice(0, err instanceof AssertionFailure ? 6 : 12).map(x => "    " + x).join("\n")); } }
  if (failed) { console.log(failed + " failed, " + (names.length - failed) + " passed"); process.exitCode = 1; } else console.log(names.length + " passed, 0 failed");
}
main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
