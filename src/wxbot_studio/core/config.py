"""core.config · 配置加载与启动校验。

状态：M0 实现（分层加载 + 回归守卫 + 启动校验）。

职责：
- 加载 config.example.yaml 的同构配置与本地覆盖（config/config.local.yaml）
- 展开 ${ENV} / ${ENV:-默认值}，让密钥不进仓库
- 启动时校验模型能力、关键阈值、路径配置
- **回归守卫**：已废除的预算类键一旦写回配置就判错（ADR-002 §9、全部模型多模态）

不做：
- 不从模型名称推断能力（§11.1）
- 不在这里读写数据库或探测端口（那是 tools/ 与 admin 的事）

契约：母文档 §22、§11.1；ADR-002 §9
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

import yaml

from .paths import repo_root, resolve

#: 加载顺序：出厂基线 -> 本地覆盖（未跟踪）-> 显式指定文件。
EXAMPLE_NAME = "config/config.example.yaml"
LOCAL_NAME = "config/config.local.yaml"

#: 已被 owner 决策删除的配置键。出现即视为回归，validate() 直接判错。
#: 依据：ADR-002 §9（主回复不设输入预算）、2026-12-10「图片只控张数」、
#:       contracts/llm-provider.md §0（全部模型默认多模态）。
FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "context.target_min_tokens",
        "context.target_max_tokens",
        "context.simple_chat_tokens",
        "context.text_budget_tokens",
        "context.image_budget_tokens",
        "context.image_token_estimate",
        "context.provider_overhead",
        "context.safety_reserve",
        "context.tokenizer_id",
        "router.tokenizer_id",
        "router.min_input_tokens",
        "llm.supports_vision",
        "llm.providers.supports_vision",
    }
)

#: 键名包含这些片段的同样判错（防止换个前缀又写回来）。
FORBIDDEN_KEY_FRAGMENTS: tuple[str, ...] = ("supports_vision", "_share")

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_MISSING = object()


class ConfigError(RuntimeError):
    """配置缺失、非法，或携带已废除的键。"""


def _expand(value: Any) -> Any:
    """递归展开 ${VAR} 与 ${VAR:-默认值}。"""
    if isinstance(value, str):
        def _sub(m: "re.Match[str]") -> str:
            var, default = m.group(1), m.group(2)
            got = os.environ.get(var)
            if got is not None:
                return got
            return default if default is not None else ""

        return _ENV_PATTERN.sub(_sub, value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """字典深度合并：override 覆盖 base；两侧都是 mapping 时递归，其它类型整体替换。"""
    out: dict[str, Any] = dict(base)
    for key, val in override.items():
        old = out.get(key)
        if isinstance(old, Mapping) and isinstance(val, Mapping):
            out[key] = deep_merge(old, val)
        else:
            out[key] = val
    return out


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 环境相关
        raise ConfigError(f"读取配置失败：{path}：{exc}") from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}")
    return _expand(data)


def _flatten(data: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    """扁平化成 (点号键, 值)。列表逐项展开成 ``key[i].sub``。"""
    for key, val in data.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(val, Mapping):
            yield from _flatten(val, dotted)
        elif isinstance(val, list):
            for idx, item in enumerate(val):
                item_key = f"{dotted}[{idx}]"
                if isinstance(item, Mapping):
                    yield from _flatten(item, item_key)
                else:
                    yield item_key, item
        else:
            yield dotted, val


@dataclass(frozen=True)
class Config:
    """只读配置视图。取值一律用点号路径，避免到处写 cfg["a"]["b"]。"""

    raw: dict[str, Any]
    sources: tuple[Path, ...] = field(default_factory=tuple)
    base_dir: Path = field(default_factory=repo_root)

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def require(self, dotted: str) -> Any:
        val = self.get(dotted, _MISSING)
        if val is _MISSING or val is None:
            raise ConfigError(f"缺少必需配置项：{dotted}")
        return val

    def section(self, name: str) -> Mapping[str, Any]:
        val = self.get(name, {})
        if not isinstance(val, Mapping):
            raise ConfigError(f"配置节 {name} 必须是映射，实际是 {type(val).__name__}")
        return val

    def path(self, dotted: str, default: str | None = None) -> Path | None:
        """取路径型配置并解析成绝对路径（相对仓库根）。"""
        val = self.get(dotted, default)
        if val in (None, ""):
            return None
        return resolve(str(val), base=self.base_dir)

    def flag(self, dotted: str, default: bool = False) -> bool:
        val = self.get(dotted, default)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in {"1", "true", "yes", "on"}

    def items(self) -> Iterator[tuple[str, Any]]:
        """扁平化的 (点号键, 值)。审计快照与 TurnTrace 用。"""
        return _flatten(self.raw)

    def snapshot(self) -> dict[str, Any]:
        """配置快照（写入 TurnTrace，保证「为什么这么裁」可回放，§22）。"""
        return {"config_version": self.get("app.config_version"), "values": dict(self.items())}

    def __getitem__(self, dotted: str) -> Any:
        val = self.get(dotted, _MISSING)
        if val is _MISSING:
            raise KeyError(dotted)
        return val


def load_config(
    explicit: str | os.PathLike[str] | None = None,
    *,
    base_dir: Path | None = None,
    include_local: bool = True,
) -> Config:
    """按「出厂基线 -> 本地覆盖 -> 显式文件」的顺序加载并合并。"""
    root = Path(base_dir) if base_dir else repo_root()
    sources: list[Path] = []
    merged: dict[str, Any] = {}

    example = root / EXAMPLE_NAME
    if example.is_file():
        merged = _read_yaml(example)
        sources.append(example)

    local = root / LOCAL_NAME
    if include_local and local.is_file():
        merged = deep_merge(merged, _read_yaml(local))
        sources.append(local)

    if explicit is not None:
        extra = resolve(explicit, base=root)
        merged = deep_merge(merged, _read_yaml(extra))
        sources.append(extra)

    if not merged:
        raise ConfigError(f"没有找到任何配置文件（已尝试 {root / EXAMPLE_NAME}）")
    return Config(raw=merged, sources=tuple(sources), base_dir=root)


def validate(cfg: Config) -> list[str]:
    """启动校验；返回问题列表（空列表 = 通过）。"""
    problems: list[str] = []

    for dotted, _val in list(cfg.items()):
        if dotted in FORBIDDEN_KEYS or any(frag in dotted for frag in FORBIDDEN_KEY_FRAGMENTS):
            problems.append(
                f"{dotted} 是已废除的配置键（ADR-002 §9 / 全部模型多模态），"
                "请删除，而不是让它继续生效"
            )

    providers = cfg.get("llm.providers") or []
    if not isinstance(providers, list):
        problems.append("llm.providers 必须是列表")
        providers = []
    ids: list[str] = []
    for idx, p in enumerate(providers):
        if not isinstance(p, Mapping):
            problems.append(f"llm.providers[{idx}] 必须是映射")
            continue
        for key in ("provider", "model_id", "context_window", "max_output_tokens"):
            if key not in p:
                problems.append(f"llm.providers[{idx}] 缺少 {key}")
        cw, mo = p.get("context_window"), p.get("max_output_tokens")
        if isinstance(cw, int) and isinstance(mo, int) and cw <= mo:
            problems.append(
                f"llm.providers[{idx}] context_window({cw}) 必须大于 max_output_tokens({mo})"
            )
        if isinstance(p.get("provider"), str):
            ids.append(p["provider"])

    order = cfg.get("llm.failover_order") or []
    if not isinstance(order, list):
        problems.append("llm.failover_order 必须是列表")
    else:
        for name in order:
            if ids and name not in ids:
                problems.append(f"llm.failover_order 里的 {name} 不在 llm.providers 中")

    images = cfg.get("context.max_images_per_turn")
    if images is not None and (not isinstance(images, int) or isinstance(images, bool) or images < 0):
        problems.append("context.max_images_per_turn 必须是非负整数")

    for key in ("router.max_input_tokens", "router.recent_message_budget_tokens",
                "jobs.lease_seconds", "jobs.heartbeat_seconds"):
        val = cfg.get(key)
        if val is not None and (not isinstance(val, int) or isinstance(val, bool) or val <= 0):
            problems.append(f"{key} 必须是正整数")

    for key in ("paths.world_db", "paths.index_db"):
        if cfg.path(key) is None:
            problems.append(f"缺少路径配置 {key}")

    return problems
