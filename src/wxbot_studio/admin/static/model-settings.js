/* The form stores concrete choices. Startup inheritance stays intact until the user edits a row. */
window.ModelSettings = function ModelSettings(context) {
  "use strict";
  const {$,icon,esc,num,ms,date,request,toast,field} = StudioConsole;
  const {current,modal,status} = context;
  const panel=$("#chains"), quick=$("#prompt-model");
  const setup=()=>current().data.setup;
  const role=k=>setup().roles.find(r=>r.key===k);
  const choices=()=>setup().models;
  const service=name=>choices().find(m=>m.name===name);
  const slot=m=>({provider:m.name,model:m.model,timeout:Math.round(m.timeout),window:m.window,output:m.output,effort:"default"});
  const keyOf=x=>typeof x==="string"?x:x.provider;
  const rows=k=>{
    const v=current().value[k];
    return (v.length?v:setup()[k]).map(x=>typeof x==="string"?slot(service(x)):{...x});
  };
  const style=k=>current().value.links?.[k]||"own";
  const follows=k=>["follow","primary"].includes(style(k));
  const effectiveRows=k=>{
    const primary=()=>rows("reply");
    return style(k)==="primary"?primary().slice(0,1):style(k)==="follow"?primary():
      style(k)==="append"?[...rows(k),...primary()]:rows(k);
  };
  const mode=()=>location.hash.split("/")[1]||"";
  const option=(v,label,active)=>`<option value="${esc(v)}" ${active?"selected":""}>${esc(label)}</option>`;
  const effortLabels={default:"沿用默认",off:"关闭",low:"低",medium:"中",high:"高"};
  const profile=(m,id)=>m?.profiles?.find(p=>p.id===id);
  const modelName=(m,id)=>{
    const label=profile(m,id)?.label;
    return label&&label!==id?label+" · "+id:id;
  };
  function effortOptions(m,row) {
    const data=profile(m,row.model);
    if(!data)return Object.entries(effortLabels);
    const choices=[["default",effortLabels.default],["off",effortLabels.off]];
    for(const step of data.efforts)choices.push([step.value,step.label+" · "+step.value]);
    if(row.effort&&!choices.some(([v])=>v===row.effort))choices.push([row.effort,row.effort+"（已选）"]);
    return choices;
  }
  function selectModel(row,id) {
    if(row.model===id)return;
    const m=service(row.provider),p=profile(m,id);
    row.model=id;
    const capacity=p||discoveredLimits.get(row.provider)?.get(id);
    if(capacity?.window)row.window=capacity.window;
    if(capacity?.output)row.output=capacity.output;
    if(!["default","off"].includes(row.effort)&&!(p?p.efforts.some(e=>e.value===row.effort):Object.hasOwn(effortLabels,row.effort)))
      row.effort="default";
  }
  const limitFields=[["connect_timeout_s","连接"],["first_response_timeout_s","首响应"],["stall_timeout_s","停滞"]];
  const rowKeys=["provider","model","timeout","window","output","effort","use_streaming",...limitFields.map(([key])=>key)];
  const capabilityFeatures=[["streaming","流式输出"],["stream_usage","流式用量"],["tools","工具调用"]];
  const capabilityAllowed=new Set(capabilityFeatures.map(([key])=>key));
  const capability={op:null,seq:0};
  const secondsText=value=>value===null||value===undefined?"":`${Number(value)} 秒`;
  const hasStreaming=row=>row?.use_streaming===true||row?.use_streaming===false;
  function rowModel(row,source=setup()){
    return row?source.models.find(m=>m.name===row.provider):undefined;
  }
  function inheritedSeconds(row,m,key){
    const raw=m?.[key],total=Number(row?.timeout??m?.timeout);
    const cap=Number.isFinite(total)&&total>0?total:null;
    if(raw!==null&&raw!==undefined&&Number.isFinite(Number(raw))){
      const value=Number(raw);
      return cap===null?value:Math.min(value,cap);
    }
    return cap;
  }
  function inheritedStreaming(m){
    return m&&typeof m.use_streaming==="boolean"?(m.use_streaming?"开启":"关闭"):"关闭";
  }
  function limitReadback(row,m){
    const streaming=row?.use_streaming===true?"开启":row?.use_streaming===false?"关闭":`沿用（${inheritedStreaming(m)}）`;
    const dims=limitFields.map(([key,label])=>{
      const explicit=row?.[key];
      return explicit!==null&&explicit!==undefined?`${label} ${Number(explicit)} 秒`:`${label} 继承（${secondsText(inheritedSeconds(row,m,key))||"随总限"}）`;
    });
    return `流式 ${streaming} · ${dims.join(" · ")}`;
  }
  function orderedRow(row){
    if(!row||typeof row!=="object")return row;
    const result={};
    for(const key of rowKeys){
      if(Object.prototype.hasOwnProperty.call(row,key)&&row[key]!==null&&row[key]!==undefined)result[key]=row[key];
    }
    for(const key of Object.keys(row)){
      if(!rowKeys.includes(key)&&row[key]!==undefined)result[key]=row[key];
    }
    return result;
  }
  const open=new Set(),details=new Set(), discovered=new Map(),discoveredLimits=new Map();
  let onlyConfigured=false;
  const capabilityCancelButton="<button type=\"button\" class=\"btn\" data-close>取消</button>";
  const capabilityConfirmControls="<button type=\"button\" class=\"btn\" data-close>取消</button><button type=\"button\" class=\"btn-primary\" data-cap-probe>确认探测所选能力</button>";
  const capabilityCloseButton="<button type=\"button\" class=\"btn\" data-close>关闭</button>";
  const serviceVersion=name=>{
    const registered=(setup().registry||[]).find(item=>item.name===name);
    if(registered&&Number.isInteger(registered.version)&&registered.version>=0)return registered.version;
    const current=service(name);
    return current&&Number.isInteger(current.version)&&current.version>=0?current.version:0;
  };
  const serviceBinding=name=>{
    const m=service(name);
    if(!m)return "";
    return JSON.stringify([m.name,m.model,m.timeout,m.window,m.output,m.streaming,m.use_streaming,m.connect_timeout_s,m.first_response_timeout_s,m.stall_timeout_s,m.managed]);
  };
  function choiceFor(row){
    const out={};
    for(const key of rowKeys){
      if(!Object.prototype.hasOwnProperty.call(row,key))continue;
      const value=row[key];
      if(value===null||value===undefined)continue;
      out[key]=value;
    }
    return out;
  }
  function capabilityTitle(op){
    const item=role(op.k);
    return "能力状态 · "+(item?item.title:op.k)+(op.n?" · 备用 "+op.n:" · 首选");
  }
  function capabilityBadges(info){
    const badges=[];
    if(info.declared===true)badges.push(["已声明支持","declared"]);
    else if(info.declared===false)badges.push(["已声明不支持","declared"]);
    else badges.push(["未声明","unknown"]);
    let measured=info.probe_status;
    if(!measured&&info.source==="measured")measured=info.status;
    if(measured==="supported")badges.push(["实测支持","supported"]);
    else if(measured==="unsupported")badges.push(["实测不支持","unsupported"]);
    else if(measured==="probe_failed")badges.push(["本次探测失败","failed"]);
    else badges.push(["未探测","untested"]);
    return badges;
  }
  function capabilityViewHtml(view,op){
    const data=view&&typeof view==="object"?view:{};
    const features=data.features&&typeof data.features==="object"?data.features:{};
    const observed=data.matched?(date(data.observed_at)||data.observed_at||"时间未记录"):"未探测";
    const rows=capabilityFeatures.map(([key,label])=>{
      const info=features[key]&&typeof features[key]==="object"?features[key]:{};
      const tags=capabilityBadges(info).map(([text,tone])=>"<span class=\"model-cap-tag is-"+tone+"\">"+esc(text)+"</span>").join("");
      const elapsed=typeof info.elapsed_ms==="number"&&Number.isFinite(info.elapsed_ms)?"<small class=\"model-cap-elapsed\">"+esc(ms(info.elapsed_ms))+"</small>":"";
      return "<li data-cap-feature-status=\""+key+"\"><div class=\"model-cap-feature-head\"><b>"+esc(label)+"</b>"+elapsed+"</div><div class=\"model-cap-tags\">"+tags+"</div></li>";
    }).join("");
    const picks=capabilityFeatures.map(([key,label])=>"<label><input type=\"checkbox\" data-cap-feature value=\""+key+"\" checked> "+esc(label)+"</label>").join("");
    return "<div class=\"model-cap-view\">"+
      "<div class=\"model-cap-meta\"><b>"+esc(op.name)+" / "+esc(data.model_id||op.choice.model)+"</b><span>配置 v"+esc(String(data.config_version===undefined?op.version:data.config_version))+"</span><span>"+(data.matched?"已有匹配实测":"尚未匹配实测")+"</span></div>"+
      "<p class=\"model-cap-observed\">实测时间："+esc(observed)+"</p>"+
      "<ul class=\"model-cap-features\">"+rows+"</ul>"+
      "<fieldset class=\"model-cap-picks\"><legend>选择要探测的能力</legend>"+picks+"</fieldset>"+
      "<p class=\"model-cap-note\">声明来自配置；支持、不支持与探测失败分别记录，声明本身不是实测结论。只有确认后才会发送固定小型探测请求，不执行模型工具。</p>"+
    "</div>";
  }
  function capabilityLoadingHtml(op){
    return "<div class=\"model-cap-view model-cap-loading\" aria-busy=\"true\"><p>正在读取 "+esc(op.name)+" / "+esc(op.choice.model)+" 的能力声明与实测记录…</p><p>尚未发送探测请求。</p></div>";
  }
  function capabilityValid(op){
    try{
      if(!op||op.cancelled||capability.op!==op)return false;
      const data=current().data;
      if(!data||data.account!==op.account)return false;
      if(style(op.k)!==op.style)return false;
      const row=rows(op.k)[op.n];
      if(!row)return false;
      const choice=choiceFor(row);
      return row.provider===op.name&&serviceVersion(row.provider)===op.version&&JSON.stringify(choice)===op.choiceKey&&serviceBinding(row.provider)===op.serviceKey;
    }catch(error){
      return false;
    }
  }
  function cancelCapability(op,close=false){
    if(capability.op===op){
      op.cancelled=true;op.probing=false;capability.op=null;capability.seq+=1;
    }
    if(close&&modal.element&&modal.element.open)modal.element.close();
  }
  function invalidateCapability(close=true){
    const op=capability.op;
    if(op){
      op.cancelled=true;op.probing=false;capability.op=null;capability.seq+=1;
      if(close&&modal.element&&modal.element.open)modal.element.close();
    }
  }
  async function loadCapability(op){
    try{
      const payload={account:op.account,name:op.name,version:op.version,confirm:true,choice:Object.assign({},op.choice)};
      const result=await request("/api/services/capabilities",payload);
      if(capability.op!==op||op.cancelled)return;
      if(!capabilityValid(op)){cancelCapability(op,true);return;}
      op.loading=false;
      op.view=result&&typeof result==="object"?result.view:null;
      modal.show(capabilityTitle(op),capabilityViewHtml(op.view,op),capabilityConfirmControls);
      modal.footer.onclick=event=>onCapabilityFooter(op,event);
    }catch(error){
      if(capability.op!==op||op.cancelled)return;
      if(!capabilityValid(op)){cancelCapability(op,true);return;}
      op.loading=false;
      modal.show(capabilityTitle(op),"<div class=\"model-cap-view\"><p>无法读取能力状态，请关闭后重试；尚未发送任何探测请求。</p></div>",capabilityCancelButton);
      modal.footer.onclick=event=>onCapabilityFooter(op,event);
      field(modal.notice,error&&error.message?error.message:"无法读取能力状态。");
    }
  }
  async function onCapabilityFooter(op,event){
    const target=event&&event.target;
    if(!target||typeof target.closest!=="function")return;
    if(target.closest("[data-close]")){cancelCapability(op,true);return;}
    const probeButton=target.closest("[data-cap-probe]");
    if(!probeButton)return;
    if(capability.op!==op||op.cancelled||op.done)return;
    if(!capabilityValid(op)){cancelCapability(op,true);toast("模型行或账号已变化，请重新查看能力状态。");return;}
    if(op.probing)return;
    const picked=[];
    const checked=modal.body&&typeof modal.body.querySelectorAll==="function"?modal.body.querySelectorAll("input[data-cap-feature]:checked"):[];
    for(const input of checked){
      const value=String(input&&input.value!==undefined?input.value:"");
      if(capabilityAllowed.has(value)&&!picked.includes(value))picked.push(value);
    }
    if(!picked.length){field(modal.notice,"请至少选择一项能力再确认探测。");return;}
    op.probing=true;
    const domButton=modal.footer&&typeof modal.footer.querySelector==="function"?modal.footer.querySelector("[data-cap-probe]"):null;
    const button=domButton||probeButton;
    if(button){button.disabled=true;if(typeof button.setAttribute==="function")button.setAttribute("aria-busy","true");}
    field(modal.notice,"");
    const payload={account:op.account,name:op.name,version:op.version,confirm:true,choice:Object.assign({},op.choice),features:picked.slice()};
    try{
      const result=await request("/api/services/probe",payload);
      if(capability.op!==op||op.cancelled)return;
      if(!capabilityValid(op)){cancelCapability(op,true);return;}
      op.probing=false;op.loading=false;op.done=true;
      op.view=result&&typeof result==="object"?result.view:op.view;
      modal.body.innerHTML=capabilityViewHtml(op.view,op);
      if(modal.footer){
        modal.footer.innerHTML=capabilityCloseButton;
        modal.footer.onclick=event=>onCapabilityFooter(op,event);
      }
    }catch(error){
      if(capability.op!==op||op.cancelled)return;
      if(!capabilityValid(op)){cancelCapability(op,true);return;}
      op.probing=false;
      if(button){button.disabled=false;if(typeof button.removeAttribute==="function")button.removeAttribute("aria-busy");}
      field(modal.notice,error&&error.message?error.message:"本次探测请求未完成，请关闭后重新查看能力状态。");
    }
  }
  function openCapability(k,n){
    if(capability.op){
      if(modal.element&&modal.element.open)return;
      cancelCapability(capability.op,false);
    }
    let row;
    try{row=rows(k)[n];}catch(error){return;}
    if(!row||follows(k)){toast("请先选择具体模型。");return;}
    const choice=choiceFor(row);
    if(!choice.provider||!choice.model){toast("请先选择服务商和模型。");return;}
    const op={k,n,account:current().data.account,name:row.provider,version:serviceVersion(row.provider),choice,style:style(k),choiceKey:JSON.stringify(choice),serviceKey:serviceBinding(row.provider),loading:true,probing:false,done:false,cancelled:false,view:null};
    capability.op=op;
    modal.show(capabilityTitle(op),capabilityLoadingHtml(op),capabilityCancelButton);
    modal.footer.onclick=event=>onCapabilityFooter(op,event);
    loadCapability(op);
  }
  if(modal.element&&typeof modal.element.addEventListener==="function"){
    modal.element.addEventListener("close",()=>{const op=capability.op;if(op){op.cancelled=true;op.probing=false;capability.op=null;capability.seq+=1;}});
  }

  let account,lastHash,dragging;
  const fresh=m=>discovered.get(m.name)||m.ids||[];
  const caption=(item,n)=>item.title+(n?"备用 "+n:"首选");
  const button=(action,label,off=false,help="")=>`<button type="button" class="model-link" data-m="${action}" ${help?`aria-label="${esc(help)}"`:""} ${off?"disabled":""}>${label}</button>`;
  const number=(k,v,min,max,title)=>`<input type="number" step="1" min="${min}" max="${max}" value="${esc(v)}" data-slot="${k}" aria-label="${esc(title)}" inputmode="numeric" required>`;
  const inlineOpen=new Set(),localRows=new Map(),sorting=new Set();
  const state=k=>context.pending?.(k)||"";
  const stageNote=k=>`<span class="stage-state" data-stage-state="${k}">${state(k)}</span>`;
  const search=PublicSearch({...context,render});
  const services=ModelServices({...context,slot,rows,effectiveRows,choices,service,button,fresh,discovered,discoveredLimits,selectModel,modelName,render,inline});
  function describe(k,v,s) {
    const main=v.reply.length?v.reply:s.reply;
    const local=v[k].length?v[k]:s[k];
    const kind=v.links?.[k];
    const a=kind==="primary"?main.slice(0,1):kind==="follow"?main:kind==="append"?[...local,...main]:local;
    return (kind?s.links[kind]+"\n":"")+(a.map(x=>{
      const m=s.models.find(m=>m.name===keyOf(x));
      const row=typeof x==="string"&&m?slot(m):x;
      const effort=effortOptions(m,row).find(([v])=>v===row.effort)?.[1]||row.effort;
      return typeof row==="string"?row:`${row.provider} / ${modelName(m,row.model)} · ${row.timeout} 秒 · 窗口 ${num(row.window)} · 最大输出 ${num(row.output)} · 思考 ${effort} · ${limitReadback(row,rowModel(row,s)||m)}`;
    }).join("\n→ ")||(s.roles.find(r=>r.key===k)?.chat?"未设置":"本机试验 · "+s.fixed_model));
  }
  function reset(data){
    invalidateCapability(true);
    search.reset(data);
    localRows.clear();
    if(account!==data.account){
      open.clear(); details.clear(); discovered.clear();inlineOpen.clear();sorting.clear();
      discoveredLimits.clear();onlyConfigured=false;
      account=data.account;
      lastHash=null;
    }
  }
  function providerSelect(r,i,row) {
    const title=caption(r,i);
    return `<select data-slot="provider" aria-label="${title}服务商">
      ${!i&&!r.chat?option("","本机试验",!row):!row?option("","选服务商",true):""}
      ${choices().map(m=>option(m.name,m.name,m.name===row?.provider)).join("")}
      <option value="+new">＋ 添加服务商…</option>
    </select>`;
  }
  function modelSelect(r,i,row) {
    const title=caption(r,i);
    const models=row? [service(row.provider)] : choices();
    const ids=m=>[...new Set([m.model,...(m.profiles||[]).map(p=>p.id),...(onlyConfigured?[]:fresh(m))])];
    let items=[];
    if(row){
      items=[...new Set([row.model,...ids(models[0])])].map(id=>option(id,modelName(models[0],id),id===row.model));
    } else {
      items.push(option("",r.chat?"选择模型":setup().fixed_model,true));
      models.forEach((m,j)=>{
        items.push(`<optgroup label="${esc(m.name)}">${ids(m).map(id=>option(`${j}|${id}`,modelName(m,id),false)).join("")}</optgroup>`);
      });
    }
    return `<select data-slot="model" aria-label="${title}模型" title="${esc(row?.model||"选择首选模型")}">
      ${items.join("")}
      ${row?'<option value="+manual">手动输入模型 ID…</option><option value="+list">获取可用模型…</option>':""}
    </select>`;
  }
  function fields(r,i,row,small=false) {
    const title=caption(r,i);
    return `<label class="model-provider"><span>服务商</span>${providerSelect(r,i,row)}</label>
      <label class="model-id"><span>模型</span>${modelSelect(r,i,row)}</label>
      ${small?"":`<label class="model-time"><span>超时</span><div>${row?number("timeout",row.timeout,1,1800,title+"超时秒数"):'<input disabled value="—" aria-label="使用默认超时">'}<i>秒</i></div></label>`}`;
  }
  function advanced(r,i,row) {
    if(!row||!details.has(r.key+"-"+i))return "";
    const title=caption(r,i),m=rowModel(row),p=profile(m,row.model);
    return `<div class="model-advanced">
      <label>上下文窗口${number("window",row.window,256,10000000,title+"上下文窗口")}</label>
      <label>最大输出${number("output",row.output,1,9999999,title+"最大输出")}</label>
      <label>思考强度<select aria-label="${title}思考强度" data-slot="effort">${effortOptions(m,row).map(([v,label])=>option(v,label,v===row.effort)).join("")}</select></label>
      <div class="model-tools">${button("manual","手填 ID")}${button("probe","测试连接")}</div>
      <small>${p?`登记能力 · ${p.inputs.includes("image")?"文本及图片":"文本"} · 窗口 ${num(p.window)} · 输出 ${num(p.output)} ${row.window!==p.window||row.output!==p.output?button("apply-profile","使用登记参数"):""}`:"窗口和最大输出以 token 计。切换模型后请核对参数。"} 部分服务不接受思考强度，遇到不兼容可选“沿用默认”。</small>
    </div>`;
  }
  function limitControls(r,i,row){
    const title=caption(r,i),m=rowModel(row),fallback=inheritedStreaming(m);
    const dims=limitFields.map(([key,label])=>{
      const explicit=row[key]!==null&&row[key]!==undefined;
      const inherited=secondsText(inheritedSeconds(row,m,key))||"随总限";
      return `<label><span>${label}（秒）</span><input type="number" step="any" min="0.01" max="1800" inputmode="decimal" data-slot="${key}" aria-label="${esc(title+label+"超时秒数，留空继承服务默认")}" value="${explicit?esc(row[key]):""}" placeholder="${esc("继承 "+inherited)}"></label>`;
    }).join("");
    return `<div class="model-limits">
      <label><span>流式输出</span><select data-slot="use_streaming" aria-label="${esc(title+"流式输出")}">
        ${option("",`沿用服务默认（${fallback}）`,!hasStreaming(row))}
        ${option("1","开启",row.use_streaming===true)}
        ${option("0","关闭",row.use_streaming===false)}
      </select></label>${dims}
      <small class="model-limits-note">留空继承服务默认，各项不超过单次总限 ${esc(secondsText(row.timeout)||"（待填）")}。</small>
    </div>`;
  }
  function grip(){
    return '<span class="model-grip" draggable="true" aria-hidden="true" title="拖动调整顺序">⠿</span>';
  }
  function modeSelector(r){
    if(r.key==="reply"||!setup().links)return "";
    return `<label class="model-mode">调用方式<select data-mode="${r.key}" aria-label="${r.title}调用方式">
      ${option("own","独立设置",!follows(r.key))}
      ${option("follow","跟随主回复整条链",style(r.key)==="follow")}
      ${option("primary","只用主回复首选",style(r.key)==="primary")}
    </select></label>`;
  }
  function steps(r){
    const a=effectiveRows(r.key);
    if(!a.length)return "";
    const pending=state(r.key)||(style(r.key)!=="own"&&state("reply"));
    return `<div class="model-order"><span>${pending?"应用后顺序":"实际顺序"}</span><ol>${a.map((x,i)=>
      `<li>${esc(x.provider)} / ${esc(modelName(rowModel(x),x.model))} · ${num(x.timeout)} 秒</li>`).join("")}</ol></div>`;
  }
  function selection(r,compact=false){
    const a=effectiveRows(r.key),first=a[0];
    if(!follows(r.key))return fields(r,0,first,compact);
    return `<div class="model-follow-target">${first?`<span>${esc(first.provider)}</span><b>${esc(modelName(rowModel(first),first.model))}</b> <small>${num(first.timeout)} 秒</small>`:"请先配置主回复"}</div>`;
  }
  function backstop(r){
    if(r.key==="reply"||!setup().links||follows(r.key)||!rows(r.key).length)return "";
    return `<label class="return-chain"><input type="checkbox" data-backstop="${r.key}" aria-label="${r.title}失败后回到主链" ${style(r.key)==="append"?"checked":""}>
      本阶段全部失败后，按主回复顺序再试</label>`;
  }
  function stage(r,compact=false){
    const k=r.key,a=rows(k),first=a[0],explicit=current().value[k].length>0;
    const prefix=compact?"inline-":"", more=prefix+"more-"+k;
    const following=follows(k);
    const expanded=compact?inlineOpen.has(k):open.has(k),aux=!r.chat;
    const scope=following?(style(k)==="primary"?"跟随首选":"跟随主链"):style(k)==="append"?"独立 + 回主链":explicit?"已指定":(aux?"本机试验":"沿用启动配置");
    const chain=effectiveRows(k),count=chain.length-1;
    const summary=chain.length?chain[0].provider+" / "+modelName(rowModel(chain[0]),chain[0].model):aux?"本机试验 · "+setup().fixed_model:"待选择";
    const compactOrder=sorting.has(k)&&!following&&a.length>1;
    const label=caption(r,0);
    const ids=first&&fresh(service(first.provider));
    const absent=!following&&ids?.length&&!ids.includes(first.model);
    const exact=absent && ids.find(id=>id==="cn:"+first.model);
    const callLabel=compact?"编辑调用链":count>0?`备用 ${count} · 参数`:"备用与参数";
    const toggle=`<button type="button" class="model-expand" data-m="toggle" aria-controls="${more}" aria-expanded="${expanded}" aria-label="${r.title}${compact?"编辑调用链":"备用与参数"}">${expanded?"收起":callLabel} ${icon("down")}</button>`;
    return `<article class="model-stage ${compact?"model-inline":""} ${expanded?"is-expanded":""} ${compactOrder?"is-sorting":""}" data-task="${k}" id="${prefix}task-${k}">
      ${compact?`<div class="inline-top"><b>${r.title}模型</b>${stageNote(k)}
          ${expanded?"":`<span class="inline-summary" title="${esc(summary)}">${esc(summary)}</span>${count>0?`<small>${count} 个备用</small>`:""}`}${toggle}</div>
        ${expanded?`${modeSelector(r)}<div class="prompt-choice" data-pos="0">${selection(r,true)}</div>`:""}`:`<div class="model-row model-main" data-pos="0">
        <div class="model-heading">${!following&&expanded&&a.length>1?grip():""}<strong>${r.title}</strong><small>${scope}${stageNote(k)}</small></div>
        ${selection(r)}
        ${toggle}
      </div>`}
      ${absent?`<div class="model-warning">当前 ID 不在最近获取的清单中。${exact?button("match","改为 "+esc(exact)):"可向服务商核对自定义 ID。"}</div>`:""}
      <div class="model-more" id="${more}" ${expanded?"":"hidden"}>
        ${expanded?`${compact?"":`<div class="model-intent"><p>${esc(r.help)}</p><a class="text-link" href="#persona/${r.prompt}">编辑提示词 ${icon("arrow")}</a></div>${modeSelector(r)}`}
        ${following?`<p>跟随设置会随主回复变化。<a href="#models/reply" class="text-link">调整主回复 →</a></p>`:`
        ${first?`<div class="model-first" data-pos="0">
          ${compact?`<label class="inline-time">首选超时（秒）${number("timeout",first.timeout,1,1800,label+"超时秒数")}</label>`:""}
          ${a.length>1?`<button type="button" class="model-link sort-mode" data-m="sort" aria-pressed="${compactOrder}">${compactOrder?"显示全部参数":"紧凑排序"}</button>`:""}
          <div class="model-tools">${button("details",details.has(k+"-0")?"收起首选参数":"首选参数",false,label+"参数")}${button("list","获取模型")}${button("probe","测试首选",false,label+"测试连接")}
          ${button("capability","能力状态",false,label+"能力状态与探测")}
          ${a.length>1?button("remove","移除首选"):""}</div>
          ${limitControls(r,0,first)}
          ${advanced(r,0,first)}
        </div>`:`<p>${aux?"默认由本机试验通道处理。请先选上方服务商，再设置超时和备用。":"先添加服务商，才能选择首选和备用模型。"}</p>`}
        ${a.slice(1).map((row,j)=>{
          const i=j+1, label=caption(r,i);
          return `<div class="backup-entry" data-pos="${i}">
            <div class="model-row">
              <div class="model-heading">${grip()}<strong>备用 ${i}</strong>${button("primary","设为首选",false,label+"设为首选")}</div>
              ${fields(r,i,row)}
              ${button("details",details.has(k+"-"+i)?"收起参数":"更多参数",false,label+"参数")}
            </div>
            <div class="model-tools backup-tools">
              ${button("up","↑ 上移",false,label+"上移")}
              ${button("down","↓ 下移",i===a.length-1,label+"下移")}
              ${button("capability","能力状态",false,label+"能力状态与探测")}
              ${button("remove","移除",false,label+"移除")}
            </div>${limitControls(r,i,row)}${advanced(r,i,row)}</div>`;
        }).join("")}
        <div class="model-actions">
          ${first?button("add","＋ 添加备用",a.length>=setup().model_limit,r.title+"添加备用"):""}
          ${explicit?button("reset",r.chat?"沿用启动配置":"恢复本机试验"):""}
          <small>${first&&a.length>1?"可拖动调整顺序。重复项会再次请求，窗口不足时跳过。":first?"当前只尝试首选。":""}</small>
        </div>${backstop(r)}`}
        ${steps(r)}
        ${compact?`<a href="#models/${r.key}" class="text-link">查看全部阶段与服务商 ${icon("arrow")}</a>`:""}`:""}
      </div>
    </article>`;
  }
  function group(chat) {
    return `<section class="settings-panel model-group">
      <div class="model-group-head"><h3>${icon(chat?"records":"bot")}${chat?"群聊回复":"知识治理与后台任务"}</h3>
      <p>${chat?"先规划检索和工具，按需搜索，最后由主回复写字。":setup().task_routing?"各任务独立选择。使用账号模型前，在任务预览里核对实际服务和数据范围。":"可先保存偏好，执行接入中。当前实际任务仍使用本机试验通道。"}</p></div>
      <div class="model-row model-labels" aria-hidden="true"><span>${chat?"回复阶段":"任务"}</span><span>首选服务商</span><span>首选模型</span><span>超时</span><span>故障切换</span></div>
      ${setup().roles.filter(r=>r.chat===chat).map(r=>stage(r)).join("")}
    </section>`;
  }
  function inline() {
    const field=current().fieldName;
    const relevant=setup().roles.filter(r=>r.prompt===field||
      (r.key==="router"&&field==="search_guidance")||(r.key==="reply"&&["reminder","expression"].includes(field)));
    quick.innerHTML=relevant.map(r=>stage(r,true)).join("")+(field==="search_guidance"?'<a href="#models/search" class="text-link">设置公开搜索服务 →</a>':"");
  }
  function render(){
    if(capability.op&&!capabilityValid(capability.op))invalidateCapability(true);
    const tab=mode()==="services"?"services":mode()==="search"?"search":"stages";
    const anchor=role(mode())?.key;
    if(lastHash!==location.hash&&anchor)open.add(anchor);
    lastHash=location.hash;
    const link=(id,label)=>`<a href="#models${id==="stages"?"":"/"+id}" ${tab===id?'aria-current="page"':""}>${label}</a>`;
    panel.innerHTML=`<div class="model-bar"><nav aria-label="模型设置">
      ${link("stages","按阶段选模型")}${link("services","服务商 <span>"+choices().length+"</span>")}${link("search","公开搜索"+(tab!=="search"&&search.dirty&&search.dirty()?'<span class="stage-state">未保存</span>':""))}
      </nav>${tab==="stages"?`<label class="service-check" title="保留服务商默认模型、已登记模型和当前选择"><input type="checkbox" id="only-configured" ${onlyConfigured?"checked":""}>只看已登记</label>
        <select id="stage-jump" aria-label="定位模型阶段"><option value="">定位阶段…</option>
        ${setup().roles.map(r=>option(r.key,r.title,false)).join("")}</select>`:""}
      ${tab!=="search"?'<button class="btn" data-m="create">＋ 添加服务商</button>':""}</div>
      ${tab==="stages"?`${!choices().length?'<div class="notice-bar">还没有可选服务，请先添加一项。</div>':""}
      ${group(true)}${group(false)}
      <p class="model-caption">仅影响当前 Studio 账号。手填试聊和群聊预演使用独立的本机试验通道。调整 <a href="#persona/recent" class="text-link">连续群聊</a> · <a href="#persona/retention" class="text-link">诊断留存</a></p>`:
      tab==="services"?services.view():search.view()}`;
  }

  function set(k,a,redraw=true){
    invalidateCapability(true);
    current().value[k]=a.map(x=>typeof x==="string"?x:orderedRow(x));
    if(!a.length&&style(k)==="append")delete current().value.links[k];
    status();
    if(redraw){
      const active=document.activeElement;
      const focus=active?.dataset.slot, n=active?.closest("[data-pos]")?.dataset.pos;
      const target=quick.contains(active)?quick:panel;
      inline();render();
      if(focus&&n!==undefined){
        const stage=target.querySelector(`[data-task="${k}"]`);
        stage?.querySelector(`[data-pos="${n}"] [data-slot="${focus}"]`)?.focus({preventScroll:true});
      }
    }
  }
  function position(el){
    const k=el.closest("[data-task]")?.dataset.task;
    const n=Number(el.closest("[data-pos]")?.dataset.pos||0);
    return {k,n,a:k?rows(k):[]};
  }
  function manual(k,n,a){
    modal.show(role(k).title+" · 手动输入模型",
      `<p>${esc(a[n].provider)} · 新的 ID 仅用于这个位置，保存前请核对模型支持的窗口。</p>
      <label class="model-entry">模型 ID<input id="manual-id" value="${esc(a[n].model)}" maxlength="180" autocomplete="off" spellcheck="false"></label>`,
      '<button class="btn" data-close>取消</button><button class="btn-primary" id="manual-save">使用此模型</button>');
    const input=$("#manual-id");input.select();
    $("#manual-save").onclick=()=>{
      if(!input.value.trim()){input.focus();return;}
      selectModel(a[n],input.value.trim());
      modal.element.close();set(k,a);
    };
    input.onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing)$("#manual-save").click();};
  }
  function changed(e){
    if(e.target.id==="only-configured"&&e.type==="change"){
      onlyConfigured=e.target.checked;
      update();$("#only-configured")?.focus({preventScroll:true});return;
    }
    if(e.target.id==="stage-jump"&&e.type==="change"&&role(e.target.value)){
      const k=e.target.value;
      if(mode()===k){
        open.add(k);render();
        $("#task-"+k)?.scrollIntoView({block:"start"});
      }else location.hash="#models/"+k;
      return;
    }
    const modeKey=e.target.dataset.mode;
    const back=e.target.dataset.backstop;
    if((modeKey||back)&&e.type==="change"){
      const links=current().value.links;
      if(back){
        if(e.target.checked)links[back]="append";else delete links[back];
        set(back,rows(back));return;
      }
      if(e.target.value==="own"){
        delete links[modeKey];
        const own=localRows.get(modeKey)||[];
        localRows.delete(modeKey);
        set(modeKey,own);
      }else{
        if(!follows(modeKey))localRows.set(modeKey,current().value[modeKey]);
        links[modeKey]=e.target.value;
        set(modeKey,[]);
      }
      return;
    }
    const field=e.target.dataset.slot;
    if(!field)return;
    const {k,n,a}=position(e.target);
    const key=e.target.value;
    if(e.target.type==="number"){
      if(e.type==="change")return;
      if(limitFields.some(([slot])=>slot===field)){
        const text=String(key).trim();
        if(text==="")delete a[n][field];
        else{
          const seconds=Number(text);
          if(!Number.isFinite(seconds))return;
          a[n][field]=seconds;
        }
      }else a[n][field]=key===""?null:Number(key);
      set(k,a,false);
      const stage=e.target.closest(".model-stage");
      const heading=stage.querySelector(".model-heading small");
      if(heading&&style(k)==="own")heading.innerHTML="已指定"+stageNote(k);
      const order=stage.querySelector(".model-order");
      if(order)order.outerHTML=steps(role(k));
      if(field==="timeout"){
        const limits=stage.querySelector(`[data-pos="${n}"] .model-limits`);
        if(limits)limits.outerHTML=limitControls(role(k),n,orderedRow(a[n]));
      }
      if(k==="reply"){
        panel.querySelectorAll(".model-stage").forEach(node=>{
          const linked=node.dataset.task;
          if(current().value.links?.[linked])node.outerHTML=stageFromKey(linked);
        });
      }
      return;
    }
    if(e.type!=="change")return;
    if(field==="use_streaming"){
      if(key==="1"||key==="true")a[n].use_streaming=true;
      else if(key==="0"||key==="false")a[n].use_streaming=false;
      else delete a[n].use_streaming;
      set(k,a);return;
    }
    if(key==="+new"){
      e.target.value=a[n]?.provider||"";services.editor();return;
    }
    if(field==="provider"){
      if(!key){set(k,[]);return;}
      a[n]=slot(service(key));
      const ids=fresh(service(key));
      if(!profile(service(key),a[n].model)&&ids.length&&!ids.includes(a[n].model)&&ids.includes("cn:"+a[n].model))selectModel(a[n],"cn:"+a[n].model);
    } else if(field==="model"&&!a[n]&&key.includes("|")){
      const split=key.indexOf("|");a[n]=slot(choices()[Number(key.slice(0,split))]);selectModel(a[n],key.slice(split+1));
    } else if(field==="model"&&(key==="+manual"||key==="+list")){
      e.target.value=a[n].model;
      if(key==="+manual")manual(k,n,a);
      else services.list(service(a[n].provider),k,n);
      return;
    } else if(field==="model"&&a[n])selectModel(a[n],key);
    else if(a[n])a[n][field]=key;
    set(k,a);
  }
  [panel,quick].forEach(container=>{
    container.addEventListener("input",changed);
    container.addEventListener("change",changed);
  });
  const stageFromKey=k=>stage(role(k));
  function update(){inline();render();}
  [panel,quick].forEach(container=>container.addEventListener("click",e=>{
    const control=e.target.closest("button[data-m]");
    if(!control||control.disabled)return;
    const act=control.dataset.m;
    const {k,n,a}=position(control);
    if(!k){services.handle(control,act);return;}
    const item=k+"-"+n;
    if(act==="toggle"){
      const active=container===quick?inlineOpen:open;
      if(active.has(k))active.delete(k);else active.add(k);
      update();
      container.querySelector(`[data-task="${k}"] .model-expand`)?.focus({preventScroll:true});
      return;
    }
    if(act==="details"){
      if(details.has(item))details.delete(item);else details.add(item);
      update();
      container.querySelector(`[data-task="${k}"] [data-pos="${n}"] [data-m="details"]`)?.focus({preventScroll:true});
      return;
    }
    if(act==="sort"){
      if(sorting.has(k))sorting.delete(k);else sorting.add(k);
      update();
      container.querySelector(`[data-task="${k}"] [data-m="sort"]`)?.focus({preventScroll:true});
      return;
    }
    if(act==="manual"){manual(k,n,a);return;}
    if(act==="list"){services.list(service(a[n].provider),k,n);return;}
    if(act==="capability"){openCapability(k,n);return;}
    if(act==="probe"){services.probe(a[n]);return;}
    if(act==="reset"){set(k,[]);return;}
    if(act==="apply-profile"){
      const p=profile(rowModel(a[n]),a[n].model);
      if(p){a[n].window=p.window;a[n].output=p.output;set(k,a);}
      return;
    }
    if(act==="match")selectModel(a[0],"cn:"+a[0].model);
    if(act==="add"){
      if(a.length>=setup().model_limit)return;
      const next=choices().find(m=>!a.some(v=>v.provider===m.name));
      a.push(next?slot(next):{...a.at(-1)});
    }
    if(act==="primary")a.unshift(a.splice(n,1)[0]);
    if(act==="remove")a.splice(n,1);
    if(act==="up"||act==="down"){
      const to=n+(act==="up"?-1:1);
      [a[to],a[n]]=[a[n],a[to]];
    }
    clearDetails(k);
    set(k,a);
    if(act==="add"){
      const el=$((container===quick?"#inline-task-":"#task-")+k+' [data-pos="'+(a.length-1)+'"] [data-slot="provider"]');
      el?.focus({preventScroll:true});el?.scrollIntoView({block:"nearest"});
    }
  }));
  function endDrag(){
    dragging=null;
    $$(".drop-choice").forEach(node=>node.classList.remove("drop-choice"));
  }
  [panel,quick].forEach(container=>{
  container.addEventListener("dragstart",e=>{
    const grip=e.target.closest(".model-grip");
    if(!grip)return;
    const {k,n}=position(grip);
    dragging={k,n};
    e.dataTransfer.effectAllowed="move";
    e.dataTransfer.setData("text/plain",String(n));
  });
  container.addEventListener("dragover",e=>{
    if(!dragging)return;
    const entry=e.target.closest("[data-pos]");
    $$(".drop-choice").forEach(node=>node.classList.remove("drop-choice"));
    if(!entry||position(entry).k!==dragging.k)return;
    e.preventDefault();e.dataTransfer.dropEffect="move";
    if(position(entry).n!==dragging.n)entry.classList.add("drop-choice");
  });
  container.addEventListener("drop",e=>{
    if(!dragging)return;
    e.preventDefault();
    const entry=e.target.closest("[data-pos]");
    const from=dragging;endDrag();
    if(!entry)return;
    const {k,n,a}=position(entry);
    if(k!==from.k||n===from.n)return;
    a.splice(n,0,a.splice(from.n,1)[0]);
    clearDetails(k);set(k,a);
  });
  container.addEventListener("dragend",endDrag);
  });
  function clearDetails(k){
    for(const v of details)if(v.startsWith(k+"-"))details.delete(v);
  }
  return {render,inline,reset,describe,searchDirty:search.dirty};
};
