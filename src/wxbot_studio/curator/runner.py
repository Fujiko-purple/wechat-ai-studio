"""One local background worker per authorised session. Do not hold a write lock over a network call."""

from __future__ import annotations

from contextlib import closing, nullcontext
import sqlite3
import httpx
from . import live_notes, model_routes, native_tools
import time

from ..core import events
from ..llm.providers import OpenAICompatClient
from ..ontology import archival
from ..ontology.draft_policy import digest, DraftError
from ..storage import db
from . import agent, archive_review, drafts, activity, comparison, view_checks, view_audit, discovery, sequence_review, topic_probe
from . import acceptance, program_recovery, manifest, semantic_targets, source_paging
from .inventory import Inventory, batch_metrics
from .investigation import investigate
from .manifest import MODEL, VERSION, Problem, authorize, verify_batch
from .program_ledger import ProgramReceiptStore
from .workspace import LIVE, Stopped, binding, initial
from .view_tools import ViewTools


def _provider(client):
    """Legacy evaluation harness only. Preserve the caller's injected transport gate."""
    spec = dict(
        provider="studio-govern",
        base_url=native_tools.BASE,
        model_id=MODEL,
        api_key_env="STUDIO_EVAL_KEY",
        context_window=1000000,
        max_output_tokens=4000,
        timeout_s=60,
        extra={
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
        },
    )
    return agent.make_llm_from_config({"llm": {"providers": [spec]}}, client=client)


PROGRAM_STOP_REASON = "任务已停止"
PROGRAM_CANCEL_POLL_SECONDS = 0.1


class ProgramCancelToken:
    """Per-batch lightweight cooperative token consumed by the existing ProgramExecutor.

    ProgramExecutor polls .cancelled at ~50Hz; this token throttles DB access to one tiny
    SELECT status, lease query per interval and only checks this task's job row. It never
    reloads job result/spec or long material text. Monotonic budget checks are cheap and
    evaluated on every access; all stop causes use one fixed safe reason.
    """

    def __init__(
        self, path, bucket, job, *, started, batch_started, budget,
        interval=PROGRAM_CANCEL_POLL_SECONDS, clock=time.monotonic, reader=None,
    ):
        self._path = path
        self._bucket = bucket
        self._job = job
        self._started = float(started)
        self._batch_started = float(batch_started)
        self._batch_seconds = float(budget.get("seconds", float("inf")))
        self._total_seconds = float(budget.get("total_seconds", float("inf")))
        try:
            self._interval = max(0.01, float(interval))
        except (TypeError, ValueError):
            self._interval = PROGRAM_CANCEL_POLL_SECONDS
        self._clock = clock
        self._reader = reader if callable(reader) else self._read_job_state
        self._last_poll = float("-inf")
        self._stopped = False
        self._reason = ""

    def _read_job_state(self):
        with closing(db.connect(self._path, readonly=True)) as conn:
            row = conn.execute(
                "SELECT status, lease FROM jobs WHERE bucket=? AND id=?",
                (self._bucket, self._job),
            ).fetchone()
        return None if row is None else (row["status"], row["lease"])

    def _stop(self):
        if not self._stopped:
            self._stopped = True
            self._reason = PROGRAM_STOP_REASON

    @property
    def cancelled(self):
        if self._stopped:
            return True
        now = self._clock()
        if (
            now - self._batch_started >= self._batch_seconds
            or now - self._started >= self._total_seconds
        ):
            self._stop()
            return True
        if now - self._last_poll >= self._interval:
            self._last_poll = now
            try:
                state = self._reader()
            except Exception:
                self._stop()
                return True
            if state is None:
                self._stop()
                return True
            try:
                status, lease = state
            except Exception:
                self._stop()
                return True
            if (
                status not in ("queued", "running")
                or type(lease) not in (int, float)
                or lease <= time.time()
            ):
                self._stop()
        return self._stopped

    @property
    def reason(self):
        if not self._stopped:
            _ = self.cancelled
        return self._reason if self._stopped else ""


def _merge(data, result, batch, number, spec):
    withdrawn = result.get("withdrawn", {})
    if withdrawn:
        data["discarded"].extend(withdrawn.values())
        data["drafts"] = [d for i, d in enumerate(data["drafts"]) if i not in withdrawn]
        for i, draft in enumerate(data["drafts"]):
            draft["index"] = i
    for draft in result["drafts"]:
        draft["index"] = len(data["drafts"])
        data["drafts"].append(draft)
    data["classes"].extend(result["classes"])
    for item in result.get("work_items", []):
        if any(old.get("id") == item.get("id") for old in data.setdefault("work_items", [])):
            raise Problem("同一工作稿在任务中重复出现，请核对断点。", 409)
        data["work_items"].append(item)
    data["discarded"].extend(result.get("discarded", []))
    data["findings"].extend(result["findings"])
    data["findings"].append(dict(title=f"第 {number} 批结论", detail=result["summary"]))
    data["processed"] += 0 if spec["mode"] == "catalog" else len(batch) if spec.get("source_refs") else sum(
        p.part + 1 == p.parts for p in batch
    )
    data["processed_parts"] += len(batch)
    data["remaining"] = spec["eligible"] - data["processed"]
    data["finished_batches"] = number
    data["summary"] = result["summary"]


def run(service, bucket, job, spec, scope, batches, previous, point=None):
    log = service.log
    data = initial(spec)
    local = spec["model"] == "local"
    program_store = None if local else ProgramReceiptStore(service.world_path)
    started = time.monotonic()

    transferred = False
    comparisons = set()

    def save_activity(event):
        nonlocal transferred
        claim = point is not None and not transferred and data.get("_resume") is point
        log.save(bucket, job, data, activity=event, claim=claim)
        if "compare" in spec.get("acceptance", {}):
            pair = acceptance.comparison(data["events"][event[0] - 1], event[1])
            if pair:
                comparisons.add(pair)
        transferred = transferred or claim

    notes = live_notes.Window(service, bucket, job) if spec["model"] in (MODEL, manifest.ACCOUNT) else None
    trace = activity.Activity(data, save_activity, notes=notes)

    def save_step(label, detail):
        if time.monotonic() - started >= spec["budget"]["total_seconds"]:
            raise Problem("本次任务已达总时间上限，请分批继续。")
        data["steps"].append(dict(label=label, detail=activity.safe_text(detail)[:400]))
        log.save(bucket, job, data)

    try:
        source_range = spec.get("catalog_source_grant")
        if source_range:
            range_detail = f"本次授权 {source_range['readable']} 条关联原话，按需分页读取，启动时不预载全文。"
        elif spec.get("discover"):
            range_detail = "按确认的知识范围试分，不读取群聊消息。"
        elif spec["mode"] == "catalog" and not spec["selected"]:
            range_detail = "核对现有知识，未选取群聊消息。"
        else:
            range_detail = f"本次选择 {spec['selected']} 条消息，共 {len(batches)} 批。"
        save_step(
            "确定处理范围", range_detail
        )
        trace.note(
            "context",
            "确定任务范围",
            range_detail + " · " + spec["model_label"],
            inputs=dict(
                task=spec["task"],
                mode=spec["mode"],
                model=spec["model_label"],
                dates=[spec["from_date"], spec["to_date"]],
                selected=spec["selected"],
                budget=spec["budget"] if not local else None,
                recover=spec["recover"],
            ),
        )
        with (
            closing(db.connect(service.world_path, readonly=True)) as world,
            closing(db.connect(service.index_path, readonly=True))
            if not local and not spec.get("audit_view") and not spec.get("discover") and not spec.get("archive_ids")
            else nullcontext() as index,
            httpx.Client(trust_env=False, follow_redirects=False)
            if not local and not service.llm
            else nullcontext() as transport,
            closing(OpenAICompatClient(client=transport))
            if not local and not service.llm
            else nullcontext() as client,
        ):
            inventory = Inventory(world, scope)
            if (
                spec["object"]
                and digest(inventory.inspect(spec["object"])) != spec["object_digest"]
            ):
                raise Problem("引用对象发生变化，请重新核对。")
            if spec["mode"] == "catalog" and spec["signature"] != inventory.signature():
                raise Problem("知识目录已更新，请重新预览。")
            data["findings"] = inventory.reconcile(spec["object"])
            data["inventory_count"] = len(data["findings"])
            save_step("知识库盘点", data["findings"][0]["detail"])
            trace.note(
                "context",
                "知识库盘点",
                data["findings"][0]["detail"],
                output={
                    "inventory": inventory.outline(),
                    "findings": data["findings"][:8],
                },
            )
            call = None if local else model_routes.worker(
                service, world, scope, spec, client, service.llm or native_tools.Pinned(
                    None, transport, spec["budget"], thinking=spec.get("gateway_thinking", "default"),
                    effort=spec.get("effort", "default") if spec["model"] == MODEL else "default",
                )
            )
            program_ancestors = ()
            if point is not None and not local and (point.get("reading_checkpoint") or program_recovery.point_has_program(point) or
                    any(isinstance(op, dict) and "work_item" in op for op in point.get("operations", []))):
                # Only run_program checkpoints need the server-bound recover=true owner chain.
                program_ancestors = program_recovery.receipt_owners(log, bucket, job, spec)
            for i, batch in enumerate(batches, 1):
                batch_started = time.monotonic()
                trace.batch = i
                trace.round = 0
                program_token = ProgramCancelToken(
                    log.path, bucket, job, started=started, batch_started=batch_started,
                    budget=spec["budget"],
                )
                saved_views = ViewTools(
                    log, bucket, inventory, spec.get("view_versions")
                )

                def recheck_program(context):
                    # Server-captured scope/batch/time only; never trust model-provided scope.
                    if (
                        not isinstance(context, dict)
                        or context.get("bucket") != bucket
                        or context.get("job") != job
                    ):
                        raise Problem("程序调用上下文不属于当前任务。", 403)
                    current = log.get(bucket, job)
                    if current.get("status") not in LIVE:
                        raise Problem("当前任务已停止，不能继续程序调用。", 409)
                    if current.get("version") != VERSION or spec.get("version") != VERSION:
                        raise Problem("任务版本已变化，不能继续程序调用。", 409)
                    authorize(world, scope.account_scope_id, scope.group_scope_id)
                    if binding(world, scope) != bucket:
                        raise Problem("群与账号的身份发生了变化。", 409)
                    verify_batch(
                        world,
                        scope,
                        batch,
                        subject=spec["object"] if spec.get("day_review") else None,
                        roster=spec.get("roster_digest"),
                    )
                    now = time.monotonic()
                    if now - batch_started >= spec["budget"]["seconds"]:
                        raise Problem("已达到单批时间上限，本批未计入进度。", 409)
                    if now - started >= spec["budget"]["total_seconds"]:
                        raise Problem("本次任务已达总时间上限，请分批继续。", 409)
                    return True

                def check(label, detail):
                    if binding(world, scope) != bucket:
                        raise Problem("群与账号的身份发生了变化。")
                    roles = verify_batch(
                        world,
                        scope,
                        batch,
                        subject=spec["object"] if spec.get("day_review") else None,
                        roster=spec.get("roster_digest"),
                    )
                    if spec.get("catalog_source_grant"):
                        source_paging.SourceReader(world, scope, spec["catalog_source_grant"]).verify()
                    elif spec.get("catalog_sources"):
                        current_sources, _ = manifest.catalog_sources(world, scope, spec)
                        if digest([p.reference() for p in current_sources]) != digest(spec.get("catalog_evidence", [])):
                            raise Problem("已授权的关联原话或来源关系发生变化，请重新预览。", 409)
                    # Previously read objects can be archived while a remote model call is in flight.
                    if not local and label not in ("核对目录", "核对原话"):
                        inventory.verified()
                    if spec.get("exploration"):
                        semantic_targets.verify(world, scope, spec["exploration"])
                    if spec.get("compare_ids"):
                        _, signature = comparison.select(inventory, spec["compare_ids"])
                        if signature != spec["comparison_digest"]:
                            raise Problem("核对名单、版本或来源发生变化，请重新预览。", 409)
                    if spec.get("audit_view"):
                        view_audit.current_view(log, bucket, spec["audit_view"], world, scope)
                    view_checks.verify_task(world, scope, spec)
                    saved_views.verify()
                    # Multi-section discovery enforces the batch deadline in each bounded
                    # Session. save_step also enforces total_seconds across every section.
                    if not spec.get("trial_limit") and time.monotonic() - batch_started >= spec["budget"]["seconds"]:
                        raise Problem("已达到单批时间上限，本批未计入进度。")
                    save_step(f"第 {i} 批 · {label}", detail)
                    return roles

                catalog = spec["mode"] == "catalog"
                roles = check(
                    "核对目录" if catalog else "核对原话",
                    f"可见知识 {len(inventory.rows)} 条。"
                    if catalog
                    else batch_metrics(batch),
                )
                if spec.get("archive_ids"):
                    result=archive_review.run(log,bucket,inventory,spec,call,trace,data["usage"],check)
                elif local:
                    trace.note(
                        "context",
                        "本地核对",
                        "仅统计，不向模型发送内容。",
                        output={
                            "messages": len(batch),
                            "catalogue": inventory.outline(),
                        },
                    )
                    result = dict(
                        drafts=[],
                        classes=[],
                        findings=[],
                        summary="仅核对现有知识，未读取群聊正文。"
                        if catalog
                        else batch_metrics(batch),
                    )
                elif spec.get("probe_topics"):
                    result=topic_probe.run(log,bucket,inventory,index,spec,call,trace,data["usage"],check)
                elif spec.get("sequence"):
                    result=sequence_review.run(inventory,index,spec,batch,call,trace,data["usage"],check)
                elif spec.get("discover"):
                    result = discovery.run(inventory, spec, call, trace, data["usage"], check,log,bucket)
                elif spec.get("audit_view"):
                    result = view_audit.run(
                        log, bucket, inventory, spec, call, trace, data["usage"], check
                    )
                else:
                    result = investigate(
                        world,
                        index,
                        inventory,
                        batch=batch,
                        tz=service.tz,
                        spec=acceptance.instructions(spec, data),
                        previous=previous,
                        prior=data,
                        llm=call,
                        checkpoint=check,
                        usage=data["usage"],
                        saved_views=saved_views,
                        trace=trace,
                        point=point,
                        speaker_roles=roles,
                        program_host=dict(
                            store=program_store, bucket=bucket, job=job,
                            recheck=recheck_program, ancestors=program_ancestors,
                            cancel_token=program_token,
                        ),
                    )
                check("完成分析", result["summary"])
                for draft in result["drafts"]:
                    if spec.get("archive_ids"):
                        archive_review.validate_task(spec,draft)
                        archival.check(world,draft)
                    else:
                        drafts.recheck(world, scope, draft)
                # Never persist an unfinished batch as progress, even if an event is already visible.
                check("复核结果", "依据、范围与候选版本核对完成")
                data["_resume"] = None
                _merge(data, result, batch, i, spec)
                if spec.get("acceptance"):
                    data["acceptance_result"] = acceptance.evaluate(
                        spec["acceptance"], data, comparisons, selection=spec.get("exploration"))
                receipts = batch if not local and not catalog and not spec.get("source_refs") and not spec.get("sequence") else ()
                log.save(bucket, job, data, completed=receipts)
                if spec.get("acceptance"):
                    assessment = data["acceptance_result"]
                    trace.note("checkpoint", "核对已保存成果", acceptance.summary(assessment),
                               output={"rows": assessment["rows"]})
                trace.note(
                    "finish",
                    "批次已完成",
                    result["summary"],
                    output=dict(
                        classes=len(result["classes"]),
                        drafts=len(result["drafts"]),
                        work_items=len(result.get("work_items", [])),
                        processed=data["processed"],
                        processed_parts=data["processed_parts"],
                        remaining=data["remaining"],
                    ),
                )
            if local and not spec.get("archive_ids"):
                data["summary"] = (
                    "本地盘点完成。仅统计消息和知识来源，未调用模型，未修改增量进度。"
                )
            elif len(batches) > 1:
                data["summary"] = (
                    f"已完成 {len(batches)} 批，生成 {len(data['drafts'])} 份知识草案、"
                    f"{len(data['classes'])} 份分类草案。具体结论见各批记录。"
                )
            if data["remaining"]:
                data["summary"] += f" 还有 {data['remaining']} 条未完整处理。"
            log.save(
                bucket,
                job,
                data,
                status="partial" if data["remaining"] else "completed",
            )
        events.emit("知识管家", "部分整理已完成" if data["remaining"] else "本次整理完成",
                    level="WARNING" if data["remaining"] else "INFO",
                    metrics={"耗时": events.elapsed(started), "可见知识": len(inventory.rows),
                             "已处理消息": data["processed"], "知识草案":len(data["drafts"]),
                             "分类草案":len(data["classes"]), "调用":data["usage"]["calls"]})
    except Stopped:
        events.emit("知识管家", "任务已停止，已完成的批次保留", level="WARNING")
        return
    except Exception as exc:
        # Never persist provider responses, credentials or raw exceptions.
        message = (
            str(exc)
            if isinstance(exc, (Problem, DraftError))
            else (
                "读取数据失败，请核对知识库与索引。"
                if isinstance(exc, sqlite3.Error)
                else "分析未完成，请检查模型连接和任务范围。"
            )
        )
        current = log.get(bucket, job)
        saved = {key: current[key] for key in initial(spec)}
        saved.update(summary=activity.safe_text(message)[:500], usage=data["usage"])
        for event in saved["events"]:
            if event["status"] == "running":
                event.update(status="error", summary="任务中止，未完成该操作。")
        try:
            failure = activity.Activity(
                saved,
                lambda event: log.save(
                    bucket,
                    job,
                    saved,
                    status="partial" if saved["finished_batches"] else "failed",
                    activity=event,
                ),
            )
            failure.batch, failure.round = trace.batch, trace.round
            failure.note(
                "finish",
                "调查中断",
                saved["summary"],
                status="error",
                output={
                    "completed_batches": saved["finished_batches"],
                    "checkpoint": bool(saved["_resume"]),
                },
            )
        except Stopped:
            pass
