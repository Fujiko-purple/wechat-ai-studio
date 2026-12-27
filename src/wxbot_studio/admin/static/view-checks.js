// Operator examples exercise the rule. They never patch the result set.
(() => {
  "use strict";
  function summary(r) {
    const parts = [r.scored ? "自动条件符合 " + r.passed + "/" + r.scored : "暂无可评分的自动样本"];
    if (r.missed) parts.push("漏收 "+r.missed);
    if (r.false_hits) parts.push("误收 "+r.false_hits);
    if (r.manual) parts.push("手动例外 "+r.manual);
    if (r.changed) parts.push("来源版本变化 "+r.changed);
    if (r.missing) parts.push("无法复查 "+r.missing);
    return parts.join(" · ");
  }

  function report(host, result, esc) {
    const r = result?.verification;
    const expanded = host.querySelector("details")?.open;
    host.hidden = !r;
    host.replaceChildren();
    if (!r) return;
    const issues = r.missed || r.false_hits || r.missing || r.changed;
    host.classList.toggle("v-check-warning",Boolean(issues));
    const section = document.createElement("details");
    section.open = Boolean(expanded || issues);
    const title = document.createElement("summary");
    title.textContent = "分类复查　"+summary(r);
    section.append(title);
    const explanation = document.createElement("p");
    explanation.textContent = "样本只用于核对当前分类，不改变入选结果。手选不计自动得分。";
    if (r.missing) explanation.textContent += " 已隐藏失效或不可见的样本。";
    section.append(explanation);
    for (const item of r.tests) {
      const row = document.createElement("div");
      row.className = "v-test";
      const verdict = item.expected ? (item.actual?"已归入":"漏收") : (item.actual?"误收":"已排除");
      const note = (item.manual?"手动例外 · ":"") + (item.changed?"版本变化 · ":"");
      row.innerHTML = '<span><b>'+esc(item.title)+'</b> <small>#'+Number(item.id)+' · v'+Number(item.version)+'</small></span>'+
        '<small>' +note+(item.expected?"应归入":"应排除")+'</small><span class="v-verdict">'+verdict+'</span>';
      row.classList.toggle("mismatch",item.expected!==item.actual);
      section.append(row);
    }
    host.append(section);
  }

  function editor(host, initial, api, changed, fail) {
    const rows = new Map((initial?.tests || []).map(t=>[t.id,{id:t.id,title:t.title,expected:t.expected,version:t.version,book:t.book}]));
    const input = host.querySelector("input");
    const examples = host.querySelector(".v-samples");
    const answers = host.querySelector(".v-sample-search");
    const hint = host.querySelector("[role=status]");
    let timer, serial=0;
    const checks = () => {
      const items = [...rows.values()];
      return {positive:items.filter(r=>r.expected).map(r=>r.id),negative:items.filter(r=>!r.expected).map(r=>r.id)};
    };
    function button(label, description, fn) {
      const el = document.createElement("button");
      el.type="button";
      el.textContent=label;
      el.setAttribute("aria-label",description);
      el.onclick=fn;
      return el;
    }
    function paint() {
      examples.replaceChildren();
      for (const row of rows.values()) {
        const entry=document.createElement("div");
        entry.className="v-sample";
        const name=document.createElement("strong");
        name.textContent=row.title;
        name.title=row.title+" · #"+row.id;
        const label=document.createElement("span");
        label.textContent=row.expected?"应归入":"应排除";
        entry.append(label,name,button("移除","移除复查样本 "+row.title,()=>{
          rows.delete(row.id);
          changed();
          paint();
          input.focus();
        }));
        examples.append(entry);
      }
      hint.textContent = rows.size ? "已选 "+rows.size+" 条，预览后查看实测结果。" : "";
    }
    function add(item, expected) {
      const count = [...rows.values()].filter(r=>r.expected===expected && r.id!==item.id).length;
      if (count>=8) {hint.textContent = "每组最多 8 条，请先移除一条样本。";return;}
      rows.set(item.id,{...item,expected});
      changed();
      paint();
      answers.replaceChildren();
      input.value="";
      input.focus();
    }
    async function search() {
      clearTimeout(timer);
      const query=input.value.trim(),ticket=++serial;
      answers.replaceChildren();
      if(!query) return;
      hint.textContent="正在查找…";
      try {
        const data=await api("examples",{query});
        if (!host.isConnected || ticket!==serial) return;
        hint.textContent=data.total ? "找到 "+data.total+" 条"+(data.total>data.items.length?"，仅展示前 8 条":"") : "没有找到符合的知识。";
        for (const item of data.items) {
          const entry=document.createElement("div");
          const title=document.createElement("b");
          title.textContent=item.title;
          const info=document.createElement("small");
          info.textContent=[item.kind,item.domain,"#"+item.id].filter(Boolean).join(" · ");
          const summary=document.createElement("p");
          summary.textContent=item.summary;
          const actions=document.createElement("div");
          actions.append(button("应归入","应归入 "+item.title,()=>add(item,true)),
                         button("应排除","应排除 "+item.title,()=>add(item,false)));
          entry.append(title,info,summary,actions);
          answers.append(entry);
        }
      } catch (err) {
        if (ticket!==serial || !host.isConnected) return;
        hint.textContent="查找失败，请重试。";
        if ([401,403].includes(err.status)) fail(err);
      }
    }
    input.oninput=e=>{
      e.stopPropagation();
      ++serial;
      clearTimeout(timer);
      answers.replaceChildren();
      if (!e.isComposing) timer=setTimeout(()=>{ if (host.isConnected) search(); },280);
    };
    input.onkeydown=e=>{
      if(e.key==="Enter" && !e.isComposing){e.preventDefault();search();}
    };
    checks.items = () => [...rows.values()].map(({id,title,expected,version,book}) => ({id,title,expected,version,book}));
    paint();
    return checks;
  }
  window.viewChecks = {report,summary,editor};
})();