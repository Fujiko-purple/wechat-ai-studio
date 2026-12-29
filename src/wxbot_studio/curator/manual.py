"""Manual governance service. A signed range is not permission to publish."""

from __future__ import annotations

from ..core.message_text import visible as message_view

from contextlib import closing
from datetime import datetime
import hmac
import os
import secrets
import threading
import time
from zoneinfo import ZoneInfo
from urllib.parse import quote

from ..core import events
from ..ontology import archival, draft_policy, repo
from ..storage import db
from ..storage.schema_world import utc_now_iso
from . import activity, drafts, manifest, runner, view_store, recovery, evidence_tools, prompt_rules, program_view, program_recovery, task_workbench
from . import (
    archive_review,
    catalog_tools,
    comparison,
    coverage_report,
    source_review,
    summary,
    view_checks,
    view_audit,
    discovery,
    sequence_review,
    topic_probe,
)
from .inventory import Inventory
from . import gateway_capabilities, live_notes, model_routes, native_tools
from . import acceptance, semantic_targets, source_paging
from .manifest import MODEL, LABELS, Problem, authorize, collect, source
from .workspace import Journal, binding, dumps

_SIGNING_KEY = secrets.token_bytes(32)
_EXPIRY_MS = 15 * 60 * 1000


def _sign(prefix, bucket, spec):
    return hmac.digest(
        _SIGNING_KEY, dumps([prefix, bucket, spec]).encode(), "sha256"
    ).hex()


def _confirm(token):
    if isinstance(token, str) and len(token) <= 130 and token.isascii():
        parts = token.split(".")
        if (
            len(parts) == 3
            and parts[0].isdigit()
            and 0 <= int(time.time() * 1000) - int(parts[0]) < _EXPIRY_MS
        ):
            return ".".join(parts[:2]), int(parts[0])
    raise Problem("范围确认已失效，请重新预览。", 409)


def _spawn(fn):
    threading.Thread(target=fn, name="studio-curator", daemon=True).start()


def _followup(log, bucket, parent):
    if not parent:
        return None
    prior = log.get(bucket, parent)
    if prior["status"] in ("running", "queued"):
        raise Problem("请等待当前任务结束或停止后再继续核对。", 409)
    return dict(
        task=prior["task"],
        summary=acceptance.followup(prior),
        suggestions=[
            dict(title=d["title"], reason=d["reason"][:250])
            for d in prior["drafts"][:5]
        ],
        categories=[
            dict(name=c["name"], definition=c["definition"])
            for c in prior["classes"][:5]
        ],
    )


def _citations(world, scope, keys, refs):
    evidence = []
    for uid in keys:
        stamp, piece = refs[uid]
        current = source(world, scope.group_scope_id, uid)
        if not current or manifest.source_stamp(current) != stamp:
            evidence.append(
                dict(
                    uid=uid,
                    sender="原话已变化",
                    stale=True,
                    text="无法还原，送审前请重新核对。",
                )
            )
        else:
            start = piece * manifest.BATCH_CHARS
            value = message_view(current["content"]).text[start : start + manifest.BATCH_CHARS]
            evidence.append(
                dict(
                    uid=uid,
                    sender=activity.safe_text(current["sender_name"] or "群成员"),
                    text=activity.safe_text(value)[:1200]
                    + ("…" if len(value) > 1200 else ""),
                    ts=current["ts_ms"],
                )
            )
    return evidence


def _public(world, scope, row, tz=None, *, index_path=None):
    """Resolve quoted text on demand. Never substitute edited messages for a historical version."""
    acceptance.report(row)
    row["recovery"] = recovery.describe(row)
    row["work_items"] = [_work_public(world, scope, item, index_path=index_path) for item in row.get("work_items", [])]
    row.pop("work_receipts", None)
    row.pop("catalog_evidence", None)
    reading_state = row.pop("_reading_state", None)
    source_state = row.pop("_source_reading_state", None)
    source_grant = row.pop("catalog_source_grant", None)
    if row.get("status") not in ("queued", "running"):
        if reading_state:
            try:
                reader = task_workbench.Workbench(world, None, scope, allowed_uids=set(),
                    task_id=row["id"], defer_observation=True)
                row["reading_progress"] = reader.restore_reading_state(reading_state)
                if len(row["reading_progress"]["objects"]) != len(reading_state.get("entries", {})):
                    row["reading_progress"].update(status="invalidated",
                        total_objects=len(reading_state.get("entries", {})),
                        message="部分旧材料已不可见，历史覆盖不能继续使用。")
            except (Problem, ValueError, KeyError, TypeError):
                row["reading_progress"] = {"objects": [], "complete_objects": 0,
                    "total_objects": row.get("reading_progress", {}).get("total_objects", 0),
                    "status": "invalidated", "message": "旧阅读范围或版本已失效，需重新核对。"}
        if source_state and source_grant:
            try:
                row["source_progress"] = source_paging.SourceReader(world, scope, source_grant, source_state).status()
            except (Problem, ValueError, KeyError, TypeError):
                row["source_progress"] = dict(row.get("source_progress", {}), status="invalidated", valid=False,
                    pending_pages=0, message="关联原话已有变化，旧覆盖不能继续使用。")
    for finding in row.get("findings",[]):
        lead=finding.get("archive_candidate")
        if lead:
            try:
                current=archival.inspect(world,scope.account_scope_id,scope.group_scope_id,lead["id"])
                if lead["version"]!=current["base_version"] or lead["impact"]!=current["impact"]:
                    lead["stale"]=True
            except draft_policy.DraftError:
                lead["stale"]=True
    if row.get("archive_ids"):
        for draft in row["drafts"]:
            if draft.get("proposal_id"):
                continue
            try:
                archive_review.validate_task(row,draft)
                archival.check(world,draft)
            except draft_policy.DraftError:
                draft["archive_stale"]=True
    if row.get("sequence") and row["drafts"]:
        try:
            sequence_review.matches(Inventory(world, scope), row, row["drafts"][0])
        except Problem:
            row["source_stale"] = True
    if row.get("source_refs"):
        try:
            source_review.selection(Inventory(world, scope), row, tz)
        except Problem:
            row["source_stale"] = True
    if row.get("compare_ids"):
        try:
            _, stamp = comparison.select(Inventory(world, scope), row["compare_ids"])
        except Problem:
            stamp = None
        row["comparison_stale"] = stamp != row.get("comparison_digest")
    if row.get("view_checks"):
        try:
            view_checks.verify_task(world, scope, row)
        except Problem:
            row["samples_stale"] = True
            row["recovery"] = None
            row.pop("operator_samples", None)
            row.pop("view_checks", None)
    row.setdefault("events", [])
    for key in (
        "_resume",
        "point_digest",
        "begin",
        "end",
        "signature",
        "version",
        "object_digest",
        "comparison_digest",
        "view_checks_digest",
        "audit_digest",
        "discovery_digest",
        "discovery_materials",
        "resume_digest",
        "sequence_digest",
        "probe_digest",
        "archive_digest",
        "archive_stamps",
        "actor_digest",
        "roster_digest",
        "_day",
        "parent_digest",
        "view_versions",
    ):
        row.pop(key, None)
    for finding in row.get("findings", []):
        report = finding.get("discovery")
        if report and "contrast" not in report:
            report["contrast"] = discovery.contrast(report["rows"])
    for old in row.get("discarded", []):
        if "correction_refs" in old:
            old["correction"] = _citations(
                world, scope, old["correction"], old.pop("correction_refs")
            )
            old["prior_evidence"] = _citations(
                world, scope, old["prior_evidence"], old.pop("prior_refs")
            )
    for item in [*row["drafts"], *row["classes"]]:
        item["evidence"] = _citations(
            world, scope, item["evidence"], item["references"]
        )
        for field in (
            "references",
            "account",
            "group",
            "fingerprint",
            "archive_stamp",
            "payload",
            "source_hashes",
            "review_guard",
            "dependencies",
        ):
            item.pop(field, None)
    return row


def _work_receipt(world, scope, item, *, index_path=None):
    receipt = task_workbench.find_submission(world, scope, item, run_id=item["task_id"])
    if receipt and receipt.get("proposal_id"):
        proposal = world.execute("SELECT review_status FROM proposals WHERE id=? AND run_id=?",
                                 (receipt["proposal_id"], item["task_id"])).fetchone()
        if proposal is None:
            raise Problem("工作稿的正式提案已不可核实。", 409)
        receipt.update(review_status=proposal[0], href=f"/inbox/{receipt['proposal_id']}")
    if receipt and receipt.get("draft_id"):
        from . import reorganization_store, reorg_index
        receipt.update(reorganization_store.task_handoff_status(world, scope, receipt["draft_id"]))
        receipt["href"] += "&task=" + quote(item["task_id"], safe="")
        if receipt.get("draft_href"):
            receipt["draft_href"] += "&task=" + quote(item["task_id"], safe="")
        if receipt.get("changeset_id"):
            index, error = reorg_index.open_readonly_index(index_path)
            try:
                current = reorg_index.sync_status(world, index, receipt["changeset_id"], scope_set=scope, index_error=error)
            finally:
                if index is not None:
                    index.close()
            receipt.update(sync_status=current["sync_status"], sync=current["sync"])
    return receipt


def _sibling_conflicts(world, scope, items, target):
    """Advise on overlapping drafts without authorizing, submitting or promoting any of them."""
    def objects(item):
        ids = {s["id"] for s in item["observed"] if s["kind"] == "object"}
        if item["kind"] == "classification":
            definition = item["payload"].get("definition") or {}
            ids.update(d["object_id"] for d in definition.get("semantic", {}).get("decisions", ()))
        return ids

    affected = objects(target)
    conflicts = []
    for item in items:
        if item["id"] == target["id"] or "relation" not in (item["kind"], target["kind"]):
            continue
        overlap = sorted(affected & objects(item))
        if overlap and not task_workbench.find_submission(world, scope, item, run_id=item["task_id"]):
            conflicts.append(dict(title=activity.safe_text(item["title"]), kind=item["kind"], object_ids=overlap))
    return conflicts


def _work_public(world, scope, item, *, index_path=None):
    result = task_workbench.public_item(item)
    result["task_id"] = item["task_id"]
    result["versions"] = [{k: old[k] for k in ("kind", "id", "version")} for old in item["observed"]]
    evidence = []
    for old in item["evidence"]:
        current = world.execute("SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?",
                                (old["uid"], scope.group_scope_id)).fetchone()
        if current is None or task_workbench._digest(dict(current)) != old["digest"]:
            evidence.append({"uid": old["uid"], "stale": True, "text": "原话已变化，需重新核对。"})
        else:
            text = message_view(current["content"]).text
            evidence.append({"uid": old["uid"], "sender": activity.safe_text(current["sender_name"] or "群成员"),
                "text": activity.safe_text(text[:manifest.BATCH_CHARS]), "ts": current["ts_ms"],
                "truncated": len(text) > manifest.BATCH_CHARS, "total_chars": len(text)})
    result["evidence"] = evidence
    receipt = _work_receipt(world, scope, item, index_path=index_path)
    if receipt:
        result["receipt"] = receipt
        result["status"] = (receipt.get("status") if item["kind"] == "reorganization" else receipt.get("review_status")) or "submitted"
    return activity.public(result)


def _preview(spec, batches, signed):
    warnings = []
    focused = bool(spec.get("source_refs") or spec.get("compare_ids"))
    if spec["mode"] == "catalog" and not focused:
        warnings.append("按需查阅本次固定范围的关联原话，可在同范围内继续翻页；下方仅为首批预览，未读完不能作为完整依据，不推进群聊增量。"
                        if spec.get("catalog_source_grant") else
                        "查阅现有知识及下方逐条列出的已关联原话，仅这些原话可作为新工作稿依据，不推进增量。"
                        if spec.get("catalog_sources") else "仅使用现有知识，不取群聊原文，不推进增量。")
    if spec.get("workbench_version") and spec["model"] != "local" and not any(spec.get(key) for key in (
        "source_refs", "compare_ids", "day_review", "archive_ids", "sequence", "probe_topics", "discover", "audit_view",
        "view_checks", "test_target", "screen")):
        warnings.append("可按需查阅本群正式分类、字段模板和结构化记录的准确版本；形成的工作稿仍需你逐项核对送审，批准后才生效。")
        if spec.get("semantic_version") and spec["mode"] == "catalog" and not spec.get("catalog_sources"):
            warnings[-1] = "可按需阅读本群知识，逐条建议归类或建立联系。工作稿需手动送审，批准后才生效。"
    if spec.get("source_refs"):
        warnings.append(
            "仅核对勾选的消息片段和目标知识，不记入增量或按日进度。"
            "只有标记为拟补来源的一项能成为草案依据。独立检查每次增加一次模型调用，最多两次，均计入预算。"
        )
    if spec.get("recover"):
        warnings.append(
            "断点只恢复未完成的本批调查，重新验证后继续。已完成的步骤不会重复请求模型。"
        )
    if spec["mode"] == "incremental" and spec["model"] != "local":
        warnings.append(
            f"增量从 {spec['from_date']} 起算。首次完成一批就锁定起点，更早的记录仍可按日期单独查。"
        )
    if spec["series"]:
        warnings.append("只补查本次日期任务中未完整处理的消息，不影响整群增量。")
    if spec["remaining"]:
        warnings.append(f"预计仍有 {spec['remaining']} 条未完整处理，可分批继续。")
    if spec["model"] == "local":
        warnings.append("仅核对统计和来源线索，不做语义判断，不推进增量进度。")
    elif focused:
        warnings.append("本机私有工作记录会保存工具参数和核对结果。")
    elif spec["mode"] == "catalog":
        warnings.append("视图仅供预览，保存后可用于浏览和试查。")
    elif spec["mode"] == "range":
        warnings.append("指定日期仅作专项复查，不推进整群增量进度。")
    else:
        warnings.append("按完整批次记录已检查的消息，包括没有提出改动的消息。")
    if spec["model"] != "local" and not focused:
        warnings.append("工具参数与结果会保存在本机工作记录中。")
    if spec.get("day_review"):
        warnings.append(
            "本次核对会读取这份工作稿和选定日期的群聊原文（含其他发言人）。工作稿不是独立证据，不更新成员画像。"
        )
    if spec.get("compare_ids"):
        warnings.append(
            "逐项核对已选知识和关联消息去重后的数量，按需查阅本群可见的其他知识。仅记录比对意见，不会合并、归档条目或创建视图。"
        )
    if spec.get("operator_samples"):
        warnings.append("每份分类草案都须用自动条件通过全部指定样本，手选例外不计分。")
    if spec["semantic"]:
        warnings.append(
            "另做语义选材对照。首组两正一反逐题发送问题、可见静态知识候选片段和已启用的分类线索。最多增加 6 次模型请求，全部计入预算。"
        )
    if spec.get("contrast"):
        warnings.append(
            "同一句短问配两段不同的测试上文。独立选材只接收本题上文、追问、候选和视图线索。程序不自动读取群聊。"
        )
    if spec["test_target"]:
        warnings.append(
            "须对引用知识实际试查至少两个正例和一个反例，按题显示选材。仅做目录检索，不调用群聊主回复。"
        )
    if spec.get("screen"):
        warnings.append(
            "每批先由模型按发言顺序判断长期价值，只有候选进入下一步查重和原话核对。"
            "判断不明的内容只留核对提示，完成的批次仍计入进度。可另按日期复查。"
        )
    if spec["verify_drafts"]:
        warnings.append(
            "每份有入选材料的知识草案自动追加 1 次独立模型核验，计入本次预算。未通过时保留问题，仍须人工处理。"
        )
    if not spec.get("source_refs") and any(p.parts > 1 for b in batches for p in b):
        warnings.append("含分段长文，只有最后一段也检查完才计为整条完成。")
    if not batches and spec["mode"] != "catalog":
        warnings.append("这段时间没有待检查的消息。")
    return dict(
        token=signed,
        budget=spec["budget"],
        depth=spec["depth"],
        verify_drafts=spec["verify_drafts"],
        screen=spec.get("screen",False),
        test_target=spec["test_target"],
        semantic=spec["semantic"],
        contrast=spec.get("contrast", False),
        contrast_question=spec.get("contrast_question", ""),
        contrast_contexts=spec.get("contrast_contexts", []),
        knowledge=spec.get("knowledge"),
        comparison=spec.get("comparison"),
        operator_samples=spec.get("operator_samples", []),
        warnings=warnings,
        batches=len(batches),
        batch_plan=spec["batch_plan"],
        selected_parts=spec["selected_parts"],
        eligible_parts=spec.get("eligible_parts", 0),
        **{
            k: spec[k]
            for k in (
                "total",
                "eligible",
                "selected",
                "remaining",
                "from_date",
                "to_date",
                "object_title",
                "model_label",
            )
        },
    )


class Manual:
    def __init__(self, cfg, *, llm=None, spawn=_spawn):
        self.cfg = cfg
        self.world_path = cfg.path("paths.world_db")
        self.index_path = cfg.path("paths.index_db")
        self.tz = ZoneInfo(cfg.get("app.timezone", "Asia/Shanghai") or "Asia/Shanghai")
        self.log = Journal(self.world_path)
        self.spawn = spawn
        self.llm = llm

    def options(self, world, models):
        groups = []
        catalogues = {}
        for row in world.execute(
            """
          SELECT a.scope_id account,g.scope_id room,a.display_name owner,g.name,
             (SELECT max(ts_ms) FROM messages m WHERE m.group_scope_id=g.scope_id AND m.ts_ms<?) last
          FROM account_groups ag JOIN groups g ON g.scope_id=ag.group_scope_id
          JOIN accounts a ON a.scope_id=ag.account_scope_id
          WHERE ag.state='active' AND g.enabled=1 AND a.enabled=1 ORDER BY account,room""",
            (int(time.time() * 1000),),
        ):
            group = dict(row)
            last = group.pop("last")
            group["last_day"] = (
                datetime.fromtimestamp(last / 1000, self.tz).date().isoformat()
                if last
                else ""
            )
            scope = authorize(world, group["account"], group["room"])
            group["since"] = self.log.since(binding(world, scope))
            stages=model_routes.available(self,world,scope)
            if group["account"] not in catalogues:
                catalogues[group["account"]] = model_routes.choices(self, world, scope)
            if catalogues[group["account"]]:
                group["model_choices"] = catalogues[group["account"]]
            if stages:
                group["model_stages"]=stages
                group["account_model"]=dict(id=manifest.ACCOUNT,label=LABELS[manifest.ACCOUNT])
            groups.append(group)
        return dict(
            groups=groups,
            models=[dict(id=m, label=LABELS[m], **(
                gateway_capabilities.cached(self.cfg) if m == MODEL else {}
            )) for m in models],
            today=datetime.now(self.tz).date().isoformat(),
            timezone=str(self.tz),
            max_batches=manifest.MAX_BATCHES,
            depth_calls={name: item["calls"] for name, item in manifest.BUDGETS.items()},
            operator_samples=True,
            audit_view=True,
            discovery=True,
            screening=True,
            archive_review=True,
            acceptance_types=acceptance.LABELS,
        )

    def request(self, action, payload):
        models = (
            ("local", MODEL)
            if self.llm or os.environ.get("STUDIO_EVAL_KEY")
            else ("local",)
        )
        with closing(db.connect(self.world_path, readonly=True)) as world:
            if action == "options":
                if "prepare_comparison" in payload:
                    if set(payload) != {"account", "room", "prepare_comparison"}:
                        raise Problem("请重新选择比对名单。")
                    scope = authorize(world, payload["account"], payload["room"])
                    result, _ = comparison.select(Inventory(world, scope), payload["prepare_comparison"])
                    return {"comparison": result}
                if "refresh_gateway" in payload:
                    if (set(payload) != {"account", "room", "refresh_gateway"}
                            or payload["refresh_gateway"] is not True or MODEL not in models):
                        raise Problem("请选择已配置的固定通道。")
                    scope = authorize(world, payload["account"], payload["room"])
                    before = binding(world, scope)
                    result = gateway_capabilities.snapshot(self.cfg, simulated=bool(self.llm))
                    if binding(world, authorize(world, payload["account"], payload["room"])) != before:
                        raise Problem("账号与群身份已变化。", 403)
                    return dict(id=MODEL, **result)
                return self.options(world, models)
            if action in ("archive_targets", "archive_history"):
                world.execute("BEGIN")
            scope = authorize(world, payload.get("account"), payload.get("room"))
            bucket = binding(world, scope)
            if action in ("preview","start","member_day") and (
                model_routes.available(self,world,scope) or (action!="member_day" and "target_id" in payload)
            ):
                models=(*models,manifest.ACCOUNT)
            job = payload.get("id")
            goals = {}
            selection = None
            if action in ("preview", "start") and "exploration" in payload:
                payload = dict(payload)
                selection = payload.pop("exploration")
                if payload.get("mode") != "catalog" or not isinstance(selection, dict):
                    raise Problem("请从本群知识库重新选择整理起点。")
            if action in ("preview", "start") and "acceptance" in payload:
                payload = dict(payload)
                goals["acceptance"] = payload.pop("acceptance")
                if payload.get("mode") == summary.MODE and goals["acceptance"] != {}:
                    raise Problem("成员近况任务不能指定分类或重组验收目标。")
            token_limit = None
            if action in ("preview", "start") and "token_limit" in payload:
                payload = dict(payload)
                token_limit = payload.pop("token_limit")
                if (type(token_limit) is not int or not 1 <= token_limit <= 2_147_483_647
                        or payload.get("model") == "local" or payload.get("mode") == "member_day"):
                    raise Problem("任务用量上限需为正整数，不设上限请留空。")
            if action == "member_day":
                return summary.overview(
                    self, world, scope, bucket, payload.get("day"), models
                )
            sequence=None
            if action == "archive_history":
                return archive_review.history(world, scope, payload)
            if action == "archive_targets":
                return archive_review.targets(Inventory(world, scope), payload)
            if action in ("preview","start") and "archive_ids" in payload:
                payload=archive_review.parameters(payload)
            elif action in ("preview","start") and "probe_topics" in payload:
                payload=topic_probe.parameters(payload)
            elif action in ("preview","start") and "resume_trial" in payload:
                payload=discovery.continuation(self.log,bucket,payload)
            elif action in ("preview", "start") and "sequence" in payload:
                payload,sequence_batches,sequence=sequence_review.prepare(Inventory(world,scope),payload,self.tz)
            elif action in ("preview", "start") and "discover" in payload:
                payload = discovery.parameters(payload)
            elif action in ("preview", "start") and "audit_view" in payload:
                payload = view_audit.parameters(payload)
                current = view_audit.current_view(
                    self.log, bucket, payload["audit_view"], world, scope
                )
                payload["task"] = "抽查分类 · " + activity.safe_text(
                    current["definition"]["name"]
                )
            if action in ("preview", "start") and payload.get("mode") == summary.MODE:
                return summary.submit(
                    self, world, scope, bucket, payload, action, models, _sign, _confirm
                )
            if action == "sources":
                world.execute("BEGIN")
                current = authorize(world, scope.account_scope_id, scope.group_scope_id)
                if binding(world, current) != bucket:
                    raise Problem("群与账号的授权发生变化。", 403)
                args = {
                    k: v for k, v in payload.items() if k not in ("account", "room")
                }
                return source_review.lookup(
                    Inventory(world, current), self.tz, args, self.index_path
                )
            if action == "overlaps":
                args = {
                    k: v for k, v in payload.items() if k not in ("account", "room")
                }
                return catalog_tools.call(Inventory(world, scope), "overlaps", args)
            if action == "coverage":
                return coverage_report.report(
                    world, scope, self.log, bucket, self.tz, now=int(time.time() * 1000)
                )
            if action == "catalog_coverage":
                world.execute("BEGIN")
                return discovery.coverage(Inventory(world, scope), self.log, bucket)
            if action == "history":
                return self.log.history_page(
                    bucket,
                    query=payload.get("query", ""),
                    filter_by=payload.get("filter", "all"),
                    before=payload.get("before", ""),
                    limit=payload.get("limit", 50),
                )
            if action == "cancel":
                self.log.cancel(bucket, job)
                return {"ok": True}
            if action in ("event", "material"):
                record = self.log.get(bucket, job)
                if record["mode"] == summary.MODE:
                    summary.daily_result(
                        self, world, bucket, scope, record, strict=True
                    )
                result = self.log.event(bucket, job, payload.get("seq"))
                references = result.pop("_refs", {})
                if action == "event":
                    if payload.get("show_thought") is True and record.get("model") in (MODEL, manifest.ACCOUNT):
                        if binding(world, authorize(world, scope.account_scope_id, scope.group_scope_id)) != bucket:
                            raise Problem("账号与群身份已变化。", 403)
                        result["event"], = live_notes.Window(self, bucket, job).include([result["event"]])
                    return result
                ref = payload.get("ref")
                if not isinstance(ref, str) or ref not in references:
                    raise Problem("只能查阅这一步实际使用的材料。", 404)
                uid, stamp, part = references[ref]
                world.execute("BEGIN")
                if (
                    binding(
                        world,
                        authorize(world, scope.account_scope_id, scope.group_scope_id),
                    )
                    != bucket
                ):
                    raise Problem("账号与群授权已变化。", 403)
                row = source(world, scope.group_scope_id, uid)
                if not row or manifest.source_stamp(row) != stamp:
                    raise Problem("原消息或说话人已变化，无法按当时版本回读。", 409)
                start = part * manifest.BATCH_CHARS
                text = message_view(row["content"]).text[start : start + manifest.BATCH_CHARS]
                safe = activity.safe_text(text)
                return dict(ref=ref, text=safe, redacted=safe != text, part=part + 1)
            if action == "detail":
                row = self.log.get(bucket, job)
                if row.get("discover") and row["status"] in ("failed","cancelled"):
                    row["continued_by"]=discovery.successor(self.log,bucket,row["id"])
                if row["mode"] == summary.MODE:
                    row["daily"] = summary.daily_result(self, world, bucket, scope, row)
                detail = _public(world, scope, row, self.tz, index_path=self.index_path)
                try:
                    detail["program_receipts"] = program_view.program_receipts(
                        self.world_path, bucket, row["id"],
                        limit=payload.get("program_limit"),
                        before=payload.get("program_before"),
                    )
                except Exception:
                    detail["program_receipts"] = {
                        "available": False, "error": "receipt_store_unreadable",
                        "items": [], "limit": program_view._normalize_limit(payload.get("program_limit")),
                        "total": 0, "truncated": False, "next_before": None,
                        "skipped": 0, "partial": True,
                    }
                authorize(world, scope.account_scope_id, scope.group_scope_id)
                if binding(world, scope) != bucket:
                    raise Problem("账号与群身份已变化。", 403)
                if payload.get("show_thought") is True and detail.get("model") in (MODEL, manifest.ACCOUNT):
                    detail["events"] = live_notes.Window(self, bucket, job).include(detail["events"])
                return detail
            if action == "submit":
                return self.submit(bucket, scope, job, payload.get("index"))
            if action == "work_preview":
                return self.work_preview(world, bucket, scope, job, payload.get("item_id"))
            if action == "work_submit":
                return self.work_submit(bucket, scope, job, payload)
            if action not in ("preview", "start"):
                raise Problem("未知管家操作", 404)
            spec = manifest.parameters(payload, self.tz, self.log.since(bucket), models)
            target = payload.get("target_id")
            effort = payload.get("effort", "default")
            if not isinstance(effort, str) or not 1 <= len(effort) <= 32:
                raise Problem("请选择已登记的思考档位。")
            if "target_id" in payload:
                if spec["model"] != manifest.ACCOUNT or not isinstance(target, str) or len(target) != 64:
                    raise Problem("请选择当前账号的已启用模型。")
                spec.update(target_id=target, effort=effort)
            elif spec["model"] == MODEL:
                if effort not in ("default", "off", *native_tools.EFFORTS):
                    raise Problem("固定通道不支持此思考档位。")
                thinking = self.cfg.get("curator.gateway_thinking", "default")
                if thinking not in ("default", "disabled"):
                    raise Problem("请检查固定通道的思考配置。")
                spec.update(effort=effort, gateway_thinking=thinking)
            elif effort != "default":
                raise Problem("本机体检和账号分阶段链不支持统一调整思考档位。")
            spec["budget"]["total_tokens"] = token_limit
            spec["reading_version"] = 1
            spec["semantic_version"] = 1
            use_catalog_sources = payload.get("catalog_sources", False)
            if type(use_catalog_sources) is not bool or use_catalog_sources and (
                spec["mode"] != "catalog" or spec["model"] == "local" or any(payload.get(key) for key in (
                    "compare_ids", "test_target", "view_checks", "archive_ids", "probe_topics", "discover", "audit_view", "resume_trial"))):
                raise Problem("关联原话授权仅适用于普通的 AI 现有知识整理。")
            spec["catalog_sources"] = use_catalog_sources
            use_source_paging = payload.get("catalog_source_paging", False)
            if type(use_source_paging) is not bool or use_source_paging and not use_catalog_sources:
                raise Problem("来源分页需要先选择关联原话的整理范围。")
            spec["catalog_source_paging"] = use_source_paging
            audit = trial = probe = archive_list = None
            if payload.get("archive_ids"):
                spec["archive_ids"]=payload["archive_ids"]
                spec["model_label"]="人工指定 · 本机" if spec["model"]=="local" else spec["model_label"]
                spec["budget"]["calls"]=int(spec["model"]!="local")
            if "probe_topics" in payload:
                spec["probe_topics"]=payload["probe_topics"]
                spec["budget"]["calls"]=2
            if sequence:
                spec["sequence"] = payload["sequence"]
                spec["sequence_digest"] = draft_policy.digest(sequence)
                spec["budget"]["calls"] = 4
            if "discover" in payload:
                spec["discover"] = payload["discover"]
                if "resume_trial" in payload:
                    spec["resume_trial"]=payload["resume_trial"]
            if "audit_view" in payload:
                spec["audit_view"] = payload["audit_view"]
                spec["budget"]["calls"] = 1
            source_refs = payload.get("source_refs", [])
            if not isinstance(source_refs, list) or (
                source_refs
                and (
                    spec["mode"] != "range"
                    or spec["model"] == "local"
                    or not spec["object"]
                    or spec["batches"] != 1
                    or payload.get("resume")
                    or (spec["parent"] and not payload.get("recover"))
                )
            ):
                raise Problem(
                    "核对原话需选择本群知识和明确的消息，用 AI 单批核对，不允许混入其他任务。"
                )
            spec["source_refs"] = source_refs
            if activity.safe_text(spec["task"]) != spec["task"]:
                raise Problem("任务内容疑似包含凭证或私密标记，请移除后重新预览。")
            spec["series"] = ""
            spec["recover"] = payload.get("recover", False)
            verify = payload.get("verify_drafts", False)
            if (
                type(verify) is not bool
                or verify
                and (spec["mode"] == "catalog" or spec["model"] == "local")
            ):
                raise Problem("独立证据核验仅适用于有群消息的 AI 整理。")
            spec["verify_drafts"] = verify
            screen = payload.get("screen", False)
            if (
                type(screen) is not bool
                or screen
                and (
                    spec["mode"] == "catalog"
                    or spec["model"] == "local"
                    or spec["object"]
                    or source_refs
                )
            ):
                raise Problem("新增知识筛查只支持不指定条目的群消息整理。")
            if screen:
                spec["screen"] = True
            test = payload.get("test_target", False)
            if (
                type(test) is not bool
                or test
                and (
                    spec["mode"] != "catalog"
                    or spec["model"] == "local"
                    or not spec["object"]
                )
            ):
                raise Problem("请在仅现有知识模式下选择模型并引用要试查的知识。")
            spec["test_target"] = test
            semantic = payload.get("semantic", False)
            if type(semantic) is not bool or (semantic and not test):
                raise Problem("语义选材对照需要勾选试查引用知识。")
            spec["semantic"] = semantic
            contrast = payload.get("contrast", False)
            if type(contrast) is not bool or (contrast and not semantic):
                raise Problem("同句换语境需要同时选择语义选材对照。")
            spec["contrast"] = contrast
            fixed = payload.get("contrast_question", "")
            if (
                not isinstance(fixed, str)
                or len(fixed) > 150
                or fixed
                and (
                    not fixed.isprintable()
                    or not fixed.strip()
                    or not contrast
                    or activity.safe_text(fixed) != fixed
                    or not any(c.isalnum() for c in fixed)
                )
            ):
                raise Problem(
                    "请在同句换语境下填写 1 到 150 字的追问，或留空让管家拟写。"
                )
            spec["contrast_question"] = fixed.strip()
            contexts = payload.get("contrast_contexts", [])
            if not isinstance(contexts, list) or (
                contexts
                and (
                    len(contexts) != 2
                    or not spec["contrast_question"]
                    or any(
                        not isinstance(v, str)
                        or not v.isprintable()
                        or not 1 <= len(v.strip()) <= 240
                        or len(v) > 240
                        or activity.safe_text(v) != v
                        or not any(c.isalnum() for c in v)
                        or spec["contrast_question"] in v
                        for v in contexts
                    )
                    or draft_policy.normalize(contexts[0]).strip("？?。")
                    == draft_policy.normalize(contexts[1]).strip("？?。")
                )
            ):
                raise Problem(
                    "手动测试需填指定追问和两段不同的上文。每段 1 至 240 字，只写发问前的对话。"
                )
            spec["contrast_contexts"] = [v.strip() for v in contexts]
            compare_ids = payload.get("compare_ids", [])
            if not isinstance(compare_ids, list) or (
                compare_ids
                and (
                    spec["mode"] != "catalog"
                    or spec["model"] == "local"
                    or spec["object"]
                )
            ):
                raise Problem("多条比对仅支持 AI 查阅现有知识，不可同时引用单条。")
            spec["compare_ids"] = compare_ids
            samples = payload.get("view_checks", {})
            if view_checks.cases(samples):
                if (
                    spec["mode"] != "catalog"
                    or spec["model"] == "local"
                    or test
                    or compare_ids
                ):
                    raise Problem(
                        "指定分类样本仅用于 AI 组织现有知识，请先退出试查或比对。"
                    )
                spec["view_checks"] = {
                    side: samples.get(side, []) for side in ("positive", "negative")
                }
            point = original = prev = None
            if spec["recover"]:
                if not spec["parent"] or payload.get("resume"):
                    raise Problem("恢复须指定一项中断任务，不可同时补跑。")
                original = recovery.parent_spec(self.log, bucket, spec)
                # An older task keeps its original observation and source boundaries.
                spec["reading_version"] = original.get("reading_version", 0)
                spec["semantic_version"] = original.get("semantic_version", 0)
            if payload.get("resume") is True and spec["mode"] == "range":
                prev = self.log.get(bucket, spec["parent"])
                if (
                    bool(prev.get("screen"))!=screen
                    or not prev["remaining"]
                    or spec["model"] == "local"
                    or any(
                        prev[k] != spec[k]
                        for k in (
                            "from_date",
                            "to_date",
                            "mode",
                            "task",
                            "object",
                            "model",
                        )
                    )
                ):
                    raise Problem(
                        "补跑必须沿用上次的日期、任务、引用和模型。更换条件请用补充指令。"
                    )
                spec["series"] = prev["series"] or prev["id"]
            locked = original or prev
            acceptance.bind(spec, goals, locked)
            selected_info = semantic_targets.bind(world, scope, spec, selection, locked)
            if action == "preview":
                cutoff = int(time.time() * 1000)
                prefix = str(cutoff) + "." + secrets.token_hex(12)
            else:
                token = payload.get("token")
                prefix, cutoff = _confirm(token)
                if spec["model"] != "local" and payload.get("consent") is not True:
                    raise Problem("需要确认本次模型使用的数据范围。", 403)
                job = "gov_" + draft_policy.digest([bucket, token])[:32]
                # The same confirmation cannot schedule two workers even after coverage advances.
                try:
                    existing = self.log.get(bucket, job)
                except Problem as exc:
                    if exc.status != 404:
                        raise
                else:
                    if any(existing.get(k, default) != spec.get(k, default) for k, default in
                           (("target_id", None), ("effort", "default"), ("gateway_thinking", "default"))):
                        raise Problem("模型或思考档位与已确认的任务不符。", 409)
                    if existing.get("acceptance") != spec.get("acceptance"):
                        raise Problem("验收目标与原任务不符，请重新预览。", 409)
                    if existing.get("exploration") != spec.get("exploration"):
                        raise Problem("所选知识与原任务不符，请重新预览。", 409)
                    if bool(existing.get("screen"))!=screen:
                        raise Problem("筛查方式与原任务不符，请重新预览。",409)
                    if spec.get("archive_ids")!=existing.get("archive_ids"):
                        raise Problem("归档名单与原任务不符，请重新预览。",409)
                    if spec.get("sequence") != existing.get("sequence"):
                        raise Problem("缺项与原任务不符，请重新预览。",409)
                    if spec.get("probe_topics")!=existing.get("probe_topics"):
                        raise Problem("试问的内容与原任务不符，请重新预览。",409)
                    if spec.get("resume_trial")!=existing.get("resume_trial"):
                        raise Problem("继续位置已更换，请重新预览。",409)
                    if spec.get("discover") != existing.get("discover"):
                        raise Problem("试分范围或建议与原任务不符，请重新预览。", 409)
                    if spec.get("audit_view") != existing.get("audit_view"):
                        raise Problem("抽查视图与原任务不符，请重新预览。", 409)
                    if spec.get("view_checks") == existing.get("view_checks") and all(
                        spec[k] == existing.get(k)
                        for k in (
                            "model",
                            "depth",
                            "recover",
                            "verify_drafts",
                            "test_target",
                            "semantic",
                            "contrast",
                            "contrast_question",
                            "contrast_contexts",
                            "compare_ids",
                            "source_refs",
                            "task",
                            "mode",
                            "object",
                            "parent",
                            "batches",
                            "from_date",
                            "to_date",
                            "series",
                            "catalog_sources",
                            "catalog_source_paging",
                        )
                    ):
                        return {"id": job}
                    raise Problem("任务内容已变更，请重新预览。", 409)
            spec["end"] = min(cutoff, spec["end"])
            previous = _followup(self.log, bucket, spec["parent"])
            if previous:
                parent = self.log.get(bucket, spec["parent"])
                if parent["mode"] == summary.MODE:
                    if (
                        parent["status"] != "completed"
                        or spec["object"] != parent["object"]
                        or spec["mode"] != "range"
                        or spec["from_date"] != parent["from_date"]
                        or spec["to_date"] != parent["to_date"]
                    ):
                        raise Problem(
                            "交给管家核对时需保留已完成工作稿的成员与单日范围。"
                        )
                    day = summary.daily_result(
                        self, world, bucket, scope, parent, strict=True
                    )
                    previous["daily_review"] = dict(
                        status="工作稿仅作核对线索，不算新证据，原话引用需与本次材料重新比对。",
                        items=[
                            dict(summary=it["summary"], time=it["ts"])
                            for it in day["items"]
                        ],
                    )
                    spec["day_review"] = True
                    spec["roster_digest"] = draft_policy.digest(
                        list(manifest.member_actors(world, scope).values())
                    )
            spec["parent_digest"] = draft_policy.digest(previous)
            spec["object_title"] = ""
            if spec["object"]:
                obj = Inventory(world, scope).inspect(spec["object"])
                if test and obj["kind"] not in evidence_tools.SEARCHABLE:
                    raise Problem(
                        "目前仅可试查词条、群梗、作品和章节。成员动态和情景请另行核对。"
                    )
                spec.update(
                    object_title=obj["name"], object_digest=draft_policy.digest(obj)
                )
            covered = (
                self.log.receipts(bucket) if spec["mode"] == "incremental" else set()
            )
            if spec["series"]:
                covered = self.log.receipts(bucket + "/" + spec["series"])
            model_routes.bind(self, world, scope, spec)
            if spec.get("effort", "default") != "default":
                spec["model_label"] += " · 思考 " + ("关闭" if effort == "off" else effort)
            if spec["model"] == MODEL:
                observed = gateway_capabilities.snapshot(self.cfg, simulated=bool(self.llm))
                gateway_capabilities.validate(observed, effort, thinking)
                # Only stable, sanitized declarations participate in the signed preview.
                spec["gateway_capabilities"] = observed
                if "window" in observed and "output" in observed:
                    spec["budget"].update(window=observed["window"], output=observed["output"])
            elif not self.llm and any(
                row.get("trial") for rows in spec.get("model_routes", {}).values() for row in rows
            ):
                spec["budget"].update(native_tools.limits(self.cfg))
            rule = prompt_rules.attach(self, world, scope, spec)
            if original:
                model_routes.same(original,spec)
                prompt_rules.assert_same(original, spec)
            if payload.get("resume") is True and spec["mode"] == "range":
                model_routes.same(prev,spec)
                prompt_rules.assert_same(prev,spec)
            selected_messages = []
            if sequence:
                batches = sequence_batches
                if any(p.ts >= spec["end"] for p in batches[0]):
                    raise Problem("原帖超出本次可见时刻。", 409)
                stats = dict(
                    total=3,
                    eligible=3,
                    eligible_parts=3,
                    selected=3,
                    remaining=0,
                    signature=draft_policy.digest([p.reference() for p in batches[0]]),
                )
            elif source_refs:
                batches, stats, selected_messages = source_review.selection(
                    Inventory(world, scope), spec, self.tz
                )
            elif spec["mode"] == "catalog":
                inv = Inventory(world, scope)
                spec["knowledge"] = len(inv.rows)
                if spec.get("archive_ids"):
                    archive_list,items=archive_review.preview(self.log,bucket,inv,spec["archive_ids"])
                    spec["archive_digest"]=draft_policy.digest([archive_list,items])
                    spec["archive_stamps"]={str(it["target"]):it["archive_stamp"] for it in items}
                if spec.get("probe_topics"):
                    probe,domain=topic_probe.preview(self.log,bucket,inv,spec["probe_topics"])
                    spec["probe_digest"]=draft_policy.digest(domain)
                if spec.get("discover"):
                    trial = discovery.preview(inv, prompt_rules.options(prompt_rules.runtime(spec,rule)), spec["budget"],self.log,bucket)
                    if action=="start" and not trial["calls"] and trial.get("basis"):
                        raise Problem("当前范围没有新增的静态资料，未启动任务。",409)
                    spec["discovery_materials"]=draft_policy.digest(trial["rows"])
                    spec["discovery_digest"] = draft_policy.digest(trial)
                    if spec.get("resume_trial"):
                        saved=discovery.cache(self.log,bucket,spec)
                        spec["resume_digest"]=draft_policy.digest(saved)
                        trial["rechecked"]=len(saved)
                        trial["calls"]=max(0,trial["calls"]-len(saved))
                        trial["limit"]=trial["calls"]+2
                    if trial.get("sections"):
                        spec["trial_limit"] = trial["limit"]
                    spec["budget"]["calls"] = min(spec["budget"]["calls"], trial["limit"])
                if spec.get("audit_view"):
                    audit = view_audit.preview(
                        self.log, bucket, inv, spec["audit_view"]
                    )
                    spec["audit_digest"] = draft_policy.digest(audit)
                if spec.get("view_checks"):
                    spec["operator_samples"], spec["view_checks_digest"] = (
                        view_checks.task_samples(inv, spec["view_checks"])
                    )
                if compare_ids:
                    spec["comparison"], spec["comparison_digest"] = comparison.select(
                        inv, compare_ids
                    )
                batches, stats = (
                    [[]],
                    dict(
                        total=0,
                        eligible=0,
                        selected=0,
                        remaining=0,
                        signature=inv.signature(),
                    ),
                )
                if spec["catalog_sources"]:
                    if spec["catalog_source_paging"]:
                        grant = source_paging.prepare(world, scope, spec)
                        spec["catalog_source_grant"] = grant
                        page = source_paging.SourceReader(world, scope, grant).read({"limit": 3, "chars": 1600})
                        selected_messages = page["messages"]
                        source_stats = dict(grant, paging=True, selected=len(selected_messages),
                                            scanned=grant["total"], more=page["more"])
                        batches = [[]]  # A preview is not an observation delivered to the model.
                    else:
                        selected, source_stats = manifest.catalog_sources(world, scope, spec)
                        if any(activity.safe_text(p.text) != p.text for p in selected):
                            raise Problem("关联原话包含需要隐藏的私密标记，请选择其他知识范围。", 409)
                        spec["catalog_evidence"] = [p.reference() for p in selected]
                        batches = [selected]
                        selected_messages = [{"uid": p.uid, "sender": activity.safe_text(p.sender), "text": p.text,
                            "ts": p.ts, "ref": f"m{i}"} for i, p in enumerate(selected, 1)]
            else:
                batches, stats = collect(world, scope, spec, covered)
            spec.update(stats)
            if (
                spec["model"] != "local"
                and not source_refs
                and not compare_ids
                and not audit
                and not trial
                and not sequence
                and not probe
                and not archive_list
            ):
                spec["view_versions"] = {
                    row["key"]: row["version"]
                    for row in view_store.catalog(self.log, bucket)
                    if not row["archived"]
                }
            if original:
                point = recovery.check(
                    original,
                    spec,
                    batches,
                    inv if spec["mode"] == "catalog" else Inventory(world, scope),
                )
                # Restrict a recovery to the exact batch re-validated above, even when more have arrived.
                batches = batches[:1]
                if spec["mode"] != "catalog":
                    spec["selected"] = len({p.uid for p in batches[0]})
                    spec["remaining"] = spec["eligible"] - sum(
                        p.part + 1 == p.parts for p in batches[0]
                    )
            spec["batch_count"] = len(batches)
            spec["batch_plan"] = coverage_report.batches(batches)
            spec["selected_parts"] = sum(len(batch) for batch in batches)
            check = acceptance.preview(world, scope, spec, automatic=not goals and not locked) if spec.get("acceptance") else None
            if action == "start" and check and check["blocked"]:
                raise Problem(" ".join(check["blocked"]))
            signed = prefix + "." + _sign(prefix, bucket, spec)
            if action == "preview":
                preview = _preview(spec, batches, signed)
                if selected_info:
                    preview["exploration"] = selected_info
                if spec["catalog_sources"]:
                    preview["catalog_sources"] = dict(source_stats, messages=selected_messages)
                if sequence:
                    preview["sequence"] = sequence
                    preview["warnings"] = [
                        "仅向本机反代发送下列三条原帖和所属资料名称，必要时再用入选的正文片段核对问法。"
                        "只用中间原帖逐字试补，两侧仅作对照。不会替发帖人认定作者、计入群聊增量或自动送审。"
                    ]
                if archive_list:
                    preview["archive"]=archive_list
                    preview["warnings"]=[
                        "只准备所选条目的归档申请。送审和批准需要分别确认。批准后退出有效知识，保留原文、来源、别名和历史，可从原审批记录恢复。",
                        "仅在本机处理。" if spec["model"]=="local" else
                        "仅向本机反代发送你的理由、勾选条目的标题、类型、节选和关联数量。不发送原群聊或视图名称。"]
                if probe:
                    preview["probe"]=probe
                    preview["warnings"]=[
                        "仅查当前可见静态知识。向本机反代提交手填问题与上文、主题说明和候选片段。"
                        "初查最多 24 个片段，补查最多 8 个。不会自动读取群聊原话、成员近况、联网搜索或执行回复。"
                    ]
                if trial:
                    preview["discovery"] = trial
                    preview["warnings"] = [
                        "仅发送下列静态资料的标题、节选和所属作品。自主归纳时不附带旧分类或管理员建议。"
                        "有建议时另做对照，最后另开上下文逐条复查。只生成分类草稿，不会改动原有知识。"
                    ]
                    if trial.get("basis"):
                        preview["warnings"]=[
                            "仅发送原主题的定义和新增条目的标题、节选与所属作品。"
                            "保留原批、旧条目的判断与分歧，留出预期不发送。不会自动发布或创建新主题。"
                        ]
                        if trial["basis"].get("fill"):
                            preview["warnings"]=[
                                "仅发送原主题边界、此前两轮都未归入的条目节选。"
                                "管家可建议补充主题并复核这些条目。原有归属和待核对分歧不变。"
                            ]
                if audit:
                    preview["audit"] = audit
                    preview["warnings"] = [
                        "仅发送视图名称、说明和下列静态资料节选。不会发送规则、入选结果、固定样本预期或群聊原文。"
                        "一次独立模型核对，结果保存在本机。不会修改视图或知识。"
                    ]
                if source_refs:
                    preview["messages"] = selected_messages
                for name in ("target_id", "effort"):
                    if name in spec:
                        preview[name] = spec[name]
                if "gateway_capabilities" in spec:
                    preview["gateway_capabilities"] = spec["gateway_capabilities"]
                    preview["gateway_thinking"] = spec["gateway_thinking"]
                if spec.get("model_routes"):
                    preview["model_routes"]=spec["model_routes"]
                    preview["warnings"]=[t.replace("本机反代","以上所选模型") for t in preview["warnings"]]
                    preview["warnings"].append(
                        "本次只使用指定模型，覆盖本次筛查与整理。账号调用链保持原样。" if spec.get("target_id")
                        else "只按各阶段显示的顺序尝试。备用也可能收到同一份材料，每次请求都计入预算。"
                    )
                preview.update(prompt_rules.preview(spec, rule))
                if check:
                    preview.update(acceptance=spec["acceptance"], acceptance_preview=check)
                return preview
            if not secrets.compare_digest(signed, token):
                raise Problem(
                    "消息、任务、视图或知识版本已变化，请重新预览后确认。", 409
                )
            if not batches and spec["model"] != "local":
                raise Problem("所选范围没有待处理消息，未调用模型。")
            references = (piece.reference() for batch in batches for piece in batch)
            if self.log.create(bucket, job, spec, references=references):
                try:
                    identity = dict(account=scope.account_scope_id, room=scope.group_scope_id, run=job)
                    events.emit("知识管家", "开始本地盘点" if spec["model"] == "local" else "开始整理任务",
                                metrics={"批次": len(batches), "选中消息": spec["selected"]}, **identity)
                    self.spawn(events.worker(
                        lambda: runner.run(self, bucket, job, prompt_rules.runtime(spec, rule), scope, batches, previous, point),
                        **identity,
                    ))
                except Exception:
                    self.log.cancel(bucket, job)
                    raise Problem("无法启动当前任务，请重试。", 503) from None
            return {"id": job}

    def _work_item(self, bucket, job, item_id):
        row = self.log.get(bucket, job)
        if row["status"] in ("queued", "running"):
            raise Problem("请等待任务结束后核对完整工作稿。", 409)
        if not isinstance(item_id, str):
            raise Problem("请选择一份工作稿。")
        item = next((i for i in row.get("work_items", []) if i.get("id") == item_id), None)
        if item is None:
            raise Problem("工作稿不属于当前任务。", 404)
        origin = item.get("task_id")
        if origin != job:
            ancestors = program_recovery.receipt_owners(self.log, bucket, job, row)
            if origin not in ancestors:
                raise Problem("工作稿不属于当前任务及已验证恢复祖先。", 403)
        original = row if origin == job else self.log.get(bucket, origin)
        return row, original, item

    def work_preview(self, world, bucket, scope, job, item_id):
        row, _, item = self._work_item(bucket, job, item_id)
        receipt = _work_receipt(world, scope, item, index_path=self.index_path)
        if receipt:
            result = dict(item=_work_public(world, scope, item, index_path=self.index_path), receipt=receipt,
                          preview={}, review_required=False, token=None)
            authorize(world, scope.account_scope_id, scope.group_scope_id)
            if binding(world, scope) != bucket:
                raise Problem("账号与群身份已变化。", 403)
            return result
        with closing(db.connect(self.index_path, readonly=True)) as index:
            result = task_workbench.preview_item(world, index, scope, item)
        result["item"] = _work_public(world, scope, item, index_path=self.index_path)
        conflicts = _sibling_conflicts(world, scope, row["work_items"], item)
        if conflicts:
            result["sibling_conflicts"] = conflicts
        prefix = str(int(time.time() * 1000)) + "." + secrets.token_hex(12)
        signature = ["work-item-v1", job, item["task_id"], item_id, item["state_digest"], result["fingerprint"]]
        result["token"] = prefix + "." + _sign(prefix, bucket, signature)
        # Domain preview tokens are consumed only by the server-side submission adapter.
        result["preview"] = activity.public({k: v for k, v in result["preview"].items()
            if k not in ("preview_token", "token_fingerprint", "expires_at", "expires_in")})
        authorize(world, scope.account_scope_id, scope.group_scope_id)
        if binding(world, scope) != bucket:
            raise Problem("账号与群身份已变化。", 403)
        return result

    def work_submit(self, bucket, scope, job, payload):
        _, original, item = self._work_item(bucket, job, payload.get("item_id"))
        with closing(db.connect(self.world_path)) as world, repo.transaction(world), \
                closing(db.connect(self.index_path, readonly=True)) as index:
            authorize(world, scope.account_scope_id, scope.group_scope_id)
            if binding(world, scope) != bucket:
                raise Problem("任务不属于当前账号和群。", 403)
            # A committed world receipt survives a lost response or failed Journal link.
            result = task_workbench.find_submission(world, scope, item, run_id=item["task_id"])
            if result is None:
                if payload.get("confirmed") is not True:
                    raise Problem("请确认已核对这份工作稿的变化和原话。", 403)
                prefix, _ = _confirm(payload.get("token"))

                def confirm(fingerprint, review_required):
                    signature = ["work-item-v1", job, item["task_id"], item["id"], item["state_digest"], fingerprint]
                    if not secrets.compare_digest(prefix + "." + _sign(prefix, bucket, signature), payload["token"]):
                        raise Problem("工作稿或当前影响已变化，请重新预览。", 409)
                    if review_required:
                        from ..ontology.classification_registry import _review_checks
                        _review_checks(payload.get("review"), required=True)
                    _record_run(world, scope, original)

                result = task_workbench.submit_item(world, index, scope, item, run_id=item["task_id"],
                    actor_id="admin", review=payload.get("review"), confirm=confirm)
        self.log.link_work(bucket, job, item["id"], result)
        with closing(db.connect(self.world_path, readonly=True)) as world:
            authorize(world, scope.account_scope_id, scope.group_scope_id)
            if binding(world, scope) != bucket:
                raise Problem("账号与群身份已变化。", 403)
            return _work_receipt(world, scope, item, index_path=self.index_path)

    def submit(self, bucket, scope, job, number):
        row = self.log.get(bucket, job)
        if (
            row["status"] not in ("completed", "partial")
            or ((row["model"] == "local" or row["mode"] in ("catalog", summary.MODE)) and not row.get("archive_ids"))
        ):
            raise Problem("该任务没有可送审的完整草案。", 409)
        if type(number) is not int or not 0 <= number < len(row["drafts"]):
            raise Problem("请选择要送审的草案")
        draft = row["drafts"][number]
        with closing(db.connect(self.world_path)) as world, repo.transaction(world):
            authorize(world, scope.account_scope_id, scope.group_scope_id)
            if (
                binding(world, scope) != bucket
                or draft["account"] != scope.account_scope_id
                or draft["group"] != scope.group_scope_id
            ):
                raise Problem("任务不属于当前账号和群。", 403)
            # Recover a previous formal submission after a crash between the two commits.
            if row.get("archive_ids"):
                archive_review.validate_task(row,draft)
                key=archival.key(draft,job)
            else:
                key=draft_policy.key(draft_policy.guard(draft))
            found = world.execute(
                "SELECT id FROM proposals WHERE run_id=? AND idempotency_key=?",
                (job, key),
            ).fetchone()
            if found:
                pid = found[0]
            else:
                if row.get("source_refs"):
                    selected, _, _ = source_review.selection(
                        Inventory(world, scope), row, self.tz
                    )
                    focus = dict(enumerate(selected[0], 1))[
                        int(row["source_focus"][1:])
                    ]
                    if (
                        draft.get("action") != "add_source"
                        or draft.get("target") != row["object"]
                        or draft.get("evidence") != [focus.uid]
                        or draft.get("source_check", {}).get("result") != "supported"
                    ):
                        raise Problem("所选来源未通过独立核验，不可送审。", 409)
                if row.get("sequence"):
                    sequence_review.matches(Inventory(world,scope),row,draft)
                _record_run(world, scope, row)
                if row.get("archive_ids"):
                    pid=archival.submit(world,scope,draft,job)
                else:
                    pid = drafts.submit(world, scope, draft, run_id=job)
        self.log.link(bucket, job, number, pid)
        return {"proposal_id": pid}


def _record_run(world, scope, row):
    """Link a human-submitted proposal to one normal audit-visible curator run."""
    if row.get("events"):
        steps = [
            dict(
                phase="tool_call" if e["kind"] == "tool" else e["kind"],
                tool_name=e["tool"] or e["label"],
                result_summary=e["summary"],
                ok=e["status"] == "ok",
                code=e["status"],
                elapsed_ms=e["elapsed_ms"],
                tokens=(e.get("usage") or {}).get("total"),
            )
            for e in row["events"]
        ]
    else:
        steps = [
            dict(
                phase="tool_call",
                tool_name=s["label"],
                result_summary=s["detail"],
                ok=True,
            )
            for s in row["steps"]
        ]
    usage = dict(
        total_tokens=row["usage"]["tokens"],
        calls=row["usage"]["calls"],
        steps=len(steps),
    )
    world.execute(
        """INSERT INTO curator_runs
        (run_id,trigger,scope_id,time_range_json,charter_version,model_info_json,task_description,
         steps_json,usage_json,summary,status,created_at,started_at,finished_at)
        VALUES(?,'manual',?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO NOTHING""",
        (
            row["id"],
            scope.group_scope_id,
            dumps(dict(start_ts_ms=row["begin"], end_ts_ms=row["end"])),
            row["version"],
            dumps(dict(provider="studio-govern", model_id=row["model"])),
            row["task"],
            dumps(steps),
            dumps(usage),
            row["summary"],
            "completed" if row["status"] == "completed" else "cancelled",
            row["created_at"],
            row["created_at"],
            utc_now_iso(),
        ),
    )
