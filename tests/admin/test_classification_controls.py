"""R3 正式分类发布编辑器：record 普通复选、同范围引用选择与页面实际操作回归。

显式真实浏览器测试：仅在本临时合成夹具里起独立无头 Chromium（Playwright）与随机回环服务，
复用 tools/eval/rework_browser_fixture.py / rework_browser.py 的隔离守卫；不连接任何已有
浏览器或 127.0.0.1:8892，不读取真实配置/数据库，不联网。桌面 1280x900 与手机 375x812 各
自使用独立的临时根目录、合成世界库、浏览器 profile 与页面会话。

覆盖：
  * 静态五类复选（含 record）与清理旧四类文案；
  * 按类型/名称选择、移除准确纳入与排除项，预览/提交真实载荷；
  * 编辑（引用列表变更）立即作废预览；
  * 正式分类修订保留失效版本引用、不自动重绑；重新手选才绑定当前版本；
  * 草案未知字段/附加字段保留；跨群不可见引用仅保留原编号与原值，不泄露受限名称；
  * 原有高级手输入口、无效输入保留；
  * 对象目录请求失败非阻塞、可重试；跨群与 A→B→A 的迟到目录响应不污染；
  * 目录请求仅发送当前账号与群，不越权。

若本机缺少 Playwright/Chromium，则显式 skip（不伪造浏览器通过）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT, ROOT / "src", ROOT / "tools" / "eval"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_IMPORT_ERROR = ""
try:
    from tools.eval import rework_browser as rb
    from tools.eval import rework_browser_fixture as fx
    from wxbot_studio.curator import classification_tools
    from wxbot_studio.storage import db as storage_db
except Exception as exc:  # pragma: no cover
    rb = None
    fx = None
    classification_tools = None
    storage_db = None
    _IMPORT_ERROR = type(exc).__name__ + ": " + str(exc)

STALE_CLASS_NAME = "旧引用固定版本分类（合成）"
UNKNOWN_DRAFT_NAME = "未知字段保留草案（合成）"
HIDDEN_DRAFT_NAME = "跨群隐藏引用保留草案（合成）"
HIDDEN_DRAFT_DEFINITION = "检查不可见引用只保留原编号和版本。"
FORM_NAME = "发布记录与交接核对（合成表单）"
FORM_DEFINITION = "回答发布前交接、回滚步骤与负责人安排，并引用本群通用记录。"
FAIL_FORM_NAME = "目录失败时的手填交接分类（合成）"
FAIL_FORM_DEFINITION = "检查可选对象目录失败时仍可手填引用并预览。"
REVIEW_POSITIVE = "发布前需要核对哪些交接事项和负责人？"
REVIEW_NEGATIVE = "今晚读书会由谁领读？"
# rework_browser_fixture.seed_fixture 未导出 B 群实体名常量；以下两个预期值与真实合成种子一致，用于越权断言。
ENTITY_B1_NAME = "十二月共读书单"
ENTITY_B2_NAME = "共读进度与值班表"


RUN_BROWSER_ENV = "WXBOT_RUN_BROWSER_TESTS"


def _require_browser() -> None:
    # 默认全量测试不启动真实浏览器、不装/不拉取依赖；只有显式设置环境变量才执行本文件。
    # unittest 的 skip 在 run_all_tests 汇总中不计 passed；本专项须单独按显式命令运行并报告。
    if os.environ.get(RUN_BROWSER_ENV) != "1":
        raise unittest.SkipTest(
            "真实浏览器专项未执行：请用显式入口 " + RUN_BROWSER_ENV + "=1 python -X utf8 -B "
            "tests/admin/test_classification_controls.py；默认全量不启动浏览器，也不把跳过当通过。")
    if rb is None or fx is None:
        raise AssertionError("显式浏览器专项的临时夹具不可用：" + _IMPORT_ERROR)
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise AssertionError("显式浏览器专项需要本机 Playwright：" + type(exc).__name__ + ": " + str(exc))


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[dict]:
    path = Path(db_path).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _post_requests(ctx, suffix: str) -> list[dict]:
    return [r for r in ctx.logs.requests
            if r.get("method") == "POST" and str(r.get("path") or "").endswith(suffix)
            and isinstance(r.get("body"), dict)]


def _page_text(page, selector: str) -> str:
    return page.locator(selector).inner_text()


def _seed_extra(fixture: dict) -> None:
    """在临时合成根目录内补充：固定旧版本引用的正式分类，以及两份草案。"""
    ent = fixture["entities"]
    acct, group = fixture["accounts"]["a"], fixture["groups"]["a"]
    gid = fixture["global_scope_id"]
    stale_definition = {
        "schema_version": 1,
        "name": STALE_CLASS_NAME,
        "aliases": ["旧引用核对"],
        "definition": "回答发布交接与回滚责任安排时，核对保留旧版本的手选引用。",
        "include_when": "发布交接与回滚责任安排",
        "exclude_when": "周末读书与值班安排",
        "positive_examples": ["发布前交接需要核对哪些事项和负责人？"],
        "negative_examples": ["周末读书会由谁领读？"],
        "retrieval_terms": ["交接", "回滚"],
        "match": {
            "kinds": ["entity"], "domains": [], "categories": [], "any": ["交接"],
            "all": [], "none": [],
            "include_refs": [{"object_id": int(ent["a1"]), "version": 1}],
            "exclude_ids": [int(ent["a4"])],
        },
    }
    conn = storage_db.connect(Path(fixture["world_db"]))
    try:
        stale_class_id = fx._publish_class(conn, gid, acct, group, stale_definition, "合成：固定旧版本手选引用")
        # 让对象版本前进：正式分类仍固定 v1，目录已显示 v2；普通编辑不得自动改写原引用。
        conn.execute("UPDATE objects SET version=2 WHERE id=?", (int(ent["a1"]),))
        conn.commit()
    finally:
        conn.close()
    fixture["stale_class_id"] = int(stale_class_id)

    bucket = "classification:%d:%d" % (int(acct), int(group))
    hidden_definition = {
        "schema_version": 1,
        "name": HIDDEN_DRAFT_NAME,
        "aliases": [],
        "definition": HIDDEN_DRAFT_DEFINITION,
        "include_when": "",
        "exclude_when": "",
        "positive_examples": [],
        "negative_examples": [],
        "retrieval_terms": [],
        "match": {
            "kinds": ["entity"], "domains": [], "categories": [], "any": [], "all": [], "none": [],
            "include_refs": [{"object_id": int(ent["b1"]), "version": 1}],
            "exclude_ids": [int(ent["b1"])],
        },
    }
    unknown_definition = {
        "schema_version": 1,
        "name": UNKNOWN_DRAFT_NAME,
        "aliases": [],
        "definition": "检查高级 JSON 保留未识别字段、附加引用字段与失效引用。",
        "include_when": "",
        "exclude_when": "",
        "positive_examples": [],
        "negative_examples": [],
        "retrieval_terms": [],
        "future_extension": {"keep": True, "note": "保留我"},
        "match": {
            "kinds": ["member"], "domains": [], "categories": [], "any": [], "all": [], "none": [],
            "include_refs": [{"object_id": int(ent["a1"]), "version": 1, "kind": "object_ref"}],
            "x_extra": "keep",
            "exclude_ids": [],
        },
    }
    worklog_path = str(Path(fixture["worklog_db"]).resolve())
    with closing(sqlite3.connect(worklog_path)) as wc:
        wc.execute(classification_tools._DRAFT_SCHEMA)
        sql = (
            "INSERT OR REPLACE INTO classification_drafts(draft_id,bucket,run_id,kind,target_class_id,"
            "observed_version,base_version,definition_json,restore_from_version,rationale,evidence_json,"
            "status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        for draft_id, definition, created in (
            ("synth-hidden-refs-draft", hidden_definition, "2026-12-20T08:10:00Z"),
            ("synth-unknown-fields-draft", unknown_definition, "2026-12-20T08:11:00Z"),
        ):
            wc.execute(sql, (
                draft_id, bucket, "", "publish", None, None, 0,
                json.dumps(definition, ensure_ascii=False, sort_keys=True), None,
                "合成草案：浏览器表单回归", "[]", "draft", created, created,
            ))
        wc.commit()
    fixture["hidden_draft_id"] = "synth-hidden-refs-draft"
    fixture["unknown_draft_id"] = "synth-unknown-fields-draft"


class _ViewportEnv:
    """每个视口独立一套临时根目录、合成夹具、回环服务、全新无头 profile/上下文。"""

    def __init__(self, viewport_name: str, augment=None):
        self.viewport_name = viewport_name
        self.viewport = rb.VIEWPORTS[viewport_name]
        self.augment = augment
        self.root = None
        self.fixture = None
        self.server = None
        self.acc = None
        self._contexts = []
        self.cleanup_report = {}

    def __enter__(self):
        try:
            self.root = Path(tempfile.mkdtemp(prefix="rework-browser-")).resolve()
            if any(self.root.iterdir()):
                raise RuntimeError("临时浏览器根目录不是空的")
            self.fixture = fx.seed_fixture(self.root)
            if self.augment is not None:
                self.augment(self.fixture)
            self.server = rb.IsolatedServer(self.root, self.fixture)
            self.server.start()
            self.acc = rb.BrowserAcceptance(root=self.root, fixture=self.fixture, server=self.server,
                                            evidence_dir=None, timeout_ms=20000, channel=None)
            preflight = self.acc.http_preflight()
            if not preflight.get("ok"):
                raise RuntimeError("隔离 HTTP 预检未通过: " + repr(preflight)[:300])
            self.acc.open_browser()
            return self
        except BaseException:
            # __enter__ 抛错时 Python 不会调用 __exit__：先清理本次已启动的上下文/浏览器/服务，
            # 只移除本次创建的临时根目录，再原样抛出实际失败（不吞异常、不掩盖根因）。
            try:
                self._shutdown()
            except Exception:
                pass
            raise

    def new_scenario(self, name: str):
        ctx, _ws = self.acc.new_isolated_context(self.viewport)
        page, logs = self.acc._new_page(self.viewport, context=ctx)
        scenario = rb.ScenarioContext(self.acc, name, self.viewport_name, page, logs)
        self._contexts.append((ctx, scenario))
        return scenario

    def close_scenario(self, scenario) -> None:
        for pair in list(self._contexts):
            if pair[1] is scenario:
                self._contexts.remove(pair)
                self.acc.close_isolated_context(pair[0])
                return

    def _shutdown(self) -> dict:
        while self._contexts:
            ctx, _scenario = self._contexts.pop()
            try:
                self.acc.close_isolated_context(ctx)
            except Exception:
                pass
        if self.acc is None and self.server is None and self.root is None:
            return {}
        browser_cleanup = self.acc.close_browser() if self.acc is not None else {"ok": False}
        server_cleanup = self.server.stop() if self.server is not None else {"ok": False}
        fixture_cleanup = None
        if self.fixture is not None:
            try:
                fixture_cleanup = fx.cleanup_fixture(self.fixture)
            except Exception as cleanup_exc:
                fixture_cleanup = {"ok": False, "error": str(cleanup_exc)[:200]}
        temp_cleanup = rb._remove_temp_root(self.root) if self.root is not None else {"ok": False}
        external = list(getattr(self.acc, "external_attempts", []) or []) if self.acc is not None else ["no-acc"]
        self.cleanup_report = {
            "browser": browser_cleanup, "server": server_cleanup, "fixture": fixture_cleanup,
            "temp_root": temp_cleanup, "external_network_attempts": external,
        }
        return self.cleanup_report

    def __exit__(self, exc_type, exc, tb):
        browser_cleanup = self._shutdown().get("browser") or {}
        server_cleanup = self.cleanup_report.get("server") or {}
        temp_cleanup = self.cleanup_report.get("temp_root") or {}
        fixture_cleanup = self.cleanup_report.get("fixture")
        external = self.cleanup_report.get("external_network_attempts") or []
        ok = bool(browser_cleanup.get("ok") and server_cleanup.get("ok") and temp_cleanup.get("ok")
                  and (fixture_cleanup is None or fixture_cleanup.get("ok")) and not external)
        if exc_type is None and not ok:
            raise AssertionError("临时浏览器环境清理/外联守卫失败: " + json.dumps(self.cleanup_report, ensure_ascii=False)[:1200])
        return False


def _require_ref_ui(ctx) -> dict:
    """在红测阶段快速暴露缺失的普通控件（不让 Playwright 等待超时）。"""
    info = ctx.page.evaluate(
        "() => ({recordKind:!!document.getElementById('cls-kind-record'),"
        " includeKind:!!document.getElementById('cls-ref-include-kind'),"
        " includeSelect:!!document.getElementById('cls-ref-include-select'),"
        " includeAdd:!!document.getElementById('cls-ref-include-add'),"
        " includeList:!!document.getElementById('cls-ref-include-list'),"
        " excludeKind:!!document.getElementById('cls-ref-exclude-kind'),"
        " excludeSelect:!!document.getElementById('cls-ref-exclude-select'),"
        " excludeAdd:!!document.getElementById('cls-ref-exclude-add'),"
        " excludeList:!!document.getElementById('cls-ref-exclude-list'),"
        " catalogStatus:!!document.getElementById('cls-ref-catalog-status'),"
        " rawInclude:!!document.getElementById('cls-f-refs'),"
        " rawExclude:!!document.getElementById('cls-f-exclude-ids')})"
    )
    missing = [name for name, present in info.items() if not present]
    ctx.require("refs.form_controls_present", "分类表单缺少普通引用选择控件或 record 复选：" + ", ".join(missing),
                not missing, info)
    return info


def _select_scope(ctx, group_name: str) -> str:
    """切换范围：窄屏 #scope 在侧栏抽屉内，先真实点击可见菜单按钮并核验可见，选后关抽屉。"""
    page = ctx.page
    if not page.locator("#scope").is_visible():
        toggle = page.locator("#menu-toggle")
        ctx.wait_until(lambda: toggle.is_visible(), what="窄屏导航菜单按钮可见")
        toggle.click()
        ctx.wait_until(
            lambda: page.evaluate("() => document.body.classList.contains('drawer')")
            and page.locator("#scope").is_visible(),
            what="窄屏范围选择已显示在导航抽屉中",
        )
    value = ctx.select_scope_containing("#scope", group_name)
    if page.evaluate("() => document.body.classList.contains('drawer')"):
        page.keyboard.press("Escape")
        ctx.wait_until(
            lambda: not page.evaluate("() => document.body.classList.contains('drawer')"),
            what="窄屏导航抽屉已关闭",
        )
    return value


def _open_workspace(ctx, group_name: str) -> None:
    page = ctx.page
    ctx.goto("/views")
    _select_scope(ctx, group_name)
    page.click("#classification-toggle")
    ctx.wait_until(
        lambda: page.evaluate(
            "() => { const c=document.getElementById('cls-content'); const f=document.getElementById('cls-form-card');"
            " const s=document.getElementById('cls-scope-body');"
            " return !!(c && !c.hidden && f && !f.hidden && s && s.innerText.length); }"
        ),
        what="分类发布工作区已加载",
    )


def _wait_refs_ready(ctx, timeout: float = 12.0) -> None:
    page = ctx.page
    ctx.wait_until(
        lambda: page.evaluate(
            "() => { const k=document.getElementById('cls-ref-include-kind'); const n=document.getElementById('cls-ref-include-select');"
            " const s=document.getElementById('cls-ref-catalog-status');"
            " return !!(k && !k.disabled && n && !n.disabled && s && s.textContent && !s.textContent.includes('正在读取')); }"
        ),
        timeout=timeout, what="可选对象目录就绪",
    )


def _workspace_for_group(ctx, group_name: str, timeout: float = 12.0) -> None:
    ctx.wait_until(
        lambda: ctx.page.evaluate(
            "(name) => { const c=document.getElementById('cls-content'); const f=document.getElementById('cls-form-card');"
            " const s=document.getElementById('cls-scope-body'); const k=document.getElementById('cls-ref-include-kind');"
            " const n=document.getElementById('cls-ref-include-select');"
            " const st=document.getElementById('cls-ref-catalog-status');"
            " return !!(c && !c.hidden && f && !f.hidden && s && s.innerText.includes(name)"
            " && k && !k.disabled && n && !n.disabled && st && st.textContent && !st.textContent.includes('正在读取')); }",
            group_name,
        ),
        timeout=timeout, what="当前范围 " + group_name + " 的分类与对象目录就绪",
    )


def _option_texts(page, select_id: str) -> list[str]:
    return page.evaluate(
        "(id) => Array.from(document.getElementById(id).options).map(o => o.textContent)",
        select_id,
    )


def _option_value_by_text(page, select_id: str, needle: str) -> str:
    return page.evaluate(
        "(args) => { const s=document.getElementById(args.id); for (const o of s.options) { if (o.textContent.indexOf(args.needle) >= 0) return o.value; } return ''; }",
        {"id": select_id, "needle": needle},
    )


def _add_reference(ctx, key: str, kind: str, needle: str) -> None:
    page = ctx.page
    page.select_option("#cls-ref-" + key + "-kind", value=kind)
    value = _option_value_by_text(page, "cls-ref-" + key + "-select", needle)
    ctx.require("refs." + key + ".option_" + kind, "目录中未找到要选择的 " + kind + " 对象：" + needle, bool(value), value)
    page.select_option("#cls-ref-" + key + "-select", value=value)
    page.click("#cls-ref-" + key + "-add")


def _preview_count(ctx) -> int:
    return len(_post_requests(ctx, "/api/views/classification_preview"))


def _preview_form(ctx, timeout: float = 15.0) -> dict:
    page = ctx.page
    before = _preview_count(ctx)
    page.click("#cls-publish-preview")
    ctx.wait_until(
        lambda: _preview_count(ctx) > before and page.evaluate(
            "() => { const c=document.getElementById('cls-preview-card'); return !!(c && !c.hidden && c.querySelector('#cls-preview-title')"
            " && !c.querySelector('.cls-preview-loading')); }"
        ),
        timeout=timeout, what="分类预览完成",
    )
    preview = _post_requests(ctx, "/api/views/classification_preview")[-1]["body"]
    errors = page.locator("#cls-preview-card .callout-error").count()
    ctx.check("preview.generated_without_error",
              errors == 0 and page.locator("#cls-form-error").is_hidden(),
              {"preview_error": errors, "form_error": page.locator("#cls-form-error").inner_text() if errors else ""})
    return preview


def _preview_hidden(page) -> bool:
    return bool(page.evaluate(
        "() => { const c=document.getElementById('cls-preview-card');"
        " return !c || c.hidden === true || !c.querySelector('#cls-preview-title'); }"
    ))

def _scenario_form(ctx, fixture: dict) -> None:
    page = ctx.page
    _open_workspace(ctx, fx.GROUP_A_NAME)
    _require_ref_ui(ctx)
    _wait_refs_ready(ctx)
    ent, rec = fixture["entities"], fixture["records"]

    workspace_text = _page_text(page, "#classification-workspace")
    kind_info = page.evaluate(
        "() => Array.from(document.querySelectorAll('#cls-editor-form input[name=\"kinds\"]')).map(el => ({"
        "id:el.id, value:el.value, checked:el.checked, label:(document.querySelector('label[for=\"'+el.id+'\"]')||{}).innerText||''}))"
    )
    ctx.check("form.five_static_kind_checkboxes",
              [item["value"] for item in kind_info] == ["entity", "meme", "work", "chapter", "record"], kind_info)
    record_row = next((item for item in kind_info if item["value"] == "record"), {})
    ctx.check("form.record_checkbox_has_readable_label",
              "记录" in str(record_row.get("label")), record_row)
    ctx.check("copy.old_four_kind_claim_removed",
              "首版只辅助这四类静态记录" not in workspace_text
              and "成员动态/事件等不会借分类绕过时间与权限核验" not in workspace_text,
              workspace_text[:900])
    for phrase in ("静态五类", "成员动态", "话题", "精确", "手选引用", "明确时窗", "同群来源", "身份核验", "原话", "画像"):
        ctx.check("copy.explains_" + phrase, phrase in workspace_text, phrase)
    capability = _page_text(page, "#cls-capability")
    ctx.check("copy.capability_lists_record_and_timed_boundary",
              "record 通用记录" in capability and "成员动态" in capability and "话题" in capability
              and "手选引用" in capability and "明确时窗" in capability and "画像" in capability, capability)

    # 填写普通表单：名称、用途、record 复选（通过可点击标签）。
    page.fill("#cls-f-name", FORM_NAME)
    page.fill("#cls-f-definition", FORM_DEFINITION)
    page.click('label[for="cls-kind-record"]')
    ctx.check("form.record_checkbox_checked_by_label", page.is_checked("#cls-kind-record"), page.evaluate(
        "() => Array.from(document.querySelectorAll('#cls-editor-form input[name=\"kinds\"]:checked')).map(e=>e.value)"))

    # 按类型筛选：record 只列通用记录；再按名称选择 record A1 并添加。
    page.select_option("#cls-ref-include-kind", value="record")
    record_choices = _option_texts(page, "cls-ref-include-select")[1:]
    ctx.check("picker.record_filter_only_lists_records",
              bool(record_choices) and all(text.startswith("通用记录 · ") for text in record_choices),
              record_choices)
    _add_reference(ctx, "include", "record", fx.RECORD_A1_TITLE)
    include_text = _page_text(page, "#cls-ref-include-list")
    ctx.check("picker.include_record_row_is_readable",
              "通用记录" in include_text and fx.RECORD_A1_TITLE in include_text and "固定 v1" in include_text, include_text)
    ctx.check("picker.include_record_writes_exact_existing_ref",
              page.input_value("#cls-f-refs") == str(rec["a1"]) + ":1", page.input_value("#cls-f-refs"))

    # 切换到实体类型：名称选项不再包含记录标题，按名称添加 entity A2。
    page.select_option("#cls-ref-include-kind", value="entity")
    entity_choices = _option_texts(page, "cls-ref-include-select")[1:]
    ctx.check("picker.entity_filter_excludes_records",
              bool(entity_choices) and all(text.startswith("实体 · ") for text in entity_choices)
              and not any(fx.RECORD_A1_TITLE in text for text in entity_choices), entity_choices[:3])
    _add_reference(ctx, "include", "entity", fx.ENTITY_A2_NAME)
    lines = page.input_value("#cls-f-refs").splitlines()
    ctx.check("picker.include_add_accumulates_exact_refs",
              lines == [str(rec["a1"]) + ":1", str(ent["a2"]) + ":1"], lines)
    include_text = _page_text(page, "#cls-ref-include-list")
    ctx.check("picker.include_entity_row_readable",
              "实体" in include_text and fx.ENTITY_A2_NAME in include_text and "固定 v1" in include_text, include_text)

    # 先加入临时实体 A3 再从普通清单移除：只删该行，其他引用保留。
    _add_reference(ctx, "include", "entity", fx.ENTITY_A3_NAME)
    temp_row = page.locator("#cls-ref-include-list li").filter(has_text=fx.ENTITY_A3_NAME)
    ctx.require("picker.temp_row_present", "刚添加的实体 A3 未出现在直接纳入清单", temp_row.count() == 1, temp_row.count())
    temp_row.locator('button[data-cls-action="ref-remove"]').click()
    ctx.check("picker.remove_include_exact_row",
              page.input_value("#cls-f-refs").splitlines() == [str(rec["a1"]) + ":1", str(ent["a2"]) + ":1"]
              and fx.ENTITY_A3_NAME not in _page_text(page, "#cls-ref-include-list"),
              {"raw": page.input_value("#cls-f-refs"), "list": _page_text(page, "#cls-ref-include-list")})
    active_after_remove = ctx.active_info()
    ctx.check("picker.focus_remains_on_meaningful_control_after_remove",
              bool(active_after_remove) and str(active_after_remove.get("id", "")) != "",
              active_after_remove)

    # 排除项：按类型/名称选择 entity A4。
    page.select_option("#cls-ref-exclude-kind", value="entity")
    _add_reference(ctx, "exclude", "entity", fx.ENTITY_A4_NAME)
    exclude_text = _page_text(page, "#cls-ref-exclude-list")
    ctx.check("picker.exclude_row_readable",
              "实体" in exclude_text and fx.ENTITY_A4_NAME in exclude_text, exclude_text)
    ctx.check("picker.exclude_writes_exact_existing_id",
              page.input_value("#cls-f-exclude-ids") == str(ent["a4"]), page.input_value("#cls-f-exclude-ids"))

    ctx.overflow("classification-form-with-pickers")

    # 预览：真实 API 请求必须包含五种复选后的 record 以及准确纳入/排除项。
    preview_body = _preview_form(ctx)
    expected_definition = {
        "kinds": ["record"],
        "include_refs": [{"object_id": int(rec["a1"]), "version": 1}, {"object_id": int(ent["a2"]), "version": 1}],
        "exclude_ids": [int(ent["a4"])],
    }
    gm = preview_body["definition"]["match"]
    ctx.check("preview.payload_exact_record_kinds_and_refs",
              gm.get("kinds") == expected_definition["kinds"]
              and gm.get("include_refs") == expected_definition["include_refs"]
              and gm.get("exclude_ids") == expected_definition["exclude_ids"],
              {"kinds": gm.get("kinds"), "include_refs": gm.get("include_refs"), "exclude_ids": gm.get("exclude_ids")})
    ctx.check("preview.definition_name_matches_form", preview_body["definition"].get("name") == FORM_NAME,
              preview_body["definition"].get("name"))
    ctx.check("preview.success_card_visible_with_submit",
              not _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 1, _page_text(page, "#cls-preview-title"))

    # 编辑引用清单立即作废预览：移除排除项后旧凭据不可再提交。
    exclude_row = page.locator("#cls-ref-exclude-list li").filter(has_text=fx.ENTITY_A4_NAME)
    exclude_row.locator('button[data-cls-action="ref-remove"]').click()
    ctx.check("edit.remove_exclude_invalidates_preview",
              _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0
              and page.input_value("#cls-f-exclude-ids") == "",
              {"hidden": _preview_hidden(page), "submit_count": page.locator("#cls-preview-submit").count(),
               "raw_exclude": page.input_value("#cls-f-exclude-ids")})
    # 重新加入排除项并再次预览，载荷携带最新定义。
    _add_reference(ctx, "exclude", "entity", fx.ENTITY_A4_NAME)
    ctx.check("edit.readd_keeps_preview_invalid", _preview_hidden(page), _page_text(page, "#classification-workspace")[:300])
    preview_body2 = _preview_form(ctx)
    gm2 = preview_body2["definition"]["match"]
    ctx.check("preview.after_edit_uses_latest_exclude",
              gm2.get("exclude_ids") == [int(ent["a4"])]
              and gm2.get("include_refs") == expected_definition["include_refs"], gm2)

    # 人工确认并提交：只产生 pending 提案，正式记录不变。
    page.fill("#cls-review-positive", REVIEW_POSITIVE)
    page.fill("#cls-review-negative", REVIEW_NEGATIVE)
    page.check("#cls-review-confirm")
    ctx.check("submit.button_enabled_after_review", not page.is_disabled("#cls-preview-submit"),
              page.locator("#cls-submit-hint").inner_text())
    records_before = _rows(fixture["world_db"],
                           "SELECT id,status,version FROM objects WHERE object_type IN ('record','entity') ORDER BY id")
    proposals_before = _rows(fixture["world_db"], "SELECT * FROM proposals ORDER BY id")
    page.click("#cls-preview-submit")
    ctx.wait_until(
        lambda: len(_post_requests(ctx, "/api/views/classification_submit")) >= 1
        and "提案" in page.locator("#cls-notice").inner_text() and not page.locator("#cls-notice").is_hidden(),
        what="分类提案提交回执",
    )
    submit_body = _post_requests(ctx, "/api/views/classification_submit")[-1]["body"]
    sm = submit_body["definition"]["match"]
    ctx.check("submit.payload_exact_record_and_refs",
              sm.get("kinds") == ["record"] and sm.get("include_refs") == expected_definition["include_refs"]
              and sm.get("exclude_ids") == [int(ent["a4"])], sm)
    proposals_after = _rows(fixture["world_db"], "SELECT * FROM proposals ORDER BY id")
    before_by_id = {row["id"]: row for row in proposals_before}
    after_by_id = {row["id"]: row for row in proposals_after}
    added_proposals = [row for row in proposals_after if row["id"] not in before_by_id]
    ctx.check("submit.historical_proposals_unchanged",
              bool(proposals_before) and len(proposals_after) > len(proposals_before)
              and all(after_by_id.get(row_id) == row for row_id, row in before_by_id.items()),
              {"before_n": len(proposals_before), "after_n": len(proposals_after),
               "before_ids": sorted(before_by_id), "after_ids": sorted(after_by_id)})
    ctx.check("submit.creates_single_pending_proposal",
              len(proposals_after) == len(proposals_before) + 1 and len(added_proposals) == 1
              and added_proposals[0].get("action_type") == "publish_classification"
              and added_proposals[0].get("review_status") == "pending",
              {"before_n": len(proposals_before), "after_n": len(proposals_after),
               "added": [{key: row.get(key) for key in ("id", "action_type", "review_status")} for row in added_proposals],
               "publish_history": [{"id": row["id"], "action_type": row.get("action_type"),
                                     "review_status": row.get("review_status")} for row in proposals_before
                                    if row.get("action_type") == "publish_classification"]})
    payload = json.loads(added_proposals[0]["payload_json"]) if added_proposals else {}
    pm = (payload.get("definition") or {}).get("match") or {}
    ctx.check("submit.proposal_payload_matches_form",
              pm.get("kinds") == ["record"] and pm.get("include_refs") == expected_definition["include_refs"]
              and pm.get("exclude_ids") == [int(ent["a4"])], pm)
    records_after = _rows(fixture["world_db"],
                          "SELECT id,status,version FROM objects WHERE object_type IN ('record','entity') ORDER BY id")
    ctx.check("submit.official_objects_unchanged", records_before == records_after,
              {"before_n": len(records_before), "after_n": len(records_after)})
    ctx.check("submit.form_reset_lists_empty",
              page.input_value("#cls-f-name") == "" and page.input_value("#cls-f-refs") == ""
              and page.input_value("#cls-f-exclude-ids") == ""
              and fx.ENTITY_A2_NAME not in _page_text(page, "#cls-ref-include-list"),
              {"raw_refs": page.input_value("#cls-f-refs"), "list": _page_text(page, "#cls-ref-include-list")})
    ctx.check_clean_console()

def _scenario_catalog_failures_and_races(ctx, fixture: dict) -> None:
    page = ctx.page
    ent, rec = fixture["entities"], fixture["records"]
    acct_a, group_a, group_b = fixture["accounts"]["a"], fixture["groups"]["a"], fixture["groups"]["b"]
    control = {"fail": 1, "hold_room": None, "hold_left": 0, "held": []}

    def handler(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        if control["fail"] > 0:
            control["fail"] -= 1
            route.fulfill(status=503, content_type="application/json",
                          body=json.dumps({"error": "合成目录暂时不可用"}, ensure_ascii=False))
            return
        if (control["hold_left"] > 0 and control["hold_room"] is not None
                and body.get("room") == control["hold_room"] and body.get("account") == acct_a):
            control["hold_left"] -= 1
            control["held"].append({"route": route, "body": body})
            return
        route.continue_()

    def abort_held():
        while control["held"]:
            entry = control["held"].pop(0)
            try:
                entry["route"].abort()
            except Exception:
                pass

    def release_late(entry: dict, marker: str, fake_id: int) -> None:
        response = entry["route"].fetch()
        data = response.json()
        data["reference_options"] = [{
            "id": fake_id, "kind": "entity", "kind_label": "实体", "version": 1,
            "label": marker, "scope_id": data.get("group_scope_id"),
        }] + list(data.get("reference_options") or [])
        entry["route"].fulfill(response=response, body=json.dumps(data, ensure_ascii=False))

    page.route("**/api/records/catalog", handler)
    try:
        # ── 1. 对象目录请求失败：非阻塞、不丢手填入口、可重试、不越权 ─────
        _open_workspace(ctx, fx.GROUP_A_NAME)
        _require_ref_ui(ctx)
        ctx.wait_until(
            lambda: page.evaluate(
                "() => { const s=document.getElementById('cls-ref-catalog-status');"
                " return !!(s && /合成目录暂时不可用/.test(s.textContent)); }"
            ),
            what="对象目录失败提示",
        )
        status_text = _page_text(page, "#cls-ref-catalog-status")
        ctx.check("catalog.failure_is_inline_and_actionable",
                  "合成目录暂时不可用" in status_text and "高级" in status_text and "刷新列表" in status_text,
                  status_text)
        ctx.check("catalog.failure_does_not_global_fatal", page.locator("#cls-error").is_hidden(),
                  page.locator("#cls-error").inner_text() if page.locator("#cls-error").count() else "")
        ctx.check("catalog.failure_disables_picker_until_retry",
                  page.is_disabled("#cls-ref-include-select") and page.is_disabled("#cls-ref-include-add")
                  and page.is_disabled("#cls-ref-include-kind")
                  and len(_option_texts(page, "cls-ref-include-select")) <= 1,
                  _option_texts(page, "cls-ref-include-select"))
        catalog_requests = _post_requests(ctx, "/api/records/catalog")
        ctx.check("catalog.failure_request_uses_current_scope_only",
                  len(catalog_requests) == 1 and catalog_requests[0]["body"] == {"account": acct_a, "room": group_a},
                  [r["body"] for r in catalog_requests])

        # 失败时仍可用原有高级手填入口：手填准确引用并预览成功。
        page.fill("#cls-f-name", FAIL_FORM_NAME)
        page.fill("#cls-f-definition", FAIL_FORM_DEFINITION)
        page.click('label[for="cls-kind-record"]')
        page.locator("#cls-refs-advanced summary").click()
        manual_ref = str(ent["a2"]) + ":1"
        manual_exclude = str(ent["a3"])
        page.fill("#cls-f-refs", manual_ref)
        page.fill("#cls-f-exclude-ids", manual_exclude)
        manual_list = _page_text(page, "#cls-ref-include-list")
        ctx.check("catalog.failure_manual_list_keeps_values_without_claiming_visibility",
                  "固定 v1" in manual_list and "当前不可见" not in manual_list
                  and fx.ENTITY_A2_NAME not in manual_list,
                  manual_list)
        failed_manual_preview = _preview_form(ctx)
        mm = failed_manual_preview["definition"]["match"]
        ctx.check("catalog.failure_manual_preview_still_submits_exact_refs",
                  mm.get("include_refs") == [{"object_id": int(ent["a2"]), "version": 1}]
                  and mm.get("exclude_ids") == [int(ent["a3"])] and mm.get("kinds") == ["record"], mm)
        ctx.check("catalog.failure_preview_visible_before_retry", not _preview_hidden(page),
                  _page_text(page, "#cls-preview-title"))

        # 重试：点“刷新列表”只重新读取，不清空表单/可见预览，直到用户编辑。
        page.click("#cls-refresh-list")
        ctx.wait_until(
            lambda: page.evaluate(
                "() => { const s=document.getElementById('cls-ref-catalog-status');"
                " const k=document.getElementById('cls-ref-include-kind');"
                " return !!(s && s.textContent.includes('可选对象') && k && !k.disabled); }"
            ),
            what="重试后目录就绪",
        )
        retry_texts = _option_texts(page, "cls-ref-include-select")
        ctx.check("catalog.retry_recovers_options_in_current_scope",
                  "可选对象" in _page_text(page, "#cls-ref-catalog-status")
                  and any(fx.RECORD_A1_TITLE in t for t in retry_texts)
                  and any(fx.ENTITY_A2_NAME in t for t in retry_texts),
                  _page_text(page, "#cls-ref-catalog-status"))
        ctx.check("catalog.retry_keeps_form_and_visible_preview",
                  page.input_value("#cls-f-name") == FAIL_FORM_NAME and page.input_value("#cls-f-refs") == manual_ref
                  and page.input_value("#cls-f-exclude-ids") == manual_exclude and not _preview_hidden(page),
                  {"name": page.input_value("#cls-f-name"), "raw": page.input_value("#cls-f-refs"),
                   "hidden": _preview_hidden(page)})
        _add_reference(ctx, "include", "record", fx.RECORD_A1_TITLE)
        ctx.check("catalog.retry_picker_add_invalidates_preview",
                  _preview_hidden(page) and page.input_value("#cls-f-refs").splitlines()
                  == [manual_ref, str(rec["a1"]) + ":1"],
                  {"raw": page.input_value("#cls-f-refs"), "hidden": _preview_hidden(page)})
        abort_held()
        # ── 2. A→B→A：迟到的 A1 目录响应不得覆盖新的 A2 状态 ─────────────
        control["hold_room"], control["hold_left"] = group_a, 1
        ctx.goto("/views")
        _select_scope(ctx, fx.GROUP_A_NAME)
        page.click("#classification-toggle")
        ctx.wait_until(lambda: page.evaluate(
            "() => { const c=document.getElementById('cls-content'); return !!(c && !c.hidden); }"), what="重开后工作区")
        _require_ref_ui(ctx)
        ctx.wait_until(lambda: len(control["held"]) == 1, timeout=10, what="A 第一次目录请求被挂起")
        first_a = control["held"][0]
        ctx.check("race.held_a1_request_carries_scope_a",
                  first_a["body"] == {"account": acct_a, "room": group_a}, first_a["body"])
        ctx.check("race.a1_pending_keeps_loading_state",
                  page.evaluate(
                      "() => { const s=document.getElementById('cls-ref-catalog-status');"
                      " const k=document.getElementById('cls-ref-include-kind');"
                      " return !!(s && s.textContent.includes('正在读取') && k && k.disabled); }"
                  ),
                  _page_text(page, "#cls-ref-catalog-status"))

        # 切到 B：B 的目录请求直接返回，只显示 B 范围对象。
        control["hold_room"], control["hold_left"] = None, 0
        _select_scope(ctx, fx.GROUP_B_NAME)
        _workspace_for_group(ctx, fx.GROUP_B_NAME)
        b_texts = _option_texts(page, "cls-ref-include-select")
        b_join = " | ".join(b_texts)
        ctx.check("scope.b_only_current_group_options",
                  ENTITY_B1_NAME in b_join and ENTITY_B2_NAME in b_join and fx.RECORD_B1_TITLE in b_join
                  and fx.ENTITY_A1_NAME not in b_join and fx.ENTITY_A2_NAME not in b_join
                  and fx.RECORD_A1_TITLE not in b_join, b_texts)
        # 切回 A：A2 请求直接返回；随后释放被挂起的 A1 迟到响应（带旧标记和伪选项）。
        _select_scope(ctx, fx.GROUP_A_NAME)
        _workspace_for_group(ctx, fx.GROUP_A_NAME)
        a_before = _option_texts(page, "cls-ref-include-select")
        a_before_join = " | ".join(a_before)
        ctx.check("scope.a2_ready_with_only_group_a_options",
                  fx.ENTITY_A1_NAME in a_before_join and fx.RECORD_A1_TITLE in a_before_join
                  and ENTITY_B1_NAME not in a_before_join and ENTITY_B2_NAME not in a_before_join
                  and fx.RECORD_B1_TITLE not in a_before_join, a_before[:4])
        marker_a = "迟到旧A响应（不得显示）"
        release_late(first_a, marker_a, 999991)
        control["held"].remove(first_a)
        page.wait_for_timeout(450)
        a_after = _option_texts(page, "cls-ref-include-select")
        workspace_after = page.evaluate("() => document.getElementById('classification-workspace').textContent || ''")
        ctx.check("race.late_a1_response_does_not_pollute_a2",
                  a_after == a_before and marker_a not in workspace_after and marker_a not in " | ".join(a_after)
                  and page.evaluate("() => Array.from(document.getElementById('cls-ref-include-select').options).every(o => o.value !== '999991')"),
                  {"same": a_after == a_before, "marker_visible": marker_a in workspace_after, "first_options": a_after[:3]})
        ctx.check("race.a2_picker_remains_usable_after_late_a1",
                  not page.is_disabled("#cls-ref-include-kind") and not page.is_disabled("#cls-ref-include-select"),
                  _page_text(page, "#cls-ref-catalog-status"))
        # ── 3. 迟到的 B 目录响应在切回 A 后到达：不得把 B 对象带进 A ──────
        control["hold_room"], control["hold_left"] = group_b, 1
        _select_scope(ctx, fx.GROUP_B_NAME)
        ctx.wait_until(lambda: len(control["held"]) == 1, timeout=10, what="B 目录请求被挂起")
        held_b = control["held"][0]
        ctx.check("race.held_b_request_carries_scope_b",
                  held_b["body"] == {"account": acct_a, "room": group_b}, held_b["body"])
        control["hold_room"], control["hold_left"] = None, 0
        _select_scope(ctx, fx.GROUP_A_NAME)
        _workspace_for_group(ctx, fx.GROUP_A_NAME)
        a2_texts = _option_texts(page, "cls-ref-include-select")
        marker_b = "迟到旧B响应（不得显示）"
        release_late(held_b, marker_b, 999992)
        control["held"].remove(held_b)
        page.wait_for_timeout(450)
        a_final = _option_texts(page, "cls-ref-include-select")
        final_workspace = page.evaluate("() => document.getElementById('classification-workspace').textContent || ''")
        final_join = " | ".join(a_final)
        ctx.check("race.late_b_response_does_not_pollute_a",
                  marker_b not in final_workspace and marker_b not in final_join
                  and ENTITY_B1_NAME not in final_join and ENTITY_B2_NAME not in final_join
                  and fx.RECORD_B1_TITLE not in final_join
                  and page.evaluate("() => Array.from(document.getElementById('cls-ref-include-select').options).every(o => o.value !== '999992')"),
                  {"marker_visible": marker_b in final_workspace, "options": a_final[:4]})
        ctx.check("race.final_a_options_stay_current_scope",
                  a_final == a2_texts and fx.ENTITY_A1_NAME in final_join and fx.RECORD_A1_TITLE in final_join,
                  {"same_as_a2": a_final == a2_texts, "count": len(a_final)})

        # 全部目录请求都只带当前授权范围；没有请求过别账号/别群。
        bodies = [r["body"] for r in _post_requests(ctx, "/api/records/catalog")]
        rooms = {b.get("room") for b in bodies if isinstance(b, dict)}
        accounts = {b.get("account") for b in bodies if isinstance(b, dict)}
        ctx.check("race.all_catalog_requests_stayed_in_authorized_scopes",
                  accounts == {acct_a} and rooms <= {group_a, group_b} and group_a in rooms and group_b in rooms,
                  bodies)
        ctx.check_clean_console()
    finally:
        abort_held()

def _run_viewport_scenario(viewport_name: str, scenario, augment=None) -> None:
    _require_browser()
    with _ViewportEnv(viewport_name, augment=augment) as env:
        ctx = env.new_scenario("classification-controls-" + viewport_name)
        try:
            scenario(ctx, env.fixture)
        finally:
            env.close_scenario(ctx)


class ClassificationControlsBrowser(unittest.TestCase):
    maxDiff = None

    def test_desktop_form_picker_preview_copy(self):
        _run_viewport_scenario("desktop-1280x900", _scenario_form)

    def test_mobile_form_picker_preview_copy(self):
        _run_viewport_scenario("mobile-375x812", _scenario_form)

    def test_desktop_stale_unknown_hidden_and_advanced(self):
        _run_viewport_scenario("desktop-1280x900", _scenario_stale_and_advanced, augment=_seed_extra)

    def test_mobile_stale_unknown_hidden_and_advanced(self):
        _run_viewport_scenario("mobile-375x812", _scenario_stale_and_advanced, augment=_seed_extra)

    def test_desktop_catalog_failure_and_scope_races(self):
        _run_viewport_scenario("desktop-1280x900", _scenario_catalog_failures_and_races)

    def test_mobile_catalog_failure_and_scope_races(self):
        _run_viewport_scenario("mobile-375x812", _scenario_catalog_failures_and_races)



def _scenario_stale_and_advanced(ctx, fixture: dict) -> None:
    page = ctx.page
    ent = fixture["entities"]
    _open_workspace(ctx, fx.GROUP_A_NAME)
    _require_ref_ui(ctx)
    _wait_refs_ready(ctx)

    # ── 1. 修订正式分类：保留失效固定版本引用，不自动重绑 ──────────────
    card = page.locator("article.cls-class-card").filter(has_text=STALE_CLASS_NAME)
    ctx.require("stale.class_card_present", "未找到合成旧引用正式分类卡片", card.count() == 1, card.count())
    card.locator('button[data-cls-action="revise"]').click()
    ctx.wait_until(lambda: page.input_value("#cls-f-name") == STALE_CLASS_NAME
                   and "固定 v1" in _page_text(page, "#cls-ref-include-list"), what="旧引用正式分类已载入编辑器")
    ctx.check("stale.loaded_without_json_override", page.input_value("#cls-f-json").strip() == "",
              page.input_value("#cls-f-json")[:200])
    ctx.check("stale.raw_include_keeps_old_version", page.input_value("#cls-f-refs") == str(ent["a1"]) + ":1",
              page.input_value("#cls-f-refs"))
    stale_rows = _page_text(page, "#cls-ref-include-list")
    ctx.check("stale.row_warns_current_version_without_rebind",
              fx.ENTITY_A1_NAME in stale_rows and "固定 v1" in stale_rows and "当前可见版本 v2" in stale_rows
              and "未自动更换版本" in stale_rows, stale_rows)
    exclude_rows = _page_text(page, "#cls-ref-exclude-list")
    ctx.check("stale.exclude_kept_readable",
              fx.ENTITY_A4_NAME in exclude_rows and page.input_value("#cls-f-exclude-ids") == str(ent["a4"]), exclude_rows)
    # 目录已显示 a1 当前 v2，但表单未选中的 select 仍未改写原引用。
    page.select_option("#cls-ref-include-kind", value="entity")
    current_option = _option_value_by_text(page, "cls-ref-include-select", fx.ENTITY_A1_NAME)
    option_texts = _option_texts(page, "cls-ref-include-select")
    ctx.check("stale.catalog_offers_current_v2",
              current_option == str(ent["a1"]) and any(fx.ENTITY_A1_NAME in t and "（v2）" in t for t in option_texts),
              [t for t in option_texts if fx.ENTITY_A1_NAME in t])
    ctx.check("stale.textarea_still_old_after_catalog_ready", page.input_value("#cls-f-refs") == str(ent["a1"]) + ":1",
              page.input_value("#cls-f-refs"))

    preview_body = _preview_form(ctx)
    pm = preview_body["definition"]["match"]
    ctx.check("stale.preview_payload_keeps_old_version",
              pm.get("include_refs") == [{"object_id": int(ent["a1"]), "version": 1}]
              and pm.get("exclude_ids") == [int(ent["a4"])], pm)
    preview_text = _page_text(page, "#cls-preview-card")
    ctx.check("stale.preview_marks_stale_refs", "失效手选引用" in preview_text and "需要重新核对" in preview_text,
              preview_text[:700])

    # 移除旧引用 -> 预览作废；再按名称显式重选，才绑定当前 v2。
    page.locator("#cls-ref-include-list li").filter(has_text=fx.ENTITY_A1_NAME).locator('button[data-cls-action="ref-remove"]').click()
    ctx.check("stale.remove_old_ref_clears_textarea_and_preview",
              page.input_value("#cls-f-refs") == "" and _preview_hidden(page),
              {"raw": page.input_value("#cls-f-refs"), "hidden": _preview_hidden(page)})
    _add_reference(ctx, "include", "entity", fx.ENTITY_A1_NAME)
    ctx.check("stale.explicit_readd_binds_current_v2",
              page.input_value("#cls-f-refs") == str(ent["a1"]) + ":2"
              and "固定 v2" in _page_text(page, "#cls-ref-include-list")
              and "当前可见版本" not in _page_text(page, "#cls-ref-include-list"),
              {"raw": page.input_value("#cls-f-refs"), "list": _page_text(page, "#cls-ref-include-list")})
    preview_body2 = _preview_form(ctx)
    ctx.check("stale.preview_after_explicit_readd_uses_v2",
              preview_body2["definition"]["match"].get("include_refs") == [{"object_id": int(ent["a1"]), "version": 2}],
              preview_body2["definition"]["match"].get("include_refs"))
    ctx.check("stale.preview_no_longer_stale", "需要重新核对" not in _page_text(page, "#cls-preview-card"),
              _page_text(page, "#cls-preview-card")[:500])

    # ── 2. 载入含未知字段和附加引用字段的草案：高级 JSON 保留一切 ────────
    unknown_card = page.locator("article.cls-draft-card").filter(has_text=UNKNOWN_DRAFT_NAME)
    ctx.require("draft.unknown_card_present", "未找到未知字段草案卡片", unknown_card.count() == 1, unknown_card.count())
    unknown_card.locator('button[data-cls-action="draft-load"]').click()
    ctx.wait_until(lambda: page.input_value("#cls-f-name") == UNKNOWN_DRAFT_NAME, what="未知字段草案已载入")
    info = page.evaluate(
        "() => { const ta=document.getElementById('cls-f-json'); let raw=null; try{raw=JSON.parse(ta.value);}catch(e){}"
        " const adv=document.getElementById('cls-advanced'); const hint=document.getElementById('cls-ref-override-hint');"
        " return {raw:raw, open:!!(adv&&adv.open), hint: hint ? {hidden:hint.hidden,text:hint.textContent} : null,"
        " list: (document.getElementById('cls-ref-include-list')||{}).innerText||'',"
        " status: (document.getElementById('cls-ref-catalog-status')||{}).innerText||''}; }"
    )
    raw = info.get("raw") or {}
    ctx.check("unknown.advanced_json_loaded_and_open", raw.get("name") == UNKNOWN_DRAFT_NAME and info.get("open") is True, info)
    ctx.check("unknown.future_fields_preserved_on_load",
              raw.get("future_extension") == {"keep": True, "note": "保留我"}
              and (raw.get("match") or {}).get("x_extra") == "keep"
              and (raw.get("match") or {}).get("kinds") == ["member"]
              and (raw.get("match") or {}).get("include_refs") == [{"object_id": int(ent["a1"]), "version": 1, "kind": "object_ref"}],
              raw)
    ctx.check("unknown.override_hint_visible",
              bool(info.get("hint")) and not info["hint"]["hidden"] and "JSON" in info["hint"]["text"], info.get("hint"))
    ctx.check("unknown.stale_ref_visible_from_override",
              fx.ENTITY_A1_NAME in str(info.get("list")) and "固定 v1" in str(info.get("list"))
              and "当前可见版本 v2" in str(info.get("list")) and "未自动更换版本" in str(info.get("list")),
              info.get("list"))
    ctx.check("unknown.additional_ref_field_noted", "附加字段" in str(info.get("list")), info.get("list"))

    # 高级 JSON 有效时，普通按名称选择也应写入 JSON，并保留全部未知/附加字段。
    _add_reference(ctx, "include", "entity", fx.ENTITY_A2_NAME)
    info2 = page.evaluate(
        "() => { let raw=null; try{raw=JSON.parse(document.getElementById('cls-f-json').value);}catch(e){}"
        " return {raw:raw, list:(document.getElementById('cls-ref-include-list')||{}).innerText||''}; }"
    )
    raw2 = info2.get("raw") or {}
    refs2 = (raw2.get("match") or {}).get("include_refs") or []
    ctx.check("unknown.picker_add_updates_json_and_preserves_fields",
              raw2.get("future_extension") == {"keep": True, "note": "保留我"}
              and (raw2.get("match") or {}).get("x_extra") == "keep"
              and (raw2.get("match") or {}).get("kinds") == ["member"]
              and len(refs2) == 2
              and refs2[0] == {"object_id": int(ent["a1"]), "version": 1, "kind": "object_ref"}
              and refs2[1] == {"object_id": int(ent["a2"]), "version": 1}, raw2)
    ctx.check("unknown.picker_add_list_updates", fx.ENTITY_A2_NAME in str(info2.get("list")), info2.get("list"))

    # 移除旧引用（仍固定 v1）同样只改引用，不丢未知字段。
    old_row = page.locator("#cls-ref-include-list li").filter(has_text=fx.ENTITY_A1_NAME)
    ctx.require("unknown.old_ref_row_present", "高级 JSON 模式下列表未显示旧引用行", old_row.count() == 1, old_row.count())
    old_row.locator('button[data-cls-action="ref-remove"]').click()
    info3 = page.evaluate(
        "() => { let raw=null; try{raw=JSON.parse(document.getElementById('cls-f-json').value);}catch(e){}"
        " return {raw:raw, list:(document.getElementById('cls-ref-include-list')||{}).innerText||''}; }"
    )
    raw3 = info3.get("raw") or {}
    ctx.check("unknown.picker_remove_updates_json_and_preserves_fields",
              raw3.get("future_extension") == {"keep": True, "note": "保留我"}
              and (raw3.get("match") or {}).get("x_extra") == "keep"
              and (raw3.get("match") or {}).get("include_refs") == [{"object_id": int(ent["a2"]), "version": 1}],
              raw3)
    ctx.check("unknown.old_ref_gone_from_list",
              fx.ENTITY_A1_NAME not in str(info3.get("list")) and fx.ENTITY_A2_NAME in str(info3.get("list")),
              info3.get("list"))

    # ── 3. 跨群不可见引用：保留原值且不泄露他群名称 ────────────────────
    hidden_card = page.locator("article.cls-draft-card").filter(has_text=HIDDEN_DRAFT_NAME)
    ctx.require("draft.hidden_card_present", "未找到跨群隐藏引用草案卡片", hidden_card.count() == 1, hidden_card.count())

    # 跨群隐藏引用：普通清单只显示“当前不可见”占位与原编号/版本，不显示他群真名。
    hidden_card.locator('button[data-cls-action="draft-load"]').click()
    ctx.wait_until(
        lambda: page.input_value("#cls-f-name") == HIDDEN_DRAFT_NAME
        and "原引用（当前不可见）" in _page_text(page, "#cls-ref-include-list")
        and "原排除项（当前不可见）" in _page_text(page, "#cls-ref-exclude-list"),
        what="跨群隐藏引用草案已载入且当前范围目录已刷新",
    )
    hidden_include_text = _page_text(page, "#cls-ref-include-list")
    hidden_exclude_text = _page_text(page, "#cls-ref-exclude-list")
    hidden_real_name = str(_rows(
        fixture["world_db"], "SELECT canonical_name FROM entities WHERE object_id=?", (int(ent["b1"]),),
    )[0]["canonical_name"])
    ctx.check("hidden.raw_refs_keep_original_ids_and_version",
              bool(hidden_real_name)
              and page.input_value("#cls-f-refs") == str(ent["b1"]) + ":1"
              and page.input_value("#cls-f-exclude-ids") == str(ent["b1"]),
              {"real_name": hidden_real_name, "raw_include": page.input_value("#cls-f-refs"),
               "raw_exclude": page.input_value("#cls-f-exclude-ids")})
    ctx.check("hidden.invisible_rows_use_placeholders_without_name",
              "原引用（当前不可见）" in hidden_include_text and "固定 v1" in hidden_include_text
              and "保留原值" in hidden_include_text and "未更换版本" in hidden_include_text
              and "原排除项（当前不可见）" in hidden_exclude_text and "已保留原值" in hidden_exclude_text
              and hidden_real_name not in hidden_include_text and hidden_real_name not in hidden_exclude_text,
              {"include": hidden_include_text, "exclude": hidden_exclude_text})
    leak_scan = page.evaluate(
        "() => { const root=document.getElementById('classification-workspace'); const attrs=[];"
        " for (const el of root.querySelectorAll('*')) { for (const a of ['aria-label','title','placeholder']) {"
        " const v=el.getAttribute(a); if (v) attrs.push(v); } }"
        " const opts=id => Array.from(document.getElementById(id).options).map(o => o.textContent).join(' | ');"
        " return {workspace: root.innerText || '', content: root.textContent || '', attrs: attrs.join(' | '),"
        " body: document.body.innerText || '', bodyContent: document.body.textContent || '',"
        " includeOptions: opts('cls-ref-include-select'), excludeOptions: opts('cls-ref-exclude-select')}; }"
    )
    ctx.check("hidden.real_name_not_leaked_on_page_or_options",
              all(hidden_real_name not in str(value) for value in leak_scan.values()), leak_scan)

    # 预览也只携带原编号与版本；失效提示不得带出他群名称。
    hidden_preview = _preview_form(ctx)
    hm = hidden_preview["definition"]["match"]
    ctx.check("hidden.preview_payload_keeps_original_refs",
              hm.get("include_refs") == [{"object_id": int(ent["b1"]), "version": 1}]
              and hm.get("exclude_ids") == [int(ent["b1"])], hm)
    hidden_preview_text = _page_text(page, "#cls-preview-card")
    hidden_body_after_preview = page.evaluate(
        "() => (document.body.innerText || '') + ' ' + (document.body.textContent || '')"
    )
    ctx.check("hidden.preview_flags_invisible_ref_without_leaking_name",
              "失效手选引用" in hidden_preview_text and "对象不存在或当前不可见" in hidden_preview_text
              and hidden_real_name not in hidden_preview_text and hidden_real_name not in hidden_body_after_preview,
              hidden_preview_text[:800])

    # ── 4. 高级输入非法：就地报错，不发送预览请求，保留全部输入，旧预览失效 ──
    retained = {
        "name": page.input_value("#cls-f-name"),
        "definition": page.input_value("#cls-f-definition"),
        "refs": page.input_value("#cls-f-refs"),
        "exclude_ids": page.input_value("#cls-f-exclude-ids"),
    }
    preview_count_before_invalid = _preview_count(ctx)
    submit_count_before_invalid = len(_post_requests(ctx, "/api/views/classification_submit"))
    if not page.evaluate("() => { const d=document.getElementById('cls-advanced'); return !!(d && d.open); }"):
        page.locator("#cls-advanced summary").click()
    ctx.wait_until(
        lambda: page.evaluate("() => { const d=document.getElementById('cls-advanced'); return !!(d && d.open); }"),
        what="高级 JSON 覆盖区已展开",
    )
    bad_json = '{\n  "name": "语法错误草案",\n  "match": {\n'
    page.fill("#cls-f-json", bad_json)
    ctx.check("advanced_invalid.edit_invalidates_prior_preview",
              _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0,
              {"hidden": _preview_hidden(page), "submit_count": page.locator("#cls-preview-submit").count()})
    page.click("#cls-publish-preview")
    ctx.wait_until(
        lambda: not page.locator("#cls-form-error").is_hidden()
        and "高级 JSON 解析失败" in page.locator("#cls-form-error").inner_text(),
        what="高级 JSON 语法错误就地提示",
    )
    page.wait_for_timeout(350)
    malformed_error = page.locator("#cls-form-error").inner_text()
    malformed_inputs = {
        "name": page.input_value("#cls-f-name"),
        "definition": page.input_value("#cls-f-definition"),
        "refs": page.input_value("#cls-f-refs"),
        "exclude_ids": page.input_value("#cls-f-exclude-ids"),
    }
    ctx.check("advanced_invalid.malformed_json_sends_no_preview_and_keeps_input",
              _preview_count(ctx) == preview_count_before_invalid
              and len(_post_requests(ctx, "/api/views/classification_submit")) == submit_count_before_invalid
              and _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0
              and page.input_value("#cls-f-json") == bad_json
              and "保留全部输入" in malformed_error
              and page.evaluate("() => { const d=document.getElementById('cls-advanced'); return !!(d && d.open); }"),
              {"preview_requests": _preview_count(ctx), "form_error": malformed_error,
               "json": page.input_value("#cls-f-json"), "hidden": _preview_hidden(page)})
    ctx.check("advanced_invalid.malformed_json_keeps_other_form_inputs",
              malformed_inputs == retained and malformed_inputs["name"] == HIDDEN_DRAFT_NAME,
              {"retained": retained, "after": malformed_inputs})

    non_object_json = '["不是完整的分类定义"]'
    page.fill("#cls-f-json", non_object_json)
    page.click("#cls-publish-preview")
    ctx.wait_until(
        lambda: not page.locator("#cls-form-error").is_hidden()
        and "高级 JSON 必须是完整的分类定义对象" in page.locator("#cls-form-error").inner_text(),
        what="高级 JSON 非对象定义就地提示",
    )
    page.wait_for_timeout(350)
    non_object_error = page.locator("#cls-form-error").inner_text()
    non_object_inputs = {
        "name": page.input_value("#cls-f-name"),
        "definition": page.input_value("#cls-f-definition"),
        "refs": page.input_value("#cls-f-refs"),
        "exclude_ids": page.input_value("#cls-f-exclude-ids"),
    }
    ctx.check("advanced_invalid.non_object_json_sends_no_preview_and_keeps_input",
              _preview_count(ctx) == preview_count_before_invalid
              and len(_post_requests(ctx, "/api/views/classification_submit")) == submit_count_before_invalid
              and _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0
              and page.input_value("#cls-f-json") == non_object_json
              and "保留全部输入" in non_object_error
              and "不能是数组、字符串、数字或 null" in non_object_error,
              {"preview_requests": _preview_count(ctx), "form_error": non_object_error,
               "json": page.input_value("#cls-f-json"), "hidden": _preview_hidden(page)})
    ctx.check("advanced_invalid.non_object_json_keeps_other_form_inputs",
              non_object_inputs == retained,
              {"retained": retained, "after": non_object_inputs})

    # 清空高级 JSON 回到手填高级入口：非法手选引用行/排除编号同样不得发送预览。
    page.fill("#cls-f-json", "")
    if not page.evaluate("() => { const d=document.getElementById('cls-refs-advanced'); return !!(d && d.open); }"):
        page.locator("#cls-refs-advanced summary").click()
    ctx.wait_until(
        lambda: page.evaluate("() => { const d=document.getElementById('cls-refs-advanced'); return !!(d && d.open); }"),
        what="手填引用高级入口已展开",
    )
    bad_refs_text = str(ent["b1"]) + ":1\n这不是有效的引用行"
    page.fill("#cls-f-refs", bad_refs_text)
    page.click("#cls-publish-preview")
    ctx.wait_until(
        lambda: not page.locator("#cls-form-error").is_hidden()
        and "手选引用第 2 行格式应为 object_id:version" in page.locator("#cls-form-error").inner_text(),
        what="手填引用格式错误就地提示",
    )
    page.wait_for_timeout(350)
    bad_refs_error = page.locator("#cls-form-error").inner_text()
    ctx.check("advanced_invalid.bad_manual_ref_sends_no_preview_and_keeps_input",
              _preview_count(ctx) == preview_count_before_invalid
              and len(_post_requests(ctx, "/api/views/classification_submit")) == submit_count_before_invalid
              and _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0
              and page.input_value("#cls-f-refs") == bad_refs_text
              and page.input_value("#cls-f-name") == retained["name"]
              and page.input_value("#cls-f-definition") == retained["definition"]
              and page.input_value("#cls-f-exclude-ids") == retained["exclude_ids"]
              and page.input_value("#cls-f-json") == ""
              and "已保留全部输入" in bad_refs_error,
              {"preview_requests": _preview_count(ctx), "form_error": bad_refs_error,
               "raw_include": page.input_value("#cls-f-refs"), "hidden": _preview_hidden(page)})

    page.fill("#cls-f-refs", retained["refs"])
    bad_exclude_text = retained["exclude_ids"] + ", 不是编号"
    page.fill("#cls-f-exclude-ids", bad_exclude_text)
    page.click("#cls-publish-preview")
    ctx.wait_until(
        lambda: not page.locator("#cls-form-error").is_hidden()
        and "不是正整数" in page.locator("#cls-form-error").inner_text(),
        what="手填排除编号格式错误就地提示",
    )
    page.wait_for_timeout(350)
    bad_exclude_error = page.locator("#cls-form-error").inner_text()
    ctx.check("advanced_invalid.bad_manual_exclude_sends_no_preview_and_keeps_input",
              _preview_count(ctx) == preview_count_before_invalid
              and len(_post_requests(ctx, "/api/views/classification_submit")) == submit_count_before_invalid
              and _preview_hidden(page) and page.locator("#cls-preview-submit").count() == 0
              and page.input_value("#cls-f-refs") == retained["refs"]
              and page.input_value("#cls-f-exclude-ids") == bad_exclude_text
              and page.input_value("#cls-f-name") == retained["name"]
              and page.input_value("#cls-f-definition") == retained["definition"]
              and page.input_value("#cls-f-json") == ""
              and "已保留全部输入" in bad_exclude_error,
              {"preview_requests": _preview_count(ctx), "form_error": bad_exclude_error,
               "raw_exclude": page.input_value("#cls-f-exclude-ids"), "hidden": _preview_hidden(page)})

    # 控制台零未捕获错误；临时浏览器/profile、回环服务与临时根目录由 _ViewportEnv.__exit__ 核验并关闭。
    ctx.check_clean_console()


if __name__ == "__main__":
    unittest.main(verbosity=2)
