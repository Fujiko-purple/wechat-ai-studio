"""Public, scoped execution history. The provider envelope, secrets and private reasoning stay out."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import re
import time

from ..core import events
from ..storage.schema_world import utc_now_iso
from .manifest import Problem
from .workspace import Stopped, dumps

_PRIVATE = re.compile(
    r"password|passwd|secret|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"cookie|credential|reasoning|thinking|thought|system[_-]?prompt|^token$|^prompt$",
    re.I,
)
_SECRET = re.compile(
    r"(?i)\b(?:sk-[\w.-]{6,}|Bearer\s+[\w./+=-]+|(?:api[_-]?key|password|secret|authorization|"
    r"access[_-]?token|cookie)\s*[:=]\s*[^\s,;]+)"
)
_THOUGHT = re.compile(r"(?is)<(?:think|thinking|reasoning)\b[^>]*>.*?(?:</(?:think|thinking|reasoning)>|$)")
_MAX_DETAIL = 32_000
_MASK = "【已隐藏】"


def safe_text(value):
    secret = os.environ.get("STUDIO_EVAL_KEY")
    text = str(value)
    if secret and len(secret) >= 6:
        text = text.replace(secret, _MASK)
    return _THOUGHT.sub(_MASK, _SECRET.sub(_MASK, text))


def public(value, depth=0):
    if depth > 14:
        return _MASK
    if isinstance(value, dict):
        return {
            safe_text(k): _MASK if _PRIVATE.search(str(k)) else public(v, depth + 1) for k, v in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [public(v, depth + 1) for v in value]
    if isinstance(value, str):
        return safe_text(value)
    return value


def _bounded(value):
    data = public(value)
    text = dumps(data)
    if len(text) <= _MAX_DETAIL:
        return data, False
    return {"preview": text[:_MAX_DETAIL], "omitted_chars": len(text) - _MAX_DETAIL}, True


def token_usage(usage, context, output):
    def count(key):
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else 0

    sent = count("prompt_tokens")
    received = count("completion_tokens")
    total = max(count("total_tokens"), sent + received)
    return dict(
        input=sent, output=received, total=total or len(dumps(context)) + len(output), estimated=not total
    )


def _subject(inputs):
    """Only structural locators belong in the always-visible stream, never raw arguments."""
    if not isinstance(inputs, dict):
        return ""
    ids = inputs.get("ids")
    parts = []
    if isinstance(ids, list) and ids and all(type(i) is int and 0 < i < 2**53 for i in ids):
        parts.append("、".join(f"#{i}" for i in ids) if len(ids) <= 3 else f"{len(ids)} 条知识")
    else:
        for key in ("object_id", "id"):
            oid = inputs.get(key)
            if type(oid) is int and 0 < oid < 2**53:
                parts.append(f"#{oid}")
                break
    for key, pattern in (("version", "v{}"), ("page", "第 {} 页")):
        value = inputs.get(key)
        if type(value) is int and 0 < value < 2**53:
            parts.append(pattern.format(value))
    return " · ".join(parts)


@dataclass
class Record:
    header: dict
    body: dict
    start: float

    def result(self, summary, output=None, *, usage=None, intent="", status="ok"):
        value, clipped = _bounded(output)
        self.header.update(
            status=status,
            summary=safe_text(summary)[:400],
            usage=usage,
            intent=safe_text(intent or self.header.get("intent", ""))[:180],
            elapsed_ms=round(1000 * (time.monotonic() - self.start)),
        )
        self.body["output"] = value
        self.body["truncated"] |= clipped


def _announce(header, body):
    """Mirror saved progress only. Model inputs, findings and tool arguments stay in the task."""
    kind, status = header["kind"], header["status"]
    running = status == "running"
    failed = status in ("error", "failed")
    origin = {"tool":"管家工具", "model":"管家模型", "checkpoint":"断点恢复"}.get(kind, "知识管家")
    phase = "等待返回" if running else "失败" if failed else "已拒绝" if status=="rejected" else "完成"
    metrics = {"批次":header["batch"] or None, "轮次":header["round"] or None, "步骤":header["seq"]}
    if header["tool"]:
        metrics["工具"] = header["tool"]
    if running and kind == "model":
        inputs = body.get("input")
        if isinstance(inputs, dict):
            metrics.update({"输入字数": inputs.get("input_chars"), "消息": inputs.get("messages"),
                            "模型": inputs.get("model"), "剩余调用": inputs.get("calls_left")})
    if not running:
        metrics["耗时"] = f'{header["elapsed_ms"]} ms'
        usage = header["usage"]
        if isinstance(usage, dict):
            if usage.get("estimated"):
                metrics["估算 tok"] = usage.get("total")
            else:
                metrics.update({"输入 tok":usage.get("input"), "输出 tok":usage.get("output"),
                                "合计 tok":usage.get("total")})
        elif kind == "tool":
            output = body.get("output")
            if isinstance(output, dict) and type(output.get("total")) is int:
                metrics["匹配总数"] = output["total"]
            if isinstance(output, (dict, list)):
                for key in ("found", "items", "rows", "results", "hits", "matches", "samples"):
                    if isinstance(output, dict) and isinstance(output.get(key), list):
                        metrics["结果条数"] = len(output[key])
                        break
                if isinstance(output, list):
                    metrics["结果条数"] = len(output)
    label = header["label"]
    message = label if kind=="finish" else label + " · " + phase
    events.emit(origin, message, metrics=metrics, step=header["seq"],
                level="ERROR" if failed else "INFO" if status in ("running","ok") else "WARNING")


class Activity:
    """Summaries and an individual event body are committed under the worker's current lease."""

    def __init__(self, data, save, *, notes=None):
        self.data, self.save = data, save
        self.notes = notes
        self.batch = self.round = 0

    def _new(self, kind, label, tool, inputs):
        value, clipped = _bounded(inputs)
        header = dict(
            seq=len(self.data["events"]) + 1,
            batch=self.batch,
            round=self.round,
            kind=kind,
            tool=tool,
            label=safe_text(label),
            status="running",
            at=utc_now_iso(),
            elapsed_ms=0,
            summary="",
            intent="",
            usage=None,
            has_detail=True,
        )
        if kind == "model" and isinstance(value, dict):
            header.update({k: value[k] for k in ("model", "provider", "stage", "attempt") if k in value})
        if kind == "tool" and (subject := _subject(value)):
            header["subject"] = subject
        self.data["events"].append(header)
        return Record(header, dict(input=value, output=None, truncated=clipped), time.monotonic())

    def _write(self, record):
        self.save((record.header["seq"], record.body))
        _announce(record.header, record.body)

    def note(self, kind, label, summary, *, inputs=None, output=None, status="ok", references=None):
        record = self._new(kind, label, "", inputs)
        record.result(summary, output, status=status)
        if references:
            # Only the server can resolve these immutable references against world.
            record.body["_refs"] = references
            record.header["has_materials"] = True
        self._write(record)

    @contextmanager
    def running(self, kind, label, *, tool="", inputs=None, intent=""):
        record = self._new(kind, label, tool, inputs)
        record.header["intent"] = safe_text(intent)[:180]
        self._write(record)
        try:
            yield record
        except Stopped:
            raise
        except Exception as exc:
            # Never expose stack traces, raw network errors, malformed completions or request bodies.
            detail = str(exc) if isinstance(exc, Problem) else "阶段未完成，未采用未核验的输出。"
            record.result(
                detail, {"error": detail}, status="error", intent=intent, usage=record.header.get("usage")
            )
            self._write(record)
            raise
        if record.header["status"] == "running":
            record.result("已完成", intent=intent)
        self._write(record)
