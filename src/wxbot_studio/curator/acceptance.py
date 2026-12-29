"""Operator-approved minimum deliverables. Never infer success from generated text."""

from __future__ import annotations

import re
import unicodedata

from ..ontology import classification_registry
from ..ontology.draft_policy import digest
from .manifest import Problem
from . import semantic_targets


LABELS = {
    "classification": "正式分类工作稿",
    "semantic": "语义归类工作稿",
    "view": "试分视图",
    "compare": "正式分类对比",
    "reorganization": "知识重组方案",
    "relation": "关系建议",
}
# Only a count and a named deliverable suggest targets. Operators can replace or
# clear the suggestion before confirming the signed preview.
_NAMES = {
    "正式分类": "classification", "已发布分类对比": "compare", "正式分类对比": "compare",
    "语义归类": "semantic", "语义分类工作稿": "semantic", "试分视图": "view", "试分": "view",
    "知识重组": "reorganization", "结构重组": "reorganization", "重组方案": "reorganization",
    "关系建议": "relation", "关系工作稿": "relation",
}
_NUMBER = r"(?:[1-9][0-9]?|[一二两三四五六七八九十])"
_COUNT = re.compile(r"(?<![0-9一二两三四五六七八九十百])(" + _NUMBER +
                    r")\s*(?:份|个|组|项|条|次|张|对|套)\s*(?:可送审的?)?(" +
                    "|".join(sorted(_NAMES, key=len, reverse=True)) + ")")
_SPECIAL = ("day_review", "archive_ids", "sequence", "source_focus", "source_refs", "compare_ids",
            "probe_topics", "discover", "audit_view")


def suggest(task):
    result = {}
    for clause in re.split(r"[。！？；;\n]", unicodedata.normalize("NFKC", task)):
        if re.search(r"不要|不需要|不生成|无需|禁止|不要做|最多|不超过|不做|不必|已有|已生成", clause):
            continue
        for match in _COUNT.finditer(clause):
            word, name = match.groups()
            if re.search(r"(?:对比|比较|查看|检查|查阅|读取|核对|参考|依据|基于|选取)\s*$", clause[:match.start()]):
                continue
            key = _NAMES[name]
            n = int(word) if word.isascii() else "〇一二三四五六七八九十".index(word.replace("两", "二"))
            result[key] = max(result.get(key, 0), n)
        if re.search(r"(?:对比|比较)\s*(?:两|2)(?:个|份|项|组)?(?:已发布的?|正式)分类", clause):
            result.setdefault("compare", 1)
    return result


def bind(spec, payload, prior=None):
    """Resolve before signing and before matching a repeated start or a checkpoint."""
    if "acceptance" in payload:
        goals = payload["acceptance"]
        if not isinstance(goals, dict) or any(
            k not in LABELS or type(n) is not int or not 1 <= n <= 99 for k, n in goals.items()
        ):
            raise Problem("请选择支持的验收成果，每项数量为 1 至 99 的整数。")
    elif prior is not None:
        goals = prior.get("acceptance", {})
    elif spec["model"] != "local" and not any(spec.get(k) for k in _SPECIAL):
        goals = suggest(spec["task"])
    else:
        goals = {}
    if prior is not None and goals != prior.get("acceptance", {}):
        raise Problem("恢复或补跑须保留原验收目标。调整目标请使用补充指令。", 409)
    if goals:
        spec["acceptance"] = {k: goals[k] for k in LABELS if k in goals}


def preview(world, scope, spec, *, automatic):
    goals = spec["acceptance"]
    blocked = []
    if spec["model"] == "local":
        blocked.append("本地体检只做统计。请选择 AI 模型，或取消验收目标。")
    elif any(spec.get(k) for k in _SPECIAL):
        blocked.append("本次为专项核对，无法使用这些成果工具。请改为普通整理任务。")
    elif set(goals) - {"view"} and any(spec.get(k) for k in ("test_target", "screen", "view_checks")):
        blocked.append("指定样本、试查和先筛查模式不开放工作稿与正式分类对比。请先关闭这些选项。")
    elif spec.get("reading_version") != 1 and set(goals) & {"semantic", "compare", "relation"}:
        blocked.append("旧任务无法验证完整阅读。请重新发起整理。")
    else:
        if "reorganization" in goals and spec["mode"] == "catalog" and not spec.get("catalog_sources"):
            blocked.append("知识重组需要原话依据。请勾选核对关联原话，或改用群聊日期范围。")
        if "view" in goals and spec["batch_count"] and goals["view"] > spec["batch_count"] * 2:
            blocked.append("每批最多两份试分视图。请减少目标或分次整理。")
        minimum = (max(goals.get("classification", 0), goals.get("semantic", 0))
                   + goals.get("relation", 0) + goals.get("reorganization", 0))
        if spec["batch_count"] and minimum > spec["batch_count"] * 8:
            blocked.append("每批最多八份工作稿。请减少目标或分次整理。")
        if "compare" in goals:
            count = len(classification_registry.list_classes(
                world, scope.account_scope_id, scope.group_scope_id, include_retired=False
            )) if classification_registry.tables_ready(world) else 0
            if goals["compare"] > count * (count - 1) // 2:
                blocked.append(f"本群只有 {count} 个可用正式分类，无法组成足够的不同对比组。请先发布分类或减少目标。")
    note = "只核对本任务已保存的成果。工作稿仍需人工核对，试分视图不算正式分类。"
    if spec["mode"] == "catalog" and not spec.get("catalog_sources") and set(goals) & {"classification", "semantic", "relation"}:
        note += "仅用已完整阅读的知识准备语义分类工作稿或关系建议，不读取群聊原话。"
    if set(goals) == {"compare"}:
        note = "只读对比按不同分类对计数。若同时产生工作稿或草案，将不符合只读要求。"
    rows = [dict(key=k, label=LABELS[k], required=n) for k, n in goals.items()]
    selection = spec.get("exploration")
    if selection and selection["kind"] in goals:
        progress = semantic_targets.progress(selection, [])
        rows.append({k: progress[k] for k in ("key", "label", "required")})
    return dict(automatic=automatic, blocked=blocked, note=note, rows=rows)


def _name(text):
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def _counts(data, comparisons):
    unique = {k: set() for k in LABELS}
    for item in data.get("work_items", ()):
        if not item.get("id"):
            continue
        kind, action = item["kind"], item["action"]
        payload = item["payload"]
        if kind == "classification" and action == "publish" and not item.get("class_connection"):
            target = payload.get("target_class_id") or _name(payload["definition"]["name"])
            if target:
                unique[kind].add(target)
                if item.get("semantic", {}).get("decisions"):
                    unique["semantic"].add(target)
        elif kind == "relation" and action in ("create_relation", "revise_relation", "remove_relation"):
            unique[kind].add(payload.get("link_id") or (
                payload["src_object_id"], payload["dst_object_id"], payload["relation"]
            ))
        elif kind == "reorganization" and action == "prepare":
            operations = payload["payload"]["plan"]["operations"]
            unique[kind].add(digest([{k: v for k, v in op.items() if k != "op_id"} for op in operations]))
    for item in data.get("classes", ()):
        if item.get("view") and _name(item.get("name")):
            unique["view"].add(_name(item["name"]))
    unique["compare"].update(comparisons)
    return {k: len(items) for k, items in unique.items()}


def comparison(header, body):
    """Only accept successful server tool receipts, including a verified checkpoint replay."""
    if header.get("status") != "ok" or body.get("truncated"):
        return None
    inputs = body.get("input") or {}
    if not isinstance(inputs, dict):
        return None
    if header["kind"] == "checkpoint" and inputs.get("tool") == "compare_classifications":
        inputs = inputs.get("arguments") or {}
    elif header["kind"] != "tool" or header.get("tool") != "compare_classifications":
        return None
    result = body.get("output")
    if not isinstance(result, dict):
        return None
    pair = []
    for side in ("left", "right"):
        head = result.get(side) or {}
        cid = head.get("class_id")
        if type(cid) is not int or cid <= 0 or inputs.get(side + "_id") != cid or not head.get("version"):
            return None
        pair.append(cid)
    return tuple(sorted(pair)) if pair[0] != pair[1] else None


def evaluate(goals, data, comparisons=(), *, selection=None):
    counts = _counts(data, comparisons)
    rows = [dict(key=k, label=LABELS[k], count=counts[k], required=n, missing=max(0, n-counts[k]))
            for k, n in goals.items()]
    if selection and selection["kind"] in goals:
        rows.append(semantic_targets.progress(selection, data.get("work_items", ())))
    missing = {r["key"] for r in rows if r["missing"]}
    unexpected = set(goals) == {"compare"} and any(data.get(k) for k in ("drafts", "classes", "work_items"))
    if unexpected:
        hint = "只读任务另有草案或工作稿。请检查这些内容，勿将其作为只读结果送审。"
    elif any(k.startswith("selected_") for k in missing):
        hint = "有工作稿没有覆盖所选知识或指定分类。请核对选中的条目和实际依据，不要为达标强行归类或连线。"
    elif "semantic" in missing or "classification" in missing:
        hint = "请补充分类边界与代表条目，要求管家逐项核对并生成正式分类工作稿。试分视图不计入。"
    elif "compare" in missing:
        hint = "请指定两项不同的已发布分类，让管家读完整定义后执行正式分类对比。"
    elif "reorganization" in missing:
        hint = "请确认可核对的原话，指定需要合并或拆分的条目后再准备重组方案。"
    elif "relation" in missing:
        hint = "请指定要关联的两个条目和关系类型，完整阅读依据后再准备关系建议。"
    elif "view" in missing:
        hint = "请补充正例和反例，试算匹配范围后再生成试分视图。"
    else:
        hint = "请核对实际差异与依据。" if set(goals) == {"compare"} else "数量已满足。请逐项核对内容，工作稿仍需人工送审。"
    return dict(status="unmet" if missing or unexpected else "met", rows=rows, next=hint)


def report(row):
    if not row.get("acceptance"):
        return
    assessment = row.get("acceptance_result") or evaluate(row["acceptance"], {}, selection=row.get("exploration"))
    if row["status"] != "completed":
        assessment["status"] = "pending" if row["status"] in ("queued", "running") else "incomplete"
        if assessment["status"] == "incomplete":
            assessment["next"] = "运行未完整结束。请核对已保存的批次和中断原因，再决定是否继续。"
    row["acceptance_result"] = assessment


def instructions(spec, data):
    goals = spec.get("acceptance")
    if not goals:
        return spec
    counts = {r["key"]: r["count"] for r in (data.get("acceptance_result") or {}).get("rows", [])}
    target = "、".join(f"{LABELS[k]}至少 {n} 份（已保存 {counts.get(k,0)}）" for k, n in goals.items())
    guidance = {
        "classification": "正式分类只能用 propose_semantic_classification 或有原话权限时的 propose_classification，classify 不能替代。",
        "semantic": "语义归类须完整读取对象，使用 propose_semantic_classification 提交逐项决定，同时属于正式分类工作稿。",
        "view": "试分用 classify 并提供有效 view。",
        "compare": "完整读取两个不同的正式分类，再用 compare_classifications 对比。交换顺序不重复计数。",
        "relation": "完整读取双方条目再提出关系工作稿。",
        "reorganization": "使用 propose_reorganization，先检查操作依据。",
    }
    task = spec["task"] + "\n本次验收目标：" + target + "。\n" + "".join(guidance[k] for k in goals)
    selection = spec.get("exploration")
    if selection and selection["kind"] in goals:
        ids = [r["id"] for r in selection["items"]]
        if selection["kind"] == "semantic":
            if selection["class_id"] is not None:
                task += f'只修订指定正式分类 #{selection["class_id"]}，先用 read_classification_boundary 读取边界与所选编号的旧判断。'
            if ids:
                task += f"所选知识 {ids} 均需实际阅读并在 decisions 中逐条给出有据可查的判断。"
        else:
            task += f"重点探索 {ids}，关系建议至少一端来自所选知识。不足则暂缓。"
    if set(goals) == {"compare"}:
        task += "这是只读任务，不生成草案或工作稿。"
    task += "收尾前核对已实际生成的不同成果。依据不足时说明缺口，不要凑数，不要声称已发布。"
    return dict(spec, task=task)


def summary(result):
    return " · ".join(f"{r['label']} {r['count']}/{r['required']}" for r in result["rows"])


def followup(prior):
    report(prior)
    result = prior.get("acceptance_result")
    if result and result["status"] == "unmet":
        return "上轮目标未达成。" + summary(result) + "。" + result["next"]
    return prior["summary"][:1200]
