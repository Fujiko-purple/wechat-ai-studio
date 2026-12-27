"""Redaction for the local console. Never persist headers or provider envelopes."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re

_HIDDEN = "〔已隐藏〕"
_PRIVATE = re.compile(
    r"<(think|thinking|reasoning|analysis)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S
)
_SENSITIVE = re.compile(
    r"""(?ix)
    (?:\b(?:bearer|basic)\s+[\w./+=~-]{4,})
    |(?:\bsk-[a-z0-9_.-]{6,})
    |(?:(?:["']?)(?:api[_-]?key|x-admin-token|access[_-]?token|refresh[_-]?token|password|passwd|secret|cookie|authorization|private[_-]?key|reasoning[_-]?content|chain[_-]?of[_-]?thought)(?:["']?)\s*[:=]\s*
       (?:(?:bearer|basic)\s+[\w./+=~-]+|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;]+))
    |(?:data:(?:image|audio|video)/[a-z0-9.+-]+;base64,[a-z0-9+/=]+)
    |(?:https?://[^/\s:@]+:[^/\s@]+@)
    """
)


def credentials(cfg=None):
    """Never serialize the returned values. Catch exact non-standard local gateway keys as well."""
    values = {os.environ.get("STUDIO_EVAL_KEY", "")}
    if cfg is not None and hasattr(cfg, "get"):
        values.add(
            cfg.get("admin.access_token", "")
            if isinstance(cfg.get("admin.access_token", ""), str)
            else ""
        )
        entries = cfg.get("llm.providers", []) or []
        if isinstance(cfg, Mapping):
            entries = (
                (cfg.get("llm") or {}).get("providers", [])
                if isinstance(cfg.get("llm"), Mapping)
                else []
            )
        if isinstance(entries, (list, tuple)):
            for entry in entries:
                if isinstance(entry, Mapping):
                    if isinstance(entry.get("api_key"), str):
                        values.add(entry["api_key"])
                    if isinstance(entry.get("api_key_env"), str):
                        values.add(os.environ.get(entry["api_key_env"], ""))
    return tuple(sorted((v for v in values if len(v) >= 6), key=len, reverse=True))


def public_text(text, secrets=()):
    raw = str(text or "")
    for value in secrets:
        if value:
            raw = raw.replace(value, _HIDDEN)
    return _SENSITIVE.sub(_HIDDEN, _PRIVATE.sub(_HIDDEN, raw))


_CONTACTS = re.compile(
    r"(?i)wxid_[a-z0-9.*_-]*|[a-z0-9_-]+@chatroom|https?://[^\s<>\"]+"
    r"|[a-z0-9_.+-]+@[a-z0-9_.-]+\.[a-z]{2,}|(?<!\d)(?:(?:\+?86[- ]?)?1[3-9]\d{9}|\d{17}[\dx])(?!\d)"
)


def redact_contacts(text):
    """Additional minimisation for governance prompts and explicitly selected private examples."""
    return _CONTACTS.sub(_HIDDEN,text)
