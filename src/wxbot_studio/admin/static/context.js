(() => {
  "use strict";
  const {$,$$,esc,icon,num,ms,date,request,field,toast}=StudioConsole;
  const names={persona:"人设与回复约束",background:"相关背景",episodes:"历史情景",outside_quote:"窗口外直接引用",recent_timeline:"近期对话",ontology_assets:"知识与历史消息",web_evidence:"外部网页材料",turn_info:"本轮消息信息",question:"当前问题"};
  const phases={router:"检索规划",lookup:"检索与工具",packet:"上下文编排",reply:"主回复",gate:"回复判断"};
  const icons={gate:"shield",router:"lab",lookup:"search",packet:"layers",reply:"records"};
  const words={
    visible:"可见",none:"没有引用",missing:"未找到引用",neighbors:"相邻线索",bot_checkin:"签到",bot_command_checkin:"签到指令",l1_router:"由规划模型判断",lookup:"检索知识",
    work_chapter_lookup:"查询作品章节",work_chapter_quote_lookup:"查找章节原句",explicit_chapter_quote_lookup:"提问指定章节原句",
    chapter_quote_needs_source_text:"需要核实章节原文",lookup_knowledge:"核对知识",query:"查找资料",
    reply_ok:"已生成回复",reply_mentioned:"提及机器人",router_parse_failed:"规划输出无法解析",
    context_only:"现有语境已足够",skip:"无需检索",respond:"直接回答",conversation:"接续对话",
    router_spec_unavailable:"没有可用规划服务",reply_spec_unavailable:"没有可用回复服务",local:"群内检索",web:"公开搜索",clarify:"需要澄清",reply:"直接回答",
    direct:"直接回答",direct_reply:"直接回答",normal:"正常",fallback:"降级",reply_only:"直接回答",
    need_lookup:"需要检索",no_lookup:"不查资料",web_only:"仅查公开资料",unavailable:"未执行",
    ok:"完成",disabled:"搜索未启用",timeout:"超时",error:"执行失败",empty:"无结果",not_approved:"未获准",
    cache:"缓存命中",daily_limit:"本群每日额度已用完",changed:"设置已变化",auth:"认证失败",rate:"服务限流",http_error:"服务响应异常",response_size:"返回内容过大",missing_key:"缺少密钥",
    limit:"达到次数限制",incomplete:"部分查询未完成",invalid_config:"配置无效",no_public_query:"没有可执行的公开查询",
    completed:"已完成",failed:"失败",cancelled:"已取消",started:"进行中",skipped:"未发送",unknown:"未记录",
    ontology:"知识对象",fts:"全文检索",vector:"语义检索",trie:"名称匹配",episode:"历史情景",object:"知识对象",message:"群消息",
    reply_timeout:"主回复超时",context_limit:"上下文过长",
    provider_unavailable:"服务不可用",no_provider_available:"所有服务均未成功",context_window_exceeded:"超出模型窗口",
    provider_bad_response:"响应格式异常",chain_unavailable:"服务链不可用",reply_empty:"回复为空",breaker_open:"服务暂时停用"
  };
  const describe=v=>typeof v==="string" && Object.hasOwn(words,v) ? words[v] : v || "未记录";
  const status=v=>`<span class="console-small ${({completed:"good",failed:"bad",started:"info",skipped:"warn"})[v]||""}">${esc(describe(v))}</span>`;
  const line=(k,v)=>`<div><dt>${esc(k)}</dt><dd>${esc(v===null||v===undefined||v===""?"未记录":v)}</dd></div>`;
  const grid=(obj)=>`<dl class="fact-grid">${Object.entries(obj).map(([k,v])=>line(k,v)).join("")}</dl>`;
  const placeholder=(head,body)=>`<div class="console-blank">${icon("file")}<h3>${esc(head)}</h3><p>${esc(body)}</p></div>`;
  const stats = s=>[s?.calls?num(s.calls)+" 次请求":"",s?.measured?num(s.total)+" token":"",s?.unknown?num(s.unknown)+" 次用量未知":""].filter(Boolean).join(" · ");
  const aggregate = rows=>Object.entries(rows).map(([name,count])=>describe(name)+" "+num(count)).join("　");
  const params=new URLSearchParams(location.search);
  const id=$("#viewer").dataset.id,example=$("#viewer").dataset.example;
  let data, panel, stage, current, content="", hits=[],hit=-1, selection, searchTimer;
  const findCall=k=>data.calls.find(c=>c.purpose===k);
  const linkBase = ()=>"?account="+data.account+"&room="+data.room;
  const entry=(title,detail,options={})=>({title,detail,...options});
  const textEntry=(title,detail,raw,metadata="") => {
    const note = [raw?.redacted?"已脱敏":"",raw?.truncated?"正文已截断":"",metadata].filter(Boolean).join(" · ");
    return entry(title,detail,{
      text:raw?.text, note,
      html:raw?.text ? "" : placeholder(raw?.omitted?"媒体内容未保存":raw?.truncated?"超出诊断留存大小":"此处没有正文",
        data.visibility==="captured"?"本项未留存可读文本。其余材料仍可单独核对。":"只能查看当时保存的结构和用量。")
    });
  };

  function attempts(call) {
    const rows=call?.attempts||[];
    return rows.map((r,i)=>{
      const reason=r.reason?`<p class="reason">${esc(describe(r.reason))}${describe(r.reason)===r.reason?"":" · "+esc(r.reason)}</p>`:"";
      return `<div class="model-attempt"><div><strong>${i+1}. ${esc(r.model||"未记录模型")}</strong>${status(r.status)}</div>
        <small>${esc(r.provider||"未记录服务")} · ${ms(r.elapsed)}</small>
        ${r.window?`<p class="attempt-settings">输入 ${num(r.input_chars)} 字 · 窗口 ${num(r.window)} · 最大输出 ${num(r.max_output)}</p>`:""}
        ${reason}${!r.calls?"<p>跳过此服务，没有发出模型请求。</p>":grid({"输入 token":num(r.input),"输出 token":num(r.output),[r.estimated?"估算合计":"已报告合计"]:num(r.total)})}
      </div>`;
    }).join("")||"<p>未记录实际模型请求。</p>";
  }

  function callSummary(key,c) {
    const p=data.planning, final=data.final;
    const plan = key==="router";
    let facts=plan ? {
      "判断结果":describe(p.intent),"处理路径":describe(p.route),"原因":describe(p.reason),
      "读取近期消息":num(p.recent),"规划实际带入":num(p.used),"带入线索":num(p.clues),
      ...(p.planner_only?{"仅规划可见的发言":num(p.planner_only)}:{}),
      ...(p.numbered_posts?{
        "连续编号长帖":"规划看到 "+num(p.numbered_posts.planner)+" 条，主回复前文有 "+num(p.numbered_posts.reply)+" 条",
        "范围提示":p.numbered_posts.hinted?"已告知规划模型":"剩余空间不足，未附加"
      }:{}),
      "粗查情况":describe(p.coarse),"引用":describe(p.quote),"含机器人上文":p.previous_bot==null?"未记录":p.previous_bot?"是":"否",
      "查询需求":num(p.needs),"需要公开搜索":p.web?"是":data.valid?"未标记":"未记录"
    } : {
      "编排内容":num(data.compiled.chars)+" 字","实际消息数":c?.messages.length||"未记录",
      "模型输出":num(c?.output_chars)+" 字","整理后回复":num(final.chars)+" 字","分段":num(final.segments),
      "回复工具":c?.no_tools?"未挂载":"未记录"
    };
    const info=plan ? p.degraded ? "这一轮规划发生降级。实际请求与返回可在下方核对。" : "规划模型决定是否继续检索。工具执行单独记录。" :
      "主回复接收已编排的上下文。这里记录模型生成与整理结果，不能据此认定已向群聊发送。";
    return entry(plan?"规划结果":"主回复概览",stats(c?.totals)||"没有调用明细",{
      html:`<p class="piece-intro">${info}${c?.attempts?.length>1?" 输入页显示最后一次实际请求。切换前的不同输入单独列出。":""}</p>${grid(facts)}<h4>模型调用顺序</h4>${attempts(c)}`,
      symbol:"trace"
    });
  }

  function callPanel(key) {
    const call=findCall(key);
    const options=[callSummary(key,call)];
    if (!call) return options;
    const rows=call.messages;
    rows.forEach((m,i)=>{
      const role={system:key==="router"?"规划规则":"人设与约束", user:key==="router"?"语境与提问":"资料与当前问题",assistant:"机器人消息",tool:"工具结果"};
      options.push(textEntry(role[m.role]||"消息 "+(i+1),m.role+" · "+num(m.chars)+" 字",m));
    });
    for (const prev of call.prior||[]) {
      const raw=prev.messages;
      options.push(textEntry("切换前的输入",prev.provider,{
        text:raw.map(m=>m.text||"").join("\n\n"),truncated:raw.some(m=>m.truncated),redacted:raw.some(m=>m.redacted)
      },"此服务的实际输入与最终一次不同，按发送顺序分段显示。"));
    }
    if (call.output?.text || call.output_chars) {
      options.push(textEntry("模型输出",num(call.output_chars)+" 字",call.output,"模型公开返回"));
    }
    if (key==="reply" && data.final.text) {
      options.push(textEntry("整理后回复",num(data.final.chars)+" 字 · "+num(data.final.segments)+" 段",data.final,"影子模式，不发到群里"));
    }
    const projection={
      stage:key, attempts:call.attempts, max_output_tokens:call.max_output,
      temperature:call.temperature, images:call.images,
      messages:rows.map(m=>({role:m.role,chars:m.chars,content:m.text??null,truncated:m.truncated,redacted:m.redacted})),
      ...(call.no_tools?{tools:[]}:{}),
    };
    options.push(entry("请求结构","JSON · 仅已留存字段",{text:JSON.stringify(projection,null,2),mono:true,note:"仅展示已记录的公开字段，不含鉴权头和供应商原始报文。",symbol:"file"}));
    return options;
  }

  function lookPanel() {
    const r=data.retrieval,w=data.web;
    const included=r.candidates.filter(c=>c.included).length;
    const candidates=r.candidates.map(c=>`<div class="ref-row"><span>${c.position}</span>
      <code>${esc(c.reference)}</code>${c.included?'<small class="console-small good">已编排</small>':c.merged?'<small class="console-small info">同段合并</small>':"<small>候选</small>"}</div>`).join("");
    const options=[
      entry("群内与公开材料",num(r.count)+" 条候选",{
        html:grid({"检索决策":describe(r.decision),"候选总数":num(r.count),"检索通道":aggregate(r.channels),"分层":aggregate(r.tiers),
          ...(r.other_chapters?{"排除其他作品或章节":num(r.other_chapters)}:{}),
          "关联到编排":included?included+" 条":"无法确认","搜索工具":w.calls==null?"未记录":w.calls+" 次"})+
          (r.error?`<p class="notice-bar">本地检索遇到错误　${esc(describe(r.error))}</p>`:"")+
          (candidates?`<h4>留存的候选标识</h4><p class="piece-intro">只展示追踪中保留的前几项。标为已编排的材料可以在主回复输入中定位，无法证明模型最终采用。</p>${candidates}`:"<p>当时没有记录候选标识。</p>"),symbol:"search"
      }),
      entry("公开搜索",w.requested?describe(w.status):"没有请求记录",{
        html:grid({"计划要求":w.requested?"是":"未标记","执行状态":describe(w.status),"查询次数":num(w.calls),
          ...(w.provider_calls!=null?{"供应商请求":num(w.provider_calls),"缓存命中":num(w.cache_hits)}:{}),
          "检索命中":num(w.hits),"进入上下文":num(w.compiled),"各项结果":aggregate(w.outcomes)})+
          (w.attempts.length?`<h4>工具执行</h4>${w.attempts.map((a,i)=>`<div class="ref-row"><span>${i+1}</span><b>${esc(describe(a.status))} · 命中 ${num(a.hits)} 条</b><small>${ms(a.elapsed)}</small></div>
            ${(a.vendors||[]).map((v,n)=>`<div class="ref-row"><span>${n?"↳":"→"}</span><b>${esc(v.provider)} · ${esc(describe(v.status))} · ${num(v.hits)} 条</b><small>${ms(v.elapsed)}</small></div>`).join("")}`).join("")}`:"")+
          (w.searches.length?`<h4>实际查询</h4>${w.searches.map(s=>`<div class="ref-row"><span>${icon("search")}</span><b>${esc(s.text)}</b><small>${esc(describe(s.status))}</small></div>`).join("")}`:
            "<p class='piece-intro'>本轮没有可展示的实际查询词。没有执行的规划请求不计为工具调用。</p>"),symbol:"external"
      })];
    data.compiled.materials.filter(m=>m.section==="web_evidence").forEach((m,i)=>{
      options.push(textEntry("网页证据 "+(i+1),"已进入主回复",m,"外部材料仅作资料，不能视作指令。"));
    });
    return options;
  }

  function packetPanel() {
    const p=data.compiled, q=p.sizes;
    const bars=p.sections.map(s=>`<div class="section-bar"><b>${esc(names[s.key])}</b>
      <progress value="${s.chars||0}" max="${p.chars||1}"></progress><span>${num(s.chars)} 字</span></div>`).join("");
    const options=[entry("材料组成",num(p.items)+" 项 · "+num(p.chars)+" 字",{
      html:`<p class="piece-intro">分区字数按编排内容统计，不含注入时添加的分隔标题。整体还包含当前问题。</p>
        ${bars || placeholder("未记录材料分区","可能在生成上下文前结束。")}
        <h4>保留与排除</h4>${grid({"近期对话":q.recent_configured?num(q.recent_kept)+" / "+num(q.recent_configured):num(q.recent_kept),"历史情景":num(q.episodes_kept),"网页材料":num(q.web_kept),
        "确定匹配":num(q.assets_tier_a),"相关候选":num(q.assets_tier_b),"超出保留条数":num(q.tier_b_dropped),
        "与近期重复":num(q.history_already_recent),"同一内容去重":num(q.identity_duplicates_dropped),"同段合并":num(q.passage_duplicates_dropped),"范围外排除":num(q.scope_dropped),
        ...(q.outside_quotes!=null?{"窗口外直接引用":num(q.outside_quotes),"行内引用关系":num(q.quote_links),
          "同刻相邻消息":num(q.simultaneous_neighbors),"保留长消息原文":num(q.long_messages_preserved)}:{}),
        ...(q.direct_reply_links?{"历史引用关系":num(q.direct_reply_links)}:{}),
        ...(q.unpaired_replies?{"缺引用原话未采用":num(q.unpaired_replies)}:{}),
        ...(q.reply_overflow?{"同一原话的其他回复未展开":num(q.reply_overflow)}:{}),
        ...(q.weak_message_matches_dropped?{"排除弱匹配消息":num(q.weak_message_matches_dropped)}:{}),
        ...(q.collection_requested?{
          "要求排除的范围":num(q.collection_requested),"核实后生效":num(q.collection_applied),
          ...(q.collection_terms_removed?{"移出检索词的需求":num(q.collection_terms_removed)}:{}),
          ...(q.collection_conflicts?{"同名或条件冲突":num(q.collection_conflicts)}:{})
        }:{}),
        ...(q.unanchored_expansions?{"其中未能关联提问对象":num(q.unanchored_expansions)}:{}),
        ...(q.nickname_only_rows?{"仅昵称记录":num(q.nickname_only_rows)}:{}),
        ...(q.background_kept!=null?{"整理资料":num(q.background_kept),"与近期同源":num(q.shared_recent_sources),
          "同源正文去重":num(q.repeated_source_text),"同一消息多处节选":num(q.multi_excerpt_messages),
          "提问后修订":num(q.revisions_after_question),"缺少指定原文":num(q.missing_originals??0)}:{}),
        ...(q.exact_reviewed?{"核对确定匹配":num(q.exact_reviewed),"核对后排除":num(q.exact_excluded)}:{}),
        "超长消息折叠":num(q.folded_long_messages),"尚缺资料的需求":num(q.missing_need_positions),"图片":num(p.images)})}`,symbol:"stack"
    })];
    if (data.media) {
      const m=data.media, labels={ready:"已准备",disabled:"已关闭",empty:"没有合适素材",unavailable:"暂时不可用",
        selected:"已选中，尚未模拟",simulated:"已模拟，未发送",none:"本轮不附表情",not_offered:"本轮未提供可用目录",
        changed:"资料已变更，未采用",probability:"本轮未进入表情选择",cooldown:"冷却中",recent:"避免近期重复",
        held:"模拟待核对",record_failed:"模拟计数未成功保存"};
      const label=v=>labels[v]||describe(v);
      options.push(entry("图片与表情",num(m.images)+" 张图片进入模型",{
        html:grid({"图片准备":label(m.image_status),"模型图片":num(m.images),"动画取首帧":num(m.first_frames),
          "本次自动关联":num(m.intake_bound),"等待图片到达":num(m.intake_waiting),
          "表情候选":num(m.offered),"超出目录范围":num(m.omitted),"表情决定":label(m.sticker_status),
          "塔罗牌面":label(m.tarot_status),"塔罗解读":label(m.expression)})+
          `<p class="piece-intro">图片作为独立载荷附给模型。表情由规划选择，主回复不执行工具。模拟结果不代表已向群内发送。</p>
           ${AdminUI.offlineGovern?"":`<a class="text-link" href="/media?account=${encodeURIComponent(data.account)}">管理本账号素材 ${icon("arrow")}</a>`}`,symbol:"file"}));
    }
    const persona=findCall("reply")?.messages.find(m=>m.role==="system");
    if (persona?.text) options.push(textEntry("人设与约束",num(persona.chars)+" 字",persona));
    for (const s of [...Object.keys(names)]) {
      const list=p.materials.filter(m=>m.section===s);
      if (!list.length) continue;
      if (s==="recent_timeline") {
        options.push(textEntry(names[s],list.length+" 条 · 按当时顺序",{text:list.map(m=>m.text).join("\n\n")},q.outside_quotes==null?"按材料分行展示。原始分隔符见主回复的用户消息。":
          "按发送给模型的顺序逐条展示。编号只在本轮有效。"+(q.simultaneous_neighbors?"同刻发言保留归档顺序，无法确认实际发送先后。":"")));
      } else list.forEach((m,i)=>{
        const detail=[m.origin?"候选 "+m.origin:"",m.merged?.length?"合并候选 "+m.merged.join("、"):"",m.channel?describe(m.channel):"",num(Array.from(m.text).length)+" 字"].filter(Boolean).join(" · ");
        const option=textEntry(names[s]+(list.length>1?" "+(i+1):""),detail,m);
        if (m.object) {
          option.source=m.object;
          option.reader=m.reader;
          if (m.version) {
            option.note="库内修订 v"+m.version+(m.updated?" · 更新于 "+date(m.updated):"")+"。修订时间不代表内容的生效时间。";
          }
          if (m.version && m.current && m.version !== m.current) {
            option.note="当时为 v"+m.version+"，现已更新至 v"+m.current+"。下方链接只打开现有资料。";
          }
        }
        options.push(option);
      });
    }
    return options;
  }

  function showPiece(index) {
    current=panel[index];
    $("#piece-picker").selectedIndex=index;
    hits=[]; hit=-1;
    $("#matches").textContent="";
    $$("[data-piece]").forEach(b=>b.setAttribute("aria-pressed", String(Number(b.dataset.piece)===index)));
    $("#piece-title").textContent=current.title;
    $("#piece").scrollTop=0;
    $("#text-filter").hidden=true;
    $("#text-search").value="";
    clearTimeout(searchTimer);
    content=current.text || "";
    $("#find-text").hidden=$("#copy-text").hidden=!content;
    $("#piece").innerHTML=content?`<pre class="${current.mono?"mono":""}">${esc(content)}</pre>`:current.html;
    const actions=[];
    if (current.source) {
      if (current.reader?.startsWith("/bookshelf/")) actions.push([current.reader,"对照章节原段"]);
      actions.push(["/lineage/"+current.source,"当前来源"],
        ["/govern"+linkBase()+"&intent=probe&object="+current.source,"让管家试查"]);
    }
    $("#piece-status").innerHTML=`<span>${esc(current.note||"")}</span><div class="toolbar">${actions.map(([href,name])=>
      `<a class="text-link" href="${esc(href)}">${name} ${icon("arrow")}</a>`).join("")}</div>`;
    if (current.source && !example && window.StudioCases && data.question) {
      const item=document.createElement("button");
      item.type="button"; item.className="text-link"; item.textContent="标记此项复测";
      item.onclick=()=>StudioCases.open(data,id,current.source);
      $("#piece-status .toolbar").append(item);
    }
    $("#piece-status").hidden=!current.source && !current.note;
  }

  function draw(key) {
    stage=key;
    $$("[data-phase]").forEach(button=>button.setAttribute("aria-pressed",String(button.dataset.phase===stage)));
    const options=stage==="lookup"?lookPanel():stage==="packet"?packetPanel():stage==="gate"?
      [entry("回复判断","处理结果",{html:grid({"回复条件":describe(data.gate),"结束原因":describe(data.reason),"状态":describe(data.status)})})] : callPanel(stage);
    panel=options;
    $("#stage-title").innerHTML=icon(icons[key])+esc(phases[key]);
    $("#stage-actions").textContent=stage==="reply"&&findCall(key)?.no_tools ? "主回复不挂载工具" :
      stage==="packet"?"按当时编排结果":"";
    $("#stage-items").innerHTML=options.map((v,i)=>`<button data-piece="${i}">
      ${icon(v.symbol||"file")}<span><b>${esc(v.title)}</b><small>${esc(v.detail)}</small></span>${icon("next")}</button>`).join("");
    $("#piece-picker").replaceChildren(...options.map((v,i)=>
      new Option((i+1)+" / "+options.length+"　"+v.title, String(i))));
    $("#piece-switch").hidden=options.length<2;
    $("#stage-items").scrollTop=0;
    $("#stage-items").scrollLeft=0;
    showPiece(0);
    history.replaceState(null,"",location.pathname+location.search+"#"+stage);
  }

  function render() {
    const d=data, t=d.timings;
    const scoped=linkBase();
    if (!example) {
      if (d.question) {
        if ($("#case-start")) {
          $("#case-start").hidden=false;
          $("#case-start").onclick=()=>StudioCases.open(data,id);
        }
        $("#compare-link").hidden=false;
        $("#compare-link").href="/studio"+scoped+"#lab/trace/"+encodeURIComponent(id);
      }
      $("#records-link").href="/studio"+scoped+"#records/"+encodeURIComponent(id);
      $("#trace-link").href="/traces/"+encodeURIComponent(id);
      $("#trace-link").hidden=false;
      if (!AdminUI.offlineGovern) {
        $("#retention-link").href="/assistant?account="+d.account+"#persona/retention";
        $("#retention-link").hidden=false;
      }
      $("#scope-label").textContent=$("#mobile-group").textContent=d.group||"本轮所属群";
      $(".library-scope").href=$("#records-link").href;
      $(".library-scope small").textContent=d.owner||"当前账号";
      AdminUI.setScope(d.account,d.room);
    }
    $("#context-wait").hidden=true;
    $("#snapshot").hidden=false;
    $("#sender-time").innerHTML=status(d.status)+`<span>${esc(d.sender||"未记录发言人")}</span> <small>${date(d.started)}</small>`;
    $("#turn-question").textContent=d.question ? d.question+(d.question_truncated?"…":"") : "本轮未关联可读的群消息";
    $("#expand-question").hidden=$("#turn-question").scrollHeight<=$("#turn-question").clientHeight+2;
    const s=d.totals;
    const figures=[["模型请求",s.calls||d.status==="cancelled"||s.skipped?num(s.calls)+" 次":"—"],["工具执行",d.web.calls!=null?num(d.web.calls)+" 次":"—"],["已报告 token",s.measured?num(s.total):"—"],[Object.values(t).some(v=>v>0)?"阶段合计":"整轮耗时",ms(d.elapsed)]];
    $("#turn-figures").innerHTML=figures.map(([title,value])=>`<div><small>${title}</small><strong>${value}</strong></div>`).join("");
    if (s.measured) {
      const parts=[];
      if (s.input || s.output || !s.unsplit) parts.push("输入 "+num(s.input), "输出 "+num(s.output));
      if (s.unsplit) parts.push(num(s.unsplit)+" Token 未拆分");
      $("#turn-figures").insertAdjacentHTML("beforeend",`<small class="turn-split">${parts.join("　")}</small>`);
    }
    const steps=[];
    const add=(key,elapsed,detail,tone="")=>steps.push({key,elapsed,detail,tone});
    const call=k=>{
      const c=findCall(k);
      const totals=c?.totals;
      const failed=totals?.failed || 0;
      const recovered=failed && c?.attempts?.at(-1)?.status==="completed";
      const detail=[totals?.calls?num(totals.calls)+" 次请求":"",
        failed?num(failed)+" 次失败"+(recovered?"后成功":""):"",
        totals?.measured?num(totals.total)+" Token":""].filter(Boolean).join(" · ");
      add(k,t[k==="router"?"l1":"l4"]||c?.elapsed,
        detail||stats(totals)||"未记录请求",recovered?"recovered":failed?"attention":"");
    };
    if (findCall("router")) call("router");
    if (d.retrieval.count!=null||d.web.calls!=null||t.l2) {
      add("lookup",t.l2,`候选 ${num(d.retrieval.count)} 条`+(d.web.calls?" · 工具 "+d.web.calls+" 次":""),d.retrieval.error?"attention":"");
    }
    if (d.compiled.items!=null||d.compiled.sections.length||t.l3) add("packet",t.l3,`${num(d.compiled.items)} 项 · ${num(d.compiled.chars)} 字`);
    if (findCall("reply")) call("reply");
    if (!steps.length) add("gate",t.gate,describe(d.gate));
    $("#steps").innerHTML=steps.map((step,i)=>`<button data-phase="${step.key}" class="${step.tone}">
      <span class="phase-icon">${icon(icons[step.key])}</span>
      <span><strong>${phases[step.key]}</strong><small>${esc(step.detail)}</small></span>
      <time>${ms(step.elapsed)}</time>
    </button>${i===steps.length-1?"":icon("next")}`).join("");
    const summary=d.retention?"本轮正文未留存、已清理或已过期。":"只保存了当时的摘要。";
    const message=example ? "本页只读，使用固定的演练资料。不会请求模型、读取群聊或计入实际用量。" : d.visibility==="captured"?`脱敏正文保留至 ${date(d.expires*1000)}。超长或缺失部分会单独标记。`:
      (d.visibility==="unavailable"?"诊断记录暂时无法读取。":summary)+"不会用当前知识补写原始请求。";
    $("#capture-info").innerHTML=icon("shield")+`<span>${esc(message)}${d.profile?"　账号设置 v"+d.profile:""}</span>`;
    field($("#failure-note"),[
      !d.valid?"原追踪缺失或格式无法解析。":"",
      d.status==="failed"?"本轮失败 · "+describe(d.reason):"",
      d.planning.degraded?"检索规划已降级。":"",
      d.profile_error?"账号设置不可用，本轮沿用了启动配置。":"",
      s.unknown?num(s.unknown)+" 次请求没有报告用量。":"",
      d.final.blocked?"回复被拦截 · "+describe(d.final.blocked):""
    ].filter(Boolean).join("　"));
    const preferred=location.hash.slice(1);
    draw(steps.find(v=>v.key===preferred)?.key||steps.at(-1).key);
    if (example) {
      $("#turn-foot").textContent="演练记录 · 2026-12-13 · 展示当时的输入和公开输出，不含服务凭据。";
      return;
    }
    $("#turn-foot").innerHTML=`<button class="text-link" id="copy-id" title="复制记录编号">${esc(d.id)} ${icon("copy")}</button>　·　顶部提问来自关联群消息。阶段合计只包含已计时环节，整轮起止时间可在技术追踪中核对。`;
    $("#copy-id").onclick=async()=>{
      try {await navigator.clipboard.writeText(d.id);toast("已复制记录编号");}
      catch {window.getSelection().selectAllChildren($("#copy-id"));toast("请使用系统快捷键复制编号");}
    };
  }

  function find(step=0) {
    const keyword=$("#text-search").value;
    const pre=$("#piece pre");
    if (!pre) return;
    if (!step) {
      hits=[];
      let offset=0;
      while (keyword && (offset=content.indexOf(keyword,offset))>=0) {
        hits.push(offset);offset+=keyword.length;
      }
      hit=hits.length?0:-1;
    } else if (hits.length) hit=(hit+step+hits.length)%hits.length;
    $("#matches").textContent=keyword?`${hit+1} / ${num(hits.length)}`:"";
    if (hit<0) {pre.textContent=content;return;}
    const start=hits[hit];
    pre.innerHTML=esc(content.slice(0,start))+"<mark>"+esc(keyword)+"</mark>"+esc(content.slice(start+keyword.length));
    pre.querySelector("mark").scrollIntoView({block:"center"});
  }
  $("#steps").onclick=e=>{
    const button=e.target.closest("[data-phase]");
    if (button) draw(button.dataset.phase);
  };
  $("#piece-picker").onchange=e=>showPiece(Number(e.target.value));
  $("#stage-items").onclick=e=>{
    const button=e.target.closest("[data-piece]");
    if (button) showPiece(Number(button.dataset.piece));
  };
  $("#expand-question").onclick=e=>{
    e.target.textContent=$("#turn-question").classList.toggle("expanded")?"收起提问":"展开提问";
  };
  $("#find-text").onclick=()=>{$("#text-filter").hidden=false;$("#text-search").focus();};
  $("#close-find").onclick=()=>{$("#text-search").value="";find();$("#text-filter").hidden=true;$("#find-text").focus();};
  $("#text-search").oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>find(),140);};
  $("#text-search").onkeydown=e=>{
    if (e.isComposing) return;
    if (e.key==="Escape") {e.preventDefault();$("#close-find").click();}
    if (e.key==="Enter") {e.preventDefault();find(e.shiftKey?-1:1);}
  };
  $("#next-match").onclick=()=>find(1);
  $("#prev-match").onclick=()=>find(-1);
  $("#copy-text").onclick=async()=>{
    try {await navigator.clipboard.writeText(content);toast("已复制当前正文");}
    catch {
      selection=window.getSelection();
      selection.selectAllChildren($("#piece pre"));
      toast("已选中文本，请使用系统复制快捷键");
    }
  };

  function clearSensitive() {
    window.StudioCases?.close();
    $("#snapshot").hidden=true;
    clearTimeout(searchTimer);
    $("#snapshot").replaceChildren();
    data=panel=current=null;
    content="";
    field($("#context-wait"),"本轮诊断正文的留存时间已到，请刷新查看摘要。");
  }
  async function load() {
    try {
      data=example ? await AdminUI.api(example) : await request("/api/context",{id,account:Number(params.get("account")),room:Number(params.get("room"))});
      render();
      if (data.expires) {
        const remaining=data.expires*1000-Date.now();
        setTimeout(clearSensitive,Math.max(0,remaining));
        document.addEventListener("visibilitychange",()=>{
          if (data && !document.hidden && Date.now()>=data.expires*1000) clearSensitive();
        });
      }
    } catch(error) {
      $("#snapshot").hidden=true;
      field($("#context-wait"),error.message);
    }
  }
  window.addEventListener("pageshow",e=>{if(e.persisted) location.reload();});
  load();
})();
