"""手工整理草案的共用约束。预览、送审和批准都从权威数据重新推导。"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata

from . import proposals, repo, scope_policy

MARKER = "manual_draft_v1"
PREFIX = "manual-draft:v1:"
TITLES = {"entity": "canonical_name", "meme": "term", "work": "title", "chapter": "title"}
ACTIONS = ("create_object", "update_object", "add_source", "add_alias")


class DraftError(ValueError):
    def __init__(self, message, code="invalid_draft"):
        super().__init__(message)
        self.code = code


def digest(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _identifier(value):
    return type(value) is int and 0 < value < 2**63


def _authorize(conn, account, group):
    if not _identifier(account) or not _identifier(group):
        raise DraftError("账号或群编号无效", "scope_denied")
    row = conn.execute(
        "SELECT a.enabled, g.enabled, ag.state FROM account_groups ag "
        "JOIN accounts a ON a.scope_id=ag.account_scope_id JOIN groups g ON g.scope_id=ag.group_scope_id "
        "WHERE a.scope_id=? AND g.scope_id=?",
        (account, group),
    ).fetchone()
    if not row or not scope_policy.check_account_group(*row).allowed:
        raise DraftError("账号或群不可用，请检查授权", "scope_denied")


def _evidence(conn, group, uids):
    if (
        not isinstance(uids, list)
        or not 1 <= len(uids) <= proposals.MAX_EVIDENCE
        or any(not isinstance(u, str) or not u or u != u.strip() for u in uids)
        or len(set(uids)) != len(uids)
    ):
        raise DraftError("请提供 1 到 8 条不重复的直接支持证据", "evidence_missing")
    rows = []
    for uid in uids:
        row = conn.execute(
            "SELECT msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, ts_ms, quote_uid, content "
            "FROM messages m WHERE m.msg_uid=? AND m.group_scope_id=? AND NOT EXISTS "
            "(SELECT 1 FROM accounts a WHERE a.subject_wxid=m.sender_wxid AND a.subject_wxid<>'')",
            (uid, group),
        ).fetchone()
        if not row or not row["content"].strip():
            raise DraftError("缺少可用的本群原话，不能以机器人发言或外群消息作证", "evidence_missing")
        rows.append(row)
    return sorted(rows, key=lambda row: (row["ts_ms"], row["msg_uid"]))


def _object(conn, room, kind, oid):
    if not _identifier(oid):
        raise DraftError("目标必须是现有对象的整数编号")
    table = repo.SUBTYPE_TABLES[kind]
    row = conn.execute(
        "SELECT t.*, o.version FROM " + table + " t JOIN objects o ON t.object_id=o.id "
        "WHERE o.id=? AND o.scope_id=? AND o.status='active'",
        (oid, room),
    ).fetchone()
    if not row:
        raise DraftError("找不到匹配类型的本群有效对象", "scope_denied")
    return dict(row)


def _clean_fields(kind, action, raw, rows):
    if not isinstance(raw, dict):
        raise DraftError("fields 必须是对象")
    if action == "add_source":
        if raw or len(rows) != 1:
            raise DraftError("补来源只能指定一条证据，不能修改字段")
        return {}
    if action == "add_alias":
        value = raw.get("alias")
        if (
            set(raw) != {"alias"}
            or not isinstance(value, str)
            or not 1 <= len(value.strip()) <= 200
            or any(not char.isprintable() and char != "　" for char in value.strip())
        ):
            raise DraftError("补别名只能提供 1 至 200 字的别名文本")
        value = value.strip()
        probe = alias_key(value)
        if not probe or not any(probe in normalize(row["content"]) for row in rows):
            raise DraftError("别名必须出现在本次引用的群友原话中", "unverified_alias")
        return {"alias": value}
    spec = repo.FIELD_SPECS[kind]
    allowed = set(spec["required"]) | set(spec["optional"])
    if action == "update_object":
        allowed -= repo.IMMUTABLE_COLUMNS
    if not raw or set(raw) - (allowed - {"char_count"}):
        raise DraftError("存在未允许的字段或缺少改动，请检查对象类型、身份和范围")
    fields = {}
    for key, value in raw.items():
        if key in ("work_object_id", "author_object_id"):
            if not _identifier(value):
                raise DraftError("关联作品或作者的编号无效")
        elif key == "order_no":
            if type(value) not in (int, float) or not 0 <= value < 2**63 or not math.isfinite(value):
                raise DraftError("章节序号无效")
            value = float(value)
        else:
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise DraftError("字段内容必须是非空文本，不能清空已有数据")
            if key != "content":
                value = value.strip()
        fields[key] = value
    if action == "create_object":
        required = set(spec["required"])
        if kind == "chapter":
            required.add("order_no")
        if required - fields.keys():
            raise DraftError("缺少创建字段 " + "、".join(sorted(required - fields.keys())))
    if "content" in fields:
        text = fields["content"]
        # 只有原话的连续片段或完整串联的多条原文可以进入章节正文。
        sources = [row["content"] for row in rows]
        if not (
            (len(sources) == 1 and text in sources[0])
            or text in {s.join(sources) for s in ("", "\n", "\n\n")}
        ):
            raise DraftError("章节正文必须能用证据原文逐字还原", "unverified_content")
        fields["char_count"] = len(text)
    return fields


def _dependencies(conn, group, kind, fields, current):
    deps = {}
    if kind == "chapter":
        book = _object(conn, group, "work", fields["work_object_id"])
        deps["work"] = [book["object_id"], book["version"]]
    # 旧库可能有作者但未迁移 group_members。只在实质指派作者时要求新的成员依据。
    if kind == "work" and fields.get("author_object_id") != current.get("author_object_id"):
        author = conn.execute(
            "SELECT o.id,o.version FROM group_members gm JOIN objects o ON o.id=gm.member_object_id "
            "WHERE gm.group_scope_id=? AND gm.member_object_id=? AND gm.active=1 "
            "AND o.status='active' AND o.object_type='member'",
            (group, fields["author_object_id"]),
        ).fetchone()
        if not author:
            raise DraftError("作者未关联到本群有效成员，不能直接指定作者", "scope_denied")
        deps["author"] = list(author)
    return deps


def same_name(kind, left, right):
    """同一域的同名对象需要人工核对。作者明确且不同的作品可以并存。"""
    if kind == "chapter":
        return (left.get("work_object_id"), left.get("order_no")) == (
            right.get("work_object_id"),
            right.get("order_no"),
        )

    def key(fields):
        name = normalize(str(fields.get(TITLES[kind]) or ""))
        return name.strip("《》 ") if kind == "work" else name

    if key(left) != key(right):
        return False
    field = "author_object_id" if kind == "work" else "domain"
    a, b = left.get(field), right.get(field)
    return not (a and b and normalize(str(a)) != normalize(str(b)))


def _unique(conn, group, kind, target, fields):
    column = TITLES[kind]
    table = repo.SUBTYPE_TABLES[kind]
    keys = {"chapter": "work_object_id,order_no", "work": "title,author_object_id"}.get(
        kind, column + ",domain"
    )
    for row in conn.execute(
        "SELECT t.object_id," + keys + " FROM " + table + " t JOIN objects o ON o.id=t.object_id "
        "WHERE o.scope_id=? AND o.status='active' AND o.id IS NOT ?",
        (group, target),
    ):
        if same_name(kind, fields, dict(row)):
            raise DraftError("已有同名知识或同一章序，请核对知识 #" + str(row[0]), "duplicate_name")
    if kind != "chapter":
        for row in conn.execute(
            "SELECT a.alias,a.target_object_id FROM aliases a JOIN objects o ON o.id=a.target_object_id "
            "WHERE a.scope_id=? AND o.scope_id=? AND o.status='active' AND o.object_type=? AND o.id IS NOT ?",
            (group, group, kind, target),
        ):
            if same_name(kind, fields, {column: row[0]}):
                raise DraftError("该名称已作为知识 #" + str(row[1]) + " 的别名使用", "duplicate_name")


def alias_key(text):
    return normalize(str(text or "")).strip("《》 ")


def _check_alias(conn, account, group, target, alias):
    """只比较当前能看见的知识与别名，不将外群名称或其存在性暴露给本群。"""
    ids = (account, group, repo.global_scope_id(conn))
    key = alias_key(alias)
    canonical = conn.execute(
        """
        SELECT o.id,COALESCE(w.title, c.title, e.canonical_name, m.term, b.display_name, ep.topic_title)
        FROM objects o LEFT JOIN works w ON o.id=w.object_id
        LEFT JOIN chapters c ON o.id=c.object_id
        LEFT JOIN objects parent ON parent.id=c.work_object_id
        LEFT JOIN entities e ON o.id=e.object_id LEFT JOIN memes m ON o.id=m.object_id
        LEFT JOIN members b ON o.id=b.object_id LEFT JOIN episodes ep ON o.id=ep.object_id
        WHERE o.scope_id IN (?,?,?) AND o.status='active'
        AND (o.object_type!='chapter' OR (parent.status='active' AND parent.scope_id=o.scope_id))
    """,
        ids,
    )
    aliases = conn.execute(
        """
        SELECT a.target_object_id,a.alias FROM aliases a JOIN objects o ON a.target_object_id=o.id
        WHERE a.scope_id IN (?,?,?) AND o.scope_id IN (?,?,?) AND o.status='active'
    """,
        (*ids, *ids),
    )
    for source in (canonical, aliases):
        for oid, text in source:
            if key != alias_key(text):
                continue
            if oid == target:
                raise DraftError("该对象已使用此名称，无需重复补充", "no_change")
            raise DraftError("别名已指向其他可见知识，请先核对同名对象", "alias_conflict")


def fingerprint(group, kind, action, target, base, payload):
    fields = payload.get("fields", payload)
    normalized = {
        k: normalize(v) if isinstance(v, str) and k not in ("content", "msg_uid") else v
        for k, v in fields.items()
    }
    if action == "add_alias":
        normalized["alias"] = alias_key(normalized.get("alias"))
    if type(normalized.get("order_no")) is int:
        normalized["order_no"] = float(normalized["order_no"])
    return digest([group, kind, action, target, base, normalized])


def change(conn, account, group, *, action, kind, target, fields, evidence):
    """只读。返回可表示为当前正式提案的最小变更和证据版本。"""
    _authorize(conn, account, group)
    if action not in ACTIONS or not isinstance(kind, str) or kind not in TITLES:
        raise DraftError("当前仅支持本群词条、梗、作品、章节的新建、修改、补别名或补来源")
    if (action == "create_object") != (target is None):
        raise DraftError("新建不指定目标，其他操作必须指定目标")
    current = _object(conn, group, kind, target) if target is not None else {}
    base = current.get("version")
    rows = _evidence(conn, group, evidence)
    patch = _clean_fields(kind, action, fields, rows)
    state = {**current, **patch}
    dependencies = _dependencies(conn, group, kind, state, current)
    if action == "add_alias":
        _check_alias(conn, account, group, target, patch["alias"])
        payload = {"alias": patch["alias"], "scope_id": group}
        before, after = {}, {"alias": patch["alias"], "match_mode": "exact"}
    elif action == "add_source":
        if conn.execute(
            "SELECT 1 FROM object_sources WHERE object_id=? AND msg_uid=?", (target, evidence[0])
        ).fetchone():
            raise DraftError("该条原话已关联，无需再补", "no_change")
        payload = {"msg_uid": evidence[0], "source_role": "evidence"}
        before, after = {}, payload.copy()
    else:
        changed = {k: v for k, v in patch.items() if v != current.get(k)}
        if "content" not in changed:
            changed.pop("char_count", None)
        if not changed:
            raise DraftError("与现有知识相同，没有新增内容", "no_change")
        if not current or changed.keys() & {TITLES[kind], "order_no", "domain", "author_object_id"}:
            _unique(conn, group, kind, target, state)
        before = {k: current[k] for k in changed} if current else {}
        after = changed
        payload = {"fields": changed}
        if action == "create_object":
            payload.update(object_type=kind, scope_id=group)
    return dict(
        action=action,
        kind=kind,
        target=target,
        base_version=base,
        payload=payload,
        title=state.get(TITLES[kind]) or f"章节 {state.get('order_no')}",
        before=before,
        after=after,
        evidence=evidence,
        dependencies=dependencies,
        account=account,
        group=group,
        source_hashes={r["msg_uid"]: digest(dict(r, robot=0)) for r in rows},
        fingerprint=fingerprint(group, kind, action, target, base, payload),
    )


def guard(draft):
    # 重复识别容忍大小写和空白变化，批准时必须校验确切的变更及旧值。
    keys = ("account", "group", "kind", "fingerprint", "dependencies", "source_hashes")
    meta = {**{k: draft[k] for k in keys}, "exact": digest([draft["before"], draft["payload"]])}
    if "review_guard" in draft:
        meta["review_guard"] = draft["review_guard"]
    return meta


def _verify_sequence(conn, meta, trial, action, proof):
    """Both neighbours are context only. Bind their current versions and group, never attach them."""
    assessment = trial.get("alignment") if isinstance(trial, dict) else None
    work = meta.get("dependencies", {}).get("work")
    neighbors = proof["neighbors"]
    context = proof.get("context")
    if (
        action != "create_object"
        or meta.get("kind") != "chapter"
        or not isinstance(assessment, dict)
        or type(assessment.get("order")) is not int
        or assessment.get("result") != "supported"
        or set(proof) != {"stamp", "context", "neighbors"}
        or proof["stamp"] != digest(assessment)
        or not isinstance(work, list)
        or len(work) != 2
        or not isinstance(neighbors, list)
        or len(neighbors) != 2
        or not isinstance(context, dict)
        or len(context) != 2
        or len(meta["source_hashes"]) != 1
        or not set(context).isdisjoint(meta["source_hashes"])
    ):
        raise DraftError("缺项核对记录不完整，请重新对照目录", "draft_changed")
    rows = _evidence(conn, meta["group"], list(context))
    if {r["msg_uid"]: digest(dict(r, robot=0)) for r in rows} != context:
        raise DraftError("相邻原帖已有变化，请重新对照目录", "evidence_changed")
    for offset, reference in zip((-1, 1), neighbors):
        if (
            not isinstance(reference, list)
            or len(reference) != 2
            or not all(_identifier(n) for n in reference)
        ):
            raise DraftError("相邻目录条目不明确，请重新核对", "draft_changed")
        current = _object(conn, meta["group"], "chapter", reference[0])
        if (
            current["version"] != reference[1]
            or current["work_object_id"] != work[0]
            or current["order_no"] != assessment["order"] + offset
        ):
            raise DraftError("相邻目录条目有更新，请重新核对", "draft_changed")


def verify_review(conn, meta, trial, action):
    """补证时作为背景的原话只核对版本，不列作证据，不增加正式来源。"""
    if "review_guard" not in meta:
        return
    check = trial.get("source_check") if isinstance(trial, dict) else None
    proof = meta["review_guard"]
    if isinstance(proof,dict) and "neighbors" in proof:
        return _verify_sequence(conn,meta,trial,action,proof)
    if (action != "add_source" or not isinstance(check, dict) or check.get("result") != "supported"
            or not isinstance(proof, dict) or proof.get("stamp") != digest(check)
            or not isinstance(proof.get("context"), dict) or len(proof["context"]) > 7
            or len(meta["source_hashes"]) != 1
            or not set(proof["context"]).isdisjoint(meta["source_hashes"])):
        raise DraftError("原话核验记录已变化，请重新核对", "draft_changed")
    if proof["context"]:
        rows = _evidence(conn, meta["group"], list(proof["context"]))
        if {r["msg_uid"]:digest(dict(r,robot=0)) for r in rows} != proof["context"]:
            raise DraftError("核对时的背景消息已变化，请重新整理", "evidence_changed")


def key(meta):
    return PREFIX + digest(meta)


def validate_binding(conn, group, run_id):
    if (
        not isinstance(run_id, str)
        or not conn.execute(
            "SELECT 1 FROM curator_runs WHERE run_id=? AND scope_id=? AND trigger='manual'", (run_id, group)
        ).fetchone()
    ):
        raise DraftError("缺少与本群关联的手动整理记录", "scope_denied")


def reconstruct(conn, account, group, action, kind, target, payload, uids):
    fields = {"alias": payload.get("alias")} if action == "add_alias" else dict(payload.get("fields", {}))
    fields.pop("char_count", None)
    fresh = change(
        conn, account, group, action=action, kind=kind, target=target, fields=fields, evidence=uids
    )
    if fresh["payload"] != payload:
        raise DraftError("变更内容与预览不符，请重新核对", "draft_changed")
    return fresh


def guarded(proposal):
    return str(proposal.get("idempotency_key", "")).startswith(PREFIX) or (
        isinstance(proposal.get("diff"), dict) and MARKER in proposal["diff"]
    )


def verify_approval(conn, proposal):
    """在审批事务内重建受保护的提案，拒绝已变更的来源、父版本和目标范围。"""
    meta = proposal["diff"].get(MARKER) if isinstance(proposal["diff"], dict) else None
    if not isinstance(meta, dict) or key(meta) != proposal["idempotency_key"]:
        raise DraftError("提案核对信息不完整，需重新整理", "draft_changed")
    validate_binding(conn, meta["group"], proposal["run_id"])
    rows = conn.execute(
        "SELECT msg_uid,evidence_role,excerpt FROM proposal_evidence "
        "WHERE proposal_id=? ORDER BY source_order",
        (proposal["id"],),
    ).fetchall()
    if any(r["evidence_role"] != "support" for r in rows):
        raise DraftError("提案含非直接支持的来源", "evidence_changed")
    fresh = reconstruct(
        conn,
        meta["account"],
        meta["group"],
        proposal["action_type"],
        meta["kind"],
        proposal["target_object_id"],
        proposal["payload"],
        [r[0] for r in rows],
    )
    if any(
        conn.execute(
            "SELECT substr(content,1,?) FROM messages WHERE msg_uid=?", (proposals.EXCERPT_MAX_CHARS, r[0])
        ).fetchone()[0]
        != r["excerpt"]
        for r in rows
    ):
        raise DraftError("提案证据摘录已变化，请重新核对", "evidence_changed")
    if "review_guard" in meta:
        verify_review(conn, meta, proposal["diff"].get("trial"), proposal["action_type"])
        fresh["review_guard"] = meta["review_guard"]
    if guard(fresh) != meta or fresh["base_version"] != proposal["base_version"]:
        raise DraftError("证据、版本或关联对象已变化，需重新整理", "draft_changed")
    return fresh


def attach_sources(conn, draft, oid, now):
    """随已批准的创建或更新一起写入，不另升版本，不重复生成 outbox。"""
    if draft["action"] == "add_source":
        return [draft["payload"]["msg_uid"]]  # _apply 已经写入该来源并更新版本
    start = conn.execute(
        "SELECT COALESCE(MAX(source_order),-1)+1 FROM object_sources WHERE object_id=?", (oid,)
    ).fetchone()[0]
    role = "chapter_part" if draft["kind"] == "chapter" and "content" in draft["after"] else "evidence"
    added = []
    for uid in draft["source_hashes"]:
        # 由证据实际群和落地对象实际群执行同一份 ScopePolicy。
        row = conn.execute(
            "SELECT s.scope_type,o.scope_id,m.group_scope_id FROM objects o "
            "JOIN scopes s ON o.scope_id=s.id JOIN messages m ON m.msg_uid=? WHERE o.id=?",
            (uid, oid),
        ).fetchone()
        if not row or not scope_policy.check_source(*row, False).allowed:
            raise DraftError("来源范围与目标不符", "scope_denied")
        if conn.execute(
            "SELECT 1 FROM object_sources WHERE object_id=? AND msg_uid=?", (oid, uid)
        ).fetchone():
            continue
        conn.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) "
            "VALUES(?,?,?,?,?)",
            (oid, uid, role, start + len(added), now),
        )
        added.append(uid)
    return added
