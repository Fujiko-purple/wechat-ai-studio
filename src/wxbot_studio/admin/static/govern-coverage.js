// The progress view is local and read-only. A shortcut prepares an editor, never a run.
(() => {
  "use strict";
  const shift = (iso, days) => {
    const d = new Date(iso+"T00:00:00Z");
    d.setUTCDate(d.getUTCDate()+days);
    return d.toISOString().slice(0,10);
  };
  window.renderGovCoverage = (host,r,{esc,num,date,group,prepare}) => {
    const initialized = Boolean(r.since);
    const last = r.days[0]?.day, first = r.days.at(-1)?.day;
    const start = initialized ? r.since : last;
    const prior = last && [shift(last,-6),first].sort().at(-1);
    const action = (key,label,primary=false) =>
      `<button type="button" class="btn${primary?" btn-primary":""}" data-start="${esc(key)}">${esc(label)}</button>`;
    host.innerHTML = `<section class="gc-progress">
      <div class="gc-scope"><b>${esc(group.name)}</b><small>截至 ${esc(date(r.as_of))} · ${esc(r.timezone)}</small></div>
      <div class="gc-overview">
        <small>${initialized?"从 "+esc(r.since)+" 起 · 仅统计全群增量":"还没有设置全群增量起点"}</small>
        <strong>${num(initialized?r.pending:r.total)} <span>${initialized?"条待完整检查":"条已归档群消息"}</span></strong>
        ${initialized && r.total?`<progress aria-label="已完整检查的消息" max="${r.total}" value="${r.complete}"></progress>
          <div>完整检查 ${num(r.complete)} / ${num(r.total)} 条 · 已检查 ${num(r.done_pieces)} / ${num(r.pieces)} 段</div>`:
          `<div>${r.total?esc(first+" 至 "+last)+" · "+num(r.days.length)+" 个有消息的日期":"所选范围尚无已归档消息。"}</div>`}
      </div>
      ${initialized?`<div class="gc-counts">
        <span>尚未检查<b>${num(r.new)}</b></span><span>处理到一半<b>${num(r.partial)}</b></span>
        <span>变更待重查<b>${num(r.changed)}</b></span></div>
        ${r.earlier?`<p class="gc-warning">有 ${num(r.earlier)} 条未查消息的时间早于已检查的记录，可能是后来补入。下次增量会重新核对。</p>`:""}
        ${r.changed?'<p>消息正文、发言身份或引用发生变化时，原检查记录不再覆盖新版本。</p>':""}
        ${r.pending?`<p>最早待查时间　${esc(date(r.earliest_pending))}</p>`:""}
        ${r.before_origin?`<p>起点以前另有 ${num(r.before_origin)} 条归档消息，未计入本次范围，可按日期另查。</p>`:""}`:
        `<p>从哪天开始由你决定。首次 AI 增量任务完成一批后记住起点，更早的资料仍可按日期另查。</p>`}
      ${r.total?`<div class="gc-actions">${initialized?
        r.pending?action("continue","准备增量任务",true):'<span class="gov-ok">当前没有待查增量</span>':
        action("last","从最近归档日开始",true)+(prior!==last?action("week","从最近 7 天开始"):"")+action("custom","自选起点")}</div>`:""}
      <small>这里只填入任务范围。预览并确认后才调用模型。按日期复查和本地体检都不改变增量记录。</small>
      ${r.days.length?`<div class="gc-heading"><b>按归档日复查</b><span>${initialized?"只看待查日期":""}</span>${initialized?'<input type="checkbox" aria-label="只看待查日期">':""}</div>
        <div class="gc-days" aria-live="polite"></div>
        <div class="gc-pages"><button type="button" data-page="-1">较新</button><small></small><button type="button" data-page="1">较早</button></div>`:""}
    </section>`;
    const list = host.querySelector(".gc-days");
    let current=0;
    const check = host.querySelector(".gc-heading input");
    function renderDays() {
      if (!list) return;
      const days = check?.checked ? r.days.filter(day=>day.complete<day.total) : r.days;
      const page = days.slice(current*7,current*7+7);
      list.innerHTML = page.map(d=>`<button type="button" data-date="${esc(d.day)}" title="按此日期准备专项复查">
        <span>${esc(d.day)}</span>
        ${initialized?`<progress aria-label="当日已检查" max="${d.total}" value="${d.complete}"></progress>`:""}
        <small>${initialized ? num(d.complete)+" / " : ""}${num(d.total)} 条${d.changed?" · "+num(d.changed)+" 条变更":""}</small>
        <b>复查</b></button>`).join("") || "<p>所有归档日都已检查。</p>";
      const controls=host.querySelector(".gc-pages");
      controls.hidden=days.length<=7;
      controls.querySelector("small").textContent=`第 ${current+1} / ${Math.ceil(days.length/7)} 页`;
      controls.querySelector('[data-page="-1"]').disabled=current===0;
      controls.querySelector('[data-page="1"]').disabled=(current+1)*7>=days.length;
    }
    if (check) check.onchange=()=>{current=0;renderDays();};
    host.querySelector(".gc-progress").onclick = e => {
      const b=e.target.closest("button");
      if (!b || b.disabled) return;
      if (b.dataset.page) {
        current+=Number(b.dataset.page);
        renderDays();
      } else if (b.dataset.date) {
        prepare("range", b.dataset.date, b.dataset.date);
      } else if (b.dataset.start) {
        const mode=b.dataset.start;
        prepare("incremental",mode==="custom"?"":mode==="week"?prior:start,r.today);
      }
    };
    renderDays();
  };
})();