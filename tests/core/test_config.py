"""tests.core · 配置加载、回归守卫与启动校验。

覆盖：
- 分层加载（出厂基线 -> 本地覆盖 -> 显式文件）与深度合并
- ${ENV} / ${ENV:-默认值} 展开
- 已废除的预算类键被拒绝（ADR-002 §9、全部模型多模态）
- **反向守卫**：L1 路由的 token 硬顶（router.*）不属于被废除的预算，不得误杀

可直接运行：python tests/core/test_config.py
"""
from __future__ import annotations

import os
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.core import config as cfgmod  # noqa: E402


def _write(base: Path, name: str, text: str) -> Path:
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


BASE_YAML = """
app:
  name: wxbot-studio
  config_version: 1
paths:
  world_db: data/world.db
  index_db: data/index.db
router:
  max_input_tokens: 2500
  recent_message_budget_tokens: 900
context:
  max_images_per_turn: 3
jobs:
  lease_seconds: 60
  heartbeat_seconds: 15
llm:
  providers: []
  failover_order: []
"""


def _sandbox(yaml_text: str = BASE_YAML):
    tmp = scratch_dir(prefix="wxbot-cfg-")
    _write(tmp, cfgmod.EXAMPLE_NAME, yaml_text)
    return tmp


def test_load_baseline_and_validate_passes():
    tmp = _sandbox()
    cfg = cfgmod.load_config(base_dir=tmp)
    assert [p.name for p in cfg.sources] == ["config.example.yaml"]
    assert cfgmod.validate(cfg) == [], cfgmod.validate(cfg)
    assert cfg.get("app.config_version") == 1


def test_local_override_is_merged_depth_first():
    tmp = _sandbox()
    _write(tmp, cfgmod.LOCAL_NAME, "app:\n  config_version: 7\ncontext:\n  max_images_per_turn: 1\n")
    cfg = cfgmod.load_config(base_dir=tmp)
    assert [p.name for p in cfg.sources] == ["config.example.yaml", "config.local.yaml"]
    assert cfg.get("app.config_version") == 7          # 被覆盖
    assert cfg.get("app.name") == "wxbot-studio"        # 保留
    assert cfg.get("context.max_images_per_turn") == 1
    assert cfg.get("router.max_input_tokens") == 2500   # 未提及的兄弟键不丢


def test_env_expansion_with_and_without_default():
    os.environ["WXBOT_TEST_KEY"] = "sk-real"
    try:
        tmp = _sandbox(
            BASE_YAML + "\nnote: ${WXBOT_TEST_KEY}|${WXBOT_TEST_MISSING:-fallback}\n"
        )
        cfg = cfgmod.load_config(base_dir=tmp)
        assert cfg.get("note") == "sk-real|fallback"
    finally:
        os.environ.pop("WXBOT_TEST_KEY", None)


def test_missing_env_without_default_becomes_empty():
    tmp = _sandbox(BASE_YAML + "\nnote: ${WXBOT_TEST_DEFINITELY_MISSING}\n")
    cfg = cfgmod.load_config(base_dir=tmp)
    assert cfg.get("note") == ""


def test_forbidden_budget_keys_are_rejected():
    bad = BASE_YAML + "\ncontext_extra:\n  target_max_tokens: 8000\n"
    tmp = _sandbox(bad.replace("context:\n  max_images_per_turn: 3", "context:\n  max_images_per_turn: 3\n  target_max_tokens: 8000"))
    cfg = cfgmod.load_config(base_dir=tmp)
    problems = cfgmod.validate(cfg)
    assert any("target_max_tokens" in p for p in problems), problems


def test_supports_vision_is_rejected():
    vision = BASE_YAML.replace("  providers: []", "  providers:\n    - provider: a\n      model_id: m\n      context_window: 64000\n      max_output_tokens: 4096\n      supports_vision: true")
    tmp = _sandbox(vision)
    cfg = cfgmod.load_config(base_dir=tmp)
    problems = cfgmod.validate(cfg)
    assert any("supports_vision" in p for p in problems), problems


def test_l1_token_hardcap_is_not_treated_as_reply_budget():
    """显式的旧规划上限仍然有效，不限制主回复。"""
    tmp = _sandbox()
    cfg = cfgmod.load_config(base_dir=tmp)
    assert cfgmod.validate(cfg) == []


def test_provider_shape_is_validated():
    broken = BASE_YAML.replace(
        "  providers: []",
        "  providers:\n    - provider: a\n      model_id: m\n      context_window: 4096\n      max_output_tokens: 4096",
    ).replace("  failover_order: []", "  failover_order: [b]")
    tmp = _sandbox(broken)
    problems = cfgmod.validate(cfgmod.load_config(base_dir=tmp))
    assert any("必须大于" in p for p in problems), problems
    assert any("不在 llm.providers 中" in p for p in problems), problems


def test_path_resolution_is_absolute():
    tmp = _sandbox()
    cfg = cfgmod.load_config(base_dir=tmp)
    world = cfg.path("paths.world_db")
    assert world is not None and world.is_absolute()
    assert world == (tmp / "data" / "world.db").resolve()
    assert cfg.path("paths.nope") is None


def test_flag_coercion_and_snapshot():
    tmp = _sandbox()
    cfg = cfgmod.load_config(base_dir=tmp)
    assert cfg.flag("bot.shadow_mode", True) is True      # 缺失用默认
    snap = cfg.snapshot()
    assert snap["config_version"] == 1
    assert "router.max_input_tokens" in snap["values"]


def test_missing_all_config_raises():
    tmp = scratch_dir(prefix="wxbot-empty-")
    try:
        cfgmod.load_config(base_dir=tmp, include_local=False)
    except cfgmod.ConfigError:
        return
    raise AssertionError("空目录必须抛 ConfigError")


def test_repo_config_is_clean():
    """仅检查仓库自带示例（显式 include_local=False），不读取本地覆盖配置。"""
    cfg = cfgmod.load_config(base_dir=ROOT, include_local=False)
    assert cfg.sources == (ROOT / cfgmod.EXAMPLE_NAME,), cfg.sources
    assert cfgmod.validate(cfg) == [], cfgmod.validate(cfg)


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    skipped = 0
    passed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"PASS {name}")
        except unittest.SkipTest as exc:
            skipped += 1
            print(f"SKIP {name} :: {exc}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
