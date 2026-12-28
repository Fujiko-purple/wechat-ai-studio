window.ModelServices = function ModelServices(ctx) {
  "use strict";
  const {$,esc,num,ms,icon,request,toast,field}=StudioConsole;
  const {current,modal,run,reload,render,slot,rows,choices,service,button,fresh,discovered}=ctx;
  const records=()=>current().data.setup.registry;
  const managed=name=>records().find(m=>m.name===name);
  const base=name=>({account:current().data.account,name,version:managed(name)?.version||0,confirm:true});
  const perform=(action,data)=>request("/api/services/"+action,data);
  const cancel='<button class="btn" data-close>取消</button>';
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
             <span>默认模型　${esc(m.model)}</span><span>窗口 ${num(m.window)}　输出 ${num(m.output)}　超时 ${num(m.timeout)} 秒</span></div>
          <p class="vendor-usage">${which.length?"当前表单 "+which.map(r=>`<a class="text-link" href="#models/${r.key}">${esc(r.title)}</a>`).join(""):"当前表单尚未选用此服务。"}</p>
          <div class="model-tools">${button("list","获取可用模型")}${button("probe","测试连接")}
          ${info?button("edit","编辑")+button("disable","停用"):""}</div>
          ${fresh(m).length?`<details class="vendor-ids"><summary>查看 ${num(fresh(m).length)} 个模型 ID</summary><ol>${fresh(m).map(id=>`<li><code>${esc(id)}</code></li>`).join("")}</ol></details>`:
          "<small>尚未获取服务清单。可直接在阶段选择器手动输入 ID。</small>"}
        </section>`;
      }).join("")||"<p>尚未登记服务商。</p>"}</div>
      ${hidden.length?`<h3>已停用 · ${hidden.length}</h3>${hidden.map(m=>`<div class="model-vendor-title" data-provider="${esc(m.name)}"><h4>${esc(m.name)}</h4><small>${esc(m.model)}</small>${button("enable","重新启用")}</div>`).join("")}`:""}
      <p>启动配置由本机文件管理。恢复账号设置不会删除新增服务或密钥。获取清单只读模型名，连接测试会单独请求一次。</p>
    </section>`;
  }
  function editor(m){
    const protectedKeys=current().data.setup.encrypted_keys;
    modal.show(m?"编辑服务商":"添加服务商",`
      <p>仅供 <b>${esc(current().data.accounts.find(a=>a.id===current().data.account).name)}</b> 选择。保存后可获取清单，不自动发送请求。</p>
      <form id="service-form" class="model-service-form" autocomplete="off">
        <label>服务商名称<input name="name" maxlength="50" placeholder="例如 本机反代" value="${esc(m?.name)}" ${m?"readonly":""} required></label>
        <label>接口地址<input type="url" name="address" placeholder="https://example.com/v1" maxlength="256" value="${esc(m?.address)}" ${m?"readonly":""} required spellcheck="false"></label>
        <small>使用兼容 Chat Completions 的服务根地址。可用 HTTPS 或本机独立的 /v1 端口。${m?"新地址需单独登记，以免发错密钥。":""}</small>
        <label>API 密钥<input type="password" name="secret" autocomplete="new-password" maxlength="4096" ${protectedKeys?"":"disabled"} placeholder="${m?.auth?"已配置，留空保持不变":"不需要密钥可留空"}"></label>
        <small>${protectedKeys?"只在当前 Windows 用户下加密保存，不会回显。":"当前环境不支持加密保存。请使用启动配置登记密钥。"}</small>
        <label>默认模型 ID<input name="model" maxlength="180" placeholder="按服务商给出的 ID 填写" value="${esc(m?.model)}" required spellcheck="false"></label>
        <div class="model-service-sizes">
          <label>超时（秒）<input name="timeout" type="number" inputmode="numeric" min="1" max="1800" value="${m?.timeout??90}" required></label>
          <label>上下文窗口<input name="window" type="number" inputmode="numeric" min="256" max="10000000" value="${m?.window??128000}" required></label>
          <label>最大输出<input name="output" type="number" inputmode="numeric" min="1" max="9999999" value="${m?.output??8192}" required></label>
        </div>
        <small>请根据服务商说明调整窗口和最大输出。默认值不代表模型的实际能力。</small>
      </form>`,cancel+'<button type="submit" form="service-form" class="btn-primary">保存服务商</button>');
    const form=$("#service-form");
    modal.element.addEventListener("close",()=>form.elements.secret.value="",{once:true});
    form.onsubmit=e=>{
      e.preventDefault();
      run(async()=>{
        const v=Object.fromEntries(new FormData(form));
        const name=v.name.trim();
        await perform("save",{...base(name),version:m?.version||0,enabled:true,secret:v.secret||"",settings:{
          address:v.address.trim(),model:v.model.trim(),timeout:+v.timeout,window:+v.window,output:+v.output
        }});
        form.elements.secret.value="";
        discovered.delete(name);
        modal.element.close();
        await reload();
        toast(name+" 已保存，可在各阶段选择");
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
      modal.element.close();
      await reload();
      toast("已"+verb);
    });
  }
  function list(m,k,n){
    modal.show("获取可用模型",`<p>用 <b>${esc(m.name)}</b> 已登记的认证信息读取 <code>/models</code>。仅获取模型 ID，不发送群内容或生成回答。</p>`,
      cancel+'<button id="do-list" class="btn-primary">获取清单</button>');
    $("#do-list").onclick=()=>run(async()=>{
      const {models}=await perform("models",base(m.name));
      discovered.set(m.name,models);
      render();
      const items=()=>models.map((id,j)=>`<button type="button" data-id="${j}">${esc(id)}</button>`).join("");
      modal.show(m.name+" · "+models.length+" 个模型",`<p>${k?"点击模型名应用到这个位置，修改仍需保存。":"已更新这次编辑的下拉选项。选择并保存后，具体 ID 会随版本保留。"}</p>
        <input class="model-find" type="search" placeholder="筛选模型" aria-label="筛选模型">
        <div class="model-results">${k?items():models.map(id=>`<code>${esc(id)}</code>`).join("")}</div>`,
        '<button class="btn" data-close>关闭</button>'+(k?"":'<button class="btn-primary" id="return-stages">去选模型</button>'));
      const results=$(".model-results");
      $(".model-find").oninput=e=>{
        const q=e.target.value.trim().toLowerCase();
        Array.from(results.children).forEach(node=>node.hidden=!node.textContent.toLowerCase().includes(q));
      };
      if(k)results.onclick=e=>{
        const index=e.target.closest("button")?.dataset.id;if(index===undefined)return;
        const a=rows(k);
        a[n].model=models[+index];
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
