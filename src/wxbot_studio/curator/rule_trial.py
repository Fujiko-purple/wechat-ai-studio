"""按现有视图规则试算成员与边界。只取当前批次有权读取的知识，不执行模型或写库。"""

from __future__ import annotations

from collections import Counter

from . import activity, catalog_tools, charter, views
from .manifest import Problem
from .workspace import dumps

TOOLS = {"test_view": "试算分类规则"}
INSTRUCTIONS = """test_view {"match":{"any":["主题词"],"none":["排除词"]},"should_include":[1,2],"should_exclude":[3]} 只读试算，match 与视图一致。正反例编号数组可选、各最多8条，所有编号必须本批已查阅。先用真实正反例试规则，再检查 matched 与 excluded 临界样本，修改后重新试算。manual 手选例外不计分。测试只能核对给定样本，不能证明普遍准确。"""
_LIMIT = 8_800


def normalize_match(raw_match):
    """与最终保存视图使用同一套字段校验、规范化和去重。"""
    try:
        return views.normalize({"name": "试算", "match": raw_match})["match"]
    except views.ViewError as exc:
        raise Problem(str(exc)) from None


def _examples(args, rules, seen_objects):
    required, unwanted = args.get("should_include", []), args.get("should_exclude", [])
    for values in (required, unwanted):
        if not isinstance(values, list) or len(values) > 8 or any(type(v) is not int for v in values):
            raise Problem("正反例请各用至多 8 个知识编号")
    if len(set(required + unwanted)) != len(required) + len(unwanted):
        raise Problem("核对样本不能重复或同时作为正反例")
    cited = set(required + unwanted + rules["include"] + rules["exclude"])
    if cited - {i for i in seen_objects if type(i) is int}:
        raise Problem("只能指定本批已查阅的可见知识作为样本或手选项")
    return {i: i in required for i in required + unwanted}, cited


def _reason(row, rules, terms, included, excluded):
    """解释已有结果。裁决仅由 views._matching 完成。"""
    oid, hits = row["id"], row["hits"]
    special = "手动排除" if oid in excluded else "手动加入" if oid in included else ""
    if rules["kinds"] and row["kind"] not in rules["kinds"]:
        note = "记录类型不符"
    elif label := views.mismatch(row, views.facet_sets(rules)):
        note = label + "与指定范围不符"
    elif blocked := [word for word in terms["none"] if word in hits]:
        note = "命中排除词 " + "、".join(blocked[:2])
    elif missing := [word for word in terms["all"] if word not in hits]:
        note = "缺少必需词 " + "、".join(missing[:2])
    elif terms["any"] and hits.isdisjoint(terms["any"]):
        note = "未命中任一主题词"
    elif found := [word for word in terms["all"] + terms["any"] if word in hits]:
        where = "下属章节命中 " if not set(found).issubset(row.get("direct_hits", hits)) else "命中 "
        note = where + "、".join(found[:3])
    elif exact := views.facet_sets(rules):
        note = "符合指定" + "与".join(views.FACETS[k][1] for k in exact)
    elif rules["kinds"]:
        note = "符合记录类型"
    else:
        note = "未命中排除条件" if terms["none"] else "未设置自动条件"
    return ((special + "，" if special else "") + note)[:72]


def _diverse(records, ranked):
    # 首轮每个类型、分类和领域各取一例。在少量样本里兼顾边界与低频类别。
    seen = set()
    first, rest = [], []
    for _, _, oid in sorted(ranked):
        row = records[oid]
        bucket = row["kind"], row["category"], row["domain"]
        (rest if bucket in seen else first).append(oid)
        seen.add(bucket)
    return (first + rest)[:4]


def _evaluate(inv, rules, expectations, cited):
    config = {"match": rules}
    terms = views._terms(config)
    positive = set(terms["any"] + terms["all"])
    # 完整规则与去除例外后的规则共用同一批可见标题、正文、别名和命中位置。
    rows = views._catalogue(inv.world, views._params(inv.world, inv.scope), positive | set(terms["none"]))
    if cited - rows.keys() or cited - inv.rows.keys():
        raise Problem("只能指定本批已查阅的可见知识作为样本或手选项")
    actual = {r["id"] for r in views._matching(rows, config, "", True)}
    included, excluded = set(rules["include"]), set(rules["exclude"])
    automatic = views.automatic(rules)
    facets = views.facet_sets(rules)
    base = {"match": {**rules, "include": [], "exclude": []}}
    matched = (
        {r["id"] for r in views._matching(rows, base, "", True)}
        if automatic and (included or excluded)
        else actual
    )

    def describe(oid):
        row = rows[oid]
        return dict(
            id=oid,
            title=row["name"][:64],
            kind=row["kind"],
            reason=_reason(row, rules, terms, included, excluded),
        )

    tests = []
    for oid, expected in expectations.items():
        manual = oid in included or oid in excluded
        picked = oid in actual
        tests.append(
            dict(
                **describe(oid),
                expected=expected,
                actual=picked,
                rule_match=oid in matched if automatic else None,
                manual=manual,
                passed=picked == expected if automatic and not manual else None,
            )
        )
    kept, omitted = [], []
    for oid, row in rows.items():
        strength = len(row["hits"] & positive)
        # 已选中但仅命中一个宽泛词的样本优先。未选中则只看有相同词或明确指定的对象。
        if oid in actual:
            kept.append((expectations.get(oid) is not False, strength, oid))
        elif strength or oid in cited or (facets and row["kind"] not in ("member", "episode")):
            omitted.append((expectations.get(oid) is not True, -strength, oid))
    good, near = _diverse(rows, kept), _diverse(rows, omitted)
    texts = dict(catalog_tools._bodies(inv, good + near))

    def samples(ids):
        return [
            dict(
                **describe(i),
                category=rows[i]["category"][:40],
                domain=rows[i]["domain"][:48],
                summary=catalog_tools._excerpt(texts[i], terms["all"] + terms["any"], 120),
            )
            for i in ids
        ]

    stats = dict(
        kinds=dict(Counter(rows[i]["kind"] for i in sorted(actual))),
        manual=sum(t["manual"] for t in tests),
        passed=sum(t["passed"] is True for t in tests),
        checked=sum(t["passed"] is not None for t in tests),
        missed=sum(t["expected"] and not t["actual"] for t in tests),
        false_hits=sum(not t["expected"] and t["actual"] for t in tests),
    )
    for key in ("domain", "category"):
        counts = Counter(row[key] for i, row in rows.items() if i in actual and row[key])
        stats["domains" if key == "domain" else "categories"] = [
            [k[:40], n] for k, n in counts.most_common(6)
        ]
    scored = (
        f"自动条件核对 {stats['passed']}/{stats['checked']} 条符合"
        if stats["checked"]
        else "没有可评分的自动条件样本"
    )
    summary = f"共入选 {len(actual)} 条。{scored}，手选例外 {stats['manual']} 条不计分。"
    if tests:
        summary += f"含例外的结果中正例漏收 {stats['missed']} 条，反例误收 {stats['false_hits']} 条。"
    else:
        summary += "未指定正反例，请核对下列边界样本。"
    if automatic and stats["manual"]:
        stats["rule_missed"] = sum(t["expected"] and not t["rule_match"] for t in tests)
        stats["rule_false_hits"] = sum(not t["expected"] and t["rule_match"] for t in tests)
        summary += f"不加手选时正例漏收 {stats['rule_missed']} 条，反例误收 {stats['rule_false_hits']} 条。"
    return dict(
        total=len(actual),
        stats=stats,
        tests=tests,
        matched=samples(good),
        excluded=samples(near),
        summary=summary,
        truncated=False,
    )


def _combine(operator_samples, proposed):
    # The editor stores at most eight examples on each side. Never drop one of
    # the operator's chosen items in favour of the model's own labels.
    result = {v["id"]: v["expected"] for v in operator_samples}
    counts = Counter(result.values())
    conflicts = skipped = 0
    for oid, expected in proposed.items():
        if oid in result:
            conflicts += int(result[oid] != expected)
        elif counts[expected] < 8:
            result[oid] = expected
            counts[expected] += 1
        else:
            skipped += 1
    return result, conflicts, skipped


def require_operator_tests(trial, operator_samples):
    if not operator_samples:
        return
    tests = {item["id"]: item for item in (trial or {}).get("tests", [])}
    bad = []
    for row in operator_samples:
        t = tests.get(row["id"])
        if (not t or not t.get("operator") or t["expected"] is not row["expected"]
                or t["passed"] is not True or t["manual"]):
            bad.append(("#" + str(row["id"])) + ("应归入" if row["expected"] else "应排除"))
    if bad:
        raise Problem("指定样本未通过，未生成分类草案。" + "、".join(bad)
                      + "。请调整自动条件并重新试算，不使用手动例外。")


def call(inventory, args, seen_objects, *, operator_samples=()):
    """不授权模型猜测对象编号，不依据临时手选结果推断自动匹配有效。"""
    if (
        not isinstance(args, dict)
        or "match" not in args
        or set(args) - {"match", "should_include", "should_exclude"}
    ):
        raise Problem("试算只接收 match 和可选的 should_include、should_exclude")
    rules = normalize_match(args["match"])
    expectations, cited = _examples(args, rules, seen_objects)
    if operator_samples:
        expectations, conflicts, skipped = _combine(operator_samples, expectations)
        cited.update(expectations)
    world = inventory.world
    own = not world.in_transaction
    if own:
        world.execute("BEGIN")
    try:
        data = _evaluate(inventory.verified(), rules, expectations, cited)
    except views.ViewError as exc:
        raise Problem(str(exc)) from None
    finally:
        if own:
            world.rollback()
    if operator_samples:
        locked = {v["id"] for v in operator_samples}
        passed = 0
        for test in data["tests"]:
            if test["id"] in locked:
                test["operator"] = True
                passed += int(test["passed"] is True)
        data["stats"].update(operator=len(locked), operator_passed=passed,
                             conflicts=conflicts, skipped=skipped)
        data["summary"] = f"指定样本通过 {passed}/{len(locked)} 条。" + data["summary"]
        if conflicts:
            data["summary"] += f"有 {conflicts} 条与模型预期冲突，按指定预期核对。"
        if skipped:
            data["summary"] += f"另有 {skipped} 条模型自选样本超出名额，未计分。"
    data = activity.public(data)
    if len(charter.escape_delimiters(dumps(data))) >= _LIMIT:
        data["truncated"] = True
        for key in ("matched", "excluded"):
            data[key] = data[key][:2]
            for item in data[key]:
                item["summary"] = item["summary"][:40]
        for item in data["tests"] + data["matched"] + data["excluded"]:
            item["title"], item["reason"] = item["title"][:20], item["reason"][:20]
        if len(charter.escape_delimiters(dumps(data))) >= _LIMIT:
            raise Problem("结果过大，请减少本次试算样本")
    return data
