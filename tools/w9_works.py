"""tools.w9_works · W9-c：群友作品分流 + 标题清洗 + 长篇切章。

状态：W9 实现（任务 w9-work-type；口径见 docs/design/knowledge-taxonomy.md §5.1 / §11.3）。

职责：
- 只处理「群友作品」这一批：world.db 里 works 中由 v3 knowledge(category='群友作品') 迁来的 116 部
  （靠 migration_map.note LIKE 'category:群友作品%' 认定，**不按 title 猜、也不按 id 猜**）；
- 到 v3 只读库取每部作品的原文（world.db 的 works 只有 title/work_type/overview 摘要列，正文只在 v3），
  按**写死的判定表**把 work_type 判成 novel / poem / other；
- 标题清洗：只在原文里找得到**现成线索**（《X》/「标题：X」/首行短且像标题）时才改，找不到就原样保留；
- 长篇切章：只有 novel 且原文超过 3,000 字的才切（阈值与理由见下方常量），每章经 repo.create_object 建。

不做：
- 不碰 entity / meme / member 表；不碰「示例作品05」那批（note LIKE 'category:示例作品05%'，属 w9-b）；
- 不改 v3（URI mode=ro + PRAGMA query_only=1 双保险）、不改 index.db、不连网络、不调模型；
- 不编造标题：原文没有线索就保留原标题并在报告里计数；
- 不迁作用域：对象留在原来的 scope（当前 116 部都在 Global），章节跟着作品的作用域走，
  Global → 主群的搬迁由通用步骤 w9_rescope.py 统一做，本工具不掺和（否则两处互相打架）；
- 不物理删除、不合并对象、不改 scope（改 scope 等于换身份，必须走「归档 + 新建」）；
- 不写 proposals：这是确定性 Worker 直接写库（ADR-003），每一次写入都在同一事务里留一条 audit_logs。

硬约束（违反即返工）：
1. 一切 objects / works / chapters 写入都经 ontology.repo（create_object / update_object），
   本工具没有一处直写 objects 或六大子表的 SQL；
2. 幂等：连跑两次，第二次 total_changes 必须为 0（写入前先查「是不是已经是这个状态」）；
3. --dry-run 只打印计划，total_changes 恒为 0；
4. 每次真写入都在**同一个事务**里追加一条 audit_logs（actor_type='migration'）。

用法：
    python tools/w9_works.py --dry-run                 # 只打印将改什么（真库副本上先跑这个）
    python tools/w9_works.py --world data/world.db --v3 ../wechat-ai-bot-v3/data/bot.db
    python tools/w9_works.py --dry-run --json          # 机器可读报告
    python tools/w9_works.py --limit 5 --dry-run       # 只看前 5 部（排查用）
    python tools/w9_works.py --skip-chapters           # 只分流不切章
退出码：0 = 正常；1 = 有失败行；2 = 库不可用（缺库 / 表结构不对）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db  # noqa: E402

# ---------------------------------------------------------------- 常量

#: v3 knowledge 正文里的「原文」分隔符：分隔符之前是 v3 生成的头部（作者/日期/关键词/【类型】标签），
#: 之后才是作者本人写的正文。判定与切章**只看正文**，否则头部里的「【类型】小说」会把判定带偏。
CONTENT_MARKER = "———— 原文 ————"

#: 本任务的范围：只处理这一类 v3 分类。
SOURCE_CATEGORY = "群友作品"

#: 本工具写进 audit_logs.action 的稳定字符串（可被 SQL 直接筛出来复盘）。
AUDIT_ACTION_WORK_TYPE = "w9_work_type"
AUDIT_ACTION_WORK_TITLE = "w9_work_title"
AUDIT_ACTION_CHAPTER = "w9_chapter_create"
AUDIT_ACTOR_TYPE = "migration"

# ---- 判定表阈值（全部可复算：改一个数字，报告里的三类计数就会跟着变，没有「感觉」成分）

#: 诗行的上限平均行长。五言/七言带标点约 7~15 字，词句会稍长；实测本批诗词平均行长 8.9~15.4，
#: 而叙事散文普遍 >= 24。取 22 是为了让「赋 / 长歌」（平均 19~20 字）仍算诗行，又不把散文放进来。
POEM_MAX_AVG_LINE = 22.0

#: 诗行形态的篇幅上限：超过这个字数的「无对白短句」更可能是长篇散文，不再按诗词论。
#: 之所以不是任务书里的 400：本批有 9 部 >400 字但确实是诗/赋/歌词
#: （如《梦与恋歌》1,337 字歌词、《浩然此生折竹枝》969 字赋），一刀切 400 会把它们全推进 other。
POEM_MAX_VISIBLE_CHARS = 2000

#: 带「诗词标记」（正文头部【类型】诗词 或 标题带「（诗词）」）时的放宽行长：辞赋/骈文每行约 20~30 字。
POEM_MARKED_MAX_AVG_LINE = 30.0

#: 诗行形态至少要有多少行：一两行的「短句」不是诗，是设定/摘录
#: （实测一部 20 字的单行设定，平均行长 20 会误命中诗行形态）。
POEM_MIN_LINES = 3

#: 带标记时还要求至少这么多行（否则单句摘录也会被当成诗）。
POEM_MARKED_MIN_LINES = 6

#: 对白标记（“ ” 「 」）达到 3 处即视为「有对话的叙事」。
#: 为什么是 3：1~2 处往往只是诗里/梗概里引用了一句话（实测《夏花》1 处、《兴风作浪》2 处都是散文），
#: 而本批 48 部 v3 标注【类型】小说的作品，对白最少的一部也有 10 处。
NOVEL_MIN_DIALOGUE_MARKS = 3

#: 叙事的最小篇幅：短于 400 字的「一段话」不当作小说（本批 400 字以下全是设定/档案/单段摘录）。
NOVEL_MIN_VISIBLE_CHARS = 400

#: 长篇切章阈值（任务书：「只有 novel 且原文 > 3,000 字才切」）。
#: 理由：3,000 字的作品切成 1~2 章没有检索收益，反而多出对象与管理成本；
#: 而 5,000 字级别的作品如果整体只有一个 chunk 集，命中粒度太粗（knowledge-taxonomy §5.1）。
#: 所以「切」的门槛取 3,000、「每章大小」取 2,000（一章约 2~3 个切片）。
CHAPTER_SPLIT_MIN_CHARS = 3000

#: 自动分段时每章的目标字数（按正文非空白字计）。
CHAPTER_TARGET_CHARS = 2000

#: 末尾残余段小于这个字数就并进上一章（避免出现「第 3 章只有 20 字」这种垃圾章）。
CHAPTER_TAIL_MERGE_CHARS = 500

#: 自动分段生成的章标题格式（写死，便于将来按标题筛出「机器切出来的」章节）。
AUTO_CHAPTER_TITLE = "第 {n} 章（自动分段）"

#: 原文里的章号：行首的「第 NN 章 / 第 NN 回」（NN 可以是汉字数字或阿拉伯数字）。
#: 只认**行首**：正文里顺口提到「第三章」不能当分章依据（实测 1029/1030/1031 就是文中提及）。
CHAPTER_HEAD_RE = re.compile(r"^\s*第[一二三四五六七八九十百零〇0-9]{1,6}[章回]")

#: 分章至少要看到这么多条行首章号才按章号切：只看到 1 条时无法确定下一章的边界，
#: 那种情况退回「按空行段落累加」的自动分段。
NUMBERED_MIN_HEADINGS = 2

#: 标题线索 1：整行就是一个《书名》。
BOOK_TITLE_RE = re.compile(r"^\s*《([^》\n]{1,40})》\s*$")

#: 标题线索 2：行首的「标题：X」「标题叫X」「标题为X」（允许外面裹一层 markdown 的 **）。
#: 必须抓到**行尾**再判长度：用 {2,30} 直接截断等于把长标题砍一半，那是编造，不是清洗。
TITLE_LABEL_RE = re.compile(r"^\**\s*标题\s*[:：叫为是]?\s*(.+?)\s*\**\s*$")

#: 「像标题」的首行：不超过这个字数、不以对白引号开头、不以句末标点结尾、不像群内呼叫/标注行。
TITLE_MAX_LEN = 20

#: 判定过程中最多保留多少条明细进报告（够定位问题，又不把报告撑爆）。
MAX_DETAILS = 40

#: 工具退出码（与 tools/check_*.py 对齐）。
EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_UNAVAILABLE = 2

#: world.db 里待处理作品的查询（范围靠 migration_map 的 note 认定，不靠标题或 id）。
#: 候选从 migration_map.target_id 进来：w9_rescope 搬家后 target_id 指向 scope 2 里的新对象，
#: 旧对象被归档，本查询因此自动跟到「活着的那一个」。
#: **刻意不加 objects.scope_id = 1 之类的过滤**：搬家前后都能跑，作用域不是本工具的判据
#: （章节与作品同 scope，脚本只读作品当前 scope 再用它建章节）。
WORK_SELECT = (
    "SELECT o.id AS object_id, o.scope_id AS scope_id, o.status AS status,"
    " o.version AS version, k.title AS title, k.work_type AS work_type,"
    " m.source_pk AS source_pk"
    " FROM objects o"
    " JOIN works k ON k.object_id = o.id"
    " JOIN migration_map m ON m.target_type = 'work' AND m.target_id = CAST(o.id AS TEXT)"
    " WHERE o.object_type = 'work' AND m.note LIKE ?"
    " ORDER BY CAST(m.source_pk AS INTEGER)"
)


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class TextFeatures:
    """一部作品原文的形态特征（纯数据，全部可复算）。

    visible_chars   非空白字符数（「字数」按汉字个数算，不把缩进与换行算进去）
    line_count      非空行数（换行密度）
    avg_line        非空行平均字数（诗行 vs 段落排版的直接度量）
    dialogue_marks  对白标记数：全角双引号 “ 与直角引号 「 的个数之和
    poem_marked     v3 当初是否标过「诗词」（正文头部【类型】诗词 或 标题带「（诗词）」）
    novel_marked    v3 当初是否标过「小说」（正文头部【类型】小说）；只用于报告对照，不参与判定
    """

    visible_chars: int
    line_count: int
    avg_line: float
    dialogue_marks: int
    poem_marked: bool
    novel_marked: bool


@dataclass(frozen=True)
class Decision:
    """一次分类判定的结果：类型 + 命中的规则号 + 给人看的依据。

    rule 是稳定字符串（R_*），写进 audit_logs.after_json，将来可以按规则号统计复盘。
    """

    work_type: str
    rule: str
    reason: str


@dataclass(frozen=True)
class ChapterPlan:
    """一章的计划：order_no（从 1 起）+ 标题 + 正文（原文逐字，不删不改）。"""

    order_no: int
    title: str
    content: str


@dataclass(frozen=True)
class WorkRow:
    """world.db 里待处理的一部作品（objects + works 的最小投影）。"""

    object_id: int
    scope_id: int
    status: str
    version: int
    title: str
    work_type: str
    source_pk: str


@dataclass
class WorkPlan:
    """一部作品「该改成什么」的完整计划（判定 + 标题 + 切章），不含任何数据库句柄。"""

    row: WorkRow
    features: TextFeatures | None
    decision: Decision | None
    new_title: str
    title_rule: str
    body: str = ""
    chapters: list = field(default_factory=list)
    problem: str = ""


@dataclass
class RunResult:
    """一次运行的计数器（最后被组装成报告）。"""

    total_changes: int = 0
    work_type_changes: int = 0
    title_changes: int = 0
    chapters_created: int = 0
    would_work_type: int = 0
    would_title: int = 0
    would_chapters: int = 0
    failed: int = 0


# ---------------------------------------------------------------- 纯函数：取正文与特征


def split_header_body(content):
    """把 v3 正文切成 (头部, 正文)。没有分隔符时头部为空、整段都是正文。

    为什么要分开：头部是 v3 生成的元信息（作者/日期/关键词/【类型】标记），判定与切章只该看正文；
    但正文一个字都不删——报告里「章节正文 = 原文逐字」这句话必须成立。
    """
    text = str(content or "")
    if CONTENT_MARKER in text:
        header, body = text.split(CONTENT_MARKER, 1)
        return header, body
    return "", text


def visible_chars(text):
    """非空白字符数：本工具里「字数」的唯一口径（缩进与换行不算字）。"""
    return len("".join(str(text or "").split()))


def non_empty_lines(text):
    """正文的非空行（已 strip），保留原顺序。"""
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def text_features(header, body, title):
    """算一部作品的形态特征。纯函数：同样的输入永远给同样的特征。"""
    lines = non_empty_lines(body)
    lengths = [len(line) for line in lines]
    head = str(header or "")
    name = str(title or "")
    body_text = str(body or "")
    return TextFeatures(
        visible_chars=visible_chars(body_text),
        line_count=len(lines),
        avg_line=(sum(lengths) / len(lengths)) if lengths else 0.0,
        dialogue_marks=body_text.count("“") + body_text.count("「"),
        poem_marked=("【类型】诗词" in head) or ("（诗词）" in name),
        novel_marked=("【类型】小说" in head),
    )


# ---------------------------------------------------------------- 纯函数：判定


def classify(features):
    """按**固定顺序**的判定表给出 work_type；命中即止，返回 Decision。

    顺序本身就是规则（改顺序等于改语义），所以整张表写进 docstring，代码只做一次线性命中：

    | # | 规则号              | 条件                                                        | 结论  |
    |---|---------------------|-------------------------------------------------------------|-------|
    | 1 | R_NOVEL_DIALOGUE    | 对白 >= 3 处 且 正文 >= 400 字                              | novel |
    | 2 | R_POEM_VERSE        | 无对白 且 行数 >= 3 且 平均行长 <= 22 且 正文 < 2000 字     | poem  |
    | 3 | R_POEM_MARKED_VERSE | 带诗词标记 且 无对白 且 行数 >= 6 且 平均行长 <= 30 且 < 2000 | poem  |
    | 4 | R_OTHER_SHORT       | 正文 < 400 字（设定/档案/单段摘录）                         | other |
    | 5 | R_OTHER_UNDECIDED   | 其余（既非诗行也非对话叙事）                                | other |

    为什么规则 1 在最前面：**对白是「叙事」最硬的证据**。本批 v3 当初标了「诗词」的 40 条里有
    15 条其实是带对白的小说片段（如《众人一心之下，北麓镇的救援》《V4》），标记与结构冲突时按结构判。

    「other」不是「判不出来就丢掉」，而是「证据不够、不许硬分」的诚实结论
    （任务书原文：「保留 other，别硬分」）；本批对象现在全是 other，因此 other 等于不改。
    """
    f = features
    if f.dialogue_marks >= NOVEL_MIN_DIALOGUE_MARKS and f.visible_chars >= NOVEL_MIN_VISIBLE_CHARS:
        return Decision(
            "novel",
            "R_NOVEL_DIALOGUE",
            "对白 %d 处 >= %d 且正文 %d 字 >= %d → 有对话的叙事"
            % (f.dialogue_marks, NOVEL_MIN_DIALOGUE_MARKS, f.visible_chars, NOVEL_MIN_VISIBLE_CHARS),
        )
    if (
        f.dialogue_marks == 0
        and f.line_count >= POEM_MIN_LINES
        and f.avg_line <= POEM_MAX_AVG_LINE
        and f.visible_chars < POEM_MAX_VISIBLE_CHARS
    ):
        return Decision(
            "poem",
            "R_POEM_VERSE",
            "无对白 + %d 行 >= %d + 平均行长 %.1f <= %.1f（诗行形态）+ 正文 %d 字 < %d → 诗词/辞赋/歌词"
            % (f.line_count, POEM_MIN_LINES, f.avg_line, POEM_MAX_AVG_LINE,
               f.visible_chars, POEM_MAX_VISIBLE_CHARS),
        )
    if (
        f.poem_marked
        and f.dialogue_marks == 0
        and f.line_count >= POEM_MARKED_MIN_LINES
        and f.avg_line <= POEM_MARKED_MAX_AVG_LINE
        and f.visible_chars < POEM_MAX_VISIBLE_CHARS
    ):
        return Decision(
            "poem",
            "R_POEM_MARKED_VERSE",
            "带诗词标记 + 无对白 + %d 行 >= %d + 平均行长 %.1f <= %.1f → 诗词/辞赋"
            % (f.line_count, POEM_MARKED_MIN_LINES, f.avg_line, POEM_MARKED_MAX_AVG_LINE),
        )
    if f.visible_chars < NOVEL_MIN_VISIBLE_CHARS:
        return Decision(
            "other",
            "R_OTHER_SHORT",
            "正文 %d 字 < %d，且不成诗行（对白 %d / 平均行长 %.1f）→ 设定/档案/摘录，保留 other"
            % (f.visible_chars, NOVEL_MIN_VISIBLE_CHARS, f.dialogue_marks, f.avg_line),
        )
    return Decision(
        "other",
        "R_OTHER_UNDECIDED",
        "既非对话叙事（对白 %d < %d）也非诗行（平均行长 %.1f > %.1f）→ 体裁不明，保留 other"
        % (f.dialogue_marks, NOVEL_MIN_DIALOGUE_MARKS, f.avg_line, POEM_MAX_AVG_LINE),
    )


# ---------------------------------------------------------------- 纯函数：标题清洗


def _looks_like_title(line):
    """这一行像不像一个标题（只用可复算的形态判据，不含语义判断）。

    判据（全部命中才算）：
      1. strip 后长度在 2..TITLE_MAX_LEN 之间；
      2. 不是群内呼叫/标注行（不以 @ 或 [ 或 【 开头）；
      3. 不以对白引号开头（「“」/「」）——那说明它是正文第一句；
      4. 不以句末标点结尾（。！？…）——标题不收句号；
      5. 不以「的」「了」「是」结尾（「走吧。」这类正文首句的典型收尾）。
    """
    text = str(line or "").strip()
    if not (2 <= len(text) <= TITLE_MAX_LEN):
        return False
    if text[0] in "@[【":
        return False
    if text[0] in "“‘「『\"":
        return False
    if text[-1] in "。！？…!?":
        return False
    if text[-1] in "的了是":
        return False
    return True


def clean_title(current, header, body):
    """给一部作品找「原文里现成的标题线索」，返回 (标题, 用了哪条规则)。

    只做三件事，找不到就原样返回（**绝不编标题**）：
      keep:already_bracketed  现标题已经是《X》形态 → 不动（116 部里绝大多数是这样）
      clue:book_mark          正文前 5 行里有一整行是《X》          → 用它
      clue:title_label        正文前 5 行里有「标题：X」/「标题叫X」 → 用它
      clue:first_line         正文首个非空行「像标题」且与现标题不同 → 用它
      keep:no_clue            以上都没有                          → 保留原样

    为什么只看前 5 行：标题线索是「写在开头」的元信息；正文深处出现的《X》是引用了别的作品
    （例如《示例作品05》出现在某条正文中），拿它当标题就是错的。
    """
    title = str(current or "").strip()
    if "《" in title and "》" in title:
        return title, "keep:already_bracketed"

    head_lines = non_empty_lines(body)[:5]
    for line in head_lines:
        match = BOOK_TITLE_RE.match(line)
        if match:
            candidate = "《" + match.group(1).strip() + "》"
            if candidate != title:
                return candidate, "clue:book_mark"

    for line in head_lines:
        match = TITLE_LABEL_RE.match(line)
        if match:
            candidate = match.group(1).strip(" 　:：,，。;；!?！？“”\"'*")
            # 只接受「长度像标题」的线索：太长的（如知乎体长标题整句）宁可不动，
            # 因为书架页要的是一行书名，不是把标语原样搬上来。
            if 2 <= len(candidate) <= 30 and candidate != title:
                return candidate, "clue:title_label"

    # 只看**第一个**非空行：往后几行已经是正文了，从正文里捞一句当标题就是编造。
    first = head_lines[0] if head_lines else ""
    if _looks_like_title(first) and first != title:
        return first, "clue:first_line"

    return title, "keep:no_clue"


# ---------------------------------------------------------------- 纯函数：切章


def text_units(body):
    """把正文切成「切章候选单元」，返回 [(start, end, 文本, blank_after), ...]。

    每个非空行是一个单元，start/end 是它在**原文里的字符区间**：
      - 切章时直接按区间切片，章节正文因此是「原文切片」，而不是把段落重新拼一遍
        （重新拼接会吃掉/改写缩进与空行，正文就不逐字了）；
      - blank_after 表示这一行与下一行之间隔着空行（= 作者自己的段落边界，
        自动分段优先在段落边界上切，其次才在句子中间切）。
    """
    text = str(body or "")
    units = []
    offset = 0
    blank_pending = False
    for raw in text.splitlines(keepends=True):
        content = raw.rstrip("\r\n")
        start = offset
        end = start + len(content)
        offset += len(raw)
        if not content.strip():
            blank_pending = True
            continue
        if units:
            last = units[-1]
            units[-1] = (last[0], last[1], last[2], blank_pending)
        units.append((start, end, content, False))
        blank_pending = False
    return units


def _chapter_heading_spans(body):
    """找出所有**行首章号**在正文里的字符偏移，返回 [(offset, heading_line), ...]。"""
    spans = []
    offset = 0
    text = str(body or "")
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.strip()
        if line and CHAPTER_HEAD_RE.match(line):
            spans.append((offset, line))
        offset += len(raw_line)
    return spans


def split_by_numbered_chapters(body):
    """按原文里已有的章号切章；章号不足 NUMBERED_MIN_HEADINGS 条时返回 None（表示切不了）。

    第一条章号之前的文字（群内说明、标题行等）并入第一章，**不丢任何一个字**。
    章标题就用原文那行章号（不额外加括号，因为它本来就是作者写的标题）。
    """
    text = str(body or "")
    spans = _chapter_heading_spans(text)
    if len(spans) < NUMBERED_MIN_HEADINGS:
        return None
    chapters = []
    preamble = text[: spans[0][0]]
    for index, (offset, heading) in enumerate(spans):
        end = spans[index + 1][0] if index + 1 < len(spans) else len(text)
        content = text[offset:end]
        if index == 0 and preamble.strip():
            content = preamble + content
        chapters.append(ChapterPlan(order_no=index + 1, title=heading, content=content.strip("\n")))
    return chapters


def split_auto(body):
    """按空行段落累加到约 CHAPTER_TARGET_CHARS 字一章，章标题用「第 K 章（自动分段）」。

    算法（写死在这里，可复算）：
      1. 逐行累加非空白字数，累计到 >= CHAPTER_TARGET_CHARS 就该切；
      2. 切点优先落在本组内**最近一个空行边界**上（作者的段落边界），
         一整段都没有空行时才退而落在当前行末（实测 9 部作品通篇没有空行，
         只按空行切会得到 1 个 5,000 字的巨章，等于没切）；
      3. 末尾残余段小于 CHAPTER_TAIL_MERGE_CHARS 字时并进上一章，
         否则会出现「第 4 章只有 30 字」这种在书架上很碍眼的碎片。
    正文用原文切片（见 text_units），不重新拼接，所以正文逐字不变。
    """
    text = str(body or "")
    units = text_units(text)
    if not units:
        return []
    spans = []
    start_index = 0
    accumulated = 0
    last_blank = -1
    for index, (_, end, content, blank_after) in enumerate(units):
        accumulated += visible_chars(content)
        if blank_after:
            last_blank = index
        if accumulated >= CHAPTER_TARGET_CHARS:
            cut = last_blank if last_blank > start_index else index
            spans.append((units[start_index][0], units[cut][1]))
            start_index = cut + 1
            accumulated = 0
            last_blank = -1
    if start_index < len(units):
        tail_start = units[start_index][0]
        tail_chars = visible_chars(text[tail_start:])
        if spans and tail_chars < CHAPTER_TAIL_MERGE_CHARS:
            spans[-1] = (spans[-1][0], units[-1][1])
        else:
            spans.append((tail_start, units[-1][1]))
    chapters = []
    for index, (start, end) in enumerate(spans):
        chapters.append(
            ChapterPlan(
                order_no=index + 1,
                title=AUTO_CHAPTER_TITLE.format(n=index + 1),
                content=text[start:end].rstrip("\r\n"),
            )
        )
    return chapters


def plan_chapters(decision, body, *, skip=False):
    """一部作品的切章计划。

    只有「判成 novel」且「原文 >= CHAPTER_SPLIT_MIN_CHARS」才切；其余一律不切（报告里要计数）。
    返回 (章列表, 切章方式)。切章方式 ∈ {"numbered", "auto", "none"}。
    """
    if skip:
        return [], "none:skipped"
    if decision is None or decision.work_type != "novel":
        return [], "none:not_novel"
    if visible_chars(body) < CHAPTER_SPLIT_MIN_CHARS:
        return [], "none:short"
    numbered = split_by_numbered_chapters(body)
    if numbered:
        return numbered, "numbered"
    return split_auto(body), "auto"


# ---------------------------------------------------------------- 读库


def open_world(path):
    """打开 world.db（读写）。连不上直接抛，由 main 翻译成退出码 2。"""
    return db.connect(path)


def open_v3(path):
    """打开 v3 库：URI mode=ro + PRAGMA query_only=1 双保险（AGENTS 铁律 1：v3 只读）。"""
    target = Path(path).resolve()
    conn = sqlite3.connect("file:" + target.as_posix() + "?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


def has_table(conn, name):
    """库里是否存在某张表（老版本 v3 可能没有 knowledge）。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (str(name),)
    ).fetchone()
    return row is not None


def select_works(conn, *, limit=None):
    """读出本任务负责的作品（works + migration_map 的最小投影，按期号排序）。"""
    pattern = "category:" + SOURCE_CATEGORY + "%"
    rows = conn.execute(WORK_SELECT, (pattern,)).fetchall()
    works = [
        WorkRow(
            object_id=int(row["object_id"]),
            scope_id=int(row["scope_id"]),
            status=str(row["status"]),
            version=int(row["version"]),
            title=str(row["title"]),
            work_type=str(row["work_type"]),
            source_pk=str(row["source_pk"]),
        )
        for row in rows
    ]
    if limit is not None:
        works = works[: int(limit)]
    return works


def load_v3_contents(v3, source_pks, *, chunk=200):
    """按 source_pk 批量取 v3 knowledge 的 (title, content)。

    返回 {source_pk: {"title":..., "content":...}}；取不到的 pk 不在返回值里（调用方按「原文缺失」记）。
    分批 IN 查询：116 条太多会超过 SQLite 的变量上限（老版本历史上是 999）。
    """
    wanted = [str(pk) for pk in source_pks]
    found = {}
    for start in range(0, len(wanted), chunk):
        piece = wanted[start : start + chunk]
        placeholders = ", ".join(["?"] * len(piece))
        sql = "SELECT id, title, content FROM knowledge WHERE id IN (" + placeholders + ")"
        # 按下标取列（不用 row["id"]）：v3 连接可能是别人给的、未必设了 Row 工厂，
        # 而本工具对 v3 只读，不应该为了取数方便去改对方的连接状态。
        for row in v3.execute(sql, tuple(piece)).fetchall():
            found[str(row[0])] = {"title": str(row[1] or ""), "content": str(row[2] or "")}
    return found


# ---------------------------------------------------------------- 计划


def build_plan(row, v3_row):
    """把一条作品行 + 它的 v3 原文，算成一份写库前的完整计划（纯函数，不碰数据库写）。"""
    if v3_row is None:
        return WorkPlan(
            row=row,
            features=None,
            decision=None,
            new_title=row.title,
            title_rule="keep:no_clue",
            problem="missing_v3_row",
        )
    header, body = split_header_body(v3_row["content"])
    if not body.strip():
        return WorkPlan(
            row=row,
            features=None,
            decision=None,
            new_title=row.title,
            title_rule="keep:no_clue",
            problem="empty_body",
        )
    features = text_features(header, body, row.title)
    decision = classify(features)
    new_title, title_rule = clean_title(row.title, header, body)
    return WorkPlan(
        row=row,
        features=features,
        decision=decision,
        new_title=new_title,
        title_rule=title_rule,
        body=body,
    )


# ---------------------------------------------------------------- 写库


def _prepare_chapter_insertions(conn, plan):
    """核对每一章，返回冲突序号。无冲突时原地去掉已存在的章节。"""
    wanted = {chapter.order_no: chapter for chapter in plan.chapters}
    if len(wanted) != len(plan.chapters):
        raise ValueError("切章计划中有重复序号")
    seen = set()
    conflicts = []
    for row in conn.execute(
        "SELECT order_no, title, char_count, content FROM chapters WHERE work_object_id = ?"
        " ORDER BY order_no", (plan.row.object_id,),
    ):
        order = row["order_no"]
        chapter = wanted.get(order)
        if (order in seen or chapter is None or row["title"] != chapter.title
                or row["content"] != chapter.content or row["char_count"] != len(chapter.content)):
            conflicts.append(order)
        seen.add(order)
    if not conflicts:
        plan.chapters = [c for c in plan.chapters if c.order_no not in seen]
    return conflicts


def apply_work_type(conn, plan, *, dry_run, result):
    """改 work_type（幂等）+ 在同事务里写一条审计；返回是否改动。"""
    row = plan.row
    target = plan.decision.work_type
    if row.work_type == target:
        return False
    if dry_run:
        result.would_work_type += 1
        return True
    with repo.transaction(conn):
        before = {"work_type": row.work_type, "title": row.title, "source_pk": row.source_pk}
        new_version = repo.update_object(conn, row.object_id, row.version, {"work_type": target})
        audit.append(
            conn,
            target_object_id=row.object_id,
            action=AUDIT_ACTION_WORK_TYPE,
            actor_type=AUDIT_ACTOR_TYPE,
            actor_id="tools/w9_works.py",
            from_version=row.version,
            to_version=new_version,
            before=before,
            after={
                "work_type": target,
                "rule": plan.decision.rule,
                "reason": plan.decision.reason,
                "features": {
                    "visible_chars": plan.features.visible_chars,
                    "line_count": plan.features.line_count,
                    "avg_line": round(plan.features.avg_line, 2),
                    "dialogue_marks": plan.features.dialogue_marks,
                    "poem_marked": plan.features.poem_marked,
                    "novel_marked": plan.features.novel_marked,
                },
            },
        )
    result.total_changes += 1
    result.work_type_changes += 1
    return True


def apply_title(conn, plan, *, dry_run, result):
    """改标题（幂等）+ 审计；返回是否改动。

    版本号接着上一次写入算：work_type 刚改过的话，对象版本已经是 row.version + 1，
    所以这里**回读当前版本**再更新，避免在同一个事务里撞乐观锁。
    """
    row = plan.row
    if plan.new_title == row.title:
        return False
    if dry_run:
        result.would_title += 1
        return True
    current = conn.execute("SELECT version FROM objects WHERE id = ?", (row.object_id,)).fetchone()
    version = int(current["version"])
    with repo.transaction(conn):
        new_version = repo.update_object(conn, row.object_id, version, {"title": plan.new_title})
        audit.append(
            conn,
            target_object_id=row.object_id,
            action=AUDIT_ACTION_WORK_TITLE,
            actor_type=AUDIT_ACTOR_TYPE,
            actor_id="tools/w9_works.py",
            from_version=version,
            to_version=new_version,
            before={"title": row.title, "source_pk": row.source_pk},
            after={"title": plan.new_title, "rule": plan.title_rule},
        )
    result.total_changes += 1
    result.title_changes += 1
    return True


def _create_missing_chapters(conn, plan, *, dry_run, result):
    """只创建整部核对后剩下的章节。调用者持有同一作品的事务。"""
    created = 0
    for chapter in plan.chapters:
        char_count = len(chapter.content)
        if dry_run:
            result.would_chapters += 1
            created += 1
            continue
        with repo.transaction(conn):
            object_id = repo.create_object(
                conn,
                "chapter",
                int(plan.row.scope_id),
                {
                    "work_object_id": plan.row.object_id,
                    "order_no": chapter.order_no,
                    "title": chapter.title,
                    "content": chapter.content,
                    "char_count": char_count,
                },
            )
            audit.append(
                conn,
                target_object_id=object_id,
                action=AUDIT_ACTION_CHAPTER,
                actor_type=AUDIT_ACTOR_TYPE,
                actor_id="tools/w9_works.py",
                from_version=None,
                to_version=1,
                before=None,
                after={
                    "work_object_id": plan.row.object_id,
                    "order_no": chapter.order_no,
                    "title": chapter.title,
                    "char_count": char_count,
                    "split_rule": plan.decision.rule,
                },
            )
        result.total_changes += 1
        result.chapters_created += 1
        created += 1
    return created


# ---------------------------------------------------------------- 护栏快照


def guards_snapshot(conn):
    """跑前 / 跑后各拍一次「不该动的东西」的快照，用来自证没越界。

    覆盖：entity / meme / member 的行数，以及「示例作品05」那批（w9-b 的范围）的版本指纹。
    """
    snapshot = {}
    for object_type in ("entity", "meme", "member"):
        total = conn.execute(
            "SELECT COUNT(*) FROM objects WHERE object_type = ?", (object_type,)
        ).fetchone()[0]
        snapshot[object_type] = int(total)
    rows = conn.execute(
        "SELECT o.id, o.version, o.status FROM objects o"
        " JOIN migration_map m ON m.target_id = CAST(o.id AS TEXT)"
        " WHERE m.note LIKE 'category:示例作品05%' ORDER BY o.id"
    ).fetchall()
    snapshot["samplebook"] = [[int(row["id"]), int(row["version"]), str(row["status"])] for row in rows]
    return snapshot


# ---------------------------------------------------------------- 主流程


def _detail(bucket, item, limit=MAX_DETAILS):
    """明细最多留 MAX_DETAILS 条，超出只计数。"""
    if len(bucket) < limit:
        bucket.append(item)


def run(world, v3, *, dry_run=False, skip_chapters=False, limit=None, progress=None):
    """跑一遍分流 + 切章，返回可 json.dumps 的报告。

    顺序：取范围 → 读原文 → 逐部算计划 → 写 work_type → 改标题 → 切章。
    每一部的「类型 + 标题 + 章节」都在各自的短事务里落地，单部失败只回滚该部并计入 failed，
    不中断整批（116 部里有 1 部脏数据不该让其余 115 部停摆）。
    """
    guards_before = guards_snapshot(world)
    works = select_works(world, limit=limit)
    contents = load_v3_contents(v3, [row.source_pk for row in works]) if works else {}

    report = {
        "dry_run": bool(dry_run),
        "world": None,
        "v3": None,
        "works": {
            "selected": len(works),
            "active": sum(1 for row in works if row.status == "active"),
            "archived": sum(1 for row in works if row.status != "active"),
            "by_type": {"novel": 0, "poem": 0, "other": 0},
            "by_rule": {},
            "changed": 0,
            "unchanged": 0,
            "would_change": 0,
            "archived_skipped": [],
        },
        "missing_source": {"count": 0, "items": []},
        "titles": {
            "changed": 0,
            "kept": 0,
            "would_change": 0,
            "by_rule": {},
            "details": [],
            # 保留原样、但标题仍是「正文首句」形态的（没有书名号且超过 20 字）：
            # 这些是 owner 说的「书架页看起来像乱码」的那批，原文里确实没有更好的线索，只能如实留着。
            "kept_sentence_like": 0,
            "keep_sentence_like_items": [],
        },
        "chapters": {
            "works_split": 0,
            "works_conflicted": 0,
            "works_not_split": 0,
            "by_mode": {"numbered": 0, "auto": 0, "none:not_novel": 0, "none:short": 0,
                        "none:skipped": 0, "none:archived": 0},
            "created": 0,
            "would_create": 0,
            "not_split_novel": [],
            "by_novel_size": {"lt_1000": 0, "1000_1999": 0, "2000_2999": 0},
        },
        "unresolved": {"count": 0, "items": []},
        "guards": {},
        "total_changes": 0,
        "failed": [],
        "notes": [
            "范围认定：migration_map.note LIKE 'category:群友作品%'（116 部），不按标题或 id 猜",
            "other = 保留现状（本批对象原本全是 other），不是「判不出来就丢掉」",
            "by_type 只统计读到原文的：读不到的记在 missing_source，"
            "因此 novel+poem+other = selected - missing_source.count",
            "章节正文 = 原文逐字，未删任何行（含首行的 @示例助手 之类群内说明行）",
            "char_count = len(content)，即实际存进去的正文长度（含换行）",
            "作用域不动：章节与作品同 scope（当前均为 Global），Global→主群由 w9_rescope.py 统一搬",
        ],
    }
    result = RunResult()

    for index, row in enumerate(works):
        plan = build_plan(row, contents.get(row.source_pk))
        if plan.problem:
            report["missing_source"]["count"] += 1
            _detail(
                report["missing_source"]["items"],
                {"object_id": row.object_id, "source_pk": row.source_pk,
                 "title": row.title, "reason": plan.problem},
            )
            _detail(
                report["unresolved"]["items"],
                {"object_id": row.object_id, "source_pk": row.source_pk, "title": row.title,
                 "reason": plan.problem, "todo": "原文取不到/为空，既不能分流也不能切章"},
            )
            report["unresolved"]["count"] += 1
            continue

        decision = plan.decision
        report["works"]["by_type"][decision.work_type] = (
            report["works"]["by_type"].get(decision.work_type, 0) + 1
        )
        report["works"]["by_rule"][decision.rule] = report["works"]["by_rule"].get(decision.rule, 0) + 1

        if row.status != "active":
            # 归档对象不能走 repo.update_object（scope_policy 会以 object_archived 拒绝），
            # 这里如实记下来：不硬写、也不悄悄改状态（改状态是 w9-b / owner 的事）。
            report["chapters"]["by_mode"]["none:archived"] = (
                report["chapters"]["by_mode"].get("none:archived", 0) + 1
            )
            report["works"]["archived_skipped"].append(
                {"object_id": row.object_id, "title": row.title,
                 "decision": decision.work_type, "rule": decision.rule,
                 "new_title": plan.new_title,
                 "reason": "对象已归档，repo.update_object 会拒绝（object_archived）"}
            )
            continue

        chapters, mode = plan_chapters(decision, plan.body, skip=skip_chapters)
        plan.chapters = chapters
        report["chapters"]["by_mode"][mode] = report["chapters"]["by_mode"].get(mode, 0) + 1
        if chapters:
            report["chapters"]["works_split"] += 1
        elif decision.work_type == "novel":
            report["chapters"]["works_not_split"] += 1
            size = plan.features.visible_chars
            key = "lt_1000" if size < 1000 else ("1000_1999" if size < 2000 else "2000_2999")
            report["chapters"]["by_novel_size"][key] += 1
            _detail(
                report["chapters"]["not_split_novel"],
                {"object_id": row.object_id, "title": row.title, "visible_chars": size,
                 "reason": ("跳过（--skip-chapters）" if skip_chapters
                            else "原文 %d 字 < %d，未达切章阈值" % (size, CHAPTER_SPLIT_MIN_CHARS))},
            )

        try:
            # 校验和同一部作品的全部写入应共用一个事务。预览不申请写锁。
            batch = RunResult()
            with (nullcontext() if dry_run else repo.transaction(world)):
                conflicts = [] if skip_chapters else _prepare_chapter_insertions(world, plan)
                if conflicts:
                    report["chapters"]["works_conflicted"] += 1
                    report["unresolved"]["count"] += 1
                    _detail(report["unresolved"]["items"], {
                        "object_id": row.object_id, "source_pk": row.source_pk, "title": row.title,
                        "reason": "chapter_conflict", "orders": conflicts,
                        "todo": "本次整部未写入。请核对原文版本、作者章序及自动切分位置。",
                    })
                    continue
                changed = apply_work_type(world, plan, dry_run=dry_run, result=batch)
                apply_title(world, plan, dry_run=dry_run, result=batch)
                _create_missing_chapters(world, plan, dry_run=dry_run, result=batch)
            for key, count in vars(batch).items():
                setattr(result, key, getattr(result, key) + count)
            if changed:
                report["works"]["changed" if not dry_run else "would_change"] += 1
            if not changed and plan.new_title == row.title and not plan.chapters:
                report["works"]["unchanged"] += 1
        except Exception as exc:  # 单部失败隔离
            result.failed += 1
            detail = type(exc).__name__ + ": " + str(exc)
            _detail(report["failed"], {"object_id": row.object_id, "title": row.title, "detail": detail})
            _detail(
                report["unresolved"]["items"],
                {"object_id": row.object_id, "source_pk": row.source_pk, "title": row.title,
                 "reason": "write_failed:" + detail, "todo": "人工核查后重跑本工具（幂等）"},
            )
            report["unresolved"]["count"] += 1
            continue

        if plan.new_title != row.title:
            report["titles"]["changed" if not dry_run else "would_change"] += 1
            report["titles"]["by_rule"][plan.title_rule] = report["titles"]["by_rule"].get(plan.title_rule, 0) + 1
            _detail(
                report["titles"]["details"],
                {"object_id": row.object_id, "before": row.title, "after": plan.new_title,
                 "rule": plan.title_rule},
            )
        else:
            report["titles"]["kept"] += 1
            if "《" not in row.title and len(row.title) > TITLE_MAX_LEN:
                report["titles"]["kept_sentence_like"] += 1
                _detail(
                    report["titles"]["keep_sentence_like_items"],
                    {"object_id": row.object_id, "title": row.title},
                )

        if progress is not None and (index + 1) % 20 == 0:
            progress("[w9_works] %d/%d 部已处理" % (index + 1, len(works)))

    report["chapters"]["created"] = result.chapters_created
    report["chapters"]["would_create"] = result.would_chapters
    report["total_changes"] = result.total_changes
    if dry_run and report["total_changes"] != 0:  # 自检：dry-run 不许写
        raise RuntimeError("dry-run 发生了写入：total_changes=" + str(report["total_changes"]))
    guards_after = guards_snapshot(world)
    report["guards"] = {
        "entity_before": guards_before["entity"],
        "entity_after": guards_after["entity"],
        "meme_before": guards_before["meme"],
        "meme_after": guards_after["meme"],
        "member_before": guards_before["member"],
        "member_after": guards_after["member"],
        "samplebook_untouched": guards_before["samplebook"] == guards_after["samplebook"],
        "ok": (
            guards_before["entity"] == guards_after["entity"]
            and guards_before["meme"] == guards_after["meme"]
            and guards_before["member"] == guards_after["member"]
            and guards_before["samplebook"] == guards_after["samplebook"]
        ),
    }
    return report


def summary_lines(report):
    """把报告压成人看的几行（stdout 用中文，报告 JSON 走 --json）。"""
    works = report["works"]
    chapters = report["chapters"]
    titles = report["titles"]
    by_type = works["by_type"]
    total = works["selected"]
    classified = total - report["missing_source"]["count"]
    lines = [
        "范围：%d 部群友作品（active %d / archived %d）"
        % (total, works["active"], works["archived"]),
        "分流：novel %d / poem %d / other %d（和 = %d = 选中 %d - 原文缺失 %d）"
        % (by_type.get("novel", 0), by_type.get("poem", 0), by_type.get("other", 0),
           classified, total, report["missing_source"]["count"]),
        "  规则命中：" + ("、".join("%s=%d" % (k, v) for k, v in sorted(works["by_rule"].items())) or "（无）"),
        "%s：%d 部 / 保留 %d 部（其中「仍像正文首句」= %d 部，原文无更好线索，按规矩不编）"
        % ("将改标题" if report["dry_run"] else "标题已改",
           titles["would_change"] if report["dry_run"] else titles["changed"],
           titles["kept"], titles["kept_sentence_like"]),
        "%s：有章节 %d 部 / 未切 %d 部；%s %d 章（分章方式：numbered %d / auto %d）"
        % ("切章计划" if report["dry_run"] else "切章结果",
           chapters["works_split"], chapters["works_not_split"],
           "将新建" if report["dry_run"] else "新建",
           chapters["would_create"] if report["dry_run"] else chapters["created"],
           chapters["by_mode"].get("numbered", 0), chapters["by_mode"].get("auto", 0)),
        "原文缺失（取不到 v3 行 / 正文为空）：%d 部" % report["missing_source"]["count"],
        "章节冲突，整部保留待核：%d 部" % chapters["works_conflicted"],
        "未解决：%d 条" % report["unresolved"]["count"],
        "total_changes = %d（dry-run 必须为 0）" % report["total_changes"],
        "护栏：entity/meme/member/示例作品05 未变 = %s" % ("是" if report["guards"].get("ok") else "否"),
    ]
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="W9-c：群友作品分流 + 标题清洗 + 长篇切章")
    parser.add_argument("--world", default=str(ROOT / "data" / "world.db"), help="world.db 路径")
    parser.add_argument("--v3", default=str(ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"),
                        help="v3 只读库路径（knowledge 表）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将改什么，不写库")
    parser.add_argument("--json", action="store_true", help="输出机器可读的完整报告 JSON")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 部（排查用）")
    parser.add_argument("--skip-chapters", action="store_true", help="只分流与改标题，不切章")
    parser.add_argument("--quiet", action="store_true", help="不打印进度到 stderr")
    args = parser.parse_args(argv)

    world_path = Path(args.world)
    v3_path = Path(args.v3)
    if not world_path.exists():
        print("world.db 不存在：" + str(world_path), file=sys.stderr)
        return EXIT_UNAVAILABLE
    if not v3_path.exists():
        print("v3 库不存在：" + str(v3_path), file=sys.stderr)
        return EXIT_UNAVAILABLE

    try:
        world = open_world(world_path)
        v3 = open_v3(v3_path)
    except sqlite3.Error as exc:
        print("打开数据库失败：" + str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE

    try:
        if not has_table(v3, "knowledge"):
            print("v3 库里没有 knowledge 表，无法取原文", file=sys.stderr)
            return EXIT_UNAVAILABLE
        if not has_table(world, "migration_map"):
            print("world.db 里没有 migration_map 表（库未初始化？）", file=sys.stderr)
            return EXIT_UNAVAILABLE
        report = run(
            world,
            v3,
            dry_run=bool(args.dry_run),
            skip_chapters=bool(args.skip_chapters),
            limit=args.limit,
            progress=None if args.quiet else (lambda message: print(message, file=sys.stderr)),
        )
    finally:
        world.close()
        v3.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for line in summary_lines(report):
            print(line)
        if report["failed"]:
            print("失败明细：")
            for item in report["failed"]:
                print("  - object_id=%s %s" % (item["object_id"], item["detail"]))
        if report["works"]["archived_skipped"]:
            print("已归档、跳过写入（repo 拒绝写归档对象）：")
            for item in report["works"]["archived_skipped"]:
                print("  - object_id=%s %s → 判定=%s" % (
                    item["object_id"],
                    item["title"] if "《" in item["title"] else "《" + item["title"] + "》",
                    item["decision"],
                ))
        if report["unresolved"]["items"] and report["unresolved"]["count"] <= MAX_DETAILS:
            print("未解决清单：")
            for item in report["unresolved"]["items"]:
                print("  - object_id=%s %s：%s" % (
                    item["object_id"],
                    item["title"] if "《" in item["title"] else "《" + item["title"] + "》",
                    item["reason"],
                ))

    return EXIT_PROBLEMS if report["failed"] else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
