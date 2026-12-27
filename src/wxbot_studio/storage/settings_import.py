"""Private incoming prompt versions, independent of the operator's open form and active versions."""

from __future__ import annotations

import json
from . import local_secrets, worklog

KIND = "v3-prompts"


def header(log, owner, revision=None):
    if not worklog.exists(log, "studio_imports"):
        return None
    where = "" if revision is None else " AND revision=?"
    row = log.execute(
        "SELECT revision,stamp,created FROM studio_imports WHERE owner=? AND kind=?"
        + where
        + " ORDER BY revision DESC LIMIT 1",
        (owner, KIND) if revision is None else (owner, KIND, revision),
    ).fetchone()
    if row:
        return dict(revision=row[0], created=row[2])


def _binding(owner, revision, stamp):
    return worklog.digest([KIND, owner, revision, stamp])


def read(log, owner, revision):
    if (
        type(revision) is not int
        or not 0 < revision < 2**63
        or not worklog.exists(log, "studio_imports")
    ):
        raise ValueError("请选择已迁入的版本。")
    row = log.execute(
        "SELECT stamp,protected FROM studio_imports WHERE owner=? AND kind=? AND revision=?",
        (owner, KIND, revision),
    ).fetchone()
    if not row:
        raise ValueError("此账号没有相应的迁移稿。")
    bundle = json.loads(
        local_secrets.open_text(row[1], _binding(owner, revision, row[0]))
    )
    if worklog.digest(bundle) != row[0]:
        raise ValueError("迁移稿校验失败。")
    return bundle


def save(log, owner, bundle):
    stamp = worklog.digest(bundle)
    hit = log.execute(
        "SELECT revision FROM studio_imports WHERE owner=? AND kind=? AND stamp=?",
        (owner, KIND, stamp),
    ).fetchone()
    if hit:
        read(log, owner, hit[0])
        return hit[0], False
    idx = (header(log, owner) or {}).get("revision", 0) + 1
    data = local_secrets.protect_text(
        worklog.encode(bundle), _binding(owner, idx, stamp)
    )
    log.execute(
        "INSERT INTO studio_imports VALUES(?,?,?,?,?,?)",
        (owner, idx, KIND, stamp, worklog.utc_now_iso(), data),
    )
    if read(log, owner, idx) != bundle:
        raise ValueError("迁移稿回读失败，已中止。")
    return idx, True
