"""tools.migrate_from_v3 · v3 → world.db 只读迁移（消息 + 知识）。

状态：W4 实现（M1 门槛：1,358 条知识迁移报告可审，重复运行 0 重复）。

职责：
- 只读打开 v3（URI mode=ro + PRAGMA query_only=1 双保险），绝不写 v3（AGENTS 铁律 1）
- 建群作用域：v3 messages.group_id / knowledge.group_id → scopes(scope_type='group') + groups 行
  （只增不改：已存在的 scope/群行一律不动，名字留空由 owner 后填，本工具不猜群名）
- 建账号作用域与账号-群可见关系：scopes(scope_type='account') + accounts + account_groups(state='active')
  （context.grounding.resolve_scopes 缺这三样就直接返回 account_not_found，影子跑会死在 L0 第一步）
- 建 Member（一律 Global scope，wxid 唯一 → 已存在就复用）与 group_members 视图行
  （群昵称取该群内出现最多的 speaker；同一个人跨群是同一个 Member，§3.3）
- 消息：按 (ts, uid) 升序分批 → access.wechat_io.map_v3_row → access.ingest.ingest_messages
  （ingest 自带幂等 + 冲突上报 + 同事务 outbox，本工具不自己拼 INSERT messages）
- 知识：按**写死**的 category 映射表 → ontology.repo.create_object（唯一写入口）；
  enabled=0 的行建完立即 archive_object（软归档，不物理删除）
- 每条 knowledge 行写一行 migration_map（source_pk / source_hash / status / note），
  同一 source_pk 已成功迁移过就跳过 → 可重复执行且不会重复建对象
- 迁移后跑 ontology.integrity 的两套巡检，结果进报告；不通过 → 退出码 1

不做：
- 不写 v3、不反向写 index.db、不实现任何发送能力（shadow_mode/send_enabled 语义保持「永不发群」）
- 不猜 category：未知 category 与四类模糊条目一律 needs_review（母文档 §17.2-3，
  「不因必须全部归类就把模糊条目硬塞进本体」）
- 不做 token 预算 / 静默裁剪（ADR-002 §9：本工具根本不碰上下文，只搬数据）
- 不建 proposals / audit_logs：迁移是确定性 Worker 直接写库（ADR-003），每条旧数据的去向
  由 migration_map 承载，不额外制造待审批提案
- 不做物理删除（§9.6）；不做去重合并、不改既有 msg_uid（§5.3.1-7）
- 不把 --skip-messages 当成「连 Member 都不建」：身份块是独立环节（影子跑 L0 依赖它），
  --skip-messages 只跳过消息正文搬运
- 不改已有账号-群关系的 state：哪怕已存在的是 inactive，也不擅自激活（§3.2 是 owner 的授权）

契约：母文档 §17.1（v3 资产分类）、§17.2（迁移原则 7 条）、§17.3（影子运行）、
      §5.3.1（消息身份）、§5.3.3（来源与跨作用域）；docs/contracts/database-schema.md
      §2.1–§2.3、§2.8（migration_map）

用法：
    python tools/migrate_from_v3.py --dry-run            # 只统计不写库
    python tools/migrate_from_v3.py                      # 消息 + 知识全量迁移
    python tools/migrate_from_v3.py --skip-messages      # 只迁知识
    python tools/migrate_from_v3.py --limit-messages 500 --batch 200
    python tools/migrate_from_v3.py --account-wxid wxid_xxx --account-name 示例助手
退出码：0 = 巡检通过且无失败/冲突；1 = 巡检不通过或有失败/冲突；2 = 库不可用。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.access.ingest import ingest_messages  # noqa: E402
from wxbot_studio.access.wechat_io import (  # noqa: E402
    V3MessageSource,
    default_v3_db_path,
    map_v3_row,
)
from wxbot_studio.core.config import ConfigError, load_config  # noqa: E402
from wxbot_studio.ontology import integrity, repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

# ---------------------------------------------------------------- 常量

#: 迁移来源标识（migration_map.source_system / source_table）。
SOURCE_SYSTEM = "wxbot_v3"
SOURCE_TABLE_KNOWLEDGE = "knowledge"

#: migration_map.status 允许值（§2.8 的 CHECK，写死在这里避免拼错）。
STATUS_MAPPED = "mapped"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_SKIPPED = "skipped"
STATUS_ARCHIVED = "archived"
STATUS_FAILED = "failed"

#: 不建对象时的 target_type 取值。migration_map.target_type 没有 CHECK，
#: 用显式 "none" 表示「这一行按设计不落本体」，比空串更容易被 SQL 查出来。
TARGET_NONE = "none"

#: category → 目标对象类型。**写死，不做同义词推断**：
#: §17.2-3 明确禁止为了「全部归类」而猜；猜错的代价是本体里多出一批无人认领的脏对象。
#: 依据：母文档 §17.2-7（原 1,358 条知识逐项输出去向）；映射表由 W4 任务书给定。
CATEGORY_TARGET = {
    # 梗/黑话类 → meme（term=title, meaning=content, domain=category）
    "群里的梗": "meme",
    "抽象文化": "meme",
    "游戏黑话": "meme",
    "玩法": "meme",
    "其他游戏": "meme",
    # 群友原创 → work（title=title, work_type=other, overview=content）
    "群友作品": "work",
    # 群成员 → member（display_name=title, profile_summary=content）
    "群成员": "member",
    # 事实型条目 → entity（canonical_name=title, entity_type=category, summary=content, domain=category）
    "王者英雄": "entity",
    "番剧": "entity",
    "KPL资料": "entity",
    "示例作品05": "entity",
}

#: 明知有信息、但无法在不丢失语义的前提下落成对象 → 只记 migration_map + 人工待确认。
#: 四类的共同点：它们描述的是「过程 / 时间线 / 对话」，硬塞进 memes 或 entities 会污染本体（§17.2-3）。
NEEDS_REVIEW_CATEGORIES = frozenset({
    "群成员动态",  # 成员状态随时间变化，不是静态属性
    "大事记",      # 事件时间线，本体里没有 event 类型
    "话题",        # 对话话题，属于 episode 范畴，需人工确认是否要先做分块
    "群友补充",    # 内容形态杂，未分类的补录
})

#: 每类明细在报告里最多留多少条（够定位问题，又不会把报告撑爆）。
MAX_DETAILS = 20

#: 默认每批行数（消息与知识共用）。
DEFAULT_BATCH = 500

#: dry-run 专用的占位作用域 ID：只为让 map_v3_row 的「scope_id 必须是正整数」校验通过。
#: 为什么安全：msg_uid 的哈希输入用稳定 wx_group_id，不用 group_scope_id（§5.3.1-4），
#: 所以占位值不参与身份计算，也不会被写进任何一行。
DRY_RUN_SCOPE_PLACEHOLDER = 1

#: 本机唯一的登录账号（STATE.md §8.2 的 is_own 发送者）。
#: 为什么不写死在函数体里：换账号 / 多账号灰度时只该改 CLI 参数，不该改代码。
DEFAULT_ACCOUNT_WXID = "wxid_example_member03"
#: 账号展示名（v3 里该账号自己发消息时的 speaker 就是这个）。
DEFAULT_ACCOUNT_NAME = "示例助手"

#: 工具退出码（与 tools/check_*.py 对齐）。
EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_UNAVAILABLE = 2

#: v3 knowledge 的读取列（键集翻页按 id 升序，不读 tags/source 以外的脏列）。
KNOWLEDGE_SELECT = (
    "SELECT id, group_id, category, title, content, tags, source, enabled, created_at, updated_at"
    " FROM knowledge"
)


# ---------------------------------------------------------------- 纯函数


def source_hash(title, content) -> str:
    """知识行的内容指纹：sha256(规范化 JSON 数组 [title, content])。

    为什么用 JSON 数组而不是标题+正文直接拼接：
      ("a", "bc") 与 ("ab", "c") 拼接后都是 "abc"，会撞成同一个指纹；
      数组序列化把两个字段的边界保留下来，指纹才真的对「这一条知识」负责。
    为什么用 ensure_ascii=False + 紧凑分隔符：写入与复算必须逐字节一致，
      转义或空格一改，同一行知识的指纹就变了，迁移报告里的「已迁移」判定立刻失效。
    指纹只用于「同一条旧数据是否还是同一份内容」，**不参与**对象身份（对象身份在 objects.id）。
    """
    payload = json.dumps(
        [str(title or ""), str(content or "")],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get(row, name, default=None):
    """从 Mapping / sqlite3.Row / tuple 里按列名取一个值（三处共用一套取数口径）。"""
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(name, default)
    keys = getattr(row, "keys", None)
    if keys is not None:
        return row[name] if name in keys() else default
    return default


def _as_enabled(value):
    """把 v3 的 enabled 读成 0/1，并给出需要留痕的异常说明。

    为什么不在 None 上抛错：v3 是老库，字段缺失说明写入路径不完整，
    但「缺字段」不等于「这条知识没被停用」；按最保守的方式当启用并留痕，
    由报告暴露，而不是让迁移在一行坏数据上整体停摆。
    """
    if value is None:
        return 1, "enabled_missing"
    if isinstance(value, bool):
        return (1 if value else 0), ""
    try:
        return (1 if int(value) else 0), ""
    except (TypeError, ValueError):
        return 1, "enabled_unparsable:" + repr(value)


@dataclass(frozen=True)
class KnowledgePlan:
    """一条 v3 知识行「该落成什么」的判定结果（纯数据，不碰数据库）。

    source_pk    v3 knowledge.id 的字符串形式（稳定主键，幂等靠它）
    target_type  目标对象类型；不建对象时为 TARGET_NONE
    status       预计写进 migration_map 的最终状态
    fields       交给 repo.create_object 的字段（已按目标类型命名）
    archive      True 表示建完立刻软归档（源行 enabled=0）
    scope_kind   "group" / "global"：对象落在哪个作用域
    note         给人工看的说明（含判定依据），单行、稳定前缀便于统计
    trace        判定过程中发现的可疑点（enabled 解析异常等），追加到 note 尾部
    """

    source_pk: str
    category: str
    title: str
    content: str
    target_type: str
    status: str
    fields: dict
    archive: bool
    scope_kind: str
    group_wx_id: str
    note: str
    trace: str = ""


def plan_knowledge_row(row) -> KnowledgePlan:
    """把一行 v3 knowledge 翻译成迁移计划（纯函数：同样的输入必须给同样的输出）。

    判定顺序固定（顺序本身就是规则，改动等于改迁移语义）：
      1. title 与 content 都为空 → skipped / source_missing（没有任何可迁移内容）
      2. category 为空 → skipped / unmappable（去向无法判定）
      3. category 既不在映射表也不在人工待确认集合 → needs_review / unknown_category
         （未知类别一律交人工，绝不猜一个类型塞进本体）
      4. category 属人工待确认四类 → needs_review
      5. 有目标类型但 title 为空 → skipped / unmappable（对象名立不住）
      6. 其余 → mapped；enabled=0 时 status=archived（建完软归档）

    作用域口径：
      - member 必须落 Global（members.scope_type 由复合外键固定为 global）；
      - 其余行：v3 带 group_id 就落该群 scope（§5.3.3：Group 对象来源必须来自同一群），
        group_id 为空就落 Global（v3 里 1,352/1,358 行没有群标记，属跨群公共知识）。
    这样「不把来源不明的知识硬塞进某个群」与「不把确有群的条目提升到全局」两条都不破。
    """
    pk = str(_get(row, "id") or "").strip()
    category = str(_get(row, "category") or "").strip()
    title = str(_get(row, "title") or "").strip()
    content = str(_get(row, "content") or "").strip()
    group_wx_id = str(_get(row, "group_id") or "").strip()
    enabled, enabled_trace = _as_enabled(_get(row, "enabled"))

    def plan(target_type, status, fields, archive, note, scope_kind="global"):
        return KnowledgePlan(
            source_pk=pk,
            category=category,
            title=title,
            content=content,
            target_type=target_type,
            status=status,
            fields=fields,
            archive=archive,
            scope_kind=scope_kind,
            group_wx_id=group_wx_id,
            note=note,
            trace=enabled_trace,
        )

    # 1 源缺失：没有任何可迁移内容。仍然要留一行 mapping，说明「这条我们看过、确实是空的」。
    if not title and not content:
        return plan(TARGET_NONE, STATUS_SKIPPED, {}, False, "source_missing:empty_text")
    # 2 无法判定去向
    if not category:
        return plan(TARGET_NONE, STATUS_SKIPPED, {}, False, "unmappable:empty_category")
    # 3 未知类别：不猜类型（这是 §17.2-3 的硬要求，测试也按它断言）
    if category not in CATEGORY_TARGET and category not in NEEDS_REVIEW_CATEGORIES:
        return plan(
            TARGET_NONE, STATUS_NEEDS_REVIEW, {}, False,
            "unknown_category:" + category,
        )
    # 4 人工待确认四类：只登记去向，不建对象
    if category in NEEDS_REVIEW_CATEGORIES:
        return plan(
            TARGET_NONE, STATUS_NEEDS_REVIEW, {}, False,
            "manual_review:" + category,
        )

    target_type = CATEGORY_TARGET[category]
    # 5 对象名立不住：有正文但没标题，硬建只会得到一个无名对象
    if not title:
        return plan(TARGET_NONE, STATUS_SKIPPED, {}, False, "unmappable:empty_title")

    scope_kind = "global"
    note_parts = ["category:" + category]
    if target_type == "member":
        if group_wx_id:
            # member 的身份是跨群的（一个人在所有群是同一个 member），所以必须 Global；
            # 这里留痕而不是静默丢弃 group 信息，便于 owner 回头核对。
            note_parts.append("member_scope_forced_global:" + group_wx_id)
    elif group_wx_id:
        scope_kind = "group"
        note_parts.append("group:" + group_wx_id)

    if target_type == "meme":
        fields = {"term": title, "meaning": content, "domain": category}
    elif target_type == "work":
        fields = {"title": title, "work_type": "other", "overview": content}
    elif target_type == "member":
        fields = {"display_name": title, "profile_summary": content}
    elif target_type == "entity":
        fields = {
            "canonical_name": title,
            "entity_type": category,
            "summary": content,
            "domain": category,
        }
    else:  # pragma: no cover - CATEGORY_TARGET 只有上面四种取值
        raise ValueError("映射表出现未支持的目标类型：" + repr(target_type))

    if enabled == 0:
        note_parts.append("enabled_0_archived")
        return plan(target_type, STATUS_ARCHIVED, fields, True, "; ".join(note_parts), scope_kind)
    return plan(target_type, STATUS_MAPPED, fields, False, "; ".join(note_parts), scope_kind)


def iter_knowledge(conn, *, batch=DEFAULT_BATCH):
    """按 id 升序键集翻页读 v3 knowledge（只读，逐批 yield list[dict]）。

    为什么不用 LIMIT/OFFSET：深分页会随偏移线性变慢，而 v3 是别人在跑的库，
    迁移不该把它的读延迟越拖越高；键集翻页只依赖 id 主键。
    """
    batch = int(batch)
    if batch <= 0:
        raise ValueError("batch 必须为正整数")
    last = 0
    while True:
        rows = conn.execute(
            KNOWLEDGE_SELECT + " WHERE id > ? ORDER BY id ASC LIMIT ?", (last, batch)
        ).fetchall()
        if not rows:
            return
        chunk = [dict(r) for r in rows]
        yield chunk
        last = int(chunk[-1]["id"])
        if len(chunk) < batch:
            return


def has_table(conn, name) -> bool:
    """v3 里是否存在某张表（老版本 v3 可能没有 knowledge）。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (str(name),)
    ).fetchone()
    return row is not None


def v3_group_ids(conn, *, include_knowledge=True):
    """v3 里出现过的群 wxid（messages.group_id ∪ knowledge.group_id），升序去重。

    为什么从两处合起来取：群里 6 条知识带 group_id，即使 --skip-messages，
    知识那条流水线也得能建出对应群作用域，否则对象无处落脚。
    """
    ids = set()
    for (gid,) in conn.execute("SELECT DISTINCT group_id FROM messages").fetchall():
        text = str(gid or "").strip()
        if text:
            ids.add(text)
    if include_knowledge and has_table(conn, "knowledge"):
        for (gid,) in conn.execute(
            "SELECT DISTINCT group_id FROM knowledge WHERE group_id <> ''"
        ).fetchall():
            text = str(gid or "").strip()
            if text:
                ids.add(text)
    return sorted(ids)


# ---------------------------------------------------------------- 进度 / 明细


def _stderr_progress(message: str) -> None:
    """默认进度输出：写 stderr。

    为什么进度不走 stdout：stdout 只留一份可机读的 JSON 报告（供其他工具直接解析），
    进度是给人看的滚动日志，混在一起会让报告没法 json.loads。
    """
    print(message, file=sys.stderr)


def _emit(progress, message: str) -> None:
    """调用注入的进度回调；传 None 表示完全静默（测试与 --quiet 用）。"""
    if progress is not None:
        progress(message)


def _detail(bucket, item) -> None:
    """把一条明细塞进报告（每类上限 MAX_DETAILS 条，超出只计数）。"""
    if len(bucket) < MAX_DETAILS:
        bucket.append(item)


def _now(now_iso) -> str:
    """取一次 ISO-8601 UTC 时间戳。时钟一律从参数注入：测试要固定时间，生产不该依赖隐含时钟。"""
    return (now_iso or schema_world.utc_now_iso)()


# ---------------------------------------------------------------- 作用域与身份（写侧）


def ensure_group_scope(world, wx_group_id, *, name="", now_iso=None):
    """建（或复用）一个群作用域：scopes 一行 + groups 一行，返回 (scope_id, created)。

    三条口径：
      1. scope_key 必须等于 wx_group_id —— 巡检 §9.3-4 会比对 scope_key 与业务主键，
         用别的值（比如自增 ID）会让 check_scope_integrity 直接报 error；
      2. 只增不改：已存在的 groups 行原样返回，不覆盖名字、不改 enabled；
      3. 只补缺不重建：scope 已存在但 groups 行缺失（历史上被别的脚本建过）时，
         只在原 scope 上补 groups 行，不新开一个 scope（否则同一个群会有两个作用域）。
    群名留空：v3 里没有群名表（kv 只有摘要），本工具不猜名字，由 owner 后填。
    """
    wxid = str(wx_group_id or "").strip()
    if not wxid:
        raise ValueError("群 wxid 为空，无法建群作用域")
    row = world.execute("SELECT scope_id FROM groups WHERE wx_group_id = ?", (wxid,)).fetchone()
    if row is not None:
        return int(row[0]), False

    now = _now(now_iso)
    with repo.transaction(world):
        row = world.execute("SELECT id, scope_type FROM scopes WHERE scope_key = ?", (wxid,)).fetchone()
        if row is None:
            cur = world.execute(
                "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
                ("group", wxid, now),
            )
            scope_id = int(cur.lastrowid)
        else:
            if str(row[1]) != "group":
                raise ValueError(
                    "scope_key=" + wxid + " 已被非群作用域占用（scope_type=" + str(row[1]) + "），拒绝混用"
                )
            scope_id = int(row[0])
        world.execute(
            "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, 1, ?, ?, ?)",
            (scope_id, "group", wxid, str(name or ""), "{}", now, now),
        )
    return scope_id, True


def ensure_account_scope(world, account_id, display_name, *, subject_wxid=None, now_iso=None):
    """建（或复用）账号作用域：scopes 一行 + accounts 一行，返回 (scope_id, created)。

    为什么迁移必须建账号作用域：§3.4 的可读集合是 [global, 当前账号, 当前群]，
    context.grounding.resolve_scopes 缺 accounts 行就直接返回 account_not_found，
    L0 整条路会断——这是影子模式的最小前置条件，不是「顺手多建一张表」。
    subject_wxid 与 account_id 默认取同一个值（本机只有一个登录账号）；
    accounts.subject_wxid 是 UNIQUE（STATE.md 已知缺口 G6），撞车时给出明确错误而不是半建。
    """
    aid = str(account_id or "").strip()
    if not aid:
        raise ValueError("account_id 为空，无法建账号作用域")
    row = world.execute("SELECT scope_id FROM accounts WHERE account_id = ?", (aid,)).fetchone()
    if row is not None:
        return int(row[0]), False

    now = _now(now_iso)
    subject = str(subject_wxid or aid).strip() or aid
    name = str(display_name or aid).strip() or aid
    with repo.transaction(world):
        row = world.execute("SELECT id, scope_type FROM scopes WHERE scope_key = ?", (aid,)).fetchone()
        if row is None:
            cur = world.execute(
                "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
                ("account", aid, now),
            )
            scope_id = int(cur.lastrowid)
        else:
            if str(row[1]) != "account":
                raise ValueError(
                    "scope_key=" + aid + " 已被非账号作用域占用（scope_type=" + str(row[1]) + "），拒绝混用"
                )
            scope_id = int(row[0])
        try:
            world.execute(
                "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
                " enabled, created_at, updated_at) VALUES(?, ?, ?, ?, ?, 1, ?, ?)",
                (scope_id, "account", aid, subject, name, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "accounts 写入被唯一约束拒绝（account_id=" + aid + " / subject_wxid=" + subject + "）："
                + str(exc)
                + "；见 STATE.md G6（subject_wxid UNIQUE 与多账号灰度冲突），需 owner 决定语义"
            ) from exc
    return scope_id, True


def ensure_account_group(world, account_scope_id, group_scope_id, *, now_iso=None) -> bool:
    """建（或复用）账号-群可见关系行，返回 True 表示本次新插入。

    只增不改：已存在的关系一律不动。哪怕它是 inactive 也不擅自激活——
    「这个账号能不能看这个群」是 owner 的授权决定，迁移脚本无权改变（§3.2）。
    """
    row = world.execute(
        "SELECT state FROM account_groups WHERE account_scope_id = ? AND group_scope_id = ?",
        (int(account_scope_id), int(group_scope_id)),
    ).fetchone()
    if row is not None:
        return False
    now = _now(now_iso)
    with repo.transaction(world):
        world.execute(
            "INSERT INTO account_groups(account_scope_id, group_scope_id, state, version, updated_at)"
            " VALUES(?, ?, ?, 1, ?)",
            (int(account_scope_id), int(group_scope_id), sp_active(), now),
        )
    return True


def sp_active() -> str:
    """account_groups.state 的「可见」取值（单点定义，避免各处手写字符串漂移）。"""
    return "active"


def collect_identity_plans(conn):
    """从 v3 messages 聚合出「该建哪些 Member / 哪些群成员视图」的纯数据计划。

    为什么按出现次数取展示名：同一个 wxid 在不同时期可能带不同群昵称（改名、被@时用真名），
    取**出现最多**的非空 speaker 才能让说话人卡落到大家认得的那个名字上；
    没有非空 speaker 就回退 sender（§3.3：Member 是跨群统一身份，展示名只是显示层）。

    返回 {"members": [...], "group_members": [...], "empty_sender_rows": n}：
      members        [{sender, display_name, rows}]
      group_members  [{group_wx_id, sender, group_nickname, rows}]
    """
    overall = {}
    empty_rows = 0
    for sender, speaker, count in conn.execute(
        "SELECT sender, speaker, COUNT(*) FROM messages GROUP BY sender, speaker"
        " ORDER BY sender ASC, COUNT(*) DESC"
    ).fetchall():
        name = str(sender or "").strip()
        count = int(count or 0)
        if not name:
            empty_rows += count
            continue
        item = overall.setdefault(name, {"sender": name, "display_name": "", "rows": 0})
        item["rows"] += count
        if not item["display_name"]:
            spoken = str(speaker or "").strip()
            if spoken:
                item["display_name"] = spoken

    group_rows = {}
    for group_wx_id, sender, speaker, count in conn.execute(
        "SELECT group_id, sender, speaker, COUNT(*) FROM messages GROUP BY group_id, sender, speaker"
        " ORDER BY group_id ASC, sender ASC, COUNT(*) DESC"
    ).fetchall():
        gid = str(group_wx_id or "").strip()
        name = str(sender or "").strip()
        if not gid or not name:
            continue
        key = (gid, name)
        item = group_rows.setdefault(
            key, {"group_wx_id": gid, "sender": name, "group_nickname": "", "rows": 0}
        )
        item["rows"] += int(count or 0)
        if not item["group_nickname"]:
            item["group_nickname"] = str(speaker or "").strip()

    members = []
    for name in sorted(overall):
        item = overall[name]
        item["display_name"] = item["display_name"] or name
        members.append(item)
    return {
        "members": members,
        "group_members": [group_rows[k] for k in sorted(group_rows)],
        "empty_sender_rows": empty_rows,
    }


def ensure_members(world, member_plans, *, global_scope_id, dry_run=False, now_iso=None) -> dict:
    """按计划在 Global Scope 建 Member；wxid 已存在就复用（members.wxid 是 UNIQUE）。

    为什么复用而不是再建一个：Member 是「跨群的同一个人」（§3.3），
    同 wxid 建两个对象会让 group_members 指向两个「同一个人」，说话人卡与来源随即分裂。
    为什么每次都回读而不是只信自己的 by_wxid：迁移可能被打断后重跑，
    上一次留下的 member 必须能被认出来（幂等靠库里的唯一约束，不靠进程内状态）。
    """
    created = reused = would_create = 0
    by_wxid = {}
    details = []
    for item in member_plans:
        wxid = str(item.get("sender") or "").strip()
        if not wxid:
            continue
        row = world.execute("SELECT object_id FROM members WHERE wxid = ?", (wxid,)).fetchone()
        if row is not None:
            by_wxid[wxid] = int(row[0])
            reused += 1
            continue
        if dry_run:
            would_create += 1
            by_wxid[wxid] = None
            continue
        try:
            with repo.transaction(world):
                object_id = repo.create_object(
                    world,
                    "member",
                    int(global_scope_id),
                    {"wxid": wxid, "display_name": str(item.get("display_name") or wxid)},
                )
        except (repo.RepositoryError, sqlite3.IntegrityError) as exc:
            row = world.execute("SELECT object_id FROM members WHERE wxid = ?", (wxid,)).fetchone()
            if row is None:
                _detail(details, {"sender": wxid, "reason": "member_create_failed",
                                  "detail": type(exc).__name__ + ": " + str(exc)})
                by_wxid[wxid] = None
                continue
            by_wxid[wxid] = int(row[0])
            reused += 1
            continue
        by_wxid[wxid] = int(object_id)
        created += 1
    return {"created": created, "reused": reused, "would_create": would_create,
            "by_wxid": by_wxid, "details": details}


def ensure_group_members(world, group_member_plans, *, group_scopes, by_wxid,
                         dry_run=False, now_iso=None) -> dict:
    """写 (群, 成员) 视图行 group_members；已存在就跳过。

    为什么不走 Repository：Repository 管的是 objects 与六大子表（§9.1）；
    group_members 是「某个成员在某个群里的视图」关系行，没有对应对象，
    按 §5.2 的设计直接写关系表。
    group_nickname 用该群内出现最多的 speaker：群昵称是「在这个群里怎么称呼」的语义，
    与 Global 的 display_name 分开存正是为了这个。
    """
    created = existing = would_create = skipped = 0
    details = []
    now = _now(now_iso)
    for item in group_member_plans:
        gid = str(item.get("group_wx_id") or "").strip()
        wxid = str(item.get("sender") or "").strip()
        scope_id = group_scopes.get(gid)
        member_id = by_wxid.get(wxid)
        if scope_id is None and dry_run:
            # dry-run 下群还没建：视图行必然也不存在，计「将创建」而不是「跳过」。
            would_create += 1
            continue
        if scope_id is None or wxid not in by_wxid:
            skipped += 1
            _detail(details, {"group_wx_id": gid, "sender": wxid, "reason": "scope_or_member_unresolved"})
            continue
        if member_id is not None:
            row = world.execute(
                "SELECT 1 FROM group_members WHERE group_scope_id = ? AND member_object_id = ?",
                (int(scope_id), int(member_id)),
            ).fetchone()
            if row is not None:
                existing += 1
                continue
        if dry_run:
            would_create += 1
            continue
        if member_id is None:
            skipped += 1
            _detail(details, {"group_wx_id": gid, "sender": wxid, "reason": "member_missing"})
            continue
        world.execute(
            "INSERT INTO group_members(group_scope_id, member_object_id, group_nickname,"
            " group_profile_summary, recent_status, active, version, updated_at)"
            " VALUES(?, ?, ?, ?, ?, 1, 1, ?)",
            (int(scope_id), int(member_id), str(item.get("group_nickname") or ""), "", "", now),
        )
        created += 1
    return {"created": created, "existing": existing, "would_create": would_create,
            "skipped": skipped, "details": details}


# ---------------------------------------------------------------- 迁移映射行


def _migration_key(source_pk):
    """migration_map 的主键前缀（§2.8：source_system + source_table + source_pk）。"""
    return (SOURCE_SYSTEM, SOURCE_TABLE_KNOWLEDGE, str(source_pk))


def _write_migration_row(world, *, source_pk, target_type, target_id, source_hash, status,
                         note, stamp, overwrite=False) -> None:
    """写一行 migration_map；overwrite=True 用于重试上次 failed 的行。

    为什么不直接 UPDATE OR INSERT：SQLite 的 UPSERT 掩盖了「这条到底是不是新的」这一事实，
    而迁移报告必须能分清 mapped / duplicate / retried，所以插入与覆盖是两条显式路径。
    """
    key = _migration_key(source_pk)
    if overwrite:
        cur = world.execute(
            "UPDATE migration_map SET target_type = ?, target_id = ?, source_hash = ?,"
            " status = ?, note = ?, migrated_at = ?"
            " WHERE source_system = ? AND source_table = ? AND source_pk = ?",
            (str(target_type), target_id, str(source_hash), str(status), str(note), str(stamp)) + key,
        )
        if cur.rowcount:
            return
    world.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
        " target_id, source_hash, status, note, migrated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        key + (str(target_type), target_id, str(source_hash), str(status), str(note), str(stamp)),
    )


def _plan_note(plan) -> str:
    """把计划的 note 与判定过程中发现的可疑点合成一行。"""
    if getattr(plan, "trace", ""):
        return plan.note + "; " + plan.trace
    return plan.note


def apply_knowledge_plan(world, plan, *, scope_id, digest, stamp, overwrite=False):
    """把一条知识计划真正落库：建对象（必要时软归档）+ 写 migration_map，返回 object_id。

    为什么 create + archive + migration_map 要在**同一个外层事务**里：
      三者分三次提交时，进程若在中间被杀，会留下「对象建了、映射没写」的状态；
      重跑时 migration_map 查不到这条，就会再建一个重复对象。
      外层事务把「对象存在」与「这条源行已迁移」绑成一次原子提交，重跑才真的幂等。
    Repository 内部已有自己的事务逻辑，检测到外层事务时会退化为 SAVEPOINT，不会误提交。
    """
    with repo.transaction(world):
        if plan.target_type == TARGET_NONE:
            _write_migration_row(
                world, source_pk=plan.source_pk, target_type=TARGET_NONE, target_id=None,
                source_hash=digest, status=plan.status, note=_plan_note(plan),
                stamp=stamp, overwrite=overwrite,
            )
            return None
        object_id = repo.create_object(world, plan.target_type, int(scope_id), dict(plan.fields))
        if plan.archive:
            repo.archive_object(world, object_id, 1)
        _write_migration_row(
            world, source_pk=plan.source_pk, target_type=plan.target_type,
            target_id=str(object_id), source_hash=digest, status=plan.status,
            note=_plan_note(plan), stamp=stamp, overwrite=overwrite,
        )
        return object_id


def _record_failed_plan(world, plan, *, digest, stamp, detail) -> None:
    """单行失败时尽力留一条 status=failed 的映射行（下次重跑会重试它）。"""
    try:
        _write_migration_row(
            world, source_pk=plan.source_pk, target_type=plan.target_type or TARGET_NONE,
            target_id=None, source_hash=digest, status=STATUS_FAILED,
            note=("failed: " + detail)[:500], stamp=stamp, overwrite=True,
        )
    except sqlite3.Error:
        # 连「失败」都记不下来时不能把整批打断：报告里仍有这条失败明细。
        pass


# ---------------------------------------------------------------- 消息迁移


def migrate_messages(source, world, group_scopes, *, batch=DEFAULT_BATCH, limit=None,
                     dry_run=False, progress=_stderr_progress, now_ms=None) -> dict:
    """按 (ts, uid) 升序分批把 v3 messages 搬进 world.db（幂等，第二次 inserted=0）。

    幂等靠 messages.msg_uid（access.normalize 的身份算法），不是靠 migration_map：
      9 万条消息再写 9 万行映射只是把「消息去哪了」存两遍，而 messages 表本身就是去向；
      §17.2-2 要求「依靠 migration_map、稳定 source_pk 和 source_hash 保证幂等」，
      对消息而言稳定 source_pk 就是 v3 的 (group_id, uid)，它已经参与 msg_uid 的备用身份哈希。
    幂等性由 ingest 的 duplicate 分支兑现：同一条消息重放只计数、不写任何东西。
    """
    report = {
        "source_rows": 0, "inserted": 0, "duplicate": 0, "conflict": 0,
        "failed": 0, "map_failed": 0, "would_insert": 0,
        "groups": {}, "skipped_groups": [], "conflicts": [], "failures": [],
    }
    remaining = None if limit is None else int(limit)
    for wxid in sorted(group_scopes):
        if remaining is not None and remaining <= 0:
            report["skipped_groups"].append(wxid)
            continue
        scope_id = group_scopes[wxid]
        if scope_id is None:
            if not dry_run:
                # 非 dry-run 走到这里说明群作用域该建没建：如实跳过并留痕，不静默用错 ID。
                report["skipped_groups"].append(wxid)
                continue
            # dry-run 下群还没建：用一个正整数占位让 map_v3_row 的入参校验通过。
            # msg_uid 的哈希输入用的是 wx_group_id 而不是 scope_id（§5.3.1-4），
            # 所以占位不会影响「这条消息是否已存在」的判定。
            scope_id = DRY_RUN_SCOPE_PLACEHOLDER
        group_stat = {"rows": 0, "inserted": 0, "duplicate": 0, "conflict": 0, "failed": 0}
        for chunk in source.iter_since(0, group_id=wxid, batch=batch, limit=remaining):
            mapped = []
            for row in chunk:
                try:
                    mapped.append(map_v3_row(row, group_scope_id=scope_id))
                except (KeyError, TypeError, ValueError) as exc:
                    report["map_failed"] += 1
                    _detail(report["failures"], {
                        "group_wx_id": wxid,
                        "source_local_id": str(_get(row, "uid") or ""),
                        "reason": "map_error",
                        "detail": type(exc).__name__ + ": " + str(exc),
                    })
            if mapped:
                if dry_run:
                    for item in mapped:
                        row = world.execute(
                            "SELECT group_scope_id FROM messages WHERE msg_uid = ?",
                            (item["msg_uid"],),
                        ).fetchone()
                        if row is None:
                            report["would_insert"] += 1
                        else:
                            report["duplicate"] += 1
                            group_stat["duplicate"] += 1
                else:
                    batch_report = ingest_messages(world, mapped, now_ms=now_ms)
                    report["inserted"] += batch_report.inserted
                    report["duplicate"] += batch_report.duplicate
                    report["conflict"] += batch_report.conflict
                    report["failed"] += batch_report.failed
                    group_stat["inserted"] += batch_report.inserted
                    group_stat["duplicate"] += batch_report.duplicate
                    group_stat["conflict"] += batch_report.conflict
                    group_stat["failed"] += batch_report.failed
                    for item in batch_report.conflicts:
                        _detail(report["conflicts"], item)
                    for item in batch_report.failures:
                        _detail(report["failures"], item)
            report["source_rows"] += len(chunk)
            group_stat["rows"] += len(chunk)
            if remaining is not None:
                remaining -= len(chunk)
            _emit(progress, "[messages] group=" + wxid + " rows=" + str(report["source_rows"])
                  + " inserted=" + str(report["inserted"]) + " duplicate=" + str(report["duplicate"])
                  + " conflict=" + str(report["conflict"]) + " failed=" + str(report["failed"]))
        report["groups"][wxid] = group_stat
    report["migration_map_rows"] = 0
    report["note"] = (
        "消息不写 migration_map：幂等靠 messages.msg_uid（v3 的 (group_id, uid) 参与备用身份哈希），"
        "migration_map 只承载 knowledge 的逐行去向（§2.8 / §17.2-2）"
    )
    return report


# ---------------------------------------------------------------- 知识迁移


def _empty_knowledge_report():
    return {
        "table_present": True, "total": 0, "processed": 0,
        "mapped": 0, "needs_review": 0, "archived": 0, "skipped": 0, "failed": 0,
        "duplicate": 0, "retried": 0, "would_write": 0,
        "source_missing": 0, "unmappable": 0, "unknown_category": 0,
        "by_status": {}, "by_target_type": {}, "by_scope": {}, "by_category": {},
        "details": {"needs_review": [], "skipped": [], "failed": [], "duplicate": []},
        "notes": [
            "needs_review 四类（群成员动态/大事记/话题/群友补充）一律不建对象（§17.2-3）；"
            "其中 enabled=0 的行也留在 needs_review——本来就没有对象可归档，硬标 archived 会误导",
            "archived 表示源行 enabled=0：对象照建，随后 archive_object 软归档（不物理删除，§9.6）",
            "mapped + needs_review + archived + skipped + failed + duplicate 必须等于 processed（见 consistency）",
            "retried 表示上一次同一 source_pk 是 failed、这次允许重试；成功后会覆盖那一行映射",
        ],
    }


def _bump(mapping, key) -> None:
    mapping[key] = int(mapping.get(key, 0)) + 1


def _count_plan(report, plan, *, scope_label) -> None:
    """把一次判定计入统计桶（plan 的 status 与 note 决定落在哪个桶）。"""
    report["processed"] += 1
    _bump(report["by_status"], plan.status)
    _bump(report["by_target_type"], plan.target_type)
    _bump(report["by_scope"], scope_label)
    if plan.status == STATUS_MAPPED:
        report["mapped"] += 1
    elif plan.status == STATUS_NEEDS_REVIEW:
        report["needs_review"] += 1
    elif plan.status == STATUS_ARCHIVED:
        report["archived"] += 1
    elif plan.status == STATUS_SKIPPED:
        report["skipped"] += 1
        if plan.note.startswith("source_missing:"):
            report["source_missing"] += 1
        elif plan.note.startswith("unmappable:"):
            report["unmappable"] += 1
    elif plan.status == STATUS_FAILED:
        report["failed"] += 1
    if plan.note.startswith("unknown_category:"):
        report["unknown_category"] += 1
    if plan.status == STATUS_NEEDS_REVIEW:
        _detail(report["details"]["needs_review"], {
            "source_pk": plan.source_pk, "category": plan.category,
            "title": plan.title, "note": _plan_note(plan),
        })
    elif plan.status == STATUS_SKIPPED:
        _detail(report["details"]["skipped"], {
            "source_pk": plan.source_pk, "category": plan.category,
            "title": plan.title, "note": _plan_note(plan),
        })


def _category_bucket(report, plan):
    """按 category 分组的明细桶（§17.2-4 要求报告按类别可审）。"""
    key = plan.category or "(empty)"
    bucket = report["by_category"].get(key)
    if bucket is None:
        bucket = {
            "total": 0, "mapped": 0, "needs_review": 0, "archived": 0,
            "skipped": 0, "failed": 0, "duplicate": 0, "retried": 0,
            "target_type": plan.target_type,
        }
        report["by_category"][key] = bucket
    return bucket


def migrate_knowledge(source, world, *, group_scopes, batch=DEFAULT_BATCH, dry_run=False,
                      progress=_stderr_progress, now_iso=None, limit=None) -> dict:
    """把 v3 knowledge 按写死的映射表搬成对象，每条写一行 migration_map（幂等）。

    幂等口径：
      - 同一 source_pk 已有非 failed 状态的映射行 → duplicate，直接跳过（**不重复建对象**）；
      - 已有 failed 行 → 允许重试（上次失败说明对象根本没建成，重试不会产生重复）。
    失败隔离：单行异常只回滚该行并计入 failed，不中断整批（一行脏数据不该让 1,358 条停摆）。
    """
    report = _empty_knowledge_report()
    if not has_table(source.conn, "knowledge"):
        report["table_present"] = False
        report["note"] = "v3 里没有 knowledge 表：跳过知识迁移（不是失败）"
        return report

    report["total"] = int(source.conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0])
    remaining = None if limit is None else int(limit)
    stamp = _now(now_iso)
    for chunk in iter_knowledge(source.conn, batch=batch):
        for row in chunk:
            if remaining is not None and remaining <= 0:
                return report
            plan = plan_knowledge_row(row)
            bucket = _category_bucket(report, plan)
            bucket["total"] += 1
            digest = source_hash(plan.title, plan.content)
            existing = world.execute(
                "SELECT status FROM migration_map WHERE source_system = ? AND source_table = ?"
                " AND source_pk = ?",
                _migration_key(plan.source_pk),
            ).fetchone()
            existing_status = None if existing is None else str(existing[0])
            if existing_status is not None and existing_status != STATUS_FAILED:
                report["processed"] += 1
                report["duplicate"] += 1
                bucket["duplicate"] += 1
                _detail(report["details"]["duplicate"], {
                    "source_pk": plan.source_pk, "category": plan.category,
                    "title": plan.title, "prev_status": existing_status,
                })
                if remaining is not None:
                    remaining -= 1
                continue
            overwrite = existing_status == STATUS_FAILED
            if overwrite:
                report["retried"] += 1
                bucket["retried"] += 1
            scope_label = plan.scope_kind
            _count_plan(report, plan, scope_label=scope_label)
            if dry_run:
                report["would_write"] += 1
                _bump(bucket, plan.status)
                if remaining is not None:
                    remaining -= 1
                continue
            scope_id = None
            if plan.target_type != TARGET_NONE:
                if plan.scope_kind == "group":
                    scope_id = group_scopes.get(plan.group_wx_id)
                else:
                    scope_id = repo.global_scope_id(world)
            try:
                if plan.target_type != TARGET_NONE and scope_id is None:
                    raise ValueError("对象作用域解析失败（scope_kind=" + plan.scope_kind
                                     + " group=" + plan.group_wx_id + "）")
                apply_knowledge_plan(
                    world, plan, scope_id=scope_id, digest=digest, stamp=stamp,
                    overwrite=overwrite,
                )
                _bump(bucket, plan.status)
            except Exception as exc:  # 单行失败隔离：不中断整批
                report["failed"] += 1
                _bump(bucket, STATUS_FAILED)
                detail = type(exc).__name__ + ": " + str(exc)
                _record_failed_plan(world, plan, digest=digest, stamp=stamp, detail=detail)
                _detail(report["details"]["failed"], {
                    "source_pk": plan.source_pk, "category": plan.category,
                    "title": plan.title, "detail": detail,
                })
            if remaining is not None:
                remaining -= 1
        _emit(progress, "[knowledge] rows=" + str(report["processed"])
              + " mapped=" + str(report["mapped"]) + " needs_review=" + str(report["needs_review"])
              + " archived=" + str(report["archived"]) + " duplicate=" + str(report["duplicate"])
              + " failed=" + str(report["failed"]))
    return report


# ---------------------------------------------------------------- 巡检与报告


def run_integrity_checks(world) -> dict:
    """迁移后自检：本体双向一致性 + 作用域完整性（§17.2-6）。

    为什么两个都跑：对象建得再多，缺子表行、Member 不在 Global、scope_key 与群主键不一致，
    都会让影子跑在检索阶段才发现；迁移当口就判死，修数据比修整条链路便宜。
    """
    ontology_report = integrity.check_ontology_integrity(world)
    scope_report = integrity.check_scope_integrity(world)
    return {
        "ontology": ontology_report,
        "scope": scope_report,
        "ok": bool(ontology_report.get("ok")) and bool(scope_report.get("ok")),
    }


def report_path_for(report_dir, stamp) -> Path:
    """报告文件路径：data/migration-report-<YYYYmmddTHHMMSSZ>.json。

    时间戳去掉 - 与 : 是为了让文件名在 Windows / 类 Unix 上都能直接落地（冒号在 Windows 非法）。
    """
    token = str(stamp).replace("-", "").replace(":", "")
    return Path(report_dir) / ("migration-report-" + token + ".json")


def write_report(report, report_dir, *, stamp=None):
    """把报告写成 UTF-8 JSON 文件，返回路径（report_dir 为 None 时不写）。"""
    if report_dir is None:
        return None
    stage = stamp or report.get("started_at") or schema_world.utc_now_iso()
    path = report_path_for(report_dir, stage)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def _default_now_ms() -> int:
    """默认毫秒时钟（可注入：测试要固定时间，生产不该依赖隐含时钟）。"""
    return int(time.time() * 1000)


def migrate(source, world, *, limit_messages=None, skip_messages=False, skip_knowledge=False,
            batch=DEFAULT_BATCH, dry_run=False, report_dir=None, v3_path=None, world_path=None,
            account_wxid=DEFAULT_ACCOUNT_WXID, account_name=DEFAULT_ACCOUNT_NAME,
            progress=_stderr_progress, now_iso=None, now_ms=None) -> dict:
    """一次完整迁移：作用域/身份 → 消息 → 知识 → 巡检，返回可 json.dumps 的报告。

    顺序是硬约束：
      1. 群/账号作用域必须先建，否则消息与知识都没有落脚的作用域 ID；
      2. 身份（Member / group_members）必须在消息之前——影子跑的 L0 说话人卡要用它；
      3. 消息先于知识：知识里的群作用域对象需要群已存在（作用域已在第 1 步建好，这里只是顺序感）；
      4. 巡检最后跑：它是对这次写库结果的独立判定，不参与写入。
    dry_run=True 时全流程只读：不建作用域、不建对象、不写 migration_map（报告里用 would_* 计数）。
    """
    started_at = _now(now_iso)
    batch = int(batch)
    if batch <= 0:
        raise ValueError("batch 必须为正整数")
    if limit_messages is not None:
        limit_messages = int(limit_messages)
        if limit_messages < 0:
            raise ValueError("limit_messages 不能为负数")

    global_scope_id = repo.global_scope_id(world)
    if global_scope_id is None:
        if dry_run:
            raise RuntimeError("world.db 未初始化（没有 Global Scope）：先跑 tools/init_db.py；dry-run 不替你写库")
        global_scope_id = schema_world.ensure_global_scope(world)

    conn_v3 = source.conn
    group_ids = v3_group_ids(conn_v3, include_knowledge=not skip_knowledge)
    _emit(progress, "[scopes] v3 群 wxid 数=" + str(len(group_ids)))

    # ---- 1 群作用域（只增不改） ----
    group_scopes = {}
    groups_created = 0
    groups_existing = 0
    for gid in group_ids:
        if dry_run:
            row = world.execute("SELECT scope_id FROM groups WHERE wx_group_id = ?", (gid,)).fetchone()
            if row is None:
                group_scopes[gid] = None
                groups_created += 1
            else:
                group_scopes[gid] = int(row[0])
                groups_existing += 1
            continue
        scope_id, created = ensure_group_scope(world, gid, now_iso=now_iso)
        group_scopes[gid] = scope_id
        if created:
            groups_created += 1
        else:
            groups_existing += 1
    _emit(progress, "[scopes] groups created=" + str(groups_created) + " existing=" + str(groups_existing))

    # ---- 2 账号作用域 + 账号-群可见关系 ----
    if dry_run:
        row = world.execute("SELECT scope_id FROM accounts WHERE account_id = ?", (str(account_wxid),)).fetchone()
        account_scope_id = None if row is None else int(row[0])
        account_created = account_scope_id is None
    else:
        account_scope_id, account_created = ensure_account_scope(
            world, account_wxid, account_name, now_iso=now_iso,
        )
    ag_created = 0
    ag_existing = 0
    ag_skipped = 0
    for gid in group_ids:
        scope_id = group_scopes.get(gid)
        if account_scope_id is None or scope_id is None:
            ag_created += 1
            continue
        if dry_run:
            row = world.execute(
                "SELECT state FROM account_groups WHERE account_scope_id = ? AND group_scope_id = ?",
                (int(account_scope_id), int(scope_id)),
            ).fetchone()
            if row is None:
                ag_created += 1
            else:
                ag_existing += 1
            continue
        try:
            if ensure_account_group(world, account_scope_id, scope_id, now_iso=now_iso):
                ag_created += 1
            else:
                ag_existing += 1
        except sqlite3.Error as exc:
            ag_skipped += 1
            _emit(progress, "[scopes] account_groups 跳过 group=" + gid + "：" + str(exc))
    _emit(progress, "[scopes] account=" + str(account_wxid) + " created=" + str(account_created)
          + " account_groups new=" + str(ag_created) + " existing=" + str(ag_existing))

    # ---- 3 成员与群成员视图 ----
    identity_plans = collect_identity_plans(conn_v3)
    members = ensure_members(
        world, identity_plans["members"], global_scope_id=global_scope_id,
        dry_run=dry_run, now_iso=now_iso,
    )
    group_members = ensure_group_members(
        world, identity_plans["group_members"], group_scopes=group_scopes,
        by_wxid=members["by_wxid"], dry_run=dry_run, now_iso=now_iso,
    )
    _emit(progress, "[members] senders=" + str(len(identity_plans["members"]))
          + " created=" + str(members["created"]) + " reused=" + str(members["reused"])
          + " group_members new=" + str(group_members["created"])
          + " existing=" + str(group_members["existing"]))

    # ---- 4 消息 ----
    if skip_messages:
        messages_report = {"skipped": True,
                           "note": "--skip-messages：本轮不搬消息"}
    else:
        messages_report = migrate_messages(
            source, world, group_scopes, batch=batch, limit=limit_messages,
            dry_run=dry_run, progress=progress, now_ms=now_ms,
        )

    # ---- 5 知识 ----
    if skip_knowledge:
        knowledge_report = {"skipped": True,
                            "note": "--skip-knowledge：本轮不搬知识"}
    else:
        knowledge_report = migrate_knowledge(
            source, world, group_scopes=group_scopes, batch=batch,
            dry_run=dry_run, progress=progress, now_iso=now_iso, limit=None,
        )
        processed = int(knowledge_report.get("processed", 0))
        buckets = sum(int(knowledge_report.get(key, 0)) for key in (
            "mapped", "needs_review", "archived", "skipped", "failed", "duplicate",
        ))
        knowledge_report["consistency"] = {
            "processed": processed,
            "sum_of_buckets": buckets,
            "ok": buckets == processed,
        }

    # ---- 6 巡检 ----
    checks = run_integrity_checks(world)

    finished_at = _now(now_iso)
    report = {
        "report_version": 1,
        "tool": "tools/migrate_from_v3.py",
        "dry_run": bool(dry_run),
        "started_at": started_at,
        "finished_at": finished_at,
        "source": {
            "system": SOURCE_SYSTEM,
            "v3_db": str(v3_path) if v3_path is not None else str(getattr(source, "path", "")),
            "v3_readonly": dict(getattr(source, "readonly_report", {}) or {}),
            "world_db": str(world_path) if world_path is not None else "",
            "world_schema_version": schema_world.applied_version(world),
            "global_scope_id": int(global_scope_id),
        },
        "options": {
            "limit_messages": limit_messages,
            "skip_messages": bool(skip_messages),
            "skip_knowledge": bool(skip_knowledge),
            "batch": batch,
        },
        "scopes": {
            "group_ids": list(group_ids),
            "groups_created": groups_created,
            "groups_existing": groups_existing,
        },
        "identity": {
            "account": {
                "account_id": str(account_wxid),
                "subject_wxid": str(account_wxid),
                "display_name": str(account_name),
                "scope_id": account_scope_id,
                "created": bool(account_created),
            },
            "account_groups": {
                "created": ag_created,
                "existing": ag_existing,
                "skipped": ag_skipped,
            },
            "members_created": members["created"],
            "members_reused": members["reused"],
            "members_would_create": members["would_create"],
            "senders": len(identity_plans["members"]),
            "empty_sender_rows": identity_plans["empty_sender_rows"],
            "group_members": {
                "created": group_members["created"],
                "existing": group_members["existing"],
                "would_create": group_members["would_create"],
                "skipped": group_members["skipped"],
            },
            "details": (list(members["details"]) + list(group_members["details"]))[:MAX_DETAILS],
        },
        "messages": messages_report,
        "knowledge": knowledge_report,
        "integrity": checks,
    }

    problems = []
    if not checks["ok"]:
        problems.append("integrity_failed")
    if not skip_messages and int(messages_report.get("failed", 0)):
        problems.append("messages_failed")
    if not skip_messages and int(messages_report.get("conflict", 0)):
        problems.append("messages_conflict")
    if not skip_knowledge and int(knowledge_report.get("failed", 0)):
        problems.append("knowledge_failed")
    if not skip_knowledge and not knowledge_report.get("consistency", {"ok": True}).get("ok", True):
        problems.append("knowledge_counts_inconsistent")
    report["problems"] = problems
    report["ok"] = not problems
    report["exit_code"] = EXIT_OK if report["ok"] else EXIT_PROBLEMS

    path = write_report(report, report_dir, stamp=started_at)
    report["report_path"] = path
    return report


# ---------------------------------------------------------------- CLI


def _load_config_quietly():
    """尽力加载配置；配置缺失/坏掉不影响显式传参的迁移（默认值仍是可用路径）。"""
    try:
        return load_config()
    except (ConfigError, OSError, ValueError):
        return None


def _default_v3_path(cfg) -> Path:
    if cfg is not None:
        path = cfg.path("v3.db_path")
        if path is not None:
            return Path(path)
    return default_v3_db_path()


def _default_world_path(cfg) -> Path:
    if cfg is not None:
        path = cfg.path("paths.world_db")
        if path is not None:
            return Path(path)
    return ROOT / "data" / "world.db"


def build_arg_parser():
    ap = argparse.ArgumentParser(
        description="v3 → world.db 只读迁移（群/账号作用域 · 成员 · 消息 · 知识）",
    )
    ap.add_argument("--v3-db", default=None, help="v3 库路径（默认取 config 的 v3.db_path）")
    ap.add_argument("--world-db", default=None, help="world.db 路径（默认取 config 的 paths.world_db）")
    ap.add_argument("--report-dir", default=None, help="报告目录（默认 data/）")
    ap.add_argument("--limit-messages", type=int, default=None, help="最多迁移多少条 v3 消息")
    ap.add_argument("--skip-messages", action="store_true", help="不迁移消息")
    ap.add_argument("--skip-knowledge", action="store_true", help="不迁移知识")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="每批行数（默认 500）")
    ap.add_argument("--account-wxid", default=DEFAULT_ACCOUNT_WXID, help="账号 scope 的业务主键")
    ap.add_argument("--account-name", default=DEFAULT_ACCOUNT_NAME, help="账号展示名")
    ap.add_argument("--quiet", action="store_true", help="不打印进度（stdout 仍输出 JSON 报告）")
    return ap


def main(argv=None) -> int:
    """CLI 入口：返回进程退出码（0 通过 / 1 有问题 / 2 库不可用）。"""
    args = build_arg_parser().parse_args(argv)
    progress = None if args.quiet else _stderr_progress
    cfg = _load_config_quietly()
    v3_path = Path(args.v3_db) if args.v3_db else _default_v3_path(cfg)
    world_path = Path(args.world_db) if args.world_db else _default_world_path(cfg)
    report_dir = Path(args.report_dir) if args.report_dir else (ROOT / "data")

    if not v3_path.is_file():
        print("v3 库不存在：" + str(v3_path) + "（本工具只读 v3，不会替你建库）", file=sys.stderr)
        return EXIT_UNAVAILABLE

    source = None
    world = None
    try:
        world_path.parent.mkdir(parents=True, exist_ok=True)
        source = V3MessageSource(v3_path)
        world = db.connect(world_path, synchronous="FULL")
        schema_world.init(world)
        schema_world.ensure_global_scope(world)
        report = migrate(
            source, world,
            limit_messages=args.limit_messages,
            skip_messages=args.skip_messages,
            skip_knowledge=args.skip_knowledge,
            batch=args.batch,
            dry_run=args.dry_run,
            report_dir=report_dir,
            v3_path=v3_path,
            world_path=world_path,
            account_wxid=args.account_wxid,
            account_name=args.account_name,
            progress=progress,
        )
    except (RuntimeError, sqlite3.Error, ValueError) as exc:
        print("迁移失败：" + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE
    finally:
        if source is not None:
            source.close()
        if world is not None:
            world.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report.get("exit_code", EXIT_PROBLEMS))


if __name__ == "__main__":
    raise SystemExit(main())