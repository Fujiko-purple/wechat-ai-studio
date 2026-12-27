"""Prompt descriptions and local inspection of the same rule builders used by the curator."""

from __future__ import annotations

from ..context.compiler import REPLY_RULES
from ..curator import (
    archive_review,
    discovery,
    investigation,
    prompt_rules,
    screening,
    summary,
    memo,
)
from ..ontology.draft_policy import digest
from ..pipeline.preferences import PROMPTS

# The labels and length limits come from the storage contract, never from the client.
_INFO = {
    "memo_guidance": ("后台整理", "memo", "窗口外连续发言 · 备忘草稿",
        "整理较早讨论，保留变化和未完成事项。应用后供后续回复参考。",
        "保留仍在推进的事情和明确更正。旧计划写明当时状态，避免把猜测记成约定。"),
    "persona": (
        "主回复",
        "reply",
        "每轮 · 系统消息",
        "身份、语调、背景和群内相处方式。主回复只读已整理的材料。",
        "你是群里熟悉大家的聊天伙伴。自然接话，遇到不熟悉的细节直接说明。",
    ),
    "reminder": (
        "主回复",
        "reply",
        "每轮 · 人设之后",
        "给回复模型的行为提醒。保留提问原文和发言顺序，不会把提醒伪装成群友的话。",
        "先正面接住对方刚问的事。有人纠正前文时先确认改动，不要重复一整段旧解释。",
    ),
    "expression": (
        "主回复",
        "reply",
        "每轮 · 文字表达",
        "控制语气、颜文字和 emoji 的频率。这里只影响生成的文字，不会从素材库发送表情包。",
        "轻松闲聊时偶尔用一个简短的颜文字。认真聊作品、核对原话时少用表情。",
    ),
    "guidance": (
        "检索与工具",
        "router",
        "每轮 · 语义规划",
        "告诉规划模型何时查、按什么线索查。发言角色、可读范围和返回格式由程序核对。",
        "追问设定时先确认讨论的是哪一版。遇到同名角色，结合作者、作品和场景查原文，仍不确定就澄清。",
    ),
    "search_guidance": (
        "检索与工具",
        "router",
        "同一次规划 · 搜索意图",
        "决定何时需要公开信息、如何提炼公开查询词。不会开启联网或授权主回复使用工具。",
        "明确问最新公开比赛结果时再查公开资料。问群内怎么讨论这场比赛时只查群聊。",
    ),
    "memory_guidance": (
        "知识管家",
        "curator",
        "普通整理 · 新增消息筛查",
        "告诉管家怎样判断长期价值。普通调查和新增筛查使用，独立证据核对与专项任务保持原有标准。",
        "优先保留能在日后解释称呼、作品沿革和共同约定的原话。重复转述只作线索，临时玩笑不自动沉淀。",
    ),
    "classification_guidance": (
        "知识管家",
        "curator",
        "按内容试分 · 归纳之后",
        "先独立归纳，再参考这段偏好和本次建议做对照。会增加试分调用。沿用主题和补充主题不改写旧边界。",
        "按大家会在什么情况下查这条资料来分。不同问题可以共享一条原文。相近名称用途不同就分开，证据不足允许暂不归类。",
    ),
    "member_guidance": (
        "知识管家",
        "curator",
        "单日近况 · 提取本人发言",
        "规定重点关注哪些本人陈述。核对发言人、直接引文和后续更正时，不带这段偏好。",
        "关注本人主动说出的创作进度和已确认的合作安排。对未来打算保留不确定性，不把当天情绪写成长期性格。",
    ),
    "archive_guidance": (
        "知识管家",
        "curator",
        "归档知识 · 模型评估",
        "只影响勾选后请管家评估的名单。人工指定、本地准备、批准和撤销不使用这段文字。",
        "已被新版本完整取代的占位说明可建议归档。保留能解释过往语境的记录，不能确认时请我核对。",
    ),
}


def directory():
    return [
        dict(
            key=k,
            title=title,
            limit=limit,
            group=group,
            stage=stage,
            position=position,
            help=help_text,
            example=example,
        )
        for k, (title, limit) in PROMPTS.items()
        for group, stage, position, help_text, example in [_INFO[k]]
    ]


def policy(key):
    return {
        "memo_guidance": memo.RULES,
        "memory_guidance": investigation.INSTRUCTIONS,
        "classification_guidance": discovery._SAFE
        + discovery._GUIDED
        + discovery._SCHEME,
        "member_guidance": summary._GUARD,
        "archive_guidance": discovery._SAFE + archive_review._POLICY,
    }.get(key, REPLY_RULES)


def inspect(key, text):
    """Show a sample of what will actually be inserted. No account data, calls or tools."""
    spec = dict(task="核对本次选择的材料", discover=dict(guidance=""))
    if text:
        spec["account_rule"] = dict(key=key, signature=digest([key, text]))
        spec = prompt_rules.runtime(spec, text)
    if key == "memo_guidance":
        parts = [("窗口外整理 · 系统消息", memo.prompt(text))]
    elif key == "memory_guidance":
        content = "管理员任务（仍须遵守权限及只读约束）\n" + prompt_rules.task(spec)
        parts = [
            ("普通调查 · 任务消息", content),
            ("筛查新增 · 筛查任务", prompt_rules.task(spec)),
            ("筛查新增 · 固定说明", screening._SCREEN),
        ]
    elif key == "classification_guidance":
        content = prompt_rules.options(spec)["guidance"]
        parts = [
            ("自主归纳 · 不附建议", discovery._SAFE + discovery._SCHEME),
            (
                "建议对照 · 仅在有建议时执行",
                content or "当前未设置账号建议。仍可在某次试分时单独填写。",
            ),
        ]
    elif key == "member_guidance":
        parts = [
            ("单日提取 · 系统消息", prompt_rules.policy(spec, key, summary._GUARD)),
            ("独立复核 · 不附偏好", summary._VERIFY),
        ]
    elif key == "archive_guidance":
        parts = [
            (
                "所选条目评估 · 系统消息",
                discovery._SAFE
                + prompt_rules.policy(spec, key, archive_review._POLICY),
            )
        ]
    else:
        raise ValueError("请选择知识管家的一段规则。")
    return [{"title": name, "text": value} for name, value in parts]
