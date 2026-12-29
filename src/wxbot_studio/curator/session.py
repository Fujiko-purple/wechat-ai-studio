"""Single-purpose model driver. No provider envelopes or private reasoning enter the journal."""

from __future__ import annotations

import json
import time

from . import agent, activity, charter, model_routes, native_tools
from .manifest import Problem, MODEL
from .workspace import dumps

_MAX_HISTORY = 16_000
_MAX_OBSERVATION = 9_000


class Halt(Problem):
    """Transport, budget and provider failures must not be retried as a tool syntax error."""


class AttemptFailed(Halt):
    """Only explicitly authorized fallback slots may receive the same request."""


class InvalidReview(ValueError):
    """Only known validation fields and local positions can enter a retry or event."""

    _reasons = {
        "json": "返回格式不是约定的 JSON 对象",
        "fields": "返回字段与约定不符",
        "topics": "主题清单格式或数量不合规",
        "limits": "主题、边界或说明长度不合规，或含不可用字符",
        "repeated": "主题重名，或纳入与排除条件相同",
        "length": "条目数量与本组不一致，可能有漏项或多项",
        "ref": "条目编号无效、缺失或重复",
        "membership": "归属编号不在提供的主题内、重复或超过三项",
        "quote": "引文编号不在当前条目的片段内",
        "why": "归属依据超长、为空或含不可用字符",
        "selection_action": "选材动作不在本次允许范围内",
        "selection_picks": "选材数量与动作不符，或材料编号、依据类型不符合要求",
        "selection_views": "补查主题编号无效、重复、超过两项或与选材动作不符",
    }

    def __init__(self, code, position=None):
        self.code = code if code in self._reasons else "json"
        prefix = (
            f"第 {position} 项"
            if type(position) is int and 1 <= position <= 100
            else ""
        )
        super().__init__(prefix + self._reasons[self.code])


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys")
    return result


def _decode(text):
    value = json.loads(agent._strip_fence(text), object_pairs_hook=_unique)
    # Reject non-finite numbers and lone surrogates before the first write.
    dumps(value).encode("utf-8")
    return value


def _action_problem(text, code):
    """Explain a rejected request without copying, repairing or executing any of its content."""
    if code != "invalid_json":
        return {
            "bad_purpose": "公开目标须为不超过 180 字的文本。",
            "nested_purpose": "本次未执行。请保留原查询条件，把 purpose 移出 arguments，与 tool、arguments 并列。",
            "sensitive_field": "请求带有敏感字段，已拦截。",
            "unknown_fields": "请求包含未约定的字段。",
            "ambiguous_shape": "工具请求与结束结论不能同时提交。请等待本次工具回执后再收尾。",
            "missing_action": "请用 tool 和 arguments 请求工具，或用 done 和 summary 提交结论。",
            "bad_tool": "tool 只能填写当前允许的一个工具名称。",
            "bad_arguments": "工具参数须放在 arguments 对象中。",
            "bad_summary": "结束说明应为 1 至 1200 字的文本。",
        }.get(code, "模型动作格式未通过校验。")
    try:
        _decode(text)
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data":
            if exc.doc[exc.pos:exc.pos + 1] in (",", "}"):
                return "JSON 对象后有多余内容。检查闭合位置，先在最外层写 purpose，再写 tool，最后一个字段是 arguments。"
            return "JSON 对象后有多余内容。一次只能请求一个操作。"
        if exc.msg.startswith("Unterminated string"):
            return "JSON 字符串未闭合，尝试缩短本次输出。"
        return f"第 {exc.lineno} 行第 {exc.colno} 列不是有效 JSON，请检查双引号、逗号和括号。"
    except (ValueError, TypeError, RecursionError):
        return "请检查重复字段、特殊字符或过深的嵌套。"
    return "需要单个 JSON 对象，不接受数组或普通文本。"


def parse(text):
    """Only the public purpose is optional. Do not extract executable requests from free text."""
    try:
        parsed = _decode(text)
        if isinstance(parsed, dict):
            purpose = parsed.pop("purpose", "")
            if not isinstance(purpose, str) or len(purpose) > 180:
                return None, "bad_purpose", ""
            if (
                activity.public(parsed) != parsed
                or activity.safe_text(purpose) != purpose
            ):
                return None, "sensitive_field", ""
            # These read tools do not accept an intent as a filter. Reject before
            # recording arguments rather than misdiagnosing the selected object IDs.
            if (parsed.get("tool") in ("catalog", "inspect_many", "find", "inspect")
                    and isinstance(parsed.get("arguments"), dict)
                    and "purpose" in parsed["arguments"]):
                return None, "nested_purpose", ""
            text = dumps(parsed)
            text.encode("utf-8")
            purpose.encode("utf-8")
            action, code, _ = agent.parse_action(text)
            if (
                action
                and action["kind"] == "done"
                and not 1 <= len(action["summary"].strip()) <= 1200
            ):
                return None, "bad_summary", purpose
            return action, code, purpose
    except (ValueError, TypeError, RecursionError):
        pass
    return None, "invalid_json", ""


def _pruned(text, limit):
    if len(text) <= limit:
        return text
    # Cut the JSON data, then wrap it anew. Never cut through an untrusted delimiter.
    return dumps(
        dict(
            preview=text[: limit // 2],
            omitted_chars=len(text) - limit,
            tail=text[-limit // 2 :],
            note="工具结果已节选。可换窄查询或按编号核对。",
        )
    )


def _result(payload, tool):
    return {
        "role": "user",
        "content": charter.build_untrusted_tool_payload(
            charter.escape_delimiters(payload), tool=tool
        ),
    }


def _compact_turn(tool, outcome, label, args):
    """Keep verified handles when older bodies are evicted. Never echo a free-form tool argument."""
    item = dict(tool=tool, summary=activity.safe_text(label)[:300], shortened=True)
    if not isinstance(outcome, dict) or "refused" in outcome:
        return item
    if outcome.get("program_inputs"):
        item["program_inputs"] = outcome["program_inputs"]
    if tool in ("read_material", "read_sources", "reading_status"):
        for key in ("material", "field", "offset", "end", "length", "next_offset", "next",
                    "snapshot", "complete_objects", "source_refs"):
            if key in outcome:
                item[key] = outcome[key]
    if tool == "catalog":
        for key in ("snapshot", "next_cursor", "coverage_page"):
            if key in outcome:
                item[key] = outcome[key]
    if tool.startswith("propose_") or tool.startswith("suggest_"):
        item["work_item"] = {k: outcome[k] for k in ("id", "kind", "action", "title") if k in outcome}
    if tool in ("read_classifications", "read_field_templates", "read_records"):
        item["read_versions"] = [
            {k: row[k] for k in ("class_id", "template_id", "record_id", "head_version", "version", "status") if k in row}
            for rows in outcome.get("data", {}).values() if isinstance(rows, list)
            for row in rows if isinstance(row, dict)
        ]
    if tool == "list_views":
        item["views"] = [
            {k: v[k] for k in ("key", "name", "version")}
            for v in outcome.get("views", [])[:8]
        ]
    elif tool == "test_view":
        item["tested"] = {
            k: args[k]
            for k in ("match", "should_include", "should_exclude")
            if k in args
        }
    elif tool in ("catalog", "find", "inspect_many"):
        entries = outcome.get("found", outcome.get("items", []))
        item["records"] = [
            [v["id"], str(v.get("name") or v.get("title") or "")[:28]]
            for v in entries[:16]
            if isinstance(v, dict) and "id" in v
        ]
    elif tool == "read_view":
        item["view"] = [
            outcome["key"],
            outcome["version"],
            outcome["definition"]["name"],
        ]
    elif tool == "plan":
        item["plan"] = outcome
    return activity.public(item)


def _observation(tool, outcome):
    """Condense redundant empty/default fields in catalogue pages. Keep full tool data in the journal."""
    result = activity.public(outcome)
    if tool != "catalog" or not isinstance(result, dict) or not result.get("found"):
        return result
    # One row per object; preserve labels for precise filters, evidence counts and version checks.
    columns = (
        "id",
        "name",
        "kind",
        "domain",
        "category",
        "summary",
        "aliases",
        "book",
        "author",
        "version",
        "local",
        "source",
        "sources",
        "approved_sources",
        "pending",
    )
    rows = result["found"]
    keep = [
        k
        for k in columns
        if k in ("id", "name", "local", "version") or any(r.get(k) for r in rows)
    ]
    if any(set(row) - set(columns) - {"order"} for row in rows):
        return result
    if any(row.get("order") is not None for row in rows):
        keep.append("order")
    result["columns"] = keep
    result["found"] = [[row.get(k) for k in keep] for row in rows]
    return result


def _compact_history(turns):
    # Keep short descriptions of every action and a bounded directory of recent identifiers.
    records = [json.loads(turn[3]) for turn in turns]
    room = 4800
    for key in ("plan", "tested", "views", "view", "records"):
        for row in reversed(records):
            if key not in row:
                continue
            size = len(dumps(row[key]))
            if size > room:
                row.pop(key)
            else:
                room -= size
    return records


FINISH_HINT = (
    '结束时仅输出 {"done":true,"summary":"简明结论"}。'
    "summary 最长 1200 字，建议控制在 600 字内。多项核对请在同一字符串里逐项换行，"
    "每项只写结论、依据和不确定处。不要逐字复述资料，不另加字段或第二个对象。"
)


class Session:
    def __init__(self, llm, trace, budget, usage, checkpoint, initial):
        self.llm, self.trace, self.budget, self.usage = llm, trace, budget, usage
        self.checkpoint = checkpoint
        self.initial = initial
        self.turns = []
        self.action_issue = ""
        self.native = None
        self.finish_only = False
        self.last_input = 0
        self.on_observations_delivered = None
        self._full_observations = set()
        self._rejections = set()
        self._delivered_observations = set()
        self._context_turn_indexes = ()
        self.calls = self.spent = self.compacted = 0
        self._group_allowed = set()
        self.semantic_goals = False
        self.semantic_update = None
        self._read_queue = []
        self._waiting_for_receipt = False
        self._planning_steps = 0
        self.started = time.monotonic()

    def configure_actions(self, allowed, *, grouped=True):
        self._group_allowed = set(allowed) if grouped else set()
        if isinstance(self.llm, native_tools.Pinned):
            self.native = native_tools.Protocol(allowed - {"review_question"})
            return native_tools.GUIDE
        return ""

    def _correction(self, tool, outcome):
        """Point back to delivered, authorized evidence without echoing a rejected argument."""
        if tool in ("inspect", "inspect_many"):
            for index in sorted(self._delivered_observations, reverse=True):
                _, name, _, compact = self.turns[index]
                if name in ("catalog", "find") and index not in self._rejections:
                    rows = json.loads(compact).get("records", [])
                    ids = [oid for oid, _ in rows if type(oid) is int and 0 < oid < 2**53]
                    if ids:
                        return dict(outcome, recent_directory_ids=ids[:8],
                                    correction="这些是上次非空目录中的部分编号。仅挑与任务有关的条目，目录不计完整阅读。")
        if tool == "catalog" and "游标" in outcome["refused"]:
            return dict(outcome, correction="续页保持原条件与 limit，仅追加上页返回的 next_cursor 作为 cursor。改条件请去掉 cursor。")
        return outcome

    def remember(self, action, outcome, label, *, automatic=False):
        tool = action["tool"]
        # Delivery callbacks can append automatic reading receipts while the
        # just-returned model action is still pending. They never own its ID.
        if self.native and (not automatic or tool == "invalid"):
            self.native.pair(len(self.turns))
        rejected = isinstance(outcome, dict) and "refused" in outcome
        if not automatic:
            self._waiting_for_receipt = False
            if rejected and self._read_queue:
                outcome = dict(outcome, skipped_reads=len(self._read_queue),
                               note="本项未通过。其后的查询均未执行，请根据已返回的结果单独纠正。")
                self._read_queue.clear()
        if rejected:
            outcome = self._correction(tool, outcome)
            self._rejections.add(len(self.turns))
        request = (
            "" if automatic or rejected else dumps(dict(tool=tool, arguments=action["arguments"]))
        )
        observation = _observation(tool, outcome)
        text = dumps(observation)
        compact = dumps(_compact_turn(tool, outcome, label, action["arguments"]))
        self.turns.append((request, tool, _pruned(text, _MAX_OBSERVATION), compact))
        if len(text) > _MAX_OBSERVATION:
            self.trace.note(
                "context",
                "工具结果节选",
                f"{tool} 返回 {len(text)} 字，模型只接收首尾节选。",
            )
            return None
        self._full_observations.add(len(self.turns) - 1)
        # This is only queued material. Authority is acknowledged by the delivery
        # callback after a successful model request containing this exact turn.
        return observation

    def context(self):
        messages = list(self.initial)
        n, size = 0, 0
        for request, tool, result, _ in reversed(self.turns):
            if n and size + len(request) + len(result) > _MAX_HISTORY:
                break
            n += 1
            size += len(request) + len(result)
        skip = len(self.turns) - n
        self._context_turn_indexes = tuple(i for i in range(skip, len(self.turns))
                                           if i in self._full_observations)
        if skip:
            # Historical operations become data, not new assistant instructions.
            summaries = _compact_history(self.turns[:skip])
            messages.append(_result(dumps(summaries), "earlier_steps"))
            if skip != self.compacted:
                self.trace.note(
                    "context",
                    "整理历史工具结果",
                    f"较早的 {skip} 次操作保留摘要，最近 {n} 次保留明细。本批原话仍完整提供。",
                )
                self.compacted = skip
        for index, (request, tool, result, _) in enumerate(self.turns[skip:], skip):
            observation = _result(result, tool)
            if self.native and index in self.native.pairs:
                messages.extend(self.native.exchange(index, request, observation))
                continue
            if request and not self.native:
                messages.append({"role": "assistant", "content": request})
            messages.append(observation)
        finish = native_tools.FINISH if self.native else FINISH_HINT
        if self.finish_only:
            messages.append(dict(role="user", content=(
                "现在只整理已核对材料。工具调用已停止。逐项说明已确认的内容和仍缺少的依据，不得虚报完成。"
                + finish
            )))
            return messages
        read_succeeded = self.turns and len(self.turns) - 1 not in self._rejections
        if self.semantic_update and read_succeeded and self.turns[-1][1].startswith("propose_"):
            progress, ready = self.semantic_update
            advice = ("所需工作稿已齐。可直接总结依据和缺口，无需查询尚未发布的工作稿或重复提议。" + finish
                      if ready else "请依据已读材料继续其余目标。不足时说明缺口。")
            messages.append(dict(role="user", content="当前批次工作稿（尚未送审）" + progress + "。" + advice))
        if self.native:
            if self.turns and self.turns[-1][1] == "invalid":
                messages.append(dict(role="user", content=native_tools.GUIDE))
            elif read_succeeded and self.turns[-1][1] in ("inspect_many", "inspect"):
                messages.append(dict(role="user", content=(
                    "已收到条目内容。若本次只要求查阅，且已取得所需依据，请就此报告。"
                    "确有缺口再定向查询。结束时" + finish
                )))
        elif self.turns and self.turns[-1][1] == "invalid":
            messages[-1]["content"] += (
                '\n上一步未执行。若还需工具，本轮只允许一个 {"purpose":"公开目标","tool":"名称","arguments":{}}。'
                "待核对事项也写在 summary 内。"
                + FINISH_HINT
            )
        elif read_succeeded and self.turns[-1][1] in ("catalog", "find", "inspect_many", "inspect"):
            messages[-1]["content"] += (
                "\n以上是已返回的资料。一轮只做一个动作。若信息足够，直接结束。"
                "还需工具时，按 purpose、tool、arguments 的顺序写一个 JSON，最后两个右花括号后停止。"
                + FINISH_HINT
            )
        left = self.budget["calls"] - self.calls
        remaining = self._remaining()
        if self.turns and self.turns[-1][1] != "invalid":
            reads = {
                "catalog",
                "list_views",
                "find",
                "read_view",
                "inspect",
                "inspect_many",
                "read_material",
                "read_neighborhood",
                "read_classification_queue",
                "read_classification_boundary",
            }
            recent = [item[1] for item in self.turns[-4:]]
            if (len(recent) == 4 and all(t in reads for t in recent)
                    and self._rejections.isdisjoint(range(len(self.turns) - 4, len(self.turns)))):
                messages.append(
                    dict(
                        role="user",
                        content=(
                            "已连续查阅四次。请优先用已见对象完成本次判断或验证，避免循环浏览。"
                            "语义归类请用 propose_semantic_classification，知识联系请用 propose_relation。"
                            if self.semantic_goals else
                            "已连续查阅四次。仅在组织试分视图时先用 test_view 检查正反对象，再用 classify 留下草案。"
                        ) + (
                            "依据足够便及时形成工作稿，已完成请收尾。若仍缺依据，说明缺口再定向查找。工具只能按本次已授权范围使用。"
                            + finish
                        ),
                    )
                )
        if left <= 3 or (remaining is not None and remaining < 3 * (self.last_input or self.spent // max(1, self.calls))):
            usage_note = f"自设用量还剩约 {remaining} token。" if remaining is not None else ""
            messages.append(
                dict(
                    role="user",
                    content=(
                        f"运行器提醒：本批最多还可调用模型 {left} 次。{usage_note}"
                        "classify 和 check_support 各需额外一次模型检查。已有结果请马上收尾。"
                        "若尚缺依据，明确列出未覆盖部分，不要声称已查完。"
                        + finish
                    ),
                )
            )
        return messages

    def _remaining(self):
        caps = ((self.budget.get("tokens"), self.spent),
                (self.budget.get("total_tokens"), self.usage["tokens"]))
        return min((limit - used for limit, used in caps if limit is not None), default=None)

    def needs_summary(self):
        if self._read_queue:
            return False
        remaining = self._remaining()
        return (max(self.calls, self._planning_steps) + 1 >= self.budget["calls"]
                or (remaining is not None and self.last_input and remaining < 2 * self.last_input + _MAX_OBSERVATION))

    def _parse_plan(self, text):
        """A group is a compatibility input only. Validate all actions before admitting the first."""
        if not text.lstrip().startswith("["):
            action, code, intent = parse(text)
            self.action_issue = "" if action else _action_problem(text, code)
            return action, code, intent

        def reject(reason):
            self.action_issue = "整组未执行。" + reason
            return None, "invalid_function" if self.native else "invalid_json", ""

        try:
            rows = _decode(text)
        except (ValueError, TypeError, RecursionError):
            return reject(_action_problem(text, "invalid_json"))
        if not self._group_allowed or self.finish_only:
            return reject("本次只接受单个请求，请根据已有回执继续。")
        if not 2 <= len(rows) <= native_tools.MAX_READS:
            return reject("请用单个对象，或一次提交 2 到 4 项独立的只读查询。")
        if self._planning_steps + len(rows) >= self.budget["calls"]:
            return reject("剩余步骤不足以核对整组并收尾。请缩小范围或直接说明已有依据和缺口。")
        pairs = self.native.group if self.native else (None,) * len(rows)
        if len(pairs) != len(rows):
            return reject("无法逐一对应原生函数编号，请重新提交一项查询。")
        batch = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("arguments"), dict):
                return reject("组内每项必须含 tool 和 arguments 对象。结束或写操作须单独提交。")
            action, code, intent = parse(dumps(row))
            if not action:
                return reject(f"第 {index + 1} 项：" + _action_problem(dumps(row), code))
            if row.get("tool") != action.get("tool"):
                return reject("请使用准确的查询工具名，去掉前后空格。")
            issue = native_tools.group_issue(action, self._group_allowed)
            if issue:
                return reject(f"第 {index + 1} 项：" + issue)
            if any(previous[0] == action for previous in batch):
                return reject("相同查询只需提交一次，多个条目可用 inspect_many 一起核对。")
            batch.append((action, intent, pairs[index]))
        self.action_issue = ""
        self._read_queue = batch
        return self._next_read()

    def _next_read(self):
        action, intent, ref = self._read_queue.pop(0)
        if self.native:
            self.native.pending = ref
        self._waiting_for_receipt = True
        return action, "", intent

    def guard(self):
        remaining = self._remaining()
        if remaining is not None and remaining <= 0:
            raise Halt("已达到任务累计用量上限，本批未完成，未推进进度。")
        if time.monotonic() - self.started >= self.budget["seconds"]:
            raise Halt("已达到单批时间上限，本批未完成，未推进进度。")

    def call(
        self,
        purpose,
        *,
        probe=None,
        questions=None,
        probe_type="classification",
        decode=None,
    ):
        if probe is None and decode is None:
            if self._waiting_for_receipt:
                raise Halt("尚未收到前一项查询的执行结果，已停止继续查阅。")
            if self._read_queue and not self.finish_only:
                # No new model turn, delivery acknowledgement or model usage. Recheck the
                # worker lease, scope and budget before each independently dispatched read.
                self.guard()
                self.checkpoint("核对同组查询", f"按顺序继续本轮剩余的 {len(self._read_queue)} 项查阅。")
                self.guard()
                self._planning_steps += 1
                return self._next_read()
            if self._planning_steps > self.calls and self._planning_steps + 1 >= self.budget["calls"]:
                self.finish_only = True
            self._read_queue.clear()
        self.guard()
        context = probe if probe is not None else self.context()
        # Freeze the exact request's full observations. Fallback attempts reuse
        # this context; a later remember()/context() cannot extend its authority.
        indexes = self._context_turn_indexes if probe is None else ()
        if self.native and probe is None:
            try:
                result = self._attempt(purpose, probe, questions, probe_type, decode, context, None)
            except native_tools.Transient as exc:
                left = self.budget["seconds"] - (time.monotonic() - self.started)
                if self.calls >= self.budget["calls"] or left <= exc.delay:
                    raise AttemptFailed("模型连接暂时中断，当前预算不足以重试。") from exc
                self.trace.note("notice", "调整执行方式", f"{exc.reason}，仅重试本次规划，不重复执行工具。")
                self.checkpoint("等待重试", "保留已核对材料，仍使用同一模型。")
                time.sleep(exc.delay)
                try:
                    result = self._attempt(purpose, probe, questions, probe_type, decode, context, None)
                except native_tools.Transient as retry:
                    raise AttemptFailed(f"重试后模型服务仍不可用（{retry.reason}），请检查本机模型服务。") from retry
            self._delivered(indexes)
            return result
        opts = self.llm.choices(probe_type) if isinstance(self.llm,model_routes.Approved) else [None]
        failure=None
        for choice in opts:
            if choice and not self.llm.fits(choice,context):
                self.trace.note("context","模型窗口不足","未发送，检查下一项。",
                    inputs=dict(provider=choice.provider,model=choice.model,attempt=choice.index+1))
                continue
            try:
                result = self._attempt(purpose,probe,questions,probe_type,decode,context,choice)
            except AttemptFailed as exc:
                failure=exc
                continue
            # Outside the transport retry block: a validation failure in the
            # consumer must not resend private material to another provider.
            self._delivered(indexes)
            return result
        if failure:
            raise failure
        raise Halt("所有已选模型的窗口均不足，未发送材料。请调整模型或分批。")

    def _delivered(self, indexes):
        pending = tuple(i for i in indexes if i not in self._delivered_observations)
        if pending and callable(self.on_observations_delivered):
            self.on_observations_delivered(pending)
            self._delivered_observations.update(pending)

    def _attempt(self,purpose,probe,questions,probe_type,decode,context,choice):
        self.guard()
        if self.calls >= self.budget["calls"]:
            raise Halt("本批达到模型调用上限，未完成部分可重新核对后继续。")
        native = self.native if probe is None else None
        tools = (native.tools[-1:] if self.finish_only else native.tools) if native else None
        if isinstance(self.llm, native_tools.Pinned) and self.llm.room(context, tools) == 0:
            raise Halt("当前请求超过模型上下文窗口，未发送，请缩小材料范围。")
        self.checkpoint(purpose, f"本次任务第 {self.usage['calls'] + 1} 次模型调用")
        self.calls += 1
        self.usage["calls"] += 1
        meta = dict(
            call=self.usage["calls"],
            batch_call=self.calls,
            messages=len(context),
            input_chars=sum(len(m["content"]) for m in context),
            model=choice.model if choice else MODEL,
            calls_left=self.budget["calls"] - self.calls,
        )
        if questions is not None:
            meta[probe_type] = questions
        meta.update(
            batch_tokens_left=self.budget["tokens"] - self.spent if self.budget.get("tokens") else None,
            task_tokens_left=self.budget["total_tokens"] - self.usage["tokens"] if self.budget.get("total_tokens") else None,
            provider=choice.provider if choice else "studio-govern",
            previous_steps=len(self.turns) if probe is None else 0,
            compacted=self.compacted if probe is None else 0,
        )
        if choice:
            meta.update(attempt=choice.index+1,stage=choice.task,timeout_s=choice.timeout)
        if native:
            meta.update(protocol="tool_calls", functions=len(tools))
        envelope = None
        with self.trace.running("model", purpose, inputs=meta) as event:
            try:
                if native:
                    envelope = reply = self.llm.plan(context, tools, self.budget["seconds"] - (time.monotonic() - self.started))
                elif choice:
                    reply=self.llm.complete(choice,context,self.budget["seconds"]-(time.monotonic()-self.started))
                    if hasattr(self.llm, "take_display"):
                        envelope = self.llm.take_display()
                elif isinstance(self.llm, native_tools.Pinned) and not self.llm.plain:
                    reply, envelope = self.llm.text(context)
                else:
                    reply = self.llm(context)
            except Exception as exc:
                self.usage["unknown_calls"] = self.usage.get("unknown_calls", 0) + 1
                if native and isinstance(exc, native_tools.Transient):
                    raise
                if isinstance(self.llm, native_tools.Pinned) and isinstance(exc, Problem):
                    raise Halt(str(exc)) from exc
                raise AttemptFailed(
                    "模型请求未完成，请检查服务与连接。已记录尝试次数，实际用量未知。"
                ) from exc
            if not isinstance(reply, dict):
                self.usage["unknown_calls"] = self.usage.get("unknown_calls", 0) + 1
                raise Halt("模型没有返回可读内容。")
            text = reply.get("content") if isinstance(reply.get("content"), str) else ""
            if native:
                text = native.decode(reply, tools)
            raw = reply.get("usage")
            used = activity.token_usage(
                raw if isinstance(raw, dict) else {}, [*context, tools] if native else context,
                str(reply.get("choices", [])) if native else text
            )
            self.usage["tokens"] += used["total"]
            self.spent += used["total"]
            if native:
                self.last_input = used["input"] or used["total"]
            event.header["usage"] = used
            event.body["input"]["batch_tokens_used_before"] = self.spent - used["total"]
            if not text and not native:
                raise Halt("模型没有返回可读内容。")
            if used["estimated"]:
                self.usage["estimated"] = True
            self.checkpoint("收到模型结果", f"本次使用约 {used['total']} token。")
            remaining = self._remaining()
            if remaining is not None and remaining < 0:
                raise Halt("模型返回时已超出任务累计用量上限，未采用本次结果。")
            if time.monotonic() - self.started >= self.budget["seconds"]:
                raise Halt("本次模型返回已超时，本批未完成。")
            if len(text) > agent.HARD_MAX_ARGUMENT_CHARS:
                raise Halt("模型输出过长，请减少单次操作的内容。")
            if decode is not None:
                invalid = {"error": "invalid_selection"}
                problem = "模型结果未通过校验，未评分。"
                try:
                    result = decode(text)
                except InvalidReview as issue:
                    invalid.update(code=issue.code, detail=str(issue))
                    problem = str(issue) + "。未采用该次结果。"
                    result = None
                except ValueError:
                    result = None
                event.result(
                    (
                        (
                            {
                                "daily": "已核对单日陈述与引文",
                                "daily_verify": "已核对更正、归属与时效",
                                "source": "已核对原话与知识原句",
                                "view_audit": "已独立核对分类样本",
                                "series": "已核对连续原帖与目录缺项",
                                "screen": "已按原话判断长期价值",
                                "origin": "已核对长期保存依据",
                                "topic_survey": "已归纳本组的候选主题",
                                "archive_review": "已逐项核对归档请求",
                                "topic_plan": "已根据内容归纳主题",
                                "topic_guidance": "已对照建议核对主题边界",
                                "topic_assign": "已核对本组归属和引用",
                                "topic_check": "已独立检查本组材料",
                            }.get(probe_type, "已按语境核对候选")
                        )
                        if result
                        else problem
                    ),
                    result or invalid,
                    usage=used,
                    status="ok" if result else "error",
                )
            elif probe is not None:
                try:
                    decoded = _decode(text)
                    answer = (
                        decoded["matches"]
                        if isinstance(decoded, dict) and set(decoded) == {"matches"}
                        else None
                    )
                except (ValueError, AttributeError, RecursionError):
                    answer = None
                if (
                    not isinstance(answer, list)
                    or len(answer) != len(questions["questions"])
                    or not all(type(x) is bool for x in answer)
                ):
                    answer = None
                event.result(
                    (
                        {
                            "whole": "已按完整原文核对问法",
                            "support": "已检查入选证据",
                            "daily_verify": "已独立核对本人陈述及更正",
                        }.get(probe_type, "已检查分类正反例")
                    )
                    if answer
                    else "返回格式不符，未能评分。",
                    {"matches": answer},
                    usage=used,
                    status="ok" if answer else "error",
                )
                result = answer
            else:
                action, code, intent = self._parse_plan(text)
                self._planning_steps += 1
                if native and not text:
                    code = "invalid_function"
                    self.action_issue = native.issue
                if self.finish_only and (not action or action["kind"] != "done"):
                    action, code, intent = None, "finish_required", ""
                    self.action_issue = "收尾阶段只接受核对结论，本次请求未执行。"
                if action:
                    summary = action.get("summary") or (
                        "请求调用 " + action.get("tool", "")
                    )
                    if self._read_queue:
                        count = 1 + len(self._read_queue)
                        event.header["requested_reads"] = count
                        summary = f"按顺序核对 {count} 项只读查询"
                    event.result(summary, action, usage=used, intent=intent)
                else:
                    event.result(
                        self.action_issue,
                        {"code": code, "chars": len(text)},
                        usage=used,
                        status="error",
                    )
                result = action, code, intent
        # The model step has been saved. Never add display metadata to its durable header or body.
        if envelope is not None and self.trace.notes is not None:
            self.trace.notes.save(event.header, envelope)
        return result
