"""Scoped leads and reviewed knowledge. Neither a lead nor a class overlap authorizes a change."""
from __future__ import annotations

from collections import defaultdict
import copy

from ..ontology import classification_registry as registry
from ..ontology import classification_rules, relation_changes, semantic_membership
from . import activity
from .inventory import Inventory
from .manifest import Problem

READ = {"read_neighborhood": "探索知识联系", "read_classification_queue": "检查未核对知识",
        "read_classification_boundary": "核对分类边界"}
WRITE = {"propose_semantic_classification": "逐条语义归类", "propose_relation": "准备知识关系",
         "propose_class_connection": "准备分类联系"}
FIELDS = {
    "propose_semantic_classification": {"definition", "decisions", "target_class_id", "observed_version"},
    "propose_relation": {"mode", "src_object_id", "dst_object_id", "relation", "predicate", "note",
                         "src_quote", "dst_quote", "link_id"},
    "propose_class_connection": {"mode", "class_id", "target_class_id", "predicate"},
}
RELATIONS = {"appears_in": "出现于", "related_to": "相关", "origin_of": "源自此处",
             "belongs_to": "属于", "mentions": "提及"}
PROMPT = """
本任务开放基于已读知识的工作稿。以下工具通过 govern 的 tool、arguments 调用。工作稿均须人工核对。
先理解材料表达的对象、事件、立场和作用，再判断分类与关联。词面匹配、共享分类、邻居和同名仅是线索。
read_neighborhood {object_id, lane?,offset?,limit?} 查看已有关系的方向及候选。lane 可用 mix、linked、nearby、outside、unlinked。
read_classification_queue {class_id?,bucket?,offset?,limit?} 按版本找待复核、新内容或遗漏。bucket 可用 review、unseen、changed、included、all。两种线索工具 limit=1–12，翻页用 next_offset。
候选不算已读。先 inspect_many({ids:[...]}) 读本群知识，未完整时 read_material 补全。只用真实回执，不猜编号。
propose_semantic_classification {definition:{name,definition,include_when,exclude_when,positive_examples:[问句],negative_examples:[问句]},decisions:[{object_id,verdict,reason,quote}],rationale}。
新分类的 name、definition、include_when、exclude_when 各写一段文本，正反例用字符串数组。每份稿顶层必填 rationale 字符串，与每条 reason 分开。
逐条判断主要讲什么、能回答什么；include 纳入，exclude 排除，defer 证据不足。每条 quote 复制已读字段内连续短句，不改标点，不拼接。至少纳入一条。
每个新分类单独一份，允许同一条进入多个分类。不要加 match 或自行填版本。
已有语义分类只增补判断时，先用 read_classification_boundary {class_id,ids?} 读取名称、用途和边界。可附最多8个本群知识编号，返回这些编号的旧判断、依据原句或失效提示。没有旧判断的编号列在 unseen_ids。
逐项完整读取要改的知识，再用 propose_semantic_classification {target_class_id,observed_version,decisions,rationale}。observed_version 取边界回执的 version，不填 definition。只能新增判断或改动本次已查看的旧判断。其他条目自动保留。调整定义、比较或关联分类仍须完整读取分类。
propose_relation {mode:"add",src_object_id,dst_object_id,relation:"related_to",predicate:"师从",src_quote,dst_quote,note,rationale}。
relation 可选 appears_in、related_to、origin_of、belongs_to、mentions。predicate 是1到24个汉字，按起点→谓词→终点读。用两端依据，至少一边应有明确事实支持。不足时只说明缺口。
修订/解除要先查实际 link_id，mode 为 edit/remove，方向不变；撤下省略 relation、predicate 和 note。切勿重复已存在关系。
propose_class_connection {mode:"set",class_id,target_class_id,predicate,rationale} 先完整读取两个正式分类，再提出有方向的联系；mode=remove 可撤下。交集不证明从属。
可选 evidence_msg_uids 仅限本任务实际授权的非机器人原话。所有引文字段均为正文内1–160字的连续片段。目标涉及分类或关联时优先使用这些工具，一轮一个工作稿，不要用试分代替。
指定编号可直接 inspect_many。每次选 3–4 条，已有完整回执的条目无须重复读。引用短而有辨识力的原句。依据齐全后及时准备工作稿，达到目标就结束，未核对的范围应如实说明。
"""


class FormatIssue(Problem):
    """Recoverable shape issue before any draft can exist. Never used for access or evidence errors."""


def _id(value, label="编号"):
    if type(value) is not int or not 0 < value < 2**53:
        raise Problem(f"{label}需要有效正整数。")
    return value


def _safe(text, limit):
    return activity.safe_text(semantic_membership.clean(text))[:limit]


def _page(args):
    offset = args.get("offset", 0)
    limit = args.get("limit", 8)
    if type(offset) is not int or not 0 <= offset < 2**31 or type(limit) is not int or not 1 <= limit <= 12:
        raise Problem("offset 从 0 开始，limit 每次 1–12 条。")
    return offset, limit


def _sample(row, obj):
    summary = next((obj.get(k) for k in semantic_membership.FIELDS[row["kind"]][:-1]
                    if isinstance(obj.get(k), str) and obj[k].strip()), "")
    return dict(id=row["id"], version=row["version"], name=_safe(row["name"], 80), kind=row["kind"],
                summary=_safe(summary, 135))


def _catalogue(world, scope):
    inventory = Inventory(world, scope)
    rows = {k: v for k, v in inventory.rows.items()
            if v["scope_id"] == scope.group_scope_id and v["kind"] in semantic_membership.FIELDS}
    return rows, inventory


def _page_result(conn, scope, rows, ids, offset, limit, hints):
    page = []
    for oid in ids[offset:offset + limit]:
        obj = semantic_membership.current(conn, scope, oid)
        if obj is None or obj["version"] != rows[oid]["version"]:
            raise Problem("候选资料已变化，请刷新任务。", 409)
        page.append(_sample(rows[oid], obj) | hints.get(oid, {}))
    return dict(total=len(ids), next_offset=offset+limit if offset+limit < len(ids) else None,
                items=page, note="这里只列出线索。请先完整阅读候选，再逐条判断。")


def neighborhood(conn, scope, args):
    if set(args) - {"object_id", "lane", "offset", "limit"}:
        raise Problem("请只提供 object_id、lane、offset、limit。")
    oid = _id(args.get("object_id"))
    lane = args.get("lane", "mix")
    if lane not in ("mix", "linked", "nearby", "outside", "unlinked"):
        raise Problem("lane 可用 mix、linked、nearby、outside、unlinked。")
    offset, limit = _page(args)
    rows, inventory = _catalogue(conn, scope)
    if oid not in rows:
        raise Problem("请选择当前群可见的普通知识。")
    root = rows[oid]
    universe = set(rows)
    graph = {i: inventory.related[i] & universe for i in rows}
    hints = defaultdict(dict)
    for row in conn.execute(
        """SELECT id,src_object_id,relation,dst_object_id,note FROM links
           WHERE src_object_id=? OR dst_object_id=? ORDER BY id""", (oid, oid)
    ):
        link, start, relation, end, note = row
        peer = end if start == oid else start
        if peer not in rows:
            continue
        text = relation_changes.parse_note(note)
        hints[peer].setdefault("links", []).append(
            dict(link_id=link, src_object_id=start, relation=relation, dst_object_id=end,
                 predicate=_safe(text["predicate"] or RELATIONS[relation], 24)))
    for peer in graph[oid]:
        if rows[peer]["parent"] == oid or root["parent"] == peer:
            hints[peer]["chapter_of"] = oid if rows[peer]["parent"] == oid else peer

    # Explore both sides of an existing structure and isolated items, without a keyword gate.
    # No co-occurrence, similarity score or prompt choice becomes an asserted edge.
    peers = {i for i in rows if i != oid and i not in graph[oid]}
    near = [i for i in peers if graph[oid] & graph[i] or (root["domain"] and root["domain"] == rows[i]["domain"])]
    outside = peers - set(near)
    linked = sorted(graph[oid])
    for i in near:
        common = sorted(graph[oid] & graph[i])
        hints[i]["lead"] = "有共同邻居" if common else "同一领域"
        if common:
            hints[i]["via"] = common[:3]
    for i in outside:
        hints[i]["lead"] = "其他材料" if graph[i] else "暂无显式邻居"
    nearby = sorted(near, key=lambda i: (-len(graph[oid] & graph[i]), -i))
    elsewhere = sorted(outside, reverse=True)
    unlinked = sorted((i for i in peers if not graph[i]), reverse=True)
    if lane == "mix":
        from itertools import zip_longest
        ordered = [i for group in zip_longest(linked, nearby, elsewhere) for i in group if i is not None]
    else:
        ordered = {"linked": linked, "nearby": nearby, "outside": elsewhere, "unlinked": unlinked}[lane]
    return dict(_page_result(conn, scope, rows, ordered, offset, limit, hints),
                object_id=oid, name=_safe(root["name"], 80), lane=lane, linked_count=len(linked))


def review_queue(conn, scope, args):
    if set(args) - {"class_id", "bucket", "offset", "limit"}:
        raise Problem("请只提供 class_id、bucket、offset、limit。")
    offset, limit = _page(args)
    bucket = args.get("bucket", "review")
    if bucket not in ("review", "unseen", "changed", "included", "all"):
        raise Problem("bucket 可用 review、unseen、changed、included、all。")
    cid = args.get("class_id")
    classes = registry.list_classes(conn, scope.account_scope_id, scope.group_scope_id, include_retired=False)
    if cid is not None:
        cid = _id(cid, "正式分类编号")
        classes = [c for c in classes if c["class_id"] == cid]
        if not classes or not (classes[0].get("definition") or {}).get("semantic"):
            raise Problem("请选择本群正在使用的语义分类。")
    decisions = {cls["class_id"]: (cls.get("definition") or {}).get("semantic", {}).get("decisions", [])
                 for cls in classes}
    stale = set().union(*semantic_membership.stale_decisions(conn, scope, decisions).values())
    states = defaultdict(list)
    for rows in decisions.values():
        for dec in rows:
            states[dec["object_id"]].append(dec)
    rows, _ = _catalogue(conn, scope)
    hints = {}
    counts = defaultdict(int)
    for i, row in rows.items():
        state = "changed" if i in stale else semantic_membership.state(states.get(i), row["version"])
        counts[state] += 1
        if bucket == "all" or state == bucket or bucket == "review" and state in {"unseen", "changed", "defer"}:
            hints[i] = dict(state=state)
    ids = sorted(hints, key=lambda i: ({"changed":0, "defer":1}.get(hints[i]["state"], 2), -i))
    return dict(_page_result(conn, scope, rows, ids, offset, limit, hints), counts=dict(counts), class_id=cid)


def protect_metadata(world, scope, payload):
    """Generic rule generation may neither invent nor silently discard semantic decisions."""
    target = payload.get("target_class_id") or payload.get("source_class_id")
    current = (registry.get_class(world, target, scope.account_scope_id, scope.group_scope_id)["definition"]
               if target else {}) or {}
    replacement = payload.get("definition", payload.get("source_definition"))
    new = payload.get("new_definitions") or []
    for key in ("semantic", "connections"):
        if (isinstance(replacement, dict) and replacement.get(key) != current.get(key)
                or isinstance(new, list) and any(isinstance(d, dict) and key in d for d in new)):
            raise Problem("修改逐条判断或分类联系请用 propose_semantic_classification 或 propose_class_connection。")


def describe_relation(view):
    op = {"add": "新建", "remove": "解除", "edit": "修订"}[view["mode"]]
    edge = view["after"] or view["before"]
    predicate = edge["predicate"] or RELATIONS[edge["relation"]]
    return f'{op} · {view["source"]["name"][:68]} → {predicate} → {view["target"]["name"][:68]}'


def classification_boundary(world, scope, args):
    """A scoped projection. A partial read never stands in for the full class or its members."""
    if not isinstance(args, dict) or set(args) - {"class_id", "ids"}:
        raise Problem("分类边界只接受 class_id 和可选的知识编号 ids。")
    cid = _id(args.get("class_id"), "分类编号")
    ids = args.get("ids", [])
    if (not isinstance(ids, list) or len(ids) > 8
            or any(type(i) is not int or not 0 < i < 2**53 for i in ids) or len(set(ids)) != len(ids)):
        raise Problem("ids 只填最多 8 个不同的本群知识正整数编号。")
    try:
        current = registry.get_class(world, cid, scope.account_scope_id, scope.group_scope_id)
    except registry.ClassificationError as exc:
        raise Problem("请从当前群已发布的语义分类中选择分类编号。") from exc
    definition = current.get("definition") or {}
    if current.get("status") != "active" or not definition.get("semantic"):
        raise Problem("只能读取本群生效中的语义分类边界。")
    fields = {k: definition[k] for k in ("name", "definition", "include_when", "exclude_when")}
    if any(not text or semantic_membership.clean(text) != text for text in fields.values()):
        raise Problem("分类边界不完整或含隐藏内容，请由管理员复核。")
    decisions = {d["object_id"]: d for d in definition["semantic"]["decisions"]}
    rows = []
    for oid in ids:
        if semantic_membership.current(world, scope, oid) is None:
            raise Problem("只能核对本群当前可见的有效知识。")
        if oid in decisions:
            row = semantic_membership.review_decision(world, scope, decisions[oid])
            if row["reason"] != decisions[oid]["reason"]:
                raise Problem("旧判断含隐藏内容，请由管理员复核。")
            rows.append(row)
    return dict(fields, class_id=cid, version=current["head_version"], total=len(decisions),
                items=rows, unseen_ids=[i for i in ids if i not in decisions])


def _get_class(world, scope, ident, seen, version=None):
    current = seen("classification", _id(ident), version)
    doc = registry.get_class(world, ident, scope.account_scope_id, scope.group_scope_id)
    if doc["status"] != "active" or not doc.get("definition"):
        raise Problem("请先读取仍生效的正式分类。")
    return doc["definition"], current


def _clean_reason(text):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 250 or _safe(text, 250) != text:
        raise Problem("每条判断需提供 1–250 字的简短理由，不得包含地址、凭证或联系方式。")
    return text.strip()


def _object(conn, scope, oid, seen, version=None):
    oid = _id(oid)
    current = seen("object", oid, version)
    obj = semantic_membership.current(conn, scope, oid)
    if obj is None or obj["version"] != current:
        raise Problem("知识已更改或不可用，不能作为本次依据。", 409)
    return obj


def _decision(world, scope, row, seen):
    if not isinstance(row, dict) or set(row) - {"object_id", "version", "verdict", "reason", "quote", "field"}:
        raise Problem("归类时每条仅填 object_id、verdict、reason、quote，可选 field、version。")
    obj = _object(world, scope, row.get("object_id"), seen, row.get("version"))
    verdict = row.get("verdict")
    if verdict not in ("include", "exclude", "defer"):
        raise Problem("判断仅用 include、exclude 或 defer。未查到依据时请暂缓。")
    try:
        span = semantic_membership.locate(obj, row.get("quote"), row.get("field"))
    except ValueError as exc:
        raise Problem(f"条目 #{row.get('object_id')}：{exc}") from None
    if verdict != "defer" and span["field"] == semantic_membership.FIELDS[obj["object_type"]][-1]:
        raise Problem("仅凭名称无法判断，请用正文片段作依据。只有名称时可标记 defer。")
    return dict(object_id=obj["id"], version=obj["version"], reason=_clean_reason(row.get("reason")),
                verdict=verdict, **span)


def semantic_class(world, scope, args, seen, *, boundary_ids=None):
    target = args.get("target_class_id")
    definition = copy.deepcopy(args.get("definition") or {})
    if definition.keys() - (classification_rules.TOP_KEYS - {"semantic", "connections", "match"}):
        raise Problem("请提供分类名称、用途、边界与正反例。成员只按 decisions 核定，不能添加 match。")
    for field in ("include_when", "exclude_when"):
        # Lists of plain lines have the same meaning here. Never coerce a rule, id or evidence.
        lines = definition.get(field)
        if isinstance(lines, list):
            if not 1 <= len(lines) <= 24 or not all(isinstance(s, str) and s.strip() for s in lines):
                raise FormatIssue(f"{field} 请填边界说明文本，或用非空字符串逐行列出。")
            definition[field] = "\n".join(lines)
    members = {}
    if target is not None:
        if boundary_ids is not None and "definition" in args:
            raise Problem("仅核对分类边界时请省略 definition，修改定义须先完整读取分类。")
        current, version = _get_class(world, scope, target, seen, _id(args.get("observed_version"), "已读版本"))
        if not current.get("semantic"):
            raise Problem("现有分类按规则归集。请建立独立语义分类，保留原规则。")
        definition = {**current, **definition}
        members = {v["object_id"]:v for v in current["semantic"]["decisions"]}
    else:
        version = 0
        if args.get("observed_version") not in (None, 0):
            raise Problem("新分类没有旧版本。")
    batch = args.get("decisions")
    if not isinstance(batch, list) or not 1 <= len(batch) <= 24:
        raise FormatIssue("decisions 需给出 1–24 个实际读过的逐条判断。")
    changed = []
    for raw in batch:
        dec = _decision(world, scope, raw, seen)
        if dec["object_id"] in changed:
            raise Problem("同一份稿请勿重复判断相同知识。")
        if boundary_ids is not None and dec["object_id"] in members and dec["object_id"] not in boundary_ids:
            raise Problem("该知识已有判断，请先用 read_classification_boundary 的 ids 核对其旧判断。")
        changed.append(dec["object_id"])
        members[dec["object_id"]] = dec
    if not definition.get("include_when") or not definition.get("exclude_when"):
        raise FormatIssue("请明确写出 include_when、exclude_when，区分应收与不应收内容。")
    definition["semantic"] = {"decisions": list(members.values())}
    positives = [dict(object_id=d["object_id"], version=d["version"]) for d in members.values()
                 if d["verdict"] == "include"]
    if not positives and not target:
        raise Problem("新语义分类至少需要一个有依据的纳入项。证据不足时请只记录缺口。")
    definition["match"] = dict(include_refs=positives)
    try:
        definition = classification_rules.normalize_definition(definition)
    except classification_rules.ClassificationError as exc:
        raise Problem(activity.safe_text(str(exc))) from None
    if target and definition == current:
        raise Problem("本次判断与已有分类相同，无须重复准备。")
    return dict(definition=definition, target_class_id=target, expected_head=version), changed


def class_connection(world, scope, args, seen):
    src, dst = _id(args.get("class_id")), _id(args.get("target_class_id"))
    if src == dst or args.get("mode") not in ("set", "remove"):
        raise Problem("分类联系需要两个不同的已读分类和 set 或 remove。")
    definition, version = _get_class(world, scope, src, seen)
    _, peer = _get_class(world, scope, dst, seen)
    old = definition.get("connections", [])
    others = [r for r in old if r["class_id"] != dst]
    if args["mode"] == "set":
        predicate = args.get("predicate")
        if not isinstance(predicate, str) or not 1 <= len(predicate.strip()) <= 24:
            raise Problem("请提供不超过24字的分类关系名称。")
        others.append(dict(class_id=dst, version=peer, predicate=predicate.strip(), reason=_clean_reason(args["rationale"])))
    if others == old:
        raise Problem("分类联系没有变化，请先核对现有联系。")
    definition["connections"] = others
    return dict(target_class_id=src, expected_head=version, definition=definition)


def relation(world, scope, args, seen, evidence):
    mode = args.get("mode")
    if mode not in ("add", "edit", "remove"):
        raise Problem("关系操作请选择 add、edit 或 remove。")
    start, end = (_object(world, scope, args.get(k+"_object_id"), seen) for k in ("src", "dst"))
    if start["id"] == end["id"]:
        raise Problem("无法建立指向自身的关系。")
    if mode == "add" and isinstance(args.get("relation"), str) and world.execute(
        "SELECT 1 FROM links WHERE src_object_id=? AND dst_object_id=? AND relation=?",
        (start["id"], end["id"], args["relation"]),
    ).fetchone():
        raise Problem("这两个条目已有同方向、同类型的联系。请先核对现有关系，不要换个名称重复添加。")
    data = {k:v for k,v in args.items() if k not in ("evidence_msg_uids", "src_quote", "dst_quote")}
    data.update(src_version=start["version"], dst_version=end["version"],
                evidence_msg_uids=[item["uid"] for item in evidence])
    if any(k in args for k in ("src_quote", "dst_quote")) or not evidence:
        quotes = []
        for side, obj in (("src", start), ("dst", end)):
            try:
                text = args.get(side+"_quote")
                span = semantic_membership.locate(obj, text)
            except ValueError as exc:
                raise Problem(f"关系的 {side}_quote：{exc}") from None
            quotes.append(dict(object_id=obj["id"], field=span["field"], quote=text.strip()))
        if not evidence and all(q["field"] in ("title", "term", "canonical_name") for q in quotes):
            raise Problem("双方名称不足以证明关系，请至少提供一端正文或本批已核对原话。")
        data["quotes"] = quotes
    return data
