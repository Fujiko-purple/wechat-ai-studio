"""Isolated real /govern -> Manual -> runner -> investigation browser acceptance.

Synthetic data, a deterministic protocol model, fresh headless profiles and random
loopback servers only. No default configuration, user browser or external traffic.
The task is created by clicking the page; work_items are never seeded or injected.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
import time
import traceback
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent), str(ROOT / "tests" / "curator")]
from rework_browser import BrowserAcceptance, IsolatedServer
from rework_browser_fixture import seed_fixture, _merge_plan
from wxbot_studio.curator.manual import Manual
from wxbot_studio.curator.activity import Activity
from wxbot_studio.curator import view_store, views
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.curator.workspace import Journal, binding
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db
from test_agent_programs import CLASS_DEF, TEMPLATE_DEF
from test_govern_analysis_flow import program_step

TITLE = "页面治理任务：核对正式分类、模板、通用记录与知识重组（长名称用于窄屏自动换行与人工复核）"
CLASS_TITLE = "发布核对用途（治理任务浏览器合成）"
TEMPLATE_TITLE = "发布核对字段（治理任务浏览器合成）"
RECORD_TITLE = "页面生成的发布交接记录（治理任务浏览器合成）"
FOLLOWUP_RECORD_TITLE = "新模板批准后的后续交接记录（治理任务浏览器合成）"
REORG_TITLE = "页面生成的交接合并编辑稿（治理任务浏览器合成）"
READING_TITLE = "长文续读与来源分页验收材料（纯合成）"
READING_BODY = "合成阅读段落：核对完整字段、来源与明确版本，继续下一段。" * 280
READING_SOURCE = "合成群友补充：这段原话用于验证分页续读，不能把未读片段当作完整依据。" * 90


def tool(name, **args):
    return {"tool": name, "arguments": args}


def latest_tool_result(messages, name):
    """Read the exact prior tool observation seen by the protocol model."""
    marker=f'<untrusted_tool_result tool="{name}">'
    for message in reversed(messages):
        content=message.get("content","")
        if marker not in content:
            continue
        wrapped=content.split(marker,1)[1].split("</untrusted_tool_result>",1)[0]
        body=wrapped.split("<untrusted_chat_log>",1)[1].split("</untrusted_chat_log>",1)[0]
        return json.loads(body.strip())
    return None


def next_source_page(messages):
    previous=latest_tool_result(messages,"read_sources")
    if previous is not None:
        if not previous.get("more"):
            return {"done":True,"summary":"长文与关联来源已完整阅读；没有自动发布任何知识。"}
        if not isinstance(previous.get("next"),str):
            raise AssertionError("actual source continuation missing")
        return tool("read_sources",cursor=previous["next"],limit=1,chars=1800)
    return tool("read_sources",limit=1,chars=1800)


def model_script(fixture):
    definition = copy.deepcopy(CLASS_DEF)
    definition["name"] = CLASS_TITLE
    template = copy.deepcopy(TEMPLATE_DEF)
    template["name"] = TEMPLATE_TITLE
    plan = _merge_plan(fixture["accounts"]["a"], fixture["groups"]["a"],
                       fixture["entities"]["a1"], fixture["entities"]["a2"], REORG_TITLE, "核对重复交接内容")
    return [
        tool("read_classifications"), tool("read_field_templates"), tool("read_records"),
        tool("inspect", id=fixture["entities"]["a1"]),
        tool("inspect", id=fixture["entities"]["a2"]),
        tool("run_program", program="content.fingerprint", version="1.0.0", refs=["m1"], params={}, purpose="核对本批原话"),
        tool("propose_classification", definition=definition, rationale="按交接用途组织正式分类", evidence_msg_uids=["m1"]),
        tool("propose_field_template", definition=template, rationale="记录交接核对结构", evidence_msg_uids=["m1"]),
        tool("propose_record", mode="create", template_id=fixture["templates"]["a"], template_version=1,
             title=RECORD_TITLE, summary="根据本批原话整理的交接核对记录", values={"owner":"甲同学", "release_at":"2026-12-21T10:00:00+08:00", "verified":True, "status":"已核对"},
             rationale="保留已确认的交接核对内容", evidence_msg_uids=["m1"]),
        tool("propose_reorganization", title=REORG_TITLE, rationale=plan["rationale"], operations=plan["operations"], evidence_msg_uids=["m1"]),
        {"done":True,"summary":"已准备四类建议，等待人工逐项核对。"},
    ]


class ProtocolModel:
    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, messages):
        index = len(self.calls)
        self.calls.append(copy.deepcopy(messages))
        action = self.script[index] if index < len(self.script) else {"done":True,"summary":"检查完成"}
        if callable(action):action=action(messages)
        return {"content":json.dumps(action,ensure_ascii=False), "usage":{"total_tokens":100}}


def counts(path):
    with closing(db.connect(path, readonly=True)) as conn:
        return {table:conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in ("proposals", "objects", "semantic_classes", "field_templates", "reorg_changesets")}


def run_viewport(name, viewport, evidence_dir=None):
    report = {"viewport":name, "size":viewport, "checks":[], "success":False}
    server = browser = None
    with tempfile.TemporaryDirectory(prefix="govern-workbench-browser-") as tmp:
        root=Path(tmp)
        try:
            fixture=seed_fixture(root)
            with closing(db.connect(fixture["world_db"])) as conn:
                conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence','2026-12-20T08:00:00Z')",(fixture["entities"]["a1"],"syn-a-msg-1"))
                # Ordinary synthetic baseline only; never seed a reading receipt or task result.
                fixture["reading_object"]=repo.create_object(conn,"entity",fixture["groups"]["a"],
                    {"canonical_name":READING_TITLE,"entity_type":"procedure","domain":"合成验收",
                     "summary":"用于核对长文分段和完整阅读累计。","detail":READING_BODY})
                source_time=conn.execute("SELECT max(ts_ms) FROM messages WHERE group_scope_id=?",(fixture["groups"]["a"],)).fetchone()[0]+1
                conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,'text',?,?,'2026-12-20T08:00:00Z')",
                    ("syn-reading-source",fixture["groups"]["a"],"wxid_fixture_reading","合成核对成员",READING_SOURCE,source_time))
                for uid in ("syn-a-msg-1","syn-reading-source"):
                    conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,'evidence','2026-12-20T08:00:00Z')",(fixture["reading_object"],uid))
                conn.commit()
                # Initial synthetic baseline only, before any browser task or approval.
                with closing(db.connect(fixture["index_db"])) as index:
                    for item in indexer.list_objects(conn):
                        header,body=indexer.compose_object_text(item["object_type"],item)
                        indexer.write_object_chunks(index,object_id=item["object_id"],scope_id=item["scope_id"],header=header,body=body,source_version=item["source_version"])
            baseline=counts(fixture["world_db"])
            server=IsolatedServer(root,fixture)
            model=ProtocolModel(model_script(fixture))
            service=Manual(server.cfg,llm=model,spawn=lambda fn:fn())
            browser=BrowserAcceptance(root=root,fixture=fixture,server=server,evidence_dir=evidence_dir,timeout_ms=15000,channel=None)
            original_running=Activity.running
            original_request=service.request
            requests_in_flight=[]
            def diagnose_request(action,payload):
                record={"action":action,"started":time.monotonic(),"finished":False}
                requests_in_flight.append(record)
                try:
                    return original_request(action,payload)
                except Exception as exc:
                    report.setdefault("request_exceptions",[]).append({
                        "action":action,"type":type(exc).__name__,"traceback":traceback.format_exc()})
                    raise
                finally:
                    record.update(finished=True,elapsed_ms=int((time.monotonic()-record["started"])*1000))
            @contextmanager
            def diagnose_activity(activity,*args,**kwargs):
                try:
                    with original_running(activity,*args,**kwargs) as event:
                        yield event
                except Exception as exc:
                    # Synthetic fixture diagnostics only; product activity intentionally
                    # hides backend traces. Preserve the actual failure for this harness.
                    report.setdefault("backend_exceptions",[]).append({
                        "type":type(exc).__name__,"tool":kwargs.get("tool",""),
                        "traceback":traceback.format_exc(),
                    })
                    raise
            with patch("wxbot_studio.admin.routers.govern.Manual",lambda cfg:service), patch.object(Activity,"running",diagnose_activity), patch.object(service,"request",side_effect=diagnose_request):
                server.start()
                browser.open_browser()
                ctx,_=browser.new_isolated_context(viewport)
                page=ctx.new_page()
                errors=[]
                responses=[]
                page.on("pageerror",lambda err:errors.append(str(err)))
                def response(res):
                    if "/api/govern/" in res.url or "/api/reorg/" in res.url or res.url.endswith("/approve"):
                        try: responses.append({"action":res.url.rsplit("/",1)[-1],"status":res.status,"json":res.json()})
                        except Exception: pass
                page.on("response",response)
                def check(label, condition, detail=None):
                    report["checks"].append({"name":label,"passed":bool(condition),"detail":detail})
                    if not condition:raise AssertionError(label+": "+str(detail))
                def overflow():
                    return page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
                def screenshot(label):
                    if evidence_dir:
                        evidence_dir.mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=str(evidence_dir/(name+"-"+label+".png")),full_page=True)
                def scope(index):
                    if viewport[0]<700:
                        page.locator("#menu-toggle").click()
                    page.locator("#scope").select_option(str(index))
                def close():
                    page.locator("#gov-dialog [data-close]").first.click()
                def open_card(title):
                    page.get_by_role("button",name=title,exact=False).click()
                    page.locator("#gw-confirmed").wait_for()
                def latest(action):
                    return next(r["json"] for r in reversed(responses) if r["action"]==action and r["status"]==200)
                def current_detail():
                    ident=parse_qs(urlsplit(page.url).query)["run"][0]
                    return service.request("detail",{"account":fixture["accounts"]["a"],"room":fixture["groups"]["a"],"id":ident})
                # Real API enqueue with a controlled spawn queue: the page sees an
                # actual queued job, then a real detail poll, not an injected DTO.
                queued=[]
                queue_model=ProtocolModel([{"done":True,"summary":"排队验收已完成，执行记录仍可查看。"}])
                service.spawn=queued.append
                service.llm=queue_model
                page.goto(server.base_url+"/govern")
                page.locator("#gov-task").wait_for()
                page.locator("#gov-task").fill("验证排队任务的实时执行区，仅盘点，不形成知识变更。")
                page.locator("#gov-window").select_option("catalog")
                page.locator("#gov-model").select_option(index=1)
                page.locator("#gov-preview").click()
                page.locator("#gov-consent").check()
                page.locator("#gov-ok").click()
                page.wait_for_function("() => document.querySelector('#gov-outcome')?.textContent.includes('排队中')")
                queued_detail=current_detail()
                check("actual queued task automatically opens execution",queued_detail["status"]=="queued" and len(queued)==1 and page.locator("#gov-execution").evaluate("e=>e.open"))
                page.locator("#gov-execution > summary").click()
                check("operator can fold queued execution",not page.locator("#gov-execution").evaluate("e=>e.open"))
                with page.expect_response(lambda response:response.url.endswith("/api/govern/detail") and response.request.post_data_json.get("id")==queued_detail["id"],timeout=15000) as queued_poll:
                    page.wait_for_timeout(1500)
                check("real polling preserves the operator fold",queued_poll.value.status==200 and not page.locator("#gov-execution").evaluate("e=>e.open"))
                queued.pop(0)()
                page.wait_for_function("() => document.querySelector('#gov-outcome')?.textContent.includes('已完成')")
                check("queue completion keeps fold and shows real result",not page.locator("#gov-execution").evaluate("e=>e.open") and "排队验收已完成" in page.locator("#gov-conclusion").inner_text())
                check("queued task did not change formal knowledge",counts(fixture["world_db"])==baseline)
                service.spawn=lambda fn:fn()
                service.llm=model
                report["queue_model_calls"]=len(queue_model.calls)
                page.goto(server.base_url+"/govern")
                page.locator("#gov-task").wait_for()
                page.locator("#gov-task").fill(TITLE)
                page.locator("#gov-window").select_option("last")
                page.locator("#gov-model").select_option(index=1)
                page.locator("#gov-options > summary").click()
                page.locator("#gov-depth").select_option("extended")
                page.locator("#gov-screen").uncheck()
                page.locator("#gov-options > summary").click()
                check("folded options retain budget",page.locator("#gov-depth").input_value()=="extended")
                page.locator("#gov-preview").focus()
                page.keyboard.press("Tab")
                page.keyboard.press("Shift+Tab")
                check("keyboard focus is visible",page.locator("#gov-preview").evaluate("e=>{const s=getComputedStyle(e);return document.activeElement===e&&(s.outlineStyle!=='none'||s.boxShadow!=='none')}"))
                page.keyboard.press("Enter")
                page.locator("#gov-consent").wait_for()
                check("keyboard opens range confirmation",page.locator("#gov-dialog").evaluate("e=>e.open"))
                check("preview is read only",counts(fixture["world_db"])==baseline)
                page.locator("#gov-consent").check()
                page.locator("#gov-ok").click()
                page.wait_for_function("() => new URL(location.href).searchParams.has('run') && /已完成|失败|部分完成|已停止/.test(document.querySelector('#gov-outcome')?.textContent || '')")
                first_detail=current_detail()
                check("first real task completed",first_detail["status"]=="completed",first_detail.get("summary"))
                page.locator(".gw-card").first.wait_for()
                page.wait_for_function("() => document.querySelectorAll('.gw-card').length===4")
                detail=current_detail()
                run_id=detail["id"]
                url=server.base_url+"/govern?"+f"account={fixture['accounts']['a']}&room={fixture['groups']['a']}&run={run_id}"
                check("actual Manual runner investigation produces four work items",len(detail["work_items"])==4,detail.get("summary"))
                check("task preparation changes no formal data",counts(fixture["world_db"])==baseline)
                tool_events=[r for r in detail["events"] if r.get("tool")]
                check("real tools persisted and succeeded",all(r.get("status")=="ok" for r in tool_events),tool_events)
                check("model received real prior tool results",len(model.calls)>=11 and "read_field_templates" in str(model.calls[-1]),len(model.calls))
                check("desktop or narrow layout fits",overflow())
                screenshot("four-outcomes")
                check("execution starts collapsed",not page.locator("#gov-execution").evaluate("e=>e.open"))
                page.locator("#gov-execution > summary").click()
                check("one disclosure opens the actual execution timeline",page.locator("#gov-activity .ga-events").is_visible() and page.locator("#gov-activity .ga-toggle").count()==0)
                check("timeline retains every saved event in order",page.locator("#gov-activity [data-event]").evaluate_all("rows=>rows.map(r=>Number(r.dataset.event))")==[e["seq"] for e in detail["events"]])
                check("tool groups show real recorded tools",page.locator("#gov-activity .ga-tool-group").count()>0 and page.locator("#gov-activity [data-kind='tool']").count()==len(tool_events))
                check("recorded model is visible in the timeline","cn:deepseek-v4.1-flash" in page.locator("#gov-activity").inner_text())
                inspect_event=next(e for e in detail["events"] if e.get("tool")=="inspect")
                inspect_selector=f"#gov-activity [data-event='{inspect_event['seq']}']"
                page.locator(inspect_selector+" .ga-detail-toggle").click()
                page.locator(inspect_selector+" .ga-payload").wait_for(state="visible")
                check("actual tool payload loads only on detail request",latest("event")["event"]["seq"]==inspect_event["seq"])
                check("tool JSON is available but initially folded",page.locator(inspect_selector+" .ga-technical").count()==1 and not page.locator(inspect_selector+" .ga-technical").evaluate("e=>e.open"))
                check("expanded timeline fits viewport",overflow())
                check("program receipt is reachable",page.locator("#gov-program-receipts").is_visible())
                page.locator("#gov-execution > summary").click()

                # All four additional programs execute in another real page-created task.
                # The saved view is an ordinary synthetic baseline; no task result is injected.
                with closing(db.connect(fixture["world_db"])) as conn:
                    selected_scope=authorize(conn,fixture["accounts"]["a"],fixture["groups"]["a"])
                    saved=view_store.save(Journal(server.cfg.path("paths.world_db")),binding(conn,selected_scope),"",0,
                                          views.normalize({"name":"浏览器合成交接材料","match":{"any":["交接"]}}))
                a1,a3,a4=(fixture["entities"][k] for k in ("a1","a3","a4"))
                analysis_plan=_merge_plan(fixture["accounts"]["a"],fixture["groups"]["a"],a3,a4,"程序检查候选","核对候选变更")
                analysis_script=[
                    tool("inspect",id=a1),program_step("provenance.reconcile"),
                    tool("inspect_many",ids=[a1,a3]),
                    tool("test_view",match={"any":["交接"]},should_include=[a1],should_exclude=[a3]),program_step("rules.trial"),
                    tool("inspect_many",ids=[a3,a4]),
                    tool("propose_reorganization",title="程序检查候选",rationale="核对候选变更",operations=analysis_plan["operations"],evidence_msg_uids=["m1"]),program_step("changeset.verify"),
                    tool("read_view",**saved),
                    tool("test_retrieval",target=a1,view=saved,positives=["发布前交接清单如何核对","交接负责人是谁"],negatives=["今天吃什么"]),program_step("retrieval.compare",k=5),
                    tool("run_program",program="duplicates.analyze",version="1.0.0",purpose="核对原话重复",refs=["m1","m2"],params={}),
                    tool("run_program",program="longtext.align",version="1.0.0",purpose="对齐原话",refs=["m1","m2"],params={}),
                    {"done":True,"summary":"程序对照完成，结论仍需人工核对。"},
                ]
                analysis_model=ProtocolModel(analysis_script)
                service.llm=analysis_model
                program_before=counts(fixture["world_db"])
                page.goto(server.base_url+"/govern")
                page.locator("#gov-task").wait_for()
                page.locator("#gov-task").fill("核对七个注册程序的真实输入和限制")
                page.locator("#gov-window").select_option("last")
                page.locator("#gov-model").select_option(index=1)
                page.locator("#gov-options > summary").click()
                page.locator("#gov-depth").select_option("extended")
                page.locator("#gov-screen").uncheck()
                page.locator("#gov-preview").click()
                page.locator("#gov-consent").check()
                page.locator("#gov-ok").click()
                # This synchronous test worker performs six isolated child programs.
                # Measured completion crossed the ordinary 15s page timeout; give
                # only this explicit aggregate task a bounded 60s wait.
                page.wait_for_function("() => /已完成|失败|部分完成|已停止/.test(document.querySelector('#gov-outcome')?.textContent || '')",timeout=60000)
                analysis_detail=current_detail()
                check("actual analysis task completed",analysis_detail["status"]=="completed",analysis_detail.get("summary"))
                expected_programs={"provenance.reconcile","rules.trial","changeset.verify","retrieval.compare","duplicates.analyze","longtext.align"}
                program_items=analysis_detail["program_receipts"]["items"]
                check("six programs run through actual page task",{r["program"] for r in program_items}==expected_programs and all(r["state"]=="completed" for r in program_items),[{"program":r["program"],"state":r["state"]} for r in program_items])
                check("program task does not submit drafts",counts(fixture["world_db"])==program_before)
                page.locator("#gov-execution > summary").click()
                receipt_text=page.locator("#gov-program-receipts").inner_text()
                check("program receipts show label origin and limitations","模型拟定样本，不能作为独立质量验收" in receipt_text and "适用限制" in receipt_text)
                check("program receipt narrow layout fits",overflow())
                screenshot("program-receipts")
                report["analysis_model_calls"]=len(analysis_model.calls)
                page.goto(url);page.locator(".gw-card").first.wait_for()

                # A real source change after preview must produce 409 without losing review input.
                open_card(CLASS_TITLE)
                check("real original text shown", "发布前先核对交接清单" in page.locator("#gov-modal-content").inner_text())
                screenshot("classification-review")
                page.locator("#gw-positive").fill("发布前应核对哪些交接事项")
                page.locator("#gw-negative").fill("周末午餐安排不属于发布交接")
                page.locator("#gw-confirmed").check()
                with closing(db.connect(fixture["world_db"])) as conn:
                    original=conn.execute("SELECT content FROM messages WHERE msg_uid='syn-a-msg-1'").fetchone()[0]
                    conn.execute("UPDATE messages SET content=content||'并发修改' WHERE msg_uid='syn-a-msg-1'")
                    conn.commit()
                page.locator("#gw-submit").click()
                page.locator("#gw-error").wait_for(state="visible")
                check("409 retains human review input",page.locator("#gw-positive").input_value()=="发布前应核对哪些交接事项" and page.locator("#gw-negative").input_value()=="周末午餐安排不属于发布交接")
                check("409 blocks stale submission",page.locator("#gw-submit").is_disabled() and responses[-1]["status"]==409)
                with closing(db.connect(fixture["world_db"])) as conn:
                    conn.execute("UPDATE messages SET content=? WHERE msg_uid='syn-a-msg-1'",(original,));conn.commit()
                page.locator("#gw-retry").click()
                page.wait_for_function("() => document.querySelector('#gw-submit')?.textContent==='送审核'")
                check("repreview keeps examples",page.locator("#gw-positive").input_value()=="发布前应核对哪些交接事项")
                page.locator("#gw-submit").click()
                page.locator(".gw-receipt").wait_for()
                check("classification submits real pending",latest("work_submit").get("proposal_id") is not None)
                proposal_ids=[latest("work_submit")["proposal_id"]]
                close()
                for title in (TEMPLATE_TITLE,RECORD_TITLE):
                    open_card(title)
                    page.locator("#gw-confirmed").check()
                    page.locator("#gw-submit").click()
                    page.locator(".gw-receipt").wait_for()
                    check(title+" submits real pending",latest("work_submit").get("proposal_id") is not None)
                    proposal_ids.append(latest("work_submit")["proposal_id"])
                    close()
                after=counts(fixture["world_db"])
                check("three explicit submissions only",after["proposals"]==baseline["proposals"]+3 and after["objects"]==baseline["objects"] and after["semantic_classes"]==baseline["semantic_classes"] and after["field_templates"]==baseline["field_templates"],after)

                # Close a pending preview, switch A -> B -> A, then deliver the old result.
                held=[]
                page.route("**/api/govern/work_preview",lambda route:held.append(route))
                page.get_by_role("button",name=REORG_TITLE,exact=False).click()
                page.wait_for_function("() => document.querySelector('#gov-dialog')?.open")
                page.wait_for_timeout(80)
                check("preview request is in flight",len(held)==1)
                close();scope(1)
                page.locator("#gov-task").wait_for()
                scope(0)
                page.locator("#gov-task").wait_for()
                route=held.pop();response_body=route.fetch();route.fulfill(response=response_body)
                page.unroute("**/api/govern/work_preview")
                page.wait_for_timeout(80)
                check("A B A late response cannot reopen old preview",not page.locator("#gov-dialog").evaluate("e=>e.open") and page.locator(".gw-card").count()==0)
                page.goto(url)
                page.locator(".gw-card").first.wait_for()
                # A closed older request's 403 cannot revoke a freshly opened current preview.
                def hold_first(route):
                    if held:route.continue_()
                    else:held.append(route)
                page.route("**/api/govern/work_preview",hold_first)
                page.get_by_role("button",name=REORG_TITLE,exact=False).click()
                page.wait_for_timeout(80)
                close()
                page.get_by_role("button",name=CLASS_TITLE,exact=False).click()
                page.locator(".gw-receipt").wait_for()
                held.pop().fulfill(status=403,content_type="application/json",body=json.dumps({"error":"旧预览请求已无权限"}))
                page.unroute("**/api/govern/work_preview")
                page.wait_for_timeout(80)
                check("late old 403 cannot revoke current preview",page.locator("#govern").count()==1 and page.locator(".gw-receipt").is_visible())
                close()

                # Old operations remain reachable through native details and real dialogs.
                more="#gov-tools-small" if viewport[0]<700 else "#gov-tools"
                legacy=[("#gov-progress-small" if viewport[0]<700 else "#gov-coverage","增量进度"),
                        ("#gov-tools-small [data-overlaps]" if viewport[0]<700 else "#gov-overlaps","重复与同源"),
                        ("#gov-archive-small" if viewport[0]<700 else "#gov-archive","归档知识"),
                        ("#gov-day-small" if viewport[0]<700 else "#gov-day","成员近况")]
                for selector,label in legacy:
                    page.locator(more+" > summary").click()
                    page.locator(selector).click()
                    page.wait_for_function("() => document.querySelector('#gov-dialog')?.open")
                    check("legacy mode opens: "+label,page.locator("#gov-dialog").evaluate("e=>e.open"))
                    close()
                    check("tools menu closes after "+label,not page.locator(more).evaluate("el=>el.open"))
                open_card(REORG_TITLE)
                check("reorg is a candidate before handoff",counts(fixture["world_db"])["reorg_changesets"]==baseline["reorg_changesets"])
                page.locator("#gw-confirmed").check()
                page.locator("#gw-submit").click()
                page.wait_for_url("**/reorganize?**")
                query=parse_qs(urlsplit(page.url).query)
                receipt=service.request("detail",{"account":fixture["accounts"]["a"],"room":fixture["groups"]["a"],"id":run_id})["work_items"][-1]["receipt"]
                check("accurate account group draft handoff",query.get("account")==[str(fixture["accounts"]["a"])] and query.get("room")==[str(fixture["groups"]["a"])] and query.get("draft")==[str(receipt["draft_id"])],query)
                page.wait_for_function("() => document.querySelector('#reorg-draft-id')?.value || document.querySelector('#reorg-draft')?.value")
                check("exact saved draft actually loaded",page.locator("#reorg-draft-id").input_value()==str(receipt["draft_id"]) and json.loads(page.locator("#reorg-plan").input_value())["title"]==REORG_TITLE)
                check("saving reorg creates draft without pending",counts(fixture["world_db"])["proposals"]==baseline["proposals"]+3 and counts(fixture["world_db"])["reorg_changesets"]==baseline["reorg_changesets"]+1)
                check("reorg narrow layout fits",overflow())
                screenshot("reorg-handoff")
                reorg_url=page.url
                page.locator("#reorg-return-task").click()
                page.locator(".gw-card").first.wait_for()
                check("workspace returns to original task",parse_qs(urlsplit(page.url).query).get("run")==[run_id])
                def approve(pid):
                    page.goto(server.base_url+"/inbox/"+str(pid))
                    page.locator("#inbox-approve").click()
                    page.locator("#review-note").fill("合成页面人工核对通过")
                    with page.expect_response(lambda r:r.url.endswith("/inbox/"+str(pid)+"/approve")) as pending:
                        page.locator("#review-submit").click()
                    with closing(db.connect(fixture["world_db"],readonly=True)) as conn:
                        review_status=conn.execute("SELECT review_status FROM proposals WHERE id=?",(pid,)).fetchone()[0]
                    check("real inbox approval "+str(pid),pending.value.status==200 and review_status=="approved",review_status)
                for pid in proposal_ids:approve(pid)
                page.goto(url);page.locator(".gw-card").first.wait_for()
                check("task reads real approved states",[i["status"] for i in current_detail()["work_items"]][:3]==["approved"]*3)
                with closing(db.connect(fixture["world_db"],readonly=True)) as conn:
                    template_id=next(row["template_id"] for row in conn.execute("SELECT template_id,definition_json FROM field_template_versions WHERE version=1") if json.loads(row["definition_json"])["name"]==TEMPLATE_TITLE)
                followup_model=ProtocolModel([
                    tool("read_field_templates",template_id=template_id),
                    tool("propose_record",mode="create",template_id=template_id,template_version=1,
                         title=FOLLOWUP_RECORD_TITLE,summary="新模板经人工批准后，通过后续任务正式读取并准备记录。",
                         values={"owner":"甲同学","verified":True,"status":"已核对"},
                         rationale="明确使用已批准的新模板",evidence_msg_uids=["m1"]),
                    {"done":True,"summary":"已读取批准后的模板并形成后续记录工作稿。"},
                ])
                service.llm=followup_model
                page.locator("#gov-continue").click()
                page.locator("#gov-task").fill("使用刚批准的发布核对字段模板整理后续记录")
                page.locator("#gov-preview").click()
                page.locator("#gov-consent").check()
                page.locator("#gov-ok").click()
                page.get_by_role("button",name=FOLLOWUP_RECORD_TITLE,exact=False).wait_for()
                followup=current_detail()
                check("followup task keeps original parent",followup["parent"]==run_id and followup["id"]!=run_id)
                check("followup shows the previous task without another click",
                      page.locator("#gov-previous .gov-prior").count()==1 and
                      TITLE in page.locator("#gov-previous .gov-prior").inner_text())
                check("date range does not expand followup composer",
                      page.locator("#gov-editor").bounding_box()["height"]<=108 and
                      not page.locator("#gov-dates").is_visible())
                check("followup reads newly approved template",len(followup_model.calls)==3 and TEMPLATE_TITLE in str(followup_model.calls[-1]))
                check("followup remains a draft before human submit",len(followup["work_items"])==1 and not followup["work_items"][0].get("receipt"))
                open_card(FOLLOWUP_RECORD_TITLE)
                check("followup record values are visible without JSON","记录内容" in page.locator("#gov-modal-content").inner_text() and "甲同学" in page.locator("#gov-modal-content").inner_text())
                page.locator("#gw-confirmed").check()
                page.locator("#gw-submit").click()
                page.locator(".gw-receipt").wait_for()
                followup_pid=latest("work_submit")["proposal_id"]
                close();approve(followup_pid)
                with closing(db.connect(fixture["world_db"],readonly=True)) as conn:
                    created=conn.execute("SELECT r.template_id,r.template_version,o.status FROM records r JOIN objects o ON o.id=r.object_id WHERE r.title=?",(FOLLOWUP_RECORD_TITLE,)).fetchone()
                check("approved followup record binds exact new template",tuple(created)==(template_id,1,"active"),list(created) if created else None)
                page.goto(server.base_url+"/govern?"+f"account={fixture['accounts']['a']}&room={fixture['groups']['a']}&run={followup['id']}")
                page.locator(".gw-card").first.wait_for()
                screenshot("new-template-followup")
                report["followup_model_calls"]=len(followup_model.calls)
                page.goto(reorg_url)
                page.wait_for_function("() => !!document.querySelector('#reorg-draft-id')?.value")
                page.locator("#reorg-preview").click()
                page.wait_for_function("() => document.querySelector('#reorg-submit')?.disabled===false")
                page.locator("#reorg-save").click()
                page.wait_for_function("() => document.querySelector('#reorg-submit')?.disabled===false && Number(document.querySelector('#reorg-revision')?.value)>1")
                page.locator("#reorg-submit").click()
                page.locator("#reorg-preview-summary [data-review-link]").wait_for()
                reorg_pid=latest("submit_draft")["proposal_id"]
                approve(reorg_pid)
                page.goto(url);page.locator(".gw-card").first.wait_for()
                check("task reads applied reorganization",current_detail()["work_items"][-1]["status"]=="applied",current_detail()["work_items"][-1].get("receipt"))
                screenshot("approved-outcomes")
                page.get_by_role("button",name=REORG_TITLE,exact=False).click()
                page.locator(".gw-receipt .btn-primary").wait_for()
                check("applied reorg primary action is accurate review detail",page.locator(".gw-receipt .btn-primary").get_attribute("href")=="/inbox/"+str(reorg_pid) and page.locator(".gw-receipt a[href^='/reorganize']").count()==0)
                page.locator(".gw-receipt .btn-primary").click()
                page.wait_for_url("**/inbox/"+str(reorg_pid))
                review_text=page.locator("body").inner_text()
                check("applied reorg primary link opens actual approval detail","应用知识重组" in review_text and "已批准" in review_text and "提案 #"+str(reorg_pid) in review_text and page.locator("#inbox-approve").count()==0)
                page.go_back()
                page.locator(".gw-card").first.wait_for()
                check("approval detail returns to original governance task",parse_qs(urlsplit(page.url).query).get("run")==[run_id] and current_detail()["work_items"][-1]["status"]=="applied")
                # Explicit source authorization remains off by default and shows original text.
                page.goto(server.base_url+"/govern")
                page.locator("#gov-task").wait_for()
                page.locator("#gov-task").fill("仅核对已有关联来源")
                page.locator("#gov-window").select_option("catalog")
                page.locator("#gov-model").select_option(index=1)
                page.locator("#gov-options > summary").click()
                check("catalog source authorization defaults off",not page.locator("#gov-catalog-sources").is_checked())
                page.locator("#gov-catalog-sources").check()
                page.locator("#gov-preview").click()
                page.locator("#gov-consent").wait_for()
                source_preview=latest("preview")["catalog_sources"]
                shown=page.locator("#gov-modal-content .gw-section blockquote p").all_text_contents()
                with closing(db.connect(fixture["world_db"],readonly=True)) as conn:
                    expected_excerpts=[conn.execute("SELECT content FROM messages WHERE msg_uid=?",(row["uid"],)).fetchone()[0][row["offset"]:row["end"]]
                                       for row in source_preview["messages"]]
                check("catalog preview shows exact original excerpts and the fixed range","本次固定范围" in page.locator("#gov-modal-content").inner_text() and shown==expected_excerpts and len(shown)>0 and source_preview.get("paging") is True)
                close()

                # A new page-created task reads long object fields and every source page.
                # The model can only continue from actual returned cursors; the page
                # cannot grant completion or fabricate a server reading receipt.
                reading_id=fixture["reading_object"]
                reading_model=ProtocolModel([
                    tool("inspect",id=reading_id),
                    *[tool("read_material",kind="object",id=reading_id,field="detail",offset=offset,limit=1800)
                      for offset in range(0,len(READING_BODY),1800)],
                    *[next_source_page]*12,
                ])
                service.llm=reading_model
                reading_baseline=counts(fixture["world_db"])
                page.goto(server.base_url+f"/govern?account={fixture['accounts']['a']}&room={fixture['groups']['a']}")
                page.locator("#gov-task").wait_for()
                page.locator("#gov-window").select_option("catalog")
                page.locator("#gov-add").click()
                page.locator("#gov-modal-content input[type='search']").fill(READING_TITLE)
                page.get_by_role("button",name=READING_TITLE,exact=False).click()
                page.locator("#gov-ref").wait_for(state="visible")
                check("long reading uses the page-selected object",READING_TITLE in page.locator("#gov-ref").inner_text())
                page.locator("#gov-task").fill("完整阅读引用知识的所有字段，并分页核对本次关联原话；只阅读，不自动发布。")
                page.locator("#gov-model").select_option(index=1)
                page.locator("#gov-options > summary").click()
                page.locator("#gov-depth").select_option("extended")
                page.locator("#gov-catalog-sources").check()
                page.locator("#gov-preview").click()
                page.locator("#gov-consent").wait_for()
                preview=latest("preview")
                check("page source preview binds a pageable fixed range",preview["catalog_sources"].get("paging") is True and preview["catalog_sources"]["total"]==2 and preview["catalog_sources"].get("object")==reading_id)
                check("source preview is only an excerpt",sum(len(r["text"]) for r in preview["catalog_sources"]["messages"]) < len(READING_SOURCE))
                page.locator("#gov-consent").check()
                page.locator("#gov-ok").click()
                page.wait_for_function("() => new URL(location.href).searchParams.has('run') && /已完成|失败|部分完成|已停止/.test(document.querySelector('#gov-outcome')?.textContent || '')",timeout=60000)
                reading_detail=current_detail()
                check("real long reading task completes",reading_detail["status"]=="completed",reading_detail.get("summary"))
                objects=reading_detail.get("reading_progress",{}).get("objects",[])
                read_object=next((r for r in objects if r["kind"]=="object" and r["id"]==reading_id),{})
                check("all long fields really delivered before complete",read_object.get("complete") is True and read_object["covered_chars"]==read_object["total_chars"] and read_object["total_chars"]>5000,read_object)
                source_progress=reading_detail.get("source_progress",{})
                check("source ledger covers full originals not preview",source_progress.get("read")==2 and source_progress.get("partial")==0 and source_progress.get("remaining")==0 and source_progress.get("processed")==0,source_progress)
                reading_progress=reading_detail["reading_progress"]
                meter=page.locator("#gov-meter").inner_text()
                check("paged catalogue shows coverage immediately",page.locator("#gov-info").evaluate("e=>e.open") and page.locator("#gov-meter").is_visible())
                check("paged catalogue meter uses exact reading DTO",f"已读材料 {reading_progress['complete_objects']} / {reading_progress['total_objects']}" in meter and f"已读来源 {source_progress['read']} / {source_progress['readable']}" in meter)
                check("paged catalogue meter does not claim incremental checks","完整检查" not in meter and "选中" not in meter)
                check("source cursor actually used across multiple tool calls",sum(e.get("tool")=="read_sources" for e in reading_detail["events"])>=3 and any('"cursor"' in message["content"] for call in reading_model.calls for message in call if message["role"]=="assistant"))
                check("reading alone leaves formal data unchanged",counts(fixture["world_db"])==reading_baseline)
                page.locator("#gov-execution > summary").click()
                page.locator(".ga-reading > summary").click()
                page.locator(".ga-source-progress > summary").click()
                check("real reading DTO reaches the page",READING_TITLE in page.locator(".ga-reading").inner_text() and "1 / 1 份已读完" in page.locator(".ga-reading").inner_text())
                check("real source DTO keeps read and proposed evidence distinct","2 / 2 条已读完" in page.locator(".ga-source-progress").inner_text() and "已作为建议依据" in page.locator(".ga-source-progress").inner_text())
                check("long reading progress fits viewport",overflow())
                screenshot("long-reading-sources")
                report["reading_model_calls"]=len(reading_model.calls)

                page.goto(url);page.locator(".gw-card").first.wait_for()
                # Current authorization revocation clears both task and modal content.
                with closing(db.connect(fixture["world_db"])) as conn:
                    conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",(fixture["accounts"]["a"],fixture["groups"]["a"]));conn.commit()
                page.get_by_role("button",name=CLASS_TITLE,exact=False).click()
                page.get_by_text("当前访问权限已变化",exact=False).wait_for()
                check("revocation clears sensitive task and modal",page.locator(".gw-card").count()==0 and page.locator("#gov-modal-content").inner_text()=="")
                check("no browser JS errors",not errors,errors)
                check("zero external browser requests",not browser.external_attempts,browser.external_attempts)
                if evidence_dir:
                    evidence_dir.mkdir(parents=True,exist_ok=True)
                    page.screenshot(path=str(evidence_dir/(name+"-completed.png")),full_page=True)
                report["model_calls"]=len(model.calls)
                report["success"]=True
        except Exception as exc:
            report["error"]=str(exc)
            report["traceback"]=traceback.format_exc()
            report["responses"]=responses[-6:] if "responses" in locals() else []
            report["page_errors"]=errors if "errors" in locals() else []
            report["request_activity"]=[dict(row,elapsed_ms=int((time.monotonic()-row["started"])*1000) if not row["finished"] else row["elapsed_ms"])
                for row in requests_in_flight] if "requests_in_flight" in locals() else []
            report["thread_stacks"]={str(ident):"".join(traceback.format_stack(frame)) for ident,frame in sys._current_frames().items()}
            if evidence_dir:
                evidence_dir.mkdir(parents=True,exist_ok=True)
                (evidence_dir/(name+"-failure-before-cleanup.json")).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
            if browser and browser.context and evidence_dir:
                evidence_dir.mkdir(parents=True,exist_ok=True)
                for context in browser._isolated_contexts:
                    if context.pages:context.pages[-1].screenshot(path=str(evidence_dir/(name+"-failed.png")),full_page=True)
        finally:
            report["browser_cleanup"]=browser.close_browser() if browser else {"ok":True}
            waiting=time.monotonic()
            while "requests_in_flight" in locals() and any(not row["finished"] for row in requests_in_flight) and time.monotonic()-waiting<60:
                time.sleep(.1)
            report["own_request_drain_ms"]=int((time.monotonic()-waiting)*1000)
            report["own_requests_finished"]=not any(not row["finished"] for row in requests_in_flight) if "requests_in_flight" in locals() else True
            report["request_timings"]=[{k:row.get(k) for k in ("action","finished","elapsed_ms")} for row in requests_in_flight] if "requests_in_flight" in locals() else []
            report["server_cleanup"]=server.stop() if server else {"ok":True}
            if evidence_dir:
                # Preserve a failed attempt even if Windows delays releasing a
                # synthetic database and TemporaryDirectory cleanup then fails.
                evidence_dir.mkdir(parents=True,exist_ok=True)
                (evidence_dir/(name+"-attempt.json")).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    report["temporary_cleanup"]=not root.exists()
    report["success"]=report["success"] and report["browser_cleanup"]["ok"] and report["server_cleanup"]["ok"] and report["temporary_cleanup"] and report["own_requests_finished"]
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report")
    parser.add_argument("--evidence-dir")
    parser.add_argument("--viewport",choices=("desktop","narrow","both"),default="both")
    args=parser.parse_args()
    results=[run_viewport(name,size,Path(args.evidence_dir) if args.evidence_dir else None)
             for name,size in (("desktop",(1280,900)),("narrow",(375,812))) if args.viewport in ("both",name)]
    result={"success":all(r["success"] for r in results),"protocol_model":True,"real_model_tested":False,"results":results}
    rendered=json.dumps(result,ensure_ascii=False,indent=2)
    if args.report:Path(args.report).write_text(rendered,encoding="utf-8")
    print(json.dumps({"success":result["success"],"report":args.report,"results":[{"viewport":r["viewport"],"success":r["success"],"checks":len(r["checks"]),"error":r.get("error"),"cleanup":r["temporary_cleanup"] and r["browser_cleanup"]["ok"] and r["server_cleanup"]["ok"]} for r in results]},ensure_ascii=False,indent=2))
    return 0 if result["success"] else 1


if __name__=="__main__":
    raise SystemExit(main())
