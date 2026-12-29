"""Read only declared capabilities of the pinned governance gateway."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict

import httpx

from . import native_tools
from .manifest import MODEL, Problem

_TTL = 180
_CACHE = OrderedDict()
_LOCK = threading.Lock()
_LEVELS = ("reasoning_supported_efforts", "supported_reasoning_levels", "supported_reasoning_efforts")
_DEFAULT = ("reasoning_default_effort", "default_reasoning_effort")


def _key(cfg, secret):
    # Keep neither the credential nor any material returned by unrelated models.
    return (getattr(cfg, "base_dir", None), hashlib.sha256(secret.encode()).digest())


def _empty(status):
    return dict(efforts=[], gateway=dict(status=status, can_disable=None, default_effort=None))


def _one(values):
    unique = set(values)
    if len(unique) > 1:
        raise ValueError("conflicting fields")
    return next(iter(unique), None)


def _levels(value):
    if not isinstance(value, list):
        raise ValueError("invalid efforts")
    levels = set()
    for entry in value:
        if isinstance(entry, dict):
            entry = _one(entry[key] for key in ("effort", "value", "level") if key in entry)
        if not isinstance(entry, str) or not entry:
            raise ValueError("invalid effort")
        levels.add(entry)
    return frozenset(levels)


def _flag(value):
    if type(value) is not bool:
        raise ValueError("invalid flag")
    return value


def _reasoning(row):
    records = [row]
    for field in ("capabilities", "metadata"):
        if isinstance(row.get(field), dict):
            records.append(row[field])
    levels = _one(_levels(r[k]) for r in records for k in _LEVELS if k in r)
    default = _one(r[k] for r in records for k in _DEFAULT if k in r and r[k] is not None)
    supported = _one(_flag(r["supports_reasoning"]) for r in records if "supports_reasoning" in r)
    disable = _one(_flag(r["can_disable_thinking"]) for r in records if "can_disable_thinking" in r)
    if default is not None and (not isinstance(default, str) or not default):
        raise ValueError("invalid default")
    if supported is False:
        if levels or disable or default not in (None, "off", "none"):
            raise ValueError("reasoning disabled but levels declared")
        return _empty("unsupported")
    if default in ("none", "off"):
        if disable is False:
            raise ValueError("cannot disable")
        default = "off"
    elif default is not None and levels is not None and default not in levels:
        raise ValueError("default not in levels")
    declared = [
        dict(label="XHigh" if e == "xhigh" else e.title(), value=e)
        for e in native_tools.EFFORTS if e in (levels or ())
    ]
    if default not in (*native_tools.EFFORTS, "off"):
        default = None
    status = "ready" if declared or disable else "undeclared"
    return dict(efforts=declared, gateway=dict(status=status, can_disable=disable, default_effort=default))


def parse(rows):
    """Never infer accepted wire values from a model name or a context size."""
    if not isinstance(rows, list):
        return _empty("undeclared")
    matches = [r for r in rows if isinstance(r, dict) and r.get("id", r.get("model_id")) == MODEL]
    if not matches:
        return _empty("undeclared")
    try:
        if any(row.get("model_id", MODEL) != MODEL for row in matches):
            raise ValueError("conflicting model")
        result = _reasoning(matches[0])
        if any(_reasoning(row) != result for row in matches[1:]):
            raise ValueError("conflicting models")
        return result
    except (TypeError, ValueError):
        return _empty("conflict")


def _read(secret, transport):
    with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=3) as client:
        with client.stream("GET", native_tools.BASE + "/models", headers={"Authorization": "Bearer " + secret}) as res:
            res.raise_for_status()
            content = bytearray()
            for part in res.iter_bytes():
                if len(content) + len(part) > 4 * 1024**2:
                    raise ValueError
                content.extend(part)
            payload = json.loads(content)
            return payload.get("data") if isinstance(payload, dict) else None


def cached(cfg):
    """Opening a page never probes the model service."""
    secret = os.environ.get("STUDIO_EVAL_KEY", "")
    if secret.strip():
        key = _key(cfg, secret)
        with _LOCK:
            entry = _CACHE.get(key)
            if entry:
                until, data = entry
                remaining = int((until - time.monotonic()) * 1000)
                if remaining > 0:
                    return dict(copy.deepcopy(data), ttl_ms=remaining)
                del _CACHE[key]
    return _empty("pending")


def snapshot(cfg, *, simulated=False, transport=None):
    """One explicit read for both limits and reasoning. Never reuse cached permissions here."""
    if simulated:
        return _empty("unavailable")
    secret = os.environ.get("STUDIO_EVAL_KEY", "")
    data, rows = _empty("unavailable"), None
    if secret.strip():
        try:
            rows = _read(secret, transport)
            data = parse(rows)
        except (httpx.HTTPError, ValueError, RecursionError, OSError):
            pass
    configured = [row for row in cfg.get("llm.providers", []) or []
                  if isinstance(row, dict) and str(row.get("base_url", "")).rstrip("/") == native_tools.BASE]
    limits = native_tools._capacity(rows) or native_tools._capacity(configured)
    data.update(limits or dict(window=None, output=None))
    if secret.strip():
        key = _key(cfg, secret)
        with _LOCK:
            _CACHE.pop(key, None)
            if data["gateway"]["status"] in ("ready", "unsupported"):
                _CACHE[key] = (time.monotonic() + _TTL, copy.deepcopy(data))
                if len(_CACHE) > 8:
                    _CACHE.popitem(last=False)
    return data


def validate(data, effort, thinking):
    info = data["gateway"]
    if effort == "default":
        if thinking == "disabled" and info["can_disable"] is False:
            raise Problem("本机设置要求关闭思考，但网关声明不可关闭。请先核对设置。", 409)
        return
    if info["status"] == "ready" and (
        (effort == "off" and info["can_disable"] is True)
        or any(level["value"] == effort for level in data["efforts"])
    ):
        return
    raise Problem("网关未确认所选思考档位。请刷新档位并重新预览，或手动选择默认。", 409)
