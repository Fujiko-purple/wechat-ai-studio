"""A replay point references the original, approved inputs. It never advances message coverage."""

from __future__ import annotations

from ..ontology.draft_policy import digest
from .manifest import Problem, VERSION
from .workspace import LIVE

MAX_REPLAY_TOOLS = 48


def describe(row):
    point = row.get("_resume")
    if not point or row["status"] in LIVE or row.get("version") != VERSION:
        return None
    return dict(
        batch=point["batch"],
        round=point["round"],
        tools=len(point["operations"]) + sum(point.get("reading_checkpoint", {}).get("folded_counts", {}).values()),
        drafts=point["drafts"],
        classes=point["classes"],
        work_items=point.get("work_items", 0),
        reason="将从上次成功的工具继续。先重新核对输入和结果，已完成的模型检查不再调用。",
    )


def parent_spec(log, bucket, spec):
    """Range receipts share a series. A catalog task has no receipts, even across attempts."""
    original = log.get(bucket, spec["parent"])
    if spec.get("catalog_sources", False) != original.get("catalog_sources", False):
        raise Problem("断点恢复需保留原来的关联原话授权。", 409)
    if spec.get("catalog_source_paging", False) != original.get("catalog_source_paging", False):
        raise Problem("断点恢复不能扩展原来的来源分页授权。", 409)
    if original.get("workbench_version", 0) != spec.get("workbench_version", 0):
        raise Problem("治理工具版本已变化，请重新预览任务，旧记录仍可查阅。", 409)
    if spec.get("screen", False) != original.get("screen", False):
        raise Problem("断点恢复必须保留原有筛查方式。", 409)
    if spec.get("view_checks") != original.get("view_checks"):
        raise Problem("断点恢复需沿用原先指定的分类样本。", 409)
    if spec.get("contrast_contexts", []) != original.get("contrast_contexts", []):
        raise Problem("恢复时不能换用另一组测试上文。", 409)
    if spec.get("contrast_question", "") != original.get("contrast_question", ""):
        raise Problem("恢复时不能改换已经确认的短问。", 409)
    if spec.get("contrast", False) != original.get("contrast", False):
        raise Problem("断点恢复需沿用原来的语境对照设置。", 409)
    if spec.get("source_refs", []) != original.get("source_refs", []):
        raise Problem("断点恢复需保留选中的原话和背景消息。", 409)
    if spec.get("compare_ids", []) != original.get("compare_ids", []):
        raise Problem("断点恢复需保留原来的核对名单。", 409)
    if spec["model"] == "local" or any(
        original.get(k) != spec[k]
        for k in (
            "task",
            "model",
            "object",
            "mode",
            "from_date",
            "to_date",
            "batches",
            "version",
            "verify_drafts",
            "test_target",
            "semantic",
        )
    ):
        raise Problem(
            "从断点继续需沿用原任务、模型、日期范围和批次数，只能更改调查预算。", 409
        )
    if spec["mode"] == "range":
        spec["series"] = original["series"] or original["id"]
    spec["end"] = original["end"]
    return original


def check(original, spec, batches, inventory):
    point = original.get("_resume")
    if not describe(original) or not batches:
        raise Problem("没有可恢复的未完成步骤，请重新预览整理范围。", 409)
    if (
        point["pieces"] != digest([p.reference() for p in batches[0]])
        or point["catalogue"] != inventory.signature()
        or original.get("view_checks_digest") != spec.get("view_checks_digest")
        or original.get("view_versions") != spec.get("view_versions")
        or original.get("object_digest") != spec.get("object_digest")
        or original.get("comparison_digest") != spec.get("comparison_digest")
        or original.get("begin") != spec["begin"]
        or original["end"] != spec["end"]
        or original.get("catalog_source_grant") != spec.get("catalog_source_grant")
    ):
        raise Problem("原话、身份、目录或视图已有变化，旧断点已失效，请重新整理。", 409)
    spec["point_digest"] = digest(point)
    return point


def record(batch, inventory, activity, operations, created, categories, work_items=(), *, reading_checkpoint=None):
    # No raw model outputs, chat contents, live references to the parent job or hidden states.
    if (not operations and not reading_checkpoint) or len(operations) > MAX_REPLAY_TOOLS:
        return None
    result = dict(
        batch=activity.batch,
        round=activity.round,
        pieces=digest([p.reference() for p in batch]),
        catalogue=inventory.signature(),
        operations=list(operations),
        drafts=len(created),
        classes=len(categories),
        work_items=len(work_items),
    )
    if reading_checkpoint is not None:
        result["reading_checkpoint"] = reading_checkpoint
    return result
