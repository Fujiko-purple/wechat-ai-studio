"""ontology.integrity · 本体与作用域完整性巡检。

状态：M0 实现（母文档 §9.2 可离线检查的项 + §9.3 全部）。

职责：
- check_ontology_integrity(conn)：对象与子表、固定关系、血缘的双向一致性
- check_scope_integrity(conn)：作用域、账号群关系、别名/链接/来源是否合规
- 输出机器可读 JSON：{ok, errors[], warnings[], stats{}}

不做：
- 不静默修复任何数据（§9.2）
- 不改状态、不写库（全程只读查询）

拆分原则：取数用只读 SQL（薄），判定尽量调用 scope_policy 的纯函数（厚），
这样规则只有一份实现，巡检与在线路径不会各写一套。

契约：docs/contracts/scope-policy.md、docs/contracts/database-schema.md；母文档 §9.2、§9.3
"""
from __future__ import annotations

from . import scope_policy as sp

SUBTYPE_TABLES = (
    ("member", "members"),
    ("work", "works"),
    ("chapter", "chapters"),
    ("entity", "entities"),
    ("meme", "memes"),
    ("episode", "episodes"),
    ("record", "records"),
)

#: 子表里表示作用域的列名（episodes 用 group_scope_id 兼任）。
SCOPE_COLUMN = {"episodes": "group_scope_id"}


def _issue(code: str, message: str, detail=None) -> dict:
    return {"code": code, "level": "error", "message": message, "detail": detail or {}}


def _report(errors, warnings, stats) -> dict:
    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}


def _ids(conn, sql, params=()):
    return [r[0] for r in conn.execute(sql, params).fetchall()]


def global_scope_id(conn):
    row = conn.execute("SELECT id FROM scopes WHERE scope_type = ?", ("global",)).fetchone()
    return int(row[0]) if row else None


def check_ontology_integrity(conn) -> dict:
    """§9.2 的双向一致性巡检（第 8 项属检索层，见 stats 说明）。"""
    errors, warnings, stats = [], [], {}

    objects = {
        r[0]: {"type": r[1], "scope": r[2], "status": r[3]}
        for r in conn.execute("SELECT id, object_type, scope_id, status FROM objects").fetchall()
    }
    stats["objects"] = len(objects)
    present_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    seen = {}
    for object_type, table in SUBTYPE_TABLES:
        # v8 新增的 record 子表在旧版库/逐步升级检查时可能尚不存在；旧六表保持原严格检查。
        if table == "records" and table not in present_tables:
            continue
        col = SCOPE_COLUMN.get(table, "scope_id")
        rows = conn.execute(
            "SELECT object_id, object_type, " + col + " FROM " + table
        ).fetchall()
        stats["subtype_" + table] = len(rows)
        for object_id, sub_type, sub_scope in rows:
            seen.setdefault(object_id, []).append(object_type)
            parent = objects.get(object_id)
            if parent is None:
                errors.append(_issue(
                    "subtype_without_object",
                    "子表有行但 objects 中不存在该对象",
                    {"table": table, "object_id": object_id},
                ))
                continue
            if sub_type != object_type or parent["type"] != object_type:
                errors.append(_issue(
                    "object_subtype_type_mismatch",
                    "子表的 object_type 与 objects.object_type 不一致",
                    {"table": table, "object_id": object_id, "sub_type": sub_type, "objects_type": parent["type"]},
                ))
            if sub_scope != parent["scope"]:
                errors.append(_issue(
                    "object_subtype_scope_mismatch",
                    "子表作用域与 objects.scope_id 不一致",
                    {"table": table, "object_id": object_id, "sub_scope": sub_scope, "objects_scope": parent["scope"]},
                ))

    for object_id, tables in seen.items():
        if len(tables) > 1:
            errors.append(_issue(
                "object_multiple_subtypes",
                "同一对象出现在多张子表",
                {"object_id": object_id, "tables": tables},
            ))

    for object_id, parent in objects.items():
        if object_id not in seen:
            errors.append(_issue(
                "object_missing_subtype",
                "objects 行没有对应子表记录",
                {"object_id": object_id, "object_type": parent["type"]},
            ))

    # 4 Member 必须在 Global
    bad_members = _ids(
        conn,
        "SELECT m.object_id FROM members m JOIN scopes s ON s.id = m.scope_id WHERE s.scope_type <> ?",
        ("global",),
    )
    if bad_members:
        errors.append(_issue("member_not_global", "Member 不在 Global Scope", {"count": len(bad_members), "sample": bad_members[:10]}))

    # 5 Chapter 与 Work 同 scope
    bad_chapters = _ids(
        conn,
        "SELECT c.object_id FROM chapters c JOIN works w ON w.object_id = c.work_object_id WHERE c.scope_id <> w.scope_id",
    )
    if bad_chapters:
        errors.append(_issue("chapter_work_scope_mismatch", "Chapter 与 Work 的作用域不一致", {"count": len(bad_chapters), "sample": bad_chapters[:10]}))

    # 6 Episode 的 group_scope 与对象 scope 一致
    bad_episodes = _ids(
        conn,
        "SELECT e.object_id FROM episodes e JOIN objects o ON o.id = e.object_id WHERE e.group_scope_id <> o.scope_id",
    )
    if bad_episodes:
        errors.append(_issue("episode_scope_mismatch", "Episode 的群作用域与对象作用域不一致", {"count": len(bad_episodes), "sample": bad_episodes[:10]}))

    # 7 Work 作者必须指向 Member
    bad_authors = _ids(
        conn,
        "SELECT w.object_id FROM works w WHERE w.author_object_id IS NOT NULL"
        " AND w.author_object_id NOT IN (SELECT object_id FROM members)",
    )
    if bad_authors:
        errors.append(_issue("work_author_not_member", "Work 的作者不是 Member 对象", {"count": len(bad_authors), "sample": bad_authors[:10]}))

    # 9 孤儿关系 / 别名 / 来源
    orphan_rules = (
        ("orphan_link", "SELECT id FROM links WHERE src_object_id NOT IN (SELECT id FROM objects)"
         " OR dst_object_id NOT IN (SELECT id FROM objects)"),
        ("orphan_alias", "SELECT id FROM aliases WHERE target_object_id NOT IN (SELECT id FROM objects)"),
        ("orphan_object_source", "SELECT msg_uid FROM object_sources WHERE object_id NOT IN (SELECT id FROM objects)"
         " OR msg_uid NOT IN (SELECT msg_uid FROM messages)"),
        ("orphan_proposal_evidence", "SELECT msg_uid FROM proposal_evidence WHERE proposal_id NOT IN (SELECT id FROM proposals)"
         " OR msg_uid NOT IN (SELECT msg_uid FROM messages)"),
    )
    for code, sql in orphan_rules:
        found = _ids(conn, sql)
        if found:
            errors.append(_issue(code, "存在指向不存在目标的引用", {"count": len(found), "sample": found[:10]}))

    stats["note_archived_not_indexed"] = "§9.2-8 属检索层，由 check_index_integrity 与 check_outbox_cursor_integrity 覆盖"
    tables = present_tables
    if {"semantic_classes", "semantic_class_versions", "classification_settings"} <= tables:
        from . import classification_rules
        bad_heads = _ids(conn, "SELECT c.class_id FROM semantic_classes c WHERE c.head_version < 1 OR NOT EXISTS (SELECT 1 FROM semantic_class_versions v WHERE v.class_id=c.class_id AND v.version=c.head_version)")
        if bad_heads:
            errors.append(_issue("classification_head_missing", "正式分类的 head_version 没有对应版本", {"count": len(bad_heads), "sample": bad_heads[:10]}))
        bad_bindings = _ids(conn, "SELECT c.class_id FROM semantic_classes c LEFT JOIN account_groups ag ON ag.account_scope_id=c.account_scope_id AND ag.group_scope_id=c.group_scope_id WHERE ag.account_scope_id IS NULL")
        if bad_bindings:
            errors.append(_issue("classification_binding_missing", "正式分类缺少账号群授权关系", {"count": len(bad_bindings), "sample": bad_bindings[:10]}))
        bad_defs = []
        for cid, ver, raw in conn.execute("SELECT class_id, version, definition_json FROM semantic_class_versions").fetchall():
            try:
                classification_rules.normalize_definition(__import__("json").loads(raw))
            except Exception:
                bad_defs.append([cid, ver])
        if bad_defs:
            errors.append(_issue("classification_definition_invalid", "分类定义损坏或不满足 v1 规则", {"count": len(bad_defs), "sample": bad_defs[:10]}))
        stats["semantic_classes"] = conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0]
        stats["semantic_class_versions"] = conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0]
        if "classification_lineage" in tables:
            orphan_lineage = _ids(conn, "SELECT id FROM classification_lineage l WHERE NOT EXISTS (SELECT 1 FROM proposals p WHERE p.id=l.proposal_id) OR NOT EXISTS (SELECT 1 FROM semantic_classes c WHERE c.class_id=l.source_class_id) OR NOT EXISTS (SELECT 1 FROM semantic_classes c WHERE c.class_id=l.target_class_id)")
            if orphan_lineage:
                errors.append(_issue("classification_lineage_orphan", "分类血缘指向不存在的提案或分类", {"count": len(orphan_lineage), "sample": orphan_lineage[:10]}))
            stats["classification_lineage"] = conn.execute("SELECT COUNT(*) FROM classification_lineage").fetchone()[0]

    if {"field_templates", "field_template_versions", "records"} <= tables:
        from . import field_templates as ft
        from . import records as rec_mod
        bad_heads = _ids(conn, "SELECT t.template_id FROM field_templates t WHERE t.head_version < 1 OR NOT EXISTS (SELECT 1 FROM field_template_versions v WHERE v.template_id=t.template_id AND v.version=t.head_version)")
        if bad_heads:
            errors.append(_issue("template_head_missing", "字段模板的 head_version 没有对应版本", {"count": len(bad_heads), "sample": bad_heads[:10]}))
        bad_bindings = _ids(conn, "SELECT t.template_id FROM field_templates t LEFT JOIN account_groups ag ON ag.account_scope_id=t.account_scope_id AND ag.group_scope_id=t.group_scope_id WHERE ag.account_scope_id IS NULL")
        if bad_bindings:
            errors.append(_issue("template_binding_missing", "字段模板缺少账号群授权关系", {"count": len(bad_bindings), "sample": bad_bindings[:10]}))
        bad_defs = []
        definitions = {}
        for tid, ver, raw in conn.execute("SELECT template_id, version, definition_json FROM field_template_versions").fetchall():
            try:
                definitions[(int(tid), int(ver))] = ft.normalize_definition(__import__("json").loads(raw))
            except Exception:
                bad_defs.append([tid, ver])
        if bad_defs:
            errors.append(_issue("template_definition_invalid", "字段模板定义损坏或不满足 v1 规则", {"count": len(bad_defs), "sample": bad_defs[:10]}))
        bad_records = _ids(conn, "SELECT r.object_id FROM records r JOIN objects o ON o.id=r.object_id LEFT JOIN field_templates t ON t.template_id=r.template_id LEFT JOIN field_template_versions v ON v.template_id=r.template_id AND v.version=r.template_version WHERE o.object_type<>'record' OR o.scope_id<>r.scope_id OR t.template_id IS NULL OR t.group_scope_id<>o.scope_id OR v.template_id IS NULL")
        if bad_records:
            errors.append(_issue("record_template_binding_invalid", "记录绑定了缺失、损坏或跨群的字段模板版本", {"count": len(bad_records), "sample": bad_records[:10]}))
        bad_values = []
        for oid, scope_id, tid, tver, values_json in conn.execute(
            "SELECT r.object_id,r.scope_id,r.template_id,r.template_version,r.values_json FROM records r JOIN objects o ON o.id=r.object_id WHERE o.object_type='record'"
        ).fetchall():
            definition = definitions.get((int(tid), int(tver)))
            if definition is None:
                continue
            try:
                parsed = __import__("json").loads(values_json)
                account_row = conn.execute("SELECT account_scope_id FROM field_templates WHERE template_id=?", (int(tid),)).fetchone()
                rec_mod.validate_values(conn, definition, parsed, scope_id=int(scope_id),
                                        account_scope_id=int(account_row[0]) if account_row else None, check_refs=False)
            except Exception:
                bad_values.append(int(oid))
        if bad_values:
            errors.append(_issue("record_values_invalid", "通用记录的 values 不符合其绑定的模板版本", {"count": len(bad_values), "sample": bad_values[:10]}))
        stats["field_templates"] = conn.execute("SELECT COUNT(*) FROM field_templates").fetchone()[0]
        stats["field_template_versions"] = conn.execute("SELECT COUNT(*) FROM field_template_versions").fetchone()[0]
        stats["records"] = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]

    return _report(errors, warnings, stats)


def check_scope_integrity(conn) -> dict:
    """§9.3 的作用域巡检。"""
    errors, warnings, stats = [], [], {}
    gid = global_scope_id(conn)
    stats["global_scope_id"] = gid

    # 1 必须且只有一条 Global Scope
    n_global = conn.execute("SELECT COUNT(*) FROM scopes WHERE scope_type = ?", ("global",)).fetchone()[0]
    stats["global_scopes"] = n_global
    if n_global != 1:
        errors.append(_issue("global_scope_count", "Global Scope 必须恰好一条", {"count": n_global}))

    # 2 / 3 Scope 与子表一一对应
    for kind, table, key_col in (("account", "accounts", "account_id"), ("group", "groups", "wx_group_id")):
        missing = _ids(
            conn,
            "SELECT s.id FROM scopes s LEFT JOIN " + table + " t ON t.scope_id = s.id"
            " WHERE s.scope_type = ? AND t.scope_id IS NULL",
            (kind,),
        )
        if missing:
            errors.append(_issue(kind + "_scope_missing_row", "scope 存在但缺少对应子表行", {"count": len(missing), "sample": missing[:10]}))
        extra = _ids(
            conn,
            "SELECT t.scope_id FROM " + table + " t JOIN scopes s ON s.id = t.scope_id WHERE s.scope_type <> ?",
            (kind,),
        )
        if extra:
            errors.append(_issue(kind + "_scope_type_mismatch", "子表行挂到了错误类型的 scope", {"count": len(extra), "sample": extra[:10]}))
        stats[kind + "_scopes"] = conn.execute("SELECT COUNT(*) FROM scopes WHERE scope_type = ?", (kind,)).fetchone()[0]

    # 4 scope_key 与业务主键一致
    mismatch = _ids(
        conn,
        "SELECT t.scope_id FROM " + "accounts" + " t JOIN scopes s ON s.id = t.scope_id"
        " WHERE s.scope_key <> t.account_id",
    )
    mismatch += _ids(
        conn,
        "SELECT t.scope_id FROM " + "groups" + " t JOIN scopes s ON s.id = t.scope_id"
        " WHERE s.scope_key <> t.wx_group_id",
    )
    if mismatch:
        errors.append(_issue("scope_key_mismatch", "scope_key 与账号/群主键不一致", {"count": len(mismatch), "sample": mismatch[:10]}))

    # 5 account_groups 两端类型正确
    bad_links = conn.execute(
        "SELECT ag.account_scope_id, ag.group_scope_id FROM account_groups ag"
        " JOIN scopes a ON a.id = ag.account_scope_id"
        " JOIN scopes g ON g.id = ag.group_scope_id"
        " WHERE a.scope_type <> ? OR g.scope_type <> ?",
        ("account", "group"),
    ).fetchall()
    if bad_links:
        errors.append(_issue("account_group_type_mismatch", "account_groups 连接了错误类型的 scope", {"count": len(bad_links), "sample": [tuple(r) for r in bad_links[:10]]}))

    # 6 group_members 指向 Global Member
    bad_gm = _ids(
        conn,
        "SELECT gm.member_object_id FROM group_members gm"
        " JOIN members m ON m.object_id = gm.member_object_id"
        " JOIN scopes s ON s.id = m.scope_id WHERE s.scope_type <> ?",
        ("global",),
    )
    if bad_gm:
        errors.append(_issue("group_member_not_global", "group_members 指向了非 Global 的 Member", {"count": len(bad_gm), "sample": bad_gm[:10]}))

    # 7 objects 的 scope 必须存在
    bad_objects = _ids(conn, "SELECT o.id FROM objects o LEFT JOIN scopes s ON s.id = o.scope_id WHERE s.id IS NULL")
    if bad_objects:
        errors.append(_issue("object_scope_missing", "objects 引用了不存在的 scope", {"count": len(bad_objects), "sample": bad_objects[:10]}))

    # 8 别名 / 链接 / 来源符合 ScopePolicy（调用纯函数，规则只有一份实现）
    if gid is not None:
        for alias_id, alias_scope, alias_type, target_scope in conn.execute(
            "SELECT al.id, al.scope_id, s.scope_type, o.scope_id FROM aliases al"
            " JOIN scopes s ON s.id = al.scope_id JOIN objects o ON o.id = al.target_object_id"
        ).fetchall():
            decision = sp.check_alias(alias_type, alias_scope, target_scope, gid)
            if not decision:
                errors.append(_issue(
                    "alias_scope_violation",
                    "别名指向违反 ScopePolicy：" + decision.message,
                    {"alias_id": alias_id, "policy": decision.code},
                ))

        for link_id, src_scope, dst_scope in conn.execute(
            "SELECT l.id, so.scope_id, dobj.scope_id FROM links l"
            " JOIN objects so ON so.id = l.src_object_id"
            " JOIN objects dobj ON dobj.id = l.dst_object_id"
        ).fetchall():
            decision = sp.check_link(src_scope, dst_scope, gid)
            if not decision:
                errors.append(_issue(
                    "link_scope_violation",
                    "Link 违反 ScopePolicy：" + decision.message,
                    {"link_id": link_id, "policy": decision.code},
                ))

        authorized = {}
        for account_scope, group_scope in conn.execute(
            "SELECT account_scope_id, group_scope_id FROM account_groups WHERE state = ?", ("active",)
        ).fetchall():
            authorized.setdefault(account_scope, set()).add(group_scope)

        for object_id, msg_uid, approved, object_scope, scope_type, msg_group in conn.execute(
            "SELECT os.object_id, os.msg_uid, os.sharing_approved, o.scope_id, s.scope_type, m.group_scope_id"
            " FROM object_sources os JOIN objects o ON o.id = os.object_id"
            " JOIN scopes s ON s.id = o.scope_id JOIN messages m ON m.msg_uid = os.msg_uid"
        ).fetchall():
            decision = sp.check_source(
                scope_type, object_scope, msg_group, bool(approved),
                authorized.get(object_scope, set()),
            )
            if not decision:
                errors.append(_issue(
                    "source_scope_violation",
                    "来源关系违反 ScopePolicy：" + decision.message,
                    {"object_id": object_id, "msg_uid": msg_uid, "policy": decision.code},
                ))

    return _report(errors, warnings, stats)
