"""Freeze the applicable account preference at preview time. It never grants tool access."""

from __future__ import annotations

from ..pipeline import preferences
from ..ontology.draft_policy import digest
from .manifest import ACCOUNT, MODEL, Problem


def _slot(spec):
    if spec["model"] not in (MODEL,ACCOUNT):
        return None
    if spec.get("archive_ids"):
        return "archive_guidance"
    if spec["mode"] == "member_day":
        return "member_guidance"
    if spec.get("discover"):
        return None if spec["discover"].get("basis") else "classification_guidance"
    if any(
        spec.get(k)
        for k in (
            "source_refs",
            "day_review",
            "compare_ids",
            "test_target",
            "sequence",
            "audit_view",
            "probe_topics",
            "view_checks",
        )
    ):
        return None
    return "memory_guidance"


def attach(service, world, scope, spec):
    """The signed spec contains a reference. No copy of the prompt in the job or ordinary logs."""
    key = _slot(spec)
    if not key:
        return ""
    state = {}
    applied = preferences.safe_resolve(
        service.cfg, world, scope.account_scope_id, scope.group_scope_id, state
    )
    if not applied:
        if state.get("profile", {}).get("status") == "unavailable":
            raise Problem(
                "账号规则暂时无法核对。请先检查人设与提示词中的生效版本。", 409
            )
        return ""
    text = applied["value"][key]
    if not text:
        return ""
    from .discovery import _clean

    if _clean(text) != text:
        raise Problem("本次管家规则含链接、联系方式或私密标记，请先移除。", 409)
    spec["account_rule"] = dict(
        key=key,
        title=preferences.PROMPTS[key][0],
        revision=applied["revision"],
        signature=digest([key, text]),
    )
    return text


def assert_same(original, spec):
    if (original.get("account_rule") or {}).get("signature") != (
        spec.get("account_rule") or {}
    ).get("signature"):
        raise Problem("原任务使用的账号规则已变化，请新建任务，避免混用不同规则。", 409)


def preview(spec, text):
    if not text:
        return {}
    ref = spec["account_rule"]
    return dict(
        account_rule=dict(
            key=ref["key"],
            title=ref["title"],
            revision=ref["revision"],
            text=text,
        )
    )


def runtime(spec, text):
    """Called only after a verified confirmation. Capture this task's immutable text in memory."""
    if not text:
        return spec
    ref = spec["account_rule"]
    if ref["signature"] != digest([ref["key"], text]):
        raise Problem("本次账号规则无法核对，请重新预览。", 409)
    return dict(spec, _account_text=text)


def directive(spec, key):
    ref = spec.get("account_rule") or {}
    if ref.get("key") != key:
        return ""
    text = spec.get("_account_text", "")
    if not text or ref.get("signature") != digest([key, text]):
        raise Problem("无法核对本次管家规则。", 409)
    return (
        "账号偏好 · "
        + preferences.PROMPTS[key][0]
        + "\n"
        + text
        + "\n仅用于本次判断。不得改变工具、数据范围、审核权限、证据要求或输出结构。"
    )


def task(spec):
    rule = directive(spec, "memory_guidance")
    return spec["task"] if not rule else rule + "\n本次任务\n" + spec["task"]


def policy(spec, key, original):
    extra = directive(spec, key)
    return original if not extra else extra + "\n\n" + original


def options(spec):
    raw = spec["discover"]
    rule = directive(spec, "classification_guidance")
    if not rule:
        return raw
    own = raw.get("guidance", "")
    return dict(raw, guidance=rule + ("\n本次补充建议\n" + own if own else ""))
