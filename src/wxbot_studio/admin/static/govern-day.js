// A separate one-day check. No model request is sent by opening this panel or changing dates.
(() => {
  "use strict";
  window.createMemberDay = ({api,dialog,closeDialog,valid,navigate,esc,num,date,revoked,message,batchPlan}) => {
    const $ = id=>document.getElementById("gov-"+id);

    function fail(ticket,error) {
      if (!valid(ticket) || revoked(error)) return;
      $("modal-error").textContent=message(error);
      $("modal-error").hidden=false;
    }
    async function confirm(group,member,day,today) {
      const request={mode:"member_day",member:member.member,day};
      const ticket=dialog("核对发言范围","<p>正在核对本人身份和完整日期…</p>");
      try {
        const p=await api("preview",request);
        if (!valid(ticket)) return;
        const mark=dialog("试算单日近况",`<div class="gd-preview">
          <button class="text-link" id="gov-day-back">← 重新选择</button>
          <dl>
            <dt>账号与群</dt><dd>${esc(group.owner)} · ${esc(group.name)}</dd>
            <dt>成员</dt><dd>${esc(p.name)} · #${num(p.member)}</dd>
            <dt>日期</dt><dd>${esc(p.day)}${p.day===today?" · 截至本次预览":""}</dd>
            <dt>本人文字</dt><dd>${num(p.selected)} 条，${num(p.selected_parts)} 段</dd>
            <dt>核对方式</dt><dd>${esc(p.model_label)} · 最多 ${num(p.calls)} 次请求</dd>
          </dl>${batchPlan(p)}
          ${p.account_rule?`<details class="gov-rule"><summary>随任务提交 · 成员近况 v${num(p.account_rule.revision)}</summary><p>${esc(p.account_rule.text)}</p></details>`:""}
          <p>先逐段提取本人陈述，再用当天材料独立核对转述和更正。只在本机保存工作稿，保留以前的结果。不更新画像，不推进全群增量。</p>
          <label class="gov-consent"><input type="checkbox" id="gov-consent"><span>我同意本次将选定成员当天的文字与时间发给上述模型试算，其他人的发言和正式画像不随附。</span></label></div>`,
          member.previous?"重新试算":"开始试算",async()=>{
            const result=await api("start",{...request,token:p.token,consent:true});
            if (!valid(mark)) return;
            closeDialog();
            navigate(result.id);
          });
        $("day-back").onclick=()=>open(group,day,today);
        $("ok").disabled=true;
        $("consent").onchange=()=>{$("ok").disabled=!$("consent").checked;};
      } catch(error) {
        if (valid(ticket)) $("modal-content").innerHTML='<button class="text-link" id="gov-day-back">← 重新选择</button>';
        if (valid(ticket)) $("day-back").onclick=()=>open(group,day,today);
        fail(ticket,error);
      }
    }

    function open(group,day,today,focus=0) {
      const ticket=dialog("成员近况",`<section class="gd">
        <div class="gc-scope"><b>${esc(group.name)}</b>
          <input type="date" id="gov-for-day" aria-label="核对日期" min="1970-01-01" max="${esc(today)}" value="${esc(day)}"></div>
        <div id="gov-day-people" aria-live="polite"></div></section>`);
      let generation=0;
      async function refresh() {
        const key=++generation, input=$("for-day"), host=$("day-people");
        const selected=input.value;
        $("modal-error").hidden=true;
        if (!selected || !input.validity.valid) {
          host.textContent="请选一个不晚于今天的日期。";
          return;
        }
        host.textContent="正在核对当日发言身份…";
        try {
          const r=await api("member_day",{day:selected});
          if (key!==generation || !valid(ticket)) return;
          if(focus)r.members.sort((a,b)=>Number(b.member===focus)-Number(a.member===focus));
          host.innerHTML=`<div class="gc-overview">
            <strong>${num(r.linked)} <span>条可按本人核对的文字</span></strong>
            <div>当日文字 ${num(r.total)} 条 · 账号发言 ${num(r.accounts)} 条 · 身份待核 ${num(r.unlinked)} 条</div>
          </div>
          <p>按成员标识精确核对，不按昵称推断。工作稿只供人核查，与增量整理分开。</p>
          ${r.latest_day && r.latest_day!==selected?`<button class="text-link" data-day="${esc(r.latest_day)}">最近可核对日　${esc(r.latest_day)} →</button>`:""}
          ${r.available?"":'<p class="gov-tip">本次启动没有配置模型，只能查看发言数量和旧稿。</p>'}
          <div class="gd-people">${r.members.map((m,i)=>`<div>
            <div><b>${esc(m.name)}</b><small>${focus===m.member?"所选成员 · ":""}编号 ${num(m.member)} · ${num(m.count)} 条</small></div>
            ${m.previous?`<button class="text-link" data-prior="${i}">查看上次</button>`:""}
            ${m.count?`<button class="btn" data-member="${i}" ${r.available?"":"disabled"}>${m.previous?"重算":"预览"}</button>`:'<small>无本人发言</small>'}
          </div>`).join("") || "<p>本群还没有可以验证身份的成员。</p>"}</div>`;
          host.onclick=e=>{
            const b=e.target.closest("button");
            if (!b || b.disabled || !valid(ticket) || key!==generation) return;
            if (b.dataset.day) {input.value=b.dataset.day;refresh();}
            if (b.dataset.prior) {closeDialog();navigate(r.members[Number(b.dataset.prior)].previous.id);}
            if (b.dataset.member) confirm(group,r.members[Number(b.dataset.member)],selected,today);
          };
        } catch(error) {
          if (key!==generation || !valid(ticket)) return;
          host.textContent="";
          fail(ticket,error);
        }
      }
      $("for-day").onchange=refresh;
      refresh();
    }

    function result(row) {
      const day=row.daily;
      if (!day) return "";
      if (day.stale) return `<p class="gov-tip caution">${esc(day.notice)} 旧稿不再用于后续核对。</p>`;
      if (row.status!=="completed") return "";
      return `<section class="gd-output"><h3>${esc(row.object_title)} · 单日工作稿</h3>
        <small>仅用于核对，未用于群聊回复或改写成员资料。</small>
        ${day.items.map(item=>`<article><b>${esc(item.summary)}</b>
          <blockquote>${esc(item.quote)}</blockquote>
          <small>本人原话 · ${esc(date(item.ts))} · 第 ${num(item.batch)} 批 / ${esc(item.ref)} / 第 ${num(item.part)} 段</small>
        </article>`).join("") || '<p class="gov-tip">没有可确认的本人陈述，旧资料保持不变。</p>'}
        ${Object.keys(day.reasons || {}).length ? `<small>未采纳　${Object.entries(day.reasons).map(([label,n])=>esc(label)+" "+num(n)+" 项").join(" · ")}</small>`:""}
        <p>交给管家复查时会另行确认当日群聊范围。</p></section>`;
    }
    return {open,result};
  };
})();