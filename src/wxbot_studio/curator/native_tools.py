"""Native governance requests. The investigation loop dispatches one checked action at a time."""

from __future__ import annotations

import json
import os
import re

import httpx

from . import activity, model_routes
from .manifest import MODEL, Problem
from .workspace import dumps

BASE = "http://127.0.0.1:7863/v1"
FINISH = "调用 finish，summary 用中文写约 300 至 500 字，最多 1200 字。逐项给结论、依据和缺口。不要另写正文。"
GUIDE = (
    "本轮采用函数调用。资料中涉及的 JSON 示例只解释操作字段。"
    "每轮只调用一个函数，等真实回执后再决定下一步。不要输出思维过程、正文或模拟回执。"
    "同名函数直接填写参数，其他操作用 govern 的 tool 和 arguments。purpose 只写简短的公开目标。"
    "一次查多个名称优先用 catalog 的 any 一起查，再用 inspect_many 核对编号。"
    "只需核对时，查到任务指明的对象并读过条目后即可报告，避免为相同目的反复浏览。"
    "没有执行的步骤不要声称执行。不得声称已经写入、批准或发布。信息足够后" + FINISH
)
_TEXT = {"type": "string"}
_ID = {"type": "integer", "minimum": 1}
_TERMS = {"type": "array", "items": _TEXT, "maxItems": 8}
_READ = {
    "catalog": ("按关键词或分类查目录，any 表示匹配任一关键词。", {
        **dict.fromkeys(("any", "all", "none", "domains", "categories", "kinds"), _TERMS),
        "query": _TEXT, "sample": {"type": "boolean"}, "page": _ID,
        "cursor": {**_TEXT, "description": "仅同条件翻页时原样传上次 next_cursor。换关键词时必须省略。"},
        "limit": {**_ID, "maximum": 16},
        "source": {**_TEXT, "enum": ["direct", "indirect", "missing"]},
    }, []),
    "inspect_many": ("按目录编号批量核对条目。",
                     {"ids": {"type": "array", "items": _ID, "minItems": 1, "maxItems": 8}}, ["ids"]),
    "find": ("按名称查找已有知识。", {"query": _TEXT}, ["query"]),
    "inspect": ("核对单条知识的内容和版本。", {"id": _ID}, ["id"]),
    "list_views": ("列出已启用视图，查分类草案无需此步骤。", {"query": _TEXT, "page": _ID}, []),
}
MAX_READS = 4
_DIRECTORIES = {
    "read_classifications": {"class_id": _ID, "include_retired": {"type": "boolean"}},
    "read_field_templates": {"template_id": _ID, "include_retired": {"type": "boolean"}},
    "read_records": {"record_id": _ID, "template_id": _ID},
}
_READ_HINT = {
    "find": '用 query 填名称字符串，如 {"query":"关键词"}。',
    "inspect": '只用 id 填一个已查到的数字编号，多项改用 inspect_many。',
    "inspect_many": '用 ids 填 1 到 8 个不同的数字编号，如 {"ids":[1,2]}。',
    "catalog": "多词用 any 或 all 数组。类型、领域和分类分别用 kinds、domains、categories 数组。",
    "list_views": "只接受可选的 query 文本和 page 正整数页码。",
}


def _valid_field(value, schema):
    kind = schema["type"]
    if kind == "string":
        return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])
    if kind == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema.get("maximum", 2**53 - 1)
    if kind == "boolean":
        return type(value) is bool
    return (kind == "array" and isinstance(value, list)
            and schema.get("minItems", 0) <= len(value) <= schema["maxItems"]
            and all(_valid_field(item, schema["items"]) for item in value))


def group_issue(action, allowed):
    """Closed subset for both protocols. Business validation remains in the investigation loop."""
    name = action.get("tool")
    if name not in allowed or name not in _READ and name not in _DIRECTORIES:
        return "仅本批允许的独立目录查询和知识核对可以成组。其他操作与结束请求须单独提交。"
    args = action["arguments"]
    if name in _READ:
        _, schema, required = _READ[name]
    else:
        schema = dict(_DIRECTORIES[name], offset={"type": "integer", "minimum": 0},
                      limit={**_ID, "maximum": 50})
        required = ()
    if not set(required) <= args.keys() or any(
            k not in schema or not _valid_field(v, schema[k]) for k, v in args.items()):
        return _READ_HINT.get(name, "只填写相应目录的数字编号与可选分页参数，不要添加账号、群或范围。")
    return ""


def _function(name, description, fields, required):
    params = dict(type="object", properties=fields, required=required, additionalProperties=False)
    return dict(type="function", function=dict(name=name, description=description, parameters=params))


def _schema(allowed):
    options = []
    for name, (label, fields, keys) in _READ.items():
        if name in allowed:
            options.append(_function(name, label, {**fields, "purpose": _TEXT}, keys))
    other = sorted(set(allowed) - _READ.keys())
    if other:
        options.append(_function("govern", "执行本批允许的其他操作，字段按操作约定填写。", {
            "tool": {**_TEXT, "enum": other}, "arguments": {"type": "object"}, "purpose": _TEXT,
        }, ["tool", "arguments"]))
    options.append(_function("finish", "结束并报告已核对的结果和缺口。",
                             {"summary": {**_TEXT, "minLength": 1, "maxLength": 1200}}, ["summary"]))
    return options


def _capacity(rows):
    if not isinstance(rows, list):
        return None
    caps = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("id", row.get("model_id")) != MODEL:
            continue
        window = row.get("context_length", row.get("context_window"))
        output = row.get("max_output_tokens")
        if type(window) is int and type(output) is int and 0 < output < window:
            caps.add((window, output))
    if len(caps) == 1:
        window, output = caps.pop()
        return dict(window=window, output=output)


def limits(cfg, *, transport=None):
    """Query only the pinned gateway. Never send group material or use a discovered URL."""
    key = os.environ.get("STUDIO_EVAL_KEY")
    if key:
        try:
            with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=3) as client:
                with client.stream("GET", BASE + "/models", headers={"Authorization": "Bearer " + key}) as res:
                    res.raise_for_status()
                    content = bytearray()
                    for part in res.iter_bytes():
                        if len(content) + len(part) > 4 * 1024**2:
                            raise ValueError
                        content.extend(part)
                    payload = json.loads(content)
                    cap = _capacity(payload.get("data") if isinstance(payload, dict) else None)
                    if cap:
                        return cap
        except (httpx.HTTPError, ValueError, RecursionError, OSError):
            pass
    configured = [row for row in cfg.get("llm.providers", []) or []
                  if isinstance(row, dict) and str(row.get("base_url", "")).rstrip("/") == BASE]
    return _capacity(configured) or dict(window=None, output=None)


class Transient(Problem):
    """Nothing has been dispatched to a local tool."""

    def __init__(self, delay=0.5, status=None, *, reason=None):
        self.delay = delay
        self.reason = reason or (f"HTTP {status}" if status else "连接中断或超时")
        super().__init__(f"模型服务暂时不可用（{self.reason}），本次未执行工具。")


EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Pinned:
    def __init__(self, plain, client, budget=None, *, thinking="default", effort="default"):
        self.plain = plain
        self.client = client
        if thinking not in ("default", "disabled"):
            raise Problem("curator.gateway_thinking 仅支持 default 或 disabled。")
        if effort not in ("default", "off", *EFFORTS):
            raise Problem("请选择当前模型可用的思考档位。")
        self.effort = effort
        self.disable_thinking = effort == "off" or (effort == "default" and thinking == "disabled")
        self.window = (budget or {}).get("window")
        self.output = (budget or {}).get("output")

    def __call__(self, messages):
        if self.plain:
            return self.plain(messages)
        return self.text(messages)[0]

    def text(self, messages):
        """Keep the raw envelope separate from the validated response passed to callers."""
        reply = self.plan(messages, None, 60)
        choice, = reply["choices"]
        if (choice.get("finish_reason") != "stop" or choice["message"].get("tool_calls")
                or choice["message"].get("function_call")):
            raise ValueError("invalid text completion")
        return dict(content=choice["message"]["content"], usage=reply.get("usage")), reply

    def room(self, messages, tools):
        if not (self.window and self.output):
            return None
        inputs = [*messages, {"content": dumps(tools)}] if tools else messages
        return model_routes.request_output(self.window, self.output, inputs)

    def plan(self, messages, tools, seconds):
        key = os.environ["STUDIO_EVAL_KEY"]
        if not key.strip():
            raise ValueError("missing local authorization")
        body = dict(model=MODEL, messages=messages, temperature=0, stream=False)
        if self.disable_thinking:
            body["thinking"] = {"type": "disabled"}
        elif self.effort != "default":
            body.update(thinking={"type": "enabled"}, reasoning_effort=self.effort)
        if tools:
            body.update(tools=tools, tool_choice="required", parallel_tool_calls=False)
        else:
            body["response_format"] = {"type": "json_object"}
        room = self.room(messages, tools)
        if room is not None:
            if not room:
                raise Problem("当前请求超过模型上下文窗口，未发送，请缩小材料范围。")
            body["max_tokens"] = room
        try:
            response = self.client.post(
                BASE + "/chat/completions", json=body, headers={"Authorization": "Bearer " + key},
                timeout=max(0.01, min(60, seconds)), follow_redirects=False,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            raise Transient() from exc
        if response.status_code == 503:
            # This gateway fault requires operator action, not more planning attempts.
            try:
                unavailable = response.json()["error"]["code"] == "no_healthy_account"
            except (ValueError, TypeError, KeyError, RecursionError):
                unavailable = False
            if unavailable:
                raise Problem("本机模型服务暂无可用账号（HTTP 503）。请检查账号状态后再继续。")
        if response.status_code in (408, 429, 500, 502, 503, 504):
            delay = response.headers.get("Retry-After", "")
            if not delay or (delay.isascii() and delay.isdigit() and len(delay) <= 2 and int(delay) <= 5):
                raise Transient(max(0.5, float(delay or 0)), response.status_code)
            raise Problem(f"模型服务暂不可用（HTTP {response.status_code}），请稍后再试。")
        if response.status_code in (401, 403):
            raise Problem("本机模型服务拒绝授权，请检查凭据。")
        # Some gateways require echoing the previous reasoning when using tools.
        # Do not replay it. Use the driver's single budgeted retry, with the same
        # validated tool exchange, only for an explicit protocol rejection.
        if (response.status_code in (400, 422) and tools and not self.disable_thinking
                and any(m.get("role") == "tool" for m in messages)):
            try:
                message = response.json()["error"]["message"]
            except (KeyError, ValueError, TypeError, RecursionError):
                message = None
            if isinstance(message, str):
                message = message[:2048].lower()
                if "reasoning_content" in message and re.search(
                    r"required|missing|must (?:be |include)|pass(?:ed)? back|not present|缺少|缺失|必须|需要回传", message
                ):
                    self.disable_thinking = True
                    raise Transient(delay=0, reason="本机模型要求回传思考内容，改用关闭思考的兼容模式")
        response.raise_for_status()
        return response.json()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys")
    return result


class Protocol:
    """Only keep identifiers and function names in memory. Rebuild args from accepted actions."""

    def __init__(self, allowed):
        self.allowed = frozenset(allowed)
        self.tools = _schema(allowed)
        self.pending = None
        self.group = ()
        self.pairs = {}

    def _decode_one(self, call, tools, content, *, single):
        self.issue = "函数需要有效的调用编号、名称和 JSON 参数。请按当前函数清单重新请求。"
        ref, fn = call["id"], call["function"]
        if (call["type"] != "function" or not re.fullmatch(r"[\w.-]{1,128}", ref, re.ASCII)
                or activity.safe_text(ref) != ref):
            raise ValueError
        name = fn["name"]
        # Some gateways return an introductory sentence with a read. Never use it as an action.
        if name not in _READ and content not in (None, ""):
            self.issue = "不要同时输出正文和工具。公开目标只放在 purpose，结论只用 finish。"
            raise ValueError
        self.issue = "函数未在本轮开放。请使用当前清单中的名称和参数。"
        schema = next(t["function"]["parameters"] for t in tools if t["function"]["name"] == name)
        if single:
            self.pending = (ref, name)
        self.issue = _READ_HINT.get(name, (
            "结束时仅用 summary 填简短的中文结论。" if name == "finish" else
            "govern 仅接收 tool、arguments 和可选 purpose。目录与单条核对请直接调用同名函数。"
        ))
        if not isinstance(fn["arguments"], str):
            raise ValueError
        fields = json.loads(fn["arguments"], object_pairs_hook=_unique)
        if (not isinstance(fields, dict) or fields.keys() - schema["properties"].keys()
                or not set(schema["required"]) <= fields.keys()):
            raise ValueError
        if name == "finish":
            action = dict(done=True, **fields)
        elif name == "govern":
            if (fields["tool"] not in schema["properties"]["tool"]["enum"]
                    or not isinstance(fields["arguments"], dict)):
                raise ValueError
            action = fields
        else:
            action = dict(tool=name, purpose=fields.pop("purpose", ""), arguments=fields)
        return (ref, name), action

    def decode(self, response, tools):
        self.pending = None
        self.group = ()
        self.issue = "函数请求格式不完整，请按当前清单调用一个函数。"
        try:
            choices = response["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError
            choice = choices[0]
            message = choice["message"]
            calls = message.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                self.issue = "没有收到函数调用。结束时也须调用 finish，不要另写答复。"
                return ""
            if len(calls) > MAX_READS:
                self.issue = "本轮均未执行。一次最多四项独立只读查询，多个知识编号优先用 inspect_many。"
                return ""
            if message.get("function_call") or message.get("role") != "assistant":
                return ""
            if choice.get("finish_reason") != "tool_calls":
                self.issue = "调用未完整结束。请减少参数或缩短结论，再提交一个完整函数。"
                return ""
            pairs, actions = [], []
            for call in calls:
                pair, action = self._decode_one(call, tools, message.get("content"), single=len(calls) == 1)
                if len(calls) > 1 and (issue := group_issue(action, self.allowed)):
                    self.issue = f"整组未执行。第 {len(actions) + 1} 项：" + issue
                    return ""
                pairs.append(pair)
                actions.append(action)
            if len({ref for ref, name in pairs}) != len(pairs):
                self.issue = "同一响应的调用编号重复，均未执行。请重新提交一项查询。"
                return ""
            text = dumps(actions[0] if len(actions) == 1 else actions)
            text.encode("utf-8")
            if len(pairs) > 1:
                self.group = tuple(pairs)
            return text
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError, StopIteration):
            return ""

    def pair(self, index):
        if self.pending:
            self.pairs[index] = self.pending
            self.pending = None

    def exchange(self, index, request, result):
        ref, name = self.pairs[index]
        args = json.loads(request) if request else {}
        if name in _READ:
            args = args.get("arguments", {})
        call = dict(id=ref, type="function", function=dict(name=name, arguments=dumps(args)))
        return [dict(role="assistant", content="", tool_calls=[call]),
                dict(role="tool", tool_call_id=ref, content=result["content"])]
