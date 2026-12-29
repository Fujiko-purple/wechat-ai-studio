"""Short-lived display notes from confirmed governance requests. Never journal these."""

from collections import OrderedDict
import re
from threading import Lock, Timer
from time import monotonic

from ..core.logging import credentials, public_text, redact_contacts

TTL = 600
LIMIT = 128
CHARS = 4_000
_entries = OrderedDict()
_lock = Lock()
_timer = None


def _trim(now):
    while _entries and next(iter(_entries.values()))[0] <= now:
        _entries.popitem(last=False)


def _schedule():
    """One daemon timer releases expired text even when the UI stops polling."""
    global _timer
    if _entries and _timer is None:
        _timer = Timer(max(0.01, next(iter(_entries.values()))[0] - monotonic()), _expire)
        _timer.daemon = True
        try:
            _timer.start()
        except RuntimeError:
            _timer = None
            _entries.clear()


def _expire():
    global _timer
    with _lock:
        _timer = None
        _trim(monotonic())
        _schedule()


def _note(envelope, cfg):
    """Only consume explicit assistant metadata. No parsing of content or function arguments."""
    choices = envelope.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return
    message = choices[0].get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return
    for key in ("reasoning_summary", "reasoning_content"):
        text = message.get(key)
        if not isinstance(text, str) or not text.strip():
            continue
        # Redact before shortening, so a boundary cannot expose part of a key or address.
        if len(text) > 64_000:
            return
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", "", text)
        text = public_text(text, credentials(cfg))
        text = re.sub(r"[a-zA-Z0-9_./+@=:~-]{64,}", "〔已隐藏〕", text)
        text = redact_contacts(text).strip()
        suffix = "…〔已截断〕"
        return text if len(text) <= CHARS else text[:CHARS - len(suffix)] + suffix


class Window:
    def __init__(self, service, bucket, job):
        self.cfg = service.cfg
        # The binding includes numeric scopes plus account, subject and group identities.
        # A replaced database must not inherit the old file's window.
        try:
            stat = service.world_path.stat()
            self.key = (stat.st_dev, stat.st_ino, bucket, job) if stat.st_ino else None
        except OSError:
            self.key = None

    def _key(self, event):
        if (self.key and event.get("kind") == "model" and event.get("status") == "ok"
                and isinstance(event.get("provider"), str) and isinstance(event.get("model"), str)
                and type(event.get("seq")) is int and isinstance(event.get("at"), str)):
            return (*self.key, event["seq"], event["at"], event["provider"], event["model"])

    def save(self, event, envelope):
        key = self._key(event)
        if not key or not (text := _note(envelope, self.cfg)):
            return
        with _lock:
            now = monotonic()
            _trim(now)
            _entries[key] = (now + TTL, text)
            _entries.move_to_end(key)
            if len(_entries) > LIMIT:
                _entries.popitem(last=False)
            _schedule()

    def include(self, events):
        """Create response-only headers. Call after successful authorization and journal lookup."""
        with _lock:
            now = monotonic()
            _trim(now)
            result = []
            for event in events:
                expiry, text = _entries.get(self._key(event), (0, ""))
                ms = int((expiry - now) * 1000)
                if text and ms > 0:
                    event = dict(event, thought=text, thought_ttl_ms=ms)
                result.append(event)
            return result
