"""R8 --scenario model-settings: real /assistant model settings in isolated browsers.

Run only via tools/eval/rework_browser.py --scenario model-settings. Each viewport
gets a fresh synthetic temp root, independent loopback admin server, fresh headless
Chromium profile and a keyless counting loopback provider stub. The scenario edits
ordinary streaming and per-dimension timeout controls, saves/reloads drafts, views
declared capabilities then cancels; it never clicks a probe/test/trial button.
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
    from rework_browser_fixture import ACCOUNT_A_NAME, ACCOUNT_B_NAME
except ImportError:  # pragma: no cover
    from .rework_browser_fixture import ACCOUNT_A_NAME, ACCOUNT_B_NAME  # type: ignore

SCENARIO_NAME = "model-settings"
PRIMARY_STREAM = "1"
BACKUP_STREAM = "0"
PRIMARY_DIMS = {"connect_timeout_s": "12.5", "first_response_timeout_s": "18.5", "stall_timeout_s": "7.5"}
BACKUP_DIMS = {"connect_timeout_s": "9.25", "first_response_timeout_s": "16.5", "stall_timeout_s": "6.25"}
B_DIMS = {"connect_timeout_s": "4.5", "first_response_timeout_s": "11.5", "stall_timeout_s": "3.25"}
BOOT_JS = (
    "() => { const s=document.getElementById('settings'), w=document.getElementById('profile-wait');"
    " const c=document.getElementById('chains'), t=document.getElementById('task-reply');"
    " return !!(s&&!s.hidden&&w&&w.hidden&&c&&!c.hidden&&t&&t.querySelector('.model-first')"
    " &&document.getElementById('revision').textContent.trim()); }"
)
ACTIVE_JS = (
    "() => { const a=document.activeElement; if(!a) return null; const s=getComputedStyle(a);"
    " const r=a.getBoundingClientRect(); return {id:a.id||'', tag:a.tagName, text:(a.innerText||'').trim().slice(0,80),"
    " outlineStyle:s.outlineStyle, outlineWidth:s.outlineWidth, boxShadow:s.boxShadow,"
    " inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
)
OVERFLOW_JS = (
    "() => { const d=document.documentElement,b=document.body,vw=d.clientWidth;"
    " return {vw, dw:d.scrollWidth, bw:b.scrollWidth}; }"
)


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
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", "model-settings-" + step)[:80]
        path = target / (name + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return None


def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int],
                          fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]] | None = None,
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Drive the real model settings page for ONE isolated viewport and synthetic provider stub."""
    started = time.monotonic()
    world = fixture["world_db"]
    worklog_db = fixture["worklog_db"]
    port = int(acc.server.port)
    vp_w, vp_h = int(viewport[0]), int(viewport[1])
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    service = fixture["model_service"]
    spec = fixture["models_scenario"]
    primary, backup = str(spec["primary"]), str(spec["backup"])
    primary_id, backup_id = str(spec["model_ids"][primary]), str(spec["model_ids"][backup])
    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None
    failure_detail: dict[str, Any] | None = None
    baseline_props = _rows(world, "SELECT id,review_status,action_type FROM proposals ORDER BY id")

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
        require(cid + ".option", len(matches) == 1, "按可见名称应唯一定位选项：" + name,
                {"selector": selector, "matches": matches[:3]})
        opt = matches[0]
        page.locator(selector).select_option(label=opt["text"])
        require(cid + ".bound", page.locator(selector).input_value() == opt["value"],
                "选择后应绑定对应选项", {"text": opt["text"], "value": opt["value"]})
        return opt

    def switch_account(name: str, cid: str) -> dict[str, str]:
        if not page.locator("#account-select").is_visible():
            page.locator("#menu-toggle").click()
            wait_until(lambda: page.locator("#account-select").is_visible(), "account drawer", cid + ".drawer_wait")
        opts = options_of("#account-select")
        matches = [o for o in opts if name in o["text"]]
        require(cid + ".option", len(matches) == 1, "按可见账号名称应唯一定位选项：" + name, {"matches": matches[:3]})
        page.locator("#account-select").select_option(label=matches[0]["text"])
        wait_until(lambda: name in page.locator("#account-title").inner_text(), "account switched", cid + ".title_wait")
        if page.evaluate("() => document.body.classList.contains('drawer')"):
            page.keyboard.press("Escape")
            wait_until(lambda: not page.evaluate("() => document.body.classList.contains('drawer')"), "drawer closed", cid + ".drawer_close")
        return matches[0]

    def statuses(suffix: str) -> list[int]:
        return [int(r.get("status") or 0) for r in (logs.responses if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def paths(path: str) -> int:
        return sum(1 for r in (logs.responses if logs is not None else []) if str(r.get("path") or "") == path)

    def bodies(suffix: str) -> list[Any]:
        return [r.get("body") for r in (logs.requests if logs is not None else [])
                if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)]

    def overflow(cid: str) -> dict[str, Any]:
        m = page.evaluate(OVERFLOW_JS) or {}
        require(cid, int(m.get("vw") or 0) == vp_w and int(m.get("dw") or 0) <= vp_w + 1
                and int(m.get("bw") or 0) <= vp_w + 1, "当前尺寸不得出现横向溢出", m)
        return m

    def profiles() -> list[dict[str, Any]]:
        return _rows(worklog_db, "SELECT owner,revision,action,body,created_at FROM studio_profiles ORDER BY owner,revision")

    def reply_body(row: dict[str, Any]) -> Any:
        body = _json(row.get("body"), {})
        return body.get("reply") if isinstance(body, dict) else None

    def clean_detail(message: str) -> dict[str, Any]:
        out: dict[str, Any] = {"step": step, "message": _short(message, 750)}
        if page is not None:
            try:
                out["url"] = page.url
            except Exception:
                pass
            for key, sel in (("revision", "#revision"), ("account", "#account-title"), ("toast", ".console-toast"),
                             ("dialog", "#settings-dialog .console-dialog-body")):
                try:
                    out[key] = _short(page.locator(sel).inner_text(timeout=600), 500)
                except Exception:
                    pass
            try:
                out["active"] = active()
            except Exception:
                pass
            try:
                out["body"] = _short(page.locator("body").inner_text(timeout=1200), 1600)
            except Exception:
                pass
            shot = _shot(evidence_dir, page, viewport_name, step)
            if shot:
                out["screenshot"] = shot
        if logs is not None:
            out["page_errors"] = list(logs.page_errors)[:4]
            out["console_errors"] = list(logs.console_errors)[:4]
            out["failed_requests"] = list(logs.failed_requests)[:4]
            out["responses"] = [{"path": r.get("path"), "status": r.get("status")} for r in list(logs.responses)[-16:]]
        try:
            out["virtual_hits"] = list(service.hits)[:5]
        except Exception:
            pass
        return out

    try:
        step = "fixture_baseline"
        require("model-settings.fixture.keyless_virtual_provider_ready",
                service.url.startswith("http://127.0.0.1:") and service.url != acc.server.base_url
                and service.hits == [] and primary == "synth-primary" and backup == "synth-backup"
                and profiles() == [] and len(baseline_props) == 9,
                "每视口应有独立无密钥本地虚拟服务与干净基线（无已存草稿）",
                {"virtual_url": service.url, "hits": len(service.hits), "profiles": len(profiles())})

        step = "isolated_context_and_boot"
        ctx, ws_guarded = acc.new_isolated_context((vp_w, vp_h))
        require("model-settings.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("model-settings.context.websocket_guard_installed", bool(ws_guarded), "route_web_socket 守卫不可用")
        page, logs = acc._new_page((vp_w, vp_h), context=ctx)
        resp = page.goto(acc.server.base_url + "/assistant#models/reply", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("model-settings.boot.http_200", resp is not None and int(resp.status) == 200, "设置页应返回 HTTP 200")
        wait_until(lambda: page.evaluate(BOOT_JS), "model settings boot", "model-settings.boot.dom_ready")
        require("model-settings.boot.real_models_page_default_account_a",
                "模型与搜索" in page.title() and ACCOUNT_A_NAME in page.locator("#account-title").inner_text()
                and len(options_of("#account-select")) == 2 and page.locator("#chains").is_visible(),
                "应以账号 A 打开真实模型设置页并列出两个合成账号",
                {"title": page.title(), "account": page.locator("#account-title").inner_text()[:120]})
        main = '#task-reply .model-main[data-pos="0"]'
        pri = '#task-reply .model-first'
        bak = '#task-reply .backup-entry[data-pos="1"]'
        def val(scope, slot):
            return page.locator(scope + ' [data-slot="' + slot + '"]').input_value()
        require("model-settings.boot.virtual_primary_backup_rows_by_name",
                val(main, "provider") == primary and val(main, "model") == primary_id
                and val(bak, "provider") == backup and val(bak, "model") == backup_id
                and val(pri, "use_streaming") == "" and val(bak, "use_streaming") == ""
                and all(val(pri, k) == "" and val(bak, k) == "" for k in PRIMARY_DIMS)
                and page.locator("#draft").is_disabled() and "使用启动配置" in page.locator("#revision").inner_text(),
                "首备行应显示合成主/备虚拟服务，初始流式和分维时限为空、草稿未修改",
                {"primary": [val(main, "provider"), val(main, "model")], "backup": [val(bak, "provider"), val(bak, "model")]})
        require("model-settings.boot.no_probe_or_model_request_yet",
                service.hits == [] and not statuses("/api/services/probe") and not statuses("/api/assistant/trial"),
                "打开真实设置页不得向虚拟服务发任何探测/模型请求", {"hits": service.hits})
        overflow("model-settings.boot.no_horizontal_overflow")

        step = "keyboard_focus"
        page.keyboard.press("Tab")
        first = active() or {}
        require("model-settings.keyboard.tab_focus_visible", _focus_ok(first),
                "键盘 Tab 聚焦元素应进入视口并显示可见焦点", first)
        stream_locator = page.locator(pri + ' [data-slot="use_streaming"]')
        stream_locator.focus()
        stream_focus = active() or {}
        require("model-settings.keyboard.stream_control_focus_visible",
                stream_focus.get("tag") == "SELECT" and _focus_ok(stream_focus),
                "首选流式控件聚焦时应有可见焦点样式", stream_focus)
        step = "edit_primary_backup_controls"
        page.locator(pri + ' [data-slot="use_streaming"]').select_option(label="开启")
        wait_until(lambda: val(pri, "use_streaming") == PRIMARY_STREAM, "primary streaming 开启", "model-settings.edit.primary_stream_wait")
        for key, value in PRIMARY_DIMS.items():
            page.locator(pri + ' [data-slot="' + key + '"]').fill(value)
        page.locator(bak + ' [data-slot="use_streaming"]').select_option(label="关闭")
        wait_until(lambda: val(bak, "use_streaming") == BACKUP_STREAM, "backup streaming 关闭", "model-settings.edit.backup_stream_wait")
        for key, value in BACKUP_DIMS.items():
            page.locator(bak + ' [data-slot="' + key + '"]').fill(value)
        require("model-settings.edit.primary_and_backup_values_set",
                val(pri, "use_streaming") == PRIMARY_STREAM and val(bak, "use_streaming") == BACKUP_STREAM
                and all(val(pri, k) == v for k, v in PRIMARY_DIMS.items())
                and all(val(bak, k) == v for k, v in BACKUP_DIMS.items()),
                "普通控件应能分别设置首选/备用流式与连接、首响应、停滞分维时限",
                {"primary": {k: val(pri, k) for k in ["use_streaming", *PRIMARY_DIMS]},
                 "backup": {k: val(bak, k) for k in ["use_streaming", *BACKUP_DIMS]}})
        require("model-settings.edit.dirty_and_no_outbound",
                page.locator("#draft").is_enabled() and "未保存" in page.locator("#account-title").inner_text()
                and service.hits == [] and not statuses("/api/services/probe") and not statuses("/api/assistant/trial"),
                "编辑后草稿按钮应可用且不得产生任何模型/探测请求", {"hits": service.hits})
        overflow("model-settings.edit.no_horizontal_overflow")

        step = "save_draft_account_a"
        before = len(statuses("/api/assistant/draft"))
        page.locator("#draft").click()
        wait_until(lambda: len(statuses("/api/assistant/draft")) > before, "draft save POST", "model-settings.save.post_wait")
        require("model-settings.save.post_200", statuses("/api/assistant/draft")[-1] == 200,
                "保存草稿应由本机服务 POST 返回 200", statuses("/api/assistant/draft")[-2:])
        wait_until(lambda: page.locator(".console-toast").is_visible()
                   and "草稿 v" in page.locator(".console-toast").inner_text() and "已保存" in page.locator(".console-toast").inner_text(),
                   "draft saved toast", "model-settings.save.toast_wait")
        wait_until(lambda: page.locator("#draft").is_disabled() and "草稿尚未应用" in page.locator("#revision").inner_text(),
                   "account A draft revision status", "model-settings.save.revision_wait")
        draft_rows = profiles()
        require("model-settings.save.exactly_one_account_a_draft",
                len(draft_rows) == 1 and draft_rows[0].get("action") == "draft" and int(draft_rows[0].get("revision") or 0) == 1,
                "保存草稿应只在工作库新增一条账号 A 草稿版本", [{"revision": r.get("revision"), "action": r.get("action")} for r in draft_rows])
        saved_body = _json(draft_rows[0].get("body"), {})
        saved_reply = saved_body.get("reply") if isinstance(saved_body, dict) else None
        saved_primary = saved_reply[0] if isinstance(saved_reply, list) and len(saved_reply) >= 2 else {}
        saved_backup = saved_reply[1] if isinstance(saved_reply, list) and len(saved_reply) >= 2 else {}
        require("model-settings.save.draft_json_binds_streaming_and_dimensions",
                saved_primary.get("provider") == primary and saved_primary.get("model") == primary_id
                and saved_primary.get("use_streaming") is True
                and saved_backup.get("provider") == backup and saved_backup.get("model") == backup_id
                and saved_backup.get("use_streaming") is False
                and all(saved_primary.get(k) == float(v) for k, v in PRIMARY_DIMS.items())
                and all(saved_backup.get(k) == float(v) for k, v in BACKUP_DIMS.items()),
                "草稿库记录应绑定首选/备用流式及三个分维时限",
                {"primary": {k: saved_primary.get(k) for k in ["use_streaming", *PRIMARY_DIMS]},
                 "backup": {k: saved_backup.get(k) for k in ["use_streaming", *BACKUP_DIMS]}})
        require("model-settings.save.world_unchanged_no_probe",
                _rows(world, "SELECT id,review_status,action_type FROM proposals ORDER BY id") == baseline_props
                and service.hits == [], "保存草稿不得改变世界库正式数据或请求虚拟服务")
        overflow("model-settings.save.no_horizontal_overflow")

        step = "reload_readback_account_a"
        page.reload(wait_until="domcontentloaded", timeout=acc.timeout_ms)
        wait_until(lambda: page.evaluate(BOOT_JS), "account A draft reloaded", "model-settings.reload.ready_wait")
        require("model-settings.reload.account_a_draft_readback",
                ACCOUNT_A_NAME in page.locator("#account-title").inner_text()
                and "#models/reply" in page.url and val(main, "provider") == primary and val(bak, "provider") == backup
                and val(pri, "use_streaming") == PRIMARY_STREAM and val(bak, "use_streaming") == BACKUP_STREAM
                and all(val(pri, k) == v for k, v in PRIMARY_DIMS.items())
                and all(val(bak, k) == v for k, v in BACKUP_DIMS.items())
                and "草稿尚未应用" in page.locator("#revision").inner_text()
                and "草稿 v1" in page.locator("#account-title").inner_text() and page.locator("#draft").is_disabled(),
                "重载设置页后应按账号 A 草稿回读流式与分维时限，且生效版本未变化",
                {"revision": page.locator("#revision").inner_text()[:160],
                 "primary_stream": val(pri, "use_streaming"), "backup_stream": val(bak, "use_streaming")})
        require("model-settings.reload.still_zero_provider_hits", service.hits == [] and not statuses("/api/services/probe"),
                "回读草稿不得触发探测或模型请求", {"hits": service.hits})
        overflow("model-settings.reload.no_horizontal_overflow")
        step = "capability_declaration_and_cancel"
        cap_before = paths("/api/services/capabilities")
        page.locator(pri + ' [data-m="capability"]').click()
        wait_until(lambda: page.locator("#settings-dialog").is_visible()
                   and paths("/api/services/capabilities") > cap_before
                   and page.locator("#settings-dialog .model-cap-feature-head").count() == 3,
                   "capability declaration modal", "model-settings.capability.modal_wait")
        require("model-settings.capability.read_only_view_200",
                statuses("/api/services/capabilities")[-1] == 200,
                "能力状态视图应通过只读接口返回 200", statuses("/api/services/capabilities")[-2:])
        cap_modal = page.locator("#settings-dialog")
        cap_text = cap_modal.inner_text()
        meta_text = cap_modal.locator(".model-cap-meta").inner_text()
        stream_text = cap_modal.locator('[data-cap-feature-status="streaming"]').inner_text()
        usage_text = cap_modal.locator('[data-cap-feature-status="stream_usage"]').inner_text()
        tools_text = cap_modal.locator('[data-cap-feature-status="tools"]').inner_text()
        require("model-settings.capability.declared_and_untested_are_distinct",
                primary in meta_text and primary_id in meta_text
                and "已声明支持" in stream_text and "未探测" in stream_text
                and "已声明不支持" in tools_text and "未探测" in tools_text
                and "未声明" in usage_text and "未探测" in usage_text
                and "声明来自配置" in cap_text and "只有确认后才会发送" in cap_text
                and cap_modal.locator("[data-cap-probe]").count() == 1
                and cap_modal.locator(".console-dialog-footer [data-close]").count() == 1,
                "能力弹窗应区分声明与未探测，并保留取消/显式确认探测控件",
                {"meta": meta_text[:160], "streaming": stream_text[:120], "tools": tools_text[:120], "usage": usage_text[:120]})
        cap_rows = _rows(worklog_db, "SELECT name FROM sqlite_master WHERE type='table' AND name='studio_llm_capability_observations'")
        require("model-settings.capability.view_sends_no_probe",
                not statuses("/api/services/probe") and not service.hits and cap_rows == [],
                "仅查看能力声明时不得发出 probe/模型请求或创建工作库探测记录",
                {"probe_posts": statuses("/api/services/probe"), "hits": service.hits, "cap_table": cap_rows})
        cap_modal.locator(".console-dialog-footer [data-close]").click()
        wait_until(lambda: not page.locator("#settings-dialog").is_visible(), "capability modal cancelled", "model-settings.capability.cancel_wait")
        page.wait_for_timeout(180)
        require("model-settings.capability.cancel_keeps_zero_probe_egress",
                paths("/api/services/capabilities") == cap_before + 1 and not statuses("/api/services/probe")
                and not service.hits and "草稿尚未应用" in page.locator("#revision").inner_text(),
                "取消后不得自动探测，且账号 A 草稿仍保留",
                {"capabilities": paths("/api/services/capabilities"), "probe": statuses("/api/services/probe"), "hits": service.hits})
        overflow("model-settings.capability.after_cancel_no_horizontal_overflow")
        step = "switch_account_b"
        a_rows = profiles()
        a_owner = str(a_rows[0].get("owner") or "")
        a_body_raw = str(a_rows[0].get("body") or "")
        switch_account(ACCOUNT_B_NAME, "model-settings.accounts.switch_to_b")
        wait_until(lambda: ACCOUNT_B_NAME in page.locator("#account-title").inner_text()
                   and "使用启动配置" in page.locator("#revision").inner_text()
                   and val(main, "provider") == primary and val(pri, "use_streaming") == "",
                   "account B default settings loaded", "model-settings.accounts.b_loaded_wait")
        require("model-settings.accounts.b_sees_no_account_a_draft",
                ACCOUNT_A_NAME not in page.locator("#account-title").inner_text()
                and "草稿尚未应用" not in page.locator("#revision").inner_text()
                and val(pri, "use_streaming") == "" and val(bak, "use_streaming") == ""
                and all(val(pri, k) == "" and val(bak, k) == "" for k in PRIMARY_DIMS)
                and profiles() == a_rows,
                "切到账号 B 后应回到 B 自己的启动默认，不继承账号 A 的草稿或输入",
                {"account": page.locator("#account-title").inner_text()[:100], "revision": page.locator("#revision").inner_text()[:120]})
        overflow("model-settings.accounts.b_default_no_horizontal_overflow")

        step = "edit_save_reload_account_b"
        page.locator(pri + ' [data-slot="use_streaming"]').select_option(label="关闭")
        wait_until(lambda: val(pri, "use_streaming") == "0", "account B streaming 关闭", "model-settings.accounts.b_stream_wait")
        for key, value in B_DIMS.items():
            page.locator(pri + ' [data-slot="' + key + '"]').fill(value)
        require("model-settings.accounts.b_controls_edited",
                val(pri, "use_streaming") == "0" and all(val(pri, k) == v for k, v in B_DIMS.items())
                and page.locator("#draft").is_enabled(), "账号 B 普通控件编辑后应可保存草稿")
        before = len(statuses("/api/assistant/draft"))
        page.locator("#draft").click()
        wait_until(lambda: len(statuses("/api/assistant/draft")) > before, "account B draft POST", "model-settings.accounts.b_save_wait")
        require("model-settings.accounts.b_save_200", statuses("/api/assistant/draft")[-1] == 200, "账号 B 保存草稿应返回 200")
        wait_until(lambda: page.locator(".console-toast").is_visible()
                   and "草稿 v" in page.locator(".console-toast").inner_text(), "account B saved toast", "model-settings.accounts.b_toast_wait")
        wait_until(lambda: "草稿尚未应用" in page.locator("#revision").inner_text(), "account B draft revision", "model-settings.accounts.b_revision_wait")
        rows_b = profiles()
        new_b = [r for r in rows_b if str(r.get("owner") or "") != a_owner]
        b_saved = _json(new_b[0].get("body"), {}) if len(new_b) == 1 else {}
        b_reply = b_saved.get("reply") if isinstance(b_saved, dict) else None
        b_first = b_reply[0] if isinstance(b_reply, list) and b_reply else {}
        require("model-settings.accounts.b_draft_isolated_and_a_unchanged",
                len(rows_b) == 2 and len(new_b) == 1 and new_b[0].get("action") == "draft"
                and int(new_b[0].get("revision") or 0) == 1 and str(new_b[0].get("owner") or "") != a_owner
                and all(str(r.get("body") or "") == a_body_raw for r in rows_b if str(r.get("owner") or "") == a_owner)
                and b_first.get("provider") == primary and b_first.get("use_streaming") is False
                and all(b_first.get(k) == float(v) for k, v in B_DIMS.items()),
                "B 草稿应写入独立 owner，账号 A 草稿原样保留且在 B 下仍只有两行总记录",
                {"rows": len(rows_b), "new_owner_diff": str(new_b[0].get("owner") or "") != a_owner if new_b else False,
                 "b_primary": {k: b_first.get(k) for k in ["use_streaming", *B_DIMS]}})
        require("model-settings.accounts.b_save_zero_outbound_world_unchanged",
                service.hits == [] and not statuses("/api/services/probe")
                and _rows(world, "SELECT id,review_status,action_type FROM proposals ORDER BY id") == baseline_props,
                "账号 B 保存草稿不得触碰世界库或发出模型/探测请求")
        page.reload(wait_until="domcontentloaded", timeout=acc.timeout_ms)
        wait_until(lambda: page.evaluate(BOOT_JS) and ACCOUNT_B_NAME in page.locator("#account-title").inner_text(),
                   "account B draft reloaded", "model-settings.accounts.b_reload_wait")
        require("model-settings.accounts.b_reload_reads_own_draft_only",
                val(main, "provider") == primary and val(pri, "use_streaming") == "0"
                and all(val(pri, k) == v for k, v in B_DIMS.items())
                and val(bak, "use_streaming") == "" and all(val(bak, k) == "" for k in PRIMARY_DIMS)
                and "草稿尚未应用" in page.locator("#revision").inner_text() and "草稿 v1" in page.locator("#account-title").inner_text(),
                "重载账号 B 应只回读 B 的关闭流式与 4.5/11.5/3.25 分维时限",
                {"revision": page.locator("#revision").inner_text()[:150], "primary": {k: val(pri, k) for k in ["use_streaming", *B_DIMS]}})
        overflow("model-settings.accounts.b_reload_no_horizontal_overflow")
        step = "switch_back_account_a"
        switch_account(ACCOUNT_A_NAME, "model-settings.accounts.switch_back_to_a")
        wait_until(lambda: ACCOUNT_A_NAME in page.locator("#account-title").inner_text()
                   and val(main, "provider") == primary and val(pri, "use_streaming") == PRIMARY_STREAM,
                   "account A draft restored", "model-settings.accounts.a_returned_wait")
        require("model-settings.accounts.a_draft_unchanged_after_b",
                val(pri, "use_streaming") == PRIMARY_STREAM and val(bak, "use_streaming") == BACKUP_STREAM
                and all(val(pri, k) == v for k, v in PRIMARY_DIMS.items())
                and all(val(bak, k) == v for k, v in BACKUP_DIMS.items())
                and "草稿尚未应用" in page.locator("#revision").inner_text() and "草稿 v1" in page.locator("#account-title").inner_text()
                and page.locator("#draft").is_disabled() and profiles() == rows_b,
                "切回账号 A 应完整回读 A 自己的草稿，不被账号 B 输入覆盖或串稿",
                {"revision": page.locator("#revision").inner_text()[:150],
                 "primary": {k: val(pri, k) for k in ["use_streaming", *PRIMARY_DIMS]},
                 "backup": {k: val(bak, k) for k in ["use_streaming", *BACKUP_DIMS]}})
        require("model-settings.accounts.b_distinct_values_not_seen_in_a",
                not any(val(pri, k) == B_DIMS[k] for k in B_DIMS),
                "账号 A 页面不得出现账号 B 的 4.5/11.5/3.25 分维时限")
        overflow("model-settings.accounts.a_return_no_horizontal_overflow")

        step = "network_and_cleanup"
        forbidden = ("/api/services/probe", "/api/services/check", "/api/services/test", "/api/services/models",
                     "/api/assistant/trial", "/api/assistant/preview")
        seen_forbidden = [str(r.get("path") or "") for r in logs.requests if str(r.get("path") or "") in forbidden]
        require("model-settings.network.zero_probe_or_model_egress",
                not seen_forbidden and not statuses("/api/services/probe") and not service.hits
                and paths("/api/services/capabilities") == 1 and statuses("/api/services/capabilities") == [200],
                "全流程不得发出 probe/测试/试查/模型请求，虚拟本地服务命中数必须为 0",
                {"forbidden": seen_forbidden, "hits": service.hits, "capabilities_calls": paths("/api/services/capabilities")})
        require("model-settings.network.drafts_saved_twice_and_open_reads_local_only",
                statuses("/api/assistant/draft") == [200, 200] and paths("/api/assistant/draft") == 2
                and paths("/api/assistant/open") >= 5 and paths("/api/assistant/open") == len([r for r in logs.responses if r.get("path") == "/api/assistant/open" and r.get("status") == 200]),
                "应观测两次真实草稿保存和多次设置读取（均 200）",
                {"drafts": statuses("/api/assistant/draft"), "opens": paths("/api/assistant/open")})
        post_seen = [r for r in logs.responses if r.get("method") == "POST"]
        require("model-settings.network.all_posts_200",
                bool(post_seen) and all(int(r.get("status") or 0) == 200 for r in post_seen),
                "所有 POST 应返回 200", [{"path": r.get("path"), "status": r.get("status")} for r in post_seen])
        bad_urls = [str(r.get("url") or "") for r in logs.requests if not _local(str(r.get("url") or ""), port)]
        require("model-settings.network.requests_only_local_loopback_port", not bad_urls,
                "页面全部请求必须指向本视口 127.0.0.1 临时端口", bad_urls[:3])
        require("model-settings.network.external_attempts_zero", not acc.external_attempts,
                "不得存在任何外联或非本端口 WebSocket 尝试", list(acc.external_attempts)[:3])
        require("model-settings.runtime.no_failed_requests_or_page_console_errors",
                not logs.failed_requests and not logs.page_errors and not logs.console_errors,
                "全流程不得有失败请求、页面异常或 console error",
                {"failed": logs.failed_requests[:3], "page": logs.page_errors[:3], "console": logs.console_errors[:3]})
        cap_after = _rows(worklog_db, "SELECT name FROM sqlite_master WHERE type='table' AND name='studio_llm_capability_observations'")
        require("model-settings.network.no_capability_observation_written", not cap_after and service.hits == [],
                "取消后也不得创建工作库探测观测表或向虚拟服务发请求", {"cap_table": cap_after, "hits": service.hits})
        official_after = _rows(world, "SELECT id,review_status,action_type FROM proposals ORDER BY id")
        require("model-settings.world.unchanged_by_draft_scenario", official_after == baseline_props,
                "仅保存账号草稿不得改变世界库提案或正式数据")
        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("model-settings.cleanup.isolated_context_closed", bool(closed), "本视口隔离浏览器上下文必须关闭")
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
        failure_detail = clean_detail(str(exc.message or exc))
    except Exception as exc:
        cid = "model-settings." + step + ".unexpected_error"
        msg = type(exc).__name__ + ": " + str(exc)
        checks.append({"id": cid, "ok": False, "evidence": _short(msg, 650)})
        failures.append({"check": cid, "message": _short(msg, 450),
                         "evidence": _short(traceback.format_exc(limit=4), 550)})
        failure_detail = clean_detail(msg)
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
