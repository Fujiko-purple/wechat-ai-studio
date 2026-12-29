// Read-only catalogue. A shared topic never implies a stored relation.
(() => {
  "use strict";
  window.createLibrary = ({api,esc,num,icon,scopedUrl,safeTarget,fail,error,open,revision,scope}) => {
    const el = name => document.getElementById(name);
    const root = el("views"), sheet = el("lib-sheet"), field = el("lib-q");
    const relations=window.createKnowledgeRelations?.({esc,num,icon,onRevoked:fail});
    const picker = el("lib-topics"), list = el("lib-list"), top = el("lib-shortcuts");
    let seq=0, timer, page=1, topic="", intersection="", focus=null, previous=[], data=null;
    let bucket="included", picking=false;
    const picked=new Map();
    const names={included:"已纳入",excluded:"已排除",defer:"待核对",changed:"已变化",unseen:"未判断"};
    const normal=r=>r.local && ["work","chapter","meme","entity","record"].includes(r.kind_key);
    const handoff=(intent,ids=[],cls="")=>esc(scopedUrl("/govern",{intent,
      ...(ids.length?{ids:ids.join(",")}:{}),...(cls?{cid:cls.slice(6)}:{})}));
    const active = () => !el("lib-panel").hidden;
    const formal = t => t.kind==="class";
    const provenance = t => formal(t) ? "已发布分类" : "保存的视图";
    const topicOf = key => data.topics.find(t=>t.key===key);
    const distinct = topics => topics.filter(t=>!t.follows);
    const topicButton = t => `<button type="button" data-topic="${esc(t.key)}" class="lib-tag ${formal(t)?"official":""}" title="${esc(provenance(t)+" · "+t.name)}">${esc(t.name)}</button>`;
    const countText = (n,label) => num(n)+" "+label;

    function close() {
      relations?.reset();
      focus=null;
      previous=[];
      sheet.close();
      el("lib-body").replaceChildren();
      el("lib-footer").replaceChildren();
      el("lib-name").textContent="";
    }
    function hide(){
      ++seq;
      clearTimeout(timer);
      close();
      root.classList.remove("library-mode");
      for(const k of ["lib-top","lib-search","lib-panel","lib-create"])el(k).hidden=true;
      for(const k of ["lib-shortcuts","lib-topics","lib-list","lib-context"])el(k).replaceChildren();
      data=null; field.value=""; topic=intersection=""; page=1;
      bucket="included"; picking=false; picked.clear();
      selection();
    }
    function show(params){
      root.classList.add("library-mode");
      for(const k of ["lib-top","lib-search","lib-panel","lib-create"])el(k).hidden=false;
      el("lib-create").href=scopedUrl("/views",{new:1});
      el("v-space").hidden=true;
      el("v-map").hidden=false;
      el("v-map").href=scopedUrl("/views/map");
      el("v-map").innerHTML=icon("lineage")+" 知识地图";
      el("v-current").textContent="切换视图";
      el("v-key").value="";
      document.title="知识库"+AdminUI.titleSuffix;
      list.innerHTML='<div class="lib-note">正在读取本群知识…</div>';
      const id=Number(params.get("item"));
      if(Number.isSafeInteger(id)&&id>0)focus=id;
      if(/^class:[1-9]\d*$/.test(params.get("topic")||""))topic=params.get("topic");
      load();
    }

    function classifyControls(selected) {
      const c=data.context;
      if(!c)return "";
      const rules=[["纳入",c.include_when],["排除",c.exclude_when]].filter(([,v])=>v);
      const limits=rules.length?`<details class="lib-bounds"><summary>归类边界</summary>
        ${rules.map(([title,text])=>`<p><b>${title}</b>　${esc(text)}</p>`).join("")}</details>`:"";
      const links=c.connections.map(link=>{
        const side=k=>k===topic?`<b>${esc(selected.name)}</b>`:k?topicButton(topicOf(k)):"对方版本待复核";
        return `<div class="lib-connection"><span>${side(link.source)} → ${esc(link.predicate)} → ${side(link.target)}</span>
          <span>${esc(link.reason)}</span></div>`;
      }).join("");
      const counts=c.counts;
      return `<div class="lib-decisions">
        ${counts&&!intersection?`<div class="lib-buckets" role="group" aria-label="归类判断">
          ${Object.entries(names).map(([k,label])=>`<button data-bucket="${k}" aria-pressed="${bucket===k}">${label} ${num(counts[k]||0)}</button>`).join("")}
          ${!picking?`<a class="text-link" href="${handoff("organize",[],topic)}">${icon("bot")} 补充归类</a>`:""}</div>`:""}
        ${limits}${links?`<div class="lib-connections"><span>分类联系</span><div>${links}</div></div>`:""}
      </div>`;
    }

    function selection() {
      const host=el("lib-selection");
      host.hidden=!picking;
      if(!picking){host.replaceChildren();return;}
      const ids=[...picked.keys()], target=topicOf(topic)?.semantic?topic:"";
      const chips=Array.from(picked,([id,title])=>`<button class="lib-tag" data-unpick="${id}" aria-label="移除${esc(title)}">${esc(title)} ×</button>`).join("");
      host.innerHTML=`<div class="lib-choice">
        <span role="status">${ids.length?`已选 ${num(ids.length)} / 8`:"勾选本群知识，最多 8 条。留空由管家从本群挑选。"}</span>
        <div class="lib-tags">${chips}</div></div>
        <div class="lib-actions">
        <a class="btn btn-primary" href="${handoff("organize",ids,target)}">${icon("layers")}${target?"补充归类":"语义归类"}</a>
        <a class="btn" href="${handoff("relate",ids)}">${icon("lineage")} 发现关系</a>
        <button class="text-link" data-pick>取消</button></div>`;
      for(const box of list.querySelectorAll("[data-select]")){
        box.checked=picked.has(Number(box.dataset.select));
        box.disabled=!box.checked&&picked.size>=8;
        box.closest("tr").classList.toggle("lib-picked",box.checked);
      }
    }

    function renderTopics(){
      const choices=distinct(data.topics);
      const selected=topicOf(topic);
      const shortcut=choices.slice(0,4);
      if(selected&&!shortcut.includes(selected))shortcut.splice(3,1,selected);
      const option = (key,name,count,type) => `<button type="button" data-topic="${esc(key)}" aria-pressed="${topic===key}" title="${esc(name)}">
        ${icon(!key?"stack":type==="class"?"layers":"folder")}<span>${esc(name)}<small>${!key?"去重计数":type==="class"?(topicOf(key).semantic?"语义分类":"正式分类"):"保存的视图"}</small></span><b>${num(count)}</b></button>`;
      top.innerHTML=option("","全部知识",data.all_count,"")+shortcut.map(t=>option(t.key,t.name,t.count,t.kind)).join("");
      picker.parentElement.hidden=!choices.length;
      picker.replaceChildren(new Option("全部知识",""));
      for(const kind of ["class","view"]){
        const rows=choices.filter(t=>t.kind===kind);
        if(!rows.length)continue;
        const group=document.createElement("optgroup");
        group.label=provenance(rows[0]);
        for(const t of rows)group.append(new Option(t.name+" · "+num(t.count),t.key));
        picker.append(group);
      }
      picker.value=topic;
      const overlaps=(data.overlaps || []).filter(x=>topicOf(x.key));
      const layout=selected && (formal(selected)?data.topics.find(t=>t.follows===topic):selected);
      const compare=intersection && formal(selected) && formal(topicOf(intersection)) ?
        `<a class="text-link" data-compare-classes href="${esc(scopedUrl("/govern",{intent:"classes",
          left:topic.slice(6),right:intersection.slice(6)}))}">${icon("bot")} 让管家核对这两个分类</a>` : "";
      const summary=selected?
        `<strong>${esc(selected.name)}</strong> · ${provenance(selected)}${selected.description?" · "+esc(selected.description):""}
        ${layout?`<button type="button" class="text-link" data-view-key="${esc(layout.key.slice(5))}">查看原布局与规则</button>`:""}`:
        choices.length?"一条知识可同时属于多个分类。视图只改变浏览范围和排版。":"这里会显示已发布的分类和你保存的分组视图。";
      el("lib-context").innerHTML=`<div class="lib-explain"><span>${summary}</span>
        <div class="lib-actions">
          <a class="text-link" href="${esc(scopedUrl("/views",{ideas:1}))}">${icon("spark")} 管家试分</a>
          ${picking?"":`<button class="text-link" data-pick>${icon("bot")} 交给管家</button>`}</div></div>
        ${classifyControls(selected)}
        ${intersection?`<div class="lib-overlap">同时属于 <button class="lib-tag" data-remove-intersection>${esc(topicOf(intersection).name)}　×</button> 共 ${num(data.total)} 条 ${compare}</div>`:
          bucket==="included"&&overlaps.length?`<div class="lib-overlap">查看共同条目 ${overlaps.map(x=>`<button class="lib-tag" data-intersection="${esc(x.key)}">${esc(topicOf(x.key).name)} · ${num(x.count)} 条</button>`).join("")}</div>`:""}
        ${data.classification_truncated?'<p class="lib-note">分类过多，仅展示已核对的部分。</p>':""}
        ${data.relations_truncated?'<p class="lib-note">关联数量达到展示上限，以下为部分结果。</p>':""}`;
    }

    function tags(row,limit=Infinity) {
      const matches=distinct(row.topics.map(topicOf).filter(Boolean));
      if(!matches.length)return '<span class="lib-muted">暂未分组</span>';
      return matches.slice(0,limit).map(topicButton).join("")+(matches.length>limit?
        `<button class="text-link" data-oid="${row.id}" aria-label="查看其余分组">+${matches.length-limit}</button>`:"");
    }
    function rows(){
      const headings=["名称","所在分组","摘要","直接关联","本群原话","更新时间"];
      const body=data.items.map(r=>`<tr>
        <th scope="row">${picking&&normal(r)?`<input type="checkbox" aria-label="选择${esc(r.title)}" data-select="${r.id}">`:""}
          <button data-oid="${r.id}">${esc(r.title||"未命名")}</button><small>${esc(r.kind)} · ${esc(r.scope)}</small></th>
        <td><div class="lib-tags">${tags(r,2)}</div></td><td><span class="lib-summary">${esc(r.summary||"暂无摘要")}</span></td>
        <td>${r.relation_count?`<button class="text-link" data-oid="${r.id}" data-to="library-links">${countText(r.relation_count,"条关联")}</button>`:'<span class="lib-muted">—</span>'}</td>
        <td>${r.source_count?`<button class="text-link" data-oid="${r.id}" data-to="library-sources">${countText(r.source_count,"条原话")}</button>`:'<span class="lib-muted">未关联</span>'}</td>
        <td title="${esc(r.updated)}">${esc(r.updated.slice(0,16))}</td></tr>`).join("");
      list.innerHTML=body?`<table><thead><tr>${headings.map(h=>`<th>${h}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table>
        <div class="lib-pages"><span>共 ${num(data.total)} 条</span>${data.pages>1?
          `<button class="btn" data-turn="-1" ${page<=1?"disabled":""}>上一页</button>${page} / ${data.pages}
           <button class="btn" data-turn="1" ${page>=data.pages?"disabled":""}>下一页</button>`:""}</div>`:
        `<div class="lib-note">${topic||field.value?'没有匹配内容。 <button class="text-link" data-clear>清空筛选</button>':'本群还没有可浏览的知识。'} <a class="text-link" href="${esc(scopedUrl("/govern"))}">让管家整理</a></div>`;
      selection();
    }

    function decisions(row) {
      if(!row.judgments?.length)return "";
      const verdict={include:"已纳入",exclude:"已排除",defer:"待核对"};
      return `<h3>归类依据</h3>`+row.judgments.map(d=>`<details class="lib-decision" ${d.key===topic||row.judgments.length===1?"open":""}>
        <summary>${esc(d.name)} <small>${d.stale?"已变化 · 待复核":verdict[d.verdict]}</small></summary>
        ${d.stale?`<p>原判断针对 v${num(d.version)}，当前资料需重新核对。</p>`:
          `<p>${esc(d.reason)}</p><blockquote>${esc(d.quote)}</blockquote>`}
        <a class="text-link" href="${handoff("organize",[row.id],d.key)}">让管家重新核对</a></details>`).join("");
    }
    function detail(row, anchor) {
      const name=esc(row.title);
      const node=(r,reverse=false)=>{
        const out=(r.direction==="out")!==reverse;
        const link=`<button type="button" class="text-link" data-neighbor="${r.id}">${esc(r.title)}</button>`;
        return `<div class="lib-edge">${out?name:link}<span> → ${esc((reverse?r.reverse_labels:r.labels).join("、"))} → </span>${out?link:name}</div>`;
      };
      el("lib-name").textContent=row.title;
      el("lib-body").innerHTML=`
        ${previous.length?'<button class="text-link" data-previous>← 返回上一条</button>':""}
        <p class="lib-muted">${esc(row.kind)} · ${esc(row.scope)} · ${esc(row.updated)}</p>
        <h3>当前摘要</h3><p>${esc(row.summary||"暂无摘要")}</p>
        <h3>所在分组</h3><div class="lib-tags">${tags(row)}</div>
        ${decisions(row)}
        <h3 id="library-links">直接关联 · ${num(row.relation_count)}
          ${relations && row.local && !["member","episode"].includes(row.kind_key)?
            '<button type="button" class="text-link" id="lib-relations">管理关系</button>':""}</h3>
        ${row.relations.map(r=>node(r)+(r.reverse_labels.length?node(r,true):"")).join("")||'<p class="lib-muted">尚未找到直接关联。同组的知识不会自动连线。</p>'}
        ${row.relations_truncated?'<small>仅展示部分关联。</small>':""}
        ${normal(row)?`<a class="text-link lib-explore" href="${handoff("relate",[row.id])}">${icon("bot")} 让管家发现遗漏的联系</a>`:""}
        <h3 id="library-sources">本群原话 · ${num(row.source_count)}</h3>
        ${row.sources.map(s=>`<blockquote><small>${esc(s.by)}　${esc(s.date)} · ${esc(s.state)}</small><p>${esc(s.text)}</p></blockquote>`).join("")||'<p class="lib-muted">暂未关联本群原话。</p>'}
        ${row.sources_truncated?'<small>这里仅列出近期原话。</small>':""}`;
      el("lib-footer").innerHTML=`<a class="text-link" href="${safeTarget(row)}">完整条目</a>
        <a class="text-link" href="/lineage/${row.id}">全库来源与修订</a>
        <a class="btn btn-primary" href="${esc(scopedUrl("/govern",{object:row.id}))}">${icon("bot")}交给管家</a>`;
      if(!sheet.open)sheet.showModal();
      if(el("lib-relations"))el("lib-relations").onclick=()=>relations.open({...scope(),id:row.id});
      el("lib-body").scrollTop=0;
      if(anchor)el(anchor)?.scrollIntoView({block:"nearest"});
    }
    async function load(anchor=""){
      clearTimeout(timer);
      const ticket=++seq;
      list.setAttribute("aria-busy","true");
      const params={query:field.value.trim(),page,topic,focus,intersection,bucket};
      error();
      try{
        const result=await api("library",params);
        if(ticket!==seq||!active())return;
        data=result;
        page=data.page;
        revision(data.revision);
        renderTopics();
        rows();
        if(focus&&data.detail)detail(data.detail,anchor);
      }catch(err){
        if(ticket!==seq)return;
        if([401,403].includes(err.status))return fail(err);
        close();
        if(err.status===404 && (topic||params.focus)){
          topic=intersection="";bucket="included";page=1;
          await load();
          if(ticket+1===seq)error("当前分组或条目已不可用，已返回全部知识。");
          return;
        }
        list.innerHTML='<div class="lib-note">未能读取当前知识。<button class="text-link" data-retry>重试</button></div>';
        error("知识读取失败，请检查群范围或重新加载。");
      }finally{if(ticket===seq)list.removeAttribute("aria-busy");}
    }
    function filter(key){
      close(); topic=key;intersection="";bucket="included";page=1;load();
    }
    list.addEventListener("change",e=>{
      const box=e.target.closest("[data-select]");
      if(!box||!picking||!data)return;
      const row=data.items.find(r=>r.id===Number(box.dataset.select));
      if(!row||!normal(row))return;
      if(box.checked&&picked.size<8)picked.set(row.id,row.title);
      else picked.delete(row.id);
      selection();
    });
    field.oninput=e=>{
      if(e.isComposing)return;
      ++seq;
      clearTimeout(timer);
      page=1;timer=setTimeout(load,280);
    };
    picker.onchange=()=>filter(picker.value);
    el("lib-search").onsubmit=e=>{e.preventDefault();page=1;load();};
    el("lib-close").onclick=close;
    sheet.oncancel=()=>close();
    root.addEventListener("click",e=>{
      if(!active())return;
      const b=e.target.closest("button");
      if(e.target===sheet){
        if(e.clientX<sheet.getBoundingClientRect().left)close();
        return;
      }
      if(!b||b.disabled)return;
      if(b.hasAttribute("data-pick")&&data){
        picking=!picking;
        picked.clear();
        renderTopics();rows();
        (picking?list.querySelector("[data-select]")||el("lib-selection").querySelector("a"):el("lib-context").querySelector("[data-pick]"))?.focus({preventScroll:true});
      }
      if(b.dataset.unpick){picked.delete(Number(b.dataset.unpick));selection();}
      if(b.dataset.bucket){bucket=b.dataset.bucket;intersection="";page=1;load();}
      if(b.hasAttribute("data-topic"))filter(b.dataset.topic);
      if(b.hasAttribute("data-intersection")||b.hasAttribute("data-remove-intersection")){
        intersection=b.dataset.intersection || "";page=1;load();
      }
      if(b.hasAttribute("data-clear")){field.value="";filter("");}
      if(b.hasAttribute("data-retry"))load();
      if(b.dataset.viewKey)open(b.dataset.viewKey);
      if(b.dataset.turn){page+=Number(b.dataset.turn);load();root.scrollIntoView({block:"start"});}
      if(b.dataset.oid){focus=Number(b.dataset.oid);load(b.dataset.to);}
      if(b.dataset.neighbor){previous.push(focus);focus=Number(b.dataset.neighbor);load("library-links");}
      if(b.hasAttribute("data-previous")){focus=previous.pop();load("library-links");}
    });
    document.addEventListener("keydown",e=>{
      if(e.key==="/"&&active()&&!e.isComposing&&!root.classList.contains("classification-mode")&&
         !document.querySelector("dialog[open]")&&!e.target.closest("input,select,textarea")){
        e.preventDefault();field.focus();
      }
    });
    return {show,hide,active,refresh:load};
  };
})();
