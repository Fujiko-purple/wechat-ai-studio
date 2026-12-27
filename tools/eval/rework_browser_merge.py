"""R8 --scenario reorg-merge: real headless-browser ordinary merge on /reorganize.

Executed only by tools/eval/rework_browser.py --scenario reorg-merge against a
fresh temporary baseline synthetic world/index/worklog per viewport (seed_fixture).
Never starts Chromium by itself: the caller passes an open BrowserAcceptance-like
object plus its independent per-viewport fixture.

All selections are made through ordinary visible controls by name (no filling the
plan JSON or object IDs): search the two synthetic entities by canonical name,
activate "设为保留对象" with keyboard Enter, choose "设为并入对象", pick field
destinations by their visible labels, run the explicit same-topic trial, ordinary
preview, save draft and submit draft. Assertions check the real local-service POST
bodies/statuses, pending proposal/changeset rows, unchanged official objects, and
question/trial invalidation on A -> B -> A scope switches.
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

SCENARIO_NAME = "reorg-merge"
RETAIN_NAME = "发布前交接核对清单"
ABSORB_NAME = "回滚步骤与责任人表"
QUESTIONS_FIRST = ["发布前交接核对清单", "回滚步骤与责任人表"]
QUESTIONS_FINAL = ["发布前交接核对清单", "回滚步骤与责任人表", "交接清单 回滚步骤 负责人"]
EXPECTED_TRIAL_STATUS = "no_benefit"

BOOT_REORG_JS = (
    "() => { const s=document.getElementById('reorg-scope'); const l=document.getElementById('reorg-list');"
    " const ol=document.getElementById('reorg-object-list'); const st=document.getElementById('reorg-object-list-status');"
    " return !!(s&&!s.disabled&&s.options.length>=4&&String(s.value)!==''&&l&&!l.textContent.includes('正在加载')"
    " &&ol&&ol.querySelector('article.reorg-object-card')&&st&&st.textContent.includes('个可合并对象')"
    " &&!st.textContent.includes('正在查找')); }"
)
ACTIVE_INFO_JS = (
    "() => { const a=document.activeElement; if(!a) return null; const s=getComputedStyle(a);"
    " const r=a.getBoundingClientRect(); return {id:a.id||'', tag:a.tagName, href:a.getAttribute('href'),"
    " text:(a.innerText||a.getAttribute('aria-label')||'').trim().slice(0,120), outlineStyle:s.outlineStyle,"
    " outlineWidth:s.outlineWidth, boxShadow:s.boxShadow, rect:{x:Math.round(r.x),y:Math.round(r.y),"
    " w:Math.round(r.width),h:Math.round(r.height)}, inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
)
OVERFLOW_JS = (
    "() => { const de=document.documentElement, b=document.body, vw=de.clientWidth;"
    " return {viewportWidth:vw, documentScrollWidth:de.scrollWidth, bodyScrollWidth:b.scrollWidth}; }"
)


class _MergeFailure(AssertionError):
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
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", "reorg-merge-" + step)[:90]
        target = target_dir / (safe + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(target), full_page=True)
        return str(target) if target.exists() else None
    except Exception:
        return None


def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int], fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]] | None = None,
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Run the complete ordinary-merge browser scenario for ONE viewport/seed."""
    started = time.monotonic()
    world = fixture["world_db"]
    port = int(acc.server.port)
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    acct_a = int(fixture["accounts"]["a"])
    group_a, group_b = int(fixture["groups"]["a"]), int(fixture["groups"]["b"])
    vp_w, vp_h = int(viewport[0]), int(viewport[1])

    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    current_step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None
    retain_id = absorb_id = 0
    retain_ver = absorb_ver = 0
    baseline_official: dict[str, Any] = {}
    baseline_proposals: list[dict[str, Any]] = []
    baseline_changesets: list[dict[str, Any]] = []
    group_a_name = group_b_name = ""
    a_draft_titles: list[str] = []
    b_draft_titles: list[str] = []
    b_entity_names: list[str] = []
    a_candidate_count = b_candidate_count = 0

    def record(check_id: str, ok: Any, evidence: Any = "") -> bool:
        good = bool(ok)
        checks.append({"id": check_id, "ok": good, "evidence": _short(evidence, 600)})
        if not good:
            failures.append({"check": check_id, "evidence": _short(evidence, 600)})
        return good

    def require(check_id: str, ok: Any, message: str = "", evidence: Any = "") -> None:
        ev = evidence if evidence not in (None, "") else (message or check_id)
        if not record(check_id, ok, ev):
            raise _MergeFailure(check_id, message or "状态与预期不符", ev, recorded=True)

    def official_snapshot() -> dict[str, list[dict[str, Any]]]:
        return {
            "objects": _sqlite_rows(world, "SELECT * FROM objects ORDER BY id"),
            "entities": _sqlite_rows(world, "SELECT * FROM entities ORDER BY object_id"),
            "records": _sqlite_rows(world, "SELECT * FROM records ORDER BY object_id"),
            "reorg_redirects": _sqlite_rows(world, "SELECT * FROM reorg_redirects ORDER BY source_object_id"),
        }

    def proposals_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT * FROM proposals ORDER BY id")

    def changesets_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT * FROM reorg_changesets ORDER BY id")

    def require_official_unchanged(check_id: str, message: str) -> None:
        now = official_snapshot()
        changed_tables = [key for key in baseline_official if now.get(key) != baseline_official.get(key)]
        require(check_id, not changed_tables, message, {
            "changed_tables": changed_tables,
            "objects": [{"id": r["id"], "type": r["object_type"], "status": r["status"], "version": r["version"]}
                        for r in now.get("objects", [])],
        })

    def require_no_db_writes(check_id: str, message: str) -> None:
        now_props, now_cs = proposals_rows(), changesets_rows()
        require(check_id,
                now_props == baseline_proposals and now_cs == baseline_changesets,
                message,
                {"proposals_changed": len(now_props) - len(baseline_proposals),
                 "changesets_changed": len(now_cs) - len(baseline_changesets)})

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
        raise _MergeFailure(check_id, "等待超时：" + what, {"what": what, "last": _short(last, 300)})

    def tab_until(selector: str, max_presses: int, check_id: str) -> dict[str, Any]:
        for _ in range(max_presses):
            page.keyboard.press("Tab")
            matched = page.evaluate(
                "(sel) => { const a=document.activeElement; return !!(a && a.matches && a.matches(sel)); }", selector
            )
            if matched:
                return active_info() or {}
        raise _MergeFailure(check_id, "Tab 未能在限定次数内到达控件", {
            "selector": selector, "max_presses": max_presses, "active": _short(active_info(), 300)})

    def options_of(selector: str) -> list[dict[str, str]]:
        return page.locator(selector).evaluate(
            "el => Array.from(el.options || []).map(o => ({value: String(o.value), text: String(o.textContent || '')}))"
        )

    def selected_text(selector: str) -> str:
        return page.locator(selector).evaluate(
            "el => (el.options && el.selectedIndex >= 0 && el.options[el.selectedIndex]) ? String(el.options[el.selectedIndex].textContent || '') : ''"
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
            raise _MergeFailure(check_id + ".select_option",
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

    def post_bodies(suffix: str) -> list[Any]:
        if logs is None:
            return []
        return [r.get("body") for r in logs.requests
                if str(r.get("method") or "").upper() == "POST" and str(r.get("path") or "").endswith(suffix)]

    def last_body(suffix: str) -> Any:
        bodies = post_bodies(suffix)
        return bodies[-1] if bodies else None

    def check_overflow(check_id: str) -> None:
        metrics = page.evaluate(OVERFLOW_JS) or {}
        vw = int(metrics.get("viewportWidth") or 0)
        dw = int(metrics.get("documentScrollWidth") or 0)
        bw = int(metrics.get("bodyScrollWidth") or 0)
        require(check_id, vw == vp_w and dw <= vw + 1 and bw <= vw + 1,
                "真实操作记录/预览/回执页面不得出现横向溢出",
                {"viewportWidth": vw, "expectedWidth": vp_w, "documentScrollWidth": dw, "bodyScrollWidth": bw})

    def read_plan(check_id: str) -> dict[str, Any]:
        text = page.locator("#reorg-plan").input_value()
        try:
            plan = json.loads(text)
        except Exception as exc:
            raise _MergeFailure(check_id, "普通控件生成的计划不是有效 JSON：" + str(exc)[:120], {"text": _short(text, 240)})
        if not isinstance(plan, dict):
            raise _MergeFailure(check_id, "普通控件生成的计划不是对象", {"type": type(plan).__name__})
        return plan

    def assert_plan_from_controls(plan: dict[str, Any], prefix: str) -> None:
        ops = plan.get("operations") if isinstance(plan.get("operations"), list) else []
        op = ops[0] if len(ops) == 1 and isinstance(ops[0], dict) else {}
        expected_fields = [
            {"field": "canonical_name", "strategy": "choose", "source_ref": {"object_id": absorb_id}},
            {"field": "summary", "strategy": "append"},
        ]
        require(prefix + ".generated_plan_binds_selected_names_and_versions",
                plan.get("schema_version") == 1 and plan.get("action_type") == "apply_reorganization"
                and int(plan.get("account_scope_id") or 0) == acct_a and int(plan.get("group_scope_id") or 0) == group_a
                and plan.get("title") == "普通合并：" + RETAIN_NAME + " ← " + ABSORB_NAME
                and len(ops) == 1 and op.get("type") == "merge" and op.get("redirect") is True
                and op.get("retain") == {"object_id": retain_id, "expected_version": retain_ver}
                and op.get("absorb") == [{"object_id": absorb_id, "expected_version": absorb_ver}]
                and op.get("field_resolutions") == expected_fields,
                "普通合并控件生成的计划应绑定两个按名称核实实体的当前版本、字段去向，且无需手填 JSON/ID",
                {"title": plan.get("title"), "retain": op.get("retain"), "absorb": op.get("absorb"),
                 "field_resolutions": op.get("field_resolutions"), "op_keys": sorted(op.keys())})

    def search_objects(name: str, expected_id: int, prefix: str) -> Any:
        before = len(statuses("/api/reorg/objects"))
        page.locator("#reorg-object-query").fill(name)
        page.locator("#reorg-object-search").click()
        wait_until(lambda: len(statuses("/api/reorg/objects")) > before, "objects search POST", prefix + ".search_post_wait")
        require(prefix + ".search_post_200", statuses("/api/reorg/objects")[-1] == 200,
                "按名称查找可合并对象应通过本机服务 POST 返回 200", statuses("/api/reorg/objects")[-3:])
        wait_until(lambda: page.locator("#reorg-object-list article.reorg-object-card").count() == 1
                   and page.locator(f'article.reorg-object-card[data-merge-candidate="{expected_id}"]').count() == 1
                   and "共 1 个可合并对象" in page.locator("#reorg-object-list-status").inner_text()
                   and "正在查找" not in page.locator("#reorg-object-list-status").inner_text(),
                   "filtered candidate list shows only the named entity", prefix + ".filtered_list_wait")
        card = page.locator(f'article.reorg-object-card[data-merge-candidate="{expected_id}"]')
        require(prefix + ".filtered_candidate_named_and_mergeable",
                name in card.inner_text() and "可合并" in card.inner_text(),
                "按名称筛选后应只显示该名称的可合并合成实体", card.inner_text()[:220])
        body = last_body("/api/reorg/objects")
        require(prefix + ".search_post_body_uses_name_not_id",
                isinstance(body, dict) and body.get("query") == name
                and int(body.get("account") or 0) == acct_a and int(body.get("room") or 0) == group_a
                and "object_id" not in body and "object_ids" not in body,
                "按名称查找的 POST 只携带名称与范围，不代填对象 ID",
                {"query": body.get("query") if isinstance(body, dict) else None,
                 "keys": sorted(body.keys()) if isinstance(body, dict) else None})
        return card

    def choose_retain(name: str, expected_id: int, prefix: str, *, via_keyboard: bool) -> None:
        search_objects(name, expected_id, prefix)
        button_sel = f'article.reorg-object-card[data-merge-candidate="{expected_id}"] button[data-merge-action="retain"]'
        btn = page.locator(button_sel)
        require(prefix + ".retain_action_by_name_enabled", btn.is_visible() and btn.is_enabled(),
                "按名称筛选的候选应提供可用的“设为保留对象”按钮", btn.inner_text()[:80])
        detail_before = len(statuses("/api/reorg/object_detail"))
        if via_keyboard:
            focus = tab_until(button_sel, 60, prefix + ".keyboard_tab_to_retain_action")
            require(prefix + ".keyboard_retain_action_focus_visible",
                    bool(focus.get("inViewport")) and _visible_focus(focus),
                    "键盘 Tab 到候选“设为保留对象”按钮时必须有视口内可见焦点", focus)
            page.keyboard.press("Enter")
        else:
            btn.click()
        wait_until(lambda: len(statuses("/api/reorg/object_detail")) > detail_before,
                   "object detail POST for retain", prefix + ".detail_post_wait")
        require(prefix + ".detail_post_200", statuses("/api/reorg/object_detail")[-1] == 200,
                "核实保留对象详情应通过本机服务 POST 返回 200", statuses("/api/reorg/object_detail")[-3:])
        wait_until(lambda: page.locator("#reorg-merge-retain [data-merge-selected='retain']").count() == 1
                   and name in page.locator("#reorg-merge-retain").inner_text(),
                   "retain selected by name", prefix + ".retain_selected_wait")
        retain_text = page.locator("#reorg-merge-retain").inner_text()
        require(prefix + ".retain_selected_name_and_version",
                name in retain_text and ("v" + str(retain_ver)) in retain_text,
                "保留对象应显示按名称选中的实体及其核实版本", retain_text[:220])
        body = last_body("/api/reorg/object_detail")
        require(prefix + ".detail_post_is_selected_candidate",
                isinstance(body, dict) and int(body.get("object_id") or 0) == expected_id
                and int(body.get("account") or 0) == acct_a and int(body.get("room") or 0) == group_a,
                "详情核实 POST 应只针对界面所选候选的当前范围", body if isinstance(body, dict) else _short(body, 200))

    def choose_absorb(name: str, expected_id: int, prefix: str) -> None:
        search_objects(name, expected_id, prefix)
        btn = page.locator(f'article.reorg-object-card[data-merge-candidate="{expected_id}"] button[data-merge-action="absorb"]')
        require(prefix + ".absorb_action_by_name_enabled", btn.is_visible() and btn.is_enabled(),
                "已有同类型保留对象后，并入按钮应可用", btn.inner_text()[:80])
        detail_before = len(statuses("/api/reorg/object_detail"))
        btn.click()
        wait_until(lambda: len(statuses("/api/reorg/object_detail")) > detail_before,
                   "object detail POST for absorb", prefix + ".detail_post_wait")
        require(prefix + ".detail_post_200", statuses("/api/reorg/object_detail")[-1] == 200,
                "核实并入对象详情应通过本机服务 POST 返回 200", statuses("/api/reorg/object_detail")[-3:])
        wait_until(lambda: page.locator("#reorg-merge-absorb-list [data-merge-selected='absorb']").count() == 1
                   and name in page.locator("#reorg-merge-absorb-list").inner_text(),
                   "absorb selected by name", prefix + ".absorb_selected_wait")
        absorb_text = page.locator("#reorg-merge-absorb-list").inner_text()
        require(prefix + ".absorb_selected_name_and_version",
                name in absorb_text and ("v" + str(absorb_ver)) in absorb_text,
                "并入对象应显示按名称选中的实体及其核实版本", absorb_text[:220])
        body = last_body("/api/reorg/object_detail")
        require(prefix + ".detail_post_is_selected_candidate",
                isinstance(body, dict) and int(body.get("object_id") or 0) == expected_id,
                "并入详情核实 POST 应只针对界面所选候选", body if isinstance(body, dict) else _short(body, 200))
        wait_until(lambda: page.locator("#reorg-plan").input_value().strip() != "",
                   "ordinary merge plan generated from selections", prefix + ".plan_generated_wait")

    def choose_fields(prefix: str) -> dict[str, Any]:
        wait_until(lambda: page.locator("#reorg-merge-fields [data-merge-field-row]").count() >= 2,
                   "ordinary merge field difference rows rendered", prefix + ".field_rows_wait")
        rows = page.locator("#reorg-merge-fields [data-merge-field-row]").evaluate_all(
            "els => els.map(e => e.getAttribute('data-merge-field-row'))"
        )
        require(prefix + ".diff_rows_include_canonical_name_and_summary",
                "canonical_name" in rows and "summary" in rows,
                "两个合成实体的差异字段应为名称与摘要", {"rows": rows})
        fields_text = page.locator("#reorg-merge-fields").inner_text()
        require(prefix + ".diff_rows_show_both_named_values",
                RETAIN_NAME in fields_text and ABSORB_NAME in fields_text
                and "保留保留对象的值" in fields_text and "采用并入对象" in fields_text,
                "字段差异区应按保留/并入对象名称展示两侧值及处理方式", fields_text[:400])
        choose_opt = select_by_name("#reorg-merge-field-choice-canonical_name",
                                    "采用并入对象「" + ABSORB_NAME + "」的值",
                                    prefix + ".select_canonical_name_destination")
        require(prefix + ".canonical_name_destination_is_absorb_value",
                choose_opt["value"] == "choose:" + str(absorb_id)
                and page.locator("#reorg-merge-field-choice-canonical_name").input_value() == choose_opt["value"],
                "名称字段去向应选为采用并入对象的值（按可见名称/标签选择）", choose_opt)
        append_opt = select_by_name("#reorg-merge-field-choice-summary",
                                    "拼接文本：保留对象在前，换行分隔",
                                    prefix + ".select_summary_destination")
        require(prefix + ".summary_destination_is_append",
                append_opt["value"] == "append"
                and page.locator("#reorg-merge-field-choice-summary").input_value() == "append",
                "摘要字段去向应选为拼接文本", append_opt)
        plan = read_plan(prefix + ".generated_plan_json_readable")
        assert_plan_from_controls(plan, prefix)
        require(prefix + ".status_prompts_repreview_after_destination_change",
                "请重新预览" in page.locator("#reorg-status").inner_text(),
                "更改字段去向后页面应立即提示重新预览并保持计划绑定", page.locator("#reorg-status").inner_text()[:200])
        return plan

    def run_trial(questions: list[str], prefix: str, plan_expected: dict[str, Any]) -> None:
        joined = "\n".join(questions)
        page.locator("#reorg-trial-questions").fill(joined)
        require(prefix + ".questions_typed_in_visible_textarea",
                page.locator("#reorg-trial-questions").input_value() == joined,
                "试查问题应真实输入到可见文本域", page.locator("#reorg-trial-questions").input_value()[:200])
        require(prefix + ".trial_run_button_enabled", page.locator("#reorg-trial-run").is_enabled(),
                "填写问题后“运行同题试查”按钮应可用")
        before = len(statuses("/api/reorg/trial"))
        page.locator("#reorg-trial-run").click()
        wait_until(lambda: len(statuses("/api/reorg/trial")) > before, "trial POST observed", prefix + ".trial_post_wait")
        require(prefix + ".trial_post_200", statuses("/api/reorg/trial")[-1] == 200,
                "同题试查应通过本机服务 POST 返回 200", statuses("/api/reorg/trial")[-3:])
        wait_until(lambda: page.locator("#reorg-trial-result").is_visible()
                   and page.locator("#reorg-trial-result").get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS,
                   "trial result rendered with scored status", prefix + ".trial_result_wait")
        root = page.locator("#reorg-trial-result")
        require(prefix + ".trial_scored_status_explicit_server_result",
                root.get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS
                and root.get_attribute("data-trial-source") == "explicit"
                and "服务端试查结果" in root.inner_text() and "未见收益" in root.inner_text(),
                "试查应显示已计分的服务端结果（no_benefit）", root.inner_text()[:240])
        status_text = page.locator("#reorg-trial-status").inner_text()
        require(prefix + ".trial_verified_binding_prompts_carry",
                "试查完成并已绑定当前稿" in status_text and "回显服务端实际试查结果" in status_text,
                "计分试查成功后状态应说明问题已绑定当前稿并将在保存/送审携带", status_text[:240])
        cases = root.locator(".reorg-trial-case")
        require(prefix + ".trial_cases_per_question", cases.count() == len(questions),
                "逐题试查对照数量应与输入问题一致", {"cases": cases.count(), "questions": len(questions)})
        for idx, question in enumerate(questions):
            data = cases.nth(idx).evaluate(
                "el => ({change:el.dataset.trialChange, before:el.dataset.trialBeforeHits, after:el.dataset.trialAfterHits,"
                " gained:el.dataset.trialGained, lost:el.dataset.trialLost, q:el.querySelector('h4')?el.querySelector('h4').textContent:''})"
            )
            require(prefix + ".trial_case_" + str(idx) + "_real_before_after_counts",
                    data.get("q") == question and data.get("change") == "unchanged"
                    and data.get("before") == "1" and data.get("after") == "1"
                    and data.get("gained") == "0" and data.get("lost") == "0",
                    "逐题试查对照应显示服务端实际的前后命中数", data)
        summary_text = root.locator("[data-trial-summary]").inner_text()
        require(prefix + ".trial_summary_counts",
                ("没有变化 " + str(len(questions)) + " 题") in summary_text and "有改善 0 题" in summary_text,
                "试查摘要应显示题目统计", summary_text)
        body = last_body("/api/reorg/trial")
        require(prefix + ".trial_post_questions_only_no_client_targets",
                isinstance(body, dict) and body.get("questions") == questions
                and int(body.get("account") or 0) == acct_a and int(body.get("room") or 0) == group_a
                and isinstance(body.get("plan"), dict) and body.get("plan") == plan_expected
                and "target_object_ids" not in body and "targets" not in body and "trial" not in body,
                "同题试查 POST 只提交当前计划与问题，评估目标完全由服务端推导（不传对象编号目标）",
                {"questions": body.get("questions") if isinstance(body, dict) else None,
                 "keys": sorted(body.keys()) if isinstance(body, dict) else None})

    def assert_scope_cleared(prefix: str) -> None:
        require(prefix + ".plan_cleared_by_scope_switch", page.locator("#reorg-plan").input_value() == "",
                "换群后高级计划区/普通合并计划必须清空", page.locator("#reorg-plan").input_value()[:120])
        require(prefix + ".hidden_draft_and_revision_cleared",
                page.locator("#reorg-draft-id").input_value() == "" and page.locator("#reorg-revision").input_value() == "",
                "换群后已绑定草稿编号/修订应清空")
        require(prefix + ".merge_selection_cleared",
                "尚未选择保留对象" in page.locator("#reorg-merge-retain").inner_text()
                and "尚未选择并入对象" in page.locator("#reorg-merge-absorb-list").inner_text()
                and page.locator("#reorg-merge-fields [data-merge-field-row]").count() == 0,
                "换群后保留/并入选择及字段差异去向必须清空")
        require(prefix + ".questions_cleared",
                page.locator("#reorg-trial-questions").input_value() == "",
                "换群后试查问题文本域必须清空", page.locator("#reorg-trial-questions").input_value()[:160])
        require(prefix + ".trial_result_hidden_and_cleared",
                not page.locator("#reorg-trial-result").is_visible()
                and page.locator("#reorg-trial-result").inner_text().strip() == ""
                and page.locator("#reorg-trial-result").get_attribute("data-trial-status") is None,
                "换群后原试查结果必须隐藏并清除，不得展示旧范围结果")
        require(prefix + ".trial_status_and_error_cleared",
                page.locator("#reorg-trial-status").inner_text().strip() == ""
                and not page.locator("#reorg-trial-error").is_visible(),
                "换群后试查状态/错误必须清除")
        require(prefix + ".preview_receipt_output_cleared",
                not page.locator("#reorg-preview-summary").is_visible()
                and not page.locator("#reorg-raw-details").is_visible()
                and (page.locator("#reorg-preview-out").text_content() or "").strip() == "",
                "换群后普通预览摘要与折叠原始回执不得保留")
        require(prefix + ".submit_disabled_abandon_hidden_status_clear",
                page.locator("#reorg-submit").is_disabled()
                and not page.locator("#reorg-abandon").is_visible()
                and page.locator("#reorg-status").inner_text().strip() == ""
                and not page.locator("#reorg-error").is_visible(),
                "换群后送审按钮禁用、放弃隐藏、状态/错误清空")

    def capture_detail(step: str, message: str) -> dict[str, Any]:
        detail: dict[str, Any] = {"step": step, "message": _short(message, 600)}
        if page is not None:
            try:
                detail["url"] = page.url
            except Exception:
                pass
            for key, selector, limit, use_value in (
                ("status", "#reorg-status", 400, False), ("error", "#reorg-error", 400, False),
                ("trial_status", "#reorg-trial-status", 400, False), ("trial_error", "#reorg-trial-error", 400, False),
                ("receipt_summary", "#reorg-preview-summary", 800, False), ("plan_excerpt", "#reorg-plan", 800, True),
            ):
                try:
                    if use_value:
                        detail[key] = _short(page.locator(selector).input_value(timeout=600), limit)
                    else:
                        detail[key] = _short(page.locator(selector).inner_text(timeout=600), limit)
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
                detail["body_excerpt"] = _short(page.locator("body").inner_text(timeout=1200), 1800)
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
                                        for r in list(logs.responses)[-16:]]
            detail["last_requests"] = [{"method": r.get("method"), "path": r.get("path")}
                                       for r in list(logs.requests)[-16:]]
        return detail

    failure_detail: dict[str, Any] | None = None
    try:
        current_step = "fixture_baseline"
        retain_rows = _sqlite_rows(
            world, "SELECT o.id AS object_id,o.version,e.canonical_name FROM objects o JOIN entities e ON e.object_id=o.id "
                   "WHERE e.canonical_name=? AND o.scope_id=? AND o.object_type='entity' AND o.status='active'",
            (RETAIN_NAME, group_a))
        absorb_rows = _sqlite_rows(
            world, "SELECT o.id AS object_id,o.version,e.canonical_name FROM objects o JOIN entities e ON e.object_id=o.id "
                   "WHERE e.canonical_name=? AND o.scope_id=? AND o.object_type='entity' AND o.status='active'",
            (ABSORB_NAME, group_a))
        if len(retain_rows) != 1 or len(absorb_rows) != 1:
            raise _MergeFailure("merge.fixture.entities", "合成夹具应有唯一的保留/并入实体",
                                {"retain": len(retain_rows), "absorb": len(absorb_rows)})
        retain_id, retain_ver = int(retain_rows[0]["object_id"]), int(retain_rows[0]["version"])
        absorb_id, absorb_ver = int(absorb_rows[0]["object_id"]), int(absorb_rows[0]["version"])
        baseline_official = official_snapshot()
        baseline_proposals = proposals_rows()
        baseline_changesets = changesets_rows()
        group_names = {int(r["scope_id"]): str(r["name"]) for r in _sqlite_rows(world, "SELECT scope_id,name FROM groups")}
        group_a_name, group_b_name = group_names[group_a], group_names[group_b]
        a_draft_titles = [str(r["title"]) for r in _sqlite_rows(
            world, "SELECT title FROM reorg_changesets WHERE account_scope_id=? AND group_scope_id=? AND status='draft' ORDER BY id",
            (acct_a, group_a))]
        b_draft_titles = [str(r["title"]) for r in _sqlite_rows(
            world, "SELECT title FROM reorg_changesets WHERE account_scope_id=? AND group_scope_id=? AND status='draft' ORDER BY id",
            (acct_a, group_b))]
        b_entity_names = [str(r["canonical_name"]) for r in _sqlite_rows(
            world, "SELECT e.canonical_name FROM entities e JOIN objects o ON o.id=e.object_id "
                   "WHERE o.scope_id=? AND o.status='active' ORDER BY o.id", (group_b,))]
        selectable = ("entity", "meme", "work", "chapter", "episode", "record")
        marks = ",".join("?" for _ in selectable)
        a_candidate_count = len(_sqlite_rows(
            world, "SELECT id FROM objects WHERE scope_id=? AND status='active' AND object_type IN (" + marks + ")", (group_a, *selectable)))
        b_candidate_count = len(_sqlite_rows(
            world, "SELECT id FROM objects WHERE scope_id=? AND status='active' AND object_type IN (" + marks + ")", (group_b, *selectable)))
        pending_baseline = sum(1 for r in baseline_proposals if r["review_status"] == "pending")
        require("merge.fixture.baseline_seed",
                retain_ver == 1 and absorb_ver == 1 and len(a_draft_titles) == 5 and len(b_draft_titles) == 1
                and pending_baseline == 1 and a_candidate_count >= 2 and len(b_entity_names) == 2,
                "每视口应取得未修改的基线合成夹具（模板 v1、A 群 5 草稿/B 群 1 草稿、1 待审模板）",
                {"retain": [retain_id, retain_ver], "absorb": [absorb_id, absorb_ver],
                 "a_drafts": len(a_draft_titles), "b_drafts": len(b_draft_titles), "pending": pending_baseline,
                 "a_candidates": a_candidate_count, "b_candidates": b_candidate_count})

        current_step = "boot_reorganize_page"
        ctx, ws_guarded = acc.new_isolated_context((vp_w, vp_h))
        require("merge.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("merge.context.websocket_guard_installed", bool(ws_guarded),
                "route_web_socket 守卫不可用，无法证明非本端口 WebSocket 被阻止", {"web_socket_route": bool(ws_guarded)})
        page, logs = acc._new_page((vp_w, vp_h), context=ctx)
        response = page.goto(acc.server.base_url + "/reorganize", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("merge.boot.http_200", response is not None and int(response.status) == 200,
                "重组工作区页面应返回 HTTP 200", {"status": getattr(response, "status", None), "url": page.url})
        wait_until(lambda: page.evaluate(BOOT_REORG_JS), "reorganize page boot", "merge.boot.dom_ready")
        require("merge.boot.default_scope_is_group_a",
                group_a_name in selected_text("#reorg-scope") and len(options_of("#reorg-scope")) >= 4,
                "默认范围应为 A 群且可选择其他授权范围", {"selected": selected_text("#reorg-scope"), "options": options_of("#reorg-scope")[:5]})
        list_text = page.locator("#reorg-list").inner_text()
        require("merge.boot.group_a_drafts_listed_only",
                page.locator("#reorg-list .reorg-card").count() == len(a_draft_titles)
                and all(title in list_text for title in a_draft_titles)
                and not any(title in list_text for title in b_draft_titles),
                "A 群应只列出自身的 5 个合成草稿", {"cards": page.locator("#reorg-list .reorg-card").count(), "text": list_text[:300]})
        candidate_titles = [str(t).strip() for t in page.locator("#reorg-object-list article.reorg-object-card strong").all_inner_texts()]
        list_status = page.locator("#reorg-object-list-status").inner_text()
        require("merge.boot.merge_candidates_loaded_by_default",
                len(candidate_titles) == a_candidate_count and "共 " + str(a_candidate_count) + " 个可合并对象" in list_status
                and RETAIN_NAME in candidate_titles and ABSORB_NAME in candidate_titles,
                "普通合并候选区应按名称列出 A 群全部可合并对象", {"count": len(candidate_titles), "status": list_status[:180]})
        require("merge.boot.initial_plan_empty_no_preview_or_trial",
                page.locator("#reorg-plan").input_value() == "" and page.locator("#reorg-draft-id").input_value() == ""
                and page.locator("#reorg-submit").is_disabled() and not page.locator("#reorg-trial-result").is_visible()
                and not page.locator("#reorg-preview-summary").is_visible(),
                "初始不应有旧计划、草稿、试查或预览")
        check_overflow("merge.boot.no_horizontal_overflow")

        # ── 1. Keyboard focus entry + visible focus, live typing into name search ──
        current_step = "keyboard_focus"
        before_tab = active_info() or {}
        page.keyboard.press("Tab")
        first = active_info() or {}
        require("merge.keyboard.first_tab_reaches_skip_link",
                first.get("id") == "skip" and str(first.get("tag") or "").upper() == "A",
                "首次 Tab 应聚焦“跳到正文”链接", {"before": before_tab, "first": first})
        require("merge.keyboard.skip_link_focus_visible_in_viewport",
                bool(first.get("inViewport")) and _visible_focus(first),
                "跳到正文链接键盘聚焦时必须进入视口并显示可见焦点", first)
        scope_focus = tab_until("#reorg-scope", 160, "merge.keyboard.tab_reaches_scope_select")
        require("merge.keyboard.scope_select_focus_visible",
                bool(scope_focus.get("inViewport")) and _visible_focus(scope_focus),
                "账号与群选择器键盘聚焦时应有视口内可见焦点", scope_focus)
        query_focus = tab_until("#reorg-object-query", 160, "merge.keyboard.tab_reaches_object_query")
        require("merge.keyboard.object_query_focus_visible",
                bool(query_focus.get("inViewport")) and _visible_focus(query_focus),
                "按名称查找输入框键盘聚焦时应有视口内可见焦点", query_focus)
        page.keyboard.insert_text(RETAIN_NAME)
        require("merge.keyboard.object_query_accepts_typed_name",
                page.locator("#reorg-object-query").input_value() == RETAIN_NAME,
                "键盘输入应直接写入按名称查找输入框", page.locator("#reorg-object-query").input_value()[:120])

        # ── 2. First ordinary merge by name: retain via keyboard Enter, absorb by name ──
        current_step = "first_round_merge_and_fields"
        choose_retain(RETAIN_NAME, retain_id, "merge.first_round.retain", via_keyboard=True)
        choose_absorb(ABSORB_NAME, absorb_id, "merge.first_round.absorb")
        plan_first = choose_fields("merge.first_round.fields")
        check_overflow("merge.first_round.no_horizontal_overflow_after_selection_and_details")

        current_step = "first_round_trial"
        run_trial(QUESTIONS_FIRST, "merge.first_round.trial", plan_first)
        require_official_unchanged("merge.first_round.trial_leaves_official_objects_unchanged",
                                   "同题试查只操作隔离副本：正式对象/实体/记录必须不变")
        require_no_db_writes("merge.first_round.trial_and_preview_writes_no_proposal_or_changeset",
                             "仅运行试查不得新增/修改提案或重组变更集草稿")
        check_overflow("merge.first_round.no_horizontal_overflow_after_trial_result")

        # ── 3. A -> B: scope switch clears current merge, questions and verified trial ──
        current_step = "scope_switch_a_to_b"
        require("merge.scope.before_switch_has_inflight_edit_and_bound_trial",
                page.locator("#reorg-plan").input_value().strip() != ""
                and page.locator("#reorg-trial-questions").input_value() == "\n".join(QUESTIONS_FIRST)
                and page.locator("#reorg-trial-result").get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS,
                "切群前当前稿、试查问题与已绑定试查结果应仍在页面")
        chosen_b = select_by_name("#reorg-scope", group_b_name, "merge.scope.switch_to_b_by_name")
        require("merge.scope.switch_to_b_selected_by_name", group_b_name in chosen_b["text"], "应按可见群名称切换到 B 群", chosen_b)
        wait_until(lambda: group_b_name in selected_text("#reorg-scope")
                   and page.locator("#reorg-list .reorg-card").count() == len(b_draft_titles)
                   and page.locator("#reorg-object-list article.reorg-object-card").count() == b_candidate_count
                   and all(n in page.locator("#reorg-object-list").inner_text() for n in b_entity_names)
                   and "正在查找" not in page.locator("#reorg-object-list-status").inner_text()
                   and "共 " + str(b_candidate_count) + " 个可合并对象" in page.locator("#reorg-object-list-status").inner_text(),
                   "group B drafts and candidates loaded", "merge.scope.group_b_loaded_wait")
        b_list_text = page.locator("#reorg-list").inner_text()
        require("merge.scope.group_b_lists_only_its_draft",
                page.locator("#reorg-list .reorg-card").count() == len(b_draft_titles)
                and all(title in b_list_text for title in b_draft_titles)
                and not any(title in b_list_text for title in a_draft_titles),
                "切到 B 群后变更集列表只能显示 B 群自己的草稿", b_list_text[:300])
        b_titles = [str(t).strip() for t in page.locator("#reorg-object-list article.reorg-object-card strong").all_inner_texts()]
        require("merge.scope.group_b_candidates_only_group_b_entities",
                len(b_titles) == b_candidate_count and all(n in b_titles for n in b_entity_names)
                and RETAIN_NAME not in b_titles and ABSORB_NAME not in b_titles,
                "切到 B 群后候选区不得出现 A 群实体", {"titles": b_titles})
        assert_scope_cleared("merge.scope.after_a_to_b")
        require_official_unchanged("merge.scope.a_to_b_read_only_official_unchanged", "只读换群到 B 不得修改正式对象")
        require_no_db_writes("merge.scope.a_to_b_read_only_no_draft_or_proposal_written", "只读换群不应修改草稿或提案")
        check_overflow("merge.scope.group_b_no_horizontal_overflow")

        # ── 4. B -> A: still cleared, fresh A drafts/candidates, no stale trial restored ──
        current_step = "scope_switch_b_to_a"
        chosen_a = select_by_name("#reorg-scope", group_a_name, "merge.scope.switch_back_to_a_by_name")
        require("merge.scope.switch_back_to_a_selected_by_name", group_a_name in chosen_a["text"], "应按可见群名称切回 A 群", chosen_a)
        wait_until(lambda: group_a_name in selected_text("#reorg-scope")
                   and page.locator("#reorg-list .reorg-card").count() == len(a_draft_titles)
                   and page.locator("#reorg-object-list article.reorg-object-card").count() == a_candidate_count
                   and all(n in page.locator("#reorg-object-list").inner_text() for n in (RETAIN_NAME, ABSORB_NAME))
                   and "正在查找" not in page.locator("#reorg-object-list-status").inner_text()
                   and "共 " + str(a_candidate_count) + " 个可合并对象" in page.locator("#reorg-object-list-status").inner_text(),
                   "group A drafts and candidates restored", "merge.scope.group_a_reloaded_wait")
        a_list_text = page.locator("#reorg-list").inner_text()
        require("merge.scope.group_a_lists_only_its_drafts_after_return",
                page.locator("#reorg-list .reorg-card").count() == len(a_draft_titles)
                and all(title in a_list_text for title in a_draft_titles)
                and not any(title in a_list_text for title in b_draft_titles),
                "切回 A 群后只能恢复 A 群草稿，不残留 B 群草稿", a_list_text[:300])
        a_titles = [str(t).strip() for t in page.locator("#reorg-object-list article.reorg-object-card strong").all_inner_texts()]
        require("merge.scope.group_a_candidates_restored_without_group_b_entities",
                len(a_titles) == a_candidate_count and RETAIN_NAME in a_titles and ABSORB_NAME in a_titles
                and not any(n in a_titles for n in b_entity_names),
                "切回 A 群后候选区只显示 A 群对象，不残留 B 群实体", {"count": len(a_titles), "has_retain": RETAIN_NAME in a_titles})
        assert_scope_cleared("merge.scope.after_b_to_a_return")
        require_official_unchanged("merge.scope.b_to_a_read_only_official_unchanged", "B→A 只读换群不得修改正式对象")
        require_no_db_writes("merge.scope.b_to_a_read_only_no_draft_or_proposal_written", "B→A 只读换群不应修改草稿或提案")
        check_overflow("merge.scope.group_a_return_no_horizontal_overflow")

        # ── 5. Rebuild merge from ordinary controls with fresh questions, then trial/preview/save/submit ──
        current_step = "second_round_merge_and_fields"
        choose_retain(RETAIN_NAME, retain_id, "merge.second_round.retain", via_keyboard=False)
        choose_absorb(ABSORB_NAME, absorb_id, "merge.second_round.absorb")
        plan_second = choose_fields("merge.second_round.fields")
        require("merge.second_round.plan_identical_to_control_generated_first_plan",
                plan_second == plan_first,
                "重新按名称选择并设置字段去向后，普通控件应生成完全相同的合并计划",
                {"title": plan_second.get("title"), "same": plan_second == plan_first})
        require("merge.second_round.old_questions_do_not_return",
                page.locator("#reorg-trial-questions").input_value() == ""
                and not page.locator("#reorg-trial-result").is_visible(),
                "换群往返后重新选择对象时旧问题与旧试查结果不得自动恢复")
        check_overflow("merge.second_round.no_horizontal_overflow_after_details")

        current_step = "second_round_trial"
        run_trial(QUESTIONS_FINAL, "merge.second_round.trial", plan_second)
        require_official_unchanged("merge.second_round.trial_leaves_official_objects_unchanged",
                                   "新问题的同题试查仍只在隔离副本：正式对象不得改变")
        require_no_db_writes("merge.second_round.trial_writes_no_proposal_or_changeset",
                             "同题试查不得写任何提案或重组草稿")
        check_overflow("merge.second_round.no_horizontal_overflow_after_trial_result")

        current_step = "ordinary_preview"
        preview_before = len(statuses("/api/reorg/preview"))
        page.locator("#reorg-preview").click()
        wait_until(lambda: len(statuses("/api/reorg/preview")) > preview_before, "preview POST observed", "merge.preview.post_wait")
        require("merge.preview.post_200", statuses("/api/reorg/preview")[-1] == 200,
                "普通预览应通过本机服务 POST 返回 200", statuses("/api/reorg/preview")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "preview",
                   "preview receipt visible", "merge.preview.receipt_wait")
        preview_summary = page.locator("#reorg-preview-summary")
        require("merge.preview.plain_chinese_ready_summary",
                preview_summary.get_attribute("data-receipt-state") == "ready"
                and "预览通过" in preview_summary.inner_text() and "未发现阻塞项" in preview_summary.inner_text()
                and "将发生的变化" in preview_summary.inner_text(),
                "普通预览应先以中文摘要显示就绪、阻塞项与变化计数", preview_summary.inner_text()[:500])
        # The raw receipt lives inside a deliberately collapsed <details>; read its
        # textContent without opening or mutating the page.
        raw_text = page.locator("#reorg-preview-out").text_content() or ""
        raw_preview = _json_loads(raw_text, None)
        require("merge.preview.raw_json_in_collapsed_advanced_details",
                page.locator("#reorg-raw-details").get_attribute("hidden") is None
                and page.locator("#reorg-raw-details").get_attribute("open") is None
                and isinstance(raw_preview, dict) and raw_preview.get("ready") is True,
                "完整原始预览 JSON 应保留在默认折叠的高级区且 ready=true",
                {"raw_details_hidden_attr": page.locator("#reorg-raw-details").get_attribute("hidden"),
                 "open_attr": page.locator("#reorg-raw-details").get_attribute("open"),
                 "raw_keys": sorted(raw_preview.keys()) if isinstance(raw_preview, dict) else None})
        preview_body = last_body("/api/reorg/preview")
        require("merge.preview.post_uses_generated_plan_without_manual_targets",
                isinstance(preview_body, dict) and preview_body.get("plan") == plan_second
                and int(preview_body.get("account") or 0) == acct_a and int(preview_body.get("room") or 0) == group_a
                and "target_object_ids" not in preview_body and "targets" not in preview_body,
                "普通预览 POST 应只提交当前范围与控件生成的计划", {"keys": sorted(preview_body.keys()) if isinstance(preview_body, dict) else None})
        status_text = page.locator("#reorg-status").inner_text()
        require("merge.preview.ready_but_requires_save_before_submit",
                "预览通过" in status_text and "尚未保存" in status_text
                and page.locator("#reorg-submit").is_disabled() and page.locator("#reorg-draft-id").input_value() == "",
                "未保存草稿前预览通过不得允许送审", {"status": status_text[:260], "submit_disabled": page.locator("#reorg-submit").is_disabled()})
        require("merge.preview.trial_binding_still_current_after_preview",
                page.locator("#reorg-trial-result").is_visible()
                and page.locator("#reorg-trial-result").get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS
                and page.locator("#reorg-trial-result").get_attribute("data-trial-source") == "explicit"
                and "已绑定当前稿" in page.locator("#reorg-trial-status").inner_text(),
                "普通预览不改稿时，已计分试查仍绑定当前稿与问题")
        require_official_unchanged("merge.preview.official_objects_unchanged", "普通预览不得修改正式对象")
        require_no_db_writes("merge.preview.writes_no_proposal_or_changeset", "普通预览不得写提案或草稿变更集")
        check_overflow("merge.preview.no_horizontal_overflow_after_receipt")

        current_step = "save_draft"
        save_before = len(statuses("/api/reorg/save"))
        baseline_changeset_ids = {int(r["id"]) for r in baseline_changesets}
        page.locator("#reorg-save").click()
        wait_until(lambda: len(statuses("/api/reorg/save")) > save_before, "save POST observed", "merge.save.post_wait")
        require("merge.save.post_200", statuses("/api/reorg/save")[-1] == 200,
                "保存草稿应通过本机服务 POST 返回 200", statuses("/api/reorg/save")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "save"
                   and page.locator("#reorg-draft-id").input_value().strip() != "",
                   "save receipt visible and draft id bound", "merge.save.receipt_wait")
        draft_id_text = page.locator("#reorg-draft-id").input_value().strip()
        draft_rev_text = page.locator("#reorg-revision").input_value().strip()
        draft_id = int(draft_id_text) if draft_id_text.isdigit() else -1
        save_summary = page.locator("#reorg-preview-summary")
        require("merge.save.plain_chinese_saved_summary_ready",
                draft_id > max(baseline_changeset_ids) and draft_rev_text == "1"
                and save_summary.get_attribute("data-receipt-state") == "ready"
                and "草稿已保存" in save_summary.inner_text() and "预览通过" in save_summary.inner_text()
                and "核对后可送交人工审核" in save_summary.inner_text(),
                "保存回应以中文摘要显示草稿号/修订/预览通过", {"draft_id": draft_id, "revision": draft_rev_text, "summary": save_summary.inner_text()[:400]})
        save_status = page.locator("#reorg-status").inner_text()
        require("merge.save.status_and_controls_updated",
                ("已保存草稿 #" + str(draft_id)) in save_status and "预览通过" in save_status
                and page.locator("#reorg-abandon").is_visible() and page.locator("#reorg-submit").is_enabled(),
                "保存草稿后状态应更新，放弃可见且送审可用", {"status": save_status[:260]})
        save_body = last_body("/api/reorg/save")
        require("merge.save.post_carries_plan_and_verified_questions_only",
                isinstance(save_body, dict) and save_body.get("plan") == plan_second
                and save_body.get("questions") == QUESTIONS_FINAL
                and int(save_body.get("account") or 0) == acct_a and int(save_body.get("room") or 0) == group_a
                and "draft_id" not in save_body and "expected_revision" not in save_body
                and "target_object_ids" not in save_body and "targets" not in save_body,
                "首次保存 POST 应携带控件生成的计划与同题试查问题，不携带手填目标/编号",
                {"keys": sorted(save_body.keys()) if isinstance(save_body, dict) else None,
                 "questions": save_body.get("questions") if isinstance(save_body, dict) else None})
        wait_until(lambda: page.locator("#reorg-trial-result").get_attribute("data-trial-source") == "server-save"
                   and page.locator("#reorg-trial-result").get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS,
                   "server-save trial echo rendered", "merge.save.trial_echo_wait")
        require("merge.save.server_trial_echo_keeps_question_binding",
                "服务端实际试查结果如上" in page.locator("#reorg-trial-status").inner_text()
                and "仍绑定当前稿" in page.locator("#reorg-trial-status").inner_text()
                and page.locator("#reorg-trial-questions").input_value() == "\n".join(QUESTIONS_FINAL),
                "保存后应回显服务端实际试查结果并保持问题绑定当前稿", page.locator("#reorg-trial-status").inner_text()[:260])
        require_official_unchanged("merge.save.official_objects_unchanged", "保存草稿不得修改任何正式对象")
        props_after_save = proposals_rows()
        require("merge.save.writes_no_proposal", props_after_save == baseline_proposals,
                "保存草稿不得创建任何待审提案", {"proposals_changed": len(props_after_save) - len(baseline_proposals)})
        cs_after_save = changesets_rows()
        new_after_save = [r for r in cs_after_save if int(r["id"]) not in baseline_changeset_ids]
        require("merge.save.creates_single_draft_changeset",
                len(cs_after_save) == len(baseline_changesets) + 1 and len(new_after_save) == 1
                and int(new_after_save[0]["id"]) == draft_id and new_after_save[0]["status"] == "draft"
                and int(new_after_save[0]["revision"]) == 1 and new_after_save[0]["proposal_id"] is None
                and int(new_after_save[0]["account_scope_id"]) == acct_a and int(new_after_save[0]["group_scope_id"]) == group_a,
                "保存后应仅新增一条 A 群 draft 变更集（修订 1、无提案）", {
                    "new_ids": [int(r["id"]) for r in new_after_save],
                    "statuses": [r["status"] for r in new_after_save]})
        saved_row = new_after_save[0]
        saved_plan = _json_loads(saved_row.get("plan_json"), {})
        saved_preview = _json_loads(saved_row.get("preview_json"), {})
        saved_ops = saved_plan.get("operations") if isinstance(saved_plan, dict) and isinstance(saved_plan.get("operations"), list) else []
        saved_op = saved_ops[0] if len(saved_ops) == 1 and isinstance(saved_ops[0], dict) else {}
        saved_trial = saved_preview.get("trial") if isinstance(saved_preview, dict) and isinstance(saved_preview.get("trial"), dict) else {}
        # Server normalization fills the default newline separator for text append.
        normalized_fields = [
            {"field": "canonical_name", "strategy": "choose", "source_ref": {"object_id": absorb_id}},
            {"field": "summary", "strategy": "append", "separator": "\n\n"},
        ]
        require("merge.save.draft_db_binds_plan_and_trial_questions",
                saved_row.get("title") == plan_second.get("title")
                and saved_op.get("retain") == {"object_id": retain_id, "expected_version": retain_ver}
                and saved_op.get("absorb") == [{"object_id": absorb_id, "expected_version": absorb_ver}]
                and saved_op.get("field_resolutions") == normalized_fields
                and saved_preview.get("ready") is True
                and saved_trial.get("status") == EXPECTED_TRIAL_STATUS
                and saved_trial.get("questions") == QUESTIONS_FINAL
                and saved_trial.get("target_object_ids") == [retain_id],
                "草稿库记录应以服务端规范化计划保存，并在 preview_json 持久化服务端实际试查问题/目标",
                {"title": saved_row.get("title"), "op": saved_op.get("retain"),
                 "field_resolutions": saved_op.get("field_resolutions"),
                 "trial_status": saved_trial.get("status"), "trial_questions": saved_trial.get("questions"),
                 "trial_targets": saved_trial.get("target_object_ids")})
        wait_until(lambda: page.locator("#reorg-list").inner_text().find(str(plan_second.get("title"))) >= 0
                   and ("#" + str(draft_id)) in page.locator("#reorg-list").inner_text(),
                   "saved draft appears in changeset list", "merge.save.list_refresh_wait")
        require("merge.save.list_refreshed_with_saved_draft",
                plan_second.get("title") in page.locator("#reorg-list").inner_text()
                and ("#" + str(draft_id)) in page.locator("#reorg-list").inner_text(),
                "保存后本范围变更集列表应刷新显示新草稿", page.locator("#reorg-list").inner_text()[:300])
        check_overflow("merge.save.no_horizontal_overflow_after_saved_receipt")

        current_step = "submit_draft"
        submit_before = len(statuses("/api/reorg/submit_draft"))
        page.locator("#reorg-submit").click()
        wait_until(lambda: len(statuses("/api/reorg/submit_draft")) > submit_before, "submit_draft POST observed", "merge.submit.post_wait")
        require("merge.submit.post_200", statuses("/api/reorg/submit_draft")[-1] == 200,
                "送交审核应通过本机服务 POST 返回 200", statuses("/api/reorg/submit_draft")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "submit"
                   and page.locator("#reorg-preview-summary [data-review-link]").count() == 1,
                   "submit receipt with review link visible", "merge.submit.receipt_wait")
        submit_summary = page.locator("#reorg-preview-summary")
        pid = int(submit_summary.locator("[data-review-link]").get_attribute("data-review-link") or 0)
        require("merge.submit.plain_chinese_pending_summary_and_review_link",
                pid > 0 and submit_summary.locator("[data-review-link]").get_attribute("href") == "/inbox/" + str(pid)
                and "已送审，等待人工审核" in submit_summary.inner_text()
                and "已创建待审核提案，正式对象尚未修改" in submit_summary.inner_text()
                and "待人工审核" in submit_summary.inner_text(),
                "送审回执应以中文摘要显示待人工审核与审核入口，并声明正式对象尚未修改",
                {"proposal_id": pid, "summary": submit_summary.inner_text()[:500]})
        submit_status = page.locator("#reorg-status").inner_text()
        require("merge.submit.status_names_pending_proposal_and_unchanged_official",
                ("提案 #" + str(pid)) in submit_status and "已送审，等待人工审核" in submit_status
                and "正式对象尚未修改" in submit_status,
                "送审后状态应说明待人工审核提案编号与正式对象未变", submit_status[:260])
        require("merge.submit.draft_consumed_controls_disabled",
                page.locator("#reorg-draft-id").input_value() == "" and page.locator("#reorg-revision").input_value() == ""
                and page.locator("#reorg-submit").is_disabled() and not page.locator("#reorg-abandon").is_visible(),
                "送审后草稿绑定应清除、送审禁用、放弃隐藏")
        submit_body = last_body("/api/reorg/submit_draft")
        require("merge.submit.post_binds_draft_revision_and_verified_questions_only",
                isinstance(submit_body, dict) and int(submit_body.get("draft_id") or 0) == draft_id
                and int(submit_body.get("expected_revision") or 0) == 1
                and submit_body.get("questions") == QUESTIONS_FINAL
                and int(submit_body.get("account") or 0) == acct_a and int(submit_body.get("room") or 0) == group_a
                and "plan" not in submit_body and "target_object_ids" not in submit_body and "targets" not in submit_body,
                "送审 POST 只绑定已保存草稿修订与已核实问题，不重传/代填计划 JSON 或目标 ID",
                {"body_keys": sorted(submit_body.keys()) if isinstance(submit_body, dict) else None,
                 "questions": submit_body.get("questions") if isinstance(submit_body, dict) else None})
        wait_until(lambda: page.locator("#reorg-trial-result").get_attribute("data-trial-source") == "server-submit"
                   and page.locator("#reorg-trial-result").get_attribute("data-trial-status") == EXPECTED_TRIAL_STATUS,
                   "server-submit trial echo rendered", "merge.submit.trial_echo_wait")
        require("merge.submit.server_trial_echo_and_binding_finished",
                "送审回显的服务端实际试查结果" in page.locator("#reorg-trial-status").inner_text()
                and "试查" in page.locator("#reorg-trial-result").inner_text(),
                "送审后应回显服务端实际试查结果并结束问题绑定", page.locator("#reorg-trial-status").inner_text()[:260])

        require_official_unchanged("merge.submit.official_objects_unchanged_without_approval",
                                   "送审只创建待审提案：保留/并入实体、记录及重定向等正式对象必须保持原样")
        props_after_submit = proposals_rows()
        new_props = [r for r in props_after_submit if int(r["id"]) not in {int(x["id"]) for x in baseline_proposals}]
        require("merge.submit.creates_single_pending_proposal",
                len(props_after_submit) == len(baseline_proposals) + 1 and len(new_props) == 1,
                "送审应恰好新增一条待审提案", {"new_ids": [int(r["id"]) for r in new_props]})
        prop = new_props[0]
        prop_payload = _json_loads(prop.get("payload_json"), {})
        prop_plan = prop_payload.get("plan") if isinstance(prop_payload, dict) else None
        prop_ops = prop_plan.get("operations") if isinstance(prop_plan, dict) and isinstance(prop_plan.get("operations"), list) else []
        prop_op = prop_ops[0] if len(prop_ops) == 1 and isinstance(prop_ops[0], dict) else {}
        prop_trial = prop_payload.get("trial") if isinstance(prop_payload, dict) and isinstance(prop_payload.get("trial"), dict) else {}
        require("merge.submit.pending_proposal_row_and_payload",
                int(prop["id"]) == pid and prop.get("review_status") == "pending"
                and prop.get("action_type") == "apply_reorganization"
                and int(prop.get("target_object_id") or 0) == retain_id
                and int(prop.get("base_version") or 0) == retain_ver
                and isinstance(prop_payload, dict)
                and prop_payload.get("action") == "apply_reorganization"
                and int(prop_payload.get("account_scope_id") or 0) == acct_a
                and int(prop_payload.get("group_scope_id") or 0) == group_a
                and isinstance(prop_plan, dict) and prop_plan.get("title") == plan_second.get("title")
                and prop_op.get("retain") == {"object_id": retain_id, "expected_version": retain_ver}
                and prop_op.get("absorb") == [{"object_id": absorb_id, "expected_version": absorb_ver}]
                and prop_op.get("field_resolutions") == normalized_fields
                and prop_trial.get("status") == EXPECTED_TRIAL_STATUS
                and prop_trial.get("questions") == QUESTIONS_FINAL
                and prop_trial.get("target_object_ids") == [retain_id],
                "送审应创建真正的 pending apply_reorganization 提案，载荷绑定保留/并入版本、字段去向及服务端试查结果",
                {"proposal_id": prop.get("id"), "status": prop.get("review_status"), "action": prop.get("action_type"),
                 "target": [prop.get("target_object_id"), prop.get("base_version")],
                 "field_resolutions": prop_op.get("field_resolutions"),
                 "trial_status": prop_trial.get("status"), "trial_questions": prop_trial.get("questions"),
                 "trial_targets": prop_trial.get("target_object_ids")})
        cs_after_submit = changesets_rows()
        pending_cs = [r for r in cs_after_submit if r["status"] == "pending" and int(r.get("proposal_id") or 0) == pid]
        abandoned_draft = next((r for r in cs_after_submit if int(r["id"]) == draft_id), None)
        require("merge.submit.pending_changeset_row_linked_to_proposal",
                len(pending_cs) == 1 and int(pending_cs[0]["account_scope_id"]) == acct_a
                and int(pending_cs[0]["group_scope_id"]) == group_a
                and pending_cs[0]["action_type"] == "apply_reorganization"
                and int(pending_cs[0]["revision"]) == 1
                and pending_cs[0]["title"] == plan_second.get("title")
                and not any(int(r["id"]) in baseline_changeset_ids and r["status"] == "pending" and int(r["id"]) == int(pending_cs[0]["id"]) for r in baseline_changesets),
                "送审应新增 pending 变更集并关联到新提案", {
                    "pending_ids": [int(r["id"]) for r in pending_cs],
                    "statuses": [r["status"] for r in cs_after_submit if int(r["id"]) not in baseline_changeset_ids]})
        pending_cs_id = int(pending_cs[0]["id"])
        draft_result = _json_loads(abandoned_draft.get("result_json"), {}) if isinstance(abandoned_draft, dict) else {}
        require("merge.submit.original_draft_consumed_with_submission_result",
                isinstance(abandoned_draft, dict) and abandoned_draft.get("status") == "abandoned"
                and int(draft_result.get("submitted_proposal_id") or 0) == pid
                and int(draft_result.get("submitted_changeset_id") or 0) == pending_cs_id,
                "原草稿应在同一次送审中被标记 abandoned 并记录送审提案/变更集指针", {
                    "draft_status": abandoned_draft.get("status") if isinstance(abandoned_draft, dict) else None,
                    "submitted_proposal_id": draft_result.get("submitted_proposal_id"),
                    "submitted_changeset_id": draft_result.get("submitted_changeset_id")})
        pending_ids_total = [int(r["id"]) for r in props_after_submit if r["review_status"] == "pending"]
        require("merge.submit.exactly_one_new_pending_proposal_over_baseline",
                len(pending_ids_total) == pending_baseline + 1 and pid in pending_ids_total,
                "待审提案总数应只比基线多这一条", {"pending_ids": pending_ids_total, "baseline_pending": pending_baseline})
        wait_until(lambda: page.locator(f"#reorg-list article.reorg-card[data-changeset-id='{pending_cs_id}']").count() == 1,
                   "pending changeset card appears in list", "merge.submit.list_pending_card_wait")
        pending_card = page.locator(f"#reorg-list article.reorg-card[data-changeset-id='{pending_cs_id}']")
        card_text = pending_card.inner_text()
        require("merge.submit.list_shows_pending_changeset_and_proposal_link",
                pending_card.get_attribute("data-world-status") == "pending"
                and plan_second.get("title") in card_text
                and "待人工审核（尚未应用）" in card_text and ("提案 #" + str(pid)) in card_text,
                "本范围列表应刷新显示新待审变更集（待人工审核、提案号）", card_text[:300])
        check_overflow("merge.submit.no_horizontal_overflow_after_submit_and_list_refresh")

        current_step = "final_invariants"
        posts = [{"method": str(r.get("method") or ""), "path": str(r.get("path") or ""), "status": int(r.get("status") or 0)}
                 for r in logs.responses if str(r.get("method") or "").upper() == "POST"]
        count_200 = lambda suffix: sum(1 for s in statuses(suffix) if s == 200)
        counts = {
            "options_200": count_200("/api/reorg/options"),
            "objects_200": count_200("/api/reorg/objects"),
            "object_detail_200": count_200("/api/reorg/object_detail"),
            "list_200": count_200("/api/reorg/list"),
            "trial_200": count_200("/api/reorg/trial"),
            "preview_200": count_200("/api/reorg/preview"),
            "save_200": count_200("/api/reorg/save"),
            "submit_draft_200": count_200("/api/reorg/submit_draft"),
        }
        require("merge.http.real_local_service_post_chain_observed",
                counts["options_200"] == 1 and counts["objects_200"] == 7 and counts["object_detail_200"] == 4
                and counts["list_200"] == 5 and counts["trial_200"] == 2 and counts["preview_200"] == 1
                and counts["save_200"] == 1 and counts["submit_draft_200"] == 1
                and all(p["status"] == 200 for p in posts) and len(posts) == 22,
                "应真实观测到本机 /api/reorg POST 链：选项1、对象查找7、详情4、列表5、试查2、预览1、保存1、送审1（均 200）",
                {"post_counts": counts, "post_total": len(posts)})
        bad_urls = [str(r.get("url") or "") for r in logs.requests
                    if not _is_local_http(str(r.get("url") or ""), port)]
        require("merge.network.requests_only_local_loopback_port", not bad_urls,
                "页面所有请求必须只指向本视口临时 127.0.0.1 端口", {"bad_urls": bad_urls[:3], "total": len(logs.requests)})
        require("merge.network.external_network_attempts_zero", not acc.external_attempts,
                "不得出现任何外部/非本端口 HTTP 或 WebSocket 尝试", list(acc.external_attempts)[:4])
        require("merge.runtime.no_page_or_console_errors",
                not logs.page_errors and not logs.console_errors,
                "真实操作全流程不得出现未捕获页面异常或 console error",
                {"page_errors": list(logs.page_errors)[:3], "console_errors": list(logs.console_errors)[:3]})
        require("merge.runtime.no_failed_network_requests", not logs.failed_requests,
                "不得有网络层失败请求", list(logs.failed_requests)[:3])
        require_official_unchanged("merge.final.official_objects_unchanged", "结束前再次核对：无审批应用，正式对象全部保持基线")
        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("merge.cleanup.isolated_context_closed", bool(closed),
                "本视口的隔离浏览器上下文必须在报告前关闭", {"closed": bool(closed)})

    except _MergeFailure as exc:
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
    except Exception as exc:
        cid = "merge." + current_step + ".unexpected_error"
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
    return {
        "ok": ok,
        "status": "passed" if ok else "failed",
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
