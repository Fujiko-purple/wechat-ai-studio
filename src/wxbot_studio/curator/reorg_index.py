"""curator.reorg_index · 把已应用/已补偿的重组结果同步到可丢弃索引。

权威边界：
- world 是唯一权威；本模块只读 world，只写 index 与私有工作库的状态表，绝不回写 world。
- outbox 由 ontology.repo 在审批事务内写入；这里按已提交 changeset 快照调用同一
  `indexer.write_object_chunks`，不另建索引写入体系。
- 同步尝试、失败与重试元数据保存在私有工作库 `studio_reorg_sync`，以
  (account_scope_id, group_scope_id, changeset_id) 精确绑定；world 已提交但工作库丢失/
  失效时，由已应用事实派生 pending/retryable，重试成功后再补写状态。
- 归档对象删除 chunks（含 FTS/向量 CASCADE）；恢复对象按当前版本重建；失败整批回滚索引事务。
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

from ..ontology import repo
from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso
from ..search import indexer


class ReorgIndexError(RuntimeError):
    def __init__(self, message: str, code: str = "reorg_index_failed", status: int = 409):
        self.code = code
        self.status = int(status)
        super().__init__(message)


SYNC_PENDING = "pending"
SYNC_SYNCING = "syncing"
SYNC_SYNCED = "synced"
SYNC_FAILED = "failed"
SYNC_STALE = "stale"
SYNC_NOT_APPLICABLE = "not_applicable"
SYNC_LABELS = {
    SYNC_PENDING: "等待同步",
    SYNC_SYNCING: "同步中",
    SYNC_SYNCED: "已同步",
    SYNC_FAILED: "同步失败",
    SYNC_STALE: "索引需重新同步",
    SYNC_NOT_APPLICABLE: "无需同步",
}
#: syncing 是私有工作库里的短租约；超时未收尾视为中断，重试可接管。
SYNC_LOCK_SECONDS = 120
_ELIGIBLE = ("applied", "reverted")
_WORK_TABLE = "studio_reorg_sync"
_WORK_DDL = """
CREATE TABLE IF NOT EXISTS studio_reorg_sync(
    account_scope_id INTEGER NOT NULL,
    group_scope_id   INTEGER NOT NULL,
    changeset_id     INTEGER NOT NULL,
    proposal_id      INTEGER,
    action_type      TEXT NOT NULL,
    world_status     TEXT NOT NULL,
    status           TEXT NOT NULL CHECK(status IN ('pending','syncing','synced','failed')),
    attempts         INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    started_at       TEXT,
    finished_at      TEXT,
    updated_at       TEXT NOT NULL,
    error_json       TEXT NOT NULL DEFAULT '{}',
    result_json      TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(account_scope_id, group_scope_id, changeset_id)
) WITHOUT ROWID
"""


def _compose(kind: str, obj: dict) -> tuple[str, str]:
    if kind in indexer.OBJECT_TEXT_FIELDS:
        return indexer.compose_object_text(kind, obj)
    # W2 record / 未来扩展类型未注册 indexer 组成规则时，使用通用 title+summary/values 文本投影。
    header = str(obj.get("title") or obj.get("name") or (str(kind) + " #" + str(obj.get("id") or ""))).strip()
    body_parts = []
    for key in ("summary", "body", "content", "values_json"):
        value = obj.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            if value.strip():
                body_parts.append(value.strip())
        else:
            body_parts.append(str(value))
    return header, "\n\n".join(body_parts)


def _loads(text, fallback):
    try:
        value = json.loads(text) if isinstance(text, (str, bytes, bytearray)) else text
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _database_path(conn) -> str:
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                return str(row[2] or "")
    except Exception:
        pass
    return ""


database_path = _database_path


def _paths_same(left, right) -> bool:
    if not left or not right:
        return False
    try:
        return os.path.samefile(str(left), str(right))
    except OSError:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(os.path.realpath(str(right)))


def _index_error(code: str, message: str, exc: Exception | None = None) -> dict:
    out = {"code": str(code), "message": str(message)}
    if exc is not None:
        out["error_type"] = type(exc).__name__
    return out


def _index_unavailable_error(message: str = "检索索引不存在、无法打开或已损坏，请先初始化或重建索引。") -> dict:
    return _index_error("index_unavailable", message)


def open_readonly_index(index_path=None, *, world_path=None):
    """只读打开已配置的派生索引用于核对，返回 (conn|None, error|None)；绝不打开或写 world。"""
    if index_path in (None, ""):
        return None, _index_unavailable_error("未配置检索索引路径，无法核对同步状态。")
    try:
        path = Path(index_path)
    except TypeError as exc:
        return None, _index_error("index_unavailable", "检索索引路径无效，无法核对同步状态。", exc)
    if world_path and _paths_same(world_path, path):
        return None, _index_error("index_not_independent", "知识库与检索索引不能指向同一数据库文件。")
    try:
        if not path.is_file():
            return None, _index_unavailable_error("检索索引不存在或无法打开，请先初始化或重建索引。")
    except OSError as exc:
        return None, _index_error("index_unavailable", "检索索引无法打开，请先初始化或重建索引。", exc)
    try:
        return db.connect(path, readonly=True), None
    except (sqlite3.Error, OSError, ValueError) as exc:
        return None, _index_error("index_unavailable", "检索索引无法打开或已损坏，请重建后重试。", exc)


def _load_row(world, changeset_id, *, scope_set=None):
    if isinstance(changeset_id, bool):
        raise ReorgIndexError("变更集编号无效", "invalid_changeset", 400)
    try:
        cid = int(changeset_id)
    except (TypeError, ValueError) as exc:
        raise ReorgIndexError("变更集编号无效", "invalid_changeset", 400) from exc
    if cid <= 0:
        raise ReorgIndexError("变更集编号无效", "invalid_changeset", 400)
    row = world.execute(
        "SELECT id,account_scope_id,group_scope_id,action_type,status,proposal_id "
        "FROM reorg_changesets WHERE id=?", (cid,),
    ).fetchone()
    if row is None:
        raise ReorgIndexError("重组变更集不存在：" + str(cid), "not_found", 404)
    _enforce_scope(row, scope_set)
    return row


def _enforce_scope(row, scope_set) -> None:
    """管理 API 必须带当前授权范围；数据库键与返回对象均按账号/群精确匹配。"""
    if scope_set is None:
        return
    account = getattr(scope_set, "account_scope_id", None)
    group = getattr(scope_set, "group_scope_id", None)
    try:
        matched = int(row["account_scope_id"]) == int(account) and int(row["group_scope_id"]) == int(group)
    except (TypeError, ValueError):
        matched = False
    if not matched:
        raise ReorgIndexError("该重组变更集不属于当前账号与群。", "scope_denied", 403)


def _assert_independent(world, index) -> None:
    if world is index:
        raise ReorgIndexError("world 与 index 必须是独立连接，不能把索引写回权威库", "index_not_independent")
    wp, ip = _database_path(world), _database_path(index)
    if wp and ip:
        try:
            same = os.path.samefile(wp, ip)
        except OSError:
            same = os.path.normcase(os.path.realpath(wp)) == os.path.normcase(os.path.realpath(ip))
        if same:
            raise ReorgIndexError("world 与 index 必须指向不同数据库文件", "index_not_independent")
    if world.in_transaction or index.in_transaction:
        raise ReorgIndexError("请在 world 事务提交后再同步索引", "transaction_open")


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _now_dt():
    return datetime.now(timezone.utc)


def _lock_is_stale(state: dict, now: datetime | None = None) -> bool:
    started = _parse_time(state.get("started_at"))
    if started is None:
        return True
    return ((now or _now_dt()) - started).total_seconds() >= SYNC_LOCK_SECONDS


def _empty_state(status: str = SYNC_PENDING, *, error=None) -> dict:
    return {
        "status": status, "attempts": 0, "started_at": None, "finished_at": None,
        "updated_at": None, "error": error, "result": None,
    }


def _work_file(world) -> str:
    path = _database_path(world)
    if not path:
        raise ReorgIndexError("同步状态需要独立磁盘工作库；当前 world 为内存库。", "worklog_unavailable", 503)
    return path


def _table_exists(work) -> bool:
    return work.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_WORK_TABLE,),
    ).fetchone() is not None


def _ensure_work_table(work) -> None:
    work.execute(_WORK_DDL)


def _key(row) -> tuple[int, int, int]:
    return int(row["account_scope_id"]), int(row["group_scope_id"]), int(row["id"])


def _state_from_work_row(row) -> dict:
    error = _loads(row["error_json"], {})
    result = _loads(row["result_json"], {})
    return {
        "status": str(row["status"]) if str(row["status"]) in (SYNC_PENDING, SYNC_SYNCING, SYNC_SYNCED, SYNC_FAILED) else SYNC_PENDING,
        "attempts": int(row["attempts"] or 0),
        "started_at": row["started_at"], "finished_at": row["finished_at"], "updated_at": row["updated_at"],
        "error": dict(error) if isinstance(error, dict) and error else None,
        "result": dict(result) if isinstance(result, dict) and result else None,
    }


def _read_work_state(row, world_path: str, *, work=None) -> tuple[dict, bool]:
    """返回 (状态, 工作库是否可用)。缺失文件/表/记录都是可恢复的 pending。"""
    if work is not None:
        if not _table_exists(work):
            return _empty_state(), True
        found = work.execute(
            "SELECT status,attempts,started_at,finished_at,updated_at,error_json,result_json "
            "FROM studio_reorg_sync WHERE account_scope_id=? AND group_scope_id=? AND changeset_id=?",
            _key(row),
        ).fetchone()
        return (_state_from_work_row(found) if found is not None else _empty_state()), True
    try:
        with worklog.open_work(world_path, write=False) as conn:
            if conn is None:
                return _empty_state(), False
            return _read_work_state(row, world_path, work=conn)
    except Exception:
        return _empty_state(error={"code": "worklog_unavailable",
                                   "message": "同步工作库暂不可读；权威库已应用，可稍后重试。"}), False


def _upsert_work(work, row, state: dict, now: str | None = None) -> None:
    acct, group, cid = _key(row)
    work.execute(
        "INSERT INTO studio_reorg_sync(account_scope_id,group_scope_id,changeset_id,proposal_id,action_type,"
        "world_status,status,attempts,started_at,finished_at,updated_at,error_json,result_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_scope_id,group_scope_id,changeset_id) DO UPDATE SET "
        "proposal_id=excluded.proposal_id,action_type=excluded.action_type,world_status=excluded.world_status,"
        "status=excluded.status,attempts=excluded.attempts,started_at=excluded.started_at,"
        "finished_at=excluded.finished_at,updated_at=excluded.updated_at,error_json=excluded.error_json,"
        "result_json=excluded.result_json",
        (acct, group, cid, row["proposal_id"], str(row["action_type"]), str(row["status"]),
         str(state["status"]), int(state.get("attempts") or 0), state.get("started_at"),
         state.get("finished_at"), now or state.get("updated_at") or utc_now_iso(),
         _dumps(dict(state.get("error") or {})), _dumps(dict(state.get("result") or {}))),
    )


def _save_state(work_path: str, row, state: dict) -> bool:
    """仅允许当前 lease（attempts + started_at + syncing）收尾，禁止过期尝试覆盖新状态。"""
    acct, group, cid = _key(row)
    attempts = int(state.get("attempts") or 0)
    try:
        with worklog.open_work(work_path, write=True) as work:
            _ensure_work_table(work)
            cur = work.execute(
                "UPDATE studio_reorg_sync SET proposal_id=?,action_type=?,world_status=?,status=?,attempts=?,"
                "started_at=?,finished_at=?,updated_at=?,error_json=?,result_json=? "
                "WHERE account_scope_id=? AND group_scope_id=? AND changeset_id=? "
                "AND status='syncing' AND attempts=? AND started_at=?",
                (row["proposal_id"], str(row["action_type"]), str(row["status"]), str(state["status"]),
                 attempts, state.get("started_at"), state.get("finished_at"),
                 state.get("updated_at") or utc_now_iso(),
                 _dumps(dict(state.get("error") or {})), _dumps(dict(state.get("result") or {})),
                 acct, group, cid, attempts, state.get("started_at")),
            )
            return cur.rowcount == 1
    except Exception:
        return False


def _claim_sync(row, world_path: str, now: str, prior_status: str) -> tuple[bool, dict]:
    """在私有工作库 BEGIN IMMEDIATE 中占用一次尝试；不写 world。"""
    with worklog.open_work(world_path, write=True) as work:
        _ensure_work_table(work)
        found = work.execute(
            "SELECT status,attempts,started_at,finished_at,updated_at,error_json,result_json "
            "FROM studio_reorg_sync WHERE account_scope_id=? AND group_scope_id=? AND changeset_id=?",
            _key(row),
        ).fetchone()
        current = _state_from_work_row(found) if found is not None else _empty_state()
        if current["status"] == SYNC_SYNCED and prior_status != SYNC_SYNCED:
            return False, current
        if current["status"] == SYNC_SYNCING and not _lock_is_stale(current):
            raise ReorgIndexError("索引正在同步，请稍后刷新状态。", "sync_in_progress", 409)
        claimed = {
            "status": SYNC_SYNCING,
            "attempts": int(current.get("attempts") or 0) + 1,
            "started_at": now, "finished_at": None, "updated_at": now,
            "error": None, "result": None,
        }
        _upsert_work(work, row, claimed)
        return True, claimed


def _public_state(row, state: dict, *, in_sync=None, index_checked=False, index_available=None,
                  worklog_available=None, index_error=None) -> dict:
    world_status = str(row["status"])
    stored = str(state.get("status") or SYNC_PENDING)
    effective = stored
    error = dict(state.get("error") or {}) if state.get("error") else None
    if stored == SYNC_SYNCING and _lock_is_stale(state):
        effective = SYNC_FAILED
        error = {"code": "sync_interrupted", "message": "上一次索引同步未正常结束，可重试。"}
    if stored == SYNC_SYNCED and in_sync is not True:
        # 只有传入索引经实核与当前 world 一致才允许显示 synced；缺失、损坏、打不开、与 world 同文件都按需重新同步。
        effective = SYNC_STALE
        error = (dict(index_error) if isinstance(index_error, dict) and index_error else
                 {"code": "index_stale", "message": "检索索引与已应用知识不一致，请重新同步后重试。"})
    if world_status not in _ELIGIBLE:
        effective = SYNC_NOT_APPLICABLE
    if effective in (SYNC_PENDING, SYNC_FAILED, SYNC_STALE):
        retryable = world_status in _ELIGIBLE
    elif effective == SYNC_SYNCING:
        retryable = _lock_is_stale(state) and world_status in _ELIGIBLE
    else:
        retryable = False
    return {
        "status": effective,
        "stored_status": stored,
        "label": SYNC_LABELS.get(effective, effective),
        "attempts": int(state.get("attempts") or 0),
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "updated_at": state.get("updated_at"),
        "error": error,
        "result": state.get("result"),
        "in_sync": in_sync if world_status in _ELIGIBLE else None,
        "index_checked": bool(index_checked),
        "index_available": index_available,
        "worklog_available": worklog_available,
        "retryable": bool(retryable),
    }


def describe_sync(row, *, world=None, world_path: str | None = None, index=None, index_path=None,
                  index_open_error=None) -> dict:
    """供工作区 get/list 附带的同步状态；已同步记录必须实核当前派生索引，不能只读工作库回执。"""
    if str(row["status"]) not in _ELIGIBLE:
        return _public_state(row, _empty_state(SYNC_NOT_APPLICABLE), worklog_available=None)
    if not world_path:
        state = _empty_state(error={"code": "worklog_unavailable",
                                    "message": "未定位到同步工作库；权威库已应用，可稍后重试。"})
        return _public_state(row, state, in_sync=False, index_checked=False, index_available=False,
                             index_error=_index_unavailable_error("未定位到可核对的检索索引。"),
                             worklog_available=False)
    state, available = _read_work_state(row, str(world_path))
    stored_synced = state["status"] == SYNC_SYNCED
    if index is not None:
        if world is None:
            probe = {"available": True, "checked": False, "in_sync": False if stored_synced else None,
                     "error": _index_error("index_unverified", "缺少知识库连接，无法核对索引。")}
        else:
            probe = _probe_index(world, index, int(row["id"]), world_path=world_path)
    elif index_open_error is not None:
        probe = {"available": False, "checked": False, "in_sync": False if stored_synced else None,
                 "error": dict(index_open_error)}
    elif world is not None and index_path is not None:
        conn, open_error = open_readonly_index(index_path, world_path=world_path)
        if conn is None:
            probe = {"available": False, "checked": False, "in_sync": False if stored_synced else None,
                     "error": open_error}
        else:
            try:
                probe = _probe_index(world, conn, int(row["id"]), world_path=world_path)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    else:
        probe = {"available": False, "checked": False, "in_sync": False if stored_synced else None,
                 "error": _index_unavailable_error("未提供可核对的检索索引，无法确认已同步。")}
    return _public_state(row, state, in_sync=probe["in_sync"], index_checked=probe["checked"],
                         index_available=probe["available"], index_error=probe.get("error"),
                         worklog_available=available)


def index_matches_changeset(world, index, changeset_id: int) -> bool:
    """核对 changeset 每个对象的当前 world 状态/版本是否已如实反映到派生索引。"""
    rows = world.execute(
        "SELECT object_id FROM reorg_changeset_objects WHERE changeset_id=? ORDER BY object_id",
        (int(changeset_id),),
    ).fetchall()
    for item in rows:
        oid = int(item["object_id"])
        obj = repo.get_object(world, oid, allow_archived=True)
        if obj is None:
            return False
        chunks = index.execute(
            "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(oid),),
        ).fetchall()
        if str(obj["status"]) == "archived":
            if chunks:
                return False
        else:
            if not chunks:
                return False
            versions = {int(r[0]) for r in chunks}
            if versions != {int(obj["version"])}:
                return False
    return True


def _probe_index(world, index, changeset_id: int, *, world_path=None) -> dict:
    """核对传入索引是否如实反映当前 world；缺失、同文件、损坏或不一致都不能当作已同步。"""
    if index is None:
        return {"available": False, "checked": False, "in_sync": False,
                "error": _index_unavailable_error()}
    wp = world_path if world_path is not None else _database_path(world)
    ip = _database_path(index)
    if index is world or _paths_same(wp, ip):
        return {"available": False, "checked": True, "in_sync": False,
                "error": _index_error("index_not_independent", "知识库与检索索引不能指向同一数据库文件。")}
    try:
        matched = bool(index_matches_changeset(world, index, int(changeset_id)))
    except Exception as exc:
        return {"available": False, "checked": True, "in_sync": False,
                "error": _index_error("index_unavailable", "检索索引损坏或无法读取，请重建后重试。", exc)}
    if not matched:
        return {"available": True, "checked": True, "in_sync": False,
                "error": _index_error("index_stale", "检索索引与已应用知识不一致，请重新同步。")}
    return {"available": True, "checked": True, "in_sync": True, "error": None}


def _status_payload(row, view: dict) -> dict:
    return {
        "ok": True,
        "changeset_id": int(row["id"]),
        "account_scope_id": int(row["account_scope_id"]),
        "group_scope_id": int(row["group_scope_id"]),
        "proposal_id": int(row["proposal_id"]) if row["proposal_id"] is not None else None,
        "world_status": str(row["status"]),
        "sync_status": view["status"],
        "retryable": view["retryable"],
        "sync": view,
    }


def sync_status(world, index, changeset_id: int, *, scope_set=None, index_error=None) -> dict:
    """返回可直接给管理 API 的同步状态；任何情况下都实核传入索引，index=None 视为不可核对。

    scope_set 由管理 API 从当前账号/群授权取得；与 changeset 的账号/群不一致即拒绝。
    index_error 用于调用方尝试打开索引即失败时保留具体原因（缺失/同文件/无法打开）。
    """
    row = _load_row(world, changeset_id, scope_set=scope_set)
    if str(row["status"]) not in _ELIGIBLE:
        return _status_payload(row, _public_state(row, _empty_state(SYNC_NOT_APPLICABLE), worklog_available=None))
    state = _empty_state()
    work_ok = None
    try:
        state, work_ok = _read_work_state(row, _work_file(world))
    except ReorgIndexError as exc:
        state = _empty_state(error={"code": exc.code, "message": str(exc)})
        work_ok = False
    try:
        world_path = _database_path(world)
    except Exception:
        world_path = None
    probe = _probe_index(world, index, int(row["id"]), world_path=world_path)
    if index is None and isinstance(index_error, dict) and index_error:
        probe["error"] = dict(index_error)
    view = _public_state(row, state, in_sync=probe["in_sync"], index_checked=probe["checked"],
                         index_available=probe["available"], index_error=probe.get("error"),
                         worklog_available=work_ok)
    return _status_payload(row, view)


def _cached_success(row, state: dict) -> dict:
    result = dict(state.get("result") or {})
    result.pop("sync", None)
    result.update({
        "ok": True, "changeset_id": int(row["id"]), "status": str(row["status"]),
        "already_synced": True,
    })
    view = _public_state(row, state, in_sync=True, index_checked=True, index_available=True,
                         worklog_available=True)
    result["sync"] = view
    result["sync_status"] = view["status"]
    return result


def _write_changeset(world, index, changeset_id: int, *, embedder=None, target_chars: int = 450) -> dict:
    row = _load_row(world, changeset_id)
    objects = world.execute(
        "SELECT object_id,temp_id,after_version FROM reorg_changeset_objects WHERE changeset_id=? ORDER BY object_id",
        (int(changeset_id),),
    ).fetchall()
    now = utc_now_iso()
    results = []
    purged, indexed = [], []
    with repo.transaction(index):
        for item in objects:
            oid = int(item["object_id"])
            obj = repo.get_object(world, oid, allow_archived=True)
            if obj is None:
                results.append({"object_id": oid, "action": "missing", "chunks": 0, "deleted": 0})
                continue
            kind = str(obj["object_type"])
            status = str(obj["status"])
            if status == "archived":
                deleted = indexer.delete_object_chunks(index, object_type=kind, object_id=oid)
                purged.append(oid)
                results.append({"object_id": oid, "object_type": kind, "status": "archived",
                                "action": "purged", "deleted": int(deleted), "chunks": 0,
                                "version": int(obj["version"])})
                continue
            header, body = _compose(kind, obj)
            written = indexer.write_object_chunks(
                index, object_id=oid, scope_id=int(obj["scope_id"]), header=header, body=body,
                source_version=int(obj["version"]), target_chars=int(target_chars),
                embedder=embedder, now=now,
            )
            indexed.append(oid)
            results.append({"object_id": oid, "object_type": kind, "status": status,
                            "action": "indexed", "deleted": int(written.deleted), "chunks": int(written.chunks),
                            "embeddings": int(written.embeddings), "version": int(obj["version"]),
                            "skipped_reason": written.skipped_reason})
    return {"ok": True, "changeset_id": int(changeset_id), "status": str(row["status"]),
            "objects": results, "purged": purged, "indexed": indexed,
            "chunks_total": sum(r.get("chunks", 0) for r in results),
            "deleted_total": sum(r.get("deleted", 0) for r in results)}


def sync_changeset(world, index, changeset_id: int, *, embedder=None, target_chars: int = 450,
                   scope_set=None) -> dict:
    """按 changeset 同步索引；状态独立落工作库，永不改 world.result_json。

    - 归档对象：删除 object chunks（含 FTS/向量）；活跃对象按当前 world 版本重建；
    - 索引写入在独立事务内，失败整批回滚；工作库失败状态/attempts 可重试；
    - 工作库元数据缺失或失效时，从已应用事实派生 pending；重试可恢复；
    - 已同步且索引与当前 world 一致时幂等返回 already_synced。
    """
    _assert_independent(world, index)
    row = _load_row(world, changeset_id, scope_set=scope_set)
    cid = int(row["id"])
    if str(row["status"]) not in _ELIGIBLE:
        raise ReorgIndexError("只有已应用或已补偿撤销的变更集可以同步索引", "not_applied")
    try:
        world_path = _work_file(world)
    except ReorgIndexError:
        raise
    prior, _work_ok = _read_work_state(row, world_path)
    if prior["status"] == SYNC_SYNCED:
        try:
            if index_matches_changeset(world, index, cid):
                return _cached_success(row, prior)
        except Exception:
            # 索引不可读/被重建时继续尝试正常写入；失败只记工作库，不改 world。
            pass
    now = utc_now_iso()
    try:
        claimed, claim_state = _claim_sync(row, world_path, now, prior["status"])
    except ReorgIndexError:
        raise
    except Exception as exc:
        raise ReorgIndexError(
            "同步记录工作库暂不可用；权威库已应用，可稍后重试。", "worklog_unavailable", 503,
        ) from exc
    if not claimed:
        # 其他 attempt 已把工作库回执记为 synced：只有传入索引实核一致才能当作当前已同步，
        # 否则该回执属于别的索引文件（或索引已变化），必须为传入索引重新占用尝试并真实重建。
        try:
            verified = bool(index_matches_changeset(world, index, cid))
        except Exception:
            verified = False
        if verified:
            return _cached_success(row, claim_state)
        try:
            claimed, claim_state = _claim_sync(row, world_path, utc_now_iso(), SYNC_SYNCED)
        except ReorgIndexError:
            raise
        except Exception as exc:
            raise ReorgIndexError(
                "同步记录工作库暂不可用；权威库已应用，可稍后重试。", "worklog_unavailable", 503,
            ) from exc
        if not claimed:
            try:
                verified = bool(index_matches_changeset(world, index, cid))
            except Exception:
                verified = False
            if verified:
                return _cached_success(row, claim_state)
            raise ReorgIndexError("无法为当前检索索引占用同步尝试，请稍后重试。", "sync_in_progress", 409)
    try:
        low = _write_changeset(world, index, cid, embedder=embedder, target_chars=target_chars)
        if not index_matches_changeset(world, index, cid):
            raise ReorgIndexError("索引写入后核对不一致，可重试。", "index_verification_failed")
    except Exception as exc:
        code = exc.code if isinstance(exc, ReorgIndexError) and exc.code else "index_failed"
        if code not in ("index_verification_failed",):
            code = "index_failed"
        finished = utc_now_iso()
        failed_state = dict(claim_state, status=SYNC_FAILED, finished_at=finished, updated_at=finished,
                            error={"code": code, "message": "索引同步失败，可稍后重试。",
                                   "error_type": type(exc).__name__})
        if not _save_state(world_path, row, failed_state):
            current, _ok = _read_work_state(row, world_path)
            if int(current.get("attempts") or 0) > int(failed_state.get("attempts") or 0):
                raise ReorgIndexError("同步租约已被较新的尝试接管，未覆盖其状态。", "sync_lease_lost", 409) from exc
        if isinstance(exc, ReorgIndexError):
            raise
        raise ReorgIndexError("索引同步失败，可稍后重试。", code) from exc
    finished = utc_now_iso()
    final_state = dict(claim_state, status=SYNC_SYNCED, finished_at=finished, updated_at=finished,
                       error=None, result=low)
    if not _save_state(world_path, row, final_state):
        # 可能是工作库失效，也可能是旧 lease 已被新 attempt 接管；后者绝不能覆盖新状态。
        current, _ok = _read_work_state(row, world_path)
        if int(current.get("attempts") or 0) > int(final_state.get("attempts") or 0):
            raise ReorgIndexError("同步租约已被较新的尝试接管，未覆盖其状态。", "sync_lease_lost", 409)
        raise ReorgIndexError("索引已重建但同步回执未能保存，请重试。", "sync_receipt_failed", 503)
    view = _public_state(row, final_state, in_sync=True, index_checked=True, index_available=True,
                         worklog_available=True)
    out = dict(low)
    out.update({"sync": view, "sync_status": view["status"]})
    return out


def mark_sync_failure(world, changeset_id: int, *, code: str, message: str, scope_set=None) -> dict:
    """记录一次在索引写入前即失败的尝试（如索引缺失/与 world 同路径）。"""
    row = _load_row(world, changeset_id, scope_set=scope_set)
    if str(row["status"]) not in _ELIGIBLE:
        raise ReorgIndexError("只有已应用或已补偿撤销的变更集可以同步索引", "not_applied")
    world_path = _work_file(world)
    prior, _ok = _read_work_state(row, world_path)
    now = utc_now_iso()
    try:
        claimed, state = _claim_sync(row, world_path, now, prior["status"])
    except Exception as exc:
        if isinstance(exc, ReorgIndexError):
            raise
        raise ReorgIndexError("同步记录工作库暂不可用；权威库已应用，可稍后重试。",
                              "worklog_unavailable", 503) from exc
    if not claimed:
        view = _public_state(row, state, in_sync=False, index_checked=True, index_available=False,
                             index_error=_index_error(str(code)[:80], str(message)[:300]),
                             worklog_available=True)
        return _status_payload(row, view)
    failed = dict(state, status=SYNC_FAILED, finished_at=now, updated_at=now, error={
        "code": str(code)[:80], "message": str(message)[:300],
    })
    if not _save_state(world_path, row, failed):
        current, _ok = _read_work_state(row, world_path)
        if int(current.get("attempts") or 0) > int(failed.get("attempts") or 0):
            raise ReorgIndexError("同步租约已被较新的尝试接管，未覆盖其状态。", "sync_lease_lost", 409)
        raise ReorgIndexError("同步失败状态未能保存；权威库已应用，可稍后重试。",
                              "worklog_unavailable", 503)
    return sync_status(world, None, int(row["id"]), scope_set=scope_set)


__all__ = [
    "sync_changeset", "sync_status", "mark_sync_failure", "describe_sync", "index_matches_changeset",
    "open_readonly_index", "ReorgIndexError", "database_path",
    "SYNC_PENDING", "SYNC_SYNCING", "SYNC_SYNCED", "SYNC_FAILED", "SYNC_STALE", "SYNC_NOT_APPLICABLE",
    "SYNC_LABELS", "SYNC_LOCK_SECONDS",
]
