// Compare actual assignments in the current, verified batch. No evidence leaves the page.
(() => {
  "use strict";
  window.topicFlow=({root,esc,num,icon,report,receipt,replace,paramsFor})=>{
    const fields=[["domain","原领域"],["category","原分类"],["kind","条目类型"]];
    const stages=[["initial",report.basis?.fill?"补充后试分":report.basis?"沿用主题":"自主试分"],...(report.guided?[["proposed","参照建议"]]:[]),["accepted","复核后保留"]];
    const params=new URLSearchParams(location.search);
    const available=fields.filter(([key])=>report.rows.some(r=>r.origin[key]));
    let axis=available.find(([key])=>key===params.get("flow"))?.[0] || available[0][0];
    let stage=stages.find(([key])=>key===params.get("stage"))?.[0] || "accepted";
    let anchor=Number(params.get("source"))||0;
    let groups,current,targets,selection,offset,word;
    const badge=item=>item.label||"未登记";
    const distinct=(axis)=>{
      const by=new Map();
      for (const r of report.rows) {
        const label=r.origin[axis];
        if (!by.has(label)) by.set(label,{label,rows:[],key:r.id});
        const group=by.get(label);
        group.rows.push(r);
        group.key=Math.min(group.key,r.id);
      }
      return [...by.values()].sort((a,b)=>b.rows.length-a.rows.length || a.key-b.key);
    };
    const membership=r=>stage==="accepted"?r.accepted:r[stage].topics;
    const option=(value,label,check)=>`<option value="${value}" ${check?"selected":""}>${esc(label)}</option>`;
    function boundaries(){
      groups=distinct(axis);
      current=groups.find(g=>g.rows.some(r=>r.id===anchor))||groups[0];
      anchor=current.key;
      const topics=stage==="initial"?report.neutral.topics:report.scheme.topics;
      targets=topics.map((t,i)=>({name:t.name,description:t.scope,color:i%10,rows:current.rows.filter(r=>membership(r).includes(t.name))}))
        .filter(t=>t.rows.length).sort((a,b)=>b.rows.length-a.rows.length);
      const unplaced=current.rows.filter(r=>!membership(r).length);
      const n=targets.length;
      if(unplaced.length) targets.push({name:stage==="accepted"?"暂未确定归属":"尚未归入",description:"没有足够依据或没有合适主题",color:"empty",rows:unplaced});
      return {n,placed:current.rows.length-unplaced.length,
        crossed:current.rows.filter(r=>membership(r).length>1).length,
        uncertain:current.rows.filter(r=>r.disputed.length).length};
    }
    function stream(){
      // One band per destination. Stacked weight counts memberships, so the sum can exceed unique records.
      const count=targets.length, total=targets.reduce((n,t)=>n+t.rows.length,0);
      let from=30;
      const paths=targets.map((t,i)=>{
        const top=from;
        const weight=40*t.rows.length/total;
        from+=weight;
        const to=(i+.5)*100/count;
        const half=Math.min(30/count, Math.max(.45,weight/2));
        return `<path class="sg-color-${t.color}" fill="var(--sg-accent)" fill-opacity=".46"
          d="M0 ${top} C45 ${top} 55 ${to-half} 100 ${to-half} L100 ${to+half} C55 ${to+half} 45 ${from} 0 ${from} Z"/>`;
      }).join("");
      return `<svg class="tf-stream" aria-hidden="true" viewBox="0 0 100 100" preserveAspectRatio="none">${paths}</svg>`;
    }
    function menu() {
      if(groups.length>9) return `<select id="tf-key" aria-label="所选来源">${groups.map(g=>option(g.key,badge(g)+" · "+num(g.rows.length),g===current)).join("")}</select>`;
      return groups.map(g=>`<button data-origin="${g.key}" aria-pressed="${g===current}">${esc(badge(g))} <span>${num(g.rows.length)}</span></button>`).join("");
    }
    function opinions(){
      const rows=new Map(report.rows.map(r=>[r.id,r]));
      const ids=new Set(current.rows.map(r=>r.id));
      const links=(report.links||[]).filter(l=>l.ids.some(id=>ids.has(id)));
      if(!links.length)return "";
      const measured=links.filter(l=>l.opinion).length;
      return `<details class="tf-opinions">
        <summary>名称或别名相同 · ${num(links.length)} 组线索 <small>已有 ${num(measured)} 组比对意见</small></summary>
        <p>名字重合可能代表同一对象的不同用法。下列意见只作参考，不会自动合并或修改知识。</p>
        ${links.map(l=>{
          const o=l.opinion;
          const label=l.exact?"同名条目":"共同名称或别名";
          return `<section>
            <header><b>${label} · ${esc(l.names.join("、"))}</b>${o?`<span>${esc(o.title)}</span>`:l.older?"<span>旧版意见待重查</span>":""}</header>
            <div>${l.ids.map(id=>{
              const r=rows.get(id);
              return `<a href="/wiki/${Number(id)}" target="_blank" rel="noopener">${esc(r.title)} <small>${esc(r.origin.domain||r.origin.category||r.origin.kind)}</small> ${icon("arrow")}</a>`;
            }).join("")}</div>
            ${o?`<p>${esc(o.detail)}${o.detail.length>=260?"…":""}</p>`:""}
            <footer>${o?`<a class="text-link" href="/govern?${paramsFor({run:o.run})}">完整比对记录 ${icon("next")}</a>`:""}
              ${l.ids.length<=8?`<a class="text-link" href="/govern?${paramsFor({compare:l.ids.join(",")})}">${o?"再次核对":"准备比对"} ${icon("next")}</a>`:""}</footer>
          </section>`;
        }).join("")}
      </details>`;
    }
    function render(){
      const {n,placed,crossed,uncertain}=boundaries();
      const step=stages.find(([k])=>k===stage)[1];
      const label=available.find(([k])=>k===axis)[1];
      replace({flow:axis,source:anchor,stage});
      root.innerHTML=`<div class="tf-head">
        <h3>从原有归属看变化</h3>
        <div><select id="tf-axis" aria-label="按原有归属查看">${available.map(([k,v])=>option(k,v,k===axis)).join("")}</select>
          <select id="tf-stage" aria-label="对照阶段">${stages.map(([k,v])=>option(k,v,k===stage)).join("")}</select>
        </div></div>
        <div class="tf-entries" aria-label="${label}">${menu()}</div>
        <div class="tf-stats" role="status"><b>${esc(badge(current))} · ${num(current.rows.length)} 条</b>
          <span>${num(placed)} 条归入 ${num(n)} 个主题</span>${crossed?`<button class="text-link" data-target="cross">${num(crossed)} 条跨主题</button>`:""}
          ${stage==="accepted"&&uncertain?`<button class="text-link sg-warn" data-target="issues">${num(uncertain)} 条有分歧</button>`:""}
        </div>
        ${opinions()}
        <div class="tf-diagram">
          <button class="tf-base" data-target="all">
            <span>${label}</span><strong>${esc(badge(current))}</strong>
            <b>${num(current.rows.length)} 条 ${icon("next")}</b>
          </button><div>${stream()}</div>
          <div class="tf-out">${targets.map((t,i)=>`<button data-target="${i}" class="sg-color-${t.color}" title="${esc(t.description)}">
            <span>${esc(t.name)}</span><b>${num(t.rows.length)} 条</b>${icon("next")}</button>`).join("")}</div>
        </div>
        <p class="tf-explain">${step} · 点任一组查看条目和依据。同一条可归入多个主题，按归属次数画线。${stage==="accepted"?"部分归属通过复核时，其他归属仍可能有分歧。":"这里只展示该阶段的建议。"}</p>
        <div class="tf-detail" hidden></div>`;
      const node=root.querySelector('[aria-pressed="true"]');
      if(node && node.parentElement.scrollWidth>node.parentElement.clientWidth) node.parentElement.scrollLeft=Math.max(0,node.offsetLeft-8);
    }
    function open(target){
      const group=target==="all"?current:target==="issues"?{name:"复核有分歧",rows:current.rows.filter(r=>r.disputed.length)}:
        target==="cross"?{name:"跨主题条目",rows:current.rows.filter(r=>membership(r).length>1)}:targets[Number(target)];
      if(!group)return;
      selection=group;word="";offset=0;
      root.querySelectorAll("[data-target]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.target===target)));
      const detail=root.querySelector(".tf-detail");
      detail.hidden=false;
      detail.innerHTML=`<div class="tf-head"><h3 tabindex="-1">${esc(badge(current))}${group.name?"　→　"+esc(group.name):""}</h3>
        <button class="text-link" type="button" data-back-flow>返回去向图</button></div>
        <div class="tf-search"><label class="sg-search">${icon("search")}<input type="search" aria-label="在所选条目中搜索" placeholder="查找条目或依据"></label>
        <small role="status"></small></div>
        <div class="sg-head"><b>条目 · 展开看依据</b><b>${report.basis?.fill?"补充后试分":report.basis?"沿用主题":"自主试分"}</b>${report.guided?"<b>参照建议</b>":""}<b>复核后保留</b><span></span></div>
        <div class="tf-records"></div><button class="text-link" type="button" data-more-flow>显示更多</button>`;
      list();
      detail.querySelector("h3").focus({preventScroll:true});
      detail.scrollIntoView({block:"start"});
    }
    function list(){
      const rows=selection.rows.filter(r=>[r.title,r.proposed.quote,r.review.quote,r.proposed.why,r.review.why,...r.accepted,...r.disputed]
        .some(s=>(s||"").toLocaleLowerCase().includes(word)));
      const end=Math.min(rows.length,offset+24), records=root.querySelector(".tf-records");
      if(!offset)records.replaceChildren();
      records.insertAdjacentHTML("beforeend",rows.slice(offset,end).map(receipt).join("")||'<p class="empty">没有匹配的条目。</p>');
      offset=end;
      root.querySelector(".tf-search small").textContent="显示 "+num(end)+" / "+num(rows.length)+" 条";
      root.querySelector("[data-more-flow]").hidden=end===rows.length;
    }
    root.onclick=e=>{
      const b=e.target.closest("button");
      if(!b)return;
      if(b.dataset.origin){anchor=Number(b.dataset.origin);render();}
      else if(b.dataset.target)open(b.dataset.target);
      else if(b.hasAttribute("data-more-flow"))list();
      else if(b.hasAttribute("data-back-flow")){
        const button=root.querySelector('[data-target][aria-pressed="true"]');
        button?.focus({preventScroll:true});
        root.scrollIntoView({block:"start"});
      }
    };
    root.onchange=e=>{
      if(e.target.id==="tf-axis"){axis=e.target.value;anchor=0;}
      else if(e.target.id==="tf-stage")stage=e.target.value;
      else if(e.target.id==="tf-key")anchor=Number(e.target.value);
      else return;
      render();
    };
    root.oninput=e=>{
      if(!e.target.matches(".tf-search input"))return;
      word=e.target.value.trim().toLocaleLowerCase();offset=0;list();
    };
    render();
  };
})();
