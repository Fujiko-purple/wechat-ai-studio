"""tools.w9_sources_aliases · W9-a：给 v3 迁移来的对象补证据链（object_sources）与别名（aliases）。

状态：W9-a 实现（任务 w9-a）。口径来自 docs/design/knowledge-taxonomy.md §3 / §4 / §9 / §10 / §11、
docs/contracts/database-schema.md §2.2 / §2.3、ontology/repo.py（唯一写入口）、ontology/scope_policy.py。

背景（实测，2026-12-10）：
- `object_sources` 与 `aliases` 两张表都是 0 行；892 条 `migration_map.status=mapped` 的对象一条来源都没有；
- v3 `knowledge` 表**没有任何消息外键**，但正文里的「出处」行写了人工留的坐标：
  `- 出处：2026-09-19 20:22 成员乙：「也够来的」` —— 这是唯一可用的回溯线索：日期 时间 发言人：「引文」。

**为什么要拆成两段（Lead 2026-12-10 的设计要求）**：
这 892 个对象现在**全在 scope 1（Global）**，而 scope_policy.check_source 规定「Global 对象引用群消息」
必须走发布审批（sharing_approved=1 + 审批人）。所以现在一条 `object_sources` 都写不进去——这不是 bug，
是当前正确行为。等 `w9_rescope.py` 把对象搬进主群作用域之后，同一批匹配结果就全都可写了。
因此本工具把两件事拆开：

    match_candidates()  纯匹配：只读 world + v3，算出「每条出处唯一命中哪个 msg_uid」，与 scope 无关；
    apply_sources()     落地：重新读 migration_map 现指向的对象 → 过 ScopePolicy → 差量写入 + 审计。

匹配结果可以用 `--match-cache` 存成 JSON；搬家之后 `--apply-only <cache>` 直接落地，不必重算匹配
（缓存按 `source_pk` 存，不按 object_id——搬家是「归档旧对象 + 新建群内对象」，id 会全变，source_pk 不变）。

统计口径（两层，都报）：
- **可回溯**：出处四元组能在 ±10 分钟窗口里唯一定位到一条 msg_uid 的**条数**（纯匹配能力，与 scope 无关）；
- **可落地**：其中对象已在群作用域、现在就能写进 object_sources 的条数；
- 差额 = **待搬家后重跑**的条数。

本工具的职责（做）：
1. 证据：保守正则抽「出处」四元组 → 同发言人 + ±10 分钟 + 归一后引文是正文子串 → **恰好 1 条**才算命中；
   多条的进 ambiguous，0 条的进 no_match，抽不出的进 no_quote，都不猜；
2. 别名：只从两类文本抽——正文显式写出的「也叫 / 别名 / 又称 / 简称 / 俗称 / 别称 X」，
   以及正文第一行「名称：X」与对象名不一致时的次级写法；同一对象同一 scope、match_mode=substring；
3. 别名写入前过 scope_policy.check_alias；证据写入前过 scope_policy.check_source；
4. 每个真写入的对象在同**一个事务**里：INSERT object_sources / aliases → repo.touch_object（版本 +1、写 outbox）
   → ontology.audit.append(action="w9_add_sources", actor_type="migration", from_version=None, to_version=当前版本)；
5. --dry-run 只读打开库：打印「category | 可回溯 | 可落地 | 写入证据数 | 未解决 | 别名数」表 + 各 category
   抽取成功率，结构上不可能写（total_changes 必须是 0）。

不做（明确不做，避免越界）：
- 不写 v3（只读）、不反向写 index.db、不连网络、不调模型、不改 schema、不改 docs/；
- 不碰 `manual_review:大事记` 那 99 行（owner 决议：skipped，不建对象，§11.1），只处理 status=mapped 的行；
- 不猜作用域：Global 对象挂群消息来源按 §3.6 需要发布审批。默认记 `global_needs_sharing_approval` 跳过；
  只有操作者显式给 `--approved-by <审批人>` 才按 §3.6 发布审批路径写入（审批不许脚本编造）；
- 不改对象类型 / 作用域 / 名字（那是 w9-b / w9-c / w9-d / w9_rescope 的活）；不做物理删除。

幂等：写入前逐条查「是否已经是这个状态」（object_sources 按 (object_id,msg_uid,source_role)、
aliases 按 (scope_id,alias,target_object_id)），没有新行就**整个对象跳过**（不 touch、不写审计）；
连跑两次第二次 0 变更。

用法：
    python tools/w9_sources_aliases.py --dry-run
    python tools/w9_sources_aliases.py --match-cache data/w9-match-cache.json --dry-run   # 先存匹配结果
    python tools/w9_sources_aliases.py --apply-only data/w9-match-cache.json --dry-run    # 搬家后只落地
    python tools/w9_sources_aliases.py --report data/w9-sources-report.json
退出码：0 = 跑完（详见报告）；2 = 库不可用/参数矛盾。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.ontology import scope_policy as sp  # noqa: E402
from wxbot_studio.storage import db as dbmod  # noqa: E402
from wxbot_studio.storage.schema_world import utc_now_iso  # noqa: E402

# ---------------------------------------------------------------- 常量

#: migration_map 里本工具负责的那批行（只处理 v3 knowledge 的 mapped 行）。
SOURCE_SYSTEM = "wxbot_v3"
SOURCE_TABLE = "knowledge"
STATUS_MAPPED = "mapped"

#: 审计行标识（稳定字符串，别改：审计只追加，改了会让历史与将来对不上）。
ACTION_ADD_SOURCES = "w9_add_sources"
ACTOR_ID = "tools.w9_sources_aliases"

#: 每个对象最多留几条证据（§2.3 没限制；超过 5 条说明这条知识引用了一整段对话，该做 episode）。
MAX_SOURCES_PER_OBJECT = 5

#: 引文时间的匹配窗口：±10 分钟（任务给定）。
MATCH_WINDOW_MS = 10 * 60 * 1000

#: v3 的「出处」时间是北京时间（群聊本地时间），不带时区标记。
LOCAL_TZ = timezone(timedelta(hours=8))

#: 归一后引文的最短长度：低于 2 字等于没法判定唯一性，直接进未解决（不猜）。
MIN_QUOTE_CHARS = 2

#: 别名长度区间（任务给定：2–20 字）。
ALIAS_MIN_LEN = 2
ALIAS_MAX_LEN = 20

#: 未解决原因码（写进报告，便于统计与复查）。
R_NO_QUOTE = "no_quote"                        # 正文没有「出处」块
R_NO_MATCH = "no_match"                        # 有引文，但窗口内没人说这句
R_AMBIGUOUS = "ambiguous"                      # 窗口内有多条都含这句
R_TOO_SHORT = "quote_too_short"                # 归一后引文太短（<2 字），无法判定唯一
R_GLOBAL = "global_needs_sharing_approval"     # 唯一命中，但对象在 Global：§3.6 要求发布审批
R_GROUP_MISMATCH = "source_group_mismatch"     # 唯一命中，但消息不在对象所在群
R_ARCHIVED = "target_archived"                 # 目标对象已归档（别的 W9 任务归档了它）
R_MISSING = "target_missing"                   # migration_map 指向的对象不存在
R_ALIAS_CONFLICT = "alias_conflict"            # 同 scope 里这个别名已属于别的对象
R_ALIAS_SCOPE = "alias_scope_denied"           # 别名过不了 scope_policy.check_alias

EXIT_OK = 0
EXIT_UNAVAILABLE = 2

#: 匹配缓存的格式版本（改了匹配算法就该 +1，避免旧缓存被静默当成新结果）。
CACHE_SCHEMA = 1


# ---------------------------------------------------------------- 纯函数：引文四元组

#: 「出处」块：`- 出处：2026-09-19 20:22 成员乙：「也够来的」`
#: 保守之处（宁可抽不出，也不抽错）：日期必须 YYYY-MM-DD、时间必须带时分、发言人 1–20 字且不含
#: 空白/冒号/引号、引文必须被 「」/『』/“” 包住。
QUOTE_LINE_RE = re.compile(
    r"出处[：:]\s*"
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+"
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<speaker>[^\s：:「」『』\u201c\u201d]{1,20})\s*[：:]\s*"
    r"[「『\u201c](?P<quote>[^」』\u201d]{1,60})[」』\u201d]"
)

#: 只用来判断「有没有出处块」，不参与抽取成功率的分子。
QUOTE_MARKER_RE = re.compile(r"出处[：:]")

#: 归一化要丢掉的字符：空白、常见中英文标点、括号引号与纯符号。
#: 只做「去空白/去标点」，不折叠汉字、不做同义词（同义词就是猜）。
_PUNCT_RE = re.compile(
    r"[\s\u3000"
    r",，.。!！?？;；:：、'\"‘’“”「」『』（）()《》〈〉【】\[\]{}"
    r"\-—–~～·…\/／\\|@#$%^&*+=<>＜＞"
    r"]+"
)


def normalize_for_match(text) -> str:
    """把正文/引文归一成「只剩信息字符」的形式，用于子串判定。

    为什么先替换字面量反斜杠+n：真实数据里出现过 `那难绷的情节\\n更难绷了`（六个字符，不是换行），
    不先吃掉它，反斜杠会被当标点删掉、留下一个多余的 n，子串就对不上了。
    """
    raw = str(text or "")
    for literal in ("\\n", "\\r", "\\t"):
        raw = raw.replace(literal, " ")
    return _PUNCT_RE.sub("", raw)


@dataclass(frozen=True)
class QuoteRef:
    """从「出处」块里抽出的一个四元组（ts_ms 已是 epoch 毫秒）。"""

    date_text: str
    time_text: str
    ts_ms: int
    speaker: str
    quote: str


def parse_quote_refs(content) -> list:
    """从一段正文里抽出所有「出处」四元组；抽不出返回空列表。"""
    refs = []
    for match in QUOTE_LINE_RE.finditer(str(content or "")):
        date_text = match.group("date")
        time_text = match.group("time")
        try:
            year, month, day = (int(part) for part in date_text.split("-"))
            pieces = [int(part) for part in time_text.split(":")]
            while len(pieces) < 3:
                pieces.append(0)
            stamp = datetime(year, month, day, pieces[0], pieces[1], pieces[2], tzinfo=LOCAL_TZ)
        except ValueError:
            continue  # 日期本身不成立（2 月 30 日之类）：这条四元组作废，不猜
        refs.append(QuoteRef(
            date_text=date_text,
            time_text=time_text,
            ts_ms=int(stamp.timestamp() * 1000),
            speaker=match.group("speaker").strip(),
            quote=match.group("quote").strip(),
        ))
    return refs


def has_quote_block(content) -> bool:
    return bool(QUOTE_MARKER_RE.search(str(content or "")))


# ---------------------------------------------------------------- 纯函数：别名

#: 别名词标记（任务给定五类 + 「别称」同义写法，别称在真实数据里也出现）。
#: 后面允许：`/别称` 组合写法（`- 简称/别称：AG、AG超玩会`）、`它/其` 单字填充（`群里也叫它「大红」`）、
#: 一个可选冒号，然后要么是被引号/星号包住的名字，要么是「干净词 ＋ 强终止符」的名字。
ALIAS_MARK_RE = re.compile(
    r"(?:也叫|别名|又称|简称|俗称|别称)(?:/(?:别称|别名))?(?:它|其)?[：:]?\s*"
    r"(?:"
    r"(?P<open>[「『\u201c\"'*【])\s*\**"
    r"(?P<quoted>[^\s，。；、,！？!?：:「」『』\u201c\u201d\"'（）()\[\]【】/／*]+?)"
    r"\s*\**"
    r"(?P<close>[」』\u201d\"'*】])"
    r"|"
    r"(?P<bare>[^\s，。；、,！？!?：:「」『』\u201c\u201d\"'（）()\[\]【】/／*]+)"
    r"(?=[，。；、,）)】」\s/／]|$)"
    r")"
)

#: 正文第一行的「名称：X」标签（只认这些明确在**报名字**的标签）。
#: 为什么不把「全称 / 别称 / 出处」也算进来：「全称」是解释而不是别名，那会把「王者荣耀职业联赛」
#: 这种描述当别名写进去——那是编造，不是抽取。
FIRST_LINE_LABEL_RE = re.compile(r"^(名称|梗名|词条|书名|标题|名字)[：:]\s*(.+)$")

#: 至少含一个汉字或字母数字（纯符号/纯空白丢弃）。
_HAS_CONTENT_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")

#: 行首「只剩项目符号/空白」的判定：这种行是**本对象自己的标签行**（`- 别名：X`），
#: 不必再要求同行出现对象名；行中出现（`- 对抗路（俗称边路）`）才要求。
_LABEL_ONLY_PREFIX_RE = re.compile(r"^[-*·•\s\u3000]*$")

#: 裸词候选里的「句式助词」：`别名：AG粉丝的俗称` 抽出来的是半句话，不是名字。
#: 只对**没有引号**的候选生效；作者明确写了引号的别名一律放行（`也叫「会赢的」`）。
_SENTENCE_PARTICLES = "的是为与和或及把被让就都也还"

#: 对象名切成「名字词」用的分隔符（空格、斜杠、括号、标点）。
_NAME_SPLIT_RE = re.compile(r"[\s\u3000/／|｜·・,，、;；:：!！?？\-—–~～…（）()\[\]【】「」『』\u201c\u201d\"'*]+")


def is_clean_token(text) -> bool:
    """别名候选的词形判定：2–20 字、不含空白与标点、不是纯符号、不是纯数字。"""
    value = str(text or "").strip()
    if not (ALIAS_MIN_LEN <= len(value) <= ALIAS_MAX_LEN):
        return False
    if not _HAS_CONTENT_RE.search(value):
        return False
    if value.isdigit():  # 纯数字（如 "2026"）不是别名
        return False
    return normalize_for_match(value) == value  # 归一前后一致 ⇒ 没有标点/空白混进来


def name_tokens(canonical_name) -> list:
    """把对象名切成 2 字以上的「名字词」，用于判断某个别名是不是在说这个对象。

    例：`KPL 是什么` → [KPL, 是什么]；`送者如岚 / 送岚（梦岚）` → [送者如岚, 送岚, 梦岚]。
    """
    tokens = []
    for piece in _NAME_SPLIT_RE.split(str(canonical_name or "")):
        piece = piece.strip()
        if len(piece) >= 2 and piece not in tokens:
            tokens.append(piece)
    return tokens[:8]


def extract_aliases(content, canonical_name) -> list:
    """从正文抽别名候选（只抽、不判重、不写库）。

    两个来源，别的一概不算：
    1. 显式标记：也叫 / 别名 / 又称 / 简称 / 俗称 / 别称 X —— 并且**同一行里必须出现对象名的一个名字词**。
       为什么加这条：真实数据 `- 对抗路（俗称边路 / 上路）` 这一行在「五个位置」这条知识里，
       但它说的是「对抗路」，不是「五个位置」；不校验主体就会把别人的别名挂到这条知识上（= 编造）。
    2. 正文第一行「名称：X」—— X 与对象名不同，且 X 是干净词形（`黑闪` 之于 `黑闪（咒术回战）`）。
       X 自带括号注解（`五条悟（角色定番）`）的不收：那是注解不是别名。
    """
    text = str(content or "")
    name = str(canonical_name or "").strip()
    tokens = name_tokens(name)
    found = []

    for match in ALIAS_MARK_RE.finditer(text):
        quoted = match.group("quoted")
        value = (quoted or match.group("bare") or "").strip()
        if not is_clean_token(value):
            continue
        if not quoted and any(char in value for char in _SENTENCE_PARTICLES):
            continue  # 裸词里带句式助词 → 抽到的是半句话，不是名字
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        line = text[line_start:] if line_end < 0 else text[line_start:line_end]
        prefix = text[line_start:match.start()]
        label_line = bool(_LABEL_ONLY_PREFIX_RE.match(prefix))
        if not label_line and not any(token in line for token in tokens):
            continue  # 行中提到别的东西，且没提本对象 → 这个别名不是它的
        found.append(value)

    first_line = ""
    for line in text.splitlines():
        if line.strip():
            first_line = line.strip()
            break
    label_match = FIRST_LINE_LABEL_RE.match(first_line)
    if label_match:
        value = label_match.group(2).strip()
        if value and value != name and is_clean_token(value):
            found.append(value)

    unique = []
    for value in found:
        if value == name or value in unique:
            continue
        unique.append(value)
    return unique


# ---------------------------------------------------------------- 数据装载

#: 各类对象「显示名」从哪张子表、哪一列读（别名去重要用，也用来判断「别名 != 自己名字」）。
DISPLAY_NAME_COLUMN = {
    "member": ("members", "display_name"),
    "work": ("works", "title"),
    "entity": ("entities", "canonical_name"),
    "meme": ("memes", "term"),
    "chapter": ("chapters", "title"),
    "episode": ("episodes", "topic_title"),
}


def _chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def load_scopes(conn) -> dict:
    return {int(row["id"]): str(row["scope_type"])
            for row in conn.execute("SELECT id, scope_type FROM scopes")}


def load_objects(conn, object_ids) -> dict:
    out = {}
    ids = sorted({int(value) for value in object_ids})
    for chunk in _chunks(ids, 500):
        marks = ",".join(["?"] * len(chunk))
        for row in conn.execute(
            "SELECT id, object_type, scope_id, status, version FROM objects WHERE id IN (" + marks + ")",
            tuple(chunk),
        ):
            out[int(row["id"])] = dict(row)
    return out


def object_display_name(conn, object_id, object_type) -> str:
    spec = DISPLAY_NAME_COLUMN.get(str(object_type))
    if spec is None:
        return ""
    table, column = spec
    row = conn.execute(
        "SELECT " + column + " FROM " + table + " WHERE object_id = ?", (int(object_id),)
    ).fetchone()
    return "" if row is None else str(row[0] or "")


def load_v3_knowledge(v3_conn, source_pks) -> dict:
    """只读取出这次要用的 v3 knowledge 行（按 id 分批取，避免超长 OR 列表）。"""
    out = {}
    ids = sorted({int(value) for value in source_pks if str(value).strip().isdigit()})
    for chunk in _chunks(ids, 400):
        marks = ",".join(["?"] * len(chunk))
        for row in v3_conn.execute(
            "SELECT id, group_id, category, title, content FROM knowledge WHERE id IN (" + marks + ")",
            tuple(chunk),
        ):
            out[str(row["id"])] = dict(row)
    return out


def mapped_rows(conn) -> list:
    """migration_map 里 status=mapped 的行（本工具的全部输入）。"""
    return [dict(row) for row in conn.execute(
        "SELECT source_pk, target_type, target_id, note FROM migration_map"
        " WHERE source_system = ? AND source_table = ? AND status = ?"
        " ORDER BY source_pk",
        (SOURCE_SYSTEM, SOURCE_TABLE, STATUS_MAPPED),
    )]


def category_of(note) -> str:
    """从 migration_map.note 取 category（格式 `category:群里的梗; group:...`）。"""
    for piece in str(note or "").split(";"):
        piece = piece.strip()
        if piece.startswith("category:"):
            return piece[len("category:"):].strip()
    return ""


# ---------------------------------------------------------------- 匹配（纯读）


def find_message_candidates(conn, speaker, ts_ms, quote) -> tuple:
    """在 ±10 分钟窗口里找「同发言人 且 归一后正文含引文」的消息。

    返回 (strong_rows, normalized_quote)；normalized_quote 太短时 strong_rows 恒为空。
    「强匹配」的定义刻意只有三条：同发言人、时间在窗口内、归一后引文是正文子串。
    不加任何模糊相似度——那会把「差不多像」写成证据。
    """
    normalized = normalize_for_match(quote)
    if len(normalized) < MIN_QUOTE_CHARS:
        return [], normalized
    rows = conn.execute(
        "SELECT msg_uid, group_scope_id, sender_name, ts_ms, content FROM messages"
        " WHERE sender_name = ? AND ts_ms BETWEEN ? AND ?"
        " ORDER BY ts_ms, msg_uid",
        (str(speaker), int(ts_ms) - MATCH_WINDOW_MS, int(ts_ms) + MATCH_WINDOW_MS),
    ).fetchall()
    strong = [dict(row) for row in rows if normalized in normalize_for_match(row["content"])]
    return strong, normalized


def match_candidates(world, v3) -> dict:
    """**纯匹配**：对每个 mapped 对象，算出「出处四元组唯一命中哪条消息」。

    这里**不看 scope、不看对象状态**——那是 apply_sources 的事。
    输出 bundle 按 source_pk 索引（搬家会换 object_id，source_pk 不会变），可直接存盘复用。
    """
    rows = mapped_rows(world)
    object_ids = [int(row["target_id"]) for row in rows if str(row["target_id"] or "").strip().isdigit()]
    objects = load_objects(world, object_ids)
    knowledge = load_v3_knowledge(v3, [row["source_pk"] for row in rows])

    bundle_rows = []
    stats = {"mapped_rows": len(rows), "with_quote_block": 0, "parsed_quads": 0}
    for row in rows:
        source_pk = str(row["source_pk"])
        knowledge_row = knowledge.get(source_pk) or {}
        content = str(knowledge_row.get("content") or "")
        target_text = str(row["target_id"] or "").strip()
        obj = objects.get(int(target_text)) if target_text.isdigit() else None
        canonical_name = ""
        if obj is not None:
            canonical_name = object_display_name(world, int(obj["id"]), obj["object_type"])

        refs = parse_quote_refs(content)
        quote_block = has_quote_block(content)
        stats["with_quote_block"] += 1 if quote_block else 0
        stats["parsed_quads"] += len(refs)

        matches = []
        problems = []
        for ref in refs:
            strong, normalized = find_message_candidates(world, ref.speaker, ref.ts_ms, ref.quote)
            at_text = ref.date_text + " " + ref.time_text
            if len(normalized) < MIN_QUOTE_CHARS:
                problems.append({"reason": R_TOO_SHORT, "detail": {
                    "speaker": ref.speaker, "quote": ref.quote, "at": at_text,
                    "normalized_len": len(normalized)}})
                continue
            if not strong:
                problems.append({"reason": R_NO_MATCH, "detail": {
                    "speaker": ref.speaker, "quote": ref.quote, "at": at_text}})
                continue
            if len(strong) > 1:
                problems.append({"reason": R_AMBIGUOUS, "detail": {
                    "speaker": ref.speaker, "quote": ref.quote, "at": at_text,
                    "candidate_count": len(strong),
                    "candidates": [item["msg_uid"] for item in strong[:5]]}})
                continue
            hit = strong[0]
            matches.append({
                "msg_uid": str(hit["msg_uid"]),
                "msg_group_scope_id": int(hit["group_scope_id"]),
                "ts_ms": int(hit["ts_ms"]),
                "delta_ms": abs(int(hit["ts_ms"]) - int(ref.ts_ms)),
                "quote": ref.quote,
                "speaker": ref.speaker,
                "at": at_text,
            })

        # 同一 msg 只留一条（去重），其余按「与原引文时间差」排序后再截断，顺序可复现。
        deduped = {}
        for item in matches:
            current = deduped.get(item["msg_uid"])
            if current is None or item["delta_ms"] < current["delta_ms"]:
                deduped[item["msg_uid"]] = item
        ordered = sorted(deduped.values(), key=lambda item: (item["delta_ms"], item["ts_ms"], item["msg_uid"]))
        matches = ordered[:MAX_SOURCES_PER_OBJECT]

        if quote_block and not refs:
            problems.append({"reason": R_NO_QUOTE, "detail": {"note": "有出处行但四元组抽不出"}})
        elif not quote_block:
            problems.append({"reason": R_NO_QUOTE, "detail": {"note": "正文无出处块"}})

        bundle_rows.append({
            "source_pk": source_pk,
            "category": category_of(row["note"]),
            "canonical_name": canonical_name,
            "has_quote_block": quote_block,
            "quad_count": len(refs),
            "matches": matches,
            "problems": problems,
            "aliases": extract_aliases(content, canonical_name),
        })

    return {
        "schema": CACHE_SCHEMA,
        "generated_at": utc_now_iso(),
        "match_window_ms": MATCH_WINDOW_MS,
        "stats": stats,
        "rows": bundle_rows,
    }


# ---------------------------------------------------------------- 落地（写）


def object_source_role(object_type) -> str:
    """证据角色：成员对象用 member_evidence，其余一律 evidence。

    为什么不用 origin / chapter_part：`出处`行给的是「这条知识依据哪一句话」，而不是
    「作品正文由此切出」或「事件起源」——那两种角色需要逐条人判断，脚本猜不得。
    """
    return "member_evidence" if str(object_type) == "member" else "evidence"


def _deny_reason(object_scope_type, object_scope_id, msg_group_scope_id) -> str:
    """把一次 ScopePolicy 拒绝翻译成稳定原因码。

    Global 与「同群不符」要分开统计：前者是「还没搬家」，后者是「证据落在了别的群」，
    两者的处置完全不同（前者等 w9_rescope，后者要人看）。
    """
    if str(object_scope_type) == sp.GLOBAL:
        return R_GLOBAL
    return R_GROUP_MISMATCH


def _current_target(conn, source_pk):
    """按 source_pk 查 migration_map **现在**指向的对象（搬家后会自动指向新对象）。"""
    row = conn.execute(
        "SELECT target_id FROM migration_map WHERE source_system = ? AND source_table = ? AND source_pk = ?",
        (SOURCE_SYSTEM, SOURCE_TABLE, str(source_pk)),
    ).fetchone()
    if row is None:
        return None
    text = str(row[0] or "").strip()
    return int(text) if text.isdigit() else None


def _existing_source_keys(conn, object_id) -> set:
    return {(str(row["msg_uid"]), str(row["source_role"])) for row in conn.execute(
        "SELECT msg_uid, source_role FROM object_sources WHERE object_id = ?", (int(object_id),)
    )}


def _existing_aliases(conn, object_id) -> set:
    return {str(row["alias"]) for row in conn.execute(
        "SELECT alias FROM aliases WHERE target_object_id = ?", (int(object_id),)
    )}


def _alias_owner_in_scope(conn, scope_id, alias):
    """同一 scope 里这个别名已经指向别的对象时返回那个对象 id（否则 None）。

    为什么查：aliases 的唯一键是 (scope_id, alias, target_object_id)，两个对象可以抢同一个别名，
    那会让检索命中两份。冲突时**不写**，记进未解决，留给人判断谁是正主。
    """
    row = conn.execute(
        "SELECT target_object_id FROM aliases WHERE scope_id = ? AND alias = ?",
        (int(scope_id), str(alias)),
    ).fetchone()
    return None if row is None else int(row[0])


def apply_sources(world, bundle, *, dry_run=False, approved_by="") -> dict:
    """**落地**：按 bundle 里的匹配结果，过 ScopePolicy → 差量写入 → 审计 → 汇总。

    为什么落地时要重读 migration_map：搬家（w9_rescope）会「归档旧对象 + 新建群内对象」，
    object_id 全变而 source_pk 不变；按 source_pk 重解析才能让同一份缓存搬家前后都能用。
    """
    scopes = load_scopes(world)
    approved = bool(str(approved_by or "").strip())
    stamp = utc_now_iso()

    per_category = {}
    unresolved = []
    planned = []
    applied = []
    totals = {
        "objects": 0, "traceable": 0, "landable": 0, "sources": 0, "aliases": 0,
        "unresolved": 0, "no_evidence": 0, "pending_rescope": 0,
        "objects_traceable": 0, "objects_landable": 0, "objects_changed": 0,
    }

    for row in bundle.get("rows", []):
        source_pk = str(row.get("source_pk"))
        category = str(row.get("category") or "(无类别)")
        bucket = per_category.setdefault(category, {
            "objects": 0, "traceable": 0, "landable": 0, "sources": 0, "aliases": 0,
            "unresolved": 0, "pending_rescope": 0,
        })
        bucket["objects"] += 1
        totals["objects"] += 1

        problems = list(row.get("problems") or [])
        matches = list(row.get("matches") or [])
        bucket["traceable"] += len(matches)
        totals["traceable"] += len(matches)
        if matches:
            totals["objects_traceable"] += 1

        object_id = _current_target(world, source_pk)
        obj = None
        if object_id is not None:
            found = load_objects(world, [object_id]).get(int(object_id))
            obj = found
        if obj is None:
            problems.append({"reason": R_MISSING, "detail": {"source_pk": source_pk}})
            writable = []
        elif str(obj["status"]) != sp.ACTIVE:
            problems.append({"reason": R_ARCHIVED, "detail": {"object_id": int(object_id)}})
            writable = []
        else:
            object_id = int(obj["id"])
            object_type = str(obj["object_type"])
            scope_id = int(obj["scope_id"])
            scope_type = str(scopes.get(scope_id, ""))
            role = object_source_role(object_type)
            writable = []
            for item in matches:
                decision = sp.check_source(
                    scope_type, scope_id, int(item["msg_group_scope_id"]), approved,
                )
                if decision.allowed:
                    writable.append(dict(item, source_role=role))
                else:
                    problems.append({"reason": _deny_reason(scope_type, scope_id, int(item["msg_group_scope_id"])),
                                     "detail": {
                                         "object_id": object_id,
                                         "object_scope_type": scope_type,
                                         "object_scope_id": scope_id,
                                         "msg_uid": item["msg_uid"],
                                         "msg_group_scope_id": int(item["msg_group_scope_id"]),
                                         "quote": item.get("quote"),
                                         "policy_code": decision.code,
                                         "policy_message": decision.message,
                                     }})
        bucket["landable"] += len(writable)
        totals["landable"] += len(writable)
        if writable:
            totals["objects_landable"] += 1
        bucket["pending_rescope"] += max(len(matches) - len(writable), 0)
        totals["pending_rescope"] += max(len(matches) - len(writable), 0)

        new_sources = []
        new_aliases = []
        existing_sources = set()
        if object_id is not None and obj is not None and str(obj["status"]) == sp.ACTIVE:
            # 无论这次能不能写，都要先看库里已有什么：
            # 「未解决 / 仍无证据」按「库里到底有没有证据」算，不按「这次插了几行」算——
            # 否则幂等重跑时会把已经补好的对象全部重新报成未解决。
            existing_sources = _existing_source_keys(world, object_id)
        if writable:
            new_sources = [item for item in writable
                           if (item["msg_uid"], item["source_role"]) not in existing_sources]
            # source_order 按匹配时间升序（0,1,2...），可复现。
            new_sources = sorted(new_sources, key=lambda item: (item["ts_ms"], item["msg_uid"]))

        if object_id is not None and obj is not None and str(obj["status"]) == sp.ACTIVE:
            existing_names = _existing_aliases(world, object_id)
            current_name = object_display_name(world, object_id, obj["object_type"])
            alias_scope_type = str(scopes.get(int(obj["scope_id"]), ""))
            global_id = next((sid for sid, kind in scopes.items() if kind == sp.GLOBAL), 0)
            for alias in row.get("aliases") or []:
                if not is_clean_token(alias) or alias == current_name or alias in existing_names:
                    continue
                # §9.1 要求别名也过 ScopePolicy：别名 scope 用对象自己的 scope，
                # Global 别名只能指向 Global 对象（这里 target 就是对象本身，恒成立，仍照规判定）。
                alias_decision = sp.check_alias(
                    alias_scope_type, int(obj["scope_id"]), int(obj["scope_id"]), global_id)
                if not alias_decision.allowed:
                    problems.append({"reason": R_ALIAS_SCOPE, "detail": {
                        "alias": alias, "policy_code": alias_decision.code,
                        "object_id": object_id}})
                    continue
                owner = _alias_owner_in_scope(world, int(obj["scope_id"]), alias)
                if owner is not None and owner != object_id:
                    problems.append({"reason": R_ALIAS_CONFLICT, "detail": {
                        "alias": alias, "owner_object_id": owner, "object_id": object_id}})
                    continue
                new_aliases.append(alias)

        bucket["sources"] += len(new_sources)
        bucket["aliases"] += len(new_aliases)
        totals["sources"] += len(new_sources)
        totals["aliases"] += len(new_aliases)
        has_evidence = bool(existing_sources) or bool(new_sources)
        if not has_evidence:
            bucket["unresolved"] += 1
            totals["unresolved"] += 1
            totals["no_evidence"] += 1

        unresolved.append({
            "source_pk": source_pk,
            "object_id": object_id,
            "category": category,
            "name": row.get("canonical_name") or "",
            "traceable": len(matches),
            "landable": len(writable),
            "sources_written": len(new_sources),
            "aliases_written": len(new_aliases),
            "reasons": problems,
        })

        if new_sources or new_aliases:
            planned.append({"object_id": object_id, "sources": len(new_sources),
                            "aliases": len(new_aliases)})
            if not dry_run:
                applied.append(_write_one(world, obj, object_id, row, new_sources, new_aliases,
                                          approved_by=approved_by if approved else "", stamp=stamp))

    planned_sources = sum(item["sources"] for item in planned)
    planned_aliases = sum(item["aliases"] for item in planned)
    applied_sources = sum(item["sources"] for item in applied)
    applied_aliases = sum(item["aliases"] for item in applied)
    totals["objects_changed"] = 0 if dry_run else len(applied)
    totals["objects_planned"] = len(planned)
    report = {
        "schema": CACHE_SCHEMA,
        "generated_at": utc_now_iso(),
        "dry_run": bool(dry_run),
        "approved_by": str(approved_by or ""),
        "match_bundle_generated_at": bundle.get("generated_at"),
        "per_category": per_category,
        "totals": totals,
        # planned = 这次「应该写什么」（dry-run 也照算，供人审）；
        # applied = 这次「真的写进去什么」（dry-run 恒为 0）；
        # total_changes 只数 applied —— 硬约束：--dry-run 的 total_changes 必须为 0。
        "planned": {"objects": len(planned), "sources": planned_sources,
                    "aliases": planned_aliases,
                    "total_changes": planned_sources + planned_aliases},
        "applied": {"objects": len(applied), "sources": applied_sources,
                    "aliases": applied_aliases,
                    "total_changes": applied_sources + applied_aliases},
        "changes": planned,
        "unresolved": unresolved,
        "total_changes": applied_sources + applied_aliases,
        "audit_rows": 0 if dry_run else len(applied),
    }
    return report


def _write_one(world, obj, object_id, row, new_sources, new_aliases, *, approved_by, stamp) -> dict:
    """一个对象一个事务：插来源 / 插别名 → touch 对象 → 追加审计。

    为什么 touch 也在同一事务：§5.3.3 要求「来源关系变更必须与对应对象变更在同一事务内完成」，
    而 outbox 事件是索引看见这次变化的唯一通道（§8.3）。audit.append 不自开事务，正好落在这里。
    """
    scope_id = int(obj["scope_id"])
    with repo.transaction(world):
        for order, item in enumerate(new_sources):
            world.execute(
                "INSERT INTO object_sources(object_id, msg_uid, source_role, source_order,"
                " sharing_approved, approved_by, approved_at, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(object_id), str(item["msg_uid"]), str(item["source_role"]), int(order),
                    1 if approved_by else 0,
                    str(approved_by or ""),
                    stamp if approved_by else None,
                    stamp,
                ),
            )
        for alias in new_aliases:
            world.execute(
                "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                (str(alias), int(object_id), scope_id, "substring", stamp, stamp),
            )
        new_version = repo.touch_object(world, int(object_id))
        audit.append(
            world,
            target_object_id=int(object_id),
            action=ACTION_ADD_SOURCES,
            to_version=int(new_version),
            actor_type="migration",
            actor_id=ACTOR_ID,
            from_version=None,
            after={
                "source_pk": str(row.get("source_pk")),
                "sources_added": [
                    {"msg_uid": item["msg_uid"], "source_role": item["source_role"],
                     "sharing_approved": 1 if approved_by else 0}
                    for item in new_sources
                ],
                "aliases_added": list(new_aliases),
            },
        )
    return {
        "object_id": int(object_id), "version": int(new_version),
        "sources": len(new_sources), "aliases": len(new_aliases),
    }


# ---------------------------------------------------------------- 报告输出


def print_table(report) -> None:
    """主表：category | 对象 | 可回溯 | 可落地 | 写入证据数 | 未解决 | 别名数。"""
    header = ("category", "对象", "可回溯", "可落地", "写入证据数", "未解决", "别名数")
    rows = []
    for category in sorted(report["per_category"]):
        bucket = report["per_category"][category]
        rows.append((category, bucket["objects"], bucket["traceable"], bucket["landable"],
                     bucket["sources"], bucket["unresolved"], bucket["aliases"]))
    width = max([len(header[0])] + [len(row[0]) for row in rows] + [10])

    def line(cells):
        return "%s | %s | %s | %s | %s | %s | %s" % (
            str(cells[0]).ljust(width), str(cells[1]).rjust(5), str(cells[2]).rjust(7),
            str(cells[3]).rjust(7), str(cells[4]).rjust(10), str(cells[5]).rjust(7),
            str(cells[6]).rjust(7),
        )

    print(line(header))
    print("-" * (width + 50))
    for row in rows:
        print(line(row))
    print("-" * (width + 50))
    totals = report["totals"]
    print(line(("总计", totals["objects"], totals["traceable"], totals["landable"],
                totals["sources"], totals["unresolved"], totals["aliases"])))


def print_extraction_table(bundle) -> None:
    """各 category 的「出处」抽取成功率（任务要求：先统计有多少行能抽出四元组）。"""
    per_category = {}
    for row in bundle.get("rows", []):
        category = str(row.get("category") or "(无类别)")
        bucket = per_category.setdefault(category, {"rows": 0, "with_quote_block": 0, "quads": 0})
        bucket["rows"] += 1
        bucket["with_quote_block"] += 1 if row.get("has_quote_block") else 0
        bucket["quads"] += int(row.get("quad_count") or 0)
    print("")
    print("出处抽取成功率（分母 = 该 category 的 mapped 对象数）")
    print("%s | %s | %s | %s" % ("category".ljust(10), "对象".rjust(5), "含出处".rjust(6), "抽出四元组".rjust(10)))
    for category in sorted(per_category):
        bucket = per_category[category]
        total = bucket["rows"] or 1
        print("%s | %5d | %6d | %10d  (%d%%)" % (
            category.ljust(10), bucket["rows"], bucket["with_quote_block"], bucket["quads"],
            int(round(100.0 * bucket["quads"] / total))))
    stats = bundle.get("stats") or {}
    total = int(stats.get("mapped_rows") or 0) or 1
    print("%s | %5d | %6d | %10d  (%d%%)" % (
        "总计".ljust(10), int(stats.get("mapped_rows") or 0), int(stats.get("with_quote_block") or 0),
        int(stats.get("parsed_quads") or 0),
        int(round(100.0 * int(stats.get("parsed_quads") or 0) / total))))


def print_reason_histogram(report) -> None:
    """未解决原因分布（Global 单独一类：不是 bug，是当前正确行为）。"""
    from collections import Counter
    counts = Counter()
    policy_codes = Counter()
    for row in report["unresolved"]:
        for problem in row["reasons"]:
            counts[problem["reason"]] += 1
            detail = problem.get("detail") or {}
            if detail.get("policy_code"):
                policy_codes[(problem["reason"], detail["policy_code"])] += 1
    if not counts:
        return
    print("")
    print("未解决原因分布（条数）")
    for reason in sorted(counts):
        print("  %-32s %d" % (reason, counts[reason]))
    for (reason, code), value in sorted(policy_codes.items()):
        print("  %-32s %d   (scope_policy: %s)" % (reason + " / " + code, value, code))


# ---------------------------------------------------------------- 主流程


def run(world_path, v3_path, *, dry_run=False, report_path=None, cache_path=None,
        apply_only=None, approved_by="") -> dict:
    """跑一遍：匹配（或读缓存）→ 落地 → 打印。dry_run 时库以只读打开，结构上不可能写。"""
    if apply_only:
        bundle = json.loads(Path(apply_only).read_text(encoding="utf-8"))
        if int(bundle.get("schema") or 0) != CACHE_SCHEMA:
            raise SystemExit("匹配缓存格式不认识（schema=" + str(bundle.get("schema")) + "）")
    else:
        bundle = None

    world = dbmod.connect(world_path, readonly=dry_run)
    try:
        if bundle is None:
            v3 = dbmod.connect(v3_path, readonly=True)
            try:
                bundle = match_candidates(world, v3)
            finally:
                v3.close()
        if cache_path:
            path = Path(cache_path)
            if str(path.parent):
                path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        report = apply_sources(world, bundle, dry_run=dry_run, approved_by=approved_by)
        report["db"] = str(world_path)
        report["v3_db"] = str(v3_path)
        if cache_path:
            report["match_cache_path"] = str(cache_path)
        if apply_only:
            report["apply_only"] = str(apply_only)
        if report_path:
            path = Path(report_path)
            if str(path.parent):
                path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            report["report_path"] = str(path)
        return report, bundle
    finally:
        world.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="W9-a：补证据链（object_sources）与别名（aliases）")
    ap.add_argument("--db", default=str(ROOT / "data" / "world.db"), help="world.db 路径（测试请指向副本）")
    ap.add_argument("--v3-db", default=str(ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"),
                    help="v3 bot.db 路径（只读打开）")
    ap.add_argument("--dry-run", action="store_true", help="只打印将改什么；只读打开库，结构上不可能写")
    ap.add_argument("--report", default=None, help="统计 + 未解决清单写到这个 JSON 文件")
    ap.add_argument("--match-cache", default=None,
                    help="把匹配结果（按 source_pk 索引）存到这个 JSON；搬家后可用 --apply-only 复用")
    ap.add_argument("--apply-only", default=None,
                    help="跳过匹配，直接拿 --match-cache 存下的 JSON 落地（搬家后重跑用）")
    ap.add_argument("--approved-by", default="",
                    help="给 Global 对象挂群来源时的发布审批人（§3.6）；不给则这些条目记 global_needs_sharing_approval")
    args = ap.parse_args(argv)

    world_path = Path(args.db)
    v3_path = Path(args.v3_db)
    if not world_path.is_file():
        print("找不到 world.db：" + str(world_path), file=sys.stderr)
        return EXIT_UNAVAILABLE
    if not args.apply_only and not v3_path.is_file():
        print("找不到 v3 bot.db：" + str(v3_path), file=sys.stderr)
        return EXIT_UNAVAILABLE

    report, bundle = run(
        world_path, v3_path, dry_run=args.dry_run, report_path=args.report,
        cache_path=args.match_cache, apply_only=args.apply_only, approved_by=args.approved_by,
    )

    prefix = "[dry-run] " if report["dry_run"] else ""
    totals = report["totals"]
    print(prefix + "mapped 行 %d；参与判定对象 %d；出处四元组 %d 条" % (
        int(bundle.get("stats", {}).get("mapped_rows") or 0), totals["objects"],
        int(bundle.get("stats", {}).get("parsed_quads") or 0)))
    print("")
    print_table(report)
    print_extraction_table(bundle)
    print_reason_histogram(report)
    print("")
    print(prefix + "可回溯 %d 条 / 可落地 %d 条 / 待搬家后重跑 %d 条（可回溯对象 %d 个、可落对象 %d 个）" % (
        totals["traceable"], totals["landable"], totals["pending_rescope"],
        totals["objects_traceable"], totals["objects_landable"]))
    print(prefix + "涉及对象 %d；应写入证据 %d 条 / 别名 %d 条；审计 %d 行；total_changes=%d" % (
        report["planned"]["objects"], report["planned"]["sources"], report["planned"]["aliases"],
        report["audit_rows"], report["total_changes"]))
    report_hint = report.get("report_path") or "（未指定 --report，清单未落盘）"
    if report["dry_run"]:
        print(prefix + "将补 %d 条证据、%d 条别名；%d 个对象仍无证据（清单见 %s）" % (
            report["planned"]["sources"], report["planned"]["aliases"], totals["no_evidence"], report_hint))
    else:
        print("补了 %d 条证据、%d 条别名，%d 个对象仍无证据（清单见 %s）" % (
            report["applied"]["sources"], report["applied"]["aliases"], totals["no_evidence"], report_hint))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
