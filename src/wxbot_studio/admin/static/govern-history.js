// Explicit room-scoped search. Search terms never become part of the address.
(() => {
  "use strict";
  window.browseGovHistory = ({api,host,valid,esc,num,date,status,navigate,message,revoked}) => {
    const kinds = {member_day:"单日近况",catalog:"现有知识",incremental:"全群增量",range:"按日期"};
    const filters = {all:"全部任务",recover:"有续跑断点",active:"正在运行",broken:"未完整结束",
      suggestions:"有草案",new:"全群增量",range:"按日期",day:"成员近况",knowledge:"仅现有知识"};
    host.innerHTML=`<section class="gh-search">
      <form autocomplete="off">
        <input type="search" maxlength="120" placeholder="搜说明、引用知识、起止日期或任务编号" aria-label="任务关键词">
        <select aria-label="筛选任务">${Object.entries(filters).map(([key,label])=>`<option value="${key}">${label}</option>`).join("")}</select>
      </form>
      <small class="gh-counter" aria-live="polite"></small>
      <div class="gh-rows"></div>
      <button class="gh-more btn" hidden>加载更早的任务</button>
      <a href="/curator-runs" class="text-link">旧版整理记录 →</a></section>`;
    const q=host.querySelector("input"), filter=host.querySelector("select");
    const counter=host.querySelector(".gh-counter"),list=host.querySelector(".gh-rows");
    const more=host.querySelector(".gh-more");
    let ticket=0, timer=0, cursor="";
    function card(row) {
      const labels=[kinds[row.mode] || "早期任务",row.from_date,
        row.to_date && row.to_date!==row.from_date ? "至 "+row.to_date:"",
        row.object_title, row.drafts?num(row.drafts)+" 份知识草案":"",
        row.classes?num(row.classes)+" 份分类草案":"", row.recoverable?"有断点":""
      ].filter(Boolean);
      return `<a href="/govern?run=${encodeURIComponent(row.id)}" data-task="${esc(row.id)}">
        <div><b>${esc(row.task)}</b>${status(row)}</div>
        <small>${esc(labels.join(" · "))}</small><small>发起于 ${esc(date(row.created_at))}</small></a>`;
    }
    async function load(next=false) {
      clearTimeout(timer);
      if (!valid()) return;
      const mark=++ticket;
      if (!next) {list.replaceChildren();cursor="";host.scrollTop=0;}
      more.disabled=true;
      counter.textContent="正在查找本群任务…";
      try {
        const page=await api("history",{query:q.value.trim(),filter:filter.value,before:cursor,limit:25});
        if (mark!==ticket || !valid()) return;
        list.insertAdjacentHTML("beforeend",page.runs.map(card).join(""));
        cursor=page.next;
        more.hidden=!cursor;
        const count=list.childElementCount;
        counter.textContent=count ? "已显示 "+num(count)+" 项"+(cursor?"，下方还有更早的任务":"") : "没有相符的任务。";
      } catch(err) {
        if (mark!==ticket || !valid() || revoked(err)) return;
        counter.textContent=message(err);
      } finally {
        if (mark===ticket && valid()) more.disabled=false;
      }
    }
    q.oninput=()=>{
      ++ticket;clearTimeout(timer);more.hidden=true;
      timer=setTimeout(()=>load(),220);
    };
    filter.onchange=()=>load();
    host.querySelector("form").onsubmit=e=>{e.preventDefault();load();};
    more.onclick=()=>load(true);
    list.onclick=e=>{
      const row=e.target.closest("a[data-task]");
      if (!row || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || !valid()) return;
      e.preventDefault();
      navigate(row.dataset.task);
    };
    load();
    q.focus();
  };
})();