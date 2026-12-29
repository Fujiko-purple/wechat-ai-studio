// Presentation only. The server still owns task scope, model consent and review.
(() => {
  "use strict";
  window.createGovernConversation = ({root, api, esc, icon, num, link, revoked, states, locate, visible,
      stateLabel=job=>states[job.status],stateColor=job=>job.status,
      adjustment,rejected,pairedValidation,refusalHint,openIssues,detailsFor,thoughtLine}) => {
    const $ = id => document.getElementById("gov-"+id);
    const paneButtons = Array.from($("panes").querySelectorAll("[data-pane]"));
    const historyButtons = Array.from(root.querySelectorAll("[data-run-filter]"));
    const positions = {chat:0,activity:0,results:0};
    let folded = false, generation = 0, current = null, recentFilter = "all";
    const seen = new Set();

    // Keep the preceding turn already shown in this task. Older turns still require
    // an explicit, authorized detail read. Never copy tool material into the next request.
    let pendingParent=null, follow=false, live=false, reading=false, frame=0;
    let anchor=null;
    const stream=$("stream"), options=$("options"), panel=$("panel");
    const rangeSelect=$("window"), dateMode=rangeSelect.querySelector('[value="range"]');
    function syncComposer() {
      const local=$("model").value==="local";
      $("mode-note").textContent = local ? "本机体检仅盘点来源与重复线索，输入仅作备注。" : "先核对范围和模型，再确认开始。";
      const from=$("from").value, to=$("to").value;
      const dates=from && to ? (from===to ? from : from+" – "+to) : "自选日期";
      dateMode.textContent=rangeSelect.value==="range"?dates:"自选日期";
      const catalog=rangeSelect.querySelector('[value="catalog"]');
      const sources=!local && $("catalog-sources").checked && !$("catalog-sources-field").hidden;
      catalog.textContent=sources?"知识与关联原话":"仅现有知识";
      rangeSelect.title=rangeSelect.selectedOptions[0]?.textContent || "";
      $("model").title=$("model").selectedOptions[0]?.textContent || "";
      options.classList.toggle("tuned", ($("depth").value==="extended" || $("token-limit").value) && !local || !$("dates").hidden ||
        ($("catalog-sources").checked && rangeSelect.value==="catalog" && !local));
    }

    function placePanel() {
      if(!options.open || !options.getClientRects().length) return;
      const box=$("editor").querySelector(".gov-input").getBoundingClientRect();
      const bounds=options.closest(".gov-main").getBoundingClientRect();
      const above=box.top-Math.max(bounds.top,0)-16;
      const below=Math.min(bounds.bottom,innerHeight)-box.bottom-16;
      const down=below>above && above<260;
      panel.classList.toggle("below",down);
      panel.style.maxHeight=Math.max(140,down?below:above)+"px";
    }
    function closeOptions() {
      options.open=false;
      options.querySelector("summary").focus({preventScroll:true});
    }
    function editDates(){
      options.open=true;
      placePanel();
      panel.scrollTop=0;
      const start=$("from").disabled ? $("to") : $("from");
      start.focus({preventScroll:true});
    }
    options.ontoggle=()=>{placePanel();if(options.open)panel.scrollTop=0;};
    $("done").onclick=closeOptions;
    document.addEventListener("pointerdown",event=>{
      if(options.open && !options.contains(event.target) && !event.target.closest("dialog")) options.open=false;
    });
    document.addEventListener("focusin",event=>{
      if(options.open && !options.contains(event.target) && !event.target.closest("dialog")) options.open=false;
    });
    document.addEventListener("keydown",event=>{
      if(event.key==="Escape" && options.open && !event.isComposing && !document.querySelector("dialog[open]")){
        event.preventDefault();
        closeOptions();
      }
    });
    $("editor").addEventListener("invalid",event=>{
      if(panel.contains(event.target)) { options.open=true;placePanel(); }
    },true);
    window.addEventListener("resize",placePanel);
    new ResizeObserver(placePanel).observe($("editor"));

    function retain(prior) {
      pendingParent=prior?{id:prior.id,task:prior.task,status:prior.status,summary:prior.summary,
        parent:prior.parent,acceptance_result:prior.acceptance_result,scope:link("")}:null;
    }

    function priorTurn(prior,button) {
      seen.add(prior.id);
      const turn=document.createElement("article");
      turn.className="gov-prior";
      const shortfall=prior.acceptance_result?.status==="unmet"?prior.acceptance_result:null;
      const text=visible(shortfall?shortfall.rows.map(r=>r.label+" "+num(r.count)+"/"+num(r.required)).join(" · ")+"。"+shortfall.next:
        prior.summary || "这轮没有保存结论。");
      turn.innerHTML=`<div class="gov-request">${esc(prior.task)}</div>
        <div class="gov-line"><small>上轮 · ${esc(stateLabel(prior)||"")}</small>
          <a class="text-link" href="${esc(link(prior.id))}" data-run="${esc(prior.id)}">打开此轮 ${icon("arrow")}</a>
        </div>${text.length>230 ? `<details><summary>查看上轮结论 · ${num(text.length)} 字</summary>${summary(text)}</details>` : summary(text)}`;
      if(button) button.replaceWith(turn); else $("previous").prepend(turn);
      if(prior.parent && !seen.has(prior.parent)) earlierButton(prior.parent);
    }

    function bottom() {
      reading=false;
      follow=true;
      $("latest").hidden=true;
      stream.scrollTop=stream.scrollHeight;
    }
    $("latest").onclick=bottom;
    stream.addEventListener("scroll",()=>{
      if(!current || root.dataset.pane!=="chat")return;
      follow=!reading && stream.scrollHeight-stream.scrollTop-stream.clientHeight<=28;
      $("latest").hidden=follow || !live;
    },{passive:true});
    function pause(){
      if (!live || root.dataset.pane!=="chat") return;
      follow=false;
      cancelAnimationFrame(frame);
      $("latest").hidden=false;
    }
    stream.addEventListener("click",event=>{
      if (live && root.dataset.pane==="chat" && event.target.closest("button,summary")){
        // The receipt arrives asynchronously. A focus-induced scroll while it
        // loads must not re-arm follow before the user can read the new content.
        reading=true;
        pause();
      }
    },true);
    stream.addEventListener("wheel",e=>{if(e.deltaY<0)pause();},{passive:true});
    stream.addEventListener("touchstart",pause,{passive:true});
    stream.addEventListener("keydown",e=>{if(["ArrowUp","PageUp","Home"].includes(e.key))pause();});
    function afterRender(job){
      if(anchor && anchor.element.isConnected && anchor.element.getClientRects().length){
        // A second adjacent tool can add a group heading above an open receipt.
        // Keep the operator's place even when the event itself hasn't changed.
        stream.scrollTop += anchor.element.getBoundingClientRect().top-anchor.top;
      }
      anchor=null;
      const running=["queued","running"].includes(job.status);
      const ended=live && !running;
      live=running;
      const id=job.id;
      if(!live) $("latest").hidden=true;
      cancelAnimationFrame(frame);
      frame=requestAnimationFrame(()=>{
        if(id!==current || root.dataset.pane!=="chat")return;
        if(!follow) {
          $("latest").hidden=!running || (!reading && stream.scrollHeight<=stream.clientHeight+stream.scrollTop+28);
          return;
        }
        if(ended) {
          const delta=$("conclusion").getBoundingClientRect().top-stream.getBoundingClientRect().top;
          if(delta>stream.clientHeight-85) stream.scrollTop+=delta-34;
        } else if(live) bottom();
      });
    }

    const problem=e=>["error","failed","rejected","stopped","cancelled"].includes(e.status);
    const issues=$("issues");
    issues.onclick=()=>{
      showPane("activity");
      stream.scrollTop=0;
      openIssues();
    };
    function renderIssues(job) {
      const events=job.events || [];
      const errors=events.filter(problem).length;
      const adjustments=events.filter(adjustment).length;
      issues.hidden=!errors && !adjustments;
      if(issues.hidden)return;
      const action=adjustments?"调整 "+num(adjustments)+" 次":num(errors)+" 个异常步骤";
      const label=action+(stateLabel(job)?" · 任务"+stateLabel(job):"");
      issues.querySelector("span").textContent=label;
      issues.title="查看异常、调整和后续调用";
      issues.setAttribute("aria-label",label+"，"+issues.title);
    }

    // The summary uses the same public events as the detailed timeline. Clicking a row
    // opens its saved receipt on demand, without replaying the tool or model.
    function recap(job) {
      const host=$("recap");
      const events=job.events || [];
      if(!events.length || ["queued","running"].includes(job.status)){
        host.hidden=true;
        return;
      }
      const signature=events.filter(e=>e.thought).map(e=>e.seq).join(",");
      if(host.dataset.job===job.id && host.dataset.thoughts===signature) return;
      host.dataset.job=job.id;
      host.dataset.thoughts=signature;
      const groups=[];
      for(const [index,event] of events.entries()) {
        if(event.thought && event.kind==="model")groups.push([{seq:event.seq,thinking:event}]);
        if(!["tool","model","plan","verify","checkpoint","recovery"].includes(event.kind) &&
           !problem(event) && !adjustment(event))continue;
        if((event.kind==="finish" && event.summary===job.summary) || pairedValidation(event,events[index+1]))continue;
        // Keep a recorded plan, skip a bare tool name repeated by the next row
        // and the verbatim final answer. Both remain in the full event log.
        const next=events[index+1];
        if(event.kind==="model" && !problem(event) &&
          (event.summary===job.summary || (next?.kind==="finish" && job.status==="completed") ||
           (next?.kind==="tool" && next.batch===event.batch && next.round===event.round &&
            (!event.intent || event.intent===next.intent))))continue;
        const previous=groups.at(-1)?.at(-1);
        const repeatedRejection=event.kind==="notice" && rejected(event) && previous?.kind==="notice" &&
          rejected(previous) && previous.batch===event.batch && previous.summary===event.summary;
        if(repeatedRejection || (event.kind==="tool" && previous?.kind==="tool" && previous.batch===event.batch &&
            previous.round===event.round && previous.seq+1===event.seq && !problem(previous) && !problem(event))){
          groups.at(-1).push(event);
        }else groups.push([event]);
      }
      const actionNames={catalog:"查找知识",find:"查找知识",inspect:"核对条目",inspect_many:"核对条目",
        read_sources:"查看原话",read_material:"阅读材料",draft:"整理建议"};
      const symbols={catalog:"search",find:"search",inspect:"book",inspect_many:"book",draft:"file",
        read_classifications:"layers",compare_classifications:"lineage",
        read_neighborhood:"lineage",read_classification_queue:"stack",propose_semantic_classification:"layers",
        read_classification_boundary:"layers",
        propose_relation:"lineage",propose_class_connection:"lineage",
        read_sources:"records",read_material:"book",check_source:"records",classify:"stack"};
      function line(events) {
        const event=events[0], tool=event.kind==="tool", model=event.kind==="model";
        if(event.thinking)return thoughtLine(event.thinking,"recap");
        const problemEvent=problem(event);
        const head=events.length>1 ? (tool?"工具调用":"请求未执行")+" ×"+num(events.length) :
          rejected(event)?(event.kind==="notice"?"请求未执行":"未执行 · "+visible(event.label || "工具请求")):
            (tool && actionNames[event.tool]) || visible(event.label) || (model?"分析":tool?"调用工具":"执行步骤");
        const detail=events.length>1 && tool?events.map(e=>e.label||e.tool).join("、"):
          problemEvent?event.summary:tool?([event.subject,event.summary].filter(Boolean).join(" · ") || event.intent || event.tool):
            event.intent || event.subject || event.summary;
        const full=detail && detail!==head?visible(detail).replace(/\s+/g," ").trim():"";
        const draft=!problemEvent && event.tool==="draft" && job.drafts?.find(d=>d.title && event.summary?.startsWith(d.title+" · "));
        const trial=({ok:"试查有改善",warning:"试查需复核",unavailable:"暂未验证"})[draft?.trial?.status];
        const text=refusalHint(event) || (draft && trial ? draft.title+" · "+trial : full);
        const glyph=problemEvent?"warning":adjustment(event)?"refresh":model?"spark":tool?symbols[event.tool]||"trace":"check";
        const seq=Number(event.seq), target=(events.length>1?"gov-receipt-group-":"gov-receipt-")+seq;
        const body=events.length>1 ? events.map(e=>line([e])).join("") :
          `${text?`<p>${esc(text)}</p>`:""}<div class="ga-payload" hidden></div>
            <button type="button" class="text-link" data-jump-step="${seq}">在执行轨迹中定位 ${icon("next")}</button>`;
        return `<div class="gov-recap-step">
          <button type="button" class="gov-action-line${problemEvent?" has-issue":adjustment(event)?" adjusted":""}" data-step="${seq}"
            aria-controls="${target}" aria-expanded="false" aria-label="执行步骤 ${num(seq)} · ${esc(head)}">
            <i class="gov-step-icon">${icon(glyph)}${icon("down")}</i><span>${esc(head)}</span>${text?`<small>${esc(text)}</small>`:""}
            <i class="ga-action" aria-live="polite"></i>
          </button>
          <div id="${target}" class="gov-inline-receipt">${body}</div></div>`;
      }
      // Keep a thought with its action, even when only the latest five actions are shown.
      let start=groups.length, actions=0;
      while(start && (actions<5 || groups[start-1][0].thinking)){
        if(!groups[--start][0].thinking)actions++;
      }
      host.innerHTML=(start?`<button type="button" class="gov-older-steps" data-jump-step="${Number(events[0].seq)}">${icon("clock")} 从头查看</button>`:"")+groups.slice(start).map(line).join("");
      const byStep=new Map(events.map(event=>[event.seq,event]));
      for(const button of host.querySelectorAll("button[data-step]")){
        const event=byStep.get(Number(button.dataset.step));
        const body=button.nextElementSibling;
        const payload=body.querySelector(":scope > .ga-payload");
        button.dataset.hint="展开详情";
        button.onclick=()=>{
          if(payload && event.has_detail)return detailsFor(button,event,payload,true);
          button.setAttribute("aria-expanded",button.getAttribute("aria-expanded")!=="true");
        };
      }
      host.hidden=!groups.length;
    }

    $("recap").onclick=event=>{
      const button=event.target.closest("[data-jump-step]");
      if(!button)return;
      showPane("activity");
      const seq=Number(button.dataset.jumpStep);
      if(!seq || !locate(seq) || button.classList.contains("gov-older-steps"))return;
      const toggle=$("activity").querySelector(`[data-event="${seq}"] .ga-detail-toggle`);
      if(toggle && !toggle.disabled && toggle.getAttribute("aria-expanded")!=="true")toggle.click();
    };

    // Only structure plain text. Do not turn model-provided links, object IDs
    // or HTML into actions or mark them as verified evidence.
    function summary(text){
      const lines=visible(text).split(/\n+|(?=[①-⑳])|(?<=[。！？；])\s*(?=(?:分类建议|核对建议|待核对|结论|总结)[：:]|【[^】\n]{1,28}】|[一二三四五六七八九十]{1,3}、|\d{1,2}(?:、|\.\s))/u);
      return '<div class="gov-statement">'+lines.map(line=>{
        const value=line.trim();
        if(!value)return "";
        const head=value.match(/^【[^】\n]{1,28}】|^(?:(?:[①-⑳]|[一二三四五六七八九十]{1,3}、|\d{1,2}(?:、|\.\s))\s*[^：:\n]{1,28}|分类建议|核对建议|待核对|结论|总结)[：:]/u)?.[0] || "";
        return "<p>"+(head?"<strong>"+esc(head)+"</strong>":"")+esc(value.slice(head.length))+"</p>";
      }).join("")+"</div>";
    }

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
      $("latest").hidden=true;
      $("options").open=false;
      for (const button of paneButtons) button.setAttribute("aria-pressed",String(button.dataset.pane===key));
      $("stream").scrollTop = positions[key];
    }
    for (const button of paneButtons) button.onclick = () => showPane(button.dataset.pane);
    $("show-activity").onclick=()=>{
      showPane("activity");
      paneButtons[1].focus({preventScroll:true});
    };
    $("toggle-history").onclick = () => {
      const hidden=root.classList.toggle("history-hidden");
      const button=$("toggle-history");
      button.setAttribute("aria-expanded",String(!hidden));
      button.title=hidden?"展开历史任务":"收起历史任务";
      button.setAttribute("aria-label",button.title);
    };
    const menus=[$("tools"),$("tools-small")];
    for (const menu of menus) {
      menu.addEventListener("click",event=>{
        if(event.target.closest("a,button")) menu.open=false;
      });
      menu.addEventListener("keydown",event=>{
        if(event.key==="Escape" && menu.open){
          event.preventDefault();
          menu.open=false;
          menu.querySelector("summary").focus();
        }
      });
    }
    function closeTools(event){
      for(const menu of menus)if(menu.open && !menu.contains(event.target))menu.open=false;
    }
    document.addEventListener("pointerdown",closeTools);
    document.addEventListener("focusin",closeTools);

    function filterRecent(key=recentFilter) {
      recentFilter=key;
      for(const button of historyButtons) button.setAttribute("aria-pressed",String(button.dataset.runFilter===key));
      const links=$("runs").querySelectorAll("a[data-state]");
      let count=0;
      for(const row of links) {
        row.hidden=key!=="all" && !(key==="live"?["queued","running"]:["partial","cancelled","failed","unmet"]).includes(row.dataset.state);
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
          priorTurn(prior,button);
          $("stream").scrollTop=0;
        } catch(err) {
          if(ticket!==generation || !button.isConnected || revoked(err)) return;
          button.disabled=false;
          button.textContent="上一轮暂时不可用，重试";
        }
      };
    }
    function reset(clear=false) {
      generation++;
      cancelAnimationFrame(frame);
      if(clear) pendingParent=null;
      follow=live=reading=false;
      anchor=null;
      $("latest").hidden=true;
      $("recap").replaceChildren();
      $("recap").hidden=true;
      delete $("recap").dataset.job;
      current=null;
      seen.clear();
      $("previous").replaceChildren();
      $("previous").hidden=true;
      $("panes").hidden=true;
      $("state").textContent="";
      $("metadata").textContent="";
      $("name").removeAttribute("title");
      for(const menu of menus)menu.open=false;
      showPane("chat");
      for (const key of Object.keys(positions)) positions[key]=0;
      $("options").open=false;
    }
    function render(job) {
      if(current===job.id && live && !follow && root.dataset.pane==="chat"){
        const viewport=stream.getBoundingClientRect();
        const shown=el=>{
          const box=el.getBoundingClientRect();
          return box.bottom>viewport.top && box.top<viewport.bottom && box.height;
        };
        const element=Array.from($("activity").querySelectorAll(".ga-activity:has(.ga-detail-toggle[aria-expanded=true])")).find(shown)
          || Array.from($("activity").querySelectorAll(".ga-activity:not([hidden])")).find(shown);
        if(element)anchor={element,top:element.getBoundingClientRect().top};
      }
      if (current!==job.id) {
        current=job.id;
        $("info").open=Boolean(job.catalog_source_paging || ["queued","running"].includes(job.status));
        seen.add(job.id);
        if(job.parent && !seen.has(job.parent)) {
          $("previous").hidden=false;
          if(pendingParent?.id===job.parent && pendingParent.scope===link("")) priorTurn(pendingParent);
          else earlierButton(job.parent);
        }
        pendingParent=null;
        follow=["running","queued"].includes(job.status);
      }
      root.dataset.status=job.status;
      renderIssues(job);
      recap(job);
      $("panes").hidden=false;
      const steps=job.events?.length || job.steps?.length || 0;
      const count=(job.work_items?.length||0)+(job.classes?.length||0)+(job.drafts?.length||0);
      $("step-count").textContent=steps?num(steps):"";
      $("result-count").textContent=count?num(count):"";
      $("state").textContent=stateLabel(job) || "";
      $("state").dataset.state=stateColor(job);
      const last=job.events?.at(-1);
      const elapsed=Date.parse(last?.at)-Date.parse(job.created_at);
      const seconds=Math.round(elapsed/1000);
      $("elapsed").hidden=last?.kind!=="finish" || !(seconds>0) || ["running","queued"].includes(job.status);
      if(!$("elapsed").hidden){
        $("elapsed").textContent=seconds<60?seconds+" 秒":Math.floor(seconds/60)+" 分 "+seconds%60+" 秒";
        $("elapsed").title="从任务创建到结束步骤";
      }
      paneButtons[1].disabled=!steps && !job.program_receipts?.items?.length;
      $("show-activity").hidden=paneButtons[1].disabled || ["running","queued"].includes(job.status);
      paneButtons[2].disabled=!count && !job.summary && !job.findings?.length;
      if(paneButtons.some(b=>b.disabled && b.dataset.pane===root.dataset.pane)) showPane("chat");
    }
    return {reset,render,filterRecent,showPane,retain,afterRender,syncComposer,editDates,summary};
  };
})();
