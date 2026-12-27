// Fixed, synthetic A/B results. Opening this page never calls a model or loads a chat transcript.
(() => {
  "use strict";
  const source = document.currentScript.dataset.layoutSrc;
  let stored;

  async function open(root, key) {
    root.innerHTML = '<p class="empty" role="status">正在打开虚构群聊对照…</p>';
    try {
      if (!stored) {
        const res = await fetch(source, {cache:"no-store", credentials:"same-origin"});
        if (!res.ok) throw new Error();
        const snapshot = await res.json();
        if (snapshot.format!==1 || snapshot.model!=="cn:deepseek-v4.1-flash" || !snapshot.cases?.length ||
            snapshot.cases.some(c => !["before","after"].every(k => snapshot.results[c[k]?.request]?.messages?.length===2))) {
          throw new Error();
        }
        stored = snapshot;
      }
      if (root.isConnected) render(root, stored, key);
    } catch {
      root.innerHTML = '<div class="panel"><p role="alert">对照记录没有加载成功。其他试查功能仍可使用。</p><div class="toolbar"><a class="link" href="#lab">返回试查</a><button class="btn">重新加载</button></div></div>';
      root.querySelector("button").onclick = () => open(root, key);
    }
  }

  function render(root, data, key) {
    const cases = data.cases;
    const query = selector => root.querySelector(selector);
    const result = (c, side) => data.results[c[side].request];
    const fastAvailable = cases.every(c=>c.before.quick && c.after.quick);
    const record = (c,side) => fast ? c[side].quick : result(c,side);
    const hit = (c,side) => fast ? c[side].quick.hit : c[side].hit;
    const label = (c,side) => hit(c,side) ? "命中" : "未命中";
    let index = Math.max(0, cases.findIndex(c=>c.key===key)), fast = false, show = "answers";
    const sections = [
      ["群聊场景",c=>!c.validation && !c.new_check && !c.final_check],
      ["日期换算",c=>c.validation],
      ["追加复测",c=>c.new_check],
      ["新增场景",c=>c.final_check],
    ];
    root.innerHTML = `<div class="layout-path">
        <a class="link" href="#lab">${icon("back")}返回试查</a>
        <a class="link" href="#lab/quality">同题回答对照${icon("arrow")}</a>
        <span>虚构群聊 · DeepSeek 4.1 Flash</span>
      </div>
      <section class="layout-metrics panel" aria-label="对照概览">
        <div class="layout-info"><h2>群聊上下文对照</h2>
          <p>同一人设、问题与资料，保留原始发言顺序。打开记录不会调用模型。</p>
        </div>
        <div class="layout-totals" aria-live="polite"></div>
      </section>
      <div class="layout-grid">
        <section class="layout-menu panel" aria-label="选择对照样例">
          <div class="layout-list" role="group" aria-label="场景"></div>
          <label class="layout-select">场景<select aria-label="选择场景">${cases.map((c,i)=>`<option value="${i}">${i+1}. ${esc(c.title)}</option>`).join("")}</select></label>
        </section>
        <div class="layout-body">
          <article class="layout-detail panel">
            <div class="layout-controls"><div><small id="layout-number"></small><h2 id="layout-title"></h2></div>
              <div class="toolbar"><button class="btn" data-step="-1" aria-label="上一题">${icon("back")}</button><button class="btn" data-step="1" aria-label="下一题">${icon("arrow")}</button></div>
            </div>
            <div class="layout-question"></div>
            <div class="layout-actions">
              <div class="layout-switch" role="group" aria-label="显示内容">
                <button data-mode="answers" aria-pressed="true">回答对照</button>
                <button data-mode="inputs" aria-pressed="false">完整输入</button>
              </div>
              ${fastAvailable?`<select id="layout-run" aria-label="模型测试设置">
                <option value="reply">主回复设置</option><option value="quick">快速测试设置</option>
              </select>`:""}
            </div>
            <div id="layout-results" aria-live="polite"></div>
          </article>
          <details class="layout-method panel"><summary>如何看这组结果</summary>
            <p>两列都按时间排列。旧编排复现 Studio 早期的常见输入，包括超过 2,000 字时的折叠。本轮编排显示提问人、同名标记、可见引用与本地时间，并保留长发言。两边的测试人设、问题、原始群聊和候选资料相同。</p>
            <p>这里固定了回复前的材料，只考察主回复。两边均不挂工具，也没有发送到微信。前两题旧编排缺少提问人，输入完全相同，复用一次输出。</p>
            <p>“命中”需包含预设词，并且不含排除词。忽略空白，统一冒号。即使意思正确，出现多余选项也可能不命中。样例用来检查具体问题，无法据此推算真实群聊的准确率。</p>
            <p>主回复设置沿用测试服务的回复参数。快速测试关闭模型思考并限制输出为 256 token。两种设置都使用同一个模型，温度均为 0。输入是网关报告的逐题 token 数，包括系统提示。时长只计该次调用。</p>
          </details>
        </div>
      </div>`;

    function totals() {
      const count = k => cases.filter(c=>hit(c,k)).length;
      const amount = k => cases.reduce((sum,c)=>sum+(record(c,k).prompt||0),0);
      const complete = cases.every(c=>["before","after"].every(k=>Number.isFinite(record(c,k).prompt)));
      const change = complete && amount("before") ? (amount("after")/amount("before")-1)*100 : null;
      query(".layout-totals").innerHTML = `<div><small>旧编排命中</small><b>${count("before")} <span>/ ${cases.length}</span></b></div>
        <div><small>本轮命中</small><b>${count("after")} <span>/ ${cases.length}</span></b></div>
        <div><small>输入总量变化</small><b>${change===null?"—":(change>0?"+":"")+change.toFixed(1)+"%"}</b></div>`;
      query(".layout-list").innerHTML = sections.map(([name, include])=>`<h3>${name}</h3>${cases.map((c,i)=>{
        if (!include(c)) return "";
        const mismatch = !hit(c,"after");
        return `<button data-case="${i}" aria-pressed="${i===index}" title="旧编排${label(c,"before")}，本轮${label(c,"after")}">
          <small>${String(i+1).padStart(2,"0")}</small>${esc(c.title)}
          ${mismatch?'<span class="layout-miss" aria-label="本轮未命中"></span>':""}</button>`;
      }).join("")}`).join("");
    }

    function evidence(c, side) {
      const r=record(c,side);
      const title=side==="before"?"旧编排":"本轮编排";
      const time=Number.isFinite(r.elapsed)?" · "+(r.elapsed/1000).toFixed(1)+" 秒":"";
      const flag=hit(c,side)?"match":"miss";
      const summary=`<header><h3>${title}</h3><span class="layout-${flag}-badge">${label(c,side)}预设词</span></header>
        <small>输入 ${num(r.prompt)} · 输出 ${num(r.completion)} token${time}</small>`;
      if (show==="answers") {
        return `<section class="layout-side ${side}">${summary}<div class="layout-answer">${esc(r.answer)}</div></section>`;
      }
      const [system,user]=result(c,side).messages;
      return `<section class="layout-side ${side}">${summary}
        <details><summary>系统提示 · ${num(Array.from(system.content).length)} 字</summary><pre>${esc(system.content)}</pre></details>
        <div class="layout-scroll"><span>用户消息</span><button data-end="head">开头</button><button data-end="tail">末尾</button></div>
        <pre class="layout-input" tabindex="0" aria-label="${title}用户消息">${esc(user.content)}</pre></section>`;
    }

    function present() {
      const c=cases[index];
      root.querySelectorAll("[data-case]").forEach(b=>b.setAttribute("aria-pressed",String(+b.dataset.case===index)));
      root.querySelectorAll("[data-mode]").forEach(b=>b.setAttribute("aria-pressed",String(show===b.dataset.mode)));
      query(".layout-select select").value = String(index);
      query('[data-step="-1"]').disabled=index===0;
      query('[data-step="1"]').disabled=index+1===cases.length;
      query("#layout-number").textContent = "样例 "+(index+1)+" / "+cases.length+"　·　连续 "+c.count+" 条";
      query("#layout-title").textContent=c.title;
      query(".layout-question").innerHTML=`<div><b>${esc(c.asker)}</b><span>${esc(c.question)}</span></div><p>${esc(c.note)}</p>`;
      const expected=c.expected.map(esc).join("、");
      const excluded=c.excluded.length?"　排除 "+c.excluded.map(esc).join("、"):"";
      query("#layout-results").innerHTML=`<div class="layout-pair">${evidence(c,"before")}${evidence(c,"after")}</div>
        <p class="layout-expected"><b>核对条件</b>包含 ${expected}${excluded}</p>`;
      const list=query(".layout-list"), active=query('[data-case][aria-pressed="true"]');
      if (active && list.offsetHeight) {
        const a=active.getBoundingClientRect(), l=list.getBoundingClientRect();
        if(a.top<l.top) list.scrollTop+=a.top-l.top;
        if(a.bottom>l.bottom) list.scrollTop+=a.bottom-l.bottom;
      }
    }

    function choose(n) {
      if (!cases[n]) return;
      index=n;
      history.replaceState(null,"","#lab/layout/"+encodeURIComponent(cases[index].key));
      present();
    }
    root.onclick=e=>{
      const b=e.target.closest("button");
      if (!b) return;
      if (b.dataset.case!=null) choose(+b.dataset.case);
      if (b.dataset.step) choose(index+Number(b.dataset.step));
      if (b.dataset.mode) {show=b.dataset.mode;present();}
      if (b.dataset.end) {
        const text=b.closest(".layout-side").querySelector(".layout-input");
        text.scrollTop=b.dataset.end==="head"?0:text.scrollHeight;
      }
    };
    query(".layout-select select").onchange=e=>choose(+e.target.value);
    if(fastAvailable) query("#layout-run").onchange=e=>{
      fast=e.target.value==="quick";
      totals();present();
    };
    totals();present();
  }
  window.ReplyLayout = {open};
})();
