// Local, authorized governance workspace. No profile, message or reply settings APIs.
(() => {
  "use strict";
  const {$,esc,num,request,field,dialog}=StudioConsole;
  const host=$("#gov-model-services"), providers=$("#gm-providers"), feedback=$("#gm-feedback");
  const scope={account:Number(host.dataset.account),room:Number(host.dataset.room)};
  const modal=dialog($("#settings-dialog"));
  const perform=(action,body={})=>request("/api/govern-models/"+action,{...body,...scope});
  const current={data:{account:scope.account,setup:{roles:[],registry:[]}}};
  const discovered=new Map(), discoveredLimits=new Map();
  let busy=false;
  const channel=typeof BroadcastChannel==="function"?new BroadcastChannel("studio-govern-registry"):null;
  AdminUI.setScope(scope.account,scope.room);
  const owner=$("#gm-owner").textContent;
  $("#mobile-group").textContent=owner;
  const link=$("#scope-label")?.closest("a");
  if (link) {
    link.href=$("#gm-back").href;
    link.title="返回管家整理";
    link.querySelector("small").textContent="当前账号";
    $("#scope-label").textContent=owner;
  }

  async function run(operation) {
    if (busy) return;
    busy=true;
    field(feedback,"");
    field(modal.notice,"");
    try {
      const pending=operation();
      modal.element.setAttribute("aria-busy","true");
      await pending;
    } catch (err) {
      if (err.status===403) {
        modal.element.close();
        current.data.setup.registry=[];
        providers.replaceChildren();
        discovered.clear();
        discoveredLimits.clear();
        $("#gm-new").disabled=true;
      }
      field(modal.element.open?modal.notice:feedback,err.message || "操作未完成，请重试。");
    } finally {
      modal.element.removeAttribute("aria-busy");
      busy=false;
    }
  }
  modal.element.oncancel=event=>{if(busy) event.preventDefault();};
  function render() {
    providers.innerHTML=current.data.setup.registry.map(item=>{
      const models=item.profiles?.length?item.profiles:[{...item,id:item.model,label:item.model}];
      return `<section class="model-vendor" data-provider="${esc(item.name)}">
        <div class="model-vendor-title"><h4>${esc(item.name)}</h4>
        <span class="console-small ${item.enabled?"good":""}">${item.enabled?"已启用":"已停用"}</span>
        <small>${item.auth?"密钥已配置":"未配密钥"}</small></div>
        <div class="model-vendor-details"><code>${esc(item.address)}</code><span>超时 ${num(item.timeout)} 秒</span></div>
        <ul class="service-summary">${models.map(row=>`<li><b title="${esc(row.id)}">${esc(row.label)}</b>
          <span>窗口 ${num(row.window)} · 输出 ${num(row.output)}</span>
          <span>${row.efforts?.length?num(row.efforts.length)+" 档推理":""}</span></li>`).join("")}</ul>
        <div class="model-tools">${item.enabled?
          '<button class="model-link" data-m="edit">编辑</button><button class="model-link" data-m="models">获取可用模型</button><button class="model-link" data-m="disable">停用</button>':
          '<button class="model-link" data-m="enable">重新启用</button>'}</div>
      </section>`;
    }).join("") || '<p class="empty-state">尚未添加服务商。固定通道仍在管家输入框选择。</p>';
  }
  async function reload(changed=true) {
    if (changed) channel?.postMessage({account:scope.account});
    const result=await perform("list");
    current.data.setup={...result,roles:[]};
    render();
    $("#gm-new").disabled=false;
  }
  const editor=ModelServices({current:()=>current, modal,run,reload,render,perform,
    discovered,discoveredLimits,inline:()=>{}});
  providers.onclick=event=>{
    const button=event.target.closest("[data-m]");
    if (!button || busy) return;
    const action=button.dataset.m;
    if (action==="models") {
      const name=button.closest("[data-provider]").dataset.provider;
      editor.editor(current.data.setup.registry.find(row=>row.name===name),true);
    } else if (["edit","enable","disable"].includes(action)) editor.handle(button,action);
  };
  $("#gm-new").onclick=()=>{ if (!busy) editor.editor(); };
  run(()=>reload(false));
})();
