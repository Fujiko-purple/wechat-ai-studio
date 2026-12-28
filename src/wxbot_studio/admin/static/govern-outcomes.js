// Derive examples only from the accepted, versioned memberships in this task.
// Shared membership does not establish a direct link between knowledge objects.
(() => {
  "use strict";

  function indexOfReport(job) {
    const rows = job.findings?.find(f => f.discovery)?.discovery?.rows;
    const groups = new Map(), overlaps = [];
    if (job.status!=="completed" || !Array.isArray(rows)) return {groups, overlaps};
    for (const [index, draft] of (job.classes || []).entries()) {
      if (draft.method!=="discovery" || !draft.name || !draft.member_versions) continue;
      groups.set(draft.name, {index, draft, examples:[]});
    }
    for (const row of rows) {
      if (!Number.isSafeInteger(row.id) || !Number.isSafeInteger(row.version) ||
          !row.title || !Array.isArray(row.accepted)) continue;
      const matches=[];
      for (const name of new Set(row.accepted)) {
        const group = groups.get(name);
        if (!group || group.draft.member_versions[row.id]!==row.version) continue;
        group.examples.push(row.title);
        matches.push(group);
      }
      if (matches.length>1) overlaps.push({title:row.title, matches});
    }
    return {groups, overlaps};
  }

  window.createGovernOutcomes = ({host, esc, icon, num}) => {
    const outputs = document.getElementById("gov-outputs");
    let signature = "";
    function clear() {
      signature = "";
      host.hidden=true;
      host.replaceChildren();
    }
    function reset() {
      clear();
      outputs.querySelectorAll(".go-examples").forEach(node=>node.remove());
    }

    function rowHtml({title, matches}) {
      const topics = matches.map(({index, draft}) => `<button type="button"
        data-type="classes" data-index="${index}" aria-controls="gov-inspector"
        aria-label="查看分类草案 ${esc(draft.name)}">${esc(draft.name)}</button>`);
      return `<li><b>${esc(title)}</b>${icon("lineage")}<div>${topics.join("")}</div></li>`;
    }
    function render(job) {
      const {groups, overlaps} = indexOfReport(job);
      // Existing buttons own inspector state. Add a preview without replacing the button.
      const cards=outputs.querySelectorAll('.gov-card[data-type="classes"]');
      for (const card of cards) {
        const index=Number(card.dataset.index), draft=job.classes?.[index];
        const group=groups.get(draft?.name);
        let preview=card.querySelector(".go-examples");
        if (!group || group.index!==index || !group.examples.length) {
          preview?.remove();
          continue;
        }
        if (!preview) {
          preview=document.createElement("span");
          preview.className="go-examples";
          card.querySelector("div").append(preview);
        }
        const names=group.examples;
        const summary=(names.length>3 ? "例如 " : "")+names.slice(0,3).join("、");
        if (preview.textContent!==summary) preview.textContent=summary;
      }
      if (!overlaps.length) return clear();
      const key = JSON.stringify([job.id,overlaps.map(x=>[x.title,x.matches.map(g=>[g.index,g.draft.name])])]);
      if (key===signature) return;
      signature=key;
      host.hidden=false;
      host.innerHTML=`<h3>跨主题的知识 <small>${num(overlaps.length)} 条</small></h3>
        <ul class="go-overlap"></ul><button type="button" class="go-more text-link"></button>`;
      const list=host.querySelector(".go-overlap"), more=host.querySelector(".go-more");
      function show(start, size) {
        const batch=overlaps.slice(start,start+size);
        if (!start) list.replaceChildren();
        list.insertAdjacentHTML("beforeend",batch.map(rowHtml).join(""));
        const next=start+batch.length, remaining=overlaps.length-next;
        more.hidden=overlaps.length<=2;
        more.textContent=remaining ? "再看 "+num(Math.min(8,remaining))+" 条" : "收起";
        more.onclick=()=>{
          show(remaining ? next : 0, remaining ? 8 : 2);
          list.children[remaining ? next : 0].querySelector("button").focus();
        };
      }
      show(0,2);
    }
    return {render, reset};
  };
})();
