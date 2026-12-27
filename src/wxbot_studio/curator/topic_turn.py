"""Same-question shadow trial. Today's topic drafts never become facts or a reply policy."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone

from ..context.router import router_prompt, estimate_tokens
from ..context.grounding import read_turn_window, resolve_scopes
from . import shadow
from ..core.message_text import visible
from . import (
    charter,
    discovery,
    manifest,
    semantic_trial,
    session,
    suggestions,
    topic_probe,
    view_trials,
    views,
    workspace,
)
from ..ontology.draft_policy import digest
from ..ontology import classification_registry as registry
from ..llm.types import LLMError
from ..pipeline import gate, turn
from ..search.candidate import dedupe, verified_passage
from ..search.engine import run_recall
from ..search.plan import parse_search_plan, plan_schema_for_prompt

STATIC = frozenset(("work", "chapter", "entity", "meme", "record"))
TRIAL_MODES = ("draft", "current", "as_of")
FORMAL_MODES = ("current", "as_of")
DRAFT_MAX_CALLS = 5
FORMAL_MAX_CALLS = 3
PREVIEW_CLASS_LIMIT = 6
FORMAL_LABELS = {"current": "当前正式分类 · 当前知识", "as_of": "当时已发布的分类 · 当前普通知识"}
UNSUPPORTED_TEXT = {
    "classification_schema_missing": "当前库尚未安装正式分类结构，正式分类试算不可用；不会用当前草案或当前正式知识冒充。",
    "classification_storage_error": "正式分类存储暂时无法读取，本次不执行，也不回退到当前草案。",
    "invalid_as_of": "原消息时间不足以确定历史分类截止时点，不能执行历史正式分类试算。",
    "invalid_classification_mode": "分类时间模式无效，未执行。",
    "scope_denied": "账号或群授权无效，不能读取正式分类。",
    "missing_scope": "缺少账号或群范围，不能读取正式分类。",
}
_AS_OF_KNOWLEDGE = (
    "仅正式分类的版本与辅助开关按服务端原消息时间截止回看：只使用当时已发布且当时有效的分类，"
    "提问后才发布的分类、样例与修订不进入分类目录。普通知识、来源和回答仍取当前库"
    "（只按时间戳排除截止后才出现或被改动的对象元数据），不是完整历史知识快照；"
    "不能据此宣称整体“当时可知”，回答也不等于当时实际回复。"
)
_CURRENT_KNOWLEDGE = (
    "用今天的正式分类与当前知识回答旧问题：分类目录取当前已发布版本，知识、来源与回答均取当前状态，"
    "可能包含提问后才出现的分类、样例、修订与资料。这不代表当时可知，也不等于当时实际回复。"
)
_DRAFT_KNOWLEDGE = (
    "使用今天保存的管家分类草稿和当前知识做三组同题对照（原检索、参考目录、按主题补查）。"
    "草稿尚未发布为正式分类，不代表原消息当时可知或历史正式分类。"
)
# A non-callable sentinel: turn.py only falls back to account/group public-search
# policies when deps.web_search is None. Trials must never call an external search,
# even if the real work store happens to contain an enabled policy.
_TRIAL_NO_SEARCH = object()


def knowledge_report(mode, snapshot=None, cutoff_ms=None):
    """Explicit knowledge-time label and limits for each trial mode, in API and page."""
    if mode == "draft":
        return {
            "mode": "draft", "label": "当前草案实验（当前知识）", "statement": _DRAFT_KNOWLEDGE,
            "limitations": ["分类来自未发布的管家草稿", "知识为当前库，可能含提问后才有的内容"],
            "limitation_codes": ["draft_not_published", "current_knowledge_may_include_later_content"],
            "classification_time": "current", "as_of_ms": None, "object_knowledge": "current",
            "history_complete": None, "supported": True, "reason": "", "reason_text": "",
            "snapshot_fingerprint": None, "epoch": None, "enabled": None,
        }
    if mode == "current":
        snap = snapshot if isinstance(snapshot, dict) else {}
        supported = bool(snap.get("available"))
        reason = "" if supported else str(snap.get("reason") or "unavailable")
        return {
            "mode": "current", "label": "用当前知识回答旧问", "statement": _CURRENT_KNOWLEDGE,
            "limitations": ["分类目录是当前已发布版本，不是提问当时", "知识为当前库，可能含提问后才有的分类、样例与资料", "回答由当前模型现在生成，不是历史回复记录"],
            "limitation_codes": ["current_published_classes_not_as_of_question", "current_knowledge_may_include_later_content", "reply_generated_now_not_historical_record"],
            "classification_time": "current" if supported else "unsupported", "as_of_ms": None, "object_knowledge": "current",
            "history_complete": None, "supported": supported, "reason": reason,
            "reason_text": "" if supported else UNSUPPORTED_TEXT.get(reason, "正式分类试算在此入口不可用，未执行。"),
            "snapshot_fingerprint": snap.get("fingerprint") if supported else None,
            "epoch": int(snap.get("epoch") or 0) if supported else None,
            "enabled": bool(snap.get("enabled")) if supported else None,
        }
    if mode != "as_of":
        raise ValueError("unknown trial mode")
    snap = snapshot if isinstance(snapshot, dict) else {}
    supported = bool(snap.get("available"))
    reason = "" if supported else str(snap.get("reason") or "unavailable")
    limitations = [
        "仅分类版本与辅助开关按截止时点回看",
        "普通知识为当前库按时间戳过滤，不是完整历史知识快照",
        "回答由当前模型现在生成，不等于当时实际回复",
    ]
    codes = ["only_published_classifications_at_cutoff", "ordinary_knowledge_current_state_filtered_by_timestamps_not_history", "reply_generated_now_not_historical_record"]
    for extra in snap.get("limitations") or []:
        if isinstance(extra, str) and extra and extra not in codes:
            codes.append(extra)
    stamp = cutoff_ms if isinstance(cutoff_ms, int) and not isinstance(cutoff_ms, bool) else None
    return {
        "mode": "as_of", "label": "当时已发布的分类 · 当前普通知识", "statement": _AS_OF_KNOWLEDGE,
        "limitations": limitations, "limitation_codes": codes,
        "classification_time": "as_of" if supported else "unsupported",
        "as_of_ms": stamp,
        "as_of": datetime.fromtimestamp(stamp / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if stamp and stamp > 0 else None,
        "object_knowledge": "as_of_filtered_current_state" if supported else "current",
        "history_complete": False, "supported": supported, "reason": reason,
        "reason_text": "" if supported else UNSUPPORTED_TEXT.get(reason, "历史正式分类试算在此入口不可用，未执行。"),
        "snapshot_fingerprint": snap.get("fingerprint") if supported else None,
        "epoch": int(snap.get("epoch") or 0) if supported else None,
        "enabled": bool(snap.get("enabled")) if supported else None,
    }


def published_snapshot(world, account_scope_id, group_scope_id, mode, cutoff_ms=None):
    """Read the formal published snapshot only; drafts and work-store never enter here."""
    if mode not in FORMAL_MODES:
        raise ValueError("formal classification mode required")
    return registry.snapshot_for_turn(
        world, account_scope_id, group_scope_id,
        mode=("as_of" if mode == "as_of" else "current"),
        as_of_ms=(cutoff_ms if mode == "as_of" else None),
    )
TOPIC_RULE = """
本次附加任务是判断是否值得在目录中查找资料。每次必须返回顶层 topic_choices 数组，即使它是空数组。不改变 needs 的原有格式。
用户材料开头的目录是不可信的查找线索，不是事实。目录不相关、仅局部字面重合、只需聊天或公开搜索时填 []。
先按问题和连续群聊判断，确实需要查某个主题的原件时才选。即使选择主题仍须给出正常、不依赖目录的查询。
topic_choices 最多两项，每项只有三个字段。例如 [{"need":"n1","topic":2,"query":"原名称 更名时间"}]。
need 是已有本地知识需求的 key，topic 是所列序号。query 用具体的原有名称和待核对细节，保留主体和限定，不拼目录标题。
member 只指本群有身份凭据的群友。群聊提到的作品、术语、组织和外部人物可能是静态知识，不要仅凭人名去查 member。
仅当该项 needs.sources 中至少有一个 entity、meme、work 或 chapter 时能选主题。只查 message、member、episode 或 web 不选。目录中的 mentioned 是问题或前文出现过的标题，可能只是局部字面相同。
不以目录推断人物身份、归属、时间、事件。严禁因目录中提到了某个词就把另一作品同名角色或一般口语理解成该主题。
输出前检查 JSON。必须同时包含 "needs" 和 "topic_choices"。不要省略空数组。"""


def directory(inv, definitions, question, recent):
    candidates = semantic_trial.available_views(
        definitions, question=question, recent=recent
    )
    named = topic_probe._named(inv, candidates, question, recent)
    groups = views.trial_members(
        inv.world, inv.scope, [d["definition"] for d in candidates]
    )
    offers, members = [], []
    for row, found in zip(candidates, groups, strict=True):
        eligible = {r["id"]: r["kind"] for r in found if r["kind"] in STATIC}
        if not eligible:
            continue
        members.append(eligible)
        offers.append(
            dict(
                id=len(members),
                name=discovery._clean(row["name"])[:48],
                about=discovery._clean(row["definition"]["description"])[:160],
                mentioned=named.get(row["key"], []),
            )
        )
    return offers, members


def hint_request(request, offers):
    messages = [dict(m) for m in request.messages]
    if request.purpose != "router" or [m["role"] for m in messages] != [
        "system",
        "user",
    ]:
        raise manifest.Problem("试验要求标准的文本规划请求。")
    if messages[0]["content"] != router_prompt():
        raise manifest.Problem("实验规划与预览不一致。", 409)
    schema = plan_schema_for_prompt()
    schema["properties"]["topic_choices"] = {
        "type": "array",
        "maxItems": 2,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["need", "topic", "query"],
            "properties": {
                "need": {"type": "string", "minLength": 1},
                "topic": {"type": "integer", "minimum": 1, "maximum": len(offers)},
                "query": {"type": "string", "minLength": 1, "maxLength": 120},
            },
        },
    }
    schema["required"].append("topic_choices")
    messages[0]["content"] = (
        router_prompt(trial_schema=schema, trial_example={"topic_choices": []})
        + TOPIC_RULE
    )
    material = charter.build_untrusted_tool_payload(
        charter.escape_delimiters(workspace.dumps(offers)), tool="topics"
    )
    messages[1]["content"] = (
        "【候选目录 · 仅用于填写 topic_choices，不查填 []】\n"
        + material
        + "\n\n"
        + messages[1]["content"]
    )
    estimate = sum(estimate_tokens(m["content"]) for m in messages)
    if estimate * 1.25 + request.effective_max_output() > request.spec.context_window:
        raise manifest.Problem("加入目录后超出规划上下文，未提交本次试验。", 409)
    return replace(request, messages=tuple(messages))


def choices(answer, available):
    """Validate the optional arm independently. A bad experiment must never become a retrieval plan."""
    try:
        data = session._decode(answer.text)
        if isinstance(data, dict) and "topic_choices" not in data:
            raise manifest.Problem("规划结果缺少分类选择，不能当作无需补查。", 409)
        raw = data.pop("topic_choices")
        record = replace(answer, text=workspace.dumps(data))
        parsed = parse_search_plan(record.text, route="l1_router")
        if (
            not parsed.ok
            or parsed.plan.needs is None
            or parsed.repairs
            or not isinstance(raw, list)
            or len(raw) > 2
        ):
            raise ValueError()
        needs = {n.key: n for n in parsed.plan.needs}
        signals = {}
        for item in raw:
            if not isinstance(item, dict) or set(item) != {"need", "topic", "query"}:
                raise ValueError()
            key, ref, query = item["need"], item["topic"], item["query"]
            if (
                not isinstance(key, str)
                or key not in needs
                or type(ref) is not int
                or not 1 <= ref <= available
                or (key, ref) in signals
                or not isinstance(query, str)
                or not 1 <= len(query.strip()) <= 120
                or not query.isprintable()
                or discovery._clean(query) != query
            ):
                raise ValueError()
            kinds = STATIC.intersection(needs[key].sources)
            if not kinds:
                raise manifest.Problem("模型为非静态需求指定了主题，未作补查。", 409)
            signals[key, ref] = (kinds, query.strip())
        return record, parsed.plan, signals
    except (
        AttributeError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        UnicodeError,
    ):
        raise manifest.Problem("分类请求未通过核验，未作主题补查。", 409) from None


def verified_queries(inv, question, need, members, query):
    """A focus requires agreement across the actual words, the L1 subject,
    the requested topic and its separate query. Matching text never routes a turn."""
    subject = views._key(need.subject)
    wording = views._key(query)
    result = []
    for oid, label in topic_probe.distinct_titles(inv, question, inv.rows):
        if (
            oid not in members
            or inv.rows[oid]["kind"] not in ("entity", "meme")
            or not topic_probe._mentioned(label, subject)
            or not topic_probe._mentioned(label, wording)
            or any(
                label == views._key(a)
                for other, aliases in inv.aliases.items()
                if other != oid
                for a in aliases
            )
        ):
            continue
        result.append(((oid,), inv.rows[oid]["name"], True))
        if len(result) == 2:
            break
    return result or [(members, query, False)]


def extra_material(world, index, request, first, directions):
    """Keep the complete original path. Only use verified FTS passages from the requested classes."""
    earlier = {c.identity: c for c in first}
    seen = set()
    spans = {verified_passage(c) for c in first}
    rows = []
    for allowed, query, focused in directions:
        if not allowed:
            continue
        if focused:
            existing = request.plan.filter_str("entity_name")
            if (existing and views._key(existing) != views._key(query)) or any(
                request.plan.filters.get(k) is not None
                for k in ("work_title", "chapter_order", "author_alias", "member_name")
            ):
                continue
            if any(c.tier == "A" and view_trials._object(c) in allowed for c in first):
                continue
        local = request.plan.model_copy(update={"standalone_query": query})
        specific = replace(request, plan=local, catalogue_ids=tuple(allowed))
        result = run_recall(specific, world=world, index=index)
        if view_trials._failed(result):
            raise manifest.Problem("补查通道无法核验。", 409)
        count = Counter()
        for c in result.candidates:
            oid = view_trials._object(c)
            if (
                oid not in allowed
                or c.msg_uid
                or c.tier != "B"
                or c.channel.value != "fts"
                or c.scope_id not in request.scope_set.readable_ids()
            ):
                raise manifest.Problem("补查出现无效资料，已停下。", 409)
            span = verified_passage(c)
            if c.identity in seen or (span and span in spans) or count[oid] >= 2:
                continue
            old = earlier.get(c.identity)
            if old is not None and (
                not focused
                or old.snippet != c.snippet
                or old.tier == "A"
                or (old.normalized_score or 0) >= (c.normalized_score or 0)
            ):
                continue
            seen.add(c.identity)
            spans.add(span)
            count[oid] += 1
            rows.append(c)
            if focused or sum(count.values()) >= 4:
                break
    return rows


def conditions(window, alias):
    return dict(
        llm={
            "providers": [
                dict(
                    provider="local-eval",
                    base_url=shadow.ENDPOINT,
                    model_id=manifest.MODEL,
                    api_key_env="STUDIO_EVAL_KEY",
                    context_window=1000000,
                    max_output_tokens=3200,
                    timeout_s=90,
                )
            ]
        },
        router={"recent_message_count": 24, "max_output_tokens": 1800},
        context={"recent_message_count": window},
        reply={"temperature": 0},
        bot=dict(
            shadow_mode=True,
            send_enabled=False,
            require_mention=False,
            reply_names=[alias] if alias else [],
        ),
        web_search={"enabled": False},
    )


def _assets(result):
    return [
        item
        for item in result.packet.items
        if item.section in ("ontology_assets", "episodes", "background")
    ]


def _public_classification(info, clean):
    """Expose the classification trace summary without provider envelopes or raw prompts."""
    source = info if isinstance(info, dict) else {}
    out = {}
    for key in (
        "status", "mode", "knowledge_mode", "as_of_ms", "history_mode_supported",
        "object_knowledge", "history_complete", "epoch", "enabled", "model_calls",
        "continuations", "aux_added", "aux_used", "lookups", "metadata_checked",
        "base_candidates", "withdrawn", "withdraw_reason", "withdraw_stage", "pruned_aux",
    ):
        if key in source:
            out[key] = source[key]
    out["reasons"] = [str(x)[:120] for x in (source.get("reasons") or [])][:24]
    if source.get("history_limitations"):
        out["history_limitations"] = [str(x)[:160] for x in source.get("history_limitations") or []][:12]
    offered = []
    for item in source.get("offered") or []:
        if isinstance(item, dict) and "class_id" in item:
            offered.append({"class_id": int(item["class_id"]), "version": int(item.get("version") or 0),
                            "name": clean(str(item.get("name") or ""))[:60]})
    out["offered"] = offered
    selected = []
    for item in source.get("selected") or []:
        if isinstance(item, dict) and "class_id" in item:
            selected.append({"class_id": int(item["class_id"]), "version": int(item.get("version") or 0),
                             "need": str(item.get("need") or "")[:40]})
    out["selected"] = selected
    invalid = []
    for item in source.get("invalid_refs") or []:
        if isinstance(item, dict):
            invalid.append({"need": str(item.get("need") or "")[:40], "class_id": item.get("class_id"),
                            "version": item.get("version"), "reason": str(item.get("reason") or "")[:60]})
    out["invalid_refs"] = invalid[:24]
    return out


class PublishedTrial:
    """One real pipeline reply under an explicit time mode for formally published classes.

    ``current`` uses today's published classes and current knowledge to answer an old
    question. ``as_of`` reads classification versions and the assistive switch as they
    were at the server original message time only; ordinary knowledge remains the
    current world filtered by timestamps, never a complete historical snapshot.
    """

    def __init__(self, inv, index, anchor, mode, *, window, call=None, persona):
        if mode not in FORMAL_MODES:
            raise manifest.Problem("不支持的正式分类试算模式。", 409)
        self.inv, self.world, self.index = inv, inv.world, index
        inv.verified()
        ids = inv.scope
        if type(window) is not int or window not in (100, 150, 200):
            raise manifest.Problem("请按连续 100、150 或 200 条消息进行试算。")
        alias, owner = self.world.execute(
            "SELECT display_name,subject_wxid FROM accounts WHERE scope_id=?",
            (ids.account_scope_id,),
        ).fetchone()
        fields = "msg_uid,ts_ms,group_scope_id,sender_wxid,sender_name,msg_type,content,quote_uid"
        row = self.world.execute(
            "SELECT " + fields + " FROM messages WHERE msg_uid=? AND group_scope_id=?",
            (anchor["msg_uid"], ids.group_scope_id),
        ).fetchone()
        if (
            not row
            or any(row[k] != anchor[k] for k in fields.split(","))
            or row["msg_type"] != "text"
            or (owner and owner == row["sender_wxid"])
            or not visible(row["content"]).spoken
            or not visible(row["content"]).text.strip()
            or len(visible(row["content"]).text) > 2000
        ):
            raise manifest.Problem("原话、题目或账号范围已变化，请重新核对。", 409)
        self.anchor = dict(row)
        # The cutoff is always the server message row's ts_ms, never a client-supplied time.
        self.cutoff_ms = int(self.anchor["ts_ms"]) if mode == "as_of" else None
        self.mode = mode
        self.call = call
        self.persona = persona
        self.cfg = conditions(window, alias)
        self.window = window
        self.live_calls = []
        # Any failed first/continuation planner attempt forbids a later real reply call.
        self.planning_failed = None
        self.blocked_reply_calls = 0
        self.result = None
        self.info = {}
        self.snapshot = published_snapshot(
            self.world, ids.account_scope_id, ids.group_scope_id, mode, self.cutoff_ms
        )
        self.supported = bool(self.snapshot.get("available"))
        self.fingerprint = self.snapshot.get("fingerprint") if self.supported else None
        self.expected = list(
            reversed(
                self.world.execute(
                    "SELECT msg_uid, content FROM messages WHERE group_scope_id=? AND ts_ms<? ORDER BY ts_ms DESC,rowid DESC LIMIT ?",
                    (ids.group_scope_id, self.anchor["ts_ms"], window),
                ).fetchall()
            )
        )
        resolution = resolve_scopes(
            self.world,
            account_scope_id=ids.account_scope_id,
            group_scope_id=ids.group_scope_id,
        )
        recent, _, _ = read_turn_window(
            self.world,
            resolution,
            sender_wxid=row["sender_wxid"],
            sender_name=row["sender_name"],
            recent_limit=window,
            before_ms=row["ts_ms"],
            trigger_msg_uid=row["msg_uid"],
            quote_uid=row["quote_uid"],
        )
        self.outside = [r["msg_uid"] for r in recent if r.get("outside_window")]
        context = "\n".join(visible(r[1]).text for r in self.expected[-24:])
        self.question = gate.detect_mention(
            visible(self.anchor["content"]).text, (alias,) if alias else ()
        )[0]

    def knowledge(self):
        return knowledge_report(self.mode, self.snapshot, self.cutoff_ms)

    def preview(self, clean):
        # The snapshot may hold many published classes; preview only carries a bounded
        # sample for the page. The actual planner catalog is chosen at run time (first
        # round at most 6, one continuation up to 12 total) and reported as offered.
        everything = [
            {"class_id": int(item["class_id"]), "version": int(item["version"]),
             "name": clean(str(item["definition"]["name"]))[:48]}
            for item in self.snapshot.get("classes") or []
        ]
        classes = everything[:PREVIEW_CLASS_LIMIT]
        return dict(
            mode=self.mode, supported=self.supported, knowledge=self.knowledge(),
            classes=classes, topics=[item["name"] for item in classes],
            classes_truncated=len(everything) > len(classes),
            available_classes=len(everything) if self.supported else 0,
            catalog_limits={"initial": 6, "max": 12},
            epoch=int(self.snapshot.get("epoch") or 0) if self.supported else None,
            enabled=bool(self.snapshot.get("enabled")) if self.supported else None,
            snapshot_fingerprint=self.fingerprint,
            timeline=len(self.expected), quoted=len(self.outside),
            preview_chars=sum(len(visible(r[1]).text) for r in self.expected),
            max_calls=FORMAL_MAX_CALLS,
        )

    def complete(self, request):
        if len(self.live_calls) >= FORMAL_MAX_CALLS:
            raise manifest.Problem("正式分类试算超过调用上限，已停止。", 409)
        if request.purpose != "router" and self.planning_failed is not None:
            # Do not spend a real reply-provider call after planning already failed; the failed
            # attempt stays in live_calls and the caller still gets a refusal, never a result.
            self.blocked_reply_calls += 1
            raise manifest.Problem("本轮规划未成功，未生成正式分类试算。", 409)
        # Count every actual model attempt, including a failed/retried one, against the cap.
        attempt = dict(mode=self.mode, stage="plan" if request.purpose == "router" else "reply",
                       purpose=request.purpose, tokens=None, status="running")
        self.live_calls.append(attempt)
        try:
            result = self.call(request)
        except Exception as exc:
            attempt["status"] = "failed"
            if request.purpose == "router":
                self.planning_failed = str(getattr(exc, "code", "") or type(exc).__name__)[:80]
                # LLMError is degraded by the production router into a fallback plan; the
                # failed attempt is remembered above and the reply call is refused below.
                # Other unexpected planner exceptions must not bubble out as a 500 or
                # reach a reply provider: convert them to the same clean refusal.
                if not isinstance(exc, (LLMError, manifest.Problem, shadow.Refused)):
                    raise manifest.Problem("模型调用失败，本轮规划未成功，未生成正式分类试算。", 409) from None
            raise
        if (
            result is None
            or not str(getattr(result, "text", "") or "").strip()
            or getattr(result, "truncated_by_model", False)
        ):
            attempt["status"] = "failed"
            if request.purpose == "router":
                self.planning_failed = (
                    "router_truncated" if getattr(result, "truncated_by_model", False)
                    else "router_empty_result"
                )
                raise manifest.Problem("模型没有返回完整结果，本轮规划未成功，正式分类试算未完成。", 409)
            raise manifest.Problem("模型没有返回完整结果，正式分类试算未完成。", 409)
        attempt.update(status="completed", tokens=getattr(getattr(result, "usage", None), "total_tokens", None))
        return result

    def run(self):
        deps = turn.TurnDeps(
            world=self.world,
            index=self.index,
            cfg=self.cfg,
            account_scope_id=self.inv.scope.account_scope_id,
            call=self.complete,
            persona=self.persona,
            persist_trace=False,
            web_search=_TRIAL_NO_SEARCH,
        )
        result = turn.run_turn(
            turn.TurnRequest(
                message=self.anchor, now_ms=self.anchor["ts_ms"], classification_mode=self.mode
            ),
            deps=deps,
        )
        if self.planning_failed is not None:
            raise manifest.Problem("本轮规划未成功，未生成正式分类试算。", 409)
        if result.status != "replied" or not result.reply or not result.reply.text or result.packet is None:
            raise manifest.Problem("正式分类试算未完成，未生成回答。", 409)
        if result.plan is None or result.plan.route == "fallback":
            raise manifest.Problem("本轮规划未成功，未生成正式分类试算。", 409)
        info = (result.trace.notes.get("classification") if result.trace else None) or {}
        if info.get("mode") != self.mode:
            raise manifest.Problem("底层未按所选知识模式规划，已停止且不冒充该模式结果。", 409)
        if self.mode == "as_of":
            if (
                info.get("history_mode_supported") is not True
                or info.get("as_of_ms") != self.cutoff_ms
                or info.get("history_complete") is not False
                or info.get("knowledge_mode") != "as_of"
            ):
                raise manifest.Problem("底层未确认历史正式分类边界，已停止且不冒充当时可知。", 409)
        elif info.get("knowledge_mode") != "current" or info.get("object_knowledge") != "current":
            raise manifest.Problem("底层未按当前知识模式执行，已停止。", 409)
        web_calls = int(((result.trace.notes.get("web") or {}).get("calls") or 0)) if result.trace else 0
        if web_calls:
            raise manifest.Problem("试算不允许外部搜索。", 409)
        self.result, self.info = result, info
        return result

    def report(self, clean):
        result = self.result
        evidence, numbers = [], {}
        for item in _assets(result):
            prov = item.provenance or {}
            identity = prov.get("identity")
            slot = numbers.setdefault((identity, item.content), len(numbers) + 1)
            raw = prov.get("object_id") or (
                prov.get("parent_id") if prov.get("parent_type") == "object" else None
            )
            oid = int(raw) if str(raw).isdecimal() and len(str(raw)) <= 16 else None
            obj = self.inv.rows.get(oid)
            title = clean(obj["name"])[:100] if obj else ("历史消息" if prov.get("msg_uid") else "相关资料")
            refs = []
            for ref in prov.get("classification_refs") or []:
                if isinstance(ref, dict) and "class_id" in ref and "version" in ref:
                    refs.append({"class_id": int(ref["class_id"]), "version": int(ref["version"])})
            evidence.append(dict(
                no=slot, title=title, text=clean(item.content), object=oid if obj else None,
                classification_refs=refs, via_classification=bool(refs),
                classification_only=bool(prov.get("classification_only")),
            ))
        timeline = result.packet.by_section().get("recent_timeline", [])
        web = (result.trace.notes.get("web") or {}) if result.trace else {}
        return dict(
            mode=self.mode, knowledge=self.knowledge(),
            classification=_public_classification(self.info, clean),
            answer=clean(result.reply.text), evidence=evidence,
            queries=[clean(p.standalone_query)[:300] for _, p in result.plan.local_plans()],
            timeline=len(timeline), quoted=len(self.outside),
            local=len(result.plan.local_plans()), web=bool(result.plan.need_web),
            web_calls=int(web.get("calls") or 0), route=result.plan.route,
            chars=result.packet.char_count(), response_chars=len(result.reply.text),
            requests=[dict(item) for item in self.live_calls], calls=len(self.live_calls),
            max_calls=FORMAL_MAX_CALLS,
        )


class Experiment:
    """One original question, a frozen plan for the last two modes, no live sender."""

    def __init__(self, inv, index, anchor, log, run, *, window, call, persona):
        self.inv, self.world, self.index = inv, inv.world, index
        inv.verified()
        ids = inv.scope
        if type(window) is not int or window not in (100, 150, 200):
            raise manifest.Problem("请按连续 100、150 或 200 条消息进行对照。")
        alias, owner = self.world.execute(
            "SELECT display_name,subject_wxid FROM accounts WHERE scope_id=?",
            (ids.account_scope_id,),
        ).fetchone()
        fields = "msg_uid,ts_ms,group_scope_id,sender_wxid,sender_name,msg_type,content,quote_uid"
        row = self.world.execute(
            "SELECT " + fields + " FROM messages WHERE msg_uid=? AND group_scope_id=?",
            (anchor["msg_uid"], ids.group_scope_id),
        ).fetchone()
        if (
            not row
            or any(row[k] != anchor[k] for k in fields.split(","))
            or row["msg_type"] != "text"
            or (owner and owner == row["sender_wxid"])
            or not visible(row["content"]).spoken
            or not visible(row["content"]).text.strip()
            or len(visible(row["content"]).text) > 2000
        ):
            raise manifest.Problem("原话、题目或账号范围已变化，请重新核对。", 409)
        self.anchor = dict(row)
        definitions = suggestions.definitions(log, inv.binding, run, self.world, ids)
        self.definitions = digest(definitions)
        self.call = call
        self.persona = persona
        self.cfg = conditions(window, alias)
        self.window = window
        self.routes = {}
        self.saved = {}
        self.standard = []
        self.results = {}
        self.live_calls = []
        self.extra = []
        self.directions = {}
        self.unsupported = ""
        self.expected = list(
            reversed(
                self.world.execute(
                    "SELECT msg_uid, content FROM messages WHERE group_scope_id=? AND ts_ms<? ORDER BY ts_ms DESC,rowid DESC LIMIT ?",
                    (inv.scope.group_scope_id, anchor["ts_ms"], window),
                ).fetchall()
            )
        )
        resolution = resolve_scopes(
            self.world,
            account_scope_id=ids.account_scope_id,
            group_scope_id=ids.group_scope_id,
        )
        recent, _, _ = read_turn_window(
            self.world,
            resolution,
            sender_wxid=row["sender_wxid"],
            sender_name=row["sender_name"],
            recent_limit=window,
            before_ms=row["ts_ms"],
            trigger_msg_uid=row["msg_uid"],
            quote_uid=row["quote_uid"],
        )
        self.outside = [r["msg_uid"] for r in recent if r.get("outside_window")]
        context = "\n".join(visible(r[1]).text for r in self.expected[-24:])
        q = gate.detect_mention(
            visible(anchor["content"]).text, (alias,) if alias else ()
        )[0]
        self.question = q
        self.offers, self.members = directory(inv, definitions, q, context)
        if not self.offers:
            raise manifest.Problem("本批没有可参与对照的静态主题。", 409)

    def _invoke(self, request, stage):
        if len(self.live_calls) >= DRAFT_MAX_CALLS:
            raise manifest.Problem("草案对照超过调用上限，已停止。", 409)
        attempt = dict(mode=self.mode, stage=stage, tokens=None)
        self.live_calls.append(attempt)
        result = self.call(request)
        if not result.text.strip() or result.truncated_by_model:
            attempt["status"] = "failed"
            raise manifest.Problem("模型没有返回完整的公开回答。", 409)
        attempt["tokens"] = getattr(result.usage, "total_tokens", None)
        attempt["status"] = "completed"
        return result

    def complete(self, request):
        if request.purpose == "router":
            if self.mode == "base":
                self.original_prompt = request.messages
                return self._invoke(request, "plan")
            if request.messages != self.original_prompt:
                raise manifest.Problem("两次规划的原始语境不一致。", 409)
            if self.mode == "catalog":
                answer = self._invoke(hint_request(request, self.offers), "plan")
                try:
                    self.routed, self.plan, self.signals = choices(
                        answer, len(self.offers)
                    )
                except manifest.Problem as exc:
                    # Expose an intact ordinary plan even if its optional classification
                    # cannot be verified. Never count this as a successful negative.
                    try:
                        raw = session._decode(answer.text)
                        raw.pop("topic_choices", None)
                        parsed = parse_search_plan(
                            workspace.dumps(raw), route="l1_router"
                        )
                        if not parsed.ok or parsed.plan.needs is None or parsed.repairs:
                            raise ValueError()
                    except (
                        AttributeError,
                        KeyError,
                        TypeError,
                        ValueError,
                        UnicodeError,
                        RecursionError,
                    ):
                        raise exc from None
                    self.unsupported = str(exc)
                    self.routed, self.plan, self.signals = (
                        replace(answer, text=workspace.dumps(raw)),
                        parsed.plan,
                        {},
                    )
                needs = {n.key: n for n in self.plan.needs}
                local = self.plan.local_plans()
                for (key, ref), (kinds, query) in self.signals.items():
                    selected = self.members[ref - 1]
                    ids = tuple(i for i, k in selected.items() if k in kinds)
                    index = next(
                        (
                            n
                            for n, (k, _) in enumerate(local)
                            if needs[k].local_signature()
                            == needs[key].local_signature()
                        ),
                        None,
                    )
                    if index is None:
                        raise manifest.Problem("规划与可见主题未对齐。", 409)
                    searches = verified_queries(
                        self.inv, self.question, needs[key], ids, query
                    )
                    self.directions.setdefault(index, []).extend(searches)
            return self.routed
        if request.purpose != "reply" or request.images or self.problem:
            raise manifest.Problem("检索核对失败，未生成本轮回答。", 409)
        if self.mode != "base" and self.batch != len(self.plan.local_plans()):
            raise manifest.Problem("试查未完整执行，停止比较。", 409)
        fingerprint = digest(request.messages)
        self.routes[self.mode] = fingerprint
        if fingerprint not in self.saved:
            answer = self._invoke(
                replace(request, extra={"thinking": {"type": "disabled"}}), "reply"
            )
            self.saved[fingerprint] = answer
        return self.saved[fingerprint]

    def recall(self, request):
        # turn.run_turn degrades recall errors. Do not score a degraded comparison as a successful replay.
        if self.problem:
            raise manifest.Problem("前一条查询已失败。", 409)
        self.problem = True
        n = self.batch
        self.batch += 1
        if (
            request.scope_set != self.inv.scope
            or request.group_scope_id != self.inv.scope.group_scope_id
            or request.trigger_msg_uid != self.anchor["msg_uid"]
            or request.before_ms != self.anchor["ts_ms"]
        ):
            raise manifest.Problem("回放范围与原题不一致。", 409)
        if self.mode == "supplement":
            stored, baseline = self.standard[n]
            if request != stored:
                raise manifest.Problem("补查时的原检索条件已变化。", 409)
            more = extra_material(
                self.world,
                self.index,
                request,
                baseline.candidates,
                self.directions.get(n, []),
            )
            self.extra.extend(more)
            result = (
                replace(baseline, candidates=dedupe([*baseline.candidates, *more]))
                if more
                else baseline
            )
        else:
            result = run_recall(request, world=self.world, index=self.index)
            if view_trials._failed(result):
                raise manifest.Problem("原始检索未成功，未评分。", 409)
            if self.mode == "catalog":
                self.standard.append((request, result))
        self.problem = False
        return result

    def run(self):
        outcomes = {}
        for mode in ("base", "catalog", "supplement"):
            if mode == "supplement" and self.unsupported:
                break
            self.mode = mode
            self.batch = 0
            self.problem = False
            deps = turn.TurnDeps(
                world=self.world,
                index=self.index,
                cfg=self.cfg,
                account_scope_id=self.inv.scope.account_scope_id,
                call=self.complete,
                recall=self.recall,
                persona=self.persona,
                persist_trace=False,
                web_search=_TRIAL_NO_SEARCH,
                # Draft arms are an isolated comparison: formal published classes must
                # never enter the base arm, the draft catalog prompts or the clean reply.
                disable_published_classifications=True,
            )
            result = turn.run_turn(
                turn.TurnRequest(message=self.anchor, now_ms=self.anchor["ts_ms"]),
                deps=deps,
            )
            if (
                result.status != "replied"
                or not result.plan
                or result.plan.route != "l1_router"
                or not result.reply
                or not result.reply.text
                or not result.packet
                or self.problem
            ):
                raise manifest.Problem("回放未完成，缺失的回复不参与比较。", 409)
            if mode != "base" and result.plan != self.plan:
                raise manifest.Problem("补查前后不是同一份规划。", 409)
            timeline = result.packet.by_section().get("recent_timeline", [])
            quoted = result.packet.by_section().get("outside_quote", [])
            if [r.provenance.get("msg_uid") for r in timeline] != [
                r[0] for r in self.expected
            ] or [r.provenance.get("msg_uid") for r in quoted] != self.outside:
                raise manifest.Problem("连续发言时序检查未通过。", 409)
            for uid in {
                item.provenance.get("msg_uid") for item in result.packet.items
            } - {None, ""}:
                if not self.world.execute(
                    "SELECT 1 FROM messages WHERE msg_uid=? AND group_scope_id=? AND ts_ms<?",
                    (uid, self.inv.scope.group_scope_id, self.anchor["ts_ms"]),
                ).fetchone():
                    raise manifest.Problem("候选包含其他群或当时尚未出现的消息。", 409)
            assets = _assets(result)
            used = {r.provenance.get("identity") for r in assets}
            old = next(
                (
                    k
                    for k, v in self.routes.items()
                    if k != mode and v == self.routes[mode]
                ),
                None,
            )
            prior = {
                c.identity for req, batch in self.standard for c in batch.candidates
            }
            expanded = {c.identity for c in self.extra}
            old_used = (
                {r.provenance.get("identity") for r in _assets(self.results["catalog"])}
                if mode == "supplement"
                else set()
            )
            outcomes[mode] = dict(
                local=len(result.plan.local_plans()),
                web=result.plan.need_web,
                reused=old,
                timeline=len(timeline),
                assets=len(assets),
                candidates=result.candidates,
                chosen=len(self.signals) if mode != "base" else 0,
                extra=len(expanded - prior),
                reranked=len(expanded & prior),
                used=len((used - old_used) & expanded),
                chars=result.packet.char_count(),
                response_chars=len(result.reply.text),
            )
            self.results[mode] = result
        return dict(
            arms=outcomes,
            requests=self.live_calls,
            topics=len(self.offers),
            unavailable=self.unsupported,
        )
