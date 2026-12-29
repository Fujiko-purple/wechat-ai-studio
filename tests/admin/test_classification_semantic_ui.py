"""Opt-in, isolated Chromium tests for semantic revisions and explicit class references."""

from contextlib import closing
from pathlib import Path
import unittest

import test_classification_controls as ui

TITLE = "发布前检查"
RENAME = "上线准备与交接"


def _seed(fixture):
    from wxbot_studio.ontology import repo, semantic_membership

    gid, account, room = fixture["global_scope_id"], fixture["accounts"]["a"], fixture["groups"]["a"]
    scope = ui.fx.resolve_scope_set(gid, account, room)
    with closing(ui.storage_db.connect(Path(fixture["world_db"]))) as world:
        rows, refs = [], []
        for key, verdict, why in (
            ("a1", "include", "列出上线前需要核对的交接事项。"),
            ("a2", "include", "回滚演练是上线前的检查环节。"),
            ("a3", "exclude", "关注上线后的灰度观测。"),
            ("a4", "defer", "还需确认排期是否包括上线检查。"),
        ):
            obj = repo.get_object(world, fixture["entities"][key], scope)
            ref = dict(object_id=obj["id"], version=obj["version"])
            row = semantic_membership.locate(obj, obj["summary"], "summary")
            rows.append(dict(**ref, verdict=verdict, reason=why, **row))
            if verdict == "include":
                refs.append(ref)
        definition = dict(
            schema_version=1, name=TITLE, aliases=["发布检查"], definition="核对上线前的交接事项与回滚准备。",
            include_when="上线之前要做的准备", exclude_when="上线后才进行的观测",
            positive_examples=["上线前需要确认什么？"], negative_examples=["灰度数据怎么样？"],
            retrieval_terms=["上线", "交接"], match={"include_refs": refs}, semantic={"decisions": rows},
            connections=[dict(class_id=fixture["classes"]["a1"], version=1, predicate="细分自",
                              reason="聚焦发布前准备，交接分类还包含实际回滚过程。")],
        )
        fixture["decision_id"] = ui.fx._publish_class(world, gid, account, room, definition, "核对发布准备")
        fixture["definition"] = definition


def _bump(fixture, cid):
    gid, account, room = fixture["global_scope_id"], fixture["accounts"]["a"], fixture["groups"]["a"]
    scope = ui.fx.resolve_scope_set(gid, account, room)
    with closing(ui.storage_db.connect(Path(fixture["world_db"]))) as world:
        classes = ui.fx.classes
        item = next(c for c in classes.list_classes(world, account, room) if c["class_id"] == cid)
        params = dict(account_scope_id=account, group_scope_id=room,
                      definition=dict(item["definition"], definition="补充版本变化核对"),
                      target_class_id=cid, expected_head=item["head_version"])
        view = classes.publication_preview(world, scope, **params)
        submitted = classes.submit_publish(
            world, scope, **params, preview_token=view["preview_token"], rationale="重新核对",
            review=dict(confirmed=True, positive_example="如何发布？", negative_example="其他安排？"),
            actor_id="fixture",
        )
        ui.fx._approve(world, gid, submitted["proposal_id"], account, room)


def _revise(page, cid):
    page.click(f'[data-class-card="{cid}"] [data-cls-action="revise"]')


def _exercise(ctx, fixture, capture=None):
    page, cls = ctx.page, fixture["classes"]
    ui._open_workspace(ctx, ui.fx.GROUP_A_NAME)
    ui._wait_refs_ready(ctx)
    _revise(page, fixture["decision_id"])
    assert page.input_value("#cls-f-json") == ""
    assert page.locator("#cls-ref-area").is_hidden() and page.locator("#cls-kind-entity").is_hidden()
    assert page.locator("#cls-decisions li").count() == 4
    assert "知识管家" in page.inner_text("#cls-decisions")
    page.fill("#cls-f-name", RENAME)
    options = page.inner_text("#cls-link-0-target")
    assert ui.fx.CLASS_A1_NAME in options and ui.fx.CLASS_A2_NAME in options
    assert ui.fx.CLASS_B1_NAME not in options and TITLE not in options
    page.click('[data-cls-action="link-add"]')
    assert ui.fx.CLASS_A1_NAME not in page.inner_text("#cls-link-1-target")
    page.select_option("#cls-link-1-target", value=f"{cls['a2']}:1")
    page.fill("#cls-link-1-predicate", "先于")
    page.fill("#cls-link-1-reason", "准备事项应在开始灰度观察前确认。")
    ctx.overflow("semantic-revision")
    if capture:
        capture(page, "edit", "#cls-decisions")
    preview = ui._preview_form(ctx)
    definition = preview["definition"]
    assert definition["semantic"] == fixture["definition"]["semantic"]
    assert definition["match"]["include_refs"] == fixture["definition"]["match"]["include_refs"]
    assert definition["name"] == RENAME and len(definition["connections"]) == 2
    assert page.locator("#cls-preview-card .ce-decisions blockquote").count() == 4
    assert page.locator("#cls-preview-card .ce-association").count() == 2
    assert page.is_disabled("#cls-preview-submit")
    if capture:
        capture(page, "preview", "#cls-preview-card .ce-decisions")
    page.fill("#cls-link-0-predicate", "包含于")
    assert ui._preview_hidden(page)
    page.click('[data-link-index="1"] [data-cls-action="link-remove"]')
    payload = ui._preview_form(ctx)
    assert payload["definition"]["connections"] == [dict(fixture["definition"]["connections"][0], predicate="包含于")]
    page.fill("#cls-review-positive", ui.REVIEW_POSITIVE)
    page.fill("#cls-review-negative", ui.REVIEW_NEGATIVE)
    assert page.is_disabled("#cls-preview-submit")
    pending_sql = "SELECT id FROM proposals WHERE review_status='pending' AND action_type='publish_classification'"
    original_pending = ui._rows(fixture["world_db"], pending_sql)
    page.check("#cls-review-confirm")
    page.click("#cls-preview-submit")
    ctx.wait_until(lambda: bool(ui._post_requests(ctx, "/api/views/classification_submit"))
                   and "提案" in page.inner_text("#cls-notice"), what="确认后只写待审核提案")
    sent = ui._post_requests(ctx, "/api/views/classification_submit")[-1]["body"]
    assert sent["definition"] == payload["definition"]
    pending = ui._rows(fixture["world_db"], pending_sql)
    assert len(pending) == len(original_pending) + 1
    ui._select_scope(ctx, ui.fx.GROUP_B_NAME)
    ui._workspace_for_group(ctx, ui.fx.GROUP_B_NAME)
    assert TITLE not in page.inner_text("#classification-workspace")
    assert not page.input_value("#cls-f-name") and page.locator("#cls-links .ce-row").count() == 0
    assert page.locator("#cls-decisions").is_hidden()
    assert page.is_visible("#cls-kind-entity")


def _stale(ctx, fixture):
    page, cls = ctx.page, fixture["classes"]
    ui._open_workspace(ctx, ui.fx.GROUP_A_NAME)
    ui._wait_refs_ready(ctx)
    _revise(page, fixture["decision_id"])
    page.fill("#cls-f-name", RENAME)
    _bump(fixture, cls["a1"])
    page.click("#cls-refresh-list")
    page.wait_for_selector("#cls-links .cls-warning")
    assert page.input_value("#cls-link-0-target") == f"{cls['a1']}:1"
    before = ui._preview_count(ctx)
    page.click("#cls-publish-preview")
    assert ui._preview_count(ctx) == before and "失效" in page.inner_text("#cls-form-error")
    page.select_option("#cls-link-0-target", value=f"{cls['a1']}:2")
    assert ui._preview_form(ctx)["definition"]["connections"][0]["version"] == 2
    _revise(page, cls["a2"])
    assert page.is_hidden("#cls-decisions") and page.is_visible("#cls-kind-entity")
    page.click('[data-cls-action="link-add"]')
    page.select_option("#cls-link-0-target", value=f"{cls['a1']}:2")
    page.fill("#cls-link-0-predicate", "参考")
    page.fill("#cls-link-0-reason", "观察前参考发布准备。")
    assert ui._preview_form(ctx)["definition"]["connections"][0]["class_id"] == cls["a1"]
    _bump(fixture, cls["a2"])
    page.click("#cls-refresh-list")
    ctx.wait_until(lambda: page.is_enabled("#cls-publish-preview") and ui._preview_hidden(page),
                   what="分类改版后清除旧确认")
    page.click("#cls-publish-preview")
    assert "当前分类已变化" in page.inner_text("#cls-form-error")


class SemanticClassificationBrowser(unittest.TestCase):
    def test_desktop(self):
        ui._run_viewport_scenario("desktop-1280x900", _exercise, augment=_seed)

    def test_mobile(self):
        ui._run_viewport_scenario("mobile-375x812", _exercise, augment=_seed)

    def test_stale_and_rule_based(self):
        ui._run_viewport_scenario("desktop-1280x900", _stale, augment=_seed)


if __name__ == "__main__":
    unittest.main()
