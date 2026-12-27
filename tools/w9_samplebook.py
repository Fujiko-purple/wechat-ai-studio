"""tools.w9_samplebook · W9-b：把 v3「示例作品05」287 条碎片重构成 1 部作品 + 章节 + 设定实体。

状态：W9-b 实现（任务 w9-fix-samplebook）。方案来自 docs/design/knowledge-taxonomy.md §4（示例作品05）、
§10（作用域方案 A）、§11（owner 2026-12-10 决议：分类按「形状」判）。

背景（实测数据，2026-12-10）：
- migration_map 里 note 含 `category:示例作品05` 的共 287 行，全部 status=mapped/archived、target_type=entity；
- 这 287 个对象全是 entity（entity_type=示例作品05），里面有「《示例作品05》第 01 章 · 片段 1/5」这类碎片；
- chapters 表 0 行；全部 287 个对象的 scope 都是 1（Global），因为 v3 knowledge.group_id 全为空。

本工具的职责（做）：
1. 逐条读 v3 原文（**只读**，AGENTS 铁律 1），按写死的规则分三类：chapter / setting / other；
2. 章片按「第 NN 章」归并：按片段序号 k 排序，用 "\\n\\n" 拼接成**一个** chapter 对象，
   order_no 用真实章号（原号，如 1/3/4/5），title 用「第 NN 章」，char_count 用拼接后长度；
3. 设定**原地改标签**（owner/Lead 2026-12-10 裁决）：那 164 条设定碎片本身就是同一份内容的碎片，
   所以不 create+archive，而是 `repo.update_object(id, version, {"entity_type": "setting",
   "domain": "示例作品05"})`，少 164 个重复对象；审计 action 用 `w9_samplebook_setting`，before/after 带
   旧/新 entity_type。**已归档的设定碎片改不动**（repo 对归档对象一律拒绝 update），这些留原样并报出来；
4. 章片对象一律 archive_object（软归档，不物理删除，§9.6），并在 migration_map 的 note 追加
   `→ chapter:<id>`，让「这条旧数据去哪了」可回溯；设定行的 note 追加 `(relabel_in_place)`，status 不动
   （对象没换、仍 active，写 archived 会是假话）；
5. 每次真写入（新建/归档）在同一事务里写一条 audit_logs（actor_type=migration）；
6. 一个事务里做完；连跑两次第二次 0 变更；--dry-run 只读打开库，结构上不可能写。

不做（明确不做，避免越界）：
- 不写 v3、不反向写 index.db、不连网络、不调模型；
- 不物理删除、不合并「疑似同一实体」的设定（同义归并要人判断，宁可留在原样）；
- 不改 schema：`migration_map.status` 的 DDL CHECK 只有 mapped/needs_review/skipped/archived/failed，
  **没有 merged**，所以本工具把 status 落成 `archived` 并在 note 写 `→ chapter:<id>`；一旦将来按 ADR
  放开 CHECK，_merge_status() 会自动改用 `merged`（无需改调用处）；
- 不写 object_sources：v3 knowledge 的 source 列 287 条全是 `manual`，没有 msg 级指针；而且这些对象
  落在 Global，按 scope_policy.check_source 给 Global 对象挂群消息来源需要 sharing_approved=1 + 审批人，
  属 w9-a 的活（证据留给 w9-a），本工具只在报告里写明。
- 不建 aliases：别名表是给检索匹配用的，把「番茄注册名」这类候选塞进去会污染召回；别名归 w9-a 统一处理，
  本工具只把候选书名写进 work.overview 留档。

契约：docs/design/knowledge-taxonomy.md §3/§4/§10/§11；docs/contracts/database-schema.md §2.2/§2.8；
      ontology/repo.py（唯一写入口）、ontology/audit.py（审计只追加）、§9.6（不物理删除）

用法：
    python tools/w9_samplebook.py --dry-run                 # 只读打开 world.db，打印「将改什么」
    python tools/w9_samplebook.py                           # 真写（默认 data/world.db）
    python tools/w9_samplebook.py --world D:/copy/world.db --v3 ../wechat-ai-bot-v3/data/bot.db
    python tools/w9_samplebook.py --dry-run --json          # 机读报告
    python tools/w9_samplebook.py --dry-run --sample 10     # 章片/设定各 5 条抽样（肉眼过判界线）
退出码：0 = 完成且对账通过；1 = 数据内部矛盾（作用域不一致 / 对账不平）；2 = 库不可用。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db  # noqa: E402

# ---------------------------------------------------------------- 常量

#: 本工具只处理 v3 的这一个分类（写死：换分类必须是新任务，不是改参数）。
CATEGORY = "示例作品05"

#: migration_map 的定位（§2.8：source_system + source_table + source_pk）。
SOURCE_SYSTEM = "wxbot_v3"
SOURCE_TABLE = "knowledge"

#: 目标对象上的标签（domain 用 v3 分类名：它现在只是领域标签，不再是类型）。
DOMAIN = CATEGORY
ENTITY_TYPE_SETTING = "setting"
WORK_TYPE = "novel"

#: 作品标题的兜底值（只在 v3 原文没有自我声明时才用；用时会写进 overview 第一句）。
FALLBACK_TITLE = CATEGORY
FALLBACK_TITLE_NOTE = "标题暂用 v3 分类名，待 owner 命名"

#: 章节拼接分隔符（任务书口径）。
FRAGMENT_JOINER = "\n\n"

#: 归档审计的稳定 action 字符串（只追加，不许改名：改名等于丢掉历史语义）。
ACTION_CREATE = "w9_samplebook_create"
ACTION_ARCHIVE = "w9_samplebook_archive"
ACTION_SETTING = "w9_samplebook_setting"
ACTOR_TYPE = "migration"
ACTOR_ID = "tools/w9_samplebook.py"

#: migration_map.note 里标记「已经合并好」的箭头（幂等的判据之一）。
MERGE_MARK = "→ "

#: 设定「原地改标签」留在 note 里的标记（对象没换，所以不写箭头；幂等靠它）。
RELABEL_MARK = "relabel_in_place"

#: 章片「已合并」在 note 里的完整标记。为什么不用裸箭头判断：w9_rescope 之类的前置步骤也可能
#: 往 note 里写箭头/括号说明，只要匹配更长的串才不会把「只是被搬过家」误认成「已经并过章」。
MERGED_CHAPTER_MARK = MERGE_MARK + "chapter:"

#: 抽样输出里把稳定的 reason code 翻成一句人话（仅供 --sample 阅读，不参与判定）。
REASON_TEXT = {
    "chapter_marker+narrative": "标题有章号 + 正文是叙事文体 → 章片（并入 chapter）",
    "chapter_marker_but_not_narrative": "有章号但正文不是叙事 → 不动",
    "list_marks": "正文是 [人物事实]/[群友作品] 这类列表式 → 设定",
    "author_header": "正文带「｜作者：」资料头 → 设定",
    "title_has_setting": "标题含「设定」→ 设定",
    "title_prefix_" + CATEGORY: "标题以「" + CATEGORY + "」开头 → 设定",
    "no_chapter_marker_no_setting_marks": "既无章号也无设定标记 → 不动",
}

#: migration_map.status 想要的值 / DDL CHECK 现状允许的替代值。
MERGE_STATUS_TARGET = "merged"
MERGE_STATUS_FALLBACK = "archived"

#: 报告里每类明细最多列多少条（够定位，不刷屏）。
MAX_DETAILS = 20

#: 判定 kind。
KIND_CHAPTER = "chapter"
KIND_SETTING = "setting"
KIND_OTHER = "other"

#: 退出码（与 tools/check_*.py 对齐）。
EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_UNAVAILABLE = 2

# ---------------------------------------------------------------- 纯函数：章号与片段

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

#: 「第 NN 章」：阿拉伯数字优先，也接受中文数字（数据里目前全是阿拉伯数字）。
_CHAPTER_NO_RE = re.compile(r"第\s*([0-9]{1,3}|[零〇一二三四五六七八九十百两]{1,6})\s*章")

#: 「片段 k/M」分片标记。
_FRAGMENT_RE = re.compile(r"片段\s*([0-9]{1,3})\s*/\s*([0-9]{1,3})")

#: v3 正文开头那一行分片标记（●【《示例作品05》第 01 章 · 片段 1/5】），拼接时要去掉：
#: 它是「这一条是第几片」的元数据，不是正文；留着会让一章正文里反复出现同一行。
_FRAGMENT_HEADER_RE = re.compile(r"^【[^】]*片段[^】]*】$")


def chinese_to_int(text: str):
    """把中文数字（一 / 二十一 / 九十九 / 一百零二）读成整数；读不出返回 None。

    为什么自己写而不是引库：本仓零第三方依赖（AGENTS 环境事实），而且只需要支持章号量级。
    读不出时返回 None 而不是猜一个值——猜错的章号会让 order_no 乱序，比不处理更坏。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    total = 0
    pending = 0
    for char in raw:
        if char in _CN_DIGITS:
            pending = _CN_DIGITS[char]
        elif char == "十":
            total += (pending or 1) * 10
            pending = 0
        elif char == "百":
            total += (pending or 1) * 100
            pending = 0
        else:
            return None
    return total + pending


def parse_chapter_marker(title):
    """解析标题里的章号与分片标记，返回 dict；不是章节标题返回 None。

    返回键：chapter_no（int，真实章号）/ fragment_index（int 或 None）/ fragment_total。
    「第 01 章」不带「片段 k/M」也认（单段成章：fragment_index=1, total=1）。
    分片标记自相矛盾（k > M、k < 1）时判为「读不准」，返回 None，交给 other，不硬猜。
    """
    text = str(title or "")
    match = _CHAPTER_NO_RE.search(text)
    if match is None:
        return None
    chapter_no = chinese_to_int(match.group(1))
    if chapter_no is None or chapter_no <= 0:
        return None
    fragment = _FRAGMENT_RE.search(text)
    if fragment is None:
        return {"chapter_no": chapter_no, "fragment_index": None, "fragment_total": None}
    index, total = int(fragment.group(1)), int(fragment.group(2))
    if index < 1 or total < 1 or index > total:
        return None
    return {"chapter_no": chapter_no, "fragment_index": index, "fragment_total": total}


def strip_fragment_header(content):
    """去掉正文开头的分片标记行（以及它前面的空行），其余原样保留。"""
    lines = str(content or "").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and _FRAGMENT_HEADER_RE.match(lines[0].strip()):
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip("\n")


def first_content_line(content):
    """取正文（去掉分片标记后）的第一行非空文本：章片 1 的那一行是本章的章名诗句。"""
    for line in strip_fragment_header(content).splitlines():
        text = line.strip()
        if text:
            return text
    return ""


# ---------------------------------------------------------------- 纯函数：文体判定

#: 设定说明的列表式前缀（v3 的 Curator 产出就用这套标记，见 knowledge-taxonomy §9.3）。
LIST_PREFIXES = ("[人物事实]", "[群友作品]", "[群事件]", "[群梗]")

#: 记叙文体的两个硬信号：中文对话引号；段首两个全角空格（v3 正文的排版习惯）。
DIALOGUE_MARKS = ("“", "”")
INDENT = "\u3000\u3000"


def has_list_marks(content) -> bool:
    """正文里是否有「[人物事实]」这类列表式标记（取首列，避免正文中偶然出现）。"""
    for line in str(content or "").splitlines():
        if line.strip().startswith(LIST_PREFIXES):
            return True
    return False


def is_narrative(content) -> bool:
    """是否叙事文体：有成段的对话引号或成段的缩进正文。

    为什么两条都要：只看引号会把「设定里引用作者原话」误判成叙事；只看缩进会把
    粘贴时带缩进的设定误判成叙事。要求「缩进行数 >= 3」或「有对话引号且至少一行缩进」，
    在 287 条真实数据上两类完全可分（章片全部命中，设定全部不命中）。
    """
    lines = str(content or "").splitlines()
    indented = sum(1 for line in lines if line.startswith(INDENT))
    if indented >= 3:
        return True
    has_dialogue = any(mark in str(content or "") for mark in DIALOGUE_MARKS)
    return bool(has_dialogue and indented >= 1)


def setting_reason(title, content):
    """判定「这是设定说明」的理由字符串；不是设定返回 ""。命中顺序即规则顺序。"""
    if has_list_marks(content):
        return "list_marks"
    if "｜作者：" in str(content or ""):
        return "author_header"
    if "设定" in str(title or ""):
        return "title_has_setting"
    if str(title or "").startswith(CATEGORY):
        return "title_prefix_" + CATEGORY
    return ""


def classify(title, content):
    """一条 v3 知识的形状判定（**写死在代码里，可复查**）。

    判定顺序（顺序本身就是规则，改动手感会变，所以顺序写死并在报告里回显 reason）：
      1. 标题有「第 NN 章」→ 还要是叙事文体 → chapter；有章号但不是叙事 → other（不硬塞）；
      2. 有设定标记（列表式前缀 / 「｜作者：」头 / 标题含「设定」/ 标题以「示例作品05」开头）→ setting；
      3. 其余 → other（留在原样，进报告，不动）。
    返回 {"kind", "reason", **marker}。
    """
    marker = parse_chapter_marker(title)
    if marker is not None:
        if is_narrative(content) and not has_list_marks(content):
            result = {"kind": KIND_CHAPTER, "reason": "chapter_marker+narrative"}
            result.update(marker)
            return result
        return {"kind": KIND_OTHER, "reason": "chapter_marker_but_not_narrative"}
    reason = setting_reason(title, content)
    if reason:
        return {"kind": KIND_SETTING, "reason": reason}
    return {"kind": KIND_OTHER, "reason": "no_chapter_marker_no_setting_marks"}


# ---------------------------------------------------------------- 纯函数：作品标题

#: 「本书/小说/作品/书名 …… 叫|是|即|名为《X》」这一句式是**作者自己的断言**，可作为标题证据。
_TITLE_ASSERT_RE = re.compile(
    r"(?:小说|本书|作品|书名)[^。；\n]{0,10}?(?:叫|是|即|名为|名叫|称作|定名)《([^》]{1,40})》"
)

#: 任何《…》书名号引用（只用于报告「还出现过哪些名字」，不用于挑标题）。
_ANY_BOOK_NAME_RE = re.compile(r"《([^》]{1,40})》")


def extract_book_title(rows):
    """从原文里取作品标题（纯函数，可复查）。

    规则：只认「作者自己的书名断言」句式（见 _TITLE_ASSERT_RE），取 source_pk 最小的那条断言；
    断言所在那几段原文里出现的**其它**书名号一律进 alternates（带 knowledge id），
    作为「留档、不采纳」写进 overview：本工具不替 owner 决定哪个才是正式书名。
    一条断言都没有 → 回退 FALLBACK_TITLE，并置 pending_owner=True（overview 第一句要写明待命名）。
    **不**按《》出现次数投票：那是猜，猜错就变成一次不可回溯的造假。
    """
    assertions = []
    assert_pks = set()
    for row in rows:
        text = str(row.title or "") + "\n" + str(row.content or "")
        matches = list(_TITLE_ASSERT_RE.finditer(text))
        if not matches:
            continue
        assert_pks.add(row.source_pk)
        for match in matches:
            name = match.group(1).strip()
            if name:
                assertions.append((int(row.source_pk), name))
    if not assertions:
        mentions = {}
        for row in rows:
            for match in _ANY_BOOK_NAME_RE.finditer(str(row.content or "")):
                name = match.group(1).strip()
                if name:
                    mentions[name] = mentions.get(name, 0) + 1
        return {
            "title": FALLBACK_TITLE,
            "evidence_pks": [],
            "alternates": {name: [] for name in sorted(mentions, key=lambda n: (-mentions[n], n))[:5]},
            "pending_owner": True,
        }
    assertions.sort()
    title = assertions[0][1]
    evidence = [pk for pk, name in assertions if name == title]
    alternates = {}
    for row in rows:
        if row.source_pk not in assert_pks:
            continue
        for match in _ANY_BOOK_NAME_RE.finditer(str(row.content or "")):
            name = match.group(1).strip()
            if name and name != title:
                alternates.setdefault(name, set()).add(int(row.source_pk))
    return {"title": title, "evidence_pks": evidence, "alternates": alternates, "pending_owner": False}


_WXID_RE = re.compile(r"wxid_[0-9a-zA-Z]{6,}")


def extract_author_wxid(rows):
    """从原文里取作者的 wxid（只认「全库唯一出现」的那一个；多个就返回 None，不猜）。"""
    found = set()
    for row in rows:
        for match in _WXID_RE.finditer(str(row.content or "")):
            found.add(match.group(0))
    if len(found) != 1:
        return None
    return found.pop()


# ---------------------------------------------------------------- 数据模型


@dataclass
class SourceRow:
    """一行 v3 knowledge 及其在 world.db 里的现状（纯数据，不做判定）。"""

    source_pk: str
    target_id: str
    object_id: int
    object_status: str
    object_version: int
    scope_id: int
    migration_status: str
    migration_note: str
    canonical_name: str
    title: str
    content: str
    kind: str = KIND_OTHER
    reason: str = ""
    chapter_no: int = 0
    fragment_index: int = 0
    fragment_total: int = 0
    merged: bool = False


@dataclass
class ChapterPlan:
    """一章：由第 NN 章的若干片段按 k 排序拼成。"""

    chapter_no: int
    title: str
    content: str
    char_count: int
    summary: str
    source_pks: list


@dataclass
class SettingPlan:
    """一个设定实体：一条 v3 设定说明落成一个 entity(setting)。"""

    canonical_name: str
    summary: str
    source_pk: str


@dataclass
class Plan:
    """一次重构的完整计划（全部判定结果，尚未写库）。"""

    rows: list
    chapters: list
    settings: list
    others: list
    unresolved: list
    scope_ids: list
    dest_scope_ids: list
    work_title: str
    work_overview: str
    author_object_id: object
    author_display_name: str
    book: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 读库

_ROW_SQL = """
SELECT m.source_pk, m.target_id, m.status AS migration_status, m.note AS migration_note,
       o.id AS object_id, o.status AS object_status, o.version AS object_version,
       o.scope_id, COALESCE(e.canonical_name, '') AS canonical_name
  FROM migration_map m
  JOIN objects o ON CAST(o.id AS TEXT) = m.target_id
  LEFT JOIN entities e ON e.object_id = o.id
 WHERE m.source_system = ? AND m.source_table = ? AND m.note LIKE ?
 ORDER BY CAST(m.source_pk AS INTEGER), m.source_pk
"""


def _knowledge_by_pk(v3, pks):
    """批量读 v3 knowledge 的 title/content（分块 IN，避免 SQL 变量上限）。"""
    found = {}
    items = [int(pk) for pk in pks]
    for start in range(0, len(items), 200):
        chunk = items[start:start + 200]
        placeholders = ", ".join(["?"] * len(chunk))
        cursor = v3.execute(
            "SELECT id, COALESCE(title, '') AS title, COALESCE(content, '') AS content"
            " FROM knowledge WHERE id IN (" + placeholders + ")",
            tuple(chunk),
        )
        for row in cursor.fetchall():
            found[int(row[0])] = (str(row[1]), str(row[2]))
    return found


def load_source_rows(world, v3):
    """读 287 行并合并 v3 原文，返回 (rows, unresolved)。只读，不判定。

    候选口径（**不要改成按 scope 过滤**）：只按 `migration_map` 的 (source_system, source_table,
    note LIKE 'category:示例作品05') 选行，经 `migration_map.target_id` JOIN 到现有的那个对象。
    前置的 w9_rescope 会把 target_id 改指向「搬家后的新对象」，所以这条查询天然拿到活着的那一个；
    任何 `objects.scope_id = 1` 之类的硬编码在搬家后都会把候选查空。
    """
    cursor = world.execute(_ROW_SQL, (SOURCE_SYSTEM, SOURCE_TABLE, "%category:" + CATEGORY + "%"))
    raw = [dict(row) for row in cursor.fetchall()]
    contents = _knowledge_by_pk(v3, [row["source_pk"] for row in raw])
    rows, unresolved = [], []
    for item in raw:
        pk = str(item["source_pk"])
        try:
            object_id = int(pk)
        except (TypeError, ValueError):
            object_id = -1
        knowledge = contents.get(object_id)
        if knowledge is None:
            unresolved.append({
                "source_pk": pk,
                "reason": "v3_row_missing",
                "detail": "v3 knowledge 里找不到 id=" + pk,
            })
            continue
        title, content = knowledge
        kind = classify(title, content)
        rows.append(SourceRow(
            source_pk=pk,
            target_id=str(item["target_id"] or ""),
            object_id=int(item["object_id"]),
            object_status=str(item["object_status"]),
            object_version=int(item["object_version"]),
            scope_id=int(item["scope_id"]),
            migration_status=str(item["migration_status"]),
            migration_note=str(item["migration_note"] or ""),
            canonical_name=str(item["canonical_name"] or ""),
            title=title,
            content=content,
            kind=kind["kind"],
            reason=kind["reason"],
            chapter_no=int(kind.get("chapter_no") or 0),
            fragment_index=int(kind.get("fragment_index") or 0),
            fragment_total=int(kind.get("fragment_total") or 0),
            merged=MERGED_CHAPTER_MARK in str(item["migration_note"] or ""),
        ))
    return rows, unresolved


# ---------------------------------------------------------------- 组章


def chapter_title(chapter_no):
    """章节标题口径：两位补零的「第 NN 章」（与 v3 原文的分片标记一致）。"""
    return "第 %02d 章" % int(chapter_no)


def plan_chapters(rows):
    """把章片按章号归并成一章（纯函数）；返回 (chapters, unresolved)。

    完整性是硬要求：一个章的片段必须是 1..M 且不重复。只要缺片就**不建这一章**，
    整章的碎片进未解决清单——半章正文写进库比不写更坏（后人无法分辨是缺片还是原文如此）。
    """
    grouped = {}
    for row in rows:
        if row.kind != KIND_CHAPTER:
            continue
        grouped.setdefault(row.chapter_no, []).append(row)

    chapters, unresolved = [], []
    for chapter_no in sorted(grouped):
        pieces = sorted(grouped[chapter_no], key=lambda r: r.fragment_index or 1)
        indexes = [piece.fragment_index or 1 for piece in pieces]
        totals = sorted({piece.fragment_total or 1 for piece in pieces})
        pks = [piece.source_pk for piece in pieces]
        if len(set(indexes)) != len(indexes):
            unresolved.append({
                "chapter_no": int(chapter_no),
                "reason": "fragment_index_duplicate",
                "detail": "章号 " + str(chapter_no) + " 的片段序号重复：" + str(indexes),
                "source_pks": pks,
            })
            continue
        expected_total = totals[-1] if totals else 0
        if len(totals) != 1 or expected_total != len(pieces) or indexes != list(range(1, expected_total + 1)):
            unresolved.append({
                "chapter_no": int(chapter_no),
                "reason": "fragments_incomplete",
                "detail": "章号 " + str(chapter_no) + " 片段不全：序号=" + str(indexes)
                          + " 声称总数=" + str(totals),
                "source_pks": pks,
            })
            continue
        body = FRAGMENT_JOINER.join(strip_fragment_header(piece.content) for piece in pieces)
        verse = first_content_line(pieces[0].content)
        summary_parts = [
            "由 v3 knowledge 片段 " + str(len(pieces)) + " 段（id " + "、".join(pks) + "）按序拼接"
        ]
        if verse and len(verse) <= 40:
            summary_parts.append("原文首行：" + verse)
        chapters.append(ChapterPlan(
            chapter_no=int(chapter_no),
            title=chapter_title(chapter_no),
            content=body,
            char_count=len(body),
            summary="；".join(summary_parts),
            source_pks=list(pks),
        ))
    return chapters, unresolved


def alternates_text(book, *, limit=5):
    """把 alternates（书名 -> 出现在哪些 knowledge id）渲染成可读片段，便于 owner 复核。"""
    pieces = []
    for name in list(book["alternates"].keys())[:limit]:
        pks = sorted(book["alternates"][name])
        suffix = ("（id " + "、".join(str(pk) for pk in pks) + "）") if pks else ""
        pieces.append("《" + name + "》" + suffix)
    return "、".join(pieces)


def build_overview(*, book, author_name, author_wxid, rows, fragment_rows, chapters,
                   setting_rows, chapter_numbers, scope_id):
    """拼作品总览：每一句都能指回原文或本次实测计数，不写推测。"""
    parts = []
    if book["pending_owner"]:
        parts.append(FALLBACK_TITLE_NOTE + "。")
        if book["alternates"]:
            parts.append("原文里出现过的书名号（未采纳）：" + alternates_text(book) + "。")
    else:
        evidence = "、".join(str(pk) for pk in book["evidence_pks"])
        parts.append(
            "标题《" + book["title"] + "》取自 v3 原文里作者自己的书名断言（knowledge id " + evidence + "）。"
        )
        if book["alternates"]:
            parts.append(
                "断言所在的同一段原文里还有别的书名（本工具不采纳，留档给 owner 定名）："
                + alternates_text(book) + "。"
            )
    if author_name:
        wxid_note = ("，" + author_wxid) if author_wxid else ""
        parts.append("作者：" + author_name + wxid_note + "（已存在的 member 对象）。")
    missing = [n for n in range(1, (max(chapter_numbers) + 1) if chapter_numbers else 0) if n not in chapter_numbers]
    parts.append(
        "由 v3 knowledge「" + CATEGORY + "」" + str(rows) + " 条碎片重构："
        + str(fragment_rows) + " 条章片拼成 " + str(len(chapters)) + " 章"
        + (("（第 " + str(min(chapter_numbers)) + "–" + str(max(chapter_numbers)) + " 章，缺第 "
            + "、".join(str(n) for n in missing) + " 章）") if chapter_numbers and missing else "")
        + "，" + str(setting_rows) + " 条设定落 entity(setting)。"
    )
    parts.append(
        "作用域：scope " + str(scope_id) + "（287 条碎片原本都在此作用域，本工具不搬家）。"
    )
    parts.append("碎片对象全部软归档（§9.6 不物理删除），原文仍在 v3 只读库；血缘见 migration_map.note 的「→」。")
    return "".join(parts)


def destination_scope_ids(rows):
    """新对象该落在哪个作用域：只取「本轮真的会被写到」的对象（active 行）的 scope。

    为什么不用全部行：w9_rescope 只搬 active 的派生对象，v3 enabled=0 的那 105 条设定碎片会
    留在原作用域；它们本来就被跳过（归档对象不能 update），不该对「写入作用域」投否决票。
    全部行都归档时退回「全部行的 scope」，让报告如实显示而不是编一个值。
    """
    active = sorted({row.scope_id for row in rows if row.object_status == "active"})
    if active:
        return active
    return sorted({row.scope_id for row in rows})


def build_plan(rows, unresolved, *, authors_by_wxid):
    """把 287 行排成一份可执行计划（纯函数：同样输入必须给同样输出）。"""
    scope_ids = sorted({row.scope_id for row in rows})
    dest_scope_ids = destination_scope_ids(rows)
    chapters, chapter_unresolved = plan_chapters(rows)
    unresolved = list(unresolved) + chapter_unresolved

    settings = []
    others = []
    for row in rows:
        if row.kind == KIND_SETTING:
            settings.append(SettingPlan(
                canonical_name=row.canonical_name or row.title,
                summary=row.content,
                source_pk=row.source_pk,
            ))
        elif row.kind == KIND_OTHER:
            others.append({
                "source_pk": row.source_pk,
                "title": row.title,
                "reason": row.reason,
            })

    book = extract_book_title(rows)
    author_wxid = extract_author_wxid(rows)
    author_object_id = None
    author_name = ""
    if author_wxid and author_wxid in authors_by_wxid:
        author_object_id, author_name = authors_by_wxid[author_wxid]

    fragment_rows = sum(1 for row in rows if row.kind == KIND_CHAPTER)
    overview = build_overview(
        book=book,
        author_name=author_name,
        author_wxid=author_wxid,
        rows=len(rows),
        fragment_rows=fragment_rows,
        chapters=chapters,
        setting_rows=len(settings),
        chapter_numbers=[chapter.chapter_no for chapter in chapters],
        scope_id=dest_scope_ids[0] if len(dest_scope_ids) == 1 else dest_scope_ids,
    )
    return Plan(
        rows=rows,
        chapters=chapters,
        settings=settings,
        others=others,
        unresolved=unresolved,
        scope_ids=scope_ids,
        dest_scope_ids=dest_scope_ids,
        work_title=book["title"],
        work_overview=overview,
        author_object_id=author_object_id,
        author_display_name=author_name,
        book=book,
    )


def load_authors(world, wxid):
    """按 wxid 找已有 member，返回 {wxid: (object_id, display_name)}；找不到返回 {}。"""
    if not wxid:
        return {}
    row = world.execute(
        "SELECT object_id, display_name FROM members WHERE wxid = ?", (wxid,)
    ).fetchone()
    if row is None:
        return {}
    return {wxid: (int(row[0]), str(row[1]))}


# ---------------------------------------------------------------- 写库


def merge_status(conn):
    """migration_map.status 该写什么：DDL CHECK 允许 merged 就用 merged，否则退回 archived。

    为什么不在脚本里 ALTER TABLE：改约束属于架构变更，必须先有 ADR（AGENTS 铁律 5）；
    这里只在既有词表里挑一个语义最接近的值，并用 note 的「→」补上精确去向。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'migration_map'"
    ).fetchone()
    text = str(row[0]) if row is not None else ""
    return MERGE_STATUS_TARGET if ("'" + MERGE_STATUS_TARGET + "'") in text else MERGE_STATUS_FALLBACK


def _find_work(conn, plan):
    row = conn.execute(
        "SELECT o.id, o.version, w.overview FROM objects o JOIN works w ON w.object_id = o.id"
        " WHERE w.title = ? AND w.work_type = ? AND o.scope_id = ? AND o.status = 'active'"
        " ORDER BY o.id LIMIT 1",
        (plan.work_title, WORK_TYPE, int(plan.dest_scope_ids[0])),
    ).fetchone()
    return None if row is None else {"object_id": int(row[0]), "overview": str(row[2])}


def _find_chapter(conn, work_id, chapter):
    row = conn.execute(
        "SELECT c.object_id, c.content FROM chapters c JOIN objects o ON o.id = c.object_id"
        " WHERE c.work_object_id = ? AND c.order_no = ? AND o.status = 'active'"
        " ORDER BY c.object_id LIMIT 1",
        (int(work_id), int(chapter.chapter_no)),
    ).fetchone()
    return None if row is None else {"object_id": int(row[0]), "content": str(row[1])}


def _entity_labels(conn, object_id):
    """读一个 entity 当前的 (entity_type, domain)；不是 entity 返回 (None, None)。"""
    row = conn.execute(
        "SELECT entity_type, domain FROM entities WHERE object_id = ?", (int(object_id),)
    ).fetchone()
    if row is None:
        return (None, None)
    return (str(row[0]), str(row[1]))


def _audit_create(conn, object_id, *, object_type, label, extra=None):
    payload = {"object_type": object_type, "label": label, "tool": ACTOR_ID}
    if extra:
        payload.update(extra)
    return audit.append(
        conn,
        target_object_id=int(object_id),
        action=ACTION_CREATE,
        to_version=1,
        actor_type=ACTOR_TYPE,
        actor_id=ACTOR_ID,
        after=payload,
    )


def apply_plan(world, plan, *, dry_run=False) -> dict:
    """落地计划；返回报告 dict。dry_run=True 时一次写都不发生（只读连接兜底）。

    顺序（硬约束）：work → chapters → settings → 逐碎片归档 + migration_map + audit。
    全部在一个外层事务里：中途失败整体回滚，不会留下「work 建了、章节没建、碎片还 active」。
    """
    report = {
        "dry_run": bool(dry_run),
        "source_rows": len(plan.rows) + sum(
            1 for item in plan.unresolved if item.get("reason") == "v3_row_missing"
        ),
        "missing_rows": sum(1 for item in plan.unresolved if item.get("reason") == "v3_row_missing"),
        "chapter_rows": sum(1 for row in plan.rows if row.kind == KIND_CHAPTER),
        "setting_rows": sum(1 for row in plan.rows if row.kind == KIND_SETTING),
        "other_rows": len(plan.others),
        # 落地口径（每条源行只进一个桶，用于对账；与上面的「形状判定」桶互相独立）
        "out_chapter": 0,            # 本轮并进 chapter 并归档
        "out_chapter_prev": 0,       # 上一轮已经并过（note 有「→」）
        "out_relabel": 0,            # 本轮原地改标签 entity_type→setting
        "out_relabel_prev": 0,       # 上一轮已经改过标签（note 有 relabel 标记）
        "out_setting_archived": 0,   # 设定碎片早已归档：repo 拒绝更新归档对象，只能留原样
        "out_other": 0,
        "out_unresolved": 0,
        "chapters_created": 0, "chapters_reused": 0,
        "settings_relabeled": 0, "settings_already_labeled": 0,
        "fragments_archived": 0, "fragments_already_archived": 0,
        "migration_rows_updated": 0,
        "audit_rows": 0,
        "work_object_id": None, "work_created": False, "work_would_create": False,
        "chapter_numbers": [chapter.chapter_no for chapter in plan.chapters],
        "others": plan.others,
        "unresolved": list(plan.unresolved),
        "migration_status_used": MERGE_STATUS_FALLBACK,
        # total_changes 只数「写操作」：新建对象 + 归档对象 + migration_map 更新；
        # 审计行与 outbox 是这些写入的附带产物，单独用 audit_rows 报，不重复计入。
        "total_changes": 0,
    }
    if not plan.rows:
        return report

    status_value = merge_status(world) if not dry_run else MERGE_STATUS_FALLBACK
    report["migration_status_used"] = status_value
    scope_id = int(plan.dest_scope_ids[0])

    chapter_targets = {}   # chapter_no -> object_id（None = 未解决，碎片不动）

    work_fields = {"title": plan.work_title, "work_type": WORK_TYPE, "overview": plan.work_overview}
    if plan.author_object_id:
        work_fields["author_object_id"] = int(plan.author_object_id)

    with repo.transaction(world):
        # a. 作品
        existing = _find_work(world, plan)
        if existing is not None:
            report["work_object_id"] = existing["object_id"]
            work_id = existing["object_id"]
            if existing["overview"] != plan.work_overview:
                report["unresolved"].append({
                    "reason": "work_overview_drift",
                    "detail": "已存在同标题作品 #" + str(work_id) + " 的 overview 与本次推导不一致；未改动它",
                })
        elif dry_run:
            work_id = None
            report["work_created"] = False
            report["work_would_create"] = True
            report["audit_rows"] += 1
        else:
            work_id = repo.create_object(world, "work", scope_id, work_fields)
            report["work_object_id"] = work_id
            report["work_created"] = True
            report["total_changes"] += 1
            report["audit_rows"] += 1
            _audit_create(world, work_id, object_type="work", label=plan.work_title,
                          extra={"scope_id": scope_id})

        # b. 章节
        for chapter in plan.chapters:
            found = None
            if work_id is not None:
                found = _find_chapter(world, work_id, chapter)
            if found is not None and found["content"] == chapter.content:
                chapter_targets[chapter.chapter_no] = found["object_id"]
                report["chapters_reused"] += 1
                continue
            if found is not None:
                # 同号章节内容不同：绝不覆盖（那是别人的正文），整章碎片留在原样。
                chapter_targets[chapter.chapter_no] = None
                report["unresolved"].append({
                    "chapter_no": int(chapter.chapter_no),
                    "reason": "chapter_content_drift",
                    "detail": "作品下已有第 " + str(chapter.chapter_no) + " 章（对象 #" + str(found["object_id"])
                              + "）但正文与本次拼装不一致；未覆盖",
                    "source_pks": list(chapter.source_pks),
                })
                continue
            if dry_run:
                # dry-run 下作品可能还没建，但要用占位符让碎片侧能算出「将归档多少」。
                report["chapters_created"] += 1
                report["audit_rows"] += 1
                chapter_targets[chapter.chapter_no] = -1
                continue
            if work_id is None:
                # 作品没落地（只可能出现在存量库自相矛盾的场景）：本章碎片保持原样。
                chapter_targets[chapter.chapter_no] = None
                continue
            object_id = repo.create_object(world, "chapter", scope_id, {
                "work_object_id": int(work_id),
                "content": chapter.content,
                "order_no": int(chapter.chapter_no),
                "title": chapter.title,
                "chapter_summary": chapter.summary,
                "char_count": int(chapter.char_count),
            })
            chapter_targets[chapter.chapter_no] = object_id
            report["chapters_created"] += 1
            report["total_changes"] += 1
            report["audit_rows"] += 1
            _audit_create(world, object_id, object_type="chapter", label=chapter.title,
                          extra={"work_object_id": int(work_id), "order_no": int(chapter.chapter_no),
                                 "char_count": int(chapter.char_count),
                                 "source_pks": list(chapter.source_pks)})

        # c. 逐条落地 + 血缘 + 审计。每条源行只归入一个「落地桶」，对账才有意义。
        for row in plan.rows:
            if row.kind == KIND_OTHER:
                report["out_other"] += 1
                continue  # 留在原样（others 已登记原因）

            if row.kind == KIND_CHAPTER:
                # ---- 章片：归档 + note 写「→ chapter:<id>」
                if row.merged:
                    report["out_chapter_prev"] += 1
                    continue
                target_id = chapter_targets.get(row.chapter_no)
                if target_id is None:
                    report["out_unresolved"] += 1
                    report["unresolved"].append({
                        "source_pk": row.source_pk,
                        "reason": "target_not_resolved",
                        "detail": "章片对象 #" + str(row.object_id) + " 未归档：它所属的 chapter 没落地",
                    })
                    continue
                if target_id == -1:      # dry-run 占位：只用来拼「将改什么」
                    target_id = 0
                if row.object_status == "archived":
                    report["fragments_already_archived"] += 1
                elif dry_run:
                    report["fragments_archived"] += 1
                    report["audit_rows"] += 1
                else:
                    new_version = repo.archive_object(world, row.object_id, row.object_version)
                    report["fragments_archived"] += 1
                    report["total_changes"] += 1
                    report["audit_rows"] += 1
                    audit.append(
                        world,
                        target_object_id=int(row.object_id),
                        action=ACTION_ARCHIVE,
                        from_version=int(row.object_version),
                        to_version=int(new_version),
                        actor_type=ACTOR_TYPE,
                        actor_id=ACTOR_ID,
                        before={"status": "active", "object_type": "entity",
                                "canonical_name": row.canonical_name},
                        after={"merged_into": int(target_id), "merged_kind": "chapter",
                               "source_pk": row.source_pk, "category": CATEGORY},
                    )
                report["out_chapter"] += 1
                if dry_run:
                    report["migration_rows_updated"] += 1
                    continue
                new_note = (row.migration_note.rstrip() + "; " + MERGE_MARK
                            + "chapter:" + str(int(target_id)))
                world.execute(
                    "UPDATE migration_map SET status = ?, note = ?"
                    " WHERE source_system = ? AND source_table = ? AND source_pk = ?",
                    (status_value, new_note, SOURCE_SYSTEM, SOURCE_TABLE, row.source_pk),
                )
                report["migration_rows_updated"] += 1
                report["total_changes"] += 1
                continue

            # ---- 设定：原地改标签（不新建、不归档；对象 id 不变）
            if RELABEL_MARK in row.migration_note:
                report["out_relabel_prev"] += 1
                continue
            if row.object_status == "archived":
                # 归档对象一律被 repo.update_object 拒（scope_policy 判 object_archived）；
                # 它们早已下架，标签留在历史状态 —— 如实报出来，而不是绕过唯一写入口。
                report["out_setting_archived"] += 1
                continue
            current_type, current_domain = _entity_labels(world, row.object_id)
            if current_type is None:
                report["out_unresolved"] += 1
                report["unresolved"].append({
                    "source_pk": row.source_pk,
                    "reason": "entity_row_missing",
                    "detail": "对象 #" + str(row.object_id) + " 没有 entities 子表行，无法改标签",
                })
                continue
            if (current_type, current_domain) == (ENTITY_TYPE_SETTING, DOMAIN):
                report["settings_already_labeled"] += 1
            elif dry_run:
                report["settings_relabeled"] += 1
                report["audit_rows"] += 1
            else:
                new_version = repo.update_object(
                    world, row.object_id, row.object_version,
                    {"entity_type": ENTITY_TYPE_SETTING, "domain": DOMAIN},
                )
                report["settings_relabeled"] += 1
                report["total_changes"] += 1
                report["audit_rows"] += 1
                audit.append(
                    world,
                    target_object_id=int(row.object_id),
                    action=ACTION_SETTING,
                    from_version=int(row.object_version),
                    to_version=int(new_version),
                    actor_type=ACTOR_TYPE,
                    actor_id=ACTOR_ID,
                    before={"entity_type": current_type, "domain": current_domain},
                    after={"entity_type": ENTITY_TYPE_SETTING, "domain": DOMAIN,
                           "source_pk": row.source_pk, "category": CATEGORY,
                           RELABEL_MARK: True},
                )
            report["out_relabel"] += 1
            if dry_run:
                report["migration_rows_updated"] += 1
                continue
            new_note = (row.migration_note.rstrip() + "; entity_type→" + ENTITY_TYPE_SETTING
                        + "（" + RELABEL_MARK + "）")
            world.execute(
                "UPDATE migration_map SET note = ?"
                " WHERE source_system = ? AND source_table = ? AND source_pk = ?",
                (new_note, SOURCE_SYSTEM, SOURCE_TABLE, row.source_pk),
            )
            report["migration_rows_updated"] += 1
            report["total_changes"] += 1

    return report


# ---------------------------------------------------------------- 报告


def check_reconciliation(report):
    """对账：任何一条不平就说明有数据被漏掉或多算，必须报错而不是「看着像成功」。

    四组互相独立的恒等式（只用落地桶，不与「形状判定」桶混算）：
      ① 每条源行有且只有一个去向：入章 + 入章(上轮) + 改标签 + 改标签(上轮) + 已归档设定
         + 原样 + 未解决 = 源行数；
      ② 归档数 == 章片条数（设定原地改标签，不归档）：新归档 + 原已归档 = 入章 + 入章(上轮)；
      ③ 血缘/标签数 == 本轮真正动过的行：migration_map 更新 = 入章 + 改标签；
      ④ 审计数 == 本轮写操作数：work + chapters + 改标签 + 归档。
    为什么章节**对象**数不参与：合并就是「多条源数据 → 1 个对象」，39 个章节对象背后是 123 条源数据；
    把 39 与 123 相加必然对不上，所以「对象口径」和「条数口径」必须分开报。
    """
    chapter_total = report["out_chapter"] + report["out_chapter_prev"]
    touched = report["out_chapter"] + report["out_relabel"]
    rows = (chapter_total + report["out_relabel"] + report["out_relabel_prev"]
            + report["out_setting_archived"] + report["out_other"] + report["out_unresolved"])
    problems = []
    if rows != report["source_rows"]:
        problems.append("按条数对账不平：入章 %d + 入章(上轮) %d + 改标签 %d + 改标签(上轮) %d"
                        " + 已归档设定 %d + 原样 %d + 未解决 %d = %d ≠ %d"
                        % (report["out_chapter"], report["out_chapter_prev"], report["out_relabel"],
                           report["out_relabel_prev"], report["out_setting_archived"],
                           report["out_other"], report["out_unresolved"], rows, report["source_rows"]))
    archived = report["fragments_archived"] + report["fragments_already_archived"]
    # 上轮已处理过的章片本来就是归档状态，所以它们也算「已归档」，而不是漏账。
    if archived + report["out_chapter_prev"] != chapter_total:
        problems.append("按归档对账不平：新归档 %d + 原已归档 %d + 上轮已处理 %d = %d ≠ 章片条数 %d"
                        % (report["fragments_archived"], report["fragments_already_archived"],
                           report["out_chapter_prev"], archived + report["out_chapter_prev"],
                           chapter_total))
    if report["migration_rows_updated"] != touched:
        problems.append("按血缘对账不平：migration_map 更新 %d ≠ 入章+改标签 %d"
                        % (report["migration_rows_updated"], touched))
    expected_audit = (
        (1 if (report["work_created"] or report["work_would_create"]) else 0)
        + report["chapters_created"] + report["settings_relabeled"] + report["fragments_archived"]
    )
    if report["audit_rows"] != expected_audit:
        problems.append("按审计对账不平：audit_logs %d ≠ work+chapters+改标签+归档 %d"
                        % (report["audit_rows"], expected_audit))
    return problems


def acceptance_line(report):
    """任务书要求的那一行验收口径（N/M/K/T 都带数字）。"""
    work = report.get("work_object_id")
    if work is None:
        work_text = "1 work(待新建)"
    elif report.get("work_created"):
        work_text = "1 work(#" + str(work) + ")"
    else:
        work_text = "1 work(#" + str(work) + "，已存在)"
    reasons = sorted({str(item.get("reason")) for item in report["others"]})
    if report["out_setting_archived"]:
        reasons.append("setting_fragment_already_archived（repo 拒绝更新归档对象）")
    reason_text = "；".join(reasons) or "—"
    untouched = report["out_other"] + report["out_setting_archived"] + report["out_unresolved"]
    relabeled_total = report["settings_relabeled"] + report["out_relabel_prev"]
    archived_total = (report["fragments_archived"] + report["fragments_already_archived"]
                      + report["out_chapter_prev"])
    settings_detail = ("判为设定的 " + str(report["setting_rows"]) + " 条里，"
                       + str(relabeled_total) + " 条已原地改标签 entity_type→setting"
                       + ("，另 " + str(report["out_setting_archived"])
                          + " 条早先已归档、repo 拒绝更新归档对象故未改（计入「留在原样」）"
                          if report["out_setting_archived"] else ""))
    return (
        str(report["source_rows"]) + " 条 → " + work_text + " + "
        + str(len(report["chapter_numbers"])) + " chapters（由 " + str(report["chapter_rows"])
        + " 条章片拼成）+ " + str(report["setting_rows"]) + " settings（" + settings_detail + "）；归档 "
        + str(archived_total) + " 个章片（本次新归档 " + str(report["fragments_archived"])
        + "，此前已归档 " + str(report["fragments_already_archived"] + report["out_chapter_prev"])
        + "）；留在原样 " + str(untouched)
        + " 条（原因：" + reason_text + "）。"
    )


def sum_line(report):
    """按条相加的自检行（N 是对象数，不能与条数相加，所以单独给这条加法）。"""
    relabeled_total = report["settings_relabeled"] + report["out_relabel_prev"]
    chapter_pool = report["chapter_rows"]
    untouched = report["out_other"] + report["out_setting_archived"] + report["out_unresolved"]
    total = chapter_pool + relabeled_total + untouched
    mark = "✔" if total == report["source_rows"] else "✘"
    return ("按条相加：章片 " + str(chapter_pool) + " + 已改标签 " + str(relabeled_total)
            + " + 留在原样 " + str(untouched) + " = " + str(total) + " " + mark
            + "（源行 " + str(report["source_rows"]) + "；N=" + str(len(report["chapter_numbers"]))
            + " 是章节对象数，不参与这条加法）")


def reconciliation_line(report):
    return (
        "对账①（按条）：入章 " + str(report["out_chapter"])
        + " + 入章(上轮) " + str(report["out_chapter_prev"])
        + " + 改标签 " + str(report["out_relabel"])
        + " + 改标签(上轮) " + str(report["out_relabel_prev"])
        + " + 已归档设定 " + str(report["out_setting_archived"])
        + " + 原样 " + str(report["out_other"])
        + " + 未解决 " + str(report["out_unresolved"])
        + " = " + str(report["source_rows"])
        + "；对账②（按归档）：新归档 " + str(report["fragments_archived"])
        + " + 原已归档 " + str(report["fragments_already_archived"])
        + " + 上轮已处理 " + str(report["out_chapter_prev"])
        + " = 章片 " + str(report["out_chapter"] + report["out_chapter_prev"])
        + "；对账③（按血缘）：migration_map 更新 " + str(report["migration_rows_updated"])
        + " = 入章 + 改标签 " + str(report["out_chapter"] + report["out_relabel"])
        + "；对账④（按审计）：audit_logs " + str(report["audit_rows"])
        + " = work+chapters+改标签+归档 "
        + str((1 if (report["work_created"] or report["work_would_create"]) else 0)
              + report["chapters_created"] + report["settings_relabeled"]
              + report["fragments_archived"])
    )


def _spread(items, take):
    """从一列里等距取 take 条（第 0 条 + 均匀步长），让抽样覆盖整个桶而不是只看开头。"""
    if take <= 0 or not items:
        return []
    if take >= len(items):
        return list(items)
    step = len(items) / float(take)
    return [items[min(len(items) - 1, int(round(index * step)))] for index in range(take)]


def sample_lines(plan, count):
    """抽 count 条样本（按判定均匀分配），给人肉眼过「章片 / 设定」的分界线。

    输出「对象 id｜判定（源 id）｜一句话理由｜正文前 60 字」，顺序固定（source_pk 升序），
    所以同一个库反复跑得到同一份抽样，便于对方逐条对照原文。
    """
    if count <= 0 or not plan.rows:
        return []
    buckets = {}
    for row in plan.rows:
        buckets.setdefault(row.kind, []).append(row)
    kinds = sorted(buckets)
    per = count // len(kinds)
    remainder = count - per * len(kinds)
    picked = []
    for index, kind in enumerate(kinds):
        take = per + (1 if index < remainder else 0)
        picked.extend(_spread(buckets[kind], take))
    lines = []
    for row in picked:
        head = " ".join(str(row.content or "").split())[:60]
        lines.append(
            "  " + "对象 #" + str(row.object_id)
            + "｜" + row.kind + "（源 id " + row.source_pk + "）"
            + "｜" + REASON_TEXT.get(row.reason, row.reason)
            + "｜正文：" + head
        )
    return lines


def render(report, *, world_path, v3_path, plan, sample=0):
    """人读摘要（stdout）。数字优先，缺什么就写什么。"""
    lines = []
    lines.append("[W9-b 示例作品05] world=" + str(world_path) + " v3=" + str(v3_path)
                 + (" [dry-run]" if report["dry_run"] else ""))
    lines.append("[来源] " + str(report["source_rows"]) + " 条（migration_map.note 含 category:" + CATEGORY
                 + "，候选经 migration_map.target_id 取，不按 scope 过滤）")
    lines.append("[作用域] 写入 scope=" + str(plan.dest_scope_ids)
                 + "（取自将被写到的 active 碎片）；全部碎片现 scope=" + str(plan.scope_ids)
                 + ("（一致）" if len(plan.scope_ids) == 1 else "（含已归档的旧作用域，不参与判定）"))
    lines.append("[标题] " + plan.work_title
                 + ("（兜底：v3 分类名，overview 已写明待 owner 命名）" if plan.book["pending_owner"]
                    else "（证据：knowledge id " + "、".join(str(pk) for pk in plan.book["evidence_pks"]) + "）"))
    lines.append("[判定] 章片 " + str(report["chapter_rows"]) + " / 设定 " + str(report["setting_rows"])
                 + " / 其它 " + str(report["other_rows"]) + " / 未解决 " + str(len(report["unresolved"])))
    if sample:
        sample_out = sample_lines(plan, sample)
        lines.append("[抽样] " + str(len(sample_out)) + " 条（各判定均分，顺序固定）：")
        lines.extend(sample_out)
    work_created = 1 if report["work_created"] else 0
    work_text = str(work_created) if not report["work_would_create"] else "0（将新建 1）"
    lines.append("[新建] work " + work_text
                 + "／chapters " + str(report["chapters_created"]) + "（复用 " + str(report["chapters_reused"]) + "）")
    lines.append("[改标签] settings 原地改 " + str(report["settings_relabeled"])
                 + "／上一轮已改 " + str(report["out_relabel_prev"])
                 + "／已是 setting " + str(report["settings_already_labeled"])
                 + "／早先已归档改不动 " + str(report["out_setting_archived"]))
    lines.append("[归档] 章片新归档 " + str(report["fragments_archived"])
                 + "／原已归档 " + str(report["fragments_already_archived"])
                 + "／migration_map 更新 " + str(report["migration_rows_updated"])
                 + "（上一轮已处理 " + str(report["out_chapter_prev"] + report["out_relabel_prev"]) + "）"
                 + "／audit_logs " + str(report["audit_rows"])
                 + "／migration_map.status=" + report["migration_status_used"])
    lines.append("[验收] " + acceptance_line(report))
    lines.append("[加法] " + sum_line(report))
    lines.append("[对账] " + reconciliation_line(report))
    lines.append("[口径] N 是章节**对象**数（" + str(len(report["chapter_numbers"]))
                 + "），不是条数：N=39 背后是 「章片 " + str(report["chapter_rows"]) + "」条源数据；"
                 "设定既不新建也不归档，只原地改标签（" + str(report["setting_rows"]) + " 条里 "
                 + str(report["settings_relabeled"] + report["out_relabel_prev"]) + " 条已改成 setting，"
                 + str(report["out_setting_archived"]) + " 条早先已归档、repo 不允许更新归档对象故未改）——"
                 "所以 N+M+K+T 不能简单相加；按条分区以 [对账] ① 为准。")
    lines.append("[结果] total_changes=" + str(report["total_changes"]))
    if report["others"]:
        lines.append("[留在原样] 明细（最多 " + str(MAX_DETAILS) + " 条）：")
        for item in report["others"][:MAX_DETAILS]:
            lines.append("  - id=" + str(item.get("source_pk")) + " " + str(item.get("title"))
                         + " → 原因 " + str(item.get("reason")))
        if len(report["others"]) > MAX_DETAILS:
            lines.append("  … 其余 " + str(len(report["others"]) - MAX_DETAILS) + " 条略")
    if report["unresolved"]:
        lines.append("[未解决] 明细（最多 " + str(MAX_DETAILS) + " 条；这些条目按「宁可少改」保持原样）：")
        for item in report["unresolved"][:MAX_DETAILS]:
            lines.append("  - " + json.dumps(item, ensure_ascii=False))
        if len(report["unresolved"]) > MAX_DETAILS:
            lines.append("  … 其余 " + str(len(report["unresolved"]) - MAX_DETAILS) + " 条略")
    if report["dry_run"]:
        lines.append("[注意] dry-run：连接以只读方式打开，total_changes 恒为 0；上面的 [新建]/[归档] 是「将要」。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 入口


def run(*, world_path, v3_path, dry_run=False):
    """完整跑一次，返回 (report, plan)；库不可用抛 FileNotFoundError。"""
    world_path = Path(world_path)
    v3_path = Path(v3_path)
    if not world_path.is_file():
        raise FileNotFoundError("world.db 不存在：" + str(world_path))
    if not v3_path.is_file():
        raise FileNotFoundError("v3 库不存在（只读复用，不复制）：" + str(v3_path))

    world = db.connect(world_path, readonly=bool(dry_run))
    try:
        v3 = db.connect(v3_path, readonly=True)
        try:
            rows, unresolved = load_source_rows(world, v3)
        finally:
            v3.close()
        author_wxid = extract_author_wxid(rows)
        authors = load_authors(world, author_wxid)
        plan = build_plan(rows, unresolved, authors_by_wxid=authors)
        if not plan.rows:
            report = apply_plan(world, plan, dry_run=dry_run)
            return report, plan
        if len(plan.dest_scope_ids) != 1:
            # 只看「会被写到」的对象：已归档的碎片（w9_rescope 不搬它们）不参与这条判定。
            raise ValueError(
                "将被写入的碎片分布在多个作用域：" + str(plan.dest_scope_ids)
                + "（全部碎片的 scope=" + str(plan.scope_ids) + "）；按任务口径不猜，先报出来"
            )
        report = apply_plan(world, plan, dry_run=dry_run)
    finally:
        world.close()
    report["problems"] = check_reconciliation(report)
    return report, plan


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="W9-b：把 v3「示例作品05」287 条碎片重构成 1 部作品 + 章节 + 设定实体"
    )
    parser.add_argument("--world", default=str(ROOT / "data" / "world.db"),
                        help="world.db 路径（可以指向任意副本，本工具不改 v3、不改代码外的东西）")
    parser.add_argument("--v3", default=str(ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"),
                        help="v3 只读库路径")
    parser.add_argument("--dry-run", action="store_true", help="只读打开库，只打印将改什么")
    parser.add_argument("--json", action="store_true", help="额外输出机读 JSON 报告")
    parser.add_argument("--sample", type=int, default=0,
                        help="先抽 N 条（按判定均分，10 = 章片/设定各 5 条）供人肉眼复核判界线")
    args = parser.parse_args(argv)

    try:
        report, plan = run(
            world_path=args.world,
            v3_path=args.v3,
            dry_run=args.dry_run,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE
    except (sqlite3.Error, ValueError, repo.RepositoryError, audit.AuditError) as exc:
        print("执行失败：" + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return EXIT_PROBLEMS

    print(render(report, world_path=args.world, v3_path=args.v3, plan=plan,
                 sample=max(0, int(args.sample))))
    if args.json:
        payload = dict(report)
        payload["work_title"] = plan.work_title
        payload["work_overview"] = plan.work_overview
        payload["scope_ids"] = list(plan.scope_ids)
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    problems = report.get("problems") or []
    if problems:
        for item in problems:
            print("[对账失败] " + item, file=sys.stderr)
        return EXIT_PROBLEMS
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
