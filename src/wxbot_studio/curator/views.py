"""群内动态视图。规则是数据，不能指定 SQL、脚本、权限或跳转地址。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unicodedata

from ..ontology import classification_registry as registry
from ..ontology import semantic_membership
from ..ontology.draft_policy import digest
from .manifest import Problem, authorize

KINDS = {
    "entity": "词条",
    "work": "作品",
    "chapter": "章节",
    "meme": "群梗",
    "member": "成员",
    "episode": "事件",
    "record": "记录",
}
FIELDS = {
    "summary": "摘要",
    "author": "作者",
    "category": "分类",
    "domain": "领域",
    "kind": "记录类型",
    "updated": "更新时间",
    "sources": "本群来源数",
    "items": "子内容数",
    "size": "字数",
    "scope": "可见范围",
    "version": "版本",
    "aliases": "别名",
}
GROUPS = {
    "none": "不分组",
    "category": "分类",
    "domain": "领域",
    "author": "作者",
    "kind": "记录类型",
    "month": "更新月份",
    "scope": "可见范围",
}
LAYOUTS = {"cards": "卡片", "list": "列表", "timeline": "时间线"}
SORTS = {
    "updated": "最近更新",
    "name": "名称",
    "sources": "来源最多",
    "items": "子内容最多",
    "size": "字数最多",
}
# Optional exact filters use labels from the authorised catalogue. Never match them against body text.
FACETS = {"domains": ("domain", "领域"), "categories": ("category", "分类")}
PAGE_SIZE = 20
_LOCAL = timezone(timedelta(hours=8))


class ViewError(ValueError):
    pass


def _text(value, limit, *, allow_empty=False):
    if not isinstance(value, str) or any(
        unicodedata.category(c) in {"Cs", "Cc"} and c not in "\t\n\r" for c in value
    ):
        raise ViewError("请输入有效文本")
    text = value.strip()
    if len(text) > limit or (not allow_empty and not text):
        raise ViewError(f"此处需要 {'0' if allow_empty else '1'} 到 {limit} 字")
    return text


def _key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _choice(value, choices):
    if not isinstance(value, str) or value not in choices:
        raise ViewError("无法识别的显示或筛选选项")
    return value


def _array(value, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ViewError(f"请传入列表，每组不超过 {limit} 项")
    return value


def normalize(raw) -> dict:
    """返回可序列化的显示定义。空条件代表当前可见的所有有效知识。"""
    if not isinstance(raw, dict) or set(raw) - {
        "name",
        "description",
        "layout",
        "fields",
        "group_by",
        "sort",
        "match",
        "membership_source",
    }:
        raise ViewError("视图定义含有不支持的字段")
    fields = [_choice(v, FIELDS) for v in _array(raw.get("fields", ["summary", "category", "updated"]), 5)]
    if not fields or len(set(fields)) != len(fields):
        raise ViewError("请选择 1 至 5 个不重复的展示字段")
    match = raw.get("match", {})
    if not isinstance(match, dict) or set(match) - {
        "kinds",
        *FACETS,
        "any",
        "all",
        "none",
        "include",
        "exclude",
    }:
        raise ViewError("无法识别的匹配条件")
    kinds = [_choice(v, KINDS) for v in _array(match.get("kinds", []), len(KINDS))]
    rules = {"kinds": list(dict.fromkeys(kinds))}
    for key in ("any", "all", "none", *FACETS):
        words = {}
        for value in _array(match.get(key, []), 24):
            term = _text(value, 80)
            words.setdefault(_key(term), term)
        # Keep the original serialisation (including hashes on old tasks) for keyword-only rules.
        if key not in FACETS or words:
            rules[key] = list(words.values())
    for key in ("include", "exclude"):
        ids = _array(match.get(key, []), 500)
        if any(type(i) is not int or not 0 < i < 2**53 for i in ids):
            raise ViewError("手动选择必须使用有效的知识编号")
        rules[key] = list(dict.fromkeys(ids))
    source = raw.get("membership_source")
    normalized_source = None
    if source is not None:
        if not isinstance(source, dict) or set(source) - {"kind", "class_id"}:
            raise ViewError("无法识别的分类跟随设置")
        if source.get("kind") == "rule":
            if set(source) != {"kind"}:
                raise ViewError("独立浏览规则不接受分类编号")
        elif source.get("kind") == "published_class":
            cid = source.get("class_id")
            if type(cid) is not int or cid < 1:
                raise ViewError("请选择当前账号和群中已发布的分类")
            normalized_source = {"kind": "published_class", "class_id": cid}
        else:
            raise ViewError("无法识别的分类跟随设置")
    result = dict(
        name=_text(raw.get("name"), 48),
        description=_text(raw.get("description", ""), 500, allow_empty=True),
        layout=_choice(raw.get("layout", "cards"), LAYOUTS),
        fields=fields,
        group_by=_choice(raw.get("group_by", "none"), GROUPS),
        sort=_choice(raw.get("sort", "updated"), SORTS),
        match=rules,
    )
    # 旧视图/旧任务的规范 JSON 不含这个键；只有显式跟随时才写入。
    if normalized_source is not None:
        result["membership_source"] = normalized_source
    return result


# 章节必须与仍然可读的父项同范围，事件和成员动态只用本群材料。
_VISIBLE = """
    FROM objects o
    LEFT JOIN chapters c ON c.object_id=o.id AND c.scope_id=o.scope_id
    LEFT JOIN works parent ON parent.object_id=c.work_object_id AND parent.scope_id=o.scope_id
    LEFT JOIN objects po ON po.id=parent.object_id AND po.scope_id=o.scope_id
    LEFT JOIN episodes ep ON ep.object_id=o.id AND ep.group_scope_id=:room
"""
_WHERE = """
    WHERE o.status='active' AND o.scope_id IN (:room,:account,:shared)
      AND (o.object_type!='chapter' OR po.status='active')
      AND (o.object_type!='episode' OR (ep.object_id IS NOT NULL AND o.scope_id=:room))
"""
_ROWS = (
    """
    SELECT o.id,o.scope_id,o.object_type AS kind,o.updated_at,o.version,
           COALESCE(w.title,c.title,m.display_name,e.canonical_name,k.term,ep.topic_title,rec.title,'') AS name,
           COALESCE(e.entity_type,w.work_type,parent.work_type,'') AS category,
           COALESCE(e.domain,k.domain,'') AS domain,
           COALESCE(a.display_name,'') AS author,
           c.work_object_id AS parent_id,parent.title AS book,
           COALESCE(w.overview || char(10) || w.worldview_summary,
                    c.chapter_summary || char(10) || c.content,
                    e.summary || char(10) || e.detail,
                    k.meaning || char(10) || k.usage_context || char(10) || k.origin_summary,
                    gm.group_profile_summary || char(10) || gm.recent_status,
                    ep.summary || char(10) || ep.transcript,
                    rec.summary || char(10) || CASE WHEN json_valid(rec.values_json)
                        THEN COALESCE((SELECT group_concat(CAST(j.value AS TEXT),' ') FROM json_each(rec.values_json) j),'')
                        ELSE '' END,'') AS body,
           gm.group_nickname, length(c.content) AS chapter_size,
           (SELECT count(DISTINCT s.msg_uid) FROM object_sources s JOIN messages msg ON msg.msg_uid=s.msg_uid
            WHERE s.object_id=o.id AND msg.group_scope_id=:room
              AND length(trim(msg.content))>0
              AND (o.scope_id!=:shared OR s.sharing_approved=1)) AS sources
"""
    + _VISIBLE
    + """
    LEFT JOIN works w ON w.object_id=o.id AND w.scope_id=o.scope_id
    LEFT JOIN members m ON m.object_id=o.id AND m.scope_id=:shared
    LEFT JOIN group_members gm ON gm.member_object_id=m.object_id AND gm.group_scope_id=:room AND gm.active=1
    LEFT JOIN entities e ON e.object_id=o.id AND e.scope_id=o.scope_id
    LEFT JOIN memes k ON k.object_id=o.id AND k.scope_id=o.scope_id
    LEFT JOIN records rec ON rec.object_id=o.id AND rec.scope_id=o.scope_id
    LEFT JOIN objects ao ON ao.id=COALESCE(w.author_object_id,parent.author_object_id)
                        AND ao.scope_id=:shared AND ao.status='active'
    LEFT JOIN members a ON a.object_id=ao.id
"""
    + _WHERE
    + " ORDER BY o.id"
)
# No term matching or size sorting when browsing a metadata-only directory.
# Keep the large values in SQLite instead of materializing every chapter in Python.
_BRIEF_ROWS = """
    SELECT id,scope_id,kind,updated_at,version,name,category,domain,author,parent_id,book,
           substr(trim(body),1,240) AS body,group_nickname,0 AS chapter_size,sources
    FROM (""" + _ROWS + ") ORDER BY id"


def _params(world, scope):
    try:
        verified = authorize(world, scope.account_scope_id, scope.group_scope_id)
    except (Problem, AttributeError):
        raise ViewError("请重新选择已授权的账号和群") from None
    if scope != verified:
        raise ViewError("群范围已失效")
    return dict(
        room=scope.group_scope_id,
        account=scope.account_scope_id,
        shared=scope.global_scope_id,
    )


def visible_versions(world, scope):
    """Stable lightweight identities for refresh and signed previews. No content or names."""
    rows = world.execute(
        "SELECT o.id,o.scope_id,o.version,gm.version"
        + _VISIBLE
        + " LEFT JOIN group_members gm ON gm.member_object_id=o.id AND gm.group_scope_id=:room AND gm.active=1 "
        + _WHERE
        + " ORDER BY o.id",
        _params(world, scope),
    )
    return {oid: (sid, version, member) for oid, sid, version, member in rows}


def revision(world, scope, bucket, heads):
    # The world repository touches object versions for edits, links, sources and aliases.
    # Direct edits to a source message do not advance the linked object's version.
    # Start with the approved source links, then seek each referenced message.
    # Letting SQLite start with the room instead scans its entire chat history.
    refs = world.execute(
        "SELECT DISTINCT os.object_id, m.msg_uid,m.ts_ms,m.sender_name,substr(m.content,1,321) "
        "FROM object_sources os JOIN objects o ON o.id=os.object_id AND o.status='active' "
        "CROSS JOIN messages m ON m.msg_uid=os.msg_uid AND m.group_scope_id=? "
        "WHERE o.scope_id IN (?,?) OR (o.scope_id=? AND os.sharing_approved=1) "
        "ORDER BY 1,2",
        (scope.group_scope_id, scope.group_scope_id, scope.account_scope_id, scope.global_scope_id),
    )
    fingerprint = digest(
        [
            bucket,
            visible_versions(world, scope),
            [tuple(r) for r in refs],
            [(v["key"], v["version"], v["archived"]) for v in heads],
        ]
    )
    return fingerprint


def sanitize(world, scope, definition):
    """仅供编辑器显示。计算保存视图请传原定义和 strict=False，以免丢失纯手选的空集语义。"""
    config = normalize(definition)
    params = _params(world, scope)
    visible = {r[0] for r in world.execute("SELECT o.id " + _VISIBLE + _WHERE, params)}
    for name in ("include", "exclude"):
        config["match"][name] = [i for i in config["match"][name] if i in visible]
    return config


def _stamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_LOCAL).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, AttributeError):
        return ""


def _catalogue(world, params, terms, *, brief=False):
    aliases = defaultdict(list)
    for oid, name in world.execute(
        """
        SELECT a.target_object_id, a.alias FROM aliases a JOIN objects o ON o.id=a.target_object_id
        WHERE a.scope_id IN (:room,:account,:shared) AND o.status='active'
          AND (a.scope_id=o.scope_id OR o.scope_id=:shared) ORDER BY a.id
    """,
        params,
    ):
        aliases[oid].append(name)
    records, children = {}, defaultdict(set)
    for row in world.execute(_BRIEF_ROWS if brief and not terms else _ROWS, params):
        oid, kind, parent = row["id"], row["kind"], row["parent_id"]
        names = aliases[oid]
        if row["group_nickname"]:
            names.append(row["group_nickname"])
        body = row["body"].strip()
        if terms:
            # 各字段单独匹配，不能让标题尾字和正文首字拼出并不存在的关键词。
            texts = [row[k] for k in ("name", "category", "domain", "author", "book")]
            haystack = "\n".join(_key(t) for t in [*texts, *names, body] if t)
            hits = {t for t in terms if t in haystack}
        else:
            hits = set()
        href = f"/wiki/{oid}"
        if kind == "work":
            href = f"/bookshelf/{oid}"
        elif kind == "record":
            href = f"/records?record_id={oid}"
        elif kind == "chapter":
            children[parent].add(oid)
            href = f"/bookshelf/{parent}?chapter={oid}"
        sid = row["scope_id"]
        records[oid] = dict(
            id=oid,
            name=row["name"] or "未命名",
            href=href,
            kind=kind,
            hits=hits,
            summary=" ".join(body[:240].split())[:140],
            category=row["category"],
            domain=row["domain"],
            author=row["author"],
            aliases="、".join(names)[:160],
            updated=_stamp(row["updated_at"]),
            scope="本群" if sid == params["room"] else "当前账号" if sid == params["account"] else "全局共享",
            local=sid == params["room"],
            sources=row["sources"],
            items=0,
            size=row["chapter_size"] if parent else len(body),
            version=f"v{row['version']}",
        )
    for parent, ids in children.items():
        # 父项可由可见子章节内容命中。相邻知识只用于计数，不传播全文规则。
        records[parent]["size"] = sum(records[i]["size"] for i in ids)
        records[parent]["direct_hits"] = records[parent]["hits"].copy()
        for oid in ids:
            records[parent]["hits"].update(records[oid]["hits"])
    for child, parent in world.execute(
        "SELECT src_object_id,dst_object_id FROM links WHERE relation='belongs_to'"
    ):
        if child in records and parent in records:
            children[parent].add(child)
    for parent, ids in children.items():
        records[parent]["items"] = len(ids)
    return records


def facet_choices(world, scope):
    """Only use labels and counts from the currently visible objects, never global suggestions."""
    # The pickers require two fields. Do not materialize chapter text, source
    # counts and relation lists before the operator can even select a view.
    rows = list(world.execute(
        """SELECT COALESCE(e.entity_type,w.work_type,parent.work_type,'') AS category,
                  COALESCE(e.domain,k.domain,'') AS domain """
        + _VISIBLE
        + """ LEFT JOIN works w ON w.object_id=o.id AND w.scope_id=o.scope_id
              LEFT JOIN entities e ON e.object_id=o.id AND e.scope_id=o.scope_id
              LEFT JOIN memes k ON k.object_id=o.id AND k.scope_id=o.scope_id """
        + _WHERE + " ORDER BY o.id", _params(world, scope),
    ))
    result = {}
    for key, (field, _) in FACETS.items():
        counts = Counter(
            row[field] for row in rows if row[field].strip() and len(row[field]) <= 80
        )
        result[key] = dict(counts.most_common())
    return result


def automatic(rules):
    return any(rules.get(k) for k in ("kinds", "any", "all", "none", *FACETS))


def topic_terms(rules):
    """Topic labels may nominate a view during trials. Only verified object data is evidence."""
    return [word for key in ("all", "any", *FACETS) for word in rules.get(key, ())]


def facet_sets(rules):
    return {key: {_key(s) for s in rules[key]} for key in FACETS if rules.get(key)}


def mismatch(row, facets):
    return next(
        (
            FACETS[key][1]
            for key, values in facets.items()
            if _key(row[FACETS[key][0]]) not in values
        ),
        "",
    )


def _terms(config):
    return {key: [_key(v) for v in config["match"][key]] for key in ("any", "all", "none")}


def trial_members(world, scope, definitions):
    """选中的少量视图共享一次目录扫描。按现状重算，禁止按名称推断同一对象。"""
    configs = [normalize(d) for d in definitions]
    published = {}
    if any(cfg.get("membership_source") for cfg in configs):
        published, _, incomplete = published_members(world, scope)
        if incomplete:
            raise ViewError("正式分类未能完整核对，请稍后重新试查。")
    return browse_groups(world, scope, configs, published, brief=False)[2]


def _published_candidates(world, scope):
    # The registry's single alias query binds every target plus its readable scopes.
    cap = world.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(scope.readable_ids())
    return registry.candidate_metadata(world, scope, limit=cap, kinds=registry.rules.RUNTIME_KINDS)


def published_members(world, scope, *, pair=None, with_decisions=False):
    """Compute current official memberships. Pair comparisons only need two active heads."""
    params = _params(world, scope)
    if not registry.tables_ready(world):
        return {}, False, False
    settings = registry.settings_state(world, params["account"], params["room"])
    if pair is not None:
        params.update(left=pair[0], right=pair[1])
    heads = world.execute(
        """SELECT c.class_id,c.head_version,v.definition_json FROM semantic_classes c
           JOIN semantic_class_versions v ON v.class_id=c.class_id AND v.version=c.head_version
           WHERE c.account_scope_id=:account AND c.group_scope_id=:room AND v.status='active'"""
        + (" AND c.class_id IN (:left,:right)" if pair is not None else "")
        + " ORDER BY c.class_id", params
    ).fetchall()
    members = {}
    incomplete = False
    if heads:
        pool, incomplete = _published_candidates(world, scope)
        if pair is not None:
            visible = visible_versions(world, scope)
            if any(item["id"] not in visible or item["version"] != visible[item["id"]][1] for item in pool):
                incomplete = True
            pool = [item for item in pool if item["id"] in visible]
        evidence = {}
        for cid, version, raw in heads:
            try:
                definition = json.loads(raw)
                verdict = registry.rules.evaluate(definition, pool, allowed_kinds=registry.rules.RUNTIME_KINDS)
            except (ValueError, TypeError, RecursionError):
                incomplete = True
                continue
            members[cid] = dict(version=version, name=definition["name"],
                                description=definition.get("definition", "")[:120],
                                members={r["object_id"] for r in verdict["matched"]})
            decisions = definition.get("semantic", {}).get("decisions", ())
            evidence[cid] = [d for d in decisions if with_decisions or d["object_id"] in members[cid]["members"]]
            if with_decisions:
                members[cid]["decisions"] = {d["object_id"]: d for d in decisions}
                members[cid]["connections"] = definition.get("connections", [])
                members[cid]["include_when"] = definition.get("include_when", "")
                members[cid]["exclude_when"] = definition.get("exclude_when", "")
            if pair is not None:
                if verdict["stale_refs"]:
                    incomplete = True
                members[cid]["matches"] = {r["object_id"]: r for r in verdict["matched"]}
        for cid, stale in semantic_membership.stale_decisions(world, scope, evidence).items():
            head = members[cid]
            head["members"].difference_update(stale)
            if with_decisions:
                head["stale_decisions"] = stale
            if pair is not None and stale:
                incomplete = True
                for oid in stale:
                    head["matches"].pop(oid, None)
    return members, settings["enabled"], incomplete


def browse_groups(world, scope, configs, published, *, query="", brief=True):
    """One catalogue scan for the library and map. Omitted formal heads never fall back to old filters."""
    terms = {term for cfg in configs if not cfg.get("membership_source")
             for words in _terms(cfg).values() for term in words}
    needle = _key(query)
    if needle:
        terms.add(needle)
    records = _catalogue(world, _params(world, scope), terms, brief=brief)
    found = [oid for oid, row in records.items() if not needle or needle in row["hits"]]
    groups = []
    for cfg in configs:
        source = cfg.get("membership_source")
        if source:
            head = published.get(source["class_id"])
            if head is None:
                groups.append([])
                continue
            groups.append([records[oid] if brief else dict(records[oid], reason=f"跟随已发布分类 v{head['version']}")
                           for oid in sorted(head["members"]) if oid in records])
        else:
            groups.append(_matching(records, cfg, "", False, explain=not brief))
    return records, found, groups


def _select(world, scope, config, query, strict, *, metadata=None):
    source = config.get("membership_source")
    if source and source.get("kind") == "published_class":
        if not registry.tables_ready(world):
            raise ViewError("分类功能尚未安装，不能跟随已发布分类。")
        try:
            head = registry.get_class(world, int(source["class_id"]), scope.account_scope_id, scope.group_scope_id)
        except registry.ClassificationError as exc:
            raise ViewError("所跟随的分类不存在或不在当前账号群。") from None
        if head.get("status") != "active" or head.get("definition") is None:
            raise ViewError("所跟随的分类已停用，无法继续显示成员；可查看历史或切回独立浏览规则。")
        if metadata is not None:
            metadata["follow_head"] = dict(name=head["definition"]["name"], version=head["head_version"])
        pool, truncated = _published_candidates(world, scope)
        if truncated:
            raise ViewError("分类候选过多，未能完整核对，不能据此预览或保存。")
        verdict = semantic_membership.evaluate(world, scope, head["definition"], pool)
        reasons = {m["object_id"]: m["reason"] for m in verdict["matched"]}
        records = _catalogue(world, _params(world, scope), {query} if query else set())
        rows = []
        for oid, row in records.items():
            if oid not in reasons or (query and query not in row["hits"]):
                continue
            rows.append(dict(row, reason="跟随已发布分类 v" + str(head["head_version"]) +
                             ("（手选引用）" if reasons[oid] == "manual_ref" else "（规则匹配）")))
        return rows
    terms = {term for words in _terms(config).values() for term in words}
    records = _catalogue(world, _params(world, scope), terms | ({query} if query else set()))
    return _matching(records, config, query, strict)


def _matching(records, config, query, strict, *, explain=True):
    rules = config["match"]
    include, exclude = set(rules["include"]), set(rules["exclude"])
    terms = _terms(config)
    if strict and (include | exclude) - records.keys():
        raise ViewError("所选知识已归档或不在当前可见范围，请重新核对")
    manual = bool(include) and not automatic(rules)
    facets = facet_sets(rules)
    result = []
    for oid, row in records.items():
        hits = row["hits"]
        if oid in exclude or (query and query not in hits):
            continue
        if oid in include:
            reason = "按清单归入"
        else:
            if manual or (rules["kinds"] and row["kind"] not in rules["kinds"]) or mismatch(row, facets):
                continue
            if terms["any"] and hits.isdisjoint(terms["any"]):
                continue
            if not hits.issuperset(terms["all"]) or not hits.isdisjoint(terms["none"]):
                continue
            if not explain:
                result.append(row)
                continue
            words = [word for key in ("all", "any") for word in rules[key] if _key(word) in hits]
            if words:
                via_children = any(_key(word) not in row.get("direct_hits", hits) for word in words)
                reason = ("含下属章节匹配 " if via_children else "匹配 ") + "、".join(words[:3])
            elif facets:
                reason = "、".join(FACETS[k][1] + "为“" + row[FACETS[k][0]][:50] + "”" for k in facets)
            else:
                reason = KINDS.get(row["kind"], "其他") if rules["kinds"] else "符合视图条件"
        result.append(dict(row, reason=reason) if explain else row)
    return result


def members(world, scope, definition, *, strict=True) -> set[int]:
    """取完整结果身份清单，独立于当前页及临时搜索。"""
    return {r["id"] for r in _select(world, scope, normalize(definition), "", strict)}


def preview(world, scope, definition, *, query="", page=1, strict=True) -> dict:
    """按整个集合稳定排序、分页，再组合当页的分组。所有展示值只作文本。"""
    config = normalize(definition)
    if type(page) is not int or page < 1:
        raise ViewError("页码必须为正整数")
    metadata = {}
    rows = _select(world, scope, config, _key(_text(query, 200, allow_empty=True)), strict, metadata=metadata)
    sort = config["sort"]
    rows.sort(
        key=lambda r: _key(r["name"]) if sort == "name" else r[sort],
        reverse=sort != "name",
    )
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    groups = defaultdict(list)
    for row in rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        row["kind"] = KINDS.get(row["kind"], "其他")
        row["month"] = row["updated"][:7]
        group = config["group_by"]
        name = "" if group == "none" else (row[group] or "未标注")
        values = {key: str(row[key]) if row[key] != "" else "—" for key in config["fields"]}
        groups[name].append(
            dict(
                id=row["id"],
                title=row["name"],
                href=row["href"],
                values=values,
                reason=row["reason"],
            )
        )
    return dict(
        total=len(rows),
        page=page,
        pages=pages,
        groups=[{"name": k, "rows": v} for k, v in groups.items()],
        **metadata,
    )
