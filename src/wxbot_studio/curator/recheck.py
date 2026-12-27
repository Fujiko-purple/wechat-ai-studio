"""Read-only, post-approval retrieval check. Never infer the created ID from a title."""

from __future__ import annotations

from contextlib import closing
import sqlite3

from ..ontology import approved as approvals, draft_policy as policy, repo
from ..search import approved_sync
from ..storage import db
from . import manifest, trials


_Skip = approvals.Unverified


def _questions(diff, fingerprint, alias):
    trial = diff.get("trial")
    queries = diff.get("queries")
    if (
        not isinstance(trial, dict)
        or not isinstance(queries, dict)
        or trial.get("status") not in ("ok", "warning")
    ):
        raise _Skip("unsupported", "没有完整的送审前对照记录，无法按原问法复测。")
    positives, negatives = queries["positives"], queries["negatives"]
    cutoff = trial["before_ms"]
    if not (
        isinstance(positives, list)
        and isinstance(negatives, list)
        and len(positives) >= 2
        and len(negatives) >= 1
        and len(positives) + len(negatives) <= 12
        and type(cutoff) is int
        and 0 < cutoff < 2**63
        and type(trial.get("locate_literal", False)) is bool
        and trial["method"] == (trials._ALIAS_METHOD if alias else trials._METHOD)
        and trial["questions_hash"] == policy.digest([positives, negatives])
        and trial["fingerprint"] == fingerprint
    ):
        raise _Skip("unsupported", "原问法、检索方法或提案标识不完整，不能可靠对照。")
    questions = positives + negatives
    cases = trial["cases"]
    if (
        not isinstance(cases, list)
        or len(cases) != len(questions)
        or len(set(questions)) != len(questions)
    ):
        raise _Skip("unsupported", "原问法与试查明细不一致，未评分。")
    for i, (text, case) in enumerate(zip(questions, cases)):
        if not (
            isinstance(text, str)
            and 1 <= len(text.strip()) <= 2000
            and case["text"] == text.strip()
            and case["positive"] is (i < len(positives))
            and type(case["before"]) is bool
            and type(case["after"]) is bool
        ):
            raise _Skip("unsupported", "原问法或正反例记录不一致，未评分。")
    return cases, cutoff


def _evaluate(world, cfg, pid):
    change = approvals.resolve(world, pid)
    proposal = change.proposal
    diff = proposal["diff"]
    if proposal["action_type"]=="archive_object":
        with closing(db.connect(cfg.path("paths.index_db"),readonly=True)) as index:
            index.execute("BEGIN")
            text=approved_sync.check_archival_index(world,index,change,int(cfg.get("index.target_chunk_chars",450)))
        return dict(status="ok",summary=text,syncable=False,cases=[])
    meta = diff[policy.MARKER]
    scope = manifest.authorize(world, meta["account"], meta["group"])
    names = proposal["action_type"] == "add_alias"
    cases, cutoff = _questions(diff, meta["fingerprint"], names)
    oid = change.obj["id"]
    evidence = list(change.evidence)
    if any(ts >= cutoff for ts in change.evidence.values()):
        raise _Skip("stale", "原消息不在当时的检索时间范围内。")
    rows = []
    with closing(db.connect(cfg.path("paths.index_db"), readonly=True)) as index:
        index.execute("BEGIN")
        target_only = approved_sync.verified_index(
            world, index, change, int(cfg.get("index.target_chunk_chars", 450))
        )
        for q in cases:
            recalled, selected, original, _ = trials._probe(
                world, index, scope, q["text"], cutoff, oid, evidence, names,
                locate_literal=diff["trial"].get("locate_literal", False)
            )
            actual = bool(selected)
            rows.append(
                dict(
                    text=q["text"],
                    positive=q["positive"],
                    preview=q["after"],
                    selected=actual,
                    recalled=recalled,
                    evidence=original,
                    passed=actual == q["positive"],
                )
            )
    misses = sum(c["positive"] and not c["selected"] for c in rows)
    errors = sum(not c["positive"] and c["selected"] for c in rows)
    changes = sum(c["preview"] != c["selected"] for c in rows)
    summary = f"共 {len(rows)} 题，正例漏选 {misses} 题，反例误入 {errors} 题。与送审前草案不同的有 {changes} 题。"
    return dict(
        status="warning" if misses or errors else "ok",
        object_id=oid,
        version=change.obj["version"],
        target_only=target_only,
        summary=summary,
        cases=rows,
    )


def approved(world, cfg, proposal_id):
    """Call while the administrator's read-only world snapshot is open; never store a verdict."""
    try:
        return _evaluate(world, cfg, proposal_id)
    except _Skip as exc:
        pending = exc.status in ("target_pending", "needs_model")
        return dict(
            status="pending_sync" if pending else exc.status,
            summary=str(exc),
            syncable=exc.status == "target_pending",
            cases=[],
        )
    except (manifest.Problem, policy.DraftError, repo.RepositoryError):
        return dict(
            status="stale",
            summary="账号、群授权、引用来源或目标状态已变化，请重新核对。",
            cases=[],
        )
    except (sqlite3.Error, OSError, trials._Unavailable):
        return dict(
            status="unavailable",
            summary="正式索引或检索通道暂不可用，本次未评分。",
            cases=[],
        )
    except (
        TypeError,
        ValueError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        return dict(
            status="unsupported",
            summary="原审核或试查记录不完整，不支持复测。",
            cases=[],
        )
