"""ontology.repo · 唯一写入口 Repository。

状态：W1 实现（母文档 §9.1；表结构见 docs/contracts/database-schema.md §2.2/§2.4/§2.6）。

职责：
- create_object：objects + 对应子表 + outbox 事件在**同一个事务**里落地
- update_object：WHERE id=? AND version=? 乐观锁；成功后 version+1 并写 outbox upsert
- archive_object：status='archived' + version+1 并写 outbox archive（软归档，不物理删除）
- get_object：objects 与子表合并成一份 dict
- 读写前一律先过 scope_policy 的纯函数判定；拒绝时抛 ScopeDenied（带稳定 code）

不做：
- 不允许业务模块绕过本模块单独写 objects 或子表（§9.1）
- 不重写作用域规则：判定只调用 scope_policy，规则只有一份实现（巡检与在线路径共用）
- 不做物理删除、不写 audit_logs 与 proposals（分别属 ontology.audit / ontology.proposals）
- 不连网络、不调 LLM、不读文件；唯一的外部状态是注入的连接

行为约定：
- 事务内失败必须整体回滚：不允许出现「objects 有行、子表没有」或「对象在、outbox 残留」；
- 数据库层的拒绝（外键 / CHECK / UNIQUE）转成 OntologyViolation，不向调用方泄漏 sqlite3 异常；
- 同一连接上已经开着事务时，本模块退化为 SAVEPOINT，不误提交外层事务。

契约：母文档 §9.1、§9.2；docs/contracts/database-schema.md；docs/contracts/scope-policy.md
"""
from __future__ import annotations

import contextlib
import itertools
import json
import sqlite3

from ..storage.schema_world import utc_now_iso
from . import scope_policy as sp

#: 允许创建的对象类型（与 objects.object_type 的 CHECK 一致）。
OBJECT_TYPES = ("member", "work", "chapter", "entity", "meme", "episode", "record")

#: object_type -> 子表名。
SUBTYPE_TABLES = {
    "member": "members",
    "work": "works",
    "chapter": "chapters",
    "entity": "entities",
    "meme": "memes",
    "episode": "episodes",
    "record": "records",
}

#: 子表的字段规格：required = 无默认值的 NOT NULL 列（创建时必须给）；
#: optional = 调用方可选填、由数据库默认值兜底的列。
#: 注意：object_id / object_type / scope_id / scope_type / group_scope_id 由本模块填写，
#: 不在下面任何一份规格里，调用方传入即视为非法列。
FIELD_SPECS = {
    "member": {
        "table": "members",
        "required": ("display_name",),
        "optional": ("wxid", "profile_summary"),
    },
    "work": {
        "table": "works",
        "required": ("title",),
        "optional": ("work_type", "author_object_id", "overview", "worldview_summary"),
    },
    "chapter": {
        "table": "chapters",
        "required": ("work_object_id", "content"),
        "optional": ("order_no", "title", "chapter_summary", "char_count"),
    },
    "entity": {
        "table": "entities",
        "required": ("canonical_name", "entity_type"),
        "optional": ("domain", "summary", "detail"),
    },
    "meme": {
        "table": "memes",
        "required": ("term",),
        "optional": ("domain", "meaning", "usage_context", "origin_summary"),
    },
    "episode": {
        "table": "episodes",
        "required": ("start_ts_ms", "end_ts_ms", "transcript"),
        # group_scope_id 必须等于对象 scope（§5.2）；允许显式传入是为了让判定有输入，
        # 不传则直接等于 scope_id。
        "optional": ("topic_title", "summary", "group_scope_id"),
    },
    # W2：通用记录额外使用固定 object_type='record'，values 按绑定的不可变模板版本校验。
    "record": {
        "table": "records",
        "required": ("template_id", "template_version", "title", "summary", "values"),
        "optional": (),
    },
}

#: 子表里「决定身份与作用域」的列：创建时由本模块填写，更新时一律不允许改。
#: 改作用域等于换身份，必须走「归档 + 新建」，不能靠 UPDATE 悄悄搬家。
IMMUTABLE_COLUMNS = frozenset({
    "object_id", "object_type", "scope_id", "scope_type", "group_scope_id", "work_object_id",
    "template_id", "template_version",
})

#: 各类型子表中 NOT NULL 且无默认值的列：更新时不允许写 None。
NOT_NULL_COLUMNS = {
    "member": frozenset({"display_name"}),
    "work": frozenset({"title"}),
    "chapter": frozenset({"work_object_id", "content"}),
    "entity": frozenset({"canonical_name", "entity_type"}),
    "meme": frozenset({"term"}),
    "episode": frozenset({"group_scope_id", "start_ts_ms", "end_ts_ms", "transcript"}),
    "record": frozenset({"title", "summary", "values"}),
}

_SAVEPOINT_SEQ = itertools.count(1)


# ---------------------------------------------------------------- 异常


class RepositoryError(Exception):
    """Repository 各类拒绝的基类。code 是稳定字符串，可直接写进 Trace 与审计。"""

    code = "repository_error"

    def __init__(self, message="", *, code=None, detail=None):
        if code is not None:
            self.code = code
        self.message = message or self.code
        self.detail = dict(detail or {})
        super().__init__(self.code + ": " + self.message)


class OntologyViolation(RepositoryError):
    """本体/数据库约束被违反（复合外键、CHECK、UNIQUE 等）。不得重试、不得降级写入。"""

    code = "ontology_violation"


class ScopeDenied(RepositoryError):
    """ScopePolicy 判定拒绝。code 直接取自 scope_policy 的 Decision。"""

    code = "scope_denied"


class VersionConflict(RepositoryError):
    """乐观锁不匹配：对象当前 version 与调用方 expected_version 不一致。"""

    code = "version_conflict"


# ---------------------------------------------------------------- 事务


@contextlib.contextmanager
def transaction(conn):
    """在一个事务里执行本模块的写入。

    连接工厂（storage.db.connect）用的是 autocommit（isolation_level=None），
    所以这里必须显式 BEGIN / COMMIT。若调用方已经开着事务，退化为 SAVEPOINT：
    本函数失败只回滚自己那一段，绝不替调用方提交或回滚外层事务。
    """
    if conn.in_transaction:
        name = "repo_savepoint_%d" % next(_SAVEPOINT_SEQ)
        conn.execute("SAVEPOINT " + name)
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK TO " + name)
            conn.execute("RELEASE " + name)
            raise
        conn.execute("RELEASE " + name)
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    conn.execute("COMMIT")


# ---------------------------------------------------------------- 内部工具


def _field_spec(object_type):
    """取某类型的字段规格；未知类型直接 ValueError（不落到数据库 CHECK 去报错）。"""
    spec = FIELD_SPECS.get(object_type)
    if spec is None:
        raise ValueError(
            "未知的 object_type: " + repr(object_type) + "；只允许 " + " / ".join(OBJECT_TYPES)
        )
    return spec


def _updatable(object_type):
    """某类型可被 update_object 修改的列集合（身份/作用域列除外）。"""
    spec = _field_spec(object_type)
    return (set(spec["required"]) | set(spec["optional"])) - IMMUTABLE_COLUMNS


def _denied(decision, detail=None):
    """把 scope_policy 的拒绝结论翻译成 ScopeDenied。"""
    return ScopeDenied(decision.message, code=decision.code, detail=detail)


def _scope_type(conn, scope_id):
    """查作用域的 scope_type；不存在返回 None。"""
    row = conn.execute("SELECT scope_type FROM scopes WHERE id = ?", (int(scope_id),)).fetchone()
    return None if row is None else str(row[0])


def global_scope_id(conn):
    """取 Global Scope 的实际 id（不假定为 1）；未初始化返回 None。"""
    row = conn.execute("SELECT id FROM scopes WHERE scope_type = ?", (sp.GLOBAL,)).fetchone()
    return None if row is None else int(row[0])


def _effective_scope_set(conn, object_scope_id, scope_set):
    """本次读写的可读集合。

    scope_set 由上层按 §3.4 解析后传入（模型无权扩张）。未传时退化为「仅本对象自身
    作用域 + Global」这一最小集合——即不额外放行任何其他作用域，同时仍让判定走同一套纯函数。
    """
    if scope_set is not None:
        return scope_set
    gid = global_scope_id(conn)
    sid = int(object_scope_id)
    if gid is None:
        return sp.resolve_scope_set(sid, sid, sid)
    return sp.resolve_scope_set(gid, sid, sid)


def _load_object(conn, object_id):
    """读 objects 行（只读，不做策略判定）；不存在返回 None。"""
    row = conn.execute(
        "SELECT id, object_type, scope_id, status, version, created_at, updated_at"
        " FROM objects WHERE id = ?",
        (int(object_id),),
    ).fetchone()
    return None if row is None else dict(row)


def _guard_readable(conn, obj, scope_set, allow_archived=False):
    """写/读前的 ScopePolicy 判定：作用域可见 + 归档状态。"""
    target_scope = int(obj["scope_id"])
    status = sp.ACTIVE if allow_archived else str(obj["status"])
    effective = _effective_scope_set(conn, target_scope, scope_set)
    decision = sp.check_readable(effective, target_scope, status)
    if not decision:
        raise _denied(decision, {"object_id": int(obj["id"]), "scope_id": target_scope, "status": obj["status"]})
    return decision


def _write_outbox(conn, object_id, event_type, aggregate_version, now):
    """写一条 object 聚合的 outbox 事件；aggregate_id 为对象 ID 的十进制字符串（§2.4）。"""
    conn.execute(
        "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type,"
        " aggregate_version, created_at) VALUES(?, ?, ?, ?, ?)",
        ("object", str(int(object_id)), event_type, int(aggregate_version), now),
    )


def _insert_subtype(conn, object_type, object_id, scope_id, fields, spec):
    """按 §2.2 的列名插入子表行。scope 列由本模块填写，不走 fields。"""
    if object_type == "record":
        values_json = json.dumps(fields["values"], ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        conn.execute(
            "INSERT INTO records(object_id, object_type, scope_id, template_id, template_version,"
            " title, summary, values_json) VALUES(?,?,?,?,?,?,?,?)",
            (object_id, object_type, scope_id, fields["template_id"], fields["template_version"],
             fields["title"], fields["summary"], values_json),
        )
        return
    if object_type == "episode":
        group_scope_id = int(fields.get("group_scope_id", scope_id))
        cols = ["object_id", "object_type", "group_scope_id"]
        vals = [object_id, object_type, group_scope_id]
    elif object_type == "member":
        # Member 统一身份固定在 Global（复合外键也要求 scope_type='global'）。
        cols = ["object_id", "object_type", "scope_id", "scope_type"]
        vals = [object_id, object_type, scope_id, sp.GLOBAL]
    else:
        cols = ["object_id", "object_type", "scope_id"]
        vals = [object_id, object_type, scope_id]

    for name in tuple(spec["required"]) + tuple(spec["optional"]):
        if name == "group_scope_id":
            continue  # 已在上面作为作用域列写入
        if name in fields:
            cols.append(name)
            vals.append(fields[name])

    conn.execute(
        "INSERT INTO " + spec["table"] + "(" + ", ".join(cols) + ")"
        " VALUES(" + ", ".join(["?"] * len(cols)) + ")",
        tuple(vals),
    )


# ---------------------------------------------------------------- 创建


def _check_create_policy(conn, object_type, scope_id, scope_type, fields):
    """创建前的作用域判定：只调用 scope_policy 的纯函数，不另写规则。"""
    if object_type == "member":
        decision = sp.check_member_scope(scope_type)
        if not decision:
            raise _denied(decision, {"object_type": object_type, "scope_id": scope_id, "scope_type": scope_type})
        return

    if object_type == "chapter":
        work_id = int(fields["work_object_id"])
        row = conn.execute(
            "SELECT object_type, scope_id FROM objects WHERE id = ?", (work_id,)
        ).fetchone()
        if row is None or str(row[0]) != "work":
            raise ScopeDenied(
                "章节必须挂到存在的 Work 对象：work_object_id=" + str(work_id),
                code="chapter_work_not_found",
                detail={"work_object_id": work_id, "chapter_scope_id": scope_id},
            )
        decision = sp.check_chapter_scope(scope_id, int(row[1]))
        if not decision:
            raise _denied(decision, {
                "chapter_scope_id": scope_id,
                "work_object_id": work_id,
                "work_scope_id": int(row[1]),
            })
        return

    if object_type == "episode":
        group_scope_id = int(fields.get("group_scope_id", scope_id))
        decision = sp.check_episode_scope(group_scope_id, scope_id)
        if not decision:
            raise _denied(decision, {"group_scope_id": group_scope_id, "object_scope_id": scope_id})
        return


def create_object(conn, object_type, scope_id, fields=None):
    """创建一个正式对象，返回 objects.id。

    同一事务内依次写：objects（version=1, status=active）→ 对应子表 →
    outbox_events(aggregate_type='object', aggregate_id=str(id), event_type='upsert')。
    任一步失败整体回滚，不留下「父对象有行、子表或 outbox 没有」的半成品。

    失败语义：
    - 未知 object_type / 缺必填字段 / 非法列 → ValueError（参数问题，写库前就拒绝）
    - 作用域不存在，或成员/章节/Episode 的作用域违规 → ScopeDenied（code 取自 scope_policy）
    - 数据库约束拒绝（外键、CHECK、UNIQUE）→ OntologyViolation
    """
    spec = _field_spec(object_type)
    fields = dict(fields or {})

    allowed = set(spec["required"]) | set(spec["optional"])
    unknown = [name for name in fields if name not in allowed]
    if unknown:
        raise ValueError(
            object_type + " 不接受这些字段: " + ", ".join(sorted(unknown))
            + "；只允许 " + ", ".join(list(spec["required"]) + list(spec["optional"]))
        )
    missing = [name for name in spec["required"] if name not in fields]
    if missing:
        raise ValueError(object_type + " 缺少必填字段: " + ", ".join(missing))

    if scope_id is None:
        raise ValueError("创建对象必须给出 scope_id")
    scope_id = int(scope_id)
    scope_type = _scope_type(conn, scope_id)
    if scope_type is None:
        raise ScopeDenied(
            "作用域不存在：scope_id=" + str(scope_id),
            code="scope_not_found",
            detail={"scope_id": scope_id},
        )

    # record 的模板、字段值、对象引用与 scope 都在写前由同一服务验证（含同账号/群限制）。
    if object_type == "record":
        from . import records as records_mod
        fields = records_mod.normalize_create_fields(conn, scope_id, fields)

    # 判定必须发生在任何写入之前：非法请求不得靠数据库外键兜底。
    _check_create_policy(conn, object_type, scope_id, scope_type, fields)

    now = utc_now_iso()
    try:
        with transaction(conn):
            cur = conn.execute(
                "INSERT INTO objects(object_type, scope_id, status, version, created_at, updated_at)"
                " VALUES(?, ?, ?, 1, ?, ?)",
                (object_type, scope_id, sp.ACTIVE, now, now),
            )
            object_id = int(cur.lastrowid)
            _insert_subtype(conn, object_type, object_id, scope_id, fields, spec)
            _write_outbox(conn, object_id, "upsert", 1, now)
    except sqlite3.IntegrityError as exc:
        raise OntologyViolation(
            "数据库拒绝创建对象：" + str(exc),
            code="db_integrity_violation",
            detail={"object_type": object_type, "scope_id": scope_id},
        ) from exc
    except sqlite3.InterfaceError as exc:
        raise ValueError("字段值类型不受支持：" + str(exc)) from exc
    return object_id


# ---------------------------------------------------------------- 更新


def _require_object(conn, object_id):
    obj = _load_object(conn, object_id)
    if obj is None:
        raise OntologyViolation(
            "对象不存在：object_id=" + str(object_id),
            code="object_not_found",
            detail={"object_id": int(object_id)},
        )
    return obj


def _check_expected_version(expected_version, obj=None):
    if isinstance(expected_version, bool) or not isinstance(expected_version, int):
        raise ValueError("expected_version 必须是整数，实际 " + repr(expected_version))
    if expected_version < 1:
        raise ValueError("expected_version 必须 >= 1，实际 " + str(expected_version))
    if obj is not None and expected_version != int(obj["version"]):
        raise VersionConflict(
            "版本不一致：expected_version=" + str(expected_version)
            + "，当前 version=" + str(obj["version"]),
            detail={
                "object_id": int(obj["id"]),
                "expected_version": expected_version,
                "current_version": int(obj["version"]),
            },
        )


def update_object(conn, object_id, expected_version, fields, *, scope_set=None, approved_upgrade=None):
    """按乐观锁更新子表业务字段，返回新 version。

    语句固定为 WHERE id=? AND version=?；不匹配即抛 VersionConflict，且不改动任何一行。
    成功后 version+1、updated_at 刷新，并写一条 outbox upsert（aggregate_version=新版本）。

    scope_set 是上层已解析的可读集合；不传则按「仅本对象作用域」的最小集合判定。

    失败语义：
    - 非法列（不属于该类型子表、或属身份/作用域列）/ 空更新 / 给 NOT NULL 列写 None → ValueError
    - 对象不存在 → OntologyViolation(object_not_found)
    - 版本不匹配 → VersionConflict
    - 作用域或归档状态违规 → ScopeDenied
    """
    fields = dict(fields or {})
    if not fields:
        raise ValueError("update_object 需要至少一个字段")

    obj = _require_object(conn, object_id)
    object_type = str(obj["object_type"])
    spec = _field_spec(object_type)
    updatable = _updatable(object_type)

    # record 模板升级是受控的例外：只有 approval 在服务端重验后传 approved_upgrade，
    # 普通 update_object 调用不能改 template_id/template_version（即使伪造字段也一样）。
    is_record_upgrade = (object_type == "record" and approved_upgrade is not None)
    if approved_upgrade is not None and object_type != "record":
        raise ValueError("只有 record 模板升级接受 approved_upgrade")
    if not is_record_upgrade:
        illegal = [name for name in fields if name not in updatable]
        if illegal:
            raise ValueError(
                object_type + " 不允许更新这些字段: " + ", ".join(sorted(illegal))
                + "；可更新列: " + ", ".join(sorted(updatable))
            )
        for name in fields:
            if name in NOT_NULL_COLUMNS[object_type] and fields[name] is None:
                raise ValueError(object_type + " 的 " + name + " 不允许为 None")

    # 写前判定：作用域可见 + 未归档（规则来自 scope_policy，不在本模块重写）。
    _guard_readable(conn, obj, scope_set)
    _check_expected_version(expected_version, obj)
    if object_type == "record":
        from . import records as records_mod
        if records_mod.UPGRADE_BINDING_KEY in fields:
            if approved_upgrade is None:
                raise ValueError("record 模板升级必须经受审提案与人工审批（approved_upgrade 仅由 approval 传入）")
            normalized = records_mod.normalize_update_fields(conn, int(object_id), fields, allow_upgrade=True)
            binding = normalized.get(records_mod.UPGRADE_BINDING_KEY)
            approved_norm = records_mod.validate_upgrade_binding(approved_upgrade)
            if binding != approved_norm:
                raise ValueError("升级证明与提案中的 record_upgrade 绑定不一致")
            fields = {"title": normalized["title"], "summary": normalized["summary"],
                      "values_json": json.dumps(normalized["values"], ensure_ascii=False, allow_nan=False,
                                                sort_keys=True, separators=(",", ":")),
                      "template_version": int(binding["to_template_version"])}
        else:
            if approved_upgrade is not None:
                raise ValueError("record 普通字段更新不接受 approved_upgrade")
            normalized = records_mod.normalize_update_fields(conn, int(object_id), fields, allow_upgrade=False)
            fields = {("values_json" if name == "values" else name):
                      (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
                       if name == "values" else value)
                      for name, value in normalized.items()}

    now = utc_now_iso()
    new_version = int(expected_version) + 1
    assignments = ", ".join([name + " = ?" for name in fields])
    try:
        with transaction(conn):
            cur = conn.execute(
                "UPDATE objects SET version = version + 1, updated_at = ?"
                " WHERE id = ? AND version = ?",
                (now, int(object_id), int(expected_version)),
            )
            if cur.rowcount != 1:
                # 判定与写入之间被别的写者抢先改过版本
                raise VersionConflict(
                    "乐观锁失败：对象已被并发修改，object_id=" + str(object_id),
                    detail={"object_id": int(object_id), "expected_version": int(expected_version)},
                )
            cur = conn.execute(
                "UPDATE " + spec["table"] + " SET " + assignments + " WHERE object_id = ?",
                tuple(fields[name] for name in fields) + (int(object_id),),
            )
            if cur.rowcount != 1:
                raise OntologyViolation(
                    "对象缺少子表行：" + spec["table"] + " object_id=" + str(object_id),
                    code="subtype_missing",
                    detail={"object_id": int(object_id), "table": spec["table"]},
                )
            _write_outbox(conn, object_id, "upsert", new_version, now)
    except sqlite3.IntegrityError as exc:
        raise OntologyViolation(
            "数据库拒绝更新对象：" + str(exc),
            code="db_integrity_violation",
            detail={"object_id": int(object_id), "object_type": object_type},
        ) from exc
    except sqlite3.InterfaceError as exc:
        raise ValueError("字段值类型不受支持：" + str(exc)) from exc
    return new_version


# ---------------------------------------------------------------- 归档


def archive_object(conn, object_id, expected_version, *, scope_set=None):
    """软归档：status='archived'、version+1、写 outbox archive，返回新 version。

    不物理删除（§9.6）：行与子表都保留，普通检索靠 status 过滤。已归档对象再次归档
    会被 check_readable 以 object_archived 拒绝（不做静默幂等）。

    scope_set 是上层已解析的可读集合；不传则按「仅本对象作用域」的最小集合判定。
    """
    obj = _require_object(conn, object_id)
    _guard_readable(conn, obj, scope_set)
    _check_expected_version(expected_version, obj)

    now = utc_now_iso()
    new_version = int(expected_version) + 1
    with transaction(conn):
        cur = conn.execute(
            "UPDATE objects SET status = ?, version = version + 1, updated_at = ?"
            " WHERE id = ? AND version = ?",
            (sp.ARCHIVED, now, int(object_id), int(expected_version)),
        )
        if cur.rowcount != 1:
            raise VersionConflict(
                "乐观锁失败：对象已被并发修改，object_id=" + str(object_id),
                detail={"object_id": int(object_id), "expected_version": int(expected_version)},
            )
        _write_outbox(conn, object_id, "archive", new_version, now)
    return new_version


def _restore_archive(conn, object_id, expected_version):
    """Called only in the transaction that verifies and reverses an audited archive."""
    if not conn.in_transaction:
        raise RepositoryError("恢复归档必须在审批事务中完成")
    now = utc_now_iso()
    cursor=conn.execute(
        "UPDATE objects SET status='active',version=version+1,updated_at=? "
        "WHERE id=? AND version=? AND status='archived'",
        (now,object_id,expected_version)
    )
    if cursor.rowcount != 1:
        raise VersionConflict("归档状态或版本已变化，无法恢复")
    new_version=expected_version+1
    _write_outbox(conn,object_id,"upsert",new_version,now)
    return new_version


def touch_object(conn, object_id):
    """关系/别名/来源变化后，给对象记一次版本递增与 outbox，返回新 version。

    为什么不复用 archive/update：这两者会顺带动子表或改状态。别名、Link、来源属于
    「对象自身没变、但它的关联变了」——索引要能看见这次变化（§8.3 outbox），
    所以版本仍要 +1 并写一条 upsert，但子表一个字段都不改。

    调用方负责在事务里调用（本函数不自开事务）。对象不存在 → OntologyViolation。
    """
    obj = _require_object(conn, object_id)
    now = utc_now_iso()
    new_version = int(obj["version"]) + 1
    conn.execute(
        "UPDATE objects SET version = version + 1, updated_at = ? WHERE id = ?",
        (now, int(object_id)),
    )
    _write_outbox(conn, int(object_id), "upsert", new_version, now)
    return new_version


def rescope_object(conn, object_id, target_scope_id):
    """**原地**改对象作用域（只给迁移修复用，依据 docs/adr/ADR-007）。

    §9.1 规定「改作用域等于换身份，必须归档 + 新建」。本函数是那条规则的**唯一受控例外**：
    它只服务「导入时作用域就错了」的修复（v3 丢了 knowledge.group_id，1,090 个对象落错 Global）。
    业务路径调用它一律视为违规（评审要求）。

    守卫（缺一不可，最先全部判完再写）：
    - 对象必须 active；已在目标作用域 → ValueError（撞到就是代码 bug）
    - Member 只能 Global（§3.3）；Episode 只能 group 且 group_scope_id 一起改（§5.2）
    - Chapter 的目标必须等于它作品**当前**的 scope（check_chapter_scope）
    - 若有 aliases / links 指向它，先按 ScopePolicy 校验（不满足就拒，不做静默搬家）

    本函数**不自开事务**、**不写审计**（与 update_object 一致：审计由调用方在同一事务里写）。
    成功返回新 version；失败抛 ScopeDenied / ValueError。
    """
    obj = _require_object(conn, object_id)
    object_id = int(object_id)
    object_type = str(obj["object_type"])
    if str(obj["status"]) != sp.ACTIVE:
        raise ScopeDenied(
            "对象已归档，不参与作用域修复：object_id=" + str(object_id),
            code="object_archived",
            detail={"object_id": object_id},
        )

    if isinstance(target_scope_id, bool) or not isinstance(target_scope_id, int):
        raise ValueError("target_scope_id 必须是整数，实际 " + repr(target_scope_id))
    target_scope_id = int(target_scope_id)
    if target_scope_id == int(obj["scope_id"]):
        raise ValueError(
            "对象 " + str(object_id) + " 已在作用域 " + str(target_scope_id) + "，不需要 rescope"
        )
    target_type = _scope_type(conn, target_scope_id)
    if target_type is None:
        raise ScopeDenied(
            "目标作用域不存在：scope_id=" + str(target_scope_id),
            code="scope_not_found",
            detail={"scope_id": target_scope_id},
        )

    # 按类型判：Member 固定 Global；Episode 必须与它记录的群同作用域；Chapter 跟作品走。
    if object_type == "member":
        decision = sp.check_member_scope(target_type)
        if not decision.allowed:
            raise _denied(decision, {"object_id": object_id, "target_scope_id": target_scope_id})
    if object_type == "episode":
        if target_type != sp.GROUP:
            raise ScopeDenied(
                "Episode 只能落在 group 作用域，实际 " + target_type,
                code="episode_scope_must_be_group",
                detail={"object_id": object_id},
            )
        row = conn.execute(
            "SELECT group_scope_id FROM episodes WHERE object_id = ?", (object_id,)
        ).fetchone()
        if row is None:
            raise OntologyViolation(
                "Episode 缺子表行：object_id=" + str(object_id),
                code="subtype_missing",
                detail={"object_id": object_id},
            )
        decision = sp.check_episode_scope(int(row[0]), target_scope_id)
        if not decision.allowed:
            raise _denied(decision, {"object_id": object_id, "group_scope_id": int(row[0])})
    if object_type == "chapter":
        row = conn.execute(
            "SELECT work_object_id FROM chapters WHERE object_id = ?", (object_id,)
        ).fetchone()
        if row is None:
            raise OntologyViolation(
                "Chapter 缺子表行：object_id=" + str(object_id),
                code="subtype_missing",
                detail={"object_id": object_id},
            )
        work = _load_object(conn, int(row[0]))
        if work is None:
            raise OntologyViolation(
                "章节所属作品不存在：object_id=" + str(row[0]),
                code="object_not_found",
                detail={"chapter_id": object_id, "work_object_id": int(row[0])},
            )
        decision = sp.check_chapter_scope(target_scope_id, int(work["scope_id"]))
        if not decision.allowed:
            raise _denied(
                decision,
                {"chapter_id": object_id, "work_scope_id": int(work["scope_id"]),
                 "target_scope_id": target_scope_id},
            )

    global_id = global_scope_id(conn)
    # 别名：作用域变了，别名指向的合法性也可能变，先判。
    for alias in conn.execute(
        "SELECT a.id, a.alias, s.scope_type FROM aliases a"
        " JOIN scopes s ON s.id = a.scope_id WHERE a.target_object_id = ?",
        (object_id,),
    ).fetchall():
        decision = sp.check_alias(str(alias[2]), int(
            conn.execute("SELECT scope_id FROM aliases WHERE id = ?", (int(alias[0]),)).fetchone()[0]
        ), target_scope_id, global_id)
        if not decision.allowed:
            raise _denied(
                decision,
                {"object_id": object_id, "alias": str(alias[1]), "target_scope_id": target_scope_id},
            )
    # 关系：两端必须同作用域或一端 Global，搬家不能把它弄坏。
    for link in conn.execute(
        "SELECT id, src_object_id, dst_object_id FROM links"
        " WHERE src_object_id = ? OR dst_object_id = ?",
        (object_id, object_id),
    ).fetchall():
        other_id = int(link[2]) if int(link[1]) == object_id else int(link[1])
        other = _load_object(conn, other_id)
        if other is None:
            continue
        decision = sp.check_link(target_scope_id, int(other["scope_id"]), global_id)
        if not decision.allowed:
            raise _denied(
                decision,
                {"object_id": object_id, "link_id": int(link[0]), "other_scope_id": int(other["scope_id"])},
            )

    # 必须在事务内调用：子表对 objects 有复合外键，改作用域必然出现「父行改了、子行还没改」
    # 的瞬间，靠 defer_foreign_keys 把检查推到 COMMIT 才能过；自动提交时立刻就会炸。
    if not conn.in_transaction:
        raise ValueError("rescope_object 必须在事务内调用（用 ontology.repo.transaction）")

    now = utc_now_iso()
    expected = int(obj["version"])
    new_version = expected + 1
    # 子表对 objects 有复合外键 (object_id, object_type, scope_id)。原地改作用域必然出现
    # 「父行改了、子行还没改」的瞬间，立即外键检查会在这里炸（实测 IntegrityError）。
    # 用 defer_foreign_keys 把检查推到 COMMIT：两行都改完再校验，事务结束自动复位。
    conn.execute("PRAGMA defer_foreign_keys = ON")
    cur = conn.execute(
        "UPDATE objects SET scope_id = ?, version = version + 1, updated_at = ?"
        " WHERE id = ? AND version = ?",
        (target_scope_id, now, object_id, expected),
    )
    if cur.rowcount != 1:
        raise VersionConflict(
            "乐观锁失败：对象已被并发修改，object_id=" + str(object_id),
            detail={"object_id": object_id, "expected_version": expected},
        )
    table = SUBTYPE_TABLES[object_type]
    conn.execute(
        "UPDATE " + table + " SET scope_id = ? WHERE object_id = ?",
        (target_scope_id, object_id),
    )
    if object_type == "episode":
        conn.execute(
            "UPDATE episodes SET group_scope_id = ? WHERE object_id = ?",
            (target_scope_id, object_id),
        )
    _write_outbox(conn, object_id, "upsert", new_version, now)
    return new_version


# ---------------------------------------------------------------- 读取


def get_object(conn, object_id, scope_set=None, allow_archived=False):
    """读一个对象：objects 行与子表行合并成一个 dict；不存在返回 None。

    读也过 ScopePolicy：作用域不在可读集合内、或对象已归档 → ScopeDenied。
    allow_archived=True 只关掉「归档过滤」（供管理台/巡检读历史行），作用域判定照旧。
    """
    obj = _load_object(conn, object_id)
    if obj is None:
        return None
    _guard_readable(conn, obj, scope_set, allow_archived=allow_archived)

    table = SUBTYPE_TABLES[str(obj["object_type"])]
    row = conn.execute("SELECT * FROM " + table + " WHERE object_id = ?", (int(obj["id"]),)).fetchone()
    merged = dict(obj)
    if row is not None:
        merged.update({key: row[key] for key in row.keys()})
    if str(obj["object_type"]) == "record":
        raw = merged.get("values_json", "{}")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            merged["values"] = parsed
        else:
            merged["values"] = None
            merged["values_error"] = "values_json_invalid"
    return merged
