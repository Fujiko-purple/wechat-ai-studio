// One item at a time. Topic filtering narrows the switcher, never the item's provenance.
(() => {
  "use strict";
  const sourceNotes = {
    "已更正": "这条说法后来被更正，仅作历史参考。",
    "确认": "这条原话确认了目前的说法。",
    "补充": "补充使用情境，便于理解这条知识。",
    "待核实": "这条线索仍需核对，暂不能据此下结论。",
    "原说法": "最初的说法，可与后续发言对照。"
  };
  const paint = color => /^#[0-9a-f]{6}$/i.test(color || "") ? color : "var(--accent)";
  const cyclic = (n, length) => (n + length) % length;
  let serial = 0;

  window.renderAtlasFlow = function renderAtlasFlow(el, ctx) {
    const {items, topics, selected:item, filter, choose, setFilter, esc, icon} = ctx;
    const root = document.createElement("div");
    root.className = "af-root";
    el.replaceChildren(root);
    if (!item) {
      root.innerHTML = '<p class="af-empty">没有匹配的知识，试试其他筛选条件。</p>';
      return () => {};
    }
    const uid = "af" + (++serial);
    const sources = item.sources || [];
    const destinations = item.topics.map(key=>topics.find(t=>t.id===key))
      .filter(t=>t && (!ctx.live || (t.id!=="unclassified" && ctx.snapshot.catalog.some(entry=>entry.id===t.id))));
    const pool = ctx.live ? items : items.filter(row=>!filter || row.topics.includes(filter));
    const at = pool.findIndex(row=>row.id===item.id);
    const focusState = item.status==="待核实" ? "待核实" : "确认";
    const sourceLabel = item.sourceTotal>sources.length ? `最近 ${sources.length} / 共 ${item.sourceTotal} 条` : sources.length+" 条";
    const preferred = sources.map(s=>s.state).lastIndexOf(focusState);
    let active = preferred >= 0 ? preferred : sources.length - 1;
    let expanded = sources.length <= 3;
    const tag = (step,name,count) => `<h3 class="af-stage"><span>${step}</span>${name}${count ? `<small>${count}</small>` : ""}</h3>`;
    const initials = name => esc(Array.from(name || "群")[0]);
    const topicRows = destinations.map(t=>{
      const count = items.filter(row=>row.topics.includes(t.id)).length;
      return `<button type="button" class="af-topic" aria-pressed="${t.id===filter}" title="${t.id===filter?"取消主题筛选":"筛选这个主题"}">
        <span class="af-symbol">${icon(t.icon)}</span>
        <span><b>${esc(t.name)}</b><small>${esc(t.description || count+" 条知识")}</small></span>
        ${icon("next")}</button>`;
    }).join("");
    root.innerHTML = `<div class="af-board">
      <svg class="af-lines" aria-hidden="true" xmlns="http://www.w3.org/2000/svg"></svg>
      <section class="af-column">
        ${tag("01",ctx.live?"本群原话":"群聊原话",sourceLabel)}
        <div class="af-lane af-quotes"></div>
      </section>
      <section class="af-column">
        ${tag("02",ctx.live?"当前知识":"整理结果")}
        <div class="af-lane">
          <article class="af-fact">
            <div class="af-head">
              <span class="af-kind">${icon("file")} ${esc(item.kind)}</span>
              <span class="af-state" data-state="${esc(item.status)}">${icon(item.status==="待核实" || item.status==="暂无来源"?"clock":"check")}${esc(item.status)}</span>
            </div>
            <h4>${esc(item.title)}</h4>
            ${ctx.live?`<small>${esc(item.version)}　${esc(item.change)}</small>`:""}
            <p class="af-summary">${esc(item.summary)}</p>
            ${sources.length ? `<div class="af-dates">${icon("clock")}${sources.length>1?
               esc(sources[0].date)+" 至 "+esc(sources.at(-1).date):esc(sources[0].date)} · ${esc(sourceLabel)}</div>`:""}
            <div class="af-note" aria-live="polite"></div>
          </article>
        </div>
      </section>
      <section class="af-column">
        ${tag("03",ctx.live?"匹配视图":"归入主题",destinations.length+" 个")}
        <div class="af-lane af-targets">${topicRows || '<p class="af-empty">暂未归入主题</p>'}</div>
      </section>
    </div>
    <div class="af-strip" aria-label="切换知识">
      <span class="af-position"><b>切换知识</b>${at>=0 ? (at+1)+" / "+pool.length : pool.length+" 条"}</span>
      <button type="button" class="af-arrow" data-move="-1" aria-label="上一条知识" ${pool.length<2?"disabled":""}>${icon("next")}</button>
      <div class="af-picks">
        ${pool.map((row,i)=>`<button type="button" data-pick="${i}" ${i===at?'aria-current="true"':""}
          title="${esc(row.title)}">${esc(row.title)}</button>`).join("")}
      </div>
      <button type="button" class="af-arrow" data-move="1" aria-label="下一条知识" ${pool.length<2?"disabled":""}>${icon("next")}</button>
    </div>`;

    const one = selector=>root.querySelector(selector);
    const board = one(".af-board");
    const wires = one(".af-lines");
    const quotes = one(".af-quotes");
    const fact = one(".af-fact");
    const targets = [...root.querySelectorAll(".af-topic")];
    targets.forEach((button,i)=>{
      const topic = destinations[i];
      button.style.setProperty("--af-tone",paint(topic.color));
      button.style.setProperty("--af-tint",paint(topic.tint));
      button.onclick = ()=>setFilter(topic.id===filter?"":topic.id);
    });

    function displayQuotes() {
      const visible = sources.map((s,i)=>i);
      if (!expanded) {
        const keep = new Set([active,sources.length-1]);
        for (let i=sources.length-1;keep.size<3 && i>=0;i--) keep.add(i);
        visible.splice(0,visible.length,...[...keep].sort((a,b)=>a-b));
      }
      quotes.innerHTML = visible.map(i=>{
        const s = sources[i];
        return `<button type="button" class="af-quote" data-quote="${i}" aria-pressed="${i===active}" data-state="${esc(s.state)}">
          <span class="af-head">
            <span class="af-person">${initials(s.by)}</span>
            <b>${esc(s.by)}</b>
            <time>${esc(s.date)}</time>
            <span class="af-state">${esc(s.state)}</span>
          </span>
          <span class="af-text">${esc(s.text)}</span>
        </button>`;
      }).join("") || '<p class="af-empty">还没有可回看的原话</p>';
      if (sources.length>3) {
        quotes.insertAdjacentHTML("beforeend",`<button type="button" class="af-more" aria-expanded="${expanded}">${expanded?"收起原话":"另有 "+(sources.length-3)+" 条原话"} ${icon("down")}</button>`);
      }
      updateNote();
    }
    function updateNote() {
      const selected = sources[active];
      const note = one(".af-note");
      if (!selected) {
        note.textContent = "缺少来源，需另行核实。";
        return;
      }
      note.dataset.state = selected.state;
      const old = sources.filter(source=>source.state==="已更正").length;
      const explanation = item.status==="已修订" && selected.state==="确认" && old
        ? `当前结论采用这条确认，另有 ${old} 条旧说法已被更正。`
        : sourceNotes[selected.state] || "请结合原文核对这条知识。";
      note.innerHTML = `<b>${esc(selected.date)} · ${esc(selected.by)} · ${esc(selected.state)}</b>
        <p>${esc(explanation)}</p>`;
    }

    // Use actual card geometry so translated text, zoom and stacked layouts stay connected.
    function draw() {
      if (!root.isConnected) return;
      const area = wires.getBoundingClientRect();
      if (!area.width || !area.height) return;
      const bounds = node=>{
        const rect = node.getBoundingClientRect();
        return {x:rect.left-area.left, y:rect.top-area.top, w:rect.width, h:rect.height};
      };
      const box = bounds(fact);
      const vertical = box.x < area.width * .2;
      const links = [];
      const colors = [];
      function join(rect, incoming, i, n, color, state) {
        const offset = n===1 ? 0 : i/(n-1) - .5;
        const x1 = incoming ? rect.x+(vertical ? 0 : rect.w) : box.x+(vertical ? 0 : box.w);
        const y1 = incoming ? rect.y+rect.h/2 : box.y+box.h*(vertical ? .75+offset*.15 : .5+offset*.45);
        const x2 = incoming ? box.x : rect.x;
        const y2 = incoming ? box.y+box.h*(vertical ? .25+offset*.15 : .5+offset*.45) : rect.y+rect.h/2;
        let d;
        if (vertical) {
          const rail = 14 + (incoming ? 1 : -1)*offset*11;
          d = `M${x1} ${y1} Q${rail} ${y1} ${rail} ${y1+17} V${y2-17} Q${rail} ${y2} ${x2} ${y2}`;
        } else {
          const mid = (x2-x1)*.54;
          d = `M${x1} ${y1} C${x1+mid} ${y1} ${x2-mid} ${y2} ${x2} ${y2}`;
        }
        const id = uid+"-ink-"+colors.length;
        colors.push(`<linearGradient id="${id}" gradientUnits="userSpaceOnUse" x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}">
          <stop stop-color="${incoming?color:"var(--accent)"}"/><stop offset="1" stop-color="${incoming?"var(--accent)":color}"/>
        </linearGradient>`);
        links.push(`<g class="af-wire ${state}">
          <path class="af-halo" d="${d}" stroke="url(#${id})"/>
          <path class="af-track" d="${d}" stroke="url(#${id})"/>
          ${state==="af-strong"?`<path class="af-pulse" d="${d}"/>`:""}
          <circle cx="${x1}" cy="${y1}" r="3.5" stroke="${incoming?color:"var(--accent)"}"/>
          <circle cx="${x2}" cy="${y2}" r="3.5" stroke="${incoming?"var(--accent)":color}"/>
        </g>`);
      }
      const notes = [...quotes.querySelectorAll(".af-quote")];
      notes.forEach((b,i)=>{
        const old = b.dataset.state==="已更正";
        const focus = Number(b.dataset.quote)===active;
        const color = old ? "#b58e72" : focus ? "var(--accent)" : "#918ad3";
        join(bounds(b),true,i,notes.length,color,(old?"af-past ":"")+(focus?"af-strong":"af-soft"));
      });
      targets.forEach((b,i)=>join(bounds(b),false,i,targets.length,paint(destinations[i].color),"af-branch"));
      wires.setAttribute("viewBox",`0 0 ${area.width} ${area.height}`);
      wires.innerHTML = `<defs>${colors.join("")}</defs>${links.join("")}`;
    }
    let frame;
    function refresh() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(draw);
    }

    displayQuotes();
    quotes.onclick = e=>{
      const button = e.target.closest("button");
      if (!button) return;
      if (button.classList.contains("af-more")) {
        expanded = !expanded;
        displayQuotes();
        one(".af-more").focus({preventScroll:true});
      } else {
        active = Number(button.dataset.quote);
        for (const b of quotes.querySelectorAll(".af-quote")) b.setAttribute("aria-pressed",b===button);
        updateNote();
      }
      refresh();
    };

    const strip = one(".af-strip");
    const picks = one(".af-picks");
    const current = picks.querySelector("[aria-current]");
    if (current) picks.scrollLeft = current.offsetLeft - (picks.clientWidth-current.offsetWidth)/2;
    function select(index) {
      if (index===at || !pool[index]) return;
      const focused = document.activeElement;
      const keyboard = strip.contains(focused) && focused.matches(":focus-visible");
      choose(pool[index].id);
      if (keyboard) {
        const selector = focused.dataset.move ? '[data-move="'+focused.dataset.move+'"]' : '.af-picks [aria-current]';
        el.querySelector(selector)?.focus({preventScroll:true});
      }
    }
    strip.onclick = e=>{
      const b = e.target.closest("button");
      if (!b || b.disabled) return;
      select(b.hasAttribute("data-pick") ? Number(b.dataset.pick) : cyclic(at+Number(b.dataset.move),pool.length));
    };
    picks.onkeydown = e=>{
      if (e.key!=="ArrowLeft" && e.key!=="ArrowRight") return;
      e.preventDefault();
      const pos = Number(e.target.dataset.pick);
      const next = cyclic(pos+(e.key==="ArrowRight"?1:-1),pool.length);
      picks.children[next]?.focus({preventScroll:true});
      picks.children[next]?.scrollIntoView({block:"nearest",inline:"nearest"});
    };

    const observer = new ResizeObserver(refresh);
    for (const element of [board,fact,quotes,...targets]) observer.observe(element);
    refresh();
    return ()=>{
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  };
})();
