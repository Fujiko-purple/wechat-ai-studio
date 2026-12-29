"""Stage-local model selections. A row references an endpoint and can override its model and limits."""

from __future__ import annotations

from dataclasses import replace
import math
import re
from ..core.logging import public_text, credentials
from ..core.config import deep_merge
from .providers import _flatten_extra

# Public keys are also used in the versioned form. All stages have an actual caller.
CHAT = ("router", "reply")
TASKS = ("curator", "classify", "screen", "archive", "member", "memo")
ROLES = {
    "router": (
        "检索与工具规划",
        "每轮理解语境，决定查什么知识、是否需要公开搜索。检索和工具决策共用这个模型。",
        "guidance",
    ),
    "reply": ("主回复", "根据人设和整理好的上下文写回复，无工具权限。", "persona"),
    "curator": (
        "知识管家",
        "多轮调查、对照原话、查重并提出整理建议。",
        "memory_guidance",
    ),
    "classify": (
        "动态分类",
        "归纳主题、比较边界、复核知识归属。",
        "classification_guidance",
    ),
    "screen": (
        "收录筛查",
        "由你发起增量整理时筛选值得长期保留的内容。",
        "memory_guidance",
    ),
    "archive": ("归档评估", "仅在你指定候选并选择模型评估时运行。", "archive_guidance"),
    "member": (
        "成员动态",
        "按人提取近况，独立核对更正和引用。手动和定时任务共用。",
        "member_guidance",
    ),
    "memo": ("滚动备忘", "按连续发言整理窗口外背景，生成可编辑的备忘草稿。", "memo_guidance"),
}
EFFORTS = ("default", "off", "low", "medium", "high")
LIMIT = 10
LEGACY_FIELDS = ("provider", "model", "timeout", "window", "output", "effort")
TIMEOUT_FIELDS = ("connect_timeout_s", "first_response_timeout_s", "stall_timeout_s")
OPTIONAL_FIELDS = ("use_streaming",) + TIMEOUT_FIELDS


def model_id(raw, secrets=()):
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw) <= 180
        or raw != raw.strip()
        or not re.fullmatch(r"[\w._:+@/() -]+", raw)
        or "://" in raw
        or ".." in raw
        or not raw[0].isalnum()
        and raw[0] != "_"
        or public_text(raw, secrets) != raw
    ):
        raise ValueError("请使用有效的模型 ID，不能包含地址、密钥或换行。")
    return raw


def _checked(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}应为 {low:,} 到 {high:,} 的整数。")
    return value


def accepts_effort(spec, model, effort):
    if effort in EFFORTS:
        return True
    profile = spec.model_profiles.get(model)
    return bool(profile and isinstance(effort, str)
                and any(e["value"] == effort for e in profile["efforts"]))


def input_declarations(spec, model):
    declared = dict(spec.declared_capabilities)
    if spec.model_profiles:
        # An unlisted manual ID must not inherit the default model's image declaration.
        declared.pop("text", None)
        declared.pop("image", None)
        if profile := spec.model_profiles.get(model):
            declared.update(text=True, image="image" in profile["inputs"])
    return declared


def _optional_fields(row):
    """Validate explicit stage-row overrides; omitted/None values inherit from the service."""
    options = {}
    streaming = row.get("use_streaming")
    if streaming is not None:
        if type(streaming) is not bool:
            raise ValueError("流式开关必须为布尔值。")
        options["use_streaming"] = streaming
    for key in TIMEOUT_FIELDS:
        value = row.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} 必须是大于 0 且不超过 1800 的有限秒数。")
        try:
            seconds = float(value)
        except (OverflowError, ValueError):
            raise ValueError(f"{key} 必须是大于 0 且不超过 1800 的有限秒数。") from None
        if not math.isfinite(seconds) or not 0 < seconds <= 1800:
            raise ValueError(f"{key} 必须是大于 0 且不超过 1800 的有限秒数。")
        options[key] = seconds
    return options


def normalize(rows, entries, cfg):
    """Accept legacy named providers verbatim. New rows can never contain outbound addresses."""
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError(f"每个阶段最多登记 {LIMIT} 个顺序位置。")
    secrets = credentials(cfg)
    result = []
    for row in rows:
        if isinstance(row, str):
            if row not in entries or row in result:
                raise ValueError("请从可用服务中选择，旧版服务名称不可重复。")
            result.append(row)
            continue
        if (
            not isinstance(row, dict)
            or not set(LEGACY_FIELDS) <= set(row)
            or set(row) - set(LEGACY_FIELDS) - set(OPTIONAL_FIELDS)
        ):
            raise ValueError("模型选择字段不完整，请刷新页面核对。")
        key = row["provider"]
        if not isinstance(key, str) or key not in entries:
            raise ValueError("请先登记并启用要使用的服务。")
        window = _checked(row["window"], 256, 10000000, "上下文窗口")
        output = _checked(row["output"], 1, window - 1, "最大输出")
        timeout = _checked(row["timeout"], 1, 1800, "超时秒数")
        model = model_id(row["model"], secrets)
        if not accepts_effort(entries[key], model, row["effort"]):
            raise ValueError("请使用此模型已登记的推理档位。")
        normalized = dict(
            provider=key,
            model=model,
            timeout=timeout,
            window=window,
            output=output,
            effort=row["effort"],
        )
        normalized.update(_optional_fields(row))
        result.append(normalized)
    return result


def source_name(row):
    return row if isinstance(row, str) else row["provider"]


def resolve_row(row, entries):
    spec = entries[source_name(row)]
    if isinstance(row, str):
        return spec
    extra = _flatten_extra(spec.extra)
    overrides = _optional_fields(row)
    effort = row["effort"]
    if not accepts_effort(spec, row["model"], effort):
        raise ValueError("请使用此模型已登记的推理档位。")
    if effort != "default":
        extra.pop("thinking", None)
        extra.pop("reasoning_effort", None)
        if effort == "off":
            extra["thinking"] = {"type": "disabled"}
        else:
            extra["reasoning_effort"] = effort
    return replace(
        spec,
        model_id=row["model"],
        timeout_s=row["timeout"],
        context_window=row["window"],
        max_output_tokens=row["output"],
        declared_capabilities=input_declarations(spec, row["model"]),
        extra=extra,
        **overrides,
    )


def specs_for(stage, rows, entries):
    """Distinguish explicit repeat attempts without changing global provider defaults."""
    specs = []
    used = set()
    for i, row in enumerate(rows):
        spec = resolve_row(row, entries)
        name = spec.name
        if name in used:
            name = f"{name} ({i + 1})"
            while name in entries or name in used:
                name += "+"
            spec = replace(spec, name=name)
        used.add(name)
        specs.append(spec)
    return specs


def stage_config(cfg, entries, stage, rows):
    if not rows:
        return cfg
    # Build only a per-stage view. The same service can run different models in the same turn.
    specs = specs_for(stage, rows, entries)
    raw = [
        dict(
            provider=s.name,
            model_id=s.model_id,
            context_window=s.context_window,
            max_output_tokens=s.max_output_tokens,
            base_url=s.base_url,
            api_key=s.api_key,
            api_key_env=s.api_key_env,
            supports_streaming=s.supports_streaming,
            timeout_s=s.timeout_s,
            managed_endpoint=s.managed_endpoint,
            use_streaming=s.use_streaming,
            connect_timeout_s=s.connect_timeout_s,
            first_response_timeout_s=s.first_response_timeout_s,
            stall_timeout_s=s.stall_timeout_s,
            declared_capabilities=dict(s.declared_capabilities),
            extra=dict(s.extra),
        )
        for s in specs
    ]
    return replace(
        cfg,
        raw=deep_merge(
            cfg.raw,
            {
                "llm": {"providers": raw, "failover_order": [s.name for s in specs]},
                stage: {"provider": specs[0].name},
            },
        ),
    )


def requested_effort(request, effort):
    """An explicit stage option takes precedence over implicit defaults such as planner thinking off."""
    if effort == "default":
        return request
    # A rebuilt per-stage spec retains only its already validated wire option.
    if effort not in EFFORTS and (not isinstance(effort, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort)
            or request.spec.extra.get("reasoning_effort") != effort):
        raise ValueError("调用链的推理档位与当前模型不符。")
    extra = {
        k: v
        for k, v in _flatten_extra(request.extra).items()
        if k not in ("thinking", "reasoning_effort")
    }
    if effort == "off":
        extra["thinking"] = {"type": "disabled"}
    else:
        extra["reasoning_effort"] = effort
    return replace(request, extra=extra)


def describe(rows, *, profiles=None):
    labels = dict(default="默认", off="关", low="低", medium="中", high="高")
    rendered = []
    for row in rows:
        if isinstance(row, str):
            rendered.append(row)
            continue
        profile = (profiles or {}).get((row["provider"], row["model"]), {})
        name = row["model"]
        if profile.get("label") and profile["label"] != name:
            name = f"{profile['label']}（{name}）"
        effort = labels.get(row["effort"], row["effort"])
        for step in profile.get("efforts", ()):
            if step["value"] == row["effort"]:
                effort = f"{step['label']}（{step['value']}）"
                break
        text = (
            f"{row['provider']} / {name} · {row['timeout']} 秒 · 窗口 {row['window']:,}"
            f" · 输出 {row['output']:,} · 思考 {effort}"
        )
        if row.get("use_streaming") is not None:
            text += " · 流式 " + ("开启" if row["use_streaming"] else "关闭")
        for key, label in (
            ("connect_timeout_s", "连接"),
            ("first_response_timeout_s", "首响应"),
            ("stall_timeout_s", "停滞"),
        ):
            if row.get(key) is not None:
                text += f" · {label} {float(row[key]):g} 秒"
        rendered.append(text)
    return " → ".join(rendered)
