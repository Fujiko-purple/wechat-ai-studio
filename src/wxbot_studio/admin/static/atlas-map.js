// Demo coordinates stay fixed. Real pages use an adaptive, bounded layout; position never implies truth.
(() => {
  "use strict";
  const sym=(id,x,y,size) => `<svg x="${x-size/2}" y="${y-size/2}" width="${size}" height="${size}" viewBox="0 0 24 24" class="am-icon" aria-hidden="true"><use href="#${id}"/></svg>`;
  function renderLiveRelations(el, ctx) {
    const {items, selected, links, choose, esc, icon, focus, snapshot, setFilter} = ctx;
    const lookup = new Map(items.map(item => [item.id, item]));
    const caption = item => item.parent ? `${item.title} · ${item.parent.title}` : item.title;
    const direct = new Set(), groups = new Map();
    for (const link of links) {
      if (link.from!==selected.id && link.to!==selected.id) continue;
      const incoming = link.to===selected.id;
      const neighbor = lookup.get(incoming ? link.from : link.to);
      const key = (incoming?"in":"out")+":"+link.label;
      direct.add(neighbor.id);
      if(!groups.has(key)) groups.set(key,{incoming,label:link.label,rows:[]});
      groups.get(key).rows.push(neighbor);
    }
    const topicIds=new Set(snapshot.catalog.filter(t=>t.id!=="unclassified").map(t=>t.id));
    const shared=items.filter(item=>item.id!==selected.id && !direct.has(item.id) &&
      item.topics.some(id=>topicIds.has(id) && selected.topics.includes(id)));
    const focused=snapshot.focus?.oid===selected.oid;
    const others=selected.degree-direct.size;
    const expand=selected.within && !focused && others>0;
    const topics=selected.topics.map(id=>snapshot.catalog.find(t=>t.id===id)).filter(Boolean);
    const row = (item,relation) => {
      const phrase=relation && (relation.incoming
        ? [caption(item),relation.label,selected.title] : [selected.title,relation.label,caption(item)]);
      return `<button type="button" class="al-relation-row" data-item="${esc(item.id)}"
          ${phrase?`aria-label="${esc(phrase.join(" "))}"`:""}>
        <span><b>${esc(item.title)}</b>${item.parent && item.parent.oid!==selected.oid ? `<small>${esc(item.parent.title)}</small>`:""}</span>
        <small>${esc(item.kind)}${item.change?" · "+esc(item.change):""}</small>
        ${icon("next")}</button>`;
    };
    el.innerHTML = `<div class="al-relations">
      <label class="al-relation-picker">当前知识
        <select aria-label="选择要查看关联的知识">${items.map(item => `<option value="${esc(item.id)}" ${item.id === selected.id ? "selected" : ""}>${esc(caption(item))}</option>`).join("")}</select>
      </label>
      <div class="al-list-heading"><h3>直接关联</h3>
        <span>本页 ${direct.size} / 共 ${selected.degree} 条${selected.withinDegree<selected.degree?"　·　范围内 "+selected.withinDegree+" 条":""}</span>
        ${expand ? '<button type="button" data-expand class="al-link">展开全部关联</button>' : ""}
      </div>
      <div class="al-tree">
        <article class="al-relation-subject">
          <span>${esc(selected.kind)}</span><h2>${esc(selected.title)}</h2>
          ${selected.parent ? `<p class="al-row-parent">所属资料 · ${esc(selected.parent.title)}</p>` : ""}
          <a href="#flow">${icon("trace")} ${selected.sourceTotal ? selected.sourceTotal+" 条原话":"核对来源"} ${icon("arrow")}</a>
        </article>
        <div class="al-branches">${[...groups.values()].map(({incoming,label,rows})=>`
          <section class="al-branch">
            <div class="al-predicate" data-incoming="${incoming}">
              <span>${incoming?icon("back"):""}${esc(label)}${incoming?"":icon("arrow")}</span>
              <small>${rows.length} 条</small></div>
            <div class="al-relation-list">${rows.map(item=>row(item,{incoming,label})).join("")}</div>
          </section>`).join("") || `<div class="al-relations-empty">${selected.degree ?
          (expand ? "本页没有对应条目，展开后可逐页查看。" : "关联条目未在当前页展示。") :
          "暂无直接关系记录。"}</div>`}</div>
      </div>
      <p class="al-relation-note">${groups.size?"沿箭头方向读，两端是知识，中间是关系。":""}同主题或引用同一条原话都不会自动连线。</p>
      ${shared.length || topics.length ? `<section class="al-same-topic">
        <div class="al-list-heading"><h3>所属主题</h3><span>点主题查看全部条目</span></div>
        <div class="al-assigned">${topics.map(t=>`<button type="button" class="al-chip" data-tone="${esc(t.id)}" data-topic="${esc(t.id)}">${esc(t.name)} ${icon("next")}</button>`).join("")}</div>
        ${shared.length?`<p>同主题、无直接连线 · 本页 ${shared.length} 条</p><div class="al-relation-list">${shared.map(item=>row(item)).join("")}</div>`:""}
      </section>`:""}
    </div>`;
    el.querySelector("select").onchange = event => choose(event.target.value);
    el.onclick = event => {
      const button = event.target.closest("button");
      if (button?.hasAttribute("data-item")) choose(button.dataset.item);
      if (button?.hasAttribute("data-expand")) focus(selected.oid);
      if (button?.hasAttribute("data-topic")) {
        setFilter(button.dataset.topic);
        location.hash="topics";
      }
    };
    return () => { el.onclick = null; };
  }

  window.renderAtlasMap = (el, ctx) => {
    if (ctx.live) return renderLiveRelations(el, ctx);
    const {topics,items,selected,filter,isolated,links,icon,esc,choose,setFilter} = ctx;
    const {places,portrait,headings,smallHeadings,orbits,bends}=ctx.layout;
    const adjacent=new Set(links.filter(l=>l.from===selected.id || l.to===selected.id).flatMap(l=>[l.from,l.to]));
    adjacent.add(selected.id);
    const visible=items.filter(i=>(!filter || i.topics.includes(filter)) && (!isolated || adjacent.has(i.id)));
    const theme=id=>topics.find(t=>t.id===id);
    const reduced=isolated || filter;
    const caption=isolated ? selected.title+"的直接关联" : filter ? theme(filter).name : "";
    el.innerHTML=`<div class="am-field">
        <svg class="am-canvas" role="group" aria-label="知识与关系图，选择节点查看原话和所属主题"></svg>
        ${reduced?`<div class="am-scope"><button type="button" data-reset>${icon("back")}全部</button><b>${esc(caption)}</b><span>${isolated?visible.length-1:visible.length} 条</span></div>`:""}
      </div>
      <div class="am-bar">
        ${ctx.live ? '<span><i></i>已记录的关联</span><span class="am-multi">颜色代表视图，同色仅表示归类</span>' :
          '<span><i></i>当前关系</span><span><i class="am-past"></i>已更正</span><span class="am-multi"><i></i>角标表示另一个所属主题</span>'}
        <div class="am-controls">
          <button data-minus title="缩小" aria-label="缩小">${icon("minus")}</button>
          <output>100%</output>
          <button data-plus title="放大" aria-label="放大">${icon("plus")}</button>
          <button data-fit title="复位" aria-label="复位画布">${icon("fit")}</button>
        </div>
      </div>`;
    const field=el.querySelector(".am-field"), svg=field.querySelector("svg");
    let width, height, zoom=1, dx=0, dy=0, drag=null, wasDragged=false;
    const limit=(v,m)=>Math.min(m,Math.max(-m,v));
    function adjust() {
      const w=width/zoom,h=height/zoom;
      dx=limit(dx,(width-w)/2); dy=limit(dy,(height-h)/2);
      svg.setAttribute("viewBox",[(width-w)/2+dx,(height-h)/2+dy,w,h].join(" "));
      svg.classList.toggle("am-zoom",zoom>1);
      el.querySelector("output").textContent=Math.round(zoom*100)+"%";
      el.querySelector("[data-minus]").disabled=zoom<=1;
      el.querySelector("[data-plus]").disabled=zoom>=2.5;
    }
    function draw() {
      width=field.clientWidth; height=field.clientHeight;
      if (!width || !height) return;
      const slim=width<555, compact=width<710;
      const loc=slim?portrait:places;
      const point=([x,y])=>[x*width,y*height];
      const pos={}, occupied=[];
      const placed=visible.filter(i=>i.id!==selected.id);
      const cols = Math.min(visible.length, slim ? 2 : compact ? 3 : 4,
        Math.ceil(Math.sqrt(visible.length * width / height)));
      const rows = Math.ceil(visible.length/cols);
      const step = (height-(reduced?46:0))/rows;
      if (ctx.live) {
        // Keep neighbours close and avoid stacking long Chinese titles over each other.
        const points = [];
        for(let r=0; r<rows; r++) {
          const size=Math.min(cols,visible.length-r*cols);
          for(let c=0; c<size; c++) {
            const x=(c+.5)/size;
            const y=(reduced?46:0)+(r+.46)*step + ((c+r)%2 ? 1:-1)*Math.min(17,step*.10);
            points.push([width*x,y,Math.hypot(x-.5,y/height-.5)]);
          }
        }
        points.sort((a,b)=>a[2]-b[2]);
        const assigned=new Set();
        for (const item of visible) {
          const near=links.find(edge=>(edge.from===item.id && assigned.has(edge.to)) ||
                                      (edge.to===item.id && assigned.has(edge.from)));
          if (near) {
            const [x,y]=pos[near.from===item.id ? near.to : near.from];
            const length=p=>Math.hypot(p[0]-x,p[1]-y);
            points.sort((a,b)=>length(a)-length(b));
          }
          const [x,y]=points.shift();
          pos[item.id]=[x,y];
          assigned.add(item.id);
        }
      } else if (reduced) {
        pos[selected.id]=point([.50,.51]);
        const start=placed.length===2 ? 0 : -Math.PI/2;
        placed.forEach((i,n)=>{
          const a=start+Math.PI*2*n/placed.length;
          pos[i.id]=point([.5+(slim ? .347 : .34)*Math.cos(a),.51+.317*Math.sin(a)]);
        });
      } else {
        visible.forEach(i=>{pos[i.id]=point(loc[i.id]);});
      }
      let paper="",paths="",badges="",nodes="",labels="";
      if (ctx.live) {
        for(const i of visible){
          const [x,y]=pos[i.id], color=theme(i.topics[0]).color;
          const radius=Math.max(32,Math.min(86,step*.47,width/cols*.42));
          paper+=`<circle cx="${x}" cy="${y}" r="${radius}" fill="${color}" opacity=".045"/>
            <circle cx="${x}" cy="${y}" r="${radius*.78}" fill="none" stroke="${color}" opacity=".1"/>`;
        }
      }
      if (!ctx.live && !reduced) topics.forEach((t,n)=>{
        const [x,y]=point((slim?smallHeadings:headings)[n]);
        const count=items.filter(i=>i.topics.includes(t.id)).length;
        const caption=esc(t.name);
        const stretch=slim?1.12:1;
        paper+=`<g transform="scale(${width/1000} ${height/630})"><path d="${orbits[n]}" fill="${t.tint}" opacity=".46" stroke="${t.color}" stroke-opacity=".20" stroke-width="${stretch}" vector-effect="non-scaling-stroke"/></g>`;
        const len=slim?84:101;
        labels+=`<g class="am-heading" role="button" aria-label="只看${caption}，${count} 条知识" tabindex="0"
            data-filter="${t.id}" transform="translate(${x} ${y})" color="${t.color}">
          <rect x="${-len/2}" y="-16" width="${len}" height="32" rx="10" fill="${t.tint}" />
          ${sym(t.icon,-len/2+15,0,slim?14:16)}
          <text x="3" y="0" font-size="${slim?11:13}" fill="currentColor" font-weight="600">${caption}</text>
          <text x="${len/2-12}" y="0" font-size="11" fill="currentColor">${count}</text></g>`;
        occupied.push([x-len/2,y-16,x+len/2,y+16]);
      });
      const order=[...visible].sort((a,b)=>Number(a.id===selected.id)-Number(b.id===selected.id));
      order.forEach(i=>{
        const [x,y]=pos[i.id], active=selected.id===i.id;
        const hub=i.focus, major=hub || i.lead;
        const t=theme(i.topics[0]), strong=active || major || reduced;
        const size=ctx.live ? Math.min(active?25:major?19:14, step*.23) :
          (active?27:major?20:reduced?17:10)*(slim ? .77 : compact ? .92 : 1);
        const font=slim?11.5:compact?13:14;
        const bottom=size+(slim?14:17);
        const textSize=font+(active?1:0);
        const maxChars=Math.max(3,Math.floor((width/cols-22)/textSize));
        const letters=Array.from(i.title);
        const caption=ctx.live && letters.length>maxChars?letters.slice(0,maxChars-1).join("")+"…":i.title;
        const labelWidth=Array.from(caption).length*textSize+12;
        occupied.push([x-labelWidth/2-4,y-size-4,x+labelWidth/2+4,y+bottom+13]);
        nodes+=`<g class="am-node ${active?"am-on":""}" transform="translate(${x} ${y})" role="button" tabindex="0"
             aria-label="${esc(i.title)}，${esc(i.topics.map(key=>theme(key).name).join("、"))}" aria-pressed="${active}" data-node="${i.id}" color="${t.color}">
          <title>${esc(i.title)} · ${esc(i.summary)}</title>
          <circle r="${Math.max(size+7,22)}" fill="transparent"/>
          ${active?`<circle r="${size+12}" fill="currentColor" opacity=".09"/><circle r="${size+6}" stroke="currentColor" stroke-opacity=".33" fill="none" stroke-width="1.6"/>`:""}
          <circle class="am-point" r="${size}" stroke="white" stroke-width="${strong?3:2}" fill="currentColor"/>
          ${strong?sym(i.icon || t.icon,0,0,size*1.04):`<circle r="${size*.47}" fill="white"/>`}
          ${i.topics.length>1 && !active?`<circle cx="${size*.77}" cy="${-size*.69}" r="4.7" fill="${theme(i.topics[1]).color}" stroke="white" stroke-width="1.6"/>`:""}
          ${ctx.live && ["新增","移出"].includes(i.change)?
            `<g transform="translate(${-size*.85} ${-size*.85})">
               <circle r="10" fill="${i.change==="新增"?"#167e67":"#b45f28"}" stroke="#fff" stroke-width="2"/>
               <text fill="#fff" font-size="13" font-weight="700">${i.change==="新增"?"+":"−"}</text></g>`:""}
          <rect class="am-hit" x="${-labelWidth/2}" y="${bottom-11}" width="${labelWidth}" height="22" rx="6"
            fill="${active?"currentColor":"transparent"}"/>
          <text y="${bottom+.4}" font-size="${textSize}" font-weight="${strong?600:500}" fill="${active?"white":"#2c344c"}" class="${active?"":"am-name"}">${esc(caption)}</text>
        </g>`;
      });
      const edges=links.filter(l=>pos[l.from] && pos[l.to]);
      const active=l=>l.from===selected.id || l.to===selected.id;
      edges.sort((a,b)=>Number(active(a))-Number(active(b))).forEach(l=>{
        const [x,y]=pos[l.from], [u,v]=pos[l.to], on=active(l), past=l.type==="past";
        const c=items.find(i=>i.id===l.from), d=items.find(i=>i.id===l.to);
        const a=theme(c.topics[0]), b=theme(d.topics[0]);
        const color=past?"#b96b36":on?theme(selected.topics[0]).color:a===b?a.color:"#8896b7";
        const bend=ctx.live ? .045 : reduced ? 0 : (bends[l.from+"-"+l.to]||0);
        const mx=(x+u)/2+(y-v)*bend*2, my=(y+v)/2+(u-x)*bend*2;
        paths+=`<path d="M${x} ${y} Q${mx} ${my} ${u} ${v}" fill="none" stroke="${color}"
          stroke-width="${on?2:1.35}" opacity="${on ? .78 : past ? .57 : .37}" ${past?'stroke-dasharray="5 5"':""}/>`;
        if(!on) return;
        const len=l.label.length*11.6+13;
        for(const t of [.5,.36,.64,.25,.75]){
          const f=1-t, X=f*f*x+2*f*t*mx+t*t*u,Y=f*f*y+2*f*t*my+t*t*v;
          if(occupied.some(([x0,y0,x1,y1])=>x0<X+len/2+3 && x1>X-len/2-3 && y0<Y+11 && y1>Y-11)) continue;
          occupied.push([X-len/2,Y-10,X+len/2,Y+10]);
          badges+=`<g transform="translate(${X} ${Y})"><rect x="${-len/2}" y="-10" width="${len}" height="20" rx="6"
                stroke="${color}" stroke-opacity=".22" fill="white"/><text font-size="11.5" fill="${color}">${esc(l.label)}</text></g>`;
          break;
        }
      });
      svg.innerHTML=paper+paths+labels+badges+nodes;
      adjust();
    }
    function activate(target) {
      const g=target.closest("[data-node],[data-filter]");
      if(g?.dataset.node) choose(g.dataset.node);
      if(g?.dataset.filter) setFilter(g.dataset.filter);
    }
    svg.addEventListener("click",e=>{if(!wasDragged)activate(e.target);});
    svg.addEventListener("keydown",e=>{
      if(e.key==="Enter" || e.key===" "){e.preventDefault();activate(e.target);}
    });
    svg.addEventListener("pointerdown",e=>{
      wasDragged=false;
      if(zoom===1 || e.button!==0) return;
      drag={x:e.clientX,y:e.clientY,dx,dy,id:e.pointerId};
    });
    svg.addEventListener("pointermove",e=>{
      if(!drag || drag.id!==e.pointerId || !e.buttons) return;
      const x=drag.x-e.clientX, y=drag.y-e.clientY;
      if(!wasDragged && Math.hypot(x,y)<5) return;
      wasDragged=true;
      svg.setPointerCapture(e.pointerId);
      dx=drag.dx+x/zoom; dy=drag.dy+y/zoom; adjust();
    });
    const stop=()=>{drag=null;};
    svg.addEventListener("pointerup",stop);
    svg.addEventListener("pointercancel",stop);
    el.querySelector("[data-plus]").onclick=()=>{zoom=Math.min(2.5,zoom+.25);adjust();};
    el.querySelector("[data-minus]").onclick=()=>{zoom=Math.max(1,zoom-.25);adjust();};
    el.querySelector("[data-fit]").onclick=()=>{zoom=1;dx=dy=0;adjust();};
    const reset=el.querySelector("[data-reset]");
    if(reset)reset.onclick=()=>setFilter("");
    const observer=new ResizeObserver(draw);
    observer.observe(field);
    draw();
    return ()=>observer.disconnect();
  };
})();
