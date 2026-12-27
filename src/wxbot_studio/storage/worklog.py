"""Studio's local working database. Knowledge and approvals stay in world.db."""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import time

from . import db
from .schema_world import utc_now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, bucket TEXT NOT NULL, status TEXT NOT NULL, lease INTEGER NOT NULL,
  created_at TEXT NOT NULL, spec TEXT NOT NULL, result TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON jobs(bucket) WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS by_scope ON jobs(bucket, created_at DESC);
CREATE TABLE IF NOT EXISTS receipts(
  bucket TEXT NOT NULL, uid TEXT NOT NULL, stamp TEXT NOT NULL, part INTEGER NOT NULL, job TEXT NOT NULL,
  PRIMARY KEY(bucket, uid, stamp, part)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS activity_details(
  job TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, seq INTEGER NOT NULL,
  body TEXT NOT NULL, PRIMARY KEY(job,seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS origins(bucket TEXT PRIMARY KEY, since TEXT NOT NULL);
"""


CONSOLE = """
CREATE TABLE IF NOT EXISTS studio_profiles(
 owner TEXT NOT NULL, revision INTEGER NOT NULL, action TEXT NOT NULL,
 body TEXT NOT NULL, created_at TEXT NOT NULL, base_digest TEXT NOT NULL,
 PRIMARY KEY(owner,revision), CHECK (action IN ('draft','activate','reset'))
);
CREATE TABLE IF NOT EXISTS studio_contexts(
 trace_id TEXT PRIMARY KEY, owner TEXT NOT NULL, audience TEXT NOT NULL,
 saved INTEGER NOT NULL, expires INTEGER NOT NULL, content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS context_owner ON studio_contexts(owner,saved DESC);
CREATE TABLE IF NOT EXISTS studio_trials(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, created_at TEXT NOT NULL,
 state TEXT NOT NULL, meta TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trial_owner ON studio_trials(owner,created_at DESC);
CREATE TABLE IF NOT EXISTS studio_services(
 owner TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), settings TEXT NOT NULL, protected BLOB NOT NULL,
 PRIMARY KEY(owner,kind,name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_imports(
 owner TEXT NOT NULL,revision INTEGER NOT NULL,kind TEXT NOT NULL,stamp TEXT NOT NULL,
 created TEXT NOT NULL,protected BLOB NOT NULL,
 PRIMARY KEY(owner,kind,revision), UNIQUE(owner,kind,stamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_search(
 owner TEXT PRIMARY KEY,version INTEGER NOT NULL,settings TEXT NOT NULL,updated TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_search_checks(
 owner TEXT NOT NULL,uid TEXT NOT NULL,created INTEGER NOT NULL,PRIMARY KEY(owner,uid)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_search_counts(
 audience TEXT NOT NULL,day TEXT NOT NULL,taken INTEGER NOT NULL,
 PRIMARY KEY(audience,day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_search_cache(
 audience TEXT NOT NULL,digest TEXT NOT NULL,created INTEGER NOT NULL,content TEXT NOT NULL,
 PRIMARY KEY(audience,digest)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_daily_plans(
 bucket TEXT NOT NULL, revision INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 account INTEGER NOT NULL, room INTEGER NOT NULL, config TEXT NOT NULL, saved_ms INTEGER NOT NULL,
 PRIMARY KEY(bucket,revision)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_daily_runs(
 bucket TEXT NOT NULL, day TEXT NOT NULL, member INTEGER NOT NULL, revision INTEGER NOT NULL,
 job TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, reserved INTEGER NOT NULL DEFAULT 0,
 counted INTEGER NOT NULL, created_ms INTEGER NOT NULL,
 PRIMARY KEY(bucket,day,member),
 FOREIGN KEY (bucket,revision) REFERENCES studio_daily_plans(bucket,revision)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_memo_drafts(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, audience TEXT NOT NULL,
 created_ms INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memo_audience ON studio_memo_drafts(audience,created_ms DESC);
CREATE TABLE IF NOT EXISTS studio_games(
 bucket TEXT PRIMARY KEY, revision INTEGER NOT NULL, config TEXT NOT NULL,
 state TEXT NOT NULL, updated_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_game_events(
 bucket TEXT NOT NULL, event_id TEXT NOT NULL, stamp TEXT NOT NULL,
 result TEXT NOT NULL, created_ms INTEGER NOT NULL, PRIMARY KEY(bucket,event_id)
);
CREATE TABLE IF NOT EXISTS studio_cases(
 owner TEXT NOT NULL, audience TEXT NOT NULL, trace_id TEXT NOT NULL, revision INTEGER NOT NULL,
 origin TEXT NOT NULL, reason TEXT NOT NULL, targets TEXT NOT NULL, archived INTEGER NOT NULL,
 updated TEXT NOT NULL, PRIMARY KEY(owner, audience, trace_id, revision)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_public_policy(
 owner TEXT PRIMARY KEY, version INTEGER NOT NULL, epoch INTEGER NOT NULL,
 settings TEXT NOT NULL, updated INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS studio_model_search(
 owner TEXT PRIMARY KEY, version INTEGER NOT NULL, epoch INTEGER NOT NULL,
 settings TEXT NOT NULL, updated INTEGER NOT NULL
) WITHOUT ROWID;
"""


class Conflict(ValueError):
    pass


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=True,
    )


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def location(world_path):
    p = Path(world_path)
    return p.with_name(p.name + ".govern.db")


def identity(world, account, room=None):
    if type(account) is not int or not 0 < account < 2**63:
        raise ValueError("请选择账号。")
    account_row = world.execute(
        "SELECT scope_id,account_id,subject_wxid FROM accounts WHERE scope_id=? AND enabled=1",
        (account,),
    ).fetchone()
    if not account_row:
        raise ValueError("该账号不可用。")
    owner = digest(list(account_row))
    if room is None:
        return owner
    if type(room) is not int or not 0 < room < 2**63:
        raise ValueError("请选择有效的群。")
    group = world.execute(
        """
        SELECT g.wx_group_id FROM groups g JOIN account_groups ag ON ag.group_scope_id=g.scope_id
        WHERE g.scope_id=? AND g.enabled=1 AND ag.account_scope_id=? AND ag.state='active'
    """,
        (room, account),
    ).fetchone()
    if not group:
        raise ValueError("当前账号无权使用这个群。")
    return owner, digest([owner, room, group[0]])


def exists(conn, table):
    return (
        conn is not None
        and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


@contextmanager
def open_work(world_path, *, write=False):
    path = location(world_path)
    if not write and not path.is_file():
        yield None
        return
    if (
        path.is_symlink()
        or path.resolve().parent != Path(world_path).resolve().parent
        or (path.exists() and path.stat().st_nlink != 1)
        or "wechat-ai-bot-v3" in (p.casefold() for p in path.resolve().parts)
    ):
        raise ValueError("需要独立的 Studio 工作库。")
    with closing(db.connect(path, readonly=not write)) as conn:
        if write:
            conn.executescript(SCHEMA + CONSOLE)
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("BEGIN")
        try:
            yield conn
            if write:
                conn.commit()
        finally:
            if conn.in_transaction:
                conn.rollback()


def revision(conn, owner, *, number=None, applied=False):
    if not exists(conn, "studio_profiles"):
        return None
    suffix = " AND action!='draft'" if applied else ""
    params = (owner,)
    if number is not None:
        suffix += " AND revision=?"
        params += (number,)
    row = conn.execute(
        "SELECT revision,action,body,created_at,base_digest FROM studio_profiles "
        "WHERE owner=?" + suffix + " ORDER BY revision DESC LIMIT 1",
        params,
    ).fetchone()
    if not row:
        return None
    return dict(
        revision=row[0], action=row[1], value=json.loads(row[2]), at=row[3], base=row[4]
    )


def history(conn, owner, before=None):
    if not exists(conn, "studio_profiles"):
        return []
    return [
        dict(revision=r[0], action=r[1], at=r[2])
        for r in conn.execute(
            "SELECT revision,action,created_at FROM studio_profiles WHERE owner=? AND revision<? "
            "ORDER BY revision DESC LIMIT 31",
            (owner, before or 2**63 - 1),
        )
    ]


def save(world_path, owner, previous, action, value, base, *, services=None):
    if action not in ("draft", "activate", "reset"):
        raise ValueError("未知的保存方式。")
    with open_work(world_path, write=True) as conn:
        if services is not None and services != dict(conn.execute(
            "SELECT name,version FROM studio_services WHERE owner=? AND kind='model'", (owner,)
        )):
            raise Conflict("服务设置在确认期间发生变更，请重新预览。")
        current = revision(conn, owner)
        latest = current["revision"] if current else 0
        if previous != latest:
            raise Conflict("其他页面已保存更新。当前输入已保留，请核对最新版本。")
        conn.execute(
            "INSERT INTO studio_profiles VALUES(?,?,?,?,?,?)",
            (owner, latest + 1, action, encode(value), utc_now_iso(), base),
        )
        if action != "draft":
            days = value.get("capture", 0) if action == "activate" else 0
            # A longer period never extends a previously recorded message.
            now = int(time.time())
            conn.execute(
                "UPDATE studio_contexts SET expires=min(expires,saved+?) WHERE owner=?",
                (int(days) * 86400, owner),
            )
            conn.execute(
                "DELETE FROM studio_contexts WHERE expires<=? OR (owner=? AND ?=0)",
                (now, owner, days),
            )
        return latest + 1


def record(world_path, trace_id, owner, audience, profile_revision, content):
    """Store only after the corresponding turn has persisted and the same opt-in is still active."""
    with open_work(world_path, write=True) as conn:
        entry = revision(conn, owner, applied=True)
        if (
            not entry
            or entry["revision"] != profile_revision
            or entry["action"] != "activate"
        ):
            return False
        days = entry["value"].get("capture")
        if type(days) is not int or days not in (1, 3, 7):
            return False
        now = int(time.time())
        conn.execute("DELETE FROM studio_contexts WHERE expires<=?", (now,))
        conn.execute(
            "INSERT INTO studio_contexts VALUES(?,?,?,?,?,?)",
            (trace_id, owner, audience, now, now + days * 86400, encode(content)),
        )
        conn.execute(
            """DELETE FROM studio_contexts WHERE owner=? AND trace_id NOT IN (
               SELECT trace_id FROM studio_contexts WHERE owner=? ORDER BY saved DESC,rowid DESC LIMIT 100)""",
            (owner, owner),
        )
        return True


def read_context(world_path, trace_id, owner, audience):
    with open_work(world_path) as conn:
        if not exists(conn, "studio_contexts"):
            return None
        row = conn.execute(
            "SELECT content,saved,expires FROM studio_contexts "
            "WHERE trace_id=? AND owner=? AND audience=? AND expires>?",
            (trace_id, owner, audience, int(time.time())),
        ).fetchone()
        if not row:
            return None
        return dict(content=json.loads(row[0]), saved=row[1], expires=row[2])


def trial(world_path, owner, trial_id, state, meta):
    """A unique trial is claimed before the (optional) billed request. No request text is stored."""
    with open_work(world_path, write=True) as conn:
        if state == "running":
            result = conn.execute(
                "INSERT OR IGNORE INTO studio_trials VALUES(?,?,?,?,?)",
                (trial_id, owner, utc_now_iso(), state, encode(meta)),
            )
            if result.rowcount != 1:
                raise Conflict("这次试聊已经提交。请在用量明细核对，或重新预览。")
        else:
            conn.execute(
                "UPDATE studio_trials SET state=?,meta=? WHERE id=? AND owner=? AND state='running'",
                (state, encode(meta), trial_id, owner),
            )
