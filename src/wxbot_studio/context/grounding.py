"""context.grounding · L0 确定性预热。

状态：W2 实现（母文档 §10.1；作用域解析顺序见 §3.4，权限矩阵见 §3.5）。

职责：
- 校验账号启用、群启用与 account_groups.state=active，解析可读 Scope 集合（§3.4 顺序）
- 读发送者 Global Member 与当前群 group_members 资料，压成受字符预算约束的说话人卡
- 给出时间正序的近邻消息窗口，以及可读作用域的极简目录（L1 的输入硬预算）
- 用纯词表判定回指，并按 §10.1 的三个可跳条件回答「这一轮能否跳过 L1」

不做：
- 不调用 LLM、不写库（L0 全程只读，本模块没有 INSERT / UPDATE / DELETE）
- 不加载 Trie：命中由调用方注入（search/trie.py 属另一分片），本模块只消费「命中视图」
- 不以「命中一个 Trie 词条」作为跳过 L1 的理由（§10.1 末段；唯一性必须有证据）
- 不实现发送白名单：谁能触发机器人由 pipeline.gate / access.sender_safety 判定

契约：docs/contracts/runtime-dto.md、docs/contracts/scope-policy.md；母文档 §10.1、§3.4、§3.5
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..core.message_text import visible
from ..ontology import members
from ..ontology import scope_policy as sp
from ..ontology.repo import ScopeDenied
from . import timeline

# ---------------------------------------------------------------------------
# 常量：文本信号词表
# ---------------------------------------------------------------------------

#: 回指词表（§10.1 末段点名的「他/她/它/这个/那个/之前/刚才/上面/继续」全部在内）。
#: 多字词优先，避免「这个」被更短的「这」抢先命中而漏掉语义。
BACK_REFERENCE_WORDS: tuple[str, ...] = (
    "他们", "她们", "它们", "这个", "那个", "这些", "那些", "这条", "那条", "这位", "那位",
    "这人", "那人", "这次", "那次", "这件事", "之前", "刚才", "刚刚", "上面", "上述", "前述",
    "前面", "前文", "继续", "接着", "后续", "上次", "上回", "当时", "那时",
)
#: 单字代词：单独出现也算回指，但必须和固定搭配一起用，否则「其他」会被误判。
BACK_REFERENCE_PRONOUNS: tuple[str, ...] = ("他", "她", "它")
#: 含单字代词却不指代前文的固定搭配。判定前先屏蔽，避免「其他人都来了」被判成回指。
NON_REFERENTIAL_COMPOUNDS: tuple[str, ...] = ("其他", "其它", "吉他", "他乡", "他处", "利他")
#: 屏蔽掩码。
_MASK = "□"

#: 纯闲聊词表（§10.1 条件一「明确纯闲聊」）。只认短句：长问题里出现「你好」不算闲聊。
CHITCHAT_WORDS: tuple[str, ...] = (
    "在吗", "在么", "你好", "您好", "早上好", "早安", "午安", "晚安", "谢谢", "多谢", "感谢",
    "哈哈", "呵呵", "嘿嘿", "嗯嗯", "嗯", "好的", "好吧", "收到", "辛苦了", "么么", "抱抱", "加油",
)
#: 「纯闲聊」允许的最大正文长度（去掉标点与空白后的字数）。
CHITCHAT_MAX_CORE_LEN = 8

#: 并列连词：出现它们且句中有疑问词，按「复合疑问」处理（§10.1 强制进 L1）。
COMPOUND_CONJUNCTIONS: tuple[str, ...] = (
    "而且", "并且", "还有", "以及", "另外", "同时", "顺便", "再说",
)
#: 疑问词按长度降序排列：保证「哪个」不会被拆成「哪」+ 单字，从而虚增疑问数量。
INTERROGATIVES: tuple[str, ...] = (
    "为什么", "什么", "哪个", "哪儿", "哪里", "怎么", "怎样", "如何", "是否", "多少",
    "谁", "啥", "吗", "呢",
)

#: 疑似联网（§10.1「出现…疑似联网时，必须进入 L1」）。只认强信号，不对语义做猜测。
WEB_HINT_WORDS: tuple[str, ...] = (
    "搜一下", "搜一搜", "搜搜", "上网查", "网上查", "联网", "百度", "谷歌", "google", "bing",
    "最新消息", "最新进展", "实时", "官网", "热搜", "新闻", "天气", "股价", "汇率", "比分",
    "现在几点", "今天几号",
)

#: 章节编号：第 3 章 / 第三回 / 第 十二 节。
CHAPTER_RE = re.compile(r"第\s*([0-9]+|[零〇一二两三四五六七八九十百]+)\s*[章回节]")
#: 去标点去空白：只用来比较「正文核心」，不用于检索。
_CORE_RE = re.compile(r"[\W_]+", re.UNICODE)

_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

#: 目录单节最多扫这么多行：字数总预算远小于它，扫更多只是浪费 I/O。
CATALOG_SCAN_LIMIT = 400

#: §10.1 允许跳过 L1 的原因码（原样写进 TurnTrace 的 l0_grounding 段）。
SKIP_ALLOW_CODES: tuple[str, ...] = (
    "pure_chitchat_allowlist", "exact_work_chapter", "exact_entity_match", "exact_alias_match",
)
#: 必须进 L1 的原因码。没有匹配到任何可跳条件时同样进 L1（保守优先）。
SKIP_DENY_CODES: tuple[str, ...] = (
    "empty_question", "back_reference_need_router", "ambiguous_entity_need_router",
    "compound_question_need_router", "possible_web_need_router", "incomplete_reference_chain",
    "no_skip_condition_matched",
)


# ---------------------------------------------------------------------------
# Trie 命中视图：L0 只消费这个形状，不 import search.trie
# ---------------------------------------------------------------------------

def _hit_value(hit: Any, names: Sequence[str]) -> Any:
    """按候选键名取值：既支持 dict，也支持带同名属性的对象（Trie 实现可自选形状）。"""
    for name in names:
        if isinstance(hit, Mapping) and name in hit:
            return hit[name]
        if hasattr(hit, name):
            return getattr(hit, name)
    return None


def _hit_int(hit: Any, names: Sequence[str]) -> int | None:
    """取整数字段；bool 不算整数（True 不能当 1 用）。"""
    raw = _hit_value(hit, names)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def hit_text(hit: Any) -> str:
    """命中词原文；取不到时返回空串（空串一律按「不精确」处理）。"""
    raw = _hit_value(hit, ("text", "term", "matched", "value", "alias"))
    return "" if raw is None else str(raw).strip()


def hit_kind(hit: Any) -> str:
    """命中类型：alias 或某个 object_type；取不到返回空串（按「未知」保守处理）。"""
    raw = _hit_value(hit, ("kind", "object_type", "type"))
    return "" if raw is None else str(raw).strip().lower()


def hit_is_exact(hit: Any) -> bool:
    """是否精确命中。只认显式 True：没有证据就不算精确（§10.1 要求「精确」）。"""
    return _hit_value(hit, ("exact", "is_exact")) is True


def hit_is_ambiguous(hit: Any) -> bool:
    """是否多义：ambiguous=True，或候选数 > 1。"""
    if _hit_value(hit, ("ambiguous", "is_ambiguous")) is True:
        return True
    count = _hit_int(hit, ("ambiguity", "candidate_count", "match_count"))
    return count is not None and count > 1


def hit_is_unique(hit: Any) -> bool:
    """映射是否唯一。unique=True 或候选数恰为 1；其余一律视为「唯一性未证明」。"""
    if hit_is_ambiguous(hit):
        return False
    if _hit_value(hit, ("unique", "is_unique", "mapping_unique")) is True:
        return True
    return _hit_int(hit, ("ambiguity", "candidate_count", "match_count")) == 1


def hit_object_id(hit: Any) -> int | None:
    """命中对象 id（可选）。须回查权威库，不能信任索引携带的作用域。"""
    return _hit_int(hit, ("object_id", "id"))


def hits_of_kind(hits: Sequence[Any], *kinds: str) -> tuple[Any, ...]:
    """按命中类型过滤（kinds 已是小写类型名）。"""
    wanted = {str(k).lower() for k in kinds}
    return tuple(h for h in hits if hit_kind(h) in wanted)


# ---------------------------------------------------------------------------
# 文本信号：纯函数，零依赖，可穷举测试
# ---------------------------------------------------------------------------

def core_text(text: str) -> str:
    """去掉标点与空白后的正文核心，用于「整句是否为闲聊/是否写出词条」这类比较。"""
    return _CORE_RE.sub("", str(text or "")).strip().lower()


def back_reference_hits(text: str) -> tuple[str, ...]:
    """返回命中的回指词（去重保序）。空元组表示没有回指信号。"""
    s = str(text or "")
    for compound in NON_REFERENTIAL_COMPOUNDS:
        # 先屏蔽固定搭配：「其他」里的「他」不指代前文。
        if compound in s:
            s = s.replace(compound, _MASK * len(compound))
    hits: list[str] = [w for w in BACK_REFERENCE_WORDS if w in s]
    hits.extend(p for p in BACK_REFERENCE_PRONOUNS if p in s)
    return tuple(dict.fromkeys(hits))


def detect_back_reference(text: str) -> bool:
    """纯词表回指判定（§10.1）。不上模型：这一步必须在几十微秒内完成。"""
    return bool(back_reference_hits(text))


def interrogatives(text: str) -> tuple[str, ...]:
    """命中的疑问词（按长度降序匹配，去重保序）。"""
    s = str(text or "")
    found: list[str] = []
    i = 0
    while i < len(s):
        for word in INTERROGATIVES:
            if s.startswith(word, i):
                found.append(word)
                i += len(word)
                break
        else:
            i += 1
    return tuple(dict.fromkeys(found))


def is_compound_question(text: str) -> bool:
    """复合疑问（§10.1 必须进 L1）：多个问号，或两种以上疑问词，或并列连词+疑问。"""
    s = str(text or "")
    if s.count("？") + s.count("?") >= 2:
        return True
    marks = interrogatives(s)
    if len(marks) >= 2:
        return True
    return bool(marks) and any(conj in s for conj in COMPOUND_CONJUNCTIONS)


def question_requests_web(text: str) -> bool:
    """疑似联网（纯词表）。真正的 web 检索由 L2 的 channel=web 负责，这里只负责「别跳过 L1」。"""
    low = str(text or "").lower()
    return any(word in low for word in WEB_HINT_WORDS)


def parse_chapter_order(text: str) -> int | None:
    """解析「第 N 章/回/节」里的 N；没有或写法不认识返回 None。"""
    m = CHAPTER_RE.search(str(text or ""))
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    total = 0
    pending = 0
    for ch in raw:
        if ch in _CN_DIGITS:
            pending = _CN_DIGITS[ch]
        elif ch == "十":
            total += (pending or 1) * 10
            pending = 0
        elif ch == "百":
            total += (pending or 1) * 100
            pending = 0
        else:
            return None
    return total + pending


def has_incomplete_quote_chain(recent: Sequence[Any]) -> bool:
    """近邻窗口里存在「引用了窗口外的消息」→ 引用链不完整，必须进 L1（§10.1 末段）。"""
    uids = {str(m.get("msg_uid")) for m in recent if isinstance(m, Mapping) and m.get("msg_uid")}
    for msg in recent:
        if not isinstance(msg, Mapping):
            continue
        quote = str(msg.get("quote_uid") or "").strip()
        if quote and quote not in uids:
            return True
    return False


# ---------------------------------------------------------------------------
# §10.1：能否跳过 L1
# ---------------------------------------------------------------------------

def can_skip_l1(l0: "L0Input") -> tuple[bool, str]:
    """按 §10.1 判定这一轮能否跳过 L1。

    先看「必须进 L1」的五个信号，再看三个可跳条件。顺序不能反：
    回指 / 多义 / 复合疑问 / 疑似联网 / 引用链不完整 一律否决，哪怕 Trie 命中了。
    """
    text = str(l0.question or "")
    if not core_text(text):
        return False, "empty_question"
    if l0.refers_back or detect_back_reference(text):
        return False, "back_reference_need_router"
    hits = tuple(h for h in l0.trie_hits if isinstance(h, (Mapping,)) or hit_kind(h))
    if any(hit_is_ambiguous(h) for h in hits):
        return False, "ambiguous_entity_need_router"
    if is_compound_question(text):
        return False, "compound_question_need_router"
    if question_requests_web(text):
        return False, "possible_web_need_router"
    if has_incomplete_quote_chain(l0.recent):
        return False, "incomplete_reference_chain"
    if _is_pure_chitchat(text, hits):
        return True, "pure_chitchat_allowlist"
    if _is_exact_work_chapter(text, hits):
        return True, "exact_work_chapter"
    code = _exact_independent_term_code(text, hits)
    if code:
        return True, code
    return False, "no_skip_condition_matched"


def _is_pure_chitchat(text: str, hits: Sequence[Any]) -> bool:
    """条件一：明确纯闲聊。有任何一个 Trie 命中就不算「纯」闲聊。"""
    if hits:
        return False
    core = core_text(text)
    if not core or len(core) > CHITCHAT_MAX_CORE_LEN:
        return False
    return core in CHITCHAT_WORDS or any(w in core for w in CHITCHAT_WORDS)


def _is_exact_work_chapter(text: str, hits: Sequence[Any]) -> bool:
    """条件二：显式作品名 + 章节编号且映射唯一。作品与章节都必须「精确且唯一」。"""
    order = parse_chapter_order(text)
    if order is None:
        return False
    works = [h for h in hits_of_kind(hits, "work") if hit_is_exact(h) and hit_is_unique(h)]
    chapters = [h for h in hits_of_kind(hits, "chapter") if hit_is_exact(h) and hit_is_unique(h)]
    if len(works) != 1 or len(chapters) != 1:
        return False
    chapter = chapters[0]
    chapter_order = _hit_int(chapter, ("chapter_order", "order_no", "order"))
    if chapter_order != order:
        return False
    work_id = hit_object_id(works[0])
    chapter_work = _hit_int(chapter, ("work_object_id", "work_id"))
    if work_id is not None and chapter_work is not None and work_id != chapter_work:
        # 章节挂的是别的作品 → 映射并不唯一。
        return False
    return True


def _exact_independent_term_code(text: str, hits: Sequence[Any]) -> str:
    """条件三：精确独立词条且不依赖前文语境。命中则返回原因码，否则返回空串。

    「独立」的判据是客观的：问题原文里必须写出这个词条。只靠上下文才成立的指代，
    不满足 §10.1 的「不依赖前文语境」。
    """
    if len(hits) != 1:
        return ""
    hit = hits[0]
    if not (hit_is_exact(hit) and hit_is_unique(hit)):
        return ""
    term = hit_text(hit)
    core = core_text(text)
    if not term or core_text(term) not in core:
        return ""
    if not interrogatives(text) and core != core_text(term):
        return ""
    return "exact_alias_match" if hit_kind(hit) == "alias" else "exact_entity_match"

# ---------------------------------------------------------------------------
# 读库：连接从参数注入，全程只读
# ---------------------------------------------------------------------------

def _fetchone(world: Any, sql: str, params: Sequence[Any]) -> dict[str, Any] | None:
    """执行查询并返回一行 dict；无行返回 None。列名取自游标描述，不依赖 row_factory。"""
    cur = world.execute(sql, tuple(params))
    row = cur.fetchone()
    if row is None:
        return None
    names = [d[0] for d in cur.description]
    return {name: row[idx] for idx, name in enumerate(names)}


def _fetchall(world: Any, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    """执行查询并返回全部行（每行转 dict）。空结果返回空列表。"""
    cur = world.execute(sql, tuple(params))
    rows = cur.fetchall()
    names = [d[0] for d in cur.description]
    return [{name: row[idx] for idx, name in enumerate(names)} for row in rows]


def clip_text(text: str, max_chars: int) -> str:
    """按字符硬截断并补一个省略号，保证返回值长度 <= max_chars。

    L0 的说话人卡与 L1 的卡片复检共用这一条规则：截断口径只能有一份。
    """
    limit = int(max_chars)
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 结果类型
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScopeResolution:
    """一次请求的作用域解析结果。allowed=False 时 scope_set 为 None，code 是稳定拒绝码。"""

    allowed: bool
    code: str
    message: str = ""
    scope_set: sp.ScopeSet | None = None
    account: Mapping[str, Any] = field(default_factory=dict)
    group: Mapping[str, Any] = field(default_factory=dict)

    @property
    def account_scope_id(self) -> int | None:
        return None if self.scope_set is None else self.scope_set.account_scope_id

    @property
    def group_scope_id(self) -> int | None:
        return None if self.scope_set is None else self.scope_set.group_scope_id

    @property
    def global_scope_id(self) -> int | None:
        return None if self.scope_set is None else self.scope_set.global_scope_id


@dataclass(frozen=True)
class L0Input:
    """L0 交给 L1 的全部材料。字段即契约：改动要同步 docs/contracts/runtime-dto.md。"""

    question: str
    account: str = ""
    group_scope_id: int | None = None
    scope_set: sp.ScopeSet | None = None
    speaker_card: str = ""
    recent: list[dict[str, Any]] = field(default_factory=list)
    catalog: str = ""
    refers_back: bool = False
    trie_hits: list[Any] = field(default_factory=list)
    quote_requested: bool = False
    clues: tuple[str, ...] = ()
    preceding: tuple[dict[str, Any], ...] = ()
    turn: timeline.TurnInfo | None = None
    sticker_catalog: str = ""
    # 本轮已发布分类目录（可选辅助；无目录时保持旧 L1 输入）。
    classification_catalog: str = ""
    classification: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CatalogResult:
    """极简目录的构建结果：text 给 L1，其余字段给 TurnTrace 记录「砍了什么」。"""

    text: str = ""
    truncated: bool = False
    dropped: tuple[str, ...] = ()
    item_count: int = 0

    @property
    def chars(self) -> int:
        return len(self.text)


# ---------------------------------------------------------------------------
# §3.4 作用域解析（耦合点：判定只调 scope_policy，规则只有一份实现）
# ---------------------------------------------------------------------------

def resolve_scopes(world: Any, *, account_scope_id: int, group_scope_id: int) -> ScopeResolution:
    """按 §3.4 顺序解析可读集合：[global, 当前账号, 当前群]。

    不假定 Global Scope 是 id=1：必须按 scope_type 查（database-schema.md §2.1 的硬要求）。
    拒绝时不抛异常，而是返回 allowed=False + 稳定 code，让调用方决定是拒答还是记录。
    """
    account = _fetchone(
        world,
        "SELECT scope_id, account_id, subject_wxid, display_name, enabled FROM accounts WHERE scope_id = ?",
        (int(account_scope_id),),
    )
    if account is None:
        return ScopeResolution(False, "account_not_found", "账号不存在：" + str(account_scope_id))
    group = _fetchone(
        world,
        "SELECT scope_id, wx_group_id, name, enabled FROM groups WHERE scope_id = ?",
        (int(group_scope_id),),
    )
    if group is None:
        return ScopeResolution(False, "group_not_found", "群不存在：" + str(group_scope_id))
    link = _fetchone(
        world,
        "SELECT state FROM account_groups WHERE account_scope_id = ? AND group_scope_id = ?",
        (int(account_scope_id), int(group_scope_id)),
    )
    state = "" if link is None else str(link.get("state") or "")
    decision = sp.check_account_group(bool(account.get("enabled")), bool(group.get("enabled")), state)
    if not decision.allowed:
        return ScopeResolution(False, decision.code, decision.message, account=account, group=group)
    global_row = _fetchone(world, "SELECT id FROM scopes WHERE scope_type = ?", (sp.GLOBAL,))
    if global_row is None:
        return ScopeResolution(False, "global_scope_missing", "world.db 里没有 Global Scope", account=account, group=group)
    scope_set = sp.resolve_scope_set(int(global_row["id"]), int(account_scope_id), int(group_scope_id))
    return ScopeResolution(True, "ok", "", scope_set=scope_set, account=account, group=group)


# ---------------------------------------------------------------------------
# §10.1 第 3 步：说话人卡
# ---------------------------------------------------------------------------

def load_speaker_card(world: Any, *, member_object_id: int, max_chars: int = 150,
                      group_scope_id: int | None = None) -> str:
    """读发送者 Member，必要时并入当前群 group_members 视图，返回受预算约束的一行卡片。

    拼接优先级固定：显示名 > 群昵称 > 简介（群内简介优先于全局简介）> 近况。
    名字在头部，超预算时从尾部截断，因此名字天然保得住（§10.2 的说话人卡预算）。
    group_scope_id 是可选参数：§10.1 第 3 条要求同时读 Global Member 与 group_members，
    只给 member_object_id 时退化为「只有全局身份」。
    """
    if int(max_chars) <= 0:
        return ""
    member = _fetchone(
        world,
        "SELECT m.display_name, m.profile_summary FROM members m JOIN objects o ON o.id=m.object_id "
        "WHERE m.object_id = ? AND o.status = 'active'",
        (int(member_object_id),),
    )
    if member is None:
        return ""
    name = str(member.get("display_name") or "").strip()
    summary = str(member.get("profile_summary") or "").strip()
    if group_scope_id is not None:
        gm = _fetchone(
            world,
            "SELECT group_nickname, group_profile_summary, recent_status FROM group_members "
            "WHERE group_scope_id = ? AND member_object_id = ?",
            (int(group_scope_id), int(member_object_id)),
        )
        if gm is not None:
            nickname = str(gm.get("group_nickname") or "").strip()
            if nickname and nickname != name:
                name = (name + "（群昵称：" + nickname + "）") if name else nickname
            group_summary = str(gm.get("group_profile_summary") or "").strip()
            if group_summary:
                summary = group_summary
            status = str(gm.get("recent_status") or "").strip()
            if status:
                summary = (summary + "；近况：" + status) if summary else ("近况：" + status)
    card = (name + "｜" + summary) if (name and summary) else (name or summary)
    return clip_text(card, int(max_chars))


# ---------------------------------------------------------------------------
# §10.2 输入：极简目录（L1 的硬预算之一）
# ---------------------------------------------------------------------------

def build_scope_catalog_detail(world: Any, scope_set: sp.ScopeSet | None, *,
                               max_chars: int = 800) -> CatalogResult:
    """构建可读作用域的极简目录：只放群名、作品标题、实体名（§10.2）。

    优先级：群名 > 作品 > 实体；同一节内越靠近当前对话的作用域越先（群 > 账号 > 全局）。
    超预算时整条丢弃并记进 dropped，不做半条截断——半个书名比没有更误导模型。
    """
    limit = int(max_chars)
    if scope_set is None or limit <= 0:
        return CatalogResult("")
    ids = (int(scope_set.group_scope_id), int(scope_set.account_scope_id), int(scope_set.global_scope_id))
    rank = {sid: idx for idx, sid in enumerate(ids)}
    group_rows = _fetchall(world, "SELECT name FROM groups WHERE scope_id = ?", (ids[0],))
    group_name = str(group_rows[0].get("name") or "").strip() if group_rows else ""
    works = _fetchall(
        world,
        "SELECT w.object_id AS object_id, w.title AS title, w.scope_id AS scope_id "
        "FROM works w JOIN objects o ON o.id = w.object_id "
        "WHERE w.scope_id IN (?, ?, ?) AND o.status = ? LIMIT ?",
        (*ids, sp.ACTIVE, CATALOG_SCAN_LIMIT),
    )
    works.sort(key=lambda row: (rank.get(int(row.get("scope_id") or -1), 9), int(row.get("object_id") or 0)))
    titles = [str(row.get("title") or "").strip() for row in works]
    entities = _fetchall(
        world,
        "SELECT e.object_id AS object_id, e.canonical_name AS name, e.scope_id AS scope_id "
        "FROM entities e JOIN objects o ON o.id = e.object_id "
        "WHERE e.scope_id IN (?, ?, ?) AND o.status = ? LIMIT ?",
        (*ids, sp.ACTIVE, CATALOG_SCAN_LIMIT),
    )
    entities.sort(key=lambda row: (rank.get(int(row.get("scope_id") or -1), 9), int(row.get("object_id") or 0)))
    names = [str(row.get("name") or "").strip() for row in entities]

    lines: list[str] = []
    dropped: list[str] = []
    total = 0
    items = 0

    def _push(prefix: str, values: Sequence[str]) -> None:
        """按整条粒度追加一节；放不下的整条丢进 dropped。"""
        nonlocal total, items
        kept: list[str] = []
        for value in values:
            if not value:
                continue
            if kept:
                extra = 1 + len(value)
            else:
                extra = (1 if lines else 0) + len(prefix) + len(value)
            if total + extra <= limit:
                kept.append(value)
                total += extra
                items += 1
            else:
                dropped.append(prefix + value)
        if kept:
            lines.append(prefix + "、".join(kept))

    _push("群：", [group_name])
    _push("作品：", titles)
    _push("实体：", names)
    return CatalogResult(
        text="\n".join(lines),
        truncated=bool(dropped),
        dropped=tuple(dropped),
        item_count=items,
    )


def build_scope_catalog(world: Any, scope_set: sp.ScopeSet | None, *, max_chars: int = 800) -> str:
    """极简目录正文。需要知道「砍了什么」时用 build_scope_catalog_detail。"""
    return build_scope_catalog_detail(world, scope_set, max_chars=max_chars).text


# ---------------------------------------------------------------------------
# §10.1 第 5 步（输入侧）：近邻消息窗口
# ---------------------------------------------------------------------------

def format_ts_ms(ts_ms: Any) -> str:
    """各阶段使用同一 UTC 毫秒时间，避免把排序分数误读为先后关系。"""
    try:
        seconds, millis = divmod(int(ts_ms), 1000)
        stamp = datetime.fromtimestamp(seconds, timezone.utc)
        return f"{stamp:%Y-%m-%dT%H:%M:%S}.{millis:03d}Z"
    except (TypeError, ValueError, OverflowError, OSError):
        return "--:--"


def archived_reference(world, room, at_ms, message):
    """旧归档没有可靠的服务器编号时，只认本群、同一发言人、同一秒且正文逐字唯一的原消息。"""
    ref = message.reference
    if ref is None or not at_ms or (ref.second + 1) * 1000 > at_ms:
        return ""
    rows = world.execute(
        "SELECT m.msg_uid, m.sender_name FROM messages m JOIN groups g ON g.scope_id=m.group_scope_id "
        "WHERE m.group_scope_id=? AND g.wx_group_id=? AND m.sender_wxid=? AND m.ts_ms>=? AND m.ts_ms<? "
        "AND m.content=? LIMIT 2",
        (room, ref.group, ref.sender, ref.second * 1000, (ref.second + 1) * 1000, ref.content)
    ).fetchall()
    if len(rows) != 1 or members.nickname_key(ref.sender, rows[0][1]):
        return ""
    return rows[0][0]


def recent_messages(world: Any, *, group_scope_id: int, limit: int = 8,
                    before_ms: int | None = None, trigger_msg_uid: str = '', only_uid: str = '',
                    self_wxid: str | None = None) -> list[dict[str, Any]]:
    """取最近 limit 条消息，按时间正序返回（最新在末尾）。

    before_ms 排除触发消息及后续内容。触发原件已归档时，同毫秒更早到库的原话也保留。
    同毫秒按当前库的归档次序显示，不用消息哈希替代到库次序。不能用同刻的展示先后推断因果。
    text 保持原文不截断——裁剪只发生在 L1，且先砍最早的整条（问题永不改写）。
    self_wxid 可选：用于标记 is_self（机器人自己的历史发言对 L1 判别很关键）。
    """
    count = int(limit)
    if count <= 0:
        return []
    sql = (
        "SELECT msg_uid, ts_ms, sender_wxid, sender_name, msg_type, content, quote_uid "
        "FROM messages WHERE group_scope_id = ?"
    )
    params: list[Any] = [int(group_scope_id)]
    if before_ms is not None:
        anchor = _fetchone(world,
            "SELECT rowid AS position FROM messages WHERE group_scope_id=? AND msg_uid=? AND ts_ms=?",
            (group_scope_id, trigger_msg_uid, int(before_ms))) if trigger_msg_uid else None
        if anchor:
            sql += " AND (ts_ms < ? OR (ts_ms = ? AND rowid < ?))"
            params.extend((int(before_ms), int(before_ms), anchor["position"]))
        else:
            sql += " AND ts_ms < ?"
            params.append(int(before_ms))
    if trigger_msg_uid:
        sql += " AND msg_uid <> ?"
        params.append(trigger_msg_uid)
    if only_uid:
        sql += " AND msg_uid = ?"
        params.append(only_uid)
    sql += " ORDER BY ts_ms DESC, rowid DESC LIMIT ?"
    params.append(count)
    rows = _fetchall(world, sql, params)
    rows.reverse()
    out: list[dict[str, Any]] = []
    for row in rows:
        sender_wxid = str(row.get("sender_wxid") or "")
        display = timeline.display(row.get("sender_name"), "群成员")
        body = visible(row.get("content"))
        quote = str(row.get("quote_uid") or "") or archived_reference(world, group_scope_id, row.get("ts_ms"), body)
        out.append({
            "msg_uid": str(row.get("msg_uid") or ""),
            "ts_ms": int(row.get("ts_ms") or 0),
            "sender_wxid": sender_wxid,
            "sender_display": display,
            "nickname_only": members.nickname_key(sender_wxid, row.get("sender_name")) and sender_wxid != self_wxid,
            "text": body.text,
            **({"message_view":body.kind} if body.kind!="plain" else {}),
            "msg_type": str(row.get("msg_type") or "text"),
            "quote_uid": quote,
            "is_self": bool(self_wxid) and sender_wxid == str(self_wxid),
        })
    return out


# ---------------------------------------------------------------------------
# 组装：一次请求的完整 L0 产物
# ---------------------------------------------------------------------------

def _visible_hits(world: Any, scope_set: Any, hits: Sequence[Any]) -> list[Any]:
    """仅把能核实名称、作用域及目标的索引提示交给规划模型。"""
    scopes = tuple(scope_set.readable_ids())
    names = {"work": ("works", "title"), "entity": ("entities", "canonical_name"),
             "member": ("members", "display_name"), "meme": ("memes", "term"),
             "record": ("records", "title")}
    out = []
    for hit in hits:
        oid, kind, term = hit_object_id(hit), hit_kind(hit), hit_text(hit)
        if not oid or not term:
            continue
        if kind == "alias":
            source = "aliases a JOIN objects o ON o.id=a.target_object_id"
            match = "a.alias=? AND a.scope_id IN (?,?,?)"
            args = (term, *scopes)
        elif kind in names:
            table, column = names[kind]
            source = f"{table} a JOIN objects o ON o.id=a.object_id"
            match = f"a.{column}=? AND o.object_type=?"
            args = (term, kind)
        else:
            continue
        if _fetchone(world, f"SELECT o.id FROM {source} WHERE {match} AND o.id=? "
                     "AND o.status='active' AND o.scope_id IN (?,?,?)", (*args, oid, *scopes)):
            out.append(hit)
    return out


def read_turn_window(world, resolution, *, sender_wxid="", sender_name="",
                     recent_limit=100, preceding_limit=0, before_ms=None,
                     trigger_msg_uid="", quote_uid="", zone="Asia/Shanghai"):
    """The live pipeline and historical lab share one cutoff, quote check and timeline order."""
    if not resolution.allowed or resolution.scope_set is None:
        raise ScopeDenied("没有本群的读取权限")
    group_scope_id = resolution.scope_set.group_scope_id
    self_wxid = str(resolution.account.get("subject_wxid") or "")
    recent = recent_messages(
        world,
        group_scope_id=int(group_scope_id),
        limit=recent_limit + max(0, preceding_limit),
        before_ms=before_ms, trigger_msg_uid=trigger_msg_uid,
        self_wxid=self_wxid,
    )
    # 额外近邻只给粗查备用，不扩大主回复时间线。
    split = max(0, len(recent) - max(0, recent_limit))
    preceding, recent = recent[:split], recent[split:]
    if recent_limit and trigger_msg_uid and not quote_uid and before_ms is not None:
        # 旧消息缺 quote_uid 时复核信封。只查当前触发，对窗口中的同刻发言不做假设。
        record = world.execute(
            "SELECT content FROM messages WHERE group_scope_id=? AND msg_uid=? AND ts_ms=?",
            (group_scope_id,trigger_msg_uid,before_ms)).fetchone()
        if record:
            quote_uid = archived_reference(world,group_scope_id,before_ms,visible(record[0]))
    if quote_uid and before_ms is not None:
        quoted = next((m for m in recent if m["msg_uid"] == quote_uid), None)
        if quoted is None:
            rows = recent_messages(world, group_scope_id=group_scope_id, only_uid=quote_uid,
                                   trigger_msg_uid=trigger_msg_uid, before_ms=before_ms,
                                   self_wxid=self_wxid, limit=1)
            if rows:
                quoted = rows[0]
                quoted["outside_window"] = True
                recent.insert(0, quoted)
        if quoted:
            quoted["quoted"] = True
    if sender_wxid and not sender_name:
        sender_name = next((m["sender_display"] for m in recent
                            if m.get("nickname_only") and m["sender_wxid"] == sender_wxid), "")
    asker = timeline.identify(recent, sender=sender_wxid, name=sender_name)
    turn = timeline.TurnInfo(
        asker=asker, room=timeline.display(resolution.group.get("name")),
        bot=timeline.display(resolution.account.get("display_name")),
        at_ms=before_ms if before_ms else None, zone=zone, quote_requested=bool(quote_uid),
        nickname_only=members.nickname_key(sender_wxid, sender_name),
    )
    return recent, preceding, turn


def build_l0_input(world: Any, *, question: str, account_scope_id: int, group_scope_id: int,
                   sender_wxid: str = "", sender_name: str = "", member_object_id: int | None = None,
                   zone: str = "Asia/Shanghai",
                   before_ms: int | None = None, trigger_msg_uid: str = '', quote_uid: str = '',
                   trie_hits: Sequence[Any] = (),
                   preceding_limit: int = 0, recent_limit: int = 8, speaker_card_max_chars: int = 150,
                   catalog_max_chars: int = 800) -> L0Input:
    """把 L0 的四步读操作串成一份 L0Input。

    作用域被拒绝时抛 ScopeDenied：在线路径必须拒绝，不降级、不猜测（scope-policy.md §6）。
    trie_hits 由调用方注入（Trie 属另一分片），本模块只消费，不加载索引。
    member_object_id 缺失时按 sender_wxid 反查：wxid 是微信侧唯一身份线索（§5.2）。
    """
    resolution = resolve_scopes(world, account_scope_id=account_scope_id, group_scope_id=group_scope_id)
    if not resolution.allowed:
        raise ScopeDenied(
            resolution.message,
            code=resolution.code,
            detail={"account_scope_id": int(account_scope_id), "group_scope_id": int(group_scope_id)},
        )
    member_id = member_object_id
    if member_id is None and sender_wxid:
        # v3 有「真实 wxid」和「昵称当 wxid」两套编码，统一走 members.resolve_member 三级解析
        member_id = members.resolve_member(world, sender_wxid)
    card = ""
    if member_id is not None:
        card = load_speaker_card(
            world,
            member_object_id=int(member_id),
            max_chars=speaker_card_max_chars,
            group_scope_id=int(group_scope_id),
        )
    recent, preceding, turn = read_turn_window(
        world, resolution, sender_wxid=sender_wxid, sender_name=sender_name,
        recent_limit=recent_limit, preceding_limit=preceding_limit, before_ms=before_ms,
        trigger_msg_uid=trigger_msg_uid, quote_uid=quote_uid, zone=zone,
    )
    catalog = build_scope_catalog(world, resolution.scope_set, max_chars=catalog_max_chars)
    return L0Input(
        question=str(question or ""), turn=turn,
        account=str(resolution.account.get("account_id") or ""),
        group_scope_id=int(group_scope_id),
        scope_set=resolution.scope_set,
        speaker_card=card,
        recent=recent,
        quote_requested=turn.quote_requested,
        preceding=tuple(preceding),
        catalog=catalog,
        refers_back=detect_back_reference(question),
        trie_hits=_visible_hits(world, resolution.scope_set, trie_hits),
    )