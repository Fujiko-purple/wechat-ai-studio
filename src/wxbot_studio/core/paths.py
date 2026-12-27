"""core.paths · 路径解析。

状态：M0 实现（仓库自包含路径）。

职责：
- 解析 data/ models/ stickers/ logs/ config/ 的绝对路径，保证仓库自包含

不做：
- 不让业务模块自行拼接路径字符串

契约：母文档 §4.1、§19
"""
from __future__ import annotations

import os
from pathlib import Path

#: 用于识别仓库根的标记文件（任一存在即可）。
_MARKERS = ("pyproject.toml", "AGENTS.md")

#: 覆盖仓库根的环境变量；测试与部署用得上。
ROOT_ENV = "WXBOT_STUDIO_HOME"


def repo_root() -> Path:
    """仓库根目录。

    优先级：``WXBOT_STUDIO_HOME`` > 向上查找标记文件 > 包目录上溯。
    找不到标记文件也不报错——测试在临时目录里跑时必须能落地。
    """
    override = os.environ.get(ROOT_ENV)
    if override:
        return Path(override).expanduser().resolve()

    here = Path(__file__).resolve()
    for parent in here.parents:
        if any((parent / m).exists() for m in _MARKERS):
            return parent
    return here.parents[3]


def resolve(path_like: str | os.PathLike[str], *, base: Path | None = None) -> Path:
    """把配置里的相对路径解析成绝对路径；已被绝对化的原样归一化。"""
    p = Path(path_like).expanduser()
    if p.is_absolute():
        return p.resolve()
    return ((base or repo_root()) / p).resolve()


def ensure_dir(path_like: str | os.PathLike[str], *, base: Path | None = None) -> Path:
    """解析并创建目录（幂等）。"""
    p = resolve(path_like, base=base)
    p.mkdir(parents=True, exist_ok=True)
    return p


def data_dir(sub: str | None = None, *, base: Path | None = None) -> Path:
    """``<repo>/data`` 或其子目录。"""
    root = resolve("data", base=base)
    return root / sub if sub else root
