window.ModelServices = function ModelServices(ctx) {
  "use strict";
  const {$,esc,num,ms,icon,request,toast,field}=StudioConsole;
  const {current,modal,run,reload,render,slot,rows,choices,service,button,fresh,discovered,discoveredLimits,selectModel,modelName}=ctx;
  const records=()=>current().data.setup.registry;
  const managed=name=>records().find(m=>m.name===name);
  const base=name=>({account:current().data.account,name,version:managed(name)?.version||0,confirm:true});
  const perform=ctx.perform || (async (action,data)=>{
    const result=await request("/api/services/"+action,data);
    if(action==="save" && typeof BroadcastChannel==="function"){
      // The original task tab must re-authorize and reload its own metadata.
      try {
        const channel=new BroadcastChannel("studio-govern-registry");
        channel.postMessage({account:data.account});
        channel.close();
      } catch {} // A completed save must not be retried for a notification failure.
    }
    return result;
  });
  const cancel='<button class="btn" data-close>取消</button>';
  function remember(name,{models,limits=[]}){
    discovered.set(name,models);
    discoveredLimits.set(name,new Map(limits.map(item=>[item.id,item])));
  }
  function view(){
    const hidden=records().filter(m=>!m.enabled);
    return `<section class="settings-panel model-catalog">
      <div class="model-group-head"><h3>${icon("models")}可用服务商</h3><p>服务商与密钥单独保存。添加后，请在对应阶段选择模型。</p></div>
      <div class="vendor-grid">${choices().map(m=>{
        const info=managed(m.name);
        const which=current().data.setup.roles.filter(r=>ctx.effectiveRows(r.key).some(x=>x.provider===m.name));
        return `<section class="model-vendor" data-provider="${esc(m.name)}">
          <div class="model-vendor-title"><h4>${esc(m.name)}</h4>
            <span class="console-small ${m.auth?"good":""}">${m.auth?"已配密钥":"未配密钥"}</span><small>${info?"本账号添加":"启动配置"}</small></div>
          <div class="model-vendor-details">${info?`<code>${esc(info.address)}</code>`:m.local?"本机反代":"地址由本机配置管理"}
             <span>默认模型　${esc(modelName(m,m.model))}</span><span>窗口 ${num(m.window)}　输出 ${num(m.output)}　超时 ${num(m.timeout)} 秒</span></div>
          ${m.profiles?.length?`<ul class="service-summary">${m.profiles.map(p=>`<li><b title="${esc(p.id)}">${esc(p.label)}</b><span>${formatTokens(p.window)} / ${formatTokens(p.output)}</span><span>${p.inputs.includes("image")?"图文":"文本"}${p.efforts.length?" · "+p.efforts.length+" 档":""}</span></li>`).join("")}</ul>`:""}
          <p class="vendor-usage">${which.length?"当前表单 "+which.map(r=>`<a class="text-link" href="#models/${r.key}">${esc(r.title)}</a>`).join(""):"当前表单尚未选用此服务。"}</p>
          <div class="model-tools">${button("list","获取可用模型")}${button("probe","测试连接")}
          ${info?button("edit","编辑模型与凭据")+button("disable","停用"):""}</div>
          ${fresh(m).length?`<details class="vendor-ids"><summary>查看 ${num(fresh(m).length)} 个模型 ID</summary><ol>${fresh(m).map(id=>`<li><code>${esc(id)}</code></li>`).join("")}</ol></details>`:
          "<small>尚未获取服务清单。可直接在阶段选择器手动输入 ID。</small>"}
        </section>`;
      }).join("")||"<p>尚未登记服务商。</p>"}</div>
      ${hidden.length?`<h3>已停用 · ${hidden.length}</h3>${hidden.map(m=>`<div class="model-vendor-title" data-provider="${esc(m.name)}"><h4>${esc(m.name)}</h4><small>${esc(m.model)}</small>${button("enable","重新启用")}</div>`).join("")}`:""}
      <p>启动配置由本机文件管理。恢复账号设置不会删除新增服务或密钥。获取清单只读模型信息，连接测试会单独请求一次。</p>
    </section>`;
  }
  // Decimal units, matching the values in the provider's configuration.
  const formatTokens=n=>!n?"":n%1000000===0?n/1000000+"M":n%1000===0?n/1000+"K":String(n);
  function tokens(text) {
    const match=/^(\d+)(?:\.(\d{1,6}))?\s*([km])?$/i.exec(text.trim());
    if(!match)return NaN;
    const places={k:3,m:6}[match[3]?.toLowerCase()]||0;
    const decimal=(match[2]||"").replace(/0+$/,"");
    return decimal.length>places?NaN:Number(match[1]+decimal.padEnd(places,"0"));
  }
  function effortRow(step={}) {
    return `<div class="effort-pair">
      <input aria-label="档位显示名" maxlength="32" placeholder="例如 深度" data-step="label" value="${esc(step.label)}" required>
      <input aria-label="API 参数值" maxlength="32" spellcheck="false" placeholder="例如 high" data-step="value" value="${esc(step.value)}" required>
      <button type="button" aria-label="删除此档位" data-a="remove-step">移除</button></div>`;
  }
  function profileCard(model,isDefault) {
    const steps=model.efforts||[];
    return `<article class="service-model">
      <div class="service-row">
        <button type="button" data-a="expand" aria-expanded="false">${icon("down")}<b></b><small></small></button>
        <label class="service-check"><input type="radio" name="primary" ${isDefault?"checked":""}>默认</label>
        <button type="button" data-a="remove-model" aria-label="移除此模型">移除</button>
      </div>
      <div class="service-model-options" hidden>
        <div class="service-pair">
          <label>模型 ID<input data-profile-field="id" maxlength="180" value="${esc(model.id)}" placeholder="实际请求的模型 ID" required spellcheck="false"></label>
          <label>显示名称<input data-profile-field="label" maxlength="80" value="${esc(model.label)}" placeholder="默认使用模型 ID"></label>
          <label>上下文窗口<input data-profile-field="window" maxlength="24" value="${formatTokens(model.window)}" placeholder="例如 1M" required></label>
          <label>最大输出 token<input data-profile-field="output" maxlength="24" value="${formatTokens(model.output)}" placeholder="例如 128K" required></label>
        </div>
        <div class="model-inputs">
          <span>输入类型</span><label class="service-check"><input type="checkbox" disabled checked>文本</label>
          <label class="service-check"><input type="checkbox" data-profile-field="image" ${model.inputs?.includes("image")?"checked":""}>图片</label>
          <small>仅记录模型能力</small>
        </div>
        <div class="effort-header"><label class="service-check">思考档位<input type="checkbox" role="switch" data-profile-field="reasoning" ${steps.length?"checked":""}></label></div>
        <div class="effort-editor" ${steps.length?"":"hidden"}>
          <div class="effort-pair"><span>显示名称</span><span>API 参数值</span></div>
          <div class="effort-rows">${steps.map(effortRow).join("")}</div>
          <button type="button" class="model-link" data-a="add-step">＋ 添加档位</button>
        </div>
      </div>
    </article>`;
  }
  const fieldOf=(card,key)=>card.querySelector(`[data-profile-field="${key}"]`);
  function expand(card,open) {
    card.querySelector("[data-a=expand]").setAttribute("aria-expanded",String(open));
    card.querySelector(".service-model-options").hidden=!open;
  }
  function reject(input,message) {
    const card=input.closest(".service-model");
    if(card)expand(card,true);
    const section=input.closest("details");
    if(section)section.open=true;
    input.setCustomValidity(message);
    input.reportValidity();
    input.setCustomValidity("");
    throw new Error(message);
  }
  function readProfiles(cards) {
    const ids=new Set();
    return cards.map((card,i)=>{
      const get=key=>fieldOf(card,key), val=key=>get(key).value.trim();
      const id=val("id"),win=tokens(val("window")),out=tokens(val("output"));
      if(!id||ids.has(id))reject(get("id"),"请填写不重复的模型 ID。");
      ids.add(id);
      const label=val("label")||(/^[\p{L}\p{N}_ .+:@/()（）\[\]：·-]{1,80}$/u.test(id)?id:"模型 "+(i+1));
      if(!Number.isInteger(win)||win<256||win>10000000)reject(get("window"),"上下文需为 256 到 10M 的整数，可用 K 或 M。");
      if(!Number.isInteger(out)||out<1||out>=win)reject(get("output"),"最大输出需为小于上下文窗口的正整数。");
      const efforts=[];
      if(get("reasoning").checked){
        for(const row of card.querySelectorAll(".effort-rows .effort-pair")){
          const name=row.querySelector("[data-step=label]"),api=row.querySelector("[data-step=value]");
          const label=name.value.trim(),value=api.value.trim();
          if(!label||efforts.some(e=>e.label===label))reject(name,"请填写不重复的档位名称。");
          if(!/^[a-z][a-z0-9_-]{0,31}$/.test(value)||["default","off"].includes(value))
            reject(api,"API 值需以小写字母开头，只能使用小写字母、数字、短横线和下划线。default 和 off 为保留值。");
          if(efforts.some(e=>e.value===value))reject(api,"同一模型的 API 档位值不能重复。");
          efforts.push({label,value});
        }
      }
      return {id,label,window:win,output:out,inputs:get("image").checked?["text","image"]:["text"],efforts};
    });
  }
  function editor(m,pick=false){
    const protectedKeys=current().data.setup.encrypted_keys;
    modal.show(m?"编辑服务商":"添加服务商",`
      <form id="service-form" class="model-service-form" autocomplete="off" novalidate>
        <details class="service-endpoint" ${m?"":"open"}>
          <summary>${m?esc(m.name)+" · 连接与凭据":"连接设置"}<small>OpenAI Chat Completions</small></summary>
          <div class="service-pair">
            <label>服务商名称<input name="name" maxlength="50" placeholder="例如 本机反代" value="${esc(m?.name)}" ${m?"readonly":""} required></label>
            <label>请求超时（秒）<input name="timeout" type="number" inputmode="numeric" min="1" max="1800" value="${m?.timeout??90}" required></label>
            <label>接口地址<input type="url" name="address" placeholder="https://example.com/v1" maxlength="256" value="${esc(m?.address)}" ${m?"readonly":""} required spellcheck="false"></label>
            <label>API 密钥<input type="password" name="secret" autocomplete="new-password" maxlength="4096" ${protectedKeys?"":"disabled"} placeholder="${m?.auth?"已配置，留空保持不变":"不需要密钥可留空"}"></label>
          </div>
          <small>${m?"更换地址请另建服务。":"使用 HTTPS 或本机独立的 /v1 端口。"}${protectedKeys?"密钥仅在当前 Windows 用户下加密保存，不回显。":"此环境不支持加密保存，请使用启动配置登记密钥。"}</small>
        </details>
        <div class="service-heading"><b>模型 <span id="profile-count"></span></b>
          ${m?'<button type="button" class="model-link" data-a="pick">获取可用模型</button>':""}
          <button type="button" class="model-link" data-a="add-model">＋ 添加模型</button>
        </div>
        <div id="profile-picker" hidden>
          <small>仅用已保存的凭据读取模型清单。新增时带入服务商返回的窗口和输出，缺失项请自行填写。</small>
          <button type="button" class="model-link" data-a="fetch">确认获取清单</button>
          <div id="profile-picks" hidden>
            <input type="search" aria-label="筛选可用模型" placeholder="筛选可用模型">
            <div class="model-results"></div>
          </div>
        </div>
        <small>1K = 1,000，1M = 1,000,000。切换模型时带入参数，已保存的阶段设置保持不变。</small>
        <div id="service-models"></div>
      </form>`,cancel+'<button type="submit" form="service-form" class="btn-primary">保存服务商</button>');
    const form=$("#service-form"),host=$("#service-models"),picker=$("#profile-picker");
    modal.element.addEventListener("close",()=>form.elements.secret.value="",{once:true});
    const cards=()=>Array.from(host.children);
    function refresh(changed){
      $("#profile-count").textContent=host.childElementCount;
      form.querySelector("[data-a=add-model]").disabled=host.childElementCount>=128;
      for(const card of changed?[changed]:cards()){
        const get=key=>fieldOf(card,key),row=card.querySelector(".service-row");
        row.querySelector("b").textContent=get("label").value.trim()||get("id").value.trim()||"新模型";
        row.querySelector("small").textContent=get("label").value.trim()?get("id").value.trim():"";
        row.querySelector("[data-a=remove-model]").disabled=host.childElementCount===1;
        const steps=card.querySelector(".effort-rows");
        card.querySelector(".effort-editor").hidden=!get("reasoning").checked;
        card.querySelector("[data-a=add-step]").disabled=steps.childElementCount>=16;
      }
    }
    function add(model={},primary=false){
      if(host.childElementCount>=128){field(modal.notice,"每个服务最多登记 128 个模型。");return;}
      host.insertAdjacentHTML("beforeend",profileCard(model,primary));
      return host.lastElementChild;
    }
    function focusCard(card){
      if(!card)return;
      cards().forEach(item=>expand(item,card===item));
      refresh();
      fieldOf(card,"id").focus();
    }
    const initial=m?.profiles?.length?m.profiles:[{id:m?.model,window:m?.window,output:m?.output}];
    initial.forEach(profile=>expand(add(profile,profile.id===m?.model),profile.id===m?.model));
    refresh();
    function showChoices(){
      const picks=$("#profile-picks");
      const models=discovered.get(m.name);
      picks.hidden=!models;
      if(!models)return;
      const term=picks.querySelector("input").value.trim().toLowerCase();
      const existing=new Set(cards().map(card=>fieldOf(card,"id").value.trim()));
      picks.querySelector(".model-results").innerHTML=models.filter(id=>id.toLowerCase().includes(term)).map(id=>
        `<button type="button" data-a="pick-model" data-id="${esc(id)}" ${existing.has(id)?"disabled":""}>${esc(id)}${existing.has(id)?" · 已添加":""}</button>`
      ).join("")||"<small>没有匹配的模型。</small>";
    }
    if(pick){picker.hidden=false;showChoices();}
    form.onkeydown=e=>{
      if(e.target.type==="search"&&e.key==="Enter"&&!e.isComposing)e.preventDefault();
    };
    form.oninput=e=>{
      field(modal.notice,"");
      if(e.target.type==="search")return showChoices();
      const card=e.target.closest(".service-model");
      if(!card)return;
      if(e.target.dataset.profileField==="reasoning"&&e.target.checked&&!card.querySelector(".effort-rows").childElementCount)
        card.querySelector(".effort-rows").insertAdjacentHTML("beforeend",effortRow());
      refresh(card);
      if(!picker.hidden&&e.target.dataset.profileField==="id")showChoices();
    };
    form.onclick=e=>{
      const button=e.target.closest("button[data-a]");
      if(!button)return;
      const card=button.closest(".service-model");
      switch(button.dataset.a){
        case "expand":expand(card,button.getAttribute("aria-expanded")!=="true");break;
        case "add-model":focusCard(add());break;
        case "remove-model":
          card.remove();
          if(!host.querySelector(":checked[name=primary]"))host.querySelector("[name=primary]").checked=true;
          refresh();break;
        case "add-step":{
          const steps=card.querySelector(".effort-rows");
          steps.insertAdjacentHTML("beforeend",effortRow());
          steps.lastElementChild.querySelector("input").focus();
          refresh();break;
        }
        case "remove-step":
          button.closest(".effort-pair").remove();
          if(!card.querySelector(".effort-rows").childElementCount)fieldOf(card,"reasoning").checked=false;
          refresh();break;
        case "pick":picker.hidden=!picker.hidden;showChoices();break;
        case "pick-model":{
          const id=button.dataset.id;
          const next=add({id,...discoveredLimits.get(m.name)?.get(id)});
          if(next){picker.hidden=true;focusCard(next);fieldOf(next,"window").focus();}
          break;
        }
        case "fetch":run(async()=>{
          const result=await perform("models",base(m.name));
          if(!modal.element.open||!form.isConnected)return;
          remember(m.name,result);
          showChoices();
          ctx.inline();render();
        });break;
      }
      if(!picker.hidden&&["add-model","remove-model"].includes(button.dataset.a))showChoices();
    };
    form.onsubmit=e=>{
      e.preventDefault();
      run(async()=>{
        const inputs=form.elements;
        for(const name of ["name","timeout","address","secret"]){
          const input=inputs.namedItem(name);
          if(!input.validity.valid)reject(input,input.validationMessage);
        }
        const name=inputs.namedItem("name").value.trim();
        const profiles=readProfiles(cards()),main=profiles[cards().findIndex(c=>c.querySelector("[name=primary]").checked)];
        await perform("save",{...base(name),version:m?.version||0,enabled:true,secret:inputs.secret.value,settings:{
          address:inputs.address.value.trim(),model:main.id,timeout:+inputs.timeout.value,window:main.window,output:main.output,profiles
        }});
        inputs.secret.value="";
        discovered.delete(name);
        discoveredLimits.delete(name);
        modal.element.close();
        await reload();
        toast(name+(ctx.perform?" 已保存，可在管家选择":" 已保存，可在各阶段选择"));
      });
    };
  }
  function toggle(m,enabled){
    if(!enabled&&current().data.setup.roles.some(r=>rows(r.key).some(x=>x.provider===m.name))){
      toast("当前表单中仍在使用该服务，请先更换模型并应用。");return;
    }
    const verb=enabled?"重新启用":"停用";
    modal.show(verb+"服务商",`<p>${verb} <b>${esc(m.name)}</b>？只影响当前账号的可选服务，保留密钥和历史版本。</p>`,
      cancel+`<button class="btn-primary" id="toggle-provider">确认${verb}</button>`);
    $("#toggle-provider").onclick=()=>run(async()=>{
      await perform("save",{...base(m.name),settings:null,secret:"",enabled});
      discovered.delete(m.name);
      discoveredLimits.delete(m.name);
      modal.element.close();
      await reload();
      toast("已"+verb);
    });
  }
  function list(m,k,n){
    modal.show("获取可用模型",`<p>用 <b>${esc(m.name)}</b> 已登记的认证信息读取 <code>/models</code>。仅获取模型 ID 和容量信息，不发送群内容或生成回答。</p>`,
      cancel+'<button id="do-list" class="btn-primary">获取清单</button>');
    $("#do-list").onclick=()=>run(async()=>{
      const result=await perform("models",base(m.name));
      if(!modal.element.open||!$("#do-list"))return;
      const {models}=result;
      remember(m.name,result);
      render();
      const items=()=>models.map((id,j)=>`<button type="button" data-id="${j}">${esc(id)}</button>`).join("");
      modal.show(m.name+" · "+models.length+" 个模型",`<p>${k?"点击模型名应用到这个位置，修改仍需保存。":"清单已更新。要在阶段选择未登记的模型，请先取消“只看已登记”。"}</p>
        <input class="model-find" type="search" placeholder="筛选模型" aria-label="筛选模型">
        <div class="model-results">${k?items():models.map(id=>`<code>${esc(id)}</code>`).join("")}</div>`,
        '<button class="btn" data-close>关闭</button>'+(k?"":(managed(m.name)?'<button class="btn" id="edit-discovered">添加至服务商</button>':"")+'<button class="btn-primary" id="return-stages">去选模型</button>'));
      if($("#edit-discovered"))$("#edit-discovered").onclick=()=>editor(managed(m.name),true);
      const results=$(".model-results");
      $(".model-find").oninput=e=>{
        const q=e.target.value.trim().toLowerCase();
        Array.from(results.children).forEach(node=>node.hidden=!node.textContent.toLowerCase().includes(q));
      };
      if(k)results.onclick=e=>{
        const index=e.target.closest("button")?.dataset.id;if(index===undefined)return;
        const a=rows(k);
        selectModel(a[n],models[+index]);
        current().value[k]=a;
        ctx.status();modal.element.close();
        ctx.inline();render();
      };
      else $("#return-stages").onclick=()=>{modal.element.close();location.hash="models";};
      ctx.inline();
    });
  }
  function probe(choice){
    run(async()=>{
      const body={...base(choice.provider),choice};
      const info=await perform("check",body);
      modal.show("测试一次连接",`<p><b>${esc(choice.provider)} / ${esc(choice.model)}</b></p>
        <p>只发送“${esc(info.text)}”这句，最多输出 ${info.output} token，超时 ${info.timeout} 秒。不含群聊、人设、知识或工具，不尝试备用。</p>
        <p>这会调用所选服务，可能产生费用。结果计入试聊用量。</p>`,
        cancel+'<button class="btn-primary" id="model-probe">确认测试一次</button>');
      $("#model-probe").onclick=()=>run(async()=>{
        const result=await perform("test",{...body,ticket:info.ticket});
        modal.show("连接成功",`<p>${esc(result.provider)} / ${esc(result.model)} 返回了有效文本。耗时 ${ms(result.elapsed_ms)}${result.usage?.total_tokens!=null?"，共 "+num(result.usage.total_tokens)+" token":""}。</p>
          <p>这次测试只检查文字请求，不验证长上下文、思考强度或图片能力。</p>`,'<button class="btn-primary" data-close>完成</button>');
      });
    });
  }
  function handle(el,act){
    const name=el.closest("[data-provider]")?.dataset.provider;
    if(act==="create")editor();
    if(act==="edit")editor(managed(name));
    if(act==="list")list(service(name));
    if(act==="probe")probe(slot(service(name)));
    if(act==="disable"||act==="enable")toggle(managed(name),act==="enable");
  }
  return {view,list,probe,editor,handle};
};
