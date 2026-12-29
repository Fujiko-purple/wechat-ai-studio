"""管理台展示偏好，仅在工作库追加版本。此处不保存查询结果、模型输出或知识正文。"""

from __future__ import annotations

import json
import secrets
import sqlite3
import unicodedata
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from threading import Lock

from ..ontology.repo import transaction
from ..storage.schema_world import utc_now_iso
from .manifest import Problem
from .workspace import dumps
from .views import FACETS

# 初次查看不创建工作库。首次修改内置视图时将原始 v1 一并冻结，之后历史只从库里读取。
_DEFAULTS = {
    "all": dict(
        name="全部可见知识",
        description="当前群、账号及共享范围内的全部有效知识。",
        layout="list",
        fields=["summary", "category", "scope", "updated"],
        group_by="none",
        sort="updated",
        match=dict(kinds=[], any=[], all=[], none=[], include=[], exclude=[]),
    ),
    "works": dict(
        name="长篇与作品",
        description="按章节数量排列作品，查看作者、章节数和字数。",
        layout="cards",
        fields=["author", "items", "size"],
        group_by="none",
        sort="items",
        match=dict(kinds=["work"], any=[], all=[], none=[], include=[], exclude=[]),
    ),
}

# 首次打开新文件设置 WAL 早于 SQLite 的写事务，避免并发初始连接同时切换日志模式。
_INITIALIZE = Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS view_versions (
    id INTEGER PRIMARY KEY,
    bucket TEXT NOT NULL,
    view_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version >= 1),
    definition TEXT NOT NULL,
    archived INTEGER NOT NULL CHECK(archived IN (0,1)),
    at TEXT NOT NULL,
    UNIQUE (bucket,view_key,version)
)
"""


def _check(bucket, key=None, version=None):
    if not isinstance(bucket, str) or not bucket.strip():
        raise Problem("视图需要有效的账号和群范围", 403)
    if key is not None and (not isinstance(key, str) or not key or len(key) > 80):
        raise Problem("视图编号无效")
    if version is not None and (type(version) is not int or not 0 < version < 2**63):
        raise Problem("视图版本无效")


def _name(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _definition(value):
    # 具体展示规则由上层校验。存储边界额外确保没有夹带样本、聊天正文、脚本等附加字段。
    shape = _DEFAULTS["all"]
    if (
        not isinstance(value, dict)
        or value.keys() - {"membership_source"} != shape.keys()
        or not isinstance(value["match"], dict)
        or value["match"].keys() - FACETS.keys() != shape["match"].keys()
        or not all(isinstance(value[k], str) for k in ("name", "description", "layout", "group_by", "sort"))
        or not _name(value["name"])
        or not isinstance(value["fields"], list)
        or not all(isinstance(field, str) for field in value["fields"])
        or ("membership_source" in value and (
            not isinstance(value["membership_source"], dict)
            or value["membership_source"].get("kind") != "published_class"
            or set(value["membership_source"]) != {"kind", "class_id"}
            or type(value["membership_source"].get("class_id")) is not int
            or value["membership_source"]["class_id"] < 1))
    ):
        raise Problem("请输入完整的视图名称和展示规则")
    for key, items in value["match"].items():
        if key in FACETS and (
            not isinstance(items, list) or len(items) > 24
            or any(not isinstance(v, str) or not 1 <= len(v.strip()) <= 80 for v in items)
        ):
            raise Problem("请核对领域和分类名称")
        if not isinstance(items, list) or not all(type(x) in (str, int) for x in items):
            raise Problem("视图匹配规则只能保存条件和引用编号")
    return value


@contextmanager
def _open(log, *, create=False, write=False):
    try:
        with ExitStack() as stack:
            if create:
                with _INITIALIZE:
                    conn = stack.enter_context(log.open(create=True))
            else:
                conn = stack.enter_context(log.open(write=write))
            yield conn
    except sqlite3.IntegrityError:
        raise Problem("视图版本已更新，请刷新后重试。", 409) from None
    except sqlite3.Error:
        raise Problem("暂时无法读写视图，请稍后重试。", 503) from None


def _exists(conn):
    return (
        conn is not None
        and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='view_versions'").fetchone()
        is not None
    )


def _decode(text):
    try:
        return _definition(json.loads(text))
    except (ValueError, Problem):
        raise Problem("视图定义损坏，无法读取。", 503) from None


def _entry(key, definition, version=1, archived=False):
    return dict(
        key=key,
        version=version,
        archived=bool(archived),
        name=definition["name"],
        description=definition["description"],
        layout=definition["layout"],
    )


def _catalog(conn, bucket, *, with_rules=False):
    items = {key: _entry(key, value) for key, value in _DEFAULTS.items()}
    if with_rules:
        for key, item in items.items():
            item["definition"] = deepcopy(_DEFAULTS[key])
    if _exists(conn):
        rows = conn.execute(
            """
            SELECT v.view_key, v.definition, v.version, v.archived FROM view_versions v
            JOIN (SELECT view_key, MAX(version) latest, MIN(id) first_id FROM view_versions
                  WHERE bucket=? GROUP BY view_key) h
            ON v.view_key=h.view_key AND v.version=h.latest
            WHERE v.bucket=? ORDER BY h.first_id
        """,
            (bucket, bucket),
        )
        for row in rows:
            config = _decode(row[1])
            items[row[0]] = _entry(row[0], config, row[2], row[3])
            if with_rules:
                items[row[0]]["definition"] = config
    return items


def catalog(log, bucket, *, with_rules=False):
    """包括已停用的视图。两项内置视图固定在前，其余按创建顺序排列。"""
    _check(bucket)
    with _open(log) as conn:
        return list(_catalog(conn, bucket, with_rules=with_rules).values())


def active_definitions(log, bucket):
    """一次读取同一工作区所有生效中的展示规则，不包含历史版本。"""
    _check(bucket)
    with _open(log) as conn:
        return [it for it in _catalog(conn, bucket, with_rules=True).values() if not it["archived"]]


def read(log, bucket, key, version=None):
    """读取指定版本及其状态，最新版本号用于保护下一次显式保存。"""
    _check(bucket, key, version)
    if key is None:
        raise Problem("视图编号无效")
    with _open(log) as conn:
        rows = []
        if _exists(conn):
            # 只取所需版本的正文，历史列表仅列出版本、时间、停用状态。
            rows = conn.execute(
                """
                SELECT version, archived, at,
                    CASE WHEN version=COALESCE(?, MAX(version) OVER ()) THEN definition END
                FROM view_versions WHERE bucket=? AND view_key=? ORDER BY version DESC
            """,
                (version, bucket, key),
            ).fetchall()
    if not rows and key in _DEFAULTS and version in (None, 1):
        return dict(
            key=key,
            definition=deepcopy(_DEFAULTS[key]),
            version=1,
            latest=1,
            archived=False,
            revisions=[dict(version=1, archived=False, at="")],
        )
    chosen = next((r for r in rows if r[3] is not None), None)
    if chosen is None:
        raise Problem("当前账号和群中没有此视图或版本。", 404)
    revisions = [dict(version=r[0], archived=bool(r[1]), at=r[2]) for r in rows]
    return dict(
        key=key,
        definition=_decode(chosen[3]),
        version=chosen[0],
        latest=rows[0][0],
        archived=bool(chosen[1]),
        revisions=revisions,
    )


def samples(log, bucket, key, version):
    """Private version-bound references. Callers must resolve visibility before display."""
    _check(bucket, key, version)
    with _open(log) as conn:
        if (
            not _exists(conn)
            or not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='view_samples'"
            ).fetchone()
        ):
            return []
        row = conn.execute(
            "SELECT s.examples FROM view_samples s JOIN view_versions v ON v.id=s.version_id "
            "WHERE v.bucket=? AND v.view_key=? AND v.version=?",
            (bucket, key, version),
        ).fetchone()
    if not row:
        return []
    try:
        values = json.loads(row[0])
        if (
            not isinstance(values, list)
            or len(values) > 16
            or any(
                not isinstance(s, dict)
                or set(s) != {"id", "version", "member", "identity", "expected"}
                or type(s["id"]) is not int
                or type(s["expected"]) is not bool
                or type(s["version"]) is not int
                or not isinstance(s["identity"], str)
                or s["member"] is not None
                and type(s["member"]) is not int
                for s in values
            )
        ):
            raise ValueError()
        return values
    except (ValueError, TypeError, RecursionError):
        raise Problem("无法读取本版本的复查样本。", 503) from None


def _append(log, bucket, key, version, definition, *, disable, samples=None):
    new = key == "" and not disable
    _check(bucket, None if new else key)
    if key is None or type(version) is not int or (new and version != 0):
        raise Problem("请使用当前版本保存视图")
    if not new and not 0 < version < 2**63 - 1:
        raise Problem("请使用当前版本保存视图")
    if not disable:
        definition = deepcopy(_definition(definition))
    create = new or key in _DEFAULTS
    if not create and not log.path.is_file():
        raise Problem("当前账号和群中没有此视图。", 404)
    with _open(log, create=create, write=not create) as conn, transaction(conn):
        conn.execute(_SCHEMA)
        heads = _catalog(conn, bucket)
        if new:
            key = "view_" + secrets.token_hex(16)
        else:
            current = heads.get(key)
            if not current:
                raise Problem("当前账号和群中没有此视图。", 404)
            if current["version"] != version:
                raise Problem("此视图已有更新，请重新预览后再确认。", 409)
            if disable and current["archived"]:
                raise Problem("视图已经停用。", 409)
        if not disable:
            for item in heads.values():
                if item["key"] != key and _name(item["name"]) == _name(definition["name"]):
                    raise Problem("已有同名视图，请改名或恢复原视图。", 409)

        insert = (
            "INSERT INTO view_versions(bucket,view_key,version,definition,archived,at) VALUES(?,?,?,?,?,?)"
        )
        if version == 1 and key in _DEFAULTS:
            conn.execute(insert, (bucket, key, 1, dumps(_DEFAULTS[key]), 0, ""))
        if disable:
            text = conn.execute(
                "SELECT definition FROM view_versions WHERE bucket=? AND view_key=? AND version=?",
                (bucket, key, version),
            ).fetchone()[0]
        else:
            text = dumps(definition)
        new_id = conn.execute(insert, (bucket, key, version + 1, text, int(disable), utc_now_iso())).lastrowid
        conn.execute(
            "CREATE TABLE IF NOT EXISTS view_samples ("
            "version_id INTEGER PRIMARY KEY REFERENCES view_versions(id) ON DELETE CASCADE,"
            "examples TEXT NOT NULL)"
        )
        if samples:
            conn.execute("INSERT INTO view_samples VALUES(?,?)", (new_id, dumps(samples)))
        elif samples is None and version:
            conn.execute(
                "INSERT INTO view_samples SELECT ?, s.examples FROM view_samples s "
                "JOIN view_versions v ON v.id=s.version_id WHERE v.bucket=? AND v.view_key=? AND v.version=?",
                (new_id, bucket, key, version),
            )
        return {"key": key, "version": version + 1}


def save(log, bucket, key, version, definition, *, samples=None):
    """创建时 key 为空且 version=0。更新、恢复和回滚都追加到当前最新版本。"""
    return _append(log, bucket, key, version, definition, disable=False, samples=samples)


def archive(log, bucket, key, version):
    return _append(log, bucket, key, version, None, disable=True)
