// Preview is authoritative. Only confirmed goals are sent to the model.
window.createGovernAcceptance = context => {
  "use strict";
  const {$,esc,num}=context;
  const host=$("goals"), mode=$("goal-mode"), fields=$("goal-fields");
  if(!host || !mode || !fields)return null;

  function sync(){
    fields.hidden=mode.value!=="manual";
    for(const input of fields.querySelectorAll("input"))input.disabled=fields.hidden||mode.disabled;
  }
  function restore(types,goals,locked=false){
    host.hidden=!types;
    if(!types)return;
    mode.value=goals===undefined?"auto":Object.keys(goals).length?"manual":"off";
    mode.disabled=locked;
    fields.innerHTML=Object.entries(types).map(([key,name])=>
      `<label>${esc(name)}<input type="number" min="1" max="99" step="1" inputmode="numeric" data-goal="${esc(key)}"
        value="${esc(goals?.[key])}" placeholder="—" aria-label="${esc(name)}最少数量"></label>`
    ).join("")+"<small>填写每类最少数量，留空不验收。语义归类也计入正式分类。只选对比时不应生成草稿。</small>";
    sync();
  }
  function values(){
    if(host.hidden||mode.value==="auto")return undefined;
    if(mode.value==="off")return {};
    return Object.fromEntries([...fields.querySelectorAll("input")].filter(n=>n.value!=="").map(n=>[n.dataset.goal,Number(n.value)]));
  }
  function focus(){
    $("options").open=true;
    requestAnimationFrame(()=>{
      mode.focus({preventScroll:true});
      host.scrollIntoView({block:"nearest"});
    });
  }
  mode.addEventListener("change",sync);
  fields.addEventListener("invalid",()=>{$("options").open=true;},true);
  function preview(p,locked){
    const a=p.acceptance_preview;
    if(!a)return "";
    return `<div class="gov-acceptance">
      <header><b>${a.automatic?"从指令识别的验收目标":"验收目标"}</b>${locked?"":'<button type="button" class="text-link" id="gov-edit-goals">调整目标</button>'}</header>
      <ul>${a.rows.map(r=>`<li>${esc(r.label)}<b>至少 ${num(r.required)} ${["selected_members","selected_relations"].includes(r.key)?"条":"份"}</b></li>`).join("")}</ul>
      <small>${esc(a.note)}</small>${a.blocked.map(note=>`<p class="gov-tip caution">${esc(note)}</p>`).join("")}</div>`;
  }
  function badge(row){
    return ({met:"数量达标",unmet:"目标未达成"})[row.acceptance_state||row.acceptance_result?.status];
  }
  function result(row){
    const a=row.acceptance_result;
    if(!a)return "";
    const running=a.status==="pending";
    const title=({met:"运行结束 · 成果数量达标",unmet:"运行结束 · 目标未达成",
      pending:"验收目标 · 按完成批次统计",incomplete:"运行未完整结束 · 仅列已保存成果"})[a.status];
    return `<section aria-label="任务验收" class="gov-acceptance" data-verdict="${esc(a.status)}">
      <header><b>${esc(title)}</b></header>
      <ul>${a.rows.map(r=>`<li>${esc(r.label)}
        <b>${num(r.count)} / ${num(r.required)}${!running&&r.missing?`<span>缺 ${num(r.missing)} 份</span>`:""}</b></li>`).join("")}</ul>
      ${running?"":`<small>${esc(a.next)}</small>`}</section>`;
  }
  return {restore,values,preview,result,badge,focus};
};
