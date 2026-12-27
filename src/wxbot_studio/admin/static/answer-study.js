// 本地虚构群的同题回答。打开时只读取已保存的公开材料。
(() => {
  "use strict";
  const src = document.currentScript.dataset.study;
  let cache;
  const modes = {
    recent: "仅固定背景", current: "实验时检索", key: "人工精选",
    fifteen: "15 条", eighteen: "18 条", twenty: "20 条", gap: "18 条换掉一项",
    chat: "20 条加闲聊", mislead: "20 条加相似旧资料", spark: "20 条加跨界线索"
  };
  const basePairs = {
    size: ["增加数量", "fifteen", "twenty"],
    replace: ["同样 18 条，换一项", "eighteen", "gap"],
    retrieval: ["实际检索的作用", "recent", "current"],
    focus: ["少量精选与全量", "key", "twenty"],
    noise: ["普通闲聊的影响", "twenty", "chat"],
    conflict: ["相似旧资料的影响", "twenty", "mislead"],
    ideas: ["额外联想的作用", "chat", "spark"],
    repeat: ["同一份材料，回答两次", "eighteen", "eighteen"]
  };
  const verdict = ["可能误导", "还需补充", "可直接用"];
  const style = text => esc(text).replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  const options = (dict, current) => Object.entries(dict).map(([value,label]) =>
    `<option value="${esc(value)}" ${current===value?"selected":""}>${esc(Array.isArray(label)?label[0]:label)}</option>`).join("");
  function valid(data) {
    return data?.format===1 && data.model==="cn:deepseek-v4.1-flash" && data.cases?.length &&
      data.cases.every(c=>Object.keys(modes).every(m=>{
        const v=c.variants?.[m];
        return v?.samples?.length && v.samples.every(s=>s.answer&&s.votes?.length===2)
          && v.refs.every(k=>data.excerpts?.[k]?.text);
      }));
  }
  async function open(root, key, preset) {
    try {
      if (!cache) {
        const res=await fetch(src, {cache:"no-store", credentials:"same-origin"});
        if (!res.ok) throw new Error();
        const json=await res.json();
        if (!valid(json)) throw new Error();
        cache=json;
      }
      if (root.isConnected) render(root, cache, key, preset);
    } catch {
      if (!root.isConnected) return;
      root.innerHTML='<section class="panel"><p role="alert">这份虚构群对照未能打开。</p><div class="toolbar"><button class="btn">重新加载</button><a class="link" href="#lab">返回试查</a></div></section>';
      root.querySelector("button").onclick=()=>open(root,key,preset);
    }
  }

  function render(root, data, key, preset) {
    const {cases,excerpts}=data, el=sel=>root.querySelector(sel);
    const pairs = {...basePairs};
    const again = cases.filter(c=>c.followup?.extra?.length).length;
    if (cases.every(c=>c.followup)) pairs.followup=["补查前后","current","review"];
    const audited=Array.isArray(data.auditSources)&&cases.every(c=>Object.values(c.variants).every(v=>v.samples.every(s=>s.audit?.length===2)));
    let index=cases.findIndex(c=>c.id===key);
    if (index<0) index=0;
    let pair=Object.hasOwn(pairs,preset)?preset:"size", choice=pairs[pair].slice(1);
    const initialSamples = ()=>pair==="repeat"?[0,1]:[0,0];
    let samples=initialSamples(), blind=false, flip=false, grades=false, preference="";
    const choices = ["更喜欢 A","两边都好","更喜欢 B","都要改"];
    let metric=audited?"audit":"votes";
    function groupFor(c,key) {
      if (pair!=="followup") return c.variants[key];
      const {extra,responses}=c.followup, refs=c.variants.current.refs;
      return {refs:key==="review"?[...refs,...extra]:refs,samples:[responses[key]]};
    }
    const menu = cases.map((c,i)=>
      `<button data-q="${i}" aria-pressed="false"><small>${i+1}</small>${esc(c.title)}</button>`).join("");
    const count=cases.flatMap(c=>Object.values(c.variants)).reduce((a,v)=>a+v.samples.length,0);
    root.innerHTML=`
      <div class="layout-path">
        <a class="link" href="#lab">${icon("back")}返回试查</a>
        <span>虚构群聊 · DeepSeek 4.1 Flash · 仅查看已存结果</span>
      </div>
      <section class="layout-metrics panel">
        <div class="layout-info"><h2>换一组材料，回答会变好吗？</h2>
          <p>固定人设、提问和群聊，只更换检索材料。试试先隐藏方案，再比较两边的依据。</p>
        </div>
        <div class="layout-totals"><div><small>问题</small><b>${cases.length}</b></div>
          <div><small>取材方式</small><b>${Object.keys(modes).length}</b></div>
          <div><small>主实验回答</small><b>${num(count)}</b></div></div>
      </section>
      <div class="layout-grid">
        <section class="layout-menu panel" aria-label="选择问题">
          <div class="layout-list"><h3>切换问题</h3>${menu}</div>
          <label class="layout-select">问题<select>${cases.map((c,i)=>`<option value="${i}">${i+1}. ${esc(c.title)}</option>`).join("")}</select></label>
        </section>
        <div class="layout-body">
          <section class="layout-detail panel">
            <div class="layout-controls">
              <div><small class="study-kicker"></small><h2 class="study-title"></h2></div>
              <div class="toolbar"><button class="btn" data-move="-1" aria-label="上一题">${icon("back")}</button>
              <button class="btn" data-move="1" aria-label="下一题">${icon("arrow")}</button></div>
            </div>
            <div class="layout-question"></div>
            <div class="study-controls">
              <label>对照方式<select id="study-preset">${options(pairs,pair)}</select></label>
              <button class="btn study-blind" data-blind aria-pressed="false">盲看回答</button>
            </div>
            <div class="study-result" aria-live="polite"></div>
            <div class="study-common"></div>
          </section>
          <section class="panel study-summary"></section>
          <details class="panel layout-method">
            <summary>实验条件与局限</summary>
            <p>固定前情摘要、成员动态和原顺序群聊。20 条是同主题资料池。15、18、20 条保留相同重点资料，18 条换一项会少一条预先选定的材料。三种加料组各多 3 条。人工精选只作参考，“实验时检索”按照当时的规划和选材执行，后续代码改进不会改写原回答。</p>
            <p>事实题看依据和是否误导，创意题另看新意。评审用同款模型，隐藏材料、方案和用量，换序评两次。两次都评为可直接用才计入。两次意见并非两位独立评委。相同输入的回答也可能不同。</p>
            ${audited?`<p>“核心答全”另做两次换序核对，统一给评审 ${data.auditSources.length} 条虚构底稿和场景要求。缺证据时坦言没查到记作未答全，与编造事实分开。格式、文风和趣味不影响此项。</p>`:""}
            ${again?`<p>“补查前后”是独立实验。复核模型阅读最后 24 条原序群聊、问题、背景和已有节选，决定要查什么。有新材料的 ${again} 题各再回答一次，另做配对盲评，未计入主表。没有补到材料就不重问。</p>`:""}
            <p>20 章虚构长文共 ${num(data.textLength)} 字，部分段落重复用于测试定位。此处结果不能换算成实际群聊准确率。切换对照不会调用模型或保存偏好。</p>
          </details>
        </div>
      </div>`;

    function gradeBlock(s,c) {
      const check=["关键事实或限制冲突","未答全","核心答全"];
      const ratings=s.votes.map(v=>v.quality);
      const title=ratings[0]===ratings[1]?verdict[ratings[0]]:"评审有分歧";
      const literal=s.exact === true?" · 原句一致":s.contains_quote?" · 原句完整，附有说明":s.exact === false?" · 未包含原句":"";
      const details=s.audit?`<section class="study-votes"><b>底稿核对 · ${s.audit[0].quality===s.audit[1].quality?check[s.audit[0].quality]:"评审有分歧"}${literal}</b>
        ${s.audit.map((v,i)=>`<p><small>第 ${i+1} 次 · ${check[v.quality]}</small>${esc(v.note)}</p>`).join("")}
      </section>`:"";
      return `${details}<section class="study-votes"><b>可用性 · ${title}${s.audit?"":literal}</b>
        ${s.votes.map((v,i)=>`<p><small>第 ${i+1} 次 · ${verdict[v.quality]}${c.kind==="idea"?" · 新意 "+v.novelty+"/2":""}</small>${esc(v.note)}</p>`).join("")}
      </section>`;
    }

    function side(c,slot) {
      const pos=flip?1-slot:slot, mode=choice[pos], group=groupFor(c,mode), idx=samples[pos];
      const label=slot===0?"A":"B", s=group.samples[idx];
      const saved=group.samples.length>1&&pair!=="repeat";
      return `<article class="layout-side ${slot===1&&!blind?"after":""}">
        <header><h3>回答 ${label}</h3>
          ${blind?"":pair==="followup"?`<small>${mode==="review"?"补查后":"补查前"}</small>`:`<select aria-label="回答 ${label} 的取材方式" data-side="${pos}">${options(modes,mode)}</select>`}
        </header>
        ${blind?"":`<div class="study-meta"><small>${pair==="repeat"?`第 ${idx+1} 次 · `:""}资料 ${group.refs.length} 条 · 输入 ${num(s.input_tokens)} token</small>
          ${saved?`<button class="link" data-next="${pos}" aria-label="更换回答 ${label} 的样本">第 ${idx+1} 次 ⇄</button>`:""}</div>`}
        <div class="layout-answer">${style(s.answer)}</div>
        ${!blind&&grades?gradeBlock(s,c):""}
      </article>`;
    }

    function material(ids) {
      if (!ids.length) return '<p class="study-none">没有额外材料</p>';
      return `<ol class="study-material">${ids.map(id=>`<li>${esc(excerpts[id].text)}</li>`).join("")}</ol>`;
    }

    function vote() {
      return `<div class="study-compare" role="group" aria-label="选择更喜欢的回答">
        ${choices.map((label,n)=>`<button class="btn" data-pref="${n}">${label}</button>`).join("")}
        <small>选择后揭晓方案。偏好只在本次对照显示。</small>
      </div>`;
    }

    function comparison(c) {
      const [a,b]=(flip?choice.slice().reverse():choice).map(k=>groupFor(c,k).refs);
      const left=a.filter(k=>!b.includes(k)), right=b.filter(k=>!a.includes(k)), common=a.filter(k=>b.includes(k));
      const same=a.length===b.length&&a.every((k,i)=>k===b[i]);
      const match=same&&samples[0]===samples[1]&&choice[0]===choice[1];
      return `${preference?`<p class="study-choice">你的选择　<b>${esc(preference)}</b></p>`:""}
        ${same?`<p class="study-reference">${match?"两侧是同一份回答。可以切换取材方式或更换样本。":"两次输入材料相同。措辞或想法的差异来自模型生成的波动。"}</p>`:""}
        <div class="study-review"><button class="link" data-grade aria-expanded="${grades}">${icon("lab")}${grades?"收起模型评审":"查看评分和参考依据"}</button></div>
        ${grades?`<p class="study-reference"><b>本题要点</b> ${esc(c.reference)}<br>两次评审来自同款模型，可能把“本次没拿到”误判为“原文不存在”。请对照实际材料。${pair==="followup"?"这里只比较补查前后两份回答，评分与主实验分开。":""}</p>`:""}
        ${pair==="followup"?`<div class="study-search"><b>复核模型的补查</b><span>${c.followup.lookups.map(x=>esc(x.terms)).join("　·　")}　新增 ${c.followup.extra.length} 条</span></div>`:""}
        <details class="study-diff" ${pair==="replace"||pair==="followup"?"open":""}>
          <summary>材料差异 · 仅 A 有 ${left.length} 条， 仅 B 有 ${right.length} 条</summary>
          <div class="layout-pair"><section><h3>仅 A 有</h3>${material(left)}</section>
            <section><h3>仅 B 有</h3>${material(right)}</section></div>
        </details>
        ${common.length?`<details><summary>两边相同的检索材料 · ${common.length} 条</summary>${material(common)}</details>`:""}`;
    }

    function show() {
      const c=cases[index];
      root.querySelectorAll("[data-q]").forEach(b=>b.setAttribute("aria-pressed",String(+b.dataset.q===index)));
      el(".layout-select select").value=String(index);
      el('[data-move="-1"]').disabled=!index;
      el('[data-move="1"]').disabled=index===cases.length-1;
      el(".study-kicker").textContent=`第 ${index+1} / ${cases.length} 题 · ${c.kind==="idea"?"创意提案":"事实核对"} · 最近 ${num(c.count)} 条`;
      el(".study-title").textContent=c.title;
      el(".layout-question").innerHTML=`<p>${c.chat.map(t=>esc(t[0])+"　"+esc(t[1])).join("<br>")}</p><div><b>提问</b><span>${esc(c.question)}</span></div>`;
      const unchanged=pair==="followup"&&!c.followup.extra.length;
      if (unchanged) blind=flip=false;
      el("#study-preset").innerHTML=blind?"<option>方案已隐藏</option>":options(pair?pairs:{...pairs,custom:"自选对照"},pair||"custom");
      el("#study-preset").disabled=blind;
      el("[data-blind]").hidden=unchanged;
      el("[data-blind]").setAttribute("aria-pressed",String(blind));
      el("[data-blind]").textContent=blind?"揭晓方案":"盲看回答";
      el(".study-result").innerHTML=unchanged?`<p class="study-reference">${c.followup.lookups.length?"补查没有新增可用的原文。":"复核模型没有发起补查。"}没有生成第二份回答。</p>
        <article class="layout-side"><h3>首轮回答</h3><div class="layout-answer">${style(c.variants.current.samples[0].answer)}</div></article>
        <details><summary>首轮检索材料 · ${c.variants.current.refs.length} 条</summary>${material(c.variants.current.refs)}</details>`:
        `<div class="layout-pair">${side(c,0)}${side(c,1)}</div>${blind?vote():comparison(c)}`;
      el(".study-common").innerHTML=`<details><summary>固定的人设、摘要与 ${num(c.count)} 条群聊</summary>
        <p><b>人设</b> ${esc(data.persona)}</p><p><b>前情摘要</b> ${esc(data.summary)}</p>
        <p><b>群成员动态</b> ${esc(data.members)}</p>
        <pre tabindex="0" aria-label="本题固定的群聊时间线">${esc(c.history)}</pre></details>
        ${audited&&!blind?`<details><summary>核对底稿 · ${data.auditSources.length} 条虚构原文和讨论</summary>
        <p>整组问题共用。仅供核对，实际送进每份回答的检索材料可以在上方查看。</p>
        <ol class="study-material">${data.auditSources.map(([source,text])=>`<li><b>${esc(source)}</b>　${esc(text)}</li>`).join("")}</ol></details>`:""}`;
      el(".study-summary").hidden=blind;
      const id=flip?choice.slice().reverse():choice;
      history.replaceState(null,"","#lab/quality/"+c.id+"/"+(pair||id.join("+")));
    }
    function choose(n) {
      if (!cases[n]) return;
      index=n; samples=initialSamples(); grades=false;preference="";
      flip=blind&&Math.random()<.5;
      show();
    }
    function totals() {
      const achieved=metric==="audit"?"核心答全":"可直接用";
      el(".study-summary").innerHTML=`<div class="layout-controls"><h2>主实验表现</h2>
        ${audited?`<div class="layout-switch"><button data-rate="audit" aria-pressed="${metric==="audit"}">核心答全</button><button data-rate="votes" aria-pressed="${metric==="votes"}">可直接用</button></div>`:""}</div>
        <p>两次都评为“${achieved}”的回答数 / 实际回答数。${metric==="audit"?"用统一底稿核对事实和要求。":"根据简短要点看整体效果，包含格式和表达。"}每题只答一至两次，分数不代表线上准确率。</p>
        <div class="table-wrap"><table class="data-table"><thead><tr><th>取材方式</th><th>事实题</th><th>创意题</th><th>平均输入</th></tr></thead>
        <tbody>${Object.entries(modes).map(([key,label])=>{
          const group=idea=>cases.filter(c=>(c.kind==="idea")===idea).flatMap(c=>c.variants[key].samples);
          const rate=observations=>observations.filter(s=>s[metric].every(v=>v.quality===2)).length+" / "+observations.length;
          const all=[...group(true),...group(false)];
          return `<tr><td><button class="link" data-compare="${key}">${label}</button></td>
            <td>${rate(group(false))}</td><td>${rate(group(true))}</td>
            <td>${num(Math.round(all.reduce((a,s)=>a+s.input_tokens,0)/all.length))} tok</td></tr>`;
        }).join("")}</tbody></table></div>`;
    }
    function setPair(name) {
      if (!Object.hasOwn(pairs,name)) return;
      pair=name; choice=pairs[pair].slice(1); samples=initialSamples(); grades=false; flip=false;preference="";
      show();
    }
    root.onchange=e=>{
      const t=e.target;
      if (t.matches(".layout-select select")) choose(+t.value);
      if (t.id==="study-preset") setPair(t.value);
      if (t.dataset.side!=null && Object.hasOwn(modes,t.value)) {
        pair=""; const i=+t.dataset.side;
        choice[i]=t.value;
        samples[i]=choice[0]===choice[1]&&cases[index].variants[t.value].samples.length>1?1-samples[1-i]:0;
        preference="";
        show();
        el('[data-side="'+i+'"]').focus({preventScroll:true});
      }
    };
    root.onclick=e=>{
      const b=e.target.closest("button");
      if (!b) return;
      const d=b.dataset;
      if(d.q!=null) choose(+d.q);
      if(d.move) choose(index+Number(d.move));
      if(d.blind!=null) {blind=!blind; if(blind){flip=Math.random()<.5;grades=false;preference="";}show();}
      if(d.pref!=null&&blind) {
        preference=choices[+d.pref];blind=false;show();
        el("[data-grade]").focus({preventScroll:true});
      }
      if(d.grade!=null) {grades=!grades;show();el("[data-grade]").focus({preventScroll:true});}
      if(d.next!=null) {samples[+d.next]=1-samples[+d.next];preference="";show();el('[data-next="'+d.next+'"]').focus({preventScroll:true});}
      if(d.rate) {
        metric=d.rate; totals(); el('[data-rate="'+metric+'"]').focus({preventScroll:true});
      }
      if(d.compare) {
        pair="";choice=[d.compare,d.compare==="twenty"?"fifteen":"twenty"];
        samples=[0,0];grades=flip=false;preference="";show();el(".study-controls").scrollIntoView({block:"center"});
      }
    };
    const own=preset?.split("+");
    if (own?.length===2 && own.every(v=>Object.hasOwn(modes,v))) {
      pair="";choice=own;
      if (own[0]===own[1]&&cases[index].variants[own[0]].samples.length===2) samples=[0,1];
    }
    totals(); show();
  }
  window.AnswerStudy = {open};
})();
