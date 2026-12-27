"""R8 --scenario memory-review: real /internal draft review and inbox approval.

One fresh synthetic world/index/worklog plus a fresh headless Chromium context per
viewport. Fixture preparation consumes exactly one real queued memory event with the
injected fake model and closes its worker before browser launch. The browser opens
/internal, views a pending_review draft, previews one item (sources + isolated trial),
confirms and submits it to a pending proposal, approves it manually in the temporary
inbox, reads back that item as approved, and verifies the other item stays untouched,
the created object/evidence match, and no cross-group residue exists.
"""
from __future__ import annotations

import json
import re
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from rework_browser_fixture import ACCOUNT_A_NAME, ACCOUNT_B_NAME, GROUP_A_NAME, GROUP_B_NAME
except ImportError:  # pragma: no cover
    from .rework_browser_fixture import ACCOUNT_A_NAME, ACCOUNT_B_NAME, GROUP_A_NAME, GROUP_B_NAME  # type: ignore

SCENARIO_NAME = "memory-review"
ITEM0_TITLE = "小林整理群精华"
ITEM1_TITLE = "周三资料群公告"
SOURCE_QUOTE = "小林每周三负责整理群精华"
APPROVE_NOTE = "合成浏览器场景：人工批准记忆工作项 0"
BOOT_JS = (
    "() => { const w=document.getElementById('internal-work'), l=document.getElementById('internal-loading');"
    " const s=document.getElementById('internal-scope-name'); return !!(w&&!w.hidden&&l&&l.hidden&&s&&s.textContent.trim()); }"
)
ACTIVE_JS = (
    "() => { const a=document.activeElement; if(!a) return null; const s=getComputedStyle(a);"
    " const r=a.getBoundingClientRect(); return {id:a.id||'', tag:a.tagName, text:(a.innerText||'').trim().slice(0,90),"
    " outlineStyle:s.outlineStyle, outlineWidth:s.outlineWidth, boxShadow:s.boxShadow,"
    " inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
)
OVERFLOW_JS = "() => { const d=document.documentElement,b=document.body,vw=d.clientWidth; return {vw,dw:d.scrollWidth,bw:b.scrollWidth}; }"


class ScenarioFailure(AssertionError):
    def __init__(self, check_id: str, message: str, evidence: Any = None, *, recorded: bool = False):
        super().__init__(check_id + ": " + message)
        self.check_id = check_id
        self.message = message
        self.evidence = evidence
        self.recorded = recorded


def _short(value: Any, limit: int = 650) -> Any:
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


def _local(url: str, port: int) -> bool:
    try:
        u = urlsplit(str(url or ""))
        return u.scheme.lower() in ("http", "https") and (u.hostname or "").lower() == "127.0.0.1" and int(u.port or 0) == int(port)
    except (ValueError, TypeError):
        return False


def _rows_ro(path: str | Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    import sqlite3
    from contextlib import closing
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
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", "memory-review-" + step)[:80]
        path = target / (name + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return None


def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int],
                          fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]] | None = None,
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Drive /internal draft review and manual inbox approval for ONE isolated viewport."""
    started = time.monotonic()
    world = fixture["world_db"]
    worklog_db = fixture["worklog_db"]
    port = int(acc.server.port)
    vp_w, vp_h = int(viewport[0]), int(viewport[1])
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    spec = fixture["memory_scenario"]
    acct, room = int(spec["account"]), int(spec["room"])
    draft_id = str(spec["draft_id"])
    source_uids = [str(x) for x in spec.get("source_uids") or []]
    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None
    failure_detail: dict[str, Any] | None = None
    baseline_props = _rows_ro(world, "SELECT * FROM proposals ORDER BY id")
    baseline_ids = {int(r["id"]) for r in baseline_props}
    baseline_objects = _rows_ro(world, "SELECT * FROM objects ORDER BY id")
    baseline_object_ids = {int(r["id"]) for r in baseline_objects}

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
    def options_of(selector: str) -> list[dict[str, str]]:
        return page.locator(selector).evaluate(
            "el => Array.from(el.options || []).map(o => ({value:String(o.value), text:String(o.textContent||'')}))")

    def selected_text(selector: str) -> str:
        return page.locator(selector).evaluate(
            "el => {const o=el.options&&el.options[el.selectedIndex]; return o?String(o.textContent||''):'';}")

    def switch_scope(name: str, cid: str) -> dict[str, str]:
        if not page.locator("#scope").is_visible():
            page.locator("#menu-toggle").click()
            wait_until(lambda: page.locator("#scope").is_visible(), "scope drawer", cid + ".drawer_wait")
        opts = options_of("#scope")
        matches = [o for o in opts if name in o["text"]]
        require(cid + ".option", len(matches) == 1, "按可见群名应唯一定位当前账号群范围：" + name, {"matches": matches[:3]})
        if name not in selected_text("#scope"):
            page.locator("#scope").select_option(label=matches[0]["text"])
        wait_until(lambda: name in page.locator("#internal-scope-name").inner_text()
                   and page.locator("#internal-work").is_visible() and page.locator("#internal-loading").is_hidden(),
                   "scope ready", cid + ".ready_wait")
        if page.evaluate("() => document.body.classList.contains('drawer')"):
            page.keyboard.press("Escape")
            wait_until(lambda: not page.evaluate("() => document.body.classList.contains('drawer')"), "drawer close", cid + ".drawer_close")
        return matches[0]

    def statuses(suffix: str) -> list[int]:
        return [int(r.get("status") or 0) for r in (logs.responses if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def paths(path: str) -> int:
        return sum(1 for r in (logs.responses if logs is not None else []) if str(r.get("path") or "") == path)

    def bodies(suffix: str) -> list[Any]:
        return [r.get("body") for r in (logs.requests if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def last_body(suffix: str) -> Any:
        got = bodies(suffix)
        return got[-1] if got else None

    def overflow(cid: str) -> None:
        m = page.evaluate(OVERFLOW_JS) or {}
        require(cid, int(m.get("vw") or 0) == vp_w and int(m.get("dw") or 0) <= vp_w + 1
                and int(m.get("bw") or 0) <= vp_w + 1, "当前尺寸不得出现横向溢出", m)

    def text_of(selector: str) -> str:
        return page.locator(selector).first.inner_text(timeout=acc.timeout_ms)

    def draft_rows() -> list[dict[str, Any]]:
        return _rows_ro(worklog_db,
                        "SELECT id,status,revision,account_scope_id,group_scope_id,updated_ms "
                        "FROM memory_drafts ORDER BY id")

    def item_text(index: int) -> str:
        return page.locator('#memory-draft-items [data-draft-item-index="' + str(index) + '"]').inner_text(timeout=acc.timeout_ms)

    def tab_until(selector: str, limit_presses: int, cid: str) -> dict[str, Any]:
        for _ in range(limit_presses):
            page.keyboard.press("Tab")
            hit = page.evaluate("(s)=>{const a=document.activeElement; return !!(a&&a.matches&&a.matches(s));}", selector)
            if hit:
                return active() or {}
        raise ScenarioFailure(cid, "Tab 未到达控件", {"selector": selector, "active": _short(active(), 220)})

    def detail(message: str) -> dict[str, Any]:
        out: dict[str, Any] = {"step": step, "message": _short(message, 700)}
        if page is not None:
            try:
                out["url"] = page.url
            except Exception:
                pass
            for key, selector in (("memory_error", "#memory-error"), ("memory_state", "#memory-state"),
                                  ("worker_state", "#memory-worker-state"), ("draft_meta", "#memory-draft-meta"),
                                  ("review_ready", "#memory-review-ready"), ("review_result", "#memory-review-result"),
                                  ("review_outcome", "#memory-review-outcome")):
                try:
                    out[key] = _short(page.locator(selector).first.inner_text(timeout=500), 900)
                except Exception:
                    pass
            try:
                out["draft_items"] = _short(page.locator("#memory-draft-items").inner_text(timeout=500), 1200)
            except Exception:
                pass
            try:
                out["body"] = _short(page.locator("body").inner_text(timeout=1200), 2300)
            except Exception:
                pass
            try:
                out["active"] = active()
            except Exception:
                pass
            shot = _shot(evidence_dir, page, viewport_name, step)
            if shot:
                out["screenshot"] = shot
        if logs is not None:
            out["page_errors"] = list(logs.page_errors)[:4]
            out["console_errors"] = list(logs.console_errors)[:4]
            out["failed_requests"] = list(logs.failed_requests)[:4]
            out["responses"] = [{"path": r.get("path"), "status": r.get("status")} for r in list(logs.responses)[-20:]]
        return out

    try:
        step = "fixture_baseline"
        baseline_objects = _rows_ro(world, "SELECT * FROM objects ORDER BY id")
        baseline_memes = _rows_ro(world, "SELECT * FROM memes ORDER BY object_id")
        baseline_sources = _rows_ro(world, "SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role")
        baseline_evidence = _rows_ro(world, "SELECT * FROM proposal_evidence ORDER BY proposal_id,msg_uid,evidence_role")
        baseline_audits = _rows_ro(world, "SELECT * FROM audit_logs ORDER BY id")
        baseline_outbox = _rows_ro(world, "SELECT * FROM outbox_events ORDER BY seq")
        baseline_runs = _rows_ro(world, "SELECT * FROM curator_runs ORDER BY run_id")
        baseline_draft_meta = draft_rows()
        baseline_jobs = _rows_ro(worklog_db, "SELECT * FROM memory_jobs ORDER BY event_id")
        baseline_pending = [r for r in baseline_props if r.get("review_status") == "pending"]
        baseline_writes = {
            "proposals": baseline_props, "objects": baseline_objects, "memes": baseline_memes,
            "object_sources": baseline_sources, "proposal_evidence": baseline_evidence,
            "audit_logs": baseline_audits, "outbox_events": baseline_outbox, "curator_runs": baseline_runs,
        }
        require("memory.fixture.only_one_pending_review_draft_from_closed_worker",
                len(baseline_draft_meta) == 1 and str(baseline_draft_meta[0].get("id")) == draft_id
                and baseline_draft_meta[0].get("status") == "pending_review"
                and int(baseline_draft_meta[0].get("account_scope_id") or 0) == acct
                and int(baseline_draft_meta[0].get("group_scope_id") or 0) == room
                and spec.get("draft_status") == "pending_review" and int(spec.get("item_count") or 0) == 2
                and spec.get("titles") == [ITEM0_TITLE, ITEM1_TITLE]
                and spec.get("calls") == ["screen", "curator"] and spec.get("worker_running_after_fixture") is False
                and bool(baseline_jobs) and all(r.get("status") not in ("queued", "running") for r in baseline_jobs)
                and str(baseline_jobs[0].get("draft_id")) == draft_id,
                "夹具准备应仅经真实后台队列消费一次事件生成一份两项 pending_review 稿并已关闭工作者",
                {"draft_status": baseline_draft_meta[0].get("status") if baseline_draft_meta else None,
                 "job_statuses": [r.get("status") for r in baseline_jobs], "calls": spec.get("calls"),
                 "worker_running": spec.get("worker_running_after_fixture")})
        require("memory.fixture.baseline_proposals_unrelated_only",
                len(baseline_props) == 9 and len(baseline_pending) == 1
                and baseline_pending[0].get("action_type") == "publish_field_template"
                and not baseline_memes and not baseline_sources,
                "基线应为一待审模板和既有对象，尚无记忆梗或来源写入",
                {"proposal_count": len(baseline_props), "pending_ids": [r.get("id") for r in baseline_pending],
                 "memes": len(baseline_memes), "sources": len(baseline_sources)})

        def no_formal_writes(cid: str, message: str) -> None:
            current = {
                "proposals": _rows_ro(world, "SELECT * FROM proposals ORDER BY id"),
                "objects": _rows_ro(world, "SELECT * FROM objects ORDER BY id"),
                "memes": _rows_ro(world, "SELECT * FROM memes ORDER BY object_id"),
                "object_sources": _rows_ro(world, "SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role"),
                "proposal_evidence": _rows_ro(world, "SELECT * FROM proposal_evidence ORDER BY proposal_id,msg_uid,evidence_role"),
                "audit_logs": _rows_ro(world, "SELECT * FROM audit_logs ORDER BY id"),
                "outbox_events": _rows_ro(world, "SELECT * FROM outbox_events ORDER BY seq"),
                "curator_runs": _rows_ro(world, "SELECT * FROM curator_runs ORDER BY run_id"),
            }
            changed = [name for name, before in baseline_writes.items() if current[name] != before]
            require(cid, not changed, message, {"changed": changed})

        step = "isolated_context"
        ctx, ws_guarded = acc.new_isolated_context((vp_w, vp_h))
        require("memory.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("memory.context.websocket_guard_installed", bool(ws_guarded),
                "route_web_socket 守卫不可用，无法证明非本端口 WebSocket 被阻止")
        page, logs = acc._new_page((vp_w, vp_h), context=ctx)
        resp = page.goto(acc.server.base_url + "/internal", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("memory.boot.http_200", resp is not None and int(resp.status) == 200, "内部功能页应返回 HTTP 200")
        wait_until(lambda: page.evaluate(BOOT_JS), "internal page boot", "memory.boot.dom_ready")

        step = "focus_and_scope"
        page.keyboard.press("Tab")
        first = active() or {}
        require("memory.focus.first_tab_skip_link",
                first.get("id") == "skip" and str(first.get("tag") or "").upper() == "A" and _focus_ok(first),
                "首次 Tab 应聚焦跳到正文链接并显示可见焦点", first)
        refresh_focus = tab_until("#internal-refresh", 160, "memory.focus.refresh_focus")
        require("memory.focus.refresh_focus_visible", _focus_ok(refresh_focus),
                "内部功能页真实刷新按钮键盘聚焦时应有可见焦点", refresh_focus)
        scope_opt = switch_scope(GROUP_A_NAME, "memory.scope.target_by_name")
        require("memory.scope.target_account_and_group_selected",
                ACCOUNT_A_NAME in selected_text("#scope") and GROUP_A_NAME in selected_text("#scope")
                and GROUP_B_NAME not in selected_text("#scope")
                and ACCOUNT_A_NAME in scope_opt.get("text", "") and GROUP_A_NAME in scope_opt.get("text", "")
                and any(GROUP_B_NAME in o["text"] and ACCOUNT_A_NAME in o["text"] for o in options_of("#scope")),
                "应按可见账号群名称选择目标范围，并列出同账号另一授权群",
                {"selected": selected_text("#scope"), "option": scope_opt})
        wait_until(lambda: page.locator("#memory-drafts [data-memory-draft-view]").count() == 1
                   and page.locator("#memory-worker-state").inner_text().strip() == "后台未运行"
                   and "待人工核对" in page.locator("#memory-drafts").inner_text()
                   and "2 个候选" in page.locator("#memory-drafts").inner_text(),
                   "target memory draft list ready", "memory.list.target_ready_wait")
        worker_state = text_of("#memory-worker-state")
        memory_state = text_of("#memory-state")
        draft_list_text = text_of("#memory-drafts")
        runtime_note = text_of("#memory-runtime-note")
        require("memory.list.shows_one_pending_draft_and_worker_stopped",
                draft_list_text.count("只读查看草稿与证据") == 1 and "待人工核对" in draft_list_text
                and "2 个候选" in draft_list_text and worker_state == "后台未运行" and memory_state == "已启用"
                and "后台记忆工作者：已提供但当前未运行" in runtime_note and "独立用量说明" in runtime_note,
                "目标范围应列出唯一待人工核对的双项记忆稿，且后台真实显示未运行",
                {"worker": worker_state, "memory": memory_state, "draft_list": draft_list_text[:420]})
        require("memory.list.no_stale_placeholder_or_direct_approval_claim",
                all(token not in runtime_note for token in ("待后台适配", "尚未接入", "本页不会送审"))
                and "批准只能在收件箱" in text_of("#memory-review-explainer")
                and "本页不提供直接批准" in text_of("#memory-review-explainer"),
                "运行状态与审批说明必须是已接入后的真实口径", {"note": runtime_note[:500]})
        overflow("memory.internal.boot.no_horizontal_overflow")

        step = "view_draft"
        require("memory.draft.reader_hidden_before_open", page.locator("#memory-draft-reader").is_hidden(),
                "尚未打开工作稿前只读查看器应隐藏")
        page.locator("#memory-drafts [data-memory-draft-view]").click()
        wait_until(lambda: page.locator("#memory-draft-reader").is_visible()
                   and page.locator("#memory-draft-items .internal-draft-item").count() == 2
                   and page.locator("#memory-draft-items [data-draft-item-index]").count() == 2
                   and "共 2 条" in text_of("#memory-draft-meta")
                   and "正在读取" not in text_of("#memory-draft-meta")
                   and "正在读取" not in text_of("#memory-draft-pre"),
                   "draft reader loaded", "memory.draft.reader_ready_wait")

        meta_before = text_of("#memory-draft-meta")
        notice_before = text_of("#memory-draft-notice")
        items_before = page.locator("#memory-draft-items").inner_text()
        require("memory.draft.one_readonly_draft_two_unsubmitted_items",
                "查看不会送审" in notice_before and "批准另在收件箱" in notice_before
                and ITEM0_TITLE in items_before and ITEM1_TITLE in items_before
                and items_before.count("未送审") == 2
                and "已关联提案 0 条" in meta_before and "待审批 0 条" in meta_before
                and "已批准 0 条" in meta_before and "共 2 条" in meta_before,
                "真实只读查看应展示同一工作稿两项，均未送审且尚无获批提案",
                {"meta": meta_before, "items": items_before[:900], "notice": notice_before[:220]})
        visible_text = page.locator("body").inner_text()
        require("memory.draft.no_synthetic_secret_or_sender_wxid",
                "sk-synthetic-api-review-secret-123456" not in visible_text and "wxid_" not in visible_text,
                "只读工作稿页面不得暴露注入假模型的合成密钥或 sender_wxid")
        overflow("memory.draft.viewed.no_horizontal_overflow")

        step = "preview"
        require("memory.review.cannot_submit_before_preview_or_confirmation",
                page.locator("#memory-review-submit").is_disabled()
                and page.locator("#memory-review-actions").is_hidden()
                and not page.locator("#memory-review-confirm").is_enabled()
                and not statuses("/api/internal/memory_review_submit")
                and not statuses("/api/internal/memory_review_preview"),
                "未预览且未确认时不得开放或发出送审请求")
        preview_before = len(statuses("/api/internal/memory_review_preview"))
        page.locator('#memory-draft-items [data-memory-review-item="0"]').click()
        wait_until(lambda: len(statuses("/api/internal/memory_review_preview")) > preview_before,
                   "memory review preview POST", "memory.preview.post_wait")
        require("memory.preview.post_200", statuses("/api/internal/memory_review_preview")[-1] == 200,
                "逐项核对预览应通过本机身份与本群范围 POST 返回 200",
                statuses("/api/internal/memory_review_preview")[-3:])
        preview_body = last_body("/api/internal/memory_review_preview")
        require("memory.preview.request_ui_scope_draft_item_only",
                isinstance(preview_body, dict) and set(preview_body) == {"account", "room", "draft_id", "item_index"}
                and int(preview_body.get("account") or 0) == acct and int(preview_body.get("room") or 0) == room
                and preview_body.get("draft_id") == draft_id and preview_body.get("item_index") == 0
                and not isinstance(preview_body.get("item_index"), bool),
                "预览 POST 只能带当前界面绑定的账号群、稿件与条目序号，不能夹带原始草案或范围",
                {"keys": sorted(preview_body) if isinstance(preview_body, dict) else None})
        wait_until(lambda: page.locator("#memory-review-panel").is_visible()
                   and "已核验" in text_of("#memory-review-ready")
                   and page.locator("#memory-review-actions").is_visible()
                   and page.locator("#memory-review-result .internal-source").count() >= 1
                   and page.locator("#memory-review-result .internal-trial-case").count() >= 1,
                   "preview rendered with sources and trial", "memory.preview.render_wait")

        ready_text = text_of("#memory-review-ready")
        heading_text = text_of("#memory-review-heading")
        preview_text = text_of("#memory-review-result")
        source_blocks = page.locator("#memory-review-result .internal-source").all_inner_texts()
        trial_cases = page.locator("#memory-review-result .internal-trial-case").all_inner_texts()
        require("memory.preview.source_and_trial_visible",
                "已核验" in ready_text and "可逐项确认送审" in ready_text
                and "第 1/2" in heading_text and ITEM0_TITLE in heading_text
                and "来源摘录" in preview_text and "已评分（" in preview_text
                and any(SOURCE_QUOTE in block and "小A" in block and "原消息时间" in block for block in source_blocks)
                and len(trial_cases) >= 3 and any("正例" in case for case in trial_cases)
                and any("反例" in case for case in trial_cases)
                and all("变更前：" in case and "变更后：" in case for case in trial_cases)
                and "sk-synthetic-api-review-secret-123456" not in preview_text and "wxid_" not in preview_text,
                "单项预览应显示命中条目的变更、具名带时点来源摘录及已评分正反例试查结果",
                {"ready": ready_text, "heading": heading_text, "sources": source_blocks[:2],
                 "trial_cases": trial_cases[:4]})
        require("memory.preview.unconfirmed_cannot_submit",
                page.locator("#memory-review-confirm").is_enabled()
                and not page.locator("#memory-review-confirm").is_checked()
                and page.locator("#memory-review-submit").is_disabled()
                and len(statuses("/api/internal/memory_review_submit")) == 0,
                "预览已就绪但未勾选人工确认时送审按钮仍禁用且不得发出送审 POST",
                {"confirm_checked": page.locator("#memory-review-confirm").is_checked(),
                 "submit_disabled": page.locator("#memory-review-submit").is_disabled()})
        no_formal_writes("memory.preview.no_world_or_proposal_writes",
                         "只读预览不得创建提案、改动正式对象/证据/审计或运行记录")
        require("memory.preview.no_worklog_draft_change", draft_rows() == baseline_draft_meta,
                "只读预览不得改动工作稿状态、修订或更新时间")
        overflow("memory.preview.no_horizontal_overflow")

        step = "confirm_and_submit"
        checkbox = page.locator("#memory-review-confirm")
        checkbox.check()
        require("memory.confirm.checked_enables_single_submit",
                checkbox.is_checked() and page.locator("#memory-review-submit").is_enabled()
                and len(statuses("/api/internal/memory_review_submit")) == 0,
                "只有真实勾选逐项确认后，单项送审按钮才应启用且尚未发送请求")
        submit_before = len(statuses("/api/internal/memory_review_submit"))
        page.locator("#memory-review-submit").click()
        wait_until(lambda: len(statuses("/api/internal/memory_review_submit")) > submit_before,
                   "memory review submit POST", "memory.submit.post_wait")
        require("memory.submit.post_200", statuses("/api/internal/memory_review_submit")[-1] == 200,
                "明确勾选后单项送审应通过本机服务 POST 返回 200",
                statuses("/api/internal/memory_review_submit")[-3:])
        submit_body = last_body("/api/internal/memory_review_submit")
        preview_token = submit_body.get("preview_token") if isinstance(submit_body, dict) else None
        token_ok = (isinstance(preview_token, str) and preview_token.startswith("mrv1:")
                    and len(preview_token) == 69 and all(ch in "0123456789abcdef" for ch in preview_token[5:]))
        require("memory.submit.request_bound_scope_item_token_and_confirm",
                isinstance(submit_body, dict)
                and set(submit_body) == {"account", "room", "draft_id", "item_index", "preview_token", "confirm"}
                and int(submit_body.get("account") or 0) == acct and int(submit_body.get("room") or 0) == room
                and submit_body.get("draft_id") == draft_id and submit_body.get("item_index") == 0
                and submit_body.get("confirm") is True and token_ok,
                "送审 POST 只携带当前账号群、稿件、条目、原预览票据和明确确认，不夹带草案",
                {"keys": sorted(submit_body) if isinstance(submit_body, dict) else None,
                 "item_index": submit_body.get("item_index") if isinstance(submit_body, dict) else None,
                 "confirm": submit_body.get("confirm") if isinstance(submit_body, dict) else None,
                 "preview_token_form_ok": token_ok})
        wait_until(lambda: page.locator("#memory-review-outcome").is_visible()
                   and "当前审批状态：待审批" in text_of("#memory-review-outcome")
                   and page.locator("#memory-review-outcome .internal-inbox-link").count() == 1
                   and "已关联提案 1 条" in text_of("#memory-draft-meta")
                   and "待审批 1 条" in text_of("#memory-draft-meta"),
                   "submitted item shows pending proposal and inbox link", "memory.submit.pending_ui_wait")

        outcome_text = text_of("#memory-review-outcome")
        inbox_href = page.locator("#memory-review-outcome .internal-inbox-link").get_attribute("href") or ""
        href_suffix = inbox_href[len("/inbox/"):] if inbox_href.startswith("/inbox/") else ""
        pid = int(href_suffix) if href_suffix.isdigit() else 0
        require("memory.submit.single_pending_proposal_link",
                pid > 0 and ("已生成待审提案 #" + str(pid)) in outcome_text
                and "当前审批状态：待审批" in outcome_text
                and "本页不提供直接批准" in outcome_text and "未自动批准" in outcome_text
                and inbox_href == "/inbox/" + str(pid),
                "勾选确认后界面应显示唯一新建待审提案编号及真实收件箱人工审核链接",
                {"heading": outcome_text[:420], "inbox_href": inbox_href})

        first_after = item_text(0)
        second_after = item_text(1)
        require("memory.submit.ui_one_pending_other_unsubmitted",
                "待审批" in first_after and "已批准" not in first_after
                and ("提案 #" + str(pid)) in first_after
                and page.locator('#memory-draft-items [data-draft-item-index="0"] .internal-inbox-link').count() == 1
                and "未送审" in second_after and "已批准" not in second_after and str(pid) not in second_after
                and page.locator('#memory-draft-items [data-draft-item-index="1"] .internal-inbox-link').count() == 0,
                "确认只送审选中的第 1 项为待审批，第 2 项仍为未送审且没有提案链接",
                {"first": first_after[:420], "second": second_after[:420]})
        require("memory.submit.draft_meta_one_pending_zero_approved",
                "已关联提案 1 条" in text_of("#memory-draft-meta")
                and "待审批 1 条" in text_of("#memory-draft-meta")
                and "已批准 0 条" in text_of("#memory-draft-meta"),
                "送审后仅 1 项关联待审批提案，尚无获批项", {"meta": text_of("#memory-draft-meta")})
        overflow("memory.submit.pending.no_horizontal_overflow")

        step = "verify_pending"
        proposals_after_submit = _rows_ro(world, "SELECT * FROM proposals ORDER BY id")
        new_props = [r for r in proposals_after_submit if int(r["id"]) not in baseline_ids]
        baseline_by_id = {int(r["id"]): r for r in baseline_props}
        require("memory.pending.exactly_one_new_proposal_and_existing_unchanged",
                len(proposals_after_submit) == len(baseline_props) + 1 and len(new_props) == 1
                and all(r == baseline_by_id[int(r["id"])] for r in proposals_after_submit if int(r["id"]) in baseline_ids),
                "确认单项送审应只新增一条提案，基线待审模板及其余提案不得变化",
                {"new_ids": [r.get("id") for r in new_props], "total": len(proposals_after_submit)})
        prop = new_props[0]
        payload = _json(prop.get("payload_json"), {})
        payload_fields = payload.get("fields") if isinstance(payload, dict) else None
        require("memory.pending.proposal_is_bound_create_object_for_item0",
                int(prop["id"]) == pid and prop.get("action_type") == "create_object"
                and prop.get("review_status") == "pending" and prop.get("target_object_id") is None
                and prop.get("base_version") is None and bool(prop.get("run_id"))
                and isinstance(payload, dict) and payload.get("object_type") == "meme"
                and int(payload.get("scope_id") or 0) == room
                and payload_fields == {"term": ITEM0_TITLE, "meaning": "每周三负责整理群精华"},
                "待审提案应为第 1 项真实 create_object/meme，绑定目标账号群及模型字段",
                {"id": prop.get("id"), "action": prop.get("action_type"), "status": prop.get("review_status"),
                 "payload": payload})

        proposal_evidence = _rows_ro(world,
            "SELECT proposal_id,msg_uid,evidence_role,excerpt,source_order FROM proposal_evidence "
            "WHERE proposal_id=? ORDER BY source_order", (pid,))
        require("memory.pending.item0_evidence_bound_to_source1_only",
                len(proposal_evidence) == 1 and int(proposal_evidence[0]["proposal_id"]) == pid
                and proposal_evidence[0].get("msg_uid") == source_uids[0]
                and proposal_evidence[0].get("evidence_role") == "support"
                and proposal_evidence[0].get("source_order") == 0
                and SOURCE_QUOTE in str(proposal_evidence[0].get("excerpt") or ""),
                "待审提案应只绑定第 1 项模型来源的原话与摘录，不含第 2 项",
                {"evidence": proposal_evidence})

        all_evidence = _rows_ro(world, "SELECT * FROM proposal_evidence ORDER BY proposal_id,msg_uid,evidence_role")
        require("memory.pending.existing_evidence_unchanged",
                [r for r in all_evidence if int(r["proposal_id"]) in baseline_ids] == baseline_evidence,
                "新增待审提案之外，既有提案证据不得变化")
        current_formal = {
            "objects": _rows_ro(world, "SELECT * FROM objects ORDER BY id"),
            "memes": _rows_ro(world, "SELECT * FROM memes ORDER BY object_id"),
            "object_sources": _rows_ro(world, "SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role"),
            "audit_logs": _rows_ro(world, "SELECT * FROM audit_logs ORDER BY id"),
            "outbox_events": _rows_ro(world, "SELECT * FROM outbox_events ORDER BY seq"),
        }
        formal_changed = [name for name, before in current_formal.items() if baseline_writes[name] != before]
        require("memory.pending.no_formal_object_source_audit_or_outbox_before_approval",
                not formal_changed, "仅送审不得创建正式对象、梗、来源、审计或 outbox 事件",
                {"changed": formal_changed})

        runs_after_submit = _rows_ro(world, "SELECT * FROM curator_runs ORDER BY run_id")
        new_runs = [r for r in runs_after_submit if str(r.get("run_id")) not in {str(x.get("run_id")) for x in baseline_runs}]
        require("memory.pending.single_manual_run_bound_to_proposal",
                len(new_runs) == 1 and new_runs[0].get("run_id") == prop.get("run_id"),
                "单项送审应只创建一条绑定原提案的手工整理记录",
                {"new_run_ids": [r.get("run_id") for r in new_runs], "proposal_run_id": prop.get("run_id")})
        require("memory.pending.draft_stays_pending_review", draft_rows() == baseline_draft_meta,
                "送审一项后工作稿仍为 pending_review，修订与更新时间不得提前改动",
                {"draft": draft_rows()})

        step = "inbox_manual_approval"
        page.locator("#memory-review-outcome .internal-inbox-link").click()
        wait_until(lambda: ("/inbox/" + str(pid)) in page.url and page.locator("#inbox-approve").is_visible(),
                   "temporary inbox detail opened from UI link", "memory.inbox.detail_open_wait")
        wait_until(lambda: page.locator("#inbox-approve").is_enabled(), "inbox approve enabled", "memory.inbox.approve_enable_wait")
        inbox_text = page.locator("body").inner_text()
        approve_label = page.locator("#inbox-approve").inner_text().strip()
        approve_suffix = "/inbox/" + str(pid) + "/approve"
        require("memory.inbox.detail_shows_target_fields_and_source_not_other_item",
                approve_label == "批准这条" and ITEM0_TITLE in inbox_text
                and "每周三负责整理群精华" in inbox_text and SOURCE_QUOTE in inbox_text and "小A" in inbox_text
                and ITEM1_TITLE not in inbox_text
                and "sk-synthetic-api-review-secret-123456" not in inbox_text
                and not page.locator("#review-confirm").evaluate("el => el.open === true"),
                "人工收件箱详情应显示待批目标字段、原话来源与批准按钮，不混入第 2 项或内部身份",
                {"approve_label": approve_label, "url": page.url})
        pending_rows = _rows_ro(world, "SELECT review_status,reviewed_at FROM proposals WHERE id=?", (pid,))
        require("memory.inbox.no_approval_before_manual_dialog_confirmation",
                pending_rows == [{"review_status": "pending", "reviewed_at": None}]
                and not statuses(approve_suffix) and not acc.external_attempts,
                "打开收件箱或点击前提案仍为待审批，尚未发出批准 POST")

        overflow("memory.inbox.detail.no_horizontal_overflow")
        page.locator("#inbox-approve").click()
        wait_until(lambda: page.locator("#review-confirm").evaluate("el => el.open === true"),
                   "nested approval confirmation dialog", "memory.inbox.dialog_wait")
        question_text = text_of("#review-question")
        impact_text = text_of("#review-impact")
        dialog_items = text_of("#review-items")
        require("memory.inbox.explicit_manual_confirmation_dialog",
                "确认批准这 1 条提案？" in question_text and "确认批准" in text_of("#review-submit")
                and "将改动写入以下范围" in impact_text
                and str(pid) in dialog_items and ITEM0_TITLE in dialog_items
                and not statuses(approve_suffix),
                "点击批准只应打开明确原生确认对话框并展示该提案，不得在确认前发出批准请求",
                {"question": question_text, "items": dialog_items[:320]})
        page.locator("#review-note").fill(APPROVE_NOTE)
        require("memory.inbox.manual_note_entered", page.locator("#review-note").input_value() == APPROVE_NOTE,
                "人工审核备注应实际输入确认对话框")
        approve_before = len(statuses(approve_suffix))
        page.locator("#review-submit").click()
        wait_until(lambda: len(statuses(approve_suffix)) > approve_before,
                   "manual inbox approve POST", "memory.inbox.approve_post_wait")
        require("memory.inbox.approve_post_200", statuses(approve_suffix)[-1] == 200,
                "点击确认批准后真实审批 POST 应返回 200", statuses(approve_suffix)[-3:])
        approve_body = last_body(approve_suffix)
        require("memory.inbox.approve_post_carries_manual_note_only",
                isinstance(approve_body, dict) and set(approve_body) == {"note"}
                and approve_body.get("note") == APPROVE_NOTE,
                "人工批准 POST 应只携带本次手填审核备注，不代填范围或目标", approve_body)

        wait_until(lambda: urlsplit(page.url).path == "/inbox"
                   and ("reviewed=" + str(pid)) in page.url and "result=success" in page.url
                   and page.locator(".review-feedback").count() >= 1,
                   "inbox approval success redirect", "memory.inbox.approved_redirect_wait")
        feedback_text = page.locator(".review-feedback").first.inner_text()
        object_match = re.search(r"[?&]object=([0-9]+)", page.url)
        object_id = int(object_match.group(1)) if object_match else 0
        require("memory.inbox.redirect_reports_real_applied_object",
                object_id > 0 and "已落地" in feedback_text and ("对象 #" + str(object_id)) in feedback_text
                and page.locator('.review-feedback a[href="/inbox/' + str(pid) + '?view=handled"]').count() == 1,
                "确认批准后应跳转回真实结果，提示对象已落地并提供该提案审核记录链接",
                {"url": page.url, "feedback": feedback_text[:420]})
        overflow("memory.inbox.approved_list.no_horizontal_overflow")

        step = "verify_approved"
        proposals_final = _rows_ro(world, "SELECT * FROM proposals ORDER BY id")
        require("memory.approved.only_selected_proposal_changes_and_baseline_stays",
                len(proposals_final) == len(proposals_after_submit)
                and all(r == baseline_by_id[int(r["id"])] for r in proposals_final if int(r["id"]) in baseline_ids)
                and len([r for r in proposals_final if int(r["id"]) not in baseline_ids]) == 1,
                "人工批准只应改变本次新增提案状态，不得新增第二提案或修改既有待审模板")
        prop_final = next(r for r in proposals_final if int(r["id"]) == pid)
        require("memory.approved.proposal_marked_approved_by_human_with_note",
                prop_final.get("review_status") == "approved" and prop_final.get("reviewed_by") == "owner"
                and bool(prop_final.get("reviewed_at")) and prop_final.get("review_note") == APPROVE_NOTE,
                "收件箱人工批准后提案应 approved，记录 owner、实际时间与手填备注",
                {"status": prop_final.get("review_status"), "reviewed_by": prop_final.get("reviewed_by"),
                 "review_note": prop_final.get("review_note"), "reviewed_at": prop_final.get("reviewed_at")})
        objects_final = _rows_ro(world, "SELECT * FROM objects ORDER BY id")
        new_objects = [r for r in objects_final if int(r["id"]) not in baseline_object_ids]
        require("memory.approved.exactly_one_new_active_meme_in_target_group",
                len(objects_final) == len(baseline_objects) + 1 and len(new_objects) == 1
                and int(new_objects[0]["id"]) == object_id and new_objects[0].get("object_type") == "meme"
                and int(new_objects[0].get("scope_id") or 0) == room
                and new_objects[0].get("status") == "active" and int(new_objects[0].get("version") or 0) == 1,
                "批准应只新建一个目标账号群 active v1 梗对象",
                {"object_id": object_id, "new_objects": new_objects})

        meme_rows = _rows_ro(world, "SELECT * FROM memes WHERE object_id=?", (object_id,))
        require("memory.approved.created_meme_fields_match_confirmed_item",
                len(meme_rows) == 1 and int(meme_rows[0].get("scope_id") or 0) == room
                and meme_rows[0].get("term") == ITEM0_TITLE and meme_rows[0].get("meaning") == "每周三负责整理群精华",
                "获批正式梗对象的术语与释义应与送审核对项一致", meme_rows)
        source_rows = _rows_ro(world, "SELECT * FROM object_sources WHERE object_id=?", (object_id,))
        require("memory.approved.created_object_attaches_single_matching_source_only",
                len(source_rows) == 1 and source_rows[0].get("msg_uid") == source_uids[0]
                and source_rows[0].get("source_role") == "evidence",
                "获批对象应只关联第 1 项对应的原始消息证据，不夹带第 2 项来源", source_rows)
        all_sources_final = _rows_ro(world, "SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role")
        require("memory.approved.no_other_object_sources_added", all_sources_final == source_rows,
                "批准只应为新对象新增该条来源记录，其他对象来源不变")

        audits_final = _rows_ro(world, "SELECT * FROM audit_logs ORDER BY id")
        baseline_audit_ids = {int(r["id"]) for r in baseline_audits}
        new_audits = [r for r in audits_final if int(r["id"]) not in baseline_audit_ids]
        require("memory.approved.single_audit_rows_tied_to_object_proposal_and_owner",
                len(audits_final) == len(baseline_audits) + 1 and len(new_audits) == 1
                and new_audits[0].get("proposal_id") == pid and new_audits[0].get("target_object_id") == object_id
                and new_audits[0].get("actor_type") == "owner" and new_audits[0].get("actor_id") == "owner"
                and new_audits[0].get("action") == "create_object" and new_audits[0].get("to_version") == 1
                and [r for r in audits_final if int(r["id"]) in baseline_audit_ids] == baseline_audits,
                "批准应只新增一条 owner 审计，绑定该提案、新对象与 v1", new_audits)
        outbox_final = _rows_ro(world, "SELECT * FROM outbox_events ORDER BY seq")
        baseline_outbox_seqs = {int(r["seq"]) for r in baseline_outbox}
        new_outbox = [r for r in outbox_final if int(r["seq"]) not in baseline_outbox_seqs]
        require("memory.approved.single_upsert_outbox_for_new_object_only",
                len(outbox_final) == len(baseline_outbox) + 1 and len(new_outbox) == 1
                and new_outbox[0].get("aggregate_type") == "object"
                and str(new_outbox[0].get("aggregate_id")) == str(object_id)
                and new_outbox[0].get("event_type") == "upsert" and new_outbox[0].get("aggregate_version") == 1
                and [r for r in outbox_final if int(r["seq"]) in baseline_outbox_seqs] == baseline_outbox,
                "批准应只为新正式对象追加一条 upsert v1 outbox", new_outbox)

        evidence_final_all = _rows_ro(world, "SELECT * FROM proposal_evidence ORDER BY proposal_id,msg_uid,evidence_role")
        require("memory.approved.evidence_rows_remain_exactly_the_item0_source",
                [r for r in evidence_final_all if int(r["proposal_id"]) in baseline_ids] == baseline_evidence
                and [r for r in evidence_final_all if int(r["proposal_id"]) not in baseline_ids] == proposal_evidence,
                "批准只落对象与来源，不应改写或增加第 2 项提案证据")
        runs_final = _rows_ro(world, "SELECT * FROM curator_runs ORDER BY run_id")
        require("memory.approved.only_original_single_manual_run_remains",
                len(runs_final) == len(baseline_runs) + 1
                and [r for r in runs_final if str(r.get("run_id")) not in {str(x.get("run_id")) for x in baseline_runs}] == new_runs,
                "批准不应另建整理任务或遗留第二项运行记录")
        require("memory.approved.draft_stays_pending_review_for_other_item", draft_rows() == baseline_draft_meta,
                "多稿整稿状态不得随单项批准改成已批准，工作稿仍 pending_review")
        work_scopes = _rows_ro(worklog_db,
            "SELECT DISTINCT account_scope_id,group_scope_id FROM memory_drafts "
            "UNION SELECT DISTINCT account_scope_id,group_scope_id FROM memory_jobs "
            "UNION SELECT DISTINCT account_scope_id,group_scope_id FROM memory_events")
        require("memory.approved.worklog_rows_only_target_account_group",
                {(int(r["account_scope_id"]), int(r["group_scope_id"])) for r in work_scopes} == {(acct, room)},
                "工作库的记忆稿、任务和事件必须全部属于目标账号群，无跨群残留", work_scopes)

        step = "readback_internal"
        resp_back = page.goto(acc.server.base_url + "/internal", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("memory.readback.internal_http_200", resp_back is not None and int(resp_back.status) == 200,
                "批准后重新打开内部功能页应返回 HTTP 200")
        wait_until(lambda: page.evaluate(BOOT_JS), "internal reopened", "memory.readback.boot_wait")
        scope_back = switch_scope(GROUP_A_NAME, "memory.readback.scope_by_name")
        wait_until(lambda: page.locator("#memory-drafts [data-memory-draft-view]").count() == 1
                   and "待人工核对" in page.locator("#memory-drafts").inner_text(),
                   "original draft still listed after approval", "memory.readback.list_wait")
        require("memory.readback.target_scope_restored",
                ACCOUNT_A_NAME in selected_text("#scope") and GROUP_A_NAME in scope_back.get("text", ""),
                "批准后应按可见账号群名返回目标范围")
        page.locator("#memory-drafts [data-memory-draft-view]").click()
        wait_until(lambda: page.locator("#memory-draft-reader").is_visible()
                   and page.locator("#memory-draft-items .internal-draft-item").count() == 2
                   and "已批准 1 条" in text_of("#memory-draft-meta")
                   and "已关联提案 1 条" in text_of("#memory-draft-meta"),
                   "approved item status read back inside internal page", "memory.readback.reader_wait")

        readback_meta = text_of("#memory-draft-meta")
        first_final = item_text(0)
        second_final = item_text(1)
        first_final_href = page.locator('#memory-draft-items [data-draft-item-index="0"] .internal-inbox-link').get_attribute("href")
        require("memory.readback.item0_approved_item1_still_unsubmitted",
                "已批准" in first_final and ("提案 #" + str(pid)) in first_final
                and APPROVE_NOTE in first_final and "待审批" not in first_final
                and first_final_href == "/inbox/" + str(pid)
                and "未送审" in second_final and "已批准" not in second_final
                and str(pid) not in second_final
                and page.locator('#memory-draft-items [data-draft-item-index="1"] .internal-inbox-link').count() == 0
                and "已关联提案 1 条" in readback_meta and "待审批 0 条" in readback_meta
                and "已批准 1 条" in readback_meta and "共 2 条" in readback_meta,
                "回读应确认仅第 1 项已批准并保留人工备注与原提案链接，第 2 项仍未送审且不自动批准",
                {"meta": readback_meta, "first": first_final[:520], "second": second_final[:420]})
        readback_body = page.locator("body").inner_text()
        require("memory.readback.no_secret_or_sender_identity", "sk-synthetic-api-review-secret-123456" not in readback_body
                and "wxid_" not in readback_body, "回读界面不得暴露合成密钥或 sender_wxid")
        overflow("memory.readback.approved_item.no_horizontal_overflow")

        step = "scope_isolation"
        switch_scope(GROUP_B_NAME, "memory.scope.other_group_by_name")
        wait_until(lambda: GROUP_B_NAME in text_of("#internal-scope-name")
                   and ACCOUNT_A_NAME in selected_text("#scope")
                   and page.locator("#memory-drafts [data-memory-draft-view]").count() == 0
                   and "尚无记忆工作稿" in text_of("#memory-drafts")
                   and page.locator("#memory-draft-reader").is_hidden(),
                   "other same-account group loaded without target memory draft", "memory.scope.other_group_wait")
        other_body = page.locator("body").inner_text()
        require("memory.scope.other_group_clears_previous_draft_and_has_no_residue",
                GROUP_B_NAME in selected_text("#scope") and GROUP_A_NAME not in selected_text("#scope")
                and page.locator("#memory-draft-reader").is_hidden()
                and page.locator("#memory-draft-items .internal-draft-item").count() == 0
                and page.locator("#memory-review-result").inner_text().strip() == ""
                and page.locator("#memory-review-outcome").inner_text().strip() == ""
                and page.locator("#memory-review-actions").is_hidden()
                and all(token not in other_body for token in (ITEM0_TITLE, ITEM1_TITLE, SOURCE_QUOTE, APPROVE_NOTE, "已批准 1 条")),
                "切到同账号另一授权群后应清除旧稿、来源、核对结果、确认与批准回读，不残留目标群数据",
                {"scope": selected_text("#scope"), "drafts": text_of("#memory-drafts")[:260]})
        overflow("memory.scope.other_group.no_horizontal_overflow")

        switch_scope(GROUP_A_NAME, "memory.scope.return_target_by_name")
        wait_until(lambda: GROUP_A_NAME in selected_text("#scope")
                   and ACCOUNT_A_NAME in selected_text("#scope")
                   and page.locator("#memory-drafts [data-memory-draft-view]").count() == 1,
                   "target scope restored after other-group isolation check", "memory.scope.return_wait")
        require("memory.scope.return_target_starts_without_stale_reader",
                page.locator("#memory-draft-reader").is_hidden()
                and page.locator("#memory-review-result").inner_text().strip() == "",
                "切回目标群应重新读取，不得沿用先前浏览器里的已批准预览")
        page.locator("#memory-drafts [data-memory-draft-view]").click()
        wait_until(lambda: page.locator("#memory-draft-reader").is_visible()
                   and page.locator("#memory-draft-items .internal-draft-item").count() == 2
                   and "已批准 1 条" in text_of("#memory-draft-meta"),
                   "target draft reopened after round trip", "memory.scope.return_reader_wait")
        require("memory.scope.return_target_reads_same_persisted_item_states",
                "已批准" in item_text(0) and ("提案 #" + str(pid)) in item_text(0)
                and "未送审" in item_text(1) and "已批准" not in item_text(1)
                and "已批准 1 条" in text_of("#memory-draft-meta") and "待审批 0 条" in text_of("#memory-draft-meta"),
                "切回目标群重新打开后仍应从 world 回读仅第 1 项 approved、第 2 项未送审")
        overflow("memory.scope.return_target.no_horizontal_overflow")

        step = "network_and_cleanup"
        bad_urls = [str(r.get("url") or "") for r in logs.requests if not _local(str(r.get("url") or ""), port)]
        require("memory.network.requests_only_local_loopback_port", not bad_urls,
                "页面全部请求必须指向本视口 127.0.0.1 临时端口", bad_urls[:3])
        require("memory.network.external_attempts_zero", not acc.external_attempts,
                "不得有任何外联或非本端口 WebSocket 尝试", list(acc.external_attempts)[:3])
        require("memory.runtime.no_failed_requests_no_page_or_console_errors",
                not logs.failed_requests and not logs.page_errors and not logs.console_errors,
                "全流程不得出现失败请求、页面异常或 console error",
                {"failed": logs.failed_requests[:3], "page": logs.page_errors[:3], "console": logs.console_errors[:3]})
        posts_seen = [r for r in logs.responses if r.get("method") == "POST"]
        require("memory.http.post_chain_all_200",
                statuses("/api/internal/memory_review_preview") == [200]
                and statuses("/api/internal/memory_review_submit") == [200]
                and statuses(approve_suffix) == [200]
                and len(statuses("/api/internal/memory_draft")) >= 2
                and all(s == 200 for s in statuses("/api/internal/memory_draft"))
                and bool(posts_seen) and all(int(r.get("status") or 0) == 200 for r in posts_seen),
                "应真实观测本机逐项预览、送审、临时收件箱批准等 POST 链均 200 且批准仅一次",
                {"approval": statuses(approve_suffix), "preview": statuses("/api/internal/memory_review_preview"),
                 "submit": statuses("/api/internal/memory_review_submit"),
                 "draft_reads": statuses("/api/internal/memory_draft")})
        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("memory.cleanup.isolated_context_closed", bool(closed), "本视口隔离浏览器上下文必须关闭")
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
        cid = "memory." + step + ".unexpected_error"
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
