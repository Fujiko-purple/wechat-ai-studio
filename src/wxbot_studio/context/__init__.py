"""context · 上下文层（L0 预热 / L1 路由 / L3 编译）。

依赖只向下：`storage`、`ontology`、`search`、`llm`。不得 import `pipeline`、`admin`。
"""
from __future__ import annotations

from . import compiler, grounding, packet, router

__all__ = ["compiler", "grounding", "packet", "router"]
