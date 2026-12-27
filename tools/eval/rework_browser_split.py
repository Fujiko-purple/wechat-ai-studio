"""R8 --scenario reorg-split: real ordinary split, inbox approval, recall, compensation.

Executed only by tools/eval/rework_browser.py --scenario reorg-split against a
fresh independent temporary synthetic seeded world/index/worklog per viewport.
This module never imports Playwright directly and never approves through SQL:
every approval and compensation request is clicked through the real local admin
HTML UI (/reorganize and /inbox). Ordinary retrieval verification uses read-only
run_recall on the temporary world/index.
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

SCENARIO_NAME = "reorg-split"

BOOT_REORG_JS = (
    "() => { const s=document.getElementById('reorg-scope'); const l=document.getElementById('reorg-list');"
    " const q=document.getElementById('reorg-split-query'); const b=document.getElementById('reorg-split-search');"
    " return !!(s&&!s.disabled&&s.options.length>=4&&String(s.value)!==''&&l&&!l.textContent.includes('正在加载')"
    " &&l.querySelector('article.reorg-card')&&q&&!q.disabled&&b&&!b.disabled); }"
)


class _SplitFailure(AssertionError):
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


def _recall_ids(world_path: str | Path, index_path: str | Path, gid: int, acct: int, group: int,
                query: str) -> list[int]:
    """Read-only ordinary local retrieval; never writes world/index."""
    from wxbot_studio.ontology.scope_policy import resolve_scope_set
    from wxbot_studio.search.engine import RecallRequest, run_recall
    from wxbot_studio.search.plan import SearchPlan
    from wxbot_studio.storage import db as _db
    scope = resolve_scope_set(int(gid), int(acct), int(group))
    with closing(_db.connect(world_path, readonly=True)) as world, closing(_db.connect(index_path, readonly=True)) as index:
        result = run_recall(RecallRequest(SearchPlan(intent="local", standalone_query=query), scope, int(group)),
                            world=world, index=index)
        notes = result.notes or {}
        if notes.get("fatal") or notes.get("channel_error") or notes.get("source_check_error"):
            raise RuntimeError("read-only run_recall failed: " + repr({
                k: notes.get(k) for k in ("fatal", "channel_error", "source_check_error") if notes.get(k)}))
        ids: set[int] = set()
        for candidate in result.candidates or []:
            raw = getattr(candidate, "object_id", None)
            if raw is not None and str(raw).isdigit():
                ids.add(int(raw))
            prov = getattr(candidate, "provenance", None) or {}
            if prov.get("parent_type") == "object" and str(prov.get("parent_id", "")).isdigit():
                ids.add(int(prov["parent_id"]))
        return sorted(ids)


def _save_failure_screenshot(acc: Any, page: Any, viewport_name: str, step: str) -> str | None:
    evidence_dir = getattr(acc, "evidence_dir", None)
    if evidence_dir is None or page is None:
        return None
    try:
        target_dir = Path(evidence_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", "reorg-split-" + step)[:90]
        target = target_dir / (safe + "-" + viewport_name + "-failed.png")
        page.screenshot(path=str(target), full_page=True)
        return str(target) if target.exists() else None
    except Exception:
        return None


def run_viewport_scenario(acc: Any, *, viewport_name: str, viewport: tuple[int, int], fixture: dict[str, Any],
                          force_record_update: Callable[..., dict[str, Any]] | None = None,
                          evidence_dir: Path | None = None) -> dict[str, Any]:
    """Run the complete split -> inbox approval -> recall -> compensation flow for ONE viewport/seed."""
    started = time.monotonic()
    world = fixture["world_db"]
    index_path = fixture["index_db"]
    port = int(acc.server.port)
    timeout_s = max(3.0, float(getattr(acc, "timeout_ms", 20000)) / 1000.0)
    acct_a = int(fixture["accounts"]["a"])
    group_a = int(fixture["groups"]["a"])
    gid = int(fixture["global_scope_id"])
    spec = fixture["split_source"]
    source_id = int(spec["object_id"])
    source_name = str(spec["name"])
    source_summary = str(spec["summary"])
    source_detail = str(spec["detail"])
    part1_name, part2_name = str(spec["part_names"][0]), str(spec["part_names"][1])
    part1_summary, part2_summary = str(spec["part_summaries"][0]), str(spec["part_summaries"][1])
    part1_detail, part2_detail = str(spec["part_details"][0]), str(spec["part_details"][1])
    recall_query = str(spec["recall_query"])
    link1_id, link2_id = int(spec["links"][0]["link_id"]), int(spec["links"][1]["link_id"])
    link1_other, link2_other = int(spec["links"][0]["other_object_id"]), int(spec["links"][1]["other_object_id"])
    vp_w, vp_h = int(viewport[0]), int(viewport[1])

    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    soft_failure_details: list[dict[str, Any]] = []
    current_step = "setup"
    ctx: Any = None
    page: Any = None
    logs: Any = None
    baseline_official: dict[str, Any] = {}
    baseline_proposals: list[dict[str, Any]] = []
    baseline_changesets: list[dict[str, Any]] = []
    baseline_recall: list[int] = []
    applied_official: dict[str, Any] = {}
    applied_recall: list[int] = []
    sources_original: dict[str, str] = {}
    a_draft_titles: list[str] = []
    a_draft_ids: list[int] = []
    pending_baseline = 0

    def record(check_id: str, ok: Any, evidence: Any = "") -> bool:
        good = bool(ok)
        checks.append({"id": check_id, "ok": good, "evidence": _short(evidence, 600)})
        if not good:
            failures.append({"check": check_id, "evidence": _short(evidence, 600)})
        return good

    def require(check_id: str, ok: Any, message: str = "", evidence: Any = "") -> None:
        ev = evidence if evidence not in (None, "") else (message or check_id)
        if not record(check_id, ok, ev):
            raise _SplitFailure(check_id, message or "状态与预期不符", ev, recorded=True)

    def official_snapshot() -> dict[str, list[dict[str, Any]]]:
        return {
            "objects": _sqlite_rows(world, "SELECT * FROM objects ORDER BY id"),
            "entities": _sqlite_rows(world, "SELECT * FROM entities ORDER BY object_id"),
            "links": _sqlite_rows(world, "SELECT * FROM links ORDER BY id"),
            "redirects": _sqlite_rows(world, "SELECT * FROM reorg_redirects ORDER BY source_object_id"),
            "object_sources": _sqlite_rows(world, "SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role"),
        }

    def proposals_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT * FROM proposals ORDER BY id")

    def changesets_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT * FROM reorg_changesets ORDER BY id")

    def entity_state_row(oid: int) -> dict[str, Any] | None:
        rows = _sqlite_rows(
            world, "SELECT o.id,o.object_type,o.scope_id,o.status,o.version,e.canonical_name,e.entity_type,"
                   "e.domain,e.summary,e.detail FROM objects o JOIN entities e ON e.object_id=o.id WHERE o.id=?",
            (int(oid),))
        return rows[0] if len(rows) == 1 else None

    def links_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT id,src_object_id,relation,dst_object_id,note FROM links ORDER BY id")

    def redirects_rows() -> list[dict[str, Any]]:
        return _sqlite_rows(world, "SELECT source_object_id,target_object_id,changeset_id FROM reorg_redirects "
                                   "ORDER BY source_object_id")

    def chunks_for(oid: int) -> list[dict[str, Any]]:
        return _sqlite_rows(index_path, "SELECT source_version,COUNT(*) AS c FROM chunks WHERE parent_type='object' "
                                       "AND parent_id=? GROUP BY source_version ORDER BY source_version", (str(int(oid)),))

    def require_official_baseline(check_id: str, message: str) -> None:
        now = official_snapshot()
        changed_tables = [k for k in baseline_official if now.get(k) != baseline_official.get(k)]
        require(check_id, not changed_tables, message, {
            "changed_tables": changed_tables,
            "source": entity_state_row(source_id),
            "parts": [r for r in _sqlite_rows(
                world, "SELECT o.id,o.status,o.version,e.canonical_name FROM objects o JOIN entities e ON e.object_id=o.id "
                       "WHERE e.canonical_name IN (?,?) ORDER BY o.id", (part1_name, part2_name))],
            "redirects": redirects_rows(),
        })

    def require_no_db_writes(check_id: str, message: str) -> None:
        now_props, now_cs = proposals_rows(), changesets_rows()
        require(check_id, now_props == baseline_proposals and now_cs == baseline_changesets, message,
                {"proposals_changed": len(now_props) - len(baseline_proposals),
                 "changesets_changed": len(now_cs) - len(baseline_changesets)})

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
            raise _SplitFailure(check_id + ".select_option",
                                "按可见名称选择失败：" + type(exc).__name__ + ": " + str(exc)[:200],
                                {"selector": selector, "label": opt["text"]})
        actual = page.locator(selector).input_value()
        require(check_id + ".bound", actual == opt["value"], "按名称选择后绑定值应与该选项一致",
                {"selector": selector, "chosen_text": opt["text"], "value": actual, "expected": opt["value"]})
        return opt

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
        raise _SplitFailure(check_id, "等待超时：" + what, {"what": what, "last": _short(last, 300)})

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
        # Match the last POST request whose path ends with suffix; responses are ordered too.
        bodies = post_bodies(suffix)
        return bodies[-1] if bodies else None

    def read_plan(check_id: str) -> dict[str, Any]:
        text = page.locator("#reorg-plan").input_value()
        try:
            plan = json.loads(text)
        except Exception as exc:
            raise _SplitFailure(check_id, "普通拆分控件生成的计划不是有效 JSON：" + str(exc)[:120], {"text": _short(text, 240)})
        if not isinstance(plan, dict):
            raise _SplitFailure(check_id, "普通拆分控件生成的计划不是对象", {"type": type(plan).__name__})
        return plan

    def expect_split_plan(plan: dict[str, Any], prefix: str) -> None:
        ops = plan.get("operations") if isinstance(plan.get("operations"), list) else []
        op = ops[0] if len(ops) == 1 and isinstance(ops[0], dict) else {}
        parts = op.get("parts") if isinstance(op.get("parts"), list) else []
        expected_title = "普通拆分：" + source_name + " → " + part1_name + "、" + part2_name
        require(prefix + ".plan_title_and_single_split_operation",
                plan.get("schema_version") == 1 and plan.get("action_type") == "apply_reorganization"
                and int(plan.get("account_scope_id") or 0) == acct_a and int(plan.get("group_scope_id") or 0) == group_a
                and plan.get("title") == expected_title and len(ops) == 1 and op.get("type") == "split",
                "普通拆分控件生成的计划应有正确标题/范围及单个 split 操作",
                {"title": plan.get("title"), "expected": expected_title, "ops": len(ops), "type": op.get("type")})
        require(prefix + ".plan_source_archive_redirect_primary_part",
                op.get("source") == {"object_id": source_id, "expected_version": 1}
                and op.get("source_action") == "archive" and op.get("primary_part") == "part-1"
                and op.get("redirect_source") is True,
                "计划应绑定来源当前版本 1，归档来源并重定向到主部分 part-1",
                {"source": op.get("source"), "source_action": op.get("source_action"),
                 "primary_part": op.get("primary_part"), "redirect_source": op.get("redirect_source")})
        require(prefix + ".plan_two_parts_fields_and_allocated_sources",
                len(parts) == 2
                and isinstance(parts[0], dict) and parts[0].get("temp_id") == "part-1"
                and parts[0].get("object_type") == "entity"
                and parts[0].get("fields") == {"canonical_name": part1_name, "entity_type": "procedure", "domain": "研发",
                                               "summary": part1_summary, "detail": part1_detail}
                and parts[0].get("source_refs") == [{"msg_uid": "syn-a-msg-1", "source_role": "evidence",
                                                     "range": [0, len(sources_original["syn-a-msg-1"])], "attach": True}]
                and parts[0].get("aliases") == [] and parts[0].get("links") == []
                and isinstance(parts[1], dict) and parts[1].get("temp_id") == "part-2"
                and parts[1].get("object_type") == "entity"
                and parts[1].get("fields") == {"canonical_name": part2_name, "entity_type": "procedure", "domain": "研发",
                                               "summary": part2_summary, "detail": part2_detail}
                and parts[1].get("source_refs") == [{"msg_uid": "syn-a-msg-2", "source_role": "evidence",
                                                     "range": [0, len(sources_original["syn-a-msg-2"])], "attach": True}]
                and parts[1].get("aliases") == [] and parts[1].get("links") == [],
                "两个部分应分别携带所填字段、原消息整条范围与角色（部分1=syn-a-msg-1，部分2=syn-a-msg-2）",
                {"parts": parts})
        require(prefix + ".plan_visible_links_allocated_to_parts",
                op.get("alias_resolutions") == [] and op.get("child_resolutions") == []
                and op.get("link_resolutions") == [
                    {"link_id": link1_id, "action": "redirect", "to": "$part-2"},
                    {"link_id": link2_id, "action": "redirect", "to": "$part-1"},
                ],
                "可见关系应按所选部分重定向：相关→部分2，提及→部分1",
                {"link_resolutions": op.get("link_resolutions")})

    def capture_detail(step: str, message: str) -> dict[str, Any]:
        detail: dict[str, Any] = {"step": step, "message": _short(message, 600)}
        if page is not None:
            try:
                detail["url"] = page.url
            except Exception:
                pass
            for key, selector, limit, use_value in (
                ("reorg_status", "#reorg-status", 400, False), ("reorg_error", "#reorg-error", 400, False),
                ("split_error", "#reorg-split-error", 500, False), ("preview_summary", "#reorg-preview-summary", 1000, False),
                ("plan_excerpt", "#reorg-plan", 1200, True), ("flash", ".review-feedback", 600, False),
                ("inbox_status", "#inbox-action-status", 500, False), ("review_question", "#review-question", 200, False),
            ):
                try:
                    if use_value:
                        detail[key] = _short(page.locator(selector).input_value(timeout=800), limit)
                    else:
                        detail[key] = _short(page.locator(selector).first.inner_text(timeout=800), limit)
                except Exception:
                    pass
            try:
                detail["body_excerpt"] = _short(page.locator("body").inner_text(timeout=1400), 2200)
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
            detail["dialogs"] = list(logs.dialogs)[-5:]
            detail["last_responses"] = [{"method": r.get("method"), "path": r.get("path"), "status": r.get("status")}
                                        for r in list(logs.responses)[-18:]]
            detail["last_requests"] = [{"method": r.get("method"), "path": r.get("path")}
                                       for r in list(logs.requests)[-18:]]
        return detail

    def soft_require(check_id: str, ok: Any, message: str = "", evidence: Any = "") -> bool:
        """Record a non-fatal failure but keep running to map the full defect scope."""
        ev = evidence if evidence not in (None, "") else (message or check_id)
        good = record(check_id, ok, ev)
        if not good:
            soft_failure_details.append(capture_detail(current_step, message or check_id))
        return good

    failure_detail: dict[str, Any] | None = None
    try:
        current_step = "fixture_baseline"
        msg_rows = {str(r["msg_uid"]): str(r["content"]) for r in _sqlite_rows(
            world, "SELECT msg_uid,content FROM messages WHERE msg_uid IN ('syn-a-msg-1','syn-a-msg-2')")}
        sources_original = msg_rows
        source_before = entity_state_row(source_id)
        if source_before is None or len(msg_rows) != 2:
            raise _SplitFailure("split.fixture.source", "合成拆分源实体或本群原消息缺失",
                                {"source": source_before, "messages": list(msg_rows)})
        part_rows_before = _sqlite_rows(
            world, "SELECT o.id FROM objects o JOIN entities e ON e.object_id=o.id WHERE e.canonical_name IN (?,?) "
                   "AND o.scope_id=?", (part1_name, part2_name, group_a))
        baseline_official = official_snapshot()
        baseline_proposals = proposals_rows()
        baseline_changesets = changesets_rows()
        pending_baseline = sum(1 for r in baseline_proposals if r["review_status"] == "pending")
        a_draft_rows = _sqlite_rows(
            world, "SELECT id,title FROM reorg_changesets WHERE account_scope_id=? AND group_scope_id=? "
                   "AND status='draft' ORDER BY id", (acct_a, group_a))
        a_draft_ids = [int(r["id"]) for r in a_draft_rows]
        a_draft_titles = [str(r["title"]) for r in a_draft_rows]
        group_names = {int(r["scope_id"]): str(r["name"]) for r in _sqlite_rows(world, "SELECT scope_id,name FROM groups")}
        group_a_name = group_names[group_a]
        require("split.fixture.source_has_group_messages_and_visible_links",
                source_before.get("status") == "active" and int(source_before.get("version") or 0) == 1
                and source_before.get("canonical_name") == source_name and len(part_rows_before) == 0
                and len(sources_original["syn-a-msg-1"]) == 22 and len(sources_original["syn-a-msg-2"]) == 27
                and _sqlite_rows(world, "SELECT id,src_object_id,relation,dst_object_id FROM links "
                                        "WHERE src_object_id=? ORDER BY id", (source_id,)) == [
                    {"id": link1_id, "src_object_id": source_id, "relation": "related_to", "dst_object_id": link1_other},
                    {"id": link2_id, "src_object_id": source_id, "relation": "mentions", "dst_object_id": link2_other}],
                "拆分源应为 active v1 合成实体，带两条本群原消息来源与两条可见关系，尚无拆分部分",
                {"source": source_before, "sources": {k: len(v) for k, v in sources_original.items()},
                 "links": links_rows()})
        require("split.fixture.baseline_drafts_and_pending",
                len(a_draft_ids) == 5 and pending_baseline == 1 and len(baseline_changesets) == 6,
                "初始 A 群应有 5 个合成草稿、共 6 个变更集与 1 条夹具待审模板",
                {"drafts": a_draft_ids, "pending": pending_baseline, "changesets": len(baseline_changesets)})
        baseline_recall = _recall_ids(world, index_path, gid, acct_a, group_a, recall_query)
        require("split.baseline.recall_includes_original_source",
                source_id in baseline_recall,
                "拆分前只读普通检索应命中原合成源对象",
                {"query": recall_query, "baseline_ids": baseline_recall, "source_id": source_id})

        current_step = "boot_reorganize_page"
        ctx, ws_guarded = acc.new_isolated_context((vp_w, vp_h))
        require("split.context.isolated_created", ctx is not None, "未能创建独立浏览器上下文")
        require("split.context.websocket_guard_installed", bool(ws_guarded),
                "route_web_socket 守卫不可用，无法证明非本端口 WebSocket 被阻止", {"web_socket_route": bool(ws_guarded)})
        page, logs = acc._new_page((vp_w, vp_h), context=ctx)
        response = page.goto(acc.server.base_url + "/reorganize", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        require("split.boot.http_200", response is not None and int(response.status) == 200,
                "重组工作区页面应返回 HTTP 200", {"status": getattr(response, "status", None), "url": page.url})
        wait_until(lambda: page.evaluate(BOOT_REORG_JS), "reorganize page boot", "split.boot.dom_ready")
        require("split.boot.default_scope_group_a",
                group_a_name in selected_text("#reorg-scope") and len(options_of("#reorg-scope")) >= 4,
                "默认范围应为 A 群且可选择其他授权范围", {"selected": selected_text("#reorg-scope")})
        initial_list = page.locator("#reorg-list").inner_text()
        require("split.boot.group_a_drafts_listed_only",
                page.locator("#reorg-list article.reorg-card").count() == len(a_draft_titles)
                and all(t in initial_list for t in a_draft_titles),
                "A 群初始列表应只显示自身合成草稿", {"cards": page.locator("#reorg-list article.reorg-card").count(), "text": initial_list[:280]})
        require("split.boot.initial_editor_empty_preview_hidden",
                page.locator("#reorg-plan").input_value() == "" and not page.locator("#reorg-split-editor").is_visible()
                and page.locator("#reorg-draft-id").input_value() == "" and page.locator("#reorg-submit").is_disabled()
                and not page.locator("#reorg-preview-summary").is_visible(),
                "初始不应有旧计划、拆分编辑区、草稿或预览回执")

        # ── 1. Select the split source by visible name; verify detail version/messages/links ──
        current_step = "select_split_source_by_name"
        before_objects = len(statuses("/api/reorg/objects"))
        page.locator("#reorg-split-query").fill(source_name)
        page.locator("#reorg-split-search").click()
        wait_until(lambda: len(statuses("/api/reorg/objects")) > before_objects, "split source search POST", "split.source.search_post_wait")
        require("split.source.search_post_200", statuses("/api/reorg/objects")[-1] == 200,
                "按名称查找可拆来源应通过本机服务 POST 返回 200", statuses("/api/reorg/objects")[-3:])
        wait_until(lambda: page.locator("#reorg-split-list article.reorg-object-card").count() == 1
                   and page.locator(f'article.reorg-object-card[data-split-candidate="{source_id}"]').count() == 1
                   and "共 1 个可拆来源候选" in page.locator("#reorg-split-list-status").inner_text()
                   and "正在查找" not in page.locator("#reorg-split-list-status").inner_text(),
                   "filtered split candidate shows only the named source", "split.source.filtered_list_wait")
        card = page.locator(f'article.reorg-object-card[data-split-candidate="{source_id}"]')
        card_text = card.inner_text()
        require("split.source.candidate_named_with_messages_and_relations",
                source_name in card_text and "可拆分" in card_text and "原文/来源 2" in card_text and "关系 2" in card_text,
                "按名称筛选的可拆来源应显示本群原文 2 条与可见关系 2 条", card_text[:300])
        search_body = last_body("/api/reorg/objects")
        require("split.source.search_post_uses_name_not_id",
                isinstance(search_body, dict) and search_body.get("query") == source_name
                and int(search_body.get("account") or 0) == acct_a and int(search_body.get("room") or 0) == group_a
                and "object_id" not in search_body and "object_ids" not in search_body,
                "按名称查找来源只提交名称与范围，不代填对象 ID",
                {"query": search_body.get("query") if isinstance(search_body, dict) else None,
                 "keys": sorted(search_body.keys()) if isinstance(search_body, dict) else None})
        detail_before = len(statuses("/api/reorg/object_detail"))
        pick_btn = card.locator(f'button[data-split-pick="{source_id}"]')
        require("split.source.pick_button_enabled_by_name", pick_btn.is_visible() and pick_btn.is_enabled(),
                "按名称筛选出的可拆来源应提供可用“设为拆分来源”按钮", pick_btn.inner_text()[:80])
        pick_btn.click()
        wait_until(lambda: len(statuses("/api/reorg/object_detail")) > detail_before, "split source detail POST", "split.source.detail_post_wait")
        require("split.source.detail_post_200", statuses("/api/reorg/object_detail")[-1] == 200,
                "核实拆分来源详情应通过本机服务 POST 返回 200", statuses("/api/reorg/object_detail")[-3:])
        detail_body = last_body("/api/reorg/object_detail")
        require("split.source.detail_post_is_selected_source",
                isinstance(detail_body, dict) and int(detail_body.get("object_id") or 0) == source_id
                and int(detail_body.get("account") or 0) == acct_a and int(detail_body.get("room") or 0) == group_a,
                "拆分来源详情核实 POST 针对界面按名称选中的来源与当前范围", detail_body if isinstance(detail_body, dict) else _short(detail_body, 200))

        current_step = "split_editor_initial_state"
        wait_until(lambda: page.locator("#reorg-split-editor").is_visible()
                   and page.locator("#reorg-split-source [data-split-source-selected]").count() == 1
                   and page.locator("#reorg-split-parts section.reorg-split-part").count() == 2
                   and page.locator("#reorg-split-part-1-canonical_name").count() == 1
                   and page.locator("#reorg-split-part-2-canonical_name").count() == 1
                   and page.locator("#reorg-split-links [data-split-link-row]").count() == 2
                   and page.locator("#reorg-split-part-1-canonical_name").input_value() == source_name
                   and page.locator("#reorg-split-part-2-canonical_name").input_value() == source_name,
                   "split editor opened with two parts for the named source", "split.editor.initial_wait")
        source_box = page.locator("#reorg-split-source").inner_text()
        require("split.editor.source_bound_by_name_and_version",
                source_name in source_box and "v1" in source_box,
                "拆分来源区应显示按名称选中的实体、当前版本 v1", source_box[:220])
        require("split.editor.two_parts_prefilled_from_source",
                page.locator("#reorg-split-part-1-canonical_name").input_value() == source_name
                and page.locator("#reorg-split-part-1-summary").input_value() == source_summary
                and page.locator("#reorg-split-part-1-detail").input_value() == source_detail
                and page.locator("#reorg-split-part-1-entity_type").input_value() == "procedure"
                and page.locator("#reorg-split-part-1-domain").input_value() == "研发"
                and page.locator("#reorg-split-part-2-canonical_name").input_value() == source_name
                and page.locator("#reorg-split-part-2-summary").input_value() == source_summary
                and page.locator("#reorg-split-part-2-detail").input_value() == source_detail,
                "选择普通拆分来源后应默认生成两个部分并预填来源字段", {
                    "part1": page.locator("#reorg-split-part-1-canonical_name").input_value(),
                    "part2": page.locator("#reorg-split-part-2-canonical_name").input_value()})
        for pi in (0, 1):
            part = page.locator(f'#reorg-split-parts section.reorg-split-part[data-split-part-index="{pi}"]')
            box_text = part.inner_text()
            require(f"split.editor.part_{pi + 1}_shows_both_group_messages",
                    part.locator("input[data-split-msg-check]").count() == 2
                    and sources_original["syn-a-msg-1"] in box_text and sources_original["syn-a-msg-2"] in box_text
                    and part.locator('[data-split-char-count="0"]').inner_text().strip() == str(len(sources_original["syn-a-msg-1"]))
                    and part.locator('[data-split-char-count="1"]').inner_text().strip() == str(len(sources_original["syn-a-msg-2"])),
                    "每个拆分部分应展示两条本群原消息全文及按字符计的长度",
                    {"part": pi + 1, "chars": [
                        part.locator('[data-split-char-count="0"]').inner_text().strip(),
                        part.locator('[data-split-char-count="1"]').inner_text().strip()]})
        links_text = page.locator("#reorg-split-links").inner_text()
        require("split.editor.visible_relations_listed_by_titles",
                len(rows := page.locator("#reorg-split-links [data-split-link-row]").all_inner_texts()) == 2
                and "相关" in links_text and "灰度发布观测记录" in links_text
                and "提及" in links_text and "版本排期变更说明" in links_text,
                "拆分编辑器应列出源实体两条可见关系及对端标题", {"rows": rows})
        require("split.editor.no_aliases_to_allocate",
                "来源没有可见别名需要分配" in page.locator("#reorg-split-aliases").inner_text(),
                "合成源没有别名，别名分配区应明确提示无需分配")

        # ── 2. Edit the two parts and allocate the original messages and visible links ──
        current_step = "edit_two_parts"
        page.locator("#reorg-split-part-1-canonical_name").fill(part1_name)
        page.locator("#reorg-split-part-1-summary").fill(part1_summary)
        page.locator("#reorg-split-part-1-detail").fill(part1_detail)
        page.locator("#reorg-split-part-2-canonical_name").fill(part2_name)
        page.locator("#reorg-split-part-2-summary").fill(part2_summary)
        page.locator("#reorg-split-part-2-detail").fill(part2_detail)
        require("split.parts.fields_typed_in_visible_controls",
                page.locator("#reorg-split-part-1-canonical_name").input_value() == part1_name
                and page.locator("#reorg-split-part-1-summary").input_value() == part1_summary
                and page.locator("#reorg-split-part-2-canonical_name").input_value() == part2_name
                and page.locator("#reorg-split-part-2-summary").input_value() == part2_summary
                and page.locator("#reorg-split-part-1-detail").input_value() == part1_detail
                and page.locator("#reorg-split-part-2-detail").input_value() == part2_detail,
                "两个部分的名称、摘要、详情应真实写入可见普通控件", {
                    "p1": page.locator("#reorg-split-part-1-canonical_name").input_value(),
                    "p2": page.locator("#reorg-split-part-2-canonical_name").input_value()})

        current_step = "allocate_sources"
        for part_index, msg_index, check_stem in ((0, 0, "split.sources.part_1_select_msg_1"),
                                                   (1, 1, "split.sources.part_2_select_msg_2")):
            cb_sel = (f'#reorg-split-parts section.reorg-split-part[data-split-part-index="{part_index}"] '
                      f'input[data-split-msg-check][data-msg-index="{msg_index}"]')
            page.locator(cb_sel).click()
            wait_until(lambda sel=cb_sel: page.locator(sel).is_checked(), "message checkbox checked", check_stem + ".checked_wait")
            require(check_stem + ".checked", page.locator(cb_sel).is_checked(),
                    "应勾选该部分分配的本群原消息", {"part_index": part_index, "msg_index": msg_index})
        for pi in (0, 1):
            states = [page.locator(f'#reorg-split-parts section.reorg-split-part[data-split-part-index="{pi}"] '
                                   f'input[data-split-msg-check][data-msg-index="{mi}"]').is_checked() for mi in (0, 1)]
            expected = [True, False] if pi == 0 else [False, True]
            require(f"split.sources.part_{pi + 1}_only_allocated_its_message", states == expected,
                    "每个部分只应勾选分配给它的那一条本群原消息", {"part_index": pi, "checked": states, "expected": expected})
        wait_until(lambda: page.locator("#reorg-plan").input_value().strip() != ""
                   and not page.locator("#reorg-split-error").is_visible()
                   and "请重新预览" in page.locator("#reorg-status").inner_text(),
                   "both parts allocated => ordinary split plan generated", "split.sources.plan_generated_wait")
        require("split.sources.two_parts_allocated_status_prompts_preview",
                "请重新预览" in page.locator("#reorg-status").inner_text()
                and not page.locator("#reorg-split-error").is_visible(),
                "两个部分均分配到原消息后，普通拆分计划应生成并提示重新预览",
                page.locator("#reorg-status").inner_text()[:220])

        current_step = "choose_primary_part_and_links"
        primary = select_by_name("#reorg-split-primary-part", "部分 1「" + part1_name + "」",
                                 "split.links.primary_part_by_name")
        require("split.links.primary_part_is_part1", primary["value"] == "part-1"
                and page.locator("#reorg-split-primary-part").input_value() == "part-1",
                "原对象重定向主部分应按可见部分名称选为部分 1", primary)
        link1 = select_by_name("#reorg-split-link-choice-" + str(link1_id),
                               "重定向到 部分 2「" + part2_name + "」",
                               "split.links.related_to_redirect_to_part2")
        require("split.links.related_to_bound_to_part2", link1["value"] == "redirect:part-2",
                "可见关系“相关”应按可见部分名称重定向到部分 2", link1)
        link2 = select_by_name("#reorg-split-link-choice-" + str(link2_id),
                               "重定向到 部分 1「" + part1_name + "」",
                               "split.links.mentions_redirect_to_part1")
        require("split.links.mentions_bound_to_part1", link2["value"] == "redirect:part-1",
                "可见关系“提及”应按可见部分名称重定向到部分 1", link2)
        source_action_value = page.locator("#reorg-split-source-action").input_value()
        require("split.links.source_action_is_archive_default", source_action_value == "archive",
                "普通拆分默认保留来源归档并重定向到主部分", {"source_action": source_action_value})
        plan_expected = read_plan("split.plan.readable_from_controls")
        expect_split_plan(plan_expected, "split.plan.from_controls")
        require("split.parts.visible_values_retained_after_rerender",
                page.locator("#reorg-split-part-1-canonical_name").input_value() == part1_name
                and page.locator("#reorg-split-part-2-canonical_name").input_value() == part2_name
                and page.locator("#reorg-split-part-2-detail").input_value() == part2_detail,
                "分配来源后重新渲染，两部分输入仍应保持所填内容")
        require_official_baseline("split.before_preview.no_official_write", "拆分选择与字段/来源分配尚未预览或应用，正式对象必须保持基线")
        require_no_db_writes("split.before_preview.no_proposal_or_changeset", "拆分选择阶段不得写提案或变更集")

        # ── 3. Ordinary preview ───────────────────────────────────────────────
        current_step = "ordinary_preview"
        preview_before = len(statuses("/api/reorg/preview"))
        page.locator("#reorg-preview").click()
        wait_until(lambda: len(statuses("/api/reorg/preview")) > preview_before, "split preview POST", "split.preview.post_wait")
        require("split.preview.post_200", statuses("/api/reorg/preview")[-1] == 200,
                "普通拆分预览应通过本机服务 POST 返回 200", statuses("/api/reorg/preview")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "preview",
                   "split preview summary visible", "split.preview.receipt_wait")
        pv_summary = page.locator("#reorg-preview-summary").inner_text()
        require("split.preview.plain_chinese_summary_counts_ready",
                page.locator("#reorg-preview-summary").get_attribute("data-receipt-state") == "ready"
                and "预览通过" in pv_summary and "未发现阻塞项" in pv_summary
                and "创建对象 2 个" in pv_summary and "归档对象 1 个" in pv_summary and "改动对象 2 个" in pv_summary
                and "关系变动 2 条" in pv_summary and "设置重定向 1 项" in pv_summary
                and "记录原文范围 2 条" in pv_summary,
                "普通预览应以中文摘要显示就绪与拆分影响（创建2/归档1/改动2/关系2/重定向1/原文范围2）", pv_summary[:600])
        raw_text = page.locator("#reorg-preview-out").text_content() or ""
        raw_preview = _json_loads(raw_text, None)
        raw_summary = raw_preview.get("summary") if isinstance(raw_preview, dict) and isinstance(raw_preview.get("summary"), dict) else {}
        require("split.preview.raw_json_in_collapsed_advanced_details",
                page.locator("#reorg-raw-details").get_attribute("hidden") is None
                and page.locator("#reorg-raw-details").get_attribute("open") is None
                and isinstance(raw_preview, dict) and raw_preview.get("ready") is True
                and raw_preview.get("conflicts") == [] and raw_preview.get("blocking") == []
                and raw_summary.get("objects_created") == 2 and raw_summary.get("objects_archived") == 1
                and raw_summary.get("objects_updated") == 2 and raw_summary.get("links") == 2
                and raw_summary.get("provenance_ranges") == 2 and raw_summary.get("redirects") == 1,
                "折叠高级区应保留完整原始预览 JSON，ready=true 且汇总影响与控件计划一致",
                {"raw_keys": sorted(raw_preview.keys()) if isinstance(raw_preview, dict) else None,
                 "summary": raw_summary})
        preview_body = last_body("/api/reorg/preview")
        require("split.preview.post_uses_control_generated_plan",
                isinstance(preview_body, dict) and preview_body.get("plan") == plan_expected
                and int(preview_body.get("account") or 0) == acct_a and int(preview_body.get("room") or 0) == group_a
                and "target_object_ids" not in preview_body and "targets" not in preview_body,
                "普通预览 POST 仅携带当前范围与控件生成的计划（不代填目标编号/JSON）",
                {"keys": sorted(preview_body.keys()) if isinstance(preview_body, dict) else None})
        pv_status = page.locator("#reorg-status").inner_text()
        require("split.preview.ready_requires_save_before_submit",
                "预览通过" in pv_status and "尚未保存" in pv_status
                and page.locator("#reorg-submit").is_disabled() and page.locator("#reorg-draft-id").input_value() == "",
                "预览通过但未保存草稿前不得送审", {"status": pv_status[:260]})
        require_official_baseline("split.preview.official_objects_unchanged", "普通预览不得修改任何正式对象/关系/重定向")
        require_no_db_writes("split.preview.no_proposal_or_changeset_written", "普通预览不得写提案或变更集")

        # ── 4. Save draft and submit to pending inbox ─────────────────────────
        current_step = "save_draft"
        save_before = len(statuses("/api/reorg/save"))
        baseline_changeset_ids = {int(r["id"]) for r in baseline_changesets}
        page.locator("#reorg-save").click()
        wait_until(lambda: len(statuses("/api/reorg/save")) > save_before, "split save POST", "split.save.post_wait")
        require("split.save.post_200", statuses("/api/reorg/save")[-1] == 200,
                "保存草稿应通过本机服务 POST 返回 200", statuses("/api/reorg/save")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "save"
                   and page.locator("#reorg-draft-id").input_value().strip() != "",
                   "split save receipt visible and draft bound", "split.save.receipt_wait")
        draft_id_text = page.locator("#reorg-draft-id").input_value().strip()
        draft_rev_text = page.locator("#reorg-revision").input_value().strip()
        draft_id = int(draft_id_text) if draft_id_text.isdigit() else -1
        save_summary = page.locator("#reorg-preview-summary")
        require("split.save.plain_chinese_saved_summary_ready",
                draft_id > max(baseline_changeset_ids) and draft_rev_text == "1"
                and save_summary.get_attribute("data-receipt-state") == "ready"
                and "草稿已保存" in save_summary.inner_text() and "预览通过" in save_summary.inner_text()
                and "核对后可送交人工审核" in save_summary.inner_text(),
                "保存回应以中文摘要显示草稿号/修订 1/预览通过", {"draft_id": draft_id, "revision": draft_rev_text,
                                                           "summary": save_summary.inner_text()[:420]})
        save_status = page.locator("#reorg-status").inner_text()
        require("split.save.status_and_controls_updated",
                ("已保存草稿 #" + str(draft_id)) in save_status and "预览通过" in save_status
                and page.locator("#reorg-abandon").is_visible() and page.locator("#reorg-submit").is_enabled(),
                "保存草稿后状态更新，放弃可见且送审可用", {"status": save_status[:260]})
        save_body = last_body("/api/reorg/save")
        require("split.save.post_carries_control_plan_only",
                isinstance(save_body, dict) and save_body.get("plan") == plan_expected
                and int(save_body.get("account") or 0) == acct_a and int(save_body.get("room") or 0) == group_a
                and "draft_id" not in save_body and "expected_revision" not in save_body
                and "questions" not in save_body and "target_object_ids" not in save_body,
                "首次保存 POST 只携带当前范围与控件生成的计划，不携带手填草稿号/对象编号/JSON",
                {"keys": sorted(save_body.keys()) if isinstance(save_body, dict) else None})
        require_official_baseline("split.save.official_objects_unchanged", "保存草稿不得修改正式对象、关系或重定向")
        require("split.save.no_proposal_written", proposals_rows() == baseline_proposals,
                "保存草稿不得创建任何提案", {"proposals_changed": len(proposals_rows()) - len(baseline_proposals)})
        cs_after_save = changesets_rows()
        new_cs = [r for r in cs_after_save if int(r["id"]) not in baseline_changeset_ids]
        require("split.save.creates_single_draft_changeset",
                len(cs_after_save) == len(baseline_changesets) + 1 and len(new_cs) == 1
                and int(new_cs[0]["id"]) == draft_id and new_cs[0]["status"] == "draft"
                and int(new_cs[0]["revision"]) == 1 and new_cs[0]["proposal_id"] is None
                and int(new_cs[0]["account_scope_id"]) == acct_a and int(new_cs[0]["group_scope_id"]) == group_a
                and new_cs[0]["action_type"] == "apply_reorganization",
                "保存后应仅新增一条 A 群 apply_reorganization draft 变更集", {"new_ids": [int(r["id"]) for r in new_cs]})
        saved_row = new_cs[0]
        saved_plan = _json_loads(saved_row.get("plan_json"), {})
        saved_preview = _json_loads(saved_row.get("preview_json"), {})
        s_ops = saved_plan.get("operations") if isinstance(saved_plan, dict) and isinstance(saved_plan.get("operations"), list) else []
        s_op = s_ops[0] if len(s_ops) == 1 and isinstance(s_ops[0], dict) else {}
        s_parts = s_op.get("parts") if isinstance(s_op.get("parts"), list) else []
        s_prev_summary = saved_preview.get("summary") if isinstance(saved_preview.get("summary"), dict) else {}
        require("split.save.db_draft_plan_normalized_semantics",
                saved_row.get("title") == plan_expected.get("title")
                and s_op.get("type") == "split" and s_op.get("source") == {"object_id": source_id, "expected_version": 1}
                and s_op.get("source_action") == "archive" and s_op.get("primary_part") == "part-1"
                and s_op.get("redirect_source") is True
                and s_op.get("link_resolutions") == [
                    {"action": "redirect", "link_id": link1_id, "to": {"ref": "part-2"}},
                    {"action": "redirect", "link_id": link2_id, "to": {"ref": "part-1"}},
                ]
                and len(s_parts) == 2
                and s_parts[0].get("temp_id") == "part-1" and s_parts[0].get("fields", {}).get("canonical_name") == part1_name
                and s_parts[0].get("fields", {}).get("summary") == part1_summary and s_parts[0].get("fields", {}).get("detail") == part1_detail
                and s_parts[0].get("source_refs") == [{"msg_uid": "syn-a-msg-1", "source_role": "evidence", "range": [0, 22],
                                                        "attach": True, "excerpt": sources_original["syn-a-msg-1"]}]
                and s_parts[1].get("temp_id") == "part-2" and s_parts[1].get("fields", {}).get("canonical_name") == part2_name
                and s_parts[1].get("fields", {}).get("summary") == part2_summary and s_parts[1].get("fields", {}).get("detail") == part2_detail
                and s_parts[1].get("source_refs") == [{"msg_uid": "syn-a-msg-2", "source_role": "evidence", "range": [0, 27],
                                                        "attach": True, "excerpt": sources_original["syn-a-msg-2"]}]
                and saved_preview.get("ready") is True
                and s_prev_summary.get("objects_created") == 2 and s_prev_summary.get("objects_archived") == 1
                and s_prev_summary.get("objects_updated") == 2 and s_prev_summary.get("links") == 2
                and s_prev_summary.get("provenance_ranges") == 2 and s_prev_summary.get("redirects") == 1,
                "草稿库应保存服务端规范化拆分计划（临时键引用/来源摘录）与 ready 预览影响",
                {"title": saved_row.get("title"), "op_source": s_op.get("source"), "links": s_op.get("link_resolutions"),
                 "summary": s_prev_summary})
        wait_until(lambda: page.locator("#reorg-list article.reorg-card").count() >= 1
                   and ("#" + str(draft_id)) in page.locator("#reorg-list").inner_text()
                   and page.locator("#reorg-list").inner_text().find(str(plan_expected.get("title"))) >= 0
                   and "草稿（尚未提交）" in page.locator("#reorg-list").inner_text(),
                   "saved split draft card appears in list", "split.save.list_refresh_wait")
        require("split.save.list_shows_draft_card",
                "草稿（尚未提交）" in page.locator("#reorg-list").inner_text(),
                "保存后列表应刷新显示新草稿卡片", page.locator("#reorg-list").inner_text()[:360])

        current_step = "submit_draft"
        submit_before = len(statuses("/api/reorg/submit_draft"))
        page.locator("#reorg-submit").click()
        wait_until(lambda: len(statuses("/api/reorg/submit_draft")) > submit_before, "split submit_draft POST", "split.submit.post_wait")
        require("split.submit.post_200", statuses("/api/reorg/submit_draft")[-1] == 200,
                "送交审核应通过本机服务 POST 返回 200", statuses("/api/reorg/submit_draft")[-3:])
        wait_until(lambda: page.locator("#reorg-preview-summary").is_visible()
                   and page.locator("#reorg-preview-summary").get_attribute("data-receipt-kind") == "submit"
                   and page.locator("#reorg-preview-summary [data-review-link]").count() == 1,
                   "split submit receipt visible with review link", "split.submit.receipt_wait")
        submit_summary = page.locator("#reorg-preview-summary")
        apply_pid = int(submit_summary.locator("[data-review-link]").get_attribute("data-review-link") or 0)
        require("split.submit.plain_chinese_pending_summary_and_review_link",
                apply_pid > 0 and submit_summary.locator("[data-review-link]").get_attribute("href") == "/inbox/" + str(apply_pid)
                and "已送审，等待人工审核" in submit_summary.inner_text()
                and "已创建待审核提案，正式对象尚未修改" in submit_summary.inner_text()
                and "待人工审核" in submit_summary.inner_text(),
                "送审回执应以中文摘要显示待人工审核与审核入口，声明正式对象尚未修改",
                {"proposal_id": apply_pid, "summary": submit_summary.inner_text()[:500]})
        submit_status = page.locator("#reorg-status").inner_text()
        require("split.submit.status_names_pending_proposal_and_unchanged_official",
                ("提案 #" + str(apply_pid)) in submit_status and "已送审，等待人工审核" in submit_status
                and "正式对象尚未修改" in submit_status,
                "送审后状态应说明待人工审核提案编号与正式对象未变", submit_status[:260])
        require("split.submit.draft_consumed_controls_updated",
                page.locator("#reorg-draft-id").input_value() == "" and page.locator("#reorg-revision").input_value() == ""
                and page.locator("#reorg-submit").is_disabled() and not page.locator("#reorg-abandon").is_visible(),
                "送审后草稿绑定应清除、送审禁用、放弃隐藏")
        submit_body = last_body("/api/reorg/submit_draft")
        require("split.submit.post_binds_saved_draft_revision_only",
                isinstance(submit_body, dict) and int(submit_body.get("draft_id") or 0) == draft_id
                and int(submit_body.get("expected_revision") or 0) == 1
                and int(submit_body.get("account") or 0) == acct_a and int(submit_body.get("room") or 0) == group_a
                and "plan" not in submit_body and "questions" not in submit_body and "target_object_ids" not in submit_body,
                "送审 POST 只绑定已保存草稿号/修订，不重传或代填计划 JSON/目标编号",
                {"keys": sorted(submit_body.keys()) if isinstance(submit_body, dict) else None})
        require_official_baseline("split.submit.official_objects_unchanged_before_approval",
                                   "送审只创建待审提案：正式对象、关系与重定向必须仍与基线一致")
        props_after_submit = proposals_rows()
        new_props = [r for r in props_after_submit if int(r["id"]) not in {int(x["id"]) for x in baseline_proposals}]
        require("split.submit.creates_single_pending_proposal", len(new_props) == 1,
                "送审应恰好新增一条待审提案", {"new_ids": [int(r["id"]) for r in new_props]})
        prop = new_props[0]
        prop_payload = _json_loads(prop.get("payload_json"), {})
        prop_plan = prop_payload.get("plan") if isinstance(prop_payload, dict) else None
        prop_ops = prop_plan.get("operations") if isinstance(prop_plan, dict) and isinstance(prop_plan.get("operations"), list) else []
        prop_op = prop_ops[0] if len(prop_ops) == 1 and isinstance(prop_ops[0], dict) else {}
        require("split.submit.pending_proposal_row_and_payload",
                int(prop["id"]) == apply_pid and prop.get("review_status") == "pending"
                and prop.get("action_type") == "apply_reorganization"
                and int(prop.get("target_object_id") or 0) == source_id and int(prop.get("base_version") or 0) == 1
                and isinstance(prop_payload, dict) and prop_payload.get("action") == "apply_reorganization"
                and int(prop_payload.get("account_scope_id") or 0) == acct_a
                and int(prop_payload.get("group_scope_id") or 0) == group_a
                and isinstance(prop_plan, dict) and prop_plan.get("title") == plan_expected.get("title")
                and prop_op.get("type") == "split" and prop_op.get("source") == {"object_id": source_id, "expected_version": 1},
                "送审应创建真正的 pending apply_reorganization 提案并绑定来源版本与拆分计划",
                {"proposal_id": prop.get("id"), "status": prop.get("review_status"), "action": prop.get("action_type"),
                 "target": [prop.get("target_object_id"), prop.get("base_version")]})
        cs_after_submit = changesets_rows()
        pending_cs = [r for r in cs_after_submit if r["status"] == "pending" and int(r.get("proposal_id") or 0) == apply_pid
                      and r["action_type"] == "apply_reorganization"]
        draft_after = next((r for r in cs_after_submit if int(r["id"]) == draft_id), None)
        require("split.submit.pending_changeset_and_consumed_draft",
                len(pending_cs) == 1 and int(pending_cs[0]["account_scope_id"]) == acct_a
                and int(pending_cs[0]["group_scope_id"]) == group_a and int(pending_cs[0]["revision"]) == 1
                and pending_cs[0]["title"] == plan_expected.get("title")
                and isinstance(draft_after, dict) and draft_after["status"] == "abandoned"
                and int((_json_loads(draft_after.get("result_json"), {}) or {}).get("submitted_proposal_id") or 0) == apply_pid
                and int((_json_loads(draft_after.get("result_json"), {}) or {}).get("submitted_changeset_id") or 0) == int(pending_cs[0]["id"]),
                "送审应新增 action apply_reorganization pending 变更集并原子消费原草稿",
                {"pending_cs": [int(r["id"]) for r in pending_cs], "draft_status": draft_after.get("status") if isinstance(draft_after, dict) else None})
        apply_csid = int(pending_cs[0]["id"])
        wait_until(lambda: page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]').count() == 1
                   and page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]').get_attribute("data-world-status") == "pending"
                   and "待人工审核（尚未应用）" in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]').inner_text()
                   and ("提案 #" + str(apply_pid)) in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]').inner_text(),
                   "pending split card shown in list", "split.submit.list_pending_card_wait")
        require("split.submit.list_shows_pending_split_card",
                "待人工审核（尚未应用）" in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]').inner_text(),
                "本范围列表应刷新显示新待审拆分变更集")

        # ── 5. Real inbox UI approval (no SQL/direct approval) ────────────────
        current_step = "inbox_approve_split"
        page.locator("#reorg-preview-summary [data-review-link]").click()
        wait_until(lambda: f"/inbox/{apply_pid}" in page.url and page.locator("#inbox-approve").is_visible(),
                   "navigate to temporary inbox detail for split proposal", "split.inbox.detail_loaded_wait")
        wait_until(lambda: page.locator("#inbox-approve").is_enabled(), "inbox approve button enabled", "split.inbox.approve_enabled_wait")
        approve_label = page.locator("#inbox-approve").inner_text().strip()
        require("split.inbox.detail_shows_real_pending_proposal",
                approve_label == "批准应用重组" and (f"提案 #{apply_pid}" in page.locator("body").inner_text())
                and not page.locator("#review-confirm").evaluate("el => el.open"),
                "临时收件箱详情页应显示待审拆分提案与人工批准按钮（尚未弹出确认）",
                {"approve_label": approve_label, "url": page.url})
        dialogs_before = len(logs.dialogs)
        page.locator("#inbox-approve").click()
        wait_until(lambda: page.locator("#review-confirm").evaluate("el => el.open === true"), "approval confirm dialog opens", "split.inbox.confirm_dialog_wait")
        require("split.inbox.confirm_dialog_explicit",
                "确认批准这 1 条提案？" in page.locator("#review-question").inner_text()
                and len(logs.dialogs) == dialogs_before,
                "点击批准应弹出入站确认对话框，等待人工确认", {"question": page.locator("#review-question").inner_text()[:160]})
        approve_note = "合成浏览器场景：人工批准普通拆分"
        page.locator("#review-note").fill(approve_note)
        approve_before = len(statuses(f"/inbox/{apply_pid}/approve"))
        page.locator("#review-submit").click()
        wait_until(lambda: len(statuses(f"/inbox/{apply_pid}/approve")) > approve_before, "inbox approve POST", "split.inbox.approve_post_wait")
        require("split.inbox.approve_post_200", statuses(f"/inbox/{apply_pid}/approve")[-1] == 200,
                "人工确认后批准请求应通过本机服务 POST 返回 200", statuses(f"/inbox/{apply_pid}/approve")[-3:])
        approve_body = last_body(f"/inbox/{apply_pid}/approve")
        require("split.inbox.approve_post_carries_human_note",
                isinstance(approve_body, dict) and approve_body.get("note") == approve_note,
                "批准 POST 应携带人工填写的审核备注", approve_body if isinstance(approve_body, dict) else _short(approve_body, 200))
        wait_until(lambda: f"/inbox/{apply_pid}" in page.url and "done=1" in page.url and "result=success" in page.url
                   and page.locator(".review-feedback").count() >= 1,
                   "inbox approved redirect target loaded", "split.inbox.approved_redirect_wait")
        feedback = page.locator(".review-feedback").first.inner_text()
        require("split.inbox.approved_flash_reports_applied_and_synced",
                "重组已应用，检索已同步" in feedback and "世界库已生效，普通检索可使用更新后的知识。" in feedback
                and "sync=synced" in page.url,
                "人工批准后收件箱回执应显示重组已应用且检索已同步", {"url": page.url, "feedback": feedback[:400]})

        current_step = "verify_applied_split"
        props_applied = proposals_rows()
        prop_applied = next((r for r in props_applied if int(r["id"]) == apply_pid), None)
        cs_applied = next((r for r in changesets_rows() if int(r["id"]) == apply_csid), None)
        require("split.applied.proposal_and_changeset_marked_applied",
                isinstance(prop_applied, dict) and prop_applied["review_status"] == "approved"
                and isinstance(cs_applied, dict) and cs_applied["status"] == "applied",
                "人工批准后提案应 approved、原申请变更集应 applied",
                {"proposal": prop_applied.get("review_status") if isinstance(prop_applied, dict) else None,
                 "changeset": cs_applied.get("status") if isinstance(cs_applied, dict) else None})
        created_rows = _sqlite_rows(world, "SELECT temp_id,object_id,object_type FROM reorg_created_objects "
                                           "WHERE changeset_id=? ORDER BY temp_id", (apply_csid,))
        require("split.applied.created_parts_mapped_from_temp_keys",
                len(created_rows) == 2
                and created_rows[0] == {"temp_id": "part-1", "object_id": created_rows[0]["object_id"], "object_type": "entity"}
                and created_rows[1] == {"temp_id": "part-2", "object_id": created_rows[1]["object_id"], "object_type": "entity"}
                and int(created_rows[0]["object_id"]) != int(created_rows[1]["object_id"]),
                "批准后应按拆分临时键新建两个实体对象并持久映射", created_rows)
        part1_id, part2_id = int(created_rows[0]["object_id"]), int(created_rows[1]["object_id"])
        src_applied = entity_state_row(source_id)
        p1_applied, p2_applied = entity_state_row(part1_id), entity_state_row(part2_id)
        require("split.applied.source_archived_and_parts_created_with_fields",
                isinstance(src_applied, dict) and src_applied["status"] == "archived" and int(src_applied["version"]) == 2
                and src_applied["canonical_name"] == source_name
                and isinstance(p1_applied, dict) and p1_applied["status"] == "active" and int(p1_applied["version"]) == 1
                and p1_applied["canonical_name"] == part1_name and p1_applied["summary"] == part1_summary
                and p1_applied["detail"] == part1_detail and p1_applied["entity_type"] == "procedure" and p1_applied["domain"] == "研发"
                and isinstance(p2_applied, dict) and p2_applied["status"] == "active" and int(p2_applied["version"]) == 1
                and p2_applied["canonical_name"] == part2_name and p2_applied["summary"] == part2_summary
                and p2_applied["detail"] == part2_detail,
                "批准应用后原拆分源应归档（v2），两个新部分应为 active v1 且字段为控件所填",
                {"source": src_applied, "part1": p1_applied, "part2": p2_applied})
        links_after = links_rows()
        link_map = {int(r["id"]): r for r in links_after}
        require("split.applied.visible_links_retargeted_to_chosen_parts",
                int(link_map[link1_id]["src_object_id"]) == part2_id and link_map[link1_id]["relation"] == "related_to"
                and int(link_map[link1_id]["dst_object_id"]) == link1_other
                and int(link_map[link2_id]["src_object_id"]) == part1_id and link_map[link2_id]["relation"] == "mentions"
                and int(link_map[link2_id]["dst_object_id"]) == link2_other,
                "批准应用后两条可见关系应分别迁移到所选部分（相关→部分2，提及→部分1）",
                {"link1": link_map[link1_id], "link2": link_map[link2_id]})
        require("split.applied.redirect_source_to_primary_part",
                redirects_rows() == [{"source_object_id": source_id, "target_object_id": part1_id, "changeset_id": apply_csid}],
                "归档的原对象应建立到主部分（部分1）的生效重定向", redirects_rows())
        ranges_rows = _sqlite_rows(
            world, "SELECT object_id,part_key,msg_uid,source_role,range_start,range_end,excerpt FROM reorg_source_ranges "
                   "WHERE changeset_id=? ORDER BY part_key", (apply_csid,))
        require("split.applied.provenance_ranges_preserved_for_both_parts",
                ranges_rows == [
                    {"object_id": part1_id, "part_key": "part-1", "msg_uid": "syn-a-msg-1", "source_role": "evidence",
                     "range_start": 0, "range_end": len(sources_original["syn-a-msg-1"]), "excerpt": sources_original["syn-a-msg-1"]},
                    {"object_id": part2_id, "part_key": "part-2", "msg_uid": "syn-a-msg-2", "source_role": "evidence",
                     "range_start": 0, "range_end": len(sources_original["syn-a-msg-2"]), "excerpt": sources_original["syn-a-msg-2"]},
                ],
                "批准后两个部分应各自记录对应本群原消息的逐字范围摘录", ranges_rows)
        part_sources = _sqlite_rows(
            world, "SELECT object_id,msg_uid,source_role FROM object_sources WHERE object_id IN (?,?) ORDER BY object_id,msg_uid",
            (part1_id, part2_id))
        require("split.applied.part_sources_attached",
                part_sources == [
                    {"object_id": part1_id, "msg_uid": "syn-a-msg-1", "source_role": "evidence"},
                    {"object_id": part2_id, "msg_uid": "syn-a-msg-2", "source_role": "evidence"},
                ],
                "新部分应分别挂接拆分所得的来源消息", part_sources)
        apply_chunks = {"source": chunks_for(source_id), "part1": chunks_for(part1_id), "part2": chunks_for(part2_id)}
        require("split.applied.index_synced_new_parts_and_purged_archived_source",
                apply_chunks["source"] == [] and len(apply_chunks["part1"]) == 1 and apply_chunks["part1"][0]["source_version"] == 1
                and len(apply_chunks["part2"]) == 1 and apply_chunks["part2"][0]["source_version"] == 1,
                "审批自动同步后索引应含两个新部分 v1 chunks，且归档原对象的旧 chunks 已清除", apply_chunks)
        applied_official = official_snapshot()

        # ── 6. Read back sync status from the reorganize card ──────────────────
        current_step = "read_back_sync_after_approval"
        page.goto(acc.server.base_url + "/reorganize", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        wait_until(lambda: page.evaluate(BOOT_REORG_JS), "reorganize page reboot after approval", "split.sync.reorg_boot_wait")
        apply_card_sel = f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]'
        wait_until(lambda: page.locator(apply_card_sel).count() == 1
                   and page.locator(apply_card_sel).get_attribute("data-world-status") == "applied"
                   and "正式已应用" in page.locator(apply_card_sel).inner_text()
                   and ("提案 #" + str(apply_pid)) in page.locator(apply_card_sel).inner_text(),
                   "applied split changeset card shown", "split.sync.applied_card_wait")
        sync_before = len(statuses("/api/reorg/sync_status"))
        refresh_btn = page.locator(f'#reorg-list [data-sync-refresh="{apply_csid}"]')
        require("split.sync.refresh_button_available_for_applied_card",
                refresh_btn.count() == 1 and refresh_btn.is_visible() and refresh_btn.is_enabled(),
                "已应用的拆分变更集卡片应提供可用的“刷新同步状态”按钮")
        refresh_btn.click()
        wait_until(lambda: len(statuses("/api/reorg/sync_status")) > sync_before, "sync_status readback POST", "split.sync.readback_post_wait")
        require("split.sync.readback_post_200", statuses("/api/reorg/sync_status")[-1] == 200,
                "回读同步状态应通过本机服务 POST 返回 200", statuses("/api/reorg/sync_status")[-3:])
        sync_body = last_body("/api/reorg/sync_status")
        require("split.sync.readback_post_binds_changeset",
                isinstance(sync_body, dict) and int(sync_body.get("changeset_id") or 0) == apply_csid
                and int(sync_body.get("account") or 0) == acct_a and int(sync_body.get("room") or 0) == group_a,
                "同步状态回读 POST 针对当前已应用变更集与范围", sync_body if isinstance(sync_body, dict) else _short(sync_body, 200))
        wait_until(lambda: page.locator(apply_card_sel).locator("[data-sync-label]").inner_text() == "已同步"
                   and "正式结果与检索索引一致" in page.locator(apply_card_sel).locator("[data-sync-hint]").inner_text()
                   and page.locator(apply_card_sel).locator("[data-sync-box]").get_attribute("data-sync-status") == "synced",
                   "applied card shows verified synced state", "split.sync.applied_card_synced_wait")
        require("split.sync.applied_card_shows_verified_synced",
                page.locator(apply_card_sel).locator("[data-sync-label]").inner_text() == "已同步"
                and "正式结果与检索索引一致" in page.locator(apply_card_sel).locator("[data-sync-hint]").inner_text(),
                "回读后卡片应显示“已同步”与正式结果/检索索引一致",
                {"label": page.locator(apply_card_sel).locator("[data-sync-label]").inner_text(),
                 "hint": page.locator(apply_card_sel).locator("[data-sync-hint]").inner_text()[:240]})
        # ── 7. Read-only ordinary retrieval: new parts appear, original is gone ─
        current_step = "recall_after_approval"
        applied_recall = _recall_ids(world, index_path, gid, acct_a, group_a, recall_query)
        require("split.recall.after_approval_new_parts_present_original_inactive",
                part1_id in applied_recall and part2_id in applied_recall and source_id not in applied_recall,
                "只读普通检索应命中两个新部分对象，且不再返回已归档并重定向的原对象",
                {"query": recall_query, "applied_ids": applied_recall,
                 "part_ids": [part1_id, part2_id], "source_id": source_id})
        require("split.recall.after_approval_parts_only_active_truth",
                entity_state_row(part1_id)["status"] == "active" and entity_state_row(part2_id)["status"] == "active"
                and entity_state_row(source_id)["status"] == "archived",
                "检索结果与权威库状态一致：新部分 active，原对象 archived")

        # ── 8. Request compensation from the applied card; UI confirm auto-accepted ──
        current_step = "request_compensation"
        comp_before = len(statuses("/api/reorg/compensate"))
        dialogs_before = len(logs.dialogs)
        comp_btn = page.locator(f'#reorg-list [data-comp="{apply_csid}"]')
        require("split.compensate.button_available_on_applied_card",
                comp_btn.count() == 1 and comp_btn.is_visible() and comp_btn.is_enabled()
                and comp_btn.inner_text().strip() == "生成补偿提案",
                "已应用卡片应提供“生成补偿提案”按钮")
        comp_btn.click()
        wait_until(lambda: len(statuses("/api/reorg/compensate")) > comp_before, "compensate POST", "split.compensate.post_wait")
        require("split.compensate.post_200", statuses("/api/reorg/compensate")[-1] == 200,
                "申请补偿应通过本机服务 POST 返回 200", statuses("/api/reorg/compensate")[-3:])
        wait_until(lambda: len(logs.dialogs) > dialogs_before, "compensate confirmation dialog", "split.compensate.dialog_wait")
        confirm_dialog = logs.dialogs[-1]
        require("split.compensate.confirm_explains_human_approval_needed",
                "为变更集 #" + str(apply_csid) + " 生成补偿提案？需人工在审核页批准后才恢复。" in str(confirm_dialog.get("message") or ""),
                "生成补偿提案前应提示需人工在审核页批准后才恢复", confirm_dialog)
        comp_body = last_body("/api/reorg/compensate")
        require("split.compensate.post_binds_applied_changeset_only",
                isinstance(comp_body, dict) and int(comp_body.get("changeset_id") or 0) == apply_csid
                and comp_body.get("rationale") == "管理台发起补偿撤销"
                and int(comp_body.get("account") or 0) == acct_a and int(comp_body.get("room") or 0) == group_a
                and "plan" not in comp_body and "target_object_id" not in comp_body,
                "补偿申请 POST 只绑定已应用变更集编号与理由，不手填补偿 JSON/对象编号",
                comp_body if isinstance(comp_body, dict) else _short(comp_body, 200))
        wait_until(lambda: "已生成补偿提案 #" in page.locator("#reorg-status").inner_text()
                   and "请到审核页批准" in page.locator("#reorg-status").inner_text(),
                   "compensate pending proposal status text", "split.compensate.status_wait")
        comp_status = page.locator("#reorg-status").inner_text()
        m = re.search(r"补偿提案 #(\d+)", comp_status)
        rev_pid = int(m.group(1)) if m else 0
        require("split.compensate.creates_pending_revert_proposal_only",
                rev_pid > 0 and rev_pid != apply_pid,
                "申请补偿应生成新的补偿提案并提示到审核页批准", {"status": comp_status[:260], "rev_pid": rev_pid})
        props_after_comp = proposals_rows()
        rev_prop = next((r for r in props_after_comp if int(r["id"]) == rev_pid), None)
        cs_after_comp = changesets_rows()
        rev_cs = next((r for r in cs_after_comp if r["action_type"] == "revert_reorganization"
                       and int(r.get("proposal_id") or 0) == rev_pid), None)
        require("split.compensate.pending_revert_rows_and_unapplied_official",
                isinstance(rev_prop, dict) and rev_prop["review_status"] == "pending"
                and rev_prop["action_type"] == "revert_reorganization"
                and isinstance(rev_cs, dict) and rev_cs["status"] == "pending"
                and int(rev_cs["source_changeset_id"] or 0) == apply_csid
                and official_snapshot() == applied_official
                and next(r for r in cs_after_comp if int(r["id"]) == apply_csid)["status"] == "applied",
                "申请补偿只创建待审 revert_reorganization 提案/变更集，正式库仍保持已拆分的应用状态",
                {"rev_proposal": rev_prop.get("review_status") if isinstance(rev_prop, dict) else None,
                 "rev_changeset": rev_cs.get("status") if isinstance(rev_cs, dict) else None})
        rev_csid = int(rev_cs["id"])
        wait_until(lambda: page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{rev_csid}"]').count() == 1
                   and "待人工审核（尚未应用）" in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{rev_csid}"]').inner_text()
                   and ("提案 #" + str(rev_pid)) in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{rev_csid}"]').inner_text(),
                   "pending revert card appears after compensate", "split.compensate.list_card_wait")
        require("split.compensate.list_shows_pending_revert_card",
                "待人工审核（尚未应用）" in page.locator(f'#reorg-list article.reorg-card[data-changeset-id="{rev_csid}"]').inner_text(),
                "补偿申请后列表应刷新显示新的待审补偿变更集")

        # ── 9. Approve the compensation in the real inbox UI ──────────────────
        current_step = "inbox_approve_compensation"
        page.goto(acc.server.base_url + "/inbox/" + str(rev_pid), wait_until="domcontentloaded", timeout=acc.timeout_ms)
        wait_until(lambda: page.locator("#inbox-approve").is_visible(), "revert inbox detail loaded", "split.revert_inbox.detail_loaded_wait")
        wait_until(lambda: page.locator("#inbox-approve").is_enabled(), "revert approve enabled", "split.revert_inbox.approve_enabled_wait")
        rev_label = page.locator("#inbox-approve").inner_text().strip()
        require("split.revert_inbox.detail_shows_real_pending_compensation",
                rev_label == "批准补偿撤销" and (f"提案 #{rev_pid}" in page.locator("body").inner_text()),
                "临时收件箱详情应显示待审补偿提案与“批准补偿撤销”按钮", {"approve_label": rev_label, "url": page.url})
        page.locator("#inbox-approve").click()
        wait_until(lambda: page.locator("#review-confirm").evaluate("el => el.open === true"), "revert confirm dialog opens", "split.revert_inbox.confirm_dialog_wait")
        require("split.revert_inbox.confirm_dialog_waits_for_human",
                "确认批准这 1 条提案？" in page.locator("#review-question").inner_text(),
                "补偿批准同样需要显式人工确认对话框")
        revert_note = "合成浏览器场景：人工批准补偿撤销"
        page.locator("#review-note").fill(revert_note)
        rev_approve_before = len(statuses(f"/inbox/{rev_pid}/approve"))
        page.locator("#review-submit").click()
        wait_until(lambda: len(statuses(f"/inbox/{rev_pid}/approve")) > rev_approve_before, "revert inbox approve POST", "split.revert_inbox.approve_post_wait")
        require("split.revert_inbox.approve_post_200", statuses(f"/inbox/{rev_pid}/approve")[-1] == 200,
                "人工批准补偿应通过本机服务 POST 返回 200", statuses(f"/inbox/{rev_pid}/approve")[-3:])
        revert_body = last_body(f"/inbox/{rev_pid}/approve")
        require("split.revert_inbox.approve_post_carries_human_note",
                isinstance(revert_body, dict) and revert_body.get("note") == revert_note,
                "补偿批准 POST 应携带人工填写的审核备注", revert_body if isinstance(revert_body, dict) else _short(revert_body, 200))
        wait_until(lambda: f"/inbox/{rev_pid}" in page.url and "done=1" in page.url and "result=success" in page.url
                   and page.locator(".review-feedback").count() >= 1,
                   "revert inbox redirect loaded", "split.revert_inbox.redirect_wait")
        revert_feedback = page.locator(".review-feedback").first.inner_text()
        soft_require("split.revert_inbox.approved_flash_reports_restored_and_synced",
                "补偿撤销已应用，检索已同步" in revert_feedback and "世界库已生效，普通检索可使用更新后的知识。" in revert_feedback
                and "sync=synced" in page.url,
                "人工批准补偿后收件箱回执应显示补偿撤销已应用且检索已同步", {"url": page.url, "feedback": revert_feedback[:400]})

        current_step = "verify_restored_after_compensation"
        props_final = proposals_rows()
        p_apply = next((r for r in props_final if int(r["id"]) == apply_pid), None)
        p_rev = next((r for r in props_final if int(r["id"]) == rev_pid), None)
        cs_final = changesets_rows()
        c_apply = next((r for r in cs_final if int(r["id"]) == apply_csid), None)
        c_rev = next((r for r in cs_final if int(r["id"]) == rev_csid), None)
        require("split.restored.proposal_and_changeset_statuses",
                isinstance(p_rev, dict) and p_rev["review_status"] == "approved"
                and isinstance(p_apply, dict) and p_apply["review_status"] == "reverted"
                and isinstance(c_rev, dict) and c_rev["status"] == "applied" and int(c_rev["proposal_id"] or 0) == rev_pid
                and isinstance(c_apply, dict) and c_apply["status"] == "reverted",
                "补偿批准后：补偿提案 approved/变更集 applied；原申请提案 reverted/变更集 reverted",
                {"apply": [p_apply.get("review_status") if isinstance(p_apply, dict) else None,
                           c_apply.get("status") if isinstance(c_apply, dict) else None],
                 "revert": [p_rev.get("review_status") if isinstance(p_rev, dict) else None,
                            c_rev.get("status") if isinstance(c_rev, dict) else None]})
        src_restored = entity_state_row(source_id)
        p1_restored, p2_restored = entity_state_row(part1_id), entity_state_row(part2_id)
        require("split.restored.source_active_original_fields_and_parts_archived",
                isinstance(src_restored, dict) and src_restored["status"] == "active" and int(src_restored["version"]) == 3
                and src_restored["canonical_name"] == source_name and src_restored["summary"] == source_summary
                and src_restored["detail"] == source_detail and src_restored["entity_type"] == "procedure" and src_restored["domain"] == "研发"
                and isinstance(p1_restored, dict) and p1_restored["status"] == "archived" and int(p1_restored["version"]) == 2
                and isinstance(p2_restored, dict) and p2_restored["status"] == "archived" and int(p2_restored["version"]) == 2,
                "补偿应用后原拆分源恢复 active v3 与原始字段，两个新部分归档为 v2",
                {"source": src_restored, "part1": p1_restored, "part2": p2_restored})
        links_restored = {int(r["id"]): r for r in links_rows()}
        require("split.restored.visible_links_returned_to_source",
                int(links_restored[link1_id]["src_object_id"]) == source_id and int(links_restored[link1_id]["dst_object_id"]) == link1_other
                and int(links_restored[link2_id]["src_object_id"]) == source_id and int(links_restored[link2_id]["dst_object_id"]) == link2_other,
                "补偿应用后两条可见关系应恢复回原拆分源", {"link1": links_restored[link1_id], "link2": links_restored[link2_id]})
        require("split.restored.redirect_removed", redirects_rows() == [],
                "补偿应用后原对象的重定向应移除", redirects_rows())
        rev_chunks = {"source": chunks_for(source_id), "part1": chunks_for(part1_id), "part2": chunks_for(part2_id)}
        require("split.restored.index_restores_source_and_purges_parts",
                len(rev_chunks["source"]) == 1 and rev_chunks["source"][0]["source_version"] == 3
                and rev_chunks["part1"] == [] and rev_chunks["part2"] == [],
                "补偿同步后索引应恢复原对象 v3 chunks，且归档新部分的 chunks 清除", rev_chunks)

        # ── 10. Read back compensation sync status from the reorganize card ────
        current_step = "read_back_sync_after_compensation"
        page.goto(acc.server.base_url + "/reorganize", wait_until="domcontentloaded", timeout=acc.timeout_ms)
        wait_until(lambda: page.evaluate(BOOT_REORG_JS), "reorganize reboot after compensation", "split.revert_sync.reorg_boot_wait")
        apply_card_sel = f'#reorg-list article.reorg-card[data-changeset-id="{apply_csid}"]'
        rev_card_sel = f'#reorg-list article.reorg-card[data-changeset-id="{rev_csid}"]'
        wait_until(lambda: page.locator(apply_card_sel).count() == 1 and page.locator(rev_card_sel).count() == 1
                   and page.locator(apply_card_sel).get_attribute("data-world-status") == "reverted"
                   and page.locator(rev_card_sel).get_attribute("data-world-status") == "applied",
                   "reverted original and applied compensation cards shown", "split.revert_sync.cards_wait")
        require("split.revert_sync.original_card_shows_reverted_and_compensation_applied",
                "正式已补偿（原应用已撤销）" in page.locator(apply_card_sel).inner_text()
                and "正式已应用" in page.locator(rev_card_sel).inner_text()
                and ("提案 #" + str(apply_pid)) in page.locator(apply_card_sel).inner_text()
                and ("提案 #" + str(rev_pid)) in page.locator(rev_card_sel).inner_text(),
                "补偿后原申请卡片应显示正式已补偿，补偿变更集卡片显示正式已应用",
                {"apply_card": page.locator(apply_card_sel).inner_text()[:260], "rev_card": page.locator(rev_card_sel).inner_text()[:260]})
        rev_sync_before = len(statuses("/api/reorg/sync_status"))
        rev_refresh = page.locator(f'#reorg-list [data-sync-refresh="{rev_csid}"]')
        require("split.revert_sync.refresh_button_available_for_compensation_card",
                rev_refresh.count() == 1 and rev_refresh.is_visible() and rev_refresh.is_enabled(),
                "补偿变更集卡片应提供可用的“刷新同步状态”按钮")
        rev_refresh.click()
        wait_until(lambda: len(statuses("/api/reorg/sync_status")) > rev_sync_before, "compensation sync_status POST", "split.revert_sync.readback_post_wait")
        require("split.revert_sync.readback_post_200", statuses("/api/reorg/sync_status")[-1] == 200,
                "补偿后回读同步状态应通过本机服务 POST 返回 200", statuses("/api/reorg/sync_status")[-3:])
        rev_sync_body = last_body("/api/reorg/sync_status")
        require("split.revert_sync.readback_post_binds_compensation_changeset",
                isinstance(rev_sync_body, dict) and int(rev_sync_body.get("changeset_id") or 0) == rev_csid
                and int(rev_sync_body.get("account") or 0) == acct_a and int(rev_sync_body.get("room") or 0) == group_a,
                "补偿后的同步状态回读 POST 针对补偿变更集与当前范围",
                rev_sync_body if isinstance(rev_sync_body, dict) else _short(rev_sync_body, 200))
        wait_until(lambda: page.locator(rev_card_sel).locator("[data-sync-label]").inner_text() == "已同步"
                   and "正式结果与检索索引一致" in page.locator(rev_card_sel).locator("[data-sync-hint]").inner_text()
                   and page.locator(rev_card_sel).locator("[data-sync-box]").get_attribute("data-sync-status") == "synced",
                   "compensation card shows verified synced state", "split.revert_sync.card_synced_wait")
        require("split.revert_sync.card_shows_verified_synced",
                page.locator(rev_card_sel).locator("[data-sync-label]").inner_text() == "已同步"
                and "正式结果与检索索引一致" in page.locator(rev_card_sel).locator("[data-sync-hint]").inner_text(),
                "补偿回读后卡片应显示“已同步”与正式结果/检索索引一致",
                {"label": page.locator(rev_card_sel).locator("[data-sync-label]").inner_text(),
                 "hint": page.locator(rev_card_sel).locator("[data-sync-hint]").inner_text()[:240]})

        # ── 11. Read-only ordinary retrieval after restoration ─────────────────
        current_step = "recall_after_compensation"
        restored_recall = _recall_ids(world, index_path, gid, acct_a, group_a, recall_query)
        require("split.recall.after_compensation_original_restored_parts_inactive",
                source_id in restored_recall and part1_id not in restored_recall and part2_id not in restored_recall,
                "补偿恢复后只读普通检索应重新命中原拆分源对象，两个已归档新部分不再返回",
                {"query": recall_query, "restored_ids": restored_recall, "source_id": source_id,
                 "part_ids": [part1_id, part2_id]})
        require("split.recall.after_compensation_matches_authoritative_status",
                entity_state_row(source_id)["status"] == "active"
                and entity_state_row(part1_id)["status"] == "archived" and entity_state_row(part2_id)["status"] == "archived",
                "补偿后检索结果与权威库状态一致：原对象 active，新部分 archived")

        # ── 12. Final local-service POST / network / runtime invariants ────────
        current_step = "final_invariants"
        posts = [{"method": str(r.get("method") or ""), "path": str(r.get("path") or ""), "status": int(r.get("status") or 0)}
                 for r in logs.responses if str(r.get("method") or "").upper() == "POST"]
        def count_200(suffix: str) -> int:
            return sum(1 for s in statuses(suffix) if s == 200)
        counts = {
            "options_200": count_200("/api/reorg/options"),
            "objects_200": count_200("/api/reorg/objects"),
            "object_detail_200": count_200("/api/reorg/object_detail"),
            "list_200": count_200("/api/reorg/list"),
            "preview_200": count_200("/api/reorg/preview"),
            "save_200": count_200("/api/reorg/save"),
            "submit_draft_200": count_200("/api/reorg/submit_draft"),
            "sync_status_200": count_200("/api/reorg/sync_status"),
            "compensate_200": count_200("/api/reorg/compensate"),
            "approve_split_200": count_200(f"/inbox/{apply_pid}/approve"),
            "approve_revert_200": count_200(f"/inbox/{rev_pid}/approve"),
        }
        require("split.http.real_local_service_post_chain_observed",
                counts["options_200"] >= 2 and counts["objects_200"] >= 2 and counts["object_detail_200"] >= 1
                and counts["list_200"] >= 3 and counts["preview_200"] == 1 and counts["save_200"] == 1
                and counts["submit_draft_200"] == 1 and counts["sync_status_200"] == 2
                and counts["compensate_200"] == 1 and counts["approve_split_200"] == 1 and counts["approve_revert_200"] == 1
                and all(p["status"] == 200 for p in posts),
                "应真实观测到本机 /api/reorg 与 /inbox 人工审批 POST 链（全部 200，含两次 approve 与两次 sync_status 回读）",
                {"post_counts": counts, "post_total": len(posts),
                 "approve_paths": [p["path"] for p in posts if p["path"].startswith("/inbox/")]})
        bad_urls = [str(r.get("url") or "") for r in logs.requests
                    if not _is_local_http(str(r.get("url") or ""), port)]
        require("split.network.requests_only_local_loopback_port", not bad_urls,
                "页面所有请求必须只指向本视口临时 127.0.0.1 端口", {"bad_urls": bad_urls[:3], "total": len(logs.requests)})
        require("split.network.external_network_attempts_zero", not acc.external_attempts,
                "不得出现任何外部/非本端口 HTTP 或 WebSocket 尝试", list(acc.external_attempts)[:4])
        require("split.network.no_redirect_or_failed_requests", not logs.failed_requests,
                "不得有重定向/网络失败请求", list(logs.failed_requests)[:3])
        require("split.runtime.no_page_or_console_errors",
                not logs.page_errors and not logs.console_errors,
                "真实操作全流程不得出现未捕获页面异常或 console error",
                {"page_errors": list(logs.page_errors)[:3], "console_errors": list(logs.console_errors)[:3]})
        require("split.runtime.dialogs_only_compensation_confirm",
                all("生成补偿提案" in str(d.get("message") or "") for d in logs.dialogs),
                "原生对话框只应出现补偿提案确认，不应出现未经处理的错误/确认",
                {"dialogs": logs.dialogs[-5:]})
        require("split.final.source_restored_and_parts_archived",
                entity_state_row(source_id)["status"] == "active"
                and entity_state_row(part1_id)["status"] == "archived" and entity_state_row(part2_id)["status"] == "archived"
                and redirects_rows() == [],
                "结束前核对：原拆分源 active，两个拆分新部分 archived，重定向已移除")
        closed = acc.close_isolated_context(ctx)
        ctx = None
        require("split.cleanup.isolated_context_closed", bool(closed),
                "本视口的隔离浏览器上下文必须在报告前关闭", {"closed": bool(closed)})

    except _SplitFailure as exc:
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
        cid = "split." + current_step + ".unexpected_error"
        msg = type(exc).__name__ + ": " + str(exc)
        checks.append({"id": cid, "ok": False, "evidence": _short(msg, 600)})
        failures.append({"check": cid, "message": _short(msg, 500), "evidence": _short(traceback.format_exc(limit=5), 500)})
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
    if failure_detail is None and soft_failure_details:
        failure_detail = soft_failure_details[0]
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
