// A scoped reader and proposal editor. Only the last, explicit button sends a review request.
(() => {
  "use strict";
  window.createKnowledgeRelations=({esc,num,onSubmitted,onRevoked})=>{
    const sheet=document.getElementById("kr-sheet"), $=s=>sheet.querySelector(s);
    const body=$("#kr-body"), actions=$("#kr-actions"), warning=$("#kr-problem");
    const kinds={entity:"词条",meme:"群梗",work:"作品",chapter:"章节",record:"记录",member:"成员",episode:"事件"};
    const links={related_to:"相关",appears_in:"出现于",origin_of:"是…的来源",belongs_to:"属于",mentions:"提及",author:"作者是"};
    const labels={canonical_name:"名称",summary:"摘要",detail:"详情",title:"标题",meaning:"含义",term:"词语",
      usage_context:"使用情境",origin_summary:"起源",overview:"简介",worldview_summary:"世界观",content:"正文",chapter_summary:"章节摘要"};
    const modes={add:"新增关系",edit:"修订关系",remove:"撤下关系"};
    let scope, phase, current, history, search, edit, review, generation=0, busy=false;
    const button=(action,text,extra="",style="text-link")=>
      `<button type="button" class="${style}" data-kr="${action}" ${extra}>${esc(text)}</button>`;
    const options=(map,value)=>Object.entries(map).map(([key,text])=>
      `<option value="${esc(key)}" ${value===key?"selected":""}>${esc(text)}</option>`).join("");
    const meta=item=>`${esc(kinds[item.kind])}${item.context?" · "+esc(item.context):""} · #${item.id} · v${item.version}`;
    function pageBar(data,action) {
      if (data.pages<2) return "";
      return `<nav class="kr-pages">${button(action,"上一页",data.page>1?`data-page="${data.page-1}"`:"disabled")}
        <span>${num(data.page)} / ${num(data.pages)}</span>
        ${button(action,"下一页",data.page<data.pages?`data-page="${data.page+1}"`:"disabled")}</nav>`;
    }
    function setPhase(next,title,html,footer="") {
      phase=next;
      $("#kr-title").textContent=title;
      $('[data-kr="back"]').hidden=next==="done" || next==="read"&&!history.length;
      warning.hidden=true;
      body.innerHTML=html;
      actions.innerHTML=footer;
      actions.hidden=!footer;
      body.scrollTop=0;
      body.focus({preventScroll:true});
    }
    function reset() {
      generation++;
      busy=false;
      scope=current=edit=review=search=null;
      history=[];
      body.replaceChildren();
      actions.replaceChildren();
      warning.textContent="";
      sheet.removeAttribute("aria-busy");
      sheet.close();
    }
    async function run(fn) {
      if (busy) return;
      const revision=generation;
      busy=true;
      sheet.setAttribute("aria-busy","true");
      warning.hidden=true;
      const api=async (action,params)=>{
        const result=await AdminUI.api("/api/relations/"+action,{method:"POST",json:{...params,...scope}});
        if (revision!==generation) throw new Error();
        return result;
      };
      try {
        await fn(api);
      } catch (err) {
        if (revision!==generation) return;
        if (err.status===403 || err.status===401) {
          reset();
          onRevoked?.(err);
          return;
        }
        warning.hidden=false;
        warning.textContent=err.payload?.error || "暂时无法读取，请稍后重试。";
      } finally {
        if (revision===generation) {
          busy=false;
          sheet.removeAttribute("aria-busy");
        }
      }
    }
    function open({account,room,id}) {
      reset();
      scope={account,room};
      sheet.showModal();
      setPhase("read","管理关系","正在核对条目…");
      run(async api=>{
        current=await api("read",{id});
        reader();
      });
    }
    function trail(src,dst,edge) {
      return `<div class="kr-path"><b>${esc(src.name)}</b><span>— ${esc(edge.predicate||links[edge.relation])} →</span><b>${esc(dst.name)}</b></div>`;
    }
    function messageLine(m) {
      return `<small>${esc(m.sender)} · ${esc(m.date)}</small><p>${esc(m.excerpt)}${m.truncated?"…":""}</p>`;
    }
    function sources(detail,side="") {
      const {sources:s}=detail;
      const label=side?`<small>「${esc(detail.item.name)}」关联原话 · ${num(s.total)} 条</small>`:"";
      if (!s.total) return label || "<small>没有可用的本群原话</small>";
      return label+s.items.map(m=>side?
        `<label class="kr-message"><input type="checkbox" data-source="${esc(m.ref)}"
          ${m.ref?"":"disabled"} ${edit.messages.has(m.ref)?"checked":""}>
          <span>${messageLine(m)}${m.ref?"":"<small>只读，不能作为依据</small>"}</span></label>`:
        `<blockquote>${messageLine(m)}</blockquote>`).join("")+pageBar(s,"sources"+side);
    }
    function row(edge,i) {
      const other=edge.source.id===current.item.id?edge.target:edge.source;
      const approval=edge.approval;
      const provenance=edge.structure==="chapter"?"章节归属 · 只读":edge.structure==="author"?"作品作者 · 只读":
        (edge.editable?"已登记":"只读")+(edge.predicate?" · "+links[edge.relation]:"");
      return `<article class="kr-row"><small>${esc(provenance)}　${meta(other)}</small>
        ${trail(edge.source,edge.target,edge)}
        ${edge.note?`<p>${esc(edge.note)}</p>`:""}
        ${approval?`<details><summary>审核依据 · #${approval.id}</summary><p>${esc(approval.reason)}</p>
          ${approval.quotes.map(text=>`<blockquote>${esc(text)}</blockquote>`).join("")}
          ${approval.messages.map(m=>`<blockquote>${messageLine(m)}</blockquote>`).join("")}</details>`:""}
        <div class="kr-tools">${button("peer","查看"+kinds[other.kind],`data-index="${i}" title="${esc(other.name)}"`)}
          ${edge.editable?button("edit","修订",`data-index="${i}"`)+button("remove","撤下",`data-index="${i}"`):""}</div></article>`;
    }
    function reader() {
      edit=review=null;
      const {item,items}=current;
      setPhase("read","管理关系",`
        <section class="kr-head"><h3>${esc(item.name)}</h3><small>${meta(item)}</small>
          ${item.summary?`<p>${esc(item.summary)}</p>`:""}
          ${current.sources.total?`<details><summary>本群原话 · ${num(current.sources.total)}</summary>
            <div id="kr-sources">${sources(current)}</div></details>`:""}</section>
        <div class="kr-section"><b>相关知识 · ${num(current.total)}</b>
          ${item.editable?button("add","＋ 新增关系"):"<small>当前条目只读</small>"}</div>
        ${items.map(row).join("") || "<p class='kr-empty'>暂无已登记的关系</p>"}${pageBar(current,"page")}`);
    }
    async function find(api,page=1) {
      const result=await api("search",{id:current.item.id,page,query:search.query,kind:search.kind});
      search.page=result.page;
      search.items=result.items;
      setPhase("find","选择关联知识",`<p>为「${esc(current.item.name)}」选择本群知识</p>
        <form id="kr-search"><input type="search" maxlength="100" aria-label="搜索本群知识" placeholder="名称、别名、作品、编号"
          value="${esc(search.query)}"><select aria-label="类型">${options({"":"全部类型",entity:"词条",meme:"群梗",work:"作品",chapter:"章节",record:"记录"},search.kind)}</select>
          <button type="submit" class="btn">查找</button></form>
        <div class="kr-section"><small>本群 · ${num(result.total)} 条</small>${pageBar(result,"find")}</div>
        ${result.items.map((item,i)=>`<button class="kr-match" data-kr="select" data-index="${i}" type="button">
          <b>${esc(item.name)}</b><small>${meta(item)}</small><p>${esc(item.summary)}</p></button>`).join("")||
          "<p class='kr-empty'>没有匹配的知识，请换个名称或编号。</p>"}`);
      if (page===1) $("#kr-search input").focus({preventScroll:true});
    }
    function seedQuote(detail) {
      const fields=detail.item.fields, value=fields[1] || fields[0];
      return {object_id:detail.item.id,field:value?.field,quote:value?.text || ""};
    }
    async function begin(api,mode,peer,edge={}) {
      const other=await api("read",{id:peer.id});
      if (!other.item.editable || other.item.version!==peer.version) {
        warning.textContent="所选条目已变更，请重新打开并核对。";
        warning.hidden=false;
        return;
      }
      const [src,dst]=edge.source?.id===peer.id?[other,current]:[current,other];
      edit={mode,src,dst,edge,quotes:[seedQuote(src),seedQuote(dst)],messages:new Map(),basis:"quotes",
        relation:edge.relation||"related_to",predicate:edge.predicate||"",note:edge.note||"",rationale:""};
      editor();
    }
    function endpoint(detail,i) {
      const {item}=detail, q=edit.quotes[i];
      return `<div class="kr-endpoint"><small>${i?"指向":"从"} · ${meta(item)}</small><b>${esc(item.name)}</b>
        <p data-basis="messages" ${edit.basis==="messages"?"":"hidden"}>${esc(item.summary)}</p>
        <div data-basis="quotes" ${edit.basis==="quotes"?"":"hidden"}>
          <select data-quote="${i}" aria-label="${i?"目标":"起点"}引用字段">
            ${item.fields.map(f=>`<option value="${esc(f.field)}" ${f.field===q.field?"selected":""}>${esc(labels[f.field])}原文</option>`).join("")}</select>
          <textarea aria-label="${i?"目标":"起点"}引文" id="kr-quote-${i}" rows="2" maxlength="160">${esc(q.quote)}</textarea>
        </div></div>`;
    }
    function editor() {
      const {mode,src,dst,edge}=edit;
      const remove=mode==="remove";
      setPhase("edit",modes[mode],`
        ${remove?`<p>仅申请撤下以下关系，保留两端知识。</p>${trail(src.item,dst.item,edge)}`:""}
        <div class="kr-section"><b>依据</b>
          <select id="kr-basis" aria-label="依据来源">${options({quotes:"两端知识引文",messages:"本群原话"},edit.basis)}</select>
          ${mode==="add"?button("swap","交换方向"):""}</div>
        <div class="kr-grid">${endpoint(src,0)}${endpoint(dst,1)}</div>
        <small data-basis="quotes" ${edit.basis==="quotes"?"":"hidden"}>核对两端原文，可分别截取 160 字以内的原句。</small>
        <div data-basis="messages" ${edit.basis==="messages"?"":"hidden"}>
          <small>从两端已关联的本群原话中勾选，最多 8 条。</small>
          <div id="kr-src">${sources(src,"src")}</div><div id="kr-dst">${sources(dst,"dst")}</div>
        </div>
        ${remove?"":`<div class="kr-grid kr-fields">
          <label>关系类型<select id="kr-relation">${options(Object.fromEntries(Object.entries(links).filter(([key])=>key!=="author")),edit.relation)}</select></label>
          <label>具体关系（选填）<input id="kr-predicate" maxlength="24" placeholder="例如 守护、改编自" value="${esc(edit.predicate)}"></label></div>
          <label class="kr-field">关系说明（选填）<input id="kr-note" maxlength="400" value="${esc(edit.note)}"></label>`}
        <label class="kr-field">变更理由<textarea id="kr-reason" maxlength="1000" rows="2" placeholder="哪些依据支持这次变更？">${esc(edit.rationale)}</textarea></label>`,
        button("back","返回")+button("preview","预览变更","","btn btn-primary"));
    }
    function collect() {
      edit.rationale=$("#kr-reason").value.trim();
      for (const name of ["relation","predicate","note"]) if ($("#kr-"+name)) edit[name]=$("#kr-"+name).value.trim();
      edit.quotes.forEach((q,i)=>{
        const raw=(i?edit.dst:edit.src).item.fields.find(item=>item.field===q.field)?.text || "";
        q.quote=$("#kr-quote-"+i).value.trim();
        // HTML textareas expose CRLF as LF. Map a selected substring back to its exact source bytes.
        if (raw.includes("\r") && !raw.includes(q.quote)) {
          const start=raw.replace(/\r\n?/g,"\n").indexOf(q.quote);
          if (start>=0) q.quote=raw.match(/\r\n|[\s\S]/g).slice(start,start+q.quote.length).join("");
        }
      });
    }
    function impactHTML({impact,source,target}) {
      if (!impact) return "";
      const {relation_count,classification_count,decision_count,relations,classifications}=impact;
      if (!relation_count&&!classification_count) return '<p>批准后，两端知识版本各更新一次。</p>';
      const names=new Map([[source.id,source.name],[target.id,target.name]]);
      const name=id=>esc(names.get(id)||"知识 #"+id);
      const verdict={include:"纳入",exclude:"排除",defer:"待核对"};
      const details=(total,rows,summary,line)=>total?`<details ${total<=3?"open":""}><summary>${summary}</summary>
        ${rows.map(item=>`<p>${line(item)}</p>`).join("")}
        ${total>rows.length?`<small>显示前 ${num(rows.length)} 项</small>`:""}</details>`:"";
      const pending=details(relation_count,relations,`另有 ${num(relation_count)} 份关系提案将过期`,
        item=>`#${num(item.proposal_id)} · ${esc(modes[item.mode])} · 共用 ${item.object_ids.map(name).join("、")}`);
      const affected=details(classification_count,classifications,
        `${num(classification_count)} 个正式分类中的 ${num(decision_count)} 条判断需复核`,
        item=>`<b>${esc(item.name)}</b> · ${item.objects.map(o=>name(o.id)+"（"+esc(verdict[o.verdict])+"）").join("、")}`);
      return `<section class="kr-info" id="kr-impact" aria-label="批准后的影响">
        <h3>批准后的影响</h3><p>两端知识版本都会更新。${relation_count?"请先决定审核顺序，过期申请须重新核对。":""}</p>
        ${pending}${affected}</section>`;
    }
    async function preview(api) {
      collect();
      if (!edit.rationale) {$("#kr-reason").focus();warning.textContent="请填写变更理由。";warning.hidden=false;return;}
      const {mode,src,dst,edge}=edit;
      const change={mode,src_object_id:src.item.id,dst_object_id:dst.item.id,src_version:src.item.version,
        dst_version:dst.item.version,rationale:edit.rationale};
      if (mode!=="add") change.link_id=edge.id;
      if (mode!=="remove") Object.assign(change,{relation:edit.relation,predicate:edit.predicate,note:edit.note});
      if (edit.basis==="quotes") change.quotes=edit.quotes;
      else change.message_refs=Array.from(edit.messages.keys());
      const result=await api("preview",{change});
      review={change,token:result.token};
      const beforeAfter=(title,row)=>row?`<div class="kr-head"><small>${title} · ${esc(links[row.relation])}</small>
        ${trail(result.source,result.target,row)}<p>${esc(row.note)}</p></div>`:"";
      setPhase("review","核对变更",`<small>${esc(modes[mode])} · ${meta(result.source)} → ${meta(result.target)}</small>
        ${beforeAfter(mode==="remove"?"待撤下":"原关系",result.before)}
        ${beforeAfter(mode==="add"?"新增后":"修订后",result.after)}
        ${impactHTML(result)}
        <h3>变更理由</h3><p>${esc(result.rationale)}</p><h3>依据</h3>
        ${result.quotes.map(q=>`<blockquote><small>${esc((q.object_id===result.source.id?result.source:result.target).name)} · ${esc(labels[q.field])}</small>
          <p>${esc(q.quote)}</p></blockquote>`).join("")}
        ${edit.basis==="messages"?Array.from(edit.messages.values(),m=>`<blockquote>${messageLine(m)}</blockquote>`).join(""):""}
        <p class="kr-info">送审后须经人工批准才会生效。</p>`,
        button("back","返回修改")+button("submit","确认送审","","btn btn-primary"));
    }
    async function submit(api) {
      const result=await api("submit",{...review,confirm:true});
      setPhase("done","已送审",`<p>关系变更 #${result.proposal_id} 正在等待审核。正式知识保持原样。</p>`,
        button("close","完成")+`<a class="btn btn-primary" href="/inbox/${result.proposal_id}">查看待审核</a>`);
      onSubmitted?.(result);
    }
    sheet.onsubmit=event=>{
      event.preventDefault();
      if (phase==="find") {
        search.query=$("#kr-search input").value.trim();
        search.kind=$("#kr-search select").value;
        run(find);
      }
    };
    sheet.onchange=event=>{
      const el=event.target;
      if (phase!=="edit") return;
      if (el.id==="kr-basis") {
        edit.basis=el.value;
        for (const node of body.querySelectorAll("[data-basis]")) node.hidden=node.dataset.basis!==edit.basis;
      }
      if (el.dataset.quote!==undefined) {
        const i=Number(el.dataset.quote);
        const f=(i?edit.dst:edit.src).item.fields.find(f=>f.field===el.value);
        edit.quotes[i].field=f.field;
        $("#kr-quote-"+i).value=f.text;
      }
      if (el.dataset.source) {
        const key=el.dataset.source;
        if (el.checked) {
          const row=[...edit.src.sources.items,...edit.dst.sources.items].find(m=>m.ref===key);
          edit.messages.set(key,row);
        } else edit.messages.delete(key);
        for (const node of body.querySelectorAll("[data-source]")) if (node.dataset.source===key) node.checked=el.checked;
      }
    };
    sheet.onclick=event=>{
      const button=event.target.closest("[data-kr]");
      if (!button || busy) return;
      const {kr:action,index,page}=button.dataset;
      if (action==="close") return reset();
      run(async api=>{
        if (action==="back") {
          if (phase==="review") return editor();
          if (phase==="edit" && edit.mode==="add") return find(api,search.page);
          if (phase==="read" && history.length) current=await api("read",history.pop());
          return reader();
        }
        if (action==="add") {search={query:"",kind:""}; return find(api);}
        if (action==="find") return find(api,Number(page));
        if (action==="page") {current=await api("read",{id:current.item.id,page:Number(page)});return reader();}
        if (action.startsWith("sources")) {
          const side=action.slice(7), detail=side?edit[side]:current;
          detail.sources=await api("sources",{id:detail.item.id,page:Number(page)});
          $("#kr-"+(side || "sources")).innerHTML=sources(detail,side);
          return;
        }
        if (action==="select") return begin(api,"add",search.items[index]);
        if (action==="swap") {
          collect();
          [edit.src,edit.dst]=[edit.dst,edit.src];
          edit.quotes.reverse();
          return editor();
        }
        if (action==="preview") return preview(api);
        if (action==="submit") return submit(api);
        const edge=current.items[index];
        const peer=edge.source.id===current.item.id?edge.target:edge.source;
        if (action==="peer") {
          const next=await api("read",{id:peer.id});
          history.push({id:current.item.id,page:current.page});
          current=next;
          return reader();
        }
        return begin(api,action,peer,edge);
      });
    };
    sheet.oncancel=event=>{event.preventDefault();if(!busy)reset();};
    return {open,reset};
  };
})();
