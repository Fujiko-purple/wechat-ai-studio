"""One confirmed replay, in memory. Only the per-call metering goes to the private journal."""

from __future__ import annotations

from contextlib import closing
import os
from types import SimpleNamespace

import httpx

from ..core.logging import public_text
from ..core.message_text import visible
from ..curator import discovery, manifest, shadow, suggestions, topic_turn, workspace
from ..curator.inventory import Inventory
from ..llm.providers import OpenAICompatClient
from ..llm.types import LLMError
from ..search import index_integrity
from ..storage import worklog
from . import data_assistant, data_studio
from .data import db_path, open_readonly

LABELS = {"base": "原检索", "catalog": "参考目录", "supplement": "按主题补查"}


def batches(path, world, scope, payload, keys):
    log = workspace.Journal(path)
    bucket = workspace.binding(world, scope)
    jobs, more, _ = suggestions._jobs(
        log, bucket, payload.get("before", ""), payload.get("focus", "")
    )
    result = []
    for job in jobs:
        if not job["classes"] or job["status"] != "completed":
            continue
        try:
            definitions = suggestions.definitions(log, bucket, job["id"], world, scope)
        except manifest.Problem:
            continue
        names = [
            discovery._clean(public_text(d["name"], keys))[:48] for d in definitions[:2]
        ]
        report = suggestions._summary(job)
        result.append(
            dict(
                run=job["id"],
                at=job["created_at"],
                titles=names,
                count=len(definitions),
                entries=report["total"] if report else None,
            )
        )
    return dict(
        items=result, next=more, enabled=bool(os.environ.get("STUDIO_EVAL_KEY"))
    )


def _snapshot(cfg, scope):
    return SimpleNamespace(
        cfg=cfg,
        scope=scope.scope_set,
        owner_key=scope.account.get("subject_wxid"),
        room_key=scope.group.get("wx_group_id"),
    )


def _present(study, report, clean):
    # Local consecutive numbers link visible material across the three answers.
    # Neither raw message keys nor provider request/response envelopes leave this call.
    numbers = {}
    expanded = {c.identity for c in study.extra}
    previous = set()
    for mode, result in study.results.items():
        arm = report["arms"][mode]
        evidence = []
        for item in topic_turn._assets(result):
            p = item.provenance
            identity = p.get("identity")
            slot = numbers.setdefault((identity, item.content), len(numbers) + 1)
            raw = p.get("object_id") or (
                p.get("parent_id") if p.get("parent_type") == "object" else None
            )
            oid = int(raw) if str(raw).isdecimal() and len(str(raw)) <= 16 else None
            obj = study.inv.rows.get(oid)
            title = (
                clean(obj["name"])[:100]
                if obj
                else ("历史消息" if p.get("msg_uid") else "相关资料")
            )
            evidence.append(
                dict(
                    no=slot,
                    title=title,
                    text=clean(item.content),
                    object=oid if obj else None,
                    via_topic=mode == "supplement" and identity in expanded,
                )
            )
        used = {r["no"] for r in evidence}
        arm.update(
            answer=clean(result.reply.text),
            evidence=evidence,
            queries=[
                clean(p.standalone_query)[:300] for _, p in result.plan.local_plans()
            ],
            added=sorted(used - previous) if mode != "base" else [],
            lost=sorted(previous - used),
        )
        previous = used
    report["directions"] = [
        dict(name=clean(study.offers[n - 1]["name"]), query=clean(q))
        for (_, n), (_, q) in study.signals.items()
    ]
    return report


def trial_mode(body):
    """Explicit time mode. Omitted mode keeps the historical draft experiment request shape."""
    raw = body.get("mode", "draft")
    if not isinstance(raw, str) or raw not in topic_turn.TRIAL_MODES:
        raise manifest.Problem(
            "不支持的试算模式：只能选择当前草案实验、用当前知识回答旧问或截止原消息的历史正式分类。",
            409,
        )
    if raw in topic_turn.FORMAL_MODES and "run" in body:
        raise manifest.Problem("正式分类试算只读取已发布的正式分类，不接受分类草稿批次。", 409)
    return raw


def compare(cfg, world, index, scope, anchor, action, body, keys):
    mode = trial_mode(body)
    if mode == "draft":
        return _draft_compare(cfg, world, index, scope, anchor, action, body, keys)
    return _formal_compare(cfg, world, index, scope, anchor, action, body, keys, mode)


def _formal_compare(cfg, world, index, scope, anchor, action, body, keys, mode):
    """Trial entry for formally published classes: current knowledge or as-of cutoff only."""
    from . import data_discussions
    from ..context.grounding import resolve_scopes

    recent = body.get("recent", 100)
    path = db_path(cfg, "paths.world_db")
    inv = Inventory(world, scope)
    if (
        index_integrity.object_versions(world, index, scope.readable_ids())["issues"]
        or world.execute(
            "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
        ).fetchone()
    ):
        raise manifest.Problem("知识与索引版本未对齐，请先核对运行状态。", 409)
    study = topic_turn.PublishedTrial(
        inv, index, anchor, mode, window=recent, call=None, persona=shadow.PERSONA
    )
    if not study.supported and study.snapshot.get("reason") == "scope_denied":
        raise manifest.Problem("账号或群授权已变化，请重新选择。", 403)
    owner, audience = worklog.identity(
        world, scope.account_scope_id, scope.group_scope_id
    )
    scope_args = dict(
        account_scope_id=scope.account_scope_id, group_scope_id=scope.group_scope_id
    )
    shot = _snapshot(cfg, resolve_scopes(world, **scope_args))
    signature = inv.signature()
    bound = [
        "topic-published-v1",
        mode,
        inv.binding,
        signature,
        body.get("ref"),
        study.anchor["msg_uid"],
        study.anchor["ts_ms"],
        body.get("window"),
        recent,
        study.fingerprint,
        study.snapshot.get("epoch"),
        bool(study.snapshot.get("enabled")),
        shadow.MODEL,
    ]
    if action == "topic-preview":
        public = study.preview(lambda s: shadow.clean(s, keys, shot))
        return dict(
            public,
            ready=bool(os.environ.get("STUDIO_EVAL_KEY")) and study.supported,
            model=manifest.LABELS[shadow.MODEL],
            available=len(inv.rows),
            ticket=(data_assistant._ticket(bound) if study.supported else None),
        )
    if not study.supported:
        raise manifest.Problem(
            study.knowledge().get("reason_text")
            or "此模式在当前入口不受支持，未执行。",
            409,
        )
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise manifest.Problem(
            "本次启动未配置 DeepSeek 4.1 Flash，本地试查仍可使用。", 409
        )

    def recheck(fresh):
        resolution = resolve_scopes(fresh, **scope_args)
        if not resolution.allowed or resolution.scope_set != scope:
            raise manifest.Problem("群权限已变化，请重新核对。", 403)
        current = Inventory(fresh, scope)
        record = data_discussions.original(fresh, scope, body.get("ref"))
        fresh_snapshot = topic_turn.published_snapshot(
            fresh, scope.account_scope_id, scope.group_scope_id, mode, study.cutoff_ms
        )
        if (
            current.binding != inv.binding
            or current.signature() != signature
            or not record
            or record["msg_uid"] != study.anchor["msg_uid"]
            or record["ts_ms"] != study.anchor["ts_ms"]
            or not fresh_snapshot.get("available")
            or fresh_snapshot.get("fingerprint") != study.fingerprint
            or data_discussions._before(
                fresh,
                resolution,
                record,
                recent,
                cfg.get("app.timezone", "Asia/Shanghai"),
                keys,
            )[0]
            != body.get("window")
        ):
            raise manifest.Problem(
                "原话、连续前文、正式分类快照或知识库已变化，请重新打开预览。", 409
            )

    def label(purpose):
        return topic_turn.FORMAL_LABELS[mode] + (
            " · 规划" if purpose == "router" else " · 主回复试算"
        )

    try:
        claim = data_assistant._confirm(body, bound)
        with closing(
            OpenAICompatClient(
                client=httpx.Client(trust_env=False, follow_redirects=False)
            )
        ) as client:
            guard = shadow.Loopback(
                client, shot, cfg, expected_binding=inv.binding, recheck=recheck
            )
            study.call = data_studio._lab_call(
                guard, path, owner, audience, claim=claim, label=label
            )
            study.run()
        with open_readonly(path) as fresh:
            fresh.execute("BEGIN")
            recheck(fresh)
        return study.report(lambda s: shadow.clean(s, keys, shot))
    except worklog.Conflict as exc:
        raise manifest.Problem(str(exc), 409) from None
    except shadow.Refused as exc:
        raise manifest.Problem(str(exc), 409) from None
    except (
        LLMError,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
    ):
        raise manifest.Problem(
            "正式分类试算未完成。可在用量统计核对本轮调用。重新预览后再试。", 503
        ) from None


def _draft_compare(cfg, world, index, scope, anchor, action, body, keys):
    from . import data_discussions
    from ..context.grounding import resolve_scopes

    run = body.get("run")
    if not isinstance(run, str) or not run:
        raise manifest.Problem("请选择已完成的分类草稿。", 409)
    recent = body.get("recent", 100)
    path = db_path(cfg, "paths.world_db")
    log = workspace.Journal(path)
    inv = Inventory(world, scope)
    job = log.get(inv.binding, run)
    if job["status"] != "completed":
        raise manifest.Problem("请选择已完成的分类草稿。", 409)
    if (
        index_integrity.object_versions(world, index, scope.readable_ids())["issues"]
        or world.execute(
            "SELECT 1 FROM sync_dead_letters WHERE resolved_at IS NULL LIMIT 1"
        ).fetchone()
    ):
        raise manifest.Problem("知识与索引版本未对齐，请先核对运行状态。", 409)
    study = topic_turn.Experiment(
        inv, index, anchor, log, run, window=recent, call=None, persona=shadow.PERSONA
    )
    owner, audience = worklog.identity(
        world, scope.account_scope_id, scope.group_scope_id
    )
    scope_args = dict(
        account_scope_id=scope.account_scope_id, group_scope_id=scope.group_scope_id
    )
    shot = _snapshot(cfg, resolve_scopes(world, **scope_args))
    signature = inv.signature()
    bound = [
        "topic-answers-v2",
        "draft",
        inv.binding,
        signature,
        run,
        study.definitions,
        body["ref"],
        body["window"],
        recent,
        shadow.MODEL,
    ]
    if action == "topic-preview":
        return dict(
            ready=bool(os.environ.get("STUDIO_EVAL_KEY")),
            model=manifest.LABELS[shadow.MODEL],
            timeline=len(study.expected),
            quoted=len(study.outside),
            available=len(inv.rows),
            topics=[shadow.clean(v["name"], keys, shot) for v in study.offers],
            preview_chars=sum(len(visible(r[1]).text) for r in study.expected),
            ticket=data_assistant._ticket(bound),
            max_calls=topic_turn.DRAFT_MAX_CALLS,
            mode="draft",
            supported=True,
            knowledge=topic_turn.knowledge_report("draft"),
        )

    def recheck(fresh):
        resolution = resolve_scopes(fresh, **scope_args)
        if not resolution.allowed or resolution.scope_set != scope:
            raise manifest.Problem("群权限已变化，请重新核对。", 403)
        current = Inventory(fresh, scope)
        record = data_discussions.original(fresh, scope, body["ref"])
        if (
            current.binding != inv.binding
            or current.signature() != signature
            or not record
            or study.definitions
            != worklog.digest(
                suggestions.definitions(log, inv.binding, run, fresh, scope)
            )
            or data_discussions._before(
                fresh,
                resolution,
                record,
                recent,
                cfg.get("app.timezone", "Asia/Shanghai"),
                keys,
            )[0]
            != body["window"]
        ):
            raise manifest.Problem("原话、连续前文或知识库已变化，请重新打开。", 409)

    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise manifest.Problem(
            "本次启动未配置 DeepSeek 4.1 Flash，本地试查仍可使用。", 409
        )

    def label(purpose):
        return LABELS[study.mode] + (
            " · 规划" if purpose == "router" else " · 主回复试算"
        )

    try:
        claim = data_assistant._confirm(body, bound)
        with closing(
            OpenAICompatClient(
                client=httpx.Client(trust_env=False, follow_redirects=False)
            )
        ) as client:
            guard = shadow.Loopback(
                client, shot, cfg, expected_binding=inv.binding, recheck=recheck
            )
            study.call = data_studio._lab_call(
                guard, path, owner, audience, claim=claim, label=label
            )
            report = study.run()
        with open_readonly(path) as fresh:
            fresh.execute("BEGIN")
            recheck(fresh)
        result = _present(study, report, lambda s: shadow.clean(s, keys, shot))
        result.update(
            mode="draft",
            knowledge=topic_turn.knowledge_report("draft"),
            max_calls=topic_turn.DRAFT_MAX_CALLS,
            calls=len(report.get("requests") or ()),
        )
        return result
    except worklog.Conflict as exc:
        raise manifest.Problem(str(exc), 409) from None
    except shadow.Refused as exc:
        raise manifest.Problem(str(exc), 409) from None
    except (
        LLMError,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
    ):
        raise manifest.Problem(
            "对照未完成。可在用量统计核对本轮调用。重新预览后再试。", 503
        ) from None
