"""pipeline · 单轮管线（准入 / 编排 / 清洗 / Trace）。

依赖向下：`context`、`search`、`llm`、`access`。不得 import `admin`、`curator`。
"""
from __future__ import annotations

from . import gate, postprocess, trace

__all__ = ["gate", "postprocess", "trace"]
