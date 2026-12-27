"""Development examples are opt-in outside isolated test/practice environments."""

import posixpath

from fastapi import HTTPException
from fastapi.responses import JSONResponse


ASSETS = frozenset("/static/" + name for name in (
    "turn-example.json", "reply-layout.json", "answer-study.json", "atlas-data.js",
    "reply-layout.js", "answer-study.js", "reply-layout.css",
))


def enabled(cfg):
    value = cfg.get("admin.show_examples")
    if value is not None:
        return value is True
    return cfg.get("app.environment", "local") in ("test", "practice")


def require(cfg):
    if not enabled(cfg):
        raise HTTPException(status_code=404, detail="开发示例未开启。请从回复记录或群聊原题查看当前数据。")


class ExampleAssets:
    """Protect direct asset URLs as well as links rendered in the interface."""
    def __init__(self, app, *, show_examples):
        self.app, self.show_examples = app, show_examples

    async def __call__(self, scope, receive, send):
        path = posixpath.normpath(scope.get("path", "").replace("\\", "/")).casefold()
        if scope["type"] == "http" and not self.show_examples and path in ASSETS:
            return await JSONResponse({"error": "开发示例未开启。"}, status_code=404,
                                      headers={"Cache-Control": "no-store"})(scope, receive, send)
        return await self.app(scope, receive, send)
