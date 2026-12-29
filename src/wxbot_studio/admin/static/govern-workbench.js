// Task-owned formal work drafts. Preparing a draft never implies submission.
(() => {
  "use strict";
  window.createGovernWorkbench = ({host, api, env, dialog, valid, revoked, message, refresh, esc, date}) => {
    const kinds = {classification:"正式分类", field_template:"字段模板", record:"通用记录", reorganization:"知识重组", relation:"知识关系"};
    const actions = {publish:"发布或修订", create:"新建", update:"修改", archive:"归档", retire:"停用", restore:"恢复", merge:"合并", split:"拆分",
      prepare:"重组方案",create_relation:"添加关系",revise_relation:"修订关系",remove_relation:"移除关系"};
    const relations={appears_in:"出现于",related_to:"关联",origin_of:"来源",belongs_to:"属于",mentions:"提及"};
    const fields={summary:"摘要",detail:"详情",canonical_name:"名称",meaning:"释义",usage_context:"使用场景",
      origin_summary:"来源说明",term:"术语",chapter_summary:"章节摘要",content:"正文",title:"标题",overview:"概览",worldview_summary:"世界观摘要"};
    const verdicts={include:"纳入",exclude:"排除",defer:"待核对"};
    const names = {name:"名称",title:"标题",definition:"用途定义",include_when:"纳入条件",exclude_when:"排除条件",positive_examples:"用途正例",negative_examples:"用途反例",aliases:"别名",retrieval_terms:"检索用语",fields:"字段",type:"类型",required:"必填",label:"显示名称",summary:"摘要",before:"原内容",after:"建议内容",field:"字段",path:"变更位置",operation:"操作",status:"状态",count:"数量",version:"版本",current:"当前",expected:"已读取",object_id:"知识编号",template_id:"模板编号",classification_id:"分类编号",base_version:"原版本",new_version:"新版本",target:"目标",sources:"来源",warnings:"核对提示",blocking:"阻塞项",reason:"原因",total:"总数",items:"条目",detail:"详情",impact:"影响",matched:"匹配",added:"新增",removed:"移出",changed:"修改",schema_version:"格式版本",active:"使用中",draft:"工作稿",pending:"待审核",approved:"已批准",rejected:"已拒绝",applied:"已生效",unscored:"未评分",unavailable:"不可用",not_scored:"未评分"};
    Object.assign(names,{from:"原内容",to:"建议内容",kind:"类型",text:"内容",match:"匹配条件",kinds:"知识类型",domains:"领域",categories:"标签",any:"任一关键词",all:"全部关键词",none:"排除关键词",include_refs:"指定纳入",exclude_ids:"指定排除",description:"用途说明",constraints:"字段约束",values:"选值",min_len:"最短字数",max_len:"最长字数",retained:"保留",by_kind:"按类型统计",sample:"影响示例",stale_refs:"失效引用",unsupported_matches:"暂不支持的匹配",truncated:"是否省略",executed:"是否执行",mode:"检查方式",eligible:"符合条件",model_run:"是否调用模型",question:"问法",entity:"词条",meme:"群梗",work:"作品",chapter:"章节",record:"通用记录",field_template:"字段模板",classification:"正式分类",object:"知识",rule_match:"规则匹配",boolean:"是/否",enum:"选项",deterministic_candidate_match:"结构规则匹配",ready:"可以继续",conflicts:"冲突",operations:"操作",objects_archived:"归档知识数",objects_updated:"修改知识数",objects_created:"新增知识数",title_changed:"名称变化",strategy:"处理方式",retain:"保留",merge:"合并",split:"拆分",source:"来源",expected_version:"已读版本",questions:"试查问法",results:"试查结果",limitations:"适用限制"});
    let generation = 0, context = "", items = [], markup = "";
    const $ = id => document.getElementById(id);
    const taskKey = () => {const e=env(); return e.group && e.job ? `${e.stamp}/${e.group.account}/${e.group.room}/${e.job.id}` : "";};
    const safeHref = (raw, path) => {try {const u=new URL(raw, location.origin);return u.origin===location.origin && u.pathname===path ? u.pathname+u.search+u.hash : "";} catch{return "";}};
    const text = v => typeof v === "string" ? (names[v] || v) : v === null || v === undefined ? "无" : typeof v === "boolean" ? v?"是":"否" : String(v);
    const stateLabel = item => ({
      draft: item.receipt?.draft_id ? "工作区编辑稿" : "待核对",
      pending:"待审核", submitted:"待审核", approved:"已批准", applied:"已应用",
      rejected:"已拒绝", reverted:"已补偿", compensated:"已补偿", abandoned:"已放弃",
      conflict:"版本冲突", sync_failed:"同步失败"
    })[item.status] || "查看状态";
    // Render ordinary labels and values; raw JSON remains optional technical detail.
    function values(value, depth=0) {
      if(value===null || typeof value!=="object") return `<span>${esc(text(value))}</span>`;
      if(depth>5) return `<span>${esc(JSON.stringify(value))}</span>`;
      if(Array.isArray(value)) return value.length ? `<ul>${value.map(v=>`<li>${values(v,depth+1)}</li>`).join("")}</ul>` : "<span>无</span>";
      return `<dl class="gw-values">${Object.entries(value).filter(([k])=>!k.endsWith("_digest") && !["preview_token","expires_at","expires_in","fingerprint","token","candidate_limit","runtime_kinds","schema_version"].includes(k)).map(([k,v])=>`<dt>${esc(names[k]||k)}</dt><dd>${values(v,depth+1)}</dd>`).join("")}</dl>`;
    }
    function relationProof(change) {
      if(!change?.source||!change.target)return "";
      const endpoint=e=>`<b>${esc(e.name)}<small>#${esc(e.id)} · v${esc(e.version)}</small></b>`;
      const side=(label,r,empty)=>{
        const base=relations[r?.relation]||r?.relation;
        return `<div class="proof-side"><small>${label}</small><div>${r?
          `<b>${esc(r.predicate||base)}</b>${r.predicate&&r.predicate!==base?` <small>基础类型 · ${esc(base)}</small>`:""}
           ${r.note?`<p>${esc(r.note)}</p>`:""}`:empty}</div></div>`;
      };
      const quotes=(change.quotes||[]).map(q=>{
        const item=[change.source,change.target].find(s=>s.id===q.object_id);
        return item?`<blockquote><small>${esc(item.name)} · ${esc(fields[q.field]||q.field)}</small>${esc(q.quote)}</blockquote>`:"";
      }).join("");
      return `<section class="proof-block proof-link">
        <h3>关系方向</h3>
        <div class="proof-direction">${endpoint(change.source)}<span aria-label="指向">→</span>${endpoint(change.target)}</div>
        ${side("原关系",change.before,"尚无此关系")}
        ${side("建议改为",change.after,"移除这条关系，保留两端知识")}
        ${quotes?"<h3>知识原文</h3>"+quotes:""}
        <small>送审后需另行批准。批准时，两端知识的版本都会更新。</small></section>`;
    }
    function sharedVersions(preview,siblings=[]) {
      const impact=preview.impact||{};
      if(!siblings.length&&!impact.classification_count&&!impact.relation_count)return "";
      const endpoint=id=>[preview.source,preview.target].find(e=>e?.id===id)?.name || "#"+id;
      const counts=[
        siblings.length&&siblings.length+" 份同任务工作稿",
        impact.classification_count&&impact.classification_count+" 个正式分类的 "+impact.decision_count+" 条判断",
        impact.relation_count&&impact.relation_count+" 条待审关系"
      ].filter(Boolean).join(" · ");
      const actions={add:"添加关系",edit:"修订关系",remove:"移除关系"};
      return `<div class="proof-alert"><b>共用知识版本</b> · ${esc(counts)}
        <p>任一关系批准后，两端版本都会更新。请复核其余建议和相关分类。</p>
        <details><summary>查看受影响内容</summary><ul>
          ${siblings.map(s=>`<li>${esc(kinds[s.kind]||"工作稿")} · ${esc(s.title)} · ${esc(s.object_ids.map(endpoint).join("、"))}</li>`).join("")}
          ${(impact.classifications||[]).map(s=>`<li>${esc(s.name)} · v${esc(s.version)} · ${esc(s.objects.map(x=>endpoint(x.id)+"（"+(verdicts[x.verdict]||"待核对")+"）").join("、"))}</li>`).join("")}
          ${(impact.relations||[]).map(s=>`<li>提案 #${esc(s.proposal_id)} · ${esc(actions[s.mode])} · ${esc(s.object_ids.map(endpoint).join("、"))}</li>`).join("")}
        </ul>${impact.relation_count>20||impact.classification_count>20?"<small>分类与待审关系各列出前 20 项。</small>":""}</details>
      </div>`;
    }
    function connectionChange(draft,preview) {
      const change=draft.class_connection;
      if(!change)return "";
      const links=preview.changes?.find(row=>row.field==="connections");
      const predicate=rows=>rows?.find(link=>link.class_id===change.target_class_id)?.predicate;
      const from=predicate(links?.from),to=predicate(links?.to);
      return `<div class="proof-connection">
        <b>分类 #${esc(change.class_id)} → 分类 #${esc(change.target_class_id)}</b>
        <p>${from?"原联系「"+esc(from)+"」 · ":""}${change.mode==="remove"?"建议解除联系":"建议设为「"+esc(to||"待核对")+"」"}</p>
      </div>`;
    }
    function semanticProof(review,title) {
      if(!review)return "";
      const decisions=review.decisions||[],links=review.connections||[];
      const stale=decisions.filter(row=>row.stale).length;
      const groups=Object.entries(verdicts).map(([key,label])=>{
        const rows=decisions.filter(r=>r.verdict===key);
        if(!rows.length)return "";
        const single=rows.length===1;
        return `<details class="proof-group" data-verdict="${key}" ${rows.length<=3?"open":""}>
          <summary><b>${label} ${rows.length}</b>
            ${single?`${esc(rows[0].title)} <small class="proof-version">#${esc(rows[0].object_id)} · v${esc(rows[0].version)}</small>`:
              `<small>${esc(rows.slice(0,3).map(r=>r.title).join("、"))}${rows.length>3?" 等":""}</small>`}</summary>
          ${rows.map(r=>`${single?'<div class="proof-entry">':`<details class="proof-entry">
            <summary><b>${esc(r.title)}</b> <small>#${esc(r.object_id)} · v${esc(r.version)}</small></summary>`}
            <p>${esc(r.reason)}</p>
            ${r.stale?'<p class="proof-stale">原版本或引文不可用，请重新核对。</p>':
              `<blockquote><small>${esc(fields[r.field]||r.field)}原文</small>${esc(r.quote)}</blockquote>`}
          ${single?"</div>":"</details>"}`).join("")}</details>`;
      }).join("");
      return `<section class="proof-block">
        ${links.length?"<h3>分类间的联系</h3>":""}
        ${links.map(link=>`<div class="proof-connection">
          <b>${esc(title)}</b> → ${esc(link.predicate)} → <b>${esc(link.name)}</b>
          <small>#${esc(link.class_id)} · v${esc(link.version)}</small><p>${esc(link.reason)}</p>
          ${link.stale?'<span class="proof-stale">目标分类版本已变化或不可见。</span>':""}
        </div>`).join("")}
        ${decisions.length?`<h3>归类依据 <small>共 ${decisions.length} 条判断</small></h3>
          ${stale?`<p class="proof-stale">${stale} 条判断需要复核。旧版本引文已隐藏。</p>`:""}${groups}`:""}</section>`;
    }
    function sources(rows) {
      return `<details class="gw-section" open><summary>来源原话 · ${(rows||[]).length} 条</summary>${(rows||[]).length ? rows.map(r=>`<blockquote><p>${esc(r.text||r.content||"原话暂不可用")}</p><footer>${esc(r.sender||r.sender_name||"未知发言人")} · ${esc(date(r.ts||r.ts_ms))}${r.stale?" · 来源已变化":""}${r.truncated?" · 已截断，请核对完整原话":""}</footer></blockquote>`).join("") : "<p>这份工作稿没有可显示的原话，请核对变更依据。</p>"}</details>`;
    }
    function receiptHtml(receipt) {
      if(!receipt) return "";
      if(receipt.draft_id) {
        const href=safeHref(receipt.href,"/reorganize");
        const status=receipt.status||"";
        const labels={draft:"已保存重组编辑稿",submitted:"重组方案待审核",pending:"重组方案待审核",applied:"重组方案已应用",sync_failed:"重组同步失败",compensated:"重组方案已补偿",reverted:"重组方案已补偿",rejected:"重组方案已拒绝",abandoned:"重组编辑稿已放弃"};
        const sync={pending:"等待同步",running:"正在同步",synced:"已同步",completed:"已同步",succeeded:"已同步",failed:"同步失败，可在工作区重试",not_applicable:"无需同步"}[receipt.sync_status] || receipt.sync_status;
        const proposal=safeHref(receipt.proposal_href,"/inbox/"+receipt.proposal_id);
        const action=status==="draft"
          ? href?`<a class="btn btn-primary" href="${esc(href)}">打开重组工作区</a>`:"<p>准确工作区链接暂不可用，请重新读取任务。</p>"
          : proposal?`<a class="btn btn-primary" href="${esc(proposal)}">查看提案与审批结果</a>`:"<p>没有可打开的审批结果，请重新读取任务核对状态。</p>";
        return `<div class="gw-receipt" role="status"><b>${esc(labels[status]||text(status))}</b>${sync?`<p>检索索引：${esc(sync)}</p>`:""}${status==="draft"?"<p>编辑稿尚未送审。请在重组工作区核对、保存并单独送审。</p>":""}${action}</div>`;
      }
      if(receipt.proposal_id) return `<div class="gw-receipt" role="status"><b>${esc(({pending:"已送审核",approved:"已批准",rejected:"已拒绝",conflict:"版本冲突"})[receipt.review_status]||"已提交，请核对审批状态")}</b><p>提案 #${esc(receipt.proposal_id)} · ${esc(text(receipt.review_status||"待核对"))}</p><a class="text-link" href="/inbox/${encodeURIComponent(receipt.proposal_id)}">查看提案与审批结果</a></div>`;
      return "<p>已收到操作回执，请重新读取任务核对状态。</p>";
    }
    function reset() {
      generation++;
      context="";
      items=[];
      markup="";
      host.replaceChildren();
      host.hidden=true;
    }
    function outcome(item, i) {
      const stale = item.evidence?.some(e => e.stale);
      const review = !item.receipt && item.status==="draft";
      const sync = item.receipt?.sync_status;
      const indexState = ({pending:"等待同步", running:"同步中", failed:"同步失败"})[sync];
      const state = stale || item.status==="conflict" || item.status==="sync_failed" || sync==="failed" ? "warn" :
        ["applied","approved"].includes(item.status) ? "ok" : review ? "draft" : "other";
      const reason = item.rationale || item.summary;
      const sources = item.class_connection?"分类版本":Number.isInteger(item.evidence_count) ? item.evidence_count+" 条来源" : "来源未记录";
      const decisions=item.semantic?.decisions||[];
      const distribution=decisions.length?Object.entries(verdicts).map(([key,label])=>
        label+" "+decisions.filter(r=>r.verdict===key).length).join(" · "):"";
      const detail = [stale && "原话已变化", indexState].filter(Boolean).join(" · ") ||
        (decisions.length?decisions.length+" 条判断":item.kind==="relation"&&!item.evidence_count?"知识引文":sources);
      return `<button type="button" class="gw-card" data-work-item="${i}">
        <span class="gw-kind">${esc(item.class_connection?"分类联系":kinds[item.kind] || item.kind)}<small>${esc(actions[item.action] || item.action)}</small></span>
        <span class="gw-title"><strong>${esc(item.title)}</strong>${distribution?`<small>${distribution}</small>`:""}${reason ? `<span class="gw-rationale">${esc(reason)}</span>` : ""}</span>
        <span class="gw-state" data-tone="${state}">${esc(stateLabel(item))}<small>${esc(detail)}</small></span>
        <span class="gw-open">${review ? "核对" : "详情"} <span aria-hidden="true">→</span></span>
      </button>`;
    }
    function render(job) {
      if (context!==taskKey()) {
        reset();
        context=taskKey();
      }
      items=Array.isArray(job.work_items)?job.work_items:[];
      if(!items.length && (job.discover || job.classes?.length || job.drafts?.length || job.findings?.length)) {
        host.replaceChildren();
        markup="";
        host.hidden=true;
        return;
      }
      host.hidden=false;
      const empty=["queued","running"].includes(job.status) ? "正在整理，建议将显示在这里。" : "本轮没有正式分类、模板、记录或重组建议。";
      const pending=items.filter(item=>["pending","submitted"].includes(item.status));
      const pid=pending.length===1 ? pending[0].receipt?.proposal_id : null;
      const destination=Number.isSafeInteger(pid) && pid>0 ? "/inbox/"+pid : "/inbox";
      const progress=pending.length
        ? `<a class="text-link" href="${destination}">待审核 ${pending.length} 项 · 查看审核进度 →</a>`
        : "";
      const next=items.length ? `<header><h3>整理成果 <small>${items.length} 项</small></h3>${progress}</header>
        <div class="gw-list">${items.map(outcome).join("")}</div>` : `<p class="gw-empty">${empty}</p>`;
      // Keep keyboard focus and the current position when only run events change.
      if(markup!==next) {
        host.innerHTML=next;
        markup=next;
      }
    }
    async function open(item) {
      const key=taskKey(), seq=++generation, runId=env().job.id;
      let ticket=dialog("核对"+(kinds[item.kind]||"工作稿"),"<p role=\"status\">正在重验版本与来源…</p>"), prepared=null, input={positive:"",negative:"",confirmed:false};
      const current=()=>seq===generation && key===taskKey() && valid(ticket);
      const readInput=()=>{const form=$("gw-review"); if(form) input={positive:$("gw-positive")?.value||"",negative:$("gw-negative")?.value||"",confirmed:$("gw-confirmed")?.checked||false};};
      const error=(err)=>{if(!current()||revoked(err))return;const node=$("gw-error");if(node){node.textContent=message(err);node.hidden=false;}else $("gov-modal-content").innerHTML=`<p role="alert">${esc(message(err))}</p><button type="button" id="gw-retry" class="btn">重新预览</button>`;const retry=$("gw-retry");if(retry){retry.hidden=false;retry.onclick=()=>preview();}};
      async function preview() {
        readInput();prepared=null;
        const submit=$("gw-submit");if(submit)submit.disabled=true;
        const retry=$("gw-retry");if(retry){retry.disabled=true;retry.textContent="正在重新预览…";}
        try {
          const p=await api("work_preview",{id:runId,item_id:item.id});
          if(!current())return;
          prepared=p;
          const draft=p.item||item, preview={...(p.preview||{})};
          if(preview.versions===undefined && draft.versions)preview.versions=draft.versions;
          if(preview.fields?.values && preview.template?.definition?.fields) {
            const labels=Object.fromEntries(preview.template.definition.fields.map(f=>[f.name,f.label||f.name]));
            preview.fields={...preview.fields,values:Object.fromEntries(Object.entries(preview.fields.values).map(([k,v])=>[labels[k]||k,v]))};
          }
          const semantic=preview.semantic_review;
          const link=item.kind==="relation"?relationProof(preview):"";
          const title=draft.title||item.title;
          const evidence=draft.evidence||p.evidence||item.evidence;
          const receipt=p.receipt||draft.receipt;
          const sections=[["changes","变化"],["definition","建议定义"],["fields","记录内容"],["template","使用的字段模板"],
            ["impact","影响范围"],["versions","已读与当前版本"],["status_change","状态变化"],["trial","同题试查"]]
            .filter(([k])=>preview[k]!==undefined && !(k==="impact" && link) && !(k==="definition" && preview.changes?.length) &&
              !(k==="versions" && (!preview.versions?.length||link)));
          const details=sections.map(([k,label])=>{
            const opened=!semantic&&["definition","fields"].includes(k)&&!preview.changes?.length;
            return `<details class="gw-section" ${opened?"open":""}><summary>${label}</summary>${values(preview[k])}</details>`;
          }).join("");
          const body=`<div class="gw-detail">
            <h3>${esc(title)}</h3><p>${esc(draft.rationale||item.rationale||"")}</p>
            ${sharedVersions(preview,p.sibling_conflicts)}
            ${connectionChange(draft,preview)}
            ${link}${semanticProof(semantic,preview.definition?.name||title)}
            ${details}${(link||semantic||receipt)&&!evidence?.length?"":sources(evidence)}
            ${preview.unverified?.length?`<p class="gov-tip">${esc(preview.unverified.join(" "))}</p>`:""}
            ${preview.warnings?.length?`<div class="gov-tip caution">${values(preview.warnings)}</div>`:""}
            ${receipt?receiptHtml(receipt):`<form id="gw-review">
              ${p.review_required?`<fieldset><legend>核对分类用途</legend>
                <label for="gw-positive">应当归入的用途正例</label>
                <textarea id="gw-positive" maxlength="500" required rows="2">${esc(input.positive)}</textarea>
                <label for="gw-negative">容易混淆但不应归入的反例</label>
                <textarea id="gw-negative" maxlength="500" required rows="2">${esc(input.negative)}</textarea>
              </fieldset>`:""}
              <label class="gov-consent"><input id="gw-confirmed" type="checkbox" ${input.confirmed?"checked":""} required>
                <span>我已核对${link?"关系方向、变化和依据":"变化、来源及影响"}${item.kind==="reorganization"?"，保存编辑稿后继续核对":"，确认将这项建议送审核"}。</span></label>
              <div id="gw-error" class="gov-tip caution" role="alert" hidden></div>
              <div class="gw-actions"><button type="button" id="gw-retry" class="btn" hidden>重新预览</button>
                <button type="submit" id="gw-submit" class="btn btn-primary">${item.kind==="reorganization"?"保存并打开重组工作区":"送审核"}</button>
              </div>
            </form>`}
            <details class="gw-section gw-technical"><summary>技术详情</summary>
              <pre>${esc(JSON.stringify(preview,(k,v)=>["preview_token","token","fingerprint","digest"].includes(k)?undefined:v,2))}</pre>
            </details></div>`;
          $("gov-modal-content").innerHTML=body;
          const form=$("gw-review");
          if(form){form.onsubmit=submitItem;$("gw-retry").onclick=()=>preview();$("gw-submit").disabled=!input.confirmed;$("gw-confirmed").onchange=()=>{$("gw-submit").disabled=!$("gw-confirmed").checked;};}
        }catch(err){error(err);}finally{if(current()&&$("gw-retry")){$("gw-retry").disabled=false;$("gw-retry").textContent="重新预览";}}
      }
      async function submitItem(event) {
        event.preventDefault();if(!prepared||!current())return;
        readInput();if(!input.confirmed)return;
        const p=prepared;prepared=null;
        const form=$("gw-review");for(const control of form.querySelectorAll("button,input,textarea"))control.disabled=true;
        $("gw-submit").textContent=item.kind==="reorganization"?"正在保存编辑稿…":"正在送审核…";
        try {
          const receipt=await api("work_submit",{id:runId,item_id:item.id,token:p.token,confirmed:true,review:{confirmed:input.confirmed,positive_example:input.positive.trim(),negative_example:input.negative.trim()}});
          if(!current())return;
          form.outerHTML=receiptHtml(receipt);
          refresh(runId);
          if(receipt.draft_id && receipt.status==="draft"){const href=safeHref(receipt.href,"/reorganize");if(href)location.assign(href);}
        }catch(err){
          if(!current())return;
          error(err);
          if(!current())return;
          // Preserve the human examples and confirmation after conflict or lost response.
          // A fresh server preview must establish the next action, including an existing receipt.
          for(const control of form.querySelectorAll("input,textarea"))control.disabled=false;
          $("gw-submit").textContent="请重新预览后继续";
          const retry=$("gw-retry");retry.hidden=false;retry.disabled=false;retry.focus();
        }
      }
      await preview();
    }
    host.onclick=e=>{const button=e.target.closest("[data-work-item]");if(button){const item=items[Number(button.dataset.workItem)];if(item)open(item);}};
    return {render,reset};
  };
})();
