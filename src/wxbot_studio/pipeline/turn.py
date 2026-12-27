"""pipeline.turn · 单轮编排（准入 → L0 → L1 → L2 → L3 → L4 → 后处理 → Trace）。

状态：W4 实现（母文档 §10 全节；TurnTrace §16.1；reason_code §16.2；分项计时 §18.1）。

职责：
- 按固定顺序串起七段 gate / l0 / l1 / l2 / l3 / l4 / post，并为每段记一段整数毫秒
- 把每一次失败翻译成 TurnResult.status + reason_code：LLMError 一族就地兜底，绝不抛给调用方
- 影子模式的唯一产出是「本来会发什么」（would_send_segments）与一条 note；本模块没有发送调用点
- 产出 TurnTrace（写入或落盘由调用方决定，见 TurnDeps.persist_trace）

不做：
- **不发送**：本仓库没有发送实现；连「如果真要发会不会被挡」都只向 access.sender_safety 要一个拒绝码
- 不做 token 预算 / 静默裁剪（ADR-002 §9）：超窗由 llm 层报 ContextWindowExceeded，这里记原因码
- 不写业务 SQL、不实现检索与编译：库/检索/编译分别属于 storage、search、context
- 不让主回复模型拿到 tools：L4 的 messages 只来自 ContextPacket.render()，且不带任何 tools 字段
- 不决定作用域：scope 永远由服务端注入（§10.2），这里只从入站消息/依赖里取既有 id

失败语义（全部在 TurnResult 里，不留异常给调用方）：
  gate 否  → status="skipped"，不调用任何模型（这一点由测试断言 call 次数为 0）
  LLMError → status="error" + reason_code=该异常的 code（context_window_exceeded 等）
  作用域拒绝 → status="error" + reason_code=ScopeDenied.code（在线路径必须拒，不降级、不猜）
  L1 降级 → 仍可 status="replied"，但 reason_code 记降级码（router_parse_failed 等），trace 里留全量证据
  L2 异常 → 只记录（notes.channel_error），继续编译并回复：检索坏了不等于这一轮不该说话

契约：母文档 §10、§16.1–§16.3、§18.1；docs/contracts/runtime-dto.md；docs/contracts/pipeline-contracts.md
"""
from __future__ import annotations

from ..core.message_text import visible as message_view

import time
import sqlite3
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..core import events
from ..context import timeline, media_context, sticker_selection
from ..context.compiler import CompileInput, compile_context
from ..context.grounding import L0Input, build_l0_input, format_ts_ms, resolve_scopes
from ..context.router import assemble_l1_input, budget_from_config, planner_extra_rows, route, router_spec
from ..context.web_search import search_public
from ..llm.types import CompletionRequest, LLMError, ProviderSpec
from ..ontology import members, room_policy, conversation_memo
from ..ontology.repo import ScopeDenied
from ..search.plan import SearchPlan, fallback_plan
from ..search import classifications as class_mod
from ..search import timed_classifications as timed_class_mod
from ..search.tokenizer import tokens as _class_tokens
from ..search.candidate import RecallCandidate
from ..search.selection import select_for_need
from ..search.chapter_links import extend_chapters
from . import gate as gate_mod
from . import postprocess
from . import preferences, recording
from .trace import (
    TurnTrace,
    new_trace_id,
    plan_summary,
    recall_summary,
    reply_summary,
    usage_summary,
)

#: 计时段名，顺序即 §18.1 的执行顺序。timings 里这七个键**永远齐全**（未执行记 0），
#: 否则「这一段是没跑还是跑了 0ms」在运维页上分不出来。
STAGES: tuple[str, ...] = ("gate", "l0", "l1", "l2", "l3", "l4", "post")

STATUS_REPLIED = "replied"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"

#: 正常回复的 reason_code（没有降级、没有拦截时用它，便于统计「纯成功」占比）。
REASON_REPLY_OK = "reply_ok"
#: 没注入 L2 且 search.engine 也还没落地时的原因码（零候选继续，不中断）。
REASON_RECALL_UNAVAILABLE = "recall_unavailable"

#: 错误摘要进 trace 前的截断长度（§16.3：不把整段 provider 响应搬进 trace）。
ERROR_SNIPPET_CHARS = 240

#: 人设读不到时的兜底。宁可回复得像「一个普通群友」，也不要因为少一个人设文件就整轮不回复。
DEFAULT_PERSONA = "你是群里的长期群友，说话简短自然；不知道就说不知道，不要编。"

#: 本仓库根目录：仅为把配置里的相对路径（config/prompts/persona.txt）解析成绝对路径。
#: 真实 Config 自带 base_dir，走 cfg.path() 时不经过这里。
_REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 入参与出参
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TurnRequest:
    """一条入站消息触发的一轮。

    message 是 access 层规范化后的消息行（msg_uid / group_scope_id / sender_wxid / content /
    msg_type / ts_ms / is_own，可选 account_scope_id）。本模块只读它，不改它。
    """

    message: Mapping[str, Any]
    is_group: bool = True
    recent_uids: frozenset[str] = frozenset()
    #: 本轮「现在」的毫秒时间戳；0 表示按消息 ts_ms / 墙上时钟推导（测试传固定值）。
    now_ms: int = 0
    #: 分类辅助时间模式：current=当前正式类回答旧问；as_of=只读截止服务端原消息 ts_ms 前已发布的正式类。
    classification_mode: str = "current"

    @property
    def msg_uid(self) -> str:
        return str(self.message.get("msg_uid") or "")

    @property
    def content(self) -> str:
        return str(self.message.get("content") or "")


@dataclass
class TurnDeps:
    """一轮的外部依赖。全部从参数注入：连接、时钟、client、检索、配置。

    call 既接受 CallLLM（CompletionRequest -> CompletionResult，纯函数式 fake 最好写），
    也接受带 complete() 的客户端或 FailoverChain（二选一都支持，见 _as_call）。
    recall 为 None 时尝试用 search.engine.run_recall（该模块可能仍在落地，见 _engine_recall）。
    """

    world: Any = None
    index: Any = None
    cfg: Any = None
    call: Any = None
    embedder: Any = None
    recall: Any = None
    clock: Callable[[], float] | None = None
    #: L0 需要 account_scope_id；优先用消息里的，其次用这里的，最后看 cfg 的 bot.account_scope_id。
    account_scope_id: int | None = None
    #: 人设正文。生产入口从配置/文件读进来，这里不读文件（纯编排）。
    persona: str = ""
    #: 是否顺手把 Trace 落库。默认 False：编排层不该因为写观测表失败而丢掉一轮回复；
    #: 生产入口（未来的 bot loop）负责 decide-and-persist。
    persist_trace: bool = False
    web_search: Any = None
    runtime: events.RuntimeLog | None = None
    guard: Callable[[], None] | None = None
    #: 草案三组对照用：实验禁用全部正式分类目录/辅助（不改 TurnRequest.current/as_of 协议）。
    disable_published_classifications: bool = False


@dataclass(frozen=True)
class TurnResult:
    """一轮的结论。status 只有 replied / skipped / error 三种，没有第四种。

    would_send_segments 是**记录**，不是发送队列：本仓库没有任何发送实现，
    这个字段存在的唯一目的是让影子运行能被审计（「本来会发这几段」）。
    """

    status: str
    reason_code: str
    reply: postprocess.CleanedReply | None = None
    plan: SearchPlan | None = None
    packet: Any = None
    packet_summary: dict[str, Any] = field(default_factory=dict)
    candidates: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, int] = field(default_factory=dict)
    trace: TurnTrace | None = None
    error: str | None = None
    question: str = ""
    would_send_segments: tuple[str, ...] = ()
    notes: dict[str, Any] = field(default_factory=dict)
    sticker: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def would_send(self) -> bool:
        """是否产出过可发文本。永远为「记录」，与真实发送无关。"""
        return bool(self.would_send_segments)


@dataclass(frozen=True)
class RecallQuery:
    """注入式 L2 的最小请求视图（与未来 search.engine.RecallRequest 的同形部分）。

    为什么不直接 import engine 的类型：engine.py 现在还是骨架，import 不存在的名字会让
    整条管线在 import 期就崩。这里定义「我需要 L2 知道什么」，引擎落地后由 lead 对齐字段；
    _build_recall_query 会优先用引擎自己的 RecallRequest（存在即用）。
    """

    plan: Any = None
    question: str = ""
    now_ms: int = 0
    scope_set: Any = None
    group_scope_id: int | None = None
    before_ms: int = 0
    trigger_msg_uid: str = ""
    limit: int = 24
    world: Any = None
    index: Any = None
    cfg: Any = None
    embedder: Any = None


# ---------------------------------------------------------------------------
# 小工具：配置 / 时钟 / 客户端适配
# ---------------------------------------------------------------------------

def _cfg(cfg: Any, dotted: str, default: Any = None) -> Any:
    """按点号路径读配置。Config 用它的 get()，普通 Mapping 逐层下钻（测试用具两种都给）。"""
    if cfg is None:
        return default
    if isinstance(cfg, Mapping):
        cur: Any = cfg
        for part in dotted.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return default
            cur = cur[part]
        return cur
    getter = getattr(cfg, "get", None)
    if callable(getter):
        try:
            return getter(dotted, default)
        except TypeError:
            return default
    return default


def _int_or_none(value: Any) -> int | None:
    """整数化；bool 与非数一律 None（True 不能当 1 用）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _make_clock(clock: Callable[[], float] | None) -> Callable[[], float]:
    """秒级单调时钟。测试注入固定步进的 fake，生产用 time.monotonic（不受系统时间回拨影响）。"""
    if clock is None:
        return time.monotonic
    if not callable(clock):
        raise TypeError("TurnDeps.clock 必须是可调用对象（返回秒）")
    return clock


def _elapsed_ms(start: float, end: float) -> int:
    """两拍之间换算成整数毫秒；负数（时钟倒退）按 0 记，不输出 -1ms 这种噪声。"""
    try:
        return max(0, int(round((float(end) - float(start)) * 1000.0)))
    except (TypeError, ValueError):
        return 0


def _wall_ms() -> int:
    return int(time.time() * 1000)


def _error_code(exc: BaseException) -> str:
    """异常的稳定短码：LLMError 用它的 code，其它用类型名（不把 traceback 塞进 trace）。"""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    return type(exc).__name__


def _error_snippet(exc: BaseException) -> str:
    """错误摘要：单行 + 定长。trace 是观测数据，不是第二份日志。"""
    text = " ".join(str(exc).split())
    return text[:ERROR_SNIPPET_CHARS] + ("…" if len(text) > ERROR_SNIPPET_CHARS else "")


def _as_call(call: Any) -> Callable[[CompletionRequest], Any] | None:
    """把「函数 / 客户端对象 / FailoverChain」统一成 CompletionRequest -> CompletionResult。

    FailoverChain 没有 __call__，只提供 complete()；这里做一次薄适配，
    让 route() 与 L4 都不需要知道「背后是一条链还是一个 fake」。
    """
    if call is None:
        return None
    if callable(call):
        return call
    complete = getattr(call, "complete", None)
    if callable(complete):
        return lambda request: complete(request)
    raise TypeError("TurnDeps.call 必须是可调用对象，或带 complete() 的客户端")


def _flatten_config(data: Mapping[str, Any], prefix: str = "") -> list[tuple[str, Any]]:
    """把配置扁平化成 (点号键, 值)。与 core.config.Config.items() 同一口径（列表展开成 key[i]）。"""
    out: list[tuple[str, Any]] = []
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, Mapping):
            out.extend(_flatten_config(value, dotted))
        elif isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                item_key = f"{dotted}[{idx}]"
                if isinstance(item, Mapping):
                    out.extend(_flatten_config(item, item_key))
                else:
                    out.append((item_key, item))
        else:
            out.append((dotted, value))
    return out


def _config_snapshot(cfg: Any) -> dict[str, Any]:
    """§22：每轮快照一次配置，保证「为什么这么裁」可回放。

    Config 用自己的 snapshot()；普通 Mapping 按同一口径手工扁平化。
    密钥由 trace.sanitize 在序列化时丢弃，所以这里不做二次裁剪。
    """
    if cfg is None:
        return {}
    snapshot = getattr(cfg, "snapshot", None)
    if callable(snapshot):
        try:
            data = snapshot()
        except Exception:  # pragma: no cover - 配置视图坏了不该炸掉一轮
            return {}
        return dict(data or {})
    if isinstance(cfg, Mapping):
        app = cfg.get("app")
        version = app.get("config_version") if isinstance(app, Mapping) else None
        return {"config_version": version, "values": dict(_flatten_config(cfg))}
    return {}


# ---------------------------------------------------------------------------
# 各段实现（都是本模块私有，外部只认 run_turn）
# ---------------------------------------------------------------------------

def _gate_settings(cfg: Any) -> tuple[tuple[str, ...], bool]:
    """准入闸的名字与 @ 要求。缺配置就用最保守的默认：要 @、没有名字 -> 群聊一律不答。"""
    raw_names = _cfg(cfg, "bot.reply_names", []) or []
    if isinstance(raw_names, str):
        raw_names = [raw_names]
    names = tuple(str(name).strip() for name in raw_names if str(name).strip())
    require_mention = _cfg(cfg, "bot.require_mention", True)
    return names, bool(require_mention)


def _fetch_int(world: Any, sql: str, params: Sequence[Any]) -> int | None:
    """跑一条「只取一个整数」的查询。没有连接 / 表不存在 / 无行 -> None（由调用方给稳定原因码）。

    吞异常是有意的：这些查询只用来「补齐作用域 id」，补不上就按原因码降级；
    真把 ProgrammingError 抛出去，只会让一轮消息变成 error，而它本该是 skipped。
    """
    if world is None:
        return None
    try:
        row = world.execute(sql, tuple(params)).fetchone()
    except Exception:  # noqa: BLE001 - 见 docstring：解析失败按「没找到」处理
        return None
    if row is None:
        return None
    try:
        return int(row[0])
    except (IndexError, TypeError, ValueError):
        return None


def _resolve_group_scope_id(world: Any, message: Mapping[str, Any],
                            notes: dict[str, Any]) -> int | None:
    """群作用域：消息自带的 group_scope_id 优先，其次按稳定 wx_group_id 反查 groups。

    两者都拿不到就返回 None，由 run_turn 记 skipped/group_not_found ——
    「这条消息不属于任何已知群」不是错误，是「轮不到我们说话」。
    """
    direct = _int_or_none(message.get("group_scope_id"))
    if direct is not None:
        notes.setdefault("scope", {})["group_scope_id_source"] = "message.group_scope_id"
        return direct
    wx_group_id = str(message.get("group_wx_id") or message.get("wx_group_id") or "").strip()
    if wx_group_id:
        found = _fetch_int(world, "SELECT scope_id FROM groups WHERE wx_group_id = ?", (wx_group_id,))
        if found is not None:
            notes.setdefault("scope", {})["group_scope_id_source"] = "groups.wx_group_id"
            return found
        notes.setdefault("scope", {})["group_wx_id_unmatched"] = wx_group_id
    return None


def _resolve_account_scope_id(world: Any, message: Mapping[str, Any], deps: TurnDeps,
                              notes: dict[str, Any]) -> int | None:
    """账号作用域，按「越具体越优先」的四级取：消息 > 依赖 > 配置里的账号 wxid > 唯一启用账号。

    影子跑只有一个账号，所以最后一级用「启用的第一个」是安全的；取到了都记来源，
    将来多账号灰度时这一行就是排查串号的入口（STATE.md G6）。
    """
    direct = _int_or_none(message.get("account_scope_id"))
    if direct is not None:
        notes.setdefault("scope", {})["account_scope_id_source"] = "message.account_scope_id"
        return direct
    from_deps = _int_or_none(getattr(deps, "account_scope_id", None))
    if from_deps is not None:
        notes.setdefault("scope", {})["account_scope_id_source"] = "deps.account_scope_id"
        return from_deps
    # v3 迁移过来的 wxid 是账号身份线索（§5.2）：先用它定位，别一上来就抓第一个账号。
    for dotted in ("v3.account_wxid", "bot.account_wxid"):
        wxid = str(_cfg(deps.cfg, dotted, "") or "").strip()
        if not wxid:
            continue
        found = _fetch_int(
            world,
            "SELECT scope_id FROM accounts WHERE subject_wxid = ? OR account_id = ?",
            (wxid, wxid),
        )
        if found is not None:
            notes.setdefault("scope", {})["account_scope_id_source"] = dotted
            return found
        notes.setdefault("scope", {})["account_wxid_unmatched"] = wxid
    found = _fetch_int(
        world, "SELECT scope_id FROM accounts WHERE enabled = 1 ORDER BY scope_id LIMIT 1", ()
    )
    if found is not None:
        notes.setdefault("scope", {})["account_scope_id_source"] = "accounts.enabled_first"
        return found
    return None


def _member_object_id(world: Any, message: Mapping[str, Any]) -> int | None:
    """按 wxid 反查发送者的 Global Member（§5.2：wxid 是微信侧唯一身份线索）。

    查不到就返回 None，说话人卡留空即可——陌生人第一次说话是常态，不能因此拒答。

    v3 真库里 sender_wxid 有两套编码（真实 wxid / 昵称），所以不能只按 wxid 精确查，
    统一走 ontology.members.resolve_member 的三级解析。
    """
    wxid = str(message.get("sender_wxid") or "").strip()
    if not wxid:
        return None
    return members.resolve_member(world, wxid)


def _trie_hits(index: Any, text: str, notes: dict[str, Any]) -> tuple[Any, ...]:
    """L0 的 Trie 命中由调用方注入（§10.1 第 4 步）。命中只是线索，不是跳过 L1 的理由。"""
    if index is None or not str(text or "").strip():
        return ()
    try:
        scan = getattr(index, "scan", None)
        if callable(scan):
            return tuple(scan(str(text)) or ())
        if callable(index):
            return tuple(index(str(text)) or ())
    except Exception as exc:  # Trie 坏了不该让整轮不回复
        notes.setdefault("l0", {})["trie_error"] = _error_code(exc)
        return ()
    return ()


def _engine() -> Any:
    """search.engine 模块（可能仍在落地）。拿不到返回 None，由调用方降级成零候选。"""
    try:
        from ..search import engine as engine_mod
    except Exception:
        return None
    return engine_mod


def _engine_recall_call(deps: TurnDeps) -> Callable[[Any], Any] | None:
    """把 search.engine.run_recall 适配成「一个参数」的调用（world/index/embedder 走关键字）。

    引擎的真实签名是 run_recall(request, *, world, index, embedder=None, reranker=None)——
    request 之外的原料是**连接**，不是请求内容；所以适配层在这里，而不是塞进 RecallRequest。
    测试要验「没有 L2 时怎么降级」时，直接把这个函数打桩成 None 即可。
    """
    engine_mod = _engine()
    run_recall = getattr(engine_mod, "run_recall", None) if engine_mod is not None else None
    if not callable(run_recall):
        return None

    def _call(request: Any) -> Any:
        return run_recall(request, world=deps.world, index=deps.index, embedder=deps.embedder)

    return _call


def _build_recall_request(*, plan: Any, question: str, group_scope_id: int | None,
                          scope_set: Any, now_ms: int, deps: TurnDeps,
                          before_ms: int, trigger_msg_uid: str, reply_subject: str = "",
                          exclude_collections: tuple[str, ...] = ()) -> Any:
    """构造 L2 请求：引擎真的提供 RecallRequest 就用它的，否则退回本模块的最小视图。

    作用域只从服务端注入（§10.2）：group_scope_id / scope_set 都由 L0 给，绝不从 plan 里取。
    """
    engine_mod = _engine()
    request_cls = getattr(engine_mod, "RecallRequest", None) if engine_mod is not None else None
    if request_cls is not None:
        try:
            return request_cls(
                plan=plan,
                scope_set=scope_set,
                group_scope_id=group_scope_id,
                need_web=bool(getattr(plan, "need_web", False)),
                limits={}, before_ms=before_ms, trigger_msg_uid=trigger_msg_uid, reply_subject=reply_subject,
                exclude_collections=exclude_collections,
            )
        except TypeError:
            # 引擎字段名变了：退回最小视图，绝不因为「请求形状对不上」丢掉召回。
            pass
    return RecallQuery(
        before_ms=before_ms, trigger_msg_uid=trigger_msg_uid,
        plan=plan,
        question=question,
        now_ms=now_ms,
        scope_set=scope_set,
        group_scope_id=group_scope_id,
        world=deps.world,
        index=deps.index,
        cfg=deps.cfg,
        embedder=deps.embedder,
    )


def _read_context(deps, message, question, account_scope_id, group_scope_id,
                  before_ms, trigger_msg_uid, reply_count, notes):
    """共用同一轮的权限、时间、发言人、目录与规划窗口计算。"""
    budget = budget_from_config(deps.cfg)
    l0: L0Input = build_l0_input(
        deps.world,
        question=question,
        account_scope_id=account_scope_id,
        group_scope_id=group_scope_id,
        sender_wxid=str(message.get("sender_wxid") or ""),
        sender_name=str(message.get("sender_name") or message.get("speaker") or message.get("sender_display") or ""),
        zone=str(_cfg(deps.cfg, "app.timezone", "Asia/Shanghai") or "Asia/Shanghai"),
        # 说话人卡按 wxid 显式反查后传进来（查不到就是空卡，不拦这一轮）。
        member_object_id=_member_object_id(deps.world, message),
        # 近邻窗口严格小于当前消息时间：当前问题不进「别人说过什么」（§10.1 第 5 步）。
        before_ms=before_ms, trigger_msg_uid=trigger_msg_uid,
        quote_uid=str(message.get("quote_uid") or ""),
        trie_hits=_trie_hits(deps.index, question, notes),
        preceding_limit=4, recent_limit=max(reply_count, budget.recent_message_count),
        speaker_card_max_chars=budget.speaker_card_max_chars,
        catalog_max_chars=budget.catalog_max_chars,
    )
    return replace(l0, recent=timeline.planner_rows(l0.recent, reply_count))


def _planner_clues(deps: TurnDeps, l0: L0Input, before_ms: int, uid: str,
                   notes: dict[str, Any]) -> tuple[str, ...]:
    """仅用本地索引做粗查。保持与 L2 相同的时间、权限和版本验证。"""
    if not callable(getattr(deps.index, "execute", None)):
        notes["coarse"] = "no_index"
        return ()
    engine = _engine()
    queries = [l0.question]
    quote = next((m for m in l0.recent if m.get("quoted")), None)
    if quote and quote.get("text"):
        queries.append(quote["text"][:240] + " " + l0.question)
    extra = planner_extra_rows(l0, budget_from_config(deps.cfg))
    extra_ids = {m["msg_uid"] for m in extra}
    recent_ids = {m["msg_uid"] for m in l0.recent} - extra_ids
    clues = {}
    try:
        for text in queries:
            request = engine.RecallRequest(
                fallback_plan(text), l0.scope_set, l0.group_scope_id, before_ms=before_ms,
                trigger_msg_uid=uid, limits={"fts": 6, "total": 8, "snippet_chars": 120})
            result = engine.run_recall(request, world=deps.world, index=deps.index)
            if result.notes.get("channel_error") or result.notes.get("source_check_error"):
                notes["coarse"] = "partial"
            added = 0
            for c in result.candidates:
                if c.msg_uid in recent_ids or c.identity in clues or not c.snippet:
                    continue
                label = timeline.display(c.title, "群成员")[:60] if c.msg_uid else c.title[:60]
                if c.msg_uid:
                    if c.provenance.get("nickname_only"):
                        label += "（仅昵称）"
                    label = f"{label} {format_ts_ms(c.provenance['ts_ms'])}"
                position = len(clues) + 1
                clues[c.identity] = f"[线索{position}·{c.channel.value}] {label} {c.snippet[:120]}"
                added += 1
                if added == 3:
                    break
    except Exception as exc:
        notes["coarse"] = _error_code(exc)
    if not clues and "coarse" not in notes:
        # 没有词面锚点时给规划 AI 少量相邻原话，禁止直接当作命中转交 L4。
        for msg in extra[:4]:
            text = msg["text"].strip()
            if text:
                clues["msg:" + msg["msg_uid"]] = (
                    f"[相邻消息·关联未核实] {msg['sender_display'][:60]} "
                    f"{format_ts_ms(msg['ts_ms'])} {text[:120]}")
        notes["coarse"] = "neighbors" if clues else "empty"
    notes.setdefault("coarse", "ok")
    notes["coarse_ids"] = list(clues)
    return tuple(clues.values())


def preview_timeline(deps: TurnDeps, message: Mapping[str, Any], question: str, *,
                     account_scope_id: int, group_scope_id: int, reply_count: int):
    """本机复核两个窗口。只返回内部消息定位和计数，不发起模型请求或写入追踪。"""
    uid, stamp = message["msg_uid"], message["ts_ms"]
    l0 = _read_context(deps, message, question, account_scope_id, group_scope_id,
                       stamp, uid, reply_count, {})
    checks = {}
    clues = _planner_clues(deps, l0, stamp, uid, checks)
    spec, _ = router_spec(deps.cfg)
    _, note, indices = assemble_l1_input(replace(l0, clues=clues), cfg=deps.cfg, spec=spec)
    reply = [r["msg_uid"] for r in timeline.window(l0.recent, reply_count)]
    planning = {l0.recent[i]["msg_uid"] for i in indices}
    return reply, planning, {
        "model_configured": spec is not None,
        "overflow": note["over_hard_cap"],
        "clues": note["clues_kept"],
        "coarse_limited": checks.get("coarse") not in ("ok", "neighbors", "empty"),
        "numbered_posts": note.get("numbered_posts"),
    }


def _candidate_identity(cand: Any) -> str:
    identity = getattr(cand, "identity", None)
    if identity is None and isinstance(cand, Mapping):
        identity = cand.get("identity")
    return str(identity or "")


def _candidate_msg_uid(cand: Any) -> str:
    uid = getattr(cand, "msg_uid", None)
    if uid is None and isinstance(cand, Mapping):
        uid = cand.get("msg_uid")
    return str(uid or "")


def _is_self_candidate(cand: Any, current_uid: str) -> bool:
    """候选是不是「当前这条消息本身」。

    回放真实历史时，被回放的消息已经在索引里，FTS 很可能把**它自己**当最相关证据召回；
    把它喂给主回复等于让模型拿问题当资料。所以按 msg_uid 与 identity 两条都判一次。
    """
    if not current_uid:
        return False
    return _candidate_msg_uid(cand) == current_uid or _candidate_identity(cand) == f"msg:{current_uid}"


def _normalize_recall(result: Any) -> tuple[list[Any], dict[str, Any], str | None]:
    """把任意的 L2 返回值归一成 (候选, notes, error)。认得对象 / 映射 / 裸列表三种。"""
    if result is None:
        return [], {"recall_empty_result": True}, "recall_empty_result"
    if isinstance(result, (list, tuple)):
        return list(result), {}, None
    if isinstance(result, Mapping):
        return (
            list(result.get("candidates") or ()),
            dict(result.get("notes") or {}),
            None if result.get("error") is None else str(result.get("error")),
        )
    candidates = getattr(result, "candidates", None)
    notes = getattr(result, "notes", None)
    error = getattr(result, "error", None)
    notes_dict = dict(notes or {})
    # engine.RecallResult 没有 error 字段：它用 notes["fatal"] + ok 表达「整轮检索失败」。
    if error is None and getattr(result, "ok", True) is False:
        error = str(notes_dict.get("fatal") or "recall_failed")[:ERROR_SNIPPET_CHARS]
    return (
        list(candidates or ()),
        notes_dict,
        None if error is None else str(error),
    )


def _split_candidates(candidates: Sequence[Any]) -> dict[str, list[Any]]:
    """按通道分流给 L3：episode 进情景分区、web 进不可信分区、其余进本体资料。"""
    episodes: list[Any] = []
    assets: list[Any] = []
    web: list[Any] = []
    for cand in candidates or ():
        channel = getattr(cand, "channel", None)
        name = getattr(channel, "value", None)
        if name is None and isinstance(cand, Mapping):
            name = cand.get("channel")
        name = str(name or "").strip().lower()
        if name == "episode":
            episodes.append(cand)
        elif name == "web":
            web.append(cand)
        else:
            assets.append(cand)
    return {"episodes": episodes, "assets": assets, "web": web}


def reply_spec(cfg: Any) -> tuple[ProviderSpec | None, str]:
    """挑主回复用哪个 provider：reply.provider > llm.failover_order 首个 > llm.providers[0]。

    能力只能来自配置（§11.1）：配置里没有 provider 就不编一个出来，宁可报 reply_spec_unavailable。
    """
    providers = _cfg(cfg, "llm.providers", []) or []
    mappings = [p for p in providers if isinstance(p, Mapping)] if isinstance(providers, list) else []
    if not mappings:
        return None, "reply_spec_unavailable"
    wanted = str(_cfg(cfg, "reply.provider", "") or "").strip()
    chosen: Mapping[str, Any] | None = None
    if wanted:
        chosen = next(
            (p for p in mappings if str(p.get("provider") or p.get("name") or "") == wanted), None
        )
    else:
        order = _cfg(cfg, "llm.failover_order", []) or []
        for name in (order if isinstance(order, list) else []):
            chosen = next(
                (p for p in mappings if str(p.get("provider") or p.get("name") or "") == str(name)),
                None,
            )
            if chosen is not None:
                break
        if chosen is None:
            chosen = mappings[0]
    if chosen is None:
        return None, "reply_spec_unavailable"
    try:
        return ProviderSpec.from_mapping(chosen), "ok"
    except ValueError:
        return None, "reply_spec_invalid"


def _reply_extra() -> dict[str, Any]:
    """L4 的请求体附加字段：按用途取（reply 目前不关思考链，但开关必须显式写出来）。

    延迟 import：llm.providers 会拉起 httpx，import 本模块不该因此变慢。
    """
    from ..llm.providers import purpose_extra

    return dict(purpose_extra("reply"))


def _renderable_images(packet: Any) -> tuple[tuple[dict[str, Any], ...], list[str]]:
    """挑出 provider 真能渲染的图片（有 url / data / image_url）。

    只剩本地 ref 的图片需要 access/media 先读字节，那是别的分片的事；这里**不假装发了**，
    而是把它们的 ref 记进 notes.l4.images_not_attached（缺口要看得见，不能静默丢图）。
    """
    usable: list[dict[str, Any]] = []
    unattached: list[str] = []
    for image in getattr(packet, "images", ()) or ():
        if isinstance(image, Mapping):
            if image.get("url") or image.get("data") or image.get("image_url"):
                usable.append(dict(image))
                continue
            unattached.append(str(image.get("ref") or image.get("path") or "?"))
        else:
            unattached.append(str(image))
    return tuple(usable), unattached


def _persona_path(cfg: Any) -> Path | None:
    """取人设文件路径。Config 用 cfg.path()（相对仓库根解析）；普通 Mapping 手工解析。"""
    if cfg is None:
        return None
    resolver = getattr(cfg, "path", None)
    if callable(resolver):
        try:
            found = resolver("bot.persona_path")
        except Exception:  # pragma: no cover - 配置视图坏了按「没人设文件」处理
            return None
        return Path(found) if found else None
    raw = _cfg(cfg, "bot.persona_path", None)
    if not raw:
        return None
    path = Path(str(raw))
    return path if path.is_absolute() else (_REPO_ROOT / path)


def load_persona(cfg: Any, *, override: str = "") -> tuple[str, str]:
    """人设正文 + 来源。来源写进 trace，便于排查「这轮怎么像换了个人」。

    优先级：显式注入（deps.persona）> 配置内联 bot.persona > bot.persona_path 指向的文件 > 内置兜底。
    读不到 / 读到空 / 编码坏了都**不报错**：人设是语气问题，不是这一轮能不能回复的前提。
    """
    explicit = str(override or "").strip()
    if explicit:
        return explicit, "deps.persona"
    inline = str(_cfg(cfg, "bot.persona", "") or "").strip()
    if inline:
        return inline, "cfg:bot.persona"
    path = _persona_path(cfg)
    if path is not None:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            text = ""
        if text:
            return text, "file:" + path.name
    return DEFAULT_PERSONA, "builtin_default"


def _send_gate(cfg: Any) -> dict[str, Any]:
    """向 access.sender_safety 要一个「如果真要发会怎样」的拒绝码，**只记录不发送**。

    本仓库不存在发送实现（sender_safety 恒为拒绝）。这个调用是证据：影子模式下 trace 里
    能证明「即便把开关都打开，群发仍然被硬禁」，而不是靠一句注释自证。
    """
    from ..access.sender_safety import SendBlocked, assert_send_allowed

    entry: dict[str, Any] = {"target_scope_type": "group", "would_send": True}
    try:
        assert_send_allowed(cfg, target_scope_type="group")
        # 到不了这里：sender_safety 从不返回「可以发」。真到了就是安全闸被改坏了。
        entry["code"] = "unexpected_allow"
    except SendBlocked as exc:
        entry["code"] = exc.code
    shadow_mode = bool(_cfg(cfg, "bot.shadow_mode", True))
    send_enabled = bool(_cfg(cfg, "bot.send_enabled", False))
    entry["config"] = {"shadow_mode": shadow_mode, "send_enabled": send_enabled}
    if (not shadow_mode) or send_enabled:
        entry["note"] = (
            "配置看起来允许发送（shadow_mode=" + str(shadow_mode)
            + ", send_enabled=" + str(send_enabled)
            + "），但本仓库没有发送实现：本轮仍然不发，只记录 would_send_segments"
        )
    return entry


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

_MATERIAL_SPLIT = re.compile(r"[\r\n；;：:、，,。！？!?（）()\[\]{}【】《》\"“”'‘’]+")
_MATERIAL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}[A-Za-z0-9]")


def _material_texts(raw_values: Sequence[Any]) -> list[str]:
    """保留整段材料，也保留独立的行/字段/短标记，避免紧凑匹配丢失边界。"""
    out: list[str] = []
    seen: set[str] = set()
    def add(value: Any) -> None:
        piece = str(value or "").strip()
        if not piece or len(re.sub(r"[\W_]+", "", piece)) < 4:
            return
        if piece not in seen:
            seen.add(piece)
            out.append(piece)
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            continue
        add(raw)
        for line in raw.splitlines():
            add(line)
            for segment in _MATERIAL_SPLIT.split(line):
                add(segment)
                for word in segment.split():
                    add(word)
        # 像 QK7Z / M7-QX 这样嵌在句中的独立短标记，仍作为单独的私有条目参与重合校验。
        for token in _MATERIAL_TOKEN.findall(raw):
            add(token)
    return out


def _web_private_material(cfg: Any, world: Any, group_scope_id: int, l0: Any, recent: Sequence[Any],
                           candidates: Sequence[Any], *, planner_texts: Sequence[str] = (),
                           planner_complete: bool = False) -> Any:
    """汇总本轮模型可见/已加载的私有材料，交执行端做外发重合校验。

    规则意图只公开查询，不把材料发出；planner_texts 是观察器从首轮及续轮实际发出的
    各次规划请求（含按备用窗口重建的尝试）里记下的全部消息文本，不再用未更新的 L0 推断。
    complete=True 还必须 planner_complete 为真：未核对到真实规划输入就不声明完整。
    """
    from ..search import public_policy
    raw_values: list[Any] = []
    names: set[str] = set()
    for message in [*list(l0.recent or ()), *list(recent or ())]:
        if not isinstance(message, Mapping): continue
        body = str(message.get("text") or message.get("content") or message.get("snippet") or "").strip()
        if body: raw_values.append(body)
        for key in ("sender_name", "sender_display", "speaker"):
            if message.get(key): names.add(str(message[key]))
    for cand in candidates or ():
        for value in (getattr(cand, "title", ""), getattr(cand, "snippet", "")):
            if str(value or "").strip(): raw_values.append(str(value))
    for value in (getattr(l0, "question", ""), getattr(l0, "catalog", ""),
                  getattr(l0, "speaker_card", ""), getattr(l0, "classification_catalog", ""),
                  getattr(l0, "sticker_catalog", ""), *list(getattr(l0, "clues", ()) or ()),
                  *list(planner_texts or ())):
        if isinstance(value, str) and value.strip(): raw_values.append(value)
    texts = _material_texts(raw_values)
    complete = bool(planner_complete is True and any(isinstance(v, str) and v.strip() for v in planner_texts))
    other_groups: set[str] = set()
    try:
        group = world.execute("SELECT name,wx_group_id FROM groups WHERE scope_id=?", (int(group_scope_id),)).fetchone()
        if group is not None:
            if group[0]: names.add(str(group[0]))
            if group[1]: names.add(str(group[1]))
        for row in world.execute("SELECT m.display_name,gm.group_nickname FROM group_members gm JOIN members m ON m.object_id=gm.member_object_id WHERE gm.group_scope_id=? AND gm.active=1", (int(group_scope_id),)).fetchall():
            for value in row:
                if value: names.add(str(value))
        for row in world.execute("SELECT name,wx_group_id FROM groups WHERE scope_id<>?", (int(group_scope_id),)).fetchall():
            for value in row:
                if value: other_groups.add(str(value))
    except Exception:
        # 无法读取身份名单时宁可待确认，不声称完整核验。
        return public_policy.collect_material(texts=texts, names=names, other_groups=other_groups, complete=False)
    secrets: set[str] = set()
    def collect_secrets(value: Any, key: str = "", depth: int = 0) -> None:
        if depth > 6: return
        if isinstance(value, Mapping):
            for k, v in value.items(): collect_secrets(v, str(k), depth + 1)
        elif isinstance(value, (list, tuple)):
            for v in value[:64]: collect_secrets(v, key, depth + 1)
        elif isinstance(value, str) and len(value.strip()) >= 6:
            low = key.casefold()
            if any(word in low for word in ("api_key", "apikey", "authorization", "secret", "password", "token", "credential")):
                secrets.add(value.strip())
    try:
        raw = getattr(cfg, "raw", None)
        collect_secrets(raw if isinstance(raw, Mapping) else cfg)
    except Exception:
        complete = False
    return public_policy.collect_material(texts=texts, names=names, other_groups=other_groups,
                                          credentials=secrets, complete=complete)
def _scope_binding_snapshot(world: Any, account_scope_id: int, group_scope_id: int) -> tuple[Any, ...] | None:
    """当前账号/群/授权关系身份快照；一轮内重新绑定或代次变化都必须中止。"""
    try:
        row = world.execute(
            "SELECT a.scope_id,a.account_id,a.subject_wxid,a.enabled AS account_enabled,"
            " g.scope_id,g.wx_group_id,g.enabled AS group_enabled,ag.state,ag.version"
            " FROM accounts a JOIN groups g ON g.scope_id=?"
            " JOIN account_groups ag ON ag.account_scope_id=a.scope_id AND ag.group_scope_id=g.scope_id"
            " WHERE a.scope_id=?",
            (int(group_scope_id), int(account_scope_id)),
        ).fetchone()
    except Exception:
        return None
    return None if row is None else tuple(row)


def _recheck_scope_authorization(world: Any, account_scope_id: int, group_scope_id: int,
                                baseline: tuple[Any, ...] | None) -> tuple[bool, str]:
    """发起后续检索/编译/L4 前复核账号群授权；撤回、不可验证或重新绑定均拒绝。"""
    try:
        resolved = resolve_scopes(world, account_scope_id=int(account_scope_id),
                                   group_scope_id=int(group_scope_id))
    except Exception:
        return False, "scope_unverifiable"
    if not getattr(resolved, "allowed", False):
        return False, str(getattr(resolved, "code", "") or "scope_denied")
    current = _scope_binding_snapshot(world, account_scope_id, group_scope_id)
    if baseline is None or current is None:
        return False, "scope_unverifiable"
    if current != baseline:
        return False, "scope_rebound"
    return True, ""

def _server_message_ts(world: Any, msg_uid: str, group_scope_id: int) -> int | None:
    """历史 as_of 截止只取服务端原消息行的 ts_ms；不可得时不猜、不回落到当前草案。"""
    if not msg_uid:
        return None
    try:
        row = world.execute("SELECT ts_ms FROM messages WHERE msg_uid=? AND group_scope_id=?",
                            (str(msg_uid), int(group_scope_id))).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    value = row[0]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return int(value)


def _revalidate_classification(deps: TurnDeps, state: dict[str, Any], info: dict[str, Any], stage: str,
                               scope_set: Any = None) -> bool:
    """L3/L4 前复核权限、类版本/开关、对象/父项/来源版本与可见性；只撤失效辅助，保留基础。"""
    snap = state.get("classification_snapshot")
    if not snap or not info.get("selected"):
        return False
    has_aux = any(bool((getattr(c, "provenance", {}) or {}).get("classification_only"))
                  for c in state.get("candidates", []))
    if info.get("withdrawn") and not has_aux:
        return False
    try:
        current, fresh = class_mod.snapshot_still_current(deps.world, snap)
    except Exception:
        current, fresh = False, None
    if current:
        try:
            kept, invalid = class_mod.prune_invalid_auxiliary(
                deps.world, scope_set, snap, state.get("candidates", []))
        except Exception as exc:  # noqa: BLE001 - 复核不可完成则撤全部仅分类辅助
            before = len(state.get("candidates", []))
            state["candidates"] = class_mod.remove_classification_only(state.get("candidates", []))
            info["withdrawn"] = True
            info["withdraw_reason"] = "auxiliary_recheck_failed:" + type(exc).__name__
            info["withdraw_stage"] = stage
            info["pruned_aux"] = int(info.get("pruned_aux", 0)) + (before - len(state["candidates"]))
            info["invalidated_aux"] = list(info.get("invalidated_aux", [])) + [
                {"identity": None, "reason": "recheck_failed:" + type(exc).__name__, "classification_refs": []}]
            info["status"] = "auxiliary_pruned"
            info["aux_used"] = False
            state["classification_used"] = False
            return before != len(state["candidates"])
        if not invalid:
            return False
        state["candidates"] = kept
        info["withdrawn"] = True
        info["withdraw_reason"] = "aux_evidence_invalidated"
        info["withdraw_stage"] = stage
        info["pruned_aux"] = int(info.get("pruned_aux", 0)) + len(invalid)
        info["invalidated_aux"] = list(info.get("invalidated_aux", [])) + invalid
        info["aux_used"] = any(bool((getattr(c, "provenance", {}) or {}).get("classification_only")) for c in kept)
        info["status"] = "auxiliary_pruned"
        info["evidence"] = [
            {"identity": c.identity,
             "classification_refs": c.provenance.get("classification_refs", []),
             "classification_only": bool(c.provenance.get("classification_only")),
             "base_origin": bool(c.provenance.get("base_origin") or not c.provenance.get("classification_only"))}
            for c in kept
            if (getattr(c, "provenance", {}) or {}).get("classification_refs")
            or (getattr(c, "provenance", {}) or {}).get("classification_only")]
        state["classification_used"] = bool(info["aux_used"])
        return True
    before = len(state["candidates"])
    state["candidates"] = class_mod.remove_classification_only(state["candidates"])
    info["withdrawn"] = True
    info["withdraw_reason"] = "classification_changed" if fresh is not None else "classification_unavailable_or_scope_changed"
    info["withdraw_stage"] = stage
    info["removed_candidates"] = before - len(state["candidates"])
    info["status"] = "withdrawn"
    info["aux_used"] = False
    info["fresh_epoch"] = fresh.get("epoch") if isinstance(fresh, dict) else None
    info["fresh_enabled"] = fresh.get("enabled") if isinstance(fresh, dict) else False
    info["evidence_before_withdraw"] = info.get("evidence", [])
    info["evidence"] = [
        {"identity": c.identity,
         "classification_refs": c.provenance.get("classification_refs", []),
         "classification_only": bool(c.provenance.get("classification_only")),
         "base_origin": bool(c.provenance.get("base_origin") or not c.provenance.get("classification_only"))}
        for c in state["candidates"]
        if c.provenance.get("classification_refs") or c.provenance.get("classification_only")]
    info["evidence_after_withdraw"] = [
        {"identity": c.identity, "classification_only": bool(c.provenance.get("classification_only"))}
        for c in state["candidates"]
    ]
    state["classification_used"] = False
    return True


def _revalidate_timed_classification(deps: TurnDeps, state: dict[str, Any], info: dict[str, Any],
                                      stage: str, scope_set: Any = None) -> bool:
    """L3/L4 前按定时指纹+当前授权重验；只撤失效 timed 辅助，保留同源基础并剥离分类标记。"""
    snaps = state.get("timed_snapshots") or {}
    if not snaps:
        return False
    candidates = state.get("candidates", [])
    has_timed = any(bool((getattr(c, "provenance", {}) or {}).get("timed_fingerprint"))
                    or (bool((getattr(c, "provenance", {}) or {}).get("classification_only"))
                        and bool((getattr(c, "provenance", {}) or {}).get("timed_evidence")))
                    for c in candidates)
    timed_info = dict(info.get("timed") or {}) if isinstance(info.get("timed"), Mapping) else {}
    if not has_timed:
        timed_info["status"] = "withdrawn"
        timed_info["withdrawn"] = True
        timed_info["withdraw_stage"] = stage
        info["timed"] = timed_info
        state["timed_snapshots"] = {}
        return False
    try:
        kept, invalid, valid_fps, changed, removed, affected = timed_class_mod.revalidate_timed_candidates(
            deps.world, scope_set, candidates, snaps)
    except Exception as exc:  # noqa: BLE001 - 复核不可完成则撤全部 timed-only 并清标记
        kept = []
        removed = 0; affected = 0
        for cand in candidates:
            prov = dict(getattr(cand, "provenance", {}) or {})
            fp = prov.get("timed_fingerprint")
            if prov.get("classification_only") and prov.get("timed_evidence"):
                removed += 1; affected += 1
                continue
            if fp is not None and not prov.get("classification_only"):
                for key in ("classification_refs", "base_origin", "timed_fingerprint", "timed_evidence"):
                    prov.pop(key, None)
                cand = cand.model_copy(update={"provenance": prov})
                affected += 1
            kept.append(cand)
        invalid = [{"fingerprint": None, "identity": None, "reason": "timed_recheck_failed:" + type(exc).__name__}]
        valid_fps = set()
        changed = affected > 0
    if not changed:
        return False
    state["candidates"] = kept
    state["timed_snapshots"] = {fp: item for fp, item in snaps.items() if fp in valid_fps}
    timed_info["invalidated"] = list(timed_info.get("invalidated") or []) + list(invalid)
    timed_info["withdrawn"] = True
    timed_info["status"] = "withdrawn" if not valid_fps else "partially_pruned"
    timed_info["withdraw_stage"] = stage
    timed_info["pruned"] = int(timed_info.get("pruned", 0)) + int(removed)
    timed_info["affected"] = int(timed_info.get("affected", 0)) + int(affected)
    info["timed"] = timed_info
    info["withdrawn"] = True
    info["withdraw_reason"] = "timed_evidence_invalidated"
    info["withdraw_stage"] = stage
    info["pruned_aux"] = int(info.get("pruned_aux", 0)) + int(affected)
    info["invalidated_aux"] = list(info.get("invalidated_aux") or []) + [
        {"identity": item.get("identity"), "reason": item.get("reason"), "classification_refs": []}
        for item in invalid]
    info["status"] = "auxiliary_pruned"
    info["aux_used"] = any(bool((getattr(c, "provenance", {}) or {}).get("classification_only")) for c in kept)
    info["evidence"] = [
        {"identity": c.identity,
         "classification_refs": (getattr(c, "provenance", {}) or {}).get("classification_refs", []),
         "classification_only": bool((getattr(c, "provenance", {}) or {}).get("classification_only")),
         "base_origin": bool((getattr(c, "provenance", {}) or {}).get("base_origin")
                             or not (getattr(c, "provenance", {}) or {}).get("classification_only"))}
        for c in kept
        if (getattr(c, "provenance", {}) or {}).get("classification_refs")
        or (getattr(c, "provenance", {}) or {}).get("classification_only")]
    state["classification_used"] = bool(info["aux_used"])
    return True

def run_turn(request: TurnRequest, *, deps: TurnDeps) -> TurnResult:
    """跑完一轮。顺序固定，任何失败都在 TurnResult 里说清楚，不抛给调用方。

    参数：request 是入站消息与轮次上下文；deps 是连接 / 配置 / client / 检索 / 时钟。
    返回：TurnResult（status + reason_code + reply + trace …）。
    失败语义：LLMError 一族 -> status="error" + 该异常的 code；作用域拒绝 -> status="error"
              + ScopeDenied.code；其余异常属实现缺陷，原样抛出（测试要能炸出来）。
    """
    trace_id = new_trace_id()
    with events.bind(deps.runtime, trace=trace_id):
        try:
            return _run_turn(request, deps, trace_id)
        except Exception:
            events.emit("群回复", "本轮处理意外中止", level="ERROR")
            raise


def _run_turn(request, deps, trace_id):
    observer = settings = None
    base_cfg = deps.cfg
    clock = _make_clock(deps.clock)
    timings: dict[str, int] = {name: 0 for name in STAGES}
    notes: dict[str, Any] = {}
    state: dict[str, Any] = {
        "plan": None,
        "packet": None,
        "candidates": [],
        "recall_notes": {},
        "recall_error": None,
        "usage": {},
        "attempts": [],
        "sticker": {},
        "classification_used": False,
        "classification_snapshot": None,
        "timed_snapshots": {},
    }

    message: Mapping[str, Any] = dict(request.message or {})
    msg_uid = str(message.get("msg_uid") or "")
    group_scope_id = _resolve_group_scope_id(deps.world, message, notes)
    account_scope_id = _resolve_account_scope_id(deps.world, message, deps, notes)
    server_message_ts = _server_message_ts(deps.world, msg_uid, int(group_scope_id)) if group_scope_id is not None else None
    events.identify(account_scope_id, group_scope_id)
    now_ms = int(request.now_ms or 0) or int(message.get("ts_ms") or 0) or _wall_ms()
    finished = {"ms": now_ms}

    def _finish(
        status: str,
        reason_code: str,
        *,
        reply: postprocess.CleanedReply | None = None,
        error: str | None = None,
        question: str = "",
        would_send: tuple[str, ...] = (),
    ) -> TurnResult:
        """统一出口：在这里拼 TurnTrace，保证每条路径都有完整 trace（含 skip 与 error）。"""
        packet = state["packet"]
        if observer is not None and observer.calls:
            notes["calls"] = observer.calls
        snapshot = _config_snapshot(base_cfg)
        if isinstance(snapshot.get("values"),dict):
            snapshot["values"]={k:v for k,v in snapshot["values"].items()
                                if not k.startswith(("llm.discovered","llm.managed"))}
        # Private prompt text is opt-in and has a separate retention policy.
        if isinstance(snapshot.get("values"), Mapping):
            snapshot = dict(snapshot, values={
                key: value for key, value in snapshot["values"].items()
                if key not in ("bot.persona", "router.guidance", "router.search_guidance", "web_search.approved_queries")
                and not key.startswith("web_search.approved_queries.")
            })
        trace = TurnTrace(
            trace_id=trace_id,
            ts_ms=now_ms,
            finished_ms=finished["ms"],
            group_scope_id=group_scope_id,
            account_scope_id=account_scope_id,
            msg_uid=msg_uid,
            status=status,
            reason_code=reason_code,
            plan_summary=plan_summary(state["plan"]),
            recall_summary=recall_summary(
                state["candidates"],
                notes=state["recall_notes"],
                error=state["recall_error"],
            ),
            packet_summary=packet.trace_summary() if packet is not None else {},
            usage=dict(state["usage"]),
            timings=dict(timings),
            attempts=(
                [dict(item, stage=c["purpose"]) for c in observer.calls for item in c.get("attempts",())]
                if observer and any(c.get("attempts") for c in observer.calls)
                else list(state["attempts"])
            ),
            notes=dict(notes),
            config_snapshot=snapshot,
            reply_summary=reply_summary(reply),
        )
        if deps.persist_trace and deps.world is not None:
            # 落库失败不改写这一轮的结论：回复已经算出来了，观测失败是运维问题。
            try:
                from .trace import persist

                persist(deps.world, trace)
                trace.notes["persist"] = {"ok": True}
                if observer and observer.capture:
                    try:
                        observer.persist(deps.world, trace, packet, reply, state["plan"])
                    except Exception:
                        trace.notes["context_recording"] = "unavailable"
            except Exception as exc:
                trace.notes["persist"] = {"ok": False, "error": _error_snippet(exc)}
        title = {STATUS_SKIPPED: "本轮跳过回复", STATUS_ERROR: "本轮回复失败",
                 STATUS_REPLIED: "回复已生成 · 影子模式，未发群"}[status]
        events.emit("群回复", title, level="ERROR" if status == STATUS_ERROR else "INFO",
                    account=account_scope_id, room=group_scope_id,
                    metrics={"总耗时":f"{sum(timings.values())} ms", "回复字数":len(reply.text) if reply else None,
                             "分段":len(would_send) if would_send else None,
                             "追踪":"已保存" if trace.notes.get("persist",{}).get("ok") else "未保存"})
        return TurnResult(
            status=status,
            reason_code=reason_code,
            reply=reply,
            plan=state["plan"],
            packet=packet,
            packet_summary=trace.packet_summary,
            candidates=len(state["candidates"]),
            usage=dict(state["usage"]),
            timings=dict(timings),
            trace=trace,
            error=error,
            question=question,
            would_send_segments=would_send,
            notes=trace.notes,
            sticker=state["sticker"],
        )

    # ── 1 准入：不回复就当场结束，一个模型都不许调（§10.1 之前的准入门）
    reply_names, require_mention = _gate_settings(deps.cfg)
    if deps.world is not None and group_scope_id is not None:
        try:
            policy = room_policy.effective(deps.world, group_scope_id, reply_names, require_mention)
        except ValueError:
            return _finish(STATUS_SKIPPED, "room_policy_unavailable")
        if policy["paused"]:
            return _finish(STATUS_SKIPPED, "room_paused")
        if int(message.get("ts_ms") or 0) <= policy["resume_after_ms"] and policy["resume_after_ms"]:
            return _finish(STATUS_SKIPPED, "before_resume")
        reply_names, require_mention = policy["names"], policy["require_mention"]
    started = clock()
    try:
        decision = gate_mod.evaluate_incoming(
            dict(message),
            reply_names=reply_names,
            require_mention=require_mention,
            is_group=bool(request.is_group),
            recent_uids=request.recent_uids,
        )
    finally:
        timings["gate"] = _elapsed_ms(started, clock())
    notes["gate"] = {
        "reason_code": decision.reason_code,
        "should_reply": decision.should_reply,
        "at_names": list(decision.at_names),
        "question_chars": len(decision.question or ""),
    }
    if not decision.should_reply:
        return _finish(STATUS_SKIPPED, decision.reason_code)

    question = decision.question or message_view(message.get("content")).text

    # 作用域解析不出来 = 这一轮不该我们说话（不是缺陷）：记 skipped + 稳定原因码，绝不猜一个 id 出来。
    if group_scope_id is None:
        return _finish(STATUS_SKIPPED, "group_not_found",
                       error="消息与 groups 表都给不出 group_scope_id（先迁移/建群作用域）",
                       question=question)
    if account_scope_id is None:
        return _finish(STATUS_SKIPPED, "account_not_found",
                       error="world.db 里没有可用账号作用域（accounts 无启用行）",
                       question=question)

    # ── 2 L0：确定性预热（作用域 / 说话人卡 / 近邻 / 目录 / Trie 命中）
    # Read one authorized profile before sizing L0. Do not switch windows during a retry.
    settings = preferences.safe_resolve(deps.cfg, deps.world, account_scope_id, group_scope_id, notes)
    if settings:
        deps = replace(deps, cfg=settings["config"])
    started = clock()
    try:
        client_before_ms = int(message.get("ts_ms") or 0)
        before_ms = server_message_ts if server_message_ts is not None else client_before_ms
        trigger_msg_uid = str(message.get("msg_uid") or "")
        reply_count = timeline.message_limit(_cfg(deps.cfg, "context.recent_message_count", 100))
        l0 = _read_context(deps, message, question, account_scope_id, group_scope_id,
                           before_ms, trigger_msg_uid, reply_count, notes)
    except ScopeDenied as exc:
        # 作用域被拒 = 明确「不该答」（群停用 / 账号未接群 / 行不存在）。
        # 按 skipped 记（不是 error）：在线路径必须拒绝、不降级、不猜，但拒绝本身不是故障。
        # 计时要在这里先落：return 的表达式先求值，finally 要等 _finish 之后才跑。
        timings["l0"] = _elapsed_ms(started, clock())
        notes["l0"] = {"scope_denied": exc.code, "message": _error_snippet(exc)}
        return _finish(STATUS_SKIPPED, exc.code, error=_error_snippet(exc), question=question)
    finally:
        timings["l0"] = _elapsed_ms(started, clock())
    notes.setdefault("l0", {}).update({
        "recent": len(l0.recent),
        "speaker_card_chars": len(l0.speaker_card or ""),
        "catalog_chars": len(l0.catalog or ""),
        "trie_hits": len(l0.trie_hits),
        "refers_back": bool(l0.refers_back),
    })

    scope_baseline = _scope_binding_snapshot(deps.world, account_scope_id, group_scope_id)

    events.emit("群回复", "近期对话与引用准备完成", account=account_scope_id, room=group_scope_id,
                metrics={"近期":len(l0.recent), "当前问题字数":len(question), "耗时":f'{timings["l0"]} ms'})
    invoke = _as_call(deps.call)
    if invoke is not None:
        observer = recording.Observation(
            deps.call, invoke, deps.cfg, settings,
            bool(settings and settings["value"]["capture"] and deps.persist_trace),
            guard=deps.guard,
        )
    call = observer

    try:
        offered_stickers = sticker_selection.prepare(
            deps.world, account_scope_id, group_scope_id, message, now_ms=now_ms,
        )
    except (ValueError, sqlite3.Error):
        offered_stickers = {"status": "unavailable", "candidates": []}
    notes["sticker"] = {"status": offered_stickers["status"],
                        "offered": len(offered_stickers.get("candidates", [])),
                        "omitted": offered_stickers.get("omitted", 0)}

    # ── 3 L1：极轻路由（失败走 fallback_plan，绝不把整轮拖崩）
    # 分类目录是可选的：无类/关开关时，不改变旧输入、不追加调用。
    experiment_disabled = bool(getattr(deps, "disable_published_classifications", False))
    requested_mode = str(getattr(request, "classification_mode", "current") or "current")
    classification_mode = requested_mode if requested_mode in ("current", "as_of") else "invalid"
    as_of_ms: int | None = None
    history_error: str | None = None
    if classification_mode == "invalid":
        history_error = "invalid_classification_mode"
    elif classification_mode == "as_of":
        as_of_ms = server_message_ts
        if as_of_ms is None:
            history_error = "as_of_message_not_found"
    if classification_mode == "as_of" and history_error is None:
        object_knowledge = "as_of_filtered_current_state"
    elif classification_mode == "current":
        object_knowledge = "current"
    else:
        object_knowledge = "current_base_path_not_historical"
    classification_snapshot = None
    observed_snapshot: Mapping[str, Any] | None = None
    classification_entries: list[dict[str, Any]] = []
    classification_info: dict[str, Any] = {
        "status": "not_used", "enabled": False, "epoch": 0, "offered": [], "selected": [],
        "catalog_queries": [], "catalog_added": [], "continuations": 0, "model_calls": 0,
        "invalid_refs": [], "needs": {}, "aux_added": 0, "aux_used": False,
        "metadata_checked": 0, "lookups": 0, "withdrawn": False, "reasons": [],
        "mode": classification_mode, "knowledge_mode": "as_of" if classification_mode == "as_of" else "current",
        "as_of_ms": as_of_ms, "history_mode_supported": None if classification_mode == "current" else False,
        "object_knowledge": object_knowledge,
        "history_complete": False if classification_mode == "as_of" else None,
        "pruned_aux": 0, "invalidated_aux": [],
        "timed": {"status": "not_used", "added": 0, "snapshots": 0, "checked": 0,
                  "reasons": [], "invalidated": [], "withdrawn": False},
    }
    notes["classification"] = classification_info
    started = clock()
    route_result = None
    l1_error: str | None = None
    try:
        if call is None:
            l1_error = "router_call_missing"
        else:
            try:
                clues = _planner_clues(deps, l0, before_ms, trigger_msg_uid, notes["l0"])
                events.emit("规划", "已取粗检索线索，准备语义判断", metrics={"线索":len(clues)})
                asof_blocked = classification_mode == "invalid" or (classification_mode == "as_of" and bool(history_error))
                if experiment_disabled:
                    asof_blocked = True
                    snapshot = {"available": False, "enabled": False, "epoch": 0, "classes": [], "reason": "experiment_disabled"}
                    classification_info.update(status="disabled", enabled=False, epoch=0,
                                               reasons=["experiment_disabled"], history_mode_supported=False)
                    if classification_mode == "as_of":
                        classification_info["object_knowledge"] = "current_base_path_not_historical"
                        classification_info["history_complete"] = False
                elif asof_blocked:
                    snapshot = {"available": False, "enabled": False, "epoch": 0, "classes": [], "reason": history_error}
                    if classification_mode == "as_of":
                        classification_info.update(status="unsupported_history", enabled=False, epoch=0,
                                                   reasons=[str(history_error)], history_mode_supported=False,
                                                   object_knowledge="current_base_path_not_historical",
                                                   history_complete=False)
                    else:
                        classification_info.update(status="unavailable", enabled=False, epoch=0,
                                                   reasons=[str(history_error)], history_mode_supported=False)
                else:
                    try:
                        snapshot = class_mod.registry.snapshot_for_turn(
                            deps.world, account_scope_id, group_scope_id,
                            mode=classification_mode, as_of_ms=as_of_ms)
                    except Exception as exc:  # noqa: BLE001 - 分类辅助是可选支路，快照异常只降级为不可用
                        snapshot = {"available": False, "schema_ready": False, "enabled": False,
                                    "epoch": 0, "classes": [],
                                    "reason": "classification_snapshot_failed:" + type(exc).__name__}
                    if classification_mode == "as_of":
                        supported = bool(snapshot.get("available"))
                        classification_info["history_mode_supported"] = supported
                        classification_info["object_knowledge"] = ("as_of_filtered_current_state" if supported
                                                                    else "current_base_path_not_historical")
                        classification_info["history_complete"] = False
                        if snapshot.get("limitations"):
                            classification_info["history_limitations"] = list(snapshot.get("limitations"))
                observed_snapshot = snapshot
                if snapshot.get("available") and snapshot.get("enabled") and snapshot.get("classes"):
                    classification_snapshot = snapshot
                    state["classification_snapshot"] = snapshot
                    recent_text = [str(m.get("text") or "")[:160] for m in l0.recent[-4:] if not m.get("is_self")]
                    terms = list(_class_tokens(" ".join([question, *clues, *recent_text])))[:80]
                    classification_entries = class_mod.initial_entries(snapshot, terms)
                    if classification_entries:
                        classification_info.update(status="catalog_offered", enabled=True,
                            epoch=int(snapshot["epoch"]),
                            offered=[{"class_id": e["class_id"], "version": e["version"],
                                      "name": e["definition"]["name"]} for e in classification_entries])
                        l0_for_plan = replace(l0, clues=clues,
                            sticker_catalog=sticker_selection.prompt(offered_stickers),
                            classification_catalog=class_mod.format_catalog(classification_entries),
                            classification={"epoch": int(snapshot["epoch"]), "offered": len(classification_entries)})
                    else:
                        classification_info.update(status="catalog_empty", enabled=True,
                                                   epoch=int(snapshot["epoch"]), reasons=["no_class_entries"])
                        l0_for_plan = replace(l0, clues=clues, sticker_catalog=sticker_selection.prompt(offered_stickers))
                elif not asof_blocked:
                    if snapshot.get("available") and not snapshot.get("enabled"):
                        classification_info.update(status="disabled", enabled=False,
                                                   epoch=int(snapshot.get("epoch") or 0), reasons=["assistive_disabled"])
                    elif snapshot.get("available"):
                        classification_info.update(status="no_published_classes", enabled=True,
                                                   epoch=int(snapshot.get("epoch") or 0), reasons=["no_published_classes"])
                    else:
                        classification_info.update(status="unavailable", enabled=False,
                                                   reasons=[str(snapshot.get("reason") or "unavailable")])
                    l0_for_plan = replace(l0, clues=clues, sticker_catalog=sticker_selection.prompt(offered_stickers))
                else:
                    l0_for_plan = replace(l0, clues=clues, sticker_catalog=sticker_selection.prompt(offered_stickers))
                call.router_input = l0_for_plan
                route_result = route(l0_for_plan, cfg=deps.cfg, call=call)
                classification_info["model_calls"] = 1
                classification_info["first_call_usage"] = usage_summary(route_result.usage)
                first_route = route_result
                queries = tuple(route_result.plan.class_catalog_queries or ()) if route_result.plan is not None else ()
                if classification_entries and not route_result.degraded and queries:
                    classification_info["catalog_queries"] = list(queries)
                    extra_entries = class_mod.expand_entries(snapshot, classification_entries, queries)
                    classification_info["catalog_added"] = [
                        {"class_id": e["class_id"], "version": e["version"], "name": e["definition"]["name"]}
                        for e in extra_entries]
                    if extra_entries:
                        combined = classification_entries + extra_entries
                        classification_info["continuations"] = 1
                        continuation_l0 = replace(l0_for_plan,
                            classification_catalog=class_mod.format_catalog(combined),
                            classification={"epoch": int(snapshot["epoch"]), "offered": len(combined),
                                            "continuation": True})
                        call.router_input = continuation_l0
                        second = route(continuation_l0, cfg=deps.cfg, call=call)
                        classification_info["model_calls"] = 2
                        classification_info["continuation_usage"] = usage_summary(second.usage)
                        if second.plan is not None and not second.degraded:
                            classification_entries = combined
                            classification_info["offered"] = [
                                {"class_id": e["class_id"], "version": e["version"],
                                 "name": e["definition"]["name"]} for e in combined]
                            route_result = replace(second, plan=second.plan.model_copy(
                                update={"class_catalog_queries": ()}))
                        else:
                            classification_info["reasons"].append("continuation_failed")
                            classification_info["continuations"] = 0
                            route_result = replace(first_route, plan=first_route.plan.model_copy(
                                update={"class_catalog_queries": ()}))
                    else:
                        classification_info["reasons"].append("catalog_query_no_new")
                        route_result = replace(first_route, plan=first_route.plan.model_copy(
                            update={"class_catalog_queries": ()}))
                elif route_result.plan is not None and route_result.plan.class_catalog_queries:
                    route_result = replace(route_result, plan=route_result.plan.model_copy(
                        update={"class_catalog_queries": ()}))
            except LLMError as exc:
                # route() 自己按 G2 兜底；万一有 LLMError 漏出来，这里再兜一层。
                l1_error = exc.code
                state["attempts"].append({
                    "stage": "l1_router", "ok": False, "reason_code": exc.code,
                    "message": _error_snippet(exc),
                })
    finally:
        timings["l1"] = _elapsed_ms(started, clock())

    if experiment_disabled and route_result is not None and route_result.plan is not None and route_result.plan.needs:
        stripped_needs = tuple(n.model_copy(update={"class_refs": ()}) if getattr(n, "class_refs", ()) else n
                               for n in route_result.plan.needs)
        route_result = replace(route_result, plan=route_result.plan.model_copy(update={"needs": stripped_needs}))
    # 模型引用只在已展示的同一快照内有效；空快照/未展示目录同样剔除并留因，只撤该项辅助，不改普通需求。
    if route_result is not None:
        ref_snapshot = observed_snapshot if isinstance(observed_snapshot, Mapping) else {"classes": []}
        filtered_plan, invalid_refs, _counts = class_mod.filter_plan_refs(
            route_result.plan, ref_snapshot, classification_entries)
        classification_info["invalid_refs"] = invalid_refs
        if invalid_refs:
            route_result = replace(route_result, plan=filtered_plan, repairs=tuple(
                dict.fromkeys([*route_result.repairs, "dropped_invalid_class_ref"])))
            notes["l1_repairs_class"] = list(invalid_refs)
    if route_result is not None:
        classification_info["selected"] = [
            {"class_id": int(ref.class_id), "version": int(ref.version), "need": need.key}
            for need in (route_result.plan.needs or ()) for ref in need.class_refs]
    elif classification_info["status"] == "catalog_offered":
        classification_info["status"] = "plan_unavailable"

    if route_result is not None:
        plan = route_result.plan
        planned = (observer.router_note if observer else None) or route_result.notes or {}
        notes["l1"] = {
            "route": plan.route,
            "reason_code": plan.reason_code,
            "degraded": route_result.degraded,
            "repairs": list(route_result.repairs),
            "needs": None if plan.needs is None else len(plan.needs),
            "context": {k: planned[k] for k in
                        ("quote_status", "quoted_uids", "bot_context", "clues_kept", "recent_kept",
                         "planner_only", "numbered_posts", "sticker_catalog_visible")
                        if k in planned},
            "est_input_tokens": planned.get("est_input_tokens"),
        }
        state["usage"]["l1"] = usage_summary(route_result.usage)
        l1_reason = str((route_result.notes or {}).get("degrade_reason") or "") or None
    else:
        code = l1_error or "router_call_missing"
        plan = fallback_plan(question, reason=code)
        notes["l1"] = {"route": plan.route, "reason_code": plan.reason_code, "degraded": True}
        l1_reason = code
    state["plan"] = plan
    events.emit("规划", "规划未完成，已降级" if notes["l1"]["degraded"] else "语义规划完成",
                level="WARNING" if notes["l1"]["degraded"] else "INFO",
                metrics={"耗时":f'{timings["l1"]} ms', "需求":len(plan.needs or ()),
                         "公开搜索":"需要" if plan.need_web else "无需"})

    scope_ok, scope_code = _recheck_scope_authorization(deps.world, account_scope_id, group_scope_id, scope_baseline)
    if not scope_ok:
        notes["scope_recheck"] = {"allowed": False, "code": scope_code, "stage": "pre_l2"}
        return _finish(STATUS_SKIPPED, scope_code, error="账号或群授权在检索前已撤回或无法核实", question=question)

    # ── 4 L2：召回（异常只记录，不中断；召回坏了不等于这一轮不该说话）
    started = clock()
    recent = timeline.window(l0.recent, reply_count)
    recall_notes: dict[str, Any] = {}
    recall_error: str | None = None
    selection_counts = {"exact_reviewed": 0, "exact_excluded": 0,
                        "collection_requested": 0, "collection_applied": 0, "collection_conflicts": 0,
                        "collection_terms_removed": 0,
                        "weak_message_matches_dropped": 0, "unanchored_expansions": 0, "reply_overflow": 0}
    try:
        recall_call = deps.recall if deps.recall is not None else _engine_recall_call(deps)
        local_plans = plan.local_plans()
        if not local_plans:
            recall_notes["decision"] = "web_only" if plan.need_web else "no_lookup"
        elif recall_call is None:
            recall_notes = {"recall_unavailable": "既没有注入 recall，search.engine 也没提供 run_recall"}
            recall_error = REASON_RECALL_UNAVAILABLE
        else:
            candidates = []
            details = {}
            chapter_batches = []
            needs = {n.key: n for n in plan.needs or ()}
            events.emit("检索", "开始群内细检索", metrics={"查询":len(local_plans)})
            for key, local in local_plans:
                need = needs.get(key)
                query = _build_recall_request(
                    before_ms=before_ms, trigger_msg_uid=trigger_msg_uid, plan=local,
                    question=question, group_scope_id=group_scope_id, scope_set=l0.scope_set,
                    now_ms=now_ms, deps=deps, reply_subject=need.reply_subject if need else "",
                    exclude_collections=need.grounded_exclusions(question, recent) if need else ())
                try:
                    batch, detail, error = _normalize_recall(recall_call(query))
                except Exception as exc:
                    batch, detail, error = [], {"channel_error": _error_code(exc)}, _error_code(exc)
                if need and need.exclude_collections:
                    detail["collection_requested"] = len(need.exclude_collections)
                if key in needs and all(isinstance(c, RecallCandidate) for c in batch):
                    if needs[key].chapter_order is not None and not error:
                        chapter_batches.append((key, query, tuple(batch)))
                    detail["before_selection"] = len(batch)
                    batch = select_for_need(needs[key], batch, peers=plan.needs, audit=detail,
                                            question=question, recent=recent)
                    for metric in selection_counts:
                        selection_counts[metric] += detail.get(metric, 0)
                    detail["after_selection"] = len(batch)
                candidates.extend(batch)
                details[key] = detail
                recall_error = recall_error or error
            base_count = len(candidates)
            classification_info["base_candidates"] = base_count
            # 类内补查是可选的独立失败域；基础候选与后续外部搜索不因它重建或清空。
            if classification_snapshot is not None and plan.needs and any(n.class_refs for n in plan.needs):
                base_snapshot = list(candidates)
                total_refs = max(1, sum(len(n.class_refs or ()) for n in plan.needs))
                aux_budget = class_mod.AuxiliaryBudget()
                aux_budget.metadata_slots = total_refs; aux_budget.metadata_slots_left = total_refs
                aux_budget.extra_slots = total_refs; aux_budget.extra_slots_left = total_refs
                aux_all: list[Any] = []
                try:
                    local_by_key = {k: local for k, local in local_plans}
                    for need in plan.needs:
                        if not need.class_refs:
                            continue
                        local = local_by_key.get(need.key)
                        if local is None:
                            classification_info["needs"][need.key] = {"need": need.key, "added": 0,
                                "reasons": ["no_local_plan_for_class"]}
                            continue
                        aux_batch, aux_diag = class_mod.auxiliary_for_need(
                            deps.world, classification_snapshot, l0.scope_set, need, local, recall_call,
                            before_ms=before_ms, trigger_msg_uid=trigger_msg_uid, budget=aux_budget,
                            plan=plan, question=question, base_candidates=base_snapshot, needs=plan.needs,
                            timed_before_ms=server_message_ts if server_message_ts is not None else 0)
                        aux_all.extend(aux_batch)
                        classification_info["needs"][need.key] = aux_diag
                    if aux_all:
                        candidates = class_mod.merge_with_base(candidates, aux_all)
                    classification_info.update(aux_added=aux_budget.added_total, aux_used=bool(aux_all),
                        lookups=aux_budget.lookup_count, metadata_checked=aux_budget.metadata_checked,
                        status="auxiliary_found" if aux_all else "auxiliary_empty")
                    classification_info["evidence"] = [
                        {"identity": c.identity,
                         "classification_refs": c.provenance.get("classification_refs", []),
                         "classification_only": bool(c.provenance.get("classification_only")),
                         "base_origin": bool(c.provenance.get("base_origin") or not c.provenance.get("classification_only"))}
                        for c in candidates
                        if c.provenance.get("classification_refs") or c.provenance.get("classification_only")]
                    used_fps: set[str] = set()
                    for c in candidates:
                        p = getattr(c, "provenance", {}) or {}
                        fp = p.get("timed_fingerprint")
                        if isinstance(fp, str) and (p.get("timed_evidence") or p.get("classification_refs")):
                            used_fps.add(fp)
                    used_snapshots = {fp: item for fp, item in aux_budget.timed_snapshots.items() if fp in used_fps}
                    state["timed_snapshots"] = used_snapshots
                    timed_diags = [d.get("timed") for d in classification_info["needs"].values()
                                   if isinstance(d, dict) and isinstance(d.get("timed"), dict)]
                    classification_info["timed"] = {
                        "status": "selected" if used_snapshots else "empty",
                        "added": sum(int(t.get("added", 0)) for t in timed_diags),
                        "checked": sum(int(t.get("checked", 0)) for t in timed_diags),
                        "snapshots": len(used_snapshots),
                        "reasons": list(dict.fromkeys(r for t in timed_diags for r in (t.get("reasons") or []))),
                        "invalidated": [], "withdrawn": False, "withdraw_stage": None,
                    }
                    state["classification_used"] = bool(aux_all)
                except Exception as aux_exc:  # noqa: BLE001 - 辅助阶段整段隔离，保留基础
                    candidates = base_snapshot
                    aux_all = []
                    classification_info.update(aux_added=0, aux_used=False, status="auxiliary_failed",
                        lookups=aux_budget.lookup_count, metadata_checked=aux_budget.metadata_checked)
                    classification_info["reasons"].append("aux_stage_failed:" + type(aux_exc).__name__)
                    classification_info.pop("evidence", None)
                    state["classification_used"] = False
                    state["timed_snapshots"] = {}
                    classification_info["timed"] = {"status": "failed", "added": 0, "snapshots": 0,
                                                   "checked": 0, "reasons": ["aux_stage_failed:" + type(aux_exc).__name__],
                                                   "invalidated": [], "withdrawn": False, "withdraw_stage": None}
            recall_notes = details["legacy"] if plan.needs is None else {"by_need": details}
            if chapter_batches:
                candidates.extend(extend_chapters(deps.world, deps.index, plan, chapter_batches, candidates, recall_notes))
                if info := recall_notes.get("chapters"):
                    events.emit("检索", "核对指定章节", level="WARNING" if info["errors"] else "INFO",
                                metrics={"场景补入":info["direct"], "跨章查找":info["lookups"],
                                         "关联补入":info["linked"], "异常":info["errors"]})
            recall_notes["decision"] = "fallback" if plan.route == "fallback" else "lookup"
            # 剔除当前消息自己（历史回放必然自命中；线上也防「消息已入库后又被召回当证据」）
            current_uid = str(message.get("msg_uid") or "")
            if current_uid and candidates:
                kept = [c for c in candidates if not _is_self_candidate(c, current_uid)]
                if len(kept) != len(candidates):
                    recall_notes["dropped_self_message"] = len(candidates) - len(kept)
                    recall_notes["dropped_self_uid"] = current_uid
                candidates = kept
            state["candidates"] = candidates
    except Exception as exc:  # noqa: BLE001 - L2 是外部注入件，任何异常都只降级不中断
        state["candidates"] = []
        recall_error = _error_code(exc)
        recall_notes = {"channel_error": _error_code(exc), "channel_error_detail": _error_snippet(exc)}
    web_config=_cfg(deps.cfg, "web_search", {})
    web_client=deps.web_search
    if plan.need_web and web_client is None:
        try:
            from ..search.public_providers import for_group, for_policy_group
            legacy = for_group(base_cfg, deps.world, account_scope_id, group_scope_id)
            # 旧精确公开词模式优先兼容；只有当前群没有精确授权词时才使用新策略。
            legacy_cfg = legacy.runtime_config() if legacy is not None else {}
            legacy_allowed = (legacy_cfg.get("approved_queries") or {}).get(str(group_scope_id)) or []
            if legacy is not None and isinstance(legacy_allowed, (list, tuple)) and legacy_allowed:
                web_client = legacy; web_config = legacy_cfg
            else:
                policy_client = for_policy_group(
                    base_cfg, deps.world, account_scope_id, group_scope_id,
                    allow_model_network=True,
                )
                if policy_client is not None and policy_client.available:
                    web_client = policy_client; web_config = policy_client.runtime_config()
                elif legacy is not None:
                    web_client = legacy; web_config = legacy_cfg
        except Exception:
            # A bad private profile must not enable any default provider or prevent a group reply.
            events.emit("公开搜索","账号搜索设置不可读，本轮不外发。",level="WARNING")
            web_config,web_client={},None
    if deps.guard:
        deps.guard()
    web_material = None
    if isinstance(web_config, Mapping) and web_config.get("mode") == "public_policy":
        planner_texts = tuple(getattr(observer, "router_material", ()) or ())
        planner_complete = bool(
            observer is not None
            and getattr(observer, "router_material_complete", False) is True
            and getattr(observer, "router_visible", ())
        )
        web_material = _web_private_material(
            base_cfg, deps.world, group_scope_id, l0, recent, state["candidates"],
            planner_texts=planner_texts, planner_complete=planner_complete,
        )
    web, web_report = search_public(plan, group=group_scope_id, config=web_config,
                                    search=web_client, guard=deps.guard, material=web_material)
    if state["candidates"] and (engine := _engine()) is not None:
        state["candidates"] = engine.link_visible_sources(
            deps.world, l0.scope_set, recent, state["candidates"], before_ms=before_ms, notes=recall_notes,
        )
    state["candidates"].extend(web)
    notes["web"] = web_report
    timings["l2"] = _elapsed_ms(started, clock())
    if recall_error and "channel_error" not in recall_notes:
        recall_notes["channel_error"] = recall_error
    if recall_error:
        # 顶层也放一份：运维首先看的是「这轮为什么没有资料」，不该让人翻三层 notes。
        notes["channel_error"] = recall_error
    events.emit("检索", "检索通道异常" if recall_error else "检索阶段结束",
                level="WARNING" if recall_error else "INFO",
                metrics={"候选":len(state["candidates"]), "搜索调用":web_report.get("calls"),
                         "耗时":f'{timings["l2"]} ms'})
    state["recall_notes"] = recall_notes
    state["recall_error"] = recall_error
    notes["recall"] = {
        "decision": recall_notes.get("decision", "unavailable"),
        "count": len(state["candidates"]),
        "error": recall_error,
        "tier_a": sum(1 for c in state["candidates"] if str(getattr(c, "tier", "B")) == "A"),
    }
    # 自命中剔除数提到顶层：这是「召回到底有没有把问题当资料」的直接证据，运维页第一眼要看
    if recall_notes.get("dropped_self_message"):
        notes["recall"]["dropped_self_message"] = recall_notes["dropped_self_message"]
        notes["recall"]["dropped_self_uid"] = recall_notes.get("dropped_self_uid", "")

    # ── 5 L3：编译（不设预算、不静默裁剪；只由图片张数这个维度截）
    started = clock()
    scope_ok, scope_code = _recheck_scope_authorization(deps.world, account_scope_id, group_scope_id, scope_baseline)
    if not scope_ok:
        notes["scope_recheck"] = {"allowed": False, "code": scope_code, "stage": "pre_l3"}
        return _finish(STATUS_SKIPPED, scope_code, error="账号或群授权在编译前已撤回或无法核实", question=question)
    static_changed = _revalidate_classification(deps, state, classification_info, "pre_l3", l0.scope_set)
    timed_changed = _revalidate_timed_classification(deps, state, classification_info, "pre_l3", l0.scope_set)
    if static_changed or timed_changed:
        notes["recall"]["count"] = len(state["candidates"])
    split = _split_candidates(state["candidates"])
    compile_notes: dict[str, Any] = {"l2": dict(recall_notes), "recent_configured": reply_count, **selection_counts}
    if notes["l0"].get("coarse") == "neighbors":
        kept = notes["l1"].get("context", {}).get("clues_kept", 0)
        compile_notes["neighbor_ids"] = notes["l0"]["coarse_ids"][:kept]
    if recall_error:
        compile_notes["l2_error"] = recall_error
    if settings:
        deps = replace(deps, cfg=settings["stages"]["reply"])
    customized = settings["value"]["persona"] if settings else ""
    persona, persona_source = load_persona(deps.cfg, override=deps.persona or customized)
    if customized and not deps.persona:
        persona_source = "studio:v" + str(settings["revision"])
    if settings:
        persona=preferences.reply_instructions(persona,settings["value"])
    persona=preferences.render_persona(persona,now_ms)
    notes["l3"] = {"persona_source": persona_source, "persona_chars": len(persona)}
    try:
        memo = conversation_memo.read_for_turn(
            deps.world, account_scope_id, group_scope_id, before_ms=before_ms, recent=recent,
        )
    except (ValueError, sqlite3.Error):
        memo = None
        notes["rolling_memo"] = {"status": "unavailable"}
    try:
        images, media_note = media_context.prepare(
            deps.world, account_scope_id, group_scope_id, message, vision=True,
            quoted_uids=notes.get("l1", {}).get("context", {}).get("quoted_uids", ()),
        )
    except (ValueError, sqlite3.Error):
        images, media_note = [], {"status": "unavailable", "selected": 0}
    notes["media"] = media_note
    ingredients = CompileInput(
        question=question,
        persona=persona,
        recent=recent,
        turn=l0.turn,
        episodes=split["episodes"],
        candidates=split["assets"],
        web_candidates=split["web"],
        images=images,
        rolling_memo=memo,
        scope_set=l0.scope_set,
        plan=plan,
        notes=compile_notes,
    )

    def compile_reply():
        compiled = compile_context(ingredients, cfg=deps.cfg)
        compiled.notes["web_gap"] = plan.need_web and (
            web_report.get("status") != "ok" or not compiled.notes.get("web_kept"))
        compiled.notes["clarify"] = plan.intent == "clarify"
        return compiled

    try:
        packet = compile_reply()
    finally:
        timings["l3"] = _elapsed_ms(started, clock())
    web_report["compiled"] = packet.notes.get("web_kept", 0)
    if observer is not None:
        observer.reply_builder = compile_reply
    state["packet"] = packet
    events.emit("编排", "主回复上下文已整理", metrics={
        "材料":len(packet.items), "近期":packet.notes.get("recent_kept"),
        "同段合并":packet.notes.get("passage_duplicates_dropped"), "网页":web_report["compiled"],
        "耗时":f'{timings["l3"]} ms'})

    # L4 发出前最后一刻再核对：整群授权撤回/不可验证/重新绑定必须直接拒发；
    # 授权可核实时才按类版本/对象变化撤回辅助。
    scope_ok, scope_code = _recheck_scope_authorization(deps.world, account_scope_id, group_scope_id, scope_baseline)
    if not scope_ok:
        notes["scope_recheck"] = {"allowed": False, "code": scope_code, "stage": "pre_l4"}
        return _finish(STATUS_SKIPPED, scope_code, error="账号或群授权在回复前已撤回或无法核实", question=question)
    static_changed = _revalidate_classification(deps, state, classification_info, "pre_l4", l0.scope_set)
    timed_changed = _revalidate_timed_classification(deps, state, classification_info, "pre_l4", l0.scope_set)
    if static_changed or timed_changed:
        notes["recall"]["count"] = len(state["candidates"])
        split = _split_candidates(state["candidates"])
        ingredients = replace(ingredients, episodes=split["episodes"], candidates=split["assets"],
                              web_candidates=split["web"])
        packet = compile_reply()
        packet.notes["classification_withdrawn"] = True
        state["packet"] = packet
        web_report["compiled"] = packet.notes.get("web_kept", 0)

    # ── 6 L4：一次纯净回复（messages 只来自 packet.render()，无 tools）
    spec, spec_code = reply_spec(deps.cfg)
    if call is None:
        return _finish(STATUS_ERROR, "reply_client_missing",
                       error="没有可用的模型客户端（TurnDeps.call 为空）", question=question)
    if spec is None:
        return _finish(STATUS_ERROR, spec_code,
                       error="配置里没有可用的主回复 provider：" + spec_code, question=question)

    messages = packet.render()
    images, unattached = _renderable_images(packet)
    extra = _reply_extra()
    reply_request = CompletionRequest(
        messages=tuple(messages),
        spec=spec,
        purpose="reply",
        temperature=float(_cfg(deps.cfg, "reply.temperature", 0.7) or 0.0),
        images=images,
        metadata={"phase": "l4_reply", "trace_id": trace_id, "packet_items": len(packet.items)},
        extra=extra,
    )
    notes["l4"] = {
        "provider": spec.name,
        "model_id": spec.model_id,
        "purpose": "reply",
        "messages": len(messages),
        "roles": [str(m.get("role") or "") for m in messages],
        "chars": sum(len(str(m.get("content") or "")) for m in messages),
        "images": len(images),
        "extra": dict(extra),
        # 主回复不挂工具（ADR-002 / AGENTS 铁律 3）：这里留一条可断言的明确事实。
        "tools": False,
    }
    if unattached:
        notes["l4"]["images_not_attached"] = unattached[:16]

    started = clock()
    try:
        completion = call(reply_request)
    except LLMError as exc:
        timings["l4"] = _elapsed_ms(started, clock())
        state["attempts"].append({
            "stage": "l4_reply",
            "provider": spec.name,
            "model_id": spec.model_id,
            "ok": False,
            "reason_code": exc.code,
            "message": _error_snippet(exc),
        })
        return _finish(STATUS_ERROR, exc.code, error=_error_snippet(exc), question=question)
    finally:
        timings["l4"] = _elapsed_ms(started, clock())

    if completion is None:
        return _finish(STATUS_ERROR, "reply_empty_result",
                       error="注入的 call 返回了 None", question=question)
    state["usage"]["l4"] = usage_summary(getattr(completion, "usage", None))
    notes["l4"]["finish_reason"] = str(getattr(completion, "finish_reason", "") or "")
    notes["l4"]["truncated_by_model"] = bool(getattr(completion, "truncated_by_model", False))

    # ── 7 后处理：清洗 + 分段 + 发送前检查（不发送）
    started = clock()
    try:
        # 群聊回复要 @ **提问的人**，不是 @ 机器人自己（那是准入闸识别到的称呼）。
        # 拿不到提问者名字时宁可不加 @：@ 错人比不 @ 更糟。
        asker_name = str(
            message.get("sender_name")
            or message.get("speaker")
            or message.get("sender_display")
            or ""
        ).strip()
        cleaned = postprocess.clean_reply(
            str(getattr(completion, "text", "") or ""),
            at_name=asker_name or None,
            max_chars=int(_cfg(deps.cfg, "reply.max_chars", postprocess.DEFAULT_SEGMENT_CHARS) or 0)
            or postprocess.DEFAULT_SEGMENT_CHARS,
            max_segments=int(_cfg(deps.cfg, "reply.max_segments", 6) or 0) or 6,
        )
    finally:
        timings["post"] = _elapsed_ms(started, clock())
    finished["ms"] = now_ms + sum(int(v) for v in timings.values())
    notes["post"] = reply_summary(cleaned)

    if cleaned.blocked_reason:
        # 模型原文不可用（空 / 纯标点 / 协议泄漏）：这是缺陷而不是「跳过」，按 error 记。
        return _finish(STATUS_ERROR, cleaned.blocked_reason, reply=cleaned,
                       error="回复被后处理拦下：" + cleaned.blocked_reason, question=question)

    # Media decisions belong to planning, and cannot be smuggled through reply text.
    if notes.get("l1", {}).get("context", {}).get("sticker_catalog_visible"):
        try:
            selected_sticker = sticker_selection.resolve(
                deps.world, account_scope_id, group_scope_id, message, offered_stickers,
                plan.sticker, now_ms=finished["ms"],
            )
        except (ValueError, sqlite3.Error):
            selected_sticker = {"status": "unavailable"}
        notes["sticker"].update({k: v for k, v in selected_sticker.items()
                                if k in ("status", "asset_id", "version", "repeated")})
        if selected_sticker["status"] == "selected":
            state["sticker"] = {"choice": plan.sticker, "prepared": dict(offered_stickers, candidates=[
                row for row in offered_stickers["candidates"] if row["id"] == plan.sticker
            ])}
    elif offered_stickers["status"] == "ready":
        notes["sticker"]["status"] = "not_offered"

    # ── 8 影子模式收口：只记录「本来会发什么」，没有任何发送调用点
    notes["send"] = _send_gate(deps.cfg)
    would_send = tuple(cleaned.segments)
    reason_code = l1_reason if l1_reason else REASON_REPLY_OK
    return _finish(
        STATUS_REPLIED,
        reason_code,
        reply=cleaned,
        question=question,
        would_send=would_send,
    )
