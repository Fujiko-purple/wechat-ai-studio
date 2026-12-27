"""Fixed, redacted and scope-checked model transport shared by isolated Studio experiments."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import json

from ..core.logging import credentials, public_text
from ..llm.providers import build_payload
from ..storage import db
from . import discovery, manifest, workspace

MODEL = manifest.MODEL
ENDPOINT = "http://127.0.0.1:7863/v1"
PERSONA = "你是这个群的聊天助手。按收到的语境自然简短地回答当前发言者，分清原文与推测，证据不足时直说。"


class Refused(Exception):
    """Messages contain no source text, paths or identifiers."""


def clean(text, private, shot):
    text = public_text(text, private)
    for raw in (shot.room_key, shot.owner_key):
        if raw and len(raw) >= 6:
            text = text.replace(raw, "〔已隐藏〕")
    return discovery._clean(text)


class Loopback:
    """Keep the request target, purpose and text-only payload fixed even under a bad local config."""

    def __init__(self, client, shot, original, *, expected_binding=None, recheck=None):
        self.recheck = recheck
        self.client, self.shot, self.original = client, shot, original
        self.private = credentials(original)
        self.calls = []
        with closing(db.connect(shot.cfg.path("paths.world_db"), readonly=True)) as w:
            self.bucket = workspace.binding(w, shot.scope)
            if expected_binding is not None and self.bucket != expected_binding:
                raise Refused("预览时的账号或群绑定已变化。")

    def complete(self, request):
        if (
            request.spec.model_id != MODEL
            or request.spec.base_url != ENDPOINT
            or request.purpose not in ("router", "reply", "curator")
            or request.images
            or request.spec.api_key_env != "STUDIO_EVAL_KEY"
            or request.spec.api_key
        ):
            raise Refused("仅允许指定的纯文本本机模型与测试步骤。")
        scope = self.shot.scope
        with closing(
            db.connect(self.original.path("paths.world_db"), readonly=True)
        ) as w:
            w.execute("BEGIN")
            latest = manifest.authorize(w, scope.account_scope_id, scope.group_scope_id)
            if latest != scope or workspace.binding(w, latest) != self.bucket:
                raise Refused("运行中范围已变化，停止。")
            if self.recheck:
                self.recheck(w)

        def mask(message):
            if set(message) - {"role", "content"} or not isinstance(
                message["content"], str
            ):
                raise Refused("拒绝非文本材料。")
            return dict(
                message, content=clean(message["content"], self.private, self.shot)
            )

        locked = replace(request, messages=tuple(map(mask, request.messages)))
        payload = build_payload(locked)
        if (set(payload) | set(request.extra) | set(request.spec.extra)) & {
            "tools",
            "functions",
            "tool_choice",
            "function_call",
        }:
            raise Refused("试验不接受工具或发送接口。")
        flat = json.dumps(payload, ensure_ascii=False)
        if (
            any(secret in flat for secret in self.private)
            or "wxid_" in flat.lower()
            or "@chatroom" in flat.lower()
        ):
            raise Refused("请求中仍有未处理的标识，停止。")
        self.calls.append(request.purpose)
        return self.client.complete(locked)
