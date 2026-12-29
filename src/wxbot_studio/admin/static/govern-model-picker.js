// The popup only chooses from the current account's server-provided list.
// Keep the native select as the form's single model value and keyboard fallback.
(() => {
  "use strict";
  window.createGovernModelPicker = ({$,esc,icon,num,readGateway,revoked}) => {
    const host=$("model-picker"), select=$("model"), menu=$("model-menu");
    const modelButton=$("model-button"), effortButton=$("effort-button"), query=$("model-query");
    const list=$("model-list"), settings=$("model-settings");
    const notice=$("effort-info"), refresh=$("effort-refresh");
    const owner=host.closest(".gov-main");
    let rows=[], current="", effort="default", trigger=null;
    let reading=false, generation=0, missing=null;
    const active=()=>rows.find(item=>item.id===select.value);
    const key=record=>record?.target_id?"direct:"+record.target_id:record?.model;
    function choices(item) {
      if (!Array.isArray(item?.efforts) || item.id==="local" || item.id==="account") return [];
      const items=[{value:"default",label:"默认"}];
      if (item.gateway && item.gateway.status!=="ready") return items;
      if (!item.gateway || item.gateway.can_disable===true) items.push({value:"off",label:"关闭"});
      return [...items,...item.efforts];
    }
    const levelName=value=>value==="off"?"关闭":value==="xhigh"?"XHigh":value[0].toUpperCase()+value.slice(1);
    function status(info) {
      if (info?.status==="ready") {
        const level=info.default_effort;
        return "网关已确认"+(level?" · 默认 "+levelName(level):"");
      }
      return ({
        pending:"点开档位，读取本机网关声明",
        unavailable:"未能连接网关，仅可沿用默认",
        undeclared:"网关未声明可用档位，仅可沿用默认",
        unsupported:"此模型不支持调整思考档位",
        conflict:"网关声明不一致，仅可沿用默认"
      })[info?.status] || "尚未核对";
    }
    const label=item=>item.label || item.model;
    function available(record) {
      const item=rows.find(row=>row.id===key(record));
      // A historical explicit level must be rechecked by the preview, never silently downgraded.
      return !!item && (!!item.gateway || !record.effort || record.effort==="default" ||
        choices(item).some(c=>c.value===record.effort));
    }
    function info(item) {
      const limits=[];
      if (item.window) limits.push("上下文 "+num(item.window));
      if (item.output) limits.push("输出 "+num(item.output));
      return [item.provider,label(item),item.model!==item.label && item.model,...limits].filter(Boolean).join(" · ");
    }
    function fields(item=active(),level=effort) {
      if (!item) return missing || {model:"local"};
      const data=item.direct ? {model:"account",target_id:item.direct}:{model:item.id};
      if (choices(item).length) data.effort=level;
      return data;
    }
    function describe(record) {
      const item=record.gateway_capabilities ? rows.find(row=>row.gateway) : rows.find(row=>row.id===key(record));
      if (record.gateway_thinking==="disabled" && record.effort==="default")
        return record.model_label+" · 本机设置关闭思考";
      const level=choices(item).find(c=>c.value===(record.effort || "default"));
      const name=record.model_label || (item && label(item)) || "";
      if (!level) return name;
      const backend=" · 思考 "+(level.value==="off"?"关闭":level.value);
      const base=name.endsWith(backend)?name.slice(0,-backend.length):name;
      return base+" · 推理 "+level.label;
    }
    function matches(request,preview) {
      return (request.target_id || "")===(preview.target_id || "") &&
        (request.effort || "default")===(preview.effort || "default") &&
        (!preview.model || request.model===preview.model);
    }
    function close(focus=false) {
      if (!trigger) return;
      generation++;
      reading=false;
      const previous=trigger;
      previous.setAttribute("aria-expanded","false");
      menu.hidden=true;
      trigger=null;
      query.value="";
      list.replaceChildren();
      if (focus) previous.focus({preventScroll:true});
    }
    function load(models,group) {
      close();
      for (const item of models) if (item.gateway && !item.validUntil) {
        item.validUntil=Date.now()+(item.ttl_ms || 0);
      }
      rows=[...models,...(group.model_choices || []).map(item=>({...item,id:"direct:"+item.id,direct:item.id}))];
      if (settings) settings.href=settings.hasAttribute("data-govern-only")
        ? "/govern/models?"+new URLSearchParams({account:group.account,room:group.room})
        : "/assistant?account="+encodeURIComponent(group.account)+"#models";
      current="";
      missing=null;
      return rows;
    }
    function restore(record,fallback) {
      close();
      missing=null;
      current=record?.model ? (available(record)?key(record):"local") : fallback;
      if (current==="local" && (record?.target_id || record?.effort && record.effort!=="default")) {
        missing={model:record.model,target_id:record.target_id,effort:record.effort};
        current="";
      }
      select.value=current;
      effort=current!=="local" && record?.effort || "default";
    }
    function sync() {
      const item=active();
      if (missing && !item) {
        modelButton.hidden=false;
        modelButton.disabled=select.disabled;
        modelButton.querySelector("span").textContent="重新选择模型";
        modelButton.title="原模型或档位已不可用";
        modelButton.setAttribute("aria-label",modelButton.title);
        effortButton.hidden=true;
        return;
      }
      if (!item) return;
      missing=null;
      if (current!==select.value) { current=select.value; effort="default"; }
      if (select.disabled) close();
      const level=choices(item).find(c=>c.value===effort);
      modelButton.hidden=false;
      modelButton.querySelector("span").textContent=label(item);
      modelButton.title=info(item);
      modelButton.setAttribute("aria-label","选择模型 · "+info(item));
      effortButton.hidden=!level && !item.gateway;
      if (level || item.gateway) {
        const text=level?.label || levelName(effort);
        effortButton.querySelector("span").textContent=text;
        effortButton.classList.toggle("unconfirmed",!!item.gateway && (!level || item.gateway.status!=="ready"));
        effortButton.title="推理强度 · "+text+(item.gateway?" · "+status(item.gateway):"");
        effortButton.setAttribute("aria-label",effortButton.title);
      }
      modelButton.disabled=effortButton.disabled=select.disabled;
    }
    function observe(data) {
      const item=active();
      if (!item?.gateway || !data?.gateway) return;
      Object.assign(item,data,{validUntil:Date.now()+180000});
      sync();
    }
    async function renew() {
      const item=active();
      if (reading || !item?.gateway || trigger!==effortButton) return;
      const ticket=++generation;
      reading=true;
      draw();
      try {
        const data=await readGateway();
        if (ticket!==generation || item!==active() || data.id!==item.id) return;
        observe(data);
      } catch(err) {
        if (ticket!==generation || revoked(err)) return;
        observe({gateway:{status:"unavailable"},efforts:[]});
      } finally {
        if (ticket===generation) {
          reading=false;
          draw();
          place();
          (list.querySelector('[aria-pressed="true"]') || list.querySelector("button"))?.focus({preventScroll:true});
        }
      }
    }
    function restrictAI(required) {
      const local=select.querySelector('option[value="local"]');
      if (local) local.disabled=required;
    }
    function draw() {
      const item=active();
      notice.hidden=trigger!==effortButton || !item?.gateway;
      if (!notice.hidden) {
        const stale=!choices(item).some(option=>option.value===effort);
        const reason=stale?"请重新选择档位。":"";
        notice.querySelector("span").textContent=reading?"正在读取本机网关…":reason+status(item.gateway);
        refresh.disabled=reading;
      }
      const groups=new Map();
      const add=(group,row)=>{
        if (!groups.has(group)) groups.set(group,[]);
        groups.get(group).push(row);
      };
      if (trigger===effortButton) {
        for (const row of choices(item)) if (!reading || row.value==="default") add("推理强度",row);
      } else {
        const term=query.value.trim().toLowerCase();
        rows.forEach((item,index)=>{
          if (select.options[index].disabled) return;
          const provider=item.direct?item.provider:item.id==="account"?"账号调用链":item.id==="local"?"本机工具":"固定通道";
          if (!(provider+" "+info(item)).toLowerCase().includes(term)) return;
          add(provider,{value:item.id,label:label(item),title:info(item)});
        });
      }
      const selected=trigger===effortButton?effort:select.value;
      list.innerHTML=Array.from(groups,([title,items])=>
        `<div role="group" aria-label="${esc(title)}"><strong>${esc(title)}</strong>`+
        items.map(item=>`<button type="button" title="${esc(item.title || item.label)}" data-value="${esc(item.value)}" aria-pressed="${selected===item.value}"><span>${esc(item.label)}</span>${selected===item.value?icon("check"):""}</button>`).join("")+"</div>"
      ).join("") || '<p role="status">没有找到对应的模型</p>';
      list.scrollTop=0;
    }
    function place() {
      if (!trigger) return;
      if (!host.getClientRects().length) return close();
      const bounds=owner.getBoundingClientRect(), box=host.getBoundingClientRect();
      const slot=host.closest(".gov-bottom").getBoundingClientRect();
      const width=Math.min(trigger===modelButton?308:active()?.gateway?258:200,slot.width);
      menu.style.width=width+"px";
      menu.style.right=Math.min(0,box.right-slot.left-width)+"px";
      const above=box.top-Math.max(0,bounds.top)-14;
      const below=Math.min(innerHeight,bounds.bottom)-box.bottom-14;
      const down=above<220 && below>above;
      menu.classList.toggle("below",down);
      menu.style.maxHeight=Math.max(135,Math.min(390,down?below:above))+"px";
    }
    function open(button) {
      if (trigger===button) return close(true);
      close();
      $("options").open=false;
      trigger=button;
      button.setAttribute("aria-expanded","true");
      const models=button===modelButton;
      $("model-search").hidden=!models;
      if (settings) settings.hidden=!models;
      menu.setAttribute("aria-label",models?"选择模型":"推理强度");
      menu.hidden=false;
      const item=active();
      if (!models && item?.gateway && (item.validUntil<=Date.now() ||
          !["ready","unsupported"].includes(item.gateway.status))) renew();
      else draw();
      place();
      const selected=list.querySelector('[aria-pressed="true"]');
      const focus=models?query:selected || list.querySelector("button");
      focus?.focus({preventScroll:true});
      selected?.scrollIntoView({block:"nearest"});
    }
    query.oninput=event=>{ event.stopPropagation(); draw(); };
    refresh.onclick=renew;
    modelButton.onclick=()=>open(modelButton);
    effortButton.onclick=()=>open(effortButton);
    list.onclick=event=>{
      const button=event.target.closest("button");
      if (!button || !trigger || select.disabled) return;
      if (trigger===modelButton) select.value=button.dataset.value;
      else effort=button.dataset.value;
      close(true);
      select.dispatchEvent(new Event("input",{bubbles:true}));
      select.dispatchEvent(new Event("change",{bubbles:true}));
    };
    host.addEventListener("keydown",event=>{
      if (!trigger || event.isComposing) return;
      const buttons=Array.from(list.querySelectorAll("button"));
      const index=buttons.indexOf(event.target);
      if (event.key==="Escape") close(true);
      else if (event.key==="Enter" && event.target===query) buttons[0]?.click();
      else if (event.key==="ArrowDown") buttons[index+1]?.focus();
      else if (event.key==="ArrowUp") {
        if (index>0) buttons[index-1].focus();
        else if (trigger===modelButton) query.focus();
      } else return;
      event.preventDefault();
      event.stopPropagation();
    });
    const outside=event=>{ if (trigger && !host.contains(event.target)) close(); };
    document.addEventListener("pointerdown",outside);
    document.addEventListener("focusin",outside);
    new ResizeObserver(place).observe(owner);
    window.addEventListener("resize",place);
    select.setAttribute("aria-hidden","true");
    select.tabIndex=-1;
    host.classList.add("enhanced");
    return {load,sync,restore,available,fields,describe,matches,restrictAI,active,close,
      observe,status,missing:()=>!!missing};
  };
})();
