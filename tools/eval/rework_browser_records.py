"""R8 --scenario records: real headless-browser operations on the Studio /records page.

Executed only by tools/eval/rework_browser.py --scenario records against a fresh
temporary synthetic world/server per viewport. This module never imports Playwright
directly and never launches a browser by itself: the caller passes an open
BrowserAcceptance-like object plus its isolated per-viewport fixture.

Operations are real user-level Playwright actions (keyboard Tab/Enter, clicks,
fills, selecting options by their visible names) against the actual local admin
service; no CSS hiding, no direct JS state injection, no page.evaluate mutations.
Assertions check browser-observed HTTP POST responses and the temporary synthetic
world database (pending proposals vs. official records).
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import traceback
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

SCENARIO_NAME = "records"

A1_TITLE_NEW = '升级复核："交接" 记录（浏览器双尺寸合成）'
A1_SUMMARY_NEW = "升级后摘要：补充复核负责人和复核交接词条（合成验收）。"
A1_REVIEW_OWNER = "复核负责人甲（合成）"
A1_RATIONALE = "升级到模板 v2：补充复核负责人和复核交接词条，交人工审核（合成）。"

A2_CONFLICT_TITLE = '冲突保留："灰度观测" 修订稿（尚未提交）'
A2_CONFLICT_SUMMARY = "冲突保留摘要：外部修订后提交必须被拒绝且不得丢失这些输入。"
A2_CONFLICT_REVIEW_OWNER = "冲突复核负责人（合成）"
A2_CONFLICT_RATIONALE = "升级到模板 v2：冲突后保留输入等待重新预览（合成）。"
A2_EXTERNAL_TITLE = "外部并发已批准：灰度观测记录（冲突基线）"
A2_EXTERNAL_OWNER = "外部管理员（合成）"

CREATE_TITLE = "浏览器按名称新建：发布前核对记录（合成）"
CREATE_SUMMARY = "通过真实记录页按名称选择模板与引用后提交的合成记录。"
CREATE_OWNER = "新建负责人（合成）"
CREATE_RELEASE_AT = "2026-12-23T09:30:00+08:00"
CREATE_REVIEW_OWNER = "新建复核负责人（合成）"
CREATE_RATIONALE = "浏览器实际表单验收：新建通用记录提案（合成）。"
CREATE_EVIDENCE = "syn-a-msg-1"

BOOT_RECORDS_JS = (
    "() => { const s=document.getElementById('records-scope'); const n=s?.selectedOptions[0];"
    " const l=document.getElementById('record-list'); return !!(s&&!s.disabled&&s.options.length&&n"
    " &&!n.textContent.includes('正在加载')&&l&&!l.textContent.includes('正在加载记录')); }"
)
ACTIVE_INFO_JS = (
    "() => { const a=document.activeElement; if(!a) return null; const s=getComputedStyle(a);"
    " const r=a.getBoundingClientRect(); return {id:a.id||'', tag:a.tagName, href:a.getAttribute('href'),"
    " text:(a.innerText||a.getAttribute('aria-label')||'').trim().slice(0,120), outlineStyle:s.outlineStyle,"
    " outlineWidth:s.outlineWidth, boxShadow:s.boxShadow, rect:{x:Math.round(r.x),y:Math.round(r.y),"
    " w:Math.round(r.width),h:Math.round(r.height)}, inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
)


class _RecordsFailure(AssertionError):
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
        return value if len(value) <= limit else value[: limit - 1] + "…"
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        text = repr(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    try:
        return json.loads(text)
    except Exception:
        return text


def _px_positive(value: Any) -> bool:
    text = str(value or "0").strip().lower().replace("px", "")
    try:
        return float(text) > 0
    except ValueError:
        return False


def _visible_focus(info: dict[str, Any] | None) -> bool:
    if not isinstance(info, dict):
        return False
    outline_on = str(info.get("outlineStyle") or "none").lower() != "none" and _px_positive(info.get("outlineWidth"))
    shadow_on = str(info.get("boxShadow") or "none").strip().lower() not in ("", "none")
    return bool(outline_on or shadow_on)


def _is_local_http(url: str, port: int) -> bool:
    try:
        parts = urlsplit(str(url or ""))
        if parts.scheme.lower() not in ("http", "https"):
            return False
        if (parts.hostname or "").lower() != "127.0.0.1":
            return False
        actual = parts.port
    except ValueError:
        return False
    return actual is not None and int(actual) == int(port)


def _sqlite_rows(path: str | Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    target = Path(path).resolve()
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=8)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _json_loads(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _save_failure_screenshot(acc: Any, page: Any, viewport_name: str, step: str) -> str | None:
    evidence_dir = getattr(acc, "evidence_dir", None)
    if evidence_dir is None or page is None:
        return None
    try:
        target_dir = Path(evidence_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", "records-" + step)[:90]
        target = target_dir / (safe + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(target), full_page=True)
        return str(target) if target.exists() else None
    except Exception:
        return None


def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int], fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]],
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Run the complete records-page operation scenario for ONE viewport/seed."""
    started = time.monotonic()
    spec = fixture["records_scenario"]
    world = fixture["world_db"]
    port = int(acc.server.port)
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    rec_ids = spec["record_ids"]
    a1, a2, b1 = int(rec_ids["a1"]), int(rec_ids["a2"]), int(rec_ids["b1"])
    template_a = int(spec["template_a_id"])
    acct_a, group_a = int(spec["scope_ids"]["account_a"]), int(spec["scope_ids"]["group_a"])
    group_b = int(spec["scope_ids"]["group_b"])
    to_v = int(spec["to_template_version"])
    from_v = int(spec["from_template_version"])
    entity_names = spec["entity_names"]
    group_names = spec["group_names"]
    title_a1, title_a2, title_b1 = spec["record_titles"]["a1"], spec["record_titles"]["a2"], spec["record_titles"]["b1"]

    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    current_step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None

    def record(check_id: str, ok: Any, evidence: Any = "") -> bool:
        good = bool(ok)
        checks.append({"id": check_id, "ok": good, "evidence": _short(evidence, 600)})
        if not good:
            failures.append({"check": check_id, "evidence": _short(evidence, 600)})
        return good

    def require(check_id: str, ok: Any, message: str = "", evidence: Any = "") -> None:
        ev = evidence if evidence not in (None, "") else (message or check_id)
        if not record(check_id, ok, ev):
            raise _RecordsFailure(check_id, message or "状态与预期不符", ev, recorded=True)

    def active_info() -> dict[str, Any] | None:
        return page.evaluate(ACTIVE_INFO_JS)

    def wait_until(predicate: Callable[[], Any], what: str, check_id: str) -> Any:
        deadline = time.monotonic() + timeout_s
        last: Any = None
        while time.monotonic() < deadline:
            try:
                got = predicate()
                if got:
                    return got
                last = got
            except Exception as exc:
                last = exc
            try:
                page.wait_for_timeout(50)
            except Exception:
                time.sleep(0.05)
        raise _RecordsFailure(check_id, "等待超时：" + what, {"what": what, "last": _short(last, 300)})

    def tab_until(selector: str, max_presses: int, check_id: str) -> dict[str, Any]:
        for _ in range(max_presses):
            page.keyboard.press("Tab")
            matched = page.evaluate(
                "(sel) => { const a=document.activeElement; return !!(a && a.matches && a.matches(sel)); }", selector
            )
            if matched:
                return active_info() or {}
        raise _RecordsFailure(check_id, "Tab 未能在限定次数内到达控件", {
            "selector": selector, "max_presses": max_presses, "active": _short(active_info(), 300)})

    def options_of(selector: str) -> list[dict[str, str]]:
        return page.locator(selector).evaluate(
            "el => Array.from(el.options || []).map(o => ({value: String(o.value), text: String(o.textContent || '')}))"
        )

    def select_by_name(selector: str, name: str, check_id: str) -> dict[str, str]:
        opts = options_of(selector)
        matches = [o for o in opts if name in o["text"]]
        require(check_id + ".option_by_name", len(matches) == 1, "按可见名称应唯一定位选项：" + name,
                {"selector": selector, "name": name, "matches": matches[:4], "options": opts[:14]})
        opt = matches[0]
        try:
            page.locator(selector).select_option(label=opt["text"])
        except Exception as exc:
            raise _RecordsFailure(check_id + ".select_option",
                                  "按可见名称选择失败：" + type(exc).__name__ + ": " + str(exc)[:200],
                                  {"selector": selector, "label": opt["text"]})
        actual = page.locator(selector).input_value()
        require(check_id + ".bound", actual == opt["value"], "按名称选择后绑定值应与该选项一致",
                {"selector": selector, "chosen_text": opt["text"], "value": actual, "expected": opt["value"]})
        return opt

    def statuses(suffix: str) -> list[int]:
        if logs is None:
            return []
        return [int(r.get("status") or 0) for r in logs.responses
                if str(r.get("method") or "").upper() == "POST" and str(r.get("path") or "").endswith(suffix)]

    def proposals_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT id,action_type,target_object_id,base_version,payload_json,review_status "
                                   "FROM proposals ORDER BY id")

    def records_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT o.id,o.status AS object_status,o.version,r.template_id,r.template_version,"
                                   "r.title,r.summary,r.values_json FROM objects o JOIN records r ON r.object_id=o.id "
                                   "WHERE o.object_type='record' ORDER BY o.id")

    def record_row(rid: int) -> dict[str, Any]:
        rows = _sqlite_rows(world, "SELECT o.id,o.status AS object_status,o.version,r.template_id,r.template_version,"
                                   "r.title,r.summary,r.values_json FROM objects o JOIN records r ON r.object_id=o.id "
                                   "WHERE o.object_type='record' AND o.id=?", (int(rid),))
        if len(rows) != 1:
            raise _RecordsFailure("records.db.record_row", "合成世界中未找到唯一记录 " + str(rid), rows)
        return rows[0]

    def pending_record_creates() -> list[dict[str, Any]]:
        out = []
        for row in proposals_rows():
            if row.get("review_status") != "pending" or row.get("action_type") != "create_object":
                continue
            payload = _json_loads(row.get("payload_json"), {})
            if isinstance(payload, dict) and payload.get("object_type") == "record":
                out.append({"row": row, "payload": payload})
        return out

    def pending_upgrades(rid: int | None = None) -> list[dict[str, Any]]:
        out = []
        for row in proposals_rows():
            if row.get("review_status") != "pending" or row.get("action_type") != "update_object":
                continue
            payload = _json_loads(row.get("payload_json"), {})
            fields = payload.get("fields") if isinstance(payload, dict) else None
            up = fields.get("record_upgrade") if isinstance(fields, dict) else None
            if not isinstance(up, dict):
                continue
            if rid is not None and int(row.get("target_object_id") or 0) != int(rid):
                continue
            out.append({"row": row, "payload": payload, "fields": fields, "binding": up})
        return out

    def capture_detail(step: str, message: str) -> dict[str, Any]:
        detail: dict[str, Any] = {"step": step, "message": _short(message, 600)}
        if page is not None:
            try:
                detail["url"] = page.url
            except Exception:
                pass
            try:
                detail["flash"] = _short(page.locator("#records-flash").inner_text(timeout=800), 600)
            except Exception:
                pass
            try:
                detail["active_element"] = page.evaluate(
                    "() => { const a=document.activeElement; return a ? {tag:a.tagName,id:a.id||'',"
                    "text:(a.innerText||'').trim().slice(0,80)} : null }"
                )
            except Exception:
                pass
            try:
                detail["body_excerpt"] = _short(page.locator("body").inner_text(timeout=1200), 1600)
            except Exception:
                pass
            try:
                shot = _save_failure_screenshot(acc, page, viewport_name, step)
                if shot:
                    detail["screenshot"] = shot
            except Exception:
                pass
        if logs is not None:
            detail["page_errors"] = list(logs.page_errors)[:5]
            detail["console_errors"] = list(logs.console_errors)[:5]
            detail["failed_requests"] = list(logs.failed_requests)[:5]
            detail["last_responses"] = [{"method": r.get("method"), "path": r.get("path"), "status": r.get("status")}
                                        for r in list(logs.responses)[-12:]]
            detail["last_requests"] = [{"method": r.get("method"), "path": r.get("path")}
                                       for r in list(logs.requests)[-12:]]
        return detail

    failure_detail: dict[str, Any] | None = None
    try:
        current_step = "isolated_context"
        ctx, ws_guarded = acc.new_isolated_context((int(viewport[0]), int(viewport[1])))
        require("records.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("records.context.websocket_guard_installed", bool(ws_guarded),
                "route_web_socket 守卫不可用，无法证明非本端口 WebSocket 被阻止", {"web_socket_route": bool(ws_guarded)})

        current_step = "boot_records_page"
        page, logs = acc._new_page((int(viewport[0]), int(viewport[1])), context=ctx)
        response = page.goto(acc.server.base_url + "/records", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("records.boot.http_200", response is not None and int(response.status) == 200,
                "记录页应返回 HTTP 200", {"status": getattr(response, "status", None), "url": page.url})
        wait_until(lambda: page.evaluate(BOOT_RECORDS_JS), "records page boot", "records.boot.dom_ready")
        require("records.boot.scope_options_present", page.locator("#records-scope option").count() >= 3,
                "账号与群选择器应列出授权范围", {"options": options_of("#records-scope")[:6]})
        require("records.boot.group_a_selected", group_names["a"] in page.locator("#records-scope option:checked").inner_text(),
                "默认范围应为合成 A 群", page.locator("#records-scope option:checked").inner_text()[:200])
        require("records.boot.group_a_rows_listed",
                page.locator(f"button.records-row[data-record-id='{a1}']").count() == 1
                and page.locator(f"button.records-row[data-record-id='{a2}']").count() == 1
                and page.locator(f"button.records-row[data-record-id='{b1}']").count() == 0,
                "A 群应只列出本群的两条合成记录", page.locator("#record-list").inner_text()[:400])
        require("records.boot.upgrade_badge_visible",
                page.locator(f"button.records-row[data-record-id='{a1}'] .records-upgrade-badge").count() == 1,
                "v1 绑定记录应显示“可升级模板”标记，说明同一模板已存在启用 head v2")
        baseline_records = records_rows()
        baseline_proposals = proposals_rows()
        require("records.boot.baseline_pending_only_fixture_template",
                len(pending_upgrades()) == 0 and len(pending_record_creates()) == 0
                and sum(1 for r in baseline_proposals if r["review_status"] == "pending") == 1,
                "初始待审应只有夹具的待审模板，无记录或升级提案",
                {"pending": [{"id": r["id"], "action": r["action_type"]} for r in baseline_proposals if r["review_status"] == "pending"]})

        # ── 1. Keyboard entry, visible focus, Enter opens the record ────────────
        current_step = "keyboard_focus"
        before_tab = active_info() or {}
        page.keyboard.press("Tab")
        first = active_info() or {}
        require("records.keyboard.first_tab_reaches_skip_link",
                first.get("id") == "skip" and str(first.get("tag") or "").upper() == "A",
                "首次 Tab 应聚焦“跳到正文”链接", {"before": before_tab, "first": first})
        require("records.keyboard.skip_link_focus_visible_in_viewport",
                bool(first.get("inViewport")) and _visible_focus(first),
                "跳到正文链接键盘聚焦时必须进入视口并显示焦点轮廓/阴影", first)
        scope_focus = tab_until("#records-scope", 160, "records.keyboard.tab_reaches_scope_select")
        require("records.keyboard.scope_select_focus_visible",
                bool(scope_focus.get("inViewport")) and _visible_focus(scope_focus),
                "账号与群选择器键盘聚焦时应在视口内并有可见焦点", scope_focus)
        row_selector = f"button.records-row[data-record-id='{a1}']"
        row_focus = tab_until(row_selector, 200, "records.keyboard.tab_reaches_record_row")
        require("records.keyboard.record_row_focus_visible",
                bool(row_focus.get("inViewport")) and _visible_focus(row_focus),
                "记录行键盘聚焦时应有可见焦点", row_focus)
        page.keyboard.press("Enter")
        wait_until(lambda: page.locator("#record-upgrade-start").count() == 1
                   and page.locator("#record-detail h3").count() == 1
                   and page.locator("#record-detail h3").first.inner_text().strip() == title_a1,
                   "Enter on focused record row opens detail", "records.keyboard.enter_opens_detail_wait")
        require("records.keyboard.enter_opens_record_detail",
                page.locator("#record-detail h3").first.inner_text().strip() == title_a1,
                "键盘 Enter 应打开聚焦记录详情", page.locator("#record-detail h3").first.inner_text()[:160])
        require("records.no_navigation_off_records",
                page.url.split("?")[0] == acc.server.base_url + "/records",
                "打开记录只应更新同页 query，不应跳到其他来源", page.url[:200])

        # ── 2. Real upgrade preview + submit on record a1 (v1 -> v2) ────────────
        current_step = "upgrade_a1_open_form"
        detail_text = page.locator("#record-detail").inner_text()
        require("records.upgrade.a1_old_binding_shown_v1_head_v2",
                f" v{from_v}（模板状态 active，当前 head v{to_v}）" in detail_text,
                "打开记录时应说明其仍绑定 v1、模板 head 为 v2", detail_text[:300])
        entry = page.locator("#record-upgrade-start")
        require("records.upgrade.a1_entry_button_by_name",
                entry.is_visible() and f"升级到模板 v{to_v}" in entry.inner_text(),
                "升级入口应可见并按 head 版本命名", entry.inner_text()[:120])
        entry.click()
        wait_until(lambda: page.locator("#upgrade-editor-form").is_visible(), "upgrade form opens",
                   "records.upgrade.a1.form_open_wait")
        require("records.upgrade.a1.prefilled_title_and_owner",
                page.locator("#upgrade-title").input_value() == title_a1
                and page.locator("#upgrade-editor-form [data-record-field='owner'] [data-value-field='owner']").input_value() == "张三（合成）"
                and page.locator("#upgrade-editor-form [data-record-field='status'] [data-value-field='status']").input_value() == "已核对",
                "升级表单应预填原记录标题、负责人和状态", {
                    "title": page.locator("#upgrade-title").input_value()[:120],
                    "owner": page.locator("#upgrade-editor-form [data-record-field='owner'] [data-value-field='owner']").input_value(),
                    "status": page.locator("#upgrade-editor-form [data-record-field='status'] [data-value-field='status']").input_value(),
                })
        removed_box = page.locator("#record-upgrade-removed-warning")
        require("records.upgrade.a1.removed_field_warning_explicit",
                removed_box.count() == 1 and spec["removed_field"] in removed_box.inner_text(),
                "目标 v2 移除旧 checklist 字段时表单应显式警告旧值保留", removed_box.inner_text()[:220] if removed_box.count() else "")

        current_step = "upgrade_a1_fill_inputs"
        page.locator("#upgrade-title").fill(A1_TITLE_NEW)
        page.locator("#upgrade-summary").fill(A1_SUMMARY_NEW)
        page.locator("#upgrade-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").fill(A1_REVIEW_OWNER)
        chosen_a1_next = select_by_name(
            "#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']",
            entity_names["a2"], "records.upgrade.a1.select_review_ref_by_name")
        a1_next_id = int(chosen_a1_next["value"])
        a1_ref_options = options_of("#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']")
        require("records.upgrade.a1.ref_options_are_named_entities",
                sum(1 for o in a1_ref_options if entity_names["a1"] in o["text"]) == 1
                and sum(1 for o in a1_ref_options if entity_names["a2"] in o["text"]) == 1
                and all((" · " in o["text"]) and ("（v" in o["text"]) for o in a1_ref_options if o["value"] != ""),
                "对象引用选项应按类型与名称展示，并按名称唯一匹配", a1_ref_options[:6])

        current_step = "upgrade_a1_preview"
        props_before_preview = proposals_rows()
        a1_before_preview = record_row(a1)
        preview_before = len(statuses("/api/records/record_upgrade_preview"))
        page.locator("#record-upgrade-preview-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_upgrade_preview")) > preview_before,
                   "upgrade preview POST observed", "records.upgrade.a1.preview_post_wait")
        require("records.upgrade.a1.preview_post_200", statuses("/api/records/record_upgrade_preview")[-1] == 200,
                "记录升级预览应通过本机服务 POST 返回 200", statuses("/api/records/record_upgrade_preview")[-3:])
        wait_until(lambda: page.locator("#record-upgrade-preview-result").is_visible()
                   and "升级预览通过" in page.locator("#record-upgrade-preview-result").inner_text(),
                   "upgrade preview result visible", "records.upgrade.a1.preview_result_wait")
        preview_text = page.locator("#record-upgrade-preview-result").inner_text()
        require("records.upgrade.a1.preview_shows_versions_and_difference",
                f"模板 v{from_v} → v{to_v}" in preview_text
                and f"记录版本 v{a1_before_preview['version']} → v{int(a1_before_preview['version']) + 1}" in preview_text
                and "复核负责人" in preview_text and A1_REVIEW_OWNER in preview_text and "复核交接词条" in preview_text,
                "升级预览应显示模板/记录版本迁移及新增复核字段的值变化", preview_text[:500])
        require("records.upgrade.a1.submit_button_enabled_after_preview",
                page.locator("#record-upgrade-submit-btn").is_enabled(), "预览校验通过后送审按钮应可用")
        require("records.upgrade.a1.preview_writes_no_proposal_or_record",
                proposals_rows() == props_before_preview and record_row(a1) == a1_before_preview,
                "仅预览时临时提案与正式记录都必须保持不变", {
                    "proposals_changed": len(proposals_rows()) - len(props_before_preview),
                    "record": {"version": record_row(a1)["version"], "template_version": record_row(a1)["template_version"]}})

        current_step = "upgrade_a1_submit"
        page.locator("#upgrade-rationale").fill(A1_RATIONALE)
        require("records.upgrade.a1.submit_button_still_enabled_after_rationale",
                page.locator("#record-upgrade-submit-btn").is_enabled(),
                "填写升级理由不得使已完成的当前预览失效")
        submit_before = len(statuses("/api/records/record_upgrade_submit"))
        pending_before_submit = len(pending_upgrades(a1))
        page.locator("#record-upgrade-submit-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_upgrade_submit")) > submit_before,
                   "upgrade submit POST observed", "records.upgrade.a1.submit_post_wait")
        require("records.upgrade.a1.submit_post_200", statuses("/api/records/record_upgrade_submit")[-1] == 200,
                "升级送审应通过本机服务 POST 返回 200", statuses("/api/records/record_upgrade_submit")[-3:])
        wait_until(lambda: page.locator("#records-flash").is_visible()
                   and "已生成升级模板提案" in page.locator("#records-flash").inner_text(),
                   "upgrade submit success flash", "records.upgrade.a1.submit_flash_wait")
        flash = page.locator("#records-flash").inner_text()
        match = re.search(r"#(\d+)", flash)
        a1_pid = int(match.group(1)) if match else None
        require("records.upgrade.a1.success_flash_with_inbox_link",
                a1_pid is not None and page.locator(f"#records-flash a[href='/inbox/{a1_pid}']").count() == 1
                and "批准前原模板绑定、旧值与历史保持不变" in flash,
                "成功闪报应给出真实提案编号/收件箱链接并声明批准前记录不变", flash[:300])
        pending_after_submit = pending_upgrades(a1)
        require("records.upgrade.a1.exactly_one_pending_upgrade_proposal",
                len(pending_after_submit) == pending_before_submit + 1
                and int(pending_after_submit[-1]["row"]["id"]) == a1_pid,
                "送审后应恰好新增一条待审升级提案，且编号与闪报一致",
                {"pending_ids": [int(p["row"]["id"]) for p in pending_after_submit], "flash_id": a1_pid})
        proposal = pending_after_submit[-1]
        fields = proposal["fields"] if isinstance(proposal["fields"], dict) else {}
        vals = fields.get("values") if isinstance(fields.get("values"), dict) else {}
        expected_binding = {"record_id": a1, "account_scope_id": acct_a, "group_scope_id": group_a,
                            "template_id": template_a, "from_template_version": from_v, "to_template_version": to_v}
        require("records.upgrade.a1.proposal_payload_binding_and_values",
                proposal["binding"] == expected_binding
                and int(proposal["row"]["base_version"] or 0) == int(a1_before_preview["version"])
                and fields.get("title") == A1_TITLE_NEW and fields.get("summary") == A1_SUMMARY_NEW
                and vals.get("review_owner") == A1_REVIEW_OWNER and vals.get("handover_next") == a1_next_id
                and vals.get("owner") == "张三（合成）" and vals.get("status") == "已核对"
                and spec["removed_field"] not in vals,
                "待审升级提案必须绑定准确记录版本/模板版本并携带填写值，旧移除字段不带入",
                {"binding": proposal["binding"], "base_version": proposal["row"]["base_version"],
                 "title": fields.get("title"), "keys": sorted(vals.keys())})
        a1_after_submit = record_row(a1)
        others_after_submit = [r for r in records_rows() if int(r["id"]) != a1]
        require("records.upgrade.a1.official_record_unchanged_before_approval",
                a1_after_submit == a1_before_preview
                and others_after_submit == [r for r in baseline_records if int(r["id"]) != a1],
                "升级送审只生成待审提案：正式记录 a1 的值/版本/模板绑定及其他正式记录全部不变",
                {"before": {"version": a1_before_preview["version"], "template_version": a1_before_preview["template_version"]},
                 "after": {"version": a1_after_submit["version"], "template_version": a1_after_submit["template_version"]}})

        # ── 3. New record form: choose template/references by visible name ──────
        current_step = "create_record_form"
        page.locator("#record-new").click()
        wait_until(lambda: page.locator("#record-template-select").is_visible() and page.locator("#record-editor-form").count() == 1,
                   "new record form opens", "records.create.form_open_wait")
        tpl_options = options_of("#record-template-select")
        require("records.create.template_options_use_names",
                len(tpl_options) == 1 and spec["template_a_name"] in tpl_options[0]["text"]
                and f"v{to_v}" in tpl_options[0]["text"],
                "新建表单的模板选择器应按模板名称和当前 head 版本展示", tpl_options[:4])
        chosen_tpl = select_by_name("#record-template-select", spec["template_a_name"], "records.create.select_template_by_name")
        require("records.create.selected_template_is_head_v2",
                int(chosen_tpl["value"]) == template_a and f"v{to_v}" in chosen_tpl["text"],
                "按名称选中的模板应为 A 模板当前 head v2", chosen_tpl)
        wait_until(lambda: page.locator("#record-editor-form [data-record-field='review_owner']").count() == 1
                   and page.locator("#record-editor-form [data-record-field='handover_next']").count() == 1
                   and page.locator("#record-editor-form [data-record-field='checklist']").count() == 0,
                   "template v2 fields rendered in create form", "records.create.template_fields_wait")

        current_step = "create_record_fill_by_name"
        page.locator("#record-title").fill(CREATE_TITLE)
        page.locator("#record-summary").fill(CREATE_SUMMARY)
        page.locator("#record-editor-form [data-record-field='owner'] [data-value-field='owner']").fill(CREATE_OWNER)
        page.locator("#record-editor-form [data-record-field='release_at'] [data-value-field='release_at']").fill(CREATE_RELEASE_AT)
        select_by_name("#record-editor-form [data-record-field='verified'] [data-value-field='verified']", "是",
                       "records.create.select_verified_by_label")
        select_by_name("#record-editor-form [data-record-field='status'] [data-value-field='status']", "已核对",
                       "records.create.select_status_by_label")
        chosen_handover = select_by_name("#record-editor-form [data-record-field='handover'] [data-value-field='handover']",
                                         entity_names["a1"], "records.create.select_handover_by_name")
        page.locator("#record-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").fill(CREATE_REVIEW_OWNER)
        chosen_next = select_by_name("#record-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']",
                                     entity_names["a2"], "records.create.select_handover_next_by_name")
        handover_id, handover_next_id = int(chosen_handover["value"]), int(chosen_next["value"])
        page.locator("#record-rationale").fill(CREATE_RATIONALE)
        page.locator("#record-evidence").fill(CREATE_EVIDENCE)
        require("records.create.typed_values_visible_in_form",
                page.locator("#record-title").input_value() == CREATE_TITLE
                and page.locator("#record-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").input_value() == CREATE_REVIEW_OWNER
                and page.locator("#record-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']").input_value() == str(handover_next_id),
                "新建表单输入值应原样保留在真实控件中")

        current_step = "create_record_preview_submit"
        props_before_create = proposals_rows()
        rec_before_create = records_rows()
        create_preview_before = len(statuses("/api/records/record_create_preview"))
        page.locator("#record-preview-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_create_preview")) > create_preview_before,
                   "record create preview POST observed", "records.create.preview_post_wait")
        require("records.create.preview_post_200", statuses("/api/records/record_create_preview")[-1] == 200,
                "新建记录预览应通过本机服务 POST 返回 200", statuses("/api/records/record_create_preview")[-3:])
        wait_until(lambda: page.locator("#record-preview-result").is_visible()
                   and "预览通过" in page.locator("#record-preview-result").inner_text(),
                   "record create preview visible", "records.create.preview_result_wait")
        require("records.create.preview_writes_no_proposal_or_record",
                proposals_rows() == props_before_create and records_rows() == rec_before_create,
                "新建预览只校验：临时提案/正式记录必须不变")
        create_submit_before = len(statuses("/api/records/record_create_submit"))
        pending_creates_before = len(pending_record_creates())
        page.locator("#record-submit-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_create_submit")) > create_submit_before,
                   "record create submit POST observed", "records.create.submit_post_wait")
        require("records.create.submit_post_200", statuses("/api/records/record_create_submit")[-1] == 200,
                "新建记录送审应通过本机服务 POST 返回 200", statuses("/api/records/record_create_submit")[-3:])
        wait_until(lambda: page.locator("#records-flash").is_visible()
                   and "已生成待审提案" in page.locator("#records-flash").inner_text(),
                   "record create success flash", "records.create.submit_flash_wait")
        create_flash = page.locator("#records-flash").inner_text()
        m_create = re.search(r"#(\d+)", create_flash)
        create_pid = int(m_create.group(1)) if m_create else None
        require("records.create.success_flash_with_inbox_link",
                create_pid is not None and page.locator(f"#records-flash a[href='/inbox/{create_pid}']").count() == 1,
                "新建成功闪报应给出真实提案编号与收件箱链接", create_flash[:300])
        pending_creates_after = pending_record_creates()
        require("records.create.exactly_one_pending_create_proposal",
                len(pending_creates_after) == pending_creates_before + 1
                and int(pending_creates_after[-1]["row"]["id"]) == create_pid,
                "新建送审应恰好新增一条待审 create_object(record) 提案",
                {"pending_ids": [int(p["row"]["id"]) for p in pending_creates_after], "flash_id": create_pid})
        create_proposal = pending_creates_after[-1]
        cpayload = create_proposal["payload"] if isinstance(create_proposal["payload"], dict) else {}
        cfields = cpayload.get("fields") if isinstance(cpayload.get("fields"), dict) else {}
        cvals = cfields.get("values") if isinstance(cfields.get("values"), dict) else {}
        require("records.create.proposal_payload_uses_named_selection",
                int(cpayload.get("scope_id") or 0) == group_a and cpayload.get("object_type") == "record"
                and int(cfields.get("template_id") or 0) == template_a and int(cfields.get("template_version") or 0) == to_v
                and cfields.get("title") == CREATE_TITLE and cfields.get("summary") == CREATE_SUMMARY
                and cvals.get("owner") == CREATE_OWNER and cvals.get("release_at") == CREATE_RELEASE_AT
                and cvals.get("verified") is True and cvals.get("status") == "已核对"
                and cvals.get("handover") == handover_id and cvals.get("review_owner") == CREATE_REVIEW_OWNER
                and cvals.get("handover_next") == handover_next_id and spec["removed_field"] not in cvals,
                "待审新建提案应绑定 A 群/模板 v2 并包含按名称选择所得引用及填写值",
                {"scope_id": cpayload.get("scope_id"), "template": [cfields.get("template_id"), cfields.get("template_version")],
                 "title": cfields.get("title"), "values": {k: cvals.get(k) for k in ("owner", "status", "verified", "review_owner", "handover", "handover_next")}})
        require("records.create.official_records_unchanged_before_approval",
                records_rows() == rec_before_create,
                "新建记录送审只生成待审提案：正式记录集合/数量/内容全部不变",
                {"official_record_count": len(records_rows()), "before_count": len(rec_before_create)})

        # ── 4. Second record: preview, external concurrent change, conflict keeps inputs ──
        current_step = "conflict_open_a2"
        page.locator(f"button.records-row[data-record-id='{a2}']").click()
        wait_until(lambda: page.locator("#record-upgrade-start").count() == 1
                   and page.locator("#record-detail h3").count() == 1
                   and page.locator("#record-detail h3").first.inner_text().strip() == title_a2,
                   "second record detail opens", "records.conflict.open_a2_wait")
        require("records.conflict.a2_old_binding_shown",
                f" v{from_v}（模板状态 active，当前 head v{to_v}）" in page.locator("#record-detail").inner_text(),
                "第二条记录应仍绑定 v1 且显示可升级到 head v2")
        page.locator("#record-upgrade-start").click()
        wait_until(lambda: page.locator("#upgrade-editor-form").is_visible()
                   and page.locator("#upgrade-title").input_value() == title_a2,
                   "second upgrade form opens", "records.conflict.a2_form_open_wait")
        require("records.conflict.a2_removed_warning_explicit",
                page.locator("#record-upgrade-removed-warning").count() == 1
                and spec["removed_field"] in page.locator("#record-upgrade-removed-warning").inner_text(),
                "第二条记录的升级表单同样应显示移除旧字段警告")
        page.locator("#upgrade-title").fill(A2_CONFLICT_TITLE)
        page.locator("#upgrade-summary").fill(A2_CONFLICT_SUMMARY)
        page.locator("#upgrade-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").fill(A2_CONFLICT_REVIEW_OWNER)
        chosen_a2_next = select_by_name(
            "#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']",
            entity_names["a4"], "records.conflict.select_ref_by_name")
        a2_next_id = int(chosen_a2_next["value"])
        preview2_before = len(statuses("/api/records/record_upgrade_preview"))
        a2_before_preview = record_row(a2)
        page.locator("#record-upgrade-preview-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_upgrade_preview")) > preview2_before,
                   "a2 upgrade preview POST observed", "records.conflict.preview_post_wait")
        require("records.conflict.a2_preview_post_200", statuses("/api/records/record_upgrade_preview")[-1] == 200,
                "第二条记录的升级预览应返回 200", statuses("/api/records/record_upgrade_preview")[-3:])
        wait_until(lambda: page.locator("#record-upgrade-preview-result").is_visible()
                   and "升级预览通过" in page.locator("#record-upgrade-preview-result").inner_text()
                   and page.locator("#record-upgrade-submit-btn").is_enabled(),
                   "a2 preview result ready", "records.conflict.preview_result_wait")
        page.locator("#upgrade-rationale").fill(A2_CONFLICT_RATIONALE)
        require("records.conflict.a2_preview_ready_for_submit", page.locator("#record-upgrade-submit-btn").is_enabled(),
                "第二条记录预览后应可提交，随后模拟外部并发修订")

        current_step = "conflict_external_update"
        pending_upgrades_before_ext = pending_upgrades(a2)
        pending_creates_before_ext = pending_record_creates()
        external = force_record_update(fixture, a2, new_title=A2_EXTERNAL_TITLE, new_owner=A2_EXTERNAL_OWNER)
        a2_after_external = record_row(a2)
        require("records.conflict.external_concurrent_update_applied",
                int(external.get("version") or 0) == int(a2_before_preview["version"]) + 1
                and int(a2_after_external["version"]) == int(a2_before_preview["version"]) + 1
                and a2_after_external["title"] == A2_EXTERNAL_TITLE
                and a2_after_external["template_version"] == from_v
                and json.loads(a2_after_external["values_json"]).get("owner") == A2_EXTERNAL_OWNER,
                "夹具应模拟另一管理员已批准修订：记录版本+1、标题/负责人已变但仍绑定模板 v1",
                {"external": external, "version": a2_after_external["version"],
                 "title": a2_after_external["title"], "template_version": a2_after_external["template_version"]})
        require("records.conflict.external_update_creates_no_upgrade_proposal",
                pending_upgrades(a2) == pending_upgrades_before_ext and pending_record_creates() == pending_creates_before_ext,
                "外部普通修订不应产生升级提案或新建提案")
        require("records.conflict.inputs_survive_external_update_before_submit",
                page.locator("#upgrade-title").input_value() == A2_CONFLICT_TITLE
                and page.locator("#upgrade-summary").input_value() == A2_CONFLICT_SUMMARY
                and page.locator("#upgrade-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").input_value() == A2_CONFLICT_REVIEW_OWNER
                and page.locator("#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']").input_value() == str(a2_next_id)
                and page.locator("#upgrade-rationale").input_value() == A2_CONFLICT_RATIONALE,
                "外部数据库变化不应自动改写本页正在填写的升级输入")

        current_step = "conflict_submit_rejected"
        conflict_pending_before = len(pending_upgrades(a2))
        conflict_submit_before = len(statuses("/api/records/record_upgrade_submit"))
        page.locator("#record-upgrade-submit-btn").click()
        wait_until(lambda: len(statuses("/api/records/record_upgrade_submit")) > conflict_submit_before,
                   "conflict upgrade submit POST observed", "records.conflict.submit_post_wait")
        conflict_statuses = statuses("/api/records/record_upgrade_submit")
        require("records.conflict.submit_post_rejected_409", conflict_statuses[-1] == 409,
                "并发修订后旧预览校验和送审必须被本机服务以 409 拒绝", conflict_statuses[-4:])
        wait_until(lambda: page.locator("#records-flash").is_visible()
                   and "操作未完成" in page.locator("#records-flash").inner_text(),
                   "conflict error flash visible", "records.conflict.error_flash_wait")
        conflict_flash = page.locator("#records-flash").inner_text()
        require("records.conflict.error_flash_explains_version_conflict",
                "记录版本冲突" in conflict_flash and "operation" not in conflict_flash.lower(),
                "冲突闪报应明确指出记录版本冲突", conflict_flash[:300])
        require("records.conflict.inputs_retained_after_conflict",
                page.locator("#upgrade-title").input_value() == A2_CONFLICT_TITLE
                and page.locator("#upgrade-summary").input_value() == A2_CONFLICT_SUMMARY
                and page.locator("#upgrade-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").input_value() == A2_CONFLICT_REVIEW_OWNER
                and page.locator("#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']").input_value() == str(a2_next_id)
                and page.locator("#upgrade-rationale").input_value() == A2_CONFLICT_RATIONALE,
                "409 冲突必须完整保留标题、摘要、复核负责人、按名称选中的复核交接词条与升级理由",
                {"title": page.locator("#upgrade-title").input_value(),
                 "summary": page.locator("#upgrade-summary").input_value(),
                 "review_owner": page.locator("#upgrade-editor-form [data-record-field='review_owner'] [data-value-field='review_owner']").input_value(),
                 "handover_next": page.locator("#upgrade-editor-form [data-record-field='handover_next'] [data-value-field='handover_next']").input_value(),
                 "rationale": page.locator("#upgrade-rationale").input_value()})
        require("records.conflict.preview_invalidated_after_conflict",
                page.locator("#record-upgrade-submit-btn").is_disabled()
                and not page.locator("#record-upgrade-preview-result").is_visible(),
                "冲突后旧预览必须失效：送审按钮禁用且旧预览隐藏",
                {"submit_disabled": page.locator("#record-upgrade-submit-btn").is_disabled(),
                 "preview_visible": page.locator("#record-upgrade-preview-result").is_visible()})
        require("records.conflict.no_upgrade_proposal_written_on_conflict",
                len(pending_upgrades(a2)) == conflict_pending_before and pending_upgrades(a2) == [],
                "冲突拒绝不得写入任何 a2 升级提案",
                {"pending_upgrades": len(pending_upgrades(a2))})
        a2_after_conflict = record_row(a2)
        require("records.conflict.official_record_keeps_only_external_update",
                a2_after_conflict == a2_after_external
                and a2_after_conflict["template_version"] == from_v
                and A2_CONFLICT_REVIEW_OWNER not in a2_after_conflict["values_json"]
                and A2_CONFLICT_TITLE not in a2_after_conflict["title"],
                "冲突后正式记录应只保留外部并发更新，绝不能写入本页未送审的升级输入",
                {"title": a2_after_conflict["title"], "version": a2_after_conflict["version"],
                 "template_version": a2_after_conflict["template_version"]})

        # ── 5. Switch group with the conflict form/input still present: isolation ──
        current_step = "scope_switch_isolation"
        proposals_before_switch = proposals_rows()
        records_before_switch = records_rows()
        require("records.scope.conflict_form_present_before_switch",
                page.locator("#upgrade-editor-form").count() == 1
                and page.locator("#upgrade-title").input_value() == A2_CONFLICT_TITLE,
                "切群前冲突表单及保留输入仍在当前 A 群页面")
        scope_live_before = page.locator("#records-scope").input_value()
        chosen_group_b = select_by_name("#records-scope", group_names["b"], "records.scope.switch_to_group_b_by_name")
        require("records.scope.group_b_value_differs",
                chosen_group_b["value"] == f"{int(spec['scope_ids']['account_a'])}/{group_b}"
                and chosen_group_b["value"] != scope_live_before,
                "按群名称应选中 A 账号下的 B 群范围", chosen_group_b)
        wait_until(lambda: group_names["b"] in page.locator("#records-scope option:checked").inner_text()
                   and page.locator(f"button.records-row[data-record-id='{b1}']").count() == 1
                   and page.locator(f"button.records-row[data-record-id='{a1}']").count() == 0,
                   "group B catalog rendered", "records.scope.group_b_loaded_wait")
        require("records.scope.group_b_only_lists_own_record",
                page.locator("#record-list button.records-row").count() == 1
                and page.locator(f"button.records-row[data-record-id='{b1}']").count() == 1
                and page.locator(f"button.records-row[data-record-id='{a2}']").count() == 0,
                "切到 B 群后记录列表只能包含 B 群自己的记录", page.locator("#record-list").inner_text()[:400])
        b_row_text = page.locator(f"button.records-row[data-record-id='{b1}']").inner_text()
        require("records.scope.group_b_record_visible_by_own_content",
                title_b1 in b_row_text or "周末读书会值班记录" in b_row_text,
                "B 群列表应显示其自身合成记录", b_row_text[:260])
        detail_after_switch = page.locator("#record-detail").inner_text()
        body_after_switch = page.locator("body").inner_text()
        require("records.scope.group_a_detail_and_conflict_inputs_not_carried",
                "已切换账号与群" in detail_after_switch
                and page.locator("#upgrade-editor-form").count() == 0
                and page.locator("#upgrade-title").count() == 0
                and page.locator("#upgrade-summary").count() == 0
                and A2_CONFLICT_TITLE not in detail_after_switch
                and A2_CONFLICT_REVIEW_OWNER not in body_after_switch
                and title_a1 not in page.locator("#record-list").inner_text(),
                "切群必须清空 A 群详情与全部升级输入，不得把冲突草稿带入 B 群", detail_after_switch[:260])
        require("records.scope.flash_cleared_and_pending_shows_group_b",
                not page.locator("#records-flash").is_visible()
                and page.locator("#records-flash").inner_text().strip() == ""
                and "1" in page.locator("#records-pending-link").inner_text(),
                "切群后旧闪报应清除，待审计数应来自 B 群自身的夹具待审模板",
                {"flash_visible": page.locator("#records-flash").is_visible(),
                 "pending_link": page.locator("#records-pending-link").inner_text()})
        require("records.scope.read_only_switch_does_not_write",
                proposals_rows() == proposals_before_switch and records_rows() == records_before_switch,
                "只读换群不应新增/修改任何提案或正式记录")
        require("records.scope.no_upgrade_proposal_for_a2_after_switch",
                pending_upgrades(a2) == [], "换群后 A2 仍无升级提案")

        chosen_group_a = select_by_name("#records-scope", group_names["a"], "records.scope.switch_back_group_a_by_name")
        require("records.scope.group_a_value_restored",
                chosen_group_a["value"] == f"{int(spec['scope_ids']['account_a'])}/{group_a}", "应可再按名称切回 A 群", chosen_group_a)
        wait_until(lambda: group_names["a"] in page.locator("#records-scope option:checked").inner_text()
                   and page.locator(f"button.records-row[data-record-id='{a1}']").count() == 1
                   and page.locator(f"button.records-row[data-record-id='{a2}']").count() == 1
                   and page.locator(f"button.records-row[data-record-id='{b1}']").count() == 0,
                   "group A catalog rendered again", "records.scope.group_a_reload_wait")
        a2_row_after_return = page.locator(f"button.records-row[data-record-id='{a2}']").inner_text()
        require("records.scope.group_b_record_not_in_group_a_after_return",
                page.locator("#record-list button.records-row").count() == 2
                and title_b1 not in page.locator("#record-list").inner_text(),
                "切回 A 群后不得残留 B 群记录", page.locator("#record-list").inner_text()[:400])
        require("records.scope.returned_group_a_shows_external_record_without_conflict_draft",
                A2_EXTERNAL_TITLE in a2_row_after_return
                and A2_CONFLICT_TITLE not in page.locator("body").inner_text()
                and page.locator("#upgrade-editor-form").count() == 0
                and "已切换账号与群" in page.locator("#record-detail").inner_text(),
                "切回 A 群应显示外部并发更新后的正式记录标题，且不恢复先前未提交的冲突输入",
                {"a2_row": a2_row_after_return[:260], "detail": page.locator("#record-detail").inner_text()[:200]})
        require("records.scope.switch_round_trip_does_not_write",
                proposals_rows() == proposals_before_switch and records_rows() == records_before_switch,
                "切到 B 群再切回 A 群的只读换群不应更改任何提案或正式记录",
                {"proposals_same": proposals_rows() == proposals_before_switch,
                 "records_same": records_rows() == records_before_switch})

        # ── 6. Final HTTP/console/network invariants ────────────────────────────
        current_step = "final_invariants"
        posts = [{"method": str(r.get("method") or ""), "path": str(r.get("path") or ""), "status": int(r.get("status") or 0)}
                 for r in logs.responses if str(r.get("method") or "").upper() == "POST"]
        counts = {
            "create_preview_200": sum(1 for s in statuses("/api/records/record_create_preview") if s == 200),
            "create_submit_200": sum(1 for s in statuses("/api/records/record_create_submit") if s == 200),
            "upgrade_preview_200": sum(1 for s in statuses("/api/records/record_upgrade_preview") if s == 200),
            "upgrade_submit_200": sum(1 for s in statuses("/api/records/record_upgrade_submit") if s == 200),
            "upgrade_submit_409": sum(1 for s in statuses("/api/records/record_upgrade_submit") if s == 409),
        }
        require("records.http.real_local_service_post_chain_observed",
                counts["create_preview_200"] >= 2 and counts["create_submit_200"] == 1
                and counts["upgrade_preview_200"] >= 2 and counts["upgrade_submit_200"] == 1
                and counts["upgrade_submit_409"] == 1,
                "应真实观测到本机服务 POST 链：新建预览×2/送审、升级预览×2/送审 200、冲突送审 409",
                {"post_counts": counts, "post_total": len(posts)})
        bad_urls = [str(r.get("url") or "") for r in logs.requests
                    if not _is_local_http(str(r.get("url") or ""), port)]
        require("records.network.requests_only_local_loopback_port", not bad_urls,
                "页面所有请求必须只指向本视口临时 127.0.0.1 端口", {"bad_urls": bad_urls[:3], "total": len(logs.requests)})
        require("records.network.external_network_attempts_zero", not acc.external_attempts,
                "不得出现任何外部/非本端口 HTTP 或 WebSocket 尝试", list(acc.external_attempts)[:4])
        require("records.runtime.no_page_or_console_errors",
                not logs.page_errors and not logs.console_errors,
                "真实操作全流程不得出现未捕获页面异常或 console error",
                {"page_errors": list(logs.page_errors)[:3], "console_errors": list(logs.console_errors)[:3]})
        require("records.runtime.no_failed_network_requests", not logs.failed_requests,
                "不得有网络层失败请求", list(logs.failed_requests)[:3])

        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("records.cleanup.isolated_context_closed", bool(closed),
                "本视口的隔离浏览器上下文必须在报告前关闭", {"closed": bool(closed)})

    except _RecordsFailure as exc:
        evidence = exc.evidence if exc.evidence not in (None, "") else exc.message
        if exc.recorded:
            for item in reversed(failures):
                if item.get("check") == exc.check_id:
                    item.setdefault("message", _short(exc.message, 500))
                    break
        else:
            checks.append({"id": exc.check_id, "ok": False, "evidence": _short(evidence, 600)})
            failures.append({"check": exc.check_id, "message": _short(exc.message, 500), "evidence": _short(evidence, 500)})
        failure_detail = capture_detail(current_step, exc.message + " | " + str(_short(evidence, 400)))
    except Exception as exc:  # unexpected automation error: keep reproducible detail, fail this viewport only
        cid = "records." + current_step + ".unexpected_error"
        msg = type(exc).__name__ + ": " + str(exc)
        checks.append({"id": cid, "ok": False, "evidence": _short(msg, 600)})
        failures.append({"check": cid, "message": _short(msg, 500), "evidence": _short(traceback.format_exc(limit=4), 500)})
        failure_detail = capture_detail(current_step, msg)
    finally:
        if ctx is not None:
            try:
                acc.close_isolated_context(ctx)
            except Exception:
                pass

    posts = [{"method": str(r.get("method") or ""), "path": str(r.get("path") or ""), "status": int(r.get("status") or 0)}
             for r in (logs.responses if logs is not None else [])
             if str(r.get("method") or "").upper() == "POST"]
    ok = not failures and bool(checks) and all(c.get("ok") for c in checks)
    status = "passed" if ok else "failed"
    return {
        "ok": ok,
        "status": status,
        "viewport": viewport_name,
        "checks": checks,
        "failures": failures,
        "failure_detail": failure_detail,
        "requests": {
            "post_count": len(posts),
            "posts": posts,
            "total_requests": len(logs.requests) if logs is not None else 0,
            "external_network_attempts": list(acc.external_attempts),
        },
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
