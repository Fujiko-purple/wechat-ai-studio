(() => {
  "use strict";
  const {$,$$,esc,num,request,field,dialog}=StudioConsole;
  const modal=dialog($("#ma-dialog")), picker=$("#account-select");
  const cancel='<button type="button" class="btn" data-close>取消</button>';
  let accounts=[],account=0,rows=[],page=1,pages=1,serial=0,editing=0,selected=new Set();
  const api=(action,data={})=>request("/api/media/"+action,{account,...data});
  const alert=message=>field($("#ma-alert"),message);
  const tags=text=>text.split(/[,，\n]/).map(s=>s.trim()).filter(Boolean);
  const footer=text=>cancel+`<button type="submit" form="ma-form" class="btn-primary">${text}</button>`;
  const ownerPicker=$("#ma-owner"), more=$("#ma-more"), grid=$("#ma-grid");
  const readonly=AdminUI.offlineGovern;
  const controls=readonly?[]:["upload","settings","stickers","legacy","intake"];
  let block="", loading=false, saving=false, loaded=false;
  function selection(){
    const busy=loading||saving||!loaded;
    $("#ma-prev").disabled=busy||page<=1;
    $("#ma-next").disabled=busy||page>=pages;
    $("#ma-refresh").disabled=loading||saving;
    grid.inert=busy;
    if(readonly)return;
    $("#ma-enable").disabled=$("#ma-disable").disabled=busy||!selected.size;
    $("#ma-all").disabled=busy||!rows.length;
    $("#ma-all").checked=rows.length>0&&selected.size===rows.length;
    $("#ma-all").indeterminate=selected.size>0&&selected.size<rows.length;
    $("#ma-bulk").hidden=!selected.size;
    $("#ma-drop-tip").hidden=!!selected.size;
    $("#ma-selected").textContent="已选 "+num(selected.size)+" 项";
  }
  function syncFilters(){
    $$("#ma-block button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.block===block)));
    $("#ma-clear").hidden=!block&&!$("#ma-kind").value&&!$("#ma-state").value&&
      !$("#ma-query").value&&$("#ma-sort").value==="name";
  }
  function card(r){
    const name=esc(r.name), id=esc(r.id);
    const toggle=readonly?`<small>${r.enabled?"已启用":"已停用"}</small>`:
      `<button class="ma-toggle" role="switch" aria-checked="${r.enabled}" aria-label="启用 ${name}" data-toggle="${id}">${r.enabled?"已启用":"已停用"}</button>`;
    return `<article class="ma-card" data-disabled="${!r.enabled}">
      <div class="ma-cover"><button type="button" data-edit="${id}" aria-label="${readonly?"查看":"编辑"} ${name}"><img loading="lazy" decoding="async" src="${esc(r.image)}" alt="${name}"></button>
      ${readonly?"":`<label><input type="checkbox" data-select="${id}" aria-label="选择 ${name}"></label>`}
      <small>${r.block==="self"?"自设":"群友"} · ${r.kind==="image"?"图片":"表情"}</small></div>
      <div class="ma-card-body">
        <button class="ma-title" data-edit="${id}" title="${name}">${name}</button>
        <div class="ma-tags">${r.tags.map(t=>`<span>${esc(t)}</span>`).join("")}</div>
        ${r.description?`<p title="${esc(r.description)}">${esc(r.description)}</p>`:""}
        <small>发送 ${num(r.legacy_count)} 次 · 预演 ${num(r.simulated)} 次</small>
        <div class="ma-card-actions">${toggle}
        <button class="text-link" data-edit="${id}">${readonly?"查看":"编辑"}</button></div>
      </div></article>`;
  }
  async function load(){
    if(!account)return;
    const run=++serial;
    alert("");selected.clear();loading=true;selection();syncFilters();
    grid.setAttribute("aria-busy","true");
    try{
      const result=await api("list",{query:$("#ma-query").value.trim(),kind:$("#ma-kind").value,
        block,state:$("#ma-state").value,sort:$("#ma-sort").value,page});
      if(run!==serial)return;
      rows=result.rows;page=result.page;pages=result.pages;
      $("#ma-count").textContent=`共 ${num(result.total)} 项 · ${num(result.enabled)} 项已启用`;
      grid.innerHTML=rows.map(card).join("")||
        '<div class="ma-empty"><h3>没有符合条件的素材</h3><p>请切换账号或清空筛选。</p></div>';
      $("#ma-page").textContent=`${page} / ${pages}`;
      loaded=true;
    }catch(e){
      if(run!==serial)return;
      alert(e.message+(loaded?" 页面保留上次结果，请刷新后再操作。":""));
      if(!loaded)grid.innerHTML='<div class="ma-empty">未能读取这个账号的素材。</div>';
      if([401,403].includes(e.status))grid.replaceChildren();
      loaded=false;
    }finally{
      if(run===serial){loading=false;grid.removeAttribute("aria-busy");selection();}
    }
  }
  function formFields(r, importing=false){
    return `<label>素材名称<input name="name" maxlength="120" required value="${esc(r.name||"")}"></label>
      ${importing?'<label>用途<select name="kind"><option value="sticker">表情</option><option value="image">对话图片</option></select></label><label>素材集<select name="block"><option value="self">账号可用</option><option value="group">群友收藏</option></select></label>':""}
      <label>标签<input name="tags" maxlength="320" placeholder="开心，疑惑，收到" value="${esc((r.tags||[]).join("，"))}"><small>支持自定义标签，用逗号分隔。</small></label>
      <label>内容说明<textarea name="description" rows="3" maxlength="1000">${esc(r.description||"")}</textarea></label>
      <label class="ma-check"><input name="enabled" type="checkbox" ${r.enabled!==false?"checked":""}>启用这项素材</label>`;
  }
  function readForm(form,r={}){
    return {name:form.elements.name.value.trim(),tags:tags(form.elements.tags.value),description:form.elements.description.value.trim(),
      enabled:form.elements.enabled.checked,kind:form.elements.kind?.value||r.kind,block:form.elements.block?.value||r.block};
  }
  function bindSubmit(action){
    const run=editing, owner=account, form=$("#ma-form");
    form.onsubmit=async event=>{
      event.preventDefault();
      const submit=modal.footer.querySelector('[type="submit"]');submit.disabled=true;field(modal.notice,"");
      try{
        const outcome=await action(form,owner);
        if(run!==editing)return;
        if(outcome?.message)modal.show("操作结果",`<p>${esc(outcome.message)}</p>`,'<button class="btn-primary" data-close>完成</button>');
        else modal.element.close();
        await load();
      }catch(e){if(run===editing)field(modal.notice,e.payload?.error||e.message);}
      finally{submit.disabled=false;}
    };
  }
  function edit(r){
    editing++;
    if(readonly){
      modal.show(r.name,`<img class="ma-preview" src="${esc(r.image)}" alt="${esc(r.name)}">
        <p class="ma-detail-meta">${r.width} × ${r.height} · ${(r.size/1024).toFixed(0)} KiB · ${r.enabled?"已启用":"已停用"}</p>
        <p>${esc(r.tags.join(" · "))}</p><p>${esc(r.description)}</p>`);
      return;
    }
    modal.show(r.name,`<img class="ma-preview" src="${esc(r.image)}" alt="${esc(r.name)}"><p class="ma-detail-meta">${r.width} × ${r.height} · ${(r.size/1024).toFixed(0)} KiB${r.frames>1?` · ${r.frames} 帧`:""}</p>
      <form id="ma-form" class="ma-form">${formFields(r)}</form>`,
      (r.kind==="sticker"&&r.enabled&&r.block==="self"?'<button class="btn" id="ma-simulate">预演表情</button>':"")+
      (r.kind==="image"&&r.enabled?'<button class="btn" id="ma-bind">关联群消息</button>':"")+footer("保存修改"));
    bindSubmit(form=>api("update",{id:r.id,version:r.version,value:readForm(form,r)}));
    const simulate=$("#ma-simulate");
    if(simulate)simulate.onclick=async()=>{
      simulate.disabled=true;
      const owner=account,run=editing;
      try{
        await api("simulate",{id:r.id,operation:crypto.randomUUID()});
        if(owner===account&&run===editing){field(modal.notice,"表情预演已完成，记录为模拟结果。");await load();}
      }catch(e){if(run===editing)field(modal.notice,e.message);}
      finally{simulate.disabled=false;}
    };
    if($("#ma-bind"))$("#ma-bind").onclick=()=>bindImage(r);
  }
  function upload(){
    editing++;
    modal.show("导入本机图片",`<form id="ma-form" class="ma-form"><label>选择图片<input name="file" type="file" accept="image/png,image/jpeg,image/gif,image/webp" multiple required></label>
      <small>每次最多 20 张，每张最大 8 MiB。PNG、JPEG、GIF、WebP。</small><img id="ma-preview" class="ma-preview" alt="待导入图片预览" hidden>
      ${formFields({enabled:true},true)}</form>`,footer("确认导入"));
    const form=$("#ma-form"),run=editing;
    form.elements.block.value=block||"self";
    form.elements.kind.value=$("#ma-kind").value||"sticker";
    form.elements.file.onchange=()=>{
      const files=Array.from(form.elements.file.files);const file=files[0];if(!file)return;
      if(files.length>20||files.some(f=>f.size>8*1024*1024)){field(modal.notice,"请选择最多 20 张图片，每张不超过 8 MiB。");form.elements.file.value="";return;}
      form.elements.name.value=file.name.slice(0,120);
      field(modal.notice,files.length>1?`已选 ${files.length} 张，名称沿用各自文件名。标签与说明应用到这批图片。`:"");
      const reader=new FileReader();reader.onload=()=>{if(run===editing){$("#ma-preview").src=reader.result;$("#ma-preview").hidden=false;}};reader.readAsDataURL(file);
    };
    bindSubmit(async(form,owner)=>{
      const files=Array.from(form.elements.file.files),value=readForm(form);
      let imported=0,duplicates=0;const failed=[];
      for(const file of files){
        const body=new FormData();body.set("account",String(owner));body.set("value",JSON.stringify({...value,name:files.length>1?file.name.slice(0,120):value.name}));body.set("file",file);
        try{const r=await AdminUI.api("/api/media-upload",{method:"POST",body});if(r.duplicate)duplicates++;else imported++;}
        catch(error){failed.push(file.name+"（"+(error.payload?.error||"上传失败")+"）");}
      }
      return {message:`已导入 ${imported} 张，重复 ${duplicates} 张，失败 ${failed.length} 张。${failed.join("；")}`};
    });
  }
  async function imageSettings(){
    const run=++editing;modal.show("图片跟随","<p>正在读取设置…</p>");
    try{
      const saved=await api("settings");if(run!==editing)return;
      modal.show("图片跟随",`<form id="ma-form" class="ma-form">
        <label class="ma-check"><input name="images_enabled" type="checkbox" ${saved.value.images_enabled?"checked":""}>将已关联图片提供给支持图片的模型</label>
        <p>按本条消息、明确引用、提问者近期图片的顺序准备素材。</p>
        <label>提问者近期图片窗口（秒）<input name="window_seconds" type="number" min="0" max="3600" required value="${saved.value.window_seconds}"><small>0 关闭自动跟随，保留当前消息和明确引用。</small></label>
        <label>每轮最多图片数<input name="max_count" type="number" min="1" max="10" required value="${saved.value.max_count}"></label></form>`,footer("保存设置"));
      bindSubmit(form=>api("save_settings",{version:saved.version,value:{images_enabled:form.elements.images_enabled.checked,
        window_seconds:Number(form.elements.window_seconds.value),max_count:Number(form.elements.max_count.value)}}));
    }catch(e){if(run===editing)field(modal.notice,e.message);}
  }
  async function bindImage(r){
    const run=++editing,rooms=accounts.find(a=>a.id===account).rooms;
    modal.show("关联已有群消息",`<form id="ma-form" class="ma-form"><p>为这张图片选择它对应的原始消息。后续按群、发言者和时间选图。</p><label>选择群<select name="room">${rooms.map(g=>`<option value="${g.id}">${esc(g.name)}</option>`).join("")}</select></label><label>近期图片消息<select name="uid" required></select></label></form>`,footer("确认关联"));
    const form=$("#ma-form");
    async function messages(){
      const room=Number(form.elements.room.value);form.elements.uid.innerHTML='';
      if(!room)return;
      try{
        const result=await api("messages",{room});if(run!==editing||room!==Number(form.elements.room.value))return;
        form.elements.uid.innerHTML=result.rows.map(m=>`<option value="${esc(m.uid)}">${esc(new Date(m.at).toLocaleString())} · ${esc(m.sender)} · ${esc(m.text)}</option>`).join("");
        if(!result.rows.length)field(modal.notice,"这个群的存档中没有可关联的近期图片消息。");
      }catch(e){if(run===editing)field(modal.notice,e.message);}
    }
    form.elements.room.onchange=messages;await messages();
    bindSubmit(form=>api("bind",{id:r.id,room:Number(form.elements.room.value),uid:form.elements.uid.value}));
  }
  async function stickerSettings(){
    const run=++editing;modal.show("自动表情","<p>正在读取设置…</p>");
    try{
      const saved=await api("settings");if(run!==editing)return;
      const s=saved.value.stickers;
      modal.show("自动表情",`<form id="ma-form" class="ma-form">
        <label class="ma-check"><input name="enabled" type="checkbox" ${s.enabled?"checked":""}>让规划模型按当前语境选择表情</label>
        <p>主回复继续专注文字。群聊预演可查看是否附带表情，具体候选和跳过原因见回复上下文。</p>
        <label>可选素材集<select name="source_mode" aria-label="可选素材集"><option value="self_only">仅自设表情</option><option value="self_then_group">优先自设，空库时用收藏</option><option value="all">自设与收藏</option></select></label>
        <label>有合适表情时采用的概率（%）<input name="probability" type="number" min="0" max="100" required value="${s.probability}"></label>
        <label>同群表情间隔（秒）<input name="cooldown_seconds" type="number" min="0" max="3600" required value="${s.cooldown_seconds}"></label>
        <label>避开最近几次使用的表情<input name="repeat_window" type="number" min="0" max="20" required value="${s.repeat_window}"><small>0 允许连续重复。停用素材始终不会被自动选择。</small></label></form>`,footer("保存设置"));
      $("#ma-form").elements.source_mode.value=s.source_mode;
      bindSubmit(form=>api("save_settings",{version:saved.version,value:{...saved.value,stickers:{enabled:form.elements.enabled.checked,
        source_mode:form.elements.source_mode.value,probability:Number(form.elements.probability.value),
        cooldown_seconds:Number(form.elements.cooldown_seconds.value),repeat_window:Number(form.elements.repeat_window.value)}}}));
    }catch(e){if(run===editing)field(modal.notice,e.message);}
  }
  async function intake(){
    const run=++editing,rooms=accounts.find(a=>a.id===account).rooms;
    modal.show("自动接入群聊图片","<p>正在读取来源…</p>");
    try{
      const saved=await api("settings");if(run!==editing)return;
      modal.show("自动接入群聊图片",`<form id="ma-form" class="ma-form">
        <label class="ma-check"><input name="intake_enabled" type="checkbox" ${saved.value.intake_enabled?"checked":""}>从明文来源自动取得图片并关联原消息</label>
        <p>来源需带明确的账号、群和原消息映射。文件晚到会重试，已有人工关联会保留。</p>
        <label>查看群<select name="room">${rooms.map(g=>`<option value="${g.id}">${esc(g.name)}</option>`).join("")}</select></label>
        <div id="ma-intake-source" class="ma-source"></div><div class="ma-actions"><button type="button" class="btn" id="ma-intake-refresh">刷新状态</button><button type="button" class="btn" id="ma-intake-sync">立即检查待接入</button></div>
        <p id="ma-intake-summary" role="status"></p><div id="ma-intake-list" class="ma-intake-list"></div></form>`,footer("保存开关"));
      const form=$("#ma-form");let checking=false;
      async function refresh(){
        const room=Number(form.elements.room.value);if(!room)return;
        const result=await api("intake",{room});if(run!==editing||room!==Number(form.elements.room.value))return;
        $("#ma-intake-source").innerHTML=`<strong>${result.present?"已找到映射清单":"等待来源清单"}</strong><p>${esc(result.source)}</p><small>接收器正常导出到此目录的 manifest.json；来源位置由服务端配置。无需微信在线即可整理已接入素材。</small>`;
        $("#ma-intake-sync").disabled=!result.enabled||checking;
        $("#ma-intake-summary").textContent=result.problem||`${result.enabled?"自动接入已开启":"自动接入未开启"} · 本群清单 ${result.mapped} 项 · 最近图片 ${result.rows.length} 条`;
        const labels={bound:"已关联",pending:"待接入",waiting:"等待文件",failed:"需核对",unmapped:"等待映射"};
        $("#ma-intake-list").innerHTML=result.rows.map(r=>`<article>${r.image?`<img src="${esc(r.image)}" loading="lazy" alt="已关联图片">`:""}<div><strong>${esc(r.sender||"未记名")} · ${esc(labels[r.state]||r.state)}</strong><small>${esc(new Date(r.at).toLocaleString())}</small><p>${esc(r.detail)}</p>${r.attempts?`<small>已检查 ${r.attempts} 次</small>`:""}</div></article>`).join("")||'<p>这个群还没有已存档的图片消息。</p>';
      }
      $("#ma-intake-refresh").onclick=()=>refresh().catch(e=>field(modal.notice,e.message));
      form.elements.room.onchange=$("#ma-intake-refresh").onclick;
      $("#ma-intake-sync").onclick=async()=>{
        if(checking)return;checking=true;$("#ma-intake-sync").disabled=true;
        try{const r=await api("sync_intake",{room:Number(form.elements.room.value)});if(run!==editing)return;
          field(modal.notice,r.error||`本批关联 ${r.bound} 张，等待 ${r.waiting} 张，需核对 ${r.failed} 张。`);await refresh();await load();
        }catch(e){if(run===editing)field(modal.notice,e.message);}finally{checking=false;if(run===editing)$("#ma-intake-sync").disabled=!saved.value.intake_enabled;}
      };
      await refresh();
      bindSubmit(form=>api("save_settings",{version:saved.version,value:{...saved.value,intake_enabled:form.elements.intake_enabled.checked}}));
    }catch(e){if(run===editing)field(modal.notice,e.message);}
  }
  async function importLegacy(){
    const run=++editing;
    modal.show("从旧程序导入",'<form id="ma-form" class="ma-form"><label>读取来源<select name="source"><option value="shared">旧程序共享表情库</option><option value="account">旧程序本账号私有库</option><option value="previous">旧程序早期按账号库</option></select></label><button type="button" class="btn" id="ma-read-legacy">读取清单</button><div class="ma-legacy-list" id="ma-legacy-list"></div><small id="ma-legacy-note">先读取清单，再选择本次迁入的素材。每次最多 100 项。</small><details id="ma-exclusions" hidden><summary>查看未纳入原因</summary><ul></ul><small></small></details></form>',footer("导入所选"));
    let preview=null,source="";const form=$("#ma-form"),button=modal.footer.querySelector('[type="submit"]');button.disabled=true;
    form.elements.source.onchange=()=>{preview=null;button.disabled=true;$("#ma-legacy-list").replaceChildren();$("#ma-exclusions").hidden=true;};
    $("#ma-read-legacy").onclick=async()=>{
      const wanted=form.elements.source.value;button.disabled=true;
      try{
        const p=await api("legacy",{source:wanted});if(run!==editing||wanted!==form.elements.source.value)return;
        const labels={not_found:"文件未找到",too_large:"超过 8 MiB",unsafe_path:"链接或越界",invalid_entry:"无效清单项",not_regular_file:"不是普通文件",unreadable:"暂不可读"};
        const reasons=Object.entries(p.exclusions?.counts||{}).filter(([,count])=>count>0).map(([key,count])=>`${labels[key]||key} ${count} 项`).join("，");
        preview=p;source=wanted;$("#ma-legacy-note").textContent=`可读取 ${p.rows.length} 项${reasons?`；未纳入：${reasons}`:p.missing?`；未纳入 ${p.missing} 项`:""}。超过大小限制的文件仍保留在原库。已有相同图片会跳过，保留你在 Studio 的修改。`;
        const excluded=$("#ma-exclusions");excluded.hidden=!p.missing;
        excluded.querySelector("ul").innerHTML=(p.exclusions?.items||[]).map(r=>`<li>${esc(r.name)}：${esc(r.message)}${r.size?`（${(r.size/1024/1024).toFixed(2)} MiB）`:""}</li>`).join("");
        excluded.querySelector("small").textContent=p.exclusions?.omitted?`另有 ${p.exclusions.omitted} 项，以上显示前 50 项。`:"";
        $("#ma-legacy-list").innerHTML=p.rows.map(r=>`<label><input type="checkbox" value="${esc(r.id)}"><img class="ma-legacy-thumb" loading="lazy" src="${esc(r.image)}" alt="${esc(r.name)}"><span>${esc(r.name)}<small>${r.block==="self"?"账号可用":"群友收藏"} · ${esc(r.tags.join(" / "))} · ${(r.size/1024).toFixed(0)} KiB</small></span></label>`).join("");button.disabled=!p.rows.length;
      }catch(e){if(run===editing)field(modal.notice,e.message);}
    };
    bindSubmit(async()=>{
      const ids=$$("#ma-legacy-list input:checked").map(x=>x.value);
      if(!preview||!ids.length||ids.length>100)throw new Error("请选择 1 至 100 项素材。");
      const result=await api("import_legacy",{source,ids,ticket:preview.ticket,confirm:true});
      return {message:`已导入 ${result.imported} 项，重复 ${result.duplicates} 项，未成功 ${result.failed} 项。`};
    });
  }
  if(!readonly){
    for(const [id,action] of Object.entries({upload,settings:imageSettings,legacy:importLegacy,
        intake,stickers:stickerSettings})){
      $("#ma-"+id).onclick=()=>{more.open=false;action();};
    }
    document.addEventListener("click",e=>{if(!more.contains(e.target))more.open=false;});
    document.addEventListener("keydown",e=>{
      if(e.key==="Escape"&&more.open){more.open=false;more.querySelector("summary").focus();}
    });
  }
  grid.onclick=e=>{
    const b=e.target.closest("[data-edit],[data-toggle]");
    const row=b&&rows.find(r=>r.id===(b.dataset.edit||b.dataset.toggle));
    if(!row||!loaded||saving||loading)return;
    if(!readonly&&b.hasAttribute("data-toggle"))bulk(!row.enabled,[row]);
    else edit(row);
  };
  grid.onchange=e=>{if(e.target.dataset.select){e.target.checked?selected.add(e.target.dataset.select):selected.delete(e.target.dataset.select);selection();}};
  if(!readonly)$("#ma-all").onchange=e=>{selected=new Set(e.target.checked?rows.map(r=>r.id):[]);$$("#ma-grid input").forEach(b=>b.checked=e.target.checked);selection();};
  async function bulk(enabled,chosen=rows.filter(r=>selected.has(r.id))){
    if(readonly||saving||loading||!loaded||!chosen.length)return;
    const scope=account;
    saving=true;selection();
    try{
      await api("bulk",{selected:chosen.map(r=>({id:r.id,version:r.version})),enabled});
      if(scope===account)await load();
    }catch(e){if(scope===account)alert(e.message);}
    finally{saving=false;selection();}
  }
  if(!readonly){
    $("#ma-enable").onclick=()=>bulk(true);
    $("#ma-disable").onclick=()=>bulk(false);
  }
  const filter=()=>{page=1;load();};
  $("#ma-filter").onsubmit=e=>{e.preventDefault();filter();};
  $("#ma-block").onclick=e=>{
    const button=e.target.closest("[data-block]");
    if(button){block=button.dataset.block;filter();}
  };
  function resetFilters(){
    block="";$("#ma-kind").value=$("#ma-state").value=$("#ma-query").value="";
    $("#ma-sort").value="name";
  }
  $("#ma-query").oninput=syncFilters;
  $("#ma-clear").onclick=()=>{resetFilters();filter();};
  for(const id of ["kind","state","sort"])$("#ma-"+id).onchange=filter;
  $("#ma-prev").onclick=()=>{page--;load();};$("#ma-next").onclick=()=>{page++;load();};
  async function change(){
    const next=Number(picker.value);
    const chosen=accounts.find(a=>a.id===next);if(!chosen)return;
    editing++;serial++;account=next;modal.element.close();page=1;
    loaded=false;rows=[];grid.replaceChildren();resetFilters();
    $("#ma-count").textContent="正在读取素材…";
    $("#ma-page").textContent="";
    ownerPicker.value=picker.value;
    $("#account-label").textContent=$("#mobile-group").textContent=chosen.name;
    controls.forEach(id=>$("#ma-"+id).disabled=false);
    history.replaceState(null,"","/media?account="+account);
    AdminUI.setScope(account,null);
    AdminUI.drawer(false);
    await load();
  }
  picker.onchange=change;
  ownerPicker.onchange=()=>{picker.value=ownerPicker.value;change();};
  async function open(){
    try{
      accounts=(await request("/api/media/open",{})).accounts;
      for(const input of [picker,ownerPicker]){
        input.replaceChildren(...accounts.map(a=>new Option(a.name,String(a.id))));
        input.disabled=accounts.length<2;
      }
      if(!accounts.length){
        $("#account-label").textContent="还没有账号";
        grid.innerHTML='<div class="ma-empty">请先启用一个账号。</div>';
        $("#ma-refresh").disabled=false;
        return;
      }
      const requested=Number(new URLSearchParams(location.search).get("account"));
      if(accounts.some(a=>a.id===requested))picker.value=String(requested);
      await change();
      if(requested&&requested!==account)alert("原账号不可用，已切换到可用账号。请核对后再操作。");
    }catch(e){alert(e.message);$("#ma-refresh").disabled=false;}
  }
  $("#ma-refresh").onclick=()=>account?load():open();
  open();
  if(readonly)return;
  // A drop prepares the same form as the import button. It never uploads on its own.
  const drop=$("#ma-drop");
  for (const eventName of ["dragenter","dragover"]) {
    document.addEventListener(eventName, e=>{
      if(!e.dataTransfer?.types.includes("Files"))return;
      e.preventDefault();
      if(account&&!modal.element.open)drop.hidden=false;
    });
  }
  window.addEventListener("dragleave",e=>{if(!e.relatedTarget)drop.hidden=true;});
  window.addEventListener("dragend",()=>{drop.hidden=true;});
  window.addEventListener("drop",e=>{
    if(!e.dataTransfer?.files.length)return;
    e.preventDefault();drop.hidden=true;
    if(!account||modal.element.open)return;
    const files=e.dataTransfer.files;
    if(Array.from(files).some(f=>!["image/png","image/jpeg","image/webp","image/gif"].includes(f.type))){
      alert("请拖入 PNG、JPEG、WebP 或 GIF 图片。");return;
    }
    upload();
    const field=$("#ma-form").elements.file;
    field.files=files;field.onchange();
  });
})();
