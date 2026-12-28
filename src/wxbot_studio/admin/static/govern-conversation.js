// Presentation only. The server still owns task scope, model consent and review.
(() => {
  "use strict";
  window.createGovernConversation = ({root, api, esc, icon, num, link, revoked, states}) => {
    const $ = id => document.getElementById("gov-"+id);
    const paneButtons = Array.from($("panes").querySelectorAll("[data-pane]"));
    const historyButtons = Array.from(root.querySelectorAll("[data-run-filter]"));
    const positions = {chat:0,activity:0,results:0};
    let folded = false, generation = 0, current = null, recentFilter = "all";
    const seen = new Set();

    function showPane(key) {
      const old = root.dataset.pane || "chat";
      if (old === key) return;
      positions[old] = $("stream").scrollTop;
      if (old === "activity") $("execution").open = !folded;
      if (key === "activity") {
        folded = !$("execution").open;
        $("execution").open = true;
      }
      root.dataset.pane = key;
      for (const button of paneButtons) button.setAttribute("aria-pressed",String(button.dataset.pane===key));
      $("stream").scrollTop = positions[key];
    }
    for (const button of paneButtons) button.onclick = () => showPane(button.dataset.pane);
    $("toggle-history").onclick = () => {
      const hidden=root.classList.toggle("history-hidden");
      const button=$("toggle-history");
      button.setAttribute("aria-expanded",String(!hidden));
      button.title=hidden?"展开任务列表":"收起任务列表";
      button.setAttribute("aria-label",button.title);
    };

    function filterRecent(key=recentFilter) {
      recentFilter=key;
      for(const button of historyButtons) button.setAttribute("aria-pressed",String(button.dataset.runFilter===key));
      const links=$("runs").querySelectorAll("a[data-state]");
      let count=0;
      for(const row of links) {
        row.hidden=key!=="all" && !(key==="live"?["queued","running"]:["partial","cancelled","failed"]).includes(row.dataset.state);
        if(!row.hidden) count++;
      }
      let hint=$("runs").querySelector(".gov-filter-empty");
      if(!hint && links.length && !count) {
        hint=document.createElement("small");
        hint.className="gov-filter-empty";
        $("runs").append(hint);
      }
      if(hint) {
        hint.hidden=!!count;
        hint.textContent=key==="live"?"当前没有进行中的任务。":"最近的任务里没有失败、停止或部分完成的记录。";
      }
    }
    for(const button of historyButtons) button.onclick=()=>filterRecent(button.dataset.runFilter);

    function earlierButton(id) {
      const button=document.createElement("button");
      button.className="gov-load-round";
      button.type="button";
      button.innerHTML=icon("clock")+" 查看上一轮对话";
      $("previous").prepend(button);
      button.onclick=async()=>{
        const ticket=generation;
        button.disabled=true;
        button.textContent="正在读取上一轮…";
        try {
          const prior=await api("detail",{id});
          if(ticket!==generation || !button.isConnected) return;
          if(prior.id!==id || seen.has(id)) throw new Error();
          seen.add(id);
          const turn=document.createElement("article");
          turn.className="gov-prior";
          turn.innerHTML=`<div class="gov-request">${esc(prior.task)}</div>
            <div class="gov-line">${icon("bot")}<b>知识管家</b><small>${esc(states[prior.status] || "")}</small>
              <a class="text-link" href="${esc(link(id))}" data-run="${esc(id)}">打开此轮 ${icon("arrow")}</a>
            </div><p>${esc(prior.summary || "这轮没有保存结论。")}</p>`;
          button.replaceWith(turn);
          if(prior.parent && !seen.has(prior.parent)) earlierButton(prior.parent);
          $("stream").scrollTop=0;
        } catch(err) {
          if(ticket!==generation || !button.isConnected || revoked(err)) return;
          button.disabled=false;
          button.textContent="上一轮暂时不可用，重试";
        }
      };
    }
    function reset() {
      generation++;
      current=null;
      seen.clear();
      $("previous").replaceChildren();
      $("previous").hidden=true;
      $("panes").hidden=true;
      showPane("chat");
      for (const key of Object.keys(positions)) positions[key]=0;
      $("options").open=false;
    }
    function render(job) {
      if (current!==job.id) {
        current=job.id;
        seen.add(job.id);
        if(job.parent && !seen.has(job.parent)) {
          $("previous").hidden=false;
          earlierButton(job.parent);
        }
      }
      $("panes").hidden=false;
      const steps=job.events?.length || job.steps?.length || 0;
      const count=(job.work_items?.length||0)+(job.classes?.length||0)+(job.drafts?.length||0);
      $("step-count").textContent=steps?num(steps):"";
      $("result-count").textContent=count?num(count):"";
      $("state").textContent=states[job.status] || "";
      $("state").dataset.state=job.status;
      paneButtons[1].disabled=!steps && !job.program_receipts?.items?.length;
      paneButtons[2].disabled=!count && !job.summary && !job.findings?.length;
      if(paneButtons.some(b=>b.disabled && b.dataset.pane===root.dataset.pane)) showPane("chat");
    }
    return {reset,render,filterRecent,showPane};
  };
})();
