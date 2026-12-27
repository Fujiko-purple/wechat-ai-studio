"""Copy explicit legacy account/group identities for local Studio use only."""

from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import json
import re

from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso


class IdentityError(ValueError):
    pass


@dataclass(frozen=True)
class Plan:
    expected: str
    world_digest: str
    report: dict
    records: tuple = field(repr=False)


def _registry(root):
    root = Path(root).resolve()
    path = root / "data" / "accounts.json"
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root) or path.stat().st_size > 4 * 1024**2:
        raise IdentityError("旧账号登记文件不在允许范围或无法读取。")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(accounts, dict) or not accounts or len(accounts) > 100:
        raise IdentityError("旧账号登记格式不明确，不能推测账号身份。")
    found, subjects = [], set()
    for key, entry in accounts.items():
        if not isinstance(entry, dict):
            raise IdentityError("旧账号登记记录无效。")
        identity, subject = entry.get("id"), entry.get("subject_id")
        if (identity != key or not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identity)
                or not isinstance(subject, str) or not re.fullmatch(r"wxid_[A-Za-z0-9_-]{1,95}", subject)
                or subject in subjects):
            raise IdentityError("旧账号稳定身份缺失、重复或矛盾，不能按显示名绑定。")
        subjects.add(subject)
        name = entry.get("display_name")
        enabled = entry.get("enabled", entry.get("state") != "disabled")
        if not isinstance(name, str) or not name.strip() or len(name) > 200 or type(enabled) is not bool:
            raise IdentityError("旧账号显示名或启用标记无法核对。")
        groups = entry.get("groups")
        if not isinstance(groups, list) or len(groups) > 1000:
            raise IdentityError("旧账号缺少明确群 ID 列表，需要先核对其专属群配置。")
        admitted = {}
        for group in groups:
            gid = group.get("id") if isinstance(group, dict) else None
            if not isinstance(gid, str) or not re.fullmatch(r"[0-9]{1,40}@chatroom", gid):
                raise IdentityError("旧群记录缺少明确的群 ID，不能按群名绑定。")
            label = group.get("label", gid)
            if not isinstance(label, str) or not label or len(label) > 200:
                raise IdentityError("旧群显示名无效。")
            admitted[gid] = label
        private = root / "data" / "accounts" / identity
        found.append(dict(id=identity, subject=subject, name=name.strip(), enabled=enabled,
                          legacy_state=str(entry.get("state", "unknown")), groups=sorted(admitted.items()),
                          private_files={name:(private / name).is_file() for name in
                                         ("persona.md", "groups.yaml", "memory.db", "ai_settings.json", "ai_settings.override.json")},
                          private_stickers=(private / "stickers").is_dir()))
    return tuple(sorted(found, key=lambda row:row["id"]))


def _world_digest(world):
    return worklog.digest([[list(row) for row in world.execute(sql)] for sql in (
        "SELECT id,scope_type,scope_key FROM scopes ORDER BY id",
        "SELECT scope_id,account_id,subject_wxid,display_name,enabled FROM accounts ORDER BY scope_id",
        "SELECT scope_id,wx_group_id,name,enabled FROM groups ORDER BY scope_id",
        "SELECT account_scope_id,group_scope_id,state,version FROM account_groups ORDER BY account_scope_id,group_scope_id")])


def inspect(legacy_root, world_path):
    root, target = Path(legacy_root).resolve(), Path(world_path).resolve()
    if target.is_relative_to(root) or not target.is_file():
        raise IdentityError("目标必须是独立的现有 Studio 数据库。")
    source = _registry(root)
    with closing(db.connect(target, readonly=True)) as world:
        world.execute("BEGIN")
        accounts = [dict(row) for row in world.execute("SELECT * FROM accounts")]
        groups = {row["wx_group_id"]:dict(row) for row in world.execute("SELECT * FROM groups")}
        report, new_groups, new_links = [], set(), 0
        for record in source:
            matches = [a for a in accounts if a["account_id"] == record["id"] or a["subject_wxid"] == record["subject"]]
            if len(matches) > 1 or matches and matches[0]["subject_wxid"] != record["subject"]:
                raise IdentityError("现有账号与旧稳定身份冲突，不能建立第二份相同身份。")
            current = matches[0] if matches else None
            row = dict(name=record["name"], source_id=record["id"], subject=record["subject"],
                       account_scope_id=current["scope_id"] if current else None,
                       action="existing" if current else "create", legacy_state=record["legacy_state"],
                       private_files=record["private_files"], private_stickers=record["private_stickers"], groups=[])
            for gid, label in record["groups"]:
                group = groups.get(gid)
                if not group:
                    new_groups.add(gid)
                binding = world.execute("SELECT state FROM account_groups WHERE account_scope_id=? AND group_scope_id=?",
                    (current["scope_id"], group["scope_id"])).fetchone() if current and group else None
                if not binding:
                    new_links += 1
                row["groups"].append(dict(source_id=gid, name=group["name"] if group else label,
                    group_scope_id=group["scope_id"] if group else None,
                    relation=binding["state"] if binding else "create"))
            report.append(row)
        digest = _world_digest(world)
    return Plan(worklog.digest(["identity-import-1", str(root), source, digest]), digest,
                dict(accounts=report, new_accounts=sum(r["action"] == "create" for r in report),
                     new_groups=len(new_groups), new_relationships=new_links,
                     creates_runtime_channels=False, enables_sending=False), source)


def apply(legacy_root, world_path, expected):
    plan = inspect(legacy_root, world_path)
    if expected != plan.expected:
        raise IdentityError("账号登记或 Studio 权限已变化，请重新预览。")
    with closing(db.connect(world_path)) as world:
        world.execute("BEGIN IMMEDIATE")
        try:
            if _world_digest(world) != plan.world_digest:
                raise IdentityError("核对后账号权限发生变化，请重新预览。")
            stamp = utc_now_iso()
            for record, preview in zip(plan.records, plan.report["accounts"]):
                aid = preview["account_scope_id"]
                if aid is None:
                    aid = _scope(world, "account", record["id"], stamp)
                    world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                                  (aid, record["id"], record["subject"], record["name"], int(record["enabled"]), stamp, stamp))
                for (gid, label), group in zip(record["groups"], preview["groups"]):
                    room = group["group_scope_id"]
                    if room is None:
                        # Another source account in the same batch may have added it.
                        old = world.execute("SELECT scope_id FROM groups WHERE wx_group_id=?", (gid,)).fetchone()
                        room = old[0] if old else _scope(world, "group", gid, stamp)
                        if not old:
                            world.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)",
                                          (room, gid, label, stamp, stamp))
                    if group["relation"] == "create":
                        world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",
                                      (aid, room, stamp))
            world.commit()
        except BaseException:
            world.rollback()
            raise
    result = inspect(legacy_root, world_path)
    return dict(plan.report, applied=bool(plan.report["new_accounts"] or plan.report["new_groups"] or plan.report["new_relationships"]),
                resulting_accounts=result.report["accounts"])


def _scope(world, kind, key, stamp):
    row = world.execute("SELECT id,scope_type FROM scopes WHERE scope_key=?", (key,)).fetchone()
    if row:
        if row["scope_type"] != kind:
            raise IdentityError("旧身份与 Studio 中其他类型的范围冲突。")
        return row["id"]
    return world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", (kind, key, stamp)).lastrowid
