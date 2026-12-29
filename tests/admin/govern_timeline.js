"use strict";
// Run the actual activity renderer against a small DOM; no server, model or credentials.
const fs=require("fs"), path=require("path"), vm=require("vm"), assert=require("assert");
const ROOT=path.resolve(__dirname,"../.."), reference=path.join(__dirname,"reorg_forms.js");
const raw=fs.readFileSync(reference,"utf8"), marker="// ───────────────────────── 普通合并夹具与场景";
assert(raw.includes(marker));
const loader=vm.createContext({require,__dirname,__filename:reference,module:{exports:{}},exports:{},console,process,setTimeout,clearTimeout,setImmediate});
vm.runInContext(raw.slice(0,raw.indexOf(marker))+"\n;globalThis.DOM={FakeDocument,FakeElement};",loader);
const {FakeDocument,FakeElement}=loader.DOM, proto=FakeElement.prototype;
Object.defineProperties(proto,{
  children:{get(){return this.childNodes.filter(x=>x.nodeType===1);}},
  firstElementChild:{get(){return this.children[0]||null;}},
  lastElementChild:{get(){return this.children.at(-1)||null;}},
  childElementCount:{get(){return this.children.length;}},
  parentElement:{get(){return this.parentNode?.nodeType===1?this.parentNode:null;}},
  isConnected:{get(){for(let p=this;p;p=p.parentNode)if(p.nodeType===9)return true;return false;}},
  open:{get(){return this.hasAttribute("open");},set(v){v?this.setAttribute("open",""):this.removeAttribute("open");}}
});
proto.contains=function(node){for(let p=node;p;p=p.parentNode)if(p===this)return true;return false;};
proto.focus=function(){this.ownerDocument.activeElement=this;};
const SOURCE=fs.readFileSync(path.join(ROOT,"src/wxbot_studio/admin/static/govern-activity.js"),"utf8");
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const q=(node,selector)=>{let e=node;for(const part of selector.split(/\s+/)){e=e.querySelector(part);assert(e,"missing "+selector);}return e;};
const click=e=>e.dispatchEvent({type:"click",bubbles:true,preventDefault(){}});
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function setup(){
  const doc=new FakeDocument('<section id="gov-activity" hidden></section>'), host=doc.getElementById("gov-activity");
  const pending=[], errors=[];
  const request=(type,id,seq,ref)=>new Promise((resolve,reject)=>pending.push({type,id,seq,ref,resolve,reject}));
  let frame=0;
  const context=vm.createContext({window:{},document:doc,Intl,Date,console,
    requestAnimationFrame(fn){fn();return ++frame;},cancelAnimationFrame(){},setInterval(){return 1;},clearInterval(){}});
  vm.runInContext(SOURCE,context);
  let activity;
  activity=context.window.createGovernActivity({host,esc,icon:n=>`<svg class="icon" aria-hidden="true" data-icon="${esc(n)}"></svg>`,num:n=>Number(n).toLocaleString("en-US"),
    timezone:()=>"Asia/Shanghai",load:(id,seq)=>request("detail",id,seq),material:(id,seq,ref)=>request("material",id,seq,ref),
    onError(e){errors.push(e);if(e.status===403){activity.reset();return true;}return false;}});
  return {doc,host,activity,pending,errors};
}
const event=(seq,kind,more={})=>({seq,batch:1,round:1,kind,label:kind==="tool"?"读取知识材料":"分析本批材料",tool:kind==="tool"?"read_material":"",status:"ok",at:"2026-12-27T01:00:00Z",elapsed_ms:125,summary:"已记录合成结果",intent:"",has_detail:true,...more});
const run=(more={})=>({id:"synthetic-A",status:"completed",events:[event(1,"model",{intent:"先核对版本，再阅读长文。",model:"actual-configured-model",provider:"local-gateway"}),event(2,"tool"),event(3,"tool",{tool:"read_sources",label:"读取关联原话"}),event(4,"notice",{summary:"还有材料没有读完",has_detail:false})],...more});
const scenario={};
scenario.limit_is_optional_and_independent_of_legacy_batch_cap=async()=>{
  const s=setup();
  const budget={calls:7,seconds:80,total_seconds:240,tokens:null,total_tokens:null};
  s.activity.render(run({budget}));
  const label=()=>q(s.host,".ga-budget").textContent;
  assert(label().includes("累计用量仅统计") && !label().includes("NaN"));
  s.activity.render(run({id:"legacy",budget:{...budget,tokens:35000,total_tokens:150000}}));
  assert(label().includes("每批上限 35,000 token") && label().includes("累计上限 150,000 token"));
  s.activity.render(run({id:"limited",budget:{...budget,total_tokens:850000}}));
  assert(label().includes("累计上限 850,000 token") && !label().includes("每批上限"));
  click(q(s.host,'[data-event="1"] button'));
  s.pending[0].resolve({event:{seq:1},input:{batch_tokens_left:null,task_tokens_left:811001},output:{}});
  await settle();
  const payload=q(s.host,'[data-event="1"] .ga-payload');
  assert(payload.textContent.includes("811,001 token（本次）") && !payload.textContent.includes("token（本批）"));
};
scenario.compact_order_and_tool_group=async()=>{
  const s=setup();s.activity.render(run());
  assert.equal(s.host.querySelector(".ga-toggle"),null,"only the parent task owns the overall disclosure");
  assert.equal(q(s.host,"#gov-steps").hidden,false);
  assert(q(s.host,".ga-tool-group summary").textContent.includes("×2"));
  assert.deepEqual(s.host.querySelectorAll("[data-event]").map(e=>Number(e.dataset.event)),[1,2,3,4]);
  assert(s.host.textContent.includes("先核对版本，再阅读长文"));
  assert(s.host.textContent.includes("actual-configured-model · local-gateway"));
  assert.equal(s.pending.length,0,"rendering summaries must not load private payloads");
};
scenario.readable_payload_with_optional_json=async()=>{
  const s=setup();s.activity.render(run());click(q(q(s.host,'[data-event="2"]'),"button"));
  assert.equal(s.pending.length,1);
  s.pending[0].resolve({event:{seq:2},output:{material:{kind:"object",id:17,name:"交接长文",version:3},field:"detail",offset:0,end:7,length:16000,next_offset:7,text:"合成来源原文。"},input:{id:17,reasoning:"private-never-render",api_key:"SYNTHETIC_PRIVATE_KEY_NEVER_RENDER",_reading_state:{text:"private-reading-state"},_source_reading_state:{pages:"private-source-state"},reading_checkpoint:{info:"private-checkpoint"},catalog_source_grant:{value:"private-source-grant"}}});
  await settle();
  const payload=q(s.host,'[data-event="2"] .ga-payload');assert.equal(payload.hidden,false);
  assert(payload.textContent.includes("交接长文"));assert(payload.textContent.includes("合成来源原文"));
  assert.equal(q(payload,".ga-technical").open,false);
  assert(!payload.textContent.includes("private-never-render"));assert(!payload.textContent.includes("SYNTHETIC_PRIVATE_KEY_NEVER_RENDER"));assert(!payload.textContent.includes("private-reading-state"));assert(!payload.textContent.includes("private-source-grant"));
  assert(!payload.textContent.includes("private-source-state"));assert(!payload.textContent.includes("private-checkpoint"));
  click(q(s.host,'[data-event="2"] button'));assert.equal(payload.hidden,true);
};
scenario.filters_hide_unmatched_rows_and_locate_restores=async()=>{
  const s=setup();s.activity.render(run({events:[event(1,"model"),event(2,"tool"),event(3,"tool",{status:"error",summary:"版本已变化"})]}));
  click(q(s.host,'[data-filter="error"]'));
  assert.equal(q(s.host,'[data-event="1"]').hidden,true);assert.equal(q(s.host,'[data-event="2"]').hidden,true);assert.equal(q(s.host,'[data-event="3"]').hidden,false);
  assert.equal(s.activity.locate(2),true);assert.equal(q(s.host,'[data-event="2"]').hidden,false);assert.equal(s.doc.activeElement.dataset.event,"2");
  assert.equal(s.activity.locate(999),false);
};
scenario.reading_uses_server_completeness_and_updates_without_events=async()=>{
  const s=setup(), reading={complete_objects:0,total_objects:1,pending_pages:1,objects:[{kind:"object",id:9,name:"长正文",version:2,covered_chars:100,total_chars:100,complete:false,status:"partial",read_only:true,fields:[{field:"summary",length:0,read_chars:0,complete:false,next_offset:0}]}]};
  s.activity.render(run({reading_progress:reading}));assert(q(s.host,".ga-coverage").textContent.includes("尚未读完"));assert(s.host.textContent.includes("只读材料"));assert(s.host.textContent.includes("待模型接收 1 页"));
  assert.equal(q(s.host,".ga-reading").open,false);assert(q(s.host,".ga-reading summary").textContent.includes("待接收 1 页"));
  q(s.host,".ga-reading").open=true;q(s.host,".ga-fields").open=true;
  const next=JSON.parse(JSON.stringify(reading));next.complete_objects=1;next.objects[0].complete=true;next.objects[0].status="complete";
  s.activity.render(run({reading_progress:next}));assert(q(s.host,".ga-coverage").textContent.includes("1 / 1 份已读完"));
  assert.equal(q(s.host,".ga-reading").open,true);assert.equal(q(s.host,".ga-fields").open,true);
  next.objects[0].status="invalidated";s.activity.render(run({reading_progress:next}));assert(s.host.textContent.includes("已失效，需重读"));assert(q(s.host,".ga-reading summary").textContent.includes("有材料失效"));
  assert.equal(q(s.host,"progress").getAttribute("value"),"0");
};
scenario.source_found_read_and_processed_are_distinct=async()=>{
  const s=setup(), progress={discovered:140,readable:120,read:2,partial:1,remaining:118,processed:0,more:true,status:"valid",read_chars:900,total_chars:18000,excluded:{robot:19,redacted:1}};
  s.activity.render(run({source_progress:progress}));const box=q(s.host,".ga-source-progress");
  assert(box.textContent.includes("2 / 120 条已读完"));assert(box.textContent.includes("118 条"));assert(box.textContent.includes("已作为建议依据0 条"));assert(box.textContent.includes("机器人消息 19 条"));
  s.activity.render(run({source_progress:{...progress,status:"invalidated"}}));assert(s.host.textContent.includes("范围已失效，需重新核对"));
};
scenario.aba_late_payload_cannot_reappear=async()=>{
  const s=setup();s.activity.render(run());click(q(s.host,'[data-event="2"] button'));
  s.activity.render(run({id:"synthetic-B"}));s.activity.render(run());
  s.pending[0].resolve({event:{seq:2},output:{text:"obsolete-A-private",field:"content"}});await settle();
  assert(!s.host.textContent.includes("obsolete-A-private"));assert.equal(q(s.host,'[data-event="2"] .ga-payload').hidden,true);
};
scenario.follow_pauses_and_counts_new_activity=async()=>{
  const s=setup();s.activity.render(run({status:"running"}));const list=q(s.host,".ga-events"), pin=q(s.host,".ga-follow");
  assert.equal(pin.getAttribute("aria-pressed"),"true");list.dispatchEvent({type:"wheel",deltaY:-1,bubbles:false});assert.equal(pin.getAttribute("aria-pressed"),"false");
  const next=run({status:"running"});next.events.push(event(5,"tool",{round:2,status:"running"}));s.activity.render(next);
  assert(pin.textContent.includes("1 条新活动"));click(pin);assert.equal(pin.getAttribute("aria-pressed"),"true");
};
scenario.legacy_trace_never_invents_payload_or_completion=async()=>{
  const s=setup();s.activity.render(run({events:[],steps:[{label:"第 1 批 · 历史整理",detail:"只保留旧摘要"}]}));
  assert(s.host.textContent.includes("只保留旧摘要"));assert.equal(s.host.querySelectorAll(".ga-detail-toggle").length,0);assert.equal(s.activity.locate(1),false);
};
scenario.material_revocation_clears_private_body=async()=>{
  const s=setup();s.activity.render(run({events:[event(1,"context",{has_materials:true})]}));click(q(s.host,'[data-event="1"] button'));
  s.pending[0].resolve({event:{seq:1},output:{messages:[{ref:"m1",sender:"合成成员",chars:8,time:"2026-12-27T01:00:00Z"}]}});await settle();
  click(q(s.host,".ga-materials button"));s.pending[1].reject({status:403});await settle();
  assert.equal(s.host.hidden,true);assert.equal(s.host.querySelectorAll("[data-event]").length,0);
};
scenario.retry_and_private_reasoning_filter=async()=>{
  const s=setup();s.activity.render(run({events:[event(1,"model",{intent:"公开目的 <think>never-show-thought</think> 继续核对",summary:"<img src=x onerror=bad()>"})]}));
  assert(!s.host.textContent.includes("never-show-thought"));assert.equal(s.host.querySelectorAll("img").length,0);
  click(q(s.host,'[data-event="1"] button'));s.pending[0].reject({status:500});await settle();assert(s.host.textContent.includes("读取失败，点击重试"));
  click(q(s.host,'[data-event="1"] button'));s.pending[1].resolve({event:{seq:1},input:{model:"test-model"},output:{summary:"可见结果",nested:{thinking:"hidden-private"}}});await settle();assert(!s.host.textContent.includes("hidden-private"));
};
scenario.progress_restored_on_new_task_with_same_values=async()=>{
  const s=setup(), p={objects:[{id:1,kind:"object",name:"合成正文",version:1,covered_chars:10,total_chars:20,complete:false,status:"partial"}],complete_objects:0,total_objects:1};
  s.activity.render(run({reading_progress:p}));s.activity.render(run({id:"synthetic-B",reading_progress:p}));
  assert(q(s.host,".ga-coverage").textContent.includes("合成正文"));assert.equal(q(s.host,".ga-coverage").hidden,false);
};
scenario.empty_revoked_reading_remains_visible_without_old_titles=async()=>{
  const s=setup();s.activity.render(run({reading_progress:{objects:[{kind:"object",id:3,name:"old-private-title",version:1,complete:true,status:"complete",covered_chars:20,total_chars:20}],complete_objects:1,total_objects:1}}));
  s.activity.render(run({reading_progress:{objects:[],complete_objects:0,total_objects:0,status:"invalidated"}}));
  assert.equal(q(s.host,".ga-coverage").hidden,false);assert(s.host.textContent.includes("有材料失效"));assert(s.host.textContent.includes("材料范围或权限已变化"));assert(!s.host.textContent.includes("old-private-title"));
};
scenario.source_fragment_and_catalog_are_readable_without_json=async()=>{
  const s=setup();s.activity.render(run());click(q(s.host,'[data-event="3"] button'));
  s.pending[0].resolve({event:{seq:3},output:{messages:[{uid:"synthetic-message",offset:50,end:60,length:500,text:"实际交付的合成片段"}],data:{items:[{id:2,definition:{name:"合成分类"},version:3}]}}});await settle();
  assert(q(s.host,".ga-source-fragments").textContent.includes("第 51–60 字"));assert(q(s.host,".ga-results").textContent.includes("合成分类"));assert.equal(q(s.host,".ga-technical").open,false);
};
scenario.search_and_model_filter_clear_on_locate_and_job_change=async()=>{
  const s=setup();s.activity.render(run());
  const input=q(s.host,".ga-search");
  input.value="READ_SOURCES";input.oninput();
  assert.equal(q(s.host,".ga-progress").textContent,"匹配 1 步");
  assert.equal(q(s.host,'[data-event="2"]').hidden,true);
  assert.equal(q(s.host,'[data-event="3"]').hidden,false);
  assert.equal(s.pending.length,0);
  click(q(s.host,'[data-filter="model"]'));
  assert.equal(q(s.host,".ga-empty").hidden,false);
  assert(s.activity.locate(2));assert.equal(input.value,"");
  assert.equal(q(s.host,'[data-event="2"]').hidden,false);
  input.value="old-scope";input.oninput();s.activity.render(run({id:"synthetic-B"}));
  assert.equal(input.value,"");assert(!s.host.textContent.includes("old-scope"));
};
scenario.tool_detail_contrasts_evidence_and_preserves_disputes=async()=>{
  const s=setup();
  const events=[event(1,"tool",{tool:"compare_topics",label:"核对引用",subject:"4 条知识",intent:"只取共同支持的归属"})];
  s.activity.render(run({events}));
  assert(s.host.textContent.includes("4 条知识"));
  click(q(s.host,'[data-event="1"] button'));
  s.pending[0].resolve({event:{seq:1},input:{ids:[3]},output:[
    {id:3,title:"黄昏",accepted:["观察时间"],disputed:["天文现象"],proposed:{topics:["观察时间","天文现象"],why:"含时间",quote:"<img src=x>"},
      review:{topics:["观察时间"],why:"同名书稿",quote:"<think>must-not-show</think>"}}
  ]});await settle();
  const result=q(s.host,".ga-results");
  assert(result.textContent.includes("共同支持 · 观察时间"));
  assert(result.textContent.includes("有分歧 · 天文现象"));
  assert(result.textContent.includes("初判 · 观察时间、天文现象"));
  assert(result.textContent.includes("复核 · 观察时间"));
  assert.equal(result.querySelector("img"),null);
  assert(!s.host.textContent.includes("must-not-show"));
  assert.equal(q(s.host,".ga-technical").open,false);
};
scenario.catalog_rows_and_unscored_examples_remain_distinct=async()=>{
  const s=setup();
  const events=[event(1,"tool",{tool:"catalog"}),event(2,"tool",{tool:"test_view"})];
  s.activity.render(run({events}));
  click(q(s.host,'[data-event="1"] button'));
  s.pending[0].resolve({event:{seq:1},output:{columns:["id","title","summary"],found:[[9,"夜空","设备测试"]]}});
  await settle();
  assert(q(s.host,'[data-event="1"] .ga-results').textContent.includes("设备测试"));
  click(q(s.host,'[data-event="2"] button'));
  s.pending[1].resolve({event:{seq:2},output:{tests:[
    {id:9,title:"夜空",passed:true,expected:true,actual:true},
    {id:7,title:"暗房",passed:false,expected:false,actual:true},
    {id:5,title:"景色",manual:true,passed:null,expected:false,actual:false}
  ]}});await settle();
  const table=q(s.host,'[data-event="2"] .ga-results');
  assert(table.textContent.includes("不符合预期 · 应排除 · 已命中"));
  assert(table.textContent.includes("手选例外，不计分"));assert.equal(table.querySelectorAll(".ga-agreed").length,1);
};
scenario.large_result_expands_locally_and_shows_selected_materials=async()=>{
  const s=setup();s.activity.render(run());
  click(q(s.host,'[data-event="2"] button'));
  s.pending[0].resolve({event:{seq:2},output:Array.from({length:9},(_,i)=>({id:i+1,title:"资料"+i,snippet:"合成节选"+i,extra:true}))});
  await settle();
  const list=q(s.host,".ga-results"), toggle=q(s.host,".ga-show-more");
  const visible=()=>list.querySelectorAll("li").filter(li=>!li.hidden).length;
  assert.equal(visible(),6);assert(list.textContent.includes("合成节选"));
  click(toggle);assert.equal(visible(),9);click(toggle);assert.equal(visible(),6);
  assert.equal(s.pending.length,1);
  click(q(s.host,'[data-event="1"] button'));
  s.pending[1].resolve({event:{seq:1},input:{materials:{question:"怎么用",context:"上文",candidates:9,topics:[{name:"操作指引"}]}},
    output:{action:"partial",views:[1],picks:[{id:3,reason:"direct"}]}});
  await settle();
  const facts=q(s.host,'[data-event="1"] .ga-payload dl');
  assert(facts.textContent.includes("部分有依据") && facts.textContent.includes("操作指引"));
  assert(facts.textContent.includes("候选 3 · 直接依据"));
};
scenario.exact_step_number_is_not_a_prefix=async()=>{
  const s=setup();
  s.activity.render(run({events:Array.from({length:12},(_,i)=>event(i+1,"tool"))}));
  const input=q(s.host,".ga-search");
  input.value="#1";input.oninput();
  assert.equal(q(s.host,".ga-progress").textContent,"匹配 1 步");
  assert.equal(q(s.host,'[data-event="1"]').hidden,false);
  assert.equal(q(s.host,'[data-event="10"]').hidden,true);
  assert.equal(s.pending.length,0);
};
scenario.event_row_keeps_expanded_receipt_when_group_is_filtered=async()=>{
  const s=setup(), extra={intent:"统一核对交接资料"};
  s.activity.render(run({events:[event(1,"model"),event(2,"tool",extra),event(3,"tool",{...extra,tool:"read_sources"})]}));
  const row=q(s.host,'[data-event="2"]'),button=q(row,".ga-detail-toggle");
  assert.equal(button.tagName,"BUTTON");
  assert(button.textContent.includes("读取知识材料"));
  assert.equal(row.dataset.shared,"true");
  click(button);click(button);
  assert.equal(button.getAttribute("aria-busy"),"true");
  assert.equal(s.pending.length,1);
  s.pending[0].resolve({event:{seq:2},input:{id:12},output:{text:"合成片段",field:"detail"}});
  await settle();
  assert.equal(button.getAttribute("aria-busy"),"false");
  const input=q(s.host,".ga-search");
  input.value="read_material";input.oninput();
  assert.equal(row.dataset.shared,"false");
  assert.equal(q(row,".ga-detail-toggle"),button);
  assert.equal(button.getAttribute("aria-expanded"),"true");
  assert.equal(q(row,".ga-payload").hidden,false);
  input.value="";input.oninput();
  assert.equal(row.dataset.shared,"true");
  assert.equal(s.pending.length,1);
  click(button);
  assert.equal(q(row,".ga-payload").hidden,true);
};
scenario.model_note_is_explicit_plain_text_and_expires_while_filtered=async()=>{
  const s=setup(), text='核对 <img src=x onerror=bad()>\n第二行 '+ '据'.repeat(125);
  const model=event(1,"model",{thought:text,thought_ttl_ms:800});
  const make=e=>run({events:[e,event(2,"tool",{thought:"no tool note"})]});
  assert.equal(s.activity.thoughtLine(event(3,"model",{reasoning:"not a display field"}),"recap"),"");
  assert.equal(s.activity.thoughtLine({...model,thought:" \n "},"recap"),"");
  assert.equal(s.activity.thoughtLine({...model,thought_ttl_ms:0},"recap"),"");
  assert(s.activity.thoughtLine(model,"recap").includes("ga-note-recap-1"));
  s.activity.render(make(model));
  const note=q(s.host,".ga-thought");
  assert.equal(note.dataset.thoughtSeq,"1");
  assert.equal(s.host.querySelectorAll(".ga-thought").length,1);
  assert.equal(s.host.querySelectorAll("img").length,0);
  assert.equal(note.open,false);
  assert.equal(q(note,".ga-note-body").textContent,text);
  assert(!q(note,".ga-note-preview").textContent.includes("\n"));
  assert(!s.host.textContent.includes("no tool note"));
  note.open=true;
  s.activity.render(make({...model,thought_ttl_ms:500}));
  assert.equal(q(s.host,".ga-thought"),note);
  assert(note.open);
  const button=q(s.host,'[data-event="1"] .ga-detail-toggle');
  click(button);
  s.pending[0].resolve({event:{seq:1},input:{messages:1,thought:"hidden-input"},output:{thought:"hidden-output"}});
  await settle();
  assert(!s.host.textContent.includes("hidden-output"));
  assert(!s.host.textContent.includes("hidden-input"));
  click(q(s.host,'[data-filter="tool"]'));
  s.activity.render(make({...model,thought_ttl_ms:0}));
  assert.equal(s.host.querySelector(".ga-thought"),null);
  assert(!s.host.textContent.includes("第二行"));
  click(q(s.host,'[data-filter="all"]'));
  s.activity.render(make(event(1,"model")));
  assert.equal(q(s.host,'[data-event="1"] .ga-detail-toggle'),button);
  assert.equal(button.getAttribute("aria-expanded"),"true");
  assert.equal(s.pending.length,1);
  s.activity.render(make(model));
  s.activity.render(run({events:[]}));
  assert.equal(s.host.querySelector(".ga-thought"),null);
};
scenario.inline_comparison_uses_receipt_and_keeps_raw_results_folded=async()=>{
  const s=setup(), entry=event(2,"tool",{tool:"compare_classifications"});
  s.activity.render(run({events:[entry]}));
  const wrapper=s.doc.createElement("div");
  wrapper.innerHTML='<button class="compact" data-hint="参数与结果" aria-expanded="false"><span class="ga-action"></span></button><div class="receipt" hidden></div>';
  s.host.append(wrapper);
  const button=q(wrapper,"button"), panel=q(wrapper,".receipt");
  const pending=s.activity.detailsFor(button,entry,panel);
  s.pending[0].resolve({event:{seq:2},output:{data:{
    left:{name:"左侧"},right:{name:"右侧"},shared:{count:1,samples:[{title:"灯塔"}]},
    left_only:{count:0,samples:[]},right_only:{count:4,samples:[{title:"船只"},{title:"<img src=test>"}]}
  }}});
  await pending;
  const table=q(panel,".ga-comparison");
  assert.equal(table.querySelectorAll("dt").length,3);
  assert.deepEqual(table.querySelectorAll("dt").map(e=>e.textContent),["共同条目","仅「左侧」","仅「右侧」"]);
  assert.deepEqual(table.querySelectorAll("dd").map(e=>e.textContent),["1 条 · 灯塔","0 条","4 条 · 船只、<img src=test>"]);
  assert.equal(panel.querySelectorAll("img").length,0);
  assert(!q(panel,".ga-technical").open);
  click(button);assert(panel.hidden);
  click(button);assert(!panel.hidden);
  assert.equal(s.pending.length,1);
};
async function main(){
  const args=process.argv.slice(2);if(args[0]==="--list"){console.log(Object.keys(scenario).join("\n"));return;}
  for(const name of args.length?args:Object.keys(scenario)){assert(scenario[name],"unknown scenario");await scenario[name]();console.log("ok - "+name);}
}
main().catch(e=>{console.error(e.stack||String(e));process.exitCode=1;});
