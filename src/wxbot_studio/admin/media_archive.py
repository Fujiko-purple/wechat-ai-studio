"""Reviewed, account-private-first import using the existing plaintext media validator."""

from dataclasses import dataclass, field
import hashlib

from ..storage import worklog
from ..ontology import media_assets as assets
from . import data_media


@dataclass(frozen=True)
class Plan:
    expected: str
    report: dict
    entries: tuple = field(repr=False)


def inspect(cfg, owner):
    with data_media.connection(cfg) as world:
        assets.account(world, owner)
        account = world.execute("SELECT account_id,subject_wxid,enabled FROM accounts WHERE scope_id=?", (owner,)).fetchone()
        stored = [list(row) for row in world.execute(
            "SELECT id,digest,kind,block,version,enabled FROM media_assets WHERE account_scope_id=? ORDER BY id", (owner,))]
        existing = {(row[1], row[2], row[3]) for row in stored}
        entries, seen, sources = [], set(), []
        for source in ("account", "previous", "shared"):
            diagnostics = {}
            rows, missing = data_media.legacy(cfg, world, owner, source, diagnostics=diagnostics)
            selected, duplicates, unreadable = 0, 0, 0
            for row in rows:
                try:
                    digest = hashlib.sha256(row["file"].read_bytes()).hexdigest()
                except OSError:
                    unreadable += 1
                    diagnostics["counts"]["unreadable"] += 1
                    if len(diagnostics["items"]) < 50:
                        diagnostics["items"].append(dict(source=source, name=row["value"]["name"],
                            reason="unreadable", message="原文件暂不可读取。"))
                    else:
                        diagnostics["omitted"] += 1
                    continue
                key = (digest, row["value"]["kind"], row["value"]["block"])
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                selected += 1
                entries.append(dict(row, source=source, digest=digest, already_imported=key in existing))
            sources.append(dict(source=source, found=len(rows), missing=missing, unreadable=unreadable,
                                selected=selected, repeated=duplicates, exclusions=diagnostics))
        exclusions = dict(counts={key:sum(s["exclusions"]["counts"][key] for s in sources)
                                   for key in data_media.EXCLUSION_MESSAGES},
                          items=[item for s in sources for item in s["exclusions"]["items"]],
                          omitted=sum(s["exclusions"]["omitted"] for s in sources), counting="source_entries")
        review = [[r["id"],r["source"],r["digest"],r["value"],r["count"]] for r in entries]
        expected = worklog.digest(["plain-media-import-1", owner, list(account), stored, review, sources])
        return Plan(expected, dict(account=owner, sources=sources, unique=len(entries),
            already_imported=sum(r["already_imported"] for r in entries),
            new=sum(not r["already_imported"] for r in entries),
            missing=sum(s["missing"]+s["unreadable"] for s in sources),
            exclusions=exclusions,
            bytes=sum(r["size"] for r in entries), validates_images_on_apply=True), tuple(entries))


def apply(cfg, owner, expected):
    plan = inspect(cfg, owner)
    if expected != plan.expected:
        raise assets.MediaError("素材清单、内容或本地素材库已变化，请重新预览。", 409)
    imported = duplicates = failed = 0
    failures=[]
    # The established media API has one atomic transaction per item. Existing
    # entries are preserved; a repeat after interruption safely resumes by hash.
    with data_media.connection(cfg, write=True) as world:
        for row in plan.entries:
            try:
                data = row["file"].read_bytes()
                if hashlib.sha256(data).hexdigest() != row["digest"]:
                    raise assets.MediaError("预览后原素材发生变化。", 409)
                result = assets.add(world, owner, data, row["value"], origin="v3", legacy_count=row["count"])
                duplicates += int(result["duplicate"])
                imported += int(not result["duplicate"])
            except (assets.MediaError, OSError) as exc:
                failed += 1
                if len(failures)<50:
                    failures.append(dict(id=row["id"],source=row["source"],name=row["value"]["name"],
                        error=str(exc) if isinstance(exc,assets.MediaError) else "原文件暂不可读取。"))
    return dict(plan.report, applied=True, imported=imported, duplicates=duplicates, failed=failed,
                failures=failures,
                complete=failed == 0 and plan.report["missing"] == 0)
