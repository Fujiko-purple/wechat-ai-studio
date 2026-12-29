"""Explicit, synthetic component layout check; not application end-to-end acceptance.

Fresh headless Chromium, no application/config/database, all page network blocked.
Optional screenshots must be placed in a caller-selected evidence directory.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/wxbot_studio/admin/static"

SHELL = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<style>
*{box-sizing:border-box}body{margin:0;background:#f5f6fb;color:#29324a;font:14px/1.65 "Microsoft YaHei UI",sans-serif;--ink:#29324a;--secondary:#546078;--muted:#798399;--action:#6251cc;--line:#e1e5f0}
main{width:min(940px,calc(100% - 28px));margin:28px auto}h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:0 0 10px}p{margin:6px 0 14px}small{color:var(--muted)}
button{font:inherit;color:inherit;cursor:pointer;border:0;background:transparent}button:focus-visible,summary:focus-visible{outline:2px solid #6251cc;outline-offset:3px}
.task{background:white;border:1px solid var(--line);border-radius:14px;padding:22px;margin-top:20px}.task>p{color:var(--secondary)}.status{color:#486ab5;font-size:12px}
#gov-execution{border:1px solid var(--line);border-radius:10px;background:#fafbfe}#gov-execution>summary{padding:11px 15px;cursor:pointer;font-weight:600}#gov-activity{margin:0 15px 12px}
.icon{fill:none;stroke:currentColor;stroke-width:1.5;vertical-align:middle}
@media(max-width:500px){main{margin:15px auto;width:calc(100% - 20px)}.task{padding:13px;margin-top:13px}#gov-activity{margin-inline:9px}.task>p{font-size:13px}}
</style><main><h1>知识管家</h1><small>合成资料 · 发布流程与来源核对</small><section class="task"><h2>核对交接规则的完整内容</h2>
<p>先把长文与来源读完整，找出更正和重复，再准备分类建议。 <span class="status">正在执行</span></p>
<details id="gov-execution" open><summary>执行过程</summary><div id="gov-activity" hidden></div></details></section></main></html>"""

BOOT = r"""() => {
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const event=(seq,kind,round,extra={})=>({seq,batch:1,round,kind,at:'2026-12-27T01:00:00Z',elapsed_ms:420,status:'ok',has_detail:true,summary:'',...extra});
  const reading={complete_objects:0,total_objects:1,objects:[{kind:'object',id:17,name:'发布交接规则与回滚说明',version:4,covered_chars:3600,total_chars:16000,complete:false,status:'partial',fields:[{field:'detail',length:15800,read_chars:3400,complete:false,next_offset:3400},{field:'summary',length:200,read_chars:200,complete:true,next_offset:null}]}]};
  const sources={discovered:46,readable:42,read:9,partial:1,remaining:33,processed:0,read_chars:2600,total_chars:14000,more:true,status:'valid',excluded:{robot:3,redacted:1}};
  const events=[
    event(1,'context',0,{label:'确认本次资料范围',summary:'只读取本次已确认的交接资料及关联来源。'}),
    event(2,'model',1,{label:'分析本批材料',intent:'先读完交接规则，再对照群友原话核对版本和更正。',summary:'请求读取长文',model:'cn:deepseek-v4.1-flash',usage:{input:2100,output:130,total:2230},
      thought:'本次核对包含长文和两条更正。\n当前只读到第一段，后面可能有不同版本。',thought_ttl_ms:600000}),
    event(3,'tool',1,{label:'阅读知识正文',subject:'发布交接规则 · 第一段',tool:'read_material',summary:'已读取前 1,800 字，材料尚未读完整。'}),
    event(4,'tool',1,{label:'阅读知识正文',subject:'发布交接规则 · 第二段',tool:'read_material',summary:'累计读取 3,600 字，继续核对剩余字段。'}),
    event(5,'model',2,{label:'核对关联来源',intent:'查阅同一范围内的原话，区分确认、更正与转述。',model:'cn:deepseek-v4.1-flash'}),
    event(6,'tool',2,{label:'读取关联原话',subject:'当前来源页 · 含一条长消息的片段',tool:'read_sources',summary:'已完整读取 9 条，另有 1 条只读到部分。'}),
    event(7,'tool',2,{label:'继续阅读原文',subject:'发布交接规则 · 第三段',tool:'read_material',status:'running',at:new Date().toISOString(),summary:'正在读取本次范围内的后续片段。'})
  ];
  window.fixture={id:'synthetic-ui-run',status:'running',model:'fixture',events,reading_progress:reading,source_progress:sources,budget:{calls:28,tokens:200000,seconds:600,total_tokens:500000,total_seconds:1800}};
  window.payloadCalls=0;
  window.timeline=createGovernActivity({host:document.getElementById('gov-activity'),esc,num:n=>Number(n).toLocaleString('zh-CN'),timezone:()=> 'Asia/Shanghai',
    icon:n=>`<svg class="icon" aria-hidden="true" viewBox="0 0 20 20"><path d="${n==='down'?'M4 7l6 6 6-6':n==='next'?'M7 4l6 6-6 6':n==='book'?'M3 4h6l1 2 1-2h6v13h-6l-1 1-1-1H3Z':n==='bot'?'M4 6h12v10H4ZM10 6V3M7 10v3m6-3v3':'M4 5h12M4 10h12M4 15h8'}"/></svg>`,
    onError:()=>false,material:async()=>({ref:'m1',text:'合成原话'}),
    load:async(id,seq)=>{window.payloadCalls++;return {event:{seq},input:{id:17,offset:0,limit:1800},output:{material:{kind:'object',id:17,name:'发布交接规则与回滚说明',version:4},field:'detail',offset:0,end:1800,length:15800,next_offset:1800,text:'【合成原文】交接前核对负责人、发布清单和回滚步骤。后续更正应保留出处。\n'.repeat(15)},truncated:false};}});
  timeline.render(fixture);
}"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright

    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=[
            "--no-first-run", "--disable-extensions", "--disable-component-update",
            "--disable-background-networking", "--disable-sync", "--disable-default-apps",
            "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server",
        ])
        try:
            for label, width, height in [("desktop", 1280, 900), ("narrow", 375, 812)]:
                context = browser.new_context(viewport={"width": width, "height": height},
                                              locale="zh-CN", service_workers="block", accept_downloads=False)
                blocked = []
                context.route("**/*", lambda route: (blocked.append(route.request.url), route.abort()))
                errors = []
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                checks = []

                def check(name, condition):
                    checks.append({"name": name, "ok": bool(condition)})
                    if not condition:
                        raise AssertionError(name)

                try:
                    page.set_content(SHELL)
                    page.add_style_tag(path=str(STATIC / "govern-activity.css"))
                    page.add_script_tag(path=str(STATIC / "govern-activity.js"))
                    page.evaluate(BOOT)
                    check("compact grouped tools", page.locator(".ga-tool-group").count() == 2)
                    check("no repeated overall fold", page.locator(".ga-toggle").count() == 0)
                    check("payloads lazy", page.evaluate("payloadCalls") == 0)
                    heading = page.locator('[data-event="3"] .ga-event-heading')
                    row = page.locator('[data-event="3"] .ga-detail-toggle')
                    mark = row.locator(".ga-toggle-mark .icon").last
                    check("no persistent arrow at the end", row.locator(".ga-event-end .icon").count() == 0)
                    check("icon before hover", not mark.is_visible())
                    row.hover()
                    check("hover exposes left disclosure", mark.is_visible())
                    page.mouse.move(0, 0)
                    note = page.locator(".ga-thought")
                    check("only the supplied model note exists", note.count() == 1)
                    note.locator("summary").focus()
                    page.keyboard.press("Enter")
                    check("keyboard opens note", note.evaluate("e=>e.open") and
                          "不同版本" in note.locator(".ga-note-body").inner_text())
                    page.evaluate("fixture.events[1].thought_ttl_ms=450000;timeline.render(fixture)")
                    check("poll preserves note", note.evaluate("e=>e.open"))
                    page.keyboard.press("Space")
                    check("note collapses independently", not note.evaluate("e=>e.open") and page.evaluate("payloadCalls") == 0)
                    check("article text is inside the receipt button", "发布交接规则" in row.inner_text())
                    check("one line or two compact mobile lines", heading.evaluate(
                        "el => el.clientHeight <= parseFloat(getComputedStyle(el).lineHeight) * "
                        "(innerWidth > 500 ? 1 : 2) + 1"))
                    check("reading and source details start collapsed", not page.locator(".ga-reading").evaluate("e=>e.open") and not page.locator(".ga-source-progress").evaluate("e=>e.open"))
                    if args.screenshots:
                        args.screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(args.screenshots / (label + "-timeline.png")), full_page=True)
                    page.locator(".ga-reading > summary").click()
                    page.locator(".ga-source-progress > summary").click()
                    check("incomplete reading visible", "尚未读完" in page.locator(".ga-reading").inner_text())
                    check("source counts distinct", "9 / 42" in page.locator(".ga-source-progress").inner_text())
                    if args.screenshots:
                        args.screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(args.screenshots / (label + "-coverage-expanded.png")), full_page=True)
                    row.focus()
                    page.keyboard.press("Enter")
                    page.locator('[data-event="3"] .ga-payload').wait_for(state="visible")
                    check("expanded icon points up", mark.is_visible() and mark.evaluate(
                        "el=>getComputedStyle(el).transform.startsWith('matrix(-1')"))
                    check("keyboard focus remains on opened row", row.evaluate("el=>document.activeElement===el"))
                    check("readable result first", "合成原文" in page.locator('[data-event="3"] .ga-payload').inner_text())
                    check("technical json folded", not page.locator('.ga-technical').evaluate("e=>e.open"))
                    page.keyboard.press("Space")
                    page.locator('[data-event="3"] .ga-payload').wait_for(state="hidden")
                    heading.click()
                    check("tap the label to reopen the same receipt",
                          row.get_attribute("aria-expanded") == "true" and page.evaluate("payloadCalls") == 1)
                    check("no horizontal overflow", page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                    page.locator('[data-filter="error"]').click()
                    check("empty errors truthful", page.locator(".ga-empty").is_visible())
                    check("locate finds actual step", page.evaluate("timeline.locate(3)"))
                    check("locate opens ancestry", page.locator('[data-event="3"]').is_visible())
                    check("no fabricated step", not page.evaluate("timeline.locate(99)"))
                    page.evaluate("delete fixture.events[1].thought;timeline.render(fixture)")
                    check("expired note removed", note.count() == 0)
                    check("no external requests or errors", not blocked and not errors)
                    results.append({"viewport": label, "checks": checks})
                finally:
                    context.close()
        finally:
            browser.close()
    print(json.dumps({"ok": True, "component_only": True, "checks": sum(len(r["checks"]) for r in results), "results": results}, ensure_ascii=False))


if __name__ == "__main__":
    main()
