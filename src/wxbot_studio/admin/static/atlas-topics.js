/* One placement per item in the overview. A topic focus includes secondary memberships too. */
(() => {
  "use strict";

  // A common family of isometric marks, chosen by position rather than topic name.
  const slab = (x, y, w, h) => `<g transform="translate(${x} ${y})">
    <path class="at-mid" d="M-${w} 0 0 ${w/2}v${h}L-${w} ${h}Z"/>
    <path class="at-deep" d="M${w} 0 0 ${w/2}v${h}L${w} ${h}Z"/>
    <path class="at-lit" d="M-${w} 0 0 -${w/2} ${w} 0 0 ${w/2}Z"/>
    <path fill="none" stroke="#fff" stroke-opacity=".72" d="m-${w} 0 ${w} ${w/2} ${w} -${w/2}"/>
  </g>`;
  const marks = [
    `${slab(65,50,36,6)}${slab(65,39,36,6)}${slab(65,28,36,6)}
     <path fill="none" stroke="white" stroke-linecap="round" stroke-width="2.4"
       d="m51 27 15-7m-9 10 15-7m-9 10 10-5"/>
     <path class="at-mid" d="m74 31 6-3 13 6v13l-3-4-3 6V37Z"/>`,
    `${slab(63,20,17,28)}${slab(42,40,17,18)}${slab(84,36,17,22)}${slab(63,56,17,12)}
     <path fill="none" stroke="white" stroke-linecap="round" stroke-width="2"
       d="m57 20 6-3 6 3-6 3Z m-20 20 5 2.5 5-2.5 M84 36l5-2.5 M58 56l5 2.5 5-2.5"/>`,
    `<path class="at-deep" d="M30 40v12a34 17 0 0 0 68 0V40Z"/>
     <path class="at-mid" d="M30 40v12c0 8 13 15 28 17V57Z"/>
     <ellipse cx="64" cy="40" rx="34" ry="17" class="at-lit"/>
     <ellipse cx="64" cy="40" rx="29" ry="14" fill="none" stroke="white" opacity=".85"/>
     <path class="at-deep" d="M44 28v11a20 10 0 0 0 40 0V28Z"/>
     <path class="at-mid" d="M44 28v11c0 5 7 8 15 10V38Z"/>
     <ellipse cx="64" cy="28" rx="20" ry="10" class="at-lit"/>
     <ellipse cx="64" cy="28" rx="10" ry="5" fill="white"/>
     <path d="M25 41c-6 9 2 20 21 24m57-17c7-8 3-15-8-20" fill="none"
       stroke="white" stroke-linecap="round" stroke-width="1.5"/>`,
    `<g transform="rotate(-17 53 43)">
       <rect x="30" y="17" width="39" height="49" rx="5" class="at-soft"/>
       <rect x="36" y="23" width="26" height="3" rx="1.5" fill="white"/></g>
     <rect x="42" y="12" width="40" height="53" rx="5" class="at-mid"/>
     <path d="M50 20h22m-22 7h13" stroke="white" stroke-width="2.4" stroke-linecap="round"/>
     <g transform="rotate(17 75 47)">
       <rect x="55" y="20" width="39" height="51" rx="5" class="at-deep"/>
       <rect x="55" y="18" width="39" height="50" rx="5" class="at-lit"/>
       <rect x="61" y="25" width="27" height="18" rx="3" fill="white"/>
       <path class="at-mid" d="m62 41 7-9 6 6 4-5 8 8Z"/><circle class="at-soft" cx="81" cy="29" r="2"/>
       <path d="M63 50h22m-22 6h14" stroke="white" stroke-width="2.5" stroke-linecap="round"/>
     </g>`
  ];
  const artwork = i => `<svg class="at-art" viewBox="0 0 124 84" aria-hidden="true">
    <ellipse cx="64" cy="67" rx="42" ry="6" class="at-mid" opacity=".12"/>
    ${marks[i % marks.length]}
    <path d="m21 13 2 6 6 2-6 2-2 6-2-6-6-2 6-2Zm81 4 1.4 4.6L108 23l-4.6 1.4L102 29l-1.4-4.6L96 23l4.6-1.4Z" fill="#fff"/>
    <circle cx="108" cy="50" r="2.7" class="at-soft"/><circle cx="17" cy="53" r="2" class="at-lit"/>
  </svg>`;
  const overlap = `<svg class="at-overlap" viewBox="0 0 20 16" aria-hidden="true">
    <circle cx="7" cy="8" r="5.6" fill="currentColor" opacity=".32"/>
    <circle cx="13" cy="8" r="5.6" fill="none" stroke="currentColor" stroke-width="1.7"/>
  </svg>`;

  function renderLiveTopics(el, ctx) {
    const {items, selected, filter, choose, setFilter, esc, icon, snapshot, jump} = ctx;
    const catalog = snapshot.catalog || [];
    const current = catalog.find(topic => topic.id === filter);
    const listed = catalog.filter(topic => topic.count > 0).sort((a,b)=>b.count-a.count);
    const focused = snapshot.focus;
    const title = focused ? `「${focused.title}」的关联` : current?.name || snapshot.name;
    const tally = focused ? `本页 ${items.length - 1} / 共 ${focused.neighbors} 条关联` : `本页 ${items.length} / 共 ${snapshot.total} 条`;
    const topicName = id => catalog.find(t=>t.id===id)?.name || snapshot.topics.find(t=>t.id===id)?.name;
    const chip = id => `<span class="al-chip" data-tone="${esc(id)}">${esc(topicName(id))}</span>`;
    const pathSide = list => `<span>${list.map(chip).join("")}</span>`;
    const paths = snapshot.structure?.paths || [];
    const byId = new Map(items.map(item=>[item.id,item]));
    const examples = new Map();
    for(const link of snapshot.links) {
      const left=byId.get(link.from),right=byId.get(link.to);
      if(!left?.within || !right?.within) continue;
      const key=[left.kind,link.label,right.kind].join("/");
      if(!examples.has(key)) examples.set(key,{left,right,label:link.label});
    }
    const sample = ({left,right,label}) => `<button type="button" class="al-path al-example"
      data-jump="map" data-for="${esc(left.id)}">
      <span>${esc(left.title)}</span><b>${esc(label)} ${icon("arrow")}</b><span>${esc(right.title)}</span>${icon("next")}
    </button>`;
    const directory = rows=>`<div class="al-topics">${rows.map(topic=>`
      <button type="button" class="al-topic-card" data-topic="${esc(topic.id)}" data-tone="${esc(topic.id)}"
        title="${esc(topic.description || topic.name)}">
        <span class="al-topic-heading"><b>${esc(topic.name)}</b>
          <span>${topic.overlap?`<small>${topic.overlap} 条跨主题</small>`:""}${topic.count} 条 ${icon("next")}</span>
        </span>
        <span class="al-topic-bar" aria-hidden="true"><i></i></span>
      </button>`).join("")}</div>`;
    // Keep a large catalog from pushing all examples below the fold.
    const overview = !filter && !focused && listed.length ? `
      ${directory(listed.slice(0,8))}
      ${listed.length>8 ? `<details class="al-more"><summary>还有 ${listed.length-8} 个主题</summary>${directory(listed.slice(8))}</details>`:""}
      ${paths.length || examples.size ? `<section class="al-paths" aria-label="已有知识间的直接关系">
        ${examples.size?`<div class="al-list-heading"><h3>本页关系举例</h3><span>选一对查看关联</span></div>
          ${[...examples.values()].slice(0,3).map(sample).join("")}`:""}
        ${paths.length?`<details class="al-counts" ${examples.size?"":"open"}>
          <summary>跨主题关系统计 · ${snapshot.structure.pathTotal>paths.length?"数量最多的 "+paths.length+" 组":paths.length+" 组"}</summary>
          <div class="al-path al-path-key"><span>起点所属主题</span><b>条目关系</b><span>终点所属主题</span><small>数量</small></div>
          ${paths.map(path=>`<div class="al-path">${pathSide(path.left)}
            <b>${esc(path.label)} ${icon("arrow")}</b>${pathSide(path.right)}<small>${path.count} 对</small></div>`).join("")}
          </details>`:""}
        </section>`:""}` : "";
    el.innerHTML = `<div class="al-browser">
      <div class="al-browser-heading"><div><h2>${esc(title)}</h2>
        ${current?.description && !focused ? `<p>${esc(current.description)}</p>` : ""}</div>
        ${filter && !focused ? '<button type="button" data-topic="" class="al-link">全部主题</button>' : ""}</div>
      ${overview}
      <div class="al-list-heading"><h3>${focused ? "当前知识与关联条目" : filter ? "主题中的知识" : "知识条目"}</h3><span>${tally}</span></div>
      <div class="al-knowledge-list">
        ${items.map(item => `<div class="al-entry">
          <button type="button" class="al-knowledge-row" data-item="${esc(item.id)}" aria-pressed="${item.id === selected.id}">
            <span class="al-row-title"><b>${esc(item.title)}</b>
              <span class="al-row-type">${esc(item.kind)}${item.change?" · "+esc(item.change):""}</span>
              ${item.parent ? `<span class="al-row-parent">所属资料 · ${esc(item.parent.title)}</span>` : ""}
            </span>
            <span class="al-assigned">${item.topics.map(chip).join("")}</span>
          </button>
          <div class="al-row-actions">
            <button type="button" data-jump="map" data-for="${esc(item.id)}" aria-label="查看${esc(item.title)}的关联">${icon("constellation")}${item.degree} 关联</button>
            <button type="button" data-jump="flow" data-for="${esc(item.id)}" aria-label="查看${esc(item.title)}的来源">${icon("trace")}${item.sourceTotal ? item.sourceTotal+" 原话":"缺原话"}</button>
          </div>
        </div>`).join("")}
      </div>
    </div>`;
    for (const bar of el.querySelectorAll(".al-topic-card")) {
      const topic=catalog.find(t=>t.id===bar.dataset.topic);
      bar.querySelector("i").style.width = 100*topic.count/listed[0].count+"%";
    }
    el.onclick = event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.hasAttribute("data-item")) choose(button.dataset.item);
      if (button.hasAttribute("data-topic")) setFilter(button.dataset.topic);
      if (button.hasAttribute("data-jump")) jump(button.dataset.for,button.dataset.jump);
    };
    return () => { el.onclick = null; };
  }

  window.renderAtlasTopics = function(el, ctx) {
    if (ctx.live) return renderLiveTopics(el, ctx);
    const {topics, items, selected, filter, choose, setFilter, icon, esc} = ctx;
    const root = document.createElement("div");
    const lookup = new Map(topics.map((topic, i) => [topic.id, i]));
    const active = lookup.get(filter);
    const focused = active !== undefined;
    const groups = topics.map(() => ({main:[], extra:[]}));
    const belongs = items.map((item, index) => {
      const indexes = [...new Set(item.topics.map(key => lookup.get(key)).filter(i => i !== undefined))];
      indexes.forEach((id, order) => groups[id][order ? "extra" : "main"].push(index));
      return indexes;
    });

    function chip(i, primary) {
      const name = esc(topics[i].name);
      const label = (ctx.live ? "匹配视图" : primary ? "主归属为" : "也收录于") + name + "，查看该主题";
      return `<button class="at-chip" type="button" data-at-filter="${i}" data-at-color="${i}"
        title="${label}" aria-label="${label}">${overlap}<span>${name}</span></button>`;
    }

    function entry(index, zone) {
      const item = items[index];
      const marked = item.id === selected?.id;
      const other = belongs[index].filter(i => i !== zone);
      const primary = belongs[index][0];
      const tags = other.map(i => chip(i, primary === i)).join("");
      const meta = focused ? `<span class="at-meta">${esc(item.kind)} · ${esc(item.status)} · ${item.sourceTotal ?? item.sources.length} 条来源</span>` : "";
      const title = esc(item.title);
      const status = esc(item.status);
      return `<div class="at-row${marked ? " at-picked" : ""}" data-at-row="${index}">
        <button type="button" class="at-entry" data-at-item="${index}" aria-pressed="${marked}"
          aria-label="${title}，${esc(item.kind)}，${status}" title="${title} · ${status}">
          <span class="at-dot" aria-hidden="true"></span>
          <span class="at-copy"><span class="at-title">${title}</span>${meta}</span>
          ${ctx.live && item.change ? `<span class="al-delta" data-change="${esc(item.change)}">${esc(item.change)}</span>` : ""}
          ${!focused && !tags ? `<span class="at-kind">${esc(item.kind)}</span>` : ""}
        </button>
        ${tags ? `<span class="at-tags">${tags}</span>` : ""}
      </div>`;
    }

    function section(topic, i) {
      const group = groups[i], shown = focused ? [...group.main, ...group.extra] : group.main;
      const total = group.main.length + group.extra.length;
      const main = group.main.length;
      const tally = ctx.live ? `本页 ${total} 条匹配 · 主列 ${main} 条` : `本区 ${main} 条${group.extra.length ? " · 其他主题共享 " + group.extra.length + " 条" : ""}`;
      const label = focused ? "返回全部主题" : `查看${esc(topic.name)}的全部 ${total} 条知识`;
      const glyph = /^[a-z0-9-]+$/i.test(topic.icon) ? topic.icon : "stack";
      return `<section class="at-zone" data-at-zone="${i}" data-at-color="${i}" aria-label="${esc(topic.name)}">
        <button type="button" class="at-banner" data-at-filter="${focused ? -1 : i}" aria-label="${label}" title="${label}">
          <span class="at-heading">${icon(glyph)}<b>${esc(topic.name)}</b><span class="at-count">${total}</span>${focused ? "" : icon("next")}</span>
          <span class="at-caption">${tally}</span>
          ${focused ? `<span class="at-return">${icon("back")} 返回全部主题</span>` : ""}
          ${artwork(i)}
        </button>
        ${focused && topic.description ? `<p class="at-desc">${esc(topic.description)}</p>` : ""}
        <div class="at-entries">
          ${shown.map(index => entry(index, i)).join("") ||
            `<p class="at-none">${total ? "点主题名查看同时收录的知识" : "暂无匹配知识"}</p>`}
        </div>
      </section>`;
    }

    root.className = "at-topics" + (focused ? " at-focused" : "");
    root.innerHTML = `<div class="at-zones">${topics.map((topic, i) => !focused || i === active ? section(topic, i) : "").join("")}</div>
      <p class="at-tip">${overlap}${focused ? "点彩色标签可切换到关联主题" : "每条知识只列一次。点击彩色标签可在其他主题中查看同一条知识。"}</p>`;
    for (const node of root.querySelectorAll("[data-at-color]")) {
      const {color, tint} = topics[Number(node.dataset.atColor)];
      if (/^#[0-9a-f]{6}$/i.test(color)) node.style.setProperty("--at-color", color);
      if (/^#[0-9a-f]{6}$/i.test(tint)) node.style.setProperty("--at-tint", tint);
    }
    const zones = [...root.querySelectorAll("[data-at-zone]")];
    const rows = [...root.querySelectorAll("[data-at-row]")];
    const selectedIndex = items.findIndex(item => item.id === selected?.id);
    function highlight(row) {
      const index = row ? Number(row.dataset.atRow) : selectedIndex;
      const related = belongs[index] || [];
      for (const zone of zones) {
        const i = Number(zone.dataset.atZone);
        zone.classList.toggle("at-related", related.includes(i));
      }
    }
    highlight();
    // This render owns the listeners, even if the shell replaces the entire scene.
    const listeners = [];
    function listen(node, type, handler) {
      node.addEventListener(type, handler);
      listeners.push(() => node.removeEventListener(type, handler));
    }
    for (const row of rows) {
      listen(row, "pointerenter", () => highlight(row));
      listen(row, "pointerleave", () => highlight(root.querySelector(".at-row:focus-within")));
      listen(row, "focusin", () => highlight(row));
      listen(row, "focusout", () => highlight());
    }
    listen(root, "click", event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.hasAttribute("data-at-item")) choose(items[Number(button.dataset.atItem)].id);
      else if (button.hasAttribute("data-at-filter")) {
        const row = button.closest("[data-at-row]");
        const item = row ? items[Number(row.dataset.atRow)] : undefined;
        setFilter(topics[Number(button.dataset.atFilter)]?.id || "", item?.id);
      }
    });
    el.replaceChildren(root);
    return () => listeners.forEach(remove => remove());
  };
})();
