"""R8 --scenario classification: ordinary template and class controls in a real browser.

Run only via tools/eval/rework_browser.py --scenario classification. Every viewport
gets its own synthetic temp root/server/browser context. This module never launches
Chromium, never imports Playwright, never reads real config and never writes real DBs.
Operations use visible names and ordinary controls on /records only; no advanced JSON,
version number or internal id is typed by the scenario.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import traceback
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from rework_browser_fixture import (
        CLASS_A1_NAME, CLASS_A2_NAME, CLASS_B1_NAME, ENTITY_A1_NAME, ENTITY_A2_NAME,
        GROUP_A_NAME, GROUP_B_NAME, PENDING_TEMPLATE_NAME, RECORD_A1_TITLE,
        RECORD_A2_TITLE, RECORD_B1_TITLE, TEMPLATE_A_NAME, TEMPLATE_B_NAME,
    )
except ImportError:  # pragma: no cover
    from .rework_browser_fixture import (  # type: ignore
        CLASS_A1_NAME, CLASS_A2_NAME, CLASS_B1_NAME, ENTITY_A1_NAME, ENTITY_A2_NAME,
        GROUP_A_NAME, GROUP_B_NAME, PENDING_TEMPLATE_NAME, RECORD_A1_TITLE,
        RECORD_A2_TITLE, RECORD_B1_TITLE, TEMPLATE_A_NAME, TEMPLATE_B_NAME,
    )

SCENARIO_NAME = "classification"
TEMPLATE_NEW_FIELD = "review_note"
TEMPLATE_FIELD_LABEL = "复核说明"
TEMPLATE_OWNER_LABEL = "交接负责人"
TEMPLATE_DESCRIPTION = "记录发布前交接、责任人、复核说明与回滚检查项（合成修订）。"
TEMPLATE_RATIONALE = "新增复核说明字段并补充负责人标签，交人工审核（合成）。"

MERGED_NAME = "发布交接与回滚（合并修订·合成）"
MERGED_DEF = "回答发布前交接、回滚演练、灰度观察与责任人安排（合成修订）。"
MERGED_IN = "研发发布前的交接、回滚、演练与灰度观察记录（合成修订）"
MERGED_OUT = "日常值班排班、读书计划与客服回访（合成修订）"
MERGED_ALIASES = ["上线交接", "回滚清单", "合并交接"]
MERGED_TERMS = ["交接", "回滚", "灰度"]
MERGED_ANY = ["交接", "回滚", "灰度"]
MERGED_NONE = ["排班", "书单"]
MERGE_RATIONALE = "按普通控件调整合并后的目标定义并直接纳入、排除核对对象，交人工审核（合成）。"

OFFICIAL_TABLES = (
    "objects", "entities", "records", "links", "object_sources", "aliases",
    "field_templates", "field_template_versions", "semantic_classes",
    "semantic_class_versions", "classification_lineage", "classification_settings",
)

BOOT_JS = (
    "() => { const s=document.getElementById('records-scope'); const n=s?.selectedOptions[0];"
    " const l=document.getElementById('record-list'); return !!(s&&!s.disabled&&s.options.length&&n"
    " &&!n.textContent.includes('正在加载')&&l&&!l.textContent.includes('正在加载记录')); }"
)
ACTIVE_JS = (
    "() => { const a=document.activeElement; if(!a) return null; const s=getComputedStyle(a);"
    " const r=a.getBoundingClientRect(); return {id:a.id||'', tag:a.tagName, text:(a.innerText||'').trim().slice(0,100),"
    " outlineStyle:s.outlineStyle, outlineWidth:s.outlineWidth, boxShadow:s.boxShadow,"
    " inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
)
OVERFLOW_JS = r"""
() => {
  const de=document.documentElement, b=document.body, vw=de.clientWidth, bad=[];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('dialog:not([open])') || el.closest('[hidden]') || el.id==='skip') continue;
    const cs=getComputedStyle(el); if(cs.display==='none'||cs.visibility==='hidden'||cs.position==='fixed') continue;
    const r=el.getBoundingClientRect(); if(r.width<=0) continue;
    if(r.right>vw+1 || r.left<-1) {
      let p=el.parentElement, ok=false;
      while(p&&p!==b){const ps=getComputedStyle(p);
        if((ps.overflowX==='auto'||ps.overflowX==='scroll'||ps.overflowX==='hidden')&&p.scrollWidth>=p.clientWidth){ok=true;break;}
        p=p.parentElement;}
      if(!ok) bad.push({tag:el.tagName.toLowerCase(),id:el.id||'',cls:String(el.className||'').slice(0,50),right:Math.round(r.right)});
    }
  }
  return {vw, dw:de.scrollWidth, bw:b.scrollWidth, bad:bad.slice(0,10)};
}
"""


class ScenarioFailure(AssertionError):
    def __init__(self, check_id: str, message: str, evidence: Any = None, *, recorded: bool = False):
        super().__init__(check_id + ": " + message)
        self.check_id = check_id
        self.message = message
        self.evidence = evidence
        self.recorded = recorded


def _short(value: Any, limit: int = 600) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit - 1] + "…"
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        text = repr(value)
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    try:
        return json.loads(text)
    except Exception:
        return text


def _focus_ok(info: dict[str, Any] | None) -> bool:
    if not isinstance(info, dict):
        return False
    raw = str(info.get("outlineWidth") or "0").lower().replace("px", "").strip()
    try:
        width = float(raw) > 0
    except ValueError:
        width = False
    outline = str(info.get("outlineStyle") or "none").lower() != "none" and width
    shadow = str(info.get("boxShadow") or "none").strip().lower() not in ("", "none")
    return bool(info.get("inViewport")) and (outline or shadow)


def _is_local(url: str, port: int) -> bool:
    try:
        u = urlsplit(str(url or ""))
        return u.scheme.lower() in ("http", "https") and (u.hostname or "").lower() == "127.0.0.1" and int(u.port or 0) == int(port)
    except (ValueError, TypeError):
        return False


def _rows(path: str | Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=8)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _json(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _shot(evidence_dir: Path | None, page: Any, viewport_name: str, step: str) -> str | None:
    if evidence_dir is None or page is None:
        return None
    try:
        target = Path(evidence_dir)
        target.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", "classification-" + step)[:80]
        path = target / (name + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return None



def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int],
                          fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]] | None = None,
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Operate ordinary template and classification controls for ONE isolated viewport."""
    started = time.monotonic()
    world = fixture["world_db"]
    port = int(acc.server.port)
    vp_w, vp_h = int(viewport[0]), int(viewport[1])
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    acct_a = int(fixture["accounts"]["a"])
    group_a, group_b = int(fixture["groups"]["a"]), int(fixture["groups"]["b"])
    class_a1, class_a2 = int(fixture["classes"]["a1"]), int(fixture["classes"]["a2"])
    class_b1 = int(fixture["classes"]["b1"])
    template_a, template_b = int(fixture["templates"]["a"]), int(fixture["templates"]["b"])
    entity_include = int(fixture["entities"]["a1"])
    entity_exclude = int(fixture["entities"]["a2"])
    nl = chr(10)
    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None
    failure_detail: dict[str, Any] | None = None
    baseline_official: dict[str, list[dict[str, Any]]] = {}
    baseline_props: list[dict[str, Any]] = []

    def record(cid: str, ok: Any, evidence: Any = "") -> bool:
        good = bool(ok)
        checks.append({"id": cid, "ok": good, "evidence": _short(evidence, 650)})
        if not good:
            failures.append({"check": cid, "evidence": _short(evidence, 650)})
        return good

    def require(cid: str, ok: Any, message: str = "", evidence: Any = "") -> None:
        ev = evidence if evidence not in (None, "") else (message or cid)
        if not record(cid, ok, ev):
            raise ScenarioFailure(cid, message or "状态与预期不符", ev, recorded=True)
    def active() -> dict[str, Any] | None:
        return page.evaluate(ACTIVE_JS)

    def wait_until(fn: Callable[[], Any], what: str, cid: str) -> Any:
        deadline = time.monotonic() + timeout_s
        last: Any = None
        while time.monotonic() < deadline:
            try:
                got = fn()
                if got:
                    return got
                last = got
            except Exception as exc:
                last = exc
            try:
                page.wait_for_timeout(50)
            except Exception:
                time.sleep(0.05)
        raise ScenarioFailure(cid, "等待超时：" + what, {"what": what, "last": _short(last, 250)})

    def tab_until(selector: str, limit_presses: int, cid: str) -> dict[str, Any]:
        for _ in range(limit_presses):
            page.keyboard.press("Tab")
            hit = page.evaluate("(s)=>{const a=document.activeElement; return !!(a&&a.matches&&a.matches(s));}", selector)
            if hit:
                return active() or {}
        raise ScenarioFailure(cid, "Tab 未到达控件", {"selector": selector, "active": _short(active(), 200)})

    def options_of(selector: str) -> list[dict[str, str]]:
        return page.locator(selector).evaluate(
            "el => Array.from(el.options || []).map(o => ({value:String(o.value), text:String(o.textContent||'')}))")

    def selected_text(selector: str) -> str:
        return page.locator(selector).evaluate(
            "el => {const o=el.options&&el.options[el.selectedIndex]; return o?String(o.textContent||''):'';}")

    def select_by_name(selector: str, name: str, cid: str) -> dict[str, str]:
        opts = options_of(selector)
        matches = [o for o in opts if name in o["text"]]
        require(cid + ".option_by_name", len(matches) == 1, "按可见名称应唯一定位选项：" + name,
                {"selector": selector, "name": name, "matches": matches[:3]})
        opt = matches[0]
        try:
            page.locator(selector).select_option(label=opt["text"])
        except Exception as exc:
            raise ScenarioFailure(cid + ".select", type(exc).__name__ + ": " + str(exc)[:160], {"label": opt["text"]})
        require(cid + ".bound", page.locator(selector).input_value() == opt["value"],
                "按名称选择后应绑定对应选项", {"text": opt["text"], "value": page.locator(selector).input_value()})
        return opt

    def choose_source(name: str, cid: str) -> None:
        labels = page.locator("#merge-sources label")
        picked = labels.filter(has_text=name)
        require(cid + ".source", picked.count() == 1, "按可见名称应唯一定位来源分类：" + name,
                {"labels": labels.all_inner_texts()[:6]})
        box = picked.first.locator("input[data-merge-source]")
        box.check()
        require(cid + ".checked", box.is_checked(), "来源分类复选框应已真实勾选")
    def statuses(suffix: str) -> list[int]:
        return [int(r.get("status") or 0) for r in (logs.responses if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def bodies(suffix: str) -> list[Any]:
        return [r.get("body") for r in (logs.requests if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def last_body(suffix: str) -> Any:
        got = bodies(suffix)
        return got[-1] if got else None

    def overflow(cid: str) -> None:
        m = page.evaluate(OVERFLOW_JS) or {}
        require(cid, int(m.get("vw") or 0) == vp_w and int(m.get("dw") or 0) <= vp_w + 1
                and int(m.get("bw") or 0) <= vp_w + 1 and not (m.get("bad") or []),
                "当前尺寸不得出现横向溢出", m)

    def official_snapshot() -> dict[str, list[dict[str, Any]]]:
        snap: dict[str, list[dict[str, Any]]] = {}
        for table in OFFICIAL_TABLES:
            try:
                snap[table] = _rows(world, 'SELECT * FROM "' + table + '" ORDER BY rowid')
            except sqlite3.OperationalError:
                snap[table] = sorted(_rows(world, 'SELECT * FROM "' + table + '"'), key=repr)
        return snap

    def proposals() -> list[dict[str, Any]]:
        return _rows(world, "SELECT * FROM proposals ORDER BY id")

    def official_unchanged(cid: str, message: str) -> None:
        now = official_snapshot()
        changed = [t for t in OFFICIAL_TABLES if now.get(t) != baseline_official.get(t)]
        dig = {t: hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12]
               for t, rows in now.items()}
        require(cid, not changed, message, {"changed": changed, "digests": dig})
    def detail(message: str) -> dict[str, Any]:
        out: dict[str, Any] = {"step": step, "message": _short(message, 700)}
        if page is not None:
            try:
                out["url"] = page.url
            except Exception:
                pass
            for key, sel, is_value in (
                ("flash", "#records-flash", False),
                ("template_result", "#template-preview-result", False),
                ("merge_result", "#merge-result", False),
                ("template_json", "#template-definition", True),
                ("merge_json", "#merge-definition", True),
            ):
                try:
                    loc = page.locator(sel).first
                    out[key] = _short(loc.input_value(timeout=500) if is_value else loc.inner_text(timeout=500), 700)
                except Exception:
                    pass
            try:
                out["active"] = active()
            except Exception:
                pass
            try:
                out["body"] = _short(page.locator("body").inner_text(timeout=1200), 1800)
            except Exception:
                pass
            shot = _shot(evidence_dir, page, viewport_name, step)
            if shot:
                out["screenshot"] = shot
        if logs is not None:
            out["page_errors"] = list(logs.page_errors)[:4]
            out["console_errors"] = list(logs.console_errors)[:4]
            out["failed_requests"] = list(logs.failed_requests)[:4]
            out["responses"] = [{"path": r.get("path"), "status": r.get("status")} for r in list(logs.responses)[-14:]]
        return out

    try:
        step = "fixture_baseline"
        baseline_official = official_snapshot()
        baseline_props = proposals()
        baseline_ids = {int(r["id"]) for r in baseline_props}
        baseline_pending = [r for r in baseline_props if r.get("review_status") == "pending"]
        tpl_heads = _rows(world, "SELECT template_id,head_version FROM field_templates ORDER BY template_id")
        cls_heads = _rows(world, "SELECT class_id,head_version FROM semantic_classes ORDER BY class_id")
        require("classification.fixture.baseline_seed",
                len(baseline_pending) == 1
                and PENDING_TEMPLATE_NAME in str(baseline_pending[0].get("payload_json") or "")
                and len(tpl_heads) == 2 and all(int(r["head_version"]) == 1 for r in tpl_heads)
                and len(cls_heads) == 3 and all(int(r["head_version"]) == 1 for r in cls_heads)
                and len(_rows(world, "SELECT 1 FROM field_template_versions")) == 2
                and len(_rows(world, "SELECT 1 FROM semantic_class_versions")) == 3,
                "每视口应取得未修改基线：2 模板 v1、3 分类 v1、1 条夹具待审模板",
                {"template_heads": tpl_heads, "class_heads": cls_heads, "pending": [r["id"] for r in baseline_pending]})

        step = "isolated_context"
        ctx, ws_guarded = acc.new_isolated_context((vp_w, vp_h))
        require("classification.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("classification.context.websocket_guard_installed", bool(ws_guarded),
                "route_web_socket 守卫不可用，无法证明非本端口 WebSocket 被阻止")
        page, logs = acc._new_page((vp_w, vp_h), context=ctx)
        resp = page.goto(acc.server.base_url + "/records", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("classification.boot.http_200", resp is not None and int(resp.status) == 200, "字段与记录页应返回 HTTP 200")
        wait_until(lambda: page.evaluate(BOOT_JS), "records page boot", "classification.boot.dom_ready")
        require("classification.boot.default_scope_group_a",
                GROUP_A_NAME in page.locator("#records-scope option:checked").inner_text()
                and len(options_of("#records-scope")) >= 3,
                "默认范围应为合成 A 群并列出授权范围")
        rl_text = page.locator("#record-list").inner_text()
        require("classification.boot.group_a_records_only",
                RECORD_A1_TITLE in rl_text and RECORD_A2_TITLE in rl_text and RECORD_B1_TITLE not in rl_text,
                "A 群记录列表应只显示本群基线记录")
        overflow("classification.boot.no_horizontal_overflow")

        step = "keyboard_focus"
        page.keyboard.press("Tab")
        first = active() or {}
        require("classification.keyboard.first_tab_skip_link",
                first.get("id") == "skip" and str(first.get("tag") or "").upper() == "A" and _focus_ok(first),
                "首次 Tab 应聚焦跳到正文链接并显示可见焦点", first)
        scope_focus = tab_until("#records-scope", 160, "classification.keyboard.scope_focus")
        require("classification.keyboard.scope_focus_visible", _focus_ok(scope_focus),
                "账号与群选择器键盘聚焦时应有可见焦点", scope_focus)
        tab_focus = tab_until('button.records-tab[data-tab="templates"]', 80, "classification.keyboard.template_tab")
        require("classification.keyboard.template_tab_focus_visible", _focus_ok(tab_focus),
                "字段模板标签页键盘聚焦时应有可见焦点", tab_focus)
        page.keyboard.press("Enter")
        wait_until(lambda: page.locator("#panel-templates").is_visible()
                   and page.locator("#template-list button.records-row").count() == 1,
                   "Enter opens templates panel", "classification.keyboard.enter_templates")
        require("classification.keyboard.enter_switches_tab",
                page.locator('button.records-tab[data-tab="templates"]').get_attribute("aria-selected") == "true",
                "键盘 Enter 应切换到字段模板面板")
        step = "template_select_by_name"
        rows = page.locator("#template-list button.records-row")
        row_text = rows.first.inner_text()
        require("classification.template.list_named_a_template",
                rows.count() == 1 and TEMPLATE_A_NAME in row_text and TEMPLATE_B_NAME not in row_text,
                "A 群字段模板列表应按可见名称定位唯一本群模板", row_text[:260])
        rows.first.click()
        wait_until(lambda: page.locator("#template-builder-fields .records-template-field").count() == 6
                   and page.locator("#template-name-input").input_value() == TEMPLATE_A_NAME,
                   "template builder populated", "classification.template.select_wait")
        require("classification.template.selected_by_visible_name",
                "head v1" in page.locator("#template-editor-title").inner_text()
                and page.locator("#template-submit").is_disabled() and page.locator("#template-preview-result").is_hidden(),
                "按名称选中模板后应载入普通控件，旧预览不可提交")
        before_def = _json(page.locator("#template-definition").input_value(), None)
        require("classification.template.baseline_definition_synced",
                isinstance(before_def, dict) and before_def.get("name") == TEMPLATE_A_NAME
                and len(before_def.get("fields") or []) == 6,
                "普通控件应与已有模板定义同步，高级 JSON 只作只读观察")
        overflow("classification.template.selected.no_horizontal_overflow")

        step = "template_edit_fields"
        cards = page.locator("#template-builder-fields .records-template-field")
        cards.nth(0).locator('[data-tf-prop="label"]').fill(TEMPLATE_OWNER_LABEL)
        page.locator("#template-add-field").click()
        wait_until(lambda: page.locator("#template-builder-fields .records-template-field").count() == 7,
                   "new ordinary field card", "classification.template.add_field_wait")
        new_card = cards.nth(6)
        new_card.locator('[data-tf-prop="name"]').fill(TEMPLATE_NEW_FIELD)
        new_card.locator('[data-tf-prop="label"]').fill(TEMPLATE_FIELD_LABEL)
        new_card.locator('[data-tf-prop="required"]').check()
        new_card.locator('[data-tc="max_len"]').fill("120")
        page.locator("#template-description-input").fill(TEMPLATE_DESCRIPTION)
        page.locator("#template-rationale").fill(TEMPLATE_RATIONALE)
        edited = _json(page.locator("#template-definition").input_value(), None)
        fields = edited.get("fields") if isinstance(edited, dict) else None
        new_field = fields[6] if isinstance(fields, list) and len(fields) == 7 else {}
        require("classification.template.ordinary_controls_edit_fields",
                isinstance(edited, dict) and edited.get("name") == TEMPLATE_A_NAME
                and edited.get("description") == TEMPLATE_DESCRIPTION
                and len(fields or []) == 7 and fields[0].get("label") == TEMPLATE_OWNER_LABEL
                and new_field.get("name") == TEMPLATE_NEW_FIELD and new_field.get("label") == TEMPLATE_FIELD_LABEL
                and new_field.get("required") is True and (new_field.get("constraints") or {}).get("max_len") == 120,
                "普通控件应修改已有字段、新增字段并自动同步折叠 JSON（未手填）", {"new_field": new_field})
        require("classification.template.edit_invalidates_preview",
                page.locator("#template-submit").is_disabled() and page.locator("#template-preview-result").is_hidden(),
                "修改字段后旧预览应失效且提交禁用")
        official_unchanged("classification.template.edit_official_unchanged", "编辑模板不得改变正式模板/版本/对象")
        require("classification.template.edit_no_proposal", proposals() == baseline_props, "编辑模板不得写提案")
        overflow("classification.template.edited.no_horizontal_overflow")
        step = "template_preview"
        before = len(statuses("/api/records/template_preview"))
        page.locator("#template-preview").click()
        wait_until(lambda: len(statuses("/api/records/template_preview")) > before,
                   "template preview POST", "classification.template.preview_post_wait")
        require("classification.template.preview_post_200", statuses("/api/records/template_preview")[-1] == 200,
                "模板预览应由本机服务 POST 返回 200", statuses("/api/records/template_preview")[-2:])
        wait_until(lambda: page.locator("#template-preview-result").is_visible()
                   and "预览通过" in page.locator("#template-preview-result").inner_text(),
                   "template preview rendered", "classification.template.preview_render_wait")
        pv_text = page.locator("#template-preview-result").inner_text()
        tpl_pv = _json(page.locator("#template-preview-result pre.records-code").text_content(), None)
        pv_def = tpl_pv.get("definition") if isinstance(tpl_pv, dict) else {}
        pv_fields = pv_def.get("fields") if isinstance(pv_def, dict) else []
        changes = {str(c.get("field")) for c in (tpl_pv.get("changes") or []) if isinstance(c, dict)} if isinstance(tpl_pv, dict) else set()
        require("classification.template.preview_next_version_and_impact",
                "待发布 v2" in pv_text and isinstance(tpl_pv, dict)
                and tpl_pv.get("action") == "publish_field_template" and int(tpl_pv.get("template_id") or 0) == template_a
                and int(tpl_pv.get("expected_head") or 0) == 1
                and int((tpl_pv.get("impact") or {}).get("records_total") or 0) == 2
                and int((tpl_pv.get("impact") or {}).get("auto_migrated_records") or 0) == 0
                and int((tpl_pv.get("impact") or {}).get("new_records_use_version") or 0) == 2
                and isinstance(pv_fields, list) and len(pv_fields) == 7
                and pv_fields[0].get("label") == TEMPLATE_OWNER_LABEL and pv_fields[6].get("name") == TEMPLATE_NEW_FIELD
                and "description" in changes and any(str(c).startswith("fields.") for c in changes),
                "预览应显示待发布 v2、字段差异，并说明现有 2 条记录保持旧绑定",
                {"text": pv_text[:260], "changes": sorted(changes), "impact": tpl_pv.get("impact") if isinstance(tpl_pv, dict) else None})
        body = last_body("/api/records/template_preview")
        body_fields = ((body or {}).get("definition") or {}).get("fields") if isinstance(body, dict) else None
        require("classification.template.preview_ui_generated_payload",
                isinstance(body, dict) and int(body.get("template_id") or 0) == template_a
                and int(body.get("expected_head") or 0) == 1 and int(body.get("account") or 0) == acct_a
                and int(body.get("room") or 0) == group_a and isinstance(body_fields, list) and len(body_fields) == 7,
                "预览 POST 由普通控件自动绑定模板与基线版本，非手填 ID/版本", {"keys": sorted(body.keys()) if isinstance(body, dict) else None})
        require("classification.template.preview_ready", page.locator("#template-submit").is_enabled(), "预览通过后提交应可用")
        official_unchanged("classification.template.preview_official_unchanged", "仅预览不得改变正式模板/版本/对象")
        require("classification.template.preview_no_proposal", proposals() == baseline_props, "仅预览不得写提案")
        overflow("classification.template.preview.no_horizontal_overflow")

        step = "template_submit"
        before = len(statuses("/api/records/template_submit"))
        page.locator("#template-submit").click()
        wait_until(lambda: len(statuses("/api/records/template_submit")) > before,
                   "template submit POST", "classification.template.submit_post_wait")
        require("classification.template.submit_post_200", statuses("/api/records/template_submit")[-1] == 200,
                "模板送审应由本机服务 POST 返回 200", statuses("/api/records/template_submit")[-2:])
        wait_until(lambda: page.locator("#records-flash").is_visible()
                   and "已生成模板提案" in page.locator("#records-flash").inner_text(),
                   "template submit success flash", "classification.template.submit_flash_wait")
        flash_text = page.locator("#records-flash").inner_text()
        m = re.search(r"#(\d+)", flash_text)
        template_pid = int(m.group(1)) if m else -1
        require("classification.template.submit_flash_real_link",
                template_pid > 0 and page.locator("#records-flash a[href='/inbox/" + str(template_pid) + "']").count() == 1,
                "模板送审闪报应含真实提案编号与收件箱链接", flash_text[:260])
        props1 = proposals()
        new1 = [r for r in props1 if int(r["id"]) not in baseline_ids]
        payload1 = _json(new1[0].get("payload_json"), {}) if len(new1) == 1 else {}
        def1 = payload1.get("definition") if isinstance(payload1, dict) else {}
        f1 = def1.get("fields") if isinstance(def1, dict) else []
        require("classification.template.exactly_one_pending_proposal",
                len(new1) == 1 and int(new1[0]["id"]) == template_pid and new1[0].get("review_status") == "pending"
                and new1[0].get("action_type") == "publish_field_template" and int(new1[0].get("base_version") or 0) == 1
                and new1[0].get("target_object_id") is None and new1[0].get("rationale") == TEMPLATE_RATIONALE,
                "模板送审只新增一条待审 publish_field_template 提案", {"new_ids": [r["id"] for r in new1], "flash": template_pid})
        require("classification.template.proposal_payload_binds_ui_definition",
                isinstance(payload1, dict) and payload1.get("action") == "publish_field_template"
                and int(payload1.get("template_id") or 0) == template_a and int(payload1.get("expected_head") or 0) == 1
                and int(payload1.get("account_scope_id") or 0) == acct_a and int(payload1.get("group_scope_id") or 0) == group_a
                and def1 == tpl_pv.get("definition") and isinstance(f1, list) and len(f1) == 7
                and f1[0].get("label") == TEMPLATE_OWNER_LABEL and f1[6].get("name") == TEMPLATE_NEW_FIELD
                and payload1.get("definition_digest") == tpl_pv.get("definition_digest"),
                "待审模板提案应绑定目标模板/基线版本及普通控件产生的规范定义")
        pending1 = [r for r in props1 if r.get("review_status") == "pending"]
        require("classification.template.pending_only_plus_one",
                len(pending1) == len(baseline_pending) + 1 and any(int(r["id"]) == template_pid for r in pending1),
                "模板送审后待审项只比基线多这一条")
        require("classification.template.existing_proposals_unchanged",
                [r for r in props1 if int(r["id"]) in baseline_ids] == baseline_props, "不得修改既有提案")
        official_unchanged("classification.template.submit_official_versions_unchanged",
                           "模板送审待审阶段：正式模板/版本、记录和对象不得变化")
        require("classification.template.submit_consumes_preview",
                page.locator("#template-submit").is_disabled() and page.locator("#template-preview-result").is_hidden(),
                "模板送审成功后旧预览应失效")
        overflow("classification.template.submitted.no_horizontal_overflow")
        step = "classification_first_suggestion"
        page.locator('button.records-tab[data-tab="classes"]').click()
        wait_until(lambda: page.locator("#panel-classes").is_visible() and len(options_of("#merge-target")) >= 2,
                   "classes panel ready", "classification.first.classes_panel_wait")
        target_opts = options_of("#merge-target")
        require("classification.first.targets_by_visible_name",
                any(CLASS_A1_NAME in o["text"] for o in target_opts)
                and any(CLASS_A2_NAME in o["text"] for o in target_opts)
                and not any(CLASS_B1_NAME in o["text"] for o in target_opts),
                "A 群合并目标只列本群启用分类及可见名称", target_opts[:5])
        select_by_name("#merge-target", CLASS_A1_NAME, "classification.first.target_by_name")
        choose_source(CLASS_A2_NAME, "classification.first.source_by_name")
        require("classification.first.empty_definition_before_suggestion",
                page.locator("#merge-definition").input_value() == "" and page.locator("#merge-submit").is_disabled()
                and page.locator("#merge-result").is_hidden(), "按名称选择后未预览前不得提交")
        page.locator("#merge-rationale").fill(MERGE_RATIONALE)
        before = len(statuses("/api/records/classification_merge_preview"))
        page.locator("#merge-preview").click()
        wait_until(lambda: len(statuses("/api/records/classification_merge_preview")) > before,
                   "first merge preview POST", "classification.first.preview_post_wait")
        require("classification.first.preview_post_200",
                statuses("/api/records/classification_merge_preview")[-1] == 200, "合并预览应返回 200")
        wait_until(lambda: page.locator("#merge-result").is_visible()
                   and "合并预览" in page.locator("#merge-result").inner_text(),
                   "suggested preview rendered", "classification.first.preview_render_wait")
        suggested = _json(page.locator("#merge-result pre.records-code").text_content(), None)
        heads_expected = {str(class_a1): 1, str(class_a2): 1}
        require("classification.first.suggested_definition_requires_review",
                isinstance(suggested, dict) and suggested.get("operation") == "merge"
                and suggested.get("action") == "merge_classification"
                and suggested.get("definition_origin") == "suggested"
                and int(suggested.get("target_class_id") or 0) == class_a1
                and suggested.get("source_class_ids") == [class_a2]
                and suggested.get("expected_heads") == heads_expected
                and any("建议稿" in str(w) for w in (suggested.get("warnings") or []))
                and page.locator("#merge-submit").is_disabled()
                and page.locator("#merge-controls-name").input_value() == CLASS_A1_NAME,
                "空定义预览应返回按可见名称选的分类与建议稿并禁用直接提交",
                {"origin": suggested.get("definition_origin") if isinstance(suggested, dict) else None,
                 "target": suggested.get("target_class_id") if isinstance(suggested, dict) else None,
                 "sources": suggested.get("source_class_ids") if isinstance(suggested, dict) else None})
        require("classification.first.suggested_preview_no_db_writes",
                proposals() == props1 and official_snapshot() == baseline_official,
                "建议稿预览不得创建提案或改动正式对象/版本")
        overflow("classification.first.preview.no_horizontal_overflow")
        step = "scope_switch_a_to_b"
        require("classification.scope.before_switch_has_preview",
                page.locator("#merge-result").is_visible()
                and page.locator("#merge-controls-name").input_value() == CLASS_A1_NAME,
                "切群前当前合并建议稿应在页面中")
        select_by_name("#records-scope", GROUP_B_NAME, "classification.scope.switch_to_b_by_name")
        wait_until(lambda: GROUP_B_NAME in page.locator("#records-scope option:checked").inner_text()
                   and RECORD_B1_TITLE in (page.locator("#record-list").text_content() or "")
                   and TEMPLATE_B_NAME in (page.locator("#template-list").text_content() or "")
                   and any(CLASS_B1_NAME in o["text"] for o in options_of("#merge-target")),
                   "group B catalog loaded", "classification.scope.group_b_loaded_wait")
        require("classification.scope.group_b_selected_by_name",
                GROUP_B_NAME in selected_text("#records-scope") and GROUP_A_NAME not in selected_text("#records-scope"),
                "应按可见群名称切换到 B 群")
        b_records = page.locator("#record-list").text_content() or ""
        require("classification.scope.group_b_records_only",
                RECORD_B1_TITLE in b_records and RECORD_A1_TITLE not in b_records and RECORD_A2_TITLE not in b_records,
                "B 群记录列表只显示 B 群记录", b_records[:300])
        b_templates = page.locator("#template-list").text_content() or ""
        require("classification.scope.group_b_templates_only",
                TEMPLATE_B_NAME in b_templates and TEMPLATE_A_NAME not in b_templates,
                "B 群模板列表只显示 B 群模板")
        b_targets = options_of("#merge-target")
        require("classification.scope.group_b_targets_only",
                len(b_targets) == 1 and CLASS_B1_NAME in b_targets[0]["text"],
                "B 群合并目标只列 B 群分类", b_targets[:4])
        require("classification.scope.a_to_b_clears_editors_and_previews",
                page.locator("#template-preview-result").is_hidden() and page.locator("#template-submit").is_disabled()
                and page.locator("#template-name-input").input_value() == ""
                and page.locator("#template-description-input").input_value() == ""
                and page.locator("#template-rationale").input_value() == ""
                and page.locator("#template-definition").input_value() == ""
                and page.locator("#template-builder-fields .records-template-field").count() == 0
                and page.locator("#template-editor-title").inner_text() == "模板编辑"
                and page.locator("#merge-result").is_hidden() and page.locator("#merge-definition").input_value() == ""
                and page.locator("#merge-rationale").input_value() == ""
                and page.locator("#merge-controls-name").input_value() == ""
                and page.locator("#merge-builder [data-class-ref-item]").count() == 0
                and page.locator("#merge-submit").is_disabled()
                and "至少需要两个启用中的分类" in page.locator("#merge-sources").inner_text(),
                "换群后旧模板/分类编辑稿、选择、理由、预览和提交状态必须全部清除")
        require("classification.scope.a_to_b_writes_nothing", proposals() == props1, "只读换群不得写提案")
        official_unchanged("classification.scope.a_to_b_official_unchanged",
                           "只读换群不得改变正式对象或分类/模板版本")
        overflow("classification.scope.group_b.no_horizontal_overflow")

        step = "scope_switch_b_to_a"
        select_by_name("#records-scope", GROUP_A_NAME, "classification.scope.switch_back_to_a_by_name")
        wait_until(lambda: GROUP_A_NAME in page.locator("#records-scope option:checked").inner_text()
                   and RECORD_A1_TITLE in (page.locator("#record-list").text_content() or "")
                   and TEMPLATE_A_NAME in (page.locator("#template-list").text_content() or "")
                   and len(options_of("#merge-target")) == 2,
                   "group A catalog restored", "classification.scope.group_a_returned_wait")
        a_records = page.locator("#record-list").text_content() or ""
        a_templates = page.locator("#template-list").text_content() or ""
        require("classification.scope.group_a_restored_without_b",
                GROUP_A_NAME in selected_text("#records-scope") and RECORD_A1_TITLE in a_records
                and RECORD_B1_TITLE not in a_records and TEMPLATE_A_NAME in a_templates and TEMPLATE_B_NAME not in a_templates,
                "切回 A 群后只恢复本群记录和模板，不残留 B 群内容")
        a_targets = options_of("#merge-target")
        require("classification.scope.group_a_targets_restored",
                len(a_targets) == 2 and any(CLASS_A1_NAME in o["text"] for o in a_targets)
                and any(CLASS_A2_NAME in o["text"] for o in a_targets),
                "切回 A 后目标只列 A 群两分类")
        require("classification.scope.b_to_a_keeps_editors_cleared",
                page.locator("#template-preview-result").is_hidden() and page.locator("#template-submit").is_disabled()
                and page.locator("#template-name-input").input_value() == ""
                and page.locator("#template-rationale").input_value() == ""
                and page.locator("#template-builder-fields .records-template-field").count() == 0
                and page.locator("#merge-result").is_hidden() and page.locator("#merge-definition").input_value() == ""
                and page.locator("#merge-rationale").input_value() == ""
                and page.locator("#merge-controls-name").input_value() == ""
                and page.locator("#merge-builder [data-class-ref-item]").count() == 0
                and page.locator("#merge-submit").is_disabled(),
                "B→A 往返后旧模板/分类预览与编辑稿不得复活，提交必须禁用")
        require("classification.scope.b_to_a_writes_nothing", proposals() == props1, "只读切回 A 不得写提案")
        official_unchanged("classification.scope.b_to_a_official_unchanged", "只读切回 A 不得改变正式对象或版本")
        overflow("classification.scope.group_a_return.no_horizontal_overflow")
        step = "classification_edit_definition"
        page.locator('button.records-tab[data-tab="classes"]').click()
        wait_until(lambda: page.locator("#panel-classes").is_visible() and len(options_of("#merge-target")) == 2,
                   "classes panel ready after return", "classification.final.panel_wait")
        select_by_name("#merge-target", CLASS_A1_NAME, "classification.final.target_by_name")
        choose_source(CLASS_A2_NAME, "classification.final.source_by_name")
        before = len(statuses("/api/records/classification_merge_preview"))
        page.locator("#merge-preview").click()
        wait_until(lambda: len(statuses("/api/records/classification_merge_preview")) > before,
                   "fresh suggested preview", "classification.final.suggestion_wait")
        require("classification.final.suggestion_post_200",
                statuses("/api/records/classification_merge_preview")[-1] == 200,
                "切回 A 后重新预览应返回 200")
        wait_until(lambda: page.locator("#merge-result").is_visible()
                   and page.locator("#merge-submit").is_disabled()
                   and page.locator("#merge-controls-name").input_value() == CLASS_A1_NAME,
                   "fresh suggestion rendered", "classification.final.suggestion_render_wait")
        suggestion2 = _json(page.locator("#merge-result pre.records-code").text_content(), None)
        require("classification.final.scope_return_requires_fresh_preview",
                isinstance(suggestion2, dict) and suggestion2.get("definition_origin") == "suggested"
                and int(suggestion2.get("target_class_id") or 0) == class_a1
                and suggestion2.get("source_class_ids") == [class_a2]
                and page.locator("#merge-submit").is_disabled(),
                "切回 A 后须重新预览；建议稿在管理员核对前不可提交")
        require("classification.final.suggestion_no_db_writes",
                proposals() == props1 and official_snapshot() == baseline_official,
                "重新生成建议稿不应写提案或改变正式数据")

        page.locator("#merge-controls-name").fill(MERGED_NAME)
        page.locator("#merge-controls-definition").fill(MERGED_DEF)
        page.locator("#merge-controls-include_when").fill(MERGED_IN)
        page.locator("#merge-controls-exclude_when").fill(MERGED_OUT)
        page.locator("#merge-controls-aliases").fill(nl.join(MERGED_ALIASES))
        page.locator("#merge-controls-retrieval_terms").fill(nl.join(MERGED_TERMS))
        page.locator("#merge-controls-match-any").fill(nl.join(MERGED_ANY))
        page.locator("#merge-controls-match-none").fill(nl.join(MERGED_NONE))
        draft = _json(page.locator("#merge-definition").input_value(), None)
        dm = draft.get("match") if isinstance(draft, dict) else None
        require("classification.final.ordinary_controls_edit_definition",
                isinstance(draft, dict) and draft.get("name") == MERGED_NAME
                and draft.get("definition") == MERGED_DEF
                and draft.get("include_when") == MERGED_IN and draft.get("exclude_when") == MERGED_OUT
                and draft.get("aliases") == MERGED_ALIASES and draft.get("retrieval_terms") == MERGED_TERMS
                and isinstance(dm, dict) and dm.get("any") == MERGED_ANY and dm.get("none") == MERGED_NONE,
                "普通控件应能修改分类名称、用途、边界、别称、补查词与匹配条件并自动同步折叠 JSON",
                {"name": draft.get("name") if isinstance(draft, dict) else None,
                 "aliases": draft.get("aliases") if isinstance(draft, dict) else None})
        require("classification.final.edit_clears_old_preview",
                page.locator("#merge-submit").is_disabled() and page.locator("#merge-result").is_hidden(),
                "调整定义后旧预览失效且提交禁用")
        require("classification.final.edit_no_db_writes",
                proposals() == props1 and official_snapshot() == baseline_official,
                "仅编辑合并控件不得写提案或改变正式对象/版本")
        overflow("classification.final.edited.no_horizontal_overflow")

        step = "classification_include_exclude_by_name"
        select_by_name("#merge-controls-ref-include-kind", "实体", "classification.final.include_kind")
        inc_opts = options_of("#merge-controls-ref-include-select")
        require("classification.final.include_picker_named_entities",
                any(ENTITY_A1_NAME in o["text"] for o in inc_opts)
                and all("实体" in o["text"] for o in inc_opts if o["value"]),
                "直接纳入选择器应按中文类型和名称列出本群实体", inc_opts[:6])
        select_by_name("#merge-controls-ref-include-select", ENTITY_A1_NAME, "classification.final.include_name")
        page.locator('#merge-builder [data-ref-add="include"]').click()
        wait_until(lambda: page.locator('#merge-builder [data-class-ref-item="include"]').count() == 1,
                   "included object row", "classification.final.include_row_wait")
        inc_row = page.locator('#merge-builder [data-class-ref-item="include"]')
        inc_text = inc_row.inner_text()
        inc_aria = inc_row.locator('[data-class-ref-remove="include"]').get_attribute("aria-label") or ""
        require("classification.final.included_object_bound_to_version",
                "实体" in inc_text and ENTITY_A1_NAME in inc_text and "固定 v1" in inc_text
                and ENTITY_A1_NAME in inc_aria,
                "按名称直接纳入后应显示类型、名称与自动绑定的 v1 及中文移除按钮",
                {"row": inc_text[:220], "remove_aria": inc_aria[:140]})
        select_by_name("#merge-controls-ref-exclude-kind", "实体", "classification.final.exclude_kind")
        exc_opts = options_of("#merge-controls-ref-exclude-select")
        require("classification.final.exclude_picker_named_entities",
                any(ENTITY_A2_NAME in o["text"] for o in exc_opts)
                and all("实体" in o["text"] for o in exc_opts if o["value"]),
                "直接排除选择器应按中文类型和名称列出本群实体", exc_opts[:6])
        select_by_name("#merge-controls-ref-exclude-select", ENTITY_A2_NAME, "classification.final.exclude_name")
        page.locator('#merge-builder [data-ref-add="exclude"]').click()
        wait_until(lambda: page.locator('#merge-builder [data-class-ref-item="exclude"]').count() == 1,
                   "excluded object row", "classification.final.exclude_row_wait")
        exc_row = page.locator('#merge-builder [data-class-ref-item="exclude"]')
        exc_text = exc_row.inner_text()
        exc_aria = exc_row.locator('[data-class-ref-remove="exclude"]').get_attribute("aria-label") or ""
        require("classification.final.excluded_object_selected_by_name",
                "实体" in exc_text and ENTITY_A2_NAME in exc_text and ENTITY_A2_NAME in exc_aria,
                "按名称直接排除后应显示类型、名称及中文移除按钮",
                {"row": exc_text[:220], "remove_aria": exc_aria[:140]})
        page.locator("#merge-rationale").fill(MERGE_RATIONALE)
        draft2 = _json(page.locator("#merge-definition").input_value(), None)
        dm2 = draft2.get("match") if isinstance(draft2, dict) else None
        require("classification.final.reference_controls_sync_versioned_match",
                isinstance(dm2, dict)
                and dm2.get("include_refs") == [{"object_id": entity_include, "version": 1}]
                and dm2.get("exclude_ids") == [entity_exclude],
                "普通选择器应自动绑定纳入对象当前版本并保存排除对象，不要求手填编号",
                {"include_refs": dm2.get("include_refs") if isinstance(dm2, dict) else None,
                 "exclude_ids": dm2.get("exclude_ids") if isinstance(dm2, dict) else None})
        require("classification.final.reference_edits_invalidate_preview",
                page.locator("#merge-submit").is_disabled() and page.locator("#merge-result").is_hidden(),
                "调整纳入/排除对象后旧预览失效且提交禁用")
        require("classification.final.reference_edits_no_db_writes",
                proposals() == props1 and official_snapshot() == baseline_official,
                "调整引用不得写提案或改变正式对象/版本")
        overflow("classification.final.references.no_horizontal_overflow")
        step = "classification_final_preview"
        before = len(statuses("/api/records/classification_merge_preview"))
        page.locator("#merge-preview").click()
        wait_until(lambda: len(statuses("/api/records/classification_merge_preview")) > before,
                   "final merge preview POST", "classification.final.preview_post_wait")
        require("classification.final.preview_post_200",
                statuses("/api/records/classification_merge_preview")[-1] == 200,
                "调整定义与引用后的合并预览应返回 200",
                statuses("/api/records/classification_merge_preview")[-2:])
        wait_until(lambda: page.locator("#merge-result").is_visible()
                   and page.locator("#merge-submit").is_enabled(),
                   "final merge preview rendered", "classification.final.preview_render_wait")
        final_pv = _json(page.locator("#merge-result pre.records-code").text_content(), None)
        fdef = final_pv.get("definition") if isinstance(final_pv, dict) else {}
        fmatch = fdef.get("match") if isinstance(fdef, dict) else {}
        heads = {str(class_a1): 1, str(class_a2): 1}
        require("classification.final.preview_reflects_controls_and_bound_refs",
                isinstance(final_pv, dict) and final_pv.get("operation") == "merge"
                and final_pv.get("action") == "merge_classification"
                and final_pv.get("definition_origin") in ("admin", "edited")
                and int(final_pv.get("target_class_id") or 0) == class_a1
                and final_pv.get("source_class_ids") == [class_a2]
                and final_pv.get("expected_heads") == heads
                and isinstance(fdef, dict) and fdef.get("name") == MERGED_NAME
                and fdef.get("definition") == MERGED_DEF and fdef.get("include_when") == MERGED_IN
                and fdef.get("exclude_when") == MERGED_OUT and fdef.get("aliases") == MERGED_ALIASES
                and fdef.get("retrieval_terms") == MERGED_TERMS
                and isinstance(fmatch, dict) and fmatch.get("any") == MERGED_ANY and fmatch.get("none") == MERGED_NONE
                and fmatch.get("include_refs") == [{"object_id": entity_include, "version": 1}]
                and fmatch.get("exclude_ids") == [entity_exclude]
                and not any("建议稿" in str(w) for w in (final_pv.get("warnings") or []))
                and int((final_pv.get("impact") or {}).get("knowledge_objects_changed", -1)) == 0,
                "合并预览应反映普通控件定义、按名纳入/排除及禁用建议稿状态，且不移动知识对象",
                {"origin": final_pv.get("definition_origin") if isinstance(final_pv, dict) else None,
                 "name": fdef.get("name") if isinstance(fdef, dict) else None,
                 "refs": fmatch.get("include_refs") if isinstance(fmatch, dict) else None,
                 "exclude": fmatch.get("exclude_ids") if isinstance(fmatch, dict) else None})
        manual = final_pv.get("impact", {}).get("manual_ref_effect") if isinstance(final_pv, dict) else None
        require("classification.final.preview_manual_include_visible_and_excluded_absent",
                isinstance(manual, list) and any(int(m.get("object_id") or 0) == entity_include for m in manual if isinstance(m, dict))
                and not any(int(m.get("object_id") or 0) == entity_exclude for m in manual if isinstance(m, dict)),
                "预览应与按名称选择一致：纳入对象可见，直接排除对象不在结果中", manual[:4] if isinstance(manual, list) else manual)
        body = last_body("/api/records/classification_merge_preview")
        bdef = body.get("definition") if isinstance(body, dict) else None
        bmatch = bdef.get("match") if isinstance(bdef, dict) else None
        require("classification.final.preview_payload_generated_by_controls",
                isinstance(body, dict) and set(body.keys()) == {"target_class_id", "source_class_ids", "expected_heads", "definition", "account", "room"}
                and int(body.get("target_class_id") or 0) == class_a1 and body.get("source_class_ids") == [class_a2]
                and body.get("expected_heads") == heads and int(body.get("account") or 0) == acct_a and int(body.get("room") or 0) == group_a
                and isinstance(bmatch, dict)
                and bmatch.get("include_refs") == [{"object_id": entity_include, "version": 1}]
                and bmatch.get("exclude_ids") == [entity_exclude],
                "普通表单自动生成预览 POST（绑定/版本/ID/引用均由控件产生，无手填）",
                {"keys": sorted(body.keys()) if isinstance(body, dict) else None})
        official_unchanged("classification.final.preview_official_unchanged", "合并预览不得改动正式对象或分类正式版本")
        require("classification.final.preview_no_proposal", proposals() == props1, "合并预览不得写提案")
        overflow("classification.final.preview.no_horizontal_overflow")

        step = "classification_final_submit"
        before = len(statuses("/api/records/classification_merge_submit"))
        page.locator("#merge-submit").click()
        wait_until(lambda: len(statuses("/api/records/classification_merge_submit")) > before,
                   "merge submit POST", "classification.final.submit_post_wait")
        require("classification.final.submit_post_200", statuses("/api/records/classification_merge_submit")[-1] == 200,
                "合并送审应由本机服务 POST 返回 200", statuses("/api/records/classification_merge_submit")[-2:])
        wait_until(lambda: page.locator("#records-flash").is_visible()
                   and "已生成分类合并提案" in page.locator("#records-flash").inner_text(),
                   "merge submit success flash", "classification.final.submit_flash_wait")
        flash_text = page.locator("#records-flash").inner_text()
        m = re.search(r"#(\d+)", flash_text)
        merge_pid = int(m.group(1)) if m else -1
        require("classification.final.submit_flash_real_link",
                merge_pid > 0 and page.locator("#records-flash a[href='/inbox/" + str(merge_pid) + "']").count() == 1,
                "合并送审闪报应含真实提案编号与收件箱人工审核链接", flash_text[:260])
        submit_body = last_body("/api/records/classification_merge_submit")
        sb_def = submit_body.get("definition") if isinstance(submit_body, dict) else {}
        sb_match = sb_def.get("match") if isinstance(sb_def, dict) else None
        require("classification.final.submit_post_binds_preview_and_control_values",
                isinstance(submit_body, dict) and set(submit_body.keys()) == {"target_class_id", "source_class_ids", "expected_heads", "definition", "preview_token", "rationale", "account", "room"}
                and int(submit_body.get("target_class_id") or 0) == class_a1 and submit_body.get("source_class_ids") == [class_a2]
                and submit_body.get("expected_heads") == heads and str(submit_body.get("preview_token") or "") != ""
                and submit_body.get("rationale") == MERGE_RATIONALE
                and isinstance(sb_match, dict) and sb_match.get("include_refs") == [{"object_id": entity_include, "version": 1}]
                and sb_match.get("exclude_ids") == [entity_exclude],
                "合并送审 POST 应绑定已预览的定义/引用与凭据，不含手填 ID/版本",
                {"keys": sorted(submit_body.keys()) if isinstance(submit_body, dict) else None})

        props2 = proposals()
        new2 = [r for r in props2 if int(r["id"]) not in baseline_ids]
        merge_row = next((r for r in new2 if int(r["id"]) == merge_pid), None)
        payload2 = _json(merge_row.get("payload_json"), {}) if merge_row else {}
        p2def = payload2.get("definition") if isinstance(payload2, dict) else {}
        p2match = p2def.get("match") if isinstance(p2def, dict) else None
        require("classification.final.exactly_two_added_proposals",
                len(new2) == 2 and {int(r["id"]) for r in new2} == {template_pid, merge_pid},
                "模板+合并两次送审应合计只新增两条提案", {"new_ids": sorted(int(r["id"]) for r in new2)})
        require("classification.final.merge_proposal_row_and_payload",
                isinstance(merge_row, dict) and merge_row.get("review_status") == "pending"
                and merge_row.get("action_type") == "merge_classification" and merge_row.get("rationale") == MERGE_RATIONALE
                and isinstance(payload2, dict) and payload2.get("action") == "merge_classification"
                and payload2.get("operation") == "merge" and int(payload2.get("target_class_id") or 0) == class_a1
                and payload2.get("source_class_ids") == [class_a2] and payload2.get("expected_heads") == heads
                and int(payload2.get("account_scope_id") or 0) == acct_a and int(payload2.get("group_scope_id") or 0) == group_a
                and p2def == final_pv.get("definition") and payload2.get("definition_digest") == final_pv.get("definition_digest")
                and isinstance(p2match, dict)
                and p2match.get("include_refs") == [{"object_id": entity_include, "version": 1}]
                and p2match.get("exclude_ids") == [entity_exclude]
                and p2def.get("name") == MERGED_NAME and p2def.get("aliases") == MERGED_ALIASES
                and int((payload2.get("impact") or {}).get("knowledge_objects_changed", -1)) == 0,
                "待审 merge_classification 提案应绑定目标/来源两分类、普通控件定义与纳入/排除对象",
                {"proposal": merge_row.get("id") if isinstance(merge_row, dict) else None,
                 "action": merge_row.get("action_type") if isinstance(merge_row, dict) else None,
                 "refs": p2match.get("include_refs") if isinstance(p2match, dict) else None})
        pending2 = [r for r in props2 if r.get("review_status") == "pending"]
        require("classification.final.only_corresponding_pending_items_added",
                len(pending2) == len(baseline_pending) + 2
                and {int(r["id"]) for r in pending2 if int(r["id"]) != int(baseline_pending[0]["id"])} == {template_pid, merge_pid}
                and [r for r in props2 if int(r["id"]) in baseline_ids] == baseline_props,
                "待审项只应新增模板与合并这两条；既有提案及夹具待审项原样保留",
                {"pending_ids": sorted(int(r["id"]) for r in pending2), "baseline_pending": [r["id"] for r in baseline_pending]})
        official_unchanged("classification.final.official_objects_and_versions_unchanged",
                           "两次送审均未获批准：正式对象、模板/分类版本、分类配置与血缘必须保持基线")
        require("classification.final.submit_consumes_preview",
                page.locator("#merge-submit").is_disabled() and page.locator("#merge-result").is_hidden(),
                "合并送审后旧预览应失效")

        step = "pending_list_visible"
        wait_until(lambda: page.locator("#pending-list a").count() == 2,
                   "pending list refreshed to two new proposals", "classification.final.pending_refresh_wait")
        page.locator('button.records-tab[data-tab="pending"]').click()
        wait_until(lambda: page.locator("#panel-pending").is_visible(), "pending panel visible", "classification.final.pending_panel_wait")
        hrefs = page.locator("#pending-list a").evaluate_all("els => els.map(e => e.getAttribute('href'))")
        expected_hrefs = {"/inbox/" + str(template_pid), "/inbox/" + str(merge_pid)}
        require("classification.final.pending_panel_lists_exactly_two_new_links",
                len(hrefs) == 2 and set(hrefs) == expected_hrefs,
                "本范围待审列表应展示且仅展示本次模板/合并两个真实链接",
                {"hrefs": hrefs, "expected": sorted(expected_hrefs)})
        require("classification.final.only_in_scope_pending_visible",
                all("/inbox/" + str(int(r["id"])) not in hrefs for r in baseline_pending),
                "其他范围的夹具待审模板不得混入本范围列表")
        overflow("classification.final.pending.no_horizontal_overflow")

        step = "network_and_cleanup"
        bad_urls = [str(r.get("url") or "") for r in logs.requests if not _is_local(str(r.get("url") or ""), port)]
        require("classification.network.requests_only_local_loopback_port", not bad_urls,
                "页面全部请求必须指向本视口 127.0.0.1 临时端口", bad_urls[:3])
        require("classification.network.external_attempts_zero", not acc.external_attempts,
                "不得有任何外联或非本端口 WebSocket 尝试", list(acc.external_attempts)[:3])
        require("classification.runtime.no_failed_requests_no_page_or_console_errors",
                not logs.failed_requests and not logs.page_errors and not logs.console_errors,
                "全流程不得出现失败请求、页面异常或 console error",
                {"failed": logs.failed_requests[:3], "page": logs.page_errors[:3], "console": logs.console_errors[:3]})
        posts_seen = [r for r in logs.responses if r.get("method") == "POST"]
        require("classification.http.post_chain_all_200",
                len(statuses("/api/records/template_preview")) == 1 and len(statuses("/api/records/template_submit")) == 1
                and len(statuses("/api/records/classification_merge_preview")) == 3
                and len(statuses("/api/records/classification_merge_submit")) == 1
                and all(int(r.get("status") or 0) == 200 for r in posts_seen)
                and len(posts_seen) >= 7,
                "应真实观测模板预览/送审与合并预览/送审的本机 POST 链且全部 200",
                {"posts": [(r.get("path"), r.get("status")) for r in posts_seen]})
        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("classification.cleanup.isolated_context_closed", bool(closed), "本视口隔离浏览器上下文必须关闭")
    except ScenarioFailure as exc:
        if exc.recorded:
            for item in reversed(failures):
                if item.get("check") == exc.check_id:
                    item.setdefault("message", _short(exc.message, 450))
                    break
        else:
            checks.append({"id": exc.check_id, "ok": False, "evidence": _short(exc.evidence or exc.message, 650)})
            failures.append({"check": exc.check_id, "message": _short(exc.message, 450),
                             "evidence": _short(exc.evidence, 500)})
            for item in reversed(failures):
                if item.get("check") == exc.check_id:
                    item.setdefault("message", _short(exc.message, 450))
                    break
        failure_detail = detail(str(exc.message or exc))
    except Exception as exc:
        cid = "classification." + step + ".unexpected_error"
        msg = type(exc).__name__ + ": " + str(exc)
        checks.append({"id": cid, "ok": False, "evidence": _short(msg, 650)})
        failures.append({"check": cid, "message": _short(msg, 450),
                         "evidence": _short(traceback.format_exc(limit=4), 550)})
        failure_detail = detail(msg)
    finally:
        if ctx is not None:
            try:
                acc.close_isolated_context(ctx)
            except Exception:
                pass
    posts = [{"method": "POST", "path": r.get("path"), "status": int(r.get("status") or 0)}
             for r in (logs.responses if logs is not None else []) if r.get("method") == "POST"]
    ok = not failures and bool(checks) and all(c.get("ok") for c in checks)
    return {"ok": ok, "status": "passed" if ok else "failed", "viewport": viewport_name,
            "checks": checks, "failures": failures, "failure_detail": failure_detail,
            "requests": {"post_count": len(posts), "posts": posts,
                         "total_requests": len(logs.requests) if logs is not None else 0,
                         "external_network_attempts": list(acc.external_attempts)},
            "duration_ms": int((time.monotonic() - started) * 1000)}
