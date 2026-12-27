"""Import original records append-only while preserving all curated knowledge."""

from contextlib import closing
from dataclasses import dataclass, field
from collections import Counter
from pathlib import Path
import hashlib
import json

from ..access.wechat_io import V3MessageSource, map_v3_row
from ..access.ingest import ingest_messages
from ..storage import db, worklog
from ..ontology import original_knowledge
from ..storage.schema_world import utc_now_iso

SYSTEM = "wxbot_v3"
KNOWLEDGE_COLUMNS = ("id", "group_id", "category", "title", "content", "tags", "source", "enabled", "created_at", "updated_at")


class ImportConflict(ValueError):
    pass


@dataclass(frozen=True)
class Plan:
    expected: str
    source_digest: str
    world_digest: str
    origin: str
    report: dict
    messages: tuple = field(repr=False)
    knowledge: tuple = field(repr=False)


def _hash(rows):
    result = hashlib.sha256()
    for row in rows:
        result.update(worklog.encode(list(row)).encode("utf-8"))
        result.update(b"\n")
    return result.hexdigest()


def _origin(source):
    return worklog.digest(["v3-source", str(Path(source).resolve()).casefold()])


def _world_digest(world):
    queries = [
        "SELECT scope_id,wx_group_id,enabled FROM groups ORDER BY scope_id",
        "SELECT id,scope_type,scope_key FROM scopes ORDER BY id",
        "SELECT msg_uid,group_scope_id,source_local_id,sender_wxid,content,ts_ms FROM messages ORDER BY msg_uid",
        "SELECT * FROM migration_map ORDER BY source_system,source_table,source_pk",
        "SELECT id,version,status,scope_id FROM objects ORDER BY id",
    ]
    parts = [_hash(world.execute(sql)) for sql in queries]
    if worklog.exists(world, "legacy_knowledge_snapshots"):
        parts.append(_hash(world.execute("SELECT id,source_pk,revision,source_hash,present FROM legacy_knowledge_snapshots ORDER BY id")))
    else:
        parts.append(_hash(()))
    return worklog.digest(parts)


def _latest(world):
    if not worklog.exists(world, "legacy_knowledge_snapshots"):
        return {}
    return {r["source_pk"]: dict(r) for r in world.execute(
        "SELECT k.* FROM legacy_knowledge_snapshots k JOIN "
        "(SELECT source_pk,max(revision) AS revision FROM legacy_knowledge_snapshots WHERE source_system=? GROUP BY source_pk) x "
        "ON k.source_pk=x.source_pk AND k.revision=x.revision WHERE k.source_system=?", (SYSTEM, SYSTEM))}


def _mapped(world, raw):
    row = world.execute("SELECT target_type,target_id,source_hash,status FROM migration_map "
                        "WHERE source_system=? AND source_table='knowledge' AND source_pk=?", (SYSTEM, str(raw["id"]))).fetchone()
    if row is None:
        return dict(target_object_id=None,target_version=None,mapping_status="unmapped",mapping_difference="unmapped")
    oid = int(row["target_id"]) if str(row["target_id"] or "").isdigit() else None
    target = world.execute("SELECT version,scope_id FROM objects WHERE id=?",(oid,)).fetchone() if oid else None
    content_hash = worklog.digest([str(raw["title"] or ""), str(raw["content"] or "")])
    return dict(target_object_id=oid if target else None, target_version=target[0] if target else None,
                mapping_status=row["status"], mapping_difference=("source_changed" if content_hash!=row["source_hash"] else
                    "target_missing" if oid and not target else "same_source"))


def inspect(source_path, world_path):
    """Read one source snapshot and one world snapshot. No table creation or file writes."""
    source_path, world_path = Path(source_path).resolve(), Path(world_path).resolve()
    if not source_path.is_file() or not world_path.is_file() or source_path.samefile(world_path):
        raise ImportConflict("需要独立且可读的来源库和 Studio 世界库。")
    if "wechat-ai-bot-v3" in (part.casefold() for part in world_path.parts):
        raise ImportConflict("目标必须为 Studio 自己的世界库。")
    with closing(db.connect(world_path,readonly=True)) as world, V3MessageSource(source_path) as source:
        world.execute("BEGIN")
        source.conn.execute("BEGIN")
        origin = _origin(source_path)
        if worklog.exists(world,"real_import_runs"):
            others=world.execute("SELECT 1 FROM real_import_runs WHERE source_system=? AND source_origin<>? LIMIT 1",(SYSTEM,origin)).fetchone()
            if others:
                raise ImportConflict("来源路径与既有原文归档不同，请核对来源。")
        global_row=world.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()
        if global_row is None:
            raise ImportConflict("目标缺少全局知识范围。")
        groups={r["wx_group_id"]:r["scope_id"] for r in world.execute("SELECT scope_id,wx_group_id FROM groups")}
        existing={}
        by_uid={}
        for r in world.execute("SELECT msg_uid,group_scope_id,source_local_id,sender_wxid,content,ts_ms FROM messages"):
            item=tuple(r)
            by_uid[r["msg_uid"]]=item
            if r["source_local_id"]:
                key=(r["group_scope_id"],r["source_local_id"])
                if key in existing and existing[key]!=item:
                    raise ImportConflict("目标存档有重复来源标识，需先核对。")
                existing[key]=item
        changes=[]
        source_hash=hashlib.sha256()
        messages=Counter()
        issues=[]
        for raw in source.conn.execute("SELECT rowid AS source_row,* FROM messages ORDER BY rowid"):
            messages["source"]+=1
            source_hash.update(worklog.encode(dict(raw)).encode("utf-8"))
            source_hash.update(b"\n")
            if raw["group_id"] not in groups:
                messages["unknown_scope"]+=1
                continue
            room=groups[raw["group_id"]]
            item=map_v3_row(raw,group_scope_id=room)
            compare=(item["msg_uid"],room,item["source_local_id"],item["sender_wxid"],item["content"],item["ts_ms"])
            previous=existing.get((room,item["source_local_id"])) or by_uid.get(item["msg_uid"])
            if any(n.startswith("uid_group_mismatch:") for n in item["identity_notes"]) or previous and previous!=compare:
                messages["conflict"]+=1
                if len(issues)<12: issues.append(raw["source_row"])
                continue
            if previous:
                messages["existing"]+=1
            else:
                changes.append(item)
                existing[(room,item["source_local_id"])]=compare
                by_uid[item["msg_uid"]]=compare
                messages["new"]+=1
        latest=_latest(world)
        snapshots=[]
        knowledge=Counter()
        categories=Counter()
        seen=set()
        mapping=Counter()
        for row in source.conn.execute("SELECT * FROM knowledge ORDER BY id"):
            raw={key:row[key] for key in KNOWLEDGE_COLUMNS}
            pk=str(raw["id"])
            seen.add(pk)
            knowledge["source"]+=1
            categories[str(raw["category"] or "")]+=1
            source_hash.update(worklog.encode(raw).encode("utf-8"))
            source_hash.update(b"\n")
            if raw["group_id"] and raw["group_id"] not in groups:
                knowledge["unknown_scope"]+=1
                continue
            scope=groups[raw["group_id"]] if raw["group_id"] else global_row[0]
            digest=worklog.digest(raw)
            before=latest.get(pk)
            relation=_mapped(world,raw)
            if scope == global_row[0] and relation["target_object_id"]:
                scope = world.execute("SELECT scope_id FROM objects WHERE id=?", (relation["target_object_id"],)).fetchone()[0]
            mapping[relation["mapping_difference"]]+=1
            if before and before["source_hash"]==digest and before["present"]:
                knowledge["existing"]+=1
                continue
            if type(raw["enabled"]) is not int or raw["enabled"] not in (0,1):
                raise ImportConflict("旧知识有无法核实的启用标记。")
            snapshots.append(dict(raw=raw,scope_id=scope,source_pk=pk,source_hash=digest,
                                  revision=before["revision"]+1 if before else 1,present=1,**relation))
            knowledge["changed" if before else "new"]+=1
        for pk,before in latest.items():
            if pk not in seen and before["present"]:
                snapshots.append(dict(before,raw=json.loads(before["raw_json"]),revision=before["revision"]+1,present=0))
                knowledge["removed_at_source"]+=1
        old_missing=world.execute("SELECT source_pk FROM migration_map WHERE source_system=? AND source_table='knowledge'",(SYSTEM,))
        missing=sum(row[0] not in seen for row in old_missing)
        report=dict(messages=dict(messages),knowledge=dict(knowledge),categories=dict(categories),
                    mapping=dict(mapping),old_mappings_absent_from_source=missing,conflict_source_rows=issues,
                    can_apply=not (messages["conflict"] or messages["unknown_scope"] or knowledge["unknown_scope"]))
        source_digest=source_hash.hexdigest()
        world_digest=_world_digest(world)
        expected=worklog.digest(["real-import-1",origin,source_digest,world_digest])
        return Plan(expected,source_digest,world_digest,origin,report,tuple(changes),tuple(snapshots))


def apply(source_path, world_path, expected):
    """Call after the operator's backup. Recompute scope and source before any write."""
    plan=inspect(source_path,world_path)
    if not isinstance(expected,str) or expected!=plan.expected:
        raise ImportConflict("来源或目标已变化，请重新预览导入差异。")
    if not plan.report["can_apply"]:
        raise ImportConflict("存在消息身份冲突或未知群，请先核对预览。")
    if not plan.messages and not plan.knowledge:
        return dict(plan.report,applied=False,inserted_messages=0,knowledge_versions=0)
    with closing(db.connect(world_path)) as world:
        if not worklog.exists(world,"legacy_knowledge_snapshots"):
            raise ImportConflict("请先在备份后升级 Studio 导入结构。")
        world.execute("BEGIN IMMEDIATE")
        try:
            if _world_digest(world)!=plan.world_digest:
                raise ImportConflict("目标在核对后已变化，请重新预览。")
            if world.execute("SELECT 1 FROM runtime_turns WHERE status IN ('pending','running','delivering','held') LIMIT 1").fetchone():
                raise ImportConflict("目标仍有活动回复任务，请停止接收并核对后导入。")
            stamp=utc_now_iso()
            world.execute("INSERT INTO real_import_runs VALUES(?,?,?,?,?,?)",
                          (plan.expected,SYSTEM,plan.origin,plan.source_digest,stamp,worklog.encode(plan.report)))
            result=ingest_messages(world,plan.messages)
            if result.inserted!=len(plan.messages) or result.failed or result.conflict:
                raise ImportConflict("消息补入校验失败，整批已回滚。")
            for entry in plan.knowledge:
                raw=entry["raw"]
                world.execute("""INSERT INTO legacy_knowledge_snapshots(
                    source_system,source_pk,revision,source_hash,scope_id,category,title,content,tags,source,
                    enabled,present,raw_json,target_object_id,target_version,mapping_status,mapping_difference,batch_id,observed_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (SYSTEM,entry["source_pk"],entry["revision"],entry["source_hash"],entry["scope_id"],
                     str(raw["category"] or ""),str(raw["title"] or ""),str(raw["content"] or ""),str(raw["tags"] or ""),str(raw["source"] or ""),
                     raw["enabled"],entry["present"],worklog.encode(raw),entry["target_object_id"],entry["target_version"],
                     entry["mapping_status"],entry["mapping_difference"],plan.expected,stamp))
            world.commit()
        except BaseException:
            world.rollback()
            raise
    return dict(plan.report,applied=True,inserted_messages=len(plan.messages),knowledge_versions=len(plan.knowledge),batch=plan.expected)


def query(world, scope_ids, **kwargs):
    return original_knowledge.query(world, scope_ids, **kwargs)


def record(world, scope_ids, snapshot_id):
    try:
        return original_knowledge.record(world, scope_ids, snapshot_id)
    except original_knowledge.OriginalError as exc:
        raise ImportConflict(str(exc)) from exc
